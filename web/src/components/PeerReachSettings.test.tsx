import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PEER_REACH_DEFAULTS } from "@/lib/peerReach";
import { PeerReachSettings } from "./PeerReachSettings";

afterEach(cleanup);

describe("PeerReachSettings", () => {
  it("labels both controls, explains replies, and emits only the changed field", () => {
    const onChange = vi.fn();
    render(
      <PeerReachSettings preferences={PEER_REACH_DEFAULTS} disabled={false} onChange={onChange} />,
    );
    const children = screen.getByRole("combobox", { name: "Between child sessions" });
    const direction = screen.getByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    expect(children).toHaveValue("owner");
    expect(direction).toHaveValue("both");
    expect(direction).toHaveAccessibleDescription(
      "The two sessions belong to different top-level sessions. Recipients can reply in the original conversation.",
    );
    fireEvent.change(children, { target: { value: "project" } });
    fireEvent.change(direction, { target: { value: "parent" } });
    expect(onChange.mock.calls).toEqual([
      [{ childPeerReach: "project" }],
      [{ crossTreeInitiator: "parent" }],
    ]);
  });

  it("keeps saved choices visible while disabled and explains ordinary-only replies", () => {
    render(
      <PeerReachSettings
        preferences={{ childPeerReach: "tree", crossTreeInitiator: "child" }}
        disabled
        ordinaryOnly
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveValue("tree");
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toBeDisabled();
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toHaveValue("child");
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toBeDisabled();
    expect(
      screen.getByText(
        "Ordinary messages can start conversations. With one-way messaging, you can reply only where replies can be linked to the original message.",
      ),
    ).toBeInTheDocument();
  });
});
