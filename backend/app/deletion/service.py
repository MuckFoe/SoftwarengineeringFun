"""Spec 019: deleting a session for everyone from the profile (FR-2, FR-6, FR-7, FR-9, FR-11,
FR-12, FR-14; plan.md "Architecture", "Contracts").

`delete_session` locks the session row, authorises the caller (its host, or an admin), purges
the session and writes its tombstone in one transaction, and only after the commit closes
the session's live hub, so nobody is told "deleted" for a deletion that rolled back.

A playground session (spec 023) has several invites, is only an admin's to delete, and keeps its
event record, which says who deleted it.
"""

import asyncio
import contextlib
import uuid
from typing import Literal

import asyncpg
from fastapi import FastAPI

from app.auth.deps import User
from app.deletion import repo
from app.games.chess import service as chess_service
from app.games.chess import ws as chess_ws
from app.games.rps import service as rps_service
from app.games.rps import ws as rps_ws
from app.learn import ws as learn_ws
from app.playground import repo as playground_repo
from app.playground.service import Account as PlaygroundAccount
from app.present import ws as present_ws
from app.sessions import ws as sessions_ws

# Each kind's (session table, participant table). Fixed names, never caller input.
_TABLES: dict[str, tuple[str, str]] = {
    "coding": ("session", "participant"),
    "learning": ("learning_session", "learning_participant"),
    "presentation": ("presentation_session", "presentation_participant"),
    "chess": ("chess_session", "chess_participant"),
    "rps": ("rps_session", "rps_participant"),
    "playground": ("playground_session", "playground_participant"),
}
# Kinds with chess's lifecycle: an in-process lock, a soft delete, `session_closed` on close.
_GAMES = frozenset({"chess", "rps"})


class Refused(Exception):
    """Why a deletion was refused: `not_found`, `session_deleted` or `not_host`."""

    def __init__(self, code: Literal["not_found", "session_deleted", "not_host"]) -> None:
        super().__init__(code)
        self.code = code


def _session_lock(
    app: FastAPI, kind: str, session_id: uuid.UUID
) -> contextlib.AbstractAsyncContextManager:
    """Chess, rps and playground serialise their writes on an in-process lock as well as the
    row lock; take it too, so a move, a join or a game's own deletion in flight finishes before
    the purge."""
    if kind == "chess":
        return chess_service.lock(session_id)
    if kind == "rps":
        return rps_service.lock(session_id)
    if kind == "playground":
        lock: asyncio.Lock = app.state.playground.live(session_id).lock
        return lock
    return contextlib.nullcontext()


async def delete_session(
    conn: asyncpg.Connection, app: FastAPI, user: User, kind: str, invite_id: str
) -> None:
    """Locks the session row (for update), authorises (host_sub == user.sub or admin), purges
    it and writes the tombstone in one transaction; after commit closes its live hub.

    Refused `not_found` for an unknown kind or invite, or (for a non-admin) a session not in
    the caller's list; `session_deleted` once it is tombstoned (or, for chess and rps,
    soft-deleted); `not_host` for a listed session the caller neither hosts nor may delete
    as an admin (a playground session: unless the caller is an admin)."""
    if kind not in _TABLES:
        raise Refused("not_found")
    table, participants = _TABLES[kind]
    if kind == "playground":
        sql = "select session_id from playground_invite where invite_id = $1"
    else:
        sql = f"select id from {table} where invite_id = $1"  # noqa: S608
    session_id = await conn.fetchval(sql, invite_id)
    if session_id is None:
        raise await _gone(conn, kind, invite_id)
    async with _session_lock(app, kind, session_id):
        by = await _purge_locked(conn, user, kind, invite_id, session_id, participants)
    await _close_live(app, user, kind, session_id, by)


async def _gone(conn: asyncpg.Connection, kind: str, invite_id: str) -> Refused:
    return Refused(
        "session_deleted" if await repo.is_tombstoned(conn, kind, invite_id) else "not_found"
    )


async def _purge_locked(
    conn: asyncpg.Connection,
    user: User,
    kind: str,
    invite_id: str,
    session_id: uuid.UUID,
    participants: str,
) -> Literal["host", "admin"]:
    table = _TABLES[kind][0]
    soft_deleted = ", deleted_at is not null" if kind in _GAMES else ", false"
    account = "account_id" if kind == "playground" else "account_sub"
    async with conn.transaction():
        row = await conn.fetchrow(
            f"select id{soft_deleted} as deleted from {table} where id = $1 for update",  # noqa: S608
            session_id,
        )
        if row is None:  # deleted by a concurrent request while we waited for the lock
            raise await _gone(conn, kind, invite_id)
        if row["deleted"]:  # the game's own (soft) deletion: the invite already says "deleted"
            raise Refused("session_deleted")
        is_admin = "admin" in user.roles
        if not is_admin and not await conn.fetchval(
            f"""select exists (select 1 from {participants}
                 where session_id = $1 and {account} = $2 and hidden_at is null)""",  # noqa: S608
            session_id,
            user.sub,
        ):
            raise Refused("not_found")
        if kind == "playground" and not is_admin:
            raise Refused("not_host")
        if await repo.host_sub(conn, kind, session_id) == user.sub:
            by: Literal["host", "admin"] = "host"
        elif is_admin:
            by = "admin"
        else:
            raise Refused("not_host")
        invites = [invite_id]
        if kind == "playground":
            invites = await playground_repo.list_invites(conn, session_id)
            await playground_repo.add_event(
                conn, session_id, "session_deleted", user.name, actor_account_id=user.sub
            )
        await repo.purge(conn, kind, session_id)
        for invite in invites:
            if not await repo.is_tombstoned(conn, kind, invite):
                await repo.tombstone(conn, kind, invite, by)
    return by


async def _close_live(
    app: FastAPI, user: User, kind: str, session_id: uuid.UUID, by: Literal["host", "admin"]
) -> None:
    """FR-7, FR-14: after the commit, tell everyone connected and close their sockets."""
    reason = "starter" if by == "host" else "admin"
    if kind == "chess":
        await chess_ws.close_session(app, session_id, chess_service.Closed(None, reason))
    elif kind == "rps":
        await rps_ws.close_session(app, session_id, rps_service.Closed(None, reason))
    elif kind == "coding":
        await sessions_ws.cancel_runs(app, session_id)  # first: a run's broadcast makes a hub
        await sessions_ws.close_deleted(session_id, by)
    elif kind == "learning":
        await learn_ws.close_deleted(session_id, by)
    elif kind == "playground":
        actor = PlaygroundAccount(user.sub, user.name, None)
        app.state.playground.end_deleted(app.state.pool, session_id, by, actor)
    else:
        await present_ws.close_deleted(session_id, by)
