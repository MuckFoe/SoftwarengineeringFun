"""Spec 023 task 2: who may use the machine (FR-2 to FR-5, FR-7; AC-3, AC-4, AC-7)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.playground.access import ADMIN_AWAY, Access


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def access(clock: Clock) -> Access:
    return Access(clock)


@pytest.fixture
def granted(access: Access) -> Access:
    """An admin is present and has allowed a guest."""
    access.admin_joined("admin")
    access.allow("guest")
    return access


def test_the_limit_is_10_minutes() -> None:
    assert ADMIN_AWAY == timedelta(minutes=10)


def test_fr2_everyone_but_admins_is_a_watcher_and_so_is_an_unknown_participant(
    access: Access,
) -> None:
    access.admin_joined("admin")
    assert access.role("admin") == "admin"
    assert access.role("guest") == "watcher"
    assert access.role("") == "watcher"


def test_ac3_an_allowed_guest_is_a_typist_here_and_a_watcher_in_another_session(
    granted: Access, clock: Clock
) -> None:
    other = Access(clock)
    other.admin_joined("admin")
    assert granted.role("guest") == "typist"
    assert other.role("guest") == "watcher"


def test_allowing_one_participant_changes_nobody_else(granted: Access) -> None:
    assert granted.role("second") == "watcher"


def test_ac4_withdrawing_makes_the_typist_a_watcher_at_once(granted: Access) -> None:
    granted.withdraw("guest")
    assert granted.role("guest") == "watcher"


def test_ac4_after_removal_a_rejoin_is_a_watcher(granted: Access) -> None:
    granted.remove("guest")
    assert granted.role("guest") == "watcher"
    granted.allow("guest")
    assert granted.role("guest") == "typist"


def test_withdrawing_from_or_removing_someone_without_a_grant_is_harmless(granted: Access) -> None:
    granted.withdraw("stranger")
    granted.remove("stranger")
    assert granted.role("guest") == "typist"
    assert granted.role("admin") == "admin"


def test_an_admin_keeps_typing_whatever_grant_is_given_or_withdrawn(access: Access) -> None:
    access.admin_joined("admin")
    access.withdraw("admin")
    assert access.role("admin") == "admin"


@pytest.mark.parametrize("allow_first", [True, False])
def test_an_admin_who_leaves_or_loses_the_role_keeps_no_grant(
    access: Access, allow_first: bool
) -> None:
    access.admin_joined("other")
    if allow_first:
        access.allow("admin")
    access.admin_joined("admin")
    if not allow_first:
        access.allow("admin")
    access.admin_left("admin")
    assert access.role("admin") == "watcher"


def test_a_removed_admin_is_no_admin_until_joining_again(access: Access) -> None:
    access.admin_joined("admin")
    access.remove("admin")
    assert access.role("admin") == "watcher"
    access.admin_joined("admin")
    assert access.role("admin") == "admin"


def test_ac7_still_a_typist_at_9_59(granted: Access, clock: Clock) -> None:
    granted.admin_left("admin")
    clock.advance(599)
    assert granted.tick() == []
    assert granted.role("guest") == "typist"


def test_ac7_at_10_minutes_every_typist_lapses_and_is_reported_once(
    granted: Access, clock: Clock
) -> None:
    granted.allow("second")
    granted.admin_left("admin")
    clock.advance(600)
    assert granted.tick() == ["guest", "second"]
    assert granted.role("guest") == "watcher"
    assert granted.role("second") == "watcher"
    assert granted.tick() == []


def test_ac7_a_lapsed_grant_does_not_come_back_with_the_admin(
    granted: Access, clock: Clock
) -> None:
    granted.admin_left("admin")
    clock.advance(600)
    granted.tick()
    granted.admin_joined("admin")
    assert granted.role("guest") == "watcher"
    granted.allow("guest")
    assert granted.role("guest") == "typist"


def test_ac7_a_late_tick_gives_nobody_extra_time(granted: Access, clock: Clock) -> None:
    granted.admin_left("admin")
    clock.advance(600)
    assert granted.role("guest") == "watcher"
    assert granted.tick() == ["guest"]


def test_ac7_an_admin_back_before_a_late_tick_does_not_rescue_the_grant(
    granted: Access, clock: Clock
) -> None:
    granted.admin_left("admin")
    clock.advance(600)
    granted.admin_joined("admin")
    assert granted.role("guest") == "watcher"
    assert granted.tick() == ["guest"]
    assert granted.tick() == []


def test_a_participant_allowed_again_before_the_tick_is_not_reported_as_lapsed(
    granted: Access, clock: Clock
) -> None:
    granted.admin_left("admin")
    clock.advance(600)
    granted.admin_joined("admin")
    granted.allow("guest")
    assert granted.tick() == []
    assert granted.role("guest") == "typist"


@pytest.mark.parametrize("act", ["withdraw", "remove"])
def test_a_participant_withdrawn_or_removed_before_the_tick_is_not_reported_as_lapsed(
    granted: Access, clock: Clock, act: str
) -> None:
    granted.admin_left("admin")
    clock.advance(600)
    getattr(granted, act)("guest")
    assert granted.tick() == []


def test_ac7_a_second_admin_present_keeps_the_grant(granted: Access, clock: Clock) -> None:
    granted.admin_joined("second admin")
    granted.admin_left("admin")
    clock.advance(6000)
    assert granted.tick() == []
    assert granted.role("guest") == "typist"


def test_ac7_the_count_starts_with_the_last_admin_to_leave(granted: Access, clock: Clock) -> None:
    granted.admin_joined("second admin")
    granted.admin_left("admin")
    clock.advance(6000)
    granted.admin_left("second admin")
    clock.advance(599)
    assert granted.tick() == []
    clock.advance(1)
    assert granted.tick() == ["guest"]


def test_ac7_an_admin_back_at_9_59_restarts_the_count(granted: Access, clock: Clock) -> None:
    granted.admin_left("admin")
    clock.advance(599)
    granted.admin_joined("admin")
    granted.admin_left("admin")
    clock.advance(599)
    assert granted.tick() == []
    clock.advance(1)
    assert granted.tick() == ["guest"]


def test_ac7_others_leaving_does_not_restart_the_count(granted: Access, clock: Clock) -> None:
    granted.admin_left("admin")
    clock.advance(599)
    granted.admin_left("admin")
    granted.admin_left("guest")
    granted.remove("stranger")
    clock.advance(1)
    assert granted.tick() == ["guest"]


def test_ac7_removing_the_last_admin_starts_the_count(granted: Access, clock: Clock) -> None:
    granted.remove("admin")
    clock.advance(599)
    assert granted.tick() == []
    clock.advance(1)
    assert granted.tick() == ["guest"]


def test_ac7_a_long_session_with_the_admin_present_lapses_nobody(
    granted: Access, clock: Clock
) -> None:
    clock.advance(86_400)
    assert granted.tick() == []
    assert granted.role("guest") == "typist"


def test_a_grant_without_any_admin_present_does_not_outlive_10_minutes(
    access: Access, clock: Clock
) -> None:
    access.allow("guest")
    clock.advance(600)
    assert access.role("guest") == "watcher"


def test_ac7_a_new_instance_grants_nobody(granted: Access, clock: Clock) -> None:
    restarted = Access(clock)
    assert restarted.role("guest") == "watcher"
    restarted.admin_joined("admin")
    assert restarted.role("guest") == "watcher"
    assert restarted.tick() == []
