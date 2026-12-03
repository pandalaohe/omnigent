import { useEffect, useRef, useState } from "react";
import * as DialogPrimitive from "radix-ui/dialog";
import { XIcon } from "lucide-react";
import { Link } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { pushCredentialsRequired } from "@/lib/capabilities";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { patchUsageBoardPreferences } from "@/lib/usageContextPreferences";
import { Switch } from "@/components/ui/switch";
import { Button } from "@/components/ui/button";
import { usePortalContainer } from "@/components/ui/portalContainer";
import { Spinner } from "@/components/ui/spinner";
import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import { useUsageOverview } from "./usageBoardData";
import { formatFullDate } from "./usageBoardFormat";
import { UsageName } from "./UsageName";
import { UsageSourceConnect } from "./UsageSourceConnect";
import { UsagePriceSourceSettings } from "./UsagePriceSourceSettings";
import { UsagePricingPanel } from "./UsagePricingPanel";
import { QuotaPreferencesSettings } from "./QuotaPreferencesSettings";
import { useUsageThemeScope } from "./usageThemeScope";
import { t } from "./usageText";

interface UsageSettingsDrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  theme?: "dark" | "light";
}

function useIsDesktopDrawer(): boolean {
  const [desktop, setDesktop] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(min-width: 1024px)").matches
      : true,
  );

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(min-width: 1024px)");
    const update = () => setDesktop(query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);

  return desktop;
}

export function UsageSettingsDrawer({ open, onOpenChange, theme }: UsageSettingsDrawerProps) {
  const isDesktop = useIsDesktopDrawer();
  const portalContainer = usePortalContainer();
  const themeScope = useUsageThemeScope(theme);
  const info = useServerInfo();
  const board = useUsageContextPreferences().board;
  const overview = useUsageOverview(open);
  const accounts = overview.data?.accounts ?? [];
  const hidden = new Set(board.hidden);
  const needsCredentials = pushCredentialsRequired(info);
  const apiKeysAvailable = info !== "loading" && info.api_keys_available === true;
  const swipeStartX = useRef<number | null>(null);
  const isOpenRef = useRef(open);
  isOpenRef.current = open;
  const wasOpenRef = useRef(false);
  const shouldRestoreFocusRef = useRef(false);
  const openerRef = useRef<HTMLElement | null>(null);

  // Capture whichever element triggered the URL-driven drawer on open so close
  // restores focus once without losing the reference if `modal` swaps mid-open.
  if (open && !wasOpenRef.current && typeof document !== "undefined") {
    shouldRestoreFocusRef.current = true;
    const active = document.activeElement;
    openerRef.current = active instanceof HTMLElement && active !== document.body ? active : null;
  }
  wasOpenRef.current = open;

  function setShown(accountId: string, shown: boolean) {
    const next = new Set(board.hidden);
    if (shown) next.delete(accountId);
    else next.add(accountId);
    patchUsageBoardPreferences({ hidden: [...next] });
  }

  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange} modal={!isDesktop}>
      <DialogPrimitive.Portal container={portalContainer ?? getEmbedRoot() ?? undefined}>
        {!isDesktop && open ? <DialogPrimitive.Overlay className="usage-drawer-backdrop" /> : null}
        <DialogPrimitive.Content
          data-testid="usage-settings-drawer"
          className={cn("usage-drawer usage-palette", theme)}
          data-theme={themeScope.dataTheme}
          style={themeScope.style}
          onInteractOutside={(event) => {
            if (isDesktop) event.preventDefault();
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            // Restore focus at most once per actual close even if an unmount/remount
            // cleanup fires alongside closing across the 1024px breakpoint.
            if (isOpenRef.current || !shouldRestoreFocusRef.current) return;
            shouldRestoreFocusRef.current = false;
            const target =
              openerRef.current && openerRef.current.isConnected
                ? openerRef.current
                : document.querySelector<HTMLElement>('[data-testid="usage-settings-trigger"]');
            target?.focus();
            openerRef.current = null;
          }}
        >
          <div
            className="usage-drawer-header"
            onPointerDown={(event) => {
              swipeStartX.current = event.clientX;
            }}
            onPointerUp={(event) => {
              const startX = swipeStartX.current;
              swipeStartX.current = null;
              if (startX !== null && event.clientX - startX > 48) {
                onOpenChange(false);
              }
            }}
            onPointerCancel={() => {
              swipeStartX.current = null;
            }}
          >
            <div>
              <DialogPrimitive.Title className="text-base font-semibold">
                {t("settingsDrawerTitle")}
              </DialogPrimitive.Title>
              <DialogPrimitive.Description className="sr-only">
                {t("settingsDrawerDescription")}
              </DialogPrimitive.Description>
            </div>
            <DialogPrimitive.Close asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={t("settingsDrawerClose")}
              >
                <XIcon className="size-4" aria-hidden="true" />
              </Button>
            </DialogPrimitive.Close>
          </div>

          <div className="usage-drawer-body">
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
                      <Link
                        to="/settings/api-keys"
                        className="text-primary underline underline-offset-2"
                      >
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
                <ul className="divide-y divide-border rounded-lg border border-border">
                  {accounts.map((account) => {
                    const pushedAt =
                      account.source_at ?? account.read_at ?? account.balance_read_at ?? null;
                    const shown = !hidden.has(account.id);
                    return (
                      <li
                        key={account.id}
                        className="flex items-center justify-between gap-3 px-3 py-2.5"
                      >
                        <div className="min-w-0 flex-1">
                          <UsageName className="text-sm font-medium">
                            {account.display_name}
                          </UsageName>
                          <p className="text-xs text-muted-foreground">
                            {pushedAt != null
                              ? t("settingsDisplayLastPush", { date: formatFullDate(pushedAt) })
                              : t("settingsDisplayLastPushUnknown")}
                          </p>
                        </div>
                        <Switch
                          aria-label={t("settingsDisplayShow", { name: account.display_name })}
                          checked={shown}
                          onCheckedChange={(checked) => setShown(account.id, checked)}
                        />
                      </li>
                    );
                  })}
                </ul>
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
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
