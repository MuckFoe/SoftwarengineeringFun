// Spec 023 task 46: the browser view and the sample projects, with real containers on the test
// stack's playground machine (AC-13, AC-14, AC-15, AC-17). The samples are run with the commands
// of their own READMEs, typed into terminals.
import { readFileSync } from "node:fs";
import path from "node:path";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { expect, REPO_ROOT, test } from "./fixtures";
import {
  cleanMachine,
  connectMachine,
  joinAsGuest,
  machineRun,
  runCommand,
  startSession,
} from "./playground-harness";
import type { KeycloakState } from "./global-setup";

const SAMPLES = path.join(REPO_ROOT, "playground/samples");
const GUEST = "Grace";
/** Every file of the samples with its content's hash, on the machine; may miss some while a restore runs. */
const SAMPLES_LISTING =
  "cd ~/samples 2>/dev/null && find . -type f | sort | xargs sha256sum || true";
const NGINX = "docker run -d --rm --name static -p 8080:80 nginx:alpine-slim";

/** The commands of each code block of a sample's README, in its order. */
function readmeCommands(sample: string): string[][] {
  const text = readFileSync(path.join(SAMPLES, sample, "README.md"), "utf-8");
  return [...text.matchAll(/```sh\n([\s\S]*?)```/g)].map((m) => (m[1] ?? "").trim().split("\n"));
}

/** A block's line; missing means the README changed and this test with it. */
function command(blocks: string[][], block: number, line: number): string {
  const found = blocks[block]?.[line];
  if (found === undefined) throw new Error(`the README has no line ${line} in block ${block}`);
  return found;
}

const terminal = (page: Page, name: string) => page.getByRole("tabpanel", { name, exact: true });
const screen = (page: Page, name: string) => terminal(page, name).locator(".xterm-rows");
const portButton = (page: Page, label: string) =>
  page.getByRole("list", { name: "Published ports" }).getByRole("button", { name: label });
const openPages = (page: Page) => page.getByRole("list", { name: "Open pages" }).getByRole("listitem");
const iframe = (page: Page) => page.locator("iframe");
const pathField = (page: Page) => page.getByRole("textbox", { name: "Path" });

async function openTerminal(page: Page, name: string): Promise<void> {
  await page.getByRole("button", { name: "Open terminal" }).click();
  await expect(screen(page, name)).toContainText("$");
}

/** A connected session on a clean machine that has its samples. */
async function connected(
  browser: Browser,
  keycloak: KeycloakState,
): Promise<{ context: BrowserContext; page: Page; invite: string }> {
  const session = await startSession(browser, keycloak);
  await connectMachine(session.page, session.invite);
  await expect
    .poll(() => machineRun("test -e ~/samples && echo yes || true"), { intervals: [100] })
    .toBe("yes\n");
  return session;
}

/** The same with a guest who watches. */
async function connectedWithGuest(browser: Browser, keycloak: KeycloakState) {
  const { context, page, invite } = await connected(browser, keycloak);
  const guestContext = await browser.newContext();
  const guest = await guestContext.newPage();
  await joinAsGuest(guest, invite, GUEST);
  return {
    page,
    guest,
    close: () => Promise.all([context.close(), guestContext.close()]),
  };
}

test.beforeEach(() => cleanMachine());
test.afterAll(() => cleanMachine());

test("AC-13, AC-14: the web app of the samples, built by its README", async ({
  browser,
  keycloak,
}) => {
  test.setTimeout(60_000);
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  const readme = readmeCommands("web-app");
  const frame = page.frameLocator("iframe");
  try {
    await openTerminal(page, "Terminal 1");
    await runCommand(terminal(page, "Terminal 1"), "cd ~/samples/web-app");
    await runCommand(terminal(page, "Terminal 1"), command(readme, 0, 0));
    await expect
      .poll(() => machineRun("docker image ls -q web-app"), { timeout: 30_000, intervals: [200] })
      .not.toBe("");
    await runCommand(terminal(page, "Terminal 1"), command(readme, 0, 1));
    await portButton(page, "8081 web-app").click();

    // It shows, and everyone sees what is open; only the typist gets the page.
    await expect(frame.getByRole("heading", { name: "Web app" })).toBeVisible();
    await expect(openPages(guest)).toHaveText([/: port 8081 \/$/]);
    await expect(iframe(guest)).toHaveCount(0);

    // Its WebSocket and its requests.
    const echo = frame.locator("#echo");
    await expect(echo).toHaveText("ready");
    await frame.getByLabel("Say something").fill("over a socket");
    await frame.getByRole("button", { name: "Send" }).click();
    await expect(echo).toHaveText("over a socket");
    await frame.getByRole("button", { name: "Count" }).click();
    await expect(frame.locator("#total")).toHaveText("1");

    // Reload: the page starts afresh, the server goes on counting.
    await page.getByRole("button", { name: "Reload", exact: true }).click();
    await expect(frame.locator("#total")).toHaveText("");
    await expect(echo).toHaveText("ready");
    await frame.getByRole("button", { name: "Count" }).click();
    await expect(frame.locator("#total")).toHaveText("2");

    // Its links.
    await frame.getByRole("link", { name: "About this app" }).click();
    await expect(frame.getByRole("heading", { name: "About" })).toBeVisible();
    await expect(pathField(page)).toHaveValue("/about");
    await expect(openPages(guest)).toHaveText([/: port 8081 \/about$/]);

    // Reloading keeps the page it is on.
    await page.getByRole("button", { name: "Reload", exact: true }).click();
    await expect(frame.getByRole("heading", { name: "About" })).toBeVisible();
    await expect(pathField(page)).toHaveValue("/about");

    // Back.
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(frame.getByRole("heading", { name: "Web app" })).toBeVisible();
    await expect(pathField(page)).toHaveValue("/");
    await expect(openPages(guest)).toHaveText([/: port 8081 \/$/]);

    // Path entry.
    await pathField(page).fill("/about?from=entry");
    await page.getByRole("button", { name: "Go", exact: true }).click();
    await expect(frame.getByRole("heading", { name: "About" })).toBeVisible();
    await expect(openPages(guest)).toHaveText([/: port 8081 \/about\?from=entry$/]);

    // Another port: the one before is not open any more.
    machineRun(NGINX);
    await portButton(page, "8080 static").click();
    await expect(frame.getByRole("heading", { name: "Welcome to nginx!" })).toBeVisible();
    await expect(openPages(guest)).toHaveText([/: port 8080 \/$/]);
    await portButton(page, "8081 web-app").click();
    await expect(openPages(guest)).toHaveText([/: port 8081 \/$/]);
    await expect(frame.getByRole("heading", { name: "Web app" })).toBeVisible();

    // Stopped: the port leaves the list, for everyone.
    await runCommand(terminal(page, "Terminal 1"), command(readme, 1, 0));
    for (const p of [page, guest]) {
      const ports = p.getByRole("list", { name: "Published ports" }).getByRole("listitem");
      await expect(ports).toHaveText(["8080 static"], { timeout: 10_000 });
    }
    await expect(page.getByText("Port 8081 is no longer published.")).toBeVisible();
    await expect(iframe(page)).toHaveCount(0);
  } finally {
    await close();
  }
});

test("AC-15: pages are refused to a watcher, and gone when the permission is withdrawn", async ({
  browser,
  keycloak,
}) => {
  test.setTimeout(30_000);
  machineRun(NGINX);
  const { page, guest, close } = await connectedWithGuest(browser, keycloak);
  const welcome = { name: "Welcome to nginx!" };
  try {
    await portButton(page, "8080 static").click();
    await expect(page.frameLocator("iframe").getByRole("heading", welcome)).toBeVisible();
    const adminUrl = (await iframe(page).getAttribute("src")) ?? "";

    // A watcher sees that it is open, and has no way in.
    await expect(openPages(guest)).toHaveText([/: port 8080 \/$/]);
    await expect(portButton(guest, "8080 static")).toHaveCount(0);
    await expect(guest.getByText("Only people allowed to type can open pages.")).toBeVisible();
    const madeUp = adminUrl.replace(/\/view\/[^/]+\//, `/view/${"A".repeat(43)}/`);
    expect(madeUp).not.toBe(adminUrl);
    const tab = await guest.context().newPage();
    expect((await tab.goto(madeUp))?.status()).toBe(403);
    await expect(tab.locator("body")).toHaveAttribute("data-code", "revoked");

    // Allowed: their own copy loads.
    await page.getByRole("button", { name: `Allow typing for ${GUEST}` }).click();
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "Allow typing", exact: true })
      .click();
    await portButton(guest, "8080 static").click();
    await expect(guest.frameLocator("iframe").getByRole("heading", welcome)).toBeVisible();
    const guestUrl = (await iframe(guest).getAttribute("src")) ?? "";
    expect(guestUrl).not.toBe(adminUrl);
    expect((await tab.goto(guestUrl))?.status()).toBe(200);
    await expect(openPages(page)).toHaveCount(2);

    // Withdrawn: the frame is gone, and the address is refused to the watcher they are now.
    await page.getByRole("button", { name: `Withdraw typing from ${GUEST}` }).click();
    await expect(iframe(guest)).toHaveCount(0);
    await expect(openPages(page)).toHaveCount(1);
    expect((await tab.goto(guestUrl))?.status()).toBe(403);
    await expect(tab.locator("body")).toHaveAttribute("data-code", "revoked");
    await expect(tab.getByRole("heading", welcome)).toHaveCount(0);

    // The admin's copy is not affected.
    await page.getByRole("button", { name: "Reload", exact: true }).click();
    await expect(page.frameLocator("iframe").getByRole("heading", welcome)).toBeVisible();
  } finally {
    await close();
  }
});

test("AC-17: a message of one terminal's sample appears in the other's", async ({
  browser,
  keycloak,
}) => {
  test.setTimeout(45_000);
  const { context, page } = await connected(browser, keycloak);
  const readme = readmeCommands("messages");
  try {
    for (const name of ["Terminal 1", "Terminal 2"]) {
      await openTerminal(page, name);
      await runCommand(terminal(page, name), "cd ~/samples/messages");
    }
    // A hidden terminal does not draw.
    await page.getByRole("radio", { name: "Side by side" }).click();
    const receiver = terminal(page, "Terminal 1");
    const sender = terminal(page, "Terminal 2");

    await runCommand(receiver, command(readme, 0, 0));
    await expect
      .poll(() => machineRun("docker image ls -q messages"), { timeout: 20_000, intervals: [200] })
      .not.toBe("");
    await runCommand(receiver, command(readme, 0, 1));
    await runCommand(receiver, command(readme, 1, 0));
    await expect(screen(page, "Terminal 1")).toContainText("Waiting for messages");
    await runCommand(sender, command(readme, 2, 0));
    await expect(screen(page, "Terminal 1")).toContainText("A sender joined");

    await runCommand(sender, "hello-46");
    await expect(screen(page, "Terminal 1")).toContainText("hello-46");
    await runCommand(sender, "and-again");
    await expect(screen(page, "Terminal 1")).toContainText("and-again");

    await sender.locator(".xterm-helper-textarea").press("Control+C");
    await expect(screen(page, "Terminal 1")).toContainText("A sender left");
  } finally {
    await context.close();
  }
});

test("AC-17: edited samples are the original ones again after a restore", async ({
  browser,
  keycloak,
}) => {
  test.setTimeout(30_000);
  const { context, page } = await connected(browser, keycloak);
  const original = machineRun(SAMPLES_LISTING);
  expect(original).toContain("./messages/sender.py");
  const index = () => machineRun("cat ~/samples/static-page/index.html");
  try {
    expect(index()).toBe(readFileSync(path.join(SAMPLES, "static-page/index.html"), "utf-8"));
    await openTerminal(page, "Terminal 1");
    for (const line of [
      "cd ~/samples/static-page",
      "echo edited >> index.html",
      "touch extra.txt",
      "rm ../messages/sender.py",
      "echo done-$((40 + 6))",
    ]) {
      await runCommand(terminal(page, "Terminal 1"), line);
    }
    await expect(screen(page, "Terminal 1")).toContainText("done-46");
    expect(index()).toContain("edited");

    await page.getByRole("button", { name: "Manage", exact: true }).click();
    await page.getByRole("button", { name: "Restore samples" }).click();
    const question = page.getByRole("dialog", { name: "Restore the sample projects?" });
    await question.getByRole("button", { name: "Restore samples" }).click();
    await expect(question).toBeHidden();

    await expect.poll(() => machineRun(SAMPLES_LISTING), { intervals: [200] }).toBe(original);
    // The terminal was in the folder that is gone.
    await runCommand(terminal(page, "Terminal 1"), "cd ~/samples/static-page; tail -n 1 index.html");
    await expect(screen(page, "Terminal 1")).toContainText(/<\/html>/);
  } finally {
    await context.close();
  }
});
