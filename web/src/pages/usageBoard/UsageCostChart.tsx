import { t, usageLocaleCode } from "./usageText";
import {
  analysisValueText,
  type AnalysisPresentation,
  type AnalysisValue,
  type UsageAnalysis,
} from "./usageAnalysisData";
import {
  Bar,
  CartesianGrid,
  ComposedChart,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { ProjectedUsageChart, ProjectedUsagePoint } from "./usageActivityData";
import {
  formatCount,
  formatMoney,
  formatOverviewTokens,
  formatTileAmount,
  formatUsageValue,
} from "./usageBoardFormat";
import { UsageTipCard } from "./UsageTip";

function AnalysisChartTooltip({
  active,
  payload,
  tokensUnknown,
}: {
  active?: boolean;
  payload?: readonly {
    payload?: {
      at: number;
      tokens: number | null;
      previous: number | null;
      payment: AnalysisValue | null;
    };
  }[];
  tokensUnknown: boolean;
}) {
  const point = payload?.[0]?.payload;
  return active && point ? (
    <div className="rounded-lg border border-border bg-card-solid p-2.5 shadow-md">
      <UsageTipCard
        model={{
          title: new Date(point.at * 1000).toLocaleString(),
          rows: [
            ...(!tokensUnknown
              ? [{ label: t("overviewTokens"), value: String(point.tokens) }]
              : []),
            ...(point.previous == null
              ? []
              : [{ label: t("chartPrevious"), value: String(point.previous) }]),
            ...(point.payment
              ? [{ label: t("paidLabel"), value: analysisValueText(point.payment) }]
              : []),
          ],
        }}
      />
    </div>
  ) : null;
}

export function UsageAnalysisChart({
  series,
  span,
  previousUnavailable,
}: {
  series: AnalysisPresentation["token_chart"];
  span?: UsageAnalysis["span"];
  previousUnavailable: boolean;
}) {
  const points = (series ?? []).map((point) => ({
    ...point,
    paid: point.payment?.low == null ? undefined : Number(point.payment.low),
  }));
  const unknown = !points.some((point) => point.tokens !== null);
  const hasPrevious = points.some((point) => point.previous !== null);
  const hasPaid = points.some((point) => point.paid !== undefined);
  if (!span || (unknown && !hasPaid))
    return (
      <div className="ua-unknown">
        <strong data-unknown="">{t("overviewUnknown")}</strong>
        <small>{t("noCompleteTokenSeries")}</small>
      </div>
    );
  const currency = points.find((point) => point.payment?.currency)?.payment?.currency ?? "USD";
  return (
    <figure aria-label={t("cumSelectedTokensPaid")}>
      <div style={{ height: 190, width: "100%", minWidth: 0 }}>
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={points} margin={{ top: 8, right: 10, left: 0, bottom: 0 }}>
            <XAxis
              dataKey="at"
              type="number"
              domain={[span.counted_from, span.until]}
              tickFormatter={(at) =>
                new Date(at * 1000).toLocaleDateString(usageLocaleCode(), {
                  month: "short",
                  day: "numeric",
                })
              }
              tick={{ fontSize: 11, fill: "var(--usage-ink-3)" }}
              tickLine={false}
              axisLine={false}
            />
            <YAxis
              yAxisId="tokens"
              width={40}
              tickFormatter={(value) =>
                new Intl.NumberFormat(usageLocaleCode(), {
                  notation: "compact",
                  maximumFractionDigits: 2,
                }).format(value)
              }
              tick={{ fontSize: 11, fill: "var(--usage-ink-3)" }}
              tickLine={false}
              axisLine={false}
            />
            {hasPaid ? (
              <YAxis
                yAxisId="paid"
                orientation="right"
                width={60}
                tickFormatter={(value) => formatUsageValue(value, currency)}
                tick={{ fontSize: 10, fill: "var(--usage-ink-3)" }}
                tickLine={false}
                axisLine={false}
              />
            ) : null}
            <Tooltip content={<AnalysisChartTooltip tokensUnknown={unknown} />} />
            {!unknown ? (
              <Line
                yAxisId="tokens"
                dataKey="tokens"
                name={t("overviewTokens")}
                type="linear"
                dot={false}
                stroke="var(--usage-time)"
                strokeWidth={2}
                isAnimationActive={false}
              />
            ) : null}
            {hasPrevious ? (
              <Line
                yAxisId="tokens"
                dataKey="previous"
                name={t("chartPrevious")}
                type="linear"
                dot={false}
                stroke="var(--usage-ink-3)"
                strokeDasharray="4 4"
                strokeWidth={1.7}
                isAnimationActive={false}
              />
            ) : null}
            {hasPaid ? (
              <Line
                yAxisId="paid"
                dataKey="paid"
                name={t("paidLabel")}
                type="linear"
                dot={false}
                stroke="var(--usage-ok)"
                strokeWidth={2}
                isAnimationActive={false}
              />
            ) : null}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <figcaption className="text-xs text-muted-foreground">
        {t("overviewTokens")} · {hasPaid ? t("paidRightAxis") : ""}
        {t("atApiPrice")}: {t("notAvailableYet")}
      </figcaption>
      {previousUnavailable && !hasPrevious ? (
        <figcaption className="text-xs text-muted-foreground">
          {t("previousSelectedSeriesUnavailable")}
        </figcaption>
      ) : null}
    </figure>
  );
}

function ChartTip({
  active,
  payload,
  tokens,
  bucketUnit,
  timeZone,
}: {
  active?: boolean;
  payload?: readonly { payload?: ProjectedUsagePoint }[];
  tokens: boolean;
  bucketUnit?: "hour" | "day";
  timeZone?: string;
}) {
  const point = payload?.[0]?.payload;
  if (!active || !point) return null;
  const figure = (value: number | null, incomplete?: boolean) => {
    if (value == null) return "—";
    return tokens
      ? `${incomplete ? "≥" : ""}${bucketUnit ? formatOverviewTokens(value) : formatCount(value)}`
      : formatMoney(value);
  };
  return (
    <div className="rounded-lg border border-border bg-card-solid p-2.5 shadow-md">
      <UsageTipCard
        model={{
          title: new Date(point.at * 1000).toLocaleString(usageLocaleCode(), {
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit",
            timeZone,
          }),
          rows: [
            { label: t("nowLabel"), value: figure(point.now, point.now_incomplete) },
            ...(point.previous === null
              ? []
              : [
                  {
                    label: t("chartPrevious"),
                    value: figure(point.previous, point.previous_incomplete),
                  },
                ]),
            { label: t("thisBucket"), value: figure(point.bucket, point.bucket_incomplete) },
          ],
          dividerBefore: 2,
        }}
      />
    </div>
  );
}

/** Round axis steps (1, 2, 2.5 or 5 × 10ⁿ) from zero past the series' top. */
export function niceTicks(top: number, count = 4, minStep = 0): number[] {
  if (!(top > 0)) return [0, Math.max(1, minStep)];
  const raw = Math.max(top / count, minStep);
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = ([1, 2, 2.5, 5, 10].find((factor) => factor * power >= raw) ?? 10) * power;
  const ticks: number[] = [];
  for (let value = 0; value < top + step * 0.001; value += step) ticks.push(value);
  if (ticks[ticks.length - 1] < top) ticks.push(ticks[ticks.length - 1] + step);
  return ticks.map((value) => Number(value.toPrecision(12)));
}

function LegendSwatch({ kind }: { kind: "now" | "previous" | "bucket" | "fee" }) {
  return <span className="usage-legend-swatch" data-kind={kind} aria-hidden="true" />;
}

export function UsageCostChart({
  tokens,
  fee,
  projection,
}: {
  tokens: boolean;
  fee?: number;
  projection: ProjectedUsageChart;
}) {
  const bucketUnit = projection.bucket_unit;
  const points = tokens ? projection.tokens : projection.money;
  const last = points.at(-1);
  const formatter = (value: number) => (tokens ? formatOverviewTokens(value) : formatMoney(value));
  // Axis ticks are scale labels: two-decimal steps never repeat, large ones shorten.
  const tickText = (value: number) =>
    tokens ? formatCount(value) : formatTileAmount(value, "USD");
  const hourly = bucketUnit === "hour";
  const dateLabel = (at: number) =>
    new Date(at * 1000).toLocaleString(
      usageLocaleCode(),
      hourly
        ? { hour: "numeric", timeZone: projection.tz }
        : { month: "short", day: "numeric", timeZone: projection.tz },
    );
  if (!points.length) return <p className="usage-chart-empty">{t("noUsageRecordedInRange")}</p>;
  if (!points.some((point) => point.now != null || point.previous != null))
    return (
      <p className="usage-chart-empty">
        {t(tokens ? "usageChartTokensUnavailable" : "usageChartUnpriced")}
      </p>
    );
  const showFee = !tokens && fee !== undefined;
  const top = Math.max(
    ...points.map((point) => Math.max(point.now ?? 0, point.previous ?? 0)),
    showFee ? (fee ?? 0) : 0,
  );
  // Bars and lines share this one axis, so a bar's height is its real amount.
  const ticks = niceTicks(top, 4, tokens ? 1 : 0.01);
  const axisWidth = Math.max(44, Math.max(...ticks.map((tick) => tickText(tick).length)) * 7 + 18);
  const mark = tokens ? (last?.now_incomplete ? "≥" : "") : projection.mark;
  const previousMark = tokens ? (last?.previous_incomplete ? "≥" : "") : projection.previous_mark;
  return (
    <figure aria-label={t("cumUsagePerBucket")} className="usage-chart">
      <figcaption className="usage-legend">
        <span data-testid="usage-chart-now">
          <LegendSwatch kind="now" />
          {t("chartNow")} <b>{last?.now != null ? `${mark ?? ""}${formatter(last.now)}` : "—"}</b>
        </span>
        {last?.previous != null ? (
          <span>
            <LegendSwatch kind="previous" />
            {t("chartPrevious")}{" "}
            <b>
              {previousMark ?? ""}
              {formatter(last.previous)}
            </b>
          </span>
        ) : null}
        <span>
          <LegendSwatch kind="bucket" />
          {t(hourly ? "chartHourly" : "chartDaily")}
        </span>
        {!tokens && fee !== undefined ? (
          <span>
            <LegendSwatch kind="fee" />
            {t("chartFee")} <b>{formatMoney(fee)}</b>
          </span>
        ) : null}
      </figcaption>
      <div className="usage-chart-plot">
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart<ProjectedUsagePoint>
            data={
              showFee && fee !== undefined
                ? points.map((point, index) => ({
                    ...point,
                    fee: (fee * (index + 1)) / points.length,
                  }))
                : points
            }
            margin={{ top: 6, right: 4, left: 0, bottom: 0 }}
          >
            <CartesianGrid
              yAxisId="total"
              vertical={false}
              stroke="var(--usage-grid)"
              strokeDasharray="2 4"
            />
            <XAxis
              dataKey="at"
              type="number"
              domain={["dataMin", "dataMax"]}
              tickFormatter={dateLabel}
              tick={{ fontSize: 12, fill: "var(--usage-ink-3)" }}
              tickLine={false}
              axisLine={false}
              interval="preserveStartEnd"
              minTickGap={28}
              tickMargin={6}
            />
            <YAxis
              yAxisId="total"
              width={axisWidth}
              ticks={ticks}
              domain={[0, ticks[ticks.length - 1]]}
              tickFormatter={tickText}
              tick={{ fontSize: 12, fill: "var(--usage-ink-3)" }}
              tickLine={false}
              axisLine={false}
            />
            <Tooltip
              content={
                <ChartTip tokens={tokens} bucketUnit={bucketUnit} timeZone={projection.tz} />
              }
              cursor={{ fill: "var(--accent)" }}
            />
            <Bar
              yAxisId="total"
              dataKey="bucket"
              fill="var(--usage-bar)"
              radius={[2, 2, 0, 0]}
              maxBarSize={28}
              isAnimationActive={false}
            />
            <Line
              yAxisId="total"
              type="stepAfter"
              dataKey="previous"
              stroke="var(--usage-ink-3)"
              strokeDasharray="4 4"
              strokeWidth={1.7}
              dot={false}
              isAnimationActive={false}
            />
            <Line
              yAxisId="total"
              type="stepAfter"
              dataKey="now"
              stroke="var(--usage-series)"
              strokeWidth={2}
              dot={false}
              isAnimationActive={false}
            />
            {showFee ? (
              <Line
                yAxisId="total"
                dataKey="fee"
                stroke="var(--success)"
                strokeWidth={1.6}
                dot={false}
                isAnimationActive={false}
              />
            ) : null}
          </ComposedChart>
        </ResponsiveContainer>
      </div>
    </figure>
  );
}
