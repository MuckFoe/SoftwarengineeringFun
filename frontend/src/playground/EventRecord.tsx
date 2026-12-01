import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { InlineMessage } from "../ui/InlineMessage";
import { ListItem } from "../ui/ListItem";
import styles from "./EventRecord.module.css";
import { isPlaygroundError, listEvents } from "./playgroundApi";
import { localTime } from "./playgroundTime";
import type { PlaygroundEvent, PlaygroundEventKind } from "./playgroundTypes";

const PAGE = 50;

const DISCONNECTED: Record<string, string> = {
  deleted: "the session was deleted",
  stale: "the session was not used for a while",
  taken_over: "another session took the machine over",
};

/** `closed` is the actor's own doing and needs no reason. */
const CLOSED: Record<string, string> = {
  closed: "",
  disconnected: "the machine was disconnected",
  exited: "its program ended",
  idle: "nobody was connected for 15 minutes",
  link_lost: "the connection to the machine was lost",
  reset: "the playground was reset",
};

/** The end of a sentence that may have a reason; one not known here is shown by its name. */
function because(reason: unknown, known: Record<string, string>): string {
  if (typeof reason !== "string") return ".";
  if (!Object.hasOwn(known, reason)) return ` (${reason}).`;
  return known[reason] ? `: ${known[reason]}.` : ".";
}

const participant = ({ detail }: PlaygroundEvent) =>
  typeof detail.participant === "string" ? <bdi>{detail.participant}</bdi> : "a participant";

const terminal = ({ detail }: PlaygroundEvent) =>
  typeof detail.terminal === "number" ? `terminal ${detail.terminal}` : "a terminal";

/** What happened, following the actor's name. */
const WHAT: Record<PlaygroundEventKind, (event: PlaygroundEvent) => ReactNode> = {
  session_created: () => "created the session.",
  session_deleted: () => "deleted the session.",
  connected: () => "connected the session to the machine.",
  disconnected: (e) =>
    `disconnected the session from the machine${because(e.detail.reason, DISCONNECTED)}`,
  typing_allowed: (e) => <>allowed {participant(e)} to type.</>,
  typing_withdrawn: (e) => <>withdrew {participant(e)}'s permission to type.</>,
  typing_lapsed: (e) => (
    <>ended {participant(e)}'s permission to type: no admin had been there for 10 minutes.</>
  ),
  participant_removed: (e) => <>removed {participant(e)} from the session.</>,
  invite_replaced: () => "replaced the invite link.",
  terminal_opened: (e) => `opened ${terminal(e)}.`,
  terminal_closed: (e) => `closed ${terminal(e)}${because(e.detail.reason, CLOSED)}`,
  reset: () => "reset the playground.",
};

function Sentence({ event }: { event: PlaygroundEvent }) {
  const actor = <bdi>{event.actor_name}</bdi>;
  // A kind newer than this page.
  if (!Object.hasOwn(WHAT, event.kind))
    return (
      <>
        {actor}: {event.kind}
      </>
    );
  return (
    <>
      {actor} {WHAT[event.kind](event)}
    </>
  );
}

/** Which session it was; all have the same title. */
function SessionName({ event }: { event: PlaygroundEvent }) {
  if (!event.session_host || !event.session_started_at) return null;
  return (
    <span className={styles.session}>
      <bdi>{event.session_host}</bdi>'s session, started {localTime(event.session_started_at)}
    </span>
  );
}

async function readPage(before?: number): Promise<PlaygroundEvent[] | null> {
  try {
    const found = await listEvents({ before, limit: PAGE });
    return isPlaygroundError(found) ? null : found;
  } catch {
    return null;
  }
}

/** Who did what and when, newest first (spec 023 FR-21), for admins; read when mounted. */
export function EventRecord() {
  // `null` until the first page is read.
  const [events, setEvents] = useState<PlaygroundEvent[] | null>(null);
  const [more, setMore] = useState(false);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(false);
  const [status, setStatus] = useState("");
  const pending = useRef(false);
  const mounted = useRef(false);
  const button = useRef<HTMLButtonElement>(null);
  const statusLine = useRef<HTMLParagraphElement>(null);
  const focusStatus = useRef(false);

  const load = useCallback(async (before?: number) => {
    if (pending.current) return;
    pending.current = true;
    setLoading(true);
    const found = await readPage(before);
    pending.current = false;
    if (!mounted.current) return;
    const focused = button.current !== null && document.activeElement === button.current;
    setLoading(false);
    setFailed(found === null);
    if (found === null) return;
    const full = found.length === PAGE;
    // The pressed button goes when there is no more to load, and after "Try again".
    focusStatus.current = focused && (before === undefined || !full);
    setEvents((shown) => [...(shown ?? []), ...found]);
    setMore(full);
    if (before !== undefined && full) setStatus(`${found.length} more events loaded.`);
    else setStatus(full ? "The newest events are shown." : "All events are shown.");
  }, []);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => {
      mounted.current = false;
    };
  }, [load]);

  useLayoutEffect(() => {
    if (!focusStatus.current) return;
    focusStatus.current = false;
    statusLine.current?.focus();
  });

  if (events === null)
    return (
      <div className={styles.record}>
        {failed && (
          <>
            <InlineMessage id="playground-record-error">
              Could not load the event record.
            </InlineMessage>
            <Button
              ref={button}
              busy={loading}
              busyLabel="Loading"
              aria-describedby="playground-record-error"
              onClick={() => void load()}
            >
              Try again
            </Button>
          </>
        )}
      </div>
    );

  if (events.length === 0)
    return (
      <EmptyState icon="doc" title="Nothing recorded yet">
        Who starts, connects and uses the playground is listed here.
      </EmptyState>
    );

  return (
    <div className={styles.record}>
      <ol className={styles.list} aria-label="Event record">
        {events.map((event) => (
          <ListItem key={event.id}>
            <span className={styles.what}>
              <Sentence event={event} /> <SessionName event={event} />
            </span>{" "}
            <time className={styles.when} dateTime={event.at}>
              {localTime(event.at, "medium")}
            </time>
          </ListItem>
        ))}
      </ol>
      {failed && (
        <InlineMessage id="playground-record-error">Could not load more events.</InlineMessage>
      )}
      {more && (
        <Button
          ref={button}
          busy={loading}
          busyLabel="Loading"
          aria-describedby={failed ? "playground-record-error" : undefined}
          onClick={() => void load(events.at(-1)?.id)}
        >
          Load more
        </Button>
      )}
      <p ref={statusLine} role="status" tabIndex={-1} className={styles.status}>
        {status}
      </p>
    </div>
  );
}
