import {
  isUserPreferenceNamespaceDirty,
  queueAcknowledgedUserPreferencePatch,
  queueUserPreferencePatch,
} from "./userPreferencesSync";
import { normalizePeerReach, type PeerReachPreferences } from "./peerReach";

export const SESSION_COLLAB_STORAGE_KEY = "omnigent:session-collab";
export const SESSION_COLLAB_CHANGED_EVENT = "omnigent:session-collab-changed";
export const USER_PREFERENCES_DIRTY_STORAGE_KEY = "omnigent:user-preferences-dirty";
export const QUOTA_PERIOD_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/;
export const STANDING_APPROVAL_ITEM_MAX_CHARS = 240;
export const STANDING_APPROVAL_MAX_KINDS = 32;
export const STANDING_APPROVAL_MAX_EXCEPTIONS = 32;

/** Field names are the stored JSON keys the server accessor reads. */
export interface SessionCollabPreferences {
  /** Master switch: off hides the collaboration tools and refuses peer routes. */
  enabled: boolean;
  sessionRestrictions: "off" | "subagents" | "all";
  openRateCount: number;
  openRateWindowSeconds: number;
  relayDepthMax: number;
  pairRateCount: number;
  pairRateWindowSeconds: number;
  senderRateCount: number;
  senderRateWindowSeconds: number;
  duplicateWindowSeconds: number;
  undeliveredTtlSeconds: number;
  flowTimerEnabled: boolean;
  childKeepWarmEnabled: boolean;
  childKeepWarmClaudeIntervalSeconds: number;
  childKeepWarmCodexIntervalSeconds: number;
  childKeepWarmMaxSeconds: number;
  childCap: number | null;
  standingPassDefault: string[];
  quotaTightBelowPct: number;
  quotaLowBelowPct: number;
  quotaFloorPct: number | null;
  quotaPeriodDefault: string | null;
  quotaPeriods: Record<string, string>;
  quotaPeriodRules: { agent: string; model?: string; period: string }[];
  autoRotationEnabled: boolean;
  continuousChatAcrossRotation: boolean;
  autoRotationCompactions: number;
  autoRotationRemainingPct: number;
}

export type SessionCollabNumericField =
  | "openRateCount"
  | "openRateWindowSeconds"
  | "relayDepthMax"
  | "pairRateCount"
  | "pairRateWindowSeconds"
  | "senderRateCount"
  | "senderRateWindowSeconds"
  | "duplicateWindowSeconds"
  | "undeliveredTtlSeconds"
  | "childKeepWarmClaudeIntervalSeconds"
  | "childKeepWarmCodexIntervalSeconds"
  | "childKeepWarmMaxSeconds"
  | "autoRotationCompactions"
  | "autoRotationRemainingPct";

/** Accepted range per numeric field, in the stored unit (seconds for windows). */
export const SESSION_COLLAB_BOUNDS: Record<
  SessionCollabNumericField,
  { min: number; max: number }
> = {
  openRateCount: { min: 1, max: 100 },
  openRateWindowSeconds: { min: 60, max: 86400 },
  relayDepthMax: { min: 1, max: 100 },
  pairRateCount: { min: 1, max: 1000 },
  pairRateWindowSeconds: { min: 1, max: 3600 },
  senderRateCount: { min: 1, max: 10000 },
  senderRateWindowSeconds: { min: 60, max: 86400 },
  duplicateWindowSeconds: { min: 1, max: 86400 },
  undeliveredTtlSeconds: { min: 60, max: 604800 },
  childKeepWarmClaudeIntervalSeconds: { min: 300, max: 3540 },
  childKeepWarmCodexIntervalSeconds: { min: 300, max: 1740 },
  childKeepWarmMaxSeconds: { min: 3600, max: 172800 },
  autoRotationCompactions: { min: 1, max: 20 },
  autoRotationRemainingPct: { min: 1, max: 90 },
};

export const SESSION_COLLAB_DEFAULTS: SessionCollabPreferences = {
  enabled: true,
  sessionRestrictions: "subagents",
  openRateCount: 10,
  openRateWindowSeconds: 60,
  relayDepthMax: 30,
  pairRateCount: 6,
  pairRateWindowSeconds: 60,
  senderRateCount: 60,
  senderRateWindowSeconds: 600,
  duplicateWindowSeconds: 60,
  undeliveredTtlSeconds: 86400,
  flowTimerEnabled: true,
  childKeepWarmEnabled: false,
  childKeepWarmClaudeIntervalSeconds: 3300,
  childKeepWarmCodexIntervalSeconds: 1500,
  childKeepWarmMaxSeconds: 28800,
  childCap: null,
  standingPassDefault: [],
  quotaTightBelowPct: 50,
  quotaLowBelowPct: 20,
  quotaFloorPct: null,
  quotaPeriodDefault: null,
  quotaPeriods: {},
  quotaPeriodRules: [],
  autoRotationEnabled: false,
  continuousChatAcrossRotation: true,
  autoRotationCompactions: 4,
  autoRotationRemainingPct: 25,
};

function normalizeInteger(value: unknown, field: SessionCollabNumericField): number {
  const fallback = SESSION_COLLAB_DEFAULTS[field];
  if (typeof value !== "number" || !Number.isInteger(value)) return fallback;
  const { min, max } = SESSION_COLLAB_BOUNDS[field];
  if (value < min || value > max) return fallback;
  return value;
}

function normalizeBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function normalizePercentage(value: unknown, min: number, max: number): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max
    ? value
    : null;
}

function normalizeQuotaPeriods(value: unknown): SessionCollabPreferences["quotaPeriods"] {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const raw = value as Record<string, unknown>;
  return Object.fromEntries(
    Object.entries(raw).filter((entry): entry is [string, string] => {
      const [product, period] = entry;
      return product.length > 0 && typeof period === "string" && QUOTA_PERIOD_PATTERN.test(period);
    }),
  );
}

function normalizeQuotaPeriod(value: unknown): string | null {
  return typeof value === "string" && QUOTA_PERIOD_PATTERN.test(value) ? value : null;
}

function normalizePreferences(value: unknown): SessionCollabPreferences {
  if (!value || typeof value !== "object" || Array.isArray(value))
    return { ...SESSION_COLLAB_DEFAULTS, quotaPeriods: {} };
  const raw = value as Record<string, unknown>;
  const standingPassDefault =
    raw.standingPassDefault !== undefined ? raw.standingPassDefault : raw.standingApprovalDefault;
  const low = normalizePercentage(raw.quotaLowBelowPct, 0, 100);
  const tight = normalizePercentage(raw.quotaTightBelowPct, 0, 100);
  const validThresholds = low !== null && tight !== null && low > 0 && low < tight;
  return {
    enabled: normalizeBoolean(raw.enabled, SESSION_COLLAB_DEFAULTS.enabled),
    sessionRestrictions:
      raw.sessionRestrictions === "off" || raw.sessionRestrictions === "all"
        ? raw.sessionRestrictions
        : "subagents",
    openRateCount: normalizeInteger(raw.openRateCount, "openRateCount"),
    openRateWindowSeconds: normalizeInteger(raw.openRateWindowSeconds, "openRateWindowSeconds"),
    relayDepthMax: normalizeInteger(raw.relayDepthMax, "relayDepthMax"),
    pairRateCount: normalizeInteger(raw.pairRateCount, "pairRateCount"),
    pairRateWindowSeconds: normalizeInteger(raw.pairRateWindowSeconds, "pairRateWindowSeconds"),
    senderRateCount: normalizeInteger(raw.senderRateCount, "senderRateCount"),
    senderRateWindowSeconds: normalizeInteger(
      raw.senderRateWindowSeconds,
      "senderRateWindowSeconds",
    ),
    duplicateWindowSeconds: normalizeInteger(raw.duplicateWindowSeconds, "duplicateWindowSeconds"),
    undeliveredTtlSeconds: normalizeInteger(raw.undeliveredTtlSeconds, "undeliveredTtlSeconds"),
    flowTimerEnabled: normalizeBoolean(
      raw.flowTimerEnabled,
      SESSION_COLLAB_DEFAULTS.flowTimerEnabled,
    ),
    childKeepWarmEnabled: normalizeBoolean(
      raw.childKeepWarmEnabled,
      SESSION_COLLAB_DEFAULTS.childKeepWarmEnabled,
    ),
    childKeepWarmClaudeIntervalSeconds: normalizeInteger(
      raw.childKeepWarmClaudeIntervalSeconds,
      "childKeepWarmClaudeIntervalSeconds",
    ),
    childKeepWarmCodexIntervalSeconds: normalizeInteger(
      raw.childKeepWarmCodexIntervalSeconds,
      "childKeepWarmCodexIntervalSeconds",
    ),
    childKeepWarmMaxSeconds: normalizeInteger(
      raw.childKeepWarmMaxSeconds,
      "childKeepWarmMaxSeconds",
    ),
    childCap:
      typeof raw.childCap === "number" && Number.isSafeInteger(raw.childCap) && raw.childCap >= 1
        ? raw.childCap
        : null,
    standingPassDefault:
      Array.isArray(standingPassDefault) &&
      standingPassDefault.length <= STANDING_APPROVAL_MAX_KINDS &&
      standingPassDefault.every(
        (kind: unknown) =>
          typeof kind === "string" &&
          kind.trim().length > 0 &&
          [...kind].length <= STANDING_APPROVAL_ITEM_MAX_CHARS,
      )
        ? [
            ...new Set(
              (standingPassDefault as string[]).map((kind) => kind.trim().replace(/\s+/g, " ")),
            ),
          ]
        : [],
    quotaTightBelowPct: validThresholds ? tight : SESSION_COLLAB_DEFAULTS.quotaTightBelowPct,
    quotaLowBelowPct: validThresholds ? low : SESSION_COLLAB_DEFAULTS.quotaLowBelowPct,
    quotaFloorPct: normalizePercentage(raw.quotaFloorPct, 0, 100),
    quotaPeriodDefault: normalizeQuotaPeriod(raw.quotaPeriodDefault),
    quotaPeriods: normalizeQuotaPeriods(raw.quotaPeriods),
    quotaPeriodRules: Array.isArray(raw.quotaPeriodRules)
      ? raw.quotaPeriodRules
          .filter((row): row is SessionCollabPreferences["quotaPeriodRules"][number] =>
            Boolean(
              row &&
              typeof row === "object" &&
              typeof row.agent === "string" &&
              row.agent.trim() &&
              (row.model === undefined || (typeof row.model === "string" && row.model.trim())) &&
              typeof row.period === "string" &&
              QUOTA_PERIOD_PATTERN.test(row.period),
            ),
          )
          .map(({ agent, model, period }) => ({
            agent,
            ...(model === undefined ? {} : { model }),
            period,
          }))
      : [],
    autoRotationEnabled: normalizeBoolean(
      raw.autoRotationEnabled,
      SESSION_COLLAB_DEFAULTS.autoRotationEnabled,
    ),
    continuousChatAcrossRotation: normalizeBoolean(
      raw.continuousChatAcrossRotation,
      SESSION_COLLAB_DEFAULTS.continuousChatAcrossRotation,
    ),
    autoRotationCompactions: normalizeInteger(
      raw.autoRotationCompactions,
      "autoRotationCompactions",
    ),
    autoRotationRemainingPct: normalizeInteger(
      raw.autoRotationRemainingPct,
      "autoRotationRemainingPct",
    ),
  };
}

export function isSessionCollabPreferencesDefault(preferences: SessionCollabPreferences): boolean {
  return (Object.keys(SESSION_COLLAB_DEFAULTS) as (keyof SessionCollabPreferences)[]).every(
    (key) =>
      key === "standingPassDefault"
        ? preferences.standingPassDefault.length === 0
        : key === "quotaPeriodRules"
          ? preferences.quotaPeriodRules.length === 0
          : key === "quotaPeriods"
            ? Object.keys(preferences.quotaPeriods).length === 0
            : preferences[key] === SESSION_COLLAB_DEFAULTS[key],
  );
}

export function readSessionCollabPreferences(): SessionCollabPreferences {
  if (typeof window === "undefined") return { ...SESSION_COLLAB_DEFAULTS, quotaPeriods: {} };
  try {
    const raw = window.localStorage.getItem(SESSION_COLLAB_STORAGE_KEY);
    return raw
      ? normalizePreferences(JSON.parse(raw))
      : { ...SESSION_COLLAB_DEFAULTS, quotaPeriods: {} };
  } catch {
    return { ...SESSION_COLLAB_DEFAULTS, quotaPeriods: {} };
  }
}

/**
 * Mirror the keep-warm child switch into the legacy namespace.
 *
 * Used by the keep-warm settings, which own that switch now: a rolled-back
 * client still sees the same behaviour. The stored object is merged, never
 * replaced, so every legacy key survives; the namespace is patched even when
 * the merged value equals the defaults (a full write would delete it).
 */
export function mirrorLegacyChildKeepWarm(childKeepWarmEnabled: boolean): void {
  if (typeof window === "undefined") return;
  let merged: Record<string, unknown> = {};
  try {
    const raw = window.localStorage.getItem(SESSION_COLLAB_STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as unknown) : null;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      merged = { ...(parsed as Record<string, unknown>) };
    }
  } catch {
    // A corrupt cache is simply replaced by the merged value below.
  }
  merged.childKeepWarmEnabled = childKeepWarmEnabled;
  try {
    window.localStorage.setItem(SESSION_COLLAB_STORAGE_KEY, JSON.stringify(merged));
  } catch {
    // Storage denial or quota exhaustion must not break the keep-warm save.
  }
  window.dispatchEvent(new Event(SESSION_COLLAB_CHANGED_EVENT));
  queueUserPreferencePatch("session_collab", { childKeepWarmEnabled });
}

export function isSessionCollabPreferenceDirty(rawDirty?: string | null): boolean {
  return isUserPreferenceNamespaceDirty("session_collab", rawDirty);
}

function persistNormalizedPreferences(normalized: SessionCollabPreferences): void {
  try {
    const raw = JSON.parse(window.localStorage.getItem(SESSION_COLLAB_STORAGE_KEY) || "{}");
    const previous = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    window.localStorage.setItem(
      SESSION_COLLAB_STORAGE_KEY,
      JSON.stringify({ ...previous, ...normalized }),
    );
  } catch {
    // Storage denial or quota exhaustion must not break the settings page.
  }
  window.dispatchEvent(new Event(SESSION_COLLAB_CHANGED_EVENT));
}

function collabDelta(
  previous: SessionCollabPreferences,
  next: SessionCollabPreferences,
): Partial<SessionCollabPreferences> {
  return Object.fromEntries(
    Object.keys(next)
      .filter((key) => {
        const field = key as keyof SessionCollabPreferences;
        return JSON.stringify(previous[field]) !== JSON.stringify(next[field]);
      })
      .map((key) => [key, next[key as keyof SessionCollabPreferences]]),
  );
}

export function readPeerReachPreferences(): PeerReachPreferences | null {
  try {
    const raw = window.localStorage.getItem(SESSION_COLLAB_STORAGE_KEY);
    return normalizePeerReach(raw === null ? null : JSON.parse(raw));
  } catch {
    return null;
  }
}

export function savePeerReachPreferences(
  patch: Partial<PeerReachPreferences> & { enabled?: boolean },
): Promise<void> {
  return queueAcknowledgedUserPreferencePatch("session_collab", patch);
}

export function writeSessionCollabPreferences(preferences: SessionCollabPreferences): void {
  if (typeof window === "undefined") return;
  const normalized = normalizePreferences(preferences);
  const patch = collabDelta(readSessionCollabPreferences(), normalized);
  if (Object.keys(patch).length) queueUserPreferencePatch("session_collab", patch);
  persistNormalizedPreferences(normalized);
}

export async function saveSessionCollabPreferences(
  preferences: SessionCollabPreferences,
  signal?: AbortSignal,
): Promise<void> {
  if (typeof window === "undefined") return;
  const normalized = normalizePreferences(preferences);
  const patch = collabDelta(readSessionCollabPreferences(), normalized);
  if (!Object.keys(patch).length) return;
  const patchPromise = queueAcknowledgedUserPreferencePatch("session_collab", patch, signal);
  persistNormalizedPreferences(normalized);
  await patchPromise;
}
