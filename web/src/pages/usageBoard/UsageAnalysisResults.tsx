import type { ReactNode } from "react";
import type { UsageHostView } from "./usageBoardData";
import { analysisValueText, type UsageAnalysisV2 } from "./usageAnalysisData";
import {
  AnalysisV2Items,
  AnalysisV2Shares,
  paymentRestricted,
  v2Failure,
  v2Requests,
  v2Tokens,
} from "./UsageAnalysisAmounts";
import {
  V2CacheSavings,
  V2Composition,
  V2Cumulative,
  V2Heatmap,
  V2Hosts,
  V2Payback,
  V2QuotaClosings,
} from "./UsageAnalysisDetails";
import { AnalysisSection, AnalysisUnknown } from "./UsageAnalysisPanel";
import { V2Records } from "./UsageAnalysisRecords";
import { getAnalysisSections } from "./UsageAnalysisRail";
import type { FilterDimension, PageFilter } from "./usageAnalysisFilters";
import { formatRingPercent, formatUsageValue } from "./usageBoardFormat";
import { t } from "./usageText";

function PaymentUnknown() {
  return (
    <div className="ua-unknown">
      <strong>{t("paymentUnknown")}</strong>
      <small>{t("paymentRestriction")}</small>
    </div>
  );
}

function percent(value: number | null) {
  return value === null ? t("overviewUnknown") : `${formatRingPercent(value)}%`;
}

function FailureBreakdown({
  data,
  filter,
  label,
}: {
  data: UsageAnalysisV2;
  filter: PageFilter;
  label: (dimension: FilterDimension, key: string) => string;
}) {
  const active = filter[filter.group];
  const rows = data.groups
    .flatMap((item) => {
      const rate = v2Failure(item);
      if (
        rate === null ||
        typeof item.key !== "string" ||
        (active.length && !active.includes(item.key))
      )
        return [];
      return [{ key: item.key, rate }];
    })
    .sort((left, right) => right.rate - left.rate)
    .slice(0, 5);
  return rows.length ? (
    <dl className="ua-v2-metrics">
      {rows.map(({ key, rate }) => (
        <div key={key}>
          <dt>{label(filter.group, key)}</dt>
          <dd>{percent(rate)}</dd>
        </div>
      ))}
    </dl>
  ) : null;
}

function delta(change: number | null | undefined) {
  if (change == null) return t("previousPeriodDash");
  return t("previousPeriodChange", { change: `${change > 0 ? "+" : ""}${percent(change)}` });
}

function AnalysisComparison({ data, restricted }: { data: UsageAnalysisV2; restricted: boolean }) {
  const {
    same_usage: sameUsage,
    same_usage_amount: amount,
    same_spend_pct: sameSpend,
  } = data.comparison ?? {};
  const sections = getAnalysisSections();
  return (
    <AnalysisSection id="compare" title={sections.compare} folded>
      <dl className="ua-v2-metrics">
        <div>
          <dt>{t("sameUsageAtApiPrice")}</dt>
          <dd>
            {sameUsage == null || amount == null
              ? t("overviewUnknown")
              : `${sameUsage < 0 ? t("lessLabel") : sameUsage > 0 ? t("moreLabel") : t("sameLabel")} · ${formatUsageValue(amount, data.totals.api_value.currency)}`}
          </dd>
        </div>
        <div>
          <dt>{t("sameSpendTokensPerPaid")}</dt>
          <dd>
            {restricted ? (
              <PaymentUnknown />
            ) : sameSpend == null ? (
              t("overviewUnknown")
            ) : (
              `${sameSpend > 0 ? "+" : ""}${percent(sameSpend)}`
            )}
          </dd>
        </div>
      </dl>
    </AnalysisSection>
  );
}

function AnalysisTotals({ data, filter }: { data: UsageAnalysisV2; filter: PageFilter }) {
  const sections = getAnalysisSections();
  const totals = data.totals;
  const comparison = data.comparison;
  const restricted = paymentRestricted(filter);
  return (
    <AnalysisSection id="totals" title={sections.totals}>
      <div className="ua-kpis">
        <div className="ua-kpi">
          <span>{t("atApiPrice")}</span>
          <strong>{analysisValueText(totals.api_value)}</strong>
          <small>{delta(comparison?.api_change_pct)}</small>
        </div>
        <div className="ua-kpi">
          <span>{t("paidLabel")}</span>
          {restricted ? (
            <PaymentUnknown />
          ) : (
            <>
              <strong>{analysisValueText(totals.paid)}</strong>
              <small>{delta(comparison?.paid_change_pct)}</small>
            </>
          )}
        </div>
        <div className="ua-kpi">
          <span>{t("tokenRequests", { requests: v2Requests(totals.requests) })}</span>
          <strong>{v2Tokens(totals.tokens)}</strong>
          <small>{delta(comparison?.tokens_change_pct)}</small>
        </div>
        <div className="ua-kpi">
          <span>{t("paybackLabel")}</span>
          {restricted ? (
            <PaymentUnknown />
          ) : (
            <>
              <strong>{analysisValueText(totals.payback, "ratio")}</strong>
              <small>{delta(comparison?.payback_change_pct)}</small>
            </>
          )}
        </div>
      </div>
    </AnalysisSection>
  );
}

export function UsageAnalysisResults({
  data,
  filter,
  groupFilter,
  updating,
  accounts,
  hosts,
  label,
  change,
  toggle,
  sort,
  onSortChange,
}: {
  data: UsageAnalysisV2;
  filter: PageFilter;
  groupFilter: PageFilter;
  updating: boolean;
  accounts: Map<string, string>;
  hosts: Map<string, UsageHostView>;
  label: (dimension: FilterDimension, key: string) => string;
  change: (next: PageFilter) => void;
  toggle: (dimension: FilterDimension, value: string) => void;
  sort?: { key: number; direction: 1 | -1 };
  onSortChange?: (next: { key: number; direction: 1 | -1 }) => void;
}): ReactNode {
  const sections = getAnalysisSections();
  return (
    <div className="ua-v2-results" data-testid="analysis-results" aria-busy={updating}>
      {!data.complete ? (
        <p className="ua-v2-status" role="status">
          {t("overviewIncomplete")}
        </p>
      ) : null}
      {!updating && data.complete && filter.day && filter.slot && !data.totals.last_at ? (
        <p className="ua-v2-status" role="status">
          {t("noUsageForTimeSlot")}
        </p>
      ) : null}
      <AnalysisTotals data={data} filter={filter} />
      <V2Cumulative data={data} group={groupFilter.group} label={label} />
      <AnalysisComparison data={data} restricted={paymentRestricted(filter)} />
      <AnalysisV2Items
        data={data}
        filter={groupFilter}
        label={label}
        toggle={toggle}
        sort={sort}
        onSortChange={onSortChange}
      />
      <V2Records
        data={data}
        filter={filter}
        label={label}
        onSelectDay={(day) => change({ ...filter, day })}
      />
      <V2Hosts data={data} filter={filter} hosts={hosts} onHost={(key) => toggle("host", key)} />
      <AnalysisV2Shares data={data} />
      <V2Composition data={data} />
      <AnalysisSection id="failures" title={sections.failures} folded>
        <p>
          {percent(v2Failure(data.totals))}{" "}
          <span className="usage-caption">
            {t("failedRequestsRatio", {
              failed: v2Requests(data.totals.failed),
              requests: v2Requests(data.totals.requests),
            })}
          </span>
        </p>
        <FailureBreakdown data={data} filter={groupFilter} label={label} />
      </AnalysisSection>
      <V2Heatmap
        data={data}
        selected={filter.slot}
        onSlot={(slot) => change({ ...filter, slot: filter.slot === slot ? null : slot })}
      />
      <AnalysisSection id="payback" title={sections.payback} folded>
        {paymentRestricted(filter) ? (
          <PaymentUnknown />
        ) : (
          <V2Payback data={data} filter={groupFilter} names={accounts} />
        )}
      </AnalysisSection>
      <AnalysisSection id="remaining" title={sections.remaining} folded>
        {paymentRestricted(filter) ? (
          <AnalysisUnknown reason={t("closingByAccountDateOnly")} />
        ) : (
          <V2QuotaClosings filter={filter} names={accounts} />
        )}
      </AnalysisSection>
      <V2CacheSavings data={data} />
    </div>
  );
}
