"""
Tests for who may use the engine over HTTP (netgpt.auth): the engine's own token,
an issuer's access tokens checked against the keys it publishes, the page's cookie,
and a program's login as a client of the issuer. The issuer is fakes.FakeIssuer,
which signs with RSA keys of its own and answers through a transport.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import jwt
import pytest
from starlette.requests import Request

from netgpt.auth import REFETCH_AFTER, Access, BearerAuth, Caller, ClientCredentials, Issuer, LoginError, Refused
from netgpt.roles import EVERY_ROLE, OPERATOR

from fakes import FakeIssuer

TOKEN = "correct-horse-battery-staple"
# The person a minted token names, with the roles the fake issuer gives by default.
ADA = Caller("ada", person=True, roles=frozenset({OPERATOR, "default-roles-netgpt"}))


class Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def asking(authorization: str | None = None, cookie: str | None = None) -> Request:
    """A request with the given Authorization header and cookie header."""
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    if cookie is not None:
        headers.append((b"cookie", cookie.encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "query_string": b""})


@pytest.fixture
def fake() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def issuer(fake: FakeIssuer, clock: Clock) -> Issuer:
    return Issuer(fake.url, fake.audience, transport=fake.transport, clock=clock)


async def refusal(access: Access, authorization: str) -> Refused:
    with pytest.raises(Refused) as refused:
        await access.admit(asking(authorization))
    return refused.value


@pytest.mark.anyio
async def test_a_token_the_issuer_signed_for_this_engine_names_the_person_it_was_given_to(
    fake: FakeIssuer, issuer: Issuer
) -> None:
    assert await Access(issuer=issuer).admit(asking(f"Bearer {fake.mint()}")) == ADA


@pytest.mark.anyio
async def test_a_programs_token_names_the_client_that_logged_in(fake: FakeIssuer, issuer: Issuer) -> None:
    caller = await Access(issuer=issuer).admit(asking(f"Bearer {fake.program_token('netgpt-chat')}"))
    assert caller == Caller("netgpt-chat", person=False, roles=frozenset({OPERATOR}))


@pytest.mark.anyio
async def test_the_issuers_keys_are_fetched_once_not_for_every_request(fake: FakeIssuer, issuer: Issuer) -> None:
    access = Access(issuer=issuer)
    for _ in range(5):
        await access.admit(asking(f"Bearer {fake.mint()}"))
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/certs"] == 1


@pytest.mark.anyio
async def test_an_expired_token_is_refused_with_where_to_get_a_new_one(fake: FakeIssuer, issuer: Issuer) -> None:
    refused = await refusal(Access(issuer=issuer), f"Bearer {fake.mint(exp=1_000_000_000)}")
    assert refused.status == 401 and refused.message == f"The token has expired: get a new one from {fake.url}."


@pytest.mark.anyio
async def test_a_token_for_another_service_is_refused(fake: FakeIssuer, issuer: Issuer) -> None:
    refused = await refusal(Access(issuer=issuer), f"Bearer {fake.mint(aud='http://keycloak.test/admin/realms/netgpt')}")
    assert refused.message == f"The token isn't for this engine: its audience must include {fake.audience}."


@pytest.mark.anyio
async def test_a_token_naming_another_issuer_says_which_it_names(fake: FakeIssuer, issuer: Issuer) -> None:
    # Keycloak reached at another address, without a fixed hostname, names itself after that address.
    elsewhere = "http://localhost:8180/realms/netgpt"
    refused = await refusal(Access(issuer=issuer), f"Bearer {fake.mint(iss=elsewhere)}")
    assert refused.message.startswith(f"The token names {elsewhere!r} as its issuer, not {fake.url}")


@pytest.mark.anyio
async def test_an_id_token_is_refused_where_an_access_token_belongs(fake: FakeIssuer, issuer: Issuer) -> None:
    refused = await refusal(Access(issuer=issuer), f"Bearer {fake.mint(typ='ID')}")
    assert refused.message == "That is an ID token: send an access token."


@pytest.mark.anyio
async def test_a_token_without_an_expiry_or_audience_is_refused(fake: FakeIssuer, issuer: Issuer) -> None:
    assert (await refusal(Access(issuer=issuer), f"Bearer {fake.mint(exp=None)}")).message == "The token has no exp claim."
    assert (await refusal(Access(issuer=issuer), f"Bearer {fake.mint(aud=None)}")).message == "The token has no aud claim."


@pytest.mark.anyio
async def test_an_unsigned_or_shared_secret_token_is_refused_before_any_key_is_fetched(fake: FakeIssuer, issuer: Issuer) -> None:
    claims = jwt.decode(fake.mint(), options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none")
    guessable = "a shared secret anyone could guess, if it was known"
    shared = jwt.encode(claims, guessable, algorithm="HS256", headers={"kid": "key-1"})
    assert "takes only an issuer's public-key signatures" in (await refusal(Access(issuer=issuer), f"Bearer {unsigned}")).message
    assert "takes only an issuer's public-key signatures" in (await refusal(Access(issuer=issuer), f"Bearer {shared}")).message
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/certs"] == 0


@pytest.mark.anyio
async def test_a_token_whose_signature_was_tampered_with_is_refused(fake: FakeIssuer, issuer: Issuer) -> None:
    header, payload, signature = fake.mint().split(".")
    claims = json.loads(jwt.utils.base64url_decode(payload))
    claims["preferred_username"] = "mallory"
    forged = jwt.utils.base64url_encode(json.dumps(claims).encode()).decode()
    refused = await refusal(Access(issuer=issuer), f"Bearer {header}.{forged}.{signature}")
    assert refused.message == "The token's signature doesn't match the issuer's key."


@pytest.mark.anyio
async def test_a_new_signing_key_is_fetched_when_a_token_names_it(fake: FakeIssuer, issuer: Issuer, clock: Clock) -> None:
    access = Access(issuer=issuer)
    await access.admit(asking(f"Bearer {fake.mint()}"))
    fake.rotate()
    clock.now += REFETCH_AFTER
    assert await access.admit(asking(f"Bearer {fake.mint()}")) == ADA
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/certs"] == 2


@pytest.mark.anyio
async def test_a_key_the_issuer_doesnt_publish_is_looked_for_again_only_now_and_then(
    fake: FakeIssuer, issuer: Issuer, clock: Clock
) -> None:
    access = Access(issuer=issuer)
    stranger = fake.mint(kid="key-unknown")
    for _ in range(3):
        refused = await refusal(access, f"Bearer {stranger}")
        assert refused.message == f"The token is signed with a key the issuer at {fake.url} doesn't publish."
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/certs"] == 1
    clock.now += REFETCH_AFTER
    await refusal(access, f"Bearer {stranger}")
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/certs"] == 2


@pytest.mark.anyio
async def test_an_issuer_that_calls_itself_another_fails_its_check(fake: FakeIssuer, issuer: Issuer) -> None:
    fake.calls_itself = "http://localhost:8180/realms/netgpt"
    with pytest.raises(Refused, match="calls itself 'http://localhost:8180/realms/netgpt'") as refused:
        await issuer.check()
    assert refused.value.status == 503


@pytest.mark.anyio
async def test_an_issuer_that_cant_be_reached_is_503_not_a_refused_login(fake: FakeIssuer) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    issuer = Issuer(fake.url, fake.audience, transport=httpx.MockTransport(down))
    refused = await refusal(Access(issuer=issuer), f"Bearer {fake.mint()}")
    assert refused.status == 503 and refused.message.startswith(f"NetGPT can't reach the issuer at {fake.url}")


@pytest.mark.anyio
async def test_the_engines_own_token_is_taken_beside_the_issuers_only_when_it_has_one(fake: FakeIssuer, issuer: Issuer) -> None:
    both = Access(TOKEN, issuer)
    assert await both.admit(asking(f"Bearer {TOKEN}")) == Caller("token", person=False, roles=EVERY_ROLE)
    assert await both.admit(asking(f"Bearer {fake.mint()}")) == ADA
    refused = await refusal(Access(issuer=issuer), f"Bearer {TOKEN}")
    assert refused.message == "The bearer token isn't a token NetGPT can read."
    with pytest.raises(ValueError):
        Access()


@pytest.mark.anyio
async def test_the_pages_cookie_holds_the_token_only_where_a_cookie_is_named(fake: FakeIssuer, issuer: Issuer) -> None:
    request = asking(cookie=f"netgpt_token={TOKEN}")
    assert await Access(TOKEN, cookie="netgpt_token").admit(request) == Caller("page", person=True, roles=EVERY_ROLE)
    with pytest.raises(Refused, match=r"Send an access token from http://keycloak\.test/realms/netgpt"):
        await Access(TOKEN, issuer).admit(request)


@pytest.mark.anyio
async def test_a_programs_login_is_renewed_shortly_before_its_token_expires(fake: FakeIssuer, clock: Clock) -> None:
    login = ClientCredentials(fake.url, "netgpt-chat", fake.clients["netgpt-chat"], transport=fake.transport, clock=clock)
    first = await login.token()
    clock.now += 200
    assert await login.token() == first
    clock.now += 71
    assert await login.token() != first
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/token"] == 2
    assert fake.fetches["/realms/netgpt/.well-known/openid-configuration"] == 1


@pytest.mark.anyio
async def test_a_refused_client_secret_says_which_client_and_why(fake: FakeIssuer) -> None:
    login = ClientCredentials(fake.url, "netgpt-chat", "guess", transport=fake.transport)
    with pytest.raises(LoginError, match="refused netgpt-chat's login: Invalid client or Invalid client credentials"):
        await login.token()
    assert "guess" not in repr(login)


def test_a_login_file_must_be_readable_by_its_owner_alone_and_whole(tmp_path: Path) -> None:
    path = tmp_path / "keycloak-netgpt-chat.json"
    login = {"issuer": "http://keycloak.test/realms/netgpt", "client_id": "netgpt-chat", "client_secret": "s"}
    path.write_text(json.dumps(login))
    path.chmod(0o644)
    with pytest.raises(LoginError, match="readable by others; chmod 600 it"):
        ClientCredentials.load(path)
    path.chmod(0o600)
    assert ClientCredentials.load(path).client_id == "netgpt-chat"
    path.write_text(json.dumps({"issuer": "http://keycloak.test/realms/netgpt"}))
    with pytest.raises(LoginError, match="needs issuer, client_id, and client_secret"):
        ClientCredentials.load(path)


@pytest.mark.anyio
async def test_a_program_asks_once_for_a_new_token_when_the_engine_refuses_the_one_it_kept(fake: FakeIssuer) -> None:
    login = ClientCredentials(fake.url, "netgpt-chat", fake.clients["netgpt-chat"], transport=fake.transport)
    seen: list[str] = []

    def engine(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(401 if len(seen) == 1 else 200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(engine), auth=BearerAuth(login)) as http:
        assert (await http.get("http://127.0.0.1:8081/api/v1/devices")).status_code == 200
    assert len(seen) == 2 and seen[0] != seen[1]
