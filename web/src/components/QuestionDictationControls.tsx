import { type RefObject, useEffect, useRef, useState } from "react";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import {
  editDiff,
  mapSpanBounds,
  mapSpanThroughEdit,
  shiftCaretAcrossReplacement,
  type Span,
} from "@/lib/dictationSpans";

interface Take {
  before: string;
  after: string;
  replaced: string;
  segments: string[];
  expected: string;
  revision: number;
}

function joinTakeText(segments: string[]): string {
  return segments.filter(Boolean).join(" ");
}

/** Old spans of non-empty segments inside `before + join + after`. */
function segmentSpans(take: Take): ({ start: number; end: number } | null)[] {
  let cursor = take.before.length;
  let seen = false;
  return take.segments.map((segment) => {
    if (!segment) return null;
    if (seen) cursor += 1;
    const start = cursor;
    cursor += segment.length;
    seen = true;
    return { start, end: cursor };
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
  const matches = (take: Take) => getText() === take.expected && getRevision() === take.revision;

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
            expected: value,
            revision: getRevision(),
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
          take.revision = getRevision();
        }}
        onReplaceTranscript={(original, replacement, range) => {
          const take = takeRef.current;
          if (!aliveRef.current || !take || !original || original === replacement) return;
          const currentText = getText();
          if (currentText === take.expected) {
            if (getRevision() !== take.revision) return;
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
              take.segments[range.startIndex] = replacement;
              for (let i = range.startIndex + 1; i <= range.endIndex; i += 1) {
                take.segments[i] = "";
              }
            } else {
              const idx = take.segments.lastIndexOf(original);
              if (idx === -1) return;
              take.segments[idx] = replacement;
            }
            take.expected = apply(take, joinTakeText(take.segments));
            take.revision = getRevision();
            return;
          }
          if (!range || range.startIndex !== range.endIndex) return;
          const oldText = take.expected;
          const spans = segmentSpans(take);
          const target = spans[range.startIndex];
          if (!target) return;
          const edit = editDiff(oldText, currentText);
          const targetSpan: Span = { start: target.start, length: target.end - target.start };
          const mapped = mapSpanThroughEdit(targetSpan, edit);
          if (!mapped) return;
          const mappedEnd = mapped.start + mapped.length;
          if (currentText.slice(mapped.start, mappedEnd) !== original) return;
          const bounds: ({ start: number; end: number } | null)[] = [];
          let previousEnd = -1;
          let invalid = false;
          const nextSegments = take.segments.map((segment, index) => {
            const span = spans[index];
            if (!span) {
              bounds.push(null);
              return segment;
            }
            const spanValue: Span = { start: span.start, length: span.end - span.start };
            const next = mapSpanThroughEdit(spanValue, edit);
            const [start, end] = next
              ? [next.start, next.start + next.length]
              : (() => {
                  const mappedBounds = mapSpanBounds(spanValue, edit);
                  return [mappedBounds.start, mappedBounds.end];
                })();
            if (end < start || (previousEnd >= 0 && start < previousEnd)) invalid = true;
            previousEnd = end;
            bounds.push({ start, end });
            return currentText.slice(start, end);
          });
          if (invalid) return;
          nextSegments[range.startIndex] = replacement;
          const nextText =
            currentText.slice(0, mapped.start) + replacement + currentText.slice(mappedEnd);
          const firstSpanIndex = bounds.findIndex((item) => item !== null);
          let lastSpanIndex = -1;
          for (let index = bounds.length - 1; index >= 0; index -= 1) {
            if (bounds[index] !== null) {
              lastSpanIndex = index;
              break;
            }
          }
          const prefix =
            firstSpanIndex === -1
              ? take.before
              : currentText.slice(0, bounds[firstSpanIndex]!.start);
          const suffix =
            lastSpanIndex === -1 ? take.after : currentText.slice(bounds[lastSpanIndex]!.end);
          if (prefix + joinTakeText(nextSegments) + suffix !== nextText) return;
          const caret = shiftCaretAcrossReplacement(
            getSelection().start,
            mapped.start,
            mappedEnd,
            replacement.length,
          );
          take.segments = nextSegments;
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
