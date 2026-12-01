import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { RequireRole } from "../auth/RequireRole";
import { AppHeader } from "../ui/AppHeader";
import { AreaTitle } from "../ui/AreaTitle";
import { Banner } from "../ui/Banner";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { InlineMessage } from "../ui/InlineMessage";
import { LiveBadge } from "../ui/LiveBadge";
import { Tabs } from "../ui/Tabs";
import { Window } from "../ui/Window";
import { EventRecord } from "./EventRecord";
import styles from "./PlaygroundWindow.module.css";
import {
  createSession,
  getStatus,
  isPlaygroundError,
  listSessions,
  type PlaygroundResult,
} from "./playgroundApi";
import { localTime } from "./playgroundTime";
import type { PlaygroundSessionSummary, PlaygroundStatus } from "./playgroundTypes";

/** The machine comes and goes on its own (FR-20), so what the page says about it is re-read. */
const REFRESH_MS = 10_000;

const TABS = [
  { id: "sessions", label: "Sessions" },
  { id: "record", label: "Event record" },
] as const;

/** A failed request (refused or no network) as null. */
async function orNull<T>(request: Promise<PlaygroundResult<T>>): Promise<T | null> {
  try {
    const found = await request;
    return isPlaygroundError(found) ? null : found;
  } catch {
    return null;
  }
}

/** `undefined` while loading, `null` when it could not be read. */
type Loaded<T> = T | null | undefined;

/** The link to the machine is wanted only while a session owns it: without one, down is normal. */
function machineNotice(status: PlaygroundStatus | null): {
  tone: "info" | "warning";
  text: string;
} {
  if (!status) return { tone: "warning", text: "Could not check the playground machine." };
  const { configured, machine, owner } = status;
  if (!configured)
    return {
      tone: "warning",
      text: "The playground machine is not configured. Sessions open, but none can connect to it.",
    };
  if (!owner) return { tone: "info", text: "No session is connected to the playground machine." };
  if (machine === "down")
    return {
      tone: "warning",
      text: "The playground machine cannot be reached right now. Trying again.",
    };
  if (machine === "connecting")
    return { tone: "info", text: "Connecting to the playground machine…" };
  const title = owner.kind === "presentation" ? `${owner.title} (presentation)` : owner.title;
  const name = owner.host_name ? `${title}, hosted by ${owner.host_name},` : title;
  return { tone: "info", text: `${name} is connected to the playground machine.` };
}

const people = (n: number) => `${n} ${n === 1 ? "person" : "people"}`;

const linkName = (s: PlaygroundSessionSummary) =>
  [
    s.title,
    `hosted by ${s.host_name}`,
    ...(s.live ? ["Live", people(s.participants)] : ["idle"]),
    ...(s.connected ? ["connected to the machine"] : []),
    ...(s.stale ? ["stale"] : []),
    `last active ${localTime(s.last_active_at)}`,
  ].join(", ");

/**
 * The playground area (spec 023 FR-1, FR-20, FR-23), for admins only: start a session, every
 * session with its state, what is known about the machine, and the event record (FR-21). Nothing is requested before the
 * viewer is known to be an admin.
 */
export function PlaygroundWindow() {
  return (
    // biome-ignore lint/a11y/useValidAriaRole: `role` is RequireRole's prop, not an ARIA role
    <RequireRole role="admin">
      <PlaygroundArea />
    </RequireRole>
  );
}

function PlaygroundArea() {
  const navigate = useNavigate();
  const [status, setStatus] = useState<Loaded<PlaygroundStatus>>();
  const [sessions, setSessions] = useState<Loaded<PlaygroundSessionSummary[]>>();
  const [tab, setTab] = useState<string>("sessions");
  const [starting, setStarting] = useState(false);
  const [startFailed, setStartFailed] = useState(false);
  const startPending = useRef(false);

  useEffect(() => {
    let current = true;
    function load() {
      void orNull(getStatus()).then((found) => {
        if (current) setStatus(found);
      });
      void orNull(listSessions()).then((found) => {
        if (current) setSessions(found);
      });
    }
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => {
      current = false;
      clearInterval(timer);
    };
  }, []);

  async function start() {
    if (startPending.current) return;
    startPending.current = true;
    setStarting(true);
    setStartFailed(false);
    const started = await orNull(createSession());
    startPending.current = false;
    setStarting(false);
    if (started) navigate(`/playground/s/${encodeURIComponent(started.invite_id)}`);
    else setStartFailed(true);
  }

  const notice = status === undefined ? null : machineNotice(status);

  return (
    <Window
      toolbar={
        <AppHeader label="Playground">
          <AreaTitle title="Playground" />
        </AppHeader>
      }
      banner={notice && <Banner tone={notice.tone}>{notice.text}</Banner>}
    >
      <div className={styles.content}>
        <div className={styles.start}>
          <Button
            variant="primary"
            size="md"
            icon="plus"
            busy={starting}
            busyLabel="Starting"
            aria-describedby={startFailed ? "playground-start-error" : undefined}
            onClick={() => void start()}
          >
            Start session
          </Button>
          {startFailed && (
            <InlineMessage id="playground-start-error">Could not start a session.</InlineMessage>
          )}
        </div>
        <Tabs tabs={TABS} value={tab} onChange={setTab} label="Playground" />
        {tab === "record" ? (
          <div role="tabpanel" aria-label="Event record">
            <EventRecord />
          </div>
        ) : (
          <div role="tabpanel" aria-label="Sessions">
            {sessions === null && (
              <InlineMessage id="playground-list-error">
                Could not load playground sessions.
              </InlineMessage>
            )}
            {sessions?.length === 0 && (
              <EmptyState icon="people" title="No playground sessions yet">
                Start one and share its link to work with Docker together.
              </EmptyState>
            )}
            {sessions && sessions.length > 0 && <SessionTable sessions={sessions} />}
          </div>
        )}
      </div>
    </Window>
  );
}

function SessionTable({ sessions }: { sessions: PlaygroundSessionSummary[] }) {
  return (
    <table className={styles.table} aria-label="Playground sessions">
      <thead>
        <tr>
          <th scope="col">Session</th>
          <th scope="col">Host</th>
          <th scope="col">Last activity</th>
          <th scope="col">State</th>
        </tr>
      </thead>
      <tbody>
        {sessions.map((s) => (
          <tr key={s.invite_id} className="anim-row-in">
            <th scope="row" className={styles.titleCell}>
              <Link
                className={styles.link}
                to={`/playground/s/${encodeURIComponent(s.invite_id)}`}
                aria-label={linkName(s)}
              >
                {s.title}
              </Link>
            </th>
            <td className={styles.host}>{s.host_name}</td>
            <td className={styles.active}>
              <time dateTime={s.last_active_at}>{localTime(s.last_active_at)}</time>
            </td>
            <td>
              <div className={styles.state}>
                {s.live ? (
                  <>
                    <LiveBadge />
                    <span>{people(s.participants)}</span>
                  </>
                ) : (
                  <span>Idle</span>
                )}
                {s.connected && <span className={styles.tag}>Connected</span>}
                {s.stale && <span className={styles.tag}>Stale</span>}
              </div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
