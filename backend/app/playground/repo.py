"""Playground repository (spec 023 plan.md "Data model"): sessions, their invites, participants,
chat and the event record. FR-1, FR-4, FR-21, FR-24.

Rejoin tokens are hashed here and never stored. An event's `detail` holds only the keys its
kind allows, and only names, numbers and reason codes: never typed text or terminal output.
"""

import hashlib
import json
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from app import clock
from app.chat.repo import ChatMessage
from app.gifs.models import GifRef


@dataclass(frozen=True)
class PlaygroundSession:
    id: uuid.UUID
    title: str
    host_account_id: str
    host_name: str
    created_at: datetime
    last_active_at: datetime
    stale_at: datetime | None
    invite_id: str  # the current (unretired) one


@dataclass(frozen=True)
class InviteLookup:
    session: PlaygroundSession
    retired: bool


@dataclass(frozen=True)
class Participant:
    id: uuid.UUID
    session_id: uuid.UUID
    name: str
    account_id: str | None
    color: int
    joined_at: datetime
    removed_at: datetime | None

    @property
    def signed_in(self) -> bool:
        return self.account_id is not None


@dataclass(frozen=True)
class Event:
    id: int
    session_id: uuid.UUID
    at: datetime
    actor_name: str
    actor_account_id: str | None
    kind: str
    detail: dict[str, str | int]


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 30


def _is_terminal_number(value: Any) -> bool:
    return type(value) is int and 1 <= value <= 4


def _is_reason(value: Any) -> bool:
    """A code chosen by the app, so free text cannot pass as a reason."""
    return isinstance(value, str) and re.fullmatch(r"[a-z_]{1,30}", value) is not None


_DETAIL_VALUE: dict[str, Callable[[Any], bool]] = {
    "participant": _is_name,
    "terminal": _is_terminal_number,
    "reason": _is_reason,
}

# FR-21: every event kind and the `detail` keys it may carry.
EVENT_DETAIL: dict[str, frozenset[str]] = {
    "session_created": frozenset(),
    "session_deleted": frozenset(),
    "connected": frozenset(),
    "disconnected": frozenset({"reason"}),
    "typing_allowed": frozenset({"participant"}),
    "typing_withdrawn": frozenset({"participant"}),
    "typing_lapsed": frozenset({"participant"}),
    "participant_removed": frozenset({"participant"}),
    "invite_replaced": frozenset(),
    "terminal_opened": frozenset({"terminal"}),
    "terminal_closed": frozenset({"terminal", "reason"}),
    "reset": frozenset(),
}

_SESSION_SELECT = """select s.id, s.title, s.host_account_id, s.host_name, s.created_at,
                            s.last_active_at, s.stale_at, cur.invite_id
                     from playground_session s
                     join playground_invite cur on cur.session_id = s.id
                                               and cur.retired_at is null"""

_PARTICIPANT = "id, session_id, name, account_id, color, joined_at, removed_at"

_CHAT_COLUMNS = """m.id, m.sender_name, m.body, m.sent_at, m.participant_id, m.kind, m.gif_id,
                   m.gif_title, m.gif_url, m.gif_still_url, m.gif_width, m.gif_height,
                   p.account_id is not null as signed_in"""

_CHAT_INSERTED = f"""select {_CHAT_COLUMNS}
                     from inserted m join playground_participant p on p.id = m.participant_id"""  # noqa: S608


def _session(row: asyncpg.Record) -> PlaygroundSession:
    return PlaygroundSession(**dict(row))


def _participant(row: asyncpg.Record) -> Participant:
    return Participant(**dict(row))


def _event(row: asyncpg.Record) -> Event:
    values = dict(row)
    values["detail"] = json.loads(values["detail"])
    return Event(**values)


def _message(row: asyncpg.Record) -> ChatMessage:
    gif = None
    if row["kind"] == "gif":
        gif = GifRef(
            id=row["gif_id"],
            title=row["gif_title"],
            url=row["gif_url"],
            still_url=row["gif_still_url"],
            width=row["gif_width"],
            height=row["gif_height"],
        )
    return ChatMessage(
        id=row["id"],
        sender_name=row["sender_name"],
        text=row["body"],
        sent_at=row["sent_at"],
        participant_id=row["participant_id"],
        signed_in=row["signed_in"],
        kind=row["kind"],
        gif=gif,
    )


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- sessions and invites --------------------------------------------------------------------


async def _insert_invite(conn: asyncpg.Connection, session_id: uuid.UUID) -> str:
    """A 128-bit invite id, as every session kind's."""
    return await conn.fetchval(
        """insert into playground_invite (invite_id, session_id, created_at)
           values ($1, $2, $3) returning invite_id""",
        secrets.token_urlsafe(16),
        session_id,
        clock.now(),
    )


async def create_session(
    conn: asyncpg.Connection, host_account_id: str, host_name: str
) -> PlaygroundSession:
    """FR-1: the session and its one invite."""
    async with conn.transaction():
        row = await conn.fetchrow(
            """insert into playground_session
                    (host_account_id, host_name, created_at, last_active_at)
               values ($1, $2, $3, $3)
               returning id, title, host_account_id, host_name, created_at, last_active_at,
                         stale_at""",
            host_account_id,
            host_name,
            clock.now(),
        )
        invite_id = await _insert_invite(conn, row["id"])
    return PlaygroundSession(**dict(row), invite_id=invite_id)


async def get_session(conn: asyncpg.Connection, session_id: uuid.UUID) -> PlaygroundSession | None:
    row = await conn.fetchrow(_SESSION_SELECT + " where s.id = $1", session_id)
    return _session(row) if row else None


async def get_session_by_invite(conn: asyncpg.Connection, invite_id: str) -> InviteLookup | None:
    """FR-4: a retired invite still finds its session; the caller decides who may use it."""
    invite = await conn.fetchrow(
        "select session_id, retired_at from playground_invite where invite_id = $1", invite_id
    )
    if invite is None:
        return None
    session = await get_session(conn, invite["session_id"])
    if session is None:  # deleted in between
        return None
    # Compared with the current invite, so a replacement in between cannot give a mixed answer.
    return InviteLookup(session, retired=session.invite_id != invite_id)


async def list_sessions(conn: asyncpg.Connection) -> list[PlaygroundSession]:
    rows = await conn.fetch(_SESSION_SELECT + " order by s.last_active_at desc, s.id")
    return [_session(r) for r in rows]


async def list_invites(conn: asyncpg.Connection, session_id: uuid.UUID) -> list[str]:
    """Every invite the session ever had, retired ones first (a deletion tombstones them all)."""
    rows = await conn.fetch(
        """select invite_id from playground_invite where session_id = $1
           order by retired_at nulls last, invite_id""",
        session_id,
    )
    return [r["invite_id"] for r in rows]


async def replace_invite(conn: asyncpg.Connection, session_id: uuid.UUID) -> str:
    """FR-4: retires the current invite and returns the new one. LookupError for an unknown
    session. The session row's lock serialises two replacements."""
    async with conn.transaction():
        if not await conn.fetchval(
            "select true from playground_session where id = $1 for update", session_id
        ):
            raise LookupError(session_id)
        await conn.execute(
            """update playground_invite set retired_at = $2
               where session_id = $1 and retired_at is null""",
            session_id,
            clock.now(),
        )
        return await _insert_invite(conn, session_id)


async def touch_activity(conn: asyncpg.Connection, session_id: uuid.UUID) -> None:
    await conn.execute(
        "update playground_session set last_active_at = $2 where id = $1",
        session_id,
        clock.now(),
    )


# --- participants ----------------------------------------------------------------------------


async def add_participant(
    conn: asyncpg.Connection, session_id: uuid.UUID, name: str, rejoin_token: str, *, color: int
) -> Participant:
    """A guest. Only the token's SHA-256 is stored."""
    row = await conn.fetchrow(
        f"""insert into playground_participant
                (session_id, name, rejoin_token_hash, color, joined_at)
            values ($1, $2, $3, $4, $5)
            returning {_PARTICIPANT}""",  # noqa: S608  (constant column list)
        session_id,
        name,
        hash_token(rejoin_token),
        color,
        clock.now(),
    )
    return _participant(row)


async def join_as_account(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    account_id: str,
    name: str,
    rejoin_token: str,
    *,
    color: int,
) -> tuple[Participant, bool]:
    """The account's one participant in the session, and whether it already existed. Reuse
    keeps the name, takes the new colour, clears `removed_at` and `hidden_at` and rotates the
    rejoin token. Whether a removed account may come in is the caller's decision (FR-4)."""
    row = await conn.fetchrow(
        f"""insert into playground_participant as p
                (session_id, name, rejoin_token_hash, color, joined_at, account_id)
            values ($1, $2, $3, $4, $5, $6)
            on conflict (account_id, session_id) where account_id is not null
            do update set removed_at = null, hidden_at = null, color = excluded.color,
                          rejoin_token_hash = excluded.rejoin_token_hash
            returning {_PARTICIPANT}, p.xmax <> 0 as reused""",  # noqa: S608  (constant column list)
        session_id,
        name,
        hash_token(rejoin_token),
        color,
        clock.now(),
        account_id,
    )
    values = dict(row)
    reused = values.pop("reused")
    return Participant(**values), reused


async def get_participant_by_token(
    conn: asyncpg.Connection, session_id: uuid.UUID, rejoin_token: str
) -> Participant | None:
    """Only within `session_id`, and not once removed (FR-4)."""
    row = await conn.fetchrow(
        f"""select {_PARTICIPANT} from playground_participant
            where session_id = $1 and rejoin_token_hash = $2 and removed_at is null""",  # noqa: S608
        session_id,
        hash_token(rejoin_token),
    )
    return _participant(row) if row else None


async def get_participant_by_account(
    conn: asyncpg.Connection, session_id: uuid.UUID, account_id: str
) -> Participant | None:
    """None once removed: a retired invite then no longer lets the account in (FR-4)."""
    row = await conn.fetchrow(
        f"""select {_PARTICIPANT} from playground_participant
            where session_id = $1 and account_id = $2 and removed_at is null""",  # noqa: S608
        session_id,
        account_id,
    )
    return _participant(row) if row else None


async def list_participants(conn: asyncpg.Connection, session_id: uuid.UUID) -> list[Participant]:
    """Everyone who joined and has not been removed, in joining order."""
    rows = await conn.fetch(
        f"""select {_PARTICIPANT} from playground_participant
            where session_id = $1 and removed_at is null
            order by joined_at, id""",  # noqa: S608
        session_id,
    )
    return [_participant(r) for r in rows]


async def set_color(conn: asyncpg.Connection, participant_id: uuid.UUID, color: int) -> None:
    """A returning participant's colour may be taken by someone connected meanwhile."""
    await conn.execute(
        "update playground_participant set color = $2 where id = $1", participant_id, color
    )


async def remove_participant(
    conn: asyncpg.Connection, session_id: uuid.UUID, participant_id: uuid.UUID
) -> bool:
    """FR-4: their rejoin token stops working. False when not in this session or already out."""
    status = await conn.execute(
        """update playground_participant set removed_at = $3
           where session_id = $1 and id = $2 and removed_at is null""",
        session_id,
        participant_id,
        clock.now(),
    )
    return status == "UPDATE 1"


# --- chat ------------------------------------------------------------------------------------


async def insert_chat(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    participant_id: uuid.UUID,
    sender_name: str,
    body: str,
    sent_at: datetime,
) -> ChatMessage:
    row = await conn.fetchrow(
        f"""with inserted as (
                insert into playground_chat_message
                    (session_id, participant_id, sender_name, body, sent_at)
                values ($1, $2, $3, $4, $5)
                returning *)
            {_CHAT_INSERTED}""",  # noqa: S608  (constant column list)
        session_id,
        participant_id,
        sender_name,
        body,
        sent_at,
    )
    return _message(row)


async def insert_chat_gif(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    participant_id: uuid.UUID,
    sender_name: str,
    gif: GifRef,
) -> ChatMessage:
    """A reference to the GIF, never its bytes (spec 007 FR-12); sent now by `clock`."""
    row = await conn.fetchrow(
        f"""with inserted as (
                insert into playground_chat_message
                    (session_id, participant_id, sender_name, sent_at, kind, gif_id, gif_title,
                     gif_url, gif_still_url, gif_width, gif_height)
                values ($1, $2, $3, $4, 'gif', $5, $6, $7, $8, $9, $10)
                returning *)
            {_CHAT_INSERTED}""",  # noqa: S608  (constant column list)
        session_id,
        participant_id,
        sender_name,
        clock.now(),
        gif.id,
        gif.title,
        gif.url,
        gif.still_url,
        gif.width,
        gif.height,
    )
    return _message(row)


async def chat_history(conn: asyncpg.Connection, session_id: uuid.UUID) -> list[ChatMessage]:
    """The session's messages that haven't been removed, in id order."""
    rows = await conn.fetch(
        f"""select {_CHAT_COLUMNS}
            from playground_chat_message m
                join playground_participant p on p.id = m.participant_id
            where m.session_id = $1 and m.removed_at is null
            order by m.id""",  # noqa: S608  (constant column list)
        session_id,
    )
    return [_message(r) for r in rows]


async def mark_chat_removed(
    conn: asyncpg.Connection, session_id: uuid.UUID, message_id: int, admin_sub: str
) -> bool:
    """False when the message isn't in this session or is already removed."""
    status = await conn.execute(
        """update playground_chat_message set removed_at = $3, removed_by_sub = $4
           where id = $2 and session_id = $1 and removed_at is null""",
        session_id,
        message_id,
        clock.now(),
        admin_sub,
    )
    return status == "UPDATE 1"


# --- events ----------------------------------------------------------------------------------


def _check_detail(kind: str, detail: dict[str, Any]) -> None:
    allowed = EVENT_DETAIL.get(kind)
    if allowed is None:
        raise ValueError(f"unknown event kind: {kind!r}")
    for key, value in detail.items():
        # The value is left out of the message: it may be the text that must not be recorded.
        if key not in allowed or not _DETAIL_VALUE[key](value):
            raise ValueError(f"event {kind!r} does not take this {key!r}")


async def add_event(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    kind: str,
    actor_name: str,
    *,
    actor_account_id: str | None = None,
    **detail: str | int,
) -> Event:
    """FR-21. ValueError for an unknown kind or a `detail` its kind does not allow."""
    _check_detail(kind, detail)
    row = await conn.fetchrow(
        """insert into playground_event
                (session_id, at, actor_name, actor_account_id, kind, detail)
           values ($1, $2, $3, $4, $5, $6::jsonb)
           returning id, session_id, at, actor_name, actor_account_id, kind, detail""",
        session_id,
        clock.now(),
        actor_name,
        actor_account_id,
        kind,
        json.dumps(detail),
    )
    return _event(row)


async def list_events(
    conn: asyncpg.Connection, *, before: int | None = None, limit: int = 50
) -> list[Event]:
    """Newest first; `before` is the id of the last event of the previous page."""
    rows = await conn.fetch(
        """select id, session_id, at, actor_name, actor_account_id, kind, detail
           from playground_event where ($1::bigint is null or id < $1)
           order by id desc limit $2""",
        before,
        limit,
    )
    return [_event(r) for r in rows]


async def session_starts(
    conn: asyncpg.Connection, session_ids: set[uuid.UUID]
) -> dict[uuid.UUID, Event]:
    """The `session_created` event of each session that has one; it outlives the session."""
    rows = await conn.fetch(
        """select id, session_id, at, actor_name, actor_account_id, kind, detail
           from playground_event where kind = 'session_created' and session_id = any($1)""",
        list(session_ids),
    )
    return {r["session_id"]: _event(r) for r in rows}
