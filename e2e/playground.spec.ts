// Spec 023 task 45: sessions, permissions and terminals, with real shells on the test stack's
// playground machine (AC-1 to AC-4, AC-6, AC-8 to AC-11, AC-19).
import type { Browser, BrowserContext, Locator, Page } from "@playwright/test";
import { appPathname, appUrl, expect, openContexts, signedInContext, test } from "./fixtures";
import type { KeycloakState } from "./global-setup";
import {
  cleanMachine,
  connectMachine,
  createPlaygroundSession,
  joinAsGuest,
  machineRun,
  runCommand,
  startSession,
} from "./playground-harness";

const GUEST = "Grace";
const SEEN_BY_ALL = "Everyone in the session sees this terminal.";
const NO_MACHINE = "This session is not connected to the playground machine.";
const CLOSED = "This terminal is closed: an admin disconnected the machine.";

test.describe.configure({ timeout: 30_000 });

const terminal = (page: Page, name = "Terminal 1") =>
  page.getByRole("tabpanel", { name, exact: true });
const screen = (page: Page, name?: string) => terminal(page, name).locator(".xterm-rows");
const keys = (page: Page, name?: string) => terminal(page, name).locator(".xterm-helper-textarea");
const button = (page: Page | Locator, name: string) =>
  page.getByRole("button", { name, exact: true });
const openButton = (page: Page) => button(page, "Open terminal");
const row = (page: Page, name: string) =>
  page.getByRole("list", { name: "Participants" }).getByRole("listitem").filter({ hasText: name });

/** What the window says under its header; the live region says it again. */
const bannerText = (page: Page, text: string) => page.getByRole("banner").getByText(text);

/** The server refused the last request; ready for the next refusal. */
async function expectForbidden(page: Page): Promise<void> {
  const refusal = bannerText(page, "That was refused: you are not allowed to do it.");
  await expect(refusal).toBeVisible();
  await button(page, "Dismiss").click();
  await expect(refusal).toHaveCount(0);
}

async function openTerminal(page: Page, name = "Terminal 1"): Promise<void> {
  await openButton(page).click();
  await expect(screen(page, name)).toContainText("$");
}

/** Through the warning that this gives full control and access to the home network. */
async function allowTyping(admin: Page, name: string): Promise<void> {
  await button(admin, `Allow typing for ${name}`).click();
  const warning = admin.getByRole("dialog", { name: `Allow ${name} to type?` });
  await expect(warning).toContainText("full control of the playground machine");
  await expect(warning).toContainText("access to the home network");
  await button(warning, "Allow typing").click();
  await expect(row(admin, name)).toContainText("Can type");
}

// Browser-side (a string: this package's tsconfig has no DOM lib). Keeps the session's socket at
// hand, to send what the page itself would not.
const KEEP_SOCKET = `
  window.WebSocket = new Proxy(WebSocket, {
    construct(Socket, args) {
      const socket = new Socket(...args);
      if (socket.url.includes("/playground/")) window.__socket = socket;
      return socket;
    },
  });
`;

async function sendRaw(page: Page, message: object): Promise<void> {
  const sent = await page.evaluate(
    `window.__socket.readyState === 1 && (window.__socket.send(${JSON.stringify(
      JSON.stringify(message),
    )}), true)`,
  );
  expect(sent).toBe(true);
}

const typeRaw = (page: Page, command: string) =>
  sendRaw(page, { type: "input", n: 1, data: `${command}\r` });

/** A connected session with a guest who watches. */
async function connectedWithGuest(browser: Browser, keycloak: KeycloakState) {
  const { context, page, invite } = await startSession(browser, keycloak);
  await connectMachine(page, invite);
  const { context: guestContext, page: guest } = await newGuest(browser, invite, GUEST);
  await expect(openButton(page)).toBeEnabled();
  return {
    page,
    guest,
    guestContext,
    invite,
    close: () => Promise.all([context.close(), guestContext.close()]),
  };
}

async function newGuest(
  browser: Browser,
  invite: string,
  name: string,
): Promise<{ context: BrowserContext; page: Page }> {
  const context = await browser.newContext();
  await context.addInitScript(KEEP_SOCKET);
  const page = await context.newPage();
  await joinAsGuest(page, invite, name);
  return { context, page };
}

/** The processes on the machine with exactly this command line, one a line. */
const running = (command: string) =>
  machineRun(`ps -eo args | { grep -xF '${command}' || true; }`).trim();

const file = (name: string) => machineRun(`cat ~/${name} 2>/dev/null || true`);

function cleanFiles(): void {
  machineRun("rm -f ~/e2e45-*");
}

test.beforeAll(() => {
  cleanMachine();
  cleanFiles();
});
test.afterAll(() => {
  cleanMachine();
  cleanFiles();
});

test("AC-1, AC-2: only admins start a session; anyone with its link joins, up to 5", async ({
  browser,
  keycloak,
}) => {
  const { context, page } = await signedInContext(browser, keycloak, "admin1");
  const editor = await signedInContext(browser, keycloak, "editor1");
  const contexts = await openContexts(browser, 5);
  try {
    for (const refused of [editor.page, await (contexts[0] as BrowserContext).newPage()]) {
      await refused.goto(appUrl("/playground"));
      await expect(refused.getByRole("heading").first()).toBeVisible();
      await expect(button(refused, "Start session")).toHaveCount(0);
      const answer = await refused.request.post(appUrl("/api/playground/sessions"));
      expect(answer.status()).toBe(403);
    }

    await page.goto(appUrl("/playground"));
    await button(page, "Start session").click();
    await page.waitForURL(/\/playground\/s\/[\w-]+$/);
    const invite = appPathname(page.url()).split("/").pop() ?? "";
    await expect(row(page, "(you)")).toContainText("Admin");

    await editor.page.goto(appUrl(`/playground/s/${invite}`));
    await expect(row(editor.page, "(you)")).toContainText("Watching");
    for (const [i, guestContext] of contexts.slice(0, 3).entries()) {
      const guest = await guestContext.newPage();
      await joinAsGuest(guest, invite, `Guest ${i}`);
      await expect(row(guest, "(you)")).toContainText("Watching");
    }
    await expect(
      page.getByRole("list", { name: "Participants" }).getByRole("listitem"),
    ).toHaveCount(5);

    const sixth = await (contexts[4] as BrowserContext).newPage();
    await sixth.goto(appUrl(`/playground/s/${invite}`));
    await sixth.getByLabel("Your name").fill("Sixth");
    await button(sixth, "Join").click();
    await expect(sixth.getByRole("heading", { name: "This session is full" })).toBeVisible();
  } finally {
    await Promise.all([context, editor.context, ...contexts].map((c) => c.close()));
  }
});

test("AC-3: a guest types once an admin allows it through the warning, and not when withdrawn", async ({
  browser,
  keycloak,
}) => {
  const { page, guest, guestContext, close } = await connectedWithGuest(browser, keycloak);
  try {
    await openTerminal(page);

    // Watching: nothing typed arrives, not even sent past the page.
    await expect(screen(guest)).toContainText("$");
    await expect(row(guest, "(you)")).toContainText("Watching");
    await expect(openButton(guest)).toHaveCount(0);
    await expect(terminal(guest)).toContainText("Read only. An admin can allow you to type.");
    await runCommand(terminal(guest), "echo watcher-keys >> ~/e2e45-typed");
    await typeRaw(guest, "echo watcher-raw >> ~/e2e45-typed");
    await expectForbidden(guest);

    // The warning can be declined.
    await button(page, `Allow typing for ${GUEST}`).click();
    await button(page.getByRole("dialog"), "Cancel").click();
    await expect(row(page, GUEST)).toContainText("Watching");

    await allowTyping(page, GUEST);
    await expect(row(guest, "(you)")).toContainText("Can type");
    await expect(openButton(guest)).toBeEnabled();
    await runCommand(terminal(guest), "echo allowed-keys >> ~/e2e45-typed");
    await expect.poll(() => file("e2e45-typed"), { intervals: [100] }).toBe("allowed-keys\n");
    await typeRaw(guest, "echo allowed-raw >> ~/e2e45-typed");
    await expect
      .poll(() => file("e2e45-typed"), { intervals: [100] })
      .toBe("allowed-keys\nallowed-raw\n");

    // In this session only.
    const other = await createPlaygroundSession(page.request);
    const otherTab = await guestContext.newPage();
    await joinAsGuest(otherTab, other, GUEST);
    await expect(row(otherTab, "(you)")).toContainText("Watching");
    await otherTab.close();

    await button(page, `Withdraw typing from ${GUEST}`).click();
    await expect(row(guest, "(you)")).toContainText("Watching");
    await expect(openButton(guest)).toHaveCount(0);
    await runCommand(terminal(guest), "echo withdrawn-keys >> ~/e2e45-typed");
    await typeRaw(guest, "echo withdrawn-raw >> ~/e2e45-typed");
    await expectForbidden(guest);
    await sendRaw(guest, { type: "open_terminal" });
    await expectForbidden(guest);

    // What the admin types later arrives, and nothing of theirs came before it.
    await runCommand(terminal(page), "echo admin >> ~/e2e45-typed");
    await expect
      .poll(() => file("e2e45-typed"), { intervals: [100] })
      .toBe("allowed-keys\nallowed-raw\nadmin\n");
    await expect(page.getByRole("tab", { name: "Terminal 2" })).toHaveCount(0);
  } finally {
    await close();
  }
});

test("AC-4: removed, a typist is out and rejoins as a watcher; a new link replaces the old", async ({
  browser,
  keycloak,
}) => {
  const { page, guest, invite, close } = await connectedWithGuest(browser, keycloak);
  const [oldLink, newLink] = await openContexts(browser, 2);
  if (!oldLink || !newLink) throw new Error("could not open two contexts");
  try {
    await openTerminal(page);
    await allowTyping(page, GUEST);
    await runCommand(terminal(guest), "echo one >> ~/e2e45-removed");
    await expect.poll(() => file("e2e45-removed"), { intervals: [100] }).toBe("one\n");

    await button(page, `Remove ${GUEST}`).click();
    const question = page.getByRole("dialog", { name: `Remove ${GUEST}?` });
    await button(question, "Remove").click();
    await expect(
      guest.getByRole("heading", { name: "You were removed from this session" }),
    ).toBeVisible();
    await expect(row(page, GUEST)).toHaveCount(0);

    await button(guest, "Join again").click();
    await expect(row(guest, "(you)")).toContainText("Watching");
    await runCommand(terminal(guest), "echo two >> ~/e2e45-removed");
    await runCommand(terminal(page), "echo three >> ~/e2e45-removed");
    await expect.poll(() => file("e2e45-removed"), { intervals: [100] }).toBe("one\nthree\n");

    // A new link, as the copy button gives it.
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await button(page, "Manage").click();
    await button(page.getByRole("dialog"), "New invite link").click();
    const replace = page.getByRole("dialog", { name: "Replace the invite link?" });
    await button(replace, "New invite link").click();
    await expect(bannerText(page, "“Copy invite link” copies the new link.")).toBeVisible();
    await page.getByRole("button", { name: /copy invite link/i }).click();
    const copied = (await page.evaluate("navigator.clipboard.readText()")) as string;
    const replaced = appPathname(copied).split("/").pop() ?? "";
    expect(replaced).not.toBe(invite);

    const refused = await oldLink.newPage();
    await refused.goto(appUrl(`/playground/s/${invite}`));
    await refused.getByLabel("Your name").fill("Too late");
    await button(refused, "Join").click();
    await expect(refused.getByText("Session not found")).toBeVisible();
    await joinAsGuest(await newLink.newPage(), replaced, "Newcomer");
    for (const p of [page, guest]) await expect(row(p, "Newcomer")).toContainText("Watching");
    // Those present stay, with what they had.
    await expect(row(guest, "(you)")).toBeVisible();
    await runCommand(terminal(page), "echo still-$((40 + 5))");
    await expect(screen(guest)).toContainText("still-45");
  } finally {
    await Promise.all([close(), oldLink.close(), newLink.close()]);
  }
});

test("AC-9: what a command prints is seen by both, live, under the notice that all see it", async ({
  browser,
  keycloak,
}) => {
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  try {
    await openTerminal(page);
    for (const p of [page, guest]) {
      await expect(terminal(p).getByText(SEEN_BY_ALL)).toBeVisible();
    }
    // Live: the second part is printed only after both have seen the first.
    await runCommand(
      terminal(page),
      "echo first-$((40 + 5)); until [ -e ~/e2e45-go ]; do sleep 0.1; done; echo second-$((40 + 5))",
    );
    for (const p of [page, guest]) await expect(screen(p)).toContainText("first-45");
    for (const p of [page, guest]) await expect(screen(p)).not.toContainText("second-45");
    machineRun("touch ~/e2e45-go");
    for (const p of [page, guest]) await expect(screen(p)).toContainText("second-45");
    const rows = await screen(page).locator("> div").allTextContents();
    await expect(screen(guest).locator("> div")).toHaveText(rows);
  } finally {
    await close();
  }
});

test("AC-10: interrupt and resize reach the program, and others see who types", async ({
  browser,
  keycloak,
}) => {
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  try {
    await openTerminal(page);
    const sleep = "sleep 4545";
    await runCommand(terminal(page), sleep);
    await expect(terminal(guest).getByText(/^\S.* is typing$/)).toBeVisible();
    await expect(terminal(page).getByText(/is typing$/)).toHaveCount(0);
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe(sleep);
    await keys(page).press("Control+C");
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe("");
    await expect(terminal(guest).getByText(/is typing$/)).toHaveCount(0, { timeout: 10_000 });

    // The running program is told, and sees the size that everyone shows.
    await runCommand(
      terminal(page),
      `bash -c 'trap "echo size=\\$(stty size)=" WINCH; echo ready-$((40 + 5)); while :; do sleep 0.1; done'`,
    );
    await expect(screen(page)).toContainText("ready-");
    const rows = (p: Page) => screen(p).locator("> div").count();
    const before = await rows(page);
    await page.setViewportSize({ width: 1500, height: 1000 });
    await expect.poll(() => rows(page)).toBeGreaterThan(before);
    await expect
      .poll(async () => {
        const text = (await screen(page).textContent()) ?? "";
        const last = [...text.matchAll(/size=(\d+) (\d+)=/g)].at(-1);
        return Number(last?.[1]) === (await rows(page));
      })
      .toBe(true);
    await expect.poll(() => rows(guest)).toBe(await rows(page));
    await keys(page).press("Control+C");
  } finally {
    await close();
  }
});

test("AC-8: four terminals, each its own, and no fifth", async ({ browser, keycloak }) => {
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  const names = [1, 2, 3, 4].map((n) => `Terminal ${n}`);
  try {
    for (const name of names) await openTerminal(page, name);
    await page.getByRole("radio", { name: "Side by side" }).click();
    for (const [i, name] of names.entries()) {
      await runCommand(terminal(page, name), `mine=own-${i}`);
      await runCommand(terminal(page, name), "docker ps -q && echo docker-$mine-$((40 + 5))");
    }
    for (const [i, name] of names.entries()) {
      await expect(screen(page, name)).toContainText(`docker-own-${i}-45`);
    }

    const limit = "At most 4 terminals can be open. Close one to open another.";
    await expect(openButton(page)).toBeDisabled();
    await expect(page.getByText(limit).first()).toBeVisible();
    // Refused by the server too.
    await allowTyping(page, GUEST);
    await sendRaw(guest, { type: "open_terminal" });
    await expect(guest.getByText(limit).first()).toBeVisible();
    await expect(page.getByRole("tab")).toHaveCount(4);

    // A name, and room for another once one is closed.
    await page.getByRole("tab", { name: "Terminal 3" }).click();
    await button(page, "Rename Terminal 3").click();
    const rename = page.getByRole("dialog", { name: "Rename terminal" });
    await rename.getByLabel("Name").fill("Logs");
    await button(rename, "Rename").click();
    await expect(guest.getByRole("tab", { name: "Logs" })).toBeVisible();
    await button(page, "Close Logs").click();
    await expect(openButton(page)).toBeEnabled();
  } finally {
    await close();
  }
});

test("AC-11: after a reload, the recent output and a counter that went on", async ({
  browser,
  keycloak,
}) => {
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  const ticks = async (p: Page) => {
    const text = (await screen(p).textContent()) ?? "";
    return [...text.matchAll(/tick-(\d+)\./g)].map((m) => Number(m[1]));
  };
  const last = async (p: Page) => (await ticks(p)).at(-1) ?? 0;
  try {
    await openTerminal(page);
    await runCommand(
      terminal(page),
      "i=0; while :; do i=$((i+1)); echo tick-$i.; echo $i > ~/e2e45-count; sleep 0.3; done",
    );
    for (const p of [guest, page]) {
      await expect.poll(() => last(p), { intervals: [100] }).toBeGreaterThan(3);
      const before = await last(p);
      await p.reload();
      await expect.poll(() => last(p), { intervals: [100] }).toBeGreaterThan(before);
      // Printed before the reload, shown after it; the same counter, with no gap.
      const shown = await ticks(p);
      expect(shown).toContain(before);
      expect(shown).toEqual(shown.map((_, i) => (shown[0] ?? 0) + i));
      const now = await last(p);
      await expect.poll(() => last(p), { intervals: [100] }).toBeGreaterThan(now);
      expect(Number(file("e2e45-count"))).toBeGreaterThanOrEqual(now);
    }
    // The terminal that was reloaded can be typed in as before.
    await keys(page).press("Control+C");
    await runCommand(terminal(page), "echo back-$((40 + 5))");
    await expect(screen(guest)).toContainText("back-45");
  } finally {
    await close();
  }
});

test("AC-6: a second session is refused, and connects once it takes the machine over", async ({
  browser,
  keycloak,
}) => {
  const a = await connectedWithGuest(browser, keycloak);
  const b = await a.page.context().newPage();
  try {
    await openTerminal(a.page);
    const sleep = "sleep 4546";
    await runCommand(terminal(a.page), sleep);
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe(sleep);

    const invite = await createPlaygroundSession(b.request);
    await b.goto(appUrl(`/playground/s/${invite}`));
    await expect(bannerText(b, NO_MACHINE)).toBeVisible();
    await expect(openButton(b)).toBeDisabled();

    // Refused, naming the one that has it; declined, nothing changes.
    const busy = b.getByRole("dialog", { name: "The playground machine is in use" });
    await button(b, "Connect").click();
    await expect(busy).toContainText(
      /The playground session “Docker playground”, hosted by admin1, last active .+, is connected to it/,
    );
    await button(busy, "Cancel").click();
    await expect(button(b, "Connect")).toBeVisible();
    await expect(terminal(a.page).getByText(CLOSED)).toHaveCount(0);
    expect(running(sleep)).toBe(sleep);

    await button(b, "Connect").click();
    await button(busy, "Disconnect it and connect").click();
    await expect(button(b, "Disconnect")).toBeVisible();
    for (const p of [a.page, a.guest]) {
      await expect(terminal(p).getByText(CLOSED)).toBeVisible();
      await expect(bannerText(p, NO_MACHINE)).toBeVisible();
    }
    await expect(openButton(a.page)).toBeDisabled();
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe("");

    await openTerminal(b);
    await runCommand(terminal(b), "echo taken-$((40 + 5))");
    await expect(screen(b)).toContainText("taken-45");
    await expect(screen(a.guest)).not.toContainText("taken-45");
  } finally {
    await a.close();
  }
});

test("AC-19: disconnect closes terminals and pages at once, until an admin reconnects", async ({
  browser,
  keycloak,
}) => {
  machineRun("docker run -d --rm --name static -p 8080:80 nginx:alpine-slim");
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  const frame = page.frameLocator("iframe");
  const port = page
    .getByRole("list", { name: "Published ports" })
    .getByRole("button", { name: "8080 static" });
  try {
    await openTerminal(page);
    const sleep = "sleep 4547";
    await runCommand(terminal(page), sleep);
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe(sleep);
    await allowTyping(page, GUEST);
    await port.click();
    await expect(frame.getByRole("heading", { name: "Welcome to nginx!" })).toBeVisible();
    const view = (await page.locator("iframe").getAttribute("src")) ?? "";

    await button(page, "Disconnect").click();
    for (const p of [page, guest]) {
      await expect(terminal(p).getByText(CLOSED)).toBeVisible();
      await expect(bannerText(p, NO_MACHINE)).toBeVisible();
      await expect(openButton(p)).toBeDisabled();
    }
    await expect(page.locator("iframe")).toHaveCount(0);
    expect((await page.request.get(view)).status()).toBe(403);
    await expect.poll(() => running(sleep), { intervals: [100] }).toBe("");
    // The container is not part of it.
    expect(machineRun("docker ps --format '{{.Names}}'")).toBe("static\n");

    // Refused by the server too: a typist, but there is nothing to type on.
    await sendRaw(guest, { type: "open_terminal" });
    await expect(
      bannerText(guest, "That was refused: the playground machine is not connected."),
    ).toBeVisible();

    await button(page, "Connect").click();
    await expect(button(page, "Disconnect")).toBeVisible();
    await expect(openButton(page)).toBeEnabled();
    await openButton(page).click();
    await expect(page.getByRole("tab", { selected: true })).not.toContainText("closed");
    const name = (await page.getByRole("tab", { selected: true }).textContent()) ?? "";
    await runCommand(terminal(page, name.trim()), "echo again-$((40 + 5))");
    await expect(screen(guest, name.trim())).toContainText("again-45");
    await port.click();
    await expect(frame.getByRole("heading", { name: "Welcome to nginx!" })).toBeVisible();
  } finally {
    await close();
  }
});
