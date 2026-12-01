"""Spec 023 task 39: the event record (plan.md "Contracts — HTTP", `GET /events`). FR-21; AC-21.

A real database and the real app; `machine_client` has the real test machine, `client` has none.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app import clock
from app import db as app_db
from app.main import create_app
from app.playground import repo, service
from app.playground.machine import Machine
from tests.conftest import FrozenClock
from tests.integration.playground_app import (
    SESSIONS,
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
from tests.integration.test_playground_ws_terminals import View, _in

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
EVENTS = "/api/playground/events"

MARKER = "kumquat-marker"
WEB = (
    "docker run -d --name web -p 8080:8000 python:3.12-alpine python -m http.server 8000"
    " > /dev/null; until wget -qO /dev/null http://127.0.0.1:8080/; do sleep .05; done 2> /dev/null"
)


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def client(database_url: str, conn: asyncpg.Connection) -> AsyncIterator[TestClient]:
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def images(machine: Machine) -> AsyncIterator[None]:  # noqa: F811
    """A reset removes the base images, which every other machine test needs."""
    yield
    await sh(machine, "playground-load-images > /dev/null")
    await clean(machine)


@pytest.fixture
async def machine_client(
    database_url: str,
    conn: asyncpg.Connection,
    images: None,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    # The test runs `tick`, so that nothing depends on how long it takes.
    monkeypatch.setattr(service, "TICK_SECONDS", 3600)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
def now(frozen_clock: FrozenClock) -> FrozenClock:
    """Stands still, at the real time: the sign-in cookies end an hour after that."""
    frozen_clock._monkeypatch.setattr(clock, "_override", None)
    frozen_clock.set(clock.now())
    return frozen_clock


def _request(
    client: TestClient, method: str, path: str, headers: dict[str, str] | None = None, **body: Any
) -> httpx.Response:
    client.cookies.clear()  # each request is who its headers say
    return client.request(method, path, headers=headers or {}, json=body or None)


def _read(client: TestClient, query: str = "", headers: dict[str, str] = ADA) -> list[dict]:
    answer = _request(client, "GET", f"{EVENTS}{query}", headers)
    assert answer.status_code == 200, answer.text
    events: list[dict] = answer.json()
    return events


async def _add(conn: asyncpg.Connection, count: int) -> list[repo.Event]:
    session = await repo.create_session(conn, "ada-sub", "Ada")
    return [
        await repo.add_event(
            conn,
            session.id,
            "terminal_opened",
            "Ada",
            actor_account_id="ada-sub",
            terminal=n % 4 + 1,
        )
        for n in range(count)
    ]


# --- reading --------------------------------------------------------------------------------------


async def test_ac21_an_admin_reads_every_sessions_events_newest_first(
    client: TestClient, conn: asyncpg.Connection, now: FrozenClock
) -> None:
    a = await repo.create_session(conn, "ada-sub", "Ada")
    b = await repo.create_session(conn, "ben-sub", "Ben")
    first = await repo.add_event(conn, a.id, "connected", "Ada", actor_account_id="ada-sub")
    now.advance(timedelta(minutes=1))
    second = await repo.add_event(conn, b.id, "typing_lapsed", "System", participant="Cem")
    expected = [
        {
            "id": second.id,
            "at": second.at,
            "actor_name": "System",
            "kind": "typing_lapsed",
            "detail": {"participant": "Cem"},
            "session_id": str(b.id),
            "session_host": None,
            "session_started_at": None,
        },
        {
            "id": first.id,
            "at": first.at,
            "actor_name": "Ada",
            "kind": "connected",
            "detail": {},
            "session_id": str(a.id),
            "session_host": None,
            "session_started_at": None,
        },
    ]
    # Whoever the admin is, in the sessions or not.
    for headers in (ADA, BEN, signed_in("cleo-sub", "admin")):
        events = _read(client, headers=headers)
        assert [e | {"at": datetime.fromisoformat(e["at"])} for e in events] == expected
        assert all(e["at"].endswith(("Z", "+00:00")) for e in events)

    # It outlives its session.
    assert _request(client, "DELETE", f"{SESSIONS}/{a.invite_id}", ADA).status_code == 204
    assert [e["kind"] for e in _read(client)] == ["session_deleted", "typing_lapsed", "connected"]


async def test_an_empty_record(client: TestClient, conn: asyncpg.Connection) -> None:
    assert _read(client) == []


async def test_at_most_50_at_a_time_and_then_those_before(
    client: TestClient, conn: asyncpg.Connection
) -> None:
    ids = [e.id for e in reversed(await _add(conn, 53))]

    def read(query: str) -> list[int]:
        return [e["id"] for e in _read(client, query)]

    assert read("") == read("?limit=50") == ids[:50]
    assert read(f"?before={ids[49]}&limit=50") == ids[50:]
    assert read(f"?before={ids[52]}") == []
    assert read("?limit=2") == ids[:2]
    assert read(f"?before={ids[1]}&limit=2") == ids[2:4]
    assert read(f"?before={2**63 - 1}&limit=1") == ids[:1]


@pytest.mark.parametrize(
    "query",
    ["limit=51", "limit=0", "limit=-1", "limit=x", "before=x", "before=-1", f"before={2**63}"],
)
async def test_other_pages_are_refused(
    client: TestClient, conn: asyncpg.Connection, query: str
) -> None:
    assert _request(client, "GET", f"{EVENTS}?{query}", ADA).status_code == 422


async def test_ac21_nobody_else_reads_it(client: TestClient, conn: asyncpg.Connection) -> None:
    await _add(conn, 1)
    others = [
        {},
        signed_in("pat-sub"),
        signed_in("pat-sub", "editor"),
        signed_in("ada-sub", "editor", name="Ada"),  # hosted the session, and is no admin any more
    ]
    for headers in others:
        answer = _request(client, "GET", EVENTS, headers)
        assert answer.status_code == 403
        assert answer.json() == {"error": "missing_role", "role": "admin"}


# --- everything there is to record ----------------------------------------------------------------


async def _recorded(conn: asyncpg.Connection, count: int) -> None:
    async with asyncio.timeout(5):
        while await conn.fetchval("select count(*) from playground_event") < count:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def _left(client: TestClient, session: repo.PlaygroundSession, count: int) -> None:
    """Waits until that many are still there."""
    async with asyncio.timeout(5):
        while playground_of(client).present_count(session.id) != count:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def _tick(client: TestClient) -> None:
    on_app_loop(client, playground_of(client).tick, client.app.state.pool)  # type: ignore[attr-defined]


def _role(admin: View, kind: str, who: View, role: str) -> None:
    admin.send({"type": kind, "participant_id": who.id})
    admin.next("role", participant_id=who.id, role=role)


@pytest.mark.slow
async def test_ac21_every_event_has_actor_and_time_and_nothing_typed_or_printed(
    machine_client: TestClient,
    conn: asyncpg.Connection,
    machine: Machine,  # noqa: F811
    now: FrozenClock,
) -> None:
    client = machine_client
    await sh(machine, WEB)
    wanted: list[tuple[str, str, dict, datetime]] = []

    def expect(kind: str, actor: str, **detail: str | int) -> None:
        """Now, and in this order."""
        wanted.append((kind, actor, detail, clock.now().astimezone(UTC)))

    async def later(minutes: int) -> None:
        """An event is recorded just after everyone is told: not while the time changes."""
        await _recorded(conn, len(wanted))
        now.advance(timedelta(minutes=minutes))

    invite = _request(client, "POST", SESSIONS, ADA).json()["invite_id"]
    expect("session_created", "Ada")

    def act(action: str, headers: dict[str, str] = ADA, **body: Any) -> httpx.Response:
        answer = _request(client, "POST", f"{SESSIONS}/{invite}/{action}", headers, **body)
        assert answer.status_code == 200, answer.text
        return answer

    [session] = await repo.list_sessions(conn)
    with _in(client, invite, "Wim") as wim:
        with _in(client, invite, headers=ADA) as ada:
            await later(1)
            act("connect", take_over=False)
            ada.next("machine", machine="up", connected=True)
            expect("connected", "Ada")
            _role(ada, "allow", wim, "typist")
            expect("typing_allowed", "Ada", participant="Wim")

            # Typed, printed, a file's name, a terminal's name, the path of a page, a message.
            await later(1)
            wim.next("role", participant_id=wim.id, role="typist")
            n = wim.open()
            expect("terminal_opened", "Wim", terminal=n)
            wim.type(n, f"touch ~/{MARKER}; echo out-{MARKER}; ls ~\n")
            wim.until(n, f"out-{MARKER}\r\n")
            wim.until(n, MARKER)
            await sh(machine, f"rm {MARKER}")
            wim.send({"type": "rename_terminal", "n": n, "name": MARKER})
            wim.next("terminal_renamed", name=MARKER)
            wim.send({"type": "open_page", "port": 8080, "path": f"/{MARKER}"})
            view_url = wim.next("page_ready")["view_url"]
            answer = _request(client, "GET", f"{view_url}{MARKER}")
            assert answer.status_code == 404  # the container's
            assert MARKER in await sh(machine, "docker logs web 2>&1")
            wim.send({"type": "page_path", "port": 8080, "path": f"/{MARKER}?{MARKER}#{MARKER}"})
            wim.send({"type": "chat_send", "client_id": "c", "text": MARKER})
            wim.settled()
            wim.send({"type": "close_terminal", "n": n})
            wim.next("terminal_closed", n=n)
            expect("terminal_closed", "Wim", terminal=n, reason="closed")

        await _left(client, session, 1)
        await later(10)
        _tick(client)
        wim.next("role", participant_id=wim.id, reason="lapsed")
        expect("typing_lapsed", "System", participant="Wim")

        with (
            _in(client, invite, headers=ADA) as ada,
            _in(client, invite, headers=BEN) as ben,
            _in(client, invite, "Gus") as gus,
        ):
            _role(ben, "allow", gus, "typist")
            expect("typing_allowed", "Ben", participant="Gus")
            _role(ben, "withdraw", gus, "watcher")
            expect("typing_withdrawn", "Ben", participant="Gus")
            await later(1)
            ben.send({"type": "remove", "participant_id": gus.id})
            assert gus.closed_with() == 4412
            expect("participant_removed", "Ben", participant="Gus")

            invite = act("invite").json()["invite_id"]
            expect("invite_replaced", "Ada")
            act("reset", BEN)
            expect("reset", "Ben")
            n = ada.open_unused()
            expect("terminal_opened", "Ada", terminal=n)

    await _left(client, session, 0)
    _tick(client)
    await later(15)
    _tick(client)
    expect("terminal_closed", "System", terminal=n, reason="idle")
    await _recorded(conn, len(wanted))

    with _in(client, invite, headers=BEN):
        act("disconnect", BEN)
    expect("disconnected", "Ben")
    assert _request(client, "DELETE", f"{SESSIONS}/{invite}", ADA).status_code == 204
    expect("session_deleted", "Ada")
    await _recorded(conn, len(wanted))

    events = list(reversed(_read(client)))
    assert [
        (e["kind"], e["actor_name"], e["detail"], datetime.fromisoformat(e["at"])) for e in events
    ] == wanted
    assert {e["session_id"] for e in events} == {str(session.id)}
    # The session is gone by now; what it was is still said.
    created = next(e for e in events if e["kind"] == "session_created")
    assert {(e["session_host"], e["session_started_at"]) for e in events} == {
        (created["actor_name"], created["at"])
    }
    assert {e["kind"] for e in events} == repo.EVENT_DETAIL.keys()
    rows = await conn.fetch("select e::text as row from playground_event e")
    assert len(rows) == len(wanted)
    for text in [*(row["row"] for row in rows), str(events)]:
        assert MARKER not in text
