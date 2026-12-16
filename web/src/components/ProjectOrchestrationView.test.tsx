import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectOrchestrationDraft } from "./ProjectOrchestrationView";
import { ProjectOrchestrationView } from "./ProjectOrchestrationView";

vi.mock("@/lib/standingApprovalApi", () => ({
  getStandingApprovalDefaults: vi.fn().mockResolvedValue({
    kinds: ["install", "merge", "release", "answer-child-approvals"],
    exceptions: [],
  }),
}));

vi.mock("@/lib/sessionChoiceApi", () => ({
  getSessionChoiceSettings: vi.fn().mockResolvedValue({
    enabled: true,
    active_preset: "balanced",
    presets: { balanced: { label: "Balanced" } },
  }),
}));

afterEach(cleanup);

function renderWithQuery(
  initial?: ProjectOrchestrationDraft,
  onChangeSpy?: (v: ProjectOrchestrationDraft | undefined) => void,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Harness() {
    const [val, setVal] = useState<ProjectOrchestrationDraft | undefined>(initial);
    return (
      <ProjectOrchestrationView
        value={val}
        onChange={(next) => {
          setVal(next);
          onChangeSpy?.(next);
        }}
      />
    );
  }
  return render(
    <QueryClientProvider client={client}>
      <Harness />
    </QueryClientProvider>,
  );
}

describe("ProjectOrchestrationView", () => {
  it("shows one line when nothing is overridden and expands inline on Customize", () => {
    const spy = vi.fn();
    renderWithQuery(undefined, spy);
    expect(screen.getByText("Use account settings")).toBeInTheDocument();
    expect(screen.getByTestId("project-orchestration-toggle")).toHaveTextContent("Customize");
    expect(screen.queryByTestId("project-orchestration-editor")).toBeNull();

    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));
    expect(screen.getByTestId("project-orchestration-editor")).toBeInTheDocument();
    expect(screen.getByLabelText("About removed approval kinds")).toBeInTheDocument();
    expect(screen.getByLabelText("About approval exceptions")).toBeInTheDocument();
  });

  it("edits child_cap with no upper cap and restores all to account settings", () => {
    const spy = vi.fn();
    renderWithQuery(
      {
        child_cap: "none",
        standing_approval: { remove: ["install"], exceptions: ["server release"] },
      },
      spy,
    );
    expect(screen.getByTestId("project-orchestration-summary-chips")).toHaveTextContent(
      "Child limit: Unlimited",
    );
    expect(screen.getByTestId("project-orchestration-summary-chips")).toHaveTextContent(
      "Removed approvals: 1",
    );
    expect(screen.getByTestId("project-orchestration-toggle")).toHaveTextContent("Edit");

    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));
    fireEvent.click(screen.getByTestId("project-orchestration-cap-custom"));
    fireEvent.change(screen.getByTestId("project-orchestration-cap-input"), {
      target: { value: "150" },
    });
    expect(spy).toHaveBeenLastCalledWith(expect.objectContaining({ child_cap: 150 }));

    fireEvent.click(screen.getByTestId("project-orchestration-restore-all"));
    expect(spy).toHaveBeenLastCalledWith(undefined);
    expect(screen.getByTestId("project-orchestration-summary-default")).toHaveTextContent(
      "Use account settings",
    );
  });

  it("matches server limits for standing-approval exceptions (32 items, 240 chars)", () => {
    const spy = vi.fn();
    const initialFive = Array.from({ length: 5 }, (_, index) => `exception-${index + 1}`);
    renderWithQuery({ standing_approval: { exceptions: initialFive } }, spy);

    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));
    const input = screen.getByTestId("project-orchestration-exception-input") as HTMLInputElement;
    const addButton = screen.getByTestId("project-orchestration-exception-add");

    expect(input).not.toBeDisabled();
    expect(input.maxLength).toBe(240);

    // A 6th exception of 200 chars (above the old 5-item / 120-char limits) succeeds.
    const longException = "x".repeat(200);
    fireEvent.change(input, { target: { value: longException } });
    fireEvent.click(addButton);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        standing_approval: { exceptions: [...initialFive, longException] },
      }),
    );

    // Above 240 chars shows the length error with the server limit.
    fireEvent.change(input, { target: { value: "y".repeat(241) } });
    fireEvent.click(addButton);
    expect(screen.getByRole("alert")).toHaveTextContent("1–240 characters");
  });

  it("accepts the 32nd standing-approval exception and disables further additions", () => {
    const spy = vi.fn();
    const thirtyOne = Array.from({ length: 31 }, (_, index) => `exception-${index + 1}`);
    renderWithQuery({ standing_approval: { exceptions: thirtyOne } }, spy);

    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));
    const input = screen.getByTestId("project-orchestration-exception-input");
    const addButton = screen.getByTestId("project-orchestration-exception-add");

    expect(input).not.toBeDisabled();
    expect(addButton).not.toBeDisabled();

    fireEvent.change(input, { target: { value: "exception-32" } });
    fireEvent.click(addButton);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        standing_approval: { exceptions: [...thirtyOne, "exception-32"] },
      }),
    );

    expect(input).toBeDisabled();
    expect(addButton).toBeDisabled();
  });

  it("supports project approval_policy override with hard-locked C4/C5 and restore", () => {
    const spy = vi.fn();
    renderWithQuery(undefined, spy);
    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));

    expect(screen.getByTestId("project-approval-policy-follow")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByTestId("project-approval-policy-custom"));
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        approval_policy: expect.objectContaining({
          follow_account: false,
          mode: "simple",
          timeout_minutes: 60,
        }),
      }),
    );

    fireEvent.change(screen.getByTestId("project-approval-policy-mode"), {
      target: { value: "advanced" },
    });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        approval_policy: expect.objectContaining({
          follow_account: false,
          mode: "advanced",
        }),
      }),
    );
    // C4 handling excludes "auto"; C1 handling includes "auto"
    const c4Options = Array.from(
      (screen.getByLabelText("Project C4 handling") as HTMLSelectElement).options,
    ).map((o) => o.value);
    expect(c4Options).toEqual(["advise", "blind"]);
    expect(screen.getByTestId("project-orchestration-approval-chip")).toHaveTextContent(
      "Approval policy: advanced · 60m",
    );

    fireEvent.click(screen.getByTestId("project-orchestration-restore-all"));
    expect(spy).toHaveBeenLastCalledWith(undefined);
  });
});
