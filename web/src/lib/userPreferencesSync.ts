import { randomUUID } from "@/lib/randomUUID";
import { normalizePeerReach } from "@/lib/peerReach";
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
  | "host_badges"
  | "file_browser"
  | "task_board"
  | "keep_warm"
  | "child_idle"
  | "runner_log_warnings"
  | "sidebar_layout"
  | "sound_alerts"
  | "worktree_defaults"
  | "voice_input"
  | "prompt_snippets"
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
const TASK_BOARD_LEGACY_OWNER_KEY = "omnigent:task-board-legacy-owner";
const TASK_BOARD_DEVICE_CANDIDATES_KEY = "omnigent:task-board-device-candidates";
const TASK_BOARD_TAB_SCOPE_KEY = "omnigent:task-board-tab-owner";
export const TASK_BOARD_EDIT_QUEUE_KEY = "omnigent:task-board-edit-queue";
export const TASK_BOARD_SAVE_FAILED_KEY = "omnigent:task-board-save-failed";
const UNBOUND_BOARD_OWNER = "__unbound_task_board__";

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
    host_badges: {
      storageKey: "omnigent:host-badges",
      eventName: "omnigent:host-badges-changed",
    },
    file_browser: {
      storageKey: "omnigent:file-browser",
      eventName: "omnigent:file-browser-change",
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
    prompt_snippets: {
      storageKey: "omnigent:prompt-snippets",
      eventName: "omnigent:prompt-snippets-changed",
    },
  };

const USER_PREFERENCES_SCOPE_KEY = "omnigent:user-preferences-owner";
export const USER_PREFERENCES_DIRTY_KEY = "omnigent:user-preferences-dirty";
const USER_PREFERENCES_DIRTY_VALUES_KEY = "omnigent:user-preferences-dirty-values";
// Older clients interpret an incomplete mobile_assistant snapshot as a deletion.
const TERMINAL_KEYBOARD_DIRTY_KEY = "omnigent:terminal-keyboard-dirty";
export const COLLAB_DIRTY_KEY = "omnigent:session-collab-edit-queue";
const COLLAB_WRITE_GEN_PREFIX = "omnigent:session-collab-write-gen:";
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
let promptSnippetsSaveVersion = 0;
let collabSaveVersion = 0;
let promptSnippetsScopeDeactivated = false;
const PROMPT_SNIPPETS_WRITE_GEN_PREFIX = "omnigent:prompt-snippets-write-gen:";
let taskBoardTimer: number | undefined;
let taskBoardInFlight: number | undefined;
let taskBoardImportRejected = false;
let taskBoardAuthPaused = false;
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

interface CollabOperation {
  id: string;
  value: Record<string, unknown> | null;
  retry?: boolean;
}
interface CollabQueue {
  collabOperations: CollabOperation[];
}
let collabTimer: number | undefined;
let collabInFlight: number | undefined;
const collabWaiters = new Map<string, (error?: Error) => void>();

function collabOperations(): CollabOperation[] {
  const queue = readQueueValue(COLLAB_DIRTY_KEY, "session_collab");
  const stored = queue.value as Partial<CollabQueue> | null;
  return queue.found && Array.isArray(stored?.collabOperations) ? stored.collabOperations : [];
}

function storeCollabOperations(operations: CollabOperation[]): void {
  writeQueueValue(
    COLLAB_DIRTY_KEY,
    "session_collab",
    { collabOperations: operations },
    !operations.length,
  );
}

function importLegacyCollabOperation(): void {
  if (!readLegacyDirtyNamespaces().has("session_collab")) return;
  const dirty = readDirtyValue("session_collab");
  const value = dirty.found ? dirty.value : localNamespaceValue("session_collab");
  // Recover the wrapper emitted by an earlier build as well as old snapshots.
  const wrapped =
    value && typeof value === "object" && !Array.isArray(value)
      ? (value as Partial<CollabQueue>).collabOperations
      : undefined;
  const imported = Array.isArray(wrapped)
    ? wrapped.map((operation) => ({
        ...operation,
        retry:
          operation.retry ??
          (operation.value === null ||
            (!("childPeerReach" in asPlainRecord(operation.value)) &&
              !("crossTreeInitiator" in asPlainRecord(operation.value)))),
      }))
    : [{ id: randomUUID(), value: value === null ? null : asPlainRecord(value), retry: true }];
  const current = collabOperations();
  const known = new Set(current.map((operation) => operation.id));
  storeCollabOperations([...imported.filter((operation) => !known.has(operation.id)), ...current]);
  clearLegacyDirty("session_collab");
}

function collabWriteGeneration(scope = dirtyOwnerKey()): string | null {
  try {
    return window.localStorage.getItem(`${COLLAB_WRITE_GEN_PREFIX}${scope}`);
  } catch {
    return null;
  }
}

function bumpCollabWriteGeneration(): void {
  collabSaveVersion += 1;
  try {
    window.localStorage.setItem(`${COLLAB_WRITE_GEN_PREFIX}${dirtyOwnerKey()}`, randomUUID());
  } catch {
    /* Local generation still fences this tab. */
  }
}

function applyCollabOperations(base: unknown, operations: CollabOperation[]): unknown {
  let current = base;
  for (const operation of operations) {
    if (operation.value === null) {
      const raw = asPlainRecord(current);
      current = Object.fromEntries(
        ["enabled", "childPeerReach", "crossTreeInitiator", "sessionChoice"]
          .filter((key) => key in raw)
          .map((key) => [key, raw[key]]),
      );
    } else {
      current = mergeShallowDictPatch(current, operation.value);
    }
  }
  return current;
}

function applyCollabCache(operations: CollabOperation[]): void {
  applyingServerPreferences = true;
  try {
    applyNamespace(
      "session_collab",
      applyCollabOperations(lastServerValues.get("session_collab") ?? null, operations),
    );
  } finally {
    applyingServerPreferences = false;
  }
}

function scheduleCollabPatch(delay = 250, attempt = 0): void {
  if (
    collabTimer !== undefined ||
    collabInFlight !== undefined ||
    !serverSupportsPreferences ||
    !preferenceFetcher
  )
    return;
  const generation = syncGeneration;
  collabTimer = window.setTimeout(() => {
    collabTimer = undefined;
    if (!isCurrentPreferenceGeneration(generation) || !preferenceFetcher) return;
    const operations = collabOperations();
    if (!operations.length) return;
    const batch: CollabOperation[] = [];
    for (const operation of operations) {
      if (batch.length && (operation.value === null || batch[0].value === null)) break;
      batch.push(operation);
    }
    const ids = new Set(batch.map((operation) => operation.id));
    const value =
      batch[0].value === null
        ? null
        : Object.assign({}, ...batch.map((operation) => operation.value));
    const fetcher = preferenceFetcher;
    const before = lastServerValues.get("session_collab") ?? null;
    collabInFlight = generation;
    void (async () => {
      let error: Error | undefined;
      try {
        const response = await fetcher("/v1/me/preferences/session_collab", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ value }),
        });
        if (!isCurrentPreferenceGeneration(generation)) return;
        if (!response.ok)
          throw Object.assign(
            new Error("Couldn't save settings. Check your connection and retry."),
            { status: response.status },
          );
        let envelope: unknown = await response.json().catch(() => null);
        if (!isCurrentPreferenceGeneration(generation)) return;
        if (!validCollabEnvelope(envelope)) {
          const refreshed = await fetcher("/v1/me", { cache: "no-store" });
          if (!isCurrentPreferenceGeneration(generation)) return;
          if (!refreshed.ok) throw new Error("Couldn't confirm settings. Retry.");
          const body = (await refreshed.json()) as { user_id?: unknown; preferences?: unknown };
          if (!isCurrentPreferenceGeneration(generation)) return;
          const responseOwner = typeof body.user_id === "string" ? body.user_id : null;
          if (responseOwner !== activeOwnerId || !validCollabEnvelope(body.preferences))
            throw new Error("Couldn't confirm settings. Retry.");
          envelope = body.preferences;
        }
        if (!validCollabEnvelope(envelope)) throw new Error("Couldn't confirm settings. Retry.");
        bumpCollabWriteGeneration();
        lastServerValues.set("session_collab", envelope.settings.session_collab ?? null);
        lastAcknowledged.set(
          "session_collab",
          serializedNamespaceValue("session_collab", envelope.settings.session_collab ?? null),
        );
        if (
          value !== null &&
          Object.entries(value).some(
            ([key, expected]) =>
              JSON.stringify(asPlainRecord(envelope.settings.session_collab)[key]) !==
              JSON.stringify(expected),
          )
        )
          throw new Error("The server did not confirm these settings. Retry.");
        if (value === null) {
          const prior = asPlainRecord(before);
          const confirmed = asPlainRecord(envelope.settings.session_collab);
          if (
            JSON.stringify(normalizePeerReach(prior)) !==
              JSON.stringify(normalizePeerReach(confirmed)) ||
            (prior.enabled === false && confirmed.enabled !== false) ||
            ("sessionChoice" in prior &&
              JSON.stringify(prior.sessionChoice) !== JSON.stringify(confirmed.sessionChoice))
          ) {
            throw new Error("The server did not preserve collaboration settings. Retry.");
          }
        }
      } catch (cause) {
        error = cause instanceof Error ? cause : new Error("Couldn't save settings. Retry.");
      }
      if (!isCurrentPreferenceGeneration(generation)) return;
      importLegacyCollabOperation();
      const transient =
        error !== undefined &&
        (!("status" in error) ||
          typeof error.status !== "number" ||
          error.status >= 500 ||
          [408, 425, 429].includes(error.status));
      // A rollout refusal rejects the whole PATCH, including unrelated edits.
      const reachConflict =
        error !== undefined &&
        "status" in error &&
        error.status === 409 &&
        value !== null &&
        ("childPeerReach" in value || "crossTreeInitiator" in value);
      const retryIds = new Set(
        batch
          .filter(
            (operation) =>
              (transient && operation.retry) ||
              (reachConflict &&
                operation.value !== null &&
                !("childPeerReach" in operation.value) &&
                !("crossTreeInitiator" in operation.value)),
          )
          .map((operation) => operation.id),
      );
      const remaining = collabOperations().filter(
        (operation) => !ids.has(operation.id) || retryIds.has(operation.id),
      );
      storeCollabOperations(remaining);
      applyCollabCache(remaining);
      for (const operation of batch) {
        if (retryIds.has(operation.id)) continue;
        const superseded =
          value !== null &&
          operation.value !== null &&
          Object.entries(operation.value).some(
            ([key, original]) => JSON.stringify(value[key]) !== JSON.stringify(original),
          );
        collabWaiters.get(operation.id)?.(
          error ??
            (superseded ? new Error("A newer edit replaced this save. Please retry.") : undefined),
        );
      }
      if (error) {
        // The reach editor observes its own rejected promise. A namespace-wide
        // rejection would abort unrelated saves that are still in the queue.
        if (!reachConflict) {
          window.dispatchEvent(
            new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
              detail: {
                namespace: "session_collab",
                status: "status" in error ? error.status : 0,
                detail: error.message,
              },
            }),
          );
        }
        if (!("status" in error) || error.status !== 422) void refreshUserPreferencesFromServer();
      } else {
        window.dispatchEvent(
          new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
            detail: { namespace: "session_collab" },
          }),
        );
      }
      if (collabInFlight === generation) collabInFlight = undefined;
      if (retryIds.size) {
        if (attempt < 3) scheduleCollabPatch(1000 * 2 ** attempt, attempt + 1);
      } else scheduleCollabPatch();
    })();
  }, delay);
}

function validCollabEnvelope(value: unknown): value is UserPreferencesEnvelope {
  if (!isEnvelope(value) || Array.isArray(value.settings)) return false;
  const collab = value.settings.session_collab ?? null;
  return (
    (collab === null || (typeof collab === "object" && !Array.isArray(collab))) &&
    normalizePeerReach(collab) !== null
  );
}

function queueCollabOperation(value: unknown | null, finish?: (error?: Error) => void): string {
  const operation: CollabOperation = {
    id: randomUUID(),
    value: value === null ? null : asPlainRecord(sessionCollabSyncValue(value)),
    retry:
      !finish &&
      (value === null ||
        (!("childPeerReach" in asPlainRecord(value)) &&
          !("crossTreeInitiator" in asPlainRecord(value)))),
  };
  if (finish)
    collabWaiters.set(operation.id, (error) => {
      collabWaiters.delete(operation.id);
      finish(error);
    });
  importLegacyCollabOperation();
  const operations = [...collabOperations(), operation];
  storeCollabOperations(operations);
  applyCollabCache(operations);
  scheduleCollabPatch();
  return operation.id;
}

function settlePatchWaiters(namespace: UserPreferenceNamespace, serialized: string, error?: Error) {
  for (const waiter of patchWaiters) {
    if (waiter.namespace === namespace && waiter.serialized === serialized) waiter.finish(error);
  }
}

function dirtyOwnerKey(): string {
  return `${activeServerId}:${activeOwnerId ?? "__local__"}`;
}

export function isPromptSnippetsScopeDeactivated(): boolean {
  return promptSnippetsScopeDeactivated;
}

export function getUserPreferencesScopeKey(): string {
  return promptSnippetsScopeDeactivated ? "__deactivated__" : dirtyOwnerKey();
}

export function getPromptSnippetsStorageKey(scope?: string): string {
  const resolvedScope =
    scope ?? (promptSnippetsScopeDeactivated ? "__deactivated__" : dirtyOwnerKey());
  const base = CATEGORY_CONFIG.prompt_snippets.storageKey;
  return resolvedScope === "__default__:__local__" ? base : `${base}:${resolvedScope}`;
}

function promptSnippetsWriteGenKey(scope = dirtyOwnerKey()): string {
  return `${PROMPT_SNIPPETS_WRITE_GEN_PREFIX}${scope}`;
}

function readPromptSnippetsWriteGeneration(scope = dirtyOwnerKey()): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(promptSnippetsWriteGenKey(scope));
  } catch {
    return null;
  }
}

function bumpPromptSnippetsWriteGeneration(scope = dirtyOwnerKey()): void {
  promptSnippetsSaveVersion += 1;
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(promptSnippetsWriteGenKey(scope), `${Date.now()}:${randomUUID()}`);
  } catch {
    // Keep tab-local save version guard when storage is full or disabled.
  }
}

function extractPromptSnippetMutationIds(value: unknown, includeDeletes: boolean): string[] {
  const ids = new Set<string>();
  if (isPromptSnippetDelta(value)) {
    for (const item of Array.isArray(value.upserts) ? value.upserts : []) {
      if (item && typeof item.id === "string") ids.add(item.id);
    }
    if (includeDeletes) {
      for (const id of Array.isArray(value.deletes) ? value.deletes : []) {
        if (typeof id === "string") ids.add(id);
      }
    }
  } else {
    for (const item of readSnippetEntryList(value)) {
      ids.add(item.id);
    }
  }
  return [...ids];
}

export function readLegacyCallingDefaultsDrafts(): unknown[] {
  try {
    const raw = safeParse(
      window.localStorage.getItem(`omnigent:calling-defaults-legacy-draft:${dirtyOwnerKey()}`),
    );
    return Array.isArray(raw) ? raw : raw == null ? [] : [raw];
  } catch {
    return [];
  }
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
  if (readQueueValue(COLLAB_DIRTY_KEY, "session_collab").found) dirty.add("session_collab");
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
  if (rawDirty === null) return false;
  if (namespace === "task_board") return hasPendingTaskBoardEdit(pendingTaskBoardEdit());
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
  scope = dirtyOwnerKey(),
): { found: boolean; value: unknown } {
  const parsed = safeParse(window.localStorage.getItem(key));
  if (!parsed || typeof parsed !== "object") return { found: false, value: null };
  const ownerValues = (parsed as Record<string, unknown>)[scope];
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
  scope = dirtyOwnerKey(),
): void {
  const parsed = safeParse(window.localStorage.getItem(key));
  const all =
    parsed && typeof parsed === "object" ? { ...(parsed as Record<string, unknown>) } : {};
  const current = all[scope];
  const ownerValues =
    current && typeof current === "object" && !Array.isArray(current)
      ? { ...(current as Record<string, unknown>) }
      : {};
  if (remove) Reflect.deleteProperty(ownerValues, namespace);
  else ownerValues[namespace] = value;
  if (Object.keys(ownerValues).length === 0) Reflect.deleteProperty(all, scope);
  else all[scope] = ownerValues;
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

function isShallowMergeNamespace(
  namespace: UserPreferenceNamespace,
): namespace is "host_colors" | "host_badges" | "file_browser" {
  return namespace === "host_colors" || namespace === "host_badges" || namespace === "file_browser";
}

function asPlainRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function mergeShallowDictPatch(base: unknown, patch: unknown): Record<string, unknown> | null {
  if (patch === null) return null;
  if (!patch || typeof patch !== "object" || Array.isArray(patch)) {
    return base === null ? null : { ...asPlainRecord(base) };
  }
  return { ...asPlainRecord(base), ...(patch as Record<string, unknown>) };
}

function shallowDictDifference(acknowledged: unknown, current: unknown): Record<string, unknown> {
  const sent = asPlainRecord(acknowledged);
  const latest = asPlainRecord(current);
  const diff: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(latest)) {
    if (!(key in sent) || JSON.stringify(sent[key]) !== JSON.stringify(value)) {
      diff[key] = value;
    }
  }
  return diff;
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

type PromptSnippetSyncEntry = Record<string, unknown> & { id: string };

interface PromptSnippetDeltaPayload {
  version: 1;
  upserts: PromptSnippetSyncEntry[];
  deletes: string[];
}

function isPromptSnippetDelta(value: unknown): value is PromptSnippetDeltaPayload {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  return record.version === 1 && ("upserts" in record || "deletes" in record);
}

function readSnippetEntryList(value: unknown): PromptSnippetSyncEntry[] {
  if (!value || typeof value !== "object" || Array.isArray(value)) return [];
  const raw = (value as { snippets?: unknown }).snippets;
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (item): item is Record<string, unknown> & { id: string } =>
      !!item &&
      typeof item === "object" &&
      !Array.isArray(item) &&
      typeof (item as { id?: unknown }).id === "string",
  );
}

function applyPromptSnippetDelta(baseValue: unknown, patch: unknown): unknown {
  if (patch === null) return null;
  if (!isPromptSnippetDelta(patch)) return patch;
  const baseItems = readSnippetEntryList(baseValue);
  const deletes = new Set(
    Array.isArray(patch.deletes)
      ? patch.deletes.filter((id): id is string => typeof id === "string")
      : [],
  );
  const rawUpserts = Array.isArray(patch.upserts)
    ? patch.upserts.filter(
        (item): item is Record<string, unknown> & { id: string } =>
          !!item && typeof item === "object" && !Array.isArray(item) && typeof item.id === "string",
      )
    : [];
  const upsertsById = new Map<string, Record<string, unknown> & { id: string }>();
  for (const item of rawUpserts) {
    if (!deletes.has(item.id)) upsertsById.set(item.id, item);
  }
  const seenExisting = new Set<string>();
  const kept: PromptSnippetSyncEntry[] = [];
  for (const existing of baseItems) {
    if (deletes.has(existing.id)) continue;
    seenExisting.add(existing.id);
    kept.push(upsertsById.get(existing.id) ?? existing);
  }
  const created: PromptSnippetSyncEntry[] = [];
  const seenCreated = new Set<string>();
  for (const item of rawUpserts) {
    if (deletes.has(item.id) || seenExisting.has(item.id) || seenCreated.has(item.id)) continue;
    seenCreated.add(item.id);
    created.push(item);
  }
  return { version: 1, snippets: [...created, ...kept] };
}

function mergePromptSnippetDelta(previous: unknown, incoming: unknown): unknown {
  if (incoming === null) return null;
  if (!isPromptSnippetDelta(incoming)) return incoming;
  if (previous == null) {
    return {
      version: 1,
      upserts: Array.isArray(incoming.upserts) ? incoming.upserts : [],
      deletes: Array.isArray(incoming.deletes) ? incoming.deletes : [],
    };
  }
  if (!isPromptSnippetDelta(previous)) {
    return applyPromptSnippetDelta(previous, incoming);
  }
  const deletes = new Set<string>(
    Array.isArray(previous.deletes)
      ? previous.deletes.filter((id): id is string => typeof id === "string")
      : [],
  );
  const upserts = new Map<string, Record<string, unknown> & { id: string }>();
  for (const item of Array.isArray(previous.upserts) ? previous.upserts : []) {
    if (item && typeof item.id === "string") upserts.set(item.id, item);
  }
  for (const deletedId of Array.isArray(incoming.deletes) ? incoming.deletes : []) {
    if (typeof deletedId !== "string") continue;
    upserts.delete(deletedId);
    deletes.add(deletedId);
  }
  const orderedUpserts: PromptSnippetSyncEntry[] = [];
  const seenNew = new Set<string>();
  for (const item of Array.isArray(incoming.upserts) ? incoming.upserts : []) {
    if (!item || typeof item.id !== "string") continue;
    deletes.delete(item.id);
    upserts.set(item.id, item);
    if (!seenNew.has(item.id)) {
      seenNew.add(item.id);
      orderedUpserts.push(item);
    }
  }
  for (const [id, item] of upserts) {
    if (!seenNew.has(id)) orderedUpserts.push(item);
  }
  return { version: 1, upserts: orderedUpserts, deletes: [...deletes] };
}

function pendingPromptSnippetDelta(current: unknown, acknowledged: unknown): unknown {
  if (!isPromptSnippetDelta(current)) return current;
  if (!isPromptSnippetDelta(acknowledged)) return current;
  const ackUpserts = new Map<string, string>();
  for (const item of Array.isArray(acknowledged.upserts) ? acknowledged.upserts : []) {
    if (item && typeof item.id === "string") ackUpserts.set(item.id, JSON.stringify(item));
  }
  const ackDeletes = new Set(Array.isArray(acknowledged.deletes) ? acknowledged.deletes : []);
  const remainingUpserts = (Array.isArray(current.upserts) ? current.upserts : []).filter(
    (item) =>
      item && typeof item.id === "string" && ackUpserts.get(item.id) !== JSON.stringify(item),
  );
  const remainingDeletes = (Array.isArray(current.deletes) ? current.deletes : []).filter(
    (id) => typeof id === "string" && !ackDeletes.has(id),
  );
  if (remainingUpserts.length === 0 && remainingDeletes.length === 0) return null;
  return { version: 1, upserts: remainingUpserts, deletes: remainingDeletes };
}

function localNamespaceValue(namespace: UserPreferenceNamespace): unknown | null {
  if (typeof window === "undefined") return null;
  const storageKey =
    namespace === "prompt_snippets"
      ? getPromptSnippetsStorageKey()
      : CATEGORY_CONFIG[namespace].storageKey;
  const raw = window.localStorage.getItem(storageKey);
  if (namespace === "context_indicator") return raw === "compact" ? "compact" : null;
  const parsed = safeParse(raw);
  return normalizedSyncValue(namespace, parsed);
}

export function collectLocalUserPreferences(
  includeUnscopedSnippets = false,
): UserPreferencesEnvelope {
  const settings: UserPreferencesEnvelope["settings"] = {};
  (Object.keys(CATEGORY_CONFIG) as UserPreferenceNamespace[]).forEach((namespace) => {
    let value = localNamespaceValue(namespace);
    if (
      value === null &&
      namespace === "prompt_snippets" &&
      includeUnscopedSnippets &&
      typeof window !== "undefined"
    ) {
      value = normalizedSyncValue(
        "prompt_snippets",
        safeParse(window.localStorage.getItem(CATEGORY_CONFIG.prompt_snippets.storageKey)),
      );
    }
    if (value !== null) settings[namespace] = value;
  });
  return { version: 1, settings };
}

function applyNamespace(namespace: UserPreferenceNamespace, value: unknown | null): void {
  const { storageKey: baseStorageKey, eventName } = CATEGORY_CONFIG[namespace];
  const storageKey =
    namespace === "prompt_snippets" ? getPromptSnippetsStorageKey() : baseStorageKey;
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
  skipPromptSnippets = false,
  skipCollab = false,
): void {
  const dirty = readDirtyNamespaces();
  const pendingDirty: UserPreferenceNamespace[] = [];
  applyingServerPreferences = true;
  try {
    for (const namespace of Object.keys(CATEGORY_CONFIG) as UserPreferenceNamespace[]) {
      if (namespace === "session_collab" && (skipCollab || collabInFlight === syncGeneration))
        continue;
      if (skipMobile && namespace === "mobile_assistant") continue;
      if (skipUsage && namespace === "usage_context") continue;
      if (skipTaskBoard && namespace === "task_board") continue;
      if (skipPromptSnippets && namespace === "prompt_snippets") continue;
      const serverNamespace = normalizedSyncValue(namespace, envelope.settings[namespace] ?? null);
      lastServerValues.set(namespace, serverNamespace);
      if (namespace === "task_board") {
        applyTaskBoardSnapshot(serverNamespace);
        continue;
      }
      if (dirty.has(namespace)) {
        const retained = readDirtyValue(namespace);
        if (namespace === "session_collab") {
          importLegacyCollabOperation();
          const operations = collabOperations();
          storeCollabOperations(operations);
          applyNamespace(namespace, applyCollabOperations(serverNamespace, operations));
          pendingDirty.push(namespace);
          continue;
        }
        if (namespace === "calling_defaults") {
          // The old queue held whole host snapshots, with no revision or
          // leaf baseline. Keep them recoverable, but never replay over
          // the account's newer revisioned calling defaults.
          try {
            const key = `omnigent:calling-defaults-legacy-draft:${dirtyOwnerKey()}`;
            const oldDraft = retained.found ? retained.value : localNamespaceValue(namespace);
            const previous = safeParse(window.localStorage.getItem(key));
            const drafts = Array.isArray(previous) ? previous : previous == null ? [] : [previous];
            if (!drafts.some((draft) => JSON.stringify(draft) === JSON.stringify(oldDraft))) {
              window.localStorage.setItem(key, JSON.stringify([...drafts, oldDraft]));
            }
            cancelQueuedPatch(namespace);
            clearDirty(namespace);
          } catch {
            // Keep the original durable queue if local storage cannot preserve it.
          }
          applyNamespace(namespace, serverNamespace);
          announceRejectedNamespace(
            namespace,
            "Earlier offline calling defaults were retained for review.",
          );
          continue;
        }
        if (retained.found) {
          applyNamespace(
            namespace,
            namespace === "mobile_assistant"
              ? applyMobilePatch(serverNamespace, retained.value)
              : namespace === "usage_context"
                ? mergeUsagePreferencePatch(serverNamespace, retained.value, true)
                : namespace === "prompt_snippets"
                  ? applyPromptSnippetDelta(serverNamespace, retained.value)
                  : isShallowMergeNamespace(namespace)
                    ? mergeShallowDictPatch(serverNamespace, retained.value)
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
    if (namespace === "session_collab") {
      scheduleCollabPatch();
      continue;
    }
    const retained = readDirtyValue(namespace);
    queueUserPreferencePatch(
      namespace,
      retained.found ? retained.value : localNamespaceValue(namespace),
    );
  }
  if (!skipTaskBoard) scheduleTaskBoardPatch();
}

export async function refreshUserPreferencesFromServer(): Promise<void> {
  const fetcher = preferenceFetcher;
  const generation = syncGeneration;
  if (!serverSupportsPreferences || fetcher === null || !preferenceConnectionIsCurrent()) return;
  const keyboardSaveVersion = terminalKeyboardSaveVersion;
  const usageVersion = usageSaveVersion;
  const taskBoardVersion = taskBoardSaveVersion;
  const promptSnippetsVersion = promptSnippetsSaveVersion;
  const promptSnippetsScope = dirtyOwnerKey();
  const promptSnippetsWriteGen = readPromptSnippetsWriteGeneration(promptSnippetsScope);
  const collabVersion = collabSaveVersion;
  const collabWriteGen = collabWriteGeneration();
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
    taskBoardAuthPaused = false;
    // The GET may have taken its snapshot before a keyboard PATCH committed.
    const skipMobile = keyboardSaveVersion !== terminalKeyboardSaveVersion;
    const skipUsage = usageVersion !== usageSaveVersion;
    const skipTaskBoard = taskBoardVersion !== taskBoardSaveVersion;
    const skipPromptSnippets =
      promptSnippetsVersion !== promptSnippetsSaveVersion ||
      promptSnippetsWriteGen !== readPromptSnippetsWriteGeneration(promptSnippetsScope);
    const skipCollab =
      collabVersion !== collabSaveVersion || collabWriteGen !== collabWriteGeneration();
    hydrateServerEnvelope(
      data.preferences,
      skipMobile,
      skipUsage,
      skipTaskBoard,
      skipPromptSnippets,
      skipCollab,
    );
    if (skipMobile || skipUsage || skipTaskBoard || skipPromptSnippets || skipCollab) {
      void refreshUserPreferencesFromServer();
    }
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
  cancelTaskBoardPatch();
  if (collabTimer !== undefined) window.clearTimeout(collabTimer);
  collabTimer = undefined;
  collabInFlight = undefined;
  for (const finish of collabWaiters.values()) finish(new Error("The account or server changed."));
  collabWaiters.clear();
  taskBoardImportRejected = false;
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
  window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, preferenceScope);
  if (previousScope !== null && previousScope !== preferenceScope) {
    hydrateServerEnvelope({ version: 1, settings: {} });
    window.localStorage.removeItem("omnigent:always-use-worktree");
  } else {
    if (
      localNamespaceValue("worktree_defaults") === null &&
      window.localStorage.getItem("omnigent:always-use-worktree") === "true"
    ) {
      applyNamespace("worktree_defaults", { alwaysUseWorktree: true });
    }
    window.dispatchEvent(new Event(CATEGORY_CONFIG.prompt_snippets.eventName));
  }
}

export function deactivateUserPreferencesSync(): void {
  cancelPreferenceActivity();
  serverSupportsPreferences = false;
  preferenceFetcher = null;
  if (!promptSnippetsScopeDeactivated) {
    promptSnippetsScopeDeactivated = true;
    if (typeof window !== "undefined") {
      window.dispatchEvent(new Event(CATEGORY_CONFIG.prompt_snippets.eventName));
    }
  }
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

export function taskBoardScope() {
  return window.sessionStorage.getItem(TASK_BOARD_TAB_SCOPE_KEY) ?? UNBOUND_BOARD_OWNER;
}

function sharedTaskBoardCacheIsCurrent() {
  const owner = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
  return (owner ?? UNBOUND_BOARD_OWNER) === taskBoardScope();
}

export function readTaskBoardCache(): string | null {
  // A disconnected tab can keep its own view when the shared cache changes accounts.
  const storage = sharedTaskBoardCacheIsCurrent() ? window.localStorage : window.sessionStorage;
  return storage.getItem(TASK_BOARD_STORAGE_KEY);
}

function applyTaskBoardCache(value: Record<string, unknown> | null) {
  if (value === null) window.sessionStorage.removeItem(TASK_BOARD_STORAGE_KEY);
  else window.sessionStorage.setItem(TASK_BOARD_STORAGE_KEY, JSON.stringify(value));
  if (sharedTaskBoardCacheIsCurrent()) {
    applyNamespace("task_board", value);
  } else {
    window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
  }
}

function initializeTaskBoardScope() {
  const scope = dirtyOwnerKey();
  const tabScope = taskBoardScope();
  if (tabScope !== scope) window.sessionStorage.removeItem(TASK_BOARD_STORAGE_KEY);
  window.sessionStorage.setItem(TASK_BOARD_TAB_SCOPE_KEY, scope);
  const priorScope = window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
  if (window.localStorage.getItem(TASK_BOARD_LEGACY_OWNER_KEY) === null) {
    window.localStorage.setItem(TASK_BOARD_LEGACY_OWNER_KEY, priorScope ?? scope);
  }
  const candidates = readQueueValue(TASK_BOARD_DEVICE_CANDIDATES_KEY, "task_board", scope);
  if (!candidates.found) {
    // Capture the old device cache before hydration writes a server snapshot over it.
    const cache =
      priorScope === scope && window.localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY) !== scope
        ? localNamespaceValue("task_board")
        : null;
    writeQueueValue(TASK_BOARD_DEVICE_CANDIDATES_KEY, "task_board", cache, false, scope);
  }
  const oldPending = readQueueValue(USER_PREFERENCES_DIRTY_VALUES_KEY, "task_board", scope);
  if (oldPending.found) {
    storeTaskBoardEdit(
      mergeTaskBoardQueue(makeTaskBoardEdit(oldPending.value), pendingTaskBoardEdit(scope)),
      scope,
    );
    clearLegacyDirty("task_board");
  }
  const unbound = pendingTaskBoardEdit(UNBOUND_BOARD_OWNER);
  if (tabScope === UNBOUND_BOARD_OWNER && hasPendingTaskBoardEdit(unbound)) {
    if (priorScope === null || priorScope === scope)
      storeTaskBoardEdit(mergeTaskBoardQueue(unbound, pendingTaskBoardEdit(scope)), scope);
    storeTaskBoardEdit({ fields: {}, aliases: {} }, UNBOUND_BOARD_OWNER);
  }
}

export function hasTaskBoardLegacyFallback() {
  const bound =
    window.localStorage.getItem(TASK_BOARD_LEGACY_OWNER_KEY) ??
    window.localStorage.getItem(USER_PREFERENCES_SCOPE_KEY);
  const scope = taskBoardScope();
  return (
    (bound === null || bound === scope) &&
    window.localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY) !== scope
  );
}

export function taskBoardSaveFailed() {
  return readQueueValue(TASK_BOARD_SAVE_FAILED_KEY, "task_board", taskBoardScope()).found;
}

interface TaskBoardEdit {
  id: string;
  value: unknown;
}

interface TaskBoardQueue {
  fields: Record<string, TaskBoardEdit>;
  aliases: Record<string, TaskBoardEdit>;
}

function pendingTaskBoardEdit(scope = taskBoardScope()): TaskBoardQueue {
  const raw =
    scope === UNBOUND_BOARD_OWNER
      ? safeParse(window.sessionStorage.getItem(TASK_BOARD_EDIT_QUEUE_KEY))
      : readQueueValue(TASK_BOARD_EDIT_QUEUE_KEY, "task_board", scope).value;
  const queued = usagePreferenceObject(raw);
  return {
    fields: usagePreferenceObject(queued.fields) as TaskBoardQueue["fields"],
    aliases: usagePreferenceObject(queued.aliases) as TaskBoardQueue["aliases"],
  };
}

function hasPendingTaskBoardEdit(queue: TaskBoardQueue) {
  return Object.keys(queue.fields).length > 0 || Object.keys(queue.aliases).length > 0;
}

function storeTaskBoardEdit(queue: TaskBoardQueue, scope = taskBoardScope()) {
  const remove = !hasPendingTaskBoardEdit(queue);
  // Before the tab has confirmed its scope, its edits cannot be claimed by another tab.
  if (scope === UNBOUND_BOARD_OWNER) {
    if (remove) window.sessionStorage.removeItem(TASK_BOARD_EDIT_QUEUE_KEY);
    else window.sessionStorage.setItem(TASK_BOARD_EDIT_QUEUE_KEY, JSON.stringify(queue));
    return;
  }
  writeQueueValue(TASK_BOARD_EDIT_QUEUE_KEY, "task_board", queue, remove, scope);
}

function makeTaskBoardEdit(edit: unknown): TaskBoardQueue {
  const { hostAliases, ...fields } = usagePreferenceObject(edit);
  const id = randomUUID();
  const tag = (values: Record<string, unknown>) =>
    Object.fromEntries(Object.entries(values).map(([key, value]) => [key, { id, value }]));
  return { fields: tag(fields), aliases: tag(usagePreferenceObject(hostAliases)) };
}

function mergeTaskBoardQueue(previous: TaskBoardQueue, edit: TaskBoardQueue): TaskBoardQueue {
  return {
    fields: { ...previous.fields, ...edit.fields },
    aliases: { ...previous.aliases, ...edit.aliases },
  };
}

function taskBoardEditValues(entries: Record<string, TaskBoardEdit>) {
  return Object.fromEntries(Object.entries(entries).map(([key, edit]) => [key, edit.value]));
}

function applyTaskBoardEdit(previous: unknown, edit: unknown) {
  const current = usagePreferenceObject(previous);
  const patch = usagePreferenceObject(edit);
  const result = { ...current, ...patch };
  if (Object.hasOwn(patch, "hostAliases")) {
    const aliases = {
      ...usagePreferenceObject(current.hostAliases),
      ...usagePreferenceObject(patch.hostAliases),
    };
    result.hostAliases = Object.fromEntries(
      Object.entries(aliases).filter(([, alias]) => alias !== null),
    );
  }
  return result;
}

function unacknowledgedTaskBoardEdit(sent: TaskBoardQueue, scope: string): TaskBoardQueue {
  const pending = pendingTaskBoardEdit(scope);
  const remaining = (
    current: Record<string, TaskBoardEdit>,
    acknowledged: Record<string, TaskBoardEdit>,
  ) =>
    Object.fromEntries(
      Object.entries(current).filter(([key, edit]) => edit.id !== acknowledged[key]?.id),
    );
  return {
    fields: remaining(pending.fields, sent.fields),
    aliases: remaining(pending.aliases, sent.aliases),
  };
}

function taskBoardDeviceCandidates() {
  return usagePreferenceObject(
    readQueueValue(TASK_BOARD_DEVICE_CANDIDATES_KEY, "task_board", taskBoardScope()).value,
  );
}

function applyTaskBoardSnapshot(server: unknown) {
  const pending = pendingTaskBoardEdit();
  const device = taskBoardDeviceCandidates();
  const merged = applyTaskBoardEdit(
    { ...device, ...usagePreferenceObject(server) },
    {
      ...taskBoardEditValues(pending.fields),
      ...(Object.keys(pending.aliases).length && {
        hostAliases: taskBoardEditValues(pending.aliases),
      }),
    },
  );
  applyTaskBoardCache(Object.keys(merged).length ? merged : null);
}

function cancelTaskBoardPatch() {
  if (taskBoardTimer !== undefined) window.clearTimeout(taskBoardTimer);
  taskBoardTimer = undefined;
}

function scheduleTaskBoardPatch(delay = 250, retries = 0) {
  const fetcher = preferenceFetcher;
  const generation = syncGeneration;
  if (
    !serverSupportsPreferences ||
    !fetcher ||
    taskBoardAuthPaused ||
    !isCurrentPreferenceGeneration(generation)
  )
    return;
  if (taskBoardInFlight === generation) return;
  cancelTaskBoardPatch();
  taskBoardTimer = window.setTimeout(() => {
    taskBoardTimer = undefined;
    if (!isCurrentPreferenceGeneration(generation)) return;
    const pending = pendingTaskBoardEdit();
    const initial = lastServerValues.get("task_board");
    const editing = hasPendingTaskBoardEdit(pending);
    const legacy =
      !editing && !taskBoardImportRejected
        ? {
            ...(hasTaskBoardLegacyFallback() ? legacyTaskBoardPreferences() : {}),
            ...taskBoardDeviceCandidates(),
          }
        : {};
    const importing = Object.keys(legacy).length > 0;
    if (!importing && !editing) return;
    taskBoardInFlight = generation;

    void (async () => {
      const scope = dirtyOwnerKey();
      let retry = false;
      try {
        const response = await fetcher("/v1/me/preferences/task_board", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            value: taskBoardEditValues(pending.fields),
            ...(Object.keys(pending.aliases).length && {
              task_board_host_aliases: taskBoardEditValues(pending.aliases),
            }),
            ...(importing && { task_board_import: legacy }),
          }),
        });
        if (!isCurrentPreferenceGeneration(generation)) return;
        if (response.status === 401) {
          taskBoardAuthPaused = true;
          return;
        }
        const permanent =
          response.status >= 400 &&
          response.status < 500 &&
          ![408, 425, 429].includes(response.status);
        const body: unknown = await response.json().catch(() => null);
        if (!isCurrentPreferenceGeneration(generation)) return;
        if (!permanent && (!response.ok || !isEnvelope(body)))
          throw new Error("Task board save failed");
        taskBoardSaveVersion += 1;
        storeTaskBoardEdit(unacknowledgedTaskBoardEdit(pending, scope), scope);
        if (permanent) {
          if (importing) taskBoardImportRejected = true;
          writeQueueValue(TASK_BOARD_SAVE_FAILED_KEY, "task_board", true, false, scope);
          applyTaskBoardSnapshot(lastServerValues.get("task_board"));
          window.dispatchEvent(
            new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
              detail: { namespace: "task_board", status: response.status },
            }),
          );
        } else if (isEnvelope(body)) {
          if (importing) {
            if (hasTaskBoardLegacyFallback()) {
              window.localStorage.setItem(TASK_BOARD_LEGACY_IMPORTED_KEY, scope);
            }
            writeQueueValue(TASK_BOARD_DEVICE_CANDIDATES_KEY, "task_board", null, false, scope);
          }
          if (taskBoardSaveFailed() && !taskBoardImportRejected)
            writeQueueValue(TASK_BOARD_SAVE_FAILED_KEY, "task_board", null, true, scope);
          const server = body.settings.task_board ?? null;
          const refreshOverlapped = initial !== lastServerValues.get("task_board");
          lastServerValues.set("task_board", server);
          applyTaskBoardSnapshot(server);
          if (refreshOverlapped) void refreshUserPreferencesFromServer();
          window.dispatchEvent(
            new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
              detail: { namespace: "task_board" },
            }),
          );
        }
      } catch {
        if (!isCurrentPreferenceGeneration(generation)) return;
        // Another tab can acknowledge while this request is in flight.
        retry = importing
          ? hasTaskBoardLegacyFallback() || Object.keys(taskBoardDeviceCandidates()).length > 0
          : hasPendingTaskBoardEdit(pendingTaskBoardEdit());
        if (retry && retries >= 3) {
          writeQueueValue(TASK_BOARD_SAVE_FAILED_KEY, "task_board", true, false, scope);
          window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
        }
      } finally {
        if (taskBoardInFlight === generation) taskBoardInFlight = undefined;
        if (isCurrentPreferenceGeneration(generation)) {
          if (retry) {
            if (retries < 3) scheduleTaskBoardPatch(1000 * 2 ** retries, retries + 1);
          } else {
            scheduleTaskBoardPatch(0);
          }
        }
      }
    })();
  }, delay);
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
  promptSnippetsScopeDeactivated = false;
  preferenceFetcher = fetcher;
  preferenceConnectionIsCurrent = isCurrentConnection;
  taskBoardAuthPaused = false;
  initializeTaskBoardScope();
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
  taskBoardImportRejected = false;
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
        hydrateServerEnvelope({ version: 1, settings: {} }, false, false, true);
        window.localStorage.setItem(USER_PREFERENCES_SCOPE_KEY, preferenceScope);
        applyTaskBoardSnapshot(null);
      }
      const initialEnvelope = scopeChanged
        ? { version: 1 as const, settings: {} }
        : collectLocalUserPreferences(previousScope === null);
      delete initialEnvelope.settings.task_board;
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
  extraDetail?: Record<string, unknown>,
): void {
  window.dispatchEvent(
    new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
      detail: {
        namespace,
        status: 422,
        ...(terminalKeyboard ? { terminalKeyboard: true } : {}),
        ...(typeof detail === "string" ? { detail } : {}),
        ...extraDetail,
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
  extraDetail?: Record<string, unknown>,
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
  announceRejectedNamespace(namespace, detail, terminalKeyboard, extraDetail);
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
            const rejectedExtra =
              namespace === "prompt_snippets"
                ? {
                    scope: dirtyOwnerKey(),
                    rejectedIds: extractPromptSnippetMutationIds(syncValue, false),
                  }
                : undefined;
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
              announceRejectedNamespace(namespace, reason, terminalKeyboard, rejectedExtra);
            } else {
              discardRejectedNamespace(namespace, reason, terminalKeyboard, rejectedExtra);
              if (terminalKeyboard) void refreshUserPreferencesFromServer();
            }
            return;
          }
          if (!response?.ok) throw new Error("preference patch failed");
          const usage = namespace === "usage_context" && syncValue !== null;
          const promptSnippets = namespace === "prompt_snippets";
          const shallowMerge = isShallowMergeNamespace(namespace) && syncValue !== null;
          const body =
            mobile || usage || promptSnippets || shallowMerge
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
          const snippetRefreshOverlapped =
            promptSnippets && serverBeforePatch !== lastServerValues.get(namespace);
          const serverValue = mobile
            ? isEnvelope(body)
              ? (body.settings.mobile_assistant ?? null)
              : applyMobilePatch(lastServerValues.get(namespace), syncValue)
            : usage
              ? isEnvelope(body)
                ? (body.settings.usage_context ?? null)
                : mergeUsagePreferencePatch(serverBeforePatch, syncValue, true)
              : promptSnippets
                ? isEnvelope(body)
                  ? normalizedSyncValue("prompt_snippets", body.settings.prompt_snippets ?? null)
                  : applyPromptSnippetDelta(serverBeforePatch, syncValue)
                : shallowMerge
                  ? isEnvelope(body)
                    ? (body.settings[namespace] ?? null)
                    : mergeShallowDictPatch(serverBeforePatch, syncValue)
                  : syncValue;
          lastAcknowledged.set(namespace, serialized);
          const usageOverlapped = usage && serverBeforePatch !== lastServerValues.get(namespace);
          const shallowOverlapped =
            shallowMerge && serverBeforePatch !== lastServerValues.get(namespace);
          if (
            !refreshOverlapped &&
            !usageOverlapped &&
            !snippetRefreshOverlapped &&
            !shallowOverlapped
          ) {
            lastServerValues.set(namespace, serverValue);
          }
          let snippetAckDetail:
            { scope: string; acknowledgedIds: string[]; hasRemaining: boolean } | undefined;
          if (promptSnippets) {
            bumpPromptSnippetsWriteGeneration();
            const remaining =
              currentSerialized === serialized
                ? null
                : pendingPromptSnippetDelta(current, syncValue);
            const remainingIds = new Set(extractPromptSnippetMutationIds(remaining, true));
            snippetAckDetail = {
              scope: dirtyOwnerKey(),
              acknowledgedIds: extractPromptSnippetMutationIds(syncValue, true).filter(
                (id) => !remainingIds.has(id),
              ),
              hasRemaining: remaining !== null,
            };
            if (remaining === null) {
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
            if (snippetRefreshOverlapped) {
              void refreshUserPreferencesFromServer();
            } else {
              applyingServerPreferences = true;
              try {
                applyNamespace(
                  namespace,
                  remaining !== null
                    ? applyPromptSnippetDelta(serverValue, remaining)
                    : serverValue,
                );
              } finally {
                applyingServerPreferences = false;
              }
            }
          } else if (usage) {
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
              lastAcknowledged.set(namespace, serializedNamespaceValue(namespace, serverValue));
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
          } else if (shallowMerge) {
            const remaining =
              currentSerialized === serialized ? {} : shallowDictDifference(syncValue, current);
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
              lastAcknowledged.set(namespace, serializedNamespaceValue(namespace, serverValue));
            }
            if (shallowOverlapped) {
              void refreshUserPreferencesFromServer();
            } else {
              applyingServerPreferences = true;
              try {
                applyNamespace(
                  namespace,
                  deletePending
                    ? null
                    : pending
                      ? mergeShallowDictPatch(serverValue, remaining)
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
              detail: { namespace, ...snippetAckDetail },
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
  if (namespace === "task_board") {
    if (typeof window === "undefined" || applyingServerPreferences || !value) return;
    // A malformed cache is replaceable by a valid user edit.
    storeTaskBoardEdit(mergeTaskBoardQueue(pendingTaskBoardEdit(), makeTaskBoardEdit(value)));
    applyTaskBoardCache(applyTaskBoardEdit(safeParse(readTaskBoardCache()), value));
    scheduleTaskBoardPatch();
    return;
  }
  if (
    typeof window === "undefined" ||
    applyingServerPreferences ||
    !serverSupportsPreferences ||
    !preferenceConnectionIsCurrent() ||
    preferenceFetcher === null
  ) {
    return;
  }
  if (namespace === "session_collab") {
    queueCollabOperation(value);
    return;
  }
  const syncValue =
    namespace === "mobile_assistant"
      ? mergeMobilePatch(readDirtyValue(namespace).value, value)
      : namespace === "usage_context"
        ? mergeUsagePreferencePatch(readDirtyValue(namespace).value, value)
        : namespace === "prompt_snippets"
          ? mergePromptSnippetDelta(readDirtyValue(namespace).value, value)
          : isShallowMergeNamespace(namespace)
            ? mergeShallowDictPatch(readDirtyValue(namespace).value, value)
            : normalizedSyncValue(namespace, value);
  const serialized = serializedNamespaceValue(namespace, syncValue);
  for (const waiter of patchWaiters) {
    if (waiter.namespace === namespace && waiter.serialized !== serialized) {
      waiter.finish(new Error("A newer edit replaced this save. Please retry."));
    }
  }
  if (lastAcknowledged.get(namespace) === serialized && !readDirtyNamespaces().has(namespace))
    return;
  if (namespace === "prompt_snippets") bumpPromptSnippetsWriteGeneration();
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
  if (namespace === "session_collab") {
    return new Promise((resolve, reject) => {
      let operationId: string | undefined;
      const abort = () => finish(new Error("Save cancelled."));
      const timer = window.setTimeout(
        () => finish(new Error("Save wasn't confirmed. Check your connection and retry.")),
        30_000,
      );
      let done = false;
      const finish = (error?: Error) => {
        if (done) return;
        done = true;
        if (operationId) collabWaiters.delete(operationId);
        window.clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
        if (error) reject(error);
        else resolve();
      };
      signal?.addEventListener("abort", abort, { once: true });
      try {
        operationId = queueCollabOperation(value, finish);
      } catch (error) {
        finish(error instanceof Error ? error : new Error("Couldn't queue settings."));
      }
    });
  }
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
    if (namespace === "task_board") continue;
    const value = envelope.settings[namespace] ?? null;
    if (namespace === "session_collab" && value !== null) {
      const patch = shallowDictDifference(lastServerValues.get(namespace), value);
      delete patch.childPeerReach;
      delete patch.crossTreeInitiator;
      delete patch.sessionChoice;
      if (Object.keys(patch).length) queueUserPreferencePatch(namespace, patch);
    } else if (namespace === "usage_context" && value !== null) {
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
  if (collabTimer !== undefined) window.clearTimeout(collabTimer);
  collabTimer = undefined;
  collabInFlight = undefined;
  for (const finish of collabWaiters.values()) finish(new Error("Settings sync reset."));
  collabWaiters.clear();
  cancelTaskBoardPatch();
  taskBoardInFlight = undefined;
  taskBoardImportRejected = false;
  taskBoardAuthPaused = false;
  window.sessionStorage.removeItem(TASK_BOARD_TAB_SCOPE_KEY);
  window.sessionStorage.removeItem(TASK_BOARD_STORAGE_KEY);
  window.sessionStorage.removeItem(TASK_BOARD_EDIT_QUEUE_KEY);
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
  collabSaveVersion = 0;
  taskBoardSaveVersion = 0;
  promptSnippetsSaveVersion = 0;
  promptSnippetsScopeDeactivated = false;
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
