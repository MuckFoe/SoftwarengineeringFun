"""Playground service (spec 023 plan.md "Architecture"): creating, reading, listing and
joining sessions, who is in them now and who may type, who owns the machine, and the terminals
and pages of that session. FR-1 to FR-11, FR-13 to FR-15, FR-17 to FR-21, FR-24.

One `Playground` per app (`app.state.playground`, set by the lifespan): what it holds in
memory is valid only because there is one `api` process. Whether the caller is an admin is
the edge's check: it passes an `Account` read from the sign-in, never from the client.
"""

import asyncio
import contextlib
import json
import logging
import math
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Literal, Protocol

import asyncpg

from app import clock
from app.deletion import repo as deletion_repo
from app.playground import repo
from app.playground.access import Access, Role
from app.playground.config import DEFAULT_PORT, PlaygroundConfig
from app.playground.machine import Machine, MachineDown, Status, UploadFailed
from app.playground.pages import (
    GRACE_SECONDS,
    PortNotPublished,
    PublishedPort,
    PublishedPorts,
    Views,
)
from app.playground.repo import Participant, PlaygroundSession
from app.playground.samples import Samples
from app.playground.terminals import ClientOutbox, TerminalLimit, TerminalManager
from app.present.service import valid_name
from app.sessions.hub import MAX_PARTICIPANTS

logger = logging.getLogger(__name__)

OwnerKind = Literal["playground", "presentation"]

MAX_NAME = 30
# The other session sockets' close codes.
CLOSE_STALE = 4410
CLOSE_DELETED = 4411
# FR-12: how long terminals stay open with nobody connected.
IDLE_AFTER = timedelta(minutes=15)
# How often, at most, `last_active_at` is written.
ACTIVITY_TOUCH_INTERVAL = timedelta(minutes=1)
# One that takes longer is given up: closing the link ends what it was closing.
CLOSER_SECONDS = 5.0
# A client that doesn't take the last message and the close within this is simply dropped.
CLOSE_SECONDS = 2.0
# How often lapsed permissions and ended sign-ins are looked for. Both count at once for anything
# asked meanwhile; this is how late they are announced and what is open is cut off.
TICK_SECONDS = 1.0
# How often, at most, one participant's typing in one terminal is announced.
TYPING_SECONDS = 1.0
# Who did what nobody did, in the record.
NOBODY = "System"

# Images can be many and large; what is removed by then stays removed.
RESET_SECONDS = 120
# No `set -e`: what cannot be removed keeps nothing else from being removed, and is counted.
_RESET = """
{
    docker ps -aq | xargs -r docker rm -f
    docker volume ls -q | xargs -r docker volume rm -f
    docker network prune -f
    docker image prune -af
    docker builder prune -af
} < /dev/null > /dev/null 2>&1
containers=$(docker ps -aq < /dev/null) || exit 1
images=$(docker image ls -aq < /dev/null) || exit 1
volumes=$(docker volume ls -q < /dev/null) || exit 1
networks=$(docker network ls -q --filter type=custom < /dev/null) || exit 1
count() { printf '%s' "$1" | sort -u | grep -c .; }
echo "left" $(count "$containers") $(count "$images") $(count "$volumes") $(count "$networks")
"""
# The last line: the user's shell start files may print something before.
_LEFT_RE = re.compile(r"(?:.*\n)?left ([0-9]{1,9}) ([0-9]{1,9}) ([0-9]{1,9}) ([0-9]{1,9})\n", re.S)
_LEFT = ("containers", "images", "volumes", "networks")

_RANK: dict[Role, int] = {"watcher": 0, "typist": 1, "admin": 2}


class PlaygroundError(Exception):
    """A refused operation; `code` is the error code sent to whoever asked."""

    code = "error"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class SessionNotFound(PlaygroundError):
    code = "not_found"


class SessionDeleted(PlaygroundError):
    code = "session_deleted"


class SessionStale(PlaygroundError):
    code = "session_stale"


class SessionNotStale(PlaygroundError):
    code = "not_stale"


class SessionFull(PlaygroundError):
    code = "full"


class UnknownParticipant(PlaygroundError):
    code = "invalid"


class BadName(PlaygroundError):
    code = "bad_name"


class Forbidden(PlaygroundError):
    code = "forbidden"


class NotConfigured(PlaygroundError):
    code = "not_configured"


class TerminalsFull(PlaygroundError):
    code = "terminal_limit"


class PageNotPublished(PlaygroundError):
    code = "port_not_published"


class NotConnected(PlaygroundError):
    """The session does not own the machine, or the machine cannot be reached now."""

    code = "not_connected"


class MachineFailed(PlaygroundError):
    """It can be reached, but did not do what it was told."""

    code = "machine_failed"


class MachineBusy(PlaygroundError):
    code = "machine_busy"

    def __init__(self, owner: dict[str, str]) -> None:
        super().__init__()
        self.owner = owner


class SocketLike(Protocol):
    async def send_text(self, data: str) -> None: ...
    async def send_bytes(self, data: bytes) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


@dataclass(frozen=True)
class Account:
    """Who the sign-in says is asking; never anything the client sent."""

    sub: str
    name: str
    admin_until: datetime | None  # None: not an admin


@dataclass(eq=False)
class Connection:
    """One participant's live socket. Everything sent goes through `outbox`, so nobody waits
    for a slow client."""

    websocket: SocketLike
    participant_id: uuid.UUID
    name: str
    color: int
    signed_in: bool
    account_id: str | None  # of the sign-in; a rejoin token alone is nobody's account
    admin_until: datetime | None
    outbox: ClientOutbox
    sender: asyncio.Task[None] | None = None
    closing: asyncio.Task[None] | None = None
    welcomed: bool = False
    _early: list[str] = field(default_factory=list)

    def send(self, message: dict) -> None:
        text = json.dumps(message)
        if self.welcomed:
            self.outbox.send_text(text)
        else:
            self._early.append(text)

    def welcome(self, message: dict) -> None:
        """The first message; what was sent to everyone meanwhile follows it."""
        self.outbox.send_text(json.dumps(message))
        for text in self._early:
            self.outbox.send_text(text)
        self._early.clear()
        self.welcomed = True

    async def run_sender(self) -> None:
        """The socket's only sender, until cancelled or the client is gone."""
        with contextlib.suppress(Exception):
            while True:
                item = await self.outbox.next()
                if isinstance(item, str):
                    await self.websocket.send_text(item)
                else:
                    await self.websocket.send_bytes(item)

    async def close(self, code: int, last: dict | None = None) -> None:
        """Drops whatever is still queued, sends `last` and closes. Waits for a client that
        doesn't take it: run it as a task (`LiveSession.close_soon`)."""
        if self.sender is not None:
            self.sender.cancel()
            await asyncio.wait([self.sender])
        with contextlib.suppress(Exception):
            async with asyncio.timeout(CLOSE_SECONDS):
                if last is not None:
                    await self.websocket.send_text(json.dumps(last))
                await self.websocket.close(code)


# Told who may no longer type, in which session (`Playground.on_revoke`).
Revoked = Callable[[uuid.UUID, uuid.UUID], None]


@dataclass(frozen=True)
class _Left:
    """Someone whose socket is gone, for as long as they may be reloading."""

    at: float
    # Of an admin: they are one only while connected, but their pages outlive a reload.
    admin_until: datetime | None


class LiveSession:
    """What one session is while the api runs: who is connected and who may do what.

    Kept once created, also with nobody connected, because a permission outlives a reload
    (FR-7 ends it after 10 minutes without an admin).
    """

    def __init__(self, session_id: uuid.UUID, revoked: Revoked) -> None:
        self.session_id = session_id
        self._revoked = revoked
        self.access = Access(clock.now)
        # Insertion-ordered: the order of `presence`.
        self.connections: dict[uuid.UUID, Connection] = {}
        self._left: dict[uuid.UUID, _Left] = {}
        # Held while joining; hold it to remove someone or to replace the link, so that nobody
        # slips in on what was true a moment ago.
        self.lock = asyncio.Lock()
        # None: somebody is connected.
        self.empty_since: datetime | None = clock.now()
        # When `last_active_at` was last written (`ACTIVITY_TOUCH_INTERVAL`).
        self.last_activity_touch: datetime | None = None
        self._closing: set[asyncio.Task[None]] = set()

    def revoked(self, participant_id: uuid.UUID) -> None:
        """Call it once `access` says no, before anyone is told."""
        self._revoked(self.session_id, participant_id)

    def is_current(self, connection: Connection) -> bool:
        """Not replaced by a newer socket, not removed, not gone."""
        return self.connections.get(connection.participant_id) is connection

    def role(self, participant_id: uuid.UUID) -> Role:
        self._end_expired_sign_ins()
        return self.access.role(str(participant_id))

    def may(self, connection: Connection, needs: Role) -> bool:
        """The permission gate: every message is acted on only after this said yes."""
        return (
            self.is_current(connection)
            and _RANK[self.role(connection.participant_id)] >= _RANK[needs]
        )

    def may_use_pages(self, participant_id: uuid.UUID) -> bool:
        """Whether their open pages go on: while they may type, and for an admin also in the
        `GRACE_SECONDS` after leaving, unless the sign-in ends. How long anyone has been away is
        `absent_seconds`' to say."""
        if self.role(participant_id) != "watcher":
            return True
        left = self._left.get(participant_id)
        return left is not None and left.admin_until is not None

    def absent_seconds(self, participant_id: uuid.UUID) -> float:
        """0: present; infinite: not a participant, or not for a long time."""
        if participant_id in self.connections:
            return 0.0
        left = self._left.get(participant_id)
        return math.inf if left is None else monotonic() - left.at

    def gone(self) -> list[uuid.UUID]:
        """Forgets and returns who has been away for too long to keep their pages."""
        found = [p for p in self._left if not self.absent_seconds(p) <= GRACE_SECONDS]
        for participant_id in found:
            del self._left[participant_id]
        return found

    def forget(self, participant_id: uuid.UUID) -> None:
        """A removed participant is not coming back as who they were."""
        self._left.pop(participant_id, None)

    def participants(self) -> list[dict]:
        return [
            {
                "id": str(c.participant_id),
                "name": c.name,
                "color": c.color,
                "signed_in": c.signed_in,
                "role": self.role(c.participant_id),
            }
            for c in self.connections.values()
        ]

    def broadcast(self, message: dict) -> None:
        for connection in self.connections.values():
            connection.send(message)

    def presence(self) -> None:
        self.broadcast({"type": "presence", "participants": self.participants()})

    def add(self, connection: Connection) -> Connection | None:
        """Takes the participant's place, and returns the older socket it replaces."""
        replaced = self.connections.get(connection.participant_id)
        self.connections[connection.participant_id] = connection
        self.empty_since = None
        left = self._left.pop(connection.participant_id, None)
        pid = str(connection.participant_id)
        if connection.admin_until is not None:
            self.access.admin_joined(pid)
        else:  # the older socket may have been an admin's
            self.access.admin_left(pid)
            older = replaced or left
            if older is not None and older.admin_until is not None:
                self.revoked(connection.participant_id)
        return replaced

    def discard(self, connection: Connection) -> bool:
        """The socket is gone; False, and nothing changes, if it was not the current one."""
        if not self.is_current(connection):
            return False
        del self.connections[connection.participant_id]
        if not self.connections:
            self.empty_since = clock.now()
        self._left[connection.participant_id] = _Left(monotonic(), connection.admin_until)
        self.access.admin_left(str(connection.participant_id))
        return True

    def idle(self) -> bool:
        """FR-12."""
        return self.empty_since is not None and clock.now() - self.empty_since >= IDLE_AFTER

    def end(self, code: int, last: dict | None = None) -> None:
        """Everyone is out, and nobody may do anything: who comes back is a watcher."""
        for connection in list(self.connections.values()):
            self.discard(connection)
            self.close_soon(connection, code, last)
        self._left.clear()
        self.access = Access(clock.now)

    def close_soon(self, connection: Connection, code: int, last: dict | None = None) -> None:
        task = connection.closing = asyncio.create_task(connection.close(code, last))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def role_changed(self, participant_id: uuid.UUID, reason: str) -> None:
        self.broadcast(
            {
                "type": "role",
                "participant_id": str(participant_id),
                "role": self.role(participant_id),
                "reason": reason,
            }
        )

    def lapse(self) -> list[uuid.UUID]:
        """FR-7: revokes, announces and returns who lapsed since the last call."""
        self._end_expired_sign_ins()
        lapsed = [uuid.UUID(pid) for pid in self.access.tick()]
        for participant_id in lapsed:
            self.revoked(participant_id)
            self.role_changed(participant_id, "lapsed")
        return lapsed

    def _end_expired_sign_ins(self) -> None:
        """Admin rights end with the sign-in they came from."""
        now = clock.now()
        ended = [
            c
            for c in self.connections.values()
            if c.admin_until is not None and c.admin_until <= now
        ]
        for connection in ended:
            connection.admin_until = None
            self.access.admin_left(str(connection.participant_id))
        away = [
            (participant_id, left)
            for participant_id, left in self._left.items()
            if left.admin_until is not None and left.admin_until <= now
        ]
        for participant_id, left in away:
            self._left[participant_id] = replace(left, admin_until=None)
        for participant_id in [*(c.participant_id for c in ended), *(p for p, _ in away)]:
            self.revoked(participant_id)
        if ended:
            self.presence()


@dataclass(frozen=True)
class Joined:
    live: LiveSession
    connection: Connection
    session: PlaygroundSession
    rejoin_token: str
    replaced: Connection | None


@dataclass(frozen=True)
class OwnerInfo:
    title: str
    invite_id: str
    # All playground sessions have one title; these tell them apart.
    host_name: str | None = None
    last_active_at: datetime | None = None


@dataclass(frozen=True)
class Owner:
    """What holds the machine (FR-6): a playground session, or a presentation session (024)."""

    kind: OwnerKind
    id: uuid.UUID
    # Asked whenever the owner is named, since a link can be replaced; None: it is gone.
    info: Callable[[asyncpg.Connection], Awaitable[OwnerInfo | None]] = field(
        compare=False, repr=False
    )


# Ends whatever the owner has open on the machine; run before the link is closed.
Closer = Callable[[Owner], Awaitable[None]]


@dataclass(frozen=True)
class _Entry:
    """One event to record (FR-21)."""

    session_id: uuid.UUID
    kind: str
    actor_name: str
    actor_account_id: str | None
    detail: dict[str, str | int]


class SessionTerminals:
    """The terminals of the session that owns the machine: new ones for each owner. Who may do
    what is the caller's check."""

    def __init__(
        self,
        live: LiveSession,
        machine: Machine,
        pool: asyncpg.Pool,
        record: Callable[[_Entry], None],
        active: Callable[[], None],
    ) -> None:
        self.live = live
        self.pool = pool  # what `record` writes to
        self.manager = TerminalManager(
            machine, on_opened=self._opened, on_closed=self._closed, on_size=self._size
        )
        # Who ended all of them.
        self.ended_by: Account | None = None
        # None opens meanwhile.
        self.paused = False
        self._record = record
        self._active = active
        self._closed_by: dict[int, Connection] = {}
        # When whose typing in which terminal was last announced.
        self._typing: dict[tuple[int, uuid.UUID], float] = {}

    def listing(self) -> list[dict]:
        return [{"n": t.n, "name": t.name, "open": True} for t in self.manager.terminals]

    def attach(self, connection: Connection) -> None:
        """Everything from now on, after the sizes and a snapshot of what is there."""
        for t in self.manager.terminals:
            connection.send(_size_message(t.n, t.cols, t.rows))
        self.manager.add(connection.outbox)

    def detach(self, connection: Connection) -> None:
        self.manager.remove(connection.outbox)

    async def open(self, by: Connection) -> None:
        if self.paused:
            raise NotConnected
        try:
            n = await self.manager.open()
        except TerminalLimit:
            raise TerminalsFull from None
        except MachineDown:
            raise NotConnected from None
        self._log("terminal_opened", by.name, by.account_id, terminal=n)
        self._active()

    async def close(self, n: int, by: Connection) -> None:
        # Whoever asked first closes it.
        if any(t.n == n for t in self.manager.terminals):
            self._closed_by.setdefault(n, by)
        await self.manager.close(n, "closed")

    def rename(self, n: int, name: str) -> None:
        if self.manager.rename(n, name):
            self.live.broadcast({"type": "terminal_renamed", "n": n, "name": name})

    def write(self, n: int, data: bytes, by: Connection) -> None:
        if not data or not self.manager.write(n, data):
            return
        self._active()
        now, key = monotonic(), (n, by.participant_id)
        last = self._typing.get(key)
        if last is None or now - last >= TYPING_SECONDS:
            self._typing[key] = now
            self.live.broadcast(
                {"type": "typing", "n": n, "participant_id": str(by.participant_id)}
            )

    def _opened(self, n: int, name: str) -> None:
        self.live.broadcast({"type": "terminal_opened", "n": n, "name": name})

    def _size(self, n: int, cols: int, rows: int) -> None:
        self.live.broadcast(_size_message(n, cols, rows))

    def _closed(self, n: int, reason: str) -> None:
        self.live.broadcast({"type": "terminal_closed", "n": n, "reason": reason})
        for key in [key for key in self._typing if key[0] == n]:
            del self._typing[key]
        closer = self._closed_by.pop(n, None)
        if closer is not None and reason == "closed":
            name, account_id = closer.name, closer.account_id
        elif self.ended_by is not None:
            name, account_id = self.ended_by.name, self.ended_by.sub
        else:
            name, account_id = NOBODY, None
        self._log("terminal_closed", name, account_id, terminal=n, reason=reason)

    def _log(self, kind: str, name: str, account_id: str | None, **detail: str | int) -> None:
        self._record(_Entry(self.live.session_id, kind, name, account_id, detail))


@dataclass
class _Page:
    path: str
    view_url: str


class SessionPages:
    """The open pages of the session that owns the machine: new ones for each owner. Who may do
    what is the caller's check."""

    def __init__(
        self,
        live: LiveSession,
        ports: PublishedPorts,
        views: Views,
        active: Callable[[], None],
    ) -> None:
        self.live = live
        self._ports = ports
        self._views = views
        self._active = active
        # By (participant, port).
        self._pages: dict[tuple[uuid.UUID, int], _Page] = {}
        # The latest request for each page that is still being opened.
        self._opening: dict[tuple[uuid.UUID, int], object] = {}
        # None opens meanwhile.
        self.paused = False

    def listing(self) -> list[dict]:
        return [
            {"participant_id": str(participant_id), "port": port, "path": page.path}
            for (participant_id, port), page in self._pages.items()
        ]

    def ports(self) -> list[dict]:
        return _port_list(self._ports.latest)

    def attach(self, connection: Connection) -> None:
        """Their pages go on after a short interruption, but their window has forgotten where."""
        if self.live.may_use_pages(connection.participant_id):
            for (participant_id, port), page in self._pages.items():
                if participant_id == connection.participant_id:
                    connection.send(_page_ready(port, page.view_url))

    async def open(
        self, by: Connection, port: int, path: str, address: Callable[[str], str]
    ) -> None:
        """Their own copy of the page (FR-14); an earlier one for that port ends. `address`
        makes the page's of its token. Does nothing if it was closed, opened again or ended
        meanwhile."""
        if self.paused:
            raise NotConnected
        key, request = (by.participant_id, port), object()
        self._opening[key] = request
        try:
            await self._ports.socket(port)
        except PortNotPublished:
            raise PageNotPublished from None
        except MachineDown:
            raise NotConnected from None
        finally:
            overtaken = self._opening.get(key) is not request
            if not overtaken:
                del self._opening[key]
        if overtaken:
            return
        if not self.live.may(by, "typist"):  # any more
            raise Forbidden
        token = self._views.open(self.live.session_id, by.participant_id, port)
        page = self._pages[key] = _Page(path, address(token))
        by.send(_page_ready(port, page.view_url))
        self._announce()
        self._active()

    def moved(self, by: Connection, port: int, path: str) -> None:
        page = self._pages.get((by.participant_id, port))
        if page is not None and page.path != path:
            page.path = path
            self._announce()

    def close(self, by: Connection, port: int) -> None:
        self._opening.pop((by.participant_id, port), None)
        if self._pages.pop((by.participant_id, port), None) is not None:
            self._views.revoke(
                session_id=self.live.session_id, participant_id=by.participant_id, port=port
            )
            self._announce()

    def end(self, participant_id: uuid.UUID) -> None:
        """They may no longer use pages: cuts off what they have open."""
        self._views.revoke(session_id=self.live.session_id, participant_id=participant_id)
        self._forget(participant_id)

    def end_all(self) -> None:
        self._views.revoke(session_id=self.live.session_id)
        self._forget(None)

    def _forget(self, whose: uuid.UUID | None) -> None:
        for key in [key for key in self._opening if whose in (None, key[0])]:
            del self._opening[key]
        ended = [key for key in self._pages if whose in (None, key[0])]
        for participant_id, port in ended:
            del self._pages[participant_id, port]
            connection = self.live.connections.get(participant_id)
            if connection is not None:
                connection.send({"type": "page_revoked", "port": port})
        if ended:
            self._announce()

    def _announce(self) -> None:
        self.live.broadcast({"type": "pages", "pages": self.listing()})


def _page_ready(port: int, view_url: str) -> dict:
    return {"type": "page_ready", "port": port, "view_url": view_url}


def _port_list(ports: tuple[PublishedPort, ...]) -> list[dict]:
    return [{"port": entry.port, "container": entry.container} for entry in ports]


def _size_message(n: int, cols: int, rows: int) -> dict:
    return {"type": "size", "n": n, "cols": cols, "rows": rows}


@dataclass(frozen=True)
class SessionSummary:
    session: PlaygroundSession
    participants: int  # connected now
    connected: bool

    @property
    def live(self) -> bool:
        return self.participants > 0


class Playground:
    def __init__(self, config: PlaygroundConfig) -> None:
        self.config = config
        self._live: dict[uuid.UUID, LiveSession] = {}
        self.machine = Machine(config)
        # Stays while the link is down, so that it comes back for the same owner (FR-20).
        self.owner: Owner | None = None
        self.machine.on_status(self._on_machine_status)
        self.samples = Samples(self.machine)
        # None unless a playground session owns the machine.
        self._terminals: SessionTerminals | None = None
        self.ports = PublishedPorts(
            self.machine, self._owner_present, ssh_port=config.port or DEFAULT_PORT
        )
        self.ports.on_change(self._ports_changed)
        self.views = Views(
            self.ports,
            may_type=lambda sid, pid: self.live(sid).may_use_pages(pid),
            absent_seconds=lambda sid, pid: self.live(sid).absent_seconds(pid),
            owns_machine=self.is_connected,
        )
        # None unless a playground session owns the machine.
        self._pages: SessionPages | None = None
        self._closers: list[Closer] = [self._close_pages, self._close_terminals]
        self._revoke_hooks: list[Revoked] = [self._end_pages]
        # Lapses that `tick` has yet to record: (session, participant).
        self._lapses: list[tuple[uuid.UUID, uuid.UUID]] = []
        # What is yet to be recorded, in order; `_write_lock` is held while some of it is.
        self._unrecorded: list[_Entry] = []
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        # Held while the owner changes; a pooled connection is borrowed only once it is held.
        self._owner_lock = asyncio.Lock()

    def live(self, session_id: uuid.UUID) -> LiveSession:
        found = self._live.get(session_id)
        if found is None:
            found = self._live[session_id] = LiveSession(session_id, self._revoked)
        return found

    @property
    def live_sessions(self) -> Mapping[uuid.UUID, LiveSession]:
        """Those seen since the api started, also with nobody connected."""
        return self._live

    @property
    def machine_status(self) -> Status:
        return self.machine.status

    def is_connected(self, session_id: uuid.UUID) -> bool:
        """Whether the session owns the machine (FR-6), also while that is not reachable."""
        return self.owner is not None and self.owner.id == session_id

    def machine_for(self, session_id: uuid.UUID) -> Machine:
        """The machine, for anything the session does on it. Raises `NotConnected`: the
        session does not own it, or it cannot be reached now."""
        if not self.is_connected(session_id) or self.machine.status != "up":
            raise NotConnected
        return self.machine

    def on_disconnect(self, closer: Closer) -> None:
        """`closer` is run whenever an owner loses the machine, over the link if that is up.
        By then nobody owns the machine, and nobody will before the closers are done."""
        self._closers.append(closer)

    def on_revoke(self, hook: Revoked) -> None:
        """`hook(session_id, participant_id)` is run whenever a participant may no longer type:
        withdrawn, removed, lapsed, or an admin whose sign-in no longer makes them one. By then
        `role` says so; it must not wait, and cut off what they have open before it returns.
        Also run for a removed participant who could not type. Not run when someone leaves."""
        self._revoke_hooks.append(hook)

    def _revoked(self, session_id: uuid.UUID, participant_id: uuid.UUID) -> None:
        for hook in self._revoke_hooks:
            try:
                hook(session_id, participant_id)
            except Exception as error:
                # The type only: a message could repeat what was typed.
                name = type(error).__name__
                logger.error("playground: a revocation hook failed (%s)", name)  # noqa: TRY400

    async def run_periodically(self, pool: asyncpg.Pool) -> None:
        """Runs `tick` until cancelled."""
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await self.tick(pool)
            except Exception as error:
                # The next one makes up for it. The type only: a message could hold anything.
                logger.error("playground: a check failed (%s)", type(error).__name__)  # noqa: TRY400

    async def tick(self, pool: asyncpg.Pool) -> None:
        """Ends what time ended: permissions (FR-7), sign-ins, the pages of who left and the
        terminals nobody is there for (FR-12); records what could not be before. Nothing waits
        for the database before every session was looked at."""
        for live in self._live.values():
            self._lapse(live)
            for participant_id in live.gone():
                self._end_pages(live.session_id, participant_id)
        terminals = self._terminals
        if terminals is not None and terminals.manager.terminals and terminals.live.idle():
            # Not waited for: it takes as long as the programs take to end.
            self._spawn(terminals.manager.close_all("idle"), "idle terminals could not be closed")
        while self._lapses:
            session_id, participant_id = self._lapses[0]
            async with pool.acquire() as conn:
                name = await _participant_name(conn, session_id, participant_id)
                if name is not None:  # None: removed or deleted meanwhile
                    await repo.add_event(
                        conn, session_id, "typing_lapsed", NOBODY, participant=name
                    )
            self._lapses.pop(0)
        await self._write_events(pool)

    def _lapse(self, live: LiveSession) -> None:
        self._lapses += [(live.session_id, pid) for pid in live.lapse()]

    async def allow(
        self, pool: asyncpg.Pool, live: LiveSession, by: Connection, participant_id: uuid.UUID
    ) -> None:
        """FR-3. Nobody may type before it is recorded. Does nothing if they may already."""
        self._lapse(live)
        async with pool.acquire() as conn, live.lock:
            async with conn.transaction():
                target = live.connections.get(participant_id)
                if target is None:
                    raise UnknownParticipant
                if live.role(participant_id) != "watcher":
                    return
                await _record(
                    conn, live.session_id, "typing_allowed", _actor(by), participant=target.name
                )
                if not live.may(by, "admin"):
                    raise Forbidden
                if participant_id not in live.connections:
                    raise UnknownParticipant
            live.access.allow(str(participant_id))
            live.role_changed(participant_id, "allowed")

    async def withdraw(
        self, pool: asyncpg.Pool, live: LiveSession, by: Connection, participant_id: uuid.UUID
    ) -> None:
        """FR-4: at once, then recorded. Also for a typist who is away, whose permission would
        outlive that. Does nothing to a watcher; an admin's role comes with the sign-in."""
        self._lapse(live)
        role = live.role(participant_id)
        if role == "admin" or (role == "watcher" and participant_id not in live.connections):
            raise UnknownParticipant
        if role == "watcher":
            return
        live.access.withdraw(str(participant_id))
        live.revoked(participant_id)
        live.role_changed(participant_id, "withdrawn")
        async with pool.acquire() as conn:
            name = await _participant_name(conn, live.session_id, participant_id)
            if name is not None:  # None: removed meanwhile, which says it all
                await _record(
                    conn, live.session_id, "typing_withdrawn", _actor(by), participant=name
                )

    async def remove(
        self,
        pool: asyncpg.Pool,
        live: LiveSession,
        by: Connection,
        participant_id: uuid.UUID,
        close_code: int,
    ) -> None:
        """FR-4: their input ends at once, their socket and token as soon as it is stored. Also
        for someone who just left. The link stays valid."""
        self._lapse(live)
        changed = live.role(participant_id) == "typist"
        if changed:
            live.access.withdraw(str(participant_id))
            live.revoked(participant_id)
        try:
            # Begun, so it is carried through even if `by` is no admin by now. In this order, as
            # `join` does: waiting for a connection with the lock in hand could wait forever.
            async with pool.acquire() as conn, live.lock:
                async with conn.transaction():
                    name = await _participant_name(conn, live.session_id, participant_id)
                    if name is None or not await repo.remove_participant(
                        conn, live.session_id, participant_id
                    ):
                        raise UnknownParticipant
                    await _record(
                        conn, live.session_id, "participant_removed", _actor(by), participant=name
                    )
                connection = live.connections.get(participant_id)
                if connection is not None:
                    live.discard(connection)
                live.forget(participant_id)
                live.access.remove(str(participant_id))
                live.revoked(participant_id)
                changed = True
                if connection is not None:
                    live.close_soon(connection, close_code)
        finally:
            if changed:
                live.presence()

    async def replace_invite(self, pool: asyncpg.Pool, invite: str, account: Account) -> str:
        """FR-4: the old link admits no newcomer from now on; everyone here stays."""
        async with pool.acquire() as conn:
            session, _ = await self._open(conn, invite)
            if not self._admin_present(session.id, account):
                raise Forbidden
            live = self.live(session.id)
            async with live.lock:
                if not self._admin_present(session.id, account):
                    raise Forbidden
                async with conn.transaction():
                    try:
                        new = await repo.replace_invite(conn, session.id)
                    except LookupError:  # deleted meanwhile
                        raise SessionDeleted from None
                    await _record(conn, session.id, "invite_replaced", account)
                live.broadcast({"type": "invite_replaced", "invite_id": new})
        return new

    async def owner_info(self, conn: asyncpg.Connection) -> dict[str, str | None] | None:
        """What owns the machine, for admins; None if nothing does."""
        owner = self.owner
        info = None if owner is None else await owner.info(conn)
        if owner is None or info is None:
            return None
        active = info.last_active_at
        return {
            "kind": owner.kind,
            "title": info.title,
            "invite_id": info.invite_id,
            "host_name": info.host_name,
            "last_active_at": None if active is None else active.isoformat(),
        }

    async def connect(
        self, pool: asyncpg.Pool, invite: str, account: Account, *, take_over: bool
    ) -> None:
        """FR-6: the session owns the machine from now on. Returns without waiting for the
        link."""

        async def check(conn: asyncpg.Connection) -> None:
            await self._open(conn, invite)
            if not self._admin_present(session.id, account):
                raise Forbidden

        async with pool.acquire() as conn:
            session, _ = await self._open(conn, invite)
        owner = Owner("playground", session.id, lambda conn: _session_info(conn, session.id))
        await self.claim(pool, owner, account, take_over=take_over, check=check)

    async def disconnect(self, pool: asyncpg.Pool, invite: str, account: Account) -> None:
        """FR-19. Does nothing if the session does not own the machine."""
        async with pool.acquire() as conn:
            session, _ = await self._open(conn, invite)
        if not self._admin_present(session.id, account):
            raise Forbidden
        async with self._owner_lock:
            if not self._admin_present(session.id, account):  # any more: a reset takes a while
                raise Forbidden
            if self.is_connected(session.id):
                await self._release(pool, account, None)

    async def claim(
        self,
        pool: asyncpg.Pool,
        owner: Owner,
        actor: Account,
        *,
        take_over: bool,
        check: Callable[[asyncpg.Connection], Awaitable[None]],
    ) -> None:
        """Makes `owner` the machine's only one. `check` raises unless it still may be, asked
        once nobody else can change the owner. Raises `MachineBusy`, unless `take_over`."""
        async with self._owner_lock:
            async with pool.acquire() as conn:
                await check(conn)
                if not self.config.configured:
                    raise NotConfigured
                if self.owner == owner:
                    return
                # An owner that is gone, about to be released, keeps nobody out.
                busy = None if take_over else await self.owner_info(conn)
                if busy is not None:
                    raise MachineBusy(busy)
            await self._release(pool, actor, "taken_over")
            async with pool.acquire() as conn:
                await _record(conn, owner.id, "connected", actor)
            self.owner = owner
            if owner.kind == "playground":
                self._terminals = self._new_terminals(pool, owner.id)
                live = self.live(owner.id)
                self._active(pool, live)
                self._pages = SessionPages(
                    live, self.ports, self.views, lambda: self._active(pool, live)
                )
            self.ports.start()
            await self.machine.connect()

    async def release(
        self,
        pool: asyncpg.Pool,
        owner_id: uuid.UUID,
        actor: Account | None,
        reason: str | None = None,
    ) -> None:
        """Closes everything the owner has open on the machine, then the link. Does nothing if
        it is not the owner. No actor: nobody's doing. Call it without a pooled connection in
        hand: closers may need one.
        """
        async with self._owner_lock:
            if self.is_connected(owner_id):
                await self._release(pool, actor, reason)

    def end_deleted(
        self,
        pool: asyncpg.Pool,
        session_id: uuid.UUID,
        by: Literal["host", "admin"],
        actor: Account,
    ) -> None:
        """Call it once a deletion (`app.deletion`) is committed: everyone is told and out at
        once, and the machine is given up in the background, since the caller may hold a pooled
        connection."""
        live = self._live.pop(session_id, None)
        if live is not None:
            self._end(live, CLOSE_DELETED, {"type": "session_deleted", "by": by})
        self._spawn(
            self.release(pool, session_id, actor, "deleted"),
            "the machine could not be released",
        )

    async def end_stale(self, pool: asyncpg.Pool, session_ids: list[uuid.UUID]) -> None:
        """Call it once they are marked stale (`stale`). Returns when everything is closed."""
        for session_id in session_ids:
            live = self._live.get(session_id)
            if live is not None:
                async with live.lock:  # with it, whoever is just joining is in, or never
                    self._end(live, CLOSE_STALE)
        for session_id in session_ids:
            await self.release(pool, session_id, None, "stale")

    def _end(self, live: LiveSession, code: int, last: dict | None = None) -> None:
        live.end(code, last)
        pages = self._pages_of(live.session_id)
        if pages is not None:
            pages.end_all()

    async def reset(self, pool: asyncpg.Pool, invite: str, account: Account) -> dict[str, int]:
        """FR-18: removes everything in Docker on the machine and restores the samples. Returns how
        much of what is left. Nobody else resets, connects or disconnects meanwhile, and no
        terminal or page opens. Nothing is touched before it is recorded who did it."""
        async with self._owner_lock:
            async with pool.acquire() as conn:
                session, _ = await self._open(conn, invite)
                async with conn.transaction():
                    await _record(conn, session.id, "reset", account)
                    if not self._admin_present(session.id, account):
                        raise Forbidden
                    terminals, pages = self.terminals(session.id), self.pages(session.id)
            terminals.paused = pages.paused = True
            terminals.ended_by = account
            try:
                pages.end_all()
                await terminals.manager.close_all("reset")
                with _machine_errors():
                    left = await self._remove_everything()
                    await self.samples.restore()
            finally:
                terminals.ended_by = None
                terminals.paused = pages.paused = False
        return left

    async def _remove_everything(self) -> dict[str, int]:
        result = await self.machine.run(_RESET, RESET_SECONDS)
        counts = _LEFT_RE.fullmatch(result.stdout)
        if result.exit_code != 0 or counts is None:
            raise MachineFailed
        return dict(zip(_LEFT, map(int, counts.groups()), strict=True))

    async def restore_samples(
        self, pool: asyncpg.Pool, invite: str, account: Account | None, rejoin: str
    ) -> None:
        """FR-17: a typist who is in the session, named as in `join`, puts the original samples in
        place of whatever is there."""
        async with pool.acquire() as conn:
            session, _ = await self._open(conn, invite)
            if account is not None:
                who = await repo.get_participant_by_account(conn, session.id, account.sub)
            else:
                who = await _by_token(conn, session.id, rejoin)

        def check() -> None:
            live = self.live(session.id)
            connection = None if who is None else live.connections.get(who.id)
            if connection is None or not live.may(connection, "typist"):
                raise Forbidden
            self.machine_for(session.id)

        check()
        with _machine_errors():
            await self.samples.restore(check)

    async def close(self) -> None:
        """The app ends; nobody disconnected anything."""
        async with self._owner_lock:
            await self._let_go(None)

    async def _release(self, pool: asyncpg.Pool, actor: Account | None, reason: str | None) -> None:
        owner = await self._let_go(actor)
        if owner is not None:
            detail = {} if reason is None else {"reason": reason}
            async with pool.acquire() as conn:
                await _record(conn, owner.id, "disconnected", actor, **detail)

    async def _let_go(self, actor: Account | None) -> Owner | None:
        """Returns who owned the machine. From the first step on, nobody does."""
        owner, self.owner = self.owner, None
        if self._terminals is not None:
            self._terminals.ended_by = actor
        try:
            if owner is not None:
                self._announce_machine()
                await asyncio.gather(*(_run_closer(closer, owner) for closer in self._closers))
        finally:
            await self.machine.close()
            await self.ports.stop()
            self._terminals = None
            self._pages = None
        return owner

    def _on_machine_status(self, status: Status) -> None:
        self._announce_machine()
        if status == "up":
            self._spawn(self.samples.ensure(), "the samples could not be put on the machine")
            self._spawn(self._read_ports(), "the published ports could not be read")

    async def _read_ports(self) -> None:
        """Right away, not only at the next poll."""
        await self.ports.current()

    def _ports_changed(self, ports: tuple[PublishedPort, ...]) -> None:
        if self.owner is not None and self._pages is not None:
            self._pages.live.broadcast({"type": "ports", "ports": _port_list(ports)})

    def _owner_present(self) -> bool:
        return self.owner is not None and self.present_count(self.owner.id) > 0

    def _end_pages(self, session_id: uuid.UUID, participant_id: uuid.UUID) -> None:
        pages = self._pages_of(session_id)
        if pages is not None:
            pages.end(participant_id)

    async def _close_pages(self, _: Owner) -> None:
        if self._pages is not None:
            self._pages.end_all()

    def _spawn(self, work: Coroutine[None, None, None], failure: str) -> None:
        async def run() -> None:
            try:
                await work
            except Exception as error:
                # The type only: a message could repeat what was typed.
                name = type(error).__name__
                logger.error("playground: %s (%s)", failure, name)  # noqa: TRY400

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _new_terminals(self, pool: asyncpg.Pool, session_id: uuid.UUID) -> SessionTerminals:
        def record(entry: _Entry) -> None:
            self._unrecorded.append(entry)
            # `tick` makes up for a failure.
            self._spawn(self._write_events(pool), "an event could not be recorded")

        live = self.live(session_id)
        terminals = SessionTerminals(
            live, self.machine, pool, record, lambda: self._active(pool, live)
        )
        for connection in terminals.live.connections.values():
            if connection.welcomed:
                terminals.attach(connection)
        return terminals

    def _active(self, pool: asyncpg.Pool, live: LiveSession) -> None:
        """Someone uses the machine, so the session does not become stale."""
        now, last = clock.now(), live.last_activity_touch
        if last is not None and now - last < ACTIVITY_TOUCH_INTERVAL:
            return
        live.last_activity_touch = now

        async def touch() -> None:
            async with pool.acquire() as conn:
                await repo.touch_activity(conn, live.session_id)

        self._spawn(touch(), "activity could not be stored")

    async def _write_events(self, pool: asyncpg.Pool) -> None:
        async with self._write_lock:
            while self._unrecorded:
                entry = self._unrecorded[0]
                async with pool.acquire() as conn:
                    await repo.add_event(
                        conn,
                        entry.session_id,
                        entry.kind,
                        entry.actor_name,
                        actor_account_id=entry.actor_account_id,
                        **entry.detail,
                    )
                self._unrecorded.pop(0)

    async def _close_terminals(self, _: Owner) -> None:
        terminals = self._terminals
        if terminals is not None:
            await terminals.manager.close_all("disconnected")
            await self._write_events(terminals.pool)

    def terminals(self, session_id: uuid.UUID) -> SessionTerminals:
        """Raises `NotConnected`, as `machine_for`."""
        self.machine_for(session_id)
        if self._terminals is None:
            raise NotConnected
        return self._terminals

    def terminal_list(self, session_id: uuid.UUID) -> list[dict]:
        terminals = self._terminals_of(session_id)
        return [] if terminals is None else terminals.listing()

    def pages(self, session_id: uuid.UUID) -> SessionPages:
        """Also while the machine cannot be reached. Raises `NotConnected`."""
        pages = self._pages_of(session_id)
        if pages is None or not self.is_connected(session_id):
            raise NotConnected
        return pages

    def page_list(self, session_id: uuid.UUID) -> list[dict]:
        pages = self._pages_of(session_id)
        return [] if pages is None else pages.listing()

    def port_list(self, session_id: uuid.UUID) -> list[dict]:
        pages = self._pages_of(session_id)
        return pages.ports() if pages is not None and self.is_connected(session_id) else []

    def _pages_of(self, session_id: uuid.UUID) -> SessionPages | None:
        pages = self._pages
        return pages if pages and pages.live.session_id == session_id else None

    def welcomed(self, live: LiveSession, connection: Connection) -> None:
        """Call it right after the welcome, with nothing awaited since the lists in it."""
        pages = self._pages_of(live.session_id)
        if pages is not None and live.is_current(connection):
            pages.attach(connection)
        terminals = self._terminals_of(live.session_id)
        if terminals is not None and live.is_current(connection):
            terminals.attach(connection)

    def _terminals_of(self, session_id: uuid.UUID) -> SessionTerminals | None:
        """Also while the machine cannot be reached."""
        terminals = self._terminals
        return terminals if terminals and terminals.live.session_id == session_id else None

    def _announce_machine(self) -> None:
        for live in self._live.values():
            live.broadcast(
                {
                    "type": "machine",
                    "machine": self.machine_status,
                    "connected": self.is_connected(live.session_id),
                }
            )

    def _admin_present(self, session_id: uuid.UUID, account: Account) -> bool:
        """Whether that account is in the session now, as an admin."""
        live = self._live.get(session_id)
        return live is not None and any(
            c.account_id == account.sub and live.may(c, "admin") for c in live.connections.values()
        )

    def present_count(self, session_id: uuid.UUID) -> int:
        """How many participants are connected to the session now."""
        live = self._live.get(session_id)
        return 0 if live is None else len(live.connections)

    def role(self, session_id: uuid.UUID, participant_id: uuid.UUID) -> Role:
        return self.live(session_id).role(participant_id)

    def terminal_snapshot(self, session_id: uuid.UUID, n: int) -> bytes | None:
        terminals = self._terminals_of(session_id)
        return None if terminals is None else terminals.manager.snapshot(n)

    async def create_session(
        self, conn: asyncpg.Connection, account_id: str, name: str
    ) -> PlaygroundSession:
        """FR-1, FR-21: session, invite and event are stored together or not at all. Works
        without the machine (FR-20)."""
        async with conn.transaction():
            session = await repo.create_session(conn, account_id, name)
            await repo.add_event(
                conn, session.id, "session_created", name, actor_account_id=account_id
            )
        return session

    async def read_session(self, conn: asyncpg.Connection, invite: str) -> PlaygroundSession:
        """By any invite the session ever had; a retired one only refuses newcomers (FR-4)."""
        lookup = await repo.get_session_by_invite(conn, invite)
        if lookup is None:
            raise SessionNotFound
        return lookup.session

    async def read_chat_session(
        self, conn: asyncpg.Connection, invite: str, account: Account | None, rejoin: str
    ) -> PlaygroundSession:
        """As `read_session`, but a retired invite shows the chat only to participants and
        admins: to anyone else the link is closed (FR-4)."""
        lookup = await repo.get_session_by_invite(conn, invite)
        if lookup is None:
            raise SessionNotFound
        session = lookup.session
        if not lookup.retired or (account is not None and account.admin_until is not None):
            return session
        if await _known(conn, session.id, account, rejoin):
            return session
        raise SessionNotFound

    async def join(
        self,
        conn: asyncpg.Connection,
        invite: str,
        websocket: SocketLike,
        *,
        account: Account | None,
        name: str,
        rejoin: str,
    ) -> Joined:
        """FR-2, FR-4. Signed in, the account's one participant (name and token are ignored,
        spec 012); signed out, the token's participant, else a new one under a valid name.
        A retired invite only lets in who already is one. The caller welcomes the connection,
        runs its sender and calls `leave`."""
        session, _ = await self._open(conn, invite)
        live = self.live(session.id)
        async with live.lock:
            session, retired = await self._open(conn, invite)
            by_token = await _by_token(conn, session.id, rejoin)
            if account is not None:
                known = await repo.get_participant_by_account(conn, session.id, account.sub)
            else:
                known = by_token
            if retired and known is None and by_token is None:
                raise SessionNotFound
            older = None if known is None else live.connections.get(known.id)
            if older is None and len(live.connections) >= MAX_PARTICIPANTS:
                raise SessionFull
            color = older.color if older is not None else _free_color(live, known)
            async with conn.transaction():
                participant, token = await _seat(
                    conn, session.id, account, known, name, rejoin, color
                )
                await repo.touch_activity(conn, session.id)
            connection = Connection(
                websocket=websocket,
                participant_id=participant.id,
                name=participant.name,
                color=color,
                signed_in=participant.signed_in,
                account_id=None if account is None else account.sub,
                admin_until=None if account is None else account.admin_until,
                outbox=ClientOutbox(lambda n: self.terminal_snapshot(session.id, n)),
            )
            replaced = live.add(connection)
        return Joined(live, connection, session, token, replaced)

    def leave(self, live: LiveSession, connection: Connection) -> None:
        """Only the participant's current socket leaves: a replaced one changes nothing."""
        terminals = self._terminals_of(live.session_id)
        if terminals is not None:
            terminals.detach(connection)
        if live.discard(connection):
            live.presence()

    async def _open(self, conn: asyncpg.Connection, invite: str) -> tuple[PlaygroundSession, bool]:
        lookup = await repo.get_session_by_invite(conn, invite)
        if lookup is None:
            if await deletion_repo.is_tombstoned(conn, "playground", invite):
                raise SessionDeleted
            raise SessionNotFound
        if lookup.session.stale_at is not None:
            raise SessionStale
        return lookup.session, lookup.retired

    async def list_sessions(self, conn: asyncpg.Connection) -> list[SessionSummary]:
        return [
            SessionSummary(
                session=session,
                participants=self.present_count(session.id),
                connected=self.is_connected(session.id),
            )
            for session in await repo.list_sessions(conn)
        ]


@contextlib.contextmanager
def _machine_errors() -> Iterator[None]:
    try:
        yield
    except MachineDown:
        raise NotConnected from None
    except (UploadFailed, TimeoutError):
        raise MachineFailed from None


async def _run_closer(closer: Closer, owner: Owner) -> None:
    try:
        async with asyncio.timeout(CLOSER_SECONDS):
            await closer(owner)
    except Exception as error:
        # The type only: a message could repeat what was typed.
        logger.error("playground: a closer failed (%s)", type(error).__name__)  # noqa: TRY400


def _actor(connection: Connection) -> Account:
    """An admin's connection, so there is an account."""
    return Account(connection.account_id or "", connection.name, connection.admin_until)


async def _participant_name(
    conn: asyncpg.Connection, session_id: uuid.UUID, participant_id: uuid.UUID
) -> str | None:
    """None: never joined this session, or removed."""
    joined = await repo.list_participants(conn, session_id)
    return next((p.name for p in joined if p.id == participant_id), None)


async def _record(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    kind: str,
    actor: Account | None,
    **detail: str,
) -> None:
    name, account_id = (NOBODY, None) if actor is None else (actor.name, actor.sub)
    await repo.add_event(conn, session_id, kind, name, actor_account_id=account_id, **detail)


async def _session_info(conn: asyncpg.Connection, session_id: uuid.UUID) -> OwnerInfo | None:
    session = await repo.get_session(conn, session_id)
    if session is None:
        return None
    return OwnerInfo(session.title, session.invite_id, session.host_name, session.last_active_at)


async def _by_token(
    conn: asyncpg.Connection, session_id: uuid.UUID, rejoin: str
) -> Participant | None:
    return await repo.get_participant_by_token(conn, session_id, rejoin) if rejoin else None


async def _known(
    conn: asyncpg.Connection, session_id: uuid.UUID, account: Account | None, rejoin: str
) -> bool:
    """Whether the account or the token is a participant's who has not been removed."""
    if (
        account is not None
        and await repo.get_participant_by_account(conn, session_id, account.sub) is not None
    ):
        return True
    return await _by_token(conn, session_id, rejoin) is not None


def _free_color(live: LiveSession, known: Participant | None) -> int:
    """The participant's own colour, or the lowest nobody connected has."""
    used = {c.color for c in live.connections.values()}
    if known is not None and known.color not in used:
        return known.color
    return next(i for i in range(MAX_PARTICIPANTS) if i not in used)


async def _seat(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    account: Account | None,
    known: Participant | None,
    name: str,
    rejoin: str,
    color: int,
) -> tuple[Participant, str]:
    """The joining participant and their rejoin token."""
    if account is None and known is not None:
        await repo.set_color(conn, known.id, color)
        return known, rejoin
    token = secrets.token_urlsafe(32)
    if account is not None:
        participant, _ = await repo.join_as_account(
            conn, session_id, account.sub, account.name[:MAX_NAME], token, color=color
        )
    else:
        clean = valid_name(name)
        if clean is None or "\0" in clean:  # NUL cannot be stored
            raise BadName
        participant = await repo.add_participant(conn, session_id, clean, token, color=color)
    return participant, token
