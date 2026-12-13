"""
The api module is the engine's face for programs: routes under /api/v1/ that
answer with the contract's records (netgpt.contract), for a frontend in another
repository, or for the page's own map. Reads answer GET. Commands (show, ping, and
ping_sweep) answer POST with a JSON body, and run every time, through the same
guard and limits as the tools: an engineer at any frontend can do what the model
can.

Each route reads through the engine, and devices' answers are shared: one is
reused for up to max_age seconds, requests that arrive together wait for one read,
and the Age header says how old the oldest answer behind a response is. A request
with Cache-Control: no-cache reads every device again. The MCP tools always read
live. Where the engine keeps the tables' history, the tables, topology, path, and
view take at, a moment (15 minutes ago, or a time on UTC's clock), and answer as
the network was then.

Every request needs a login (netgpt.auth): the token, or an access token from the
engine's issuer, as a bearer token (Authorization: Bearer ...) from a program, or
the page's cookie from the browser. There is no CORS: a frontend's browser app
reaches the API through its own backend, which holds the login. A
request the engine won't answer gets a Refusal that says why, in the tools' words:
400 for the request, 401 without a login, 404 for a route that isn't one (traffic,
chart, and events are routes only while the engine polls), 405 for the wrong method, 501
for a command the device's platform can't run yet, 502 when the device fails it,
and 503 when the store fails. A command's body must be JSON, so a form on another
site can't send one. v1 is the API's own version: new records and fields stay in
it, and renaming or removing one would make a v2.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from typing import Any, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from netgpt.auth import Access, Refused
from netgpt.engine import Engine, Forbidden, RequestError, SharedReads, Table
from netgpt.filters import FilterError
from netgpt.forwarding import TraceError
from netgpt.guard import GuardError
from netgpt.inventory import InventoryError
from netgpt.platforms import PlatformError
from netgpt.platforms.base import UnsupportedError
from netgpt.primitives import Collection, PingResult
from netgpt.roles import asking
from netgpt.statistics import MAX_CHART_PORTS, ChartError, Metric, Traffic
from netgpt.store import StoreError
from netgpt.topology import Layer, PlaneChoice
from netgpt.views import ViewError

# The page's sign-in cookie, which the API accepts as well as a bearer token.
COOKIE = "netgpt_token"
# How long a device's answer is shared when the engine doesn't poll; otherwise, one poll interval.
DEFAULT_MAX_AGE = 30.0

HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}

# What the engine refuses, by the status that says so. Anything else is a bug, and fails loudly.
REFUSED = (RequestError, FilterError, InventoryError, GuardError, TraceError, ViewError, ChartError)
UNSUPPORTED = (UnsupportedError,)
FAILED = (PlatformError,)
UNAVAILABLE = (StoreError,)


class Refusal(BaseModel):
    """What the API answers instead of a record: why it refused, in the tools' words, and what it would answer."""

    error: str


class Query(BaseModel):
    """A route's query parameters, or a command's body. One it doesn't take is refused, so a misspelled one isn't ignored."""

    model_config = ConfigDict(extra="forbid")


class TopologyQuery(Query):
    plane: PlaneChoice = "data"
    layer: Layer = "l2"
    network_instance: str = "default"
    # A moment to answer for, as the network was then (Engine.at): how long ago, or a time on UTC's clock.
    at: str | None = None


class FocusedQuery(TopologyQuery):
    focus: list[str] = Field(default_factory=list)


class PathQuery(Query):
    source: str
    destination: str
    network_instance: str = "default"
    at: str | None = None


class ViewQuery(TopologyQuery):
    title: str = "The network"
    focus: list[str] = Field(default_factory=list)
    highlight: list[str] = Field(default_factory=list)
    source: str | None = None
    destination: str | None = None

    @model_validator(mode="after")
    def both_ends(self) -> ViewQuery:
        if (self.source is None) != (self.destination is None):
            raise ValueError("A path needs both a source and a destination.")
        return self


class TableQuery(Query):
    device: list[str] = Field(default_factory=list)
    at: str | None = None


# Each table's filters (netgpt.filters), given once for each value: ?mac=0200.c0ff&mac=ee01.


class PortsQuery(TableQuery):
    interface: list[str] = Field(default_factory=list)


class InterfacesQuery(PortsQuery):
    address: list[str] = Field(default_factory=list)


class MacQuery(PortsQuery):
    mac: list[str] = Field(default_factory=list)
    vlan: list[int] = Field(default_factory=list)


class ArpQuery(PortsQuery):
    address: list[str] = Field(default_factory=list)
    mac: list[str] = Field(default_factory=list)


class RoutesQuery(TableQuery):
    network_instance: str = "default"
    destination: list[str] = Field(default_factory=list)
    protocol: list[str] = Field(default_factory=list)


class TrafficQuery(Query):
    device: list[str] = Field(default_factory=list)
    minutes: float = Field(5.0, gt=0)
    interface: list[str] = Field(default_factory=list)


class ChangesQuery(Query):
    device: list[str] = Field(default_factory=list)
    minutes: float = Field(60.0, gt=0)
    table: list[str] = Field(default_factory=list)


class EventsQuery(Query):
    device: list[str] = Field(default_factory=list)
    minutes: float = Field(60.0, gt=0)


class ChartQuery(Query):
    port: list[str] = Field(min_length=1, max_length=MAX_CHART_PORTS)
    metric: Metric = "traffic"
    minutes: float = Field(15.0, gt=0)
    title: str | None = None


class ShowBody(Query):
    device: str
    command: str


class PingBody(Query):
    device: str
    destination: str
    count: int = Field(3, ge=1)
    network_instance: str = "default"


class SweepBody(Query):
    network: str
    device: str | None = None
    network_instance: str = "default"
    count: int | None = Field(None, ge=1)
    timeout: float = Field(1.0, gt=0)


# The tables, by the name of the tool that reads each.
TABLES: dict[str, Table] = {
    "lldp_neighbors": "lldp_neighbors", "interfaces": "interfaces", "mac_table": "mac_table", "arp_table": "arp_table",
    "routes": "routes", "bgp_sessions": "bgp_sessions", "ospf_neighbors": "ospf_neighbors", "ospf_interfaces": "ospf_interfaces",
    "system": "system",
}
# What each table takes besides device: the engine's own parameters, so they pass straight through.
TABLE_QUERIES: dict[str, type[TableQuery]] = {
    "lldp_neighbors": PortsQuery, "interfaces": InterfacesQuery, "mac_table": MacQuery, "arp_table": ArpQuery,
    "routes": RoutesQuery, "ospf_interfaces": PortsQuery,
}

Handler = Callable[[Request, Engine], Awaitable[BaseModel | dict[str, Any]]]


def parse(model: type[Query], request: Request) -> Any:
    """A route's query parameters, as its model takes them: a list parameter is given once for each value."""
    lists = {name for name, field in model.model_fields.items() if get_origin(field.annotation) is list}
    params = request.query_params
    return validated(model, {key: params.getlist(key) if key in lists else params[key] for key in params})


async def parse_body(model: type[Query], request: Request) -> Any:
    """A command's JSON body, as its model takes it."""
    takes = ", ".join(model.model_fields)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise RequestError(f"Send the command as JSON (Content-Type: application/json), with {takes}.")
    try:
        given = await request.json()
    except ValueError:
        raise RequestError(f"The body isn't JSON. Send an object with {takes}.") from None
    if not isinstance(given, dict):
        raise RequestError(f"Send an object with {takes}.")
    return validated(model, given)


def validated(model: type[Query], given: dict[str, Any]) -> Any:
    """What a route was given, as its model takes it, or a RequestError that says what it takes."""
    try:
        return model.model_validate(given)
    except ValidationError as error:
        takes = ", ".join(model.model_fields) or "no parameters"
        problems = []
        for problem in error.errors():
            where = ".".join(str(part) for part in problem["loc"])
            if problem["type"] == "extra_forbidden":
                problems.append(f"{where} isn't a parameter here; the route takes {takes}.")
            else:
                problems.append(f"{where}: {problem['msg']}." if where else f"{problem['msg'].removeprefix('Value error, ')}")
        raise RequestError(" ".join(problems)) from None


def refusal(message: str, status: int) -> JSONResponse:
    return JSONResponse(Refusal(error=message).model_dump(mode="json"), status_code=status, headers=HEADERS)


def unadmitted(refused: Refused) -> JSONResponse:
    """
    The answer to a request without a login: 401 asks for a bearer token, 403 says the login has no role, and 503 says
    the issuer can't be asked.
    """
    response = refusal(refused.message, refused.status)
    if refused.status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


def build_api(engine: Engine, access: str | Access, shared: SharedReads | None = None) -> Starlette:
    """
    Build the API on an engine, for requests access admits: a token alone stands for
    that token as a bearer token or the page's cookie. It shares devices' answers
    through shared: by default, for one poll interval. Mount it at /api/v1, or serve
    it alone.
    """
    if shared is None:
        shared = SharedReads(engine.statistics.interval if engine.statistics else DEFAULT_MAX_AGE)
    # Imported here, since the contract names this module's Refusal.
    from netgpt.contract import schema as written

    if isinstance(access, str):
        access = Access(access, cookie=COOKIE)
    schema = written()

    async def respond(request: Request, handler: Handler, reader: Engine) -> Response:
        """The handler's record, or the refusal that says why there isn't one."""
        try:
            caller = await access.admit(request)
        except Refused as refused:
            return unadmitted(refused)
        try:
            # The engine checks who is asking before it runs a command.
            with asking(caller):
                found = await handler(request, reader)
        except Forbidden as error:
            return refusal(str(error), 403)
        except REFUSED as error:
            return refusal(str(error), 400)
        except UNSUPPORTED as error:
            return refusal(str(error), 501)
        except FAILED as error:
            return refusal(str(error), 502)
        except UNAVAILABLE as error:
            return refusal(str(error), 503)
        body = found.model_dump(mode="json") if isinstance(found, BaseModel) else found
        return JSONResponse(body, headers=HEADERS)

    def route(path: str, handler: Handler) -> Route:
        """A read: GET, through shared answers unless the request asks for no-cache."""

        async def answer(request: Request) -> Response:
            live = "no-cache" in request.headers.get("cache-control", "").lower()
            reader = engine if live else engine.reading(shared)
            response = await respond(request, handler, reader)
            if response.status_code == 200:
                response.headers["Age"] = str(0 if reader.oldest is None else max(0, math.floor(shared.clock() - reader.oldest)))
            return response

        return Route(path, answer)

    def command(path: str, handler: Handler) -> Route:
        """A command: POST, run every time by the engine itself, never from a shared answer."""

        async def answer(request: Request) -> Response:
            return await respond(request, handler, engine)

        return Route(path, answer, methods=["POST"])

    async def devices(request: Request, engine: Engine) -> BaseModel:
        parse(Query, request)
        return await engine.described()

    async def topology(request: Request, engine: Engine) -> BaseModel:
        asked = parse(FocusedQuery, request)
        return await engine.at(asked.at).topology(asked.plane, asked.layer, asked.network_instance, asked.focus or None)

    async def path(request: Request, engine: Engine) -> BaseModel:
        asked = parse(PathQuery, request)
        return await engine.at(asked.at).forwarding_path(asked.source, asked.destination, asked.network_instance)

    async def view(request: Request, engine: Engine) -> BaseModel:
        asked = parse(ViewQuery, request)
        ends = (asked.source, asked.destination) if asked.source and asked.destination else None
        return await engine.at(asked.at).view(
            asked.title, asked.focus, asked.highlight, None, asked.plane, asked.layer, asked.network_instance, ends
        )

    async def table(request: Request, engine: Engine) -> BaseModel:
        name = request.path_params["table"]
        if name not in TABLES:
            raise RequestError(f"There's no table called {name!r}. The tables are {', '.join(TABLES)}.")
        asked = parse(TABLE_QUERIES.get(name, TableQuery), request)
        # A filter not given is an empty list here, and None to the engine: every row.
        given = {key: (value or None) if isinstance(value, list) else value for key, value in asked.model_dump().items()}
        return await getattr(engine.at(given.pop("at")), name)(given.pop("device"), **given)

    async def traffic(request: Request, engine: Engine) -> BaseModel:
        asked = parse(TrafficQuery, request)
        found = await engine.traffic(asked.device or None, asked.minutes, asked.interface or None)
        return Traffic(interval=engine.poller().interval, minutes=asked.minutes, ports=found.items, errors=found.errors)

    async def chart(request: Request, engine: Engine) -> BaseModel:
        asked = parse(ChartQuery, request)
        return await engine.chart(asked.title or ", ".join(asked.port), asked.port, asked.metric, asked.minutes)

    async def changes(request: Request, engine: Engine) -> BaseModel:
        asked = parse(ChangesQuery, request)
        return await engine.changes(asked.device or None, asked.minutes, asked.table or None)

    async def events(request: Request, engine: Engine) -> BaseModel:
        asked = parse(EventsQuery, request)
        return await engine.events(asked.device or None, asked.minutes)

    async def contract_schema(request: Request, engine: Engine) -> dict[str, Any]:
        parse(Query, request)
        return schema

    async def show(request: Request, engine: Engine) -> BaseModel:
        asked = await parse_body(ShowBody, request)
        return await engine.show(asked.device, asked.command)

    async def ping(request: Request, engine: Engine) -> BaseModel:
        asked = await parse_body(PingBody, request)
        return await engine.ping(asked.device, asked.destination, asked.count, asked.network_instance)

    async def ping_sweep(request: Request, engine: Engine) -> BaseModel:
        asked = await parse_body(SweepBody, request)
        found = await engine.ping_sweep(asked.network, asked.device, asked.network_instance, asked.count, asked.timeout)
        return Collection[PingResult](items=found)

    routes = [route("/devices", devices), route("/topology", topology), route("/path", path), route("/view", view)]
    routes.append(route("/tables/{table}", table))
    # Traffic, charts, and events are the poller's, so an engine that doesn't poll has none, as its MCP server has no
    # tools for traffic and charts.
    if engine.statistics is not None:
        routes += [route("/traffic", traffic), route("/chart", chart), route("/events", events)]
    # So is the history of the tables, which the poller keeps unless told not to.
    if engine.statistics is not None and engine.statistics.history:
        routes.append(route("/changes", changes))
    routes.append(route("/schema", contract_schema))
    commands = [command("/show", show), command("/ping", ping), command("/ping_sweep", ping_sweep)]
    reads = ", ".join(route.path.lstrip("/") for route in routes)
    runs = ", ".join(route.path.lstrip("/") for route in commands)

    async def not_a_route(request: Request, error: Exception) -> Response:
        if isinstance(error, HTTPException) and error.status_code == 405:
            answers = "POST" if "POST" in (error.headers or {}).get("Allow", "") else "GET"
            return refusal(f"{request.method} isn't served at {request.url.path}: it answers {answers}.", 405)
        return refusal(f"There's no route {request.url.path}. The reads (GET) are {reads}; the commands (POST) are {runs}.", 404)

    return Starlette(routes=routes + commands, exception_handlers={404: not_a_route, 405: not_a_route})
