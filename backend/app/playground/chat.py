"""Playground-session chat, text and GIF (spec 023 plan.md "Contracts"). FR-24.

The rules and wire shapes of the other sessions' chat (specs 002, 007), as `present.chat`:
a message is broadcast only after its insert commits, removal hides a row and never erases
it, and a stale session refuses sending while its history stays readable. Sending is activity,
touched at most once a minute. GIF search and resolving a posted GIF belong to the socket.
"""

import uuid

import asyncpg

from app import clock
from app.chat.repo import ChatMessage
from app.chat.rules import ChatError, validate_body
from app.chat.service import message_dict
from app.gifs.models import GifRef
from app.playground import repo
from app.playground.service import ACTIVITY_TOUCH_INTERVAL, LiveSession


async def history(conn: asyncpg.Connection, session_id: uuid.UUID) -> list[dict]:
    """The wire shape of every message that hasn't been removed, in order."""
    return [message_dict(m) for m in await repo.chat_history(conn, session_id)]


async def _is_stale(conn: asyncpg.Connection, session_id: uuid.UUID) -> bool:
    """Re-read before each send: a session gone stale mid-connection refuses chat."""
    session = await repo.get_session(conn, session_id)
    return session is None or session.stale_at is not None


async def touch_activity(conn: asyncpg.Connection, live: LiveSession) -> None:
    now = clock.now()
    last = live.last_activity_touch
    if last is not None and now - last < ACTIVITY_TOUCH_INTERVAL:
        return
    await repo.touch_activity(conn, live.session_id)
    live.last_activity_touch = now


def _deliver(live: LiveSession, message: ChatMessage, client_id: str) -> None:
    live.broadcast(
        {"type": "chat_message", "message": message_dict(message), "client_id": client_id}
    )


async def send(
    conn: asyncpg.Connection,
    live: LiveSession,
    participant_id: uuid.UUID,
    sender_name: str,
    text: str,
    client_id: str,
) -> ChatError | None:
    """Stores the message, then broadcasts `chat_message` to everyone, the sender included.
    A refusal is returned for the caller to answer to the sender only."""
    if await _is_stale(conn, live.session_id):
        return ChatError.STALE
    refused = validate_body(text)
    if refused:
        return refused
    async with conn.transaction():
        message = await repo.insert_chat(
            conn, live.session_id, participant_id, sender_name, text, clock.now()
        )
        await touch_activity(conn, live)
    _deliver(live, message, client_id)
    return None


async def send_gif(
    conn: asyncpg.Connection,
    live: LiveSession,
    participant_id: uuid.UUID,
    sender_name: str,
    gif: GifRef,
    client_id: str,
) -> ChatError | None:
    """As `send`, for a GIF reference the socket already resolved."""
    if await _is_stale(conn, live.session_id):
        return ChatError.STALE
    async with conn.transaction():
        message = await repo.insert_chat_gif(
            conn, live.session_id, participant_id, sender_name, gif
        )
        await touch_activity(conn, live)
    _deliver(live, message, client_id)
    return None


async def remove(
    conn: asyncpg.Connection, live: LiveSession, message_id: int, admin_sub: str
) -> bool:
    """Hides the message, then sends `chat_removed` to whoever is connected. False when the
    message isn't in this session or is already removed."""
    if not await repo.mark_chat_removed(conn, live.session_id, message_id, admin_sub):
        return False
    live.broadcast({"type": "chat_removed", "id": message_id})
    return True
