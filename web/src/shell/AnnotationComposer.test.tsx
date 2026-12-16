// The owner-UI composer that collects the note for a picked element: position
// (below the pick, flipped near the bottom, clamped inside the preview) and the
// keyboard contract (Enter sends, the configured shortcut stacks, Shift+Enter adds a line,
// Escape cancel), the narrow-preview dock and the dictation hand-off.

import { act, fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { commentDelivery } from "@/lib/commentDelivery";
import { writeShortcutPreference } from "@/lib/keyboardShortcutPreferences";
import { commentDelivery } from "@/lib/commentDelivery";
import { AnnotationComposer, type AnnotationComposerProps } from "./AnnotationComposer";

const dictation = vi.hoisted(() => ({
  props: null as null | {
    questionCard?: boolean;
    onListeningChange?: (listening: boolean) => void;
    getSelection: () => { start: number; end: number };
    onChange: (text: string, caret: number) => void;
  },
}));

vi.mock("@/components/QuestionDictationControls", () => ({
  QuestionDictationControls: (props: NonNullable<typeof dictation.props>) => {
    dictation.props = props;
    return <button type="button" aria-label="Voice dictation" />;
  },
}));

function rect(x: number, y: number, w: number, h: number): DOMRect {
  return {
    x,
    y,
    left: x,
    top: y,
    width: w,
    height: h,
    right: x + w,
    bottom: y + h,
    toJSON: () => ({}),
  } as DOMRect;
}

const PREVIEW_RECT = rect(0, 0, 800, 600);
const IFRAME_RECT = rect(100, 50, 600, 400);
const COMPOSER_RECT = rect(0, 0, 320, 120);

let previewRect = PREVIEW_RECT;

beforeEach(() => {
  localStorage.clear();
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
  previewRect = PREVIEW_RECT;
  dictation.props = null;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this.getAttribute("data-testid") === "preview") return previewRect;
    if (this.tagName === "IFRAME") return IFRAME_RECT;
    if (this.getAttribute("data-testid") === "annotation-composer") return COMPOSER_RECT;
    return rect(0, 0, 0, 0);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

function renderComposer(overrides: Partial<AnnotationComposerProps> = {}) {
  const previewRef = createRef<HTMLDivElement>();
  const onSubmit = vi.fn();
  const onCancel = vi.fn();
  render(
    <div ref={previewRef} data-testid="preview">
      <AnnotationComposer
        label="div.filter-menu > button.option"
        viewportRect={{ x: 120, y: 80, w: 100, h: 30 }}
        previewRef={previewRef}
        iframe={document.createElement("iframe")}
        onSubmit={onSubmit}
        onCancel={onCancel}
        {...overrides}
      />
    </div>,
  );
  return {
    composer: screen.getByTestId("annotation-composer"),
    textarea: screen.getByPlaceholderText("What should change?"),
    onSubmit,
    onCancel,
  };
}

describe("AnnotationComposer position", () => {
  it("sits below the picked rect with the 8 px gap in preview coordinates", () => {
    const { composer } = renderComposer();

    expect(composer.style.left).toBe("220px");
    expect(composer.style.top).toBe("168px");
    expect(composer.style.visibility).toBe("");
  });

  it("flips above the target when below would overflow the preview", () => {
    const { composer } = renderComposer({
      viewportRect: { x: 120, y: 400, w: 100, h: 30 },
    });

    // 450 top + 30 h + 8 gap + 120 box = 608 > 600 - 8: flip to 450 - 120 - 8.
    expect(composer.style.top).toBe("322px");
  });

  it("clamps the box inside the preview horizontally", () => {
    const { composer } = renderComposer({
      viewportRect: { x: 650, y: 80, w: 100, h: 30 },
    });

    // The pick's left maps to 750; the box clamps to 800 - 320 - 8.
    expect(composer.style.left).toBe("472px");
  });
});

describe("AnnotationComposer content and keys", () => {
  it.each(["button", "Enter"])("binds Insert to the displayed action via %s", (source) => {
    commentDelivery.write("cursor");
    const { textarea, onSubmit } = renderComposer();
    // Another window changed the preference, before this window got the storage event.
    localStorage.removeItem(commentDelivery.storageKey);
    if (source === "button") fireEvent.click(screen.getByRole("button", { name: /Insert/ }));
    else fireEvent.keyDown(textarea, { key: "Enter", code: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("", "insert");
  });

  it("shows the full label on a truncated mono line and autofocuses the textarea", () => {
    const { composer, textarea } = renderComposer();

    const label = composer.querySelector("[title]")!;
    expect(label.textContent).toBe("div.filter-menu > button.option");
    expect(label.getAttribute("title")).toBe("div.filter-menu > button.option");
    expect(label.className).toContain("truncate");
    expect(label.className).toContain("font-mono");
    expect(textarea).toHaveFocus();
  });

  it("sends on Enter, stacks on Command+Enter, and keeps Shift+Enter a newline", () => {
    const { textarea, onSubmit } = renderComposer();
    fireEvent.change(textarea, { target: { value: "needs work" } });

    fireEvent.keyDown(textarea, { key: "Enter", shiftKey: true });
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.keyDown(textarea, { key: "Enter", isComposing: true });
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("needs work", "send");

    fireEvent.keyDown(textarea, { key: "Enter", metaKey: true });
    expect(onSubmit).toHaveBeenLastCalledWith("needs work", "stack");

    fireEvent.keyDown(textarea, { key: "Enter", ctrlKey: true });
    expect(onSubmit).toHaveBeenCalledTimes(2);
  });

  it.each(["Win32", "Linux x86_64"])(
    "stacks with Alt+Enter and displays the live chord on %s",
    (platform) => {
      vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
      const { textarea, onSubmit } = renderComposer();
      const stack = screen.getByRole("button", { name: "Stack Alt+↵" });
      expect(stack).toHaveAttribute("aria-keyshortcuts", "Alt+Enter");
      fireEvent.keyDown(textarea, { key: "Enter", altKey: true });
      expect(onSubmit).toHaveBeenCalledWith("", "stack");
      act(() =>
        writeShortcutPreference("stackComment", {
          common: [{ code: "KeyJ", modifiers: ["control", "shift"] }],
        }),
      );
      expect(stack).toHaveAttribute("aria-keyshortcuts", "Control+Shift+J");
      fireEvent.keyDown(textarea, { key: "Enter", altKey: true });
      fireEvent.keyDown(textarea, {
        key: "j",
        code: "KeyJ",
        ctrlKey: true,
        shiftKey: true,
        isComposing: true,
      });
      expect(onSubmit).toHaveBeenCalledTimes(1);
      fireEvent.keyDown(textarea, { key: "j", code: "KeyJ", ctrlKey: true, shiftKey: true });
      expect(onSubmit).toHaveBeenCalledTimes(2);
      act(() => writeShortcutPreference("stackComment", { enabled: false }));
      expect(screen.getByRole("button", { name: "Stack" })).not.toHaveAttribute(
        "aria-keyshortcuts",
      );
      fireEvent.keyDown(textarea, { key: "Enter", altKey: true });
      expect(onSubmit).toHaveBeenCalledTimes(2);
    },
  );

  it("cancels on Escape without submitting", () => {
    const { textarea, onSubmit, onCancel } = renderComposer();

    fireEvent.keyDown(textarea, { key: "Escape" });

    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("hides the Send shortcut while plain Enter belongs to Stack", () => {
    const { textarea, onSubmit } = renderComposer();
    act(() =>
      writeShortcutPreference("stackComment", { common: [{ code: "Enter", modifiers: [] }] }),
    );
    expect(screen.getByRole("button", { name: "Stack ↵" })).toHaveAttribute(
      "aria-keyshortcuts",
      "Enter",
    );
    expect(screen.getByRole("button", { name: /^Send$/ })).not.toHaveAttribute("aria-keyshortcuts");
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).toHaveBeenLastCalledWith("", "stack");
    act(() => writeShortcutPreference("stackComment", { enabled: false }));
    expect(screen.getByRole("button", { name: "Send ↵" })).toHaveAttribute(
      "aria-keyshortcuts",
      "Enter",
    );
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).toHaveBeenLastCalledWith("", "send");
  });

  it("claims Escape from its buttons too, so the panel never closes the tab", () => {
    const { onCancel } = renderComposer();
    const escape = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    screen.getByRole("button", { name: "Stack ⌘↵" }).dispatchEvent(escape);
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(escape.defaultPrevented).toBe(true);
  });

  it("submits through the Stack and Send buttons", () => {
    const { textarea, onSubmit } = renderComposer();
    fireEvent.change(textarea, { target: { value: "via button" } });

    fireEvent.click(screen.getByRole("button", { name: "Stack ⌘↵" }));
    expect(onSubmit).toHaveBeenLastCalledWith("via button", "stack");

    fireEvent.click(screen.getByRole("button", { name: "Send ↵" }));
    expect(onSubmit).toHaveBeenLastCalledWith("via button", "send");
  });

  it("ignores the hidden Stack shortcut in cursor (insert) mode while plain Enter inserts", () => {
    act(() => commentDelivery.set("cursor"));
    try {
      const { textarea, onSubmit } = renderComposer();
      act(() =>
        writeShortcutPreference("stackComment", {
          common: [{ code: "KeyJ", modifiers: ["ctrl", "shift"] }],
        }),
      );
      expect(screen.getByRole("button", { name: "Insert ↵" })).toHaveAttribute(
        "aria-keyshortcuts",
        "Enter",
      );
      const stackBtn = screen.getByRole("button", { name: /Stack/, hidden: true });
      expect(stackBtn).not.toBeVisible();
      expect(stackBtn).not.toHaveAttribute("aria-keyshortcuts");

      fireEvent.change(textarea, { target: { value: "cursor note" } });
      fireEvent.keyDown(textarea, { key: "j", code: "KeyJ", ctrlKey: true, shiftKey: true });
      expect(onSubmit).not.toHaveBeenCalled();

      fireEvent.keyDown(textarea, { key: "Enter" });
      expect(onSubmit).toHaveBeenCalledTimes(1);
      expect(onSubmit).toHaveBeenLastCalledWith("cursor note", "insert");
    } finally {
      act(() => commentDelivery.set("batch"));
    }
  });
});

describe("AnnotationComposer narrow dock", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("docks to the bottom as a full-width bar in a window under 640 px", () => {
    vi.stubGlobal("innerWidth", 390);
    previewRect = rect(0, 0, 390, 700);
    const { composer, textarea } = renderComposer();

    expect(composer.dataset.docked).toBe("true");
    expect(composer.className).toContain("inset-x-0");
    expect(composer.className).toContain("bottom-0");
    expect(composer.className).not.toContain("w-80");
    expect(composer.style.left).toBe("");
    expect(composer.style.visibility).toBe("");
    expect(screen.getByRole("button", { name: "Send ↵" }).className).toContain("min-h-9");
    expect(textarea).toHaveFocus();
  });

  it("keeps floating in a desktop side panel that fits it", () => {
    vi.stubGlobal("innerWidth", 1280);
    previewRect = rect(0, 0, 420, 600);
    const { composer } = renderComposer();
    expect(composer.dataset.docked).toBeUndefined();
    expect(composer.className).toContain("w-80");
  });

  it("docks in a desktop side panel too narrow for the floating box", () => {
    vi.stubGlobal("innerWidth", 1280);
    previewRect = rect(0, 0, 300, 600);
    const { composer } = renderComposer();
    expect(composer.dataset.docked).toBe("true");
  });
});

describe("AnnotationComposer dictation", () => {
  it("uses the plain-box dictation mode and writes the take into the note", () => {
    const { textarea, onSubmit } = renderComposer();
    expect(screen.getByRole("button", { name: "Voice dictation" })).toBeInTheDocument();
    expect(dictation.props?.questionCard).toBe(false);

    fireEvent.change(textarea, { target: { value: "make it " } });
    act(() => dictation.props!.onChange("make it blue", 12));
    expect(textarea).toHaveValue("make it blue");

    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("make it blue", "send");
  });

  it("holds Stack, Send and the box keys while a take is listening", () => {
    const { textarea, onSubmit, onCancel } = renderComposer();
    fireEvent.change(textarea, { target: { value: "draft" } });
    act(() => dictation.props!.onListeningChange!(true));

    expect(screen.getByRole("button", { name: "Stack ⌘↵" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Send ↵" })).toBeDisabled();
    fireEvent.keyDown(textarea, { key: "Enter" });
    fireEvent.keyDown(textarea, { key: "Enter", metaKey: true });
    fireEvent.keyDown(textarea, { key: "Escape" });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onCancel).not.toHaveBeenCalled();

    // A held or modified Escape the take ignores is still kept from the panel.
    const held = new KeyboardEvent("keydown", {
      key: "Escape",
      repeat: true,
      bubbles: true,
      cancelable: true,
    });
    screen.getByRole("button", { name: "Voice dictation" }).dispatchEvent(held);
    expect(held.defaultPrevented).toBe(true);
    expect(onCancel).not.toHaveBeenCalled();

    act(() => dictation.props!.onListeningChange!(false));
    expect(screen.getByRole("button", { name: "Send ↵" })).toBeEnabled();
    fireEvent.keyDown(textarea, { key: "Enter", metaKey: true });
    expect(onSubmit).toHaveBeenCalledWith("draft", "stack");
  });
});
