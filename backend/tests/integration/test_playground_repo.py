"""Spec 023 task 3: migration 0018 and `playground.repo`.

FR-1, FR-4, FR-21, FR-24; AC-1, AC-4, AC-21.
"""

import asyncio
import hashlib
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest

from app import db as app_db
from app.gifs.models import GifRef
from app.playground import repo
from tests.conftest import FrozenClock

TABLES = {
    "playground_session",
    "playground_invite",
    "playground_participant",
    "playground_chat_message",
    "playground_event",
}
KINDS = {
    "session_created": {},
    "session_deleted": {},
    "connected": {},
    "disconnected": {"reason": "taken_over"},
    "typing_allowed": {"participant": "Ben"},
    "typing_withdrawn": {"participant": "Ben"},
    "typing_lapsed": {"participant": "Ben"},
    "participant_removed": {"participant": "Ben"},
    "invite_replaced": {},
    "terminal_opened": {"terminal": 1},
    "terminal_closed": {"terminal": 4, "reason": "idle"},
    "reset": {},
}
GIF = GifRef(
    id="g1",
    title="",
    url="https://media.example/g1.gif",
    still_url="https://media.example/g1-still.gif",
    width=10,
    height=20,
)


@pytest.fixture
async def migrated(db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    return db


async def _session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "admin-sub", "Ada")


def _token() -> str:
    return uuid.uuid4().hex


# --- migration -------------------------------------------------------------------------------


async def test_fr24_migration_applies_on_a_populated_database(
    db: asyncpg.Connection, tmp_path: Path
) -> None:
    before = tmp_path / "migrations"
    before.mkdir()
    for path in app_db.MIGRATIONS_DIR.glob("[0-9]*.sql"):
        if path.name < "0018":
            shutil.copy(path, before)
    await db.execute("drop schema public cascade; create schema public")
    await app_db.migrate(db, before)
    chess = await db.fetchval("insert into chess_session (invite_id) values ('kept') returning id")
    await db.execute(
        "insert into deleted_session (kind, invite_id, deleted_by) values ('rps', 'x', 'host')"
    )

    applied = await app_db.migrate(db)

    assert applied[0] == "0018_playground.sql"
    rows = await db.fetch(
        "select table_name from information_schema.tables where table_schema = 'public'"
    )
    assert {r["table_name"] for r in rows} >= TABLES
    assert await db.fetchval("select id from chess_session where invite_id = 'kept'") == chess
    assert await db.fetchval("select kind from deleted_session") == "rps"


async def test_fr24_a_deleted_playground_invite_can_be_tombstoned(
    migrated: asyncpg.Connection,
) -> None:
    await migrated.execute(
        """insert into deleted_session (kind, invite_id, deleted_by)
           values ('playground', $1, 'admin')""",
        _token(),
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await migrated.execute(
            "insert into deleted_session (kind, invite_id, deleted_by) values ('no', 'y', 'admin')"
        )


# --- sessions and invites --------------------------------------------------------------------


async def test_ac1_a_created_session_has_exactly_one_unretired_invite(
    migrated: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FrozenClock(monkeypatch, repo.clock.now())
    session = await _session(migrated)

    assert session.title == "Docker playground"
    assert (session.host_account_id, session.host_name) == ("admin-sub", "Ada")
    assert session.created_at == session.last_active_at
    assert session.stale_at is None
    rows = await migrated.fetch(
        "select invite_id, retired_at from playground_invite where session_id = $1", session.id
    )
    assert [(r["invite_id"], r["retired_at"]) for r in rows] == [(session.invite_id, None)]
    assert len(session.invite_id) >= 22  # 128 bits

    clock.advance(timedelta(minutes=5))
    await repo.touch_activity(migrated, session.id)
    found = await repo.get_session(migrated, session.id)
    assert found is not None
    assert found.last_active_at - session.last_active_at == timedelta(minutes=5)


async def test_ac1_the_database_refuses_a_second_unretired_invite(
    migrated: asyncpg.Connection,
) -> None:
    session = await _session(migrated)
    with pytest.raises(asyncpg.UniqueViolationError):
        await migrated.execute(
            "insert into playground_invite (invite_id, session_id) values ($1, $2)",
            _token(),
            session.id,
        )


async def test_ac4_replacing_retires_the_old_invite_and_both_find_the_session(
    migrated: asyncpg.Connection,
) -> None:
    session = await _session(migrated)
    first = await repo.get_session_by_invite(migrated, session.invite_id)
    assert first == repo.InviteLookup(session, retired=False)

    new = await repo.replace_invite(migrated, session.id)

    assert new != session.invite_id
    old_lookup = await repo.get_session_by_invite(migrated, session.invite_id)
    new_lookup = await repo.get_session_by_invite(migrated, new)
    assert old_lookup is not None and new_lookup is not None
    assert (old_lookup.retired, new_lookup.retired) == (True, False)
    assert old_lookup.session == new_lookup.session
    assert new_lookup.session.id == session.id
    assert new_lookup.session.invite_id == new  # always the current one
    assert await repo.list_invites(migrated, session.id) == [session.invite_id, new]


async def test_ac4_two_replacements_at_once_leave_one_unretired_invite(
    migrated: asyncpg.Connection, database_url: str
) -> None:
    session = await _session(migrated)
    other = await asyncpg.connect(database_url)
    try:
        ids = await asyncio.gather(
            repo.replace_invite(migrated, session.id), repo.replace_invite(other, session.id)
        )
    finally:
        await other.close()
    found = [await repo.get_session_by_invite(migrated, i) for i in ids]
    assert sorted(f.retired for f in found if f) == [False, True]


async def test_an_unknown_invite_or_session_is_not_found(migrated: asyncpg.Connection) -> None:
    assert await repo.get_session_by_invite(migrated, "nope") is None
    assert await repo.get_session(migrated, uuid.uuid4()) is None
    with pytest.raises(LookupError):
        await repo.replace_invite(migrated, uuid.uuid4())


async def test_list_sessions_gives_each_once_newest_activity_first(
    migrated: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FrozenClock(monkeypatch, repo.clock.now() + timedelta(hours=1))
    older = await _session(migrated)
    await repo.replace_invite(migrated, older.id)
    clock.advance(timedelta(minutes=1))
    newer = await _session(migrated)

    listed = await repo.list_sessions(migrated)

    ids = [s.id for s in listed]
    assert ids[:2] == [newer.id, older.id]
    assert len(ids) == len(set(ids))


# --- participants ----------------------------------------------------------------------------


async def test_fr24_rejoin_tokens_are_stored_hashed(migrated: asyncpg.Connection) -> None:
    session = await _session(migrated)
    token = _token()
    joined = await repo.add_participant(migrated, session.id, "Ben", token, color=2)

    assert (joined.name, joined.color, joined.account_id, joined.signed_in) == (
        "Ben",
        2,
        None,
        False,
    )
    row = await migrated.fetchrow("select * from playground_participant where id = $1", joined.id)
    assert row["rejoin_token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(dict(row))
    assert await repo.get_participant_by_token(migrated, session.id, token) == joined
    # A token works in its own session only, and the stored hash is no token.
    other = await _session(migrated)
    assert await repo.get_participant_by_token(migrated, other.id, token) is None
    hashed = row["rejoin_token_hash"]
    assert await repo.get_participant_by_token(migrated, session.id, hashed) is None


async def test_fr24_the_database_refuses_an_unhashed_token(migrated: asyncpg.Connection) -> None:
    session = await _session(migrated)
    with pytest.raises(asyncpg.CheckViolationError):
        await migrated.execute(
            """insert into playground_participant (session_id, name, rejoin_token_hash, color)
               values ($1, 'Ben', 'plain-token', 0)""",
            session.id,
        )


async def test_fr24_an_account_has_one_participant_per_session_and_its_token_rotates(
    migrated: asyncpg.Connection,
) -> None:
    session = await _session(migrated)
    first_token, second_token = _token(), _token()
    first, reused = await repo.join_as_account(
        migrated, session.id, "sub-1", "Cleo", first_token, color=1
    )
    assert (reused, first.signed_in, first.account_id) == (False, True, "sub-1")

    again, reused = await repo.join_as_account(
        migrated, session.id, "sub-1", "Other", second_token, color=3
    )

    assert reused
    assert (again.id, again.name, again.color) == (first.id, "Cleo", 3)
    assert await repo.get_participant_by_token(migrated, session.id, first_token) is None
    assert await repo.get_participant_by_token(migrated, session.id, second_token) == again
    assert await repo.get_participant_by_account(migrated, session.id, "sub-1") == again
    assert await repo.get_participant_by_account(migrated, session.id, "sub-2") is None
    await repo.set_color(migrated, again.id, 4)
    recoloured = await repo.get_participant_by_account(migrated, session.id, "sub-1")
    assert recoloured is not None and recoloured.color == 4
    other, reused = await repo.join_as_account(
        migrated, (await _session(migrated)).id, "sub-1", "Cleo", _token(), color=0
    )
    assert not reused and other.id != first.id


async def test_fr4_removing_ends_the_token_and_an_account_may_join_again(
    migrated: asyncpg.Connection,
) -> None:
    session = await _session(migrated)
    guest_token, token = _token(), _token()
    guest = await repo.add_participant(migrated, session.id, "Ben", guest_token, color=0)
    account, _ = await repo.join_as_account(migrated, session.id, "s", "Cleo", token, color=1)
    assert await repo.list_participants(migrated, session.id) == [guest, account]

    assert await repo.remove_participant(migrated, session.id, guest.id)
    assert await repo.remove_participant(migrated, session.id, account.id)

    assert not await repo.remove_participant(migrated, session.id, guest.id)
    assert await repo.get_participant_by_token(migrated, session.id, guest_token) is None
    assert await repo.get_participant_by_token(migrated, session.id, token) is None
    assert await repo.get_participant_by_account(migrated, session.id, "s") is None
    assert await repo.list_participants(migrated, session.id) == []

    back, reused = await repo.join_as_account(migrated, session.id, "s", "Cleo", _token(), color=1)
    assert reused and back.id == account.id
    assert await repo.list_participants(migrated, session.id) == [back]


async def test_fr4_removing_is_limited_to_the_session(migrated: asyncpg.Connection) -> None:
    one, two = await _session(migrated), await _session(migrated)
    guest = await repo.add_participant(migrated, one.id, "Ben", _token(), color=0)
    assert not await repo.remove_participant(migrated, two.id, guest.id)
    assert await repo.list_participants(migrated, one.id) == [guest]


@pytest.mark.parametrize("name", ["", "x" * 31])
async def test_fr24_a_name_has_1_to_30_characters(migrated: asyncpg.Connection, name: str) -> None:
    session = await _session(migrated)
    with pytest.raises(asyncpg.CheckViolationError):
        await repo.add_participant(migrated, session.id, name, _token(), color=0)


# --- chat ------------------------------------------------------------------------------------


async def test_fr24_chat_is_stored_listed_in_order_and_removal_hides(
    migrated: asyncpg.Connection,
) -> None:
    session, other = await _session(migrated), await _session(migrated)
    guest = await repo.add_participant(migrated, session.id, "Ben", _token(), color=0)
    account, _ = await repo.join_as_account(migrated, session.id, "s", "Cleo", _token(), color=1)

    text = await repo.insert_chat(migrated, session.id, guest.id, "Ben", "hello", repo.clock.now())
    gif = await repo.insert_chat_gif(migrated, session.id, account.id, "Cleo", GIF)

    assert (text.text, text.signed_in, text.participant_id) == ("hello", False, guest.id)
    assert (gif.kind, gif.gif, gif.text, gif.signed_in) == ("gif", GIF, None, True)
    assert await repo.chat_history(migrated, session.id) == [text, gif]
    assert await repo.chat_history(migrated, other.id) == []

    assert not await repo.mark_chat_removed(migrated, other.id, text.id, "admin-sub")
    assert await repo.mark_chat_removed(migrated, session.id, text.id, "admin-sub")
    assert not await repo.mark_chat_removed(migrated, session.id, text.id, "admin-sub")
    assert await repo.chat_history(migrated, session.id) == [gif]


# --- events ----------------------------------------------------------------------------------


def test_ac21_the_kinds_are_those_of_the_plan() -> None:
    assert set(repo.EVENT_DETAIL) == set(KINDS)


@pytest.mark.parametrize("kind", KINDS)
async def test_ac21_every_kind_round_trips_with_actor_and_time(
    migrated: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    at = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    FrozenClock(monkeypatch, at)
    session_id = uuid.uuid4()
    added = await repo.add_event(
        migrated, session_id, kind, "Ada", actor_account_id="admin-sub", **KINDS[kind]
    )

    newest = (await repo.list_events(migrated, limit=1))[0]
    assert newest == added
    assert (newest.kind, newest.session_id, newest.detail) == (kind, session_id, KINDS[kind])
    assert (newest.actor_name, newest.actor_account_id) == ("Ada", "admin-sub")
    assert newest.at == at


async def test_ac21_events_page_backwards(migrated: asyncpg.Connection) -> None:
    session_id = uuid.uuid4()
    added = [await repo.add_event(migrated, session_id, "reset", "system") for _ in range(3)]
    assert added[0].actor_account_id is None
    page = await repo.list_events(migrated, limit=2)
    assert page == [added[2], added[1]]
    assert (await repo.list_events(migrated, before=page[-1].id, limit=1)) == [added[0]]


async def test_ac21_an_event_outlives_its_deleted_session(migrated: asyncpg.Connection) -> None:
    session = await _session(migrated)
    event = await repo.add_event(migrated, session.id, "session_created", "Ada")
    await migrated.execute("delete from playground_invite where session_id = $1", session.id)
    await migrated.execute("delete from playground_session where id = $1", session.id)
    assert await repo.get_session(migrated, session.id) is None
    assert (await repo.list_events(migrated, limit=1)) == [event]


@pytest.mark.parametrize(
    ("kind", "detail"),
    [
        ("typed", {}),
        ("reset", {"text": "rm -rf"}),
        ("typing_allowed", {"participant": "Ben", "text": "ls"}),
        ("terminal_opened", {"reason": "idle"}),
        ("terminal_opened", {"terminal": "ls -la"}),
        ("terminal_opened", {"terminal": True}),
        ("typing_allowed", {"participant": "x" * 31}),
        ("typing_allowed", {"participant": {"name": "Ben"}}),
        ("terminal_closed", {"terminal": 1, "reason": "typed text, not a code"}),
    ],
)
async def test_ac21_an_unknown_kind_or_unlisted_detail_is_refused(
    migrated: asyncpg.Connection, kind: str, detail: dict
) -> None:
    count = await migrated.fetchval("select count(*) from playground_event")
    with pytest.raises(ValueError):
        await repo.add_event(migrated, uuid.uuid4(), kind, "Ada", **detail)
    assert await migrated.fetchval("select count(*) from playground_event") == count


async def test_ac21_the_database_refuses_an_unknown_kind(migrated: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await migrated.execute(
            """insert into playground_event (session_id, actor_name, kind)
               values (gen_random_uuid(), 'Ada', 'typed')"""
        )
