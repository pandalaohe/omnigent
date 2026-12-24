import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { StatusEntries, StatusEntry } from "./SystemStatusEntries";
import type { SystemHostStatusEntry } from "@/hooks/useSystemStatus";

vi.mock("@/lib/uiLanguage", () => ({ uiLanguage: "zh-CN" }));
afterEach(cleanup);

const nowMs = Date.parse("2026-12-13T03:00:00Z");

function report(writer: string, running: number): SystemHostStatusEntry {
  return {
    writer,
    label: "jobs",
    value: "busy",
    reason: null,
    since: null,
    expires_at: "2026-12-13T03:02:00Z",
    presentation: {
      label: writer,
      state: "warn",
      metrics: [
        { label: "Delay", value: 2, unit: "s" },
        { label: "Delay", value: 3, unit: "s" },
      ],
      action: "Check memory",
      slots: {
        schema: 1,
        base: 4,
        running,
        queued: 120,
        updated_at: "2026-12-13T02:59:48Z",
        kinds: [
          { id: "test", running: 2, queued: 120 },
          { id: "build", running: 2 },
          { id: "render", label: { en: "Render", "zh-CN": "渲染" }, running: 0, queued: 0 },
        ],
        note: { en: "19 GiB free", "zh-CN": "空闲 19 GiB" },
      },
    },
  };
}

it("features the first writer by name, keeps health separate and omits unmeasured queues", () => {
  const secondary = report("second", 4);
  secondary.presentation!.detail = "not queue head";
  render(<StatusEntries entries={[secondary, report("first", 6)]} nowMs={nowMs} />);
  expect(screen.getByText("测试池")).toBeVisible();
  expect(screen.getByText("Turbo · 超基础 +2")).toBeVisible();
  expect(screen.getAllByText("注意")).toHaveLength(2);
  expect(screen.getByText("更新于 12 秒前")).toBeVisible();
  expect(screen.getByText("空闲 19 GiB")).toBeVisible();
  expect(screen.getByText("second")).toBeVisible();
  const other = within(screen.getByTestId("host-status-entry-second"));
  expect(other.getByText("排队中，前面还有任务")).toBeVisible();
  fireEvent.click(other.getByText("查看详情"));
  expect(other.queryByText("not queue head")).toBeNull();
  const kinds = screen.getAllByRole("listitem");
  expect(kinds[0]).toHaveTextContent("测试2· 排 120");
  expect(kinds[1]).toHaveTextContent(/^构建2$/);
  expect(kinds[2]).toHaveTextContent("渲染0· 排 0");
  fireEvent.click(screen.getAllByText("查看详情")[0]);
  expect(screen.getByText("first")).toBeVisible();
  expect(screen.getAllByText(/Check memory/)[0]).toBeVisible();
});

it("keeps slot metrics visible and uses a generic message for an unknown wait reason", () => {
  const entry = report("worker", 6);
  entry.since = "2026-12-13T00:00:00Z";
  entry.reason = "Under pressure";
  render(<StatusEntries entries={[entry]} nowMs={nowMs} />);

  expect(screen.getAllByText("Delay", { selector: "dt" })).toHaveLength(2);
  expect(screen.getByText("2 秒", { selector: "dd" })).toBeVisible();
  expect(screen.getByText("3 秒", { selector: "dd" })).toBeVisible();
  expect(screen.getByText("已持续 3 小时")).toBeVisible();
  expect(screen.getByText("更新于 12 秒前")).toBeVisible();
  expect(screen.getByText("等待测试池放行")).toBeVisible();
  expect(screen.queryByText("Under pressure")).toBeNull();
  expect(screen.getByText(/Check memory/)).not.toBeVisible();
  fireEvent.click(screen.getByText("查看详情"));
  expect(screen.queryByText("Under pressure")).toBeNull();
  expect(screen.getByText(/Check memory/)).toBeVisible();
});

it("translates the host's queue-position reason without showing its diagnostic suffix", () => {
  const entry = {
    ...report("worker", 2),
    value: "run 2 · base 2 · loan 0 · queue 2",
    reason: "not queue head · P 75% · mem 6.1G",
    presentation: null,
  };
  render(<StatusEntries entries={[entry]} nowMs={nowMs} />);
  expect(screen.getByText("排队中，前面还有任务")).toBeVisible();
  fireEvent.click(screen.getByText("查看详情"));
  expect(screen.queryByText(/not queue head|mem 6\.1G/)).toBeNull();
});

it("stays at normal speed at base and keeps the empty slot when the report expires", () => {
  const view = render(<StatusEntries entries={[report("jobs", 4)]} nowMs={nowMs} />);
  expect(screen.queryByText(/Turbo/)).toBeNull();
  expect(screen.getByText("注意")).toBeVisible();
  view.rerender(<StatusEntries entries={[]} nowMs={nowMs} />);
  expect(screen.getByText("测试池")).toBeVisible();
  expect(screen.getAllByText("暂无上报")).toHaveLength(2);
  const emptyPool = within(screen.getByText("测试池").parentElement!);
  expect(emptyPool.getAllByText("—")).toHaveLength(4);
});

it("shows only reported test counts and the pause reason in either admission mode", () => {
  const legacy = {
    ...report("test-reporter", 0),
    label: "batch_queue",
    value: "4/9 run · 7 queued · 12 GiB free · OOM 1/1h · maintenance",
    reason: "index-mismatch 1; slots-full",
    presentation: null,
  };
  const view = render(
    <StatusEntries entries={[legacy]} nowMs={nowMs} testIdPrefix="server-status" />,
  );
  const pool = within(screen.getByTestId("server-test-pool"));
  expect(pool.getByText("4", { selector: "dd" })).toBeVisible();
  expect(pool.getByText("7", { selector: "dd" })).toBeVisible();
  expect(pool.getByText("等待空闲坑位")).toBeVisible();
  expect(
    [...pool.getByText("运行中", { selector: "dt" }).closest("dl")!.querySelectorAll("dt")].map(
      (element) => element.textContent,
    ),
  ).toEqual(["运行中", "排队", "基础", "借用"]);
  expect(pool.getAllByText("—")).toHaveLength(2);
  expect(pool.queryByText(/4\/9|index-mismatch|slots-full/)).toBeNull();
  fireEvent.click(pool.getByText("查看详情"));
  expect(pool.getByText("12 GiB")).toBeVisible();
  expect(pool.getByText("1 次 / 小时")).toBeVisible();
  fireEvent.click(pool.getByText("查看详情"));
  const measured: SystemHostStatusEntry = {
    ...legacy,
    value: "cannot parse opaque report",
    reason: "CPU budget reached",
    presentation: {
      label: "Test pool",
      state: "warn",
      metrics: [
        { label: "Running", unit: "count", value: 2 },
        { label: "Queued", unit: "count", value: 3 },
        { label: "CPU pause threshold", unit: "count", value: 19 },
      ],
    },
  };
  view.rerender(<StatusEntries entries={[measured]} nowMs={nowMs} testIdPrefix="server-status" />);
  expect(pool.getByText("2", { selector: "dd" })).toBeVisible();
  expect(pool.getByText("3", { selector: "dd" })).toBeVisible();
  expect(pool.getByText("等待 CPU 负载回落")).toBeVisible();
  expect(pool.queryByText("CPU budget reached")).toBeNull();
  fireEvent.click(pool.getByText("查看详情"));
  expect(pool.getByText("19", { selector: "dd" })).toBeVisible();
  view.rerender(<StatusEntries entries={[]} nowMs={nowMs} testIdPrefix="server-status" />);
  expect(screen.getByText("测试池")).toBeVisible();
  expect(screen.getAllByText("暂无上报")).toHaveLength(2);
});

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
  ["run 1 · base 2 · loan 0 · queue 0", null, ["测试池", "运行中", "借用", "排队", "读数"]],
  [
    "1 alert · service",
    "heartbeat stale 211s > 120s",
    ["主机监控", "3 分 31 秒", "2 分钟", "告警"],
  ],
  ["1 alert · worker", "worker:restarts=4", ["主机监控", "4", "告警"]],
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

it("keeps compact 4-column test pool counts distinct from wider 3-metric and 4-metric blocks", () => {
  const poolWithFourExtra = report("worker", 4);
  poolWithFourExtra.presentation = {
    ...poolWithFourExtra.presentation!,
    metrics: [
      { label: "Free headroom", value: 25, unit: "GiB" },
      { label: "Stop threshold", value: 30, unit: "GiB" },
      { label: "Host free memory", value: 40, unit: "GiB" },
      { label: "OOM kills (1h)", value: 0, unit: "count" },
    ],
  };
  const { container } = render(
    <div>
      <StatusEntries entries={[poolWithFourExtra]} nowMs={nowMs} />
      <StatusEntry
        entry={{
          writer: "host-watch",
          label: "host_watch",
          value: "2 alerts",
          reason: null,
          since: null,
          expires_at: "2026-12-14T00:00:00Z",
          presentation: {
            label: "主机监控",
            state: "alert",
            metrics: [
              { label: "告警", unit: "count", value: 2 },
              { label: "单元重启", unit: "count", value: 2 },
              { label: "内存耗尽（1 小时）", unit: "count", value: 0 },
            ],
          },
        }}
        nowMs={nowMs}
        testId="three-metrics"
      />
    </div>,
  );
  const poolDls = container.querySelectorAll('[data-status-row="work-slots"] dl');
  expect(poolDls).toHaveLength(2);
  expect(poolDls[0]).toHaveClass("grid-cols-2", "@[21rem]/status:grid-cols-4");
  expect(poolDls[1]).toHaveClass("grid-cols-2", "@[30rem]/status:grid-cols-4");
  expect(poolDls[1]).not.toHaveClass("@[21rem]/status:grid-cols-4");
  const threeMetrics = screen.getByTestId("three-metrics").querySelector("dl")!;
  expect(threeMetrics).toHaveClass("grid-cols-2", "@[22rem]/status:grid-cols-3");
});
