import { useEffect, useState } from "react";

import { useApprovalTimeoutPreferences } from "@/hooks/useApprovalTimeoutPreferences";
import {
  MAX_APPROVAL_TIMEOUT_MINUTES,
  MIN_APPROVAL_TIMEOUT_MINUTES,
  writeApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import { Input } from "@/components/ui/input";
import { interfaceText } from "@/lib/interfaceText";
import { Switch } from "@/components/ui/switch";
import { SettingRow } from "@/components/SettingsFields";
import { APPROVAL_TIMEOUT_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

export function ApprovalTimeoutSettings() {
  const preferences = useApprovalTimeoutPreferences();
  const [minutesDraft, setMinutesDraft] = useState(preferences.timeoutMinutes.toString());

  useEffect(() => {
    setMinutesDraft(preferences.timeoutMinutes.toString());
  }, [preferences.timeoutMinutes]);

  const updateMinutes = (value: string) => {
    setMinutesDraft(value);
    if (!/^\d+$/.test(value)) return;
    const minutes = Number(value);
    if (minutes < MIN_APPROVAL_TIMEOUT_MINUTES || minutes > MAX_APPROVAL_TIMEOUT_MINUTES) return;
    writeApprovalTimeoutPreferences({ ...preferences, timeoutMinutes: minutes });
  };

  const restoreMinutesDraft = () => {
    setMinutesDraft(preferences.timeoutMinutes.toString());
  };

  return (
    <section className="flex flex-col" data-testid="approval-timeout-settings">
      <SettingRow
        label={interfaceText("approvalTimeoutLabel")}
        note={preferences.asyncApprovals ? interfaceText("approvalTimeoutNoteAsyncOff") : null}
      >
        <Input
          id="approval-timeout-minutes"
          {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "minutes")}
          type="number"
          inputMode="numeric"
          min={MIN_APPROVAL_TIMEOUT_MINUTES}
          max={MAX_APPROVAL_TIMEOUT_MINUTES}
          step={1}
          value={minutesDraft}
          onChange={(event) => updateMinutes(event.target.value)}
          onBlur={restoreMinutesDraft}
          className="h-9 w-20"
        />
        <span className="text-sm text-muted-foreground">
          {interfaceText("approvalTimeoutMinutesUnit")}
        </span>
      </SettingRow>
      <div className="mt-5 border-t border-border pt-5">
        <SettingRow
          label={interfaceText("approvalTimeoutStopLabel")}
          hint={interfaceText("approvalTimeoutStopHint")}
        >
          <Switch
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "stop")}
            checked={preferences.stopTurn}
            onCheckedChange={(enabled) =>
              writeApprovalTimeoutPreferences({ ...preferences, stopTurn: enabled })
            }
            className="shrink-0"
          />
        </SettingRow>
      </div>
      <div className="mt-5 border-t border-border pt-5">
        <SettingRow
          label={interfaceText("approvalTimeoutAsyncLabel")}
          hint={interfaceText("approvalTimeoutAsyncHint")}
        >
          <Switch
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "async")}
            checked={preferences.asyncApprovals}
            onCheckedChange={(enabled) =>
              writeApprovalTimeoutPreferences({ ...preferences, asyncApprovals: enabled })
            }
            className="shrink-0"
          />
        </SettingRow>
      </div>
    </section>
  );
}
