import {
  isComposerTextarea,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { type RefObject, useEffect, useRef } from "react";
import { replaceDictatedText } from "@/lib/replaceDictatedText";

interface Take {
  original: string;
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
  const setter = useRef(setDraft);
  setter.current = setDraft;
  const take = useRef<Take | null>(null);
  const matches = (value: Take) =>
    !value.programmaticBreak &&
    !value.editedByUser &&
    live.current.draft === value.expected &&
    live.current.revision === value.revision &&
    live.current.scope === value.scope &&
    getDraftRevision?.() === value.draftRevision &&
    inputRef.current === value.field;

  useEffect(() => {
    return () => {
      take.current = null;
    };
  }, [scope]);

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
      } else {
        take.current.programmaticBreak = true;
      }
    },
    begin: () => {
      take.current = {
        start: null,
        end: 0,
        original: live.current.draft,
        expected: live.current.draft,
        revision: live.current.revision,
        draftRevision: getDraftRevision?.(),
        programmaticBreak: false,
        editedByUser: false,
        scope: live.current.scope,
        field: inputRef.current,
      };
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
      take.current = null;
    },
    discard: () => {
      const current = take.current;
      if (current && matches(current)) write(current.original);
      take.current = null;
    },
  };
}
