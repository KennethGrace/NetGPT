"""
The signin module signs people in to the web page through an OpenID Connect
issuer (Keycloak, in dev/compose.yml), in place of the token link: OAuth's
authorization code flow with PKCE, with the page's server as a confidential
client of the issuer.

The browser never holds a token. It goes to the issuer to sign in and comes back
with a one-time code, which the server trades for the person's tokens, checking
the ID token's signature, audience, and nonce. The browser gets a session cookie,
and the server keeps the tokens in memory, renewing the access token as it
expires. A session ends when the issuer won't renew it (the person signed out
there, or was idle too long), when they sign out of the page, or when the server
restarts; signing in again then takes no password while the issuer's own
session lasts. A person needs a NetGPT role (netgpt.roles) to sign in, read from
their access token, and again each time it is renewed: one whose role was taken
away is signed out.

With --engine, a person's requests to the engine carry their own access token
(Session is a TokenSource): the page's API, and the tools the model calls while
answering their question, so the engine knows who asked.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from netgpt.auth import ISSUER_TIMEOUT, RENEW_BEFORE, Issuer, LoginError, Refused, caller, read_login
from netgpt.roles import Caller, roles_in

# The cookie that ties a sign-in's return to the browser that started it, and how long a sign-in may take.
PENDING_COOKIE = "netgpt_signing_in"
SIGN_IN_TIME = 600
# The most sign-ins under way, and people signed in, kept at once: past them, the oldest are dropped.
MOST_PENDING = 100
MOST_SESSIONS = 1000


class SignInError(LoginError):
    """A sign-in that didn't complete, or a session the issuer won't renew: what to tell the person."""


class SessionEnded(SignInError):
    """The issuer won't renew a session: the person signed out there, or was idle too long."""


@dataclass(frozen=True)
class _Pending:
    """A sign-in under way: what proves the code that comes back is its own."""

    verifier: str
    nonce: str
    redirect: str
    started: float


class Session:
    """A person signed in to the page: who they are, and their tokens from the issuer, renewed as they expire."""

    def __init__(self, sign_in: SignIn, who: Caller, answer: dict[str, Any]) -> None:
        self.caller = who
        self._sign_in = sign_in
        self._renewing: asyncio.Lock | None = None
        self.id_token = ""
        self._keep(answer)

    def __repr__(self) -> str:
        return f"Session({self.caller.name!r})"

    def _keep(self, answer: dict[str, Any]) -> None:
        now = self._sign_in.clock()
        lifetime = float(answer.get("expires_in", 60))
        self._access = str(answer["access_token"])
        self._refresh = answer.get("refresh_token", getattr(self, "_refresh", None))
        self.id_token = str(answer.get("id_token") or self.id_token)
        self.expires = now + lifetime
        self._renew_at = now + lifetime - min(RENEW_BEFORE, lifetime / 2)
        if not self._refresh:
            self.ends = self.expires
        else:
            # Keycloak says how long the refresh token lasts, 0 for as long as the person stays signed in there.
            lasts = float(answer.get("refresh_expires_in") or 0)
            self.ends = now + lasts if lasts else math.inf

    async def token(self) -> str:
        """The person's access token, renewed at the issuer first if it is about to expire."""
        await self._renew(early=True)
        return self._access

    def forget(self) -> None:
        """The engine refused the token: renew it before it is used again."""
        self._renew_at = -math.inf

    async def check(self) -> None:
        """Make sure the session is still on: renewed at the issuer if its access token has expired."""
        await self._renew(early=False)

    async def _renew(self, early: bool) -> None:
        self._renewing = self._renewing or asyncio.Lock()
        async with self._renewing:
            now = self._sign_in.clock()
            if now >= self.ends:
                raise SessionEnded(f"Your sign-in at {self._sign_in.issuer.url} has ended: reload the page to sign in again.")
            if now < (self._renew_at if early else self.expires):
                return
            if not self._refresh:
                raise SessionEnded(f"Your sign-in at {self._sign_in.issuer.url} can't be renewed: reload the page.")
            answer = await self._sign_in.grant({"grant_type": "refresh_token", "refresh_token": self._refresh})
            renewed = await self._sign_in.with_roles(self.caller, answer)
            if not renewed.may_read:
                raise SessionEnded(renewed.missing)
            self.caller = renewed
            self._keep(answer)


class SignIn:
    """
    The page's sign-in at an issuer, as the client client_id with its secret, and the people signed in, by session ID.
    A test hands in a transport that answers for the issuer, and a clock.
    """

    def __init__(
        self,
        issuer: str,
        client_id: str,
        secret: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # An ID token's audience is the client it was given to.
        self.issuer = Issuer(issuer, client_id, transport=transport, clock=clock, scope=None)
        self.client_id = client_id
        self._secret = secret
        self._transport = transport
        self.clock = clock
        self._pending: dict[str, _Pending] = {}
        self._sessions: dict[str, Session] = {}

    @classmethod
    def load(cls, path: Path, transport: httpx.AsyncBaseTransport | None = None) -> SignIn:
        """The page's sign-in, from a login file as dev/keycloak.py writes it: issuer, client_id, client_secret."""
        return cls(*read_login(path), transport)

    def __repr__(self) -> str:
        return f"SignIn({self.issuer.url!r}, {self.client_id!r})"

    async def check(self) -> None:
        """Fetch the issuer's endpoints and keys now, so an issuer that can't sign people in fails at startup."""
        try:
            await self.issuer.check()
        except Refused as refused:
            raise LoginError(refused.message) from None
        missing = [name for name in ("authorization_endpoint", "token_endpoint") if name not in self.issuer.metadata]
        if missing:
            raise LoginError(f"The issuer at {self.issuer.url} names no {' or '.join(missing)}: it can't sign people in.")

    async def start(self, redirect: str) -> tuple[str, str]:
        """
        Begin a sign-in that comes back to redirect: the state that names it, which the browser keeps in a cookie,
        and the address at the issuer to send the browser to.
        """
        if not self.issuer.metadata:
            await self.check()
        now = self.clock()
        for state in [state for state, pending in self._pending.items() if now - pending.started > SIGN_IN_TIME]:
            del self._pending[state]
        while len(self._pending) >= MOST_PENDING:
            del self._pending[next(iter(self._pending))]
        state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        self._pending[state] = _Pending(verifier, nonce, redirect, now)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect,
                "scope": "openid",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return state, f"{self.issuer.metadata['authorization_endpoint']}?{query}"

    async def finish(self, state: str, code: str) -> tuple[str, Session]:
        """
        Complete the sign-in state names with the code the issuer sent back: the new session's ID, for the browser's
        cookie, and the session. SignInError says why not.
        """
        pending = self._pending.pop(state, None)
        if pending is None or self.clock() - pending.started > SIGN_IN_TIME:
            raise SignInError("This sign-in didn't start here, or took too long.")
        traded = {"grant_type": "authorization_code", "code": code, "redirect_uri": pending.redirect}
        answer = await self.grant({**traded, "code_verifier": pending.verifier})
        id_token = answer.get("id_token")
        if not isinstance(id_token, str):
            raise SignInError(f"The issuer at {self.issuer.url} sent no ID token, so NetGPT can't tell who signed in.")
        try:
            claims = await self.issuer.claims(id_token, self.client_id, kind="ID")
        except Refused as refused:
            raise SignInError(f"The issuer's answer didn't check out: {refused.message}") from None
        if not secrets.compare_digest(str(claims.get("nonce", "")).encode(), pending.nonce.encode()):
            raise SignInError("The issuer's answer was for another sign-in.")
        who = await self.with_roles(caller(claims), answer)
        if not who.may_read:
            raise SignInError(f"You signed in at the issuer, but {who.missing}")
        session = Session(self, who, answer)
        while len(self._sessions) >= MOST_SESSIONS:
            del self._sessions[next(iter(self._sessions))]
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = session
        return sid, session

    async def with_roles(self, who: Caller, answer: dict[str, Any]) -> Caller:
        """
        who, with the roles in the access token the issuer just gave them. Keycloak writes the roles into access
        tokens, not ID tokens; this one's audience is the engine, so any audience is taken.
        """
        try:
            claims = await self.issuer.claims(str(answer["access_token"]), None)
        except Refused as refused:
            raise SignInError(f"The issuer's access token didn't check out: {refused.message}") from None
        return Caller(who.name, who.person, roles_in(claims))

    async def session(self, sid: str) -> Session | None:
        """
        The session sid names, if it is still on: renewed at the issuer first if its access token has expired, so a
        person signed out there is signed out here within one access token's life. LoginError if the issuer can't
        be asked.
        """
        session = self._sessions.get(sid) if sid else None
        if session is None:
            return None
        try:
            await session.check()
        except SessionEnded:
            self._sessions.pop(sid, None)
            return None
        return session

    async def caller(self, session: str) -> Caller | None:
        """Who the session names, if it is still on."""
        found = await self.session(session)
        return found.caller if found is not None else None

    def end(self, sid: str, after: str) -> str | None:
        """
        Sign the session out of the page, and where to send the browser to sign out at the issuer too, coming back
        to after; None if there is nowhere.
        """
        session = self._sessions.pop(sid, None) if sid else None
        endpoint = self.issuer.metadata.get("end_session_endpoint")
        if session is None or not endpoint:
            return None
        query = {"client_id": self.client_id, "post_logout_redirect_uri": after}
        if session.id_token:
            query["id_token_hint"] = session.id_token
        return f"{endpoint}?{urlencode(query)}"

    async def grant(self, form: dict[str, str]) -> dict[str, Any]:
        """The issuer's tokens for a grant, made as this client: SessionEnded if it won't renew, LoginError if unreachable."""
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=ISSUER_TIMEOUT) as http:
                reply = await http.post(
                    str(self.issuer.metadata["token_endpoint"]), data=form, auth=(self.client_id, self._secret)
                )
        except httpx.HTTPError as error:
            raise LoginError(f"NetGPT can't reach the issuer at {self.issuer.url}: {error or type(error).__name__}.") from None
        try:
            answer = reply.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        if reply.status_code == 200 and "access_token" in answer:
            return answer
        why = answer.get("error_description") or answer.get("error") or f"it answered {reply.status_code}"
        if answer.get("error") == "invalid_grant":
            raise SessionEnded(f"The issuer at {self.issuer.url} ended the sign-in ({why}): sign in again.")
        raise SignInError(f"The issuer at {self.issuer.url} refused {self.client_id}: {why}.")
