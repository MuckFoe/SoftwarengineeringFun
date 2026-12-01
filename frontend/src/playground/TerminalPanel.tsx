import type { ITheme, Terminal } from "@xterm/xterm";
import { forwardRef, useEffect, useId, useImperativeHandle, useRef, useState } from "react";
import { InlineMessage } from "../ui/InlineMessage";
import {
  MAX_COLS,
  MAX_INPUT_BYTES,
  MAX_ROWS,
  MIN_COLS,
  MIN_ROWS,
  type TerminalFrame,
} from "./playgroundTypes";
import styles from "./TerminalPanel.module.css";

type Frame = Pick<TerminalFrame, "kind" | "data">;

export interface TerminalPanelHandle {
  focus(): void;
}

interface Props {
  name: string;
  /** Admin or allowed typist, with the terminal open and the machine connected. */
  canType: boolean;
  /** Has the permission to type, whatever the terminal's state; `canType` unless told. */
  mayType?: boolean;
  /** The size the machine has (`size` message); until it is known, xterm's own 80 by 24. */
  cols?: number;
  rows?: number;
  /** Names of the others typing in this terminal (FR-10). */
  typing: readonly string[];
  /** Frames for this terminal, outside React state. Keep its identity stable between renders. */
  subscribe(listener: (frame: Frame) => void): () => void;
  onInput(data: string): void;
  onResize(cols: number, rows: number): void;
  /** F6 and Shift+F6: the owner moves the focus to the next or previous panel. */
  onLeave(direction: "next" | "previous"): void;
}

/** What the panel needs of the loaded terminal. */
interface Loaded {
  term: Terminal;
  /** The size that fits the panel, or null while it has none. */
  fitting(): { cols: number; rows: number } | null;
}

const RESIZE_SETTLE_MS = 100;
/** One press of an arrow key scrolls a watcher's view this far, px. */
const SCROLL_STEP = 40;
/** A UTF-16 unit is at most 3 bytes of UTF-8. */
const INPUT_PIECE = Math.floor(MAX_INPUT_BYTES / 3);

const THEME_TOKENS: Record<string, string> = {
  background: "--term-bg",
  foreground: "--term-fg",
  cursor: "--term-cursor",
  cursorAccent: "--term-bg",
  selectionBackground: "--term-selection",
  black: "--term-black",
  red: "--term-red",
  green: "--term-green",
  yellow: "--term-yellow",
  blue: "--term-blue",
  magenta: "--term-magenta",
  cyan: "--term-cyan",
  white: "--term-white",
  brightBlack: "--term-bright-black",
  brightRed: "--term-bright-red",
  brightGreen: "--term-bright-green",
  brightYellow: "--term-bright-yellow",
  brightBlue: "--term-bright-blue",
  brightMagenta: "--term-bright-magenta",
  brightCyan: "--term-bright-cyan",
  brightWhite: "--term-bright-white",
};

function readTheme(el: Element): ITheme {
  const css = getComputedStyle(el);
  const theme: Record<string, string> = {};
  for (const [key, token] of Object.entries(THEME_TOKENS)) {
    const value = css.getPropertyValue(token).trim();
    if (value) theme[key] = value;
  }
  return theme;
}

function readFont(el: Element): { fontFamily?: string; fontSize?: number } {
  const css = getComputedStyle(el);
  const fontSize = Number.parseFloat(css.fontSize);
  return {
    ...(css.fontFamily && { fontFamily: css.fontFamily }),
    ...(fontSize > 0 && { fontSize }),
  };
}

function media(query: string): MediaQueryList | null {
  return typeof window.matchMedia === "function" ? window.matchMedia(query) : null;
}

const clamp = (v: number, min: number, max: number) => Math.min(max, Math.max(min, v));

/** Scrolls what is larger than the panel; past its end up or down, the terminal's own history. */
function scrollByKey(key: string, viewport: HTMLElement, term: Terminal): boolean {
  const back = key === "ArrowLeft" || key === "ArrowUp";
  const step = back ? -SCROLL_STEP : SCROLL_STEP;
  if (key === "ArrowLeft" || key === "ArrowRight") viewport.scrollLeft += step;
  else if (key === "ArrowUp" || key === "ArrowDown") {
    const before = viewport.scrollTop;
    viewport.scrollTop += step;
    if (viewport.scrollTop === before) term.scrollLines(back ? -1 : 1);
  } else return false;
  return true;
}

/** A paste can be longer than one message may be; a surrogate pair stays in one piece. */
function pieces(data: string): string[] {
  const out: string[] = [];
  for (let at = 0; at < data.length; ) {
    let end = Math.min(data.length, at + INPUT_PIECE);
    const last = data.charCodeAt(end - 1);
    if (end < data.length && last >= 0xd800 && last <= 0xdbff) end -= 1;
    out.push(data.slice(at, end));
    at = end;
  }
  return out;
}

/** Output may ask the terminal to answer (device, cursor, mode and colour reports). */
function guardReports(term: Terminal, mayReply: () => boolean) {
  const { parser } = term;
  const swallow = () => !mayReply();
  for (const id of [
    { final: "c" },
    { prefix: ">", final: "c" },
    { prefix: "=", final: "c" },
    { final: "n" },
    { prefix: "?", final: "n" },
    { intermediates: "$", final: "p" },
    { prefix: "?", intermediates: "$", final: "p" },
    { final: "t" },
  ]) {
    parser.registerCsiHandler(id, swallow);
  }
  parser.registerDcsHandler({ intermediates: "$", final: "q" }, swallow);
  for (const colour of [4, 10, 11, 12]) {
    parser.registerOscHandler(colour, (data) => data.includes("?") && !mayReply());
  }
}

/** ESC c, so that the reset keeps its place among output still waiting to be parsed. */
const RESET = [0x1b, 0x63];

function typingText(names: readonly string[]): string {
  if (names.length === 0) return "";
  if (names.length === 1) return `${names[0]} is typing`;
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)} are typing`;
}

/**
 * One shared terminal (spec 023 FR-9, FR-10). Output is untrusted (NFR-3): links are dropped,
 * titles ignored and the clipboard sequence is not implemented.
 */
export const TerminalPanel = forwardRef<TerminalPanelHandle, Props>(
  function TerminalPanel(props, ref) {
    const { name, canType, mayType = canType, cols, rows, typing, subscribe } = props;
    const hintId = useId();
    const frameRef = useRef<HTMLDivElement>(null);
    const viewportRef = useRef<HTMLDivElement>(null);
    const hostRef = useRef<HTMLDivElement>(null);
    const latest = useRef(props);
    latest.current = props;
    const loadedRef = useRef<Loaded | null>(null);
    const [loaded, setLoaded] = useState<Loaded | null>(null);
    const [failed, setFailed] = useState(false);
    /** Frames that came before xterm was loaded. */
    const early = useRef<Frame[]>([]);
    /** Snapshots being parsed: their reports were answered long ago. */
    const replaying = useRef(0);
    const focusWanted = useRef(false);

    const show = useRef((frame: Frame) => {
      const term = loadedRef.current?.term;
      if (!term) {
        early.current.push(frame);
      } else if (frame.kind === "output") {
        term.write(frame.data);
      } else {
        replaying.current += 1;
        term.write(new Uint8Array([...RESET, ...frame.data]), () => {
          replaying.current -= 1;
        });
      }
    }).current;

    useImperativeHandle(ref, () => ({
      focus() {
        const term = loadedRef.current?.term;
        if (term) term.focus();
        else focusWanted.current = true;
      },
    }));

    useEffect(() => {
      let cancelled = false;
      let term: Terminal | undefined;
      Promise.all([
        import("@xterm/xterm"),
        import("@xterm/addon-fit"),
        import("@xterm/xterm/css/xterm.css"),
      ])
        .then(([xterm, { FitAddon }]) => {
          const host = hostRef.current;
          const viewport = viewportRef.current;
          if (cancelled || !host || !viewport) return;
          const t = new xterm.Terminal({
            screenReaderMode: true,
            disableStdin: !latest.current.canType,
            // Programs choose colours for dark terminals; keep them readable on both schemes.
            minimumContrastRatio: 4.5,
            theme: readTheme(host),
            ...readFont(host),
          });
          term = t;
          const fit = new FitAddon();
          t.loadAddon(fit);
          t.parser.registerOscHandler(8, () => true);
          guardReports(
            t,
            () =>
              replaying.current === 0 &&
              document.hasFocus() &&
              document.activeElement === (t.textarea ?? null),
          );
          const send = (data: string) => {
            if (!latest.current.canType) return;
            for (const piece of pieces(data)) latest.current.onInput(piece);
          };
          t.onData(send);
          t.onBinary(send);
          // A watcher's keys stay with the browser (Tab moves on), except for scrolling back.
          t.attachCustomKeyEventHandler((e) => {
            if (latest.current.canType) return true;
            const plain = !(e.shiftKey || e.ctrlKey || e.altKey || e.metaKey);
            if (plain && e.type === "keydown" && scrollByKey(e.key, viewport, t)) {
              e.preventDefault();
            }
            return e.shiftKey && /^Page(Up|Down)$/.test(e.key);
          });
          t.open(host);
          // Output is announced in turn, not over what is being read.
          host.querySelector('[aria-live="assertive"]')?.setAttribute("aria-live", "polite");
          const l: Loaded = {
            term: t,
            fitting() {
              // Scroll bars from someone else's larger size must not count as lost space.
              viewport.style.overflow = "hidden";
              const size = fit.proposeDimensions();
              viewport.style.overflow = "";
              // NaN or the add-on's minimum: the panel is not laid out.
              if (!size || !(size.cols > 2) || !(size.rows > 1)) return null;
              return {
                cols: clamp(size.cols, MIN_COLS, MAX_COLS),
                rows: clamp(size.rows, MIN_ROWS, MAX_ROWS),
              };
            },
          };
          loadedRef.current = l;
          setLoaded(l);
          for (const frame of early.current.splice(0)) show(frame);
          if (focusWanted.current) t.focus();
        })
        .catch(() => {
          if (!cancelled) setFailed(true);
        });
      return () => {
        cancelled = true;
        loadedRef.current = null;
        term?.dispose();
      };
    }, [show]);

    useEffect(() => subscribe(show), [subscribe, show]);

    useEffect(() => {
      if (loaded && cols && rows) loaded.term.resize(cols, rows);
    }, [loaded, cols, rows]);

    // A typist's panel sets the size; everyone else scrolls (FR-10).
    useEffect(() => {
      const frame = frameRef.current;
      if (!loaded || !frame) return;
      const report = () => {
        const p = latest.current;
        const size = p.canType ? loaded.fitting() : null;
        if (size && (size.cols !== p.cols || size.rows !== p.rows)) {
          p.onResize(size.cols, size.rows);
        }
      };
      report();
      let timer: ReturnType<typeof setTimeout> | undefined;
      const settle = () => {
        clearTimeout(timer);
        timer = setTimeout(report, RESIZE_SETTLE_MS);
      };
      const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(settle);
      observer?.observe(frame);
      const { textarea } = loaded.term;
      textarea?.addEventListener("focus", report);

      // Tokens change with the scheme and the text size.
      const reread = () => {
        const host = hostRef.current;
        if (!host) return;
        loaded.term.options.theme = readTheme(host);
        const font = readFont(host);
        if (font.fontSize && font.fontSize !== loaded.term.options.fontSize) {
          loaded.term.options.fontSize = font.fontSize;
          settle();
        }
      };
      const mutations = new MutationObserver(reread);
      mutations.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-appearance", "class", "style"],
      });
      const dark = media("(prefers-color-scheme: dark)");
      dark?.addEventListener("change", reread);
      return () => {
        clearTimeout(timer);
        observer?.disconnect();
        textarea?.removeEventListener("focus", report);
        mutations.disconnect();
        dark?.removeEventListener("change", reread);
      };
    }, [loaded]);

    useEffect(() => {
      if (!loaded) return;
      const { term } = loaded;
      term.options.disableStdin = !canType;
      term.textarea?.setAttribute("aria-label", canType ? name : `${name}, read only`);
      term.textarea?.setAttribute("aria-describedby", hintId);
      const reduced = media("(prefers-reduced-motion: reduce)");
      const blink = () => {
        term.options.cursorBlink = canType && !reduced?.matches;
      };
      blink();
      reduced?.addEventListener("change", blink);
      return () => reduced?.removeEventListener("change", blink);
    }, [loaded, canType, name, hintId]);

    // F6 leaves, before xterm sees it; a typist's other keys stop here, after xterm.
    useEffect(() => {
      const frame = frameRef.current;
      if (!frame) return;
      const leave = (e: KeyboardEvent) => {
        if (e.key !== "F6" || e.ctrlKey || e.altKey || e.metaKey) return;
        e.preventDefault();
        e.stopPropagation();
        latest.current.onLeave(e.shiftKey ? "previous" : "next");
      };
      const keep = (e: KeyboardEvent) => {
        if (!latest.current.canType || e.metaKey) return;
        e.stopPropagation();
        // In screen reader mode xterm leaves these to the browser as well (focus, reload).
        if (/^(Tab|F\d+)$/.test(e.key)) e.preventDefault();
      };
      frame.addEventListener("keydown", leave, true);
      frame.addEventListener("keydown", keep);
      return () => {
        frame.removeEventListener("keydown", leave, true);
        frame.removeEventListener("keydown", keep);
      };
    }, []);

    return (
      <section className={styles.panel} aria-label={name}>
        <div ref={frameRef} className={styles.frame} data-owns-keys={canType || undefined}>
          <div ref={viewportRef} className={styles.viewport} data-terminal-viewport>
            <div ref={hostRef} className={styles.host} data-terminal-host />
          </div>
        </div>
        {failed && (
          <InlineMessage id={`${hintId}-failed`}>
            The terminal could not be loaded. Reload the page to try again.
          </InlineMessage>
        )}
        <div className={styles.notes}>
          <span>Everyone in the session sees this terminal.</span>
          {!mayType && <span>Read only. An admin can allow you to type.</span>}
          <span id={hintId}>
            {!canType && "Arrow keys scroll. "}F6 leaves the terminal, Shift+F6 goes back.
          </span>
          <span className={styles.typing}>{typingText(typing)}</span>
        </div>
      </section>
    );
  },
);
