import { type RefObject, useEffect, useRef, useState } from "react";
import { ComposerMicButton } from "@/components/ComposerMicButton";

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

/** Map one old span through a single edit; touching the span drops it. */
function mapSpan(
  oldText: string,
  newText: string,
  span: { start: number; end: number },
): { start: number; end: number } | null {
  const shortest = Math.min(oldText.length, newText.length);
  let prefix = 0;
  while (prefix < shortest && oldText[prefix] === newText[prefix]) prefix += 1;
  let suffix = 0;
  while (
    suffix < shortest - prefix &&
    oldText[oldText.length - 1 - suffix] === newText[newText.length - 1 - suffix]
  )
    suffix += 1;
  const changeStart = prefix;
  const changeEnd = oldText.length - suffix;
  const delta = newText.length - oldText.length;
  if (span.end < changeStart) return span;
  if (span.start > changeEnd) return { start: span.start + delta, end: span.end + delta };
  return null;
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
          const mapped = mapSpan(oldText, currentText, target);
          if (!mapped || currentText.slice(mapped.start, mapped.end) !== original) return;
          const shortest = Math.min(oldText.length, currentText.length);
          let prefix = 0;
          while (prefix < shortest && oldText[prefix] === currentText[prefix]) prefix += 1;
          let suffix = 0;
          while (
            suffix < shortest - prefix &&
            oldText[oldText.length - 1 - suffix] === currentText[currentText.length - 1 - suffix]
          )
            suffix += 1;
          const editedText = currentText.slice(prefix, currentText.length - suffix);
          const nextSegments = take.segments.map((segment, index) => {
            const span = spans[index];
            if (index === range.startIndex) return replacement;
            if (!span) return segment;
            const next = mapSpan(oldText, currentText, span);
            if (!next) return editedText;
            return currentText.slice(next.start, next.end);
          });
          const nextText =
            currentText.slice(0, mapped.start) + replacement + currentText.slice(mapped.end);
          take.segments = nextSegments;
          take.expected = nextText;
          onChange(nextText, mapped.start + replacement.length);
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
