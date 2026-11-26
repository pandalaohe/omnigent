import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  CHAT_FIND_REQUEST_EVENT,
  FILE_FIND_OWNER_ATTRIBUTE,
  isEscapeOwnerOpen,
  requestChatFind,
} from "@/lib/hotkeys";
import { useChatStore } from "@/store/chatStore";
import type { AnyBlock } from "@/lib/blocks";
import {
  Transcript,
  findShortcutRoute,
  isNativeFindShortcut,
  type TranscriptProps,
} from "./Transcript";
import {
  CHAT_FIND_HIGHLIGHT_ALL,
  CHAT_FIND_HIGHLIGHT_CURRENT,
  ChatFindBar,
  useChatFindHighlight,
} from "./ChatFindBar";
import * as sessionsApi from "@/lib/sessionsApi";

// Track virtualizer scrollToIndex calls so tests prove virtualized off-screen jumps work.
const scrollToIndexMock = vi.fn();

vi.mock("@tanstack/react-virtual", () => ({
  measureElement: () => 120,
  useVirtualizer: ({
    count,
    getItemKey,
  }: {
    count: number;
    getItemKey: (index: number) => string;
  }) => {
    // Only mount the last 3 rows to simulate a virtualized long transcript where
    // early rows are NOT rendered in the DOM.
    const startIndex = Math.max(0, count - 3);
    const virtualItems = Array.from({ length: count - startIndex }, (_, offset) => {
      const index = startIndex + offset;
      return {
        index,
        key: getItemKey(index),
        start: index * 120,
        end: (index + 1) * 120,
        size: 120,
      };
    });
    return {
      getVirtualItems: () => virtualItems,
      getTotalSize: () => count * 120,
      range: count > 0 ? { startIndex, endIndex: count - 1 } : null,
      scrollOffset: startIndex * 120,
      scrollElement: null,
      itemSizeCache: new Map(),
      measurementsCache: [],
      measureElement: () => {},
      resizeItem: () => {},
      getVirtualItemForOffset: () => virtualItems.at(-1),
      getOffsetForIndex: (index: number) => [index * 120, "start"],
      scrollToIndex: scrollToIndexMock,
    };
  },
}));

function makeUserBlock(itemId: string, text: string): AnyBlock {
  return {
    type: "user_message",
    content: [{ type: "input_text", text }],
    ctx: { itemId, responseId: "", turn: 0, agent: "", depth: 0, timestamp: 0 },
  };
}

function makeAssistantBlock(responseId: string, itemId: string, text: string): AnyBlock {
  return {
    type: "text_done",
    fullText: text,
    hasCodeBlocks: false,
    ctx: { itemId, responseId, turn: 0, agent: "", depth: 0, timestamp: 0 },
  };
}

function renderTranscript(overrides: Partial<TranscriptProps> = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const scrollerEl = document.createElement("div");
  document.body.appendChild(scrollerEl);
  const props: TranscriptProps = {
    hostId: null,
    setConversationEl: () => {},
    containerEl: null,
    scroller: {
      el: scrollerEl,
      isAtBottom: true,
      scrollToBottom: vi.fn(),
      stopScroll: vi.fn(),
      state: { isAtBottom: true, escapedFromLock: false, scrollTop: 0 },
    } as unknown as TranscriptProps["scroller"],
    setScroller: () => {},
    sendScrollNonce: 0,
    hasMoreHistory: false,
    loadingMoreHistory: false,
    isMobileViewport: false,
    showsWorking: false,
    agentsError: null,
    sandboxLaunching: false,
    conversationId: "conv-find-1",
    scrollToBottomOnSessionOpen: false,
    openedConversationIdRef: { current: "conv-find-1" },
    spacerMeasureRef: { current: null },
    ...overrides,
  };
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <div data-chat-surface="">
          <Transcript {...props} />
        </div>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("findShortcutRoute & surface guards", () => {
  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("rejects Shift+Mod+F so workspace content search keeps its shortcut", () => {
    expect(
      isNativeFindShortcut({
        key: "f",
        metaKey: true,
        ctrlKey: false,
        altKey: false,
        shiftKey: true,
        defaultPrevented: false,
      }),
    ).toBe(false);
    expect(
      findShortcutRoute(
        {
          key: "f",
          metaKey: true,
          ctrlKey: false,
          altKey: false,
          shiftKey: true,
          defaultPrevented: false,
        },
        { showTerminal: false, findInput: null, fileOwnsFind: false, isMac: true },
      ),
    ).toBeNull();
  });

  it("leaves Ctrl+F to the composer on macOS and routes Cmd+F to chat find", () => {
    const composer = document.createElement("textarea");
    document.body.appendChild(composer);
    composer.focus();

    expect(
      findShortcutRoute(
        {
          key: "f",
          metaKey: false,
          ctrlKey: true,
          altKey: false,
          shiftKey: false,
          defaultPrevented: false,
        },
        {
          showTerminal: false,
          findInput: null,
          fileOwnsFind: false,
          activeElement: composer,
          isMac: true,
        },
      ),
    ).toBeNull();

    expect(
      findShortcutRoute(
        {
          key: "f",
          metaKey: true,
          ctrlKey: false,
          altKey: false,
          shiftKey: false,
          defaultPrevented: false,
        },
        {
          showTerminal: false,
          findInput: null,
          fileOwnsFind: false,
          activeElement: composer,
          isMac: true,
        },
      ),
    ).toBe("chat");
  });

  it("routes Ctrl+F to chat find on Windows/Linux", () => {
    expect(
      findShortcutRoute(
        {
          key: "f",
          metaKey: false,
          ctrlKey: true,
          altKey: false,
          shiftKey: false,
          defaultPrevented: false,
        },
        { showTerminal: false, findInput: null, fileOwnsFind: false, isMac: false },
      ),
    ).toBe("chat");
  });

  it("yields Cmd/Ctrl+F when terminal, file viewer, Monaco, workspace rail, or dialog owns focus", () => {
    const cmdF = {
      key: "f",
      metaKey: true,
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
      defaultPrevented: false,
    };

    // Terminal-first terminal view
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: true,
        findInput: null,
        fileOwnsFind: false,
        isMac: true,
      }),
    ).toBeNull();

    // Active file viewer
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: true,
        isMac: true,
      }),
    ).toBeNull();

    // Focused xterm / terminal-view
    document.body.innerHTML =
      '<div data-testid="terminal-view"><textarea class="xterm-helper-textarea"></textarea></div>';
    const xtermInput = document.querySelector("textarea")!;
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: xtermInput,
        isMac: true,
      }),
    ).toBeNull();

    // Focused Monaco editor
    document.body.innerHTML = '<div class="monaco-editor"><textarea></textarea></div>';
    const monacoInput = document.querySelector("textarea")!;
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: monacoInput,
        isMac: true,
      }),
    ).toBeNull();

    // Focused workspace rail (e.g. PR Changes tab)
    document.body.innerHTML =
      '<aside aria-label="Workspace"><button id="pr-btn">Changes</button></aside>';
    const railBtn = document.getElementById("pr-btn")!;
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: railBtn,
        isMac: true,
      }),
    ).toBeNull();

    // Focused dialog
    document.body.innerHTML = '<div role="dialog"><input id="dlg-in" /></div>';
    const dlgIn = document.getElementById("dlg-in")!;
    dlgIn.focus();
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: dlgIn,
        isMac: true,
      }),
    ).toBeNull();
  });

  it("falls through to native find on a second Mod+F while the find input already has focus", () => {
    const findInput = document.createElement("input");
    document.body.appendChild(findInput);
    expect(
      findShortcutRoute(
        {
          key: "f",
          metaKey: true,
          ctrlKey: false,
          altKey: false,
          shiftKey: false,
          defaultPrevented: false,
        },
        {
          showTerminal: false,
          findInput,
          fileOwnsFind: false,
          activeElement: findInput,
          isMac: true,
        },
      ),
    ).toBe("native");
  });
});

describe("ChatFindBar component", () => {
  it("handles Enter, Shift+Enter, Escape, buttons, and ignores IME composing keys", () => {
    const onStep = vi.fn();
    const onClose = vi.fn();
    const onQueryChange = vi.fn();
    const inputRef = { current: null as HTMLInputElement | null };

    render(
      <ChatFindBar
        query="alpha"
        onQueryChange={onQueryChange}
        activeIndex={1}
        total={4}
        inputRef={inputRef}
        onStep={onStep}
        onClose={onClose}
      />,
    );

    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("2 of 4");
    expect(isEscapeOwnerOpen()).toBe(true);

    const input = screen.getByRole("textbox", { name: "Find in conversation" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onStep).toHaveBeenCalledWith(1);

    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(onStep).toHaveBeenCalledWith(-1);

    // IME composing Enter must not step.
    onStep.mockClear();
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(onStep).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Previous match" }));
    expect(onStep).toHaveBeenCalledWith(-1);

    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    expect(onStep).toHaveBeenCalledWith(1);

    fireEvent.keyDown(input, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("Transcript Find integration", () => {
  beforeEach(() => {
    scrollToIndexMock.mockClear();
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    useChatStore.setState({
      conversationId: "conv-find-1",
      blocks: [
        makeUserBlock("u-0", "Early offscreen alpha needle"),
        makeAssistantBlock("r-1", "a-1", "Middle filler reply one"),
        makeUserBlock("u-2", "Middle filler question two"),
        makeAssistantBlock("r-3", "a-3", "Middle filler reply three"),
        makeUserBlock("u-4", "Recent alpha match"),
        makeAssistantBlock("r-5", "a-5", "Latest alpha conclusion"),
      ],
      pendingUserMessages: [],
      failedInputs: [],
      activeResponse: null,
      interruptedResponseIds: [],
      sessionStatus: "idle",
      status: "idle",
      todos: [],
      startup: null,
      hasMoreHistory: false,
      loadingMoreHistory: false,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    document.body.innerHTML = "";
  });

  it("opens on Cmd+F, reaches off-screen virtualized bubbles, steps Enter/Shift+Enter, and closes on Esc", () => {
    renderTranscript();

    // Virtualizer only mounted the last 3 bubbles; u-0 is NOT in the DOM, while r-5 is.
    expect(screen.queryByText(/Early offscreen alpha needle/)).toBeNull();
    expect(screen.getByText(/Latest alpha conclusion/)).toBeInTheDocument();

    const openEvent = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(openEvent);
    });
    expect(openEvent.defaultPrevented).toBe(true);

    const input = screen.getByRole("textbox", { name: "Find in conversation" });
    expect(input).toHaveFocus();

    fireEvent.change(input, { target: { value: "alpha" } });

    // Finds all 3 matches including off-screen bubble index 0, starting at newest (3 of 3).
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("3 of 3");
    expect(scrollToIndexMock).toHaveBeenCalledWith(5, { align: "center" });

    // Enter wraps from newest (index 5) to oldest off-screen bubble (index 0).
    scrollToIndexMock.mockClear();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 3");
    expect(scrollToIndexMock).toHaveBeenCalledWith(0, { align: "center" });

    // Shift+Enter wraps back to 3 of 3, then steps to 2 of 3.
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("3 of 3");
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("2 of 3");

    // Esc closes the find bar.
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByTestId("chat-find-bar")).toBeNull();
  });

  it("opens via header requestChatFind() for phone/touch without keyboard shortcut", () => {
    renderTranscript({ isMobileViewport: true });

    act(() => {
      requestChatFind();
    });

    const input = screen.getByRole("textbox", { name: "Find in conversation" });
    expect(input).toHaveFocus();
  });

  it("does not intercept Cmd+F while a file viewer owns find", () => {
    renderTranscript();
    const viewer = document.createElement("aside");
    viewer.setAttribute(FILE_FIND_OWNER_ATTRIBUTE, "");
    document.body.appendChild(viewer);

    const event = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(event);
    });

    expect(event.defaultPrevented).toBe(false);
    expect(screen.queryByTestId("chat-find-bar")).toBeNull();
  });

  it("queries server /items/search and pages loadMoreHistory when stepping to an unloaded older match", async () => {
    const loadMoreHistory = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ hasMoreHistory: true, loadMoreHistory });
    const searchSpy = vi.spyOn(sessionsApi, "searchSessionItems").mockResolvedValue({
      items: [
        {
          id: "u-older-unloaded",
          type: "message",
          role: "user",
          content: [{ type: "input_text", text: "alpha from ancient history" }],
          response_id: null,
        } as unknown as sessionsApi.SessionItemSearchResult["items"][number],
      ],
      hasMore: false,
    });

    renderTranscript({ hasMoreHistory: true });
    act(() => {
      requestChatFind();
    });

    const input = screen.getByRole("textbox", { name: "Find in conversation" });
    fireEvent.change(input, { target: { value: "alpha" } });

    await waitFor(() => expect(searchSpy).toHaveBeenCalledWith("conv-find-1", "alpha"));
    await waitFor(() => expect(screen.getByTestId("chat-find-count")).toHaveTextContent("4 of 4"));

    // Step Enter to wrap to index 0 (the unloaded older match), triggering loadMoreHistory().
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 4");
    await waitFor(() => expect(loadMoreHistory).toHaveBeenCalled());
  });
  it("paints CSS Custom Highlights for all matches and the current match, and clears on close", () => {
    const highlightsMap = new Map<string, unknown>();
    class FakeHighlight {
      ranges: Range[];
      constructor(...ranges: Range[]) {
        this.ranges = ranges;
      }
    }
    const origCss = globalThis.CSS;
    const origHighlight = (globalThis as { Highlight?: unknown }).Highlight;
    Object.defineProperty(globalThis, "CSS", {
      configurable: true,
      value: {
        escape: origCss?.escape ?? ((s: string) => s),
        highlights: highlightsMap,
      },
    });
    Object.defineProperty(globalThis, "Highlight", {
      configurable: true,
      value: FakeHighlight,
    });

    function HighlightHarness({
      query,
      activeBubbleKey,
      activeOccurrence,
      root,
    }: {
      query: string;
      activeBubbleKey: string | null;
      activeOccurrence: number;
      root: HTMLElement | null;
    }) {
      useChatFindHighlight({
        query,
        activeBubbleKey,
        activeAnchorId: null,
        activeOccurrence,
        jumpNonce: 1,
        root,
      });
      return null;
    }

    const root = document.createElement("div");
    root.innerHTML =
      '<div data-bubble-key="user:u-1"><p>alpha one alpha two</p></div>' +
      '<div data-bubble-key="assistant:r-1"><p>alpha three</p></div>';
    document.body.appendChild(root);

    try {
      const view = render(
        <HighlightHarness
          query="alpha"
          activeBubbleKey="user:u-1"
          activeOccurrence={1}
          root={root}
        />,
      );
      const current = highlightsMap.get(CHAT_FIND_HIGHLIGHT_CURRENT) as FakeHighlight | undefined;
      const rest = highlightsMap.get(CHAT_FIND_HIGHLIGHT_ALL) as FakeHighlight | undefined;
      expect(current?.ranges).toHaveLength(1);
      expect(current?.ranges[0]?.toString()).toBe("alpha");
      expect(rest?.ranges).toHaveLength(2);

      // Closing (empty query) clears both highlight layers.
      view.rerender(
        <HighlightHarness query="" activeBubbleKey={null} activeOccurrence={0} root={root} />,
      );
      expect(highlightsMap.has(CHAT_FIND_HIGHLIGHT_CURRENT)).toBe(false);
      expect(highlightsMap.has(CHAT_FIND_HIGHLIGHT_ALL)).toBe(false);
    } finally {
      Object.defineProperty(globalThis, "CSS", { configurable: true, value: origCss });
      if (origHighlight === undefined) {
        delete (globalThis as { Highlight?: unknown }).Highlight;
      } else {
        Object.defineProperty(globalThis, "Highlight", {
          configurable: true,
          value: origHighlight,
        });
      }
      root.remove();
    }
  });

  it("dispatches CHAT_FIND_REQUEST_EVENT from requestChatFind()", () => {
    const listener = vi.fn();
    window.addEventListener(CHAT_FIND_REQUEST_EVENT, listener);
    try {
      requestChatFind();
      expect(listener).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener(CHAT_FIND_REQUEST_EVENT, listener);
    }
  });
});
