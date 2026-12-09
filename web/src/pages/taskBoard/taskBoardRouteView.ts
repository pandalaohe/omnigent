import {
  LEGACY_BOARD_ROUTE_VIEW_KEY,
  hasTaskBoardLegacyFallback,
  readTaskBoardCache,
} from "@/lib/userPreferencesSync";

export const ROUTE_VIEW_KEY = LEGACY_BOARD_ROUTE_VIEW_KEY;
export interface RoutePins {
  groups: string[];
  tasks: string[];
}
export interface RouteViewSettings {
  scope: "unfinished" | "all";
  rows: "compact" | "final";
  pins: RoutePins;
}
export const routeViewDefaults: RouteViewSettings = {
  scope: "unfinished",
  rows: "compact",
  pins: { groups: [], tasks: [] },
};
const strings = (value: unknown) =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
export function readRouteView(): RouteViewSettings {
  try {
    const synced = readTaskBoardCache();
    const legacy = hasTaskBoardLegacyFallback()
      ? JSON.parse(localStorage.getItem(ROUTE_VIEW_KEY) ?? "{}")
      : {};
    const value = synced === null ? {} : JSON.parse(synced);
    return {
      scope: (value?.routeScope ?? legacy?.scope) === "all" ? "all" : "unfinished",
      rows: (value?.routeRows ?? legacy?.rows) === "final" ? "final" : "compact",
      pins: {
        groups: strings((value?.pins ?? legacy?.pins)?.groups),
        tasks: strings((value?.pins ?? legacy?.pins)?.tasks),
      },
    };
  } catch {
    return routeViewDefaults;
  }
}
