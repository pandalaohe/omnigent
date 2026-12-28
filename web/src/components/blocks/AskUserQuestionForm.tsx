import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
// Question carousel for structured elicitation, with single- or multi-select answers.
// isOther controls custom input; submit requires an answer to every question.
//
// Unsent answers are restored on remount (see ``@/lib/askUserQuestionDrafts``).

import {
  CheckIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  PaperclipIcon,
  EraserIcon,
  Undo2Icon,
  SquareIcon,
  XIcon,
} from "lucide-react";
import {
  type ChangeEvent,
  type FocusEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { Button } from "@/components/ui/button";
import { ComposerAttachments } from "@/components/ComposerAttachments";
import { QuestionDictationControls } from "@/components/QuestionDictationControls";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { leaveQuestionCard, useQuestionCardTarget } from "@/hooks/useQuestionCardHotkeys";
import { useQuestionCardScroll } from "@/hooks/useQuestionCardScroll";
import { attachmentAccept, clipboardFiles, validateAttachments } from "@/lib/attachments";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  applyFieldEdit,
  assignLabels,
  compactLabels,
  deleteTokenAt,
  labelOf,
  removeTokens,
  tokenInsertion,
  tokenText,
  type TokenKind,
} from "@/lib/composerTokens";
import { isSessionUploadAvailable, uploadFile } from "@/lib/filesApi";
import { useCommentInput } from "@/lib/commentDelivery";
import { clearQuestionCardInputTarget, setQuestionCardInputTarget } from "@/lib/questionCardInput";
import { useRequestedComposerEngine } from "@/components/composer/engine/composerEnginePolicy";
import { useComposerEngineHandoff } from "@/components/composer/engine/useComposerEngineHandoff";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { ClaudeQuestion } from "@/lib/askUserQuestion";
import {
  eventMatchesShortcutAction,
  type ShortcutActionId,
} from "@/lib/keyboardShortcutPreferences";
import { cn } from "@/lib/utils";
import { interfaceText } from "@/lib/interfaceText";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { CollapsibleCardBody } from "./CollapsibleCardBody";
import {
  type AskUserQuestionDraft,
  type StagedCommentBlock,
  askUserQuestionSignature,
  captureQuestionDraftAck,
  clearAskUserQuestionDraft,
  getQuestionDraftConflict,
  keepQuestionDraftConflict,
  readAskUserQuestionDraft,
  removeQuestionDraftConflict,
  restoreQuestionDraftAttachments,
  saveAskUserQuestionDraft,
  subscribeAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import {
  browserDraftScope,
  useBrowserDraftScope,
  type BrowserDraftScope,
} from "@/lib/browserDrafts";
import { presentTaggedMentions, type SessionMention } from "@/lib/composerMentions";
import {
  composerTargetOf,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import {
  AnswerMentionScope,
  type AnswerMentions,
  AskUserQuestionAnswerEditor,
  expandAnswerMentions,
} from "./AskUserQuestionAnswerEditor";

/**
 * Map from question id/text → either a single selected label
 * (single-select) or a list of labels (multi-select).
 */
export type AskUserQuestionAnswers = Record<string, string | string[]>;

export interface QuestionSubmission {
  revision: number;
  acknowledgeDraft?: ReturnType<typeof captureQuestionDraftAck>;
  retarget?: (sessionId: string) => Promise<Record<string, unknown> | undefined>;
}

// The same File can return with the draft while its original upload is still running.
const uploadedFileIds = new WeakMap<File, Map<string, Promise<string>>>();

interface AskUserQuestionFormProps {
  /** Pending elicitation the questions belong to; keys the unsent draft. */
  elicitationId?: string;
  interactionId?: string;
  keyboardActive?: boolean;
  questions: ClaudeQuestion[];
  onSubmit: (
    answers: AskUserQuestionAnswers,
    meta?: Record<string, unknown>,
    submission?: QuestionSubmission,
  ) => void | boolean | Promise<void | boolean>;
  onReject: (submission?: QuestionSubmission) => void | boolean | Promise<void | boolean>;
  /**
   * Free markdown the producer wants shown above the questions — the
   * async card's recap, report paths, or links. Rendered through the
   * same markdown stack as a chat message, so links are clickable.
   */
  context?: string | null;
  /**
   * Decline the question AND cut the turn it blocks, leaving the session
   * alive — the web equivalent of Ctrl+C at the terminal. Plain `onReject`
   * only answers the tool: the agent takes the refusal and keeps going,
   * which is the right default and the wrong thing when the user wants out
   * of the whole turn. Omitted where the card cannot know which session to
   * interrupt (the Inbox), and the control is then not rendered.
   */
  onAbort?: () => void;
  /** Only detached questions can carry image answer blocks. */
  asyncTarget?: { sessionId: string; cardId: string; allowNewFiles?: boolean };
  /**
   * Give the context's code blocks the chat's send and open-in-shell actions,
   * acting on the session chat the card is shown in.
   */
  codeBlockActions?: boolean;
}

/**
 * Derive the final answer for a question given the current state.
 * Returns ``null`` when the question is unanswered.
 *
 * Single-select: when the custom row is selected, the custom text
 * is the answer (and must be non-empty). Otherwise the selected
 * option label is the answer. Text editors preserve whitespace and allow empty text.
 *
 * Multi-select: the answer is the union of selected option labels
 * and (the custom text, when the custom row is selected and the
 * text is non-empty). Deduped so a typed value matching an already-
 * checked option doesn't appear twice.
 */
function answerForQuestion(
  question: ClaudeQuestion,
  selection: string | string[],
  customSelected: boolean,
  customText: string,
): string | string[] | null {
  const customValue = customText.trim();
  if (question.multiSelect) {
    const selected = Array.isArray(selection) ? selection : [];
    const all =
      customSelected && customValue ? Array.from(new Set([...selected, customValue])) : selected;
    return all.length > 0 ? all : null;
  }
  if (customSelected) {
    if (question.textInput) return customText;
    return customValue || null;
  }
  return typeof selection === "string" && selection ? selection : null;
}

function isLongOptionDescription(description: string): boolean {
  return description.length > 120 || description.split(/\r?\n/).length >= 3;
}

function questionKey(question: ClaudeQuestion): string {
  return question.id && question.id.length > 0 ? question.id : question.question;
}

/** Answers on a freshly opened card, before the user touches it. */
function initialAnswers(questions: ClaudeQuestion[]): Omit<AskUserQuestionDraft, "currentIndex"> {
  const answers: Omit<AskUserQuestionDraft, "currentIndex"> = {
    selections: {},
    customSelected: {},
    customInputs: {},
    sessionMentions: {},
  };
  for (const q of questions) {
    const key = questionKey(q);
    answers.selections[key] = q.multiSelect
      ? []
      : q.isOther === false
        ? ""
        : (q.options[0]?.label ?? "");
    answers.customSelected[key] = q.textInput !== undefined;
    answers.customInputs[key] = q.textInput?.default ?? "";
  }
  return answers;
}

/** In-card actions in the order a key event resolves against them. */
const CARD_ACTION_IDS: ShortcutActionId[] = [
  "questionCardPreviousOption",
  "questionCardNextOption",
  "questionCardSelectOption",
  "questionCardNextOrSubmit",
  "questionCardPreviousQuestion",
  "questionCardNextQuestion",
  "questionCardLeave",
  "questionCardCancel",
  "questionCardCancelAndInterrupt",
];

/**
 * Where the highlight starts on a question: the current answer — including a
 * selected custom row, with its own index at the end — else the first row.
 */
function initialHighlightFor(
  question: ClaudeQuestion,
  selection: string | string[],
  customSelected: boolean,
): number {
  if (question.multiSelect) {
    const selected = Array.isArray(selection) ? selection : [];
    const first = question.options.findIndex((option) => selected.includes(option.label));
    if (first >= 0) return first;
    return customSelected ? question.options.length : 0;
  }
  if (customSelected) return question.options.length;
  const selected = question.options.findIndex((option) => option.label === selection);
  return selected >= 0 ? selected : 0;
}

// A bare Enter on the navigation buttons is inert by default; if the user
// bound plain Enter to a card action, that action handles the event instead.
function plainEnterIsBoundToCardAction(): boolean {
  return CARD_ACTION_IDS.some((actionId) =>
    eventMatchesShortcutAction(
      {
        code: "Enter",
        key: "Enter",
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
      },
      actionId,
    ),
  );
}

export function AskUserQuestionForm(props: AskUserQuestionFormProps) {
  const scope = useBrowserDraftScope();
  const keys = new Set(props.questions.map(questionKey));
  if (keys.size !== props.questions.length) {
    return (
      <div className="flex flex-col items-start gap-3">
        <p role="alert">This question card has duplicate answer IDs.</p>
        <Button
          type="button"
          variant="outline"
          onClick={() => {
            if (props.elicitationId) {
              clearAskUserQuestionDraft(
                props.interactionId ?? props.elicitationId,
                askUserQuestionSignature(props.questions),
              );
            }
            void props.onReject();
          }}
        >
          Cancel
        </Button>
      </div>
    );
  }
  return <QuestionForm key={JSON.stringify(scope ?? null)} {...props} scope={scope} />;
}

function QuestionForm({
  elicitationId: savedElicitationId,
  interactionId,
  questions,
  onSubmit,
  onReject,
  context,
  onAbort,
  asyncTarget,
  codeBlockActions = false,
  scope,
}: AskUserQuestionFormProps & { scope?: BrowserDraftScope }) {
  const serverInfo = useServerInfo();
  const localElicitationId = useId();
  const elicitationId = savedElicitationId ?? localElicitationId;
  const draftId = interactionId ?? elicitationId;
  // Form state belongs to the first questions; ApprovalCard remounts the form for new ones.
  // The same question can show twice at once (in the chat and in a space's answer popover), so
  // input IDs and radio groups are scoped to this form.
  const formId = useId();
  const [draftQuestions] = useState(questions);
  const [signature] = useState(() => askUserQuestionSignature(questions));
  const [opened] = useState(() => readAskUserQuestionDraft(draftId, scope));
  const draft = opened.entry?.signature === signature ? opened.entry.draft : undefined;
  const savedAttachments = asyncTarget ? draft?.attachments : undefined;
  const [initial] = useState(() => initialAnswers(questions));
  const revision = useRef(opened.version);
  const persistence = useRef(Promise.resolve());
  const pendingWrites = useRef(0);
  const conflictedWrite = useRef(false);
  const syncDraft = useRef<() => void>(() => {});
  const lastWritten = useRef(draft);
  const skipDraftWrite = useRef(true);
  const [storageUnavailable, setStorageUnavailable] = useState(false);
  const [previousAnswers, setPreviousAnswers] = useState(draft ? undefined : opened.entry?.draft);
  const [hasConflict, setHasConflict] = useState(() =>
    Boolean(scope && getQuestionDraftConflict(scope, draftId)?.signature === signature),
  );
  const [missingAttachments, setMissingAttachments] = useState<string[]>([]);
  const [restoringAttachments, setRestoringAttachments] = useState(
    Boolean(draft && !savedAttachments && opened.stored?.attachments),
  );
  const editorInputRef = useRef<ComposerTextTarget | null>(null);
  const radioArrowKeyRef = useRef(false);
  const isMobileViewport = useIsMobileViewport();
  const textareaHandoffRef = useRef<{
    key: string;
    focused: boolean;
    start: number;
    end: number;
  } | null>(null);

  // Currently-visible question (carousel index).
  const [currentIndex, setCurrentIndex] = useState(draft?.currentIndex ?? 0);

  // Per-question option selection. Single-select stores a string;
  // multi-select stores a deduped array.
  const [selections, setSelections] = useState({ ...initial.selections, ...draft?.selections });

  // Per-question custom-input state. ``customInputs`` is what the user
  // typed; ``customSelected`` is whether the custom row's radio/checkbox
  // is checked (which determines whether the typed text is part of
  // the answer).
  const [customSelected, setCustomSelected] = useState({
    ...initial.customSelected,
    ...draft?.customSelected,
  });
  const [customInputs, setCustomInputs] = useState({
    ...initial.customInputs,
    ...draft?.customInputs,
  });
  const [clearedInputs, setClearedInputs] = useState<Record<string, string>>({});

  const customInputsRef = useRef(customInputs);
  customInputsRef.current = customInputs;
  const [images, setImages] = useState<Record<string, File[]>>(savedAttachments?.files ?? {});
  const imagesRef = useRef(images);
  imagesRef.current = images;
  const [stagedComments, setStagedComments] = useState<Record<string, StagedCommentBlock[]>>(
    savedAttachments?.comments ?? {},
  );
  const [attachmentError, setAttachmentError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const resolvedRef = useRef(false);
  const mountedRef = useRef(true);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const customInputRef = useRef<HTMLTextAreaElement>(null);
  const editRevisionRef = useRef<Record<string, number>>({});
  const caretRef = useRef<Record<string, { start: number; end: number }>>({});
  const pendingCaretRef = useRef<{ key: string; offset: number } | null>(null);

  const rootRef = useRef<HTMLDivElement>(null);
  const questionSectionRef = useRef<HTMLFieldSetElement>(null);
  const questionActionsRef = useRef<HTMLDivElement>(null);
  const [rootElement, setRootElement] = useState<HTMLDivElement | null>(null);
  const bindRoot = useCallback((el: HTMLDivElement | null) => {
    rootRef.current = el;
    setRootElement(el);
  }, []);
  // Highlighted row: 0..options.length, the last index being the custom row.
  const [highlight, setHighlight] = useState(0);
  // True while focus is inside the card — the highlighted row shows then.
  const [keyboardActive, setKeyboardActive] = useState(false);
  const [focusedText, setFocusedText] = useState<HTMLTextAreaElement | null>(null);
  const current = questions[currentIndex];
  const activeQuestionKey = current ? questionKey(current) : null;
  const asyncSessionId = asyncTarget?.sessionId;
  const asyncCardId = asyncTarget?.cardId;
  const canAddFiles = asyncTarget !== undefined && asyncTarget.allowNewFiles !== false;
  const attachmentPolicy =
    serverInfo !== "loading" ? (serverInfo.filesystem_attachments ?? null) : null;
  const attachmentLimits = serverInfo !== "loading" ? serverInfo.attachment_limits : undefined;
  const hasUnsentAnswer =
    asyncTarget &&
    draftQuestions.some((question) => {
      const key = questionKey(question);
      const selection = selections[key];
      return (
        customInputs[key] !== initial.customInputs[key] ||
        (images[key]?.length ?? 0) > 0 ||
        (!!selection?.length &&
          JSON.stringify(selection) !== JSON.stringify(initial.selections[key]))
      );
    });
  useQuestionCardScroll(
    rootRef,
    Boolean(asyncTarget && !resolvedRef.current && (keyboardActive || hasUnsentAnswer)),
    focusedText,
    asyncTarget
      ? {
          step: currentIndex,
          selection: activeQuestionKey === null ? undefined : selections[activeQuestionKey],
          questionRef: questionSectionRef,
          actionsRef: questionActionsRef,
        }
      : undefined,
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!canAddFiles || !asyncSessionId || !asyncCardId) return;
    return () => clearQuestionCardInputTarget(asyncSessionId, asyncCardId);
  }, [canAddFiles, asyncSessionId, asyncCardId]);

  useLayoutEffect(() => {
    const pending = pendingCaretRef.current;
    if (!pending || !current || pending.key !== questionKey(current)) return;
    (customInputRef.current ?? editorInputRef.current)?.setSelectionRange(
      pending.offset,
      pending.offset,
    );
    caretRef.current[pending.key] = { start: pending.offset, end: pending.offset };
    pendingCaretRef.current = null;
  }, [customInputs, current]);

  const commitCustomText = (key: string, text: string, caret: number) => {
    setClearedInputs((prev) => ({ ...prev, [key]: "" }));
    editRevisionRef.current[key] = (editRevisionRef.current[key] ?? 0) + 1;
    const next = { ...customInputsRef.current, [key]: text };
    customInputsRef.current = next;
    setCustomInputs(next);
    caretRef.current[key] = { start: caret, end: caret };
    pendingCaretRef.current = { key, offset: caret };
  };

  const addAttachments = (
    key: string,
    incoming: File[],
    insertedText = "",
    comment = false,
  ): File[] | null => {
    if (submittingRef.current || !canAddFiles) return null;
    const { accepted, errors } = validateAttachments(incoming, attachmentPolicy, attachmentLimits);
    setAttachmentError(errors.length ? errors.join("\n") : null);
    if (errors.length) return null;
    if (!accepted.length && !insertedText) return [];
    const existing = imagesRef.current[key] ?? [];
    const seen = new Set(existing);
    const prepared = accepted.map((file) => {
      const owned =
        labelOf(file) || seen.has(file)
          ? new File([file], file.name, { type: file.type, lastModified: file.lastModified })
          : file;
      seen.add(owned);
      return owned;
    });
    assignLabels(prepared, existing);
    const nextImages = { ...imagesRef.current, [key]: [...existing, ...prepared] };
    imagesRef.current = nextImages;
    if (accepted.length) setImages(nextImages);
    const value = customInputsRef.current[key] ?? "";
    const range = caretRef.current[key] ?? { start: value.length, end: value.length };
    const { end } = range;
    const start = comment ? end : range.start;
    const before = value.slice(0, start);
    const after = value.slice(end);
    const prefix = insertedText
      ? before && !before.endsWith("\n")
        ? `\n\n${insertedText}`
        : insertedText
      : "";
    const withPrefix = before + prefix + after;
    const cursor = before.length + prefix.length;
    const { insert } = prepared.length
      ? tokenInsertion(withPrefix, cursor, cursor, prepared)
      : { insert: "" };
    const field = activeQuestionKey === key ? customInputRef.current : null;
    const suffix = comment && after && !after.startsWith("\n") ? "\n\n" : "";
    const edit = applyFieldEdit(field, value, { start, end }, prefix + insert + suffix);
    commitCustomText(key, edit.text, edit.caret);
    setCustomSelected((prev) => ({ ...prev, [key]: true }));
    const question = questions.find((q) => questionKey(q) === key);
    if (question && !question.multiSelect) {
      setSelections((prev) => ({ ...prev, [key]: "" }));
    }
    return prepared;
  };

  const insertAnswer = (text: string, files: File[], ids: string[]) => {
    const key = activeQuestionKey;
    if (!key || !customInputRef.current?.isConnected || resolvedRef.current) return false;
    const prepared = addAttachments(key, files, text, ids.length > 0);
    if (!prepared) return false;
    if (ids.length && text)
      setStagedComments((prev) => ({
        ...prev,
        [key]: [...(prev[key] ?? []), { text, files: prepared, ids: [...ids] }],
      }));
    return true;
  };
  const rememberCommentTarget = useCommentInput(
    current?.isSecret || !canAddFiles ? undefined : asyncSessionId,
    JSON.stringify([asyncCardId, activeQuestionKey]),
    insertAnswer,
  );

  const canAttachCurrent = Boolean(
    canAddFiles && current && current.isOther !== false && !submitting,
  );
  const isDragActive = useFileDropTarget(canAttachCurrent ? rootElement : null, (dropped) => {
    if (activeQuestionKey) addAttachments(activeQuestionKey, dropped);
  });

  useLayoutEffect(() => {
    const key = activeQuestionKey;
    const element = customInputRef.current;
    if (!canAddFiles || !asyncTarget || !key) return;
    if (!element || !customSelected[key] || resolvedRef.current) {
      clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
      return;
    }
    setQuestionCardInputTarget({
      ...asyncTarget,
      questionKey: key,
      element,
      insert: insertAnswer,
    });
  });

  const enterCard = () => {
    if (!current) return;
    const key = questionKey(current);
    setHighlight(initialHighlightFor(current, selections[key] ?? "", customSelected[key] ?? false));
    rootRef.current?.focus({ preventScroll: true });
  };
  useQuestionCardTarget(rootRef, enterCard);

  // Keep the highlighted row visible when entry or an arrow key moves it.
  useEffect(() => {
    if (!keyboardActive) return;
    rootRef.current
      ?.querySelector<HTMLElement>('[data-highlighted="true"]')
      ?.scrollIntoView({ block: "nearest" });
  }, [keyboardActive, highlight, currentIndex]);
  const requestedEngine = useRequestedComposerEngine();
  const engine = useComposerEngineHandoff(asyncTarget ? "textarea" : requestedEngine, rootRef, {
    draftKey: elicitationId,
  });
  const nativeAnswer = asyncTarget !== undefined || current?.isSecret === true;
  const useRichEditor = engine === "codemirror" && !nativeAnswer;
  // Session tags per question: each question's scope reads its entry and writes it back here.
  const currentQuestionKey = questions[currentIndex] ? questionKey(questions[currentIndex]) : "";
  const [sessionMentionsByKey, setSessionMentionsByKey] = useState<
    Record<string, SessionMention[]>
  >(draft?.sessionMentions ?? {});

  const applyDraft = useCallback(
    (incoming?: AskUserQuestionDraft) => {
      setCurrentIndex(incoming?.currentIndex ?? 0);
      setSelections({ ...initial.selections, ...incoming?.selections });
      setCustomSelected({ ...initial.customSelected, ...incoming?.customSelected });
      setCustomInputs({ ...initial.customInputs, ...incoming?.customInputs });
      setSessionMentionsByKey(incoming?.sessionMentions ?? {});
      setImages(incoming?.attachments?.files ?? {});
      setStagedComments(incoming?.attachments?.comments ?? {});
      setClearedInputs({});
    },
    [initial],
  );

  useEffect(() => {
    if (!scope) return;
    let mounted = true;
    let attachmentStamp: string | undefined;
    const hydrate = async (snapshot: ReturnType<typeof readAskUserQuestionDraft>) => {
      const stored = snapshot.stored?.attachments;
      const stamp = JSON.stringify(stored ?? null);
      if (stamp === attachmentStamp) return;
      attachmentStamp = stamp;
      if (snapshot.entry?.signature !== signature || snapshot.entry.draft.attachments || !stored) {
        setRestoringAttachments(false);
        setMissingAttachments([]);
        return;
      }
      setRestoringAttachments(true);
      const { attachments, missing } = await restoreQuestionDraftAttachments(scope, stored);
      if (!mounted || revision.current !== snapshot.version || stamp !== attachmentStamp) return;
      skipDraftWrite.current = true;
      setImages(attachments?.files ?? {});
      setStagedComments(attachments?.comments ?? {});
      setMissingAttachments(missing);
      setRestoringAttachments(false);
    };
    void hydrate(opened);
    syncDraft.current = () => {
      if (!mounted || pendingWrites.current > 0) return;
      const next = readAskUserQuestionDraft(draftId, scope);
      if (next.version === revision.current) {
        void hydrate(next);
        return;
      }
      const local = lastWritten.current;
      revision.current = next.version;
      lastWritten.current = next.entry?.signature === signature ? next.entry.draft : undefined;
      if (
        !conflictedWrite.current &&
        local &&
        next.entry &&
        JSON.stringify(local) !== JSON.stringify(next.entry.draft)
      ) {
        keepQuestionDraftConflict(scope, draftId, signature, local);
        setHasConflict(true);
      }
      const matching = next.entry?.signature === signature;
      setPreviousAnswers(matching ? undefined : next.entry?.draft);
      skipDraftWrite.current = true;
      applyDraft(matching ? next.entry?.draft : undefined);
      attachmentStamp = undefined;
      void hydrate(next);
    };
    const unsubscribe = subscribeAskUserQuestionDraft(scope, draftId, () =>
      queueMicrotask(syncDraft.current),
    );
    return () => {
      mounted = false;
      unsubscribe();
    };
  }, [applyDraft, draftId, opened, scope, signature]);
  const rememberTextareaCaret = (element: HTMLTextAreaElement) => {
    textareaHandoffRef.current = {
      key: currentQuestionKey,
      focused: document.activeElement === element,
      start: element.selectionStart,
      end: element.selectionEnd,
    };
  };
  // After the editor replaces the textarea, the user's caret and focus go with it.
  useLayoutEffect(() => {
    const snapshot = textareaHandoffRef.current;
    textareaHandoffRef.current = null;
    const editor = editorInputRef.current;
    if (!useRichEditor || !snapshot || snapshot.key !== currentQuestionKey || !editor) return;
    editor.setSelectionRange(snapshot.start, snapshot.end);
    if (snapshot.focused) editor.focus();
  }, [useRichEditor, currentQuestionKey]);

  useEffect(() => {
    if (skipDraftWrite.current) {
      skipDraftWrite.current = false;
      return;
    }
    if (resolvedRef.current || restoringAttachments) return;
    const files: Record<string, File[]> = {};
    const comments: Record<string, StagedCommentBlock[]> = {};
    const answers = {
      selections: {} as AskUserQuestionDraft["selections"],
      customSelected: {} as AskUserQuestionDraft["customSelected"],
      customInputs: {} as AskUserQuestionDraft["customInputs"],
      sessionMentions: {} as Record<string, SessionMention[]>,
    };
    // Answers to a secret question are never kept past this mount, nor their session tags.
    for (const q of draftQuestions) {
      const key = questionKey(q);
      if (!q.isSecret) {
        answers.selections[key] = selections[key]!;
        answers.customSelected[key] = customSelected[key]!;
        answers.customInputs[key] = customInputs[key]!;
        if (images[key]?.length) files[key] = images[key];
        if (stagedComments[key]?.length) comments[key] = stagedComments[key];
        // Only tags whose token still shows in their own answer are kept.
        const kept = presentTaggedMentions(
          { files: [], sessions: sessionMentionsByKey[key] ?? [] },
          [customInputs[key] ?? ""],
        )?.sessions;
        if (kept) answers.sessionMentions[key] = kept;
      }
    }
    const attachments =
      asyncSessionId && (Object.keys(files).length || Object.keys(comments).length)
        ? { sessionId: asyncSessionId, files, comments }
        : undefined;
    const index = draftQuestions.every((question) => question.isSecret) ? 0 : currentIndex;
    const next = { currentIndex: index, ...answers, attachments };
    const unchanged =
      index === 0 &&
      !attachments &&
      !Object.keys(answers.sessionMentions).length &&
      Object.keys(answers.selections).every(
        (key) =>
          JSON.stringify(answers.selections[key]) === JSON.stringify(initial.selections[key]) &&
          answers.customSelected[key] === initial.customSelected[key] &&
          answers.customInputs[key] === initial.customInputs[key],
      );
    if (!scope) {
      if (unchanged && lastWritten.current) void clearAskUserQuestionDraft(draftId, signature);
      else if (!unchanged) void saveAskUserQuestionDraft(draftId, signature, next);
      lastWritten.current = unchanged ? undefined : next;
      return;
    }
    if (pendingWrites.current === 0) conflictedWrite.current = false;
    pendingWrites.current += 1;
    persistence.current = persistence.current
      .then(async () => {
        if (unchanged) {
          if (
            lastWritten.current &&
            (await clearAskUserQuestionDraft(draftId, signature, revision.current, scope))
          ) {
            revision.current += 1;
            lastWritten.current = undefined;
          }
          return;
        }
        const result = await saveAskUserQuestionDraft(
          draftId,
          signature,
          next,
          revision.current,
          scope,
        );
        if (mountedRef.current) setStorageUnavailable(result.status === "unavailable");
        if (result.status === "conflict") {
          conflictedWrite.current = true;
          if (mountedRef.current) setHasConflict(true);
          return;
        }
        lastWritten.current = next;
        revision.current = result.version;
      })
      .finally(() => {
        pendingWrites.current -= 1;
        if (pendingWrites.current === 0 && mountedRef.current) syncDraft.current();
      });
  }, [
    applyDraft,
    draftId,
    draftQuestions,
    signature,
    initial,
    currentIndex,
    selections,
    customSelected,
    customInputs,
    sessionMentionsByKey,
    asyncSessionId,
    images,
    restoringAttachments,
    scope,
    stagedComments,
  ]);
  if (!current) return null;
  const currentKey = questionKey(current);
  const isFirst = currentIndex === 0;
  const isLast = currentIndex === questions.length - 1;

  const handleSingleSelect = (key: string, label: string) => {
    if (submittingRef.current) return;
    rememberCommentTarget(false);
    // Single-select mutex: clicking a real option clears the
    // custom row selection so the radio group exposes exactly one
    // chosen value.
    setSelections((prev) => ({ ...prev, [key]: label }));
    setCustomSelected((prev) => ({ ...prev, [key]: false }));
  };

  const handleCustomToggleSingle = (key: string) => {
    if (submittingRef.current) return;
    // Selecting the custom row clears the real-option selection
    // for the same single-select mutex reason.
    setCustomSelected((prev) => ({ ...prev, [key]: true }));
    setSelections((prev) => ({ ...prev, [key]: "" }));
  };

  const handleMultiToggle = (key: string, label: string) => {
    if (submittingRef.current) return;
    setSelections((prev) => {
      const selected = prev[key];
      const set = new Set(Array.isArray(selected) ? selected : []);
      if (set.has(label)) {
        set.delete(label);
      } else {
        set.add(label);
      }
      return { ...prev, [key]: Array.from(set) };
    });
  };

  const handleCustomToggleMulti = (key: string) => {
    if (submittingRef.current) return;
    if (customSelected[key]) rememberCommentTarget(false);
    setCustomSelected((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleCustomInput = (key: string, value: string | ChangeEvent<HTMLTextAreaElement>) => {
    if (submittingRef.current) return;
    const text = typeof value === "string" ? value : value.target.value;
    setClearedInputs((prev) => ({ ...prev, [key]: "" }));
    editRevisionRef.current[key] = (editRevisionRef.current[key] ?? 0) + 1;
    customInputsRef.current = { ...customInputsRef.current, [key]: text };
    setCustomInputs(customInputsRef.current);
    const target = typeof value === "string" ? editorInputRef.current : value.target;
    if (target)
      caretRef.current[key] = {
        start: target.selectionStart ?? text.length,
        end: target.selectionEnd ?? text.length,
      };
    // Typing implies intent to use the custom answer — auto-check
    // the custom radio/checkbox so the user doesn't have to click
    // twice. Clearing the text doesn't auto-uncheck (the user may
    // want to retype).
    if (text && !customSelected[key]) {
      const question = questions.find((q) => questionKey(q) === key);
      if (question && !question.multiSelect) {
        handleCustomToggleSingle(key);
      } else {
        setCustomSelected((prev) => ({ ...prev, [key]: true }));
      }
    }
  };

  // Every question needs at least one answer. Without this guard
  // the form submits half-filled answers and the LLM sees ``null``
  // for the missing slots.
  const firstUnansweredIndex = questions.findIndex((q) => {
    const key = questionKey(q);
    return !(
      answerForQuestion(
        q,
        selections[key] ?? "",
        customSelected[key] ?? false,
        customInputs[key] ?? "",
      ) !== null ||
      (asyncTarget !== undefined && (images[key]?.length ?? 0) > 0)
    );
  });
  const allAnswered = firstUnansweredIndex === -1;
  // Says which question keeps Submit disabled; it can be on another page.
  const firstUnanswered = questions[firstUnansweredIndex];
  const submitBlockedReason = restoringAttachments
    ? interfaceText("draftRestoringAttachments")
    : missingAttachments.length
      ? interfaceText("draftMissingAttachmentsAction")
      : firstUnanswered
        ? `Answer question ${firstUnansweredIndex + 1}${firstUnanswered.header ? ` (${firstUnanswered.header})` : ""} to submit`
        : undefined;

  const captureSubmission = (): QuestionSubmission => ({
    revision: revision.current,
    acknowledgeDraft: captureQuestionDraftAck(draftId, revision.current, scope, {
      draft: lastWritten.current,
    }),
  });

  const handleSubmit = async () => {
    if (submittingRef.current || restoringAttachments || missingAttachments.length > 0) return;
    if (scope) {
      submittingRef.current = true;
      const revisionBeforeSave = revision.current;
      const hasPendingWrite = pendingWrites.current > 0;
      try {
        await persistence.current;
        if (
          (hasPendingWrite && conflictedWrite.current) ||
          (!hasPendingWrite && revisionBeforeSave !== revision.current) ||
          JSON.stringify(scope) !== JSON.stringify(browserDraftScope())
        )
          return;
      } finally {
        submittingRef.current = false;
      }
    }
    const submitted = scope ? captureSubmission() : undefined;
    const finalAnswers: AskUserQuestionAnswers = {};
    for (const q of questions) {
      const key = questionKey(q);
      const answer = answerForQuestion(
        q,
        selections[key] ?? "",
        customSelected[key] ?? false,
        expandAnswerMentions(customInputs[key] ?? "", sessionMentionsByKey[key] ?? []),
      );
      if (answer === null && (!asyncTarget || !images[key]?.length)) return;
      finalAnswers[key] = answer ?? "";
    }
    if (!asyncTarget) {
      if (submitted) await onSubmit(finalAnswers, undefined, submitted);
      else await onSubmit(finalAnswers);
      return;
    }
    submittingRef.current = true;
    setSubmitting(true);
    setAttachmentError(null);
    try {
      const uploadImages = async (sessionId: string) => {
        const imageIds: Record<string, string[]> = {};
        for (const q of questions) {
          const key = questionKey(q);
          if (images[key]?.length) imageIds[key] = [];
        }
        await Promise.all(
          questions.map(async (q) => {
            const key = questionKey(q);
            const files = images[key] ?? [];
            if (files.length) {
              imageIds[key] = await Promise.all(
                files.map((file) => {
                  let bySession = uploadedFileIds.get(file);
                  if (bySession === undefined) {
                    bySession = new Map<string, Promise<string>>();
                    uploadedFileIds.set(file, bySession);
                  }
                  let pending = bySession.get(sessionId);
                  if (pending === undefined) {
                    const sessionCache = bySession;
                    pending = uploadFile(sessionId, file).then(
                      (uploaded) => uploaded.id,
                      (error) => {
                        if (sessionCache.get(sessionId) === pending) {
                          sessionCache.delete(sessionId);
                        }
                        throw error;
                      },
                    );
                    sessionCache.set(sessionId, pending);
                  }
                  return pending;
                }),
              );
            }
          }),
        );
        return imageIds;
      };
      const imageIds = await uploadImages(asyncTarget.sessionId);
      if (!mountedRef.current && !scope) return;
      if (JSON.stringify(scope) !== JSON.stringify(browserDraftScope())) return;
      const ids = [
        ...new Set(
          questions.flatMap((q) => {
            const key = questionKey(q);
            const customText = (customInputs[key] ?? "").trim();
            const answer = finalAnswers[key];
            if (
              !customSelected[key] ||
              !customText ||
              !(typeof answer === "string" ? answer === customText : answer.includes(customText))
            ) {
              return [];
            }
            return (stagedComments[key] ?? [])
              .filter(
                (block) =>
                  customText.includes(block.text) &&
                  block.files.every((file) => (images[key] ?? []).includes(file)),
              )
              .flatMap((block) => block.ids);
          }),
        ),
      ];
      const meta = {
        ...(Object.keys(imageIds).length ? { omnigent_question_images: imageIds } : {}),
        ...(ids.length ? { omnigent_comment_ids: ids } : {}),
      };
      // Delivery follows serialized metadata order, including numeric question keys.
      const counters: Record<TokenKind, number> = { image: 0, file: 0 };
      for (const key of Object.keys(imageIds)) {
        const labels = new Map<string, string>();
        for (const file of images[key] ?? []) {
          const label = labelOf(file);
          if (!label) continue;
          counters[label.kind] += 1;
          labels.set(tokenText(label), `[${label.kind} ${counters[label.kind]}]`);
        }
        if (!customSelected[key]) continue;
        const customText = (customInputs[key] ?? "").trim();
        const deliveredText = customText.replace(
          /\[(?:image|file) \d+\]/g,
          (token) => labels.get(token) ?? token,
        );
        const answer = finalAnswers[key];
        finalAnswers[key] = Array.isArray(answer)
          ? answer.map((value) => (value === customText ? deliveredText : value))
          : deliveredText;
      }
      const submission = submitted
        ? {
            ...submitted,
            ...(Object.keys(imageIds).length
              ? {
                  retarget: async (sessionId: string) => ({
                    ...meta,
                    omnigent_question_images: await uploadImages(sessionId),
                  }),
                }
              : {}),
          }
        : undefined;
      const answerMeta = Object.keys(meta).length ? meta : undefined;
      const accepted = await (submission
        ? onSubmit(finalAnswers, answerMeta, submission)
        : onSubmit(finalAnswers, answerMeta));
      if (accepted === false) {
        // A deleted upload can make resolve fail repeatedly. Keep other upload
        // IDs after transient failures so retry does not make duplicate files.
        await Promise.allSettled(
          questions.flatMap((q) => {
            const key = questionKey(q);
            return (images[key] ?? []).map(async (file, index) => {
              const fileId = imageIds[key]?.[index];
              if (!fileId) return;
              const cache = uploadedFileIds.get(file);
              const cached = cache?.get(asyncTarget.sessionId);
              if (
                cached &&
                (await cached) === fileId &&
                !(await isSessionUploadAvailable(asyncTarget.sessionId, fileId)) &&
                cache?.get(asyncTarget.sessionId) === cached
              ) {
                cache.delete(asyncTarget.sessionId);
              }
            });
          }),
        );
        setAttachmentError("Could not submit the answer. Try again.");
      } else {
        resolvedRef.current = true;
        clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
      }
    } catch (error) {
      setAttachmentError(
        error instanceof Error ? error.message : "Could not attach the file. Try again.",
      );
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) setSubmitting(false);
    }
  };

  // A keyboard-driven submit / cancel leaves the card first, so focus lands in
  // the composer instead of falling to <body> when the card unmounts.
  const submitAndLeave = () => {
    if (!asyncTarget) leaveQuestionCard(rootRef.current);
    void handleSubmit();
  };

  const reject = async () => {
    if (submittingRef.current) return;
    if (scope) {
      submittingRef.current = true;
      try {
        await persistence.current;
      } finally {
        submittingRef.current = false;
      }
      if (JSON.stringify(scope) !== JSON.stringify(browserDraftScope())) return;
    }
    const submitted = scope ? captureSubmission() : undefined;
    if (!asyncTarget) {
      if (submitted) onReject(submitted);
      else onReject();
      return;
    }
    submittingRef.current = true;
    setSubmitting(true);
    setAttachmentError(null);
    try {
      const accepted = await (submitted ? onReject(submitted) : onReject());
      if (accepted === false) setAttachmentError("Could not cancel the question. Try again.");
      else {
        resolvedRef.current = true;
        clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
      }
    } catch (error) {
      setAttachmentError(
        error instanceof Error ? error.message : "Could not cancel the question. Try again.",
      );
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) setSubmitting(false);
    }
  };

  const rejectAndLeave = () => {
    if (submittingRef.current) return;
    leaveQuestionCard(rootRef.current);
    void reject();
  };

  const abortAndLeave = () => {
    if (!onAbort || submittingRef.current) return;
    resolvedRef.current = true;
    if (asyncTarget) clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
    leaveQuestionCard(rootRef.current);
    onAbort();
  };

  const focusCustomInput = () => {
    rootRef.current
      ?.querySelector<HTMLTextAreaElement>('[data-testid="ask-user-question-custom-input"]')
      ?.focus();
  };

  const goToQuestion = (index: number, focusRoot: boolean) => {
    if (submittingRef.current) return;
    const question = questions[index];
    if (!question) return;
    // The fieldset is keyed by question, so the focused control unmounts with
    // it: move focus to the root, then seed the new question's highlight.
    if (focusRoot) rootRef.current?.focus({ preventScroll: true });
    if (canAddFiles) clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
    setCurrentIndex(index);
    const key = questionKey(question);
    setHighlight(
      initialHighlightFor(question, selections[key] ?? "", customSelected[key] ?? false),
    );
  };

  const selectHighlighted = () => {
    if (!current) return;
    const key = questionKey(current);
    if (highlight >= current.options.length) {
      const wasSelected = customSelected[key] ?? false;
      if (current.multiSelect) {
        handleCustomToggleMulti(key);
        if (!wasSelected) focusCustomInput();
      } else {
        handleCustomToggleSingle(key);
        focusCustomInput();
      }
      return;
    }
    const option = current.options[highlight];
    if (!option) return;
    if (current.multiSelect) handleMultiToggle(key, option.label);
    else handleSingleSelect(key, option.label);
  };

  const nextOrSubmit = () => {
    if (!isLast) {
      goToQuestion(currentIndex + 1, true);
      return;
    }
    if (allAnswered) {
      submitAndLeave();
      return;
    }
    goToQuestion(firstUnansweredIndex, true);
  };

  const handleCardKeyUp = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (e.key !== " " || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    // Native Space activation on a focused checkbox can fire on keyup; the
    // card owns that key whether or not "select" is bound.
    const target = e.target;
    if (
      target instanceof HTMLInputElement &&
      (target.type === "radio" || target.type === "checkbox")
    ) {
      e.preventDefault();
    }
  };

  const handleCardKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (submittingRef.current) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    if (e.defaultPrevented || e.nativeEvent.isComposing || isKeyOwningOverlayOpen(rootRef.current))
      return;
    const isCustomInput =
      e.target instanceof HTMLTextAreaElement ||
      (e.target instanceof Element && composerTargetOf(e.target) !== null);
    const isButtonLike = e.target instanceof Element && e.target.closest("button, a") !== null;
    const inCardBody =
      e.target instanceof Element && e.target.closest("[data-card-body-capped]") !== null;
    const isOptionInput =
      e.target instanceof HTMLInputElement &&
      (e.target.type === "radio" || e.target.type === "checkbox");
    const plain = !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey;

    // Native defaults on option inputs belong to the card, independent of
    // bindings: arrows must not move a radio, and Space must not toggle one.
    if (isOptionInput && plain && (e.key === " " || e.key.startsWith("Arrow"))) {
      e.preventDefault();
    }
    // Plain Enter neither advances nor submits from the navigation buttons
    // unless the user bound plain Enter to a card action.
    const onAdvanceButton =
      e.target instanceof Element &&
      e.target.closest(
        '[data-testid="ask-user-question-prev"], [data-testid="ask-user-question-next"], [data-testid="ask-user-question-submit"]',
      ) !== null;
    if (onAdvanceButton && plain && e.key === "Enter" && !plainEnterIsBoundToCardAction()) {
      e.preventDefault();
    }

    const actionId = CARD_ACTION_IDS.find((id) => eventMatchesShortcutAction(e, id));
    if (!actionId) return;
    // The custom text box keeps its own keys: Enter is a newline unless the
    // next/submit action claims it; Esc returns to the options.
    if (
      isCustomInput &&
      actionId !== "questionCardNextOrSubmit" &&
      actionId !== "questionCardLeave"
    ) {
      return;
    }
    // Space on a button stays native activation.
    if (isButtonLike && actionId === "questionCardSelectOption") return;
    // Focused body scrollers, code actions and links keep their own keys. Only Leave applies.
    if (inCardBody && actionId !== "questionCardLeave") return;

    e.preventDefault();
    e.stopPropagation();
    if (
      e.nativeEvent.repeat &&
      (actionId === "questionCardNextOrSubmit" ||
        actionId === "questionCardNextQuestion" ||
        actionId === "questionCardPreviousQuestion")
    ) {
      return;
    }

    switch (actionId) {
      // Single-select: moving to a row selects it (custom row included).
      // Multi-select: the arrows only move the highlight; Space confirms.
      case "questionCardPreviousOption": {
        const next = Math.max(0, highlight - 1);
        setHighlight(next);
        if (!current.multiSelect) {
          const option = current.options[next];
          if (option) handleSingleSelect(currentKey, option.label);
          else handleCustomToggleSingle(currentKey);
        }
        return;
      }
      case "questionCardNextOption": {
        const next = Math.min(current.options.length, highlight + 1);
        setHighlight(next);
        if (!current.multiSelect) {
          const option = current.options[next];
          if (option) handleSingleSelect(currentKey, option.label);
          else handleCustomToggleSingle(currentKey);
        }
        return;
      }
      case "questionCardSelectOption":
        selectHighlighted();
        return;
      case "questionCardNextOrSubmit":
        nextOrSubmit();
        return;
      case "questionCardPreviousQuestion":
        goToQuestion(currentIndex - 1, true);
        return;
      case "questionCardNextQuestion":
        goToQuestion(currentIndex + 1, true);
        return;
      case "questionCardLeave":
        if (isCustomInput) {
          setHighlight(current.options.length);
          rootRef.current?.focus({ preventScroll: true });
        } else {
          leaveQuestionCard(rootRef.current);
        }
        return;
      case "questionCardCancel":
        rejectAndLeave();
        return;
      case "questionCardCancelAndInterrupt":
        abortAndLeave();
        return;
    }
  };

  // Selected labels drive the preview render. Only PREDEFINED
  // options contribute previews — the custom row has no preview
  // to show. Single-select: 0 or 1 selected option (custom doesn't
  // contribute). Multi-select: 0 to N selected options.
  const selectedLabels: string[] = current.multiSelect
    ? Array.isArray(selections[currentKey])
      ? (selections[currentKey] as string[])
      : []
    : !customSelected[currentKey] &&
        typeof selections[currentKey] === "string" &&
        selections[currentKey]
      ? [selections[currentKey] as string]
      : [];
  const previewsToShow = current.options.filter(
    (opt) => selectedLabels.includes(opt.label) && opt.preview,
  );

  const allowCustomInput = current.isOther !== false;
  const groupName = `${formId}-${currentKey}`;
  const customRowId = `${groupName}__custom`;
  const customRowChecked = customSelected[currentKey] ?? false;
  const customRowValue = customInputs[currentKey] ?? "";
  const canRestore = !customRowValue && !!clearedInputs[currentKey];
  const clearLabel = canRestore ? "Restore answer" : "Clear answer";

  const renderCustomTextarea = (mentions?: AnswerMentions) => (
    <textarea
      ref={(element) => {
        customInputRef.current = element;
        if (mentions) editorInputRef.current = element;
      }}
      rows={1}
      placeholder="Type something"
      value={customRowValue}
      onChange={(e) => {
        mentions?.browser.noteTextChange(e);
        handleCustomInput(currentKey, e);
        rememberTextareaCaret(e.currentTarget);
      }}
      onFocus={(event) => {
        rememberTextareaCaret(event.currentTarget);
        if (asyncTarget) {
          rememberCommentTarget();
          setFocusedText(event.currentTarget);
        }
        setHighlight(current.options.length);
        if (pendingCaretRef.current?.key === currentKey) return;
        caretRef.current[currentKey] = {
          start: event.currentTarget.selectionStart,
          end: event.currentTarget.selectionEnd,
        };
      }}
      onBlur={(event) => {
        rememberTextareaCaret(event.currentTarget);
        setFocusedText(null);
      }}
      onSelect={(event) => {
        rememberTextareaCaret(event.currentTarget);
        if (pendingCaretRef.current?.key === currentKey) return;
        caretRef.current[currentKey] = {
          start: event.currentTarget.selectionStart,
          end: event.currentTarget.selectionEnd,
        };
      }}
      onKeyDown={
        asyncTarget
          ? (event) => {
              if (
                submittingRef.current ||
                (event.key !== "Backspace" && event.key !== "Delete") ||
                event.ctrlKey ||
                event.metaKey ||
                event.altKey ||
                event.shiftKey ||
                event.currentTarget.selectionStart !== event.currentTarget.selectionEnd
              )
                return;
              const edit = deleteTokenAt(
                event.currentTarget,
                event.currentTarget.value,
                event.currentTarget.selectionStart,
                event.key,
                imagesRef.current[currentKey] ?? [],
              );
              if (edit) {
                event.preventDefault();
                commitCustomText(currentKey, edit.text, edit.caret);
              }
            }
          : undefined
      }
      onPaste={
        asyncTarget
          ? (event) => {
              const pasted = clipboardFiles(event.clipboardData);
              if (pasted.length) {
                event.preventDefault();
                addAttachments(currentKey, pasted);
              }
            }
          : undefined
      }
      data-testid="ask-user-question-custom-input"
      aria-label="Custom answer"
      className="mobile-touch-target mobile-app:min-w-0 mobile-app:py-3 field-sizing-content flex-1 resize-none bg-transparent text-ui placeholder:text-muted-foreground focus:outline-none"
    />
  );

  const renderBody = () => (
    <div
      ref={bindRoot}
      tabIndex={-1}
      data-question-card
      data-ask-user-question-form=""
      data-file-drop-active={isDragActive ? "true" : undefined}
      className={cn(
        "flex flex-col gap-2 text-foreground",
        isDragActive && "rounded-md ring-2 ring-ring/60",
      )}
      data-testid="ask-user-question-form"
      onKeyDown={handleCardKeyDown}
      onKeyUp={handleCardKeyUp}
      onFocus={() => setKeyboardActive(true)}
      onBlur={(e: FocusEvent<HTMLDivElement>) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setKeyboardActive(false);
      }}
    >
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <span data-testid="ask-user-question-progress">
          Question {currentIndex + 1} of {questions.length}:
        </span>
        {current.header && (
          <span className="text-muted-foreground text-sm rounded bg-muted px-1.5 py-0.5">
            {current.header}
          </span>
        )}
      </div>

      {context && (
        <div
          className="border-b border-border-strong pb-3 mb-1 text-ui text-foreground"
          data-testid="ask-user-question-context"
        >
          <CollapsibleCardBody
            size="question"
            dialogTitle={interfaceText("cardBodyQuestionContextTitle")}
            copyText={context}
          >
            <FilePathAwareMessageResponse
              sendCodeBlocks={codeBlockActions}
              allowShellCommands={codeBlockActions}
            >
              {context}
            </FilePathAwareMessageResponse>
          </CollapsibleCardBody>
        </div>
      )}

      {storageUnavailable && <p role="status">{interfaceText("draftStorageUnavailable")}</p>}
      {missingAttachments.length > 0 && (
        <div role="status" className="flex items-center gap-2">
          <span>
            {interfaceText("draftMissingAttachments", { files: missingAttachments.join(", ") })}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => setMissingAttachments([])}
          >
            {interfaceText("draftRemoveMissingAttachments")}
          </Button>
        </div>
      )}
      {previousAnswers && (
        <details className="text-sm">
          <summary>{interfaceText("draftPreviousAnswers")}</summary>
          <pre className="whitespace-pre-wrap">
            {Object.entries(previousAnswers.selections)
              .map(
                ([key, selection]) =>
                  `${key}\n${[...[selection].flat().filter(Boolean), previousAnswers.customInputs[key]].filter(Boolean).join("\n")}`,
              )
              .join("\n\n")}
          </pre>
        </details>
      )}
      {hasConflict && scope && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => {
            const saved = getQuestionDraftConflict(scope, draftId);
            if (saved?.signature === signature) applyDraft(saved.draft);
            removeQuestionDraftConflict(scope, draftId);
            setHasConflict(false);
          }}
        >
          {interfaceText("draftRestoreTab")}
        </Button>
      )}

      <fieldset
        key={currentKey}
        ref={questionSectionRef}
        aria-label={current.question}
        disabled={submitting || restoringAttachments}
        className="mb-2 flex min-w-0 flex-col gap-2 scroll-mt-[var(--chat-header-fade-end,0px)]"
        data-testid="ask-user-question-section"
        onKeyDown={(event) => {
          if (!event.key.startsWith("Arrow")) return;
          radioArrowKeyRef.current = true;
          // The radio changes in this keydown's default action, before the timeout runs.
          setTimeout(() => {
            radioArrowKeyRef.current = false;
          });
        }}
      >
        <CollapsibleCardBody
          size="question"
          className="mb-2 text-ui font-medium text-foreground"
          dialogTitle={interfaceText("cardBodyQuestionTitle")}
          copyText={current.question}
        >
          <div className="whitespace-pre-wrap wrap-anywhere">{current.question}</div>
        </CollapsibleCardBody>
        <div className="flex flex-col gap-2">
          {current.options.map((opt, index) => {
            const inputId = `${groupName}-${opt.label}`;
            const rowClassName =
              "flex min-w-0 max-w-full flex-1 items-start gap-2 cursor-pointer mobile-touch-target mobile-app:grid mobile-app:grid-cols-[44px_minmax(0,1fr)] mobile-app:items-center rounded-sm text-ui text-foreground data-[highlighted=true]:bg-muted data-[highlighted=true]:ring-1 data-[highlighted=true]:ring-ring/60";
            const rowHighlighted = keyboardActive && highlight === index ? true : undefined;
            const hasLongDescription = Boolean(
              opt.description && isLongOptionDescription(opt.description),
            );
            const descId = hasLongDescription
              ? `${formId}-q${currentIndex}-opt${index}-desc`
              : undefined;
            const longDescriptionBlock =
              hasLongDescription && opt.description ? (
                <div id={descId} className="min-w-0 max-w-full pl-6">
                  <CollapsibleCardBody
                    size="compact"
                    dialogTitle={opt.label || interfaceText("cardBodyOptionTitle")}
                    copyText={opt.description}
                  >
                    <span className="min-w-0 text-muted-foreground text-sm whitespace-pre-wrap break-words wrap-anywhere">
                      {opt.description}
                    </span>
                  </CollapsibleCardBody>
                </div>
              ) : null;
            const isMulti = Boolean(current.multiSelect);
            const sel = selections[currentKey];
            const checked = isMulti
              ? Array.isArray(sel) && sel.includes(opt.label)
              : sel === opt.label && !customSelected[currentKey];
            const labelNode = (
              <label htmlFor={inputId} data-highlighted={rowHighlighted} className={rowClassName}>
                <input
                  type={isMulti ? "checkbox" : "radio"}
                  id={inputId}
                  name={groupName}
                  value={opt.label}
                  checked={checked}
                  aria-describedby={descId}
                  onChange={() =>
                    isMulti
                      ? handleMultiToggle(currentKey, opt.label)
                      : handleSingleSelect(currentKey, opt.label)
                  }
                  onFocus={() => setHighlight(index)}
                  className="mt-1 mobile-app:mt-0 mobile-app:justify-self-center"
                />
                <span className="flex min-w-0 flex-col wrap-anywhere">
                  <span className="min-w-0">{opt.label}</span>
                  {opt.description && !hasLongDescription && (
                    <span className="min-w-0 text-muted-foreground text-sm">{opt.description}</span>
                  )}
                </span>
              </label>
            );
            return hasLongDescription ? (
              <div key={opt.label} className="flex min-w-0 flex-col gap-1">
                <div className="flex min-w-0 items-start gap-2">{labelNode}</div>
                {longDescriptionBlock}
              </div>
            ) : (
              <div key={opt.label} className="flex min-w-0 items-start gap-2">
                {labelNode}
              </div>
            );
          })}
          {allowCustomInput && (
            <>
              {/* Custom-input row — visually "one more option" with a
              matching radio/checkbox prefix, so the user picks
              between predefined options and free-form input the
              same way. */}
              <div
                data-highlighted={
                  keyboardActive && highlight === current.options.length ? true : undefined
                }
                className="flex items-start gap-2 mobile-app:grid mobile-app:grid-cols-[44px_minmax(0,1fr)] mobile-app:items-center rounded-sm text-ui text-foreground data-[highlighted=true]:bg-muted data-[highlighted=true]:ring-1 data-[highlighted=true]:ring-ring/60"
              >
                <label
                  htmlFor={customRowId}
                  className="flex shrink-0 cursor-pointer mobile-touch-target mobile-app:items-center mobile-app:justify-center"
                >
                  <input
                    type={current.multiSelect ? "checkbox" : "radio"}
                    id={customRowId}
                    name={current.multiSelect ? undefined : groupName}
                    checked={customRowChecked}
                    onChange={() => {
                      if (current.multiSelect) handleCustomToggleMulti(currentKey);
                      else handleCustomToggleSingle(currentKey);
                      if (!customRowChecked && !radioArrowKeyRef.current) {
                        (customInputRef.current ?? editorInputRef.current)?.focus();
                      }
                    }}
                    onFocus={() => setHighlight(current.options.length)}
                    aria-label="Select custom answer"
                    className="mt-1 mobile-app:mt-0"
                    data-testid="ask-user-question-custom-toggle"
                  />
                </label>
                {nativeAnswer ? (
                  renderCustomTextarea()
                ) : (
                  <AnswerMentionScope
                    key={currentKey}
                    currentKey={currentKey}
                    customText={customRowValue}
                    onCustomTextChange={(text) => handleCustomInput(currentKey, text)}
                    initialSessions={sessionMentionsByKey[currentKey] ?? []}
                    onSessionsChange={setSessionMentionsByKey}
                    isMobile={isMobileViewport}
                    inputRef={editorInputRef}
                  >
                    {(mentions) =>
                      useRichEditor ? (
                        <AskUserQuestionAnswerEditor
                          inputRef={editorInputRef}
                          value={customRowValue}
                          onValueChange={(text) => handleCustomInput(currentKey, text)}
                          mentions={mentions}
                        />
                      ) : (
                        renderCustomTextarea(mentions)
                      )
                    }
                  </AnswerMentionScope>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2 pl-6">
                <Button
                  type="button"
                  size="icon-sm"
                  variant="ghost"
                  aria-label={clearLabel}
                  title={clearLabel}
                  disabled={submitting || (!customRowValue && !canRestore)}
                  onClick={() => {
                    const restored = canRestore ? clearedInputs[currentKey]! : "";
                    commitCustomText(currentKey, restored, restored.length);
                    if (!canRestore)
                      setClearedInputs((prev) => ({ ...prev, [currentKey]: customRowValue }));
                    (customInputRef.current ?? editorInputRef.current)?.focus({
                      preventScroll: true,
                    });
                  }}
                >
                  {canRestore ? (
                    <Undo2Icon className="size-3.5" />
                  ) : (
                    <EraserIcon className="size-3.5" />
                  )}
                </Button>
                {!current.isSecret && !useRichEditor && (
                  <QuestionDictationControls
                    key={currentKey}
                    inputRef={customInputRef}
                    getText={() => customInputsRef.current[currentKey] ?? ""}
                    getRevision={() => editRevisionRef.current[currentKey] ?? 0}
                    getSelection={() =>
                      caretRef.current[currentKey] ?? {
                        start: customRowValue.length,
                        end: customRowValue.length,
                      }
                    }
                    onChange={(text, caret) => {
                      if (submittingRef.current) return;
                      commitCustomText(currentKey, text, caret);
                      setCustomSelected((prev) => ({ ...prev, [currentKey]: true }));
                      if (!current.multiSelect)
                        setSelections((prev) => ({ ...prev, [currentKey]: "" }));
                    }}
                    disabled={submitting}
                  />
                )}
                {canAddFiles && (
                  <TooltipProvider>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          aria-label="Add file"
                          type="button"
                          size="icon-sm"
                          variant="outline"
                          onClick={() => fileInputRef.current?.click()}
                        >
                          <PaperclipIcon className="size-3.5" />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Add file</TooltipContent>
                    </Tooltip>
                  </TooltipProvider>
                )}
              </div>
              {asyncTarget && (
                <div className="flex flex-col gap-2 pl-6">
                  {canAddFiles && (
                    <input
                      ref={fileInputRef}
                      type="file"
                      accept={attachmentAccept(attachmentPolicy)}
                      multiple
                      className="sr-only"
                      aria-label="Choose answer files"
                      onChange={(event) => {
                        addAttachments(currentKey, Array.from(event.currentTarget.files ?? []));
                        event.currentTarget.value = "";
                      }}
                    />
                  )}
                  <ComposerAttachments
                    files={images[currentKey] ?? []}
                    onRemove={(index) => {
                      if (submittingRef.current) return;
                      const files = imagesRef.current[currentKey] ?? [];
                      const removed = files[index];
                      if (!removed) return;
                      const remaining = files.filter((_, i) => i !== index);
                      const text = customInputsRef.current[currentKey] ?? "";
                      const caret = caretRef.current[currentKey]?.start ?? text.length;
                      const strippedPrefix = removeTokens(
                        { quotes: [], text: text.slice(0, caret) },
                        removed,
                      );
                      const stripped = removeTokens({ quotes: [], text }, removed);
                      const compacted = compactLabels(stripped, remaining);
                      commitCustomText(
                        currentKey,
                        compacted.text,
                        Math.min(strippedPrefix.text.length, compacted.text.length),
                      );
                      const nextImages = { ...imagesRef.current, [currentKey]: remaining };
                      imagesRef.current = nextImages;
                      setImages(nextImages);
                      setAttachmentError(null);
                    }}
                  />
                  {attachmentError && (
                    <p role="alert" className="text-sm text-destructive">
                      {attachmentError}
                    </p>
                  )}
                </div>
              )}
            </>
          )}
        </div>
        {previewsToShow.length > 0 && (
          <div className="flex flex-col gap-1" data-testid="ask-user-question-previews">
            {previewsToShow.map((opt) => (
              <CollapsibleCardBody key={opt.label} dialogTitle={opt.label} copyText={opt.preview}>
                <pre className="overflow-x-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap">
                  {opt.preview}
                </pre>
              </CollapsibleCardBody>
            ))}
          </div>
        )}
      </fieldset>

      {/* Keyboard-activated buttons (click detail 0) keep focus continuity;
          a mouse click leaves focus alone (touch devices would raise the
          keyboard). */}
      <div ref={questionActionsRef} className="flex flex-wrap items-center gap-2">
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="Previous question"
                size="icon-sm"
                variant="outline"
                onClick={(event) => goToQuestion(currentIndex - 1, event.detail === 0)}
                disabled={isFirst || submitting}
                className="mobile-touch-target mobile-app:whitespace-normal"
                data-testid="ask-user-question-prev"
                componentId="question.prev"
              >
                <ChevronLeftIcon className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Previous question</TooltipContent>
          </Tooltip>
        </TooltipProvider>
        {!isLast && (
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  aria-label="Next question"
                  size="icon-sm"
                  variant="outline"
                  onClick={(event) => goToQuestion(currentIndex + 1, event.detail === 0)}
                  disabled={submitting}
                  className="mobile-touch-target mobile-app:whitespace-normal"
                  data-testid="ask-user-question-next"
                  componentId="question.next"
                >
                  <ChevronRightIcon className="size-3.5" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Next question</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        )}
        {isLast && (
          <DisabledActionTooltip reason={submitBlockedReason} label="Submit">
            <Button
              size="sm"
              onClick={(event) => void (event.detail === 0 ? submitAndLeave() : handleSubmit())}
              disabled={
                !allAnswered || submitting || restoringAttachments || missingAttachments.length > 0
              }
              className="mobile-touch-target mobile-app:h-auto mobile-app:whitespace-normal"
              data-testid="ask-user-question-submit"
              componentId="question.submit"
            >
              <CheckIcon className="mr-1 size-3.5" />
              Submit
            </Button>
          </DisabledActionTooltip>
        )}
        <Button
          size="sm"
          variant="outline"
          onClick={(event) => {
            if (submittingRef.current) return;
            if (event.detail === 0) rejectAndLeave();
            else void reject();
          }}
          disabled={submitting}
          className="ml-auto mobile-touch-target mobile-app:h-auto mobile-app:whitespace-normal"
          componentId="question.cancel"
        >
          <XIcon className="mr-1 size-3.5" />
          Cancel
        </Button>
        {onAbort && (
          <Button
            size="sm"
            variant="outline"
            onClick={(event) => {
              if (submittingRef.current) return;
              if (event.detail === 0) abortAndLeave();
              else {
                resolvedRef.current = true;
                if (asyncTarget)
                  clearQuestionCardInputTarget(asyncTarget.sessionId, asyncTarget.cardId);
                onAbort();
              }
            }}
            disabled={submitting}
            data-testid="ask-user-question-abort"
            componentId="question.abort"
            aria-label="Cancel & interrupt"
            title="Cancel & interrupt"
          >
            <SquareIcon className="mr-1 size-3.5" />
            {/* Phone widths show the short label; the accessible name stays
                the full one (aria-label above). */}
            <span className="max-sm:hidden">Cancel &amp; interrupt</span>
            <span className="sm:hidden">Interrupt</span>
          </Button>
        )}
      </div>
    </div>
  );
  return renderBody();
}
