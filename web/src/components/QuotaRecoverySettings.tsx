import { useEffect, useState } from "react";
import { SettingRow } from "@/components/SettingsFields";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  CHILD_IDLE_CHANGED_EVENT,
  CHILD_IDLE_STORAGE_KEY,
  readChildIdlePreferences,
  saveChildIdlePreferences,
} from "@/lib/childIdlePreferences";
import { USER_PREFERENCES_PATCH_REJECTED_EVENT } from "@/lib/userPreferencesSync";

export function QuotaRecoverySettings() {
  const [report, setReport] = useState(() => readChildIdlePreferences().quotaReportToMother);
  const [hours, setHours] = useState(() => String(readChildIdlePreferences().quotaMaxWaitHours));
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();

  useEffect(() => {
    const refresh = () => {
      const prefs = readChildIdlePreferences();
      setReport(prefs.quotaReportToMother);
      setHours(String(prefs.quotaMaxWaitHours));
    };
    const storage = (event: StorageEvent) => {
      if (event.key === CHILD_IDLE_STORAGE_KEY || event.key === null) refresh();
    };
    const rejected = (event: Event) => {
      if ((event as CustomEvent<{ namespace?: string }>).detail?.namespace === "child_idle") {
        setSaved(false);
        setError("The server rejected the settings. Review the values and save again.");
      }
    };
    window.addEventListener(CHILD_IDLE_CHANGED_EVENT, refresh);
    window.addEventListener("storage", storage);
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
    return () => {
      window.removeEventListener(CHILD_IDLE_CHANGED_EVENT, refresh);
      window.removeEventListener("storage", storage);
      window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
    };
  }, []);

  const save = async () => {
    const value = Number(hours);
    if (!/^\d+$/.test(hours.trim()) || !Number.isInteger(value) || value < 1 || value > 168) {
      setError("Enter a whole number from 1 to 168 hours.");
      setSaved(false);
      return;
    }
    setError(undefined);
    setSaved(false);
    setSaving(true);
    try {
      await saveChildIdlePreferences({
        ...readChildIdlePreferences(),
        quotaReportToMother: report,
        quotaMaxWaitHours: value,
      });
      setSaved(true);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not confirm quota settings.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section aria-label="Quota recovery" className="space-y-4 border-t border-border pt-4">
      <h3 className="text-ui font-semibold">Quota recovery</h3>
      <SettingRow
        label="Report quota stops to the parent"
        hint="When off, the child waits for a confirmed reset and continues in the same session. Long or unknown waits still go to the parent, if present."
      >
        <Switch
          aria-label="Report quota stops to the parent"
          checked={report}
          disabled={saving}
          onCheckedChange={(checked) => {
            setReport(checked);
            setSaved(false);
          }}
        />
      </SettingRow>
      <SettingRow
        label="Maximum automatic wait"
        hint="Applies whenever a session waits on its own."
      >
        <Input
          aria-label="Maximum automatic wait"
          className="h-9 w-20"
          inputMode="numeric"
          disabled={saving}
          value={hours}
          onChange={(event) => {
            setHours(event.target.value);
            setError(undefined);
            setSaved(false);
          }}
        />
        <span className="text-sm text-muted-foreground">hours</span>
      </SettingRow>
      <div className="flex flex-wrap items-center gap-3">
        <Button type="button" disabled={saving} onClick={() => void save()}>
          {saving ? "Saving quota settings…" : "Save quota settings"}
        </Button>
        {saved && (
          <span role="status" className="text-sm text-muted-foreground">
            Saved quota preferences.
          </span>
        )}
        {error && (
          <span role="alert" className="text-sm text-destructive">
            {error}
          </span>
        )}
      </div>
    </section>
  );
}
