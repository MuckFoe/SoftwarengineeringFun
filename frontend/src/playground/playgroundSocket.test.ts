import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GifSearchTransport } from "../chat/gifs/useGifSearch";
import type { GifChatTransport } from "../chat/useChat";
import {
  type PlaygroundClosedEvent,
  PlaygroundSocket,
  playgroundWsUrl,
  type SocketLike,
  storedIdentity,
  TYPING_MS,
} from "./playgroundSocket";
import {
  MAX_INPUT_BYTES,
  type PlaygroundServerMessage,
  type PlaygroundWelcomeMessage,
} from "./playgroundTypes";

/** A fake WebSocket: records what the client sends and lets the test play the server. */
class FakeSocket implements SocketLike {
  binaryType: BinaryType = "blob";
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  sent: string[] = [];
  closed = false;

  constructor(readonly url: string) {}

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.closed = true;
  }

  serverOpen() {
    this.onopen?.(new Event("open"));
  }

  serverSend(msg: PlaygroundServerMessage | string) {
    const data = typeof msg === "string" ? msg : JSON.stringify(msg);
    this.onmessage?.(new MessageEvent("message", { data }));
  }

  serverBytes(kind: number, n: number, text: string) {
    const bytes = [kind, n, ...new TextEncoder().encode(text)];
    this.onmessage?.(new MessageEvent("message", { data: new Uint8Array(bytes).buffer }));
  }

  serverClose(code: number) {
    this.onclose?.(new CloseEvent("close", { code }));
  }
}

function connect(name: string | null = "Ben", invite = "inv1", rejoin?: string | null) {
  const sockets: FakeSocket[] = [];
  const playground = new PlaygroundSocket({
    invite,
    name,
    ...(rejoin === undefined ? {} : { rejoin }),
    createSocket: (url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket;
    },
  });
  /** The latest connection. */
  const socket = () => sockets[sockets.length - 1] as FakeSocket;
  return { playground, sockets, socket };
}

function welcome(token = "tok-1", over: Partial<PlaygroundWelcomeMessage> = {}) {
  return {
    type: "welcome" as const,
    you: { participant_id: "p1", rejoin_token: token, name: "Ben", role: "typist" as const },
    host: { name: "Ada" },
    participants: [],
    connected: true,
    machine: "up" as const,
    terminals: [],
    pages: [],
    ports: [],
    chat: [],
    invite_id: "inv1",
    ...over,
  };
}

const sentJson = (s: FakeSocket) => s.sent.map((d) => JSON.parse(d));
const path = (s: FakeSocket) => s.url.replace(/^.*\/api/, "");

/** Collects `kind:text` of every frame a terminal gets. */
function listen(playground: PlaygroundSocket, n: number) {
  const got: string[] = [];
  const off = playground.onTerminal(n, (f) =>
    got.push(`${f.kind}:${new TextDecoder().decode(f.data)}`),
  );
  return { got, off };
}

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers();
});
afterEach(() => {
  localStorage.clear();
  vi.useRealTimers();
});

describe("playgroundWsUrl", () => {
  it("carries the name of a guest and the rejoin token when there is one", () => {
    const loc = (protocol: string) => ({ protocol, host: "hub.example" }) as Location;
    const base = "ws://hub.example/api/playground/sessions/inv1/ws";
    expect(playgroundWsUrl("inv1", null, null, loc("http:"))).toBe(base);
    expect(playgroundWsUrl("inv1", "Ada L", null, loc("http:"))).toBe(`${base}?name=Ada%20L`);
    expect(playgroundWsUrl("inv1", "Ada", "t/k+n", loc("https:"))).toBe(
      "wss://hub.example/api/playground/sessions/inv1/ws?name=Ada&rejoin=t%2Fk%2Bn",
    );
  });
});

describe("identity (FR-2)", () => {
  it("keeps the welcome's token for a reload and for REST calls", () => {
    const { playground, socket } = connect();
    expect(playground.rejoinToken).toBeNull();
    socket().serverOpen();
    socket().serverSend(welcome("tok-1"));
    expect(storedIdentity("inv1")).toEqual({ name: "Ben", rejoin_token: "tok-1" });
    expect(playground.rejoinToken).toBe("tok-1");
    expect(path(connect().socket())).toBe("/playground/sessions/inv1/ws?name=Ben&rejoin=tok-1");
  });

  it("an explicit null token is not replaced by the stored one", () => {
    localStorage.setItem("playground:inv1", JSON.stringify({ name: "Ben", rejoin_token: "old" }));
    expect(path(connect(null, "inv1", null).socket())).toBe("/playground/sessions/inv1/ws");
  });

  it("reads nothing from a corrupt entry", () => {
    localStorage.setItem("playground:inv1", "{not json");
    expect(storedIdentity("inv1")).toBeNull();
    localStorage.setItem("playground:inv1", JSON.stringify({ name: 3 }));
    expect(storedIdentity("inv1")).toBeNull();
  });
});

describe("ending and reconnecting (AC-4)", () => {
  const FINAL: [number, PlaygroundClosedEvent["error"]][] = [
    [4412, "removed"],
    [4404, "not_found"],
    [4403, "full"],
    [4410, "stale"],
    [4411, "deleted"],
    [4422, "invalid_name"],
    [4409, "replaced"],
  ];
  for (const [code, error] of FINAL) {
    it(`${code} means ${error} and does not reconnect by itself`, () => {
      const { playground, sockets, socket } = connect();
      const closed: PlaygroundClosedEvent[] = [];
      playground.on("closed", (e) => closed.push(e));
      socket().serverOpen();
      socket().serverSend(welcome());
      socket().serverClose(code);
      vi.advanceTimersByTime(120_000);
      expect(closed).toEqual([{ code, error }]);
      expect(sockets).toHaveLength(1);
    });
  }

  it("a dropped connection is announced and comes back as the same participant", () => {
    const { playground, sockets, socket } = connect("Ben", "inv1", null);
    const closed: string[] = [];
    let welcomes = 0;
    playground.on("closed", (e) => closed.push(e.error));
    playground.on("welcome", () => {
      welcomes += 1;
    });
    socket().serverOpen();
    socket().serverSend(welcome("tok-1"));
    socket().serverClose(1006);
    expect(closed).toEqual(["disconnected"]);
    vi.advanceTimersByTime(500);
    expect(sockets).toHaveLength(2);
    expect(path(socket())).toBe("/playground/sessions/inv1/ws?name=Ben&rejoin=tok-1");
    socket().serverOpen();
    socket().serverSend(welcome("tok-1"));
    expect(welcomes).toBe(2);
  });

  it("waits longer while connecting keeps failing, and starts over after a welcome", () => {
    const { sockets, socket } = connect();
    const opensAfter = (ms: number) => {
      socket().serverOpen();
      socket().serverClose(1011);
      const before = sockets.length;
      vi.advanceTimersByTime(ms - 1);
      expect(sockets).toHaveLength(before);
      vi.advanceTimersByTime(1);
      expect(sockets).toHaveLength(before + 1);
    };
    for (const ms of [500, 1000, 2000, 5000, 10000, 10000]) opensAfter(ms);
    socket().serverOpen();
    socket().serverSend(welcome());
    opensAfter(500);
  });

  it("reconnects through the replaced invite link, and a reload of either link rejoins", () => {
    const { playground, socket } = connect();
    socket().serverOpen();
    socket().serverSend(welcome("tok-1"));
    socket().serverSend({ type: "invite_replaced", invite_id: "inv2" });
    expect(playground.invite).toBe("inv2");
    expect(storedIdentity("inv2")?.rejoin_token).toBe("tok-1");
    expect(storedIdentity("inv1")?.rejoin_token).toBe("tok-1");
    socket().serverClose(1006);
    vi.advanceTimersByTime(500);
    expect(path(socket())).toBe("/playground/sessions/inv2/ws?name=Ben&rejoin=tok-1");
  });

  it("learns the new link from a welcome reached through the retired one", () => {
    const { playground, socket } = connect();
    socket().serverOpen();
    socket().serverSend(welcome("tok-1", { invite_id: "inv2" }));
    expect(playground.invite).toBe("inv2");
    expect(storedIdentity("inv1")?.rejoin_token).toBe("tok-1");
    expect(storedIdentity("inv2")?.rejoin_token).toBe("tok-1");
  });

  it("ignores what a connection it has replaced still reports", () => {
    const { playground, sockets, socket } = connect();
    const seen: string[] = [];
    playground.on("presence", () => seen.push("presence"));
    playground.on("closed", () => seen.push("closed"));
    socket().serverClose(1006);
    vi.advanceTimersByTime(500);
    const old = sockets[0] as FakeSocket;
    old.serverSend({ type: "presence", participants: [] });
    old.serverClose(1006);
    vi.advanceTimersByTime(60_000);
    expect(seen).toEqual(["closed"]);
    expect(sockets).toHaveLength(2);
  });

  it("destroy closes the connection, stops reconnecting and stays silent", () => {
    const first = connect();
    const closed: unknown[] = [];
    first.playground.on("closed", (e) => closed.push(e));
    first.playground.destroy();
    expect(first.socket().closed).toBe(true);
    first.socket().serverClose(1000);
    const second = connect();
    second.socket().serverClose(1006);
    second.playground.destroy();
    vi.advanceTimersByTime(120_000);
    expect(closed).toEqual([]);
    expect(first.sockets.length + second.sockets.length).toBe(2);
  });
});

describe("terminal bytes", () => {
  it("go to that terminal's listener only, never to message handlers", () => {
    const { playground, socket } = connect();
    expect(socket().binaryType).toBe("arraybuffer");
    const one = listen(playground, 1);
    const two = listen(playground, 2);
    socket().serverBytes(1, 1, "snap");
    socket().serverBytes(0, 1, "a");
    socket().serverBytes(0, 2, "b");
    socket().serverBytes(7, 1, "unknown kind");
    expect(one.got).toEqual(["snapshot:snap", "output:a"]);
    expect(two.got).toEqual(["output:b"]);
    one.off();
    socket().serverBytes(0, 1, "c");
    expect(one.got).toHaveLength(2);
  });

  it("are kept for a listener that comes later, from the last snapshot on", () => {
    const { playground, socket } = connect();
    socket().serverBytes(0, 1, "old");
    socket().serverBytes(1, 1, "snap");
    socket().serverBytes(0, 1, "new");
    expect(listen(playground, 1).got).toEqual(["snapshot:snap", "output:new"]);
    expect(listen(playground, 1).got).toEqual([]);
  });

  it("kept ones are limited, oldest dropped first", () => {
    const { playground, socket } = connect();
    const chunk = "x".repeat(64 * 1024 - 1);
    for (let i = 0; i < 10; i++) socket().serverBytes(0, 1, `${i}${chunk}`);
    const { got } = listen(playground, 1);
    expect(got).toHaveLength(4);
    expect(got[3]?.startsWith("output:9")).toBe(true);
  });

  it("a newly opened terminal starts blank even if its number was used before", () => {
    const { playground, socket } = connect();
    const one = listen(playground, 1);
    socket().serverBytes(0, 1, "old");
    socket().serverSend({ type: "terminal_opened", n: 1, name: "Terminal 1" });
    socket().serverBytes(0, 1, "new");
    expect(one.got).toEqual(["output:old", "snapshot:", "output:new"]);
  });

  it("a listener survives a reconnect and gets the new snapshot", () => {
    const { playground, socket } = connect();
    const one = listen(playground, 1);
    socket().serverClose(1006);
    vi.advanceTimersByTime(500);
    socket().serverBytes(1, 1, "again");
    expect(one.got).toEqual(["snapshot:again"]);
  });
});

describe("typing (AC-10)", () => {
  function marks() {
    const { playground, socket } = connect();
    const seen: string[] = [];
    playground.on("typing", (m) => seen.push(`+${m.n}${m.participant_id}`));
    playground.on("typing_expired", (m) => seen.push(`-${m.n}${m.participant_id}`));
    return { playground, socket, seen };
  }

  it("expires after its time, counted from the last mark", () => {
    const { socket, seen } = marks();
    socket().serverSend({ type: "typing", n: 1, participant_id: "p" });
    vi.advanceTimersByTime(TYPING_MS - 1);
    socket().serverSend({ type: "typing", n: 1, participant_id: "p" });
    socket().serverSend({ type: "typing", n: 2, participant_id: "q" });
    vi.advanceTimersByTime(TYPING_MS - 1);
    expect(seen).toEqual(["+1p", "+1p", "+2q"]);
    vi.advanceTimersByTime(1);
    expect(seen).toEqual(["+1p", "+1p", "+2q", "-1p", "-2q"]);
  });

  it("is not reported after destroy", () => {
    const { playground, socket, seen } = marks();
    socket().serverSend({ type: "typing", n: 1, participant_id: "p" });
    playground.destroy();
    vi.advanceTimersByTime(TYPING_MS * 2);
    expect(seen).toEqual(["+1p"]);
  });
});

describe("sending", () => {
  it("sends the plan's shapes for every client message", () => {
    const { playground, socket } = connect();
    socket().serverOpen();
    playground.openTerminal();
    playground.closeTerminal(1);
    playground.renameTerminal(1, "logs");
    playground.input(1, "\x03");
    playground.resize(1, 80, 24);
    playground.openPage(8080, "/");
    playground.pagePath(8080, "/x");
    playground.closePage(8080);
    playground.allow("p2");
    playground.withdraw("p2");
    playground.remove("p2");
    playground.send({ type: "chat_send", client_id: "c1", text: "hi" });
    expect(sentJson(socket())).toEqual([
      { type: "open_terminal" },
      { type: "close_terminal", n: 1 },
      { type: "rename_terminal", n: 1, name: "logs" },
      { type: "input", n: 1, data: "\x03" },
      { type: "resize", n: 1, cols: 80, rows: 24 },
      { type: "open_page", port: 8080, path: "/" },
      { type: "page_path", port: 8080, path: "/x" },
      { type: "close_page", port: 8080 },
      { type: "allow", participant_id: "p2" },
      { type: "withdraw", participant_id: "p2" },
      { type: "remove", participant_id: "p2" },
      { type: "chat_send", client_id: "c1", text: "hi" },
    ]);
  });

  it("splits a paste larger than one input may be, without cutting a character", () => {
    const { playground, socket } = connect();
    socket().serverOpen();
    const text = `a${"\u{1F600}".repeat(40_000)}`;
    playground.input(2, text);
    const parts = sentJson(socket()) as { data: string }[];
    expect(parts.length).toBeGreaterThan(1);
    expect(parts.map((p) => p.data).join("") === text).toBe(true);
    for (const { data } of parts) {
      const bytes = new TextEncoder().encode(data);
      expect(bytes.length).toBeLessThanOrEqual(MAX_INPUT_BYTES);
      expect(new TextDecoder().decode(bytes) === data).toBe(true);
    }
  });

  it("drops what is typed while not connected instead of sending it later", () => {
    const { playground, socket } = connect();
    playground.input(1, "early");
    socket().serverOpen();
    socket().serverClose(1006);
    playground.input(1, "rm");
    vi.advanceTimersByTime(500);
    socket().serverOpen();
    expect(socket().sent).toEqual([]);
  });
});

describe("subscribing", () => {
  it("delivers by type until unsubscribed and ignores malformed frames", () => {
    const { playground, socket } = connect();
    const seen: unknown[] = [];
    const off = playground.on("error", (m) => seen.push(m.code));
    for (const bad of ["not json", "[]", "null", '{"code":"x"}']) socket().serverSend(bad);
    socket().serverSend({ type: "error", code: "forbidden" });
    off();
    socket().serverSend({ type: "error", code: "invalid" });
    expect(seen).toEqual(["forbidden"]);
  });

  it("serves chat and GIF search", () => {
    const { playground } = connect();
    const chat: GifChatTransport = playground;
    const search: GifSearchTransport = playground;
    expect([chat, search]).toEqual([playground, playground]);
  });
});
