import { usageAccountDetailPath, useBoardPath } from "@/lib/boardFrame";
import { useState } from "react";
import { Input } from "@/components/ui/input";
import { Link, useLocation, useSearchParams } from "@/lib/routing";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { UsageRangeControl } from "./UsageRangeControl";
import { useUsageOverview } from "./usageBoardData";
import { useUsageIssues } from "./usageActivityData";
import { formatFullDate } from "./usageBoardFormat";
import { t } from "./usageText";
import { UsageName } from "./UsageName";

function sourceLabel(kind: string): string {
  switch (kind) {
    case "rejected":
      return t("sourceRejected");
    case "read_failed":
      return t("sourceReadFailed");
    case "silent":
      return t("sourceSilent");
    default:
      return kind;
  }
}

export function UsageIssuesPage({ accountId }: { accountId?: string } = {}) {
  const boardPath = useBoardPath();

  const { state } = useLocation();
  const [params] = useSearchParams();
  const focus = params.get("focus");
  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(true);
  const query = useUsageIssues(accountId);
  const [search, setSearch] = useState("");
  const names = new Map(
    overview.data?.accounts.map((account) => [account.id, account.display_name]),
  );
  const visible = (id: string) => (accountId ? id === accountId : !board.hidden.includes(id));
  const failures = query.data?.failures.filter((item) => visible(item.account)) ?? [];
  const unpriced = query.data?.unpriced_models.filter((item) => visible(item.account)) ?? [];
  const reports = query.data?.source_reports.filter((item) => visible(item.account)) ?? [];
  const matches = (value: string) => value.toLowerCase().includes(search.trim().toLowerCase());
  const shownFailures = failures.filter((item) =>
    matches(
      `${item.account} ${names.get(item.account) ?? ""} ${Object.keys(item.reasons).join(" ")}`,
    ),
  );
  const shownUnpriced = unpriced.filter((item) =>
    matches(`${item.account} ${names.get(item.account) ?? ""} ${item.model}`),
  );
  const shownReports = reports.filter((item) =>
    matches(
      `${item.account} ${names.get(item.account) ?? ""} ${item.kind} ${sourceLabel(item.kind)}`,
    ),
  );
  const priceSources = accountId ? [] : (query.data?.price_source ?? []);
  const shownPrices = priceSources.filter((item) => matches(item.error));
  const title = accountId
    ? t("accountIssuesTitle", { name: names.get(accountId) ?? t("accountLabel") })
    : t("issuesTitle");
  function accountLink(id: string) {
    return (
      <Link
        className="block min-w-0 max-w-full font-medium underline underline-offset-2"
        to={boardPath(usageAccountDetailPath(id, id === accountId ? focus : null))}
        replace={accountId !== undefined}
        state={accountId ? state : undefined}
      >
        <UsageName>{names.get(id) ?? id}</UsageName>
      </Link>
    );
  }
  const content =
    query.data && !query.error ? (
      <div className="min-w-0 space-y-3">
        <Input
          aria-label={t("searchIssues")}
          placeholder={t("searchIssues")}
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        <div className="grid min-w-0 gap-3 lg:grid-cols-3">
          <section
            className="min-w-0 rounded-[11px] border border-border bg-card p-3.5"
            aria-label={t("failuresLabel")}
          >
            <h2 className="mb-2 text-sm font-semibold">{t("failuresLabel")}</h2>
            <p className="text-xs text-muted-foreground">
              {t("showingCountOf", { shown: shownFailures.length, total: failures.length })}
            </p>
            <div className="max-h-96 overflow-auto">
              {!failures.length ? (
                <p className="text-xs text-muted-foreground">{t("noReportedFailures")}</p>
              ) : (
                shownFailures.map((item) => (
                  <div key={item.account} className="mb-3 text-xs last:mb-0">
                    {accountLink(item.account)}
                    <p className="my-1 tabular-nums">
                      {t("requestsFraction", {
                        failed: item.failed ?? 0,
                        requests: item.requests ?? 0,
                        pct: (item.failure_pct ?? 0).toFixed(1),
                      })}
                    </p>
                    <dl className="text-muted-foreground">
                      {Object.entries(item.reasons).map(([reason, count]) => (
                        <div key={reason} className="flex gap-3">
                          <dt className="min-w-0 flex-1">
                            <UsageName>{reason}</UsageName>
                          </dt>
                          <dd>{count}</dd>
                        </div>
                      ))}
                    </dl>
                  </div>
                ))
              )}
            </div>
          </section>
          <section
            className="min-w-0 rounded-[11px] border border-border bg-card p-3.5"
            aria-label={t("unpricedModels")}
          >
            <h2 className="mb-2 text-sm font-semibold">{t("unpricedModels")}</h2>
            <p className="text-xs text-muted-foreground">
              {t("showingCountOf", { shown: shownUnpriced.length, total: unpriced.length })}
            </p>
            <div className="max-h-96 overflow-auto">
              {!unpriced.length ? (
                <p className="text-xs text-muted-foreground">{t("noUnpricedUsage")}</p>
              ) : (
                shownUnpriced.map((item) => (
                  <div key={`${item.account}:${item.model}`} className="mb-3 text-xs last:mb-0">
                    {accountLink(item.account)}
                    <UsageName className="my-1 text-muted-foreground">
                      {item.model || t("unknownModelLabel")}
                    </UsageName>
                    <p>{t("unpricedRowsCount", { count: item.unpriced })}</p>
                  </div>
                ))
              )}
            </div>
          </section>
          <section
            className="min-w-0 rounded-[11px] border border-border bg-card p-3.5"
            aria-label={t("sourceReports")}
          >
            <h2 className="mb-2 text-sm font-semibold">{t("sourceReports")}</h2>
            <p className="text-xs text-muted-foreground">
              {t("showingCountOf", {
                shown: shownReports.length + shownPrices.length,
                total: reports.length + priceSources.length,
              })}
            </p>
            <div className="max-h-96 overflow-auto">
              {!reports.length ? (
                <p className="text-xs text-muted-foreground">{t("noSourceIssues")}</p>
              ) : (
                shownReports.map((item) => (
                  <div
                    key={`${item.account}:${item.at}:${item.kind}`}
                    className="mb-3 text-xs last:mb-0"
                  >
                    {accountLink(item.account)}
                    <UsageName className="my-1">{sourceLabel(item.kind)}</UsageName>
                    <p className="text-muted-foreground">{formatFullDate(item.at)}</p>
                  </div>
                ))
              )}
              {shownPrices.map((item) => (
                <div key={`price:${item.at}:${item.error}`} className="mt-3 text-xs">
                  <p className="font-medium">{t("priceSourceTitle")}</p>
                  <p className="my-1">{item.error}</p>
                  <p className="text-muted-foreground">{formatFullDate(item.at)}</p>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    ) : null;
  if (accountId) {
    return (
      <section aria-label={title}>
        <h3 className="mb-2 text-sm font-semibold">{title}</h3>
        <UsageRangeControl />
        {query.isPending || query.error ? (
          <p className="usage-caption" role={query.error ? "alert" : "status"}>
            {query.error ? query.error.message : t("readingUsage")}
          </p>
        ) : (
          content
        )}
      </section>
    );
  }
  return (
    <UsageBoardFrame
      title={title}
      back={{ to: "/usage/board/analysis", label: t("backToAnalysis") }}
      loading={query.isPending}
      error={query.error}
      actions={<UsageRangeControl />}
    >
      {content}
    </UsageBoardFrame>
  );
}
