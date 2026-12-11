// Cmd/Ctrl+Enter accepts the newest pending accept/decline prompt; skips
// already-responded prompts and AskUserQuestion (which needs an explicit
// choice); platform-aware (only ⌘ on macOS, only Ctrl on Win/Linux); ignores
// bare Enter, Alt/Shift-modified Enter, and a chord landing in a text field
// that holds a draft (a send intent, not a verdict).

import { cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const submitApproval = vi.fn();
let blocks: Record<string, unknown>[] = [];
vi.mock("@/store/chatStore", () => ({
  useChatStore: { getState: () => ({ blocks, submitApproval }) },
}));
let embedded = false;
vi.mock("@/lib/embedded", () => ({ useIsEmbedded: () => embedded }));
// The drawer's own tree stands in as one folder button.
vi.mock("@/shell/FilesPanel", () => ({
  FilesPanel: () => <button type="button">src</button>,
}));

import { AskUserQuestionForm } from "@/components/blocks/AskUserQuestionForm";
import { castAskUserQuestionPayload } from "@/lib/askUserQuestion";
import { setEmbedRoot } from "@/lib/host";
import { setShortcutRecordingActive } from "@/lib/keyboardShortcutPreferences";
import { FilesPanelDrawer } from "@/shell/FilesPanelDrawer";
import { CodeMirrorComposerInput } from "@/components/composer/engine/testing/codeMirrorComposer";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  OWNS_COMMAND_ENTER_ATTRIBUTE,
  useApprovalPromptOnScreen,
  useApproveHotkey,
} from "./useApproveHotkey";

/** Dispatch a keydown that reaches window from body (default: Cmd+Enter). */
function press(
  mods: Partial<Pick<KeyboardEvent, "metaKey" | "ctrlKey" | "altKey" | "shiftKey">> = {
    metaKey: true,
  },
  key = "Enter",
): void {
  document.body.dispatchEvent(
    new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...mods }),
  );
}

beforeEach(() => {
  submitApproval.mockClear();
  blocks = [];
});
afterEach(() => {
  cleanup();
  blocks = [];
  embedded = false;
  setEmbedRoot(null);
});

describe("useApproveHotkey", () => {
  const pending = { type: "elicitation", elicitationId: "e1", status: "pending" };

  const FIELD_SCHEMA = {
    type: "object",
    properties: { branch: { type: "string" } },
    required: ["branch"],
  };

  it.each([
    ["Enter", { metaKey: true }, "accept"],
    ["Escape", {}, "decline"],
  ])("binds %s to the displayed Codex command", (key, mods, action) => {
    const codexCommand = { requestFingerprint: "new command" };
    blocks = [{ ...pending, codexCommand }];
    renderHook(() => useApproveHotkey(true));
    const card = renderHook(
      ({ fingerprint }) => useApprovalPromptOnScreen("e1", true, fingerprint),
      {
        initialProps: { fingerprint: "old command" },
      },
    );
    press(mods, key);
    expect(submitApproval).not.toHaveBeenCalled();
    card.rerender({ fingerprint: "new command" });
    press(mods, key);
    expect(submitApproval).toHaveBeenCalledExactlyOnceWith("e1", action, {
      request_fingerprint: "new command",
    });
  });

  it("does not accept a prompt that asks for fields", () => {
    // The card disables Submit until the required fields are answered. A
    // keystroke that accepts anyway walks around that gate and sends the
    // server none of what it asked for.
    blocks = [{ ...pending, requestedSchema: FIELD_SCHEMA }];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("does not reach past a form to accept an older binary prompt", () => {
    // The newest prompt is the one on screen. Accepting an older one while
    // someone fills in a form approves something they cannot see.
    blocks = [
      { type: "elicitation", elicitationId: "old", status: "pending" },
      { ...pending, elicitationId: "form", requestedSchema: FIELD_SCHEMA },
    ];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it.each(["sending", "unconfirmed", "ready"])(
    "only considers the newest pending approval when its delivery is %s",
    (state) => {
      blocks = [
        { ...pending, elicitationId: "older", nativeDelivery: { state: "ready" } },
        { ...pending, elicitationId: "newer", nativeDelivery: { state } },
      ];
      renderHook(() => useApproveHotkey(true));
      press();
      if (state === "ready") {
        expect(submitApproval).toHaveBeenCalledExactlyOnceWith("newer", "accept");
      } else {
        expect(submitApproval).not.toHaveBeenCalled();
      }
    },
  );

  it("still accepts a bare consent prompt that names no fields", () => {
    blocks = [{ ...pending, requestedSchema: { type: "object" } }];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
  });

  it("Cmd+Enter accepts the pending approval (macOS)", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
  });

  it("leaves Command+Enter to the shortcut recorder even with a pending approval", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    setShortcutRecordingActive(true);
    try {
      press();
      expect(submitApproval).not.toHaveBeenCalled();
    } finally {
      setShortcutRecordingActive(false);
    }
    press();
    expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
  });

  it("Ctrl+Enter accepts on Windows/Linux", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(false));
    press({ ctrlKey: true });
    expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
  });

  it("ignores Ctrl+Enter on macOS (only ⌘↵ fires there)", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    press({ ctrlKey: true });
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("accepts the most recent pending approval", () => {
    blocks = [
      { type: "elicitation", elicitationId: "old", status: "pending" },
      { type: "text" },
      { type: "elicitation", elicitationId: "new", status: "pending" },
    ];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).toHaveBeenCalledWith("new", "accept");
  });

  it("ignores already-responded prompts", () => {
    blocks = [{ type: "elicitation", elicitationId: "e1", status: "responded" }];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("skips AskUserQuestion (needs an explicit choice)", () => {
    blocks = [{ type: "elicitation", elicitationId: "q1", status: "pending", askUserQuestion: {} }];
    renderHook(() => useApproveHotkey(true));
    press();
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("ignores bare Enter and Alt/Shift-modified Enter", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    press({}); // bare Enter
    press({ metaKey: true, shiftKey: true });
    press({ metaKey: true, altKey: true });
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("does not accept from a textarea holding a draft (send intent)", () => {
    // The user was typing when the prompt appeared. Ctrl+Enter is their
    // send chord (the ONLY one under the Mod+Enter preference); it must
    // never resolve a prompt that mounted moments earlier.
    blocks = [pending];
    renderHook(() => useApproveHotkey(false));
    const ta = document.createElement("textarea");
    ta.value = "deploying the fix, hold on";
    document.body.appendChild(ta);
    try {
      ta.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(submitApproval).not.toHaveBeenCalled();
    } finally {
      ta.remove();
    }
  });

  it("does not accept from an empty field marked as holding a draft (attachments/mentions)", () => {
    // A draft isn't only text: pending attachments or @-mentions make the
    // composer sendable with an empty value, and it advertises that via
    // data-has-draft. The chord is still a send intent there, not a verdict.
    blocks = [pending];
    renderHook(() => useApproveHotkey(false));
    const ta = document.createElement("textarea");
    ta.dataset.hasDraft = "true";
    document.body.appendChild(ta);
    try {
      ta.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(submitApproval).not.toHaveBeenCalled();
    } finally {
      ta.remove();
    }
  });

  it("still accepts from a focused checkbox (its constant value is not a draft)", () => {
    // A checkbox's value defaults to "on" without any user composition; a
    // chord from there is a verdict, not a send intent, and must not be
    // suppressed by the drafting guard.
    blocks = [pending];
    renderHook(() => useApproveHotkey(false));
    const box = document.createElement("input");
    box.type = "checkbox";
    document.body.appendChild(box);
    try {
      box.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
    } finally {
      box.remove();
    }
  });

  it("yields when the chord lands inside a question card", () => {
    // The card owns ⌘↵ there — its binding advances or submits. Accepting the
    // approval behind it would resolve a prompt the user is not looking at.
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    const card = document.createElement("div");
    card.setAttribute("data-question-card", "");
    const field = document.createElement("textarea");
    card.appendChild(field);
    document.body.appendChild(card);
    try {
      field.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          metaKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(submitApproval).not.toHaveBeenCalled();
    } finally {
      card.remove();
    }
  });

  it("still accepts from an empty text field (no draft, no send intent)", () => {
    // Post-send, focus can legitimately sit in the cleared composer; an
    // empty field carries no draft, so the chord keeps meaning "approve".
    blocks = [pending];
    renderHook(() => useApproveHotkey(false));
    const ta = document.createElement("textarea");
    document.body.appendChild(ta);
    try {
      ta.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
    } finally {
      ta.remove();
    }
  });

  it("yields to a question card so primary+Enter advances it instead of accepting the approval", () => {
    // A plain approval newer than the card must not win while the user is
    // answering: the card's own binding owns ⌘↵ there.
    blocks = [
      { type: "elicitation", elicitationId: "question", status: "pending", askUserQuestion: {} },
      { type: "elicitation", elicitationId: "plain", status: "pending" },
    ];
    const payload = castAskUserQuestionPayload({
      questions: [
        { question: "First?", options: [{ label: "A" }, { label: "B" }] },
        { question: "Second?", options: [{ label: "C" }] },
      ],
    });
    if (payload === null) throw new Error("expected a payload");

    function ApproveHost() {
      useApproveHotkey(false);
      return null;
    }
    render(
      <>
        <AskUserQuestionForm
          questions={payload.questions}
          onSubmit={() => {}}
          onReject={() => {}}
        />
        <ApproveHost />
      </>,
    );

    const textarea = screen.getByTestId("ask-user-question-custom-input");
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "Enter", code: "Enter", ctrlKey: true });

    expect(submitApproval).not.toHaveBeenCalled();
    expect(screen.getByTestId("ask-user-question-progress")).toHaveTextContent("Question 2 of 2");
  });
});

describe("useApproveHotkey Esc", () => {
  const pending = { type: "elicitation", elicitationId: "e1", status: "pending" };
  // The prompt's card, which is on screen unless a test unmounts it.
  let card: { unmount: () => void };

  beforeEach(() => {
    card = renderHook(() => useApprovalPromptOnScreen("e1", true));
  });

  afterEach(() => {
    card.unmount();
    document.body.innerHTML = "";
  });

  it("leaves a prompt alone once its card is off screen, as after leaving the chat", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    card.unmount();
    press({}, "Escape");
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it("leaves Escape to an open select", async () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    Element.prototype.scrollIntoView ??= () => {};
    render(
      <Select defaultOpen defaultValue="first">
        <SelectTrigger aria-label="Account">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="first">First account</SelectItem>
          <SelectItem value="second">Second account</SelectItem>
        </SelectContent>
      </Select>,
    );
    const option = await screen.findByRole("option", { name: "First account" });
    fireEvent.keyDown(option, { key: "Escape" });
    expect(submitApproval).not.toHaveBeenCalled();
  });

  function pressEscapeFrom(target: HTMLElement): KeyboardEvent {
    target.focus();
    const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    target.dispatchEvent(event);
    return event;
  }

  function mount(html: string, selector: string): HTMLElement {
    document.body.innerHTML = html;
    return document.querySelector<HTMLElement>(selector)!;
  }

  it("declines the newest plain prompt", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    press({}, "Escape");
    expect(submitApproval).toHaveBeenCalledWith("e1", "decline");
  });

  it("declines from the chat composer unless its suggestion list is open", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    const composer = mount("<div data-composer-card><textarea></textarea></div>", "textarea");
    expect(pressEscapeFrom(composer).defaultPrevented).toBe(true);
    expect(submitApproval).toHaveBeenCalledTimes(1);

    composer.closest<HTMLElement>("[data-composer-card]")!.dataset.suggestionsOpen = "true";
    pressEscapeFrom(composer);
    expect(submitApproval).toHaveBeenCalledTimes(1);
  });

  it("leaves question prompts and other text fields alone", () => {
    blocks = [{ ...pending, askUserQuestion: {} }];
    renderHook(() => useApproveHotkey(true));
    press({}, "Escape");
    expect(submitApproval).not.toHaveBeenCalled();

    blocks = [pending];
    pressEscapeFrom(mount('<input type="search" />', "input"));
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it.each(["src", "Files", "composer"])(
    "leaves Escape to the open Files drawer with focus on %s",
    (focused) => {
      blocks = [pending];
      renderHook(() => useApproveHotkey(true));
      const onClose = vi.fn();
      render(
        <>
          {/* The header toggle and the composer sit outside the drawer. */}
          <button type="button">Files</button>
          <div data-composer-card="">
            <textarea aria-label="composer" />
          </div>
          <FilesPanelDrawer
            open
            onClose={onClose}
            onFileSelect={vi.fn()}
            flatView={false}
            showHidden={false}
            onShowHiddenChange={vi.fn()}
            sort="recent"
            onSortChange={vi.fn()}
          />
        </>,
      );
      const target =
        focused === "composer"
          ? screen.getByLabelText("composer")
          : screen.getByRole("button", { name: focused });
      target.focus();
      fireEvent.keyDown(target, { key: "Escape" });
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(submitApproval).not.toHaveBeenCalled();
    },
  );

  it("leaves Escape to an open panel that closes on it, such as Execution Logs, wherever focus is", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    document.body.innerHTML =
      '<aside data-escape-owner=""><button>Close</button></aside><nav><button>Other</button></nav>';
    const panelClose = vi.fn();
    const onWindowEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") panelClose();
    };
    window.addEventListener("keydown", onWindowEscape);
    try {
      pressEscapeFrom(screen.getByRole("button", { name: "Close" }));
      pressEscapeFrom(screen.getByRole("button", { name: "Other" }));
      expect(panelClose).toHaveBeenCalledTimes(2);
      expect(submitApproval).not.toHaveBeenCalled();

      // Once the panel has closed, Escape declines again.
      document.querySelector("aside")!.remove();
      pressEscapeFrom(screen.getByRole("button", { name: "Other" }));
      expect(submitApproval).toHaveBeenCalledWith("e1", "decline");
    } finally {
      window.removeEventListener("keydown", onWindowEscape);
    }
  });

  it("embedded, declines only for Escape pressed inside the app", () => {
    blocks = [pending];
    embedded = true;
    document.body.innerHTML = '<div id="app"><button>In app</button></div><button>Host</button>';
    setEmbedRoot(document.getElementById("app"));
    renderHook(() => useApproveHotkey(true));
    const hostHandler = vi.fn();
    const host = screen.getByRole("button", { name: "Host" });
    host.addEventListener("keydown", hostHandler);

    expect(pressEscapeFrom(host).defaultPrevented).toBe(false);
    expect(hostHandler).toHaveBeenCalledTimes(1);
    expect(submitApproval).not.toHaveBeenCalled();

    pressEscapeFrom(screen.getByRole("button", { name: "In app" }));
    expect(submitApproval).toHaveBeenCalledWith("e1", "decline");
  });

  it("yields to an open dialog", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    pressEscapeFrom(mount('<div role="dialog"><button>Close</button></div>', "button"));
    expect(submitApproval).not.toHaveBeenCalled();
  });

  it.each([
    ["a fullscreen diagram", "<div data-fullscreen-overlay></div>"],
    ["the model/effort preview", "<div data-cycle-preview></div>"],
  ])("yields to %s open with focus outside it", (_name, html) => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    document.body.innerHTML = html;
    press({}, "Escape");
    expect(submitApproval).not.toHaveBeenCalled();
  });
});

describe("useApproveHotkey with an owner of ⌘↵", () => {
  const pending = { type: "elicitation", elicitationId: "e1", status: "pending" };
  const owners: HTMLElement[] = [];
  afterEach(() => {
    for (const owner of owners.splice(0)) owner.remove();
  });

  function pressIn(target: HTMLElement, mac: boolean): void {
    target.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "Enter",
        bubbles: true,
        cancelable: true,
        metaKey: mac,
        ctrlKey: !mac,
      }),
    );
  }

  /** A marked owner of the chord and the element inside it a keypress starts from. */
  function markedOwner(shape: string): { owner: HTMLElement; target: HTMLElement } {
    const owner = document.createElement(shape === "a button" ? "button" : "div");
    owner.setAttribute(OWNS_COMMAND_ENTER_ATTRIBUTE, "");
    if (shape === "a button") {
      const inside = document.createElement("span");
      owner.append(inside);
      return { owner, target: inside };
    }
    // A code editor's surface, with an empty file or a read-only one.
    const editor = document.createElement("div");
    editor.className = "cm-editor";
    owner.append(editor);
    const field = document.createElement("div");
    field.contentEditable = shape === "a code editor with an empty file" ? "true" : "false";
    field.tabIndex = 0;
    field.textContent = shape === "a code editor with an empty file" ? "" : "const a = 1;";
    editor.append(field);
    return { owner, target: field };
  }

  it.each([
    ["a button", true],
    ["a button", false],
    ["a code editor with an empty file", true],
    ["a code editor with a read-only file", true],
  ])(
    "leaves the chord to %s marked as owning it, and answers elsewhere (macOS: %s)",
    (shape, mac) => {
      blocks = [pending];
      renderHook(() => useApproveHotkey(mac));
      const { owner, target } = markedOwner(shape);
      document.body.append(owner);
      owners.push(owner);
      pressIn(target, mac);
      expect(submitApproval).not.toHaveBeenCalled();
      press(mac ? { metaKey: true } : { ctrlKey: true });
      expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
    },
  );

  it("accepts from an empty CodeMirror chat composer, which doesn't own the chord", () => {
    blocks = [pending];
    renderHook(() => useApproveHotkey(true));
    const { container } = render(
      <CodeMirrorComposerInput aria-label="Message the agent" value="" />,
    );
    const content = container.querySelector<HTMLElement>(".cm-content")!;
    content.focus();
    pressIn(content, true);
    expect(submitApproval).toHaveBeenCalledWith("e1", "accept");
  });
});
