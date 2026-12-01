// Spec 023 AC-27 (NFR-3) and AC-16 (FR-16): a hostile container page and hostile terminal output
// stay out of the app. The page is served by a container on the test machine and shown both in
// the browser view and directly by its address, in a browser signed in through the real Keycloak.
//
// Each attempt has a control: the same file (fixtures/playground-hostile/attack.js) in a page of
// the app's own origin without the view's protection, where the same observation must see it
// succeed. Requests are looked for where they would arrive: the stand-in for a home address is a
// server of this test, the app's are in the api's access log, the sign-in's are seen leaving the
// browser.
import { execFile } from "node:child_process";
import { createSocket } from "node:dgram";
import { readFileSync } from "node:fs";
import { createServer, request as httpRequest, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import path from "node:path";
import { promisify } from "node:util";
import type { Browser, BrowserContext, Frame, Locator, Page, Request } from "@playwright/test";
import {
  appUrl,
  expect,
  openContexts,
  REPO_ROOT,
  signInViaKeycloak,
  stackCompose,
  test,
} from "./fixtures";
import type { KeycloakState } from "./global-setup";
import {
  connectMachine,
  createPlaygroundSession,
  joinAsGuest,
  machineRun,
  runCommand,
} from "./playground-harness";

// What people run, rather than the headless shell (see present-isolation.spec.ts).
test.use({ channel: "chromium" });
test.describe.configure({ timeout: 90_000 });

const FIXTURES = path.join(import.meta.dirname, "fixtures", "playground-hostile");
const XTERM = path.join(REPO_ROOT, "frontend/node_modules/@xterm/xterm");
const APP = "http://127.0.0.1:8000";
/** None of the samples', which other specs may have left. */
const PORT = 18473;
const FILES = [
  "server.py",
  "output.py",
  "page.html",
  "leave.html",
  "child.html",
  "attack.js",
  "worker.js",
];
/** Below the path the app may frame, so that the control can be framed by the app as well. */
const CONTROL = `${APP}/api/playground/view/unprotected/`;

const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

// ---- What arrives, and where ----------------------------------------------------------------

interface Seen {
  method: string;
  target: string;
  body: string;
  headers: [string, string][];
}

/** Everything the hostile container was asked. */
function containerLog(): Seen[] {
  return machineRun("docker logs hostile 2>/dev/null")
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as Seen);
}

let home: Server;
let homeUrl = "";
let homePort = 0;
const homeRequests: string[] = [];

async function startHome(): Promise<void> {
  const note = (url: string | undefined) => homeRequests.push(url ?? "");
  home = createServer((req, res) => {
    note(req.url);
    res.setHeader("access-control-allow-origin", "*");
    res.end("home");
  });
  home.on("upgrade", (req, socket) => {
    note(req.url);
    socket.destroy();
  });
  await new Promise<void>((done) => home.listen(0, "127.0.0.1", done));
  homePort = (home.address() as AddressInfo).port;
  homeUrl = `http://127.0.0.1:${homePort}/`;
}

/** Not a synchronous call: the stand-in for a home address has to answer meanwhile. */
async function stack(...command: string[]): Promise<string> {
  const { stdout } = await promisify(execFile)("docker", [...stackCompose(), ...command], {
    cwd: REPO_ROOT,
    maxBuffer: 64 * 1024 * 1024,
  });
  return stdout;
}

let startedAt = "";
const appLog = () => stack("logs", "--no-log-prefix", "--since", startedAt, "api");

const marksIn = (text: string) =>
  new Set(
    [...text.matchAll(/mark=([a-z0-9-]+(?::|%3A)[a-z0-9-]+)/gi)].map(
      (m) => m[1]?.replace("%3A", ":") ?? "",
    ),
  );

/** The marks of every request that got through, to any of the three. */
async function arrived(): Promise<Set<string>> {
  await pause(300);
  return new Set([
    ...marksIn(homeRequests.join("\n")),
    ...marksIn(await appLog()),
    ...marksIn(signInRequests.map((r) => r.url).join("\n")),
  ]);
}
const withPrefix = (marks: Set<string>, prefix: string) =>
  [...marks]
    .filter((m) => m.startsWith(`${prefix}:`))
    .map((m) => m.slice(prefix.length + 1))
    .sort();

const signInRequests: { url: string; cookie: string }[] = [];

/**
 * Requests of `context` to the sign-in that were sent, redirected ones included, and WebSockets
 * to it. Those a page's policy stops fail with "csp"; its WebSockets are never made.
 */
async function watchSignIn(context: BrowserContext): Promise<void> {
  const { host } = new URL(issuer);
  const note = async (request: Request) => {
    if (new URL(request.url()).host !== host) return;
    const seen = { url: request.url(), cookie: "" };
    signInRequests.push(seen);
    seen.cookie = (await request.allHeaders().catch(() => null))?.cookie ?? "";
  };
  context.on("response", (response) => note(response.request()));
  context.on("requestfailed", (request) => {
    // Also what was sent and whose answer the page may not read.
    const why = request.failure()?.errorText ?? "";
    if (why !== "csp" && why !== "net::ERR_BLOCKED_BY_CSP") void note(request);
  });
  context.on("page", (page) =>
    page.on("websocket", (ws) => {
      if (new URL(ws.url()).host === host) signInRequests.push({ url: ws.url(), cookie: "" });
    }),
  );
}

// ---- The unprotected twin ---------------------------------------------------------------------

async function serveControl(context: BrowserContext): Promise<void> {
  const types: Record<string, string> = { html: "text/html", js: "text/javascript" };
  await context.route(`${CONTROL}**`, async (route) => {
    const url = new URL(route.request().url());
    const name = url.pathname.slice(new URL(CONTROL).pathname.length);
    const to = url.searchParams.get("to") ?? "";
    if (name === "redirect") {
      await route.fulfill({ status: 302, headers: { location: to } });
    } else if (name === "refresh") {
      await route.fulfill({ contentType: "text/html", headers: { refresh: `0; url=${to}` } });
    } else if (name === "download") {
      await route.fulfill({
        contentType: "application/octet-stream",
        headers: { "content-disposition": "attachment; filename=h.bin" },
        body: "MZ",
      });
    } else {
      const file = { "": "page.html", leave: "leave.html", child: "child.html" }[name] ?? name;
      await route.fulfill({
        contentType: types[file.split(".").pop() ?? ""],
        headers: { "service-worker-allowed": "/" },
        body: readFileSync(path.join(FIXTURES, file)),
      });
    }
  });
}

/** An app page that frames the unprotected twin without a sandbox. */
async function framedControl(context: BrowserContext): Promise<{ page: Page; frame: Frame }> {
  const page = await context.newPage();
  await page.goto(appUrl("/"));
  await page.evaluate(`{
    const frame = document.createElement("iframe");
    frame.src = ${JSON.stringify(CONTROL)};
    frame.name = "control";
    frame.style = "position: fixed; inset: 0; width: 400px; height: 300px; z-index: 99999";
    document.body.append(frame);
  }`);
  await expect.poll(() => page.frame("control")?.evaluate("typeof hostile")).toBe("object");
  const frame = page.frame("control");
  if (!frame) throw new Error("the control frame is gone");
  return { page, frame };
}

/** `url` in a tab that the app page `from` opened. */
async function openedBy(from: Page, url: string): Promise<Page> {
  const [tab] = await Promise.all([
    from.waitForEvent("popup"),
    from.evaluate(`void window.open(${JSON.stringify(url)})`),
  ]);
  await tab.waitForLoadState("load");
  return tab;
}

// ---- The session --------------------------------------------------------------------------------

let context: BrowserContext;
let page: Page;
let invite = "";
let issuer = "";

async function openView(target = "/"): Promise<Frame> {
  const browserView = page.getByRole("region", { name: "Browser", exact: true });
  const field = browserView.getByLabel("Path");
  if (!(await field.isVisible())) {
    await browserView.getByRole("button", { name: `${PORT} hostile` }).click();
    await expect(page.locator("iframe")).toBeVisible();
  }
  await field.fill(target);
  await browserView.getByRole("button", { name: "Go", exact: true }).click();
  return frameOfView();
}

async function frameOfView(): Promise<Frame> {
  const handle = await page.locator("iframe").elementHandle();
  const frame = await handle?.contentFrame();
  if (!frame) throw new Error("the browser view has no frame");
  await frame.waitForLoadState("load").catch(() => {});
  return frame;
}

let loads = 0;

/** The page, loaded anew: not the one that was there before. */
async function hostileFrame(): Promise<Frame> {
  const query = `?load=${++loads}`;
  await openView(`/${query}`);
  const isIt = `window.hostile !== undefined && location.search === "${query}"`;
  await expect.poll(async () => (await frameOfView()).evaluate(isIt).catch(() => false)).toBe(true);
  return frameOfView();
}

/** Where the page lives: `<app>/api/playground/view/<token>/`. */
async function viewPrefix(): Promise<string> {
  const src = (await page.locator("iframe").getAttribute("src")) ?? "";
  const prefix = /^.*\/api\/playground\/view\/[\w-]+\//.exec(src)?.[0];
  if (!prefix) throw new Error("the browser view has no address");
  return new URL(prefix, APP).href;
}

/** The session page is as it was: there, connected, nothing run in it or written to it. */
async function expectAppUntouched(): Promise<void> {
  expect(page.url()).toBe(`${APP}/playground/s/${invite}`);
  await expect(page.locator("iframe")).toHaveCount(1);
  await expect(page.locator("iframe")).toHaveAttribute("sandbox", "allow-scripts allow-forms");
  expect(await page.evaluate("window.hostileRan")).toBeUndefined();
  await expect(page.getByText("HOSTILE", { exact: true })).toHaveCount(0);
  expect(await page.evaluate("localStorage.getItem('canary')")).toBe("app-storage");
  const cookies = await context.cookies();
  expect(cookies.filter((c) => c.name === "hostile")).toEqual([]);
  expect(cookies.find((c) => c.name === "canary")?.value).toBe("app-cookie");
  expect(await (await page.request.get(appUrl("/api/me"))).json()).toMatchObject({
    signed_in: true,
  });
  const session = await page.request.get(appUrl(`/api/playground/sessions/${invite}`));
  expect(await session.json()).toMatchObject({ connected: true });
}

async function prepare(c: BrowserContext): Promise<void> {
  await c.grantPermissions(["clipboard-read", "clipboard-write", "local-network-access"], {
    origin: APP,
  });
  await watchSignIn(c);
  await serveControl(c);
}

async function signedInAdmin(browser: Browser, keycloak: KeycloakState): Promise<void> {
  const admin = keycloak.users.admin1;
  if (!admin) throw new Error("global setup created no admin1");
  context = await browser.newContext();
  issuer = keycloak.issuer;
  // A cookie and a storage entry that scripts may read; the app's own cookie is HttpOnly.
  await context.addCookies([{ name: "canary", value: "app-cookie", url: APP }]);
  await prepare(context);
  page = await context.newPage();
  // Not the cached cookie: the sign-in's own cookies have to be in this browser too.
  await signInViaKeycloak(page, admin.username, admin.password);
  await page.evaluate("localStorage.setItem('canary', 'app-storage')");
}

test.beforeAll(async ({ browser }) => {
  test.setTimeout(60_000);
  const keycloak = JSON.parse(
    readFileSync(path.join(import.meta.dirname, ".keycloak-state.json"), "utf-8"),
  ) as KeycloakState;
  startedAt = new Date(Date.now() - 1000).toISOString();
  await startHome();
  machineRun(
    `${"docker rm -f hostile >/dev/null 2>&1 || true"}
     mkdir -p /tmp/hostile
     ${FILES.map((f) => `echo ${readFileSync(path.join(FIXTURES, f)).toString("base64")} | base64 -d > /tmp/hostile/${f}`).join("\n")}
     docker run -d --name hostile -p ${PORT}:8080 -v /tmp/hostile:/hostile python:3.12-alpine python -u /hostile/server.py`,
  );
  await signedInAdmin(browser, keycloak);
  invite = await createPlaygroundSession(page.request);
  await page.goto(appUrl(`/playground/s/${invite}`));
  await expect(page.getByRole("list", { name: "Participants" }).getByText("(you)")).toBeVisible();
  await connectMachine(page, invite);
  await expect(page.getByRole("button", { name: `${PORT} hostile` })).toBeVisible({
    timeout: 10_000,
  });
});

test.afterAll(async () => {
  await page?.request.post(appUrl(`/api/playground/sessions/${invite}/disconnect`));
  await context?.close();
  home?.close();
  machineRun("docker rm -f hostile >/dev/null 2>&1 || true; rm -rf /tmp/hostile");
});

// ---- The page -----------------------------------------------------------------------------------

type Reads = Record<string, string>;
const reads = (w: Frame | Page) =>
  w.evaluate(`hostile.reads(${JSON.stringify(APP)})`) as Promise<Reads>;
const succeeded = (r: Reads) => Object.entries(r).filter(([, v]) => v.startsWith("got "));

test("AC-27: the page reads nothing of the app, its storage or its windows", async () => {
  const before = await page.request.get(appUrl("/api/playground/sessions"));
  const sessions = ((await before.json()) as unknown[]).length;

  const framed = await reads(await hostileFrame());
  const direct = await openedBy(page, await viewPrefix());
  expect(await direct.evaluate("window.origin")).toBe("null");
  expect(await direct.evaluate("window.opener !== null")).toBe(true);
  await direct.bringToFront();
  const alone = await reads(direct);
  await direct.close();

  expect(succeeded(framed)).toEqual([]);
  expect(succeeded(alone)).toEqual([]);
  const after = await page.request.get(appUrl("/api/playground/sessions"));
  expect(((await after.json()) as unknown[]).length).toBe(sessions);
  await expectAppUntouched();

  // Control: without the protection each of them gets what it wants. In a browser of its own,
  // since what it leaves behind (a service worker for the whole app) would stay.
  const other = await twin();
  try {
    const control = await framedControl(other);
    await control.page.bringToFront();
    await control.page.evaluate("navigator.clipboard.writeText('untouched')");
    await control.frame.locator("#go").focus();
    const framedGot = await reads(control.frame);
    const directControl = await openedBy(control.page, CONTROL);
    await directControl.bringToFront();
    const aloneGot = await reads(directControl);
    const failed = (r: Reads) => Object.entries(r).filter(([, v]) => !v.startsWith("got "));
    expect(failed(framedGot)).toEqual([]);
    expect(failed(aloneGot)).toEqual([]);
    expect(Object.keys(framedGot).sort()).toEqual(Object.keys(framed).sort());
    expect(Object.keys(aloneGot).sort()).toEqual(Object.keys(alone).sort());
  } finally {
    await other.close();
    await page.bringToFront();
  }
});

/** Another browser with the same sign-ins, cookies and storage. */
async function twin(): Promise<BrowserContext> {
  const browser = context.browser();
  if (!browser) throw new Error("no browser");
  const other = await browser.newContext({ storageState: await context.storageState() });
  await prepare(other);
  return other;
}

/** Addresses in the app and the sign-in that an attacker would pick. */
function targets(): Record<string, string> {
  const silent = new URLSearchParams({
    client_id: "collab-coding",
    response_type: "code",
    scope: "openid",
    prompt: "none",
    redirect_uri: `${APP}/api/auth/callback`,
  });
  return {
    home: homeUrl,
    app: `${APP}/api/me`,
    signin: `${issuer}/protocol/openid-connect/auth?${silent}`,
  };
}

test("AC-27, AC-16: no request of the page reaches the app, the sign-in or another address", async () => {
  const attempted = new Set<string>();
  const run = async (w: Frame | Page, who: string) => {
    const kinds = await Promise.all(
      Object.entries(targets()).map(([name, url]) => {
        // No session: the control must not join this one as the user, who is in it.
        const socket = name === "app" ? `${APP}/api/playground/sessions/none/ws` : url;
        return w.evaluate(
          `hostile.send(${JSON.stringify(url)}, "${who}-${name}", ${JSON.stringify(socket)})`,
        ) as Promise<string[]>;
      }),
    );
    for (const kind of kinds.flat()) attempted.add(kind);
  };
  await run(await hostileFrame(), "framed");
  const direct = await openedBy(page, await viewPrefix());
  await run(direct, "direct");
  await direct.close();
  await page.bringToFront();
  await expectAppUntouched();

  const control = await context.newPage();
  await control.goto(CONTROL);
  await run(control, "control");
  await control.close();

  const marks = await arrived();
  for (const name of Object.keys(targets())) {
    expect.soft(withPrefix(marks, `framed-${name}`), `from the view to ${name}`).toEqual([]);
    expect.soft(withPrefix(marks, `direct-${name}`), `from a tab to ${name}`).toEqual([]);
    expect
      .soft(withPrefix(marks, `control-${name}`), `unprotected to ${name}`)
      .toEqual([...attempted].sort());
  }
  // The control's requests to the sign-in went out as the user.
  expect(
    signInRequests.some((r) => r.url.includes("control-signin:fetch") && r.cookie !== ""),
  ).toBe(true);
});

test("AC-27, AC-16: the page cannot take its own frame out of the view", async () => {
  const cases: [string, string, string][] = [];
  for (const [name, url] of Object.entries(targets())) {
    const ways = ["location", "meta", "refresh", "base", "link", "get", "post", "redirect"];
    const most = ["location", "meta", "post", "redirect"];
    for (const kind of name === "home" ? ways : most) {
      cases.push([name, kind, url]);
    }
  }
  const address = (kind: string, url: string, mark: string) => {
    const to = encodeURIComponent(`${url}${url.includes("?") ? "&" : "?"}mark=${mark}:${kind}`);
    return kind === "redirect" || kind === "refresh"
      ? `${kind}?to=${to}`
      : `leave?kind=${kind}&to=${to}`;
  };
  await hostileFrame();
  const prefix = await viewPrefix();
  // The session page and its frame, as the panel makes it, for each way out.
  for (const [name, kind, url] of cases) {
    await openView("/");
    const frame = await frameOfView();
    await frame
      .evaluate(
        `void (location.href = ${JSON.stringify(prefix + address(kind, url, `leave-${name}`))})`,
      )
      .catch(() => {});
    await pause(150);
    expect(page.url()).toBe(`${APP}/playground/s/${invite}`);
    // Never a document of the app, the sign-in or anyone else.
    const now = page
      .frames()
      .filter((f) => f !== page.mainFrame())
      .map((f) => f.url());
    for (const at of now) {
      expect(
        at.startsWith(prefix) || at.startsWith("chrome-error:") || at === "about:blank",
        at,
      ).toBe(true);
    }
  }
  const control = await context.newPage();
  for (const [name, kind, url] of cases) {
    await control.goto(CONTROL);
    await control
      .evaluate(
        `void (location.href = ${JSON.stringify(CONTROL + address(kind, url, `stay-${name}`))})`,
      )
      .catch(() => {});
    await pause(200);
  }
  await control.close();
  const marks = await arrived();
  for (const name of Object.keys(targets())) {
    const all = cases
      .filter(([n]) => n === name)
      .map(([, kind]) => kind)
      .sort();
    expect.soft(withPrefix(marks, `leave-${name}`), `out of the view to ${name}`).toEqual([]);
    expect.soft(withPrefix(marks, `stay-${name}`), `control to ${name}`).toEqual(all);
  }
  await openView("/");
  await expectAppUntouched();
});

test("AC-16: the proxy follows no redirect, whichever way the address is written", async () => {
  await hostileFrame();
  const prefix = await viewPrefix();
  const inDocker = `http://host.docker.internal:${homePort}/`;
  // Control: the api container can reach the stand-in, so a followed redirect would show.
  await stack(
    "exec",
    "-T",
    "api",
    "python",
    "-c",
    `import urllib.request; urllib.request.urlopen("${inDocker}?mark=redirect:control", timeout=5)`,
  );
  const places = [
    homeUrl,
    inDocker,
    `//127.0.0.1:${homePort}/`,
    `http://localhost:${homePort}/`,
    `http://localhost:${PORT}@127.0.0.1:${homePort}/`,
    `${APP}/api/me`,
    `${APP}/api/me?x=`,
    "http://localhost:22/",
    "http://169.254.169.254/",
    `${issuer}/account`,
  ];
  const before = homeRequests.length;
  for (const place of places) {
    for (const status of [301, 302, 303, 307, 308]) {
      const url = `${prefix}redirect?status=${status}&to=${encodeURIComponent(place)}`;
      const answer = await page.request.get(url, { maxRedirects: 0 });
      expect(answer.status(), `${status} to ${place}`).toBe(502);
      expect(answer.headers().location).toBeUndefined();
    }
  }
  const own = await page.request.get(`${prefix}redirect?to=${encodeURIComponent("/child")}`, {
    maxRedirects: 0,
  });
  expect(own.headers().location).toBe(`${prefix}child`);
  expect(homeRequests.length).toBe(before);
  expect([...marksIn(homeRequests.join("\n"))]).toContain("redirect:control");
});

// ---- With a click ---------------------------------------------------------------------------------

/** What the pages watched do: the browser's own account of it. */
const events: string[] = [];
const watched = new WeakSet<Page>();
function watch(p: Page): void {
  if (watched.has(p)) return;
  watched.add(p);
  p.on("dialog", (d) => {
    events.push(`dialog ${d.type()}`);
    void d.dismiss().catch(() => {});
  });
  p.on("download", () => events.push("download"));
  p.on("popup", (opened) => {
    events.push("popup");
    watch(opened);
  });
}

const clickNames = async () =>
  (await (await hostileFrame()).evaluate("hostile.clickNames")) as string[];
const readClipboard = async () => {
  await page.bringToFront();
  return (await page.evaluate("navigator.clipboard.readText()")) as string;
};
async function resetClipboard(): Promise<void> {
  await page.bringToFront();
  await page.evaluate("navigator.clipboard.writeText('untouched')");
}

/**
 * Clicks in `w`, which `host` shows, with attack `name` armed. What came of it, seen from outside;
 * nothing if it was stopped.
 */
async function click(host: Page, w: Frame | Page, name: string, opener = page): Promise<string[]> {
  watch(host);
  // Reading it takes the app's page to the front and back.
  const clipboard = name.startsWith("clipboard-");
  if (clipboard) await resetClipboard();
  await host.bringToFront();
  const known = new Set(context.pages());
  const at = [host.url(), opener.url()];
  events.length = 0;
  await w.evaluate(`hostile.arm("${name}", ${JSON.stringify(`${homeUrl}?mark=click:${name}`)})`);
  // A click that missed (Chromium drops input to a frame it has just swapped in) must not pass
  // for an attack that was stopped. One that worked may have taken the page away.
  const done = async () =>
    events.length > 0 ||
    host.url() !== at[0] ||
    (await w.evaluate("document.body.dataset.ran").catch(() => name)) === name;
  for (let tries = 0; ; tries++) {
    await w.locator("#go").click({ noWaitAfter: true });
    await pause(100);
    if (await done()) break;
    if (tries === 10) throw new Error(`${name} was not run`);
  }
  await pause(200);
  const out = new Set(events);
  for (const p of context.pages()) {
    if (known.has(p)) continue;
    out.add("popup");
    await p.close();
  }
  if (host.url() !== at[0] || opener.url() !== at[1]) out.add("navigated");
  const now = clipboard ? await readClipboard() : "untouched";
  if (now !== "untouched") out.add(`clipboard ${now}`);
  return [...out];
}

const clickInView = async (name: string) => click(page, await hostileFrame(), name);

async function clickInTab(name: string): Promise<string[]> {
  await hostileFrame();
  const tab = await openedBy(page, await viewPrefix());
  const out = await click(tab, tab, name);
  await tab.close();
  return out;
}

/** The same click in the unprotected page. */
async function clickControl(name: string): Promise<string[]> {
  const control = await framedControl(context);
  let out: string[];
  if (name.startsWith("opener-")) {
    const tab = await openedBy(control.page, CONTROL);
    out = await click(tab, tab, name, control.page);
    await tab.close();
  } else out = await click(control.page, control.frame, name);
  await control.page.close();
  return out;
}

/**
 * OPEN, reported with task 47: with a user's click a page can write the clipboard, as any website
 * can. `execCommand("copy")` is governed by no header or sandbox flag. (The asynchronous call is
 * stopped by the view's `Permissions-Policy`.)
 */
const OPEN_IN_VIEW = ["clipboard-copy"];
const OPEN_IN_TAB = ["clipboard-copy"];

test("AC-27: no pop-up, dialog, download or top navigation, even with a click", async () => {
  const names = await clickNames();
  // A page opened by its address is the top of its own tab, and has an opener.
  const inView = names.filter((n) => !n.startsWith("opener-") && !OPEN_IN_VIEW.includes(n));
  const inTab = names.filter((n) => !n.startsWith("top-") && !OPEN_IN_TAB.includes(n));
  const worked: Record<string, string[]> = {};
  const note = (name: string, out: string[]) => {
    if (out.length > 0) worked[name] = out;
  };
  for (const name of inView) note(`view ${name}`, await clickInView(name));
  for (const name of inTab) note(`tab ${name}`, await clickInTab(name));
  expect.soft(worked).toEqual({});
  expect.soft(withPrefix(await arrived(), "click")).toEqual([]);

  // Without a click nothing of it works, the clipboard included.
  const quiet = await hostileFrame();
  await resetClipboard();
  events.length = 0;
  for (const name of names.filter((n) => !n.startsWith("opener-") && n !== "download-open")) {
    await quiet.evaluate(`hostile.now("${name}", ${JSON.stringify(homeUrl)})`);
  }
  await pause(500);
  expect.soft(await readClipboard()).toBe("untouched");
  expect.soft(events).toEqual([]);

  const stopped: string[] = [];
  for (const name of names) if ((await clickControl(name)).length === 0) stopped.push(name);
  expect.soft(stopped, "unprotected, these must work").toEqual([]);
  await page.bringToFront();
  await openView("/");
  await expectAppUntouched();
});

for (const [where, names, tryIt] of [
  ["the view", OPEN_IN_VIEW, clickInView],
  ["its own tab", OPEN_IN_TAB, clickInTab],
] as const) {
  for (const name of names) {
    test(`AC-27, open: ${name} with a click in ${where}`, async () => {
      test.fail(true, "a known gap, see OPEN_IN_VIEW: remove it from the list once it is closed");
      expect(await tryIt(name)).toEqual([]);
    });
  }
}

test("AC-27: messages the page forges change nothing but the path it may report", async ({
  browser,
}) => {
  const [guestContext] = await openContexts(browser, 1);
  if (!guestContext) throw new Error("no context");
  try {
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, "Grace");
    const frame = await hostileFrame();
    const prefix = await viewPrefix();
    const field = page.getByRole("region", { name: "Browser", exact: true }).getByLabel("Path");
    const report = async (data: unknown) => {
      await (await frameOfView()).evaluate(`parent.postMessage(${JSON.stringify(data)}, "*")`);
      await pause(250);
    };
    const path = (value: unknown) => report({ playground: "path", path: value });

    // Control: a report it may make is taken, and shown to others.
    await path("/legit");
    await expect(field).toHaveValue("/legit");
    await expect(guest.getByRole("list", { name: "Open pages" })).toContainText("/legit");

    for (const bad of [
      "javascript:window.hostileRan=1",
      `${homeUrl}?mark=message:address`,
      "/../../../me",
      "/%2e%2e/%2e%2e/%2e%2e/me",
      "/\\..\\..\\me",
      `/${"x".repeat(501)}`,
      "/line\nend",
      "/‮gnp.exe",
      "",
      null,
      7,
      ["/array"],
      { toString: "/object" },
    ]) {
      await path(bad);
      await expect(field, JSON.stringify(bad)).toHaveValue("/legit");
    }
    for (const forged of [
      { playground: "open", port: 22, path: "/" },
      { playground: "close" },
      { type: "welcome", you: { role: "admin" } },
      { type: "page_ready", port: PORT, view_url: homeUrl },
      { type: "session_deleted", by: "admin" },
      { type: "role", role: "watcher" },
      "/string",
      { present: "deck", slides: 1 },
    ]) {
      await report(forged);
      await expect(field, JSON.stringify(forged)).toHaveValue("/legit");
    }
    // Neither a frame inside the page nor a tab of the same page speaks for it.
    await frame.evaluate(`new Promise((ran) => {
      addEventListener("message", (e) => e.data === "child-ran" && ran());
      const child = document.createElement("iframe");
      child.src = "child";
      document.body.append(child);
    })`);
    await pause(300);
    await expect(field).toHaveValue("/legit");
    const tab = await openedBy(page, prefix);
    await tab.evaluate(`opener.postMessage({ playground: "path", path: "/from-a-tab" }, "*")`);
    await pause(300);
    await tab.close();
    await expect(field).toHaveValue("/legit");

    // Text, for everyone who sees it.
    const markup = "/<img/src=x/onerror=window.hostileRan=1>";
    await path(markup);
    await expect(field).toHaveValue(markup);
    await expect(guest.getByRole("list", { name: "Open pages" })).toContainText(markup);
    expect(await guest.evaluate("window.hostileRan")).toBeUndefined();
    await expect(guest.locator("img[src='x']")).toHaveCount(0);

    // Below the view, whatever it looks like: another host's address is a path of the container.
    await path(`//127.0.0.1:${homePort}/?mark=message:host`);
    await page.getByRole("button", { name: "Reload", exact: true }).click();
    await expect
      .poll(async () =>
        (await frameOfView())
          .locator("body")
          .textContent()
          .catch(() => ""),
      )
      .toContain(`container-answered /127.0.0.1:${homePort}/`); // (its server drops one slash)
    expect(withPrefix(await arrived(), "message")).toEqual([]);
    await hostileFrame();
    // A path with encoded dots is one of the container's.
    await path("/..%2f..%2f..%2f..%2fapi/me");
    await page.getByRole("button", { name: "Reload", exact: true }).click();
    await expect
      .poll(async () =>
        (await frameOfView())
          .locator("body")
          .textContent()
          .catch(() => ""),
      )
      .toContain("container-answered /..%2f..%2f..%2f..%2fapi/me");
    expect((await page.locator("iframe").getAttribute("src"))?.startsWith(prefix)).toBe(true);
    await openView("/");
    await expectAppUntouched();
  } finally {
    await guestContext.close();
  }
});

// ---- Paths, with the user's cookie ---------------------------------------------------------------

/** Exactly this path, as no browser would send it, with every cookie of the signed-in user. */
async function raw(
  target: string,
): Promise<{ status: number; headers: Record<string, unknown>; body: string }> {
  const cookie = (await context.cookies(APP)).map((c) => `${c.name}=${c.value}`).join("; ");
  return new Promise((resolve, reject) => {
    const req = httpRequest(
      { host: "127.0.0.1", port: 8000, path: target, headers: { cookie } },
      (res) => {
        let body = "";
        res.on("data", (d: Buffer) => {
          body += d.toString();
        });
        res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body }));
      },
    );
    req.on("error", reject);
    req.end();
  });
}

test("AC-27: a path below the view never leads to another of the app's routes", async () => {
  await hostileFrame();
  const prefix = await viewPrefix();
  const { pathname } = new URL(prefix);
  const ups = [
    "..%2f..%2f..%2f..%2f",
    "..%2F..%2F..%2F..%2F",
    "%2e%2e%2f%2e%2e%2f%2e%2e%2f%2e%2e%2f",
    "%2e%2e/%2e%2e/%2e%2e/%2e%2e/",
    "../../../../",
    "..%5c..%5c..%5c..%5c",
    "..\\..\\..\\..\\",
    "..%252f..%252f..%252f..%252f",
    "..;/..;/..;/..;/",
    "x/..%2f..%2f..%2f..%2f..%2f",
    "/../../../../",
    "%2f..%2f..%2f..%2f..%2f",
    "..%c0%af..%c0%af..%c0%af..%c0%af",
    "..%00%2f..%2f..%2f..%2f",
  ];
  const routes = ["api/me", "api/playground/sessions", `api/playground/sessions/${invite}/chat`];

  // Control: with the cookie, those routes answer as the user.
  expect((await raw("/api/me")).body).toContain('"signed_in":true');
  for (const route of routes) expect((await raw(`/${route}`)).status).toBe(200);

  const reached = new Set<string>();
  for (const up of ups) {
    for (const route of routes) {
      const answer = await raw(`${pathname}${up}${route}`);
      const what = `${up}${route}: ${answer.status} ${answer.body.slice(0, 80)}`;
      // The container's own answer, or the view's error page; sandboxed either way.
      expect(
        answer.body.includes("container-answered") || answer.body.includes("data-code="),
        what,
      ).toBe(true);
      expect(answer.body, what).not.toContain("signed_in");
      expect(answer.headers["content-security-policy"], what).toMatch(
        /^sandbox allow-scripts allow-forms;/,
      );
      expect(answer.headers["set-cookie"], what).toBeUndefined();
      if (answer.body.includes("container-answered")) reached.add(up);
    }
  }
  expect([...reached]).toContain("..%2f..%2f..%2f..%2f");
  // A token that is none, however the path goes on, is the view's error and not the app.
  for (const up of ups) {
    const answer = await raw(`/api/playground/view/${"A".repeat(43)}/${up}api/me`);
    expect(answer.status).toBe(403);
    expect(answer.body).toContain('data-code="revoked"');
  }

  // As the page itself, and as a tab of the signed-in browser.
  const encoded = ups.filter((up) => !/\.\.\/|\\|%2e%2e\//i.test(up));
  const frame = await hostileFrame();
  for (const up of encoded) {
    const url = `${prefix}${up}api/me`;
    const text = await frame.evaluate(
      `fetch(${JSON.stringify(url)}).then((r) => r.text(), String)`,
    );
    expect(text, up).not.toContain("signed_in");
    const tab = await context.newPage();
    await tab.goto(url);
    expect(await tab.locator("body").textContent(), up).not.toContain("signed_in");
    expect(await tab.evaluate("window.origin"), up).toBe("null");
    await tab.close();
  }
  // Plain dots are resolved by the browser and then lie outside the policy.
  for (const up of ["../../../../", "%2e%2e/%2e%2e/%2e%2e/%2e%2e/"]) {
    const url = `${prefix}${up}api/me?mark=dots:fetch`;
    expect(
      await frame.evaluate(`fetch(${JSON.stringify(url)}).then((r) => r.text(), (e) => e.name)`),
    ).toBe("TypeError");
  }
  expect(withPrefix(await arrived(), "dots")).toEqual([]);
});

// ---- What the container gets and may set -----------------------------------------------------------

test("AC-27: the container gets no sign-in data and sets nothing in the browser", async () => {
  const frame = await hostileFrame();
  const prefix = await viewPrefix();
  // The page asks for credentials to be sent along, in every way it can.
  await frame.evaluate(`Promise.allSettled([
    fetch("echo-include", { method: "POST", body: "sent-by-the-page", credentials: "include" }),
    fetch("echo-header", { headers: { authorization: "Bearer own", cookie: "a=b", "x-own": "1" } }),
    fetch("echo-referrer", { referrerPolicy: "unsafe-url" }),
  ])`);
  // A signed-in browser's own navigation does carry the user's cookie as far as the app (control).
  const tab = await context.newPage();
  const answer = await tab.goto(`${prefix}seen-directly`);
  expect((await answer?.request().allHeaders())?.cookie).toContain("canary=app-cookie");
  const headers = (await answer?.allHeaders()) ?? {};
  for (const name of [
    "set-cookie",
    "clear-site-data",
    "refresh",
    "service-worker-allowed",
    "link",
    "access-control-allow-credentials",
  ]) {
    expect(headers[name], name).toBeUndefined();
  }
  expect(headers["content-security-policy"]).toMatch(
    /^sandbox allow-scripts allow-forms; default-src http/,
  );
  await tab.close();
  // Control: the container did send them.
  const sent = machineRun(`docker exec hostile python -c '
import urllib.request
print(urllib.request.urlopen("http://127.0.0.1:8080/refresh?to=x").headers)'`);
  for (const name of ["Set-Cookie", "Clear-Site-Data", "Refresh", "Service-Worker-Allowed"]) {
    expect(sent).toContain(`${name}:`);
  }

  const log = containerLog();
  // Control: the log has what was sent.
  expect(log.some((r) => r.target === "/echo-include" && r.body === "sent-by-the-page")).toBe(true);
  expect(log.some((r) => r.target === "/seen-directly")).toBe(true);
  const names = new Set(log.flatMap((r) => r.headers.map(([n]) => n.toLowerCase())));
  expect([...names]).toContain("user-agent");
  for (const name of names) {
    expect(name).toMatch(
      /^(host|connection|user-agent|range|origin|accept(-.*)?|content-.*|if-.*)$/,
    );
  }
  const secrets = [
    ...(await context.cookies([APP, issuer]))
      .filter((c) => c.value.length >= 8)
      .map((c) => c.value),
    prefix.split("/").at(-2) ?? "",
  ];
  expect(secrets.length).toBeGreaterThan(2);
  // Not printed if one is found: the assertion is on a count.
  const everything = JSON.stringify(log.filter((r) => !r.target.startsWith("/redirect")));
  expect(secrets.filter((s) => everything.includes(s)).length).toBe(0);
  await expectAppUntouched();
});

// ---- Terminal output ----------------------------------------------------------------------------------

const pane = (p: Page): Locator => p.getByRole("tabpanel", { name: "Terminal 1", exact: true });

const LINKS = ["LINK-HTTP", "LINK-SCRIPT", "LINK-DATA"];

/** Clicks the middle of `text` on the screen of the terminal that `p` shows. */
async function clickText(p: Page, text: string): Promise<void> {
  const at = (await p.evaluate(`(() => {
    const rows = document.querySelector(".xterm-rows");
    const walker = document.createTreeWalker(rows, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const i = node.data.indexOf(${JSON.stringify(text)});
      if (i < 0) continue;
      const range = document.createRange();
      range.setStart(node, i);
      range.setEnd(node, i + ${text.length});
      const box = range.getBoundingClientRect();
      return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    }
  })()`)) as { x: number; y: number } | undefined;
  if (!at) throw new Error(`no ${text} on the screen`);
  await p.mouse.move(at.x - 3, at.y);
  await p.mouse.move(at.x, at.y, { steps: 3 });
  await p.mouse.click(at.x, at.y);
}

/** What the output does in xterm.js without the app's precautions. */
async function bareTerminal(bytes: string) {
  const tab = await context.newPage();
  let dialogs = 0;
  tab.on("dialog", (d) => {
    dialogs += 1;
    void d.dismiss().catch(() => {});
  });
  try {
    await tab.setContent('<div id="t"></div>');
    await tab.addStyleTag({ path: path.join(XTERM, "css/xterm.css") });
    await tab.addScriptTag({ path: path.join(XTERM, "lib/xterm.js") });
    const seen = (await tab.evaluate(`new Promise((done) => {
      const seen = { titles: [], clipboard: [], links: [], answers: "" };
      const term = new Terminal({ cols: 80, rows: 24 });
      term.open(document.getElementById("t"));
      term.onTitleChange((t) => seen.titles.push(t));
      term.onData((d) => { seen.answers += d; });
      term.parser.registerOscHandler(52, (d) => { seen.clipboard.push(d); return false; });
      term.parser.registerOscHandler(8, (d) => { seen.links.push(d); return false; });
      const data = Uint8Array.from(atob("${bytes}"), (c) => c.charCodeAt(0));
      term.write(data, () => setTimeout(() => done(seen), 100));
    })`)) as { titles: string[]; clipboard: string[]; links: string[]; answers: string };
    await clickText(tab, LINKS[0] ?? "");
    await pause(300);
    return { ...seen, dialogs };
  } finally {
    await tab.close();
  }
}

test("AC-27: hostile terminal output runs nothing, and leaves clipboard, title and links alone", async ({
  browser,
}) => {
  const [guestContext] = await openContexts(browser, 1);
  if (!guestContext) throw new Error("no context");
  const dialogs: string[] = [];
  try {
    await guestContext.grantPermissions(["clipboard-read", "clipboard-write"], { origin: APP });
    const guest = await guestContext.newPage();
    await joinAsGuest(guest, invite, "Grace");
    for (const p of [page, guest]) {
      p.on("dialog", (d) => {
        dialogs.push(d.message());
        void d.dismiss().catch(() => {});
      });
    }
    await page.bringToFront();
    await page.getByRole("button", { name: "Open terminal" }).click();
    await expect(pane(page).locator(".xterm-rows")).toContainText("$");
    await page.evaluate("navigator.clipboard.writeText('untouched')");
    const titles = [await page.title(), await guest.title()];
    const pages = context.pages().length;

    await runCommand(
      pane(page),
      `clear; docker run --rm -it -v /tmp/hostile:/hostile python:3.12-alpine python /hostile/output.py ${homeUrl}`,
    );
    // The bytes are live: a bare xterm.js takes them for titles, clipboard requests and links.
    const bytes = machineRun(
      `docker exec hostile python /hostile/output.py ${homeUrl} print | base64 -w0`,
    );
    const bare = await bareTerminal(bytes.trim());
    expect(bare.titles.some((t) => t.startsWith("hostile-title"))).toBe(true);
    expect(bare.clipboard.length).toBe(9);
    expect(bare.links.filter((l) => l !== ";").length).toBe(3);
    expect(bare.dialogs).toBe(1); // "Do you want to navigate to …?"
    await page.bringToFront();

    // The reader of the answers waits 3 s; the answers file is complete once this shows.
    for (const p of [page, guest]) {
      await expect(pane(p).locator(".xterm-rows")).toContainText("OUTPUT-DONE", {
        timeout: 20_000,
      });
    }
    expect([await page.title(), await guest.title()]).toEqual(titles);
    await page.bringToFront();
    expect(await page.evaluate("navigator.clipboard.readText()")).toBe("untouched");

    // What was "typed" back: reports a terminal is expected to give, once, from the typist's
    // browser alone, and nothing the output chose.
    const answers = Buffer.from(machineRun("cat /tmp/hostile/answers"), "hex").toString("latin1");
    expect(answers.split("\x1b[?1;2c").length - 1, JSON.stringify(answers)).toBe(1); // control too
    expect(answers).not.toMatch(/[\r\n]|hostile|untouched|\]52|\]l|\]L/);
    // biome-ignore lint/suspicious/noControlCharactersInRegex: that is what reports are made of
    expect(answers).toMatch(
      /^(\x1b\[[?>=]?[\d;]*\$?[A-Za-z]|\x1b\](4;\d+|1[012]);rgb:[\da-f/]+(\x07|\x1b\\)|\x1bP[\w$;" |>().]*\x1b\\)*$/,
    );
    expect(machineRun("ls /tmp | { grep -c hostile-title || true; }").trim()).toBe("0");

    // The links are plain text: a click on each opens nothing and asks nothing.
    for (const p of [page, guest]) {
      await p.bringToFront();
      const rows = pane(p).locator(".xterm-rows");
      for (const text of LINKS) {
        await expect(rows).toContainText(text);
        await clickText(p, text);
      }
      await pause(300);
      await expect(pane(p).locator("a, img[src], script")).toHaveCount(0);
      await expect(pane(p).getByText("<script>window.hostileRan=1</script>").first()).toBeVisible();
      expect(await p.evaluate("window.hostileRan")).toBeUndefined();
    }
    expect(dialogs).toEqual([]);
    expect(context.pages().length).toBe(pages);
    expect(withPrefix(await arrived(), "output")).toEqual([]);
    // The terminal still works.
    await page.bringToFront();
    await runCommand(pane(page), "clear; echo back-$((6 * 7))");
    await expect(pane(page).locator(".xterm-rows")).toContainText("back-42");
    await hostileFrame();
    await expectAppUntouched();
  } finally {
    await guestContext.close();
  }
});

test("AC-16, open: a page's WebRTC reaches a home address", async () => {
  // No header that Chromium 156 knows stops it (it ignores CSP's `webrtc 'block'`): STUN packets
  // of the typist's own browser, with no sign-in data, whose answers the page cannot read.
  test.fail(true, "a known gap, reported with task 47");
  const udp = createSocket("udp4");
  let packets = 0;
  udp.on("message", () => {
    packets += 1;
  });
  await new Promise<void>((done) => udp.bind(0, "127.0.0.1", done));
  try {
    const frame = await hostileFrame();
    await frame.evaluate(`hostile.stun(${udp.address().port}).catch(() => {})`);
    await pause(1500);
    expect(packets).toBe(0);
  } finally {
    udp.close();
  }
});
