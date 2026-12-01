import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function stubServer(roles: string[] = ["editor"]) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/api/me") {
      return json(200, { signed_in: true, name: "user1", roles });
    }
    if (url.pathname === "/api/problems") return json(200, []);
    if (url.pathname === "/api/problems/abc/edit") {
      return json(200, {
        id: "abc",
        title: "Existing problem",
        description: "d",
        signature: "def f() -> int",
        tests: [],
      });
    }
    if (url.pathname === "/api/sessions/abc") return json(404, { error: "not_found" });
    return json(404, { error: "not_found" });
  });
  vi.stubGlobal("fetch", fn);
}

function renderRoute(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
  document.documentElement.removeAttribute("data-appearance");
});

/** A stand-in OS colour scheme: `prefers-color-scheme: dark` that tests can flip. */
function stubOsScheme(dark: boolean) {
  const listeners = new Set<(e: MediaQueryListEvent) => void>();
  const media = {
    get matches() {
      return dark;
    },
    media: "(prefers-color-scheme: dark)",
    addEventListener: (_: string, l: (e: MediaQueryListEvent) => void) => listeners.add(l),
    removeEventListener: (_: string, l: (e: MediaQueryListEvent) => void) => listeners.delete(l),
  };
  vi.stubGlobal("matchMedia", () => media);
  return (next: boolean) => {
    dark = next;
    act(() => {
      for (const l of listeners) l({ matches: next } as MediaQueryListEvent);
    });
  };
}

const appearance = () => document.documentElement.getAttribute("data-appearance");

describe("App routing", () => {
  it("/present renders the presentation library (spec 013)", async () => {
    stubServer();
    renderRoute("/present");
    expect(await screen.findByRole("toolbar", { name: "Present" })).toBeTruthy();
  });

  it("/present/s/:invite renders the presentation session window (spec 013)", async () => {
    stubServer();
    renderRoute("/present/s/abc");
    // The stub has no such session, so the session window says so.
    expect(await screen.findByText("Session not found")).toBeTruthy();
  });

  it("/playground is the playground area, for admins only (spec 023 AC-23)", async () => {
    stubServer(["admin"]);
    renderRoute("/playground");
    expect(await screen.findByRole("toolbar", { name: "Playground" })).toBeTruthy();
    cleanup();

    stubServer(["editor"]);
    renderRoute("/playground");
    expect(await screen.findByRole("heading", { name: "You can't do this" })).toBeTruthy();
  });

  it("/problems renders ProblemsWindow with no sheet open", async () => {
    stubServer();
    renderRoute("/problems");

    expect(await screen.findByRole("toolbar", { name: "Problems" })).toBeTruthy();
    expect(screen.getByRole("searchbox", { name: "Search problems" })).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("/problems/new opens ProblemsWindow with the new-problem sheet open (FR-8)", async () => {
    stubServer();
    renderRoute("/problems/new");

    const dialog = await screen.findByRole("dialog", { name: "New problem" });
    expect(dialog.hasAttribute("open")).toBe(true);
    expect(screen.getByRole("toolbar", { name: "Problems", hidden: true })).toBeTruthy();
  });

  it("/problems/:id/edit opens ProblemsWindow with that problem's edit sheet open (FR-8)", async () => {
    stubServer();
    renderRoute("/problems/abc/edit");

    const dialog = await screen.findByRole("dialog", { name: "Edit problem" });
    expect(dialog.hasAttribute("open")).toBe(true);
    expect(await screen.findByDisplayValue("Existing problem")).toBeTruthy();
    expect(screen.getByRole("toolbar", { name: "Problems", hidden: true })).toBeTruthy();
  });

  it("the deep links still need the editor role (spec 001 FR-2a)", async () => {
    for (const path of ["/problems/new", "/problems/abc/edit"]) {
      stubServer([]);
      renderRoute(path);

      expect(await screen.findByRole("heading", { name: "You can't do this" })).toBeTruthy();
      expect(screen.queryByRole("dialog")).toBeNull();
      cleanup();
    }
  });

  it("/s/:invite renders SessionWindow", async () => {
    stubServer();
    renderRoute("/s/abc");

    expect(await screen.findByText("Session not found")).toBeTruthy();
  });

  it("an unknown path renders NotFound", async () => {
    stubServer();
    renderRoute("/nope");

    expect(await screen.findByRole("heading", { name: "Page not found" })).toBeTruthy();
  });
});

describe("App shell (spec 003)", () => {
  it("FR-19: the shortcut-list combo opens the list on any screen", async () => {
    stubServer();
    renderRoute("/problems");
    await screen.findByRole("toolbar", { name: "Problems" });
    expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull();

    fireEvent.keyDown(window, { key: "?", code: "Slash", ctrlKey: true, shiftKey: true });

    const list = await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
    expect(list.textContent).toContain("Run code");
    expect(list.textContent).toContain("Check solution");
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull();
  });

  it("FR-5: with no stored choice the app follows the OS, live", async () => {
    stubServer();
    const setOs = stubOsScheme(true);
    renderRoute("/nope");
    await screen.findByRole("heading", { name: "Page not found" });
    expect(appearance()).toBe("dark");

    setOs(false);
    expect(appearance()).toBe("light");
  });

  it("FR-6: a Light choice holds when the OS changes, on every screen at once", async () => {
    stubServer();
    const setOs = stubOsScheme(true);
    renderRoute("/problems");
    await screen.findByRole("toolbar", { name: "Problems" });

    fireEvent.click(screen.getByRole("button", { name: "Appearance" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "Light" }));
    expect(appearance()).toBe("light");
    setOs(false);
    setOs(true);
    expect(appearance()).toBe("light");

    fireEvent.click(screen.getByRole("button", { name: "Appearance" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "System" }));
    expect(appearance()).toBe("dark");
  });
});

describe("games routes (spec 014)", () => {
  it("/games renders the games window", async () => {
    stubServer();
    renderRoute("/games");
    expect(await screen.findByRole("heading", { name: "Games" })).toBeTruthy();
  });

  it("/games/chess/s/:invite renders the chess session window", async () => {
    stubServer();
    renderRoute("/games/chess/s/abc");
    expect(await screen.findByText("This session no longer exists")).toBeTruthy();
  });
});

describe("App dock (016 FR-16)", () => {
  it.each([
    ["/", "Home"],
    ["/learn", "Learn"],
    ["/present", "Present"],
    ["/games", "Games"],
    ["/nowhere", null],
  ])("mounts the dock once on %s", async (path, current) => {
    stubServer();
    renderRoute(path);
    const nav = await screen.findByRole("navigation", { name: "Areas" });
    expect(screen.getAllByRole("navigation", { name: "Areas" })).toHaveLength(1);
    expect(nav.querySelectorAll("a")).toHaveLength(5);
    const cur = nav.querySelector('[aria-current="page"]');
    expect(cur?.getAttribute("aria-label") ?? null).toBe(current);
  });

  it("disables only the playground for a guest: every other area is reachable (023 AC-23)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input) === "/api/me" ? json(200, { signed_in: false, roles: [] }) : json(200, []),
      ),
    );
    renderRoute("/games");
    const nav = await screen.findByRole("navigation", { name: "Areas" });
    await waitFor(() =>
      expect(
        [...nav.querySelectorAll('[aria-disabled="true"]')].map((el) =>
          el.getAttribute("aria-label"),
        ),
      ).toEqual(["Playground"]),
    );
  });
});

describe("Home landing (spec 017)", () => {
  const user = { first_name: "Ada", display_name: null, username: "ada" };
  const idle = {
    id: "internal-1",
    invite_id: "abc",
    kind: "coding",
    title: "Two sum",
    host: { id: "h", name: "Ada" },
    live: false,
    participant_count: 0,
    participants: [],
    last_active_at: null,
    has_preview: false,
  };

  function stubHome(snapshot: unknown, signedIn = true, homeStatus = 200) {
    const fn = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/me") {
        return json(
          200,
          signedIn
            ? { signed_in: true, name: "ada", roles: ["editor"] }
            : { signed_in: false, name: null, roles: [] },
        );
      }
      if (url.pathname === "/api/home") return json(homeStatus, snapshot);
      if (url.pathname === "/api/problems") return json(200, []);
      if (url.pathname === "/api/me/sessions") return json(200, []);
      return json(404, { error: "not_found" });
    });
    vi.stubGlobal("fetch", fn);
    return fn;
  }

  const snapshot = (over: object = {}) => ({
    user,
    live_participant_count: 1,
    sessions: [idle],
    idle_total: 1,
    games: [],
    ...over,
  });

  it("FR-10: / shows the tiles, and an idle tile opens the session as the old list did", async () => {
    stubHome(snapshot());
    renderRoute("/");
    fireEvent.click(await screen.findByRole("button", { name: /Two sum, hosted by Ada/ }));
    expect(await screen.findByText("Session not found")).toBeTruthy();
  });

  it("FR-10: Show more reaches the full sessions list on the profile", async () => {
    stubHome(snapshot({ idle_total: 9 }));
    renderRoute("/");
    fireEvent.click(await screen.findByRole("button", { name: /Show more/ }));
    expect(await screen.findByRole("heading", { name: "Sessions" })).toBeTruthy();
  });

  it("FR-2: Start session leads to the problem library, where a session is started", async () => {
    stubHome(snapshot());
    renderRoute("/");
    fireEvent.click(await screen.findByRole("button", { name: /Start session/ }));
    expect(await screen.findByRole("searchbox", { name: "Search problems" })).toBeTruthy();
  });

  it("FR-11: a chess invitee sends the rejoin token and sees only the game tile", async () => {
    localStorage.setItem("chess:inv1", "raw-token");
    const fn = stubHome(
      snapshot({
        live_participant_count: null,
        sessions: [],
        idle_total: 0,
        games: [
          {
            id: "g1",
            invite_id: "inv1",
            title: "Chess",
            opponent: null,
            status: "waiting",
            turn: "none",
            fen: "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
          },
        ],
      }),
      false,
    );
    renderRoute("/");
    expect(await screen.findByRole("button", { name: /Chess/ })).toBeTruthy();
    expect(screen.queryByText("Two sum")).toBeNull();
    const call = fn.mock.calls.find(([u]) => String(u).endsWith("/api/home"));
    expect(new Headers(call?.[1]?.headers).get("X-Rejoin-Token")).toBe("raw-token");
  });

  it("a visitor with no account and no token gets the empty home, not the library (FR-12)", async () => {
    stubHome({ error: "unauthorized" }, false, 401);
    renderRoute("/");
    expect(await screen.findByRole("heading", { level: 1, name: /^Good / })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Start session" })).toBeTruthy();
    expect(screen.queryByRole("searchbox", { name: "Search problems" })).toBeNull();
  });
});
