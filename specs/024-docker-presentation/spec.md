# 024 — Interactive Docker presentation

Status: approved (2026-11-30). Part 2 of 2; depends on spec 023 (terms *typist*, *watcher* and *playground machine* are defined there). Amends 013 (presentation sessions).

## Problem / Why

A group learning Docker should move from the idea to a running container in one sitting: first how Docker works, then building an image, then the commands and running. Slides alone stay abstract, and a bare terminal has no thread. The presentation library (013) already keeps a group on the same slide, but its slides are deliberately cut off from app and network. This feature adds an interactive Docker presentation and lets a presentation session show the real playground machine beside the slides, without weakening that isolation.

## Users

- **Host** — leads the presentation (013). Hosting and typing are separate rights.
- **Admin** — attaches the playground and decides who types (023).
- **Participants** — follow along as watchers, or try commands as typists.

## Functional requirements

### Playground beside the slides

- **FR-1** WHEN an admin in a presentation session attaches the playground THE SYSTEM SHALL show its terminals and browser beside the slides for everyone, under all access rules of 023; detaching closes them. An attached presentation session counts as the one connected session (023 FR-6): WHILE another session is connected, attaching SHALL be refused, naming it, with the offer to disconnect it first. Without the playground, presentation sessions behave as today.
- **FR-2** WHEN the host changes or hosting passes on THE SYSTEM SHALL leave typing permissions unchanged.
- **FR-3** WHEN the playground is attached THE SYSTEM SHALL let each participant resize or hide it, and slide following, drawing and chat SHALL keep working.
- **FR-4** WHEN the current slide offers commands THE SYSTEM SHALL list them, in full and as plain text, in controls belonging to the app rather than the slide.
- **FR-5** WHEN a typist activates an offered command THE SYSTEM SHALL place it in the terminal they chose without running it; only the typist pressing Enter runs it. A slide SHALL NOT be able to place or run anything by itself.
- **FR-6** WHEN an offer contains a line break or control character, or exceeds 500 characters, THE SYSTEM SHALL discard it.
- **FR-7** WHEN a watcher sees offered commands, or no playground is attached, THE SYSTEM SHALL let them be read and copied only.
- **FR-8** WHEN the slide changes THE SYSTEM SHALL replace the offers with those of the new slide.

### The presentation

- **FR-9** THE SYSTEM SHALL ship a presentation "Docker, step by step" in the library, meeting all existing presentation rules, in English.
- **FR-10** The presentation SHALL have four parts in this order: how Docker works; building an image; commands and running; good habits. It SHALL show the steps ahead at the start and the current position throughout.
- **FR-11** *How Docker works* SHALL explain: a container as an isolated process versus a virtual machine; image versus container; layers and the writable layer; client, engine and registry; and what happens between entering a run command and the program starting.
- **FR-12** *Building* SHALL explain: Dockerfile instructions, build context, layer cache and the effect of instruction order, tags, and multi-stage builds, by building a sample project of 023.
- **FR-13** *Commands and running* SHALL cover running, listing, logs, entering a container, stopping, removing, published ports, environment, volumes, and two containers exchanging messages over a network by name, using several terminals and the browser.
- **FR-14** The presentation SHALL contrast, each with a side-by-side view and a command whose result shows the difference: `RUN` / `CMD` / `ENTRYPOINT`; `ENTRYPOINT` in the Dockerfile versus `docker run` and its arguments and overrides; exec versus shell form; `docker run` / `start` / `exec`; image versus container; `COPY` / `ADD`; `ARG` / `ENV`; `EXPOSE` versus publishing a port; volume versus bind mount; `stop` / `kill`.
- **FR-15** *Good habits* SHALL give for each habit the reason and a bad and good example, and habits SHALL also be pointed out where they first apply: pinned versions; small base images; `.dockerignore`; cache-friendly order; multi-stage builds; not running as root; no secrets in images or build arguments; exec form so signals arrive; one concern per container; data in volumes; publishing only needed ports; resource limits; health checks; never handing a container the Docker control socket without need; scanning and updating images; cleaning up.
- **FR-16** Each of the first three parts SHALL contain at least one interactive diagram that can be stepped through and one question asking participants to predict a result before it is revealed.
- **FR-17** WHEN the host steps a diagram or reveals an answer THE SYSTEM SHALL show every participant the same step.
- **FR-18** WHEN a hands-on step is shown THE SYSTEM SHALL show the command, what each part means, and the expected result, so the presentation is complete without a playground.
- **FR-19** Every offered command SHALL work, in slide order, on a freshly reset playground, and the last step SHALL clean up what the presentation created without touching anything else.

### In the app

- **FR-20** A presentation session with the playground attached SHALL keep its existing home tile, marked as having a playground only for those who may open it; no new tile, dock entry or *Jump to anything* kind is added. The presentation is found through the existing library, and guests see it as they see any presentation.

## Non-functional requirements

- **NFR-1** Slides remain isolated as in 013: no network, no app access. The only addition is that a slide may offer commands as text.
- **NFR-2** The presentation fits the 5 MB limit and loads nothing from outside.
- **NFR-3** Complies with `memory/constitution-ui.md`: existing tokens and primitives in the app's controls; light, dark, reduced motion, keyboard and screen reader in both app controls and slides; slides and playground fit side by side from 1024 px up. Look matrix entry and E2E flows are required.
- **NFR-4** Contents match current Docker behaviour; outputs shown as expected are taken from real runs.

## Out of scope

- Running commands by one click or automatically; checking whether participants ran a command; scores.
- Slides reading terminal output.
- Compose, Swarm, Kubernetes, publishing to a registry, Docker installation.
- An editor for offered commands (they are part of the presentation's content).
- Changes to the Docker lessons with simulated terminals (006).

## Acceptance criteria

- **AC-1 (FR-1)** Given a presentation session, when an admin attaches the playground, then all see it and only typists can type; when a non-admin host tries, then it is refused; when detached, then terminals close. Given another session is connected, when an admin attaches, then it is refused naming that session; when they choose to disconnect it, then attaching succeeds.
- **AC-2 (FR-2)** Given a watching participant, when hosting passes to them, then they still cannot type, and existing typists still can.
- **AC-3 (FR-3)** Given an attached playground, when one participant hides it, then only their view changes, and following, drawing and chat work.
- **AC-4 (FR-4)** Given a slide offering a command containing markup, when shown, then the app lists it literally, outside the slide.
- **AC-5 (FR-5)** Given a typist and a chosen terminal, when they activate an offer, then the text stands at the prompt and has not run; when they press Enter, then it runs. Given a slide script that offers repeatedly, then no terminal receives anything.
- **AC-6 (FR-6)** Given offers with a line break, an escape character, or 501 characters, when sent, then none is listed.
- **AC-7 (FR-7)** Given a watcher, when they view offers, then copying works and placing is neither available nor accepted by the server; the same copying works without a playground.
- **AC-8 (FR-8)** Given slide A's offers, when the host moves to B, then only B's are listed.
- **AC-9 (FR-9)** Given a fresh installation, when the library opens, then "Docker, step by step" is in it and can start a session.
- **AC-10 (FR-10)** Given the presentation, when walked through, then the four parts appear in order, the overview comes first and every slide shows the position.
- **AC-11 (FR-11)** Given part 1, when checked against FR-11, then each topic has a slide.
- **AC-12 (FR-12)** Given part 2, when its commands are run, then the sample image builds, and a changed source file reuses the cached layers as explained.
- **AC-13 (FR-13)** Given part 3, when its commands are run, then a page shows in the browser view and a message passes between containers in two terminals.
- **AC-14 (FR-14)** Given each listed contrast, when its commands are run, then the results differ as the slide states.
- **AC-15 (FR-15)** Given each listed habit, when looked up, then it has a reason, a bad and a good example.
- **AC-16 (FR-16)** Given parts 1 to 3, when inspected, then each has a stepped diagram and a prediction question, usable by keyboard.
- **AC-17 (FR-17)** Given a host and a participant, when the host steps a diagram or reveals an answer, then the participant sees the same; a late joiner sees the current step.
- **AC-18 (FR-18)** Given no playground, when a hands-on slide shows, then command, explanation and expected result are all there.
- **AC-19 (FR-19)** Given a freshly reset playground plus one unrelated container, when all commands run in order, then each gives its expected result and at the end only the unrelated container and the samples remain of what is not cached base images.
- **AC-20 (FR-20)** Given a session with playground, when a participant and an unrelated user load home, then the participant's tile is marked and the other receives no mark.
- **AC-21 (NFR-1)** Given a slide script trying network, app data or terminal input, when run, then every attempt fails.
- **AC-22 (NFR-2)** Given the presentation, when loaded with no network, then it is complete and at most 5 MB.
- **AC-23 (NFR-3)** Given light, dark and reduced motion from 1024 px up, when look and keyboard checks run, then they pass.
- **AC-24 (NFR-4)** Given the expected results, when compared with a real run, then they agree apart from ids, times and sizes.

### UI checklist (constitution-ui E)

- [x] Home presence, dock, Jump to anything, guest view: FR-20
- [x] Tokens, primitives, dark, reduced motion, keyboard, screen reader: NFR-3
- [ ] Look matrix entry and E2E tasks: required by NFR-3, created in `/sdd-tasks`

## Open questions

None.
