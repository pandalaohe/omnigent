import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { X } from "lucide-react";
import { NumericField, SettingRow } from "@/components/SettingsFields";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { getInlinePanelEditableBounds } from "@/hooks/useResizableInlinePanel";
import { PANEL_KIND_LABELS, PANEL_KINDS, type PanelKind } from "@/lib/panelKind";
import {
  CHAT_MINIMUM_WIDTH_ENTRY,
  REMEMBERED_PANEL_WIDTHS_ENTRY,
} from "@/pages/settings/search/catalog/appearance";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  SettingsOwner,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  CHAT_RESERVE_DEFAULT_PX,
  CHAT_RESERVE_MAX_PX,
  CHAT_RESERVE_MIN_PX,
  getPanelSizePreferencesSnapshot,
  notifyRememberedPanelWidthEdit,
  type PanelSizePreferences,
  readInlinePanelChatReserveWidth,
  resetInlinePanelWidths,
  subscribePanelSizePreferences,
  writePanelKindWidth,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";

const EMPTY_PREFS: PanelSizePreferences = {};

function subscribeWindowResize(callback: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener("resize", callback);
  return () => window.removeEventListener("resize", callback);
}

function getWindowInnerWidthSnapshot(): number {
  return typeof window === "undefined" ? 0 : window.innerWidth;
}

export function ChatReserveWidthSetting() {
  const value = useSyncExternalStore(
    subscribePanelSizePreferences,
    readInlinePanelChatReserveWidth,
    () => CHAT_RESERVE_DEFAULT_PX,
  );
  return (
    <SettingRow label={CHAT_MINIMUM_WIDTH_ENTRY.label} hint={CHAT_MINIMUM_WIDTH_ENTRY.description}>
      <SettingsOwner entry={CHAT_MINIMUM_WIDTH_ENTRY} part="width">
        <NumericField
          value={value}
          min={CHAT_RESERVE_MIN_PX}
          max={CHAT_RESERVE_MAX_PX}
          ariaLabel={CHAT_MINIMUM_WIDTH_ENTRY.parts.width}
          disabled={false}
          onCommit={(width) => writePanelSizePreference("inlinePanelChatReserveWidthPx", width)}
        />
      </SettingsOwner>
      <span className="text-xs text-muted-foreground">px</span>
      <Button
        {...settingsControlProps(CHAT_MINIMUM_WIDTH_ENTRY, "reset")}
        variant="ghost"
        size="sm"
        disabled={value === CHAT_RESERVE_DEFAULT_PX}
        onClick={() => writePanelSizePreference("inlinePanelChatReserveWidthPx", null)}
      >
        {CHAT_MINIMUM_WIDTH_ENTRY.parts.reset}
      </Button>
    </SettingRow>
  );
}

type RememberedWidthRowItem =
  | { id: PanelKind; label: string; px: number; kind: PanelKind }
  | { id: "wide-drag"; label: string; px: number; kind: null };

type RememberedWidthRowId = RememberedWidthRowItem["id"];

function RememberedWidthRow({
  row,
  min,
  max,
  inputRef,
  onFocusRow,
  registerDirtyCancel,
  onCommit,
  onReject,
  onClearError,
  onClear,
}: {
  row: RememberedWidthRowItem;
  min: number;
  max: number;
  inputRef: (el: HTMLInputElement | null) => void;
  onFocusRow: () => void;
  registerDirtyCancel: (id: string, fn: (() => boolean) | null) => void;
  onCommit: (row: RememberedWidthRowItem, px: number) => boolean;
  onReject: (reason: string) => void;
  onClearError: () => void;
  onClear: (row: RememberedWidthRowItem) => void;
}) {
  const savedText = row.px.toString();
  const [draft, setDraft] = useState(savedText);
  const draftRef = useRef(draft);
  const savedTextRef = useRef(savedText);
  draftRef.current = draft;
  savedTextRef.current = savedText;
  const clearingPointerRef = useRef(false);

  useEffect(() => {
    draftRef.current = savedText;
    setDraft(savedText);
  }, [savedText]);

  useEffect(() => {
    registerDirtyCancel(row.id, () => {
      if (draftRef.current === savedTextRef.current) return false;
      draftRef.current = savedTextRef.current;
      setDraft(savedTextRef.current);
      return true;
    });
    return () => registerDirtyCancel(row.id, null);
  }, [registerDirtyCancel, row.id]);

  const commitDraft = (rawValue: string) => {
    const bounds = getInlinePanelEditableBounds();
    const trimmed = rawValue.trim();
    if (trimmed === "") {
      draftRef.current = savedText;
      setDraft(savedText);
      return;
    }
    if (!/^-?\d+$/.test(trimmed)) {
      draftRef.current = savedText;
      setDraft(savedText);
      onReject(
        `Width for ${row.label} must be a whole number (${bounds.min}–${bounds.max} px). Kept ${row.px} px.`,
      );
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isSafeInteger(parsed) || parsed < bounds.min || parsed > bounds.max) {
      draftRef.current = savedText;
      setDraft(savedText);
      onReject(
        `Width for ${row.label} must be between ${bounds.min} and ${bounds.max} px. Kept ${row.px} px.`,
      );
      return;
    }
    onClearError();
    if (parsed !== row.px) {
      if (!onCommit(row, parsed)) {
        draftRef.current = savedText;
        setDraft(savedText);
      }
    } else {
      draftRef.current = savedText;
      setDraft(savedText);
    }
  };

  return (
    <div
      data-settings-region-row
      onFocusCapture={onFocusRow}
      className="flex items-center gap-2 text-xs"
    >
      <span className="min-w-0 flex-1 truncate text-muted-foreground">{row.label}</span>
      <Input
        ref={inputRef}
        type="number"
        inputMode="numeric"
        min={min}
        max={max}
        step={1}
        data-settings-row-field="width"
        aria-label={`${row.label} width in pixels`}
        value={draft}
        onChange={(event) => {
          draftRef.current = event.target.value;
          setDraft(event.target.value);
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            commitDraft(draftRef.current);
          }
        }}
        onBlur={() => {
          const clearingWithPointer = clearingPointerRef.current;
          clearingPointerRef.current = false;
          if (clearingWithPointer) {
            draftRef.current = savedText;
            setDraft(savedText);
            return;
          }
          commitDraft(draftRef.current);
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
        onPointerDown={() => {
          clearingPointerRef.current = true;
        }}
        onMouseDown={() => {
          clearingPointerRef.current = true;
        }}
        onPointerCancel={() => {
          clearingPointerRef.current = false;
        }}
        onPointerLeave={() => {
          clearingPointerRef.current = false;
        }}
        onClick={() => {
          clearingPointerRef.current = false;
          onClear(row);
        }}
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
  useSyncExternalStore(subscribeWindowResize, getWindowInnerWidthSnapshot, () => 0);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const popoverBodyRef = useRef<HTMLDivElement>(null);
  const rowInputRefs = useRef(new Map<RememberedWidthRowId, HTMLInputElement>());
  const dirtyCancelersRef = useRef(new Map<string, () => boolean>());
  const focusedRowIdRef = useRef<RememberedWidthRowId | null>(null);
  const prevRowIdsRef = useRef<RememberedWidthRowId[]>([]);
  const registerDirtyCancel = useRef((id: string, fn: (() => boolean) | null) => {
    if (fn) dirtyCancelersRef.current.set(id, fn);
    else dirtyCancelersRef.current.delete(id);
  }).current;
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
  const rowIds = rows.map((row) => row.id);
  const rowIdsKey = rowIds.join(",");
  const { min, max } = getInlinePanelEditableBounds();

  useLayoutEffect(() => {
    const prevIds = prevRowIdsRef.current;
    prevRowIdsRef.current = rowIds;
    if (!open) {
      focusedRowIdRef.current = null;
      return;
    }
    const focusedId = focusedRowIdRef.current;
    if (!focusedId || rowIds.includes(focusedId)) return;
    const oldIndex = prevIds.indexOf(focusedId);
    if (oldIndex === -1) return;
    const active = document.activeElement;
    const focusLost =
      active === null || active === document.body || popoverBodyRef.current?.contains(active);
    if (!focusLost) return;
    if (rowIds.length > 0) {
      const nextId = rowIds[Math.min(oldIndex, rowIds.length - 1)];
      focusedRowIdRef.current = nextId;
      rowInputRefs.current.get(nextId)?.focus();
    } else {
      focusedRowIdRef.current = null;
      popoverBodyRef.current?.focus();
    }
  }, [open, rowIdsKey]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <SettingRow
      label={REMEMBERED_PANEL_WIDTHS_ENTRY.label}
      hint={REMEMBERED_PANEL_WIDTHS_ENTRY.description}
    >
      <Popover
        open={open}
        onOpenChange={(nextOpen) => {
          setOpen(nextOpen);
          if (!nextOpen) {
            setError(null);
            focusedRowIdRef.current = null;
          }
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
          onEscapeKeyDown={(event) => {
            let canceledAny = false;
            for (const cancel of dirtyCancelersRef.current.values()) {
              if (cancel()) canceledAny = true;
            }
            if (canceledAny) {
              event.preventDefault();
              setError(null);
            }
          }}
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
                    inputRef={(el) => {
                      if (el) rowInputRefs.current.set(row.id, el);
                      else rowInputRefs.current.delete(row.id);
                    }}
                    onFocusRow={() => {
                      focusedRowIdRef.current = row.id;
                    }}
                    registerDirtyCancel={registerDirtyCancel}
                    onCommit={(target, px) => {
                      const saved =
                        target.kind !== null
                          ? writePanelKindWidth(target.kind, px)
                          : writePanelSizePreference("widePanelDragWidthPx", px);
                      if (!saved) {
                        setError(`Could not save width for ${target.label}. Kept ${target.px} px.`);
                        return false;
                      }
                      setError(null);
                      notifyRememberedPanelWidthEdit(target.kind ?? "widePanelDragWidthPx");
                      return true;
                    }}
                    onReject={(reason) => setError(reason)}
                    onClearError={() => setError(null)}
                    onClear={(target) => {
                      const saved =
                        target.kind !== null
                          ? writePanelKindWidth(target.kind, null)
                          : writePanelSizePreference("widePanelDragWidthPx", null);
                      if (!saved) {
                        setError(
                          `Could not clear width for ${target.label}. Kept ${target.px} px.`,
                        );
                        return;
                      }
                      setError(null);
                      notifyRememberedPanelWidthEdit(target.kind ?? "widePanelDragWidthPx");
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
