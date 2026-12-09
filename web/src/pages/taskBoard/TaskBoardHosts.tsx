import { CheckIcon, GaugeIcon, MonitorIcon, PauseIcon, WifiOffIcon } from "lucide-react";
import type { SystemHostLoadBasis, SystemStatusHost } from "@/hooks/useSystemStatus";
import { BoardMeter } from "./TaskBoardQuota";
import { FixedPane } from "./BoardPane";
import { hostLabel } from "./boardTags";
import { boardDuration } from "./taskBoardPresentation";
import { useBoardPreferences } from "./taskBoardPreferences";
import { formatDate, formatNumber, t } from "./taskBoardText";
import "./taskBoardHosts.css";

export type HostDisplayLevel =
  "spare" | "normal" | "heavy_hold" | "new_session_hold" | "unknown" | "offline";

export interface HostReading {
  basis: SystemHostLoadBasis;
  load: number | null;
  cpu: number | null;
  heavy: number | null;
  newSession: number | null;
  ratio: number | null;
  memory: number | null;
  gpu: number | null;
  level: HostDisplayLevel;
}

export function hostReading(host: SystemStatusHost): HostReading {
  const cpu60s = host.cpu_pct?.["60s"] ?? host.last_snapshot?.machine.cpu_pct_60s ?? null;
  const basis: SystemHostLoadBasis =
    host.level_basis === "cpu" || (host.load_per_core == null && cpu60s != null) ? "cpu" : "load";
  const online = host.state === "online";
  const readable = online && host.level !== "unknown";
  const load = readable && basis === "load" ? (host.load_per_core ?? null) : null;
  const cpu = online ? cpu60s : null;
  const lines = basis === "cpu" ? host.cpu_lines : host.lines;
  const heavy = lines?.heavy ?? null;
  const newSession = lines?.new_session ?? null;
  const primaryValue = basis === "cpu" ? (readable ? cpu : null) : load;
  const ratio = primaryValue != null && heavy != null && heavy > 0 ? primaryValue / heavy : null;
  const level: HostDisplayLevel = !online
    ? "offline"
    : (host.level ?? (ratio != null ? (ratio >= 1 ? "heavy_hold" : "spare") : "unknown"));
  return {
    basis,
    load,
    cpu,
    heavy,
    newSession,
    ratio,
    memory: host.mem_pct ?? null,
    gpu: host.gpu?.util_pct ?? null,
    level,
  };
}

export function rankedHosts(hosts: SystemStatusHost[]) {
  return [...hosts].sort((a, b) => (hostReading(b).ratio ?? -1) - (hostReading(a).ratio ?? -1));
}

function HostLoad({ host }: { host: SystemStatusHost }) {
  const reading = hostReading(host);
  return reading.ratio == null ? (
    <small>{t(host.state === "offline" ? "hosts.offline" : "quota.unknown")}</small>
  ) : (
    <BoardMeter value={reading.ratio * 100} warm={reading.ratio >= 0.7} hot={reading.ratio >= 1} />
  );
}

function HostLevelBadge({ level }: { level: HostDisplayLevel }) {
  const Icon =
    level === "spare" || level === "normal"
      ? CheckIcon
      : level === "heavy_hold" || level === "new_session_hold"
        ? PauseIcon
        : level === "offline"
          ? WifiOffIcon
          : GaugeIcon;
  return (
    <span className="tb-host-level" data-level={level}>
      <Icon size={12} aria-hidden="true" />
      {t(`hosts.level.${level}`)}
    </span>
  );
}

function clampPct(value: number): number {
  return Math.max(0, Math.min(100, value));
}

export function TaskBoardHostsBand({
  hosts,
  onOpen,
  loading,
  failed,
  retry,
}: {
  hosts: SystemStatusHost[];
  onOpen: () => void;
  loading: boolean;
  failed: boolean;
  retry: () => void;
}) {
  const [{ hostAliases }] = useBoardPreferences();
  const worst = rankedHosts(hosts).slice(0, 2);
  return (
    <section className="tb-host-band" aria-label={t("band.hosts")}>
      <h2>
        {t("band.hosts")}
        {hosts.length > 2 && (
          <button type="button" onClick={onOpen} title={t("band.moreHosts.help")}>
            {t("band.moreHosts", { count: hosts.length - 2 })}
          </button>
        )}
      </h2>
      {failed ? (
        <button type="button" onClick={retry}>
          {t("band.retryFailure", { message: t("hosts.failed"), retry: t("board.retry") })}
        </button>
      ) : !hosts.length ? (
        <p className="tb-band-empty">{t(loading ? "board.loading" : "display.noHosts")}</p>
      ) : (
        <button type="button" className="tb-hostbox" onClick={onOpen}>
          {worst.map((host) => {
            const reading = hostReading(host);
            const hoverTitle =
              reading.basis === "cpu"
                ? t("hosts.hoverCpu", {
                    name: host.name,
                    cpu:
                      reading.cpu == null
                        ? t("quota.unknown")
                        : formatNumber(Math.round(reading.cpu)),
                    heavy: reading.heavy == null ? t("quota.unknown") : formatNumber(reading.heavy),
                    memory:
                      reading.memory == null
                        ? t("quota.unknown")
                        : formatNumber(Math.round(reading.memory)),
                  })
                : t("hosts.hover", {
                    name: host.name,
                    load: reading.load == null ? t("quota.unknown") : formatNumber(reading.load),
                    heavy: reading.heavy == null ? t("quota.unknown") : formatNumber(reading.heavy),
                    memory:
                      reading.memory == null ? t("quota.unknown") : formatNumber(reading.memory),
                  });
            return (
              <span key={host.host_id} title={hoverTitle}>
                <b title={host.name}>
                  {hostLabel({ id: host.host_id, name: host.name }, hostAliases)}
                </b>
                <HostLoad host={host} />
              </span>
            );
          })}
        </button>
      )}
    </section>
  );
}

function HostCard({ host, aliases }: { host: SystemStatusHost; aliases: Record<string, string> }) {
  const reading = hostReading(host);
  const shortName = hostLabel({ id: host.host_id, name: host.name }, aliases);
  const sampledAt = host.last_snapshot?.sampled_at;
  const sampledClock =
    sampledAt && Number.isFinite(Date.parse(sampledAt))
      ? formatDate(Date.parse(sampledAt), { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
      : null;
  const idleS = host.user_idle_s ?? host.last_snapshot?.machine.user_idle_s ?? null;
  const presence =
    idleS == null
      ? null
      : idleS < 300
        ? t("hosts.presence.active")
        : t("hosts.presence.away", { duration: boardDuration(idleS) });
  const levelSinceMs = host.level_since ? Date.parse(host.level_since) : Number.NaN;
  const holdDuration =
    Number.isFinite(levelSinceMs) && Date.now() > levelSinceMs
      ? boardDuration(Math.max(60, Math.round((Date.now() - levelSinceMs) / 1000)))
      : null;
  const holdCause =
    host.reason === "memory"
      ? t("hosts.reason.memory")
      : host.reason === "cpu" || reading.basis === "cpu"
        ? t("hosts.reason.cpu")
        : t("hosts.reason.load");
  const holdNote =
    reading.level === "new_session_hold"
      ? holdDuration
        ? t("hosts.holdNote.newSessionFor", { cause: holdCause, duration: holdDuration })
        : t("hosts.holdNote.newSession", { cause: holdCause })
      : reading.level === "heavy_hold"
        ? holdDuration
          ? t("hosts.holdNote.heavyFor", { cause: holdCause, duration: holdDuration })
          : t("hosts.holdNote.heavy", { cause: holdCause })
        : null;

  const primaryBarClass =
    reading.ratio != null && reading.ratio >= 1
      ? "is-hot"
      : reading.ratio != null && reading.ratio >= 0.7
        ? "is-warm"
        : "";
  const primaryPct =
    reading.basis === "cpu"
      ? clampPct(reading.cpu ?? 0)
      : reading.ratio != null
        ? clampPct(reading.ratio * 70)
        : 0;

  return (
    <article className="tb-host-card">
      <div className="tb-host-card-top">
        <MonitorIcon size={14} aria-hidden="true" />
        <h3 title={host.name}>{shortName}</h3>
        {host.cpu_count != null && (
          <span className="tb-host-cores">{t("hosts.cores", { count: host.cpu_count })}</span>
        )}
        <HostLevelBadge level={reading.level} />
      </div>

      {reading.basis === "cpu" ? (
        <>
          <div className="tb-host-meter-row">
            <span className="tb-host-meter-label">{t("hosts.metric.cpu")}</span>
            <span className={`tb-host-meter-bar ${primaryBarClass}`} aria-hidden="true">
              <i style={{ width: `${primaryPct}%` }} />
            </span>
            <span className="tb-host-meter-val">
              {reading.cpu == null ? t("sessions.noValue") : `${Math.round(reading.cpu)}%`}
            </span>
          </div>
          {reading.heavy != null && reading.newSession != null && (
            <div className="tb-host-lines-caption">
              {t("hosts.lines.cpu", {
                heavy: formatNumber(reading.heavy),
                newSession: formatNumber(reading.newSession),
              })}
            </div>
          )}
        </>
      ) : (
        <>
          <div className="tb-host-meter-row">
            <span className="tb-host-meter-label">{t("hosts.metric.loadPerCore")}</span>
            <span className={`tb-host-meter-bar ${primaryBarClass}`} aria-hidden="true">
              <i style={{ width: `${primaryPct}%` }} />
            </span>
            <span className="tb-host-meter-val">
              {reading.load == null ? t("sessions.noValue") : formatNumber(reading.load)}
            </span>
          </div>
          {reading.heavy != null && reading.newSession != null && (
            <div className="tb-host-lines-caption">
              {t("hosts.lines.load", {
                heavy: formatNumber(reading.heavy),
                newSession: formatNumber(reading.newSession),
              })}
            </div>
          )}
          {reading.cpu != null && (
            <div className="tb-host-meter-row">
              <span className="tb-host-meter-label">{t("hosts.metric.cpu")}</span>
              <span className="tb-host-meter-bar" aria-hidden="true">
                <i style={{ width: `${clampPct(reading.cpu)}%` }} />
              </span>
              <span className="tb-host-meter-val">{`${Math.round(reading.cpu)}%`}</span>
            </div>
          )}
        </>
      )}

      {reading.memory != null && (
        <div className="tb-host-meter-row">
          <span className="tb-host-meter-label">{t("hosts.metric.memory")}</span>
          <span className="tb-host-meter-bar is-mem" aria-hidden="true">
            <i style={{ width: `${clampPct(reading.memory)}%` }} />
          </span>
          <span className="tb-host-meter-val">{`${Math.round(reading.memory)}%`}</span>
        </div>
      )}

      {reading.gpu != null && (
        <div className="tb-host-meter-row">
          <span className="tb-host-meter-label">{t("hosts.metric.gpu")}</span>
          <span className="tb-host-meter-bar is-gpu" aria-hidden="true">
            <i style={{ width: `${clampPct(reading.gpu)}%` }} />
          </span>
          <span className="tb-host-meter-val">{`${Math.round(reading.gpu)}%`}</span>
        </div>
      )}

      <div className="tb-host-meta">
        {presence && <span>{presence}</span>}
        {host.queued_children != null && (
          <span>{t("hosts.queuedChildren", { count: host.queued_children })}</span>
        )}
        {sampledClock && <span>{t("hosts.sampledAt", { time: sampledClock })}</span>}
      </div>

      {holdNote && <div className="tb-host-hold-note">{holdNote}</div>}
    </article>
  );
}

export function TaskBoardHostsPanel({ hosts }: { hosts: SystemStatusHost[] }) {
  const [{ hostAliases }] = useBoardPreferences();
  return (
    <div className="tb-resource-panel">
      <p>
        {t("hosts.panelHint", {
          count: hosts.filter((host) => (hostReading(host).ratio ?? 0) >= 0.7).length,
          total: hosts.length,
        })}
      </p>
      <FixedPane label={t("band.hosts")}>
        <div className="tb-host-rail">
          {hosts.map((host) => (
            <HostCard key={host.host_id} host={host} aliases={hostAliases} />
          ))}
        </div>
      </FixedPane>
    </div>
  );
}
