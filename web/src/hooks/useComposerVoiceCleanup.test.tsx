import { act, cleanup, render, renderHook } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, expect, it } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import { CodeMirrorComposerInput } from "@/components/composer/engine/testing/codeMirrorComposer";
import { useComposerVoiceCleanup } from "./useComposerVoiceCleanup";
import { useDictationInsert } from "./useDictationInsert";
import { useReplyDraft } from "./useReplyDraft";

let voice: ReturnType<typeof useComposerVoiceCleanup>;
let dictation: ReturnType<typeof useDictationInsert>;
afterEach(() => {
  cleanup();
});
it.each(["draft", "scope"])(
  "rejects finalized voice after a programmatic %s round trip",
  (change) => {
    const { result, rerender } = renderHook(
      ({ scope }) => {
        const draft = useReplyDraft();
        const inputRef = useRef<HTMLTextAreaElement | null>(null);
        const guard = useComposerVoiceCleanup(
          draft.value,
          draft.setValue,
          inputRef,
          scope,
          draft.getDraftRevision,
        );
        return { draft, voice: guard };
      },
      { initialProps: { scope: "one" } },
    );
    act(() => result.current.voice.begin());
    if (change === "draft") {
      act(() => {
        result.current.draft.replaceText("recalled prompt");
        result.current.draft.replaceText("");
      });
    } else {
      rerender({ scope: "two" });
      rerender({ scope: "one" });
    }
    act(() => result.current.voice.produce("stale voice", { start: 0, text: "stale voice" }));
    expect(result.current.draft.value).toBe("");
  },
);
it("keeps per-segment replacement and take continuation alive after typing while disabling whole-take discard", () => {
  const { result } = renderHook(() => {
    const draft = useReplyDraft();
    const inputRef = useRef<HTMLTextAreaElement | null>(null);
    const guard = useComposerVoiceCleanup(
      draft.value,
      draft.setValue,
      inputRef,
      "one",
      draft.getDraftRevision,
    );
    return { draft, voice: guard };
  });
  act(() => result.current.draft.setValue("before"));
  act(() => result.current.voice.begin());
  act(() => result.current.voice.produce("before spoken", { start: 7, text: "spoken" }, true));
  expect(result.current.voice.canInsert()).toBe(true);
  expect(result.current.voice.canReplaceSegment()).toBe(true);
  expect(result.current.voice.canContinueTake()).toBe(true);

  act(() => {
    result.current.voice.invalidate("typing");
    result.current.draft.setValue("before spoken typed");
  });
  expect(result.current.voice.canInsert()).toBe(false);
  expect(result.current.voice.canReplaceSegment()).toBe(true);
  expect(result.current.voice.canContinueTake()).toBe(true);
  act(() => result.current.voice.discard());
  expect(result.current.draft.value).toBe("before spoken typed");

  act(() => result.current.voice.begin());
  act(() => result.current.voice.invalidate("programmatic"));
  expect(result.current.voice.canInsert()).toBe(false);
  expect(result.current.voice.canReplaceSegment()).toBe(false);
  expect(result.current.voice.canContinueTake()).toBe(false);
});

it("streams partials, replaces a segment via insertText, and keeps taking speech on CodeMirror", async () => {
  const targetRef: { current: ComposerTextTarget | null } = { current: null };
  function CodeMirrorComposer() {
    const [draft, setDraft] = useState("suffix");
    const field = useRef<ComposerTextTarget | null>(null);
    voice = useComposerVoiceCleanup(draft, setDraft, field, "cm-scope");
    dictation = useDictationInsert(draft, voice.produce, field);
    return (
      <CodeMirrorComposerInput
        ref={(target) => {
          field.current = target;
          targetRef.current = target;
        }}
        value={draft}
        onFocus={dictation.noteFocus}
        onChange={(event) => {
          voice.invalidate();
          setDraft(event.currentTarget.value);
        }}
      />
    );
  }
  render(<CodeMirrorComposer />);
  await act(async () => {});
  const field = targetRef.current!;
  act(() => {
    field.focus();
    field.setSelectionRange(0, 0);
    dictation.noteFocus();
    voice.begin();
    dictation.beginTake();
  });

  act(() => dictation.replaceInterim("raw wor"));
  expect(dictation.hasInterim).toBe(true);
  expect(field.value).toBe("raw wor suffix");

  act(() => dictation.appendFinal("raw words"));
  expect(dictation.hasInterim).toBe(false);
  expect(field.value).toBe("raw words suffix");

  // Async in-place replacement calls CodeMirror's insertText (firing onChange / voice.invalidate);
  // the take must stay alive for further speech and subsequent segments.
  act(() => dictation.replaceTail("raw words", "Raw words.", { startIndex: 0, endIndex: 0 }));
  expect(field.value).toBe("Raw words. suffix");
  expect(voice.canInsert()).toBe(true);

  act(() => dictation.appendFinal("more"));
  expect(field.value).toBe("Raw words. more suffix");
});
