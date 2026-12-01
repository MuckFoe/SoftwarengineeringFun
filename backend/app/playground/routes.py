"""Playground REST (spec 023 plan.md "Contracts — HTTP"): start, read and list sessions,
their chat and their link, and the machine: its status, connect, disconnect, reset and samples;
the event record; and the containers' pages (`ViewRoutes`). FR-1, FR-4, FR-6, FR-13, FR-15, FR-17
to FR-21, FR-24.

State-changing routes of `router` refuse other sites' requests (`auth.origin`), on top of the
app's SameSite=Lax session cookie. The pages use neither: their address is all they have.
"""

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, cast

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send
from websockets.frames import Frame

from app.auth.deps import User, current_user
from app.auth.origin import refuse_cross_site
from app.deletion import service as deletion
from app.playground import chat, repo, stale
from app.playground.service import (
    Account,
    Forbidden,
    MachineBusy,
    MachineFailed,
    NotConfigured,
    NotConnected,
    Playground,
    PlaygroundError,
    SessionDeleted,
    SessionNotFound,
    SessionNotStale,
    SessionStale,
)
from app.sessions.api import get_conn, missing_invite

router = APIRouter(prefix="/api/playground", dependencies=[Depends(refuse_cross_site)])


def require_admin(request: Request) -> User:
    """`require_role("admin")`, except that a guest gets the same 403 (AC-1), not a 401."""
    user = current_user(request)
    if user is None or "admin" not in user.roles:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail={"error": "missing_role", "role": "admin"}
        )
    return user


def account_of(conn: HTTPConnection) -> Account | None:
    """Who is signed in, for a request or a socket; an admin as long as the sign-in lasts."""
    user = current_user(conn)
    if user is None:
        return None
    until = datetime.fromtimestamp(conn.session["exp"], UTC) if "admin" in user.roles else None
    return Account(user.sub, user.name, until)


def require_admin_account(request: Request) -> Account:
    """As `require_admin`, for the service."""
    require_admin(request)
    return cast(Account, account_of(request))


def get_playground(request: Request) -> Playground:
    playground: Playground = request.app.state.playground
    return playground


Conn = Annotated[asyncpg.Connection, Depends(get_conn)]
Admin = Annotated[User, Depends(require_admin)]
AdminAccount = Annotated[Account, Depends(require_admin_account)]
Service = Annotated[Playground, Depends(get_playground)]


class ConnectIn(BaseModel):
    take_over: bool


class LeftOut(BaseModel):
    containers: int
    images: int
    volumes: int
    networks: int


class ResetOut(BaseModel):
    left: LeftOut


class InviteOut(BaseModel):
    invite_id: str


class SessionSummaryOut(BaseModel):
    invite_id: str
    title: str
    host_name: str
    last_active_at: datetime
    live: bool
    participants: int
    stale: bool
    connected: bool


class EventOut(BaseModel):
    id: int
    at: datetime
    actor_name: str
    kind: str
    detail: dict[str, str | int]
    session_id: uuid.UUID
    # Of the session, deleted or not; null when its start was not recorded.
    session_host: str | None
    session_started_at: datetime | None


_MAX_EVENTS = 50
_MAX_EVENT_ID = 2**63 - 1


@router.get("/status")
async def get_status(_: Admin, conn: Conn, playground: Service) -> dict[str, Any]:
    """FR-20."""
    return {
        "configured": playground.config.configured,
        "machine": playground.machine_status,
        "owner": await playground.owner_info(conn),
    }


@router.post("/sessions", status_code=status.HTTP_201_CREATED, response_model=InviteOut)
async def create_session(user: Admin, conn: Conn, playground: Service) -> InviteOut:
    """FR-1: admins only; also while the machine is down or not configured."""
    session = await playground.create_session(conn, user.sub, user.name)
    return InviteOut(invite_id=session.invite_id)


@router.get("/sessions", response_model=list[SessionSummaryOut])
async def list_sessions(_: Admin, conn: Conn, playground: Service) -> list[SessionSummaryOut]:
    """Every session, the most recently active first."""
    return [
        SessionSummaryOut(
            invite_id=summary.session.invite_id,
            title=summary.session.title,
            host_name=summary.session.host_name,
            last_active_at=summary.session.last_active_at,
            live=summary.live,
            participants=summary.participants,
            stale=summary.session.stale_at is not None,
            connected=summary.connected,
        )
        for summary in await playground.list_sessions(conn)
    ]


@router.get("/events")
async def list_events(
    _: Admin,
    conn: Conn,
    before: Annotated[int | None, Query(ge=1, le=_MAX_EVENT_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_EVENTS)] = _MAX_EVENTS,
) -> list[EventOut]:
    """FR-21: of every session, deleted ones included, the newest first; `before` is the id of
    the last one already read."""
    events = await repo.list_events(conn, before=before, limit=limit)
    starts = await repo.session_starts(conn, {event.session_id for event in events})
    return [
        EventOut(
            id=event.id,
            at=event.at,
            actor_name=event.actor_name,
            kind=event.kind,
            detail=event.detail,
            session_id=event.session_id,
            session_host=starts[event.session_id].actor_name
            if event.session_id in starts
            else None,
            session_started_at=starts[event.session_id].at if event.session_id in starts else None,
        )
        for event in events
    ]


@router.get("/sessions/{invite}")
async def get_session(
    invite: str, request: Request, conn: Conn, playground: Service
) -> dict[str, Any]:
    """Anyone with the link, a replaced one included (it never reveals the new one). 404
    unknown, 410 `session_deleted`."""
    try:
        session = await playground.read_session(conn, invite)
    except SessionNotFound:
        raise await missing_invite(conn, "playground", invite) from None
    user = current_user(request)
    stale = session.stale_at is not None
    return {
        "title": session.title,
        "host_name": session.host_name,
        "stale": stale,
        "can_reactivate": stale and user is not None and "admin" in user.roles,
        "connected": playground.is_connected(session.id),
    }


@router.get("/sessions/{invite}/chat")
async def get_chat(
    invite: str,
    request: Request,
    conn: Conn,
    playground: Service,
    x_rejoin_token: Annotated[str, Header()] = "",
) -> dict[str, Any]:
    """Spec 002's `{messages, read_only}`; read-only once the session is stale."""
    try:
        session = await playground.read_chat_session(
            conn, invite, account_of(request), x_rejoin_token
        )
    except SessionNotFound:
        raise await missing_invite(conn, "playground", invite) from None
    return {
        "messages": await chat.history(conn, session.id),
        "read_only": session.stale_at is not None,
    }


@router.delete("/sessions/{invite}/chat/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_chat_message(
    invite: str, message_id: int, user: Admin, conn: Conn, playground: Service
) -> Response:
    """Hides the message and sends `chat_removed` to everyone connected."""
    try:
        session = await playground.read_session(conn, invite)
    except SessionNotFound:
        raise await missing_invite(conn, "playground", invite) from None
    if not await chat.remove(conn, playground.live(session.id), message_id, user.sub):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": "not_found"})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


_REFUSAL: dict[type[PlaygroundError], int] = {
    Forbidden: status.HTTP_403_FORBIDDEN,
    MachineBusy: status.HTTP_409_CONFLICT,
    NotConnected: status.HTTP_409_CONFLICT,
    SessionNotStale: status.HTTP_409_CONFLICT,
    SessionStale: status.HTTP_409_CONFLICT,
    MachineFailed: status.HTTP_502_BAD_GATEWAY,
    NotConfigured: status.HTTP_503_SERVICE_UNAVAILABLE,
}


def refusal(error: PlaygroundError) -> HTTPException:
    """The answer to a refused action on a session: `{code}`, for a missing session as
    everywhere in the app."""
    if isinstance(error, SessionNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": error.code})
    if isinstance(error, SessionDeleted):
        return HTTPException(status.HTTP_410_GONE, detail={"error": error.code})
    detail: dict[str, Any] = {"code": error.code}
    if isinstance(error, MachineBusy):
        detail["owner"] = error.owner
    return HTTPException(_REFUSAL[type(error)], detail=detail)


@router.delete("/sessions/{invite}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(invite: str, request: Request, user: Admin) -> Response:
    """FR-24: any admin, for everyone (spec 019). Frees the machine."""
    try:
        async with request.app.state.pool.acquire() as conn:
            await deletion.delete_session(conn, request.app, user, "playground", invite)
    except deletion.Refused as refused:
        deleted = refused.code == "session_deleted"
        raise refusal(SessionDeleted() if deleted else SessionNotFound()) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sessions/{invite}/reactivate")
async def reactivate(invite: str, _: Admin, conn: Conn) -> dict[str, Any]:
    """FR-24: any admin. 409 `not_stale`."""
    try:
        await stale.reactivate(conn, invite)
    except SessionNotFound:
        raise await missing_invite(conn, "playground", invite) from None
    except SessionNotStale as error:
        raise refusal(error) from None
    return {}


# None of these borrows a pooled connection for the whole request: it may wait for another one.


@router.post("/sessions/{invite}/connect")
async def connect(
    invite: str, body: ConnectIn, request: Request, account: AdminAccount, playground: Service
) -> Response:
    """FR-6: an admin who is in the session gives it the machine. 409 `machine_busy` names the
    session that has it, unless that is to be disconnected first (`take_over`)."""
    try:
        pool = request.app.state.pool
        await playground.connect(pool, invite, account, take_over=body.take_over)
    except PlaygroundError as error:
        raise refusal(error) from None
    return Response()


@router.post("/sessions/{invite}/disconnect")
async def disconnect(
    invite: str, request: Request, account: AdminAccount, playground: Service
) -> Response:
    """FR-19: an admin who is in the session. Answers once everything is closed."""
    try:
        await playground.disconnect(request.app.state.pool, invite, account)
    except PlaygroundError as error:
        raise refusal(error) from None
    return Response()


@router.post("/sessions/{invite}/reset")
async def reset(
    invite: str, request: Request, account: AdminAccount, playground: Service
) -> ResetOut:
    """FR-18: an admin who is in the session. Answers once it is done, with what could not be
    removed. 502 `machine_failed`: not done, or only a part of it."""
    try:
        left = await playground.reset(request.app.state.pool, invite, account)
    except PlaygroundError as error:
        raise refusal(error) from None
    return ResetOut(left=LeftOut(**left))


@router.post("/sessions/{invite}/samples/restore")
async def restore_samples(
    invite: str,
    request: Request,
    playground: Service,
    x_rejoin_token: Annotated[str, Header()] = "",
) -> Response:
    """FR-17: a typist who is in the session, by sign-in, else by rejoin token."""
    try:
        await playground.restore_samples(
            request.app.state.pool, invite, account_of(request), x_rejoin_token
        )
    except PlaygroundError as error:
        raise refusal(error) from None
    return Response()


@router.post("/sessions/{invite}/invite")
async def replace_invite(
    invite: str, request: Request, account: AdminAccount, playground: Service
) -> InviteOut:
    """FR-4: an admin who is in the session. The old link then admits no newcomer."""
    try:
        new = await playground.replace_invite(request.app.state.pool, invite, account)
    except PlaygroundError as error:
        raise refusal(error) from None
    return InviteOut(invite_id=new)


# --- the containers' pages (plan "Pages and their isolation") -------------------------------------

_VIEW_PATH = "/api/playground/view/"


def public_address(conn: HTTPConnection) -> str:
    """Where the app is reached: `PUBLIC_BASE_URL`, or, without one, the address this was asked
    for at (as the app's own documents do, `main.app_page_csp`)."""
    settings = conn.app.state.settings
    if settings.public_base_url:
        return str(settings.public_base_url)
    scheme = {"ws": "http", "wss": "https"}.get(conn.scope["scheme"], conn.scope["scheme"])
    return f"{scheme}://{conn.headers.get('host', '')}{settings.base_path}"


class ViewRoutes:
    """`ANY /view/{token}/{path}` and WebSockets on it, as the app's outermost middleware: before
    the session cookie is read, and before any route could match, which a decoded path with
    a line end in it would not.

    What lies below is decided by the decoded path, as for every other route; the proxy then
    goes by the raw one, so `..%2f` never leads out.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        path: str = scope["path"].removeprefix(scope.get("root_path", ""))
        if not path.startswith(_VIEW_PATH):
            await self._app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        views = conn.app.state.playground.views
        serve = views.http if scope["type"] == "http" else views.websocket
        await serve(scope, receive, send, base_url=public_address(conn))


# To the end: what a page is asked for can hold its own address, and is the typist's.
# Percent-encoded where a page passes it on in a query.
_VIEW_START = _VIEW_PATH.replace("/", "(?:/|%2F)")
_VIEW_ADDRESS = re.compile(rf"{_VIEW_START}.*", re.DOTALL | re.IGNORECASE)
_VIEW_ADDRESS_IN_TEXT = re.compile(rf"{_VIEW_START}[^\s\"]*", re.IGNORECASE)
_HIDDEN = f"{_VIEW_PATH}[hidden]"


class _HideViewAddresses(logging.Filter):
    """Whoever has a page's address can use the page while it is open (AC-28)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _VIEW_ADDRESS_IN_TEXT.sub(_HIDDEN, record.msg)
        # One by one: uvicorn's formatter takes them apart.
        if isinstance(record.args, tuple):
            record.args = tuple(_without_view_address(arg) for arg in record.args)
        return True


def _without_view_address(arg: object) -> object:
    if isinstance(arg, str):
        return _VIEW_ADDRESS.sub(_HIDDEN, arg)
    # Shown cut short, with parts of an address that no longer look like one.
    if isinstance(arg, Frame):
        return f"{arg.opcode.name} [{len(arg.data)} bytes]"
    return arg


_hide_view_addresses = _HideViewAddresses()


def hide_view_addresses() -> None:
    """In uvicorn's access log, in its other one, which names the address of WebSockets, and
    in what the clients of the containers log when debugging: a page can repeat its address."""
    for name in ("uvicorn.access", "uvicorn.error", "httpcore.http11", "websockets.client"):
        logging.getLogger(name).addFilter(_hide_view_addresses)
