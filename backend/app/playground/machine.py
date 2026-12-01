"""The link to the playground machine (spec 023 plan, "Machine connection"; FR-19, FR-20, NFR-4).

One SSH connection carries everything. While an admin wants it, a lost link is retried; every
channel of a lost link ends with it. What comes back from the machine is untrusted: whoever
types there can change what any command prints.
"""

import asyncio
import contextlib
import functools
import itertools
import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import asyncssh

from app.playground.config import PlaygroundConfig
from app.playground.relay import relay

logger = logging.getLogger(__name__)

Status = Literal["down", "connecting", "up"]

# The last one repeats.
RETRY_SECONDS = (2, 5, 10, 30)
CONNECT_SECONDS = 15
KEEPALIVE_SECONDS = 10
KEEPALIVE_MISSES = 3
# Per stream of one `run`.
OUTPUT_LIMIT_BYTES = 1024 * 1024
_READ_BYTES = 64 * 1024
# How far a terminal's output may be ahead of its reader, so that an interrupt shows soon.
_PTY_WINDOW_BYTES = 256 * 1024
# More than a terminal's channel can hold, which is twice its window.
_PTY_HELD_BYTES = 4 * _PTY_WINDOW_BYTES
# Input a terminal's program has not taken; more is thrown away.
INPUT_LIMIT_BYTES = 1024 * 1024
HANGUP_SECONDS = 0.5
UPLOAD_SECONDS = 60


class NotConfigured(Exception):
    """The machine's settings are missing or malformed."""


class MachineDown(Exception):
    """There is no link, it dropped, or the machine refused a channel on it."""


class UploadFailed(Exception):
    """A tree could not be written, or not completely."""


@dataclass(frozen=True)
class Result:
    # Negative: ended by that signal.
    exit_code: int
    stdout: str
    stderr: str
    # Either output was longer than `OUTPUT_LIMIT_BYTES`; the rest was thrown away.
    truncated: bool


class PtyChannel:
    """A program in a terminal of the machine. Has one reader."""

    def __init__(
        self,
        conn: asyncssh.SSHClientConnection,
        process: asyncssh.SSHClientProcess[bytes],
    ) -> None:
        self._conn = conn
        self._process = process
        self._unread = b""

    async def read(self) -> bytes:
        """The next at most 64 KB; empty once the program ended or was hung up.

        Raises `MachineDown` if the link ended.
        """
        if not self._unread:
            # All there is, or asyncssh lets the machine get further ahead with every read: on
            # resuming, it grants a full window however much it still holds.
            try:
                self._unread = await self._process.stdout.read(_PTY_HELD_BYTES)
            except (asyncssh.Error, OSError) as error:
                raise MachineDown(type(error).__name__) from None
            if not self._unread:
                if self._conn.is_closed():
                    raise MachineDown("the link dropped")
                self._process.channel.abort()
        data, self._unread = self._unread[:_READ_BYTES], self._unread[_READ_BYTES:]
        return data

    @property
    def unsent(self) -> int:
        """Bytes of input waiting here because the program takes none."""
        return self._process.channel.get_write_buffer_size()

    def write(self, data: bytes) -> None:
        """Never waits. Input of an ended terminal, or above the limit, is dropped."""
        if self.unsent + len(data) <= INPUT_LIMIT_BYTES:
            with contextlib.suppress(OSError):
                self._process.stdin.write(data)

    def resize(self, cols: int, rows: int) -> None:
        with contextlib.suppress(OSError):
            self._process.change_terminal_size(cols, rows)

    async def hangup(self) -> None:
        """Ends the program: a hangup first, then by force. A program that outlived its
        channel would keep one of the sessions sshd allows for each link."""
        channel = self._process.channel
        with contextlib.suppress(OSError):
            channel.send_signal("HUP")
        try:
            async with asyncio.timeout(HANGUP_SECONDS):
                await channel.wait_closed()
        except TimeoutError:
            pass
        finally:
            with contextlib.suppress(OSError):
                channel.send_signal("KILL")
            channel.abort()


class Machine:
    def __init__(
        self,
        config: PlaygroundConfig,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._config = config
        self._sleep = sleep
        self._status: Status = "down"
        self._listeners: list[Callable[[Status], None]] = []
        # Set while the link is wanted.
        self._task: asyncio.Task[None] | None = None
        self._conn: asyncssh.SSHClientConnection | None = None
        # The forwards of this link: their sockets, in a directory of their own.
        self._forwards: dict[Path, asyncio.Server] = {}
        self._socket_dir: Path | None = None
        self._socket_numbers = itertools.count(1)

    @property
    def status(self) -> Status:
        return self._status

    def on_status(self, listener: Callable[[Status], None]) -> None:
        """`listener` is called on every change, on the event loop; it must not block."""
        self._listeners.append(listener)

    async def connect(self) -> None:
        """Wants the link from now on; returns without waiting for it."""
        if not self._config.configured:
            raise NotConfigured
        if self._task is None:
            self._task = asyncio.create_task(self._keep_connected())
            self._set_status("connecting")

    async def close(self) -> None:
        """Ends the link and the retries. The status is down before this first waits."""
        task, self._task = self._task, None
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
        if task is not None:
            task.cancel()
        self._end_forwards()
        self._set_status("down")
        if task is not None:
            await asyncio.wait([task])
        if conn is not None:
            await conn.wait_closed()

    async def run(self, script: str, timeout: float) -> Result:  # noqa: ASYNC109
        """Runs a fixed shell script, given on stdin, so its commands must not read stdin.

        Raises `TimeoutError` (the script and its children are killed) or `MachineDown`.
        """
        async with asyncio.timeout(timeout), self._link() as conn:
            process = await conn.create_process("sh -s", input=script.encode(), encoding=None)
            try:
                (stdout, more_out), (stderr, more_err) = await asyncio.gather(
                    _read_bounded(process.stdout), _read_bounded(process.stderr)
                )
                await process.wait_closed()
            finally:
                if process.returncode is None:
                    # sshd kills the script's whole process group.
                    with contextlib.suppress(OSError):
                        process.kill()
                process.close()
            if process.returncode is None:
                raise MachineDown("the link dropped")
            return Result(
                process.returncode,
                stdout.decode(errors="replace"),
                stderr.decode(errors="replace"),
                more_out or more_err,
            )

    async def pty(self, cols: int, rows: int, command: str | None = None) -> PtyChannel:
        """Opens a terminal with a login shell, or with a fixed `command` in its place."""
        async with self._link() as conn:
            process = await conn.create_process(
                command,
                term_type="xterm-256color",
                term_size=(cols, rows),
                encoding=None,
                window=_PTY_WINDOW_BYTES,
            )
            return PtyChannel(conn, process)

    async def put_tree(self, local: Path, remote: str) -> None:
        """Uploads the directory `local` as `remote`, which must not exist yet (relative: to
        the home directory), with permissions and times.

        Raises `UploadFailed`, `TimeoutError` (both may leave a part) or `MachineDown`.
        """
        async with asyncio.timeout(UPLOAD_SECONDS), self._link() as conn:
            sftp = await conn.start_sftp_client()
            try:
                # `put` alone would upload into a directory that exists.
                await sftp.mkdir(remote)
                sources = await asyncio.to_thread(lambda: list(local.iterdir()))
                await sftp.put(sources, remote, preserve=True, recurse=True)
            except (asyncssh.SFTPError, OSError) as error:
                if conn.is_closed():
                    raise
                raise UploadFailed(type(error).__name__) from None
            finally:
                sftp.exit()
                # A server stuck in a file operation does not answer.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(1):
                        await sftp.wait_closed()

    async def forward(self, host: str, port: int) -> Path:
        """A unix socket whose connections reach `host`:`port` as seen from the machine.

        Whether anything listens there shows on use. It ends with the link.
        """
        async with self._link() as conn:
            if self._socket_dir is None:
                # Not the default directory: a socket's path is limited to 104 bytes on macOS.
                self._socket_dir = Path(tempfile.mkdtemp(prefix="playground-", dir="/tmp"))  # noqa: S108
            socket = self._socket_dir / f"{next(self._socket_numbers)}.sock"
            listener = await asyncio.start_unix_server(
                functools.partial(relay, conn, host, port), socket
            )
            if self._conn is not conn:
                listener.close()
                socket.unlink(missing_ok=True)
                raise MachineDown("the link dropped")
            self._forwards[socket] = listener
            return socket

    def close_forward(self, socket: Path) -> None:
        """Ends new connections to `socket`; does nothing if it is gone already."""
        listener = self._forwards.pop(socket, None)
        if listener is not None:
            listener.close()
            socket.unlink(missing_ok=True)

    @contextlib.asynccontextmanager
    async def _link(self) -> AsyncIterator[asyncssh.SSHClientConnection]:
        """The live connection; whatever it fails with becomes `MachineDown`."""
        conn = self._conn
        if conn is None:
            raise MachineDown("not connected")
        try:
            yield conn
        except (asyncssh.Error, OSError) as error:
            raise MachineDown(type(error).__name__) from None
        finally:
            if conn.is_closed():
                self._lost(conn)

    async def _keep_connected(self) -> None:
        failures = 0
        while True:
            try:
                conn = await self._open()
            except Exception as error:
                # The type only: a library's message is not checked for what it repeats.
                # Once per outage, which can last for days.
                if failures == 0:
                    logger.warning("playground machine: no link (%s)", type(error).__name__)
                self._set_status("down")
            else:
                failures = 0
                self._conn = conn
                self._set_status("up")
                await conn.wait_closed()
                self._lost(conn)
            await self._sleep(RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)])
            failures += 1
            self._set_status("connecting")

    async def _open(self) -> asyncssh.SSHClientConnection:
        config = self._config
        host_key = asyncssh.import_public_key(config.host_key)
        async with asyncio.timeout(CONNECT_SECONDS):
            return await asyncssh.connect(
                config.host,
                config.port,
                username=config.user,
                # Only the configured keys count: no files, agent, certificates or passwords.
                config=None,
                client_keys=[asyncssh.import_private_key(config.key)],
                client_certs=[],
                known_hosts=([host_key], [], []),
                x509_trusted_certs=None,
                agent_path=None,
                agent_forwarding=False,
                x11_forwarding=False,
                preferred_auth="publickey",
                keepalive_interval=KEEPALIVE_SECONDS,
                keepalive_count_max=KEEPALIVE_MISSES,
            )

    def _lost(self, conn: asyncssh.SSHClientConnection) -> None:
        if self._conn is conn:
            self._conn = None
            self._end_forwards()
            self._set_status("down")

    def _end_forwards(self) -> None:
        for socket in list(self._forwards):
            self.close_forward(socket)
        directory, self._socket_dir = self._socket_dir, None
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)

    def _set_status(self, status: Status) -> None:
        if status == self._status:
            return
        self._status = status
        for listener in self._listeners:
            try:
                listener(status)
            except Exception:
                logger.exception("playground machine: a status listener failed")


async def _read_bounded(stream: asyncssh.SSHReader[bytes]) -> tuple[bytes, bool]:
    """Reads to the end, so that the exit code arrives, and keeps the start."""
    kept = bytearray()
    truncated = False
    while data := await stream.read(_READ_BYTES):
        room = OUTPUT_LIMIT_BYTES - len(kept)
        truncated |= len(data) > room
        kept += data[:room]
    return bytes(kept), truncated
