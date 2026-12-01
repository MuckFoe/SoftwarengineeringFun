// What one participant sees of a playground session (spec 023). Terminal bytes are not part of
// it: they go from the socket straight to the terminal that shows them.
import type {
  MachineStatus,
  OpenPage,
  PlaygroundErrorMessage,
  PlaygroundParticipant,
  PlaygroundServerMessage,
  PublishedPort,
  Role,
  RoleMessage,
  TerminalInfo,
} from "./playgroundTypes";

export interface TerminalState extends TerminalInfo {
  /** The size its last resizer gave it; null until the server says. */
  size: { cols: number; rows: number } | null;
  /**
   * Why it closed: the server's reason, or `disconnected` / `link_lost` when only the machine's
   * state said so. Null while open, or when it closed before this participant joined.
   */
  closedReason: string | null;
}

/** Who is typing in which terminal right now (FR-10). */
export interface TypingMark {
  n: number;
  participant_id: string;
}

export interface PlaygroundState {
  you: { participant_id: string; name: string; role: Role } | null;
  host: { name: string } | null;
  /** The current invite link's id (FR-4). */
  inviteId: string | null;
  /** Whether this browser's connection to the session is up. */
  online: boolean;
  /** Whether an admin connected this session to the machine. */
  connected: boolean;
  machine: MachineStatus;
  participants: PlaygroundParticipant[];
  /** Ordered by number, each number once. */
  terminals: TerminalState[];
  typing: TypingMark[];
  ports: PublishedPort[];
  /** Everyone's open pages, as display text. */
  pages: OpenPage[];
  /** This participant's own copies of pages (FR-14): port to address. */
  views: Record<number, string>;
  /** The last role message exactly as received: a new object is a new announcement. */
  roleChange: RoleMessage | null;
  /** The last refusal, chat's own ones aside. */
  error: PlaygroundErrorMessage | null;
  deletedBy: "host" | "admin" | null;
}

/** Local actions. `typing_expired` comes from the socket's event of that name. */
export type PlaygroundLocalAction =
  | { type: "connection_lost" }
  | { type: "typing_expired"; n: number; participant_id: string }
  | { type: "error_dismissed" }
  | { type: "reset" };

export type PlaygroundAction = PlaygroundServerMessage | PlaygroundLocalAction;

export const initialPlaygroundState: PlaygroundState = {
  you: null,
  host: null,
  inviteId: null,
  online: false,
  connected: false,
  machine: "down",
  participants: [],
  terminals: [],
  typing: [],
  ports: [],
  pages: [],
  views: {},
  roleChange: null,
  error: null,
  deletedBy: null,
};

export const isAdmin = (state: PlaygroundState) => state.you?.role === "admin";

/** Has the permission to type; admins always do (FR-3). */
export const isTypist = (state: PlaygroundState) => isAdmin(state) || state.you?.role === "typist";

/** Has the permission, and there is a machine to type to. */
export const canType = (state: PlaygroundState) =>
  isTypist(state) && state.online && state.connected && state.machine === "up";

/** The state with `you` in `role`; a watcher keeps no page and no typing mark (FR-4, FR-15). */
function withOwnRole(state: PlaygroundState, role: Role): PlaygroundState {
  const you = state.you;
  if (you === null || you.role === role) return state;
  return {
    ...state,
    you: { ...you, role },
    views: role === "watcher" ? {} : state.views,
  };
}

/** The views of pages the server lists as this participant's. It sends `page_ready` before the
 * list that has the page, so one that isn't listed is over. */
function listedViews(
  views: Record<number, string>,
  pages: OpenPage[],
  participantId: string | undefined,
): Record<number, string> {
  return Object.fromEntries(
    Object.entries(views).filter(([port]) =>
      pages.some((p) => p.participant_id === participantId && p.port === Number(port)),
    ),
  );
}

function changeTerminal(
  state: PlaygroundState,
  n: number,
  change: Partial<TerminalState>,
): PlaygroundState {
  return {
    ...state,
    terminals: state.terminals.map((t) => (t.n === n ? { ...t, ...change } : t)),
  };
}

function mergeTerminals(before: TerminalState[], now: TerminalInfo[]): TerminalState[] {
  return now
    .map(({ n, name, open }) => {
      const known = before.find((t) => t.n === n);
      return {
        n,
        name,
        open,
        size: known?.size ?? null,
        closedReason: open ? null : (known?.closedReason ?? null),
      };
    })
    .sort((a, b) => a.n - b.n);
}

/** Pure: folds one server message or local action into the state. */
export function playgroundReducer(
  state: PlaygroundState,
  action: PlaygroundAction,
): PlaygroundState {
  switch (action.type) {
    case "welcome": {
      const { participant_id, name, role } = action.you;
      return {
        ...state,
        you: { participant_id, name, role },
        host: action.host,
        inviteId: action.invite_id,
        online: true,
        connected: action.connected,
        machine: action.machine,
        participants: action.participants,
        terminals: mergeTerminals(state.terminals, action.terminals),
        typing: [],
        ports: action.ports,
        pages: action.pages,
        // A page that is still open is on its way again with `page_ready`: kept meanwhile, so
        // that its frame isn't loaded anew after a short interruption.
        views:
          action.connected && role !== "watcher" && participant_id === state.you?.participant_id
            ? listedViews(state.views, action.pages, participant_id)
            : {},
        error: null,
        deletedBy: null,
      };
    }
    case "presence": {
      const present = new Map(action.participants.map((p) => [p.id, p]));
      const own = state.you && present.get(state.you.participant_id);
      const next = {
        ...state,
        participants: action.participants,
        typing: state.typing.filter((t) => present.has(t.participant_id)),
      };
      return own ? withOwnRole(next, own.role) : next;
    }
    case "role": {
      const { participant_id, role } = action;
      const next = {
        ...state,
        participants: state.participants.map((p) => (p.id === participant_id ? { ...p, role } : p)),
        typing:
          role === "watcher"
            ? state.typing.filter((t) => t.participant_id !== participant_id)
            : state.typing,
        roleChange: action,
      };
      return state.you?.participant_id === participant_id ? withOwnRole(next, role) : next;
    }
    case "machine": {
      const next = { ...state, machine: action.machine, connected: action.connected };
      if (action.connected && action.machine === "up") return next;
      const reason = action.connected ? "link_lost" : "disconnected";
      return {
        ...next,
        terminals: state.terminals.map((t) =>
          t.open ? { ...t, open: false, closedReason: reason } : t,
        ),
        typing: [],
        // After a lost link the server says what is left; a disconnect leaves nothing (FR-19).
        ...(action.connected ? {} : { ports: [], pages: [], views: {} }),
      };
    }
    case "terminal_opened": {
      const opened = { n: action.n, name: action.name, open: true, size: null, closedReason: null };
      return {
        ...state,
        terminals: [...state.terminals.filter((t) => t.n !== action.n), opened].sort(
          (a, b) => a.n - b.n,
        ),
      };
    }
    case "terminal_closed":
      return {
        ...changeTerminal(state, action.n, { open: false, closedReason: action.reason }),
        typing: state.typing.filter((t) => t.n !== action.n),
      };
    case "terminal_renamed":
      return changeTerminal(state, action.n, { name: action.name });
    case "size":
      return changeTerminal(state, action.n, {
        size: { cols: action.cols, rows: action.rows },
      });
    case "typing": {
      const { n, participant_id } = action;
      if (state.typing.some((t) => t.n === n && t.participant_id === participant_id)) return state;
      return { ...state, typing: [...state.typing, { n, participant_id }] };
    }
    case "typing_expired":
      return {
        ...state,
        typing: state.typing.filter(
          (t) => t.n !== action.n || t.participant_id !== action.participant_id,
        ),
      };
    case "ports":
      return { ...state, ports: action.ports };
    case "pages":
      return {
        ...state,
        pages: action.pages,
        views: listedViews(state.views, action.pages, state.you?.participant_id),
      };
    case "page_ready":
      return { ...state, views: { ...state.views, [action.port]: action.view_url } };
    case "page_revoked": {
      const { [action.port]: _, ...views } = state.views;
      return { ...state, views };
    }
    case "invite_replaced":
      return { ...state, inviteId: action.invite_id };
    case "session_deleted":
      return { ...state, deletedBy: action.by };
    case "error":
      // Refusals of one chat message or GIF search belong to the chat hooks.
      if (action.client_id !== undefined || action.request_id !== undefined) return state;
      return { ...state, error: action };
    case "connection_lost":
      return { ...state, online: false, typing: [] };
    case "error_dismissed":
      return { ...state, error: null };
    case "reset":
      return initialPlaygroundState;
    case "chat_message":
    case "chat_removed":
    case "gif_results":
      return state;
  }
}
