import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BrowserPanel, type BrowserPanelProps } from "./BrowserPanel";

// The page side (backend/app/playground/view_inject.js) runs in a real browser only; here its
// reports are dispatched as the MessageEvents the browser would deliver.
const BASE = "https://hub.example/collab/api/playground/view/tok_-1/";

const PORTS = [
  { port: 8080, container: "web" },
  { port: 9000, container: "static" },
];

const PARTICIPANTS: BrowserPanelProps["participants"] = [
  { id: "p1", name: "Ana", color: 0, signed_in: true, role: "admin" },
  { id: "p2", name: "Ben", color: 1, signed_in: false, role: "typist" },
  { id: "p3", name: "Cleo", color: 2, signed_in: false, role: "watcher" },
];

function setup(over: Partial<BrowserPanelProps> = {}) {
  const props: BrowserPanelProps = {
    youId: "p1",
    canUse: true,
    connected: true,
    machine: "up",
    ports: PORTS,
    participants: PARTICIPANTS,
    pages: [],
    views: {},
    onOpen: vi.fn(),
    onPath: vi.fn(),
    onClose: vi.fn(),
    ...over,
  };
  const view = render(<BrowserPanel {...props} />);
  let current = props;
  const update = (next: Partial<BrowserPanelProps>) => {
    current = { ...current, ...next };
    view.rerender(<BrowserPanel {...current} />);
  };
  return { props, update };
}

const frame = () => document.querySelector("iframe");
const src = () => frame()?.getAttribute("src");
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const pathField = () => screen.getByRole("textbox", { name: "Path" }) as HTMLInputElement;

/** Opens port 8080 and lets the server answer with a view address. */
function opened(over: Partial<BrowserPanelProps> = {}) {
  const s = setup(over);
  fireEvent.click(button(/8080/));
  s.update({ views: { 8080: BASE } });
  return s;
}

function post(
  data: unknown,
  source: MessageEventSource | null | undefined = frame()?.contentWindow,
) {
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, source: source ?? null }));
  });
}
const report = (path: unknown) => post({ playground: "path", path });

function goTo(path: string) {
  fireEvent.change(pathField(), { target: { value: path } });
  fireEvent.submit(pathField().closest("form") as HTMLFormElement);
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

/** Reports are taken one at a time; enough for the next one. */
const settle = () => act(() => vi.advanceTimersByTime(1000));

describe("AC-13: opening a published port", () => {
  it("lists the published ports by container and opens the picked one at its root", () => {
    const { props } = setup();
    const list = screen.getByRole("list", { name: "Published ports" });
    expect(
      within(list)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["8080 web", "9000 static"]);
    fireEvent.click(button("8080 web"));
    expect(props.onOpen).toHaveBeenCalledExactlyOnceWith(8080, "/");
    expect(button("8080 web").getAttribute("aria-pressed")).toBe("true");
    expect(frame()).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("Opening port 8080");
  });

  it("shows the page when its view address arrives, isolated", () => {
    opened();
    expect(src()).toBe(BASE);
    expect(frame()?.getAttribute("sandbox")).toBe("allow-scripts allow-forms");
    expect(frame()?.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(screen.getByTitle("Page on port 8080 (web)")).toBe(frame());
  });

  it("shows no page for a port that was not picked", () => {
    setup({ views: { 8080: BASE } });
    expect(frame()).toBeNull();
  });

  it("takes the page away when the port stops being published, and says so", () => {
    const { update } = opened();
    update({ ports: [PORTS[1]] as typeof PORTS });
    expect(frame()).toBeNull();
    expect(screen.queryByRole("button", { name: /8080/ })).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("Port 8080 is no longer published");
    // Published again: one click opens it.
    update({ ports: PORTS, views: {} });
    expect(screen.getByRole("status").textContent).not.toContain("no longer");
  });

  it("says so when nothing is published", () => {
    setup({ ports: [] });
    expect(screen.getByText(/No container publishes a port/)).toBeTruthy();
  });

  it("closes the other page when a second port is picked, and on Close page", () => {
    const { props, update } = opened();
    fireEvent.click(button("9000 static"));
    expect(props.onClose).toHaveBeenCalledExactlyOnceWith(8080);
    expect(props.onOpen).toHaveBeenLastCalledWith(9000, "/");
    expect(frame()).toBeNull();
    update({ views: { 9000: BASE } });
    fireEvent.click(button("Close page"));
    expect(props.onClose).toHaveBeenLastCalledWith(9000);
    expect(frame()).toBeNull();
    expect(button("9000 static").getAttribute("aria-pressed")).toBe("false");
  });

  it("refuses a view address that is not one", () => {
    const { update } = opened();
    for (const bad of ["javascript:alert(1)", "https://hub.example/", "https://h/api/home/x/"]) {
      update({ views: { 8080: bad } });
      expect(frame(), bad).toBeNull();
    }
  });
});

describe("AC-13: back, reload and path entry", () => {
  it("goes to an entered path and tells the others", () => {
    const { props } = opened();
    goTo("/about?x=1#top");
    expect(src()).toBe(`${BASE}about?x=1#top`);
    expect(props.onPath).toHaveBeenCalledExactlyOnceWith(8080, "/about?x=1#top");
  });

  it.each([
    "about",
    "javascript:alert(1)",
    "https://hub.example/",
    "/../../../home",
    "/%2e%2e/%2E%2e/x",
    "/..\\..\\x",
    `/${"a".repeat(500)}`,
    "/a‮b",
    "",
  ])("refuses to go to %j", (path) => {
    const { props } = opened();
    goTo(path);
    expect(src()).toBe(BASE);
    expect(props.onPath).not.toHaveBeenCalled();
    expect(pathField().getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByText(/Enter a path that starts with \//)).toBeTruthy();
    goTo("/ok");
    expect(pathField().getAttribute("aria-invalid")).toBeNull();
  });

  it("keeps a path that looks like a host inside the view", () => {
    opened();
    goTo("//evil.example/x");
    expect(src()).toBe(`${BASE}/evil.example/x`);
  });

  it("goes back through the panel's own list of paths", () => {
    const { props } = opened();
    expect((button("Back") as HTMLButtonElement).disabled).toBe(true);
    report("/");
    settle();
    report("/a");
    settle();
    goTo("/b");
    fireEvent.click(button("Back"));
    expect(src()).toBe(`${BASE}a`);
    expect(pathField().value).toBe("/a");
    expect(props.onPath).toHaveBeenLastCalledWith(8080, "/a");
    fireEvent.click(button("Back"));
    expect(src()).toBe(BASE);
    expect((button("Back") as HTMLButtonElement).disabled).toBe(true);
  });

  it("a redirect replaces the path it was loaded with, so Back is not caught by it", () => {
    opened();
    report("/");
    settle();
    goTo("/old");
    report("/new");
    expect(pathField().value).toBe("/new");
    fireEvent.click(button("Back"));
    expect(src()).toBe(BASE);
  });

  it("reloads the current path in a fresh frame without telling anyone", () => {
    const { props } = opened();
    report("/");
    settle();
    report("/a");
    const before = frame();
    vi.mocked(props.onPath).mockClear();
    fireEvent.click(button("Reload"));
    expect(frame()).not.toBe(before);
    expect(src()).toBe(`${BASE}a`);
    expect(props.onPath).not.toHaveBeenCalled();
  });

  it("a report does not reload the page", () => {
    opened();
    const before = frame();
    report("/a");
    expect(frame()).toBe(before);
    expect(src()).toBe(BASE);
  });

  it("does not overwrite a path being typed", () => {
    opened();
    fireEvent.change(pathField(), { target: { value: "/typ" } });
    report("/a");
    expect(pathField().value).toBe("/typ");
  });
});

describe("AC-14: who has which page open", () => {
  const pages = [
    { participant_id: "p1", port: 8080, path: "/mine" },
    { participant_id: "p2", port: 9000, path: "/b?x=1" },
  ];
  const rows = () =>
    within(screen.getByRole("list", { name: "Open pages" }))
      .getAllByRole("listitem")
      .map((li) => li.textContent);

  it.each([true, false])("lists port and path of everyone (canUse %s)", (canUse) => {
    const { update } = setup({ pages, canUse });
    expect(rows()).toEqual(["Ana (you): port 8080 /mine", "Ben: port 9000 /b?x=1"]);
    update({ pages: [] });
    expect(screen.queryByRole("list", { name: "Open pages" })).toBeNull();
    expect(screen.getByText("Nobody has a page open.")).toBeTruthy();
  });

  it("shows a path as text, never as markup or a link", () => {
    setup({ pages: [{ participant_id: "p2", port: 9000, path: "/<img src=x>" }] });
    expect(rows()).toEqual(["Ben: port 9000 /<img src=x>"]);
    expect(document.querySelector("img, a")).toBeNull();
  });

  it("tells the others when the page moves, once per change", () => {
    const { props } = opened();
    report("/");
    settle();
    expect(props.onPath).not.toHaveBeenCalled();
    report("/a");
    settle();
    report("/a");
    settle();
    expect(props.onPath).toHaveBeenCalledExactlyOnceWith(8080, "/a");
    expect(pathField().value).toBe("/a");
  });

  it("a page that floods reports is passed on slowly, and its last path wins", () => {
    const { props } = opened();
    for (let i = 0; i < 200; i++) report(`/${i}`);
    expect(vi.mocked(props.onPath).mock.calls.length).toBeLessThanOrEqual(1);
    settle();
    expect(props.onPath).toHaveBeenLastCalledWith(8080, "/199");
    expect(vi.mocked(props.onPath).mock.calls.length).toBeLessThanOrEqual(2);
  });

  it("a report still waiting when the port changes is dropped", () => {
    const { props, update } = opened();
    report("/a");
    report("/late");
    fireEvent.click(button("9000 static"));
    update({ views: { 9000: BASE } });
    settle();
    expect(props.onPath).toHaveBeenCalledExactlyOnceWith(8080, "/a");
    expect(pathField().value).toBe("/");
  });
});

describe("AC-14: pages this panel does not show", () => {
  const mine = (port: number) => ({ participant_id: "p1", port, path: "/" });

  it("closes the ones left over from before a reload, and nobody else's", () => {
    const { props } = setup({
      pages: [mine(8080), { participant_id: "p2", port: 9000, path: "/" }],
      views: { 8080: BASE },
    });
    expect(props.onClose).toHaveBeenCalledExactlyOnceWith(8080);
  });

  it("leaves a page alone that was just asked for or is on show", () => {
    const { props, update } = setup();
    fireEvent.click(button("8080 web"));
    update({ pages: [mine(8080)] });
    update({ views: { 8080: BASE } });
    update({ pages: [mine(8080)] });
    expect(props.onClose).not.toHaveBeenCalled();
    // Picked another: closed once, although the list still names it.
    fireEvent.click(button("9000 static"));
    expect(props.onClose).toHaveBeenCalledExactlyOnceWith(8080);
    update({ pages: [mine(9000)] });
    expect(props.onClose).toHaveBeenCalledOnce();
  });

  it("closes a page again that was closed while the connection was down", () => {
    const { props, update } = opened({ pages: [mine(8080)] });
    vi.mocked(props.onClose).mockClear();
    fireEvent.click(button("Close page"));
    update({ pages: [mine(8080)] }); // the new welcome
    expect(vi.mocked(props.onClose).mock.calls).toEqual([[8080], [8080]]);
  });

  it("waits until it may close them", () => {
    const { props, update } = setup({ pages: [mine(8080)], canUse: false });
    update({ canUse: true, machine: "down" });
    expect(props.onClose).not.toHaveBeenCalled();
    update({ machine: "up" });
    expect(props.onClose).toHaveBeenCalledExactlyOnceWith(8080);
  });
});

describe("AC-15: only typists get a page", () => {
  it("a watcher sees the ports, who has what open and a reason, but no frame or control", () => {
    setup({ canUse: false, views: { 8080: BASE } });
    expect(frame()).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    const list = screen.getByRole("list", { name: "Published ports" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["8080 web", "9000 static"]);
    expect(screen.getByText(/Only people allowed to type/)).toBeTruthy();
    // The session window announces it.
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("removes the iframe from the DOM when the permission is withdrawn", () => {
    const { props, update } = opened();
    const win = frame()?.contentWindow;
    update({ canUse: false });
    expect(frame()).toBeNull();
    post({ playground: "path", path: "/late" }, win);
    settle();
    expect(props.onPath).not.toHaveBeenCalled();
  });

  it("drops a report still waiting when the permission is withdrawn", () => {
    const { props, update } = opened();
    report("/a");
    report("/late");
    update({ canUse: false });
    settle();
    expect(props.onPath).toHaveBeenCalledExactlyOnceWith(8080, "/a");
  });

  it("says when access to the open page has ended and opens it again at the same path", () => {
    const { props, update } = opened();
    report("/a");
    update({ views: {} });
    expect(frame()).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("Access to this page has ended");
    fireEvent.click(button("Open again"));
    expect(props.onOpen).toHaveBeenLastCalledWith(8080, "/a");
    expect(screen.getByRole("status").textContent).toContain("Opening port 8080");
    const again = BASE.replace("tok_-1", "tok2");
    update({ views: { 8080: again } });
    expect(src()).toBe(`${again}a`);
  });
});

it("picking the shown port again keeps its path and still notices a later revocation", () => {
  const { props, update } = opened();
  report("/a");
  fireEvent.click(button("8080 web"));
  expect(props.onOpen).toHaveBeenLastCalledWith(8080, "/a");
  expect(props.onClose).not.toHaveBeenCalled();
  update({ views: {} });
  expect(screen.getByRole("status").textContent).toContain("Access to this page has ended");
});

describe("FR-19, FR-20: the machine is not there", () => {
  it("shows no frame and no ports when not connected", () => {
    const { update } = opened();
    update({ connected: false });
    expect(frame()).toBeNull();
    expect(screen.queryByRole("list", { name: "Published ports" })).toBeNull();
    expect(screen.getByText(/not connected/)).toBeTruthy();
    // The session window announces it.
    expect(screen.queryByRole("status")).toBeNull();
  });

  it.each(["down", "connecting"] as const)("shows no frame while the machine is %s", (machine) => {
    const { update } = opened();
    update({ machine });
    expect(frame()).toBeNull();
    expect(screen.getByText(/cannot be reached/)).toBeTruthy();
    // The session window announces it.
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("AC-27: reports of a hostile page", () => {
  it.each([
    ["a string", "/x"],
    ["null", null],
    ["another kind", { playground: "other", path: "/x" }],
    ["no kind", { path: "/x" }],
    ["a number as path", { playground: "path", path: 7 }],
    ["an object as path", { playground: "path", path: { toString: () => "/x" } }],
    ["an array as path", { playground: "path", path: ["/x"] }],
    ["a javascript: path", { playground: "path", path: "javascript:alert(1)" }],
    ["an absolute address", { playground: "path", path: "https://hub.example/" }],
    ["an empty path", { playground: "path", path: "" }],
    ["501 characters", { playground: "path", path: `/${"a".repeat(500)}` }],
    ["a line break", { playground: "path", path: "/a\nb" }],
    ["a NUL", { playground: "path", path: "/a\u0000" }],
    ["a C1 control", { playground: "path", path: "/a\u0085" }],
    ["a text direction override", { playground: "path", path: "/a‮b" }],
    ["a path leaving the view", { playground: "path", path: "/../../../home" }],
    ["an encoded path leaving the view", { playground: "path", path: "/%2e%2e/%2e%2e/x" }],
    ["a backslash path leaving the view", { playground: "path", path: "/..\\..\\x" }],
  ])("ignores %s", (_name, data) => {
    const { props } = opened();
    post(data);
    settle();
    expect(props.onPath).not.toHaveBeenCalled();
    expect(pathField().value).toBe("/");
  });

  it("accepts exactly 500 characters", () => {
    const { props } = opened();
    const path = `/${"a".repeat(499)}`;
    report(path);
    expect(props.onPath).toHaveBeenCalledWith(8080, path);
  });

  it("ignores a message from any other window, or from none", () => {
    const { props } = opened();
    const other = document.createElement("iframe");
    document.body.append(other);
    post({ playground: "path", path: "/x" }, other.contentWindow);
    post({ playground: "path", path: "/x" }, window);
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", { data: { playground: "path", path: "/x" } }),
      );
    });
    other.remove();
    settle();
    expect(props.onPath).not.toHaveBeenCalled();
  });

  it("ignores a frame that reload replaced", () => {
    const { props } = opened();
    const old = frame()?.contentWindow;
    fireEvent.click(button("Reload"));
    post({ playground: "path", path: "/x" }, old);
    settle();
    expect(props.onPath).not.toHaveBeenCalled();
  });
});

describe("NFR-8: keyboard", () => {
  it("the page is one stop that Enter goes into", () => {
    opened();
    const stop = button("Page on port 8080 (web), press Enter to interact");
    expect(stop.tabIndex).toBe(0);
    expect(frame()?.tabIndex).toBe(-1);
    fireEvent.keyDown(stop, { key: "Enter" });
    expect(document.activeElement).toBe(frame());
  });
});
