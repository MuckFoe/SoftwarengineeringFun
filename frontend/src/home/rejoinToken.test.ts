import { afterEach, describe, expect, it } from "vitest";
import { PlaygroundSocket, type SocketLike } from "../playground/playgroundSocket";
import { findRejoinToken } from "./rejoinToken";

afterEach(() => localStorage.clear());

describe("findRejoinToken (spec 017 FR-11, 021 FR-24)", () => {
  it("is null with nothing stored", () => {
    expect(findRejoinToken()).toBeNull();
  });

  it("returns the chess token", () => {
    localStorage.setItem("chess:inv1", "tok-chess");
    expect(findRejoinToken()).toBe("tok-chess");
  });

  it("FR-24: returns the stored token for an rps invite", () => {
    localStorage.setItem("rps-rejoin:inv2", "tok-rps");
    expect(findRejoinToken()).toBe("tok-rps");
  });

  it("skips an empty rps entry", () => {
    localStorage.setItem("rps-rejoin:inv2", "");
    expect(findRejoinToken()).toBeNull();
  });

  it("023 FR-22: finds the token a playground window stored, under its old and its new link", () => {
    const fake: SocketLike = {
      binaryType: "arraybuffer",
      onopen: null,
      onmessage: null,
      onclose: null,
      send: () => {},
      close: () => {},
    };
    const socket = new PlaygroundSocket({
      invite: "old",
      name: "Gus",
      createSocket: () => fake,
    });
    const welcome = {
      type: "welcome",
      invite_id: "new",
      you: { name: "Gus", rejoin_token: "tok-play" },
    };
    fake.onmessage?.(new MessageEvent("message", { data: JSON.stringify(welcome) }));
    socket.destroy();
    expect(localStorage.length).toBe(2);
    expect(findRejoinToken()).toBe("tok-play");
    localStorage.removeItem("playground:old");
    expect(findRejoinToken()).toBe("tok-play");
  });

  it("023: an unreadable entry does not hide another one's token", () => {
    localStorage.setItem("playground:bad", "{");
    expect(findRejoinToken()).toBeNull();
    localStorage.setItem("chess:inv1", "tok-chess");
    expect(findRejoinToken()).toBe("tok-chess");
  });

  it("023: skips a playground entry without a token", () => {
    localStorage.setItem("playground:inv", JSON.stringify({ name: "Gus" }));
    expect(findRejoinToken()).toBeNull();
  });
});
