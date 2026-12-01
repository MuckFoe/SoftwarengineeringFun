import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "../api/types";
import { ShortcutsProvider } from "../shortcuts/useShortcut";
import { PlaygroundWindow } from "./PlaygroundWindow";
import type {
  PlaygroundEvent,
  PlaygroundSessionSummary,
  PlaygroundStatus,
} from "./playgroundTypes";

const ADMIN: Me = { signed_in: true, name: "Ada", roles: ["admin"], preferences: null };
const EDITOR: Me = { signed_in: true, name: "Ed", roles: ["editor"], preferences: null };

const session = (over: Partial<PlaygroundSessionSummary> = {}): PlaygroundSessionSummary => ({
  invite_id: "pg-1",
  title: "Docker playground",
  host_name: "Ada",
  last_active_at: "2026-11-30T14:05:09Z",
  live: false,
  participants: 0,
  stale: false,
  connected: false,
  ...over,
});

const UP: PlaygroundStatus = {
  configured: true,
  machine: "up",
  owner: {
    kind: "playground",
    title: "Docker playground",
    invite_id: "pg-1",
    host_name: "Ada",
    last_active_at: "2026-12-01T09:20:00Z",
  },
};

interface Server {
  me?: Me;
  status?: PlaygroundStatus | null;
  sessions?: PlaygroundSessionSummary[] | null;
  startStatus?: number;
  events?: PlaygroundEvent[] | null;
}

// Only the HTTP boundary is stubbed; `server` may be changed by a test while the page is open.
function stubServer(server: Server) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://localhost").pathname;
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (path === "/api/me") return json(server.me ?? ADMIN);
    if (path === "/api/playground/status")
      return server.status === null ? json({}, 500) : json(server.status ?? UP);
    if (path === "/api/playground/sessions" && init?.method === "POST")
      return json({ invite_id: "pg-new" }, server.startStatus ?? 201);
    if (path === "/api/playground/sessions")
      return server.sessions === null ? json({}, 500) : json(server.sessions ?? []);
    if (path === "/api/playground/events")
      return server.events === null ? json({}, 500) : json(server.events ?? []);
    return json({ error: "not_found" }, 404);
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

function Where() {
  return <output aria-label="location">{useLocation().pathname}</output>;
}

function renderWindow(server: Server = {}) {
  const fetchMock = stubServer(server);
  render(
    <ShortcutsProvider>
      <MemoryRouter initialEntries={["/playground"]}>
        <Routes>
          <Route path="/playground" element={<PlaygroundWindow />} />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </ShortcutsProvider>,
  );
  return fetchMock;
}

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 0)));
const startButton = () => screen.findByRole("button", { name: "Start session" });
const playgroundCalls = (fn: ReturnType<typeof stubServer>) =>
  fn.mock.calls.filter(([url]) => String(url).includes("/playground"));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("PlaygroundWindow: starting", () => {
  it("AC-1: an admin starts a session and lands on it", async () => {
    const fn = renderWindow();
    fireEvent.click(await startButton());
    await waitFor(() =>
      expect(screen.getByLabelText("location").textContent).toBe("/playground/s/pg-new"),
    );
    const posts = fn.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts.map(([url]) => String(url))).toEqual(["/api/playground/sessions"]);
  });

  it("starting twice in a row creates one session", async () => {
    const fn = renderWindow();
    const button = await startButton();
    fireEvent.click(button);
    fireEvent.click(button);
    await screen.findByLabelText("location");
    expect(fn.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("a refused start is said and can be retried", async () => {
    const server: Server = { startStatus: 500 };
    renderWindow(server);
    fireEvent.click(await startButton());
    expect((await screen.findByRole("alert")).textContent).toContain("Could not start a session.");

    server.startStatus = 201;
    fireEvent.click(await startButton());
    expect(await screen.findByLabelText("location")).toBeTruthy();
  });
});

describe("PlaygroundWindow: who may open it", () => {
  it.each([
    ["an editor", EDITOR],
    ["an account without roles", { ...EDITOR, roles: [] }],
  ])("AC-23: %s gets the forbidden page and nothing is requested", async (_, me) => {
    const fn = renderWindow({ me, sessions: [session()] });
    expect(await screen.findByRole("heading", { name: "You can't do this" })).toBeTruthy();
    expect(screen.queryByText("Docker playground")).toBeNull();
    expect(screen.queryByRole("button", { name: "Start session" })).toBeNull();
    await settle();
    expect(playgroundCalls(fn)).toEqual([]);
  });

  it("AC-23: while the sign-in is being checked nothing is requested", async () => {
    const fn = vi.fn(() => new Promise<Response>(() => {}));
    vi.stubGlobal("fetch", fn);
    render(
      <ShortcutsProvider>
        <MemoryRouter>
          <PlaygroundWindow />
        </MemoryRouter>
      </ShortcutsProvider>,
    );
    await settle();
    expect(fn.mock.calls.length).toBeGreaterThan(0);
    expect(playgroundCalls(fn as unknown as ReturnType<typeof stubServer>)).toEqual([]);
  });
});

describe("PlaygroundWindow: the list", () => {
  it("names each session with its host and its live, connected and stale state", async () => {
    renderWindow({
      sessions: [
        session({ invite_id: "pg-1", live: true, participants: 2, connected: true }),
        session({ invite_id: "pg-2", host_name: "Grace", live: true, participants: 1 }),
        session({ invite_id: "pg-3", host_name: "Linus", stale: true }),
      ],
    });
    const first = await screen.findByRole("link", {
      name: /^Docker playground, hosted by Ada, Live, 2 people, connected to the machine, last active /,
    });
    expect(first.getAttribute("href")).toBe("/playground/s/pg-1");
    expect(
      screen.getByRole("link", {
        name: /^Docker playground, hosted by Grace, Live, 1 person, last active /,
      }),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", {
        name: /^Docker playground, hosted by Linus, idle, stale, last active /,
      }),
    ).toBeTruthy();

    const [one, two, three] = screen.getAllByRole("row").slice(1);
    if (!one || !two || !three) throw new Error("three rows expected");
    expect(within(one).getByText("Live")).toBeTruthy();
    expect(within(one).getByText("2 people")).toBeTruthy();
    expect(within(one).getByText("Connected")).toBeTruthy();
    expect(within(two).queryByText("Connected")).toBeNull();
    expect(within(three).getByText("Stale")).toBeTruthy();
    expect(within(three).getByText("Idle")).toBeTruthy();
  });

  it("AC-33: two sessions of one host are told apart by their last activity", async () => {
    const [early, late] = ["2026-11-30T14:05:09Z", "2026-12-01T09:20:00Z"];
    renderWindow({
      sessions: [
        session({ invite_id: "pg-1", last_active_at: late }),
        session({ invite_id: "pg-2", last_active_at: early }),
      ],
    });
    expect(await screen.findByRole("columnheader", { name: "Last activity" })).toBeTruthy();
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.querySelector("time")?.dateTime)).toEqual([late, early]);
    expect(rows[0]?.querySelector("time")?.textContent).toContain("2026");
    const names = screen.getAllByRole("link", { name: /^Docker playground, hosted by Ada, idle/ });
    expect(new Set(names.map((l) => l.getAttribute("aria-label"))).size).toBe(2);
  });

  it("an empty list says so, and only once it is known to be empty", async () => {
    renderWindow();
    await startButton();
    expect(await screen.findByRole("heading", { name: "No playground sessions yet" })).toBeTruthy();
    cleanup();

    renderWindow({ sessions: null });
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Could not load playground sessions.",
    );
    expect(screen.queryByText("No playground sessions yet")).toBeNull();
  });

  it("FR-20: the list works when the machine's status cannot be read", async () => {
    renderWindow({ status: null, sessions: [session()] });
    expect(await screen.findByText("Could not check the playground machine.")).toBeTruthy();
    expect(await screen.findByText("Docker playground")).toBeTruthy();
    expect(await startButton()).toBeTruthy();
  });
});

describe("PlaygroundWindow: machine status", () => {
  it.each<[string, PlaygroundStatus, string]>([
    [
      "AC-20 not configured",
      { configured: false, machine: "down", owner: null },
      "The playground machine is not configured. Sessions open, but none can connect to it.",
    ],
    [
      "AC-20 not reachable",
      { ...UP, machine: "down" },
      "The playground machine cannot be reached right now. Trying again.",
    ],
    ["connecting", { ...UP, machine: "connecting" }, "Connecting to the playground machine…"],
    [
      "up, owned by a playground session",
      UP,
      "Docker playground, hosted by Ada, is connected to the playground machine.",
    ],
    [
      "up, owned by a presentation",
      {
        ...UP,
        owner: {
          kind: "presentation",
          title: "Images",
          invite_id: "pr-1",
          host_name: null,
          last_active_at: null,
        },
      },
      "Images (presentation) is connected to the playground machine.",
    ],
    [
      "no session wants the machine, which is not a fault",
      { configured: true, machine: "down", owner: null },
      "No session is connected to the playground machine.",
    ],
  ])("%s is said in words", async (_, status, words) => {
    renderWindow({ status });
    expect((await screen.findByText(words)).closest('[role="status"]')).toBeTruthy();
    expect(await startButton()).toBeTruthy();
  });

  it("AC-20: the status and the list follow on their own", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const server: Server = { status: { ...UP, machine: "down" }, sessions: [session()] };
    renderWindow(server);
    await screen.findByText(/cannot be reached/);

    server.status = UP;
    server.sessions = [session({ live: true, participants: 1 })];
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(await screen.findByText(/is connected to the playground machine/)).toBeTruthy();
    expect(screen.getByText("1 person")).toBeTruthy();
    expect(screen.queryByText(/cannot be reached/)).toBeNull();
  });
});

describe("PlaygroundWindow: the event record", () => {
  const recorded: PlaygroundEvent = {
    id: 7,
    at: "2026-11-30T14:05:09Z",
    actor_name: "Ada",
    kind: "reset",
    detail: {},
    session_id: "7b1f2f0e-0000-4000-8000-000000000001",
    session_host: "Ada",
    session_started_at: "2026-11-30T14:00:00Z",
  };
  const eventCalls = (fn: ReturnType<typeof stubServer>) =>
    playgroundCalls(fn).filter(([url]) => String(url).includes("/events"));

  it("AC-21: an admin opens it by keyboard; it is read when opened, and again next time", async () => {
    const fn = renderWindow({ sessions: [session()], events: [recorded] });
    const tab = await screen.findByRole("tab", { name: "Sessions", selected: true });
    expect(await screen.findByRole("table", { name: "Playground sessions" })).toBeTruthy();
    expect(eventCalls(fn)).toHaveLength(0);

    tab.focus();
    fireEvent.keyDown(tab, { key: "ArrowRight" });
    expect(document.activeElement).toBe(
      screen.getByRole("tab", { name: "Event record", selected: true }),
    );
    const panel = screen.getByRole("tabpanel", { name: "Event record" });
    expect(await within(panel).findByText(/reset the playground/)).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
    expect(await startButton()).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Sessions" }));
    expect(screen.getByRole("table", { name: "Playground sessions" })).toBeTruthy();
    fireEvent.click(screen.getByRole("tab", { name: "Event record" }));
    await waitFor(() => expect(eventCalls(fn)).toHaveLength(2));
  });

  it("a record that cannot be read leaves the sessions usable", async () => {
    renderWindow({ sessions: [session()], events: null });
    fireEvent.click(await screen.findByRole("tab", { name: "Event record" }));
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Could not load the event record.",
    );
    fireEvent.click(screen.getByRole("tab", { name: "Sessions" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Docker playground")).toBeTruthy();
  });
});
