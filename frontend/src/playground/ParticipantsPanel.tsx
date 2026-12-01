import { useEffect, useRef, useState } from "react";
import { Button } from "../ui/Button";
import { Dialog } from "../ui/Dialog";
import { SignedInMark } from "../ui/Icon";
import styles from "./ParticipantsPanel.module.css";
import type { AdminRequest, PlaygroundParticipant, Role, RoleMessage } from "./playgroundTypes";

interface Props {
  participants: PlaygroundParticipant[];
  youId: string;
  /** The latest `role` message, or null; a new object is a new change. */
  roleChange: RoleMessage | null;
  send(request: AdminRequest): void;
  /** Puts text in the session window's one polite live region. Called once per change. */
  announce(text: string): void;
}

interface Asking {
  kind: "allow" | "remove";
  id: string;
}

const ROLE_LABEL: Record<Role, string> = {
  admin: "Admin",
  typist: "Can type",
  watcher: "Watching",
};

const LAPSE_TEXT =
  "No admin has been here for 10 minutes, so only admins can type now. An admin has to allow typing again.";

const PALETTE_SIZE = 6;

function changeText(change: RoleMessage, participants: PlaygroundParticipant[], youId: string) {
  if (change.reason === "lapsed") return LAPSE_TEXT;
  const name =
    change.participant_id === youId
      ? "You"
      : (participants.find((p) => p.id === change.participant_id)?.name ?? "A participant");
  return change.reason === "allowed" ? `${name} can now type.` : `${name} can no longer type.`;
}

/**
 * Who is here and who may use the machine; an admin allows, withdraws and removes (FR-3, FR-4).
 * The server decides what each request does; this only hides what it would refuse. Keep it
 * mounted while its panel is collapsed, so that role changes are still announced.
 */
export function ParticipantsPanel({ participants, youId, roleChange, send, announce }: Props) {
  const [asking, setAsking] = useState<Asking | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const removedId = useRef<string | null>(null);
  const announced = useRef(roleChange);

  useEffect(() => {
    const previous = announced.current;
    if (roleChange === previous) return;
    announced.current = roleChange;
    if (roleChange === null) return;
    // Everyone lapses together: one message each from the server, one announcement here.
    if (roleChange.reason === "lapsed" && previous?.reason === "lapsed") return;
    announce(changeText(roleChange, participants, youId));
  }, [roleChange, participants, youId, announce]);

  // The button that had the focus goes with the removed row.
  useEffect(() => {
    if (removedId.current === null) return;
    if (participants.some((p) => p.id === removedId.current)) return;
    removedId.current = null;
    if (document.activeElement === document.body) list.current?.focus();
  }, [participants]);

  const isAdmin = participants.find((p) => p.id === youId)?.role === "admin";
  const target = participants.find((p) => p.id === asking?.id);
  const stillApplies =
    isAdmin && target !== undefined && (asking?.kind === "remove" || target.role === "watcher");
  // A question overtaken by events is dropped, not kept for when they turn back.
  if (asking && !stillApplies) setAsking(null);

  const close = () => setAsking(null);

  function confirm() {
    if (!asking) return;
    if (asking.kind === "remove") removedId.current = asking.id;
    send({ type: asking.kind, participant_id: asking.id });
    close();
  }

  return (
    <div className={styles.panel}>
      {roleChange?.reason === "lapsed" && <p className={styles.note}>{LAPSE_TEXT}</p>}
      <ul ref={list} tabIndex={-1} aria-label="Participants" className={styles.list}>
        {participants.map((p) => (
          <li key={p.id} className={styles.row}>
            <span
              data-v2-exempt
              aria-hidden="true"
              className={styles.dot}
              style={{ background: `var(--presence-${(p.color % PALETTE_SIZE) + 1})` }}
            />
            <span className={styles.name}>
              {p.name}
              {p.signed_in && <SignedInMark />}
              {p.id === youId && <span className={styles.role}> (you)</span>}
            </span>
            <span className={styles.role}>{ROLE_LABEL[p.role]}</span>
            {isAdmin && p.id !== youId && (
              <span className={styles.actions}>
                {p.role !== "admin" && (
                  // One button for both, so the focus survives the change it causes.
                  <Button
                    size="xs"
                    variant="secondary"
                    label={
                      p.role === "typist"
                        ? `Withdraw typing from ${p.name}`
                        : `Allow typing for ${p.name}`
                    }
                    onClick={() =>
                      p.role === "typist"
                        ? send({ type: "withdraw", participant_id: p.id })
                        : setAsking({ kind: "allow", id: p.id })
                    }
                  >
                    {p.role === "typist" ? "Withdraw" : "Allow typing"}
                  </Button>
                )}
                <Button
                  size="xs"
                  variant="danger"
                  label={`Remove ${p.name}`}
                  onClick={() => setAsking({ kind: "remove", id: p.id })}
                >
                  Remove
                </Button>
              </span>
            )}
          </li>
        ))}
      </ul>
      {/* No default action: giving control takes choosing the button. */}
      <Dialog
        open={asking !== null && stillApplies}
        onClose={close}
        title={
          asking?.kind === "remove"
            ? `Remove ${target?.name ?? ""}?`
            : `Allow ${target?.name ?? ""} to type?`
        }
        footer={
          <>
            <Button onClick={close}>Cancel</Button>
            {asking?.kind === "remove" ? (
              <Button variant="danger" onClick={confirm}>
                Remove
              </Button>
            ) : (
              <Button variant="primary" onClick={confirm}>
                Allow typing
              </Button>
            )}
          </>
        }
      >
        {asking?.kind === "remove" ? (
          <p className={styles.text}>
            {target?.name} leaves the session at once. The invite link still works: whoever has it
            can rejoin, as a watcher unless they are an admin.
          </p>
        ) : (
          <p className={styles.text}>
            This gives {target?.name} full control of the playground machine and, through it, access
            to the home network it is on. Allow only people you trust with both.
          </p>
        )}
      </Dialog>
    </div>
  );
}
