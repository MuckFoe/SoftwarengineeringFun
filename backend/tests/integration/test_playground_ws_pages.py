"""Spec 023 task 34: pages on the playground socket and the view routes (plan.md "Contracts",
"Pages and their isolation" 4). FR-5, FR-7, FR-13 to FR-15, FR-19; AC-5, AC-13 to AC-16, AC-19,
AC-28.

A real database, the real app behind a real server, and real containers on the real test machine.
"""

import asyncio
import http.client
import json
import logging
import socket as sockets
import time
from collections.abc import AsyncIterator, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from app import clock
from app import db as app_db
from app.asgi import build_app
from app.main import create_app
from app.playground import pages, repo, service
from app.playground.config import load_playground_config
from app.playground.machine import Machine, MachineDown
from tests.integration.playground_app import (
    SESSIONS,
    Socket,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import clean, connected, playground_env
from tests.integration.test_playground_proxy import server, sh
from tests.integration.test_playground_proxy_ws import ws_server

ADA = signed_in("ada-sub", "admin", name="Ada")
BEA = signed_in("bea-sub", "admin", name="Bea")

WEB, WS, DEAD = 8080, 8081, 8082
VIEW = "/api/playground/view/"
# The time a stream may outlive the permission; more than a tick.
END_SECONDS = 2


# --- the machine --------------------------------------------------------------------------------


def _apart[T](work: Coroutine[Any, Any, T]) -> T:
    """Runs it on a loop of its own."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, work).result()


async def _with_machine(script: str, *, fresh: bool = False) -> str:
    machine = Machine(load_playground_config(playground_env()))
    try:
        await connected(machine)
        if fresh:
            await clean(machine)
        return await sh(machine, script)
    finally:
        await machine.close()


def _run(script: str) -> str:
    return _apart(_with_machine(script))


@pytest.fixture(scope="module", autouse=True)
def containers() -> Iterator[None]:
    _apart(
        _with_machine(
            f"{server('web', WEB)}; {ws_server('ws', WS)}; "
            "for n in web ws; do until docker logs $n | grep -q READY; do sleep .05; done; done",
            fresh=True,
        )
    )
    yield
    _run("docker rm -f web ws > /dev/null")


def _requests(name: str = "web") -> list[str]:
    return _run(f"docker logs {name}").splitlines()


# --- the app ------------------------------------------------------------------------------------


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    return db


@pytest.fixture
async def client(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(service, "TICK_SECONDS", 0.1)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


@pytest.fixture
def web(client: TestClient) -> Iterator["Web"]:
    with _serving(client) as address:
        with ExitStack() as open_streams:
            yield Web(address, open_streams)


@contextmanager
def _serving(client: TestClient) -> Iterator[tuple[str, int]]:
    """The same app behind uvicorn: the test client neither streams nor keeps paths as they are."""
    listening = sockets.socket()
    listening.bind(("127.0.0.1", 0))
    config = uvicorn.Config(client.app, lifespan="off", log_config=None)
    running = uvicorn.Server(config)
    assert client.portal is not None
    task = client.portal.start_task_soon(running._serve, [listening])
    while not running.started:
        time.sleep(0.01)
    try:
        yield listening.getsockname()
    finally:
        running.should_exit = running.force_exit = True
        task.result(timeout=10)


class Answer:
    def __init__(self, answer: http.client.HTTPResponse) -> None:
        self.status = answer.status
        self.headers = answer.headers
        self.text = answer.read().decode("latin-1")

    def code(self) -> tuple[int, str]:
        _, found, rest = self.text.partition('data-code="')
        assert found, self.text[:200]
        assert self.headers["content-security-policy"].startswith("sandbox allow-scripts")
        return self.status, rest.partition('"')[0]


class Stream:
    """An answer without an end."""

    def __init__(self, connection: http.client.HTTPConnection) -> None:
        self.connection = connection
        self.answer = connection.getresponse()
        assert self.answer.status == 200
        assert self.answer.fp.readline()  # the first chunk

    def close(self) -> None:
        self.answer.close()
        self.connection.close()

    def ended(self, within: float = END_SECONDS) -> bool:
        deadline = time.monotonic() + within
        self.answer.fp.raw._sock.settimeout(within)  # noqa: SLF001
        try:
            while self.answer.fp.readline():
                if time.monotonic() > deadline:
                    return False
        except TimeoutError:
            return False
        except OSError:
            pass
        return True


class Web:
    """Requests as a container's page makes them: nothing but the address."""

    def __init__(self, address: tuple[str, int], open_streams: ExitStack | None = None) -> None:
        self.address = address
        self._open_streams = open_streams

    def _ask(self, target: str, method: str, **kwargs: Any) -> http.client.HTTPConnection:
        connection = http.client.HTTPConnection(*self.address, timeout=15)
        connection.request(method, target, **kwargs)
        return connection

    def get(self, view_url: str, path: str = "", method: str = "GET", **kwargs: Any) -> Answer:
        connection = self._ask(urlsplit(view_url).path + path, method, **kwargs)
        try:
            return Answer(connection.getresponse())
        finally:
            connection.close()

    def stream(self, view_url: str) -> Stream:
        stream = Stream(self._ask(urlsplit(view_url).path + "endless", "GET"))
        assert self._open_streams is not None
        self._open_streams.callback(stream.close)
        return stream

    def ws(self, view_url: str) -> ClientConnection:
        url = f"ws://{self.address[0]}:{self.address[1]}{urlsplit(view_url).path}echo"
        return connect(url, origin="null", proxy=None, close_timeout=1)  # type: ignore[arg-type]


class View(Socket):
    """A participant."""

    def __init__(self, ws: Any, welcome: dict) -> None:
        super().__init__(ws)
        self.id: str = welcome["you"]["participant_id"]
        self.welcome = welcome
        self.seen: list[dict] = []

    def json(self) -> dict:
        while True:
            frame = self.ws.receive()
            self.ws._raise_on_close(frame)  # noqa: SLF001
            if frame.get("text") is not None:
                message: dict = json.loads(frame["text"])
                self.seen.append(message)
                return message

    def of(self, kind: str) -> list[dict]:
        return [message for message in self.seen if message["type"] == kind]

    def open(self, port: int = WEB, path: str = "/") -> str:
        self.send({"type": "open_page", "port": port, "path": path})
        while (message := self.json())["type"] != "page_ready":
            assert message["type"] != "error", message
        assert message.keys() == {"type", "port", "view_url"}
        assert message["port"] == port
        url: str = message["view_url"]
        return url

    def refusal(self, message: dict) -> str:
        self.send(message)
        code: str = self.next("error")["code"]
        return code

    def settled(self) -> None:
        self.send({"type": "no_such_message"})
        self.next("error", code="forbidden")


@contextmanager
def _in(client: TestClient, invite: str, name: str | None = None, **how: Any) -> Iterator[View]:
    with joined(client, invite, name, **how) as (sock, welcome):
        yield View(sock.ws, welcome)


def _post(
    client: TestClient,
    session: repo.PlaygroundSession,
    action: str,
    headers: dict[str, str] = ADA,
    **body: Any,
) -> None:
    client.cookies.clear()
    url = f"{SESSIONS}/{session.invite_id}/{action}"
    answer = client.post(url, headers=headers, json=body or None)
    assert answer.status_code == 200, answer.text


def _connect(
    client: TestClient,
    session: repo.PlaygroundSession,
    admin: View,
    headers: dict[str, str] = ADA,
) -> None:
    _post(client, session, "connect", headers, take_over=False)
    admin.next("machine", machine="up", connected=True)


def _allow(admin: View, who: View) -> None:
    admin.send({"type": "allow", "participant_id": who.id})
    for view in (admin, who):
        view.next("role", participant_id=who.id, role="typist")


def _page(who: View, port: int, path: str) -> dict:
    return {"participant_id": who.id, "port": port, "path": path}


# --- AC-13, AC-14: opening ----------------------------------------------------------------------


async def test_ac14_everyone_sees_port_and_path_and_only_the_requester_gets_the_address(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        assert (ada.welcome["pages"], ada.welcome["ports"]) == ([], [])
        _connect(client, session, ada)
        ports = [{"port": WEB, "container": "web"}, {"port": WS, "container": "ws"}]
        for view in (ada, gus, wim):
            assert view.next("ports") == {"type": "ports", "ports": ports}
        _allow(ada, gus)

        mine = ada.open(WEB, "/about?x=1")
        for view in (gus, wim):
            assert view.next("pages")["pages"] == [_page(ada, WEB, "/about?x=1")]
        theirs = gus.open(WEB)
        both = [_page(ada, WEB, "/about?x=1"), _page(gus, WEB, "/")]
        for view in (ada, wim):
            assert view.next("pages", pages=both)
        assert mine != theirs
        assert mine.startswith(f"http://testserver{VIEW}")
        assert mine.endswith("/")
        for url in (mine, theirs):
            shown = web.get(url)
            assert shown.status == 200
            assert f"{urlsplit(url).path}about" in shown.text

        ada.send({"type": "page_path", "port": WEB, "path": "/next"})
        now = [_page(ada, WEB, "/next"), _page(gus, WEB, "/")]
        for view in (ada, gus, wim):
            assert view.next("pages", pages=now)
        with _in(client, session.invite_id, "Late") as late:
            assert (late.welcome["pages"], late.welcome["ports"]) == (now, ports)

        # Opening again gives a new address and ends the old one.
        again = ada.open(WEB, "/next")
        assert web.get(mine).code() == (403, "revoked")
        ada.send({"type": "close_page", "port": WEB})
        wim.next("pages", pages=[_page(gus, WEB, "/")])
        assert web.get(again).code() == (403, "revoked")
        assert web.get(theirs).status == 200
        for view in (ada, gus, wim):
            view.settled()
        assert (len(ada.of("page_ready")), len(gus.of("page_ready"))) == (2, 1)
        assert wim.of("page_ready") == wim.of("page_revoked") == []
        assert all(mine not in json.dumps(view.seen) for view in (gus, wim))


async def test_a_session_that_does_not_own_the_machine_sees_nothing(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    other = await repo.create_session(conn, "ada-sub", "Ada")
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, other.invite_id, headers=ADA) as elsewhere,
    ):
        assert ada.refusal({"type": "open_page", "port": WEB, "path": "/"}) == "not_connected"
        _connect(client, session, ada)
        ada.open()
        for message in (
            {"type": "open_page", "port": WEB, "path": "/"},
            {"type": "page_path", "port": WEB, "path": "/"},
            {"type": "close_page", "port": WEB},
        ):
            assert elsewhere.refusal(message) == "not_connected", message
        with _in(client, other.invite_id, "Late") as late:
            assert (late.welcome["pages"], late.welcome["ports"]) == ([], [])
        assert elsewhere.of("ports") == elsewhere.of("pages") == []


async def test_ac13_the_list_follows_the_containers(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("POLL_SECONDS", "CACHE_SECONDS"):
        monkeypatch.setattr(pages, name, 0.2)
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        ada.next("ports")
        _run(f"docker run -d --name brief -p {DEAD}:8000 python:3.12-alpine sleep 60 > /dev/null")
        try:
            assert {"port": DEAD, "container": "brief"} in ada.next("ports")["ports"]
            url = ada.open(DEAD)
        finally:
            _run("docker rm -f brief > /dev/null")
        assert DEAD not in [p["port"] for p in ada.next("ports")["ports"]]
        assert web.get(url).code() == (404, "port_not_published")
        answer = ada.refusal({"type": "open_page", "port": DEAD, "path": "/"})
        assert answer == "port_not_published"


# --- AC-15: whose page it is --------------------------------------------------------------------


async def test_ac15_allowing_lets_the_page_load_and_withdrawing_ends_it_at_once(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
    ):
        _connect(client, session, ada)
        kept = ada.open(WEB)
        assert web.get(f"{VIEW}{'x' * 43}/").code() == (403, "revoked")
        assert gus.refusal({"type": "open_page", "port": WEB, "path": "/"}) == "forbidden"

        _allow(ada, gus)
        url, ws_url = gus.open(WEB), gus.open(WS)
        assert web.get(url).status == 200
        stream, others = web.stream(url), web.stream(kept)
        with web.ws(ws_url) as page:
            page.send("hi")
            assert page.recv(5) == "hi"
            ada.send({"type": "withdraw", "participant_id": gus.id})
            assert {gus.next("page_revoked")["port"], gus.next("page_revoked")["port"]} == {WEB, WS}
            assert stream.ended(1)
            with pytest.raises(ConnectionClosed) as closed:
                page.recv(1)
            assert closed.value.rcvd is not None
            assert closed.value.rcvd.code == 1008
        ada.next("pages", pages=[_page(ada, WEB, "/")])
        before = len(_requests())
        for address in (url, ws_url):
            assert web.get(address).code() == (403, "revoked")
        with pytest.raises(InvalidStatus) as refused:
            web.ws(ws_url)
        assert refused.value.response.status_code == 403
        assert len(_requests()) == before
        assert not others.ended(0.3)
        assert web.get(kept).status == 200

        # Allowed anew, the old address stays closed.
        _allow(ada, gus)
        assert web.get(url).code() == (403, "revoked")
        assert web.get(gus.open(WEB)).status == 200


async def test_ac15_a_lapse_ends_the_pages(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _in(client, session.invite_id, "Gus") as gus:
        with _in(client, session.invite_id, headers=ADA) as ada:
            _connect(client, session, ada)
            _allow(ada, gus)
            url = gus.open()
            stream = web.stream(url)
        gus.next("presence")
        later = clock.now() + timedelta(minutes=10)
        monkeypatch.setattr(clock, "_override", later)
        assert gus.next("page_revoked")["port"] == WEB
        assert stream.ended()
        assert web.get(url).code() == (403, "revoked")


async def test_ac15_a_removal_ends_the_pages(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        with _in(client, session.invite_id, "Gus") as gus:
            _allow(ada, gus)
            url = gus.open()
            stream = web.stream(url)
            ada.send({"type": "remove", "participant_id": gus.id})
            assert gus.closed_with() == 4412
        assert stream.ended()
        assert web.get(url).code() == (403, "revoked")
        ada.next("pages", pages=[])


async def test_ac15_the_end_of_an_admins_sign_in_ends_the_pages(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        url = ada.open()
        stream = web.stream(url)
        monkeypatch.setattr(clock, "_override", clock.now() + timedelta(hours=2))
        assert ada.next("page_revoked")["port"] == WEB
        assert stream.ended()
        assert web.get(url).code() == (403, "revoked")


async def test_ac19_disconnecting_closes_all_pages(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        url, ws_url = ada.open(WEB), ada.open(WS)
        stream = web.stream(url)
        with web.ws(ws_url) as page:
            _post(client, session, "disconnect")
            assert stream.ended()
            with pytest.raises(ConnectionClosed):
                page.recv(1)
        assert {ada.next("page_revoked")["port"], ada.next("page_revoked")["port"]} == {WEB, WS}
        wim.next("pages", pages=[])
        assert web.get(url).code() == (403, "revoked")
        assert ada.refusal({"type": "open_page", "port": WEB, "path": "/"}) == "not_connected"

        _connect(client, session, ada)
        assert web.get(url).code() == (403, "revoked")
        assert web.get(ada.open()).status == 200


# --- AC-15: leaving, with 60 s of grace ---------------------------------------------------------


class Ahead:
    """The service's monotonic clock, which can be put forward."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.seconds = 0.0
        real = time.monotonic
        monkeypatch.setattr(service, "monotonic", lambda: real() + self.seconds)


@pytest.fixture
def ahead(monkeypatch: pytest.MonkeyPatch) -> Ahead:
    return Ahead(monkeypatch)


@pytest.mark.parametrize("admin", [True, False], ids=["an admin", "an allowed guest"])
async def test_ac15_whoever_left_keeps_their_pages_for_60_seconds(
    client: TestClient, session: repo.PlaygroundSession, web: Web, ahead: Ahead, admin: bool
) -> None:
    with _in(client, session.invite_id, headers=BEA) as bea:
        _connect(client, session, bea, BEA)
        who: dict[str, Any] = {"headers": ADA} if admin else {"name": "Gus"}
        with _in(client, session.invite_id, **who) as gone:
            if not admin:
                _allow(bea, gone)
            url = gone.open(path="/here")
        bea.next("presence")
        stream = web.stream(url)
        ahead.seconds = 55
        assert web.get(url).status == 200
        assert not stream.ended(0.3)
        ahead.seconds = 61
        assert web.get(url).code() == (403, "revoked")
        assert stream.ended()
        bea.next("pages", pages=[])


@pytest.mark.parametrize("admin", [True, False], ids=["an admin", "an allowed guest"])
async def test_a_short_interruption_breaks_no_page(
    client: TestClient, session: repo.PlaygroundSession, web: Web, ahead: Ahead, admin: bool
) -> None:
    with _in(client, session.invite_id, headers=BEA) as bea:
        _connect(client, session, bea, BEA)
        who: dict[str, Any] = {"headers": ADA} if admin else {"name": "Gus"}
        with _in(client, session.invite_id, **who) as gone:
            if not admin:
                _allow(bea, gone)
            url = gone.open(path="/here")
            token = gone.welcome["you"]["rejoin_token"]
        bea.next("presence")
        stream = web.stream(url)
        ahead.seconds = 50
        back: dict[str, Any] = {"headers": ADA} if admin else {"rejoin": token}
        with _in(client, session.invite_id, **back) as again:
            assert again.id == gone.id
            assert again.welcome["pages"] == [_page(again, WEB, "/here")]
            # Their window forgot the address.
            assert again.next("page_ready") == {
                "type": "page_ready",
                "port": WEB,
                "view_url": url,
            }
            ahead.seconds = 120
            assert web.get(url).status == 200
            assert not stream.ended(0.3)
            again.settled()
            assert again.of("page_revoked") == []


async def test_an_admin_who_left_loses_the_pages_when_removed(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with _in(client, session.invite_id, headers=BEA) as bea:
        _connect(client, session, bea, BEA)
        with _in(client, session.invite_id, headers=ADA) as ada:
            url = ada.open()
        bea.next("presence", participants=bea.welcome["participants"])
        stream = web.stream(url)
        bea.send({"type": "remove", "participant_id": ada.id})
        bea.next("pages", pages=[])
        assert stream.ended()
        assert web.get(url).code() == (403, "revoked")


async def test_an_admin_who_left_loses_the_pages_when_the_sign_in_ends(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _in(client, session.invite_id, "Wim") as wim:
        with _in(client, session.invite_id, headers=ADA) as ada:
            _connect(client, session, ada)
            url = ada.open()
        wim.next("presence")
        stream = web.stream(url)
        assert web.get(url).status == 200
        monkeypatch.setattr(clock, "_override", clock.now() + timedelta(hours=2))
        assert stream.ended()
        assert web.get(url).code() == (403, "revoked")


async def test_an_admin_who_comes_back_signed_out_loses_the_pages(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with _in(client, session.invite_id, headers=BEA) as bea:
        _connect(client, session, bea, BEA)
        with _in(client, session.invite_id, headers=ADA) as ada:
            url = ada.open()
            token = ada.welcome["you"]["rejoin_token"]
        stream = web.stream(url)
        client.cookies.clear()
        with _in(client, session.invite_id, rejoin=token) as back:
            assert (back.id, back.welcome["you"]["role"]) == (ada.id, "watcher")
            assert back.welcome["pages"] == []
            assert stream.ended()
            assert web.get(url).code() == (403, "revoked")
            back.settled()
            assert back.of("page_ready") == []


# --- while a page is being opened ---------------------------------------------------------------


@pytest.fixture
def held(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator["Held"]:
    yield Held(client, monkeypatch)


class Held:
    """The machine's answers about ports, held back until `let_go`."""

    def __init__(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self._client = client
        self._waiting: list[asyncio.Event] = []
        self._holding = True
        ports = playground_of(client).ports
        real = ports.socket

        async def slow(port: object) -> Any:
            if self._holding:
                event = asyncio.Event()
                self._waiting.append(event)
                await event.wait()
            return await real(port)

        self._patch = lambda: monkeypatch.setattr(ports, "socket", slow)

    def start(self) -> None:
        self._patch()

    def wait(self, count: int = 1) -> None:
        deadline = time.monotonic() + 5
        while len(self._waiting) < count:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def let_go(self) -> None:
        self._holding = False
        for event in self._waiting:
            on_app_loop(self._client, event.set)


@pytest.mark.parametrize("ending", ["close", "withdraw", "withdraw and allow", "disconnect"])
async def test_a_page_whose_opening_was_overtaken_does_not_open(
    client: TestClient, session: repo.PlaygroundSession, held: Held, ending: str
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
    ):
        _connect(client, session, ada)
        _allow(ada, gus)
        held.start()
        gus.send({"type": "open_page", "port": WEB, "path": "/"})
        held.wait()
        if ending == "close":
            gus.send({"type": "close_page", "port": WEB})
            gus.settled()
        elif ending == "disconnect":
            _post(client, session, "disconnect")
        else:
            ada.send({"type": "withdraw", "participant_id": gus.id})
            gus.next("role", role="watcher")
            if ending == "withdraw and allow":
                _allow(ada, gus)
        held.let_go()
        ada.settled()
        await asyncio.sleep(0.3)
        gus.settled()
        assert gus.of("page_ready") == []
        with _in(client, session.invite_id, "Late") as late:
            assert late.welcome["pages"] == []


async def test_of_two_requests_for_a_port_the_later_counts(
    client: TestClient, session: repo.PlaygroundSession, held: Held, web: Web
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        held.start()
        for path in ("/first", "/second"):
            ada.send({"type": "open_page", "port": WEB, "path": path})
        held.wait(2)
        held.let_go()
        url = ada.next("page_ready")["view_url"]
        ada.settled()
        assert len(ada.of("page_ready")) == 1
        assert ada.of("pages")[-1]["pages"] == [_page(ada, WEB, "/second")]
        assert web.get(url).status == 200


# --- AC-5, AC-16: what is refused ---------------------------------------------------------------


async def test_ac5_a_watchers_messages_are_refused(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        ada.open()
        for message in (
            {"type": "open_page", "port": WEB, "path": "/"},
            {"type": "page_path", "port": WEB, "path": "/x"},
            {"type": "close_page", "port": WEB},
        ):
            assert wim.refusal(message) == "forbidden", message
        wim.settled()
        assert wim.of("pages")[-1]["pages"] == [_page(ada, WEB, "/")]


async def test_other_ports_and_paths_that_are_none_are_refused(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)

        def asked(kind: str, port: Any, path: Any) -> dict:
            return {"type": kind, "port": port, "path": path}

        for port in (9999, 22, 2375, 0, -1, 65536, 10**30):
            assert ada.refusal(asked("open_page", port, "/")) == "port_not_published", port
        for port in (str(WEB), float(WEB), True, None, [WEB]):
            assert ada.refusal(asked("open_page", port, "/")) == "invalid", port
            assert ada.refusal({"type": "close_page", "port": port}) == "invalid", port
        bad = (
            *("", "x", "http://evil.example/", "?x", "\\x", "/" * 501, "/\ud800"),
            *("/a\0", "/a\nb", "/\x7f", "/\x85", "/‮", "/ ", None, 1, ["/"]),
        )
        for path in bad:
            for kind in ("open_page", "page_path"):
                assert ada.refusal(asked(kind, WEB, path)) == "invalid", path
        ada.settled()
        assert ada.of("page_ready") == ada.of("pages") == []

        # The longest path is fine; a page that isn't open has no path, and needs no closing.
        ada.open(WEB, "/" * 500)
        ada.send(asked("page_path", WS, "/x"))
        ada.send({"type": "close_page", "port": WS})
        ada.send(asked("page_path", WEB, "/é?q=%20#f"))
        ada.next("pages", pages=[_page(ada, WEB, "/é?q=%20#f")])
        ada.settled()
        assert [page["path"] for message in ada.of("pages") for page in message["pages"]] == [
            "/" * 500,
            "/é?q=%20#f",
        ]


async def test_ac16_an_encoded_way_out_is_the_containers_path(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        url = ada.open()
        ways = ("..%2f..%2f..%2f..%2fapi%2fme", "..%2F..%2F..%2F..%2Fapi/me", "../../../../api/me")
        ways += ("%2e%2e/%2e%2e/%2e%2e/%2e%2e/api/me", "a%0ab", "..%5c..%5cme", "..%252f..%252fme")
        for way in ways:
            answer = web.get(url, way, headers={"Cookie": ADA["cookie"]})
            # The container answers unknown paths with the request it got.
            assert answer.text.startswith(f"GET /{way} HTTP/1.1\r\n"), way
            assert "signed_in" not in answer.text
            assert "sandbox" in answer.headers["content-security-policy"]
            assert web.get(f"{VIEW}{'x' * 43}/", way).code() == (403, "revoked"), way


# --- the routes ---------------------------------------------------------------------------------


async def test_the_view_uses_no_cookie_and_refuses_no_other_site(
    client: TestClient, session: repo.PlaygroundSession, web: Web
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        url = ada.open()
        page = {"Origin": "null", "Sec-Fetch-Site": "cross-site"}
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert web.get(url, "form", method, headers=page, body=b"x=1").status == 200, method
        # Not even for a request that carries it, whose session a route could have changed.
        for target in (url, f"{VIEW}{'x' * 43}/"):
            answer = web.get(target, headers=ADA)
            assert "set-cookie" not in answer.headers
            assert "cookie" not in (answer.headers["vary"] or "").lower()
        assert "ada" not in web.get(url, "echo", headers=ADA).text.lower()
        asked = {"Access-Control-Request-Method": "PUT", "Origin": "null"}
        assert web.get(url, "x", "OPTIONS", headers=asked).status == 204
        assert web.get(url, "x", "TRACE").code() == (405, "method")


async def test_addresses_start_with_the_public_one(
    database_url: str,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    configured = replace(
        settings(database_url), base_path="/collab", public_base_url="https://hub.example/collab"
    )
    outer = build_app(configured)
    with TestClient(outer) as client, _serving(client) as address, ExitStack() as stack:
        public = {"origin": "https://hub.example"}
        ws = stack.enter_context(
            client.websocket_connect(
                f"/collab{SESSIONS}/{session.invite_id}/ws", headers=ADA | public
            )
        )
        ada = View(ws, ws.receive_json())
        answer = client.post(
            f"/collab{SESSIONS}/{session.invite_id}/connect",
            headers=ADA | public,
            json={"take_over": False},
        )
        assert answer.status_code == 200, answer.text
        ada.next("machine", machine="up")
        url = ada.open()
        assert url.startswith(f"https://hub.example/collab{VIEW}")
        shown = Web(address).get(url)
        assert shown.status == 200
        assert f"form-action {url};" in shown.headers["content-security-policy"]
        assert Web(address).get(f"/collab{VIEW}nothing/").code() == (403, "revoked")


# --- AC-28: logs --------------------------------------------------------------------------------


async def test_ac28_the_token_is_absent_from_the_logs(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The client's own, which is not the app.
    for name in ("httpx", "httpcore", "websockets.client"):
        logging.getLogger(name).setLevel(logging.WARNING)
    caplog.set_level(logging.INFO)
    uvicorn_logs = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
    for logger in uvicorn_logs:
        logger.setLevel(logging.DEBUG)
        logger.addHandler(caplog.handler)  # uvicorn's own settings stop what they log there
    try:
        with _in(client, session.invite_id, headers=ADA) as ada:
            _connect(client, session, ada)
            url, ws_url = ada.open(WEB), ada.open(WS)
            for path in ("", "deep/path?q=query-marker", "redirect?68747470733a2f2f65762e696c2f"):
                web.get(url, path)
            web.get(urlsplit(url).path.replace("/view/", "/view%2f"))
            web.get(url, "x%0ay")
            with web.ws(ws_url) as page:
                page.send("hi")
                page.recv(5)
            ada.send({"type": "close_page", "port": WEB})
            ada.send({"type": "close_page", "port": WS})
            ada.next("pages", pages=[])
            web.get(url)
            with pytest.raises(InvalidStatus):
                web.ws(ws_url)
            client.get("/api/me")
            web.get("/api/me", "?plain=1")
    finally:
        for logger in uvicorn_logs:
            logger.removeHandler(caplog.handler)
    logged = "\n".join([caplog.text, *(str(record.__dict__) for record in caplog.records)])
    access = [r.getMessage() for r in caplog.records if r.name == "uvicorn.access"]
    opened = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error"]
    assert any(f'"GET {VIEW}[hidden] HTTP/1.1" 200' in line for line in access), access
    assert any(f'"GET {VIEW}[hidden] HTTP/1.1" 403' in line for line in access), access
    assert any("/api/me?plain=1 " in line for line in access), access
    assert any(f'"WebSocket {VIEW}[hidden]" [accepted]' in line for line in opened), opened
    for address in (url, ws_url):
        token = urlsplit(address).path.removeprefix(VIEW).strip("/")
        assert len(token) == 43
        assert token not in logged
    assert "query-marker" not in logged
    key = playground_env()["PLAYGROUND_SSH_KEY"]
    assert key not in logged


# --- the link -----------------------------------------------------------------------------------


async def test_a_lost_link_empties_the_list_and_the_page_is_back_with_it(
    client: TestClient,
    session: repo.PlaygroundSession,
    web: Web,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.playground.machine.RETRY_SECONDS", (0.3,))
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        url = ada.open()
        stream = web.stream(url)
        with pytest.raises(MachineDown):
            on_app_loop(client, playground_of(client).machine.run, "kill -KILL $PPID; sleep 20", 10)
        ada.next("ports", ports=[])
        assert stream.ended()
        ada.next("machine", machine="up", connected=True)
        assert WEB in [p["port"] for p in ada.next("ports")["ports"]]
        assert web.get(url).status == 200
