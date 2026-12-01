# 023 — Docker playground

Status: approved (2026-11-30; amended 2026-12-01: FR-6, FR-15, FR-16, FR-21, NFR-3, AC-6, AC-15, AC-16, AC-21, AC-27, AC-33). Part 1 of 2; the Docker presentation that uses it is spec 024.

## Problem / Why

Learning Docker needs a real Docker host: building images, starting containers, letting two of them talk, and opening the small web applications they serve. A physical machine on the home network (today `192.168.178.114`) has Docker for this. The app should give admins, and people an admin trusts in a session, terminals on that machine and a browser view of the applications on it. The app is reachable from the internet and typing there amounts to full control of the machine, so access is controlled by admins: only they start sessions, and nobody else types unless an admin allows it.

## Users

- **Admin** — has this app's admin role. Creates playground sessions, invites people, decides who may type.
- **Typist** — a participant who may use the machine, terminals and browser view alike: every admin in the session, and every participant an admin has allowed in that session.
- **Watcher** — any other participant, signed in or an anonymous guest from an invite link.

The **playground machine** is the configured Docker host.

## Functional requirements

### Sessions and access

- **FR-1** WHEN an admin starts a playground session THE SYSTEM SHALL create it with an invite link; nobody else SHALL be able to create one.
- **FR-2** WHEN someone opens the invite link THE SYSTEM SHALL let them join as in other sessions (no account needed, at most 5 participants), as a watcher unless they are an admin.
- **FR-3** WHEN an admin allows a participant to type THE SYSTEM SHALL make that participant, signed in or guest, a typist in that session only, after telling the admin that this gives full control of the playground machine and, through it, access to the home network it is on.
- **FR-4** WHEN an admin withdraws the permission or removes a participant THE SYSTEM SHALL stop their input at once, in terminals and browser views already open. The invite link stays valid: whoever was removed may rejoin with it, as a watcher unless they are an admin. WHEN an admin asks for a new invite link THE SYSTEM SHALL replace the link, refusing the old one to newcomers while everyone already in the session stays; it SHALL never replace it on its own.
- **FR-5** WHEN a watcher or non-participant attempts input, or any other action reserved to typists or admins, THE SYSTEM SHALL refuse it on the server, whatever the client shows.
- **FR-6** WHEN a session is connected to the machine and an admin tries to connect a second one THE SYSTEM SHALL refuse, naming the connected session with its host and last activity, and offer to disconnect it first. A presentation session with the playground attached (024) counts as a connected session. (All sessions use the same machine and are not isolated from each other.)
- **FR-7** WHEN no admin has been present for 10 minutes THE SYSTEM SHALL make every non-admin a watcher again, so that nobody controls the machine unattended; an admin has to allow them anew.

### Terminals

- **FR-8** WHEN a typist opens a terminal THE SYSTEM SHALL start a separate interactive command line on the playground machine, able to use Docker, up to 4 per session, each with a name and shown singly or side by side.
- **FR-9** WHEN a terminal produces output THE SYSTEM SHALL show it live to all participants, watchers included, and state visibly that everyone in the session sees it.
- **FR-10** WHEN a typist types, pastes, interrupts a program or resizes a terminal THE SYSTEM SHALL pass it on as an ordinary terminal would, and SHALL show which typist is typing.
- **FR-11** WHEN a participant joins late or reconnects THE SYSTEM SHALL show the recent output of each open terminal, and running programs SHALL have continued.
- **FR-12** WHEN no participant has been connected for 15 minutes, or the session is deleted or becomes stale, THE SYSTEM SHALL close its terminals. Containers keep running until stopped or reset.

### Browser

- **FR-13** WHEN a container publishes a web application on the playground machine THE SYSTEM SHALL let a typist open it by port in a browser view in the session, with back, reload and path entry, and SHALL list the currently published ports.
- **FR-14** WHEN a typist opens a page THE SYSTEM SHALL show every other participant which port and path are open; each typist uses their own copy of the page.
- **FR-15** WHEN anyone other than a typist requests a page of the browser view THE SYSTEM SHALL refuse it on the server; the permission is the one given for typing (FR-3), and withdrawing it (FR-4, FR-7) ends access to open pages at once. The address of an opened page is a secret given only to the typist who opened it and works for whoever holds it until that access ends; nobody else is sent it (accepted by the owner, 2026-12-01).
- **FR-16** WHEN a browser view is asked for anything other than a port published by a container on the playground machine (another host, another address, the machine's own administrative services, a redirect leading elsewhere) THE SYSTEM SHALL refuse it. *Accepted limit (owner, 2026-12-01):* a page's WebRTC code can make the typist's own browser send connection packets, without sign-in data, to other addresses.

### Operating it

- **FR-17** WHEN a typist connects THE SYSTEM SHALL offer a set of sample projects on the machine: a static web page, a small web application, and a message sender and receiver for two terminals; a restore action SHALL return them to their original state.
- **FR-18** WHEN an admin chooses *Reset playground* and confirms THE SYSTEM SHALL remove every container, image, volume, user-defined network and build cache on the machine and restore the sample projects. The confirmation SHALL say that this covers everything in Docker on that machine, not only this session's.
- **FR-19** WHEN an admin chooses *Disconnect* THE SYSTEM SHALL at once close all terminals and browser views and refuse new ones until an admin reconnects.
- **FR-20** WHEN the machine cannot be reached or is not configured THE SYSTEM SHALL say so, keep the rest of the app unaffected, and reconnect when it is available.
- **FR-21** WHEN a session is created, connected or disconnected, a typing permission changes, a terminal opens or closes, or a reset happens THE SYSTEM SHALL record who did it and when, readable by admins, with the host and start of the session it belongs to. Typed text and terminal output SHALL NOT be recorded.

### In the app

- **FR-22** WHEN a playground session is live THE SYSTEM SHALL show a home tile (title, host, live state and count, avatars, no terminal preview) to its participants and to admins; activating it opens the session. Nobody else SHALL receive any trace of it.
- **FR-23** WHEN an admin uses the dock or *Jump to anything* THE SYSTEM SHALL offer the playground area and the admin's playground sessions there. For others the dock entry is disabled with an accessible reason; guests see only the session they were invited to, and chess invitees see nothing of the feature.
- **FR-24** Playground sessions SHALL show admins their host and last activity in the list, and otherwise follow the existing session rules: chat, durable storage, profile listing, stale after 30 days (read-only, admin reactivates), deletion with confirmation.

## Non-functional requirements

- **NFR-1 Network.** Access control by admins (FR-1 to FR-7) is the protection; the machine is not separated from the home network and keeps its place and internet access. *Accepted risk (decided by the owner, 2026-11-30):* a typist, or a program in a container, can reach other devices on the home network and use its internet connection.
- **NFR-2 No direct exposure.** The playground SHALL NOT make the machine or its containers reachable from the internet except through the app and its access rules.
- **NFR-3 Isolation of the app.** Pages served by containers SHALL be unable to read or act on the app, the shared sign-in, other hub applications or a user's session with them; no sign-in data SHALL be forwarded to containers. Terminal output is untrusted and SHALL NOT be able to run anything in the app or write to a participant's clipboard. *Accepted limit (owner, 2026-12-01):* a container page can write the clipboard in response to the participant's own click in it, as any website can.
- **NFR-4 Secrets.** The app's credential for the machine SHALL reach neither browser, repository nor logs, and SHALL open nothing else. No hub secret is stored on the machine.
- **NFR-5 Dedicated machine.** The machine is used only for the playground (confirmed by the owner, 2026-11-30: nothing else runs on it) and holds no personal data. Reset (FR-18) is housekeeping; after a suspected compromise the machine is reinstalled.
- **NFR-6 Responsiveness.** At home, typed characters appear within 150 ms at the 95th percentile. Heavy output in one terminal SHALL NOT freeze the others, the session or the app, and interrupting it SHALL still work.
- **NFR-7 Simplicity.** One machine, one connected session, no network changes, the smallest setup that works.
- **NFR-8 UI.** Complies with `memory/constitution-ui.md`: existing tokens and primitives (a terminal or browser panel may be new, with tests); light, dark, reduced motion; keyboard operation including a documented way to leave a terminal; terminal state and permission changes announced to screen readers; usable from 1024 px up without page overflow. Look matrix entry and E2E flows are required.

## Out of scope

- Browsing any other device on the home network, or the internet, through the browser view.
- Graphical desktop access; more than one playground machine; private machines or isolation per user or session.
- Compose-file editors, container dashboards, file upload (sample projects and the terminal's own tools suffice).
- Recording or replaying terminals; running anything on a schedule.
- Limiting what a typist can do on the machine itself; separating the machine from the home network.

## Acceptance criteria

- **AC-1 (FR-1)** Given an admin, an editor and a guest, when each tries to start a playground session, then only the admin gets one, with an invite link.
- **AC-2 (FR-2)** Given a session with 4 participants, when a guest joins, then they are a watcher; when a sixth person tries, then they are refused as full.
- **AC-3 (FR-3)** Given a watching guest, when an admin allows typing and confirms the warning, then the guest can type in this session, and is a watcher in any other.
- **AC-4 (FR-4)** Given a typist with an open terminal, when an admin withdraws permission, then their next keystroke does not arrive; when removed, then they are out, the link is unchanged and a rejoin makes them a watcher. Given an admin asks for a new link, then the old one admits no newcomer, the new one does, and present participants stay.
- **AC-5 (FR-5)** Given a watcher, when terminal input, terminal opening, reset, disconnect or a permission change is sent straight to the server, then each is refused and nothing reaches the machine.
- **AC-6 (FR-6)** Given session A is connected, when an admin connects B, then it is refused naming A with its host and last activity; when they choose to disconnect A, then B connects and A's terminals are closed.
- **AC-7 (FR-7)** Given an allowed guest, when the last admin has been away 10 minutes, then the guest can no longer type, and still cannot when the admin returns.
- **AC-8 (FR-8)** Given a typist, when they open 4 terminals, then each is independent and `docker ps` works in each; when they open a fifth, then it is refused with the limit.
- **AC-9 (FR-9)** Given a typist and a watcher, when a command prints, then both see the same output live, and the notice that all can see it is visible.
- **AC-10 (FR-10)** Given a running program, when a typist presses the interrupt key, then it stops; when they resize, then the program sees the new size; others see who is typing.
- **AC-11 (FR-11)** Given a running counter, when a participant reloads, then they see recent output and the counter has continued.
- **AC-12 (FR-12)** Given open terminals and a running container, when nobody has been connected for 15 minutes, then the terminals are closed and the container runs on; when the session is deleted or stale, then they are closed at once.
- **AC-13 (FR-13)** Given a container publishing a web page, when a typist picks its port, then the page shows in the session; when it stops, then the port leaves the list.
- **AC-14 (FR-14)** Given a typist opens a page, when others look, then each sees which port and path are open.
- **AC-15 (FR-15)** Given an open page, when a watcher or non-participant without that page's secret address requests it, then it is refused; when an admin allows the watcher, then it loads; when the permission is withdrawn, then further requests from their open page are refused.
- **AC-16 (FR-16)** Given a typist, when they request the hub, another home address, an unpublished or administrative port, or a page redirecting there, then no request reaches that target, apart from the accepted limit in FR-16.
- **AC-17 (FR-17)** Given the sample projects, when the message samples are run in two terminals, then a sent message appears in the other; given edited samples, when restored, then they are original again.
- **AC-18 (FR-18)** Given containers, images, volumes and networks, when an admin cancels, then nothing changes; when they confirm, then all are gone and samples restored.
- **AC-19 (FR-19)** Given open terminals and pages, when an admin disconnects, then all close and new ones are refused until reconnecting.
- **AC-20 (FR-20)** Given the machine is off, when a session is opened, then the state is shown and the rest of the app works; when it returns, then the session reconnects.
- **AC-21 (FR-21)** Given each listed event, when an admin reads the record, then actor, time and the session's host and start are there, and no typed text or output is.
- **AC-22 (FR-22)** Given a live session, when participants, admins and an unrelated user load home, then the first two get the tile and the data sent to the third contains nothing of it.
- **AC-23 (FR-23)** Given an admin, a non-admin account, a guest and a chess invitee, when each uses dock and *Jump to anything*, then only the admin gets entries, and the non-admin's dock entry states why it is disabled.
- **AC-24 (FR-24)** Given a session older than 30 days without activity, when opened, then it is read-only and cannot connect until an admin reactivates it.
- **AC-25 (NFR-1)** Given the machine on the home network, when a public image is pulled by name in a terminal, then it succeeds.
- **AC-26 (NFR-2)** Given a running container with a published port, when it is requested from the internet without a session, then it is not reachable.
- **AC-27 (NFR-3)** Given a hostile container page and hostile terminal output, when shown, then neither can read the app's data or sign-in, act as the user, run in the app or write the clipboard (apart from the accepted limit in NFR-3), and the container receives no sign-in data.
- **AC-28 (NFR-4)** Given a full session, when browser traffic, logs and repository are searched, then the credential is in none of them.
- **AC-29 (NFR-5)** Given the machine before first connection, when the setup checklist is followed, then no personal data or other service remains on it.
- **AC-30 (NFR-6)** Given one terminal printing without pause, when a typist types in another, then echo stays within 150 ms (95th percentile), and interrupting the first works.
- **AC-31 (NFR-7)** Given the setup guide, when followed, then one machine and one connected session are all it configures.
- **AC-32 (NFR-8)** Given the screens in light, dark and reduced motion from 1024 px up, when the look and keyboard checks run, then they pass, including leaving a terminal by keyboard.
- **AC-33 (FR-24)** Given two sessions of one host, when an admin reads the list, then each shows its host and last activity.

### UI checklist (constitution-ui E)

- [x] Home presence: FR-22
- [x] Dock / Jump to anything: FR-23
- [x] Guest and invitee view: FR-2, FR-15, FR-23
- [x] Tokens, primitives, dark, reduced motion, keyboard, screen reader: NFR-8
- [ ] Look matrix entry and E2E tasks: required by NFR-8, created in `/sdd-tasks`

## Open questions

None.
