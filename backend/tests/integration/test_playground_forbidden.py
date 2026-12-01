"""Spec 023 task 43: every playground message and route, asked by everyone who may not (plan.md
"Contracts", test strategy AC-5). FR-5, FR-15; AC-5, AC-15.

`ROUTES` and `MESSAGES` name who may; they are compared with the app's own lists, so whatever is
added later without an entry fails here. A real database, the real app and the real test machine.
"""

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import wraps
from itertools import product
from typing import Any

import asyncpg
import httpx
import itsdangerous
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from app import db as app_db
from app.main import create_app
from app.playground import pages, repo, service, socket
from app.playground.machine import Machine, PtyChannel
from app.playground.routes import ViewRoutes
from tests.integration.playground_app import (
    COOKIE_KEY,
    SESSIONS,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    machine,
    playground_config,
    playground_env,
)
from tests.integration.test_playground_proxy import server, sh
from tests.integration.test_playground_ws_pages import VIEW, View, Web, _allow, _in, _serving

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
ROB = signed_in("rob-sub", "admin", name="Rob")
PAT = signed_in("pat-sub", "editor", name="Pat")
WES = signed_in("wes-sub", "editor", name="Wes")
RIA = signed_in("ria-sub", "editor", name="Ria")
NIA = signed_in("nia-sub", "editor", name="Nia")

# Each of them alone makes a request another site's.
CROSS_SITE = [
    {"origin": "https://evil.example"},
    {"origin": "null"},
    {"origin": "http://testserver:81"},
    {"sec-fetch-site": "cross-site"},
    {"sec-fetch-site": "same-site"},
]

# --- who ----------------------------------------------------------------------------------------

ADMIN = "admin in the session"
OUTSIDE = "admin in another session"
REMOVED_ADMIN = "removed admin"
TYPISTS = {"allowed guest", "allowed account"}
ADMINS = {ADMIN, OUTSIDE, REMOVED_ADMIN}
EVERYONE = {
    *ADMINS,
    *TYPISTS,
    "watching guest",
    "watching account",
    "removed guest",
    "removed account",
    "typist of another session",
    "account that never joined",
    "signed out",
    "unknown token",
    "forged cookie",
    "expired admin",
}


def _cookie(key: str, expires: int) -> dict[str, str]:
    claims = {"sub": "ada-sub", "name": "Ada", "roles": ["admin"], "exp": time.time() + expires}
    data = base64.b64encode(json.dumps(claims).encode())
    return {"cookie": f"collab_session={itsdangerous.TimestampSigner(key).sign(data).decode()}"}


@dataclass
class Cast:
    """Everyone's credentials, and the sockets of those who are in a session."""

    headers: dict[str, dict[str, str]] = field(default_factory=dict)
    views: dict[str, View] = field(default_factory=dict)
    # Those who are no longer in the session, as the server knew them.
    removed: dict[str, service.Connection] = field(default_factory=dict)
    ids: dict[str, str] = field(default_factory=dict)


def _token(view: View) -> dict[str, str]:
    return {"x-rejoin-token": view.welcome["you"]["rejoin_token"]}


@contextmanager
def _cast(
    client: TestClient, session: repo.PlaygroundSession, other: repo.PlaygroundSession
) -> Iterator[Cast]:
    cast = Cast()
    cast.headers |= {
        "account that never joined": NIA,
        "signed out": {},
        "unknown token": {"x-rejoin-token": "unknown"},
        "forged cookie": _cookie("not-" + COOKIE_KEY, 3600),
        "expired admin": _cookie(COOKIE_KEY, -1),
    }
    with ExitStack() as stack:

        def enter(
            who: str,
            invite: str,
            name: str | None = None,
            headers: dict[str, str] | None = None,
        ) -> View:
            # A copy: the test client adds to it.
            view = stack.enter_context(_in(client, invite, name, headers=dict(headers or {})))
            cast.views[who] = view
            cast.headers[who] = headers or _token(view)
            cast.ids[who] = view.id
            return view

        ada = enter(ADMIN, session.invite_id, headers=ADA)
        for who, name, headers in (
            ("removed guest", "Rex", None),
            ("removed account", None, RIA),
            (REMOVED_ADMIN, None, ROB),
        ):
            gone = enter(who, session.invite_id, name, headers)
            live = playground_of(client).live(session.id)
            cast.removed[who] = live.connections[uuid.UUID(gone.id)]
            ada.next("presence")
            if who != REMOVED_ADMIN:
                _allow(ada, gone)
            ada.send({"type": "remove", "participant_id": gone.id})
            assert gone.closed_with() == socket.CLOSE_REMOVED
            del cast.views[who]
        for who, name, headers in (
            ("allowed guest", "Gus", None),
            ("allowed account", None, PAT),
            ("watching guest", "Wim", None),
            ("watching account", None, WES),
        ):
            view = enter(who, session.invite_id, name, headers)
            if who in TYPISTS:
                _allow(ada, view)
        ben = enter(OUTSIDE, other.invite_id, headers=BEN)
        _allow(ben, enter("typist of another session", other.invite_id, "Ola"))
        assert cast.headers.keys() == EVERYONE
        yield cast


# --- the app ------------------------------------------------------------------------------------


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def unconfigured(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    for name in playground_env():
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def client(
    database_url: str,
    conn: asyncpg.Connection,
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    # What the app does on the machine by itself would hide what a request does.
    monkeypatch.setattr(pages, "POLL_SECONDS", 3600)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


@pytest.fixture
async def other(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ben-sub", "Ben")


async def _stored(conn: asyncpg.Connection) -> dict[str, list]:
    """Everything stored about playgrounds."""
    tables = ("session", "invite", "participant", "chat_message", "event")
    return {
        table: sorted(str(tuple(r)) for r in await conn.fetch(f"select * from playground_{table}"))  # noqa: S608
        for table in tables
    }


# --- the routes ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Route:
    allowed: set[str]
    # What the allowed are answered while no machine is configured.
    answer: int
    body: dict | None = None
    refused: frozenset[int] = frozenset({403})


_S = f"{SESSIONS}/{{invite}}"
_IN_SESSION = {ADMIN}

ROUTES: dict[tuple[str, str], Route] = {
    ("GET", "/api/playground/status"): Route(ADMINS, 200),
    ("GET", "/api/playground/events"): Route(ADMINS, 200),
    ("GET", SESSIONS): Route(ADMINS, 200),
    ("POST", SESSIONS): Route(ADMINS, 201),
    # Whoever has the link reads what it leads to.
    ("GET", _S): Route(EVERYONE, 200),
    ("GET", f"{_S}/chat"): Route(EVERYONE, 200),
    # 404: the message is another session's.
    ("DELETE", f"{_S}/chat/{{message_id}}"): Route(ADMINS, 404),
    ("POST", f"{_S}/reactivate"): Route(ADMINS, 409),
    ("POST", f"{_S}/connect"): Route(_IN_SESSION, 503, {"take_over": True}),
    ("POST", f"{_S}/reset"): Route(_IN_SESSION, 409),
    ("POST", f"{_S}/samples/restore"): Route(_IN_SESSION | TYPISTS, 409),
    ("POST", f"{_S}/disconnect"): Route(_IN_SESSION, 200),
    ("POST", f"{_S}/invite"): Route(_IN_SESSION, 200),
    ("DELETE", _S): Route(ADMINS, 204),
    # The same deletion from the profile page: 404 for what is not in one's list.
    ("DELETE", "/api/me/sessions/{kind}/{invite}"): Route(
        ADMINS, 204, refused=frozenset({401, 403, 404})
    ),
}
CHANGING = {key: route for key, route in ROUTES.items() if key[0] != "GET"}


def _routes(routes: list) -> Iterator[Any]:
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is None:
            yield route
        else:
            yield from _routes(included.routes)


def test_every_route_has_an_entry(unconfigured: TestClient) -> None:
    app = unconfigured.app
    assert isinstance(app, FastAPI)
    found, sockets = set(), set()
    for route in _routes(app.routes):
        path = getattr(route, "path", "")
        if isinstance(route, APIRoute) and (
            path.startswith("/api/playground") or path == "/api/me/sessions/{kind}/{invite}"
        ):
            found |= {(method, path) for method in route.methods}
        elif isinstance(route, APIWebSocketRoute) and path.startswith("/api/playground"):
            sockets.add(path)
        else:
            assert not path.startswith("/api/playground"), route
    assert found == ROUTES.keys()
    assert sockets == {f"{_S}/ws"}
    # Nothing is missing from that list because it is included in a way not looked at above.
    documented = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if path.startswith("/api/playground")
    }
    assert documented == {key for key in found if key[1].startswith("/api/playground")}
    # What answers before any route: the pages (below) and the cookie.
    assert [entry.cls for entry in app.user_middleware] == [ViewRoutes, SessionMiddleware]


def _ask(
    client: TestClient,
    key: tuple[str, str],
    invite: str,
    headers: dict[str, str],
    message_id: int = 1,
) -> httpx.Response:
    method, path = key
    client.cookies.clear()
    return client.request(
        method,
        path.format(invite=invite, message_id=message_id, kind="playground"),
        headers=headers,
        json=ROUTES[key].body,
    )


def _refuse_routes(
    client: TestClient, session: repo.PlaygroundSession, cast: Cast, message_id: int
) -> list[tuple]:
    """Whatever was not refused."""
    wrong: list[tuple] = []
    for (key, route), who in product(ROUTES.items(), sorted(EVERYONE)):
        if who not in route.allowed:
            answer = _ask(client, key, session.invite_id, cast.headers[who], message_id)
            if answer.status_code not in route.refused:
                wrong.append((key, who, answer.status_code))
    for key, origin in product(CHANGING, CROSS_SITE):
        if key[1].startswith("/api/playground"):
            for who in (ADMIN, "allowed guest"):
                headers = cast.headers[who] | origin
                answer = _ask(client, key, session.invite_id, headers, message_id)
                if (answer.status_code, answer.json()) != (403, {"code": "cross_site"}):
                    wrong.append((key, who, origin, answer.status_code))
    return wrong


async def _message(client: TestClient, conn: asyncpg.Connection, cast: Cast, who: str) -> int:
    view = cast.views[who]
    view.send({"type": "chat_send", "client_id": who, "text": "hello"})
    message_id: int = view.next("chat_message")["message"]["id"]
    return message_id


async def test_ac5_routes_answer_those_who_may_and_refuse_the_rest(
    unconfigured: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
) -> None:
    client = unconfigured
    with _cast(client, session, other) as cast:
        here = await _message(client, conn, cast, ADMIN)
        elsewhere = await _message(client, conn, cast, OUTSIDE)
        before = await _stored(conn)

        assert _refuse_routes(client, session, cast, here) == []
        assert await _stored(conn) == before

        wrong = []
        for (key, route), who in product(ROUTES.items(), sorted(EVERYONE)):
            if who in route.allowed:
                # Nothing that is still needed is deleted.
                target = session
                if key[0] == "DELETE" and route.answer == 204:
                    target = await repo.create_session(conn, "ada-sub", "Ada")
                current = await repo.list_invites(conn, target.id)
                found = await repo.get_session(conn, target.id)
                assert found is not None and found.invite_id in current
                answer = _ask(client, key, found.invite_id, cast.headers[who], elsewhere)
                if answer.status_code != route.answer:
                    wrong.append((key, who, answer.status_code))
        assert wrong == []
        rows = await conn.fetch("select removed_at from playground_chat_message")
        assert [row["removed_at"] for row in rows] == [None, None]


async def test_a_disconnect_that_waited_is_refused_if_the_admin_is_out_by_then(
    unconfigured: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
) -> None:
    """As connecting and resetting are."""
    client = unconfigured
    playground = playground_of(client)
    owner = service.Owner("playground", session.id, lambda _: _no_info())
    with (
        ThreadPoolExecutor() as pool,
        _in(client, session.invite_id, headers=dict(ADA)) as ada,
        _in(client, session.invite_id, headers=dict(BEN)) as ben,
    ):
        lock = playground._owner_lock  # noqa: SLF001
        on_app_loop(client, lock.acquire)
        try:
            playground.owner = owner
            waiting = pool.submit(
                _ask, client, ("POST", f"{_S}/disconnect"), session.invite_id, ADA
            )
            async with asyncio.timeout(5):
                while not lock._waiters:  # noqa: ASYNC110, SLF001
                    await asyncio.sleep(0.01)
            ben.send({"type": "remove", "participant_id": ada.id})
            assert ada.closed_with() == socket.CLOSE_REMOVED
        finally:
            on_app_loop(client, _release, lock)
        assert waiting.result(10).status_code == 403
        assert playground.owner is owner
        kinds = [event.kind for event in await repo.list_events(conn)]
        assert "disconnected" not in kinds
        playground.owner = None


async def _no_info() -> None:
    return None


async def _release(lock: Any) -> None:
    lock.release()


# --- the socket ---------------------------------------------------------------------------------


def _payloads(target: str) -> dict[str, dict]:
    """A message of each type that does something if it is let through."""
    return {
        "chat_send": {"client_id": "c", "text": "hi"},
        "chat_send_gif": {"client_id": "c", "gif_id": "1"},
        "gif_search": {"request_id": "r", "q": ""},
        "open_terminal": {},
        "close_terminal": {"n": 1},
        "rename_terminal": {"n": 1, "name": "taken"},
        "input": {"n": 1, "data": "typed\n"},
        "resize": {"n": 1, "cols": 33, "rows": 11},
        "open_page": {"port": 8080, "path": "/"},
        "page_path": {"port": 8080, "path": "/moved"},
        "close_page": {"port": 8080},
        "allow": {"participant_id": target},
        "withdraw": {"participant_id": target},
        "remove": {"participant_id": target},
    }


WATCHER_MESSAGES = {"chat_send", "chat_send_gif", "gif_search"}
WATCHERS = {"watching guest", "watching account"}
MESSAGES: dict[str, set[str]] = {
    **dict.fromkeys(WATCHER_MESSAGES, {ADMIN, *TYPISTS, *WATCHERS}),
    **dict.fromkeys(
        (
            "open_terminal",
            "close_terminal",
            "rename_terminal",
            "input",
            "resize",
            "open_page",
            "page_path",
            "close_page",
        ),
        {ADMIN, *TYPISTS},
    ),
    **dict.fromkeys(("allow", "withdraw", "remove"), {ADMIN}),
}


def test_every_message_has_an_entry() -> None:
    assert socket.MESSAGES.keys() == MESSAGES.keys() == _payloads("").keys()


def _refusals(view: View, message: dict) -> list[str]:
    view.send(message)
    view.send({"type": 1})  # unreadable: marks the end
    codes = []
    while (code := view.next("error")["code"]) != "invalid":
        codes.append(code)
    return codes


def _refuse_messages(
    client: TestClient, session: repo.PlaygroundSession, cast: Cast
) -> list[tuple]:
    wrong: list[tuple] = []
    targets = [cast.ids[who] for who in ("allowed guest", "watching guest", ADMIN)]
    for who in sorted(cast.views.keys() - {OUTSIDE, "typist of another session"}):
        view = cast.views[who]
        for target in [*targets, view.id]:
            for kind, payload in _payloads(target).items():
                if who in MESSAGES[kind]:
                    continue
                for extra in ({}, {"role": "admin", "name": "Ada"}):
                    codes = _refusals(view, {"type": kind, **payload, **extra})
                    if codes != ["forbidden"]:
                        wrong.append((kind, who, codes))
    # A removed participant's socket is closed; this is what it sends in that moment.
    live = playground_of(client).live(session.id)
    for who, connection in cast.removed.items():
        sent: list[dict] = []
        connection.send = sent.append  # type: ignore[method-assign]
        for target, kind in product(targets, MESSAGES):
            text = json.dumps({"type": kind, **_payloads(target)[kind]})
            ctx = socket.Context(
                connection.websocket,  # type: ignore[arg-type]
                client.app.state.pool,  # type: ignore[attr-defined]
                playground_of(client),
                live,
                connection,
            )
            sent.clear()
            on_app_loop(client, socket._handle_text, ctx, text)  # noqa: SLF001
            if sent != [{"type": "error", "code": "forbidden"}]:
                wrong.append((kind, who, list(sent)))
    # Elsewhere they may, but not here.
    for who, refusals in (
        (OUTSIDE, {"not_connected", "invalid"}),
        ("typist of another session", {"not_connected", "invalid", "forbidden"}),
    ):
        view = cast.views[who]
        for target, kind in product(targets, MESSAGES.keys() - WATCHER_MESSAGES):
            if kind in ("allow", "withdraw", "remove") or target == targets[0]:
                view.settled()
                view.send({"type": kind, **_payloads(target)[kind]})
                code = view.next("error")["code"]
                if code not in refusals:
                    wrong.append((kind, who, code))
    return wrong


def _refuse_sockets(
    client: TestClient, session: repo.PlaygroundSession, retired: str, cast: Cast
) -> list[tuple]:
    wrong: list[tuple] = []
    for who, origin in product(sorted(EVERYONE), CROSS_SITE):
        headers = cast.headers[who] | origin
        token = headers.get("x-rejoin-token", "")
        url = f"{SESSIONS}/{session.invite_id}/ws?name=Eve&rejoin={token}"
        try:
            with client.websocket_connect(url, headers=headers):
                wrong.append((who, origin))
        except WebSocketDisconnect:
            pass
    # The old link is closed to those who are not in the session (FR-4).
    for who in sorted(EVERYONE - {ADMIN} - TYPISTS - WATCHERS):
        headers = cast.headers[who]
        token = headers.get("x-rejoin-token", "")
        url = f"{SESSIONS}/{retired}/ws?name=Eve&rejoin={token}"
        with client.websocket_connect(url, headers=dict(headers)) as ws:
            code = View(ws, {"you": {"participant_id": ""}}).closed_with()
        if code != socket.CLOSE_NOT_FOUND:
            wrong.append((who, "retired", code))
    return wrong


async def test_ac5_who_comes_back_after_removal_is_a_watcher(
    unconfigured: TestClient,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
) -> None:
    with _cast(unconfigured, session, other) as cast:
        for who in ("watching guest", "watching account"):  # room for them
            ada = cast.views[ADMIN]
            ada.send({"type": "remove", "participant_id": cast.ids[who]})
            assert cast.views.pop(who).closed_with() == socket.CLOSE_REMOVED
        for who in ("removed guest", "removed account"):
            headers = cast.headers[who]
            with joined(
                unconfigured,
                session.invite_id,
                "Rex",
                rejoin=headers.get("x-rejoin-token"),
                headers=dict(headers),
            ) as (sock, welcome):
                assert welcome["you"]["role"] == "watcher"
                view = View(sock.ws, welcome)
                for kind in MESSAGES.keys() - WATCHER_MESSAGES:
                    message = {"type": kind, **_payloads(view.id)[kind]}
                    assert view.refusal(message) == "forbidden", (who, kind)


# --- nothing reaches the machine ----------------------------------------------------------------

# Arguments without process ids: those of the look itself are the same each time.
_LOOK = r"""
cd
ps -o user,args | grep '^playgrou' | sort
find . -xdev | sort; find . -xdev -type f -print0 | sort -z | xargs -0r md5sum
docker ps -a --no-trunc --format '{{.ID}} {{.Names}} {{.State}}'; docker image ls -aq --no-trunc
docker volume ls -q; docker network ls -q; docker logs web
"""


@pytest.fixture
def reached(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the app asks of the machine; it is done all the same."""
    calls: list[str] = []

    def watched(owner: type, name: str) -> None:
        real = getattr(owner, name)

        @wraps(real)
        def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            if owner is PtyChannel or self is playground_of(client).machine:
                calls.append(name)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    for name in ("run", "pty", "put_tree", "forward", "close_forward", "connect", "close"):
        watched(Machine, name)
    for name in ("write", "resize", "hangup"):
        watched(PtyChannel, name)
    return calls


async def test_ac5_nothing_refused_reaches_the_machine(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
    reached: list[str],
) -> None:
    await sh(machine, f"{server('web', 8080)}; until docker logs web | grep -q READY; do :; done")
    with _cast(client, session, other) as cast, _serving(client) as address:
        ada, gus = cast.views[ADMIN], cast.views["allowed guest"]
        answer = _ask(client, ("POST", f"{_S}/connect"), session.invite_id, ADA)
        assert answer.status_code == 200
        ada.next("machine", machine="up", connected=True)
        await sh(machine, "until test -d ~/samples; do sleep .05; done")
        ada.send({"type": "open_terminal"})
        ada.next("terminal_opened", n=1)
        await sh(machine, "rm -f ~/typed")  # an earlier run's would end the wait below early
        ada.send({"type": "input", "n": 1, "data": "stty -echo; cat > ~/typed\n"})
        await sh(machine, "until test -e ~/typed; do sleep .05; done")
        gus.next("ports", ports=[{"port": 8080, "container": "web"}])
        url = gus.open(8080)
        web = Web(address)
        assert web.get(url).status == 200
        here = await _message(client, conn, cast, ADMIN)
        retired = session.invite_id
        answer = _ask(client, ("POST", f"{_S}/invite"), retired, ADA)
        found = await repo.get_session(conn, session.id)
        assert found is not None and found.invite_id != retired
        # Only the look at the list of ports, which is the app's own, would come by itself.
        seen, stored = await sh(machine, _LOOK), await _stored(conn)
        reached.clear()

        wrong = _refuse_routes(client, found, cast, here)
        wrong += _refuse_messages(client, found, cast)
        wrong += _refuse_sockets(client, found, retired, cast)

        assert wrong == []
        assert reached == []
        assert await sh(machine, _LOOK) == seen
        assert await _stored(conn) == stored
        assert web.get(url).status == 200  # the typist's page is still theirs

        # All of this would have shown.
        gus.send({"type": "input", "n": 1, "data": "typed\n"})
        await sh(machine, "until grep -qx typed ~/typed; do sleep .05; done")
        assert "write" in reached
        gus.send({"type": "open_terminal"})
        gus.next("terminal_opened", n=2)
        assert "pty" in reached
        assert await sh(machine, _LOOK) != seen


# --- the pages ----------------------------------------------------------------------------------

METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"]


def _refuse_page(web: Web, url: str, cast: Cast) -> list[tuple]:
    """Whatever the page's address answers but `revoked`, whoever asks."""
    wrong: list[tuple] = []
    token = url.split(VIEW)[1].strip("/")
    paths = ["", "style.css", "?x=1", "..%2f", "%2e%2e%2f", "../../status"]
    # With every credential there is, and without.
    for method, who in product(METHODS, [ADMIN, "allowed account", "signed out"]):
        answer = web.get(url, method=method, headers=cast.headers[who])
        if answer.status != 403:
            wrong.append((method, who, answer.status))
    for path in paths:
        answer = web.get(url, path)
        if answer.status != 403:
            wrong.append((path, answer.status))
    for odd in (f"{VIEW}{token}", f"{VIEW}%2e/{token}/", f"{VIEW}/{token}/", VIEW):
        answer = web.get(odd)
        if answer.status != 403:
            wrong.append((odd.replace(token, "<token>"), answer.status))
    for who in (ADMIN, "signed out"):
        address = f"ws://{web.address[0]}:{web.address[1]}{VIEW}{token}/echo"
        try:
            with connect(address, proxy=None, additional_headers=cast.headers[who]):
                wrong.append(("socket", who))
        except InvalidStatus as refused:
            if refused.response.status_code != 403:
                wrong.append(("socket", who, refused.response.status_code))
    return wrong


async def test_ac15_a_page_is_refused_on_every_method_and_socket_once_the_permission_ended(
    client: TestClient,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    await sh(machine, f"{server('web', 8080)}; until docker logs web | grep -q READY; do :; done")
    with _cast(client, session, other) as cast, _serving(client) as address:
        web = Web(address)
        ada, gus, pat = (cast.views[w] for w in (ADMIN, "allowed guest", "allowed account"))
        connect_key = ("POST", f"{_S}/connect")
        assert _ask(client, connect_key, session.invite_id, ADA).status_code == 200
        gus.next("ports", ports=[{"port": 8080, "container": "web"}])

        async def ended(what: str, url: str) -> None:
            log = await sh(machine, "docker logs web")
            assert _refuse_page(web, url, cast) == [], what
            assert await sh(machine, "docker logs web") == log, what

        await ended("never given", f"{VIEW}{'A' * 43}/")

        first = gus.open(8080)
        assert web.get(first).status == 200
        second = gus.open(8080)
        assert web.get(second).status == 200
        await ended("opened again", first)

        gus.send({"type": "close_page", "port": 8080})
        gus.settled()
        await ended("closed", second)

        url = gus.open(8080)
        assert web.get(url).status == 200
        ada.send({"type": "withdraw", "participant_id": gus.id})
        gus.next("role", role="watcher")
        await ended("withdrawn", url)

        url, admins = pat.open(8080), ada.open(8080)
        assert web.get(url).status == web.get(admins).status == 200
        ada.send({"type": "remove", "participant_id": pat.id})
        assert pat.closed_with() == socket.CLOSE_REMOVED
        await ended("removed", url)
        assert web.get(admins).status == 200

        answer = _ask(client, ("POST", f"{_S}/disconnect"), session.invite_id, ADA)
        assert answer.status_code == 200
        await ended("disconnected", admins)
        assert _ask(client, connect_key, session.invite_id, ADA).status_code == 200
        ada.next("machine", machine="up", connected=True)
        await ended("connected again", admins)
