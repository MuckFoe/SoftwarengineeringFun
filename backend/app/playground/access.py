"""Who may use the playground machine in one session (spec 023 plan, Pure logic).

Pure, in memory, nothing stored: a new instance (api restart) grants nobody, which
is the safe direction. Participants are known by id only; whoever was never
mentioned here is a watcher. Whether the *caller* may change a grant is the edge's
check, made with `role`.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

Role = Literal["admin", "typist", "watcher"]

ADMIN_AWAY = timedelta(minutes=10)


class Access:
    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._admins: set[str] = set()
        # Insertion-ordered, so lapses are reported in the order they were granted.
        self._granted: dict[str, None] = {}
        self._lapsed: dict[str, None] = {}  # lapsed, not yet reported by `tick`
        self._no_admin_since: datetime | None = clock()

    def role(self, participant_id: str) -> Role:
        self._expire()
        if participant_id in self._admins:
            return "admin"
        return "typist" if participant_id in self._granted else "watcher"

    def admin_joined(self, participant_id: str) -> None:
        # First: an admin who returns after a late tick must not rescue lapsed grants (FR-7).
        self._expire()
        self._admins.add(participant_id)
        self._no_admin_since = None
        # An admin needs no grant, and must not fall back on one when the role is lost.
        self._forget(participant_id)

    def admin_left(self, participant_id: str) -> None:
        if participant_id not in self._admins:
            return
        self._admins.remove(participant_id)
        if not self._admins:
            self._no_admin_since = self._clock()

    def allow(self, participant_id: str) -> None:
        self._expire()
        if participant_id in self._admins:
            return
        self._lapsed.pop(participant_id, None)
        self._granted[participant_id] = None

    def withdraw(self, participant_id: str) -> None:
        self._expire()
        self._forget(participant_id)

    def remove(self, participant_id: str) -> None:
        self.withdraw(participant_id)
        self.admin_left(participant_id)

    def tick(self) -> list[str]:
        """Participants who lapsed since the last call; each is reported once."""
        self._expire()
        lapsed = list(self._lapsed)
        self._lapsed.clear()
        return lapsed

    def _expire(self) -> None:
        since = self._no_admin_since
        if since is not None and self._clock() - since >= ADMIN_AWAY:
            self._lapsed |= self._granted
            self._granted.clear()

    def _forget(self, participant_id: str) -> None:
        self._granted.pop(participant_id, None)
        self._lapsed.pop(participant_id, None)
