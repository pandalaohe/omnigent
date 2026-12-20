import { usageAccountDetailPath, usageAccountSubpagePath, useBoardPath } from "./usageBoardLinks";
// One account in detail: every window the last read returned, in its group,
// with the countdown and the reset written out, and the hosts that reported.

import { Link, useLocation, useSearchParams } from "@/lib/routing";
import { useEffect, useRef, useState } from "react";
import { LaptopIcon, PinIcon, PlugIcon, TriangleAlertIcon, ZapIcon } from "lucide-react";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { cn } from "@/lib/utils";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { UsageCostCard, UsageByModel } from "./UsageAmounts";
import { UsagePoolCost } from "./UsageAccountCost";
import { UsagePricingSummary } from "./UsagePricingPanel";

import { UsageRing } from "./UsageRing";
import { UsageTip } from "./UsageTip";
import { useUsageOverview, type UsageAccountView } from "./usageBoardData";
import { t } from "./usageText";
import {
  formatAge,
  formatCount,
  formatFullDate,
  formatPercentReading,
  formatTimeLeft,
  formatUsageValue,
  isPercentWindow,
  TONE_TEXT,
  paceChip,
  stateTone,
  windowName,
} from "./usageBoardFormat";
import {
  findMergedDisplayItem,
  groupWindows,
  isStale,
  neverRead,
  pickWindow,
  renewalOf,
  stitchedCardPoolSummary,
} from "./usageBoardSelect";
import { readingTip, windowTip } from "./usageBoardTips";
import { useUsageAccountActivity } from "./usageActivityData";

import { UsageEvents } from "./UsageEvents";
import { UsageBalances } from "./UsageBalances";
import { UsageName } from "./UsageName";
import { analysisLink, filterFromQuery } from "./usageAnalysisFilters";
import { hostReportFreshness } from "./UsagePoolSignals";

export function UsageAccountPage({ accountId }: { accountId: string }) {
  const boardPath = useBoardPath();
  const info = useServerInfo();
  const board = useUsageContextPreferences().board;
  const enabled = info !== "loading" && info.usage_board_enabled === true;
  const overview = useUsageOverview(enabled);
  const [search] = useSearchParams();
  const focus = search.get("focus");
  const quotaFocus = search.get("quotaFocus") ?? focus;
  const reportHost = search.get("reportHost");
  const reportingHost = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (reportHost) reportingHost.current?.scrollIntoView?.({ block: "nearest" });
  }, [accountId, reportHost]);
  const { state } = useLocation();
  const [eventsOpen, setEventsOpen] = useState(false);
  const activity = useUsageAccountActivity(accountId, focus, enabled);
  const allAccountsById = new Map((overview.data?.accounts ?? []).map((item) => [item.id, item]));
  const account = allAccountsById.get(accountId);
  const error = overview.error ?? activity.error;
  if (!account) {
    return (
      <p className="usage-caption" role={error ? "alert" : "status"}>
        {error ? t("readErrorTitle") : overview.isPending ? t("readingUsage") : t("accountGone")}
      </p>
    );
  }
  const stale = isStale(account);
  const renewal = renewalOf(account, board.renewals[account.id]);
  const drill = filterFromQuery(
    new URLSearchParams({
      range: board.range?.key ?? "d7",
      ...(board.range?.from ? { from: board.range.from } : {}),
      ...(board.range?.to ? { to: board.range.to } : {}),
    }),
  );
  return (
    <div className="usage-pool-detail">
      {error ? (
        <p className="usage-caption" role="alert">
          {t("readErrorTitle")}
        </p>
      ) : null}
      {account.plan || renewal ? (
        <p className="usage-caption usage-wrap">
          {[account.plan, renewal && `${t("renewsLabel")} ${formatFullDate(renewal.at / 1000)}`]
            .filter(Boolean)
            .join(" · ")}
        </p>
      ) : null}
      <div className="usage-account-meta">
        <UsageTip model={readingTip(account)} tapOpens>
          <span className="inline-flex items-center gap-1">
            {account.kind === "native" ? (
              <LaptopIcon className="size-3.5" aria-hidden="true" />
            ) : (
              <PlugIcon className="size-3.5" aria-hidden="true" />
            )}
            {account.kind === "native" ? t("builtInHosts") : t("reportedLabel")}
          </span>
        </UsageTip>
        {account.band ? <UsageName>{account.band}</UsageName> : null}
        {stale && account.age_s != null ? (
          <span className="inline-flex items-center gap-1">
            <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
            {t("readAgo", { age: formatAge(account.age_s) })}
          </span>
        ) : null}
        {account.details_url ? (
          <a
            className="underline underline-offset-2"
            href={account.details_url}
            target="_blank"
            rel="noreferrer noopener"
          >
            {t("openTheProvider")}
          </a>
        ) : null}
      </div>

      <div className="usage-account-detail min-w-0">
        <div className="usage-detail-grid">
          <UsageAccountQuota
            account={account}
            focus={quotaFocus}
            allAccountsById={allAccountsById}
          />

          <div className="grid grid-cols-1 gap-2">
            <UsagePoolCost account={account} />
            <UsagePricingSummary accountId={account.id} />
          </div>
        </div>
        <details className="usage-card usage-fold mt-2">
          <summary>{t("usageTools")}</summary>
          {focus && !activity.data?.accounts.length ? (
            <p className="usage-caption">
              {activity.error
                ? t("overviewReadError")
                : activity.isPending
                  ? t("overviewReading")
                  : t("poolNoProvenUsage")}
            </p>
          ) : (
            <>
              <UsageCostCard
                accounts={activity.data?.accounts ?? []}
                account={account}
                focus={focus}
              />
              <UsageByModel accounts={activity.data?.accounts ?? []} />
            </>
          )}
        </details>
        <div className="my-2 flex gap-4 text-sm">
          {(["models", "issues"] as const).map((page) => (
            <Link
              key={page}
              className="underline underline-offset-2"
              to={boardPath(usageAccountSubpagePath(accountId, page, focus))}
              state={state}
              replace
            >
              {t(page === "models" ? "modelsLink" : "issuesLink")}
            </Link>
          ))}
        </div>
        <details
          className="usage-card usage-fold mt-2"
          onToggle={(event) => setEventsOpen(event.currentTarget.open)}
        >
          <summary>{t("recordsLabel")}</summary>
          <UsageEvents
            accounts={[account]}
            account={accountId}
            activity={activity.data}
            enabled={eventsOpen}
          />
        </details>
        <div className="mt-2 min-w-0">
          <details className="usage-card usage-fold min-w-0" open={reportHost ? true : undefined}>
            <summary>{t("overviewHosts")}</summary>
            {account.hosts.length === 0 ? (
              <p className="usage-caption">
                This source reports no hosts. A host's own reading appears here once one sends it.
              </p>
            ) : (
              <ul className="flex min-w-0 flex-col">
                {account.hosts.map((host) => {
                  const usage = activity.data?.accounts[0]?.hosts?.find(
                    (item) => item.host_id === host.host_id,
                  );
                  const hostWindowCount = host.windows?.length ?? 0;
                  return (
                    <li
                      key={host.host_id || host.name}
                      ref={host.host_id === reportHost ? reportingHost : undefined}
                      className="flex min-h-9 min-w-0 flex-wrap items-center justify-between gap-2 border-t border-border/60 py-1.5 first:border-t-0 text-xs"
                    >
                      {!focus && drill.range === (board.range?.key ?? "d7") ? (
                        <Link
                          className="min-w-0 underline underline-offset-2"
                          title={host.name}
                          to={boardPath(
                            analysisLink(search, {
                              ...drill,
                              account: [account.id],
                              host: [host.host_id],
                            }),
                          )}
                        >
                          <UsageName className="font-medium">{host.name}</UsageName>
                        </Link>
                      ) : (
                        <UsageName className="font-medium">{host.name}</UsageName>
                      )}
                      {usage?.tokens != null ? (
                        <span className="shrink-0 tabular-nums text-muted-foreground">
                          {formatCount(usage.tokens)} {t("overviewTokens")}
                        </span>
                      ) : null}
                      {usage?.share_pct != null ? (
                        <span className="ml-auto flex w-28 items-center gap-2 text-xs text-muted-foreground">
                          <span className="h-1 flex-1 overflow-hidden rounded bg-muted">
                            <span
                              className="block h-full bg-info/60"
                              style={{ width: `${usage.share_pct}%` }}
                            />
                          </span>
                          {usage.share_pct}%
                        </span>
                      ) : null}
                      {host.observed_at != null ? (
                        <span className="text-muted-foreground">
                          <time dateTime={new Date(host.observed_at * 1000).toISOString()}>
                            {formatFullDate(host.observed_at)}
                          </time>
                          {" · "}
                          {hostReportFreshness(host)}
                        </span>
                      ) : null}
                      <span className="shrink-0 text-muted-foreground">
                        {host.read_at == null
                          ? t("noReading")
                          : hostWindowCount === 0
                            ? t("noWindow")
                            : hostWindowCount === 1
                              ? t("windowCountOne")
                              : t("windowCountMany", { count: hostWindowCount })}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
          </details>
        </div>
      </div>
    </div>
  );
}

export function UsageAccountQuota({
  account,
  focus = null,
  allAccountsById,
}: {
  account: UsageAccountView;
  focus?: string | null;
  allAccountsById?: Map<string, UsageAccountView>;
}) {
  const boardPath = useBoardPath();
  const { state } = useLocation();
  const pinnedId = useUsageContextPreferences().board.windows[account.id];
  const stale = isStale(account);
  const empty = neverRead(account);
  const merged = allAccountsById
    ? findMergedDisplayItem(account, [...allAccountsById.values()])
    : null;
  const stitched = stitchedCardPoolSummary(account, allAccountsById);
  const groups = groupWindows(account.windows);
  const focusKey = groups.find(
    (group) => group.key === focus || group.windows.some((window) => window.id === focus),
  )?.key;
  groups.sort((a, b) => Number(b.key === focusKey) - Number(a.key === focusKey));
  const focusedGroup = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focus) focusedGroup.current?.scrollIntoView?.({ block: "nearest" });
  }, [account.id, focus, focusKey]);
  return (
    <section className="usage-card">
      <div className="usage-card-head">
        <h2 className="usage-card-title">{t("overviewQuota")}</h2>
        {stale && account.age_s != null ? (
          <span className="usage-caption">{t("readAgo", { age: formatAge(account.age_s) })}</span>
        ) : null}
      </div>
      {merged?.mergedPools && merged.mergedPools.length > 1 ? (
        <div
          className="mb-3 flex flex-wrap items-center gap-1.5"
          data-testid="merged-pool-switcher"
        >
          {merged.mergedPools.map((poolEntry) => {
            const activePool = poolEntry.account.id === account.id;
            return (
              <Link
                key={poolEntry.account.id}
                to={boardPath(usageAccountDetailPath(poolEntry.account.id))}
                replace
                state={state}
                aria-current={activePool ? "page" : undefined}
                className={cn(
                  "rounded-md border px-2.5 py-1 text-xs transition-colors",
                  activePool
                    ? "border-border bg-muted font-medium text-foreground"
                    : "border-border/60 text-muted-foreground hover:bg-muted/50 hover:text-foreground",
                )}
              >
                {poolEntry.tag}
              </Link>
            );
          })}
        </div>
      ) : null}
      {groups.length === 0 ? (
        <div className="flex flex-col items-center gap-2 py-6">
          <UsageRing window={null} stale size={100} />
          <p className="usage-caption">{empty ? t("noReadingYet") : t("lastReadNoWindow")}</p>
        </div>
      ) : (
        groups.map((group) => {
          const picked = pickWindow(group, account.deciding_window, pinnedId);
          return (
            <div
              key={group.key || "main"}
              ref={group.key === focusKey ? focusedGroup : undefined}
              data-pool={group.key}
              data-focused={group.key === focusKey || undefined}
            >
              {group.tag ? <p className="usage-group-tag">{group.tag}</p> : null}
              <div className="usage-window-grid">
                {group.windows.map((window) => {
                  const isOn = picked.window === window && isPercentWindow(window);
                  const tone = stale || empty ? "mute" : stateTone(window.state);
                  return (
                    <div key={window.id} data-usage-window className="usage-window">
                      <UsageTip
                        className="usage-ring-trigger"
                        triggerLabel={t("windowDetails", { name: windowName(window) })}
                        model={windowTip(account, window, group.tag, {
                          pinned: picked.pinned,
                          stale: stale || empty,
                          auto: !pinnedId || pinnedId === "auto",
                        })}
                        tapOpens
                      >
                        <UsageRing window={window} stale={stale || empty} size={100} showName />
                      </UsageTip>
                      {window.percent_used !== null ? (
                        <span className={cn("usage-countdown", stale && "text-muted-foreground")}>
                          {formatTimeLeft(window.time_left_s) || "—"}
                        </span>
                      ) : null}
                      <span className="usage-caption max-w-full">
                        {window.resets_at !== null ? (
                          t("resetsAt", { date: formatFullDate(window.resets_at) })
                        ) : (
                          <UsageName>{windowName(window)}</UsageName>
                        )}
                      </span>
                      {window.used_value !== null ? (
                        <span className="usage-caption">
                          {t("usedValueReading", {
                            amount: formatUsageValue(window.used_value, window.unit),
                          })}
                          {window.limit_value !== null
                            ? ` / ${formatUsageValue(window.limit_value, window.unit)}`
                            : ""}
                        </span>
                      ) : null}
                      {window.remaining_pct !== null ? (
                        <span className="usage-caption">
                          {t("remainingPctReading", {
                            pct: formatPercentReading(window.remaining_pct),
                          })}
                        </span>
                      ) : null}
                      {window.ahead_pts !== null && window.ahead_pts > 0 && !stale ? (
                        <span className="usage-caption text-warning">
                          {t("aheadOfTimeByPoints", {
                            points: formatPercentReading(window.ahead_pts),
                          })}
                        </span>
                      ) : null}
                      {isOn ? (
                        <span
                          className={cn(
                            "usage-caption inline-flex items-center gap-1",
                            TONE_TEXT[tone],
                          )}
                          title={picked.pinned ? t("pinnedWindowNote") : t("autoWindowNote")}
                        >
                          {picked.pinned ? (
                            <PinIcon className="size-3" aria-hidden="true" />
                          ) : (
                            <ZapIcon className="size-3" aria-hidden="true" />
                          )}
                          {paceChip(window, stale || empty).label}
                        </span>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </div>
          );
        })
      )}
      {stitched ? (
        <div className="usage-card-section" data-testid="stitched-card-breakdown">
          <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
            <h3 className="text-xs font-semibold text-muted-foreground">
              {t("stitchedCardBreakdownTitle", {
                usable: stitched.usableCount,
                total: stitched.cards.length,
              })}
            </h3>
            <span className="text-xs font-semibold tabular-nums">
              {t("stitchedCardTotalLeft", {
                remaining: formatUsageValue(stitched.totalRemaining, stitched.unit),
                limit: formatUsageValue(stitched.totalLimit, stitched.unit),
              })}
            </span>
          </div>
          <ul className="divide-y divide-border/70 rounded-lg border border-border">
            {stitched.cards.map((card) => (
              <li key={card.id} className="flex flex-wrap items-center gap-3 px-3 py-2 text-xs">
                <UsageRing
                  window={card.cycleWindow}
                  stale={stale || empty}
                  size={44}
                  showName={false}
                />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5 font-medium text-foreground">
                    <UsageName>{card.label}</UsageName>
                    <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                      {card.exhausted
                        ? t("stitchedCardExhausted")
                        : card.isLead
                          ? t("stitchedCardActive")
                          : t("stitchedCardQueued")}
                    </span>
                  </div>
                  <div className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5 text-muted-foreground tabular-nums">
                    <span>
                      {t("stitchedCardCycleLeft", {
                        amount: formatUsageValue(card.remaining, card.unit),
                      })}
                    </span>
                    <span>
                      {formatUsageValue(card.used, card.unit)} /{" "}
                      {formatUsageValue(card.limit, card.unit)}
                    </span>
                    {card.resetsAt != null ? (
                      <span>{t("resetsAt", { date: formatFullDate(card.resetsAt) })}</span>
                    ) : null}
                    {card.termRemaining != null ? (
                      <span>
                        {t("stitchedCardTermLeft", {
                          amount: formatUsageValue(card.termRemaining, card.unit),
                        })}
                      </span>
                    ) : null}
                  </div>
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {account.balances?.length ? (
        <div className="usage-card-section">
          <UsageBalances account={account} />
        </div>
      ) : null}
    </section>
  );
}
