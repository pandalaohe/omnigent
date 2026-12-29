import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { StatusAvatar, childStatusText, childStatusTone, type ChildActivity } from "./ChildStatus";
import { childStatus } from "./subagentStatus";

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
    expect(childStatusText("waiting", "zh-CN", { background: true })).toEqual({
      label: "等待中",
      details: "后台工作运行中",
    });
    expect(childStatusText("done", "zh-CN")).toEqual({
      label: "已完成",
      details: "本轮已交付",
    });
    expect(childStatusText("done", "en")).toEqual({
      label: "Done",
      details: "Turn delivered",
    });
    expect(childStatusText("unverified", "zh-CN")).toEqual({
      label: "状态待确认",
      details: "证据不足",
    });
    expect(childStatusText("unverified", "en")).toEqual({
      label: "Unverified",
      details: "Insufficient evidence",
    });
    expect(childStatusText("disconnected", "zh-CN").label).toBe("已断开");
    expect(childStatusText("waiting", "zh-CN")).toEqual({
      label: "等待中",
      details: "正在等待，原因待确认",
    });
  });

  it("formats startup queue reasons and named peer targets without repeating labels", () => {
    expect(childStatusText("queued", "en", { queueReason: "host_load" }).details).toBe(
      "Waiting for host capacity",
    );
    expect(childStatusText("queued", "zh-CN", { queueReason: "host_load" }).details).toBe(
      "等待主机负载回落",
    );
    expect(childStatusText("queued", "en", { queueReason: "pool_full" }).details).toBe(
      "Waiting for an available slot",
    );
    expect(childStatusText("queued", "zh-CN", { queueReason: "pool_full" }).details).toBe(
      "等待可用槽位",
    );
    expect(childStatusText("queued", "en", { queueReason: "releasing" }).details).toBe(
      "Starting from queue",
    );
    expect(childStatusText("queued", "zh-CN", { queueReason: "releasing" }).details).toBe(
      "正在出队启动",
    );
    expect(childStatusText("peer", "en", { target: "worker:review" }).details).toBe(
      "Waiting for worker:review",
    );
    expect(childStatusText("peer", "zh-CN", { target: "worker:review" }).details).toBe(
      "等 worker:review 回复",
    );
    expect(
      childStatus(
        {
          id: "c_zh_bg",
          title: "worker:alpha",
          task_summary: null,
          tool: "worker",
          session_name: "alpha",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
          display_activity: { state: "waiting", background: true, observed_at_ms: 1 },
        },
        "zh-CN",
      ),
    ).toEqual({
      label: "等待中",
      activity: "waiting",
      details: "后台工作运行中",
    });
    expect(
      childStatus(
        {
          id: "c_zh_peer",
          title: "worker:alpha",
          task_summary: null,
          tool: "worker",
          session_name: "alpha",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
          display_activity: {
            state: "peer",
            reply_wait: true,
            target: "worker:review",
            observed_at_ms: 1,
          },
        },
        "zh-CN",
      ),
    ).toEqual({
      label: "等其他会话",
      activity: "peer",
      details: "等 worker:review 回复",
    });
    for (const language of ["en", "zh-CN", "ja", "ko"] as const) {
      for (const activity of ACTIVITIES) {
        const copy = childStatusText(activity, language);
        expect(copy.details).not.toBe(copy.label);
      }
    }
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
    expect(childStatusText("test-queued", "en", { ahead: -1 }).details).toBe("Waiting on tests");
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

  it("renders the label alone when details are omitted or match the label", () => {
    const { getByTestId, rerender } = render(
      <StatusAvatar activity="launching" label="Launching" />,
    );
    expect(getByTestId("subagent-status-avatar")).toHaveAttribute("aria-label", "Launching");
    expect(getByTestId("subagent-status-avatar")).toHaveAttribute("title", "Launching");
    rerender(<StatusAvatar activity="launching" label="Launching" details="Launching" />);
    expect(getByTestId("subagent-status-avatar")).toHaveAttribute("aria-label", "Launching");
    expect(getByTestId("subagent-status-avatar")).toHaveAttribute("title", "Launching");
  });
});
