"""One connection of a forward (spec 023 plan, "Published ports"): a local client's, carried
over the link to an address of the machine.

asyncssh's own forwarding holds without bound what a slow client has not taken yet.
"""

import asyncio
import contextlib
import os
import socket

import asyncssh

_WINDOW_BYTES = 256 * 1024
# More than a channel can hold, which is twice its window.
_HELD_BYTES = 4 * _WINDOW_BYTES
_READ_BYTES = 64 * 1024
GONE_CHECK_SECONDS = 5


async def relay(
    conn: asyncssh.SSHClientConnection,
    host: str,
    port: int,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Returns, with both connections ended, once both directions are done or either end is
    gone. Each direction ends on its own before that (half-close)."""
    try:
        remote_reader, remote_writer = await conn.open_connection(host, port, window=_WINDOW_BYTES)
    except (asyncssh.Error, OSError):
        writer.transport.abort()
        return
    up = asyncio.create_task(_up(reader, remote_writer))
    down = asyncio.create_task(_down(remote_reader, writer))
    closed = asyncio.create_task(remote_writer.wait_closed())
    complete = False
    try:
        while not complete:
            waiting = [task for task in (up, down, closed) if not task.done()]
            done, _ = await asyncio.wait(
                waiting, timeout=GONE_CHECK_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
            if any(task.exception() for task in done) or (not done and _gone(writer)):
                break
            # What the server still sent is in `down`; nobody takes more from `up`.
            complete = down.done() and (up.done() or closed.done())
    finally:
        for task in (up, down, closed):
            task.cancel()
        if complete:
            remote_writer.close()
            writer.close()
        else:
            remote_writer.channel.abort()
            writer.transport.abort()
        await asyncio.gather(up, down, closed, return_exceptions=True)


async def _up(reader: asyncio.StreamReader, remote: asyncssh.SSHWriter[bytes]) -> None:
    while data := await reader.read(_READ_BYTES):
        try:
            remote.write(data)
            await remote.drain()
        except (asyncssh.Error, OSError):
            return  # the server is gone; it may have answered before
    remote.write_eof()


async def _down(remote: asyncssh.SSHReader[bytes], writer: asyncio.StreamWriter) -> None:
    # All there is, or asyncssh lets the server get further ahead with every read: on resuming,
    # it grants a full window however much it still holds.
    while data := await remote.read(_HELD_BYTES):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


def _gone(writer: asyncio.StreamWriter) -> bool:
    """Whether the client closed its end, rather than only said that it sends no more.

    Nothing else tells while the server neither sends nor takes anything.
    """
    if writer.is_closing():
        return True
    # A copy: asyncio does not let its own socket be used.
    fd = os.dup(writer.get_extra_info("socket").fileno())
    with contextlib.closing(socket.socket(fileno=fd)) as local:
        try:
            local.send(b"")
        except BlockingIOError:
            return False
        except OSError:
            return True
    return False
