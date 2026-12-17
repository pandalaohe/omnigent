import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import { CompactShortcutKeys } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { PROMPT_SNIPPETS_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import {
  setShortcutRecordingActive,
  shortcutChordFromEvent,
  type ShortcutChord,
} from "@/lib/keyboardShortcutPreferences";
import {
  MAX_ABBREVIATION_LENGTH,
  MAX_CONTENT_LENGTH,
  MAX_TITLE_LENGTH,
  createPromptSnippet,
  updatePromptSnippet,
  type PromptSnippet,
  type PromptSnippetDraft,
  type PromptSnippetField,
} from "@/lib/promptSnippetPreferences";
import {
  findSnippetShortcutConflicts,
  formatSnippetShortcutKeys,
  isValidSnippetShortcut,
} from "@/lib/promptSnippetShortcuts";

export interface PromptSnippetFormProps {
  initialSnippet?: PromptSnippet | null;
  initialDraftContent?: string;
  initialDraft?: Partial<PromptSnippetDraft> | null;
  onSaved: (snippet: PromptSnippet) => void;
  onCancel: () => void;
  isolateKeyEvents?: boolean;
  autoFocusField?: "abbreviation" | "content";
}

export function PromptSnippetForm({
  initialSnippet,
  initialDraftContent = "",
  initialDraft = null,
  onSaved,
  onCancel,
  isolateKeyEvents = false,
  autoFocusField = "abbreviation",
}: PromptSnippetFormProps) {
  const baseId = useId();
  const abbrInputRef = useRef<HTMLInputElement>(null);
  const contentInputRef = useRef<HTMLTextAreaElement>(null);

  const [abbreviation, setAbbreviation] = useState(
    initialSnippet?.abbreviation ?? initialDraft?.abbreviation ?? "",
  );
  const [title, setTitle] = useState(initialSnippet?.title ?? initialDraft?.title ?? "");
  const [content, setContent] = useState(
    initialSnippet?.content ?? initialDraft?.content ?? initialDraftContent,
  );
  const [shortcut, setShortcut] = useState<ShortcutChord | null>(
    initialSnippet?.shortcut ?? initialDraft?.shortcut ?? null,
  );
  const [recording, setRecording] = useState(false);
  const [error, setError] = useState<{ field?: PromptSnippetField; message: string } | null>(null);

  useEffect(() => {
    const target = autoFocusField === "content" ? contentInputRef.current : abbrInputRef.current;
    target?.focus();
  }, [autoFocusField]);

  useEffect(() => {
    if (!recording) return;
    setShortcutRecordingActive(true);
    const snippetId = initialSnippet?.id;
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.repeat || isImeCompositionKeyEvent({ nativeEvent: event })) return;
      if (typeof event.getModifierState === "function" && event.getModifierState("AltGraph")) {
        return;
      }
      if (
        event.key === "Escape" &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        !event.shiftKey
      ) {
        event.preventDefault();
        event.stopImmediatePropagation();
        event.stopPropagation();
        setRecording(false);
        return;
      }
      const chord = shortcutChordFromEvent(event);
      if (!chord || event.key === "Unidentified") return;
      event.preventDefault();
      event.stopImmediatePropagation();
      event.stopPropagation();

      const valid = isValidSnippetShortcut(chord);
      if (!valid.ok) {
        setError({ field: "shortcut", message: valid.reason });
        setRecording(false);
        return;
      }
      const conflicts = findSnippetShortcutConflicts(chord, {
        ...(snippetId ? { excludeSnippetId: snippetId } : {}),
      });
      if (conflicts.length > 0) {
        setError({
          field: "shortcut",
          message: `That shortcut is already used by ${conflicts.map((item) => item.label).join(", ")}.`,
        });
        setRecording(false);
        return;
      }
      setShortcut(chord);
      setError(null);
      setRecording(false);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      setShortcutRecordingActive(false);
    };
  }, [recording, initialSnippet?.id]);

  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  useEffect(() => {
    if (!isolateKeyEvents || recording) return;
    const onCaptureKeyDown = (event: globalThis.KeyboardEvent) => {
      if (
        event.key === "Escape" &&
        !isImeCompositionKeyEvent({ nativeEvent: event }) &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        !event.shiftKey
      ) {
        event.preventDefault();
        event.stopImmediatePropagation();
        event.stopPropagation();
        onCancelRef.current();
      }
    };
    window.addEventListener("keydown", onCaptureKeyDown, true);
    return () => window.removeEventListener("keydown", onCaptureKeyDown, true);
  }, [isolateKeyEvents, recording]);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    event.stopPropagation();
    if (recording) return;
    if (shortcut) {
      const valid = isValidSnippetShortcut(shortcut);
      if (!valid.ok) {
        setError({ field: "shortcut", message: valid.reason });
        return;
      }
      const conflicts = findSnippetShortcutConflicts(shortcut, {
        ...(initialSnippet ? { excludeSnippetId: initialSnippet.id } : {}),
      });
      if (conflicts.length > 0) {
        setError({
          field: "shortcut",
          message: `That shortcut is already used by ${conflicts.map((item) => item.label).join(", ")}.`,
        });
        return;
      }
    }

    const draft = {
      abbreviation,
      title,
      content,
      shortcut,
    };
    const result = initialSnippet
      ? updatePromptSnippet(initialSnippet.id, draft)
      : createPromptSnippet(draft);

    if (!result.ok) {
      setError({ field: result.field, message: result.error });
      return;
    }
    setError(null);
    onSaved(result.snippet);
  };

  const handleFormKeyDown = (event: KeyboardEvent<HTMLFormElement>) => {
    if (!isolateKeyEvents || recording) return;
    if (event.key === "Escape" && !isImeCompositionKeyEvent(event)) {
      event.preventDefault();
      event.stopPropagation();
      onCancel();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.stopPropagation();
      return;
    }
    if (event.key === "Enter" && !isImeCompositionKeyEvent(event)) {
      if (event.target instanceof HTMLTextAreaElement) {
        event.stopPropagation();
        if (event.metaKey || event.ctrlKey) {
          event.preventDefault();
          event.currentTarget.requestSubmit();
        }
        return;
      }
      event.stopPropagation();
    }
  };

  const shortcutLabels = shortcut ? formatSnippetShortcutKeys(shortcut) : null;

  return (
    <form
      onSubmit={handleSubmit}
      onKeyDown={handleFormKeyDown}
      className="space-y-3"
      data-testid="prompt-snippet-form"
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1">
          <label htmlFor={`${baseId}-abbr`} className="text-xs font-medium text-foreground">
            Abbreviation
          </label>
          <Input
            ref={abbrInputRef}
            id={`${baseId}-abbr`}
            value={abbreviation}
            onChange={(event) => {
              setAbbreviation(event.target.value);
              if (error?.field === "abbreviation") setError(null);
            }}
            maxLength={MAX_ABBREVIATION_LENGTH}
            placeholder="e.g. zhd"
            aria-invalid={error?.field === "abbreviation" || undefined}
            data-testid="prompt-snippet-abbr-input"
            {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "abbreviation")}
          />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${baseId}-title`} className="text-xs font-medium text-foreground">
            Title
          </label>
          <Input
            id={`${baseId}-title`}
            value={title}
            onChange={(event) => {
              setTitle(event.target.value);
              if (error?.field === "title") setError(null);
            }}
            maxLength={MAX_TITLE_LENGTH}
            placeholder="Optional short label"
            aria-invalid={error?.field === "title" || undefined}
            data-testid="prompt-snippet-title-input"
            {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "title")}
          />
        </div>
      </div>

      <div className="space-y-1">
        <label htmlFor={`${baseId}-content`} className="text-xs font-medium text-foreground">
          Prompt text
        </label>
        <Textarea
          ref={contentInputRef}
          id={`${baseId}-content`}
          value={content}
          onChange={(event) => {
            setContent(event.target.value);
            if (error?.field === "content") setError(null);
          }}
          rows={4}
          maxLength={MAX_CONTENT_LENGTH}
          placeholder="Prompt inserted into the composer (not sent automatically)"
          aria-invalid={error?.field === "content" || undefined}
          data-testid="prompt-snippet-content-input"
          {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "content")}
        />
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-foreground">Shortcut</span>
          <Button
            type="button"
            variant={recording ? "secondary" : "outline"}
            size="sm"
            aria-pressed={recording}
            onClick={() => {
              setError(null);
              setRecording((current) => !current);
            }}
            data-testid="prompt-snippet-shortcut-record"
            {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "shortcut")}
          >
            {recording ? (
              "Press shortcut… (Esc to cancel)"
            ) : shortcutLabels ? (
              <span className="flex items-center gap-1.5">
                <CompactShortcutKeys keys={shortcutLabels} />
                <span className="text-xs text-muted-foreground">Change</span>
              </span>
            ) : (
              "Set shortcut"
            )}
          </Button>
          {shortcut && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                setShortcut(null);
                setRecording(false);
                if (error?.field === "shortcut") setError(null);
              }}
              data-testid="prompt-snippet-shortcut-clear"
              {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "clearShortcut")}
            >
              Clear
            </Button>
          )}
        </div>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => {
              setRecording(false);
              onCancel();
            }}
            data-testid="prompt-snippet-form-cancel"
            {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "cancel")}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            size="sm"
            disabled={recording}
            data-testid="prompt-snippet-form-save"
            {...settingsControlProps(PROMPT_SNIPPETS_ENTRY, "save")}
          >
            {initialSnippet ? "Save changes" : "Save prompt"}
          </Button>
        </div>
      </div>

      {error && (
        <p
          role="alert"
          className="text-xs text-destructive"
          data-testid="prompt-snippet-form-error"
        >
          {error.message}
        </p>
      )}
    </form>
  );
}
