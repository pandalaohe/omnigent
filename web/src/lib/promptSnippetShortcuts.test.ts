import { beforeEach, describe, expect, it } from "vitest";

import { writeShortcutPreference } from "@/lib/keyboardShortcutPreferences";
import { createPromptSnippet } from "@/lib/promptSnippetPreferences";
import {
  findMatchingPromptSnippet,
  findSnippetConflictsForAppShortcut,
  findSnippetShortcutConflicts,
  formatSnippetShortcutKeys,
  isValidSnippetShortcut,
} from "@/lib/promptSnippetShortcuts";

describe("promptSnippetShortcuts", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("requires Ctrl, Alt, or Command on snippet shortcuts", () => {
    expect(isValidSnippetShortcut({ code: "KeyA", modifiers: [] }).ok).toBe(false);
    expect(isValidSnippetShortcut({ code: "KeyA", modifiers: ["shift"] }).ok).toBe(false);
    expect(isValidSnippetShortcut({ code: "KeyA", modifiers: ["alt"] }).ok).toBe(true);
    expect(isValidSnippetShortcut({ code: "Digit1", modifiers: ["control", "shift"] }).ok).toBe(
      true,
    );
  });

  it("detects conflicts with saved snippets, customizable app shortcuts, and built-in registry chords", () => {
    const saved = createPromptSnippet({
      title: "Release checklist",
      content: "Verify tests and build.",
      shortcut: { code: "KeyU", modifiers: ["alt", "shift"] },
    });
    expect(saved.ok).toBe(true);
    if (!saved.ok) return;

    // Collides with another snippet unless excluding itself.
    expect(
      findSnippetShortcutConflicts(
        { code: "KeyU", modifiers: ["alt", "shift"] },
        { platform: "windows" },
      ),
    ).toEqual([
      expect.objectContaining({
        kind: "snippet",
        label: "Saved prompt: Release checklist",
      }),
    ]);
    expect(
      findSnippetShortcutConflicts(
        { code: "KeyU", modifiers: ["alt", "shift"] },
        { excludeSnippetId: saved.snippet.id, platform: "windows" },
      ),
    ).toEqual([]);

    // Collides with the default saved-prompts picker shortcut itself (Alt+Shift+P).
    expect(
      findSnippetShortcutConflicts(
        { code: "KeyP", modifiers: ["alt", "shift"] },
        { platform: "windows" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "openPromptSnippets",
      }),
    );

    // Collides with customizable openModelPicker (Ctrl+Shift+M).
    expect(
      findSnippetShortcutConflicts(
        { code: "KeyM", modifiers: ["control", "shift"] },
        { platform: "macos" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "openModelPicker",
      }),
    );

    // Collides with customizable toggleConversationsSidebar (Cmd+Alt+[ on macOS).
    expect(
      findSnippetShortcutConflicts(
        { code: "BracketLeft", modifiers: ["meta", "alt"] },
        { platform: "macos" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "toggleConversationsSidebar",
      }),
    );

    // Collides with promoted customizable fold shortcut (Ctrl+Shift+[ fold).
    expect(
      findSnippetShortcutConflicts(
        { code: "BracketLeft", modifiers: ["control", "shift"] },
        { platform: "macos" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "file.fold",
      }),
    );

    // Collides with read-only built-in composer undo chord (Cmd+Z on macOS).
    expect(
      findSnippetShortcutConflicts({ code: "KeyZ", modifiers: ["meta"] }, { platform: "macos" }),
    ).toContainEqual(
      expect.objectContaining({
        kind: "builtin",
        id: "composer-history",
      }),
    );
  });

  it("frees an app chord once that app shortcut is disabled or rebound, and supports reverse lookup", () => {
    writeShortcutPreference("openModelPicker", {
      common: [{ code: "KeyY", modifiers: ["control", "shift"] }],
    });
    expect(
      findSnippetShortcutConflicts(
        { code: "KeyM", modifiers: ["control", "shift"] },
        { platform: "windows" },
      ).some((c) => c.id === "openModelPicker"),
    ).toBe(false);

    const saved = createPromptSnippet({
      title: "Code review",
      content: "Review this PR",
      shortcut: { code: "KeyJ", modifiers: ["alt", "shift"] },
    });
    expect(saved.ok).toBe(true);
    const reverse = findSnippetConflictsForAppShortcut(
      "openPromptSnippets",
      [{ code: "KeyJ", modifiers: ["alt", "shift"] }],
      "macos",
    );
    expect(reverse.map((item) => item.title)).toEqual(["Code review"]);
  });

  it("matches runtime key events against snippet chords and formats keycaps", () => {
    const saved = createPromptSnippet({
      title: "Tests",
      content: "Run all tests",
      shortcut: { code: "Digit1", modifiers: ["alt", "shift"] },
    });
    expect(saved.ok).toBe(true);
    if (!saved.ok) return;

    const hit = findMatchingPromptSnippet(
      {
        code: "Digit1",
        key: "!",
        ctrlKey: false,
        metaKey: false,
        altKey: true,
        shiftKey: true,
      },
      [saved.snippet],
      "macos",
    );
    expect(hit?.id).toBe(saved.snippet.id);
    expect(formatSnippetShortcutKeys(saved.snippet.shortcut!, "windows")).toEqual([
      "Alt",
      "⇧",
      "1",
    ]);
  });

  it("detects conflicts against Digit* wildcards, desktop menuChords, Shift-reversed recentSessions, and composer Undo/Redo", () => {
    expect(
      findSnippetShortcutConflicts(
        { code: "Digit1", modifiers: ["control", "alt"] },
        { platform: "windows" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "pinnedSession",
      }),
    );

    expect(
      findSnippetShortcutConflicts({ code: "KeyT", modifiers: ["meta"] }, { platform: "macos" }),
    ).toContainEqual(
      expect.objectContaining({
        kind: "builtin",
        id: "browser.newTab",
      }),
    );

    expect(
      findSnippetShortcutConflicts(
        { code: "Tab", modifiers: ["control", "shift"] },
        { platform: "macos" },
      ),
    ).toContainEqual(
      expect.objectContaining({
        kind: "appAction",
        id: "recentSessions",
      }),
    );

    for (const [platform, chord] of [
      ["macos", { code: "KeyZ", modifiers: ["control"] }],
      ["macos", { code: "KeyZ", modifiers: ["meta"] }],
      ["macos", { code: "KeyZ", modifiers: ["meta", "shift"] }],
      ["windows", { code: "KeyY", modifiers: ["control"] }],
    ] as const) {
      expect(
        findSnippetShortcutConflicts(
          { code: chord.code, modifiers: [...chord.modifiers] },
          { platform },
        ),
      ).toContainEqual(
        expect.objectContaining({
          kind: "builtin",
          id: "composer-history",
        }),
      );
    }

    // Omitting platform validates across macOS, Windows, and Linux (catches Ctrl+Y Redo on Windows).
    expect(findSnippetShortcutConflicts({ code: "KeyY", modifiers: ["control"] })).toContainEqual(
      expect.objectContaining({
        kind: "builtin",
        id: "composer-history",
      }),
    );
  });
});
