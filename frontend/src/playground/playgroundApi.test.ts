import { afterEach, describe, expect, it, vi } from "vitest";
import { apiPath } from "../base";
import {
  connect,
  createSession,
  deleteSession,
  disconnect,
  getChat,
  getSession,
  getStatus,
  isPlaygroundError,
  listEvents,
  listSessions,
  reactivate,
  removeChatMessage,
  replaceInvite,
  resetPlayground,
  restoreSamples,
} from "./playgroundApi";
import { decodeTerminalFrame } from "./playgroundTypes";

// Only the HTTP boundary is stubbed: the unit is the request shape and the status mapping.
function stubFetch(status: number, body?: unknown) {
  const fn = vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response(
        body === undefined ? null : typeof body === "string" ? body : JSON.stringify(body),
        { status },
      ),
  );
  vi.stubGlobal("fetch", fn);
  return fn;
}

function call(fn: ReturnType<typeof stubFetch>) {
  const c = fn.mock.calls[0];
  if (!c) throw new Error("fetch was not called");
  const [input, init] = c;
  return { url: String(input), init: init ?? {} };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const S = "/playground/sessions/a%2Fb";
const owner = {
  kind: "playground",
  title: "Docker playground",
  invite_id: "other",
  host_name: "Ada",
  last_active_at: "2026-12-01T09:20:00Z",
};

describe("playgroundApi requests", () => {
  it.each<[string, () => Promise<unknown>, string, string, number, unknown]>([
    [
      "status",
      getStatus,
      "GET",
      "/playground/status",
      200,
      { configured: true, machine: "up", owner },
    ],
    ["create", createSession, "POST", "/playground/sessions", 201, { invite_id: "new" }],
    ["list", listSessions, "GET", "/playground/sessions", 200, []],
    ["read", () => getSession("a/b"), "GET", S, 200, { title: "Docker playground" }],
    ["chat", () => getChat("a/b"), "GET", `${S}/chat`, 200, { messages: [], read_only: false }],
    ["chat removal", () => removeChatMessage("a/b", 7), "DELETE", `${S}/chat/7`, 204, undefined],
    ["reactivate", () => reactivate("a/b"), "POST", `${S}/reactivate`, 200, {}],
    ["delete", () => deleteSession("a/b"), "DELETE", S, 204, undefined],
    ["disconnect", () => disconnect("a/b"), "POST", `${S}/disconnect`, 200, {}],
    [
      "reset",
      () => resetPlayground("a/b"),
      "POST",
      `${S}/reset`,
      200,
      { left: { containers: 0, images: 0, volumes: 0, networks: 0 } },
    ],
    ["restore", () => restoreSamples("a/b"), "POST", `${S}/samples/restore`, 200, {}],
    ["new invite", () => replaceInvite("a/b"), "POST", `${S}/invite`, 200, { invite_id: "new" }],
    ["events", () => listEvents(), "GET", "/playground/events?limit=50", 200, []],
    [
      "older events",
      () => listEvents({ before: 120, limit: 20 }),
      "GET",
      "/playground/events?before=120&limit=20",
      200,
      [],
    ],
  ])("%s", async (_name, run, method, path, status, body) => {
    const fn = stubFetch(status, body);
    const res = await run();
    expect(res).toEqual(body);
    expect(isPlaygroundError(res)).toBe(false);
    const { url, init } = call(fn);
    expect(url).toBe(apiPath(path));
    expect(init.method).toBe(method);
    expect(init.credentials).toBe("same-origin");
  });

  it("AC-6: connect sends take_over, false unless asked for", async () => {
    let fn = stubFetch(200, {});
    await connect("a/b");
    expect(call(fn).url).toBe(apiPath(`${S}/connect`));
    expect(call(fn).init.method).toBe("POST");
    expect(new Headers(call(fn).init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(String(call(fn).init.body))).toEqual({ take_over: false });

    fn = stubFetch(200, {});
    await connect("a/b", true);
    expect(JSON.parse(String(call(fn).init.body))).toEqual({ take_over: true });
  });

  it("a guest typist restores samples with their participant token", async () => {
    let fn = stubFetch(200, {});
    await restoreSamples("inv", "tok");
    expect(new Headers(call(fn).init.headers).get("X-Rejoin-Token")).toBe("tok");
    expect(call(fn).url).not.toContain("tok");

    fn = stubFetch(200, {});
    await restoreSamples("inv", null);
    expect(new Headers(call(fn).init.headers).has("X-Rejoin-Token")).toBe(false);
  });
});

describe("playgroundApi errors resolve, never throw", () => {
  it("AC-6: a busy machine yields the connected session", async () => {
    stubFetch(409, { code: "machine_busy", owner });
    const res = await connect("inv");
    expect(isPlaygroundError(res)).toBe(true);
    expect(res).toEqual({ error: "machine_busy", owner });
  });

  it("AC-6: a presentation can be the owner", async () => {
    const talk = {
      kind: "presentation",
      title: "Intro to DNS",
      invite_id: "p1",
      host_name: null,
      last_active_at: null,
    };
    stubFetch(409, { code: "machine_busy", owner: talk });
    expect(await connect("inv")).toEqual({ error: "machine_busy", owner: talk });
  });

  it.each([
    [{ code: "machine_busy" }],
    [{ code: "machine_busy", owner: null }],
    [{ code: "machine_busy", owner: { title: 3 } }],
  ])("a busy machine without a usable owner is still busy: %j", async (body) => {
    stubFetch(409, body);
    expect(await connect("inv")).toEqual({ error: "machine_busy", owner: null });
  });

  it.each<[number, unknown, string]>([
    [409, { code: "session_stale" }, "session_stale"],
    [409, { code: "not_connected" }, "not_connected"],
    [409, { error: "not_stale" }, "not_stale"],
    [503, { code: "not_configured" }, "not_configured"],
    [401, undefined, "unauthorized"],
    [403, { error: "missing_role", role: "admin" }, "forbidden"],
    [403, { error: "not_host" }, "forbidden"],
    [403, undefined, "forbidden"],
    [404, { error: "not_found" }, "not_found"],
    [404, undefined, "not_found"],
    [410, { error: "session_deleted" }, "session_deleted"],
    [410, undefined, "session_deleted"],
  ])("%i %j is %s", async (status, body, error) => {
    stubFetch(status, body);
    const res = await disconnect("inv");
    expect(isPlaygroundError(res)).toBe(true);
    expect(res).toEqual({ error });
  });

  it.each<[number, unknown]>([
    [409, undefined],
    [409, { code: "something_new" }],
    [503, undefined],
    [502, "<html>Bad gateway</html>"],
    [500, { detail: "x" }],
  ])("%i %j is the general error", async (status, body) => {
    stubFetch(status, body);
    expect(await resetPlayground("inv")).toEqual({ error: "http" });
  });
});

describe("decodeTerminalFrame", () => {
  const frame = (...bytes: number[]) => new Uint8Array(bytes).buffer;

  it("decodes output and snapshot with the terminal number and the raw bytes", () => {
    expect(decodeTerminalFrame(frame(0, 1, 104, 105))).toEqual({
      kind: "output",
      n: 1,
      data: new Uint8Array([104, 105]),
    });
    expect(decodeTerminalFrame(frame(1, 4, 0, 255, 0x1b))).toEqual({
      kind: "snapshot",
      n: 4,
      data: new Uint8Array([0, 255, 0x1b]),
    });
  });

  it("accepts an empty payload: a terminal without output has an empty snapshot", () => {
    expect(decodeTerminalFrame(frame(1, 2))).toEqual({
      kind: "snapshot",
      n: 2,
      data: new Uint8Array([]),
    });
  });

  it.each([[[]], [[0]], [[1]], [[2, 1, 65]], [[255, 1, 65]], [[0, 0, 65]], [[0, 5, 65]]])(
    "refuses a short frame, unknown kind or impossible terminal: %j",
    (bytes) => {
      expect(decodeTerminalFrame(frame(...bytes))).toBeNull();
    },
  );
});
