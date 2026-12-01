// Spec 023 task 18: the Docker playground in E2E, against docker-compose.test.yml's real
// playground machine (global-setup.ts starts it and gives its settings to the api).
import { execFileSync } from "node:child_process";
import type { APIRequestContext, Browser, BrowserContext, Locator, Page } from "@playwright/test";
import { appUrl, expect, signedInContext } from "./fixtures";
import type { KeycloakState } from "./global-setup";

const MACHINE = "collab-coding-test-playground-machine-1";

/** Runs a shell script on the machine as the user the terminals log in as; its stdout. */
export function machineRun(script: string): string {
  return machineExec("playground", script);
}

function machineExec(user: string, script: string): string {
  return execFileSync(
    "docker",
    ["exec", "-i", "--user", user, MACHINE, "bash", "-s"],
    { input: `set -euo pipefail\n${script}`, encoding: "utf-8", stdio: "pipe", timeout: 30_000 },
  );
}

/**
 * Back to a fresh machine: no containers, volumes, networks, samples or files in the home, only the base images
 * (loaded again if a reset removed them). Inside the machine's own Docker, never the host's.
 */
export function cleanMachine(): void {
  machineExec(
    "root",
    `docker ps -aq | xargs -r docker rm -f || true # one started with --rm may be going already
     until [ -z "$(docker ps -aq)" ]; do sleep 0.1; done
     docker volume ls -q | xargs -r docker volume rm -f
     docker network prune -f
     playground-load-images
     base=$(docker image inspect --format '{{.Id}}' $(cat /playground-state/images.list))
     docker image ls -aq --no-trunc | sort -u | { grep -vxF "$base" || true; } | xargs -r docker image rm -f
     rm -rf /home/playground/*`,
  );
}

/** Creates a session as the admin who is signed in on `request`; returns its invite id. */
export async function createPlaygroundSession(request: APIRequestContext): Promise<string> {
  const created = await request.post(appUrl("/api/playground/sessions"));
  expect(created.status()).toBe(201);
  return ((await created.json()) as { invite_id: string }).invite_id;
}

/** An admin in a new session, on its page. Close the context when done. */
export async function startSession(
  browser: Browser,
  keycloak: KeycloakState,
  username = "admin1",
): Promise<{ context: BrowserContext; page: Page; invite: string }> {
  const { context, page } = await signedInContext(browser, keycloak, username);
  const invite = await createPlaygroundSession(page.request);
  await page.goto(appUrl(`/playground/s/${invite}`));
  await expectJoined(page);
  return { context, page, invite };
}

/** Opens the invite in `page` and joins under `name`, without an account. */
export async function joinAsGuest(page: Page, invite: string, name: string): Promise<void> {
  await page.goto(appUrl(`/playground/s/${invite}`));
  await page.getByLabel("Your name").fill(name);
  await page.getByRole("button", { name: "Join" }).click();
  await expectJoined(page);
}

async function expectJoined(page: Page): Promise<void> {
  const list = page.getByRole("list", { name: "Participants" });
  await expect(list.getByRole("listitem").filter({ hasText: "(you)" })).toBeVisible();
}

/**
 * Connects the session to the machine as the admin present in it, taking the machine over from
 * a session an earlier test left connected.
 */
export async function connectMachine(page: Page, invite: string): Promise<void> {
  const answer = await page.request.post(appUrl(`/api/playground/sessions/${invite}/connect`), {
    data: { take_over: true },
  });
  expect(answer.status()).toBe(200);
}

/** Types `command` and Enter into an open terminal; `terminal` contains exactly that one. */
export async function runCommand(terminal: Locator, command: string): Promise<void> {
  const input = terminal.locator(".xterm-helper-textarea");
  await input.focus();
  await input.pressSequentially(command);
  await input.press("Enter");
}
