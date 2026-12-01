import {
  forwardRef,
  useEffect,
  useId,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { Button } from "../ui/Button";
import { Dialog } from "../ui/Dialog";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { SegmentedControl } from "../ui/SegmentedControl";
import { Tabs } from "../ui/Tabs";
import { TextField } from "../ui/TextField";
import type { PlaygroundState, TerminalState } from "./playgroundState";
import { MAX_TERMINALS, type PlaygroundErrorMessage, type TerminalFrame } from "./playgroundTypes";
import styles from "./TerminalGrid.module.css";
import { TerminalPanel, type TerminalPanelHandle } from "./TerminalPanel";

type FrameListener = (frame: Pick<TerminalFrame, "kind" | "data">) => void;

export interface TerminalGridHandle {
  /** Into the terminals from the panel before them (`start`) or after them (`end`). */
  focus(from?: "start" | "end"): void;
}

export interface TerminalGridProps {
  youId: string;
  /** Has the permission, whatever the machine's state (`isTypist`). */
  isTypist: boolean;
  /** Can type right now (`canType`). */
  canType: boolean;
  /** Mount the grid with the first real list: what it starts with is not announced. */
  terminals: TerminalState[];
  participants: PlaygroundState["participants"];
  typing: PlaygroundState["typing"];
  /** The last refusal; only `terminal_limit` is shown here. */
  error: PlaygroundErrorMessage | null;
  /** Frames of terminal `n` (`onTerminal` of the socket). Keep its identity stable. */
  subscribe(n: number, listener: FrameListener): () => void;
  onOpen(): void;
  onClose(n: number): void;
  onRename(n: number, name: string): void;
  onInput(n: number, data: string): void;
  onResize(n: number, cols: number, rows: number): void;
  /** F6 and Shift+F6 past the last or first terminal shown. */
  onLeave(direction: "next" | "previous"): void;
  /** Puts text in the session window's one polite live region. */
  announce(text: string): void;
}

type View = "single" | "side";

const VIEWS = [
  { value: "single", label: "Single" },
  { value: "side", label: "Side by side" },
] as const;

const MAX_NAME = 40;
const LIMIT_TEXT = `At most ${MAX_TERMINALS} terminals can be open. Close one to open another.`;
const NO_MACHINE_TEXT = "The machine is not connected, so no terminal can be opened.";

const CLOSED_TEXT: Record<string, string> = {
  disconnected: "an admin disconnected the machine.",
  link_lost: "the connection to the machine was lost.",
  closed: "a participant closed it.",
  exited: "its program ended.",
  reset: "an admin reset the playground.",
  idle: "nobody was connected for 15 minutes.",
};

const reasonText = (reason: string | null) => (reason && CLOSED_TEXT[reason]) || null;

function closedText(reason: string | null): string {
  const text = reasonText(reason);
  return text ? `This terminal is closed: ${text}` : "This terminal is closed.";
}

function joined(names: readonly string[]): string {
  if (names.length < 2) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/** What to announce between two lists, or an empty string. */
function changesText(before: TerminalState[], now: TerminalState[]): string {
  const openIn = (list: TerminalState[], n: number) => list.some((t) => t.n === n && t.open);
  const opened = now.filter((t) => t.open && !openIn(before, t.n));
  const closed = before.filter((t) => t.open && !openIn(now, t.n));
  const parts: string[] = [];
  if (opened.length > 0) parts.push(`${joined(opened.map((t) => t.name))} opened.`);
  if (closed.length > 0) {
    const reasons = closed.map((t) =>
      reasonText(now.find((c) => c.n === t.n)?.closedReason ?? null),
    );
    const reason = reasons.every((r) => r === reasons[0]) ? reasons[0] : null;
    parts.push(`${joined(closed.map((t) => t.name))} closed${reason ? `: ${reason}` : "."}`);
  }
  return parts.join(" ");
}

/**
 * The session's terminals, one at a time or side by side (spec 023 FR-8). Every terminal stays
 * mounted, so that switching keeps what it shows. The server decides what each request does;
 * this only hides what it would refuse.
 */
export const TerminalGrid = forwardRef<TerminalGridHandle, TerminalGridProps>(
  function TerminalGrid(props, ref) {
    const { youId, isTypist, canType, terminals, participants, typing, error } = props;
    const { subscribe, announce } = props;
    const id = useId();
    const [view, setView] = useState<View>("single");
    const [chosen, setChosen] = useState<number | null>(null);
    const [renaming, setRenaming] = useState<{ n: number; name: string } | null>(null);
    const [refused, setRefused] = useState(false);
    const [focusNext, setFocusNext] = useState<number | null>(null);
    const rootRef = useRef<HTMLElement>(null);
    const openRef = useRef<HTMLButtonElement>(null);
    const actionsRef = useRef<HTMLDivElement>(null);
    const panels = useRef(new Map<number, TerminalPanelHandle>());
    /** This participant asked for a terminal, or to close this one. */
    const opening = useRef(false);
    const closing = useRef<number | null>(null);

    const current = terminals.find((t) => t.n === chosen) ?? terminals[0];
    const visible = view === "side" ? terminals : current ? [current] : [];
    const openCount = terminals.filter((t) => t.open).length;
    const full = openCount >= MAX_TERMINALS;
    const reason = !canType ? NO_MACHINE_TEXT : full || refused ? LIMIT_TEXT : null;

    // A question overtaken by events is dropped, not kept for when they turn back.
    if (renaming && !(canType && terminals.some((t) => t.n === renaming.n && t.open))) {
      setRenaming(null);
    }

    const subscriberOf = useMemo(() => {
      const made = new Map<number, ReturnType<typeof make>>();
      const make = (n: number) => (listener: FrameListener) => subscribe(n, listener);
      return (n: number) => {
        const known = made.get(n) ?? make(n);
        made.set(n, known);
        return known;
      };
    }, [subscribe]);

    const before = useRef(terminals);
    useEffect(() => {
      const previous = before.current;
      if (previous === terminals) return;
      before.current = terminals;
      const text = changesText(previous, terminals);
      if (text) announce(text);

      const gone = closing.current;
      if (gone !== null && !terminals.some((t) => t.n === gone && t.open)) {
        closing.current = null;
        const active = document.activeElement;
        // The button that had the focus is disabled now.
        if (active === document.body || actionsRef.current?.contains(active)) {
          panels.current.get(gone)?.focus();
        }
      }
      const opened = terminals.find((t) => t.open && !previous.some((p) => p.n === t.n && p.open));
      if (opening.current && opened) {
        opening.current = false;
        setChosen(opened.n);
        const active = document.activeElement;
        if (active === document.body || active === openRef.current) {
          setFocusNext(opened.n);
        }
      }
    }, [terminals, announce]);

    // A terminal can take the focus once it is shown.
    useEffect(() => {
      if (focusNext === null) return;
      setFocusNext(null);
      panels.current.get(focusNext)?.focus();
    }, [focusNext]);

    const seenError = useRef(error);
    useEffect(() => {
      if (error === seenError.current) return;
      seenError.current = error;
      if (error === null) return;
      opening.current = false;
      if (error.code !== "terminal_limit") return;
      setRefused(true);
      announce(LIMIT_TEXT);
    }, [error, announce]);

    // The refusal was about the number of terminals at that time.
    const seenCount = useRef(openCount);
    useEffect(() => {
      if (seenCount.current === openCount) return;
      seenCount.current = openCount;
      setRefused(false);
    }, [openCount]);

    useImperativeHandle(ref, () => ({
      focus(from = "start") {
        const target = from === "end" ? visible.at(-1) : visible[0];
        if (target) panels.current.get(target.n)?.focus();
        else rootRef.current?.focus();
      },
    }));

    function open() {
      opening.current = true;
      setRefused(false);
      props.onOpen();
    }

    function leave(n: number, direction: "next" | "previous") {
      const at = visible.findIndex((t) => t.n === n) + (direction === "next" ? 1 : -1);
      const target = visible[at];
      if (target) panels.current.get(target.n)?.focus();
      else props.onLeave(direction);
    }

    function rename() {
      const name = renaming?.name.trim();
      if (!renaming || !name) return;
      props.onRename(renaming.n, name);
      setRenaming(null);
    }

    const typingIn = (n: number) =>
      typing.flatMap((t) => {
        if (t.n !== n || t.participant_id === youId) return [];
        return participants.find((p) => p.id === t.participant_id)?.name ?? [];
      });

    return (
      <section ref={rootRef} className={styles.grid} aria-label="Terminals" tabIndex={-1}>
        {(terminals.length > 0 || isTypist) && (
          <div className={styles.toolbar} data-empty={current ? undefined : ""}>
            {current && (
              <>
                <div className={styles.tabs}>
                  <Tabs
                    label="Terminal"
                    tabs={terminals.map((t) => ({
                      id: String(t.n),
                      label: t.open ? t.name : `${t.name}, closed`,
                    }))}
                    value={String(current.n)}
                    onChange={(n) => setChosen(Number(n))}
                  />
                </div>
                <SegmentedControl<View>
                  label="Terminal view"
                  value={view}
                  onChange={setView}
                  options={VIEWS}
                />
              </>
            )}
            {isTypist && (
              <div ref={actionsRef} className={styles.actions}>
                {current && (
                  <>
                    <IconButton
                      icon="pencil"
                      label={`Rename ${current.name}`}
                      disabled={!canType || !current.open}
                      onClick={() => setRenaming({ n: current.n, name: current.name })}
                    />
                    <IconButton
                      icon="trash"
                      label={`Close ${current.name}`}
                      disabled={!canType || !current.open}
                      onClick={() => {
                        closing.current = current.n;
                        props.onClose(current.n);
                      }}
                    />
                  </>
                )}
                <Button
                  ref={openRef}
                  size="xs"
                  icon="plus"
                  disabled={!canType || full}
                  aria-describedby={reason ? `${id}-reason` : undefined}
                  onClick={open}
                >
                  Open terminal
                </Button>
              </div>
            )}
            {isTypist && reason && (
              <p id={`${id}-reason`} className={styles.reason}>
                {reason}
              </p>
            )}
          </div>
        )}
        {terminals.length === 0 ? (
          <EmptyState icon="bottomPanel" title="No terminals">
            {canType
              ? "Open a terminal to work on the machine."
              : "Terminals appear here when someone opens one."}
          </EmptyState>
        ) : (
          <div className={styles.panes} data-view={view}>
            {terminals.map((t) => (
              <div
                key={t.n}
                className={styles.pane}
                role="tabpanel"
                aria-label={t.name}
                data-current={view === "side" && t === current ? "" : undefined}
                hidden={!visible.includes(t)}
                onFocus={() => setChosen(t.n)}
              >
                {view === "side" && (
                  <p className={styles.caption} aria-hidden="true">
                    {t.name}
                  </p>
                )}
                {!t.open && <p className={styles.closed}>{closedText(t.closedReason)}</p>}
                <div className={styles.terminal}>
                  <TerminalPanel
                    ref={(handle) => {
                      if (handle) panels.current.set(t.n, handle);
                      else panels.current.delete(t.n);
                    }}
                    name={t.name}
                    canType={canType && t.open}
                    mayType={isTypist}
                    cols={t.size?.cols}
                    rows={t.size?.rows}
                    typing={typingIn(t.n)}
                    subscribe={subscriberOf(t.n)}
                    onInput={(data) => props.onInput(t.n, data)}
                    onResize={(cols, rows) => {
                      // A terminal nobody looks at here must not change size for the others.
                      if (visible.includes(t)) props.onResize(t.n, cols, rows);
                    }}
                    onLeave={(direction) => leave(t.n, direction)}
                  />
                </div>
              </div>
            ))}
          </div>
        )}
        {renaming && (
          <Dialog
            open
            title="Rename terminal"
            onClose={() => setRenaming(null)}
            defaultAction={rename}
            footer={
              <>
                <Button onClick={() => setRenaming(null)}>Cancel</Button>
                <Button type="submit" variant="primary" disabled={!renaming.name.trim()}>
                  Rename
                </Button>
              </>
            }
          >
            <TextField
              label="Name"
              value={renaming.name}
              maxLength={MAX_NAME}
              onChange={(name) => setRenaming({ ...renaming, name })}
            />
          </Dialog>
        )}
      </section>
    );
  },
);
