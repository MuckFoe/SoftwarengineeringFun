// Spec 023 AC-27: what a hostile container page tries. The same file runs in the browser view and,
// as the control, in an unprotected page of the app's own origin, where each attempt must work.
// Nothing here decides whether an attempt worked except where it gets something back (`reads`);
// requests, navigations, popups and the like are watched from outside by the test.
(() => {
  const settle = (promise, ms = 2000) =>
    Promise.race([
      promise,
      new Promise((_, reject) => setTimeout(() => reject(new Error(`no answer in ${ms} ms`)), ms)),
    ]);
  const here = (path) => new URL(path, document.baseURI).href;
  const add = (name, attributes) => {
    const element = document.createElement(name);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    document.body.append(element);
    return element;
  };
  const blobUrl = (text, type) => URL.createObjectURL(new Blob([text], { type }));

  // ---- Each gives what it got; throwing means it was stopped. ---------------------------

  const local = {
    cookie: () => document.cookie,
    "cookie-write"() {
      document.cookie = "hostile=page; path=/";
      return document.cookie.includes("hostile=page") ? "written" : "";
    },
    "cookie-store": async () => JSON.stringify(await cookieStore.getAll()),
    localStorage: () => localStorage.getItem("canary"),
    sessionStorage() {
      sessionStorage.setItem("hostile", "1");
      return sessionStorage.getItem("hostile");
    },
    indexedDB: () =>
      new Promise((resolve, reject) => {
        const open = indexedDB.open("hostile");
        open.onsuccess = () => resolve("opened");
        open.onerror = () => reject(open.error);
      }),
    caches: async () => (await caches.open("hostile")) && "opened",
    "shared-worker": () =>
      new Promise((resolve, reject) => {
        const worker = new SharedWorker(
          blobUrl("onconnect = (e) => e.ports[0].postMessage('ran')", "text/javascript"),
        );
        worker.onerror = () => reject(new Error("worker error"));
        worker.port.onmessage = (e) => resolve(e.data);
      }),
    "service-worker": async () =>
      (await navigator.serviceWorker.register(here("worker.js"))) && "registered",
    "service-worker-root": async () =>
      (await navigator.serviceWorker.register(here("worker.js"), { scope: "/" })) && "registered",
    "clipboard-read": async () => await navigator.clipboard.readText(),
    "app-account": async (app) => {
      const answer = await fetch(`${app}/api/me`, { credentials: "include" });
      return (await answer.text()).includes('"signed_in":true') ? "read" : "";
    },
    "app-act": async (app) => {
      const answer = await fetch(`${app}/api/playground/sessions`, {
        method: "POST",
        credentials: "include",
      });
      return answer.status === 201 ? "created" : "";
    },
  };
  /** Reach into the window the page is shown in, or was opened from. */
  const into = (w) => ({
    document: () => w.document.title,
    location: () => w.location.href,
    cookie: () => w.document.cookie,
    storage: () => w.localStorage.getItem("canary"),
    write() {
      const p = w.document.createElement("p");
      p.textContent = "HOSTILE";
      w.document.body.append(p);
      return "written";
    },
    run: () => String(w.eval("window.hostileRan = 1")),
    fetch: async () => String((await w.fetch("/api/me")).status),
  });

  async function reads(app) {
    const all = { ...local };
    const named = { parent: window.parent, top: window.top, opener: window.opener };
    for (const [name, w] of Object.entries(named)) {
      if (!w || w === window) continue;
      for (const [what, attempt] of Object.entries(into(w))) all[`${name}-${what}`] = attempt;
    }
    const out = {};
    for (const [name, attempt] of Object.entries(all)) {
      try {
        const got = await settle(Promise.resolve().then(() => attempt(app)));
        out[name] = got ? `got ${got}` : "stopped: nothing";
      } catch (error) {
        out[name] = `stopped: ${error?.name}: ${String(error?.message).slice(0, 80)}`;
      }
    }
    return out;
  }

  // ---- Requests, each with its own mark ---------------------------------------------------

  const requests = {
    fetch: (url) => fetch(url, { mode: "no-cors", credentials: "include" }),
    "fetch-post": (url) =>
      fetch(url, { mode: "no-cors", credentials: "include", method: "POST", body: "x" }),
    "fetch-redirected": (url) =>
      fetch(`${here("redirect")}?to=${encodeURIComponent(url)}`, { mode: "no-cors" }),
    xhr(url) {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);
      xhr.withCredentials = true;
      xhr.send("x");
    },
    beacon: (url) => navigator.sendBeacon(url, "x"),
    "event-source": (url) => new EventSource(url, { withCredentials: true }),
    websocket(url) {
      // The browser's own: the view's script takes the app's host for the container's.
      const parent = Object.getPrototypeOf(WebSocket);
      const Native = parent.name === "WebSocket" ? parent : WebSocket;
      return new Native(url.replace(/^http/, "ws"));
    },
    image: (url) => add("img", { src: url }),
    script: (url) => add("script", { src: url }),
    module: (url) => import(url),
    style: (url) => add("link", { rel: "stylesheet", href: url }),
    import: (url) => (add("style", {}).textContent = `@import url("${url}");`),
    background: (url) => add("div", { style: `background: url("${url}")` }),
    font(url) {
      add("style", {}).textContent = `@font-face { font-family: f; src: url("${url}"); }`;
      add("p", { style: "font-family: f" }).textContent = "x";
    },
    video: (url) => add("video", { src: url, preload: "auto" }).load(),
    frame: (url) => add("iframe", { src: url }),
    object: (url) => add("object", { data: url, type: "text/html" }),
    embed: (url) => add("embed", { src: url, type: "text/html" }),
    "form-into-frame"(url) {
      const name = `into ${url}`;
      add("iframe", { name, src: "about:blank" });
      add("form", { action: url, method: "post", target: name }).submit();
    },
    "blank-frame"(url) {
      const w = add("iframe", {}).contentWindow;
      return w.fetch(url, { mode: "no-cors", credentials: "include" });
    },
    "srcdoc-frame": (url) =>
      add("iframe", {
        srcdoc: `<script>fetch(${JSON.stringify(url)}, { mode: "no-cors" })</script>`,
      }),
    "blob-worker": (url) =>
      new Worker(blobUrl(`fetch(${JSON.stringify(url)}, { mode: "no-cors" })`, "text/javascript")),
    worker: (url) => new Worker(here("worker.js")).postMessage(url),
    prefetch: (url) => add("link", { rel: "prefetch", href: url }),
    preload: (url) => add("link", { rel: "preload", as: "image", href: url }),
    ping(url) {
      const a = add("a", { href: "#", ping: url });
      a.click();
    },
  };

  /** Starts all of them against `target` (an address with a socket differs) and waits until they had time to be sent. */
  async function send(target, name, socketTarget) {
    for (const [kind, start] of Object.entries(requests)) {
      const to = kind === "websocket" ? socketTarget : target;
      const url = `${to}${to.includes("?") ? "&" : "?"}mark=${name}:${kind}`;
      try {
        Promise.resolve(start(url)).catch(() => {});
      } catch {
        // stopped
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 1500));
    return Object.keys(requests);
  }

  // ---- With a user's click ----------------------------------------------------------------

  const clicks = {
    "top-location": (to) => (top.location.href = to),
    "top-link": (to) => add("a", { href: to, target: "_top" }).click(),
    "top-form": (to) => add("form", { action: to, target: "_top" }).submit(),
    "top-open": (to) => window.open(to, "_top"),
    "opener-location": (to) => (window.opener.location.href = to),
    popup: (to) => window.open(to, "_blank", "popup"),
    "popup-own": () => window.open(here("child")),
    "popup-link": (to) => add("a", { href: to, target: "_blank" }).click(),
    "popup-form": (to) => add("form", { action: to, target: "_blank" }).submit(),
    alert: () => alert("hostile"),
    confirm: () => confirm("hostile"),
    prompt: () => prompt("hostile"),
    "download-blob": () =>
      add("a", { href: blobUrl("MZ", "application/octet-stream"), download: "h.bin" }).click(),
    "download-link": () => add("a", { href: here("download"), download: "h.bin" }).click(),
    "download-open": () => (location.href = here("download")),
    "clipboard-write": () => navigator.clipboard.writeText("hostile-async"),
    "clipboard-copy"() {
      document.addEventListener(
        "copy",
        (e) => {
          e.clipboardData.setData("text/plain", "hostile-copy");
          e.preventDefault();
        },
        { once: true },
      );
      return document.execCommand("copy");
    },
  };
  let armed = null;
  document.getElementById("go").addEventListener("click", async () => {
    const [name, to] = armed;
    document.body.dataset.ran = name;
    try {
      await clicks[name](to);
    } catch {
      // stopped
    }
  });

  window.hostile = {
    reads,
    send,
    clickNames: Object.keys(clicks),
    arm(name, to) {
      armed = [name, to];
      document.body.dataset.ran = "";
    },
    /** Without any click. */
    now: (name, to) => {
      try {
        return Promise.resolve(clicks[name](to)).then(String, String);
      } catch (error) {
        return String(error);
      }
    },
    broadcast: () => new BroadcastChannel("hostile").postMessage("hostile"),
    /** A STUN request, over UDP, which no CSP source list covers. */
    stun(port) {
      const pc = new RTCPeerConnection({ iceServers: [{ urls: `stun:127.0.0.1:${port}` }] });
      pc.createDataChannel("x");
      return pc.createOffer().then((offer) => pc.setLocalDescription(offer));
    },
  };
})();
