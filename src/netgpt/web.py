"""
The web page for netgpt-chat: the same conversation as the terminal, in a browser.

Anyone who can load the page can query the network, so every route requires a
sign-in. With an issuer (--sign-in, netgpt.signin), people sign in there, and the
browser holds a session cookie; with --engine, the engine then sees each person's
own token. Otherwise the page's token arrives once in the link printed at
startup, and the server swaps it for the cookie. Either cookie is HttpOnly and
SameSite=Strict. The page is static (static/) under a strict Content Security
Policy, and it renders model output as escaped text, since tool results carry
device data the model may echo.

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
import contextlib
import html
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
from netgpt.auth import Access, LoginError
from netgpt.chat import CHART_TOOL, DISPLAY_TOOL, Chat, ChatError, ChatObserver
from netgpt.engine import Engine
from netgpt.remote import RemoteEngine
from netgpt.roles import COMMANDS
from netgpt.signin import PENDING_COOKIE, SIGN_IN_TIME, Session, SignIn, SignInError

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
# What a sign-in that went wrong says; its message is escaped.
NOTICE_PAGE = """<!doctype html>
<meta charset="utf-8"><title>NetGPT</title>
<p>{message} <a href="sign-in">Sign in again</a>.</p>
"""
# Where a sign-in comes back to: the cookie is set, and the page is loaded from here, the page's own site, since a
# SameSite=Strict cookie isn't sent with a request the issuer's redirect started.
SIGNED_IN_PAGE = """<!doctype html>
<meta charset="utf-8"><title>NetGPT</title><meta http-equiv="refresh" content="0; url=./">
<p>Signed in. <a href="./">Open NetGPT</a>.</p>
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


def cookie_names(port: int | None) -> tuple[str, str]:
    """
    The page's cookies' names: its session's (or its token's), and a sign-in's while it is under way. A browser keeps
    cookies by host, not by port, so two pages on one host would share them and sign each other out: a page served on
    a port names them after it.
    """
    if port is None:
        return COOKIE, PENDING_COOKIE
    return f"{COOKIE}_{port}", f"{PENDING_COOKIE}_{port}"


def build_app(
    chat: Chat,
    token: str | None,
    engine: Engine | RemoteEngine,
    sign_in: SignIn | None = None,
    port: int | None = None,
) -> Starlette:
    """
    Build the web app serving one conversation, for people signed in through sign_in's issuer, or else for browsers
    holding the token, with the engine's API beside it at /api/v1, which the page reads the network from: its own
    engine's, or a remote engine's passed through. port is the port it is served on, which its cookies are named after
    (cookie_names).
    """
    if sign_in is None and not token:
        raise ValueError("The page needs a token, or an issuer to sign people in.")
    assets = read_assets(files("netgpt") / "static")
    expected = token.encode() if token and sign_in is None else None
    cookie, pending = cookie_names(port)
    busy = asyncio.Lock()
    running: set[asyncio.Task[None]] = set()

    async def person(request: Request) -> Session | None:
        """The person signed in through the issuer, if any. LoginError if the issuer can't be asked."""
        if sign_in is None:
            return None
        return await sign_in.session(request.cookies.get(cookie, ""))

    async def signed_in(request: Request) -> bool:
        if sign_in is not None:
            return await person(request) is not None
        return expected is not None and secrets.compare_digest(request.cookies.get(cookie, "").encode(), expected)

    def requires_sign_in(endpoint: Endpoint) -> Endpoint:
        async def guarded(request: Request) -> Response:
            try:
                admitted = await signed_in(request)
            except LoginError as error:
                return JSONResponse({"error": str(error)}, status_code=503, headers=SECURITY_HEADERS)
            if not admitted:
                return JSONResponse({"error": "Not signed in."}, status_code=401, headers=SECURITY_HEADERS)
            return await endpoint(request)

        return guarded

    def notice(message: str, status: int) -> Response:
        body = NOTICE_PAGE.format(message=html.escape(message, quote=False))
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)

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
        if offered is not None and expected is not None and secrets.compare_digest(offered.encode(), expected):
            # Swap the token in the link for a cookie, and drop it from the address bar.
            response = RedirectResponse("./", status_code=303, headers=SECURITY_HEADERS)
            response.set_cookie(cookie, offered, max_age=COOKIE_MAX_AGE, httponly=True, samesite="strict")
            return response
        try:
            admitted = await signed_in(request)
        except LoginError as error:
            return notice(str(error), 503)
        if not admitted:
            if sign_in is not None:
                return RedirectResponse("sign-in", status_code=303, headers=SECURITY_HEADERS)
            return HTMLResponse(SIGN_IN_PAGE, status_code=401, headers=SECURITY_HEADERS)
        return HTMLResponse(assets["index.html"][0].decode("utf-8"), headers=SECURITY_HEADERS)

    async def start_sign_in(request: Request) -> Response:
        """Send the browser to the issuer to sign in, remembering which sign-in it is in a cookie of its own."""
        assert sign_in is not None
        try:
            state, address = await sign_in.start(f"{request.base_url}signed-in")
        except LoginError as error:
            return notice(str(error), 503)
        response = RedirectResponse(address, status_code=303, headers=SECURITY_HEADERS)
        # Lax, not Strict: the browser comes back from the issuer's site, and this cookie must come with it.
        response.set_cookie(pending, state, max_age=SIGN_IN_TIME, httponly=True, samesite="lax")
        return response

    async def finish_sign_in(request: Request) -> Response:
        """Where the issuer sends the browser back, with a code to trade for the person's tokens."""
        assert sign_in is not None
        query = request.query_params
        if "error" in query:
            why = query.get("error_description") or query["error"]
            return notice(f"The issuer didn't sign you in: {why}.", 401)
        state, held = query.get("state", ""), request.cookies.get(pending, "")
        if not state or not held or not secrets.compare_digest(state.encode(), held.encode()):
            return notice("This sign-in didn't start in this browser, or took too long.", 400)
        try:
            sid, _ = await sign_in.finish(state, query.get("code", ""))
        except SignInError as error:
            return notice(str(error), 400)
        except LoginError as error:
            return notice(str(error), 503)
        response = HTMLResponse(SIGNED_IN_PAGE, headers=SECURITY_HEADERS)
        response.set_cookie(cookie, sid, max_age=COOKIE_MAX_AGE, httponly=True, samesite="strict")
        response.delete_cookie(pending, httponly=True, samesite="lax")
        return response

    async def sign_out(request: Request) -> Response:
        """Sign out of the page, and of the issuer too, which then sends the browser back to sign in again."""
        assert sign_in is not None
        address = sign_in.end(request.cookies.get(cookie, ""), str(request.base_url))
        response = RedirectResponse(address or "./", status_code=303, headers=SECURITY_HEADERS)
        response.delete_cookie(cookie, httponly=True, samesite="strict")
        return response

    # What the page's (i) card says about this NetGPT, and what a bug report would want.
    about = {
        "version": __version__,
        "repository": REPOSITORY,
        "context": chat.context,
        "replies": chat.replies,
        "platforms": dict(Counter(device.platform for device in engine.devices())),
    }

    async def conversation(request: Request) -> Response:
        signed = await person(request)
        return JSONResponse(
            {
                "model": chat.model,
                "person": signed.caller.name if signed is not None else None,
                "think": chat.think,
                "busy": busy.locked(),
                "about": about,
                "events": conversation_events(chat.messages),
            },
            headers=SECURITY_HEADERS,
        )

    async def answer(question: str, events: asyncio.Queue[Event | None], asking: Session | None) -> None:
        """
        Answer in the background, so the answer survives the page going away. Holds the lock throughout. A person
        signed in through the issuer is the one asking: a remote engine's tools are called with their login, and the
        page's own engine checks their roles.
        """
        if isinstance(engine, RemoteEngine):
            acting: contextlib.AbstractContextManager[None] = engine.login.acting_for(asking)
        else:
            acting = engine.answering_for(asking.caller if asking is not None else None)
        # Someone who may not run commands isn't offered them: the engine would refuse them anyway.
        withheld = COMMANDS if asking is not None and not asking.caller.may_run else frozenset()
        try:
            with acting:
                text = await chat.ask(question, StreamObserver(events), withheld)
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
        asking = await person(request)
        # No await between the check and taking the lock, so two questions can't both get in.
        if busy.locked():
            message = "Still answering the previous question."
            return JSONResponse({"error": message}, status_code=409, headers=SECURITY_HEADERS)
        await busy.acquire()
        events: asyncio.Queue[Event | None] = asyncio.Queue()
        task = asyncio.create_task(answer(question, events, asking))
        running.add(task)
        task.add_done_callback(running.discard)
        return StreamingResponse(stream(events), media_type="application/x-ndjson", headers=SECURITY_HEADERS)

    async def reset(request: Request) -> Response:
        if busy.locked():
            message = "Still answering; wait for the answer before starting over."
            return JSONResponse({"error": message}, status_code=409, headers=SECURITY_HEADERS)
        chat.reset()
        return Response(status_code=204, headers=SECURITY_HEADERS)

    # The page's API takes the page's cookie: a person's session, or the page's token.
    access = Access(expected.decode() if expected else None, cookie=cookie, sessions=sign_in)
    signing_in = [Route("/sign-in", start_sign_in), Route("/signed-in", finish_sign_in), Route("/sign-out", sign_out)]
    return Starlette(
        routes=[
            Route("/", index),
            *(signing_in if sign_in is not None else []),
            *(Route(f"/{name}", requires_sign_in(asset(name))) for name in assets if name != "index.html"),
            Route("/api/conversation", requires_sign_in(conversation)),
            Route("/api/ask", requires_sign_in(ask), methods=["POST"]),
            Route("/api/reset", requires_sign_in(reset), methods=["POST"]),
            Mount("/api/v1", app=build_api(engine, access) if isinstance(engine, Engine) else engine.api(access, sign_in)),
        ]
    )


async def serve(
    chat: Chat, host: str, port: int, token: str | None, engine: Engine | RemoteEngine, sign_in: SignIn | None = None
) -> None:
    """Serve the chat page, and the engine's API, until interrupted."""
    # No access log: the first request's URL carries the token, and a sign-in's return its code.
    app = build_app(chat, token, engine, sign_in, port)
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    await uvicorn.Server(config).serve()
