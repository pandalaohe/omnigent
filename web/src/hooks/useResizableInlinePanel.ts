// Resize hook for the always-visible right inline panel (the aside in
// AppShell that holds FilesPanel + SessionRail). Uses a separate
// module-level width store so the inline panel's preferred width doesn't
// bleed into the push-panel store shared by FileViewer / TerminalsPanel /
// ExecutionLogsPanel / FilesPanelDrawer — those open at ~50 % by default
// while the inline panel starts at a compact sidebar width.

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { panelKindFamily, type PanelKind } from "@/lib/panelKind";
import {
  CHAT_RESERVE_DEFAULT_PX,
  effectiveChatPreferredWidth,
  getInlinePanelResetVersion,
  getPanelSizePreferencesSnapshot,
  type PanelSizePreferences,
  readPanelSizePreference,
  subscribePanelSizePreferences,
  writePanelKindWidth,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";
import { readSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import {
  readWidenWorkspaceForContent,
  subscribeWidenWorkspaceForContent,
} from "@/lib/workspacePanelPreferences";

const MIN_WIDTH_PX = 240;
export const INLINE_PANEL_MIN_WIDTH_PX = MIN_WIDTH_PX;
export const INLINE_PANEL_MAX_WIDTH_PX = 2400;
const MAX_WIDTH_RATIO = 0.99;
/** The center chat column never shrinks past this, whatever the rail wants. */
const CHAT_MIN_WIDTH_PX = 480;
const BROWSER_TARGET_WIDTH_PX = 1024;
/** Visual gap between the chat column and the rail. */
const GAP_PX = 8;

export const FIT_WIDTH_MIN_PX = 480;
export const FIT_WIDTH_MAX_PX = 1600;

export const RESIZE_HANDLE_TITLE = "Drag to resize · double-click to fit";

// ~36 % of viewport, clamped [420, 600] — ~30 % wider than the prior default so
// the first manual open lands at a comfortable working width.
const DEFAULT_RATIO = 0.36;
const DEFAULT_MIN_PX = 420;
const DEFAULT_MAX_PX = 600;
const DEFAULT_SSR_PX = 500;

const EMPTY_PREFS: PanelSizePreferences = {};

/** Clamp a content-reported fit width into [480, 1600], or null if invalid. */
export function clampFitWidth(width: number | null | undefined): number | null {
  if (typeof width !== "number" || !Number.isFinite(width) || width <= 0) return null;
  return Math.max(FIT_WIDTH_MIN_PX, Math.min(FIT_WIDTH_MAX_PX, Math.round(width)));
}

function defaultWidthPx(): number {
  if (typeof window === "undefined") return DEFAULT_SSR_PX;
  const candidate = Math.round(window.innerWidth * DEFAULT_RATIO);
  return Math.max(DEFAULT_MIN_PX, Math.min(DEFAULT_MAX_PX, candidate));
}

// First-use width for opened files without a fit: never narrower than the
// normal width, otherwise half the space left beside the open sidebar.
function wideDefaultWidthPx(normal: number, reservedPx: number): number {
  if (typeof window === "undefined") return normal;
  return Math.max(normal, Math.round((window.innerWidth - reservedPx) / 2));
}

/** The default width once the window grows by it, which keeps the chat's width unchanged. */
function defaultWidthInWiderWindowPx(): number {
  if (typeof window === "undefined") return DEFAULT_SSR_PX;
  const candidate = Math.round((window.innerWidth * DEFAULT_RATIO) / (1 - DEFAULT_RATIO));
  return Math.max(DEFAULT_MIN_PX, Math.min(DEFAULT_MAX_PX, candidate));
}

function maxManualWidth(reservedPx: number, chatMinPx: number): number {
  if (typeof window === "undefined") return Infinity;
  return Math.max(
    0,
    Math.min(
      window.innerWidth * MAX_WIDTH_RATIO,
      window.innerWidth - reservedPx - chatMinPx - GAP_PX,
    ),
  );
}

/** Editable bounds matching the resize handle floor and wide-display ceiling. */
export function getInlinePanelEditableBounds(): { min: number; max: number } {
  const viewportCeiling =
    typeof window === "undefined" ? 0 : Math.floor(maxManualWidth(0, CHAT_MIN_WIDTH_PX));
  return {
    min: INLINE_PANEL_MIN_WIDTH_PX,
    max: Math.max(INLINE_PANEL_MAX_WIDTH_PX, viewportCeiling),
  };
}

// Manual/legacy clamp against the chat hard floor (`chatMinPx`).
function clamp(
  w: number,
  minPx = MIN_WIDTH_PX,
  reservedPx = 0,
  chatMinPx = CHAT_MIN_WIDTH_PX,
): number {
  if (typeof window === "undefined") return Math.max(minPx, w);
  const ceiling = maxManualWidth(reservedPx, chatMinPx);
  const pminEff = Math.min(minPx, ceiling);
  return Math.max(pminEff, Math.min(w, ceiling));
}

// Automatic layout rule: P = max(PminEff, min(desired, max(PminEff, A - Cmin))).
function computeAutoWidth(
  desired: number,
  minPx: number,
  reservedPx: number,
  chatHardMinPx: number,
  chatAutoMinPx: number,
): number {
  if (typeof window === "undefined") return Math.max(minPx, desired);
  const available = window.innerWidth - reservedPx - GAP_PX;
  const maxManual = maxManualWidth(reservedPx, chatHardMinPx);
  const pminEff = Math.min(minPx, maxManual);
  const autoCap = Math.max(pminEff, Math.min(maxManual, available - chatAutoMinPx));
  return Math.max(pminEff, Math.min(desired, autoCap));
}

function clampToRailSpace(width: number, minimum: number, available: number): number {
  return Math.max(0, Math.min(available, Math.max(minimum, width)));
}

function clampRememberedWidth(
  width: number,
  minimum: number,
  available: number,
  chatMinimum: number,
): number {
  return clampToRailSpace(Math.min(width, available - chatMinimum), minimum, available);
}

// ---------------------------------------------------------------------------
// Module-level normal width store (no-kind fallback + legacy migration)
// ---------------------------------------------------------------------------

let currentSessionId: string | null = null;
let preferredWidth: number | null = readPanelSizePreference("inlinePanelWidthPx");
let storedWidth: number | null = preferredWidth;
const listeners = new Set<() => void>();

function notifyListeners() {
  for (const l of listeners) l();
}

function persistWidth(value: number | null) {
  preferredWidth = value;
  writePanelSizePreference("inlinePanelWidthPx", value);
}

function setStoredWidthRaw(value: number | null, persist = false) {
  if (value === storedWidth) return;
  storedWidth = value;
  if (persist) persistWidth(value);
  notifyListeners();
}

function setStoredWidth(next: number | ((prev: number | null) => number), persist = false) {
  setStoredWidthRaw(typeof next === "function" ? next(storedWidth) : next, persist);
}

/** Snapshot the current width to storage (called once at drag end). */
function persistStoredWidth() {
  persistWidth(storedWidth);
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

// Width used to be stored per session. If this device has no global preference
// yet, seed it once from the first session that carries a legacy width. After
// that, session switches deliberately leave the live width untouched.
function loadSession(sessionId: string | null): void {
  if (sessionId === currentSessionId) return;
  currentSessionId = sessionId;
  if (preferredWidth !== null || sessionId === null) return;

  const legacyWidth = readSessionWorkspaceState(sessionId).widthPx ?? null;
  if (legacyWidth === null) return;
  preferredWidth = legacyWidth;
  writePanelSizePreference("inlinePanelWidthPx", legacyWidth);
  setStoredWidthRaw(legacyWidth);
}

/** Reset all module-level state. Only for use in tests. */
export function resetWidthStoreForTesting(): void {
  currentSessionId = null;
  preferredWidth = readPanelSizePreference("inlinePanelWidthPx");
  storedWidth = preferredWidth;
  notifyListeners();
}

function getSnapshot(): number | null {
  return storedWidth;
}

function getServerSnapshot(): number | null {
  return null;
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export interface InlinePanelContent {
  /** Session owning the open items (used for owner-scoped pruning). */
  ownerId: string | null;
  /** Content kind currently displayed in the rail, or null when empty/unclassified. */
  kind: PanelKind | null;
  /** Stable identifier for the currently shown item (e.g. browserViewId or owner:file:path). */
  itemId: string | null;
  /** All currently open item IDs belonging to `ownerId`. */
  openItemIds: readonly string[];
  /** Content-measured ideal width before clamping, or null when the content states none. */
  fitWidth?: number | null;
  /** Minimum for the same displayed item, when its side controls need more room. */
  minimumWidth?: number;
  /** Triggered on handle double-click so fitted sources (browser tabs) can re-measure. */
  onRefit?: () => void;
}

interface ManualItemState {
  ownerId: string | null;
  px: number;
  kind: PanelKind | null;
  hasFit: boolean;
}

interface DragTarget {
  wideEpisode: WideEpisode | null;
  previousManualChatWidth?: number;
  kind: PanelKind | null;
  itemId: string | null;
  contentKey: string;
  ownerId: string | null;
  hasFit: boolean;
  startClientX: number;
  startWindowWidth: number;
  startPx: number;
  moved: boolean;
  lastPx: number;
  previousItemState: ManualItemState | undefined;
}

interface WideEpisode {
  /** User's chosen middle width, kept even when the viewport constrains it. */
  manualChatWidth?: number;
  recalledPanelWidth?: number;
  recalledChatWidth?: number;
  lastLayout?: {
    itemId: string | null;
    viewport: number;
    available: number;
    minimum: number;
    width: number;
  };
}

interface WideAnchorState {
  anchorKey: string;
  chatWidth: number;
  unrememberedWideDefault: number | null;
  lastWindowWidth: number;
  lastReservedPx: number;
}

interface FitTargetState {
  startWidth: number;
  targetWidth: number;
  alreadyAtTarget: boolean;
}

export interface UseResizableInlinePanelOptions {
  /** Subscribe to inner CSS width targets emitted before programmatic desktop fit resizes (`null` expires a pending synthetic target). */
  subscribeFitTarget?: (callback: (targetInnerWidthPx: number | null) => void) => () => void;
  /** Disable wide-content middle locking (e.g. collapsed rail). */
  wideResizeLockEnabled?: boolean;
  /** Present for the desktop shell. True while the right rail is in a wide episode. */
  smartWideEpisode?: boolean;
}

/**
 * Makes the always-visible right inline panel resizable via a drag handle on
 * its left edge, sizing automatically per content kind and content fit while
 * protecting the center chat column's minimum width.
 */
export function useResizableInlinePanel(
  sessionId: string | null,
  content: InlinePanelContent | null = null,
  minWidthPx = MIN_WIDTH_PX,
  reservedPx = 0,
  persistEnabled = true,
  chatMinWidthPx = CHAT_MIN_WIDTH_PX,
  canvasMode = false,
  dragScopeKey: string | null = sessionId,
  options?: UseResizableInlinePanelOptions,
) {
  const raw = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const prefs = useSyncExternalStore(
    subscribePanelSizePreferences,
    getPanelSizePreferencesSnapshot,
    () => EMPTY_PREFS,
  );
  const resetVersion = useSyncExternalStore(
    subscribePanelSizePreferences,
    getInlinePanelResetVersion,
    () => 0,
  );
  const widenEnabled = useSyncExternalStore(
    subscribeWidenWorkspaceForContent,
    readWidenWorkspaceForContent,
    () => true,
  );

  // Per-open-item manual overrides kept in memory while each item stays open.
  const itemStates = useRef(new Map<string, ManualItemState>());
  const lastResetVersionRef = useRef(resetVersion);
  const prevKindWidthsRef = useRef(prefs.inlinePanelKindWidthsPx);
  const prevWideDragWidthRef = useRef(prefs.widePanelDragWidthPx);
  const lastSelfWideDragRef = useRef<number | undefined>(undefined);
  const wideAnchorRef = useRef<WideAnchorState | null>(null);
  const wideEpisodeRef = useRef<WideEpisode | null>(null);
  const narrowDefaultRef = useRef<number | null>(null);
  const fitTargetRef = useRef<FitTargetState | null>(null);
  const actionVersionRef = useRef(0);
  let effectiveRaw = raw;
  if (lastResetVersionRef.current !== resetVersion) {
    lastResetVersionRef.current = resetVersion;
    prevKindWidthsRef.current = prefs.inlinePanelKindWidthsPx;
    prevWideDragWidthRef.current = prefs.widePanelDragWidthPx;
    lastSelfWideDragRef.current = undefined;
    itemStates.current.clear();
    wideAnchorRef.current = null;
    wideEpisodeRef.current = null;
    preferredWidth = prefs.inlinePanelWidthPx ?? null;
    storedWidth = preferredWidth;
    effectiveRaw = storedWidth;
  } else {
    if (prefs.inlinePanelKindWidthsPx !== prevKindWidthsRef.current) {
      const prevKindWidths = prevKindWidthsRef.current;
      prevKindWidthsRef.current = prefs.inlinePanelKindWidthsPx;
      for (const [id, entry] of itemStates.current) {
        if (entry.hasFit || entry.kind === null) continue;
        const prevW = prevKindWidths?.[entry.kind];
        const nextW = prefs.inlinePanelKindWidthsPx?.[entry.kind];
        if (nextW !== prevW && entry.px !== nextW) {
          itemStates.current.delete(id);
        }
      }
    }
    if (prefs.widePanelDragWidthPx !== prevWideDragWidthRef.current) {
      prevWideDragWidthRef.current = prefs.widePanelDragWidthPx;
      if (
        lastSelfWideDragRef.current !== undefined &&
        prefs.widePanelDragWidthPx === lastSelfWideDragRef.current
      ) {
        lastSelfWideDragRef.current = undefined;
      } else if (wideEpisodeRef.current !== null) {
        wideEpisodeRef.current = options?.smartWideEpisode
          ? {
              recalledPanelWidth: prefs.rememberWidePanelDrag
                ? prefs.widePanelDragWidthPx
                : undefined,
            }
          : null;
      }
    }
  }

  // Before the one-time migration effect commits, derive this render from the
  // incoming session's legacy width so upgraded users do not see a default-
  // width flash.
  if (preferredWidth === null && sessionId !== null && sessionId !== currentSessionId) {
    effectiveRaw = readSessionWorkspaceState(sessionId).widthPx ?? null;
  }
  const smartLayout = options?.smartWideEpisode !== undefined;
  const narrowLayout = smartLayout && !options?.smartWideEpisode && options?.wideResizeLockEnabled;
  const narrowDefault = narrowLayout ? (narrowDefaultRef.current ?? defaultWidthPx()) : null;
  const normalWidth = effectiveRaw ?? narrowDefault ?? defaultWidthPx();
  const effectiveKind = smartLayout || widenEnabled ? (content?.kind ?? null) : null;
  const effectiveItemId =
    effectiveKind !== null ? (content?.itemId ?? `kind:${effectiveKind}`) : null;
  const fitPx = effectiveKind !== null ? clampFitWidth(content?.fitWidth) : null;
  const hasFit = fitPx !== null;

  const chatMinSetting = prefs.inlinePanelChatReserveWidthPx ?? CHAT_RESERVE_DEFAULT_PX;
  const chatPreferred = effectiveChatPreferredWidth(prefs);
  const chatAutoMin = canvasMode ? chatMinWidthPx : Math.max(chatMinWidthPx, chatMinSetting);

  const subscribeFitTarget = options?.subscribeFitTarget;
  const wideResizeLockEnabled = options?.wideResizeLockEnabled ?? true;

  const manualEntry =
    effectiveItemId !== null ? itemStates.current.get(effectiveItemId) : undefined;
  const rememberedKind =
    effectiveKind !== null ? prefs.inlinePanelKindWidthsPx?.[effectiveKind] : undefined;
  const family = effectiveKind !== null ? panelKindFamily(effectiveKind) : "normal";
  const familyWidthPref =
    family === "browser"
      ? prefs.inlinePanelBrowserWidthPx
      : family === "wide"
        ? prefs.inlinePanelWideWidthPx
        : undefined;
  const isWideLockActive =
    !smartLayout &&
    wideResizeLockEnabled &&
    !canvasMode &&
    effectiveKind !== null &&
    family !== "normal";
  const viewportWidth = typeof window === "undefined" ? null : window.innerWidth;
  const available = viewportWidth === null ? null : viewportWidth - reservedPx - GAP_PX;
  const savedWideWidth = prefs.rememberWidePanelDrag ? prefs.widePanelDragWidthPx : undefined;
  const wideEpisode = options?.smartWideEpisode
    ? (wideEpisodeRef.current ?? { recalledPanelWidth: savedWideWidth })
    : null;
  const previousLayout = wideEpisode?.lastLayout;
  const recalledWidth =
    wideEpisode?.manualChatWidth === undefined ? wideEpisode?.recalledPanelWidth : undefined;
  const fitTarget = fitTargetRef.current;
  const resized =
    previousLayout !== undefined &&
    viewportWidth !== null &&
    previousLayout.viewport !== viewportWidth;
  // Native targets can arrive before or after the viewport reaches them.
  // Keep the recall separate from a manual drag so a late target can correct it.
  const followingFit =
    resized &&
    fitTarget !== null &&
    viewportWidth > previousLayout.viewport &&
    viewportWidth >= fitTarget.startWidth &&
    viewportWidth <= fitTarget.targetWidth + 2;
  const fitSettled =
    viewportWidth !== null &&
    fitTarget !== null &&
    (followingFit || fitTarget.alreadyAtTarget) &&
    Math.abs(viewportWidth - fitTarget.targetWidth) <= 2;
  const recallAtTarget =
    recalledWidth !== undefined &&
    available !== null &&
    fitSettled &&
    available - chatAutoMin >= Math.max(recalledWidth, minWidthPx)
      ? available - Math.max(recalledWidth, minWidthPx)
      : undefined;
  const recalledChatAnchor = fitSettled
    ? recallAtTarget
    : (wideEpisode?.recalledChatWidth ??
      (recalledWidth !== undefined &&
      resized &&
      !followingFit &&
      previousLayout.available - chatAutoMin >= Math.max(recalledWidth, previousLayout.minimum)
        ? previousLayout.available - Math.max(recalledWidth, previousLayout.minimum)
        : undefined));
  const minimumDropAnchor =
    previousLayout !== undefined &&
    previousLayout.itemId !== effectiveItemId &&
    minWidthPx < previousLayout.minimum &&
    previousLayout.width > previousLayout.available - (wideEpisode?.manualChatWidth ?? chatAutoMin)
      ? previousLayout.available - previousLayout.width
      : undefined;
  const wideChatWidth =
    minimumDropAnchor ?? wideEpisode?.manualChatWidth ?? recalledChatAnchor ?? chatAutoMin;

  const prevWideAnchor = wideAnchorRef.current;
  // Omit `reservedPx` from `wideAnchorKey` so viewport-driven sidebar clamps preserve the lock
  // while stationary sidebar toggles/drags re-anchor below.
  const wideAnchorKey = isWideLockActive
    ? [
        sessionId ?? "",
        effectiveKind,
        effectiveItemId ?? "",
        fitPx ?? "",
        rememberedKind ?? "",
        familyWidthPref ?? "",
        chatAutoMin,
        chatMinWidthPx,
        resetVersion,
        manualEntry?.px ?? "auto",
        actionVersionRef.current,
      ].join("|")
    : null;

  const reusedWideAnchor =
    isWideLockActive && prevWideAnchor !== null && prevWideAnchor.anchorKey === wideAnchorKey;
  const viewportChanged =
    reusedWideAnchor && viewportWidth !== null && viewportWidth !== prevWideAnchor.lastWindowWidth;
  const stationarySidebarChange =
    reusedWideAnchor && !viewportChanged && reservedPx !== prevWideAnchor.lastReservedPx;

  let isProgrammaticFit = false;
  let clearFitTargetAfterCommit = false;
  if (reusedWideAnchor) {
    const activeFit = fitTargetRef.current;
    if (activeFit !== null) {
      const targetReached =
        viewportWidth !== null && Math.abs(viewportWidth - activeFit.targetWidth) <= 2;
      if (targetReached && (activeFit.alreadyAtTarget || viewportChanged)) {
        isProgrammaticFit = true;
        clearFitTargetAfterCommit = true;
      } else if (viewportChanged && viewportWidth !== null) {
        const deltaFromStart = viewportWidth - activeFit.startWidth;
        const targetDelta = activeFit.targetWidth - activeFit.startWidth;
        const stepDelta = viewportWidth - prevWideAnchor.lastWindowWidth;
        const monotonicStep = targetDelta === 0 ? targetReached : stepDelta * targetDelta > 0;
        const sameDirection =
          targetDelta === 0
            ? targetReached
            : monotonicStep &&
              deltaFromStart * targetDelta >= 0 &&
              Math.abs(deltaFromStart) <= Math.abs(targetDelta) + 4;
        if (sameDirection) {
          isProgrammaticFit = true;
        } else {
          clearFitTargetAfterCommit = true;
        }
      }
    }
  }

  const needsUnrememberedWideDefault =
    effectiveKind !== null &&
    !hasFit &&
    rememberedKind === undefined &&
    family === "wide" &&
    familyWidthPref === undefined;
  const unrememberedWideDefault =
    isWideLockActive && needsUnrememberedWideDefault && reusedWideAnchor && !stationarySidebarChange
      ? prevWideAnchor.unrememberedWideDefault
      : needsUnrememberedWideDefault
        ? wideDefaultWidthPx(normalWidth, reservedPx)
        : null;

  let desired: number;
  if (effectiveKind === null) {
    desired = normalWidth;
  } else if (hasFit) {
    desired = fitPx;
  } else if (rememberedKind !== undefined) {
    desired = rememberedKind;
  } else if (family === "browser") {
    desired = familyWidthPref ?? BROWSER_TARGET_WIDTH_PX;
  } else if (family === "wide") {
    desired =
      unrememberedWideDefault ?? familyWidthPref ?? wideDefaultWidthPx(normalWidth, reservedPx);
  } else {
    desired = normalWidth;
  }

  const baselineWidth =
    effectiveKind === null
      ? clamp(normalWidth, minWidthPx, reservedPx, chatMinWidthPx)
      : manualEntry !== undefined
        ? clamp(manualEntry.px, minWidthPx, reservedPx, chatMinWidthPx)
        : computeAutoWidth(desired, minWidthPx, reservedPx, chatMinWidthPx, chatAutoMin);

  const keepAnchoredChatWidth =
    reusedWideAnchor &&
    !stationarySidebarChange &&
    (!isProgrammaticFit || manualEntry !== undefined);

  let resolvedWidth = baselineWidth;
  if (wideEpisode !== null && available !== null) {
    const wideDesired = available - wideChatWidth;
    resolvedWidth =
      recalledWidth !== undefined && minimumDropAnchor === undefined
        ? clampRememberedWidth(
            followingFit || fitSettled || recalledChatAnchor === undefined
              ? recalledWidth
              : wideDesired,
            minWidthPx,
            available,
            chatAutoMin,
          )
        : clampToRailSpace(wideDesired, minWidthPx, available);
  } else if (smartLayout && family === "normal" && available !== null) {
    resolvedWidth =
      manualEntry !== undefined
        ? clampRememberedWidth(manualEntry.px, minWidthPx, available, chatMinWidthPx)
        : rememberedKind !== undefined
          ? clampRememberedWidth(desired, minWidthPx, available, chatAutoMin)
          : clampToRailSpace(desired, minWidthPx, available);
  }
  let nextWideAnchor: WideAnchorState | null = null;
  if (isWideLockActive) {
    if (keepAnchoredChatWidth) {
      // Keep the middle column locked on window resize until the right panel hits PminEff.
      if (viewportWidth !== null) {
        resolvedWidth = clamp(
          viewportWidth - reservedPx - GAP_PX - prevWideAnchor.chatWidth,
          minWidthPx,
          reservedPx,
          chatMinWidthPx,
        );
      }
      nextWideAnchor = {
        anchorKey: wideAnchorKey!,
        chatWidth: prevWideAnchor.chatWidth,
        unrememberedWideDefault,
        lastWindowWidth: viewportWidth ?? prevWideAnchor.lastWindowWidth,
        lastReservedPx: reservedPx,
      };
    } else {
      nextWideAnchor = {
        anchorKey: wideAnchorKey!,
        chatWidth: available === null ? chatAutoMin : available - resolvedWidth,
        unrememberedWideDefault,
        lastWindowWidth: viewportWidth ?? 0,
        lastReservedPx: reservedPx,
      };
    }
  }

  const effectiveDesired =
    effectiveKind !== null ? (manualEntry !== undefined ? manualEntry.px : desired) : normalWidth;
  const preferredPanelWidth = Math.max(minWidthPx, effectiveDesired);
  const windowNeed = Math.round(
    reservedPx +
      GAP_PX +
      (wideEpisode ? chatAutoMin + minWidthPx : chatPreferred + preferredPanelWidth),
  );

  const [isDragging, setIsDragging] = useState(false);
  const [, bumpViewport] = useReducer((n: number) => n + 1, 0);

  // Prune closed items for this owner synchronously so a reopened item starts auto again,
  // while items belonging to other sessions remain intact across session switches.
  useLayoutEffect(() => {
    if (wideEpisode !== null && viewportWidth !== null && available !== null) {
      wideEpisode.manualChatWidth = minimumDropAnchor ?? wideEpisode.manualChatWidth;
      if (recalledWidth !== undefined && minimumDropAnchor === undefined) {
        const recalledWidthFits = available - chatAutoMin >= Math.max(recalledWidth, minWidthPx);
        wideEpisode.recalledChatWidth =
          recalledChatAnchor ??
          (!followingFit && resized && recalledWidthFits ? available - resolvedWidth : undefined);
      }
      wideEpisode.lastLayout = {
        itemId: effectiveItemId,
        viewport: viewportWidth,
        available,
        minimum: minWidthPx,
        width: resolvedWidth,
      };
    }
    narrowDefaultRef.current = narrowDefault;
    wideEpisodeRef.current = wideEpisode;
    if (!isWideLockActive) {
      wideAnchorRef.current = null;
      if (wideEpisode === null || fitSettled || (resized && !followingFit)) {
        fitTargetRef.current = null;
      }
    } else {
      wideAnchorRef.current = nextWideAnchor;
      if (clearFitTargetAfterCommit) {
        fitTargetRef.current = null;
      }
    }
    const ownerId = content?.ownerId;
    if (!ownerId) return;
    const openSet = new Set(content.openItemIds);
    for (const [id, entry] of itemStates.current) {
      if (entry.ownerId === ownerId && !openSet.has(id)) {
        itemStates.current.delete(id);
      }
    }
  });

  useEffect(() => {
    if (!subscribeFitTarget) return;
    return subscribeFitTarget((targetInnerWidthPx) => {
      if (targetInnerWidthPx === null) {
        fitTargetRef.current = null;
        return;
      }
      const currentWidth = typeof window === "undefined" ? targetInnerWidthPx : window.innerWidth;
      const targetWidth = Math.round(targetInnerWidthPx);
      const alreadyAtTarget = Math.abs(currentWidth - targetWidth) <= 2;
      fitTargetRef.current = {
        startWidth: currentWidth,
        targetWidth,
        alreadyAtTarget,
      };
      if (alreadyAtTarget) {
        bumpViewport();
      }
    });
  }, [subscribeFitTarget]);

  const overlayRef = useRef<HTMLDivElement | null>(null);
  const activeContentKey = `${effectiveKind ?? ""}|${effectiveItemId ?? ""}`;
  const activeContentKeyRef = useRef(activeContentKey);
  activeContentKeyRef.current = activeContentKey;
  const resolvedWidthRef = useRef(resolvedWidth);
  resolvedWidthRef.current = resolvedWidth;
  const minWidthRef = useRef(minWidthPx);
  minWidthRef.current = minWidthPx;
  const reservedRef = useRef(reservedPx);
  reservedRef.current = reservedPx;
  const chatMinRef = useRef(chatMinWidthPx);
  chatMinRef.current =
    smartLayout && available !== null
      ? Math.max(0, Math.min(chatMinWidthPx, available - Math.max(minWidthPx, resolvedWidth)))
      : chatMinWidthPx;
  const persistEnabledRef = useRef(persistEnabled);
  persistEnabledRef.current = persistEnabled;
  const smartLayoutRef = useRef(smartLayout);
  smartLayoutRef.current = smartLayout;
  const onRefitRef = useRef(content?.onRefit);
  onRefitRef.current = content?.onRefit;
  // Frozen at mousedown so content switching mid-drag writes to the item/kind started on.
  const dragTargetRef = useRef<DragTarget | null>(null);

  const addDragOverlay = useCallback(() => {
    if (overlayRef.current || typeof document === "undefined") return;
    const el = document.createElement("div");
    el.style.cssText =
      "position:fixed;inset:0;z-index:2147483647;cursor:col-resize;background:transparent;";
    document.body.appendChild(el);
    overlayRef.current = el;
  }, []);

  const removeDragOverlay = useCallback(() => {
    overlayRef.current?.remove();
    overlayRef.current = null;
  }, []);

  // Migrate a legacy per-session width once. Subsequent session changes keep
  // the same device-local layout.
  useEffect(() => {
    loadSession(sessionId);
  }, [sessionId]);

  // A drag cannot cross a session switch (including siblings in the same tree) or a tentative width key.
  useLayoutEffect(() => {
    if (!isDragging) return;
    const target = dragTargetRef.current;
    dragTargetRef.current = null;
    setIsDragging(false);
    removeDragOverlay();
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    if (target?.wideEpisode) {
      if (target.wideEpisode === wideEpisodeRef.current) {
        target.wideEpisode.manualChatWidth = target.previousManualChatWidth;
        bumpViewport();
      }
    } else if (target?.kind === null) {
      if (sessionId === currentSessionId) setStoredWidthRaw(preferredWidth);
    } else if (target?.itemId) {
      if (target.previousItemState !== undefined) {
        itemStates.current.set(target.itemId, target.previousItemState);
      } else {
        itemStates.current.delete(target.itemId);
      }
      bumpViewport();
    }
  }, [sessionId, dragScopeKey, persistEnabled]); // eslint-disable-line react-hooks/exhaustive-deps

  // Re-clamp the saved no-kind choice and trigger re-render so auto widths recompute
  // and manual widths re-clamp against the new viewport.
  useEffect(() => {
    function onResize() {
      setStoredWidthRaw(
        smartLayoutRef.current || preferredWidth === null
          ? preferredWidth
          : clamp(preferredWidth, minWidthRef.current, 0, chatMinRef.current),
      );
      bumpViewport();
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const onMouseDown = useCallback(
    (e: React.MouseEvent) => {
      if (!persistEnabled) return;
      e.preventDefault();
      loadSession(sessionId);
      dragTargetRef.current = {
        wideEpisode: wideEpisodeRef.current,
        previousManualChatWidth: wideEpisodeRef.current?.manualChatWidth,
        kind: effectiveKind,
        itemId: effectiveItemId,
        contentKey: activeContentKey,
        ownerId: content?.ownerId ?? null,
        hasFit,
        startClientX: e.clientX,
        startWindowWidth: typeof window === "undefined" ? 0 : window.innerWidth,
        startPx: resolvedWidth,
        moved: false,
        lastPx: resolvedWidth,
        previousItemState:
          effectiveItemId !== null ? itemStates.current.get(effectiveItemId) : undefined,
      };
      setIsDragging(true);
      addDragOverlay();
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
    },
    [
      addDragOverlay,
      persistEnabled,
      sessionId,
      effectiveKind,
      effectiveItemId,
      activeContentKey,
      content?.ownerId,
      hasFit,
      resolvedWidth,
    ],
  );

  const onDoubleClick = useCallback(() => {
    if (!persistEnabled) return;
    fitTargetRef.current = null;
    if (effectiveItemId !== null) {
      itemStates.current.delete(effectiveItemId);
    }
    const episode = wideEpisodeRef.current;
    if (episode !== null) {
      episode.recalledPanelWidth = undefined;
      episode.manualChatWidth =
        fitPx === null
          ? undefined
          : window.innerWidth -
            reservedRef.current -
            GAP_PX -
            computeAutoWidth(
              fitPx,
              minWidthRef.current,
              reservedRef.current,
              chatMinRef.current,
              chatAutoMin,
            );
    }
    actionVersionRef.current += 1;
    onRefitRef.current?.();
    bumpViewport();
  }, [persistEnabled, effectiveItemId, fitPx, chatAutoMin]);

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!persistEnabled) return;
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      loadSession(sessionId);
      const step = e.key === "ArrowLeft" ? 20 : -20;
      if (effectiveKind === null) {
        setStoredWidth(
          (prev) =>
            clamp(
              (prev ?? resolvedWidth) + step,
              minWidthRef.current,
              reservedRef.current,
              chatMinRef.current,
            ),
          true,
        );
        return;
      }
      const next = clamp(
        resolvedWidth + step,
        minWidthRef.current,
        reservedRef.current,
        chatMinRef.current,
      );
      if (next === resolvedWidth) return;
      fitTargetRef.current = null;
      const episode = wideEpisodeRef.current;
      if (episode !== null) {
        episode.manualChatWidth = window.innerWidth - reservedRef.current - GAP_PX - next;
        if (getPanelSizePreferencesSnapshot().rememberWidePanelDrag) {
          lastSelfWideDragRef.current = next;
          writePanelSizePreference("widePanelDragWidthPx", next);
        }
        bumpViewport();
        return;
      }
      if (effectiveItemId !== null) {
        itemStates.current.set(effectiveItemId, {
          ownerId: content?.ownerId ?? null,
          px: next,
          kind: effectiveKind,
          hasFit,
        });
      }
      if (!hasFit) {
        writePanelKindWidth(effectiveKind, next);
      }
      actionVersionRef.current += 1;
      bumpViewport();
    },
    [
      persistEnabled,
      sessionId,
      effectiveKind,
      effectiveItemId,
      content?.ownerId,
      hasFit,
      resolvedWidth,
    ],
  );

  // Drag listeners live only while a drag is active; moves coalesce to one rAF.
  useEffect(() => {
    if (!isDragging) return;
    let frame = 0;
    let pending: number | null = null;

    function flush() {
      frame = 0;
      const target = dragTargetRef.current;
      if (pending === null || !persistEnabledRef.current || !target) return;
      const next = clamp(pending, minWidthRef.current, reservedRef.current, chatMinRef.current);
      const sameTarget = target.wideEpisode
        ? target.wideEpisode === wideEpisodeRef.current
        : activeContentKeyRef.current === target.contentKey;
      const activeWidth = sameTarget ? resolvedWidthRef.current : target.lastPx;
      const movedFromActive = next !== activeWidth;
      if (movedFromActive) {
        target.moved = true;
        target.lastPx = next;
        if (sameTarget) {
          fitTargetRef.current = null;
        }
        if (target.wideEpisode !== null) {
          if (sameTarget) {
            target.wideEpisode.manualChatWidth =
              window.innerWidth - reservedRef.current - GAP_PX - next;
            bumpViewport();
          }
        } else if (target.kind === null) {
          setStoredWidth(next);
        } else if (target.itemId !== null) {
          itemStates.current.set(target.itemId, {
            ownerId: target.ownerId,
            px: next,
            kind: target.kind,
            hasFit: target.hasFit,
          });
          if (sameTarget) {
            actionVersionRef.current += 1;
            bumpViewport();
          }
        }
      }
      pending = null;
    }

    function onMouseMove(e: MouseEvent) {
      const target = dragTargetRef.current;
      if (!target) return;
      if (!target.moved && pending === null && e.clientX === target.startClientX) return;
      const currentWindowWidth =
        typeof window === "undefined" ? target.startWindowWidth : window.innerWidth;
      pending =
        e.clientX === target.startClientX && currentWindowWidth === target.startWindowWidth
          ? target.startPx
          : currentWindowWidth - e.clientX;
      if (frame === 0) frame = requestAnimationFrame(flush);
    }

    function stop() {
      if (frame !== 0) cancelAnimationFrame(frame);
      flush();
      const target = dragTargetRef.current;
      dragTargetRef.current = null;
      setIsDragging(false);
      removeDragOverlay();
      if (persistEnabledRef.current && target?.moved) {
        if (target.wideEpisode !== null) {
          if (
            target.wideEpisode === wideEpisodeRef.current &&
            getPanelSizePreferencesSnapshot().rememberWidePanelDrag
          ) {
            lastSelfWideDragRef.current = target.lastPx;
            writePanelSizePreference("widePanelDragWidthPx", target.lastPx);
          }
        } else if (target.kind === null) {
          persistStoredWidth();
        } else if (!target.hasFit) {
          writePanelKindWidth(target.kind, target.lastPx);
        }
      }
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    }

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", stop);
    return () => {
      if (frame !== 0) cancelAnimationFrame(frame);
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", stop);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
      removeDragOverlay();
    };
  }, [isDragging, removeDragOverlay]);

  const handleProps = useMemo(
    () => ({
      onMouseDown,
      onDoubleClick,
      onKeyDown,
      title: persistEnabled ? RESIZE_HANDLE_TITLE : undefined,
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize panel",
      "aria-disabled": !persistEnabled,
      tabIndex: persistEnabled ? 0 : -1,
    }),
    [onMouseDown, onDoubleClick, onKeyDown, persistEnabled],
  );

  // Kept for older desktop shells that lack the fit/release window protocol.
  const widthInWiderWindow = useCallback(() => {
    const chosen = sessionId === currentSessionId ? preferredWidth : effectiveRaw;
    return Math.max(minWidthPx, chosen ?? defaultWidthInWiderWindowPx());
  }, [sessionId, effectiveRaw, minWidthPx]);

  return {
    panelWidth: resolvedWidth,
    /** How much wider the window must get for the panel to leave the chat its width (legacy shell). */
    widthInWiderWindow,
    /** Total CSS content width needed for sidebar + gap + preferred chat + desired panel. */
    windowNeed,
    preferredContentWidth: preferredPanelWidth + chatMinWidthPx + GAP_PX,
    handleProps,
    isDragging,
  };
}
