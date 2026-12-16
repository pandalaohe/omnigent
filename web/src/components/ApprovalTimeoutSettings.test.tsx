import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
  createDefaultApprovalCardPolicy,
  readApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import { ApprovalTimeoutSettings } from "./ApprovalTimeoutSettings";

describe("ApprovalTimeoutSettings", () => {
  beforeEach(() => localStorage.clear());
  afterEach(cleanup);

  it("defaults to 60 min, Simple mode, self-explained advice, mother-first, async on, and C4 blind", () => {
    render(<ApprovalTimeoutSettings />);

    expect(screen.getByLabelText("Expiry window")).toHaveValue(60);
    expect(
      screen.getByRole("switch", { name: "Stop the turn when the timeout expires" }),
    ).toBeChecked();
    expect(screen.getByRole("switch", { name: "Async Approvals" })).toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Route child approvals to parent first" }),
    ).toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Also advise on C4 (redacted first)" }),
    ).not.toBeChecked();
    expect(screen.getByTestId("approval-simple-summary")).toHaveTextContent("C4 Secrets → blind");
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull();
  });

  it("persists a changed expiry window inside 30..1440 min", async () => {
    render(<ApprovalTimeoutSettings />);
    const input = screen.getByLabelText("Expiry window");

    fireEvent.change(input, { target: { value: "45" } });

    await waitFor(() => expect(readApprovalTimeoutPreferences().timeoutMinutes).toBe(45));
    expect(readApprovalTimeoutPreferences().policy.timeout_minutes).toBe(45);
  });

  it("shows C4 miss-risk warning when C4 redacted advice is enabled", async () => {
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByRole("switch", { name: "Also advise on C4 (redacted first)" }));

    await waitFor(() =>
      expect(readApprovalTimeoutPreferences().policy.c4_redacted_advice).toBe(true),
    );
    expect(screen.getByTestId("c4-redacted-warning")).toBeVisible();
    expect(screen.getByTestId("approval-simple-summary")).toHaveTextContent(
      "C4 Secrets → advise (redacted first)",
    );
  });

  it("switches to Advanced mode with C1-C5 matrix and C4/C5 hard locks", async () => {
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));

    await waitFor(() => expect(readApprovalTimeoutPreferences().policy.mode).toBe("advanced"));
    expect(screen.getByTestId("approval-advanced-matrix")).toBeVisible();
    expect(screen.getByTestId("approval-class-row-C1")).toBeVisible();
    expect(screen.getByTestId("approval-class-row-C4")).toBeVisible();
    expect(screen.getByTestId("approval-class-row-C5")).toBeVisible();

    // C4/C5 lock indicator present
    expect(
      screen.getAllByLabelText("Locked: never auto-approved or approved on timeout."),
    ).toHaveLength(2);
  });

  it("lets the user disable turn stop and async approvals", async () => {
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByRole("switch", { name: "Stop the turn when the timeout expires" }));
    fireEvent.click(screen.getByRole("switch", { name: "Async Approvals" }));

    await waitFor(() => {
      const prefs = readApprovalTimeoutPreferences();
      expect(prefs.stopTurn).toBe(false);
      expect(prefs.asyncApprovals).toBe(false);
    });
  });

  it("removes the stored key when every value is back at its default", async () => {
    localStorage.setItem(
      APPROVAL_TIMEOUT_STORAGE_KEY,
      JSON.stringify({
        timeoutMinutes: 45,
        stopTurn: false,
        asyncApprovals: true,
        policy: { ...createDefaultApprovalCardPolicy(), timeout_minutes: 45, stop_turn: false },
      }),
    );
    render(<ApprovalTimeoutSettings />);

    fireEvent.change(screen.getByLabelText("Expiry window"), { target: { value: "60" } });
    await waitFor(() => expect(readApprovalTimeoutPreferences().timeoutMinutes).toBe(60));
    fireEvent.click(screen.getByRole("switch", { name: "Stop the turn when the timeout expires" }));

    await waitFor(() => expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull());
    expect(readApprovalTimeoutPreferences()).toEqual({
      timeoutMinutes: 60,
      stopTurn: true,
      asyncApprovals: true,
      policy: createDefaultApprovalCardPolicy(),
    });
  });
});
