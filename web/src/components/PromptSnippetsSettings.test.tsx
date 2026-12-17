import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as UserPreferencesSyncModule from "@/lib/userPreferencesSync";

const { toastMock } = vi.hoisted(() => ({
  toastMock: Object.assign(vi.fn(), {
    error: vi.fn(),
    warning: vi.fn(),
  }),
}));

vi.mock("sonner", () => ({
  toast: toastMock,
}));

vi.mock("@/lib/userPreferencesSync", async (importOriginal) => {
  const actual = await importOriginal<typeof UserPreferencesSyncModule>();
  return {
    ...actual,
    queueUserPreferencePatch: vi.fn(),
  };
});

import { PromptSnippetsSettings } from "@/components/PromptSnippetsSettings";
import {
  PROMPT_SNIPPETS_NAMESPACE,
  createPromptSnippet,
  readPromptSnippetPreferences,
} from "@/lib/promptSnippetPreferences";
import {
  USER_PREFERENCES_PATCH_REJECTED_EVENT,
  deactivateUserPreferencesSync,
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";

function renderSettings() {
  return render(
    <MemoryRouter initialEntries={["/settings/general"]}>
      <PromptSnippetsSettings />
    </MemoryRouter>,
  );
}

describe("PromptSnippetsSettings", () => {
  beforeEach(() => {
    resetUserPreferencesSyncForTests();
    localStorage.clear();
    vi.clearAllMocks();
  });

  it("creates, edits, validates conflicting shortcuts, and deletes with Undo", () => {
    renderSettings();
    expect(screen.getByTestId("settings-prompt-snippets-empty")).toBeVisible();

    fireEvent.click(screen.getByTestId("settings-prompt-snippets-add"));
    fireEvent.change(screen.getByTestId("prompt-snippet-abbr-input"), {
      target: { value: "zhd" },
    });
    fireEvent.change(screen.getByTestId("prompt-snippet-title-input"), {
      target: { value: "Chinese summary" },
    });
    fireEvent.change(screen.getByTestId("prompt-snippet-content-input"), {
      target: { value: "请总结改动和风险。" },
    });

    // Reject Shift-only shortcut, then accept Alt+Shift+1.
    fireEvent.click(screen.getByTestId("prompt-snippet-shortcut-record"));
    fireEvent.keyDown(window, { code: "KeyJ", key: "J", shiftKey: true });
    expect(screen.getByTestId("prompt-snippet-form-error")).toHaveTextContent(
      "Include Ctrl, Alt, or Command",
    );

    fireEvent.click(screen.getByTestId("prompt-snippet-shortcut-record"));
    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(screen.queryByTestId("prompt-snippet-form-error")).toBeNull();

    fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));

    const saved = readPromptSnippetPreferences().snippets;
    expect(saved).toHaveLength(1);
    const id = saved[0]!.id;
    expect(screen.getByTestId(`settings-prompt-snippet-row-${id}`)).toHaveTextContent("zhd");
    expect(screen.getByTestId(`settings-prompt-snippet-row-${id}`)).toHaveTextContent(
      "Chinese summary",
    );

    // Edit the snippet.
    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-edit-${id}`));
    fireEvent.change(screen.getByTestId("prompt-snippet-title-input"), {
      target: { value: "中文汇报" },
    });
    fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));
    expect(screen.getByTestId(`settings-prompt-snippet-row-${id}`)).toHaveTextContent("中文汇报");

    // Delete triggers Undo toast, clicking Undo restores it.
    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-delete-${id}`));
    expect(readPromptSnippetPreferences().snippets).toHaveLength(0);
    expect(toastMock).toHaveBeenCalledTimes(1);
    const [, options] = toastMock.mock.calls[0] as [
      string,
      { action?: { label: string; onClick: () => void } },
    ];
    expect(options.action?.label).toBe("Undo");
    options.action!.onClick();
    expect(readPromptSnippetPreferences().snippets).toHaveLength(1);
  });

  it("rejects recording an app shortcut like Alt+Shift+P", () => {
    createPromptSnippet({ title: "Existing", content: "Body" });
    renderSettings();
    const id = readPromptSnippetPreferences().snippets[0]!.id;

    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-edit-${id}`));
    fireEvent.click(screen.getByTestId("prompt-snippet-shortcut-record"));
    fireEvent.keyDown(window, { code: "KeyP", key: "P", altKey: true, shiftKey: true });

    expect(screen.getByTestId("prompt-snippet-form-error")).toHaveTextContent(
      /Open saved prompts/i,
    );
  });

  it("preserves intervening snippets when undoing delete, and strips colliding shortcuts with a warning", () => {
    const createdA = createPromptSnippet({
      abbreviation: "aaa",
      title: "Snippet A",
      content: "Alpha body",
      shortcut: { code: "Digit2", modifiers: ["alt", "shift"] },
    });
    expect(createdA.ok).toBe(true);
    if (!createdA.ok) return;

    renderSettings();
    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-delete-${createdA.snippet.id}`));
    const [, firstDeleteOpts] = toastMock.mock.calls[0] as [
      string,
      { action?: { label: string; onClick: () => void } },
    ];

    // Create Snippet B without a shortcut first; Undo keeps both A and B.
    const createdB = createPromptSnippet({
      abbreviation: "bbb",
      title: "Snippet B",
      content: "Beta body",
    });
    expect(createdB.ok).toBe(true);
    if (!createdB.ok) return;

    act(() => {
      firstDeleteOpts.action!.onClick();
    });
    const afterUndoBoth = readPromptSnippetPreferences().snippets;
    expect(afterUndoBoth.map((item) => item.id)).toContain(createdA.snippet.id);
    expect(afterUndoBoth.map((item) => item.id)).toContain(createdB.snippet.id);

    // Delete A again, bind A's old shortcut to B, then Undo -> restores A without shortcut + warns.
    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-delete-${createdA.snippet.id}`));
    const [, secondDeleteOpts] = toastMock.mock.calls[1] as [
      string,
      { action?: { label: string; onClick: () => void } },
    ];

    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-edit-${createdB.snippet.id}`));
    fireEvent.click(screen.getByTestId("prompt-snippet-shortcut-record"));
    fireEvent.keyDown(window, { code: "Digit2", key: "@", altKey: true, shiftKey: true });
    fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));

    act(() => {
      secondDeleteOpts.action!.onClick();
    });
    const restoredA = readPromptSnippetPreferences().snippets.find(
      (item) => item.id === createdA.snippet.id,
    );
    expect(restoredA).toBeDefined();
    expect(restoredA?.shortcut).toBeUndefined();
    expect(toastMock.warning).toHaveBeenCalledWith(expect.stringContaining("Snippet A"));
  });

  it("resets edit form fields when switching directly from editing one snippet to another", () => {
    const first = createPromptSnippet({ title: "First title", content: "First body" });
    const second = createPromptSnippet({ title: "Second title", content: "Second body" });
    expect(first.ok && second.ok).toBe(true);
    if (!first.ok || !second.ok) return;

    renderSettings();
    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-edit-${first.snippet.id}`));
    fireEvent.change(screen.getByTestId("prompt-snippet-title-input"), {
      target: { value: "Dirty edit A" },
    });

    fireEvent.click(screen.getByTestId(`settings-prompt-snippet-edit-${second.snippet.id}`));
    expect(screen.getByTestId("prompt-snippet-title-input")).toHaveValue("Second title");
    expect(screen.getByTestId("prompt-snippet-content-input")).toHaveValue("Second body");

    fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));
    const saved = readPromptSnippetPreferences().snippets;
    expect(saved.find((item) => item.id === first.snippet.id)?.title).toBe("First title");
    expect(saved.find((item) => item.id === second.snippet.id)?.title).toBe("Second title");
  });

  it("surfaces server 422 rejection and reopens the create form with the rejected draft", () => {
    renderSettings();
    fireEvent.click(screen.getByTestId("settings-prompt-snippets-add"));
    fireEvent.change(screen.getByTestId("prompt-snippet-abbr-input"), {
      target: { value: "rej" },
    });
    fireEvent.change(screen.getByTestId("prompt-snippet-content-input"), {
      target: { value: "Draft rejected by server" },
    });
    fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));
    expect(screen.queryByTestId("settings-prompt-snippets-form")).toBeNull();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(USER_PREFERENCES_PATCH_REJECTED_EVENT, {
          detail: {
            namespace: PROMPT_SNIPPETS_NAMESPACE,
            status: 422,
            detail: "Prompt payload rejected by server.",
          },
        }),
      );
    });

    expect(toastMock.error).toHaveBeenCalledWith(
      "Prompt payload rejected by server.",
      expect.objectContaining({ id: "prompt-snippet-sync-rejection" }),
    );
    expect(screen.getByTestId("settings-prompt-snippets-form")).toBeVisible();
    expect(screen.getByTestId("prompt-snippet-abbr-input")).toHaveValue("rej");
    expect(screen.getByTestId("prompt-snippet-content-input")).toHaveValue(
      "Draft rejected by server",
    );
  });

  it("closes active editing forms immediately when account/server scope deactivates", async () => {
    await initializeUserPreferencesSync({ version: 1, settings: {} }, vi.fn(), "alice", "srv-a");
    renderSettings();
    fireEvent.click(screen.getByTestId("settings-prompt-snippets-add"));
    expect(screen.getByTestId("settings-prompt-snippets-form")).toBeVisible();

    act(() => {
      deactivateUserPreferencesSync();
    });
    expect(screen.queryByTestId("settings-prompt-snippets-form")).toBeNull();
  });
});
