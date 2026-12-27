import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
  createDefaultApprovalCardPolicy,
  readApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import { ApprovalTimeoutSettings } from "./ApprovalTimeoutSettings";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

describe("ApprovalTimeoutSettings", () => {
  beforeEach(() => {
    localStorage.clear();
    ui.language = "en";
  });
  afterEach(() => {
    cleanup();
    ui.language = "en";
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
});
