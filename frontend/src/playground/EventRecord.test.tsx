import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EventRecord } from "./EventRecord";
import type { PlaygroundEvent, PlaygroundEventKind } from "./playgroundTypes";

const AT = "2026-11-30T14:05:09Z";

const event = (over: Partial<PlaygroundEvent> = {}): PlaygroundEvent => ({
  id: 1,
  at: AT,
  actor_name: "Ada",
  kind: "connected",
  detail: {},
  session_id: "7b1f2f0e-0000-4000-8000-000000000001",
  session_host: null,
  session_started_at: null,
  ...over,
});

/** Events `from` down to `to`, newest first. */
const page = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) =>
    event({ id: from - i, actor_name: `Admin ${from - i}` }),
  );

interface Server {
  /** Everything recorded, newest first; null fails. */
  events: unknown[] | null;
  hold?: Promise<void>;
}

// Only the HTTP boundary is stubbed; it pages as the route does.
function stubServer(server: Server) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname !== "/api/playground/events") return new Response("{}", { status: 404 });
    await server.hold;
    if (server.events === null) return new Response("{}", { status: 500 });
    const before = Number(url.searchParams.get("before") ?? Number.POSITIVE_INFINITY);
    const limit = Number(url.searchParams.get("limit"));
    const found = (server.events as PlaygroundEvent[]).filter((e) => e.id < before);
    return new Response(JSON.stringify(found.slice(0, limit)));
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

function renderRecord(events: unknown[] | null) {
  const server: Server = { events };
  const fn = stubServer(server);
  render(<EventRecord />);
  return { server, fn };
}

const list = () => screen.findByRole("list", { name: "Event record" });
const rows = async () => within(await list()).getAllByRole("listitem");
const loadMore = () => screen.findByRole("button", { name: "Load more" });

/** Enter or Space on a focused native button; jsdom turns neither key into a click. */
function press(button: HTMLElement) {
  expect(button.tagName).toBe("BUTTON");
  act(() => button.focus());
  expect(document.activeElement).toBe(button);
  fireEvent.click(button);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("EventRecord: which session (AC-21)", () => {
  it("says the host and start of the session, and nothing when they are not known", async () => {
    renderRecord([
      event({ id: 2, session_host: "Grace", session_started_at: "2026-11-30T14:00:00Z" }),
      event({ id: 1 }),
    ]);
    const [known, unknown] = await rows();
    expect(known?.textContent).toMatch(/Grace's session, started .*2026/);
    expect(unknown?.textContent).not.toMatch(/session, started/);
  });
});

describe("EventRecord: who, what, when", () => {
  // A Record, so a kind added to the wire types without a sentence here does not compile.
  const SENTENCES: Record<PlaygroundEventKind, [Record<string, unknown>, string]> = {
    session_created: [{}, "Ada created the session."],
    session_deleted: [{}, "Ada deleted the session."],
    connected: [{}, "Ada connected the session to the machine."],
    disconnected: [{}, "Ada disconnected the session from the machine."],
    typing_allowed: [{ participant: "Grace" }, "Ada allowed Grace to type."],
    typing_withdrawn: [{ participant: "Grace" }, "Ada withdrew Grace's permission to type."],
    typing_lapsed: [
      { participant: "Grace" },
      "Ada ended Grace's permission to type: no admin had been there for 10 minutes.",
    ],
    participant_removed: [{ participant: "Grace" }, "Ada removed Grace from the session."],
    invite_replaced: [{}, "Ada replaced the invite link."],
    terminal_opened: [{ terminal: 2 }, "Ada opened terminal 2."],
    terminal_closed: [{ terminal: 2, reason: "closed" }, "Ada closed terminal 2."],
    reset: [{}, "Ada reset the playground."],
  };

  it.each(Object.entries(SENTENCES))(
    "AC-21: %s is a sentence with its actor and time",
    async (kind, [detail, sentence]) => {
      renderRecord([event({ kind: kind as PlaygroundEventKind, detail })]);
      const [row] = await rows();
      if (!row) throw new Error("one row expected");
      const time = row.querySelector("time");
      expect(time?.getAttribute("datetime")).toBe(AT);
      const when = time?.textContent ?? "";
      expect(when).toContain("2026");
      expect(when).toMatch(/\d\d?[:.]05[:.]09/);
      expect(row.textContent?.replace(when, "").trim()).toBe(sentence);
    },
  );

  it.each([
    ["deleted", "Ada disconnected the session from the machine: the session was deleted."],
    [
      "stale",
      "Ada disconnected the session from the machine: the session was not used for a while.",
    ],
    [
      "taken_over",
      "Ada disconnected the session from the machine: another session took the machine over.",
    ],
    ["power_cut", "Ada disconnected the session from the machine (power_cut)."],
  ])("says why a session was disconnected: %s", async (reason, sentence) => {
    renderRecord([event({ kind: "disconnected", detail: { reason } })]);
    expect((await rows())[0]?.textContent).toContain(sentence);
  });

  it.each([
    ["exited", "System closed terminal 3: its program ended."],
    ["link_lost", "System closed terminal 3: the connection to the machine was lost."],
    ["idle", "System closed terminal 3: nobody was connected for 15 minutes."],
    ["reset", "System closed terminal 3: the playground was reset."],
    ["disconnected", "System closed terminal 3: the machine was disconnected."],
    ["power_cut", "System closed terminal 3 (power_cut)."],
  ])("says why a terminal closed: %s", async (reason, sentence) => {
    renderRecord([
      event({ actor_name: "System", kind: "terminal_closed", detail: { terminal: 3, reason } }),
    ]);
    expect((await rows())[0]?.textContent).toContain(sentence);
  });

  it("AC-21: an unknown kind is shown by its name, with actor and time", async () => {
    renderRecord([
      { ...event(), kind: "machine_painted" },
      { ...event(), kind: "toString", id: 0 },
    ]);
    const [one, two] = await rows();
    expect(one?.textContent).toContain("Ada: machine_painted");
    expect(one?.querySelector("time")).toBeTruthy();
    expect(two?.textContent).toContain("Ada: toString");
  });

  it("missing or odd detail still makes a sentence, and no other detail is shown", async () => {
    renderRecord([
      event({ id: 3, kind: "typing_allowed", detail: { note: "typed text" } }),
      event({ id: 2, kind: "terminal_opened", detail: { terminal: "x" } }),
      event({ id: 1, kind: "terminal_closed", detail: { terminal: 1, reason: "toString" } }),
    ]);
    const [one, two, three] = await rows();
    expect(one?.textContent).toContain("Ada allowed a participant to type.");
    expect(one?.textContent).not.toContain("typed text");
    expect(two?.textContent).toContain("Ada opened a terminal.");
    expect(three?.textContent).toContain("Ada closed terminal 1 (toString).");
  });

  it("a name cannot reorder the sentence around it", async () => {
    renderRecord([event({ kind: "typing_allowed", detail: { participant: "‮ecarg" } })]);
    const [row] = await rows();
    expect([...(row?.querySelectorAll("bdi") ?? [])].map((n) => n.textContent)).toEqual([
      "Ada",
      "‮ecarg",
    ]);
  });
});

describe("EventRecord: pages of it", () => {
  it("newest first; Load more adds the older ones by keyboard and ends with the last", async () => {
    const { fn } = renderRecord(page(120, 1));
    expect(await rows()).toHaveLength(50);
    expect((await rows())[0]?.textContent).toContain("Admin 120 ");

    press(await loadMore());
    await waitFor(async () => expect(await rows()).toHaveLength(100));
    expect(screen.getByRole("status").textContent).toBe("50 more events loaded.");
    expect(document.activeElement).toBe(await loadMore());

    press(await loadMore());
    await waitFor(async () => expect(await rows()).toHaveLength(120));
    expect((await rows()).at(-1)?.textContent).toContain("Admin 1 ");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    // The button that had focus is gone; focus stays here instead of falling to the page.
    const status = screen.getByRole("status");
    expect(status.textContent).toBe("All events are shown.");
    expect(document.activeElement).toBe(status);
    expect(fn.mock.calls.map(([url]) => String(url))).toEqual([
      "/api/playground/events?limit=50",
      "/api/playground/events?before=71&limit=50",
      "/api/playground/events?before=21&limit=50",
    ]);
  });

  it("a short record offers no more", async () => {
    renderRecord(page(3, 1));
    expect(await rows()).toHaveLength(3);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("a record that ends exactly with a page says so after an empty one", async () => {
    renderRecord(page(50, 1));
    press(await loadMore());
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe("All events are shown."),
    );
    expect(await rows()).toHaveLength(50);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("pressing twice loads one page", async () => {
    const { server, fn } = renderRecord(page(120, 1));
    const button = await loadMore();
    let release = () => {};
    server.hold = new Promise((resolve) => {
      release = resolve;
    });
    press(button);
    press(button);
    release();
    await waitFor(async () => expect(await rows()).toHaveLength(100));
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("focus the user moved away meanwhile is not taken back", async () => {
    const { server } = renderRecord(page(60, 1));
    const button = await loadMore();
    let release = () => {};
    server.hold = new Promise((resolve) => {
      release = resolve;
    });
    press(button);
    act(() => button.blur());
    release();
    await waitFor(async () => expect(await rows()).toHaveLength(60));
    expect(document.activeElement).toBe(document.body);
  });
});

describe("EventRecord: nothing to show", () => {
  it("an empty record says so, and only once it is known to be empty", async () => {
    renderRecord([]);
    expect(screen.queryByText("Nothing recorded yet")).toBeNull();
    expect(await screen.findByRole("heading", { name: "Nothing recorded yet" })).toBeTruthy();
    expect(screen.queryByRole("list")).toBeNull();
  });

  it("a record that could not be read says so and can be tried again", async () => {
    const { server } = renderRecord(null);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Could not load the event record.",
    );
    expect(screen.queryByText("Nothing recorded yet")).toBeNull();

    server.events = page(2, 1);
    press(screen.getByRole("button", { name: "Try again" }));
    expect(await rows()).toHaveLength(2);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("status"));
  });

  it("no network is an error too", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    render(<EventRecord />);
    expect(await screen.findByRole("alert")).toBeTruthy();
  });

  it("a failed Load more keeps what is shown and can be tried again", async () => {
    const { server } = renderRecord(page(60, 1));
    const button = await loadMore();
    const events = server.events;
    server.events = null;
    press(button);
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load more events.");
    expect(await rows()).toHaveLength(50);

    server.events = events;
    press(await loadMore());
    await waitFor(async () => expect(await rows()).toHaveLength(60));
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
