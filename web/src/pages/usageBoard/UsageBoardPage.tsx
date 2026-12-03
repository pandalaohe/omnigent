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
import { UsageBoardFrame } from "./UsageBoardFrame";
import { useUsageOverview } from "./usageBoardData";
import { useUsageActivity } from "./usageActivityData";
import { UsageTile } from "./UsageTile";
import { boardBands } from "./usageBoardLayout";
import { renewalOf } from "./usageBoardSelect";
import { t } from "./usageText";

export function UsageBoardPage() {
  const boardPath = useBoardPath();

  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(true);
  const [search, setSearch] = useSearchParams();
  const rawAccounts = overview.data?.accounts ?? [];
  const bands = boardBands(board, rawAccounts);
  const hasPools = bands.some((band) => band.accounts.length > 0);
  const location = useLocation();
  const navigate = useNavigate();
  const pool = search.get("settings") === "1" ? null : search.get("pool");
  const focus = search.get("focus");
  const selectedAccount = rawAccounts.find((item) => item.id === pool);
  const period = useUsageActivity(undefined, hasPools, { key: "period" });
  const amounts = new Map(period.data?.accounts.map((amount) => [amount.account, amount]));

  function poolSearch(accountId?: string, group?: string) {
    const next = clearUsagePool(search);
    next.delete("settings");
    if (accountId) next.set("pool", accountId);
    if (group) next.set("focus", group);
    return next;
  }

  function closePool() {
    if (location.state?.fromPools) navigate(-1);
    else navigate({ search: poolSearch().toString(), hash: location.hash }, { replace: true });
  }

  function openPool(accountId: string, group?: string) {
    if (pool === accountId && (group === undefined || group === focus)) {
      closePool();
      return;
    }
    navigate(
      { search: poolSearch(accountId, group).toString(), hash: location.hash },
      { replace: !!pool, state: { fromPools: pool ? location.state?.fromPools === true : true } },
    );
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
      {hasPools ? (
        <div className="usage-bands" data-testid="usage-overview">
          {bands.map((band) => {
            const tiles = (
              <div className="usage-tiles">
                {band.accounts.map((account) => (
                  <UsageTile
                    key={account.id}
                    account={account}
                    density="std"
                    pinnedWindowId={board.windows[account.id]}
                    renewal={renewalOf(account, board.renewals[account.id])}
                    amount={amounts.get(account.id)}
                    selected={pool === account.id}
                    onOpen={() => openPool(account.id)}
                    onOpenGroup={(group) => openPool(account.id, group)}
                  />
                ))}
              </div>
            );
            return board.bands.length ? (
              <details key={band.id} className="usage-band" open={band.open}>
                <summary className="usage-band-head">
                  <span className="usage-band-title">
                    {band.name}
                    <span className="usage-band-count">{band.accounts.length}</span>
                  </span>
                </summary>
                {tiles}
              </details>
            ) : (
              <div key={band.id}>{tiles}</div>
            );
          })}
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
