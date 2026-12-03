import { Link, useLocation, useNavigate, useSearchParams } from "@/lib/routing";
import { SettingsIcon } from "lucide-react";
import {
  clearUsagePool,
  usageAccountSubpagePath,
  usageBoardTheme,
  useBoardPath,
} from "@/lib/boardFrame";

import { Button } from "@/components/ui/button";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { UsageAccountPage } from "./UsageAccountPage";
import { UsageDrawer } from "./UsageDrawer";
import {
  overviewRange,
  UsageAccountCost,
  UsageOverviewHosts,
  useOverviewCostReads,
} from "./UsageAccountCost";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { UsageEvents } from "./UsageEvents";
import { UsageName } from "./UsageName";
import { UsagePricingSummary } from "./UsagePricingPanel";
import { UsageRing } from "./UsageRing";
import { useUsageOverview, type UsageAccountView } from "./usageBoardData";
import { formatPercentReading, formatTimeLeft, windowName } from "./usageBoardFormat";
import { boardBands } from "./usageBoardLayout";
import { isStale } from "./usageBoardSelect";
import { t } from "./usageText";

function tightest(account: UsageAccountView) {
  const windows = account.windows.filter((window) => !window.past_reset);
  return (
    windows.reduce<(typeof windows)[number] | null>((best, window) => {
      if (window.remaining_pct === null) return best;
      return window.remaining_pct < (best?.remaining_pct ?? Infinity) ? window : best;
    }, null) ??
    windows.find((window) => window.id === account.deciding_window) ??
    windows[0] ??
    null
  );
}

export function UsageBoardPage() {
  const boardPath = useBoardPath();

  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(true);
  const [search, setSearch] = useSearchParams();
  const rawAccounts = overview.data?.accounts ?? [];
  const accounts = boardBands(board, rawAccounts).flatMap((band) => band.accounts);
  const location = useLocation();
  const navigate = useNavigate();
  const pool = search.get("settings") === "1" ? null : search.get("pool");
  const focus = search.get("focus");
  const selectedAccount = rawAccounts.find((item) => item.id === pool);
  const reads = useOverviewCostReads(undefined, accounts.length > 0);
  const selectedRange = overviewRange(search.get("range"));

  function poolSearch(accountId?: string) {
    const next = clearUsagePool(search);
    next.delete("settings");
    if (accountId) next.set("pool", accountId);
    return next;
  }

  function closePool() {
    if (location.state?.fromPools) navigate(-1);
    else navigate({ search: poolSearch().toString(), hash: location.hash }, { replace: true });
  }

  function poolLink(accountId: string) {
    return {
      to: { search: poolSearch(accountId).toString(), hash: location.hash },
      state: { fromPools: pool ? location.state?.fromPools === true : true },
      replace: !!pool,
      onClick(event: React.MouseEvent) {
        if (pool !== accountId || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
          return;
        event.preventDefault();
        closePool();
      },
    };
  }

  function openSettings() {
    const next = clearUsagePool(search);
    next.set("settings", "1");
    setSearch(next);
  }

  return (
    <UsageBoardFrame
      title={t("boardTitle")}
      generatedAt={overview.data?.generated_at}
      loading={overview.isPending}
      error={overview.error}
    >
      <nav className="usage-overview-accounts" aria-label={t("overviewAccounts")}>
        <Link to={{ search: poolSearch().toString() }} aria-current={!pool ? "true" : undefined}>
          {t("overviewAll")}
        </Link>
        {accounts.map((item) => (
          <Link
            key={item.id}
            {...poolLink(item.id)}
            aria-current={pool === item.id ? "true" : undefined}
          >
            <UsageRing window={tightest(item)} size={18} stale={isStale(item)} />
            <UsageName>{item.display_name}</UsageName>
          </Link>
        ))}
      </nav>
      {accounts.length ? (
        <div data-testid="usage-overview">
          <h2 className="usage-account-name">{t("overviewAllAccounts")}</h2>
          <div className="usage-overview">
            <div className="usage-overview-column">
              <section className="usage-card">
                <h2 className="usage-card-title">{t("overviewQuota")}</h2>
                <ul className="usage-overview-quota">
                  {accounts.map((item) => {
                    const window = tightest(item);
                    return (
                      <li key={item.id}>
                        <Link className="usage-row" {...poolLink(item.id)}>
                          <UsageRing
                            window={window}
                            size={54}
                            showName={false}
                            stale={isStale(item)}
                          />
                          <span className="min-w-0 flex-1">
                            <UsageName className="font-semibold">{item.display_name}</UsageName>
                            <span className="usage-caption block">
                              {window ? windowName(window) : t("overviewNoQuota")}
                            </span>
                          </span>
                          {window && !isStale(item) ? (
                            <span className="usage-caption text-right">
                              {window.remaining_pct === null
                                ? null
                                : t("overviewRemaining", {
                                    percent: formatPercentReading(window.remaining_pct),
                                  })}
                              {window.time_left_s !== null ? (
                                <span className="block">{formatTimeLeft(window.time_left_s)}</span>
                              ) : null}
                            </span>
                          ) : null}
                        </Link>
                      </li>
                    );
                  })}
                </ul>
              </section>
              <UsageOverviewHosts
                accounts={accounts}
                range={selectedRange}
                query={reads[selectedRange]}
              />
              <UsageEvents accounts={accounts} activity={reads.period.data} />
            </div>
            <div className="usage-overview-column">
              <UsageAccountCost account={undefined} accounts={accounts} reads={reads} />
              <div className="usage-overview-meta">
                <UsagePricingSummary accounts={accounts} amounts={reads.period.data?.accounts} />
              </div>
            </div>
          </div>
        </div>
      ) : rawAccounts.length === 0 && !overview.error ? (
        <section
          className="usage-card flex flex-col items-start gap-3"
          data-testid="usage-empty-state"
        >
          <h2 className="text-sm font-semibold text-foreground">{t("emptyNoSourceTitle")}</h2>
          <p className="usage-caption">{t("emptyNoSourceBody")}</p>
          <Button type="button" size="sm" onClick={openSettings}>
            {t("emptyConnectAction")}
          </Button>
        </section>
      ) : (
        <section className="usage-card flex flex-col items-start gap-3">
          <p className="usage-caption">{t("overviewEmpty")}</p>
          <Button type="button" size="sm" variant="outline" onClick={openSettings}>
            {t("settingsOpenModule")}
          </Button>
        </section>
      )}
      <UsageDrawer
        open={pool !== null}
        onOpenChange={(open) => {
          if (!open) closePool();
        }}
        theme={usageBoardTheme(search)}
        testId="usage-pool-drawer"
        title={selectedAccount?.display_name ?? t("accountLabel")}
        description={t("accountDetails")}
        closeLabel={t("closePoolDrawer")}
        fallbackFocus='[data-testid="usage-settings-trigger"]'
        actions={
          selectedAccount ? (
            <Button variant="ghost" size="icon" asChild aria-label={t("accountSettings")}>
              <Link to={boardPath(usageAccountSubpagePath(selectedAccount.id, "settings", focus))}>
                <SettingsIcon className="size-4" aria-hidden="true" />
              </Link>
            </Button>
          ) : null
        }
      >
        {pool ? <UsageAccountPage key={pool} accountId={pool} /> : null}
      </UsageDrawer>
    </UsageBoardFrame>
  );
}
