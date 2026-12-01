"""The test stack's playground machine for backend tests (spec 023): real SSH, real Docker.

Import the fixtures a module needs. Nothing here skips: without the machine, tests fail
(constitution 4). Keys are read on every use, since a recreated container has new ones.
"""

import asyncio
import base64
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.playground.config import PlaygroundConfig, load_playground_config
from app.playground.machine import Machine, Status

STATE = Path(__file__).resolve().parents[1] / "playground-machine/.state"

# Base images stay. Orphans (parent 1) are what a closed terminal or a killed script left.
_CLEAN = """
pkill -KILL -u playground -P 1
docker ps -aq | xargs -r docker rm -fv
docker network prune -f
docker volume prune -af
rm -rf "$HOME/samples"
docker info
"""


def playground_env() -> dict[str, str]:
    """The settings the app needs to reach the test machine."""
    key = (STATE / "client_ed25519_key").read_bytes()
    return {
        "PLAYGROUND_SSH_HOST": "127.0.0.1",
        "PLAYGROUND_SSH_PORT": os.environ.get("TEST_PLAYGROUND_SSH_PORT", "58422"),
        "PLAYGROUND_SSH_USER": "playground",
        "PLAYGROUND_SSH_KEY": base64.b64encode(key).decode(),
        "PLAYGROUND_SSH_HOST_KEY": (STATE / "machine/ssh_host_ed25519_key.pub").read_text(),
    }


class StatusLog:
    """Every status a machine announces."""

    def __init__(self, machine: Machine) -> None:
        self.seen: list[Status] = []
        self._machine = machine
        self._changed = asyncio.Event()
        machine.on_status(self._record)

    def _record(self, status: Status) -> None:
        self.seen.append(status)
        self._changed.set()

    async def wait_for(self, status: Status, timeout: float = 10) -> None:  # noqa: ASYNC109
        async with asyncio.timeout(timeout):
            while self._machine.status != status:
                self._changed.clear()
                await self._changed.wait()


async def connected(machine: Machine) -> Machine:
    log = StatusLog(machine)
    await machine.connect()
    await log.wait_for("up")
    return machine


async def clean(machine: Machine) -> None:
    result = await machine.run(_CLEAN, 60)
    assert result.exit_code == 0, result.stderr


@pytest.fixture
def playground_config() -> PlaygroundConfig:
    config = load_playground_config(playground_env())
    assert config.configured, config.problems
    return config


@pytest.fixture
async def machine(playground_config: PlaygroundConfig) -> AsyncIterator[Machine]:
    """The machine, connected, without anything an earlier test left on it."""
    machine = Machine(playground_config)
    try:
        await connected(machine)
        await clean(machine)
        yield machine
    finally:
        await machine.close()
