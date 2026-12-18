import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BlockStream } from "@/lib/blockStream";
import type * as Identity from "@/lib/identity";
import { ApprovalCard } from "@/components/blocks/ApprovalCard";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { parseEvent } from "@/lib/sse";
import { DiscussionAsk, schemaOptions } from "./DiscussionAsk";
import { ArchivedDiscussionLinks, DiscussionRows, HeldMessageBanner } from "./DiscussionLinks";
import { DiscussionView } from "./DiscussionView";
import { SummaryCard } from "./SummaryCard";
import { summaryFromItem, type Discussion } from "./api";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: fetchMock,
}));
afterEach(() => {
  cleanup();
  fetchMock.mockReset();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
const options = [
  { choice: "extend_rounds", label: "+1 round" },
  { choice: "custom", label: "Custom amount" },
  { choice: "wrap_up", label: "Wrap up" },
];
const discussion: Discussion = {
  id: "meeting",
  starting_session_id: "parent",
  question: "Index offline?",
  status: "asking",
  round: 2,
  max_rounds: 2,
  read_only: false,
  settings: { at_limit: "ask" },
  clock_checkpoint_s: 120,
  max_time_s: 600,
  seats: [{ letter: "A", role: "moderator", session_id: "parent", state: "done" }],
  decision: {},
  decision_version: 1,
  contributions: [],
  contributions_next_cursor: null,
  open_ask: { ask_id: "choice-1", options, hit_limits: ["rounds"] },
  summary: null,
  stop_reason: null,
  evidence: [
    {
      id: "E1",
      authorized: false,
      title: "hidden title",
      excerpt: "hidden excerpt",
      by_seat: "A",
      round: 1,
      source: "private",
    },
  ],
};
const summary = {
  discussion_id: "meeting",
  starting_session_id: "parent",
  question: "Index offline?",
  settled_points: [{ text: "Keep local filtering" }],
  evidence_ids: ["E1"],
};
function mount(
  component: React.ReactNode,
  enabled = true,
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } }),
) {
  return render(
    <MemoryRouter>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { discussions: enabled } }}>
        <QueryClientProvider client={client}>{component}</QueryClientProvider>
      </CapabilitiesProvider>
    </MemoryRouter>,
  );
}

describe("discussion decisions", () => {
  it("follows an approval arriving between contributions only while reading the bottom", async () => {
    const client = new QueryClient();
    const approval = {
      seat_session_id: "seat-b",
      seat_letter: "B",
      seat_title: "Review",
      elicitation_id: "first",
      event: { elicitation_id: "first", params: { message: "Run test?" } },
    };
    fetchMock
      .mockResolvedValueOnce(Response.json(discussion))
      .mockResolvedValueOnce(Response.json({ ...discussion, pending_approvals: [approval] }))
      .mockResolvedValueOnce(Response.json(discussion));
    mount(
      <TooltipProvider>
        <DiscussionView session="parent" id="meeting" canEdit />
      </TooltipProvider>,
      true,
      client,
    );
    const stream = (await screen.findByText("暂无发言")).parentElement!.parentElement!;
    Object.defineProperties(stream, {
      scrollHeight: { value: 1000 },
      clientHeight: { value: 300 },
    });
    stream.scrollTop = 700;
    fireEvent.scroll(stream);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["discussion"] });
    });
    await screen.findByText("Seat B · Review");
    expect(stream.scrollTop).toBe(1000);
    stream.scrollTop = 300;
    fireEvent.scroll(stream);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["discussion"] });
    });
    await waitFor(() => expect(screen.queryByText("Seat B · Review")).toBeNull());
    expect(stream.scrollTop).toBe(300);
  });
  it("routes a mirrored verdict to its own seat and lets the user retry a failed submission", async () => {
    const current = {
      ...discussion,
      pending_approvals: [
        {
          seat_session_id: "seat-b",
          seat_letter: "B",
          seat_title: "Search",
          elicitation_id: "permission",
          event: {
            elicitation_id: "permission",
            params: { message: "Run search?", phase: "tool_call", allow_auto_mode: true },
          },
        },
      ],
    };
    fetchMock
      .mockResolvedValueOnce(Response.json(current))
      .mockResolvedValueOnce(Response.json({ message: "offline" }, { status: 503 }))
      .mockResolvedValueOnce(Response.json(current))
      .mockResolvedValueOnce(Response.json({ queued: false }))
      .mockResolvedValueOnce(Response.json(discussion));
    mount(
      <TooltipProvider>
        <DiscussionView session="parent" id="meeting" canEdit />
      </TooltipProvider>,
    );
    await screen.findByText("Seat B · Search");
    fireEvent.click(screen.getByText(/switch Seat B to auto mode/));
    await screen.findByText("提交失败，请重试");
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/sessions/seat-b/elicitations/permission/resolve");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      action: "accept",
      content: { allow_auto_mode: true },
    });
    fireEvent.click(screen.getByText("Reject"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({ action: "decline" });
    await waitFor(() => expect(screen.queryByText("Seat B · Search")).toBeNull());
  });
  it("reads redacted full evidence on demand and drops it when record access changes", async () => {
    const client = new QueryClient();
    fetchMock
      .mockResolvedValueOnce(
        Response.json({
          ...discussion,
          evidence: [{ ...discussion.evidence[0], authorized: true, redacted: true }],
        }),
      )
      .mockResolvedValueOnce(
        Response.json({ id: "E1", full_text: "Filtered result", redacted: true }),
      )
      .mockResolvedValueOnce(Response.json(discussion));
    mount(<DiscussionView session="parent" id="meeting" canEdit={false} />, true, client);
    fireEvent.click(await screen.findByText("查看全文"));
    await screen.findByText("Filtered result");
    expect(screen.getAllByText("已脱敏")).toHaveLength(2);
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/discussions/meeting/evidence/1/full");
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["discussion"] });
    });
    await screen.findByText(/无权查看此证据/);
    expect(screen.queryByText("Filtered result")).toBeNull();
    expect(screen.queryByText("查看全文")).toBeNull();
  });
  it("preserves the recipient and draft through a failed refresh and manual retry", async () => {
    const client = new QueryClient();
    const current = {
      ...discussion,
      seats: [
        ...discussion.seats,
        { letter: "B", role: "member", session_id: "seat", state: "ready" },
      ],
    };
    fetchMock
      .mockResolvedValueOnce(Response.json(current))
      .mockResolvedValueOnce(Response.json({ message: "Offline" }, { status: 503 }))
      .mockResolvedValueOnce(Response.json(current))
      .mockResolvedValueOnce(Response.json({ queued: true }))
      .mockResolvedValueOnce(Response.json(current));
    mount(<DiscussionView session="parent" id="meeting" canEdit />, true, client);
    fireEvent.click(await screen.findByRole("button", { name: "B" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "One question" } });
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["discussion"] });
    });
    fireEvent.click(await screen.findByText("重试"));
    const input = await screen.findByRole("textbox");
    expect((input as HTMLTextAreaElement).value).toBe("One question");
    fireEvent.click(screen.getByLabelText("发送插话"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({
      action: "interject",
      target: "B",
      text: "One question",
    });
  });
  it("does not flash previously authorized evidence while revalidating on return", async () => {
    const client = new QueryClient();
    const previous = { ...discussion, evidence: [{ ...discussion.evidence[0], authorized: true }] };
    fetchMock
      .mockResolvedValueOnce(Response.json(previous))
      .mockResolvedValueOnce(Response.json(discussion));
    const view = <DiscussionView session="parent" id="meeting" canEdit />;
    const first = mount(view, true, client);
    await screen.findByText("hidden excerpt");
    first.unmount();
    mount(view, true, client);
    expect(screen.queryByText("hidden excerpt")).toBeNull();
    await screen.findByText(/无权查看此证据/);
    expect(screen.queryByText("hidden excerpt")).toBeNull();
  });
  it("discovers a discussion created after the row was loaded, and stops on errors", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        callback: IntersectionObserverCallback;
        constructor(callback: IntersectionObserverCallback) {
          this.callback = callback;
        }
        observe() {
          this.callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            {} as IntersectionObserver,
          );
        }
        disconnect() {}
      },
    );
    fetchMock
      .mockResolvedValueOnce(Response.json({ items: [] }))
      .mockResolvedValueOnce(Response.json({ items: [discussion] }))
      .mockResolvedValueOnce(Response.json({}, { status: 403 }));
    mount(<DiscussionRows active session="parent" onNavigate={vi.fn()} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30010);
    });
    expect(screen.getByRole("link").textContent).toContain("Index offline?");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
  it("submits an Inbox card through the existing approval callback", () => {
    const submit = vi.fn();
    mount(
      <TooltipProvider>
        <ApprovalCard
          elicitationId="ask"
          phase="discussion_ask"
          message="Extend?"
          policyName="discussion_ask"
          contentPreview=""
          requestedSchema={{
            type: "object",
            properties: {
              choice: {
                type: "string",
                enum: ["extend_minutes", "custom", "wrap_up"],
                enumNames: ["+5 minutes", "Custom amount", "Wrap up"],
              },
              rounds: { type: "integer", minimum: 0 },
              minutes: { type: "integer", minimum: 0 },
            },
            required: ["choice"],
          }}
          status="pending"
          response={null}
          onSubmit={submit}
        />
      </TooltipProvider>,
    );
    fireEvent.click(screen.getByText("+5 minutes"));
    expect(submit).toHaveBeenCalledWith("ask", "accept", { choice: "extend_minutes" });
  });
  it("uses server options and dismisses without choosing wrap up", () => {
    const answer = vi.fn(),
      dismiss = vi.fn();
    const choices = schemaOptions({
      properties: {
        choice: {
          enum: ["extend_rounds", "custom", "wrap_up"],
          enumNames: ["+1 round", "Custom amount", "Wrap up"],
        },
      },
    });
    render(<DiscussionAsk options={choices} onAnswer={answer} onDismiss={dismiss} />);
    fireEvent.click(screen.getByText("+1 round"));
    expect(answer).toHaveBeenCalledWith({ choice: "extend_rounds" });
    fireEvent.click(screen.getByText("稍后决定"));
    expect(dismiss).toHaveBeenCalledOnce();
    expect(answer).toHaveBeenCalledOnce();
    expect(screen.queryByRole("spinbutton")).toBeNull();
  });
  it("requires an integer extension that lifts a hit limit", () => {
    const answer = vi.fn();
    render(<DiscussionAsk options={options} onAnswer={answer} hitLimits={["rounds"]} />);
    fireEvent.click(screen.getByText("自定义"));
    const [r, m] = screen.getAllByRole("spinbutton");
    const submit = screen.getByText("确认追加");
    fireEvent.change(m, { target: { value: "5" } });
    fireEvent.click(submit);
    fireEvent.change(r, { target: { value: "1.5" } });
    fireEvent.click(submit);
    expect(answer).not.toHaveBeenCalled();
    fireEvent.change(r, { target: { value: "3" } });
    fireEvent.click(submit);
    expect(answer).toHaveBeenCalledWith({ choice: "custom", rounds: 3, minutes: 5 });
  });
  it("retires the ask when the record switches to read-only", async () => {
    fetchMock
      .mockResolvedValueOnce(Response.json(discussion))
      .mockResolvedValueOnce(Response.json({ status: "closing" }))
      .mockResolvedValueOnce(
        Response.json({
          ...discussion,
          status: "adjourned",
          read_only: true,
          open_ask: null,
          summary,
        }),
      );
    mount(<DiscussionView session="parent" id="meeting" canEdit />);
    fireEvent.click(await screen.findByText("收尾散会"));
    await screen.findByText("讨论已散会 · 只读");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      action: "answer_ask",
      choice: "wrap_up",
      ask_id: "choice-1",
    });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByText("自定义")).toBeNull();
    expect(screen.getByText("Keep local filtering")).toBeTruthy();
    expect(screen.queryByText("hidden title")).toBeNull();
  });
  it("keeps viewers read only and loads the remaining contributions", async () => {
    fetchMock
      .mockResolvedValueOnce(Response.json({ ...discussion, contributions_next_cursor: "next" }))
      .mockResolvedValueOnce(
        Response.json({
          ...discussion,
          contributions: [
            {
              id: "2",
              seat_letter: "A",
              round: 2,
              text: "Later response",
              stance: "agree",
              created_at: 123000,
              cites: [],
            },
          ],
        }),
      );
    mount(<DiscussionView session="parent" id="meeting" canEdit={false} />);
    await screen.findByText("Later response");
    expect(fetchMock.mock.calls[1][0]).toContain("after=next");
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByText("收尾散会")).toBeNull();
  });
});

describe("discussion in session history", () => {
  it("allows retry after a later archive page fails", async () => {
    const page = { items: [discussion], next_cursor: "more" };
    fetchMock
      .mockResolvedValueOnce(Response.json(page))
      .mockResolvedValueOnce(Response.json({}, { status: 503 }))
      .mockResolvedValueOnce(Response.json(page));
    mount(<ArchivedDiscussionLinks session="parent" />);
    fireEvent.click(await screen.findByText("更多讨论"));
    fireEvent.click(await screen.findByText("讨论加载失败，重试"));
    expect((await screen.findByRole("link")).textContent).toContain("Index offline?");
  });
  it("links an archived seat to its starter without exposing a denied record", async () => {
    fetchMock.mockImplementation(async (url: string) =>
      url.startsWith("/v1/sessions/")
        ? Response.json({ items: [] })
        : url.split("?")[0] === "/v1/discussions/hidden"
          ? Response.json({}, { status: 403 })
          : Response.json(discussion),
    );
    const first = mount(<ArchivedDiscussionLinks session="seat" seatOf="meeting" />);
    expect((await screen.findByRole("link")).getAttribute("href")).toBe(
      "/c/parent?discussion=meeting",
    );
    first.unmount();
    mount(<ArchivedDiscussionLinks session="seat" seatOf="hidden" />);
    await screen.findByText(/记录不可用/);
    expect(screen.queryByRole("link")).toBeNull();
  });
  it("renders a persisted summary and the live item through the same block path", () => {
    const item = {
      type: "resource_event",
      id: "card",
      status: "completed",
      response_id: "response",
      event_type: "session.discussion.summary",
      resource_type: "discussion_summary",
      resource: summary,
    };
    expect(summaryFromItem({ ...item, resource_type: "other" })).toBeNull();
    const event = parseEvent("response.output_item.done", { item });
    expect(event?.type).toBe("discussion_summary");
    for (const blocks of [
      itemsToBlocks([item]),
      new BlockStream().reduceSync(event ? [event] : []),
    ]) {
      expect(buildBubbles(blocks, null)).toMatchObject([
        { kind: "assistant", items: [{ kind: "discussion_summary", summary }] },
      ]);
    }
  });
  it("hides the summary when disabled", () => {
    mount(<SummaryCard summary={summary} />, false);
    expect(screen.queryByText("Keep local filtering")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });
  it("resolves summary citations only on demand and respects the current reader", async () => {
    fetchMock.mockResolvedValueOnce(Response.json(discussion));
    mount(<SummaryCard summary={summary} />);
    expect(fetchMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("E1"));
    await waitFor(() => expect(screen.getByText(/无权查看或证据不可用/)).toBeTruthy());
    expect(screen.queryByText(/hidden excerpt/)).toBeNull();
    expect(screen.getByRole("link").getAttribute("href")).toBe("/c/parent?discussion=meeting");
  });
  it("shows a held message warning even if the seat cannot inspect the starter", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({}, { status: 403 }));
    mount(<HeldMessageBanner label="active@meeting@4" />);
    expect(screen.getByText(/散会后按顺序送达/)).toBeTruthy();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(screen.queryByRole("link")).toBeNull();
  });
});
