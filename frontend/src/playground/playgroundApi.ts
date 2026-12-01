// REST client for spec 023 (plan.md "Contracts — HTTP"). Every non-2xx answer resolves to
// `{error, ...}` instead of throwing, so callers branch on it. Pages of the browser view have
// no function here: the socket's `page_ready` brings their URL.
import { apiPath } from "../base";
import type {
  ChatHistory,
  MachineOwner,
  PlaygroundError,
  PlaygroundEvent,
  PlaygroundInvite,
  PlaygroundSessionState,
  PlaygroundSessionSummary,
  PlaygroundStatus,
  ResetResult,
} from "./playgroundTypes";

export type PlaygroundResult<T> = T | PlaygroundError;

export function isPlaygroundError(v: unknown): v is PlaygroundError {
  return (
    typeof v === "object" && v !== null && typeof (v as { error?: unknown }).error === "string"
  );
}

type Fields = Record<string, unknown>;

const fields = (v: unknown): Fields => (typeof v === "object" && v !== null ? (v as Fields) : {});

function toOwner(v: unknown): MachineOwner | null {
  const { kind, title, invite_id, host_name, last_active_at } = fields(v);
  if (kind !== "playground" && kind !== "presentation") return null;
  if (typeof title !== "string" || typeof invite_id !== "string") return null;
  return {
    kind,
    title,
    invite_id,
    host_name: typeof host_name === "string" ? host_name : null,
    last_active_at: typeof last_active_at === "string" ? last_active_at : null,
  };
}

function toError(status: number, body: unknown): PlaygroundError {
  const b = fields(body);
  // The plan's refusals say `code`; the app's shared ones (existing sessions) say `error`.
  const code = b.code ?? b.error;
  switch (status) {
    case 401:
      return { error: "unauthorized" };
    case 403:
      return { error: "forbidden" };
    case 404:
      return { error: "not_found" };
    case 409:
      if (code === "machine_busy") return { error: code, owner: toOwner(b.owner) };
      if (code === "session_stale" || code === "not_connected" || code === "not_stale")
        return { error: code };
      return { error: "http" };
    case 410:
      return { error: "session_deleted" };
    case 503:
      return { error: code === "not_configured" ? code : "http" };
    default:
      return { error: "http" };
  }
}

async function readBody(res: Response): Promise<unknown> {
  const text = await res.text();
  if (!text) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

async function send<T>(
  method: string,
  path: string,
  extra: RequestInit = {},
): Promise<PlaygroundResult<T>> {
  const res = await fetch(apiPath(`/playground${path}`), {
    method,
    credentials: "same-origin",
    ...extra,
  });
  const body = await readBody(res);
  if (!res.ok) return toError(res.status, body);
  return body as T;
}

const json = (body: unknown): RequestInit => ({
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

const rejoinHeader = (token?: string | null): RequestInit =>
  token ? { headers: { "X-Rejoin-Token": token } } : {};

const sessionPath = (invite: string) => `/sessions/${encodeURIComponent(invite)}`;

export const getStatus = () => send<PlaygroundStatus>("GET", "/status");

export const createSession = () => send<PlaygroundInvite>("POST", "/sessions");

export const listSessions = () => send<PlaygroundSessionSummary[]>("GET", "/sessions");

export const getSession = (invite: string) =>
  send<PlaygroundSessionState>("GET", sessionPath(invite));

export const deleteSession = (invite: string) => send<void>("DELETE", sessionPath(invite));

/** A guest's participant (rejoin) token shows it also under a link that was replaced (FR-4). */
export const getChat = (invite: string, rejoinToken?: string | null) =>
  send<ChatHistory>("GET", `${sessionPath(invite)}/chat`, rejoinHeader(rejoinToken));

export const removeChatMessage = (invite: string, messageId: number) =>
  send<void>("DELETE", `${sessionPath(invite)}/chat/${messageId}`);

export const reactivate = (invite: string) =>
  send<void>("POST", `${sessionPath(invite)}/reactivate`);

/** `machine_busy` names the connected session; `takeOver` disconnects that one first (FR-6). */
export const connect = (invite: string, takeOver = false) =>
  send<void>("POST", `${sessionPath(invite)}/connect`, json({ take_over: takeOver }));

export const disconnect = (invite: string) =>
  send<void>("POST", `${sessionPath(invite)}/disconnect`);

export const resetPlayground = (invite: string) =>
  send<ResetResult>("POST", `${sessionPath(invite)}/reset`);

/** For typists; a guest has no cookie, so their participant (rejoin) token names them. */
export const restoreSamples = (invite: string, rejoinToken?: string | null) =>
  send<void>("POST", `${sessionPath(invite)}/samples/restore`, rejoinHeader(rejoinToken));

/** Replaces the invite link (FR-4); the old one then admits no newcomer. */
export const replaceInvite = (invite: string) =>
  send<PlaygroundInvite>("POST", `${sessionPath(invite)}/invite`);

/** The event record, newest first; `before` is the oldest event id already shown. */
export const listEvents = ({ before, limit = 50 }: { before?: number; limit?: number } = {}) =>
  send<PlaygroundEvent[]>(
    "GET",
    `/events?${before === undefined ? "" : `before=${before}&`}limit=${limit}`,
  );
