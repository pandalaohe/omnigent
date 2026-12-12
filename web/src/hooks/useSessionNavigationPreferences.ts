import { useEffect, useState } from "react";

import {
  readSessionNavigationPreferences,
  SESSION_NAVIGATION_CHANGED_EVENT,
  SESSION_NAVIGATION_STORAGE_KEY,
  type SessionNavigationPreferences,
} from "@/lib/sessionNavigationPreferences";

export function useSessionNavigationPreferences(): SessionNavigationPreferences {
  const [preferences, setPreferences] = useState(readSessionNavigationPreferences);

  useEffect(() => {
    const refresh = () => setPreferences(readSessionNavigationPreferences());
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === SESSION_NAVIGATION_STORAGE_KEY) refresh();
    };
    window.addEventListener(SESSION_NAVIGATION_CHANGED_EVENT, refresh);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(SESSION_NAVIGATION_CHANGED_EVENT, refresh);
      window.removeEventListener("storage", onStorage);
    };
  }, []);

  return preferences;
}
