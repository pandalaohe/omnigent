import { Suspense, lazy, useEffect, useState } from "react";
import { Link, useLocation, useSearchParams } from "@/lib/routing";
import { boardExitProps, useBoardPath } from "@/lib/boardFrame";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { useUsageOverview } from "./usageBoardData";
import { AnalysisFilterMismatch, analysisValueText, useUsageAnalysisV2 } from "./usageAnalysisData";
import { useUsageBoardSpend } from "./UsagePoolSpend";
import { V2Records } from "./UsageAnalysisRecords";
import { AnalysisSectionState } from "./UsageAnalysisPanel";
import { UsageAnalysisRail } from "./UsageAnalysisRail";
import { t } from "./usageText";
import {
  analysisDimensions,
  filterFromQuery,
  toQuery,
  toggleAnalysisValue,
  type AnalysisRange,
  type FilterDimension,
  type PageFilter,
} from "./usageAnalysisFilters";
import "./usageAnalysis.css";

const UsageAnalysisResults = lazy(() =>
  import("./UsageAnalysisResults").then((m) => ({ default: m.UsageAnalysisResults })),
);

export function UsageCostPage({ requestsOnly = false }: { requestsOnly?: boolean }) {
  const boardPath = useBoardPath();

  const [search, setSearch] = useSearchParams();
  const location = useLocation();
  const raw = location.search.slice(1);
  const filter = filterFromQuery(search);
  const canonical = toQuery(filter, search).toString();
  // A legacy bookmark retains its complete query until the user changes a filter.
  const keepLegacyQuery = location.state?.keepLegacyQuery === true;
  useEffect(() => {
    if (!keepLegacyQuery && raw !== canonical) {
      setSearch(canonical, { replace: true });
    }
  }, [canonical, keepLegacyQuery, raw, setSearch]);
  const [sort, setSort] = useState<{ key: number; direction: 1 | -1 }>({ key: 0, direction: -1 });
  const overview = useUsageOverview(true, false);
  const overviewAccounts = overview.data?.accounts ?? [];
  const accountKeys = overviewAccounts.map(({ id }) => id);
  const hasSubFilters =
    analysisDimensions.some((key) => filter[key].length > 0) || !!filter.day || !!filter.slot;
  const boardSpend = useUsageBoardSpend(
    accountKeys,
    undefined,
    !hasSubFilters && accountKeys.length > 0,
    false,
  );
  const rangePreviews: Partial<Record<AnalysisRange, string>> = {};
  if (!hasSubFilters && accountKeys.length > 0) {
    for (const key of ["today", "h24", "d7", "d30"] as const) {
      const entry = boardSpend.data?.[key];
      if (entry && entry.state !== "unknown") {
        rangePreviews[key] = analysisValueText(entry);
      }
    }
  }
  const accounts = new Map(overviewAccounts.map(({ id, display_name }) => [id, display_name]));
  const reading = useUsageAnalysisV2(filter, {
    previous: !requestsOnly,
    keepResults: !requestsOnly,
  });
  const outdated = reading.error instanceof AnalysisFilterMismatch;
  const data = outdated ? undefined : reading.data;
  const updating = !!data && reading.isPlaceholderData;
  const resultGroup =
    analysisDimensions.find((group) => group === data?.filter.group) ?? filter.group;
  const groupFilter = { ...filter, group: resultGroup };
  const hosts = new Map(
    overviewAccounts.flatMap((account) =>
      (account.hosts ?? []).map((host) => [host.host_id, host] as const),
    ),
  );
  function name(dimension: FilterDimension, key: string) {
    if (dimension === "account") return accounts.get(key) ?? (key || t("noAccountLabel"));
    if (dimension === "host") return hosts.get(key)?.name ?? (key || t("noHostLabel"));
    return key || (dimension === "agent" ? t("untaggedAgent") : t("noModelLabel"));
  }
  function change(next: PageFilter) {
    const query = toQuery(next, search).toString();
    if (query !== raw) setSearch(query, { preventScrollReset: true });
  }
  function toggle(dimension: FilterDimension, value: string) {
    change(toggleAnalysisValue(filter, dimension, value));
  }

  return (
    <UsageBoardFrame
      title={t("boardTitle")}
      generatedAt={data?.generated_at}
      actions={
        <details>
          <summary>{t("analysisTools")}</summary>
          <div className="flex flex-wrap gap-3">
            <Link to={boardPath("/usage/board/issues")}>{t("issuesTitle")}</Link>
            <Link to="/usage" {...boardExitProps()}>
              {t("sessionsLabel")}
            </Link>
          </div>
        </details>
      }
    >
      <UsageAnalysisRail
        filter={filter}
        facets={data?.facets}
        accounts={accountKeys}
        label={name}
        onChange={change}
        showSections={!!data && !requestsOnly}
        rangePreviews={rangePreviews}
        sort={sort}
        onSortChange={setSort}
      />
      {outdated ? (
        <p className="ua-v2-status" role="alert">
          {t("analysisFilterUnsupported")}
        </p>
      ) : null}
      {reading.error && !outdated ? (
        <p className="ua-v2-status" role="alert">
          {t("readErrorTitle")}. {reading.error.message}
        </p>
      ) : null}
      {reading.isPending ? (
        <p className="ua-v2-status" role="status">
          {t("readingUsage")}
        </p>
      ) : null}
      {updating ? (
        <p className="sr-only" role="status">
          {t("updatingUsage")}
        </p>
      ) : null}
      <AnalysisSectionState>
        {data && requestsOnly ? (
          data.requests_configured === false ? (
            <p className="ua-v2-status" role="status">
              {t("requestsSourceUnavailable")}
            </p>
          ) : (
            <>
              {!data.complete ? (
                <p className="ua-v2-status" role="status">
                  {t("overviewIncomplete")}
                </p>
              ) : null}
              <V2Records
                data={data}
                filter={filter}
                label={name}
                onSelectDay={(day) => change({ ...filter, day })}
              />
            </>
          )
        ) : data ? (
          <Suspense
            fallback={
              <p className="ua-v2-status" role="status">
                {t("readingUsage")}
              </p>
            }
          >
            <UsageAnalysisResults
              data={data}
              filter={filter}
              groupFilter={groupFilter}
              updating={updating}
              accounts={accounts}
              hosts={hosts}
              label={name}
              change={change}
              toggle={toggle}
              sort={sort}
              onSortChange={setSort}
            />
          </Suspense>
        ) : null}
      </AnalysisSectionState>
    </UsageBoardFrame>
  );
}
