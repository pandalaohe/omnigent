import { useState } from "react";
import { UsageDrawer } from "./UsageDrawer";
import { Link } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { pushCredentialsRequired } from "@/lib/capabilities";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { setUsagePoolShown } from "@/lib/usageContextPreferences";
import { Switch } from "@/components/ui/switch";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { archiveUsageAccount, useUsageOverview } from "./usageBoardData";
import { formatFullDate } from "./usageBoardFormat";
import { UsageName } from "./UsageName";
import { UsageSourceConnect } from "./UsageSourceConnect";
import { UsagePriceSourceSettings } from "./UsagePriceSourceSettings";
import { UsagePricingPanel } from "./UsagePricingPanel";
import { QuotaPreferencesSettings } from "./QuotaPreferencesSettings";
import { t } from "./usageText";

interface UsageSettingsDrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  theme?: "dark" | "light";
}

export function UsageSettingsDrawer({ open, onOpenChange, theme }: UsageSettingsDrawerProps) {
  const info = useServerInfo();
  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(open);
  const accounts = overview.data?.accounts ?? [];
  const hidden = new Set(board.hidden);
  const needsCredentials = pushCredentialsRequired(info);
  const apiKeysAvailable = info !== "loading" && info.api_keys_available === true;
  const [archivingId, setArchivingId] = useState<string | null>(null);
  const [archiveError, setArchiveError] = useState<string | null>(null);

  return (
    <UsageDrawer
      open={open}
      onOpenChange={onOpenChange}
      theme={theme}
      testId="usage-settings-drawer"
      title={t("settingsDrawerTitle")}
      description={t("settingsDrawerDescription")}
      closeLabel={t("settingsDrawerClose")}
      fallbackFocus='[data-testid="usage-settings-trigger"]'
    >
      <section
        id="usage-settings-connect"
        aria-labelledby="usage-settings-connect-heading"
        className="usage-settings-section"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="usage-settings-connect-heading" className="text-sm font-semibold">
            {t("settingsConnectTitle")}
          </h2>
          <Link
            to="/usage/board/issues"
            className="text-xs text-primary underline underline-offset-2"
          >
            {t("connectIssuesLink")}
          </Link>
        </div>
        {!needsCredentials || apiKeysAvailable ? (
          <div className="rounded-lg border border-border bg-background/60 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium text-foreground">{t("connectApiKeyTitle")}</span>
              {!needsCredentials ? (
                <span
                  data-testid="usage-single-user-api-key-badge"
                  className="rounded-full border border-border px-2 py-0.5 text-[11px] text-muted-foreground"
                >
                  {t("connectServerOnlyBadge")}
                </span>
              ) : null}
            </div>
            {needsCredentials ? (
              <p className="mt-1.5 text-muted-foreground">
                <Link to="/settings/api-keys" className="text-primary underline underline-offset-2">
                  {t("connectApiKeyLink")}
                </Link>
              </p>
            ) : (
              <p className="mt-1.5 text-muted-foreground">{t("connectServerOnlyHint")}</p>
            )}
          </div>
        ) : null}
        <UsageSourceConnect initialSource="subscription" />
        <UsagePriceSourceSettings />
      </section>

      <section
        id="usage-settings-pricing"
        aria-labelledby="usage-settings-pricing-heading"
        className="usage-settings-section"
      >
        <h2 id="usage-settings-pricing-heading" className="text-sm font-semibold">
          {t("settingsPricingTitle")}
        </h2>
        <UsagePricingPanel accounts={accounts} />
      </section>

      <section
        id="usage-settings-display"
        aria-labelledby="usage-settings-display-heading"
        className="usage-settings-section"
      >
        <h2 id="usage-settings-display-heading" className="text-sm font-semibold">
          {t("settingsDisplayTitle")}
        </h2>
        <p className="text-xs text-muted-foreground">{t("settingsDisplayScope")}</p>
        {overview.isPending && !overview.data ? (
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <Spinner className="size-3.5" aria-hidden="true" />
            <span>{t("readingUsage")}</span>
          </div>
        ) : overview.error && !overview.data ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs">
            <div>
              <p className="font-medium text-destructive">{t("readErrorTitle")}</p>
              <p className="text-muted-foreground">{t("readErrorFallback")}</p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void overview.refetch()}
            >
              {t("retryButton")}
            </Button>
          </div>
        ) : accounts.length === 0 ? (
          <p className="text-xs text-muted-foreground">{t("settingsDisplayEmpty")}</p>
        ) : (
          <>
            {archiveError ? (
              <p role="alert" className="text-xs text-destructive">
                {archiveError}
              </p>
            ) : null}
            <ul className="divide-y divide-border rounded-lg border border-border">
              {accounts.map((account) => {
                const pushedAt =
                  account.source_at ?? account.read_at ?? account.balance_read_at ?? null;
                const shown = !hidden.has(account.id);
                const canArchive = account.kind === "account" && account.state !== "archived";
                return (
                  <li
                    key={account.id}
                    className="flex items-center justify-between gap-3 px-3 py-2.5"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <UsageName className="text-sm font-medium">
                          {account.display_name}
                        </UsageName>
                        {account.member_of?.length ? (
                          <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                            {t("memberOfPool", { pool: account.member_of.join(", ") })}
                          </span>
                        ) : null}
                      </div>
                      <p className="text-xs text-muted-foreground">
                        {pushedAt != null
                          ? t("settingsDisplayLastPush", { date: formatFullDate(pushedAt) })
                          : t("settingsDisplayLastPushUnknown")}
                      </p>
                    </div>
                    {canArchive ? (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={archivingId === account.id}
                        onClick={async () => {
                          setArchivingId(account.id);
                          setArchiveError(null);
                          try {
                            await archiveUsageAccount(account.id, "drawer_archive");
                            await overview.refetch();
                          } catch (error) {
                            setArchiveError(
                              error instanceof Error ? error.message : t("archiveAccountError"),
                            );
                          } finally {
                            setArchivingId(null);
                          }
                        }}
                      >
                        {archivingId === account.id ? t("archivingLabel") : t("archiveLabel")}
                      </Button>
                    ) : null}
                    <Switch
                      aria-label={t("settingsDisplayShow", { name: account.display_name })}
                      checked={shown}
                      onCheckedChange={(checked) => setUsagePoolShown(account.id, checked)}
                    />
                  </li>
                );
              })}
            </ul>
          </>
        )}
      </section>

      <section
        id="usage-settings-quota"
        aria-labelledby="usage-settings-quota-heading"
        className="usage-settings-section"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="usage-settings-quota-heading" className="text-sm font-semibold">
            {t("settingsQuotaRulesTitle")}
          </h2>
          <Link
            to="/settings/general#session-choice"
            className="text-xs text-primary underline underline-offset-2"
          >
            {t("quotaSessionChoiceLink")}
          </Link>
        </div>
        <QuotaPreferencesSettings />
      </section>
    </UsageDrawer>
  );
}
