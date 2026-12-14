import { useMemo } from "react";
import {
  StatusBlock,
  StatusDetails,
  type StatusMetric,
  type StatusTone,
} from "@/components/StatusBlock";
import type { StatusPresentation, SystemHostStatusEntry } from "@/hooks/useSystemStatus";
import { statusBytes, statusDuration, statusText as text } from "@/lib/statusFormat";
import { uiLanguage } from "@/lib/uiLanguage";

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

export function StatusEntry({
  entry,
  nowMs,
  testId,
}: {
  entry: SystemHostStatusEntry;
  nowMs: number;
  testId: string;
}) {
  const display = entry.presentation;
  const { title, state, metrics } = useMemo(() => reading(entry), [entry]);
  const since = entry.since ? Date.parse(entry.since) : NaN;
  const duration = Number.isFinite(since) ? statusDuration((nowMs - since) / 1000) : null;
  return (
    <StatusBlock
      testId={testId}
      title={title}
      state={state}
      metrics={metrics}
      age={
        duration ? (
          <span title={new Date(since).toLocaleString(uiLanguage)}>
            {text("for ", state === "alert" ? "告警持续 " : "已持续 ")}
            {duration}
          </span>
        ) : null
      }
    >
      <StatusDetails>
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
    </StatusBlock>
  );
}
