import { useQuery } from "@tanstack/react-query";
import { ArrowRightIcon, CircleHelpIcon } from "lucide-react";
import { useBoardPath } from "./usageBoardLinks";
import { Link, useSearchParams } from "@/lib/routing";
import { UsageTipButton } from "./UsageTip";
import { analysisValueText, type AnalysisValue } from "./usageAnalysisData";
import { analysisLink } from "./usageAnalysisFilters";
import { USAGE_BOARD_POLL_MS } from "./usageBoardData";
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

export function UsagePoolSpend({ accountIds }: { accountIds: string[] }) {
  const boardPath = useBoardPath();
  const [search] = useSearchParams();
  const params = new URLSearchParams({ tz: Intl.DateTimeFormat().resolvedOptions().timeZone });
  for (const id of [...accountIds].sort()) params.append("board_account", id);
  const query = useQuery({
    queryKey: ["usageBoard", "poolSpend", params.toString()],
    queryFn: () => usageJson<Record<Period, Spend>>(`activity/spend?${params}`),
    retry: false,
    refetchInterval: () => (document.visibilityState === "visible" ? USAGE_BOARD_POLL_MS : false),
    refetchOnWindowFocus: true,
  });
  const loading = query.isPending;
  return (
    <section
      className="usage-pool-spend"
      data-testid="usage-pool-spend"
      aria-label={t("usageSummary")}
      aria-busy={loading}
    >
      {periods.map(([range, label]) => {
        const amount = query.data?.[range];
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
      {query.isError ? (
        <p className="usage-caption col-span-full" role="status">
          {t("readErrorTitle")}
        </p>
      ) : null}
    </section>
  );
}
