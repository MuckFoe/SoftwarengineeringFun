// The browser view (spec 023 FR-13 to FR-15; plan "Pages and their isolation"). The page is
// untrusted: it runs in an opaque origin, and the only thing taken from it is the path it
// reports, as display text. Back, reload and path entry work on this panel's own list.
import {
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from "react";
import { Button } from "../ui/Button";
import { IconButton } from "../ui/IconButton";
import { TextField } from "../ui/TextField";
import styles from "./BrowserPanel.module.css";
import type {
  MachineStatus,
  OpenPage,
  PlaygroundParticipant,
  PublishedPort,
} from "./playgroundTypes";

const MAX_PATH = 500;
/** Back reaches this far; a page can report as many paths as it likes. */
const MAX_HISTORY = 100;
/** Milliseconds between two reports of a page that are acted on. */
const REPORT_INTERVAL = 200;

export interface BrowserPanelProps {
  /** This participant's id. */
  youId: string;
  /** Typists and admins; everyone else sees who has what open, and no page (FR-15). */
  canUse: boolean;
  connected: boolean;
  machine: MachineStatus;
  ports: PublishedPort[];
  participants: PlaygroundParticipant[];
  /** Everyone's open pages (FR-14). */
  pages: OpenPage[];
  /** This participant's own view addresses by port: added by `page_ready`, removed by `page_revoked`. */
  views: Readonly<Record<number, string>>;
  onOpen(port: number, path: string): void;
  /** The open page moved to another path. */
  onPath(port: number, path: string): void;
  onClose(port: number): void;
}

/** The picked port and this panel's list of its paths; the last one is the current one. */
interface Visit {
  port: number;
  paths: string[];
  /** What the frame was last told to load; a new number is a new frame. */
  load: { id: number; path: string };
  /** The first report after a load says where it ended up, so it replaces the loaded path. */
  settling: boolean;
  /** A view was shown since the last open request: its absence now means access ended. */
  shown: boolean;
}

/** The address everything of one view lives below, ending in `/`; null if it isn't one. */
function viewBase(viewUrl: string | undefined): string | null {
  if (viewUrl === undefined) return null;
  const url = URL.parse(viewUrl, window.location.href);
  if (!url || !/^https?:$/.test(url.protocol)) return null;
  const prefix = /^.*\/api\/playground\/view\/[A-Za-z0-9_-]+\//.exec(url.pathname)?.[0];
  return prefix ? url.origin + prefix : null;
}

const addressOf = (base: string, path: string) => base.slice(0, -1) + path;

/** A path that may be shown to others and loaded: it stays below the view. */
function isPath(path: unknown, base: string): path is string {
  if (typeof path !== "string" || !path.startsWith("/") || path.length > MAX_PATH) return false;
  if (/\p{C}/u.test(path)) return false;
  // The browser resolves `..`, `%2e%2e` and backslashes; so ask it where this leads.
  return URL.parse(addressOf(base, path))?.href.startsWith(base) ?? false;
}

/** The path in a report of view_inject.js, not yet checked. */
function reportedPath(data: unknown): unknown {
  if (typeof data !== "object" || data === null) return undefined;
  const { playground, path } = data as Record<string, unknown>;
  return playground === "path" ? path : undefined;
}

export function BrowserPanel(props: BrowserPanelProps) {
  const { youId, canUse, connected, machine, ports, participants, pages, views } = props;
  const [visit, setVisit] = useState<Visit | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const [badPath, setBadPath] = useState(false);
  const iframeRef = useRef<HTMLIFrameElement>(null);

  const available = connected && machine === "up";
  const published = visit ? ports.find((p) => p.port === visit.port) : undefined;
  const base = visit && published && canUse && available ? viewBase(views[visit.port]) : null;
  const current = visit?.paths.at(-1) ?? "/";

  useEffect(() => {
    if (base !== null) setVisit((v) => v && { ...v, shown: true });
  }, [base]);

  // Pages the server has open for this participant but this panel doesn't show, as after a
  // reload of the app: nobody would close them. A visit starts before its page is asked for, so
  // a page just requested is never among them; closing one twice does no harm.
  const latest = useRef({ port: visit?.port, onClose: props.onClose });
  latest.current = { port: visit?.port, onClose: props.onClose };
  useEffect(() => {
    if (!canUse || !available) return;
    for (const page of pages) {
      if (page.participant_id === youId && page.port !== latest.current.port)
        latest.current.onClose(page.port);
    }
  }, [pages, youId, canUse, available]);

  function reported(path: unknown) {
    if (!visit || base === null || !isPath(path, base)) return;
    if (path === current) {
      if (visit.settling) setVisit({ ...visit, settling: false });
      return;
    }
    const before = visit.settling ? visit.paths.slice(0, -1) : visit.paths;
    setVisit({ ...visit, paths: [...before, path].slice(-MAX_HISTORY), settling: false });
    props.onPath(visit.port, path);
  }

  const latestReported = useRef(reported);
  latestReported.current = reported;

  // Only the window of the frame on show is listened to, both when a report arrives and when a
  // held back one is acted on: by then the frame may be gone or another one.
  useEffect(() => {
    let last = Number.NEGATIVE_INFINITY;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let held: MessageEvent | null = null;
    const act = () => {
      timer = null;
      const event = held;
      held = null;
      if (!event || event.source !== iframeRef.current?.contentWindow) return;
      last = Date.now();
      latestReported.current(reportedPath(event.data));
    };
    const onMessage = (event: MessageEvent) => {
      const own = iframeRef.current?.contentWindow;
      if (!own || event.source !== own) return;
      held = event;
      const wait = last + REPORT_INTERVAL - Date.now();
      if (wait <= 0) {
        if (timer) clearTimeout(timer);
        act();
      } else timer ??= setTimeout(act, wait);
    };
    window.addEventListener("message", onMessage);
    return () => {
      window.removeEventListener("message", onMessage);
      if (timer) clearTimeout(timer);
    };
  }, []);

  function resetEntry() {
    setDraft(null);
    setBadPath(false);
  }

  function open(port: number, path: string) {
    resetEntry();
    if (visit && visit.port !== port) props.onClose(visit.port);
    const same = visit?.port === port ? visit : null;
    setVisit({
      port,
      paths: same?.paths ?? [path],
      load: { id: (visit?.load.id ?? 0) + 1, path },
      settling: true,
      shown: same !== null && base !== null,
    });
    props.onOpen(port, path);
  }

  function close() {
    if (!visit) return;
    resetEntry();
    setVisit(null);
    props.onClose(visit.port);
  }

  function load(paths: string[]) {
    if (!visit) return;
    resetEntry();
    const path = paths.at(-1) ?? "/";
    setVisit({ ...visit, paths, load: { id: visit.load.id + 1, path }, settling: true });
    if (path !== current) props.onPath(visit.port, path);
  }

  function enter(event: FormEvent) {
    event.preventDefault();
    if (!visit || base === null) return;
    const path = draft ?? current;
    if (!isPath(path, base)) setBadPath(true);
    else if (path === current) load(visit.paths);
    else load([...visit.paths, path].slice(-MAX_HISTORY));
  }

  let notice: ReactNode = null;
  if (!connected) notice = "This session is not connected to the playground machine.";
  else if (machine !== "up") notice = "The playground machine cannot be reached right now.";
  else if (!canUse) notice = "Only people allowed to type can open pages.";
  else if (visit && !published) notice = `Port ${visit.port} is no longer published.`;
  else if (visit && base === null)
    notice = visit.shown ? "Access to this page has ended." : `Opening port ${visit.port}…`;
  /** The session window announces these changes already. */
  const sessionState = !available || !canUse;
  const ended = Boolean(visit?.shown && published && base === null && canUse && available);

  const nameOf = (id: string) =>
    `${participants.find((p) => p.id === id)?.name ?? "Someone"}${id === youId ? " (you)" : ""}`;
  const title = published ? `Page on port ${published.port} (${published.container})` : "";

  return (
    <section className={styles.panel} aria-label="Browser">
      <div className={styles.overview}>
        {available && (
          <div className={styles.group}>
            <h2 className={styles.heading}>Published ports</h2>
            {ports.length === 0 ? (
              <p className={styles.text}>No container publishes a port yet.</p>
            ) : (
              <ul className={styles.ports} aria-label="Published ports">
                {ports.map((p) => {
                  const label = `${p.port} ${p.container}`;
                  return (
                    <li key={p.port} className={styles.port}>
                      {canUse ? (
                        <Button
                          size="xs"
                          variant={visit?.port === p.port ? "primary" : "secondary"}
                          className={styles.portButton}
                          aria-pressed={visit?.port === p.port}
                          onClick={() => open(p.port, visit?.port === p.port ? current : "/")}
                        >
                          <span className={styles.portLabel}>{label}</span>
                        </Button>
                      ) : (
                        label
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        )}

        <div className={styles.group}>
          <h2 className={styles.heading}>Open pages</h2>
          {pages.length === 0 ? (
            <p className={styles.text}>Nobody has a page open.</p>
          ) : (
            <ul className={styles.pages} aria-label="Open pages">
              {pages.map((page) => (
                <li key={`${page.participant_id}:${page.port}`}>
                  {nameOf(page.participant_id)}: port {page.port} <bdi>{page.path}</bdi>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      {notice !== null && (
        <div className={styles.notice} role={sessionState ? undefined : "status"}>
          <p className={styles.text}>{notice}</p>
          {ended && visit && (
            <Button size="xs" onClick={() => open(visit.port, current)}>
              Open again
            </Button>
          )}
        </div>
      )}

      {visit && base !== null && (
        <>
          <form className={styles.bar} onSubmit={enter}>
            <IconButton
              icon="chevronLeft"
              label="Back"
              disabled={visit.paths.length < 2}
              onClick={() => load(visit.paths.slice(0, -1))}
            />
            <Button size="xs" variant="tertiary" onClick={() => load(visit.paths)}>
              Reload
            </Button>
            <div className={styles.path}>
              <TextField
                label="Path"
                value={draft ?? current}
                monospace
                error={
                  badPath
                    ? `Enter a path that starts with / and has at most ${MAX_PATH} characters`
                    : undefined
                }
                onChange={setDraft}
              />
            </div>
            <Button size="xs" type="submit">
              Go
            </Button>
            <Button size="xs" variant="tertiary" onClick={close}>
              Close page
            </Button>
          </form>
          {/* As the presentation frame: one stop with its own focus ring, Enter goes inside. */}
          {/* biome-ignore lint/a11y/useSemanticElements: a focus stop around a sandboxed iframe */}
          <div
            className={styles.frame}
            role="button"
            aria-label={`${title}, press Enter to interact`}
            tabIndex={0}
            onKeyDown={(e: KeyboardEvent) => {
              if (e.key !== "Enter" || e.target !== e.currentTarget) return;
              e.preventDefault();
              iframeRef.current?.focus();
            }}
          >
            <iframe
              key={`${base} ${visit.load.id}`}
              ref={iframeRef}
              tabIndex={-1}
              className={styles.iframe}
              src={addressOf(base, visit.load.path)}
              title={title}
              sandbox="allow-scripts allow-forms"
              referrerPolicy="no-referrer"
            />
          </div>
        </>
      )}
    </section>
  );
}
