import { type RefObject, useEffect, useRef, useState } from "react";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import {
  editDiff,
  mapSpanThroughEdit,
  shiftCaretAcrossReplacement,
  type Span,
} from "@/lib/dictationSpans";

interface Take {
  before: string;
  after: string;
  replaced: string;
  segments: string[];
  spans: (Span | null)[];
  expected: string;
  revision: number;
  edited: boolean;
}

function joinTakeText(segments: string[]): string {
  return segments.filter(Boolean).join(" ");
}

/** Old spans of non-empty segments inside `before + join + after`. */
function segmentSpans(take: Take): (Span | null)[] {
  let cursor = take.before.length;
  let seen = false;
  return take.segments.map((segment) => {
    if (!segment) return null;
    if (seen) cursor += 1;
    const start = cursor;
    cursor += segment.length;
    seen = true;
    return { start, length: segment.length };
  });
}

interface Props {
  inputRef: RefObject<HTMLTextAreaElement | null>;
  getText: () => string;
  getRevision: () => number;
  getSelection: () => { start: number; end: number };
  onChange: (text: string, caret: number) => void;
  disabled?: boolean;
  /** Question-card key handling and system-dictation note; off for a plain note box. */
  questionCard?: boolean;
  /** Called when a take starts or stops listening. */
  onListeningChange?: (listening: boolean) => void;
}

/** Mounted per question so a finalized take cannot migrate to another answer. */
export function QuestionDictationControls({
  inputRef,
  getText,
  getRevision,
  getSelection,
  onChange,
  disabled,
  questionCard = true,
  onListeningChange,
}: Props) {
  const takeRef = useRef<Take | null>(null);
  const aliveRef = useRef(true);
  const [notice, setNotice] = useState("");
  const [interim, setInterim] = useState("");

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 4000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const apply = (take: Take, text: string) => {
    const value = take.before + text + take.after;
    onChange(value, take.before.length + text.length);
    return value;
  };
  const matches = (take: Take) =>
    !take.edited && getText() === take.expected && getRevision() === take.revision;

  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <ComposerMicButton
        inputRef={inputRef}
        questionCard={questionCard}
        onListeningChange={onListeningChange}
        disabled={disabled}
        className="!size-7"
        onVoiceStart={() => {
          setNotice("");
          setInterim("");
          const value = getText();
          const { start, end } = getSelection();
          takeRef.current = {
            before: value.slice(0, start),
            after: value.slice(end),
            replaced: value.slice(start, end),
            segments: [],
            spans: [],
            expected: value,
            revision: getRevision(),
            edited: false,
          };
        }}
        onInterim={(partial) => {
          const take = takeRef.current;
          if (!aliveRef.current || !take) return;
          if (!matches(take)) return;
          setInterim(partial);
        }}
        onTranscript={(text) => {
          const take = takeRef.current;
          if (!aliveRef.current || !take) return;
          if (!matches(take)) {
            setInterim("");
            setNotice("Draft changed; stop and start a new take to continue.");
            return;
          }
          setInterim("");
          take.segments.push(text);
          take.expected = apply(take, joinTakeText(take.segments));
          take.spans = segmentSpans(take);
          take.revision = getRevision();
        }}
        onReplaceTranscript={(original, replacement, range) => {
          const take = takeRef.current;
          if (!aliveRef.current || !take || !original || original === replacement) return;
          const currentText = getText();
          const currentRevision = getRevision();
          if (!take.edited && currentText === take.expected && currentRevision === take.revision) {
            let spanStart = -1;
            let spanEnd = -1;
            if (range) {
              if (
                range.startIndex < 0 ||
                range.endIndex < range.startIndex ||
                range.endIndex >= take.segments.length
              )
                return;
              const currentSpan = take.segments
                .slice(range.startIndex, range.endIndex + 1)
                .filter(Boolean)
                .join(" ");
              if (currentSpan !== original) return;
              for (let i = range.startIndex; i <= range.endIndex; i += 1) {
                const span = take.spans[i];
                if (!span) continue;
                if (spanStart === -1) spanStart = span.start;
                spanEnd = span.start + span.length;
              }
              if (spanStart === -1 || spanEnd < spanStart) return;
              take.segments[range.startIndex] = replacement;
              for (let i = range.startIndex + 1; i <= range.endIndex; i += 1) {
                take.segments[i] = "";
              }
            } else {
              const idx = take.segments.lastIndexOf(original);
              if (idx === -1) return;
              const span = take.spans[idx];
              if (!span) return;
              spanStart = span.start;
              spanEnd = span.start + span.length;
              take.segments[idx] = replacement;
            }
            const nextText = take.before + joinTakeText(take.segments) + take.after;
            const caret = shiftCaretAcrossReplacement(
              getSelection().start,
              spanStart,
              spanEnd,
              replacement.length,
            );
            take.expected = nextText;
            onChange(nextText, caret);
            take.spans = segmentSpans(take);
            take.revision = getRevision();
            return;
          }
          if (currentText === take.expected && currentRevision !== take.revision) return;
          if (currentText !== take.expected) {
            const edit = editDiff(take.expected, currentText);
            take.spans = take.spans.map((span) => (span ? mapSpanThroughEdit(span, edit) : null));
            take.edited = true;
            take.expected = currentText;
            take.revision = currentRevision;
          }
          if (!range || range.startIndex !== range.endIndex) return;
          const target = take.spans[range.startIndex];
          if (!target) return;
          const targetEnd = target.start + target.length;
          if (currentText.slice(target.start, targetEnd) !== original) return;
          const delta = replacement.length - target.length;
          const nextText =
            currentText.slice(0, target.start) + replacement + currentText.slice(targetEnd);
          take.spans = take.spans.map((span, index) => {
            if (!span) return null;
            if (index === range.startIndex) {
              return { start: target.start, length: replacement.length };
            }
            if (span.start >= targetEnd) return { start: span.start + delta, length: span.length };
            return span;
          });
          const caret = shiftCaretAcrossReplacement(
            getSelection().start,
            target.start,
            targetEnd,
            replacement.length,
          );
          take.expected = nextText;
          onChange(nextText, caret);
          take.revision = getRevision();
        }}
        onVoiceDiscard={() => {
          setInterim("");
          const take = takeRef.current;
          if (aliveRef.current && take && take.segments.some(Boolean) && matches(take))
            apply(take, take.replaced);
          takeRef.current = null;
        }}
        onVoiceEnd={() => {
          setInterim("");
          const take = takeRef.current;
          if (aliveRef.current && take?.segments.some(Boolean) && matches(take))
            inputRef.current?.focus({ preventScroll: true });
        }}
      />
      <span role="status" className="text-sm text-muted-foreground">
        {interim || notice}
      </span>
    </div>
  );
}
