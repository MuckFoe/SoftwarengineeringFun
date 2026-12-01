/// <reference types="node" />
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const paneCss = readFileSync(path.resolve(import.meta.dirname, "ChatPane.module.css"), "utf8");

const rule = (name: string) =>
  paneCss.match(new RegExp(`(?:^|\\n)\\.${name} \\{([^}]*)\\}`))?.[1] ?? "";

describe("the chat window is flat and inset (constitution-ui B)", () => {
  it("insets messages and composer, so nothing is cut at the panel's edges", () => {
    expect(rule("list")).toMatch(/padding: var\(--space-12\)/);
    expect(rule("compose")).toMatch(/padding: var\(--space-8\) var\(--space-12\)/);
  });

  it("rounds and clips neither the pane nor its composer band", () => {
    expect(rule("pane")).toContain("flex");
    expect(rule("pane")).not.toMatch(/border-radius|overflow/);
    expect(rule("compose")).not.toMatch(/border-radius|overflow/);
  });
});
