// The resource-monitor page (``/system``): the server process's own metrics,
// every visible host's machine metrics and 24 h CPU trend, and each host's
// omnigent process tree attributed to its session.
//
// A member receives `server: null` and only their own hosts — the page just
// renders what the permission-filtered response contains.

import {
  Fragment,
  memo,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { ChevronDownIcon, ChevronRightIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Sparkline } from "@/components/Sparkline";
import { CliRetentionFold } from "@/components/CliRetentionSettings";
import { MonitorSettingsDialog } from "@/components/MonitorSettings";
import { TestQueuePopover } from "@/components/TestQueuePopover";
import { HostRestartControl } from "@/components/HostRestartControl";
import { HostTerminalLink } from "@/components/HostTerminalLink";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useHosts, type Host } from "@/hooks/useHosts";
import { useLoadedConversations } from "@/hooks/useSidebarData";
import { type HealthCheckNotice, useStartHealthCheck } from "@/hooks/useStartHealthCheck";
import { useTestEnvironments } from "@/hooks/useTestEnvironments";
import {
  cpuLoadLinePairError,
  loadLinePairError,
  MAX_CPU_LOAD_LINE,
  MAX_LOAD_LINE,
  parseLoadLine,
  useSystemHistory,
  useSystemStatus,
  useSystemStatusSettings,
  useUpdateSystemStatusSettings,
  type SystemHostLoadBasis,
  type SystemHostLoadLevel,
  type SystemHostState,
  type SystemHostStatusEntry,
  type SystemLoadLinePair,
  type SystemMemoryPressure,
  type SystemProcessRow,
  type SystemResourceGpu,
  type SystemServerStatus,
  type SystemStatusSettings,
  type SystemStatusSettingsUpdate,
  type SystemStatusFinding,
  type SystemStatusHost,
} from "@/hooks/useSystemStatus";
import { Link, useSearchParams } from "@/lib/routing";
import { relativeTime } from "@/lib/relativeTime";
import {
  StatusBadge,
  StatusBlock,
  StatusDetails,
  type StatusMetric,
} from "@/components/StatusBlock";
import { StatusEntries } from "./SystemStatusEntries";
import { statusText, statusBytes, statusDuration } from "@/lib/statusFormat";
import { uiLanguage } from "@/lib/uiLanguage";
import { cn } from "@/lib/utils";

function formatPct(value: number, digits = 1): string {
  return `${value.toFixed(digits)}%`;
}

function formatLoad(load1: number | null): string {
  return load1 === null ? "No reading" : load1.toFixed(1);
}

/** Use one binary unit for both VRAM readings. */
function formatVram(usedMb: number, totalMb: number): string {
  if (totalMb >= 1024) {
    return `${(usedMb / 1024).toFixed(1)} / ${(totalMb / 1024).toFixed(1)} GiB`;
  }
  return `${Math.round(usedMb)} / ${Math.round(totalMb)} MiB`;
}

function formatUptime(startedAt: number | null | undefined, nowS: number): string {
  if (startedAt === null || startedAt === undefined) return "—";
  const seconds = nowS - startedAt;
  if (uiLanguage === "zh-CN") return seconds < 60 ? "不足 1 分钟" : statusDuration(seconds);
  if (seconds >= 86_400) {
    return `${Math.floor(seconds / 86_400)}d ${Math.floor((seconds % 86_400) / 3_600)}h`;
  }
  if (seconds >= 3_600) {
    return `${Math.floor(seconds / 3_600)}h ${Math.floor((seconds % 3_600) / 60)}m`;
  }
  if (seconds >= 60) return `${Math.floor(seconds / 60)}m`;
  return "<1m";
}

/** Whether a sample is older than its freshness window. */
function isStale(sampledAtMs: number, staleAfterS: number, nowMs: number): boolean {
  return (nowMs - sampledAtMs) / 1000 > staleAfterS;
}

/** Coarse sample-age label: seconds under a minute, then minutes, then hours. */
function formatAge(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  if (uiLanguage === "zh-CN" || total >= 86400) return statusDuration(total);
  if (total < 60) return `${total} s`;
  if (total < 3600) return `${Math.floor(total / 60)} min`;
  return `${Math.floor(total / 3600)} h`;
}

/** Coarse elapsed-span label for sparkline axes; never reads "0 min". */
function formatSpan(seconds: number): string {
  if (uiLanguage === "zh-CN") return statusDuration(Math.max(60, Math.floor(seconds / 60) * 60));
  if (seconds >= 3600) return `${Math.floor(seconds / 3600)} h`;
  return `${Math.max(1, Math.floor(seconds / 60))} min`;
}

/** Wall clock in ms, refreshed every second so freshness labels age visibly. */
function useSecondTick(): number {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return nowMs;
}

// The OS process name is "python" for most rows; show the role instead so the
// daemon, zygote, runner, harness and tmux rows stay distinguishable.
const PROCESS_ROLE_LABELS: Record<string, string> = {
  daemon: statusText("host daemon", "主机守护进程"),
  zygote: statusText("runner zygote", "运行器父进程"),
  runner: statusText("runner", "运行器"),
  harness: statusText("harness", "执行环境"),
  tmux: "tmux",
};

function processLabel(row: SystemProcessRow): string {
  return (
    PROCESS_ROLE_LABELS[row.role] ??
    (uiLanguage === "zh-CN"
      ? row.name.replace(/^(\d+) other processes$/, "其他 $1 个进程")
      : row.name)
  );
}

function ReadingPair({ name, children }: { name: string; children: ReactNode }) {
  return (
    <span className="flex flex-wrap justify-between gap-x-1 py-0.5">
      <span>{name}</span>
      <span className="font-medium text-foreground tabular-nums">{children}</span>
    </span>
  );
}

function Metric({
  label,
  value,
  detail,
  alert,
  emptyReason = statusText("No reading", "暂无读数"),
}: {
  label: string;
  value?: ReactNode;
  detail?: ReactNode;
  /** The alert line that governs this metric, when it has one. */
  alert?: ReactNode;
  emptyReason?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1 rounded-lg bg-muted/40 p-2">
      <dt className="text-xs break-words text-muted-foreground">{label}</dt>
      <dd className="text-base font-semibold whitespace-nowrap tabular-nums">{value ?? "—"}</dd>
      {value == null && (
        <dd className="text-xs break-words text-muted-foreground">{emptyReason}</dd>
      )}
      {detail !== undefined && (
        <dd className="text-xs break-words text-muted-foreground">{detail}</dd>
      )}
      {alert && <dd className="mt-auto border-t pt-1">{alert}</dd>}
    </div>
  );
}

// The monitor's four alert lines. They are one server-wide value each (not a
// per-host one), which is why they are edited here once and not on a card.
type AlertField = "cpu_pct" | "mem_pct" | "disk_pct" | "server_5xx_pct";

const ALERT_SPECS: Record<AlertField, { metric: string; window?: string; sustained?: boolean }> = {
  cpu_pct: {
    metric: "CPU",
    window: "The whole sustained window has to stay above it; short spikes do not notify.",
    sustained: true,
  },
  mem_pct: { metric: "Memory", window: "Above it for 2 minutes in a row notifies." },
  disk_pct: { metric: "Disk", window: "The newest minute above it notifies." },
  server_5xx_pct: {
    metric: "5xx failure rate",
    window: "Over 5 minutes with at least 20 requests notifies.",
  },
};

/** A percentage as typed: 85, or 62.5, never 85.0. */
function formatThreshold(value: number): string {
  return String(Math.round(value * 100) / 100);
}

function alertError(percent: number, minutes: number | null): string | null {
  if (!Number.isFinite(percent) || percent <= 0 || percent > 100) {
    return "Enter a percentage above 0 and at most 100.";
  }
  if (minutes !== null && (!Number.isSafeInteger(minutes) || minutes < 1 || minutes > 1440)) {
    return "Enter the sustained window as whole minutes from 1 to 1440.";
  }
  return null;
}

/**
 * One alert line under its metric. The number is the button: opening it shows
 * the value and the sustained window, Enter saves, Esc leaves, and a value the
 * server would refuse stays here as a message instead of being sent.
 */
function MetricAlert({
  field,
  threshold,
  sustainMinutes,
}: {
  field: AlertField;
  threshold: number;
  sustainMinutes?: number;
}) {
  const spec = ALERT_SPECS[field];
  const isHostCpuAlert = field === "cpu_pct";
  const update = useUpdateSystemStatusSettings();
  const [open, setOpen] = useState(false);
  // The stored number, not its rounded label: changing only the window must send
  // the percentage back exactly as it came.
  const [percent, setPercent] = useState(() => String(threshold));
  const [minutes, setMinutes] = useState(() =>
    sustainMinutes === undefined ? "" : String(sustainMinutes),
  );
  const [error, setError] = useState<string | null>(null);

  // Every open starts from what the server has, so a refused edit leaves no draft.
  useEffect(() => {
    if (open) return;
    setPercent(String(threshold));
    setMinutes(sustainMinutes === undefined ? "" : String(sustainMinutes));
    setError(null);
  }, [open, threshold, sustainMinutes]);

  const parsedPercent = percent.trim() === "" ? Number.NaN : Number(percent);
  const parsedMinutes = spec.sustained
    ? minutes.trim() === ""
      ? Number.NaN
      : Number(minutes)
    : null;
  const invalid = alertError(parsedPercent, parsedMinutes);

  const save = () => {
    if (invalid !== null) {
      setError(invalid);
      return;
    }
    setError(null);
    let patch: SystemStatusSettingsUpdate;
    if (spec.sustained) {
      patch = { cpu_pct: parsedPercent, cpu_sustain_min: parsedMinutes as number };
    } else if (field === "mem_pct") {
      patch = { mem_pct: parsedPercent };
    } else if (field === "disk_pct") {
      patch = { disk_pct: parsedPercent };
    } else {
      patch = { server_5xx_pct: parsedPercent };
    }
    update.mutate(patch, {
      onSuccess: () => setOpen(false),
      onError: (failure) => setError(failure.message),
    });
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-testid={`alert-${field}`}
          aria-label={`Alert line for ${isHostCpuAlert ? "host CPU" : spec.metric}, currently ${formatThreshold(threshold)} percent`}
          className="mt-1 inline-flex min-h-6 items-center gap-1 rounded-sm text-xs whitespace-nowrap text-amber-700 outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring dark:text-amber-400"
        >
          {isHostCpuAlert ? "host alert" : "alert"}{" "}
          <span className="tabular-nums">{formatThreshold(threshold)}%</span>
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-64">
        <p className="text-sm font-medium">Alert line for {spec.metric}</p>
        <form
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            save();
          }}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              setOpen(false);
              return;
            }
            // Enter saves from a value field; on a button it would replace that
            // button's own action.
            if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
              event.preventDefault();
              save();
            }
          }}
        >
          <label className="flex items-center justify-between gap-2 text-sm">
            Above
            <span className="flex items-center gap-1">
              <Input
                autoFocus
                type="number"
                min={0}
                max={100}
                step="any"
                aria-label={`Alert when ${spec.metric} is above, in percent`}
                className="h-9 w-20 text-right tabular-nums"
                value={percent}
                onChange={(event) => {
                  setPercent(event.target.value);
                  setError(null);
                }}
              />
              <span className="text-muted-foreground">%</span>
            </span>
          </label>
          {spec.sustained && (
            <label className="flex items-center justify-between gap-2 text-sm">
              For at least
              <span className="flex items-center gap-1">
                <Input
                  type="number"
                  min={1}
                  max={1440}
                  step={1}
                  aria-label="Sustained window, in minutes"
                  className="h-9 w-20 text-right tabular-nums"
                  value={minutes}
                  onChange={(event) => {
                    setMinutes(event.target.value);
                    setError(null);
                  }}
                />
                <span className="text-muted-foreground">min</span>
              </span>
            </label>
          )}
          <p className="text-xs text-muted-foreground">
            Every host shares this line. {spec.window}
          </p>
          {error !== null && (
            <p role="alert" className="text-xs text-destructive">
              {error}
            </p>
          )}
          <div className="flex items-center gap-2">
            <Button type="submit" size="sm" loading={update.isPending}>
              Save
            </Button>
          </div>
        </form>
      </PopoverContent>
    </Popover>
  );
}

function StatePill({ state }: { state: SystemHostState }) {
  const labels = {
    online: statusText("Online", "在线"),
    offline: statusText("Offline", "离线"),
    needs_update: statusText("Needs update", "待更新"),
  };
  return (
    <span data-testid={`host-state-${state}`}>
      <StatusBadge state={state === "online" ? "ok" : state === "offline" ? "unknown" : "warn"}>
        {labels[state]}
      </StatusBadge>
    </span>
  );
}

// The server records one point per minute, so three missed points mean stale.
const SERVER_STALE_AFTER_S = 180;

/**
 * Sample-age label for a card header: muted while fresh, amber once the
 * sample is older than its window. The title is the sample's local time.
 */
function Freshness({
  sampledAtMs,
  staleAfterS,
  nowMs,
  className,
}: {
  sampledAtMs: number;
  staleAfterS: number;
  nowMs: number;
  className?: string;
}) {
  const age = (nowMs - sampledAtMs) / 1000;
  const stale = isStale(sampledAtMs, staleAfterS, nowMs);
  return (
    <span
      data-testid="freshness"
      data-stale={stale ? "true" : undefined}
      title={new Date(sampledAtMs).toLocaleString()}
      className={cn(
        "ml-auto text-xs tabular-nums",
        stale ? "text-amber-700 dark:text-amber-400" : "text-muted-foreground",
        className,
      )}
    >
      {stale
        ? statusText(
            `Stale — last sample ${formatAge(age)} ago`,
            `读数过期 · ${formatAge(age)}前采样`,
          )
        : statusText(`Updated ${formatAge(age)} ago`, `${formatAge(age)}前更新`)}
    </span>
  );
}

/**
 * First-point / now labels under a sparkline. Points are spaced by index, so
 * no ticks in between: a middle label would lie over data gaps.
 */
function SparklineAxis({ firstT, nowMs }: { firstT: number; nowMs: number }) {
  return (
    <div
      className="mt-1 flex justify-between text-[10px] text-muted-foreground"
      data-testid="sparkline-axis"
    >
      <span>
        {formatSpan(nowMs / 1000 - firstT)}
        {statusText(" ago", "前")}
      </span>
      <span>{statusText("now", "现在")}</span>
    </div>
  );
}

/** Session title when the sidebar has loaded the row, else the raw id. */
function sessionLabel(sessionId: string, sessionTitles: Map<string, string>): string {
  return sessionTitles.get(sessionId) || sessionId;
}

function findingMetrics(finding: SystemStatusFinding): StatusMetric[] {
  const above = finding.detail.match(
    /^(?:cpu|memory|disk) above ([\d.]+)%(?: for (\d+) minutes)?$/i,
  );
  if (above) {
    const metrics: StatusMetric[] = [[statusText("Threshold", "告警线"), above[1] + "%"]];
    if (above[2])
      metrics.push([statusText("Duration", "持续"), statusDuration(Number(above[2]) * 60)]);
    return metrics;
  }
  const compare = finding.detail.match(/^CPU ([\d.]+)% > ([\d.]+)% for (\d+) min$/);
  if (compare)
    return [
      [statusText("Current", "当前"), compare[1] + "%"],
      [statusText("Threshold", "告警线"), compare[2] + "%"],
      [statusText("Duration", "持续"), statusDuration(Number(compare[3]) * 60)],
    ];
  const offline = finding.detail.match(/^offline for (\d+)s with (\d+) runner\(s\)$/);
  if (offline)
    return [
      [statusText("Offline", "离线时长"), statusDuration(Number(offline[1]))],
      [statusText("Runners", "运行器"), offline[2]],
    ];
  const failed = finding.detail.match(/^([\d.]+)% of (\d+) requests failed$/);
  return failed
    ? [
        [statusText("Failure rate", "失败率"), failed[1] + "%"],
        [statusText("Requests", "请求总数"), failed[2]],
      ]
    : [];
}

function FindingsBanner({
  findings,
  hostNames,
  sessionTitles,
}: {
  findings: SystemStatusFinding[];
  hostNames: Map<string, string>;
  sessionTitles: Map<string, string>;
}) {
  if (!findings.length)
    return <StatusBadge state="ok">{statusText("No monitor alerts", "监控项无告警")}</StatusBadge>;
  const names: Record<string, string> = {
    cpu: "CPU",
    mem: statusText("Memory", "内存"),
    disk: statusText("Disk", "磁盘"),
    "5xx": statusText("Request failures", "请求失败"),
    offline: statusText("Offline", "离线"),
  };
  return (
    <ul className="flex flex-col gap-2" data-testid="system-status-findings">
      {findings.map((finding) => (
        <li key={finding.id}>
          <StatusBlock
            title={
              (finding.target === "server"
                ? statusText("Server", "服务器")
                : (hostNames.get(finding.target) ?? finding.target)) +
              " · " +
              (names[finding.kind] ?? statusText("Monitor", "监控"))
            }
            state={finding.level === "red" ? "alert" : "warn"}
            metrics={findingMetrics(finding)}
          >
            {finding.top_session !== null && (
              <Link to={`/c/${finding.top_session}`} className="underline">
                {sessionLabel(finding.top_session, sessionTitles)}
              </Link>
            )}
            <StatusDetails>{finding.detail}</StatusDetails>
          </StatusBlock>
        </li>
      ))}
    </ul>
  );
}

function HealthCheckNoticeBox({ notice }: { notice: HealthCheckNotice }) {
  if (notice.kind === "error") {
    return (
      <div
        role="alert"
        className="mb-4 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
      >
        {notice.message}
        {notice.sessionId !== undefined && (
          <>
            {" "}
            <Link to={`/c/${notice.sessionId}`} className="underline">
              Open the session
            </Link>
            .
          </>
        )}
      </div>
    );
  }
  return (
    <div className="mb-4 rounded-md border bg-muted/30 px-3 py-2 text-ui text-muted-foreground">
      {notice.message}
      {notice.kind === "unset" && (
        <>
          {" "}
          <Link to="/system?monitor=1" className="underline">
            Open Monitor settings
          </Link>
          .
        </>
      )}
    </div>
  );
}

const PRESSURE_LABELS = {
  none: statusText("None", "无"),
  warn: statusText("Warn", "注意"),
  critical: statusText("Critical", "严重"),
  unknown: statusText("Unknown", "未知"),
};

type PresenceState = NonNullable<SystemStatusHost["presence"]>["state"];

interface AgentSignal {
  state: "ok" | "info" | "warn" | "alert" | "unknown";
  label: string;
  reason?: string;
}

const NOT_ENOUGH_DATA = statusText("Not enough data", "读数不足");
const AGENT_SESSION_SIGNAL: Record<SystemHostLoadLevel, AgentSignal> = {
  spare: {
    state: "ok",
    label: statusText("Can start agent sessions", "可开 Agent 会话"),
    reason: statusText("Assign new tasks as usual", "可以照常派新任务"),
  },
  normal: {
    state: "info",
    label: statusText("Can start agent sessions", "可开 Agent 会话"),
    reason: statusText("Assign fewer new tasks", "少派一些新任务"),
  },
  heavy_hold: {
    state: "warn",
    label: statusText("Can start agent sessions", "可开 Agent 会话"),
    reason: statusText("Defer resource-intensive agent tasks", "耗资源的 Agent 任务先缓一缓"),
  },
  new_session_hold: {
    state: "alert",
    label: statusText("New agent sessions should wait", "新 Agent 会话先等"),
    reason: statusText("Defer assigning new tasks", "先缓派新任务"),
  },
  unknown: {
    state: "unknown",
    label: statusText("No agent session status", "暂无 Agent 会话判档"),
  },
};
const PRESENCE_LABELS = {
  active: statusText("In use", "有人在用"),
  away: statusText("Away", "不在"),
  live_play: statusText("Full screen or gaming", "全屏或游戏"),
  unknown: NOT_ENOUGH_DATA,
};
const CARD_CLASS =
  "col-span-full grid min-w-0 grid-cols-subgrid items-start content-start gap-3 rounded-lg border bg-card p-4";
function CardResources({
  memoryPct,
  memoryUsed,
  memoryTotal,
  diskPct,
  gpu,
  swapUsed,
  swapTotal,
  swapoutPerS,
  settings,
  gpuEmptyReason,
}: {
  memoryPct: number | null;
  memoryUsed?: number | null;
  memoryTotal?: number | null;
  diskPct: number | null;
  gpu?: SystemResourceGpu | null;
  swapUsed?: number | null;
  swapTotal?: number | null;
  swapoutPerS?: number | null;
  settings?: SystemStatusSettings | null;
  gpuEmptyReason?: string;
}) {
  return (
    <div className="@container/resources min-w-0 @min-[34rem]/status-cards:col-start-2 @min-[34rem]/status-cards:row-start-2 @min-[52rem]/status-cards:col-start-2 @min-[52rem]/status-cards:col-span-2 @min-[52rem]/status-cards:row-start-2">
      <dl
        className="grid grid-cols-2 items-stretch gap-2 @min-[29rem]/resources:grid-cols-4 [&>div]:min-h-[4.75rem]"
        data-status-row="resources"
      >
        <Metric
          label={statusText("Memory", "内存")}
          value={memoryPct === null ? null : formatPct(memoryPct)}
          detail={
            memoryUsed != null && memoryTotal != null && memoryTotal > 0
              ? `${statusBytes(memoryUsed)} / ${statusBytes(memoryTotal)}`
              : undefined
          }
          alert={settings && <MetricAlert field="mem_pct" threshold={settings.mem_pct} />}
        />
        <Metric
          label={statusText("Disk", "磁盘")}
          value={diskPct === null ? null : formatPct(diskPct)}
          alert={settings && <MetricAlert field="disk_pct" threshold={settings.disk_pct} />}
        />
        <Metric
          label="GPU"
          value={gpu ? formatPct(gpu.util_pct, 0) : null}
          detail={
            gpu
              ? statusText("VRAM ", "显存 ") + formatVram(gpu.vram_used_mb, gpu.vram_total_mb)
              : undefined
          }
          emptyReason={gpuEmptyReason ?? statusText("No GPU reading", "暂无 GPU 读数")}
        />
        <Metric
          label={statusText("Swap space", "交换空间")}
          value={
            swapTotal === 0
              ? statusText("None", "未启用")
              : swapUsed == null
                ? null
                : statusBytes(swapUsed)
          }
          detail={
            <>
              {swapTotal != null && swapTotal > 0 && (
                <ReadingPair name={statusText("Total", "总量")}>
                  {statusBytes(swapTotal)}
                </ReadingPair>
              )}
              {swapoutPerS != null && (
                <ReadingPair name={statusText("Swap out", "换出")}>
                  {statusBytes(Math.round(swapoutPerS))}
                  {statusText("/s", "/秒")}
                </ReadingPair>
              )}
            </>
          }
        />
      </dl>
    </div>
  );
}

function CardService({
  point,
  settings,
}: {
  point?: SystemServerStatus["last_point"];
  settings?: SystemStatusSettings | null;
}) {
  return (
    <div
      className="min-w-0 rounded-lg border p-3 @min-[34rem]/status-cards:col-start-2 @min-[34rem]/status-cards:row-start-4 @min-[52rem]/status-cards:col-start-3 @min-[52rem]/status-cards:col-span-1 @min-[52rem]/status-cards:row-start-3"
      data-status-row="service"
    >
      <h3 className="text-sm font-semibold">{statusText("Service", "服务")}</h3>
      {point === undefined ? (
        <p className="mt-1 text-xs text-muted-foreground">
          {statusText("Reported by the server", "仅服务端上报")}
        </p>
      ) : (
        <>
          {point === null && (
            <p className="mt-1 text-xs text-muted-foreground">
              {statusText("Waiting for the first metrics tick.", "等待首次服务采样")}
            </p>
          )}
          <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-2 text-xs text-muted-foreground">
            <div>
              <dt>{statusText("Process RSS", "进程常驻内存")}</dt>
              <dd className="font-medium text-foreground">
                {point ? statusBytes(point.rss) : "—"}
              </dd>
            </div>
            <div>
              <dt>{statusText("5xx failure rate", "5xx 错误率")}</dt>
              <dd className="font-medium text-foreground">
                {point === null
                  ? "—"
                  : point.req > 0
                    ? formatPct((point.err / point.req) * 100)
                    : statusText("No requests", "无请求")}
              </dd>
              {settings && (
                <dd className="mt-1">
                  <MetricAlert field="server_5xx_pct" threshold={settings.server_5xx_pct} />
                </dd>
              )}
            </div>
            <div>
              <dt>{statusText("In-flight requests", "处理中请求")}</dt>
              <dd className="font-medium text-foreground">{point?.in_flight ?? "—"}</dd>
            </div>
            <div>
              <dt>{statusText("Open connections", "打开的连接")}</dt>
              <dd className="font-medium text-foreground">{point?.websockets ?? "—"}</dd>
            </div>
          </dl>
        </>
      )}
    </div>
  );
}

export function StatusCardGrid({ children }: { children: ReactNode }) {
  return (
    <div className="@container/status-cards" data-testid="system-status-grid">
      <div
        className={cn(
          "grid grid-cols-1 gap-3",
          "@min-[34rem]/status-cards:grid-cols-2",
          "@min-[52rem]/status-cards:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)_minmax(0,1.05fr)]",
        )}
      >
        {children}
      </div>
    </div>
  );
}

function machineCpuShare(cpu: number, logicalCpus: number | null | undefined): string {
  return logicalCpus && logicalCpus > 0 ? formatPct(cpu / logicalCpus) : "—";
}

function cpuReading(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100
    ? value
    : null;
}

function WorkCapacity({
  signal,
  cpu,
  latestCpu,
  sampledAtMs,
  pressure,
  presence,
  userIdleS,
  process,
  children,
}: {
  signal: AgentSignal;
  cpu: number | null;
  latestCpu: number | null;
  sampledAtMs: number;
  pressure?: SystemMemoryPressure["grade"] | null;
  presence?: PresenceState;
  userIdleS?: number | null;
  process?: { name: string; cpu: number; logicalCpus?: number | null } | null;
  children?: ReactNode;
}) {
  const timestamp = Number.isFinite(sampledAtMs) ? new Date(sampledAtMs) : null;
  return (
    <details className="group/cpu min-w-0 rounded-lg border bg-muted/20" data-testid="cpu-capacity">
      <summary className="grid min-h-11 cursor-pointer list-none grid-cols-[minmax(0,1fr)_auto] items-start gap-x-3 gap-y-1 px-3 py-2 [&::-webkit-details-marker]:hidden">
        <span
          className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1"
          data-testid="cpu-capacity-answer"
        >
          <StatusBadge state={signal.state}>{signal.label}</StatusBadge>
          {signal.reason && (
            <span className="min-w-0 text-xs text-muted-foreground wrap-anywhere">
              {signal.reason}
            </span>
          )}
        </span>
        <span className="inline-flex shrink-0 items-center gap-1 py-1 text-xs font-medium whitespace-nowrap text-primary">
          {statusText("CPU details", "详情")}
          <ChevronDownIcon className="size-3.5 group-open/cpu:rotate-180" aria-hidden="true" />
        </span>
        <span className="col-span-2 text-xs text-muted-foreground">
          <ReadingPair name={statusText("Machine CPU · 1 minute", "整机 CPU · 1 分钟")}>
            {cpu === null ? NOT_ENOUGH_DATA : formatPct(cpu)}
          </ReadingPair>
          {presence && (
            <ReadingPair name={statusText("Foreground", "前台状态")}>
              {PRESENCE_LABELS[presence]}
            </ReadingPair>
          )}
          {process && process.logicalCpus && process.logicalCpus > 0 && (
            <span data-testid="cpu-process-share">
              <ReadingPair name={process.name}>
                {machineCpuShare(process.cpu, process.logicalCpus)}
              </ReadingPair>
            </span>
          )}
        </span>
      </summary>
      <div className="border-t px-3 py-2">
        <div className="min-w-0 space-y-1 py-1 text-xs text-muted-foreground">
          {latestCpu !== null && (
            <ReadingPair name={statusText("Machine CPU · latest sample", "整机 CPU · 最新采样")}>
              {formatPct(latestCpu)}
            </ReadingPair>
          )}
          {pressure && (
            <ReadingPair name={statusText("Memory pressure", "内存压力")}>
              {PRESSURE_LABELS[pressure]}
            </ReadingPair>
          )}
          {userIdleS != null && (
            <ReadingPair name={statusText("User idle", "用户空闲")}>
              {formatAge(userIdleS)}
            </ReadingPair>
          )}
          <ReadingPair name={statusText("Sampled at", "采样时间")}>
            {timestamp ? (
              <time dateTime={timestamp.toISOString()}>{timestamp.toLocaleString(uiLanguage)}</time>
            ) : (
              "—"
            )}
          </ReadingPair>
        </div>
        {children}
        {process && (
          <div
            className="mt-2 border-t pt-1 text-xs text-muted-foreground"
            data-testid="cpu-process-time"
          >
            <ReadingPair name={process.name}>{formatPct(process.cpu)}</ReadingPair>
            {statusText(
              "CPU time: 100% equals one fully busy logical processor.",
              "这里按单个逻辑处理器计算，100% 相当于用满一个。",
            )}
          </div>
        )}
      </div>
    </details>
  );
}

function filterActiveStatusEntries(
  entries: SystemHostStatusEntry[] | undefined,
  nowMs: number,
): SystemHostStatusEntry[] {
  return (entries ?? []).filter((entry) => {
    const expiresMs = Date.parse(entry.expires_at);
    return Number.isFinite(expiresMs) && expiresMs > nowMs;
  });
}

export function ServerCard({
  server,
  threshold,
  settings,
  nowMs,
}: {
  server: SystemServerStatus;
  threshold: number | null;
  /** The alert lines, known to admins only; absent leaves the metrics plain. */
  settings: SystemStatusSettings | null;
  nowMs: number;
}) {
  const history = useSystemHistory("server");
  const point = server.last_point;
  const machine = server.machine ?? null;
  const entries = history.data ?? [];
  const cpuCount = server.cpu_count && server.cpu_count > 0 ? server.cpu_count : null;
  const machineHistory = entries.flatMap((entry) => {
    const cpu =
      "cpu" in entry ? cpuReading(entry.machine_cpu_pct_60s ?? entry.machine_cpu_pct) : null;
    return cpu === null ? [] : [{ t: entry.t, cpu }];
  });
  const hasMachineHistory = machineHistory.length > 0;
  const cpuHistory = hasMachineHistory
    ? machineHistory
    : entries.flatMap((entry) =>
        "cpu" in entry && Number.isFinite(entry.cpu) && entry.cpu >= 0
          ? [{ t: entry.t, cpu: entry.cpu }]
          : [],
      );
  const firstEntry = cpuHistory[0];
  const chartThreshold = hasMachineHistory && cpuCount !== null ? threshold : null;
  const chartLabel = hasMachineHistory
    ? statusText("Server CPU, last 24 hours", "服务端整机 CPU · 最近 24 小时")
    : statusText(
        "Server process CPU per logical processor, last 24 hours",
        "服务进程 CPU · 按单个逻辑处理器 · 最近 24 小时",
      );
  const machineSampledAtMs =
    machine?.sampled_at !== null && machine?.sampled_at !== undefined
      ? Date.parse(machine.sampled_at)
      : Number.NaN;
  const sampledAtMs = Number.isFinite(machineSampledAtMs)
    ? machineSampledAtMs
    : point !== null
      ? point.t * 1000
      : Number.NaN;
  const stale = Number.isFinite(sampledAtMs) && isStale(sampledAtMs, SERVER_STALE_AFTER_S, nowMs);
  const activeStatusEntries = filterActiveStatusEntries(server.status_entries, nowMs);
  const cpuFresh = Number.isFinite(sampledAtMs) && !stale;
  const cpu = cpuFresh ? cpuReading(machine?.cpu_pct_60s) : null;
  const memAvail = machine?.mem_available ?? null;
  const memTotal = machine?.mem_total ?? null;
  const swapUsed = machine?.swap_used ?? null;
  const swapTotal = machine?.swap_total ?? null;
  const swapoutPerS = machine?.swapout_per_s ?? null;
  const pressure = machine?.memory_pressure ?? null;
  const load1 = machine?.load1 ?? point?.load1 ?? null;
  const loadPerCore =
    machine?.load_per_core ?? (load1 !== null && cpuCount !== null ? load1 / cpuCount : null);
  const memUsed =
    memAvail !== null && memTotal !== null && memTotal > 0 ? memTotal - memAvail : null;
  const memPct = memUsed !== null && memTotal ? (memUsed / memTotal) * 100 : null;
  const process =
    point !== null && !isStale(point.t * 1000, SERVER_STALE_AFTER_S, nowMs)
      ? { name: statusText("Server process", "服务进程"), cpu: point.cpu, logicalCpus: cpuCount }
      : null;
  const pressureDetail =
    pressure &&
    typeof pressure.psi_some_avg60 === "number" &&
    typeof pressure.psi_full_avg60 === "number" ? (
      <>
        <ReadingPair name={statusText("Some stalled", "部分阻塞")}>
          {formatPct(pressure.psi_some_avg60)}
        </ReadingPair>
        <ReadingPair name={statusText("All stalled", "全部阻塞")}>
          {formatPct(pressure.psi_full_avg60)}
        </ReadingPair>
        <span className="mt-1 block border-t pt-1">
          {statusText("Last 60 seconds", "过去 60 秒")}
        </span>
      </>
    ) : undefined;
  return (
    <section className={CARD_CLASS} data-testid="system-status-server-card">
      <div
        className="col-span-full flex min-w-0 flex-wrap content-start items-center gap-x-3 gap-y-2 border-b border-border/60 pb-2.5"
        data-status-row="header"
      >
        <h2 className="text-ui font-semibold">{statusText("Server", "服务端")}</h2>
        <StatePill state="online" />
        {Number.isFinite(sampledAtMs) && (
          <Freshness sampledAtMs={sampledAtMs} staleAfterS={SERVER_STALE_AFTER_S} nowMs={nowMs} />
        )}
      </div>
      <div
        className="min-w-0 @min-[34rem]/status-cards:col-start-1 @min-[34rem]/status-cards:row-start-2 @min-[52rem]/status-cards:col-start-1 @min-[52rem]/status-cards:col-span-1 @min-[52rem]/status-cards:row-start-2"
        data-status-row="cpu"
      >
        <WorkCapacity
          signal={AGENT_SESSION_SIGNAL.unknown}
          cpu={cpu}
          latestCpu={cpuFresh ? cpuReading(machine?.cpu_pct) : null}
          sampledAtMs={sampledAtMs}
          pressure={(cpuFresh ? pressure?.grade : null) ?? "unknown"}
          process={process}
        >
          {firstEntry !== undefined && (
            <>
              {!hasMachineHistory && (
                <p className="mt-2 text-xs text-muted-foreground">{chartLabel}</p>
              )}
              <Sparkline
                points={cpuHistory.map(({ cpu: pointCpu }) => pointCpu)}
                threshold={chartThreshold}
                thresholdLabel={
                  chartThreshold === null ? undefined : `${formatThreshold(chartThreshold)}%`
                }
                label={chartLabel}
                className="mt-3"
                latest={stale ? "stale" : "live"}
              />
              <SparklineAxis firstT={firstEntry.t} nowMs={nowMs} />
            </>
          )}
          {cpuFresh && load1 !== null && (
            <div className="mt-2 text-xs text-muted-foreground">
              {loadPerCore !== null && (
                <ReadingPair name={statusText("Load per logical CPU", "每逻辑处理器负载")}>
                  {loadPerCore.toFixed(2)}
                  {statusText(" / core", " / 核")}
                </ReadingPair>
              )}
              <ReadingPair name={statusText("Total load", "总负载")}>
                {formatLoad(load1)}
              </ReadingPair>
            </div>
          )}
          {cpuFresh && pressureDetail && (
            <div className="mt-2 text-xs text-muted-foreground">{pressureDetail}</div>
          )}
          {settings !== null && (
            <div className="mt-2">
              <MetricAlert
                field="cpu_pct"
                threshold={settings.cpu_pct}
                sustainMinutes={settings.cpu_sustain_min}
              />
            </div>
          )}
        </WorkCapacity>
      </div>
      <CardResources
        memoryPct={memPct}
        memoryUsed={memUsed}
        memoryTotal={memTotal}
        diskPct={point?.disk_pct ?? null}
        swapUsed={swapUsed}
        swapTotal={swapTotal}
        swapoutPerS={swapoutPerS}
        settings={settings}
        gpuEmptyReason={statusText("Sampling not connected", "未接入采样")}
      />
      <StatusEntries entries={activeStatusEntries} nowMs={nowMs} testIdPrefix="server-status" />
      <CardService point={point} settings={settings} />
    </section>
  );
}

interface ProcessNode {
  row: SystemProcessRow;
  key: string;
  children: ProcessNode[];
  /** Own CPU plus every descendant's, matching the row's rendered value. */
  cpu: number;
  rss: number;
}

/** Nest rows by ``ppid``; roots are rows whose parent is not in the payload. */
function buildProcessTree(processes: SystemProcessRow[]): ProcessNode[] {
  const nodes: ProcessNode[] = processes.map((row, index) => ({
    row,
    key: String(index),
    children: [],
    cpu: row.cpu_pct,
    rss: row.rss,
  }));
  // Folded rows carry pid 0, so they can never be anyone's parent.
  const byPid = new Map<number, ProcessNode>();
  for (const node of nodes) {
    if (node.row.role !== "folded") byPid.set(node.row.pid, node);
  }
  const roots: ProcessNode[] = [];
  for (const node of nodes) {
    const parent = byPid.get(node.row.ppid);
    if (parent !== undefined && parent !== node) parent.children.push(node);
    else roots.push(node);
  }
  const accumulate = (node: ProcessNode): void => {
    for (const child of node.children) {
      accumulate(child);
      node.cpu += child.cpu;
      node.rss += child.rss;
    }
    node.children.sort((a, b) => b.row.cpu_pct - a.row.cpu_pct);
  };
  for (const root of roots) accumulate(root);
  roots.sort((a, b) => b.row.cpu_pct - a.row.cpu_pct);
  return roots;
}

function ProcessRows({
  nodes,
  sessionTitles,
  nowS,
  logicalCpus,
  cpuLabel,
  depth = 0,
}: {
  nodes: ProcessNode[];
  sessionTitles: Map<string, string>;
  nowS: number;
  logicalCpus?: number | null;
  cpuLabel: string;
  depth?: number;
}) {
  return (
    <>
      {nodes.map((node) => (
        <Fragment key={node.key}>
          <tr data-depth={depth}>
            <td className="py-1 pr-3" style={{ paddingLeft: `min(35%, ${depth * 16 + 4}px)` }}>
              <span
                className="block truncate font-mono text-xs"
                title={
                  node.row.role === "folded"
                    ? node.row.name
                    : `${node.row.name} · pid ${node.row.pid}`
                }
              >
                {processLabel(node.row)}
              </span>
            </td>
            <td className="py-1 pr-3 text-xs text-muted-foreground">
              {node.row.session_id !== null ? (
                <Link
                  to={`/c/${node.row.session_id}`}
                  className="block truncate underline"
                  title={sessionLabel(node.row.session_id, sessionTitles)}
                >
                  {sessionLabel(node.row.session_id, sessionTitles)}
                </Link>
              ) : (
                "—"
              )}
            </td>
            <td className="py-1 pr-3 text-right whitespace-nowrap tabular-nums">
              <span className="block text-muted-foreground @[28rem]:hidden">{cpuLabel}</span>
              {logicalCpus ? machineCpuShare(node.cpu, logicalCpus) : formatPct(node.cpu)}
            </td>
            <td className="py-1 pr-3 text-right whitespace-nowrap tabular-nums">
              <span className="block text-muted-foreground @[28rem]:hidden">
                {statusText("Memory", "内存")}
              </span>
              {statusBytes(node.rss)}
            </td>
            <td className="py-1 text-right tabular-nums">
              <span className="block text-muted-foreground @[28rem]:hidden">
                {statusText("Uptime", "运行时间")}
              </span>
              {formatUptime(node.row.started_at, nowS)}
            </td>
          </tr>
          {node.children.length > 0 && (
            <ProcessRows
              nodes={node.children}
              sessionTitles={sessionTitles}
              nowS={nowS}
              logicalCpus={logicalCpus}
              cpuLabel={cpuLabel}
              depth={depth + 1}
            />
          )}
        </Fragment>
      ))}
    </>
  );
}

// The page ticks every second; the tree re-renders on a new snapshot or a new minute.
const ProcessTree = memo(function ProcessTree({
  processes,
  sessionTitles,
  nowS,
  logicalCpus,
}: {
  processes: SystemProcessRow[];
  sessionTitles: Map<string, string>;
  nowS: number;
  logicalCpus?: number | null;
}) {
  const roots = buildProcessTree(processes);
  const cores = logicalCpus && logicalCpus > 0 ? logicalCpus : undefined;
  const cpuLabel = cores
    ? statusText("Machine CPU", "整机 CPU")
    : statusText("CPU per logical processor", "按单个逻辑处理器");
  return (
    <div className="@container max-h-80 overflow-auto" data-testid="process-tree-scroll">
      <table
        className="w-full table-fixed @max-[28rem]:block @max-[28rem]:[&_colgroup]:hidden @max-[28rem]:[&_thead]:sr-only @max-[28rem]:[&_tbody]:block @max-[28rem]:[&_tr]:grid @max-[28rem]:[&_tr]:grid-cols-6 @max-[28rem]:[&_td]:col-span-2 @max-[28rem]:[&_td]:min-w-0 @max-[28rem]:[&_td:nth-child(-n+2)]:col-span-3 @max-[28rem]:[&_td]:pr-1 @max-[28rem]:[&_td]:whitespace-normal @max-[28rem]:[&_td]:text-xs"
        data-testid="process-tree"
      >
        <colgroup>
          <col />
          <col />
          <col className="w-14" />
          <col className="w-20" />
          <col className="w-24" />
        </colgroup>
        <thead>
          <tr className="text-xs text-muted-foreground">
            <th className="sticky top-0 z-10 bg-card-solid py-1 pr-3 text-left font-medium">
              Process
            </th>
            <th className="sticky top-0 z-10 bg-card-solid py-1 pr-3 text-left font-medium">
              Session
            </th>
            <th className="sticky top-0 z-10 bg-card-solid py-1 pr-3 text-right font-medium">
              {cpuLabel}
            </th>
            <th className="sticky top-0 z-10 bg-card-solid py-1 pr-3 text-right font-medium">
              Memory
            </th>
            <th className="sticky top-0 z-10 bg-card-solid py-1 text-right font-medium">Uptime</th>
          </tr>
        </thead>
        <tbody>
          <ProcessRows
            nodes={roots}
            sessionTitles={sessionTitles}
            nowS={nowS}
            logicalCpus={cores}
            cpuLabel={cpuLabel}
          />
        </tbody>
      </table>
    </div>
  );
});

const LOAD_LEVEL_LABELS: Record<SystemHostLoadLevel, string> = {
  spare: "Spare capacity",
  normal: "Normal",
  heavy_hold: "Heavy-work advisory",
  new_session_hold: "New sessions waiting",
  unknown: "Incomplete data",
};

const LOAD_LEVEL_STATES = {
  spare: "ok",
  normal: "ok",
  heavy_hold: "warn",
  new_session_hold: "alert",
  unknown: "unknown",
} as const;

const ESTIMATE_TITLE =
  "Estimated: this system has no native load average, so the load counts waiting threads plus the busy share of the cores.";

/** Room past the new-session line so a host above it still reads as a position. */
const LOAD_SCALE_HEADROOM = 1.5;

function hostLoadLevelLabel(host: SystemStatusHost, level: SystemHostLoadLevel): string {
  if (host.state === "needs_update") return "Host update needed";
  const label = LOAD_LEVEL_LABELS[level];
  if (level !== "heavy_hold" && level !== "new_session_hold") return label;
  if (host.reason === "memory") {
    const memPct = host.mem_pct ?? null;
    return `${label} (memory${memPct === null ? "" : ` ${formatPct(memPct, 0)}`})`;
  }
  if (host.reason === "cpu") return `${label} (CPU)`;
  if (host.reason === "load") return `${label} (load)`;
  return label;
}

/** Where a value sits on the ruler, in percent of its width. */
function scalePosition(
  point: number,
  lines: SystemLoadLinePair,
  basis: SystemHostLoadBasis,
): number {
  const max = basis === "cpu" ? MAX_CPU_LOAD_LINE : lines.new_session * LOAD_SCALE_HEADROOM;
  return Math.min(100, Math.max(0, (point / max) * 100));
}

/** A tick label stays inside the ruler even when its line is at an edge. */
function tickPosition(
  point: number,
  lines: SystemLoadLinePair,
  basis: SystemHostLoadBasis,
): number {
  return Math.min(96, Math.max(4, scalePosition(point, lines, basis)));
}

/** Room between two tick labels when their lines sit close together, in px. */
const TICK_LABEL_GAP_PX = 34;

/** Minimum horizontal clearance between two measured tick labels, in px. */
const TICK_LABEL_CLEARANCE_PX = 4;

/** Format a ruler's two tick labels with bounded precision; exact values stay in the editor. */
export function formatRulerTicks(
  lines: SystemLoadLinePair,
  basis: SystemHostLoadBasis,
): [string, string] {
  const suffix = basis === "cpu" ? "%" : "";
  const fmt = (value: number, maxDecimals: number) =>
    `${Number(value.toFixed(maxDecimals))}${suffix}`;
  const oneDec: [string, string] = [fmt(lines.heavy, 1), fmt(lines.new_session, 1)];
  if (oneDec[0] !== oneDec[1]) return oneDec;
  return [fmt(lines.heavy, 2), fmt(lines.new_session, 2)];
}

/**
 * Move tick labels apart until none overlaps its neighbour while keeping their
 * order; the marks on the bar keep the true positions. When `labelWidths` are
 * provided, spacing and edge bounds honour each label's measured width.
 */
export function fanOutLabels(
  positions: number[],
  gap: number,
  width: number,
  labelWidths?: number[],
): number[] {
  if (positions.length < 2 || width <= 0) return positions;
  const order = positions
    .map((position, index) => ({ position, index }))
    .sort((left, right) => left.position - right.position);
  const placed = order.map((entry) => entry.position);
  const widths =
    labelWidths !== undefined && labelWidths.length === positions.length
      ? order.map((entry) => Math.max(0, labelWidths[entry.index] ?? 0))
      : null;
  const pairGap = (index: number) =>
    widths === null
      ? gap
      : Math.max(gap, (widths[index - 1] + widths[index]) / 2 + TICK_LABEL_CLEARANCE_PX);
  const edgeHalf = (index: number) =>
    widths === null ? gap / 2 : Math.max(gap / 2, widths[index] / 2);

  for (let index = 1; index < placed.length; index += 1) {
    const overlap = placed[index - 1] + pairGap(index) - placed[index];
    if (overlap <= 0) continue;
    placed[index - 1] -= overlap / 2;
    placed[index] += overlap / 2;
  }
  // Keep every label's box inside the ruler, then restore each pair's gap
  // spreading leftwards from the right edge.
  for (let index = 0; index < placed.length; index += 1) {
    const half = edgeHalf(index);
    placed[index] = Math.min(width - half, Math.max(half, placed[index]));
  }
  const last = placed.length - 1;
  const lastHalf = edgeHalf(last);
  if (placed[last] > width - lastHalf) placed[last] = width - lastHalf;
  for (let index = last; index > 0; index -= 1) {
    const needed = pairGap(index);
    if (placed[index] - placed[index - 1] < needed) placed[index - 1] = placed[index] - needed;
  }
  const out = [...positions];
  order.forEach((entry, index) => {
    out[entry.index] = Math.max(0, placed[index]);
  });
  return out;
}

/** The ruler's own width, so tick labels can be laid out in real pixels. */
function useRulerWidth(ref: RefObject<HTMLDivElement | null>): number {
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const node = ref.current;
    if (node === null) return;
    const measure = () => setWidth(node.getBoundingClientRect().width);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

type LineName = "heavy" | "new_session";

const LINE_TITLES: Record<LineName, string> = {
  heavy: "Heavy work",
  new_session: "No new session",
};

/**
 * The editor behind one tick: this host's value for that line, Enter to save,
 * Esc to leave, and "Reset to default" once this host has lines of its own.
 * The pair has to satisfy the server's rule before it is sent.
 */
function HostLineEditor({
  host,
  line,
  lines,
  basis,
  hasOwnLines,
  onClose,
}: {
  host: SystemStatusHost;
  line: LineName;
  lines: SystemLoadLinePair;
  basis: SystemHostLoadBasis;
  hasOwnLines: boolean;
  onClose: () => void;
}) {
  const update = useUpdateSystemStatusSettings();
  const [text, setText] = useState(String(lines[line]));
  const [error, setError] = useState<string | null>(null);
  const isCpu = basis === "cpu";
  const maxLine = isCpu ? MAX_CPU_LOAD_LINE : MAX_LOAD_LINE;
  const unitLabel = isCpu ? "% CPU" : "per core";

  const save = () => {
    const typed = parseLoadLine(text);
    const pair: SystemLoadLinePair =
      line === "heavy"
        ? { heavy: typed, new_session: lines.new_session }
        : { heavy: lines.heavy, new_session: typed };
    const invalid = isCpu
      ? cpuLoadLinePairError(pair.heavy, pair.new_session)
      : loadLinePairError(pair.heavy, pair.new_session);
    if (invalid !== null) {
      setError(invalid);
      return;
    }
    setError(null);
    const patch: SystemStatusSettingsUpdate = isCpu
      ? { cpu_load_lines: { hosts: { [host.host_id]: pair } } }
      : { load_lines: { hosts: { [host.host_id]: pair } } };
    update.mutate(patch, {
      onSuccess: onClose,
      onError: (failure) => setError(failure.message),
    });
  };

  const resetToDefault = () => {
    setError(null);
    const patch: SystemStatusSettingsUpdate = isCpu
      ? { cpu_load_lines: { hosts: { [host.host_id]: null } } }
      : { load_lines: { hosts: { [host.host_id]: null } } };
    update.mutate(patch, {
      onSuccess: onClose,
      onError: (failure) => setError(failure.message),
    });
  };

  return (
    <form
      className="flex flex-col gap-2"
      data-testid={`host-line-form-${line}`}
      onSubmit={(event) => {
        event.preventDefault();
        save();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          onClose();
          return;
        }
        // Enter saves from the value field only, so a focused Reset keeps its
        // own action; the implicit submit is suppressed so nothing sends twice.
        if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
          event.preventDefault();
          save();
        }
      }}
    >
      <p className="text-sm font-medium">
        {LINE_TITLES[line]} ({unitLabel})
      </p>
      <Input
        autoFocus
        type="number"
        min={0}
        max={maxLine}
        step="any"
        aria-label={`${LINE_TITLES[line]} (${unitLabel})`}
        className="h-9 w-24 text-right tabular-nums"
        value={text}
        onChange={(event) => {
          setText(event.target.value);
          setError(null);
        }}
      />
      <p className="text-xs text-muted-foreground">
        {line === "heavy"
          ? "At or above it, agents see an advisory hold for discretionary work (test queues manage test admission separately)."
          : `Must be above Heavy work, at most ${String(maxLine)}. New child sessions wait here.`}
      </p>
      {error !== null && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" size="sm" loading={update.isPending}>
          Save
        </Button>
        {hasOwnLines && (
          <Button type="button" size="sm" variant="ghost" onClick={resetToDefault}>
            Reset to default
          </Button>
        )}
      </div>
    </form>
  );
}

/**
 * The load ruler: the two lines as numbered ticks on a scale, each a button an
 * admin opens to change this host's value, the bands below them, and the
 * current load/CPU as a dot. A member sees the same numbers, unclickable.
 */
function LoadRuler({
  host,
  lines,
  basis,
  hasOwnLines,
  value,
  isAdmin,
}: {
  host: SystemStatusHost;
  lines: SystemLoadLinePair;
  basis: SystemHostLoadBasis;
  hasOwnLines: boolean;
  value: number | null;
  isAdmin: boolean;
}) {
  const [editing, setEditing] = useState<LineName | null>(null);
  const ticksRef = useRef<HTMLDivElement | null>(null);
  const labelRefs = useRef<[HTMLDivElement | null, HTMLDivElement | null]>([null, null]);
  const width = useRulerWidth(ticksRef);
  const isCpu = basis === "cpu";
  const lineNames = Object.keys(LINE_TITLES) as LineName[];
  const [heavyLabel, newSessionLabel] = formatRulerTicks(lines, basis);
  const tickLabels: [string, string] = [heavyLabel, newSessionLabel];
  const [labelWidths, setLabelWidths] = useState<[number, number] | undefined>(undefined);
  useEffect(() => {
    const labels: [string, string] = [heavyLabel, newSessionLabel];
    const next: [number, number] = [0, 0];
    for (let index = 0; index < 2; index += 1) {
      const measured = labelRefs.current[index]?.getBoundingClientRect().width ?? 0;
      next[index] = Math.max(measured, labels[index].length * 7 + 10);
    }
    setLabelWidths((prev) =>
      prev !== undefined && prev[0] === next[0] && prev[1] === next[1] ? prev : next,
    );
  }, [heavyLabel, newSessionLabel, width]);
  const natural = lineNames.map((line) => (tickPosition(lines[line], lines, basis) / 100) * width);
  const placed = width > 0 ? fanOutLabels(natural, TICK_LABEL_GAP_PX, width, labelWidths) : null;
  const spareCeiling = isCpu
    ? Math.min(60, Math.max(5, lines.heavy - 10))
    : Math.min(1, lines.heavy);
  const valueAria = isCpu
    ? value === null
      ? "No current CPU reading"
      : `${value.toFixed(1)}% CPU`
    : value === null
      ? "No current load"
      : `${value.toFixed(2)} per core`;
  const tickSuffix = isCpu ? "%" : "";
  return (
    <div className="mt-2" data-testid="host-load-ruler">
      <div className="relative h-6" ref={ticksRef}>
        {placed !== null &&
          lineNames.map((line, index) => (
            // The mark keeps the value's own place when the label beside it has
            // to move over to clear its neighbour.
            <span
              key={line}
              aria-hidden="true"
              className="absolute bottom-0 h-2 w-px bg-current opacity-40"
              data-testid={`host-load-mark-${line}`}
              style={{ left: `${natural[index]}px` }}
            />
          ))}
        {lineNames.map((line, index) => {
          const tone =
            line === "heavy"
              ? "text-amber-700 dark:text-amber-400"
              : "text-red-700 dark:text-red-400";
          const label = tickLabels[index];
          return (
            <div
              key={line}
              ref={(node) => {
                labelRefs.current[index] = node;
              }}
              className="absolute top-0 -translate-x-1/2 whitespace-nowrap"
              style={{
                left:
                  placed === null
                    ? `${tickPosition(lines[line], lines, basis)}%`
                    : `${placed[index]}px`,
              }}
            >
              {isAdmin ? (
                <Popover
                  open={editing === line}
                  onOpenChange={(next) => setEditing(next ? line : null)}
                >
                  <PopoverTrigger asChild>
                    <button
                      type="button"
                      data-testid={`host-load-tick-${line}`}
                      aria-label={`${LINE_TITLES[line]} line, currently ${String(lines[line])} ${isCpu ? "percent CPU" : "per core"}. Click to change it for this host.`}
                      className={cn(
                        "min-h-6 min-w-6 rounded-sm px-1 text-xs font-semibold tabular-nums outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring",
                        tone,
                      )}
                    >
                      {label}
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="center" side="top" className="w-64">
                    <HostLineEditor
                      host={host}
                      line={line}
                      lines={lines}
                      basis={basis}
                      hasOwnLines={hasOwnLines}
                      onClose={() => setEditing(null)}
                    />
                  </PopoverContent>
                </Popover>
              ) : (
                <span
                  data-testid={`host-load-tick-${line}`}
                  className={cn("px-1 text-xs font-semibold tabular-nums", tone)}
                >
                  {label}
                </span>
              )}
            </div>
          );
        })}
      </div>
      <div
        role="img"
        aria-label={`${valueAria}; heavy work ${String(lines.heavy)}${tickSuffix}, no new session ${String(lines.new_session)}${tickSuffix}`}
        className="relative mt-1 h-2 rounded-full bg-muted"
        data-testid="host-load-scale"
      >
        <span
          className="absolute inset-y-0 left-0 rounded-l-full bg-emerald-500/25"
          style={{ width: `${scalePosition(spareCeiling, lines, basis)}%` }}
        />
        <span
          className="absolute inset-y-0 bg-amber-500/30"
          style={{
            left: `${scalePosition(lines.heavy, lines, basis)}%`,
            width: `calc(${scalePosition(lines.new_session, lines, basis)}% - ${scalePosition(lines.heavy, lines, basis)}%)`,
          }}
        />
        <span
          className="absolute inset-y-0 right-0 rounded-r-full bg-red-500/30"
          style={{ left: `${scalePosition(lines.new_session, lines, basis)}%` }}
        />
        <span
          className="absolute -top-1 h-4 w-0.5 -translate-x-1/2 bg-amber-600 dark:bg-amber-400"
          style={{ left: `${scalePosition(lines.heavy, lines, basis)}%` }}
          data-testid="host-load-heavy-mark"
        />
        <span
          className="absolute -top-1 h-4 w-0.5 -translate-x-1/2 bg-red-600 dark:bg-red-400"
          style={{ left: `${scalePosition(lines.new_session, lines, basis)}%` }}
          data-testid="host-load-new-session-mark"
        />
        {value !== null && (
          <span
            className="absolute top-1/2 size-3 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-card bg-foreground"
            style={{ left: `${scalePosition(value, lines, basis)}%` }}
            data-testid="host-load-marker"
          />
        )}
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1">
          <span className="h-2.5 w-0.5 bg-amber-600 dark:bg-amber-400" aria-hidden="true" />
          Heavy work
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="h-2.5 w-0.5 bg-red-600 dark:bg-red-400" aria-hidden="true" />
          No new session
        </span>
        {hasOwnLines && (
          <span
            className="inline-flex items-center gap-1 font-medium text-foreground"
            data-testid="host-load-own-lines"
          >
            <span className="size-1.5 shrink-0 rounded-full bg-pink-500" aria-hidden="true" />
            Own lines
          </span>
        )}
      </div>
    </div>
  );
}

/**
 * The Load / Mode row: load per core (POSIX) or 60 s CPU % (Windows), the
 * host's level with reason and elapsed since-time, the ruler, and queued child
 * sessions.
 */
function HostLoad({
  host,
  isAdmin,
  nowMs,
  fresh,
}: {
  host: SystemStatusHost;
  isAdmin: boolean;
  nowMs: number;
  fresh: boolean;
}) {
  const level = fresh ? (host.level ?? "unknown") : "unknown";
  const basis: SystemHostLoadBasis = host.level_basis === "cpu" ? "cpu" : "load";
  const isCpu = basis === "cpu";
  const tone = host.state === "needs_update" ? "warn" : LOAD_LEVEL_STATES[level];
  const perCore = fresh ? (host.load_per_core ?? null) : null;
  const loadEquiv = fresh ? (host.load_equiv ?? null) : null;
  const cpu60s = fresh
    ? cpuReading(host.cpu_pct?.["60s"] ?? host.last_snapshot?.machine.cpu_pct_60s)
    : null;
  const cores = host.cpu_count ?? null;
  const lines = isCpu ? host.cpu_lines : host.lines;
  const hasOwnLines = isCpu ? host.cpu_lines_source === "host" : host.lines_source === "host";
  const readingExpired = !fresh || level === "unknown";
  const rulerValue = readingExpired ? null : isCpu ? cpu60s : perCore;
  const queued = host.queued_children ?? 0;
  const levelSinceMs =
    host.level_since !== null && host.level_since !== undefined
      ? Date.parse(host.level_since)
      : Number.NaN;
  const showSince =
    Number.isFinite(levelSinceMs) && host.state !== "needs_update" && !readingExpired;
  return (
    <div
      className="mt-3 rounded-lg border p-2.5 wrap-anywhere"
      data-testid={`host-load-${host.host_id}`}
    >
      <div className="text-xs text-muted-foreground">
        {statusText("Scheduler reading", "调度读数")}
      </div>
      {!isCpu && (
        <p className="text-xs text-muted-foreground">
          {statusText(
            "Load per logical processor is the average number of tasks running or waiting for CPU, divided by the number of logical processors. The scheduler changes level after three consecutive minute readings.",
            "每核负载是平均有多少个任务在用或排队等 CPU，除以逻辑处理器数。调度等级由连续三分钟的读数决定。",
          )}
        </p>
      )}
      <div className="flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 text-ui">
        {isCpu ? (
          <>
            {cpu60s === null ? (
              <span className="text-muted-foreground">No CPU reading</span>
            ) : (
              <span className="font-semibold tabular-nums">
                {statusText("CPU 60s", "CPU · 1 分钟")} {formatPct(cpu60s)}
              </span>
            )}
            {cores !== null && (
              <span className="text-muted-foreground tabular-nums" data-testid="host-load-cores">
                ({cores} {statusText(cores === 1 ? "core" : "cores", "核")})
              </span>
            )}
          </>
        ) : (
          <>
            {perCore === null ? (
              <span className="text-muted-foreground">No reading per core</span>
            ) : (
              <span className="font-semibold tabular-nums">
                {perCore.toFixed(2)}
                {statusText(" per core", " / 核")}
              </span>
            )}
            {loadEquiv !== null && cores !== null && (
              <span
                className="text-muted-foreground tabular-nums"
                title={host.estimate ? ESTIMATE_TITLE : undefined}
                data-testid="host-load-equiv"
              >
                ({host.estimate ? statusText("est. ", "估算 ") : ""}
                {loadEquiv.toFixed(1)} / {cores}
                {statusText(" cores", " 核")})
              </span>
            )}
          </>
        )}
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <span
          className="min-w-0"
          data-testid="host-load-level"
          data-level={host.state === "needs_update" ? "needs_update" : level}
        >
          <StatusBadge state={tone}>{hostLoadLevelLabel(host, level)}</StatusBadge>
        </span>
        {showSince && (
          <span
            className="text-xs text-muted-foreground tabular-nums"
            data-testid="host-load-since"
            title={new Date(levelSinceMs).toLocaleString()}
          >
            {statusText("for ", "已持续 ")}
            {formatAge((nowMs - levelSinceMs) / 1000)}
          </span>
        )}
      </div>
      {lines !== undefined && (
        <>
          <p className="mt-1 text-xs text-muted-foreground" data-testid="host-heavy-line">
            {statusText("Interim heavy-work line", "现行暂用重活线")} ·{" "}
            {isCpu
              ? formatThreshold(lines.heavy) + "%"
              : lines.heavy.toLocaleString(uiLanguage, {
                  minimumFractionDigits: 1,
                  maximumFractionDigits: 3,
                }) + statusText(" load / core", " 负载 / 核")}
          </p>
          <LoadRuler
            host={host}
            lines={lines}
            basis={basis}
            hasOwnLines={hasOwnLines}
            value={rulerValue}
            isAdmin={isAdmin}
          />
          {queued > 0 && (
            <p
              className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground"
              data-testid="host-load-queued"
            >
              <StatusBadge state="warn">
                {statusText(
                  queued === 1 ? "1 child session queued" : `${queued} child sessions queued`,
                  `${queued} 个子会话排队`,
                )}
              </StatusBadge>{" "}
              {statusText("until this host drops below No new session", "负载低于新会话阈值后启动")}
            </p>
          )}
        </>
      )}
    </div>
  );
}

export function HostCard({
  host,
  threshold,
  thresholdLabel,
  sessionTitles,
  nowMs,
  isAdmin = false,
  controlHost,
  ownedHost,
}: {
  host: SystemStatusHost;
  threshold: number | null;
  /** Label for the chart's alert line, when the alert is known. */
  thresholdLabel?: string;
  sessionTitles: Map<string, string>;
  nowMs: number;
  /** Shows the ruler's per-host line edit. */
  isAdmin?: boolean;
  /** Owned host from /v1/hosts, with current control capabilities. */
  controlHost?: Host;
  /** The same owner's row, for this card's idle-CLI fold. */
  ownedHost?: Host;
}) {
  const history = useSystemHistory(host.host_id);
  const isMobileViewport = useIsMobileViewport();
  const [processesOpen, setProcessesOpen] = useState(false);
  const snapshot = host.last_snapshot;
  const machine = snapshot?.machine ?? null;
  const entries = history.data ?? [];
  const points = entries.map((entry) => ("cpu_avg" in entry ? entry.cpu_avg : entry.cpu));
  const firstEntry = entries[0];
  const name = host.name || host.host_id;
  const sampledAtMs = snapshot === null ? Number.NaN : Date.parse(snapshot.sampled_at);
  const hasSample = snapshot !== null && Number.isFinite(sampledAtMs);
  const staleAfterS = snapshot === null ? 0 : 3 * snapshot.interval_s;
  // Uptime labels change once a minute, so the memoized tree needs no second tick.
  const uptimeNowS = Math.floor(nowMs / 60_000) * 60;
  // Offline hosts say "Last seen …", so they carry no freshness label.
  const showFreshness = hasSample && host.state === "online";
  const loadFresh =
    host.state === "online" &&
    hasSample &&
    !isStale(sampledAtMs, Math.min(staleAfterS, SERVER_STALE_AFTER_S), nowMs);
  const cpu = loadFresh ? cpuReading(host.cpu_pct?.["60s"] ?? machine?.cpu_pct_60s) : null;
  const level = loadFresh ? (host.level ?? "unknown") : "unknown";
  const oldSnapshotCpu =
    host.cpu_pct == null && machine?.cpu_pct_10s === undefined && machine?.cpu_pct_60s === undefined
      ? machine?.cpu_pct
      : undefined;
  const latestCpu = loadFresh
    ? cpuReading(host.cpu_pct?.["10s"] ?? machine?.cpu_pct_10s ?? oldSnapshotCpu)
    : null;
  const pressure = (loadFresh ? host.memory_pressure : null) ?? "unknown";
  const presenceAt = host.presence?.reading_at ? Date.parse(host.presence.reading_at) : sampledAtMs;
  const presence =
    loadFresh && !isStale(presenceAt, SERVER_STALE_AFTER_S, nowMs)
      ? (host.presence?.state ?? "unknown")
      : "unknown";
  const memPct =
    machine !== null && machine.mem_total > 0 ? (machine.mem_used / machine.mem_total) * 100 : null;
  // Explicit null from host_load() clears stale GPU / idle readings even while
  // last_snapshot still holds the older machine payload.
  const gpu = host.gpu !== undefined ? host.gpu : (machine?.gpu ?? null);
  const userIdleS =
    host.user_idle_s !== undefined ? host.user_idle_s : (machine?.user_idle_s ?? null);
  // Drop hook entries as soon as the 1 s clock passes expires_at, even between polls.
  const activeStatusEntries = filterActiveStatusEntries(host.status_entries, nowMs);
  return (
    <section className={CARD_CLASS} data-testid={`host-card-${host.host_id}`}>
      <div
        className="col-span-full min-w-0 border-b border-border/60 pb-2.5"
        data-status-row="header"
      >
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h2 className="min-w-0 text-ui font-semibold wrap-anywhere">{name}</h2>
            <StatePill state={host.state} />
          </div>
          {(showFreshness || controlHost) && (
            <div
              className={cn(
                "flex flex-wrap items-center gap-2",
                isMobileViewport && controlHost ? "w-full justify-between" : "ml-auto",
              )}
            >
              {showFreshness && (
                <Freshness
                  sampledAtMs={sampledAtMs}
                  staleAfterS={staleAfterS}
                  nowMs={nowMs}
                  className="ml-0"
                />
              )}
              {controlHost && (
                <div className="flex items-center gap-2 [&>button]:ml-0 max-md:[&>button]:min-h-10">
                  <HostTerminalLink host={controlHost} />
                  <HostRestartControl host={controlHost} sessionTitles={sessionTitles} />
                </div>
              )}
            </div>
          )}
        </div>
        {host.state === "offline" && (
          <p className="mt-1.5 text-sm text-muted-foreground">
            {host.since === null
              ? "Never connected."
              : statusText(
                  `Last seen ${relativeTime(host.since * 1000)} ago.`,
                  `上次在线 ${statusDuration(nowMs / 1000 - host.since)}前`,
                )}
          </p>
        )}
        {host.state === "needs_update" && machine === null && (
          <p className="mt-1.5 text-sm text-muted-foreground">Update host to see resources.</p>
        )}
      </div>
      <div
        className="min-w-0 @min-[34rem]/status-cards:col-start-1 @min-[34rem]/status-cards:row-start-2 @min-[52rem]/status-cards:col-start-1 @min-[52rem]/status-cards:col-span-1 @min-[52rem]/status-cards:row-start-2"
        data-status-row="cpu"
      >
        <WorkCapacity
          signal={AGENT_SESSION_SIGNAL[level]}
          cpu={cpu}
          latestCpu={latestCpu}
          sampledAtMs={sampledAtMs}
          pressure={pressure}
          presence={presence}
          userIdleS={loadFresh ? userIdleS : null}
          process={
            loadFresh && host.busiest_process
              ? {
                  name: `${statusText("Busiest process", "最忙进程")} · ${host.busiest_process.name}`,
                  cpu: host.busiest_process.cpu_pct,
                  logicalCpus: host.cpu_count,
                }
              : null
          }
        >
          {points.length > 0 && firstEntry !== undefined && (
            <>
              <Sparkline
                points={points}
                threshold={threshold}
                thresholdLabel={thresholdLabel}
                label={`${name} CPU, last 24 hours`}
                className="mt-3"
                latest={hasSample ? (loadFresh ? "live" : "stale") : undefined}
              />
              <SparklineAxis firstT={firstEntry.t} nowMs={nowMs} />
            </>
          )}
          {(machine !== null || host.lines !== undefined || host.cpu_lines !== undefined) && (
            <HostLoad host={host} isAdmin={isAdmin} nowMs={nowMs} fresh={loadFresh} />
          )}
          {snapshot !== null && snapshot.processes.length > 0 && (
            <div className="mt-3 border-t pt-2">
              <button
                type="button"
                className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
                aria-expanded={processesOpen}
                onClick={() => setProcessesOpen((open) => !open)}
              >
                {processesOpen ? (
                  <ChevronDownIcon className="size-3.5" />
                ) : (
                  <ChevronRightIcon className="size-3.5" />
                )}
                {processesOpen
                  ? statusText("Hide processes", "收起进程")
                  : statusText("View processes", "查看进程")}
              </button>
              {processesOpen && (
                <div className="mt-2">
                  <p className="mb-1 text-sm text-muted-foreground">
                    {statusText(
                      "Omnigent processes · parent rows include their children · sorted by CPU",
                      "Omnigent 进程 · 父进程汇总子进程 · 按 CPU 排序",
                    )}
                  </p>
                  <ProcessTree
                    processes={snapshot.processes}
                    sessionTitles={sessionTitles}
                    nowS={uptimeNowS}
                    logicalCpus={host.cpu_count}
                  />
                </div>
              )}
            </div>
          )}
          {ownedHost !== undefined && <CliRetentionFold host={ownedHost} />}
        </WorkCapacity>
      </div>
      <CardResources
        memoryPct={memPct}
        memoryUsed={machine?.mem_used}
        memoryTotal={machine?.mem_total}
        diskPct={
          machine && machine.disk_total > 0 ? (machine.disk_used / machine.disk_total) * 100 : null
        }
        gpu={gpu}
        swapUsed={machine?.swap_used}
        swapTotal={machine?.swap_total}
      />
      <StatusEntries entries={activeStatusEntries} nowMs={nowMs} />
      <CardService />
    </section>
  );
}

export function SystemStatusPage() {
  const isAdmin = useIsAdmin();
  const { data: ownedHosts } = useHosts();
  const nowMs = useSecondTick();
  // `?monitor=1` is how the old Settings link opens this panel; clearing it
  // means a reload does not reopen the panel.
  const [searchParams, setSearchParams] = useSearchParams();
  const monitorOpen = searchParams.get("monitor") === "1";
  const setMonitorOpen = (open: boolean) => {
    const next = new URLSearchParams(searchParams);
    if (open) next.set("monitor", "1");
    else next.delete("monitor");
    setSearchParams(next, { replace: true });
  };
  const status = useSystemStatus({ live: true });
  const testEnvironments = useTestEnvironments();
  // The thresholds are admin-only; members never see the bytes line.
  const settings = useSystemStatusSettings({ enabled: isAdmin });
  const healthCheck = useStartHealthCheck();
  // Titles ride the sidebar's already-loaded rows; no extra request.
  const { data: conversationsData } = useLoadedConversations();
  const sessionTitles = useMemo(() => {
    const titles = new Map<string, string>();
    for (const conversation of conversationsData?.pages.flatMap((page) => page.data) ?? []) {
      if (conversation.title) titles.set(conversation.id, conversation.title);
    }
    return titles;
  }, [conversationsData]);

  if (status.isLoading) {
    return (
      <PageScroll contentClassName="px-4 lg:px-8">
        <p className="text-ui text-muted-foreground">Loading system status…</p>
      </PageScroll>
    );
  }
  if (status.data === undefined) {
    return (
      <PageScroll contentClassName="px-4 lg:px-8">
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
        >
          {status.error instanceof Error ? status.error.message : "Unable to load system status."}
        </p>
      </PageScroll>
    );
  }

  const data = status.data;
  const hostNames = new Map(data.hosts.map((host) => [host.host_id, host.name || host.host_id]));
  const threshold = settings.data?.cpu_pct ?? null;
  const thresholdLabel = threshold === null ? undefined : `${formatThreshold(threshold)}%`;
  return (
    <PageScroll maxWidthClassName="max-w-7xl" contentClassName="px-4 lg:px-8">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-medium">System status</h1>
        <div className="flex flex-wrap items-center gap-2">
          <TestQueuePopover nowMs={nowMs} state={testEnvironments} />
          {isAdmin && (
            <Button
              variant="outline"
              className="shrink-0"
              componentId="system.monitor-settings"
              onClick={() => setMonitorOpen(true)}
            >
              Monitor settings
            </Button>
          )}
          {isAdmin && (
            <Button
              className="shrink-0"
              loading={healthCheck.pending}
              componentId="system.health-check"
              onClick={() => void healthCheck.start()}
            >
              Run health check
            </Button>
          )}
        </div>
      </div>

      {isAdmin && healthCheck.notice !== null && (
        <HealthCheckNoticeBox notice={healthCheck.notice} />
      )}

      {status.isError && (
        <p role="alert" className="mb-4 text-ui text-destructive">
          Unable to refresh system status. Showing the last received data.
        </p>
      )}

      <FindingsBanner
        findings={data.findings}
        hostNames={hostNames}
        sessionTitles={sessionTitles}
      />

      <h2 className="mt-6 mb-2 text-ui font-semibold">{statusText("Hosts", "主机")}</h2>
      {data.hosts.length === 0 && (
        <p className="mb-3 text-ui text-muted-foreground">No hosts connected.</p>
      )}
      <StatusCardGrid>
        {data.server !== null && (
          <ServerCard
            server={data.server}
            threshold={threshold}
            settings={settings.data ?? null}
            nowMs={nowMs}
          />
        )}
        {data.hosts.map((host) => {
          const ownedHost = ownedHosts?.find((owned) => owned.host_id === host.host_id);
          return (
            <HostCard
              key={host.host_id}
              host={host}
              threshold={threshold}
              thresholdLabel={thresholdLabel}
              sessionTitles={sessionTitles}
              nowMs={nowMs}
              isAdmin={isAdmin}
              controlHost={ownedHost}
              ownedHost={ownedHost}
            />
          );
        })}
      </StatusCardGrid>

      <MonitorSettingsDialog
        open={monitorOpen}
        onOpenChange={setMonitorOpen}
        overhead={data.monitor_overhead}
        hostNames={hostNames}
      />
    </PageScroll>
  );
}
