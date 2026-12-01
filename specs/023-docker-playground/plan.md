# 023 — Plan

Written from `spec.md` and the constitution only. Where the plan says "as the existing sessions do", the task reads that code and follows its naming; it doesn't invent a second pattern.

## Architecture

```
browser ── WebSocket (control + terminal bytes) ──┐
        ── HTTP/WS /api/playground/view/<token>/ ─┤
                                                  ▼
                        api (one process) ── SSH ──► playground machine
                                                     sshd, user in group docker
```

**One SSH connection** from `api` to the machine carries everything (NFR-7, NFR-2): terminals are PTY channels, Docker queries and the reset are exec channels, samples go over SFTP, and web pages go through direct-tcpip forwards. Nothing is installed on the machine beyond Docker and an SSH server, and nothing on it needs to be published to the internet. No network change (NFR-1). The hub's proxy needs one rule (amended 2026-12-01): no dot segments, however encoded, in paths under `/collab/`; see the RUNBOOK.

**State lives in the api process** (terminals, grants, view tokens, the connected session). `api` runs as one process. An api restart or deploy closes terminals and turns every non-admin into a watcher, which is the safe direction (FR-7); containers keep running.

### Backend modules: `backend/app/playground/`

| Module | Responsibility | May import |
|---|---|---|
| `config.py` | settings, "configured?" | — |
| `models.py` | tables | app db base |
| `machine.py` | `Machine`: SSH connect with pinned host key, exec, sftp, pty, port forward, reconnect | config |
| `terminals.py` | `TerminalManager`: up to 4 terminals, ring buffer, fan-out | machine |
| `samples.py` | upload and restore the sample projects | machine |
| `pages.py` | published ports, view tokens, HTTP/WS proxy, HTML rewriting | machine |
| `access.py` | who is admin / typist / watcher; pure logic with an injected clock | — |
| `service.py` | `Playground`: session lifecycle, connection ownership, events, reset | all above |
| `socket.py`, `routes.py` | WebSocket and HTTP edges; every permission check goes through `access.py` | service |

Dependencies point downward only. `routes`/`socket` hold no state. `Machine` ownership is `(owner_kind, owner_id)`, so a presentation session can own it (FR-6).

### Frontend modules: `frontend/src/playground/`

`PlaygroundWindow` (area: start, list, event record), `PlaygroundSessionWindow`, `TerminalPanel`, `TerminalGrid` (single / side by side), `BrowserPanel`, `ParticipantsPanel`, `playgroundSocket.ts`, `playgroundState.ts` (pure reducer), `playgroundApi.ts`, `playgroundTypes.ts`. Reuses `AppHeader`, `CopyInviteButton`, `Dialog`, `Banner`, `Button`, `Tabs`, `Inspector`, `ChatPane`, `LiveBadge`, `EmptyState`. New primitives: `TerminalPanel` and `BrowserPanel` (nothing existing fits).

### Machine connection

- `asyncssh.connect` with the configured key only, `known_hosts` = the configured host key, no agent, no agent/X11 forwarding, keepalive 10 s × 3.
- `authorized_keys` line on the machine: `restrict,pty,port-forwarding ssh-ed25519 …`.
- Desired state `connected` is set by an admin and cleared by disconnect. While set and the link is down: retry after 2, 5, 10, then every 30 s; status is broadcast (FR-20). Terminals of a lost link are shown as closed.

### Terminals

- Login shell in `~/samples` with `TERM=xterm-256color`. Number 1–4, renameable, default name `Terminal n`.
- Reader takes chunks of at most 64 KB into a 256 KB ring buffer, and flushes to clients at most every 16 ms.
- Each client has a 1 MB outgoing limit. Over it, that client's terminal bytes are dropped and it receives a fresh `snapshot` once drained. One slow client or loud terminal therefore blocks nobody (NFR-6); input is a separate direction, so an interrupt always goes through.
- A snapshot starts after the first newline in the buffer and is preceded by a terminal reset; afterwards the server nudges the window size so full-screen programs redraw (FR-11).
- Size: the last typist to resize wins; others scale or scroll.
- Closing (FR-12, FR-19): hangup, then channel close. Timers: 15 min with nobody connected; immediate on delete, stale, disconnect.

### Pages and their isolation (FR-13 to FR-16, NFR-3)

The hub has one hostname, so container pages share it with the app and the sign-in. They are made harmless as follows:

1. **Opaque origin.** The iframe has `sandbox="allow-scripts allow-forms"`, and *every* view response, errors included, carries `Content-Security-Policy: sandbox allow-scripts allow-forms; …`, so opening the URL directly is equally isolated. No same-origin, popups, top navigation, modals or downloads.
2. **CSP limited to its own prefix.** With `P` = `<PUBLIC_BASE_URL>/api/playground/view/<token>/`: `default-src P 'unsafe-inline' 'unsafe-eval' data: blob:`; `connect-src P` and its `wss:` form; `form-action P`; `frame-src P`; `object-src 'none'`; `base-uri 'none'`. This matters because the shared sign-in may use `SameSite=None` cookies, which would otherwise accompany requests to its paths.
3. **The app document gets `frame-src`** limited to its existing presentation frame path and the view path, so a page cannot navigate its own frame to another address. The task lists all frames the app uses before adding it.
4. **Token, not cookie.** An opaque page sends no app cookies, so the URL carries a 256-bit token bound to (session, participant, port), in memory only. Each request checks: token valid, participant present (60 s grace) and still a typist, session still owns the machine, port still published. Withdrawing revokes the token and cancels its open responses and WebSockets. Access logging redacts the token. A page can read its own token; it opens only that page.
5. **Headers are allow-listed.** To the container: method, path, query, body, `Accept*` (except encoding: `identity`), `Content-*`, `Range`, `If-*`, `User-Agent`; `Host: localhost:<port>`; `Origin` rewritten to match when present. Never `Cookie`, `Authorization`, `Referer`, `X-Forwarded-*`. From the container: `Content-Type`, `Content-Length`, `Content-Range`, `Accept-Ranges`, `Content-Language`, `ETag`, `Last-Modified`. Never `Set-Cookie`, `Clear-Site-Data`, the container's CSP, `Refresh` or service-worker headers. Added: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Access-Control-Allow-Origin: *` (module scripts and `fetch` need it from an opaque origin); preflights are answered by the proxy.
6. **Redirects** are not followed. `Location` is rewritten if it is relative or names the same port; anything else becomes a 502 page saying where it wanted to go.
7. **Where it can connect.** The only dial is an SSH forward to an address and port taken from the published-port list (wildcards become 127.0.0.1). No user input reaches the dial address.

**Published ports:** `docker ps --format '{{json .}}'` plus `docker inspect` port bindings, TCP only, cached 2 s, polled every 3 s while someone is present. One SSH-forwarded unix socket per port inside the api container, closed when the port leaves the list; `httpx` (UDS transport) and `websockets` (unix connect) speak to it.

**Paths:** apps expect to live at `/`. For HTML up to 5 MB, root-relative `href`, `src`, `action`, `poster` and `srcset` values get the prefix; in CSS, `url(/…)`. A small script injected first in `<head>` prefixes root-relative `fetch`, `XMLHttpRequest`, `WebSocket` and `history` calls and reports the current path to the parent by `postMessage`. The parent accepts reports only from that iframe's window and treats them as display text: a `/` path, at most 500 characters, no control characters. Back, reload and path entry use the parent's own list of paths.

**Known limit, for review:** pages with an opaque origin have no cookies and no `localStorage`. Minimal applications work; an application with a cookie login does not. Giving container pages real storage would need a second hostname, which the spec does not ask for.

### Samples (FR-17): `playground/samples/` in the repo

`static-page/`, `web-app/`, `messages/` (sender and receiver), each with a Dockerfile and a short README. Uploaded over SFTP to `~/samples` when missing. Restore renames `~/samples` to `~/samples.old-<time>` first (this works even if a container left root-owned files inside), uploads, then removes the old copy as far as possible.

### Reset (FR-18)

Under the service lock: close terminals and pages; then in one exec with a fixed script: `docker ps -aq` → `rm -f`; `docker volume ls -q` → `volume rm -f`; `network prune -f`; `image prune -af`; `builder prune -af`; then count what is left. Restore samples. Anything left over is reported, not hidden.

## Data model

| Table | Columns |
|---|---|
| `playground_session` | `id` pk, `title` (fixed "Docker playground"), `host_account_id`, `host_name`, `created_at`, `last_active_at`, stale/deleted columns as the existing sessions have |
| `playground_invite` | `invite_id` pk, `session_id` fk, `created_at`, `retired_at` null. Exactly one unretired per session (partial unique index) |
| `playground_participant` | `id` pk, `session_id` fk, `name` ≤30, `account_id` null, `rejoin_token_hash`, `color`, `joined_at`, `removed_at` null |
| `playground_chat_message` | as the existing sessions' chat |
| `playground_event` | `id` pk, `session_id` (no fk, so it outlives a deleted session), `at`, `actor_name`, `actor_account_id` null, `kind`, `detail` jsonb |

`kind`: `session_created`, `session_deleted`, `connected`, `disconnected`, `typing_allowed`, `typing_withdrawn`, `typing_lapsed`, `participant_removed`, `invite_replaced`, `terminal_opened`, `terminal_closed`, `reset`. `detail` holds only names and numbers (participant name, terminal number, reason), never terminal text. Grants and tokens are not stored.

Configuration from the environment, passed through both compose files: `PLAYGROUND_SSH_HOST`, `PLAYGROUND_SSH_PORT` (22), `PLAYGROUND_SSH_USER`, `PLAYGROUND_SSH_KEY` (base64 of the private key, `repr=False`), `PLAYGROUND_SSH_HOST_KEY` (public host key line). Any missing: feature reported as not configured (FR-20).

## Contracts

### HTTP (`/api/playground`)

| Route | Who | Result |
|---|---|---|
| `GET /status` | admin | `{configured, machine: "down"\|"connecting"\|"up", owner: {kind, title, invite_id, host_name, last_active_at}\|null}` |
| `POST /sessions` | admin | 201 `{invite_id}` |
| `GET /sessions` | admin | `[{invite_id, title, host_name, last_active_at, live, participants, stale, connected}]` |
| `GET /sessions/{invite}` | anyone with the link | `{title, host_name, stale, can_reactivate, connected}`; 404; 410 `session_deleted` |
| `GET /sessions/{invite}/chat`, `DELETE …/chat/{id}`, `POST …/reactivate`, `DELETE /sessions/{invite}` | as existing sessions | as existing sessions |
| `POST /sessions/{invite}/connect` body `{take_over: bool}` | admin in session | 200; 409 `{code:"machine_busy", owner}`; 409 `session_stale`; 503 `not_configured` |
| `POST /sessions/{invite}/disconnect` | admin in session | 200 |
| `POST /sessions/{invite}/reset` | admin in session | 200 `{left: {containers, images, volumes, networks}}`; 409 `not_connected` |
| `POST /sessions/{invite}/samples/restore` | typist (participant token or account) | 200 |
| `POST /sessions/{invite}/invite` | admin in session | 200 `{invite_id}` |
| `GET /events?before=<id>&limit=50` | admin | `[{id, at, actor_name, kind, detail, session_id, session_host, session_started_at}]` (the last two from the session's `session_created` event, which outlives it; null without one) |
| `ANY /view/{token}/{path}` and WebSocket on it | token | proxied; 403 `revoked` |

State-changing routes use the app's existing protection against cross-site requests. 403 for a wrong role, never a silent no-op.

### WebSocket `/api/playground/sessions/{invite}/ws?name=&rejoin=`

Close codes as the existing sockets (4403 full, 4404, 4409 opened elsewhere, 4410 stale, 4411 deleted) plus 4412 `removed`. A retired invite is accepted only with a valid rejoin token or a participant's account (FR-4).

Server → client, text: `welcome {you:{participant_id, rejoin_token, name, role}, host, participants[{id,name,color,signed_in,role}], connected, machine, terminals[{n,name,open}], pages[{participant_id,port,path}], ports[{port,container}], chat, invite_id}`; `presence {participants}`; `role {participant_id, role, reason: "allowed"|"withdrawn"|"lapsed"}`; `machine {machine, connected}`; `terminal_opened {n,name}`; `terminal_closed {n, reason}`; `terminal_renamed {n,name}`; `size {n,cols,rows}`; `typing {n, participant_id}` (at most 1 per second); `ports {ports}`; `pages {pages}`; `page_ready {port, view_url}` (only to the requester); `page_revoked {port}`; `invite_replaced {invite_id}`; chat messages as existing; `session_deleted {by}`; `error {code}`.

Server → client, binary: byte 0 = kind (0 output, 1 snapshot), byte 1 = terminal number, rest = raw bytes.

Client → server: `open_terminal {}`, `close_terminal {n}`, `rename_terminal {n,name}`, `input {n, data}` (≤64 KB), `resize {n, cols 20–300, rows 5–100}`, `open_page {port, path}`, `page_path {port, path}`, `close_page {port}` (typists); `allow {participant_id}`, `withdraw {participant_id}`, `remove {participant_id}` (admins); chat (everyone). Anything else from that role: `error {code:"forbidden"}` and nothing reaches the machine. Other codes: `terminal_limit`, `not_connected`, `port_not_published`, `invalid`.

### Pure logic

```python
class Access:
    def __init__(self, clock): ...
    def role(self, participant_id) -> Literal["admin", "typist", "watcher"]
    def admin_joined(self, pid); def admin_left(self, pid)
    def allow(self, pid); def withdraw(self, pid); def remove(self, pid)
    def tick(self) -> list[str]        # participants lapsed after 10 min without an admin
class Machine:
    async def connect(self) -> None; async def close(self) -> None
    async def run(self, script: str, timeout: float) -> Result
    async def pty(self, cols, rows) -> PtyChannel
    async def put_tree(self, local: Path, remote: str) -> None
    async def forward(self, host: str, port: int) -> Path   # unix socket
def rewrite_html(body: bytes, prefix: str) -> bytes
def response_headers(upstream, port, prefix) -> list[tuple[str, str]]
```

### In the app (FR-22 to FR-24)

- **Home:** `/api/home` snapshot gains tile kind `playground` `{title, host_name, live, count, avatars}`, no preview, only for participants and admins, filtered on the server. "Home changed" is triggered by create, join, leave, remove, delete, stale and reactivate.
- **Dock:** entry *Playground* → `/playground`; disabled with "Only admins can start a playground" for non-admin accounts and guests; chess invitees get no entry.
- **Jump to anything:** area and own sessions, admins only. **Profile:** sessions listed and deletable as existing kinds.
- Routes `/playground`, `/playground/s/:invite`.
- **Keyboard:** F6 / Shift+F6 leaves the terminal to the next / previous panel; the hint is shown under the terminal and is its accessible description. Every other key belongs to the program.
- **Announcements:** one polite region for role changes, terminal opened/closed and machine state. xterm's screen reader mode is on. Terminal links are not activatable and OSC 52 (clipboard) is not implemented, checked by test.
- **Colours** come from tokens read at runtime, so light and dark follow the app. New tokens for the 16 terminal colours are added to `tokens.css` for both schemes and mirrored to the Keycloak copy.

## Test strategy

**The machine in tests is real:** `docker-compose.test.yml` gets a service `playground-machine`, built from `docker:dind` plus an SSH server, privileged, on the test network only, with keys generated per run. No mocking of SSH or Docker (constitution 4). Small images are loaded into it from the host at start, so per-task tests need no registry. Tests that restart it are marked `slow`; the latency test goes in Playwright's serial `last` project.

| Level | Covers |
|---|---|
| unit (pytest) | `access`, header filter, `rewrite_html`, redirect and path rules, ring buffer, event details |
| integration (pytest) | real machine: terminals, limits, ports, proxy, reset, samples, reconnect, routes, sockets |
| component (vitest) | reducer, panels, dialogs, keyboard, announcements |
| E2E (Playwright) | flows, isolation, look matrix |
| real hub | `deploy/hub/playground-check.sh` + RUNBOOK section |

| AC | Test | AC | Test |
|---|---|---|---|
| 1 | integration: start by admin, editor, guest | 17 | integration: sample messages, restore with root-owned file; E2E |
| 2 | integration: join, cap | 18 | integration (`slow`): reset; component: dialog text, cancel |
| 3 | integration + E2E: allow a guest | 19 | integration: disconnect |
| 4 | integration: withdraw mid-input, remove, rejoin, replace link, retired link | 20 | integration (`slow`): stop and start the machine; unconfigured |
| 5 | integration: every message and route × role, nothing at the machine | 21 | integration: one per event, typed marker absent from the table |
| 6 | integration: busy, take over, presentation owner kind | 22 | integration: snapshot per principal; component: tile |
| 7 | unit with clock; integration | 23 | integration + component: four principals |
| 8 | integration: 4 independent terminals, fifth refused | 24 | integration: stale, reactivate, delete, profile |
| 9 | E2E: two browsers, notice visible | 25 | real hub check: pull by name |
| 10 | integration: interrupt, resize; component: typing mark | 26 | unit: compose publishes nothing; real hub check from outside |
| 11 | integration + E2E: reload during counter | 27 | E2E: hostile page (storage, cookies, parent, top navigation, popup, service worker, requests to the app and sign-in, redirect, frame navigation) and hostile output (clipboard, links, title); integration: headers received by the container |
| 12 | integration with clock | 28 | integration: marker key absent from responses and logs; gitleaks |
| 13 | integration + E2E: publish, open, stop | 29 | setup checklist in RUNBOOK, recorded in notes |
| 14 | E2E | 30 | E2E `last`: echo p95 under flood, interrupt |
| 15 | integration: direct request, allow, withdraw during a streaming response | 31 | unit: compose and env example contain only the listed settings; RUNBOOK review |
| 16 | integration: foreign host, unpublished port, port 22, redirect, crafted paths | 32 | look matrix, axe, keyboard E2E |

## Prerequisites on the real machine (RUNBOOK section)

1. Linux with Docker and an OpenSSH server. **Not checked yet:** neither the OS nor the Docker version of 192.168.178.114 has been looked at.
2. A fixed address, a user `playground` in group `docker`, the restricted public key. The private key goes only into `.env.hub` on the hub.
3. No router port forwarding to it; nothing else stored on it.
4. `playground-check.sh`: SSH with the pinned key, Docker answers, an image pull works, the app's status is `up`.

## Constitution compliance

| Rule | How |
|---|---|
| 1 test-first, 3 traceable | AC table above; each task names its criteria |
| 2 gate ≤ 5 min | machine kept between runs; restarts `slow`; **risk:** dind adds start-up time, so the first task measures it |
| 4 real dependencies | real SSH and Docker in tests |
| 5 stack | unchanged; `playground-machine` exists only in the test compose file |
| 6 dependencies | `asyncssh` (Python has no SSH in the standard library; needs PTY, SFTP and forwarding on one connection); `@xterm/xterm` and `@xterm/addon-fit` (a terminal emulator is not reasonable to write); `httpx` and `websockets` declared directly if they are only transitive today (HTTP and WebSocket clients over a unix socket) |
| 7 secrets | key from the environment, test keys generated per run |
| 8 lint | as usual |
| 9 layout | module table and import direction above |
| 10 UI | FR-22/23 sections, tokens, primitives, look matrix, 1024 px up |

**To confirm at this gate:** (a) pages without cookies and `localStorage`; (b) a privileged container in the *test* stack; (c) a deploy closes open terminals.
