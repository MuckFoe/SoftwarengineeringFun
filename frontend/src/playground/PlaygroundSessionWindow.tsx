// A playground session (spec 023 FR-2, FR-9, FR-20, FR-24, NFR-8): the name prompt (none when
// signed in), then the terminals with the browser below, the participants and the chat. What
// someone may do is the server's decision; the panels only hide what it would refuse.
import {
  type FormEvent,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useReducer,
  useRef,
  useState,
} from "react";
import { flushSync } from "react-dom";
import { Link, useParams } from "react-router";
import type { ChatMessage } from "../api/types";
import { useMe } from "../auth/useMe";
import { BASE } from "../base";
import { type SendResult, useChat } from "../chat/useChat";
import { ChatColumn, startsNarrow, useChatDock } from "../components/ChatColumn";
import type { ChatPaneProps } from "../components/ChatPane";
import { NotFound } from "../pages/NotFound";
import { AppHeader } from "../ui/AppHeader";
import { Banner } from "../ui/Banner";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { InlineMessage } from "../ui/InlineMessage";
import { CopyInviteButton } from "../ui/InviteLink";
import { PinnablePanel, type PinnablePanelHandle } from "../ui/PinnablePanel";
import { TextField } from "../ui/TextField";
import { usePanelSize } from "../ui/usePanelSize";
import { usePinned } from "../ui/usePinned";
import { Window } from "../ui/Window";
import { BrowserPanel } from "./BrowserPanel";
import { MachineControls, type Notice } from "./MachineControls";
import { ParticipantsPanel } from "./ParticipantsPanel";
import styles from "./PlaygroundSessionWindow.module.css";
import {
  getChat,
  getSession,
  isPlaygroundError,
  reactivate as reactivateSession,
  removeChatMessage,
} from "./playgroundApi";
import {
  type PlaygroundEvents,
  PlaygroundSocket,
  type SocketFactory,
  storedIdentity,
} from "./playgroundSocket";
import {
  canType,
  initialPlaygroundState,
  isTypist,
  type PlaygroundAction,
  type PlaygroundState,
  playgroundReducer,
} from "./playgroundState";
import type {
  PlaygroundServerMessage,
  PlaygroundSessionState,
  TerminalFrame,
} from "./playgroundTypes";
import { TerminalGrid, type TerminalGridHandle } from "./TerminalGrid";

/** Why this browser is not in the session (any more). */
type Ending = "deleted" | "removed" | "full" | "replaced";

type PageState =
  | { kind: "loading" }
  | { kind: "not_found" }
  | { kind: "error" }
  | { kind: "ready"; info: PlaygroundSessionState }
  | { kind: "stale"; info: PlaygroundSessionState }
  | { kind: "ended"; ending: Ending; text: string };

const ENDINGS: Record<
  Ending,
  { icon: "trash" | "people" | "exclamation"; title: string; text: string; again?: string }
> = {
  deleted: { icon: "trash", title: "This session was deleted", text: "" },
  removed: {
    icon: "people",
    title: "You were removed from this session",
    text: "An admin removed you. You can join again, as a watcher unless you are an admin.",
    again: "Join again",
  },
  full: {
    icon: "people",
    title: "This session is full",
    text: "At most 5 people can be in it at once.",
    again: "Try again",
  },
  replaced: {
    icon: "exclamation",
    title: "This session is open elsewhere",
    text: "It was opened in another tab or window.",
    again: "Use it here",
  },
};

const DELETED_BY: Record<"host" | "admin", string> = {
  host: "The host deleted it.",
  admin: "An admin deleted it.",
};

const STALE_TEXT = "This session has gone stale, so nobody can use the machine or chat.";

/** The socket's events that change the session's state (chat is useChat's). */
const STATE_EVENTS = [
  "welcome",
  "presence",
  "role",
  "machine",
  "terminal_opened",
  "terminal_closed",
  "terminal_renamed",
  "size",
  "typing",
  "typing_expired",
  "ports",
  "pages",
  "page_ready",
  "page_revoked",
  "invite_replaced",
  "session_deleted",
  "error",
] as const satisfies readonly (PlaygroundServerMessage["type"] | "typing_expired")[];

/** Same rule as joining a coding session. */
function nameProblem(name: string): string | null {
  return name.length < 1 || name.length > 30 ? "Enter a name from 1 to 30 characters." : null;
}

interface Announcement {
  id: number;
  text: string;
}

/** How many past announcements stay readable; only new ones are spoken. */
const KEPT_ANNOUNCEMENTS = 5;

/** The one polite live region: several changes at once are all announced, in order. */
function useAnnouncements(): [Announcement[], (text: string) => void] {
  const [announcements, setAnnouncements] = useState<Announcement[]>([]);
  const nextId = useRef(0);
  const announce = useCallback((text: string) => {
    nextId.current += 1;
    const id = nextId.current;
    setAnnouncements((before) => [...before, { id, text }].slice(-KEPT_ANNOUNCEMENTS));
  }, []);
  return [announcements, announce];
}

interface Panel {
  /** Holds the focus now. */
  has(focused: Element): boolean;
  focus(direction: "next" | "previous"): void;
}

/** F6 and Shift+F6 to the next and previous panel; returns the same step for a terminal. */
function usePanelKeys(panels: readonly Panel[]) {
  const latest = useRef(panels);
  latest.current = panels;

  const step = useCallback((direction: "next" | "previous") => {
    const all = latest.current;
    const focused = document.activeElement;
    const at = focused ? all.findIndex((panel) => panel.has(focused)) : -1;
    const from = at < 0 && direction === "previous" ? 0 : at;
    const to = from + (direction === "next" ? 1 : -1) + all.length;
    all[to % all.length]?.focus(direction);
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "F6" || e.ctrlKey || e.altKey || e.metaKey || e.defaultPrevented) return;
      if (e.target instanceof Element && e.target.closest('dialog, [role="dialog"]')) return;
      e.preventDefault();
      step(e.shiftKey ? "previous" : "next");
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [step]);

  return step;
}

/** A panel found below `root`; `open` shows it first if it is unpinned. */
function panelAt(
  root: RefObject<HTMLElement | null>,
  selector: string,
  targets: string[],
  open?: () => void,
): Panel {
  const find = () => root.current?.querySelector<HTMLElement>(selector);
  return {
    has: (focused) => find()?.contains(focused) ?? false,
    focus() {
      // What is inside takes the focus only once it is shown.
      if (open) flushSync(open);
      const panel = find();
      for (const target of targets) {
        const el = panel?.querySelector<HTMLElement>(target);
        if (el) return el.focus();
      }
      panel?.focus();
    },
  };
}

const CHAT_PANEL = 'section[aria-label="Chat"]';
const CHAT_TARGETS = ["textarea:not(:disabled)", "ol"];
const HEADER_TARGETS = ['[role="toolbar"] [tabindex="0"]'];

/** The session's link to the machine. A first connection is not a lost one. */
type MachineLink = "off" | "connecting" | "lost" | "up";

function machineLink(
  { connected, machine }: PlaygroundState,
  before: MachineLink | null,
): MachineLink {
  if (!connected) return "off";
  if (machine === "connecting") return before === "up" || before === "lost" ? "lost" : "connecting";
  return machine === "up" ? "up" : "lost";
}

const LINK_TEXT: Record<MachineLink, string> = {
  off: "This session is not connected to the playground machine. An admin can connect it.",
  connecting: "Connecting to the playground machine…",
  lost: "The playground machine cannot be reached. It reconnects as soon as it is available.",
  up: "The playground machine is connected.",
};

const OFFLINE_TEXT = "The connection to the session was lost. Reconnecting…";

/** Refusals that are shown here; the terminals show `terminal_limit` themselves. */
function refusalText({ error }: PlaygroundState): string | null {
  switch (error?.code) {
    case undefined:
    case "terminal_limit":
      return null;
    case "forbidden":
      return "That was refused: you are not allowed to do it.";
    case "not_connected":
      return "That was refused: the playground machine is not connected.";
    case "port_not_published":
      return "The page was not opened: no container publishes that port.";
    case "invalid":
      return "That was refused: the server could not use the request.";
    default:
      return `That was refused (${error?.code}).`;
  }
}

/** The browser panel's height until its divider is moved, px; an open page needs more. */
const BROWSER_HEIGHT_PX = 240;
const PAGE_HEIGHT_FRACTION = 0.6;

/** The participants panel's smallest height, px. */
const PEOPLE_MIN_PX = 64;

interface Props {
  /** Injectable for tests; defaults to a real WebSocket. */
  createSocket?: SocketFactory;
}

/** One instance per link: another session's link starts afresh. */
export function PlaygroundSessionWindow({ createSocket }: Props) {
  const { invite = "" } = useParams();
  return <SessionPage key={invite} invite={invite} createSocket={createSocket} />;
}

function SessionPage({ invite, createSocket }: Props & { invite: string }) {
  const me = useMe();
  const meKnown = me.status !== "loading";
  // Signed in: the account is the participant, so there is no name to ask for.
  const signedIn = me.status === "ready" && me.me.signed_in;
  const [page, setPage] = useState<PageState>({ kind: "loading" });
  const [name, setName] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [reactivateError, setReactivateError] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);
  const [staleChat, setStaleChat] = useState<ChatMessage[]>([]);
  const [state, dispatch] = useReducer(playgroundReducer, initialPlaygroundState);
  const [announcements, announce] = useAnnouncements();
  const socketRef = useRef<PlaygroundSocket | null>(null);
  // State as well as the ref, so useChat subscribes before the welcome (and its history) arrives.
  const [socket, setSocket] = useState<PlaygroundSocket | null>(null);
  const chat = useChat({ invite, provider: socket, stale: false });
  const autoJoined = useRef(false);
  /** The session's latest link and the name last joined under, to join again with. */
  const latest = useRef<{ invite: string; name: string | null }>({ invite, name: null });

  const load = useCallback(async () => {
    const res = await getSession(invite).catch(() => null);
    if (res === null) setPage({ kind: "error" });
    else if (!isPlaygroundError(res)) setPage({ kind: res.stale ? "stale" : "ready", info: res });
    else if (res.error === "session_deleted") {
      setPage({ kind: "ended", ending: "deleted", text: "" });
    } else setPage({ kind: res.error === "not_found" ? "not_found" : "error" });
  }, [invite]);

  useEffect(() => {
    void load();
  }, [load]);

  const stale = page.kind === "stale";
  useEffect(() => {
    if (!stale) return;
    let current = true;
    getChat(invite, storedIdentity(invite)?.rejoin_token).then(
      (history) => {
        if (current && !isPlaygroundError(history)) setStaleChat(history.messages);
      },
      () => {},
    );
    return () => {
      current = false;
    };
  }, [stale, invite]);

  useEffect(() => () => socketRef.current?.destroy(), []);

  const connect = useCallback(
    (joinName: string | null) => {
      const next = new PlaygroundSocket({
        invite: latest.current.invite,
        name: joinName,
        createSocket,
      });
      latest.current.name = joinName;
      socketRef.current = next;
      setSocket(next);
      setRetrying(false);
      for (const type of STATE_EVENTS) {
        next.on(type, (msg: PlaygroundEvents[typeof type]) => dispatch(msg));
      }
      let deletedBy: "host" | "admin" | null = null;
      next.on("session_deleted", ({ by }) => {
        deletedBy = by;
      });
      next.on("closed", ({ error }) => {
        latest.current.invite = next.invite;
        if (error === "disconnected") {
          setRetrying(true);
          dispatch({ type: "connection_lost" });
          return;
        }
        socketRef.current = null;
        setSocket(null);
        dispatch({ type: "reset" });
        if (error === "not_found") setPage({ kind: "not_found" });
        else if (error === "invalid_name") {
          setName((current) => current || (joinName ?? ""));
          setNameError("That name was refused by the server.");
        } else if (error === "stale") {
          setPage({ kind: "loading" });
          announce(STALE_TEXT);
          void load();
        } else {
          const { title, text: usual } = ENDINGS[error];
          const text = error === "deleted" && deletedBy ? DELETED_BY[deletedBy] : usual;
          setPage({ kind: "ended", ending: error, text });
          announce(`${title}. ${text}`.trim());
        }
      });
    },
    [createSocket, load, announce],
  );

  // Someone who was here before rejoins as themselves, without the prompt; a signed-in user
  // always joins as their account.
  const ready = page.kind === "ready";
  useEffect(() => {
    if (!ready || !meKnown || autoJoined.current || socketRef.current) return;
    autoJoined.current = true;
    const stored = storedIdentity(invite);
    if (signedIn) connect(null);
    else if (stored) connect(stored.name);
  }, [ready, meKnown, signedIn, invite, connect]);

  function join(e: FormEvent) {
    e.preventDefault();
    const trimmed = name.trim();
    const problem = signedIn ? null : nameProblem(trimmed);
    setNameError(problem);
    if (!problem) connect(signedIn ? null : trimmed);
  }

  async function reactivate() {
    setReactivateError(null);
    const res = await reactivateSession(invite).catch(() => null);
    // not_stale: it isn't stale any more, which is what reactivating was for.
    if (res === null || (isPlaygroundError(res) && res.error !== "not_stale")) {
      setReactivateError("Could not reactivate this session.");
      return;
    }
    setStaleChat([]);
    autoJoined.current = false;
    announce("Session reactivated.");
    await load();
  }

  const removeMessage = useCallback(async (id: number) => {
    const res = await removeChatMessage(latest.current.invite, id);
    if (isPlaygroundError(res) && res.error !== "not_found") throw new Error(res.error);
    // Live sessions also get `chat_removed` over the socket.
    setStaleChat((messages) => messages.filter((m) => m.id !== id));
  }, []);

  let content: ReactNode;
  if (page.kind === "not_found") content = <NotFound message="Session not found" />;
  else if (page.kind === "ended") {
    const { icon, title, again } = ENDINGS[page.ending];
    content = (
      <Plain>
        <EmptyState
          icon={icon}
          title={title}
          action={
            again ? (
              <Button
                variant="primary"
                onClick={() => {
                  setPage({ kind: "loading" });
                  connect(latest.current.name);
                }}
              >
                {again}
              </Button>
            ) : (
              <Link className={styles.homeLink} to="/">
                Back to home
              </Link>
            )
          }
        >
          {page.text}
        </EmptyState>
      </Plain>
    );
  } else if (socket && state.you) {
    // A message sent while offline would be neither sent nor refused.
    const offline = () => Promise.reject(new Error("disconnected"));
    content = (
      <LiveSession
        state={state}
        socket={socket}
        dispatch={dispatch}
        announce={announce}
        chat={{
          messages: chat.messages,
          readOnly: false,
          send: state.online ? chat.send : offline,
          canRemove: chat.canRemove,
          remove: removeMessage,
          gifs: { invite, provider: socket, sendGif: state.online ? chat.sendGif : offline },
        }}
      />
    );
  } else if (page.kind === "stale") {
    content = (
      <StaleSession
        title={page.info.title}
        banner={
          <Banner
            tone="warning"
            quiet
            actions={
              page.info.can_reactivate && (
                <Button variant="bordered" onClick={() => void reactivate()}>
                  Reactivate
                </Button>
              )
            }
          >
            {STALE_TEXT}
            {reactivateError && (
              <InlineMessage id="reactivate-error">{reactivateError}</InlineMessage>
            )}
          </Banner>
        }
        chat={{
          messages: staleChat,
          readOnly: true,
          send: () => Promise.resolve<SendResult>("session_stale"),
          canRemove: chat.canRemove,
          remove: removeMessage,
        }}
      />
    );
  } else if (page.kind === "error") {
    content = (
      <Plain>
        <EmptyState icon="exclamation" title="Could not load this session">
          <span role="alert">Could not load this session.</span>
        </EmptyState>
      </Plain>
    );
  } else if (page.kind === "loading" || !meKnown || socket) {
    content = (
      <Plain>
        <p className={styles.loading} role="status">
          {socket && retrying ? "Could not connect. Trying again…" : "Loading…"}
        </p>
      </Plain>
    );
  } else {
    content = (
      <Plain>
        <div className={styles.joinCard}>
          <h1 className={styles.joinTitle}>Join this playground</h1>
          <p className={styles.joinSubtitle}>
            {page.info.title}, hosted by {page.info.host_name}
          </p>
          <form className={styles.joinForm} onSubmit={join}>
            {!signedIn && (
              <TextField
                label="Your name"
                value={name}
                onChange={setName}
                invalid={nameError !== null}
                describedBy={nameError ? "join-name-error" : undefined}
              />
            )}
            {nameError && <InlineMessage id="join-name-error">{nameError}</InlineMessage>}
            <div className={styles.joinActions}>
              <Button variant="primary" type="submit">
                Join
              </Button>
            </div>
          </form>
        </div>
      </Plain>
    );
  }

  return (
    <>
      {content}
      <div
        role="log"
        aria-live="polite"
        aria-label="Announcements"
        className={styles.announcements}
      >
        {announcements.map(({ id, text }) => (
          <p key={id}>{text}</p>
        ))}
      </div>
    </>
  );
}

/** The window around everything that is not a session. */
function Plain({ children }: { children: ReactNode }) {
  return <Window toolbar={<AppHeader label="Playground session" />}>{children}</Window>;
}

interface LiveSessionProps {
  state: PlaygroundState;
  socket: PlaygroundSocket;
  dispatch(action: PlaygroundAction): void;
  announce(text: string): void;
  chat: ChatPaneProps;
}

/** A joined session, also while its connection is down. */
function LiveSession({ state, socket, dispatch, announce, chat }: LiveSessionProps) {
  const youId = state.you?.participant_id ?? "";
  const rootRef = useRef<HTMLDivElement>(null);
  const gridRef = useRef<TerminalGridHandle>(null);
  const browserRef = useRef<PinnablePanelHandle>(null);
  const peopleRef = useRef<PinnablePanelHandle>(null);
  const chatRef = useRef<PinnablePanelHandle>(null);
  const dock = useChatDock(chatRef);
  const [narrow] = useState(startsNarrow);
  const [peoplePinned, setPeoplePinned] = usePinned("people", !narrow);
  const [browserPinned, setBrowserPinned] = usePinned("playgroundBrowser", !narrow);
  const listSize = usePanelSize("playgroundBrowser", BROWSER_HEIGHT_PX);
  const pageSize = usePanelSize(
    "playgroundPage",
    Math.max(BROWSER_HEIGHT_PX, Math.round(window.innerHeight * PAGE_HEIGHT_FRACTION)),
  );
  const [browserHeight, setBrowserHeight] =
    Object.keys(state.views).length > 0 ? pageSize : listSize;

  const step = usePanelKeys([
    {
      has: (focused) =>
        rootRef.current?.querySelector("[data-terminals]")?.contains(focused) ?? false,
      focus: (direction) => gridRef.current?.focus(direction === "next" ? "start" : "end"),
    },
    panelAt(
      rootRef,
      "[data-browser]",
      [],
      browserPinned ? undefined : () => browserRef.current?.peek(),
    ),
    panelAt(
      rootRef,
      'section[aria-label="Participants"]',
      [],
      peoplePinned ? undefined : () => peopleRef.current?.peek(),
    ),
    panelAt(
      rootRef,
      CHAT_PANEL,
      CHAT_TARGETS,
      dock.pin.pinned ? undefined : () => chatRef.current?.peek(),
    ),
    panelAt(rootRef, "header", HEADER_TARGETS),
  ]);

  const subscribe = useCallback(
    (n: number, listener: (frame: TerminalFrame) => void) => socket.onTerminal(n, listener),
    [socket],
  );

  const [link, setLink] = useState(() => machineLink(state, null));
  const nextLink = machineLink(state, link);
  if (nextLink !== link) setLink(nextLink);
  useChange(state.online, (online) =>
    announce(online ? "Reconnected to the session." : OFFLINE_TEXT),
  );
  useChange(link, (now) => announce(LINK_TEXT[now]));
  useChange(state.inviteId, () => announce("The invite link was replaced."));
  // A refusal repeated while it is still on show says nothing new.
  const refusal = refusalText(state);
  useChange(refusal, (text) => text && announce(text));
  const [notice, setNotice] = useState<Notice | null>(null);
  const showNotice = (next: Notice | null) => {
    setNotice(next);
    if (next && !next.silent) announce(next.text);
  };

  return (
    <div ref={rootRef} className={styles.root}>
      <Window
        toolbar={
          <AppHeader
            label="Playground session"
            // Many controls: below the wide layout the search is an icon, so the title has room.
            stackNarrow
            actions={
              <>
                <MachineControls state={state} session={socket} onNotice={showNotice} />
                <CopyInviteButton link={inviteLink(state.inviteId ?? socket.invite)} />
              </>
            }
          >
            <h1 className={styles.title}>Docker playground</h1>
          </AppHeader>
        }
        banner={
          <>
            {!state.online ? (
              <Banner tone="warning" quiet>
                {OFFLINE_TEXT}
              </Banner>
            ) : (
              link !== "up" && (
                <Banner tone={link === "lost" ? "warning" : "info"} quiet>
                  {LINK_TEXT[link]}
                </Banner>
              )
            )}
            {refusal && (
              <Banner
                tone="warning"
                quiet
                actions={
                  <Button size="xs" onClick={() => dispatch({ type: "error_dismissed" })}>
                    Dismiss
                  </Button>
                }
              >
                {refusal}
              </Banner>
            )}
            {notice && (
              <Banner
                tone={notice.tone}
                quiet
                actions={
                  <Button size="xs" onClick={() => setNotice(null)}>
                    Dismiss
                  </Button>
                }
              >
                {notice.text}
              </Banner>
            )}
          </>
        }
        bottomPanel={
          <PinnablePanel
            ref={browserRef}
            title="Browser view"
            icon="bottomPanel"
            edge="bottom"
            size={`${browserHeight}px`}
            onResize={setBrowserHeight}
            minSize={96}
            keepFree={240}
            region
            pinned={browserPinned}
            onPinnedChange={setBrowserPinned}
          >
            <section
              data-browser
              aria-label="Ports and pages"
              // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard.
              tabIndex={0}
              className={styles.browser}
            >
              <BrowserPanel
                youId={youId}
                canUse={isTypist(state)}
                connected={state.connected}
                machine={state.machine}
                ports={state.ports}
                participants={state.participants}
                pages={state.pages}
                views={state.views}
                onOpen={(port, path) => socket.openPage(port, path)}
                onPath={(port, path) => socket.pagePath(port, path)}
                onClose={(port) => socket.closePage(port)}
              />
            </section>
          </PinnablePanel>
        }
        inspector={
          <ChatColumn
            chat={{ ...chat, visible: dock.pin.pinned }}
            {...dock}
            top={{
              title: "Participants",
              icon: "people",
              minHeight: PEOPLE_MIN_PX,
              pinned: peoplePinned,
              onPinnedChange: setPeoplePinned,
              handle: peopleRef,
              children: (
                <section
                  aria-label="Participants"
                  // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard.
                  tabIndex={0}
                  className={styles.people}
                  data-fit-content=""
                >
                  <ParticipantsPanel
                    participants={state.participants}
                    youId={youId}
                    roleChange={state.roleChange}
                    send={(request) => socket.send(request)}
                    announce={announce}
                  />
                </section>
              ),
            }}
          />
        }
      >
        <div data-terminals className={styles.terminals}>
          <TerminalGrid
            ref={gridRef}
            youId={youId}
            isTypist={isTypist(state)}
            canType={canType(state)}
            terminals={state.terminals}
            participants={state.participants}
            typing={state.typing}
            error={state.error}
            subscribe={subscribe}
            onOpen={() => socket.openTerminal()}
            onClose={(n) => socket.closeTerminal(n)}
            onRename={(n, name) => socket.renameTerminal(n, name)}
            onInput={(n, data) => socket.input(n, data)}
            onResize={(n, cols, rows) => socket.resize(n, cols, rows)}
            onLeave={step}
            announce={announce}
          />
        </div>
      </Window>
    </div>
  );
}

/** Calls `onChange` when `value` is another than at the last render, not for the first. */
function useChange<T>(value: T, onChange: (value: T) => void) {
  const before = useRef(value);
  const latest = useRef(onChange);
  latest.current = onChange;
  useEffect(() => {
    if (before.current === value) return;
    before.current = value;
    latest.current(value);
  }, [value]);
}

const inviteLink = (invite: string) =>
  new URL(`${BASE}playground/s/${encodeURIComponent(invite)}`, window.location.origin).toString();

/** A stale session: its chat, read-only, and nothing of the machine (FR-12, FR-24). */
function StaleSession({
  title,
  banner,
  chat,
}: {
  title: string;
  banner: ReactNode;
  chat: ChatPaneProps;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const chatRef = useRef<PinnablePanelHandle>(null);
  const dock = useChatDock(chatRef);
  usePanelKeys([
    panelAt(
      rootRef,
      CHAT_PANEL,
      CHAT_TARGETS,
      dock.pin.pinned ? undefined : () => chatRef.current?.peek(),
    ),
    panelAt(rootRef, "header", HEADER_TARGETS),
  ]);
  return (
    <div ref={rootRef} className={styles.root}>
      <Window
        toolbar={<AppHeader label="Playground session" />}
        banner={banner}
        inspector={<ChatColumn chat={{ ...chat, visible: dock.pin.pinned }} {...dock} />}
      >
        <EmptyState icon="bottomPanel" title={title}>
          Its terminals are closed.
        </EmptyState>
      </Window>
    </div>
  );
}
