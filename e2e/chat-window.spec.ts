// constitution-ui B 12a: one chat window. Every session page shows the same docked, flat, inset
// chat: same box, colours, type and insets, nothing cut at its edges, also at its narrowest.
import { readFileSync } from "node:fs";
import path from "node:path";
import type { APIRequestContext, Page } from "@playwright/test";
import { SCREENS, type Users } from "./audi/matrix";
import { appUrl, expect, REPO_ROOT, signIn, test } from "./fixtures";
import { createPlaygroundSession } from "./playground-harness";

const { users } = JSON.parse(
  readFileSync(path.join(REPO_ROOT, "e2e/.keycloak-state.json"), "utf-8"),
) as { users: Users };

/** The reference first: the coding session's chat. */
const PAGES = [
  "session",
  "learning session",
  "chess session (guest)",
  "rps session (guest) setup",
  "presentation",
  "playground",
];

/** Without the machine: its chat needs none (spec 023 FR-20). */
async function openPlayground(page: Page): Promise<void> {
  const admin = users.admin1;
  if (!admin) throw new Error("no keycloak test user 'admin1'");
  await signIn(page, admin.username, admin.password);
  const invite = await createPlaygroundSession(page.request);
  await page.goto(appUrl(`/playground/s/${invite}`));
  await expect(page.getByText("(you)")).toBeVisible();
}

async function openChat(name: string, page: Page, request: APIRequestContext): Promise<void> {
  const screen = SCREENS.find((s) => s.name === name);
  if (name === "playground") await openPlayground(page);
  else if (screen) await screen.open(page, request, users);
  else throw new Error(`no screen '${name}'`);
  const yourName = page.getByLabel("Your name");
  if (await yourName.count()) {
    await yourName.fill("Ada");
    await page.getByRole("button", { name: "Join" }).click();
  }
  const chat = page.getByRole("region", { name: "Chat" });
  await chat.getByLabel("Message", { exact: true }).fill("a message long enough to need two lines");
  await chat.getByRole("button", { name: "Send" }).click();
  await expect(chat.locator('li[data-own="true"]')).toBeVisible();
  await page.mouse.move(400, 400);
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
}

/** How the chat column looks, without anything that may differ (its content, its height). */
function look(page: Page) {
  return page.getByRole("complementary", { name: "Inspector" }).evaluate((column) => {
    const style = (el: Element | null | undefined, props: string[]) => {
      if (!el) return null;
      const computed = getComputedStyle(el);
      return Object.fromEntries(props.map((p) => [p, computed.getPropertyValue(p)]));
    };
    const box = [
      "background-color",
      "color",
      "border-top-left-radius",
      "border-bottom-right-radius",
      "padding",
      "font-family",
      "font-size",
      "line-height",
    ];
    const chat = column.querySelector('section[aria-label="Chat"]');
    const rect = column.getBoundingClientRect();
    const heading = [...column.querySelectorAll("h2")].find((h) => h.textContent === "Chat");
    const bar = heading?.parentElement;
    const barRect = bar?.getBoundingClientRect();
    return {
      width: rect.width,
      dockedRight: window.innerWidth - rect.right,
      dockedBottom: window.innerHeight - rect.bottom,
      panel: style(chat?.parentElement?.parentElement, box),
      pane: style(chat?.firstElementChild, box),
      bar: style(bar, box),
      barHeight: barRect?.height,
      barInset: barRect ? rect.right - barRect.right : null,
      list: style(chat?.querySelector("ol"), box),
      bubble: style(chat?.querySelector("li"), [...box, "align-self", "max-width"]),
      sender: style(chat?.querySelector("h3"), box),
      text: style(chat?.querySelector("li p"), box),
      compose: style(chat?.querySelector("form"), box),
      input: style(chat?.querySelector("textarea"), [...box, "border-top-width", "resize"]),
      send: style(chat?.querySelector('button[type="submit"]'), box),
    };
  });
}

/** Everything inside the chat keeps its distance from the chat's edges. */
async function expectNothingCut(page: Page): Promise<void> {
  const tight = await page.getByRole("region", { name: "Chat" }).evaluate((chat) => {
    const outer = chat.getBoundingClientRect();
    return [...chat.querySelectorAll("li, textarea, label, button, form span")]
      .filter((el) => el.getClientRects().length > 0)
      .map((el) => ({ el: el.outerHTML.slice(0, 80), r: el.getBoundingClientRect() }))
      .filter(({ r }) => r.left < outer.left + 11 || r.right > outer.right - 11)
      .map(({ el }) => el);
  });
  expect(tight).toEqual([]);
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
}

for (const scheme of ["light", "dark"] as const) {
  test(`one chat window on every page (${scheme})`, async ({ browser, request }) => {
    test.setTimeout(60_000);
    let reference: Awaited<ReturnType<typeof look>> | undefined;
    for (const name of PAGES) {
      await test.step(name, async () => {
        const context = await browser.newContext({
          colorScheme: scheme,
          // No transition is caught half way.
          reducedMotion: "reduce",
          viewport: { width: 1024, height: 800 },
        });
        const page = await context.newPage();
        await openChat(name, page, request);
        const seen = await look(page);
        reference ??= seen;
        expect(seen, name).toEqual(reference);
        expect(seen.dockedRight).toBe(0);
        expect(seen.dockedBottom).toBe(0);
        expect(seen.compose?.["border-top-left-radius"]).toBe("0px");
        await expectNothingCut(page);

        // At its narrowest, by keyboard.
        const divider = page.getByRole("separator", { name: "Resize inspector" });
        await divider.focus();
        for (let i = 0; i < 6; i++) await divider.press("ArrowRight");
        await expect(divider).toHaveAttribute("aria-valuenow", "240");
        await expectNothingCut(page);
        await context.close();
      });
    }
  });
}
