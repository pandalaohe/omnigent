import { StatusBadge, StatusDetails } from "@/components/StatusBlock";
import { retryMetric } from "./UsageStatus";
// One account on the board: its rings, the window name inside each, the
// countdown under it, and the renewal in the footer. The whole tile is the way
// into the account's detail page — on a phone a tap anywhere on it goes
// straight there, which is why the data cards live in the detail page and only
// the reading's state has a button of its own.

import {
  CalendarClockIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  GripVerticalIcon,
  ReceiptIcon,
  TriangleAlertIcon,
} from "lucide-react";
import { usageAccountDetailPath, useBoardPath } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import type { ReactNode } from "react";

import { cn } from "@/lib/utils";

import type { UsageAccountView, UsageAttention } from "./usageBoardData";
import { attentionLabel } from "./UsagePoolSignals";
import {
  accountTone,
  daysUntil,
  isStale,
  neverRead,
  pickGroups,
  stitchedCardPoolSummary,
  type MergedPoolEntry,
  type UsageWindowGroup,
} from "./usageBoardSelect";
import {
  formatAge,
  formatFullDate,
  formatRingIntegerPercent,
  formatShortMonthDay,
  formatTileAmount,
  formatTimeLeft,
  formatUsageValue,
  quotaSourceRejectionLabel,
  windowName,
  stateTone,
} from "./usageBoardFormat";
import { UsageRing } from "./UsageRing";
import { UsageTip, UsageTipButton } from "./UsageTip";
import { readingTip, renewalTip, windowTip } from "./usageBoardTips";
import type { UsageAmount } from "./usageActivityData";
import { UsageAmountFigure, UsageErrorMark } from "./UsageAmounts";
import { UsageBalances } from "./UsageBalances";
import { t } from "./usageText";
import { UsageName } from "./UsageName";
import { UsageAccountMoney } from "./UsageAccountMoney";
import type { AccountMoney } from "./usageAnalysisData";
import { usePricingBaseline, accountCostClass, type CostClass } from "./usagePricingData";
import { usePoolArrangementDrag } from "./usePoolArrangementDrag";

/** Renewal urgency, as the footer colours it: late, or within three days. */
function renewalTone(days: number): "crit" | "warn" | undefined {
  return days < 0 ? "crit" : days <= 3 ? "warn" : undefined;
}

interface UsageTileProps {
  account: UsageAccountView;
  displayName?: string;
  mergedPools?: MergedPoolEntry[] | null;
  boardWindows?: Record<string, string>;
  pinnedWindowId: string | undefined;
  /** The renewal the footer counts down to; the provider's wins. */
  renewal: { at: number; official: boolean } | null;
  density: "std" | "mini";
  /** Arrange mode: the pool can be dragged or moved with the footer buttons. */
  arrangement?: { bandId: string; back: boolean; forward: boolean };
  selected?: boolean;
  onOpen: () => void;
  onOpenAccount?: (accountId: string, group?: string) => void;
  onOpenGroup?: (group: string) => void;
  onMove?: (direction: -1 | 1) => void;
  shownModel?: string;
  floorControl?: ReactNode;
  amount?: UsageAmount;
  attention?: UsageAttention;
  amountsMap?: Map<string, UsageAmount>;
  attentionMap?: Map<string, UsageAttention>;
  tokens?: boolean;
  boardAccountClasses?: Record<string, CostClass | null>;
  boardAccountMoney?: Record<string, AccountMoney>;
  boardSummaryPending?: boolean;
  boardSummaryReady?: boolean;
  boardMoneyReady?: boolean;
  allAccountsById?: Map<string, UsageAccountView>;
}

function sumNullable(values: (number | null | undefined)[]): number | null {
  const nums = values.filter(
    (val): val is number => typeof val === "number" && Number.isFinite(val),
  );
  return nums.length > 0 ? nums.reduce((sum, val) => sum + val, 0) : null;
}

function combineMergedAmounts(items: UsageAmount[]): UsageAmount {
  const first = items[0];
  const lastAtValues = items
    .map((item) => item.totals.last_at)
    .filter((val): val is number => typeof val === "number" && Number.isFinite(val));
  const countedFromValues = items.map((item) => item.span.counted_from);
  return {
    span: {
      requested_from: Math.min(...items.map((item) => item.span.requested_from)),
      counted_from: Math.min(...countedFromValues),
      until: Math.max(...items.map((item) => item.span.until)),
      approx: items.some((item) => item.span.approx),
    },
    mark: items.some((item) => item.mark === "~") ? "~" : first.mark,
    totals: {
      last_at: lastAtValues.length > 0 ? Math.max(...lastAtValues) : null,
      partial_rows: items.reduce((sum, item) => sum + (item.totals.partial_rows ?? 0), 0),
      cost_usd: sumNullable(items.map((item) => item.totals.cost_usd)),
      counted_cost_usd: items.reduce((sum, item) => sum + item.totals.counted_cost_usd, 0),
      tokens: sumNullable(items.map((item) => item.totals.tokens)),
      unpriced: items.reduce((sum, item) => sum + item.totals.unpriced, 0),
      per_million: null,
      covered_cost_usd: items.reduce((sum, item) => sum + item.totals.covered_cost_usd, 0),
      covered_tokens: items.reduce((sum, item) => sum + item.totals.covered_tokens, 0),
      cost_coverage_pct: null,
      tokens_complete: items.every((item) => item.totals.tokens_complete),
      requests: sumNullable(items.map((item) => item.totals.requests)),
      failed: sumNullable(items.map((item) => item.totals.failed)),
      failure_pct: null,
      reasons: {},
    },
    series: [],
  };
}

function pickStrongestAttention(items: (UsageAttention | undefined)[]): UsageAttention | undefined {
  return (
    items.find((item) => item?.severity === "critical") ??
    items.find((item) => item?.severity === "warning")
  );
}

export function UsageTile({
  account,
  displayName,
  mergedPools,
  boardWindows,
  pinnedWindowId,
  renewal,
  density,
  arrangement,
  selected,
  onOpen,
  onOpenAccount,
  onOpenGroup,
  onMove,
  shownModel,
  floorControl,
  amount,
  attention,
  amountsMap,
  attentionMap,
  tokens = false,
  boardAccountClasses,
  boardAccountMoney,
  boardSummaryPending = false,
  boardSummaryReady = false,
  boardMoneyReady = false,
  allAccountsById,
}: UsageTileProps) {
  const boardPath = useBoardPath();
  const arrange = arrangement !== undefined;
  const drag = usePoolArrangementDrag(
    { bandId: arrangement?.bandId ?? "", accountId: account.id },
    arrange,
  );

  const pricing = usePricingBaseline(!boardSummaryPending && !boardSummaryReady);
  const isAccountFree = (targetId: string) =>
    boardSummaryReady
      ? boardAccountClasses?.[targetId] === "free"
      : pricing.data
        ? accountCostClass(pricing.data, targetId) === "free"
        : false;
  const stitched = stitchedCardPoolSummary(account, allAccountsById);
  const activePools = !stitched && mergedPools && mergedPools.length > 1 ? mergedPools : null;
  const free = activePools
    ? activePools.every((poolEntry) => isAccountFree(poolEntry.account.id))
    : isAccountFree(account.id);
  const stale = isStale(account);
  const empty = neverRead(account);
  const stopped = Boolean(account.mark?.provider_refusal) && account.state === "stopped";
  const tone = accountTone(account, stale);
  const picks = pickGroups(account, pinnedWindowId);
  const renewDays = renewal ? daysUntil(renewal.at) : null;

  const effectiveAttention = activePools
    ? (pickStrongestAttention(
        activePools.map((poolEntry) => attentionMap?.get(poolEntry.account.id)),
      ) ?? attention)
    : attention;
  const mergedAmounts = activePools
    ? activePools
        .map((poolEntry) => amountsMap?.get(poolEntry.account.id))
        .filter((item): item is UsageAmount => item !== undefined)
    : [];
  const effectiveAmount = activePools
    ? mergedAmounts.length === 0
      ? amount
      : mergedAmounts.length === 1
        ? mergedAmounts[0]
        : combineMergedAmounts(mergedAmounts)
    : amount;

  const readingAccount = activePools
    ? (activePools.find((poolEntry) => poolEntry.account.quota_source_rejection)?.account ??
      activePools.find((poolEntry) => poolEntry.stale)?.account ??
      activePools.find((poolEntry) => poolEntry.empty)?.account ??
      account)
    : account;
  const markAccount = activePools
    ? (activePools.find((poolEntry) => poolEntry.account.mark)?.account ?? account)
    : account;
  const poolViews = activePools
    ? activePools.map((poolEntry) => {
        const poolPinnedId =
          boardWindows?.[poolEntry.account.id] ??
          (poolEntry.account.id === account.id ? pinnedWindowId : undefined);
        const poolPick = pickGroups(poolEntry.account, poolPinnedId)[0] ?? {
          group: { key: "", tag: null, windows: [] },
          window: null,
          pinned: false,
        };
        const poolMain = poolPick.pinned
          ? poolPick.window
          : (poolPick.group.windows.at(-1) ?? null);
        const poolTone =
          poolEntry.stale || poolEntry.empty || !poolMain ? "mute" : stateTone(poolMain.state);
        const poolStopped =
          Boolean(poolEntry.account.mark?.provider_refusal) &&
          poolEntry.account.state === "stopped";
        return {
          entry: poolEntry,
          poolPinnedId,
          poolPick,
          poolMain,
          poolTone,
          poolStopped,
        };
      })
    : null;
  const anyStopped = poolViews ? poolViews.some((poolView) => poolView.poolStopped) : stopped;
  const mergedIdsAttr = activePools
    ? activePools.map((poolEntry) => poolEntry.account.id).join(",")
    : undefined;

  const name = activePools ? (displayName ?? account.display_name) : account.display_name;
  const plan = activePools
    ? (activePools.find((poolEntry) => poolEntry.account.plan)?.account.plan ?? "")
    : (account.plan ?? "");
  const planDisplay =
    stitched && stitched.extraCount > 0
      ? plan
        ? `${plan} +${stitched.extraCount}`
        : `+${stitched.extraCount}`
      : plan;
  const attentionTone =
    effectiveAttention?.severity === "critical"
      ? "crit"
      : effectiveAttention?.severity === "warning"
        ? "warn"
        : undefined;

  function activate() {
    onOpen();
  }

  if (density === "mini") {
    const toneRank: Record<string, number> = { mute: 0, ok: 1, warn: 2, crit: 3 };
    const worstPool = poolViews
      ? poolViews.reduce((worst, candidate) => {
          const worstRank = toneRank[worst.poolStopped ? "crit" : worst.poolTone] ?? 0;
          const candRank = toneRank[candidate.poolStopped ? "crit" : candidate.poolTone] ?? 0;
          if (candRank !== worstRank) return candRank > worstRank ? candidate : worst;
          return (candidate.poolMain?.percent_used ?? -1) > (worst.poolMain?.percent_used ?? -1)
            ? candidate
            : worst;
        })
      : null;
    const first = picks[0];
    const miniWindow = stitched
      ? stitched.leadWindow
      : worstPool
        ? worstPool.poolMain
        : (first?.window ?? null);
    const miniStale = worstPool ? worstPool.entry.stale || worstPool.entry.empty : stale || empty;
    const worstMergedRank = worstPool
      ? (toneRank[worstPool.poolStopped ? "crit" : worstPool.poolTone] ?? 0)
      : 0;
    const miniTone = poolViews
      ? anyStopped || attentionTone === "crit" || worstMergedRank === 3
        ? "crit"
        : attentionTone === "warn" || worstMergedRank === 2
          ? "warn"
          : undefined
      : stopped || attentionTone === "crit" || tone === "crit"
        ? "crit"
        : attentionTone === "warn" || tone === "warn"
          ? "warn"
          : undefined;
    const miniHasWindow = poolViews
      ? poolViews.some((poolView) => poolView.poolMain !== null) ||
        !poolViews.some((poolView) => poolView.entry.account.balances?.length)
      : Boolean(account.windows.length || stitched || !account.balances?.length);
    const miniAriaLabel = poolViews
      ? mergedTileLabel(name, poolViews)
      : tileLabel(account, picks, stale);
    return (
      <div
        role="link"
        tabIndex={0}
        aria-label={miniAriaLabel}
        onClick={(event) => {
          if (!(event.target as HTMLElement).closest("details")) activate();
        }}
        onKeyDown={(event) => {
          // Only the tile itself: a nested control's Enter or Space must not be
          // swallowed into a navigation.
          if (event.target !== event.currentTarget) return;
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            activate();
          }
        }}
        className="usage-mini flex flex-wrap min-h-[54px] min-w-0 cursor-pointer items-center gap-2"
        data-tone={miniTone}
        data-testid="usage-tile"
        data-account={account.id}
        data-merged-accounts={mergedIdsAttr}
      >
        {!miniHasWindow ? null : <UsageRing window={miniWindow} stale={miniStale} size={48} />}
        <div className="flex min-w-0 flex-1 flex-col gap-0.5 leading-tight">
          <UsageName className="usage-mini-name">{name}</UsageName>
          {planDisplay ? <UsageName className="usage-caption">{planDisplay}</UsageName> : null}
          {shownModel && <UsageName className="usage-caption">{shownModel}</UsageName>}
          {stitched ? (
            <span className="usage-caption tabular-nums">
              {t("stitchedCardTotalLeft", {
                remaining: formatUsageValue(stitched.totalRemaining, stitched.unit),
                limit: formatUsageValue(stitched.totalLimit, stitched.unit),
              })}
            </span>
          ) : null}
          <UsageBalances account={account} compact />
          {(effectiveAmount?.totals.partial_rows ?? 0) > 0 ? (
            <span className="usage-caption">{t("incomplete")}</span>
          ) : null}
        </div>
        {floorControl}
        <UsageErrorMark account={markAccount} />
        <div className="flex shrink-0 flex-col items-end leading-tight">
          {effectiveAmount &&
          (tokens || !free) &&
          (tokens
            ? effectiveAmount.totals.tokens !== null
            : effectiveAmount.totals.cost_usd !== null || effectiveAmount.totals.unpriced > 0) ? (
            <span className="usage-caption">
              <UsageAmountFigure amount={effectiveAmount} tokens={tokens} />
            </span>
          ) : null}
          {miniWindow && miniWindow.percent_used !== null ? (
            <>
              <span
                className="usage-mini-percent"
                data-tone={
                  stitched && stitched.usableCount === 0
                    ? "crit"
                    : miniStale
                      ? "mute"
                      : stateTone(miniWindow.state)
                }
              >
                {formatRingIntegerPercent(miniWindow.percent_used)}
                <span className="usage-unit-mark">%</span>
              </span>
              <span className={cn("usage-countdown", miniStale && "text-muted-foreground")}>
                {formatTimeLeft(miniWindow.time_left_s)}
              </span>
            </>
          ) : miniWindow?.used_value !== null && miniWindow ? (
            <span className="usage-countdown">
              {formatTileAmount(miniWindow.used_value, miniWindow.unit)}
            </span>
          ) : null}
        </div>
        {isStale(readingAccount) || readingAccount.quota_source_rejection ? (
          <ReadingButton account={readingAccount} />
        ) : null}
      </div>
    );
  }

  const balanceEntries = activePools
    ? activePools.flatMap((poolEntry) =>
        (poolEntry.account.balances ?? []).map((balance) => ({
          account: poolEntry.account,
          balance,
        })),
      )
    : (account.balances ?? []).map((balance) => ({ account, balance }));
  const unitGroups = poolViews ? poolViews.length : stitched ? 1 : picks.length;
  const wideBoxes = unitGroups + balanceEntries.length > 1;
  const mainOf = (pick: (typeof picks)[number]) =>
    pick.pinned ? pick.window : (pick.group.windows.at(-1) ?? null);
  const firstMain = stitched ? stitched.leadWindow : picks[0] ? mainOf(picks[0]) : null;
  const displayTone = (window: typeof firstMain) =>
    stale || empty || !window ? "mute" : stateTone(window.state);
  const units = Math.max(1, unitGroups + balanceEntries.length);
  const tones = poolViews
    ? poolViews.map((poolView) => (poolView.poolStopped ? "crit" : poolView.poolTone))
    : stitched
      ? [displayTone(stitched.leadWindow)]
      : picks.map((pick) => displayTone(mainOf(pick)));
  const alert =
    anyStopped || (stitched && stitched.usableCount === 0) || tones.includes("crit")
      ? "crit"
      : tones.includes("warn")
        ? "warn"
        : null;
  const baseTileTone = anyStopped
    ? "crit"
    : stitched
      ? stitched.usableCount === 0
        ? "crit"
        : displayTone(stitched.leadWindow)
      : !wideBoxes
        ? displayTone(firstMain)
        : undefined;
  const tileTone =
    baseTileTone === "crit" || attentionTone === "crit"
      ? "crit"
      : baseTileTone === "warn" || attentionTone === "warn"
        ? "warn"
        : baseTileTone;
  const moneyAccount = activePools
    ? (activePools.find((poolEntry) => boardAccountMoney?.[poolEntry.account.id]?.cost_class)
        ?.account ?? account)
    : account;
  return (
    <article
      ref={drag.ref}
      style={drag.style}
      className={cn("usage-tile", wideBoxes && "usage-tile-wide")}
      data-drag-over={drag.over || undefined}
      data-span={Math.min(units, 2)}
      data-tone={tileTone}
      data-testid="usage-tile"
      data-account={account.id}
      data-merged-accounts={mergedIdsAttr}
      onClick={(event) => {
        if (!arrange && !(event.target as HTMLElement).closest("a, button, details")) activate();
      }}
    >
      <div className="usage-tile-head">
        <button
          type="button"
          className="usage-tile-title"
          aria-expanded={selected}
          disabled={arrange}
          onClick={activate}
        >
          <UsageName>{name}</UsageName>
        </button>
        <span className="usage-tile-marks">
          {alert ? (
            <TriangleAlertIcon
              className="usage-tile-alert"
              data-tone={alert}
              aria-label={alert === "crit" ? t("tileAlertCrit") : t("tileAlertWarn")}
            />
          ) : null}
          {!readingAccount.quota_source_rejection && <ReadingButton account={readingAccount} />}
          <UsageErrorMark account={markAccount} />
        </span>
        <UsageName className="usage-tile-plan">{planDisplay || "\u00a0"}</UsageName>
      </div>
      {readingAccount.quota_source_rejection && <ReadingButton account={readingAccount} />}
      {effectiveAttention?.reasons[0] ? (
        <span
          className="usage-attention-label self-start"
          data-severity={effectiveAttention.severity}
        >
          {attentionLabel(effectiveAttention.reasons[0])}
        </span>
      ) : null}
      <div className="usage-units">
        {stitched ? (
          <Link
            className={cn("usage-unit usage-unit-stitched", wideBoxes && "usage-box")}
            data-tone={
              wideBoxes
                ? stitched.usableCount === 0
                  ? "crit"
                  : displayTone(stitched.leadWindow)
                : undefined
            }
            aria-label={name}
            aria-disabled={arrange || undefined}
            tabIndex={arrange ? -1 : undefined}
            to={boardPath(usageAccountDetailPath(account.id))}
            onClick={(event) => {
              if (arrange) return event.preventDefault();
              if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              activate();
            }}
          >
            <UsageTip
              className="usage-ring-trigger"
              model={windowTip(account, stitched.leadWindow, null, {
                pinned: false,
                stale: stale || empty,
                auto: true,
              })}
            >
              <UsageRing window={stitched.leadWindow} stale={stale || empty} size={96} />
            </UsageTip>
            <span className={cn("usage-countdown", stale && "text-muted-foreground")}>
              {formatTimeLeft(stitched.leadWindow.time_left_s) || "—"}
            </span>
            <div className="usage-stitched-cards" data-testid="usage-stitched-cards">
              {stitched.cards.map((card) => (
                <div
                  key={card.id}
                  className="usage-stitched-row"
                  data-lead={card.isLead || undefined}
                  data-exhausted={card.exhausted || undefined}
                >
                  <span className="usage-stitched-name" title={card.label}>
                    {card.isLead ? `● ${card.label}` : card.label}
                  </span>
                  <span className="usage-stitched-rem tabular-nums">
                    {formatUsageValue(card.remaining, card.unit)}
                  </span>
                </div>
              ))}
              <div className="usage-stitched-total tabular-nums">
                {t("stitchedCardTotalLeft", {
                  remaining: formatUsageValue(stitched.totalRemaining, stitched.unit),
                  limit: formatUsageValue(stitched.totalLimit, stitched.unit),
                })}
              </div>
            </div>
          </Link>
        ) : poolViews ? (
          poolViews.map((poolView) => {
            const sub = poolView.entry.account;
            const subStale = poolView.entry.stale || poolView.entry.empty;
            const subMain = poolView.poolMain;
            const subGroup = poolView.poolPick.group;
            return (
              <Link
                key={sub.id}
                className={cn("usage-unit", wideBoxes && "usage-box")}
                data-tone={poolView.poolStopped ? "crit" : poolView.poolTone}
                data-pool-account={sub.id}
                aria-label={`${name} ${poolView.entry.tag}`}
                aria-disabled={arrange || undefined}
                tabIndex={arrange ? -1 : undefined}
                to={boardPath(usageAccountDetailPath(sub.id))}
                onClick={(event) => {
                  if (arrange) return event.preventDefault();
                  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                  event.preventDefault();
                  if (onOpenAccount) onOpenAccount(sub.id);
                  else activate();
                }}
              >
                <UsageName className="usage-unit-tag">{poolView.entry.tag}</UsageName>
                <UsageTip
                  className="usage-ring-trigger"
                  model={
                    subMain
                      ? windowTip(sub, subMain, poolView.entry.tag, {
                          pinned: poolView.poolPick.pinned,
                          stale: subStale,
                          auto: !poolView.poolPinnedId || poolView.poolPinnedId === "auto",
                        })
                      : readingTip(sub)
                  }
                >
                  <UsageRing window={subMain} stale={subStale} size={96} />
                </UsageTip>
                <span
                  className={cn("usage-countdown", poolView.entry.stale && "text-muted-foreground")}
                >
                  {subMain ? formatTimeLeft(subMain.time_left_s) || "—" : t("notReported")}
                </span>
                {poolView.poolPick.pinned ? (
                  <UsageName className="usage-tile-plan">
                    {`${t("pinned")} ${subMain ? windowName(subMain) : ""}`}
                  </UsageName>
                ) : null}
                {!poolView.poolPick.pinned ? (
                  <div className="usage-satellites">
                    {subGroup.windows
                      .filter((item) => item !== subMain)
                      .map((item) => (
                        <div
                          key={item.id}
                          className="usage-satellite"
                          data-stale={subStale || undefined}
                        >
                          <UsageRing window={item} stale={subStale} size={16} showName={false} />
                          <UsageName>{windowName(item)}</UsageName>
                          <span>{formatTimeLeft(item.time_left_s)}</span>
                          <b data-tone={subStale ? undefined : stateTone(item.state)}>
                            {item.percent_used === null ? (
                              "—"
                            ) : (
                              <>
                                {formatRingIntegerPercent(item.percent_used)}
                                <span className="usage-unit-mark">%</span>
                              </>
                            )}
                          </b>
                        </div>
                      ))}
                  </div>
                ) : null}
              </Link>
            );
          })
        ) : (
          (picks.length
            ? picks
            : balanceEntries.length
              ? []
              : [{ group: { key: "", tag: null, windows: [] }, window: null, pinned: false }]
          ).map(({ group, window, pinned }) => {
            const main = mainOf({ group, window, pinned });
            return (
              <Link
                key={group.key}
                className={cn("usage-unit", wideBoxes && "usage-box")}
                data-tone={wideBoxes ? displayTone(main) : undefined}
                aria-label={`${name}${group.tag ? ` ${group.tag}` : ""}`}
                aria-disabled={arrange || undefined}
                tabIndex={arrange ? -1 : undefined}
                to={boardPath(usageAccountDetailPath(account.id, group.key))}
                onClick={(event) => {
                  if (arrange) return event.preventDefault();
                  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                  event.preventDefault();
                  if (group.key && onOpenGroup) onOpenGroup(group.key);
                  else activate();
                }}
              >
                {wideBoxes ? (
                  <UsageName className="usage-unit-tag">{group.tag || "\u00a0"}</UsageName>
                ) : null}
                <UsageTip
                  className="usage-ring-trigger"
                  model={
                    main
                      ? windowTip(account, main, group.tag, {
                          pinned,
                          stale: stale || empty,
                          auto: !pinnedWindowId || pinnedWindowId === "auto",
                        })
                      : readingTip(account)
                  }
                >
                  <UsageRing window={main} stale={stale || empty} size={96} />
                </UsageTip>
                <span className={cn("usage-countdown", stale && "text-muted-foreground")}>
                  {main ? formatTimeLeft(main.time_left_s) || "—" : t("notReported")}
                </span>
                {pinned ? (
                  <UsageName className="usage-tile-plan">
                    {`${t("pinned")} ${main ? windowName(main) : ""}`}
                  </UsageName>
                ) : null}
                {!pinned ? (
                  <div className="usage-satellites">
                    {group.windows
                      .filter((item) => item !== main)
                      .map((item) => (
                        <div
                          key={item.id}
                          className="usage-satellite"
                          data-stale={stale || empty || undefined}
                        >
                          <UsageRing
                            window={item}
                            stale={stale || empty}
                            size={16}
                            showName={false}
                          />
                          <UsageName>{windowName(item)}</UsageName>
                          <span>{formatTimeLeft(item.time_left_s)}</span>
                          <b data-tone={stale || empty ? undefined : stateTone(item.state)}>
                            {item.percent_used === null ? (
                              "—"
                            ) : (
                              <>
                                {formatRingIntegerPercent(item.percent_used)}
                                <span className="usage-unit-mark">%</span>
                              </>
                            )}
                          </b>
                        </div>
                      ))}
                  </div>
                ) : null}
              </Link>
            );
          })
        )}
        {balanceEntries.map(({ account: balAccount, balance }) => (
          <Link
            key={`balance:${balAccount.id}:${balance.id}`}
            className={cn("usage-unit", wideBoxes && "usage-box")}
            aria-label={`${name} ${balance.label ?? balance.group ?? t("balance")}`}
            aria-disabled={arrange || undefined}
            tabIndex={arrange ? -1 : undefined}
            onClick={(event) => {
              if (arrange) return event.preventDefault();
              if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              if (onOpenAccount && activePools)
                onOpenAccount(balAccount.id, balance.group ?? balance.id);
              else if (onOpenGroup) onOpenGroup(balance.group ?? balance.id);
              else activate();
            }}
            to={boardPath(usageAccountDetailPath(balAccount.id, balance.group ?? balance.id))}
          >
            {wideBoxes ? (
              <UsageName className="usage-unit-tag">{balance.group || "\u00a0"}</UsageName>
            ) : null}
            <UsageBalances
              tile
              account={{
                ...balAccount,
                // The box's tag already names a balance whose label repeats it.
                balances: [
                  wideBoxes && balance.label === balance.group
                    ? { ...balance, label: "" }
                    : balance,
                ],
              }}
            />
          </Link>
        ))}
      </div>
      {(effectiveAmount?.totals.partial_rows ?? 0) > 0 ? (
        <p className="usage-caption text-center">{t("incomplete")}</p>
      ) : null}
      {!arrange ? (
        <UsageAccountMoney
          accountId={moneyAccount.id}
          compact
          providedMoney={boardAccountMoney?.[moneyAccount.id] ?? null}
          useProvided={boardMoneyReady}
          skipFetch={boardSummaryPending}
          hideUnconfigured
        />
      ) : null}
      {arrange ? (
        <div className="usage-tile-footer">
          <button
            type="button"
            {...drag.handle}
            tabIndex={-1}
            aria-label={t("poolDrag", { name })}
            className="usage-pool-grip"
          >
            <GripVerticalIcon className="size-4" />
          </button>
          <button
            type="button"
            aria-label={t("tileMoveBack", { name })}
            data-pool-move="back"
            className="min-h-11 min-w-11 md:min-h-7"
            disabled={!arrangement.back}
            onClick={() => onMove?.(-1)}
          >
            <ChevronLeftIcon className="size-4" />
          </button>
          <button
            type="button"
            aria-label={t("tileMoveForward", { name })}
            data-pool-move="forward"
            className="min-h-11 min-w-11 md:min-h-7"
            disabled={!arrangement.forward}
            onClick={() => onMove?.(1)}
          >
            <ChevronRightIcon className="size-4" />
          </button>
        </div>
      ) : (
        <div className="usage-tile-footer">
          {renewal && renewDays !== null ? (
            <UsageTip model={renewalTip(renewal.at, renewal.official)}>
              <span className="usage-renewal">
                <CalendarClockIcon className="size-3.5" aria-hidden="true" />
                <b data-tone={renewalTone(renewDays)}>{formatShortMonthDay(renewal.at)}</b>
              </span>
            </UsageTip>
          ) : (
            <span className="usage-renewal" title={t("renewalUnknown")}>
              <CalendarClockIcon className="size-3.5" aria-hidden="true" />—
            </span>
          )}
          {!free ? (
            <span className="usage-period" aria-label={t("periodCost")} title={t("periodCost")}>
              <ReceiptIcon className="size-3.5" aria-hidden="true" />
              <b>
                {effectiveAmount && effectiveAmount.totals.cost_usd !== null ? (
                  <UsageAmountFigure amount={effectiveAmount} tokens={false} />
                ) : (
                  "—"
                )}
              </b>
            </span>
          ) : null}
        </div>
      )}
    </article>
  );
}

/** The state of the reading: how old it is when it is not current. */
function ReadingButton({ account }: { account: UsageAccountView }) {
  const rejection = account.quota_source_rejection;
  if (rejection) {
    const time = formatFullDate(rejection.last_valid_at);
    return (
      <div className="grid min-w-0 basis-full gap-1 text-xs wrap-anywhere">
        <StatusBadge state="warn">{t("quotaSourceRejected")}</StatusBadge>
        <span>{time ? t("quotaLastValidReading", { time }) : t("quotaNoValidReading")}</span>
        {rejection.reason && (
          <>
            {retryMetric(rejection.reason).map(([label, value]) => (
              <span key={label}>
                {label} · {value}
              </span>
            ))}
            <StatusDetails>{rejection.reason}</StatusDetails>
          </>
        )}
      </div>
    );
  }
  if (account.freshness === "fresh") return null;
  const label =
    account.age_s == null
      ? t("tileNotRead")
      : t("tileLastReadAgo", { age: formatAge(account.age_s) });
  return (
    <UsageTipButton model={readingTip(account)} label={label} className="shrink-0">
      {account.age_s == null ? t("tileNotRead") : formatAge(account.age_s)}
    </UsageTipButton>
  );
}

function mergedTileLabel(
  displayTitle: string,
  poolViews: { entry: MergedPoolEntry; poolMain: UsageAccountView["windows"][number] | null }[],
): string {
  const parts = poolViews.map((poolView) => {
    const win = poolView.poolMain;
    if (!win) return `${poolView.entry.tag} ${t("tileNoReading")}`;
    if (win.percent_used !== null) {
      return `${poolView.entry.tag} ${t("tileWindowUsedPercentLeft", {
        window: windowName(win),
        percent: Math.round(win.percent_used),
        left: formatTimeLeft(win.time_left_s),
      })}`;
    }
    return `${poolView.entry.tag} ${windowName(win)} ${win.used_value ?? ""}`;
  });
  return [
    displayTitle,
    ...parts,
    poolViews.some((poolView) => poolView.entry.stale) ? t("tileReadingIsOld") : "",
  ]
    .filter(Boolean)
    .join(". ");
}

function tileLabel(
  account: UsageAccountView,
  picks: { group: UsageWindowGroup; window: UsageAccountView["windows"][number] | null }[],
  stale: boolean,
): string {
  const rejection = quotaSourceRejectionLabel(account);
  if (rejection) return `${account.display_name}. ${rejection}`;
  const parts = picks.map(({ window }) => {
    if (!window) return t("tileNoReading");
    if (window.percent_used !== null) {
      return t("tileWindowUsedPercentLeft", {
        window: windowName(window),
        percent: Math.round(window.percent_used),
        left: formatTimeLeft(window.time_left_s),
      });
    }
    return `${windowName(window)} ${window.used_value ?? ""}`;
  });
  return [account.display_name, ...parts, stale ? t("tileReadingIsOld") : ""]
    .filter(Boolean)
    .join(". ");
}
