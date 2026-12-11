"""
The auth module says who may use NetGPT's engine over HTTP, and how a program
proves it may. A request carries a bearer token: the engine's own token, or an
access token from an OpenID Connect issuer (Keycloak, in dev/compose.yml) that
names the engine in its audience. The page's browser carries its sign-in cookie
instead: the page's token, or a session of a person signed in through the issuer
(netgpt.signin).

The engine checks an issuer's tokens itself, against the signing keys the issuer
publishes: it fetches them once, and again only when a token names a key it
hasn't seen, so the issuer isn't asked anything for each request. A program
(netgpt-chat --engine) logs in as a client of the issuer, with its client ID and
secret (ClientCredentials), and gets a new access token before the last expires.
A refusal says what was wrong with the token, never what was in it.

A token is only a key to the engine with a role (netgpt.roles) in it: one with
none is refused (403), saying which to give.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from pathlib import Path
from typing import Any, Protocol

import httpx
import httpx2
import jwt
from starlette.requests import Request

from netgpt.inventory import InventoryError, owner_only
from netgpt.roles import EVERY_ROLE, Caller, roles_in

# The signatures an issuer's token may have: public keys only, so a token can't be signed with what the engine knows.
ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"})
# Seconds a token's times may be off by, for clocks that disagree.
LEEWAY = 30
# The fewest seconds between fetches of the issuer's keys when a token names one it doesn't publish.
REFETCH_AFTER = 30.0
# How long before its token expires a program gets a new one.
RENEW_BEFORE = 30.0
ISSUER_TIMEOUT = httpx.Timeout(10.0)
# The scope an MCP client asks the issuer for, to use the engine: the one dev/keycloak.py makes, which puts the
# engine's URL in a token's audience. Asked for nothing in particular, a client asks for every scope the issuer has.
ENGINE_SCOPE = "netgpt-engine"


class Refused(Exception):
    """
    A request the engine won't answer for want of a login: 401, 403 for a login with no role, or 503 when the issuer
    can't be asked.
    """

    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class LoginError(Exception):
    """A program couldn't log in at its issuer."""


class Issuer:
    """
    An OpenID Connect issuer, at url, whose access tokens for audience the engine takes. Its keys are fetched from
    the JWKS its discovery document names. scope is the scope an MCP client asks it for (None for none). A test hands
    in a transport that answers for it.
    """

    def __init__(
        self,
        url: str,
        audience: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        scope: str | None = ENGINE_SCOPE,
    ) -> None:
        self.url = url.rstrip("/")
        self.audience = audience
        self.scope = scope
        self._transport = transport
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        # The issuer's discovery document, once fetched: where its endpoints are.
        self.metadata: dict[str, Any] = {}
        self._fetched: float | None = None
        self._fetching: asyncio.Lock | None = None

    async def _get(self, url: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=ISSUER_TIMEOUT) as http:
                reply = await http.get(url)
                reply.raise_for_status()
                found = reply.json()
        except (httpx.HTTPError, ValueError) as error:
            why = error or type(error).__name__
            raise Refused(f"NetGPT can't reach the issuer at {self.url} to check the token: {why}.", 503) from None
        if not isinstance(found, dict):
            raise Refused(f"The issuer at {self.url} answered {url} with something other than a JSON object.", 503)
        return found

    async def check(self) -> None:
        """Fetch the issuer's keys now, so an issuer that can't be reached, or that calls itself another, fails at once."""
        await self._fetch()

    async def _fetch(self) -> None:
        discovery = await self._get(f"{self.url}/.well-known/openid-configuration")
        if discovery.get("issuer") != self.url:
            raise Refused(
                f"The issuer at {self.url} calls itself {discovery.get('issuer')!r}: give the engine the URL its tokens "
                "name.",
                503,
            )
        published = await self._get(str(discovery.get("jwks_uri", "")))
        keys = {}
        for key in published.get("keys", []):
            # Keycloak publishes an encryption key beside its signing keys.
            if not isinstance(key, dict) or key.get("use", "sig") != "sig" or "kid" not in key:
                continue
            try:
                keys[key["kid"]] = jwt.PyJWK(key)
            except jwt.PyJWKError:
                continue
        self._keys = keys
        self.metadata = discovery
        self._fetched = self._clock()

    async def _key(self, kid: str) -> jwt.PyJWK:
        """The signing key named kid, fetching the issuer's keys again if it isn't one of them (but not too often)."""
        if kid not in self._keys:
            self._fetching = self._fetching or asyncio.Lock()
            async with self._fetching:
                if kid not in self._keys and (self._fetched is None or self._clock() - self._fetched >= REFETCH_AFTER):
                    await self._fetch()
        if kid not in self._keys:
            raise Refused(f"The token is signed with a key the issuer at {self.url} doesn't publish.")
        return self._keys[kid]

    async def verify(self, token: str) -> Caller:
        """Who the token names, once it is known to be the issuer's, for this engine, and current; Refused if not."""
        return caller(await self.claims(token, self.audience))

    async def claims(self, token: str, audience: str | None, kind: str = "Bearer") -> dict[str, Any]:
        """
        What the token says, once it is known to be the issuer's, for audience (any, if None), current, and of its
        kind (Keycloak's typ: Bearer for an access token, ID for an ID token); Refused if not.
        """
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise Refused("The bearer token isn't a token NetGPT can read.") from None
        algorithm, kid = header.get("alg"), header.get("kid")
        if algorithm not in ALGORITHMS:
            raise Refused(f"The token is signed with {algorithm!r}; NetGPT takes only an issuer's public-key signatures.")
        if not isinstance(kid, str):
            raise Refused("The token names no signing key.")
        key = await self._key(kid)
        if key.algorithm_name != algorithm:
            raise Refused("The token's signature is of another kind than its key's.")
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[algorithm],
                audience=audience,
                issuer=self.url,
                leeway=LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud"] if audience else ["exp", "iat", "iss"],
                         "verify_aud": audience is not None},
            )
        except jwt.ExpiredSignatureError:
            raise Refused(f"The token has expired: get a new one from {self.url}.") from None
        except jwt.InvalidAudienceError:
            raise Refused(f"The token isn't for this engine: its audience must include {audience}.") from None
        except jwt.InvalidIssuerError:
            # Its signature checked out by now, so the name is the issuer's own: likely an issuer reached at another
            # address than the engine's --issuer, which names itself after the address it was asked at.
            named = jwt.decode(token, options={"verify_signature": False}).get("iss")
            raise Refused(f"The token names {named!r} as its issuer, not {self.url}: the engine's issuer must be "
                          "the URL its tokens name.") from None
        except jwt.ImmatureSignatureError:
            raise Refused("The token isn't valid yet: is a clock wrong?") from None
        except jwt.MissingRequiredClaimError as error:
            raise Refused(f"The token has no {error.claim} claim.") from None
        except jwt.InvalidSignatureError:
            raise Refused("The token's signature doesn't match the issuer's key.") from None
        except jwt.InvalidTokenError as error:
            raise Refused(f"The token isn't one NetGPT takes: {error}.") from None
        # Keycloak marks the kind of each token it signs: an ID or refresh token isn't a key to the engine.
        if claims.get("typ", kind) != kind:
            wanted = "an access token" if kind == "Bearer" else f"an {kind} token"
            raise Refused(f"That is an {claims['typ']} token: send {wanted}.")
        return claims


def caller(claims: dict[str, Any]) -> Caller:
    """Who an access token was given to, a program that logged in with its own secret or a person, with their roles."""
    username = str(claims.get("preferred_username") or claims.get("sub") or "")
    roles = roles_in(claims)
    if "client_id" in claims or username.startswith("service-account-"):
        return Caller(str(claims.get("client_id") or claims.get("azp") or username), person=False, roles=roles)
    return Caller(username, person=True, roles=roles)


class Sessions(Protocol):
    """The people signed in to the page (netgpt.signin.SignIn), by the session ID in their cookie."""

    async def caller(self, session: str) -> Caller | None: ...


class Access:
    """
    What a request must carry to be answered: the engine's token, or an access token from the issuer, as a bearer
    token; or, where cookie names one (the page's API), the page's token in that cookie, or with sessions, a signed-in
    person's session. At least one of them.
    """

    def __init__(
        self,
        token: str | None = None,
        issuer: Issuer | None = None,
        cookie: str | None = None,
        sessions: Sessions | None = None,
    ) -> None:
        if not token and issuer is None and sessions is None:
            raise ValueError("Access needs a token, an issuer, or people's sessions.")
        self._token = token.encode() if token else None
        self.issuer = issuer
        self.cookie = cookie
        self.sessions = sessions

    @property
    def ask(self) -> str:
        """What a refused request should send."""
        if self.issuer is not None:
            return f"Send an access token from {self.issuer.url}: Authorization: Bearer <token>."
        if self._token is None:
            return "Sign in to the page."
        return "Send the token: Authorization: Bearer <token>."

    def _is_token(self, offered: str) -> bool:
        return self._token is not None and secrets.compare_digest(offered.encode(), self._token)

    async def admit(self, request: Request) -> Caller:
        """
        Who the request came from, or Refused saying what it should send instead, or that its login has no role.
        """
        found = await self._caller(request)
        if not found.may_read:
            raise Refused(found.missing, 403)
        return found

    async def _caller(self, request: Request) -> Caller:
        scheme, _, offered = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            offered = offered.strip()
            if self._is_token(offered):
                return Caller("token", person=False, roles=EVERY_ROLE)
            if self.issuer is not None and offered:
                return await self.issuer.verify(offered)
            raise Refused(self.ask)
        held = request.cookies.get(self.cookie, "") if self.cookie is not None else ""
        if held and self.sessions is not None:
            try:
                signed_in = await self.sessions.caller(held)
            except LoginError as error:
                raise Refused(str(error), 503) from None
            if signed_in is not None:
                return signed_in
        if held and self._is_token(held):
            return Caller("page", person=True, roles=EVERY_ROLE)
        raise Refused(self.ask)


class TokenSource(Protocol):
    """Where a program's bearer token comes from."""

    async def token(self) -> str: ...

    def forget(self) -> None: ...


class StaticToken:
    """A token that doesn't change: the engine's own."""

    def __init__(self, token: str) -> None:
        self._token = token

    async def token(self) -> str:
        return self._token

    def forget(self) -> None:
        pass

    def __repr__(self) -> str:
        return "StaticToken(...)"


class ClientCredentials:
    """
    A program's login at an issuer: its client ID and secret, traded at the issuer's token endpoint for access
    tokens (OAuth's client credentials grant), each kept until shortly before it expires.
    """

    def __init__(
        self,
        issuer: str,
        client_id: str,
        secret: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self._secret = secret
        self._transport = transport
        self._clock = clock
        self._endpoint: str | None = None
        self._token: str | None = None
        self._renew_at = 0.0
        self._getting: asyncio.Lock | None = None

    @classmethod
    def load(cls, path: Path, transport: httpx.AsyncBaseTransport | None = None) -> ClientCredentials:
        """A login from a JSON file readable by its owner alone, with issuer, client_id, and client_secret."""
        return cls(*read_login(path), transport)

    def __repr__(self) -> str:
        return f"ClientCredentials({self.issuer!r}, {self.client_id!r})"

    def forget(self) -> None:
        """Drop the token kept, so the next one is new: the engine refused it."""
        self._token = None

    async def token(self) -> str:
        """A current access token, from the issuer if the one kept is about to expire."""
        self._getting = self._getting or asyncio.Lock()
        async with self._getting:
            if self._token is None or self._clock() >= self._renew_at:
                await self._log_in()
            assert self._token is not None
            return self._token

    async def _log_in(self) -> None:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=ISSUER_TIMEOUT) as http:
                if self._endpoint is None:
                    discovery = await http.get(f"{self.issuer}/.well-known/openid-configuration")
                    discovery.raise_for_status()
                    self._endpoint = str(discovery.json()["token_endpoint"])
                reply = await http.post(
                    self._endpoint, data={"grant_type": "client_credentials"}, auth=(self.client_id, self._secret)
                )
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise LoginError(f"Cannot log in to {self.issuer} as {self.client_id}: {error or type(error).__name__}.") from None
        try:
            answer = reply.json()
        except ValueError:
            answer = {}
        if reply.status_code != 200 or "access_token" not in answer:
            why = answer.get("error_description") or answer.get("error") or f"it answered {reply.status_code}"
            raise LoginError(f"{self.issuer} refused {self.client_id}'s login: {why}.")
        lifetime = float(answer.get("expires_in", 60))
        self._token = str(answer["access_token"])
        self._renew_at = self._clock() + lifetime - min(RENEW_BEFORE, lifetime / 2)


def read_login(path: Path) -> tuple[str, str, str]:
    """A client's login at an issuer, from a JSON file readable by its owner alone: issuer, client_id, client_secret."""
    try:
        found = json.loads(owner_only(path, "The login file").read_text())
        return str(found["issuer"]), str(found["client_id"]), str(found["client_secret"])
    except InventoryError as error:
        raise LoginError(str(error)) from None
    except (OSError, ValueError, KeyError, TypeError) as error:
        needs = f"The login file {path} needs issuer, client_id, and client_secret ({type(error).__name__})."
        raise LoginError(needs) from None


class OnBehalf:
    """
    A program's login, lent for a while to a person: the chat's login to the engine, which the page swaps for a
    signed-in person's while it answers their question, so the engine knows who asked. The page answers one
    question at a time, so one person at a time.
    """

    def __init__(self, own: TokenSource) -> None:
        self.own = own
        self.person: TokenSource | None = None

    @contextlib.contextmanager
    def acting_for(self, person: TokenSource | None) -> Iterator[None]:
        """Use the person's login, if there is one, until the block ends."""
        self.person = person
        try:
            yield
        finally:
            self.person = None

    @property
    def current(self) -> TokenSource:
        return self.person or self.own

    async def token(self) -> str:
        return await self.current.token()

    def forget(self) -> None:
        self.current.forget()


class BearerAuth(httpx.Auth, httpx2.Auth):
    """
    Puts a program's or a person's token on each request, for httpx (the API) and httpx2 (the MCP client) alike, and
    asks once for a new one when the engine answers 401: a token can be refused before its time, after the issuer
    restarts.
    """

    def __init__(self, source: TokenSource) -> None:
        self.source = source

    async def async_auth_flow(self, request: Any) -> AsyncGenerator[Any, Any]:
        # One source for the request and its retry, though a question may end between them.
        source = self.source.current if isinstance(self.source, OnBehalf) else self.source
        request.headers["Authorization"] = f"Bearer {await source.token()}"
        response = yield request
        if response.status_code == 401 and not isinstance(source, StaticToken):
            source.forget()
            request.headers["Authorization"] = f"Bearer {await source.token()}"
            yield request
