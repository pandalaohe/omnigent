import { Link, useLocation } from "@/lib/routing";
import { clearUsagePool, useBoardPath } from "./usageBoardLinks";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import {
  analysisValueText,
  useUsageAnalysis,
  type AccountMoney,
  type AnalysisValue,
} from "./usageAnalysisData";
import { decimalDisplay } from "./usagePricingData";
import type { UsageRange } from "./UsageRangeControl";

import { t } from "./usageText";

export function moneyText(value?: AnalysisValue, ratio = false) {
  if (!value || value.state === "unknown" || value.low === null) return t("overviewUnknown");
  const low = value.formatted?.low ?? decimalDisplay(value.low, ratio ? 3 : 2, ratio);
  const high =
    value.high !== null
      ? (value.formatted?.high ?? decimalDisplay(value.high, ratio ? 3 : 2, ratio))
      : null;
  return analysisValueText({ ...value, formatted: { low, high } }, ratio ? "ratio" : "money");
}

export function UsageAccountMoney({
  accountId,
  range,
  compact = false,
  providedMoney,
  useProvided = false,
  skipFetch = false,
  hideUnconfigured = false,
}: {
  accountId: string;
  range?: UsageRange;
  compact?: boolean;
  providedMoney?: AccountMoney | null;
  useProvided?: boolean;
  skipFetch?: boolean;
  hideUnconfigured?: boolean;
}) {
  const boardPath = useBoardPath();
  const location = useLocation();
  const board = useUsageContextPreferences().board;
  const query = useUsageAnalysis(
    range ?? board.range ?? { key: "d7" },
    undefined,
    true,
    !useProvided && !skipFetch,
  );
  const money = useProvided
    ? (providedMoney ?? undefined)
    : query.data?.pricing?.account_money?.[accountId];
  if (money?.show_money === false) return null;
  const title = compact ? "usage-caption px-2 pb-2" : "usage-card usage-detail-money";
  const search = new URLSearchParams(location.search);
  const currentPool = search.get("pool");
  const pricingSearch = currentPool === accountId ? search : clearUsagePool(search);
  pricingSearch.delete("settings");
  pricingSearch.set("pool", accountId);
  pricingSearch.set("poolView", "settings");
  if (!money?.cost_class) {
    if (hideUnconfigured) return null;
    return (
      <div className={title}>
        {t("moneyLabel")} · {t("overviewUnknown")} ·{" "}
        <Link
          className="whitespace-nowrap"
          onClick={(event) => event.stopPropagation()}
          to={boardPath(`/usage/board?${pricingSearch}#usage-pricing`)}
          replace={currentPool !== null}
          state={currentPool ? location.state : { ...location.state, fromPools: true }}
        >
          {t("setPricing")}
        </Link>
      </div>
    );
  }
  const figures =
    money.cost_class === "metered"
      ? [[money.estimated ? t("spendEstimated") : t("spendLabel"), moneyText(money.spend)]]
      : [
          [t("atApiPrice"), moneyText(money.api_value)],
          [t("paidLabel"), moneyText(money.paid)],
          [t("paybackLabel"), moneyText(money.payback, true)],
        ];
  return (
    <dl className={title} aria-label={t("accountMoney")}>
      {figures.map(([label, value]) => (
        <div className="flex flex-wrap justify-between gap-x-2" key={label}>
          <dt>{label}</dt>
          <dd className="tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
