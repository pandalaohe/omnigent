import { useQuery } from "@tanstack/react-query";
import { ArrowRightIcon, CircleHelpIcon, TriangleAlertIcon } from "lucide-react";
import { useBoardPath } from "./usageBoardLinks";
import { Link, useSearchParams } from "@/lib/routing";
import { UsageTipButton } from "./UsageTip";
import type { UsageAccountActivity } from "./usageActivityData";
import { analysisValueText, type AccountMoney, type AnalysisValue } from "./usageAnalysisData";
import { analysisLink } from "./usageAnalysisFilters";
import { USAGE_BOARD_POLL_MS } from "./usageBoardData";
import type { CostClass } from "./usagePricingData";
import type { UsageRange } from "./UsageRangeControl";
import { usageJson } from "./usagePriceSourceData";
import { t } from "./usageText";

const periods = [
  ["d30", "poolSpend30"],
  ["today", "poolSpendToday"],
  ["h24", "hours24"],
  ["d7", "overviewWeek"],
] as const;

type Period = (typeof periods)[number][0];
type Spend = Pick<AnalysisValue, "state" | "currency" | "formatted">;

export interface UsageBoardBundle {
  account_classes?: Record<string, CostClass | null>;
  account_money?: Record<string, AccountMoney>;
  period_accounts?: UsageAccountActivity[];
}

export type UsagePoolSpendResponse = Record<Period, Spend> & {
  board?: UsageBoardBundle;
};

const BOARD_MONEY_RANGES = new Set<UsageRange["key"]>(["today", "h24", "d7", "d30", "d90"]);

export function isBoardMoneyRange(range?: UsageRange): boolean {
  return !!range && BOARD_MONEY_RANGES.has(range.key);
}

export function useUsageBoardSpend(
  accountIds: string[],
  moneyRange?: UsageRange,
  enabled = true,
  includeBoard = true,
) {
  const params = new URLSearchParams({ tz: Intl.DateTimeFormat().resolvedOptions().timeZone });
  for (const id of [...accountIds].sort()) params.append("board_account", id);
  if (includeBoard) {
    params.set("include", "board");
    if (isBoardMoneyRange(moneyRange)) {
      params.set("money_range", moneyRange!.key);
    }
  }
  return useQuery({
    queryKey: ["usageBoard", "poolSpend", params.toString()],
    queryFn: ({ signal }) =>
      usageJson<UsagePoolSpendResponse>(`activity/spend?${params}`, { signal }),
    enabled: enabled && accountIds.length > 0,
    retry: false,
    staleTime: 15_000,
    refetchInterval: () => (document.visibilityState === "visible" ? USAGE_BOARD_POLL_MS : false),
    refetchOnWindowFocus: true,
  });
}

export function UsagePoolSpend({
  accountIds,
  summary,
  unpricedCount = 0,
  onOpenPricing,
}: {
  accountIds: string[];
  summary?: {
    data?: UsagePoolSpendResponse;
    isPending: boolean;
    isError: boolean;
  };
  unpricedCount?: number;
  onOpenPricing?: () => void;
}) {
  const boardPath = useBoardPath();
  const [search] = useSearchParams();
  const ownQuery = useUsageBoardSpend(accountIds, undefined, summary === undefined);
  const resolved = summary ?? ownQuery;
  const loading = resolved.isPending;
  return (
    <section
      className="usage-pool-spend"
      data-testid="usage-pool-spend"
      aria-label={t("usageSummary")}
      aria-busy={loading}
    >
      {periods.map(([range, label]) => {
        const amount = resolved.data?.[range];
        return (
          <div key={range} className="usage-card usage-pool-spend-card">
            <Link
              className="usage-pool-spend-link"
              data-layout-overlay="hit-area"
              to={boardPath(analysisLink(search, { range }))}
            >
              <span className="usage-pool-spend-label">
                {t(label)}
                <ArrowRightIcon aria-hidden="true" className="size-3.5 shrink-0" />
              </span>
              <strong className="usage-pool-spend-amount">
                {loading ? (
                  <span aria-label={t("readingUsage")}>…</span>
                ) : amount && amount.state !== "unknown" ? (
                  analysisValueText(amount)
                ) : (
                  "—"
                )}
              </strong>
            </Link>
            {range === "d30" && unpricedCount > 0 && onOpenPricing ? (
              <button
                type="button"
                className="usage-pool-spend-warn"
                data-testid="usage-unpriced-warning"
                title={t("unpricedWarning", { count: unpricedCount })}
                aria-label={t("unpricedWarning", { count: unpricedCount })}
                onClick={onOpenPricing}
              >
                <TriangleAlertIcon aria-hidden="true" className="size-3.5" />
              </button>
            ) : null}
            {range === "d30" || range === "d7" ? (
              <UsageTipButton
                label={t(range === "d30" ? "poolSpendDefinition" : "poolSpendCalendar")}
                model={
                  range === "d30"
                    ? { title: t("poolSpendDefinition"), note: t("poolSpendCalendar"), rows: [] }
                    : { title: t("poolSpendCalendar"), rows: [] }
                }
                className="usage-pool-spend-tip"
              >
                <CircleHelpIcon aria-hidden="true" className="size-3.5" />
              </UsageTipButton>
            ) : null}
          </div>
        );
      })}
      {resolved.isError ? (
        <p className="usage-caption col-span-full" role="status">
          {t("readErrorTitle")}
        </p>
      ) : null}
    </section>
  );
}
