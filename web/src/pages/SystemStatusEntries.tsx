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

// Only recognize complete measurement shapes. Never search commands or paths for status words.
function legacyReading({ label, value, reason }: SystemHostStatusEntry): Reading {
  const title = /^[\p{L}\p{N} .-]+$/u.test(label) ? label : text("External status", "外部状态");
  const metrics: StatusMetric[] = [];
  const alert = value.match(/^([1-9]\d*) alerts?(?:\s*[·•]\s*(.+))?$/i);
  if (alert) {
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
        title: heartbeat ? text("Heartbeat", "心跳") : text("Inspection", "检查任务"),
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
      return { title: text("Service restarts", "服务重启"), state: "alert", metrics };
    }
    return { title, state: "alert", metrics };
  }
  const capacity = value.match(
    /^run (\d+)\s*[·•]\s*base (\d+)\s*[·•]\s*loan (\d+)\s*[·•]\s*queue (\d+)$/i,
  );
  if (capacity) {
    return {
      title: text("Capacity", "并发额度"),
      state: "info",
      metrics: [
        [text("Running", "运行中"), capacity[1]],
        [text("Base", "基础"), capacity[2]],
        [text("Borrowed", "借用"), capacity[3]],
        [text("Queued", "排队"), capacity[4]],
      ],
    };
  }
  const queue = value.match(
    /^(\d+)\/(\d+) run(?:\s*[·•]\s*(\d+) queued(?:\s*[·•]\s*(\d+(?:\.\d+)?) GiB free)?\s*[·•]\s*OOM (\d+)\/1h)?$/i,
  );
  if (queue) {
    metrics.push([text("Running", "运行中"), queue[1] + " / " + queue[2]]);
    if (queue[3]) metrics.push([text("Queued", "排队"), queue[3]]);
    if (queue[4]) metrics.push([text("Free", "可用"), queue[4] + " GiB"]);
    if (queue[5])
      metrics.push([text("Out of memory", "内存耗尽"), queue[5] + text(" in 1 h", " 次 / 小时")]);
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

function SlotsBlock({
  testId,
  slots,
  state,
  age,
  metrics,
  nowMs,
  children,
}: {
  testId: string;
  slots: WorkSlots;
  state: StatusTone;
  age: React.ReactNode;
  metrics: StatusMetric[];
  nowMs: number;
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
        <span className="font-semibold">{text("Work slots", "工作坑位")}</span>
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
      <dl className="grid grid-cols-2 gap-2 text-xs text-muted-foreground">
        <div className={cn("border-l-2 pl-2", turbo ? "border-blue-500" : "border-emerald-500")}>
          <dt>{text("Running / Base", "在跑 / 基础")}</dt>
          <dd>
            <strong
              className={cn(
                "text-base",
                turbo
                  ? "text-blue-700 dark:text-blue-300"
                  : "text-emerald-700 dark:text-emerald-400",
              )}
            >
              {slots.running}
            </strong>
            {" / "}
            {text("Base", "基础")} {slots.base}
          </dd>
        </div>
        <div className="border-l-2 pl-2">
          <dt>{text("Queued", "排队")}</dt>
          <dd className="text-base font-semibold text-foreground">{slots.queued}</dd>
        </div>
      </dl>
      {slots.kinds.length > 0 && (
        <ul className="flex flex-wrap gap-1.5">
          {slots.kinds.map((kind) => (
            <SlotKind key={kind.id} kind={kind} />
          ))}
        </ul>
      )}
      <StatusMetrics metrics={metrics} />
      {slots.note && <p className="text-xs text-muted-foreground">{localized(slots.note)}</p>}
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
  let selected: SystemHostStatusEntry | undefined;
  for (const entry of entries) {
    if (entry.presentation?.slots?.schema === 1 && (!selected || entry.writer < selected.writer)) {
      selected = entry;
    }
  }
  return (
    <div
      className="mt-3 flex min-w-0 flex-col gap-1.5 border-t pt-2"
      data-testid={entries.length ? `${testIdPrefix}-entries` : undefined}
    >
      {selected ? (
        <StatusEntry
          key={selected.writer}
          entry={selected}
          nowMs={nowMs}
          testId={`${testIdPrefix}-entry-${selected.writer}`}
          featured
        />
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed bg-muted/30 p-3 text-sm">
          <span className="font-semibold">{text("Work slots", "工作坑位")}</span>
          <span className="text-xs text-muted-foreground">
            {text("No current report", "暂无上报")}
          </span>
        </div>
      )}
      {entries.map(
        (entry) =>
          entry !== selected && (
            <StatusEntry
              key={entry.writer}
              entry={entry}
              nowMs={nowMs}
              testId={`${testIdPrefix}-entry-${entry.writer}`}
            />
          ),
      )}
    </div>
  );
}

export function StatusEntry({
  entry,
  nowMs,
  testId,
  featured,
}: {
  entry: SystemHostStatusEntry;
  nowMs: number;
  testId: string;
  featured?: boolean;
}) {
  const { title, state, metrics } = useMemo(() => reading(entry), [entry]);
  const since = entry.since ? Date.parse(entry.since) : NaN;
  const duration = Number.isFinite(since) ? statusDuration((nowMs - since) / 1000) : null;
  const age = duration ? (
    <span title={new Date(since).toLocaleString(uiLanguage)}>
      {text("for ", state === "alert" ? "告警持续 " : "已持续 ")}
      {duration}
    </span>
  ) : null;
  if (featured && entry.presentation?.slots) {
    return (
      <SlotsBlock
        slots={entry.presentation.slots}
        state={state}
        age={age}
        metrics={metrics}
        nowMs={nowMs}
        testId={testId}
      >
        <EntryDetails entry={entry} title={text("Work slots", "工作坑位")} />
      </SlotsBlock>
    );
  }
  return (
    <StatusBlock testId={testId} title={title} state={state} metrics={metrics} age={age}>
      <EntryDetails entry={entry} title={title} />
    </StatusBlock>
  );
}

function EntryDetails({ entry, title }: { entry: SystemHostStatusEntry; title: string }) {
  const display = entry.presentation;
  const label = display && localized(display.label);
  return (
    <StatusDetails>
      {label && label !== title && label !== entry.label && <p>{label}</p>}
      {display?.detail && <p>{localized(display.detail)}</p>}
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
        {entry.reason && <div>{entry.reason}</div>}
      </div>
    </StatusDetails>
  );
}
