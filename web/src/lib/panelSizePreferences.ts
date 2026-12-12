// Persisted, app-global preferences for resizable panel widths.
//
// The resize hooks keep live width in module-level stores so panels do not
// jump while switching views. This file snapshots only explicit user choices
// to localStorage so a full page refresh restores the same layout.

import { isPanelKind, type PanelKind } from "./panelKind";

export interface PanelSizePreferences {
  /** Shared width for right-side push panels such as file viewer/terminals. */
  pushPanelWidthPx?: number;
  /** Width for the always-visible desktop right rail. */
  inlinePanelWidthPx?: number;
  /** Width for the desktop right rail while it shows an opened file. */
  inlinePanelWideWidthPx?: number;
  /** User's target width when opening a browser tab in the desktop right rail. */
  inlinePanelBrowserWidthPx?: number;
  /** Per-content-kind remembered widths for the desktop right rail. */
  inlinePanelKindWidthsPx?: Partial<Record<PanelKind, number>>;
  /** Minimum width preserved for chat during automatic right-panel resizing. */
  inlinePanelChatReserveWidthPx?: number;
  collapseSidebarForWideContent?: boolean;
  rememberWidePanelDrag?: boolean;
  widePanelDragWidthPx?: number;
  /** Preferred width restored to chat when wide content closes and kept when growing the window. */
  chatPreferredWidthPx?: number;
  /** Width for the always-visible desktop left sidebar (conversations). */
  sidebarWidthPx?: number;
  /** Width for the comments panel inside the file viewer. */
  commentsPanelWidthPx?: number;
  /** Width for the session panel beside every project's board. */
  projectSessionPanelWidthPx?: number;
  /** Width for the list of pull requests beside one in the workspace. */
  pullRequestListWidthPx?: number;
  /** Width for the Files tree docked beside a file in the workspace. */
  filesTreeWidthPx?: number;
  /** Width for the docked file list beside an open file in the right panel. */
  dockedFileTreeWidthPx?: number;
  taskBoardTreeWidthPx?: number;
  taskBoardDocsTreeWidthPx?: number;
  /** The Files tree's share of the page it's docked in, between 0 and 1. */
  filesTreeShare?: number;
  /** The share of a session's Changes review that its file tree takes. */
  changesReviewTreeShare?: number;
  /** The share of a pull request's Changes review that its file tree takes. */
  pullRequestReviewTreeShare?: number;
}

const WIDTH_KEYS = [
  "pushPanelWidthPx",
  "inlinePanelWidthPx",
  "inlinePanelWideWidthPx",
  "inlinePanelBrowserWidthPx",
  "widePanelDragWidthPx",
  "sidebarWidthPx",
  "commentsPanelWidthPx",
  "projectSessionPanelWidthPx",
  "pullRequestListWidthPx",
  "filesTreeWidthPx",
  "dockedFileTreeWidthPx",
  "taskBoardTreeWidthPx",
  "taskBoardDocsTreeWidthPx",
] as const satisfies readonly (keyof PanelSizePreferences)[];

const SHARE_KEYS = [
  "filesTreeShare",
  "changesReviewTreeShare",
  "pullRequestReviewTreeShare",
] as const satisfies readonly (keyof PanelSizePreferences)[];

/** A panel remembered as a pixel width. */
export type PanelSizePreferenceKey =
  (typeof WIDTH_KEYS)[number] | "inlinePanelChatReserveWidthPx" | "chatPreferredWidthPx";
/** A panel remembered as its share of the container it's in. */
export type PanelSharePreferenceKey = (typeof SHARE_KEYS)[number];
type WideLayoutSetting = "collapseSidebarForWideContent" | "rememberWidePanelDrag";

const STORAGE_KEY = "omnigent:panel-size-preferences";
const CHANGED_EVENT = "omnigent:panel-size-preferences-changed";
const REMEMBERED_WIDTH_EDITED_EVENT = "omnigent:remembered-panel-width-edited";

export type RememberedPanelWidthEditTarget = PanelKind | "widePanelDragWidthPx";
export const CHAT_RESERVE_DEFAULT_PX = 875;
export const CHAT_RESERVE_MIN_PX = 480;
export const CHAT_RESERVE_MAX_PX = 1600;
export const CHAT_PREFERRED_DEFAULT_PX = 900;
export const CHAT_PREFERRED_MIN_PX = 480;
export const CHAT_PREFERRED_MAX_PX = 2400;

let cachedRaw: string | null | undefined = undefined;
let cachedPrefs: PanelSizePreferences = {};
let inlineResetVersion = 0;

/** Snapshot of all preferences with stable identity while storage is unchanged. */
export function getPanelSizePreferencesSnapshot(): PanelSizePreferences {
  if (typeof window === "undefined") return cachedPrefs;
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return cachedPrefs;
  }
  if (raw !== cachedRaw) {
    cachedRaw = raw;
    cachedPrefs = readPanelSizePreferences();
  }
  return cachedPrefs;
}

/** Monotonic counter bumped whenever inline panel widths are reset. */
export function getInlinePanelResetVersion(): number {
  return inlineResetVersion;
}

function isValidChatReserve(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= CHAT_RESERVE_MIN_PX &&
    value <= CHAT_RESERVE_MAX_PX
  );
}

function isValidChatPreferred(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= CHAT_PREFERRED_MIN_PX &&
    value <= CHAT_PREFERRED_MAX_PX
  );
}

function isValidWidth(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function isValidShare(value: unknown): value is number {
  return isValidWidth(value) && value < 1;
}

function parseKindWidths(value: unknown): Partial<Record<PanelKind, number>> | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  const result: Partial<Record<PanelKind, number>> = {};
  let count = 0;
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    if (isPanelKind(key) && isValidWidth(entry)) {
      result[key] = entry;
      count += 1;
    }
  }
  return count > 0 ? result : undefined;
}

/**
 * Read all persisted panel size preferences.
 *
 * Returns an empty object when storage is unavailable or malformed. Fields are
 * validated independently so a bad value for one panel cannot discard the
 * others.
 */
export function readPanelSizePreferences(): PanelSizePreferences {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return {};
    const record = parsed as Record<string, unknown>;
    const prefs: PanelSizePreferences = {};
    for (const key of WIDTH_KEYS) {
      const value = record[key];
      if (isValidWidth(value)) prefs[key] = value;
    }
    for (const key of SHARE_KEYS) {
      const value = record[key];
      if (isValidShare(value)) prefs[key] = value;
    }
    if (isValidChatReserve(record.inlinePanelChatReserveWidthPx)) {
      prefs.inlinePanelChatReserveWidthPx = record.inlinePanelChatReserveWidthPx;
    }
    if (isValidChatPreferred(record.chatPreferredWidthPx)) {
      prefs.chatPreferredWidthPx = record.chatPreferredWidthPx;
    }
    if (record.collapseSidebarForWideContent === true) prefs.collapseSidebarForWideContent = true;
    if (record.rememberWidePanelDrag === true) prefs.rememberWidePanelDrag = true;
    const kindWidths = parseKindWidths(record.inlinePanelKindWidthsPx);
    if (kindWidths) prefs.inlinePanelKindWidthsPx = kindWidths;
    return prefs;
  } catch {
    return {};
  }
}

/**
 * Read one persisted panel width.
 *
 * @param key Preference field to read, e.g. ``"inlinePanelWidthPx"``.
 * @returns The stored pixel width, or ``null`` when absent/invalid.
 */
export function readPanelSizePreference(key: PanelSizePreferenceKey): number | null {
  return readPanelSizePreferences()[key] ?? null;
}

function writePanelSizePreferences(prefs: PanelSizePreferences): boolean {
  if (typeof window === "undefined") return false;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    // Storage quota/access errors should not break resize interactions.
    return false;
  }
  window.dispatchEvent(new Event(CHANGED_EVENT));
  return true;
}

export function writeWideLayoutSetting(key: WideLayoutSetting, enabled: boolean): void {
  const prefs = readPanelSizePreferences();
  prefs[key] = enabled || undefined;
  writePanelSizePreferences(prefs);
}

export function readInlinePanelChatReserveWidth(): number {
  return readPanelSizePreference("inlinePanelChatReserveWidthPx") ?? CHAT_RESERVE_DEFAULT_PX;
}

/** Stored chat preferred width, or its default when unset. */
export function readStoredChatPreferredWidth(): number {
  return readPanelSizePreference("chatPreferredWidthPx") ?? CHAT_PREFERRED_DEFAULT_PX;
}

/** Effective chat preferred width, always at least the chat minimum width. */
export function effectiveChatPreferredWidth(prefs: PanelSizePreferences): number {
  const minWidth = prefs.inlinePanelChatReserveWidthPx ?? CHAT_RESERVE_DEFAULT_PX;
  const preferred = prefs.chatPreferredWidthPx ?? CHAT_PREFERRED_DEFAULT_PX;
  return Math.max(preferred, minWidth);
}

/** Effective chat preferred width from localStorage, always at least the chat minimum width. */
export function readChatPreferredWidth(): number {
  return effectiveChatPreferredWidth(readPanelSizePreferences());
}

/** Remembered per-kind widths for the desktop right panel. */
export function readPanelKindWidths(): Partial<Record<PanelKind, number>> {
  return readPanelSizePreferences().inlinePanelKindWidthsPx ?? {};
}

/** Remembered width for one content kind, or null when unset. */
export function readPanelKindWidth(kind: PanelKind): number | null {
  return readPanelKindWidths()[kind] ?? null;
}

/** Persist one content kind's remembered width; null clears only that kind. */
export function writePanelKindWidth(kind: PanelKind, width: number | null): boolean {
  if (!isPanelKind(kind)) return false;
  if (width !== null && !isValidWidth(width)) return false;
  const prefs = readPanelSizePreferences();
  const nextKinds: Partial<Record<PanelKind, number>> = {};
  for (const [k, v] of Object.entries(prefs.inlinePanelKindWidthsPx ?? {})) {
    if (isPanelKind(k) && v !== undefined && !(width === null && k === kind)) {
      nextKinds[k] = v;
    }
  }
  if (width !== null) {
    nextKinds[kind] = width;
  }
  if (Object.keys(nextKinds).length === 0) {
    const { inlinePanelKindWidthsPx: _removed, ...rest } = prefs;
    return writePanelSizePreferences(rest);
  }
  return writePanelSizePreferences({ ...prefs, inlinePanelKindWidthsPx: nextKinds });
}

/**
 * Clear remembered right-panel widths (kind map + the three legacy inline keys)
 * without touching sidebar width, tree shares, push panels, or chat targets.
 */
export function resetInlinePanelWidths(): void {
  inlineResetVersion += 1;
  const {
    inlinePanelKindWidthsPx: _kinds,
    inlinePanelWidthPx: _normal,
    inlinePanelWideWidthPx: _wide,
    inlinePanelBrowserWidthPx: _browser,
    widePanelDragWidthPx: _wideDrag,
    ...rest
  } = readPanelSizePreferences();
  writePanelSizePreferences(rest);
}

export function subscribePanelSizePreferences(callback: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener(CHANGED_EVENT, callback);
  window.addEventListener("storage", callback);
  return () => {
    window.removeEventListener(CHANGED_EVENT, callback);
    window.removeEventListener("storage", callback);
  };
}

/** Notify open panels that Settings explicitly edited or cleared a remembered width. */
export function notifyRememberedPanelWidthEdit(target: RememberedPanelWidthEditTarget): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(
    new CustomEvent<RememberedPanelWidthEditTarget>(REMEMBERED_WIDTH_EDITED_EVENT, {
      detail: target,
    }),
  );
}

/** Subscribe to explicit Settings edits or clears of remembered panel widths. */
export function subscribeRememberedPanelWidthEdits(
  callback: (target: RememberedPanelWidthEditTarget) => void,
): () => void {
  if (typeof window === "undefined") return () => {};
  const handle = (event: Event) => {
    const detail = (event as CustomEvent<RememberedPanelWidthEditTarget>).detail;
    if (detail === "widePanelDragWidthPx" || isPanelKind(detail)) {
      callback(detail);
    }
  };
  window.addEventListener(REMEMBERED_WIDTH_EDITED_EVENT, handle);
  return () => {
    window.removeEventListener(REMEMBERED_WIDTH_EDITED_EVENT, handle);
  };
}

/**
 * Persist one panel width preference.
 *
 * @param key Preference field to write, e.g. ``"pushPanelWidthPx"``.
 * @param width Pixel width to store. ``null`` removes that field.
 * @returns ``true`` when persisted to storage, ``false`` on validation failure or storage error.
 */
export function writePanelSizePreference(
  key: PanelSizePreferenceKey,
  width: number | null,
): boolean {
  if (key === "inlinePanelChatReserveWidthPx" && width !== null && !isValidChatReserve(width))
    return false;
  if (key === "chatPreferredWidthPx" && width !== null && !isValidChatPreferred(width))
    return false;
  const prefs = readPanelSizePreferences();
  if (width === null) {
    const { [key]: _removedPreference, ...remainingPreferences } = prefs;
    return writePanelSizePreferences(remainingPreferences);
  } else if (isValidWidth(width)) {
    prefs[key] = width;
  } else {
    return false;
  }
  return writePanelSizePreferences(prefs);
}

/** One panel's remembered share of its container, or null when absent or invalid. */
export function readPanelSharePreference(key: PanelSharePreferenceKey): number | null {
  return readPanelSizePreferences()[key] ?? null;
}

/** Remember one panel's share of its container, between 0 and 1; null removes it. */
export function writePanelSharePreference(
  key: PanelSharePreferenceKey,
  share: number | null,
): void {
  const prefs = readPanelSizePreferences();
  if (share === null) {
    const { [key]: _removedPreference, ...remainingPreferences } = prefs;
    writePanelSizePreferences(remainingPreferences);
    return;
  }
  if (!isValidShare(share)) return;
  prefs[key] = share;
  writePanelSizePreferences(prefs);
}
