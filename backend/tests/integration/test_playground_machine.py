"""Spec 023 task 12: the SSH link to the machine (AC-20, NFR-4), against the real test machine."""

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import replace

import asyncssh
import pytest

from app.playground import machine as machine_module
from app.playground.config import PlaygroundConfig, load_playground_config
from app.playground.machine import OUTPUT_LIMIT_BYTES, Machine, MachineDown, NotConfigured
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    StatusLog,
    clean,
    connected,
    machine,
    playground_config,
)


class Sleeps:
    """An injected clock: records each delay and returns after `allowed` of them."""

    def __init__(self, allowed: int) -> None:
        self.delays: list[float] = []
        self.exhausted = asyncio.Event()
        self._allowed = allowed

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        if len(self.delays) > self._allowed:
            self.exhausted.set()
            await asyncio.Event().wait()


def _other_key() -> asyncssh.SSHKey:
    return asyncssh.generate_private_key("ssh-ed25519")


def _with_wrong_host_key(config: PlaygroundConfig) -> PlaygroundConfig:
    return replace(config, host_key=_other_key().export_public_key().decode().strip())


# Connecting


async def test_connects_and_runs_docker(machine: Machine):  # noqa: F811
    assert machine.status == "up"
    result = await machine.run("docker ps --format '{{.ID}}'; id -un", 10)
    assert (result.exit_code, result.stdout, result.stderr) == (0, "playground\n", "")


async def test_status_is_announced_and_connect_and_close_are_idempotent(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    machine = Machine(playground_config)  # noqa: F811
    log = StatusLog(machine)
    assert machine.status == "down"
    await machine.connect()
    await machine.connect()
    await log.wait_for("up")
    await machine.connect()
    await machine.close()
    await machine.close()
    assert log.seen == ["connecting", "up", "down"]
    with pytest.raises(MachineDown):
        await machine.run("true", 5)
    await machine.connect()
    await log.wait_for("up")
    await machine.close()


async def test_a_failing_listener_stops_neither_the_link_nor_the_others(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    machine = Machine(playground_config)  # noqa: F811
    machine.on_status(lambda status: 1 / 0)
    await connected(machine)
    await machine.close()


async def test_not_configured_is_refused():
    with pytest.raises(NotConfigured):
        await Machine(load_playground_config({})).connect()


# AC-20: retries


async def test_retries_after_2_5_10_then_every_30_seconds(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    sleeps = Sleeps(allowed=5)
    machine = Machine(_with_wrong_host_key(playground_config), sleep=sleeps)  # noqa: F811
    log = StatusLog(machine)
    await machine.connect()
    await asyncio.wait_for(sleeps.exhausted.wait(), 20)
    assert sleeps.delays == [2, 5, 10, 30, 30, 30]
    assert log.seen == ["connecting", "down"] * 6
    await machine.close()


async def test_a_dropped_link_reconnects_and_starts_over_with_the_delays(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    sleeps = Sleeps(allowed=2)
    machine = Machine(playground_config, sleep=sleeps)  # noqa: F811
    log = StatusLog(machine)
    await connected(machine)
    for _ in range(2):
        with pytest.raises(MachineDown):
            await machine.run("kill -KILL $PPID; sleep 20", 10)  # sshd's process of this link
        await log.wait_for("up")
    assert sleeps.delays == [2, 2]
    assert log.seen == ["connecting", "up", *["down", "connecting", "up"] * 2]
    await machine.close()


async def test_close_ends_a_wait_for_the_next_retry_at_once(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    sleeps = Sleeps(allowed=0)
    machine = Machine(_with_wrong_host_key(playground_config), sleep=sleeps)  # noqa: F811
    log = StatusLog(machine)
    await machine.connect()
    await asyncio.wait_for(sleeps.exhausted.wait(), 10)
    before = time.monotonic()
    await machine.close()
    assert time.monotonic() - before < 0.5
    await asyncio.sleep(0.1)
    assert (machine.status, sleeps.delays) == ("down", [2])
    assert log.seen == ["connecting", "down"]


@pytest.fixture
async def mute_server():
    """Accepts connections and never says a word."""
    release = asyncio.Event()

    async def hold(reader, writer):
        await release.wait()
        writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    release.set()
    server.close()
    await server.wait_closed()


async def test_close_ends_an_attempt_at_once(
    playground_config: PlaygroundConfig,  # noqa: F811
    mute_server: int,
):
    machine = Machine(replace(playground_config, port=mute_server))  # noqa: F811
    log = StatusLog(machine)
    tasks = asyncio.all_tasks()
    await machine.connect()
    await asyncio.sleep(0.1)
    before = time.monotonic()
    await machine.close()
    assert time.monotonic() - before < 0.5
    assert log.seen == ["connecting", "down"]
    assert asyncio.all_tasks() - tasks <= {t for t in asyncio.all_tasks() if "hold" in repr(t)}


async def test_an_attempt_without_an_answer_is_given_up(
    playground_config: PlaygroundConfig,  # noqa: F811
    mute_server: int,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(machine_module, "CONNECT_SECONDS", 0.2)
    sleeps = Sleeps(allowed=0)
    machine = Machine(replace(playground_config, port=mute_server), sleep=sleeps)  # noqa: F811
    await machine.connect()
    await asyncio.wait_for(sleeps.exhausted.wait(), 3)
    assert machine.status == "down"
    await machine.close()


async def _docker(*args: str) -> str:
    done = await asyncio.to_thread(
        subprocess.run,
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return done.stdout.strip()


async def _container() -> str:
    return await _docker(
        "ps",
        "-q",
        "--filter",
        "label=com.docker.compose.service=playground-machine",
        "--filter",
        f"publish={os.environ.get('TEST_PLAYGROUND_SSH_PORT', '58422')}",
    )


@pytest.mark.slow
async def test_the_machine_goes_off_and_returns(machine: Machine):  # noqa: F811
    """AC-20: down, connecting, up, with the real delays."""
    container = await _container()
    log = StatusLog(machine)
    try:
        await _docker("stop", "-t", "5", container)
        await log.wait_for("down")
        with pytest.raises(MachineDown):
            await machine.run("true", 5)
    finally:
        await _docker("start", container)
    await log.wait_for("up", 60)
    assert log.seen[0] == "down"
    assert log.seen[-2:] == ["connecting", "up"]
    assert (await machine.run("docker info", 10)).exit_code == 0


@pytest.mark.slow
async def test_a_machine_that_falls_silent_is_noticed(
    playground_config: PlaygroundConfig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """AC-20: without a goodbye (power, cable) the missing keepalive answers count."""
    assert (machine_module.KEEPALIVE_SECONDS, machine_module.KEEPALIVE_MISSES) == (10, 3)
    monkeypatch.setattr(machine_module, "KEEPALIVE_SECONDS", 0.2)
    container = await _container()
    machine = Machine(playground_config, sleep=Sleeps(allowed=0))  # noqa: F811
    log = StatusLog(machine)
    await connected(machine)
    await asyncio.sleep(1)
    assert machine.status == "up"  # answered keepalives end nothing
    await _docker("pause", container)
    try:
        await log.wait_for("down", 5)
    finally:
        await _docker("unpause", container)
        await machine.close()


# NFR-4


async def test_a_wrong_host_key_is_refused(
    playground_config: PlaygroundConfig,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
):
    sleeps = Sleeps(allowed=0)
    machine = Machine(_with_wrong_host_key(playground_config), sleep=sleeps)  # noqa: F811
    log = StatusLog(machine)
    await machine.connect()
    await asyncio.wait_for(sleeps.exhausted.wait(), 10)
    await machine.close()
    assert "up" not in log.seen
    assert "HostKeyNotVerifiable" in caplog.text  # refused for this reason


async def test_only_the_configured_key_is_offered(
    playground_config: PlaygroundConfig,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    """Neither an agent nor ~/.ssh helps when the configured key is the wrong one."""
    right_key = tmp_path / ".ssh/id_ed25519"
    right_key.parent.mkdir()
    right_key.write_text(playground_config.key)
    right_key.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    short_dir = tempfile.mkdtemp(dir="/tmp")  # noqa: S108  (a unix socket's path is limited)
    agent = subprocess.run(  # noqa: ASYNC221, S603
        ["ssh-agent", "-s", "-a", f"{short_dir}/agent"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    values = dict(p.strip().split("=", 1) for p in agent.split(";") if "=" in p)
    try:
        monkeypatch.setenv("SSH_AUTH_SOCK", values["SSH_AUTH_SOCK"])
        subprocess.run(  # noqa: ASYNC221, S603
            ["ssh-add", "-q", str(right_key)],  # noqa: S607
            capture_output=True,
            check=True,
        )
        wrong = _other_key().export_private_key().decode()
        sleeps = Sleeps(allowed=0)
        machine = Machine(replace(playground_config, key=wrong), sleep=sleeps)  # noqa: F811
        log = StatusLog(machine)
        await machine.connect()
        await asyncio.wait_for(sleeps.exhausted.wait(), 10)
        await machine.close()
    finally:
        subprocess.run(  # noqa: ASYNC221, S603
            ["kill", values["SSH_AGENT_PID"]],  # noqa: S607
            check=False,
        )
        shutil.rmtree(short_dir)
    assert "up" not in log.seen
    assert "PermissionDenied" in caplog.text


async def test_no_key_material_at_the_librarys_debug_level(
    playground_config: PlaygroundConfig,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
):
    logger = logging.getLogger("asyncssh")
    level = logger.level
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="asyncssh")
    asyncssh.set_debug_level(3)
    try:
        machine = Machine(playground_config)  # noqa: F811
        await connected(machine)
        await machine.run("true", 10)
        await machine.close()
        broken = Machine(replace(playground_config, key=playground_config.key[:-60]))
        broken_log = StatusLog(broken)
        await broken.connect()
        await broken_log.wait_for("down")
        await broken.close()
    finally:
        asyncssh.set_debug_level(1)
        logger.setLevel(level)
    logged = caplog.text
    assert "Auth for user playground succeeded" in logged  # the library did log
    key = asyncssh.import_private_key(playground_config.key)
    seed = key.pyca_key.private_bytes_raw()
    secrets = [
        *(line for line in playground_config.key.splitlines() if len(line) > 40),
        seed.hex(),
        repr(seed)[2:-1],
    ]
    for text in (logged, repr(machine), str(vars(playground_config)["problems"])):
        # any() keeps a failing assert from printing the key
        assert not any(secret in text for secret in secrets)


# run


async def test_run_returns_exit_code_and_both_outputs(machine: Machine):  # noqa: F811
    result = await machine.run("echo out; echo err >&2; printf '\\377'; exit 7", 10)
    assert result.exit_code == 7
    assert result.stdout == "out\n�"
    assert result.stderr == "err\n"
    assert not result.truncated


async def test_a_script_ended_by_a_signal_has_a_negative_exit_code(
    machine: Machine,  # noqa: F811
):
    assert (await machine.run("kill -TERM $$", 10)).exit_code == -15


async def test_run_takes_the_script_on_stdin(machine: Machine):  # noqa: F811
    result = await machine.run("marker=1; ps -o args", 10)
    assert "ps -o args" in result.stdout
    assert "marker" not in result.stdout


async def test_run_times_out_and_stops_the_script(machine: Machine):  # noqa: F811
    with pytest.raises(TimeoutError):
        await machine.run("sleep 4711; true", 0.5)
    await asyncio.sleep(0.2)
    assert "sleep 4711" not in (await machine.run("ps -o args", 10)).stdout
    assert machine.status == "up"


async def test_a_cancelled_run_stops_the_script(machine: Machine):  # noqa: F811
    task = asyncio.create_task(machine.run("sleep 4712; true", 30))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert "sleep 4712" not in (await machine.run("ps -o args", 10)).stdout


async def test_output_is_bounded_and_the_exit_code_still_arrives(
    machine: Machine,  # noqa: F811
):
    result = await machine.run("yes | head -c 5000000; yes | head -c 3000000 >&2; exit 3", 20)
    assert result.exit_code == 3
    assert result.truncated
    assert len(result.stdout) == len(result.stderr) == OUTPUT_LIMIT_BYTES


async def test_run_fails_when_the_link_drops(
    playground_config: PlaygroundConfig,  # noqa: F811
):
    machine = Machine(playground_config, sleep=Sleeps(allowed=0))  # noqa: F811
    await connected(machine)
    tasks = asyncio.all_tasks()
    with pytest.raises(MachineDown):
        await machine.run("kill -KILL $PPID; sleep 20", 10)
    with pytest.raises(MachineDown):
        await machine.run("true", 10)
    await machine.close()
    assert asyncio.all_tasks() <= tasks


async def test_run_fails_when_the_link_is_closed(machine: Machine):  # noqa: F811
    task = asyncio.create_task(machine.run("sleep 20", 30))
    await asyncio.sleep(0.3)
    await machine.close()
    with pytest.raises(MachineDown):
        await asyncio.wait_for(task, 2)


async def test_runs_share_the_link(machine: Machine):  # noqa: F811
    results = await asyncio.gather(*(machine.run(f"echo {n}", 10) for n in range(5)))
    assert [result.stdout for result in results] == [f"{n}\n" for n in range(5)]


async def test_clean_removes_what_a_test_left(machine: Machine):  # noqa: F811
    left = """
mkdir -p samples
docker create nginx:alpine-slim
nohup sleep 4713 > /dev/null 2>&1 &
sleep 0.2
"""
    assert (await machine.run(left, 20)).exit_code == 0
    await clean(machine)
    result = await machine.run("ls; docker ps -aq; ps -o args; docker image ls -q | wc -l", 10)
    assert "samples" not in result.stdout
    assert "sleep 4713" not in result.stdout
    assert int(result.stdout.splitlines()[-1]) >= 2
