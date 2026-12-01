"""The terminals of the connected session (spec 023 plan, "Terminals"; FR-8, FR-11, NFR-6): what
each remembers and what each client still has to get.

Nothing here waits for a client: output is offered to every `ClientOutbox` without
blocking, and one that is too far behind loses terminal bytes and gets a snapshot later.
"""

import asyncio
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from app.playground.machine import Machine, MachineDown, PtyChannel

MAX_TERMINALS = 4
DEFAULT_COLS = 80
DEFAULT_ROWS = 24
# How long a program sees another size after a snapshot: shorter, and it finds its size unchanged.
NUDGE_SECONDS = 0.1
# For the end of the output after a hangup; a hung machine never sends it.
LAST_OUTPUT_SECONDS = 0.5

_SHELL = 'cd ~/samples 2>/dev/null; exec "$SHELL" -l'

RING_BYTES = 256 * 1024
CLIENT_LIMIT_BYTES = 1024 * 1024
FLUSH_SECONDS = 0.016

KIND_OUTPUT = 0
KIND_SNAPSHOT = 1
TERMINAL_RESET = b"\x1bc"

# A sequence cut off by wrapping has ended within this many bytes.
_CUT_SEQUENCE_BYTES = 4096


def frame(kind: int, n: int, data: bytes) -> bytes:
    """Binary message: kind, terminal number, raw bytes."""
    return bytes((kind, n)) + data


class RingBuffer:
    """The last `RING_BYTES` of a terminal's output."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._wrapped = False

    def __len__(self) -> int:
        return len(self._data)

    def append(self, data: bytes) -> None:
        self._data += data
        excess = len(self._data) - RING_BYTES
        if excess > 0:
            del self._data[:excess]
            self._wrapped = True

    def snapshot(self) -> bytes:
        start = self._safe_start() if self._wrapped else 0
        return TERMINAL_RESET + bytes(self._data[start:])

    def _safe_start(self) -> int:
        """Where a wrapped buffer can be read from: not inside a character or sequence."""
        newline = self._data.find(b"\n")
        if newline >= 0:
            return newline + 1
        # No newline (a progress line, a full-screen program): a carriage return is as good,
        # an escape byte always begins anew, and past the margin only a character can be cut.
        margin = _CUT_SEQUENCE_BYTES
        while margin < len(self._data) and self._data[margin] & 0xC0 == 0x80:
            margin += 1
        starts = [margin]
        if (cr := self._data.find(b"\r")) >= 0:
            starts.append(cr + 1)
        if (escape := self._data.find(b"\x1b")) >= 0:
            starts.append(escape)
        return min(starts)


class ClientOutbox:
    """What one client still has to be sent: `next()` feeds its socket's only sender."""

    def __init__(self, snapshot: Callable[[int], bytes | None]) -> None:
        """`snapshot(n)` is the terminal's current snapshot, None if it is gone."""
        self._snapshot = snapshot
        self._queue: deque[tuple[str | bytes, int]] = deque()
        self._queued = 0
        self._sending = 0  # the item handed out last, until the next one is asked for
        self._stale: set[int] = set()
        self._wake = asyncio.Event()

    @property
    def size(self) -> int:
        return self._queued + self._sending

    @property
    def pending(self) -> bool:
        return bool(self._queue or self._stale)

    def send_text(self, message: str) -> None:
        """Queue a control message; never dropped."""
        self._put(message, len(message.encode()))

    def offer(self, n: int, output: bytes) -> None:
        """Queue an output frame of terminal `n`, or drop it and owe a snapshot."""
        if n in self._stale:
            return
        if self.size + len(output) > CLIENT_LIMIT_BYTES:
            self.need_snapshot(n)
        else:
            self._put(output, len(output))

    def need_snapshot(self, n: int) -> None:
        """Send a snapshot of `n` once drained, and no live bytes of it before that."""
        self._stale.add(n)
        self._wake.set()

    async def next(self) -> str | bytes:
        """The next item to send; asking again says the previous one is sent."""
        self._sending = 0
        while True:
            if self._queue:
                item, self._sending = self._queue.popleft()
                self._queued -= self._sending
                return item
            while self._stale:
                n = min(self._stale)
                self._stale.remove(n)
                snapshot = self._snapshot(n)
                if snapshot is not None:
                    item = frame(KIND_SNAPSHOT, n, snapshot)
                    self._sending = len(item)
                    return item
            self._wake.clear()
            await self._wake.wait()

    def _put(self, item: str | bytes, size: int) -> None:
        self._queue.append((item, size))
        self._queued += size
        self._wake.set()


class TerminalOutput:
    """One terminal's output: coalesced, remembered and fanned out in the same step, so a
    snapshot is exactly what has gone out live so far."""

    def __init__(self, n: int, clock: Callable[[], float]) -> None:
        """`clock` is monotonic, in seconds."""
        self._n = n
        self._clock = clock
        self._ring = RingBuffer()
        self._unflushed = bytearray()
        self._next_flush = clock()

    def write(self, data: bytes) -> None:
        self._unflushed += data

    def wait(self) -> float | None:
        """Seconds until `flush` may run; None when there is nothing to flush."""
        if not self._unflushed:
            return None
        return max(0.0, self._next_flush - self._clock())

    def flush(self, clients: Iterable[ClientOutbox]) -> bool:
        """Send what has been written to every client, unless it is too early or empty."""
        if self.wait() != 0:
            return False
        data = bytes(self._unflushed)
        self._unflushed.clear()
        self._next_flush = self._clock() + FLUSH_SECONDS
        self._ring.append(data)
        output = frame(KIND_OUTPUT, self._n, data)
        for client in clients:
            client.offer(self._n, output)
        return True

    def snapshot(self) -> bytes:
        return self._ring.snapshot()


class TerminalLimit(Exception):
    """All `MAX_TERMINALS` terminals are open."""


@dataclass(eq=False)
class Terminal:
    """Read by callers, changed only by the manager."""

    n: int
    name: str
    cols: int
    rows: int
    pty: PtyChannel = field(repr=False)
    output: TerminalOutput = field(repr=False)
    reader: asyncio.Task[None] = field(init=False, repr=False)
    # Set once it is being closed.
    reason: str | None = None
    closer: asyncio.Task[None] | None = field(default=None, repr=False)
    nudge: asyncio.TimerHandle | None = field(default=None, repr=False)


class TerminalManager:
    """Who may do what, and the limits of names, sizes and input, are the caller's."""

    def __init__(
        self,
        machine: Machine,
        *,
        on_opened: Callable[[int, str], None],
        on_closed: Callable[[int, str], None],
        on_size: Callable[[int, int, int], None],
    ) -> None:
        """The callbacks run on the event loop and must not block: `on_opened(n, name)` before
        the terminal's first output, `on_closed(n, reason)` after its last, with the reason
        given to `close`, "exited" or "link_lost", and `on_size(n, cols, rows)`."""
        self._machine = machine
        self._on_opened = on_opened
        self._on_closed = on_closed
        self._on_size = on_size
        self._terminals: dict[int, Terminal] = {}
        self._opening: set[int] = set()
        self._closed_all = 0
        self._clients: set[ClientOutbox] = set()

    @property
    def terminals(self) -> list[Terminal]:
        return [self._terminals[n] for n in sorted(self._terminals)]

    def add(self, client: ClientOutbox) -> None:
        """Live output from now on, after a snapshot of each terminal."""
        self._clients.add(client)
        for n in self._terminals:
            client.need_snapshot(n)

    def remove(self, client: ClientOutbox) -> None:
        self._clients.discard(client)

    def snapshot(self, n: int) -> bytes | None:
        """For `ClientOutbox`. Makes a full-screen program redraw afterwards."""
        terminal = self._terminals.get(n)
        if terminal is None:
            return None
        if terminal.nudge is None and terminal.closer is None:
            terminal.pty.resize(terminal.cols, terminal.rows - 1)
            loop = asyncio.get_running_loop()
            terminal.nudge = loop.call_later(NUDGE_SECONDS, self._restore_size, terminal)
        return terminal.output.snapshot()

    async def open(self) -> int:
        """Raises `TerminalLimit` or `MachineDown`. It goes on if the caller is cancelled."""
        taken = self._terminals.keys() | self._opening
        free = [n for n in range(1, MAX_TERMINALS + 1) if n not in taken]
        if not free:
            raise TerminalLimit
        n = free[0]
        self._opening.add(n)
        return await asyncio.shield(asyncio.create_task(self._open(n, self._closed_all)))

    def write(self, n: int, data: bytes) -> bool:
        """False if there is no such terminal."""
        terminal = self._usable(n)
        if terminal is None:
            return False
        terminal.pty.write(data)
        return True

    def resize(self, n: int, cols: int, rows: int) -> bool:
        """False if there is no such terminal."""
        terminal = self._usable(n)
        if terminal is None:
            return False
        if (cols, rows) != (terminal.cols, terminal.rows):
            terminal.cols, terminal.rows = cols, rows
            terminal.pty.resize(cols, rows)
            self._on_size(n, cols, rows)
        return True

    def rename(self, n: int, name: str) -> bool:
        """False if there is no such terminal."""
        terminal = self._usable(n)
        if terminal is None:
            return False
        terminal.name = name
        return True

    async def close(self, n: int, reason: str) -> None:
        """Takes no more input at once; returns when the program has ended and everybody
        knows. Does nothing if there is no such terminal."""
        terminal = self._terminals.get(n)
        if terminal is None:
            return
        if terminal.closer is None:
            terminal.reason = reason
            terminal.closer = asyncio.create_task(self._end(terminal))
        await asyncio.shield(terminal.closer)

    async def close_all(self, reason: str) -> None:
        """Also ends those just being opened."""
        self._closed_all += 1
        await asyncio.gather(*(self.close(n, reason) for n in list(self._terminals)))

    def _usable(self, n: int) -> Terminal | None:
        terminal = self._terminals.get(n)
        return terminal if terminal is not None and terminal.closer is None else None

    async def _open(self, n: int, closed_all: int) -> int:
        try:
            pty = await self._machine.pty(DEFAULT_COLS, DEFAULT_ROWS, _SHELL)
            if closed_all != self._closed_all:
                await pty.hangup()
                raise MachineDown("closed while opening")
        finally:
            self._opening.discard(n)
        output = TerminalOutput(n, time.monotonic)
        terminal = Terminal(n, f"Terminal {n}", DEFAULT_COLS, DEFAULT_ROWS, pty, output)
        self._terminals[n] = terminal
        terminal.reader = asyncio.create_task(self._read(terminal))
        self._on_opened(n, terminal.name)
        self._on_size(n, terminal.cols, terminal.rows)
        return n

    async def _end(self, terminal: Terminal) -> None:
        await terminal.pty.hangup()
        await asyncio.wait([terminal.reader], timeout=LAST_OUTPUT_SECONDS)
        terminal.reader.cancel()
        await asyncio.wait([terminal.reader])

    async def _read(self, terminal: Terminal) -> None:
        """Waiting before the next read leaves the rest on the machine, so that a flood is
        slowed down there and an interrupt shows soon."""
        reason = "exited"
        try:
            while data := await terminal.pty.read():
                terminal.output.write(data)
                # A loop, since a timer may fire a little early.
                while not terminal.output.flush(self._clients):  # noqa: ASYNC110
                    await asyncio.sleep(terminal.output.wait() or 0)
        except MachineDown:
            reason = "link_lost"
        finally:
            if terminal.nudge is not None:
                terminal.nudge.cancel()
            del self._terminals[terminal.n]
            self._on_closed(terminal.n, terminal.reason or reason)

    def _restore_size(self, terminal: Terminal) -> None:
        terminal.nudge = None
        terminal.pty.resize(terminal.cols, terminal.rows)
