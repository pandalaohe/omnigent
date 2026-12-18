import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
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

  it("defaults to 50 min, the turn stop on, and non-blocking approvals on", () => {
    render(<ApprovalTimeoutSettings />);

    expect(screen.getByLabelText("Timeout")).toHaveValue(50);
    expect(screen.getByRole("switch", { name: "Stop turn on timeout" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "Async approvals" })).toBeChecked();
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull();
  });

  it("persists a changed timeout in minutes", async () => {
    render(<ApprovalTimeoutSettings />);
    const input = screen.getByLabelText("Timeout");

    fireEvent.change(input, { target: { value: "10" } });

    await waitFor(() => expect(readApprovalTimeoutPreferences().timeoutMinutes).toBe(10));
  });

  it("lets the user disable the turn stop", async () => {
    render(<ApprovalTimeoutSettings />);
    const toggle = screen.getByRole("switch", {
      name: "Stop turn on timeout",
    });

    fireEvent.click(toggle);

    await waitFor(() => expect(readApprovalTimeoutPreferences().stopTurn).toBe(false));
  });

  it("persists switching non-blocking approvals off", async () => {
    render(<ApprovalTimeoutSettings />);
    const toggle = screen.getByRole("switch", { name: "Async approvals" });

    fireEvent.click(toggle);

    await waitFor(() => expect(readApprovalTimeoutPreferences().asyncApprovals).toBe(false));
    expect(JSON.parse(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY) ?? "null")).toEqual({
      timeoutMinutes: 50,
      stopTurn: true,
      asyncApprovals: false,
    });
  });

  it("removes the stored key when every value is back at its default", async () => {
    localStorage.setItem(
      APPROVAL_TIMEOUT_STORAGE_KEY,
      JSON.stringify({ timeoutMinutes: 10, stopTurn: false }),
    );
    render(<ApprovalTimeoutSettings />);

    fireEvent.change(screen.getByLabelText("Timeout"), { target: { value: "50" } });
    await waitFor(() => expect(readApprovalTimeoutPreferences().timeoutMinutes).toBe(50));
    fireEvent.click(screen.getByRole("switch", { name: "Stop turn on timeout" }));

    await waitFor(() => expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull());
    expect(readApprovalTimeoutPreferences()).toEqual({
      timeoutMinutes: 50,
      stopTurn: true,
      asyncApprovals: true,
    });
  });

  it("localizes visible labels and accessible names in Chinese", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const { ApprovalTimeoutSettings: ZhApprovalTimeoutSettings } =
      await import("./ApprovalTimeoutSettings");
    render(<ZhApprovalTimeoutSettings />);

    expect(screen.getByLabelText("超时时间")).toHaveValue(50);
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
});
