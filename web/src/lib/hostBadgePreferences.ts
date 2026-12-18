import { validateAgentBadgeLabel } from "./agentBadgePreferences";
import { patchHostColor } from "./hostColorPreferences";
import {
  AUTO_HOST_BADGE_PATTERN,
  AUTO_HOST_COLOR,
  HOST_BADGE_PATTERNS,
  isHostBadgePattern,
  type HostBadgePattern,
  type HostBadgePreference,
  type HostBadgePreferences,
  type HostColorPreferences,
} from "./hostColors";
import { queueUserPreferencePatch } from "./userPreferencesSync";

export {
  AUTO_HOST_BADGE_PATTERN,
  HOST_BADGE_PATTERNS,
  isHostBadgePattern,
  type HostBadgePattern,
  type HostBadgePreference,
  type HostBadgePreferences,
};

export const HOST_BADGES_STORAGE_KEY = "omnigent:host-badges";
export const HOST_BADGES_CHANGED_EVENT = "omnigent:host-badges-changed";

const EMPTY_HOST_BADGE_PREFERENCES: HostBadgePreferences = Object.freeze({});
let cachedRaw: string | null | undefined;
let cachedParsed: HostBadgePreferences = EMPTY_HOST_BADGE_PREFERENCES;

/** Validate an optional host badge short label; empty clears the label. */
export function validateHostBadgeLabel(value: string): string | null {
  if (!value.trim()) return null;
  return validateAgentBadgeLabel(value);
}

function normalizeEntry(value: unknown): HostBadgePreference | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as { pattern?: unknown; label?: unknown };
  const normalized: HostBadgePreference = {};
  if (raw.pattern === AUTO_HOST_BADGE_PATTERN || isHostBadgePattern(raw.pattern)) {
    normalized.pattern = raw.pattern;
  }
  if (typeof raw.label === "string") {
    const trimmed = raw.label.trim();
    if (!trimmed) {
      normalized.label = "";
    } else if (validateHostBadgeLabel(trimmed) === null) {
      normalized.label = trimmed;
    }
  }
  return Object.keys(normalized).length > 0 ? normalized : null;
}

/** Sanitize persisted or imported `host_badges` entries, keeping `"auto"` / `""` reset tombstones. */
export function normalizeHostBadgePreferences(value: unknown): HostBadgePreferences {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const normalized: HostBadgePreferences = {};
  for (const [hostId, entry] of Object.entries(value)) {
    if (!hostId) continue;
    const clean = normalizeEntry(entry);
    if (clean) normalized[hostId] = clean;
  }
  return normalized;
}

export function readHostBadgePreferences(): HostBadgePreferences {
  if (typeof window === "undefined") return EMPTY_HOST_BADGE_PREFERENCES;
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(HOST_BADGES_STORAGE_KEY);
  } catch {
    cachedRaw = undefined;
    cachedParsed = EMPTY_HOST_BADGE_PREFERENCES;
    return EMPTY_HOST_BADGE_PREFERENCES;
  }
  if (raw === cachedRaw) return cachedParsed;
  if (!raw) {
    cachedRaw = raw;
    cachedParsed = EMPTY_HOST_BADGE_PREFERENCES;
    return cachedParsed;
  }
  try {
    cachedParsed = normalizeHostBadgePreferences(JSON.parse(raw));
  } catch {
    cachedParsed = EMPTY_HOST_BADGE_PREFERENCES;
  }
  cachedRaw = raw;
  return cachedParsed;
}

export function isHostBadgeCustomized(
  hostId: string,
  colorPreferences: HostColorPreferences,
  badgePreferences: HostBadgePreferences,
): boolean {
  const color = colorPreferences[hostId];
  if (color !== undefined && color !== AUTO_HOST_COLOR) return true;
  const entry = badgePreferences[hostId];
  if (entry?.pattern && entry.pattern !== AUTO_HOST_BADGE_PATTERN) return true;
  return Boolean(entry?.label?.trim());
}

/**
 * Update one host's badge pattern or short label, or pass `null` to reset both fields.
 * Only the edited host key is queued to `queueUserPreferencePatch("host_badges", ...)` so
 * edits to separate hosts on different devices merge without overwriting each other.
 */
export function patchHostBadge(hostId: string, update: Partial<HostBadgePreference> | null): void {
  if (typeof window === "undefined" || !hostId) return;
  const current = readHostBadgePreferences();
  const previous = current[hostId] ?? {};
  let nextEntry: HostBadgePreference;
  if (update === null) {
    nextEntry = { pattern: AUTO_HOST_BADGE_PATTERN, label: "" };
  } else {
    nextEntry = { ...previous };
    if (update.pattern !== undefined) {
      if (update.pattern === AUTO_HOST_BADGE_PATTERN || isHostBadgePattern(update.pattern)) {
        nextEntry.pattern = update.pattern;
      }
    }
    if (update.label !== undefined) {
      const trimmed = update.label.trim();
      if (!trimmed) {
        nextEntry.label = "";
      } else if (validateHostBadgeLabel(trimmed) === null) {
        nextEntry.label = trimmed;
      }
    }
  }
  const nextMap: HostBadgePreferences = { ...current, [hostId]: nextEntry };
  const serialized = JSON.stringify(nextMap);
  cachedRaw = serialized;
  cachedParsed = nextMap;
  try {
    window.localStorage.setItem(HOST_BADGES_STORAGE_KEY, serialized);
  } catch {
    // Storage denial or quota exhaustion must not break settings interactions.
  }
  window.dispatchEvent(new Event(HOST_BADGES_CHANGED_EVENT));
  queueUserPreferencePatch("host_badges", { [hostId]: nextEntry });
}

/** Reset colour, border pattern, and short label for one host back to automatic defaults. */
export function resetHostBadgeAndColor(hostId: string): void {
  patchHostColor(hostId, null);
  patchHostBadge(hostId, null);
}
