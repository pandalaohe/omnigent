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
          if (!matches(take)) return;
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
