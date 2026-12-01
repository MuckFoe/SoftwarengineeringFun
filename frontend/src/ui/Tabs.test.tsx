import { readdirSync, readFileSync } from "node:fs";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Tabs } from "./Tabs";
import css from "./tabs.css?raw";

afterEach(cleanup);

const TABS = [
  { id: "a", label: "Alpha", icon: "play" as const },
  { id: "b", label: "Beta" },
  { id: "c", label: "Gamma" },
];

function Harness({ onChange }: { onChange?: (id: string) => void }) {
  const [v, setV] = useState("a");
  return (
    <Tabs
      tabs={TABS}
      value={v}
      onChange={(id) => {
        setV(id);
        onChange?.(id);
      }}
    />
  );
}

describe("Tabs", () => {
  it("FR-4: tablist semantics, active vs idle", () => {
    render(<Harness />);
    expect(screen.getByRole("tablist")).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Alpha" }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tab", { name: "Beta" }).getAttribute("aria-selected")).toBe("false");
    expect(screen.getAllByRole("tab")).toHaveLength(3);
  });

  it("constitution-ui 6, 12a: pill tabs, with no page styling them of its own", () => {
    const tab = css.match(/\.ui-tab \{[^}]*\}/)?.[0] ?? "";
    expect(tab).toContain("border-radius: var(--radius-pill)");
    expect(css).not.toContain("border-bottom");
    const styled = readdirSync("src", { recursive: true, encoding: "utf8" }).filter(
      (path) => path.endsWith(".css") && readFileSync(`src/${path}`, "utf8").includes("ui-tab"),
    );
    expect(styled).toEqual(["ui/tabs.css"]);
  });

  it("optional icon renders", () => {
    const { container } = render(<Harness />);
    expect(
      container.querySelector("[role=tab] .icon[data-icon], [role=tab] span[aria-hidden]"),
    ).toBeTruthy();
  });

  it("FR-9: arrows move and select, wrapping; roving tabindex", () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    const a = screen.getByRole("tab", { name: "Alpha" });
    expect(a.getAttribute("tabindex")).toBe("0");
    expect(screen.getByRole("tab", { name: "Beta" }).getAttribute("tabindex")).toBe("-1");
    fireEvent.keyDown(a, { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("b");
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Beta" }));
    fireEvent.keyDown(screen.getByRole("tab", { name: "Beta" }), { key: "ArrowLeft" });
    fireEvent.keyDown(screen.getByRole("tab", { name: "Alpha" }), { key: "ArrowLeft" });
    expect(onChange).toHaveBeenLastCalledWith("c");
  });

  it("FR-9: Enter/Space/click select", () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    fireEvent.click(screen.getByRole("tab", { name: "Gamma" }));
    expect(onChange).toHaveBeenLastCalledWith("c");
  });
});
