import { useSyncExternalStore } from "react";
import { NumericField, SettingRow } from "@/components/SettingsFields";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { PANEL_KIND_LABELS, PANEL_KINDS, type PanelKind } from "@/lib/panelKind";
import {
  CHAT_PREFERRED_DEFAULT_PX,
  CHAT_PREFERRED_MAX_PX,
  CHAT_PREFERRED_MIN_PX,
  CHAT_RESERVE_DEFAULT_PX,
  CHAT_RESERVE_MAX_PX,
  CHAT_RESERVE_MIN_PX,
  getPanelSizePreferencesSnapshot,
  type PanelSizePreferences,
  readInlinePanelChatReserveWidth,
  readStoredChatPreferredWidth,
  resetInlinePanelWidths,
  subscribePanelSizePreferences,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";

const EMPTY_PREFS: PanelSizePreferences = {};

export function ChatReserveWidthSetting() {
  const value = useSyncExternalStore(
    subscribePanelSizePreferences,
    readInlinePanelChatReserveWidth,
    () => CHAT_RESERVE_DEFAULT_PX,
  );
  return (
    <SettingRow
      label="Chat minimum width"
      hint="Minimum width kept for chat when the right panel widens automatically on this device. Manual drags can still narrow chat down to 480 px."
    >
      <NumericField
        value={value}
        min={CHAT_RESERVE_MIN_PX}
        max={CHAT_RESERVE_MAX_PX}
        ariaLabel="Chat minimum width"
        disabled={false}
        onCommit={(width) => writePanelSizePreference("inlinePanelChatReserveWidthPx", width)}
      />
      <span className="text-xs text-muted-foreground">px</span>
      <Button
        variant="ghost"
        size="sm"
        disabled={value === CHAT_RESERVE_DEFAULT_PX}
        onClick={() => writePanelSizePreference("inlinePanelChatReserveWidthPx", null)}
      >
        Reset
      </Button>
    </SettingRow>
  );
}

export function ChatPreferredWidthSetting() {
  const value = useSyncExternalStore(
    subscribePanelSizePreferences,
    readStoredChatPreferredWidth,
    () => CHAT_PREFERRED_DEFAULT_PX,
  );
  const minimum = useSyncExternalStore(
    subscribePanelSizePreferences,
    readInlinePanelChatReserveWidth,
    () => CHAT_RESERVE_DEFAULT_PX,
  );
  return (
    <div className="space-y-1.5">
      <SettingRow
        label="Chat preferred width"
        hint="Width returned to chat when wide content closes, and kept when the desktop window grows."
      >
        <NumericField
          value={value}
          min={CHAT_PREFERRED_MIN_PX}
          max={CHAT_PREFERRED_MAX_PX}
          ariaLabel="Chat preferred width"
          disabled={false}
          onCommit={(width) => writePanelSizePreference("chatPreferredWidthPx", width)}
        />
        <span className="text-xs text-muted-foreground">px</span>
        <Button
          variant="ghost"
          size="sm"
          disabled={value === CHAT_PREFERRED_DEFAULT_PX}
          onClick={() => writePanelSizePreference("chatPreferredWidthPx", null)}
        >
          Reset
        </Button>
      </SettingRow>
      {value < minimum && (
        <p className="text-xs text-muted-foreground">
          Effective preferred width is {minimum} px until it is at least the chat minimum width.
        </p>
      )}
    </div>
  );
}

export function RememberedPanelWidthsSetting() {
  const prefs = useSyncExternalStore(
    subscribePanelSizePreferences,
    getPanelSizePreferencesSnapshot,
    () => EMPTY_PREFS,
  );
  const kindMap = prefs.inlinePanelKindWidthsPx ?? {};
  const entries = PANEL_KINDS.filter((kind): kind is PanelKind => kindMap[kind] !== undefined).map(
    (kind) => [kind, kindMap[kind]!] as const,
  );
  const hasLegacyInline =
    prefs.inlinePanelWidthPx !== undefined ||
    prefs.inlinePanelWideWidthPx !== undefined ||
    prefs.inlinePanelBrowserWidthPx !== undefined;
  const count = entries.length;
  const canReset = count > 0 || hasLegacyInline;

  return (
    <SettingRow
      label="Remembered panel widths"
      hint="Widths saved by dragging each right-panel content kind on this device."
    >
      <Popover>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="remembered-panel-widths-trigger"
          >
            {count === 1 ? "1 kind" : `${count} kinds`}
          </Button>
        </PopoverTrigger>
        <PopoverContent align="end" className="w-64">
          <div className="text-xs font-medium text-foreground">Remembered panel widths</div>
          {entries.length === 0 ? (
            <p className="text-xs text-muted-foreground">No per-kind widths saved yet.</p>
          ) : (
            <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-xs">
              {entries.map(([kind, px]) => (
                <div key={kind} className="contents">
                  <dt className="text-muted-foreground">{PANEL_KIND_LABELS[kind]}</dt>
                  <dd className="text-right font-mono tabular-nums text-foreground">{px} px</dd>
                </div>
              ))}
            </dl>
          )}
        </PopoverContent>
      </Popover>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        disabled={!canReset}
        data-testid="reset-remembered-panel-widths"
        onClick={() => resetInlinePanelWidths()}
      >
        Reset
      </Button>
    </SettingRow>
  );
}
