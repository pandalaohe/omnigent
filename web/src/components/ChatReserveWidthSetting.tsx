import { useSyncExternalStore } from "react";
import { NumericField, SettingRow } from "@/components/SettingsFields";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { PANEL_KIND_LABELS, PANEL_KINDS, type PanelKind } from "@/lib/panelKind";
import { REMEMBERED_PANEL_WIDTHS_ENTRY } from "@/pages/settings/search/catalog/appearance";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";
import {
  CHAT_RESERVE_DEFAULT_PX,
  CHAT_RESERVE_MAX_PX,
  CHAT_RESERVE_MIN_PX,
  getPanelSizePreferencesSnapshot,
  type PanelSizePreferences,
  readInlinePanelChatReserveWidth,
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
  const wideDragWidth = prefs.widePanelDragWidthPx;
  const canReset = count > 0 || hasLegacyInline || wideDragWidth !== undefined;

  return (
    <SettingRow
      label={REMEMBERED_PANEL_WIDTHS_ENTRY.label}
      hint={REMEMBERED_PANEL_WIDTHS_ENTRY.description}
    >
      <Popover>
        <PopoverTrigger asChild>
          <Button
            {...settingsControlProps(REMEMBERED_PANEL_WIDTHS_ENTRY, "view")}
            type="button"
            variant="outline"
            size="sm"
            data-testid="remembered-panel-widths-trigger"
          >
            {wideDragWidth !== undefined
              ? "View widths"
              : count === 1
                ? "1 kind"
                : `${count} kinds`}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          {...settingsOverlayProps(REMEMBERED_PANEL_WIDTHS_ENTRY, "view")}
          align="end"
          className="w-64"
        >
          <div className="text-xs font-medium text-foreground">Remembered panel widths</div>
          {entries.length === 0 && wideDragWidth === undefined ? (
            <p className="text-xs text-muted-foreground">No per-kind widths saved yet.</p>
          ) : (
            <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-xs">
              {entries.map(([kind, px]) => (
                <div key={kind} className="contents">
                  <dt className="text-muted-foreground">{PANEL_KIND_LABELS[kind]}</dt>
                  <dd className="text-right font-mono tabular-nums text-foreground">{px} px</dd>
                </div>
              ))}
              {wideDragWidth !== undefined && (
                <>
                  <dt className="text-muted-foreground">Wide panel drag</dt>
                  <dd className="text-right font-mono tabular-nums text-foreground">
                    {wideDragWidth} px
                  </dd>
                </>
              )}
            </dl>
          )}
        </PopoverContent>
      </Popover>
      <Button
        {...settingsControlProps(REMEMBERED_PANEL_WIDTHS_ENTRY, "reset")}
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
