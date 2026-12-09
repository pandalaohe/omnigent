import { GaugeIcon, ServerIcon } from "lucide-react";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import { hostLabel } from "./boardTags";
import type { BoardPreferences } from "./taskBoardPreferences";
import { BoardMeter, quotaAccounts, quotaReading } from "./TaskBoardQuota";
import { hostReading } from "./TaskBoardHosts";
import { formatDate, formatNumber, t } from "./taskBoardText";

function hostLevelTone(host: SystemStatusHost): { key: string; tone: string } {
  if (host.state === "offline") return { key: "overview.rail.level.offline", tone: "idle" };
  switch (host.level) {
    case "spare":
      return { key: "overview.rail.level.spare", tone: "done" };
    case "normal":
      return { key: "overview.rail.level.normal", tone: "run" };
    case "heavy_hold":
      return { key: "overview.rail.level.heavy_hold", tone: "wait" };
    case "new_session_hold":
      return { key: "overview.rail.level.new_session_hold", tone: "stall" };
    default:
      return { key: "overview.rail.level.unknown", tone: "idle" };
  }
}

export function TaskBoardHostRail({
  hosts,
  accounts,
  preferences,
  hostsLoading,
  hostsFailed,
  onRetryHosts,
  onOpenQuota,
}: {
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences: BoardPreferences;
  hostsLoading: boolean;
  hostsFailed: boolean;
  onRetryHosts: () => void;
  onOpenQuota: () => void;
}) {
  const shownQuota = quotaAccounts(accounts, preferences.pinnedQuota).slice(0, 4);
  return (
    <aside className="tb-ov-rail" aria-label={t("band.hosts")}>
      <div className="tb-ov-rail-head">
        <ServerIcon className="size-3.5" aria-hidden="true" />
        <span>{t("overview.rail.hostsHeading", { count: hosts.length })}</span>
      </div>
      {hostsFailed ? (
        <div className="tb-ov-host">
          <button type="button" className="tb-ov-link" onClick={onRetryHosts}>
            {t("band.retryFailure", { message: t("hosts.failed"), retry: t("board.retry") })}
          </button>
        </div>
      ) : !hosts.length ? (
        <div className="tb-ov-host">
          <p className="tb-ov-empty">{t(hostsLoading ? "board.loading" : "display.noHosts")}</p>
        </div>
      ) : (
        hosts.map((host) => {
          const level = hostLevelTone(host);
          const reading = hostReading(host);
          const cpu =
            host.cpu_pct?.["60s"] ?? host.cpu_pct?.["10s"] ?? host.last_snapshot?.machine.cpu_pct;
          const mem = host.mem_pct;
          const gpu = host.gpu ?? host.last_snapshot?.machine.gpu;
          const cpuBasis = host.level_basis === "cpu";
          const sampledAt = host.last_snapshot?.sampled_at;
          const sampledLabel =
            sampledAt && Number.isFinite(Date.parse(sampledAt))
              ? formatDate(Date.parse(sampledAt), {
                  hour: "2-digit",
                  minute: "2-digit",
                  hourCycle: "h23",
                })
              : null;
          const label = hostLabel({ id: host.host_id, name: host.name }, preferences.hostAliases);
          return (
            <article className="tb-ov-host" key={host.host_id}>
              <div className="tb-ov-host-top">
                <ServerIcon className="size-3.5 shrink-0" aria-hidden="true" />
                <b title={host.name}>{label}</b>
                {host.cpu_count != null && (
                  <span className="tb-ov-muted">
                    {t("overview.rail.cores", { count: host.cpu_count })}
                  </span>
                )}
                <span className={`tb-ov-pill tone-${level.tone}`}>{t(level.key)}</span>
              </div>

              {cpuBasis ? (
                <>
                  <div className="tb-ov-meter-row">
                    <span>{t("overview.rail.cpu")}</span>
                    <BoardMeter
                      value={cpu ?? 0}
                      warm={cpu != null && cpu >= (host.cpu_lines?.heavy ?? 85)}
                      hot={cpu != null && cpu >= (host.cpu_lines?.new_session ?? 95)}
                    />
                    <span className="tb-ov-mono">
                      {cpu == null ? t("quota.unknown") : `${Math.round(cpu)}%`}
                    </span>
                  </div>
                  {host.cpu_lines && (
                    <div className="tb-ov-host-lines">
                      {t("overview.rail.cpuLines", {
                        heavy: formatNumber(host.cpu_lines.heavy),
                        newSession: formatNumber(host.cpu_lines.new_session),
                      })}
                    </div>
                  )}
                </>
              ) : (
                <>
                  <div className="tb-ov-meter-row">
                    <span>{t("overview.rail.loadPerCore")}</span>
                    <BoardMeter
                      value={reading.ratio != null ? reading.ratio * 100 : 0}
                      warm={reading.ratio != null && reading.ratio >= 0.7}
                      hot={reading.ratio != null && reading.ratio >= 1}
                    />
                    <span className="tb-ov-mono">
                      {reading.load == null
                        ? t(host.state === "offline" ? "hosts.offline" : "quota.unknown")
                        : formatNumber(reading.load, {
                            minimumFractionDigits: 1,
                            maximumFractionDigits: 1,
                          })}
                    </span>
                  </div>
                  {host.lines && (
                    <div className="tb-ov-host-lines">
                      {t("overview.rail.loadLines", {
                        heavy: formatNumber(host.lines.heavy),
                        newSession: formatNumber(host.lines.new_session),
                      })}
                    </div>
                  )}
                  {cpu != null && (
                    <div className="tb-ov-meter-row">
                      <span>{t("overview.rail.cpu")}</span>
                      <BoardMeter value={cpu} warm={cpu >= 80} hot={cpu >= 95} />
                      <span className="tb-ov-mono">{`${Math.round(cpu)}%`}</span>
                    </div>
                  )}
                </>
              )}

              {mem != null && (
                <div className="tb-ov-meter-row">
                  <span>{t("overview.rail.memory")}</span>
                  <BoardMeter value={mem} warm={mem >= 80} hot={mem >= 90} />
                  <span className="tb-ov-mono">{`${Math.round(mem)}%`}</span>
                </div>
              )}

              {gpu != null && (
                <div className="tb-ov-meter-row">
                  <span>{t("overview.rail.gpu")}</span>
                  <BoardMeter value={gpu.util_pct} warm={gpu.util_pct >= 80} />
                  <span className="tb-ov-mono">{`${Math.round(gpu.util_pct)}%`}</span>
                </div>
              )}

              <div className="tb-ov-host-foot">
                <span>
                  {t("overview.rail.queuedChildren", { count: host.queued_children ?? 0 })}
                </span>
                {sampledLabel && (
                  <span>{t("overview.rail.sampledAt", { time: sampledLabel })}</span>
                )}
              </div>

              {host.level === "new_session_hold" && (
                <div className="tb-ov-host-note">{t("overview.rail.newSessionHoldNote")}</div>
              )}
            </article>
          );
        })
      )}

      <section className="tb-ov-host tb-ov-quota-card" aria-label={t("band.quota")}>
        <div className="tb-ov-host-top">
          <GaugeIcon className="size-3.5 shrink-0" aria-hidden="true" />
          <b>{t("band.quota")}</b>
          <button
            type="button"
            className="tb-ov-link tb-ov-rail-action"
            aria-label={
              accounts.length > shownQuota.length
                ? t("quota.all", { count: accounts.length })
                : undefined
            }
            onClick={onOpenQuota}
          >
            {t("overview.rail.quotaOpen")}
          </button>
        </div>
        {shownQuota.length > 0 ? (
          <div className="tb-ov-quota-list">
            {shownQuota.map((account) => {
              const win = quotaReading(account);
              if (!win || win.percent_used == null) return null;
              const pct = win.percent_used;
              return (
                <button
                  type="button"
                  key={account.id}
                  className="tb-ov-quota-row"
                  onClick={onOpenQuota}
                >
                  <span className="tb-ov-quota-name">{account.display_name}</span>
                  <BoardMeter value={pct} warm={pct >= preferences.watch} hot={pct >= 90} />
                  <span className="tb-ov-mono">{`${Math.round(pct)}%`}</span>
                </button>
              );
            })}
          </div>
        ) : (
          <p className="tb-ov-empty">{t("overview.rail.quotaEmpty")}</p>
        )}
      </section>
    </aside>
  );
}
