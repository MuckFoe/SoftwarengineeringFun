"""The sample projects on the playground machine (spec 023 plan, "Samples"; FR-17).

They are uploaded under another name and renamed when complete, so that `~/samples` is never half
of them. No name on the machine comes from a user.
"""

import asyncio
import contextlib
import time
from collections.abc import Callable
from pathlib import Path

from app.playground.machine import Machine, MachineDown, UploadFailed

SAMPLES = Path(__file__).resolve().parents[3] / "playground/samples"

_SCRIPT_SECONDS = 30
# Someone may have filled them.
_REMOVE_SECONDS = 60

# The exit code answers: what a script prints could come from the user's shell start files.
_MISSING = "cd && ! test -e samples && ! test -L samples"
# Parts of uploads that were interrupted.
_REMOVE_PARTS = "cd && rm -rf .samples.new-*"
# -T: never into a directory that appeared under that name. A rename within the home directory
# works whoever owns the files inside.
_REPLACE = """
cd || exit 1
if test -e samples || test -L samples; then mv -fT samples {old} || exit 1; fi
mv -fT {new} samples && exit 0
mv -fT {old} samples
exit 1
"""
_REMOVE_OLD = "cd && rm -rf {old}"


class Samples:
    """One for each machine: its calls take turns.

    They raise `UploadFailed`, `TimeoutError` or `MachineDown`.
    """

    def __init__(self, machine: Machine, source: Path = SAMPLES) -> None:
        self._machine = machine
        self._source = source
        self._lock = asyncio.Lock()

    async def ensure(self) -> None:
        """Uploads the samples if there are none; what is there is kept as it is."""
        async with self._lock:
            if (await self._machine.run(_MISSING, _SCRIPT_SECONDS)).exit_code == 0:
                await self._replace()

    async def restore(self, check: Callable[[], None] | None = None) -> None:
        """Puts the original samples in place of whatever is there. `check` is called once it is
        its turn, and raises unless they still are to be."""
        async with self._lock:
            if check is not None:
                check()
            await self._replace()

    async def _replace(self) -> None:
        stamp = time.time_ns()
        old, new = f"samples.old-{stamp}", f".samples.new-{stamp}"
        with contextlib.suppress(TimeoutError):
            await self._machine.run(_REMOVE_PARTS, _REMOVE_SECONDS)
        await self._machine.put_tree(self._source, new)
        result = await self._machine.run(_REPLACE.format(old=old, new=new), _SCRIPT_SECONDS)
        if result.exit_code != 0:
            raise UploadFailed("the samples could not be put in place")
        # As far as possible: not what containers left as root. The samples are there already.
        with contextlib.suppress(TimeoutError, MachineDown):
            await self._machine.run(_REMOVE_OLD.format(old=old), _REMOVE_SECONDS)
