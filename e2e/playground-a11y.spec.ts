/// <reference lib="dom" />
// Spec 023 task 49: the playground by keyboard alone, without axe violations, still under reduced
// motion (AC-32), and where it shows outside its own pages: tile, dock and "Jump to anything", as
// admin, non-admin, guest and chess invitee (AC-22, AC-23). The look matrix is in
// audi/matrix-playground.spec.ts.
import AxeBuilder from "@axe-core/playwright";
import type { Locator, Page } from "@playwright/test";
import { expectReducedMotion } from "./audi/checks";
import { appPathname, appUrl, expect, signedInContext, test } from "./fixtures";
import {
  cleanMachine,
  connectMachine,
  joinAsGuest,
  machineRun,
  runCommand,
  startSession,
} from "./playground-harness";

const GUEST = "Grace";
const DESK = { width: 1024, height: 768 };

test.describe.configure({ timeout: 40_000 });
test.use({ viewport: DESK });
test.beforeAll(() => cleanMachine());
test.afterAll(() => cleanMachine());

const button = (page: Page | Locator, name: string) =>
  page.getByRole("button", { name, exact: true });
const terminal = (page: Page, name = "Terminal 1") =>
  page.getByRole("tabpanel", { name, exact: true });
const screen = (page: Page) => terminal(page).locator(".xterm-rows");
const keys = (page: Page) => terminal(page).locator(".xterm-helper-textarea");
const row = (page: Page, name: string) =>
  page.getByRole("list", { name: "Participants" }).getByRole("listitem").filter({ hasText: name });

async function expectNoViolations(page: Page): Promise<void> {
  // Colours are read once settled, not half way through a transition.
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect
    .poll(() => page.evaluate(() => document.getAnimations().filter((x) => x.playState === "running").length))
    .toBe(0);
  // A container's page is not the app's.
  const axe = await new AxeBuilder({ page }).exclude("iframe").analyze();
  expect
    .soft(
      axe.violations.flatMap((v) => v.nodes.map((n) => `${v.id} ${n.target.join(" ")}: ${n.failureSummary}`)),
      "axe violations",
    )
    .toEqual([]);
}

/** Presses `key` until `target` has the focus, with a visible ring on the way there. */
async function moveTo(page: Page, target: Locator, key = "Tab", max = 40): Promise<void> {
  await expect(target).toBeVisible();
  for (let i = 0; i < max; i++) {
    if (await target.evaluate((el) => el === document.activeElement)) {
      const ring = await target.evaluate((el) => {
        const s = getComputedStyle(el);
        const inTerminal = el.closest("[data-terminal-host]")?.closest("section");
        const outline = inTerminal ? getComputedStyle(inTerminal).outlineStyle : s.outlineStyle;
        return outline !== "none" || (s.boxShadow !== "none" && s.boxShadow !== "");
      });
      expect(ring, "a visible focus ring").toBe(true);
      return;
    }
    await page.keyboard.press(key);
  }
  await expect(target).toBeFocused({ timeout: 100 });
}

test("AC-32: start, connect, open a terminal, run, leave, allow a guest and disconnect by keyboard", async ({
  browser,
  keycloak,
}) => {
  const { context, page } = await signedInContext(browser, keycloak, "admin1", "/playground", {
    viewport: DESK,
    reducedMotion: "reduce",
  });
  const guestContext = await browser.newContext();
  try {
    await expect(page.getByRole("tab", { name: "Sessions" })).toBeVisible();
    await expectNoViolations(page);
    await moveTo(page, button(page, "Start session"));
    await page.keyboard.press("Enter");
    await page.waitForURL(/\/playground\/s\/[\w-]+$/);
    await expect(row(page, "(you)")).toBeVisible();
    await expectNoViolations(page);

    // The header's controls are one stop; the arrow keys move in it. F6 goes there too.
    await page.keyboard.press("Shift+F6");
    await moveTo(page, button(page, "Connect"), "ArrowRight");
    await page.keyboard.press("Enter");
    const busy = button(page, "Disconnect it and connect");
    await expect(button(page, "Disconnect").or(busy)).toBeVisible();
    // Another session's machine, left by an earlier spec file.
    if (await busy.isVisible()) {
      await moveTo(page, busy);
      await page.keyboard.press("Enter");
    }
    await expect(button(page, "Disconnect")).toBeVisible();

    await expect(button(page, "Open terminal")).toBeEnabled();
    await moveTo(page, button(page, "Open terminal"));
    await page.keyboard.press("Enter");
    await expect(keys(page)).toBeFocused();
    await expect(screen(page)).toContainText("$");
    await page.keyboard.type("echo by-keyboard-$((40 + 9))");
    await page.keyboard.press("Enter");
    await expect(screen(page)).toContainText("by-keyboard-49");
    await expectNoViolations(page);
    await expectReducedMotion(page);

    // Tab is the program's; F6 leaves, forwards and back, and is written below the terminal.
    await page.keyboard.press("Tab");
    await expect(keys(page)).toBeFocused();
    await expect(
      terminal(page).getByText("F6 leaves the terminal, Shift+F6 goes back."),
    ).toBeVisible();
    await page.keyboard.press("F6");
    await expect(page.getByRole("region", { name: "Ports and pages" })).toBeFocused();
    await page.keyboard.press("Shift+F6");
    await expect(keys(page)).toBeFocused();
    await page.keyboard.press("F6");
    await page.keyboard.press("F6");
    await expect(page.getByRole("region", { name: "Participants" })).toBeFocused();

    const invite = appPathname(page.url()).split("/").pop() ?? "";
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, GUEST);
    await moveTo(page, button(page, `Allow typing for ${GUEST}`));
    await page.keyboard.press("Enter");
    const warning = page.getByRole("dialog", { name: `Allow ${GUEST} to type?` });
    await expect(warning).toBeVisible();
    await expectNoViolations(page);
    await moveTo(page, button(warning, "Allow typing"));
    await page.keyboard.press("Enter");
    await expect(row(guest, "(you)")).toContainText("Can type");
    await expect(page.getByRole("log", { name: "Announcements" })).toContainText(
      `${GUEST} can now type.`,
    );
    await expect(button(page, `Withdraw typing from ${GUEST}`)).toBeFocused();

    await page.keyboard.press("F6"); // the chat
    await page.keyboard.press("F6");
    await moveTo(page, button(page, "Disconnect"), "ArrowRight");
    await page.keyboard.press("Enter");
    await expect(button(page, "Connect")).toBeFocused();
    await expect(terminal(page)).toContainText("This terminal is closed");
    await expectNoViolations(page);
    await expectReducedMotion(page);
  } finally {
    await Promise.all([context.close(), guestContext.close()]);
  }
});

test("AC-32: a container's page is entered and left by keyboard", async ({ browser, keycloak }) => {
  machineRun("docker run -d --rm --name static -p 8080:80 nginx:alpine-slim");
  const { context, page, invite } = await startSession(browser, keycloak);
  try {
    await page.setViewportSize(DESK);
    await connectMachine(page, invite);
    const port = button(page, "8080 static");
    await expect(port).toBeVisible();
    await page.keyboard.press("F6");
    await page.keyboard.press("F6");
    await moveTo(page, port);
    await page.keyboard.press("Enter");
    await expect(
      page.frameLocator("iframe").getByRole("heading", { name: "Welcome to nginx!" }),
    ).toBeVisible();
    await expectNoViolations(page);

    const frame = page.getByRole("button", { name: /press Enter to interact$/ });
    await moveTo(page, frame);
    await page.keyboard.press("Enter");
    await expect(page.locator("iframe")).toBeFocused();
    // Its links, then out of it: on to the next panel, or back to the frame.
    await page.keyboard.press("Tab");
    await expect(page.frameLocator("iframe").getByRole("link").first()).toBeFocused();
    const inside = () => page.evaluate(() => document.activeElement?.tagName === "IFRAME");
    let presses = 0;
    while ((await inside()) && presses < 12) {
      await page.keyboard.press("Tab");
      presses++;
    }
    expect(await inside(), "Tab leaves the page").toBe(false);
    expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);

    // Back to it, in, and out backwards.
    await page.keyboard.press("Shift+Tab");
    await expect(frame).toBeFocused();
    await page.keyboard.press("Enter");
    await page.keyboard.press("Tab");
    await expect(page.locator("iframe")).toBeFocused();
    for (let i = 0; i < 12 && (await inside()); i++) await page.keyboard.press("Shift+Tab");
    await expect(frame).toBeFocused();
  } finally {
    machineRun("docker rm -f static");
    await context.close();
  }
});

test("AC-32: a watcher scrolls a larger terminal by keyboard, and Tab leaves it", async ({
  browser,
  keycloak,
}) => {
  const { context, page, invite } = await startSession(browser, keycloak);
  const guestContext = await browser.newContext({ viewport: DESK });
  try {
    await page.setViewportSize({ width: 1800, height: 1400 });
    await connectMachine(page, invite);
    await button(page, "Open terminal").click();
    await expect(screen(page)).toContainText("$");
    await runCommand(terminal(page), "printf '%*s\\n' $(($(stty size | cut -d' ' -f2) - 1)) end");
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, GUEST);
    await expect(screen(guest)).toContainText("end");

    const view = terminal(guest).locator("[data-terminal-viewport]");
    const at = () => view.evaluate((el) => [el.scrollLeft, el.scrollTop] as const);
    const larger = await view.evaluate((el) => [
      el.scrollWidth - el.clientWidth,
      el.scrollHeight - el.clientHeight,
    ]);
    expect(Math.min(...larger), "larger than the panel both ways").toBeGreaterThan(100);

    await guest.keyboard.press("F6");
    await expect(keys(guest)).toBeFocused();
    await expect(terminal(guest).getByText(/Arrow keys scroll/)).toBeVisible();
    for (let i = 0; i < 80; i++) await guest.keyboard.press("ArrowRight");
    expect((await at())[0]).toBeGreaterThanOrEqual((larger[0] ?? 0) - 1);
    for (let i = 0; i < 40; i++) await guest.keyboard.press("ArrowDown");
    expect((await at())[1]).toBeGreaterThanOrEqual((larger[1] ?? 0) - 1);
    for (let i = 0; i < 80; i++) await guest.keyboard.press("ArrowLeft");
    for (let i = 0; i < 40; i++) await guest.keyboard.press("ArrowUp");
    expect(await at()).toEqual([0, 0]);

    await guest.keyboard.press("Tab");
    await expect(keys(guest)).not.toBeFocused();
    await expectNoViolations(guest);
  } finally {
    await Promise.all([context.close(), guestContext.close()]);
  }
});

const dock = (page: Page) => page.getByRole("navigation", { name: "Areas" });
const tile = (page: Page) =>
  page.getByRole("main").getByRole("button", { name: /^Docker playground, hosted by admin1, Live/ });

/** The dock's "Playground" entry, whichever kind it is. */
const dockEntry = (page: Page) => dock(page).locator('[aria-label="Playground"]');

async function jumpOptions(page: Page, text: string): Promise<string[]> {
  await page.getByRole("button", { name: "Jump to anything" }).click();
  const jump = page.getByRole("dialog", { name: "Jump to anything" });
  await jump.getByRole("combobox", { name: "Jump to" }).fill("Problems");
  // The lists are loaded: the static areas are there at once.
  await expect(jump.getByRole("option").first()).toBeVisible();
  await page.waitForLoadState("networkidle");
  await jump.getByRole("combobox", { name: "Jump to" }).fill(text);
  const options = await jump.getByRole("option").locator("span:first-child").allTextContents();
  await page.keyboard.press("Escape");
  return options;
}

/** The home page with everything the app sends for it. */
async function openHome(page: Page): Promise<string> {
  const [answer] = await Promise.all([
    page.waitForResponse((r) => /\/api\/home$/.test(new URL(r.url()).pathname)),
    page.goto(appUrl("/")),
  ]);
  await expect(dock(page)).toBeAttached();
  return answer.text();
}

test("AC-22, AC-23: home tile, dock and jump as admin, non-admin, guest and chess invitee", async ({
  browser,
  keycloak,
}) => {
  const { context, page, invite } = await startSession(browser, keycloak);
  const editor = await signedInContext(browser, keycloak, "editor1", "/", { viewport: DESK });
  const guestContext = await browser.newContext({ viewport: DESK });
  const inviteeContext = await browser.newContext({ viewport: DESK });
  try {
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, GUEST);
    await expect(row(page, GUEST)).toBeVisible();

    // Admin: tile, dock link, area and session in the jump bar; keyboard opens the session.
    const home = await context.newPage();
    await home.setViewportSize(DESK);
    expect(await openHome(home)).toContain(invite);
    await expect(tile(home).first()).toHaveAccessibleName(/, Live, 2 people$/);
    await expect(dock(home).getByRole("link", { name: "Playground" })).toHaveAttribute(
      "href",
      /\/playground$/,
    );
    const found = await jumpOptions(home, "playground");
    expect(found).toContain("Playground");
    expect(found).toContain("Docker playground");

    // Guest: their own session's tile, which opens it; no area.
    const guestHome = await guestContext.newPage();
    expect(await openHome(guestHome)).toContain(invite);
    await expect(tile(guestHome)).toHaveCount(1);
    await expect(dockEntry(guestHome)).toHaveAttribute("aria-disabled", "true");
    expect(await jumpOptions(guestHome, "playground")).toEqual([]);
    await tile(guestHome).focus();
    await guestHome.keyboard.press("Enter");
    await guestHome.waitForURL((url) => appPathname(url) === `/playground/s/${invite}`);
    await guestHome.close();

    // A non-admin account not in it: nothing of it, and a dock entry that says why.
    const theirs = await openHome(editor.page);
    expect(theirs).not.toContain(invite);
    expect(theirs).not.toContain("Docker playground");
    await expect(tile(editor.page)).toHaveCount(0);
    await expect(dockEntry(editor.page)).toHaveAttribute("aria-disabled", "true");
    await expect(dockEntry(editor.page)).toHaveAccessibleDescription(
      "Only admins can start a playground",
    );
    await expect(dock(editor.page).getByRole("link", { name: "Playground" })).toHaveCount(0);
    expect(await jumpOptions(editor.page, "playground")).toEqual([]);

    // A chess invitee: nothing at all.
    const invitee = await inviteeContext.newPage();
    const created = await page.request.post(appUrl("/api/games/chess/sessions"));
    expect(created.status()).toBe(201);
    const chess = ((await created.json()) as { invite_id: string }).invite_id;
    await invitee.goto(appUrl(`/games/chess/s/${chess}`));
    await invitee.getByLabel("Your name").fill("Cleo");
    await button(invitee, "Join").click();
    await expect(invitee.getByRole("region", { name: "Seats" })).toBeVisible();
    await expect(dockEntry(invitee)).toHaveCount(0);
    expect(await openHome(invitee)).not.toMatch(/playground/i);
    await expect(dock(invitee).getByRole("link", { name: "Problems" })).toBeAttached();
    await expect(dockEntry(invitee)).toHaveCount(0);
    await expect(invitee.getByText(/playground/i)).toHaveCount(0);
    expect(await jumpOptions(invitee, "playground")).toEqual([]);
  } finally {
    await Promise.all(
      [context, editor.context, guestContext, inviteeContext].map((c) => c.close()),
    );
  }
});

test("AC-23: with the playground's entry the dock fits at 1024 px, in light and dark", async ({
  browser,
  keycloak,
}) => {
  for (const colorScheme of ["light", "dark"] as const) {
    const { context, page } = await signedInContext(browser, keycloak, "admin1", "/", {
      viewport: DESK,
      colorScheme,
      reducedMotion: "reduce",
    });
    const link = dock(page).getByRole("link", { name: "Playground" });
    await expect(link).toBeAttached();
    // Opened by keyboard.
    await dock(page).getByRole("link", { name: "Home" }).focus();
    await page.keyboard.press("Tab");
    await expect(dock(page).getByRole("link", { name: "Problems" })).toBeFocused();
    const boxes = await dock(page)
      .locator("[aria-label]")
      .evaluateAll((items) =>
        items.map((el) => {
          const r = el.getBoundingClientRect();
          return { left: r.left, right: r.right, width: r.width, cut: el.scrollWidth > el.clientWidth };
        }),
      );
    expect(boxes).toHaveLength(6);
    const nav = await dock(page).boundingBox();
    if (!nav) throw new Error("no dock");
    expect(nav.x).toBeGreaterThanOrEqual(0);
    expect(nav.x + nav.width).toBeLessThanOrEqual(DESK.width);
    for (const [i, box] of boxes.entries()) {
      expect(box.cut, "label cut").toBe(false);
      expect(box.left).toBeGreaterThanOrEqual(nav.x);
      expect(box.right).toBeLessThanOrEqual(nav.x + nav.width + 0.5);
      const next = boxes[i + 1];
      if (next) expect(box.right).toBeLessThanOrEqual(next.left + 0.5);
    }
    await page.keyboard.press("Tab");
    await link.focus();
    await page.keyboard.press("Enter");
    await page.waitForURL((url) => appPathname(url) === "/playground");
    await context.close();
  }
});
