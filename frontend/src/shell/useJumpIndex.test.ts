import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { RecentSession } from "../api/types";
import { filterJump } from "./jump";
import { useJumpIndex } from "./useJumpIndex";

const RPS: RecentSession = {
  kind: "rps",
  invite_id: "r1invite",
  title: "Rock Paper Siege",
  last_activity_at: "2026-11-04T12:00:00Z",
  stale: false,
  hosted_by_me: true,
  can_delete: true,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useJumpIndex", () => {
  it("021 AC-25 (FR-26): an rps session is listed by its name and opens its rps route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        const body = url.pathname === "/api/me/sessions" ? [RPS] : [];
        return new Response(JSON.stringify(body), { status: 200 });
      }),
    );
    const { result } = renderHook(() => useJumpIndex(true));
    await waitFor(() =>
      expect(filterJump(result.current.items, "rock paper siege")).toHaveLength(1),
    );
    expect(filterJump(result.current.items, "rock paper siege")[0]).toMatchObject({
      kind: "session",
      label: "Rock Paper Siege",
      to: "/games/rps/s/r1invite",
    });
  });
});

/** The caller's own list as the server sends it once playground sessions are in it (FR-24). */
const PLAYGROUNDS = [
  { ...RPS, kind: "playground", invite_id: "mine", title: "Docker playground" },
  {
    ...RPS,
    kind: "playground",
    invite_id: "theirs",
    title: "Docker playground",
    hosted_by_me: false,
  },
];

function stubServer(me: unknown) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const { pathname } = new URL(String(input), "http://localhost");
    if (pathname === "/api/me")
      return me === null
        ? new Response("{}", { status: 500 })
        : new Response(JSON.stringify(me), { status: 200 });
    const body = pathname === "/api/me/sessions" ? [RPS, ...PLAYGROUNDS] : [];
    return new Response(JSON.stringify(body), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return () => fn.mock.calls.map(([u]) => new URL(String(u), "http://localhost").pathname);
}

describe("useJumpIndex: the playground (023 AC-23, FR-23)", () => {
  it("offers an admin the area and their own sessions", async () => {
    stubServer({ signed_in: true, name: "Ada", roles: ["admin"] });
    const { result } = renderHook(() => useJumpIndex(true));
    await waitFor(() =>
      expect(filterJump(result.current.items, "playground")).toEqual([
        { kind: "area", id: "/playground", label: "Playground", to: "/playground" },
        {
          kind: "session",
          id: "mine",
          label: "Docker playground",
          to: "/playground/s/mine",
        },
      ]),
    );
  });

  for (const [who, me] of [
    ["a non-admin account", { signed_in: true, name: "Ed", roles: ["editor"] }],
    ["a guest or chess invitee", { signed_in: false, roles: [] }],
    ["a viewer the server cannot name", null],
  ] as const) {
    it(`offers ${who} nothing of it, and asks the server for nothing of it`, async () => {
      const paths = stubServer(me);
      const { result } = renderHook(() => useJumpIndex(true));
      await waitFor(() => expect(filterJump(result.current.items, "rock paper")).toHaveLength(1));
      await waitFor(() => expect(paths()).toContain("/api/me"));
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(filterJump(result.current.items, "playground")).toEqual([]);
      expect(result.current.items.some((i) => /playground|undefined/.test(i.to))).toBe(false);
      expect(paths().some((p) => p.startsWith("/api/playground"))).toBe(false);
    });
  }

  it("asks nothing before the bar is opened", () => {
    const paths = stubServer({ signed_in: true, name: "Ada", roles: ["admin"] });
    renderHook(() => useJumpIndex(false));
    expect(paths()).toEqual([]);
  });
});
