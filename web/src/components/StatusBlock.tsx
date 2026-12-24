import { ActivityIcon, CheckIcon, FlagIcon, TriangleAlertIcon, HelpCircleIcon } from "lucide-react";
import type { ReactNode } from "react";
import { statusText as text } from "@/lib/statusFormat";
import { cn } from "@/lib/utils";

const states = {
  ok: [
    CheckIcon,
    text("Normal", "正常"),
    "bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
  ],
  warn: [
    TriangleAlertIcon,
    text("Warning", "注意"),
    "bg-amber-500/10 text-amber-800 dark:text-amber-400",
  ],
  alert: [FlagIcon, text("Alert", "告警"), "bg-red-500/10 text-red-700 dark:text-red-400"],
  info: [ActivityIcon, text("Reading", "读数"), "bg-blue-500/10 text-blue-700 dark:text-blue-300"],
  unknown: [HelpCircleIcon, text("Unclassified", "待确认"), "bg-muted text-muted-foreground"],
} as const;

export type StatusTone = keyof typeof states;
export type StatusMetric = readonly [string, ReactNode];

export function StatusBadge({ state, children }: { state: StatusTone; children?: ReactNode }) {
  const [Icon, label, color] = states[state];
  return (
    <span
      className={cn(
        "inline-flex w-fit max-w-full items-center gap-1 rounded-md px-2 py-1 text-xs font-medium wrap-anywhere",
        color,
      )}
    >
      <Icon className="size-3.5 shrink-0" aria-hidden="true" />
      {children ?? label}
    </span>
  );
}

export function StatusDetails({ children }: { children: ReactNode }) {
  return (
    <details className="min-w-0 text-xs">
      <summary className="w-fit cursor-pointer py-1 font-medium text-primary">
        {text("View details", "查看详情")}
      </summary>
      <div className="rounded-md bg-muted p-2 whitespace-pre-wrap wrap-anywhere text-muted-foreground">
        {children}
      </div>
    </details>
  );
}

export function StatusBlock({
  title,
  state,
  label,
  metrics,
  age,
  children,
  testId,
}: {
  title: ReactNode;
  state: StatusTone;
  label?: string;
  metrics: StatusMetric[];
  age?: ReactNode;
  children?: ReactNode;
  testId?: string;
}) {
  return (
    <div
      className="@container/status flex min-w-0 flex-col gap-2 rounded-lg border bg-card p-3 text-sm wrap-anywhere"
      data-testid={testId}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="min-w-0 max-w-full font-semibold break-words">{title}</span>
        <StatusBadge state={state}>{label}</StatusBadge>
        {age && <span className="ml-auto text-xs text-muted-foreground tabular-nums">{age}</span>}
      </div>
      <StatusMetrics metrics={metrics} />
      {children}
    </div>
  );
}

export function StatusMetrics({
  metrics,
  compact = false,
}: {
  metrics: StatusMetric[];
  compact?: boolean;
}) {
  if (!metrics.length) return null;
  const occurrences = new Map<string, number>();
  function metricKey(name: string) {
    const count = (occurrences.get(name) ?? 0) + 1;
    occurrences.set(name, count);
    return name + ":" + count;
  }
  return (
    <dl
      className={cn(
        "grid gap-2",
        metrics.length === 1
          ? "grid-cols-1"
          : metrics.length === 3
            ? "grid-cols-2 @[22rem]/status:grid-cols-3"
            : "grid-cols-2",
        metrics.length >= 4 &&
          (compact ? "@[21rem]/status:grid-cols-4" : "@[30rem]/status:grid-cols-4"),
      )}
    >
      {metrics.map(([name, value]) => (
        <div key={metricKey(name)} className="min-w-0 border-l-2 pl-2">
          <dt className="text-xs text-muted-foreground">{name}</dt>
          <dd className="text-balance font-semibold tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
