import { CalendarIcon, ChevronDownIcon, XIcon } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import type { UsageAnalysisV2 } from "./usageAnalysisData";
import {
  analysisDimensions,
  analysisRanges,
  toggleAnalysisValue,
  type AnalysisRange,
  type FilterDimension,
  type PageFilter,
} from "./usageAnalysisFilters";
import { toDateInput } from "./usageBoardSelect";
import { formatOverviewTokens } from "./usageBoardFormat";
import { UsageName } from "./UsageName";
import { t } from "./usageText";

export function getAnalysisDimensionLabels(): Record<FilterDimension, string> {
  return {
    account: t("dimensionAccount"),
    model: t("dimensionModel"),
    host: t("dimensionHost"),
    agent: t("dimensionAgent"),
  };
}

export function getAnalysisSections() {
  return {
    totals: t("totalsSection"),
    cumulative: t("cumulativeSection"),
    compare: t("compareWithLastPeriod"),
    items: t("eachItem"),
    records: t("usageRecords"),
    hosts: t("overviewHosts"),
    shares: t("tokenAndCostShare"),
    composition: t("compositionLabel"),
    failures: t("failureRate"),
    heat: t("whenUsageIsHighest"),
    payback: t("subscriptionPayback"),
    remaining: t("unusedLastPeriod"),
    savings: t("cacheSavings"),
  };
}

function getRangeLabels(): Record<AnalysisRange, string> {
  return {
    today: t("today"),
    h24: t("hours24"),
    d7: t("overviewWeek"),
    d30: t("overviewMonth"),
    d90: t("days90"),
  };
}

export function UsageAnalysisRail({
  filter,
  facets,
  accounts,
  label,
  onChange,
  showSections,
  rangePreviews,
  sort,
  onSortChange,
}: {
  filter: PageFilter;
  facets?: UsageAnalysisV2["facets"];
  accounts: string[];
  label: (dimension: FilterDimension, key: string) => string;
  onChange: (filter: PageFilter) => void;
  showSections: boolean;
  rangePreviews?: Partial<Record<AnalysisRange, string>>;
  sort: { key: number; direction: 1 | -1 };
  onSortChange: (next: { key: number; direction: 1 | -1 }) => void;
}) {
  const hidden = new Set(useUsageContextPreferences().board.hidden);
  const withDay = (day: string | null): PageFilter => ({
    ...filter,
    day,
    range: !day && filter.range === "custom" && !filter.from ? "d30" : filter.range,
  });
  const clear = () =>
    onChange({
      ...withDay(null),
      account: [],
      model: [],
      host: [],
      agent: [],
      slot: null,
    });
  const hasFilters =
    analysisDimensions.some((key) => filter[key].length) || filter.day || filter.slot;
  const now = new Date();
  const earliest = new Date(now);
  earliest.setDate(earliest.getDate() - 399);
  const dimensionLabels = getAnalysisDimensionLabels();
  const sectionLabels = getAnalysisSections();
  const rangeLabels = getRangeLabels();
  return (
    <div className="ua-rail" aria-label={t("analysisFilters")} role="region">
      <div className="ua-controls">
        <div className="ua-segment" role="group" aria-label={t("timeRange")}>
          {analysisRanges.map((range) => (
            <button
              key={range}
              type="button"
              aria-pressed={filter.range === range && !filter.day}
              onClick={() => onChange({ ...filter, range, day: null, from: null, to: null })}
            >
              <span>{rangeLabels[range]}</span>
              {rangePreviews?.[range] ? (
                <span className="ua-range-fg tabular-nums">{rangePreviews[range]}</span>
              ) : null}
            </button>
          ))}
          {filter.range === "custom" && filter.from ? (
            <span className="px-2 text-xs">
              {filter.from} – {filter.to}
            </span>
          ) : null}
        </div>
        <div className="ua-segment" role="group" aria-label={t("groupBy")}>
          {analysisDimensions.map((group) => (
            <button
              key={group}
              type="button"
              aria-pressed={filter.group === group}
              onClick={() => onChange({ ...filter, group })}
            >
              {dimensionLabels[group]}
            </button>
          ))}
        </div>
        <div className="ua-segment" role="group" aria-label={t("analysisSortLabel")}>
          {(
            [
              [0, t("atApiPrice")],
              [1, t("paidLabel")],
              [2, t("overviewTokens")],
              [3, t("requestsLabel")],
            ] as const
          ).map(([key, caption]) => (
            <button
              key={key}
              type="button"
              aria-pressed={sort.key === key}
              onClick={() =>
                onSortChange({
                  key,
                  direction: sort.key === key && sort.direction === -1 ? 1 : -1,
                })
              }
            >
              {caption}
            </button>
          ))}
        </div>
      </div>
      <div className="ua-filter-controls">
        {(["host", "agent", "model", "account"] as const).map((dimension) => {
          const options = new Map(
            (facets?.[dimension] ?? []).flatMap((item) =>
              typeof item.key === "string" ? [[item.key, item.tokens ?? null] as const] : [],
            ),
          );
          if (dimension === "account") {
            for (const key of hidden) if (!filter.account.includes(key)) options.delete(key);
            for (const key of accounts) {
              if (!hidden.has(key) && !options.has(key)) options.set(key, null);
            }
          }
          for (const key of filter[dimension])
            if (!options.has(key)) options.set(key, facets && dimension !== "account" ? 0 : null);
          return (
            <Popover key={dimension}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  className="ua-filter-control"
                  aria-label={t("filterByDimension", { dimension: dimensionLabels[dimension] })}
                >
                  {dimensionLabels[dimension]} <ChevronDownIcon size={14} aria-hidden="true" />
                </button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                className="ua-filter-options"
                aria-label={t("filterByDimension", { dimension: dimensionLabels[dimension] })}
              >
                {options.size ? (
                  Array.from(options, ([key, tokens]) => (
                    <label key={key} className="ua-filter-option">
                      <input
                        type="checkbox"
                        checked={filter[dimension].includes(key)}
                        disabled={
                          filter[dimension].length === 64 && !filter[dimension].includes(key)
                        }
                        onChange={() => onChange(toggleAnalysisValue(filter, dimension, key))}
                      />
                      <UsageName>{label(dimension, key)}</UsageName>
                      <small>{tokens === null ? "—" : formatOverviewTokens(tokens)}</small>
                    </label>
                  ))
                ) : (
                  <p role="status">{facets ? t("noValuesInRange") : t("readingFilters")}</p>
                )}
              </PopoverContent>
            </Popover>
          );
        })}
        <label className="ua-filter-control">
          <CalendarIcon size={14} aria-hidden="true" /> {t("dateLabel")}
          <input
            aria-label={t("dateLabel")}
            type="date"
            min={toDateInput(earliest.getTime())}
            max={toDateInput(now.getTime())}
            value={filter.day ?? ""}
            onChange={(event) => {
              const day = event.currentTarget.value || null;
              if (!event.currentTarget.validity.valid) return;
              onChange(withDay(day));
            }}
          />
        </label>
      </div>
      {hasFilters ? (
        <div className="ua-picks" aria-label={t("activeFilters")}>
          {analysisDimensions.flatMap((dimension) =>
            filter[dimension].map((key) => (
              <FilterChip
                key={JSON.stringify([dimension, key])}
                text={`${dimensionLabels[dimension]}: ${label(dimension, key)}`}
                absent={
                  dimension !== "account" &&
                  !!facets &&
                  !facets[dimension].some((item) => item.key === key || item.remainder)
                }
                onClick={() => onChange(toggleAnalysisValue(filter, dimension, key))}
              />
            )),
          )}
          {filter.day ? (
            <FilterChip
              text={t("dateFilter", { date: filter.day })}
              onClick={() => onChange(withDay(null))}
            />
          ) : null}
          {filter.slot ? (
            <FilterChip
              text={t("timeSlotFilter", { slot: filter.slot })}
              onClick={() => onChange({ ...filter, slot: null })}
            />
          ) : null}
          <button type="button" onClick={clear}>
            {t("clearFilters")}
          </button>
        </div>
      ) : null}
      {showSections ? (
        <nav className="ua-section-nav" aria-label={t("analysisSections")}>
          {Object.entries(sectionLabels).map(([key, name]) => (
            <button
              key={key}
              type="button"
              onClick={() => {
                const section = document.getElementById(`analysis-${key}`);
                if (section instanceof HTMLDetailsElement) section.open = true;
                if (section) {
                  const rail = document.querySelector(".ua-rail");
                  section.style.scrollMarginTop = `${(rail?.getBoundingClientRect().height ?? 0) + 8}px`;
                  section.scrollIntoView({ block: "start" });
                }
              }}
            >
              {name}
            </button>
          ))}
        </nav>
      ) : null}
    </div>
  );
}

function FilterChip({
  text,
  absent,
  onClick,
}: {
  text: string;
  absent?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="ua-chip"
      aria-label={t("removeFilter", { label: text })}
      onClick={onClick}
    >
      <UsageName>{`${text}${absent ? " · 0" : ""}`}</UsageName>
      <XIcon size={13} aria-hidden="true" />
    </button>
  );
}
