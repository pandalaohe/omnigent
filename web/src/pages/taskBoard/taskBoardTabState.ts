import { createContext, useContext, useLayoutEffect, useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useLocation } from "@/lib/routing";
import { taskBoardScope } from "@/lib/userPreferencesSync";
import type { BoardFilters } from "./BoardFilterBar";
import type { BoardPage } from "./taskBoardPreferences";

export const BoardTabState = createContext<Map<string, unknown> | null>(null);

interface BoardTabMemory {
  tabState: Map<string, unknown>;
  tabRoutes: Map<BoardPage, { hash: string; search: string }>;
  tabScroll: Map<BoardPage, number>;
  filters: Map<string, BoardFilters>;
}

const boardMemory = new WeakMap<
  QueryClient,
  { owner: string; paths: Map<string, BoardTabMemory> }
>();

export function useBoardTabMemory() {
  const client = useQueryClient();
  const { pathname } = useLocation();
  let owner = "";
  try {
    owner = taskBoardScope();
  } catch {
    // Device storage may be unavailable. The route's in-memory state still works.
  }
  let entry = boardMemory.get(client);
  if (entry?.owner !== owner) {
    entry = { owner, paths: new Map() };
    boardMemory.set(client, entry);
  }
  let state = entry.paths.get(pathname);
  if (!state) {
    state = {
      tabState: new Map(),
      tabRoutes: new Map(),
      tabScroll: new Map(),
      filters: new Map(),
    };
    entry.paths.set(pathname, state);
  }
  return { state, owner };
}

/** Keep a tab's UI state while its content and data subscriptions are unmounted. */
export function useBoardTabState<T>(key: string, initial: T | (() => T)) {
  const states = useContext(BoardTabState);
  const [value, setValue] = useState<T>(() =>
    states?.has(key)
      ? (states.get(key) as T)
      : typeof initial === "function"
        ? (initial as () => T)()
        : initial,
  );
  useLayoutEffect(() => {
    states?.set(key, value);
  }, [key, states, value]);
  return [value, setValue] as const;
}
