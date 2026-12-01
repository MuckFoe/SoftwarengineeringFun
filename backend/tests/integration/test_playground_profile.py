"""Spec 023 task 38: playground sessions in `GET /api/me/sessions` (spec.md FR-23, FR-24; AC-24).

The list gives out the session's current invite, so it also says who may not have it: a removed
participant gets no new link this way (FR-4). A real database and the real app, no machine.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import create_app
from app.playground import repo
from tests.conftest import FrozenClock
from tests.integration.playground_app import joined, settings, signed_in

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
PAT = signed_in("pat-sub", "editor", name="Pat")
SAM = signed_in("sam-sub", "editor", name="Sam")
# Hosted a session as an admin, and is none any more.
ADA_DEMOTED = signed_in("ada-sub", "editor", name="Ada")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

ME = "/api/me/sessions"


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session, chess_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def client(database_url: str, conn: asyncpg.Connection) -> AsyncIterator[TestClient]:
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    """Ada's, who never joined it."""
    return await repo.create_session(conn, "ada-sub", "Ada")


async def _join(
    conn: asyncpg.Connection, session: repo.PlaygroundSession, who: str
) -> repo.Participant:
    participant, _ = await repo.join_as_account(
        conn, session.id, f"{who}-sub", who.title(), f"token-{who}", color=0
    )
    return participant


def _list(client: TestClient, headers: dict[str, str]) -> list[dict]:
    answer = client.get(ME, headers=headers)
    assert answer.status_code == 200, answer.text
    rows: list[dict] = answer.json()
    return rows


def _invites(client: TestClient, headers: dict[str, str]) -> list[str]:
    return [row["invite_id"] for row in _list(client, headers)]


def _hide(client: TestClient, invite: str, headers: dict[str, str]) -> int:
    return client.post(f"{ME}/playground/{invite}/hide", headers=headers).status_code


def _delete(client: TestClient, invite: str, headers: dict[str, str]) -> int:
    return client.delete(f"{ME}/playground/{invite}", headers=headers).status_code


# --- listing ---------------------------------------------------------------------------------


async def test_ac24_a_participant_sees_it_the_admin_host_too_and_nobody_else(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "pat")
    row = {
        "kind": "playground",
        "invite_id": session.invite_id,
        "title": "Docker playground",
        "last_activity_at": session.last_active_at.isoformat(),
        "stale": False,
        "live": False,
    }
    assert _list(client, PAT) == [row | {"hosted_by_me": False, "can_delete": False}]
    # FR-23: without ever having joined.
    assert _list(client, ADA) == [row | {"hosted_by_me": True, "can_delete": True}]
    assert _list(client, SAM) == []
    assert _list(client, BEN) == []  # an admin, but neither in it nor its host
    assert client.get(ME).status_code == 401


async def test_a_host_who_also_joined_is_listed_once_and_another_admin_may_delete(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "ada")
    await _join(conn, session, "ben")
    (hosts,) = _list(client, ADA)
    (others,) = _list(client, BEN)
    assert (hosts["hosted_by_me"], hosts["can_delete"]) == (True, True)
    assert (others["hosted_by_me"], others["can_delete"]) == (False, True)


async def test_the_current_invite_is_listed_never_a_replaced_one(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "pat")
    new = await repo.replace_invite(conn, session.id)
    assert _invites(client, PAT) == [new]
    assert _invites(client, ADA) == [new]


async def test_fr4_a_removed_participant_gets_no_new_link_until_they_rejoin(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    pat = await _join(conn, session, "pat")
    await repo.remove_participant(conn, session.id, pat.id)
    new = await repo.replace_invite(conn, session.id)
    assert _list(client, PAT) == []
    await _join(conn, session, "pat")
    assert _invites(client, PAT) == [new]


async def test_a_host_who_is_no_admin_any_more_is_like_any_participant(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    assert _list(client, ADA_DEMOTED) == []
    ada = await _join(conn, session, "ada")
    (row,) = _list(client, ADA_DEMOTED)
    assert (row["hosted_by_me"], row["can_delete"]) == (True, False)
    assert _delete(client, session.invite_id, ADA_DEMOTED) == 403
    await repo.remove_participant(conn, session.id, ada.id)
    assert _list(client, ADA_DEMOTED) == []


async def test_order_and_stale_as_the_other_kinds(
    client: TestClient, conn: asyncpg.Connection, frozen_clock: FrozenClock
) -> None:
    sessions = []
    for days in (3, 1):
        frozen_clock.set(NOW - timedelta(days=days))
        sessions.append(await repo.create_session(conn, "ada-sub", "Ada"))
    older, newer = sessions
    await conn.execute("update playground_session set stale_at = $2 where id = $1", older.id, NOW)
    chess = await conn.fetchval(
        "insert into chess_session (invite_id, last_activity_at) values ('c1', $1) returning id",
        NOW - timedelta(days=2),
    )
    await conn.execute(
        "insert into chess_participant (session_id, display_name, account_sub, rejoin_token_hash) "
        "values ($1, 'Ada', 'ada-sub', 'x')",
        chess,
    )
    frozen_clock._monkeypatch.undo()
    assert [(r["kind"], r["invite_id"], r["stale"]) for r in _list(client, ADA)] == [
        ("playground", newer.invite_id, False),
        ("chess", "c1", False),
        ("playground", older.invite_id, True),
    ]


async def test_live_while_somebody_is_connected(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, "Guest"):
        assert [r["live"] for r in _list(client, ADA)] == [True]


# --- hiding ----------------------------------------------------------------------------------


async def test_hiding_takes_it_off_the_callers_list_only_until_they_join_again(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "pat")
    await _join(conn, session, "ada")
    assert _hide(client, session.invite_id, PAT) == 204
    assert _hide(client, session.invite_id, PAT) == 204
    assert _list(client, PAT) == []
    assert _invites(client, ADA) == [session.invite_id]
    assert _hide(client, session.invite_id, ADA) == 204
    assert _list(client, ADA) == []
    with joined(client, session.invite_id, headers=PAT):
        assert _invites(client, PAT) == [session.invite_id]


async def test_a_host_who_never_joined_can_hide_it_and_join_later(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    for _ in range(2):
        assert _hide(client, session.invite_id, ADA) == 204
        assert _list(client, ADA) == []
    assert await repo.list_participants(conn, session.id) == []
    with joined(client, session.invite_id, headers=ADA) as (_, welcome):
        assert [(p["name"], p["role"]) for p in welcome["participants"]] == [("Ada", "admin")]
        assert _invites(client, ADA) == [session.invite_id]


async def test_hiding_works_by_a_replaced_invite_and_only_for_a_session_of_the_caller(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "pat")
    await repo.replace_invite(conn, session.id)
    for headers in (SAM, BEN):
        assert _hide(client, session.invite_id, headers) == 404
    assert _hide(client, "unknown", PAT) == 404
    assert _hide(client, session.invite_id, PAT) == 204
    assert _list(client, PAT) == []


# --- deletion --------------------------------------------------------------------------------


async def test_ac24_an_admin_host_deletes_it_a_participant_cannot(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await _join(conn, session, "pat")
    assert _delete(client, session.invite_id, PAT) == 403
    assert _delete(client, session.invite_id, SAM) == 404
    assert _invites(client, PAT) == [session.invite_id]
    assert _delete(client, session.invite_id, ADA) == 204
    assert _list(client, PAT) == []
    assert _list(client, ADA) == []
    assert _delete(client, session.invite_id, ADA) == 410


async def test_nothing_refers_to_an_account_so_deleting_one_leaves_no_dangling_reference(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    """Accounts live in Keycloak and the app deletes none: sessions and events hold the name
    they show, and only the sub that no longer signs in."""
    referenced = await conn.fetch(
        """select distinct confrelid::regclass::text as name from pg_constraint
           where contype = 'f' and conrelid::regclass::text like 'playground_%'"""
    )
    assert {r["name"] for r in referenced} == {"playground_session", "playground_participant"}
    await repo.add_event(conn, session.id, "reset", "Ada", actor_account_id="gone-sub")
    assert [(e.kind, e.actor_name) for e in await repo.list_events(conn)] == [("reset", "Ada")]
    assert [s.host_name for s in await repo.list_sessions(conn)] == ["Ada"]
