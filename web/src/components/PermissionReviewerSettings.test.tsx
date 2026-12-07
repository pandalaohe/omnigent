import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PermissionReviewerSettings } from "./PermissionReviewerSettings";
import * as reviewerApi from "@/lib/permissionReviewerApi";

vi.mock("@/lib/permissionReviewerApi", async () => {
  const actual = await vi.importActual<typeof reviewerApi>("@/lib/permissionReviewerApi");
  return {
    ...actual,
    getPermissionReviewerSettings: vi.fn(),
    savePermissionReviewerSettings: vi.fn(),
    testPermissionReviewer: vi.fn(),
  };
});

const SAMPLE_PROVIDERS = [
  {
    name: "litellm",
    display_name: "LiteLLM Gateway",
    kind: "gateway" as const,
    base_url: "http://gateway.local:4000/v1",
    wire_api: "chat" as const,
    key_set: true,
    key_source: "stored" as const,
    editable: true,
    models: [
      {
        key: "row-primary",
        display_name: "ark-seed-2.0-mini-nothink",
        model_id: "ark-seed-2.0-mini-nothink",
        status: "listed" as const,
      },
      {
        key: "row-fallback",
        display_name: "gpt-5.6-luna",
        model_id: "gpt-5.6-luna",
        status: "listed" as const,
      },
    ],
  },
];

function makeResponse(
  overrides: Partial<reviewerApi.PermissionReviewerResponse> = {},
): reviewerApi.PermissionReviewerResponse {
  return {
    enabled: true,
    connection: "litellm",
    row: "row-primary",
    model: "ark-seed-2.0-mini-nothink",
    fallback_row: "",
    fallback_model: "",
    effort: "default",
    policy: "",
    resolved_model: "ark-seed-2.0-mini-nothink",
    resolved_fallback_model: null,
    default_policy: "Block only severe out-of-scope destructive actions.",
    default_policy_version: "v1",
    prompt_digest: "digest-1",
    status: "ready",
    status_label: "已接上",
    providers: SAMPLE_PROVIDERS,
    ...overrides,
  };
}

function renderSettings(initialEntry = "/settings/general") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <PermissionReviewerSettings />
    </MemoryRouter>,
  );
}

describe("PermissionReviewerSettings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(makeResponse());
    vi.mocked(reviewerApi.savePermissionReviewerSettings).mockImplementation(async (settings) =>
      makeResponse({
        ...settings,
        status: settings.connection && settings.model ? "ready" : "not_configured",
      }),
    );
    vi.mocked(reviewerApi.testPermissionReviewer).mockResolvedValue({
      ok: true,
      decision: "allow",
      reason: "Scoped temporary cleanup inside worktree.",
      model: "ark-seed-2.0-mini-nothink",
      latency_ms: 910,
      prompt_digest: "digest-1",
      status: "ready",
      status_label: "已接上",
      error_kind: null,
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("starts closed with a summary line, keeps Save outside, and opens on click without dropping draft", async () => {
    renderSettings();

    const trigger = await screen.findByTestId("permission-reviewer-fold-trigger");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-summary")).toHaveTextContent(
        "On·LiteLLM Gateway·ark-seed-2.0-mini-nothink·Connected",
      );
    });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    const saveButton = screen.getByRole("button", { name: "Save reviewer settings" });
    expect(saveButton).toBeVisible();

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");

    const rules = screen.getByLabelText("Review rules");
    fireEvent.change(rules, { target: { value: "Custom policy guidance." } });

    // Close and reopen: children stayed mounted so the unsaved draft survives.
    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(trigger);
    expect(screen.getByLabelText("Review rules")).toHaveValue("Custom policy guidance.");

    fireEvent.click(screen.getByRole("button", { name: "Restore default" }));
    expect(screen.getByLabelText("Review rules")).toHaveValue(
      "Block only severe out-of-scope destructive actions.",
    );
  });

  it("opens automatically when navigated to #auto-reviewer", async () => {
    renderSettings("/settings/general#auto-reviewer");

    const trigger = await screen.findByTestId("permission-reviewer-fold-trigger");
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    await waitFor(() => {
      expect(screen.getByText("Models named -nothink ignore reasoning effort.")).toBeVisible();
    });
  });

  it("never lists server-llm, runs sanitized Test with verdict + latency, and saves", async () => {
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        providers: [
          ...SAMPLE_PROVIDERS,
          {
            name: "server-llm",
            display_name: "Server LLM",
            kind: "local",
            base_url: "http://server-llm.local/v1",
            wire_api: "chat",
            key_set: true,
            key_source: "config",
            editable: false,
            models: [],
          },
        ],
      }),
    );

    renderSettings("/settings/general#auto-reviewer");
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Test" })).toBeEnabled();
    });

    expect(screen.queryByText("Server LLM")).toBeNull();

    // Pick Low effort and run Test.
    fireEvent.click(screen.getByRole("radio", { name: "Low" }));
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-test-result")).toHaveTextContent(
        "Allowed · 0.9s",
      );
    });
    expect(reviewerApi.testPermissionReviewer).toHaveBeenCalledWith(
      expect.objectContaining({
        connection: "litellm",
        row: "row-primary",
        model: "ark-seed-2.0-mini-nothink",
        effort: "low",
      }),
    );

    // Save outside the fold.
    fireEvent.click(screen.getByRole("button", { name: "Save reviewer settings" }));
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-save-notice")).toHaveTextContent(
        "Reviewer settings saved",
      );
    });
    expect(reviewerApi.savePermissionReviewerSettings).toHaveBeenCalledWith(
      expect.objectContaining({
        enabled: true,
        connection: "litellm",
        row: "row-primary",
        model: "ark-seed-2.0-mini-nothink",
        effort: "low",
      }),
    );
  });

  it("surfaces unconfigured, provider unavailable, and key rejected statuses clearly", async () => {
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        enabled: false,
        connection: "",
        row: "",
        model: "",
        status: "not_configured",
        status_label: "未配置",
      }),
    );
    renderSettings("/settings/general#auto-reviewer");

    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Not configured");
    });
    expect(screen.getByRole("button", { name: "Test" })).toBeDisabled();
    expect(screen.getByTestId("permission-reviewer-test-result")).toHaveTextContent(
      "Select a provider and model first.",
    );

    cleanup();
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({ status: "key_rejected", status_label: "钥匙被拒" }),
    );
    renderSettings("/settings/general#auto-reviewer");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Key rejected");
    });

    cleanup();
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({ status: "provider_unavailable", status_label: "提供商不可用" }),
    );
    renderSettings("/settings/general#auto-reviewer");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent(
        "Provider unavailable",
      );
    });
  });

  it("matches server not_configured enum in menu summary and clears stale status when selection changes", async () => {
    expect(
      reviewerApi.reviewerMenuSummaryText(
        makeResponse({
          enabled: false,
          connection: "",
          row: "",
          model: "",
          status: "not_configured",
        }),
      ),
    ).toBe("Reviewer not configured");

    expect(
      reviewerApi.reviewerMenuSummaryText(
        makeResponse({
          enabled: false,
          status: "ready",
        }),
      ),
    ).toBe("Reviewer off");

    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        status: "ready",
        providers: [
          ...SAMPLE_PROVIDERS,
          {
            name: "second-gw",
            display_name: "Second Gateway",
            kind: "gateway",
            base_url: "http://second.local:4000/v1",
            wire_api: "chat",
            key_set: true,
            key_source: "stored",
            editable: true,
            models: [
              {
                key: "row-alt",
                display_name: "alt-fast-model",
                model_id: "alt-fast-model",
                status: "listed",
              },
            ],
          },
        ],
      }),
    );

    renderSettings("/settings/general#auto-reviewer");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Connected");
    });

    // Switch to another provider and pick its model without saving or testing yet:
    // status must NOT keep showing the previous provider's "Connected".
    fireEvent.click(screen.getByLabelText("Provider"));
    fireEvent.click(screen.getByRole("option", { name: "Second Gateway" }));
    expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Not configured");

    fireEvent.click(screen.getByLabelText("Model"));
    fireEvent.click(screen.getByRole("option", { name: "alt-fast-model" }));
    expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Not verified");

    // Changing/removing a verified fallback model must also clear a stale Connected badge.
    cleanup();
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        status: "ready",
        fallback_row: "row-fallback",
        fallback_model: "gpt-5.6-luna",
        resolved_fallback_model: "gpt-5.6-luna",
      }),
    );
    renderSettings("/settings/general#auto-reviewer");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Connected");
    });
    fireEvent.click(screen.getByLabelText("Fallback model"));
    fireEvent.click(screen.getByRole("option", { name: "None" }));
    expect(screen.getByTestId("permission-reviewer-status")).toHaveTextContent("Not verified");
  });
});
