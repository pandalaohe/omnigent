import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PermissionReviewerSettings } from "./PermissionReviewerSettings";
import { interfaceText } from "@/lib/interfaceText";
import interfaceEnglish from "@/lib/locales/interface.en.json";
import interfaceChinese from "@/lib/locales/interface.zh-CN.json";
import * as reviewerApi from "@/lib/permissionReviewerApi";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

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
    ui.language = "en";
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

  it("explains what the reviewer covers, the unconfigured consequence, the suggested model, and the toggle", async () => {
    vi.mocked(reviewerApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        enabled: false,
        connection: "",
        row: "",
        model: "",
        status: "not_configured",
        status_label: "未配置",
        providers: [],
      }),
    );
    renderSettings("/settings/general#auto-reviewer");

    expect(await screen.findByTestId("permission-reviewer-intro")).toHaveTextContent(
      "It applies only to Pi's Auto mode and Antigravity's Omni auto; Claude and Codex keep their official rules.",
    );
    expect(screen.getByTestId("permission-reviewer-unconfigured-consequence")).toHaveTextContent(
      "Risky calls go straight to an approval card for you; nothing is auto-allowed.",
    );
    expect(screen.getByTestId("permission-reviewer-recommended-model")).toHaveTextContent(
      "Recommended model: ark-seed-2.0-mini-nothink (offline bench: 20/20 correct, 0.93 s p50). A hint only; it is not preselected.",
    );
    expect(screen.getByText("Enable auto reviewer")).toBeVisible();
    const toggle = screen.getByRole("switch");
    expect(toggle).not.toBeChecked();
    expect(screen.getByRole("link", { name: "Model providers" })).toBeVisible();

    // The recommended model is only a hint: saving without a pick stays unconfigured.
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-test-result")).toHaveTextContent(
        "Select a provider and model first.",
      );
    });
    fireEvent.click(screen.getByRole("button", { name: "Save reviewer settings" }));
    await waitFor(() => {
      expect(reviewerApi.savePermissionReviewerSettings).toHaveBeenCalledWith(
        expect.objectContaining({ enabled: false, connection: "", row: "", model: "" }),
      );
    });
  });

  it("renders the reviewer section in Chinese without English copy", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const zhApi = await import("@/lib/permissionReviewerApi");
    vi.mocked(zhApi.getPermissionReviewerSettings).mockResolvedValue(
      makeResponse({
        enabled: false,
        connection: "",
        row: "",
        model: "",
        status: "not_configured",
        status_label: "未配置",
        providers: [],
      }),
    );
    const { MemoryRouter: ZhMemoryRouter } = await import("react-router-dom");
    const { PermissionReviewerSettings: ZhPermissionReviewerSettings } =
      await import("./PermissionReviewerSettings");
    render(
      <ZhMemoryRouter initialEntries={["/settings/general#auto-reviewer"]}>
        <ZhPermissionReviewerSettings />
      </ZhMemoryRouter>,
    );

    const section = await screen.findByTestId("permission-reviewer-settings");
    await waitFor(() => {
      expect(screen.getByTestId("permission-reviewer-test-result")).toHaveTextContent(
        "请先选择提供商和模型。",
      );
    });
    expect(screen.getByText("启用自动审查员")).toBeVisible();
    expect(screen.getByRole("switch", { name: "启用自动审查员" })).toBeVisible();
    expect(screen.getByTestId("permission-reviewer-intro")).toHaveTextContent(
      "只用于 Pi 的「自动」档和 Antigravity 的 Omni auto；Claude、Codex 走各自的官方规则。",
    );
    expect(screen.getByTestId("permission-reviewer-unconfigured-consequence")).toHaveTextContent(
      "危险操作会直接弹审批卡给你，不会自动放行。",
    );
    expect(screen.getByTestId("permission-reviewer-recommended-model")).toHaveTextContent(
      "推荐模型：ark-seed-2.0-mini-nothink（离线基准 20 次全判对，p50 0.93 秒）。这只是提示，不会自动选中。",
    );
    expect(screen.getByRole("link", { name: "模型提供商" })).toBeVisible();
    expect(screen.getByText(/请先在「模型提供商」中添加一个提供商。/)).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Enable auto reviewer" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Model providers" })).toBeNull();
    expect(section).not.toHaveTextContent("Approvals & Questions");
    expect(section).not.toHaveTextContent("Model providers");
  });

  it("localizes the Approvals & Questions group title", () => {
    ui.language = "zh-CN";
    expect(interfaceText("approvalsQuestionsTitle")).toBe("审批与提问");
  });

  it("keeps the zh-CN and en interface locale key sets aligned", () => {
    expect(Object.keys(interfaceChinese).sort()).toEqual(Object.keys(interfaceEnglish).sort());
    const localizedKeys: (keyof typeof interfaceEnglish)[] = [
      "approvalsQuestionsTitle",
      "reviewerIntro",
      "reviewerUnconfiguredConsequence",
      "reviewerModelRecommendedHint",
      "reviewerEnableLabel",
      "reviewerManageProviders",
      "reviewerNoProvidersHint",
      "approvalTimeoutLabel",
      "approvalTimeoutEntryDescription",
      "approvalTimeoutStopLabel",
      "approvalTimeoutAsyncLabel",
      "approvalTimeoutNoteAsyncOn",
      "approvalTimeoutNoteAsyncOff",
      "approvalTimeoutNoteRange",
      "approvalTimeoutMinutesUnit",
      "approvalAdviceOff",
      "approvalAdviceUnavailable",
      "approvalAdviceExplanationOnly",
      "approvalWaitingParent",
      "approvalParentCanRecommend",
      "approvalParentIncomplete",
      "settingsHelpAbout",
    ];
    for (const key of localizedKeys) {
      expect(interfaceChinese[key], key).toBeTruthy();
      expect(interfaceChinese[key], key).not.toBe(interfaceEnglish[key]);
    }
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
