import { useEffect } from "react";

import {
  olderPoolReading,
  providerUsageLimitsMatchesSource,
  type ProviderUsageLimitsSnapshot,
} from "@/lib/providerUsageLimits";
import {
  providerUsageLimitsForSource,
  usageContextProviderUsageKey,
  writeLastProviderUsageLimits,
  type UsageContextPreferences,
} from "@/lib/usageContextPreferences";

/**
 * Only unscoped sources can reuse a reading on a miss. A pool can change
 * members without changing its name, so keep only ordering evidence on a miss.
 */
export function useStableProviderUsageLimits({
  preferences,
  sourceKey,
  fresh,
  agentName,
  harness,
  pool,
  model,
}: {
  preferences: UsageContextPreferences;
  sourceKey: string;
  fresh: ProviderUsageLimitsSnapshot | null | undefined;
  agentName: string | null | undefined;
  harness: string | null | undefined;
  pool?: string | null;
  model?: string | null;
}): ProviderUsageLimitsSnapshot | null {
  const source = { agentName, harness, pool, model };
  const storageKey = usageContextProviderUsageKey(sourceKey, pool);
  const matchingFresh = providerUsageLimitsMatchesSource(fresh, source) ? fresh : null;
  const cached =
    providerUsageLimitsForSource(preferences, storageKey) ??
    (storageKey !== sourceKey ? providerUsageLimitsForSource(preferences, sourceKey) : null);
  // AG attribution is session-specific even when the source and model match.
  const matchingCached =
    cached?.provider !== "Antigravity" && providerUsageLimitsMatchesSource(cached, source)
      ? cached
      : null;
  const reading =
    matchingFresh && olderPoolReading(matchingFresh, matchingCached)
      ? matchingCached
      : matchingFresh;

  useEffect(() => {
    if (reading?.provider === "Antigravity") return;
    if (reading) {
      writeLastProviderUsageLimits(preferences, storageKey, reading);
    } else if (pool && matchingCached?.windows.length) {
      writeLastProviderUsageLimits(preferences, storageKey, { ...matchingCached, windows: [] });
    }
  }, [reading, preferences, storageKey, pool, matchingCached]);

  return pool !== undefined ? reading : (matchingFresh ?? matchingCached);
}
