import { describe, expect, it } from "vitest";
import {
  canType,
  initialPlaygroundState,
  isAdmin,
  isTypist,
  type PlaygroundAction,
  type PlaygroundState,
  playgroundReducer,
} from "./playgroundState";
import type { PlaygroundWelcomeMessage } from "./playgroundTypes";

const ADA = { id: "p-ada", name: "Ada", color: 0, signed_in: true, role: "admin" as const };
const BEN = { id: "p-ben", name: "Ben", color: 1, signed_in: false, role: "typist" as const };
const CLEO = { id: "p-cleo", name: "Cleo", color: 2, signed_in: false, role: "watcher" as const };

function welcome(over: Partial<PlaygroundWelcomeMessage> = {}): PlaygroundWelcomeMessage {
  return {
    type: "welcome",
    you: { participant_id: BEN.id, rejoin_token: "tok", name: BEN.name, role: "typist" },
    host: { name: ADA.name },
    participants: [ADA, BEN, CLEO],
    connected: true,
    machine: "up",
    terminals: [
      { n: 1, name: "Terminal 1", open: true },
      { n: 2, name: "logs", open: true },
    ],
    pages: [],
    ports: [],
    chat: [],
    invite_id: "inv1",
    ...over,
  };
}

const run = (state: PlaygroundState, ...actions: PlaygroundAction[]) =>
  actions.reduce(playgroundReducer, state);

const joined = (over: Partial<PlaygroundWelcomeMessage> = {}) =>
  run(initialPlaygroundState, welcome(over));

describe("welcome (FR-2)", () => {
  it("starts empty and read-only", () => {
    expect(isTypist(initialPlaygroundState)).toBe(false);
    expect(canType(initialPlaygroundState)).toBe(false);
    expect(initialPlaygroundState.online).toBe(false);
  });

  it("carries everything the session shows", () => {
    const s = joined({
      ports: [{ port: 8080, container: "web" }],
      pages: [{ participant_id: ADA.id, port: 8080, path: "/" }],
    });
    expect(s.you).toEqual({ participant_id: BEN.id, name: "Ben", role: "typist" });
    expect(s.host).toEqual({ name: "Ada" });
    expect(s.inviteId).toBe("inv1");
    expect(s.participants).toEqual([ADA, BEN, CLEO]);
    expect(s.online && s.connected).toBe(true);
    expect(s.machine).toBe("up");
    expect(s.ports).toEqual([{ port: 8080, container: "web" }]);
    expect(s.pages).toEqual([{ participant_id: ADA.id, port: 8080, path: "/" }]);
    expect(s.terminals).toEqual([
      { n: 1, name: "Terminal 1", open: true, size: null, closedReason: null },
      { n: 2, name: "logs", open: true, size: null, closedReason: null },
    ]);
    expect(isTypist(s) && canType(s)).toBe(true);
  });

  it("a watcher is read-only and only an admin is an admin", () => {
    const you = { participant_id: CLEO.id, rejoin_token: "t", name: "Cleo" };
    const watcher = joined({ you: { ...you, role: "watcher" } });
    expect(isTypist(watcher) || canType(watcher) || isAdmin(watcher)).toBe(false);
    const admin = joined({ you: { ...you, role: "admin" } });
    expect(isTypist(admin) && canType(admin) && isAdmin(admin)).toBe(true);
    expect(isAdmin(joined())).toBe(false);
  });
});

describe("roles (AC-4)", () => {
  for (const reason of ["withdrawn", "lapsed"] as const) {
    it(`${reason} makes this participant read-only at once`, () => {
      const s = run(
        joined(),
        { type: "page_ready", port: 8080, view_url: "/v/1/" },
        { type: "typing", n: 1, participant_id: BEN.id },
        { type: "role", participant_id: BEN.id, role: "watcher", reason },
      );
      expect(isTypist(s)).toBe(false);
      expect(canType(s)).toBe(false);
      expect(s.you?.role).toBe("watcher");
      expect(s.participants.find((p) => p.id === BEN.id)?.role).toBe("watcher");
      expect(s.views).toEqual({});
      expect(s.typing).toEqual([]);
    });
  }

  it("allowed lets a watcher type", () => {
    const s = run(
      joined({
        you: { participant_id: CLEO.id, rejoin_token: "t", name: "Cleo", role: "watcher" },
      }),
      { type: "role", participant_id: CLEO.id, role: "typist", reason: "allowed" },
    );
    expect(canType(s)).toBe(true);
  });

  it("another participant's role leaves this one alone", () => {
    const s = run(joined(), {
      type: "role",
      participant_id: CLEO.id,
      role: "typist",
      reason: "allowed",
    });
    expect(s.you?.role).toBe("typist");
    expect(s.participants[2]?.role).toBe("typist");
  });

  it("keeps the latest role message itself through presence, reconnect and welcome", () => {
    const role = {
      type: "role" as const,
      participant_id: CLEO.id,
      role: "typist" as const,
      reason: "allowed" as const,
    };
    const s = run(
      joined(),
      role,
      { type: "presence", participants: [ADA, BEN] },
      { type: "connection_lost" },
      welcome(),
    );
    expect(s.roleChange).toBe(role);
    const again = { ...role };
    expect(run(s, again).roleChange).toBe(again);
  });

  it("presence replaces the list, this participant's role included", () => {
    const s = run(
      joined(),
      { type: "typing", n: 1, participant_id: CLEO.id },
      { type: "presence", participants: [ADA, { ...BEN, role: "watcher" }] },
    );
    expect(s.participants).toHaveLength(2);
    expect(canType(s)).toBe(false);
    expect(s.typing).toEqual([]);
  });

  it("a replaced invite link is kept, and deletion says by whom", () => {
    const s = run(
      joined(),
      { type: "invite_replaced", invite_id: "inv2" },
      { type: "session_deleted", by: "host" },
    );
    expect(s.inviteId).toBe("inv2");
    expect(s.deletedBy).toBe("host");
  });
});

describe("terminals (AC-8)", () => {
  it("opened, renamed, sized and closed with the reason", () => {
    const s = run(
      joined(),
      { type: "terminal_opened", n: 3, name: "Terminal 3" },
      { type: "terminal_renamed", n: 3, name: "shell" },
      { type: "size", n: 3, cols: 100, rows: 30 },
      { type: "terminal_closed", n: 2, reason: "exited" },
    );
    expect(s.terminals).toEqual([
      { n: 1, name: "Terminal 1", open: true, size: null, closedReason: null },
      { n: 2, name: "logs", open: false, size: null, closedReason: "exited" },
      { n: 3, name: "shell", open: true, size: { cols: 100, rows: 30 }, closedReason: null },
    ]);
  });

  it("a number used again replaces the closed terminal, in number order", () => {
    const s = run(
      joined(),
      { type: "terminal_closed", n: 1, reason: "exited" },
      { type: "terminal_opened", n: 1, name: "Terminal 1" },
    );
    expect(s.terminals.map((t) => [t.n, t.open, t.closedReason])).toEqual([
      [1, true, null],
      [2, true, null],
    ]);
  });

  it("terminal_limit is kept as the last refusal and a chat refusal is not", () => {
    const refused = run(joined(), { type: "error", code: "terminal_limit" });
    expect(refused.error).toEqual({ type: "error", code: "terminal_limit" });
    expect(run(joined(), { type: "error", code: "chat_empty", client_id: "c1" }).error).toBeNull();
    expect(run(refused, { type: "error_dismissed" }).error).toBeNull();
  });
});

describe("typing (AC-10)", () => {
  it("marks who is typing where, once per participant, until it expires", () => {
    const mark = { type: "typing" as const, n: 1, participant_id: BEN.id };
    const both = run(joined(), mark, mark, { type: "typing", n: 1, participant_id: ADA.id });
    expect(both.typing).toEqual([
      { n: 1, participant_id: BEN.id },
      { n: 1, participant_id: ADA.id },
    ]);
    const s = run(both, { type: "typing_expired", n: 1, participant_id: BEN.id });
    expect(s.typing).toEqual([{ n: 1, participant_id: ADA.id }]);
  });

  it("a closed terminal has nobody typing in it", () => {
    const s = run(
      joined(),
      { type: "typing", n: 1, participant_id: BEN.id },
      { type: "terminal_closed", n: 1, reason: "exited" },
    );
    expect(s.typing).toEqual([]);
  });
});

describe("pages (AC-14)", () => {
  it("pages and ports replace their lists", () => {
    const s = run(
      joined({
        ports: [{ port: 80, container: "a" }],
        pages: [{ participant_id: ADA.id, port: 80, path: "/" }],
      }),
      { type: "ports", ports: [{ port: 81, container: "b" }] },
      { type: "pages", pages: [{ participant_id: BEN.id, port: 81, path: "/x" }] },
    );
    expect(s.ports).toEqual([{ port: 81, container: "b" }]);
    expect(s.pages).toEqual([{ participant_id: BEN.id, port: 81, path: "/x" }]);
  });

  it("page_ready adds this participant's own view once per port; page_revoked takes it away", () => {
    const s = run(
      joined(),
      { type: "page_ready", port: 80, view_url: "/v/1/" },
      { type: "page_ready", port: 81, view_url: "/v/2/" },
      { type: "page_ready", port: 80, view_url: "/v/3/" },
    );
    expect(s.views).toEqual({ 80: "/v/3/", 81: "/v/2/" });
    expect(run(s, { type: "page_revoked", port: 81 }).views).toEqual({ 80: "/v/3/" });
  });
});

describe("machine (AC-19, AC-20)", () => {
  const busy = () =>
    run(
      joined({
        ports: [{ port: 80, container: "a" }],
        pages: [{ participant_id: BEN.id, port: 80, path: "/" }],
      }),
      { type: "page_ready", port: 80, view_url: "/v/1/" },
      { type: "typing", n: 1, participant_id: BEN.id },
      { type: "terminal_closed", n: 2, reason: "exited" },
    );

  it("disconnect closes every terminal and page", () => {
    const s = run(busy(), { type: "machine", machine: "down", connected: false });
    expect([s.machine, s.connected]).toEqual(["down", false]);
    expect(s.terminals.map((t) => [t.open, t.closedReason])).toEqual([
      [false, "disconnected"],
      [false, "exited"],
    ]);
    expect([s.pages, s.views, s.ports, s.typing]).toEqual([[], {}, [], []]);
    expect(canType(s)).toBe(false);
    expect(isTypist(s)).toBe(true);
  });

  it("a lost link closes terminals until the machine is back, when new ones open", () => {
    const lost = run(busy(), { type: "machine", machine: "connecting", connected: true });
    expect(lost.terminals.map((t) => [t.open, t.closedReason])).toEqual([
      [false, "link_lost"],
      [false, "exited"],
    ]);
    expect(canType(lost)).toBe(false);
    const back = run(
      lost,
      { type: "machine", machine: "up", connected: true },
      { type: "terminal_opened", n: 1, name: "Terminal 1" },
    );
    expect(back.terminals.map((t) => t.open)).toEqual([true, false]);
    expect(canType(back)).toBe(true);
  });

  it("the server's own reason for closing wins, whichever comes first", () => {
    const s = run(
      joined(),
      { type: "machine", machine: "down", connected: true },
      { type: "terminal_closed", n: 1, reason: "admin" },
    );
    expect(s.terminals.map((t) => t.closedReason)).toEqual(["admin", "link_lost"]);
  });
});

describe("reconnecting", () => {
  it("keeps what is shown, read-only, while the connection is away", () => {
    const s = run(
      joined(),
      { type: "terminal_renamed", n: 1, name: "build" },
      { type: "typing", n: 1, participant_id: ADA.id },
      { type: "connection_lost" },
    );
    expect(s.online).toBe(false);
    expect(s.terminals.map((t) => t.name)).toEqual(["build", "logs"]);
    expect(s.typing).toEqual([]);
    expect(canType(s)).toBe(false);
    expect(isTypist(s)).toBe(true);
  });

  it("keeps terminal names and applies the new welcome without duplicates", () => {
    const s = run(
      joined(),
      { type: "terminal_renamed", n: 1, name: "build" },
      { type: "size", n: 1, cols: 90, rows: 20 },
      { type: "terminal_closed", n: 2, reason: "exited" },
      { type: "connection_lost" },
      welcome({
        participants: [BEN, ADA],
        terminals: [
          { n: 3, name: "Terminal 3", open: true },
          { n: 1, name: "build", open: true },
          { n: 2, name: "logs", open: false },
        ],
      }),
    );
    expect(s.terminals).toEqual([
      { n: 1, name: "build", open: true, size: { cols: 90, rows: 20 }, closedReason: null },
      { n: 2, name: "logs", open: false, size: null, closedReason: "exited" },
      { n: 3, name: "Terminal 3", open: true, size: null, closedReason: null },
    ]);
    expect(s.participants).toEqual([BEN, ADA]);
    expect(canType(s)).toBe(true);
  });

  it("keeps a view the new welcome still lists as this participant's, and no other", () => {
    const pages = [
      { participant_id: BEN.id, port: 80, path: "/" },
      { participant_id: ADA.id, port: 81, path: "/" },
    ];
    const before = run(
      joined(),
      { type: "page_ready", port: 80, view_url: "/v/1/" },
      { type: "page_ready", port: 81, view_url: "/v/2/" },
      { type: "connection_lost" },
    );
    const after = run(before, welcome({ pages }));
    expect(after.views).toEqual({ 80: "/v/1/" });
    expect(run(after, { type: "page_ready", port: 80, view_url: "/v/3/" }).views).toEqual({
      80: "/v/3/",
    });
    const you = {
      participant_id: BEN.id,
      rejoin_token: "t",
      name: "Ben",
      role: "watcher" as const,
    };
    expect(run(before, welcome({ pages, you })).views).toEqual({});
    expect(run(before, welcome({ pages, connected: false })).views).toEqual({});
    const other = { ...you, participant_id: ADA.id, role: "typist" as const };
    expect(run(before, welcome({ pages, you: other })).views).toEqual({});
  });

  it("a list of pages without this participant's takes its view away", () => {
    const own = { participant_id: BEN.id, port: 80, path: "/" };
    const s = run(
      joined(),
      { type: "page_ready", port: 80, view_url: "/v/1/" },
      { type: "pages", pages: [own] },
    );
    expect(s.views).toEqual({ 80: "/v/1/" });
    expect(run(s, { type: "pages", pages: [{ ...own, port: 81 }] }).views).toEqual({});
  });

  it("drops this participant's own views with the new welcome", () => {
    const before = run(
      joined(),
      { type: "page_ready", port: 80, view_url: "/v/1/" },
      { type: "connection_lost" },
    );
    expect(before.views).toEqual({ 80: "/v/1/" });
    expect(run(before, welcome()).views).toEqual({});
  });

  it("starts from nothing on reset and ignores chat", () => {
    expect(run(joined(), { type: "reset" })).toEqual(initialPlaygroundState);
    const s = joined();
    expect(run(s, { type: "chat_removed", id: 4 })).toBe(s);
  });
});
