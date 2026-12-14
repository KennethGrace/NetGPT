"""
Tests for signing people in to the web page through an OpenID Connect issuer
(netgpt.signin): the authorization code flow with PKCE as a browser goes through
it, what it refuses, sessions the issuer renews or ends, signing out, and a
person reaching a remote engine as themselves. The issuer is fakes.FakeIssuer,
and the browser an httpx client on the page's app.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import httpx2
import jwt
import pytest
from mcp import Client
from starlette.types import ASGIApp, Receive, Scope, Send

from netgpt.api import COOKIE
from netgpt.auth import ClientCredentials, Issuer
from netgpt.chat import Chat
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.remote import RemoteEngine
from netgpt.server import build_server
from netgpt.service import build_service
from netgpt.signin import PENDING_COOKIE, SignIn
from netgpt.web import build_app

from fakes import FakeIssuer, FakePlatform, ScriptedOllama, calls, says

PAGE = "http://netgpt.test"
SERVED = "http://127.0.0.1:8081"
CLIENT = "netgpt-chat"

Opener = Callable[..., Awaitable[httpx.AsyncClient]]


class Clock:
    """A clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def fake() -> FakeIssuer:
    return FakeIssuer(audience=SERVED)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def page(inventory: Inventory, fake: FakeIssuer, clock: Clock) -> AsyncIterator[httpx.AsyncClient]:
    """A browser on a page that signs people in through the fake issuer, with an engine of its own."""
    sign_in = SignIn(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport, clock=clock)
    await sign_in.check()
    async with contextlib.AsyncExitStack() as stack:
        engine = Engine(inventory, platforms={"fake": FakePlatform})
        client = await stack.enter_async_context(Client(build_server(engine, display=True)))
        http = await stack.enter_async_context(ScriptedOllama(says("Two leaves.")).client())
        chat = Chat(client, http, "scripted", {})
        await chat.start()
        app = build_app(chat, None, engine, sign_in)
        yield await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=PAGE))


async def sign_in_as(browser: httpx.AsyncClient, fake: FakeIssuer, username: str = "ada") -> httpx.Response:
    """Go through the sign-in as a browser would, and return the page's answer to the issuer's redirect back."""
    started = await browser.get("/sign-in")
    assert started.status_code == 303
    back = urlsplit(fake.authorize(started.headers["location"], username))
    return await browser.get(f"{back.path}?{back.query}")


def query(address: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(address).query))


@pytest.mark.anyio
async def test_a_person_signs_in_at_the_issuer_and_the_page_knows_who_they_are(
    page: httpx.AsyncClient, fake: FakeIssuer
) -> None:
    # A visitor who hasn't signed in is sent to sign in, and nothing else is served.
    first = await page.get("/")
    assert first.status_code == 303 and first.headers["location"] == "sign-in"
    for path in ("/app.js", "/api/conversation", "/api/v1/devices"):
        assert (await page.get(path)).status_code == 401, path
    started = await page.get("/sign-in")
    assert started.status_code == 303
    asked = query(started.headers["location"])
    assert started.headers["location"].startswith(f"{fake.url}/protocol/openid-connect/auth?")
    assert asked["client_id"] == CLIENT and asked["redirect_uri"] == f"{PAGE}/signed-in" and asked["scope"] == "openid"
    assert asked["code_challenge_method"] == "S256" and asked["nonce"] and asked["state"]
    # The sign-in's state goes in a cookie of its own, which must come back from the issuer's site: Lax.
    pending = started.headers["set-cookie"].lower()
    assert pending.startswith(f"{PENDING_COOKIE}=") and "httponly" in pending and "samesite=lax" in pending
    back = urlsplit(fake.authorize(started.headers["location"]))
    signed_in = await page.get(f"{back.path}?{back.query}")
    # The page is loaded from the page's own site, so the Strict cookie goes with it.
    assert signed_in.status_code == 200 and 'http-equiv="refresh" content="0; url=./"' in signed_in.text
    cookies = signed_in.headers.get_list("set-cookie")
    session = next(cookie.lower() for cookie in cookies if cookie.startswith(f"{COOKIE}="))
    assert "httponly" in session and "samesite=strict" in session
    # The browser holds a session ID, never a token.
    held = page.cookies[COOKIE]
    assert "." not in held and held not in signed_in.text
    assert (await page.get("/")).status_code == 200
    conversation = (await page.get("/api/conversation")).json()
    assert conversation["person"] == "ada"
    assert (await page.get("/api/v1/devices")).status_code == 200
    # Signed in already, a visit to the sign-in starts another, which the issuer finishes without asking again.
    assert (await sign_in_as(page, fake, "ada")).status_code == 200


@pytest.mark.anyio
async def test_a_sign_in_that_did_not_start_in_this_browser_or_was_tampered_with_is_refused(
    page: httpx.AsyncClient, fake: FakeIssuer
) -> None:
    started = await page.get("/sign-in")
    back = urlsplit(fake.authorize(started.headers["location"]))
    # A browser that didn't start this sign-in can't finish it: a sign-in forced on someone isn't kept.
    page.cookies.delete(PENDING_COOKIE)
    refused = await page.get(f"{back.path}?{back.query}")
    assert refused.status_code == 400 and "didn't start in this browser" in refused.text
    assert COOKIE not in page.cookies
    # A code the issuer gave for another nonce is someone else's sign-in.
    started = await page.get("/sign-in")
    back = urlsplit(fake.authorize(started.headers["location"]))
    fake.codes[query(f"?{back.query}")["code"]]["nonce"] = "another"
    refused = await page.get(f"{back.path}?{back.query}")
    assert refused.status_code == 400 and "was for another sign-in" in refused.text and COOKIE not in page.cookies
    # A state used once is used up.
    assert (await page.get(f"{back.path}?{back.query}")).status_code == 400
    # The issuer's refusal is shown, escaped.
    await page.get("/sign-in")
    denied = await page.get("/signed-in", params={"error": "access_denied", "error_description": "<b>No</b>"})
    assert denied.status_code == 401 and "&lt;b&gt;No&lt;/b&gt;" in denied.text and "<b>" not in denied.text
    # With an issuer, the page's token link signs nobody in.
    assert (await page.get("/", params={"token": "anything"})).headers["location"] == "sign-in"


@pytest.mark.anyio
async def test_a_session_lasts_while_the_issuer_renews_it(page: httpx.AsyncClient, fake: FakeIssuer, clock: Clock) -> None:
    await sign_in_as(page, fake)
    token_path = "/realms/netgpt/protocol/openid-connect/token"
    traded = fake.fetches[token_path]
    # Within the access token's life, the page doesn't ask the issuer.
    clock.now += fake.lifetime - 1
    assert (await page.get("/api/conversation")).status_code == 200
    assert fake.fetches[token_path] == traded
    # Past it, the page renews the session before it answers.
    clock.now += 2
    assert (await page.get("/api/conversation")).status_code == 200
    assert fake.fetches[token_path] == traded + 1
    # The person signed out at the issuer: at the next renewal, they are signed out of the page.
    fake.sign_out()
    clock.now += fake.lifetime + 1
    assert (await page.get("/api/conversation")).status_code == 401
    assert (await page.get("/")).headers["location"] == "sign-in"


@pytest.mark.anyio
async def test_an_issuer_that_cant_be_reached_is_not_a_sign_out(page: httpx.AsyncClient, fake: FakeIssuer, clock: Clock) -> None:
    await sign_in_as(page, fake)
    fake.down = True
    clock.now += fake.lifetime + 1
    unreachable = await page.get("/api/conversation")
    assert unreachable.status_code == 503 and "can't reach the issuer" in unreachable.json()["error"]
    assert (await page.get("/api/v1/devices")).status_code == 503
    fake.down = False
    assert (await page.get("/api/conversation")).json()["person"] == "ada"


@pytest.mark.anyio
async def test_signing_out_ends_the_session_here_and_at_the_issuer(page: httpx.AsyncClient, fake: FakeIssuer) -> None:
    await sign_in_as(page, fake)
    held = page.cookies[COOKIE]
    out = await page.get("/sign-out")
    assert out.status_code == 303
    address = out.headers["location"]
    assert address.startswith(f"{fake.url}/protocol/openid-connect/logout?")
    told = query(address)
    assert told["client_id"] == CLIENT and told["post_logout_redirect_uri"] == f"{PAGE}/" and told["id_token_hint"]
    assert COOKIE not in page.cookies
    # The session is gone, not just the cookie.
    page.cookies.set(COOKIE, held)
    assert (await page.get("/api/conversation")).status_code == 401


def recording(app: ASGIApp, seen: list[tuple[str, Any]]) -> ASGIApp:
    """The app, noting who each request's bearer token names and the JSON-RPC method or path it asked for."""

    async def noted(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        scheme, _, token = dict(scope["headers"]).get(b"authorization", b"").decode().partition(" ")
        who = jwt.decode(token, options={"verify_signature": False}).get("preferred_username") if scheme == "Bearer" else None
        body = b""

        async def replayed() -> dict[str, Any]:
            nonlocal body
            message = await receive()
            body += message.get("body", b"")
            return message

        async def noting(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                method = body.decode().partition('"method":"')[2].partition('"')[0] if body else ""
                seen.append((method or scope["path"], who))
            await send(message)

        await app(scope, replayed, noting)

    return noted


@pytest.mark.anyio
async def test_two_pages_on_one_host_each_keep_their_own_sign_in(inventory: Inventory, fake: FakeIssuer) -> None:
    # A browser keeps cookies by host, not by port: one browser, two pages on one host, as two netgpt-chat --web
    # behind one machine's forwarded ports are.
    pages: dict[int, ASGIApp] = {}

    async def by_port(scope: Scope, receive: Receive, send: Send) -> None:
        await pages[scope["server"][1]](scope, receive, send)

    async with contextlib.AsyncExitStack() as stack:
        for port in (8080, 8084):
            sign_in = SignIn(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport)
            engine = Engine(inventory, platforms={"fake": FakePlatform})
            client = await stack.enter_async_context(Client(build_server(engine, display=True)))
            http = await stack.enter_async_context(ScriptedOllama(says("Two leaves.")).client())
            chat = Chat(client, http, "scripted", {})
            await chat.start()
            pages[port] = build_app(chat, None, engine, sign_in, port=port)
        browser = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=by_port)))
        for port, username in ((8080, "ada"), (8084, "grace")):
            started = await browser.get(f"http://netgpt.test:{port}/sign-in")
            assert started.headers["set-cookie"].startswith(f"{PENDING_COOKIE}_{port}=")
            assert (await browser.get(fake.authorize(started.headers["location"], username))).status_code == 200
        # Signing in to the second page left the first one's session alone.
        for port, username in ((8080, "ada"), (8084, "grace")):
            conversation = await browser.get(f"http://netgpt.test:{port}/api/conversation")
            assert conversation.status_code == 200 and conversation.json()["person"] == username
            assert (await browser.get(f"http://netgpt.test:{port}/api/v1/devices")).status_code == 200
        assert {cookie.name for cookie in browser.cookies.jar} == {f"{COOKIE}_8080", f"{COOKIE}_8084"}


@pytest.mark.anyio
async def test_a_signed_in_person_reaches_a_remote_engine_as_themselves(inventory: Inventory, fake: FakeIssuer) -> None:
    service = build_service(
        Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=Issuer(fake.url, SERVED, transport=fake.transport)
    )
    seen: list[tuple[str, Any]] = []
    noted = recording(service, seen)
    login = ClientCredentials(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport)
    sign_in = SignIn(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport)
    ollama = ScriptedOllama(calls("list_devices", {}), says("leaf1 and leaf2."))
    async with service.router.lifespan_context(service):
        remote = await RemoteEngine.reach(
            SERVED, login, api_transport=httpx.ASGITransport(noted), mcp_transport=httpx2.ASGITransport(noted)
        )
        async with remote.tools(display=True, max_answer=0, timeout=30) as client, ollama.client() as http:
            chat = Chat(client, http, "scripted", {"num_ctx": 32768})
            await chat.start()
            app = build_app(chat, None, remote, sign_in)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=PAGE) as page:
                await sign_in_as(page, fake, "ada")
                del seen[:]
                assert (await page.get("/api/v1/devices")).status_code == 200
                answered = await page.post("/api/ask", json={"question": "Which devices are there?"})
                assert answered.status_code == 200 and '"leaf1 and leaf2."' in answered.text
                # Asked after the question, the chat's own tools are its own again.
                await client.list_tools()
    # The page's API and the question's tool call reached the engine with ada's token; the chat's own calls with its.
    assert ("/api/v1/devices", "ada") in seen
    assert ("tools/call", "ada") in seen
    assert ("tools/list", f"service-account-{CLIENT}") in seen
    assert {who for _, who in seen} == {"ada", f"service-account-{CLIENT}"}
