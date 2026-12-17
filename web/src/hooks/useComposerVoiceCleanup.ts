import {
  isComposerTextarea,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  cleanupDictation,
  getVoiceInputSettings,
  VOICE_INPUT_CHANGED_EVENT,
} from "@/lib/voiceInputApi";
import type { ComposerMicButtonProps } from "@/components/ComposerMicButton";
import { replaceDictatedText } from "@/lib/replaceDictatedText";

interface Take {
  original: string;
  segments: { text: string; cleaned: boolean; source?: string }[];
  start: number | null;
  end: number;
  expected: string;
  revision: number;
  draftRevision: number | undefined;
  programmaticBreak: boolean;
  editedByUser: boolean;
  scope: string;
  field: ComposerTextTarget | null;
}

/** Observe only dictation writes; any other draft revision invalidates the take. */
export function useComposerVoiceCleanup(
  draft: string,
  setDraft: (
    value: string,
    change?: { from: number; to: number; insert: string },
    final?: boolean,
  ) => string | void,
  inputRef: RefObject<ComposerTextTarget | null>,
  scope: string,
  getDraftRevision?: () => number,
) {
  const live = useRef({ draft, revision: 0, scope });
  if (live.current.draft !== draft || live.current.scope !== scope) {
    live.current = { draft, scope, revision: live.current.revision + 1 };
  }
  const pendingCaret = useRef<{ value: string; position: number } | null>(null);
  useLayoutEffect(() => {
    const pending = pendingCaret.current;
    pendingCaret.current = null;
    if (pending?.value === draft)
      inputRef.current?.setSelectionRange(pending.position, pending.position);
  });
  const setter = useRef(setDraft);
  setter.current = setDraft;
  const take = useRef<Take | null>(null);
  const abort = useRef<AbortController | null>(null);
  const enabled = useRef(false);
  const oneStep = useRef(false);
  const [notice, setNotice] = useState("");
  const matches = (value: Take) =>
    !value.programmaticBreak &&
    !value.editedByUser &&
    live.current.draft === value.expected &&
    live.current.revision === value.revision &&
    live.current.scope === value.scope &&
    getDraftRevision?.() === value.draftRevision &&
    inputRef.current === value.field;

  useEffect(() => {
    setNotice("");
    let alive = true;
    const refresh = () =>
      void getVoiceInputSettings()
        .then((settings) => {
          if (alive) {
            enabled.current = settings.mode !== "off" && !!settings.model.trim();
            oneStep.current =
              settings.speech_source === "third" && settings.speech_method === "chat_audio";
          }
        })
        .catch(() => {});
    refresh();
    window.addEventListener(VOICE_INPUT_CHANGED_EVENT, refresh);
    return () => {
      alive = false;
      abort.current?.abort();
      take.current = null;
      window.removeEventListener(VOICE_INPUT_CHANGED_EVENT, refresh);
    };
  }, [scope]);
  useEffect(() => {
    if (!notice || notice === "Cleaning up voice…") return;
    const timer = window.setTimeout(() => setNotice(""), 4000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const write = (
    value: string,
    change?: { from: number; to: number; insert: string },
    final?: boolean,
  ) => {
    const written = setter.current(value, change, final) ?? value;
    live.current.draft = written;
    live.current.revision++;
    return written;
  };
  return {
    notice,
    canInsert: () => take.current !== null && matches(take.current),
    canReplaceSegment: () =>
      take.current !== null &&
      !take.current.programmaticBreak &&
      live.current.scope === take.current.scope &&
      inputRef.current === take.current.field,
    canContinueTake: () =>
      take.current !== null &&
      !take.current.programmaticBreak &&
      live.current.scope === take.current.scope &&
      inputRef.current === take.current.field,
    invalidate: (kind: "typing" | "programmatic" = "programmatic") => {
      live.current.revision++;
      if (!take.current) return;
      if (kind === "typing") {
        take.current.editedByUser = true;
        abort.current?.abort();
      } else {
        take.current.programmaticBreak = true;
      }
    },
    begin: () => {
      abort.current?.abort();
      setNotice("");
      take.current = {
        start: null,
        end: 0,
        original: live.current.draft,
        segments: [],
        expected: live.current.draft,
        revision: live.current.revision,
        draftRevision: getDraftRevision?.(),
        programmaticBreak: false,
        editedByUser: false,
        scope: live.current.scope,
        field: inputRef.current,
      };
    },
    record: (text: string, meta?: Parameters<ComposerMicButtonProps["onTranscript"]>[1]) => {
      take.current?.segments.push({
        text,
        cleaned: meta?.cleaned === true || meta?.cleanupHandled === true,
        source: meta?.source,
      });
    },
    replaceFinal: (original: string, text: string) => {
      const current = take.current;
      if (!current || current.start === null || !matches(current) || !original || original === text)
        return;
      let end = current.end;
      while (end > current.start && /\s/.test(current.expected[end - 1])) end--;
      const span = current.expected.slice(current.start, end);
      const offset = span.lastIndexOf(original);
      if (offset === -1) return;
      const start = current.start + offset;
      const matchEnd = start + original.length;
      const next = current.expected.slice(0, start) + text + current.expected.slice(matchEnd);
      if (current.field !== null && isComposerTextarea(current.field)) {
        replaceDictatedText(current.field, current.expected, start, matchEnd, text);
      }
      const nextCaret =
        matchEnd === end ? start + text.length : current.end + (text.length - original.length);
      pendingCaret.current = { value: next, position: nextCaret };
      const written = write(next, { from: start, to: matchEnd, insert: text }, true);
      current.end += written.length - current.expected.length;
      current.expected = written;
      current.revision = live.current.revision;
      current.draftRevision = getDraftRevision?.();
      current.field?.setSelectionRange(nextCaret, nextCaret);
    },
    produce: (
      value: string,
      region?:
        | { start: number; text: string; replaceEnd?: number }
        | { from: number; to: number; insert: string },
      final?: boolean,
    ): string | void => {
      const normalized =
        region === undefined
          ? undefined
          : "start" in region
            ? region
            : {
                start: region.from,
                text: region.insert,
                ...(final && region.to > region.from ? { replaceEnd: region.to } : {}),
              };
      const current = take.current;
      const continueLive =
        current !== null &&
        current.editedByUser &&
        !current.programmaticBreak &&
        live.current.scope === current.scope &&
        inputRef.current === current.field;
      if (continueLive) {
        const change =
          region === undefined
            ? undefined
            : "from" in region
              ? region
              : {
                  from: region.start,
                  to: region.replaceEnd ?? region.start,
                  insert: region.text,
                };
        return write(value, change, final);
      }
      if (
        !current ||
        !matches(current) ||
        (normalized &&
          current.start !== null &&
          (normalized.start > current.end ||
            normalized.start + normalized.text.length < current.start))
      )
        return value;
      if (
        normalized?.replaceEnd !== undefined &&
        current.field !== null &&
        isComposerTextarea(current.field)
      ) {
        replaceDictatedText(
          current.field,
          current.expected,
          normalized.start,
          normalized.replaceEnd,
          normalized.text,
        );
      }
      const change =
        region === undefined
          ? undefined
          : "from" in region
            ? region
            : {
                from: region.start,
                to: region.replaceEnd ?? region.start,
                insert: region.text,
              };
      const prevLength = live.current.draft.length;
      const written = write(value, change, final);
      const delta = written.length - prevLength;
      if (take.current && normalized) {
        take.current.start = Math.min(take.current.start ?? normalized.start, normalized.start);
        take.current.end = Math.max(
          take.current.end + delta,
          normalized.start + normalized.text.length,
        );
        take.current.expected = written;
        take.current.revision = live.current.revision;
        take.current.draftRevision = getDraftRevision?.();
      }
      return written;
    },
    cancel: () => {
      abort.current?.abort();
      take.current = null;
      setNotice("");
    },
    discard: () => {
      const current = take.current;
      abort.current?.abort();
      if (current && matches(current)) write(current.original);
      take.current = null;
      setNotice("");
    },
    end: async () => {
      const current = take.current;
      if (!current || !matches(current) || !enabled.current) return;
      take.current = null;
      if (current.start === null) return;
      let start = current.start;
      let end = current.end;
      // Padding inserted by the composer belongs to the surrounding draft.
      while (start < end && /\s/.test(current.expected[start])) start++;
      while (end > start && /\s/.test(current.expected[end - 1])) end--;
      if (current.segments.length) {
        const first = current.segments.findIndex(
          (segment) => !segment.cleaned && (!oneStep.current || segment.source !== "third"),
        );
        if (first === -1) return;
        if (first > 0) {
          const prefix = current.segments
            .slice(0, first)
            .map((segment) => segment.text)
            .join(" ");
          if (!current.expected.slice(start, end).startsWith(prefix)) return;
          start += prefix.length;
          while (start < end && /\s/.test(current.expected[start])) start++;
        }
      }
      const raw = current.expected.slice(start, end);
      if (!raw.trim()) return;
      const controller = new AbortController();
      abort.current = controller;
      setNotice("Cleaning up voice…");
      try {
        const result = await cleanupDictation(raw, controller.signal);
        if (controller.signal.aborted) return;
        if (!matches(current)) {
          setNotice("Draft changed; original kept.");
          return;
        }
        if (result.text !== raw) {
          replaceDictatedText(current.field, current.expected, start, end, result.text);
          write(current.expected.slice(0, start) + result.text + current.expected.slice(end));
        }
        setNotice("");
      } catch {
        if (!controller.signal.aborted) setNotice("Cleanup unavailable; original kept.");
      }
    },
  };
}
