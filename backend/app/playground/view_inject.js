// Spec 023: runs first in every container page shown in the browser view (plan "Pages": Paths).
// view_rewrite.py inlines it after `window.__PLAYGROUND_VIEW = "<path prefix, no end slash>"`.
// Applications expect to live at "/": root-relative addresses get the prefix. The path shown
// is reported to the session page, which treats it as display text only.
(() => {
  "use strict";

  const prefix = window.__PLAYGROUND_VIEW;
  const location = window.location;
  document.currentScript?.remove();

  /** True for the view's own paths; "<prefix>2" is not one. */
  const isOwn = (path) => path.startsWith(prefix) && /^(?:$|[/?#])/.test(path.slice(prefix.length));

  /** Root-relative strings with the prefix; everything else as it was. */
  function prefixed(value) {
    if (typeof value !== "string" || !/^\/(?![/\\])/.test(value) || isOwn(value)) return value;
    return prefix + value;
  }

  // ---- Paths ----------------------------------------------------------------------------

  function report() {
    if (!isOwn(location.pathname)) return;
    const path = (location.pathname.slice(prefix.length) || "/") + location.search + location.hash;
    window.parent.postMessage({ playground: "path", path }, "*");
  }

  for (const name of ["pushState", "replaceState"]) {
    const native = window.history[name];
    window.history[name] = (state, title, to) => {
      native.call(window.history, state, title, to == null ? to : prefixed(String(to)));
      report();
    };
  }
  window.addEventListener("popstate", report);
  report();

  // ---- Requests -------------------------------------------------------------------------

  const nativeFetch = window.fetch;
  window.fetch = (input, init) => nativeFetch.call(window, prefixed(input), init);

  const nativeOpen = window.XMLHttpRequest.prototype.open;
  window.XMLHttpRequest.prototype.open = function open(method, url, ...rest) {
    return nativeOpen.call(this, method, prefixed(url), ...rest);
  };

  /** WebSocket addresses usually name the host: those of this host are the page's own. */
  function socketAddress(value) {
    const text = String(value);
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const own = /^wss?:\/\/([^/?#\\]*)(.*)$/i.exec(text);
    const path = own && own[1] === location.host ? prefixed(own[2] || "/") : prefixed(text);
    return isOwn(path) ? `${scheme}//${location.host}${path}` : text;
  }

  const NativeSocket = window.WebSocket;
  window.WebSocket = class WebSocket extends NativeSocket {
    constructor(url, protocols) {
      super(socketAddress(url), protocols);
    }
  };
})();
