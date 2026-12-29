import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PEER_REACH_DEFAULTS } from "@/lib/peerReach";
import { PeerReachSettings } from "./PeerReachSettings";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

afterEach(() => {
  cleanup();
  ui.language = "en";
});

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

  it("attaches catalog control ids and localizes labels and choices in Chinese", async () => {
    render(
      <PeerReachSettings preferences={PEER_REACH_DEFAULTS} disabled={false} onChange={vi.fn()} />,
    );
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveAttribute(
      "data-settings-control",
      "session-peer-reach:childPeerReach",
    );
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toHaveAttribute("data-settings-control", "session-peer-reach:crossTreeInitiator");

    cleanup();
    ui.language = "zh-CN";
    vi.resetModules();
    const { PeerReachSettings: ZhPeerReachSettings } = await import("./PeerReachSettings");
    render(
      <ZhPeerReachSettings
        preferences={PEER_REACH_DEFAULTS}
        disabled={false}
        ordinaryOnly
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByRole("combobox", { name: "子会话之间" })).toHaveAttribute(
      "data-settings-control",
      "session-peer-reach:childPeerReach",
    );
    expect(screen.getByRole("combobox", { name: "不同会话树的父子会话" })).toHaveAttribute(
      "data-settings-control",
      "session-peer-reach:crossTreeInitiator",
    );
    expect(screen.getByRole("option", { name: "同一顶层会话下" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "双方均可发起" })).toBeInTheDocument();
  });
});
