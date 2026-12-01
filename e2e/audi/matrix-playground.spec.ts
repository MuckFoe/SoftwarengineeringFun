/// <reference lib="dom" />
// Spec 023 task 49 (AC-32): the playground's screens through the matrix checks, on the one machine.
import type { APIRequestContext, Page } from "@playwright/test";
import { expect, test } from "../fixtures";
import { cleanMachine } from "../playground-harness";
import { PLAYGROUND_SCREENS, type Users } from "./matrix";
import { defineKeyboardSweep, defineSharedChecks } from "./matrix-specs";

test.afterAll(() => cleanMachine());

defineSharedChecks(PLAYGROUND_SCREENS);
defineKeyboardSweep(PLAYGROUND_SCREENS);

async function open(name: string, page: Page, request: APIRequestContext, users: Users) {
  const screen = PLAYGROUND_SCREENS.find((s) => s.name === name);
  if (!screen) throw new Error(`no screen '${name}'`);
  await screen.open(page, request, users);
}

const rect = (el: Element) => {
  const { left, right, top, bottom } = el.getBoundingClientRect();
  return { left, right, top, bottom };
};

test.describe("at the smallest window", () => {
  test.use({ viewport: { width: 1024, height: 768 }, reducedMotion: "reduce" });

  test("four terminals side by side are whole, and no scroll bar lies over their text", async ({
    page,
    request,
    keycloak,
  }) => {
    await open("playground session, four terminals", page, request, keycloak.users);
    const main = await page.getByRole("main").evaluate(rect);
    for (let n = 1; n <= 4; n++) {
      const panel = page.getByRole("region", { name: `Terminal ${n}`, exact: true });
      expect((await panel.evaluate(rect)).bottom).toBeLessThanOrEqual(main.bottom);
      // The terminal takes the panel's size a moment after the view changes.
      await expect
        .poll(async () => {
          const text = await panel.locator(".xterm-screen").evaluate(rect);
          const bar = await panel.locator(".scrollbar.vertical").evaluate(rect);
          return bar.left - text.right;
        })
        .toBeGreaterThanOrEqual(-0.5);
      // Nothing to scroll sideways for whoever sets the size.
      const view = panel.locator("[data-terminal-viewport]");
      await expect
        .poll(() => view.evaluate((el) => el.scrollWidth - el.clientWidth))
        .toBeLessThanOrEqual(0);
    }
  });

  test("with a page open, terminal and page are whole, clear of the dock", async ({
    page,
    request,
    keycloak,
  }) => {
    await open("playground session, browser view", page, request, keycloak.users);
    const main = await page.getByRole("main").evaluate(rect);
    const panel = page.getByRole("region", { name: "Terminal 1", exact: true });
    expect((await panel.evaluate(rect)).bottom).toBeLessThanOrEqual(main.bottom);
    const frame = await page.locator("iframe").evaluate(rect);
    expect(frame.bottom).toBeLessThanOrEqual(768 - 32); // the dock's nub ends 22px up
    // The path's buttons are on the line of its text.
    const middle = ({ top, bottom }: { top: number; bottom: number }) => (top + bottom) / 2;
    const path = middle(await page.getByRole("textbox", { name: "Path" }).evaluate(rect));
    for (const name of ["Back", "Reload", "Go", "Close page"]) {
      const b = middle(await page.getByRole("button", { name, exact: true }).evaluate(rect));
      expect(Math.abs(b - path), name).toBeLessThanOrEqual(2);
    }
  });
});
