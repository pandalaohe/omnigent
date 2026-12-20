import { useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "@/lib/routing";
import { ArrowLeftIcon, SettingsIcon } from "lucide-react";
import { toast } from "sonner";
import { clearUsagePool, usageBoardTheme } from "./usageBoardLinks";
import {
  editUsageBoardArrangement,
  patchUsageBoardPreferences,
} from "@/lib/usageContextPreferences";

import { Button } from "@/components/ui/button";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { UsageAccountPage } from "./UsageAccountPage";
import { UsageAccountSettingsPage } from "./UsageAccountSettingsPage";
import { UsageIssuesPage } from "./UsageIssuesPage";
import { UsageModelsPage } from "./UsageModelsPage";
import { UsageDrawer } from "./UsageDrawer";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { type UsageAccountView, useUsageOverview } from "./usageBoardData";
import { useUsageActivity } from "./usageActivityData";
import { UsagePoolGroups } from "./UsagePoolGroups";
import { UsagePoolSignals } from "./UsagePoolSignals";
import { isBoardMoneyRange, UsagePoolSpend, useUsageBoardSpend } from "./UsagePoolSpend";
import {
  includeBoardSource,
  isStoppedOrArchived,
  onBoardAccounts,
  splitBoardAccounts,
} from "./usageBoardLayout";
import { t } from "./usageText";

export function UsageBoardPage() {
  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(true);
  const [search, setSearch] = useSearchParams();
  const rawAccounts = overview.data?.accounts ?? [];
  const visibleAccounts = onBoardAccounts(board, rawAccounts);
  const hasPools = visibleAccounts.length > 0;
  const [addingSource, setAddingSource] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  const pool = search.get("settings") === "1" ? null : search.get("pool") || null;
  const focus = search.get("focus");
  const view = search.get("poolView");
  const poolView = view === "settings" || view === "models" || view === "issues" ? view : null;
  const selectedAccount = rawAccounts.find((item) => item.id === pool);
  const visibleIds = new Set(visibleAccounts.map(({ id }) => id));
  const attention = new Map(
    overview.data?.attention
      ?.filter((item) => visibleIds.has(item.account_id))
      .map((item) => [item.account_id, item]),
  );
  const boardRange = board.range ?? { key: "d7" as const };
  const boardSpend = useUsageBoardSpend([...visibleIds], boardRange, hasPools);
  const boardBundle = boardSpend.data?.board;
  const boardSummaryPending = hasPools && boardSpend.isPending;
  const boardSummaryReady = boardBundle !== undefined;
  const boardMoneyReady =
    boardSummaryReady && isBoardMoneyRange(boardRange) && boardBundle?.account_money !== undefined;
  const needLegacyPeriod = hasPools && !boardSpend.isPending && !boardBundle?.period_accounts;
  const period = useUsageActivity(undefined, needLegacyPeriod, { key: "period" });
  const amounts = new Map(
    (boardBundle?.period_accounts ?? period.data?.accounts ?? []).map((amount) => [
      amount.account,
      amount,
    ]),
  );
  const { main, quiet } = splitBoardAccounts(
    board,
    visibleAccounts,
    amounts,
    overview.data?.generated_at ?? 0,
    boardSummaryPending || (needLegacyPeriod && (period.isPending || !!period.error)),
  );
  const unpricedCount = boardBundle?.account_money
    ? visibleAccounts.filter((account) => {
        if (isStoppedOrArchived(account)) return false;
        const entry = boardBundle.account_money?.[account.id];
        return entry !== undefined && entry.show_money !== false && entry.cost_class === null;
      }).length
    : 0;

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

  function openPool(
    accountId: string,
    group?: string,
    evidence?: { windowId?: string; hostId?: string },
  ) {
    if (!evidence && pool === accountId && (group === undefined || group === focus)) {
      closePool();
      return;
    }
    const next = poolSearch(accountId, group);
    if (evidence?.windowId) next.set("quotaFocus", evidence.windowId);
    if (evidence?.hostId) next.set("reportHost", evidence.hostId);
    navigate(
      { search: next.toString(), hash: location.hash },
      { replace: !!pool, state: { fromPools: pool ? location.state?.fromPools === true : true } },
    );
  }

  function openSettings() {
    const next = clearUsagePool(search);
    next.set("settings", "1");
    setSearch(next);
  }

  async function addSource(account: UsageAccountView) {
    setAddingSource(true);
    try {
      const saved = await editUsageBoardArrangement((current) =>
        includeBoardSource(current, account.id),
      );
      if (saved.some((band) => band.accounts.includes(account.id))) {
        toast.success(t("sourceAddedToBoard", { name: account.display_name }));
      } else {
        toast.error(t("poolGroupSaveError"));
      }
    } catch {
      toast.error(t("poolGroupSaveError"));
    } finally {
      setAddingSource(false);
    }
  }

  return (
    <UsageBoardFrame
      title={t("boardTitle")}
      generatedAt={overview.data?.generated_at}
      loading={overview.isPending}
      error={overview.error}
      actions={
        <div className="usage-density-seg" role="group" aria-label={t("densityLabel")}>
          {(
            [
              ["std", "densityCards"],
              ["mini", "densityMini"],
            ] as const
          ).map(([value, key]) => (
            <button
              key={value}
              type="button"
              aria-pressed={board.density === value}
              onClick={() => patchUsageBoardPreferences({ density: value })}
            >
              {t(key)}
            </button>
          ))}
        </div>
      }
    >
      {hasPools ? (
        <div className="usage-pools flex min-w-0 flex-col gap-3">
          <UsagePoolSignals
            accounts={visibleAccounts}
            spend={
              <UsagePoolSpend
                accountIds={[...visibleIds]}
                summary={boardSpend}
                unpricedCount={unpricedCount}
                onOpenPricing={openSettings}
              />
            }
            attention={attention}
            onAttention={(item) =>
              openPool(item.account_id, undefined, { windowId: item.window_id ?? undefined })
            }
            onHost={(accountId, hostId) => openPool(accountId, undefined, { hostId })}
          />
          <UsagePoolGroups
            accounts={main}
            allAccounts={rawAccounts}
            board={board}
            amounts={amounts}
            attention={attention}
            selected={pool}
            density={board.density}
            boardAccountClasses={boardBundle?.account_classes}
            boardAccountMoney={boardBundle?.account_money}
            boardSummaryPending={boardSummaryPending}
            boardSummaryReady={boardSummaryReady}
            boardMoneyReady={boardMoneyReady}
            onOpen={openPool}
          />
          {quiet.length > 0 ? (
            <details className="usage-card">
              <summary className="cursor-pointer text-sm font-medium">
                {t("quietSources", { count: quiet.length })}
              </summary>
              <ul className="mt-2 grid gap-1">
                {quiet.map((account) => (
                  <li key={account.id} className="flex flex-wrap items-center gap-1">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="max-w-full truncate"
                      onClick={() => openPool(account.id)}
                    >
                      {account.display_name}
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={addingSource}
                      aria-label={t("addNamedSourceToBoard", { name: account.display_name })}
                      onClick={() => void addSource(account)}
                    >
                      {t("addSourceToBoard")}
                    </Button>
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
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
            <Button
              variant="ghost"
              size="icon"
              type="button"
              aria-label={t(poolView ? "accountDetails" : "accountSettings")}
              onClick={() => {
                const next = new URLSearchParams(search);
                if (poolView) next.delete("poolView");
                else next.set("poolView", "settings");
                navigate(
                  { search: next.toString(), hash: location.hash },
                  { replace: true, state: location.state },
                );
              }}
            >
              {poolView ? (
                <ArrowLeftIcon className="size-4" />
              ) : (
                <SettingsIcon className="size-4" />
              )}
            </Button>
          ) : null
        }
      >
        {pool && poolView === "settings" ? (
          <UsageAccountSettingsPage key={pool} accountId={pool} onRemoved={closePool} />
        ) : pool && poolView === "models" ? (
          <UsageModelsPage key={pool} accountId={pool} />
        ) : pool && poolView === "issues" ? (
          <UsageIssuesPage key={pool} accountId={pool} />
        ) : pool ? (
          <UsageAccountPage key={pool} accountId={pool} />
        ) : null}
      </UsageDrawer>
    </UsageBoardFrame>
  );
}
