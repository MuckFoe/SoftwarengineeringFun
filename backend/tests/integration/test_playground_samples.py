"""Spec 023 task 25: uploading and restoring the samples (FR-17, AC-17), against the real test
machine."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.playground.config import PlaygroundConfig
from app.playground.machine import Machine, MachineDown, UploadFailed
from app.playground.samples import SAMPLES, Samples
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    connected,
    machine,
    playground_config,
)

# Root owns what containers leave in a mounted directory.
CLEAN = """
rm -rf samples samples.* .samples.* elsewhere 2> /dev/null
test -z "$(ls -d samples* .samples* 2> /dev/null)" || docker run --rm -v "$HOME:/home" \
 python:3.12-alpine sh -c 'rm -rf /home/samples* /home/.samples*'
"""
LEAVE_ROOT_FILE = (
    "docker run --rm -v ~/samples:/s python:3.12-alpine"
    " sh -c 'mkdir /s/web-app/data && echo root > /s/web-app/data/file'"
)
LIST = "find . -type f -exec sha256sum {} + | sort -k 2; find . -type d | sort"


@pytest.fixture
async def home(machine: Machine) -> AsyncIterator[Machine]:  # noqa: F811
    """The machine, with none of these tests' files in the home directory."""
    await sh(machine, CLEAN)
    yield machine
    await sh(machine, CLEAN)


async def sh(machine: Machine, script: str) -> str:  # noqa: F811
    result = await machine.run(script, 30)
    assert result.exit_code == 0, result.stderr
    return result.stdout


async def listing(machine: Machine, directory: str = "samples") -> str:  # noqa: F811
    return await sh(machine, f"cd {directory} && {{ {LIST}; }}")


async def names(machine: Machine) -> list[str]:  # noqa: F811
    """Everything of the samples in the home directory, hidden or not."""
    return (await sh(machine, "ls -A | grep samples || true")).split()


def expected(tree: Path = SAMPLES) -> str:
    paths = sorted(tree.rglob("*"), key=lambda path: f"./{path.relative_to(tree)}")
    files = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  ./{path.relative_to(tree)}\n"
        for path in paths
        if path.is_file()
    ]
    directories = [f"./{path.relative_to(tree)}\n" for path in paths if path.is_dir()]
    return "".join([*files, ".\n", *directories])


async def original(machine: Machine) -> None:  # noqa: F811
    assert await listing(machine) == expected()


async def test_missing_samples_are_uploaded(home: Machine):
    assert {path.name for path in SAMPLES.iterdir()} >= {"static-page", "web-app", "messages"}
    await Samples(home).ensure()
    await original(home)
    assert await names(home) == ["samples"]


@pytest.mark.parametrize(
    "existing", ["mkdir samples && echo mine > samples/file", "ln -s nowhere samples"]
)
async def test_what_is_there_already_is_kept(home: Machine, existing: str):
    await sh(home, existing)
    before = await sh(home, "ls -lR samples; readlink samples || true")
    await Samples(home).ensure()
    assert await sh(home, "ls -lR samples; readlink samples || true") == before
    assert await names(home) == ["samples"]


async def test_edited_samples_are_original_again(home: Machine):
    samples = Samples(home)
    await samples.ensure()
    await sh(
        home,
        "cd samples && echo mine >> web-app/server.py && rm -r messages"
        " && mkdir static-page/new && echo x > static-page/new/file && echo y > .hidden",
    )
    assert await listing(home) != expected()
    for _ in range(2):
        await samples.restore()
        await original(home)
        assert await names(home) == ["samples"]


async def test_missing_samples_are_restored(home: Machine):
    await Samples(home).restore()
    await original(home)
    assert await names(home) == ["samples"]


async def test_a_root_owned_file_does_not_stop_a_restore(home: Machine):
    samples = Samples(home)
    await samples.ensure()
    for _ in range(2):
        await sh(home, LEAVE_ROOT_FILE)
        await samples.restore()
        await original(home)
    # As far as possible: only what root owns is left.
    old = [name for name in await names(home) if name != "samples"]
    assert len(old) == 2
    for name in old:
        assert name.startswith("samples.old-")
        assert await sh(home, f"cd {name} && find . -type f") == "./web-app/data/file\n"


async def test_a_link_in_place_of_the_samples_is_not_followed(home: Machine):
    await sh(home, "mkdir elsewhere && echo mine > elsewhere/file && ln -s elsewhere samples")
    await Samples(home).restore()
    await original(home)
    assert await sh(home, "ls elsewhere; cat elsewhere/file") == "file\nmine\n"
    assert await names(home) == ["samples"]


async def test_calls_at_the_same_time_take_turns(home: Machine):
    samples = Samples(home)
    await asyncio.gather(samples.ensure(), samples.restore(), samples.ensure(), samples.restore())
    await original(home)
    assert await names(home) == ["samples"]


# Interrupted uploads


@pytest.fixture
def large(tmp_path: Path) -> Path:
    """Samples whose upload takes long enough to be interrupted."""
    root = tmp_path / "large"
    root.mkdir()
    (root / "a").write_text("a\n")
    # Not sparse: holes are not sent.
    (root / "big").write_bytes(b"x" * 100_000_000)
    return root


@pytest.fixture
async def other(playground_config: PlaygroundConfig) -> AsyncIterator[Machine]:  # noqa: F811
    """A second link, which a test may lose."""
    other = Machine(playground_config)
    try:
        yield await connected(other)
    finally:
        await other.close()


async def interrupt(home: Machine, other: Machine, task: asyncio.Task, how: str) -> None:
    """Ends the upload once part of the large file is there."""
    await sh(
        home,
        "for _ in $(seq 200); do"
        " test -n \"$(find . -path '*samples*' -name big -size +0)\" && exit; sleep .02; done;"
        " exit 1",
    )
    assert not task.done()
    if how == "link":
        await other.close()
        with pytest.raises(MachineDown):
            await task
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("how", ["link", "cancelled"])
async def test_an_interrupted_restore_keeps_the_old_samples(
    home: Machine, other: Machine, large: Path, how: str
):
    samples = Samples(home)
    await samples.ensure()
    await sh(home, "echo mine > samples/mine")
    before = await listing(home)

    task = asyncio.create_task(Samples(other, large).restore())
    await interrupt(home, other, task, how)
    assert await listing(home) == before

    await samples.restore()
    await original(home)
    assert await names(home) == ["samples"]


@pytest.mark.parametrize("how", ["link", "cancelled"])
async def test_an_interrupted_first_upload_leaves_no_samples(
    home: Machine, other: Machine, large: Path, how: str
):
    task = asyncio.create_task(Samples(other, large).ensure())
    await interrupt(home, other, task, how)
    assert "samples" not in await names(home)

    await Samples(home).ensure()
    await original(home)
    assert await names(home) == ["samples"]


async def test_a_failed_upload_keeps_the_old_samples_and_the_next_call_works(
    home: Machine, tmp_path: Path
):
    samples = Samples(home, tmp_path / "missing")
    await sh(home, "mkdir samples && echo mine > samples/file")
    for _ in range(2):
        with pytest.raises(UploadFailed):
            await samples.restore()
        assert await sh(home, "ls samples; cat samples/file") == "file\nmine\n"
    await Samples(home).restore()
    await original(home)
    assert await names(home) == ["samples"]


async def test_samples_that_cannot_be_put_in_place_are_reported(home: Machine):
    """A mount point cannot be renamed."""
    on_machine = "docker run --rm --privileged --pid=host python:3.12-alpine nsenter -t 1 -m"
    await sh(
        home,
        "mkdir samples && echo mine > samples/file &&"
        f" {on_machine} mount --bind /home/playground/samples /home/playground/samples",
    )
    try:
        with pytest.raises(UploadFailed):
            await Samples(home).restore()
    finally:
        await sh(home, f"{on_machine} umount -l /home/playground/samples")
    assert await sh(home, "ls samples; cat samples/file") == "file\nmine\n"


async def test_without_a_link_nothing_is_uploaded(playground_config: PlaygroundConfig):  # noqa: F811
    samples = Samples(Machine(playground_config))
    with pytest.raises(MachineDown):
        await samples.ensure()
    with pytest.raises(MachineDown):
        await samples.restore()
