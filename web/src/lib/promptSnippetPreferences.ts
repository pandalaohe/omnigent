import { useSyncExternalStore } from "react";

import {
  currentShortcutPlatform,
  normalizeShortcutChord,
  shortcutChordIdentity,
  type ShortcutChord,
} from "@/lib/keyboardShortcutPreferences";
import {
  USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT,
  USER_PREFERENCES_PATCH_REJECTED_EVENT,
  getPromptSnippetsStorageKey,
  getUserPreferencesScopeKey,
  isPromptSnippetsScopeDeactivated,
  queueUserPreferencePatch,
} from "@/lib/userPreferencesSync";

export const PROMPT_SNIPPETS_NAMESPACE = "prompt_snippets" as const;
export const PROMPT_SNIPPETS_STORAGE_KEY = "omnigent:prompt-snippets";
export const PROMPT_SNIPPETS_CHANGED_EVENT = "omnigent:prompt-snippets-changed";
export const PROMPT_SNIPPET_VERSION = 1 as const;

export const MAX_PROMPT_SNIPPETS = 200;
export const MAX_ABBREVIATION_LENGTH = 32;
export const MAX_TITLE_LENGTH = 80;
export const MAX_CONTENT_LENGTH = 8000;
export const MAX_SNIPPET_PAYLOAD_BYTES = 128 * 1024;

export interface PromptSnippet {
  id: string;
  abbreviation?: string;
  title?: string;
  content: string;
  shortcut?: ShortcutChord | null;
  updatedAt: number;
}

export interface PromptSnippetPreferences {
  version: 1;
  snippets: PromptSnippet[];
}

export interface PromptSnippetDraft {
  abbreviation?: string | undefined;
  title?: string | undefined;
  content: string;
  shortcut?: ShortcutChord | null | undefined;
}

export type PromptSnippetField = "abbreviation" | "title" | "content" | "shortcut" | "storage";

export type PromptSnippetWriteResult<T> =
  | ({ ok: true } & T)
  | {
      ok: false;
      field: PromptSnippetField;
      error: string;
    };

const EMPTY_PREFERENCES: PromptSnippetPreferences = {
  version: PROMPT_SNIPPET_VERSION,
  snippets: [],
};

let cachedStorageKey: string | undefined;
let cachedRaw: string | null | undefined;
let cachedPreferences: PromptSnippetPreferences = EMPTY_PREFERENCES;

export interface PromptSnippetSyncRejection {
  message: string;
  rejectedDraft: PromptSnippetDraft | null;
}

interface PendingSubmittedDraft {
  scope: string;
  id: string;
  draft: PromptSnippetDraft;
}

const pendingSubmittedDrafts: PendingSubmittedDraft[] = [];
const syncRejectionListeners = new Set<(rejection: PromptSnippetSyncRejection) => void>();
let rejectionListenersInstalled = false;

function recordSubmittedSnippetDraft(scope: string, id: string, draft: PromptSnippetDraft): void {
  for (let i = pendingSubmittedDrafts.length - 1; i >= 0; i -= 1) {
    const entry = pendingSubmittedDrafts[i]!;
    if (entry.scope === scope && entry.id === id) {
      pendingSubmittedDrafts.splice(i, 1);
    }
  }
  pendingSubmittedDrafts.push({ scope, id, draft });
}

function ensureRejectionListeners(): void {
  if (typeof window === "undefined" || rejectionListenersInstalled) return;
  rejectionListenersInstalled = true;
  window.addEventListener(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, (event) => {
    const detail = (
      event as CustomEvent<{
        namespace?: string;
        scope?: string;
        acknowledgedIds?: string[];
        hasRemaining?: boolean;
      }>
    ).detail;
    if (detail?.namespace !== PROMPT_SNIPPETS_NAMESPACE) return;
    const eventScope = detail.scope ?? getUserPreferencesScopeKey();
    if (Array.isArray(detail.acknowledgedIds)) {
      const ackSet = new Set(detail.acknowledgedIds);
      for (let i = pendingSubmittedDrafts.length - 1; i >= 0; i -= 1) {
        const entry = pendingSubmittedDrafts[i]!;
        if (entry.scope === eventScope && ackSet.has(entry.id)) {
          pendingSubmittedDrafts.splice(i, 1);
        }
      }
    } else if (!detail.hasRemaining) {
      for (let i = pendingSubmittedDrafts.length - 1; i >= 0; i -= 1) {
        if (pendingSubmittedDrafts[i]!.scope === eventScope) {
          pendingSubmittedDrafts.splice(i, 1);
        }
      }
    }
  });
  window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, (event) => {
    const detail = (
      event as CustomEvent<{
        namespace?: string;
        status?: number;
        detail?: unknown;
        scope?: string;
        rejectedIds?: string[];
      }>
    ).detail;
    if (detail?.namespace !== PROMPT_SNIPPETS_NAMESPACE) return;
    const scope = detail.scope ?? getUserPreferencesScopeKey();
    const rejectedSet = Array.isArray(detail.rejectedIds) ? new Set(detail.rejectedIds) : null;
    let rejectedDraft: PromptSnippetDraft | null = null;
    for (let i = pendingSubmittedDrafts.length - 1; i >= 0; i -= 1) {
      const entry = pendingSubmittedDrafts[i]!;
      if (entry.scope !== scope) continue;
      if (rejectedSet && !rejectedSet.has(entry.id)) continue;
      if (!rejectedDraft) rejectedDraft = entry.draft;
      pendingSubmittedDrafts.splice(i, 1);
    }
    const reason =
      typeof detail.detail === "string" && detail.detail.trim()
        ? detail.detail.trim()
        : "The server rejected this saved prompt change.";
    for (const listener of syncRejectionListeners) {
      listener({ message: reason, rejectedDraft });
    }
  });
}

export function subscribePromptSnippetSyncRejection(
  listener: (rejection: PromptSnippetSyncRejection) => void,
): () => void {
  ensureRejectionListeners();
  syncRejectionListeners.add(listener);
  return () => {
    syncRejectionListeners.delete(listener);
  };
}

function utf8ByteLength(text: string): number {
  if (typeof TextEncoder !== "undefined") {
    return new TextEncoder().encode(text).length;
  }
  return text.length * 3;
}

function generateSnippetId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `snp_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

export function hasRequiredSnippetModifier(chord: ShortcutChord): boolean {
  return chord.modifiers.some(
    (modifier) =>
      modifier === "primary" || modifier === "control" || modifier === "meta" || modifier === "alt",
  );
}

export function normalizeSnippetAbbreviation(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.replace(/[\r\n]+/g, "").trim();
  if (!normalized || normalized.length > MAX_ABBREVIATION_LENGTH || /\s/.test(normalized)) {
    return undefined;
  }
  return normalized;
}

export function normalizeSnippetTitle(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.replace(/[\r\n]+/g, " ").trim();
  if (!normalized) return undefined;
  return normalized.slice(0, MAX_TITLE_LENGTH);
}

function normalizeSnippetRecord(raw: unknown): PromptSnippet | null {
  if (!raw || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const id = typeof record.id === "string" ? record.id.trim() : "";
  if (!id || id.length > 64) return null;
  if (typeof record.content !== "string") return null;
  if (record.content.trim().length === 0 || record.content.length > MAX_CONTENT_LENGTH) {
    return null;
  }

  const abbreviation = normalizeSnippetAbbreviation(record.abbreviation);
  const title = normalizeSnippetTitle(record.title);
  const rawShortcut = record.shortcut != null ? normalizeShortcutChord(record.shortcut) : null;
  const shortcut = rawShortcut && hasRequiredSnippetModifier(rawShortcut) ? rawShortcut : undefined;
  const updatedAt =
    typeof record.updatedAt === "number" &&
    Number.isFinite(record.updatedAt) &&
    record.updatedAt >= 0
      ? Math.floor(record.updatedAt)
      : 0;

  return {
    id,
    content: record.content,
    updatedAt,
    ...(abbreviation !== undefined ? { abbreviation } : {}),
    ...(title !== undefined ? { title } : {}),
    ...(shortcut !== undefined ? { shortcut } : {}),
  };
}

export function normalizePromptSnippetPreferences(raw: unknown): PromptSnippetPreferences {
  if (!raw || typeof raw !== "object") return EMPTY_PREFERENCES;
  const record = raw as Record<string, unknown>;
  if (!Array.isArray(record.snippets)) return EMPTY_PREFERENCES;
  const seen = new Set<string>();
  const seenAbbrs = new Set<string>();
  const snippets: PromptSnippet[] = [];
  for (const item of record.snippets) {
    const normalized = normalizeSnippetRecord(item);
    if (!normalized || seen.has(normalized.id)) continue;
    seen.add(normalized.id);
    if (normalized.abbreviation) {
      const foldedAbbr = normalized.abbreviation.toLowerCase();
      if (seenAbbrs.has(foldedAbbr)) {
        const { abbreviation: _droppedAbbr, ...withoutAbbr } = normalized;
        snippets.push(withoutAbbr);
      } else {
        seenAbbrs.add(foldedAbbr);
        snippets.push(normalized);
      }
    } else {
      snippets.push(normalized);
    }
    if (snippets.length >= MAX_PROMPT_SNIPPETS) break;
  }
  if (snippets.length === 0) return EMPTY_PREFERENCES;
  return {
    version: PROMPT_SNIPPET_VERSION,
    snippets,
  };
}

export function validatePromptSnippetDraft(draft: PromptSnippetDraft):
  | {
      ok: true;
      abbreviation?: string;
      title?: string;
      content: string;
      shortcut?: ShortcutChord;
    }
  | {
      ok: false;
      field: PromptSnippetField;
      error: string;
    } {
  if (typeof draft.content !== "string" || draft.content.trim().length === 0) {
    return { ok: false, field: "content", error: "Prompt text cannot be empty." };
  }
  if (draft.content.length > MAX_CONTENT_LENGTH) {
    return {
      ok: false,
      field: "content",
      error: `Prompt text must be ${MAX_CONTENT_LENGTH.toLocaleString()} characters or fewer.`,
    };
  }

  let abbreviation: string | undefined;
  if (typeof draft.abbreviation === "string") {
    const cleaned = draft.abbreviation.replace(/[\r\n]+/g, "").trim();
    if (/\s/.test(cleaned)) {
      return { ok: false, field: "abbreviation", error: "Abbreviation cannot contain spaces." };
    }
    if (cleaned.length > MAX_ABBREVIATION_LENGTH) {
      return {
        ok: false,
        field: "abbreviation",
        error: `Abbreviation must be ${MAX_ABBREVIATION_LENGTH} characters or fewer.`,
      };
    }
    if (cleaned.length > 0) {
      abbreviation = cleaned;
    }
  }

  let title: string | undefined;
  if (typeof draft.title === "string") {
    const cleaned = draft.title.replace(/[\r\n]+/g, " ").trim();
    if (cleaned.length > MAX_TITLE_LENGTH) {
      return {
        ok: false,
        field: "title",
        error: `Title must be ${MAX_TITLE_LENGTH} characters or fewer.`,
      };
    }
    if (cleaned.length > 0) {
      title = cleaned;
    }
  }

  let shortcut: ShortcutChord | undefined;
  if (draft.shortcut != null) {
    const normalizedChord = normalizeShortcutChord(draft.shortcut);
    if (!normalizedChord || !hasRequiredSnippetModifier(normalizedChord)) {
      return {
        ok: false,
        field: "shortcut",
        error: "Include Ctrl, Alt, or Command in a prompt shortcut.",
      };
    }
    shortcut = normalizedChord;
  }

  return {
    ok: true,
    content: draft.content,
    ...(abbreviation !== undefined ? { abbreviation } : {}),
    ...(title !== undefined ? { title } : {}),
    ...(shortcut !== undefined ? { shortcut } : {}),
  };
}

export function readPromptSnippetPreferences(): PromptSnippetPreferences {
  if (typeof window === "undefined" || isPromptSnippetsScopeDeactivated()) return EMPTY_PREFERENCES;
  const storageKey = getPromptSnippetsStorageKey();
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (storageKey === cachedStorageKey && raw === cachedRaw) return cachedPreferences;
    if (!raw) {
      cachedStorageKey = storageKey;
      cachedRaw = raw;
      cachedPreferences = EMPTY_PREFERENCES;
      return cachedPreferences;
    }
    const parsed = JSON.parse(raw) as unknown;
    const normalized = normalizePromptSnippetPreferences(parsed);
    cachedStorageKey = storageKey;
    cachedRaw = raw;
    cachedPreferences = normalized;
    return cachedPreferences;
  } catch {
    cachedStorageKey = storageKey;
    cachedRaw = undefined;
    cachedPreferences = EMPTY_PREFERENCES;
    return cachedPreferences;
  }
}

export function writePromptSnippetPreferences(
  next: PromptSnippetPreferences,
  patchValue?: unknown,
): PromptSnippetWriteResult<{ preferences: PromptSnippetPreferences }> {
  if (isPromptSnippetsScopeDeactivated()) {
    return {
      ok: false,
      field: "storage",
      error: "Session is switching accounts or servers. Try again in a moment.",
    };
  }
  const normalized = normalizePromptSnippetPreferences(next);
  if (next.snippets.length > MAX_PROMPT_SNIPPETS) {
    return {
      ok: false,
      field: "storage",
      error: `You can store at most ${MAX_PROMPT_SNIPPETS} saved prompts.`,
    };
  }
  const serialized = JSON.stringify(normalized);
  if (utf8ByteLength(serialized) > MAX_SNIPPET_PAYLOAD_BYTES) {
    return {
      ok: false,
      field: "storage",
      error: "Saved prompts exceed the sync storage limit. Shorten or remove a prompt first.",
    };
  }
  const storageKey = getPromptSnippetsStorageKey();
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(storageKey, serialized);
      cachedStorageKey = storageKey;
      cachedRaw = serialized;
      cachedPreferences = normalized;
    } catch {
      return {
        ok: false,
        field: "storage",
        error: "Could not write saved prompts to local storage.",
      };
    }
    window.dispatchEvent(new Event(PROMPT_SNIPPETS_CHANGED_EVENT));
  } else {
    cachedStorageKey = storageKey;
    cachedRaw = serialized;
    cachedPreferences = normalized;
  }
  queueUserPreferencePatch(PROMPT_SNIPPETS_NAMESPACE, patchValue ?? normalized);
  return { ok: true, preferences: normalized };
}

function findDuplicateSnippetShortcut(
  snippets: readonly PromptSnippet[],
  shortcut: ShortcutChord,
  excludeId?: string,
): PromptSnippet | undefined {
  const platform = currentShortcutPlatform();
  const targetIdentity = shortcutChordIdentity(shortcut, platform);
  return snippets.find(
    (item) =>
      item.id !== excludeId &&
      item.shortcut != null &&
      shortcutChordIdentity(item.shortcut, platform) === targetIdentity,
  );
}

function findDuplicateSnippetAbbreviation(
  snippets: readonly PromptSnippet[],
  abbreviation: string,
  excludeId?: string,
): PromptSnippet | undefined {
  const target = abbreviation.toLowerCase();
  return snippets.find(
    (item) => item.id !== excludeId && item.abbreviation?.toLowerCase() === target,
  );
}

export function createPromptSnippet(
  draft: PromptSnippetDraft,
): PromptSnippetWriteResult<{ snippet: PromptSnippet }> {
  if (isPromptSnippetsScopeDeactivated()) {
    return {
      ok: false,
      field: "storage",
      error: "Session is switching accounts or servers. Try again in a moment.",
    };
  }
  const validated = validatePromptSnippetDraft(draft);
  if (!validated.ok) return validated;

  const current = readPromptSnippetPreferences();
  if (current.snippets.length >= MAX_PROMPT_SNIPPETS) {
    return {
      ok: false,
      field: "storage",
      error: `You can store at most ${MAX_PROMPT_SNIPPETS} saved prompts.`,
    };
  }
  if (validated.abbreviation) {
    const dupAbbr = findDuplicateSnippetAbbreviation(current.snippets, validated.abbreviation);
    if (dupAbbr) {
      return {
        ok: false,
        field: "abbreviation",
        error: `Abbreviation "${validated.abbreviation}" is already used by Saved prompt: ${dupAbbr.title ?? dupAbbr.abbreviation ?? "Untitled"}.`,
      };
    }
  }
  if (validated.shortcut) {
    const duplicate = findDuplicateSnippetShortcut(current.snippets, validated.shortcut);
    if (duplicate) {
      return {
        ok: false,
        field: "shortcut",
        error: `That shortcut is already used by Saved prompt: ${duplicate.title ?? duplicate.abbreviation ?? "Untitled"}.`,
      };
    }
  }

  const snippet: PromptSnippet = {
    id: generateSnippetId(),
    content: validated.content,
    updatedAt: Date.now(),
    ...(validated.abbreviation !== undefined ? { abbreviation: validated.abbreviation } : {}),
    ...(validated.title !== undefined ? { title: validated.title } : {}),
    ...(validated.shortcut !== undefined ? { shortcut: validated.shortcut } : {}),
  };

  recordSubmittedSnippetDraft(getUserPreferencesScopeKey(), snippet.id, {
    abbreviation: validated.abbreviation,
    title: validated.title,
    content: validated.content,
    shortcut: validated.shortcut ?? null,
  });
  const result = writePromptSnippetPreferences(
    {
      version: PROMPT_SNIPPET_VERSION,
      snippets: [snippet, ...current.snippets],
    },
    { version: PROMPT_SNIPPET_VERSION, upserts: [snippet], deletes: [] },
  );
  if (!result.ok) return result;
  return { ok: true, snippet };
}

export function updatePromptSnippet(
  id: string,
  draft: PromptSnippetDraft,
): PromptSnippetWriteResult<{ snippet: PromptSnippet }> {
  if (isPromptSnippetsScopeDeactivated()) {
    return {
      ok: false,
      field: "storage",
      error: "Session is switching accounts or servers. Try again in a moment.",
    };
  }
  const validated = validatePromptSnippetDraft(draft);
  if (!validated.ok) return validated;

  const current = readPromptSnippetPreferences();
  const index = current.snippets.findIndex((item) => item.id === id);
  if (index === -1) {
    return { ok: false, field: "storage", error: "Saved prompt no longer exists." };
  }
  if (validated.abbreviation) {
    const dupAbbr = findDuplicateSnippetAbbreviation(current.snippets, validated.abbreviation, id);
    if (dupAbbr) {
      return {
        ok: false,
        field: "abbreviation",
        error: `Abbreviation "${validated.abbreviation}" is already used by Saved prompt: ${dupAbbr.title ?? dupAbbr.abbreviation ?? "Untitled"}.`,
      };
    }
  }
  if (validated.shortcut) {
    const duplicate = findDuplicateSnippetShortcut(current.snippets, validated.shortcut, id);
    if (duplicate) {
      return {
        ok: false,
        field: "shortcut",
        error: `That shortcut is already used by Saved prompt: ${duplicate.title ?? duplicate.abbreviation ?? "Untitled"}.`,
      };
    }
  }

  const updated: PromptSnippet = {
    id,
    content: validated.content,
    updatedAt: Date.now(),
    ...(validated.abbreviation !== undefined ? { abbreviation: validated.abbreviation } : {}),
    ...(validated.title !== undefined ? { title: validated.title } : {}),
    ...(validated.shortcut !== undefined ? { shortcut: validated.shortcut } : {}),
  };
  const nextSnippets = current.snippets.map((item, i) => (i === index ? updated : item));
  recordSubmittedSnippetDraft(getUserPreferencesScopeKey(), updated.id, {
    abbreviation: validated.abbreviation,
    title: validated.title,
    content: validated.content,
    shortcut: validated.shortcut ?? null,
  });
  const result = writePromptSnippetPreferences(
    {
      version: PROMPT_SNIPPET_VERSION,
      snippets: nextSnippets,
    },
    { version: PROMPT_SNIPPET_VERSION, upserts: [updated], deletes: [] },
  );
  if (!result.ok) return result;
  return { ok: true, snippet: updated };
}

export function deletePromptSnippet(
  id: string,
): { deleted: PromptSnippet; index: number; scope: string } | null {
  if (isPromptSnippetsScopeDeactivated()) return null;
  const current = readPromptSnippetPreferences();
  const index = current.snippets.findIndex((item) => item.id === id);
  if (index === -1) return null;
  const deleted = current.snippets[index]!;
  const nextSnippets = current.snippets.filter((item) => item.id !== id);
  const scope = getUserPreferencesScopeKey();
  const result = writePromptSnippetPreferences(
    {
      version: PROMPT_SNIPPET_VERSION,
      snippets: nextSnippets,
    },
    { version: PROMPT_SNIPPET_VERSION, upserts: [], deletes: [id] },
  );
  if (!result.ok) return null;
  return { deleted, index, scope };
}

export function restoreDeletedPromptSnippet(
  deleted: PromptSnippet,
  originalIndex: number,
  expectedScope?: string,
  options: { stripShortcut?: boolean } = {},
): PromptSnippetWriteResult<{
  snippet: PromptSnippet;
  shortcutCleared: boolean;
  abbreviationCleared: boolean;
}> {
  if (isPromptSnippetsScopeDeactivated()) {
    return {
      ok: false,
      field: "storage",
      error: "Session is switching accounts or servers. Try again in a moment.",
    };
  }
  const currentScope = getUserPreferencesScopeKey();
  if (expectedScope && currentScope !== expectedScope) {
    return {
      ok: false,
      field: "storage",
      error: "Cannot undo delete after switching accounts or servers.",
    };
  }
  const current = readPromptSnippetPreferences();
  if (current.snippets.some((item) => item.id === deleted.id)) {
    return {
      ok: false,
      field: "storage",
      error: "Saved prompt already exists.",
    };
  }
  if (current.snippets.length >= MAX_PROMPT_SNIPPETS) {
    return {
      ok: false,
      field: "storage",
      error: `You can store at most ${MAX_PROMPT_SNIPPETS} saved prompts.`,
    };
  }
  let shortcutCleared = false;
  let restoredShortcut = deleted.shortcut ?? undefined;
  if (restoredShortcut) {
    const duplicate = findDuplicateSnippetShortcut(current.snippets, restoredShortcut, deleted.id);
    if (duplicate || options.stripShortcut) {
      restoredShortcut = undefined;
      shortcutCleared = true;
    }
  }
  let abbreviationCleared = false;
  let restoredAbbreviation = deleted.abbreviation ?? undefined;
  if (restoredAbbreviation) {
    const dupAbbr = findDuplicateSnippetAbbreviation(
      current.snippets,
      restoredAbbreviation,
      deleted.id,
    );
    if (dupAbbr) {
      restoredAbbreviation = undefined;
      abbreviationCleared = true;
    }
  }
  const { shortcut: _droppedShortcut, abbreviation: _droppedAbbr, ...rest } = deleted;
  const restored: PromptSnippet = {
    ...rest,
    updatedAt: Date.now(),
    ...(restoredAbbreviation !== undefined ? { abbreviation: restoredAbbreviation } : {}),
    ...(restoredShortcut !== undefined ? { shortcut: restoredShortcut } : {}),
  };
  const insertAt = Math.min(Math.max(0, originalIndex), current.snippets.length);
  const nextSnippets = [
    ...current.snippets.slice(0, insertAt),
    restored,
    ...current.snippets.slice(insertAt),
  ];
  recordSubmittedSnippetDraft(currentScope, restored.id, {
    abbreviation: restored.abbreviation,
    title: restored.title,
    content: restored.content,
    shortcut: restored.shortcut ?? null,
  });
  const result = writePromptSnippetPreferences(
    {
      version: PROMPT_SNIPPET_VERSION,
      snippets: nextSnippets,
    },
    { version: PROMPT_SNIPPET_VERSION, upserts: [restored], deletes: [] },
  );
  if (!result.ok) return result;
  return { ok: true, snippet: restored, shortcutCleared, abbreviationCleared };
}

function subscribePromptSnippets(listener: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  const onChange = () => listener();
  const onStorage = (event: StorageEvent) => {
    if (event.key === null || event.key === getPromptSnippetsStorageKey()) {
      listener();
    }
  };
  window.addEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onChange);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onChange);
    window.removeEventListener("storage", onStorage);
  };
}

export function usePromptSnippetPreferences(): PromptSnippetPreferences {
  return useSyncExternalStore(
    subscribePromptSnippets,
    readPromptSnippetPreferences,
    () => EMPTY_PREFERENCES,
  );
}

export function usePromptSnippets(): readonly PromptSnippet[] {
  return usePromptSnippetPreferences().snippets;
}
