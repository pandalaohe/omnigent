import { useEffect, useId, useState } from "react";

import { useSessionNavigationPreferences } from "@/hooks/useSessionNavigationPreferences";
import {
  MAX_SESSION_POLLING_WINDOW_HOURS,
  type AdvanceAfterSendMode,
  writeSessionNavigationPreferences,
} from "@/lib/sessionNavigationPreferences";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { SettingRow, SettingsFormGrid, SettingsFormRow } from "@/components/SettingsFields";
import { GOAL_MARKERS_ENTRY, MOBILE_TITLE_ENTRY } from "@/pages/settings/search/catalog/appearance";
import {
  ADVANCE_AFTER_SEND_ENTRY,
  OPEN_AT_LATEST_ENTRY,
} from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel } from "@/pages/settings/search/SettingsItem";
import { settingsControlId, settingsControlProps } from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";
import type { SettingsEntry } from "@/pages/settings/search/catalog/types";

export function SessionNavigationSettings({ entry }: { entry?: SettingsEntry }) {
  const preferences = useSessionNavigationPreferences();
  const pollingDescriptionId = useId();
  const backgroundDescriptionId = useId();
  const [hoursDraft, setHoursDraft] = useState(
    preferences.pollingActiveWindowHours?.toString() ?? "",
  );

  useEffect(() => {
    setHoursDraft(preferences.pollingActiveWindowHours?.toString() ?? "");
  }, [preferences.pollingActiveWindowHours]);

  const updateHours = (value: string) => {
    setHoursDraft(value);
    if (value === "") {
      writeSessionNavigationPreferences({
        ...preferences,
        pollingActiveWindowHours: null,
      });
      return;
    }
    if (!/^\d+$/.test(value)) return;
    const hours = Number(value);
    if (hours < 1 || hours > MAX_SESSION_POLLING_WINDOW_HOURS) return;
    writeSessionNavigationPreferences({ ...preferences, pollingActiveWindowHours: hours });
  };

  const restoreHoursDraft = () => {
    setHoursDraft(preferences.pollingActiveWindowHours?.toString() ?? "");
  };

  return (
    <section
      className="mt-3 border-l border-border/60 pl-3"
      data-testid="session-navigation-settings"
    >
      <SettingsFormGrid>
        <SettingsFormRow
          label="Polling window"
          htmlFor="session-polling-active-window"
          description="Limits polling by recent session activity. Leave blank to include all sessions."
          descriptionId={pollingDescriptionId}
        >
          <Input
            id="session-polling-active-window"
            data-settings-control={entry && settingsControlId(entry, "pollingWindow")}
            aria-describedby={pollingDescriptionId}
            type="number"
            inputMode="numeric"
            min={1}
            max={MAX_SESSION_POLLING_WINDOW_HOURS}
            step={1}
            placeholder="All"
            value={hoursDraft}
            onChange={(event) => updateHours(event.target.value)}
            onBlur={restoreHoursDraft}
            className="h-9 w-20"
          />
          <span className="text-sm text-muted-foreground">h</span>
        </SettingsFormRow>
        <SettingsFormRow
          label="Background and Goal sessions"
          description="Keep unread sessions with background work or a Goal in polling order. Sessions waiting for your answer still come first."
          descriptionId={backgroundDescriptionId}
        >
          <Switch
            data-settings-control={entry && settingsControlId(entry, "backgroundPolling")}
            aria-label="Deprioritize background and Goal sessions while polling"
            aria-describedby={backgroundDescriptionId}
            checked={preferences.deprioritizeBackgroundSessions}
            onCheckedChange={(enabled) =>
              writeSessionNavigationPreferences({
                ...preferences,
                deprioritizeBackgroundSessions: enabled,
              })
            }
            className="shrink-0"
          />
        </SettingsFormRow>
      </SettingsFormGrid>
    </section>
  );
}

export function OpenAtLatestSetting() {
  const preferences = useSessionNavigationPreferences();
  return (
    <SettingRow
      label="Open at latest"
      hint="Scroll to the bottom when switching sessions, including with Poll."
    >
      <Switch
        {...settingsControlProps(OPEN_AT_LATEST_ENTRY, "toggle")}
        checked={preferences.scrollToBottomOnSessionOpen}
        onCheckedChange={(enabled) =>
          writeSessionNavigationPreferences({
            ...preferences,
            scrollToBottomOnSessionOpen: enabled,
          })
        }
      />
    </SettingRow>
  );
}

export function AdvanceAfterSendSetting() {
  const preferences = useSessionNavigationPreferences();
  const mode: AdvanceAfterSendMode = preferences.advanceAfterSend ?? "off";
  return (
    <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
      <div className="min-w-0 flex-1">
        <SettingsEntryLabel
          entry={ADVANCE_AFTER_SEND_ENTRY}
          note="Jump to the next session needing attention after you send, using Poll order."
        />
      </div>
      <Select
        value={mode}
        onValueChange={(value) => {
          if (value !== "off" && value !== "phone" && value !== "everywhere") return;
          writeSessionNavigationPreferences({
            ...preferences,
            advanceAfterSend: value,
          });
        }}
        componentId="settings.general.advance_after_send"
        valueHasNoPii
      >
        <SelectTrigger
          {...settingsControlProps(ADVANCE_AFTER_SEND_ENTRY)}
          data-testid="advance-after-send-select"
          className="w-40 shrink-0"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent {...settingsOverlayProps(ADVANCE_AFTER_SEND_ENTRY)}>
          <SelectItem value="off">Off</SelectItem>
          <SelectItem value="phone">Phone only</SelectItem>
          <SelectItem value="everywhere">Everywhere</SelectItem>
        </SelectContent>
      </Select>
    </div>
  );
}

export function GoalMarkersSetting() {
  const preferences = useSessionNavigationPreferences();
  return (
    <SettingRow label={GOAL_MARKERS_ENTRY.label} hint={GOAL_MARKERS_ENTRY.description}>
      <Switch
        {...settingsControlProps(GOAL_MARKERS_ENTRY, "toggle")}
        checked={preferences.showGoalSessionMarkers}
        onCheckedChange={(enabled) =>
          writeSessionNavigationPreferences({ ...preferences, showGoalSessionMarkers: enabled })
        }
        className="shrink-0"
      />
    </SettingRow>
  );
}

/** Appearance preference shared by Mobile Web and both native phone shells. */
export function MobileSessionTitleSetting() {
  const preferences = useSessionNavigationPreferences();

  return (
    <div data-testid="mobile-session-title-setting">
      <SettingRow label={MOBILE_TITLE_ENTRY.label} hint={MOBILE_TITLE_ENTRY.description}>
        <Switch
          {...settingsControlProps(MOBILE_TITLE_ENTRY, "toggle")}
          checked={preferences.nativeMobileHeaderMode === "conversation-title"}
          onCheckedChange={(enabled) =>
            writeSessionNavigationPreferences({
              ...preferences,
              nativeMobileHeaderMode: enabled ? "conversation-title" : "server",
            })
          }
          className="shrink-0"
        />
      </SettingRow>
    </div>
  );
}
