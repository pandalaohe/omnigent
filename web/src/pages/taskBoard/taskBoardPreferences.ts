import { createContext, useContext, useEffect, useRef, useState } from "react";
import { isThemePalette, type ThemePalette } from "@/lib/themePalette";
import {
  LEGACY_BOARD_DISPLAY_KEY,
  TASK_BOARD_PREFERENCES_EVENT,
  TASK_BOARD_SAVE_FAILED_KEY,
  TASK_BOARD_LEGACY_IMPORTED_KEY,
  TASK_BOARD_STORAGE_KEY,
  hasTaskBoardLegacyFallback,
  queueUserPreferencePatch,
  readTaskBoardCache,
  taskBoardSaveFailed,
} from "@/lib/userPreferencesSync";
import type { RouteMode } from "./taskBoardRouteData";
import type { RoutePins, RouteViewSettings } from "./taskBoardRouteView";
import type { BoardFilters, SavedBoardFilter, useBoardFilters } from "./BoardFilterBar";
import type { useBoardSidePanel } from "./SidePanel";
import { DEFAULT_PAGE_UNITS } from "./boardPaging";

export const BOARD_PREFERENCES_KEY = TASK_BOARD_STORAGE_KEY;
export const QUOTA_ORDER_LIMIT = 64;
export const DOC_FILTER_LIMIT = 20;
export const docFilterKinds = ["all", "html", "md", "image", "pdf", "other"] as const;
export type DocFilterKind = (typeof docFilterKinds)[number];
export const docFilterTimes = ["today", "7d", "all"] as const;
export type DocFilterTime = (typeof docFilterTimes)[number];
export interface BoardDocFilter {
  id: string;
  name: string;
  q: string;
  suffix: string;
  kind: DocFilterKind;
  time: DocFilterTime;
}
export const boardViews = [
  "overview",
  "sessions",
  "routes",
  "timeline",
  "documents",
  "history",
] as const;
export const legacyBoardViews = ["log", "today"] as const;
export const routeModes = ["group", "project", "host", "time"] as const;
export type BoardView = (typeof boardViews)[number];
export type AnyBoardView = BoardView | (typeof legacyBoardViews)[number];
export type BoardPage = AnyBoardView | "settings";

export function boardPageFromHash(hash: string): BoardPage | undefined {
  const tab = new URLSearchParams(hash.slice(1)).get("tab");
  if (tab === "tl") return "timeline";
  if (tab === "settings") return tab;
  return boardViews.find((view) => view === tab) ?? legacyBoardViews.find((view) => view === tab);
}
export interface SavedBoardView extends SavedBoardFilter {
  mode: RouteMode;
  foldShelved?: boolean;
  foldedLanes?: string[];
}
export type BoardViewControls = Pick<
  ReturnType<typeof useBoardFilters>,
  "filters" | "onFilterChange"
> & {
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  preferences: BoardPreferences;
  updatePreferences: (change: BoardPreferenceChange) => boolean;
};
export interface BoardPreferences {
  view: AnyBoardView | "settings";
  mode: RouteMode;
  defaultView: AnyBoardView;
  defaultMode: RouteMode;
  theme: "system" | "light" | "dark";
  palette: ThemePalette;
  refresh: number;
  lodStation: number;
  lodPhase: number;
  boardHours: number;
  watch: number;
  focus: string[];
  aliases: Record<string, string>;
  hiddenSources: string[];
  /** Usage account ids in the user's order; unplaced accounts follow by highest use. */
  quotaOrder: string[];
  askPrefixes: string[];
  hostAliases: Record<string, string>;
  pins: RoutePins;
  laneOrder: string[];
  savedViews: SavedBoardView[];
  savedFilters: SavedBoardFilter[];
  docFilters?: BoardDocFilter[];
  doneDays: number;
  doneMin: number;
  maxUnits: number;
  replyTier: boolean;
  routeScope: RouteViewSettings["scope"];
  routeRows: RouteViewSettings["rows"];
}
export type BoardPreferenceChange = Partial<Omit<BoardPreferences, "hostAliases">> & {
  hostAliases?: Record<string, string | null>;
};
export const boardDefaults: BoardPreferences = {
  view: "overview",
  mode: "group",
  focus: [],
  aliases: {},
  hiddenSources: [],
  quotaOrder: [],
  defaultView: "overview",
  defaultMode: "group",
  theme: "system",
  palette: "omni",
  refresh: 60,
  lodStation: 2,
  lodPhase: 14,
  boardHours: 24,
  watch: 80,
  askPrefixes: [],
  hostAliases: {},
  pins: { groups: [], tasks: [] },
  laneOrder: [],
  savedViews: [],
  savedFilters: [],
  doneDays: 3,
  doneMin: 3,
  maxUnits: DEFAULT_PAGE_UNITS,
  replyTier: false,
  routeScope: "unfinished",
  routeRows: "compact",
};
const choice = (value: unknown, options: number[], fallback: number) =>
  typeof value === "number" && options.includes(value) ? value : fallback;
const strings = (value: unknown) =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
const stringRecord = (value: unknown) =>
  Object.fromEntries(
    Object.entries(record(value)).filter(
      (entry): entry is [string, string] => typeof entry[1] === "string",
    ),
  );
const bounded = (value: unknown, min: number, max: number, fallback: number) =>
  typeof value === "number" && Number.isInteger(value) && value >= min && value <= max
    ? value
    : fallback;
const modeOf = (value: unknown): RouteMode => routeModes.find((mode) => mode === value) ?? "group";
function savedFilters(value: unknown): SavedBoardFilter[] {
  return Array.isArray(value)
    ? value.flatMap((item) => {
        const { id, name, filters } = record(item);
        return typeof id === "string" && typeof name === "string"
          ? [{ id, name, filters: stringRecord(filters) as BoardFilters }]
          : [];
      })
    : [];
}
function parseDocFilters(value: unknown): BoardDocFilter[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value
    .flatMap((item) => {
      const entry = record(item);
      const id = typeof entry.id === "string" ? entry.id.trim() : "";
      const name = typeof entry.name === "string" ? entry.name.trim() : "";
      if (!id || id.length > 64 || !name || name.length > 40) return [];
      const q = typeof entry.q === "string" ? entry.q.slice(0, 200) : "";
      const suffix = typeof entry.suffix === "string" ? entry.suffix.slice(0, 200) : "";
      const kind = docFilterKinds.includes(entry.kind as DocFilterKind)
        ? (entry.kind as DocFilterKind)
        : "all";
      const time = docFilterTimes.includes(entry.time as DocFilterTime)
        ? (entry.time as DocFilterTime)
        : "7d";
      return [{ id, name, q, suffix, kind, time }];
    })
    .slice(0, DOC_FILTER_LIMIT);
}
function savedViews(value: unknown): SavedBoardView[] {
  return Array.isArray(value)
    ? value.flatMap((item) => {
        const [filter] = savedFilters([item]);
        const view = record(item);
        return filter
          ? [
              {
                ...filter,
                mode: modeOf(view.mode),
                foldShelved: view.foldShelved === true,
                foldedLanes: strings(view.foldedLanes),
              },
            ]
          : [];
      })
    : [];
}
type StorageState = "local" | "memory" | "invalid" | "failed";
function readPreferences(): { preferences: BoardPreferences; storage: StorageState } {
  try {
    const cached = readTaskBoardCache();
    const saved = JSON.parse(cached ?? "{}");
    const legacy = hasTaskBoardLegacyFallback()
      ? localStorage.getItem(LEGACY_BOARD_DISPLAY_KEY)
      : null;
    let legacyValue: unknown = {};
    try {
      legacyValue = JSON.parse(legacy ?? "{}");
    } catch (error) {
      if (cached === null) throw error;
    }
    if (
      !saved ||
      typeof saved !== "object" ||
      Array.isArray(saved) ||
      (cached === null &&
        (!legacyValue || typeof legacyValue !== "object" || Array.isArray(legacyValue)))
    )
      return { preferences: boardDefaults, storage: "invalid" };
    const value = { ...record(legacyValue), ...saved };
    // The former log view is now a history query preset.
    if (value.defaultView === "log") value.defaultView = "history";
    const allSupportedViews: readonly string[] = [...boardViews, ...legacyBoardViews];
    const defaultView: AnyBoardView =
      typeof value.defaultView === "string" && allSupportedViews.includes(value.defaultView)
        ? (value.defaultView as AnyBoardView)
        : "overview";
    const defaultMode = modeOf(value.defaultMode);
    const valid =
      (value.defaultView == null ||
        (typeof value.defaultView === "string" && allSupportedViews.includes(value.defaultView))) &&
      (value.defaultMode == null ||
        value.defaultMode === "order" ||
        routeModes.includes(value.defaultMode)) &&
      (value.theme == null || ["system", "light", "dark"].includes(value.theme)) &&
      (value.palette == null || isThemePalette(value.palette)) &&
      Object.entries({
        refresh: [0, 30, 60, 300],
        lodStation: [1, 2, 3],
        lodPhase: [7, 14, 30],
        boardHours: [12, 24, 48, 72],
        watch: [60, 70, 75, 80, 85, 90],
      }).every(([key, options]) => value[key] == null || options.includes(value[key]));
    return {
      storage: taskBoardSaveFailed() ? "failed" : valid ? "local" : "invalid",
      preferences: {
        ...boardDefaults,
        defaultView,
        defaultMode,
        view: defaultView,
        mode: defaultMode,
        theme: ["light", "dark"].includes(value.theme) ? value.theme : "system",
        palette: isThemePalette(value.palette) ? value.palette : "omni",
        refresh: choice(value.refresh, [0, 30, 60, 300], 60),
        lodStation: choice(value.lodStation, [1, 2, 3], 2),
        lodPhase: choice(value.lodPhase, [7, 14, 30], 14),
        boardHours: choice(value.boardHours, [12, 24, 48, 72], 24),
        watch: choice(value.watch, [60, 70, 75, 80, 85, 90], 80),
        focus: strings(value.focus),
        hiddenSources: strings(value.hiddenSources),
        askPrefixes: strings(value.askPrefixes).slice(0, 10),
        // Accounts pinned by earlier versions lead the order until the next order save clears them.
        quotaOrder: [
          ...new Set([...strings(value.pinnedQuota), ...strings(value.quotaOrder)]),
        ].slice(0, QUOTA_ORDER_LIMIT),
        aliases: stringRecord(value.aliases),
        hostAliases: stringRecord(value.hostAliases),
        pins: { groups: strings(value.pins?.groups), tasks: strings(value.pins?.tasks) },
        laneOrder: strings(value.laneOrder),
        savedFilters: savedFilters(value.savedFilters),
        savedViews: savedViews(value.savedViews),
        docFilters: parseDocFilters(value.docFilters),
        doneDays: bounded(value.doneDays, 0, 90, boardDefaults.doneDays),
        doneMin: bounded(value.doneMin, 0, 50, boardDefaults.doneMin),
        maxUnits: bounded(value.maxUnits, 1, 50, boardDefaults.maxUnits),
        replyTier: value.replyTier === true,
        routeScope: value.routeScope === "all" ? "all" : "unfinished",
        routeRows: value.routeRows === "final" ? "final" : "compact",
      },
    };
  } catch (error) {
    return {
      preferences: boardDefaults,
      storage: error instanceof SyntaxError ? "invalid" : "memory",
    };
  }
}
export function useBoardPreferences() {
  const [state, setState] = useState(readPreferences);
  const selection = useRef<Pick<Partial<BoardPreferences>, "view" | "mode">>({});
  useEffect(() => {
    const reload = () => {
      const next = readPreferences();
      setState({ ...next, preferences: { ...next.preferences, ...selection.current } });
    };
    const storage = (event: StorageEvent) => {
      if (
        event.key === BOARD_PREFERENCES_KEY ||
        event.key === TASK_BOARD_SAVE_FAILED_KEY ||
        event.key === TASK_BOARD_LEGACY_IMPORTED_KEY ||
        event.key === null
      )
        reload();
    };
    window.addEventListener(TASK_BOARD_PREFERENCES_EVENT, reload);
    window.addEventListener("storage", storage);
    return () => {
      window.removeEventListener(TASK_BOARD_PREFERENCES_EVENT, reload);
      window.removeEventListener("storage", storage);
    };
  }, []);
  const update = ({ view, mode, hostAliases, ...change }: BoardPreferenceChange): boolean => {
    const next = {
      ...state.preferences,
      ...change,
      view: view ?? state.preferences.view,
      mode: mode ?? state.preferences.mode,
      hostAliases: hostAliases
        ? stringRecord({ ...state.preferences.hostAliases, ...hostAliases })
        : state.preferences.hostAliases,
    };
    selection.current = { view: next.view, mode: next.mode };
    if (!Object.keys(change).length && !hostAliases) {
      setState({ ...state, preferences: next });
      return state.storage !== "memory";
    }
    try {
      queueUserPreferencePatch("task_board", {
        ...change,
        ...(change.quotaOrder && { pinnedQuota: [] }),
        ...(hostAliases && { hostAliases }),
      });
      const fresh = readPreferences();
      setState({ ...fresh, preferences: { ...fresh.preferences, ...selection.current } });
      return true;
    } catch {
      setState({ preferences: next, storage: "memory" });
      return false;
    }
  };
  return [state.preferences, update, state.storage] as const;
}

export const BoardRefreshContext = createContext(60);
export function useBoardCadence() {
  const seconds = useContext(BoardRefreshContext);
  return () =>
    document.visibilityState === "visible" && seconds > 0 ? seconds * 1000 : (false as const);
}
