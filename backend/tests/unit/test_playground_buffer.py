"""Spec 023 task 5: terminal output buffer and per-client limit (AC-11, AC-30)."""

import asyncio

import pytest

from app.playground.terminals import (
    CLIENT_LIMIT_BYTES,
    FLUSH_SECONDS,
    KIND_OUTPUT,
    KIND_SNAPSHOT,
    RING_BYTES,
    TERMINAL_RESET,
    ClientOutbox,
    RingBuffer,
    TerminalOutput,
    frame,
)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


class Stage:
    """Terminals 1 and 2 wired to outboxes as the manager does it."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.terminals = {n: TerminalOutput(n, self.clock) for n in (1, 2)}
        self.clients: list[ClientOutbox] = []

    def join(self) -> ClientOutbox:
        client = ClientOutbox(self.snapshot)
        self.clients.append(client)
        return client

    def snapshot(self, n: int) -> bytes | None:
        terminal = self.terminals.get(n)
        return terminal.snapshot() if terminal else None

    def output(self, n: int, data: bytes) -> None:
        self.clock.t += FLUSH_SECONDS
        self.terminals[n].write(data)
        assert self.terminals[n].flush(self.clients)


async def drain(client: ClientOutbox) -> list[str | bytes]:
    items = []
    while client.pending:
        items.append(await asyncio.wait_for(client.next(), 1))
    return items


def wrapped(data: bytes) -> RingBuffer:
    """A full buffer holding exactly `data`, older bytes dropped."""
    assert len(data) == RING_BYTES
    ring = RingBuffer()
    ring.append(b"old")
    ring.append(data)
    return ring


def test_limits_match_the_plan() -> None:
    assert RING_BYTES == 256 * 1024
    assert CLIENT_LIMIT_BYTES == 1024 * 1024
    assert FLUSH_SECONDS == 0.016
    assert TERMINAL_RESET == b"\x1bc"


def test_ac30_frame_layout_is_kind_terminal_bytes() -> None:
    assert frame(KIND_OUTPUT, 3, b"\xffhi") == b"\x00\x03\xffhi"
    assert frame(KIND_SNAPSHOT, 4, b"") == b"\x01\x04"


# --- snapshots (AC-11) -----------------------------------------------------------------


def test_ac11_snapshot_before_wrapping_is_everything() -> None:
    ring = RingBuffer()
    assert ring.snapshot() == TERMINAL_RESET
    ring.append(b"one\r\n")
    ring.append("zwei ü".encode())
    assert ring.snapshot() == TERMINAL_RESET + "one\r\nzwei ü".encode()


def test_ac11_an_exactly_full_buffer_has_not_wrapped() -> None:
    ring = RingBuffer()
    data = b"a\n" + b"b" * (RING_BYTES - 2)
    ring.append(data)
    assert ring.snapshot() == TERMINAL_RESET + data


def test_ac11_after_wrapping_it_starts_after_the_first_newline() -> None:
    rest = b"whole line\r\n" + b"x" * 1000
    head = b"7;31mcut" + b"y" * (RING_BYTES - len(rest) - 10) + b"\r\n"
    assert wrapped(head + rest).snapshot() == TERMINAL_RESET + rest


def test_ac11_one_chunk_larger_than_the_buffer_keeps_its_end() -> None:
    ring = RingBuffer()
    ring.append(b"z" * RING_BYTES + b"\nlast\n" + b"e" * 10)
    assert ring.snapshot() == TERMINAL_RESET + b"last\n" + b"e" * 10


def test_ac11_many_small_chunks_stay_within_the_limit() -> None:
    ring = RingBuffer()
    for i in range(20_000):
        ring.append(b"%019d\n" % i)
    assert len(ring) == RING_BYTES
    snapshot = ring.snapshot()
    assert snapshot.endswith(b"%019d\n" % 19_999)
    assert (len(snapshot) - len(TERMINAL_RESET)) % 20 == 0  # whole lines only


@pytest.mark.parametrize("head", [b"38;5;1", b"\x9f\x98\x80"])
def test_ac11_without_newline_it_starts_at_the_next_safe_byte(head: bytes) -> None:
    for start, expected in ((b"\x1b[0m", b"\x1b[0m"), (b"\r", b"")):
        rest = b"z" * (RING_BYTES - len(head) - 10 - len(start))
        ring = wrapped(head + b"m" * 10 + start + rest)
        assert ring.snapshot() == TERMINAL_RESET + expected + rest


def test_ac11_plain_text_without_newline_skips_a_possible_cut_sequence() -> None:
    snapshot = wrapped(b"8;5;1m" + b"p" * (RING_BYTES - 6)).snapshot()
    body = snapshot.removeprefix(TERMINAL_RESET)
    assert set(body) == set(b"p")
    assert len(body) > RING_BYTES * 0.95  # recent output is still shown


@pytest.mark.parametrize("offset", range(4))
def test_ac11_plain_text_without_newline_never_starts_inside_a_character(offset: int) -> None:
    data = ("\U0001f600" * (RING_BYTES // 4 + 1)).encode()
    snapshot = wrapped(data[offset : offset + RING_BYTES]).snapshot()
    body = snapshot.removeprefix(TERMINAL_RESET)
    assert body[:4] == "\U0001f600".encode()
    assert len(body) > RING_BYTES * 0.95


# --- flush coalescing ------------------------------------------------------------------


async def test_ac30_output_is_flushed_at_most_every_16_ms() -> None:
    stage = Stage()
    client = stage.join()
    terminal = stage.terminals[1]
    assert terminal.wait() is None
    assert not terminal.flush(stage.clients)

    terminal.write(b"a")
    assert terminal.wait() == 0  # first output after a pause isn't held back
    assert terminal.flush(stage.clients)
    terminal.write(b"b")
    terminal.write(b"c")
    assert terminal.wait() == pytest.approx(FLUSH_SECONDS)
    assert not terminal.flush(stage.clients)
    stage.clock.t += 0.010
    assert terminal.wait() == pytest.approx(0.006)
    assert not terminal.flush(stage.clients)
    stage.clock.t += 0.007
    assert terminal.wait() == 0
    assert terminal.flush(stage.clients)
    assert terminal.wait() is None

    assert await drain(client) == [b"\x00\x01a", b"\x00\x01bc"]


async def test_ac11_a_snapshot_between_flushes_neither_repeats_nor_skips() -> None:
    stage = Stage()
    stage.output(1, b"one ")
    stage.terminals[1].write(b"two ")  # waits for its flush
    client = stage.join()
    client.need_snapshot(1)
    items = [await client.next()]
    stage.output(1, b"three")
    assert items + await drain(client) == [
        frame(KIND_SNAPSHOT, 1, TERMINAL_RESET + b"one "),
        frame(KIND_OUTPUT, 1, b"two three"),
    ]


# --- per-client limit (AC-30) ----------------------------------------------------------


async def test_ac30_a_client_that_never_reads_is_capped_and_delays_nobody() -> None:
    stage = Stage()
    stuck, reader = stage.join(), stage.join()
    for i in range(100):
        chunk = bytes([i]) * 65_536
        stage.output(1, chunk)
        assert stuck.size <= CLIENT_LIMIT_BYTES
        assert await drain(reader) == [frame(KIND_OUTPUT, 1, chunk)]
    assert stuck.size > CLIENT_LIMIT_BYTES / 2


async def test_ac30_an_item_being_sent_still_counts_towards_the_limit() -> None:
    stage = Stage()
    client = stage.join()
    for _ in range(20):
        stage.output(1, b"x" * 65_536)
    before = client.size
    await client.next()
    assert client.size == before  # the socket hasn't confirmed it by asking for more
    await client.next()
    assert client.size == before - (65_536 + 2)


async def test_ac30_after_draining_a_snapshot_then_live_bytes_without_gap_or_repeat() -> None:
    stage = Stage()
    client = stage.join()
    everything = b""
    for i in range(400):
        chunk = b"".join(b"%06d-%03d\n" % (i, j) for j in range(600))
        everything += chunk
        stage.output(1, chunk)
    got = []
    while not (got and got[-1][0] == KIND_SNAPSHOT):
        got.append(await client.next())
        if len(got) == 3:  # arrives while still draining: part of the snapshot, not of the queue
            everything += b"while draining\n"
            stage.output(1, b"while draining\n")
    for tail in (b"live 1\n", b"live 2\n"):
        everything += tail
        stage.output(1, tail)
    got += await drain(client)

    kinds = [item[0] for item in got]
    at = kinds.index(KIND_SNAPSHOT)
    assert kinds == [KIND_OUTPUT] * at + [KIND_SNAPSHOT, KIND_OUTPUT, KIND_OUTPUT]
    assert everything.startswith(b"".join(item[2:] for item in got[:at]))
    assert got[at][1] == 1
    assert got[at][2:].startswith(TERMINAL_RESET)
    shown = got[at][2:].removeprefix(TERMINAL_RESET) + b"".join(i[2:] for i in got[at + 1 :])
    assert shown.endswith(b"while draining\nlive 1\nlive 2\n")
    assert len(shown) > RING_BYTES * 0.95
    assert everything.endswith(shown)


async def test_ac30_every_affected_terminal_gets_its_own_snapshot() -> None:
    stage = Stage()
    client = stage.join()
    for _ in range(17):
        stage.output(1, b"x" * 65_534 + b"\n")
    stage.output(2, b"q" * 65_536)
    got = await drain(client)
    snapshots = [item for item in got if item[0] == KIND_SNAPSHOT]
    assert [item[1] for item in snapshots] == [1, 2]
    assert got[-2:] == snapshots
    assert snapshots[1] == frame(KIND_SNAPSHOT, 2, TERMINAL_RESET + b"q" * 65_536)


async def test_ac30_text_is_never_dropped_and_keeps_its_place() -> None:
    stage = Stage()
    client = stage.join()
    client.send_text("first")
    for _ in range(40):
        stage.output(1, b"x" * 65_536)
    client.send_text("ü" * 100)
    assert client.size <= CLIENT_LIMIT_BYTES + 200
    client.send_text("y" * CLIENT_LIMIT_BYTES)
    got = await drain(client)
    assert got[0] == "first"
    assert [item for item in got if isinstance(item, str)][1:] == ["ü" * 100, "y" * 2**20]
    assert got[-1][0] == KIND_SNAPSHOT  # after the text that was waiting


async def test_ac30_a_terminal_gone_before_draining_gets_no_snapshot() -> None:
    stage = Stage()
    client = stage.join()
    for _ in range(40):
        stage.output(1, b"x" * 65_536)
    del stage.terminals[1]
    stage.output(2, b"q" * 70_000)  # over the limit too
    got = await drain(client)
    assert [item[1] for item in got if item[0] == KIND_SNAPSHOT] == [2]
    waiting = asyncio.create_task(client.next())
    await asyncio.sleep(0)
    assert not waiting.done()
    client.send_text("later")
    assert await asyncio.wait_for(waiting, 1) == "later"
    assert client.size == 5
