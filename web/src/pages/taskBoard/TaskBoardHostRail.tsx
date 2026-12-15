import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { useBoardTabState } from "./taskBoardTabState";
import { ChevronDownIcon, GaugeIcon, ServerIcon } from "lucide-react";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import { hostLabel } from "./boardTags";
import type { BoardPreferenceChange, BoardPreferences } from "./taskBoardPreferences";
import {
  BoardMeter,
  moveQuotaOrder,
  QuotaDragHandle,
  QuotaMoveButtons,
  QuotaSortableList,
  quotaAccounts,
  quotaPercent,
  quotaReading,
  quotaUnreadable,
  quotaWindows,
  railEligibleAccounts,
  reorderQuotaOrder,
  resetLabel,
  useQuotaSortable,
  windowLabel,
} from "./TaskBoardQuota";
import { hostReading } from "./TaskBoardHosts";
import { formatDate, formatNumber, t } from "./taskBoardText";

/** Hosts shown while the hosts section is folded. */
export const RAIL_HOSTS = 2;
/** Usage accounts shown while the usage block is folded. */
export const RAIL_USAGE = 5;
/** Which section has the right column to itself; opening one hides the other. */
export type RailColumn = "none" | "hosts" | "usage";

const heldLevels = new Set(["heavy_hold", "new_session_hold"]);
const hostHeld = (host: SystemStatusHost) => heldLevels.has(host.level ?? "");
const hostUnread = (host: SystemStatusHost) =>
  host.state === "offline" || !host.level || host.level === "unknown";

/** Hosts that need a look (held, offline, no reading) first, then by name: the folded ones are quiet. */
export function railHosts(hosts: SystemStatusHost[], aliases: Record<string, string>) {
  const label = (host: SystemStatusHost) =>
    hostLabel({ id: host.host_id, name: host.name }, aliases);
  const rank = (host: SystemStatusHost) => (hostHeld(host) || hostUnread(host) ? 0 : 1);
  return [...hosts].sort((a, b) => rank(a) - rank(b) || label(a).localeCompare(label(b)));
}

function foldedHostsSummary(hosts: SystemStatusHost[]) {
  const held = hosts.filter(hostHeld).length,
    unread = hosts.filter(hostUnread).length;
  const parts = [
    held && t("overview.rail.hostsHeld", { count: held }),
    unread && t("overview.rail.hostsNoReading", { count: unread }),
  ].filter(Boolean);
  if (parts.length) return parts.join(" · ");
  return t(
    hosts.every((host) => host.level === "spare")
      ? "overview.rail.hostsAllSpare"
      : "overview.rail.hostsAllWorking",
  );
}

function RailToggle({
  open,
  title,
  detail,
  onToggle,
  buttonRef,
}: {
  open: boolean;
  title: string;
  detail: string;
  onToggle: () => void;
  buttonRef: React.RefObject<HTMLButtonElement | null>;
}) {
  return (
    <button
      type="button"
      ref={buttonRef}
      className="tb-ov-rail-toggle"
      aria-expanded={open}
      onClick={onToggle}
    >
      <b>{title}</b>
      {detail && <span>{detail}</span>}
      <ChevronDownIcon className="size-3.5 shrink-0" aria-hidden="true" />
    </button>
  );
}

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

function HostCard({
  host,
  preferences,
}: {
  host: SystemStatusHost;
  preferences: BoardPreferences;
}) {
  const level = hostLevelTone(host);
  const reading = hostReading(host);
  const cpu = host.cpu_pct?.["60s"] ?? host.cpu_pct?.["10s"] ?? host.last_snapshot?.machine.cpu_pct;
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
    <article className="tb-ov-host">
      <div className="tb-ov-host-top">
        <ServerIcon className="size-3.5 shrink-0" aria-hidden="true" />
        <b title={host.name}>{label}</b>
        {host.cpu_count != null && (
          <span className="tb-ov-muted">{t("overview.rail.cores", { count: host.cpu_count })}</span>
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
        <span>{t("overview.rail.queuedChildren", { count: host.queued_children ?? 0 })}</span>
        {sampledLabel && <span>{t("overview.rail.sampledAt", { time: sampledLabel })}</span>}
      </div>

      {host.level === "new_session_hold" && (
        <div className="tb-ov-host-note">{t("overview.rail.newSessionHoldNote")}</div>
      )}
    </article>
  );
}

function UsageItem({
  account,
  watch,
  move,
  itemRef,
  style,
  dragging,
  dragHandle,
}: {
  account: UsageAccountView;
  watch: number;
  move?: React.ReactNode;
  itemRef?: (node: HTMLLIElement | null) => void;
  style?: CSSProperties;
  dragging?: boolean;
  dragHandle?: ReactNode;
}) {
  const deciding = quotaReading(account)!;
  const pct = deciding.percent_used!;
  const reset = resetLabel(deciding);
  const others = quotaWindows(account)
    .filter((window) => window !== deciding)
    .map((window) => `${windowLabel(window)} ${quotaPercent(window)}`);
  return (
    <li
      ref={itemRef}
      style={style}
      data-quota-dragging={dragging || undefined}
      className={`tb-ov-usage-item${dragHandle ? " is-ordering" : ""}${pct >= 90 ? " hot" : pct >= watch ? " warm" : ""}`}
    >
      {dragHandle}
      <span className="tb-ov-quota-name" title={account.display_name}>
        {account.display_name}
        {account.plan && <small>{account.plan}</small>}
      </span>
      <b className="tb-ov-mono">{quotaPercent(deciding)}</b>
      {move}
      <BoardMeter value={pct} warm={pct >= watch} hot={pct >= 90} />
      <small className="tb-ov-usage-sub">
        {[
          windowLabel(deciding),
          reset && t("overview.rail.usageResets", { time: reset }),
          ...others,
        ]
          .filter(Boolean)
          .join(" · ")}
      </small>
    </li>
  );
}

function SortableUsageItem({
  account,
  watch,
  move,
}: {
  account: UsageAccountView;
  watch: number;
  move: ReactNode;
}) {
  const { setNodeRef, handleRef, attributes, listeners, style, isDragging } = useQuotaSortable(
    account.id,
  );
  return (
    <UsageItem
      account={account}
      watch={watch}
      move={move}
      itemRef={setNodeRef}
      style={style}
      dragging={isDragging}
      dragHandle={
        <QuotaDragHandle
          name={account.display_name}
          handleRef={handleRef}
          attributes={attributes}
          listeners={listeners}
        />
      }
    />
  );
}

export function TaskBoardHostRail({
  hosts,
  accounts,
  preferences,
  updatePreferences,
  saveFailed = false,
  hostsLoading,
  hostsFailed,
  onRetryHosts,
}: {
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences: BoardPreferences;
  updatePreferences: (change: BoardPreferenceChange) => boolean | void;
  /** The server refused the last preference save (the order may have been rolled back). */
  saveFailed?: boolean;
  hostsLoading: boolean;
  hostsFailed: boolean;
  onRetryHosts: () => void;
}) {
  const [column, setColumn] = useBoardTabState<RailColumn>("overview.rail", "none");
  const [unreadableOpen, setUnreadableOpen] = useBoardTabState(
    "overview.rail.unreadableOpen",
    false,
  );
  const [ordering, setOrdering] = useState(false);
  const hostToggle = useRef<HTMLButtonElement>(null);
  const usageToggle = useRef<HTMLButtonElement>(null);
  const toggled = useRef<RailColumn | null>(null);
  const usageBoard = useUsageContextPreferences().board;
  const eligibleAccounts = railEligibleAccounts(accounts, usageBoard);
  // No usage service, no eligible account set up, or nothing left after Usage board hides: no block at all.
  const usageShown = eligibleAccounts.length > 0;
  const sorted = railHosts(hosts, preferences.hostAliases);
  const foldedHosts = hostsFailed ? [] : sorted.slice(RAIL_HOSTS);
  const readable = quotaAccounts(eligibleAccounts, preferences.quotaOrder);
  const unreadable = quotaUnreadable(eligibleAccounts, readable);
  const foldedUsage = readable.slice(RAIL_USAGE);
  // A refresh can take away the fold that opened a section; the column then folds back.
  const available =
    (column === "hosts" && foldedHosts.length > 0) ||
    (column === "usage" && usageShown && foldedUsage.length > 0);
  const open: RailColumn = available ? column : "none";
  useEffect(() => {
    if (column !== open) setColumn("none");
  }, [column, open, setColumn]);
  useEffect(() => {
    const target = toggled.current === "hosts" ? hostToggle : toggled.current ? usageToggle : null;
    toggled.current = null;
    target?.current?.focus();
  }, [open]);
  const toggle = (section: "hosts" | "usage") => {
    toggled.current = section;
    setColumn(open === section ? "none" : section);
  };

  const shownHosts = open === "hosts" ? sorted : sorted.slice(0, RAIL_HOSTS);
  const allUsage = open === "usage" || ordering;
  const shownUsage = allUsage ? readable : readable.slice(0, RAIL_USAGE);
  const canDragUsage = ordering && shownUsage.length > 1;
  const shownUsageIds = shownUsage.map((account) => account.id);
  const shownUsageNames = new Map(shownUsage.map((account) => [account.id, account.display_name]));
  const readableIds = readable.map((account) => account.id);
  const move = (id: string, step: -1 | 1) =>
    updatePreferences({
      quotaOrder: moveQuotaOrder(preferences.quotaOrder, readableIds, id, step),
    });
  const reorder = (fromId: string, toId: string) =>
    updatePreferences({
      quotaOrder: reorderQuotaOrder(preferences.quotaOrder, readableIds, fromId, toId),
    });

  const hostSection = open !== "usage" && (
    <section className="tb-ov-rail-section" aria-label={t("band.hosts")}>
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
        shownHosts.map((host) => (
          <HostCard key={host.host_id} host={host} preferences={preferences} />
        ))
      )}
      {foldedHosts.length > 0 && (
        <RailToggle
          buttonRef={hostToggle}
          open={open === "hosts"}
          title={
            open === "hosts"
              ? t("overview.rail.hostsFold")
              : t("overview.rail.hostsMore", { count: foldedHosts.length })
          }
          detail={open === "hosts" ? "" : foldedHostsSummary(foldedHosts)}
          onToggle={() => toggle("hosts")}
        />
      )}
    </section>
  );

  const usageSection = usageShown && open !== "hosts" && (
    <section className="tb-ov-host tb-ov-usage" aria-label={t("band.quota")}>
      <div className="tb-ov-host-top">
        <GaugeIcon className="size-3.5 shrink-0" aria-hidden="true" />
        <b>{t("band.quota")}</b>
        {readable.length > 1 && (
          <button
            type="button"
            className="tb-ov-link tb-ov-rail-action"
            aria-pressed={ordering}
            onClick={() => setOrdering((value) => !value)}
          >
            {t(ordering ? "overview.rail.usageOrderDone" : "overview.rail.usageOrder")}
          </button>
        )}
      </div>
      {readable.length > 0 && ordering && (
        <p className="tb-ov-usage-hint">{t("overview.rail.usageOrderHint")}</p>
      )}
      {shownUsage.length > 0 && (
        <QuotaSortableList
          ids={shownUsageIds}
          names={shownUsageNames}
          disabled={!canDragUsage}
          onReorder={reorder}
        >
          <ul className="tb-ov-usage-list">
            {shownUsage.map((account, index) => {
              const buttons = ordering ? (
                <QuotaMoveButtons
                  name={account.display_name}
                  first={index === 0}
                  last={index === shownUsage.length - 1}
                  onMove={(step) => move(account.id, step)}
                />
              ) : undefined;
              return canDragUsage ? (
                <SortableUsageItem
                  key={account.id}
                  account={account}
                  watch={preferences.watch}
                  move={buttons}
                />
              ) : (
                <UsageItem
                  key={account.id}
                  account={account}
                  watch={preferences.watch}
                  move={buttons}
                />
              );
            })}
          </ul>
        </QuotaSortableList>
      )}
      {saveFailed && (
        <p className="tb-ov-usage-off" role="status">
          {t("display.storage.failed")}
        </p>
      )}
      {unreadable.length > 0 && (
        <div className="tb-ov-usage-off">
          <button
            type="button"
            className="tb-ov-usage-off-toggle"
            aria-expanded={unreadableOpen}
            onClick={() => setUnreadableOpen((value) => !value)}
          >
            <span>{t("overview.rail.usageNoReadingFold", { count: unreadable.length })}</span>
            <ChevronDownIcon className="size-3.5 shrink-0" aria-hidden="true" />
          </button>
          {unreadableOpen && (
            <div className="tb-ov-usage-off-names">
              {unreadable.map((account) => (
                <span key={account.id}>{account.display_name}</span>
              ))}
            </div>
          )}
        </div>
      )}
      {!ordering && foldedUsage.length > 0 && (
        <RailToggle
          buttonRef={usageToggle}
          open={open === "usage"}
          title={
            open === "usage"
              ? t("overview.rail.usageFold")
              : t("overview.rail.usageMore", { count: foldedUsage.length })
          }
          detail={
            open === "usage"
              ? ""
              : [
                  t("overview.rail.usageHighest", {
                    percent: formatNumber(
                      Math.max(
                        ...foldedUsage.map((account) => quotaReading(account)!.percent_used!),
                      ),
                      { maximumFractionDigits: 0 },
                    ),
                  }),
                  unreadable.length &&
                    t("overview.rail.usageNoReading", { count: unreadable.length }),
                ]
                  .filter(Boolean)
                  .join(" · ")
          }
          onToggle={() => toggle("usage")}
        />
      )}
    </section>
  );

  return (
    <aside className="tb-ov-rail" aria-label={t("overview.rail.label")}>
      {hostSection}
      {usageSection}
    </aside>
  );
}
