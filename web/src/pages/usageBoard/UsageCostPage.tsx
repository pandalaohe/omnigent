import { Suspense, lazy, useEffect } from "react";
import { Link, useLocation, useSearchParams } from "@/lib/routing";
import { boardExitProps, useBoardPath } from "@/lib/boardFrame";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { useUsageOverview } from "./usageBoardData";
import { AnalysisFilterMismatch, useUsageAnalysisV2 } from "./usageAnalysisData";
import { AnalysisSectionState } from "./UsageAnalysisPanel";
import { UsageAnalysisRail } from "./UsageAnalysisRail";
import { t } from "./usageText";
import {
  analysisDimensions,
  filterFromQuery,
  toQuery,
  toggleAnalysisValue,
  type FilterDimension,
  type PageFilter,
} from "./usageAnalysisFilters";
import "./usageAnalysis.css";

const UsageAnalysisResults = lazy(() =>
  import("./UsageAnalysisResults").then((m) => ({ default: m.UsageAnalysisResults })),
);

export function UsageCostPage() {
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
  const overview = useUsageOverview(true, false);
  const overviewAccounts = overview.data?.accounts ?? [];
  const accountKeys = overviewAccounts.map(({ id }) => id);
  const accounts = new Map(overviewAccounts.map(({ id, display_name }) => [id, display_name]));
  const reading = useUsageAnalysisV2(filter, { keepResults: true });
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
        showSections={!!data}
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
        {data ? (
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
            />
          </Suspense>
        ) : null}
      </AnalysisSectionState>
    </UsageBoardFrame>
  );
}
