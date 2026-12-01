// What an admin does to the session and the machine, and a typist to the samples (spec 023 FR-4,
// FR-6, FR-17 to FR-19). The server decides; this only hides what it would refuse.
import { type ReactNode, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Button } from "../ui/Button";
import { Dialog } from "../ui/Dialog";
import { HeaderButton } from "../ui/HeaderButton";
import styles from "./MachineControls.module.css";
import {
  connect,
  deleteSession,
  disconnect,
  isPlaygroundError,
  type PlaygroundResult,
  replaceInvite,
  resetPlayground,
  restoreSamples,
} from "./playgroundApi";
import { isAdmin, isTypist, type PlaygroundState } from "./playgroundState";
import { localTime } from "./playgroundTime";
import type { MachineOwner, PlaygroundError, ResetResult } from "./playgroundTypes";

export interface Notice {
  tone: "info" | "warning";
  text: string;
  /** Announced already by what it came with. */
  silent?: boolean;
}

interface Props {
  state: PlaygroundState;
  /** The link and token in use; read at each request, as the link can be replaced. */
  session: { readonly invite: string; readonly rejoinToken: string | null };
  /** Shows an outcome in the window, and announces it; null takes the last one away. */
  onNotice(notice: Notice | null): void;
}

/** What is asked before it is done; the rest acts at once. */
type Question = "invite" | "restore" | "reset" | "delete";
type Action = Question | "connect" | "disconnect";

type Open =
  | { kind: Question | "manage" }
  /** Connecting was refused: `owner` has the machine (FR-6). */
  | { kind: "busy"; owner: MachineOwner | null };

interface QuestionText {
  /** The question's button, and the one that answers it. */
  label: string;
  title: string;
  /** In the list of what can be managed. */
  summary: string;
  text: string;
  variant: "primary" | "danger";
  needsMachine?: boolean;
}

const QUESTIONS: Record<Question, QuestionText> = {
  invite: {
    label: "New invite link",
    title: "Replace the invite link?",
    summary: "Replaces the link. The old one lets nobody new in.",
    text: "The old link lets nobody new in. Everyone who is in the session stays. It can't be undone.",
    variant: "primary",
  },
  restore: {
    label: "Restore samples",
    title: "Restore the sample projects?",
    summary: "Returns ~/samples to its original state.",
    text: "All changes in ~/samples are lost, for everyone. A terminal that is in there is left in a removed folder: run cd ~/samples in it afterwards.",
    variant: "danger",
    needsMachine: true,
  },
  reset: {
    label: "Reset playground",
    title: "Reset the playground?",
    summary: "Removes everything in Docker on the machine.",
    text: "This removes every container, image, volume, network and build cache in Docker on the playground machine, not only this session's. All terminals and browser views close, and the sample projects are restored, so changes in ~/samples are lost. It can't be undone.",
    variant: "danger",
    needsMachine: true,
  },
  delete: {
    label: "Delete session",
    title: "Delete this session?",
    summary: "Deletes the session and its chat.",
    text: "This deletes the session for everyone and closes its terminals and browser views. What runs in containers keeps running. It can't be undone.",
    variant: "danger",
  },
};

const ORDER: readonly Question[] = ["invite", "restore", "reset", "delete"];

/** Completes "Could not …". */
const DOING: Record<Action, string> = {
  invite: "replace the invite link",
  restore: "restore the sample projects",
  reset: "reset the playground",
  delete: "delete the session",
  connect: "connect to the playground machine",
  disconnect: "disconnect from the playground machine",
};

const NO_MACHINE = "The playground machine is not connected.";

function failureText(action: Action, error: PlaygroundError["error"]): string {
  switch (error) {
    case "not_connected":
      return NO_MACHINE;
    case "not_configured":
      return "The playground machine is not configured, so no session can connect to it.";
    case "session_stale":
      return "This session has gone stale.";
    case "forbidden":
    case "unauthorized":
      return "That was refused: you are not allowed to do it.";
    case "session_deleted":
    case "not_found":
      return "This session does not exist any more.";
    default:
      return `Could not ${DOING[action]}. Try again.`;
  }
}

function ownerText(owner: MachineOwner | null): string {
  if (!owner) return "Another session";
  const kind = owner.kind === "presentation" ? "presentation" : "playground session";
  const details = [
    ...(owner.host_name ? [`hosted by ${owner.host_name}`] : []),
    ...(owner.last_active_at ? [`last active ${localTime(owner.last_active_at)}`] : []),
  ];
  const name = `The ${kind} “${owner.title}”`;
  return details.length > 0 ? `${name}, ${details.join(", ")},` : name;
}

function resetNotice({ left }: ResetResult): Notice {
  const remains = (["container", "image", "volume", "network"] as const)
    .map((thing) => ({ thing, n: left[`${thing}s`] }))
    .filter(({ n }) => n > 0)
    .map(({ thing, n }) => `${n} ${thing}${n === 1 ? "" : "s"}`);
  return remains.length === 0
    ? { tone: "info", text: "The playground was reset." }
    : {
        tone: "warning",
        text: `The playground was reset, but these could not be removed: ${remains.join(", ")}.`,
      };
}

export function MachineControls({ state, session, onNotice }: Props) {
  const [open, setOpen] = useState<Open | null>(null);
  const [resetting, setResetting] = useState(false);
  const pending = useRef(new Set<Action>());
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const admin = isAdmin(state);
  const allowed = admin || (isTypist(state) && open?.kind === "restore");
  // A question overtaken by events is dropped, not kept for when they turn back.
  if (open && (!allowed || (open.kind === "busy" && state.connected))) setOpen(null);

  const close = () => setOpen(null);

  /** One request of a kind at a time; every other outcome than `done`'s is told here. */
  async function run<T>(
    action: Action,
    request: () => Promise<PlaygroundResult<T>>,
    done: (result: T) => void,
    started: Notice | null = null,
  ) {
    if (pending.current.has(action)) return;
    if (!state.online) {
      // The server would refuse: whoever is not in the session may do none of this.
      onNotice({
        tone: "warning",
        text: `Could not ${DOING[action]}: the connection to the session is down.`,
      });
      return;
    }
    pending.current.add(action);
    onNotice(started);
    const result = await request().catch(() => null);
    pending.current.delete(action);
    if (!mounted.current) return;
    if (result === null) {
      onNotice({
        tone: "warning",
        text: `The server gave no answer, so it may or may not have managed to ${DOING[action]}.`,
      });
    } else if (!isPlaygroundError(result)) done(result);
    else if (result.error === "machine_busy") setOpen({ kind: "busy", owner: result.owner });
    else onNotice({ tone: "warning", text: failureText(action, result.error) });
  }

  // The machine's new state comes over the socket and is shown there.
  const clear = () => onNotice(null);

  const requestConnect = (takeOver: boolean) =>
    run("connect", () => connect(session.invite, takeOver), clear);

  function answer(question: Question) {
    close();
    switch (question) {
      case "invite":
        // The window follows the socket's `invite_replaced`, as everyone's does.
        return run(
          "invite",
          () => replaceInvite(session.invite),
          () =>
            onNotice({
              tone: "info",
              text: "The invite link was replaced. “Copy invite link” copies the new link.",
              silent: true,
            }),
        );
      case "restore":
        return run(
          "restore",
          () => restoreSamples(session.invite, session.rejoinToken),
          () => onNotice({ tone: "info", text: "The samples were restored." }),
        );
      case "reset":
        setResetting(true);
        return run(
          "reset",
          () => resetPlayground(session.invite),
          (result) => onNotice(resetNotice(result)),
          { tone: "info", text: "Resetting the playground…" },
        ).finally(() => setResetting(false));
      case "delete":
        // The socket closes as deleted, which ends this window.
        return run("delete", () => deleteSession(session.invite), clear);
    }
  }

  function dialog(): ReactNode {
    if (open === null || !allowed) return null;
    if (open.kind === "manage") {
      return (
        <Dialog
          key="manage"
          open
          onClose={close}
          title="Manage session"
          footer={<Button onClick={close}>Cancel</Button>}
        >
          <ul className={styles.actions}>
            {ORDER.map((question) => (
              <li key={question} className={styles.action}>
                <p className={styles.text}>{QUESTIONS[question].summary}</p>
                <Button
                  variant={QUESTIONS[question].variant === "danger" ? "danger" : "secondary"}
                  onClick={() => setOpen({ kind: question })}
                >
                  {QUESTIONS[question].label}
                </Button>
              </li>
            ))}
          </ul>
        </Dialog>
      );
    }
    if (open.kind === "busy") {
      return (
        <Dialog
          key="busy"
          open
          onClose={close}
          title="The playground machine is in use"
          footer={
            <>
              <Button onClick={close}>Cancel</Button>
              <Button
                variant="danger"
                onClick={() => {
                  close();
                  void requestConnect(true);
                }}
              >
                Disconnect it and connect
              </Button>
            </>
          }
        >
          <p className={styles.text}>
            {ownerText(open.owner)} is connected to it, and only one session can be. If you
            disconnect it, all its terminals and browser views are closed at once. What runs in
            containers keeps running.
          </p>
        </Dialog>
      );
    }
    const { kind } = open;
    const { title, text, label, variant, needsMachine } = QUESTIONS[kind];
    const noMachine = needsMachine && !(state.connected && state.machine === "up");
    return (
      // No default action: what can't be undone takes choosing the button.
      <Dialog
        key={kind}
        open
        onClose={close}
        title={title}
        footer={
          <>
            <Button onClick={close}>Cancel</Button>
            <Button
              variant={variant}
              disabled={noMachine || (kind === "reset" && resetting)}
              onClick={() => void answer(kind)}
            >
              {label}
            </Button>
          </>
        }
      >
        <p className={styles.text}>{text}</p>
        {noMachine && <p className={styles.text}>{NO_MACHINE}</p>}
        {kind === "reset" && resetting && (
          <p className={styles.text}>A reset is running already.</p>
        )}
      </Dialog>
    );
  }

  if (!isTypist(state)) return null;
  return (
    <>
      {admin ? (
        <>
          {/* One button for both, so the focus survives the change it causes. */}
          <HeaderButton
            onClick={() =>
              void (state.connected
                ? run("disconnect", () => disconnect(session.invite), clear)
                : requestConnect(false))
            }
          >
            {state.connected ? "Disconnect" : "Connect"}
          </HeaderButton>
          <HeaderButton onClick={() => setOpen({ kind: "manage" })}>Manage</HeaderButton>
        </>
      ) : (
        <HeaderButton onClick={() => setOpen({ kind: "restore" })}>Restore samples</HeaderButton>
      )}
      {/* Outside the toolbar, whose arrow-key stop would take in the dialog's buttons. */}
      {createPortal(dialog(), document.body)}
    </>
  );
}
