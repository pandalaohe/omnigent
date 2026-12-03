import { useMemo, useState, type CSSProperties } from "react";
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
import type { PageFilter } from "./usageAnalysisFilters";
import type { UsageHostView } from "./usageBoardData";
import {
  analysisTotals,
  analysisValueText,
  useAnalysisVisible,
  useUsageAnalysis,
  useUsageAnalysisV2,
  type AnalysisCard,
  type AnalysisPresentation,
  type AnalysisRow,
  type AnalysisValue,
  type UsageAnalysisV2,
} from "./usageAnalysisData";

export function AnalysisTrend({ rows }: { rows: AnalysisRow[] }) {
  const points = new Map<number, number>();
  for (const row of rows)
    if (row.contributes_usage && row.tokens !== null)
      points.set(row.hour, (points.get(row.hour) ?? 0) + row.tokens);
  const ordered = [...points].sort(([a], [b]) => a - b);
  const max = Math.max(1, ...ordered.map(([, value]) => value));
  if (!ordered.length || analysisTotals(rows).tokens === null)
    return <span data-unknown="">{t("overviewUnknown")}</span>;
  return (
    <svg className="ua-spark" viewBox="0 0 88 22" role="img" aria-label={t("tokenTrendAria")}>
      <path
        d={ordered
          .map(
            ([, value], index) =>
              `${index ? "L" : "M"}${ordered.length > 1 ? 1 + (86 * index) / (ordered.length - 1) : 44} ${20 - (18 * value) / max}`,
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
  rows,
  partial,
  timezone,
}: {
  rows: AnalysisRow[];
  partial: boolean;
  timezone: string;
}) {
  const cells = useMemo(() => {
    const buckets = Array<number>(168).fill(0);
    const format = new Intl.DateTimeFormat("en-US", {
      weekday: "short",
      hour: "numeric",
      hourCycle: "h23",
      timeZone: timezone,
    });
    for (const row of rows) {
      if (!row.contributes_usage || row.tokens === null) continue;
      const parts = format.formatToParts(new Date(row.hour * 1000));
      const day = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(
        parts.find((part) => part.type === "weekday")?.value ?? "",
      );
      const hour = Number(parts.find((part) => part.type === "hour")?.value ?? 0);
      if (day >= 0) buckets[day * 24 + hour] += row.tokens;
    }
    return buckets;
  }, [rows, timezone]);
  const days = [
    t("weekdayMon"),
    t("weekdayTue"),
    t("weekdayWed"),
    t("weekdayThu"),
    t("weekdayFri"),
    t("weekdaySat"),
    t("weekdaySun"),
  ];
  const max = Math.max(1, ...cells);
  return (
    <AnalysisPanel title={t("whenUsageIsHighest")} caption={t("tzTokensCaption", { timezone })}>
      {partial || analysisTotals(rows).tokens === null ? (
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

export function V2Cumulative({ data }: { data: UsageAnalysisV2 }) {
  const currency = data.totals.api_value.currency;
  const money = (value: number) => formatUsageValue(value, currency);
  const points = useMemo(() => {
    const dayLabel = new Intl.DateTimeFormat("sv-SE", {
      timeZone: data.tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
    const ordinal = (at: string | number, span: UsageAnalysisV2["span"]) => {
      if (typeof at === "number") return Math.round((at - span.counted_from) / 3600);
      const start = dayLabel.format(new Date(span.requested_from * 1000));
      return Math.round((Date.parse(at) - Date.parse(start)) / 86_400_000);
    };
    const rows = new Map<
      number,
      { index: number; current?: number; previous?: number; bucket?: number; label?: string }
    >();
    for (const [series, span, key] of [
      [data.series, data.span, "current"],
      [data.previous?.series ?? [], data.previous?.span ?? data.span, "previous"],
    ] as const) {
      if (
        !series.every(
          (point) => point.api_value.currency === currency && exactAmount(point.api_value) !== null,
        )
      )
        continue;
      let total = 0;
      for (const point of series) {
        const index = ordinal(point.at, span);
        const row = rows.get(index) ?? { index };
        const amount = exactAmount(point.api_value) ?? 0;
        total += amount;
        row[key] = total;
        if (key === "current") row.bucket = amount;
        if (key === "current" || row.label === undefined)
          row.label =
            typeof point.at === "string"
              ? point.at
              : new Date(point.at * 1000).toLocaleTimeString([], {
                  hour: "2-digit",
                  minute: "2-digit",
                  timeZone: data.tz,
                });
        rows.set(index, row);
      }
    }
    return [...rows.values()].sort((left, right) => left.index - right.index);
  }, [currency, data]);
  const sections = getAnalysisSections();
  return (
    <AnalysisSection id="cumulative" title={sections.cumulative}>
      {data.complete && points.length ? (
        <>
          <p className="usage-caption">{t("atApiPriceCurrentPrevious")}</p>
          <div className="ua-v2-chart" role="img" aria-label={t("cumulativeApiUsageAria")}>
            <ResponsiveContainer width="100%" height="100%" minWidth={0}>
              <ComposedChart data={points} margin={{ top: 8, right: 14, bottom: 4, left: 0 }}>
                <CartesianGrid vertical={false} stroke="var(--usage-line)" />
                <XAxis
                  dataKey="index"
                  type="number"
                  tickFormatter={(index: number) =>
                    points.find((point) => point.index === index)?.label ?? ""
                  }
                />
                <YAxis width={67} tickFormatter={money} />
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

function exactAmount(value: AnalysisValue | undefined) {
  return value?.state === "exact" && value.low !== null ? Number(value.low) : null;
}
function share(value: number | null | undefined, all: (number | null | undefined)[]) {
  if (value == null || all.some((item) => item == null)) return t("overviewUnknown");
  const total = all.reduce<number>((sum, item) => sum + (item ?? 0), 0);
  return total > 0 ? `${formatRingPercent((value / total) * 100)}%` : "—";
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
  const tokens = rows.map((row) => row.tokens);
  const costs = rows.map((row) =>
    row.api_value?.currency === data.totals.api_value.currency ? exactAmount(row.api_value) : null,
  );
  return (
    <AnalysisSection id="hosts" title={sections.hosts}>
      {rows.length ? (
        <div className="ua-v2-hosts">
          {rows.map((row, index) => {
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
                  {t("tokenShareLabel")}{" "}
                  {data.complete ? share(row.tokens, tokens) : t("overviewUnknown")} ·{" "}
                  {t("costShareLabel")}{" "}
                  {data.complete ? share(costs[index], costs) : t("overviewUnknown")}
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
  const total = data.totals.tokens;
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
        {data.complete &&
          cacheReads !== undefined &&
          total !== null &&
          total > 0 &&
          data.classes.unsplit_tokens === 0 && (
            <small>
              {t("cacheReadTokensPct", {
                tokens: formatOverviewTokens(cacheReads),
                pct: formatRingPercent((cacheReads / total) * 100),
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
