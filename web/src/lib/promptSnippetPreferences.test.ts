import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as UserPreferencesSyncModule from "@/lib/userPreferencesSync";

vi.mock("@/lib/userPreferencesSync", async (importOriginal) => {
  const actual = await importOriginal<typeof UserPreferencesSyncModule>();
  return {
    ...actual,
    queueUserPreferencePatch: vi.fn(),
  };
});

import {
  MAX_CONTENT_LENGTH,
  MAX_SNIPPET_PAYLOAD_BYTES,
  PROMPT_SNIPPETS_CHANGED_EVENT,
  PROMPT_SNIPPETS_NAMESPACE,
  PROMPT_SNIPPETS_STORAGE_KEY,
  createPromptSnippet,
  deletePromptSnippet,
  normalizePromptSnippetPreferences,
  readPromptSnippetPreferences,
  restoreDeletedPromptSnippet,
  subscribePromptSnippetSyncRejection,
  type PromptSnippetSyncRejection,
  updatePromptSnippet,
  validatePromptSnippetDraft,
  writePromptSnippetPreferences,
} from "@/lib/promptSnippetPreferences";
import {
  deactivateUserPreferencesSync,
  getUserPreferencesScopeKey,
  initializeUserPreferencesSync,
  isPromptSnippetsScopeDeactivated,
  isUserPreferenceNamespaceDirty,
  queueUserPreferencePatch,
  resetUserPreferencesSyncForTests,
  USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT,
  USER_PREFERENCES_PATCH_REJECTED_EVENT,
} from "@/lib/userPreferencesSync";

describe("promptSnippetPreferences", () => {
  beforeEach(() => {
    resetUserPreferencesSyncForTests();
    localStorage.clear();
    vi.clearAllMocks();
  });

  it("creates, updates, deletes, and restores snippets while queueing preference sync", () => {
    const onChange = vi.fn();
    window.addEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onChange);

    const created = createPromptSnippet({
      abbreviation: " zhd ",
      title: "Review summary\nline",
      content: "Summarize the diff.",
      shortcut: { code: "KeyK", modifiers: ["alt", "shift"] },
    });
    expect(created.ok).toBe(true);
    if (!created.ok) return;
    expect(created.snippet.abbreviation).toBe("zhd");
    expect(created.snippet.title).toBe("Review summary line");
    expect(created.snippet.content).toBe("Summarize the diff.");
    expect(readPromptSnippetPreferences().snippets).toHaveLength(1);
    expect(queueUserPreferencePatch).toHaveBeenLastCalledWith(
      PROMPT_SNIPPETS_NAMESPACE,
      expect.objectContaining({
        version: 1,
        upserts: [expect.objectContaining({ id: created.snippet.id })],
        deletes: [],
      }),
    );

    const updated = updatePromptSnippet(created.snippet.id, {
      abbreviation: "zhd2",
      title: "Updated title",
      content: "  Keep leading indent",
      shortcut: null,
    });
    expect(updated.ok).toBe(true);
    expect(readPromptSnippetPreferences().snippets[0]?.content).toBe("  Keep leading indent");
    expect(readPromptSnippetPreferences().snippets[0]?.shortcut).toBeUndefined();
    expect(queueUserPreferencePatch).toHaveBeenLastCalledWith(PROMPT_SNIPPETS_NAMESPACE, {
      version: 1,
      upserts: [expect.objectContaining({ id: created.snippet.id, abbreviation: "zhd2" })],
      deletes: [],
    });

    const deleted = deletePromptSnippet(created.snippet.id);
    expect(deleted).not.toBeNull();
    expect(readPromptSnippetPreferences().snippets).toHaveLength(0);
    expect(queueUserPreferencePatch).toHaveBeenLastCalledWith(PROMPT_SNIPPETS_NAMESPACE, {
      version: 1,
      upserts: [],
      deletes: [created.snippet.id],
    });

    const restored = restoreDeletedPromptSnippet(deleted!.deleted, deleted!.index, deleted!.scope);
    expect(restored.ok).toBe(true);
    expect(readPromptSnippetPreferences().snippets).toHaveLength(1);
    expect(onChange).toHaveBeenCalledTimes(4);
    window.removeEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onChange);
  });

  it("supports scoped single-item delete undo with intervening additions and optional shortcut stripping", () => {
    const first = createPromptSnippet({
      abbreviation: "one",
      title: "First",
      content: "First body",
      shortcut: { code: "Digit3", modifiers: ["alt", "shift"] },
    });
    expect(first.ok).toBe(true);
    if (!first.ok) return;

    const removed = deletePromptSnippet(first.snippet.id);
    expect(removed).not.toBeNull();

    const second = createPromptSnippet({
      abbreviation: "two",
      title: "Second",
      content: "Second body",
    });
    expect(second.ok).toBe(true);
    if (!second.ok) return;

    expect(
      restoreDeletedPromptSnippet(removed!.deleted, removed!.index, "other-server:bob"),
    ).toMatchObject({ ok: false, field: "storage" });

    const restored = restoreDeletedPromptSnippet(removed!.deleted, removed!.index, removed!.scope, {
      stripShortcut: true,
    });
    expect(restored.ok).toBe(true);
    if (!restored.ok) return;
    expect(restored.shortcutCleared).toBe(true);
    expect(restored.snippet.shortcut).toBeUndefined();
    expect(readPromptSnippetPreferences().snippets.map((s) => s.id)).toEqual([
      first.snippet.id,
      second.snippet.id,
    ]);
  });

  it("validates blank prompt content, spaces in abbreviation, and missing modifiers", () => {
    expect(validatePromptSnippetDraft({ content: "   \n  " })).toEqual({
      ok: false,
      field: "content",
      error: "Prompt text cannot be empty.",
    });
    expect(validatePromptSnippetDraft({ abbreviation: "two words", content: "ok" })).toEqual({
      ok: false,
      field: "abbreviation",
      error: "Abbreviation cannot contain spaces.",
    });
    expect(
      validatePromptSnippetDraft({
        content: "ok",
        shortcut: { code: "KeyP", modifiers: ["shift"] },
      }),
    ).toEqual({
      ok: false,
      field: "shortcut",
      error: "Include Ctrl, Alt, or Command in a prompt shortcut.",
    });
  });

  it("rejects duplicate shortcuts across snippets", () => {
    const first = createPromptSnippet({
      title: "One",
      content: "First",
      shortcut: { code: "KeyJ", modifiers: ["alt", "shift"] },
    });
    expect(first.ok).toBe(true);
    const second = createPromptSnippet({
      title: "Two",
      content: "Second",
      shortcut: { code: "KeyJ", modifiers: ["shift", "alt"] },
    });
    expect(second).toMatchObject({ ok: false, field: "shortcut" });
  });

  it("enforces the sync payload byte ceiling cleanly", () => {
    const snippets = Array.from({ length: 18 }, (_, index) => ({
      id: `s-${index}`,
      content: "x".repeat(MAX_CONTENT_LENGTH - 50),
      updatedAt: index,
    }));
    const bytes = new TextEncoder().encode(JSON.stringify({ version: 1, snippets })).length;
    expect(bytes).toBeGreaterThan(MAX_SNIPPET_PAYLOAD_BYTES);
    expect(writePromptSnippetPreferences({ version: 1, snippets })).toMatchObject({
      ok: false,
      field: "storage",
    });
  });

  it("enforces case-insensitive abbreviation uniqueness on create/update/normalize/undo", () => {
    const first = createPromptSnippet({ abbreviation: "Test", title: "One", content: "Body 1" });
    expect(first.ok).toBe(true);
    if (!first.ok) return;

    expect(
      createPromptSnippet({ abbreviation: "test", title: "Two", content: "Body 2" }),
    ).toMatchObject({ ok: false, field: "abbreviation" });

    const second = createPromptSnippet({ abbreviation: "other", title: "Two", content: "Body 2" });
    expect(second.ok).toBe(true);
    if (!second.ok) return;

    expect(
      updatePromptSnippet(second.snippet.id, { abbreviation: "TEST", content: "Body 2" }),
    ).toMatchObject({ ok: false, field: "abbreviation" });

    expect(
      normalizePromptSnippetPreferences({
        version: 1,
        snippets: [
          { id: "a", abbreviation: "Same", content: "A", updatedAt: 1 },
          { id: "b", abbreviation: "same", content: "B", updatedAt: 2 },
        ],
      }).snippets,
    ).toEqual([
      { id: "a", abbreviation: "Same", content: "A", updatedAt: 1 },
      { id: "b", content: "B", updatedAt: 2 },
    ]);

    const removed = deletePromptSnippet(first.snippet.id);
    expect(removed).not.toBeNull();
    const renamed = updatePromptSnippet(second.snippet.id, {
      abbreviation: "test",
      content: "Body 2",
    });
    expect(renamed.ok).toBe(true);
    const restored = restoreDeletedPromptSnippet(removed!.deleted, removed!.index, removed!.scope);
    expect(restored.ok).toBe(true);
    if (!restored.ok) return;
    expect(restored.abbreviationCleared).toBe(true);
    expect(restored.snippet.abbreviation).toBeUndefined();
  });

  it("keeps newer draft B recovery intact when earlier draft A is acknowledged and isolates deactivated scope", async () => {
    const rejections: PromptSnippetSyncRejection[] = [];
    const unsubscribe = subscribePromptSnippetSyncRejection((r) => rejections.push(r));
    try {
      await initializeUserPreferencesSync({ version: 1, settings: {} }, vi.fn(), "alice", "srv-1");
      const scope = getUserPreferencesScopeKey();
      const draftA = createPromptSnippet({ abbreviation: "a", content: "Body A" });
      const draftB = createPromptSnippet({ abbreviation: "b", content: "Body B" });
      expect(draftA.ok && draftB.ok).toBe(true);
      if (!draftA.ok || !draftB.ok) return;

      window.dispatchEvent(
        new CustomEvent(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, {
          detail: {
            namespace: PROMPT_SNIPPETS_NAMESPACE,
            scope,
            acknowledgedIds: [draftA.snippet.id],
            hasRemaining: true,
          },
        }),
      );
      window.dispatchEvent(
        new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
          detail: {
            namespace: PROMPT_SNIPPETS_NAMESPACE,
            scope,
            rejectedIds: [draftB.snippet.id],
            status: 422,
            detail: "Draft B failed.",
          },
        }),
      );

      expect(rejections).toEqual([
        {
          message: "Draft B failed.",
          rejectedDraft: expect.objectContaining({ content: "Body B" }),
        },
      ]);

      deactivateUserPreferencesSync();
      expect(isPromptSnippetsScopeDeactivated()).toBe(true);
      expect(getUserPreferencesScopeKey()).toBe("__deactivated__");
      expect(readPromptSnippetPreferences().snippets).toEqual([]);
      expect(createPromptSnippet({ content: "Should block" })).toMatchObject({
        ok: false,
        field: "storage",
      });
      expect(isUserPreferenceNamespaceDirty("prompt_snippets")).toBe(false);
    } finally {
      unsubscribe();
    }
  });

  it("normalizes corrupted JSON and drops invalid entries safely", () => {
    localStorage.setItem(PROMPT_SNIPPETS_STORAGE_KEY, "{not json");
    expect(readPromptSnippetPreferences()).toEqual({ version: 1, snippets: [] });

    expect(
      normalizePromptSnippetPreferences({
        version: 99,
        snippets: [
          { id: "ok", content: "Valid", shortcut: { code: "KeyP", modifiers: [] }, updatedAt: 5 },
          { id: "ok", content: "Duplicate id", updatedAt: 6 },
          { id: "", content: "Missing id", updatedAt: 6 },
          { id: "blank", content: "   ", updatedAt: 6 },
        ],
      }),
    ).toEqual({
      version: 1,
      snippets: [{ id: "ok", content: "Valid", updatedAt: 5 }],
    });
  });
});
