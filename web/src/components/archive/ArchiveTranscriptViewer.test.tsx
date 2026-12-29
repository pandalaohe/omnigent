import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type * as ChatBubblePartsModule from "@/components/chat/chatBubbleParts";
import type { Conversation } from "@/hooks/useConversations";
import type { AnyBlock, BlockContext } from "@/lib/blocks";
import type * as ItemsToBlocksModule from "@/lib/itemsToBlocks";
import type * as RenderItemsModule from "@/lib/renderItems";
import type * as RoutingModule from "@/lib/routing";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ArchiveTranscriptViewer } from "./ArchiveTranscriptViewer";

const mocks = vi.hoisted(() => ({
  fetchPage: vi.fn(),
  fetchWindow: vi.fn(),
  searchItems: vi.fn(),
  copyText: vi.fn(() => Promise.resolve()),
}));

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  INITIAL_WINDOW_ITEMS: 100,
  fetchSessionItemsPage: mocks.fetchPage,
  fetchSessionItemsWindow: mocks.fetchWindow,
  searchSessionItems: mocks.searchItems,
}));
vi.mock("@/lib/clipboard", () => ({ copyText: mocks.copyText }));
vi.mock("@/lib/routing", async (importOriginal) => ({
  ...(await importOriginal<typeof RoutingModule>()),
  useNavigate: () => vi.fn(),
  useRebasePath: () => (path: string) => path,
}));
vi.mock("@/lib/itemsToBlocks", async (importOriginal) => {
  const actual = await importOriginal<typeof ItemsToBlocksModule>();
  return {
    itemsToBlocks: (items: { type?: string }[]) => {
      if (items.some((item) => item.type === "function_call")) {
        return actual.itemsToBlocks(items as unknown as Parameters<typeof actual.itemsToBlocks>[0]);
      }
      return items.filter((item) => item.type !== "resource_event");
    },
  };
});
vi.mock("@/lib/renderItems", async (importOriginal) => {
  const actual = await importOriginal<typeof RenderItemsModule>();
  return {
    ...actual,
    buildBubbles: (items: (AnyBlock | { id: string; text?: string })[]) => {
      const blocks = items.filter((item) => "ctx" in item);
      if (blocks.length > 0) return actual.buildBubbles(blocks, null);
      return items
        .filter((item) => "id" in item)
        .map((item) => ({
          kind: "user",
          itemId: item.id,
          stableKey: item.id,
          content: [{ type: "input_text", text: item.text ?? "hello archive" }],
        }));
    },
  };
});
vi.mock("@/components/chat/chatBubbleParts", async (importOriginal) => {
  const actual = await importOriginal<typeof ChatBubblePartsModule>();
  return {
    ...actual,
    BubbleView: (props: ComponentProps<typeof actual.BubbleView>) =>
      props.bubble.kind === "assistant" ? (
        <actual.BubbleView {...props} />
      ) : (
        <div>Rendered message {props.bubble.itemId}</div>
      ),
    collectBubbleMarkdown: () => "assistant text",
  };
});

const conversation = {
  id: "conv_archive",
  title: "Research notes",
  archived: true,
  created_at: 1,
  updated_at: 2,
  agent_name: "codex",
} as Conversation;

function renderViewer(value: Conversation = conversation) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <ArchiveTranscriptViewer conversation={value} />
        </TooltipProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("ArchiveTranscriptViewer", () => {
  beforeEach(() => {
    mocks.fetchPage.mockReset().mockResolvedValue({
      items: [{ id: "msg_latest", text: "quoted insight" }],
      hasMore: false,
    });
    mocks.fetchWindow.mockReset().mockResolvedValue({
      items: [{ id: "msg_hit", text: "matching insight" }],
      anchorId: "msg_hit",
      hasOlder: true,
      hasNewer: true,
    });
    mocks.searchItems.mockReset().mockResolvedValue({
      items: [
        { id: "msg_first_hit", text: "first archive match" },
        { id: "msg_second_hit", text: "second archive match" },
      ],
      hasMore: false,
    });
    mocks.copyText.mockClear();
  });

  it("renders the normal message surface and copies a message-level deep link", async () => {
    renderViewer();

    expect(await screen.findByText("Rendered message msg_latest")).toBeInTheDocument();
    expect(screen.getByText("codex")).toHaveAttribute("title", "conv_archive");
    expect(screen.queryByText(/conv_archive/)).not.toBeInTheDocument();
    const citation = screen.getByRole("button", { name: "Copy message citation" });
    expect(citation).toHaveTextContent("Citation");
    fireEvent.click(citation);
    await waitFor(() =>
      expect(mocks.copyText).toHaveBeenCalledWith(
        expect.stringMatching(
          /^⟦Omnigent reference \| session=conv_archive \| target=item:msg_latest \| agent=codex \| host=unknown-host \| title=Research notes \| link=omnigent:\/\/[^/]+\/archive\/conv_archive\?item=msg_latest⟧\n> quoted insight$/,
        ),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Copy message link" }));

    await waitFor(() =>
      expect(mocks.copyText).toHaveBeenCalledWith(
        expect.stringMatching(/^omnigent:\/\/[^/]+\/archive\/conv_archive\?item=msg_latest$/),
      ),
    );
  });

  it("uses the exact search match to fetch a bounded transcript window", async () => {
    renderViewer({
      ...conversation,
      search_match: {
        item_id: "msg_hit",
        response_id: "resp_hit",
        created_at: 123,
        snippet: "matching insight",
      },
    });

    expect(await screen.findByText("Rendered message msg_hit")).toBeInTheDocument();
    expect(mocks.fetchWindow).toHaveBeenCalledWith("conv_archive", "msg_hit");
    expect(mocks.fetchPage).not.toHaveBeenCalled();
    expect(screen.getByText("Showing the matching conversation window")).toBeInTheDocument();
  });

  it("places only the focused file-open event in the archive window as literal text", async () => {
    const path = "reports/[notes](notes.md).html";
    const event = (id: string, target: string) => ({
      id,
      type: "resource_event",
      event_type: "artifact.open_request",
      resource_type: "panel_open",
      resource: { path: target },
    });
    mocks.fetchWindow.mockResolvedValueOnce({
      items: [
        { id: "before" },
        event("other_open", "reports/other.md"),
        event("target_open", path),
        { id: "after" },
      ],
      anchorId: "target_open",
      hasOlder: true,
      hasNewer: true,
    });
    renderViewer({
      ...conversation,
      search_match: {
        item_id: "target_open",
        response_id: "response",
        created_at: 123,
        snippet: "",
      },
    });

    const row = (await screen.findByText(path)).closest("article");
    expect(row).toHaveAttribute("data-archive-match", "true");
    expect(row).toHaveAttribute("data-archive-item", "target_open");
    expect(row).toHaveTextContent("File open requested");
    expect(row?.querySelector("a")).toBeNull();
    expect(row?.previousElementSibling).toHaveAttribute("data-archive-item", "before");
    expect(row?.nextElementSibling).toHaveAttribute("data-archive-item", "after");
    expect(screen.queryByText(/other_open|reports\/other/)).not.toBeInTheDocument();
  });

  it("highlights the assistant row when a deep link targets a later folded notice", async () => {
    const ctx = (itemId: string, responseId: string): BlockContext => ({
      itemId,
      responseId,
      agent: "codex",
      timestamp: 0,
      depth: 0,
      turn: 0,
    });
    const reply: AnyBlock = {
      type: "text_done",
      ctx: ctx("msg_parent", "resp_parent"),
      fullText: "Checking the review.",
      hasCodeBlocks: false,
    };
    const notices: AnyBlock[] = ["returned_first", "returned_latest"].map((id) => ({
      type: "native_tool",
      ctx: ctx(id, `resp_${id}`),
      toolType: "subagent_activity",
      label: "Sub-agent activity",
      data: {
        type: "resource_event",
        event_type: "session.subagent.returned",
        resource_type: "session",
        resource_id: "child",
        resource: { title: "Reviewer" },
      },
    }));
    mocks.fetchWindow.mockResolvedValueOnce({
      items: [reply, ...notices],
      hasOlder: false,
      hasNewer: false,
    });
    renderViewer({
      ...conversation,
      search_match: {
        item_id: "returned_latest",
        response_id: "resp_returned_latest",
        created_at: 123,
        snippet: "Reviewer",
      },
    });

    await waitFor(() =>
      expect(document.querySelector("[data-archive-match]")).toHaveAttribute(
        "data-archive-item",
        "msg_parent returned_first returned_latest",
      ),
    );
  });

  it("loads earlier messages when the reader scrolls upward at the top", async () => {
    mocks.fetchPage
      .mockResolvedValueOnce({
        items: [{ id: "msg_latest", text: "latest" }],
        hasMore: true,
      })
      .mockResolvedValueOnce({
        items: [{ id: "msg_earlier", text: "earlier" }],
        hasMore: false,
      });
    renderViewer();

    const transcript = await screen.findByTestId("archive-transcript");
    await screen.findByText("Rendered message msg_latest");
    fireEvent.wheel(transcript, { deltaY: -32 });

    expect(await screen.findByText("Rendered message msg_earlier")).toBeInTheDocument();
    expect(mocks.fetchPage).toHaveBeenCalledTimes(2);
  });

  it("searches the full session and exposes compact and desktop match navigation", async () => {
    renderViewer();
    fireEvent.change(screen.getByRole("searchbox", { name: "Search this archived session" }), {
      target: { value: "archive match" },
    });

    await waitFor(() =>
      expect(mocks.searchItems).toHaveBeenCalledWith("conv_archive", "archive match"),
    );
    await waitFor(() =>
      expect(mocks.fetchWindow).toHaveBeenCalledWith("conv_archive", "msg_first_hit"),
    );
    expect(screen.getByText("1 / 2")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Session search matches" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Jump to end of session" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open search match 2" }));
    await waitFor(() =>
      expect(mocks.fetchWindow).toHaveBeenCalledWith("conv_archive", "msg_second_hit"),
    );
    expect(screen.getByText("2 / 2")).toBeInTheDocument();
  });

  it("offers one-click navigation to the end", async () => {
    renderViewer();
    const transcript = await screen.findByTestId("archive-transcript");
    const scrollTo = vi.fn();
    Object.defineProperty(transcript, "scrollHeight", { configurable: true, value: 1200 });
    Object.defineProperty(transcript, "clientHeight", { configurable: true, value: 400 });
    Object.defineProperty(transcript, "scrollTo", { configurable: true, value: scrollTo });
    fireEvent.scroll(transcript);

    fireEvent.click(screen.getByRole("button", { name: "Jump to end of session" }));
    await waitFor(() => expect(scrollTo).toHaveBeenCalledWith({ top: 1200, behavior: "smooth" }));
  });

  it("shows a turn rail and jumps directly between conversation turns", async () => {
    mocks.fetchPage.mockResolvedValueOnce({
      items: [
        { id: "turn_one", text: "first turn" },
        { id: "turn_two", text: "second turn" },
        { id: "turn_three", text: "third turn" },
      ],
      hasMore: false,
    });
    renderViewer();

    await screen.findByText("Rendered message turn_three");
    expect(screen.getByRole("navigation", { name: "Conversation turns" })).toBeInTheDocument();
    expect(
      screen.getByRole("navigation", { name: "Conversation turn controls" }),
    ).toBeInTheDocument();
    const target = document.querySelector<HTMLElement>('[data-archive-turn="1"]');
    const scrollIntoView = vi.fn();
    Object.defineProperty(target, "scrollIntoView", { configurable: true, value: scrollIntoView });

    fireEvent.click(screen.getByRole("button", { name: "Jump to: second turn" }));

    expect(scrollIntoView).toHaveBeenCalledWith({ block: "start", behavior: "smooth" });
    expect(screen.getByText("2/3")).toBeInTheDocument();
  });

  it("keeps the final turn selected when it is too short to reach the reading line", async () => {
    mocks.fetchPage.mockResolvedValueOnce({
      items: [
        { id: "turn_one", text: "first turn" },
        { id: "turn_two", text: "second turn" },
        { id: "turn_three", text: "short final turn" },
      ],
      hasMore: false,
    });
    renderViewer();
    await screen.findByText("Rendered message turn_three");
    const scroller = screen.getByTestId("archive-transcript");
    Object.defineProperties(scroller, {
      scrollHeight: { configurable: true, value: 1200 },
      clientHeight: { configurable: true, value: 600 },
      scrollTop: { configurable: true, value: 600 },
    });
    const turns = [...scroller.querySelectorAll<HTMLElement>("[data-archive-turn]")];
    for (const [index, turn] of turns.entries()) {
      vi.spyOn(turn, "getBoundingClientRect").mockReturnValue({
        top: [-500, -100, 200][index],
      } as DOMRect);
    }
    fireEvent.scroll(scroller);
    expect(screen.getByText("3/3")).toBeInTheDocument();
  });

  it("copies a selected passage with the containing item deep link", async () => {
    renderViewer();

    const message = await screen.findByText("Rendered message msg_latest");
    const getSelection = vi.spyOn(window, "getSelection").mockReturnValue({
      anchorNode: message.firstChild,
      toString: () => "selected passage",
    } as Selection);

    fireEvent.mouseUp(screen.getByTestId("archive-transcript"));
    fireEvent.click(screen.getByRole("button", { name: "Copy citation" }));

    await waitFor(() =>
      expect(mocks.copyText).toHaveBeenCalledWith(
        expect.stringMatching(
          /^⟦Omnigent reference \| session=conv_archive \| target=item:msg_latest .*\?item=msg_latest⟧\n> selected passage$/,
        ),
      ),
    );
    getSelection.mockRestore();
  });

  it("clears a selected passage when the reader switches sessions", async () => {
    const rendered = renderViewer();
    const message = await screen.findByText("Rendered message msg_latest");
    const getSelection = vi.spyOn(window, "getSelection").mockReturnValue({
      anchorNode: message.firstChild,
      toString: () => "selection from the first session",
    } as Selection);
    fireEvent.mouseUp(screen.getByTestId("archive-transcript"));
    expect(screen.getByRole("button", { name: "Copy citation" })).toBeInTheDocument();

    rendered.rerender(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <TooltipProvider>
            <ArchiveTranscriptViewer conversation={{ ...conversation, id: "conv_second" }} />
          </TooltipProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Copy citation" })).not.toBeInTheDocument(),
    );
    getSelection.mockRestore();
  });

  it("formats native wrapper and pi-rpc agent_name values in the transcript header subtitle", async () => {
    const rendered = renderViewer({
      ...conversation,
      agent_name: "antigravity-native-ui",
    });

    expect(await screen.findByText("AG")).toHaveAttribute("title", "conv_archive");
    expect(screen.queryByText("antigravity-native-ui")).toBeNull();

    rendered.rerender(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <TooltipProvider>
            <ArchiveTranscriptViewer conversation={{ ...conversation, agent_name: "pi-rpc" }} />
          </TooltipProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText("Pi")).toHaveAttribute("title", "conv_archive");
    expect(screen.queryByText("pi-rpc")).toBeNull();
  });

  it("renders preserved digest and notice on cold sessions without fetching items", () => {
    renderViewer({
      ...conversation,
      id: "conv_cold_1",
      root_id: "conv_cold_1",
      title: "Cold session digest",
      storage_tier: "cold",
      archive_month: "2026-09",
      digest_text: "Opening intent: verify FTS parity\nLatest outcome: 4 DBs passed",
    });

    expect(screen.getByTestId("archive-cold-preview")).toBeInTheDocument();
    expect(screen.getByText("Cold")).toBeInTheDocument();
    expect(screen.getByText("2026-09")).toBeInTheDocument();
    expect(screen.getByText(/Opening intent: verify FTS parity/)).toBeInTheDocument();
    expect(mocks.fetchPage).not.toHaveBeenCalled();
  });

  it("plays back persisted answered question and plan cards read-only without live controls", async () => {
    mocks.fetchPage.mockResolvedValueOnce({
      hasMore: false,
      items: [
        {
          id: "fc_ask",
          type: "function_call",
          response_id: "resp_1",
          call_id: "call_ask",
          name: "AskUserQuestion",
          status: "completed",
          arguments: JSON.stringify({
            questions: [{ question: "Which mode?", options: [{ label: "Fast" }] }],
          }),
        },
        {
          id: "fco_ask",
          type: "function_call_output",
          response_id: "resp_1",
          call_id: "call_ask",
          output: '"Which mode?"="Fast"',
        },
        {
          id: "fc_plan",
          type: "function_call",
          response_id: "resp_2",
          call_id: "call_plan",
          name: "ExitPlanMode",
          status: "completed",
          arguments: JSON.stringify({ plan: "Ship v1" }),
        },
        {
          id: "fco_plan",
          type: "function_call_output",
          response_id: "resp_2",
          call_id: "call_plan",
          output: "Please split into two patches.",
        },
        {
          id: "fc_async",
          type: "function_call",
          response_id: "resp_3",
          call_id: "call_async",
          name: "request_user_input_async",
          status: "completed",
          arguments: JSON.stringify({
            questions: [{ question: "Deploy region?", options: [{ label: "us-east" }] }],
          }),
        },
        {
          id: "fco_async",
          type: "function_call_output",
          response_id: "resp_3",
          call_id: "call_async",
          output: "us-east",
        },
      ],
    });
    renderViewer();

    expect(await screen.findByText("Submitted")).toBeVisible();
    expect(screen.getByText("Plan rejected")).toBeVisible();
    expect(screen.getByTestId("plan-rejection-feedback")).toHaveTextContent(
      "Please split into two patches.",
    );
    const answered = screen.getByTestId("answered-question");
    fireEvent.click(answered.querySelector("button")!);
    expect(within(answered).getByText("Answer").nextElementSibling).toHaveTextContent("us-east");
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
  });
});
