"""The playground WebSocket (spec 023 plan.md "Contracts — WebSocket"). FR-2, FR-4, FR-5,
FR-8 to FR-11, FR-13 to FR-15, FR-24.

Join mirrors the other session sockets: the same close codes, and a pooled connection borrowed
per step, never held while the socket idles. A handshake from another site is refused before it
is accepted (`auth.origin`).

`MESSAGES` is all a client may send, each with the role it needs. `_handle_text` asks the one
permission gate (`LiveSession.may`) before any handler runs, with nothing awaited in between;
a handler that awaits before it acts asks again (`ctx.may`). What is not in the table, or not
for that role, answers `forbidden`; a message that can't be read answers `invalid`. Refusals go
to the sender only.
"""

import asyncio
import dataclasses
import json
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import anyio
import asyncpg
from fastapi import APIRouter, WebSocket

from app.auth.origin import is_same_origin
from app.chat.rules import MAX_CHAT_CHARS, ChatError
from app.gifs import service as gif_service
from app.playground import chat
from app.playground.access import Role
from app.playground.routes import account_of, public_address
from app.playground.service import (
    CLOSE_DELETED,
    CLOSE_STALE,
    BadName,
    Connection,
    Forbidden,
    Joined,
    LiveSession,
    Playground,
    PlaygroundError,
    SessionDeleted,
    SessionFull,
    SessionNotFound,
    SessionPages,
    SessionStale,
    SessionTerminals,
)
from app.playground.terminals import MAX_TERMINALS
from app.playground.view_headers import view_prefix

router = APIRouter()

# The other session sockets' close codes, so clients treat all alike.
CLOSE_FULL = 4403
CLOSE_NOT_FOUND = 4404
CLOSE_REPLACED = 4409
CLOSE_REMOVED = 4412
CLOSE_INVALID_NAME = 4422

_CLOSE_CODE: dict[type[PlaygroundError], int] = {
    SessionNotFound: CLOSE_NOT_FOUND,
    SessionDeleted: CLOSE_DELETED,
    SessionStale: CLOSE_STALE,
    SessionFull: CLOSE_FULL,
    BadName: CLOSE_INVALID_NAME,
}

# The largest message is 64 KB of terminal input, every byte of it escaped as \u00XX.
MAX_MESSAGE_CHARS = 512 * 1024

MAX_INPUT_BYTES = 64 * 1024
COLS = range(20, 301)
ROWS = range(5, 101)
MAX_TERMINAL_NAME = 40
MAX_PATH = 500
# Control and format characters, half characters, line ends: not for display.
_NOT_SHOWN = frozenset({"Cc", "Cf", "Co", "Cs", "Zl", "Zp"})

# Opening a terminal or a page, and closing a terminal, takes a while, in which its typist's
# other input goes on.
_TYPIST_TASKS: set[asyncio.Task[None]] = set()
# Each GIF call to GIPHY is its own task, so a slow one never blocks the socket (007 NFR-4).
_GIF_TASKS: set[asyncio.Task[None]] = set()


async def drain_gif_tasks() -> None:
    """Waits for in-flight GIF calls; called on shutdown before the GIPHY client closes."""
    await asyncio.gather(*_GIF_TASKS, return_exceptions=True)


def _spawn_gif_task(coro: Coroutine[None, None, None]) -> None:
    task = asyncio.create_task(coro)
    _GIF_TASKS.add(task)
    task.add_done_callback(_GIF_TASKS.discard)


# --- client messages --------------------------------------------------------------------------


@dataclass(frozen=True)
class Context:
    """One live connection, as the message handlers see it."""

    websocket: WebSocket
    pool: asyncpg.Pool
    playground: Playground
    live: LiveSession
    connection: Connection

    @property
    def participant_id(self) -> uuid.UUID:
        return self.connection.participant_id

    def may(self, needs: Role) -> bool:
        return self.live.may(self.connection, needs)

    def send(self, message: dict) -> None:
        self.connection.send(message)

    def refuse(self, code: str, **extra: Any) -> None:
        self.send({"type": "error", "code": code, **extra})


class Invalid(Exception):
    """Raised by a handler for a message it cannot read; the sender gets `invalid`."""


@dataclass(frozen=True)
class Message:
    needs: Role
    handle: Callable[[Context, dict], Awaitable[None]]


def text_field(payload: dict, key: str) -> str:
    """A string that can be stored and sent on: no NUL and no half characters."""
    value = payload.get(key)
    if not isinstance(value, str) or "\0" in value:
        raise Invalid
    try:
        value.encode()
    except UnicodeEncodeError:
        raise Invalid from None
    return value


# --- chat and GIFs (FR-24; specs 002, 007) ------------------------------------------------------


async def _on_chat_send(ctx: Context, payload: dict) -> None:
    client_id, body = text_field(payload, "client_id"), text_field(payload, "text")
    async with ctx.pool.acquire() as conn:
        if not ctx.may("watcher"):  # removed while waiting for a connection
            return
        refused = await chat.send(
            conn, ctx.live, ctx.participant_id, ctx.connection.name, body, client_id
        )
    if refused is not None:
        extra: dict[str, Any] = {"client_id": client_id}
        if refused is ChatError.TOO_LONG:
            extra["limit"] = MAX_CHAT_CHARS
        ctx.refuse(refused.value, **extra)


async def _gif_search(ctx: Context, request_id: str, q: str) -> None:
    """Answers the sender only. Keyed by (session, name), as on the other sockets."""
    state = ctx.websocket.app.state
    first, second = await gif_service.search(
        state.giphy, state.gif_search_limiter, (ctx.live.session_id, ctx.connection.name), q
    )
    if isinstance(first, gif_service.GifError):
        extra: dict[str, Any] = {"request_id": request_id}
        if second is not None:
            extra["retry_after"] = second
        ctx.refuse(first.value, **extra)
    else:
        ctx.send(
            {
                "type": "gif_results",
                "request_id": request_id,
                "trending": first,
                "results": [dataclasses.asdict(gif) for gif in second],
            }
        )


async def _gif_post(ctx: Context, client_id: str, gif_id: str) -> None:
    """Every stored field comes from the server's own lookup of `gif_id`."""
    state = ctx.websocket.app.state
    resolved = await gif_service.resolve_for_post(
        state.giphy, state.gif_post_limiter, (ctx.live.session_id, ctx.connection.name), gif_id
    )
    if isinstance(resolved, tuple):
        code, retry_after = resolved
        extra: dict[str, Any] = {"client_id": client_id}
        if retry_after is not None:
            extra["retry_after"] = retry_after
        ctx.refuse(code.value, **extra)
        return
    async with ctx.pool.acquire() as conn:
        if not ctx.may("watcher"):  # removed while GIPHY answered
            return
        refused = await chat.send_gif(
            conn, ctx.live, ctx.participant_id, ctx.connection.name, resolved, client_id
        )
    if refused is not None:
        ctx.refuse(refused.value, client_id=client_id)


async def _on_gif_search(ctx: Context, payload: dict) -> None:
    _spawn_gif_task(_gif_search(ctx, text_field(payload, "request_id"), text_field(payload, "q")))


async def _on_chat_send_gif(ctx: Context, payload: dict) -> None:
    _spawn_gif_task(_gif_post(ctx, text_field(payload, "client_id"), text_field(payload, "gif_id")))


# --- who may type (FR-3, FR-4) ------------------------------------------------------------------


def _participant_field(payload: dict) -> uuid.UUID:
    try:
        return uuid.UUID(text_field(payload, "participant_id"))
    except ValueError:
        raise Invalid from None


async def _on_allow(ctx: Context, payload: dict) -> None:
    await ctx.playground.allow(ctx.pool, ctx.live, ctx.connection, _participant_field(payload))


async def _on_withdraw(ctx: Context, payload: dict) -> None:
    await ctx.playground.withdraw(ctx.pool, ctx.live, ctx.connection, _participant_field(payload))


async def _on_remove(ctx: Context, payload: dict) -> None:
    await ctx.playground.remove(
        ctx.pool, ctx.live, ctx.connection, _participant_field(payload), CLOSE_REMOVED
    )


# --- terminals (FR-8 to FR-11) -------------------------------------------------------------------
# A message about a terminal that has closed meanwhile does nothing.


def _int_field(payload: dict, key: str, allowed: range) -> int:
    value = payload.get(key)
    if type(value) is not int or value not in allowed:  # a bool is an int too
        raise Invalid
    return value


def _terminal_field(payload: dict) -> int:
    return _int_field(payload, "n", range(1, MAX_TERMINALS + 1))


def _terminals(ctx: Context) -> SessionTerminals:
    return ctx.playground.terminals(ctx.live.session_id)


def _spawn_typist_task(ctx: Context, work: Callable[[], Awaitable[None]]) -> None:
    async def run() -> None:
        try:
            if not ctx.may("typist"):  # since it was asked for
                raise Forbidden
            await work()
        except PlaygroundError as refused:
            ctx.refuse(refused.code)

    task = asyncio.create_task(run())
    _TYPIST_TASKS.add(task)
    task.add_done_callback(_TYPIST_TASKS.discard)


async def _on_open_terminal(ctx: Context, _: dict) -> None:
    _spawn_typist_task(ctx, lambda: _terminals(ctx).open(ctx.connection))


async def _on_close_terminal(ctx: Context, payload: dict) -> None:
    n = _terminal_field(payload)
    _spawn_typist_task(ctx, lambda: _terminals(ctx).close(n, ctx.connection))


async def _on_rename_terminal(ctx: Context, payload: dict) -> None:
    n, name = _terminal_field(payload), text_field(payload, "name").strip()
    if not 1 <= len(name) <= MAX_TERMINAL_NAME or any(c < " " or c == "\x7f" for c in name):
        raise Invalid
    _terminals(ctx).rename(n, name)


async def _on_input(ctx: Context, payload: dict) -> None:
    n, text = _terminal_field(payload), payload.get("data")
    if not isinstance(text, str):
        raise Invalid
    try:
        data = text.encode()  # a NUL is a key too
    except UnicodeEncodeError:
        raise Invalid from None
    if len(data) > MAX_INPUT_BYTES:
        raise Invalid
    _terminals(ctx).write(n, data, ctx.connection)


async def _on_resize(ctx: Context, payload: dict) -> None:
    n = _terminal_field(payload)
    cols, rows = _int_field(payload, "cols", COLS), _int_field(payload, "rows", ROWS)
    _terminals(ctx).manager.resize(n, cols, rows)


# --- pages (FR-13, FR-14) ------------------------------------------------------------------------
# A message about a page that has closed meanwhile does nothing.


def _port_field(payload: dict) -> int:
    port = payload.get("port")
    if type(port) is not int:
        raise Invalid
    return port


def _path_field(payload: dict) -> str:
    """Display text: what the container is asked for is the request's own path."""
    path = text_field(payload, "path")
    if not path.startswith("/") or len(path) > MAX_PATH:
        raise Invalid
    if any(unicodedata.category(c) in _NOT_SHOWN for c in path):
        raise Invalid
    return path


def _pages(ctx: Context) -> SessionPages:
    return ctx.playground.pages(ctx.live.session_id)


async def _on_open_page(ctx: Context, payload: dict) -> None:
    port, path = _port_field(payload), _path_field(payload)
    base_url = public_address(ctx.websocket)

    async def open_page() -> None:
        ctx.playground.machine_for(ctx.live.session_id)  # raises unless it can be reached
        await _pages(ctx).open(
            ctx.connection, port, path, lambda token: view_prefix(base_url, token)
        )

    _spawn_typist_task(ctx, open_page)


async def _on_page_path(ctx: Context, payload: dict) -> None:
    port, path = _port_field(payload), _path_field(payload)
    _pages(ctx).moved(ctx.connection, port, path)


async def _on_close_page(ctx: Context, payload: dict) -> None:
    _pages(ctx).close(ctx.connection, _port_field(payload))


# --- dispatch -----------------------------------------------------------------------------------

MESSAGES: dict[str, Message] = {
    "chat_send": Message("watcher", _on_chat_send),
    "chat_send_gif": Message("watcher", _on_chat_send_gif),
    "gif_search": Message("watcher", _on_gif_search),
    "open_terminal": Message("typist", _on_open_terminal),
    "close_terminal": Message("typist", _on_close_terminal),
    "rename_terminal": Message("typist", _on_rename_terminal),
    "input": Message("typist", _on_input),
    "resize": Message("typist", _on_resize),
    "open_page": Message("typist", _on_open_page),
    "page_path": Message("typist", _on_page_path),
    "close_page": Message("typist", _on_close_page),
    "allow": Message("admin", _on_allow),
    "withdraw": Message("admin", _on_withdraw),
    "remove": Message("admin", _on_remove),
}


def _parse(text: str) -> dict:
    if len(text) > MAX_MESSAGE_CHARS:
        raise Invalid
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        raise Invalid from None
    if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
        raise Invalid
    return payload


async def _handle_text(ctx: Context, text: str) -> None:
    try:
        payload = _parse(text)
        message = MESSAGES.get(payload["type"])
        if message is None or not ctx.may(message.needs):
            ctx.refuse("forbidden")
            return
        await message.handle(ctx, payload)
    except Invalid:
        ctx.refuse("invalid")
    except PlaygroundError as refused:
        ctx.refuse(refused.code)


# --- join, welcome, leave -----------------------------------------------------------------------


def _welcome(playground: Playground, joined: Joined, messages: list[dict]) -> dict:
    live, connection, session = joined.live, joined.connection, joined.session
    return {
        "type": "welcome",
        "you": {
            "participant_id": str(connection.participant_id),
            "rejoin_token": joined.rejoin_token,
            "name": connection.name,
            "role": live.role(connection.participant_id),
        },
        "host": {"name": session.host_name},
        "participants": live.participants(),
        "connected": playground.is_connected(session.id),
        "machine": playground.machine_status,
        "terminals": playground.terminal_list(session.id),
        "pages": playground.page_list(session.id),
        "ports": playground.port_list(session.id),
        "chat": messages,
        "invite_id": session.invite_id,
    }


@router.websocket("/api/playground/sessions/{invite}/ws")
async def playground_ws(
    websocket: WebSocket, invite: str, name: str = "", rejoin: str = ""
) -> None:
    if not is_same_origin(websocket):
        await websocket.close()  # not accepted yet: the handshake fails with 403
        return
    await websocket.accept()
    pool = websocket.app.state.pool
    playground: Playground = websocket.app.state.playground
    joined: Joined | None = None
    try:
        async with pool.acquire() as conn:
            joined = await playground.join(
                conn,
                invite,
                websocket,
                account=account_of(websocket),
                name=name,
                rejoin=rejoin,
            )
            if joined.replaced is not None:
                joined.live.close_soon(joined.replaced, CLOSE_REPLACED)
            messages = await chat.history(conn, joined.live.session_id)
        joined.connection.welcome(_welcome(playground, joined, messages))
        playground.welcomed(joined.live, joined.connection)
        joined.live.presence()
        joined.connection.sender = asyncio.create_task(joined.connection.run_sender())
        await _receive(Context(websocket, pool, playground, joined.live, joined.connection))
    except PlaygroundError as refused:
        await websocket.close(code=_CLOSE_CODE[type(refused)])
    finally:
        if joined is not None:
            # Shielded: a cancelled scope must not cut this off before the leave is known.
            with anyio.CancelScope(shield=True):
                playground.leave(joined.live, joined.connection)
                # Returning closes the socket too: the code that says why goes first.
                if joined.connection.closing is not None:
                    await asyncio.wait([joined.connection.closing])
                if joined.connection.sender is not None:
                    joined.connection.sender.cancel()
                    await asyncio.wait([joined.connection.sender])


async def _receive(ctx: Context) -> None:
    while True:
        frame = await ctx.websocket.receive()
        # A replaced or removed socket is being closed: nothing it sends counts any more.
        if frame["type"] == "websocket.disconnect" or not ctx.live.is_current(ctx.connection):
            return
        text = frame.get("text")
        if text is None:
            ctx.refuse("invalid")
        else:
            await _handle_text(ctx, text)
