import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { X } from "lucide-react";
import { NumericField, SettingRow } from "@/components/SettingsFields";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { getInlinePanelEditableBounds } from "@/hooks/useResizableInlinePanel";
import { PANEL_KIND_LABELS, PANEL_KINDS, type PanelKind } from "@/lib/panelKind";
import { REMEMBERED_PANEL_WIDTHS_ENTRY } from "@/pages/settings/search/catalog/appearance";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  CHAT_RESERVE_DEFAULT_PX,
  CHAT_RESERVE_MAX_PX,
  CHAT_RESERVE_MIN_PX,
  getPanelSizePreferencesSnapshot,
  type PanelSizePreferences,
  readInlinePanelChatReserveWidth,
  resetInlinePanelWidths,
  subscribePanelSizePreferences,
  writePanelKindWidth,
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

type RememberedWidthRowItem =
  | { id: PanelKind; label: string; px: number; kind: PanelKind }
  | { id: "wide-drag"; label: string; px: number; kind: null };

function RememberedWidthRow({
  row,
  min,
  max,
  onCommit,
  onReject,
  onClearError,
  onClear,
}: {
  row: RememberedWidthRowItem;
  min: number;
  max: number;
  onCommit: (row: RememberedWidthRowItem, px: number) => void;
  onReject: (reason: string) => void;
  onClearError: () => void;
  onClear: (row: RememberedWidthRowItem) => void;
}) {
  const savedText = row.px.toString();
  const [draft, setDraft] = useState(savedText);
  const cancelingRef = useRef(false);

  useEffect(() => {
    setDraft(savedText);
  }, [savedText]);

  const commitDraft = (rawValue: string) => {
    const trimmed = rawValue.trim();
    if (trimmed === "") {
      setDraft(savedText);
      return;
    }
    if (!/^-?\d+$/.test(trimmed)) {
      setDraft(savedText);
      onReject(
        `Width for ${row.label} must be a whole number (${min}–${max} px). Kept ${row.px} px.`,
      );
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isSafeInteger(parsed) || parsed < min || parsed > max) {
      setDraft(savedText);
      onReject(`Width for ${row.label} must be between ${min} and ${max} px. Kept ${row.px} px.`);
      return;
    }
    onClearError();
    if (parsed !== row.px) {
      onCommit(row, parsed);
    } else {
      setDraft(savedText);
    }
  };

  return (
    <div data-settings-region-row className="flex items-center gap-2 text-xs">
      <span className="min-w-0 flex-1 truncate text-muted-foreground">{row.label}</span>
      <Input
        type="number"
        inputMode="numeric"
        min={min}
        max={max}
        step={1}
        data-settings-row-field="width"
        aria-label={`${row.label} width in pixels`}
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            commitDraft(draft);
          } else if (event.key === "Escape" && draft !== savedText) {
            cancelingRef.current = true;
            setDraft(savedText);
            onClearError();
            event.stopPropagation();
          }
        }}
        onBlur={() => {
          if (cancelingRef.current) {
            cancelingRef.current = false;
            return;
          }
          commitDraft(draft);
        }}
        className="h-7 w-20 text-right font-mono tabular-nums"
      />
      <span className="shrink-0 text-muted-foreground">px</span>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        data-settings-row-action="clear"
        aria-label={`Clear ${row.label} width`}
        title={`Clear ${row.label} width`}
        onClick={() => onClear(row)}
      >
        <X className="size-3.5" aria-hidden="true" />
      </Button>
    </div>
  );
}

export function RememberedPanelWidthsSetting() {
  const prefs = useSyncExternalStore(
    subscribePanelSizePreferences,
    getPanelSizePreferencesSnapshot,
    () => EMPTY_PREFS,
  );
  const [error, setError] = useState<string | null>(null);
  const popoverBodyRef = useRef<HTMLDivElement>(null);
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
  const rows: RememberedWidthRowItem[] = [
    ...entries.map(([kind, px]) => ({
      id: kind,
      label: PANEL_KIND_LABELS[kind],
      px,
      kind,
    })),
    ...(wideDragWidth !== undefined
      ? [
          {
            id: "wide-drag" as const,
            label: "Wide panel drag",
            px: wideDragWidth,
            kind: null,
          },
        ]
      : []),
  ];
  const { min, max } = getInlinePanelEditableBounds();

  return (
    <SettingRow
      label={REMEMBERED_PANEL_WIDTHS_ENTRY.label}
      hint={REMEMBERED_PANEL_WIDTHS_ENTRY.description}
    >
      <Popover
        onOpenChange={(open) => {
          if (!open) setError(null);
        }}
      >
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
          className="w-80 max-w-[calc(100vw-2rem)]"
        >
          <div ref={popoverBodyRef} tabIndex={-1} className="flex flex-col gap-2.5 outline-none">
            <div className="text-xs font-medium text-foreground">Remembered panel widths</div>
            {rows.length === 0 ? (
              <p className="text-xs text-muted-foreground">No per-kind widths saved yet.</p>
            ) : (
              <SettingsDataRegion
                entry={REMEMBERED_PANEL_WIDTHS_ENTRY}
                region="widths"
                className="flex flex-col gap-1.5"
              >
                {rows.map((row) => (
                  <RememberedWidthRow
                    key={row.id}
                    row={row}
                    min={min}
                    max={max}
                    onCommit={(target, px) => {
                      setError(null);
                      if (target.kind !== null) writePanelKindWidth(target.kind, px);
                      else writePanelSizePreference("widePanelDragWidthPx", px);
                    }}
                    onReject={(reason) => setError(reason)}
                    onClearError={() => setError(null)}
                    onClear={(target) => {
                      setError(null);
                      if (target.kind !== null) writePanelKindWidth(target.kind, null);
                      else writePanelSizePreference("widePanelDragWidthPx", null);
                      if (rows.length === 1) {
                        requestAnimationFrame(() => popoverBodyRef.current?.focus());
                      }
                    }}
                  />
                ))}
              </SettingsDataRegion>
            )}
            {error !== null && (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            )}
          </div>
        </PopoverContent>
      </Popover>
      <Button
        {...settingsControlProps(REMEMBERED_PANEL_WIDTHS_ENTRY, "reset")}
        type="button"
        variant="ghost"
        size="sm"
        disabled={!canReset}
        data-testid="reset-remembered-panel-widths"
        onClick={() => {
          setError(null);
          resetInlinePanelWidths();
        }}
      >
        Reset
      </Button>
    </SettingRow>
  );
}
