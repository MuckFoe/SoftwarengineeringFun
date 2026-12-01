import { useEffect, useMemo, useState } from "react";
import { getMe, getMySessions, searchProblems } from "../api/client";
import type { ProblemSummary, RecentSession } from "../api/types";
import { AREAS } from "../components/AreaNav";
import type { JumpItem } from "./jump";

type Kind = RecentSession["kind"] | "playground";
type Session = Omit<RecentSession, "kind"> & { kind: Kind };

const SESSION_ROUTE: Record<Kind, string> = {
  coding: "/s/",
  learning: "/learn/s/",
  presentation: "/present/s/",
  chess: "/games/chess/s/",
  rps: "/games/rps/s/",
  playground: "/playground/s/",
};

const PLAYGROUND: JumpItem = {
  kind: "area",
  id: "/playground",
  label: "Playground",
  to: "/playground",
};

/**
 * Everything the jump bar can open, from lists the app already fetches (FR-15): the static areas,
 * the recent sessions and the problems. The two lists load once, the first time `open` is true,
 * through the same requests the Problems and Profile screens make. No search endpoint.
 * The playground area and the viewer's own playground sessions are for admins only (023 FR-23).
 */
export function useJumpIndex(open: boolean): { items: JumpItem[] } {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [problems, setProblems] = useState<ProblemSummary[]>([]);
  const [admin, setAdmin] = useState(false);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    if (!open || loaded) return;
    setLoaded(true);
    getMe().then(
      (me) => setAdmin(me.signed_in && me.roles.includes("admin")),
      () => {},
    );
    getMySessions().then(setSessions, () => {});
    searchProblems("").then(setProblems, () => {});
  }, [open, loaded]);

  const items = useMemo<JumpItem[]>(
    () => [
      ...AREAS.map((a) => ({ kind: "area" as const, id: a.to, label: a.title, to: a.to })),
      ...(admin ? [PLAYGROUND] : []),
      ...sessions
        .filter((s) => s.kind !== "playground" || (admin && s.hosted_by_me))
        .map((s) => ({
          kind: "session" as const,
          id: s.invite_id,
          label: s.title,
          to: `${SESSION_ROUTE[s.kind]}${s.invite_id}`,
        })),
      ...problems.map((p) => ({ kind: "problem" as const, id: p.id, label: p.title, to: "/" })),
    ],
    [admin, sessions, problems],
  );
  return { items };
}
