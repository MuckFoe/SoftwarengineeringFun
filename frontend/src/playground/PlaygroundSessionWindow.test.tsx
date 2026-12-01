import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import type { ChatMessage, Me } from "../api/types";
import { ShortcutsProvider } from "../shortcuts/useShortcut";
import { PlaygroundSessionWindow } from "./PlaygroundSessionWindow";
import { type SocketFactory, type SocketLike, storedIdentity } from "./playgroundSocket";
import type {
  PlaygroundParticipant,
  PlaygroundServerMessage,
  PlaygroundSessionState,
  PlaygroundWelcomeMessage,
  Role,
} from "./playgroundTypes";

// Spec 023 task 27: FR-2, FR-9, FR-20, FR-24, NFR-8. Only the network is stubbed, at its
// boundary (plan.md "Contracts"); panels, terminals and xterm are the real ones.

class FakeSocket implements SocketLike {
  binaryType: BinaryType = "blob";
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  readonly sent: string[] = [];
  closed = false;
  constructor(readonly url: string) {}

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.closed = true;
  }

  open() {
    act(() => this.onopen?.(new Event("open")));
  }

  receive(message: PlaygroundServerMessage) {
    act(() => this.onmessage?.({ data: JSON.stringify(message) } as MessageEvent));
  }

  closeWith(code: number) {
    act(() => this.onclose?.({ code } as CloseEvent));
  }

  messages() {
    return this.sent.map((s) => JSON.parse(s) as { type: string } & Record<string, unknown>);
  }
}

let sockets: FakeSocket[] = [];
const factory: SocketFactory = (url) => {
  const socket = new FakeSocket(url);
  sockets.push(socket);
  return socket;
};
const last = () => {
  const socket = sockets.at(-1);
  if (!socket) throw new Error("no socket opened");
  return socket;
};

const ADA: PlaygroundParticipant = {
  id: "p-ada",
  name: "Ada",
  color: 0,
  signed_in: true,
  role: "admin",
};
const BEN: PlaygroundParticipant = {
  id: "p-ben",
  name: "Ben",
  color: 1,
  signed_in: false,
  role: "watcher",
};

const CHAT: ChatMessage[] = [
  {
    id: 7,
    sender_name: "Ada",
    participant_id: "p-ada",
    signed_in: true,
    text: "hello",
    sent_at: "2026-11-03T10:00:00Z",
  },
];

const ADMIN_ME: Me = { signed_in: true, name: "Ada", roles: ["admin"] } as Me;
const GUEST_ME: Me = { signed_in: false, roles: [] };

function welcome(
  you: PlaygroundParticipant = BEN,
  extra: Partial<PlaygroundWelcomeMessage> = {},
): PlaygroundWelcomeMessage {
  return {
    type: "welcome",
    you: {
      participant_id: you.id,
      rejoin_token: `tok-${you.id}`,
      name: you.name,
      role: you.role,
    },
    host: { name: "Ada" },
    participants: [ADA, ...(you.id === ADA.id ? [BEN] : [you])],
    connected: true,
    machine: "up",
    terminals: [],
    pages: [],
    ports: [],
    chat: CHAT,
    invite_id: "abc",
    ...extra,
  };
}

const TERMINALS = [1, 2].map((n) => ({ n, name: `Terminal ${n}`, open: true }));

function info(extra: Partial<PlaygroundSessionState> = {}): PlaygroundSessionState {
  return {
    title: "Docker playground",
    host_name: "Ada",
    stale: false,
    can_reactivate: false,
    connected: true,
    ...extra,
  };
}

function stubServer({
  state: initial = info(),
  me = GUEST_ME,
}: {
  state?: PlaygroundSessionState | { status: number; error: string };
  me?: Me;
} = {}) {
  let state = initial;
  const requests: { method: string; path: string; headers: Headers }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname } = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      requests.push({ method, path: pathname, headers: new Headers(init?.headers) });
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      if (pathname === "/api/me") return json(me);
      if (pathname === "/api/playground/sessions/abc" && method === "GET") {
        return "status" in state ? json({ error: state.error }, state.status) : json(state);
      }
      if (pathname === "/api/playground/sessions/abc/chat") {
        return json({ messages: CHAT, read_only: true });
      }
      if (pathname === "/api/playground/sessions/abc/reactivate" && method === "POST") {
        state = info();
        return json({});
      }
      return json({ error: "not_found" }, 404);
    }),
  );
  return {
    requests,
    becomes(next: typeof initial) {
      state = next;
    },
  };
}

function renderPage() {
  return render(
    <ShortcutsProvider>
      <MemoryRouter initialEntries={["/playground/s/abc"]}>
        <Routes>
          <Route
            path="/playground/s/:invite"
            element={<PlaygroundSessionWindow createSocket={factory} />}
          />
        </Routes>
      </MemoryRouter>
    </ShortcutsProvider>,
  );
}

async function joinAs(name: string) {
  fireEvent.change(await screen.findByLabelText("Your name"), { target: { value: name } });
  fireEvent.click(screen.getByRole("button", { name: "Join" }));
  return last();
}

/** A guest, or the admin by account, in the session. */
async function joined(
  you: PlaygroundParticipant = BEN,
  extra: Partial<PlaygroundWelcomeMessage> = {},
) {
  const server = stubServer({ me: you.signed_in ? ADMIN_ME : GUEST_ME });
  const view = renderPage();
  let socket: FakeSocket;
  if (you.signed_in) {
    await waitFor(() => expect(sockets).toHaveLength(1));
    socket = last();
  } else socket = await joinAs(you.name);
  socket.open();
  socket.receive(welcome(you, extra));
  await waitFor(() =>
    expect(view.container.querySelectorAll(".xterm-helper-textarea[aria-label]").length).toBe(
      (extra.terminals ?? []).length,
    ),
  );
  return { socket, server, view };
}

const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
const queryButton = (name: string | RegExp) => screen.queryByRole("button", { name });
const message = () => screen.getByLabelText("Message") as HTMLTextAreaElement;
const announced = () =>
  [...screen.getByRole("log", { name: "Announcements" }).children].map((p) => p.textContent ?? "");
/** Everything any live region says, as often as it says it. */
const spoken = (text: RegExp) =>
  [...document.querySelectorAll("[role=log] > *, [role=status], [role=alert]")].filter((el) =>
    text.test(el.textContent ?? ""),
  );
const typist = (p: PlaygroundParticipant): PlaygroundParticipant => ({ ...p, role: "typist" });
const role = (participant_id: string, to: Role, reason: "allowed" | "withdrawn") =>
  ({ type: "role", participant_id, role: to, reason }) as const;

beforeEach(() => {
  sockets = [];
  localStorage.clear();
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
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(10);
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(20);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("AC-2: joining", () => {
  it("is what /playground/s/:invite opens", async () => {
    stubServer();
    render(
      <MemoryRouter initialEntries={["/playground/s/abc"]}>
        <App />
      </MemoryRouter>,
    );
    expect(await screen.findByLabelText("Your name")).toBeTruthy();
  });

  it("lets a guest join by name, as a watcher", async () => {
    const { socket } = await joined(BEN, { terminals: TERMINALS.slice(0, 1) });
    expect(socket.url).toContain("/api/playground/sessions/abc/ws?name=Ben");
    expect(screen.getByRole("heading", { level: 1, name: "Docker playground" })).toBeTruthy();
    const list = screen.getByRole("list", { name: "Participants" });
    expect(list.textContent).toContain("Ben (you)");
    expect(within(list).getByText("Ada")).toBeTruthy();
    expect(screen.getByText("Everyone in the session sees this terminal.")).toBeTruthy();
    expect(screen.getByText(/An admin can allow you to type/)).toBeTruthy();
    for (const name of [/Open terminal/, /^Close /, /^Rename /, /^Remove /, /Allow typing/]) {
      expect(queryButton(name)).toBeNull();
    }
    expect(screen.getByRole("region", { name: "Browser" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Chat" }).textContent).toContain("hello");
    expect(button("Copy invite link")).toBeTruthy();
  });

  it("asks for a name of 1 to 30 characters", async () => {
    stubServer();
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Join" }));
    expect(screen.getByRole("alert").textContent).toContain("1 to 30");
    expect(sockets).toHaveLength(0);
  });

  it("joins an account without a form, and an admin can use everything", async () => {
    const { socket } = await joined(ADA, { terminals: TERMINALS });
    expect(socket.url).not.toContain("name=");
    expect(screen.queryByLabelText("Your name")).toBeNull();
    fireEvent.click(button("Open terminal"));
    fireEvent.click(button("Allow typing for Ben"));
    fireEvent.click(button("Allow typing"));
    expect(socket.messages()).toEqual([
      { type: "open_terminal" },
      { type: "allow", participant_id: BEN.id },
    ]);
  });

  it("rejoins someone who was here before as themselves", async () => {
    localStorage.setItem("playground:abc", JSON.stringify({ name: "Ben", rejoin_token: "t1" }));
    stubServer();
    renderPage();
    await waitFor(() => expect(sockets).toHaveLength(1));
    expect(last().url).toContain("name=Ben&rejoin=t1");
  });

  it("says a refused name in the form", async () => {
    stubServer();
    renderPage();
    (await joinAs("Ben")).closeWith(4422);
    expect(screen.getByRole("alert").textContent).toContain("name was refused");
    expect(screen.getByLabelText("Your name")).toBeTruthy();
  });

  it("says so while the first connection fails, and joins once it works", async () => {
    stubServer();
    renderPage();
    (await joinAs("Ben")).closeWith(1006);
    expect(screen.getByText(/Could not connect. Trying again/)).toBeTruthy();
    await waitFor(() => expect(sockets).toHaveLength(2));
    last().open();
    last().receive(welcome());
    expect(screen.getByRole("list", { name: "Participants" })).toBeTruthy();
  });
});

describe("AC-2: screens of their own", () => {
  it("full, with another try", async () => {
    stubServer();
    renderPage();
    (await joinAs("Ben")).closeWith(4403);
    expect(screen.getByRole("heading", { name: "This session is full" })).toBeTruthy();
    expect(announced()).toEqual(["This session is full. At most 5 people can be in it at once."]);
    fireEvent.click(button("Try again"));
    expect(sockets).toHaveLength(2);
    expect(last().url).toContain("name=Ben");
  });

  it("removed, with a way to rejoin as a watcher, under the latest link", async () => {
    const { socket } = await joined(typist(BEN), { terminals: TERMINALS });
    socket.receive({ type: "invite_replaced", invite_id: "new" });
    socket.closeWith(4412);
    expect(
      screen.getByRole("heading", { name: "You were removed from this session" }),
    ).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Terminals" })).toBeNull();
    expect(announced().at(-1)).toContain("You were removed");
    expect(sockets).toHaveLength(1);
    fireEvent.click(button("Join again"));
    expect(last().url).toContain("/sessions/new/ws?name=Ben");
    last().open();
    last().receive(welcome(BEN, { invite_id: "new" }));
    expect(queryButton("Open terminal")).toBeNull();
  });

  it("deleted, saying by whom", async () => {
    const { socket } = await joined();
    socket.receive({ type: "session_deleted", by: "admin" });
    socket.closeWith(4411);
    expect(screen.getByRole("heading", { name: "This session was deleted" })).toBeTruthy();
    expect(screen.getByText("An admin deleted it.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Back to home" })).toBeTruthy();
    expect(spoken(/was deleted/)).toHaveLength(1);
  });

  it("deleted, from the link", async () => {
    stubServer({ state: { status: 410, error: "session_deleted" } });
    renderPage();
    expect(await screen.findByRole("heading", { name: "This session was deleted" })).toBeTruthy();
  });

  it("opened in another tab", async () => {
    const { socket } = await joined();
    socket.closeWith(4409);
    expect(screen.getByRole("heading", { name: "This session is open elsewhere" })).toBeTruthy();
    expect(sockets).toHaveLength(1);
    fireEvent.click(button("Use it here"));
    expect(last().url).toContain("rejoin=tok-p-ben");
  });

  it.each([
    ["an unknown link", 404],
    ["a failing server", 500],
  ])("%s", async (_, status) => {
    stubServer({ state: { status, error: "x" } });
    renderPage();
    expect(
      await screen.findByText(
        status === 404 ? /Session not found/ : "Could not load this session.",
      ),
    ).toBeTruthy();
  });

  it("a replaced link for a newcomer", async () => {
    stubServer();
    renderPage();
    (await joinAs("Ben")).closeWith(4404);
    expect(screen.getByText(/Session not found/)).toBeTruthy();
  });
});

describe("AC-24: stale", () => {
  it("is read-only, without Reactivate for a guest", async () => {
    stubServer({ state: info({ stale: true }) });
    renderPage();
    expect(await screen.findByText(/has gone stale/)).toBeTruthy();
    await screen.findByText("hello");
    expect(message().disabled).toBe(true);
    expect(queryButton("Reactivate")).toBeNull();
    expect(queryButton("Open terminal")).toBeNull();
    expect(screen.queryByLabelText("Your name")).toBeNull();
    expect(sockets).toHaveLength(0);
  });

  it("shows its chat to a participant whose link was replaced", async () => {
    localStorage.setItem("playground:abc", JSON.stringify({ name: "Ben", rejoin_token: "t1" }));
    const { requests } = stubServer({ state: info({ stale: true }) });
    renderPage();
    await screen.findByText("hello");
    const chat = requests.find((r) => r.path.endsWith("/chat"));
    expect(chat?.headers.get("X-Rejoin-Token")).toBe("t1");
  });

  it("can be reactivated by an admin, who then joins", async () => {
    stubServer({ state: info({ stale: true, can_reactivate: true }), me: ADMIN_ME });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Reactivate" }));
    await waitFor(() => expect(sockets).toHaveLength(1));
    last().open();
    last().receive(welcome(ADA));
    expect(button("Open terminal")).toBeTruthy();
  });

  it("shows when it goes stale meanwhile", async () => {
    const { socket, server } = await joined();
    server.becomes(info({ stale: true }));
    socket.closeWith(4410);
    expect(await screen.findByText(/has gone stale/)).toBeTruthy();
    expect(message().disabled).toBe(true);
    expect(announced().filter((t) => /stale/.test(t))).toHaveLength(1);
  });
});

describe("AC-20: the machine", () => {
  it("says it is not connected; the chat still works", async () => {
    const { socket } = await joined(ADA, { connected: false, machine: "down" });
    expect(screen.getAllByText(/not connected to the playground machine/).length).toBeGreaterThan(
      0,
    );
    expect(button("Open terminal").disabled).toBe(true);
    fireEvent.change(message(), { target: { value: "anyone?" } });
    fireEvent.click(button("Send"));
    expect(socket.messages()).toMatchObject([{ type: "chat_send", text: "anyone?" }]);
  });

  it("says it cannot be reached until it is back, once each", async () => {
    const { socket } = await joined(ADA, { terminals: TERMINALS });
    expect(announced()).toEqual([]);
    socket.receive({ type: "machine", machine: "down", connected: true });
    const banner = { selector: "header *" };
    expect(screen.getByText(/machine cannot be reached. It reconnects/, banner)).toBeTruthy();
    // The retries change nothing one would want to hear.
    socket.receive({ type: "machine", machine: "connecting", connected: true });
    socket.receive({ type: "machine", machine: "down", connected: true });
    expect(message().disabled).toBe(false);
    expect(spoken(/machine cannot be reached/)).toHaveLength(1);
    socket.receive({ type: "machine", machine: "up", connected: true });
    expect(screen.queryByText(/cannot be reached. It reconnects/, banner)).toBeNull();
    expect(announced().at(-1)).toBe("The playground machine is connected.");
  });

  it("shows no lost machine while an admin connects it", async () => {
    const { socket } = await joined(ADA, { connected: false, machine: "down" });
    socket.receive({ type: "machine", machine: "connecting", connected: true });
    expect(spoken(/Connecting to the playground machine/)).toHaveLength(1);
    expect(screen.queryByText(/It reconnects/)).toBeNull();
  });

  it("asks nothing of a typist whose machine is down but patience", async () => {
    const { socket } = await joined(typist(BEN), { terminals: TERMINALS });
    socket.receive({ type: "machine", machine: "down", connected: true });
    expect(screen.queryByText(/An admin can allow you to type/)).toBeNull();
  });
});

describe("its own connection", () => {
  it("is shown as lost, and rejoins by itself with the same terminals", async () => {
    const { socket } = await joined(typist(BEN), { terminals: TERMINALS });
    const before = document.querySelector(".xterm-helper-textarea");
    socket.closeWith(1006);
    expect(
      screen.getByText(/connection to the session was lost/i, { selector: "header *" }),
    ).toBeTruthy();
    expect(button("Open terminal").disabled).toBe(true);
    await waitFor(() => expect(sockets).toHaveLength(2));
    expect(last().url).toContain("rejoin=tok-p-ben");
    last().open();
    last().receive(welcome(typist(BEN), { terminals: TERMINALS }));
    expect(screen.queryByText(/was lost/i, { selector: "header *" })).toBeNull();
    expect(document.querySelector(".xterm-helper-textarea")).toBe(before);
    expect(announced()).toEqual([
      "The connection to the session was lost. Reconnecting…",
      "Reconnected to the session.",
    ]);
  });

  it("tells a sender at once that a message could not be sent meanwhile", async () => {
    const { socket } = await joined();
    socket.closeWith(1006);
    fireEvent.change(message(), { target: { value: "hi" } });
    fireEvent.click(button("Send"));
    expect(await screen.findByText(/couldn't be sent/)).toBeTruthy();
    expect(message().value).toBe("hi");
  });

  it("ends when the window closes", async () => {
    const { socket, view } = await joined();
    view.unmount();
    expect(socket.closed).toBe(true);
  });
});

describe("live changes", () => {
  it("announces each once: permissions, terminals, the link, refusals", async () => {
    const { socket } = await joined(BEN, { terminals: [] });
    socket.receive(role(BEN.id, "typist", "allowed"));
    socket.receive({ type: "presence", participants: [ADA, typist(BEN)] });
    expect(announced()).toEqual(["You can now type."]);
    expect(button("Open terminal").disabled).toBe(false);
    socket.receive({ type: "terminal_opened", n: 1, name: "Terminal 1" });
    socket.receive({ type: "invite_replaced", invite_id: "new" });
    expect(announced()).toEqual([
      "You can now type.",
      "Terminal 1 opened.",
      "The invite link was replaced.",
    ]);
    socket.receive({ type: "error", code: "port_not_published" });
    socket.receive({ type: "error", code: "port_not_published" });
    expect(spoken(/no container publishes that port/i)).toHaveLength(1);
    fireEvent.click(button("Dismiss"));
    expect(screen.queryByText(/no container publishes/i, { selector: "header *" })).toBeNull();
  });

  it("announces the machine and its terminals, when one goes with the other", async () => {
    const { socket } = await joined(BEN, { terminals: TERMINALS });
    socket.receive({ type: "machine", machine: "down", connected: false });
    expect(announced()).toEqual([
      "Terminal 1 and Terminal 2 closed: an admin disconnected the machine.",
      "This session is not connected to the playground machine. An admin can connect it.",
    ]);
    expect(spoken(/not connected to the playground machine/)).toHaveLength(1);
  });

  it("announces withdrawn typing with the participants unpinned, and takes it away", async () => {
    const { socket } = await joined(typist(BEN), { terminals: TERMINALS });
    fireEvent.click(button("Unpin participants"));
    socket.receive(role(BEN.id, "watcher", "withdrawn"));
    expect(announced()).toEqual(["You can no longer type."]);
    expect(queryButton("Open terminal")).toBeNull();
  });

  it("copies the replaced link from then on", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", Object.assign(navigator, { clipboard: { writeText } }));
    const { socket } = await joined();
    socket.receive({ type: "invite_replaced", invite_id: "new" });
    fireEvent.click(button("Copy invite link"));
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/playground/s/new`);
    expect(storedIdentity("new")?.rejoin_token).toBe("tok-p-ben");
  });

  it("gives the browser more room while a page is open", async () => {
    const { socket } = await joined(typist(BEN), { ports: [{ port: 8080, container: "web" }] });
    const height = () =>
      Number(
        screen
          .getByRole("separator", { name: "Resize browser view" })
          .getAttribute("aria-valuenow"),
      );
    const before = height();
    socket.receive({ type: "page_ready", port: 8080, view_url: "/api/playground/view/tok/" });
    expect(height()).toBeGreaterThan(before);
    socket.receive({ type: "page_revoked", port: 8080 });
    expect(height()).toBe(before);
  });

  it("keeps the frame over a short interruption, until access really ends", async () => {
    const ports = [{ port: 8080, container: "web" }];
    const pages = [{ participant_id: BEN.id, port: 8080, path: "/" }];
    const { socket } = await joined(typist(BEN), { ports });
    fireEvent.click(button("8080 web"));
    const ready = {
      type: "page_ready",
      port: 8080,
      view_url: "/api/playground/view/tok/",
    } as const;
    socket.receive(ready);
    socket.receive({ type: "pages", pages });
    const title = "Page on port 8080 (web)";
    const before = screen.getByTitle(title);
    socket.closeWith(1006);
    expect(screen.getByTitle(title)).toBe(before);
    await waitFor(() => expect(last()).not.toBe(socket), { timeout: 5000 });
    const again = last();
    again.open();
    again.receive(welcome(typist(BEN), { ports, pages }));
    expect(screen.getByTitle(title)).toBe(before);
    again.receive(ready);
    expect(screen.getByTitle(title)).toBe(before);
    expect(again.messages()).toEqual([]);
    again.receive({ type: "page_revoked", port: 8080 });
    expect(screen.queryByTitle(title)).toBeNull();
  });

  it("after a reload closes the page the others still see", async () => {
    const { socket } = await joined(typist(BEN), {
      ports: [{ port: 8080, container: "web" }],
      pages: [{ participant_id: BEN.id, port: 8080, path: "/" }],
    });
    socket.receive({ type: "page_ready", port: 8080, view_url: "/api/playground/view/tok/" });
    expect(socket.messages()).toEqual([{ type: "close_page", port: 8080 }]);
  });

  it("opens, shows and closes a page of a container", async () => {
    const { socket } = await joined(typist(BEN), { ports: [{ port: 8080, container: "web" }] });
    fireEvent.click(button("8080 web"));
    const view_url = "/api/playground/view/tok/";
    socket.receive({ type: "page_ready", port: 8080, view_url });
    expect(screen.getByTitle("Page on port 8080 (web)").getAttribute("src")).toContain(view_url);
    // Unpinned it is hidden, not gone.
    fireEvent.click(button("Unpin browser view"));
    expect(screen.getByTitle("Page on port 8080 (web)")).toBeTruthy();
    socket.receive(role(BEN.id, "watcher", "withdrawn"));
    expect(screen.queryByTitle("Page on port 8080 (web)")).toBeNull();
    expect(socket.messages()).toEqual([{ type: "open_page", port: 8080, path: "/" }]);
  });
});

describe("AC-4, AC-18: machine controls", () => {
  it("are in the header, for nobody who only watches", async () => {
    const { socket } = await joined();
    for (const name of ["Connect", "Disconnect", "Manage", "Restore samples"]) {
      expect(queryButton(name)).toBeNull();
    }
    socket.receive(role(BEN.id, "typist", "allowed"));
    expect(button("Restore samples").closest("header")).toBeTruthy();
    expect(queryButton("Manage")).toBeNull();
  });

  it("show and announce an outcome once each, until dismissed", async () => {
    await joined(ADA);
    const left = { containers: 1, images: 0, volumes: 0, networks: 0 };
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ left })));
    fireEvent.click(button("Manage"));
    fireEvent.click(button("Reset playground"));
    fireEvent.click(button("Reset playground"));
    await waitFor(() => expect(spoken(/could not be removed: 1 container/)).toHaveLength(1));
    expect(screen.getAllByText(/could not be removed/)).toHaveLength(2);
    fireEvent.click(button("Dismiss"));
    expect(screen.getAllByText(/could not be removed/)).toHaveLength(1);
  });

  it("replace the link the copy button copies", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", Object.assign(navigator, { clipboard: { writeText } }));
    const { socket } = await joined(ADA);
    vi.mocked(fetch).mockImplementationOnce(async () => {
      socket.receive({ type: "invite_replaced", invite_id: "new" });
      return new Response(JSON.stringify({ invite_id: "new" }));
    });
    fireEvent.click(button("Manage"));
    fireEvent.click(button("New invite link"));
    fireEvent.click(button("New invite link"));
    await screen.findByText(/new link/i);
    expect(spoken(/link/i)).toHaveLength(1);
    fireEvent.click(button("Copy invite link"));
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/playground/s/new`);
  });
});

describe("AC-32: F6", () => {
  const f6 = (shiftKey = false) =>
    fireEvent.keyDown(document.activeElement ?? document.body, {
      key: "F6",
      keyCode: 117,
      shiftKey,
    });
  const where = () => {
    const el = document.activeElement;
    if (!el || el === document.body) return "nowhere";
    if (el.closest('section[aria-label="Terminals"]')) return "terminals";
    if (el.querySelector('section[aria-label="Browser"]')) return "browser";
    if (el.closest('section[aria-label="Participants"]')) return "participants";
    if (el.closest('section[aria-label="Chat"]')) return "chat";
    return el.closest("header") ? "header" : el.outerHTML.slice(0, 80);
  };
  const ORDER = ["terminals", "browser", "participants", "chat", "header"];

  it.each([
    ["with terminals", TERMINALS],
    ["without", []],
  ])("goes through every panel in order and back, %s", async (_, terminals) => {
    await joined(typist(BEN), { terminals });
    const seen = [1, 2, 3, 4, 5, 6].map(() => {
      f6();
      return where();
    });
    expect(seen).toEqual([...ORDER, "terminals"]);
    const back = [1, 2, 3, 4, 5].map(() => {
      f6(true);
      return where();
    });
    expect(back).toEqual([...ORDER].reverse());
  });

  it("opens the panels that are unpinned", async () => {
    await joined(typist(BEN), { terminals: TERMINALS });
    for (const name of ["Unpin browser view", "Unpin participants", "Unpin chat"]) {
      fireEvent.click(button(name));
    }
    act(() => (document.activeElement as HTMLElement).blur());
    const seen = ORDER.map(() => {
      f6();
      return where();
    });
    expect(seen).toEqual(ORDER);
  });

  it("starts from the header going back, and leaves other F6 keys and dialogs alone", async () => {
    await joined(ADA, { terminals: TERMINALS });
    fireEvent.keyDown(document.body, { key: "F6", ctrlKey: true });
    expect(where()).toBe("nowhere");
    f6(true);
    expect(where()).toBe("header");
    fireEvent.click(button("Remove Ben"));
    const dialog = screen.getByRole("dialog");
    button("Cancel").focus();
    f6();
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it("works in a stale session", async () => {
    stubServer({ state: info({ stale: true }) });
    renderPage();
    await screen.findByText("hello");
    f6();
    expect(where()).toBe("chat");
    f6();
    expect(where()).toBe("header");
    f6();
    expect(where()).toBe("chat");
  });
});
