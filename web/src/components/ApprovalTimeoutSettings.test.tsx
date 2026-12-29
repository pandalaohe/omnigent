import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { APPROVAL_TIMEOUT_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsItem, useSettingsNavigationClock } from "@/pages/settings/search/SettingsItem";

import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
  createDefaultApprovalCardPolicy,
  readApprovalTimeoutPreferences,
  writeApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import { USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT } from "@/lib/userPreferencesSync";
import { ApprovalTimeoutSettings } from "./ApprovalTimeoutSettings";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const preferencePath = "/v1/me/parent-approval-preference";
const refreshLabel = "Refresh approval preference";
const saveLabel = "Save changes";
const cancelLabel = "Cancel draft";
const revokeAllLabel = "Revoke all now";
const confirmLabel =
  "I understand expanding these classes lets the parent session see redacted facts or decide eligible new child requests in the selected classes.";
const fetchPreference = vi.mocked(authenticatedFetch);
const initialLevels = {
  C1: "approve" as const,
  C2: "advice" as const,
  C3: "advice" as const,
  C4: "hidden" as const,
  C5: "advice" as const,
};
const initialPreference = {
  version: 2,
  enabled: false,
  has_explicit_levels: true,
  levels: initialLevels,
  revision: "initial",
  eligible_classes: ["C1"],
  constraint: "restricted",
};

async function openParentApprovalPreference() {
  render(<ApprovalTimeoutSettings />);
  fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));
  const saveButton = await screen.findByRole("button", { name: saveLabel });
  await waitFor(() => expect(screen.getByTestId("parent-level-C1-approve")).toBeEnabled());
  return saveButton;
}

describe("ApprovalTimeoutSettings", () => {
  beforeEach(() => {
    localStorage.clear();
    ui.language = "en";
    fetchPreference.mockReset();
    fetchPreference.mockImplementation(async () => Response.json(initialPreference));
  });
  afterEach(() => {
    cleanup();
    ui.language = "en";
  });

  it("keeps inherited presets distinct from explicitly selected advisory rules", () => {
    const policy = { ...createDefaultApprovalCardPolicy(), mode: "advanced" as const };
    const saved = () =>
      JSON.parse(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)!).policy.classes;
    writeApprovalTimeoutPreferences({ policy });
    expect(saved().C2).toBeUndefined();
    expect(saved().C3).toBeUndefined();
    expect(readApprovalTimeoutPreferences().policy.classes.C2).toEqual(policy.classes.C2);
    writeApprovalTimeoutPreferences({ policy }, "C2");
    writeApprovalTimeoutPreferences({ policy, timeoutMinutes: 45 });
    expect(saved().C2).toEqual(policy.classes.C2);
    expect(saved().C3).toBeUndefined();
    localStorage.setItem(APPROVAL_TIMEOUT_STORAGE_KEY, JSON.stringify({ policy }));
    writeApprovalTimeoutPreferences({ policy, stopTurn: false });
    expect(saved()).toEqual(policy.classes);
  });

  it("defaults to 60 min, Simple mode, self-explained advice, mother-first, async on, and C4 blind", () => {
    render(<ApprovalTimeoutSettings />);

    expect(screen.getByLabelText("Expiry window")).toHaveValue(60);
    expect(screen.getByRole("switch", { name: "Stop turn on timeout" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "Async approvals" })).toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Route child approvals to parent first" }),
    ).toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Also advise on C4 (redacted first)" }),
    ).not.toBeChecked();
    expect(screen.getByTestId("approval-simple-summary")).toHaveTextContent("C4 Secrets → blind");
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull();
    expect(screen.queryByTestId("parent-approval-preference")).not.toBeInTheDocument();
    expect(fetchPreference).not.toHaveBeenCalled();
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
    fireEvent.click(screen.getByRole("switch", { name: "Stop turn on timeout" }));
    fireEvent.click(screen.getByRole("switch", { name: "Async approvals" }));

    await waitFor(() => {
      const prefs = readApprovalTimeoutPreferences();
      expect(prefs.stopTurn).toBe(false);
      expect(prefs.asyncApprovals).toBe(false);
    });
  });

  it("refreshes the delegation ceiling after routing changes sync", async () => {
    await openParentApprovalPreference();
    fireEvent.click(screen.getByRole("switch", { name: "Route child approvals to parent first" }));
    expect(readApprovalTimeoutPreferences().policy.mother_first_for_children).toBe(false);
    expect(screen.getByTestId("parent-level-C1-approve")).toBeDisabled();
    fetchPreference.mockResolvedValueOnce(
      Response.json({
        ...initialPreference,
        eligible_classes: [],
        constraint: "routing_off",
      }),
    );
    fireEvent(
      window,
      new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
        detail: { namespace: "approval_timeout" },
      }),
    );
    await waitFor(() => expect(screen.getByTestId("parent-level-C1-approve")).toBeEnabled());
    expect(fetchPreference).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Parent-first routing is off.")).toBeVisible();
  });

  it("coalesces a rules acknowledgement during a slower delegation save", async () => {
    const saveButton = await openParentApprovalPreference();
    fireEvent.click(screen.getByTestId("parent-level-C2-approve"));
    fireEvent.click(screen.getByLabelText(confirmLabel));
    let commit!: (response: Response) => void;
    fetchPreference.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        commit = resolve;
      }),
    );
    fireEvent.click(saveButton);
    fireEvent(
      window,
      new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
        detail: { namespace: "approval_timeout" },
      }),
    );
    expect(fetchPreference).toHaveBeenCalledTimes(2);
    expect(saveButton).toBeDisabled();
    const saved = {
      ...initialPreference,
      enabled: true,
      revision: "new",
      levels: { ...initialLevels, C2: "approve" as const },
      eligible_classes: ["C1", "C2"],
    };
    fetchPreference.mockResolvedValueOnce(Response.json(saved));
    commit(Response.json(saved));
    await waitFor(() =>
      expect(screen.getByText("Parent approval preference saved.")).toBeVisible(),
    );
    expect(fetchPreference).toHaveBeenCalledTimes(3);
  });

  it("requires confirmation for expansions, invalidates confirmation on edits, and saves with fresh GET", async () => {
    const saveButton = await openParentApprovalPreference();
    expect(saveButton).toBeDisabled();
    expect(screen.queryByTestId("parent-approval-confirm-expansion")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("parent-level-C4-approve"));
    expect(screen.getByTestId("parent-approval-diff")).toBeVisible();
    const checkbox = screen.getByLabelText(confirmLabel);
    expect(checkbox).not.toBeChecked();
    expect(saveButton).toBeDisabled();

    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    expect(saveButton).toBeEnabled();

    // Any further edit invalidates the prior confirmation.
    fireEvent.click(screen.getByTestId("parent-level-C5-approve"));
    expect(checkbox).not.toBeChecked();
    expect(saveButton).toBeDisabled();

    // Cancel restores saved state cleanly.
    fireEvent.click(screen.getByRole("button", { name: cancelLabel }));
    expect(screen.queryByTestId("parent-approval-diff")).not.toBeInTheDocument();
    expect(screen.queryByTestId("parent-approval-confirm-expansion")).not.toBeInTheDocument();

    // Bulk edit + confirm + Save + mandatory GET readback.
    const previousPolicy = localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY);
    fireEvent.click(screen.getByRole("button", { name: "All approve" }));
    fireEvent.click(screen.getByLabelText(confirmLabel));
    const allApprove = {
      C1: "approve" as const,
      C2: "approve" as const,
      C3: "approve" as const,
      C4: "approve" as const,
      C5: "approve" as const,
    };
    const saved = {
      ...initialPreference,
      enabled: true,
      revision: "saved",
      levels: allApprove,
      eligible_classes: ["C1", "C2", "C3", "C4", "C5"],
      constraint: "none",
    };
    let confirmReadback!: (response: Response) => void;
    const pendingReadback = new Promise<Response>((resolve) => {
      confirmReadback = resolve;
    });
    fetchPreference
      .mockResolvedValueOnce(Response.json(saved))
      .mockReturnValueOnce(pendingReadback);
    fireEvent.click(saveButton);

    await waitFor(() => expect(fetchPreference).toHaveBeenCalledTimes(3));
    expect(fetchPreference).toHaveBeenNthCalledWith(
      2,
      preferencePath,
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({
          levels: allApprove,
          expected_revision: "initial",
          confirm_expansion: true,
        }),
      }),
    );
    expect(fetchPreference).toHaveBeenNthCalledWith(
      3,
      preferencePath,
      expect.objectContaining({ cache: "no-store" }),
    );
    confirmReadback(Response.json(saved));
    await waitFor(() =>
      expect(screen.getByText("Saved · per-class delegation active")).toBeVisible(),
    );
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBe(previousPolicy);
  });

  it("allows reductions and immediate revoke-all without expansion confirmation", async () => {
    await openParentApprovalPreference();
    fireEvent.click(screen.getByTestId("parent-level-C1-hidden"));
    expect(screen.queryByTestId("parent-approval-confirm-expansion")).not.toBeInTheDocument();

    const allHidden = {
      C1: "hidden" as const,
      C2: "hidden" as const,
      C3: "hidden" as const,
      C4: "hidden" as const,
      C5: "hidden" as const,
    };
    const revoked = {
      ...initialPreference,
      enabled: false,
      revision: "revoked",
      levels: allHidden,
      eligible_classes: [],
      constraint: "restricted",
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(revoked))
      .mockResolvedValueOnce(Response.json(revoked));
    fireEvent.click(screen.getByRole("button", { name: revokeAllLabel }));
    await waitFor(() => expect(screen.getByText("All parent delegation revoked.")).toBeVisible());
    expect(fetchPreference).toHaveBeenNthCalledWith(
      2,
      preferencePath,
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ levels: allHidden, expected_revision: "initial" }),
      }),
    );
  });

  it.each([
    [
      409,
      "The approval preference changed elsewhere. Your draft is kept for review; refresh before saving.",
    ],
    [503, "Could not save the approval preference. Refresh before trying again."],
  ])(
    "recovers from a %i write response without automatically resubmitting",
    async (status, message) => {
      const saveButton = await openParentApprovalPreference();
      fireEvent.click(screen.getByTestId("parent-level-C2-approve"));
      fireEvent.click(screen.getByLabelText(confirmLabel));
      fetchPreference.mockResolvedValueOnce(Response.json({}, { status }));
      fireEvent.click(saveButton);

      expect(await screen.findByText(message)).toBeVisible();
      expect(saveButton).toBeDisabled();
      if (status === 409) {
        expect(screen.getByTestId("parent-approval-diff")).toBeVisible();
      }

      const latest = { ...initialPreference, revision: "latest" };
      fetchPreference.mockResolvedValueOnce(Response.json(latest));
      fireEvent.click(screen.getByRole("button", { name: refreshLabel }));
      await waitFor(() => expect(screen.getByTestId("parent-level-C1-approve")).toBeEnabled());
      expect(fetchPreference).toHaveBeenCalledTimes(3);
    },
  );

  it("shows legacy host notice when server omits levels", async () => {
    fetchPreference.mockResolvedValueOnce(
      Response.json({
        enabled: false,
        revision: "legacy",
        eligible_classes: ["C1", "C2", "C3"],
        constraint: "none",
      }),
    );
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));
    expect(await screen.findByTestId("parent-approval-legacy-notice")).toBeVisible();
    expect(screen.queryByTestId("parent-level-row-C1")).not.toBeInTheDocument();
  });

  it("recovers the saved state through GET if readback fails after a successful write", async () => {
    const saveButton = await openParentApprovalPreference();
    fireEvent.click(screen.getByTestId("parent-level-C2-approve"));
    fireEvent.click(screen.getByLabelText(confirmLabel));
    const saved = {
      ...initialPreference,
      enabled: true,
      revision: "saved",
      levels: { ...initialLevels, C2: "approve" as const },
      eligible_classes: ["C1", "C2"],
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(saved))
      .mockRejectedValueOnce(new Error("Connection lost"));
    fireEvent.click(saveButton);

    expect(
      await screen.findByText(
        "Could not confirm the saved preference. Refresh to check the current setting.",
      ),
    ).toBeVisible();
    expect(saveButton).toBeDisabled();
    fetchPreference.mockResolvedValueOnce(Response.json(saved));
    fireEvent.click(screen.getByRole("button", { name: refreshLabel }));
    await waitFor(() =>
      expect(screen.getByTestId("parent-level-C2-approve")).toHaveAttribute("aria-checked", "true"),
    );
    expect(fetchPreference).toHaveBeenCalledTimes(4);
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
    fireEvent.click(screen.getByRole("switch", { name: "Stop turn on timeout" }));

    await waitFor(() => expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull());
    expect(readApprovalTimeoutPreferences()).toEqual({
      timeoutMinutes: 60,
      stopTurn: true,
      asyncApprovals: true,
      policy: createDefaultApprovalCardPolicy(),
    });
  });

  it("edits, validates, clears, resets, and saves parent and decline guidance without expansion confirmation", async () => {
    const withGuidance = {
      ...initialPreference,
      offer_guidance: null as string | null,
      decline_guidance: null as string | null,
      default_offer_guidance: "Default offer text.",
      default_decline_guidance: "Default decline text.",
      guidance_max_chars: 2000,
    };
    fetchPreference.mockResolvedValueOnce(Response.json(withGuidance));
    render(<ApprovalTimeoutSettings />);

    // Simple mode exposes direct entry into Advanced delegation & guidance.
    fireEvent.click(screen.getByTestId("open-advanced-parent-delegation"));
    const offerInput = await screen.findByTestId("parent-offer-guidance-input");
    const declineInput = screen.getByTestId("parent-decline-guidance-input");
    const saveButton = screen.getByRole("button", { name: saveLabel });
    await waitFor(() => expect(offerInput).toBeEnabled());
    expect(offerInput).toHaveValue("Default offer text.");
    expect(declineInput).toHaveValue("Default decline text.");
    expect(saveButton).toBeDisabled();

    // Whitespace-only or control chars block save and show alert while keeping draft.
    fireEvent.change(offerInput, { target: { value: "   " } });
    expect(
      await screen.findByText("Enter guidance text or choose to send no extra guidance."),
    ).toBeVisible();
    expect(saveButton).toBeDisabled();

    fireEvent.change(offerInput, { target: { value: "Custom offer guidance." } });
    fireEvent.change(declineInput, { target: { value: "Custom decline guidance." } });
    expect(screen.queryByTestId("parent-approval-confirm-expansion")).not.toBeInTheDocument();
    expect(saveButton).toBeEnabled();

    const saved = {
      ...withGuidance,
      revision: "guidance-saved",
      offer_guidance: "Custom offer guidance.",
      decline_guidance: "Custom decline guidance.",
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(saved))
      .mockResolvedValueOnce(Response.json(saved));
    fireEvent.click(saveButton);
    expect(await screen.findByText("Parent approval preference saved.")).toBeVisible();

    const patchCall = fetchPreference.mock.calls.find(
      ([url, init]) => url === preferencePath && init?.method === "PATCH",
    );
    expect(patchCall).toBeDefined();
    expect(JSON.parse(String(patchCall![1]!.body))).toEqual({
      expected_revision: "initial",
      offer_guidance: "Custom offer guidance.",
      decline_guidance: "Custom decline guidance.",
    });

    // Clearing sets explicit "" (Off); cancel restores saved custom guidance.
    fireEvent.click(screen.getByRole("button", { name: "Send no parent guidance" }));
    expect(offerInput).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: cancelLabel }));
    expect(offerInput).toHaveValue("Custom offer guidance.");

    // Reset sets back to null (Default) and Revoke all now omits guidance fields.
    fireEvent.click(screen.getByRole("button", { name: "Reset parent guidance" }));
    expect(offerInput).toHaveValue("Default offer text.");
    const revoked = {
      ...saved,
      revision: "revoked",
      levels: { C1: "hidden", C2: "hidden", C3: "hidden", C4: "hidden", C5: "hidden" },
      eligible_classes: [],
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(revoked))
      .mockResolvedValueOnce(Response.json(revoked));
    fireEvent.click(screen.getByRole("button", { name: revokeAllLabel }));
    expect(await screen.findByText("All parent delegation revoked.")).toBeVisible();
    const revokeCall = fetchPreference.mock.calls.filter(
      ([url, init]) => url === preferencePath && init?.method === "PATCH",
    )[1];
    expect(JSON.parse(String(revokeCall[1]!.body))).toEqual({
      expected_revision: "guidance-saved",
      levels: { C1: "hidden", C2: "hidden", C3: "hidden", C4: "hidden", C5: "hidden" },
    });
  });

  it("recovers inline from server guidance validation errors, rejects BOM, and counts trimmed length", async () => {
    const withGuidance = {
      ...initialPreference,
      offer_guidance: null as string | null,
      decline_guidance: null as string | null,
      default_offer_guidance: "Default offer text.",
      default_decline_guidance: "Default decline text.",
      guidance_max_chars: 2000,
    };
    fetchPreference.mockResolvedValueOnce(Response.json(withGuidance));
    render(<ApprovalTimeoutSettings />);

    fireEvent.click(screen.getByTestId("open-advanced-parent-delegation"));
    const offerInput = await screen.findByTestId("parent-offer-guidance-input");
    const saveButton = screen.getByRole("button", { name: saveLabel });
    await waitFor(() => expect(offerInput).toBeEnabled());

    // Counter tracks trimmed scalar length and BOM is rejected client-side.
    fireEvent.change(offerInput, { target: { value: "  abc  " } });
    expect(screen.getByText("Custom · 3 / 2000")).toBeVisible();
    fireEvent.change(offerInput, { target: { value: "\uFEFFbad" } });
    expect(
      await screen.findByText(
        "Remove control characters or invisible bidi characters before saving.",
      ),
    ).toBeVisible();
    expect(saveButton).toBeDisabled();

    // Server 422 secret rejection shows inline error without locking controls.
    fireEvent.change(offerInput, { target: { value: "Candidate text to check" } });
    expect(saveButton).toBeEnabled();
    fetchPreference.mockResolvedValueOnce(
      Response.json(
        {
          detail: {
            code: "guidance_contains_secret",
            field: "offer_guidance",
            message: "Remove credentials or secret values from guidance text before saving.",
          },
        },
        { status: 422 },
      ),
    );
    fireEvent.click(saveButton);
    expect(
      await screen.findByText(
        "Remove credentials or secret values from guidance text before saving.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText("Could not save the approval preference. Refresh before trying again."),
    ).not.toBeInTheDocument();
    expect(offerInput).toBeEnabled();
    expect(offerInput).toHaveValue("Candidate text to check");
    expect(saveButton).toBeDisabled();

    // Editing clears the field error and re-enables Save immediately.
    fireEvent.change(offerInput, { target: { value: "Safe guidance text" } });
    expect(
      screen.queryByText("Remove credentials or secret values from guidance text before saving."),
    ).not.toBeInTheDocument();
    expect(saveButton).toBeEnabled();
  });

  it("localizes visible labels and accessible names in Chinese", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const { ApprovalTimeoutSettings: ZhApprovalTimeoutSettings } =
      await import("./ApprovalTimeoutSettings");
    render(<ZhApprovalTimeoutSettings />);

    expect(screen.getByLabelText("Expiry window")).toHaveValue(60);
    expect(screen.getByRole("switch", { name: "超时后停止本轮" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "异步审批" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "关于「超时后停止本轮」" }));
    const stopHint = await screen.findByText("阻塞的审批请求超时后，停止这一轮。");
    expect(stopHint).toBeInTheDocument();
    fireEvent.keyDown(stopHint, { key: "Escape", code: "Escape" });
    await waitFor(() =>
      expect(screen.queryByText("阻塞的审批请求超时后，停止这一轮。")).not.toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "关于「异步审批」" }));
    const asyncHint = await screen.findByText(
      "审批请求等待期间让智能体继续，批准后自动重试。阻塞审批的超时只在关闭此项时生效。",
    );
    expect(asyncHint).toBeInTheDocument();
    fireEvent.keyDown(asyncHint, { key: "Escape", code: "Escape" });
    await waitFor(() =>
      expect(
        screen.queryByText(
          "审批请求等待期间让智能体继续，批准后自动重试。阻塞审批的超时只在关闭此项时生效。",
        ),
      ).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("button", { name: /^About / })).toBeNull();
    const section = screen.getByTestId("approval-timeout-settings");
    expect(section).not.toHaveTextContent("Timeout");
    expect(section).not.toHaveTextContent("Async approvals");
    expect(section).not.toHaveTextContent("About ");
  });

  it("explains the timeout condition for the current async approvals mode", async () => {
    render(<ApprovalTimeoutSettings />);

    expect(
      screen.getByText("Pending approval cards and async grants expire after this window."),
    ).toBeVisible();
    expect(
      screen.queryByText("Blocking approval requests time out after this window."),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Default 60 min · Allowed 30–1440 min.")).toBeVisible();

    fireEvent.click(screen.getByRole("switch", { name: /async approvals|异步审批/i }));

    await waitFor(() => expect(readApprovalTimeoutPreferences().asyncApprovals).toBe(false));
    expect(
      screen.getByText("Blocking approval requests time out after this window."),
    ).toBeVisible();
    expect(
      screen.queryByText("Pending approval cards and async grants expire after this window."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Used when Async approvals is off.")).not.toBeInTheDocument();
    expect(readApprovalTimeoutPreferences().policy.simple_timeout_action).toBe("deny");

    fireEvent.click(screen.getByRole("switch", { name: /async approvals|异步审批/i }));

    await waitFor(() => expect(readApprovalTimeoutPreferences().asyncApprovals).toBe(true));
    expect(
      screen.getByText("Pending approval cards and async grants expire after this window."),
    ).toBeVisible();
  });

  it("translates the timeout condition notes in Chinese for both modes", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const { ApprovalTimeoutSettings: ZhApprovalTimeoutSettings } =
      await import("./ApprovalTimeoutSettings");
    render(<ZhApprovalTimeoutSettings />);

    expect(screen.getByText("待处理的审批卡和异步授权按此时限过期。")).toBeVisible();
    expect(screen.getByText("默认 60 分钟 · 允许 30–1440 分钟。")).toBeVisible();
    expect(screen.queryByText("阻塞的审批请求超过此时限超时。")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("switch", { name: /async approvals|异步审批/i }));

    await waitFor(() => expect(readApprovalTimeoutPreferences().asyncApprovals).toBe(false));
    expect(screen.getByText("阻塞的审批请求超过此时限超时。")).toBeVisible();
    expect(screen.queryByText("待处理的审批卡和异步授权按此时限过期。")).not.toBeInTheDocument();
  });

  it("localizes minutes unit, C4 warning, Advanced class headers, hard locks, and timeout-approve warning in zh-CN", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const { ApprovalTimeoutSettings: ZhApprovalTimeoutSettings } =
      await import("./ApprovalTimeoutSettings");
    render(<ZhApprovalTimeoutSettings />);

    expect(screen.getByText("分钟")).toBeVisible();
    expect(screen.getByText("C4 也给建议（先脱敏）")).toBeVisible();
    fireEvent.click(screen.getByRole("switch", { name: "Also advise on C4 (redacted first)" }));
    expect(screen.getByTestId("c4-redacted-warning")).toHaveTextContent(
      "正则脱敏可能漏掉非常规格式的密钥；开启后 C4 仍仅限本人审批。",
    );

    fireEvent.click(screen.getByRole("radio", { name: "Advanced" }));
    await waitFor(() => expect(readApprovalTimeoutPreferences().policy.mode).toBe("advanced"));
    expect(screen.getByTestId("approval-class-row-C1")).toHaveTextContent("C1 · 常规本地");
    expect(screen.getByTestId("approval-class-row-C2")).toHaveTextContent("C2 · 破坏性操作");
    expect(screen.getByTestId("approval-class-row-C3")).toHaveTextContent("C3 · 外部调用");
    expect(screen.getByTestId("approval-class-row-C4")).toHaveTextContent("C4 · 密钥与敏感信息");
    expect(screen.getByTestId("approval-class-row-C5")).toHaveTextContent("C5 · 系统治理");
    expect(screen.getAllByLabelText("已锁定：不可自动审批，也不可超时通过。")).toHaveLength(2);

    const c2Timeout = screen.getByRole("combobox", { name: "C2 on expiry" });
    c2Timeout.focus();
    fireEvent.keyDown(c2Timeout, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Approve on expiry" }));
    await waitFor(() =>
      expect(screen.getByTestId("c2-c3-timeout-approve-warning")).toHaveTextContent(
        "超时后将自动放行破坏性或外部操作，请谨慎使用。",
      ),
    );
  });

  it.each([false, true])(
    "checks the revision on a masked revoke readback (conflict: %s)",
    async (conflict) => {
      const unavailable = {
        ...initialPreference,
        enabled: true,
        levels: { C1: "hidden", C2: "hidden", C3: "hidden", C4: "hidden", C5: "hidden" },
        eligible_classes: [],
        constraint: "unavailable",
      };
      fetchPreference.mockResolvedValueOnce(Response.json(unavailable));
      render(<ApprovalTimeoutSettings />);
      fireEvent.click(screen.getByTestId("open-advanced-parent-delegation"));
      const revoke = await screen.findByRole("button", { name: revokeAllLabel });
      expect(screen.getByTestId("parent-level-C1-approve")).toBeDisabled();
      expect(revoke).toBeEnabled();
      const revoked = { ...unavailable, revision: "revoked", enabled: false };
      fetchPreference
        .mockResolvedValueOnce(Response.json(revoked))
        .mockResolvedValueOnce(
          Response.json(conflict ? { ...revoked, revision: "changed" } : revoked),
        );
      fireEvent.click(revoke);
      if (conflict) {
        await screen.findByText(/approval preference changed elsewhere/i);
        expect(screen.queryByText("All parent delegation revoked.")).toBeNull();
      } else {
        await screen.findByText("All parent delegation revoked.");
      }
      expect(JSON.parse(String(fetchPreference.mock.calls[1][1]?.body))).toEqual({
        expected_revision: "initial",
        levels: unavailable.levels,
      });
    },
  );

  it("delegates all eligible classes from Simple only after consent", async () => {
    const highRisk = [
      "destructive_ops",
      "external_actions",
      "secrets_credentials",
      "governance_controls",
    ];
    const start = {
      ...initialPreference,
      has_explicit_high_risk_categories: true,
      high_risk_categories: highRisk,
      available_high_risk_categories: highRisk,
    };
    const levels = { C1: "approve", C2: "approve", C3: "approve", C4: "approve", C5: "approve" };
    const saved = {
      ...start,
      enabled: true,
      levels,
      high_risk_categories: [],
      revision: "delegated",
      eligible_classes: Object.keys(levels),
      constraint: "none",
    };
    fetchPreference.mockResolvedValueOnce(Response.json(start));
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByTestId("open-advanced-parent-delegation"));
    const full = await screen.findByRole("button", { name: "Delegate all eligible requests" });
    const save = screen.getByRole("button", { name: saveLabel });
    fireEvent.click(full);
    expect(screen.getByTestId("parent-approval-diff")).toHaveTextContent("Hidden → Approve");
    expect(screen.getByTestId("parent-approval-diff")).toHaveTextContent(
      "Removed from high-risk overrides",
    );
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).not.toBeChecked();
    expect(screen.getByTestId("parent-approval-coverage")).toHaveTextContent("C1");
    expect(screen.getByTestId("parent-approval-coverage")).not.toHaveTextContent("C2");
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByLabelText(confirmLabel));
    fireEvent.click(screen.getByTestId("parent-high-risk-destructive_ops"));
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: cancelLabel }));
    expect(screen.getByTestId("parent-high-risk-secrets_credentials")).toBeChecked();
    expect(fetchPreference).toHaveBeenCalledTimes(1);
    fireEvent.click(full);
    fireEvent.click(screen.getByLabelText(confirmLabel));
    fetchPreference.mockImplementation(async () => Response.json(saved));
    fireEvent.click(save);
    await screen.findByText("Parent approval preference saved.");
    expect(JSON.parse(String(fetchPreference.mock.calls[1][1]?.body))).toEqual({
      expected_revision: "initial",
      levels,
      high_risk_categories: [],
      confirm_expansion: true,
    });
    expect(fetchPreference).toHaveBeenCalledTimes(3);
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull();
    cleanup();
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByTestId("open-advanced-parent-delegation"));
    expect(await screen.findByTestId("parent-approval-coverage")).toHaveTextContent(
      "C1, C2, C3, C4, C5",
    );
    expect(screen.getByRole("button", { name: saveLabel })).toBeDisabled();
  });

  it("supports independent high-risk multi-select, explicit empty [], reload, and revokeAll reset", async () => {
    const allHighRisk = [
      "destructive_ops",
      "external_actions",
      "secrets_credentials",
      "governance_controls",
    ] as const;
    const withHighRisk = {
      ...initialPreference,
      has_explicit_high_risk_categories: true,
      high_risk_categories: ["destructive_ops", "secrets_credentials"],
      available_high_risk_categories: [...allHighRisk],
    };
    fetchPreference.mockResolvedValueOnce(Response.json(withHighRisk));
    render(<ApprovalTimeoutSettings />);
    fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));
    const saveButton = await screen.findByRole("button", { name: saveLabel });
    await waitFor(() => expect(screen.getByTestId("parent-high-risk-section")).toBeVisible());
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).toBeChecked();
    expect(screen.getByTestId("parent-high-risk-external_actions")).not.toBeChecked();
    expect(screen.getByTestId("parent-high-risk-secrets_credentials")).toBeChecked();
    expect(screen.getByTestId("parent-high-risk-governance_controls")).not.toBeChecked();

    // Clear all -> explicit [] requires expansion confirmation and sends [].
    fireEvent.click(screen.getByTestId("parent-high-risk-clear-all"));
    const checkbox = screen.getByLabelText(confirmLabel);
    expect(saveButton).toBeDisabled();
    fireEvent.click(checkbox);
    expect(saveButton).toBeEnabled();

    const cleared = {
      ...withHighRisk,
      revision: "hr-empty",
      high_risk_categories: [],
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(cleared))
      .mockResolvedValueOnce(Response.json(cleared));
    fireEvent.click(saveButton);
    await waitFor(() =>
      expect(screen.getByTestId("parent-high-risk-saved-state")).toHaveTextContent("[]"),
    );
    const clearPatch = fetchPreference.mock.calls.find(
      ([url, init]) => url === preferencePath && init?.method === "PATCH",
    );
    expect(JSON.parse(String(clearPatch![1]!.body))).toEqual({
      expected_revision: "initial",
      high_risk_categories: [],
      confirm_expansion: true,
    });

    // Re-checking high-risk categories needs no expansion confirmation.
    fireEvent.click(screen.getByTestId("parent-high-risk-destructive_ops"));
    expect(screen.queryByTestId("parent-approval-confirm-expansion")).not.toBeInTheDocument();
    expect(saveButton).toBeEnabled();

    // Revoke all resets levels to hidden and high-risk categories to all 4.
    const revoked = {
      ...cleared,
      revision: "revoked",
      levels: { C1: "hidden", C2: "hidden", C3: "hidden", C4: "hidden", C5: "hidden" },
      high_risk_categories: [...allHighRisk],
      eligible_classes: [],
    };
    fetchPreference
      .mockResolvedValueOnce(Response.json(revoked))
      .mockResolvedValueOnce(Response.json(revoked));
    fireEvent.click(screen.getByRole("button", { name: revokeAllLabel }));
    await waitFor(() => expect(screen.getByText("All parent delegation revoked.")).toBeVisible());
    const revokePatch = fetchPreference.mock.calls.filter(
      ([url, init]) => url === preferencePath && init?.method === "PATCH",
    )[1];
    expect(JSON.parse(String(revokePatch[1]!.body))).toEqual({
      expected_revision: "hr-empty",
      levels: { C1: "hidden", C2: "hidden", C3: "hidden", C4: "hidden", C5: "hidden" },
      high_risk_categories: [...allHighRisk],
    });
  });

  it("localizes high-risk multi-select controls in Chinese", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const { ApprovalTimeoutSettings: ZhApprovalTimeoutSettings } =
      await import("./ApprovalTimeoutSettings");
    fetchPreference.mockResolvedValueOnce(
      Response.json({
        ...initialPreference,
        has_explicit_high_risk_categories: true,
        high_risk_categories: [],
        available_high_risk_categories: [
          "destructive_ops",
          "external_actions",
          "secrets_credentials",
          "governance_controls",
        ],
      }),
    );
    render(<ZhApprovalTimeoutSettings />);
    fireEvent.click(screen.getByRole("radio", { name: "Advanced" }));
    await waitFor(() => expect(screen.getByTestId("parent-high-risk-section")).toBeVisible());
    expect(screen.getByText("高危覆盖范围")).toBeVisible();
    expect(screen.getByRole("button", { name: "母会话全面代批" })).toBeEnabled();
    expect(screen.getByTestId("parent-high-risk-clear-all")).toHaveTextContent(
      "全部取消（无高危）",
    );
    expect(screen.getByTestId("parent-high-risk-select-all")).toHaveTextContent("全选高危");
    expect(screen.getByTestId("parent-high-risk-saved-state")).toHaveTextContent(
      "无高危类别（[]）",
    );
    expect(screen.getByRole("button", { name: "全部取消（无高危）" })).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentHighRiskClearAll",
    );
    expect(screen.getByTestId("parent-level-C1-approve")).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "C1 · 常规本地" })).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentLevelC1",
    );
  });

  it("attaches catalog control ids to parent approval preference controls in English", async () => {
    fetchPreference.mockResolvedValueOnce(
      Response.json({
        ...initialPreference,
        has_explicit_high_risk_categories: true,
        high_risk_categories: [],
        available_high_risk_categories: [
          "destructive_ops",
          "external_actions",
          "secrets_credentials",
          "governance_controls",
        ],
        default_offer_guidance: "Default offer.",
        default_decline_guidance: "Default decline.",
        guidance_max_chars: 2000,
      }),
    );
    const saveButton = await openParentApprovalPreference();
    expect(saveButton).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:saveParentApprovalPreference",
    );
    expect(screen.getByRole("button", { name: "All hidden" })).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentBulkHidden",
    );
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentHighRiskDestructiveOps",
    );
    expect(screen.getByTestId("parent-offer-guidance-input")).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentOfferGuidance",
    );
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveAttribute(
      "data-settings-control",
      "approval-timeout:parentDeclineGuidance",
    );
  });

  it("reveals parent decline guidance directly in Advanced and falls back to mode in Simple", async () => {
    function Harness() {
      useSettingsNavigationClock();
      return (
        <SettingsItem entry={APPROVAL_TIMEOUT_ENTRY}>
          <ApprovalTimeoutSettings />
        </SettingsItem>
      );
    }
    const target = "/settings/approvals#approval-timeout:parentDeclineGuidance";
    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });
    fetchPreference.mockResolvedValueOnce(
      Response.json({
        ...initialPreference,
        default_offer_guidance: "Default offer.",
        default_decline_guidance: "Default decline.",
        guidance_max_chars: 2000,
      }),
    );
    render(
      <MemoryRouter initialEntries={[target]}>
        <Harness />
      </MemoryRouter>,
    );
    const textarea = await screen.findByTestId("parent-decline-guidance-input");
    await waitFor(() => expect(document.activeElement).toBe(textarea));

    cleanup();
    const simplePolicy = createDefaultApprovalCardPolicy();
    simplePolicy.mode = "simple";
    writeApprovalTimeoutPreferences({ policy: simplePolicy });
    render(
      <MemoryRouter initialEntries={[target]}>
        <Harness />
      </MemoryRouter>,
    );
    const simpleMode = await screen.findByTestId("approval-policy-mode-simple");
    await waitFor(() => expect(document.activeElement).toBe(simpleMode));
    expect(readApprovalTimeoutPreferences().policy.mode).toBe("simple");
  });
});
