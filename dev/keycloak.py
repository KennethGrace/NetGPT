"""
The keycloak script makes the netgpt realm in the development Keycloak (dev/compose.yml): what netgpt-engine
needs to take Keycloak's tokens. It can be run again: it makes what is missing and leaves the rest.

- The netgpt-engine client scope, whose audience mapper writes the engine's URL into every access token's aud,
  since the engine takes only tokens meant for it. It is a default scope of every client made in the realm.
  Keycloak can't yet bind a token to the resource a client names (RFC 8707) without an experimental feature,
  so the mapper does it.
- A confidential client for each program that uses the engine (netgpt-chat --engine, xspace's proxy), which
  logs in with its client ID and secret. Each one's login is written to ~/.config/netgpt/keycloak-CLIENT.json
  (chmod 600): the issuer, the client ID, and the secret, which is never printed.
- netgpt-chat's client signs people in to its page too (netgpt-chat --web --sign-in): the authorization code
  flow with PKCE, back to the page at each address given with --page, which are added to those it has.
- A public client for an MCP client that a person logs in through (Claude Code, as claude-code): the
  authorization code flow with PKCE, back to a callback on the person's own machine at a fixed port
  (Claude Code's --callback-port). Claude Code finds Keycloak from the engine's resource metadata.
- A login that lasts: a person stays logged in for SESSION_IDLE without using it, and SESSION_MAX at most,
  so an MCP client's refresh token outlives a lunch break. Keycloak's defaults are 30 minutes and 10 hours.
- NetGPT's two roles (netgpt.roles), as realm roles, which Keycloak writes into each access token: netgpt-viewer
  reads the network, and netgpt-operator runs commands on its devices too (show, ping, ping_sweep). The engine
  refuses a token with neither. netgpt-chat's client is an operator (people's questions run commands through it
  when the page has no sign-in), xspace's a viewer (its proxy only reads), and the person an operator (--role).
- A person to log in as, by username alone (the realm asks for no name or email), whose password is
  ~/.config/netgpt/keycloak-user.password (chmod 600): made up and written there when the file doesn't exist,
  and given to Keycloak when the person is made, or with --reset-password.

It logs in as Keycloak's admin, from KC_BOOTSTRAP_ADMIN_USERNAME and KC_BOOTSTRAP_ADMIN_PASSWORD in
~/.config/netgpt/keycloak.env, the file the container reads them from.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Any

import httpx

CONFIG = Path("~/.config/netgpt").expanduser()
SCOPE = "netgpt-engine"  # netgpt.auth.ENGINE_SCOPE: the scope the engine tells MCP clients to ask for
CLIENTS = ["netgpt-chat", "xspace"]
# netgpt.roles: what each role lets its holder do, and who gets which. A client not named here is a viewer.
VIEWER = "netgpt-viewer"
OPERATOR = "netgpt-operator"
ROLES = {
    VIEWER: "Reads the network through netgpt-engine: its tables, graphs, paths, traffic, and charts.",
    OPERATOR: "Runs commands on the network's devices through netgpt-engine (show, ping, ping_sweep), and reads it.",
}
CLIENT_ROLES = {"netgpt-chat": OPERATOR, "xspace": VIEWER}
# The program whose client also signs people in to its web page, and where the page is by default.
PAGE_CLIENT = "netgpt-chat"
PAGE = "http://127.0.0.1:8080"
MCP_CLIENT = "claude-code"
CALLBACK_PORT = 8182
SESSION_IDLE = 7 * 24 * 3600
SESSION_MAX = 30 * 24 * 3600


class SetupError(Exception):
    """Keycloak refused a step, or a file the script needs isn't as it should be."""


def private(path: Path) -> Path:
    """The path, once it is known to be readable by its owner alone."""
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SetupError(f"{path} is readable by others; chmod 600 it.")
    return path


def write_private(path: Path, text: str) -> None:
    """Write text to path, readable by its owner alone from the moment it exists."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    path.chmod(0o600)


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, as the container's env_file has them."""
    values = {}
    for line in private(path).read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            values[key.strip()] = value.strip()
    return values


class Admin:
    """Keycloak's admin API for one realm, logged in as the bootstrap admin."""

    def __init__(self, url: str, realm: str, username: str, password: str) -> None:
        self.url = url.rstrip("/")
        self.realm = realm
        self.http = httpx.Client(timeout=30.0)
        reply = self.http.post(
            f"{self.url}/realms/master/protocol/openid-connect/token",
            data={"grant_type": "password", "client_id": "admin-cli", "username": username, "password": password},
        )
        if reply.status_code != 200:
            raise SetupError(f"Keycloak at {self.url} refused the admin's login ({reply.status_code}): {reply.text[:200]}")
        self.http.headers["Authorization"] = f"Bearer {reply.json()['access_token']}"

    def call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 204)) -> httpx.Response:
        """One admin request, under /admin/realms/REALM unless path starts with /admin."""
        url = f"{self.url}{path}" if path.startswith("/admin") else f"{self.url}/admin/realms/{self.realm}{path}"
        reply = self.http.request(method, url, json=body)
        if reply.status_code not in ok:
            raise SetupError(f"Keycloak answered {method} {path} with {reply.status_code}: {reply.text[:300]}")
        return reply

    def made(self, reply: httpx.Response) -> str:
        """The ID of what a POST made, from its Location."""
        return reply.headers["location"].rstrip("/").rsplit("/", 1)[-1]


def ensure_realm(admin: Admin) -> bool:
    """The realm, with a username all a person needs: NetGPT has no use for anyone's name or email."""
    made = admin.call("GET", f"/admin/realms/{admin.realm}", ok=(200, 404)).status_code == 404
    if made:
        admin.call("POST", "/admin/realms", {"realm": admin.realm, "enabled": True, "displayName": "NetGPT"})
    realm = admin.call("GET", f"/admin/realms/{admin.realm}").json()
    if (realm.get("ssoSessionIdleTimeout"), realm.get("ssoSessionMaxLifespan")) != (SESSION_IDLE, SESSION_MAX):
        admin.call(
            "PUT",
            f"/admin/realms/{admin.realm}",
            {"ssoSessionIdleTimeout": SESSION_IDLE, "ssoSessionMaxLifespan": SESSION_MAX},
        )
    # Keycloak's user profile requires them by default, and won't let a person log in without them.
    profile = admin.call("GET", "/users/profile").json()
    required = [attribute.pop("required", None) for attribute in profile["attributes"] if attribute["name"] != "username"]
    if any(required):
        admin.call("PUT", "/users/profile", profile)
    return made


def ensure_scope(admin: Admin, audience: str) -> tuple[str, str]:
    """The engine's client scope, with its audience mapper set to audience: its ID, and what was done."""
    mapper = {
        "name": "engine audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.custom.audience": audience,
            "access.token.claim": "true",
            "id.token.claim": "false",
            "introspection.token.claim": "true",
        },
    }
    found = [scope for scope in admin.call("GET", "/client-scopes").json() if scope["name"] == SCOPE]
    if not found:
        reply = admin.call(
            "POST",
            "/client-scopes",
            {
                "name": SCOPE,
                "description": "Tokens for netgpt-engine: its URL in the audience.",
                "protocol": "openid-connect",
                "attributes": {"include.in.token.scope": "true", "display.on.consent.screen": "false"},
                "protocolMappers": [mapper],
            },
        )
        scope_id, done = admin.made(reply), "made"
    else:
        scope_id, done = found[0]["id"], "kept"
        for existing in admin.call("GET", f"/client-scopes/{scope_id}/protocol-mappers/models").json():
            if existing["name"] == mapper["name"] and existing["config"].get("included.custom.audience") != audience:
                admin.call("PUT", f"/client-scopes/{scope_id}/protocol-mappers/models/{existing['id']}", {**existing, **mapper})
                done = "updated"
    # Every client made in the realm from now on gets it, as well as the ones made here. 409: it already is one.
    admin.call("PUT", f"/default-default-client-scopes/{scope_id}", ok=(204, 409))
    return scope_id, done


def ensure_client(admin: Admin, client_id: str, scope_id: str, issuer: str) -> tuple[Path, str]:
    """A confidential client that logs in with its secret, and the file its login was written to."""
    found = admin.call("GET", f"/clients?clientId={client_id}").json()
    if found:
        internal, done = found[0]["id"], "kept"
    else:
        reply = admin.call(
            "POST",
            "/clients",
            {
                "clientId": client_id,
                "description": "A program that uses netgpt-engine, logging in with its client ID and secret.",
                "protocol": "openid-connect",
                "publicClient": False,
                "clientAuthenticatorType": "client-secret",
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "implicitFlowEnabled": False,
                "directAccessGrantsEnabled": False,
            },
        )
        internal, done = admin.made(reply), "made"
    admin.call("PUT", f"/clients/{internal}/default-client-scopes/{scope_id}", ok=(204, 409))
    secret = admin.call("GET", f"/clients/{internal}/client-secret").json()["value"]
    path = CONFIG / f"keycloak-{client_id}.json"
    write_private(path, json.dumps({"issuer": issuer, "client_id": client_id, "client_secret": secret}, indent=2) + "\n")
    return path, done


def ensure_page(admin: Admin, client_id: str, pages: list[str]) -> str:
    """
    Let a program's client sign people in to its web page too: the authorization code flow with PKCE, back to the
    page's sign-in at each of pages, added to the addresses it has; and after signing out, back to the page.
    """
    found = admin.call("GET", f"/clients?clientId={client_id}").json()[0]
    had = set(found.get("redirectUris") or [])
    redirects = had | {f"{page.rstrip('/')}/{path}" for page in pages for path in ("signed-in", "")}
    attributes = {**found.get("attributes", {}), "pkce.code.challenge.method": "S256", "post.logout.redirect.uris": "+"}
    if found.get("standardFlowEnabled") and redirects == had and attributes == found.get("attributes", {}):
        return "kept"
    changes = {"standardFlowEnabled": True, "redirectUris": sorted(redirects), "attributes": attributes}
    admin.call("PUT", f"/clients/{found['id']}", {**found, **changes})
    return "updated"


def ensure_mcp_client(admin: Admin, client_id: str, port: int, scope_id: str) -> str:
    """A public client an MCP client logs a person in through, with PKCE, back to a callback at port on their machine."""
    redirects = [f"http://localhost:{port}/callback", f"http://127.0.0.1:{port}/callback"]
    settings = {
        "clientId": client_id,
        "description": "An MCP client a person logs in through, such as Claude Code, to use netgpt-engine's tools.",
        "protocol": "openid-connect",
        "publicClient": True,
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "consentRequired": False,
        "redirectUris": redirects,
        "attributes": {"pkce.code.challenge.method": "S256", "post.logout.redirect.uris": "+"},
    }
    found = admin.call("GET", f"/clients?clientId={client_id}").json()
    if found:
        internal = found[0]["id"]
        if set(found[0].get("redirectUris") or []) != set(redirects):
            attributes = {**found[0].get("attributes", {}), **settings["attributes"]}
            admin.call("PUT", f"/clients/{internal}", {**found[0], **settings, "attributes": attributes})
            done = "updated"
        else:
            done = "kept"
    else:
        internal, done = admin.made(admin.call("POST", "/clients", settings)), "made"
    admin.call("PUT", f"/clients/{internal}/default-client-scopes/{scope_id}", ok=(204, 409))
    return done


def ensure_roles(admin: Admin) -> tuple[dict[str, dict[str, Any]], str]:
    """NetGPT's realm roles, made if missing: each one's representation, by name, and what was done."""
    found, made = {}, []
    for name, description in ROLES.items():
        reply = admin.call("GET", f"/roles/{name}", ok=(200, 404))
        if reply.status_code == 404:
            admin.call("POST", "/roles", {"name": name, "description": description})
            reply, _ = admin.call("GET", f"/roles/{name}"), made.append(name)
        found[name] = reply.json()
    return found, f"made {', '.join(made)}" if made else "kept"


def grant(admin: Admin, user_id: str, role: str, roles: dict[str, dict[str, Any]]) -> str:
    """Give a user (a person, or a client's service account) one NetGPT role and no other; what was done."""
    held = {mapping["name"] for mapping in admin.call("GET", f"/users/{user_id}/role-mappings/realm").json()}
    others = [roles[name] for name in roles if name != role and name in held]
    if others:
        admin.call("DELETE", f"/users/{user_id}/role-mappings/realm", others)
    if role not in held:
        admin.call("POST", f"/users/{user_id}/role-mappings/realm", [roles[role]])
    return f"{role}, given" if role not in held or others else role


def service_account(admin: Admin, client_id: str) -> str:
    """The user a client logs in as with its own secret."""
    internal = admin.call("GET", f"/clients?clientId={client_id}").json()[0]["id"]
    return str(admin.call("GET", f"/clients/{internal}/service-account-user").json()["id"])


def ensure_person(admin: Admin, username: str, password_file: Path, reset: bool) -> tuple[str, str]:
    """
    The person to log in as, with the password in password_file (made up there if the file doesn't exist): their ID,
    and what was done.
    """
    if not password_file.exists():
        write_private(password_file, secrets.token_urlsafe(18) + "\n")
    password = private(password_file).read_text().strip()
    found = admin.call("GET", f"/users?username={username}&exact=true").json()
    if found:
        user_id, done = found[0]["id"], "kept"
    else:
        reply = admin.call("POST", "/users", {"username": username, "enabled": True, "emailVerified": True})
        user_id, done = admin.made(reply), "made"
    if done == "made" or reset:
        admin.call("PUT", f"/users/{user_id}/reset-password", {"type": "password", "value": password, "temporary": False})
        done += ", with the password in the file" if done == "made" else ", password reset from the file"
    return user_id, done


def main() -> None:
    parser = argparse.ArgumentParser(description="Make the netgpt realm in the development Keycloak, for netgpt-engine.")
    parser.add_argument("--keycloak", default="http://127.0.0.1:8180", help="Keycloak's URL (default: %(default)s).")
    parser.add_argument("--realm", default="netgpt", help="The realm to make (default: %(default)s).")
    parser.add_argument(
        "--engine",
        default="http://127.0.0.1:8081",
        help="netgpt-engine's URL, which every token names as its audience; the engine's --audience, which defaults "
        "to the URL it serves at (default: %(default)s).",
    )
    parser.add_argument(
        "--client", action="append", help=f"A program's client to make; repeat for several (default: {', '.join(CLIENTS)})."
    )
    parser.add_argument(
        "--page",
        action="append",
        help=f"Where netgpt-chat --web serves its page, as people's browsers reach it, for {PAGE_CLIENT}'s client to "
        f"sign them in to; repeat for several. Added to those the client has (default: {PAGE}).",
    )
    parser.add_argument(
        "--mcp-client", default=MCP_CLIENT, help="The public client an MCP client logs in through (default: %(default)s)."
    )
    parser.add_argument(
        "--callback-port",
        type=int,
        default=CALLBACK_PORT,
        help="The port of the MCP client's callback on the person's machine: Claude Code's --callback-port "
        "(default: %(default)s).",
    )
    parser.add_argument("--user", default=getpass.getuser(), help="The person to log in as (default: your username).")
    parser.add_argument(
        "--role", choices=list(ROLES), default=OPERATOR, help="The person's NetGPT role (default: %(default)s)."
    )
    parser.add_argument(
        "--password-file",
        type=Path,
        default=CONFIG / "keycloak-user.password",
        help="The person's password, made up and written here if the file doesn't exist (default: %(default)s).",
    )
    parser.add_argument(
        "--reset-password", action="store_true", help="Give Keycloak the file's password for a person it already has."
    )
    parser.add_argument(
        "--admin-env", type=Path, default=CONFIG / "keycloak.env", help="The admin's login (default: %(default)s)."
    )
    args = parser.parse_args()

    issuer = f"{args.keycloak.rstrip('/')}/realms/{args.realm}"
    try:
        env = read_env(args.admin_env)
        admin = Admin(args.keycloak, args.realm, env["KC_BOOTSTRAP_ADMIN_USERNAME"], env["KC_BOOTSTRAP_ADMIN_PASSWORD"])
        made = ensure_realm(admin)
        lasting = f"a login lasting {SESSION_IDLE // 86400} days idle"
        print(f"Realm {args.realm}: {'made' if made else 'kept'}, {lasting}. Issuer: {issuer}")
        scope_id, done = ensure_scope(admin, args.engine)
        print(f"Client scope {SCOPE} (audience {args.engine}): {done}, and a default scope of the realm's clients.")
        roles, done = ensure_roles(admin)
        print(f"Roles {' and '.join(ROLES)}: {done}.")
        for client_id in args.client or CLIENTS:
            path, done = ensure_client(admin, client_id, scope_id, issuer)
            role = grant(admin, service_account(admin, client_id), CLIENT_ROLES.get(client_id, VIEWER), roles)
            print(f"Client {client_id}: {done}, {role}. Its login is in {path}.")
            if client_id == PAGE_CLIENT:
                pages = args.page or [PAGE]
                done = ensure_page(admin, client_id, pages)
                print(f"Client {client_id}'s page sign-in: {done}, with PKCE, at {', '.join(pages)}.")
        done = ensure_mcp_client(admin, args.mcp_client, args.callback_port, scope_id)
        print(f"Client {args.mcp_client}: {done}, public, with PKCE, back to port {args.callback_port}.")
        user_id, done = ensure_person(admin, args.user, args.password_file.expanduser(), args.reset_password)
        role = grant(admin, user_id, args.role, roles)
        print(f"Person {args.user}: {done}, {role}. The password is in {args.password_file}.")
    except (SetupError, KeyError, OSError, httpx.HTTPError) as error:
        sys.exit(f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
