import { useLayoutEffect, useRef, useState, type RefObject } from "react";
import {
  LEGACY_BOARD_ROUTE_VIEW_KEY,
  hasTaskBoardLegacyFallback,
  readTaskBoardCache,
} from "@/lib/userPreferencesSync";
import { useBoardPreferences } from "./taskBoardPreferences";
import { packPages } from "./boardPaging";
import type { RouteLane } from "./taskBoardRouteModel";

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
export function useRouteViewSettings() {
  const [preferences, save, storage] = useBoardPreferences();
  const settings =
    storage === "memory"
      ? { scope: preferences.routeScope, rows: preferences.routeRows, pins: preferences.pins }
      : readRouteView();
  const update = (patch: Partial<RouteViewSettings>) => {
    save({
      ...(patch.scope && { routeScope: patch.scope }),
      ...(patch.rows && { routeRows: patch.rows }),
      ...(patch.pins && { pins: patch.pins }),
    });
  };
  return [settings, update] as const;
}

export function toggleRoutePin(pins: RoutePins, kind: keyof RoutePins, id: string, pin: boolean) {
  if (pins[kind].includes(id) === pin) return pins;
  return {
    ...pins,
    [kind]: pin ? [...pins[kind], id] : pins[kind].filter((entry) => entry !== id),
  };
}

/** Replace the reordered slots while leaving lanes from other pages, filters and modes in place. */
export function mergeRouteLaneOrder(previous: string[], current: string[], reordered: string[]) {
  const ids = new Set(reordered);
  let index = 0;
  return [...new Set([...previous, ...current])].map((id) =>
    ids.has(id) ? reordered[index++] : id,
  );
}

export function useNarrowRouteLanes(container: RefObject<HTMLDivElement | null>) {
  const [narrow, setNarrow] = useState(false);
  useLayoutEffect(() => {
    const element = container.current;
    if (!element) return;
    const measure = () => {
      const width = element.getBoundingClientRect().width;
      if (width > 0) setNarrow(width <= 620);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [container]);
  return narrow;
}

/** Hold lane membership while the selected page has an open fold or the side panel is open. */
export function useRoutePages(
  lanes: RouteLane[],
  unitsOf: (lane: RouteLane) => number,
  {
    maxUnits,
    key,
    sidePanelOpen,
    openLaneIds,
  }: {
    maxUnits: number;
    key: string;
    sidePanelOpen: boolean;
    openLaneIds: ReadonlySet<string>;
  },
) {
  const [snapshot, setSnapshot] = useState<{ key: string; slots: string[][] } | null>(null);
  const [selection, setSelection] = useState<{ key: string; anchor: string | undefined }>({
    key,
    anchor: undefined,
  });
  const visible = new Set(lanes.map(({ id }) => id));
  const locate = (slots: string[][]) => {
    const anchorSlot =
      selection.key === key
        ? slots.findIndex((ids) => selection.anchor !== undefined && ids.includes(selection.anchor))
        : -1;
    const pages = slots
      .map((ids, index) => ({ ids: ids.filter((id) => visible.has(id)), index }))
      .filter(({ ids }) => ids.length);
    const nextPage = pages.findIndex(({ index }) => index >= anchorSlot);
    const page = nextPage >= 0 ? nextPage : Math.max(0, pages.length - 1);
    return { pages, page, current: pages[page]?.ids ?? [], anchorSlot };
  };
  const previous = snapshot?.key === key ? locate(snapshot.slots) : null;
  const isFrozen = (ids: string[]) => sidePanelOpen || ids.some((id) => openLaneIds.has(id));
  const held =
    previous && (!visible.size || previous.pages.length) && isFrozen(previous.current)
      ? previous
      : null;
  const packed = () => packPages(lanes, unitsOf, maxUnits).map((page) => page.map(({ id }) => id));
  const slots = held ? snapshot!.slots : packed();
  const { pages, page, current, anchorSlot } = held ?? locate(slots);
  if (!held && isFrozen(current)) setSnapshot({ key, slots });
  else if (!held && snapshot) setSnapshot(null);
  if (selection.key !== key || (anchorSlot < 0 && selection.anchor !== current[0]))
    setSelection({ key, anchor: current[0] });
  return {
    current,
    page,
    pageCount: pages.length,
    setPage: (index: number) => {
      const anchor = pages[index]?.ids[0];
      if (anchor !== undefined) setSelection({ key, anchor });
    },
  };
}

/** Keep the previous array while every element is the same object, so memoized work survives. */
export function useStableList<T>(list: T[]): T[] {
  const previous = useRef(list);
  const last = previous.current;
  if (last !== list && (last.length !== list.length || list.some((item, i) => item !== last[i])))
    previous.current = list;
  return previous.current;
}
