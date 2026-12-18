import { useState, type CSSProperties } from "react";
import { AnalysisPanel, AnalysisSection, AnalysisUnknown } from "./UsageAnalysisPanel";
import { UsageTip } from "./UsageTip";
import { UsageName } from "./UsageName";
import { UsageClassComposition } from "./UsageAccountCost";
import {
  formatAge,
  formatOverviewTokens,
  formatRingPercent,
  formatUsageValue,
} from "./usageBoardFormat";
import {
  Line,
  LineChart,
  Bar,
  ComposedChart,
  CartesianGrid,
  ResponsiveContainer,
  XAxis,
  YAxis,
  Tooltip,
} from "recharts";
import { getAnalysisSections } from "./UsageAnalysisRail";
import { t } from "./usageText";
import type { FilterDimension, PageFilter } from "./usageAnalysisFilters";
import type { UsageHostView } from "./usageBoardData";
import {
  analysisValueText,
  useAnalysisVisible,
  useUsageAnalysis,
  useUsageAnalysisV2,
  type AnalysisCard,
  type AnalysisPresentation,
  type AnalysisValue,
  type UsageAnalysisV2,
} from "./usageAnalysisData";

export function AnalysisTrend({
  points,
}: {
  points: AnalysisPresentation["items"][number]["trend"];
}) {
  if (!points?.length) return <span data-unknown="">{t("overviewUnknown")}</span>;
  const max = Math.max(1, ...points.map(({ tokens }) => tokens));
  return (
    <svg className="ua-spark" viewBox="0 0 88 22" role="img" aria-label={t("tokenTrendAria")}>
      <path
        d={points
          .map(
            ({ tokens }, index) =>
              `${index ? "L" : "M"}${points.length > 1 ? 1 + (86 * index) / (points.length - 1) : 44} ${20 - (18 * tokens) / max}`,
          )
          .join(" ")}
      />
    </svg>
  );
}
export function compareAnalysisDecimals(a: string, b: string) {
  const digits = Math.max(a.split(".")[1]?.length ?? 0, b.split(".")[1]?.length ?? 0);
  const integer = (value: string) => {
    const [whole, fraction = ""] = value.split(".");
    return BigInt(`${whole}${fraction.padEnd(digits, "0")}`);
  };
  const left = integer(a),
    right = integer(b);
  return left < right ? -1 : left > right ? 1 : 0;
}
export function AnalysisComparisons({
  data,
  ninety,
}: {
  data?: AnalysisPresentation | null;
  ninety: boolean;
}) {
  const reason = ninety
    ? t("ninetyDaysNoPrevPeriod")
    : data?.comparison.reason
      ? t("missingCompatPrevious")
      : t("noCompatPrevious");
  return (
    <AnalysisPanel title={t("compareWithPreviousTitle")} caption={t("aggregateUnitCostCaption")}>
      <div className="ua-comparisons">
        {[
          {
            key: "sameUsage",
            label: t("sameUsageShort"),
            value: data?.comparison.same_usage_difference,
            unit: "money" as const,
          },
          {
            key: "sameSpend",
            label: t("sameSpendShort"),
            value: data?.comparison.same_spend_percent,
            unit: "percent" as const,
          },
        ].map(({ key, label, value, unit }) => {
          const text = analysisValueText(value, unit);
          const isUnknown = text === t("overviewUnknown");
          const amount = text.replace(/^-/, "");
          return (
            <div key={key}>
              <span>{label}</span>
              {value && !ninety ? (
                <div className="ua-unknown">
                  <strong data-unknown={isUnknown || undefined}>
                    {isUnknown
                      ? t("overviewUnknown")
                      : key === "sameUsage"
                        ? t(value.low?.startsWith("-") ? "moreSpentDiff" : "lessSpentDiff", {
                            amount,
                          })
                        : t(value.low?.startsWith("-") ? "lessUsedDiff" : "moreUsedDiff", {
                            amount,
                          })}
                  </strong>
                  <small>
                    {key === "sameUsage"
                      ? t("atPreviousUnitCost", {
                          value: analysisValueText(data?.comparison.same_usage),
                        })
                      : t("tokenDifferenceValue", {
                          value: analysisValueText(
                            data?.comparison.same_spend_difference,
                            "number",
                          ),
                        })}
                  </small>
                </div>
              ) : (
                <AnalysisUnknown reason={reason} />
              )}
            </div>
          );
        })}
      </div>
    </AnalysisPanel>
  );
}
export function AnalysisCards({
  data,
  sort,
  onSort,
}: {
  data?: AnalysisPresentation | null;
  sort: { key: string; direction: number };
  onSort: (key: "paid" | "quota" | "per") => void;
}) {
  const cards = [...(data?.cards ?? [])];
  const field = (card: AnalysisCard) =>
    sort.key === "quota" ? card.allowance : sort.key === "per" ? card.paid_per_quota : card.paid;
  cards.sort((a, b) => {
    const av = field(a)?.low,
      bv = field(b)?.low;
    return av == null
      ? bv == null
        ? 0
        : 1
      : bv == null
        ? -1
        : compareAnalysisDecimals(av, bv) * sort.direction;
  });
  return (
    <>
      <div className="ua-kpis">
        {[
          {
            key: "paid",
            label: t("paidLabel"),
            value: data?.projection.paid,
            unit: "money" as const,
          },
          {
            key: "allowance",
            label: t("allowanceLabel"),
            value: data?.allowance,
            unit: "quota" as const,
          },
          {
            key: "per",
            label: t("paidPerAllowanceFullLabel"),
            value: data?.paid_per_quota,
            unit: "money" as const,
          },
          { key: "api", label: t("atApiPrice"), value: null, unit: "money" as const },
        ].map(({ key, label, value, unit }) => (
          <div className="ua-kpi" key={key}>
            <span>{label}</span>
            <strong
              data-unknown={analysisValueText(value, unit) === t("overviewUnknown") || undefined}
            >
              {analysisValueText(value, unit)}
            </strong>
            <small>
              {key === "api" ? t("perCardUsageUnattributable") : t("purchasedResetIntervalsFx")}
            </small>
          </div>
        ))}
      </div>
      <AnalysisPanel title={t("eachItem")} caption={t("cardsPaymentsAllowanceOnly")}>
        <div className="ua-card-table" role="table" aria-label={t("purchasedCardsLabel")}>
          <div role="row" className="ua-card-head">
            <span role="columnheader">{t("cardColumn")}</span>
            {(
              [
                ["paid", t("paidLabel")],
                ["quota", t("allowanceLabel")],
                ["per", t("paidPerAllowanceLabel")],
              ] as const
            ).map(([key, label]) => (
              <span
                key={key}
                role="columnheader"
                aria-sort={
                  sort.key === key ? (sort.direction < 0 ? "descending" : "ascending") : "none"
                }
              >
                <button type="button" onClick={() => onSort(key)}>
                  {label}
                  {sort.key === key ? (sort.direction < 0 ? " ↓" : " ↑") : ""}
                </button>
              </span>
            ))}
          </div>
          {cards.map((card) => (
            <div className="ua-card-row" role="row" key={card.id}>
              <span role="cell">
                <UsageName className="font-bold">{card.name}</UsageName>
                <small>
                  {card.original_paid
                    ? t("originalPaidPrefix", { amount: analysisValueText(card.original_paid) })
                    : ""}
                  {t("resetsCountRange", {
                    count: card.reset_count ?? 0,
                    start: new Date(card.starts_at * 1000).toLocaleDateString(),
                    end: new Date(card.ends_at * 1000).toLocaleDateString(),
                  })}
                </small>
              </span>
              {[
                { key: "paid", label: t("paidLabel"), value: card.paid, unit: "money" as const },
                {
                  key: "quota",
                  label: t("allowanceLabel"),
                  value: card.allowance,
                  unit: "quota" as const,
                },
                {
                  key: "per",
                  label: t("paidPerAllowanceLabel"),
                  value: card.paid_per_quota,
                  unit: "money" as const,
                },
              ].map(({ key, label, value, unit }) => (
                <span
                  role="cell"
                  data-label={label}
                  key={key}
                  data-unknown={
                    analysisValueText(value, unit) === t("overviewUnknown") || undefined
                  }
                >
                  {analysisValueText(value, unit)}
                </span>
              ))}
            </div>
          ))}
          {!cards.length ? <AnalysisUnknown reason={t("noSelectedPurchasesRange")} /> : null}
        </div>
      </AnalysisPanel>
    </>
  );
}
export function AnalysisPayback({
  items,
  embedded = false,
}: {
  items: { key: string; name: string; projection?: { payback: AnalysisValue } }[];
  embedded?: boolean;
}) {
  const content = (
    <>
      <div className="ua-bars">
        {items.map((item) => {
          const value = item.projection?.payback;
          const number = value?.low == null ? null : Number(value.low);
          const position =
            number && number > 0
              ? Math.max(0, Math.min(100, ((Math.log10(number) + 2) / 4) * 100))
              : null;
          return (
            <UsageTip
              key={item.key}
              model={{
                title: item.name,
                rows: [
                  { label: t("paybackLabel"), value: analysisValueText(value, "ratio") },
                  {
                    label: t("paidCohortLabel"),
                    value: value?.coverage
                      ? `${value.coverage.known_paid}/${value.coverage.total_items}`
                      : t("overviewUnknown"),
                  },
                ],
              }}
              tapOpens
            >
              <button
                type="button"
                className="ua-bar ua-payback"
                data-tone={number === null ? undefined : number >= 1 ? "ok" : "warn"}
              >
                <UsageName>{item.name}</UsageName>
                <span className="ua-track">
                  <s style={{ left: "50%" }} />
                  {position === null ? null : <i style={{ left: `${position}%` }} />}
                </span>
                <b
                  data-unknown={
                    analysisValueText(value, "ratio") === t("overviewUnknown") || undefined
                  }
                >
                  {analysisValueText(value, "ratio")}
                </b>
              </button>
            </UsageTip>
          );
        })}
      </div>
      <small className="text-xs text-muted-foreground">{t("paybackScaleLegend")}</small>
    </>
  );
  return embedded ? (
    content
  ) : (
    <AnalysisPanel title={t("subscriptionPayback")} caption={t("matchingKnownPaidCohort")}>
      {content}
    </AnalysisPanel>
  );
}

export function V2Payback({
  data,
  filter,
  names,
}: {
  data: UsageAnalysisV2;
  filter: PageFilter;
  names: Map<string, string>;
}) {
  const useMain = filter.group === "account";
  const query = useUsageAnalysisV2(
    { ...filter, group: "account" },
    { enabled: !useMain, previous: false, poll: false },
  );
  const result = useMain ? data : query.data;
  if (!useMain && query.error)
    return (
      <p className="usage-caption" role="alert">
        {query.error.message}
      </p>
    );
  if (!result) return <p className="usage-caption">{t("readingSubPayback")}</p>;
  const items = result.groups.flatMap(({ key, payback }) =>
    typeof key === "string" && payback && (!filter.account.length || filter.account.includes(key))
      ? [{ key, name: names.get(key) ?? key, projection: { payback } }]
      : [],
  );
  return result.complete && items.length ? (
    <AnalysisPayback items={items} embedded />
  ) : (
    <AnalysisUnknown reason={t("noCompletePaybackSelection")} />
  );
}
export function AnalysisClosings({
  data,
  names,
  model,
  embedded = false,
}: {
  data?: AnalysisPresentation | null;
  names: Map<string, string>;
  model: boolean;
  embedded?: boolean;
}) {
  const readings = new Map<string, NonNullable<AnalysisPresentation["quota_closings"]>[number]>();
  for (const closing of data?.quota_closings ?? []) {
    const key = JSON.stringify([closing.account_id, closing.window_id]);
    const old = readings.get(key);
    if (!old || closing.resets_at > old.resets_at) readings.set(key, closing);
  }
  const content = readings.size ? (
    <div className="ua-bars">
      {[...readings].map(([key, reading]) => (
        <UsageTip
          key={key}
          model={{
            title: names.get(reading.account_id) ?? reading.account_id,
            rows: [
              {
                label: t("observedLabel"),
                value: new Date(reading.observed_at * 1000).toLocaleString(),
              },
              {
                label: t("resetLabel"),
                value: new Date(reading.resets_at * 1000).toLocaleString(),
              },
              { label: t("windowLabel"), value: reading.window_id },
            ],
          }}
          tapOpens
        >
          <button type="button" className="ua-closing">
            <UsageName>{names.get(reading.account_id) ?? reading.account_id}</UsageName>
            <b>
              {reading.remaining.state === "unknown"
                ? t("overviewUnknown")
                : reading.remaining.formatted?.high
                  ? `≤${formatRingPercent(reading.remaining.formatted.high)}%`
                  : t("overviewUnknown")}
            </b>
            <small>
              {new Date(reading.observed_at * 1000).toLocaleString(undefined, {
                month: "2-digit",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
              })}
            </small>
          </button>
        </UsageTip>
      ))}
    </div>
  ) : (
    <AnalysisUnknown
      reason={model ? t("quotaNotAttributableByModel") : t("noEligibleClosingObs")}
    />
  );
  return embedded ? (
    content
  ) : (
    <AnalysisPanel title={t("unusedLastPeriod")} caption={t("measuredClosingObs")}>
      {content}
    </AnalysisPanel>
  );
}

export function V2QuotaClosings({
  filter,
  names,
}: {
  filter: PageFilter;
  names: Map<string, string>;
}) {
  const visible = useAnalysisVisible();
  const keys = filter.account.length ? filter.account : [...names.keys()].sort();
  const range = filter.day
    ? { key: "custom" as const, from: filter.day, to: filter.day }
    : filter.range === "custom"
      ? { key: filter.range, from: filter.from ?? undefined, to: filter.to ?? undefined }
      : { key: filter.range };
  const query = useUsageAnalysis(
    range,
    {
      dimension: "account",
      keys,
      hidden: [],
      enabled: visible && keys.length > 0 && keys.length <= 256,
    },
    false,
  );
  if (query.error)
    return (
      <p className="usage-caption" role="alert">
        {query.error.message}
      </p>
    );
  if (!keys.length || keys.length > 256)
    return <AnalysisUnknown reason={t("noBoundedAccountClosing")} />;
  if (query.isPending) return <p className="usage-caption">{t("readingClosingObs")}</p>;
  return <AnalysisClosings data={query.data?.presentation} names={names} model={false} embedded />;
}
export function AnalysisHeatmap({
  cells,
  timezone,
}: {
  cells: AnalysisPresentation["heat_tokens"];
  timezone: string;
}) {
  const days = [
    t("weekdayMon"),
    t("weekdayTue"),
    t("weekdayWed"),
    t("weekdayThu"),
    t("weekdayFri"),
    t("weekdaySat"),
    t("weekdaySun"),
  ];
  const max = Math.max(1, ...(cells ?? []));
  return (
    <AnalysisPanel title={t("whenUsageIsHighest")} caption={t("tzTokensCaption", { timezone })}>
      {!cells ? (
        <AnalysisUnknown reason={t("incompleteSelectedTokens")} />
      ) : (
        <div className="ua-heat" role="group" aria-label={t("selectedWeekdayHourTokensAria")}>
          {days.map((day, d) => (
            <div key={day}>
              <span>{day}</span>
              <div>
                {Array.from({ length: 24 }, (_, hour) => hour).map((h) => {
                  const tokens = cells[d * 24 + h];
                  return (
                    <UsageTip
                      key={h}
                      className="ua-heat-cell"
                      model={{
                        title: `${day} ${h}:00 · ${timezone}`,
                        rows: [{ label: "Token", value: tokens.toLocaleString("en-US") }],
                      }}
                      tapOpens
                    >
                      <button
                        type="button"
                        aria-label={`${day} ${h}:00 ${tokens} tokens`}
                        style={{
                          background: `color-mix(in srgb, var(--usage-time) ${Math.max(6, (tokens / max) * 100)}%, var(--usage-track))`,
                        }}
                      />
                    </UsageTip>
                  );
                })}
              </div>
            </div>
          ))}
          <footer>
            <span>0</span>
            <span>6</span>
            <span>12</span>
            <span>18</span>
          </footer>
        </div>
      )}
    </AnalysisPanel>
  );
}

const COMPARE_PALETTE = ["#2f6feb", "#d97706", "#059669", "#dc2626", "#7c3aed", "#0891b2"] as const;

function niceTicks(maxVal: number, segments = 4): number[] {
  if (!Number.isFinite(maxVal) || maxVal <= 0) return [0, 1];
  const rough = maxVal / segments;
  const power = 10 ** Math.floor(Math.log10(rough));
  const norm = rough / power;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * power;
  const ticks = [0];
  let cursor = 0;
  while (cursor < maxVal) {
    cursor += step;
    ticks.push(Number(cursor.toPrecision(12)));
  }
  return ticks;
}

export function V2Cumulative({
  data,
  group = "account",
  label,
}: {
  data: UsageAnalysisV2;
  group?: FilterDimension;
  label?: (dimension: FilterDimension, key: string) => string;
}) {
  const [mode, setMode] = useState<"total" | "compare">("total");
  const [view, setView] = useState<"chart" | "table">("chart");
  const currency = data.totals.api_value.currency;
  const money = (value: number) => formatUsageValue(value, currency);
  const points = (data.cumulative ?? []).map((point) => ({
    ...point,
    label:
      typeof point.at === "string"
        ? point.at
        : new Date(point.at * 1000).toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
            timeZone: data.tz,
          }),
  }));
  const isHourly = points.length > 0 && typeof points[0]?.at === "number";
  const stepLabel = t(isHourly ? "analysisStepHourly" : "analysisStepDaily");

  const compareGroups = [...data.groups]
    .filter((row) => !row.remainder && (row.trend?.length ?? 0) > 0)
    .sort((left, right) => (right.tokens ?? 0) - (left.tokens ?? 0))
    .slice(0, COMPARE_PALETTE.length)
    .map((row, idx) => {
      const key = typeof row.key === "string" ? row.key : "";
      const name = key === "" ? t("otherItems") : label ? label(group, key) : key;
      const trendByAt = new Map(
        (row.trend ?? []).map((entry) => [String(entry.at), entry.tokens ?? 0]),
      );
      return {
        seriesKey: `g${idx}`,
        name,
        color: COMPARE_PALETTE[idx],
        trendByAt,
      };
    });

  const canCompare = compareGroups.length >= 2;
  const activeMode = canCompare ? mode : "total";

  const compareRows: Record<string, string | number>[] = points.map((point) => ({
    index: point.index,
    label: point.label,
  }));
  for (const series of compareGroups) {
    let running = 0;
    for (let idx = 0; idx < points.length; idx++) {
      running += series.trendByAt.get(String(points[idx].at)) ?? 0;
      compareRows[idx][series.seriesKey] = running;
    }
  }

  const totalMax = Math.max(
    0,
    ...points.flatMap((point) => [point.bucket ?? 0, point.current ?? 0, point.previous ?? 0]),
  );
  const totalTicks = niceTicks(totalMax);
  const totalTop = totalTicks[totalTicks.length - 1] ?? 1;
  const totalAxisWidth = Math.max(
    60,
    Math.ceil(Math.max(...totalTicks.map((value) => money(value).length)) * 7.5) + 16,
  );

  const compareMax = Math.max(
    0,
    ...compareRows.flatMap((row) =>
      compareGroups.map((series) => Number(row[series.seriesKey] ?? 0)),
    ),
  );
  const compareTicks = niceTicks(compareMax);
  const compareTop = compareTicks[compareTicks.length - 1] ?? 1;
  const compareAxisWidth = Math.max(
    58,
    Math.ceil(Math.max(...compareTicks.map((value) => formatOverviewTokens(value).length)) * 7.5) +
      16,
  );

  const sections = getAnalysisSections();
  const hasData = data.complete && points.length > 0;
  const headerActions = hasData ? (
    <div className="ua-section-controls">
      <span className="ua-step-tag">{stepLabel}</span>
      {canCompare ? (
        <div className="ua-segment" role="group" aria-label={sections.cumulative}>
          <button
            type="button"
            aria-pressed={activeMode === "total"}
            onClick={() => setMode("total")}
          >
            {t("analysisModeTotal")}
          </button>
          <button
            type="button"
            aria-pressed={activeMode === "compare"}
            onClick={() => setMode("compare")}
          >
            {t("analysisModeCompare")}
          </button>
        </div>
      ) : null}
      <div className="ua-segment" role="group" aria-label={t("analysisViewChart")}>
        <button type="button" aria-pressed={view === "chart"} onClick={() => setView("chart")}>
          {t("analysisViewChart")}
        </button>
        <button type="button" aria-pressed={view === "table"} onClick={() => setView("table")}>
          {t("analysisViewTable")}
        </button>
      </div>
    </div>
  ) : undefined;

  return (
    <AnalysisSection id="cumulative" title={sections.cumulative} headerActions={headerActions}>
      {hasData ? (
        <>
          <p className="usage-caption">
            {activeMode === "compare"
              ? t("analysisCompareCaption")
              : t("atApiPriceCurrentPrevious")}
          </p>
          {activeMode === "compare" ? (
            <div className="ua-compare-legend">
              {compareGroups.map((series) => (
                <span key={series.seriesKey} className="ua-compare-chip">
                  <span className="ua-compare-dot" style={{ background: series.color }} />
                  <UsageName>{series.name}</UsageName>
                </span>
              ))}
            </div>
          ) : null}
          {view === "table" ? (
            <div className="ua-ctab-wrap">
              <table className="ua-ctab" aria-label={sections.cumulative}>
                <thead>
                  <tr>
                    <th scope="col">{t("analysisTableTime")}</th>
                    {activeMode === "compare" ? (
                      compareGroups.map((series) => (
                        <th scope="col" key={series.seriesKey}>
                          <UsageName>{series.name}</UsageName>
                        </th>
                      ))
                    ) : (
                      <>
                        <th scope="col">{t("analysisTableBucket")}</th>
                        <th scope="col">{t("analysisTableCurrent")}</th>
                        <th scope="col">{t("analysisTablePrevious")}</th>
                      </>
                    )}
                  </tr>
                </thead>
                <tbody>
                  {points.map((point, idx) => (
                    <tr key={point.index}>
                      <td>{point.label}</td>
                      {activeMode === "compare" ? (
                        compareGroups.map((series) => (
                          <td key={series.seriesKey}>
                            {formatOverviewTokens(Number(compareRows[idx][series.seriesKey] ?? 0))}
                          </td>
                        ))
                      ) : (
                        <>
                          <td>{point.bucket != null ? money(point.bucket) : "—"}</td>
                          <td>{point.current != null ? money(point.current) : "—"}</td>
                          <td>{point.previous != null ? money(point.previous) : "—"}</td>
                        </>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : activeMode === "compare" ? (
            <div className="ua-v2-chart" role="img" aria-label={t("analysisCompareCaption")}>
              <ResponsiveContainer width="100%" height="100%" minWidth={0}>
                <LineChart data={compareRows} margin={{ top: 10, right: 16, bottom: 8, left: 4 }}>
                  <CartesianGrid vertical={false} stroke="var(--usage-line)" />
                  <XAxis
                    dataKey="index"
                    type="number"
                    domain={["dataMin", "dataMax"]}
                    padding={{ left: 10, right: 10 }}
                    interval="preserveStartEnd"
                    minTickGap={24}
                    tickMargin={6}
                    tickFormatter={(index: number) =>
                      points.find((point) => point.index === index)?.label ?? ""
                    }
                  />
                  <YAxis
                    width={compareAxisWidth}
                    domain={[0, compareTop]}
                    ticks={compareTicks}
                    tickFormatter={(value: number) => formatOverviewTokens(value)}
                  />
                  <Tooltip
                    labelFormatter={(index) =>
                      points.find((point) => point.index === index)?.label ?? ""
                    }
                    formatter={(value) =>
                      typeof value === "number" ? formatOverviewTokens(value) : "—"
                    }
                  />
                  {compareGroups.map((series) => (
                    <Line
                      key={series.seriesKey}
                      dataKey={series.seriesKey}
                      name={series.name}
                      type="stepAfter"
                      stroke={series.color}
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                      isAnimationActive={false}
                    />
                  ))}
                </LineChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <div className="ua-v2-chart" role="img" aria-label={t("cumulativeApiUsageAria")}>
              <ResponsiveContainer width="100%" height="100%" minWidth={0}>
                <ComposedChart data={points} margin={{ top: 10, right: 16, bottom: 8, left: 4 }}>
                  <CartesianGrid vertical={false} stroke="var(--usage-line)" />
                  <XAxis
                    dataKey="index"
                    type="number"
                    domain={["dataMin", "dataMax"]}
                    padding={{ left: 10, right: 10 }}
                    interval="preserveStartEnd"
                    minTickGap={24}
                    tickMargin={6}
                    tickFormatter={(index: number) =>
                      points.find((point) => point.index === index)?.label ?? ""
                    }
                  />
                  <YAxis
                    width={totalAxisWidth}
                    domain={[0, totalTop]}
                    ticks={totalTicks}
                    tickFormatter={money}
                  />
                  <Tooltip
                    labelFormatter={(index) =>
                      points.find((point) => point.index === index)?.label ?? ""
                    }
                    formatter={(value) => (typeof value === "number" ? money(value) : "—")}
                  />
                  <Bar
                    dataKey="bucket"
                    name={t("usageInBucket")}
                    fill="var(--usage-accent-soft)"
                    isAnimationActive={false}
                  />
                  <Line
                    dataKey="current"
                    name={t("currentPeriodLabel")}
                    type="stepAfter"
                    stroke="var(--usage-time)"
                    dot={false}
                    connectNulls
                    isAnimationActive={false}
                  />
                  <Line
                    dataKey="previous"
                    name={t("previousPeriodLabel")}
                    type="stepAfter"
                    stroke="var(--usage-ink-3)"
                    strokeDasharray="4 4"
                    dot={false}
                    connectNulls
                    isAnimationActive={false}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </div>
          )}
        </>
      ) : (
        <AnalysisUnknown reason={t("noCompleteApiPriceSeries")} />
      )}
    </AnalysisSection>
  );
}

const weekdayKeys = [
  "weekdayMon",
  "weekdayTue",
  "weekdayWed",
  "weekdayThu",
  "weekdayFri",
  "weekdaySat",
  "weekdaySun",
] as const;
export function V2Heatmap({
  data,
  selected,
  onSlot,
}: {
  data: UsageAnalysisV2;
  selected: string | null;
  onSlot: (slot: string) => void;
}) {
  const sections = getAnalysisSections();
  const weekdays = weekdayKeys.map((key) => t(key));
  const cells = new Map(data.heat.map((item) => [item.slot, item.tokens]));
  const max = Math.max(1, ...data.heat.map((cell) => cell.tokens ?? 0));
  return (
    <AnalysisSection id="heat" title={sections.heat} folded>
      <div className="ua-v2-heat-scroll">
        <div className="ua-v2-heat">
          {weekdays.map((name, day) => (
            <div key={name} className="ua-v2-heat-row">
              <span>{name}</span>
              {Array.from({ length: 24 }, (_, hour) => {
                const time = `${String(hour).padStart(2, "0")}:00`;
                const slot = `${day + 1}-${time.slice(0, 2)}`;
                const value = cells.get(slot);
                const text = t("heatCellAria", {
                  day: name,
                  time,
                  tokens: value == null ? t("overviewUnknown") : formatOverviewTokens(value),
                });
                return (
                  <button
                    type="button"
                    key={slot}
                    title={text}
                    aria-label={text}
                    aria-pressed={slot === selected}
                    onClick={() => onSlot(slot)}
                    style={
                      {
                        "--ua-heat-strength": `${value ? 15 + (75 * value) / max : 0}%`,
                      } as CSSProperties
                    }
                  />
                );
              })}
            </div>
          ))}
        </div>
      </div>
      <p className="usage-caption">{data.tz}</p>
    </AnalysisSection>
  );
}

function share(value: number | null | undefined) {
  return value == null ? t("overviewUnknown") : `${formatRingPercent(value)}%`;
}

export function V2Hosts({
  data,
  filter,
  hosts,
  onHost,
}: {
  data: UsageAnalysisV2;
  filter: PageFilter;
  hosts: Map<string, UsageHostView>;
  onHost: (key: string) => void;
}) {
  const sections = getAnalysisSections();
  const [expanded, setExpanded] = useState<string | null>(null);
  const rows = data.facets.host;
  return (
    <AnalysisSection id="hosts" title={sections.hosts}>
      {rows.length ? (
        <div className="ua-v2-hosts">
          {rows.map((row) => {
            const key = typeof row.key === "string" ? row.key : null;
            const host = key === null ? undefined : hosts.get(key);
            const title =
              key === null ? t("otherHostsLabel") : (host?.name ?? (key || t("noHostLabel")));
            const active = key !== null && filter.host.includes(key);
            return (
              <div
                className="ua-v2-host"
                key={JSON.stringify(row.key)}
                data-selected={active || undefined}
                data-dimmed={(!!filter.host.length && !active) || undefined}
              >
                <div className="ua-v2-host-head">
                  {key === null ? (
                    <strong>{title}</strong>
                  ) : (
                    <button
                      type="button"
                      aria-pressed={active}
                      disabled={filter.host.length >= 64 && !active}
                      onClick={() => onHost(key)}
                    >
                      <UsageName>{title}</UsageName>
                    </button>
                  )}
                  <small>
                    {host?.read_at == null
                      ? t("noHostReading")
                      : t("readAgo", {
                          age: formatAge(Math.max(0, data.generated_at - host.read_at)),
                        })}
                  </small>
                </div>
                <div className="usage-caption">
                  {t("hostTokensRequestsSummary", {
                    api: analysisValueText(row.api_value),
                    tokens:
                      row.tokens == null ? t("overviewUnknown") : formatOverviewTokens(row.tokens),
                    requests: row.requests?.toLocaleString() ?? t("overviewUnknown"),
                  })}
                </div>
                <div className="usage-caption">
                  {t("tokenShareLabel")} {share(row.token_share_pct)} · {t("costShareLabel")}{" "}
                  {share(row.cost_share_pct)}
                </div>
                {key !== null ? (
                  <>
                    <button
                      type="button"
                      className="ua-host-agents"
                      aria-expanded={expanded === key}
                      onClick={() => setExpanded(expanded === key ? null : key)}
                    >
                      {t("topAgentsLabel")}
                    </button>
                    {expanded === key ? <HostAgents filter={filter} host={key} /> : null}
                  </>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : (
        <p className="usage-caption">{t("overviewNoHosts")}</p>
      )}
    </AnalysisSection>
  );
}

function HostAgents({ filter, host }: { filter: PageFilter; host: string }) {
  const query = useUsageAnalysisV2(
    { ...filter, group: "agent", host: [host] },
    { previous: false, poll: false },
  );
  if (query.error)
    return (
      <p className="usage-caption" role="alert">
        {query.error.message}
      </p>
    );
  if (!query.data) return <p className="usage-caption">{t("readingAgents")}</p>;
  const selected = filter.agent;
  const agents = query.data.groups
    .filter(
      (row) =>
        typeof row.key === "string" &&
        row.tokens != null &&
        (!selected.length || selected.includes(row.key)),
    )
    .sort((left, right) => (right.tokens ?? 0) - (left.tokens ?? 0))
    .slice(0, 3);
  return query.data.complete && agents.length ? (
    <ul className="usage-caption">
      {agents.map((row) => (
        <li key={String(row.key)}>
          {row.key || "Untagged"} · {formatOverviewTokens(row.tokens!)}
        </li>
      ))}
    </ul>
  ) : (
    <p className="usage-caption">{t("noCompleteAgentBreakdown")}</p>
  );
}

export function V2Composition({ data }: { data: UsageAnalysisV2 }) {
  const sections = getAnalysisSections();
  return (
    <AnalysisSection id="composition" title={sections.composition} folded>
      <UsageClassComposition classes={data.classes} complete={data.complete} />
    </AnalysisSection>
  );
}

export function V2CacheSavings({ data }: { data: UsageAnalysisV2 }) {
  const sections = getAnalysisSections();
  const savings = data.cache_savings;
  const amount = data.complete ? savings?.amount : null;
  const unknown = !amount || amount.state === "unknown";
  const cacheReads = data.classes.items.find((item) => item.kind === "cache_read")?.tokens;
  const cacheReadPct = data.cache_read_pct;
  const caption = !data.complete
    ? t("analysisIncomplete")
    : unknown
      ? t("savingsBoundsUnavailable")
      : savings.split_keys || savings.unbounded_keys
        ? t("priceEvidenceCoveredUsage")
        : t("fromPriceEvidence");

  return (
    <AnalysisSection id="savings" title={sections.savings} folded>
      <div className="ua-unknown">
        <strong data-unknown={unknown ? "" : undefined}>{analysisValueText(amount)}</strong>
        <small>{caption}</small>
        {cacheReads !== undefined && cacheReadPct != null && (
          <small>
            {t("cacheReadTokensPct", {
              tokens: formatOverviewTokens(cacheReads),
              pct: formatRingPercent(cacheReadPct),
            })}
          </small>
        )}
        {data.complete && !!savings?.split_keys && (
          <small>
            {t("cannotSplitHostAgent", {
              subject:
                savings.split_tokens === null
                  ? t("someCacheReadTokens")
                  : t("cacheReadTokens", { tokens: formatOverviewTokens(savings.split_tokens) }),
            })}
          </small>
        )}
        {data.complete && !unknown && !!savings.unbounded_keys && (
          <small>{t("savingsBoundsMissing")}</small>
        )}
      </div>
    </AnalysisSection>
  );
}
