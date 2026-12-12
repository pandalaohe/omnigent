import { useEffect, useState } from "react";

import {
  readUsageContextPreferences,
  USAGE_CONTEXT_CHANGED_EVENT,
  USAGE_CONTEXT_STORAGE_KEY,
  type UsageContextPreferences,
} from "@/lib/usageContextPreferences";

export function useUsageContextPreferences(): UsageContextPreferences {
  const [preferences, setPreferences] = useState(readUsageContextPreferences);

  useEffect(() => {
    const refresh = () => setPreferences(readUsageContextPreferences());
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === USAGE_CONTEXT_STORAGE_KEY) refresh();
    };
    window.addEventListener(USAGE_CONTEXT_CHANGED_EVENT, refresh);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(USAGE_CONTEXT_CHANGED_EVENT, refresh);
      window.removeEventListener("storage", onStorage);
    };
  }, []);

  return preferences;
}
