"""Spec 023 task 24: the terminals of the connected session (AC-8, AC-11, AC-30), against the
real test machine."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable

import pytest

from app.playground.config import PlaygroundConfig
from app.playground.machine import Machine, MachineDown
from app.playground.terminals import (
    KIND_SNAPSHOT,
    MAX_TERMINALS,
    TERMINAL_RESET,
    ClientOutbox,
    TerminalLimit,
    TerminalManager,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    machine,
    playground_config,
)

# sshd's process of this link.
KILL_LINK = "kill -KILL $PPID; sleep 20"


class Client:
    """A participant whose socket takes everything at once; shows what a browser would."""

    def __init__(self, manager: TerminalManager) -> None:
        self.outbox = ClientOutbox(manager.snapshot)
        self.shown: dict[int, str] = {}
        self.snapshots: dict[int, int] = {}
        self._manager = manager
        self._changed = asyncio.Event()
        manager.add(self.outbox)
        self._task = asyncio.create_task(self._receive())

    async def _receive(self) -> None:
        while True:
            item = await self.outbox.next()
            if isinstance(item, bytes):
                kind, n, text = item[0], item[1], item[2:].decode(errors="replace")
                if kind == KIND_SNAPSHOT:
                    assert item[2:].startswith(TERMINAL_RESET)
                    self.shown[n] = ""
                    self.snapshots[n] = self.snapshots.get(n, 0) + 1
                self.shown[n] = self.shown.get(n, "") + text
                self._changed.set()

    async def until(self, n: int, text: str, timeout: float = 5) -> None:  # noqa: ASYNC109
        """Waits until `text` is shown, and forgets what is before its end."""
        async with asyncio.timeout(timeout):
            while text not in self.shown.get(n, ""):
                self._changed.clear()
                await self._changed.wait()
        self.shown[n] = self.shown[n].split(text, 1)[1]

    async def leave(self) -> None:
        self._manager.remove(self.outbox)
        self._task.cancel()
        await asyncio.wait([self._task])


class Stage:
    """A manager and everything it announced, in order."""

    def __init__(self, machine: Machine) -> None:  # noqa: F811
        self.said: list[tuple] = []
        self.manager = TerminalManager(
            machine,
            on_opened=lambda n, name: self.said.append(("opened", n, name)),
            on_closed=lambda n, reason: self.said.append(("closed", n, reason)),
            on_size=lambda n, cols, rows: self.said.append(("size", n, cols, rows)),
        )
        self.clients: list[Client] = []

    def join(self) -> Client:
        client = Client(self.manager)
        self.clients.append(client)
        return client

    async def open(self, client: Client) -> int:
        """A terminal whose shell is ready and shows no prompt."""
        n = await self.manager.open()
        # The quotes keep the echo of the command from matching.
        self.type(n, "PS1=; echo rea''dy\n")
        await client.until(n, "ready\r\n")
        return n

    def type(self, n: int, text: str) -> None:
        assert self.manager.write(n, text.encode())

    async def until_said(self, what: tuple) -> None:
        await until(lambda: what in self.said)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def processes(machine: Machine) -> str:  # noqa: F811
    return (await machine.run("ps -o args", 10)).stdout


@pytest.fixture
async def stage(machine: Machine) -> AsyncIterator[Stage]:  # noqa: F811
    stage = Stage(machine)
    yield stage
    await stage.manager.close_all("disconnected")
    for client in stage.clients:
        await client.leave()


# AC-8


async def test_ac8_four_independent_terminals_and_a_fifth_is_refused(stage: Stage):
    client = stage.join()
    numbers = await asyncio.gather(*(stage.open(client) for _ in range(4)))
    assert sorted(numbers) == [1, 2, 3, 4] == list(range(1, MAX_TERMINALS + 1))
    for n in numbers:
        stage.type(n, f"cd /tmp; export WHO=shell{n}; docker ps > /dev/null && echo doc''ker\n")
    for n in numbers:
        await client.until(n, "docker\r\n")
        stage.type(n, "echo I am $WHO\n")
    for n in numbers:
        await client.until(n, f"I am shell{n}\r\n")
    with pytest.raises(TerminalLimit):
        await stage.manager.open()
    assert [t.n for t in stage.manager.terminals] == [1, 2, 3, 4]
    assert [t.name for t in stage.manager.terminals] == [f"Terminal {n}" for n in (1, 2, 3, 4)]


async def test_ac8_two_opened_at_once_at_three_give_four_and_numbers_are_reused(stage: Stage):
    for _ in range(3):
        await stage.manager.open()
    results = await asyncio.gather(
        stage.manager.open(), stage.manager.open(), return_exceptions=True
    )
    assert sorted(map(str, map(type, results))) == sorted(map(str, (int, TerminalLimit)))
    assert len(stage.manager.terminals) == 4

    assert stage.manager.rename(2, "logs")
    assert stage.manager.terminals[1].name == "logs"
    await stage.manager.close(2, "closed")
    assert [t.n for t in stage.manager.terminals] == [1, 3, 4]
    assert not stage.manager.rename(2, "gone")
    assert await stage.manager.open() == 2
    assert stage.manager.terminals[1].name == "Terminal 2"
    assert [said for said in stage.said if said[1] == 2] == [
        ("opened", 2, "Terminal 2"),
        ("size", 2, 80, 24),
        ("closed", 2, "closed"),
        ("opened", 2, "Terminal 2"),
        ("size", 2, 80, 24),
    ]


async def test_ac8_a_login_shell_in_samples_or_at_home(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    client = stage.join()
    where = "shopt -q login_shell && echo log''in $TERM $PWD\n"
    home = await stage.open(client)
    stage.type(home, where)
    await client.until(home, "login xterm-256color /home/playground\r\n")
    await machine.run("mkdir ~/samples", 10)
    samples = await stage.open(client)
    stage.type(samples, where)
    await client.until(samples, "login xterm-256color /home/playground/samples\r\n")


async def test_ac8_opened_is_announced_before_the_first_output(stage: Stage):
    seen: list[list[tuple]] = []

    class Spy(ClientOutbox):
        def offer(self, n: int, output: bytes) -> None:
            seen.append(list(stage.said))

    stage.manager.add(Spy(stage.manager.snapshot))
    await stage.manager.open()
    await until(lambda: bool(seen))
    assert seen[0][0] == ("opened", 1, "Terminal 1")


async def test_ac8_without_a_link_nothing_opens_and_no_number_is_lost(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    stage = Stage(Machine(playground_config))
    for _ in range(MAX_TERMINALS + 1):
        with pytest.raises(MachineDown):
            await stage.manager.open()
    assert stage.said == []


async def test_a_new_size_reaches_the_program_and_is_announced_once(stage: Stage):
    client = stage.join()
    n = await stage.open(client)
    assert stage.manager.resize(n, 132, 43)
    assert stage.manager.resize(n, 132, 43)
    stage.type(n, "stty size\n")
    await client.until(n, "43 132\r\n")
    assert stage.said == [
        ("opened", n, "Terminal 1"),
        ("size", n, 80, 24),
        ("size", n, 132, 43),
    ]
    (terminal,) = stage.manager.terminals
    assert (terminal.cols, terminal.rows) == (132, 43)
    assert not stage.manager.resize(4, 100, 30)
    assert not stage.manager.write(4, b"x")


# AC-11


async def test_ac11_who_reconnects_sees_recent_output_and_the_counter_has_continued(stage: Stage):
    first = stage.join()
    n = await stage.open(first)
    stage.type(n, "i=0; while :; do i=$((i+1)); echo count''er $i; sleep .05; done\n")
    await first.until(n, "counter 3\r\n")
    await first.leave()
    await asyncio.sleep(0.4)  # nobody is there
    again = stage.join()
    await again.until(n, "counter 3\r\n")
    assert again.snapshots == {n: 1}
    await again.until(n, "counter 8\r\n")
    for i in range(9, 16):
        await again.until(n, f"counter {i}\r\n")


async def test_ac11_after_a_snapshot_a_program_is_made_to_redraw_at_its_size(stage: Stage):
    first = stage.join()
    n = await stage.open(first)
    program = "trap 'echo size; stty size' WINCH; echo ready; while :; do sleep .02; done"
    stage.type(n, f'stty -echo\nsh -c "{program}"\n')
    await first.until(n, "ready\r\n")
    late = stage.join()
    await late.until(n, "size\r\n23 80\r\n")
    await late.until(n, "size\r\n24 80\r\n")
    assert [said for said in stage.said if said[0] == "size"] == [("size", n, 80, 24)]


async def test_ac11_a_resize_during_the_redraw_wins(stage: Stage):
    client = stage.join()
    n = await stage.open(client)
    stage.manager.snapshot(n)
    stage.manager.resize(n, 100, 30)
    await asyncio.sleep(0.3)
    stage.type(n, "stty size\n")
    await client.until(n, "30 100\r\n")


# AC-30


async def test_ac30_a_flood_neither_delays_others_nor_resists_the_interrupt(stage: Stage):
    client = stage.join()
    stage.manager.add(ClientOutbox(stage.manager.snapshot))  # and one that never reads
    loud = await stage.open(client)
    quiet = await stage.open(client)
    stage.type(loud, "yes\n")
    await client.until(loud, "y\r\n" * 1000)

    delays = []
    for i in range(20):
        started = time.monotonic()
        stage.type(quiet, f"echo a''{i}b\n")
        await client.until(quiet, f"a{i}b\r\n")
        delays.append(time.monotonic() - started)
    assert sorted(delays)[18] < 0.15, delays

    stage.type(loud, "\x03echo sto''pped\n")
    await client.until(loud, "stopped\r\n")


async def test_ac30_a_shell_that_exits_closes_with_a_reason_after_its_last_words(stage: Stage):
    client = stage.join()
    n = await stage.open(client)
    stage.type(n, "seq 5000; echo last'' words; exit\n")
    await stage.until_said(("closed", n, "exited"))
    await client.until(n, "last words\r\n")
    assert stage.manager.terminals == []
    assert stage.manager.snapshot(n) is None
    await stage.manager.close(n, "closed")  # somebody else was faster
    assert stage.said[-1] == ("closed", n, "exited")


async def test_ac30_a_lost_link_closes_every_terminal_with_a_reason(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    client = stage.join()
    numbers = [await stage.open(client) for _ in range(2)]
    with pytest.raises(MachineDown):
        await machine.run(KILL_LINK, 10)
    for n in numbers:
        await stage.until_said(("closed", n, "link_lost"))
    assert stage.manager.terminals == []


async def test_closing_refuses_input_at_once_and_ends_the_program(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    client = stage.join()
    n = await stage.open(client)
    stage.type(n, "trap '' HUP; echo ig''noring; exec sleep 4725\n")
    await client.until(n, "ignoring\r\n")
    closing = [asyncio.create_task(stage.manager.close(n, why)) for why in ("closed", "idle")]
    await asyncio.sleep(0)
    assert not stage.manager.write(n, b"x")
    assert not stage.manager.resize(n, 100, 30)
    await asyncio.wait_for(asyncio.gather(*closing), 3)
    assert [said for said in stage.said if said[0] == "closed"] == [("closed", n, "closed")]
    assert "sleep 4725" not in await processes(machine)


async def test_close_all_ends_everything_also_a_flood_and_one_just_being_opened(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    client = stage.join()
    loud = await stage.open(client)
    stage.type(loud, "yes fl''ood\n")
    await client.until(loud, "flood\r\n" * 100)
    opening = asyncio.create_task(stage.manager.open())
    await asyncio.sleep(0)
    await stage.manager.close_all("disconnected")
    with pytest.raises(MachineDown):
        await opening
    assert stage.manager.terminals == []
    assert [said[:2] for said in stage.said if said[0] == "opened"] == [("opened", 1)]
    assert stage.said[-1] == ("closed", loud, "disconnected")
    listing = await processes(machine)
    assert "yes flood" not in listing
    assert "bash -l" not in listing
    assert await stage.manager.open() == 1


async def test_closing_does_not_wait_for_a_machine_that_hangs(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    """A machine that hangs answers nothing, and the link is only given up much later."""
    client = stage.join()
    n = await stage.open(client)
    # sshd's process of this link stands still for a while.
    script = "(sleep 2; kill -CONT $PPID) & kill -STOP $PPID; wait"
    hanging = asyncio.create_task(machine.run(script, 10))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    await stage.manager.close(n, "disconnected")
    assert time.monotonic() - started < 1.5
    assert not hanging.done()
    assert stage.said[-1] == ("closed", n, "disconnected")
    assert stage.manager.terminals == []
    assert (await hanging).exit_code == 0


async def test_who_leaves_while_opening_does_not_harm_the_link(
    stage: Stage,
    machine: Machine,  # noqa: F811
):
    opening = asyncio.create_task(stage.manager.open())
    await asyncio.sleep(0)
    opening.cancel()
    await stage.until_said(("opened", 1, "Terminal 1"))
    assert machine.status == "up"


async def test_no_text_of_a_terminal_is_logged(
    stage: Stage,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    client = stage.join()
    n = await stage.open(client)
    stage.manager.rename(n, "marker-name")
    stage.type(n, "echo marker''-output # marker-input\n")
    await client.until(n, "marker-output\r\n")
    stage.join()
    await stage.manager.close(n, "closed")
    with pytest.raises(AssertionError):
        stage.type(n, "marker-late")
    assert "marker" not in caplog.text
