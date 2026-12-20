import { lazy, Suspense, useState } from "react";
import { Link, useSearchParams } from "@/lib/routing";
import { useBoardPath } from "./usageBoardLinks";
import { useQuery } from "@tanstack/react-query";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import {
  useUsageAccountActivity,
  useUsageActivity,
  type UsageAccountActivity,
  type UsageModelActivity,
} from "./usageActivityData";
import type { AnalysisClasses, UsageAnalysisV2 } from "./usageAnalysisData";
import { USAGE_BOARD_POLL_MS } from "./usageBoardData";
import { usageRangeQuery } from "./UsageRangeControl";
import { usageJson } from "./usagePriceSourceData";
import { t } from "./usageText";
import type { UsageAccountView } from "./usageBoardData";
import { usageFigure } from "./usageAmountData";
import {
  formatFullDate,
  formatCount,
  formatMoney,
  formatOverviewTokens,
  formatPercentReading,
} from "./usageBoardFormat";
import { UsageName } from "./UsageName";
import { FigureText } from "./UsageFigure";
import { UsageAccountMoney } from "./UsageAccountMoney";
import { usePricingBaseline, accountCostClass } from "./usagePricingData";
import { analysisLink, filterFromQuery, type PageFilter } from "./usageAnalysisFilters";
import { toDateInput } from "./usageBoardSelect";

const UsageCostChart = lazy(() =>
  import("./UsageCostChart").then((m) => ({ default: m.UsageCostChart })),
);

export function UsagePoolCost({ account }: { account: UsageAccountView }) {
  const [selected, setSelected] = useState(1);
  const [selectedTokens, setTokens] = useState(false);
  const [search] = useSearchParams();
  const focus = search.get("focus");
  const today = useUsageAccountActivity(account.id, focus, true, { key: "today" }, true);
  const period = useUsageAccountActivity(account.id, focus, true, { key: "period" }, true);
  const reads = [today, period];
  const amounts = reads.map((read) =>
    read.data?.accounts.find((item) => item.account === account.id),
  );
  const queryState = reads[selected];
  const own = amounts[selected];
  const error = queryState.error;
  const pricing = usePricingBaseline();
  const free = pricing.data && accountCostClass(pricing.data, account.id) === "free";
  const tokens = !!free || selectedTokens;
  if (
    free &&
    !amounts.some((amount) =>
      amount?.chart?.tokens.some((point) => point.now != null || point.previous != null),
    )
  )
    return null;
  return (
    <>
      <section aria-label={t("overviewCost")} className="usage-card usage-detail-cost">
        <div className="usage-card-head">
          <h2 className="usage-card-title">{t(free ? "tokensLabel" : "overviewCost")}</h2>
          {!free ? (
            <div
              className="usage-overview-units flex text-xs"
              role="group"
              aria-label={t("usageChartUnit")}
            >
              {[false, true].map((showTokens) => (
                <button
                  key={String(showTokens)}
                  type="button"
                  aria-pressed={tokens === showTokens}
                  onClick={() => setTokens(showTokens)}
                >
                  {t(showTokens ? "overviewTokens" : "overviewMoney")}
                </button>
              ))}
            </div>
          ) : null}
        </div>
        {focus ? (
          <UsageName className="usage-caption">{t("poolUsageOnly", { focus })}</UsageName>
        ) : null}
        <div className="usage-detail-cells" role="group" aria-label={t("overviewRange")}>
          {[
            { key: "today", label: t("overviewToday") },
            { key: "period", label: t("overviewPeriod") },
          ].map(({ key, label }, index) => {
            const read = reads[index];
            const amount = amounts[index];
            const point = tokens ? amount?.chart?.tokens.at(-1) : undefined;
            const mark = tokens
              ? point?.now_incomplete && point.now != null
                ? "≥"
                : ""
              : (amount?.mark ?? "");
            const figures =
              amount && point?.now_incomplete
                ? { ...amount.totals, tokens: point.now }
                : amount?.totals;
            return (
              <button
                key={key}
                type="button"
                aria-label={
                  figures && !read.error
                    ? `${label} ${mark}${usageFigure(figures, tokens)}`
                    : undefined
                }
                aria-pressed={selected === index}
                onClick={() => setSelected(index)}
              >
                <span>{label}</span>
                <b>
                  {read.error ? (
                    t("unavailableLabel")
                  ) : figures ? (
                    <>
                      {mark ? <span className="usage-approx">{mark}</span> : null}
                      <FigureText text={usageFigure(figures, tokens, true)} />
                    </>
                  ) : (
                    "—"
                  )}
                </b>
              </button>
            );
          })}
        </div>
        {error ? (
          <p role="alert" className="usage-caption text-destructive">
            {t("overviewReadError")}
          </p>
        ) : queryState.isPending ? (
          <p className="usage-caption">{t("overviewReading")}</p>
        ) : own ? (
          <>
            <p className="usage-caption">
              {formatFullDate(own.span.counted_from)} – {formatFullDate(own.span.until)}
            </p>
            {own.chart ? (
              <Suspense fallback={null}>
                <UsageCostChart tokens={tokens} projection={own.chart} />
              </Suspense>
            ) : (
              <p className="usage-caption">{t("usageChartUnavailable")}</p>
            )}
          </>
        ) : (
          <p className="usage-caption">{focus ? t("poolNoProvenUsage") : t("overviewNoUsage")}</p>
        )}
        {!focus && !free ? (
          <UsageAccountMoney
            accountId={account.id}
            range={{ key: selected === 0 ? "today" : "period" }}
            compact
          />
        ) : null}
      </section>
      {!free ? (
        <details className="usage-card usage-fold">
          <summary>{t("costBreakdownLabel")}</summary>
          {own?.models?.length ? (
            own.models.map((model) => (
              <div key={model.model} className="usage-row">
                <UsageName className="flex-1">{model.model}</UsageName>
                <FigureText className="usage-row-figure" text={usageFigure(model, false)} />
              </div>
            ))
          ) : (
            <p className="usage-caption">{t("noModelUsageInRange")}</p>
          )}
        </details>
      ) : null}
    </>
  );
}

const overviewRanges = {
  today: "overviewToday",
  d7: "overviewWeek",
  d30: "overviewMonth",
  period: "overviewPeriod",
} as const;
type OverviewRange = keyof typeof overviewRanges;

export function useOverviewCostReads(
  account: string | undefined,
  enabled: boolean,
  accountIds: readonly string[],
) {
  const board = account ? undefined : accountIds;
  const today = useUsageActivity(account, enabled, { key: "today" }, true, board);
  const d7 = useUsageActivity(account, enabled, { key: "d7" }, true, board);
  const d30 = useUsageActivity(account, enabled, { key: "d30" }, true, board);
  const period = useUsageActivity(account, enabled, { key: "period" }, true, board);
  return { today, d7, d30, period };
}

export function overviewRange(range: string | null): OverviewRange {
  return range === "today" || range === "d30" || range === "period" ? range : "d7";
}

function overviewAnalysisRange(
  range: OverviewRange,
  amounts: UsageAccountActivity[],
): Pick<PageFilter, "range" | "from" | "to"> {
  if (range !== "period") return { range, from: null, to: null };
  const span = amounts[0]?.span;
  if (
    span &&
    amounts.every(
      (amount) =>
        amount.span.requested_from === span.requested_from && amount.span.until === span.until,
    )
  ) {
    const start = new Date(span.requested_from * 1000);
    const until = new Date(span.until * 1000);
    const from = toDateInput(start.getTime());
    const endDay = toDateInput(until.getTime());
    const endAtMidnight = until.getTime() === new Date(`${endDay}T00:00:00`).getTime();
    const to = endAtMidnight ? toDateInput(until.getTime() - 1) : endDay;
    if (
      (endAtMidnight || endDay === toDateInput(Date.now())) &&
      start.getTime() === new Date(`${from}T00:00:00`).getTime() &&
      span.requested_from === span.counted_from &&
      span.requested_from % 3600 === 0
    ) {
      const candidate = filterFromQuery(new URLSearchParams({ range: "custom", from, to }));
      if (candidate.range === "custom")
        return { range: candidate.range, from: candidate.from, to: candidate.to };
    }
  }
  return { range: "d30", from: null, to: null };
}

export function UsageAccountCost({
  account,
  accounts,
  reads,
}: {
  account?: UsageAccountView;
  accounts: UsageAccountView[];
  reads: ReturnType<typeof useOverviewCostReads>;
}) {
  const [search, setSearch] = useSearchParams();
  const boardPath = useBoardPath();
  const board = useUsageContextPreferences().board;
  const unit = search.get("unit");
  const tokens = unit === "tokens" || (unit !== "money" && board.unit === "tokens");
  const selected = overviewRange(search.get("range"));
  const [expanded, setExpanded] = useState(false);
  const own = (read: typeof reads.d7) =>
    read.data?.accounts.find((item) => item.account === account?.id);
  const displayedAmount = (read: typeof reads.d7) => (account ? own(read) : read.data?.board);
  const query = reads[selected];
  const amount = displayedAmount(query);
  // Classes use calendar spans. Keep their model comparison in the same span.
  const compositionRange = selected === "period" ? "d30" : selected;
  const drill = overviewAnalysisRange(selected, query.data?.accounts ?? []);

  function pick(key: string, value: string) {
    const next = new URLSearchParams(search);
    next.set(key, value);
    setSearch(next);
  }

  return (
    <>
      <section className="usage-card usage-overview-cost" aria-label={t("overviewCost")}>
        <div className="usage-card-head">
          <h2 className="usage-card-title">{t("overviewCost")}</h2>
          <div
            className="usage-overview-units flex text-xs"
            role="group"
            aria-label={t("overviewUnit")}
          >
            <button type="button" aria-pressed={!tokens} onClick={() => pick("unit", "money")}>
              {t("overviewMoney")}
            </button>
            <button type="button" aria-pressed={tokens} onClick={() => pick("unit", "tokens")}>
              {t("overviewTokens")}
            </button>
          </div>
        </div>
        <div
          className="usage-detail-cells usage-overview-cells"
          role="group"
          aria-label={t("overviewRange")}
        >
          {(Object.keys(overviewRanges) as OverviewRange[]).map((key) => {
            const read = reads[key];
            const value = displayedAmount(read);
            const totals = account || tokens ? value?.totals : value?.totals.metered;
            return (
              <button
                key={key}
                type="button"
                className="usage-detail-cell"
                aria-pressed={selected === key}
                onClick={() => pick("range", key)}
              >
                <span>{t(overviewRanges[key])}</span>
                <b className="usage-overview-cell-value">
                  <FigureText
                    text={
                      totals && tokens && totals.tokens !== null
                        ? formatOverviewTokens(totals.tokens)
                        : totals
                          ? usageFigure(totals, tokens)
                          : "—"
                    }
                  />
                </b>
                {!tokens &&
                value?.mark &&
                totals &&
                (totals.cost_usd !== null || totals.unpriced > 0) ? (
                  <small>{t("overviewEstimate")}</small>
                ) : null}
              </button>
            );
          })}
        </div>
        {query.error ? (
          <p role="alert" className="usage-caption text-destructive">
            {t("overviewReadError")}
          </p>
        ) : query.isPending ? (
          <p className="usage-caption">{t("overviewReading")}</p>
        ) : amount?.chart ? (
          <Suspense fallback={null}>
            <UsageCostChart
              tokens={tokens}
              projection={amount.chart}
              fee={own(query)?.chart_fee ?? undefined}
            />
          </Suspense>
        ) : (
          <p className="usage-caption">{t("noUsageRecordedInRange")}</p>
        )}
        <Link
          className="justify-self-end text-xs underline underline-offset-2"
          to={boardPath(analysisLink(search, { ...drill, account: account ? [account.id] : [] }))}
        >
          {selected === "period" && drill.range !== "custom"
            ? t("overviewAnalysisRange", { range: t(overviewRanges[compositionRange]) })
            : t("overviewAnalysis")}{" "}
          <span aria-hidden="true">›</span>
        </Link>
      </section>
      <details
        className="usage-card usage-fold"
        onToggle={(event) => setExpanded(event.currentTarget.open)}
      >
        <summary>{t("overviewComposition")}</summary>
        {expanded ? (
          <UsageCostComposition
            accountIds={account ? [account.id] : accounts.map(({ id }) => id)}
            range={compositionRange}
            models={displayedAmount(reads[compositionRange])?.models ?? []}
          />
        ) : null}
      </details>
    </>
  );
}

export function UsageOverviewHosts({
  accounts,
  account,
  range,
  query,
}: {
  accounts: UsageAccountView[];
  account?: string;
  range: OverviewRange;
  query: ReturnType<typeof useUsageActivity>;
}) {
  const boardPath = useBoardPath();
  const [search] = useSearchParams();
  const hostNames = new Map(
    accounts.flatMap((item) => item.hosts.map((host) => [host.host_id, host.name])),
  );
  const amounts = query.data?.accounts ?? [];
  const drill = overviewAnalysisRange(range, amounts);
  const activity = account ? amounts.find((item) => item.account === account) : query.data?.board;
  const hosts = activity?.hosts ?? [];
  return (
    <section className="usage-card" aria-label={t("overviewHosts")}>
      <h2 className="usage-card-title">{t("overviewHosts")}</h2>
      {query.isPending ? (
        <p className="usage-caption">{t("overviewReading")}</p>
      ) : query.error ? (
        <p className="usage-caption">{t("overviewReadError")}</p>
      ) : hosts.length ? (
        <>
          {range === "period" && drill.range !== "custom" ? (
            <p className="usage-caption">
              {t("overviewAnalysisRange", { range: t(overviewRanges.d30) })}
            </p>
          ) : null}
          <ul>
            {[...hosts]
              .sort((a, b) => (b.tokens ?? 0) - (a.tokens ?? 0))
              .map(({ host_id: id, tokens, share_pct: percent }) => {
                return (
                  <li key={id}>
                    <Link
                      className="usage-row"
                      to={boardPath(
                        analysisLink(search, {
                          ...drill,
                          account: account === undefined ? [] : [account],
                          host: [id],
                        }),
                      )}
                    >
                      <UsageName className="flex-1">
                        {hostNames.get(id) ?? (id || t("overviewUnknown"))}
                      </UsageName>
                      {tokens != null ? (
                        <span className="tabular-nums">
                          {formatCount(tokens)} {t("overviewTokens")}
                        </span>
                      ) : null}
                      {percent != null ? (
                        <>
                          <span className="w-20 shrink-0" aria-hidden="true">
                            <span
                              className="usage-overview-share"
                              style={{ width: `${percent}%` }}
                            />
                          </span>
                          <span className="tabular-nums">{formatPercentReading(percent)}%</span>
                        </>
                      ) : null}
                    </Link>
                  </li>
                );
              })}
          </ul>
        </>
      ) : (
        <p className="usage-caption">{t("overviewNoHosts")}</p>
      )}
    </section>
  );
}

const classLabels = {
  input: "overviewClassInput",
  cache_read: "overviewClassCacheRead",
  cache_write: "overviewClassCacheWrite",
  output: "overviewClassOutput",
} as const;
const classColors = {
  input: "var(--usage-series)",
  cache_read: "var(--success)",
  cache_write: "var(--warning)",
  output: "var(--chart-4)",
};

function UsageCostComposition({
  accountIds,
  range,
  models,
}: {
  accountIds: string[];
  range: Exclude<OverviewRange, "period">;
  models: UsageModelActivity[];
}) {
  const [tab, setTab] = useState<"class" | "model">("class");
  const params = usageRangeQuery({ key: range });
  params.set("group", "account");
  for (const id of [...accountIds].sort()) params.append("account", id);
  const query = useQuery({
    queryKey: ["usageBoard", "overviewClasses", params.toString()],
    queryFn: () => usageJson<UsageAnalysisV2>(`analysis?${params}`),
    enabled: tab === "class",
    staleTime: USAGE_BOARD_POLL_MS,
    retry: false,
  });
  return (
    <div className="space-y-2 pb-2">
      <div
        className="usage-overview-units flex text-xs"
        role="group"
        aria-label={t("overviewComposition")}
      >
        <button type="button" aria-pressed={tab === "class"} onClick={() => setTab("class")}>
          {t("overviewByClass")}
        </button>
        <button type="button" aria-pressed={tab === "model"} onClick={() => setTab("model")}>
          {t("overviewByModel")}
        </button>
      </div>
      <p className="usage-caption">
        {t("overviewCompositionRange", { range: t(overviewRanges[range]) })}
      </p>
      {tab === "model" ? (
        <OverviewModels models={models} />
      ) : query.error ? (
        <p role="alert" className="usage-caption text-destructive">
          {t("overviewReadError")}
        </p>
      ) : query.isPending ? (
        <p className="usage-caption">{t("overviewReading")}</p>
      ) : query.data.classes ? (
        <UsageClassComposition classes={query.data.classes} complete={query.data.complete} />
      ) : (
        <p className="usage-caption">{t("overviewUnknown")}</p>
      )}
    </div>
  );
}

export function UsageClassComposition({
  classes,
  complete,
}: {
  classes: AnalysisClasses;
  complete: boolean;
}) {
  const rows = classes.items.map((item) => ({
    label: t(classLabels[item.kind]),
    color: classColors[item.kind],
    tokens: item.priced_tokens ?? 0,
    low: Number(item.cost_low_usd),
    high: Number(item.cost_high_usd) as number | null,
  }));
  const unknown = {
    label: t("overviewClassUnknown"),
    color: "var(--usage-ink-3)",
    tokens: classes.unknown_tokens ?? 0,
    low: Number(classes.unsplit_cost.low),
    high: classes.unknown_cost_high_usd == null ? null : Number(classes.unknown_cost_high_usd),
  };
  if (unknown.tokens || unknown.low || unknown.high) rows.push(unknown);
  const weights = rows.map((row) => row.high ?? row.low);
  const total = weights.reduce((sum, value) => sum + value, 0);
  return (
    <>
      <p className="usage-caption">{t("overviewClassBasis")}</p>
      {!complete ? <p className="usage-caption">{t("overviewIncomplete")}</p> : null}
      {total > 0 || rows.some((row) => row.tokens > 0) ? (
        <div className="usage-overview-stack" aria-hidden="true">
          {rows.map((row, index) => (
            <span
              key={row.label}
              data-usage-class={row.label}
              style={{
                background: row.color,
                flexGrow: total > 0 ? weights[index] : row.tokens,
                flexBasis: 0,
                minWidth: row.tokens > 0 || weights[index] > 0 ? 3 : 0,
              }}
            />
          ))}
        </div>
      ) : null}
      <ul>
        {rows.map((row) => (
          <li className="usage-row" key={row.label}>
            <span
              className="size-2 shrink-0 rounded-sm"
              style={{ background: row.color }}
              aria-hidden="true"
            />
            <span className="flex-1">{row.label}</span>
            <span>{formatOverviewTokens(row.tokens)} Token</span>
            <span className="tabular-nums">
              {row.high === null
                ? row.low
                  ? `≥${formatMoney(row.low)}`
                  : "—"
                : row.low === row.high
                  ? formatMoney(row.low)
                  : `${formatMoney(row.low)}–${formatMoney(row.high)}`}
            </span>
          </li>
        ))}
      </ul>
    </>
  );
}

function OverviewModels({ models }: { models: UsageModelActivity[] }) {
  if (!models.length) return <p className="usage-caption">{t("overviewNoUsage")}</p>;
  return (
    <ul>
      {[...models]
        .sort((a, b) => (b.cost_usd ?? 0) - (a.cost_usd ?? 0))
        .map((totals) => {
          const { model: name, cost_share_pct: percent } = totals;
          return (
            <li className="usage-row" key={name}>
              <UsageName className="flex-1">{name}</UsageName>
              {percent != null ? (
                <span className="w-14 shrink-0" aria-label={`${formatPercentReading(percent)}%`}>
                  <span className="usage-overview-share" style={{ width: `${percent}%` }} />
                </span>
              ) : null}
              <span>
                {totals.per_million === null ? "—" : `${formatMoney(totals.per_million)}/M`}
              </span>
              <span>{usageFigure(totals, false)}</span>
            </li>
          );
        })}
    </ul>
  );
}
