import { FlaskConicalIcon, HammerIcon, LayersIcon, ZapIcon } from "lucide-react";
import { useMemo } from "react";
import {
  StatusBadge,
  StatusBlock,
  StatusDetails,
  StatusMetrics,
  type StatusMetric,
  type StatusTone,
} from "@/components/StatusBlock";
import type { StatusPresentation, SystemHostStatusEntry, WorkSlots } from "@/hooks/useSystemStatus";
import { statusBytes, statusDuration, statusText as text } from "@/lib/statusFormat";
import { uiLanguage } from "@/lib/uiLanguage";
import { cn } from "@/lib/utils";

function localized(value: StatusPresentation["label"]) {
  return typeof value === "string"
    ? value
    : (value[uiLanguage] ?? value.en ?? value["zh-CN"] ?? "");
}

function formatMetric({ value, unit }: StatusPresentation["metrics"][number]) {
  if (unit === "s") return statusDuration(value);
  if (unit === "B") return statusBytes(value);
  if (unit === "B/s") return statusBytes(value) + text("/s", "/秒");
  const number = value.toLocaleString(uiLanguage, { maximumFractionDigits: 3 });
  if (unit === "count") return number;
  if (unit === "%") return number + "%";
  return number + " " + unit;
}

interface Reading {
  title: string;
  state: StatusTone;
  metrics: StatusMetric[];
}

const LEGACY_WORK_SLOTS =
  /^run (\d+)\s*[·•]\s*base (\d+)\s*[·•]\s*loan (\d+)\s*[·•]\s*queue (\d+)$/i;
const LEGACY_TEST_QUEUE =
  /^(?<running>\d+)(?:\/(?<capacity>\d+))? (?:run|running)(?:\s*[·•]\s*(?<queued>\d+) queued)?(?:\s*[·•]\s*(?<free>\d+(?:\.\d+)?) GiB free)?(?:\s*[·•]\s*OOM (?<oom>\d+)\/1h)?(?=\s*[·•]|$)/i;
const RUNNING_LABELS = ["running", "运行", "运行中"];
const QUEUED_LABELS = ["queued", "排队"];
const BASE_LABELS = ["base", "基础"];
const BORROWED_LABELS = ["borrowed", "loans", "借用"];
const CAPACITY_LABELS = ["capacity", "容量"];
const TEST_POOL_TITLE = text("Test pool", "测试池");

type LegacyPool =
  | { kind: "slots"; running: string; queued: string; base: string; borrowed: string }
  | {
      kind: "queue";
      running: string;
      capacity?: string;
      queued?: string;
      free?: string;
      oom?: string;
    };

function readLegacyPool(value: string): LegacyPool | undefined {
  const slots = value.match(LEGACY_WORK_SLOTS);
  if (slots) {
    const [, running, base, borrowed, queued] = slots;
    return { kind: "slots", running, queued, base, borrowed };
  }
  const queue = value.match(LEGACY_TEST_QUEUE)?.groups;
  if (!queue || (queue.capacity === undefined && queue.queued === undefined)) return undefined;
  const { running, capacity, queued, free, oom } = queue;
  return { kind: "queue", running, capacity, queued, free, oom };
}

function reportedLabel(label: StatusPresentation["label"]): string {
  return (typeof label === "string" ? label : (label.en ?? localized(label))).trim().toLowerCase();
}

function reportsQueue(entry: SystemHostStatusEntry, legacy?: LegacyPool): boolean {
  if (entry.presentation?.slots) return false;
  if (legacy?.kind === "queue") return true;
  const labels = new Set(
    entry.presentation?.metrics
      .filter(({ unit }) => unit === "count")
      .map(({ label }) => reportedLabel(label)),
  );
  return (
    RUNNING_LABELS.some((label) => labels.has(label)) &&
    QUEUED_LABELS.some((label) => labels.has(label))
  );
}

function legacyQueueMetrics(
  queue: Extract<LegacyPool, { kind: "queue" }>,
  reportedLabels: ReadonlySet<string> = new Set(),
): StatusMetric[] {
  const metrics: StatusMetric[] = [];
  if (
    queue.free !== undefined &&
    !["free memory", "空闲内存"].some((name) => reportedLabels.has(name))
  ) {
    metrics.push([text("Free", "可用"), queue.free + " GiB"]);
  }
  if (
    queue.oom !== undefined &&
    !["oom kills (1h)", "内存耗尽（1 小时）"].some((name) => reportedLabels.has(name))
  ) {
    metrics.push([text("Out of memory", "内存耗尽"), queue.oom + text(" in 1 h", " 次 / 小时")]);
  }
  return metrics;
}

function testPoolWaitReason(reported: string | null | undefined): string | undefined {
  const reason = reported
    ?.toLowerCase()
    .split(/[·;]/)
    .map((part) => part.trim())
    .find(
      (part) =>
        part &&
        !/^(?:idle|ready|index-mismatch \d+|p \d+%|mem \d+(?:\.\d+)?g|swap (?:quiet|\d+%)|(?:raw|promoted|suspect) \d+|cleaned [\da-f]+ \([^)]*\))$/.test(
          part,
        ),
    );
  if (!reason) return undefined;
  if (reason === "not queue head") return text("Queued behind other tasks", "排队中，前面还有任务");
  if (/^(?:at max|slots-full|waiting for capacity)$/.test(reason))
    return text("Waiting for a free slot", "等待空闲坑位");
  if (/^(?:settle wait|loan wait \d+[smh])$/.test(reason))
    return text("Waiting for host load to settle", "等待主机负载稳定");
  if (reason === "live_play")
    return text("Waiting for full-screen activity to end", "等待全屏活动结束");
  if (
    /^(?:cpu(?: queue| budget reached)?|fn-(?:cpu-(?:budget|pressure(?:-recheck)?)|measured-pool-cpu))$/.test(
      reason,
    )
  )
    return text("Waiting for CPU load to ease", "等待 CPU 负载回落");
  if (
    /^(?:memory(?: warn| critical| budget reached)?|swap|fn-(?:memory-(?:budget|pressure(?:-recheck)?)|headroom|measured-(?:host|pool)-memory))$/.test(
      reason,
    )
  )
    return text("Waiting for memory pressure to ease", "等待内存压力缓解");
  if (/^load (?:heavy_hold|new_session_hold)$/.test(reason))
    return text("Waiting for host load to fall", "等待主机负载回落");
  if (/^(?:paused|install-drain)(?::|$)/.test(reason))
    return text("The test pool is paused", "测试池暂缓接收任务");
  if (
    /^(?:inputs stale|counts unknown|load unknown|fn-measured-stale|fn-(?:cpu|memory)-pressure-unreadable)$/.test(
      reason,
    )
  )
    return text("Waiting for a fresh resource reading", "等待资源读数更新");
  return text("Waiting for the test pool to admit queued tasks", "等待测试池放行");
}

function testPoolDetailReason(
  detail: StatusPresentation["detail"],
  waiting: boolean,
): string | undefined {
  // Localized descriptions can also describe an idle pool or an unrelated alert.
  return detail && (waiting || typeof detail === "string")
    ? testPoolWaitReason(reportedLabel(detail))
    : undefined;
}

// Only recognize complete measurement shapes. Never search commands or paths for status words.
function legacyReading({ label, value, reason }: SystemHostStatusEntry): Reading {
  const title = /^[\p{L}\p{N} .-]+$/u.test(label) ? label : text("External status", "外部状态");
  const metrics: StatusMetric[] = [];
  const alert = value.match(/^([1-9]\d*) alerts?(?:\s*[·•]\s*(.+))?$/i);
  if (alert) {
    const alertTitle = text("Host monitoring", "主机监控");
    metrics.push([text("Alerts", "告警数"), alert[1]]);
    const head = reason?.split(/[·•;]/, 1)[0]?.trim() ?? "";
    const timing = head.match(/^(open|heartbeat stale) (\d+)s\s*>\s*(?:bound )?(\d+)s$/i);
    if (timing) {
      const heartbeat = timing[1].toLowerCase() === "heartbeat stale";
      metrics.push(
        [
          heartbeat ? text("Last heartbeat", "未收到心跳") : text("Elapsed", "已运行"),
          statusDuration(Number(timing[2])),
        ],
        [text("Limit", "上限"), statusDuration(Number(timing[3]))],
      );
      return {
        title: alertTitle,
        state: "alert",
        metrics,
      };
    }
    const restarts = head.match(/^([\w.-]+):restarts=(\d+)$/);
    if (restarts) {
      metrics.push(
        [text("Service", "服务"), restarts[1]],
        [text("Restarts", "重启次数"), restarts[2]],
      );
      return { title: alertTitle, state: "alert", metrics };
    }
    return { title: alertTitle, state: "alert", metrics };
  }
  const pool = readLegacyPool(value);
  if (pool?.kind === "slots") {
    return {
      title: TEST_POOL_TITLE,
      state: "info",
      metrics: [
        [text("Running", "运行中"), pool.running],
        [text("Base", "基础"), pool.base],
        [text("Borrowed", "借用"), pool.borrowed],
        [text("Queued", "排队"), pool.queued],
      ],
    };
  }
  if (pool?.kind === "queue") {
    const running =
      pool.capacity === undefined ? pool.running : `${pool.running} / ${pool.capacity}`;
    metrics.push([text("Running", "运行中"), running]);
    if (pool.queued !== undefined) metrics.push([text("Queued", "排队"), pool.queued]);
    metrics.push(...legacyQueueMetrics(pool));
    return { title: text("Queue", "队列"), state: "info", metrics };
  }
  const measurement = value.match(/^(\d+(?:\.\d+)?)\s*(s|B|B\/s|MiB|GiB|%)$/);
  if (measurement) {
    const [, number, unit] = measurement;
    metrics.push([
      text("Value", "数值"),
      formatMetric({
        label,
        value: Number(number),
        unit: unit as StatusPresentation["metrics"][number]["unit"],
      }),
    ]);
  }
  const state = value.toLowerCase();
  if (state === "ok" || state === "warn" || state === "alert") return { title, state, metrics };
  return { title, state: metrics.length ? "info" : "unknown", metrics };
}

function reading(entry: SystemHostStatusEntry): Reading {
  const display = entry.presentation;
  if (!display) return legacyReading(entry);
  return {
    title: localized(display.label),
    state: display.state,
    metrics: display.metrics.map((metric) => [localized(metric.label), formatMetric(metric)]),
  };
}

function SlotKind({ kind }: { kind: WorkSlots["kinds"][number] }) {
  const [Icon, label] =
    kind.id === "test"
      ? ([FlaskConicalIcon, text("Test", "测试")] as const)
      : kind.id === "build"
        ? ([HammerIcon, text("Build", "构建")] as const)
        : ([LayersIcon, kind.label ? localized(kind.label) : kind.id] as const);
  return (
    <li className="flex max-w-full flex-wrap items-center gap-1 rounded-md border bg-muted/50 px-2 py-1 text-xs text-muted-foreground">
      <Icon className="size-3.5 shrink-0" aria-hidden="true" />
      <span className="min-w-0 font-medium">{label}</span>
      <strong className="text-foreground">{kind.running}</strong>
      {kind.queued !== undefined && (
        <span>
          · {text("Queued", "排")} {kind.queued}
        </span>
      )}
    </li>
  );
}

type PoolCount = string | number | undefined;

function TestPoolFields({
  running,
  queued,
  base,
  borrowed,
  reported = true,
}: {
  running?: PoolCount;
  queued?: PoolCount;
  base?: PoolCount;
  borrowed?: PoolCount;
  reported?: boolean;
}) {
  const blank = "—";
  return (
    <>
      <StatusMetrics
        compact
        metrics={[
          [text("Running", "运行中"), running ?? blank],
          [text("Queued", "排队"), queued ?? blank],
          [text("Base", "基础"), base ?? blank],
          [text("Borrowed", "借用"), borrowed ?? blank],
        ]}
      />
      {!reported ? (
        <p className="text-xs text-muted-foreground">{text("No current report", "暂无上报")}</p>
      ) : (
        [running, queued, base, borrowed].includes(undefined) && (
          <p className="text-xs text-muted-foreground">
            {text("— means this field was not reported.", "— 表示未上报这一项。")}
          </p>
        )
      )}
    </>
  );
}

function SlotsBlock({
  testId,
  slots,
  state,
  age,
  metrics,
  nowMs,
  note,
  pauseReason,
  children,
}: {
  testId: string;
  slots: WorkSlots;
  state: StatusTone;
  age: React.ReactNode;
  metrics: StatusMetric[];
  nowMs: number;
  note?: string;
  pauseReason?: string;
  children: React.ReactNode;
}) {
  const extra = slots.running - slots.base;
  const turbo = extra > 0;
  const updated = statusDuration((nowMs - Date.parse(slots.updated_at)) / 1000);
  return (
    <div
      data-testid={testId}
      className={cn(
        "@container/status flex min-w-0 flex-col gap-2 rounded-lg border p-3 text-sm tabular-nums wrap-anywhere",
        turbo
          ? "border-blue-500/50 bg-linear-to-br from-blue-500/15 to-card"
          : "border-emerald-500/40 bg-card",
        state === "warn" && "inset-shadow-[3px_0_0] inset-shadow-amber-500",
        state === "alert" && "inset-shadow-[3px_0_0] inset-shadow-red-500",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold">{TEST_POOL_TITLE}</span>
        {turbo && (
          <span className="inline-flex items-center gap-1 rounded-md bg-blue-500/15 px-2 py-1 text-xs font-semibold text-blue-800 dark:text-blue-300">
            <ZapIcon className="size-3.5 shrink-0" aria-hidden="true" />
            Turbo · {text("Above base", "超基础")} +{extra}
          </span>
        )}
        {(!turbo || state !== "ok") && <StatusBadge state={state} />}
        {age && <span className="text-xs text-muted-foreground">{age}</span>}
        <time
          dateTime={slots.updated_at}
          title={new Date(slots.updated_at).toLocaleString(uiLanguage)}
          className="ml-auto text-xs text-muted-foreground"
        >
          {text(`Updated ${updated} ago`, `更新于 ${updated}前`)}
        </time>
      </div>
      <TestPoolFields running={slots.running} queued={slots.queued} base={slots.base} />
      {slots.kinds.length > 0 && (
        <ul className="flex flex-wrap gap-1.5">
          {slots.kinds.map((kind) => (
            <SlotKind key={kind.id} kind={kind} />
          ))}
        </ul>
      )}
      <StatusMetrics metrics={metrics} />
      {note && <p className="text-xs text-muted-foreground">{note}</p>}
      {pauseReason && <p className="text-xs text-muted-foreground">{pauseReason}</p>}
      {children}
    </div>
  );
}

export function StatusEntries({
  entries,
  nowMs,
  testIdPrefix = "host-status",
}: {
  entries: SystemHostStatusEntry[];
  nowMs: number;
  testIdPrefix?: "host-status" | "server-status";
}) {
  const reports = entries.map((entry) => {
    const legacy = readLegacyPool(entry.value);
    const presentation = entry.presentation;
    const declaredPool =
      presentation &&
      ["test pool", "测试池", "test slots", "测试并发槽"].includes(
        reportedLabel(presentation.label),
      );
    const queue = Boolean(
      (testIdPrefix === "server-status" || declaredPool) && reportsQueue(entry, legacy),
    );
    return { entry, legacy, queue };
  });
  let featuredSlots: (typeof reports)[number] | undefined;
  for (const report of reports) {
    if (
      report.entry.presentation?.slots?.schema === 1 &&
      (!featuredSlots || report.entry.writer < featuredSlots.entry.writer)
    ) {
      featuredSlots = report;
    }
  }
  const pool =
    reports.find(({ queue }) => queue) ??
    featuredSlots ??
    reports.find(({ legacy }) => legacy?.kind === "slots");
  const poolReport = pool?.entry;
  const monitoring = reports.filter(({ entry }) => entry !== poolReport);
  return (
    <div className="contents" data-testid={entries.length ? `${testIdPrefix}-entries` : undefined}>
      <div
        className="grid min-w-0 gap-1.5 @min-[34rem]/status-cards:col-span-full @min-[34rem]/status-cards:row-start-3 @min-[52rem]/status-cards:col-start-1 @min-[52rem]/status-cards:col-span-1 @min-[52rem]/status-cards:row-start-3"
        data-status-row="work-slots"
      >
        {poolReport?.presentation?.slots ? (
          <StatusEntry
            key={poolReport.writer}
            entry={poolReport}
            nowMs={nowMs}
            testId={`${testIdPrefix}-entry-${poolReport.writer}`}
            featured
          />
        ) : poolReport ? (
          <TestPoolEntry
            entry={poolReport}
            legacy={pool?.legacy}
            nowMs={nowMs}
            testId={
              testIdPrefix === "server-status"
                ? "server-test-pool"
                : `${testIdPrefix}-entry-${poolReport.writer}`
            }
          />
        ) : (
          <div className="@container/status flex min-w-0 flex-col gap-2 rounded-lg border p-3 text-sm">
            <span className="font-semibold">{TEST_POOL_TITLE}</span>
            <TestPoolFields reported={false} />
          </div>
        )}
      </div>
      <div
        className="flex min-w-0 flex-col gap-1.5 @min-[34rem]/status-cards:col-start-1 @min-[34rem]/status-cards:row-start-4 @min-[52rem]/status-cards:col-start-2 @min-[52rem]/status-cards:col-span-1 @min-[52rem]/status-cards:row-start-3"
        data-status-row="monitoring"
      >
        {monitoring.length ? (
          monitoring.map(({ entry, legacy, queue }) => (
            <StatusEntry
              key={entry.writer}
              entry={entry}
              nowMs={nowMs}
              testId={`${testIdPrefix}-entry-${entry.writer}`}
              poolWait={queue || legacy !== undefined || Boolean(entry.presentation?.slots)}
            />
          ))
        ) : (
          <EmptyStatusSlot title={text("Host monitoring", "主机监控")} />
        )}
      </div>
    </div>
  );
}

function EmptyStatusSlot({ title }: { title: string }) {
  return (
    <div className="min-w-0 rounded-lg border p-3 text-sm">
      <span className="font-semibold">{title}</span>
      <p className="mt-1 text-xs text-muted-foreground">{text("No current report", "暂无上报")}</p>
    </div>
  );
}

function TestPoolEntry({
  entry,
  legacy,
  nowMs,
  testId,
}: {
  entry: SystemHostStatusEntry;
  legacy?: LegacyPool;
  nowMs: number;
  testId: string;
}) {
  const display = entry.presentation;
  const reportedMetrics = (display?.metrics ?? []).map((metric) => ({
    metric,
    label: reportedLabel(metric.label),
  }));
  const count = (labels: string[]) =>
    reportedMetrics.find(({ metric, label }) => metric.unit === "count" && labels.includes(label))
      ?.metric.value;
  // Older reporters supply a "running/capacity run · queued queued" pair.
  // Capacity is not a scheduling limit in measured mode.
  const running = count(RUNNING_LABELS) ?? legacy?.running;
  const queued = count(QUEUED_LABELS) ?? legacy?.queued;
  const waiting = Number(queued) > 0;
  const pauseReason =
    testPoolWaitReason(entry.reason) ?? testPoolDetailReason(display?.detail, waiting);
  const diagnostic =
    display?.detail && typeof display.detail !== "string" && display.state !== "ok" && !waiting
      ? localized(display.detail)
      : undefined;
  const extra = reportedMetrics
    .filter(
      ({ label }) =>
        ![
          ...RUNNING_LABELS,
          ...QUEUED_LABELS,
          ...BASE_LABELS,
          ...BORROWED_LABELS,
          ...CAPACITY_LABELS,
        ].includes(label),
    )
    .map(({ metric }): StatusMetric => [localized(metric.label), formatMetric(metric)]);
  if (legacy?.kind === "queue") {
    extra.push(...legacyQueueMetrics(legacy, new Set(reportedMetrics.map(({ label }) => label))));
  }

  return (
    <StatusBlock
      testId={testId}
      title={TEST_POOL_TITLE}
      state={display?.state ?? (pauseReason ? "warn" : "info")}
      age={legacy ? statusAge(entry, "info", nowMs) : undefined}
      metrics={[]}
    >
      <TestPoolFields
        running={running}
        queued={queued}
        base={count(BASE_LABELS) ?? (legacy?.kind === "slots" ? legacy.base : undefined)}
        borrowed={
          count(BORROWED_LABELS) ?? (legacy?.kind === "slots" ? legacy.borrowed : undefined)
        }
      />
      {pauseReason && <p className="text-xs text-muted-foreground wrap-anywhere">{pauseReason}</p>}
      {(extra.length > 0 || diagnostic) && (
        <StatusDetails>
          <StatusMetrics metrics={extra} />
          {diagnostic && <p>{diagnostic}</p>}
        </StatusDetails>
      )}
      {legacy?.kind === "slots" && (
        <EntryDetails entry={entry} title={TEST_POOL_TITLE} hideWaitReason />
      )}
    </StatusBlock>
  );
}

export function StatusEntry({
  entry,
  nowMs,
  testId,
  featured,
  poolWait = false,
}: {
  entry: SystemHostStatusEntry;
  nowMs: number;
  testId: string;
  featured?: boolean;
  poolWait?: boolean;
}) {
  const { title, state, metrics } = useMemo(() => reading(entry), [entry]);
  const age = statusAge(entry, state, nowMs);
  if (featured && entry.presentation?.slots) {
    const { slots, detail } = entry.presentation;
    const noteLabel = slots.note ? reportedLabel(slots.note) : undefined;
    const note =
      slots.note &&
      noteLabel &&
      /^(?:\d+(?:\.\d+)? gib free|空闲 \d+(?:\.\d+)? gib)$/.test(noteLabel)
        ? localized(slots.note)
        : undefined;
    const pauseReason =
      testPoolWaitReason(entry.reason) ??
      (slots.queued > 0 && !note ? testPoolWaitReason(noteLabel) : undefined) ??
      testPoolDetailReason(detail, slots.queued > 0);
    return (
      <SlotsBlock
        slots={slots}
        state={state}
        age={age}
        metrics={metrics}
        nowMs={nowMs}
        testId={testId}
        note={note}
        pauseReason={pauseReason}
      >
        <EntryDetails
          entry={entry}
          title={TEST_POOL_TITLE}
          hideWaitReason
          hideDetail={slots.queued > 0 || typeof detail === "string"}
        />
      </SlotsBlock>
    );
  }
  const display = entry.presentation;
  const queued = poolWait
    ? (display?.slots?.queued ??
      display?.metrics.find(
        ({ label, unit }) => unit === "count" && QUEUED_LABELS.includes(reportedLabel(label)),
      )?.value ??
      readLegacyPool(entry.value)?.queued)
    : undefined;
  const waiting = Number(queued) > 0;
  const pauseReason = poolWait
    ? (testPoolWaitReason(entry.reason) ?? testPoolDetailReason(display?.detail, waiting))
    : undefined;
  return (
    <StatusBlock testId={testId} title={title} state={state} metrics={metrics} age={age}>
      {pauseReason && <p className="text-xs text-muted-foreground">{pauseReason}</p>}
      <EntryDetails
        entry={entry}
        title={title}
        hideWaitReason={poolWait}
        hideDetail={poolWait && (waiting || typeof display?.detail === "string")}
      />
    </StatusBlock>
  );
}

function statusAge(entry: SystemHostStatusEntry, state: StatusTone, nowMs: number) {
  const since = entry.since ? Date.parse(entry.since) : NaN;
  const duration = Number.isFinite(since) ? statusDuration((nowMs - since) / 1000) : null;
  return duration ? (
    <span title={new Date(since).toLocaleString(uiLanguage)}>
      {text("for ", state === "alert" ? "告警持续 " : "已持续 ")}
      {duration}
    </span>
  ) : null;
}

function EntryDetails({
  entry,
  title,
  hideWaitReason = false,
  hideDetail = hideWaitReason,
}: {
  entry: SystemHostStatusEntry;
  title: string;
  hideWaitReason?: boolean;
  hideDetail?: boolean;
}) {
  const display = entry.presentation;
  const label = display && localized(display.label);
  return (
    <StatusDetails>
      {label && label !== title && label !== entry.label && <p>{label}</p>}
      {!hideDetail && display?.detail && <p>{localized(display.detail)}</p>}
      {display?.action && (
        <p>
          {text("Suggestion: ", "处理建议　")}
          {localized(display.action)}
        </p>
      )}
      <div className="font-mono">
        {entry.label !== title && (
          <div className="min-w-0 max-w-full break-words">{entry.label}</div>
        )}
        <div>{entry.value}</div>
        {!hideWaitReason && entry.reason && <div>{entry.reason}</div>}
      </div>
    </StatusDetails>
  );
}
