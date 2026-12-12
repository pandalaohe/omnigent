import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { SettingRow } from "@/components/SettingsFields";
import { useSoundAlertPreferences } from "@/hooks/useSoundAlertPreferences";
import { isNativeShell, listNativeSystemSounds } from "@/lib/nativeBridge";
import { getSoundDeviceId, soundDeviceLabel } from "@/lib/soundDevice";
import {
  BUILTIN_SOUNDS,
  SOUND_LEVELS,
  isSoundLevelEnabled,
  writeSoundAlertDevicePreferences,
  writeSoundAlertPreferences,
  type BuiltinSoundId,
  type SoundAlertDevicePreferences,
  type SoundAlertLevelPreferences,
  type SoundAlertQuietHours,
  type SoundLevel,
} from "@/lib/soundAlertPreferences";
import { isAudioLocked, playLevel, subscribeAudioLock } from "@/lib/soundPlayer";
import {
  SOUND_ALERTS_ENTRY,
  SOUND_ALERT_LEVEL_LABELS as LEVEL_LABELS,
} from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsOwner,
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";

// Distinguishes a device-local system-sound override from a built-in id in the
// level Select's value space.
const SYSTEM_SOUND_PREFIX = "system:";

function useAudioLocked(): boolean {
  const [locked, setLocked] = useState(isAudioLocked);
  useEffect(() => subscribeAudioLock(() => setLocked(isAudioLocked())), []);
  return locked;
}

/**
 * One-line unlock hint for outside Settings (the sidebar's list footer).
 * Hidden once audio unlocks, in a native shell, or when nothing would play.
 */
export function SoundAlertsLockedHint() {
  const audioLocked = useAudioLocked();
  const { account, device } = useSoundAlertPreferences();
  const anyLevelEnabled = SOUND_LEVELS.some((level) => isSoundLevelEnabled(account, level));
  if (!audioLocked || isNativeShell() || !device.enabled || !anyLevelEnabled) return null;
  return (
    <p className="px-2 py-1 text-ui text-muted-foreground" data-testid="sound-alerts-locked-hint">
      Click anywhere in the app to enable sounds.
    </p>
  );
}

export function SoundAlertSettings() {
  const { account, device } = useSoundAlertPreferences();
  const audioLocked = useAudioLocked();
  const deviceId = getSoundDeviceId();
  const deviceLabel = soundDeviceLabel();
  const isPrimaryDevice = account.primaryDeviceId === deviceId;
  const [systemSounds, setSystemSounds] = useState<string[]>([]);

  // System sounds exist only inside a native shell; the list arrives async.
  useEffect(() => {
    if (!isNativeShell()) return;
    let cancelled = false;
    void listNativeSystemSounds().then((names) => {
      if (!cancelled) setSystemSounds(names);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const updateLevel = (level: SoundLevel, patch: Partial<SoundAlertLevelPreferences>) =>
    writeSoundAlertPreferences({
      ...account,
      levels: { ...account.levels, [level]: { ...account.levels[level], ...patch } },
    });
  const updateQuietHours = (patch: Partial<SoundAlertQuietHours>) =>
    writeSoundAlertPreferences({ ...account, quietHours: { ...account.quietHours, ...patch } });
  const updateDevice = (patch: Partial<SoundAlertDevicePreferences>) =>
    writeSoundAlertDevicePreferences({ ...device, ...patch });

  const soundValue = (level: SoundLevel): string => {
    const override = device.systemSounds[level];
    return override ? `${SYSTEM_SOUND_PREFIX}${override}` : account.levels[level].sound;
  };

  const chooseSound = (level: SoundLevel, value: string) => {
    if (value.startsWith(SYSTEM_SOUND_PREFIX)) {
      const name = value.slice(SYSTEM_SOUND_PREFIX.length);
      if (!name) return;
      updateDevice({ systemSounds: { ...device.systemSounds, [level]: name } });
      return;
    }
    // A built-in choice clears this level's device override.
    const nextSystemSounds: Partial<Record<SoundLevel, string>> = {};
    for (const other of SOUND_LEVELS) {
      const override = device.systemSounds[other];
      if (other !== level && override) nextSystemSounds[other] = override;
    }
    updateDevice({ systemSounds: nextSystemSounds });
    updateLevel(level, { sound: value as BuiltinSoundId });
  };
  const soundOptions = [
    ...BUILTIN_SOUNDS.map((sound) => ({ key: sound.id, label: sound.label })),
    ...systemSounds.map((name) => ({
      key: `${SYSTEM_SOUND_PREFIX}${name}`,
      label: name,
      description: "System sound",
    })),
  ];
  const soundChoices = (level: SoundLevel) => (
    <Combobox
      mode="select"
      options={soundOptions}
      value={soundValue(level)}
      onValueChange={(value) => chooseSound(level, value)}
      aria-label={`${LEVEL_LABELS[level]} sound`}
      settingsRuntimeName={LEVEL_LABELS[level]}
      className="h-auto w-full rounded-none! bg-transparent p-0"
    />
  );
  const soundPickers = {
    done: (
      <SettingsOwner entry={SOUND_ALERTS_ENTRY} part="doneSound">
        {soundChoices("done")}
      </SettingsOwner>
    ),
    error: (
      <SettingsOwner entry={SOUND_ALERTS_ENTRY} part="errorSound">
        {soundChoices("error")}
      </SettingsOwner>
    ),
    needs_response: (
      <SettingsOwner entry={SOUND_ALERTS_ENTRY} part="needs_responseSound">
        {soundChoices("needs_response")}
      </SettingsOwner>
    ),
  } satisfies Record<SoundLevel, React.ReactNode>;

  return (
    <div className="flex flex-col gap-3" data-testid="sound-alert-settings">
      <SettingRow label="Play sounds on this device">
        <Switch
          {...settingsControlProps(SOUND_ALERTS_ENTRY, "enabled")}
          checked={device.enabled}
          onCheckedChange={(enabled) => updateDevice({ enabled })}
        />
      </SettingRow>

      <SettingRow label="Volume" indent={1}>
        <input
          type="range"
          min={0}
          max={100}
          step={1}
          {...settingsControlProps(SOUND_ALERTS_ENTRY, "volume")}
          value={Math.round(device.volume * 100)}
          onChange={(event) => updateDevice({ volume: Number(event.target.value) / 100 })}
          className="h-2 w-40 cursor-pointer accent-primary"
        />
        <span className="w-10 text-right text-sm tabular-nums text-muted-foreground">
          {Math.round(device.volume * 100)}%
        </span>
      </SettingRow>

      <div className="border-t border-border pt-3">
        <SettingRow
          label="Primary device"
          hint="Plays when none of your devices was used in the last 5 minutes."
        >
          {isPrimaryDevice ? (
            <span
              className="text-sm text-muted-foreground"
              data-testid="sound-alert-primary-device"
            >
              This device ({deviceLabel}) is the primary device
            </span>
          ) : (
            <Button
              {...settingsControlProps(SOUND_ALERTS_ENTRY, "primary")}
              type="button"
              variant="outline"
              size="sm"
              data-testid="sound-alert-make-primary"
              onClick={() => writeSoundAlertPreferences({ ...account, primaryDeviceId: deviceId })}
            >
              Make this the primary device
            </Button>
          )}
        </SettingRow>
      </div>

      {SOUND_LEVELS.map((level) => (
        <div key={level} className="border-t border-border pt-3">
          <SettingRow label={LEVEL_LABELS[level]}>
            <Switch
              {...settingsControlProps(SOUND_ALERTS_ENTRY, `${level}Play`)}
              data-testid={`sound-alert-level-${level}`}
              checked={isSoundLevelEnabled(account, level)}
              onCheckedChange={(enabled) => updateLevel(level, { enabled })}
            />
            <div className="flex items-center gap-2">
              {soundOptions.length > COMBOBOX_OPTION_THRESHOLD ? (
                <div data-testid={`sound-alert-sound-${level}`} className="w-32">
                  {soundPickers[level]}
                </div>
              ) : (
                <Select
                  value={soundValue(level)}
                  onValueChange={(value) => chooseSound(level, value)}
                >
                  <SelectTrigger
                    {...settingsControlProps(SOUND_ALERTS_ENTRY, `${level}Sound`)}
                    data-testid={`sound-alert-sound-${level}`}
                    className="w-32"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent {...settingsOverlayProps(SOUND_ALERTS_ENTRY, `${level}Sound`)}>
                    {BUILTIN_SOUNDS.map((sound) => (
                      <SelectItem key={sound.id} value={sound.id}>
                        {sound.label}
                      </SelectItem>
                    ))}
                    {systemSounds.length > 0 && (
                      <SelectGroup>
                        <SelectLabel>System sounds</SelectLabel>
                        {systemSounds.map((name) => (
                          <SelectItem
                            {...settingsRuntimeChoiceProps(SOUND_ALERTS_ENTRY, `${level}Sound`)}
                            key={`system:${name}`}
                            value={`${SYSTEM_SOUND_PREFIX}${name}`}
                          >
                            {name}
                          </SelectItem>
                        ))}
                      </SelectGroup>
                    )}
                  </SelectContent>
                </Select>
              )}
              <Button
                {...settingsControlProps(SOUND_ALERTS_ENTRY, `${level}Preview`)}
                type="button"
                variant="outline"
                size="sm"
                onClick={() =>
                  // The click is a user gesture: unlock before playing so the
                  // first preview in a fresh tab is audible.
                  void playLevel(level, account, device, { resume: true })
                }
              >
                Preview sound
              </Button>
            </div>
          </SettingRow>
        </div>
      ))}

      <div className="border-t border-border pt-3">
        <SettingRow
          label="Done sound during background work"
          hint="Play the done sound for an unread message while background work is still active."
        >
          <Switch
            {...settingsControlProps(SOUND_ALERTS_ENTRY, "backgroundDone")}
            checked={account.soundDotWhileBackground}
            onCheckedChange={(soundDotWhileBackground) =>
              writeSoundAlertPreferences({ ...account, soundDotWhileBackground })
            }
          />
        </SettingRow>
      </div>

      {systemSounds.length > 0 && (
        <p className="text-sm text-muted-foreground" data-testid="sound-alert-system-sounds-hint">
          System sounds apply to this device only.
        </p>
      )}

      <div className="border-t border-border pt-3">
        <SettingRow label="Quiet hours">
          <Switch
            {...settingsControlProps(SOUND_ALERTS_ENTRY, "quiet")}
            checked={account.quietHours.enabled}
            onCheckedChange={(enabled) => updateQuietHours({ enabled })}
          />
          <div className="flex items-center gap-2">
            <Input
              type="time"
              {...settingsControlProps(SOUND_ALERTS_ENTRY, "quietStart")}
              className="w-28"
              value={account.quietHours.start}
              onChange={(event) =>
                updateQuietHours({ start: event.target.value || account.quietHours.start })
              }
            />
            <span className="text-sm text-muted-foreground">to</span>
            <Input
              type="time"
              {...settingsControlProps(SOUND_ALERTS_ENTRY, "quietEnd")}
              className="w-28"
              value={account.quietHours.end}
              onChange={(event) =>
                updateQuietHours({ end: event.target.value || account.quietHours.end })
              }
            />
          </div>
        </SettingRow>
      </div>

      {account.mutedSessionIds.length > 0 && (
        <div
          className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3"
          data-testid="sound-alert-muted-sessions"
        >
          <span className="text-sm text-muted-foreground">
            {account.mutedSessionIds.length} muted{" "}
            {account.mutedSessionIds.length === 1 ? "session" : "sessions"}
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            {...settingsControlProps(SOUND_ALERTS_ENTRY, "unmute")}
            data-testid="sound-alert-unmute-all"
            onClick={() => writeSoundAlertPreferences({ ...account, mutedSessionIds: [] })}
          >
            Unmute all
          </Button>
        </div>
      )}

      {audioLocked && !isNativeShell() && (
        <p className="text-sm text-muted-foreground">Click anywhere in the app to enable sounds.</p>
      )}
    </div>
  );
}
