"""Account reads and writes (spec 012 plan.md "Python signatures"): the recent-sessions
list across the session kinds, hiding a session, and account preferences. FR-2, FR-4,
FR-12, FR-13, FR-15, FR-16, NFR-1, NFR-4. Spec 019: the host rule and `can_delete` (FR-0–FR-3).
Spec 023: playground sessions (FR-23, FR-24).

Every query is keyed by the caller's `account_sub` and driven by each participant table's
`(account_sub, session_id)` index.
"""

import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import asyncpg

from app.playground import repo as playground_repo

Kind = Literal["coding", "learning", "presentation", "chess", "rps", "playground"]
Appearance = Literal["light", "dark", "system"]
TextSize = Literal["xs", "s", "m", "l", "xl"]


@dataclass(frozen=True)
class RecentSession:
    kind: Kind
    invite_id: str
    title: str
    last_activity_at: datetime
    stale: bool
    hosted_by_me: bool
    can_delete: bool


# Spec 019 FR-0, the host rule: each kind's host account, an expression over its session row.
# Coding, learning: the recorded starter, else the first signed-in participant to join.
# Chess and rps (spec 021): the recorded starter, else the starter participant's account, else
# the first signed-in participant. Presentation: the presenter (`host_participant_id`).
# Null: no host.
HOST_SUB: dict[str, str] = {
    "coding": """coalesce(s.started_by_sub,
                 (select fp.account_sub from participant fp
                   where fp.session_id = s.id and fp.account_sub is not null
                   order by fp.joined_at, fp.id limit 1))""",
    "learning": """coalesce(ls.started_by_sub,
                   (select fp.account_sub from learning_participant fp
                     where fp.session_id = ls.id and fp.account_sub is not null
                     order by fp.joined_at, fp.id limit 1))""",
    "presentation": """(select hp.account_sub from presentation_participant hp
                         where hp.id = ps.host_participant_id)""",
    "chess": """coalesce(cs.started_by_sub,
                (select sp.account_sub from chess_participant sp
                  where sp.id = cs.starter_participant_id),
                (select fp.account_sub from chess_participant fp
                  where fp.session_id = cs.id and fp.account_sub is not null
                  order by fp.joined_at, fp.id limit 1))""",
    "rps": """coalesce(rs.started_by_sub,
              (select sp.account_sub from rps_participant sp
                where sp.id = rs.starter_participant_id),
              (select fp.account_sub from rps_participant fp
                where fp.session_id = rs.id and fp.account_sub is not null
                order by fp.joined_at, fp.id limit 1))""",
}

# Titles: coding — the current problem's (deleted problems keep theirs); learning — the
# session's lesson version; presentation — the presentation of the session's version; chess and
# rps — the game's name.
# Stale is each kind's `stale_at` rule. Hidden participants are left out (FR-13).
# `hosted_by_me`: the kind's HOST_SUB is the caller (spec 019 FR-0).
_RECENT_SESSIONS = f"""
select 'coding' as kind, s.invite_id, pr.title, s.last_activity_at,
       s.stale_at is not null as stale, coalesce({HOST_SUB["coding"]} = $1, false) as hosted_by_me
  from participant p
  join session s on s.id = p.session_id
  join problem pr on pr.id = s.current_problem_id
 where p.account_sub = $1 and p.hidden_at is null
union all
select 'learning', ls.invite_id, lv.content->>'title', ls.last_activity_at,
       ls.stale_at is not null, coalesce({HOST_SUB["learning"]} = $1, false)
  from learning_participant p
  join learning_session ls on ls.id = p.session_id
  join lesson_version lv on lv.id = ls.lesson_version_id
 where p.account_sub = $1 and p.hidden_at is null
union all
select 'presentation', ps.invite_id, pres.title, ps.last_activity_at,
       ps.stale_at is not null, coalesce(ps.host_participant_id = p.id, false)
  from presentation_participant p
  join presentation_session ps on ps.id = p.session_id
  join presentation_version pv on pv.id = ps.version_id
  join presentation pres on pres.id = pv.presentation_id
 where p.account_sub = $1 and p.hidden_at is null
union all
select 'chess', cs.invite_id, 'Chess', cs.last_activity_at,
       cs.stale_at is not null, coalesce({HOST_SUB["chess"]} = $1, false)
  from chess_participant p
  join chess_session cs on cs.id = p.session_id
 where p.account_sub = $1 and p.hidden_at is null and cs.deleted_at is null
union all
select 'rps', rs.invite_id, 'Rock Paper Siege', rs.last_activity_at,
       rs.stale_at is not null, coalesce({HOST_SUB["rps"]} = $1, false)
  from rps_participant p
  join rps_session rs on rs.id = p.session_id
 where p.account_sub = $1 and p.hidden_at is null and rs.deleted_at is null
order by last_activity_at desc, invite_id
"""  # noqa: S608  (HOST_SUB is fixed SQL, not input)

# Spec 023 FR-23, FR-24: the sessions the account is in, and for an admin ($2) also those they
# host, joined or not. The row carries the current invite, which a removed participant must not
# get this way (FR-4).
_RECENT_PLAYGROUND = """
select 'playground' as kind, inv.invite_id, s.title, s.last_active_at as last_activity_at,
       s.stale_at is not null as stale, s.host_account_id = $1 as hosted_by_me
  from playground_session s
  join playground_invite inv on inv.session_id = s.id and inv.retired_at is null
  left join playground_participant p on p.session_id = s.id and p.account_id = $1
 where p.hidden_at is null
   and ((p.id is not null and p.removed_at is null) or ($2 and s.host_account_id = $1))
"""


async def recent_sessions(
    conn: asyncpg.Connection, account_sub: str, *, is_admin: bool = False
) -> list[RecentSession]:
    """Every non-hidden session the account has a participant in, most recent first. Spec 019
    FR-1–FR-3: `can_delete` is true for the session's host, and for every row of an admin; a
    playground session is only an admin's to delete (spec 023)."""
    rows = await conn.fetch(_RECENT_SESSIONS, account_sub)
    rows += await conn.fetch(_RECENT_PLAYGROUND, account_sub, is_admin)
    sessions = [
        RecentSession(
            **dict(row),
            can_delete=is_admin or (row["hosted_by_me"] and row["kind"] != "playground"),
        )
        for row in rows
    ]
    sessions.sort(key=lambda s: s.invite_id)
    sessions.sort(key=lambda s: s.last_activity_at, reverse=True)
    return sessions


# Each kind's (participant table, session table). Fixed names, never caller input.
_TABLES: dict[str, tuple[str, str]] = {
    "coding": ("participant", "session"),
    "learning": ("learning_participant", "learning_session"),
    "presentation": ("presentation_participant", "presentation_session"),
    "chess": ("chess_participant", "chess_session"),
    "rps": ("rps_participant", "rps_session"),
}


async def hide(conn: asyncpg.Connection, account_sub: str, kind: str, invite_id: str) -> bool:
    """FR-13: hide the session from the account's list. Only the caller's participant row
    changes. False (→ 404) alike for an unknown kind, an unknown session and a session the
    account isn't in (NFR-1). Idempotent."""
    if kind == "playground":
        return await _hide_playground(conn, account_sub, invite_id)
    tables = _TABLES.get(kind)
    if tables is None:
        return False
    participant, session = tables
    hidden = await conn.fetchval(
        f"""update {participant} p set hidden_at = now()
              from {session} s
             where s.id = p.session_id and s.invite_id = $2 and p.account_sub = $1
         returning p.id""",  # noqa: S608  (table names from _TABLES, not input)
        account_sub,
        invite_id,
    )
    return hidden is not None


async def _hide_playground(conn: asyncpg.Connection, account_sub: str, invite_id: str) -> bool:
    """By any invite of the session. A host who never joined has no row to mark, so one is
    added that counts as removed: not in the session, and revived by joining."""
    hidden = await conn.fetchval(
        """insert into playground_participant
                  (session_id, name, account_id, rejoin_token_hash, color, removed_at, hidden_at)
           select s.id, left(s.host_name, 30), $1, $3, 0, now(), now()
             from playground_invite inv
             join playground_session s on s.id = inv.session_id
            where inv.invite_id = $2
              and (s.host_account_id = $1
                   or exists (select 1 from playground_participant p
                               where p.session_id = s.id and p.account_id = $1))
           on conflict (account_id, session_id) where account_id is not null
           do update set hidden_at = now()
           returning id""",
        account_sub,
        invite_id,
        playground_repo.hash_token(secrets.token_urlsafe(32)),  # nobody holds this token
    )
    return hidden is not None


@dataclass(frozen=True)
class Preferences:
    appearance: Appearance
    chat_visible: bool
    text_size: TextSize


async def get_preferences(conn: asyncpg.Connection, account_sub: str) -> Preferences | None:
    """FR-15, FR-16: the account's stored preferences, or None before the first write."""
    row = await conn.fetchrow(
        "select appearance, chat_visible, text_size from account_preference where account_sub = $1",
        account_sub,
    )
    return None if row is None else Preferences(**dict(row))


async def put_preferences(
    conn: asyncpg.Connection,
    account_sub: str,
    appearance: str | None,
    chat_visible: bool | None,
    text_size: str | None = None,
) -> Preferences:
    """FR-15, FR-16, FR-18: upsert. A missing field keeps its stored value, or on the first
    write takes its default (`system`, `true`, `s`)."""
    row = await conn.fetchrow(
        """insert into account_preference (account_sub, appearance, chat_visible, text_size)
           values ($1, coalesce($2::text, 'system'), coalesce($3::boolean, true),
                   coalesce($4::text, 's'))
           on conflict (account_sub) do update
              set appearance = coalesce($2::text, account_preference.appearance),
                  chat_visible = coalesce($3::boolean, account_preference.chat_visible),
                  text_size = coalesce($4::text, account_preference.text_size),
                  updated_at = now()
           returning appearance, chat_visible, text_size""",
        account_sub,
        appearance,
        chat_visible,
        text_size,
    )
    return Preferences(**dict(row))
