import { createContext, useContext, useLayoutEffect, useState } from "react";

export const BoardTabState = createContext<Map<string, unknown> | null>(null);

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
