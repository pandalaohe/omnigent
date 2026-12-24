// Tests for ComposerMicButton — Web Speech API voice dictation plus the
// server-dictation fallback.
//
// Web Speech mode: the button toggles a SpeechRecognition session; final
// transcripts are emitted via onTranscript. It renders nothing when the
// browser has no SpeechRecognition constructor AND the server offers no
// dictation. Electron's Web Speech has no backend, so Electron uses server
// dictation or, on macOS, the macOS Dictation fallback (bridge mocked here).
//
// Server mode: when there is no SpeechRecognition constructor but the
// /v1/info capability probe reports dictation_available, the button drives a
// DictationSession instead (mocked here — the real transport needs a mic,
// an AudioWorklet, and a WebSocket; the full loop runs in the Playwright
// e2e test against the server's fake engine).

import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { ALT_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import type { AnyBlock } from "@/lib/blocks";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { DictationSessionEvents, DictationTail } from "@/lib/dictation";
import { isMacPlatform } from "@/lib/hotkeys";
import { AskUserQuestionForm } from "./blocks/AskUserQuestionForm";
import { useChatStore } from "@/store/chatStore";
import { useLayoutEffect, useRef, useState } from "react";
import { QuestionDictationControls } from "./QuestionDictationControls";
import { useComposerVoiceCleanup } from "@/hooks/useComposerVoiceCleanup";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import * as voiceApi from "@/lib/voiceInputApi";
import { ComposerMicButton } from "./ComposerMicButton";

vi.mock("@/lib/voiceInputApi", async (original) => ({
  ...(await original<typeof voiceApi>()),
  getVoiceInputSettings: vi.fn(),
  cleanupDictation: vi.fn(),
}));
/** Hovers the mic button and returns the tooltip it opens. */
async function hoverMicTooltip(button: HTMLElement): Promise<HTMLElement> {
  fireEvent.pointerMove(button, { pointerType: "mouse" });
  return screen.findByRole("tooltip");
}

// Controllable DictationSession stand-in for the server-mode tests. The
// factory reads the mutable spies at call time, so each test installs its
// own behavior in beforeEach.
interface SessionStub {
  stop: () => Promise<string | DictationTail>;
  retry?: () => Promise<DictationTail>;
  cancel: () => void;
}
let sessionStartMock: Mock<(events: DictationSessionEvents) => Promise<SessionStub>>;
let sessionStopMock: Mock<() => Promise<string | DictationTail>>;
let sessionRetryMock: Mock<() => Promise<DictationTail>>;
let sessionCancelMock: Mock<() => void>;
let sessionEvents: DictationSessionEvents | null;
let punctuationMock: Mock<(text: string) => Promise<string>>;

vi.mock("@/lib/dictation", () => {
  class DictationBusyError extends Error {}
  return {
    DictationBusyError,
    DictationSession: {
      start: (events: DictationSessionEvents) => sessionStartMock(events),
      discardRetainedAudio: vi.fn(),
    },
    restoreDictationPunctuation: (text: string) => punctuationMock(text),
  };
});

// Spy on the toast so tests can assert a failure is actually surfaced to the
// user, not just tucked into the button tooltip.
const showToastMock = vi.fn();
vi.mock("@/components/ui/toast", () => ({ showToast: (msg: unknown) => showToastMock(msg) }));

function installDictationSession() {
  sessionEvents = null;
  sessionStopMock = vi.fn(async () => "");
  sessionRetryMock = vi.fn(async () => ({ text: "recovered words" }));
  sessionCancelMock = vi.fn();
  sessionStartMock = vi.fn(async (events: DictationSessionEvents) => {
    sessionEvents = events;
    return { stop: sessionStopMock, cancel: sessionCancelMock, retry: sessionRetryMock };
  });
}

/** Captured event handlers keyed by event type, fed by the fake recognition. */
let handlers: Record<string, (event: unknown) => void>;
let constructSpy: Mock<() => void>;
let startSpy: ReturnType<typeof vi.fn>;
let stopSpy: ReturnType<typeof vi.fn>;
let recognitionLang: string | undefined;
/** Original navigator.mediaDevices descriptor, restored after each test. */
let originalMediaDevices: PropertyDescriptor | undefined;
/** Original navigator.language descriptor, restored after each test. */
let originalLanguage: PropertyDescriptor | undefined;

function installSpeechRecognition() {
  handlers = {};
  constructSpy = vi.fn<() => void>();
  startSpy = vi.fn();
  stopSpy = vi.fn();
  recognitionLang = undefined;
  // A class (not an arrow fn) so `new Ctor()` is constructable — the component
  // does `new Ctor()` in its mount effect.
  class FakeRecognition {
    constructor() {
      constructSpy();
    }
    private language = "en-US";
    get lang() {
      return this.language;
    }
    set lang(value: string) {
      this.language = value;
      recognitionLang = value;
    }
    continuous = false;
    interimResults = false;
    start = startSpy;
    stop = stopSpy;
    addEventListener(type: string, handler: (event: unknown) => void) {
      handlers[type] = handler;
    }
    removeEventListener() {}
  }
  vi.stubGlobal("SpeechRecognition", FakeRecognition);
}

/** Build a SpeechRecognition `result` event carrying one final transcript. */
function resultEvent(transcript: string) {
  return {
    resultIndex: 0,
    results: { length: 1, 0: { length: 1, isFinal: true, 0: { transcript } } },
  };
}

async function finishBrowserTake() {
  fireEvent.keyDown(document.body, { key: "Enter" });
  await act(async () => handlers.end?.({}));
}

beforeEach(() => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue(voiceApi.defaultVoiceInputSettings);
  installSpeechRecognition();
  installDictationSession();
  punctuationMock = vi.fn(async (text: string) => text);
  // The visualizer's getUserMedia is best-effort; reject so no AudioContext
  // (unavailable in jsdom) is ever constructed. Capture the original descriptor
  // first so afterEach can restore it — otherwise this navigator stub leaks.
  originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  originalLanguage = Object.getOwnPropertyDescriptor(navigator, "language");
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: vi.fn().mockRejectedValue(new Error("no mic")) },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  // Restore navigator.mediaDevices so the stub never leaks to other test files.
  if (originalMediaDevices) {
    Object.defineProperty(navigator, "mediaDevices", originalMediaDevices);
  } else {
    delete (navigator as { mediaDevices?: unknown }).mediaDevices;
  }
  if (originalLanguage) {
    Object.defineProperty(navigator, "language", originalLanguage);
  } else {
    delete (navigator as { language?: unknown }).language;
  }
});

describe("ComposerMicButton", () => {
  it("renders nothing when the browser has no SpeechRecognition support", () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    const { container } = render(<ComposerMicButton onTranscript={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders an idle, un-pressed dictation button when supported", () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("allows a caller to override sizing without changing dictation state classes", () => {
    render(<ComposerMicButton className="size-8 md:size-7" onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    expect(button).toHaveClass("size-8", "md:size-7");
    expect(button).not.toHaveClass("size-9", "md:size-8");
    expect(button).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(button);
    act(() => handlers.start?.({}));

    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(button).toHaveClass("bg-muted/60", "focus-visible:text-destructive");
  });

  it("defaults Web Speech to the browser language", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "ja-JP" });

    render(<ComposerMicButton onTranscript={vi.fn()} />);

    expect(recognitionLang).toBe("ja-JP");
  });

  it("prefers an explicit language over the browser language", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "ja-JP" });

    render(<ComposerMicButton onTranscript={vi.fn()} lang="en-GB" />);

    expect(recognitionLang).toBe("en-GB");
  });

  it("falls back to en-US when the browser language is empty", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "" });

    render(<ComposerMicButton onTranscript={vi.fn()} />);

    expect(recognitionLang).toBe("en-US");
  });

  it("starts recognition on click and reflects the recording state", () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    expect(startSpy).toHaveBeenCalledTimes(1);

    // The recognizer's "start" event flips the pressed state.
    act(() => handlers.start?.({}));
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("stops recognition on a second click once recording", () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    act(() => handlers.start?.({}));
    fireEvent.click(button);
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });

  it("delivers trimmed final and live interim transcripts immediately", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} onInterim={onInterim} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    act(() =>
      handlers.result?.({
        resultIndex: 0,
        results: { length: 1, 0: { length: 1, isFinal: false, 0: { transcript: "hello" } } },
      }),
    );
    expect(onInterim).toHaveBeenCalledWith("hello");

    act(() => handlers.result?.(resultEvent("  hello world  ")));
    expect(onTranscript).toHaveBeenCalledWith("hello world");
    await finishBrowserTake();
    expect(onTranscript).toHaveBeenCalledTimes(1);
  });

  it("delivers Web Speech text immediately and applies punctuation asynchronously in place", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    punctuationMock = vi.fn(async () => "你好，世界！今天怎么样？");
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    await act(async () => handlers.result?.(resultEvent("你好世界今天怎么样")));

    expect(onTranscript).toHaveBeenCalledWith("你好世界今天怎么样");
    expect(punctuationMock).toHaveBeenCalledWith("你好世界今天怎么样");
    expect(onReplaceTranscript).toHaveBeenCalledWith(
      "你好世界今天怎么样",
      "你好，世界！今天怎么样？",
      { startIndex: 0, endIndex: 0 },
    );
    await finishBrowserTake();
  });

  it("keeps async punctuation in recognition order without blocking immediate delivery", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    let resolveFirst: ((value: string) => void) | undefined;
    punctuationMock = vi.fn((text: string) => {
      if (text === "第一句") {
        return new Promise<string>((resolve) => {
          resolveFirst = resolve;
        });
      }
      return Promise.resolve("第二句。");
    });
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    act(() => {
      handlers.result?.(resultEvent("第一句"));
      handlers.result?.(resultEvent("第二句"));
    });
    expect(onTranscript.mock.calls).toEqual([["第一句"], ["第二句"]]);
    await act(async () => Promise.resolve());
    expect(punctuationMock).toHaveBeenCalledTimes(1);

    await act(async () => resolveFirst?.("第一句。"));

    expect(punctuationMock).toHaveBeenNthCalledWith(2, "第二句");
    expect(onReplaceTranscript.mock.calls).toEqual([
      ["第一句", "第一句。", { startIndex: 0, endIndex: 0 }],
      ["第二句", "第二句。", { startIndex: 1, endIndex: 1 }],
    ]);
    await finishBrowserTake();
  });

  it("inserts the recognized words when punctuation restoration fails", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    punctuationMock = vi.fn(async () => {
      throw new Error("model unavailable");
    });
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    await act(async () => handlers.result?.(resultEvent("保留原文")));
    await finishBrowserTake();

    expect(onTranscript).toHaveBeenCalledWith("保留原文");
    expect(onReplaceTranscript).not.toHaveBeenCalled();
  });

  it("drops pending punctuation as soon as a new take is requested", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    let resolvePending: ((value: string) => void) | undefined;
    punctuationMock = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolvePending = resolve;
        }),
    );
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });
    fireEvent.click(button);
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("旧录音")));
    await act(async () => Promise.resolve());
    // End the take explicitly; a browser pause now restarts the same take.
    fireEvent.click(button);
    act(() => handlers.end?.({}));

    fireEvent.click(button);
    await act(async () => resolvePending?.("旧录音。"));

    expect(onReplaceTranscript).not.toHaveBeenCalled();
  });

  it("drops pending punctuation when a stopped composer becomes disabled", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    let resolvePending: ((value: string) => void) | undefined;
    punctuationMock = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolvePending = resolve;
        }),
    );
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    const { rerender } = render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("即将失效")));
    await act(async () => Promise.resolve());
    act(() => handlers.end?.({}));

    rerender(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton
          onTranscript={onTranscript}
          onReplaceTranscript={onReplaceTranscript}
          disabled
        />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => resolvePending?.("即将失效。"));

    expect(onReplaceTranscript).not.toHaveBeenCalled();
  });

  it("does not emit a transcript while the composer is disabled", () => {
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} disabled />);
    // The button is disabled, but a late recognition result must still be
    // dropped by the disabled guard rather than reaching the callback.
    act(() => handlers.result?.(resultEvent("late words")));
    expect(onTranscript).not.toHaveBeenCalled();
  });

  it("surfaces a permission-denied error in the tooltip and a toast", async () => {
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });

    act(() => handlers.error?.({ error: "not-allowed" }));
    const message = "Microphone access denied. Allow access and try again.";
    expect(await hoverMicTooltip(button)).toHaveTextContent(message);
    expect(showToastMock).toHaveBeenCalledWith(message);
    expect(sessionStartMock).not.toHaveBeenCalled();
  });

  it("ignores routine no-speech/aborted errors (no tooltip change, no toast)", async () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    act(() => handlers.error?.({ error: "no-speech" }));
    expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
    expect(showToastMock).not.toHaveBeenCalled();
  });

  it("shows the dictation chord in its tooltip only while the hotkey is enabled", async () => {
    const { unmount } = render(<ComposerMicButton onTranscript={vi.fn()} enableHotkey />);
    const tooltip = await hoverMicTooltip(screen.getByRole("button", { name: "Voice dictation" }));
    const keys = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
    expect(keys.map((key) => key.textContent)).toEqual([MOD_KEY, ALT_KEY, "V"]);
    unmount();

    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const plain = await hoverMicTooltip(screen.getByRole("button", { name: "Voice dictation" }));
    expect(plain.querySelector('[data-slot="kbd"]')).toBeNull();
  });

  it("snapshots via onVoiceStart when dictation begins", () => {
    const onVoiceStart = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceStart={onVoiceStart} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));

    act(() => handlers.start?.({}));
    expect(onVoiceStart).toHaveBeenCalledTimes(1);
  });

  it("Enter while listening stops dictation and keeps the text (no discard)", () => {
    const onVoiceDiscard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const e = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(e.defaultPrevented).toBe(true);
  });

  it("Esc while listening stops dictation and discards the text", () => {
    const onVoiceDiscard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const e = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
    expect(e.defaultPrevented).toBe(true);
  });

  it("Esc while listening discards dictation without declining a pending approval", () => {
    const { submitApproval } = useChatStore.getState();
    const submit = vi.fn();
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "elic_1", status: "pending" }] as AnyBlock[],
      submitApproval: submit,
    });
    try {
      // The approval hotkey binds first, as the app shell does.
      renderHook(() => useApproveHotkey());
      const onVoiceDiscard = vi.fn();
      render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
      const mic = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(mic);
      act(() => handlers.start?.({}));
      mic.focus();
      act(() => {
        mic.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
        );
      });
      expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
      expect(submit).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState({ blocks: [], submitApproval });
    }
  });

  it("drops a late transcript that arrives after an Esc discard", () => {
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} onVoiceDiscard={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    // A trailing final result races in before the recognizer's end event.
    act(() => handlers.result?.(resultEvent("trailing words")));

    expect(onTranscript).not.toHaveBeenCalled();
  });

  it("yields Enter and Esc inside a question card while the take runs", () => {
    // The card's handlers decide those keys (§2.4); the take keeps running.
    const onVoiceDiscard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const card = document.createElement("div");
    card.setAttribute("data-question-card", "");
    const field = document.createElement("textarea");
    card.appendChild(field);
    document.body.appendChild(card);
    try {
      const esc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
      act(() => {
        field.dispatchEvent(esc);
      });
      expect(esc.defaultPrevented).toBe(false);
      expect(onVoiceDiscard).not.toHaveBeenCalled();
      expect(stopSpy).not.toHaveBeenCalled();

      const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
      act(() => {
        field.dispatchEvent(enter);
      });
      expect(enter.defaultPrevented).toBe(false);
      expect(stopSpy).not.toHaveBeenCalled();
    } finally {
      card.remove();
    }
  });

  it.each(["Enter", "Escape"])(
    "keeps %s for dictation over a question that mounted first",
    (keyName) => {
      const onSubmit = vi.fn();
      const onReject = vi.fn();
      render(
        <AskUserQuestionForm
          elicitationId="elic_mic"
          questions={[
            { id: "pick", question: "Pick one", multiSelect: false, options: [{ label: "A" }] },
          ]}
          onSubmit={onSubmit}
          onReject={onReject}
          keyboardActive
        />,
      );
      const composer = render(
        <ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={vi.fn()} />,
      );
      fireEvent.click(composer.getAllByRole("button", { name: "Voice dictation" }).at(-1)!);
      act(() => handlers.start?.({}));

      fireEvent.keyDown(document.body, { key: keyName });

      expect(stopSpy).toHaveBeenCalledTimes(1);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(onReject).not.toHaveBeenCalled();
    },
  );

  it.each(["Enter", "Escape"])(
    "owns %s inside its question card without answering",
    async (key) => {
      const onSubmit = vi.fn();
      const onReject = vi.fn();
      render(
        <div data-question-card onKeyDown={onSubmit}>
          <ComposerMicButton questionCard onTranscript={vi.fn()} onVoiceDiscard={onReject} />
        </div>,
      );
      const button = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(button);
      act(() => handlers.start?.({}));
      fireEvent.keyDown(button, { key });
      expect(stopSpy).toHaveBeenCalledTimes(1);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(onReject).toHaveBeenCalledTimes(key === "Escape" ? 1 : 0);
    },
  );

  it("does not block onVoiceEnd behind queued punctuation and applies punctuation after", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    let resolve!: (text: string) => void;
    punctuationMock.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const onVoiceEnd = vi.fn();
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <ComposerMicButton
          onTranscript={onTranscript}
          onReplaceTranscript={onReplaceTranscript}
          onVoiceEnd={onVoiceEnd}
        />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    await act(async () => handlers.result?.(resultEvent("raw")));
    expect(onTranscript).toHaveBeenCalledWith("raw");
    fireEvent.keyDown(document.body, { key: "Enter" });
    act(() => handlers.end?.({}));
    expect(onVoiceEnd).toHaveBeenCalledTimes(1);
    await act(async () => resolve("raw."));
    expect(onReplaceTranscript).toHaveBeenCalledWith("raw", "raw.", { startIndex: 0, endIndex: 0 });
  });

  it("cancels the prior mic before another one starts", () => {
    const discard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={discard} />);
    const firstHandlers = { ...handlers };
    const first = screen.getByRole("button", { name: "Voice dictation" });
    fireEvent.click(first);
    act(() => firstHandlers.start?.({}));
    const second = render(<ComposerMicButton onTranscript={vi.fn()} />);
    fireEvent.click(second.getAllByRole("button", { name: "Voice dictation" }).at(-1)!);
    expect(discard).not.toHaveBeenCalled();
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });

  describe("restarts a take the browser ends on its own", () => {
    let now: number;
    beforeEach(() => {
      now = 1_000_000;
      vi.spyOn(Date, "now").mockImplementation(() => now);
    });
    afterEach(() => {
      vi.restoreAllMocks();
    });

    /** Click the mic and let the recognizer report it started. */
    function startTake(props: Partial<Parameters<typeof ComposerMicButton>[0]> = {}) {
      const view = render(<ComposerMicButton onTranscript={vi.fn()} {...props} />);
      const button = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(button);
      act(() => handlers.start?.({}));
      return { ...view, button };
    }

    it("restarts after a pause and keeps listening as one take", async () => {
      const onTranscript = vi.fn();
      const onVoiceStart = vi.fn();
      const { button } = startTake({ onTranscript, onVoiceStart });

      now += 2_000;
      act(() => handlers.result?.(resultEvent("first phrase")));
      now += 1_500;
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "true");

      now += 100;
      act(() => handlers.start?.({}));
      now += 2_000;
      act(() => handlers.result?.(resultEvent("second phrase")));

      expect(onTranscript.mock.calls).toEqual([["first phrase"], ["second phrase"]]);
      // A restart continues the take, so the Esc snapshot is taken only once.
      expect(onVoiceStart).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "true");
      await finishBrowserTake();
      expect(onTranscript.mock.calls).toEqual([["first phrase"], ["second phrase"]]);
    });

    it("restarts through a no-speech timeout without surfacing an error", async () => {
      const { button } = startTake();

      now += 8_000;
      act(() => handlers.error?.({ error: "no-speech" }));
      expect(button).toHaveAttribute("aria-pressed", "true");
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "true");
      expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
      expect(showToastMock).not.toHaveBeenCalled();
    });

    it("does not restart after the user stops", () => {
      const { button } = startTake();

      fireEvent.click(button);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart after an Esc discard", () => {
      const onVoiceDiscard = vi.fn();
      const { button } = startTake({ onVoiceDiscard });

      act(() => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      });
      act(() => handlers.end?.({}));

      expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("ends the take when the user stops while a restart is starting", () => {
      const onVoiceStart = vi.fn();
      const { button } = startTake({ onVoiceStart });
      now += 3_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);

      fireEvent.click(button);
      // The restarted recognizer reports start after the stop, then ends.
      act(() => handlers.start?.({}));
      act(() => handlers.end?.({}));

      expect(onVoiceStart).toHaveBeenCalledTimes(1);
      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart once the composer is disabled", () => {
      const { button, rerender } = startTake();

      rerender(<ComposerMicButton onTranscript={vi.fn()} disabled />);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("stops after a minute without recognized speech", () => {
      const { button } = startTake();
      now += 5_000;
      act(() => handlers.result?.(resultEvent("hello")));

      now += 59_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);
      act(() => handlers.start?.({}));

      now += 1_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).not.toHaveBeenCalled();
    });

    it("gives up with an error when the recognizer keeps ending immediately", () => {
      const { button } = startTake();

      for (let restart = 0; restart < 3; restart += 1) {
        now += 200;
        act(() => handlers.end?.({}));
        act(() => handlers.start?.({}));
      }

      // Two quick restarts are tolerated; the third quick end ends the take.
      expect(startSpy).toHaveBeenCalledTimes(3);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).toHaveBeenCalledWith(
        "Voice input stopped unexpectedly. Please try again.",
      );
    });

    it("does not restart a take that never reported start", () => {
      render(<ComposerMicButton onTranscript={vi.fn()} />);
      const button = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(button);

      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("ends the take when the stop lands before the restart reports start", () => {
      const { button } = startTake();
      now += 3_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);

      fireEvent.click(button);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart while the page is hidden", () => {
      const { button } = startTake();
      const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);

      now += 3_000;
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).not.toHaveBeenCalled();
      hidden.mockRestore();
    });

    it("ends the take on a fatal error instead of restarting", () => {
      const { button } = startTake();

      now += 3_000;
      act(() => handlers.error?.({ error: "audio-capture" }));
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
    });
  });

  it("does not intercept Enter/Esc when not listening", () => {
    const onVoiceDiscard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
    // Never started listening.
    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    const esc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(enter);
      window.dispatchEvent(esc);
    });

    expect(stopSpy).not.toHaveBeenCalled();
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(enter.defaultPrevented).toBe(false);
    expect(esc.defaultPrevented).toBe(false);
  });
});

/** ServerInfo with dictation on; the other capabilities are irrelevant here. */
const DICTATION_INFO: ServerInfo = {
  accounts_enabled: false,
  single_user: false,
  login_url: null,
  needs_setup: false,
  databricks_features: false,
  managed_sandboxes_enabled: false,
  sandbox_provider: null,
  enabled_connections: [],
  sharing_mode: "on",
  public_sharing_enabled: true,
  server_version: "test",
  smart_routing_enabled: false,
  smart_routing_sources: { external: false, oss: false },
  features: {},
  harness_install_enabled: false,
  installable_harnesses: [],
  dictation_available: true,
};

const PUNCTUATION_INFO: ServerInfo = {
  ...DICTATION_INFO,
  dictation_punctuation_available: true,
};

const NO_DICTATION_INFO: ServerInfo = {
  ...DICTATION_INFO,
  dictation_available: false,
};

function renderServerMode(
  props: Partial<React.ComponentProps<typeof ComposerMicButton>> = {},
  info: ServerInfo = DICTATION_INFO,
) {
  // No SpeechRecognition constructor → the component must pick server mode.
  vi.stubGlobal("SpeechRecognition", undefined);
  vi.stubGlobal("webkitSpeechRecognition", undefined);
  return render(
    <CapabilitiesContext.Provider value={info}>
      <ComposerMicButton onTranscript={vi.fn()} {...props} />
    </CapabilitiesContext.Provider>,
  );
}

async function clickMic() {
  // toggle() kicks off the async DictationSession.start; flush it inside act.
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  });
}

/**
 * Run `body` with the Electron preload bridge present, as the desktop shell
 * exposes it; `bridge` adds shell methods (the macOS shell's startSystemDictation).
 */
async function inElectronShell(
  body: () => Promise<void> | void,
  bridge: Record<string, unknown> = {},
) {
  const w = window as unknown as Record<string, unknown>;
  const previous = w.omnigentDesktop;
  w.omnigentDesktop = { kind: "electron", ...bridge };
  try {
    await body();
  } finally {
    if (previous === undefined) delete w.omnigentDesktop;
    else w.omnigentDesktop = previous;
  }
}

/** A message box plus its mic, wired the way the desktop composers wire them. */
function MacDesktopComposer({
  info,
  enableHotkey = false,
  withInput = true,
}: {
  info: ServerInfo | "loading";
  enableHotkey?: boolean;
  withInput?: boolean;
}) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  return (
    <CapabilitiesContext.Provider value={info}>
      <textarea aria-label="Message" ref={inputRef} />
      <ComposerMicButton
        onTranscript={vi.fn()}
        enableHotkey={enableHotkey}
        inputRef={withInput ? inputRef : undefined}
      />
    </CapabilitiesContext.Provider>
  );
}

/** The platform's dictation chord: ⌘⌥V on macOS, Ctrl+Alt+V elsewhere. */
function dictationChord() {
  const mac = isMacPlatform();
  return new KeyboardEvent("keydown", {
    code: "KeyV",
    altKey: true,
    metaKey: mac,
    ctrlKey: !mac,
    bubbles: true,
    cancelable: true,
  });
}

describe("ComposerMicButton (server dictation)", () => {
  it("renders the button when the server advertises dictation", () => {
    renderServerMode();
    expect(screen.getByRole("button", { name: "Voice dictation" })).toBeInTheDocument();
  });

  it("keeps the button visible and explains what is missing when neither Web Speech nor the server can help", async () => {
    renderServerMode({}, NO_DICTATION_INFO);
    const button = await screen.findByRole("button", { name: "Voice dictation" });
    const message =
      "Server dictation is unavailable and this browser doesn't support speech recognition. Switch to a third-party provider in Settings › Voice input.";
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(await hoverMicTooltip(button)).toHaveTextContent(message);

    await clickMic();
    expect(showToastMock).toHaveBeenCalledWith(message);
    expect(sessionStartMock).not.toHaveBeenCalled();
    expect(startSpy).not.toHaveBeenCalled();
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("starts a session on click and reflects the recording state", async () => {
    renderServerMode();
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("shows a connecting state during the handshake, then flips to listening", async () => {
    // Hold the handshake open so the connecting window is observable (the real
    // first take cold-loads the model for up to ~40s).
    let resolveStart!: (s: SessionStub) => void;
    sessionStartMock = vi.fn((events: DictationSessionEvents) => {
      sessionEvents = events;
      return new Promise<SessionStub>((resolve) => {
        resolveStart = resolve;
      });
    });
    renderServerMode();
    const button = screen.getByRole("button", { name: "Voice dictation" });

    await act(async () => {
      fireEvent.click(button);
    });
    // Handshake in flight: busy, not yet pressed (no audio is flowing).
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(await hoverMicTooltip(button)).toHaveTextContent("Starting voice input…");

    await act(async () => {
      resolveStart({ stop: sessionStopMock, cancel: sessionCancelMock });
    });
    // Ready: the take is live and the spinner is gone.
    expect(button).toHaveAttribute("aria-busy", "false");
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("streams partials via onInterim and finals immediately via onTranscript while speaking", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    renderServerMode({ onTranscript, onInterim });
    await clickMic();

    act(() => sessionEvents?.onPartial("hello wor"));
    expect(onInterim).toHaveBeenCalledWith("hello wor");
    expect(onTranscript).not.toHaveBeenCalled();

    act(() => sessionEvents?.onFinal("Hello, world."));
    expect(onTranscript).toHaveBeenCalledWith("Hello, world.");
    await clickMic();
    expect(onTranscript).toHaveBeenCalledTimes(1);
  });

  it("defaults to server streaming even when Web Speech exists and server advertises dictation", async () => {
    const onInterim = vi.fn();
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} onInterim={onInterim} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(startSpy).not.toHaveBeenCalled();
    act(() => sessionEvents?.onPartial("你好 world"));
    expect(onInterim).toHaveBeenCalledWith("你好 world");
  });

  it("does not call cleanupDictation by default even when a cleanup model is configured", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      model: "cleanup-model",
    });
    const onTranscript = vi.fn();
    renderServerMode({ onTranscript });
    await act(async () => {});
    await clickMic();
    act(() => sessionEvents?.onFinal("中文 mixed English"));
    await clickMic();
    expect(onTranscript).toHaveBeenCalledWith("中文 mixed English");
    expect(voiceApi.cleanupDictation).not.toHaveBeenCalled();
  });

  it("stop click flushes the tail into onTranscript", async () => {
    const onTranscript = vi.fn();
    sessionStopMock = vi.fn(async () => "tail words");
    renderServerMode({ onTranscript });
    await clickMic();
    await clickMic();

    expect(sessionStopMock).toHaveBeenCalledTimes(1);
    expect(onTranscript).toHaveBeenCalledWith("tail words");
    expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("stop with an empty tail clears the interim region instead", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    renderServerMode({ onTranscript, onInterim });
    await clickMic();
    await clickMic();

    expect(onTranscript).not.toHaveBeenCalled();
    expect(onInterim).toHaveBeenCalledWith("");
  });

  it("surfaces mic permission denial in the tooltip and a toast", async () => {
    sessionStartMock = vi.fn(async () => {
      throw new DOMException("denied", "NotAllowedError");
    });
    renderServerMode();
    await clickMic();
    const message = "Microphone access denied. Allow access and try again.";
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent(message);
    expect(showToastMock).toHaveBeenCalledWith(message);
  });

  it("a mid-take transport error resets state and surfaces the failure", async () => {
    const onInterim = vi.fn();
    renderServerMode({ onInterim });
    await clickMic();

    await act(async () => sessionEvents?.onError("dictation failed"));
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input failed. Please try again.",
    );
    expect(showToastMock).toHaveBeenCalledWith("Voice input failed. Please try again.");
    // No partial was in flight, so the interim region is just cleared.
    expect(onInterim).toHaveBeenCalledWith("");
  });

  it("preserves an in-flight partial when a take crashes", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    renderServerMode({ onTranscript, onInterim });
    await clickMic();

    // The user has spoken; a partial is showing but hasn't finalized.
    act(() => sessionEvents?.onPartial("half a sentence"));
    onInterim.mockClear();

    await act(async () => sessionEvents?.onError("dictation failed"));
    // The partial is pinned as a final rather than blanked, so the words survive.
    expect(onTranscript).toHaveBeenCalledWith("half a sentence");
    expect(onInterim).not.toHaveBeenCalledWith("");
  });

  it.each(["network", "service-not-allowed"])("falls back on %s", async (error) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    // The browser exposes Web Speech but its service rejects the request.
    // Server transcription can still use the client's microphone.
    const onInterim = vi.fn();
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} onInterim={onInterim} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    expect(startSpy).toHaveBeenCalledTimes(1);
    await act(async () => handlers.error?.({ error }));

    // The take restarted on the server path, with no error tooltip for
    // the silent switch, and partials flow immediately.
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
    act(() => sessionEvents?.onPartial("via server"));
    expect(onInterim).toHaveBeenCalledWith("via server");

    // Stale events from the dead recognizer must not clobber the live
    // server take's state (Chrome fires "end" after a failed start).
    act(() => handlers.end?.({}));
    expect(button).toHaveAttribute("aria-pressed", "true");

    // The fallback is per take, not sticky: after stopping, the next
    // take tries Web Speech again (a transient Chrome blip must not
    // permanently downgrade the page to the server model).
    await clickMic(); // stop the server take
    await clickMic(); // next take
    expect(startSpy).toHaveBeenCalledTimes(2);
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
  });

  it.each(["network", "service-not-allowed"])(
    "ends only after the final segment across a delayed %s fallback",
    async (error) => {
      vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
        ...voiceApi.defaultVoiceInputSettings,
        speech_source: "browser",
      });
      let resolveHandshake!: (session: SessionStub) => void;
      sessionStartMock = vi.fn((events: DictationSessionEvents) => {
        sessionEvents = events;
        return new Promise<SessionStub>((resolve) => {
          resolveHandshake = resolve;
        });
      });
      sessionStopMock = vi.fn(async () => "最后片段。");
      let resolvePending: ((value: string) => void) | undefined;
      punctuationMock = vi.fn(
        () =>
          new Promise<string>((resolve) => {
            resolvePending = resolve;
          }),
      );
      const onTranscript = vi.fn();
      const onReplaceTranscript = vi.fn();
      const onVoiceStart = vi.fn();
      const onVoiceEnd = vi.fn(() => onTranscript.mock.calls.map(([text]) => text));
      render(
        <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
          <ComposerMicButton
            onTranscript={onTranscript}
            onReplaceTranscript={onReplaceTranscript}
            onVoiceStart={onVoiceStart}
            onVoiceEnd={onVoiceEnd}
          />
        </CapabilitiesContext.Provider>,
      );
      await act(async () => {});
      fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
      act(() => handlers.start?.({}));
      act(() => handlers.result?.(resultEvent("浏览器前半句")));
      await act(async () => Promise.resolve());

      await act(async () => handlers.error?.({ error }));
      expect(onTranscript).toHaveBeenCalledWith("浏览器前半句");

      await act(async () => resolvePending?.("浏览器前半句。"));
      expect(onReplaceTranscript).toHaveBeenCalledWith("浏览器前半句", "浏览器前半句。", {
        startIndex: 0,
        endIndex: 0,
      });
      expect(onVoiceEnd).not.toHaveBeenCalled();
      act(() => handlers.end?.({}));
      expect(onVoiceEnd).not.toHaveBeenCalled();
      await act(async () => resolveHandshake({ stop: sessionStopMock, cancel: sessionCancelMock }));
      await act(async () => sessionEvents?.onFinal("服务器后半句。"));

      expect(onTranscript).toHaveBeenCalledWith("服务器后半句。");
      expect(onVoiceStart).toHaveBeenCalledTimes(1);
      expect(onVoiceEnd).not.toHaveBeenCalled();
      await clickMic();
      expect(onVoiceEnd).toHaveBeenCalledTimes(1);
      expect(onVoiceEnd.mock.results[0]?.value).toEqual([
        "浏览器前半句",
        "服务器后半句。",
        "最后片段。",
      ]);
    },
  );

  it("does not restart on the server after Esc discards a Web Speech take", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    fireEvent.keyDown(window, { key: "Escape" });

    await act(async () => handlers.error?.({ error: "network" }));

    expect(sessionStartMock).not.toHaveBeenCalled();
  });

  it("reports a busy server distinctly from a broken one", async () => {
    const { DictationBusyError } = await import("@/lib/dictation");
    sessionStartMock = vi.fn(async () => {
      throw new DictationBusyError("at capacity");
    });
    renderServerMode();
    await clickMic();
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input is busy. Please try again shortly.",
    );
  });

  it.each(["network", "service-not-allowed"])("reports %s without a server", async (error) => {
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });
    fireEvent.click(button);
    await act(async () => handlers.error?.({ error }));
    expect(sessionStartMock).not.toHaveBeenCalled();
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input isn't available on this device.",
    );
    expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
  });

  it("cancels the session when the composer goes disabled mid-take", async () => {
    const { rerender } = renderServerMode();
    await clickMic();

    rerender(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} disabled />
      </CapabilitiesContext.Provider>,
    );
    expect(sessionCancelMock).toHaveBeenCalledTimes(1);
  });

  it("fires onVoiceStart when a server take begins", async () => {
    const onVoiceStart = vi.fn();
    renderServerMode({ onVoiceStart });
    await clickMic();
    expect(onVoiceStart).toHaveBeenCalledTimes(1);
  });

  it("in Electron goes straight to the server, skipping the doomed Web Speech take", async () => {
    // Electron HAS a SpeechRecognition constructor but no backend: a Web Speech
    // take always fails with "network" and only then falls back, a visible ~1s
    // stall. With the server available the button must skip it entirely.
    await inElectronShell(async () => {
      render(
        <CapabilitiesContext.Provider value={DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} />
        </CapabilitiesContext.Provider>,
      );
      await clickMic();

      // Server path taken directly; the Web Speech recognizer never started.
      expect(sessionStartMock).toHaveBeenCalledTimes(1);
      expect(startSpy).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
    });
  });

  it("in Electron without server dictation or macOS Dictation, keeps the mic visible to explain while keeping the hotkey inert", async () => {
    // Electron's Web Speech has no backend, so without the server (or the macOS
    // shell's Dictation) no built-in path can run — keep the mic visible so the
    // user sees why and where to switch, while leaving ⌘⌥V unbound.
    await inElectronShell(async () => {
      render(
        <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      const button = await screen.findByRole("button", { name: "Voice dictation" });
      const message =
        "Server dictation is unavailable and this desktop app doesn't support local speech recognition. Switch to a third-party provider in Settings › Voice input.";
      const tooltip = await hoverMicTooltip(button);
      expect(tooltip).toHaveTextContent(message);
      expect(tooltip.querySelector('[data-slot="kbd"]')).toBeNull();

      const chord = dictationChord();
      await act(async () => {
        window.dispatchEvent(chord);
      });
      // The hook preventDefaults a chord it handles, so an unbound hotkey
      // leaves the event untouched.
      expect(chord.defaultPrevented).toBe(false);
      expect(startSpy).not.toHaveBeenCalled();
      expect(sessionStartMock).not.toHaveBeenCalled();
      expect(showToastMock).not.toHaveBeenCalled();

      await clickMic();
      expect(showToastMock).toHaveBeenCalledWith(message);
      expect(startSpy).not.toHaveBeenCalled();
      expect(sessionStartMock).not.toHaveBeenCalled();
    });
  });

  it("in Electron, offers the mic and hotkey only once the server advertises dictation", async () => {
    await inElectronShell(async () => {
      const { rerender } = render(
        <CapabilitiesContext.Provider value="loading">
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      // Nothing can be offered while the capability probe is in flight.
      expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
      const loadingChord = dictationChord();
      await act(async () => {
        window.dispatchEvent(loadingChord);
      });
      expect(loadingChord.defaultPrevented).toBe(false);
      expect(sessionStartMock).not.toHaveBeenCalled();

      rerender(
        <CapabilitiesContext.Provider value={DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
        "aria-pressed",
        "false",
      );
      const chord = dictationChord();
      await act(async () => {
        window.dispatchEvent(chord);
      });
      expect(chord.defaultPrevented).toBe(true);
      expect(sessionStartMock).toHaveBeenCalledTimes(1);
      expect(constructSpy).not.toHaveBeenCalled();
      expect(startSpy).not.toHaveBeenCalled();
    });
  });

  it("on macOS without server dictation, hands the take to macOS Dictation in the message box", async () => {
    // macOS Dictation types into the field focused when it starts, so record
    // the focus at the moment the shell is asked.
    const focusedAtStart: (Element | null)[] = [];
    const startSystemDictation = vi.fn(async () => {
      focusedAtStart.push(document.activeElement);
      return true;
    });
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} enableHotkey />);
        const message = screen.getByRole("textbox", { name: "Message" });
        const mic = screen.getByRole("button", { name: "Voice dictation" });
        expect(message).not.toHaveFocus();

        await clickMic();
        expect(focusedAtStart).toEqual([message]);

        // The hotkey works from anywhere, so focus starts elsewhere this time.
        mic.focus();
        const chord = dictationChord();
        await act(async () => {
          window.dispatchEvent(chord);
        });
        expect(chord.defaultPrevented).toBe(true);
        expect(focusedAtStart).toEqual([message, message]);

        // macOS owns the take: no in-app take, listening state, or error.
        expect(sessionStartMock).not.toHaveBeenCalled();
        expect(startSpy).not.toHaveBeenCalled();
        expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
          "aria-pressed",
          "false",
        );
        expect(showToastMock).not.toHaveBeenCalled();
      },
      { startSystemDictation },
    );
  });

  it("excludes unobservable macOS system dictation from question-card lifecycle", async () => {
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      async () => {
        const inputRef = { current: document.createElement("textarea") };
        render(
          <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
            <ComposerMicButton questionCard inputRef={inputRef} onTranscript={vi.fn()} />
          </CapabilitiesContext.Provider>,
        );
        expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
        expect(screen.getByText(/system dictation.*keyboard.*cleanup/i)).toBeVisible();
        expect(startSystemDictation).not.toHaveBeenCalled();
      },
      { startSystemDictation },
    );
  });

  it.each(["browser", "server", "third"] as const)(
    "on macOS, honors the %s source when server dictation is available",
    async (speech_source) => {
      vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
        ...voiceApi.defaultVoiceInputSettings,
        speech_source,
      });
      const startSystemDictation = vi.fn(async () => true);
      await inElectronShell(
        async () => {
          await act(async () => {
            render(<MacDesktopComposer info={DICTATION_INFO} />);
          });
          await clickMic();
          if (speech_source === "browser") {
            expect(startSystemDictation).toHaveBeenCalledTimes(1);
            expect(screen.getByRole("textbox", { name: "Message" })).toHaveFocus();
            expect(sessionStartMock).not.toHaveBeenCalled();
          } else {
            expect(sessionStartMock).toHaveBeenCalledTimes(1);
            expect(startSystemDictation).not.toHaveBeenCalled();
          }
          expect(startSpy).not.toHaveBeenCalled();
        },
        { startSystemDictation },
      );
    },
  );

  it("stops an active server take before using a newly selected macOS source", async () => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "server",
    });
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      async () => {
        await act(async () => {
          render(<MacDesktopComposer info={DICTATION_INFO} />);
        });
        await clickMic();
        expect(sessionStartMock).toHaveBeenCalledTimes(1);
        vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
          ...voiceApi.defaultVoiceInputSettings,
          speech_source: "browser",
        });
        await act(async () => {
          window.dispatchEvent(new Event(voiceApi.VOICE_INPUT_CHANGED_EVENT));
        });
        await clickMic();
        expect(sessionStopMock).toHaveBeenCalledTimes(1);
        expect(startSystemDictation).not.toHaveBeenCalled();
        await clickMic();
        expect(startSystemDictation).toHaveBeenCalledTimes(1);
        expect(sessionStartMock).toHaveBeenCalledTimes(1);
      },
      { startSystemDictation },
    );
  });

  it("on macOS, offers the fallback only once the server reports no dictation", async () => {
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      () => {
        const { rerender } = render(<MacDesktopComposer info="loading" />);
        // The server may still turn out to dictate; offer nothing until it answers.
        expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
        rerender(<MacDesktopComposer info={NO_DICTATION_INFO} />);
        expect(screen.getByRole("button", { name: "Voice dictation" })).toBeInTheDocument();
      },
      { startSystemDictation },
    );
  });

  it("on macOS, reports when the shell can't start macOS Dictation", async () => {
    const startSystemDictation = vi.fn(async () => false);
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} />);
        await clickMic();
        expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
      },
      { startSystemDictation },
    );
  });

  it("on macOS without a message box, keeps the mic visible and explains why system dictation cannot start", async () => {
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} withInput={false} />);
        const button = await screen.findByRole("button", { name: "Voice dictation" });
        const message =
          "Server dictation is unavailable and system dictation requires a text input here. Switch to a third-party provider in Settings › Voice input.";
        expect(await hoverMicTooltip(button)).toHaveTextContent(message);

        await clickMic();
        expect(showToastMock).toHaveBeenCalledWith(message);
        expect(startSystemDictation).not.toHaveBeenCalled();
        expect(sessionStartMock).not.toHaveBeenCalled();
      },
      { startSystemDictation },
    );
  });

  it("Enter while listening ends the server take via stop (keeps the tail)", async () => {
    const onVoiceDiscard = vi.fn();
    sessionStopMock = vi.fn(async () => "tail words");
    renderServerMode({ onVoiceDiscard });
    await clickMic();

    const e = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    await act(async () => {
      window.dispatchEvent(e);
    });

    expect(sessionStopMock).toHaveBeenCalledTimes(1);
    expect(sessionCancelMock).not.toHaveBeenCalled();
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(e.defaultPrevented).toBe(true);
  });

  it("Esc while listening cancels the server take and discards, dropping late results", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    const onVoiceDiscard = vi.fn();
    renderServerMode({ onTranscript, onInterim, onVoiceDiscard });
    await clickMic();

    const e = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(sessionCancelMock).toHaveBeenCalledTimes(1);
    expect(sessionStopMock).not.toHaveBeenCalled();
    expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
    expect(e.defaultPrevented).toBe(true);

    // A partial/final racing in after the cancel must not repopulate the
    // composer the parent just reverted.
    onInterim.mockClear();
    onTranscript.mockClear();
    act(() => {
      sessionEvents?.onPartial("late partial");
      sessionEvents?.onFinal("late final");
    });
    expect(onInterim).not.toHaveBeenCalled();
    expect(onTranscript).not.toHaveBeenCalled();
  });
});

it("shows processing during third-party stop, delivers text immediately, and applies cleanup after", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
    mode: "automatic",
    model: "cleanup-model",
  });
  let finishStop!: (value: string) => void;
  sessionStopMock.mockReturnValue(
    new Promise((resolve) => {
      finishStop = resolve;
    }),
  );
  let finishCleanup!: (value: { text: string }) => void;
  vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
    new Promise((resolve) => {
      finishCleanup = resolve;
    }),
  );
  const onTranscript = vi.fn();
  const onReplaceTranscript = vi.fn();
  render(
    <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />,
  );
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  fireEvent.click(button);
  expect(button).toHaveAttribute("aria-busy", "true");
  expect(button.querySelector(".animate-spin")).not.toBeNull();
  await act(async () => finishStop("raw words"));
  expect(button).toHaveAttribute("aria-busy", "false");
  expect(onTranscript).toHaveBeenCalledWith("raw words", expect.any(Object));
  await act(async () => finishCleanup({ text: "Clean words." }));
  expect(onReplaceTranscript).toHaveBeenCalledWith("raw words", "Clean words.", {
    startIndex: 0,
    endIndex: 0,
  });
});

it("streams text immediately and applies cleanup after without blocking the composer", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
    mode: "automatic",
    model: "cleanup-model",
  });
  let finish!: (value: { text: string }) => void;
  vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  render(<RegionVoiceComposer />);
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  act(() => handlers.start?.({}));
  act(() => handlers.result?.(resultEvent("unprocessed words")));
  expect(screen.getByRole("textbox", { name: "Region 0" })).toHaveValue("unprocessed words");
  await finishBrowserTake();
  expect(screen.getByRole("textbox", { name: "Region 0" })).toHaveValue("unprocessed words");
  await act(async () => finish({ text: "Final words." }));
  expect(screen.getByRole("textbox", { name: "Region 0" })).toHaveValue("Final words.");
});

it("ends processing and reports the error when stopping the server take throws", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStopMock.mockRejectedValue(new Error("stop failed"));
  render(<ComposerMicButton onTranscript={vi.fn()} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  await act(async () => fireEvent.click(button));
  expect(button).toHaveAttribute("aria-busy", "false");
  expect(button).toHaveAttribute("aria-pressed", "false");
  expect(showToastMock).toHaveBeenCalledWith("Voice input failed. Please try again.");
});

it("delivers question-card text immediately without blocking behind cleanup, then applies cleanup after", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
    mode: "automatic",
    model: "cleanup-model",
  });
  let finish!: (value: { text: string }) => void;
  vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const onSubmit = vi.fn();
  render(
    <AskUserQuestionForm
      questions={[
        {
          id: "answer",
          question: "Choose",
          multiSelect: false,
          options: [{ label: "Default", description: "Preset" }],
        },
      ]}
      onSubmit={onSubmit}
      onReject={vi.fn()}
    />,
  );
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  fireEvent.click(button);
  act(() => handlers.start?.({}));
  act(() => handlers.result?.(resultEvent("spoken answer")));
  await finishBrowserTake();
  const field = screen.getByRole("textbox", { name: "Custom answer" });
  expect(button).toHaveAttribute("aria-busy", "false");
  expect(field).toHaveValue("spoken answer");
  expect(field).toHaveFocus();
  await act(async () => finish({ text: "Final answer." }));
  expect(field).toHaveValue("Final answer.");
  expect(screen.getByRole("radio", { name: "Select custom answer" })).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(onSubmit).toHaveBeenCalledWith({ answer: "Final answer." });
  fireEvent.click(screen.getByRole("button", { name: "Clear answer" }));
  expect(field).toHaveValue("");
});

it("starts a third-party take with built-in recognition unavailable and keeps final metadata", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  const onTranscript = vi.fn();
  render(
    <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
      <ComposerMicButton onTranscript={onTranscript} />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Voice dictation" })));
  expect(sessionStartMock).toHaveBeenCalledOnce();
  act(() => sessionEvents?.onFinal("A.", { raw: "a", cleaned: true }));
  expect(onTranscript).toHaveBeenCalledWith("A.", {
    raw: "a",
    cleaned: true,
    cleanupHandled: true,
  });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Voice dictation" })));
  expect(onTranscript).toHaveBeenCalledTimes(1);
});

it.each([false, true])(
  "cleans each finalized browser segment asynchronously on the shared mic path (question card: %s)",
  async (questionCard) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
      mode: "automatic",
      model: "cleanup-model",
    });
    vi.mocked(voiceApi.cleanupDictation).mockImplementation((text) =>
      Promise.resolve(
        text === "whole take" ? { text: "Whole take." } : { text: "Including tail." },
      ),
    );
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    const onVoiceEnd = vi.fn();
    render(
      <ComposerMicButton
        questionCard={questionCard}
        onTranscript={onTranscript}
        onReplaceTranscript={onReplaceTranscript}
        onVoiceEnd={onVoiceEnd}
      />,
    );
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("whole take")));
    expect(onTranscript).toHaveBeenCalledWith("whole take", {
      raw: "whole take",
      cleaned: false,
      cleanupHandled: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    // Web Speech may return its last words after stop(), before end.
    act(() => handlers.result?.(resultEvent("including tail")));
    await act(async () => handlers.end?.({}));
    expect(voiceApi.cleanupDictation).toHaveBeenNthCalledWith(
      1,
      "whole take",
      expect.any(AbortSignal),
    );
    expect(voiceApi.cleanupDictation).toHaveBeenNthCalledWith(
      2,
      "including tail",
      expect.any(AbortSignal),
      "whole take",
    );
    expect(onReplaceTranscript).toHaveBeenNthCalledWith(1, "whole take", "Whole take.", {
      startIndex: 0,
      endIndex: 0,
    });
    expect(onReplaceTranscript).toHaveBeenNthCalledWith(2, "including tail", "Including tail.", {
      startIndex: 1,
      endIndex: 1,
    });
    expect(onVoiceEnd).toHaveBeenCalledOnce();
  },
);

it("keeps the complete original on cleanup failure without asking insertion adapters to retry", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
    mode: "automatic",
    model: "cleanup-model",
  });
  vi.mocked(voiceApi.cleanupDictation).mockRejectedValue(new Error("unavailable"));
  const onTranscript = vi.fn();
  const onReplaceTranscript = vi.fn();
  render(
    <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />,
  );
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  act(() => handlers.start?.({}));
  act(() => handlers.result?.(resultEvent("keep all words")));
  await finishBrowserTake();
  expect(onTranscript).toHaveBeenCalledExactlyOnceWith("keep all words", {
    raw: "keep all words",
    cleaned: false,
    cleanupHandled: true,
  });
  expect(onReplaceTranscript).not.toHaveBeenCalled();
  expect(showToastMock).toHaveBeenCalledWith("Cleanup unavailable; original kept.");
  expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
    "aria-busy",
    "false",
  );
});

it.each(["unmount", "discard", "new take"])(
  "rejects late segment cleanup after %s",
  async (change) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
      mode: "automatic",
      model: "cleanup-model",
    });
    let resolve!: (value: { text: string }) => void;
    vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const onTranscript = vi.fn();
    const onReplaceTranscript = vi.fn();
    const view = render(
      <ComposerMicButton onTranscript={onTranscript} onReplaceTranscript={onReplaceTranscript} />,
    );
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });
    fireEvent.click(button);
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("old take")));
    await act(async () => Promise.resolve());
    expect(voiceApi.cleanupDictation).toHaveBeenCalledOnce();
    if (change === "discard") {
      fireEvent.keyDown(window, { key: "Escape" });
      await act(async () => handlers.end?.({}));
    } else {
      await finishBrowserTake();
      if (change === "unmount") view.unmount();
      else fireEvent.click(button);
    }
    await act(async () => resolve({ text: "late cleanup" }));
    expect(onReplaceTranscript).not.toHaveBeenCalled();
  },
);

it("cleans each finalized server segment in the background with the previous segment as context", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "server",
    mode: "automatic",
    model: "cleanup-model",
  });
  let now = 1_000;
  const nowSpy = vi.spyOn(performance, "now").mockImplementation(() => now);
  const consoleSpy = vi.spyOn(console, "info").mockImplementation(() => {});
  let resolveCleanup!: (value: { text: string }) => void;
  let cleanupCount = 0;
  vi.mocked(voiceApi.cleanupDictation).mockImplementation(
    () =>
      new Promise((resolve) => {
        cleanupCount += 1;
        resolveCleanup = resolve;
      }),
  );
  const onTranscript = vi.fn();
  const onReplaceTranscript = vi.fn();
  renderServerMode({ onTranscript, onReplaceTranscript });
  await clickMic();

  act(() => sessionEvents?.onFinal("first segment"));
  expect(onTranscript).toHaveBeenCalledWith(
    "first segment",
    expect.objectContaining({ cleanupHandled: true }),
  );
  expect(voiceApi.cleanupDictation).toHaveBeenCalledWith("first segment", expect.any(AbortSignal));
  await act(async () => resolveCleanup({ text: "First segment." }));
  expect(onReplaceTranscript).toHaveBeenCalledWith("first segment", "First segment.", {
    startIndex: 0,
    endIndex: 0,
  });

  act(() => sessionEvents?.onFinal("second segment"));
  expect(voiceApi.cleanupDictation).toHaveBeenLastCalledWith(
    "second segment",
    expect.any(AbortSignal),
    "First segment.",
  );
  await act(async () => resolveCleanup({ text: "Second segment." }));
  expect(onReplaceTranscript).toHaveBeenCalledWith("second segment", "Second segment.", {
    startIndex: 1,
    endIndex: 1,
  });

  // Only the tail is pending after stop; the whole take is never re-cleaned.
  sessionStopMock.mockResolvedValue("tail segment");
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  });
  expect(cleanupCount).toBe(3);
  expect(voiceApi.cleanupDictation).toHaveBeenLastCalledWith(
    "tail segment",
    expect.any(AbortSignal),
    "Second segment.",
  );
  now = 1_380;
  await act(async () => resolveCleanup({ text: "Tail segment." }));
  expect(onReplaceTranscript).toHaveBeenCalledWith("tail segment", "Tail segment.", {
    startIndex: 2,
    endIndex: 2,
  });
  expect(consoleSpy).toHaveBeenCalledWith(
    expect.stringContaining("stop to last replacement 380 ms"),
  );
  expect(voiceApi.cleanupDictation).toHaveBeenCalledTimes(3);
  nowSpy.mockRestore();
  consoleSpy.mockRestore();
});

it("logs stop-to-last-replacement timing when punctuation delays the tail cleanup", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
    mode: "automatic",
    model: "cleanup-model",
  });
  let resolvePunctuation!: (value: string) => void;
  punctuationMock = vi.fn(
    () =>
      new Promise<string>((resolve) => {
        resolvePunctuation = resolve;
      }),
  );
  vi.mocked(voiceApi.cleanupDictation).mockResolvedValue({ text: "Tail words!" });
  const consoleSpy = vi.spyOn(console, "info").mockImplementation(() => {});
  render(
    <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
      <ComposerMicButton onTranscript={vi.fn()} onReplaceTranscript={vi.fn()} />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  act(() => handlers.start?.({}));
  act(() => handlers.result?.(resultEvent("tail words")));
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  await act(async () => handlers.end?.({}));
  expect(voiceApi.cleanupDictation).not.toHaveBeenCalled();
  await act(async () => resolvePunctuation("tail words."));
  expect(voiceApi.cleanupDictation).toHaveBeenCalledWith("tail words.", expect.any(AbortSignal));
  expect(consoleSpy).toHaveBeenCalledWith(expect.stringContaining("stop to last replacement"));
  consoleSpy.mockRestore();
});

function MainVoiceComposer() {
  const [draft, setDraft] = useState("");
  const field = useRef<HTMLTextAreaElement>(null);
  const voice = useComposerVoiceCleanup(draft, setDraft, field, "main");
  const dictation = useDictationInsert(draft, voice.produce, field);
  return (
    <>
      <textarea
        aria-label="Main"
        ref={field}
        value={draft}
        onChange={(event) => {
          voice.invalidate("typing");
          setDraft(event.target.value);
        }}
        onFocus={() => dictation.noteFocus()}
      />
      <ComposerMicButton
        inputRef={field}
        onVoiceStart={() => {
          voice.begin();
          dictation.beginTake();
        }}
        onTranscript={(text) => {
          if (!voice.canContinueTake()) return;
          dictation.appendFinal(text);
        }}
        onInterim={(text) => {
          if (!voice.canContinueTake()) return;
          dictation.replaceInterim(text);
        }}
        onReplaceTranscript={(original, next, range) => {
          if (!voice.canReplaceSegment()) return;
          dictation.replaceTail(original, next, range);
        }}
      />
    </>
  );
}

it("discards only the edited segment's cleanup result", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "server",
    mode: "automatic",
    model: "cleanup-model",
  });
  vi.stubGlobal("SpeechRecognition", undefined);
  vi.stubGlobal("webkitSpeechRecognition", undefined);
  const resolvers: ((value: { text: string }) => void)[] = [];
  vi.mocked(voiceApi.cleanupDictation).mockImplementation(
    () =>
      new Promise((resolve) => {
        resolvers.push(resolve);
      }),
  );
  render(
    <CapabilitiesContext.Provider value={DICTATION_INFO}>
      <MainVoiceComposer />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  await clickMic();
  act(() => sessionEvents?.onFinal("first raw"));
  act(() => sessionEvents?.onFinal("second raw"));
  const field = screen.getByRole("textbox", { name: "Main" }) as HTMLTextAreaElement;
  expect(field.value).toBe("first raw second raw");
  expect(resolvers).toHaveLength(2);

  fireEvent.change(field, { target: { value: "first RAW second raw" } });
  expect(field.value).toBe("first RAW second raw");
  await act(async () => resolvers[0]({ text: "First cleaned." }));
  expect(field.value).toBe("first RAW second raw");
  await act(async () => resolvers[1]({ text: "Second cleaned." }));
  expect(field.value).toBe("first RAW Second cleaned.");
});

it("keeps a third-party take active after recognition failure without switching providers", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  render(<ComposerMicButton onTranscript={vi.fn()} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  act(() => sessionEvents?.onError("failed", { code: "third_party_failed" }));
  expect(startSpy).not.toHaveBeenCalled();
  expect(button).toHaveAttribute("aria-pressed", "true");
  expect(sessionCancelMock).not.toHaveBeenCalled();
  await act(async () => fireEvent.click(button));
  expect(button).toHaveAttribute("aria-pressed", "false");
});

it("streams live partials and finals for third-party streaming on desktop Electron and pins partial on error", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStartMock = vi.fn(async (events: DictationSessionEvents) => {
    sessionEvents = events;
    return {
      isWholeTake: false,
      stop: sessionStopMock,
      cancel: sessionCancelMock,
      retry: sessionRetryMock,
    } as unknown as SessionStub;
  });
  const onInterim = vi.fn();
  const onTranscript = vi.fn();
  await inElectronShell(async () => {
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onInterim={onInterim} onTranscript={onTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });
    await act(async () => fireEvent.click(button));
    expect(button).toHaveAttribute("aria-pressed", "true");

    // Live partials and finals appear while still speaking (before stop).
    act(() => sessionEvents?.onPartial("正在说"));
    expect(onInterim).toHaveBeenCalledWith("正在说");
    act(() => sessionEvents?.onFinal("正在说话。"));
    expect(onTranscript).toHaveBeenCalledWith("正在说话。");

    // A mid-take failure on a true streaming session pins any visible partial and ends cleanly.
    act(() => sessionEvents?.onPartial("未完待续"));
    await act(async () =>
      sessionEvents?.onError("Third-party recognition failed", {
        code: "third_party_failed",
        undelivered: { segments: 1, seconds: 0.5 },
      }),
    );
    expect(onTranscript).toHaveBeenCalledWith("未完待续");
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(showToastMock).toHaveBeenCalledWith(
      "Third-party recognition failed. 1 phrase(s) (~0.5 s) were not transcribed.",
    );
  });
});

it("does not offer a Retry button when a streaming third-party take reports undelivered audio", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStopMock.mockResolvedValue({ text: "", undelivered: { segments: 1, seconds: 1.2 } });
  sessionStartMock = vi.fn(async (events: DictationSessionEvents) => {
    sessionEvents = events;
    return {
      isWholeTake: false,
      hasRetainedAudio: false,
      stop: sessionStopMock,
      cancel: sessionCancelMock,
      retry: sessionRetryMock,
    } as unknown as SessionStub;
  });
  render(<ComposerMicButton onTranscript={vi.fn()} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  await act(async () => fireEvent.click(button));
  expect(showToastMock).toHaveBeenCalledWith("1 phrase(s) (~1.2 s) were not transcribed.");
});

it("cancels pending hosted transcription through the microphone control", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStopMock.mockReturnValue(new Promise(() => {}));
  render(<ComposerMicButton onTranscript={vi.fn()} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  fireEvent.click(button);
  expect(button).toHaveAttribute("aria-busy", "true");
  await act(async () => fireEvent.click(button));
  expect(sessionCancelMock).toHaveBeenCalledOnce();
  expect(button).toHaveAttribute("aria-busy", "false");
});

it.each([false, true])(
  "preserves one-step metadata without a browser fallback: %s",
  async (cleaned) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "third",
      speech_method: "chat_audio",
      mode: "automatic",
      model: "cleanup-model",
    });
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} />);
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });
    await act(async () => fireEvent.click(button));
    act(() =>
      sessionEvents?.onFinal(cleaned ? "Accepted words." : "raw fallback", {
        raw: "raw fallback",
        cleaned,
      }),
    );
    await act(async () => fireEvent.click(button));
    expect(voiceApi.cleanupDictation).not.toHaveBeenCalled();
    expect(onTranscript).toHaveBeenCalledWith(
      cleaned ? "Accepted words." : "raw fallback",
      expect.objectContaining({ cleanupHandled: true }),
    );
  },
);

function QuestionVoiceAnswer() {
  const [text, setText] = useState("");
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const revision = useRef(0);
  return (
    <>
      <textarea
        aria-label="Answer"
        ref={inputRef}
        value={text}
        onChange={(e) => {
          revision.current++;
          setText(e.target.value);
        }}
      />
      <QuestionDictationControls
        inputRef={inputRef}
        getText={() => text}
        getRevision={() => revision.current}
        getSelection={() => ({
          start: inputRef.current?.selectionStart ?? 0,
          end: inputRef.current?.selectionEnd ?? 0,
        })}
        onChange={(value) => {
          revision.current++;
          setText(value);
        }}
      />
    </>
  );
}

it.each(["edit", "failure", "success"])(
  "preserves the real question take during cleanup: %s",
  async (scenario) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
      mode: "automatic",
      model: "cleanup-model",
    });
    let resolve!: (value: { text: string }) => void;
    let reject!: (reason: Error) => void;
    vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
      new Promise((yes, no) => {
        resolve = yes;
        reject = no;
      }),
    );
    render(<QuestionVoiceAnswer />);
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("spoken original")));
    await finishBrowserTake();
    const answer = screen.getByRole("textbox", { name: "Answer" });
    expect(answer).toHaveValue("spoken original");
    if (scenario !== "success")
      fireEvent.change(answer, {
        target: { value: (answer as HTMLTextAreaElement).value + " typed" },
      });
    await act(async () => {
      if (scenario === "failure") reject(new Error("unavailable"));
      else resolve({ text: "Edited voice." });
    });
    expect(answer).toHaveValue(
      scenario === "success"
        ? "Edited voice."
        : scenario === "edit"
          ? "Edited voice. typed"
          : "spoken original typed",
    );
    expect(voiceApi.cleanupDictation).toHaveBeenCalledOnce();
  },
);

it("discards only the edited segment and keeps external edits intact on QuestionDictationControls", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "server",
    mode: "automatic",
    model: "cleanup-model",
  });
  const resolvers: ((value: { text: string }) => void)[] = [];
  vi.mocked(voiceApi.cleanupDictation).mockImplementation(
    () =>
      new Promise((resolve) => {
        resolvers.push(resolve);
      }),
  );
  render(
    <CapabilitiesContext.Provider value={DICTATION_INFO}>
      <QuestionVoiceAnswer />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  await clickMic();
  act(() => sessionEvents?.onFinal("first raw"));
  act(() => sessionEvents?.onFinal("second raw"));
  const answer = screen.getByRole("textbox", { name: "Answer" }) as HTMLTextAreaElement;
  expect(answer).toHaveValue("first raw second raw");
  expect(resolvers).toHaveLength(2);

  fireEvent.change(answer, { target: { value: "first RAW second raw" } });
  await act(async () => resolvers[0]({ text: "First." }));
  expect(answer).toHaveValue("first RAW second raw");
  await act(async () => resolvers[1]({ text: "Second." }));
  expect(answer).toHaveValue("first RAW Second.");

  fireEvent.keyDown(window, { key: "Escape" });
  expect(answer).toHaveValue("first RAW Second.");
});

function CaretQuestionVoiceAnswer({
  initial = "",
  caretUpdates,
}: {
  initial?: string;
  caretUpdates: number[];
}) {
  const [text, setText] = useState(initial);
  const textRef = useRef(initial);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const pendingCaretRef = useRef<number | null>(null);
  const revision = useRef(0);
  useLayoutEffect(() => {
    const pending = pendingCaretRef.current;
    if (pending === null) return;
    pendingCaretRef.current = null;
    inputRef.current?.setSelectionRange(pending, pending);
  }, [text]);
  const applyChange = (next: string, caret?: number) => {
    revision.current += 1;
    textRef.current = next;
    setText(next);
    if (caret !== undefined) {
      caretUpdates.push(caret);
      pendingCaretRef.current = caret;
    }
  };
  return (
    <CapabilitiesContext.Provider value={DICTATION_INFO}>
      <textarea
        aria-label="Answer"
        ref={inputRef}
        value={text}
        onChange={(e) => applyChange(e.target.value)}
      />
      <QuestionDictationControls
        inputRef={inputRef}
        getText={() => textRef.current}
        getRevision={() => revision.current}
        getSelection={() => ({
          start: inputRef.current?.selectionStart ?? 0,
          end: inputRef.current?.selectionEnd ?? 0,
        })}
        onChange={(next, caret) => applyChange(next, caret)}
      />
    </CapabilitiesContext.Provider>
  );
}

it("keeps both segments cleanable across prefix/suffix edits and shifts the caret in QuestionDictationControls", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "server",
    mode: "automatic",
    model: "cleanup-model",
  });
  const resolvers: ((value: { text: string }) => void)[] = [];
  vi.mocked(voiceApi.cleanupDictation).mockImplementation(
    () =>
      new Promise((resolve) => {
        resolvers.push(resolve);
      }),
  );
  const caretUpdates: number[] = [];
  render(<CaretQuestionVoiceAnswer caretUpdates={caretUpdates} />);
  await act(async () => {});
  await clickMic();
  act(() => sessionEvents?.onFinal("first raw"));
  act(() => sessionEvents?.onFinal("second raw"));
  const answer = screen.getByRole("textbox", { name: "Answer" }) as HTMLTextAreaElement;
  expect(answer).toHaveValue("first raw second raw");

  fireEvent.change(answer, { target: { value: "note: first raw second raw" } });
  await act(async () => resolvers[0]({ text: "First." }));
  expect(answer).toHaveValue("note: First. second raw");

  fireEvent.change(answer, { target: { value: "note: First. second raw tail" } });
  const caretInsideTail = "note: First. second raw ta".length;
  answer.setSelectionRange(caretInsideTail, caretInsideTail);
  await act(async () => resolvers[1]({ text: "Second." }));
  expect(answer).toHaveValue("note: First. Second. tail");
  expect(caretUpdates.at(-1)).toBe("note: First. Second. ta".length);
  expect(answer.selectionStart).toBe("note: First. Second. ta".length);
});

it("preserves a user-moved caret across background segment cleanup without editing in QuestionDictationControls", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "server",
    mode: "automatic",
    model: "cleanup-model",
  });
  const resolvers: ((value: { text: string }) => void)[] = [];
  vi.mocked(voiceApi.cleanupDictation).mockImplementation(
    () =>
      new Promise((resolve) => {
        resolvers.push(resolve);
      }),
  );
  const caretUpdates: number[] = [];
  render(<CaretQuestionVoiceAnswer initial="head  tail" caretUpdates={caretUpdates} />);
  await act(async () => {});
  const answer = screen.getByRole("textbox", { name: "Answer" }) as HTMLTextAreaElement;
  answer.focus();
  answer.setSelectionRange(5, 5);
  await clickMic();
  act(() => sessionEvents?.onFinal("first raw"));
  act(() => sessionEvents?.onFinal("second raw"));
  expect(answer).toHaveValue("head first raw second raw tail");

  // User clicks before the take without editing text; cleanup of segment 1 leaves caret at 2.
  answer.setSelectionRange(2, 2);
  await act(async () => resolvers[1]({ text: "Second." }));
  expect(answer).toHaveValue("head first raw Second. tail");
  expect(caretUpdates.at(-1)).toBe(2);
  expect(answer.selectionStart).toBe(2);

  // User clicks into trailing text without editing; cleanup of segment 0 shifts caret by delta.
  const caretInsideTail = "head first raw Second. ta".length;
  answer.setSelectionRange(caretInsideTail, caretInsideTail);
  await act(async () => resolvers[0]({ text: "First." }));
  expect(answer).toHaveValue("head First. Second. tail");
  expect(caretUpdates.at(-1)).toBe("head First. Second. ta".length);
  expect(answer.selectionStart).toBe("head First. Second. ta".length);
});

it("discards cleanup when user types a fused non-whitespace suffix on QuestionDictationControls", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
    mode: "automatic",
    model: "cleanup-model",
  });
  let resolve!: (value: { text: string }) => void;
  vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
    new Promise((yes) => {
      resolve = yes;
    }),
  );
  render(<QuestionVoiceAnswer />);
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  act(() => handlers.start?.({}));
  act(() => handlers.result?.(resultEvent("spoken original")));
  await finishBrowserTake();
  const answer = screen.getByRole("textbox", { name: "Answer" });
  fireEvent.change(answer, { target: { value: "spoken originals" } });
  await act(async () => resolve({ text: "Edited voice." }));
  expect(answer).toHaveValue("spoken originals");
});

function RegionVoiceComposer() {
  const [region, setRegion] = useState(0);
  const [values, setValues] = useState(["", ""]);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const voice = useComposerVoiceCleanup(
    values[region],
    (value) => setValues((current) => current.map((v, i) => (i === region ? value : v))),
    inputRef,
    String(region),
  );
  const dictation = useDictationInsert(values[region], voice.produce, inputRef);
  return (
    <>
      {["first", "second"].map((id, i) => (
        <textarea
          key={id}
          aria-label={`Region ${i}`}
          value={values[i]}
          readOnly
          ref={(node) => {
            if (i === region) inputRef.current = node;
          }}
          onFocus={() => setRegion(i)}
        />
      ))}
      <ComposerMicButton
        inputRef={inputRef}
        onVoiceStart={() => {
          voice.begin();
          dictation.beginTake();
        }}
        onInterim={(text) => {
          if (!voice.canInsert()) return;
          dictation.replaceInterim(text);
        }}
        onTranscript={(text) => {
          if (!voice.canInsert()) return;
          dictation.appendFinal(text);
        }}
        onReplaceTranscript={(original, next, range) => {
          if (!voice.canInsert()) return;
          dictation.replaceTail(original, next, range);
        }}
      />
    </>
  );
}

it.each([false, true])(
  "keeps cleanup bound to its composer region (switch: %s)",
  async (switchRegion) => {
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
      mode: "automatic",
      model: "cleanup-model",
    });
    let resolve!: (value: { text: string }) => void;
    vi.mocked(voiceApi.cleanupDictation).mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    render(<RegionVoiceComposer />);
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("region original")));
    await finishBrowserTake();
    expect(screen.getByRole("textbox", { name: "Region 0" })).toHaveValue("region original");
    if (switchRegion) fireEvent.focus(screen.getByRole("textbox", { name: "Region 1" }));
    await act(async () => resolve({ text: "Cleaned region." }));
    expect(screen.getByRole("textbox", { name: "Region 0" })).toHaveValue(
      switchRegion ? "region original" : "Cleaned region.",
    );
    expect(screen.getByRole("textbox", { name: "Region 1" })).toHaveValue("");
  },
);

it("offers retry for retained failed audio without reopening the microphone", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStopMock.mockResolvedValue({ text: "", undelivered: { segments: 1, seconds: 2 } });
  const onTranscript = vi.fn();
  render(<ComposerMicButton onTranscript={onTranscript} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  await act(async () => fireEvent.click(button));
  const message = showToastMock.mock.calls.at(-1)?.[0];
  render(message);
  const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
  capture.mockClear();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry" })));
  expect(capture).not.toHaveBeenCalled();
  expect(sessionRetryMock).toHaveBeenCalledOnce();
  expect(sessionStartMock).toHaveBeenCalledOnce();
  expect(onTranscript).toHaveBeenCalledWith("recovered words");
});

it("Escape during Retry clears processing, releases keys and discards late text", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "third",
  });
  sessionStopMock.mockResolvedValue({ text: "", undelivered: { segments: 1, seconds: 2 } });
  let finishRetry!: (tail: DictationTail) => void;
  sessionRetryMock.mockReturnValue(
    new Promise((resolve) => {
      finishRetry = resolve;
    }),
  );
  const onTranscript = vi.fn();
  const onVoiceDiscard = vi.fn();
  render(<ComposerMicButton onTranscript={onTranscript} onVoiceDiscard={onVoiceDiscard} />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  await act(async () => fireEvent.click(button));
  render(showToastMock.mock.calls.at(-1)?.[0]);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry" })));
  expect(button).toHaveAttribute("aria-busy", "true");
  fireEvent.keyDown(window, { key: "Escape" });
  expect(onVoiceDiscard).toHaveBeenCalledOnce();
  expect(sessionCancelMock).toHaveBeenCalledOnce();
  expect(button).toHaveAttribute("aria-busy", "false");
  for (const key of ["Enter", "Escape"]) {
    const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
  }
  await act(async () => finishRetry({ text: "late words" }));
  expect(onTranscript).not.toHaveBeenCalled();
  expect(button).toHaveAttribute("aria-busy", "false");
});

it("preserves selected answer text on a silent server stop in QuestionDictationControls", async () => {
  sessionStopMock.mockResolvedValue({ text: "" });
  const onChange = vi.fn();
  function SelectedQuestionAnswer() {
    const [text, setText] = useState("keep this answer");
    const inputRef = useRef<HTMLTextAreaElement>(null);
    const revision = useRef(0);
    return (
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <textarea
          aria-label="Answer"
          ref={inputRef}
          value={text}
          onChange={(e) => {
            revision.current++;
            setText(e.target.value);
          }}
        />
        <QuestionDictationControls
          inputRef={inputRef}
          getText={() => text}
          getRevision={() => revision.current}
          getSelection={() => ({ start: 0, end: text.length })}
          onChange={(value) => {
            revision.current++;
            onChange(value);
            setText(value);
          }}
        />
      </CapabilitiesContext.Provider>
    );
  }
  render(<SelectedQuestionAnswer />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  // Stop immediately without speaking (no partial, empty tail).
  await act(async () => fireEvent.click(button));
  expect(onChange).not.toHaveBeenCalled();
  expect(screen.getByRole("textbox", { name: "Answer" })).toHaveValue("keep this answer");
});

it("pins visible partial when server stop fails instead of erasing it", async () => {
  sessionStopMock.mockResolvedValue({ text: "", failed: true });
  const onInterim = vi.fn();
  const onTranscript = vi.fn();
  render(
    <CapabilitiesContext.Provider value={DICTATION_INFO}>
      <ComposerMicButton onInterim={onInterim} onTranscript={onTranscript} />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  act(() => sessionEvents?.onPartial("spoken before disconnect"));
  onInterim.mockClear();
  await act(async () => fireEvent.click(button));
  expect(onTranscript).toHaveBeenCalledWith("spoken before disconnect");
  expect(onInterim).not.toHaveBeenCalledWith("");
});

it("targets the exact repeated segment during async punctuation while keeping live interim", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
  });
  let resolveFirst!: (value: string) => void;
  let resolveSecond!: (value: string) => void;
  punctuationMock = vi
    .fn<(text: string) => Promise<string>>()
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    )
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSecond = resolve;
        }),
    );

  function StreamingComposer() {
    const [value, setValue] = useState("");
    const ref = useRef<HTMLTextAreaElement>(null);
    const voice = useComposerVoiceCleanup(value, setValue, ref, "repeat-scope");
    const dictation = useDictationInsert(value, voice.produce, ref);
    return (
      <CapabilitiesContext.Provider value={PUNCTUATION_INFO}>
        <textarea
          aria-label="Draft"
          ref={ref}
          value={value}
          onChange={(e) => setValue(e.target.value)}
        />
        <ComposerMicButton
          inputRef={ref}
          onVoiceStart={() => {
            voice.begin();
            dictation.beginTake();
          }}
          onInterim={(text) => {
            if (voice.canInsert()) dictation.replaceInterim(text);
          }}
          onTranscript={(text) => {
            if (voice.canInsert()) dictation.appendFinal(text);
          }}
          onReplaceTranscript={(original, next, range) => {
            if (voice.canInsert()) dictation.replaceTail(original, next, range);
          }}
        />
      </CapabilitiesContext.Provider>
    );
  }

  render(<StreamingComposer />);
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
  act(() => handlers.start?.({}));
  // Speak the same word twice, then hold a live interim while first punctuation resolves.
  act(() => handlers.result?.(resultEvent("hello")));
  act(() => handlers.result?.(resultEvent("hello")));
  act(() =>
    handlers.result?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: { isFinal: false, length: 1, 0: { transcript: "live" } },
      },
    }),
  );
  const draft = screen.getByRole("textbox", { name: "Draft" });
  expect(draft).toHaveValue("hello hello live");

  await act(async () => Promise.resolve());
  await act(async () => resolveFirst("Hello,"));
  expect(draft).toHaveValue("Hello, hello live");

  // Live interim must still revise in place (not strand "live").
  act(() =>
    handlers.result?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: { isFinal: false, length: 1, 0: { transcript: "live more" } },
      },
    }),
  );
  expect(draft).toHaveValue("Hello, hello live more");

  await act(async () => Promise.resolve());
  await act(async () => resolveSecond("hello."));
  expect(draft).toHaveValue("Hello, hello. live more");
});

it("pins visible browser partial before server fallback and ignores late browser results", async () => {
  vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
    ...voiceApi.defaultVoiceInputSettings,
    speech_source: "browser",
  });
  sessionStopMock.mockResolvedValue({ text: "" });
  const onTranscript = vi.fn();
  const onInterim = vi.fn();
  render(
    <CapabilitiesContext.Provider value={DICTATION_INFO}>
      <ComposerMicButton onTranscript={onTranscript} onInterim={onInterim} />
    </CapabilitiesContext.Provider>,
  );
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  fireEvent.click(button);
  act(() => handlers.start?.({}));
  act(() =>
    handlers.result?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: { isFinal: false, length: 1, 0: { transcript: "browser partial" } },
      },
    }),
  );
  expect(onInterim).toHaveBeenCalledWith("browser partial");

  await act(async () => handlers.error?.({ error: "network" }));
  expect(onTranscript).toHaveBeenCalledWith("browser partial");

  // Late browser result after handoff to server must be ignored.
  act(() => handlers.result?.(resultEvent("stale browser result")));
  expect(onTranscript).toHaveBeenCalledTimes(1);

  // Stopping the silent fallback server session must not erase the pinned partial.
  await act(async () => fireEvent.click(button));
  expect(onTranscript).toHaveBeenCalledTimes(1);
});

it("keeps a transient question partial out of the selected answer until finalized", async () => {
  sessionStopMock.mockResolvedValue({ text: "" });
  const onChange = vi.fn();
  function PreselectedQuestionAnswer() {
    const [text, setText] = useState("");
    const inputRef = useRef<HTMLTextAreaElement>(null);
    const revision = useRef(0);
    return (
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <textarea aria-label="Answer" ref={inputRef} value={text} readOnly />
        <QuestionDictationControls
          inputRef={inputRef}
          getText={() => text}
          getRevision={() => revision.current}
          getSelection={() => ({ start: 0, end: 0 })}
          onChange={(value) => {
            revision.current++;
            onChange(value);
            setText(value);
          }}
        />
      </CapabilitiesContext.Provider>
    );
  }
  render(<PreselectedQuestionAnswer />);
  await act(async () => {});
  const button = screen.getByRole("button", { name: "Voice dictation" });
  await act(async () => fireEvent.click(button));
  act(() => sessionEvents?.onPartial("live preview words"));
  expect(screen.getByRole("status")).toHaveTextContent("live preview words");
  expect(onChange).not.toHaveBeenCalled();

  await act(async () => fireEvent.click(button));
  expect(screen.getByRole("status")).toHaveTextContent("");
  expect(onChange).not.toHaveBeenCalled();
});

describe("speech engine availability matrix", () => {
  type SpeechSource = voiceApi.VoiceInputSettings["speech_source"];
  type ClientEnv = "browser" | "electron-bridge" | "electron-no-bridge";
  type ExpectedEngine = "web-speech" | "server" | "system" | "none";

  const MATRIX_CASES: {
    speechSource: SpeechSource;
    client: ClientEnv;
    webSpeech: boolean;
    serverDictation: boolean;
    expected: ExpectedEngine;
  }[] = (["browser", "server", "third"] as const).flatMap((speechSource) =>
    (["browser", "electron-bridge", "electron-no-bridge"] as const).flatMap((client) =>
      ([true, false] as const).flatMap((webSpeech) =>
        ([true, false] as const).map((serverDictation) => {
          let expected: ExpectedEngine;
          if (speechSource === "third") {
            expected = "server";
          } else if (client === "electron-bridge") {
            expected = speechSource === "browser" || !serverDictation ? "system" : "server";
          } else if (client === "electron-no-bridge") {
            expected = serverDictation ? "server" : "none";
          } else if (speechSource === "server" && serverDictation) {
            expected = "server";
          } else if (webSpeech) {
            expected = "web-speech";
          } else if (serverDictation) {
            expected = "server";
          } else {
            expected = "none";
          }
          return { speechSource, client, webSpeech, serverDictation, expected };
        }),
      ),
    ),
  );

  it.each(MATRIX_CASES)(
    "source=$speechSource client=$client webSpeech=$webSpeech server=$serverDictation -> $expected",
    async ({ speechSource, client, webSpeech, serverDictation, expected }) => {
      vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
        ...voiceApi.defaultVoiceInputSettings,
        speech_source: speechSource,
      });
      if (!webSpeech) {
        vi.stubGlobal("SpeechRecognition", undefined);
        vi.stubGlobal("webkitSpeechRecognition", undefined);
      }
      const startSystemDictation = vi.fn(async () => true);
      const info = serverDictation ? DICTATION_INFO : NO_DICTATION_INFO;

      const run = async () => {
        await act(async () => {
          render(<MacDesktopComposer info={info} />);
        });
        const button = screen.getByRole("button", { name: "Voice dictation" });

        if (expected === "none") {
          const tooltip = await hoverMicTooltip(button);
          expect(tooltip).toHaveTextContent("Settings › Voice input");
          expect(tooltip).toHaveTextContent(/server dictation is unavailable/i);
          if (client === "browser") {
            expect(tooltip).toHaveTextContent(/this browser doesn't support speech recognition/i);
          } else {
            expect(tooltip).toHaveTextContent(/this desktop app doesn't support/i);
          }
        } else {
          expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
        }

        await clickMic();

        if (expected === "web-speech") {
          expect(startSpy).toHaveBeenCalledTimes(1);
          expect(sessionStartMock).not.toHaveBeenCalled();
          expect(startSystemDictation).not.toHaveBeenCalled();
          expect(showToastMock).not.toHaveBeenCalled();
        } else if (expected === "server") {
          expect(sessionStartMock).toHaveBeenCalledTimes(1);
          expect(startSpy).not.toHaveBeenCalled();
          expect(startSystemDictation).not.toHaveBeenCalled();
          expect(showToastMock).not.toHaveBeenCalled();
        } else if (expected === "system") {
          expect(startSystemDictation).toHaveBeenCalledTimes(1);
          expect(startSpy).not.toHaveBeenCalled();
          expect(sessionStartMock).not.toHaveBeenCalled();
          expect(showToastMock).not.toHaveBeenCalled();
        } else {
          expect(startSpy).not.toHaveBeenCalled();
          expect(sessionStartMock).not.toHaveBeenCalled();
          expect(startSystemDictation).not.toHaveBeenCalled();
          expect(button).toHaveAttribute("aria-pressed", "false");
          expect(showToastMock).toHaveBeenCalledTimes(1);
          expect(String(showToastMock.mock.calls[0]?.[0])).toContain("Settings › Voice input");
        }
      };

      if (client === "browser") {
        await run();
      } else {
        await inElectronShell(run, client === "electron-bridge" ? { startSystemDictation } : {});
      }
    },
  );

  it("waits for saved voice settings before showing unavailable guidance for a third-party user", async () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    let resolveSettings!: (settings: voiceApi.VoiceInputSettings) => void;
    vi.mocked(voiceApi.getVoiceInputSettings).mockReturnValue(
      new Promise((resolve) => {
        resolveSettings = resolve;
      }),
    );
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );

    // While voice settings are still loading, do not flash unavailable guidance.
    expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();

    await act(async () => {
      resolveSettings({
        ...voiceApi.defaultVoiceInputSettings,
        speech_source: "third",
      });
    });

    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(showToastMock).not.toHaveBeenCalled();
  });

  it("still shows the unavailable explanation if loading voice settings fails", async () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    vi.mocked(voiceApi.getVoiceInputSettings).mockRejectedValue(new Error("offline"));
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );

    const button = await screen.findByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent("Settings › Voice input");
    await clickMic();
    expect(showToastMock).toHaveBeenCalledTimes(1);
    expect(String(showToastMock.mock.calls[0]?.[0])).toContain("Settings › Voice input");
  });

  it("clears the unavailable state and starts dictating once the user switches to a third-party provider", async () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    const button = await screen.findByRole("button", { name: "Voice dictation" });
    await clickMic();
    expect(showToastMock).toHaveBeenCalledTimes(1);
    expect(sessionStartMock).not.toHaveBeenCalled();

    showToastMock.mockClear();
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "third",
    });
    await act(async () => {
      window.dispatchEvent(new Event(voiceApi.VOICE_INPUT_CHANGED_EVENT));
    });

    expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(showToastMock).not.toHaveBeenCalled();
  });

  it("lets an active third-party take finish cleanly if settings switch to an unavailable source mid-take", async () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "third",
    });
    sessionStopMock = vi.fn(async () => "final third-party words");
    const onTranscript = vi.fn();
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={onTranscript} />
      </CapabilitiesContext.Provider>,
    );
    await act(async () => {});
    const button = screen.getByRole("button", { name: "Voice dictation" });
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-pressed", "true");

    vi.mocked(voiceApi.getVoiceInputSettings).mockResolvedValue({
      ...voiceApi.defaultVoiceInputSettings,
      speech_source: "browser",
    });
    await act(async () => {
      window.dispatchEvent(new Event(voiceApi.VOICE_INPUT_CHANGED_EVENT));
    });
    expect(button).toHaveAttribute("aria-pressed", "true");

    // Clicking stops the active take and delivers its transcript rather than showing unavailable.
    await clickMic();
    expect(sessionStopMock).toHaveBeenCalledTimes(1);
    expect(onTranscript).toHaveBeenCalledWith("final third-party words");
    expect(showToastMock).not.toHaveBeenCalled();
    expect(button).toHaveAttribute("aria-pressed", "false");

    // Now that the take has ended, clicking explains the missing engine.
    expect(await hoverMicTooltip(button)).toHaveTextContent("Settings › Voice input");
    await clickMic();
    expect(showToastMock).toHaveBeenCalledTimes(1);
    expect(String(showToastMock.mock.calls[0]?.[0])).toContain("Settings › Voice input");
  });
});
