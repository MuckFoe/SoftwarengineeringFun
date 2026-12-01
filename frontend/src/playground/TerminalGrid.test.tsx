import { readFileSync } from "node:fs";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { type ComponentProps, createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TerminalState } from "./playgroundState";
import type { PlaygroundParticipant, TerminalFrame } from "./playgroundTypes";
import { TerminalGrid, type TerminalGridHandle } from "./TerminalGrid";

// Spec 023 task 21: FR-8, FR-12. The real TerminalPanel and xterm run here; only what jsdom
// lacks (layout, observers, media queries) is supplied.

type Frame = Pick<TerminalFrame, "kind" | "data">;
type Props = ComponentProps<typeof TerminalGrid>;

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
      unobserve() {}
    },
  );
  vi.stubGlobal("matchMedia", (media: string) => ({
    matches: false,
    media,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return (this.textContent?.length ?? 0) * 10;
  });
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(20);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const term = (n: number, over: Partial<TerminalState> = {}): TerminalState => ({
  n,
  name: `Terminal ${n}`,
  open: true,
  size: null,
  closedReason: null,
  ...over,
});

const list = (count: number) => Array.from({ length: count }, (_, i) => term(i + 1));

const person = (id: string, name: string): PlaygroundParticipant => ({
  id,
  name,
  color: 0,
  signed_in: true,
  role: "admin",
});

async function setup(over: Partial<Props> = {}) {
  const listeners = new Map<number, Set<(f: Frame) => void>>();
  const subscribe = vi.fn((n: number, l: (f: Frame) => void) => {
    const set = listeners.get(n) ?? new Set();
    listeners.set(n, set.add(l));
    return () => set.delete(l);
  });
  let props: Props = {
    youId: "a",
    isTypist: true,
    canType: true,
    terminals: list(2),
    participants: [person("a", "Ada"), person("b", "Bob")],
    typing: [],
    error: null,
    subscribe,
    onOpen: vi.fn(),
    onClose: vi.fn(),
    onRename: vi.fn(),
    onInput: vi.fn(),
    onResize: vi.fn(),
    onLeave: vi.fn(),
    announce: vi.fn(),
    ...over,
  };
  const ref = createRef<TerminalGridHandle>();
  const ui = () => <TerminalGrid ref={ref} {...props} />;
  const view = render(ui());
  const loaded = () =>
    waitFor(() =>
      expect(view.container.querySelectorAll(".xterm-helper-textarea[aria-label]").length).toBe(
        props.terminals.length,
      ),
    );
  await loaded();
  return {
    fns: props,
    ref,
    subscribe,
    send: async (n: number, text: string) => {
      act(() => {
        for (const l of listeners.get(n) ?? [])
          l({ kind: "output", data: new TextEncoder().encode(text) });
      });
      await act(() => new Promise((r) => setTimeout(r, 60)));
    },
    rerender: async (next: Partial<Props>) => {
      props = { ...props, ...next };
      view.rerender(ui());
      await loaded();
    },
  };
}

const shown = () =>
  screen
    .getAllByRole("region", { name: /^Terminal \d$/ })
    .map((r) => r.ariaLabel ?? r.getAttribute("aria-label"));
const tab = (name: string) => screen.getByRole("tab", { name });
const choose = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));
const input = (name: RegExp) => screen.getByRole("textbox", { name });
const f6 = (el: Element, shiftKey = false) =>
  fireEvent.keyDown(el, { key: "F6", keyCode: 117, shiftKey });
const openButton = () => screen.getByRole("button", { name: "Open terminal" }) as HTMLButtonElement;

describe("showing terminals (FR-8, AC-8)", () => {
  it("shows one at a time, chosen by its tab, by mouse or keyboard", async () => {
    await setup({ terminals: list(3) });
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
      "Terminal 1",
      "Terminal 2",
      "Terminal 3",
    ]);
    expect(shown()).toEqual(["Terminal 1"]);
    fireEvent.click(tab("Terminal 2"));
    expect(shown()).toEqual(["Terminal 2"]);
    fireEvent.keyDown(tab("Terminal 2"), { key: "ArrowRight" });
    expect(shown()).toEqual(["Terminal 3"]);
    expect(document.activeElement).toBe(tab("Terminal 3"));
  });

  it("shows up to 4 side by side, in order, and back", async () => {
    await setup({ terminals: list(4) });
    choose("Side by side");
    expect(shown()).toEqual(["Terminal 1", "Terminal 2", "Terminal 3", "Terminal 4"]);
    choose("Single");
    expect(shown()).toEqual(["Terminal 1"]);
  });

  it("keeps each terminal's content and number across switching", async () => {
    const { send, subscribe } = await setup();
    await send(2, "from two");
    const before = document.querySelectorAll(".xterm");
    choose("Side by side");
    fireEvent.click(tab("Terminal 2"));
    choose("Single");
    expect(shown()).toEqual(["Terminal 2"]);
    await send(1, "from one");
    expect(screen.getByRole("region", { name: "Terminal 2" }).textContent).toContain("from two");
    fireEvent.click(tab("Terminal 1"));
    const one = screen.getByRole("region", { name: "Terminal 1" });
    expect(one.textContent).toContain("from one");
    expect(one.textContent).not.toContain("from two");
    expect([...document.querySelectorAll(".xterm")]).toEqual([...before]);
    expect(subscribe).toHaveBeenCalledTimes(2);
  });

  it("sends input of each terminal under its number", async () => {
    const { fns } = await setup();
    choose("Side by side");
    fireEvent.keyDown(input(/Terminal 2/), { key: "Escape", keyCode: 27 });
    expect(vi.mocked(fns.onInput).mock.calls).toEqual([[2, "\x1b"]]);
  });

  it("a terminal that is not shown never resizes the shared one", async () => {
    const style = document.createElement("style");
    style.textContent = "[data-terminal-host] { width: 400px; height: 200px; }";
    document.head.append(style);
    const { fns } = await setup();
    const resized = () => new Set(vi.mocked(fns.onResize).mock.calls.map((c) => c[0]));
    await waitFor(() => expect(resized()).toEqual(new Set([1])));
    choose("Side by side");
    act(() => input(/Terminal 2/).focus());
    expect(resized()).toEqual(new Set([1, 2]));
    style.remove();
  });

  it("says who else types, in their terminal only", async () => {
    await setup({
      typing: [
        { n: 2, participant_id: "b" },
        { n: 2, participant_id: "a" },
      ],
    });
    choose("Side by side");
    const two = screen.getByRole("region", { name: "Terminal 2" });
    expect(within(two).getByText("Bob is typing")).toBeTruthy();
    expect(screen.getAllByText(/typing$/)).toHaveLength(1);
  });

  it("keeps someone's view when another opens a terminal, and falls back when theirs goes", async () => {
    const { rerender } = await setup({ terminals: list(2) });
    fireEvent.click(tab("Terminal 2"));
    await rerender({ terminals: list(3) });
    expect(shown()).toEqual(["Terminal 2"]);
    await rerender({ terminals: [term(1), term(3)] });
    expect(shown()).toEqual(["Terminal 1"]);
  });

  it("without terminals, says so to a watcher and offers one to a typist", async () => {
    const { fns, rerender } = await setup({ terminals: [], isTypist: false, canType: false });
    expect(screen.getByRole("heading", { name: "No terminals" })).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    await rerender({ isTypist: true, canType: false });
    expect(screen.queryByText("Open a terminal to work on the machine.")).toBeNull();
    await rerender({ isTypist: true, canType: true });
    expect(screen.getByText("Open a terminal to work on the machine.")).toBeTruthy();
    fireEvent.click(openButton());
    expect(fns.onOpen).toHaveBeenCalledTimes(1);
  });
});

describe("opening and the limit (FR-8, AC-8)", () => {
  it("a typist opens one, and is taken to it", async () => {
    const { fns, rerender } = await setup({ terminals: list(1) });
    openButton().focus();
    fireEvent.click(openButton());
    expect(fns.onOpen).toHaveBeenCalledTimes(1);
    await rerender({ terminals: list(2) });
    expect(shown()).toEqual(["Terminal 2"]);
    expect(document.activeElement).toBe(input(/Terminal 2/));
  });

  it("does not pull someone who moved on back to it", async () => {
    const { rerender } = await setup({ terminals: list(1) });
    openButton().focus();
    fireEvent.click(openButton());
    tab("Terminal 1").focus();
    await rerender({ terminals: list(2) });
    expect(document.activeElement).toBe(tab("Terminal 1"));
  });

  it("at 4 the button is disabled, with the limit as its reason", async () => {
    const { rerender } = await setup({ terminals: list(3) });
    expect(openButton().disabled).toBe(false);
    expect(screen.queryByText(/limit/)).toBeNull();
    await rerender({ terminals: list(4) });
    expect(openButton().disabled).toBe(true);
    const reason = screen.getByText(/at most 4 terminals/i);
    expect(openButton().getAttribute("aria-describedby")).toBe(reason.id);
  });

  it("a closed terminal does not count", async () => {
    await setup({ terminals: [...list(3), term(4, { open: false })] });
    expect(openButton().disabled).toBe(false);
  });

  it("shows the server's terminal_limit, announces it once, and drops it when one closes", async () => {
    const { fns, rerender } = await setup({ terminals: list(3) });
    const error = { type: "error", code: "terminal_limit" } as const;
    await rerender({ error });
    expect(screen.getByText(/at most 4 terminals/i)).toBeTruthy();
    expect(fns.announce).toHaveBeenCalledTimes(1);
    expect(vi.mocked(fns.announce).mock.calls[0]?.[0]).toMatch(/at most 4 terminals/i);
    await rerender({ terminals: [...list(2), term(3, { open: false })] });
    expect(screen.queryByText(/at most 4 terminals/i)).toBeNull();
    expect(screen.queryByText(/\[object/)).toBeNull();
  });

  it("another refusal is not shown as the limit", async () => {
    const { rerender } = await setup({ terminals: list(2) });
    await rerender({ error: { type: "error", code: "forbidden" } });
    expect(screen.queryByText(/at most 4/i)).toBeNull();
  });

  it("without the machine a typist cannot open, and is told why", async () => {
    await setup({ canType: false });
    expect(openButton().disabled).toBe(true);
    expect(screen.getByText(/machine is not connected/i).id).toBe(
      openButton().getAttribute("aria-describedby"),
    );
  });
});

describe("renaming and closing", () => {
  it("renames the terminal shown", async () => {
    const { fns, rerender } = await setup();
    fireEvent.click(tab("Terminal 2"));
    fireEvent.click(screen.getByRole("button", { name: "Rename Terminal 2" }));
    const field = screen.getByLabelText("Name") as HTMLInputElement;
    expect(field.value).toBe("Terminal 2");
    fireEvent.change(field, { target: { value: "   " } });
    const save = screen.getByRole("button", { name: "Rename" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(field, { target: { value: "  server " } });
    fireEvent.click(save);
    expect(vi.mocked(fns.onRename).mock.calls).toEqual([[2, "server"]]);
    expect(screen.queryByRole("dialog")).toBeNull();
    await rerender({ terminals: [term(1), term(2, { name: "server" })] });
    expect(tab("server").getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("textbox", { name: "server" })).toBeTruthy();
  });

  it("an open rename is dropped when the permission goes or the terminal closes", async () => {
    const { rerender } = await setup();
    const ask = () => fireEvent.click(screen.getByRole("button", { name: "Rename Terminal 1" }));
    ask();
    await rerender({ isTypist: false, canType: false });
    expect(screen.queryByLabelText("Name")).toBeNull();
    await rerender({ isTypist: true, canType: true });
    expect(screen.queryByLabelText("Name")).toBeNull();
    ask();
    await rerender({ terminals: [term(1, { open: false }), term(2)] });
    expect(screen.queryByLabelText("Name")).toBeNull();
  });

  it("closes the terminal shown, or the one last used side by side, and keeps the focus", async () => {
    const { fns, rerender } = await setup();
    choose("Side by side");
    act(() => input(/Terminal 2/).focus());
    const close = screen.getByRole("button", { name: "Close Terminal 2" });
    act(() => close.focus());
    fireEvent.click(close);
    expect(vi.mocked(fns.onClose).mock.calls).toEqual([[2]]);
    await rerender({ terminals: [term(1), term(2, { open: false, closedReason: "closed" })] });
    expect(document.activeElement).toBe(input(/Terminal 2/));
  });
});

describe("closed terminals (FR-12)", () => {
  it.each([
    ["disconnected", /admin disconnected/],
    ["link_lost", /connection to the machine was lost/],
    ["closed", /a participant closed it/],
    ["exited", /its program ended/],
    ["reset", /admin reset the playground/],
    ["idle", /nobody was connected for 15 minutes/],
    ["something_new", /closed/],
    [null, /closed/],
  ])("shows why (%s), keeps the content, and takes no keys", async (closedReason, text) => {
    const { fns, send, rerender } = await setup({ terminals: list(1) });
    await send(1, "last words");
    await rerender({ terminals: [term(1, { open: false, closedReason })] });
    expect(tab("Terminal 1, closed")).toBeTruthy();
    const panel = screen.getByRole("tabpanel");
    expect(within(panel).getByText(text)).toBeTruthy();
    expect(panel.textContent).toContain("last words");
    fireEvent.keyDown(input(/Terminal 1/), { key: "Escape", keyCode: 27 });
    expect(fns.onInput).not.toHaveBeenCalled();
    for (const name of ["Rename Terminal 1", "Close Terminal 1"]) {
      expect((screen.getByRole("button", { name }) as HTMLButtonElement).disabled).toBe(true);
    }
  });
});

describe("watchers", () => {
  it("switch view, but cannot open, rename or close", async () => {
    await setup({ isTypist: false, canType: false });
    expect(screen.queryByRole("button")).toBeNull();
    fireEvent.click(tab("Terminal 2"));
    expect(shown()).toEqual(["Terminal 2"]);
    choose("Side by side");
    expect(shown()).toEqual(["Terminal 1", "Terminal 2"]);
  });
});

describe("announcements (NFR-8)", () => {
  it("opening and closing, once each, and not what was there at the start", async () => {
    const { fns, rerender } = await setup({ terminals: list(1) });
    expect(fns.announce).not.toHaveBeenCalled();
    await rerender({ terminals: list(2) });
    await rerender({ terminals: [term(1), term(2, { open: false, closedReason: "link_lost" })] });
    await rerender({ terminals: [term(1), term(2, { open: false, closedReason: "link_lost" })] });
    expect(vi.mocked(fns.announce).mock.calls.map((c) => c[0])).toEqual([
      "Terminal 2 opened.",
      expect.stringMatching(/^Terminal 2 closed: .*lost/),
    ]);
  });

  it("several closing together are one announcement", async () => {
    const { fns, rerender } = await setup({ terminals: list(3) });
    await rerender({
      terminals: list(3).map((t) => ({ ...t, open: false, closedReason: "disconnected" })),
    });
    expect(vi.mocked(fns.announce).mock.calls.map((c) => c[0])).toEqual([
      expect.stringMatching(/^Terminal 1, Terminal 2 and Terminal 3 closed: /),
    ]);
  });
});

describe("keyboard (AC-32)", () => {
  it("F6 goes through the terminals shown and then out, both ways", async () => {
    const { fns, ref } = await setup();
    f6(input(/Terminal 1/));
    expect(fns.onLeave).toHaveBeenLastCalledWith("next");
    choose("Side by side");
    act(() => ref.current?.focus("start"));
    expect(document.activeElement).toBe(input(/Terminal 1/));
    f6(input(/Terminal 1/));
    expect(document.activeElement).toBe(input(/Terminal 2/));
    expect(fns.onLeave).toHaveBeenCalledTimes(1);
    f6(input(/Terminal 2/));
    expect(fns.onLeave).toHaveBeenCalledTimes(2);
    act(() => ref.current?.focus("end"));
    expect(document.activeElement).toBe(input(/Terminal 2/));
    f6(input(/Terminal 2/), true);
    expect(document.activeElement).toBe(input(/Terminal 1/));
    f6(input(/Terminal 1/), true);
    expect(fns.onLeave).toHaveBeenLastCalledWith("previous");
  });

  it("focus goes to the single terminal shown, or to the region without one", async () => {
    const { ref, rerender } = await setup();
    fireEvent.click(tab("Terminal 2"));
    for (const from of ["start", "end"] as const) {
      act(() => ref.current?.focus(from));
      expect(document.activeElement).toBe(input(/Terminal 2/));
    }
    await rerender({ terminals: [], canType: false, isTypist: false });
    act(() => ref.current?.focus());
    expect(document.activeElement).toBe(screen.getByRole("region", { name: "Terminals" }));
  });

  it("tabs come before the actions, and those before the terminals in number order", async () => {
    await setup({ terminals: list(3) });
    const order = () =>
      [...document.querySelectorAll("button, textarea")]
        .filter((e) => !e.closest("[hidden]"))
        .map((e) => e.getAttribute("aria-label") ?? e.textContent);
    choose("Side by side");
    const first = order();
    choose("Single");
    choose("Side by side");
    expect(order()).toEqual(first);
    expect(first.slice(-3)).toEqual(["Terminal 1", "Terminal 2", "Terminal 3"]);
    expect(first.slice(0, 3)).toEqual(["Terminal 1", "Terminal 2", "Terminal 3"]);
  });
});

describe("look (constitution-ui 12c)", () => {
  it("a hidden terminal keeps its box, so xterm measures its letters, and shows nothing", () => {
    const css = readFileSync("src/playground/TerminalGrid.module.css", "utf8");
    const hidden = css.match(/\.pane\[hidden\]\s*{[^}]*}/)?.[0] ?? "";
    expect(hidden).toContain("visibility: hidden");
    expect(hidden).not.toContain("display: none");
  });

  it("is square-edged and clips nothing at its outer edge", () => {
    const css = readFileSync("src/playground/TerminalGrid.module.css", "utf8");
    const root = css.match(/\.grid\s*{[^}]*}/)?.[0] ?? "";
    expect(root).toContain("display");
    expect(root).not.toMatch(/border-radius|overflow/);
  });
});
