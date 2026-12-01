"""Spec 023 task 19: terminal, file and forward channels (AC-10, AC-13, AC-17), against the
real test machine."""

import asyncio
import hashlib
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.playground import machine as machine_module
from app.playground import relay as relay_module
from app.playground.config import PlaygroundConfig
from app.playground.machine import Machine, MachineDown, PtyChannel, UploadFailed
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    connected,
    machine,
    playground_config,
)

# sshd's process of this link.
KILL_LINK = "kill -KILL $PPID; sleep 20"


class Screen:
    """Everything a terminal printed so far."""

    def __init__(self, pty: PtyChannel) -> None:
        self.text = ""
        self.pty = pty

    async def until(self, text: str, timeout: float = 5) -> None:  # noqa: ASYNC109
        """Reads on until `text` is there, and forgets what is before its end."""
        async with asyncio.timeout(timeout):
            while text not in self.text:
                data = await self.pty.read()
                assert data, f"ended without {text!r}: {self.text[-500:]!r}"
                assert len(data) <= 64 * 1024
                self.text += data.decode(errors="replace")
        self.text = self.text.split(text, 1)[1]


async def open_screen(machine: Machine, cols: int = 80, rows: int = 24) -> Screen:  # noqa: F811
    screen = Screen(await machine.pty(cols, rows))
    # The quotes keep the echo of the command from matching.
    screen.pty.write(b"PS1=; echo rea''dy\n")
    await screen.until("ready\r\n")
    return screen


async def ended(pty: PtyChannel) -> None:
    async with asyncio.timeout(5):
        while await pty.read():
            pass


async def no_tasks_but(tasks: set[asyncio.Task]) -> None:
    async with asyncio.timeout(5):
        while not asyncio.all_tasks() <= tasks:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


@pytest.fixture
async def one_shot(playground_config: PlaygroundConfig) -> AsyncIterator[Machine]:  # noqa: F811
    """A connected machine that does not reconnect."""

    async def never(seconds: float) -> None:
        await asyncio.Event().wait()

    machine = Machine(playground_config, sleep=never)  # noqa: F811
    try:
        yield await connected(machine)
    finally:
        await machine.close()


# Terminals: AC-10


async def test_a_terminal_is_a_login_shell_at_home(machine: Machine):  # noqa: F811
    screen = await open_screen(machine)
    screen.pty.write(b"shopt -q login_shell && echo log''in $TERM $PWD; tty\n")
    await screen.until("login xterm-256color /home/playground\r\n")
    await screen.until("/dev/pts/")


async def test_a_terminal_can_start_with_a_command(machine: Machine):  # noqa: F811
    screen = Screen(await machine.pty(80, 24, 'cd /tmp; exec "$SHELL" -l'))
    screen.pty.write(b"shopt -q login_shell && echo log''in $PWD\n")
    await screen.until("login /tmp\r\n")


async def test_a_running_program_gets_the_interrupt(machine: Machine):  # noqa: F811
    screen = await open_screen(machine)
    screen.pty.write(b"sleep 4721\n")
    await asyncio.sleep(0.2)
    screen.pty.write(b"\x03")
    screen.pty.write(b"echo sto''pped $?\n")
    await screen.until("stopped 130\r\n")


async def test_a_flood_can_be_interrupted(machine: Machine):  # noqa: F811
    screen = await open_screen(machine)
    screen.pty.write(b"yes\n")
    await screen.until("y\r\n" * 1000)
    screen.pty.write(b"\x03echo sto''pped\n")
    await screen.until("stopped\r\n")


async def test_a_flood_stays_little_ahead_of_a_slow_reader(machine: Machine):  # noqa: F811
    """AC-30: what is on the way is what still prints after an interrupt."""
    screen = await open_screen(machine)
    screen.pty.write(b"yes 'a line of output' | cat -n\n")
    async with asyncio.timeout(10):
        for _ in range(100):  # as slowly as the terminals' output is sent on
            await screen.pty.read()
            await asyncio.sleep(0.016)
        screen.pty.write(b"\x03echo sto''pped\n")
        tail, late = b"", 0
        while b"stopped\r\n" not in tail:
            data = await screen.pty.read()
            late += len(data)
            tail = (tail + data)[-100:]
    assert late < 1024 * 1024


async def test_a_running_program_gets_the_new_size(machine: Machine):  # noqa: F811
    screen = await open_screen(machine, 80, 24)
    screen.pty.write(b"stty size\n")
    await screen.until("24 80\r\n")
    screen.pty.write(b"sh -c \"trap 'stty size; exit' WINCH; while :; do sleep .05; done\"\n")
    await asyncio.sleep(0.3)
    screen.pty.resize(132, 43)
    await screen.until("43 132\r\n")


async def test_bytes_pass_unchanged(machine: Machine):  # noqa: F811
    screen = await open_screen(machine)
    screen.pty.write(b"stty -echo; cat\n")
    await asyncio.sleep(0.2)
    screen.pty.write("grüße 🐳\n".encode())
    await screen.until("grüße 🐳\r\n")


async def test_reading_ends_when_the_shell_exits(machine: Machine):  # noqa: F811
    tasks = asyncio.all_tasks()
    screen = await open_screen(machine)
    screen.pty.write(b"exit\n")
    await ended(screen.pty)
    assert await screen.pty.read() == b""
    # A closed terminal takes what a late client sends without a word.
    screen.pty.write(b"late")
    screen.pty.resize(90, 30)
    await screen.pty.hangup()
    await no_tasks_but(tasks)
    assert machine.status == "up"


async def test_hangup_ends_the_program_and_a_waiting_reader(machine: Machine):  # noqa: F811
    tasks = asyncio.all_tasks()
    screen = await open_screen(machine)
    screen.pty.write(b"sleep 4722\n")
    await asyncio.sleep(0.2)
    reader = asyncio.create_task(ended(screen.pty))
    await asyncio.sleep(0)
    await screen.pty.hangup()
    await reader
    assert "sleep 4722" not in (await machine.run("ps -o args", 10)).stdout
    await no_tasks_but(tasks)


async def test_hangup_ends_a_program_that_ignores_it(machine: Machine):  # noqa: F811
    """Otherwise it would keep one of the link's sessions for good."""
    screen = await open_screen(machine)
    screen.pty.write(b"trap '' HUP; echo ig''noring; exec sleep 4723\n")
    await screen.until("ignoring\r\n")
    await asyncio.wait_for(screen.pty.hangup(), 3)
    await ended(screen.pty)
    assert "sleep 4723" not in (await machine.run("ps -o args", 10)).stdout


async def test_hangup_of_an_unread_flood(machine: Machine):  # noqa: F811
    screen = await open_screen(machine)
    screen.pty.write(b"yes fl''ood\n")
    await asyncio.sleep(0.5)  # nobody reads: the channel is full
    await asyncio.wait_for(screen.pty.hangup(), 3)
    await ended(screen.pty)
    assert "yes flood" not in (await machine.run("ps -o args", 10)).stdout


async def test_input_nobody_takes_is_bounded_and_hangup_still_works(
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    limit = 256 * 1024
    monkeypatch.setattr(machine_module, "INPUT_LIMIT_BYTES", limit)
    screen = await open_screen(machine)
    screen.pty.write(b"stty raw -echo; sleep 4724\n")
    await asyncio.sleep(0.2)
    for _ in range(100):
        screen.pty.write(b"x" * 64 * 1024)
        await asyncio.sleep(0)
    assert screen.pty.unsent <= limit
    await asyncio.wait_for(screen.pty.hangup(), 3)
    assert "sleep 4724" not in (await machine.run("ps -o args", 10)).stdout


async def test_no_terminal_without_a_link(playground_config: PlaygroundConfig):  # noqa: F811
    machine = Machine(playground_config)  # noqa: F811
    with pytest.raises(MachineDown):
        await machine.pty(80, 24)
    with pytest.raises(MachineDown):
        await machine.forward("127.0.0.1", 80)
    with pytest.raises(MachineDown):
        await machine.put_tree(Path(__file__).parent, "samples")


# Files: AC-17


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "app/deep").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "readme.md").write_text("grüße\n")
    (root / "app/data.bin").write_bytes(bytes(range(256)) * 1000)
    (root / "app/nothing").touch()
    (root / "app/deep/run.sh").write_text("#!/bin/sh\necho it runs\n")
    (root / "readme.md").chmod(0o644)
    (root / "app/deep/run.sh").chmod(0o755)
    return root


async def test_a_tree_arrives_with_contents_and_executable_bits(
    machine: Machine,  # noqa: F811
    tree: Path,
):
    tasks = asyncio.all_tasks()
    await machine.put_tree(tree, "samples")
    result = await machine.run(
        "cd ~/samples && find . -type f -o -type d | sort && cat readme.md && app/deep/run.sh"
        " && stat -c %a readme.md app/deep/run.sh && sha256sum app/data.bin",
        10,
    )
    (listing, rest) = result.stdout.split("grüße\n")
    assert listing.split() == [
        ".",
        "./app",
        "./app/data.bin",
        "./app/deep",
        "./app/deep/run.sh",
        "./app/nothing",
        "./empty",
        "./readme.md",
    ]
    digest = hashlib.sha256((tree / "app/data.bin").read_bytes()).hexdigest()
    assert rest == f"it runs\n644\n755\n{digest}  app/data.bin\n"
    await no_tasks_but(tasks)


async def test_a_tree_is_not_mixed_into_what_exists(
    machine: Machine,  # noqa: F811
    tree: Path,
):
    await machine.run("mkdir ~/samples", 10)
    with pytest.raises(UploadFailed):
        await machine.put_tree(tree, "samples")
    assert (await machine.run("ls -A ~/samples", 10)).stdout == ""
    assert machine.status == "up"


async def test_an_upload_that_is_refused_or_unreadable_fails_cleanly(
    machine: Machine,  # noqa: F811
    tree: Path,
):
    with pytest.raises(UploadFailed):
        await machine.put_tree(tree, "/proc/samples")
    with pytest.raises(UploadFailed):
        await machine.put_tree(tree / "missing", "samples")
    assert machine.status == "up"


async def test_an_upload_that_gets_stuck_is_given_up(
    machine: Machine,  # noqa: F811
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Someone at a terminal can put pipes where files are about to be written."""
    for n in range(300):
        (tree / f"app/{n}.txt").touch()
    monkeypatch.setattr(machine_module, "UPLOAD_SECONDS", 2)
    pipes = asyncio.create_task(
        machine.run(
            "until cd ~/samples/app 2> /dev/null; do :; done; seq 0 299 | sed 's/$/.txt/' | tac"
            " | xargs -n 20 mkfifo 2> /dev/null; true",
            20,
        )
    )
    await asyncio.sleep(0.2)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(machine.put_tree(tree, "samples"), 6)
    await pipes
    assert (await machine.run("echo on", 10)).stdout == "on\n"


# Forwards: AC-13


async def get(socket: Path, path: str = "/") -> httpx.Response:
    transport = httpx.AsyncHTTPTransport(uds=str(socket))
    async with httpx.AsyncClient(transport=transport, timeout=5) as client:
        return await client.get(f"http://localhost{path}")


async def serve(machine: Machine) -> None:  # noqa: F811
    result = await machine.run(
        "docker run -d --name web -p 127.0.0.1:8080:80 nginx:alpine-slim > /dev/null"
        " && until wget -qO /dev/null http://127.0.0.1:8080/; do sleep .05; done",
        20,
    )
    assert result.exit_code == 0, result.stderr


async def test_a_request_reaches_a_published_port_until_the_forward_closes(
    machine: Machine,  # noqa: F811
):
    tasks = asyncio.all_tasks()
    await serve(machine)
    socket = await machine.forward("127.0.0.1", 8080)
    assert stat.S_IMODE(socket.parent.stat().st_mode) == 0o700
    assert len(str(socket)) < 100  # macOS allows 104
    answers = await asyncio.gather(*(get(socket) for _ in range(20)))
    assert all("Welcome to nginx" in answer.text for answer in answers)

    other = await machine.forward("127.0.0.1", 8080)
    assert other != socket
    machine.close_forward(socket)
    machine.close_forward(socket)
    assert not socket.exists()
    with pytest.raises(httpx.ConnectError):
        await get(socket)
    assert (await get(other)).status_code == 200

    await machine.close()
    assert not other.exists()
    assert not other.parent.exists()
    await no_tasks_but(tasks)


async def test_a_port_nobody_listens_on_ends_only_its_request(machine: Machine):  # noqa: F811
    socket = await machine.forward("127.0.0.1", 9)
    with pytest.raises(httpx.HTTPError):
        await get(socket)
    assert machine.status == "up"


async def test_rude_connections_do_not_take_the_link_down(machine: Machine):  # noqa: F811
    """A server that closes at once, and clients that leave at once."""
    await machine.run(
        "(while :; do nc -l -p 8099 -e true || sleep .05; done) > /dev/null 2>&1 & sleep .1", 5
    )
    await serve(machine)
    for port in (9, 8080, 8099):
        socket = await machine.forward("127.0.0.1", port)
        for _ in range(30):
            _, writer = await asyncio.open_unix_connection(str(socket))
            writer.write(b"GET / HTTP/1.0\r\n\r\n" * 2000)
            writer.transport.abort()
        for _ in range(10):
            reader, writer = await asyncio.open_unix_connection(str(socket))
            writer.write(b"nonsense\r\n" * 20000)
            try:
                await asyncio.wait_for(reader.read(), 5)
            except ConnectionError:
                pass
            writer.close()
    assert (await machine.run("echo on", 10)).stdout == "on\n"
    assert machine.status == "up"


async def test_forwards_do_not_count_as_sessions(machine: Machine):  # noqa: F811
    """sshd's MaxSessions (10 per link) is for terminals, runs and uploads only."""
    await serve(machine)
    socket = await machine.forward("127.0.0.1", 8080)
    open_connections = [await asyncio.open_unix_connection(str(socket)) for _ in range(30)]
    await asyncio.sleep(0.3)
    sessions = [await machine.pty(80, 24) for _ in range(10)]
    with pytest.raises(MachineDown):
        await machine.pty(80, 24)
    assert (await get(socket)).status_code == 200
    for reader, writer in open_connections:
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        assert (await reader.read(12)) == b"HTTP/1.1 200"
        writer.close()
    await asyncio.gather(*(session.hangup() for session in sessions))
    # Each gives its session back.
    sessions = [await machine.pty(80, 24) for _ in range(10)]
    await asyncio.gather(*(session.hangup() for session in sessions))


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


async def listen(machine: Machine, port: int, command: str, *before: str) -> Path:  # noqa: F811
    """A server for one connection on the machine, and a forward to it."""
    script = f"{' '.join(before)} nc -l -p {port} {command} 2> /dev/null &\n"
    ready = f"until netstat -ltn | grep -q ':{port} '; do sleep .02; done"
    result = await machine.run(f"({script}) > /dev/null 2>&1 < /dev/null\n{ready}", 5)
    assert result.exit_code == 0, result.stderr
    return await machine.forward("127.0.0.1", port)


async def test_a_flood_of_a_container_stays_little_ahead_of_a_slow_client(
    machine: Machine,  # noqa: F811
):
    socket = await listen(machine, 8101, "", "sh -c 'echo $$ > /tmp/flood; exec cat /dev/zero' |")
    reader, writer = await asyncio.open_unix_connection(str(socket))
    read = 0
    for _ in range(150):
        read += len(await reader.read(64 * 1024))
        await asyncio.sleep(0.01)
    counters = (await machine.run("cat /proc/$(cat /tmp/flood)/io", 5)).stdout
    written = int(counters.split("wchar: ")[1].split()[0])
    writer.transport.abort()
    # Both systems' socket buffers count too, and can be several MB.
    assert written - read < 24 * 1024 * 1024, f"{(written - read) >> 20} MiB ahead"


async def test_input_a_container_does_not_take_is_held_back(machine: Machine):  # noqa: F811
    socket = await listen(machine, 8102, "-e sleep 20")
    _, writer = await asyncio.open_unix_connection(str(socket))
    sent = 0
    with pytest.raises(TimeoutError):
        while sent < 64 * 1024 * 1024:
            writer.write(b"x" * 64 * 1024)
            await asyncio.wait_for(writer.drain(), 0.5)
            sent += 64 * 1024
    writer.transport.abort()
    assert sent < 24 * 1024 * 1024


async def test_a_client_that_says_it_is_done_still_gets_the_answer(
    machine: Machine,  # noqa: F811
):
    tasks = asyncio.all_tasks()
    size = 10_000_000
    socket = await listen(machine, 8103, "-e sha256sum")
    files = open_files()
    reader, writer = await asyncio.open_unix_connection(str(socket))
    data = os.urandom(size)
    writer.write(data)
    writer.write_eof()
    digest = hashlib.sha256(data).hexdigest()
    assert (await asyncio.wait_for(reader.read(), 10)).decode().split()[0] == digest
    writer.close()
    await no_tasks_but(tasks)
    await asyncio.sleep(0.05)
    assert open_files() <= files


async def test_a_large_answer_arrives_whole(machine: Machine):  # noqa: F811
    tasks = asyncio.all_tasks()
    await machine.run("head -c 10000000 /dev/urandom > /tmp/large", 10)
    socket = await listen(machine, 8104, "-e cat /tmp/large")
    reader, writer = await asyncio.open_unix_connection(str(socket))
    await asyncio.sleep(0.5)  # the server is done and gone before the client reads
    data = await asyncio.wait_for(reader.read(), 10)
    expected = (await machine.run("sha256sum /tmp/large; rm /tmp/large", 10)).stdout.split()[0]
    assert hashlib.sha256(data).hexdigest() == expected
    writer.close()
    await no_tasks_but(tasks)


@pytest.mark.parametrize("size", [1, 64 * 1024 * 1024], ids=["waiting", "stuck"])
async def test_a_client_that_leaves_ends_its_connection_to_a_silent_server(
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    size: int,
):
    """Neither a server that never answers nor one that takes no input holds anything in the api."""
    monkeypatch.setattr(relay_module, "GONE_CHECK_SECONDS", 0.1)
    tasks = asyncio.all_tasks()
    socket = await listen(machine, 8105, "-e sleep 20")
    files = open_files()
    _, writer = await asyncio.open_unix_connection(str(socket))
    writer.write(b"x" * size)
    await asyncio.sleep(0.5)
    open_now = "netstat -tn | grep -c ':8105 .*ESTABLISHED'"
    assert (await machine.run(open_now, 5)).stdout == "2\n"
    writer.transport.abort()
    await no_tasks_but(tasks)
    await asyncio.sleep(0.2)
    if size == 1:  # sshd itself waits for a server to take what it was already sent
        assert (await machine.run(open_now, 5)).stdout == "0\n"
    assert open_files() <= files
    assert machine.status == "up"


async def test_an_open_connection_outlives_its_closed_forward(machine: Machine):  # noqa: F811
    socket = await listen(machine, 8106, "-e cat")
    reader, writer = await asyncio.open_unix_connection(str(socket))
    writer.write(b"one\n")
    assert await reader.readline() == b"one\n"
    machine.close_forward(socket)
    writer.write(b"two\n")
    assert await reader.readline() == b"two\n"
    writer.close()


# The link


async def test_everything_ends_when_the_link_drops(one_shot: Machine, tree: Path):
    settled = asyncio.all_tasks()
    screen = await open_screen(one_shot)
    quiet = await open_screen(one_shot)
    await one_shot.run(
        "nc -l -p 8098 -e sh -c 'echo hello; sleep 20' > /dev/null 2>&1 & sleep .2", 5
    )
    socket = await one_shot.forward("127.0.0.1", 8098)
    reader, writer = await asyncio.open_unix_connection(str(socket))
    assert await reader.readline() == b"hello\n"
    waiting = asyncio.create_task(ended(quiet.pty))
    with pytest.raises(MachineDown):
        await one_shot.run(KILL_LINK, 10)
    with pytest.raises(MachineDown):
        await ended(screen.pty)
    with pytest.raises(MachineDown):
        await waiting
    assert await asyncio.wait_for(reader.read(), 5) == b""  # the request ended
    writer.close()
    screen.pty.write(b"late")
    screen.pty.resize(90, 30)
    await screen.pty.hangup()
    assert not socket.exists()
    assert not socket.parent.exists()
    one_shot.close_forward(socket)
    for attempt in (
        one_shot.pty(80, 24),
        one_shot.forward("127.0.0.1", 22),
        one_shot.put_tree(tree, "samples"),
    ):
        with pytest.raises(MachineDown):
            await attempt
    await one_shot.close()
    await no_tasks_but(settled)


async def test_closing_the_machine_ends_its_terminals(one_shot: Machine):
    screen = await open_screen(one_shot)
    waiting = asyncio.create_task(ended(screen.pty))
    await asyncio.sleep(0)
    await one_shot.close()
    with pytest.raises(MachineDown):
        await waiting


async def test_an_upload_fails_when_the_link_closes(
    one_shot: Machine,
    tree: Path,
):
    await one_shot.run("rm -rf ~/samples", 10)
    (tree / "big").write_bytes(b"x" * 50_000_000)
    upload = asyncio.create_task(one_shot.put_tree(tree, "samples"))
    await asyncio.sleep(0.1)
    await one_shot.close()
    with pytest.raises(MachineDown):
        await asyncio.wait_for(upload, 5)


async def test_a_listener_hears_of_the_loss_after_the_sockets_are_gone(one_shot: Machine):
    socket = await one_shot.forward("127.0.0.1", 22)
    seen = []
    one_shot.on_status(lambda status: seen.append((status, socket.exists())))
    await one_shot.close()
    assert seen == [("down", False)]
