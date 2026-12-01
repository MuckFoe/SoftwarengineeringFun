// Spec 023 wire contract (plan.md "Contracts"): REST bodies, WebSocket messages and the
// binary frames that carry terminal bytes.
import type {
  ChatErrorCode,
  ChatMessage,
  ChatMessageFrame,
  ChatRemovedMessage,
  ChatSendGifMessage,
  ChatSendMessage,
  GifErrorCode,
  GifResultsMessage,
  GifSearchMessage,
} from "../api/types";

export type { ChatHistory } from "../api/types";

// --- Limits (checked by the server) ----------------------------------------------------

export const MAX_TERMINALS = 4;
export const MAX_INPUT_BYTES = 64 * 1024;
export const MIN_COLS = 20;
export const MAX_COLS = 300;
export const MIN_ROWS = 5;
export const MAX_ROWS = 100;

// --- Shared shapes ---------------------------------------------------------------------

export type MachineStatus = "down" | "connecting" | "up";

export type Role = "admin" | "typist" | "watcher";

/** What holds the one machine: a playground session, or a presentation session (FR-6, 024). */
export interface MachineOwner {
  kind: "playground" | "presentation";
  title: string;
  invite_id: string;
  /** Every playground session has the same title; these tell them apart. */
  host_name: string | null;
  last_active_at: string | null;
}

export interface PlaygroundParticipant {
  id: string;
  name: string;
  color: number;
  signed_in: boolean;
  role: Role;
}

export interface TerminalInfo {
  /** 1 to MAX_TERMINALS. */
  n: number;
  name: string;
  open: boolean;
}

/** A page a typist has open, shown to everyone as display text (FR-14). */
export interface OpenPage {
  participant_id: string;
  port: number;
  path: string;
}

export interface PublishedPort {
  port: number;
  container: string;
}

// --- REST ------------------------------------------------------------------------------

/** GET /api/playground/status (admin). */
export interface PlaygroundStatus {
  configured: boolean;
  machine: MachineStatus;
  owner: MachineOwner | null;
}

/** POST /api/playground/sessions (201) and POST .../invite (200). */
export interface PlaygroundInvite {
  invite_id: string;
}

/** One row of GET /api/playground/sessions (admin). */
export interface PlaygroundSessionSummary {
  invite_id: string;
  title: string;
  host_name: string;
  /** ISO-8601 UTC. */
  last_active_at: string;
  live: boolean;
  participants: number;
  stale: boolean;
  connected: boolean;
}

/** GET /api/playground/sessions/{invite}. */
export interface PlaygroundSessionState {
  title: string;
  host_name: string;
  stale: boolean;
  can_reactivate: boolean;
  connected: boolean;
}

/** POST .../reset: what could not be removed (FR-18). */
export interface ResetResult {
  left: { containers: number; images: number; volumes: number; networks: number };
}

export type PlaygroundEventKind =
  | "session_created"
  | "session_deleted"
  | "connected"
  | "disconnected"
  | "typing_allowed"
  | "typing_withdrawn"
  | "typing_lapsed"
  | "participant_removed"
  | "invite_replaced"
  | "terminal_opened"
  | "terminal_closed"
  | "reset";

/** One row of GET /api/playground/events (admin). */
export interface PlaygroundEvent {
  id: number;
  /** ISO-8601 UTC. */
  at: string;
  actor_name: string;
  kind: PlaygroundEventKind;
  /** Names and numbers only, never terminal text (FR-21). */
  detail: Record<string, unknown>;
  session_id: string;
  /** Of the session, deleted or not; null when its start was not recorded. */
  session_host: string | null;
  session_started_at: string | null;
}

export type PlaygroundErrorCode =
  | "machine_busy"
  | "session_stale"
  | "not_connected"
  | "not_stale"
  | "not_configured"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "session_deleted"
  | "http";

/** Every non-2xx answer, resolved rather than thrown. */
export type PlaygroundError =
  | { error: "machine_busy"; owner: MachineOwner | null }
  | { error: Exclude<PlaygroundErrorCode, "machine_busy"> };

// --- WebSocket: server → client, text --------------------------------------------------

/** Close code after an admin removed this participant (FR-4); the others are in WS_CLOSE. */
export const WS_CLOSE_REMOVED = 4412;

export type PlaygroundWsErrorCode =
  | "forbidden"
  | "terminal_limit"
  | "not_connected"
  | "port_not_published"
  | "invalid"
  | ChatErrorCode
  | GifErrorCode;

export interface PlaygroundWelcomeMessage {
  type: "welcome";
  you: { participant_id: string; rejoin_token: string; name: string; role: Role };
  host: { name: string };
  participants: PlaygroundParticipant[];
  connected: boolean;
  machine: MachineStatus;
  terminals: TerminalInfo[];
  pages: OpenPage[];
  ports: PublishedPort[];
  chat: ChatMessage[];
  invite_id: string;
}

export interface PlaygroundPresenceMessage {
  type: "presence";
  participants: PlaygroundParticipant[];
}

export interface RoleMessage {
  type: "role";
  participant_id: string;
  role: Role;
  reason: "allowed" | "withdrawn" | "lapsed";
}

export interface MachineMessage {
  type: "machine";
  machine: MachineStatus;
  connected: boolean;
}

export interface TerminalOpenedMessage {
  type: "terminal_opened";
  n: number;
  name: string;
}

export interface TerminalClosedMessage {
  type: "terminal_closed";
  n: number;
  reason: string;
}

export interface TerminalRenamedMessage {
  type: "terminal_renamed";
  n: number;
  name: string;
}

export interface TerminalSizeMessage {
  type: "size";
  n: number;
  cols: number;
  rows: number;
}

/** Who is typing in terminal `n`, at most once a second (FR-10). */
export interface TypingMessage {
  type: "typing";
  n: number;
  participant_id: string;
}

export interface PortsMessage {
  type: "ports";
  ports: PublishedPort[];
}

export interface PagesMessage {
  type: "pages";
  pages: OpenPage[];
}

/** To the requester only: where their own copy of the page is served. */
export interface PageReadyMessage {
  type: "page_ready";
  port: number;
  view_url: string;
}

export interface PageRevokedMessage {
  type: "page_revoked";
  port: number;
}

export interface InviteReplacedMessage {
  type: "invite_replaced";
  invite_id: string;
}

export interface SessionDeletedMessage {
  type: "session_deleted";
  by: "host" | "admin";
}

/** Refusals, to the sender only. Chat/GIF refusals carry the 002/007 extra fields. */
export interface PlaygroundErrorMessage {
  type: "error";
  code: PlaygroundWsErrorCode;
  client_id?: string;
  limit?: number;
  request_id?: string;
  retry_after?: number;
}

export type PlaygroundServerMessage =
  | PlaygroundWelcomeMessage
  | PlaygroundPresenceMessage
  | RoleMessage
  | MachineMessage
  | TerminalOpenedMessage
  | TerminalClosedMessage
  | TerminalRenamedMessage
  | TerminalSizeMessage
  | TypingMessage
  | PortsMessage
  | PagesMessage
  | PageReadyMessage
  | PageRevokedMessage
  | InviteReplacedMessage
  | SessionDeletedMessage
  | PlaygroundErrorMessage
  | ChatMessageFrame
  | ChatRemovedMessage
  | GifResultsMessage;

// --- WebSocket: server → client, binary ------------------------------------------------

export interface TerminalFrame {
  /** `snapshot` replaces what the terminal shows, `output` is appended. */
  kind: "output" | "snapshot";
  n: number;
  data: Uint8Array;
}

const FRAME_KINDS = ["output", "snapshot"] as const;

/** Byte 0 = kind, byte 1 = terminal number, rest = raw bytes; null for anything else. */
export function decodeTerminalFrame(frame: ArrayBuffer): TerminalFrame | null {
  const bytes = new Uint8Array(frame);
  const [kindByte, n] = bytes;
  if (kindByte === undefined || n === undefined) return null;
  const kind = FRAME_KINDS[kindByte];
  if (kind === undefined || n < 1 || n > MAX_TERMINALS) return null;
  return { kind, n, data: bytes.subarray(2) };
}

// --- WebSocket: client → server --------------------------------------------------------

/** Typists and admins. */
export type TypistRequest =
  | { type: "open_terminal" }
  | { type: "close_terminal"; n: number }
  | { type: "rename_terminal"; n: number; name: string }
  | { type: "input"; n: number; data: string }
  | { type: "resize"; n: number; cols: number; rows: number }
  | { type: "open_page"; port: number; path: string }
  | { type: "page_path"; port: number; path: string }
  | { type: "close_page"; port: number };

/** Admins only. */
export type AdminRequest =
  | { type: "allow"; participant_id: string }
  | { type: "withdraw"; participant_id: string }
  | { type: "remove"; participant_id: string };

export type PlaygroundClientMessage =
  | TypistRequest
  | AdminRequest
  | ChatSendMessage
  | ChatSendGifMessage
  | GifSearchMessage;
