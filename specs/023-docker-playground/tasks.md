# 023 — Docker playground: tasks

Assumes the three points at the end of plan.md are approved: (a) container pages have no cookies and no `localStorage`; (b) a privileged container in the *test* stack; (c) a deploy closes open terminals. If one is rejected, change plan.md before task 1.

Choices made here, to review:

- **`repo.py`, not `models.py`.** The existing packages keep SQL in `repo.py` and tables in `backend/app/migrations/`; the plan says to follow them.
- **`pages.py` is split** into `view_headers.py` and `view_rewrite.py` (pure) plus `pages.py` (ports, tokens, proxy). Chat goes into `chat.py`, like `present/chat.py`. Import direction is as in the plan.
- **The test machine's SSH port is published on 127.0.0.1 only.** pytest runs on the host and the E2E api in another compose project, so "test network only" cannot reach it.
- **The SPA already sends `frame-src 'self'`** (`main.py`); task 11 narrows it and updates the test that pins it.
- **E2E files that use the machine run in their own one-worker Playwright project**, because only one session can be connected (FR-6).

## Waves

| Wave | Tasks | Why this order |
|---|---|---|
| 1 | 1, 2, 3, 4, 5, 6, 7, 9, 10, 11 — all `[P]` | Leaves: the test machine, pure logic, tables, configuration, tokens, wire types, the SPA's `frame-src`. |
| 2 | 8, 12, 13, 14, 15, 16, 17, 18 — all `[P]` | The samples are tried on the test machine; the machine link needs 1 and 4; session creation needs 3; the frontend pieces need the wire types; the E2E harness needs the machine. |
| 3 | 19, 20, 21, 22 — all `[P]` | PTY, SFTP and forwards on the link; joining on top of session creation; grid; start page. |
| 4 | 23, 24, 25, 26, 27 — all `[P]` | Ownership of the machine; terminals, samples and ports each in their own module; the session window from finished panels. |
| 5 | 28, 29, 30, 31 — all `[P]` | Permissions on the socket; page proxy; admin actions; dock and jump. |
| 6 | 32, 33 — all `[P]` | Terminals on the socket need permissions; proxied WebSockets need the proxy. |
| 7 | 34 | Pages on the socket join both lines. |
| 8 | 35 | Reset closes terminals and pages, so it needs both. |
| 9 | 36 | Idle, delete and stale close everything above. |
| 10 | 37, 38, 39 — all `[P]` | Home, profile and event record read the finished lifecycle. |
| 11 | 40, 41, 42, 43, 44 — all `[P]` | Their screens, plus two sweeps over the finished backend. |
| 12 | 45, 46, 47, 48, 49, 50 — all `[P]` | Checks against the finished feature. The E2E tasks share one machine and one kept stack: take the Playwright lock. |
| 13 | 51 | Amendment of 2026-12-01, after everything else. |

## Checklist

- [x] **1** — `[P]` Test machine: Docker host with SSH in the test stack
- [x] **2** — `[P]` Access rules (`access.py`)
- [x] **3** — `[P]` Tables and repo
- [x] **4** — `[P]` Configuration and compose settings
- [x] **5** — `[P]` Terminal output buffer and per-client limit
- [x] **6** — `[P]` View headers, CSP and redirects
- [x] **7** — `[P]` HTML and CSS rewriting, injected script
- [x] **8** — `[P]` Sample projects
- [x] **9** — `[P]` Terminal colour tokens
- [x] **10** — `[P]` Frontend wire types and REST client
- [x] **11** — `[P]` Narrow the app page's `frame-src`
- [x] **12** — `[P]` Machine: connect, run, reconnect
- [x] **13** — `[P]` Create, read and list sessions
- [x] **14** — `[P]` Playground socket and state reducer
- [x] **15** — `[P]` `TerminalPanel`
- [x] **16** — `[P]` `BrowserPanel`
- [x] **17** — `[P]` `ParticipantsPanel` with the typing warning
- [x] **18** — `[P]` E2E harness for the playground
- [x] **19** — `[P]` Machine: terminal, file and forward channels
- [x] **20** — `[P]` Session socket: join, presence, chat
- [x] **21** — `[P]` `TerminalGrid`
- [x] **22** — `[P]` `PlaygroundWindow` (start and list)
- [x] **23** — `[P]` Connect, disconnect and take over the machine
- [x] **24** — `[P]` `TerminalManager`
- [x] **25** — `[P]` Upload and restore samples
- [x] **26** — `[P]` Published ports and their forwards
- [x] **27** — `[P]` `PlaygroundSessionWindow`
- [x] **28** — `[P]` Permissions, removal and invite replacement on the socket
- [x] **29** — `[P]` View tokens and HTTP proxy
- [x] **30** — `[P]` Admin actions in the session window
- [x] **31** — `[P]` Dock and *Jump to anything*
- [x] **32** — `[P]` Terminals on the socket
- [x] **33** — `[P]` Proxied WebSockets and cancelling open responses
- [x] **34** — Pages on the socket and the view routes
- [x] **35** — Reset and sample restore routes
- [x] **36** — Idle close, deletion, stale and reactivate
- [x] **37** — `[P]` Home snapshot
- [x] **38** — `[P]` Profile listing
- [x] **39** — `[P]` Event record
- [x] **40** — `[P]` Home tile
- [x] **41** — `[P]` Profile page entry
- [x] **42** — `[P]` Event record screen
- [x] **43** — `[P]` Permission sweep over every message and route
- [x] **44** — `[P]` Credential sweep over responses and logs
- [x] **45** — `[P]` E2E: sessions, permissions, terminals
- [x] **46** — `[P]` E2E: browser view and samples
- [x] **47** — `[P]` E2E: hostile page and hostile output
- [x] **48** — `[P]` E2E: echo latency under flood
- [x] **49** — `[P]` E2E: look matrix, keyboard, accessibility, home and dock
- [x] **50** — `[P]` Real hub check and RUNBOOK
- [x] **51** — Tell sessions apart: host, last activity and start

## Tasks

### 1. `[P]` Test machine: Docker host with SSH in the test stack

- **Plan:** Test strategy — `playground-machine`; Constitution rules 2, 4, 7. **Spec:** FR-8, FR-20.
- **Files:** `backend/tests/playground-machine/` (Dockerfile, entrypoint), `docker-compose.test.yml`, `scripts/playground-test-keys.sh`; plus one line each in `scripts/check.sh`, `.gitignore`; test `backend/tests/integration/test_playground_machine_service.py`
- **Depends on:** nothing
- **Do:** Service `playground-machine`: `docker:dind` plus OpenSSH server, privileged, user `playground` in group `docker`, `authorized_keys` line `restrict,pty,port-forwarding …`, SSH published on 127.0.0.1 only. The key script makes a client and a host key in a gitignored directory and keeps them while the stack is kept. At start, load from the host the small base images the samples need (`python:3.12-alpine` and one static web server image) plus nothing else. Healthcheck: SSH port open and `docker info` works. Measure cold and kept start time.
- **Acceptance:**
  - *AC-8 — Given a typist … `docker ps` works in each.* A test runs the system `ssh` with the generated key as `playground` and `docker ps` succeeds; with another key it is refused; agent forwarding is refused.
  - *Constitution 2 — per-task gate ≤ 5 min.* The kept stack adds under 2 s to a run; the measured cold start is written to `notes.md`. If it exceeds 60 s, stop and report.
  - *Constitution 7.* gitleaks passes with keys present on disk.

### 2. `[P]` Access rules (`access.py`)

- **Plan:** Pure logic — `Access`. **Spec:** FR-2, FR-3, FR-4, FR-5, FR-7.
- **Files:** `backend/app/playground/__init__.py`, `backend/app/playground/access.py`, `backend/tests/unit/test_playground_access.py`
- **Depends on:** nothing
- **Do:** `Access(clock)` as in the plan: `role`, `admin_joined`, `admin_left`, `allow`, `withdraw`, `remove`, `tick`. One instance per session; nothing stored. Unknown participants have no role that permits anything.
- **Acceptance:**
  - *AC-3 — Given a watching guest, when an admin allows typing … then the guest can type in this session, and is a watcher in any other.* Two instances.
  - *AC-4 — when an admin withdraws permission … ; when removed, a rejoin makes them a watcher.*
  - *AC-7 — Given an allowed guest, when the last admin has been away 10 minutes, then the guest can no longer type, and still cannot when the admin returns.* At 9:59 still typist; at 10:00 `tick` returns them; a second admin present keeps the grant; an admin back at 9:59 restarts the count; a new instance (api restart) grants nobody.

### 3. `[P]` Tables and repo

- **Plan:** Data model. **Spec:** FR-1, FR-4, FR-21, FR-24.
- **Files:** `backend/app/migrations/0018_playground.sql`, `backend/app/playground/repo.py`, `backend/tests/integration/test_playground_repo.py`
- **Depends on:** nothing
- **Do:** The five tables with the names, constraints and partial unique index from the plan; stale, deleted and chat columns as the existing sessions have them. Repo functions for sessions, invites (create, replace, look up with retired flag), participants, chat and events. An event's `detail` is checked against its kind's allowed keys.
- **Acceptance:**
  - *AC-1 (FR-1)* a created session has exactly one unretired invite; a second unretired one is refused by the database.
  - *AC-4 (FR-4)* replacing retires the old id and returns a new one; both find the session, the old one marked retired.
  - *AC-21 (FR-21)* every kind in the plan round-trips with actor and time; an event outlives its deleted session; an unknown kind or an unlisted `detail` key is refused.
  - *FR-24* migration applies on a populated database; rejoin tokens are stored hashed.

### 4. `[P]` Configuration and compose settings

- **Plan:** Data model — configuration; `config.py`. **Spec:** FR-20, NFR-2, NFR-4, NFR-7.
- **Files:** `backend/app/playground/config.py`, `docker-compose.yml` and `docker-compose.hub.yml`, `.env.example` and `.env.hub.example`; tests `backend/tests/unit/test_playground_config.py`
- **Depends on:** nothing
- **Do:** The five `PLAYGROUND_SSH_*` settings; key and host key parsed at load, key with `repr=False`; `configured` is false if any is missing or malformed, and says which setting by name, never its value. Both compose files pass them with empty defaults.
- **Acceptance:**
  - *AC-20 — unconfigured:* each missing or malformed setting alone gives "not configured" and does not stop the app from starting.
  - *AC-26 (NFR-2)* no compose file publishes a port for the playground or adds a service for it outside the test file.
  - *AC-28 (NFR-4)* a marker key is absent from `repr`, `str` and error texts.
  - *AC-31 (NFR-7)* compose and env examples contain exactly the five listed settings for one machine.

### 5. `[P]` Terminal output buffer and per-client limit

- **Plan:** Terminals — ring buffer, flush, client limit, snapshot. **Spec:** FR-9, FR-11, NFR-6.
- **Files:** `backend/app/playground/terminals.py` (these classes only), `backend/tests/unit/test_playground_buffer.py`
- **Depends on:** nothing
- **Do:** 256 KB ring buffer; snapshot = terminal reset + content after the first newline once the buffer has wrapped; per-client outgoing queue of 1 MB that drops terminal bytes when exceeded and marks each affected terminal as needing a snapshot once drained; 16 ms flush coalescing with an injected clock. Text messages are never dropped.
- **Acceptance:**
  - *AC-11 — a participant who reloads sees recent output:* snapshot before and after wrapping, without newline in the buffer, and not starting inside a UTF-8 or escape sequence after a wrap.
  - *AC-30 — heavy output SHALL NOT freeze the others:* a client that never reads stays at ≤ 1 MB and does not delay another; after draining it gets a snapshot and then live bytes, with no gap or repeat; binary frame layout as in the contract.

### 6. `[P]` View headers, CSP and redirects

- **Plan:** Pages 1, 2, 5, 6; `response_headers`. **Spec:** FR-16, NFR-3.
- **Files:** `backend/app/playground/view_headers.py`, `backend/tests/unit/test_playground_view_headers.py`
- **Depends on:** nothing
- **Do:** `request_headers`, `response_headers(upstream, port, prefix)`, the CSP builder, preflight headers, and `rewrite_location` (relative or same port → prefixed; anything else → none). The prefix is built from `PUBLIC_BASE_URL`, including a base path such as `/collab`.
- **Acceptance:**
  - *AC-27 — the container receives no sign-in data:* `Cookie`, `Authorization`, `Referer`, `X-Forwarded-*`, `Forwarded` and unlisted headers are never forwarded; `Accept-Encoding: identity`; `Host` and `Origin` as planned.
  - *AC-27* `Set-Cookie`, `Clear-Site-Data`, `Refresh`, `Service-Worker-Allowed`, `Link` and the container's CSP never come back; every result, errors and preflights included, has the sandbox CSP without `allow-same-origin`, `no-store`, `nosniff`, `no-referrer`.
  - *AC-16 — a page redirecting there:* absolute, protocol-relative, backslash, userinfo, other port, `javascript:`, `data:` and control-character locations are refused; relative and same-port ones keep the prefix and cannot leave it by `..` or encoded dots.

### 7. `[P]` HTML and CSS rewriting, injected script

- **Plan:** Pages — Paths; `rewrite_html`. **Spec:** FR-13, FR-14, NFR-3.
- **Files:** `backend/app/playground/view_rewrite.py`, `backend/app/playground/view_inject.js`, `backend/tests/unit/test_playground_view_rewrite.py`
- **Depends on:** nothing
- **Do:** Prefix root-relative `href`, `src`, `action`, `poster`, `srcset` and CSS `url(/…)`; inject the script first in `<head>` (or at the start when there is none). Over 5 MB or not HTML/CSS: unchanged bytes. The script prefixes root-relative `fetch`, XHR, `WebSocket` and `history` calls and reports the path by `postMessage`. Never double-prefixes, never touches `//host` or absolute URLs. Standard library only.
- **Acceptance:**
  - *AC-13 — the page shows in the session:* table of inputs and exact outputs, including broken markup, other charsets, attributes without quotes, no `<head>`, and inline scripts and text left unchanged.
  - *AC-14 — which port and path are open:* the script run in Node (as the existing bridge tests do) reports path changes from `pushState`, `replaceState` and `popstate`, and prefixes a WebSocket address.

### 8. `[P]` Sample projects

- **Plan:** Samples. **Spec:** FR-17.
- **Files:** `playground/samples/static-page/`, `playground/samples/web-app/`, `playground/samples/messages/`; `backend/Dockerfile` (copy them into the image); test `backend/tests/integration/test_playground_samples_content.py`
- **Depends on:** 1
- **Do:** Each sample: Dockerfile, short README with the exact commands, smallest possible code, no package downloads, only base images from task 1. `web-app` uses root-relative links, a `fetch` and a WebSocket so it exercises the view. `messages` is a sender and a receiver for two terminals on a user-defined network.
- **Acceptance:**
  - *AC-17 — when the message samples are run in two terminals, then a sent message appears in the other.* On the test machine: each sample builds and starts by its README's commands; two containers exchange a message; both web samples answer 200 on their published port.
  - The api image contains the samples; none contains a secret or personal data.

### 9. `[P]` Terminal colour tokens

- **Plan:** In the app — Colours. **Spec:** NFR-8.
- **Files:** `frontend/src/styles/tokens.css`, the Keycloak theme's token copy, `frontend/src/styles/contrast.test.ts`
- **Depends on:** nothing
- **Do:** Tokens for background, foreground, cursor, selection and the 16 terminal colours, light and dark.
- **Acceptance:**
  - *AC-32 — light and dark:* foreground on background ≥ 4.5:1 and the 14 chromatic and grey colours meant for text ≥ 3:1 in both schemes; token guard tests and `scripts/check-theme-tokens.sh` pass.

### 10. `[P]` Frontend wire types and REST client

- **Plan:** Contracts — HTTP, WebSocket; `playgroundTypes.ts`, `playgroundApi.ts`. **Spec:** FR-1, FR-6, FR-18, FR-20.
- **Files:** `frontend/src/playground/playgroundTypes.ts`, `frontend/src/playground/playgroundApi.ts`, `frontend/src/playground/playgroundApi.test.ts`
- **Depends on:** nothing
- **Do:** Types for every message and route in the plan; one client function per route with typed errors; binary frame decoder (kind, terminal number, bytes).
- **Acceptance:**
  - *AC-6 — refused naming A:* 409 `machine_busy` yields the owner; `session_stale`, `not_connected`, `not_configured`, 403, 404 and 410 map to distinct errors.
  - Decoder refuses short frames and unknown kinds without throwing.

### 11. `[P]` Narrow the app page's `frame-src`

- **Plan:** Pages 3. **Spec:** NFR-3.
- **Files:** `backend/app/main.py`, `backend/tests/integration/test_present_session_api.py`, `backend/tests/unit/test_frame.py` if it pins the same value
- **Depends on:** nothing
- **Do:** List every frame the app uses first and record it in `notes.md`. Replace `frame-src 'self'` with the presentation frame path and `/api/playground/view/`, both built from `PUBLIC_BASE_URL`, on every app document response.
- **Acceptance:**
  - *AC-27 — a page cannot navigate its own frame elsewhere:* the header on app routes, the 404 page and the start page is exactly the two paths, also under a base path.
  - Existing presentation tests and E2E (`present-isolation`, `present-hosting`, `audi/presentations`) pass: 013 AC-16 still holds.

### 12. `[P]` Machine: connect, run, reconnect

- **Plan:** Machine connection; `Machine.connect/close/run`. **Spec:** FR-19, FR-20, NFR-4.
- **Files:** `backend/app/playground/machine.py`, `backend/pyproject.toml` (with lock; `asyncssh`), `backend/tests/integration/test_playground_machine.py` (with fixture `backend/tests/integration/playground_fixtures.py`)
- **Depends on:** 1, 4
- **Do:** Pinned host key, configured key only, no agent or agent/X11 forwarding, keepalive 10 s × 3. Desired state; status `down`/`connecting`/`up` with a change callback; retry 2, 5, 10, then every 30 s. `run(script, timeout)` with a fixed script on stdin and bounded output. Fixture: configured machine, cleaned between tests, skipped never (constitution 4).
- **Acceptance:**
  - *AC-20 — Given the machine is off … when it returns, then the session reconnects.* `slow`: stop and start the service; status goes down, connecting, up; delays checked with an injected clock in a fast test.
  - *NFR-4* a wrong host key is refused; the library's logging at debug level shows no key material; `close` ends retries at once.
  - `run` times out, returns exit code and output, and fails cleanly when the link drops.

### 13. `[P]` Create, read and list sessions

- **Plan:** `service.py`, `routes.py`; HTTP `POST /sessions`, `GET /sessions`, `GET /sessions/{invite}`, `GET /status` (configured part). **Spec:** FR-1, FR-20, FR-21, FR-24.
- **Files:** `backend/app/playground/service.py`, `backend/app/playground/routes.py`, `backend/app/main.py` (wiring), `backend/tests/integration/test_playground_api.py`
- **Depends on:** 2, 3, 4, 11
- **Do:** As the existing session kinds do it, including cross-site protection and admin dependency. Records `session_created`. Creating works while the machine is down or not configured.
- **Acceptance:**
  - *AC-1 — Given an admin, an editor and a guest, when each tries to start a playground session, then only the admin gets one, with an invite link.* 403 for the others, nothing stored.
  - `GET /sessions` and `/status` are 403 for non-admins; an unknown invite is 404; a deleted one 410; a retired invite still answers the metadata read.
  - *AC-20* not configured: `/status` says so and unrelated routes work.

### 14. `[P]` Playground socket and state reducer

- **Plan:** `playgroundSocket.ts`, `playgroundState.ts`. **Spec:** FR-2, FR-4, FR-9, FR-10, FR-14, FR-20.
- **Files:** `frontend/src/playground/playgroundState.ts`, `frontend/src/playground/playgroundSocket.ts`, and their tests
- **Depends on:** 10
- **Do:** Pure reducer for every server message; socket with reconnect and rejoin token as the existing sockets (`presentSocket.ts`); binary frames go to a per-terminal listener, not into React state. `invite_replaced` updates the link used to reconnect.
- **Acceptance:**
  - *AC-4* `role` withdrawn/lapsed makes the state read-only at once; close code 4412 gives "removed" and does not reconnect by itself.
  - *AC-10* `typing` marks a participant and clears after its time; *AC-14* `pages` replaces the list; *AC-19, AC-20* `machine` updates state and marks terminals closed.
  - Reconnect keeps terminal names and applies the new `welcome` without duplicates.

### 15. `[P]` `TerminalPanel`

- **Plan:** New primitive `TerminalPanel`; Keyboard; Announcements; Colours. **Spec:** FR-9, FR-10, NFR-3, NFR-8.
- **Files:** `frontend/src/playground/TerminalPanel.tsx`, its CSS module and test; `frontend/package.json` (`@xterm/xterm`, `@xterm/addon-fit`, loaded lazily)
- **Depends on:** 9, 10
- **Do:** xterm in screen reader mode with colours read from tokens, following scheme changes; input and paste only when `canType`; resize reported by a typist only, others scroll; no link activation, no OSC 52; F6 / Shift+F6 call `onLeave(next|previous)`, hint visible and the accessible description; notice that everyone sees the output; who is typing; read-only state for watchers.
- **Acceptance:**
  - *AC-9 — the notice that all can see it is visible.* *AC-10 — others see who is typing;* keys including Ctrl+C reach `onInput`, resize reaches `onResize`.
  - *AC-5 (client part)* a watcher's keys and paste call nothing.
  - *AC-27 — hostile output:* OSC 52, OSC 8 links, title changes and terminal reports cause no clipboard write, no activatable link and, for a watcher, no reply.
  - *AC-32 — leaving a terminal by keyboard:* F6 both ways; every other key goes to the program; reduced motion stops the cursor blinking.

### 16. `[P]` `BrowserPanel`

- **Plan:** New primitive `BrowserPanel`; Pages 1; Paths. **Spec:** FR-13, FR-14, FR-15.
- **Files:** `frontend/src/playground/BrowserPanel.tsx`, its CSS module and test
- **Depends on:** 10
- **Do:** Port list, back, reload, path entry from the panel's own path list; iframe `sandbox="allow-scripts allow-forms"`, `referrerpolicy="no-referrer"`, accessible title. `postMessage` accepted only from that iframe's window, as display text: `/` path, at most 500 characters, no control characters. List of who has which port and path open. Revoked, port gone and not connected states; watchers see the list and a reason, no frame.
- **Acceptance:**
  - *AC-13 — when a typist picks its port, then the page shows; when it stops, then the port leaves the list.* *AC-14 — each sees which port and path are open.*
  - *AC-15 — when the permission is withdrawn:* the iframe is removed from the DOM.
  - *AC-27* messages from another window, non-strings, `javascript:` paths, long or control-character paths are ignored; the sandbox attribute is exactly as above.

### 17. `[P]` `ParticipantsPanel` with the typing warning

- **Plan:** `ParticipantsPanel`. **Spec:** FR-3, FR-4, FR-7.
- **Files:** `frontend/src/playground/ParticipantsPanel.tsx`, its CSS module and test
- **Depends on:** 10
- **Do:** Participants with role; for admins *Allow typing*, *Withdraw*, *Remove*. Allowing opens a `Dialog` saying it gives full control of the playground machine and, through it, access to the home network. Withdrawing needs no confirmation; removal does, and says the link still works.
- **Acceptance:**
  - *AC-3 — when an admin allows typing and confirms the warning:* cancel sends nothing, confirm sends `allow`; the text names both consequences.
  - Non-admins see roles and no controls; an admin has no control against another admin's typing; role changes are announced politely once; a lapse says why.

### 18. `[P]` E2E harness for the playground

- **Plan:** Test strategy — E2E. **Spec:** FR-8, NFR-4.
- **Files:** `e2e/global-setup.ts`, `e2e/playwright.config.ts`, `e2e/playground-harness.ts`, `e2e/playground-smoke.spec.ts`
- **Depends on:** 1, 4
- **Do:** Global setup starts `playground-machine`, writes the five settings into the generated `.env` (api reaches it through `host.docker.internal`, as it does Keycloak), and treats missing keys as an inconsistent kept stack. One-worker project `playground` for `playground*.spec.ts` and `audi/matrix-playground.spec.ts`; `playground-latency` goes in `last`. Harness: start a session as admin, join as guest, run a command, clean the machine.
- **Acceptance:**
  - *AC-8 (prerequisite)* the smoke spec shows the api container has the settings and can open the SSH port.
  - A kept stack is reused without a rebuild; existing projects run unchanged in parallel with the new one; added Playwright start-up time is recorded in `notes.md`.

### 19. `[P]` Machine: terminal, file and forward channels

- **Plan:** `Machine.pty/put_tree/forward`. **Spec:** FR-8, FR-13, FR-16, FR-17.
- **Files:** `backend/app/playground/machine.py`, `backend/tests/integration/test_playground_channels.py`
- **Depends on:** 12
- **Do:** `pty(cols, rows)` with read, write, resize, hangup; `put_tree` over SFTP; `forward(host, port)` to a unix socket in a private short-path directory (macOS limits path length), closed with the link.
- **Acceptance:**
  - *AC-10* a running program gets the interrupt and the new size (`stty size`).
  - *AC-13* an HTTP request over the socket reaches a container's published port; after close the socket is gone; socket directory mode is 0700.
  - *AC-17* a tree arrives with contents and executable bits. All channels end when the link drops, without leaking tasks.

### 20. `[P]` Session socket: join, presence, chat

- **Plan:** WebSocket contract — `welcome`, `presence`, chat, close codes; `socket.py`. **Spec:** FR-2, FR-4, FR-24.
- **Files:** `backend/app/playground/socket.py`, `backend/app/playground/chat.py`, `backend/app/playground/service.py`, `backend/tests/integration/test_playground_ws.py`
- **Depends on:** 13
- **Do:** Join by name and rejoin token or account as the existing sockets; cap 5; admins by role from their signed-in account, checked on the server; a retired invite only with a valid rejoin token or a participant's account. Outgoing goes through task 5's queue. Presence tells `Access` about admins. Chat REST as existing sessions.
- **Acceptance:**
  - *AC-2 — Given a session with 4 participants, when a guest joins, then they are a watcher; when a sixth person tries, then they are refused as full.*
  - *AC-4* retired link: newcomer 4404, present participant reconnecting with token gets in.
  - A guest choosing an admin's name or sending a role gets no role; close codes 4403, 4404, 4409, 4410, 4411 as existing; chat persists and reloads.

### 21. `[P]` `TerminalGrid`

- **Plan:** `TerminalGrid`. **Spec:** FR-8, FR-12.
- **Files:** `frontend/src/playground/TerminalGrid.tsx`, its CSS module and test
- **Depends on:** 15
- **Do:** Tabs or side by side for up to 4 terminals, open, rename, close; closed terminals show why.
- **Acceptance:**
  - *AC-8 — up to 4, each with a name, shown singly or side by side; a fifth is refused with the limit:* at 4 the open button is disabled with that reason; `terminal_limit` from the server shows it too.
  - Watchers can switch view but not open, rename or close; opening and closing is announced; switching keeps each terminal's content and focus order.

### 22. `[P]` `PlaygroundWindow` (start and list)

- **Plan:** `PlaygroundWindow`; routes. **Spec:** FR-1, FR-20, FR-23.
- **Files:** `frontend/src/playground/PlaygroundWindow.tsx`, its CSS module and test; `frontend/src/App.tsx` (route `/playground`)
- **Depends on:** 10, 13
- **Do:** Start button, session list with live, connected and stale state, machine status. Non-admins get the app's forbidden page.
- **Acceptance:**
  - *AC-1* an admin starts a session and lands on it; *AC-23* a non-admin opening `/playground` sees no list and no request for it is made.
  - *AC-20* not configured and not reachable are each said in words; empty state present.

### 23. `[P]` Connect, disconnect and take over the machine

- **Plan:** `Playground` ownership; HTTP connect, disconnect, status. **Spec:** FR-6, FR-19, FR-20, FR-21.
- **Files:** `backend/app/playground/service.py`, `backend/app/playground/routes.py`, `backend/tests/integration/test_playground_connect.py`
- **Depends on:** 12, 20
- **Do:** One owner `(owner_kind, owner_id)` under a lock; `take_over` disconnects first; disconnect runs a list of closers that later tasks register with; `machine` broadcasts; events `connected`, `disconnected`. Must be an admin in that session.
- **Acceptance:**
  - *AC-6 — Given session A is connected, when an admin connects B, then it is refused naming A; when they choose to disconnect A, then B connects and A's terminals are closed* (closers of A run before B connects). Same with owner kind `presentation`. Two simultaneous connects: exactly one wins.
  - *AC-19* after disconnect everything needing the machine answers `not_connected` until an admin reconnects, also across a link drop in between.
  - *AC-20* `slow`: with the machine stopped, joining and chat work, `machine: down` is sent, and it returns to `up` by itself; not configured gives 503. *AC-24 (part)* a stale session gives 409.

### 24. `[P]` `TerminalManager`

- **Plan:** Terminals. **Spec:** FR-8, FR-10, FR-11, NFR-6.
- **Files:** `backend/app/playground/terminals.py`, `backend/tests/integration/test_playground_terminals.py`
- **Depends on:** 5, 19
- **Do:** Open, close, rename, input, resize, snapshot; numbers 1–4 reused after close; login shell in `~/samples` (home if missing), `TERM=xterm-256color`; reader of 64 KB chunks; size nudge after a snapshot; hangup then close. Callbacks for opened, closed with reason, size.
- **Acceptance:**
  - *AC-8 — when they open 4 terminals, then each is independent and `docker ps` works in each; when they open a fifth, then it is refused with the limit.* Two opened at once at 3 gives 4.
  - *AC-11 — Given a running counter … they see recent output and the counter has continued.*
  - *AC-30 (backend part)* with one terminal printing endlessly, another echoes promptly and interrupting the first stops it. A shell that exits, and a lost link, close with a reason. No text of any terminal is logged.

### 25. `[P]` Upload and restore samples

- **Plan:** Samples. **Spec:** FR-17.
- **Files:** `backend/app/playground/samples.py`, `backend/tests/integration/test_playground_samples.py`
- **Depends on:** 8, 19
- **Do:** `ensure()` uploads when `~/samples` is missing; `restore()` renames, uploads, removes the old copy as far as possible. Serialised; nothing in the paths comes from a user.
- **Acceptance:**
  - *AC-17 — given edited samples, when restored, then they are original again:* edited, deleted and added files; also with a root-owned file left by a container, and twice in a row.
  - An interrupted upload leaves either the old or the new samples at `~/samples`, never half of them.

### 26. `[P]` Published ports and their forwards

- **Plan:** Pages 7; Published ports. **Spec:** FR-13, FR-16.
- **Files:** `backend/app/playground/pages.py`, `backend/tests/integration/test_playground_ports.py`
- **Depends on:** 19
- **Do:** `docker ps` plus `docker inspect`, TCP only, wildcard → 127.0.0.1, cached 2 s, polled every 3 s only while someone is present; one forwarded socket per listed port, closed when it leaves. The dial address comes only from this list.
- **Acceptance:**
  - *AC-13* a container publishing a port is listed with its name; when it stops, the port leaves and its socket closes.
  - *AC-16 — an unpublished or administrative port:* 22, Docker's own port, an exposed but unpublished port, a UDP port, 0, 65536 and non-numbers are refused and no forward is opened; a container publishing on another address of the machine is dialled at that address only.

### 27. `[P]` `PlaygroundSessionWindow`

- **Plan:** `PlaygroundSessionWindow`. **Spec:** FR-2, FR-9, FR-20, FR-24, NFR-8.
- **Files:** `frontend/src/playground/PlaygroundSessionWindow.tsx`, its CSS module and test; `frontend/src/App.tsx` (route `/playground/s/:invite`)
- **Depends on:** 14, 15, 16, 17, 21, 22
- **Do:** Join form as other sessions, `AppHeader` with `CopyInviteButton`, terminals, browser, participants, chat; banners for not connected, unreachable, stale, deleted, removed, full; F6 order terminal → browser → participants → chat → header; one polite live region.
- **Acceptance:**
  - *AC-2* a guest joins by name without an account and sees a watcher's view; full, removed, stale and deleted each have their own screen.
  - *AC-20* machine down: banner, chat still usable. *AC-24* stale is read-only; reactivate only for an admin.
  - *AC-32* F6 reaches every region in order and back; each state change is announced once; no overflow at 1024 px with 4 terminals.

### 28. `[P]` Permissions, removal and invite replacement on the socket

- **Plan:** `allow`, `withdraw`, `remove`, `role`, `invite_replaced`; `POST …/invite`. **Spec:** FR-3, FR-4, FR-5, FR-7, FR-21.
- **Files:** `backend/app/playground/socket.py`, `backend/app/playground/service.py`, `backend/app/playground/routes.py`, `backend/tests/integration/test_playground_permissions.py`
- **Depends on:** 2, 20, 23
- **Do:** One gate function over `access.py` before every message is acted on. Withdrawing, removing and lapsing run the same per-participant revocation hook that terminals and pages register with. Removal closes with 4412 and invalidates the rejoin token. Events `typing_allowed`, `typing_withdrawn`, `typing_lapsed`, `participant_removed`, `invite_replaced`.
- **Acceptance:**
  - *AC-3* allowed guest is typist here and a watcher in a second session. *AC-7* with the clock advanced 10 minutes: lapsed, announced with reason, not restored when the admin returns.
  - *AC-4 — when removed, then they are out, the link is unchanged and a rejoin makes them a watcher. Given an admin asks for a new link, then the old one admits no newcomer, the new one does, and present participants stay.* Nothing else replaces the link.
  - *AC-5* these messages and the route from a watcher, a typist, a non-participant and an admin outside the session are refused. An admin role lost in the sign-in ends admin rights on the next check, as elsewhere in the app.

### 29. `[P]` View tokens and HTTP proxy

- **Plan:** Pages 4–7. **Spec:** FR-13, FR-15, FR-16, NFR-3.
- **Files:** `backend/app/playground/pages.py`, `backend/tests/integration/test_playground_proxy.py`
- **Depends on:** 6, 7, 26
- **Do:** 256-bit tokens in memory bound to (session, participant, port); check token, present (60 s grace), typist, ownership and port on every request; `httpx` over the unix socket, streaming both ways, redirects not followed, HTML and CSS rewritten. The proxy is a plain async function; the routes come in 34. Permission and presence come in as callables.
- **Acceptance:**
  - *AC-13* page, sub-resources, form post, range request and an endless response work from a real container.
  - *AC-15* an unknown, revoked, other-session, left-for-61-seconds or watcher's token gives 403 `revoked`; nothing reaches the container.
  - *AC-16 — no request reaches that target:* crafted paths (`//host`, `..`, encoded, absolute-form, `@`) and headers (`Host`, `X-Forwarded-Host`) still reach only that port; a redirect elsewhere gives 502 naming the target as escaped text.
  - *AC-27 — the container receives no sign-in data:* a container echoing its headers shows none. A container that is slow, resets or sends broken HTTP gives an isolated error page.

### 30. `[P]` Admin actions in the session window

- **Plan:** `PlaygroundSessionWindow`; HTTP connect, disconnect, reset, restore, invite. **Spec:** FR-4, FR-6, FR-17, FR-18, FR-19.
- **Files:** `frontend/src/playground/MachineControls.tsx`, its test, `frontend/src/playground/PlaygroundSessionWindow.tsx`
- **Depends on:** 27
- **Do:** Connect, Disconnect, Reset playground, New invite link, Delete for admins; Restore samples for typists. Busy dialog names the other session and offers to disconnect it. Uses `Dialog`, `danger` for destructive ones.
- **Acceptance:**
  - *AC-18 — when an admin cancels, then nothing changes:* cancel sends nothing; the text says it removes everything in Docker on that machine, not only this session's; leftovers in the answer are shown.
  - *AC-6* the busy dialog names the owner (a presentation too) and only the explicit choice sends `take_over`. *AC-19* Disconnect acts without confirmation.
  - *AC-4* the new link replaces the one the copy button copies. Watchers see none of these; a typist sees only Restore samples.

### 31. `[P]` Dock and *Jump to anything*

- **Plan:** In the app — Dock, Jump. **Spec:** FR-23.
- **Files:** `frontend/src/ui/Dock.tsx`, `frontend/src/shell/useJumpIndex.ts`, their tests; icon mapping in `frontend/src/brand/iconMap.ts` and `icons-fallback.css`
- **Depends on:** 22
- **Do:** Dock entry *Playground*, disabled with "Only admins can start a playground" for non-admin accounts and guests; none for chess invitees. Jump: the area and the admin's own sessions.
- **Acceptance:**
  - *AC-23 — Given an admin, a non-admin account, a guest and a chess invitee, when each uses dock and Jump to anything, then only the admin gets entries, and the non-admin's dock entry states why it is disabled.* The session list is requested for admins only. The dock still fits at 1024 px.

### 32. `[P]` Terminals on the socket

- **Plan:** `open_terminal` … `resize`, binary frames, `typing`, `size`. **Spec:** FR-5, FR-8, FR-9, FR-10, FR-11, FR-21.
- **Files:** `backend/app/playground/socket.py`, `backend/app/playground/service.py`, `backend/tests/integration/test_playground_ws_terminals.py`
- **Depends on:** 24, 25, 28
- **Do:** Wire the manager: opening, live output to all, snapshots on join, typing mark at most once a second, limits (64 KB input, cols 20–300, rows 5–100), closer registered with disconnect. Events `terminal_opened`, `terminal_closed`. Samples are ensured on connect (task 25's `ensure`).
- **Acceptance:**
  - *AC-4 — when an admin withdraws permission, then their next keystroke does not arrive:* input sent in a stream, some before and some after.
  - *AC-5* a watcher's open, input, resize, close, rename: `forbidden`, nothing at the machine.
  - *AC-9* a typist and a watcher receive the same bytes. *AC-10* interrupt, resize and who is typing. *AC-11* reconnect gets a snapshot and the counter has continued.
  - *AC-19* disconnect closes all terminals; opening gives `not_connected`. Oversized or malformed messages give `invalid` and do not close the socket.

### 33. `[P]` Proxied WebSockets and cancelling open responses

- **Plan:** Pages 4; `websockets` over the unix socket. **Spec:** FR-13, FR-15.
- **Files:** `backend/app/playground/pages.py`, `backend/pyproject.toml` (declare `websockets`), `backend/tests/integration/test_playground_proxy_ws.py`
- **Depends on:** 29
- **Do:** Relay WebSockets with the same checks and header rules, including subprotocols and message limits; `revoke(participant|session|port)` cancels open responses and relays and drops tokens.
- **Acceptance:**
  - *AC-13* the web-app sample's WebSocket echoes through the view.
  - *AC-15 — when the permission is withdrawn, then further requests from their open page are refused:* an endless HTTP response and an open WebSocket both end within 1 s of `revoke`, and another typist's stay open.
  - *AC-13* when the port leaves the list its streams end.

### 34. Pages on the socket and the view routes

- **Plan:** `open_page`, `page_path`, `close_page`, `ports`, `pages`, `page_ready`, `page_revoked`; `ANY /view/{token}/{path}`. **Spec:** FR-5, FR-13, FR-14, FR-15, FR-19.
- **Files:** `backend/app/playground/socket.py`, `backend/app/playground/routes.py`, `backend/app/playground/service.py`, `backend/tests/integration/test_playground_ws_pages.py`
- **Depends on:** 32, 33
- **Do:** Wire pages to permissions, presence and ownership; token redacted in access logs, uvicorn's included; view routes exempt from the app's cookie handling and cross-site check, since they use neither.
- **Acceptance:**
  - *AC-14 — Given a typist opens a page, when others look, then each sees which port and path are open;* `page_ready` goes to the requester only; two typists get separate tokens.
  - *AC-15 — when a watcher or non-participant requests it directly, then it is refused; when an admin allows the watcher, then it loads; when withdrawn, then refused.* Also on lapse (FR-7), removal, disconnect (*AC-19*) and leaving.
  - *AC-5* a watcher's `open_page` is `forbidden`; `port_not_published` for other ports; a path that isn't a path is `invalid`.
  - *AC-28* the token is absent from captured logs.

### 35. Reset and sample restore routes

- **Plan:** Reset; HTTP reset and restore. **Spec:** FR-17, FR-18, FR-21.
- **Files:** `backend/app/playground/service.py`, `backend/app/playground/routes.py`, `backend/tests/integration/test_playground_reset.py`
- **Depends on:** 23, 25, 34
- **Do:** Under the service lock: close terminals and pages, the fixed script, counts, restore; event `reset`. Restore for typists by participant token or account.
- **Acceptance:**
  - *AC-18 — Given containers, images, volumes and networks … when they confirm, then all are gone and samples restored.* `slow`, then reloads the base images for later tests: running and stopped containers, a used named volume, a user network, an image in use, build cache; an empty machine also succeeds. Leftovers are reported.
  - *AC-17* restore as typist works. *AC-5* reset by a typist, watcher, guest and restore by a watcher are 403 and change nothing. Reset while disconnected is 409. A second reset meanwhile waits or is refused, never interleaves.

### 36. Idle close, deletion, stale and reactivate

- **Plan:** Terminals — timers; HTTP delete, reactivate; existing session rules. **Spec:** FR-12, FR-21, FR-24.
- **Files:** `backend/app/playground/service.py`, `backend/app/playground/stale.py`, `backend/app/playground/routes.py`, `backend/tests/integration/test_playground_lifecycle.py`
- **Depends on:** 35
- **Do:** 15 minutes with nobody connected closes terminals; delete and stale release the machine at once; reactivate by admins only; deletion by admins with the existing deletion service where other kinds use it; `last_active_at` as other kinds. Event `session_deleted`.
- **Acceptance:**
  - *AC-12 — Given open terminals and a running container, when nobody has been connected for 15 minutes, then the terminals are closed and the container runs on; when the session is deleted or stale, then they are closed at once.* Injected clock; a rejoin at 14:59 keeps them.
  - *AC-24 — Given a session older than 30 days without activity, when opened, then it is read-only and cannot connect until an admin reactivates it.* Chat and input refused; reactivation by a non-admin is 403.
  - Deleting a connected session frees the machine for the next one; participants get `session_deleted` and 4411; events remain.

### 37. `[P]` Home snapshot

- **Plan:** In the app — Home. **Spec:** FR-22.
- **Files:** `backend/app/home/service.py`, `backend/app/playground/service.py` (triggers), `backend/tests/integration/test_playground_home.py`
- **Depends on:** 36
- **Do:** Tile kind `playground` `{title, host_name, live, count, avatars}`, filtered on the server. "Home changed" on create, join, leave, remove, delete, stale, reactivate.
- **Acceptance:**
  - *AC-22 — Given a live session, when participants, admins and an unrelated user load home, then the first two get the tile and the data sent to the third contains nothing of it.* Raw payload and pushed notifications of an unrelated account, guest and chess invitee contain neither title, invite nor participant. A removed participant loses the tile.
  - Each trigger produces a notification to those who may see it.

### 38. `[P]` Profile listing

- **Plan:** In the app — Profile. **Spec:** FR-24.
- **Files:** `backend/app/accounts/repo.py`, `backend/app/accounts/api.py`, `backend/app/deletion/repo.py`; test `backend/tests/integration/test_playground_profile.py`
- **Depends on:** 36
- **Do:** Playground sessions in the profile's session list and, where an existing kind is deletable there, deletable the same way; account deletion handles the new tables as it does the others; events keep `actor_name` only.
- **Acceptance:**
  - *AC-24 (FR-24)* a participant sees sessions they took part in, an admin host can delete one, a non-admin participant cannot; another account sees none of it.
  - Deleting an account leaves no dangling reference, and the event record still reads.

### 39. `[P]` Event record

- **Plan:** `GET /events`. **Spec:** FR-21.
- **Files:** `backend/app/playground/routes.py`, `backend/app/playground/repo.py`, `backend/tests/integration/test_playground_events.py`
- **Depends on:** 36
- **Do:** Newest first, `before` and `limit` (max 50), admins only.
- **Acceptance:**
  - *AC-21 — Given each listed event, when an admin reads the record, then actor and time are there, and no typed text or output is.* One session exercises every kind once; a marker typed and printed in a terminal, put in a page path and used as a file name appears nowhere in the table. Lapse and idle close name the system as actor. Non-admins 403.

### 40. `[P]` Home tile

- **Plan:** In the app — Home. **Spec:** FR-22.
- **Files:** `frontend/src/home/HomeLanding.tsx`, `frontend/src/home/SessionTile.tsx`, `frontend/src/home/rejoinToken.ts`, and tests
- **Depends on:** 37
- **Do:** Reuse `SessionTile` for kind `playground`, no preview; a *Start* entry for admins only if the other kinds have one.
- **Acceptance:**
  - *AC-22* title, host, live state and count, avatars, accessible name carrying the state; activating opens `/playground/s/:invite`; no preview request is made; an unknown tile kind still breaks nothing.

### 41. `[P]` Profile page entry

- **Plan:** In the app — Profile. **Spec:** FR-24.
- **Files:** `frontend/src/pages/ProfileSessions.tsx`, `frontend/src/pages/ProfileSessions.test.tsx`
- **Depends on:** 38
- **Do:** Kind label, link, and delete with the existing confirmation where the server allows it.
- **Acceptance:**
  - *FR-24* listed with kind, host and date; delete asks first and shows only for those allowed.

### 42. `[P]` Event record screen

- **Plan:** `PlaygroundWindow` — event record. **Spec:** FR-21.
- **Files:** `frontend/src/playground/EventRecord.tsx`, its test, `frontend/src/playground/PlaygroundWindow.tsx`
- **Depends on:** 39
- **Do:** List of who, what, when in words, with *Load more*; empty and error states.
- **Acceptance:**
  - *AC-21 — when an admin reads the record, then actor and time are there:* a sentence for every kind; an unknown kind is shown by its name; keyboard operable.

### 43. `[P]` Permission sweep over every message and route

- **Plan:** Test strategy AC 5. **Spec:** FR-5.
- **Files:** `backend/tests/integration/test_playground_forbidden.py`
- **Depends on:** 39
- **Do:** Table of every client message and route × watcher, typist, removed participant, non-participant, admin outside the session, signed-out; built from the socket's and router's own lists so a later addition without an entry fails. Fix what it finds.
- **Acceptance:**
  - *AC-5 — Given a watcher, when terminal input, terminal opening, reset, disconnect or a permission change is sent straight to the server, then each is refused and nothing reaches the machine.* Checked on the machine: no process, file, container or channel appears. Cross-site state changes are refused; an `Origin` the app doesn't accept cannot open the socket.

### 44. `[P]` Credential sweep over responses and logs

- **Plan:** Test strategy AC 28. **Spec:** NFR-4.
- **Files:** `backend/tests/integration/test_playground_secrets.py`
- **Depends on:** 39
- **Do:** One full session (connect, terminals, pages, failed connect, wrong host key, reset refused, disconnect) with all responses, frames and debug-level logs captured.
- **Acceptance:**
  - *AC-28 — Given a full session, when browser traffic, logs and repository are searched, then the credential is in none of them.* Neither raw, base64 nor a distinctive part of it; view tokens are absent from logs; gitleaks passes.

### 45. `[P]` E2E: sessions, permissions, terminals

- **Plan:** Test strategy AC 3, 9, 11. **Spec:** FR-1 to FR-11, FR-19.
- **Files:** `e2e/playground.spec.ts`
- **Depends on:** 18, 30, 40
- **Acceptance:**
  - *AC-3* an admin allows a guest through the warning; the guest types; withdrawn, they cannot.
  - *AC-9 — when a command prints, then both see the same output live, and the notice … is visible.*
  - *AC-11 — Given a running counter, when a participant reloads, then they see recent output and the counter has continued.*
  - *AC-6, AC-19* busy dialog, take over, disconnect as the admin sees them.

### 46. `[P]` E2E: browser view and samples

- **Plan:** Test strategy AC 13, 14, 17. **Spec:** FR-13, FR-14, FR-15, FR-17.
- **Files:** `e2e/playground-pages.spec.ts`
- **Depends on:** 18, 30, 34
- **Acceptance:**
  - *AC-13* the web-app sample built by its README shows, its links, fetch and WebSocket work, back, reload and path entry work; stopped, the port leaves the list.
  - *AC-14* the other participant sees port and path change. *AC-15* a watcher opening the view URL gets a refusal; withdrawn, the open frame disappears.
  - *AC-17* message samples in two terminals; edit, restore, original again.

### 47. `[P]` E2E: hostile page and hostile output

- **Plan:** Pages and their isolation; Test strategy AC 27. **Spec:** NFR-3, FR-16.
- **Files:** `e2e/playground-isolation.spec.ts`, `e2e/fixtures/playground-hostile/`
- **Depends on:** 11, 18, 34
- **Do:** Served by a container, opened both in the panel and directly by URL in a signed-in browser, against the real test Keycloak.
- **Acceptance:**
  - *AC-27 — neither can read the app's data or sign-in, act as the user, run in the app or write the clipboard, and the container receives no sign-in data.* Each attempt is made and shown to fail: storage, cookies, parent access, top navigation, popup, modal, download, service worker, fetch/form/image/WebSocket to the app and to the sign-in, forged `postMessage`, own-frame navigation to the app, `<meta refresh>`, `<base>`; output with OSC 52, OSC 8, title, device reports, very long lines.
  - *AC-16* a page redirecting to the hub or a home address: no request is seen there.

### 48. `[P]` E2E: echo latency under flood

- **Plan:** Test strategy AC 30. **Spec:** NFR-6.
- **Files:** `e2e/playground-latency.spec.ts`
- **Depends on:** 18, 32, 27
- **Acceptance:**
  - *AC-30 — Given one terminal printing without pause, when a typist types in another, then echo stays within 150 ms (95th percentile), and interrupting the first works.* At least 60 keystrokes; with a second participant connected; chat and presence still update; runs in `last`, under 30 s.

### 49. `[P]` E2E: look matrix, keyboard, accessibility, home and dock

- **Plan:** Constitution 10; Test strategy AC 22, 23, 32. **Spec:** FR-22, FR-23, NFR-8.
- **Files:** `e2e/audi/matrix.ts`, `e2e/audi/matrix-playground.spec.ts`, `e2e/playground-a11y.spec.ts`
- **Depends on:** 18, 30, 31, 40, 41, 42
- **Do:** Screens: start page with list and event record, session connected with 4 terminals, with a browser view, not connected, stale, guest watching. Also a visual look at the real app.
- **Acceptance:**
  - *AC-32 — Given the screens in light, dark and reduced motion from 1024 px up, when the look and keyboard checks run, then they pass, including leaving a terminal by keyboard.* axe without violations; keyboard-only: start, open a terminal, run a command, leave, allow a guest, disconnect.
  - *AC-22, AC-23* tile, dock and jump as admin, non-admin and guest.

### 50. `[P]` Real hub check and RUNBOOK

- **Plan:** Prerequisites on the real machine; Test strategy AC 25, 26, 29, 31. **Spec:** NFR-1, NFR-2, NFR-5, NFR-7.
- **Files:** `deploy/hub/playground-check.sh`, `deploy/hub/RUNBOOK.md`; test `backend/tests/unit/test_playground_check_script.py`
- **Depends on:** 4, 23
- **Do:** RUNBOOK: check OS and Docker version first, fixed address, user, restricted key, host key, `.env.hub`, no router forwarding, nothing else on the machine, reinstall after suspected compromise, a deploy closes terminals. Script: pinned SSH, Docker answers, image pull, app status `up`, and a given published port unreachable from a host outside. Running it on 192.168.178.114 needs the owner; results go into `notes.md` at validation.
- **Acceptance:**
  - *AC-25 — when a public image is pulled by name in a terminal, then it succeeds.* *AC-26 — requested from the internet without a session, then it is not reachable.* Both as script steps, run on the real hub.
  - *AC-29* the checklist is complete; *AC-31 — one machine and one connected session are all it configures.*
  - The test runs the script against `playground-machine`: passes, and fails with a wrong host key; it prints no key.

### 51. Tell sessions apart: host, last activity and start

- **Plan:** Contracts — HTTP (amended 2026-12-01). **Spec:** FR-6, FR-21, FR-24.
- **Files:** `backend/app/playground/service.py`, `routes.py`, `repo.py`; `frontend/src/playground/PlaygroundWindow.tsx`, `MachineControls.tsx`, `EventRecord.tsx`, `playgroundTime.ts`; their tests
- **Depends on:** 30, 42
- **Do:** Owner and list carry host and last activity; each event carries its session's host and start, also after deletion.
- **Acceptance:**
  - *AC-6* the busy dialog names A with its host and last activity.
  - *AC-21* each event says whose session it was and when it started.
  - *AC-33 — Given two sessions of one host, when an admin reads the list, then each shows its host and last activity.*

## Criteria covered

| AC | Tasks | AC | Tasks | AC | Tasks | AC | Tasks |
|---|---|---|---|---|---|---|---|
| 1 | 3, 13, 22 | 9 | 15, 32, 45 | 17 | 8, 19, 25, 35, 46 | 25 | 50 |
| 2 | 20, 27 | 10 | 14, 15, 19, 32 | 18 | 30, 35 | 26 | 4, 50 |
| 3 | 2, 17, 28, 45 | 11 | 5, 24, 32, 45 | 19 | 14, 23, 30, 32, 34, 45 | 27 | 6, 11, 15, 16, 29, 47 |
| 4 | 2, 3, 14, 20, 28, 30, 32 | 12 | 36 | 20 | 4, 12, 13, 14, 22, 23, 27 | 28 | 4, 34, 44 |
| 5 | 15, 28, 32, 34, 35, 43 | 13 | 7, 16, 19, 26, 29, 33, 46 | 21 | 3, 39, 42, 51 | 29 | 50 |
| 6 | 10, 23, 30, 45, 51 | 14 | 7, 14, 16, 34, 46 | 22 | 37, 40, 49 | 30 | 5, 24, 48 |
| 7 | 2, 28 | 15 | 16, 29, 33, 34, 46 | 23 | 22, 31, 49 | 31 | 4, 50 |
| 8 | 1, 18, 21, 24 | 16 | 6, 26, 29, 47 | 24 | 23, 27, 36, 38 | 32 | 9, 15, 27, 49 |
| 33 | 51 | | | | | | |
