import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { useRef, type ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { usePromptSnippetHotkeys } from "@/hooks/usePromptSnippetHotkeys";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { setShortcutRecordingActive } from "@/lib/keyboardShortcutPreferences";
import type { PromptSnippet } from "@/lib/promptSnippetPreferences";
import { useAppCommands } from "@/shell/appCommands";

const SNIPPETS: PromptSnippet[] = [
  {
    id: "snp-1",
    abbreviation: "zhd",
    title: "中文汇总",
    content: "请用中文汇报结果。",
    shortcut: { code: "Digit1", modifiers: ["alt", "shift"] },
    updatedAt: 1,
  },
];

const CLASSIC_PALETTE_SERVER_INFO = {
  ...FALLBACK_SERVER_INFO,
  features: {
    ...FALLBACK_SERVER_INFO.features,
    workspace_sidebar_v2: false,
  },
};

function Harness({
  enabled = true,
  pickerOpen = false,
  snippets = SNIPPETS,
  onTogglePicker = vi.fn(),
  onOpenPicker = vi.fn(),
  onInsertSnippet = vi.fn(),
  insideDialog = false,
  extra = null,
}: {
  enabled?: boolean;
  pickerOpen?: boolean;
  snippets?: PromptSnippet[];
  onTogglePicker?: () => void;
  onOpenPicker?: () => void;
  onInsertSnippet?: (snippet: PromptSnippet) => void;
  insideDialog?: boolean;
  extra?: ReactNode;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  usePromptSnippetHotkeys({
    enabled,
    pickerOpen,
    snippets,
    containerRef,
    onTogglePicker,
    onOpenPicker,
    onInsertSnippet,
  });

  const composer = (
    <div ref={containerRef} data-composer-card="">
      <textarea data-testid="composer-input" />
    </div>
  );

  return (
    <div>
      {insideDialog ? (
        <div role="dialog" aria-modal="true">
          {composer}
        </div>
      ) : (
        composer
      )}
      {extra}
    </div>
  );
}

describe("usePromptSnippetHotkeys", () => {
  beforeEach(() => {
    setShortcutRecordingActive(false);
    document.body.innerHTML = "";
  });

  it("opens on Alt+Shift+P and toggles closed when already open", () => {
    const onTogglePicker = vi.fn();
    const { rerender } = render(<Harness pickerOpen={false} onTogglePicker={onTogglePicker} />);

    fireEvent.keyDown(window, { code: "KeyP", key: "P", altKey: true, shiftKey: true });
    expect(onTogglePicker).toHaveBeenCalledTimes(1);

    rerender(
      <Harness
        pickerOpen
        onTogglePicker={onTogglePicker}
        extra={
          <div role="dialog" aria-modal="true">
            <div data-prompt-snippets-dialog="true">
              <input data-testid="picker-search" />
            </div>
          </div>
        }
      />,
    );
    screen.getByTestId("picker-search").focus();
    fireEvent.keyDown(window, { code: "KeyP", key: "P", altKey: true, shiftKey: true });
    expect(onTogglePicker).toHaveBeenCalledTimes(2);
  });

  it("inserts matching snippet on direct shortcut without suppressing inside an enclosing composer dialog", () => {
    const onInsertSnippet = vi.fn();
    render(<Harness insideDialog onInsertSnippet={onInsertSnippet} />);
    screen.getByTestId("composer-input").focus();

    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(onInsertSnippet).toHaveBeenCalledWith(SNIPPETS[0]);
  });

  it("yields to IME, AltGraph, xterm, recording mode, question cards, foreign dialogs, and outside inputs", () => {
    const onTogglePicker = vi.fn();
    const onInsertSnippet = vi.fn();
    const { rerender } = render(
      <Harness
        onTogglePicker={onTogglePicker}
        onInsertSnippet={onInsertSnippet}
        extra={
          <>
            <div className="xterm">
              <input data-testid="xterm-input" />
            </div>
            <div data-question-card="">
              <button type="button" data-testid="card-btn">
                Option
              </button>
            </div>
            <input data-testid="other-input" />
          </>
        }
      />,
    );

    // IME
    fireEvent.keyDown(window, {
      code: "KeyP",
      key: "Process",
      altKey: true,
      shiftKey: true,
      isComposing: true,
    });
    expect(onTogglePicker).not.toHaveBeenCalled();

    // xterm
    screen.getByTestId("xterm-input").focus();
    fireEvent.keyDown(window, { code: "KeyP", key: "P", altKey: true, shiftKey: true });
    expect(onTogglePicker).not.toHaveBeenCalled();

    // question card
    screen.getByTestId("card-btn").focus();
    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(onInsertSnippet).not.toHaveBeenCalled();

    // another text input outside composer ignores direct snippet chord
    screen.getByTestId("other-input").focus();
    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(onInsertSnippet).not.toHaveBeenCalled();

    // recording mode
    screen.getByTestId("composer-input").focus();
    setShortcutRecordingActive(true);
    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(onInsertSnippet).not.toHaveBeenCalled();
    setShortcutRecordingActive(false);

    // foreign modal overlay yields
    rerender(
      <Harness
        onTogglePicker={onTogglePicker}
        onInsertSnippet={onInsertSnippet}
        extra={<div role="dialog" aria-modal="true" />}
      />,
    );
    fireEvent.keyDown(window, { code: "Digit1", key: "!", altKey: true, shiftKey: true });
    expect(onInsertSnippet).not.toHaveBeenCalled();
  });

  it("registers Open saved prompts into classic CommandPalette via useAppCommands and unregisters on unmount", async () => {
    const onOpenPicker = vi.fn();

    function CommandsWrapper({ children }: { children: ReactNode }) {
      return (
        <CapabilitiesContext.Provider value={CLASSIC_PALETTE_SERVER_INFO}>
          <MemoryRouter>{children}</MemoryRouter>
        </CapabilitiesContext.Provider>
      );
    }

    // Pass a dedicated composer registration component with paletteSourceId.
    function PaletteComposerHarness({ mounted }: { mounted: boolean }) {
      const ref = useRef<HTMLDivElement | null>(null);
      usePromptSnippetHotkeys({
        enabled: mounted,
        pickerOpen: false,
        snippets: SNIPPETS,
        containerRef: ref,
        paletteSourceId: mounted ? "test-composer" : undefined,
        onTogglePicker: vi.fn(),
        onOpenPicker,
        onInsertSnippet: vi.fn(),
      });
      return mounted ? <div ref={ref} /> : null;
    }

    const cmdsHook = renderHook(
      () =>
        useAppCommands({
          onToggleLeftSidebar: vi.fn(),
          onToggleRightSidebar: vi.fn(),
          rightSidebarShortcutEnabled: true,
        }),
      { wrapper: CommandsWrapper },
    );

    expect(cmdsHook.result.current.some((c) => c.id === "open-prompt-snippets")).toBe(false);

    const composer = render(<PaletteComposerHarness mounted />);
    expect(cmdsHook.result.current.some((c) => c.id === "open-prompt-snippets")).toBe(true);

    const openCmd = cmdsHook.result.current.find((c) => c.id === "open-prompt-snippets");
    expect(openCmd?.label).toBe("Open saved prompts");
    await act(async () => {
      openCmd?.run();
      await Promise.resolve();
    });
    expect(onOpenPicker).toHaveBeenCalledTimes(1);

    composer.unmount();
    expect(cmdsHook.result.current.some((c) => c.id === "open-prompt-snippets")).toBe(false);
  });

  it("ignores unrelated text inputs for Alt+Shift+P, captures inside composer, and yields on reserved synced chords", () => {
    const onTogglePicker = vi.fn();
    const onInsertSnippet = vi.fn();
    const reservedSnippets: PromptSnippet[] = [
      ...SNIPPETS,
      {
        id: "snp-reserved",
        title: "Synced reserved",
        content: "Should yield",
        shortcut: { code: "KeyM", modifiers: ["control", "shift"] },
        updatedAt: 2,
      },
    ];
    render(
      <div>
        <input data-testid="foreign-text-input" />
        <Harness
          snippets={reservedSnippets}
          onTogglePicker={onTogglePicker}
          onInsertSnippet={onInsertSnippet}
        />
      </div>,
    );

    const foreignInput = screen.getByTestId("foreign-text-input");
    foreignInput.focus();
    fireEvent.keyDown(foreignInput, { code: "KeyP", key: "P", altKey: true, shiftKey: true });
    expect(onTogglePicker).not.toHaveBeenCalled();

    const composerArea = screen.getByTestId("composer-input");
    composerArea.addEventListener("keydown", (event) => {
      event.stopPropagation();
    });
    composerArea.focus();
    fireEvent.keyDown(composerArea, { code: "KeyP", key: "P", altKey: true, shiftKey: true });
    expect(onTogglePicker).toHaveBeenCalledTimes(1);

    const reservedEvent = new KeyboardEvent("keydown", {
      code: "KeyM",
      key: "M",
      ctrlKey: true,
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    composerArea.dispatchEvent(reservedEvent);
    expect(onInsertSnippet).not.toHaveBeenCalled();
    expect(reservedEvent.defaultPrevented).toBe(false);
  });
});
