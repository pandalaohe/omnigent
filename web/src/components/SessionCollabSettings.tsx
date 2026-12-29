import { useEffect, useRef, useState } from "react";

import { HostBadgeMark } from "@/components/AgentBadge";
import { NumericField, SettingRow } from "@/components/SettingsFields";
import { PeerReachSettings } from "@/components/PeerReachSettings";
import { Switch } from "@/components/ui/switch";
import { useHostBadgePreferences } from "@/hooks/useHostBadgePreferences";
import { useHostColorPreferences } from "@/hooks/useHostColorPreferences";
import { useHosts, type Host } from "@/hooks/useHosts";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import {
  AUTO_HOST_BADGE_PATTERN,
  isHostBadgeCustomized,
  patchHostBadge,
  resetHostBadgeAndColor,
  validateHostBadgeLabel,
} from "@/lib/hostBadgePreferences";
import {
  AUTO_HOST_COLOR,
  HOST_COLORS,
  hostDisplayName,
  resolveHostBadge,
  type HostBadgePattern,
  type HostBadgePreferences,
  type HostColorPreferences,
} from "@/lib/hostColors";
import { patchHostColor } from "@/lib/hostColorPreferences";
import { interfaceText } from "@/lib/interfaceText";
import { PEER_REACH_DEFAULTS, type PeerReachPreferences } from "@/lib/peerReach";
import {
  readPeerReachPreferences,
  readSessionCollabPreferences,
  savePeerReachPreferences,
  SESSION_COLLAB_CHANGED_EVENT,
  SESSION_COLLAB_BOUNDS,
  writeSessionCollabPreferences,
  type SessionCollabPreferences,
} from "@/lib/sessionCollabPreferences";
import { cn } from "@/lib/utils";
import { HOST_COLORS_ENTRY } from "@/pages/settings/search/catalog/appearance";
import { SESSION_PEER_REACH_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";

const HINTS = {
  enabled:
    "When off, peer collaboration tools are unavailable. Sessions can still manage their own direct children and schedule their own wake-ups.",
  openRate: "Opening sessions (including child sessions) faster than this rate is refused.",
  relayDepth:
    "A relay chain of messages between sessions longer than this is held until you release it.",
  pairRate: "Messages past this rate between one pair of sessions wait in a queue.",
  senderRate: "The same limit applied per sending session across all of its receivers.",
  duplicate:
    "An identical message on the same thread to the same session is dropped while the earlier copy is still undelivered, or inside this window.",
  undelivered: "A queued or held message not delivered within this time expires.",
  flowTimer:
    "Lets agents run multi-step timed flows. A session's own timed wake-ups remain available when this is off.",
};

/**
 * One host's colour picker: eight palette swatches and a reset back to the
 * automatic hash colour. Rows with no pick read "Automatic".
 */
const PATTERN_LABELS: Record<HostBadgePattern | typeof AUTO_HOST_BADGE_PATTERN, string> = {
  auto: interfaceText("hostBadgePatternAuto"),
  solid: interfaceText("hostBadgePatternSolid"),
  dashed: interfaceText("hostBadgePatternDashed"),
  dotted: interfaceText("hostBadgePatternDotted"),
  double: interfaceText("hostBadgePatternDouble"),
};

function patternButtonClass(active: boolean): string {
  return cn(
    "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
    active
      ? "border-foreground bg-muted font-medium text-foreground"
      : "border-border text-muted-foreground hover:bg-muted/60 hover:text-foreground",
  );
}

function PatternSwatch({ pattern }: { pattern: HostBadgePattern }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "inline-block size-2.5 rounded-full border-current",
        pattern === "double" ? "border-[3px]" : "border-[1.5px]",
      )}
      style={{ borderStyle: pattern }}
    />
  );
}

/**
 * One host's badge editor: palette swatches, border pattern, optional short
 * label, live preview, and a reset back to automatic defaults.
 */
function HostColorRow({
  host,
  hosts,
  preferences,
  badgePreferences,
}: {
  host: Host;
  hosts: readonly Host[];
  preferences: HostColorPreferences;
  badgePreferences: HostBadgePreferences;
}) {
  const storedColor = preferences[host.host_id];
  const selectedColor =
    storedColor === undefined || storedColor === AUTO_HOST_COLOR ? null : storedColor;
  const storedPattern = badgePreferences[host.host_id]?.pattern;
  const selectedPattern = storedPattern ?? AUTO_HOST_BADGE_PATTERN;
  const storedLabel = badgePreferences[host.host_id]?.label ?? "";
  const [draftLabel, setDraftLabel] = useState(storedLabel);
  const [labelError, setLabelError] = useState<string | null>(null);
  useEffect(() => {
    setDraftLabel(storedLabel);
    setLabelError(null);
  }, [storedLabel]);

  const name = hostDisplayName(host.host_id, host);
  const resolved = resolveHostBadge(host.host_id, name, hosts, preferences, badgePreferences);
  const customized = isHostBadgeCustomized(host.host_id, preferences, badgePreferences);

  const handleLabelChange = (value: string) => {
    setDraftLabel(value);
    const error = validateHostBadgeLabel(value);
    setLabelError(error);
    if (!error) {
      patchHostBadge(host.host_id, { label: value });
    }
  };

  return (
    <div
      className="flex flex-col gap-2 rounded-lg border border-border/60 bg-background/40 p-2.5"
      data-testid="host-color-row"
      data-host-id={host.host_id}
      data-settings-region-row
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <HostBadgeMark badge={resolved} data-testid="host-badge-preview" />
          <span className="min-w-0 wrap-anywhere text-sm font-medium text-foreground">{name}</span>
        </div>
        {!customized ? (
          <span className="shrink-0 text-right text-xs text-muted-foreground">Automatic</span>
        ) : (
          <button
            type="button"
            data-settings-row-action="reset"
            onClick={() => resetHostBadgeAndColor(host.host_id)}
            className="shrink-0 text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground"
          >
            Reset to automatic
          </button>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="flex flex-wrap items-center gap-1.5">
          {HOST_COLORS.map((entry) => (
            <button
              key={entry.key}
              type="button"
              aria-label={`${name} colour: ${entry.key}`}
              data-settings-row-action={entry.key}
              aria-pressed={selectedColor === entry.key}
              title={entry.key}
              onClick={() => patchHostColor(host.host_id, entry.key)}
              className={cn(
                "size-4 rounded-[4px] border border-black/10 focus-visible:outline-none focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ring",
                selectedColor === entry.key &&
                  "ring-2 ring-foreground ring-offset-1 ring-offset-card",
              )}
              style={{ backgroundColor: entry.hex }}
            />
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-1">
          <button
            type="button"
            aria-label={`${name} pattern: auto`}
            data-settings-row-action="pattern-auto"
            aria-pressed={selectedPattern === "auto"}
            onClick={() => patchHostBadge(host.host_id, { pattern: "auto" })}
            className={patternButtonClass(selectedPattern === "auto")}
          >
            <span>{PATTERN_LABELS.auto}</span>
          </button>
          <button
            type="button"
            aria-label={`${name} pattern: solid`}
            data-settings-row-action="pattern-solid"
            aria-pressed={selectedPattern === "solid"}
            onClick={() => patchHostBadge(host.host_id, { pattern: "solid" })}
            className={patternButtonClass(selectedPattern === "solid")}
          >
            <PatternSwatch pattern="solid" />
            <span>{PATTERN_LABELS.solid}</span>
          </button>
          <button
            type="button"
            aria-label={`${name} pattern: dashed`}
            data-settings-row-action="pattern-dashed"
            aria-pressed={selectedPattern === "dashed"}
            onClick={() => patchHostBadge(host.host_id, { pattern: "dashed" })}
            className={patternButtonClass(selectedPattern === "dashed")}
          >
            <PatternSwatch pattern="dashed" />
            <span>{PATTERN_LABELS.dashed}</span>
          </button>
          <button
            type="button"
            aria-label={`${name} pattern: dotted`}
            data-settings-row-action="pattern-dotted"
            aria-pressed={selectedPattern === "dotted"}
            onClick={() => patchHostBadge(host.host_id, { pattern: "dotted" })}
            className={patternButtonClass(selectedPattern === "dotted")}
          >
            <PatternSwatch pattern="dotted" />
            <span>{PATTERN_LABELS.dotted}</span>
          </button>
          <button
            type="button"
            aria-label={`${name} pattern: double`}
            data-settings-row-action="pattern-double"
            aria-pressed={selectedPattern === "double"}
            onClick={() => patchHostBadge(host.host_id, { pattern: "double" })}
            className={patternButtonClass(selectedPattern === "double")}
          >
            <PatternSwatch pattern="double" />
            <span>{PATTERN_LABELS.double}</span>
          </button>
        </div>

        <div className="flex items-center gap-1.5">
          <input
            type="text"
            value={draftLabel}
            maxLength={8}
            data-settings-row-field="label"
            aria-label={`${name} badge label`}
            placeholder={interfaceText("hostBadgeTextLabel")}
            onChange={(event) => handleLabelChange(event.target.value)}
            className={cn(
              "h-6 w-16 rounded border bg-background px-1 text-center text-xs text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring",
              labelError ? "border-destructive" : "border-border",
            )}
          />
        </div>
      </div>

      {labelError && (
        <p className="text-xs text-destructive" role="alert">
          {labelError}
        </p>
      )}
    </div>
  );
}

export function SessionCollabSettings({
  ordinaryOnly = false,
  reachReady = false,
}: {
  ordinaryOnly?: boolean;
  reachReady?: boolean;
}) {
  const preferences = useSessionCollabPreferences();
  const [reach, setReach] = useState(readPeerReachPreferences);
  const [reachPending, setReachPending] = useState(false);
  const [reachScopeChanged, setReachScopeChanged] = useState(false);
  const reachSaveSequence = useRef(0);
  const [reachError, setReachError] = useState<
    (Partial<PeerReachPreferences> & { enabled?: boolean }) | null
  >(null);
  useEffect(() => {
    const refresh = () => setReach(readPeerReachPreferences());
    window.addEventListener(SESSION_COLLAB_CHANGED_EVENT, refresh);
    window.addEventListener("storage", refresh);
    return () => {
      window.removeEventListener(SESSION_COLLAB_CHANGED_EVENT, refresh);
      window.removeEventListener("storage", refresh);
    };
  }, []);
  const saveReach = (patch: Partial<PeerReachPreferences> & { enabled?: boolean }) => {
    if (!reachReady && ("childPeerReach" in patch || "crossTreeInitiator" in patch)) return;
    const sequence = ++reachSaveSequence.current;
    setReachPending(true);
    setReachError(null);
    setReachScopeChanged(false);
    void savePeerReachPreferences(patch)
      .then(
        () => {
          if (reachSaveSequence.current === sequence) setReachError(null);
        },
        (error: unknown) => {
          if (reachSaveSequence.current !== sequence) return;
          if (error instanceof Error && error.message === "The account or server changed.") {
            setReachScopeChanged(true);
          } else {
            setReachError(patch);
          }
        },
      )
      .finally(() => {
        if (reachSaveSequence.current === sequence) setReachPending(false);
      });
  };
  const update = (patch: Partial<SessionCollabPreferences>) =>
    writeSessionCollabPreferences({ ...readSessionCollabPreferences(), ...patch });
  const disabled = !preferences.enabled;

  return (
    <div className="flex flex-col gap-3" data-testid="session-collab-settings">
      <div className="rounded-xl border border-border bg-card p-4">
        <SettingRow label="Enable session collaboration" hint={HINTS.enabled}>
          <Switch
            aria-label="Enable session collaboration"
            checked={preferences.enabled}
            disabled={reachPending}
            onCheckedChange={(enabled) => saveReach({ enabled })}
            className="shrink-0"
          />
        </SettingRow>
      </div>

      {!ordinaryOnly && (
        <>
          <h2 className="mt-3 text-ui font-medium">Opening sessions</h2>
          <div className="rounded-xl border border-border bg-card p-4">
            <SettingRow
              label="Session open/unarchive restrictions"
              hint="Sub-agent sessions: sessions with a parent cannot create, open or restore sessions. All agent sessions: also prevents any agent from restoring or messaging archived sessions. You can always restore sessions manually."
            >
              <select
                aria-label="Session open/unarchive restrictions"
                value={preferences.sessionRestrictions}
                onChange={(event) => {
                  const sessionRestrictions = event.target.value;
                  if (
                    sessionRestrictions === "off" ||
                    sessionRestrictions === "subagents" ||
                    sessionRestrictions === "all"
                  ) {
                    update({ sessionRestrictions });
                  }
                }}
                className="h-9 min-w-0 rounded-lg border border-input bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <option value="off">Off</option>
                <option value="subagents">Sub-agent sessions</option>
                <option value="all">All agent sessions</option>
              </select>
            </SettingRow>
          </div>
          <div className="rounded-xl border border-border bg-card p-4">
            <SettingRow label="Session open rate limit" hint={HINTS.openRate}>
              <NumericField
                ariaLabel="Session open rate limit"
                value={preferences.openRateCount}
                min={SESSION_COLLAB_BOUNDS.openRateCount.min}
                max={SESSION_COLLAB_BOUNDS.openRateCount.max}
                disabled={disabled}
                onCommit={(openRateCount) => update({ openRateCount })}
              />
              <span className="text-sm text-muted-foreground">sessions per</span>
              <NumericField
                ariaLabel="Session open rate window in minutes"
                value={preferences.openRateWindowSeconds / 60}
                min={SESSION_COLLAB_BOUNDS.openRateWindowSeconds.min / 60}
                max={SESSION_COLLAB_BOUNDS.openRateWindowSeconds.max / 60}
                disabled={disabled}
                onCommit={(minutes) => update({ openRateWindowSeconds: minutes * 60 })}
              />
              <span className="text-sm text-muted-foreground">min</span>
            </SettingRow>
          </div>
        </>
      )}
      <h2 className="mt-3 text-ui font-medium">{interfaceText("peerReachTitle")}</h2>
      <div className="rounded-xl border border-border bg-card p-4">
        <SettingsItem entry={SESSION_PEER_REACH_ENTRY}>
          {reach ? (
            <>
              <PeerReachSettings
                preferences={reach}
                disabled={disabled || reachPending || !reachReady}
                ordinaryOnly={ordinaryOnly}
                onChange={saveReach}
              />
              <button
                type="button"
                {...settingsControlProps(SESSION_PEER_REACH_ENTRY, "restoreDefault")}
                disabled={disabled || reachPending || !reachReady}
                onClick={() => saveReach(PEER_REACH_DEFAULTS)}
                className="mt-3 text-sm underline disabled:opacity-50"
              >
                {interfaceText("peerReachRestoreDefault")}
              </button>
            </>
          ) : (
            <p role="alert" className="text-sm text-destructive">
              {interfaceText("peerReachLoadFailed")}
            </p>
          )}
          {!reachReady && (
            <p className="mt-3 text-sm text-muted-foreground">
              {interfaceText("peerReachNotReady")}
            </p>
          )}
          {reachPending && (
            <p role="status" className="mt-2 text-sm text-muted-foreground">
              {interfaceText("peerReachSaving")}
            </p>
          )}
          {reachError && (
            <p role="alert" className="mt-2 text-sm text-destructive">
              {interfaceText("peerReachSaveFailed")}{" "}
              <button
                type="button"
                {...settingsControlProps(SESSION_PEER_REACH_ENTRY, "retry")}
                className="underline disabled:opacity-50"
                disabled={
                  !reachReady &&
                  ("childPeerReach" in reachError || "crossTreeInitiator" in reachError)
                }
                onClick={() => saveReach(reachError)}
              >
                {interfaceText("peerReachRetry")}
              </button>
            </p>
          )}
          {reachScopeChanged && (
            <p role="alert" className="mt-2 text-sm text-destructive">
              {interfaceText("peerReachScopeChanged")}
            </p>
          )}
        </SettingsItem>
        {!ordinaryOnly && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingRow label="Relay depth limit" hint={HINTS.relayDepth}>
              <NumericField
                ariaLabel="Relay depth limit"
                value={preferences.relayDepthMax}
                min={SESSION_COLLAB_BOUNDS.relayDepthMax.min}
                max={SESSION_COLLAB_BOUNDS.relayDepthMax.max}
                disabled={disabled}
                onCommit={(relayDepthMax) => update({ relayDepthMax })}
              />
              <span className="text-sm text-muted-foreground">hops</span>
            </SettingRow>

            <div className="mt-4 border-t border-border pt-4">
              <SettingRow label="Rate per session pair" hint={HINTS.pairRate}>
                <NumericField
                  ariaLabel="Rate per session pair"
                  value={preferences.pairRateCount}
                  min={SESSION_COLLAB_BOUNDS.pairRateCount.min}
                  max={SESSION_COLLAB_BOUNDS.pairRateCount.max}
                  disabled={disabled}
                  onCommit={(pairRateCount) => update({ pairRateCount })}
                />
                <span className="text-sm text-muted-foreground">messages per</span>
                <NumericField
                  ariaLabel="Session pair rate window in seconds"
                  value={preferences.pairRateWindowSeconds}
                  min={SESSION_COLLAB_BOUNDS.pairRateWindowSeconds.min}
                  max={SESSION_COLLAB_BOUNDS.pairRateWindowSeconds.max}
                  disabled={disabled}
                  onCommit={(pairRateWindowSeconds) => update({ pairRateWindowSeconds })}
                />
                <span className="text-sm text-muted-foreground">sec</span>
              </SettingRow>
            </div>

            <div className="mt-4 border-t border-border pt-4">
              <SettingRow label="Rate per sending session" hint={HINTS.senderRate}>
                <NumericField
                  ariaLabel="Rate per sending session"
                  value={preferences.senderRateCount}
                  min={SESSION_COLLAB_BOUNDS.senderRateCount.min}
                  max={SESSION_COLLAB_BOUNDS.senderRateCount.max}
                  disabled={disabled}
                  onCommit={(senderRateCount) => update({ senderRateCount })}
                />
                <span className="text-sm text-muted-foreground">messages per</span>
                <NumericField
                  ariaLabel="Sending session rate window in minutes"
                  value={preferences.senderRateWindowSeconds / 60}
                  min={SESSION_COLLAB_BOUNDS.senderRateWindowSeconds.min / 60}
                  max={SESSION_COLLAB_BOUNDS.senderRateWindowSeconds.max / 60}
                  disabled={disabled}
                  onCommit={(minutes) => update({ senderRateWindowSeconds: minutes * 60 })}
                />
                <span className="text-sm text-muted-foreground">min</span>
              </SettingRow>
            </div>

            <div className="mt-4 border-t border-border pt-4">
              <SettingRow label="Duplicate message window" hint={HINTS.duplicate}>
                <NumericField
                  ariaLabel="Duplicate message window in seconds"
                  value={preferences.duplicateWindowSeconds}
                  min={SESSION_COLLAB_BOUNDS.duplicateWindowSeconds.min}
                  max={SESSION_COLLAB_BOUNDS.duplicateWindowSeconds.max}
                  disabled={disabled}
                  onCommit={(duplicateWindowSeconds) => update({ duplicateWindowSeconds })}
                />
                <span className="text-sm text-muted-foreground">sec</span>
              </SettingRow>
            </div>

            <div className="mt-4 border-t border-border pt-4">
              <SettingRow label="Undelivered message lifetime" hint={HINTS.undelivered}>
                <NumericField
                  ariaLabel="Undelivered message lifetime in minutes"
                  value={preferences.undeliveredTtlSeconds / 60}
                  min={SESSION_COLLAB_BOUNDS.undeliveredTtlSeconds.min / 60}
                  max={SESSION_COLLAB_BOUNDS.undeliveredTtlSeconds.max / 60}
                  disabled={disabled}
                  onCommit={(minutes) => update({ undeliveredTtlSeconds: minutes * 60 })}
                />
                <span className="text-sm text-muted-foreground">min</span>
              </SettingRow>
            </div>
          </div>
        )}
      </div>

      {!ordinaryOnly && (
        <>
          <h2 className="mt-3 text-ui font-medium">Timed flows</h2>
          <div className="rounded-xl border border-border bg-card p-4">
            <SettingRow label="Timed flows" hint={HINTS.flowTimer}>
              <Switch
                aria-label="Timed flows"
                checked={preferences.flowTimerEnabled}
                disabled={disabled}
                onCheckedChange={(flowTimerEnabled) => update({ flowTimerEnabled })}
                className="shrink-0"
              />
            </SettingRow>
          </div>
        </>
      )}
    </div>
  );
}

export function HostColorsSettings() {
  const { data: hosts } = useHosts();
  const preferences = useHostColorPreferences();
  const badgePreferences = useHostBadgePreferences();
  return (
    <div data-testid="host-colors-settings">
      <p className="mb-1 text-ui text-foreground">{HOST_COLORS_ENTRY.label}</p>
      <p className="mb-3 text-sm text-muted-foreground">{HOST_COLORS_ENTRY.description}</p>
      {hosts && hosts.length > 0 ? (
        <SettingsDataRegion
          entry={HOST_COLORS_ENTRY}
          region="hosts"
          className="flex flex-col gap-3"
        >
          {hosts.map((host) => (
            <HostColorRow
              key={host.host_id}
              host={host}
              hosts={hosts}
              preferences={preferences}
              badgePreferences={badgePreferences}
            />
          ))}
        </SettingsDataRegion>
      ) : (
        <p className="text-sm text-muted-foreground">No hosts are connected yet.</p>
      )}
    </div>
  );
}
