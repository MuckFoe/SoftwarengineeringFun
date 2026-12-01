import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { type ComponentProps, StrictMode, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ParticipantsPanel } from "./ParticipantsPanel";
import type { PlaygroundParticipant, Role, RoleMessage } from "./playgroundTypes";

afterEach(cleanup);

const person = (
  id: string,
  name: string,
  role: Role,
  signed_in = role === "admin",
): PlaygroundParticipant => ({ id, name, color: 0, signed_in, role });

const ADA = person("a", "Ada", "admin");
const ANN = person("b", "Ann", "admin");
const GUS = person("c", "Gus", "watcher");
const TIM = person("d", "Tim", "typist");
const ALL = [ADA, ANN, GUS, TIM];

const change = (participant_id: string, reason: RoleMessage["reason"]): RoleMessage => ({
  type: "role",
  participant_id,
  role: reason === "allowed" ? "typist" : "watcher",
  reason,
});

type Props = ComponentProps<typeof ParticipantsPanel>;

function setup(props: Partial<Props> = {}) {
  const send = vi.fn();
  const announce = vi.fn();
  const base: Props = {
    participants: ALL,
    youId: "a",
    roleChange: null,
    send,
    announce,
    ...props,
  };
  const view = render(<ParticipantsPanel {...base} />);
  const update = (next: Partial<Props>) => view.rerender(<ParticipantsPanel {...base} {...next} />);
  return { send, announce, update };
}

const row = (name: string) => {
  const found = within(screen.getByRole("list", { name: "Participants" }))
    .getAllByRole("listitem")
    .find((li) => li.textContent?.includes(name));
  if (!found) throw new Error(`no row for ${name}`);
  return found;
};
const button = (name: string) => screen.getByRole("button", { name });
const dialog = () => screen.getByRole("dialog");

describe("allowing typing (FR-3, AC-3)", () => {
  it("warns of full control of the machine and access to the home network before sending", () => {
    const { send } = setup();
    fireEvent.click(button("Allow typing for Gus"));
    expect(dialog().textContent).toMatch(/Gus/);
    expect(dialog().textContent).toMatch(/full control of the playground machine/i);
    expect(dialog().textContent).toMatch(/access to the home network/i);
    expect(send).not.toHaveBeenCalled();
  });

  it("confirm sends one allow and closes", () => {
    const { send } = setup();
    fireEvent.click(button("Allow typing for Gus"));
    fireEvent.click(within(dialog()).getByRole("button", { name: "Allow typing" }));
    expect(send.mock.calls).toEqual([[{ type: "allow", participant_id: "c" }]]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each(["Cancel", "Close"])("%s sends nothing and returns focus to the control", (name) => {
    const { send } = setup();
    button("Allow typing for Gus").focus();
    fireEvent.click(button("Allow typing for Gus"));
    fireEvent.click(within(dialog()).getByRole("button", { name }));
    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(button("Allow typing for Gus"));
  });

  it("Escape sends nothing; a submit without choosing the button sends nothing", () => {
    const { send } = setup();
    fireEvent.click(button("Allow typing for Gus"));
    const form = dialog().querySelector("form");
    if (!form) throw new Error("no form");
    fireEvent.submit(form);
    fireEvent(dialog(), new Event("cancel", { cancelable: true }));
    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("the open warning goes when the participant leaves, is allowed meanwhile, or you lose admin", () => {
    const { send, update } = setup();
    const overtaken = [
      [ADA, ANN, TIM],
      [ADA, ANN, { ...GUS, role: "typist" as const }, TIM],
      [{ ...ADA, role: "watcher" as const }, ANN, GUS, TIM],
    ];
    for (const participants of overtaken) {
      update({ participants: ALL });
      fireEvent.click(button("Allow typing for Gus"));
      update({ participants });
      expect(screen.queryByRole("dialog")).toBeNull();
      // It must not come back by itself either.
      update({ participants: ALL });
      expect(screen.queryByRole("dialog")).toBeNull();
    }
    expect(send).not.toHaveBeenCalled();
  });
});

describe("withdrawing and removing (FR-4)", () => {
  it("withdraws at once, without confirmation, and focus stays on the control", () => {
    const { send, update } = setup();
    button("Withdraw typing from Tim").focus();
    fireEvent.click(button("Withdraw typing from Tim"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(send.mock.calls).toEqual([[{ type: "withdraw", participant_id: "d" }]]);
    update({ participants: [ADA, ANN, GUS, { ...TIM, role: "watcher" }] });
    expect(document.activeElement).toBe(button("Allow typing for Tim"));
  });

  it("removal asks first and says the link still works", () => {
    const { send } = setup();
    fireEvent.click(button("Remove Gus"));
    expect(dialog().textContent).toMatch(/invite link still works/i);
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(button("Remove Gus"));
    fireEvent.click(within(dialog()).getByRole("button", { name: "Remove" }));
    expect(send.mock.calls).toEqual([[{ type: "remove", participant_id: "c" }]]);
  });

  it("keeps keyboard focus in the panel when the removed row goes", () => {
    const { update } = setup();
    button("Remove Gus").focus();
    fireEvent.click(button("Remove Gus"));
    fireEvent.click(within(dialog()).getByRole("button", { name: "Remove" }));
    update({ participants: [ADA, ANN, TIM] });
    expect(document.activeElement).toBe(screen.getByRole("list", { name: "Participants" }));
  });
});

describe("who sees what (FR-5, FR-7)", () => {
  it.each([
    ["a watcher", "c"],
    ["a typist", "d"],
    ["someone not in the list", "x"],
  ])("%s sees names and roles and no controls", (_who, youId) => {
    setup({ youId });
    for (const [name, role] of [
      ["Ada", "Admin"],
      ["Gus", "Watching"],
      ["Tim", "Can type"],
    ] as const)
      expect(within(row(name)).getByText(role)).toBeTruthy();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("marks yourself and signed-in people", () => {
    setup({ youId: "c" });
    expect(row("Gus").textContent).toContain("(you)");
    expect(row("Ada").textContent).not.toContain("(you)");
    expect(within(row("Ada")).getByText("signed in")).toBeTruthy();
    expect(within(row("Gus")).queryByText("signed in")).toBeNull();
  });

  it("an admin has no typing control against another admin, and none against themselves", () => {
    setup();
    expect(within(row("Ann")).queryByRole("button", { name: /typing/i })).toBeNull();
    expect(within(row("Ada")).queryAllByRole("button")).toEqual([]);
  });

  it("a name with markup stays text", () => {
    setup({ participants: [ADA, person("e", "<img src=x>", "watcher")] });
    expect(document.querySelector("img")).toBeNull();
    expect(button("Remove <img src=x>")).toBeTruthy();
  });
});

describe("announcements (FR-4, FR-7, NFR-8)", () => {
  it("announces each change once, also when the list re-renders", () => {
    const { announce, update } = setup();
    expect(announce).not.toHaveBeenCalled();
    const allowed = change("c", "allowed");
    update({ roleChange: allowed });
    update({ roleChange: allowed, participants: [...ALL] });
    update({ roleChange: allowed, participants: [ADA] });
    expect(announce.mock.calls).toEqual([["Gus can now type."]]);
    update({ roleChange: change("c", "withdrawn") });
    expect(announce.mock.calls.at(-1)).toEqual(["Gus can no longer type."]);
    expect(announce).toHaveBeenCalledTimes(2);
  });

  it("speaks to you when it is your own role", () => {
    const { announce, update } = setup({ youId: "c" });
    update({ roleChange: change("c", "allowed") });
    update({ roleChange: change("c", "withdrawn") });
    expect(announce.mock.calls).toEqual([["You can now type."], ["You can no longer type."]]);
  });

  it("a lapse says why, aloud and visibly, until the next change", () => {
    const { announce, update } = setup();
    update({ roleChange: change("d", "lapsed") });
    const text = announce.mock.calls[0]?.[0] as string;
    expect(text).toMatch(/no admin .*10 minutes/i);
    expect(screen.getByText(text)).toBeTruthy();
    update({ roleChange: change("d", "allowed") });
    expect(screen.queryByText(text)).toBeNull();
  });

  it("several participants lapsing together are one announcement; a later lapse is another", () => {
    const { announce, update } = setup();
    update({ roleChange: change("c", "lapsed") });
    update({ roleChange: change("d", "lapsed") });
    expect(announce).toHaveBeenCalledTimes(1);
    update({ roleChange: change("d", "allowed") });
    update({ roleChange: change("d", "lapsed") });
    expect(announce).toHaveBeenCalledTimes(3);
  });

  it("a change that happened before the panel appeared is not announced", () => {
    const { announce } = setup({ roleChange: change("c", "allowed") });
    expect(announce).not.toHaveBeenCalled();
  });

  it("reaches a polite region of the window once under StrictMode", () => {
    const said: string[] = [];
    function Window({ roleChange }: { roleChange: RoleMessage | null }) {
      const [text, setText] = useState("");
      return (
        <>
          <ParticipantsPanel
            participants={ALL}
            youId="a"
            roleChange={roleChange}
            send={() => {}}
            announce={(t) => {
              said.push(t);
              setText(t);
            }}
          />
          <output aria-live="polite">{text}</output>
        </>
      );
    }
    const at = (c: RoleMessage | null) => (
      <StrictMode>
        <Window roleChange={c} />
      </StrictMode>
    );
    const view = render(at(null));
    view.rerender(at(change("c", "allowed")));
    expect(screen.getByRole("status").textContent).toBe("Gus can now type.");
    expect(said).toHaveLength(1);
  });
});
