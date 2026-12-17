import { PencilIcon, PlusIcon, Trash2Icon } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { CompactShortcutKeys, useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
import { SettingRow } from "@/components/SettingsFields";
import { PromptSnippetForm } from "@/components/composer/PromptSnippetForm";
import { Button } from "@/components/ui/button";
import { snippetDisplayTitle, snippetPreviewBody } from "@/lib/promptSnippetMatch";
import {
  PROMPT_SNIPPETS_CHANGED_EVENT,
  deletePromptSnippet,
  restoreDeletedPromptSnippet,
  subscribePromptSnippetSyncRejection,
  usePromptSnippets,
  type PromptSnippet,
  type PromptSnippetDraft,
} from "@/lib/promptSnippetPreferences";
import {
  findSnippetShortcutConflicts,
  formatSnippetShortcutKeys,
} from "@/lib/promptSnippetShortcuts";
import {
  getUserPreferencesScopeKey,
  isPromptSnippetsScopeDeactivated,
} from "@/lib/userPreferencesSync";
import { PROMPT_SNIPPETS_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";

type EditingState =
  | { kind: "create"; draft?: PromptSnippetDraft; formKey?: string }
  | { kind: "edit"; snippet: PromptSnippet }
  | null;

export function PromptSnippetsSettings() {
  const snippets = usePromptSnippets();
  useKeyboardShortcutsVersion();
  const [editing, setEditing] = useState<EditingState>(null);
  const editingRef = useRef(editing);
  editingRef.current = editing;

  useEffect(
    () =>
      subscribePromptSnippetSyncRejection((rejection) => {
        if (rejection.rejectedDraft && editingRef.current === null) {
          setEditing({
            kind: "create",
            draft: rejection.rejectedDraft,
            formKey: `retry-${Date.now()}`,
          });
        }
        toast.error(rejection.message, {
          id: "prompt-snippet-sync-rejection",
          ...(rejection.rejectedDraft
            ? {
                action: {
                  label: "Edit draft",
                  onClick: () =>
                    setEditing({
                      kind: "create",
                      draft: rejection.rejectedDraft!,
                      formKey: `retry-${Date.now()}`,
                    }),
                },
              }
            : {}),
        });
      }),
    [],
  );

  useEffect(() => {
    let lastScope = getUserPreferencesScopeKey();
    const onSnippetsChanged = () => {
      const nextScope = getUserPreferencesScopeKey();
      if (isPromptSnippetsScopeDeactivated() || nextScope !== lastScope) {
        lastScope = nextScope;
        setEditing(null);
      }
    };
    window.addEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onSnippetsChanged);
    return () => window.removeEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onSnippetsChanged);
  }, []);

  const handleDelete = (snippet: PromptSnippet) => {
    const label = snippetDisplayTitle(snippet);
    const removed = deletePromptSnippet(snippet.id);
    if (!removed) {
      toast.error(`Couldn't delete saved prompt "${label}".`);
      return;
    }
    if (editing?.kind === "edit" && editing.snippet.id === snippet.id) {
      setEditing(null);
    }
    toast(`Deleted saved prompt "${label}"`, {
      duration: 10_000,
      action: {
        label: "Undo",
        onClick: () => {
          const stripShortcut =
            removed.deleted.shortcut != null &&
            findSnippetShortcutConflicts(removed.deleted.shortcut, {
              excludeSnippetId: removed.deleted.id,
            }).length > 0;
          const restored = restoreDeletedPromptSnippet(
            removed.deleted,
            removed.index,
            removed.scope,
            { stripShortcut },
          );
          if (!restored.ok) {
            toast.error(restored.error);
          } else if (restored.shortcutCleared && restored.abbreviationCleared) {
            toast.warning(
              `Restored "${label}" without its abbreviation and shortcut because both are now in use.`,
            );
          } else if (restored.shortcutCleared) {
            toast.warning(
              `Restored "${label}" without its shortcut because that chord is now in use.`,
            );
          } else if (restored.abbreviationCleared) {
            toast.warning(
              `Restored "${label}" without its abbreviation because that abbreviation is now in use.`,
            );
          }
        },
      },
    });
  };

  return (
    <SettingsItem entry={PROMPT_SNIPPETS_ENTRY} className="space-y-3">
      <SettingRow
        label="Saved prompts"
        note="Reusable prompts inserted with the saved-prompts shortcut or composer button. Give any prompt an abbreviation or direct shortcut."
      >
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={editing !== null}
          onClick={() => setEditing({ kind: "create" })}
          data-testid="settings-prompt-snippets-add"
          {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "add")}
        >
          <PlusIcon className="mr-1.5 size-3.5" aria-hidden />
          New prompt
        </Button>
      </SettingRow>

      {editing !== null && (
        <div
          className="max-w-2xl rounded-lg border border-border bg-muted/20 p-3"
          data-testid="settings-prompt-snippets-form"
        >
          <PromptSnippetForm
            key={
              editing.kind === "edit" ? `edit:${editing.snippet.id}` : (editing.formKey ?? "create")
            }
            initialSnippet={editing.kind === "edit" ? editing.snippet : null}
            initialDraft={editing.kind === "create" ? (editing.draft ?? null) : null}
            onSaved={() => setEditing(null)}
            onCancel={() => setEditing(null)}
          />
        </div>
      )}

      <SettingsDataRegion
        entry={PROMPT_SNIPPETS_ENTRY}
        region="items"
        className="max-w-2xl space-y-2"
        data-testid="settings-prompt-snippets-list"
      >
        {snippets.length === 0 ? (
          <p className="text-sm text-muted-foreground" data-testid="settings-prompt-snippets-empty">
            No saved prompts yet. Click New prompt or use Save draft in the composer picker.
          </p>
        ) : (
          snippets.map((snippet) => {
            const title = snippetDisplayTitle(snippet);
            const preview = snippetPreviewBody(snippet);
            const shortcutKeys = snippet.shortcut
              ? formatSnippetShortcutKeys(snippet.shortcut)
              : null;
            return (
              <div
                key={snippet.id}
                data-settings-region-row={snippet.id}
                data-testid={`settings-prompt-snippet-row-${snippet.id}`}
                className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-border bg-background px-3 py-2.5"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    {snippet.abbreviation && (
                      <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs font-medium text-foreground">
                        {snippet.abbreviation}
                      </span>
                    )}
                    <span className="truncate text-sm font-medium text-foreground">{title}</span>
                    {shortcutKeys && shortcutKeys.length > 0 && (
                      <CompactShortcutKeys keys={shortcutKeys} />
                    )}
                  </div>
                  {preview && (
                    <p className="line-clamp-2 text-xs text-muted-foreground">{preview}</p>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    data-settings-row-action="edit"
                    aria-label={`Edit ${title}`}
                    title={`Edit ${title}`}
                    onClick={() => setEditing({ kind: "edit", snippet })}
                    data-testid={`settings-prompt-snippet-edit-${snippet.id}`}
                  >
                    <PencilIcon className="size-3.5" aria-hidden />
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    data-settings-row-action="delete"
                    aria-label={`Delete ${title}`}
                    title={`Delete ${title}`}
                    onClick={() => handleDelete(snippet)}
                    data-testid={`settings-prompt-snippet-delete-${snippet.id}`}
                  >
                    <Trash2Icon
                      className="size-3.5 text-muted-foreground hover:text-destructive"
                      aria-hidden
                    />
                  </Button>
                </div>
              </div>
            );
          })
        )}
      </SettingsDataRegion>
    </SettingsItem>
  );
}
