import { Segmented } from "@/components/ui/segmented";
import { usageAccountDetailPath, usageAccountSubpagePath, useBoardPath } from "./usageBoardLinks";
// One account's settings. Reached only from its tile: the windows it shows, the
// renewal countdown, and removing a reported source. Every change applies at
// once — no save button — and the tile beside the rows is the preview.

import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "@/lib/routing";

import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/ui/button";
import { Combobox } from "@/components/ui/combobox";
import { Input } from "@/components/ui/input";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  editUsageBoardArrangement,
  patchUsageBoardPreferences,
  readUsageContextPreferences,
  writeUsageContextPreferences,
  type UsageBoardPreferences,
} from "@/lib/usageContextPreferences";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";

import { UsagePricingPanel } from "./UsagePricingPanel";
import { UsageTile } from "./UsageTile";
import {
  archiveUsageAccount,
  deleteUsageAccount,
  useUsageOverview,
  type UsageAccountView,
} from "./usageBoardData";
import { formatFullDate, isPercentWindow, windowExplanation, windowName } from "./usageBoardFormat";
import { AUTO_WINDOW, fromDateInput, pickWindow, renewalOf, toDateInput } from "./usageBoardSelect";
import { UsageSourceConnect } from "./UsageSourceConnect";
import { QuotaFloorControl } from "@/pages/settings/sessionChoice/QuotaFloorControl";
import { t, usageLocaleCode } from "./usageText";
import { UsageName } from "./UsageName";
import { placePool, seedBands } from "./usageBoardLayout";

export function UsageAccountSettingsPage({
  accountId,
  onRemoved,
}: {
  accountId: string;
  onRemoved: () => void;
}) {
  const boardPath = useBoardPath();

  const { state } = useLocation();
  const [search] = useSearchParams();
  const focus = search.get("focus");
  const detailPath = usageAccountDetailPath(accountId, focus);
  const info = useServerInfo();
  const preferences = useUsageContextPreferences();
  const board = preferences.board;
  const [groupSaveError, setGroupSaveError] = useState(false);
  const overview = useUsageOverview(info !== "loading" && info.usage_board_enabled === true);
  const navigate = useNavigate();
  const account = overview.data?.accounts.find((item) => item.id === accountId);
  const shownModel = preferences.shownModels?.[accountId] ?? "";
  const [confirmingRemove, setConfirmingRemove] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const active = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);

  function update(patch: Partial<UsageBoardPreferences>) {
    patchUsageBoardPreferences(patch);
  }

  if (!account) {
    return (
      <p className="usage-caption" role={overview.error ? "alert" : "status"}>
        {overview.error
          ? t("readErrorTitle")
          : overview.isPending
            ? t("readingUsage")
            : t("accountGone")}
      </p>
    );
  }

  const accounts = overview.data?.accounts ?? [];
  const bands = seedBands(board, accounts);
  const membership = bands.find((band) => band.accounts.includes(account.id)) ?? bands.at(-1);

  return (
    <section className="min-w-0 space-y-3" aria-label={t("accountSettings")}>
      <h3 className="text-sm font-semibold">{t("accountSettings")}</h3>
      <div className="grid min-w-0 gap-3.5">
        <div className="min-w-0">
          <UsageTile
            account={account}
            pinnedWindowId={board.windows[account.id]}
            renewal={renewalOf(account, board.renewals[account.id])}
            density={board.density}
            shownModel={preferences.shownModels?.[account.id]}
            onOpen={() => navigate(boardPath(detailPath), { replace: true, state })}
          />
        </div>
        <div className="min-w-0 rounded-[11px] border border-border bg-card px-3.5 py-1">
          <div className="border-b border-border py-3 text-xs text-muted-foreground">
            <p>{t("preferencesHelp")}</p>
            {account.source_type ? (
              <UsageName>{t("sourceKind", { type: account.source_type })}</UsageName>
            ) : null}
            {account.source ? (
              <UsageName>{t("source", { source: account.source })}</UsageName>
            ) : null}
            {account.source_at != null ? (
              <p>{t("sourceAt", { date: formatFullDate(account.source_at) })}</p>
            ) : null}
            <details className="mt-2">
              <summary className="cursor-pointer text-sm text-foreground">
                {t("connectTitle")}
              </summary>
              <div className="mt-3">
                <UsageSourceConnect
                  initialSource={
                    account.kind === "native"
                      ? "subscription"
                      : account.source_type === "relay"
                        ? "relay"
                        : account.source_type === "manual"
                          ? "manual"
                          : "report"
                  }
                />
              </div>
            </details>
          </div>
          <Link
            to={boardPath(usageAccountSubpagePath(account.id, "models", focus))}
            replace
            state={state}
            className="flex min-h-12 items-center justify-between border-b border-border py-2 text-sm"
          >
            {t("modelsLink")} <span aria-hidden="true">›</span>
          </Link>
          {bands.length > 1 && membership ? (
            <label className="flex min-h-12 flex-wrap items-center justify-between gap-2 py-2 text-sm">
              {t("poolGroupMembership")}
              <select
                className="min-h-9 min-w-0 max-w-full rounded-md border border-input bg-background px-2 focus-visible:outline-2 focus-visible:outline-ring"
                value={membership.id}
                onChange={(event) => {
                  const group = event.target.value;
                  setGroupSaveError(false);
                  void editUsageBoardArrangement((current) =>
                    placePool(seedBands(current, accounts), account.id, group),
                  ).catch(() => setGroupSaveError(true));
                }}
              >
                {bands.map((band) => (
                  <option key={band.id} value={band.id}>
                    {band.name}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {groupSaveError ? (
            <p role="alert" className="usage-caption">
              {t("poolGroupSaveError")}
            </p>
          ) : null}
          <div className="flex min-h-12 flex-wrap items-center gap-2 py-2 text-sm">
            <span>{t("shownModelLabel")}</span>
            <Combobox
              aria-label={t("shownModelLabel")}
              className="w-52 p-0"
              mode="select"
              value={shownModel}
              options={[
                { key: "", label: t("shownModelNone") },
                ...(!shownModel || account.models?.some((model) => model.id === shownModel)
                  ? []
                  : [{ key: shownModel, label: shownModel, disabled: true }]),
                ...(account.models ?? []).map((model) => ({ key: model.id, label: model.id })),
              ]}
              placeholder={t("shownModelNone")}
              onValueChange={(id) => {
                const current = readUsageContextPreferences();
                const shownModels = { ...current.shownModels };
                if (id) shownModels[account.id] = id;
                else Reflect.deleteProperty(shownModels, account.id);
                writeUsageContextPreferences({ ...current, shownModels });
              }}
            />
          </div>
          <UsagePricingPanel
            accounts={overview.data?.accounts ?? []}
            accountId={account.id}
            focus={focus}
            monthlyFee={board.fees?.[account.id]}
          />
          <QuotaFloorControl tile={account.id} label={account.display_name} account={account} />
          <Link
            className="flex min-h-11 items-center text-sm underline"
            to={boardPath(usageAccountSubpagePath(account.id, "issues", focus))}
            replace
            state={state}
          >
            {t("issuesLink")}
          </Link>
          <WindowRow
            account={account}
            board={board}
            onPick={(id) => {
              update({ windows: { ...board.windows, [account.id]: id } });
            }}
          />
          <RenewalRow
            account={account}
            stored={board.renewals[account.id]}
            onChange={(epoch) => {
              const renewals: Record<string, number> = Object.fromEntries(
                Object.entries(board.renewals).filter(([key]) => key !== account.id),
              );
              if (epoch !== null) renewals[account.id] = epoch;
              update({ renewals });
            }}
          />
          <label className="flex min-h-12 flex-wrap items-center gap-2 border-t border-border py-2 text-sm">
            {t("monthlyFeeLabel")}
            <span className="ml-auto text-xs text-muted-foreground">USD</span>
            <Input
              type="number"
              aria-label={t("monthlyFeeLabel")}
              className="h-8 w-24"
              min={0}
              max={1e9}
              step="0.01"
              placeholder={t("shownModelNone")}
              value={board.fees?.[account.id] ?? ""}
              onChange={(event) => {
                const fees = { ...board.fees };
                if (event.target.value === "") Reflect.deleteProperty(fees, account.id);
                else {
                  const fee = Number(event.target.value);
                  if (!Number.isFinite(fee) || fee < 0 || fee > 1e9) return;
                  fees[account.id] = fee;
                }
                update({ fees });
              }}
            />
          </label>
          {account.kind === "account" ? (
            <div className="flex min-h-[46px] flex-wrap items-center justify-between gap-2 border-t border-border py-2">
              {account.state !== "archived" ? (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={archiving || removing}
                  onClick={async () => {
                    setArchiving(true);
                    setRemoveError(null);
                    try {
                      await archiveUsageAccount(account.id, "account_settings_archive");
                      await overview.refetch();
                    } catch (error) {
                      setRemoveError(
                        error instanceof Error ? error.message : t("archiveAccountError"),
                      );
                    } finally {
                      if (active.current) setArchiving(false);
                    }
                  }}
                >
                  {archiving ? t("archivingLabel") : t("archiveLabel")}
                </Button>
              ) : (
                <span />
              )}
              <div className="flex items-center gap-2">
                <Button
                  variant="destructive"
                  size="sm"
                  disabled={removing || archiving}
                  onClick={async () => {
                    if (!confirmingRemove) {
                      setConfirmingRemove(true);
                      return;
                    }
                    setRemoving(true);
                    setRemoveError(null);
                    try {
                      await deleteUsageAccount(account.id);
                      await overview.refetch();
                      if (active.current) onRemoved();
                    } catch (error) {
                      setRemoveError(
                        error instanceof Error ? error.message : t("removeAccountError"),
                      );
                      setRemoving(false);
                    }
                  }}
                >
                  {confirmingRemove ? t("confirmRemove") : t("removeLabel")}
                </Button>
                {confirmingRemove && !removing ? (
                  <Button variant="ghost" size="sm" onClick={() => setConfirmingRemove(false)}>
                    {t("keepLabel")}
                  </Button>
                ) : null}
              </div>
            </div>
          ) : null}
          {confirmingRemove && account.kind === "account" ? (
            <p className="pb-2 text-[11px] text-muted-foreground">{t("removeAccountHint")}</p>
          ) : null}
          {removeError ? (
            <p role="alert" className="pb-2 text-[11px] text-destructive">
              {removeError}
            </p>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function WindowRow({
  account,
  board,
  onPick,
}: {
  account: UsageAccountView;
  board: UsageBoardPreferences;
  onPick: (windowId: string) => void;
}) {
  const timed = account.windows.filter(isPercentWindow);
  // One window means nothing to choose: the row is absent.
  if (timed.length < 2) return null;
  const current = board.windows[account.id] ?? AUTO_WINDOW;
  const decided = pickWindow(
    { key: "", tag: null, windows: account.windows },
    account.deciding_window,
    current,
  ).window;
  const options: { id: string; label: string; detail: string }[] = [
    {
      id: AUTO_WINDOW,
      label: t("windowAuto"),
      detail: decided ? t("nowWindow", { name: windowName(decided) }) : t("windowMostUrgent"),
    },
    ...timed.map((window) => ({
      id: window.id,
      label: window.id === "card" || window.id === "whole-card" ? window.id : windowName(window),
      detail:
        window.percent_used !== null
          ? t("percentUsed", { percent: Math.round(window.percent_used) })
          : "",
    })),
  ];
  return (
    <div className="flex min-h-[46px] flex-wrap items-center justify-between gap-2 border-t border-border py-2 first:border-t-0">
      <span className="flex items-center gap-1.5 text-sm font-normal">
        {t("windowLabel")}
        <HelpTip label={t("windowAbout")}>
          <p>{t("windowAboutHelp")}</p>
          <dl className="mt-2 space-y-1.5">
            {timed.flatMap((window) => {
              const explanation = windowExplanation(window.id);
              return explanation
                ? [
                    <div key={window.id}>
                      <dt className="font-semibold">{window.id}</dt>
                      <dd>{explanation}</dd>
                    </div>,
                  ]
                : [];
            })}
          </dl>
        </HelpTip>
      </span>
      <Segmented
        label={t("windowLabel")}
        className="flex-wrap"
        value={current}
        onChange={onPick}
        options={options.map((option) => ({
          value: option.id,
          title:
            option.id === "card" || option.id === "whole-card"
              ? windowExplanation(option.id)
              : option.label,
          label: <UsageName>{option.label}</UsageName>,
        }))}
      />
    </div>
  );
}

function RenewalRow({
  account,
  stored,
  onChange,
}: {
  account: UsageAccountView;
  stored: number | undefined;
  onChange: (epochMs: number | null) => void;
}) {
  const official = account.renews_at != null && Number.isFinite(account.renews_at);
  if (!official && stored === undefined) {
    // Nothing to count down to yet, and the source gives no date: offer one.
    return (
      <div className="flex min-h-[46px] flex-wrap items-center justify-between gap-2 border-t border-border py-2">
        <label htmlFor="usage-renewal" className="text-sm font-normal">
          {t("renewsLabel")}
        </label>
        <Input
          id="usage-renewal"
          type="date"
          className="h-8 w-[150px]"
          onChange={(event) => onChange(fromDateInput(event.target.value))}
        />
      </div>
    );
  }
  const epoch = official ? (account.renews_at ?? 0) * 1000 : (stored ?? 0);
  return (
    <div className="flex min-h-[46px] flex-wrap items-center justify-between gap-2 border-t border-border py-2">
      <label htmlFor={official ? undefined : "usage-renewal"} className="text-sm font-normal">
        {t("renewsLabel")}
      </label>
      {official ? (
        <span className="text-sm" title={t("fromProviderTitle")}>
          {new Date(epoch).toLocaleDateString(usageLocaleCode(), {
            month: "short",
            day: "numeric",
            year: "numeric",
          })}
        </span>
      ) : (
        <Input
          id="usage-renewal"
          type="date"
          className="h-8 w-[150px]"
          value={toDateInput(epoch)}
          onChange={(event) => onChange(fromDateInput(event.target.value))}
        />
      )}
    </div>
  );
}
