/**
 * The raw rejoin token a guest or chess invitee already holds for the websocket (spec 017 FR-11).
 * Chess keeps it as `chess:<invite>` and Rock Paper Siege as `rps-rejoin:<invite>` (spec 021
 * FR-24); presentations and playgrounds (spec 023 FR-22) keep `{name, rejoin_token}` as
 * `present:<invite>` and `playground:<invite>`. Coding and learning guests keep none, so they
 * get null.
 */
export function findRejoinToken(): string | null {
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      const raw = key ? localStorage.getItem(key) : null;
      if (!key || raw === null) continue;
      if ((key.startsWith("chess:") || key.startsWith("rps-rejoin:")) && raw) return raw;
      if (key.startsWith("present:") || key.startsWith("playground:")) {
        const token = tokenIn(raw);
        if (token) return token;
      }
    }
  } catch {
    // Storage blocked: no token.
  }
  return null;
}

function tokenIn(raw: string): string | null {
  try {
    const token = (JSON.parse(raw) as { rejoin_token?: unknown } | null)?.rejoin_token;
    return typeof token === "string" ? token : null;
  } catch {
    return null;
  }
}
