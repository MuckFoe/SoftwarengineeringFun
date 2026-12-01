"""Spec 023 task 28: allow, withdraw and remove on the playground socket, the lapse after 10
minutes without an admin, and replacing the invite (plan.md "Contracts"). FR-3, FR-4, FR-5,
FR-7, FR-21; AC-3, AC-4, AC-5, AC-7 (the server's part: terminals and pages register with the
revocation hook in tasks 32 and 34).

A real database and the real app, nothing mocked; none of this needs the machine.
"""

import asyncio
import json
import socket as tcp
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta

import asyncpg
import httpx
import pytest
import uvicorn
import websockets
from fastapi.testclient import TestClient

from app import clock
from app import db as app_db
from app.main import create_app
from app.playground import repo, service, socket
from app.playground.service import TICK_SECONDS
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

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
CEM = signed_in("cem-sub", name="Cem")
FORBIDDEN = {"type": "error", "code": "forbidden"}
INVALID = {"type": "error", "code": "invalid"}


@pytest.fixture(autouse=True)
def unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOST", "PORT", "USER", "KEY", "HOST_KEY"):
        monkeypatch.delenv(f"PLAYGROUND_SSH_{name}", raising=False)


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
async def client(database_url: str, conn: asyncpg.Connection) -> AsyncIterator[TestClient]:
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


def _id(welcome: dict) -> str:
    pid: str = welcome["you"]["participant_id"]
    return pid


def _role(client: TestClient, session: repo.PlaygroundSession, pid: str) -> str:
    role: str = on_app_loop(client, playground_of(client).role, session.id, uuid.UUID(pid))
    return role


def _tick(client: TestClient) -> None:
    async def tick() -> None:
        await playground_of(client).tick(client.app.state.pool)  # type: ignore[attr-defined]

    on_app_loop(client, tick)


def _allow(client: TestClient, admin: Socket, pid: str) -> None:
    admin.send({"type": "allow", "participant_id": pid})
    while (frame := admin.json())["type"] != "role":
        assert frame["type"] != "error", frame
    assert frame == {"type": "role", "participant_id": pid, "role": "typist", "reason": "allowed"}


def _sync(sock: Socket) -> list[dict]:
    """Everything sent before the answer to one more message."""
    sock.send({"type": "no_such_message"})
    frames = []
    while (frame := sock.json()) != FORBIDDEN:
        frames.append(frame)
    return frames


def _new_invite(
    client: TestClient, invite: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    client.cookies.clear()
    return client.post(f"{SESSIONS}/{invite}/invite", headers=headers or {})


def _refused(client: TestClient, invite: str, name: str, rejoin: str = "") -> int:
    url = f"{SESSIONS}/{invite}/ws?name={name}&rejoin={rejoin}"
    with client.websocket_connect(url) as ws:
        return Socket(ws).closed_with()


async def _events(conn: asyncpg.Connection) -> list[tuple]:
    """Oldest first."""
    return [
        (e.kind, e.session_id, e.actor_name, e.actor_account_id, e.detail)
        for e in reversed(await repo.list_events(conn))
    ]


@pytest.fixture
def revoked(client: TestClient) -> list[tuple[uuid.UUID, str, str]]:
    """What a hook was told, with the role its participant had by then."""
    playground = playground_of(client)
    calls: list[tuple[uuid.UUID, str, str]] = []

    def broken(session_id: uuid.UUID, participant_id: uuid.UUID) -> None:
        raise RuntimeError

    def hook(session_id: uuid.UUID, participant_id: uuid.UUID) -> None:
        role = playground.role(session_id, participant_id)
        calls.append((session_id, str(participant_id), role))

    playground.on_revoke(broken)  # stops neither the others nor what revoked
    playground.on_revoke(hook)
    return calls


@pytest.fixture
def acted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Adds a message only typists may send; who got through."""
    through: list[str] = []

    async def act(ctx: socket.Context, payload: dict) -> None:
        through.append(str(ctx.participant_id))

    monkeypatch.setitem(socket.MESSAGES, "x_type", socket.Message("typist", act))
    return through


# --- allow and withdraw (FR-3, FR-4) ------------------------------------------------------------


@pytest.mark.parametrize("headers", [None, CEM], ids=["guest", "account"])
async def test_ac3_an_allowed_participant_types_here_and_watches_elsewhere(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
    acted: list[str],
    headers: dict[str, str] | None,
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, here = stack.enter_context(joined(client, a.invite_id, "Cem", headers=headers))
        _, there = stack.enter_context(joined(client, b.invite_id, "Cem", headers=headers))
        pid = _id(here)
        ada.next("presence")

        ada.send({"type": "allow", "participant_id": pid})

        told = {"type": "role", "participant_id": pid, "role": "typist", "reason": "allowed"}
        assert ada.next("role") == told
        assert cem.next("role") == told
        cem.send({"type": "x_type"})
        _sync(cem)
        assert acted == [pid]
        assert _role(client, a, pid) == "typist"
        assert _role(client, b, _id(there)) == "watcher"
        assert _role(client, b, pid) == "watcher"
    event = ("typing_allowed", a.id, "Ada", "ada-sub", {"participant": "Cem"})
    assert await _events(conn) == [event]


async def test_ac4_withdrawn_at_once_and_the_hook_is_run(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    acted: list[str],
    revoked: list[tuple],
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
        pid = _id(welcome)
        _allow(client, ada, pid)
        assert revoked == []

        ada.send({"type": "withdraw", "participant_id": pid})

        told = {"type": "role", "participant_id": pid, "role": "watcher", "reason": "withdrawn"}
        assert cem.next("role", reason="withdrawn") == told
        assert ada.next("role") == told
        assert revoked == [(a.id, pid, "watcher")]
        cem.send({"type": "x_type"})
        assert cem.json() == FORBIDDEN
        assert acted == []
        _sync(ada)  # the event is written
    assert (await _events(conn))[1:] == [
        ("typing_withdrawn", a.id, "Ada", "ada-sub", {"participant": "Cem"})
    ]


async def test_asking_for_what_already_is_changes_and_records_nothing(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        _, ben = stack.enter_context(joined(client, a.invite_id, headers=BEN))
        _, cem = stack.enter_context(joined(client, a.invite_id, "Cem"))
        _sync(ada)
        ada.send({"type": "withdraw", "participant_id": _id(cem)})
        ada.send({"type": "allow", "participant_id": _id(ben)})
        assert _sync(ada) == []
        _allow(client, ada, _id(cem))
        ada.send({"type": "allow", "participant_id": _id(cem)})
        assert _sync(ada) == []
    assert [kind for kind, *_ in await _events(conn)] == ["typing_allowed"]
    assert revoked == []


async def test_two_admins_allowing_at_once_record_it_once(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        ben, _ = stack.enter_context(joined(client, a.invite_id, headers=BEN))
        _, cem = stack.enter_context(joined(client, a.invite_id, "Cem"))
        for admin in (ada, ben):
            admin.send({"type": "allow", "participant_id": _id(cem)})
        _sync(ada)
        _sync(ben)
    assert [kind for kind, *_ in await _events(conn)] == ["typing_allowed"]


async def test_an_admins_role_cannot_be_withdrawn(
    client: TestClient, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    """It comes with the sign-in."""
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        _, ben = stack.enter_context(joined(client, a.invite_id, headers=BEN))
        ada.send({"type": "withdraw", "participant_id": _id(ben)})
        assert ada.next("error") == INVALID
        assert _role(client, a, _id(ben)) == "admin"
    assert revoked == []


async def test_unknown_participants_are_invalid(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ada, welcome = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        with joined(client, a.invite_id, "Gone") as (_, gone):
            pass
        ada.next("presence")
        _sync(ada)
        for kind in ("allow", "withdraw", "remove"):
            for pid in (None, 5, "", "x", "\0", [_id(welcome)], str(uuid.uuid4())):
                ada.send({"type": kind, "participant_id": pid})
                assert ada.next("error") == INVALID, (kind, pid)
            ada.send({"type": kind})
            assert ada.next("error") == INVALID
        ada.send({"type": "allow", "participant_id": _id(gone)})  # not here any more
        assert ada.next("error") == INVALID
        assert _role(client, a, _id(gone)) == "watcher"
    assert await _events(conn) == []


async def test_a_typist_who_is_away_can_be_withdrawn(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    """Their permission would outlive a reload, and their pages have a moment of grace."""
    with joined(client, a.invite_id, headers=ADA) as (ada, _):
        with joined(client, a.invite_id, "Cem") as (_, cem):
            _allow(client, ada, _id(cem))
        assert _role(client, a, _id(cem)) == "typist"
        ada.send({"type": "withdraw", "participant_id": _id(cem)})
        ada.next("role", participant_id=_id(cem), reason="withdrawn")
        _sync(ada)
        assert revoked == [(a.id, _id(cem), "watcher")]
    assert (await _events(conn))[-1][0::4] == ("typing_withdrawn", {"participant": "Cem"})


# --- removal (FR-4) -----------------------------------------------------------------------------


async def test_ac4_a_removed_typist_is_out_and_rejoins_as_a_watcher(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
        you = welcome["you"]
        _allow(client, ada, _id(welcome))

        ada.send({"type": "remove", "participant_id": _id(welcome)})

        assert cem.closed_with() == 4412
        while [p["name"] for p in ada.next("presence")["participants"]] != ["Ada"]:
            pass
        assert (a.id, _id(welcome), "watcher") in revoked
        assert {call[1] for call in revoked} == {_id(welcome)}

        # Their token is nobody's now; the link still is.
        _, again = stack.enter_context(
            joined(client, a.invite_id, "Cem", rejoin=you["rejoin_token"])
        )
        assert _id(again) != _id(welcome)
        assert again["you"]["role"] == "watcher"
        assert again["invite_id"] == a.invite_id
    assert (await _events(conn))[1:] == [
        ("participant_removed", a.id, "Ada", "ada-sub", {"participant": "Cem"})
    ]


async def test_ac4_a_removed_account_rejoins_as_a_watcher_an_admin_as_an_admin(
    client: TestClient, a: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, cems = stack.enter_context(joined(client, a.invite_id, headers=CEM))
        ben, bens = stack.enter_context(joined(client, a.invite_id, headers=BEN))
        _allow(client, ada, _id(cems))
        for sock, welcome in ((cem, cems), (ben, bens)):
            ada.send({"type": "remove", "participant_id": _id(welcome)})
            assert sock.closed_with() == 4412
        _, again = stack.enter_context(joined(client, a.invite_id, headers=CEM))
        assert again["you"]["role"] == "watcher"
        _, again = stack.enter_context(joined(client, a.invite_id, headers=BEN))
        assert again["you"]["role"] == "admin"


async def test_someone_who_just_left_can_be_removed(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    with joined(client, a.invite_id, headers=ADA) as (ada, _):
        with joined(client, a.invite_id, "Cem") as (_, welcome):
            _allow(client, ada, _id(welcome))
        ada.send({"type": "remove", "participant_id": _id(welcome)})
        _sync(ada)
        assert {call[1:] for call in revoked} == {(_id(welcome), "watcher")}
        ada.send({"type": "remove", "participant_id": _id(welcome)})
        assert ada.next("error") == INVALID
        token = welcome["you"]["rejoin_token"]
        with joined(client, a.invite_id, "Cem", rejoin=token) as (_, again):
            assert _id(again) != _id(welcome)
    assert [kind for kind, *_ in await _events(conn)] == ["typing_allowed", "participant_removed"]


@contextmanager
def _served(database_url: str) -> Iterator[str]:
    with tcp.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(create_app(settings(database_url)), log_level="warning")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            while not server.started:
                time.sleep(0.01)
            yield f"ws://127.0.0.1:{listener.getsockname()[1]}{SESSIONS}"
        finally:
            server.should_exit = True
            thread.join()


async def test_whoever_is_removed_while_typing_is_told_so(
    database_url: str, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    """A client closed with any other code would come back by itself. Over a real server."""
    # Only that: the test client leaves its own handshake's headers in the dict it is given.
    cookie = {"cookie": ADA["cookie"]}
    with _served(database_url) as url:
        base = f"{url}/{a.invite_id}/ws"
        async with (
            websockets.connect(base, additional_headers=cookie) as ada,
            websockets.connect(f"{base}?name=Cem") as cem,
        ):
            welcome = json.loads(await cem.recv())

            async def flood() -> None:
                while True:
                    await cem.send(json.dumps({"type": "input", "n": 1, "data": "x"}))
                    await asyncio.sleep(0)  # sending alone never gives way

            flooding = asyncio.create_task(flood())
            await asyncio.sleep(0.05)
            await ada.send(json.dumps({"type": "remove", "participant_id": _id(welcome)}))
            with pytest.raises(websockets.ConnectionClosed):
                while True:
                    await cem.recv()
            assert cem.close_code == 4412
            await asyncio.wait([flooding])
            flooding.exception()


# --- the invite link (FR-4) ---------------------------------------------------------------------


async def test_ac4_a_new_link_replaces_the_old_one_for_newcomers_only(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
        _allow(client, ada, _id(welcome))

        answer = _new_invite(client, a.invite_id, ADA)

        assert answer.status_code == 200
        new = answer.json()["invite_id"]
        assert answer.json() == {"invite_id": new}
        assert new != a.invite_id
        for sock in (ada, cem):
            assert sock.next("invite_replaced") == {"type": "invite_replaced", "invite_id": new}
        assert _refused(client, a.invite_id, "Dora") == 4404
        stack.enter_context(joined(client, new, "Dora"))
        # Whoever was in stays, with what they may do, and is let in again by the old link.
        assert _sync(cem)[0]["type"] == "presence"
        assert _role(client, a, _id(welcome)) == "typist"
        token = welcome["you"]["rejoin_token"]
        _, again = stack.enter_context(joined(client, a.invite_id, "Cem", rejoin=token))
        assert (_id(again), again["invite_id"]) == (_id(welcome), new)

        # An admin whose window still has the old link can ask once more.
        newest = _new_invite(client, a.invite_id, ADA).json()["invite_id"]
        assert _refused(client, new, "Eve") == 4404
        assert newest not in (new, a.invite_id)
    assert (await _events(conn))[1:] == [("invite_replaced", a.id, "Ada", "ada-sub", {})] * 2


async def test_ac4_nothing_else_replaces_the_link(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, now: FrozenClock
) -> None:
    with ExitStack() as stack:
        with joined(client, a.invite_id, headers=ADA) as (ada, _):
            _, cem = stack.enter_context(joined(client, a.invite_id, "Cem"))
            _, dora = stack.enter_context(joined(client, a.invite_id, "Dora"))
            _allow(client, ada, _id(cem))
            ada.send({"type": "withdraw", "participant_id": _id(cem)})
            ada.next("role", reason="withdrawn")
            _allow(client, ada, _id(cem))
            ada.send({"type": "remove", "participant_id": _id(dora)})
            _sync(ada)
        now.advance(timedelta(minutes=11))
        _tick(client)
    assert await repo.list_invites(conn, a.id) == [a.invite_id]


# --- the lapse (FR-7) ---------------------------------------------------------------------------


async def test_ac7_ten_minutes_without_an_admin_end_every_permission(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    now: FrozenClock,
    revoked: list[tuple],
) -> None:
    with ExitStack() as stack:
        with joined(client, a.invite_id, headers=ADA) as (ada, _):
            cem, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
            pid = _id(welcome)
            _allow(client, ada, pid)
        while len(cem.next("presence")["participants"]) != 1:
            pass
        now.advance(timedelta(minutes=9, seconds=59))
        _tick(client)
        assert _role(client, a, pid) == "typist"
        assert _sync(cem) == []

        now.advance(timedelta(seconds=1))
        _tick(client)

        told = {"type": "role", "participant_id": pid, "role": "watcher", "reason": "lapsed"}
        assert _sync(cem) == [told]
        assert revoked == [(a.id, pid, "watcher")]
        _tick(client)  # only once
        assert _sync(cem) == []
        with joined(client, a.invite_id, headers=ADA):  # not restored
            assert _role(client, a, pid) == "watcher"
    kind, session_id, _, account_id, detail = (await _events(conn))[-1]
    assert (kind, session_id, account_id) == ("typing_lapsed", a.id, None)
    assert detail == {"participant": "Cem"}
    assert len(await _events(conn)) == 2


async def test_ac7_an_admin_back_before_the_check_rescues_nothing(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, now: FrozenClock
) -> None:
    with ExitStack() as stack:
        with joined(client, a.invite_id, headers=ADA) as (ada, _):
            _, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
            pid = _id(welcome)
            _allow(client, ada, pid)
        now.advance(timedelta(minutes=10))
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        assert _role(client, a, pid) == "watcher"
        # Allowed anew at once: the lapse is told and recorded all the same, and first.
        ada.send({"type": "allow", "participant_id": pid})
        assert ada.next("role")["reason"] == "lapsed"
        assert ada.next("role")["reason"] == "allowed"
        _tick(client)
        assert _role(client, a, pid) == "typist"
    kinds = [kind for kind, *_ in await _events(conn)]
    assert sorted(kinds) == ["typing_allowed", "typing_allowed", "typing_lapsed"]


async def test_ac7_the_lapse_of_someone_away_is_recorded_too(
    client: TestClient, conn: asyncpg.Connection, a: repo.PlaygroundSession, now: FrozenClock
) -> None:
    with (
        joined(client, a.invite_id, headers=ADA) as (ada, _),
        joined(client, a.invite_id, "Cem") as (_, welcome),
    ):
        _allow(client, ada, _id(welcome))
    now.advance(timedelta(minutes=10))
    _tick(client)
    assert (await _events(conn))[-1][0::4] == ("typing_lapsed", {"participant": "Cem"})


async def test_the_app_checks_by_itself(
    database_url: str,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    now: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert TICK_SECONDS <= 1
    monkeypatch.setattr(service, "TICK_SECONDS", 0.02)
    with TestClient(create_app(settings(database_url))) as client, ExitStack() as stack:
        playground = playground_of(client)
        failed = threading.Event()
        tick = playground.tick

        async def fails_once(pool: asyncpg.Pool) -> None:
            monkeypatch.setattr(playground, "tick", tick)
            failed.set()
            raise RuntimeError

        monkeypatch.setattr(playground, "tick", fails_once)
        with joined(client, a.invite_id, headers=ADA) as (ada, _):
            cem, welcome = stack.enter_context(joined(client, a.invite_id, "Cem"))
            _allow(client, ada, _id(welcome))
            assert await asyncio.to_thread(failed.wait, 2)
        now.advance(timedelta(minutes=10))
        assert cem.next("role", reason="lapsed")["participant_id"] == _id(welcome)


# --- who may (FR-5) -----------------------------------------------------------------------------


async def test_ac5_the_messages_are_admins_only(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
    revoked: list[tuple],
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, cems = stack.enter_context(joined(client, a.invite_id, "Cem"))
        dora, doras = stack.enter_context(joined(client, a.invite_id, "Dora"))
        ben, _ = stack.enter_context(joined(client, b.invite_id, headers=BEN))
        _allow(client, ada, _id(cems))
        for sock in (cem, dora, ben):
            _sync(sock)
        for kind in ("allow", "withdraw", "remove"):
            for target in (cems, doras):
                for sock, refusal in ((cem, FORBIDDEN), (dora, FORBIDDEN), (ben, INVALID)):
                    # Ben is an admin, but not of this session.
                    sock.send({"type": kind, "participant_id": _id(target)})
                    assert sock.json() == refusal, kind
        assert _role(client, a, _id(cems)) == "typist"
        assert _role(client, a, _id(doras)) == "watcher"
        assert playground_of(client).present_count(a.id) == 3
    assert [kind for kind, *_ in await _events(conn)] == ["typing_allowed"]
    assert revoked == []


async def test_ac5_the_route_is_for_admins_in_the_session(
    client: TestClient,
    conn: asyncpg.Connection,
    a: repo.PlaygroundSession,
    b: repo.PlaygroundSession,
) -> None:
    with ExitStack() as stack:
        ada, _ = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        _, cems = stack.enter_context(joined(client, a.invite_id, headers=CEM))
        stack.enter_context(joined(client, b.invite_id, headers=BEN))
        refused = [
            _new_invite(client, a.invite_id),  # not signed in
            _new_invite(client, a.invite_id, CEM),  # a watcher
            _new_invite(client, a.invite_id, BEN),  # an admin elsewhere
            _new_invite(client, a.invite_id, ADA | {"origin": "https://evil.example"}),
        ]
        _allow(client, ada, _id(cems))
        refused.append(_new_invite(client, a.invite_id, CEM))  # a typist
        assert [r.status_code for r in refused] == [403] * 5
        assert refused[2].json() == {"code": "forbidden"}
        assert (await repo.list_invites(conn, a.id)) == [a.invite_id]

        assert _new_invite(client, "nothing", ADA).status_code == 404
        await conn.execute("update playground_session set stale_at = now() where id = $1", a.id)
        stale = _new_invite(client, a.invite_id, ADA)
        assert (stale.status_code, stale.json()) == (409, {"code": "session_stale"})
    assert (await repo.list_invites(conn, a.id)) == [a.invite_id]
    assert "invite_replaced" not in [kind for kind, *_ in await _events(conn)]


async def test_ac5_an_admin_role_lost_in_the_sign_in_ends_on_the_next_check(
    client: TestClient, a: repo.PlaygroundSession, revoked: list[tuple]
) -> None:
    demoted = signed_in("ada-sub", name="Ada")
    with ExitStack() as stack:
        _, first = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        _, cems = stack.enter_context(joined(client, a.invite_id, "Cem"))
        assert _new_invite(client, a.invite_id, demoted).status_code == 403
        ada, again = stack.enter_context(joined(client, a.invite_id, headers=demoted))
        assert (_id(again), again["you"]["role"]) == (_id(first), "watcher")
        assert revoked == [(a.id, _id(first), "watcher")]
        ada.send({"type": "allow", "participant_id": _id(cems)})
        assert ada.next("error") == FORBIDDEN
        # Not in the session as an admin any more, whatever an old cookie says.
        assert _new_invite(client, a.invite_id, ADA).status_code == 403


async def test_an_ended_sign_in_is_noticed_without_anyone_asking(
    client: TestClient, a: repo.PlaygroundSession, now: FrozenClock, revoked: list[tuple]
) -> None:
    with ExitStack() as stack:
        ada, adas = stack.enter_context(joined(client, a.invite_id, headers=ADA))
        cem, cems = stack.enter_context(joined(client, a.invite_id, "Cem"))
        _allow(client, ada, _id(cems))
        _sync(cem)
        now.advance(timedelta(hours=1, seconds=1))
        _tick(client)
        assert [p["role"] for p in cem.next("presence")["participants"]] == ["watcher", "typist"]
        assert revoked == [(a.id, _id(adas), "watcher")]
        ada.send({"type": "withdraw", "participant_id": _id(cems)})
        assert ada.next("error") == FORBIDDEN
        # From then on there is no admin here (FR-7).
        now.advance(timedelta(minutes=10))
        _tick(client)
        assert cem.next("role")["reason"] == "lapsed"


async def test_without_a_session_open_the_check_does_nothing(client: TestClient) -> None:
    _tick(client)
