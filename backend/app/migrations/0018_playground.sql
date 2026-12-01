-- Spec 023 (Docker playground), plan "Data model". No cascades, nothing dropped.
-- Typing permissions, page tokens and terminal output are never stored.

create table playground_session (
    id              uuid primary key default gen_random_uuid(),
    title           text not null default 'Docker playground',
    host_account_id text not null,
    host_name       text not null,
    created_at      timestamptz not null default now(),
    last_active_at  timestamptz not null default now(),
    stale_at        timestamptz null
);

-- FR-4: a session's link can be replaced, so its invites are rows of their own.
create table playground_invite (
    invite_id  text primary key,
    session_id uuid not null references playground_session (id),
    created_at timestamptz not null default now(),
    retired_at timestamptz null
);
create unique index playground_invite_current on playground_invite (session_id)
    where retired_at is null;

create table playground_participant (
    id                uuid primary key default gen_random_uuid(),
    session_id        uuid not null references playground_session (id),
    name              text not null check (char_length(name) between 1 and 30),
    account_id        text null,
    -- sha256 hex of the rejoin token
    rejoin_token_hash text not null unique check (rejoin_token_hash ~ '^[0-9a-f]{64}$'),
    color             int  not null check (color between 0 and 4),
    joined_at         timestamptz not null default now(),
    removed_at        timestamptz null,
    hidden_at         timestamptz null,          -- as the other kinds (0007): off the profile list
    check (hidden_at is null or account_id is not null)
);
create unique index playground_participant_account on playground_participant (account_id, session_id)
    where account_id is not null;
create index playground_participant_session on playground_participant (session_id, joined_at, id);

-- Same columns and checks as presentation_chat_message.
create table playground_chat_message (
    id             bigserial primary key,
    session_id     uuid not null references playground_session (id),
    participant_id uuid not null references playground_participant (id),
    sender_name    text not null,
    body           text null,
    sent_at        timestamptz not null,
    removed_at     timestamptz null,
    removed_by_sub text null,
    kind           text not null default 'text' check (kind in ('text', 'gif')),
    gif_id         text null,
    gif_title      text null,                   -- '' when GIPHY gives none
    gif_url        text null,
    gif_still_url  text null,
    gif_width      int  null,
    gif_height     int  null,
    check ((removed_at is null) = (removed_by_sub is null)),
    -- coalesce: a check that evaluates to NULL passes in Postgres.
    constraint playground_chat_message_kind_shape check (coalesce(
        (kind = 'text' and char_length(body) between 1 and 2000
            and gif_id is null and gif_title is null and gif_url is null
            and gif_still_url is null and gif_width is null and gif_height is null)
     or (kind = 'gif' and body is null
            and gif_id is not null and gif_title is not null
            and gif_url ~ '^https?://' and gif_still_url ~ '^https?://'
            and gif_width > 0 and gif_height > 0),
        false))
);
create index playground_chat_message_session on playground_chat_message (session_id, id);

-- FR-21: who did what and when. `session_id` has no foreign key: the record outlives its session.
create table playground_event (
    id               bigserial primary key,
    session_id       uuid not null,
    at               timestamptz not null default now(),
    actor_name       text not null,
    actor_account_id text null,
    kind             text not null check (kind in (
        'session_created', 'session_deleted', 'connected', 'disconnected', 'typing_allowed',
        'typing_withdrawn', 'typing_lapsed', 'participant_removed', 'invite_replaced',
        'terminal_opened', 'terminal_closed', 'reset')),
    detail           jsonb not null default '{}' check (jsonb_typeof(detail) = 'object')
);

-- Spec 019 FR-8's tombstone covers playground sessions too.
alter table deleted_session drop constraint deleted_session_kind_check;
alter table deleted_session add constraint deleted_session_kind_check
    check (kind in ('coding', 'learning', 'presentation', 'chess', 'rps', 'playground'));
