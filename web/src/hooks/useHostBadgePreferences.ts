import { useSyncExternalStore } from "react";

import {
  HOST_BADGES_CHANGED_EVENT,
  HOST_BADGES_STORAGE_KEY,
  readHostBadgePreferences,
  type HostBadgePreferences,
} from "@/lib/hostBadgePreferences";
import { isStorageEventFor } from "@/lib/storedChoicePreference";

const EMPTY_BADGE_PREFERENCES: HostBadgePreferences = {};

function subscribe(listener: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  const onStorage = (event: StorageEvent) => {
    if (isStorageEventFor(event, HOST_BADGES_STORAGE_KEY)) listener();
  };
  window.addEventListener(HOST_BADGES_CHANGED_EVENT, listener);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(HOST_BADGES_CHANGED_EVENT, listener);
    window.removeEventListener("storage", onStorage);
  };
}

export function useHostBadgePreferences(): HostBadgePreferences {
  return useSyncExternalStore(subscribe, readHostBadgePreferences, () => EMPTY_BADGE_PREFERENCES);
}
