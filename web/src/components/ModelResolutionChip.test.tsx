import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ModelResolutionChip } from "./ModelResolutionChip";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ModelResolutionChip", () => {
  it("renders nothing when requested, launched, and running match (including Claude aliases)", () => {
    const { container } = render(
      <ModelResolutionChip
        session={{
          harness: "claude-native",
          requested: "opus",
          launched: "opus",
          running: "claude-opus-5-5",
          codexModelOptions: [{ id: "opus", model: "claude-opus-5-5", displayName: "Opus 5.5" }],
          labels: {},
        }}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders an icon-only amber warning trigger and opens the popover on hover, click-pin, and keyboard focus", () => {
    vi.useFakeTimers();
    render(
      <ModelResolutionChip
        session={{
          harness: "claude-native",
          requested: "opus",
          launched: "opus",
          running: "claude-sonnet-5-5",
          codexModelOptions: [{ id: "opus", model: "claude-opus-5-5", displayName: "Opus 5.5" }],
          labels: {},
        }}
      />,
    );

    const trigger = screen.getByRole("button", { name: "Model resolution warning" });
    expect(trigger).toHaveAttribute("data-testid", "model-resolution-warning");
    expect(trigger.textContent?.trim()).toBe("");
    expect(trigger.querySelector("svg")).not.toBeNull();
    expect(screen.queryByTestId("model-resolution-popover")).toBeNull();

    // Hover opens the popover and pointer leave closes it after the grace delay.
    fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
    expect(screen.getByTestId("model-resolution-popover")).toBeInTheDocument();
    expect(screen.getByText("Model resolution")).toBeInTheDocument();
    expect(screen.getByText("Requested")).toBeInTheDocument();
    expect(screen.getByText("Launched")).toBeInTheDocument();
    expect(screen.getByText("Running")).toBeInTheDocument();
    expect(screen.getByText("claude-sonnet-5-5")).toBeInTheDocument();

    fireEvent.pointerLeave(trigger, { pointerType: "mouse" });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(screen.queryByTestId("model-resolution-popover")).toBeNull();

    // Click pins the popover open even after pointer leave; Escape dismisses it.
    fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
    fireEvent.click(trigger);
    fireEvent.pointerLeave(trigger, { pointerType: "mouse" });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(screen.getByTestId("model-resolution-popover")).toBeInTheDocument();

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("model-resolution-popover")).toBeNull();

    // Keyboard focus opens the popover and blur closes it.
    fireEvent.focus(trigger);
    expect(screen.getByTestId("model-resolution-popover")).toBeInTheDocument();
    fireEvent.blur(trigger);
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(screen.queryByTestId("model-resolution-popover")).toBeNull();
  });

  it("shows resolution notes when models match but resolution notes exist", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "codex-native",
          requested: "gpt-6.2-sol",
          launched: "gpt-6.2-sol",
          running: "gpt-6.2-sol",
          labels: {
            "omnigent.model_resolution": JSON.stringify([
              {
                setting: "explicit",
                saved: "old/model-a",
                model: "new/model-a",
                outcome: "renamed",
                host: "host-a",
              },
            ]),
          },
        }}
      />,
    );

    const trigger = screen.getByRole("button", { name: "Model resolution warning" });
    fireEvent.click(trigger);
    expect(screen.getByText("Model resolution")).toBeInTheDocument();
    expect(screen.getByText(/old\/model-a/)).toBeInTheDocument();
    expect(screen.getByText("Resolved automatically for this host.")).toBeInTheDocument();
  });

  it("resets pinned popover state when a warning clears and later reappears", () => {
    const base = {
      harness: "claude-native",
      requested: "opus",
      launched: "opus",
      labels: {},
    };
    const { rerender } = render(
      <ModelResolutionChip session={{ ...base, running: "claude-sonnet-5-5" }} />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.getByTestId("model-resolution-popover")).toBeInTheDocument();

    rerender(<ModelResolutionChip session={{ ...base, running: "claude-opus-5-5" }} />);
    expect(screen.queryByTestId("model-resolution-warning")).toBeNull();

    rerender(<ModelResolutionChip session={{ ...base, running: "claude-haiku-4-5" }} />);
    expect(screen.getByTestId("model-resolution-warning")).toBeInTheDocument();
    expect(screen.queryByTestId("model-resolution-popover")).toBeNull();
  });

  it("renders mapped resolution note label when outcome is mapped", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "codex-native",
          requested: "claude-opus",
          launched: "gpt-6.2-sol",
          running: "gpt-6.2-sol",
          labels: {
            "omnigent.model_resolution": JSON.stringify([
              {
                setting: "explicit",
                saved: "claude-opus",
                model: "gpt-6.2-sol",
                outcome: "mapped",
                host: "host-a",
              },
            ]),
          },
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.getByText("claude-opus → gpt-6.2-sol")).toBeInTheDocument();
    expect(screen.getByText("Mapped by agent model rules for this host.")).toBeInTheDocument();
    expect(screen.getAllByText("claude-opus").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("gpt-6.2-sol").length).toBeGreaterThanOrEqual(1);
  });

  it("renders raw mapping target without claiming launched unless launch is confirmed", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "antigravity-native",
          requested: "requested/a",
          launched: null,
          running: "new/b",
          labels: {
            "omnigent.model_resolution": JSON.stringify([
              {
                setting: "session",
                saved: "requested/a",
                target: "old/b",
                model: "new/b",
                outcome: "mapped",
                host: "host-a",
              },
            ]),
          },
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.getByText("requested/a → old/b (new/b)")).toBeInTheDocument();
    expect(screen.queryByText(/launched/i)).toBeNull();
  });

  it("renders launched qualifier beside mapping target when launch is confirmed", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "codex",
          requested: "requested/a",
          launched: "new/b",
          running: "new/b",
          labels: {
            "omnigent.model_resolution": JSON.stringify([
              {
                setting: "session",
                saved: "requested/a",
                target: "old/b",
                model: "new/b",
                outcome: "mapped",
                host: "host-a",
              },
            ]),
          },
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.getByText("requested/a → old/b (launched new/b)")).toBeInTheDocument();
  });

  it("never shows mapping rule when labels carry no model_resolution provenance", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "codex",
          requested: "requested/a",
          launched: "resolved/b",
          running: "resolved/b",
          labels: {},
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.queryByText("requested/a → resolved/b")).toBeNull();
  });

  it("does not say launched B when a different model C launched (M5)", () => {
    render(
      <ModelResolutionChip
        session={{
          harness: "codex",
          requested: "requested/a",
          launched: "other/c",
          running: "other/c",
          labels: {
            "omnigent.model_resolution": JSON.stringify([
              {
                setting: "session",
                saved: "requested/a",
                target: "old/b",
                model: "new/b",
                outcome: "mapped",
                host: "host-a",
              },
            ]),
          },
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("model-resolution-warning"));
    expect(screen.getByText("requested/a → old/b (new/b)")).toBeInTheDocument();
    expect(screen.queryByText(/launched new\/b/)).toBeNull();
  });
});
