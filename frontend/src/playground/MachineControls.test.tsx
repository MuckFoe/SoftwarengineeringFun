import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MachineControls } from "./MachineControls";
import { initialPlaygroundState, type PlaygroundState } from "./playgroundState";
import type { Role } from "./playgroundTypes";

// Spec 023 task 30: AC-4, AC-6, AC-17 to AC-19. Only the network is stubbed, at its boundary
// (plan.md "Contracts — HTTP").

interface Sent {
  method: string;
  path: string;
  body: unknown;
  token: string | null;
}

let sent: Sent[] = [];
let answer: (request: Sent) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const ok = () => new Response(null, { status: 200 });

beforeEach(() => {
  sent = [];
  answer = ok;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = {
        method: init?.method ?? "GET",
        path: new URL(String(input), "http://localhost").pathname.replace(
          "/api/playground/sessions/",
          "",
        ),
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
        token: new Headers(init?.headers).get("X-Rejoin-Token"),
      };
      sent.push(request);
      return answer(request);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function as(role: Role, extra: Partial<PlaygroundState> = {}): PlaygroundState {
  return {
    ...initialPlaygroundState,
    you: { participant_id: "p", name: "Ada", role },
    online: true,
    connected: true,
    machine: "up",
    ...extra,
  };
}

function setup(state: PlaygroundState) {
  const onNotice = vi.fn();
  const session = { invite: "abc", rejoinToken: "tok" };
  const element = (s: PlaygroundState) => (
    <MachineControls state={s} session={session} onNotice={onNotice} />
  );
  const view = render(element(state));
  return {
    session,
    onNotice,
    becomes: (s: PlaygroundState) => view.rerender(element(s)),
    unmount: view.unmount,
    /** The outcome on show. */
    notice: () => onNotice.mock.lastCall?.[0] as { tone: string; text: string } | null | undefined,
  };
}

const buttons = () => screen.queryAllByRole("button").map((b) => b.textContent);
const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const click = (name: string) => fireEvent.click(button(name));
const dialog = () => screen.getByRole("dialog");
const inDialog = (name: string) =>
  within(dialog()).getByRole("button", { name }) as HTMLButtonElement;
const confirm = (name: string) => fireEvent.click(inDialog(name));
/** As an admin: the question behind one of the Manage dialog's actions. */
const ask = (name: string) => {
  click("Manage");
  confirm(name);
};
const noDialog = () => expect(screen.queryByRole("dialog")).toBeNull();

describe("who sees what (FR-5)", () => {
  it("a watcher nothing", () => {
    setup(as("watcher"));
    expect(buttons()).toEqual([]);
  });

  it("a typist only Restore samples", () => {
    setup(as("typist"));
    expect(buttons()).toEqual(["Restore samples"]);
  });

  it("an admin everything", () => {
    const { becomes } = setup(as("admin"));
    expect(buttons()).toEqual(["Disconnect", "Manage"]);
    becomes(as("admin", { connected: false, machine: "down" }));
    expect(buttons()).toEqual(["Connect", "Manage"]);
    click("Manage");
    for (const name of ["New invite link", "Restore samples", "Reset playground", "Delete session"])
      expect(inDialog(name)).toBeTruthy();
  });

  it("drops a question whose answer is no longer theirs to give", () => {
    const { becomes } = setup(as("admin"));
    ask("Reset playground");
    becomes(as("typist"));
    noDialog();
    click("Restore samples");
    becomes(as("watcher"));
    noDialog();
    becomes(as("admin"));
    noDialog();
    expect(sent).toEqual([]);
  });
});

describe("AC-18: reset", () => {
  it("says it covers everything in Docker on the machine; cancel sends nothing", () => {
    setup(as("admin"));
    ask("Reset playground");
    expect(dialog().textContent).toMatch(/every container, image, volume, network/i);
    expect(dialog().textContent).toMatch(/on the playground machine, not only this session's/i);
    confirm("Cancel");
    noDialog();
    ask("Reset playground");
    confirm("Close");
    noDialog();
    expect(sent).toEqual([]);
  });

  it("sends nothing on Return alone", () => {
    setup(as("admin"));
    ask("Reset playground");
    fireEvent.submit(dialog().querySelector("form") as HTMLFormElement);
    expect(sent).toEqual([]);
  });

  it("resets once confirmed, saying so meanwhile and after", async () => {
    let finish: (res: Response) => void = () => {};
    answer = () => new Promise((resolve) => (finish = resolve));
    const { notice } = setup(as("admin"));
    ask("Reset playground");
    confirm("Reset playground");
    noDialog();
    expect(sent).toEqual([{ method: "POST", path: "abc/reset", body: undefined, token: null }]);
    expect(notice()?.text).toMatch(/resetting/i);
    // Not a second one meanwhile.
    ask("Reset playground");
    expect(inDialog("Reset playground").disabled).toBe(true);
    finish(json({ left: { containers: 0, images: 0, volumes: 0, networks: 0 } }));
    await waitFor(() => expect(notice()?.text).toBe("The playground was reset."));
    expect(notice()?.tone).toBe("info");
    expect(inDialog("Reset playground").disabled).toBe(false);
  });

  it("shows what could not be removed", async () => {
    answer = () => json({ left: { containers: 1, images: 2, volumes: 0, networks: 1 } });
    const { notice } = setup(as("admin"));
    ask("Reset playground");
    confirm("Reset playground");
    await waitFor(() => expect(notice()?.tone).toBe("warning"));
    expect(notice()?.text).toContain("1 container, 2 images, 1 network");
    expect(notice()?.text).not.toContain("volume");
  });

  it("cannot be confirmed without the machine, and says why", () => {
    const { becomes } = setup(as("admin", { machine: "down" }));
    ask("Reset playground");
    expect(inDialog("Reset playground").disabled).toBe(true);
    expect(dialog().textContent).toMatch(/machine is not connected/i);
    becomes(as("admin"));
    expect(inDialog("Reset playground").disabled).toBe(false);
  });

  it.each([
    ["is refused", () => json({ code: "not_connected" }, 409), /machine is not connected/i],
    ["fails", () => json({}, 500), /could not/i],
    ["gets no answer", () => Promise.reject(new Error("offline")), /no answer/i],
  ])("says so when it %s", async (_, response, text) => {
    answer = response;
    const { notice } = setup(as("admin"));
    ask("Reset playground");
    confirm("Reset playground");
    await waitFor(() => expect(notice()?.text).toMatch(text));
    expect(notice()?.tone).toBe("warning");
  });
});

describe("AC-6, AC-19: connect and disconnect", () => {
  const OFF = as("admin", { connected: false, machine: "down" });
  const busy = (owner: unknown) => () => json({ code: "machine_busy", owner }, 409);
  const PRESENTATION = { kind: "presentation", title: "Docker basics", invite_id: "x" };
  const HOSTED = {
    kind: "playground",
    title: "Docker playground",
    invite_id: "y",
    host_name: "Ada",
    last_active_at: "2026-12-01T09:20:00Z",
  };

  it("connects without taking over", async () => {
    const { notice } = setup(OFF);
    click("Connect");
    expect(sent).toEqual([
      { method: "POST", path: "abc/connect", body: { take_over: false }, token: null },
    ]);
    // Not twice at once.
    click("Connect");
    expect(sent).toHaveLength(1);
    await waitFor(() => expect(notice()).toBeNull());
    noDialog();
  });

  it.each([
    [PRESENTATION, /presentation “Docker basics”/],
    [{ ...PRESENTATION, kind: "playground", title: "Docker playground" }, /“Docker playground”/],
    [HOSTED, /“Docker playground”, hosted by Ada, last active .*2026/],
    [null, /another session/i],
  ])("names the session that has the machine: %o", async (owner, name) => {
    answer = busy(owner);
    setup(OFF);
    click("Connect");
    expect((await screen.findByRole("dialog")).textContent).toMatch(name);
    expect(dialog().textContent).toMatch(/terminals and browser views .*close/i);
  });

  it("takes over only by the explicit choice", async () => {
    answer = busy(PRESENTATION);
    const { becomes } = setup(OFF);
    click("Connect");
    await screen.findByRole("dialog");
    fireEvent.submit(dialog().querySelector("form") as HTMLFormElement);
    confirm("Cancel");
    noDialog();
    expect(sent.map((s) => s.body)).toEqual([{ take_over: false }]);
    await waitFor(() => {
      click("Connect");
      expect(sent).toHaveLength(2);
    });
    await screen.findByRole("dialog");
    answer = ok;
    confirm("Disconnect it and connect");
    noDialog();
    expect(sent.map((s) => s.body)).toEqual([
      { take_over: false },
      { take_over: false },
      { take_over: true },
    ]);
    becomes(as("admin"));
    expect(button("Disconnect")).toBeTruthy();
  });

  it("drops the busy dialog once this session is connected", async () => {
    answer = busy(PRESENTATION);
    const { becomes } = setup(OFF);
    click("Connect");
    await screen.findByRole("dialog");
    becomes(as("admin"));
    noDialog();
  });

  it.each([
    ["not_configured", 503, /not configured/i],
    ["session_stale", 409, /stale/i],
    ["forbidden", 403, /not allowed/i],
  ])("says why it was refused: %s", async (code, status, text) => {
    answer = () => json({ code }, status);
    const { notice } = setup(OFF);
    click("Connect");
    await waitFor(() => expect(notice()?.text).toMatch(text));
  });

  it("disconnects without asking, also while the machine cannot be reached", async () => {
    setup(as("admin", { machine: "connecting" }));
    click("Disconnect");
    noDialog();
    expect(sent).toEqual([
      { method: "POST", path: "abc/disconnect", body: undefined, token: null },
    ]);
  });

  it("can disconnect while a reset is running", () => {
    answer = () => new Promise(() => {});
    setup(as("admin"));
    ask("Reset playground");
    confirm("Reset playground");
    click("Disconnect");
    expect(sent.map((s) => s.path)).toEqual(["abc/reset", "abc/disconnect"]);
  });
});

describe("AC-17: restore samples", () => {
  it("tells a typist what it does to terminals there, and sends their token", async () => {
    const { notice } = setup(as("typist"));
    click("Restore samples");
    expect(dialog().textContent).toMatch(/changes .*~\/samples.* lost/i);
    expect(dialog().textContent).toMatch(/terminal.*removed folder.*cd ~\/samples/i);
    confirm("Cancel");
    expect(sent).toEqual([]);
    click("Restore samples");
    confirm("Restore samples");
    expect(sent).toEqual([
      { method: "POST", path: "abc/samples/restore", body: undefined, token: "tok" },
    ]);
    await waitFor(() => expect(notice()?.text).toMatch(/samples were restored/i));
  });

  it("is an admin's too", () => {
    setup(as("admin"));
    ask("Restore samples");
    confirm("Restore samples");
    expect(sent[0]?.path).toBe("abc/samples/restore");
  });
});

describe("AC-4: new invite link", () => {
  it("asks, then requests it under the link then in use", async () => {
    answer = () => json({ invite_id: "new" });
    const { session, notice } = setup(as("admin"));
    ask("New invite link");
    expect(dialog().textContent).toMatch(/everyone .* stays/i);
    confirm("Cancel");
    expect(sent).toEqual([]);
    session.invite = "second";
    ask("New invite link");
    confirm("New invite link");
    expect(sent).toEqual([{ method: "POST", path: "second/invite", body: undefined, token: null }]);
    await waitFor(() => expect(notice()?.text).toMatch(/replaced/));
  });
});

describe("delete", () => {
  it("asks first, then deletes for everyone", () => {
    answer = () => new Response(null, { status: 204 });
    setup(as("admin"));
    ask("Delete session");
    expect(dialog().textContent).toMatch(/for everyone/i);
    confirm("Cancel");
    expect(sent).toEqual([]);
    ask("Delete session");
    confirm("Delete session");
    expect(sent.map(({ method, path }) => [method, path])).toEqual([["DELETE", "abc"]]);
  });

  it("says nothing once the session's window is gone", async () => {
    answer = () => json({}, 500);
    const { onNotice, unmount } = setup(as("admin"));
    ask("Delete session");
    confirm("Delete session");
    onNotice.mockClear();
    unmount();
    await new Promise((resolve) => setTimeout(resolve));
    expect(onNotice).not.toHaveBeenCalled();
  });
});

describe("keyboard and connection", () => {
  it("returns the focus to the button a question came from", () => {
    setup(as("admin"));
    button("Manage").focus();
    ask("Reset playground");
    inDialog("Cancel").focus(); // the browser's showModal, which jsdom lacks, moves it in
    confirm("Cancel");
    expect(document.activeElement).toBe(button("Manage"));
  });

  it("keeps the dialogs out of the header's toolbar", () => {
    setup(as("admin"));
    click("Manage");
    expect(dialog().parentElement).toBe(document.body);
  });

  it("sends nothing while the session's own connection is down", () => {
    const { notice } = setup(as("admin", { online: false }));
    click("Disconnect");
    expect(sent).toEqual([]);
    expect(notice()?.text).toMatch(/connection to the session/i);
    ask("Delete session");
    confirm("Delete session");
    expect(sent).toEqual([]);
  });
});
