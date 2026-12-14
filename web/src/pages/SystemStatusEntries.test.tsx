import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { StatusEntry } from "./SystemStatusEntries";
import type { SystemHostStatusEntry } from "@/hooks/useSystemStatus";

vi.mock("@/lib/uiLanguage", () => ({ uiLanguage: "zh-CN" }));
afterEach(cleanup);

function show(
  value: string,
  reason: string | null = null,
  presentation?: SystemHostStatusEntry["presentation"],
) {
  const entry = {
    writer: "example",
    label: "service_state",
    value,
    reason,
    presentation,
    since: "2026-12-13T00:00:00Z",
    expires_at: "2026-12-14T00:00:00Z",
  };
  return render(
    <StatusEntry entry={entry} nowMs={Date.parse("2026-12-13T03:00:00Z")} testId="sample" />,
  );
}

it("separates elapsed time, limit and alert age from a plain-text suggestion", () => {
  const reason =
    "open 1112981s > bound 9585s · user: restart worker (log /opt/work/logs/worker.log)";
  show("2 alert · inspect", reason);
  for (const label of ["告警", "12.9 天", "2 小时 40 分", "告警持续 3 小时"])
    expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText(reason)).not.toBeVisible();
  fireEvent.click(screen.getByText("查看详情"));
  expect(screen.getByText(reason)).toBeVisible();
  expect(screen.queryByRole("link")).toBeNull();
});

it.each([
  [
    "6/8 run • 129 queued • 5.0 GiB free • OOM 0/1h",
    null,
    ["6 / 8", "129", "5.0 GiB", "0 次 / 小时", "读数"],
  ],
  ["run 1 · base 2 · loan 0 · queue 0", null, ["并发额度", "运行中", "借用", "排队", "读数"]],
  ["1 alert · service", "heartbeat stale 211s > 120s", ["心跳", "3 分 31 秒", "2 分钟", "告警"]],
  ["1 alert · worker", "worker:restarts=4", ["服务重启", "4", "告警"]],
  ["unknown=ok", "open this alert log", ["待确认"]],
  ["2048 B/s", null, ["2.0 KiB/秒", "读数"]],
] as const)("formats %s without guessing a healthy state", (value, reason, labels) => {
  show(value, reason);
  for (const label of labels) expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText(value)).not.toBeVisible();
  expect(screen.queryByText("正常")).toBeNull();
});

it("uses the selected language for typed values and retains a literal suggestion", () => {
  show("alert", "old", {
    state: "ok",
    label: { en: "Queue", "zh-CN": "队列" },
    metrics: [{ label: "时长", unit: "s", value: 1112981 }],
    action: { en: "Inspect", "zh-CN": "查看 <em>日志</em>" },
  });
  expect(screen.getByText("队列")).toBeVisible();
  expect(screen.getByText("正常")).toBeVisible();
  expect(screen.getByText("12.9 天")).toBeVisible();
  fireEvent.click(screen.getByText("查看详情"));
  expect(screen.getByText(/查看 <em>日志<\/em>/)).toBeVisible();
});
