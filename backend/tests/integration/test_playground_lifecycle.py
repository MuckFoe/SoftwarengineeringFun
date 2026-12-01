"""Spec 023 task 36: terminals close when nobody is there, and a session's end: deleted or stale
(plan.md "Terminals", "Contracts — HTTP"). FR-12, FR-21, FR-24; AC-12, AC-24.

A real database and the real app; `machine_client` has the real test machine, `client` is
pointed at a port where nothing listens, since owning the machine does not depend on the link.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app import clock
from app import db as app_db
from app.deletion import repo as deletion_repo
from app.main import create_app
from app.playground import repo, service, stale
from app.playground.machine import Machine
from tests.conftest import FrozenClock
from tests.integration.playground_app import (
    SESSIONS,
    Socket,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    clean,
    machine,
    playground_config,
    playground_env,
)
from tests.integration.test_playground_samples import sh
from tests.integration.test_playground_ws_terminals import _connect, _has, _in

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
PAT = signed_in("pat-sub", "editor", name="Pat")
# Hosted a session as an admin, and is none any more.
ADA_DEMOTED = signed_in("ada-sub", "editor", name="Ada")
EVIL = {"origin": "https://evil.example"}

IDLE = timedelta(minutes=15)
SECOND = timedelta(seconds=1)
SLEEPER = "docker run -d --name sleeper python:3.12-alpine sleep 600 > /dev/null"
SLEEPER_RUNS = "docker ps --format '{{.Names}}' | grep -x sleeper"


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture(autouse=True)
def no_checks_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests run `tick`, so that nothing depends on how long they take."""
    monkeypatch.setattr(service, "TICK_SECONDS", 3600)


@pytest.fixture
async def client(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    """Configured, but nothing listens there."""
    for name, value in (playground_env() | {"PLAYGROUND_SSH_PORT": "1"}).items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def machine_client(
    database_url: str,
    conn: asyncpg.Connection,
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def a(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


@pytest.fixture
async def b(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ben-sub", "Ben")


@pytest.fixture
def now(frozen_clock: FrozenClock) -> FrozenClock:
    """Stands still, at the real time: the sign-in cookies end an hour after that."""
    frozen_clock._monkeypatch.setattr(clock, "_override", None)
    frozen_clock.set(clock.now())
    return frozen_clock


def _request(
    client: TestClient, method: str, path: str, headers: dict[str, str], **body: Any
) -> httpx.Response:
    client.cookies.clear()  # each request is who its headers say
    return client.request(method, path, headers=headers, json=body or None)


def _delete(client: TestClient, invite: str, headers: dict[str, str]) -> httpx.Response:
    return _request(client, "DELETE", f"{SESSIONS}/{invite}", headers)


def _delete_in_profile(client: TestClient, invite: str, headers: dict[str, str]) -> httpx.Response:
    return _request(client, "DELETE", f"/api/me/sessions/playground/{invite}", headers)


def _reactivate(client: TestClient, invite: str, headers: dict[str, str]) -> httpx.Response:
    return _request(client, "POST", f"{SESSIONS}/{invite}/reactivate", headers)


def _claim(client: TestClient, invite: str, headers: dict[str, str]) -> httpx.Response:
    return _request(client, "POST", f"{SESSIONS}/{invite}/connect", headers, take_over=False)


def _owner(client: TestClient) -> str | None:
    owner = _request(client, "GET", "/api/playground/status", ADA).json()["owner"]
    return None if owner is None else str(owner["invite_id"])


def _refused(client: TestClient, invite: str, headers: dict[str, str] | None = None) -> int:
    with client.websocket_connect(f"{SESSIONS}/{invite}/ws?name=New", headers=headers or {}) as ws:
        return Socket(ws).closed_with()


def _on_loop(client: TestClient, call: Callable[[asyncpg.Pool], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        return await call(client.app.state.pool)  # type: ignore[attr-defined]

    return on_app_loop(client, run)


def _tick(client: TestClient) -> None:
    _on_loop(client, playground_of(client).tick)


def _check_stale(client: TestClient) -> list[uuid.UUID]:
    found: list[uuid.UUID] = _on_loop(client, lambda pool: stale.check(pool, playground_of(client)))
    return found


async def _until(check: Callable[[], Any]) -> None:
    async with asyncio.timeout(5):
        while not check():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def _events(conn: asyncpg.Connection) -> list[tuple]:
    """Oldest first."""
    return [
        (e.kind, e.actor_name, e.actor_account_id, e.detail)
        for e in reversed(await repo.list_events(conn))
    ]


async def _event(conn: asyncpg.Connection, *wanted: Any) -> None:
    async with asyncio.timeout(5):
        while tuple(wanted) not in await _events(conn):  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def _open_terminals(client: TestClient, session: repo.PlaygroundSession) -> list[dict]:
    listing: list[dict] = playground_of(client).terminal_list(session.id)
    return listing


async def _age(conn: asyncpg.Connection, session: repo.PlaygroundSession, age: timedelta) -> None:
    await conn.execute(
        "update playground_session set last_active_at = $2 where id = $1",
        session.id,
        clock.now() - age,
    )


# --- AC-12: nobody is there -----------------------------------------------------------------------


async def test_ac12_after_15_minutes_with_nobody_connected_the_terminals_close(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    now: FrozenClock,
    machine: Machine,  # noqa: F811
) -> None:
    client = machine_client
    await sh(machine, SLEEPER)
    with _in(client, a.invite_id, headers=ADA) as ada:
        _connect(client, a, ada)
        n = ada.open()
        ada.type(n, "sleep 4242 & echo star''ted\n")
        ada.until(n, "started\r\n")
        # However long someone is there.
        now.advance(IDLE)
        _tick(client)
        ada.settled()
        assert ada.of("terminal_closed") == []
    await _until(lambda: playground_of(client).present_count(a.id) == 0)

    now.advance(IDLE - SECOND)
    _tick(client)
    with _in(client, a.invite_id, headers=ADA) as ada:
        assert [t["n"] for t in ada.welcome["terminals"]] == [n]
        now.advance(SECOND)
        _tick(client)
        ada.type(n, "echo st''ill\n")
        ada.until(n, "still\r\n")
    await _until(lambda: playground_of(client).present_count(a.id) == 0)

    # The 15 minutes began again.
    now.advance(IDLE - SECOND)
    _tick(client)
    assert len(_open_terminals(client, a)) == 1
    now.advance(SECOND)
    _tick(client)
    await _until(lambda: _open_terminals(client, a) == [])

    await _event(conn, "terminal_closed", "System", None, {"terminal": n, "reason": "idle"})
    assert not await _has(machine, "pgrep -f '[s]leep 4242'")
    assert await _has(machine, SLEEPER_RUNS)
    # Only the terminals: the machine is still this session's.
    assert playground_of(client).is_connected(a.id)
    with _in(client, a.invite_id, headers=ADA) as ada:
        assert ada.welcome["connected"] is True
        assert ada.welcome["terminals"] == []
        assert ada.open() == n


async def test_typing_is_activity_and_so_is_opening_a_terminal(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    now: FrozenClock,
) -> None:
    async def active_now() -> None:
        async with asyncio.timeout(5):
            while (  # noqa: ASYNC110
                await conn.fetchval("select last_active_at from playground_session") != clock.now()
            ):
                await asyncio.sleep(0.02)

    with _in(machine_client, a.invite_id, headers=ADA) as ada:
        now.advance(timedelta(minutes=2))
        _connect(machine_client, a, ada)
        await active_now()
        now.advance(timedelta(minutes=2))
        n = ada.open_unused()
        await active_now()
        now.advance(timedelta(minutes=2))
        ada.type(n, "x")
        await active_now()


# --- AC-12: deleted -------------------------------------------------------------------------------


async def test_ac12_deleting_closes_the_terminals_and_frees_the_machine(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    client = machine_client
    await sh(machine, SLEEPER)
    with (
        _in(client, a.invite_id, headers=ADA) as ada,
        _in(client, a.invite_id, "Wim") as wim,
        _in(client, b.invite_id, headers=BEN) as ben,
    ):
        _connect(client, a, ada)
        n = ada.open()
        ada.type(n, "sleep 4243 & echo star''ted\n")
        ada.until(n, "started\r\n")

        answer = _delete(client, a.invite_id, BEN)

        assert (answer.status_code, answer.content) == (204, b"")
        # The next one need not take it over.
        assert _claim(client, b.invite_id, BEN).status_code == 200
        assert _owner(client) == b.invite_id
        for view in (ada, wim):
            assert view.next("session_deleted") == {"type": "session_deleted", "by": "admin"}
            assert view.closed_with() == 4411
        ben.next("machine", machine="up", connected=True)
        assert not await _has(machine, "pgrep -f '[s]leep 4243'")
        assert await _has(machine, SLEEPER_RUNS)

    await _event(conn, "connected", "Ben", "ben-sub", {})
    events = [e for e in await _events(conn) if e[0] != "typing_allowed"]
    assert events == [
        ("connected", "Ada", "ada-sub", {}),
        ("terminal_opened", "Ada", "ada-sub", {"terminal": n}),
        ("session_deleted", "Ben", "ben-sub", {}),
        ("terminal_closed", "Ben", "ben-sub", {"terminal": n, "reason": "disconnected"}),
        ("disconnected", "Ben", "ben-sub", {"reason": "deleted"}),
        ("connected", "Ben", "ben-sub", {}),
    ]


@pytest.mark.parametrize("delete", [_delete, _delete_in_profile])
async def test_a_deleted_session_is_gone_by_every_link_and_its_events_remain(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
    delete: Callable[..., httpx.Response],
) -> None:
    await repo.add_event(conn, a.id, "session_created", "Ada", actor_account_id="ada-sub")
    current = await repo.replace_invite(conn, a.id)
    with joined(client, current, "Gus") as (gus, _), joined(client, b.invite_id, "Bea") as (bea, _):
        gus.send({"type": "chat_send", "client_id": "1", "text": "hello"})
        gus.next("chat_message")
        bea.send({"type": "chat_send", "client_id": "1", "text": "hello"})
        bea.next("chat_message")

        assert delete(client, current, ADA).status_code == 204

        assert gus.next("session_deleted") == {"type": "session_deleted", "by": "host"}
        assert gus.closed_with() == 4411
        bea.send({"type": "chat_send", "client_id": "2", "text": "unaffected"})
        bea.next("chat_message")

    for invite in (a.invite_id, current):
        assert _refused(client, invite) == 4411
        answer = _request(client, "GET", f"{SESSIONS}/{invite}", {})
        assert (answer.status_code, answer.json()) == (410, {"error": "session_deleted"})
        for again in (_delete, _delete_in_profile):
            answer = again(client, invite, ADA)
            assert (answer.status_code, answer.json()) == (410, {"error": "session_deleted"})
        answer = _reactivate(client, invite, ADA)
        assert (answer.status_code, answer.json()) == (410, {"error": "session_deleted"})
    for table in ("invite", "participant", "chat_message"):
        left = await conn.fetch(f"select distinct session_id from playground_{table}")  # noqa: S608
        assert [r["session_id"] for r in left] == [b.id]
    assert [s.id for s in await repo.list_sessions(conn)] == [b.id]
    assert await _events(conn) == [
        ("session_created", "Ada", "ada-sub", {}),
        ("session_deleted", "Ada", "ada-sub", {}),
    ]


async def test_only_admins_delete(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    with (
        joined(client, a.invite_id, headers=PAT) as (pat, _),
        joined(client, a.invite_id, headers=ADA_DEMOTED),
    ):
        for headers in ({}, PAT, ADA_DEMOTED):
            answer = _delete(client, a.invite_id, headers)
            assert (answer.status_code, answer.json()["error"]) == (403, "missing_role")
        for headers in (PAT, ADA_DEMOTED):
            answer = _delete_in_profile(client, a.invite_id, headers)
            assert (answer.status_code, answer.json()) == (403, {"error": "not_host"})
        stranger = signed_in("sam-sub", "editor")
        assert _delete_in_profile(client, a.invite_id, stranger).status_code == 404
        assert _delete_in_profile(client, a.invite_id, {}).status_code == 401
        answer = _delete(client, a.invite_id, ADA | EVIL)
        assert (answer.status_code, answer.json()) == (403, {"code": "cross_site"})
        answer = _delete(client, "unknown", ADA)
        assert (answer.status_code, answer.json()) == (404, {"error": "not_found"})
        pat.send({"type": "chat_send", "client_id": "1", "text": "still here"})
        pat.next("chat_message")
    assert await repo.get_session(conn, a.id) is not None
    assert await _events(conn) == []


async def test_deleting_another_session_changes_nothing_for_the_owner(
    client: TestClient, a: repo.PlaygroundSession, b: repo.PlaygroundSession
) -> None:
    with joined(client, a.invite_id, headers=ADA):
        assert _claim(client, a.invite_id, ADA).status_code == 200
        assert _delete(client, b.invite_id, ADA).status_code == 204
        assert _owner(client) == a.invite_id


async def test_an_owner_that_is_gone_but_not_yet_released_keeps_nobody_out(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    with joined(client, a.invite_id, headers=ADA), joined(client, b.invite_id, headers=BEN):
        assert _claim(client, a.invite_id, ADA).status_code == 200
        await deletion_repo.purge(conn, "playground", a.id)
        assert _claim(client, b.invite_id, BEN).status_code == 200
        assert _owner(client) == b.invite_id


async def test_whoever_joins_while_it_is_deleted_does_not_slip_in(
    client: TestClient, database_url: str, a: repo.PlaygroundSession
) -> None:
    """The deletion waits for a join that has begun, and the next one sees it deleted."""
    live = playground_of(client).live(a.id)
    on_app_loop(client, live.lock.acquire)
    deletion = asyncio.create_task(asyncio.to_thread(_delete, client, a.invite_id, ADA))
    await _until(lambda: live.lock._waiters)
    with client.websocket_connect(f"{SESSIONS}/{a.invite_id}/ws?name=New") as ws:
        await _until(lambda: len(live.lock._waiters or ()) == 2)
        client.portal.call(live.lock.release)  # type: ignore[union-attr]
        assert await asyncio.to_thread(Socket(ws).closed_with) == 4411
    assert (await deletion).status_code == 204


# --- AC-12, AC-24: stale --------------------------------------------------------------------------


async def test_ac12_going_stale_closes_the_terminals_and_frees_the_machine(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    client = machine_client
    await sh(machine, SLEEPER)
    with _in(client, a.invite_id, headers=ADA) as ada, _in(client, a.invite_id, "Wim") as wim:
        _connect(client, a, ada)
        n = ada.open()
        ada.type(n, "sleep 4244 & echo star''ted\n")
        ada.until(n, "started\r\n")
        await _age(conn, a, timedelta(days=30, seconds=1))

        assert _check_stale(client) == [a.id]

        assert _owner(client) is None
        for view in (ada, wim):
            assert view.closed_with() == 4410
    assert not await _has(machine, "pgrep -f '[s]leep 4244'")
    assert await _has(machine, SLEEPER_RUNS)
    assert (await _events(conn))[-2:] == [
        ("terminal_closed", "System", None, {"terminal": n, "reason": "disconnected"}),
        ("disconnected", "System", None, {"reason": "stale"}),
    ]


async def test_ac24_a_stale_session_is_read_only_until_an_admin_reactivates_it(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    with (
        joined(client, a.invite_id, headers=ADA) as (ada, _),
        joined(client, a.invite_id, "Gus") as (
            gus,
            welcome,
        ),
    ):
        gus_id = welcome["you"]["participant_id"]
        token = welcome["you"]["rejoin_token"]
        gus.send({"type": "chat_send", "client_id": "1", "text": "hello"})
        gus.next("chat_message")
        ada.send({"type": "allow", "participant_id": gus_id})
        gus.next("role", role="typist")
        await _age(conn, a, timedelta(days=31))
        assert _check_stale(client) == [a.id]
        assert gus.closed_with() == 4410
        assert ada.closed_with() == 4410

    path = f"{SESSIONS}/{a.invite_id}"
    assert _request(client, "GET", path, {}).json()["stale"] is True
    chat = _request(client, "GET", f"{path}/chat", {}).json()
    assert ([m["text"] for m in chat["messages"]], chat["read_only"]) == (["hello"], True)
    for headers in ({}, PAT, ADA):
        assert _refused(client, a.invite_id, headers) == 4410
    answer = _claim(client, a.invite_id, ADA)
    assert (answer.status_code, answer.json()) == (409, {"code": "session_stale"})

    for headers in ({}, PAT, ADA_DEMOTED):
        answer = _reactivate(client, a.invite_id, headers)
        assert (answer.status_code, answer.json()["error"]) == (403, "missing_role")
    answer = _reactivate(client, a.invite_id, ADA | EVIL)
    assert (answer.status_code, answer.json()) == (403, {"code": "cross_site"})
    assert _refused(client, a.invite_id) == 4410

    assert _reactivate(client, a.invite_id, BEN).status_code == 200

    assert _check_stale(client) == []  # it counts as activity
    assert _request(client, "GET", path, {}).json()["stale"] is False
    with (
        joined(client, a.invite_id, headers=ADA),
        joined(client, a.invite_id, rejoin=token) as (
            gus,
            welcome,
        ),
    ):
        assert welcome["you"]["participant_id"] == gus_id
        assert welcome["you"]["role"] == "watcher"  # what was allowed ended with it
        assert [m["text"] for m in welcome["chat"]] == ["hello"]
        assert _claim(client, a.invite_id, ADA).status_code == 200

    answer = _reactivate(client, a.invite_id, ADA)
    assert (answer.status_code, answer.json()) == (409, {"code": "not_stale"})
    answer = _reactivate(client, "unknown", ADA)
    assert (answer.status_code, answer.json()) == (404, {"error": "not_found"})


async def test_ac24_stale_after_more_than_30_days_without_activity(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
    now: FrozenClock,
) -> None:
    await _age(conn, a, timedelta(days=30))
    await _age(conn, b, timedelta(days=30, seconds=1))
    assert _check_stale(client) == [b.id]
    marked = await repo.get_session(conn, b.id)
    assert marked is not None
    assert marked.stale_at == clock.now()
    assert _check_stale(client) == []  # once
    fresh = await repo.get_session(conn, a.id)
    assert fresh is not None
    assert fresh.stale_at is None


async def test_the_check_runs_by_itself_and_goes_on_after_a_failure(
    database_url: str,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stale, "CHECK_INTERVAL_S", 0.02)
    await conn.execute("alter table playground_session rename to playground_session_away")
    try:
        with TestClient(create_app(settings(database_url))):
            await asyncio.sleep(0.2)
            await conn.execute("alter table playground_session_away rename to playground_session")
            await _age(conn, a, timedelta(days=31))
            async with asyncio.timeout(5):
                while await conn.fetchval(  # noqa: ASYNC110
                    "select stale_at is null from playground_session"
                ):
                    await asyncio.sleep(0.02)
    finally:
        await conn.execute(
            "alter table if exists playground_session_away rename to playground_session"
        )
