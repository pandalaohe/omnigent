import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { StatusAvatar, childStatusText, childStatusTone, type ChildActivity } from "./ChildStatus";

afterEach(() => {
  cleanup();
});

const ICON_CLASS: Record<ChildActivity, string> = {
  working: "lucide-loader-circle",
  "test-queued": "lucide-hourglass",
  testing: "lucide-flask-conical",
  parent: "lucide-arrow-up-to-line",
  peer: "lucide-messages-square",
  awaiting: "lucide-circle-question-mark",
  idle: "lucide-coffee",
  failed: "lucide-circle-alert",
  done: "lucide-check",
  launching: "lucide-loader-circle",
  disconnected: "lucide-unplug",
  unverified: "lucide-circle-question-mark",
  cancelled: "lucide-circle-alert",
  waiting: "lucide-circle-question-mark",
  pending: "lucide-messages-square",
  queued: "lucide-hourglass",
};

const ACTIVITIES = Object.keys(ICON_CLASS) as ChildActivity[];

describe("childStatusText", () => {
  it("keeps the nine primary labels in order, with concise English and exact Chinese", () => {
    const primary: ChildActivity[] = [
      "working",
      "test-queued",
      "testing",
      "parent",
      "peer",
      "awaiting",
      "idle",
      "failed",
      "done",
    ];
    expect(primary.map((activity) => childStatusText(activity, "en").label)).toEqual([
      "Working",
      "Tests queued",
      "Testing",
      "Parent reply",
      "Peer reply",
      "Needs response",
      "Idle",
      "Failed",
      "Done",
    ]);
    expect(primary.map((activity) => childStatusText(activity, "zh-CN").label)).toEqual([
      "执行中",
      "测试排队",
      "测试中",
      "等母会话",
      "等其他会话",
      "等你回复",
      "空闲",
      "异常停止",
      "已完成",
    ]);
  });

  it("distinguishes waiting from unverified in Chinese even without the status label", () => {
    expect(childStatusText("waiting", "zh-CN", { test: "waiting" }).details).toBe("等测试结果");
    expect(childStatusText("unverified", "zh-CN")).toEqual({
      label: "状态待确认",
      details: "原因待确认",
    });
    expect(childStatusText("disconnected", "zh-CN").label).toBe("已断开");
    expect(childStatusText("waiting", "zh-CN")).toEqual({
      label: "等待中",
      details: "正在等待，原因待确认",
    });
  });

  it.each(ACTIVITIES)(
    "provides non-empty, localized Japanese and Korean copy for %s",
    (activity) => {
      const en = childStatusText(activity, "en");
      const ja = childStatusText(activity, "ja");
      const ko = childStatusText(activity, "ko");
      expect(ja.label).not.toBe(en.label);
      expect(ja.details).not.toBe(en.details);
      expect(ko.label).not.toBe(en.label);
      expect(ko.details).not.toBe(en.details);
      expect(ja.label).not.toBe(ko.label);
    },
  );

  it("falls back to English for unsupported languages", () => {
    expect(childStatusText("working", "fr")).toEqual(childStatusText("working", "en"));
  });

  it("describes parallel work and test rank alongside confirmed working", () => {
    expect(childStatusText("working", "en", { needsResponse: true }).details).toBe(
      "Needs response",
    );
    expect(childStatusText("working", "en", { test: "running" }).details).toBe("Tests running");
    expect(
      childStatusText("working", "en", { needsResponse: true, test: "queued", ahead: 3 }).details,
    ).toBe("Needs response · Tests queued · #3 ahead");
    expect(childStatusText("working", "zh-CN", { needsResponse: true }).details).toBe("需回复");
    expect(childStatusText("test-queued", "en", { ahead: 2 }).details).toContain("#2");
    expect(childStatusText("working", "en", { test: "waiting" }).details).toBe("Waiting on tests");
  });
});

describe("childStatusTone", () => {
  it("keeps waiting and pending neutral like unverified, with yellow reserved for awaiting", () => {
    expect(childStatusTone("waiting")).toBe(childStatusTone("unverified"));
    expect(childStatusTone("pending")).toBe(childStatusTone("unverified"));
    expect(childStatusTone("awaiting")).not.toBe(childStatusTone("unverified"));
    expect(childStatusTone("awaiting")).not.toBe(childStatusTone("done"));
  });
});

describe("StatusAvatar", () => {
  it.each(ACTIVITIES)(
    "renders %s with its exact glyph, accessible title, and motion-safe spin only for working",
    (activity) => {
      const { label, details } = childStatusText(activity, "en");
      const { container, getByTestId } = render(
        <StatusAvatar activity={activity} label={label} details={details} />,
      );
      const tile = getByTestId("subagent-status-avatar");
      expect(tile).toHaveAttribute("data-activity", activity);
      expect(tile).toHaveAttribute("aria-label", `${label}: ${details}`);
      expect(tile).toHaveAttribute("title", `${label}: ${details}`);
      const icon = container.querySelector("svg");
      expect(icon).not.toBeNull();
      expect(icon).toHaveClass(ICON_CLASS[activity]);
      if (activity === "working") {
        expect(icon).toHaveClass("motion-safe:animate-spin");
      } else {
        expect(icon).not.toHaveClass("motion-safe:animate-spin");
      }
    },
  );

  it("renders the label alone when details are omitted", () => {
    const { getByTestId } = render(<StatusAvatar activity="launching" label="Launching" />);
    const tile = getByTestId("subagent-status-avatar");
    expect(tile).toHaveAttribute("aria-label", "Launching");
    expect(tile).toHaveAttribute("title", "Launching");
  });
});
