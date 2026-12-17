import { BookmarkPlusIcon, PencilIcon, PlusIcon, SlidersHorizontalIcon } from "lucide-react";
import { type CSSProperties, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
import { PromptSnippetForm } from "@/components/composer/PromptSnippetForm";
import { Button } from "@/components/ui/button";
import { HighlightedText } from "@/components/ui/quick-pick/HighlightedText";
import { QuickPickDialog } from "@/components/ui/quick-pick/QuickPickDialog";
import type { QuickPickItem } from "@/components/ui/quick-pick/model";
import { isMacPlatform } from "@/lib/hotkeys";
import {
  rankPromptSnippets,
  snippetDisplayTitle,
  snippetPreviewBody,
} from "@/lib/promptSnippetMatch";
import {
  PROMPT_SNIPPETS_CHANGED_EVENT,
  subscribePromptSnippetSyncRejection,
  usePromptSnippets,
  type PromptSnippet,
  type PromptSnippetDraft,
} from "@/lib/promptSnippetPreferences";
import { formatSnippetShortcutKeys } from "@/lib/promptSnippetShortcuts";
import { useNavigate } from "@/lib/routing";
import {
  getUserPreferencesScopeKey,
  isPromptSnippetsScopeDeactivated,
} from "@/lib/userPreferencesSync";

const MOBILE_SHEET_STYLE: CSSProperties = {
  top: 0,
  height: "var(--omnigent-viewport-height, 100dvh)",
  maxHeight: "var(--omnigent-viewport-height, 100dvh)",
  paddingTop: "var(--mac-titlebar-height, var(--omnigent-safe-top, 0px))",
  paddingBottom: "var(--omnigent-safe-bottom, 0px)",
};

type FormMode =
  | { kind: "create"; draftContent?: string; draft?: PromptSnippetDraft; retryKey?: string }
  | { kind: "edit"; snippet: PromptSnippet }
  | null;

export interface PromptSnippetsPickerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCancel?: () => void;
  draftText: string;
  onInsertSnippet: (snippet: PromptSnippet) => void;
  isMobile?: boolean;
}

export function PromptSnippetsPicker({
  open,
  onOpenChange,
  onCancel,
  draftText,
  onInsertSnippet,
  isMobile = false,
}: PromptSnippetsPickerProps) {
  const navigate = useNavigate();
  const snippets = usePromptSnippets();
  useKeyboardShortcutsVersion();

  const [query, setQuery] = useState("");
  const [formMode, setFormMode] = useState<FormMode>(null);
  const pickerStateRef = useRef({ open, formMode });
  pickerStateRef.current = { open, formMode };
  const recentlySubmittedRef = useRef(false);

  useEffect(
    () =>
      subscribePromptSnippetSyncRejection((rejection) => {
        if (!pickerStateRef.current.open && !recentlySubmittedRef.current) {
          return;
        }
        recentlySubmittedRef.current = false;
        if (
          pickerStateRef.current.open &&
          rejection.rejectedDraft &&
          !pickerStateRef.current.formMode
        ) {
          setFormMode({
            kind: "create",
            draft: rejection.rejectedDraft,
            retryKey: `retry-${Date.now()}`,
          });
        }
        toast.error(rejection.message, {
          id: "prompt-snippet-sync-rejection",
          ...(rejection.rejectedDraft
            ? {
                action: {
                  label: "Copy text",
                  onClick: () =>
                    void navigator.clipboard?.writeText(rejection.rejectedDraft!.content),
                },
              }
            : {}),
        });
      }),
    [],
  );

  useEffect(() => {
    if (!open) {
      setQuery("");
      setFormMode(null);
    }
  }, [open]);

  useEffect(() => {
    let lastScope = getUserPreferencesScopeKey();
    const onSnippetsChanged = () => {
      const nextScope = getUserPreferencesScopeKey();
      if (isPromptSnippetsScopeDeactivated() || nextScope !== lastScope) {
        lastScope = nextScope;
        recentlySubmittedRef.current = false;
        setQuery("");
        setFormMode(null);
      }
    };
    window.addEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onSnippetsChanged);
    return () => window.removeEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, onSnippetsChanged);
  }, []);

  const handleOpenChange = (nextOpen: boolean) => {
    if (!nextOpen) {
      setQuery("");
      setFormMode(null);
    }
    onOpenChange(nextOpen);
  };

  const ranked = useMemo(
    () => (formMode ? [] : rankPromptSnippets(snippets, query)),
    [formMode, snippets, query],
  );

  const items = useMemo<QuickPickItem<PromptSnippet>[]>(
    () =>
      ranked.map((entry) => {
        const titleText = snippetDisplayTitle(entry.snippet);
        const bodyText = snippetPreviewBody(entry.snippet);
        const shortcut = entry.snippet.shortcut
          ? formatSnippetShortcutKeys(entry.snippet.shortcut)
          : undefined;
        return {
          id: entry.snippet.id,
          label: titleText,
          ...(bodyText ? { description: bodyText } : {}),
          keywords: [
            ...(entry.snippet.abbreviation ? [entry.snippet.abbreviation] : []),
            titleText,
            entry.snippet.content,
          ],
          highlights: {
            ...(entry.titleRanges.length > 0 ? { label: entry.titleRanges } : {}),
            ...(entry.bodyRanges.length > 0 ? { description: entry.bodyRanges } : {}),
          },
          ...(entry.snippet.abbreviation
            ? {
                accessory: (
                  <span
                    data-testid="prompt-snippet-abbr-badge"
                    className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] font-medium text-muted-foreground"
                  >
                    <HighlightedText
                      text={entry.snippet.abbreviation}
                      ranges={entry.abbrRanges}
                      highlight="emphasis"
                    />
                  </span>
                ),
              }
            : {}),
          ...(shortcut && shortcut.length > 0 ? { shortcut } : {}),
          actions: [
            {
              id: `edit:${entry.snippet.id}`,
              label: "Edit prompt",
              icon: <PencilIcon className="size-3.5" aria-hidden />,
              run: () => setFormMode({ kind: "edit", snippet: entry.snippet }),
            },
          ],
          value: entry.snippet,
        };
      }),
    [ranked],
  );

  const hasDraft = draftText.trim().length > 0;

  const focusSearchInput = () => {
    requestAnimationFrame(() => {
      document
        .querySelector<HTMLInputElement>('[data-testid="prompt-snippets-search-input"]')
        ?.focus();
    });
  };

  return (
    <QuickPickDialog<PromptSnippet>
      open={open}
      onOpenChange={handleOpenChange}
      onCancel={onCancel}
      title="Saved prompts"
      label="Saved prompts"
      description="Search by abbreviation or text, then press Enter to insert into the composer."
      placeholder="Type abbreviation (e.g. zhd) or search prompts…"
      query={query}
      onQueryChange={(nextQuery) => {
        if (formMode) setFormMode(null);
        setQuery(nextQuery);
      }}
      segments={formMode ? [] : [{ sourceId: "prompt-snippets", ranking: "provider", items }]}
      onAccept={(item) => ({
        afterClose: () => onInsertSnippet(item.value),
      })}
      acceptLabel="Insert"
      emptyMessage={
        formMode
          ? null
          : snippets.length === 0
            ? "No saved prompts yet. Click + New or save your current draft."
            : "No saved prompts match that query."
      }
      closesAtCommit
      stepsWithCtrlNP={isMacPlatform()}
      inputTestId="prompt-snippets-search-input"
      fillHeight={isMobile}
      contentClassName={
        isMobile
          ? "inset-x-0 flex w-full max-w-full translate-x-0 flex-col rounded-none border-0 shadow-none sm:max-w-full"
          : "top-[12vh] sm:max-w-xl"
      }
      contentStyle={isMobile ? MOBILE_SHEET_STYLE : undefined}
      belowInput={
        formMode ? (
          <div
            className="border-b border-border bg-muted/20 p-3"
            data-testid="prompt-snippets-inline-form"
          >
            <PromptSnippetForm
              key={
                formMode.kind === "edit"
                  ? `edit:${formMode.snippet.id}`
                  : formMode.retryKey
                    ? formMode.retryKey
                    : formMode.draftContent !== undefined
                      ? `draft:${formMode.draftContent}`
                      : "create"
              }
              initialSnippet={formMode.kind === "edit" ? formMode.snippet : null}
              initialDraftContent={formMode.kind === "create" ? (formMode.draftContent ?? "") : ""}
              initialDraft={formMode.kind === "create" ? (formMode.draft ?? null) : null}
              autoFocusField="abbreviation"
              isolateKeyEvents
              onSaved={() => {
                recentlySubmittedRef.current = true;
                setFormMode(null);
                focusSearchInput();
              }}
              onCancel={() => {
                setFormMode(null);
                focusSearchInput();
              }}
            />
          </div>
        ) : null
      }
      inputEnd={
        <div className="flex shrink-0 items-center gap-1" data-prompt-snippets-dialog="true">
          {hasDraft && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              aria-label="Save draft"
              title="Save current composer draft as a prompt"
              onClick={() =>
                setFormMode((current) =>
                  current?.kind === "create" && current.draftContent === draftText
                    ? null
                    : { kind: "create", draftContent: draftText },
                )
              }
              data-testid="prompt-snippets-save-draft"
            >
              <BookmarkPlusIcon className="size-3.5 sm:mr-1" aria-hidden />
              <span className="hidden sm:inline">Save draft</span>
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="xs"
            aria-label="New prompt"
            title="Create a new saved prompt"
            onClick={() =>
              setFormMode((current) =>
                current?.kind === "create" && !current.draftContent ? null : { kind: "create" },
              )
            }
            data-testid="prompt-snippets-new"
          >
            <PlusIcon className="size-3.5 sm:mr-1" aria-hidden />
            <span className="hidden sm:inline">New</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            aria-label="Manage prompts"
            title="Manage saved prompts in Settings"
            onClick={() => {
              onCancel?.();
              handleOpenChange(false);
              navigate("/settings/general#prompt-snippets");
            }}
            data-testid="prompt-snippets-manage"
          >
            <SlidersHorizontalIcon className="size-3.5 sm:mr-1" aria-hidden />
            <span className="hidden sm:inline">Manage</span>
          </Button>
        </div>
      }
    />
  );
}
