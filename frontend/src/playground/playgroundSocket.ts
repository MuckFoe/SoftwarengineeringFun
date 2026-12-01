// Client side of the playground-session WebSocket (spec 023 plan, Contracts — WebSocket).
// Pattern of present/presentSocket.ts, plus reconnection, and binary frames for terminal bytes.

import { WS_CLOSE } from "../api/types";
import { apiPath } from "../base";
import type { GifSearchEvents, GifSearchTransport } from "../chat/gifs/useGifSearch";
import type { ChatEvents, GifChatTransport } from "../chat/useChat";
import {
  decodeTerminalFrame,
  MAX_INPUT_BYTES,
  type PlaygroundClientMessage,
  type PlaygroundServerMessage,
  type TerminalFrame,
  WS_CLOSE_REMOVED,
} from "./playgroundTypes";

/** The subset of WebSocket the client uses, so tests can inject a fake socket. */
export interface SocketLike {
  binaryType: BinaryType;
  onopen: ((ev: Event) => void) | null;
  onmessage: ((ev: MessageEvent) => void) | null;
  onclose: ((ev: CloseEvent) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

export type SocketFactory = (url: string) => SocketLike;

/** Why the connection ended. After `disconnected` the socket reconnects; the rest are final. */
export type PlaygroundCloseError =
  | "not_found"
  | "full"
  | "stale"
  | "deleted"
  | "removed"
  | "invalid_name"
  | "replaced"
  | "disconnected";

export interface PlaygroundClosedEvent {
  code: number;
  error: PlaygroundCloseError;
}

/** Close code for a deleted session. */
export const WS_CLOSE_DELETED = 4411;

const CLOSE_ERRORS: Record<number, PlaygroundCloseError> = {
  [WS_CLOSE.notFound]: "not_found",
  [WS_CLOSE.full]: "full",
  [WS_CLOSE.stale]: "stale",
  [WS_CLOSE.invalidName]: "invalid_name",
  [WS_CLOSE.replaced]: "replaced",
  [WS_CLOSE_DELETED]: "deleted",
  [WS_CLOSE_REMOVED]: "removed",
};

/** A typing mark lasts this long; the server repeats it at most once a second (FR-10). */
export const TYPING_MS = 2000;

const BACKOFF_MS = [500, 1000, 2000, 5000, 10000];

/** Bytes kept for a terminal nobody shows yet: the server's own buffer size. */
const MAX_HELD_BYTES = 256 * 1024;

/** A UTF-16 unit takes at most three bytes of UTF-8. */
const INPUT_CHUNK = Math.floor(MAX_INPUT_BYTES / 3);

/**
 * Server messages by type, plus `closed` (each time the connection ends, the final time or not)
 * and `typing_expired`, both local.
 */
export type PlaygroundEvents = {
  [K in PlaygroundServerMessage["type"]]: Extract<PlaygroundServerMessage, { type: K }>;
} & {
  closed: PlaygroundClosedEvent;
  typing_expired: { type: "typing_expired"; n: number; participant_id: string };
};

/** Who this browser is in a session: kept so a reload or reconnect rejoins as the same one. */
export interface StoredIdentity {
  name: string;
  rejoin_token: string;
}

const storageKey = (invite: string) => `playground:${invite}`;

/** The identity stored for `invite`, or null if there is none (or it is unreadable). */
export function storedIdentity(invite: string): StoredIdentity | null {
  try {
    const raw = localStorage.getItem(storageKey(invite));
    if (raw === null) return null;
    const value = JSON.parse(raw) as Partial<StoredIdentity> | null;
    if (typeof value?.name !== "string" || typeof value.rejoin_token !== "string") return null;
    return { name: value.name, rejoin_token: value.rejoin_token };
  } catch {
    return null;
  }
}

function storeIdentity(invite: string, identity: StoredIdentity) {
  try {
    localStorage.setItem(storageKey(invite), JSON.stringify(identity));
  } catch {
    // Storage full or blocked: the session still works, a reload just can't rejoin it.
  }
}

/** `name` is null for a signed-in user: the server names them after their account. */
export function playgroundWsUrl(
  invite: string,
  name: string | null,
  rejoin: string | null,
  loc: Location = window.location,
) {
  const proto = loc.protocol === "https:" ? "wss:" : "ws:";
  const path = apiPath(`/playground/sessions/${encodeURIComponent(invite)}/ws`);
  const params = [
    ...(name === null ? [] : [`name=${encodeURIComponent(name)}`]),
    ...(rejoin ? [`rejoin=${encodeURIComponent(rejoin)}`] : []),
  ];
  return `${proto}//${loc.host}${path}${params.length ? `?${params.join("&")}` : ""}`;
}

export interface PlaygroundSocketOptions {
  invite: string;
  /** Null when signed in: the account is the identity (spec 012 FR-1). */
  name: string | null;
  /** Rejoin token; defaults to the one stored for `invite`. */
  rejoin?: string | null;
  createSocket?: SocketFactory;
}

type Handler = (payload: never) => void;
type FrameListener = (frame: TerminalFrame) => void;

export class PlaygroundSocket implements GifChatTransport, GifSearchTransport {
  private socket: SocketLike | null = null;
  private readonly handlers = new Map<keyof PlaygroundEvents, Set<Handler>>();
  private readonly frameListeners = new Map<number, Set<FrameListener>>();
  private readonly held = new Map<number, TerminalFrame[]>();
  private readonly typingTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private readonly name: string | null;
  private readonly createSocket: SocketFactory;
  private currentInvite: string;
  private token: string | null;
  private identity: StoredIdentity | null = null;
  private open = false;
  private destroyed = false;
  private attempts = 0;
  private retry: ReturnType<typeof setTimeout> | undefined;

  constructor({
    invite,
    name,
    rejoin = storedIdentity(invite)?.rejoin_token ?? null,
    createSocket = (url) => new WebSocket(url),
  }: PlaygroundSocketOptions) {
    this.currentInvite = invite;
    this.name = name;
    this.token = rejoin;
    this.createSocket = createSocket;
    this.connect();
  }

  /** The link in use: replaced ones (FR-4) are followed. */
  get invite(): string {
    return this.currentInvite;
  }

  /** This participant's token, for REST calls of a guest. */
  get rejoinToken(): string | null {
    return this.token;
  }

  /** Sends one client message. Dropped while not connected, never sent later. */
  send(message: PlaygroundClientMessage) {
    if (this.open) this.socket?.send(JSON.stringify(message));
  }

  openTerminal() {
    this.send({ type: "open_terminal" });
  }

  closeTerminal(n: number) {
    this.send({ type: "close_terminal", n });
  }

  renameTerminal(n: number, name: string) {
    this.send({ type: "rename_terminal", n, name });
  }

  /** Keys or a paste; a long one goes in parts the server accepts. */
  input(n: number, data: string) {
    for (let from = 0; from < data.length; ) {
      let to = Math.min(from + INPUT_CHUNK, data.length);
      // Not between the two halves of a character.
      if (to < data.length && /[\uD800-\uDBFF]/.test(data.charAt(to - 1))) to -= 1;
      this.send({ type: "input", n, data: data.slice(from, to) });
      from = to;
    }
  }

  resize(n: number, cols: number, rows: number) {
    this.send({ type: "resize", n, cols, rows });
  }

  openPage(port: number, path: string) {
    this.send({ type: "open_page", port, path });
  }

  pagePath(port: number, path: string) {
    this.send({ type: "page_path", port, path });
  }

  closePage(port: number) {
    this.send({ type: "close_page", port });
  }

  allow(participantId: string) {
    this.send({ type: "allow", participant_id: participantId });
  }

  withdraw(participantId: string) {
    this.send({ type: "withdraw", participant_id: participantId });
  }

  remove(participantId: string) {
    this.send({ type: "remove", participant_id: participantId });
  }

  /** Subscribes to a server message type, `closed` or `typing_expired`; returns the undo. */
  on<K extends keyof PlaygroundEvents>(
    type: K,
    handler: (payload: PlaygroundEvents[K]) => void,
  ): () => void;
  /** The `ChatTransport` view used by `useChat`. */
  on<K extends keyof ChatEvents>(type: K, handler: (payload: ChatEvents[K]) => void): () => void;
  /** The `GifSearchTransport` view used by `useGifSearch`. */
  on<K extends keyof GifSearchEvents>(
    type: K,
    handler: (payload: GifSearchEvents[K]) => void,
  ): () => void;
  on(type: keyof PlaygroundEvents, handler: (payload: never) => void): () => void {
    return subscribe(this.handlers, type, handler as Handler);
  }

  /**
   * Bytes of terminal `n`, in order. What came before anyone listened (from the last snapshot
   * on, limited) is delivered at once.
   */
  onTerminal(n: number, listener: FrameListener): () => void {
    const off = subscribe(this.frameListeners, n, listener);
    const held = this.held.get(n) ?? [];
    this.held.delete(n);
    for (const frame of held) listener(frame);
    return off;
  }

  destroy() {
    if (this.destroyed) return;
    this.destroyed = true;
    this.open = false;
    clearTimeout(this.retry);
    this.clearTyping();
    this.socket?.close();
  }

  private connect() {
    const socket = this.createSocket(playgroundWsUrl(this.currentInvite, this.name, this.token));
    this.socket = socket;
    socket.binaryType = "arraybuffer";
    const current = () => !this.destroyed && this.socket === socket;
    socket.onopen = () => {
      if (current()) this.open = true;
    };
    socket.onmessage = (ev) => {
      if (current()) this.onMessage(ev.data);
    };
    socket.onclose = (ev) => {
      if (!current()) return;
      this.socket = null;
      this.open = false;
      this.clearTyping();
      const error = CLOSE_ERRORS[ev.code] ?? "disconnected";
      if (error === "disconnected") {
        const delay = BACKOFF_MS[Math.min(this.attempts, BACKOFF_MS.length - 1)];
        this.attempts += 1;
        this.retry = setTimeout(() => this.connect(), delay);
      }
      this.emit("closed", { code: ev.code, error });
    };
  }

  private emit<K extends keyof PlaygroundEvents>(type: K, payload: PlaygroundEvents[K]) {
    for (const h of this.handlers.get(type) ?? []) (h as (p: PlaygroundEvents[K]) => void)(payload);
  }

  private onMessage(data: unknown) {
    if (data instanceof ArrayBuffer) {
      const frame = decodeTerminalFrame(data);
      if (frame) this.deliver(frame);
      return;
    }
    if (typeof data !== "string") return;
    let msg: PlaygroundServerMessage;
    try {
      msg = JSON.parse(data) as PlaygroundServerMessage;
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object" || typeof msg.type !== "string") return;
    if (msg.type === "welcome") {
      this.attempts = 0;
      this.token = msg.you.rejoin_token;
      this.identity = { name: msg.you.name, rejoin_token: msg.you.rejoin_token };
      storeIdentity(this.currentInvite, this.identity);
      this.follow(msg.invite_id);
    } else if (msg.type === "invite_replaced") {
      this.follow(msg.invite_id);
    } else if (msg.type === "terminal_opened") {
      // Its number may have been another terminal's: start from a blank one.
      this.deliver({ kind: "snapshot", n: msg.n, data: new Uint8Array() });
    } else if (msg.type === "typing") {
      this.expireTyping(msg.n, msg.participant_id);
    }
    this.emit(msg.type, msg as never);
  }

  /** Uses `invite` from now on. The old entry stays, so a reload of the old link rejoins too. */
  private follow(invite: string) {
    if (invite === this.currentInvite) return;
    this.currentInvite = invite;
    if (this.identity) storeIdentity(invite, this.identity);
  }

  private deliver(frame: TerminalFrame) {
    const listeners = this.frameListeners.get(frame.n);
    if (listeners?.size) {
      for (const listener of listeners) listener(frame);
      return;
    }
    const frames = frame.kind === "snapshot" ? [] : (this.held.get(frame.n) ?? []);
    frames.push(frame);
    let size = frames.reduce((sum, f) => sum + f.data.length, 0);
    while (size > MAX_HELD_BYTES) size -= frames.shift()?.data.length ?? size;
    this.held.set(frame.n, frames);
  }

  private expireTyping(n: number, participantId: string) {
    const key = `${n} ${participantId}`;
    clearTimeout(this.typingTimers.get(key));
    this.typingTimers.set(
      key,
      setTimeout(() => {
        this.typingTimers.delete(key);
        this.emit("typing_expired", { type: "typing_expired", n, participant_id: participantId });
      }, TYPING_MS),
    );
  }

  private clearTyping() {
    for (const timer of this.typingTimers.values()) clearTimeout(timer);
    this.typingTimers.clear();
  }
}

function subscribe<K, T>(sets: Map<K, Set<T>>, key: K, item: T): () => void {
  let set = sets.get(key);
  if (!set) {
    set = new Set();
    sets.set(key, set);
  }
  set.add(item);
  return () => {
    set.delete(item);
  };
}
