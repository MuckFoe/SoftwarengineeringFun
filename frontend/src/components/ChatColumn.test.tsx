/// <reference types="vite/client" />
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatColumn, type ChatColumnTop, useChatDock } from "./ChatColumn";

const sources = import.meta.glob("../**/*.tsx", {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

function Page({ top }: { top?: ChatColumnTop }) {
  const dock = useChatDock();
  return (
    <ChatColumn
      chat={{ messages: [], readOnly: false, send: vi.fn(async () => "ok" as const) }}
      {...dock}
      top={top}
    />
  );
}

beforeEach(() => localStorage.clear());
afterEach(cleanup);

describe("ChatColumn, the one chat window (constitution-ui B)", () => {
  it("is the only place that mounts a ChatPane, and every session page uses it", () => {
    const mounts = Object.entries(sources)
      .filter(([path, code]) => !path.includes(".test.") && code.includes("<ChatPane"))
      .map(([path]) => path);
    expect(mounts).toEqual(["./ChatColumn.tsx"]);
    for (const page of [
      "./SessionInspector.tsx",
      "../games/chess/ChessSessionWindow.tsx",
      "../games/rps/RpsSessionWindow.tsx",
      "../learn/LearningSessionWindow.tsx",
      "../present/PresentSessionWindow.tsx",
      "../playground/PlaygroundSessionWindow.tsx",
    ]) {
      expect(sources[page], page).toContain("<ChatColumn");
    }
  });

  it("shows the chat alone under its bar, with a pin and a divider", () => {
    render(<Page />);
    const column = screen.getByRole("complementary", { name: "Inspector" });
    expect(within(column).getByRole("heading", { name: "Chat" })).toBeTruthy();
    expect(within(column).getByRole("region", { name: "Chat" })).toBeTruthy();
    expect(within(column).getByRole("button", { name: "Unpin chat" })).toBeTruthy();
    expect(within(column).getByRole("separator", { name: "Resize inspector" })).toBeTruthy();
  });

  it("puts another panel above the chat in the same column", () => {
    const top: ChatColumnTop = {
      title: "Participants",
      icon: "people",
      minHeight: 64,
      pinned: true,
      onPinnedChange: () => {},
      children: <p>Ada</p>,
    };
    render(<Page top={top} />);
    const column = screen.getByRole("complementary", { name: "Inspector" });
    const names = within(column)
      .getAllByRole("heading")
      .map((h) => h.textContent);
    expect(names).toEqual(["Participants", "Chat"]);
    expect(screen.getByRole("separator", { name: "Resize participants and chat" })).toBeTruthy();
  });

  it("remembers pin and width for every page", () => {
    const first = render(<Page />);
    fireEvent.keyDown(screen.getByRole("separator", { name: "Resize inspector" }), {
      key: "ArrowLeft",
    });
    fireEvent.click(screen.getByRole("button", { name: "Unpin chat" }));
    first.unmount();

    render(<Page />);
    expect(screen.getByRole("button", { name: "Chat" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    fireEvent.click(screen.getByRole("button", { name: "Pin chat" }));
    expect(
      screen.getByRole("separator", { name: "Resize inspector" }).getAttribute("aria-valuenow"),
    ).toBe("336");
  });
});
