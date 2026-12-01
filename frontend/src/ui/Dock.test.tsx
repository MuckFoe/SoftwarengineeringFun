import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Dock, type DockItem } from "./Dock";
import css from "./Dock.module.css?raw";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
});

const stripped = css.replace(/\/\*[\s\S]*?\*\//g, "");

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>;
}

function mount(path: string, disabled: Partial<Record<DockItem["key"], string>> = {}) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Dock disabled={disabled} />
      <Where />
    </MemoryRouter>,
  );
}

describe("Dock", () => {
  it("lists five areas with the current one marked (FR-16)", () => {
    mount("/learn/x");
    const nav = screen.getByRole("navigation", { name: "Areas" });
    const links = nav.querySelectorAll("a");
    expect([...links].map((a) => a.textContent)).toEqual([
      "Home",
      "Problems",
      "Learn",
      "Present",
      "Games",
    ]);
    expect([...links].map((a) => a.getAttribute("aria-current"))).toEqual([
      null,
      null,
      "page",
      null,
      null,
    ]);
  });

  it("marks Home for the root route and navigates on activation (spec 017 FR-13)", () => {
    mount("/");
    expect(screen.getByRole("link", { name: "Home" }).getAttribute("aria-current")).toBe("page");
    fireEvent.click(screen.getByRole("link", { name: "Games" }));
    expect(screen.getByTestId("where").textContent).toBe("/games");
    fireEvent.click(screen.getByRole("link", { name: "Home" }));
    expect(screen.getByTestId("where").textContent).toBe("/");
  });

  it("renders a disabled item as non-link with a described reason (FR-16 guest)", () => {
    mount("/", { present: "Sign in to present" });
    expect(screen.queryByRole("link", { name: "Present" })).toBeNull();
    const el = screen.getByText("Present").closest("[aria-disabled]") as HTMLElement;
    expect(el.getAttribute("aria-disabled")).toBe("true");
    expect(el.tagName).not.toBe("A");
    expect(el.getAttribute("title")).toBe("Sign in to present");
    const id = el.getAttribute("aria-describedby") ?? "";
    expect(document.getElementById(id)?.textContent).toBe("Sign in to present");
    fireEvent.click(el);
    expect(screen.getByTestId("where").textContent).toBe("/");
  });

  it("keeps an aria-label on every item and hides labels when narrow (FR-16)", () => {
    mount("/", { learn: "Sign in" });
    for (const n of ["Home", "Problems", "Learn", "Present", "Games"]) {
      expect(document.querySelector(`[aria-label="${n}"]`), n).not.toBeNull();
    }
    expect(stripped).toMatch(/@media \(max-width: 640px\)/);
    expect(stripped).toMatch(/\.label\s*\{[^}]*display:\s*none/);
    expect(stripped).toMatch(/\.dock:hover/);
  });

  it("is a fixed centred pill at the dock layer using tokens", () => {
    expect(stripped).toMatch(/position:\s*fixed/);
    expect(stripped).toMatch(/z-index:\s*var\(--z-dock\)/);
    expect(stripped).toMatch(/border-radius:\s*var\(--radius-pill\)/);
    expect(stripped).toMatch(/height:\s*var\(--dock-height\)/);
  });
});

/** The server's answer to who is looking; `null` is a server that cannot be asked. */
function stubMe(me: { signed_in: boolean; name?: string; roles: string[] } | null) {
  const fn = vi.fn(async (_input: RequestInfo | URL) =>
    me === null
      ? new Response("{}", { status: 500 })
      : new Response(JSON.stringify(me), { status: 200 }),
  );
  vi.stubGlobal("fetch", fn);
  return fn;
}

const ADMIN = { signed_in: true, name: "Ada", roles: ["editor", "admin"] };
const EDITOR = { signed_in: true, name: "Ed", roles: ["editor"] };
const SIGNED_OUT = { signed_in: false, roles: [] };
const REASON = "Only admins can start a playground";

const entry = () => document.querySelector('[aria-label="Playground"]');

/** Lets the answer about the viewer arrive and the dock render it. */
async function settled(fetched: ReturnType<typeof stubMe>) {
  await waitFor(() => expect(fetched).toHaveBeenCalled());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function expectDisabled() {
  await waitFor(() => expect(entry()).not.toBeNull());
  const el = entry() as HTMLElement;
  expect(screen.queryByRole("link", { name: "Playground" })).toBeNull();
  expect(el.getAttribute("aria-disabled")).toBe("true");
  const id = el.getAttribute("aria-describedby") ?? "";
  expect(document.getElementById(id)?.textContent).toBe(REASON);
  expect(el.getAttribute("title")).toBe(REASON);
  fireEvent.click(el);
  expect(screen.getByTestId("where").textContent).not.toBe("/playground");
}

describe("Dock: the playground entry (023 AC-23, FR-23)", () => {
  it("an admin gets a link to the area, current there and in its sessions", async () => {
    stubMe(ADMIN);
    mount("/");
    fireEvent.click(await screen.findByRole("link", { name: "Playground" }));
    expect(screen.getByTestId("where").textContent).toBe("/playground");
    expect(entry()?.getAttribute("aria-current")).toBe("page");
    expect(entry()?.querySelector('[data-icon="container"]')).not.toBeNull();
    cleanup();
    mount("/playground/s/abc");
    const link = await screen.findByRole("link", { name: "Playground" });
    expect(link.getAttribute("aria-current")).toBe("page");
  });

  it("a non-admin account gets it disabled, with the reason", async () => {
    stubMe(EDITOR);
    mount("/");
    await expectDisabled();
  });

  it("a guest gets it disabled, with the reason", async () => {
    stubMe(SIGNED_OUT);
    localStorage.setItem("present:inv", JSON.stringify({ name: "G", rejoin_token: "t" }));
    mount("/present/s/inv");
    await expectDisabled();
  });

  it("a chess invitee gets none, joined or still opening the invite", async () => {
    const fetched = stubMe(SIGNED_OUT);
    mount("/games/chess/s/inv");
    await settled(fetched);
    expect(entry()).toBeNull();
    expect(document.body.textContent).not.toMatch(/playground/i);
    cleanup();
    localStorage.setItem("chess:inv", "raw-token");
    mount("/");
    await settled(fetched);
    expect(entry()).toBeNull();
    expect(document.body.textContent).not.toMatch(/playground/i);
  });

  it("an account in a chess game is an account, not an invitee", async () => {
    stubMe(EDITOR);
    localStorage.setItem("chess:inv", "raw-token");
    mount("/games/chess/s/inv");
    await expectDisabled();
  });

  it("shows nothing until, or unless, the viewer is known", async () => {
    const fetched = stubMe(null);
    mount("/");
    expect(entry()).toBeNull();
    await settled(fetched);
    expect(entry()).toBeNull();
    expect(screen.getByRole("link", { name: "Games" })).toBeTruthy();
  });

  it("looks disabled however the dock was opened, keyboard focus included", () => {
    expect(stripped).toMatch(/\.dock:has\(:focus-visible\) \.disabled[^}]*opacity:\s*0\.5/);
  });
});
