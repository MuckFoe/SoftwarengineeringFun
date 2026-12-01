// Spec 023 AC-30 / NFR-6: one terminal prints without pause, shown beside the one a typist types
// in, with a guest connected who watches it too. Echo stays within 150 ms (95th percentile), chat
// and presence still update, and the first terminal can be interrupted.
//
// The typist does not wait for an echo before the next key, so a pile-up counts in full. A
// keystroke starts at the event's own time (when the browser got the key, also while the page is
// busy) and ends when xterm has put the character into the rows it shows.
import type { Locator, Page } from "@playwright/test";
import { appUrl, expect, openContexts, test } from "./fixtures";
import {
  connectMachine,
  joinAsGuest,
  machineRun,
  runCommand,
  startSession,
} from "./playground-harness";

const LIMIT_MS = 150;
const KEYS = 100;
/** A fast typist, off the beat of the screen and of the server's 16 ms. */
const GAP_MS = [67, 91, 73, 103, 79];
/** Numbered, so that it can be seen to go on. */
const FLOOD = "yes 'a line of output' | cat -n";

const pane = (page: Page, name: string) => page.getByRole("tabpanel", { name, exact: true });
const screen = (terminal: Locator) => terminal.locator(".xterm-rows");

// Browser-side (a string: this package's tsconfig has no DOM lib). Only x's are typed, and none
// may be on the terminal's screen yet.
const RECORD = `() => {
  window.__keys = [];
  window.__shown = [];
  window.addEventListener("keydown", (e) => {
    if (e.key === "x") window.__keys.push(e.timeStamp);
  }, true);
  const rows = document.querySelector('[role="tabpanel"][aria-label="Terminal 2"] .xterm-rows');
  const count = () => rows.textContent.split("x").length - 1;
  if (count() !== 0) throw new Error("the terminal already shows an x");
  new MutationObserver(() => {
    const now = performance.now();
    for (let n = count(); window.__shown.length < n; ) window.__shown.push(now);
  }).observe(rows, { childList: true, subtree: true, characterData: true });
}`;

function percentile(samples: number[], p: number): number {
  const sorted = [...samples].sort((a, b) => a - b);
  return sorted[Math.ceil(sorted.length * p) - 1] ?? Number.NaN;
}

/** The highest line number of the flood that `page` shows. */
async function floodLine(page: Page): Promise<number> {
  const text = (await screen(pane(page, "Terminal 1")).textContent()) ?? "";
  return Math.max(0, ...[...text.matchAll(/(\d+)\s+a line of output/g)].map((m) => Number(m[1])));
}

const floodsRunning = () => Number(machineRun("{ pgrep -x yes || true; } | wc -l"));

async function expectFloodGoesOn(...pages: Page[]): Promise<void> {
  expect(floodsRunning()).toBe(1);
  for (const page of pages) {
    const before = await floodLine(page);
    await expect.poll(() => floodLine(page), { intervals: [100] }).toBeGreaterThan(before);
  }
}

async function say(from: Page, to: Page, text: string): Promise<void> {
  const chat = from.getByRole("region", { name: "Chat" });
  await chat.getByLabel("Message", { exact: true }).fill(text);
  await chat.getByRole("button", { name: "Send" }).click();
  await expect(to.getByRole("region", { name: "Chat" }).getByText(text)).toBeVisible();
}

test("AC-30: typing beside a terminal that prints without pause", async ({ browser, keycloak }) => {
  test.setTimeout(30_000);
  const { context, page, invite } = await startSession(browser, keycloak);
  const [guestContext, lateContext] = await openContexts(browser, 2);
  if (!guestContext || !lateContext) throw new Error("could not open two contexts");
  try {
    await connectMachine(page, invite);
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, "Grace");

    for (const name of ["Terminal 1", "Terminal 2"]) {
      await page.getByRole("button", { name: "Open terminal" }).click();
      await expect(screen(pane(page, name))).toContainText("$");
    }
    await page.getByRole("radio", { name: "Side by side" }).click();
    const loud = pane(page, "Terminal 1");
    const quiet = pane(page, "Terminal 2");
    await expect(loud).toBeVisible();
    await expect(quiet).toBeVisible();

    await runCommand(loud, FLOOD);
    await expect.poll(() => floodLine(page)).toBeGreaterThan(1000);
    await expectFloodGoesOn(page, guest);

    await quiet.locator(".xterm-helper-textarea").focus();
    await page.evaluate(`(${RECORD})()`);
    for (let i = 0; i < KEYS; i++) {
      await page.keyboard.press("x");
      await page.waitForTimeout(GAP_MS[i % GAP_MS.length] ?? 0);
    }
    await page.waitForFunction(`window.__shown.length >= ${KEYS}`, null, { polling: 50 });
    const keys = (await page.evaluate("window.__keys")) as number[];
    const shown = (await page.evaluate("window.__shown")) as number[];
    expect(keys).toHaveLength(KEYS);
    expect(shown).toHaveLength(KEYS);
    const echo = shown.map((t, i) => t - (keys[i] ?? Number.NaN));
    console.log(
      `AC-30: echo p50 ${percentile(echo, 0.5).toFixed(1)} ms, ` +
        `p95 ${percentile(echo, 0.95).toFixed(1)} ms, ` +
        `max ${Math.max(...echo).toFixed(1)} ms (${KEYS} keys, flood at line ${await floodLine(page)})`,
    );
    expect(Math.min(...echo)).toBeGreaterThan(0);
    expect(percentile(echo, 0.95)).toBeLessThanOrEqual(LIMIT_MS);

    // Nothing else stands still meanwhile.
    await say(guest, page, "can you read this");
    await say(page, guest, "yes, I can");
    const late = await lateContext.newPage();
    await joinAsGuest(late, invite, "Lena");
    for (const p of [page, guest]) {
      const people = p.getByRole("list", { name: "Participants" });
      await expect(people.getByText("Lena")).toBeVisible();
    }
    await late.close();
    for (const p of [page, guest]) {
      const people = p.getByRole("list", { name: "Participants" });
      await expect(people.getByText("Lena")).toBeHidden();
    }
    await expectFloodGoesOn(page, guest);

    await loud.locator(".xterm-helper-textarea").focus();
    const pressed = Date.now();
    await page.keyboard.press("Control+C");
    await expect.poll(floodsRunning, { intervals: [50] }).toBe(0);
    const stopped = Date.now() - pressed;
    await runCommand(loud, "echo back-$((6 * 7))");
    for (const p of [page, guest]) {
      await expect(screen(pane(p, "Terminal 1"))).toContainText("back-42");
    }
    console.log(`AC-30: interrupted after ${stopped} ms, usable after ${Date.now() - pressed} ms`);
  } finally {
    // Ends the flood whatever happened: other checks in this project measure time too.
    await page.request.post(appUrl(`/api/playground/sessions/${invite}/disconnect`));
    await Promise.all([context, guestContext, lateContext].map((c) => c.close()));
  }
});
