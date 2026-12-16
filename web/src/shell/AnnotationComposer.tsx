// Owner-UI note box for element annotation (design delta K1): the frame only
// reports the pick, so the note is typed here and never in the page's realm.
// Rendered over the preview while a pick is pending; on a phone-sized window, or
// in a preview too narrow for it to float, it docks to the bottom as a bar.

import {
  type KeyboardEvent,
  type RefObject,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { QuestionDictationControls } from "@/components/QuestionDictationControls";
import { shortcutText, useShortcutHint } from "@/components/KeyboardShortcut";
import {
  eventMatchesShortcutAction,
  isPlainEnter,
  isShortcutActionEnabled,
  ownsShortcutKey,
  resolveShortcutBindings,
} from "@/lib/keyboardShortcutPreferences";
import { commentDelivery } from "@/lib/commentDelivery";
import { cn } from "@/lib/utils";
import type { AnnotationSubmitAction } from "./annotate/useAnnotationSubmit";

export interface AnnotationComposerProps {
  /** Full element/region label, shown on one truncated mono line. */
  label: string;
  /** The picked rect (or region box) in the frame's viewport CSS px. */
  viewportRect: { x: number; y: number; w: number; h: number };
  /** The preview container the composer is absolutely positioned inside. */
  previewRef: RefObject<HTMLDivElement | null>;
  /** The frame the picked rect belongs to; null when the rect is relative to the preview. */
  iframe: HTMLIFrameElement | null;
  onSubmit: (note: string, action: AnnotationSubmitAction) => void;
  onCancel: () => void;
}

const COMPOSER_GAP = 8;

export const ANNOTATION_SHORTCUT_INPUT_ATTRIBUTE = "data-annotation-shortcut-input";

/** Windows narrower than this (phones) dock the box to the preview's bottom edge. */
export const ANNOTATION_DOCK_MAX_WIDTH = 640;
/** The floating box (w-80) plus its gaps; a narrower preview docks it instead of clipping it. */
const FLOAT_MIN_PREVIEW_WIDTH = 320 + 2 * COMPOSER_GAP;

type ComposerLayout = { docked: true } | { docked: false; left: number; top: number };

/** Below the target, flipped above near the bottom, clamped inside the preview. */
export function annotationComposerPosition(input: {
  previewWidth: number;
  previewHeight: number;
  originX: number;
  originY: number;
  target: { x: number; y: number; w: number; h: number };
  composerWidth: number;
  composerHeight: number;
}): { left: number; top: number } {
  const targetLeft = input.originX + input.target.x;
  const targetTop = input.originY + input.target.y;
  const below = targetTop + input.target.h + COMPOSER_GAP;
  const flipped = below + input.composerHeight > input.previewHeight - COMPOSER_GAP;
  const top = flipped ? targetTop - input.composerHeight - COMPOSER_GAP : below;
  return {
    left: Math.max(
      COMPOSER_GAP,
      Math.min(targetLeft, input.previewWidth - input.composerWidth - COMPOSER_GAP),
    ),
    top: Math.max(
      COMPOSER_GAP,
      Math.min(top, input.previewHeight - input.composerHeight - COMPOSER_GAP),
    ),
  };
}

export function AnnotationComposer({
  label,
  viewportRect,
  previewRef,
  iframe,
  onSubmit,
  onCancel,
}: AnnotationComposerProps) {
  const composerRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [note, setNote] = useState("");
  const [layout, setLayout] = useState<ComposerLayout | null>(null);
  // While a dictation take is live its keys commit or discard the take, so the
  // box's own keys and buttons stand down.
  const [listening, setListening] = useState(false);
  const insert = commentDelivery.use() === "cursor";
  const stackShortcut = useShortcutHint("stackComment");
  const sendsOnEnter =
    !isShortcutActionEnabled("stackComment") ||
    !resolveShortcutBindings("stackComment").some(
      ({ code, modifiers }) => code === "Enter" && modifiers.length === 0,
    );
  const noteRef = useRef(note);
  noteRef.current = note;
  const revisionRef = useRef(0);
  const pendingCaretRef = useRef<number | null>(null);

  const measure = useCallback(() => {
    const composer = composerRef.current;
    const preview = previewRef.current;
    if (!composer || !preview) return;
    const previewRect = preview.getBoundingClientRect();
    if (
      window.innerWidth < ANNOTATION_DOCK_MAX_WIDTH ||
      previewRect.width < FLOAT_MIN_PREVIEW_WIDTH
    ) {
      setLayout({ docked: true });
      return;
    }
    const iframeRect = iframe?.getBoundingClientRect() ?? previewRect;
    const composerRect = composer.getBoundingClientRect();
    setLayout({
      docked: false,
      ...annotationComposerPosition({
        previewWidth: previewRect.width,
        previewHeight: previewRect.height,
        originX: iframeRect.left - previewRect.left,
        originY: iframeRect.top - previewRect.top,
        target: viewportRect,
        composerWidth: composerRect.width,
        composerHeight: composerRect.height,
      }),
    });
  }, [iframe, previewRef, viewportRect]);

  // The box stays hidden until measured; the effect (not layout) because the
  // preview container's ref is attached after this child's layout pass.
  // A preview in another document (the Browser pane's overlay) is observed from its own window.
  useEffect(() => {
    measure();
    window.addEventListener("resize", measure);
    const preview = previewRef.current;
    const view = (preview?.ownerDocument.defaultView ?? null) as typeof globalThis | null;
    const Observer = view?.ResizeObserver ?? globalThis.ResizeObserver;
    const observer = preview && Observer ? new Observer(measure) : null;
    if (preview) observer?.observe(preview);
    return () => {
      window.removeEventListener("resize", measure);
      observer?.disconnect();
    };
  }, [measure, previewRef]);

  // Focus only once the box is visible: a visibility:hidden element is not
  // focusable. The guard keeps a later resize from stealing focus back.
  const focusedRef = useRef(false);
  useEffect(() => {
    if (!layout || focusedRef.current) return;
    focusedRef.current = true;
    textareaRef.current?.focus();
  }, [layout]);

  // Put the caret after dictated text once React has rendered it.
  useEffect(() => {
    const caret = pendingCaretRef.current;
    if (caret === null) return;
    pendingCaretRef.current = null;
    textareaRef.current?.setSelectionRange(caret, caret);
  }, [note]);

  // Escape from any control in the box cancels it, so it never reaches the
  // panel's own Escape (close the tab).
  const handleBoxKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Escape") return;
    // A live take owns Escape; one it lets through (held, modified) is only kept.
    event.preventDefault();
    if (!listening) onCancel();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (listening || !ownsShortcutKey(event.nativeEvent)) return;
    const stack = !insert && eventMatchesShortcutAction(event, "stackComment");
    if (!stack && !isPlainEnter(event)) return;
    event.preventDefault();
    event.stopPropagation();
    onSubmit(note, insert ? "insert" : stack ? "stack" : "send");
  };

  const docked = layout?.docked === true;
  const buttonClass = cn(
    "rounded-md border border-border px-2.5 py-1 text-sm font-medium text-foreground shadow-md transition-colors disabled:opacity-50",
    docked && "min-h-9 px-3",
  );

  return (
    <div
      ref={composerRef}
      data-testid="annotation-composer"
      data-docked={docked ? "true" : undefined}
      onKeyDown={handleBoxKeyDown}
      className={cn(
        "absolute z-50 flex flex-col gap-2 border border-border bg-popover p-3 text-sm text-foreground shadow-md backdrop-blur-xl backdrop-saturate-150",
        docked ? "inset-x-0 bottom-0 rounded-t-lg border-x-0 border-b-0" : "w-80 rounded-lg",
      )}
      style={
        layout
          ? layout.docked
            ? undefined
            : { left: layout.left, top: layout.top }
          : { left: 0, top: 0, visibility: "hidden" }
      }
    >
      <div className="truncate font-mono text-xs text-muted-foreground" title={label}>
        {label}
      </div>
      <textarea
        data-owns-command-enter
        {...{ [ANNOTATION_SHORTCUT_INPUT_ATTRIBUTE]: "" }}
        ref={textareaRef}
        rows={docked ? 2 : 3}
        aria-label="What should change?"
        placeholder="What should change?"
        value={note}
        onChange={(event) => {
          revisionRef.current += 1;
          setNote(event.target.value);
        }}
        onKeyDown={handleKeyDown}
        className="w-full resize-none rounded-md border border-border bg-transparent px-2 py-1.5 text-sm text-foreground outline-none placeholder:text-muted-foreground focus:border-ring"
      />
      <div className="flex items-center justify-end gap-2">
        <div className="mr-auto min-w-0">
          <QuestionDictationControls
            inputRef={textareaRef}
            questionCard={false}
            onListeningChange={setListening}
            getText={() => noteRef.current}
            getRevision={() => revisionRef.current}
            getSelection={() => {
              const field = textareaRef.current;
              const end = noteRef.current.length;
              return { start: field?.selectionStart ?? end, end: field?.selectionEnd ?? end };
            }}
            onChange={(text, caret) => {
              revisionRef.current += 1;
              pendingCaretRef.current = caret;
              setNote(text);
            }}
          />
        </div>
        <button
          type="button"
          disabled={listening}
          hidden={insert}
          aria-keyshortcuts={insert ? undefined : stackShortcut.aria}
          className={cn(buttonClass, "bg-popover hover:bg-secondary")}
          onClick={() => onSubmit(note, "stack")}
        >
          Stack{stackShortcut.keys.length > 0 && ` ${shortcutText(stackShortcut.keys)}`}
        </button>
        <button
          type="button"
          disabled={listening}
          aria-keyshortcuts={insert || sendsOnEnter ? "Enter" : undefined}
          className={cn(buttonClass, "bg-secondary hover:bg-secondary/80")}
          onClick={() => onSubmit(note, insert ? "insert" : "send")}
        >
          {insert ? "Insert" : "Send"}
          {(insert || sendsOnEnter) && " ↵"}
        </button>
      </div>
    </div>
  );
}
