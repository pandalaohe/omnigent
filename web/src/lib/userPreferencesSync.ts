import { randomUUID } from "@/lib/randomUUID";
import { canonicalTerminalFields } from "@/lib/terminalKeyBar";
import {
  mergeUsagePreferencePatch,
  usagePreferenceDifference,
  usagePreferenceObject,
} from "@/lib/usagePreferencePatch";
import {
  applyTerminalKeyboardChanges,
  type TerminalKeyboardChange,
} from "@/lib/terminalKeyboardChanges";

export type UserPreferenceNamespace =
  | "keyboard_shortcuts"
  | "mobile_assistant"
  | "session_navigation"
  | "approval_timeout"
  | "context_indicator"
  | "usage_context"
  | "agent_badges"
  | "agent_pins"
  | "calling_defaults"
  | "project_host_agents"
  | "calling_last"
  | "session_collab"
  | "instruction_grid"
  | "host_colors"
  | "task_board"
  | "keep_warm"
  | "child_idle"
  | "runner_log_warnings"
  | "sidebar_layout"
  | "sound_alerts"
  | "worktree_defaults"
  | "voice_input"
  | "mobile_menu_pins";

export interface UserPreferencesEnvelope {
  version: 1;
  settings: Partial<Record<UserPreferenceNamespace, unknown>>;
}

/** Window event fired after the Server acknowledges a namespace patch. */
export const USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT =
  "omnigent:user-preference-patch-acknowledged";

/**
 * Window event fired when the Server permanently rejects a namespace patch
 * (HTTP 422). Detail includes the namespace, status, and optional server reason.
 */
export const USER_PREFERENCES_PATCH_REJECTED_EVENT = "omnigent:user-preference-rejected";

export const TASK_BOARD_STORAGE_KEY = "omnigent:task-board-preferences";
export const TASK_BOARD_PREFERENCES_EVENT = "omnigent:task-board-preferences-changed";
export const TASK_BOARD_LEGACY_IMPORTED_KEY = "omnigent:task-board-legacy-imported";
export const LEGACY_BOARD_DISPLAY_KEY = "omnigent.taskBoard.display";
export const LEGACY_BOARD_ROUTE_VIEW_KEY = "omnigent.taskBoard.routeView";

type PreferenceFetcher = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

const CATEGORY_CONFIG: Record<UserPreferenceNamespace, { storageKey: string; eventName: string }> =
  {
    keyboard_shortcuts: {
      storageKey: "omnigent:keyboard-shortcut-preferences",
      eventName: "omnigent:keyboard-shortcuts-changed",
    },
    mobile_assistant: {
      storageKey: "omnigent:mobile-assistant-preferences",
      eventName: "omnigent:mobile-assistant-changed",
    },
    session_navigation: {
      storageKey: "omnigent:session-navigation",
      eventName: "omnigent:session-navigation-changed",
    },
    approval_timeout: {
      storageKey: "omnigent:approval-timeout",
      eventName: "omnigent:approval-timeout-changed",
    },
    context_indicator: {
      storageKey: "omnigent:context-indicator-mode",
      eventName: "omnigent:context-indicator-mode-changed",
    },
    usage_context: {
      storageKey: "omnigent:usage-context-preferences",
      eventName: "omnigent:usage-context-preferences-changed",
    },
    agent_badges: {
      storageKey: "omnigent:agent-badge-preferences",
      eventName: "omnigent:agent-badge-preferences-changed",
    },
    agent_pins: {
      storageKey: "omnigent:agent-pins",
      eventName: "omnigent:agent-pins-changed",
    },
    calling_defaults: {
      storageKey: "omnigent:calling-defaults",
      eventName: "omnigent:calling-defaults-changed",
    },
    project_host_agents: {
      storageKey: "omnigent:project-host-agents",
      eventName: "omnigent:project-host-agents-changed",
    },
    calling_last: {
      storageKey: "omnigent:calling-last",
      eventName: "omnigent:calling-last-changed",
    },
    session_collab: {
      storageKey: "omnigent:session-collab",
      eventName: "omnigent:session-collab-changed",
    },
    instruction_grid: {
      storageKey: "omnigent:instruction-grid",
      eventName: "omnigent:instruction-grid-changed",
    },
    host_colors: {
      storageKey: "omnigent:host-colors",
      eventName: "omnigent:host-colors-changed",
    },
    task_board: {
      storageKey: TASK_BOARD_STORAGE_KEY,
      eventName: TASK_BOARD_PREFERENCES_EVENT,
    },
    keep_warm: {
      storageKey: "omnigent:keep-warm",
      eventName: "omnigent:keep-warm-changed",
    },
    child_idle: {
      storageKey: "omnigent:child-idle",
      eventName: "omnigent:child-idle-changed",
    },
    runner_log_warnings: {
      storageKey: "omnigent:runner-log-warnings",
      eventName: "omnigent:runner-log-warnings-changed",
    },
    sidebar_layout: {
      storageKey: "omnigent:sidebar-layout",
      eventName: "omnigent:sidebar-layout-changed",
    },
    mobile_menu_pins: {
      storageKey: "omnigent:mobile-menu-pins",
      eventName: "omnigent:mobile-menu-pins-changed",
    },
    sound_alerts: {
      storageKey: "omnigent:sound-alerts",
      eventName: "omnigent:sound-alerts-changed",
    },
    worktree_defaults: {
      storageKey: "omnigent:worktree-defaults",
      eventName: "omnigent:worktree-defaults-changed",
    },
    voice_input: {
      storageKey: "omnigent:voice-input",
      eventName: "omnigent:voice-input-changed",
    },
  };

const USER_PREFERENCES_SCOPE_KEY = "omnigent:user-preferences-owner";
export const USER_PREFERENCES_DIRTY_KEY = "omnigent:user-preferences-dirty";
const USER_PREFERENCES_DIRTY_VALUES_KEY = "omnigent:user-preferences-dirty-values";
// Older clients interpret an incomplete mobile_assistant snapshot as a deletion.
const TERMINAL_KEYBOARD_DIRTY_KEY = "omnigent:terminal-keyboard-dirty";
const MOBILE_ASSISTANT_DEVICE_STORAGE_KEY = "omnigent:mobile-assistant-device-state";

let preferenceFetcher: PreferenceFetcher | null = null;
let serverSupportsPreferences = false;
let applyingServerPreferences = false;
let activeOwnerId: string | null = null;
let activeServerId = "__default__";
let activeConnectionId = "__default__";
let syncGeneration = 0;
let terminalKeyboardSaveVersion = 0;
let usageSaveVersion = 0;
let taskBoardSaveVersion = 0;
let usageBandWrites: Promise<unknown> = Promise.resolve();
let preferenceConnectionIsCurrent = () => true;

function isCurrentPreferenceGeneration(generation: number): boolean {
  return generation === syncGeneration && preferenceConnectionIsCurrent();
}
let refreshListenersInstalled = false;
let lastFocusRefreshAt = 0;
const pendingTimers = new Map<UserPreferenceNamespace, number>();
const patchScheduleSequences = new Map<UserPreferenceNamespace, number>();
const lastAcknowledged = new Map<UserPreferenceNamespace, string>();
// Last known Server value per namespace: a permanently rejected patch (HTTP
// 422) restores local state from here instead of retrying.
const lastServerValues = new Map<UserPreferenceNamespace, unknown>();
interface PendingPatch {
  syncValue: unknown | null;
  serialized: string;
  delayMs: number;
  attempt: number;
}
const patchesAfterFlight = new Map<UserPreferenceNamespace, PendingPatch>();
const inFlightPatches = new Map<UserPreferenceNamespace, number>();
const patchWaiters = new Set<{
  namespace: UserPreferenceNamespace;
  serialized: string;
  finish: (error?: Error) => void;
}>();

function settlePatchWaiters(namespace: UserPreferenceNamespace, serialized: string, error?: Error) {
  for (const waiter of patchWaiters) {
    if (waiter.namespace === namespace && waiter.serialized === serialized) waiter.finish(error);
  }
}

function dirtyOwnerKey(): string {
  return `${activeServerId}:${activeOwnerId ?? "__local__"}`;
}

function readLegacyDirtyNamespaces(
  raw: string | null = window.localStorage.getItem(USER_PREFERENCES_DIRTY_KEY),
): Set<UserPreferenceNamespace> {
  const parsed = safeParse(raw);
  if (!parsed || typeof parsed !== "object") return new Set();
  const values = (parsed as Record<string, unknown>)[dirtyOwnerKey()];
  if (!Array.isArray(values)) return new Set();
  return new Set(
    values.filter((value): value is UserPreferenceNamespace => value in CATEGORY_CONFIG),
  );
}

function readDirtyNamespaces(raw?: string | null): Set<UserPreferenceNamespace> {
  const dirty = readLegacyDirtyNamespaces(raw);
  if (readQueueValue(TERMINAL_KEYBOARD_DIRTY_KEY, "mobile_assistant").found) {
    dirty.add("mobile_assistant");
  }
  return dirty;
}

export function isUserPreferenceNamespaceDirty(
  namespace: UserPreferenceNamespace,
  rawDirty?: string | null,
): boolean {
  if (typeof window === "undefined") return false;
  return readDirtyNamespaces(
    rawDirty === undefined ? window.localStorage.getItem(USER_PREFERENCES_DIRTY_KEY) : rawDirty,
  ).has(namespace);
}

function writeDirtyNamespaces(values: Set<UserPreferenceNamespace>): void {
  const parsed = safeParse(window.localStorage.getItem(USER_PREFERENCES_DIRTY_KEY));
  const all =
    parsed && typeof parsed === "object" ? { ...(parsed as Record<string, unknown>) } : {};
  if (values.size === 0) Reflect.deleteProperty(all, dirtyOwnerKey());
  else all[dirtyOwnerKey()] = [...values];
  if (Object.keys(all).length === 0) window.localStorage.removeItem(USER_PREFERENCES_DIRTY_KEY);
  else window.localStorage.setItem(USER_PREFERENCES_DIRTY_KEY, JSON.stringify(all));
}

function readQueueValue(
  key: string,
  namespace: UserPreferenceNamespace,
): { found: boolean; value: unknown } {
  const parsed = safeParse(window.localStorage.getItem(key));
  if (!parsed || typeof parsed !== "object") return { found: false, value: null };
  const ownerValues = (parsed as Record<string, unknown>)[dirtyOwnerKey()];
  if (!ownerValues || typeof ownerValues !== "object" || Array.isArray(ownerValues)) {
    return { found: false, value: null };
  }
  if (!Object.hasOwn(ownerValues, namespace)) {
    return { found: false, value: null };
  }
  return { found: true, value: (ownerValues as Record<string, unknown>)[namespace] };
}

function readDirtyValue(namespace: UserPreferenceNamespace): { found: boolean; value: unknown } {
  const legacy = readQueueValue(USER_PREFERENCES_DIRTY_VALUES_KEY, namespace);
  if (namespace !== "mobile_assistant") return legacy;
  const keyboard = readQueueValue(TERMINAL_KEYBOARD_DIRTY_KEY, namespace);
  if (!keyboard.found) return legacy;
  return {
    found: true,
    value: { ...(legacy.value as object | null), terminal_keyboard: keyboard.value },
  };
}

function writeQueueValue(
  key: string,
  namespace: UserPreferenceNamespace,
  value: unknown,
  remove = false,
): void {
  const parsed = safeParse(window.localStorage.getItem(key));
  const all =
    parsed && typeof parsed === "object" ? { ...(parsed as Record<string, unknown>) } : {};
  const current = all[dirtyOwnerKey()];
  const ownerValues =
    current && typeof current === "object" && !Array.isArray(current)
      ? { ...(current as Record<string, unknown>) }
      : {};
  if (remove) Reflect.deleteProperty(ownerValues, namespace);
  else ownerValues[namespace] = value;
  if (Object.keys(ownerValues).length === 0) Reflect.deleteProperty(all, dirtyOwnerKey());
  else all[dirtyOwnerKey()] = ownerValues;
  if (Object.keys(all).length === 0) window.localStorage.removeItem(key);
  else window.localStorage.setItem(key, JSON.stringify(all));
}

function markDirty(namespace: UserPreferenceNamespace, value: unknown): void {
  let legacyValue = value;
  if (namespace === "mobile_assistant") {
    const { fields, keyboard } = splitMobilePatch(value);
    writeQueueValue(TERMINAL_KEYBOARD_DIRTY_KEY, namespace, keyboard, !keyboard);
    if (keyboard) {
      legacyValue = mobileSyncValue(fields);
      if (legacyValue === null) {
        clearLegacyDirty(namespace);
        return;
      }
    }
  }
  const dirty = readLegacyDirtyNamespaces();
  dirty.add(namespace);
  writeDirtyNamespaces(dirty);
  writeQueueValue(USER_PREFERENCES_DIRTY_VALUES_KEY, namespace, legacyValue);
}

function clearLegacyDirty(namespace: UserPreferenceNamespace): void {
  const dirty = readLegacyDirtyNamespaces();
  dirty.delete(namespace);
  writeDirtyNamespaces(dirty);
  writeQueueValue(USER_PREFERENCES_DIRTY_VALUES_KEY, namespace, null, true);
}

function clearDirty(namespace: UserPreferenceNamespace): void {
  if (namespace === "mobile_assistant") {
    writeQueueValue(TERMINAL_KEYBOARD_DIRTY_KEY, namespace, null, true);
  }
  clearLegacyDirty(namespace);
}

function safeParse(raw: string | null): unknown | null {
  if (raw === null) return null;
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
}

function mobileSyncValue(value: unknown): unknown | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as {
    version?: unknown;
    enabled?: unknown;
    buttons?: unknown;
    terminalButtons?: unknown;
    terminalKeysEnabled?: unknown;
    terminalSecondRow?: unknown;
    terminalBar?: unknown;
    terminalBarPreset?: unknown;
    terminalLegacyBasis?: unknown;
    terminalKeys?: unknown;
    terminalKeysPreset?: unknown;
    terminalKeyboard?: unknown;
    chatActionsRevision?: unknown;
  };
  if (raw.version !== 2 || typeof raw.enabled !== "boolean" || !Array.isArray(raw.buttons)) {
    return null;
  }
  return canonicalTerminalFields({
    version: 2,
    enabled: raw.enabled,
    buttons: raw.buttons,
    ...(Array.isArray(raw.terminalButtons) ? { terminalButtons: raw.terminalButtons } : {}),
    ...(typeof raw.terminalKeysEnabled === "boolean"
      ? { terminalKeysEnabled: raw.terminalKeysEnabled }
      : {}),
    ...(typeof raw.terminalSecondRow === "boolean"
      ? { terminalSecondRow: raw.terminalSecondRow }
      : {}),
    ...(raw.terminalBar !== undefined ? { terminalBar: raw.terminalBar } : {}),
    ...(raw.terminalBarPreset !== undefined ? { terminalBarPreset: raw.terminalBarPreset } : {}),
    ...(typeof raw.terminalLegacyBasis === "string"
      ? { terminalLegacyBasis: raw.terminalLegacyBasis }
      : {}),
    ...(raw.terminalKeys !== undefined ? { terminalKeys: raw.terminalKeys } : {}),
    ...(raw.terminalKeysPreset !== undefined ? { terminalKeysPreset: raw.terminalKeysPreset } : {}),
    ...(raw.terminalKeyboard !== undefined ? { terminalKeyboard: raw.terminalKeyboard } : {}),
    ...(raw.chatActionsRevision !== undefined
      ? { chatActionsRevision: raw.chatActionsRevision }
      : {}),
  });
}

type QueuedKeyboardChange = TerminalKeyboardChange & { queueId?: string };

interface TerminalKeyboardPatch {
  defaults: Record<string, unknown>;
  changes: QueuedKeyboardChange[];
}

function splitMobilePatch(value: unknown) {
  const raw = (value ?? {}) as Record<string, unknown>;
  const { terminal_keyboard, ...fields } = raw;
  return { fields, keyboard: terminal_keyboard as TerminalKeyboardPatch | undefined };
}

function sameKeyboardField(first: TerminalKeyboardChange, second: TerminalKeyboardChange) {
  return first.platform === second.platform && first.field === second.field;
}

function withQueueIds(changes: QueuedKeyboardChange[]): QueuedKeyboardChange[] {
  return changes.map((change) =>
    change.queueId === undefined ? { ...change, queueId: randomUUID() } : change,
  );
}

function mergeMobilePatch(previous: unknown, value: unknown): unknown {
  if (value === null) return null;
  const { fields, keyboard } = splitMobilePatch(value);
  const prior = splitMobilePatch(previous);
  if (keyboard) {
    const otherChanges =
      prior.keyboard?.changes.filter(
        (change) => !keyboard.changes.some((next) => sameKeyboardField(change, next)),
      ) ?? [];
    return {
      ...prior.fields,
      ...fields,
      terminal_keyboard: {
        ...keyboard,
        changes: withQueueIds([...otherChanges, ...keyboard.changes]),
      },
    };
  }
  const normalized = mobileSyncValue({
    ...fields,
    terminalKeyboard:
      fields.terminalKeyboard === undefined
        ? prior.fields.terminalKeyboard
        : fields.terminalKeyboard,
  });
  return prior.keyboard && normalized && fields.terminalKeyboard === undefined
    ? {
        ...(normalized as object),
        terminal_keyboard: { ...prior.keyboard, changes: withQueueIds(prior.keyboard.changes) },
      }
    : normalized;
}

function applyMobilePatch(serverValue: unknown, patch: unknown) {
  if (patch === null) return null;
  const { fields, keyboard } = splitMobilePatch(patch);
  let merged = { ...(serverValue as object | null), ...fields };
  if (keyboard) {
    if (
      merged.version !== 2 ||
      typeof merged.enabled !== "boolean" ||
      !Array.isArray(merged.buttons)
    )
      merged = { ...merged, ...keyboard.defaults };
    merged.terminalKeyboard = applyTerminalKeyboardChanges(
      merged.terminalKeyboard,
      keyboard.changes,
    );
  }
  return merged;
}

function pendingMobilePatch(current: unknown, acknowledged: unknown): unknown {
  const latest = splitMobilePatch(current);
  const sent = splitMobilePatch(acknowledged);
  const changes = latest.keyboard?.changes.filter(
    (change) =>
      change.queueId === undefined ||
      !sent.keyboard?.changes.some((saved) => saved.queueId === change.queueId),
  );
  const { terminalKeyboard, ...latestFields } = latest.fields;
  const { terminalKeyboard: sentKeyboard, ...sentFields } = sent.fields;
  // A full keyboard snapshot carried forward with a toolbar edit is already saved.
  // An explicit full replacement removes the queued scoped changes.
  const replaceKeyboard =
    terminalKeyboard !== undefined &&
    (JSON.stringify(terminalKeyboard) !== JSON.stringify(sentKeyboard) ||
      (sent.keyboard && !latest.keyboard));
  const fields = replaceKeyboard
    ? latest.fields
    : JSON.stringify(latestFields) === JSON.stringify(sentFields)
      ? {}
      : latestFields;
  if (changes?.length) {
    return { ...fields, terminal_keyboard: { ...latest.keyboard, changes } };
  }
  return Object.keys(fields).length ? fields : null;
}

function withoutTerminalKeyboardChange(current: unknown, rejectedId: string) {
  const { fields, keyboard } = splitMobilePatch(current);
  const changes = keyboard?.changes.filter((change) => change.queueId !== rejectedId);
  if (changes?.length) return { ...fields, terminal_keyboard: { ...keyboard, changes } };
  return Object.keys(fields).length ? fields : null;
}

function sessionCollabSyncValue(value: unknown): unknown {
  if (!value || typeof value !== "object" || Array.isArray(value)) return value;
  const raw = value as Record<string, unknown>;
  if (!("standingPassDefault" in raw) && !("standingApprovalDefault" in raw)) return value;
  const { standingApprovalDefault, standingPassDefault, ...rest } = raw;
  return {
    ...rest,
    standingPassDefault:
      standingPassDefault !== undefined ? standingPassDefault : standingApprovalDefault,
  };
}

function normalizedSyncValue(
  namespace: UserPreferenceNamespace,
  value: unknown | null,
): unknown | null {
  if (namespace === "mobile_assistant") return mobileSyncValue(value);
  if (namespace === "session_collab") return sessionCollabSyncValue(value);
  return value;
}

function mobileDeviceState(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const raw = value as { position?: unknown; dock?: unknown };
  return {
    ...(raw.position !== undefined ? { position: raw.position } : {}),
    ...(raw.dock !== undefined ? { dock: raw.dock } : {}),
  };
}

function localNamespaceValue(namespace: UserPreferenceNamespace): unknown | null {
  if (typeof window === "undefined") return null;
  const { storageKey } = CATEGORY_CONFIG[namespace];
  const raw = window.localStorage.getItem(storageKey);
  if (namespace === "context_indicator") return raw === "compact" ? "compact" : null;
  const parsed = safeParse(raw);
  return normalizedSyncValue(namespace, parsed);
}

export function collectLocalUserPreferences(): UserPreferencesEnvelope {
  const settings: UserPreferencesEnvelope["settings"] = {};
  (Object.keys(CATEGORY_CONFIG) as UserPreferenceNamespace[]).forEach((namespace) => {
    const value = localNamespaceValue(namespace);
    if (value !== null) settings[namespace] = value;
  });
  return { version: 1, settings };
}

function applyNamespace(namespace: UserPreferenceNamespace, value: unknown | null): void {
  const { storageKey, eventName } = CATEGORY_CONFIG[namespace];
  let storedValue = normalizedSyncValue(namespace, value);
  if (namespace === "mobile_assistant") {
    const local = safeParse(window.localStorage.getItem(storageKey));
    const savedDeviceState = safeParse(
      window.localStorage.getItem(MOBILE_ASSISTANT_DEVICE_STORAGE_KEY),
    );
    const deviceState = {
      ...mobileDeviceState(savedDeviceState),
      ...mobileDeviceState(local),
    };
    if (Object.keys(deviceState).length > 0) {
      window.localStorage.setItem(MOBILE_ASSISTANT_DEVICE_STORAGE_KEY, JSON.stringify(deviceState));
    }
    const syncValue = mobileSyncValue(value);
    storedValue = syncValue === null ? null : { ...(syncValue as object), ...deviceState };
  }
  if (storedValue === null) window.localStorage.removeItem(storageKey);
  else if (namespace === "context_indicator" && storedValue === "compact") {
    window.localStorage.setItem(storageKey, "compact");
  } else {
    window.localStorage.setItem(storageKey, JSON.stringify(storedValue));
  }
  window.dispatchEvent(new Event(eventName));
}

function isEnvelope(value: unknown): value is UserPreferencesEnvelope {
  if (!value || typeof value !== "object") return false;
  const raw = value as { version?: unknown; settings?: unknown };
  return raw.version === 1 && !!raw.settings && typeof raw.settings === "object";
}

function serializedNamespaceValue(
  namespace: UserPreferenceNamespace,
  value: unknown | null,
): string {
  if (namespace === "mobile_assistant" && splitMobilePatch(value).keyboard)
    return JSON.stringify(value);
  return JSON.stringify(normalizedSyncValue(namespace, value));
}

function latestNamespaceValue(namespace: UserPreferenceNamespace): unknown | null {
  const dirty = readDirtyValue(namespace);
  return dirty.found ? dirty.value : localNamespaceValue(namespace);
}

function hydrateServerEnvelope(
  envelope: UserPreferencesEnvelope,
  skipMobile = false,
  skipUsage = false,
  skipTaskBoard = false,
): void {
  const dirty = readDirtyNamespaces();
  const pendingDirty: UserPreferenceNamespace[] = [];
  applyingServerPreferences = true;
  try {
    for (const namespace of Object.keys(CATEGORY_CONFIG) as UserPreferenceNamespace[]) {
      if (skipMobile && namespace === "mobile_assistant") continue;
      if (skipUsage && namespace === "usage_context") continue;
      if (skipTaskBoard && namespace === "task_board") continue;
      const serverNamespace = normalizedSyncValue(namespace, envelope.settings[namespace] ?? null);
      lastServerValues.set(namespace, serverNamespace);
      if (dirty.has(namespace)) {
        const retained = readDirtyValue(namespace);
        if (retained.found) {
          applyNamespace(
            namespace,
            namespace === "mobile_assistant"
              ? applyMobilePatch(serverNamespace, retained.value)
              : namespace === "usage_context"
                ? mergeUsagePreferencePatch(serverNamespace, retained.value, true)
                : namespace === "task_board" && retained.value !== null
                  ? {
                      ...usagePreferenceObject(serverNamespace),
                      ...usagePreferenceObject(retained.value),
                    }
                  : retained.value,
          );
        }
        pendingDirty.push(namespace);
      } else {
        applyNamespace(namespace, serverNamespace);
        lastAcknowledged.set(namespace, serializedNamespaceValue(namespace, serverNamespace));
      }
    }
  } finally {
    applyingServerPreferences = false;
  }
  for (const namespace of pendingDirty) {
    const retained = readDirtyValue(namespace);
    queueUserPreferencePatch(
      namespace,
      retained.found ? retained.value : localNamespaceValue(namespace),
    );
  }
}

export async function refreshUserPreferencesFromServer(): Promise<void> {
  const fetcher = preferenceFetcher;
  const generation = syncGeneration;
  if (!serverSupportsPreferences || fetcher === null || !preferenceConnectionIsCurrent()) return;
  const keyboardSaveVersion = terminalKeyboardSaveVersion;
  const usageVersion = usageSaveVersion;
  const taskBoardVersion = taskBoardSaveVersion;
  try {
    const response = await fetcher("/v1/me", { cache: "no-store" });
    if (!isCurrentPreferenceGeneration(generation)) return;
    if (!response.ok) return;
    const data = (await response.json()) as { user_id?: unknown; preferences?: unknown };
    const responseOwner = typeof data.user_id === "string" ? data.user_id : null;
    if (
      !isCurrentPreferenceGeneration(generation) ||
      responseOwner !== activeOwnerId ||
      !isEnvelope(data.preferences)
    )
      return;
    // The GET may have taken its snapshot before a keyboard PATCH committed.
    const skipMobile = keyboardSaveVersion !== terminalKeyboardSaveVersion;
    const skipUsage = usageVersion !== usageSaveVersion;
    const skipTaskBoard = taskBoardVersion !== taskBoardSaveVersion;
    hydrateServerEnvelope(data.preferences, skipMobile, skipUsage, skipTaskBoard);
    if (skipMobile || skipUsage || skipTaskBoard) void refreshUserPreferencesFromServer();
  } catch {
    // The durable dirty map retains offline edits for the next focus/reload.
  }
}

function refreshOnFocus(): void {
  const now = Date.now();
  if (now - lastFocusRefreshAt < 5000) return;
  lastFocusRefreshAt = now;
  void refreshUserPreferencesFromServer();
}

function refreshOnVisibility(): void {
  if (document.visibilityState === "visible") refreshOnFocus();
}

function installRefreshListeners(): void {
  if (refreshListenersInstalled) return;
  window.addEventListener("focus", refreshOnFocus);
  document.addEventListener("visibilitychange", refreshOnVisibility);
  refreshListenersInstalled = true;
}

function cancelPreferenceActivity(): void {
  for (const waiter of patchWaiters) waiter.finish(new Error("The account or server changed."));
  for (const timer of pendingTimers.values()) window.clearTimeout(timer);
  pendingTimers.clear();
  patchScheduleSequences.clear();
  patchesAfterFlight.clear();
  inFlightPatches.clear();
  lastAcknowledged.clear();
  lastServerValues.clear();
  usageBandWrites = Promise.resolve();
  syncGeneration += 1;
}

function downgradeToDeviceOnlyScope(): void {
  cancelPreferenceActivity();
  serverSupportsPreferences = false;
  const preferenceScope = dirtyOwnerKey();
  const previousScope = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
  if (previousScope !== null && previousScope !== preferenceScope) {
    window.localStorage.setItem(TASK_BOARD_LEGACY_IMPORTED_KEY, "true");
    hydrateServerEnvelope({ version: 1, settings: {} });
    window.localStorage.removeItem("omnigent:always-use-worktree");
  } else if (
    localNamespaceValue("worktree_defaults") === null &&
    window.localStorage.getItem("omnigent:always-use-worktree") === "true"
  ) {
    applyNamespace("worktree_defaults", { alwaysUseWorktree: true });
  }
  window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, preferenceScope);
}

export function deactivateUserPreferencesSync(): void {
  cancelPreferenceActivity();
  serverSupportsPreferences = false;
  preferenceFetcher = null;
}

function legacyTaskBoardPreferences(): Record<string, unknown> {
  const display = usagePreferenceObject(
    safeParse(window.localStorage.getItem(LEGACY_BOARD_DISPLAY_KEY)),
  );
  const legacyFields = [
    "defaultView",
    "defaultMode",
    "theme",
    "palette",
    "refresh",
    "lodStation",
    "lodPhase",
    "boardHours",
    "watch",
    "focus",
    "aliases",
    "hiddenSources",
    "pinnedQuota",
  ];
  const preferences = Object.fromEntries(
    legacyFields.filter((key) => Object.hasOwn(display, key)).map((key) => [key, display[key]]),
  );
  const route = usagePreferenceObject(
    safeParse(window.localStorage.getItem(LEGACY_BOARD_ROUTE_VIEW_KEY)),
  );
  const pins = usagePreferenceObject(route.pins);
  const ids = (value: unknown) =>
    Array.isArray(value) ? value.filter((item) => typeof item === "string") : [];
  if (Object.keys(pins).length) {
    preferences.pins = { groups: ids(pins.groups), tasks: ids(pins.tasks) };
  }
  if (route.scope === "all" || route.scope === "unfinished") preferences.routeScope = route.scope;
  if (route.rows === "compact" || route.rows === "final") preferences.routeRows = route.rows;
  if (preferences.defaultMode === "order") preferences.defaultMode = "group";
  return preferences;
}

export async function initializeUserPreferencesSync(
  serverValue: unknown | null | undefined,
  fetcher: PreferenceFetcher,
  ownerId: string | null = null,
  serverId = "__default__",
  connectionId = serverId,
  isCurrentConnection: () => boolean = () => true,
): Promise<void> {
  if (
    activeOwnerId !== ownerId ||
    activeServerId !== serverId ||
    activeConnectionId !== connectionId
  ) {
    cancelPreferenceActivity();
  }
  activeOwnerId = ownerId;
  activeServerId = serverId;
  activeConnectionId = connectionId;
  preferenceFetcher = fetcher;
  preferenceConnectionIsCurrent = isCurrentConnection;
  if (serverValue === undefined) {
    // A native client can switch from a newer Server to an older one without
    // reloading the SPA. Cancel writes queued for the previous Server and
    // return to device-only behavior until capability is observed again.
    downgradeToDeviceOnlyScope();
    return;
  }
  if (serverValue !== null && !isEnvelope(serverValue)) {
    downgradeToDeviceOnlyScope();
    return;
  }
  serverSupportsPreferences = true;
  installRefreshListeners();
  const previousBoardScope = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
  if (window.localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY) === null) {
    if (
      (previousBoardScope === null || previousBoardScope === dirtyOwnerKey()) &&
      (!isEnvelope(serverValue) || serverValue.settings.task_board === undefined)
    ) {
      const migrated = {
        ...legacyTaskBoardPreferences(),
        ...usagePreferenceObject(localNamespaceValue("task_board")),
      };
      if (Object.keys(migrated).length > 0) {
        applyNamespace("task_board", migrated);
        if (isEnvelope(serverValue) && !readDirtyValue("task_board").found) {
          markDirty("task_board", migrated);
        }
      }
    }
    window.localStorage.setItem(TASK_BOARD_LEGACY_IMPORTED_KEY, "true");
  }
  // Carry the old device-only opt-in once, within its existing account/server
  // scope. A server value wins; a scope switch must never import another user.
  const legacyWorktree = window.localStorage.getItem("omnigent:always-use-worktree");
  if (legacyWorktree !== null) {
    const previousScope = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
    if (
      legacyWorktree === "true" &&
      (previousScope === null || previousScope === dirtyOwnerKey()) &&
      (!isEnvelope(serverValue) || serverValue.settings.worktree_defaults === undefined)
    ) {
      const value = localNamespaceValue("worktree_defaults") ?? { alwaysUseWorktree: true };
      applyNamespace("worktree_defaults", value);
      if (isEnvelope(serverValue)) markDirty("worktree_defaults", value);
    }
    // An unsuccessful first PUT must leave the migration available to retry.
    if (serverValue !== null || (previousScope !== null && previousScope !== dirtyOwnerKey())) {
      window.localStorage.removeItem("omnigent:always-use-worktree");
    }
  }
  if (serverValue === null) {
    const generation = syncGeneration;
    try {
      const preferenceScope = dirtyOwnerKey();
      const previousScope = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
      // A browser profile can use more than one account or embedded Server.
      // Never seed a new scope from another scope's origin-wide localStorage,
      // and clear it before the network call so a failed PUT cannot expose the
      // previous user's values to the newly resolved identity.
      const scopeChanged = previousScope !== null && previousScope !== preferenceScope;
      if (scopeChanged) {
        hydrateServerEnvelope({ version: 1, settings: {} });
        window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, preferenceScope);
      }
      const initialEnvelope = scopeChanged
        ? { version: 1 as const, settings: {} }
        : collectLocalUserPreferences();
      const response = await fetcher("/v1/me/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(initialEnvelope),
      });
      if (!isCurrentPreferenceGeneration(generation)) return;
      if (response.ok) {
        window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, preferenceScope);
        const persisted = (await response.json().catch(() => null)) as unknown;
        if (!isCurrentPreferenceGeneration(generation)) return;
        // A concurrent first device may have initialized the account first.
        // Hydrate the winning server envelope immediately instead of waiting
        // for a reload while showing stale device settings.
        if (isEnvelope(persisted)) {
          window.localStorage.removeItem("omnigent:always-use-worktree");
          hydrateServerEnvelope(persisted);
        }
      }
    } catch {
      // Offline cache remains authoritative until the next successful boot.
    }
    return;
  }
  if (!isEnvelope(serverValue)) return;
  window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, dirtyOwnerKey());
  hydrateServerEnvelope(serverValue);
}

function announceRejectedNamespace(
  namespace: UserPreferenceNamespace,
  detail?: unknown,
  terminalKeyboard = false,
): void {
  window.dispatchEvent(
    new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
      detail: {
        namespace,
        status: 422,
        ...(terminalKeyboard ? { terminalKeyboard: true } : {}),
        ...(typeof detail === "string" ? { detail } : {}),
      },
    }),
  );
}

function cancelQueuedPatch(namespace: UserPreferenceNamespace): void {
  const queuedTimer = pendingTimers.get(namespace);
  if (queuedTimer !== undefined) {
    window.clearTimeout(queuedTimer);
    pendingTimers.delete(namespace);
  }
  patchesAfterFlight.delete(namespace);
}

function discardRejectedNamespace(
  namespace: UserPreferenceNamespace,
  detail?: unknown,
  terminalKeyboard = false,
): void {
  cancelQueuedPatch(namespace);
  const serverValue = lastServerValues.get(namespace) ?? null;
  clearDirty(namespace);
  lastAcknowledged.set(namespace, serializedNamespaceValue(namespace, serverValue));
  applyingServerPreferences = true;
  try {
    applyNamespace(namespace, serverValue);
  } finally {
    applyingServerPreferences = false;
  }
  announceRejectedNamespace(namespace, detail, terminalKeyboard);
}

function schedulePatch(
  namespace: UserPreferenceNamespace,
  syncValue: unknown | null,
  serialized: string,
  delayMs: number,
  attempt: number,
): void {
  const generation = syncGeneration;
  // A replay supersedes the older request as soon as it is scheduled.
  const sequence = (patchScheduleSequences.get(namespace) ?? 0) + 1;
  patchScheduleSequences.set(namespace, sequence);
  const fetcher = preferenceFetcher;
  const existing = pendingTimers.get(namespace);
  if (existing !== undefined) window.clearTimeout(existing);
  patchesAfterFlight.delete(namespace);
  pendingTimers.set(
    namespace,
    window.setTimeout(() => {
      pendingTimers.delete(namespace);
      if (!isCurrentPreferenceGeneration(generation)) return;
      if (inFlightPatches.has(namespace)) {
        patchesAfterFlight.set(namespace, { syncValue, serialized, delayMs: 0, attempt });
        return;
      }
      if (lastAcknowledged.get(namespace) === serialized && !readDirtyNamespaces().has(namespace)) {
        return;
      }
      if (fetcher === null) return;
      inFlightPatches.set(namespace, generation);
      const serverBeforePatch = lastServerValues.get(namespace);
      void (async () => {
        try {
          const mobile = namespace === "mobile_assistant" ? splitMobilePatch(syncValue) : undefined;
          const response = await fetcher(`/v1/me/preferences/${namespace}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(
              mobile?.keyboard
                ? {
                    value: mobile.fields,
                    terminal_keyboard: {
                      ...mobile.keyboard,
                      changes: mobile.keyboard.changes.map(({ platform, field, value }) => ({
                        platform,
                        field,
                        value,
                      })),
                    },
                  }
                : { value: syncValue },
            ),
          });
          if (!isCurrentPreferenceGeneration(generation)) return;
          if (response?.status === 422) {
            const body = await response.json().catch(() => null);
            if (!isCurrentPreferenceGeneration(generation)) return;
            const detail = body?.detail;
            const terminalKeyboard = mobile?.keyboard !== undefined;
            if (terminalKeyboard && detail === "Invalid preferences payload") {
              // A rolled-back server rejects the extra request field. Leave the
              // dirty records for the next refresh or connection to replay.
              if (patchScheduleSequences.get(namespace) === sequence) cancelQueuedPatch(namespace);
              return;
            }
            const rejected =
              detail?.code === "terminal_keyboard_conflict" &&
              Number.isInteger(detail.change_index) &&
              typeof detail.message === "string"
                ? mobile?.keyboard?.changes[detail.change_index]?.queueId
                : undefined;
            const reason = rejected ? detail.message : detail;
            settlePatchWaiters(
              namespace,
              serialized,
              Object.assign(
                new Error(
                  typeof reason === "string" ? reason : "The server rejected these settings (422).",
                ),
                { status: 422 },
              ),
            );
            const current = latestNamespaceValue(namespace);
            const currentSerialized = serializedNamespaceValue(namespace, current);
            const retained = rejected ? readDirtyValue(namespace) : undefined;
            const retry = rejected
              ? withoutTerminalKeyboardChange(retained?.value, rejected)
              : current;
            const retryPending = retained
              ? retry !== null || (retained.found && retained.value === null)
              : currentSerialized !== serialized;
            if (retryPending) {
              markDirty(namespace, retry);
              patchesAfterFlight.set(namespace, {
                syncValue: retry,
                serialized: serializedNamespaceValue(namespace, retry),
                delayMs: 0,
                attempt: 0,
              });
              if (rejected) {
                applyingServerPreferences = true;
                try {
                  applyNamespace(
                    namespace,
                    applyMobilePatch(lastServerValues.get(namespace), retry),
                  );
                } finally {
                  applyingServerPreferences = false;
                }
              }
              announceRejectedNamespace(namespace, reason, terminalKeyboard);
            } else {
              discardRejectedNamespace(namespace, reason, terminalKeyboard);
              if (terminalKeyboard) void refreshUserPreferencesFromServer();
            }
            return;
          }
          if (!response?.ok) throw new Error("preference patch failed");
          const usage = namespace === "usage_context" && syncValue !== null;
          const taskBoard = namespace === "task_board";
          const body =
            mobile || usage || taskBoard
              ? ((await response.json().catch(() => null)) as unknown)
              : null;
          if (!isCurrentPreferenceGeneration(generation)) return;
          const current = latestNamespaceValue(namespace);
          const currentSerialized = serializedNamespaceValue(namespace, current);
          const mergeKeyboard =
            mobile &&
            (mobile.keyboard ||
              mobile.fields.terminalKeyboard !== undefined ||
              splitMobilePatch(current).keyboard);
          const refreshOverlapped =
            mergeKeyboard && serverBeforePatch !== lastServerValues.get(namespace);
          const serverValue = mobile
            ? isEnvelope(body)
              ? (body.settings.mobile_assistant ?? null)
              : applyMobilePatch(lastServerValues.get(namespace), syncValue)
            : usage
              ? isEnvelope(body)
                ? (body.settings.usage_context ?? null)
                : mergeUsagePreferencePatch(serverBeforePatch, syncValue, true)
              : taskBoard && isEnvelope(body)
                ? (body.settings.task_board ?? null)
                : taskBoard && syncValue !== null
                  ? {
                      ...usagePreferenceObject(serverBeforePatch),
                      ...usagePreferenceObject(syncValue),
                    }
                  : syncValue;
          lastAcknowledged.set(namespace, serialized);
          const usageOverlapped = usage && serverBeforePatch !== lastServerValues.get(namespace);
          if (!refreshOverlapped && !usageOverlapped) lastServerValues.set(namespace, serverValue);
          if (usage) {
            usageSaveVersion += 1;
            const remaining = usagePreferenceDifference(syncValue, current, false);
            const deletePending = current === null && currentSerialized !== serialized;
            const pending = Object.keys(remaining).length > 0;
            if (pending || deletePending) {
              const next = deletePending ? null : remaining;
              markDirty(namespace, next);
              patchesAfterFlight.set(namespace, {
                syncValue: next,
                serialized: serializedNamespaceValue(namespace, next),
                delayMs: 0,
                attempt: 0,
              });
            } else {
              clearDirty(namespace);
              cancelQueuedPatch(namespace);
            }
            if (usageOverlapped) {
              void refreshUserPreferencesFromServer();
            } else {
              applyingServerPreferences = true;
              try {
                applyNamespace(
                  namespace,
                  deletePending
                    ? null
                    : pending
                      ? mergeUsagePreferencePatch(serverValue, remaining, true)
                      : serverValue,
                );
              } finally {
                applyingServerPreferences = false;
              }
            }
          } else if (taskBoard) {
            taskBoardSaveVersion += 1;
            const remaining = Object.fromEntries(
              Object.entries(usagePreferenceObject(current)).filter(
                ([key, value]) =>
                  JSON.stringify(value) !== JSON.stringify(usagePreferenceObject(syncValue)[key]),
              ),
            );
            const changed = currentSerialized !== serialized;
            const next = current === null ? null : remaining;
            if (changed) {
              markDirty(namespace, next);
              patchesAfterFlight.set(namespace, {
                syncValue: next,
                serialized: serializedNamespaceValue(namespace, next),
                delayMs: 0,
                attempt: 0,
              });
            } else {
              clearDirty(namespace);
              cancelQueuedPatch(namespace);
            }
            applyNamespace(
              namespace,
              changed
                ? next === null
                  ? null
                  : { ...usagePreferenceObject(serverValue), ...next }
                : serverValue,
            );
          } else if (mergeKeyboard) {
            terminalKeyboardSaveVersion += 1;
            const remaining =
              currentSerialized === serialized ? null : pendingMobilePatch(current, syncValue);
            const deletePending = current === null && currentSerialized !== serialized;
            if (remaining === null && !deletePending) {
              clearDirty(namespace);
              cancelQueuedPatch(namespace);
              lastAcknowledged.set(
                namespace,
                serializedNamespaceValue(namespace, lastServerValues.get(namespace)),
              );
            } else {
              markDirty(namespace, remaining);
              patchesAfterFlight.set(namespace, {
                syncValue: remaining,
                serialized: serializedNamespaceValue(namespace, remaining),
                delayMs: 0,
                attempt: 0,
              });
            }
            if (refreshOverlapped) {
              // Keep the hydrated local view until a fresh read can order the two responses.
              void refreshUserPreferencesFromServer();
            } else {
              applyingServerPreferences = true;
              try {
                applyNamespace(
                  namespace,
                  remaining !== null
                    ? applyMobilePatch(serverValue, remaining)
                    : deletePending
                      ? null
                      : serverValue,
                );
              } finally {
                applyingServerPreferences = false;
              }
            }
          } else if (currentSerialized === serialized) {
            clearDirty(namespace);
          } else {
            markDirty(namespace, current);
            patchesAfterFlight.set(namespace, {
              syncValue: current,
              serialized: currentSerialized,
              delayMs: 0,
              attempt: 0,
            });
          }
          settlePatchWaiters(namespace, serialized);
          window.dispatchEvent(
            new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
              detail: { namespace },
            }),
          );
        } catch {
          if (isCurrentPreferenceGeneration(generation)) {
            const current = latestNamespaceValue(namespace);
            const currentSerialized = serializedNamespaceValue(namespace, current);
            if (currentSerialized !== serialized) {
              markDirty(namespace, current);
              patchesAfterFlight.set(namespace, {
                syncValue: current,
                serialized: currentSerialized,
                delayMs: 0,
                attempt: 0,
              });
            } else if (attempt < 3 && !patchesAfterFlight.has(namespace)) {
              patchesAfterFlight.set(namespace, {
                syncValue,
                serialized,
                delayMs: 1000 * 2 ** attempt,
                attempt: attempt + 1,
              });
            } else if (attempt >= 3) {
              settlePatchWaiters(
                namespace,
                serialized,
                new Error("Couldn't save settings. Check your connection and retry."),
              );
            }
          }
        } finally {
          if (inFlightPatches.get(namespace) === generation) inFlightPatches.delete(namespace);
          if (isCurrentPreferenceGeneration(generation)) {
            const next = patchesAfterFlight.get(namespace);
            if (next) {
              patchesAfterFlight.delete(namespace);
              schedulePatch(namespace, next.syncValue, next.serialized, next.delayMs, next.attempt);
            }
          }
        }
      })();
    }, delayMs),
  );
}

export function queueUserPreferencePatch(
  namespace: UserPreferenceNamespace,
  value: unknown | null,
): void {
  if (
    typeof window === "undefined" ||
    applyingServerPreferences ||
    !serverSupportsPreferences ||
    !preferenceConnectionIsCurrent() ||
    preferenceFetcher === null
  ) {
    return;
  }
  const syncValue =
    namespace === "mobile_assistant"
      ? mergeMobilePatch(readDirtyValue(namespace).value, value)
      : namespace === "usage_context"
        ? mergeUsagePreferencePatch(readDirtyValue(namespace).value, value)
        : namespace === "task_board" && value !== null
          ? {
              ...usagePreferenceObject(readDirtyValue(namespace).value),
              ...usagePreferenceObject(value),
            }
          : normalizedSyncValue(namespace, value);
  const serialized = serializedNamespaceValue(namespace, syncValue);
  for (const waiter of patchWaiters) {
    if (waiter.namespace === namespace && waiter.serialized !== serialized) {
      waiter.finish(new Error("A newer edit replaced this save. Please retry."));
    }
  }
  if (lastAcknowledged.get(namespace) === serialized && !readDirtyNamespaces().has(namespace))
    return;
  markDirty(namespace, syncValue);
  schedulePatch(namespace, syncValue, serialized, 250, 0);
}

/** Serialize card edits in this tab, then reapply each edit on conflicts from another device. */
export function saveUsageBoardBands(
  update: ((bands: unknown[]) => unknown[]) | unknown[],
): Promise<unknown[]> | undefined {
  const fetcher = preferenceFetcher;
  if (!serverSupportsPreferences || !fetcher || !preferenceConnectionIsCurrent()) return;
  const generation = syncGeneration;
  const latestBands = () => {
    const current = usagePreferenceObject(
      usagePreferenceObject(lastServerValues.get("usage_context")).board,
    ).bands;
    return Array.isArray(current) ? current : [];
  };
  const snapshot = Array.isArray(update) ? latestBands() : null;
  const save = usageBandWrites.then(async () => {
    let expected = snapshot ?? latestBands();
    for (let attempt = 0; attempt < 4; attempt += 1) {
      if (!isCurrentPreferenceGeneration(generation))
        throw new Error("The account or server changed.");
      const next = typeof update === "function" ? update(expected) : update;
      // oxlint-disable-next-line no-await-in-loop -- each retry needs the latest server bands.
      const response = await fetcher("/v1/me/preferences/usage_context", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value: {}, usage_board_bands: { expected, next } }),
      });
      // oxlint-disable-next-line no-await-in-loop -- the response determines whether to retry.
      const body = await response.json();
      if (!isCurrentPreferenceGeneration(generation))
        throw new Error("The account or server changed.");
      if (response.status === 409 && Array.isArray(body.detail?.bands)) {
        if (snapshot)
          throw new Error("Usage pool groups changed. Reload settings before importing again.");
        expected = body.detail.bands;
        continue;
      }
      if (!response.ok || !isEnvelope(body)) throw new Error("Could not save usage pool groups.");
      const bands = usagePreferenceObject(
        usagePreferenceObject(body.settings.usage_context).board,
      ).bands;
      if (!Array.isArray(bands))
        throw new Error("The server did not confirm the usage pool groups.");
      const patch = { board: { bands } };
      const server = mergeUsagePreferencePatch(lastServerValues.get("usage_context"), patch, true);
      lastServerValues.set("usage_context", server);
      usageSaveVersion += 1;
      applyingServerPreferences = true;
      try {
        applyNamespace(
          "usage_context",
          mergeUsagePreferencePatch(localNamespaceValue("usage_context"), patch, true),
        );
      } finally {
        applyingServerPreferences = false;
      }
      return bands;
    }
    throw new Error("Usage pool groups kept changing. Try again.");
  });
  usageBandWrites = save.catch(() => undefined);
  return save;
}

/** Observe the exact queued value, rather than an older in-flight namespace acknowledgement. */
export function queueAcknowledgedUserPreferencePatch(
  namespace: UserPreferenceNamespace,
  value: unknown | null,
  signal?: AbortSignal,
): Promise<void> {
  if (
    typeof window === "undefined" ||
    applyingServerPreferences ||
    !serverSupportsPreferences ||
    preferenceFetcher === null ||
    !preferenceConnectionIsCurrent()
  ) {
    return Promise.reject(new Error("Settings sync is not ready. Try again when connected."));
  }
  if (signal?.aborted) return Promise.reject(new Error("Save cancelled."));
  const serialized = serializedNamespaceValue(namespace, value);
  if (lastAcknowledged.get(namespace) === serialized && !readDirtyNamespaces().has(namespace)) {
    return Promise.resolve();
  }
  return new Promise((resolve, reject) => {
    const abort = () => waiter.finish(new Error("Save cancelled."));
    const timer = window.setTimeout(
      () => waiter.finish(new Error("Save wasn't confirmed. Check your connection and retry.")),
      30_000,
    );
    const waiter = {
      namespace,
      serialized,
      finish: (error?: Error) => {
        patchWaiters.delete(waiter);
        window.clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
        if (error) reject(error);
        else resolve();
      },
    };
    patchWaiters.add(waiter);
    signal?.addEventListener("abort", abort, { once: true });
    try {
      queueUserPreferencePatch(namespace, value);
    } catch (error) {
      waiter.finish(error instanceof Error ? error : new Error("Couldn't queue settings."));
    }
  });
}

export function syncAllUserPreferencesFromLocal(): void {
  const envelope = collectLocalUserPreferences();
  for (const namespace of Object.keys(CATEGORY_CONFIG) as UserPreferenceNamespace[]) {
    const value = envelope.settings[namespace] ?? null;
    if (namespace === "usage_context" && value !== null) {
      const patch = usagePreferenceDifference(lastServerValues.get(namespace), value, true);
      const board = usagePreferenceObject(patch.board);
      Reflect.deleteProperty(board, "bands");
      Reflect.deleteProperty(board, "hidden");
      if (patch.board && Object.keys(board).length === 0) Reflect.deleteProperty(patch, "board");
      if (Object.keys(patch).length > 0) queueUserPreferencePatch(namespace, patch);
    } else {
      queueUserPreferencePatch(namespace, value);
    }
    window.dispatchEvent(new Event(CATEGORY_CONFIG[namespace].eventName));
  }
}

/** Test-only reset for module-scoped boot/debounce state. */
export function resetUserPreferencesSyncForTests(): void {
  for (const waiter of patchWaiters) waiter.finish(new Error("Settings sync reset."));
  for (const timer of pendingTimers.values()) window.clearTimeout(timer);
  pendingTimers.clear();
  patchScheduleSequences.clear();
  patchesAfterFlight.clear();
  inFlightPatches.clear();
  lastAcknowledged.clear();
  lastServerValues.clear();
  usageBandWrites = Promise.resolve();
  usageSaveVersion = 0;
  taskBoardSaveVersion = 0;
  preferenceFetcher = null;
  serverSupportsPreferences = false;
  applyingServerPreferences = false;
  activeOwnerId = null;
  activeServerId = "__default__";
  activeConnectionId = "__default__";
  syncGeneration = 0;
  terminalKeyboardSaveVersion = 0;
  preferenceConnectionIsCurrent = () => true;
  lastFocusRefreshAt = 0;
  if (refreshListenersInstalled) {
    window.removeEventListener("focus", refreshOnFocus);
    document.removeEventListener("visibilitychange", refreshOnVisibility);
    refreshListenersInstalled = false;
  }
}
