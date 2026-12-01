"""Stale playground sessions (spec 023 plan.md "Terminals", "Contracts — HTTP"). FR-12, FR-24.

Mirrors `present.stale` on `playground_session`: 30 days without activity marks a session
`stale_at`, checked hourly, and here also ends it for whoever is in it and gives up the machine.
Nothing is ever deleted. An admin reactivates it.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

import asyncpg

from app import clock
from app.playground import repo
from app.playground.service import Playground, SessionNotFound, SessionNotStale

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(days=30)
CHECK_INTERVAL_S = 3600


async def mark_stale(conn: asyncpg.Connection, now: datetime) -> list[uuid.UUID]:
    """Marks playground sessions inactive for more than 30 days stale (FR-24)."""
    rows = await conn.fetch(
        """update playground_session set stale_at = $1
           where stale_at is null and last_active_at < $2
           returning id""",
        now,
        now - STALE_AFTER,
    )
    return [r["id"] for r in rows]


async def check(pool: asyncpg.Pool, playground: Playground) -> list[uuid.UUID]:
    """`mark_stale`, and at once what that ends (FR-12)."""
    async with pool.acquire() as conn:
        marked = await mark_stale(conn, clock.now())
    await playground.end_stale(pool, marked)
    return marked


async def run_periodically(pool: asyncpg.Pool, playground: Playground) -> None:
    """Runs `check` on a timer (every `CHECK_INTERVAL_S`) until cancelled."""
    while True:
        await asyncio.sleep(CHECK_INTERVAL_S)
        try:
            await check(pool, playground)
        except Exception as error:
            # The next one makes up for it. The type only: a message could hold anything.
            logger.error("playground: the stale check failed (%s)", type(error).__name__)  # noqa: TRY400


async def reactivate(conn: asyncpg.Connection, invite: str) -> None:
    """Clears `stale_at` and touches activity. By any link the session ever had."""
    lookup = await repo.get_session_by_invite(conn, invite)
    if lookup is None:
        raise SessionNotFound
    if lookup.session.stale_at is None:
        raise SessionNotStale
    async with conn.transaction():
        await conn.execute(
            "update playground_session set stale_at = null where id = $1", lookup.session.id
        )
        await repo.touch_activity(conn, lookup.session.id)
