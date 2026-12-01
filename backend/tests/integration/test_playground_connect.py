"""Spec 023 task 23: one owner of the machine; connect, disconnect and take over (plan.md
"Machine connection", "Contracts — HTTP"). FR-6, FR-19, FR-20, FR-21; AC-6, AC-19, AC-20,
AC-24 (part).

A real database and the real app. Most tests point it at a port where nothing listens, since
owning the machine does not depend on the link; `machine_client` has the real test machine.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from unittest.mock import ANY

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import create_app
from app.playground import machine as machine_module
from app.playground import repo, service
from app.playground.machine import MachineDown
from app.playground.service import Account, MachineBusy, NotConnected, Owner, OwnerInfo
from app.playground.terminals import TerminalManager
from tests.integration.playground_app import (
    SESSIONS,
    Socket,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import playground_env
from tests.integration.test_playground_machine import _container, _docker

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


def _configure(monkeypatch: pytest.MonkeyPatch, **changes: str) -> None:
    for name, value in (playground_env() | changes).items():
        monkeypatch.setenv(name, value)


@pytest.fixture
async def client(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    """Configured, but nothing listens there."""
    _configure(monkeypatch, PLAYGROUND_SSH_PORT="1")
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def machine_client(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    _configure(monkeypatch)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def a(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


@pytest.fixture
async def b(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ben-sub", "Ben")


def _post(client: TestClient, path: str, headers: dict[str, str], **body: Any) -> httpx.Response:
    client.cookies.clear()  # each request is who its headers say
    return client.post(path, headers=headers, json=body or None)


def _connect(
    client: TestClient,
    session: repo.PlaygroundSession,
    headers: dict[str, str],
    *,
    take_over: bool = False,
) -> httpx.Response:
    path = f"{SESSIONS}/{session.invite_id}/connect"
    return _post(client, path, headers, take_over=take_over)


def _disconnect(
    client: TestClient, session: repo.PlaygroundSession, headers: dict[str, str]
) -> httpx.Response:
    return _post(client, f"{SESSIONS}/{session.invite_id}/disconnect", headers)


def _status(client: TestClient) -> dict:
    client.cookies.clear()
    answer: dict = client.get("/api/playground/status", headers=ADA).json()
    return answer


def _owner(session: repo.PlaygroundSession) -> dict:
    return {
        "kind": "playground",
        "title": "Docker playground",
        "invite_id": session.invite_id,
        "host_name": session.host_name,
        "last_active_at": ANY,
    }


async def _events(conn: asyncpg.Connection) -> list[tuple]:
    """Oldest first."""
    return [
        (e.kind, e.session_id, e.actor_name, e.actor_account_id, e.detail)
        for e in reversed(await repo.list_events(conn))
    ]


@contextmanager
def _both(
    client: TestClient, a: repo.PlaygroundSession, b: repo.PlaygroundSession
) -> Iterator[tuple[Socket, Socket]]:
    """Ada is in A and Ben is in B."""
    with (
        joined(client, a.invite_id, headers=ADA) as (ada, _),
        joined(client, b.invite_id, headers=BEN) as (ben, _),
    ):
        yield ada, ben


class Closer:
    """Records whom it closed and who owned the machine meanwhile; holds if told to."""

    def __init__(self, client: TestClient) -> None:
        self._playground = playground_of(client)
        self._playground.on_disconnect(self)
        self.calls: list[tuple[Owner, Owner | None]] = []
        self.hold: asyncio.Event | None = None

    async def __call__(self, owner: Owner) -> None:
        self.calls.append((owner, self._playground.owner))
        if self.hold is not None:
            await self.hold.wait()

    @property
    def closed(self) -> list[uuid.UUID]:
        return [owner.id for owner, _ in self.calls]

    def wait_for_call(self) -> None:
        deadline = time.monotonic() + 5
        while not self.calls:
            assert time.monotonic() < deadline
            time.sleep(0.01)


# --- connecting -------------------------------------------------------------------------------


async def test_an_admin_connects_their_session_and_everyone_is_told(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    assert _status(client) == {"configured": True, "machine": "down", "owner": None}
    with (
        joined(client, a.invite_id, headers=ADA) as (ada, _),
        joined(client, a.invite_id, "Guest") as (guest, _),
    ):
        assert _connect(client, a, ADA).status_code == 200

        for sock in (ada, guest):
            assert sock.next("machine") == {
                "type": "machine",
                "machine": "connecting",
                "connected": True,
            }
        assert _status(client)["owner"] == _owner(a)
        assert client.get(f"{SESSIONS}/{a.invite_id}").json()["connected"] is True
        client.cookies.clear()
        assert [s["connected"] for s in client.get(SESSIONS, headers=ADA).json()] == [True]
        with joined(client, a.invite_id, "Late") as (_, welcome):
            assert welcome["connected"] is True
    assert await _events(conn) == [("connected", a.id, "Ada", "ada-sub", {})]


async def test_connecting_again_changes_nothing(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    closer = Closer(client)
    with joined(client, a.invite_id, headers=ADA):
        assert _connect(client, a, ADA).status_code == 200
        assert _connect(client, a, ADA).status_code == 200
        assert _connect(client, a, ADA, take_over=True).status_code == 200
    assert closer.calls == []
    assert len(await _events(conn)) == 1


async def test_the_session_stays_connected_when_everyone_leaves(
    client: TestClient, a: repo.PlaygroundSession
) -> None:
    with joined(client, a.invite_id, headers=ADA):
        _connect(client, a, ADA)
    assert _status(client)["owner"] == _owner(a)


async def test_a_connect_that_cannot_be_recorded_does_not_happen(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    await conn.execute(
        "alter table playground_event add constraint refuse_all check (false) not valid"
    )
    try:
        with (
            joined(client, a.invite_id, headers=ADA),
            pytest.raises(asyncpg.CheckViolationError),
        ):
            _connect(client, a, ADA)
    finally:
        await conn.execute("alter table playground_event drop constraint refuse_all")
    assert _status(client) == {"configured": True, "machine": "down", "owner": None}


# --- AC-6: one owner --------------------------------------------------------------------------


async def test_ac6_a_second_session_is_refused_naming_the_first(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    with _both(client, a, b):
        _connect(client, a, ADA)
        # Reached through its old link too, and named with its current one.
        current = await repo.replace_invite(conn, a.id)
        refused = _connect(client, b, BEN)

    assert refused.status_code == 409
    assert refused.json() == {"code": "machine_busy", "owner": _owner(a) | {"invite_id": current}}
    assert closer.calls == []
    assert playground_of(client).is_connected(a.id)
    assert not playground_of(client).is_connected(b.id)
    assert len(await _events(conn)) == 1


async def test_ac6_taking_over_disconnects_the_first_session_before_connecting(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    with _both(client, a, b) as (ada, ben):
        _connect(client, a, ADA)
        assert _connect(client, b, BEN, take_over=True).status_code == 200
        ada.next("machine", connected=True)
        ada.next("machine", connected=False)
        ben.next("machine", connected=False)
        ben.next("machine", connected=True)

    assert closer.closed == [a.id]
    assert [meanwhile for _, meanwhile in closer.calls] == [None]
    assert _status(client)["owner"] == _owner(b)
    assert await _events(conn) == [
        ("connected", a.id, "Ada", "ada-sub", {}),
        ("disconnected", a.id, "Ben", "ben-sub", {"reason": "taken_over"}),
        ("connected", b.id, "Ben", "ben-sub", {}),
    ]


async def test_ac6_a_presentation_session_counts_as_connected(
    client: TestClient, conn: asyncpg.Connection, b: repo.PlaygroundSession
) -> None:
    closer = Closer(client)
    playground = playground_of(client)
    app = client.app
    assert isinstance(app, FastAPI)

    async def info(_: asyncpg.Connection) -> OwnerInfo:
        return OwnerInfo("Docker basics", "pres-invite")

    talk = Owner("presentation", uuid.uuid4(), info)
    ada = Account("ada-sub", "Ada", None)

    async def check(_: asyncpg.Connection) -> None:
        pass

    async def claim() -> None:
        await playground.claim(app.state.pool, talk, ada, take_over=False, check=check)

    on_app_loop(client, claim)
    owner = {
        "kind": "presentation",
        "title": "Docker basics",
        "invite_id": "pres-invite",
        "host_name": None,
        "last_active_at": None,
    }
    assert _status(client)["owner"] == owner

    with joined(client, b.invite_id, headers=BEN):
        refused = _connect(client, b, BEN)
        assert (refused.status_code, refused.json()["owner"]) == (409, owner)
        assert _connect(client, b, BEN, take_over=True).status_code == 200
    assert closer.closed == [talk.id]
    with pytest.raises(MachineBusy):
        on_app_loop(client, claim)
    assert [(kind, sid) for kind, sid, *_ in await _events(conn)] == [
        ("connected", talk.id),
        ("disconnected", talk.id),
        ("connected", b.id),
    ]


async def test_ac6_of_two_simultaneous_connects_exactly_one_wins(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    with _both(client, a, b), ThreadPoolExecutor() as threads:
        answers = [
            threads.submit(_connect, client, a, ADA),
            threads.submit(_connect, client, b, BEN),
        ]
        codes = [answer.result().status_code for answer in answers]
    assert sorted(codes) == [200, 409]
    winner = a if codes[0] == 200 else b
    assert _status(client)["owner"] == _owner(winner)
    assert [sid for _, sid, *_ in await _events(conn)] == [winner.id]


async def test_ac6_a_connect_during_a_take_over_is_refused_naming_the_new_owner(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    closer.hold = asyncio.Event()
    with _both(client, a, b), ThreadPoolExecutor() as threads:
        _connect(client, a, ADA)
        taking = threads.submit(_connect, client, b, BEN, take_over=True)
        closer.wait_for_call()
        assert not playground_of(client).is_connected(a.id)
        again = threads.submit(_connect, client, a, ADA)
        on_app_loop(client, closer.hold.set)
        assert taking.result().status_code == 200
        assert again.result().json() == {"code": "machine_busy", "owner": _owner(b)}


async def test_an_admin_who_left_while_waiting_connects_nothing(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    closer.hold = asyncio.Event()
    with ThreadPoolExecutor() as threads, joined(client, a.invite_id, headers=ADA):
        _connect(client, a, ADA)
        with joined(client, b.invite_id, headers=BEN):
            leaving = threads.submit(_disconnect, client, a, ADA)
            closer.wait_for_call()
            waiting = threads.submit(_connect, client, b, BEN)
            await asyncio.sleep(0.2)  # until it waits
        on_app_loop(client, closer.hold.set)
        assert leaving.result().status_code == 200
        assert waiting.result().status_code == 403
    assert _status(client)["owner"] is None


# --- AC-19: disconnecting ---------------------------------------------------------------------


async def test_ac19_disconnecting_closes_everything_and_refuses_until_reconnected(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    closer = Closer(client)
    playground = playground_of(client)
    with joined(client, a.invite_id, headers=ADA) as (ada, _):
        with pytest.raises(NotConnected):
            playground.machine_for(a.id)
        _connect(client, a, ADA)
        ada.next("machine", connected=True)

        assert _disconnect(client, a, ADA).status_code == 200
        ada.next("machine", connected=False)
        assert closer.calls == [(closer.calls[0][0], None)]
        assert closer.closed == [a.id]
        assert _status(client) == {"configured": True, "machine": "down", "owner": None}
        with pytest.raises(NotConnected) as refused:
            playground.machine_for(a.id)
        assert refused.value.code == "not_connected"

        assert _disconnect(client, a, ADA).status_code == 200  # nothing to do
        assert len(closer.calls) == 1
        assert _connect(client, a, ADA).status_code == 200
        assert playground.is_connected(a.id)
    assert await _events(conn) == [
        ("connected", a.id, "Ada", "ada-sub", {}),
        ("disconnected", a.id, "Ada", "ada-sub", {}),
        ("connected", a.id, "Ada", "ada-sub", {}),
    ]


async def test_disconnect_in_another_session_leaves_the_connected_one_alone(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    with _both(client, a, b):
        _connect(client, a, ADA)
        assert _disconnect(client, b, BEN).status_code == 200
    assert closer.calls == []
    assert playground_of(client).is_connected(a.id)
    assert len(await _events(conn)) == 1


async def test_ac19_a_closer_that_fails_or_hangs_stops_neither_the_others_nor_the_disconnect(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "CLOSER_SECONDS", 0.2)

    async def fails(_: Owner) -> None:
        raise RuntimeError("closer")

    playground_of(client).on_disconnect(fails)
    hangs = Closer(client)
    hangs.hold = asyncio.Event()
    last = Closer(client)
    with joined(client, a.invite_id, headers=ADA):
        _connect(client, a, ADA)
        assert _disconnect(client, a, ADA).status_code == 200
    assert last.closed == [a.id]
    assert _status(client) == {"configured": True, "machine": "down", "owner": None}
    assert len(await _events(conn)) == 2


async def test_shutting_down_closes_everything_and_the_link(
    database_url: str,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, PLAYGROUND_SSH_PORT="1")
    with TestClient(create_app(settings(database_url))) as client:
        closer = Closer(client)
        with joined(client, a.invite_id, headers=ADA):
            _connect(client, a, ADA)
        playground = playground_of(client)
    assert closer.closed == [a.id]
    assert playground.owner is None
    assert playground.machine_status == "down"
    assert len(await _events(conn)) == 1  # nobody disconnected it


# --- who may, and which sessions --------------------------------------------------------------


async def test_ac5_nobody_but_an_admin_in_the_session_connects_or_disconnects_it(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    closer = Closer(client)
    plain = signed_in("pat-sub", "editor", name="Pat")
    refused: list[httpx.Response] = []
    with _both(client, a, b):
        _connect(client, a, ADA)
        with joined(client, a.invite_id, headers=plain), joined(client, b.invite_id, "Guest"):
            for who in ({}, plain, BEN):
                refused.append(_disconnect(client, a, who))
                refused.append(_connect(client, a, who, take_over=True))
            for who in ({}, plain, ADA):
                refused.append(_connect(client, b, who, take_over=True))
            evil = {"origin": "https://evil.example"}
            refused.append(_disconnect(client, a, ADA | evil))
            refused.append(_connect(client, b, BEN | evil, take_over=True))
    # Ben has left B.
    refused.append(_connect(client, b, BEN, take_over=True))

    assert [answer.status_code for answer in refused] == [403] * len(refused)
    assert closer.calls == []
    assert playground_of(client).is_connected(a.id)
    assert len(await _events(conn)) == 1


async def test_a_guest_under_an_admins_name_is_not_that_admin_in_the_session(
    client: TestClient, a: repo.PlaygroundSession
) -> None:
    with joined(client, a.invite_id, "Ada"):
        assert _connect(client, a, ADA).status_code == 403
    assert _status(client)["owner"] is None


async def test_ac24_a_stale_session_cannot_connect(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    with joined(client, a.invite_id, headers=ADA):
        await conn.execute("update playground_session set stale_at = now() where id = $1", a.id)
        refused = _connect(client, a, ADA)
    assert (refused.status_code, refused.json()) == (409, {"code": "session_stale"})
    assert _connect(client, a, ADA).status_code == 409  # nobody is in a stale session
    assert _status(client)["owner"] is None


async def test_unknown_and_deleted_sessions_are_404_and_410(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    await conn.execute(
        """insert into deleted_session (kind, invite_id, deleted_by)
           values ('playground', $1, 'admin')""",
        a.invite_id,
    )
    await conn.execute("delete from playground_invite where session_id = $1", a.id)
    await conn.execute("delete from playground_session where id = $1", a.id)
    for action in ("connect", "disconnect"):
        body = {"take_over": False}
        gone = _post(client, f"{SESSIONS}/{a.invite_id}/{action}", ADA, **body)
        assert (gone.status_code, gone.json()) == (410, {"error": "session_deleted"})
        unknown = _post(client, f"{SESSIONS}/nope/{action}", ADA, **body)
        assert (unknown.status_code, unknown.json()) == (404, {"error": "not_found"})


async def test_ac20_connecting_without_a_configured_machine_is_503(
    database_url: str,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in playground_env():
        monkeypatch.delenv(name, raising=False)
    with (
        TestClient(create_app(settings(database_url))) as client,
        joined(client, a.invite_id, headers=ADA),
    ):
        refused = _connect(client, a, ADA)
        assert (refused.status_code, refused.json()) == (503, {"code": "not_configured"})
        assert _status(client) == {"configured": False, "machine": "down", "owner": None}
        assert _disconnect(client, a, ADA).status_code == 200
    assert await _events(conn) == []


# --- with the machine -------------------------------------------------------------------------


async def test_ac6_taking_over_closes_the_first_sessions_terminals_on_the_machine(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    client = machine_client
    playground = playground_of(client)
    closed: list[tuple[str, bool]] = []
    terminals = TerminalManager(
        playground.machine,
        on_opened=lambda n, name: None,
        on_closed=lambda n, reason: closed.append((reason, playground.is_connected(b.id))),
        on_size=lambda n, cols, rows: None,
    )

    async def close_terminals(_: Owner) -> None:
        await terminals.close_all("disconnected")

    playground.on_disconnect(close_terminals)
    with _both(client, a, b) as (ada, ben):
        _connect(client, a, ADA)
        ada.next("machine", machine="up", connected=True)
        on_app_loop(client, terminals.open)

        assert _connect(client, b, BEN, take_over=True).status_code == 200
        assert closed == [("disconnected", False)]
        assert terminals.terminals == []
        ben.next("machine", machine="up", connected=True)
        assert playground.machine_for(b.id).status == "up"
        with pytest.raises(NotConnected):
            playground.machine_for(a.id)


async def test_ac20_ac19_a_dropped_link_keeps_the_owner_and_a_disconnect_ends_the_retries(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_module, "RETRY_SECONDS", (0.3,))
    client = machine_client
    playground = playground_of(client)

    def drop() -> None:
        with pytest.raises(MachineDown):
            # sshd's process of this link
            on_app_loop(client, playground.machine.run, "kill -KILL $PPID; sleep 20", 10)

    with joined(client, a.invite_id, headers=ADA) as (ada, _):
        _connect(client, a, ADA)
        ada.next("machine", machine="up")
        drop()
        ada.next("machine", machine="down", connected=True)
        with pytest.raises(NotConnected):
            playground.machine_for(a.id)
        assert _status(client)["owner"] == _owner(a)
        ada.next("machine", machine="up", connected=True)  # by itself

        drop()
        ada.next("machine", machine="down", connected=True)
        assert _disconnect(client, a, ADA).status_code == 200
        await asyncio.sleep(0.6)
        assert _status(client) == {"configured": True, "machine": "down", "owner": None}
        with pytest.raises(NotConnected):
            playground.machine_for(a.id)
    assert [kind for kind, *_ in await _events(conn)] == ["connected", "disconnected"]


@pytest.mark.slow
async def test_ac20_with_the_machine_off_the_session_works_and_reconnects_by_itself(
    machine_client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    client = machine_client
    container = await _container()
    with joined(client, a.invite_id, headers=ADA) as (ada, _):
        _connect(client, a, ADA)
        ada.next("machine", machine="up")
        try:
            await _docker("stop", "-t", "5", container)
            ada.next("machine", machine="down", connected=True)
            assert _status(client)["owner"] == _owner(a)
            with joined(client, a.invite_id, "Guest") as (guest, welcome):
                assert (welcome["connected"], welcome["machine"] == "up") == (True, False)
                guest.send({"type": "chat_send", "client_id": "c1", "text": "still here"})
                assert ada.next("chat_message")["client_id"] == "c1"
            with pytest.raises(NotConnected):
                playground_of(client).machine_for(a.id)
            assert client.get("/api/problems").status_code == 200
        finally:
            await _docker("start", container)
        ada.next("machine", machine="up", connected=True)
        assert playground_of(client).machine_for(a.id).status == "up"


async def test_ac6_the_owner_is_named_with_its_host_and_last_activity(
    client: TestClient, conn: asyncpg.Connection
) -> None:
    a = await repo.create_session(conn, "ada-sub", "Ada")
    b = await repo.create_session(conn, "ada-sub", "Ada")
    with (
        joined(client, a.invite_id, headers=ADA),
        joined(client, b.invite_id, headers=ADA),
    ):
        assert _connect(client, a, ADA).status_code == 200
        refused = _connect(client, b, ADA)
    named = refused.json()["owner"]
    kept = await repo.get_session(conn, a.id)
    assert kept is not None
    assert (refused.status_code, named["host_name"]) == (409, "Ada")
    assert datetime.fromisoformat(named["last_active_at"]) == kept.last_active_at
