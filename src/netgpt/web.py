"""
The web page for netgpt-chat: the same conversation as the terminal, in a browser.

Anyone who can load the page can query the network, so every route requires a
token. The token arrives once in the link printed at startup; the server swaps
it for an HttpOnly, SameSite=Strict cookie and redirects to a clean URL. The page
is static (static/) under a strict Content Security Policy, and it renders model
output as escaped text, since tool results carry device data the model may echo.

There is one conversation, answered one question at a time, as Ollama answers
one request at a time anyway. A question's progress (thinking, text, tool calls)
streams to the page as newline-delimited JSON events. The answer keeps going if
the page goes away, and a reload replays the conversation from its history.

A tool call streams twice: as it starts ("calling", so the page can show which
devices the model is asking while it waits), and with its result ("tool").

The engine's API (netgpt.api) is mounted at /api/v1, and takes the page's cookie,
so the page reads the network from it like any other frontend. With --engine, the
API is netgpt-engine's, passed through (netgpt.remote). Before the model
draws anything, the map shows the whole network from /api/v1/view. When the model
calls display, its tool event carries the view, and the page draws it on the map
(map.js, laid out by the vendored d3-force library). When it calls chart, the event
carries the chart, which the page draws in the conversation (chart.js) and
refreshes from /api/v1/chart each time the poller has new samples. While NetGPT
polls, the map also asks /api/v1/traffic for every port's latest rates and recent
errors, and draws them on the links.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import PurePosixPath
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Mount, Route

from netgpt import REPOSITORY, __version__
from netgpt.api import COOKIE, build_api
from netgpt.chat import CHART_TOOL, DISPLAY_TOOL, Chat, ChatError, ChatObserver
from netgpt.engine import Engine
from netgpt.remote import RemoteEngine

# What each of the page's files is served as, by its extension. Every file under static/ with one of them is served.
MEDIA_TYPES = {
    ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".txt": "text/plain",
}
# The fonts never change while the server runs, so a browser may keep them; everything else is no-store.
CACHED = {".woff2": "private, max-age=86400"}
COOKIE_MAX_AGE = 30 * 24 * 3600
MAX_QUESTION_CHARS = 8000

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

SIGN_IN_PAGE = """<!doctype html>
<meta charset="utf-8"><title>NetGPT</title>
<p>Not signed in. Open the link that <code>netgpt-chat --web</code> printed when it started.</p>
"""

Event = dict[str, Any]
Endpoint = Callable[[Request], Awaitable[Response]]


class StreamObserver(ChatObserver):
    """Turns a question's progress into events for the page."""

    def __init__(self, events: asyncio.Queue[Event | None]) -> None:
        self._events = events

    def thinking(self, text: str) -> None:
        self._events.put_nowait({"type": "thinking", "text": text})

    def content(self, text: str) -> None:
        self._events.put_nowait({"type": "content", "text": text})

    def tool_started(self, name: str, arguments: dict[str, Any]) -> None:
        self._events.put_nowait({"type": "calling", "name": name, "arguments": arguments})

    def tool_call(
        self, name: str, arguments: dict[str, Any], result: str, is_error: bool, structured: dict[str, Any] | None = None
    ) -> None:
        self._events.put_nowait(tool_event(name, arguments, result, is_error, structured))


def tool_event(
    name: str, arguments: dict[str, Any], result: str, is_error: bool, structured: dict[str, Any] | None
) -> Event:
    """The event for one tool call. A view the model displayed comes along for the map, and a chart for the page."""
    event: Event = {"type": "tool", "name": name, "arguments": arguments, "result": result, "is_error": is_error}
    if name == DISPLAY_TOOL and structured is not None and not is_error:
        event["view"] = structured
    if name == CHART_TOOL and structured is not None and not is_error:
        event["chart"] = structured
    return event


def conversation_events(messages: list[dict[str, Any]]) -> list[Event]:
    """
    Replay a conversation as the events the page renders, so a reload shows it again.
    History doesn't record which tool calls failed; their results say so in words.
    """
    events: list[Event] = []
    arguments: dict[str, dict[str, Any]] = {}
    for message in messages:
        if message["role"] == "user":
            events.append({"type": "user", "text": message["content"]})
        elif message["role"] == "assistant":
            if message.get("thinking"):
                events.append({"type": "thinking", "text": message["thinking"]})
            calls = message.get("tool_calls") or []
            for call in calls:
                arguments[call.get("id", "")] = call["function"].get("arguments") or {}
            if not calls:
                events.append({"type": "answer", "text": message["content"]})
        elif message["role"] == "tool":
            call_arguments = arguments.get(message.get("tool_call_id", ""), {})
            events.append(
                tool_event(message["tool_name"], call_arguments, message["content"], False, message.get("_structured"))
            )
    return events


def read_assets(folder: Traversable, prefix: str = "") -> dict[str, tuple[bytes, str]]:
    """The page's files under a folder, by the path the page asks for them at, with what each is served as."""
    found: dict[str, tuple[bytes, str]] = {}
    for entry in folder.iterdir():
        if entry.is_dir():
            found |= read_assets(entry, f"{prefix}{entry.name}/")
        elif (media := MEDIA_TYPES.get(PurePosixPath(entry.name).suffix)) is not None:
            found[f"{prefix}{entry.name}"] = (entry.read_bytes(), media)
    return found


def build_app(chat: Chat, token: str, engine: Engine | RemoteEngine) -> Starlette:
    """
    Build the web app serving one conversation, for browsers holding the token, with
    the engine's API beside it at /api/v1, which the page reads the network from: its
    own engine's, or a remote engine's passed through.
    """
    assets = read_assets(files("netgpt") / "static")
    expected = token.encode()
    busy = asyncio.Lock()
    running: set[asyncio.Task[None]] = set()

    def signed_in(request: Request) -> bool:
        return secrets.compare_digest(request.cookies.get(COOKIE, "").encode(), expected)

    def requires_sign_in(endpoint: Endpoint) -> Endpoint:
        async def guarded(request: Request) -> Response:
            if not signed_in(request):
                return JSONResponse({"error": "Not signed in."}, status_code=401, headers=SECURITY_HEADERS)
            return await endpoint(request)

        return guarded

    def asset(name: str) -> Endpoint:
        body, media = assets[name]
        headers = {**SECURITY_HEADERS}
        if (cache := CACHED.get(PurePosixPath(name).suffix)) is not None:
            headers["Cache-Control"] = cache

        async def serve_asset(request: Request) -> Response:
            return Response(body, media_type=media, headers=headers)

        return serve_asset

    async def index(request: Request) -> Response:
        offered = request.query_params.get("token")
        if offered is not None and secrets.compare_digest(offered.encode(), expected):
            # Swap the token in the link for a cookie, and drop it from the address bar.
            response = RedirectResponse("./", status_code=303, headers=SECURITY_HEADERS)
            response.set_cookie(COOKIE, token, max_age=COOKIE_MAX_AGE, httponly=True, samesite="strict")
            return response
        if not signed_in(request):
            return HTMLResponse(SIGN_IN_PAGE, status_code=401, headers=SECURITY_HEADERS)
        return HTMLResponse(assets["index.html"][0].decode("utf-8"), headers=SECURITY_HEADERS)

    # What the page's (i) card says about this NetGPT, and what a bug report would want.
    about = {
        "version": __version__,
        "repository": REPOSITORY,
        "context": chat.context,
        "replies": chat.replies,
        "platforms": dict(Counter(device.platform for device in engine.devices())),
    }

    async def conversation(request: Request) -> Response:
        return JSONResponse(
            {
                "model": chat.model,
                "think": chat.think,
                "busy": busy.locked(),
                "about": about,
                "events": conversation_events(chat.messages),
            },
            headers=SECURITY_HEADERS,
        )

    async def answer(question: str, events: asyncio.Queue[Event | None]) -> None:
        """Answer in the background, so the answer survives the page going away. Holds the lock throughout."""
        try:
            text = await chat.ask(question, StreamObserver(events))
            events.put_nowait({"type": "answer", "text": text})
        except ChatError as error:
            events.put_nowait({"type": "error", "text": str(error)})
        finally:
            busy.release()
            events.put_nowait(None)

    async def stream(events: asyncio.Queue[Event | None]) -> AsyncIterator[str]:
        while (event := await events.get()) is not None:
            yield json.dumps(event) + "\n"

    async def ask(request: Request) -> Response:
        try:
            question = str((await request.json())["question"]).strip()
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "Send JSON with a question."}, status_code=400, headers=SECURITY_HEADERS)
        if not question or len(question) > MAX_QUESTION_CHARS:
            message = f"Questions must be 1 to {MAX_QUESTION_CHARS} characters."
            return JSONResponse({"error": message}, status_code=400, headers=SECURITY_HEADERS)
        # No await between the check and taking the lock, so two questions can't both get in.
        if busy.locked():
            message = "Still answering the previous question."
            return JSONResponse({"error": message}, status_code=409, headers=SECURITY_HEADERS)
        await busy.acquire()
        events: asyncio.Queue[Event | None] = asyncio.Queue()
        task = asyncio.create_task(answer(question, events))
        running.add(task)
        task.add_done_callback(running.discard)
        return StreamingResponse(stream(events), media_type="application/x-ndjson", headers=SECURITY_HEADERS)

    async def reset(request: Request) -> Response:
        if busy.locked():
            message = "Still answering; wait for the answer before starting over."
            return JSONResponse({"error": message}, status_code=409, headers=SECURITY_HEADERS)
        chat.reset()
        return Response(status_code=204, headers=SECURITY_HEADERS)

    return Starlette(
        routes=[
            Route("/", index),
            *(Route(f"/{name}", requires_sign_in(asset(name))) for name in assets if name != "index.html"),
            Route("/api/conversation", requires_sign_in(conversation)),
            Route("/api/ask", requires_sign_in(ask), methods=["POST"]),
            Route("/api/reset", requires_sign_in(reset), methods=["POST"]),
            Mount("/api/v1", app=build_api(engine, token) if isinstance(engine, Engine) else engine.api(token)),
        ]
    )


async def serve(chat: Chat, host: str, port: int, token: str, engine: Engine | RemoteEngine) -> None:
    """Serve the chat page, and the engine's API, until interrupted."""
    # No access log: the first request's URL carries the token.
    config = uvicorn.Config(build_app(chat, token, engine), host=host, port=port, log_level="warning", access_log=False)
    await uvicorn.Server(config).serve()
