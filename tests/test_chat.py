"""
Tests for netgpt-chat's tool-calling loop. A scripted Ollama, served through
httpx's mock transport, plays the model; the tools are the real NetGPT server on
the fake platform from fakes.py.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from mcp import Client

from netgpt import REPOSITORY, __version__
from netgpt.chat import (
    CONTEXT_SPENT, LEAST_ROOM, OUT_OF_TOOLS, REPLY_SHARE, Chat, ChatError, ChatObserver, answer_limit, plain_schema,
    supports_thinking,
)
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.server import build_server, tokens_in

from fakes import FakePlatform, ScriptedOllama, calls, says


class RecordingObserver(ChatObserver):
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def thinking(self, text: str) -> None:
        self.events.append(("thinking", text))

    def content(self, text: str) -> None:
        self.events.append(("content", text))

    def tool_call(
        self, name: str, arguments: dict[str, Any], result: str, is_error: bool, structured: dict[str, Any] | None = None
    ) -> None:
        self.events.append(("tool", (name, arguments, is_error)))


@pytest.fixture
async def chat_with(client: Client) -> AsyncIterator[Any]:
    """Build a Chat against a scripted Ollama; yields a factory taking the script."""
    async with client:
        http_clients: list[httpx.AsyncClient] = []

        async def build(ollama: ScriptedOllama, max_rounds: int = 10, keep_notes: bool = True) -> Chat:
            http = ollama.client()
            http_clients.append(http)
            chat = Chat(client, http, "scripted", {"num_ctx": 16384}, max_rounds=max_rounds, keep_notes=keep_notes)
            await chat.start()
            return chat

        yield build
        for http in http_clients:
            await http.aclose()


@pytest.mark.anyio
async def test_tool_results_go_back_to_the_model(chat_with: Any) -> None:
    ollama = ScriptedOllama(calls("lldp_neighbors", {"devices": ["leaf1"]}), says("leaf1 is cabled to spine1."))
    chat = await chat_with(ollama)
    assert await chat.ask("What is leaf1 cabled to?") == "leaf1 is cabled to spine1."

    first = ollama.requests[0]
    assert first["messages"][0]["role"] == "system" and "list_devices" in first["messages"][0]["content"]
    assert len(first["tools"]) == 14 and first["options"] == {"num_ctx": 16384}
    assert first["think"] is False and first["stream"] is True
    tool_message = ollama.messages(1)[-1]
    assert (tool_message["role"], tool_message["tool_name"], tool_message["tool_call_id"]) == ("tool", "lldp_neighbors", "call_1")
    assert json.loads(tool_message["content"])["items"][0]["neighbor"] == "spine1"
    # The structured result stays in the history, for the page to redraw, but never reaches Ollama.
    assert chat.messages[3]["_structured"]["items"][0]["neighbor"] == "spine1"
    assert "_structured" not in tool_message


@pytest.mark.anyio
async def test_the_model_is_told_what_it_is_and_what_it_runs_in(chat_with: Any) -> None:
    ollama = ScriptedOllama(says("I am scripted, the model in NetGPT."))
    chat = await chat_with(ollama)
    await chat.ask("What is this?")
    system = ollama.messages(0)[0]["content"]
    assert system.startswith(f"You are scripted, the model that powers the AI features of NetGPT {__version__}")
    assert f"This is NetGPT {__version__}" in system
    assert REPOSITORY in system and "list_devices" in system


@pytest.mark.anyio
async def test_streamed_pieces_reach_the_observer_and_the_history(chat_with: Any) -> None:
    streamed = [
        {"role": "assistant", "content": "", "thinking": "Need LLDP. "},
        {"role": "assistant", "content": "", "thinking": "Ask for leaf1."},
        calls("lldp_neighbors", {"devices": ["leaf1"]}),
    ]
    answer = [{"role": "assistant", "content": "leaf1 is cabled "}, {"role": "assistant", "content": "to spine1."}]
    chat = await chat_with(ScriptedOllama(streamed, answer))
    observer = RecordingObserver()
    assert await chat.ask("What is leaf1 cabled to?", observer) == "leaf1 is cabled to spine1."
    assert observer.events == [
        ("thinking", "Need LLDP. "),
        ("thinking", "Ask for leaf1."),
        ("tool", ("lldp_neighbors", {"devices": ["leaf1"]}, False)),
        ("content", "leaf1 is cabled "),
        ("content", "to spine1."),
    ]
    assert chat.messages[2]["thinking"] == "Need LLDP. Ask for leaf1."
    assert chat.messages[2]["tool_calls"][0]["function"]["name"] == "lldp_neighbors"


@pytest.mark.anyio
async def test_the_note_beside_tool_calls_stays_in_history(chat_with: Any) -> None:
    narrated = calls("list_devices", {}, content="First I will list the devices.\n\n")
    ollama = ScriptedOllama(narrated, says("Four devices."))
    chat = await chat_with(ollama)
    await chat.ask("How many devices?")
    assistant = ollama.messages(1)[2]
    assert assistant["content"] == "First I will list the devices.\n\n"
    assert assistant["tool_calls"] == narrated["tool_calls"]


@pytest.mark.anyio
async def test_a_chat_told_to_drop_notes_keeps_only_the_calls(chat_with: Any) -> None:
    narrated = calls("list_devices", {}, content="First I will list the devices.\n\n")
    ollama = ScriptedOllama(narrated, says("Four devices."))
    chat = await chat_with(ollama, keep_notes=False)
    await chat.ask("How many devices?")
    assistant = ollama.messages(1)[2]
    assert assistant["content"] == "" and assistant["tool_calls"] == narrated["tool_calls"]


@pytest.mark.anyio
async def test_a_blank_reply_after_notes_drops_them_for_the_rest_of_the_chat(chat_with: Any) -> None:
    # gemma4 under Ollama answers tool results with an empty turn when its note is in the history. (A small table, so
    # the scripted context has room for both questions.)
    ollama = ScriptedOllama(
        calls("lldp_neighbors", {"devices": ["leaf1"]}, content="First I will list the devices.\n\n"),
        says(""),
        says("Four devices."),
        calls("lldp_neighbors", {"devices": ["leaf1"]}, content="Listing them again.\n\n"),
        says("Still four."),
    )
    chat = await chat_with(ollama)
    assert await chat.ask("How many devices?") == "Four devices."
    assert ollama.messages(1)[2]["content"] == "First I will list the devices.\n\n"
    assert ollama.messages(2)[2]["content"] == ""
    assert chat.keep_notes is False
    assert await chat.ask("And now?") == "Still four."
    assert ollama.messages(4)[-2]["content"] == ""


@pytest.mark.anyio
async def test_refused_command_reaches_the_model_not_the_device(chat_with: Any, commands_run: list[str]) -> None:
    ollama = ScriptedOllama(calls("show", {"device": "leaf1", "command": "info > backup.cfg"}), says("I can't write files."))
    chat = await chat_with(ollama)
    observer = RecordingObserver()
    await chat.ask("Save leaf1's config to backup.cfg.", observer)
    assert "'>' is not allowed" in ollama.messages(1)[-1]["content"]
    assert ("tool", ("show", {"device": "leaf1", "command": "info > backup.cfg"}, True)) in observer.events
    assert commands_run == []


@pytest.mark.anyio
@pytest.mark.parametrize("blank", ["", "<|tool_response>", "  <turn|> \n"])
async def test_blank_reply_is_resampled(chat_with: Any, blank: str) -> None:
    ollama = ScriptedOllama(calls("list_devices", {}), says(blank), says("Four devices."))
    chat = await chat_with(ollama)
    assert await chat.ask("How many devices?") == "Four devices."
    # The blank reply was discarded, not kept in the conversation.
    assert ollama.messages(2) == ollama.messages(1)
    assert [message["role"] for message in chat.messages] == ["system", "user", "assistant", "tool", "assistant"]


@pytest.mark.anyio
async def test_conversation_carries_over_until_reset(chat_with: Any) -> None:
    ollama = ScriptedOllama(says("Hello."), says("Still here."), says("Fresh start."))
    chat = await chat_with(ollama)
    await chat.ask("Hi")
    await chat.ask("Are you there?")
    assert [message["content"] for message in ollama.messages(1)[1:]] == ["Hi", "Hello.", "Are you there?"]
    chat.reset()
    await chat.ask("New topic")
    assert [message["role"] for message in ollama.messages(2)] == ["system", "user"]


@pytest.mark.anyio
async def test_running_out_of_tool_calls_still_gets_an_answer(chat_with: Any) -> None:
    script = [calls("lldp_neighbors", {"devices": ["leaf1"]}, f"call_{n}") for n in range(3)]
    ollama = ScriptedOllama(*script, says("Four devices, from what I found."))
    chat = await chat_with(ollama, max_rounds=3)
    assert await chat.ask("How many devices?") == "Four devices, from what I found."
    last = ollama.requests[-1]
    assert last["tools"] == [] and last["messages"][-1] == {"role": "user", "content": OUT_OF_TOOLS}
    assert [message["role"] for message in chat.messages] == ["system", "user", *["assistant", "tool"] * 3, "user", "assistant"]


@pytest.mark.anyio
async def test_several_tool_calls_in_one_reply_spend_one_of_its_replies(chat_with: Any) -> None:
    both = calls("list_devices", {})
    both["tool_calls"].append({"id": "call_2", "function": {"name": "arp_table", "arguments": {}}})
    ollama = ScriptedOllama(both, says("Four devices, and their ARP tables."))
    chat = await chat_with(ollama, max_rounds=2)
    assert await chat.ask("What devices are there, and what are they ARPing for?") == "Four devices, and their ARP tables."
    assert "allows 2 replies that call tools" in ollama.requests[0]["messages"][0]["content"]
    # Both results go back in one turn, and the answer needs no last word.
    assert [message["role"] for message in chat.messages] == ["system", "user", "assistant", "tool", "tool", "assistant"]


@pytest.mark.anyio
async def test_a_model_that_only_calls_tools_gives_up_and_leaves_history_clean(chat_with: Any) -> None:
    ollama = ScriptedOllama(*(calls("lldp_neighbors", {"devices": ["leaf1"]}, f"call_{n}") for n in range(4)))
    chat = await chat_with(ollama, max_rounds=3)
    with pytest.raises(ChatError, match="still calling tools after 3 turns"):
        await chat.ask("Loop forever")
    assert [message["role"] for message in chat.messages] == ["system"]


@pytest.mark.anyio
async def test_thinking_follows_the_model_capabilities() -> None:
    capabilities = {"gemma4:e4b": ["completion", "tools", "thinking"], "mistral:latest": ["completion", "tools"]}

    def show(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if model not in capabilities:
            return httpx.Response(404, json={"error": f"model '{model}' not found"})
        return httpx.Response(200, json={"capabilities": capabilities[model]})

    async with httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(show)) as http:
        assert await supports_thinking(http, "gemma4:e4b") is True
        assert await supports_thinking(http, "mistral:latest") is False
        with pytest.raises(ChatError, match="model 'nope' not found"):
            await supports_thinking(http, "nope")


@pytest.mark.anyio
async def test_ollama_errors_are_reported(chat_with: Any) -> None:
    chat = await chat_with(ScriptedOllama())
    with pytest.raises(ChatError, match="model 'missing' not found"):
        await chat.ask("Anyone home?")


@pytest.mark.anyio
async def test_a_conversation_that_outgrew_the_context_says_so_rather_than_what_ollama_said(client: Client) -> None:
    # Ollama trims a conversation longer than num_ctx from the front, the question with it, then refuses it.
    def overflowed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "no user query found in messages"})

    async with client, httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(overflowed)) as http:
        chat = Chat(client, http, "scripted", {"num_ctx": 65536})
        await chat.start()
        with pytest.raises(ChatError, match=r"outgrew the model's context \(65,536 tokens\), and Ollama dropped the question"):
            await chat.ask("Where is every MAC?")


async def chat_leaving(client: Client, http: httpx.AsyncClient, room: int) -> Chat:
    """A chat whose context leaves about room tokens for tool answers before the first question."""
    # How much of a context the conversation takes before the question.
    probe = Chat(client, http, "scripted", {"num_ctx": 80_000})
    await probe.start()
    used = 80_000 - 80_000 // REPLY_SHARE - (probe.room() or 0)
    chat = Chat(client, http, "scripted", {"num_ctx": (used + room) * REPLY_SHARE // (REPLY_SHARE - 1)})
    await chat.start()
    return chat


@pytest.mark.anyio
async def test_a_tool_answer_with_no_room_left_in_the_context_is_dropped_and_the_model_told(client: Client) -> None:
    ollama = ScriptedOllama(calls("topology", {}), says("I'll ask about less."))
    observer = RecordingObserver()
    async with client, ollama.client() as http:
        chat = await chat_leaving(client, http, LEAST_ROOM + 300)
        assert await chat.ask("What does the network look like?", observer) == "I'll ask about less."
    dropped = ollama.messages(1)[-1]["content"]
    assert dropped.startswith("This answer was about ")
    assert "tokens of this conversation's context are left, so it was dropped" in dropped
    assert ("tool", ("topology", {}, True)) in observer.events
    # Room was left for a smaller answer, so the model could still ask for one.
    assert ollama.requests[1]["tools"]


@pytest.mark.anyio
async def test_a_drawing_with_no_room_left_is_drawn_all_the_same_and_then_the_model_answers_without_tools(
    inventory: Inventory,
) -> None:
    # A long note takes the room, as a long think does.
    note = "I'll draw the fabric for the user, so they can see where each device sits. " * 30
    ollama = ScriptedOllama(calls("display", {"title": "The fabric"}, content=note), says("The fabric is drawn."))
    observer = RecordingObserver()
    client = Client(build_server(Engine(inventory, platforms={"fake": FakePlatform}), display=True))
    async with client, ollama.client() as http:
        chat = await chat_leaving(client, http, LEAST_ROOM + 100)
        assert await chat.ask("Show me the network.", observer) == "The fabric is drawn."
    # Its description didn't fit, but the page draws it from the structured content, so it didn't fail.
    assert ("tool", ("display", {"title": "The fabric"}, False)) in observer.events
    assert ollama.messages(1)[-2]["content"].startswith("The page drew this, but its description, about ")
    assert chat.messages[3]["_structured"]["title"] == "The fabric"
    # Then no room was left for another tool's answer, so the model was asked to answer, with no tools offered.
    assert ollama.requests[1]["tools"] == [] and ollama.messages(1)[-1] == {"role": "user", "content": CONTEXT_SPENT}


@pytest.mark.anyio
async def test_a_question_with_no_room_left_for_any_tool_is_answered_without_tools(client: Client) -> None:
    ollama = ScriptedOllama(says("There's no room left to look; a new conversation would have it."))
    async with client, ollama.client() as http:
        chat = await chat_leaving(client, http, LEAST_ROOM // 2)
        assert await chat.ask("What changed?") == "There's no room left to look; a new conversation would have it."
    assert ollama.requests[0]["tools"] == [] and ollama.messages(0)[-1] == {"role": "user", "content": CONTEXT_SPENT}


def test_one_answer_may_have_a_quarter_of_the_context() -> None:
    assert answer_limit(65536) == 16384


def test_a_digit_counts_as_a_token_of_its_own() -> None:
    # qwen's and gemma's tokenizers split numbers into digits, so an address is about a token a character.
    assert tokens_in("192.0.2.1") == 6 + 3 // 3
    assert tokens_in('{"device":"core"}') == 17 // 3


def test_schemas_reach_ollama_without_references_or_null_unions() -> None:
    # Ollama drops $ref, so a nested model would reach the model as an empty object.
    schema = {
        "type": "object",
        "properties": {
            "devices": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None},
            "path": {"anyOf": [{"$ref": "#/$defs/Ends"}, {"type": "null"}], "default": None},
            "plane": {"enum": ["data", "all"], "type": "string"},
        },
        "$defs": {"Ends": {"type": "object", "properties": {"source": {"type": "string"}}, "required": ["source"]}},
    }
    assert plain_schema(schema) == {
        "type": "object",
        "properties": {
            "devices": {"type": "array", "items": {"type": "string"}, "default": None},
            "path": {"type": "object", "properties": {"source": {"type": "string"}}, "required": ["source"], "default": None},
            "plane": {"enum": ["data", "all"], "type": "string"},
        },
    }

