import { act, cleanup, createEvent, fireEvent, render, screen } from "@testing-library/react";
import { type ComponentProps, createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ShortcutsProvider, useShortcut } from "../shortcuts/useShortcut";
import { MAX_INPUT_BYTES, type TerminalFrame } from "./playgroundTypes";
import { TerminalPanel, type TerminalPanelHandle } from "./TerminalPanel";
import source from "./TerminalPanel.tsx?raw";

// Spec 023 task 15: FR-9, FR-10, NFR-3, NFR-8. The real xterm runs here; only what jsdom lacks
// (layout, observers, media queries) is supplied.

type Frame = Pick<TerminalFrame, "kind" | "data">;
type Props = ComponentProps<typeof TerminalPanel>;

const CELL = { width: 10, height: 20 };
let reducedMotion = false;
let resizeCallbacks: Array<() => void> = [];
let hostStyle: HTMLStyleElement;

class FakeResizeObserver {
  constructor(cb: () => void) {
    resizeCallbacks.push(cb);
  }
  observe() {}
  disconnect() {}
  unobserve() {}
}

function setHost(width: number, height: number) {
  hostStyle.textContent = `[data-terminal-host] { width: ${width}px; height: ${height}px; }`;
}

beforeEach(() => {
  reducedMotion = false;
  resizeCallbacks = [];
  hostStyle = document.createElement("style");
  document.head.append(hostStyle);
  setHost(1015, 600);
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("reduced-motion") && reducedMotion,
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  // xterm measures a run of characters to learn the cell size.
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return (this.textContent?.length ?? 0) * CELL.width;
  });
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(CELL.height);
});

afterEach(() => {
  cleanup();
  hostStyle.remove();
  document.documentElement.removeAttribute("style");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function setup(over: Partial<Props> = {}) {
  const listeners = new Set<(f: Frame) => void>();
  const props: Props = {
    name: "Terminal 1",
    canType: true,
    typing: [],
    subscribe: (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    onInput: vi.fn(),
    onResize: vi.fn(),
    onLeave: vi.fn(),
    ...over,
  };
  const ref = createRef<TerminalPanelHandle>();
  const ui = (p: Props) => <TerminalPanel ref={ref} {...p} />;
  const view = render(ui(props));
  const input = (await screen.findByRole("textbox", { name: /Terminal 1/ })) as HTMLTextAreaElement;
  const send = async (text: string, kind: Frame["kind"] = "output") => {
    act(() => {
      for (const l of listeners) l({ kind, data: new TextEncoder().encode(text) });
    });
    // xterm parses on a timer and renders on an animation frame.
    await act(() => new Promise((r) => setTimeout(r, 60)));
  };
  return {
    props,
    ref,
    input,
    send,
    listeners,
    rerender: (p: Partial<Props>) => view.rerender(ui({ ...props, ...p })),
    unmount: view.unmount,
  };
}

const key = (el: Element, k: string, keyCode: number, extra = {}) =>
  fireEvent.keyDown(el, { key: k, keyCode, ...extra });

const shown = () => screen.getByRole("region", { name: "Terminal 1" }).textContent ?? "";

describe("output (FR-9, AC-9)", () => {
  it("shows output as it arrives and says that everyone sees it", async () => {
    const { send } = await setup({ canType: false });
    expect(screen.getByText(/Everyone in the session sees this terminal/)).toBeTruthy();
    await send("hello from the machine");
    expect(shown()).toContain("hello from the machine");
  });

  it("a snapshot replaces what is shown", async () => {
    const { send } = await setup();
    await send("old text");
    await send("new text", "snapshot");
    // Rows are repainted in a later frame.
    await vi.waitFor(() => {
      expect(shown()).toContain("new text");
      expect(shown()).not.toContain("old text");
    });
  });

  it("keeps frames that arrive before the terminal has loaded, and stops listening when closed", async () => {
    let early: ((f: Frame) => void) | undefined;
    const stop = vi.fn();
    const { send, unmount } = await setup({
      subscribe: (l) => {
        early = l;
        l({ kind: "snapshot", data: new TextEncoder().encode("early output") });
        return stop;
      },
    });
    expect(early).toBeDefined();
    await send("");
    expect(shown()).toContain("early output");
    unmount();
    expect(stop).toHaveBeenCalled();
  });

  it("announces output politely", async () => {
    await setup();
    const region = screen.getByRole("region", { name: "Terminal 1" });
    expect(region.querySelector('[aria-live="assertive"]')).toBeNull();
    expect(region.querySelector('[aria-live="polite"]')).not.toBeNull();
  });
});

describe("typing (FR-10, AC-10)", () => {
  it("sends keys, Ctrl+C included", async () => {
    const { input, props } = await setup();
    key(input, "a", 65);
    key(input, "Enter", 13);
    key(input, "c", 67, { ctrlKey: true });
    expect(vi.mocked(props.onInput).mock.calls.map((c) => c[0])).toEqual(["a", "\r", "\x03"]);
  });

  it("sends a paste, in pieces the server accepts", async () => {
    const { input, props } = await setup();
    const text = "x€😀".repeat(20_000);
    fireEvent.paste(input, { clipboardData: { getData: () => text } });
    const pieces = vi.mocked(props.onInput).mock.calls.map((c) => c[0]);
    expect(pieces.length).toBeGreaterThan(1);
    expect(pieces.join("")).toBe(text);
    for (const p of pieces) {
      expect(new TextEncoder().encode(p).length).toBeLessThanOrEqual(MAX_INPUT_BYTES);
      expect(new TextDecoder().decode(new TextEncoder().encode(p))).toBe(p);
    }
  });

  it("reports the size that fits, on load and when the panel changes, within the limits", async () => {
    const { props } = await setup();
    await vi.waitFor(() => expect(props.onResize).toHaveBeenLastCalledWith(100, 30));
    setHost(515, 400);
    for (const cb of resizeCallbacks) cb();
    await vi.waitFor(() => expect(props.onResize).toHaveBeenLastCalledWith(50, 20));
    setHost(9000, 9000);
    for (const cb of resizeCallbacks) cb();
    await vi.waitFor(() => expect(props.onResize).toHaveBeenLastCalledWith(300, 100));
  });

  it("does not report a size it already has, or that of a hidden panel", async () => {
    const { props } = await setup({ cols: 100, rows: 30 });
    setHost(0, 0);
    for (const cb of resizeCallbacks) cb();
    await act(() => new Promise((r) => setTimeout(r, 200)));
    expect(props.onResize).not.toHaveBeenCalled();
  });

  it("takes its size back when a typist returns to it after someone else resized", async () => {
    const { props, rerender, input } = await setup({ cols: 100, rows: 30 });
    rerender({ cols: 60, rows: 20 });
    expect(props.onResize).not.toHaveBeenCalled();
    act(() => input.focus());
    expect(props.onResize).toHaveBeenCalledWith(100, 30);
  });

  it("shows the size the machine has, for a watcher too", async () => {
    const { rerender } = await setup({ canType: false, cols: 80, rows: 24 });
    const rows = () =>
      screen.getByRole("region", { name: "Terminal 1" }).querySelectorAll('[role="listitem"]');
    await vi.waitFor(() => expect(rows()).toHaveLength(24));
    rerender({ canType: false, cols: 80, rows: 10 });
    await vi.waitFor(() => expect(rows()).toHaveLength(10));
  });

  it("shows who is typing", async () => {
    const { rerender } = await setup();
    expect(screen.queryByText(/typing$/)).toBeNull();
    rerender({ typing: ["Ada"] });
    expect(screen.getByText("Ada is typing")).toBeTruthy();
    rerender({ typing: ["Ada", "Gus", "Tim"] });
    expect(screen.getByText("Ada, Gus and Tim are typing")).toBeTruthy();
  });
});

describe("a watcher (AC-5)", () => {
  it("keys, paste, resize and focus call nothing, and the state is told", async () => {
    const { input, props } = await setup({ canType: false, cols: 80, rows: 24 });
    key(input, "a", 65);
    key(input, "c", 67, { ctrlKey: true });
    fireEvent.paste(input, { clipboardData: { getData: () => "rm -rf" } });
    act(() => input.focus());
    for (const cb of resizeCallbacks) cb();
    await act(() => new Promise((r) => setTimeout(r, 200)));
    expect(props.onInput).not.toHaveBeenCalled();
    expect(props.onResize).not.toHaveBeenCalled();
    expect(input.readOnly).toBe(true);
    expect(input.getAttribute("aria-label")).toBe("Terminal 1, read only");
    expect(screen.getByText(/An admin can allow you to type/)).toBeTruthy();
  });

  it("is not told to ask for a permission they have", async () => {
    const { rerender } = await setup({ canType: false, mayType: true });
    expect(screen.queryByText(/An admin can allow/)).toBeNull();
    rerender({ canType: false, mayType: false });
    expect(screen.getByText(/An admin can allow/)).toBeTruthy();
  });

  it("the arrow keys scroll what is larger than the panel, and say so; a typist's are typed", async () => {
    const { input, props, rerender } = await setup({ canType: false, cols: 80, rows: 24 });
    const viewport = document.querySelector("[data-terminal-viewport]") as HTMLElement;
    const arrow = (k: string, code: number) => fireEvent.keyDown(input, { key: k, keyCode: code });
    expect(arrow("ArrowRight", 39)).toBe(false);
    expect(viewport.scrollLeft).toBeGreaterThan(0);
    arrow("ArrowLeft", 37);
    expect(viewport.scrollLeft).toBe(0);
    arrow("ArrowDown", 40);
    expect(viewport.scrollTop).toBeGreaterThan(0);
    arrow("ArrowUp", 38);
    expect(viewport.scrollTop).toBe(0);
    expect(props.onInput).not.toHaveBeenCalled();
    expect(screen.getByText(/Arrow keys scroll/)).toBeTruthy();

    rerender({ canType: true });
    arrow("ArrowRight", 39);
    expect(viewport.scrollLeft).toBe(0);
    expect(props.onInput).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Arrow keys scroll/)).toBeNull();
  });

  it("Tab is left to the browser, so a watcher is not held in the terminal", async () => {
    const { input } = await setup({ canType: false });
    const tab = createEvent.keyDown(input, { key: "Tab", keyCode: 9 });
    fireEvent(input, tab);
    expect(tab.defaultPrevented).toBe(false);
  });

  it("becomes read only, and back, as the permission changes", async () => {
    const { input, props, rerender } = await setup();
    rerender({ canType: false });
    key(input, "a", 65);
    expect(props.onInput).not.toHaveBeenCalled();
    rerender({ canType: true });
    expect(screen.queryByText(/An admin can allow/)).toBeNull();
    key(input, "a", 65);
    expect(props.onInput).toHaveBeenCalledWith("a");
  });
});

describe("hostile output (AC-27, NFR-3)", () => {
  const REPORTS =
    "\x1b[c\x1b[>c\x1b[=c\x1b[5n\x1b[6n\x1b[?6n\x1b[?2004$p\x1b[4$p\x1b[18t\x1b[21t" +
    "\x1bP$qm\x1b\\\x1b]10;?\x07\x1b]11;?\x07\x1b]12;?\x07\x1b]4;1;?\x07";

  it("writes no clipboard, sets no title and makes no link", async () => {
    const writeText = vi.fn();
    const write = vi.fn();
    vi.stubGlobal("navigator", Object.assign(navigator, { clipboard: { writeText, write } }));
    document.execCommand = vi.fn();
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    document.title = "The app";
    const { send, props } = await setup();
    await send(
      "\x1b]52;c;cm0gLXJmIC8=\x07\x1b]52;c;?\x07\x1b]0;evil\x07\x1b]2;evil\x07" +
        "\x1b]8;;https://evil.example/\x07click me\x1b]8;;\x07 https://evil.example/plain",
    );
    expect(shown()).toContain("click me");
    const region = screen.getByRole("region", { name: "Terminal 1" });
    expect(region.querySelector("a, [href]")).toBeNull();
    // The link itself is dropped, so there is nothing for a click to activate.
    const screenEl = region.querySelector(".xterm-screen") as HTMLElement;
    for (const type of ["mousemove", "mousedown", "mouseup", "click"]) {
      fireEvent(
        screenEl,
        new MouseEvent(type, { bubbles: true, clientX: 15, clientY: 5, detail: 1 }),
      );
    }
    expect(region.querySelector(".xterm-cursor-pointer")).toBeNull();
    expect(open).not.toHaveBeenCalled();
    expect(writeText).not.toHaveBeenCalled();
    expect(write).not.toHaveBeenCalled();
    expect(document.execCommand).not.toHaveBeenCalled();
    expect(document.title).toBe("The app");
    expect(props.onInput).not.toHaveBeenCalled();
    // No add-on that would bring either back.
    expect(source).not.toMatch(/addon-(clipboard|web-links)|linkHandler|onTitleChange/);
  });

  it("a watcher never replies to a report", async () => {
    const { send, props, input } = await setup({ canType: false });
    act(() => input.focus());
    await send(REPORTS);
    expect(props.onInput).not.toHaveBeenCalled();
  });

  it("a typist replies only in the terminal they are using, and never to replayed output", async () => {
    const { send, props, input } = await setup();
    await send(REPORTS);
    expect(props.onInput).not.toHaveBeenCalled();
    act(() => input.focus());
    await send(REPORTS, "snapshot");
    expect(props.onInput).not.toHaveBeenCalled();
    await send("\x1b[H\x1b[6n");
    expect(vi.mocked(props.onInput).mock.calls).toEqual([["\x1b[1;1R"]]);
  });
});

describe("keyboard (AC-32, NFR-8)", () => {
  it("F6 and Shift+F6 leave, and reach neither the program nor the browser", async () => {
    const { input, props } = await setup();
    for (const [extra, direction] of [
      [{}, "next"],
      [{ shiftKey: true }, "previous"],
    ] as const) {
      const e = createEvent.keyDown(input, { key: "F6", keyCode: 117, ...extra });
      fireEvent(input, e);
      expect(e.defaultPrevented).toBe(true);
      expect(props.onLeave).toHaveBeenLastCalledWith(direction);
    }
    expect(props.onInput).not.toHaveBeenCalled();
    key(input, "F6", 117, { ctrlKey: true });
    expect(props.onLeave).toHaveBeenCalledTimes(2);
    expect(props.onInput).toHaveBeenCalledWith("\x1b[17;5~");
  });

  it("works for a watcher, and the hint is visible and the description", async () => {
    const { input, props } = await setup({ canType: false });
    key(input, "F6", 117);
    expect(props.onLeave).toHaveBeenCalledWith("next");
    const hint = screen.getByText(/F6/);
    expect(hint.textContent).toMatch(/Shift\+F6/);
    expect((input.getAttribute("aria-describedby") ?? "").split(" ")).toContain(hint.id);
  });

  it("Tab, Escape and function keys go to the program and not to the app", async () => {
    const { input, props } = await setup();
    const heard = vi.fn();
    window.addEventListener("keydown", heard);
    // false: the browser's own action (moving the focus, reloading) is prevented.
    expect(key(input, "Tab", 9)).toBe(false);
    expect(key(input, "Tab", 9, { shiftKey: true })).toBe(false);
    key(input, "Escape", 27);
    expect(key(input, "F5", 116)).toBe(false);
    window.removeEventListener("keydown", heard);
    expect(vi.mocked(props.onInput).mock.calls.map((c) => c[0])).toEqual([
      "\t",
      "\x1b[Z",
      "\x1b",
      "\x1b[15~",
    ]);
    expect(heard).not.toHaveBeenCalled();
  });

  it("an app shortcut on Ctrl does not take the key from a typist, and still works for a watcher", async () => {
    const jump = vi.fn();
    function Jump() {
      useShortcut("jump", jump);
      return null;
    }
    const onInput = vi.fn();
    const ui = (canType: boolean) => (
      <ShortcutsProvider>
        <Jump />
        <TerminalPanel
          name="Terminal 1"
          canType={canType}
          typing={[]}
          subscribe={stopNothing}
          onInput={onInput}
          onResize={vi.fn()}
          onLeave={vi.fn()}
        />
      </ShortcutsProvider>
    );
    const view = render(ui(true));
    const input = await screen.findByRole("textbox", { name: /Terminal 1/ });
    key(input, " ", 32, { ctrlKey: true });
    expect(onInput).toHaveBeenCalledWith("\x00");
    expect(jump).not.toHaveBeenCalled();
    view.rerender(ui(false));
    key(input, " ", 32, { ctrlKey: true });
    expect(jump).toHaveBeenCalledTimes(1);
  });

  it("can be given the focus", async () => {
    const { ref, input } = await setup();
    act(() => ref.current?.focus());
    expect(document.activeElement).toBe(input);
  });

  it("the cursor blinks, except with reduced motion", async () => {
    const blinking = () => document.querySelector(".xterm-cursor-blink");
    const first = await setup();
    act(() => first.input.focus());
    await first.send("$ ");
    expect(document.querySelector(".xterm-cursor")).not.toBeNull();
    expect(blinking()).not.toBeNull();
    first.unmount();
    reducedMotion = true;
    const second = await setup();
    act(() => second.input.focus());
    await second.send("$ ");
    expect(document.querySelector(".xterm-cursor")).not.toBeNull();
    expect(blinking()).toBeNull();
  });
});

describe("colours", () => {
  it("come from the tokens and follow a scheme change", async () => {
    const style = document.documentElement.style;
    const hex = (...channels: number[]) =>
      `#${channels.map((v) => v.toString(16).padStart(2, "0")).join("")}`;
    const [first, second] = [hex(161, 2, 3), hex(164, 5, 6)];
    style.setProperty("--term-red", first);
    const { send } = await setup();
    await send("\x1b[31mred");
    const css = () =>
      [...document.querySelectorAll(".xterm-screen style")].map((s) => s.textContent).join("");
    expect(css()).toContain(first);
    style.setProperty("--term-red", second);
    document.documentElement.setAttribute("data-appearance", "dark");
    await vi.waitFor(() => expect(css()).toContain(second));
    expect(css()).not.toContain(first);
    document.documentElement.removeAttribute("data-appearance");
  });
});

function stopNothing() {
  return () => {};
}
