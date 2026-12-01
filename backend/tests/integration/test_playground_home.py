"""Spec 023 task 37: the playground tile in `GET /api/home` (plan.md "In the app"). FR-22; AC-22.

A real database and the real app, with people connected over the real socket. Home has no push
channel (spec 017 plan, "polling only"): what tells a home screen that something changed is the
next snapshot, so that is what each change is checked in.
"""

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app import clock
from app import db as app_db
from app.main import create_app
from app.playground import repo, service, stale
from app.playground.socket import CLOSE_REMOVED
from tests.integration.playground_app import (
    SESSIONS,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
PAT = signed_in("pat-sub", "editor", name="Pat Participant")
UMA = signed_in("uma-sub", "editor", name="Uma")
PAT_PROMOTED = signed_in("pat-sub", "admin", name="Pat Participant")
ADA_DEMOTED = signed_in("ada-sub", "editor", name="Ada")

TITLE = "Container night"
GUEST = "Gus Guest"


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session, chess_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def client(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    monkeypatch.setattr(service, "TICK_SECONDS", 3600)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    """Ada's, under a title nothing else has."""
    created = await repo.create_session(conn, "ada-sub", "Ada")
    await conn.execute("update playground_session set title = $1", TITLE)
    return created


def _get(client: TestClient, headers: dict[str, str]) -> httpx.Response:
    client.cookies.clear()  # each request is who its headers say
    return client.get("/api/home", headers=headers)


def _home(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = _get(client, headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _tiles(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    return [t for t in _home(client, headers)["sessions"] if t["kind"] == "playground"]


def _people(client: TestClient, headers: dict[str, str]) -> list[str]:
    """The names on the one tile there is; none: no tile."""
    tiles = _tiles(client, headers)
    assert len(tiles) <= 1
    return [p["name"] for t in tiles for p in t["participants"]]


def _token(rejoin_token: str) -> dict[str, str]:
    return {"x-rejoin-token": rejoin_token}


def _request(
    client: TestClient, method: str, path: str, headers: dict[str, str], status: int
) -> httpx.Response:
    client.cookies.clear()
    response = client.request(method, path, headers=headers)
    assert response.status_code == status, response.text
    return response


async def _until(check: Callable[[], Any]) -> None:
    async with asyncio.timeout(5):
        while not check():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def _on_loop(client: TestClient, call: Callable[[asyncpg.Pool], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        return await call(client.app.state.pool)  # type: ignore[attr-defined]

    return on_app_loop(client, run)


async def _chess_invitee(conn: asyncpg.Connection) -> dict[str, str]:
    token = secrets.token_urlsafe(32)
    game = await conn.fetchval(
        "insert into chess_session (invite_id) values ($1) returning id", secrets.token_urlsafe(16)
    )
    await conn.execute(
        """insert into chess_participant (session_id, display_name, rejoin_token_hash)
           values ($1, 'Chris', $2)""",
        game,
        repo.hash_token(token),
    )
    return _token(token)


async def test_ac22_the_tile_of_a_live_session(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        joined(client, session.invite_id, headers=ADA) as (_, ada),
        joined(client, session.invite_id, GUEST) as (_, guest),
    ):
        (tile,) = _tiles(client, ADA)

    assert tile == {
        "id": str(session.id),
        "invite_id": session.invite_id,
        "kind": "playground",
        "title": TITLE,
        "host": {"id": ada["you"]["participant_id"], "name": "Ada"},
        "live": True,
        "participant_count": 2,
        "participants": [
            {"id": ada["you"]["participant_id"], "name": "Ada", "avatar_url": None},
            {"id": guest["you"]["participant_id"], "name": GUEST, "avatar_url": None},
        ],
        "last_active_at": None,
        "has_preview": False,
    }
    assert "ada-sub" not in repr(tile)


async def test_ac22_participants_and_admins_get_it_nobody_else_any_trace(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    other = await repo.create_session(conn, "ben-sub", "Ben")
    chess = await _chess_invitee(conn)
    with (
        joined(client, session.invite_id, headers=PAT) as (_, pat),
        joined(client, session.invite_id, GUEST) as (_, guest),
        # A guest of another playground session.
        joined(client, other.invite_id, "Otto") as (_, stranger),
    ):
        assert len(_tiles(client, ADA)) == len(_tiles(client, BEN)) == 2  # admins: all of them
        for headers in (PAT, _token(guest["you"]["rejoin_token"])):
            (tile,) = _tiles(client, headers)
            assert tile["id"] == str(session.id)
        assert _home(client, PAT)["live_participant_count"] == 2
        assert _home(client, BEN)["live_participant_count"] == 3

        traces = [
            TITLE,
            session.invite_id,
            str(session.id),
            *(p["you"]["participant_id"] for p in (pat, guest)),
            "Pat Participant",
            GUEST,
        ]
        for headers in (UMA, chess, _token(stranger["you"]["rejoin_token"])):
            text = _get(client, headers).text
            assert [t for t in traces if t in text] == []
        for headers in (UMA, chess):
            assert "playground" not in _get(client, headers).text.lower()
        assert _home(client, UMA)["live_participant_count"] == 0

        nobody = _get(client, _token("made-up"))
        assert nobody.status_code == 401
        assert _get(client, {}).status_code == 401


async def test_an_admin_is_who_the_sign_in_says_now(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, GUEST):
        assert _tiles(client, PAT) == []
        assert len(_tiles(client, PAT_PROMOTED)) == 1
        # The host, who never joined and is no admin any more.
        assert _tiles(client, ADA_DEMOTED) == []
        (tile,) = _tiles(client, ADA)
        assert tile["host"] == {"id": None, "name": "Ada"}


async def test_the_preview_endpoint_has_nothing_for_it(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, headers=ADA):
        _request(client, "GET", f"/api/home/preview/{session.id}", ADA, 404)
        _request(client, "GET", f"/api/home/preview/{session.id}", UMA, 404)


async def test_more_people_than_avatars(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        joined(client, session.invite_id, headers=ADA),
        joined(client, session.invite_id, "One"),
        joined(client, session.invite_id, "Two"),
        joined(client, session.invite_id, "Three"),
        joined(client, session.invite_id, "Four"),
    ):
        (tile,) = _tiles(client, ADA)
    assert tile["participant_count"] == 5
    assert [p["name"] for p in tile["participants"]] == ["Ada", "One", "Two", "Three"]


async def test_live_tiles_of_all_kinds_the_most_recently_active_first(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    newer = await repo.create_session(conn, "ben-sub", "Ben")
    with (
        joined(client, newer.invite_id, "Otto"),
        joined(client, session.invite_id, GUEST),
    ):
        assert [t["id"] for t in _tiles(client, ADA)] == [str(session.id), str(newer.id)]
        assert _home(client, ADA)["idle_total"] == 0


async def test_create_join_and_leave_are_in_the_next_snapshot(client: TestClient) -> None:
    created = _request(client, "POST", SESSIONS, ADA, 201).json()["invite_id"]
    # Nobody is in it yet: not live, so no tile (FR-22).
    assert _tiles(client, ADA) == _tiles(client, BEN) == []

    with joined(client, created, headers=ADA):
        for headers in (ADA, BEN):
            assert _people(client, headers) == ["Ada"]
        with joined(client, created, headers=PAT):
            for headers in (ADA, BEN, PAT):
                assert _people(client, headers) == ["Ada", "Pat Participant"]
            assert _home(client, UMA)["sessions"] == []
        for headers in (ADA, BEN, PAT):  # who left is still a participant
            await _until(lambda h=headers: _people(client, h) == ["Ada"])
    for headers in (ADA, BEN, PAT):
        await _until(lambda h=headers: _tiles(client, h) == [])


async def test_a_removed_participant_loses_the_tile(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        joined(client, session.invite_id, headers=ADA) as (ada, _),
        joined(client, session.invite_id, headers=PAT) as (pat, pat_welcome),
        joined(client, session.invite_id, GUEST) as (guest, guest_welcome),
    ):
        guest_token = _token(guest_welcome["you"]["rejoin_token"])
        assert len(_tiles(client, PAT)) == len(_tiles(client, guest_token)) == 1

        for sock, welcome in ((pat, pat_welcome), (guest, guest_welcome)):
            participant_id = welcome["you"]["participant_id"]
            ada.send({"type": "remove", "participant_id": participant_id})
            assert sock.closed_with() == CLOSE_REMOVED

        assert _people(client, BEN) == ["Ada"]
        text = _get(client, PAT).text
        assert [t for t in (TITLE, session.invite_id, "Ada") if t in text] == []
        assert _get(client, guest_token).status_code == 401


async def test_a_hidden_session_is_off_the_home_screen_until_they_come_back(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, headers=ADA):
        with joined(client, session.invite_id, headers=PAT):
            assert len(_tiles(client, PAT)) == 1
        await conn.execute(
            "update playground_participant set hidden_at = now() where account_id = 'pat-sub'"
        )
        assert _tiles(client, PAT) == []
        with joined(client, session.invite_id, headers=PAT):
            assert len(_tiles(client, PAT)) == 1


async def test_a_deleted_session_is_gone_from_the_next_snapshot(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        joined(client, session.invite_id, headers=ADA),
        joined(client, session.invite_id, headers=PAT),
    ):
        _request(client, "DELETE", f"{SESSIONS}/{session.invite_id}", ADA, 204)
        for headers in (ADA, BEN, PAT):
            assert TITLE not in _get(client, headers).text


async def test_a_stale_session_is_gone_from_the_next_snapshot_until_reactivated_and_joined(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, headers=PAT):
        await conn.execute(
            "update playground_session set last_active_at = $1", clock.now() - timedelta(days=31)
        )
        # Marked, but those in it are not out yet.
        await conn.execute("update playground_session set stale_at = now()")
        assert _tiles(client, PAT) == _tiles(client, BEN) == []
        await conn.execute("update playground_session set stale_at = null")
        assert len(_tiles(client, PAT)) == 1

        marked = _on_loop(client, lambda pool: stale.check(pool, playground_of(client)))
        assert marked == [session.id]
        assert _tiles(client, PAT) == _tiles(client, BEN) == []

    _request(client, "POST", f"{SESSIONS}/{session.invite_id}/reactivate", BEN, 200)
    assert _tiles(client, BEN) == []  # not live
    with joined(client, session.invite_id, headers=PAT):
        assert _people(client, PAT) == _people(client, BEN) == ["Pat Participant"]


async def test_a_replaced_link_is_not_on_the_tile(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    new = await repo.replace_invite(conn, session.id)
    with joined(client, new, GUEST) as (_, guest):
        for headers in (ADA, _token(guest["you"]["rejoin_token"])):
            (tile,) = _tiles(client, headers)
            assert tile["invite_id"] == new
            assert session.invite_id not in _get(client, headers).text


async def test_a_host_who_hid_a_session_they_never_joined_is_no_participant(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    """Hiding it leaves a placeholder row: removed and hidden (task 38)."""
    await conn.execute(
        """insert into playground_participant
                (session_id, name, account_id, rejoin_token_hash, color, removed_at, hidden_at)
           values ($1, 'Ada', 'ada-sub', $2, 0, now(), now())""",
        session.id,
        repo.hash_token("placeholder"),
    )
    with joined(client, session.invite_id, GUEST):
        assert _tiles(client, ADA_DEMOTED) == []
        (tile,) = _tiles(client, BEN)
        assert tile["host"] == {"id": None, "name": "Ada"}
        assert [p["name"] for p in tile["participants"]] == [GUEST]
        assert _get(client, _token("placeholder")).status_code == 401
