// Settings -> General entry for the Usage module: keeps only the user's
// sidebar visibility switch and a link into the module's own Settings drawer.

import { SettingRow } from "@/components/SettingsFields";
import { Switch } from "@/components/ui/switch";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled, usageBoardAvailable } from "@/lib/capabilities";
import { Link } from "@/lib/routing";
import { patchUsageBoardPreferences } from "@/lib/usageContextPreferences";
import { t } from "./usageText";

export function UsageBoardSettings() {
  const info = useServerInfo();
  const board = useUsageContextPreferences().board;
  if (!usageBoardAvailable(info)) {
    return (
      <p className="text-xs text-muted-foreground">
        {t("serverOffTitle")} (<code>usage.enabled: false</code>)
      </p>
    );
  }
  const hasSessionUsage = isFeatureEnabled(info, "usage_page");
  return (
    <div className="flex flex-col gap-3">
      <SettingRow label={t("settingsSidebarShow")} hint={t("settingsSidebarHint")}>
        <Switch
          aria-label={t("settingsSidebarShow")}
          checked={board.enabled}
          onCheckedChange={(enabled) => patchUsageBoardPreferences({ enabled })}
        />
      </SettingRow>
      {hasSessionUsage ? (
        <SettingRow label={t("settingsShowSessionUsage")} hint={t("settingsShowSessionUsageHint")}>
          <Switch
            aria-label={t("settingsShowSessionUsage")}
            checked={board.showSessionUsagePage === true}
            onCheckedChange={(showSessionUsagePage) =>
              patchUsageBoardPreferences({ showSessionUsagePage })
            }
          />
        </SettingRow>
      ) : null}
      <div>
        <Link
          to="/usage/board?settings=1"
          className="text-sm text-primary underline underline-offset-2"
        >
          {t("settingsOpenModule")}
        </Link>
      </div>
    </div>
  );
}
