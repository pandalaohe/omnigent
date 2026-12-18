import {
  type AnalysisAmounts,
  type AnalysisCounts,
  type UsageAnalysisV2,
  type AnalysisDisplayMetrics,
  type AnalysisPresentation,
  type AnalysisProjection,
  analysisValueText,
} from "./usageAnalysisData";
import { AnalysisPanel, AnalysisSection, AnalysisUnknown } from "./UsageAnalysisPanel";
import { UsageTip } from "./UsageTip";
import { AnalysisTrend, compareAnalysisDecimals } from "./UsageAnalysisDetails";
import { UsageName } from "./UsageName";
import { moneyText } from "./UsageAccountMoney";
import { formatOverviewTokens, formatRingPercent } from "./usageBoardFormat";
import { t, usageLocaleCode } from "./usageText";
import { useState, type CSSProperties } from "react";
import type { FilterDimension, PageFilter } from "./usageAnalysisFilters";
import { getAnalysisSections } from "./UsageAnalysisRail";

interface Item {
  key: string;
  name: string;
  metrics?: AnalysisDisplayMetrics;
  trend?: AnalysisPresentation["items"][number]["trend"];
  projection?: AnalysisProjection;
}
type SortKey = "api" | "paid" | "tokens" | "payback" | "failure";
const number = (value: number | null) =>
  value === null
    ? t("overviewUnknown")
    : new Intl.NumberFormat(usageLocaleCode(), {
        notation: "compact",
        maximumFractionDigits: 2,
      }).format(value);
const percent = (value: number | null) =>
  value === null ? t("overviewUnknown") : `${formatRingPercent(value)}%`;
const colors = [
  "var(--usage-series-1)",
  "var(--usage-series-2)",
  "var(--usage-series-3)",
  "var(--usage-series-4)",
  "var(--usage-series-5)",
];
export function UsageAnalysisTable({
  items,
  sort,
  onSort,
}: {
  items: Item[];
  sort: { key: SortKey; direction: number };
  onSort: (key: SortKey) => void;
}) {
  const data = [...items];
  const showMoney = items.some((item) => item.projection?.show_money !== false);
  const showPayback = items.some((item) => item.projection?.show_payback !== false);
  const paymentLabel = showPayback ? "Paid / spend" : "Spend";
  const columns = {
    "--ua-metric-columns": 2 + (showMoney ? 2 : 0) + (showPayback ? 1 : 0),
  } as CSSProperties;
  data.sort((a, b) => {
    if (sort.key === "paid" || sort.key === "payback") {
      const av = a.projection?.[sort.key]?.low,
        bv = b.projection?.[sort.key]?.low;
      return av == null
        ? bv == null
          ? 0
          : 1
        : bv == null
          ? -1
          : compareAnalysisDecimals(av, bv) * sort.direction;
    }
    const metric = sort.key === "tokens" ? "tokens" : sort.key === "failure" ? "failure_pct" : null;
    const av = metric ? (a.metrics?.[metric] ?? null) : null;
    const bv = metric ? (b.metrics?.[metric] ?? null) : null;
    return av === null ? (bv === null ? 0 : 1) : bv === null ? -1 : (av - bv) * sort.direction;
  });
  return (
    <AnalysisPanel title={t("eachItem")} caption={t("itemsCount", { count: items.length })}>
      <div className="ua-table" role="table" aria-label={t("eachItem")} style={columns}>
        <div className="ua-table-head" role="row">
          <span role="columnheader">{t("itemLabel")}</span>
          <span role="columnheader">{t("trendLabel")}</span>
          {(
            [
              ["api", t("atApiPrice")],
              ["paid", paymentLabel],
              ["tokens", t("overviewTokens")],
              ["payback", t("paybackLabel")],
              ["failure", t("failureRate")],
            ] as const
          )
            .filter(
              ([key]) =>
                (showMoney || !["api", "paid"].includes(key)) && (showPayback || key !== "payback"),
            )
            .map(([key, label]) => (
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
        {data.map((item) => (
          <div role="row" className="ua-table-row" key={item.key} data-item={item.key}>
            <span role="cell" className="ua-name">
              <UsageName>{item.name}</UsageName>
            </span>
            <span role="cell">
              <AnalysisTrend points={item.trend} />
            </span>
            {[
              [
                t("atApiPrice"),
                item.projection?.show_money === false ? "—" : moneyText(item.projection?.api_value),
              ],
              [
                paymentLabel,
                item.projection?.show_money === false
                  ? "—"
                  : `${item.projection?.spend_estimated ? t("estimatedPrefix") : ""}${moneyText(
                      item.projection?.show_payback === false
                        ? item.projection?.spend
                        : item.projection?.paid,
                    )}`,
              ],
              [t("overviewTokens"), number(item.metrics?.tokens ?? null)],
              [
                t("paybackLabel"),
                item.projection?.show_payback === false
                  ? "—"
                  : analysisValueText(item.projection?.payback, "ratio"),
              ],
              [t("failureRate"), percent(item.metrics?.failure_pct ?? null)],
            ]
              .filter(
                ([label]) =>
                  (showMoney || ![t("atApiPrice"), paymentLabel].includes(label)) &&
                  (showPayback || label !== t("paybackLabel")),
              )
              .map(([label, value]) => (
                <span
                  key={label}
                  role="cell"
                  data-label={label}
                  data-unknown={value === t("overviewUnknown") || undefined}
                >
                  {value}
                </span>
              ))}
          </div>
        ))}
      </div>
    </AnalysisPanel>
  );
}
export function UsageAnalysisShares({
  total,
  groups,
}: {
  total?: AnalysisDisplayMetrics;
  groups?: AnalysisPresentation["model_groups"];
}) {
  const shares = groups ?? [];
  return (
    <AnalysisPanel title={t("tokenAndCostShares")} caption={t("selectedModelsCaption")}>
      {!total?.tokens_complete || !total.tokens ? (
        <AnalysisUnknown reason={t("noCompleteTokenPopulation")} />
      ) : (
        <>
          <div className="ua-share-row">
            <span>{t("overviewTokens")}</span>
            <div className="ua-stack">
              {shares.map(({ name: model, metrics: { tokens, token_share_pct: share } }, index) =>
                !tokens || share === null ? null : (
                  <span key={model} style={{ flex: `${tokens} 0 0`, minWidth: 0 }}>
                    <UsageTip
                      key={model}
                      className="ua-share-piece"
                      model={{
                        title: model,
                        rows: [{ label: t("overviewTokens"), value: percent(share) }],
                      }}
                      tapOpens
                    >
                      <button
                        type="button"
                        aria-label={t("tokenSharePieceAria", {
                          model,
                          pct: percent(share),
                        })}
                        style={{ width: "100%", background: colors[index % colors.length] }}
                      />
                    </UsageTip>
                  </span>
                ),
              )}
            </div>
          </div>
          <div className="ua-share-row">
            <span>{t("overviewCost")}</span>
            <small>{`${t("notAvailableYet")} · ${t("priceEvidenceLower")}`}</small>
          </div>
          <div className="ua-share-legend">
            {shares.map(({ name: model, metrics }, index) => (
              <span key={model}>
                <i style={{ background: colors[index % colors.length] }} />
                <UsageName className="flex-1">{model || t("unknownModelLabel")}</UsageName>
                <b>{percent(metrics.token_share_pct)} / —</b>
              </span>
            ))}
          </div>
        </>
      )}
    </AnalysisPanel>
  );
}
export function UsageAnalysisFailures({ items }: { items: Item[] }) {
  const measured = items.flatMap((item) =>
    item.metrics?.failure_pct == null
      ? []
      : [{ ...item, ...item.metrics, failure: item.metrics.failure_pct }],
  );
  const known = [...measured].sort((a, b) => b.failure - a.failure).slice(0, 5);
  const max = Math.max(1, ...known.map((item) => item.failure));
  return (
    <AnalysisPanel
      title={t("failureRate")}
      caption={t("measuredItemsRatio", {
        measured: measured.length,
        total: items.length,
      })}
    >
      {known.length ? (
        <div className="ua-bars" data-kind="failure">
          {known.map((item) => (
            <UsageTip
              key={item.key}
              model={{
                title: item.name,
                rows: [
                  { label: t("requestsLabel"), value: String(item.requests) },
                  { label: t("failedLabel"), value: String(item.failed) },
                  { label: t("failureRate"), value: percent(item.failure) },
                ],
              }}
              tapOpens
            >
              <button
                type="button"
                className="ua-bar"
                aria-label={t("failureRatePieceAria", {
                  name: item.name,
                  pct: percent(item.failure),
                })}
              >
                <UsageName>{item.name}</UsageName>
                <span className="ua-track">
                  <i style={{ width: `${(item.failure / max) * 100}%` }} />
                </span>
                <b>{percent(item.failure)}</b>
              </button>
            </UsageTip>
          ))}
        </div>
      ) : (
        <AnalysisUnknown reason={t("noCompleteReqFailCounts")} />
      )}
    </AnalysisPanel>
  );
}

export const paymentRestricted = (filter: PageFilter) =>
  !!(filter.host.length || filter.agent.length || filter.model.length || filter.slot);
export const v2Tokens = (tokens: number | null | undefined) =>
  tokens == null ? t("overviewUnknown") : formatOverviewTokens(tokens);
export const v2Requests = (requests: number | null | undefined) =>
  requests == null ? t("overviewUnknown") : requests.toLocaleString();
export const v2Failure = (counts: Partial<AnalysisCounts>) => counts.failure_pct ?? null;
type V2Row = UsageAnalysisV2["groups"][number];

function amountSort(value: AnalysisAmounts["paid"] | undefined) {
  return value?.low ?? null;
}

export function AnalysisV2Items({
  data,
  filter,
  label,
  toggle,
  sort: controlledSort,
  onSortChange,
}: {
  data: UsageAnalysisV2;
  filter: PageFilter;
  label: (dimension: FilterDimension, value: string) => string;
  toggle: (dimension: FilterDimension, value: string) => void;
  sort?: { key: number; direction: 1 | -1 };
  onSortChange?: (next: { key: number; direction: 1 | -1 }) => void;
}) {
  const [localSort, setLocalSort] = useState<{ key: number; direction: 1 | -1 }>({
    key: 0,
    direction: -1,
  });
  const sort = controlledSort ?? localSort;
  const setSort = onSortChange ?? setLocalSort;
  const restricted = paymentRestricted(filter) || filter.group !== "account";
  const metrics = [
    {
      title: t("atApiPrice"),
      display: (row: V2Row) => analysisValueText(row.api_value),
      value: (row: V2Row) => amountSort(row.api_value),
    },
    {
      title: t("paidLabel"),
      display: (row: V2Row) => (restricted ? t("paymentUnknown") : analysisValueText(row.paid)),
      value: (row: V2Row) => (restricted ? null : amountSort(row.paid)),
    },
    {
      title: t("overviewTokens"),
      display: (row: V2Row) => v2Tokens(row.tokens),
      value: (row: V2Row) => row.tokens ?? null,
    },
    {
      title: t("requestsLabel"),
      display: (row: V2Row) => v2Requests(row.requests),
      value: (row: V2Row) => row.requests ?? null,
    },
    {
      title: t("paybackLabel"),
      display: (row: V2Row) =>
        restricted ? t("paymentUnknown") : analysisValueText(row.payback, "ratio"),
      value: (row: V2Row) => (restricted ? null : amountSort(row.payback)),
    },
    { title: t("failureRate"), display: (row: V2Row) => percent(v2Failure(row)), value: v2Failure },
  ];
  const ordered = [...data.groups].sort((a, b) => {
    if (a.remainder !== b.remainder && (a.remainder || b.remainder)) return a.remainder ? 1 : -1;
    const left = metrics[sort.key].value(a);
    const right = metrics[sort.key].value(b);
    if (left === null) return right === null ? 0 : 1;
    if (right === null) return -1;
    return (
      sort.direction *
      (typeof left === "string" && typeof right === "string"
        ? compareAnalysisDecimals(left, right)
        : Number(left) - Number(right))
    );
  });
  const active = filter[filter.group];
  const sections = getAnalysisSections();
  return (
    <AnalysisSection id="items" title={sections.items}>
      {restricted ? <p className="usage-caption">{t("paymentRestriction")}</p> : null}
      {ordered.length ? (
        <div className="ua-v2-table-scroll">
          <table className="ua-v2-table" aria-label={sections.items}>
            <thead>
              <tr>
                <th scope="col">{t("itemLabel")}</th>
                <th scope="col">{t("trendLabel")}</th>
                {metrics.map(({ title }, index) => (
                  <th
                    scope="col"
                    key={title}
                    aria-sort={
                      sort.key === index
                        ? sort.direction === 1
                          ? "ascending"
                          : "descending"
                        : undefined
                    }
                  >
                    <button
                      type="button"
                      onClick={() =>
                        setSort({
                          key: index,
                          direction: sort.key === index && sort.direction === -1 ? 1 : -1,
                        })
                      }
                    >
                      {title}
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {ordered.map((row) => {
                const key = typeof row.key === "string" ? row.key : null;
                const selected = key !== null && active.includes(key);
                const name = key === null ? t("otherItems") : label(filter.group, key);
                return (
                  <tr
                    key={key === null ? "remainder" : `item:${key}`}
                    data-selected={selected || undefined}
                    data-dimmed={(active.length > 0 && !selected) || undefined}
                  >
                    <th scope="row">
                      {key === null ? (
                        name
                      ) : (
                        <button
                          type="button"
                          aria-pressed={selected}
                          disabled={active.length >= 64 && !selected}
                          onClick={() => toggle(filter.group, key)}
                        >
                          <UsageName>{name}</UsageName>
                        </button>
                      )}
                    </th>
                    <td>
                      <V2Trend trend={row.trend} />
                    </td>
                    {metrics.map(({ title, display }) => (
                      <td key={title}>{display(row)}</td>
                    ))}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="usage-caption">{t("noItemsInRange")}</p>
      )}
    </AnalysisSection>
  );
}

function V2Trend({ trend }: { trend: V2Row["trend"] }) {
  if (!trend?.length || trend.some((point) => point.tokens === null)) return <span>—</span>;
  const values = trend.map((point) => point.tokens ?? 0);
  const max = Math.max(1, ...values);
  return (
    <svg className="ua-spark" viewBox="0 0 75 20" role="img" aria-label={t("tokenTrendAria")}>
      <path
        d={values
          .flatMap((value, index) => {
            const y = 19 - (value / max) * 17;
            return values.length === 1
              ? [`M0,${y} L75,${y}`]
              : [`${index ? "L" : "M"}${(index * 75) / (values.length - 1)},${y}`];
          })
          .join(" ")}
      />
    </svg>
  );
}

export function AnalysisV2Shares({ data }: { data: UsageAnalysisV2 }) {
  const shares = (data.model_shares ?? []).map((amounts, index) => ({
    ...amounts,
    tokens: amounts.metrics ? amounts.metrics.token_share_pct : amounts.tokens,
    name: amounts.name ?? t("unlistedModels"),
    color: colors[index % colors.length],
  }));
  const sections = getAnalysisSections();
  return (
    <AnalysisSection id="shares" title={sections.shares} folded>
      {shares.length ? (
        <>
          {(
            [
              { key: "tokens", title: t("overviewTokens") },
              { key: "cost", title: t("costAtApiPrice") },
            ] as const
          ).map(({ key, title }) => (
            <div className="ua-share-row" key={key}>
              <span>{title}</span>
              {shares.every((item) => item[key] !== null) ? (
                <div className="ua-stack">
                  {shares.map((item) =>
                    item[key] ? (
                      <span key={item.name} style={{ width: `${item[key]}%` }}>
                        <UsageTip
                          model={{
                            title: item.name,
                            rows: [{ label: title, value: percent(item[key]) }],
                          }}
                          tapOpens
                        >
                          <button
                            type="button"
                            aria-label={`${item.name} ${title} share ${percent(item[key])}`}
                            style={{ width: "100%", background: item.color }}
                          />
                        </UsageTip>
                      </span>
                    ) : null,
                  )}
                </div>
              ) : (
                <small>{t("unknownPartRange")}</small>
              )}
            </div>
          ))}
          <div className="ua-share-legend">
            {shares.map((item) => (
              <span key={item.name}>
                <i style={{ background: item.color }} />
                <UsageName className="flex-1">{item.name}</UsageName>
                <b>
                  {percent(item.tokens)} / {percent(item.cost)}
                </b>
              </span>
            ))}
          </div>
        </>
      ) : (
        <AnalysisUnknown reason={t("noMatchingModels")} />
      )}
    </AnalysisSection>
  );
}
