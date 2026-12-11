"""
netgpt-chat talks to the network through a local model served by Ollama.

It builds the NetGPT MCP server in-process and drives it through an MCP client,
so the model sees exactly the tools and instructions any other MCP client sees,
and device output never leaves the machine. With --engine, the same client talks
to a netgpt-engine's tools over HTTP instead (netgpt.remote), and the chat reads
no device and polls nothing itself. The chat runs the tool-calling loop
itself: each model reply either calls tools, whose results go back to the
model, or answers the question. Replies stream from Ollama, and a ChatObserver
sees the model's thinking, text, and tool calls as they arrive, which is how the
terminal and the web page (web.py) show progress.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

import httpx
from mcp import Client, MCPError
from mcp_types import CallToolResult, TextContent, Tool
from prompt_toolkit import PromptSession

from netgpt import REPOSITORY, __version__
from netgpt.auth import LoginError
from netgpt.engine import Engine
from netgpt.history import HISTORY_HELP
from netgpt.inventory import Inventory
from netgpt.remote import CREDENTIALS_ENV, CREDENTIALS_HELP, RemoteEngine, RemoteError, engine_login
from netgpt.roles import log_commands
from netgpt.server import build_server, tokens_in
from netgpt.service import listen_address
from netgpt.statistics import DEFAULT_INTERVAL, Poller
from netgpt.store import STORE_HELP, StoreError, check_store, open_store

DEFAULT_MODEL = "gemma4:e4b"
DEFAULT_OLLAMA = "http://127.0.0.1:11434"

logger = logging.getLogger("netgpt.chat")

# ANSI colors for progress lines on a terminal.
GRAY, YELLOW, RED = "90", "33", "31"

# Ollama clamps the context to what the model supports, so asking for 128K is safe.
DEFAULT_CONTEXT = 131072

# One tool answer may have up to a quarter of the context, so a question has room for several and the reply.
ANSWER_SHARE = 4
# An eighth of the context is kept for the model's reply, its thinking included.
REPLY_SHARE = 8

# A tool answer that would leave the model no room to reply is dropped, and the model is told so.
NO_ROOM = (
    "This answer was about {tokens:,} tokens, and only about {room:,} tokens of this conversation's context are "
    "left, so it was dropped. Ask for less: fewer devices, the tool's filters, or topology's focus."
)
# The tools whose answers a page draws from their structured content, besides the text the model reads.
DISPLAY_TOOL = "display"
CHART_TOOL = "chart"
DRAWING_TOOLS = (DISPLAY_TOOL, CHART_TOOL)
# A drawing with no room for its description is drawn all the same. Told only that it was dropped, a model told the
# user the map might not show what the page had drawn.
DRAWN_NO_ROOM = (
    "The page drew this, but its description, about {tokens:,} tokens, was dropped: only about {room:,} tokens of "
    "this conversation's context are left."
)
# With less room than this left for tool answers, the next one would almost surely be dropped: a ping's fits, but
# hardly any table's. qwen4 35b-a3b, thinking at 32K, spent three replies on calls dropped with no room left.
LEAST_ROOM = 500
CONTEXT_SPENT = (
    "This conversation's context has no room left for another tool's answer. Answer the question now from what "
    "you have found, say what you could not check, and that a new conversation would have room to check it."
)
# What Ollama says when a conversation outgrew the context: it trimmed messages from the front, the question among them.
OVERFLOWED = "no user query found in messages"
CONTEXT_FULL = (
    "The conversation outgrew the model's context ({context} tokens), and Ollama dropped the question. "
    "Start a new conversation, or ask about less at a time."
)

# Small models sometimes answer a tool result with nothing, or with a bare control
# token such as <|tool_response>. gemma4 under Ollama does it every time a tool-calling
# reply's note is left in the history, so the first blank drops the notes (Chat._reply);
# for the rest, a fresh sample of the same turn is usually a real answer.
BLANK_REPLY = re.compile(r"^\s*(<\|?[a-z_]+\|?>\s*)*$")
BLANK_REPLY_RETRIES = 2

# When the model has spent every reply on tool calls, it gets one more with no tools offered, and this note,
# so what it found becomes an answer instead of an error.
OUT_OF_TOOLS = (
    "That was your last tool call for this question. Answer it now from what you have found, "
    "and say what you could not check."
)

# First in the system prompt, so the model can say what it is and what it runs in when asked. Told only
# that, qwen3.8 said it was NetGPT's assistant, with neither the version nor its own name; the example
# sentence gets both.
IDENTITY = (
    "You are {model}, the model that powers the AI features of NetGPT {version}, an open-source, AI-enabled "
    "network engineering platform ({repository}). NetGPT gives you read-only access to the network's devices "
    "through its tools. When someone asks what this is or who you are, name the version and yourself, like this: "
    '"This is NetGPT {version}, an open-source, AI-enabled network engineering platform, and I am {model}, the '
    "model powering NetGPT's AI features.\""
)

# Added to the server's instructions. Small models make one tool call per reply, a reply each time, unless
# told that one reply can make several; and the budget is counted in replies.
SEVERAL_CALLS = (
    "Each question allows {replies} replies that call tools. One reply can call several tools: when you need "
    "several things that don't depend on each other (tables, paths, pings), ask for them all in the same reply."
)


def answer_limit(context: int) -> int:
    """The most tokens one tool answer may have in a conversation with this many tokens of context."""
    return context // ANSWER_SHARE


class ChatError(RuntimeError):
    """The model or Ollama failed to produce an answer."""


class ChatObserver:
    """Receives a question's progress as it happens. This base class ignores all of it."""

    def thinking(self, text: str) -> None:
        """The next piece of the model's reasoning."""

    def content(self, text: str) -> None:
        """The next piece of the model's reply text."""

    def tool_started(self, name: str, arguments: dict[str, Any]) -> None:
        """A tool call the model made, as it starts: the page shows which devices it is asking."""

    def tool_call(
        self, name: str, arguments: dict[str, Any], result: str, is_error: bool, structured: dict[str, Any] | None = None
    ) -> None:
        """A tool call the model made, the result the model read, and the result's structured content."""


def plain_schema(schema: Any, definitions: dict[str, Any] | None = None) -> Any:
    """
    Write a JSON schema as plainly as possible for a small model. Ollama keeps no
    $ref, so referenced definitions are written in place; and "X or null" becomes
    X, since leaving an optional parameter out already says it may be empty.
    """
    if isinstance(schema, list):
        return [plain_schema(item, definitions) for item in schema]
    if not isinstance(schema, dict):
        return schema
    definitions = schema.get("$defs", definitions) or {}
    rest = {key: value for key, value in schema.items() if key not in ("$defs", "$ref", "anyOf")}
    if "$ref" in schema:
        return plain_schema({**definitions[schema["$ref"].rsplit("/", 1)[-1]], **rest}, definitions)
    options = [option for option in schema.get("anyOf", []) if option != {"type": "null"}]
    if len(options) == 1:
        return plain_schema({**options[0], **rest}, definitions)
    if options:
        rest["anyOf"] = options
    return {key: plain_schema(value, definitions) for key, value in rest.items()}


def ollama_tools(tools: list[Tool]) -> list[dict[str, Any]]:
    """Describe MCP tools in Ollama's function-calling format."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": plain_schema(tool.input_schema),
            },
        }
        for tool in tools
    ]


def result_text(result: CallToolResult) -> str:
    """
    Render a tool result for the model: its content, as any MCP client would show
    it, with JSON compacted to save tokens. Structured content is for programs; a
    tool such as display gives the model a summary there and the page the drawing.
    """
    texts = []
    for block in result.content:
        text = getattr(block, "text", "")
        try:
            text = json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False)
        except ValueError:
            pass
        texts.append(text)
    return "\n".join(texts)


def for_ollama(message: dict[str, Any]) -> dict[str, Any]:
    """A history message without the keys Chat keeps for itself, which start with an underscore."""
    return {key: value for key, value in message.items() if not key.startswith("_")}


def ollama_error(response: httpx.Response) -> str:
    """Pull the error message out of an Ollama error response."""
    try:
        return str(response.json()["error"])
    except (ValueError, KeyError, TypeError):
        return response.text.strip()[:300]


async def ollama_post(http: httpx.AsyncClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST to the Ollama API, turning HTTP and connection failures into ChatError."""
    try:
        response = await http.post(path, json=body)
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        raise ChatError(f"Ollama: {ollama_error(error.response)}") from error
    except httpx.HTTPError as error:
        raise ChatError(f"Cannot reach Ollama at {http.base_url}: {error!r}") from error
    return response.json()


async def supports_thinking(http: httpx.AsyncClient, model: str) -> bool:
    """Ask Ollama whether a model can reason before answering."""
    details = await ollama_post(http, "/api/show", {"model": model})
    return "thinking" in details.get("capabilities", [])


class Chat:
    """
    One conversation between a local model and NetGPT's tools. The history carries
    over from question to question until reset() clears it.
    """

    def __init__(
        self,
        client: Client,
        http: httpx.AsyncClient,
        model: str,
        options: dict[str, Any],
        think: bool = False,
        max_rounds: int = 10,
        keep_notes: bool = True,
    ) -> None:
        """
        client must already be connected; http's base URL is the Ollama server.
        max_rounds is how many replies to a question may call tools. If they all
        do, one more reply, with no tools offered, answers from what they found.
        keep_notes leaves what a tool-calling reply says beside its calls in the
        history. A model that answers them with a blank turn has them dropped,
        then and for the rest of the chat (see _reply); False drops them from the start.
        """
        self.model = model
        self.think = think
        self.keep_notes = keep_notes
        self._client = client
        self._http = http
        self._options = options
        self._max_rounds = max_rounds
        self._context: int | None = options.get("num_ctx")
        self._tools: list[dict[str, Any]] = []
        # The tools the question being answered isn't offered: the commands, for someone who may not run them.
        self._withheld: frozenset[str] = frozenset()
        self._instructions = ""
        self.messages: list[dict[str, Any]] = []

    @property
    def context(self) -> int | None:
        """How many tokens of context the model has, when the chat was told."""
        return self._context

    @property
    def replies(self) -> int:
        """How many replies to a question may call tools."""
        return self._max_rounds

    @property
    def tools(self) -> list[dict[str, Any]]:
        """The tools as Ollama is offered them, once start has fetched them."""
        return self._tools

    async def start(self) -> None:
        """Fetch the server's tools and instructions and begin an empty conversation."""
        self._tools = ollama_tools((await self._client.list_tools()).tools)
        identity = IDENTITY.format(model=self.model, version=__version__, repository=REPOSITORY)
        self._instructions = f"{identity}\n{self._client.instructions or ''}\n{SEVERAL_CALLS.format(replies=self._max_rounds)}"
        self.reset()

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": self._instructions}]

    def room(self) -> int | None:
        """
        About how many tokens of the context are left for tool answers, once the
        conversation so far and the reply's share are counted, or None when the chat
        doesn't know its context.
        """
        if not self._context:
            return None
        used = tokens_in(json.dumps(self._tools, ensure_ascii=False)) + sum(
            tokens_in(json.dumps(for_ollama(message), ensure_ascii=False)) for message in self.messages
        )
        return self._context - self._context // REPLY_SHARE - used

    def _failed(self, error: str) -> ChatError:
        if OVERFLOWED in error:
            return ChatError(CONTEXT_FULL.format(context=f"{self._context:,}" if self._context else "its"))
        return ChatError(f"Ollama: {error}")

    async def ask(self, question: str, observer: ChatObserver | None = None, withheld: frozenset[str] = frozenset()) -> str:
        """
        Answer one question, calling tools as the model asks for them, from all but the withheld: those whoever asked
        may not use, so the model spends no reply on one it would be refused.
        """
        self._withheld = withheld
        try:
            return await self._ask(question, observer or ChatObserver())
        finally:
            self._withheld = frozenset()

    async def _ask(self, question: str, observer: ChatObserver) -> str:
        checkpoint = len(self.messages)
        self.messages.append({"role": "user", "content": question})
        try:
            for _ in range(self._max_rounds):
                if (room := self.room()) is not None and room < LEAST_ROOM:
                    return await self._last_word(observer, CONTEXT_SPENT)
                message = await self._reply(observer)
                calls = message.get("tool_calls") or []
                if not calls:
                    self.messages.append(message)
                    return message["content"].strip()
                # The note beside the calls ("First I'll list the devices...") is, with
                # thinking off, all that is left of why they were made, and a model tuned
                # on NetGPT's conversations was taught with one in every reply.
                self.messages.append(message if self.keep_notes else {**message, "content": ""})
                for call in calls:
                    self.messages.append(await self._run_tool(call, observer))
            return await self._last_word(observer, OUT_OF_TOOLS)
        except ChatError:
            # Drop the unanswered question so the conversation can carry on.
            del self.messages[checkpoint:]
            raise

    async def _last_word(self, observer: ChatObserver, prompt: str) -> str:
        """
        Ask for an answer with no tools offered, once every reply has gone on tool calls
        (OUT_OF_TOOLS) or the context has no room for another tool's answer (CONTEXT_SPENT).
        """
        self.messages.append({"role": "user", "content": prompt})
        message = await self._reply(observer, tools=False)
        if not message["content"].strip():
            if prompt == CONTEXT_SPENT:
                raise ChatError(f"{self.model} gave no answer when its context had no room left for tools.")
            raise ChatError(f"{self.model} was still calling tools after {self._max_rounds} turns.")
        self.messages.append({key: value for key, value in message.items() if key != "tool_calls"})
        return message["content"].strip()

    async def _reply(self, observer: ChatObserver, tools: bool = True) -> dict[str, Any]:
        """Get the model's next message, resampling a blank reply."""
        for _ in range(BLANK_REPLY_RETRIES + 1):
            message = await self._stream_reply(observer, tools)
            if message.get("tool_calls") or not BLANK_REPLY.match(message["content"]):
                return message
            if self._drop_notes():
                logger.warning("%s gave a blank reply with notes in the history; dropping them from now on", self.model)
                continue
            logger.warning("Resampling a blank reply from %s: %r", self.model, message)
        raise ChatError(f"{self.model} gave a blank reply {BLANK_REPLY_RETRIES + 1} times in a row.")

    def _drop_notes(self) -> bool:
        """
        Empty every tool-calling reply's note in the history and keep none from now on, as
        gemma4 needs. Whether there were any to drop: without them, a blank has another cause.
        """
        dropped = False
        for number, message in enumerate(self.messages):
            if message.get("role") == "assistant" and message.get("tool_calls") and message.get("content"):
                self.messages[number] = {**message, "content": ""}
                dropped = True
        if dropped:
            self.keep_notes = False
        return dropped

    async def _stream_reply(self, observer: ChatObserver, tools: bool = True) -> dict[str, Any]:
        """Stream one reply from Ollama, passing its thinking and text to the observer as they arrive."""
        request = {
            "model": self.model,
            "messages": [for_ollama(message) for message in self.messages],
            "tools": [tool for tool in self._tools if tool["function"]["name"] not in self._withheld] if tools else [],
            "stream": True,
            "think": self.think,
            "options": self._options,
        }
        thinking, content, tool_calls = "", "", []
        try:
            async with self._http.stream("POST", "/api/chat", json=request) as response:
                if response.is_error:
                    await response.aread()
                    raise self._failed(ollama_error(response))
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise self._failed(str(chunk["error"]))
                    delta = chunk.get("message", {})
                    if delta.get("thinking"):
                        thinking += delta["thinking"]
                        observer.thinking(delta["thinking"])
                    if delta.get("content"):
                        content += delta["content"]
                        observer.content(delta["content"])
                    tool_calls.extend(delta.get("tool_calls") or [])
        except httpx.HTTPError as error:
            raise ChatError(f"Cannot reach Ollama at {self._http.base_url}: {error!r}") from error
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if thinking:
            message["thinking"] = thinking
        if tool_calls:
            message["tool_calls"] = tool_calls
        return message

    async def _run_tool(self, call: dict[str, Any], observer: ChatObserver) -> dict[str, Any]:
        """Run one tool call and return the tool message that carries its result."""
        name = call["function"]["name"]
        arguments = call["function"].get("arguments") or {}
        observer.tool_started(name, arguments)
        # Unknown tools and invalid arguments come back as error results for the model to read, and so does a call
        # an engine elsewhere refused before its tools saw it: a login its issuer refused, or one the engine did.
        try:
            result = await self._client.call_tool(name, arguments)
        except (LoginError, MCPError) as error:
            text = f"NetGPT couldn't run {name}: {error}"
            result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
        text, failed = result_text(result), result.is_error
        room, tokens = self.room(), tokens_in(text)
        if room is not None and tokens > room:
            # Sent on, it would push the question out of the context, and Ollama would refuse the conversation.
            if name in DRAWING_TOOLS and not failed and result.structured_content is not None:
                text = DRAWN_NO_ROOM.format(tokens=tokens, room=max(room, 0))
            else:
                text, failed = NO_ROOM.format(tokens=tokens, room=max(room, 0)), True
        observer.tool_call(name, arguments, text, failed, result.structured_content)
        message = {"role": "tool", "tool_name": name, "content": text}
        if "id" in call:
            message["tool_call_id"] = call["id"]
        if result.structured_content is not None:
            # Kept so a page can redraw what a tool showed; never sent to the model.
            message["_structured"] = result.structured_content
        return message


def progress(text: str, color: str) -> None:
    """
    Print a progress line to stderr, in an ANSI color when stderr is a terminal.
    Answers go to stdout, so redirecting stdout captures only the answers.
    """
    if sys.stderr.isatty():
        text = f"\033[{color}m{text}\033[0m"
    print(text, file=sys.stderr, flush=True)


class TerminalObserver(ChatObserver):
    """Prints each tool call as it happens. Errors are always shown; results only when verbose."""

    def __init__(self, verbose: bool) -> None:
        self._verbose = verbose

    def tool_call(
        self, name: str, arguments: dict[str, Any], result: str, is_error: bool, structured: dict[str, Any] | None = None
    ) -> None:
        rendered = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
        line = f"  · {name}({rendered})"
        if is_error:
            line += f"  ✗ {' '.join(result.split())[:300]}"
        elif self._verbose:
            line += f"  → {result[:500]}"
        progress(line, YELLOW if is_error else GRAY)


async def interactive(chat: Chat, observer: ChatObserver) -> None:
    """Read questions from the terminal until Ctrl-D or /quit."""
    session: PromptSession[str] = PromptSession()
    thinking = "thinking" if chat.think else "not thinking"
    print(f"NetGPT {__version__} chat with {chat.model} ({thinking}). /reset clears the conversation; Ctrl-D quits.")
    while True:
        try:
            line = (await session.prompt_async("netgpt> ")).strip()
        except EOFError:
            return
        except KeyboardInterrupt:
            continue
        if line in ("/quit", "/exit"):
            return
        if line == "/reset":
            chat.reset()
            print("Conversation cleared.", flush=True)
        elif line:
            try:
                print(f"\n{await chat.ask(line, observer)}\n", flush=True)
            except ChatError as error:
                progress(str(error), RED)


async def run(args: argparse.Namespace) -> int:
    """Serve the web page, answer the questions given, or chat in the terminal. Returns the exit status."""
    options: dict[str, Any] = {"num_ctx": args.context}
    if args.threads:
        options["num_thread"] = args.threads
    timeout = httpx.Timeout(args.timeout, connect=10.0)
    # Only the web page can show the map, so only it gets the tool that draws one.
    display = args.web is not None
    engine: Engine | RemoteEngine
    if args.engine:
        try:
            engine = await RemoteEngine.reach(args.engine, args.login)
        except RemoteError as error:
            progress(str(error), RED)
            return 1
        tools = engine.tools(display, answer_limit(args.context), args.timeout)
    else:
        inventory = Inventory.load(Path(args.inventory))
        statistics = None
        interval = DEFAULT_INTERVAL if args.poll_interval is None else args.poll_interval
        if interval > 0:
            try:
                store = open_store(args.store)
                # Find out now if the store can't be used, rather than when the server starts polling.
                await check_store(store)
            except StoreError as error:
                progress(str(error), RED)
                return 1
            statistics = Poller(inventory, interval=interval, store=store, history=args.history)
        engine = Engine(inventory, statistics=statistics)
        tools = Client(build_server(engine, display=display, max_answer=answer_limit(args.context)))
    async with tools as client, httpx.AsyncClient(base_url=args.ollama, timeout=timeout) as http:
        try:
            think = args.think if args.think is not None else await supports_thinking(http, args.model)
        except ChatError as error:
            progress(str(error), RED)
            return 1
        chat = Chat(client, http, args.model, options, think=think, max_rounds=args.max_rounds)
        await chat.start()
        if args.web:
            # Imported here because the web page builds on this module.
            from netgpt.web import serve

            from netgpt.signin import SignIn

            # The page's people run commands through the model: who ran each is logged.
            log_commands()
            host, port = args.web
            if args.sign_in is not None:
                try:
                    sign_in = SignIn.load(args.sign_in)
                    # Find out now if the issuer can't sign people in, rather than at the first visit.
                    await sign_in.check()
                except LoginError as error:
                    progress(str(error), RED)
                    return 1
                progress(f"NetGPT chat with {chat.model} at http://{host}:{port}/, signing in at {sign_in.issuer.url}", GRAY)
                await serve(chat, host, port, None, engine, sign_in)
                return 0
            token = os.environ.get("NETGPT_WEB_TOKEN") or secrets.token_urlsafe(24)
            progress(f"NetGPT chat with {chat.model} at http://{host}:{port}/?token={token}", GRAY)
            await serve(chat, host, port, token, engine)
            return 0
        observer = TerminalObserver(args.verbose)
        if not args.questions:
            await interactive(chat, observer)
            return 0
        status = 0
        for question in args.questions:
            chat.reset()
            if len(args.questions) > 1:
                print(f"\n> {question}", flush=True)
            try:
                print(await chat.ask(question, observer), flush=True)
            except ChatError as error:
                progress(str(error), RED)
                status = 1
        return status


def main() -> None:
    """Chat with the network through a local Ollama model."""
    parser = argparse.ArgumentParser(
        description="Chat with the network through a local Ollama model and NetGPT's read-only tools."
    )
    parser.add_argument(
        "questions", nargs="*", help="Questions to answer, each in a fresh conversation. Omit them to chat."
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        default=os.environ.get("NETGPT_INVENTORY"),
        help="Path to the inventory YAML file (default: $NETGPT_INVENTORY).",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Ollama model (default: {DEFAULT_MODEL}).")
    parser.add_argument("--ollama", default=DEFAULT_OLLAMA, help=f"Ollama server URL (default: {DEFAULT_OLLAMA}).")
    parser.add_argument(
        "--context",
        type=int,
        default=DEFAULT_CONTEXT,
        help="Context window in tokens; Ollama caps it at the model's maximum (default: %(default)s).",
    )
    parser.add_argument("--threads", type=int, default=None, help="CPU threads for inference (default: Ollama's choice).")
    parser.add_argument(
        "--think",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Let the model reason before each reply: much slower, but far better at multi-step questions "
        "(default: on when the model supports it).",
    )
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=10,
        help="Replies per question that may call tools. If they all do, one more answers without tools "
        "(default: %(default)s).",
    )
    parser.add_argument(
        "--timeout", type=float, default=900.0, help="Seconds to wait for Ollama to send anything (default: %(default)s)."
    )
    parser.add_argument("--verbose", action="store_true", help="Show tool results as well as tool calls.")
    parser.add_argument(
        "--poll-interval",
        type=float,
        help="Seconds between polls of every device's interface counters, which interface_traffic reads. "
        f"0 turns polling, and the tool, off (default: {DEFAULT_INTERVAL:g}).",
    )
    parser.add_argument("--store", metavar="memory|URL", help=STORE_HELP)
    parser.add_argument("--no-history", dest="history", action="store_false", help=HISTORY_HELP)
    parser.add_argument(
        "--engine",
        metavar="URL",
        help="Use the netgpt-engine at URL (http://HOST:PORT) instead of an engine of the chat's own: its inventory, "
        "its tools, and its polling.",
    )
    parser.add_argument(
        "--engine-credentials",
        type=Path,
        metavar="FILE",
        default=os.environ.get(CREDENTIALS_ENV),
        help=CREDENTIALS_HELP,
    )
    parser.add_argument(
        "--web",
        type=listen_address,
        metavar="[HOST:]PORT",
        help="Serve the chat as a web page instead of the terminal. HOST defaults to 127.0.0.1. "
        "Sign-in uses $NETGPT_WEB_TOKEN, or a random token printed at startup, unless --sign-in names an issuer.",
    )
    parser.add_argument(
        "--sign-in",
        type=Path,
        metavar="FILE",
        help="Sign people in to the page through an OpenID Connect issuer (Keycloak), as the client in FILE: JSON "
        "(chmod 600) with issuer, client_id, and client_secret, as dev/keycloak.py writes it. With --engine, each "
        "person then reaches the engine as themselves.",
    )
    parser.add_argument("--log-level", default="ERROR", help="Logging level, written to stderr.")
    args = parser.parse_args()
    if args.engine:
        if args.poll_interval is not None or args.store or not args.history:
            parser.error("With --engine, the engine polls: give --poll-interval, --store, and --no-history to netgpt-engine.")
        try:
            args.login = engine_login(args.engine_credentials)
        except LoginError as error:
            parser.error(str(error))
    elif args.engine_credentials is not None and os.environ.get(CREDENTIALS_ENV) is None:
        parser.error("--engine-credentials is a login for an engine: give --engine too.")
    elif args.inventory is None:
        parser.error("--inventory is required (or set NETGPT_INVENTORY), unless --engine names an engine to use.")
    if args.poll_interval is not None and args.poll_interval < 0:
        parser.error("--poll-interval can't be negative; 0 turns polling off.")
    if args.web and args.questions:
        parser.error("--web serves a page for asking questions; leave the questions off the command line.")
    if args.sign_in is not None and not args.web:
        parser.error("--sign-in signs people in to the web page: give --web too.")

    logging.basicConfig(level=args.log_level, stream=sys.stderr)
    sys.exit(asyncio.run(run(args)))
