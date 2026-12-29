import { useState } from "react";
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
import {
  resetShortcutPreference,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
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

// Track virtualizer scrollToIndex calls and shift the mounted window on jump
// so tests verify both off-screen indexing and real row mounting on jump.
let virtualWindowStart: number | null = null;
let notifyVirtualWindow: (() => void) | null = null;
const scrollToIndexMock = vi.fn((index: number) => {
  virtualWindowStart = index;
  notifyVirtualWindow?.();
});

vi.mock("@tanstack/react-virtual", () => ({
  measureElement: () => 120,
  useVirtualizer: ({
    count,
    getItemKey,
  }: {
    count: number;
    getItemKey: (index: number) => string;
  }) => {
    const [, setTick] = useState(0);
    notifyVirtualWindow = () => setTick((t) => t + 1);
    // Only mount 3 rows at a time to simulate a virtualized long transcript.
    const startIndex =
      virtualWindowStart === null
        ? Math.max(0, count - 3)
        : Math.min(Math.max(0, virtualWindowStart), Math.max(0, count - 3));
    const endExclusive = Math.min(count, startIndex + 3);
    const virtualItems = Array.from(
      { length: Math.max(0, endExclusive - startIndex) },
      (_, offset) => {
        const index = startIndex + offset;
        return {
          index,
          key: getItemKey(index),
          start: index * 120,
          end: (index + 1) * 120,
          size: 120,
        };
      },
    );
    return {
      getVirtualItems: () => virtualItems,
      getTotalSize: () => count * 120,
      range:
        virtualItems.length > 0
          ? { startIndex: virtualItems[0]!.index, endIndex: virtualItems.at(-1)!.index }
          : null,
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
    resetShortcutPreference("searchWorkspaceContents");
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

  it("requires chat surface ownership when focus or last click is outside [data-chat-surface]", () => {
    document.body.innerHTML =
      '<aside aria-label="Conversations"><input id="sidebar-search" /></aside>' +
      '<div data-chat-surface=""><textarea id="composer"></textarea></div>';
    const sidebarInput = document.getElementById("sidebar-search")!;
    const composer = document.getElementById("composer")!;
    const cmdF = {
      key: "f",
      code: "KeyF",
      metaKey: true,
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
      defaultPrevented: false,
    };

    // Focused sidebar search input outside [data-chat-surface] must NOT open chat find.
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: sidebarInput,
        isMac: true,
      }),
    ).toBeNull();

    // Focus dropped to body after clicking outside chat must NOT open chat find.
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: document.body,
        lastPointerOutsideChat: true,
        isMac: true,
      }),
    ).toBeNull();

    // Focus inside [data-chat-surface] or on body after interacting with chat opens chat find.
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: composer,
        isMac: true,
      }),
    ).toBe("chat");
    expect(
      findShortcutRoute(cmdF, {
        showTerminal: false,
        findInput: null,
        fileOwnsFind: false,
        activeElement: document.body,
        lastPointerOutsideChat: false,
        isMac: true,
      }),
    ).toBe("chat");
  });

  it("yields Mod+F when searchWorkspaceContents is remapped to Mod+F while workspace rail is mounted", () => {
    document.body.innerHTML = '<aside aria-label="Workspace"></aside>';
    writeShortcutPreference("searchWorkspaceContents", {
      common: [{ code: "KeyF", modifiers: ["primary"] }],
    });
    expect(
      findShortcutRoute(
        {
          key: "f",
          code: "KeyF",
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
          isMac: true,
        },
      ),
    ).toBeNull();

    // Without the workspace rail mounted, chat keeps Mod+F.
    document.body.innerHTML = "";
    expect(
      findShortcutRoute(
        {
          key: "f",
          code: "KeyF",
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
          isMac: true,
        },
      ),
    ).toBe("chat");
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
    virtualWindowStart = null;
    scrollToIndexMock.mockClear();
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    useChatStore.setState({
      conversationId: "conv-find-1",
      oldestItemId: "u-0",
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
      hasMoreHistory: false,
      loadingMoreHistory: false,
    });
  });

  afterEach(() => {
    notifyVirtualWindow = null;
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

    // Enter wraps from newest (index 5) to oldest off-screen bubble (index 0) and mounts it.
    scrollToIndexMock.mockClear();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 3");
    expect(scrollToIndexMock).toHaveBeenCalledWith(0, { align: "center" });
    expect(screen.getByText(/Early offscreen alpha needle/)).toBeInTheDocument();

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

  it("returns focus to returnFocusTo when Find in chat closes after opening from a menu", () => {
    renderTranscript();
    const trigger = document.createElement("button");
    trigger.textContent = "Conversation actions";
    const transientItem = document.createElement("div");
    transientItem.tabIndex = -1;
    document.body.append(trigger, transientItem);
    try {
      transientItem.focus();
      act(() => {
        requestChatFind({ returnFocusTo: trigger });
      });
      // Simulate the menu item unmounting right after selection.
      transientItem.remove();

      const input = screen.getByRole("textbox", { name: "Find in conversation" });
      expect(input).toHaveFocus();

      fireEvent.keyDown(input, { key: "Escape" });
      expect(screen.queryByTestId("chat-find-bar")).toBeNull();
      expect(trigger).toHaveFocus();

      // Re-invoking from the menu while the bar is already open also updates returnFocusTo.
      trigger.blur();
      act(() => {
        requestChatFind();
      });
      act(() => {
        requestChatFind({ returnFocusTo: trigger });
      });
      const reopenedInput = screen.getByRole("textbox", { name: "Find in conversation" });
      expect(reopenedInput).toHaveFocus();
      fireEvent.keyDown(reopenedInput, { key: "Escape" });
      expect(screen.queryByTestId("chat-find-bar")).toBeNull();
      expect(trigger).toHaveFocus();
    } finally {
      trigger.remove();
      transientItem.remove();
    }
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

  it("queries server /items/search, pages loadMoreHistory, and mounts the arrived older match", async () => {
    const loadMoreHistory = vi.fn().mockImplementation(async () => {
      const current = useChatStore.getState();
      useChatStore.setState({
        blocks: [
          makeUserBlock("u-older-unloaded", "alpha from ancient history"),
          ...current.blocks,
        ],
        oldestItemId: "u-older-unloaded",
        hasMoreHistory: false,
        loadingMoreHistory: false,
      });
    });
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

    // Step Enter to wrap to index 0 (unloaded match): triggers loadMoreHistory,
    // prepends the page, resolves to the loaded match, and mounts it in the virtualizer.
    scrollToIndexMock.mockClear();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 4");
    await waitFor(() => expect(loadMoreHistory).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByText(/alpha from ancient history/)).toBeInTheDocument());
    expect(scrollToIndexMock).toHaveBeenCalledWith(0, { align: "center" });
  });

  it("surfaces older search failures and retries cleanly on click", async () => {
    useChatStore.setState({
      hasMoreHistory: true,
      loadMoreHistory: async () => {
        useChatStore.setState(({ blocks }) => ({
          blocks: [makeUserBlock("u-older-retry", "only-in-older"), ...blocks],
          oldestItemId: "u-older-retry",
          hasMoreHistory: false,
        }));
      },
    });
    const searchSpy = vi
      .spyOn(sessionsApi, "searchSessionItems")
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce({
        items: [
          {
            id: "u-older-retry",
            type: "message",
            role: "user",
            content: [{ type: "input_text", text: "only-in-older" }],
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
    fireEvent.change(input, { target: { value: "only-in-older" } });

    await waitFor(() =>
      expect(screen.getByTestId("chat-find-count")).toHaveTextContent("Older search failed"),
    );
    const retryBtn = screen.getByTestId("chat-find-retry");
    fireEvent.click(retryBtn);

    await waitFor(() => expect(searchSpy).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 1"));
    await waitFor(() => expect(screen.getByText("only-in-older")).toBeInTheDocument());
    expect(screen.queryByTestId("chat-find-retry")).toBeNull();
  });

  it("preserves selection and offers force-retry when loadMoreHistory fails", async () => {
    const loadMoreHistory = vi.fn().mockImplementation(async (_sid, opts?: { force?: boolean }) => {
      if (!opts?.force) {
        useChatStore.setState({ hasMoreHistory: false, loadingMoreHistory: false });
        return;
      }
      const current = useChatStore.getState();
      useChatStore.setState({
        blocks: [makeUserBlock("u-older-fail", "alpha recovered"), ...current.blocks],
        oldestItemId: "u-older-fail",
        hasMoreHistory: false,
        loadingMoreHistory: false,
      });
    });
    useChatStore.setState({ hasMoreHistory: true, loadMoreHistory });
    vi.spyOn(sessionsApi, "searchSessionItems").mockResolvedValue({
      items: [
        {
          id: "u-older-fail",
          type: "message",
          role: "user",
          content: [{ type: "input_text", text: "alpha recovered" }],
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
    await waitFor(() => expect(screen.getByTestId("chat-find-count")).toHaveTextContent("4 of 4"));

    // Step to the unloaded match; first load fails and flips hasMoreHistory to false.
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("chat-find-retry")).toBeInTheDocument());
    // Selection stays on the unloaded match instead of discarding server hits.
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 4+");

    // Stepping away and back to the unloaded match keeps Retry available until paging recovers.
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("2 of 4+");
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.getByTestId("chat-find-count")).toHaveTextContent("1 of 4+");
    expect(screen.getByTestId("chat-find-retry")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("chat-find-retry"));
    await waitFor(() =>
      expect(loadMoreHistory).toHaveBeenCalledWith("conv-find-1", { force: true }),
    );
    await waitFor(() => expect(screen.getByText(/alpha recovered/)).toBeInTheDocument());
  });

  it("resolves active highlight by item id and occurrence, and retries centering until geometry settles", () => {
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

    let rectCalls = 0;
    const origRangeProtoRect = Range.prototype.getBoundingClientRect;
    Range.prototype.getBoundingClientRect = function () {
      rectCalls += 1;
      // First paint reports 0x0 (fold still measuring), second paint reports real geometry below viewport.
      if (rectCalls === 1) {
        return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 } as DOMRect;
      }
      return { top: 900, bottom: 920, left: 0, right: 80, width: 80, height: 20 } as DOMRect;
    };

    const rafQueue: FrameRequestCallback[] = [];
    const rafSpy = vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    });

    function HighlightHarness({
      query,
      activeBubbleKey,
      activeItemId,
      activeOccurrence,
      activeOccurrenceInItem,
      root,
    }: {
      query: string;
      activeBubbleKey: string | null;
      activeItemId?: string | null;
      activeOccurrence: number;
      activeOccurrenceInItem?: number;
      root: HTMLElement | null;
    }) {
      useChatFindHighlight({
        query,
        activeBubbleKey,
        activeAnchorId: null,
        activeItemId,
        activeOccurrence,
        activeOccurrenceInItem,
        jumpNonce: 1,
        root,
      });
      return null;
    }

    const root = document.createElement("div");
    root.getBoundingClientRect = () =>
      ({ top: 0, bottom: 400, left: 0, right: 600, width: 600, height: 400 }) as DOMRect;
    root.scrollTop = 0;
    root.innerHTML =
      '<div data-bubble-key="assistant:r-1">' +
      '<div class="tool-header">alpha tool chrome</div>' +
      '<div data-find-item-id="a-1"><p>alpha one alpha two</p></div>' +
      "</div>";
    document.body.appendChild(root);

    try {
      const view = render(
        <HighlightHarness
          query="alpha"
          activeBubbleKey="assistant:r-1"
          activeItemId="a-1"
          activeOccurrence={1}
          activeOccurrenceInItem={1}
          root={root}
        />,
      );
      const current = highlightsMap.get(CHAT_FIND_HIGHLIGHT_CURRENT) as FakeHighlight | undefined;
      const rest = highlightsMap.get(CHAT_FIND_HIGHLIGHT_ALL) as FakeHighlight | undefined;
      expect(current?.ranges).toHaveLength(1);
      // Selected the 2nd occurrence inside [data-find-item-id="a-1"], not tool chrome.
      expect(current?.ranges[0]?.startOffset).toBe(10);
      expect(rest?.ranges).toHaveLength(2);
      // First paint saw 0x0 geometry and scheduled a RAF retry instead of giving up.
      expect(root.scrollTop).toBe(0);
      expect(rafQueue.length).toBeGreaterThan(0);

      act(() => {
        rafQueue.shift()?.(16);
      });
      // Once geometry settled, the range was centered inside the 400px scroller.
      expect(root.scrollTop).toBeGreaterThan(500);

      // Closing (empty query) clears both highlight layers.
      view.rerender(
        <HighlightHarness query="" activeBubbleKey={null} activeOccurrence={0} root={root} />,
      );
      expect(highlightsMap.has(CHAT_FIND_HIGHLIGHT_CURRENT)).toBe(false);
      expect(highlightsMap.has(CHAT_FIND_HIGHLIGHT_ALL)).toBe(false);
    } finally {
      rafSpy.mockRestore();
      Range.prototype.getBoundingClientRect = origRangeProtoRect;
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
