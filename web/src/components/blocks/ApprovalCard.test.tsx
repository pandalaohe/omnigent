import type { ComponentProps } from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ENTER_KEY, ESC_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { CodeBlockSendContext } from "@/components/ai-elements/message";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import type { ClaudeQuestion, ClaudeQuestionOption } from "@/lib/askUserQuestion";
import {
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  getAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import type { AnyBlock } from "@/lib/blocks";
import { BlockStream } from "@/lib/blockStream";
import { buildBubbles, type RenderItem } from "@/lib/renderItems";
import { parseEventLines } from "@/lib/sse";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import { approve } from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { ApprovalCard, ElicitationCard } from "./ApprovalCard";

const terminalViewer = vi.hoisted(() => ({ id: "alice" as string | null }));
const language = vi.hoisted(() => ({ value: "en" }));
vi.mock("@/lib/uiLanguage", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  get uiLanguage() {
    return language.value;
  },
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => terminalViewer.id }));
const draftViewer = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getCurrentUserId: () => draftViewer.id,
}));

describe("guided decline outcome in Chat", () => {
  const blocks = new BlockStream().reduceSync([
    ...parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          elicitation_id: "elic_guidance_status",
          params: {
            message: "Run the check?",
            async_kind: "approval",
            decline_guidance_v1: true,
            decline_guidance_fingerprint: "bound-request",
          },
        },
      }),
    ]),
  ]);
  const [bubble] = buildBubbles(blocks, null);
  const entry = bubble?.kind === "assistant" ? bubble.items[0] : undefined;
  if (entry?.kind !== "elicitation") throw new Error("Expected a guided approval");
  const item = entry;

  let viewerId: string;
  const identityListeners = new Set<() => void>();
  let restoreChat: () => void;
  const submit = vi.fn();

  beforeEach(() => {
    viewerId = "alice";
    submit.mockReset();
    submit.mockResolvedValue(true);
    vi.spyOn(identity, "getCurrentUserId").mockImplementation(() => viewerId);
    vi.spyOn(identity, "captureIdentityFence").mockImplementation(() => {
      const owner = viewerId;
      return () => viewerId === owner;
    });
    vi.spyOn(identity, "subscribeIdentity").mockImplementation((listener) => {
      identityListeners.add(listener);
      return () => identityListeners.delete(listener);
    });
    const { conversationId, blocks: originalBlocks, submitApproval } = useChatStore.getState();
    restoreChat = () =>
      useChatStore.setState({ conversationId, blocks: originalBlocks, submitApproval });
    useChatStore.setState({
      conversationId: "conv_guided_status",
      blocks,
      submitApproval: submit,
    });
  });

  afterEach(() => {
    cleanup();
    restoreChat();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function card(
    override: Partial<Extract<RenderItem, { kind: "elicitation" }>> = {},
    key = "pending-tray",
  ) {
    return (
      <MemoryRouter>
        <TooltipProvider>
          <ElicitationCard key={key} item={{ ...item, ...override }} />
        </TooltipProvider>
      </MemoryRouter>
    );
  }

  async function submitGuide() {
    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
      target: { value: "Too broad." },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
      target: { value: "Use the narrower check." },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
    });
  }

  function submitThroughApi() {
    submit.mockImplementationOnce(async (elicitationId, action, content) => {
      await approve("conv_guided_status", elicitationId, { action, content });
      return true;
    });
  }

  // jsdom exercises interaction and focus at these configured widths, not layout.
  it.each([390, 1280])("checks status only on demand at %d px", async (width) => {
    vi.stubGlobal("innerWidth", width);
    let respond!: (response: Response) => void;
    const fetchStatus = vi.spyOn(identity, "authenticatedFetch").mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          respond = resolve;
        }),
    );
    fetchStatus.mockResolvedValueOnce(Response.json({ status: "continued" }));
    submit.mockRejectedValueOnce(new Error("submission was not confirmed"));
    renderHook(() => useApproveHotkey(false));
    render(card());
    await submitGuide();
    expect(fetchStatus).not.toHaveBeenCalled();
    expect(screen.queryByText("Use the narrower check.")).toBeNull();
    const check = screen.getByRole("button", { name: "Check guidance status" });
    expect(check).toHaveClass("whitespace-normal", "mobile-app:min-h-11", "mobile-app:min-w-11");
    check.focus();
    expect(check).toHaveFocus();
    fireEvent.click(check);
    expect(check).toBeDisabled();
    fireEvent.click(check);
    fireEvent.keyDown(check, { key: "Escape" });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(fetchStatus).toHaveBeenCalledExactlyOnceWith(
      "/v1/sessions/conv_guided_status/elicitations/elic_guidance_status/guidance-status?request_fingerprint=bound-request",
      { method: "GET", signal: expect.any(AbortSignal) },
    );
    await act(async () => respond(Response.json({ status: "acknowledged" })));
    expect(screen.getByRole("status")).toHaveTextContent(
      "Guidance was delivered. Continuation is unconfirmed.",
    );
    vi.useFakeTimers();
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    await act(async () => {
      fireEvent.click(check);
    });
    expect(screen.getByRole("status")).toHaveTextContent(
      "The session continued after receiving your guidance.",
    );
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("keeps only the check action when the reconciled card remounts in the transcript", async () => {
    const fetchStatus = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(
        Response.json({ status: "unavailable", detail: "Private diagnostic" }),
      );
    const view = render(card());
    await submitGuide();
    view.rerender(
      card({ status: "responded", response: { action: "auto_resolved" } }, "transcript"),
    );
    expect(fetchStatus).not.toHaveBeenCalled();
    expect(screen.queryByText("Use the narrower check.")).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check guidance status" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Guidance status is unavailable.");
    expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
    expect(screen.queryByText("Private diagnostic")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(fetchStatus).toHaveBeenCalledTimes(1);
  });

  it("can check again after a disconnect without posting another decision", async () => {
    const transport = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json({ queued: true }))
      .mockRejectedValueOnce(new TypeError("Disconnected"))
      .mockResolvedValueOnce(Response.json({ status: "blocked", detail: "Private reason" }));
    submitThroughApi();
    render(card());
    await submitGuide();

    const check = screen.getByRole("button", { name: "Check guidance status" });
    await act(async () => {
      fireEvent.click(check);
    });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn’t check guidance status. Try again.",
    );
    expect(check).toBeEnabled();
    vi.useFakeTimers();
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(transport.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "GET"]);

    await act(async () => {
      fireEvent.click(check);
    });
    expect(screen.getByRole("status")).toHaveTextContent("The original turn failed.");
    expect(screen.queryByText("Private reason")).toBeNull();
    expect(transport.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "GET", "GET"]);
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["matching request", {}, 2, true],
    ["different fingerprint", { decline_guidance_fingerprint: "another-request" }, 2, false],
    ["different child", { target_session_id: "conv_other_child" }, 2, false],
    ["expired request", { approval_expiry: { expires_at: 1 } }, 2, false],
    ["null expiry", { approval_expiry: { expires_at: null, timeout_s: 60 } }, 2, false],
    ["blind request", { approval_blind: true }, 2, false],
    ["read-only request", {}, 1, false],
  ] as const)(
    "reconciles an ambiguous POST against a %s only on demand",
    async (_change, params, permissionLevel, reopened) => {
      const transport = vi
        .spyOn(identity, "authenticatedFetch")
        .mockRejectedValueOnce(new TypeError("Disconnected before the decision reached the server"))
        .mockResolvedValueOnce(Response.json({ status: "unavailable" }))
        .mockResolvedValueOnce(
          Response.json({
            id: "conv_guided_status",
            status: "idle",
            permission_level: permissionLevel,
            pending_elicitations: [
              {
                elicitation_id: "elic_guidance_status",
                params: {
                  message: "Run the check?",
                  async_kind: "approval",
                  decline_guidance_v1: true,
                  decline_guidance_fingerprint: "bound-request",
                  ...params,
                },
              },
            ],
          }),
        );
      submitThroughApi();
      render(card());
      await submitGuide();
      expect(transport.mock.calls.map(([, init]) => init?.method)).toEqual(["POST"]);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Check guidance status" }));
      });
      expect(transport).toHaveBeenCalledTimes(3);
      expect(transport.mock.calls[2]?.[0]).toMatch(/^\/v1\/sessions\/conv_guided_status\?/);
      expect(transport.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
      if (reopened) {
        expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
        expect(screen.getByRole("button", { name: "Reject with guidance" })).toBeEnabled();
        expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
      } else {
        expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
        expect(screen.getByRole("status")).toHaveTextContent("Guidance status is unavailable.");
      }
    },
  );

  it.each([
    ["malformed status", () => Response.json({ status: "unknown" })],
    ["access denial", () => Response.json({ status: "unavailable" }, { status: 403 })],
  ] as const)("skips the pending snapshot after a %s", async (_case, response) => {
    const transport = vi
      .spyOn(identity, "authenticatedFetch")
      .mockRejectedValueOnce(new TypeError("Disconnected"))
      .mockResolvedValueOnce(response());
    submitThroughApi();
    render(card());
    await submitGuide();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check guidance status" }));
    });
    expect(transport.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "GET"]);
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Guidance status is unavailable.");
  });

  it.each(["session", "identity", "fingerprint", "visibility", "blind mode"])(
    "clears an in-flight check when its %s changes",
    async (change) => {
      const visibility = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
      let respond!: (response: Response) => void;
      const fetchStatus = vi.spyOn(identity, "authenticatedFetch").mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            respond = resolve;
          }),
      );
      const view = render(card());
      await submitGuide();
      fireEvent.click(screen.getByRole("button", { name: "Check guidance status" }));
      const signal = fetchStatus.mock.calls[0]?.[1]?.signal;
      if (change === "session") {
        act(() => useChatStore.setState({ conversationId: "conv_elsewhere" }));
      } else if (change === "identity") {
        act(() => {
          viewerId = "bob";
          identityListeners.forEach((listener) => listener());
        });
      } else if (change === "fingerprint") {
        view.rerender(card({ declineGuidanceFingerprint: "different-request" }));
      } else if (change === "visibility") {
        visibility.mockReturnValue(true);
        act(() => {
          document.dispatchEvent(new Event("visibilitychange"));
        });
      } else {
        view.rerender(card({ approvalBlind: true }));
      }
      expect(signal?.aborted).toBe(true);
      await act(async () => respond(Response.json({ status: "continued" })));
      expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
      expect(screen.queryByText(/continued after receiving/)).toBeNull();
      expect(fetchStatus).toHaveBeenCalledTimes(1);
      expect(submit).toHaveBeenCalledTimes(1);
    },
  );

  it("does not offer a check after a deliberately plain decline", async () => {
    const fetchStatus = vi.spyOn(identity, "authenticatedFetch");
    const view = render(card());
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    view.rerender(card({ status: "responded", response: { action: "decline" } }, "transcript"));
    expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
    expect(submit).toHaveBeenCalledExactlyOnceWith("elic_guidance_status", "decline", undefined);
    expect(fetchStatus).not.toHaveBeenCalled();
  });
});

// jsdom has no layout or media queries, so check the classes that set the button's
// shape: one line with the prefix shrinking first, wrapping in the narrow layout.
function expectOneLinePrefixButton(button: HTMLElement, prefix: string) {
  expect(button).toHaveClass("whitespace-nowrap");
  expect(button).not.toHaveClass("whitespace-normal");
  expect(button).not.toHaveClass("h-auto");
  const shownPrefix = within(button).getByText(prefix);
  expect(shownPrefix).toHaveClass("truncate", "min-w-0", "shrink-[1000]");
  expect(shownPrefix).toHaveClass("mobile-app:whitespace-normal", "mobile-app:break-all");
  expect(shownPrefix.parentElement).toHaveClass("min-w-0", "mobile-app:flex-wrap");
  expect(shownPrefix.parentElement).not.toHaveClass("flex-wrap");
}

afterEach(() => {
  cleanup();
  language.value = "en";
  if (draftViewer.id) {
    localStorage.clear();
    Reflect.deleteProperty(navigator, "locks");
  }
  draftViewer.id = null;
});

function useScopedTestDrafts() {
  draftViewer.id = "viewer-a";
  Object.defineProperty(navigator, "locks", {
    configurable: true,
    value: { request: async (_name: string, write: () => unknown) => write() },
  });
}

describe("ApprovalCard — raise time", () => {
  it("keeps the server time on reload and advances the age without receiving another event", () => {
    vi.useFakeTimers();
    try {
      const created = new Date(2026, 0, 1, 15, 42, 0);
      vi.setSystemTime(created.getTime() + 12 * 60_000);
      const props = {
        elicitationId: "test-age",
        message: "Approve?",
        phase: "pre_tool_use",
        policyName: "permission",
        contentPreview: "",
        requestedSchema: {},
        status: "pending" as const,
        response: null,
      };
      const view = render(<ApprovalCard {...props} />);
      expect(screen.queryByRole("time")).toBeNull();
      view.rerender(<ApprovalCard {...props} createdAtS={created.getTime() / 1000} />);
      const age = screen.getByRole("time");
      expect(age).toHaveTextContent("15:42 · 12 minutes ago");
      expect(age).toHaveAttribute("title", created.toLocaleString("en"));
      act(() => vi.advanceTimersByTime(60_000));
      expect(age).toHaveTextContent("13 minutes ago");
      view.rerender(<ApprovalCard {...props} createdAtS={NaN} />);
      expect(screen.queryByRole("time")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("ApprovalCard — binary approve/reject", () => {
  it("shows waiting only for a live parent offer and updates when advice arrives", () => {
    const triage = {
      offer_id: "offer",
      root_session_id: "parent",
      mode: "note_only",
      state: "unanswered",
    };
    const advice = { source: "mother", status: "loading" };
    function card(params: Record<string, unknown>) {
      const [event] = parseEventLines([
        JSON.stringify({
          event: "response.elicitation_request",
          data: {
            elicitation_id: "waiting",
            params: {
              message: "Run the check?",
              phase: "pre_tool_use",
              policy_name: "permission",
              content_preview: "",
              requestedSchema: {},
              ...params,
            },
          },
        }),
      ]);
      if (event?.type !== "elicitation_request") throw new Error("Expected approval request");
      return (
        <ApprovalCard
          elicitationId={event.elicitationId}
          message={event.message}
          phase={event.phase}
          policyName={event.policyName}
          contentPreview={event.contentPreview}
          requestedSchema={event.requestedSchema}
          triage={event.triage}
          approvalAdvice={event.approvalAdvice}
          approvalExpiry={event.approvalExpiry}
          approvalBlind={event.approvalBlind}
          status="pending"
          response={null}
        />
      );
    }
    const pending = { triage, approval_advice: advice };
    const view = render(card(pending));
    expect(screen.getAllByText("Waiting for parent session advice")).toHaveLength(1);
    expect(screen.getByText("Only you can answer this")).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Reject" })).toBeVisible();

    for (const params of [
      {
        ...pending,
        approval_advice: { source: "mother", status: "ready", explanation: "Review complete" },
      },
      { ...pending, triage: { ...triage, state: "passed", note: "Review complete" } },
      { ...pending, approval_expiry: { expires_at: 1 } },
      { ...pending, approval_advice: { source: "mother", status: "unavailable" } },
      { approval_advice: advice },
      { ...pending, approval_advice: { source: "model", status: "loading" } },
      { ...pending, approval_advice: { source: "mother", status: "unknown" } },
      { ...pending, triage: { ...triage, state: "rejected" } },
      { ...pending, approval_blind: true },
    ]) {
      view.rerender(card(params));
      expect(screen.queryByText("Waiting for parent session advice")).toBeNull();
    }
    view.rerender(card({ ...pending, approval_advice: { ...advice, c4_redacted: true } }));
    expect(screen.getByText("Waiting for parent session advice")).toBeVisible();
    expect(screen.getByText("Based on redacted content")).toBeVisible();

    language.value = "zh-CN";
    view.rerender(card(pending));
    expect(screen.getByText("等待母会话建议")).toBeVisible();
    expect(screen.getByText("只有你可以处理此审批")).toBeVisible();
    view.rerender(card({ ...pending, approval_advice: { source: "self", status: "unavailable" } }));
    expect(screen.queryByText("等待母会话建议")).toBeNull();
    expect(screen.getByText("母会话可以提供审批建议。")).toBeVisible();
    view.rerender(
      card({
        ...pending,
        triage: { ...triage, state: "passed", note: "完成", recommend: "decline" },
      }),
    );
    expect(screen.getByText("母会话已将此审批转交给你")).toBeVisible();
    expect(screen.getByText("母会话建议：拒绝")).toBeVisible();
  });

  it("updates a timed parent offer as it expires", () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    client.setQueryData(["session", "parent"], { title: "" });
    const now = Date.now();
    const view = render(
      <QueryClientProvider client={client}>
        <ApprovalCard
          elicitationId="timed-offer"
          message="Run the check?"
          phase="pre_tool_use"
          policyName="permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          triage={{ offerId: "offer", rootSessionId: "parent", mode: "answer", state: "offered" }}
          approvalAdvice={{ source: "mother", status: "loading" }}
          approvalExpiry={{ expiresAt: (now + 1000) / 1000 }}
        />
      </QueryClientProvider>,
    );
    try {
      expect(screen.getByText("The parent session")).toBeVisible();
      fireEvent.click(screen.getByText("No action needed from you"));
      expect(screen.getAllByText("Waiting for parent session advice")).toHaveLength(1);
      act(() => vi.advanceTimersByTime(999));
      expect(screen.getAllByText("Waiting for parent session advice")).toHaveLength(1);
      act(() => vi.advanceTimersByTime(1));
      expect(screen.queryByText("Waiting for parent session advice")).toBeNull();
    } finally {
      view.unmount();
      client.clear();
      vi.useRealTimers();
    }
  });

  it("localizes the offered summary and named or unnamed answers", () => {
    language.value = "zh-CN";
    const client = new QueryClient();
    client.setQueryData(["session", "parent"], { title: "" });
    const props = {
      elicitationId: "localized-offer",
      message: "Run?",
      phase: "pre_tool_use",
      policyName: "permission",
      contentPreview: "",
      requestedSchema: {},
      triage: {
        offerId: "offer",
        rootSessionId: "parent",
        mode: "answer" as const,
        state: "offered" as const,
      },
    };
    const wrap = (card: React.ReactNode) => (
      <QueryClientProvider client={client}>{card}</QueryClientProvider>
    );
    const view = render(wrap(<ApprovalCard {...props} status="pending" response={null} />));
    expect(screen.getByText("你无需操作")).toBeVisible();
    expect(screen.getByTestId("approval-offer").querySelector("summary")).toHaveTextContent(
      "母会话正在处理此审批",
    );
    view.rerender(
      wrap(
        <ApprovalCard
          {...props}
          status="responded"
          response={{
            action: "accept",
            answeredBy: { sessionId: "parent", title: "", reason: "" },
          }}
        />,
      ),
    );
    expect(screen.getByText("母会话已批准")).toBeVisible();
    view.rerender(
      wrap(
        <ApprovalCard
          {...props}
          status="responded"
          response={{
            action: "decline",
            answeredBy: { sessionId: "parent", title: "审查会话", reason: "" },
          }}
        />,
      ),
    );
    expect(screen.getByText("审查会话已拒绝")).toBeVisible();
    client.clear();
  });

  it("keeps an offered card expandable, then shows the parent's handoff and answer", () => {
    const client = new QueryClient();
    client.setQueryData(["session", "parent"], { title: "Parent review" });
    const submit = vi.fn();
    const props = {
      elicitationId: "child-offer",
      message: "Run the check?",
      phase: "pre_tool_use",
      policyName: "claude_native_permission",
      contentPreview: "echo ready",
      requestedSchema: {},
      status: "pending" as const,
      response: null,
      onSubmit: submit,
      triage: {
        offerId: "offer",
        rootSessionId: "parent",
        mode: "answer" as const,
        state: "offered" as const,
      },
    };
    const wrap = (card: React.ReactNode) => (
      <QueryClientProvider client={client}>{card}</QueryClientProvider>
    );
    const view = render(wrap(<ApprovalCard {...props} />));
    expect(screen.getByText("Parent review")).toBeVisible();
    expect(screen.getByText("No action needed from you")).toBeVisible();
    expect(screen.getByTestId("approval-offer")).not.toHaveAttribute("open");
    fireEvent.click(screen.getByText("No action needed from you"));
    fireEvent.click(screen.getByRole("button", { name: "Approve", hidden: true }));
    expect(submit).toHaveBeenCalledWith("child-offer", "accept");
    view.rerender(
      wrap(
        <ApprovalCard
          {...props}
          triage={{
            ...props.triage,
            state: "passed",
            note: "请确认是否允许这次操作。",
            recommend: "decline",
          }}
        />,
      ),
    );
    expect(screen.queryByTestId("approval-offer")).toBeNull();
    expect(screen.getByText("Parent session passed this to you")).toBeVisible();
    expect(screen.getByText("请确认是否允许这次操作。")).toBeVisible();
    expect(screen.getByText("Parent recommends: reject")).toBeVisible();
    view.rerender(
      wrap(
        <ApprovalCard
          {...props}
          status="responded"
          response={{
            action: "decline",
            answeredBy: {
              sessionId: "parent",
              title: "Parent review",
              reason: "Outside the assigned workspace",
            },
          }}
        />,
      ),
    );
    expect(screen.getByText("Rejected by Parent review")).toBeVisible();
    expect(screen.getByText("Outside the assigned workspace")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    client.clear();
  });

  it.each([
    [{ approval_owner_reason: "user_only" }, "This action requires your approval."],
    [
      {
        triage: {
          state: "unanswered",
          mode: "note_only",
          offer_id: "offer",
          root_session_id: "parent",
          delegation_reason: "single_use_unavailable",
        },
      },
      "This tool does not offer a single-use approval. Please decide yourself.",
    ],
    [
      {
        triage: {
          state: "unanswered",
          mode: "note_only",
          offer_id: "offer",
          root_session_id: "parent",
          delegation_reason: "decline_guidance_unavailable",
        },
      },
      "This runner cannot deliver decline guidance for this request. Please decide yourself.",
    ],
    [
      {
        triage: {
          state: "unanswered",
          mode: "note_only",
          offer_id: "offer",
          root_session_id: "parent",
        },
      },
      "The parent session can recommend a decision.",
    ],
    [
      {
        triage: {
          state: "unanswered",
          mode: "answer",
          offer_id: "offer",
          root_session_id: "parent",
        },
      },
      "The parent session did not complete this approval.",
    ],
  ])("shows the user's ownership and reason from the request %j", (ownership, reason) => {
    const [event] = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          elicitation_id: "child-user-approval",
          params: {
            message: "Run the check?",
            phase: "pre_tool_use",
            policy_name: "claude_native_permission",
            content_preview: "echo ready",
            requestedSchema: {},
            ...ownership,
          },
        },
      }),
    ]);
    if (event?.type !== "elicitation_request") throw new Error("Expected approval request");
    render(
      <ApprovalCard
        elicitationId={event.elicitationId}
        message={event.message}
        phase={event.phase}
        policyName={event.policyName}
        contentPreview={event.contentPreview}
        requestedSchema={event.requestedSchema}
        triage={event.triage}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByText("Only you can answer this")).toBeVisible();
    expect(screen.getByText(reason)).toBeVisible();
  });

  it("transports the frozen terminal-access fields through SSE, block stream and renderer", () => {
    const events = [
      ...parseEventLines([
        JSON.stringify({
          event: "response.elicitation_request",
          data: {
            elicitation_id: "root-access",
            params: {
              message: "Agent A requests root access. Reason: repair permissions",
              policy_name: "__ask_on_terminal_agent_access",
              requestedSchema: {},
              terminal_access_owner: "alice",
              terminal_access_terminal_id: "terminal-a",
              terminal_access_instance_id: "instance-a",
              terminal_access_host_id: "host-a",
            },
          },
        }),
      ]),
    ];
    const bubbles = buildBubbles(new BlockStream().reduceSync(events), null);
    const card = bubbles[0]?.kind === "assistant" ? bubbles[0].items[0] : null;
    expect(card).toMatchObject({
      kind: "elicitation",
      terminalAccess: {
        owner: "alice",
        terminalId: "terminal-a",
        instanceId: "instance-a",
        hostId: "host-a",
      },
    });
  });
  it("shows root approval scope only to its owner and submits the standard verdict", () => {
    const submit = vi.fn();
    terminalViewer.id = "alice";
    const props = {
      elicitationId: "root-access",
      message: "Agent A requests root access. Reason: repair permissions",
      phase: "tool_call",
      policyName: "__ask_on_terminal_agent_access",
      contentPreview: "",
      requestedSchema: {},
      status: "pending" as const,
      response: null,
      terminalAccess: {
        owner: "alice",
        terminalId: "terminal-a",
        instanceId: "instance-a",
        hostId: "host-a",
      },
      onSubmit: submit,
    };
    const view = render(<ApprovalCard {...props} />);
    expect(screen.getByTestId("terminal-access-details")).toHaveTextContent(
      "host-aTerminalterminal-aInstanceinstance-aOwneralice",
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(submit).toHaveBeenCalledWith("root-access", "accept");
    terminalViewer.id = "bob";
    view.rerender(<ApprovalCard {...props} />);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByText(/Only the host owner's/)).toBeVisible();
    terminalViewer.id = "alice";
  });

  it("hides approve buttons with a short reason on terminal-access and host-restart cards in single-user mode", () => {
    const submit = vi.fn();
    terminalViewer.id = "local";
    const terminalProps = {
      elicitationId: "root-access-single-user",
      message: "Allow agent read_write access to terminal bash:admin?",
      phase: "tool_call",
      policyName: "__ask_on_terminal_agent_access",
      contentPreview: "",
      requestedSchema: {},
      status: "pending" as const,
      response: null,
      terminalAccess: {
        owner: "local",
        terminalId: "terminal_bash_admin",
        instanceId: "instance-a",
        hostId: "host-a",
      },
      onSubmit: submit,
    };
    const restartProps = {
      elicitationId: "host-restart-single-user",
      message: "Restart host local-host?",
      phase: "tool_call",
      policyName: "__ask_on_host_restart",
      contentPreview: "",
      requestedSchema: {},
      status: "pending" as const,
      response: null,
      onSubmit: submit,
    };
    const singleUserInfo = {
      ...FALLBACK_SERVER_INFO,
      single_user: true,
      browser_approval_available: false,
    };

    const view = render(
      <CapabilitiesProvider info={singleUserInfo}>
        <ApprovalCard {...terminalProps} />
      </CapabilitiesProvider>,
    );
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.getByText(/needs a signed-in browser/i)).toBeVisible();
    expect(screen.getByText(/accounts sign-in/i)).toBeVisible();

    view.rerender(
      <CapabilitiesProvider info={singleUserInfo}>
        <ApprovalCard {...restartProps} />
      </CapabilitiesProvider>,
    );
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.getByText(/needs a signed-in browser/i)).toBeVisible();

    for (const info of [
      {
        ...singleUserInfo,
        accounts_enabled: true,
        login_url: "/login",
        browser_approval_available: true,
      },
      { ...singleUserInfo, login_url: "/auth/login", browser_approval_available: true },
      { ...singleUserInfo, single_user: false },
    ]) {
      for (const props of [restartProps, terminalProps]) {
        view.rerender(
          <CapabilitiesProvider info={info}>
            <ApprovalCard {...props} />
          </CapabilitiesProvider>,
        );
        expect(screen.getByRole("button", { name: "Approve" })).toBeVisible();
        expect(screen.getByRole("button", { name: "Reject" })).toBeVisible();
        expect(screen.queryByText(/needs a signed-in browser/i)).toBeNull();
      }
    }
    terminalViewer.id = "alice";
  });
  it("renders Approve and Reject buttons when requestedSchema has no enum", () => {
    // Policy-ASK and PermissionRequest cards arrive with an empty
    // schema (binary decision). The card should render the
    // existing two-button layout.
    render(
      <ApprovalCard
        elicitationId="elic_x"
        message="Approve running rm -rf /tmp/cache?"
        phase="tool_call"
        policyName="approve_shell_commands"
        contentPreview="rm -rf /tmp/cache"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByRole("button", { name: /approve/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();
    expect(screen.queryByTestId("approval-card-options")).toBeNull();
  });

  describe("the approve chord in the Approve button tooltip", () => {
    const pending = (elicitationId: string, requestedSchema: object = {}) => ({
      type: "elicitation",
      elicitationId,
      status: "pending",
      requestedSchema,
    });
    const FIELD_SCHEMA = {
      type: "object",
      properties: { branch: { type: "string" } },
      required: ["branch"],
    };

    afterEach(() => {
      useChatStore.setState({ blocks: [] });
    });

    it.each([
      {
        name: "shows on the prompt the chord approves",
        bound: true,
        blocks: [pending("elic_chord")],
        keys: [MOD_KEY, ENTER_KEY],
      },
      {
        name: "hides on an older prompt, since the chord approves the newer one",
        bound: true,
        blocks: [pending("elic_chord"), pending("elic_newer")],
        keys: [],
      },
      {
        name: "hides on an older approval behind a newer form",
        bound: true,
        blocks: [pending("elic_chord"), pending("elic_form", FIELD_SCHEMA)],
        keys: [],
      },
      {
        name: "hides where nothing binds the chord, as on the standalone approval page",
        bound: false,
        blocks: [pending("elic_chord")],
        keys: [],
      },
    ])("$name", async ({ bound, blocks, keys }) => {
      useChatStore.setState({ blocks: blocks as AnyBlock[] });
      if (bound) renderHook(() => useApproveHotkey());
      render(
        <ApprovalCard
          elicitationId="elic_chord"
          message="Approve running ls?"
          phase="tool_call"
          policyName="approve_shell_commands"
          contentPreview="ls"
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      fireEvent.pointerMove(screen.getByRole("button", { name: "Approve" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("Approve");
      const shown = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
      expect(shown.map((key) => key.textContent)).toEqual(keys);
    });

    it.each([
      {
        name: "the prompt Esc declines",
        blocks: [pending("elic_chord")],
        inChat: true,
        keys: [ESC_KEY],
      },
      {
        name: "an older prompt",
        blocks: [pending("elic_chord"), pending("elic_newer")],
        inChat: true,
        keys: [],
      },
      {
        name: "the prompt's copy in Inbox, where Esc leaves it pending",
        blocks: [pending("elic_chord")],
        inChat: false,
        keys: [],
      },
    ])("names Esc on the Reject button of $name only", async ({ blocks, inChat, keys }) => {
      const submitApproval = vi.fn();
      useChatStore.setState({ blocks: blocks as AnyBlock[], submitApproval });
      renderHook(() => useApproveHotkey());
      render(
        <ApprovalCard
          inChat={inChat}
          elicitationId="elic_chord"
          message="Approve running ls?"
          phase="tool_call"
          policyName="approve_shell_commands"
          contentPreview="ls"
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      fireEvent.pointerMove(screen.getByRole("button", { name: "Reject" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("Reject");
      const shown = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
      expect(shown.map((key) => key.textContent)).toEqual(keys);
      // Esc declines exactly when the button names it.
      fireEvent.keyDown(document.body, { key: "Escape" });
      if (keys.length > 0) expect(submitApproval).toHaveBeenCalledWith("elic_chord", "decline");
      else expect(submitApproval).not.toHaveBeenCalled();
    });
  });

  it("shows the harness name instead of the synthetic policy stamp on native prompts", () => {
    // Native-harness bridges stamp provenance ids ("claude_native_permission",
    // phase "pre_tool_use"). The card header must show the product name and
    // drop the constant phase chip — internal ids read as debug output.
    const props = {
      elicitationId: "elic_native",
      message: "Claude wants to call **Bash**",
      phase: "pre_tool_use",
      policyName: "claude_native_permission",
      contentPreview: "Bash({})",
      requestedSchema: {},
    } as const;
    const { rerender } = render(<ApprovalCard {...props} status="pending" response={null} />);
    expect(screen.getByText(/Claude Code/)).toBeDefined();
    expect(screen.queryByText(/claude_native_permission/)).toBeNull();
    expect(screen.queryByText(/pre_tool_use/)).toBeNull();

    // Same mapping on the responded pill (the state that lingers in the
    // transcript after the verdict).
    rerender(<ApprovalCard {...props} status="responded" response={{ action: "accept" }} />);
    expect(screen.getByText(/Claude Code/)).toBeDefined();
    expect(screen.queryByText(/claude_native_permission/)).toBeNull();
    // A plain tool approval has no content of its own, so the gating
    // message is the only record of WHAT was approved — it stays.
    expect(screen.getByText(/wants to call/)).toBeDefined();
  });

  it("names every native vendor, and shows no tag when the stamp names none", () => {
    // The prefix table is derived from NATIVE_CODING_AGENTS, so vendors that
    // stamp `<key>_native_permission` are covered without a per-vendor entry.
    for (const [policyName, displayName] of [
      ["kiro_native_permission", "Kiro"],
      ["qwen_native_permission", "Qwen Code"],
      ["agy_native_permission", "AG"],
    ]) {
      render(
        <ApprovalCard
          elicitationId="elic_vendor"
          message="Agent wants approval to run a tool"
          phase="pre_tool_use"
          policyName={policyName}
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      expect(screen.getByText(new RegExp(displayName))).toBeDefined();
      expect(screen.queryByText(new RegExp(policyName))).toBeNull();
      cleanup();
    }

    // The generic hook's vendor-less fallback: still provenance, so the tag
    // slot stays empty rather than printing "native_permission".
    render(
      <ApprovalCard
        elicitationId="elic_vendorless"
        message="Agent wants approval to run a tool"
        phase="pre_tool_use"
        policyName="native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByText(/native_permission/)).toBeNull();
    expect(screen.queryByText(/pre_tool_use/)).toBeNull();
  });

  it("keeps user-authored policy names and phase verbatim", () => {
    // Policy asks are gated by a policy the user wrote — its name and
    // phase tell them which rule fired, so no prettifying.
    render(
      <ApprovalCard
        elicitationId="elic_policy"
        message="Approve running rm -rf /tmp/cache?"
        phase="tool_call"
        policyName="approve_shell_commands"
        contentPreview="rm -rf /tmp/cache"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByText(/approve_shell_commands/)).toBeDefined();
    expect(screen.getByText(/tool_call/)).toBeDefined();
  });

  it("renders Codex command approvals from structured extras instead of raw JSON", () => {
    // Codex command approval frames carry internal correlation ids in
    // content_preview. The card should show only user-relevant command
    // details; otherwise the web prompt becomes a raw transport dump.
    render(
      <ApprovalCard
        elicitationId="elic_cmd"
        message="Codex wants to run **/bin/zsh -lc '.venv/bin/python -m pytest -q'**"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview={JSON.stringify({
          threadId: "thread_123",
          turnId: "turn_123",
          itemId: "item_cmd",
          commandActions: [{ type: "unknown", command: "pytest" }],
          command: "/bin/zsh -lc '.venv/bin/python -m pytest -q'",
        })}
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: "/bin/zsh -lc '.venv/bin/python -m pytest -q'",
          cwd: "/Users/example/project",
          reason: "Run the focused pytest suite.",
          execPolicyAmendment: null,
        }}
      />,
    );

    expect(screen.getByText("Command approval")).toBeDefined();
    expect(screen.getByText("Codex wants to run this command.")).toBeDefined();
    expect(screen.getByText("Run the focused pytest suite.")).toBeDefined();
    expect(screen.getByText("/bin/zsh -lc '.venv/bin/python -m pytest -q'")).toBeDefined();
    expect(screen.getByText("/Users/example/project")).toBeDefined();
    expect(screen.queryByText(/thread_123/)).toBeNull();
    expect(screen.queryByText(/commandActions/)).toBeNull();
    expect(screen.queryByText(/\*\*\/bin\/zsh/)).toBeNull();
    expect(screen.getByTestId("codex-command-actions")).toBeDefined();
    expect(screen.getByRole("button", { name: /approve/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();
  });

  it("shows the exact Codex rule prefix and binds the remember choice to this request", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_cmd_policy"
        message="Codex wants to run pytest"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: ".venv/bin/python -m pytest -q",
          cwd: "/Users/example/project",
          reason: "Run the focused pytest suite.",
          execPolicyAmendment: [".venv/bin/python", "-m", "pytest"],
          requestFingerprint: "displayed-request",
        }}
      />,
    );

    const remember = screen.getByRole("button", {
      name: /approve and remember commands starting with/i,
    });
    expect(within(remember).getByText('[".venv/bin/python","-m","pytest"]')).toBeVisible();
    fireEvent.click(remember);
    expect(submitSpy).toHaveBeenCalledWith("elic_cmd_policy", "accept", {
      remember: true,
      request_fingerprint: "displayed-request",
    });
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(submitSpy).toHaveBeenLastCalledWith("elic_cmd_policy", "accept", {
      request_fingerprint: "displayed-request",
    });
  });

  it("keeps a long Codex rule prefix on one line with the full prefix in the name and title", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    const heredoc = "ssh build-host python3.12 - <<'PY'\nimport json\nprint(json.dumps({}))\nPY";
    const prefix = JSON.stringify(["/bin/zsh", "-lc", heredoc]);

    render(
      <ApprovalCard
        elicitationId="elic_cmd_long"
        message="Codex wants to run a remote script"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: `/bin/zsh -lc "${heredoc}"`,
          cwd: null,
          reason: null,
          execPolicyAmendment: ["/bin/zsh", "-lc", heredoc],
          requestFingerprint: "long-request",
        }}
      />,
    );

    const remember = screen.getByRole("button", {
      name: `Approve and remember commands starting with ${prefix}`,
    });
    expect(remember).toHaveAttribute(
      "title",
      `Approve and remember commands starting with ${prefix}`,
    );
    expectOneLinePrefixButton(remember, prefix);
    // A long command scrolls inside the card instead of stretching the transcript.
    expect(screen.getByText(/print\(json\.dumps/, { selector: "pre" })).toHaveClass(
      "max-h-64",
      "overflow-auto",
    );
    fireEvent.click(remember);
    expect(submitSpy).toHaveBeenCalledWith("elic_cmd_long", "accept", {
      remember: true,
      request_fingerprint: "long-request",
    });
  });

  it("shows the remembered command prefix after approval", () => {
    render(
      <ApprovalCard
        elicitationId="elic_cmd_policy"
        message="Codex wants to run pytest"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { remember: true } }}
        codexCommand={{
          command: ".venv/bin/python -m pytest -q",
          cwd: null,
          reason: null,
          execPolicyAmendment: [".venv/bin/python", "-m", "pytest"],
        }}
      />,
    );

    expect(screen.getByText("Approved and remembered")).toBeVisible();
    // A long command and prefix scroll inside the card instead of stretching the transcript.
    expect(screen.getByText(".venv/bin/python -m pytest -q", { selector: "pre" })).toHaveClass(
      "max-h-64",
      "overflow-auto",
    );
    const prefix = screen.getByText('[".venv/bin/python","-m","pytest"]');
    expect(prefix).toBeVisible();
    // The compact JSON has no spaces, so without break-all a long prefix overflows the card.
    expect(prefix).toHaveClass("break-all", "max-h-64", "overflow-y-auto");
  });
});

describe("ApprovalCard — Claude permission interrupt", () => {
  const props = {
    elicitationId: "elic_bash_abort",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"git status"})',
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("offers Reject & interrupt after Reject and calls declineAndInterrupt", () => {
    const original = useChatStore.getState().declineAndInterrupt;
    const abortSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ declineAndInterrupt: abortSpy });
    try {
      const { rerender } = render(<ApprovalCard {...props} interruptible />);

      const abort = screen.getByRole("button", { name: "Reject & interrupt" });
      expect(abort.previousElementSibling).toBe(screen.getByRole("button", { name: "Reject" }));
      expect(abort).toHaveAttribute("aria-label", "Reject & interrupt");
      expect(abort).toHaveAttribute("title", "Reject & interrupt");
      expect(screen.getByText("Interrupt")).toBeDefined();
      fireEvent.click(abort);

      expect(abortSpy).toHaveBeenCalledExactlyOnceWith("elic_bash_abort", undefined);
      rerender(<ApprovalCard {...props} interruptible={false} />);
      expect(screen.queryByRole("button", { name: "Reject & interrupt" })).toBeNull();
      rerender(<ApprovalCard {...props} interruptible onSubmit={vi.fn()} />);
      expect(screen.queryByRole("button", { name: "Reject & interrupt" })).toBeNull();
    } finally {
      useChatStore.setState({ declineAndInterrupt: original });
    }
  });
});

describe("ApprovalCard — async card", () => {
  const props = {
    elicitationId: "elic_async",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"git status"})',
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("shows the Async pill with the approval ref on a deferred approval", () => {
    render(<ApprovalCard {...props} asyncKind="approval" approvalRef="a123456" />);

    expect(screen.getByTestId("approval-card-async-pill").textContent).toBe("Async · #a123456");
    const card = screen.getByTestId("approval-card");
    expect(card).toHaveClass("bg-card");
    expect(card).toHaveAttribute("data-slot", "alert");
    expect(card).toHaveAttribute("data-state", "pending");
    expect(card).toHaveAttribute("data-async-kind", "approval");
  });

  it("keeps escaped guidance local and sends the exact preview only on confirmation in Chat", async () => {
    const events = [
      ...parseEventLines([
        JSON.stringify({
          event: "response.elicitation_request",
          data: {
            elicitation_id: "elic_guidance",
            params: {
              message: "Run cleanup?",
              async_kind: "approval",
              phase: "codex_command_approval",
              command: "git clean -n",
              approval_request_fingerprint: "legacy-command-binding",
              decline_guidance_v1: true,
              decline_guidance_structured: true,
              decline_guidance_fingerprint: "detached-binding",
            },
          },
        }),
      ]),
    ];
    const blocks = new BlockStream().reduceSync(events);
    const [bubble] = buildBubbles(blocks, null);
    const item = bubble?.kind === "assistant" ? bubble.items[0] : undefined;
    if (item?.kind !== "elicitation") throw new Error("Expected a detached approval card");
    const { conversationId, blocks: originalBlocks, submitApproval } = useChatStore.getState();
    const submit = vi.fn().mockResolvedValue(false);
    useChatStore.setState({ conversationId: "conv_guided", blocks, submitApproval: submit });

    try {
      renderHook(() => useApproveHotkey(false));
      render(
        <MemoryRouter>
          <ElicitationCard item={item} />
        </MemoryRouter>,
      );
      const open = screen.getByRole("button", { name: "Reject with guidance" });
      fireEvent.click(open);
      const editor = screen.getByRole("region", { name: "Guidance for conv_guided" });
      const why = within(editor).getByRole("textbox", { name: "Why are you rejecting this?" });
      const next = within(editor).getByRole("textbox", {
        name: "What should the session do next?",
      });
      const confirm = within(editor).getByRole("button", {
        name: "Confirm rejection with guidance",
      });
      expect(confirm).toBeDisabled();
      expect(within(editor).queryByText("Enter both a reason and a next step.")).toBeNull();
      fireEvent.change(why, { target: { value: "  Ownership unclear. " } });
      expect(confirm).toBeDisabled();
      expect(within(editor).getByText("Enter both a reason and a next step.")).toBeVisible();
      fireEvent.change(why, { target: { value: "   " } });
      fireEvent.change(next, { target: { value: " Keep it. " } });
      expect(confirm).toBeDisabled();
      expect(within(editor).getByText("Enter both a reason and a next step.")).toBeVisible();
      fireEvent.change(why, { target: { value: "  Ownership unclear. " } });
      fireEvent.change(next, { target: { value: "😀".repeat(500) } });
      expect(confirm).toBeDisabled();
      fireEvent.change(next, { target: { value: "Keep it.\u202e" } });
      expect(confirm).toBeDisabled();
      fireEvent.change(next, { target: { value: " Keep it.\nRun the checks. " } });
      expect(within(editor).queryByText("Enter both a reason and a next step.")).toBeNull();
      const preview = "Reason: Ownership unclear.\nNext step: Keep it.\nRun the checks.";
      expect(editor.querySelector("pre")?.textContent).toBe(preview);
      fireEvent.keyDown(next, { key: "Enter", ctrlKey: true });
      expect(submit).not.toHaveBeenCalled();
      // Unlike a textarea, the focused button does not already own Esc by default.
      confirm.focus();
      fireEvent.keyDown(confirm, { key: "Escape" });
      expect(submit).not.toHaveBeenCalled();
      expect(editor).not.toBeInTheDocument();
      expect(open).toHaveFocus();
      fireEvent.click(open);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
      });
      expect(submit).toHaveBeenCalledExactlyOnceWith("elic_guidance", "decline", {
        decline_reason: "Ownership unclear.",
        next_step: "Keep it.\nRun the checks.",
        decline_guidance_version: 2,
        request_fingerprint: "detached-binding",
      });
      expect(
        screen.getByText("Rejection was not submitted. Your draft is still here."),
      ).toBeVisible();
      expect(screen.getByRole("textbox", { name: "Why are you rejecting this?" })).toHaveValue(
        "  Ownership unclear. ",
      );

      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
      expect(submit).toHaveBeenLastCalledWith("elic_guidance", "decline", {
        request_fingerprint: "legacy-command-binding",
      });
    } finally {
      useChatStore.setState({ conversationId, blocks: originalBlocks, submitApproval });
    }
  });

  it("falls back to v1 payload when talking to an older server without structured support", async () => {
    const submit = vi.fn().mockResolvedValue(false);
    render(
      <MemoryRouter>
        <ApprovalCard
          {...props}
          asyncKind="approval"
          cardSessionId="conv_guided"
          declineGuidanceFingerprint="legacy-bound"
          onSubmit={submit}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
      target: { value: "Ownership unclear." },
    });
    expect(screen.getByRole("button", { name: "Confirm rejection with guidance" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
      target: { value: "Keep it." },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
    });
    expect(submit).toHaveBeenCalledExactlyOnceWith("elic_async", "decline", {
      child_feedback: "Reason: Ownership unclear.\nNext step: Keep it.",
      decline_guidance_version: 1,
      request_fingerprint: "legacy-bound",
    });
  });

  it("enforces the canonical 500-character limit even when rendered locale prefixes are shorter", async () => {
    const interfaceModule = await import("@/lib/interfaceText");
    const spy = vi.spyOn(interfaceModule, "interfaceText").mockImplementation((key, vars) => {
      if (key === "declineGuidanceReasonPrefix") return "原因：";
      if (key === "declineGuidanceNextStepPrefix") return "下一步：";
      if (key === "declineGuidanceCount") return `${vars?.count} / ${vars?.max}`;
      return key;
    });
    try {
      render(
        <MemoryRouter>
          <ApprovalCard
            {...props}
            asyncKind="approval"
            cardSessionId="conv_guided"
            declineGuidanceFingerprint="bound-zh"
            declineGuidanceStructured
          />
        </MemoryRouter>,
      );
      fireEvent.click(screen.getByRole("button", { name: "declineGuidanceAction" }));
      const editor = screen.getByRole("region", { name: "declineGuidanceTarget" });
      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceReason" }), {
        target: { value: "a".repeat(480) },
      });
      // Partial single-field preview shows the canonical v2 prefix.
      expect(editor.querySelector("pre")?.textContent).toBe("Reason: " + "a".repeat(480));
      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceNextStep" }), {
        target: { value: "b" },
      });
      // Canonical "Reason: " + 480 + "\nNext step: " + 1 = 501 > 500.
      expect(screen.getByText("501 / 500")).toBeVisible();
      expect(screen.getByRole("button", { name: "declineGuidanceConfirm" })).toBeDisabled();
      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceReason" }), {
        target: { value: "a".repeat(479) },
      });
      expect(editor.querySelector("pre")?.textContent).toBe(
        "Reason: " + "a".repeat(479) + "\nNext step: b",
      );
      expect(screen.getByText("500 / 500")).toBeVisible();
      expect(screen.getByRole("button", { name: "declineGuidanceConfirm" })).toBeEnabled();
    } finally {
      spy.mockRestore();
    }
  });

  it("displays and counts exact localized v1 outgoing text at the Chinese 500-character boundary", async () => {
    const submit = vi.fn().mockResolvedValue(false);
    const interfaceModule = await import("@/lib/interfaceText");
    const spy = vi.spyOn(interfaceModule, "interfaceText").mockImplementation((key, vars) => {
      if (key === "declineGuidanceReasonPrefix") return "原因：";
      if (key === "declineGuidanceNextStepPrefix") return "下一步：";
      if (key === "declineGuidanceCount") return `${vars?.count} / ${vars?.max}`;
      return key;
    });
    try {
      render(
        <MemoryRouter>
          <ApprovalCard
            {...props}
            asyncKind="approval"
            cardSessionId="conv_guided"
            declineGuidanceFingerprint="bound-zh-v1"
            onSubmit={submit}
          />
        </MemoryRouter>,
      );
      fireEvent.click(screen.getByRole("button", { name: "declineGuidanceAction" }));
      const editor = screen.getByRole("region", { name: "declineGuidanceTarget" });
      const reasonAt500 = "a".repeat(489);
      const expectedAt500 = `原因： ${reasonAt500}\n下一步： b`;
      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceReason" }), {
        target: { value: reasonAt500 },
      });
      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceNextStep" }), {
        target: { value: "b" },
      });
      expect(Array.from(expectedAt500).length).toBe(500);
      expect(editor.querySelector("pre")?.textContent).toBe(expectedAt500);
      expect(screen.getByText("500 / 500")).toBeVisible();
      expect(screen.getByRole("button", { name: "declineGuidanceConfirm" })).toBeEnabled();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "declineGuidanceConfirm" }));
      });
      expect(submit).toHaveBeenCalledExactlyOnceWith("elic_async", "decline", {
        child_feedback: expectedAt500,
        decline_guidance_version: 1,
        request_fingerprint: "bound-zh-v1",
      });

      fireEvent.change(screen.getByRole("textbox", { name: "declineGuidanceReason" }), {
        target: { value: "a".repeat(490) },
      });
      expect(screen.getByText("501 / 500")).toBeVisible();
      expect(screen.getByRole("button", { name: "declineGuidanceConfirm" })).toBeDisabled();
    } finally {
      spy.mockRestore();
    }
  });

  it.each([
    { approvalBlind: true },
    { guidanceReadOnly: true },
    { approvalExpiry: { expiresAt: 1 } },
    { nativeDelivery: { state: "ready" as const, attempt: "direct" } },
    { exitPlanMode: { plan: "Review the proposal" } },
    { requestedSchema: { properties: { answer: { enum: ["first", "second"] } } } },
  ])("hides guided decline when the approval cannot accept it: %j", (override) => {
    render(
      <ApprovalCard
        {...props}
        asyncKind="approval"
        cardSessionId="conv_guided"
        declineGuidanceFingerprint="bound-request"
        {...override}
      />,
    );
    expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
  });

  it("hides the interrupt control on an async card but keeps Reject", () => {
    // An async card never parks a turn, so there is nothing to interrupt;
    // a blocking card with the same props still offers it (see the
    // interrupt describe above).
    render(<ApprovalCard {...props} asyncKind="question" interruptible />);

    expect(screen.getByTestId("approval-card-async-pill").textContent).toBe("Async");
    expect(screen.queryByRole("button", { name: "Reject & interrupt" })).toBeNull();
    expect(screen.getByRole("button", { name: /^reject$/i })).toBeDefined();
  });

  it("hides the question form's interrupt control on an async card", () => {
    const { rerender } = render(
      <ApprovalCard
        {...props}
        asyncKind="question"
        interruptible
        askUserQuestion={{
          questions: [
            {
              question: "Which framework?",
              header: "",
              options: [{ label: "React" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.queryByTestId("ask-user-question-abort")).toBeNull();
    const card = screen.getByTestId("approval-card");
    expect(card).toHaveClass("bg-card");
    expect(card).toHaveAttribute("data-slot", "alert");
    expect(card).toHaveAttribute("data-state", "pending");
    expect(card).toHaveAttribute("data-async-kind", "question");

    rerender(
      <ApprovalCard
        {...props}
        asyncKind="question"
        status="responded"
        response={{ action: "accept" }}
      />,
    );
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-state", "responded");
    expect(screen.getByTestId("approval-card")).not.toHaveAttribute("data-async-kind");
  });

  it.each([
    { name: "an async card in the chat", inChat: true, asyncKind: "question", sends: true },
    { name: "an async card outside the chat", inChat: false, asyncKind: "question", sends: false },
    { name: "a blocking card in the chat", inChat: true, asyncKind: null, sends: false },
  ] as const)("gives context code blocks the send action on $name only", async (row) => {
    const send = vi.fn(() => true);
    render(
      <CodeBlockSendContext.Provider value={send}>
        <ApprovalCard
          {...props}
          inChat={row.inChat}
          asyncKind={row.asyncKind}
          context={"```zsh\nssh-add -l\n```"}
          askUserQuestion={{
            questions: [
              {
                question: "Push the key?",
                header: "",
                options: [{ label: "Yes" }],
                multiSelect: false,
              },
            ],
          }}
        />
      </CodeBlockSendContext.Provider>,
    );
    const region = within(screen.getByTestId("ask-user-question-context"));
    await region.findByRole("button", { name: "Copy Code" });
    expect(region.queryAllByRole("button", { name: "Send as message" })).toHaveLength(
      row.sends ? 1 : 0,
    );
  });
});

describe("ApprovalCard — approve & switch to auto mode", () => {
  const props = {
    elicitationId: "elic_auto",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"git status"})',
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it.each([undefined, false])("does not offer auto mode when the hint is %s", (allowAutoMode) => {
    render(<ApprovalCard {...props} allowAutoMode={allowAutoMode} />);
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
  });

  it.each([
    {
      hint: { allow_auto_mode: true },
      button: /approve & switch to auto mode/i,
      content: { allow_auto_mode: true },
    },
    {
      hint: { permission_directories: ["/worktrees/branch", "/mount/real-branch"] },
      button: /approve & allow directories for this session/i,
      content: { allow_directories: true },
    },
  ])(
    "preserves $content through parsing, reduction, and rendering",
    ({ hint, button, content }) => {
      const events = [
        ...parseEventLines([
          JSON.stringify({
            event: "response.elicitation_request",
            data: {
              type: "response.elicitation_request",
              elicitation_id: props.elicitationId,
              params: {
                mode: "form",
                message: props.message,
                phase: props.phase,
                policy_name: props.policyName,
                requestedSchema: {},
                ...hint,
              },
            },
          }),
        ]),
      ];
      const blocks = new BlockStream().reduceSync(events);
      const bubbles = buildBubbles(blocks, null);
      const bubble = bubbles[0];
      expect(bubble.kind).toBe("assistant");
      if (bubble.kind !== "assistant") throw new Error("Expected an assistant bubble");
      const item = bubble.items[0];
      expect(item.kind).toBe("elicitation");
      if (item.kind !== "elicitation") throw new Error("Expected an elicitation card");
      const submitSpy = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ submitApproval: submitSpy });

      render(<ElicitationCard item={item} />);
      fireEvent.click(screen.getByRole("button", { name: button }));

      expect(submitSpy).toHaveBeenCalledExactlyOnceWith(props.elicitationId, "accept", content);
    },
  );

  it("keeps ordinary approval and rejection separate from the mode switch", () => {
    const onSubmit = vi.fn();
    render(<ApprovalCard {...props} allowAutoMode onSubmit={onSubmit} />);

    fireEvent.click(screen.getByRole("button", { name: /^approve$/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept");
    fireEvent.click(screen.getByRole("button", { name: /^reject$/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "decline");
    fireEvent.click(screen.getByRole("button", { name: /switch to auto mode/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept", {
      allow_auto_mode: true,
    });
  });

  it.each([
    {
      allowAllEdits: true,
      button: /accept & allow all edits/i,
      content: { allow_all_edits: true },
    },
    {
      rememberScope: { tool: "Bash" },
      button: /don't ask again for Bash/i,
      content: { remember: true },
    },
  ])("retains the narrower $button action alongside auto mode", (scope) => {
    const onSubmit = vi.fn();
    render(<ApprovalCard {...props} {...scope} allowAutoMode onSubmit={onSubmit} />);
    expect(screen.getByRole("button", { name: /switch to auto mode/i })).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: scope.button }));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith(props.elicitationId, "accept", scope.content);
  });

  it.each([
    ["accept", "Approved · auto mode"],
    ["decline", "Rejected"],
  ] as const)("shows the correct outcome for %s", (action, label) => {
    render(
      <ApprovalCard
        {...props}
        allowAutoMode
        status="responded"
        response={{ action, content: { allow_auto_mode: true } }}
      />,
    );
    expect(screen.getByText(label)).toBeDefined();
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
  });
});

describe("ApprovalCard — session directory access", () => {
  const props = {
    elicitationId: "elic_directories",
    message: "Claude wants to call **Edit**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: "Edit({})",
    requestedSchema: {},
    permissionDirectories: ["/worktrees/branch", "/mount/real branch"],
    status: "pending",
    response: null,
  } as const;

  it("shows the exact directories and requires a separate click to grant session access", () => {
    const onSubmit = vi.fn();
    render(
      <ApprovalCard
        {...props}
        permissionDirectories={[...props.permissionDirectories]}
        allowAutoMode
        allowAllEdits
        rememberScope={{ tool: "Edit" }}
        onSubmit={onSubmit}
      />,
    );
    for (const directory of props.permissionDirectories) {
      expect(screen.getByText(directory, { selector: "code" })).toBeDefined();
    }
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /allow all edits/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /don't ask again/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept");
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "decline");
    fireEvent.click(
      screen.getByRole("button", { name: "Approve & allow directories for this session" }),
    );
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept", {
      allow_directories: true,
    });
  });

  it.each([
    ["accept", true, true, "Approved · directory access for this session"],
    ["accept", false, true, "Approved"],
    ["decline", true, true, "Rejected"],
    ["accept", true, false, "Approved"],
  ] as const)("shows %s with consent %s and scope %s", (action, consent, hasScope, label) => {
    render(
      <ApprovalCard
        {...props}
        permissionDirectories={hasScope ? [...props.permissionDirectories] : undefined}
        status="responded"
        response={{ action, content: { allow_directories: consent } }}
      />,
    );
    expect(screen.getByText(label)).toBeDefined();
    expect(screen.queryByRole("button")).toBeNull();
    if (action === "accept" && consent && hasScope) {
      for (const directory of props.permissionDirectories) {
        expect(screen.getByText(directory, { selector: "code" })).toBeDefined();
      }
    }
  });
});

describe("ApprovalCard — accept & allow all edits", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("renders the third button only when allowAllEdits is set", () => {
    // The button must appear exactly when the server stamped the
    // edit-tool hint. If it leaked onto every binary card, users on
    // non-edit / non-claude-native prompts would see an action that
    // can't switch acceptEdits mode (a no-op).
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_edit"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        allowAllEdits={true}
      />,
    );
    expect(screen.getByRole("button", { name: /accept & allow all edits/i })).toBeDefined();
    // Approve and Reject still flank it.
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();

    // Without the hint (the default for Bash, codex, claude-sdk, etc.)
    // the third button is gone — proving the gating, not just that the
    // button can render.
    rerender(
      <ApprovalCard
        elicitationId="elic_bash"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByRole("button", { name: /accept & allow all edits/i })).toBeNull();
  });

  it("submits {action: 'accept', content: {allow_all_edits: true}} on click", () => {
    // The server reads ``content.allow_all_edits`` to emit the
    // ``setMode`` permission update. A wrong content shape here means
    // the session never switches to acceptEdits and the button
    // silently degrades to a plain Approve.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_edit_click"
        message="Claude wants to call **Write**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Write({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        allowAllEdits={true}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /accept & allow all edits/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_edit_click", "accept", {
      allow_all_edits: true,
    });
  });

  it("renders the auto-accepting-edits label in the responded state", () => {
    // After accepting via the button, the store stamps
    // ``content.allow_all_edits`` so the responded pill reflects that
    // the session switched to auto-accept-edits — distinct from a
    // plain "Approved".
    render(
      <ApprovalCard
        elicitationId="elic_edit_done"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { allow_all_edits: true } }}
        allowAllEdits={true}
      />,
    );

    expect(screen.getByText(/auto-accepting edits/i)).toBeDefined();
  });
});

describe("ApprovalCard — approve & don't ask again (persistent allow rule)", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("labels the remember button by the WebFetch host and hides it without the hint", () => {
    // The server stamps ``remember_scope`` only for non-edit tools.
    // For WebFetch the button names the domain so the user knows the
    // rule is domain-scoped, not tool-wide.
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_wf"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );
    const rememberButton = screen.getByRole("button", {
      name: /don't ask again for github\.com/i,
    });
    expect(rememberButton).toBeDefined();
    // The tooltip spells out the (session-scoped) domain grant.
    expect(rememberButton.getAttribute("title")).toBe(
      "Won't ask again for github.com for the rest of this session",
    );
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();

    // No hint (edit tool / ExitPlanMode / AskUserQuestion) → no button.
    rerender(
      <ApprovalCard
        elicitationId="elic_edit"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByTestId("approval-card-remember")).toBeNull();
  });

  it("labels the remember button by the tool name for a tool-wide scope", () => {
    // Non-WebFetch tools get a tool-wide scope (no host), so the
    // button names the tool instead of a domain.
    render(
      <ApprovalCard
        elicitationId="elic_bash"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "Bash" }}
      />,
    );
    const rememberButton = screen.getByRole("button", { name: /don't ask again for Bash/i });
    expect(rememberButton).toBeDefined();
    // Tool-wide grant is broader than a domain — the tooltip says "any".
    expect(rememberButton.getAttribute("title")).toBe(
      "Won't ask again for any Bash call for the rest of this session",
    );
  });

  it("submits {action: 'accept', content: {remember: true}} on click", () => {
    // The server reads ``content.remember`` to emit the ``addRules``
    // permission update; it re-derives the scope itself, so the client
    // sends only the flag.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_wf_click"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );

    fireEvent.click(screen.getByTestId("approval-card-remember"));

    expect(submitSpy).toHaveBeenCalledWith("elic_wf_click", "accept", {
      remember: true,
    });
  });

  it("renders the won't-ask-again label in the responded state", () => {
    render(
      <ApprovalCard
        elicitationId="elic_wf_done"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { remember: true } }}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );

    expect(screen.getByText(/won't ask again for github\.com/i)).toBeDefined();
  });
});

describe("ApprovalCard — Codex MCP persistence choices", () => {
  it("renders advertised persistence modes and returns the selected mode in _meta", () => {
    const submitSpy = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_codex_mcp"
        message={'Allow the omnigent MCP server to run tool "sys_read_inbox"?'}
        phase="codex_mcp_elicitation"
        policyName="codex_native_mcp_elicitation"
        contentPreview="{}"
        requestedSchema={{}}
        status="pending"
        response={null}
        codexPersistModes={["session", "always"]}
        onSubmit={submitSpy}
      />,
    );

    const sessionButton = screen.getByRole("button", { name: /approve for this session/i });
    const alwaysButton = screen.getByRole("button", { name: /always allow/i });
    expect(sessionButton).toBeDefined();
    expect(alwaysButton).toBeDefined();

    fireEvent.click(sessionButton);
    expect(submitSpy).toHaveBeenCalledWith("elic_codex_mcp", "accept", undefined, {
      persist: "session",
    });

    fireEvent.click(alwaysButton);
    expect(submitSpy).toHaveBeenLastCalledWith("elic_codex_mcp", "accept", undefined, {
      persist: "always",
    });
  });
});

describe("ApprovalCard — Antigravity permission prompt details", () => {
  const baseProps = {
    elicitationId: "elic_agy_perm",
    message: "Antigravity wants to run: pwd",
    phase: "agy_permission",
    policyName: "agy_native_permission",
    contentPreview: "",
    requestedSchema: {},
  } as const;

  it("shows the action description and both persist choices when advertised", () => {
    const submitSpy = vi.fn();
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
        onSubmit={submitSpy}
      />,
    );

    expect(screen.getByText("Running pwd command")).toBeDefined();
    const sessionAllow = screen.getByRole("button", {
      name: "Allow commands starting with pwd for this session",
    });
    expect(sessionAllow.getAttribute("title")).toBe(
      "Ask Antigravity to allow commands starting with “pwd” for this conversation",
    );
    fireEvent.click(sessionAllow);
    expect(submitSpy).toHaveBeenCalledWith("elic_agy_perm", "accept", undefined, {
      persist: "session",
    });
    const alwaysAllow = screen.getByRole("button", {
      name: "Always allow commands starting with pwd",
    });
    expect(alwaysAllow.getAttribute("title")).toBe(
      "Ask Antigravity to save a rule allowing commands starting with “pwd” for this Omnigent session",
    );
    fireEvent.click(alwaysAllow);
    expect(submitSpy).toHaveBeenCalledWith("elic_agy_perm", "accept", undefined, {
      persist: "always",
    });
  });

  it("keeps long persist patterns on one line without hiding the session scope", () => {
    const pattern = "python3 -c 'import sys; print(sys.version)' && ".repeat(6).trim();
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running a script", alwaysAllowPattern: pattern }}
        onSubmit={vi.fn()}
      />,
    );

    const sessionAllow = screen.getByRole("button", {
      name: `Allow commands starting with ${pattern} for this session`,
    });
    const alwaysAllow = screen.getByRole("button", {
      name: `Always allow commands starting with ${pattern}`,
    });
    for (const button of [sessionAllow, alwaysAllow]) {
      expectOneLinePrefixButton(button, pattern);
    }
    // The scope suffix is a separate item that does not shrink ahead of the pattern.
    const scope = within(sessionAllow).getByText("for this session");
    expect(scope).not.toHaveClass("shrink-[1000]");
    expect(scope).toHaveClass("mobile-app:whitespace-normal");
  });

  it("offers no persist choice when agy's prompt advertises none", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: null }}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("approval-card-agy-session-allow")).toBeNull();
    expect(screen.queryByTestId("approval-card-agy-always-allow")).toBeNull();
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
  });

  it("records an always-allow request without claiming it was saved", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="responded"
        response={{ action: "accept", _meta: { persist: "always" } }}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
      />,
    );

    expect(screen.getByText("Always allow requested")).toBeDefined();
  });

  it("records a session allow request without claiming it was saved", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="responded"
        response={{ action: "accept", _meta: { persist: "session" } }}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
      />,
    );

    expect(screen.getByText("Session allow requested")).toBeDefined();
  });
});

describe("ApprovalCard — multi-choice options", () => {
  beforeEach(() => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [],
    });
  });

  it("renders one button per option when requestedSchema describes an enum answer", () => {
    // The ask-user-question endpoint produces a schema with an
    // enum on `properties.answer`. The card must render those as
    // option buttons — without this branch the user sees an
    // approve/reject pair that doesn't match the question Claude
    // asked.
    render(
      <ApprovalCard
        elicitationId="elic_aqu"
        message="Which framework should we use?"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Which framework should we use?"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["React", "Vue", "Svelte"] },
          },
          required: ["answer"],
        }}
        status="pending"
        response={null}
      />,
    );

    const container = screen.getByTestId("approval-card-options");
    expect(container).toBeDefined();
    const card = screen.getByTestId("approval-card");
    expect(card).toHaveClass("bg-card");
    expect(card).toHaveAttribute("data-slot", "alert");
    expect(card).toHaveAttribute("data-state", "pending");
    expect(card).not.toHaveAttribute("data-async-kind");
    expect(screen.getByRole("button", { name: "React" })).toBeDefined();
    expect(screen.getByRole("button", { name: "Vue" })).toBeDefined();
    expect(screen.getByRole("button", { name: "Svelte" })).toBeDefined();
    // No binary buttons in this mode.
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /reject/i })).toBeNull();
  });

  it("submits {action: 'accept', content: {answer: <label>}} when an option is clicked", () => {
    // The hook endpoint shapes `updatedInput.answers` from the
    // content payload — if the click submits an empty or wrong
    // content shape, the endpoint falls through to TUI and the
    // selection is lost.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_pick"
        message="Pick one"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Pick one"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["Alpha", "Beta"] },
          },
        }}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Beta" }));

    expect(submitSpy).toHaveBeenCalledWith("elic_pick", "accept", { answer: "Beta" });
  });

  it("renders 'Selected: <label>' on the responded card when content carries an answer", () => {
    // The store stamps `response.content.answer` after a successful
    // The receipt at the submitted-answer position carries the full choice.
    render(
      <ApprovalCard
        elicitationId="elic_done"
        message="Pick one"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Pick one"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["Alpha", "Beta"] },
          },
        }}
        status="responded"
        response={{ action: "accept", content: { answer: "Alpha" } }}
      />,
    );

    expect(screen.getByText(/Selected/)).toBeDefined();
    expect(screen.queryByText(/Alpha/)).toBeNull();
  });
});

describe("ApprovalCard — AskUserQuestion form (parsed from content_preview)", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  const sampleSinglePreview =
    'AskUserQuestion({"questions": [{"question": "Which framework?", ' +
    '"header": "Framework", "options": [{"label": "React"}, {"label": "Vue"}], ' +
    '"multiSelect": false}]})';

  const sampleMultiPreview =
    'AskUserQuestion({"questions": [' +
    '{"question": "Pick snacks", "options": ' +
    '[{"label": "Popcorn"}, {"label": "Pretzels"}], "multiSelect": true}]})';

  it("renders the form (radio inputs) for a single-select question", () => {
    // Single-select must use radios so the user can only pick one
    // — checkboxes would imply multi-select which mismatches the
    // tool's contract. Includes the trailing custom-input row's
    // radio for free-form entry.
    render(
      <ApprovalCard
        elicitationId="elic_form"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.getByText("Which framework?")).toBeDefined();
    expect(screen.getByText("Framework")).toBeDefined();
    // 2 option radios + 1 custom-row radio (free-form).
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    expect(radios[0]!.getAttribute("type")).toBe("radio");
  });

  it("renders checkbox inputs for a multiSelect question", () => {
    render(
      <ApprovalCard
        elicitationId="elic_multi"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    // 2 option checkboxes + 1 custom-row checkbox (free-form).
    const checkboxes = screen.getAllByRole("checkbox");
    expect(checkboxes).toHaveLength(3);
    expect(checkboxes[0]!.getAttribute("type")).toBe("checkbox");
  });

  it("gates Submit until a multi-select question has at least one selection", () => {
    // Without this gate Submit fires with half-filled answers and
    // the user can't tell which questions still need attention. The
    // single-select question starts on its first option, so the gate
    // here is exercised by the unanswered multi-select slide.
    render(
      <ApprovalCard
        elicitationId="elic_gate"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Which framework?",
              options: [{ label: "React" }, { label: "Vue" }],
              multiSelect: false,
            },
            {
              question: "Pick snacks",
              options: [{ label: "Popcorn" }, { label: "Pretzels" }],
              multiSelect: true,
            },
          ],
        }}
      />,
    );

    // Submit only exists on the last slide, where the multi-select is
    // still unanswered.
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    const submit = screen.getByRole("button", { name: /submit/i });
    expect(submit.hasAttribute("disabled")).toBe(true);

    fireEvent.click(screen.getByLabelText("Popcorn"));
    expect(submit.hasAttribute("disabled")).toBe(false);
    fireEvent.click(screen.getByLabelText("Popcorn"));
    expect(submit.hasAttribute("disabled")).toBe(true);
  });

  it.each(["React", "Vue"])("submits the chosen answer %s only on Submit", (answer) => {
    // The chat store gets ``{action: "accept", content}`` where
    // ``content`` IS the flat answers map — each question text is
    // a top-level key, with the selected label as the value.
    // Matches MCP's ElicitResult.content shape (str|int|float|bool|
    // list[str]|null per field). Wrapping in a nested ``answers``
    // object would fail server-side validation.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId={`elic_submit_${answer}`}
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByLabelText("React")).toBeChecked();
    expect(screen.getByLabelText("Vue")).not.toBeChecked();
    expect(submitSpy).not.toHaveBeenCalled();
    if (answer === "Vue") fireEvent.click(screen.getByLabelText("Vue"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith(`elic_submit_${answer}`, "accept", {
      "Which framework?": answer,
    });
  });

  it("submits one interrupting cancel without calling the interrupt API", async () => {
    const original = useChatStore.getState();
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    const stopSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy, stop: stopSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_abort"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
        interruptible={true}
      />,
    );

    fireEvent.click(screen.getByTestId("ask-user-question-abort"));
    await vi.waitFor(() => {
      expect(submitSpy).toHaveBeenCalledTimes(1);
    });
    expect(submitSpy).toHaveBeenCalledWith(
      "elic_abort",
      "cancel",
      undefined,
      { interrupt: true },
      undefined,
    );
    expect(stopSpy).not.toHaveBeenCalled();
    useChatStore.setState({
      submitApproval: original.submitApproval,
      stop: original.stop,
    } as Partial<ReturnType<typeof useChatStore.getState>>);
  });

  it("omits abort when the card is not interruptible", () => {
    render(
      <ApprovalCard
        elicitationId="elic_not_interruptible"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.queryByTestId("ask-user-question-abort")).toBeNull();
  });

  it("wraps the action row and keeps the abort control's full accessible name", () => {
    // On a phone-width card the four controls overflowed the right edge; the
    // row now wraps. The narrow layout shows the short "Interrupt" label, so
    // the full name has to survive on the control itself (accessible name and
    // tooltip) rather than only in the visible text. Visual overflow itself
    // cannot be asserted in jsdom — this covers the class and the name.
    render(
      <ApprovalCard
        elicitationId="elic_wrap"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
        interruptible={true}
      />,
    );

    const abort = screen.getByTestId("ask-user-question-abort");
    expect(abort.parentElement).toHaveClass("flex-wrap");
    expect(abort).toHaveAttribute("aria-label", "Cancel & interrupt");
    expect(abort).toHaveAttribute("title", "Cancel & interrupt");
    expect(screen.getByRole("button", { name: "Cancel & interrupt" })).toBe(abort);
    // The short label that replaces it on narrow widths.
    expect(screen.getByText("Interrupt")).toBeDefined();
  });

  it("omits the abort control when the card routes verdicts elsewhere", () => {
    // The Inbox renders cards for sessions other than the active one and
    // supplies its own submitter. An abort there would interrupt whichever
    // conversation the chat store happens to be showing, so the control is
    // not offered rather than offered and wrong.
    render(
      <ApprovalCard
        elicitationId="elic_inbox"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
        interruptible={true}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.queryByTestId("ask-user-question-abort")).toBeNull();
  });

  it("submits structured question answers keyed by id when present", () => {
    // Codex requestUserInput questions carry stable ids that the
    // app-server expects in the result. The display text is only UI
    // copy; submitting by text would make the server return an empty
    // answers object to Codex.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_codex_id"
        message="Codex needs input"
        phase="codex_request_user_input"
        policyName="codex_native_request_user_input"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "framework",
              question: "Which framework?",
              header: "Framework",
              options: [{ label: "React" }, { label: "Vue" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    fireEvent.click(screen.getByLabelText("React"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_codex_id", "accept", {
      framework: "React",
    });
  });

  it("labels Codex structured input prompts as Codex prompts", () => {
    // Codex and Claude share the structured AskUserQuestion renderer,
    // but the title must reflect the producer. Otherwise a Codex plan
    // prompt in web incorrectly says "Claude has questions".
    render(
      <ApprovalCard
        elicitationId="elic_codex_label"
        message="Codex needs input"
        phase="codex_request_user_input"
        policyName="codex_native_request_user_input"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "plan_decision",
              question: "Implement this plan?",
              header: "Plan",
              options: [{ label: "Yes, implement this plan" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Codex needs input")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it("titles a workflow question with the task waiting on it, on any harness", () => {
    render(
      <ApprovalCard
        elicitationId="elicit_journal_1"
        message="Waiting for you on Review and approve the plan"
        phase="workflow_request_input"
        policyName=""
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Approve this plan?",
              header: "Plan approval",
              options: [{ label: "Approve (recommended)" }, { label: "Request changes" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Waiting for you on Review and approve the plan")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it("labels Antigravity structured input prompts as Antigravity prompts", () => {
    // Antigravity (agy) reuses the same AskUserQuestion renderer via the
    // ``ask_user_question`` extra, so the title must reflect the producer
    // rather than defaulting to "Claude has questions".
    render(
      <ApprovalCard
        elicitationId="elic_agy_label"
        message="Antigravity needs your input"
        phase="agy_ask_question"
        policyName="agy_native_ask_question"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "0",
              question: "What type of project?",
              options: [{ label: "Web app" }, { label: "CLI tool" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Antigravity needs your input")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it.each([
    {
      name: "Cursor policy",
      policyName: "cursor_native_permission",
      phase: "pre_tool_use",
      title: "Cursor has questions",
    },
    {
      name: "Devin policy",
      policyName: "devin_native_ask_question",
      phase: "pre_tool_use",
      title: "Devin needs your input",
    },
    {
      name: "Devin phase without a policy",
      policyName: "",
      phase: "devin_ask_question",
      title: "Devin needs your input",
    },
    {
      name: "Antigravity phase ahead of Cursor policy",
      policyName: "cursor_native_permission",
      phase: "agy_ask_question",
      title: "Antigravity needs your input",
    },
    {
      name: "the generic default for unknown prefixes",
      policyName: "question_policy",
      phase: "pre_tool_use",
      title: "Agent has questions",
    },
  ])("labels structured input prompts using $name", ({ policyName, phase, title }) => {
    render(
      <ApprovalCard
        elicitationId="elic_question_label"
        message="AskQuestion Demo"
        phase={phase}
        policyName={policyName}
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "demo_topic",
              question: "What kind of example would you like to see?",
              options: [{ label: "A coding-related question" }, { label: "A workflow question" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText(title)).toBeDefined();
  });

  it.each([
    {
      name: "SDK",
      message: "Codex has questions",
      policyName: "omnigent_async_question",
    },
    {
      name: "native",
      message: "Codex has questions",
      policyName: "codex_async_question",
    },
    {
      name: "unknown-agent",
      message: "Agent has questions",
      policyName: "omnigent_async_question",
    },
  ])("uses the server agent name for $name async question cards", ({ message, policyName }) => {
    render(
      <ApprovalCard
        elicitationId={`elic_async_title_${policyName}`}
        message={message}
        phase="async_question"
        policyName={policyName}
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        asyncKind="question"
        askUserQuestion={{ questions: [{ question: "Continue?", options: [] }] }}
      />,
    );

    expect(screen.getByText(message)).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it.each([
    {
      name: "Claude SDK pre-tool",
      policyName: "claude_sdk_permission",
      phase: "pre_tool_use",
      expectedTitle: "Claude SDK has questions",
    },
    {
      name: "Claude SDK tool-call",
      policyName: "claude_sdk_permission",
      phase: "tool_call",
      expectedTitle: "Claude SDK has questions",
    },
    {
      name: "Claude native",
      policyName: "claude_native_permission",
      phase: "pre_tool_use",
      expectedTitle: "Claude Code has questions",
    },
  ])("names $name structured questions", ({ policyName, phase, expectedTitle }) => {
    render(
      <ApprovalCard
        elicitationId={`elic_question_title_${policyName}_${phase}`}
        message="Claude wants to use **AskUserQuestion**"
        phase={phase}
        policyName={policyName}
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{ questions: [{ question: "Continue?", options: [] }] }}
      />,
    );

    expect(screen.getByText(expectedTitle)).toBeDefined();
    expect(screen.queryByText("Agent has questions")).toBeNull();
  });

  it.each(["__proto___sdk_permission", "constructor_sdk_permission"])(
    "uses the generic title for inherited SDK label key %s",
    (policyName) => {
      render(
        <ApprovalCard
          elicitationId={`elic_unknown_sdk_${policyName}`}
          message="Unknown wants to use **AskUserQuestion**"
          phase="pre_tool_use"
          policyName={policyName}
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{ questions: [{ question: "Continue?", options: [] }] }}
        />,
      );

      expect(screen.getByText("Agent has questions")).toBeDefined();
    },
  );

  it.each([
    {
      name: "select",
      harness: "Pi",
      options: [{ label: "Allow" }, { label: "Block" }],
      isOther: false,
      value: "Allow",
      textInput: undefined,
    },
    {
      name: "input",
      harness: "Pi",
      options: [],
      isOther: true,
      value: "hello world",
      textInput: undefined,
    },
    ...["original note", "Keep as-is", "", "  two\nlines\n"].map((value) => ({
      name: `editor ${JSON.stringify(value)}`,
      harness: "Pi",
      options: [],
      isOther: true,
      value,
      textInput: { default: "original note" },
    })),
    {
      name: "plan choice",
      harness: "Codex",
      options: [{ label: "Implement the plan" }, { label: "Keep planning" }],
      isOther: false,
      value: "Implement the plan",
      textInput: undefined,
    },
  ])(
    "submits a $harness $name using its supported inputs",
    ({ name, options, isOther, value, harness, textInput }) => {
      // A spied submit keeps the draft, so each case gets its own card.
      const elicitationId = `elic_pi_${name}`;
      const submitSpy = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ submitApproval: submitSpy } as Partial<
        ReturnType<typeof useChatStore.getState>
      >);
      render(
        <ApprovalCard
          elicitationId={elicitationId}
          message="Pi question"
          phase={harness === "Pi" ? "pi_extension_ui" : "codex_request_user_input"}
          policyName={
            harness === "Pi" ? "pi_native_extension_ui" : "codex_native_request_user_input"
          }
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{
            questions: [
              {
                id: "0",
                question: "Pi question",
                options,
                multiSelect: false,
                isOther,
                textInput,
              },
            ],
          }}
        />,
      );
      expect(
        screen.getByText(harness === "Pi" ? "Pi needs your input" : "Codex needs input"),
      ).toBeDefined();
      expect(screen.queryByText("Claude has questions")).toBeNull();
      const submit = screen.getByTestId("ask-user-question-submit");
      expect(submit.hasAttribute("disabled")).toBe(!textInput);
      if (textInput) {
        expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(textInput.default);
      }
      if (isOther) {
        if (value !== textInput?.default) {
          fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
            target: { value },
          });
        }
      } else {
        expect(screen.queryByTestId("ask-user-question-custom-input")).toBeNull();
        fireEvent.click(screen.getByLabelText(value));
        expect(screen.getByLabelText(value)).toBeChecked();
      }
      expect(submit.hasAttribute("disabled")).toBe(false);
      fireEvent.click(submit);
      expect(submitSpy).toHaveBeenCalledWith(elicitationId, "accept", { "0": value });
    },
  );

  it("submits multi-select answers as an array", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_multi_submit"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("Popcorn"));
    fireEvent.click(screen.getByLabelText("Pretzels"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_multi_submit", "accept", {
      "Pick snacks": ["Popcorn", "Pretzels"],
    });
  });

  it("prefers the server-stamped askUserQuestion payload over content_preview", () => {
    // The structured payload carries the FULL questions+options
    // (not subject to content_preview's 1024-char truncation). The
    // card MUST render the structured version when both are
    // present, even if content_preview is empty or wrong.
    render(
      <ApprovalCard
        elicitationId="elic_structured"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="AskUserQuestion(<TRUNCATED-GARBAGE>"
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Which database?",
              options: [{ label: "Postgres" }, { label: "MySQL" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.getByText("Which database?")).toBeDefined();
    expect(screen.getByLabelText("Postgres")).toBeDefined();
    expect(screen.getByLabelText("MySQL")).toBeDefined();
  });

  it("renders one question at a time and navigates between them via Prev/Next", () => {
    // Carousel layout: only the current question's fieldset is in
    // the DOM. Without this guard the form stacks every question
    // vertically, which becomes unreadable for 3+ question batches.
    render(
      <ApprovalCard
        elicitationId="elic_carousel"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "First?",
              header: "",
              options: [{ label: "A", description: "" }],
              multiSelect: false,
            },
            {
              question: "Second?",
              header: "",
              options: [{ label: "B", description: "" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    // Only the first question's fieldset is rendered.
    expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
    expect(screen.getByText("First?")).toBeDefined();
    expect(screen.queryByText("Second?")).toBeNull();

    // Next reveals the second question.
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 2 of 2:");
    expect(screen.queryByText("First?")).toBeNull();
    expect(screen.getByText("Second?")).toBeDefined();

    // Prev returns to the first.
    fireEvent.click(screen.getByTestId("ask-user-question-prev"));
    expect(screen.getByText("First?")).toBeDefined();
  });

  it("submits every default after navigating to the final question", () => {
    // Submit is the only path to commit the form, so it only
    // makes sense on the last slide — earlier slides expose Next.
    // Without this, users could submit prematurely and the LLM
    // sees half-filled answers.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_submit_last"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Q1",
              header: "",
              options: [{ label: "A", description: "" }],
              multiSelect: false,
            },
            {
              question: "Q2",
              header: "",
              options: [{ label: "B", description: "" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.queryByTestId("ask-user-question-submit")).toBeNull();
    expect(screen.getByLabelText("A")).toBeChecked();
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(screen.getByLabelText("B")).toBeChecked();
    expect(submitSpy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    expect(submitSpy).toHaveBeenCalledWith("elic_submit_last", "accept", { Q1: "A", Q2: "B" });
  });

  it("accepts a custom-text answer that wins over the radio selection", () => {
    // Single-select: typing in the custom input OVERRIDES any
    // selected radio. The user clearly wants their typed value;
    // submitting a stale radio click would silently lose the
    // free-form answer.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_custom_single"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("React"));
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Solid" },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));

    expect(submitSpy).toHaveBeenCalledWith("elic_custom_single", "accept", {
      "Which framework?": "Solid",
    });
  });

  it("appends custom-text answer to multi-select checkbox selections", () => {
    // Multi-select: custom text is APPENDED to the checked
    // options on submit. The user can both pick known options
    // AND volunteer a free-form addition.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_custom_multi"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("Popcorn"));
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Chips" },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));

    expect(submitSpy).toHaveBeenCalledWith("elic_custom_multi", "accept", {
      "Pick snacks": ["Popcorn", "Chips"],
    });
  });

  it("auto-checks the custom radio when the user starts typing", () => {
    // The custom row's radio/checkbox needs to be selected for
    // the typed value to count as the answer. Auto-checking on
    // first keystroke means the user doesn't have to click twice
    // (type + click radio). Without this, typing alone leaves the
    // question "unanswered" which surprises the user — they typed
    // something, yet Submit stays disabled.
    render(
      <ApprovalCard
        elicitationId="elic_autocheck"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    const customToggle = screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement;
    expect(customToggle.checked).toBe(false);

    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Solid" },
    });

    // Picking up the latest DOM state — auto-check should now be on.
    expect(
      (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
    ).toBe(true);
    expect(screen.getByTestId("ask-user-question-submit").hasAttribute("disabled")).toBe(false);
  });

  const twoPane = {
    label: "Two-pane",
    description: "Side-by-side",
    preview: "[editor] | [output]",
  };
  const single = { label: "Single", description: "One pane", preview: "[editor only]" };
  const keepCurrent = { label: "Keep current", description: "No change" };

  function renderLayoutQuestion(options: ClaudeQuestionOption[], multiSelect = false) {
    render(
      <ApprovalCard
        elicitationId="elic_preview"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{ questions: [{ question: "Layout?", header: "", options, multiSelect }] }}
      />,
    );
  }

  const previewText = () => screen.queryByTestId("ask-user-question-previews")?.textContent ?? null;

  it("preselects the first option and previews it, then follows the selection", () => {
    renderLayoutQuestion([twoPane, single, keepCurrent]);

    expect(previewText()).toContain("[editor] | [output]");
    expect(previewText()).not.toContain("[editor only]");
    expect(screen.getByLabelText(/Two-pane/)).toBeChecked();
    expect(screen.getAllByRole("radio", { checked: true })).toHaveLength(1);
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();

    // Description is concatenated into the label text by the DOM
    // so a literal ``getByLabelText("Single")`` doesn't match;
    // a regex picks out the label by its prefix.
    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toContain("[editor only]");
    expect(previewText()).not.toContain("[editor] | [output]");

    fireEvent.click(screen.getByLabelText(/Keep current/));
    expect(previewText()).toBeNull();

    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    expect(previewText()).toBeNull();
    expect(screen.getByTestId("ask-user-question-submit")).toBeDisabled();
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "A different layout" },
    });
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();
    expect(previewText()).toBeNull();
  });

  it("preselects the first option even when it has no preview", () => {
    renderLayoutQuestion([keepCurrent, twoPane, single]);

    expect(previewText()).toBeNull();
    expect(screen.getByLabelText(/Keep current/)).toBeChecked();
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();
  });

  it("shows multi-select previews only for checked options", () => {
    renderLayoutQuestion([twoPane, single, keepCurrent], true);
    expect(previewText()).toBeNull();
    expect(screen.queryAllByRole("checkbox", { checked: true })).toHaveLength(0);

    // Description is concatenated into the label text by the DOM
    // so a literal ``getByLabelText("Single")`` doesn't match;
    // a regex picks out the label by its prefix.
    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toContain("[editor only]");
    expect(previewText()).not.toContain("[editor] | [output]");

    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toBeNull();
  });

  it("renders a compact Submitted card after the answer moves into the transcript", () => {
    // After submit the card retains the response so the user (and
    // anyone scrolling history) sees a compact pill; the receipt carries
    // the answer at the submitted-answer position. ``content`` is the flat MCP map.
    render(
      <ApprovalCard
        elicitationId="elic_done"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          content: { "Which framework?": "Vue" },
        }}
      />,
    );

    expect(screen.getByText(/Submitted/)).toBeDefined();
    expect(screen.queryByText(/Vue/)).toBeNull();
    // The user already answered, so the pending-tense gating message
    // ("wants to call AskUserQuestion") would read as if the prompt
    // were still outstanding.
    expect(screen.queryByText(/wants to call/)).toBeNull();
  });

  it("keeps a historical tool-result-only answer readable on its rebuilt card", () => {
    render(
      <ApprovalCard
        elicitationId="answered:call_old"
        message=""
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          content: { "Why?\nGive context": "because\nA → B" },
          _meta: { answerFallback: true },
        }}
      />,
    );
    const fallback = screen.getByTestId("answered-card-fallback");
    expect(fallback.textContent).toContain("Why?\nGive context");
    expect(fallback.textContent).toContain("because\nA → B");
    expect(fallback.querySelector("p:last-child")).toHaveClass("whitespace-pre-wrap");
  });

  it("redacts an explicitly secret historical fallback answer", () => {
    render(
      <ApprovalCard
        elicitationId="answered:secret"
        message=""
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        askUserQuestion={{
          questions: [
            { question: "Access phrase?", isSecret: true, options: [], multiSelect: false },
          ],
        }}
        status="responded"
        response={{
          action: "accept",
          content: { "Access phrase?": "private value" },
          _meta: { answerFallback: true },
        }}
      />,
    );
    expect(screen.getByTestId("answered-card-fallback").textContent).toContain("[redacted]");
    expect(screen.queryByText("private value")).toBeNull();
  });

  it("shows attachment-like answers as typed, and a session marker as a pill", () => {
    const { container } = render(
      <ApprovalCard
        elicitationId="elic_literal"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          _meta: { answerFallback: true },
          content: {
            "Which framework?": "[Attached: /tmp/report.txt]",
            "Pick snacks": ["[Attached: /tmp/a.txt]", "plain"],
            "Any notes?":
              'Base it on the fix from [Session: "Fix CI" id=s_ci subagent=no]\n\n[Tagged sessions: read with sys_session_get_history]',
          },
        }}
        askUserQuestion={{
          questions: [
            { question: "Which framework?", multiSelect: false, options: [{ label: "React" }] },
            { question: "Pick snacks", multiSelect: true, options: [{ label: "Popcorn" }] },
            { question: "Any notes?", multiSelect: false, options: [{ label: "None" }] },
          ],
        }}
      />,
    );
    expect(container.textContent).toContain("[Attached: /tmp/report.txt]");
    expect(container.textContent).toContain("[Attached: /tmp/a.txt], plain");
    // A session marker in the same card is a pill, with its tool hint hidden.
    expect(screen.getByTestId("mention-pill")).toHaveTextContent("@Fix CI");
    expect(container.textContent).toContain("Base it on the fix from");
    expect(container.textContent).not.toContain("[Session:");
    expect(container.textContent).not.toContain("Tagged sessions");
  });

  describe("unsent answers across a remount", () => {
    const draftQuestions: ClaudeQuestion[] = [
      {
        question: "Pick a codename",
        header: "",
        options: [
          { label: "Alpha", description: "" },
          { label: "Bravo", description: "" },
        ],
        multiSelect: false,
      },
      {
        question: "Describe the rollout",
        header: "",
        options: [{ label: "Staged", description: "" }],
        multiSelect: false,
      },
    ];

    function pendingQuestionsCard(elicitationId: string, questions: ClaudeQuestion[]) {
      return (
        <ApprovalCard
          elicitationId={elicitationId}
          message="Claude wants to call AskUserQuestion"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{ questions }}
        />
      );
    }

    function savedDraft(elicitationId: string, questions: ClaudeQuestion[]) {
      return getAskUserQuestionDraft(elicitationId, askUserQuestionSignature(questions));
    }

    function renderPendingQuestions(elicitationId: string, questions: ClaudeQuestion[]) {
      return render(pendingQuestionsCard(elicitationId, questions));
    }

    function answerFirstAndTypeSecond() {
      fireEvent.click(screen.getByLabelText("Bravo"));
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
        target: { value: "Keep this partial answer" },
      });
    }

    function expectFreshCard() {
      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
      expect(screen.getByLabelText("Alpha")).toBeChecked();
      expect(screen.getByLabelText("Bravo")).not.toBeChecked();
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "",
      );
    }

    it("restores the carousel position, selection and typed text", () => {
      const first = renderPendingQuestions("elic_draft_restore", draftQuestions);
      answerFirstAndTypeSecond();
      first.unmount();

      renderPendingQuestions("elic_draft_restore", structuredClone(draftQuestions));

      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 2 of 2:");
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "Keep this partial answer",
      );
      expect(
        (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
      ).toBe(true);
      fireEvent.click(screen.getByTestId("ask-user-question-prev"));
      expect(screen.getByLabelText("Bravo")).toBeChecked();
    });

    it("restores the same draft on the successor's freshly issued card", async () => {
      useScopedTestDrafts();
      const interactionId = "elic_draft_original";
      function renderQuestion(elicitationId: string) {
        const events = parseEventLines([
          JSON.stringify({
            event: "response.elicitation_request",
            data: {
              elicitation_id: elicitationId,
              params: {
                message: "Which changes should we make?",
                phase: "pre_tool_use",
                policy_name: "claude_native_permission",
                async_kind: "question",
                ask_user_question: { questions: draftQuestions },
                ...(elicitationId === interactionId ? {} : { interaction_id: interactionId }),
              },
            },
          }),
        ]);
        const [bubble] = buildBubbles(new BlockStream().reduceSync([...events]), null);
        if (bubble?.kind !== "assistant") throw new Error("Expected an assistant bubble");
        const [item] = bubble.items;
        if (item?.kind !== "elicitation") throw new Error("Expected a question card");
        return render(<ElicitationCard item={item} />);
      }

      const first = renderQuestion(interactionId);
      answerFirstAndTypeSecond();
      await waitFor(() => expect(savedDraft(interactionId, draftQuestions)?.currentIndex).toBe(1));
      first.unmount();

      renderQuestion("elic_draft_successor");
      expect(screen.getByTestId("ask-user-question-progress")).toHaveTextContent("Question 2 of 2");
      expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
        "Keep this partial answer",
      );
    });

    it("starts fresh when a mounted card's questions change", () => {
      const first = renderPendingQuestions("elic_draft_replaced", draftQuestions);
      answerFirstAndTypeSecond();
      const [firstQuestion, ...rest] = draftQuestions;
      const replaced = [{ ...firstQuestion!, question: "Pick another codename" }, ...rest];

      first.rerender(pendingQuestionsCard("elic_draft_replaced", replaced));
      expect(screen.getByText("Previous answers")).toBeInTheDocument();
      expect(screen.getByText(/Keep this partial answer/)).toBeInTheDocument();
      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
      expect(screen.getByLabelText("Alpha")).toBeChecked();
      first.unmount();

      renderPendingQuestions("elic_draft_replaced", replaced);
      expectFreshCard();
    });

    it("keeps answers when an equivalent payload replaces the questions", () => {
      const card = renderPendingQuestions("elic_draft_equivalent", draftQuestions);
      answerFirstAndTypeSecond();
      clearAskUserQuestionDraft("elic_draft_equivalent");
      // The structured payload of the same prompt: no empty fields, other key order.
      const structured = draftQuestions.map(({ question, options, multiSelect }) => ({
        multiSelect,
        options: options.map(({ label }) => ({ label })),
        question,
      }));

      card.rerender(pendingQuestionsCard("elic_draft_equivalent", structured));

      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "Keep this partial answer",
      );
      expect(savedDraft("elic_draft_equivalent", draftQuestions)).toBeUndefined();
    });

    it("keeps no draft for an untouched card with a prefilled text answer", () => {
      const prefilled: ClaudeQuestion[] = [
        {
          question: "Name the branch",
          options: [],
          multiSelect: false,
          textInput: { default: "main" },
        },
      ];
      renderPendingQuestions("elic_draft_prefilled", prefilled).unmount();

      expect(savedDraft("elic_draft_prefilled", prefilled)).toBeUndefined();
    });

    it("drops the draft once a restored card's answers are undone", () => {
      const regionQuestions: ClaudeQuestion[] = [
        {
          question: "Pick regions",
          header: "",
          options: [{ label: "eu-west", description: "" }],
          multiSelect: true,
        },
      ];
      const first = renderPendingQuestions("elic_draft_undone", regionQuestions);
      fireEvent.click(screen.getByLabelText("eu-west"));
      first.unmount();
      expect(savedDraft("elic_draft_undone", regionQuestions)).toBeDefined();

      renderPendingQuestions("elic_draft_undone", regionQuestions);
      fireEvent.click(screen.getByLabelText("eu-west"));

      expect(savedDraft("elic_draft_undone", regionQuestions)).toBeUndefined();
    });

    it.each([
      [
        "typed",
        () =>
          fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
            target: { value: "sk-not-for-storage" },
          }),
      ],
      ["chosen", () => fireEvent.click(screen.getByLabelText("Use another saved token"))],
    ])("does not keep a %s answer to a secret question", async (how, answerSecret) => {
      useScopedTestDrafts();
      const secretQuestions: ClaudeQuestion[] = [
        {
          id: "token",
          question: "Paste the API token",
          options: [{ label: "Use the saved token" }, { label: "Use another saved token" }],
          multiSelect: false,
          isSecret: true,
        },
        { id: "region", question: "Pick a region", options: [], multiSelect: false },
      ];
      const elicitationId = `elic_draft_secret_${how}`;
      const first = renderPendingQuestions(elicitationId, secretQuestions);
      answerSecret();
      expect(savedDraft(elicitationId, secretQuestions)).toBeUndefined();
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
        target: { value: "eu-west" },
      });
      await waitFor(() => expect(Object.values(localStorage).join(" ")).toContain("eu-west"));
      expect(Object.values(localStorage).join(" ")).not.toContain("sk-not-for-storage");
      first.unmount();

      renderPendingQuestions(elicitationId, secretQuestions);

      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "eu-west",
      );
      fireEvent.click(screen.getByTestId("ask-user-question-prev"));
      expect(screen.getByLabelText("Use the saved token")).toBeChecked();
      expect(screen.getByLabelText("Use another saved token")).not.toBeChecked();
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "",
      );
      expect(
        (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
      ).toBe(false);
    });
  });
});

describe("ApprovalCard — ExitPlanMode plan review", () => {
  const samplePlan =
    "# Migration plan\n\nMove the parser into **its own module**.\n\n- step one\n- step two\n";
  const planProps = {
    message: "Claude wants to call **ExitPlanMode**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `ExitPlanMode({"plan": "# Migration plan"})`,
    requestedSchema: {},
    exitPlanMode: {
      plan: samplePlan,
      planFilePath: "/Users/example/.claude/plans/migration.md",
    },
    // The server stamps the auto-mode hint on every plan card.
    allowAllEdits: true,
  } as const;

  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("offers Reject & interrupt beside the plan reject action", () => {
    const original = useChatStore.getState().declineAndInterrupt;
    const abortSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ declineAndInterrupt: abortSpy });
    try {
      render(
        <ApprovalCard
          elicitationId="elic_plan_abort"
          status="pending"
          response={null}
          {...planProps}
          interruptible
        />,
      );

      const abort = screen.getByRole("button", { name: "Reject & interrupt" });
      expect(abort.previousElementSibling).toBe(
        screen.getByRole("button", { name: "Reject with feedback" }),
      );
      expect(abort).toHaveAttribute("aria-label", "Reject & interrupt");
      expect(abort).toHaveAttribute("title", "Reject & interrupt");
      fireEvent.click(screen.getByRole("button", { name: "Reject with feedback" }));
      const feedbackAbort = screen.getByRole("button", { name: "Reject & interrupt" });
      expect(feedbackAbort.previousElementSibling).toBe(
        screen.getByRole("button", { name: "Reject plan" }),
      );
      fireEvent.click(feedbackAbort);

      expect(abortSpy).toHaveBeenCalledExactlyOnceWith("elic_plan_abort", undefined);
    } finally {
      useChatStore.setState({ declineAndInterrupt: original });
    }
  });

  it("renders the plan as markdown with the three plan-review actions", async () => {
    // The structured `exitPlanMode` extra must drive a dedicated
    // plan card: markdown-rendered plan + the three native-dialog
    // actions — NOT the generic binary card with a raw JSON preview.
    render(
      <ApprovalCard elicitationId="elic_plan" status="pending" response={null} {...planProps} />,
    );

    expect(screen.getByText("Plan review")).toBeDefined();
    // Markdown parsed: the heading text renders as element content
    // (Streamdown parses async — wait for it). If the plan were
    // dumped as preformatted JSON, the literal "# Migration plan"
    // marker would appear instead of a parsed heading.
    expect(await screen.findByRole("heading", { name: "Migration plan" })).toBeDefined();
    expect(screen.getByRole("button", { name: /yes, and use auto mode/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /yes, manually approve edits/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject with feedback/i })).toBeDefined();
    // The generic binary buttons and the raw preview must NOT render.
    expect(screen.queryByRole("button", { name: /^approve$/i })).toBeNull();
    expect(screen.queryByText(/ExitPlanMode\(/)).toBeNull();
  });

  it("submits {accept, allow_all_edits} for 'Yes, and use auto mode'", () => {
    // Auto mode rides the same content flag as the edit-tool
    // affordance; the server echoes setMode→auto. A wrong shape
    // here means the plan executes but every edit re-prompts.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_auto"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /yes, and use auto mode/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_auto", "accept", {
      allow_all_edits: true,
    });
  });

  it("submits a plain accept for 'Yes, manually approve edits'", () => {
    // Plain accept must carry NO content — an accidental
    // allow_all_edits here would silently flip the session into
    // acceptEdits without the user choosing auto mode.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_manual"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /yes, manually approve edits/i }));

    // Third arg is the content slot — explicitly undefined (no flags).
    expect(submitSpy).toHaveBeenCalledWith("elic_plan_manual", "accept", undefined);
  });

  it("reveals a feedback textarea and submits decline with the typed feedback", () => {
    // The feedback must reach the server as `content.feedback` — it
    // becomes the deny `message` Claude revises the plan against.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_reject"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    // No textarea until the reject action is chosen.
    expect(screen.queryByTestId("exit-plan-mode-feedback")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /reject with feedback/i }));
    const textarea = screen.getByPlaceholderText(/what should change/i);
    fireEvent.change(textarea, { target: { value: "Use a feature flag instead." } });
    fireEvent.click(screen.getByRole("button", { name: /reject plan/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_reject", "decline", {
      feedback: "Use a feature flag instead.",
    });
  });

  it("submits a plain decline when the feedback is left empty", () => {
    // Whitespace-only feedback must not ship an empty `feedback`
    // string — the server would forward "" as the deny message.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_reject_bare"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /reject with feedback/i }));
    fireEvent.change(screen.getByPlaceholderText(/what should change/i), {
      target: { value: "   " },
    });
    fireEvent.click(screen.getByRole("button", { name: /reject plan/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_reject_bare", "decline", undefined);
  });

  it("renders plan-specific responded labels and echoes rejection feedback", () => {
    // The responded pill must say what happened to the PLAN (and in
    // which mode), and a rejection must surface the feedback so the
    // chat history shows why the plan went back for revision.
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "accept", content: { allow_all_edits: true } }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan approved · auto mode")).toBeDefined();

    rerender(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "accept" }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan approved")).toBeDefined();
    // Same as an answered question: the plan was already reviewed, so
    // the verdict label stands alone without the pending-tense ask.
    expect(screen.queryByText(/wants to call/)).toBeNull();

    rerender(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "decline", content: { feedback: "Too risky, split it up." } }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan rejected")).toBeDefined();
    expect(screen.getByTestId("plan-rejection-feedback").textContent).toContain(
      "Too risky, split it up.",
    );
  });
});

describe("ApprovalCard — file edit diff", () => {
  const editInput = {
    file_path: "/repo/config.py",
    old_string: "TIMEOUT = 30\nRETRIES = 3\n",
    new_string: "TIMEOUT = 60\nRETRIES = 3\n",
    replace_all: false,
  };
  const props = {
    elicitationId: "elic_edit",
    message: "Claude wants to call **Edit**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `Edit(${JSON.stringify(editInput)})`,
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("shows a gated edit from the event stream as a diff in place of its JSON", () => {
    const events = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          type: "response.elicitation_request",
          elicitation_id: props.elicitationId,
          params: {
            mode: "form",
            message: props.message,
            phase: props.phase,
            policy_name: props.policyName,
            content_preview: props.contentPreview,
            requestedSchema: {},
            file_edit: { tool_name: "Edit", tool_input: editInput },
          },
        },
      }),
    ]);
    const bubble = buildBubbles(new BlockStream().reduceSync([...events]), null)[0];
    if (bubble.kind !== "assistant") throw new Error("Expected an assistant bubble");
    const item = bubble.items[0];
    if (item.kind !== "elicitation") throw new Error("Expected an elicitation card");

    const { container } = render(
      <TooltipProvider>
        <ElicitationCard item={item} />
      </TooltipProvider>,
    );

    expect(screen.getByText("+1").parentElement?.textContent).toBe("/repo/config.py+1-1");
    expect(container.textContent).toContain("-TIMEOUT = 30");
    expect(container.textContent).toContain("+TIMEOUT = 60");
    expect(container.textContent).not.toContain('"old_string"');
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeInTheDocument();
  });

  it("shows a write over a file as its full content", () => {
    const content = "# Notes\n";
    const { container } = render(
      <TooltipProvider>
        <ApprovalCard
          {...props}
          message="Claude wants to call **Write**"
          contentPreview="Write({...})"
          fileEdit={{ toolName: "Write", toolInput: { file_path: "/repo/notes.md", content } }}
        />
      </TooltipProvider>,
    );

    expect(screen.getByText("/repo/notes.md (whole file written)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy file" })).toBeInTheDocument();
    expect(container.textContent).toContain("# Notes");
  });

  it("says when an edit in a batch replaces every occurrence", () => {
    // WHY: the diff renders a replace-all edit the same as a single replacement.
    const edits = [
      { old_string: "a", new_string: "b" },
      { old_string: "c", new_string: "d" },
    ];
    const note = /replaces every occurrence/i;
    const renderBatch = (batch: Record<string, unknown>[]) =>
      render(
        <TooltipProvider>
          <ApprovalCard
            {...props}
            message="Claude wants to call **MultiEdit**"
            contentPreview="MultiEdit({...})"
            fileEdit={{
              toolName: "MultiEdit",
              toolInput: { file_path: "/repo/a.py", edits: batch },
            }}
          />
        </TooltipProvider>,
      );

    renderBatch(edits);
    expect(screen.queryByText(note)).toBeNull();
    cleanup();
    renderBatch([edits[0]!, { ...edits[1]!, replace_all: true }]);
    expect(screen.getByText(note)).toBeVisible();
  });

  it("shows the full request on demand", () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} fileEdit={{ toolName: "Edit", toolInput: editInput }} />
      </TooltipProvider>,
    );

    expect(screen.queryByTestId("tool-value-view")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show request" }));
    expect(screen.getByTestId("tool-value-view")).toHaveTextContent("Replace allNo");
  });

  it("previews a long diff and expands it in full", () => {
    const oldLines = Array.from({ length: 120 }, (_, i) => `old ${i}`);
    const newLines = Array.from({ length: 120 }, (_, i) => `new ${i}`);
    const { container } = render(
      <TooltipProvider>
        <ApprovalCard
          {...props}
          fileEdit={{
            toolName: "Edit",
            toolInput: {
              file_path: "/repo/big.py",
              old_string: oldLines.join("\n"),
              new_string: newLines.join("\n"),
            },
          }}
        />
      </TooltipProvider>,
    );

    expect(container.textContent).not.toContain("+new 119");
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    expect(container.textContent).toContain("+new 119");
  });

  it.each([
    { label: "no file edit", fileEdit: null },
    { label: "an unsupported tool", fileEdit: { toolName: "NotebookEdit", toolInput: editInput } },
    {
      label: "an edit with no change",
      fileEdit: { toolName: "Edit", toolInput: { ...editInput, new_string: editInput.old_string } },
    },
  ])("keeps the JSON preview for $label", ({ fileEdit }) => {
    const { container } = render(<ApprovalCard {...props} fileEdit={fileEdit} />);

    expect(container.textContent).toContain('"old_string"');
    expect(screen.queryByRole("button", { name: "Copy diff" })).toBeNull();
  });
});

describe("ApprovalCard — resolved-elsewhere pill", () => {
  const props = {
    elicitationId: "elic_auto",
    message: "Cursor wants approval to run a shell command",
    phase: "pre_tool_use",
    policyName: "cursor_native_permission",
    contentPreview: "Bash({})",
    requestedSchema: {},
    status: "responded",
    response: { action: "auto_resolved" },
  } as const;

  it("explains the status from the info icon's accessible label", () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} />
      </TooltipProvider>,
    );

    expect(screen.getByText("Resolved elsewhere")).toBeDefined();
    const trigger = screen.getByLabelText(/answered outside this view/i);
    expect(trigger).toBeDefined();
    expect(trigger.getAttribute("aria-label")?.toLowerCase()).not.toBe("resolved elsewhere");
  });

  it("opens the explanation when the trigger takes keyboard focus", async () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} />
      </TooltipProvider>,
    );

    const trigger = screen.getByLabelText(/answered outside this view/i);
    expect(trigger.getAttribute("tabindex")).toBe("0");
    fireEvent.focus(trigger);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/answered outside this view/i);
  });
});

describe("ApprovalCard — cancel verdict", () => {
  it("renders a cancel as Cancelled, not Rejected", () => {
    // A prompt dismissed without a decision (turn aborted, prompt
    // withdrawn on another surface) is not a rejection — labelling it
    // "Rejected" implies a verdict the user never gave.
    render(
      <ApprovalCard
        elicitationId="elic_cancel"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "cancel" }}
      />,
    );

    expect(screen.getByText(/Cancelled/)).toBeDefined();
    expect(screen.queryByText(/Rejected/)).toBeNull();
  });

  it("renders an interrupting cancel as Interrupted", () => {
    render(
      <ApprovalCard
        elicitationId="elic_interrupted"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="AskUserQuestion({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "cancel", _meta: { interrupt: true } }}
      />,
    );

    expect(screen.getByText("Interrupted")).toBeDefined();
    expect(screen.queryByText("Cancelled")).toBeNull();
  });
});

describe("ApprovalCard — prompt expired", () => {
  it("says the prompt expired and how to resume instead of 'Resolved elsewhere'", () => {
    // The server's deferred clear fires when the hook stopped waiting and
    // nobody answered. "Resolved elsewhere" implied someone had, which
    // left the session looking ambiguously stuck.
    render(
      <ApprovalCard
        elicitationId="elic_expired"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "auto_resolved", reason: "unanswered" }}
      />,
    );

    expect(screen.getByText(/Prompt expired/)).toBeDefined();
    expect(screen.getByTestId("prompt-expired-hint").textContent).toContain(
      "Send a message to continue",
    );
    expect(screen.queryByText(/Resolved elsewhere/)).toBeNull();
  });

  it("keeps the neutral pill for an auto-resolve with no reason", () => {
    render(
      <TooltipProvider>
        <ApprovalCard
          elicitationId="elic_neutral"
          message="Claude wants to call **Bash**"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview="Bash({})"
          requestedSchema={{}}
          status="responded"
          response={{ action: "auto_resolved" }}
        />
      </TooltipProvider>,
    );

    expect(screen.getByText(/Resolved elsewhere/)).toBeDefined();
    expect(screen.queryByTestId("prompt-expired-hint")).toBeNull();
  });

  it("renders nothing for a timed-out prompt so the notice line stands alone", () => {
    // The deadline stop both hides the card and persists its own
    // "Timed out · turn stopped" notice; a lingering pill or a
    // "Resolved elsewhere" label would double up on that story.
    render(
      <ApprovalCard
        elicitationId="elic_timed_out"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "auto_resolved", reason: "timed_out" }}
      />,
    );

    expect(screen.queryByTestId("approval-card")).toBeNull();
  });
});

describe("ApprovalCard — mirrored source line", () => {
  const props = {
    elicitationId: "elic_child",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };
  const source = {
    sessionId: "child1",
    label: "auth-fix",
    agent: "Claude Code",
    host: "laptop",
    cwd: "/repo/worktrees/auth-fix",
  };

  it("names the child, agent, host and cwd on a mirrored card", () => {
    render(<ApprovalCard {...props} targetSessionId="child1" source={source} />);

    const line = screen.getByTestId("approval-card-source");
    expect(line.textContent).toBe(
      "From child session auth-fix· Claude Code @ laptop· /repo/worktrees/auth-fix",
    );
    // The cwd keeps its full path in a tooltip for narrow cards.
    expect(screen.getByTitle("/repo/worktrees/auth-fix").textContent).toBe(
      "/repo/worktrees/auth-fix",
    );
  });

  it("shows no source line on a top-level card even when a source rides along", () => {
    render(<ApprovalCard {...props} source={source} />);

    expect(screen.queryByTestId("approval-card-source")).toBeNull();
  });

  it("omits every unresolved provenance part", () => {
    render(
      <ApprovalCard
        {...props}
        targetSessionId="child1"
        source={{ sessionId: "child1", label: "worker" }}
      />,
    );

    expect(screen.getByTestId("approval-card-source").textContent).toBe(
      "From child session worker",
    );
  });

  it("keeps the source line on a responded mirrored card", () => {
    render(
      <ApprovalCard
        {...props}
        status="responded"
        response={{ action: "accept" }}
        targetSessionId="child1"
        source={source}
      />,
    );

    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "From child session auth-fix",
    );
  });

  const HOST_ROWS = [
    { host_id: "host1", name: "laptop", owner: "me", status: "online" as const },
    { host_id: "host2", name: "buildbox.lab.example.test", owner: "me", status: "online" as const },
  ];

  function renderWithHosts(
    client: QueryClient,
    nextSource: typeof source,
    ancestorId: string | null = null,
  ) {
    client.setQueryData(["hosts", { includeSandbox: false }], HOST_ROWS);
    return render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ApprovalCard
            {...props}
            status="responded"
            response={{ action: "accept" }}
            targetSessionId="child1"
            source={nextSource}
            requester={ancestorId ? { sessionId: "child1", ancestorSessionId: ancestorId } : null}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  it("resolves the alias through the child's snapshot hostId", () => {
    localStorage.setItem(
      "omnigent:task-board-preferences",
      JSON.stringify({ hostAliases: { host1: "lab" } }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // Production shape: the snapshot stores the host as `hostId`.
    client.setQueryData(["session", "child1"], { id: "child1", hostId: "host1" });
    renderWithHosts(client, { ...source, host: "laptop" });

    const line = screen.getByTestId("approval-card-source");
    expect(line.textContent).toContain("· Claude Code @ lab");
    // The full name rides along for assistive technology, not only a title.
    expect(within(line).getByText("(host laptop)")).toHaveClass("sr-only");
  });

  it("falls back to the first DNS label for a corroborated host with no alias", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(
      ["conversation", "root1", "child_sessions"],
      [{ id: "child1", host_id: "host2" }],
    );
    renderWithHosts(client, { ...source, host: "buildbox.lab.example.test" }, "root1");

    // Confirmed host, empty alias: the first DNS label, not the full stamp.
    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "Claude Code @ buildbox",
    );
  });

  it("keeps the stamp verbatim when the cached host disagrees with it", () => {
    localStorage.setItem(
      "omnigent:task-board-preferences",
      JSON.stringify({ hostAliases: { host1: "lab" } }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["session", "child1"], { id: "child1", hostId: "host1" });
    // The card says another machine: a stale row must not rename it.
    renderWithHosts(client, { ...source, host: "elsewhere.example.test" });

    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "Claude Code @ elsewhere.example.test",
    );
  });

  it("keeps the stamp verbatim when no host row corroborates it", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["session", "child1"], { id: "child1", hostId: "host-unlisted" });
    renderWithHosts(client, { ...source, host: "laptop" });

    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "Claude Code @ laptop",
    );
  });

  it("follows a removal of the row that supplied the host id", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(
      ["conversation", "root1", "child_sessions"],
      [{ id: "child1", host_id: "host2" }],
    );
    renderWithHosts(client, { ...source, host: "buildbox.lab.example.test" }, "root1");
    expect(screen.getByTestId("approval-card-source").textContent).toContain("buildbox");

    act(() => {
      client.setQueryData(["conversation", "root1", "child_sessions"], []);
    });
    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "Claude Code @ buildbox.lab.example.test",
    );
  });

  it("keeps a stamped host string untruncated when nothing resolves", () => {
    render(
      <ApprovalCard
        {...props}
        status="responded"
        response={{ action: "accept" }}
        targetSessionId="child1"
        source={{ ...source, host: "host_9f2c1b4d8e" }}
      />,
    );

    // No cached child row and no host row, so the id is all there is.
    expect(screen.getByTestId("approval-card-source").textContent).toContain(
      "Claude Code @ host_9f2c1b4d8e",
    );
  });
});

describe("ElicitationCard — prompts mirrored from a sub-agent", () => {
  type ElicitationItem = Extract<RenderItem, { kind: "elicitation" }>;

  function elicitationItem(overrides: Partial<ElicitationItem> = {}): ElicitationItem {
    return {
      kind: "elicitation",
      itemId: null,
      elicitationId: "elic_child",
      targetSessionId: "conv_child",
      message: "Claude wants to call **Bash**",
      phase: "pre_tool_use",
      policyName: "claude_native_permission",
      contentPreview: "Bash({})",
      requestedSchema: {},
      status: "pending",
      response: null,
      ...overrides,
    };
  }

  function childSession(overrides: Partial<ChildSessionInfo> = {}): ChildSessionInfo {
    return {
      id: "conv_child",
      title: "claude-native:review",
      task_summary: "Review the auth change",
      tool: "claude-native",
      session_name: "review",
      labels: {},
      current_task_status: "in_progress",
      busy: true,
      last_message_preview: null,
      pending_elicitations_count: 1,
      ...overrides,
    };
  }

  function renderCard(
    item: ElicitationItem,
    cache: Record<string, ChildSessionInfo[]>,
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  ) {
    for (const [parentId, children] of Object.entries(cache)) {
      queryClient.setQueryData(childSessionsQueryKey(parentId), children);
    }
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <TooltipProvider>
            <ElicitationCard item={item} />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_parent", blocks: [] });
  });

  it.each([
    { note: "Check scope first." },
    { recommend: "decline" },
    { note: "Check scope first.", recommend: "decline" },
    {},
  ])("shows the complete mirrored handoff once with triage %j", (fields) => {
    const events = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          elicitation_id: "handoff",
          advice_update: true,
          params: {
            message: "Run the check?",
            target_session_id: "conv_child",
            requestedSchema: {},
            triage: {
              state: "passed",
              mode: "note_only",
              offer_id: "offer",
              root_session_id: "conv_parent",
              ...fields,
            },
            approval_advice: {
              source: "mother",
              status: "ready",
              explanation: "Check scope first.",
              recommendation: "decline",
              c4_redacted: true,
            },
          },
        },
      }),
    ]);
    const [bubble] = buildBubbles(new BlockStream().reduceSync([...events]), null);
    const item = bubble?.kind === "assistant" ? bubble.items[0] : null;
    if (item?.kind !== "elicitation") throw new Error("Expected approval request");
    renderCard(item, { conv_parent: [childSession()] });
    expect(screen.getByText("Check scope first.")).toBeVisible();
    expect(screen.getByText("Parent recommends: reject")).toBeVisible();
    expect(screen.getByText("Based on redacted content")).toBeVisible();
  });

  it("keeps compact folding on fallback parent notes and tall cap on approval body", () => {
    const longAdvice = Array.from({ length: 6 }, (_, i) => `Advice line ${i + 1}`).join("\n");
    const longBody = Array.from({ length: 14 }, (_, i) => `Command line ${i + 1}`).join("\n");
    renderCard(
      elicitationItem({
        phase: "acp_permission",
        policyName: "acp_permission",
        message: longBody,
        triage: {
          state: "passed",
          mode: "note_only",
          rootSessionId: "conv_parent",
          offerId: "offer",
        },
        approvalAdvice: {
          source: "mother",
          status: "ready",
          explanation: longAdvice,
          recommendation: "decline",
        },
      }),
      { conv_parent: [childSession()] },
    );
    const noteScroller = screen
      .getByText(/Advice line 1/)
      .closest('[data-testid="card-body-scroller"]');
    expect(noteScroller).toHaveClass("max-h-[3.5rem]");
    const body = screen.getByTestId("approval-card-body");
    expect(within(body).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    const recommendation = screen.getByText("Parent recommends: reject");
    expect(body).not.toContainElement(recommendation);
    expect(noteScroller).not.toContainElement(recommendation);
    expect(body).not.toContainElement(screen.getByRole("button", { name: "Approve" }));
  });

  it("keeps a blind mirror free of parent, model and reviewer notes", () => {
    renderCard(
      elicitationItem({
        approvalBlind: true,
        triage: {
          state: "passed",
          mode: "note_only",
          rootSessionId: "conv_parent",
          offerId: "offer",
          note: "Parent note",
          recommend: "approve",
        },
        reviewerReason: "Reviewer note",
        approvalAdvice: { source: "model", status: "ready", explanation: "Model note" },
      }),
      { conv_parent: [childSession()] },
    );
    expect(screen.getByText(/Blind mode/)).toBeVisible();
    expect(screen.queryByText(/Parent note|Reviewer note|Model note|Parent recommends/)).toBeNull();
  });

  it("labels a parent fallback without inventing a decision", () => {
    renderCard(
      elicitationItem({
        triage: {
          state: "passed",
          mode: "note_only",
          rootSessionId: "conv_parent",
          offerId: "offer",
        },
        approvalAdvice: { source: "mother", status: "fallback", reason: "Check scope first." },
      }),
      { conv_parent: [childSession()] },
    );
    expect(screen.getByText("Check scope first.")).toBeVisible();
    expect(screen.getByText("Explanation only")).toBeVisible();
    expect(screen.getByText("Fallback from tool context")).toBeVisible();
    expect(screen.queryByText(/Parent recommends/)).toBeNull();
  });

  it("reports missing advice on a detached approval but leaves legacy prompts alone", () => {
    const view = renderCard(elicitationItem(), { conv_parent: [childSession()] });
    expect(screen.queryByText("Advice unavailable")).toBeNull();
    view.unmount();
    renderCard(elicitationItem({ asyncKind: "approval" }), { conv_parent: [childSession()] });
    expect(screen.getByText("Advice unavailable")).toBeVisible();
  });

  it("names and links the child session on pending and responded cards", () => {
    // WHY: the parent can run a different harness than the child, so a card
    // tagged "Claude Code" in a Codex chat must say which sub-agent asked.
    const cache = { conv_parent: [childSession()] };
    const { unmount } = renderCard(elicitationItem(), cache);
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by sub-agent Review the auth change");
    expect(within(requester).getByRole("link")).toHaveAttribute("href", "/c/conv_child");
    unmount();

    renderCard(
      elicitationItem({
        status: "responded",
        response: { action: "accept", content: { allow_auto_mode: true } },
      }),
      cache,
    );
    expect(screen.getByText("Approved · auto mode")).toBeDefined();
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Review the auth change",
    );
  });

  it("finds a deeper descendant in the cached tree", () => {
    renderCard(elicitationItem({ targetSessionId: "conv_grandchild" }), {
      conv_parent: [childSession()],
      conv_child: [
        childSession({ id: "conv_grandchild", task_summary: "Run the migration tests" }),
      ],
    });
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Run the migration tests",
    );
  });

  it("names a deeper descendant once its parent's list is cached after mount", () => {
    // WHY: deeper lists are only read from the cache; a card mounted before
    // the Agents rail loads them must still pick up the label.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderCard(
      elicitationItem({ targetSessionId: "conv_grandchild" }),
      { conv_parent: [childSession()] },
      queryClient,
    );
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by a sub-agent",
    );

    act(() => {
      queryClient.setQueryData(childSessionsQueryKey("conv_child"), [
        childSession({ id: "conv_grandchild", task_summary: "Run the migration tests" }),
      ]);
    });
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Run the migration tests",
    );
  });

  it("still links the sub-agent when its summary is not loaded", () => {
    renderCard(elicitationItem(), { conv_parent: [] });
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by a sub-agent");
    expect(within(requester).getByRole("link")).toHaveAttribute("href", "/c/conv_child");
  });

  it("treats an empty label as missing", () => {
    // WHY: label fields fall through with ``??``, so an empty summary would
    // otherwise render an empty, invisible link.
    renderCard(elicitationItem(), { conv_parent: [childSession({ task_summary: "" })] });
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by a sub-agent");
    expect(within(requester).getByRole("link")).toHaveTextContent("sub-agent");
  });

  it.each([
    { name: "no target", targetSessionId: null },
    { name: "the viewed session as target", targetSessionId: "conv_parent" },
  ])("omits the requester line for a prompt with $name", ({ targetSessionId }) => {
    renderCard(elicitationItem({ targetSessionId }), { conv_parent: [childSession()] });
    expect(screen.getByTestId("approval-card")).toBeDefined();
    expect(screen.queryByTestId("approval-card-requester")).toBeNull();
  });
});

describe("ApprovalCard — gating message emphasis", () => {
  const props = {
    elicitationId: "elic_emphasis",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"touch /tmp/probe"})',
    requestedSchema: {},
  } as const;

  it("shows the bridge's **tool name** bold without the markers, pending and responded", () => {
    // The hook publishes "<harness> wants to call **<tool>**"; the card must
    // not print that string verbatim, asterisks included.
    const message = "Claude wants to call **Bash**";
    const { rerender } = render(
      <ApprovalCard {...props} message={message} status="pending" response={null} />,
    );
    let card = screen.getByTestId("approval-card");
    expect(card.textContent).not.toContain("**");
    expect(within(card).getByText("Bash", { selector: "strong" })).toBeDefined();
    expect(within(card).getByText(/Claude wants to call/)).toBeDefined();

    rerender(
      <ApprovalCard
        {...props}
        message={message}
        status="responded"
        response={{ action: "decline" }}
      />,
    );
    card = screen.getByTestId("approval-card");
    expect(card.textContent).not.toContain("**");
    expect(within(card).getByText("Bash", { selector: "strong" })).toBeDefined();
  });

  it("leaves a policy prompt's raw command text verbatim", () => {
    // Policy ASK reasons embed the unescaped command the user is approving; the
    // full set of non-matching shapes lives in ElicitationMessage.test.tsx.
    const message = "Agent wants to call sys_os_shell('echo **x** y pkg/__init__.py'). Approve?";
    render(
      <ApprovalCard
        {...props}
        phase="tool_call"
        policyName="approve_shell_commands"
        message={message}
        status="pending"
        response={null}
      />,
    );
    const card = screen.getByTestId("approval-card");
    expect(within(card).getByText(message)).toBeDefined();
    expect(card.querySelector("strong, em")).toBeNull();
  });
});

describe("Kiro approval delivery", () => {
  const props = {
    elicitationId: "kiro-request",
    message: "Kiro wants approval for Running: pwd",
    phase: "pre_tool_use",
    policyName: "kiro_native_permission",
    contentPreview: "Running: pwd",
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("keeps sending distinct from delivered and retries only the current attempt", () => {
    const submit = vi.fn();
    const { rerender } = render(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "sending", attempt: "first", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
    const card = screen.getByTestId("approval-card");
    expect(card).toHaveClass("bg-card");
    expect(card).toHaveAttribute("data-slot", "alert");
    expect(card).toHaveAttribute("data-state", "sending");
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
    rerender(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "unconfirmed", attempt: "second", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText(/previous attempt may still be pending/)).toBeInTheDocument();
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-state", "unconfirmed");
    fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    expect(submit).toHaveBeenCalledExactlyOnceWith("kiro-request", "accept", undefined, {
      native_delivery_attempt: "second",
    });
    rerender(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            status="responded"
            response={{ action: "auto_resolved" }}
            nativeDelivery={{ state: "unconfirmed", attempt: "second", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Resolved in Kiro")).toBeInTheDocument();
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-state", "responded");
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
  });

  it("retries a rejection without turning it into an approval", () => {
    const submit = vi.fn();
    render(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "unconfirmed", attempt: "reject-attempt", action: "decline" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry sending rejection" }));
    expect(submit).toHaveBeenCalledExactlyOnceWith("kiro-request", "decline", undefined, {
      native_delivery_attempt: "reject-attempt",
    });
  });
});

describe("question custom selection and editing", () => {
  it.each([false, true])(
    "retains edited text and selections across navigation (multi=%s)",
    async (multiSelect) => {
      const user = userEvent.setup();
      const submit = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ conversationId: "conv_custom", submitApproval: submit });
      render(
        <ApprovalCard
          elicitationId="custom-focus"
          message="Choose"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{
            questions: [
              { question: "First", options: [{ label: "Preset" }], multiSelect },
              { question: "Second", options: [{ label: "Done" }], multiSelect: false },
            ],
          }}
        />,
      );
      expect(screen.getByRole("button", { name: "Previous question" })).toBeDisabled();
      await user.click(screen.getByLabelText("Preset"));
      const toggle = screen.getByRole(multiSelect ? "checkbox" : "radio", {
        name: "Select custom answer",
      });
      const editor = screen.getByRole("textbox", { name: "Custom answer" });
      const selectionLabel = toggle.closest("label")!;
      expect(selectionLabel).not.toContainElement(editor);
      await user.click(editor);
      expect(editor).toHaveFocus();
      expect(toggle).not.toBeChecked();
      await user.click(selectionLabel);
      expect(toggle).toBeChecked();
      expect(editor).toHaveFocus();
      if (multiSelect) {
        await user.click(selectionLabel);
        expect(toggle).not.toBeChecked();
        expect(editor).not.toHaveFocus();
        await user.click(selectionLabel);
        expect(toggle).toBeChecked();
      }
      await user.keyboard("Custom text");
      expect(editor).toHaveValue("Custom text");
      await user.click(editor);
      expect(editor).toHaveFocus();
      expect(toggle).toBeChecked();
      expect(submit).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: "Next question" }));
      expect(screen.getByLabelText("Done")).toBeChecked();
      expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
      await user.click(screen.getByLabelText("Done"));
      await user.click(screen.getByRole("button", { name: "Previous question" }));
      expect(screen.getByRole("textbox", { name: "Custom answer" })).toHaveValue("Custom text");
      expect(screen.getByTestId("ask-user-question-custom-toggle")).toBeChecked();
      expect(screen.getByLabelText("Preset").matches(":checked")).toBe(multiSelect);
      await user.click(screen.getByRole("button", { name: "Next question" }));
      await user.click(screen.getByRole("button", { name: "Submit" }));
      expect(submit).toHaveBeenCalledExactlyOnceWith("custom-focus", "accept", {
        First: multiSelect ? ["Preset", "Custom text"] : "Custom text",
        Second: "Done",
      });
    },
  );
});

describe("ApprovalCard — 26PRM-024 class, expiry, blind, and unified advice", () => {
  it("renders K1 class and expiry stamps even on blind cards and suppresses advice box when blind", () => {
    render(
      <ApprovalCard
        elicitationId="c4-blind"
        message="Read credentials"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="cat .env"
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C4", key: "secrets", hardLockedNoAuto: true }}
        approvalExpiry={{ windowLabel: "1h", timeoutAction: "deny" }}
        approvalAdvice={{ source: "blind", status: "blind" }}
        approvalBlind
      />,
    );
    expect(screen.getByTestId("approval-card-class-badge")).toHaveTextContent("C4 · Secrets");
    expect(screen.getByTestId("approval-card-expiry-badge")).toHaveTextContent(
      "Expires in 1h · Deny on expiry",
    );
    expect(screen.getByTestId("approval-card-blind-banner")).toHaveTextContent(
      "agents cannot view or advise",
    );
    expect(screen.queryByTestId("approval-card-advice")).toBeNull();
  });

  it.each([
    [{ source: "off", status: "off" }, "Advice is off for this card."],
    [undefined, "Advice unavailable"],
    [
      { source: "blind", status: "blind" },
      "Blind mode: agents cannot view or advise on this card.",
    ],
    [{ source: "model", status: "ready" }, "Advice unavailable"],
    [{ source: "model", status: "loading" }, "Generating advice…"],
    [
      { source: "model", status: "unavailable", reason: "No advice model is selected." },
      "Advice unavailable: No advice model is selected.",
    ],
  ] as const)("explains the advice state %j on a classified card", (advice, text) => {
    render(
      <ApprovalCard
        elicitationId="advice-state"
        message="Run the check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C1" }}
        approvalAdvice={advice}
      />,
    );
    expect(screen.getByText(text)).toBeVisible();
    expect(screen.queryByText(/Recommends:/)).toBeNull();
  });

  it("renders awaiting_self, fallback, and dedupes matching reviewerReason / mother triage notes", () => {
    const view = render(
      <ApprovalCard
        elicitationId="self-adv"
        message="Run pytest"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="pytest tests/unit"
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C1", key: "routine" }}
        approvalAdvice={{ source: "self", status: "awaiting_self" }}
      />,
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent("Session explanation");
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
      "Waiting for the session's explanation",
    );

    view.rerender(
      <ApprovalCard
        elicitationId="self-adv"
        message="Read env"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="cat .env.example"
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C4", key: "secrets" }}
        approvalAdvice={{
          source: "self",
          status: "fallback",
          explanation: "Request reason: check template keys",
          c4Redacted: true,
        }}
      />,
    );
    const box = screen.getByTestId("approval-card-advice");
    expect(box).toHaveTextContent("Fallback from tool context");
    expect(box).toHaveTextContent("Explanation only");
    expect(box).toHaveTextContent("Based on redacted content");
    expect(box).toHaveTextContent("Request reason: check template keys");

    // Dedupes matching model reviewerReason
    view.rerender(
      <ApprovalCard
        elicitationId="self-adv"
        message="Push branch"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="git push"
        requestedSchema={{}}
        status="pending"
        response={null}
        reviewerReason="Pushes local commits to remote."
        approvalAdvice={{
          source: "model",
          status: "ready",
          recommendation: "decline",
          explanation: "Pushes local commits to remote.",
        }}
      />,
    );
    expect(screen.getAllByText("Pushes local commits to remote.")).toHaveLength(1);
    expect(screen.queryByTestId("approval-card-reviewer-reason")).toBeNull();
  });

  it("parses SSE advice_update and merges updated advice into pending store card without duplication", () => {
    const [initialEvt, updateEvt] = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          elicitation_id: "el_live_1",
          params: {
            message: "Run unit tests",
            phase: "pre_tool_use",
            policy_name: "claude_native_permission",
            content_preview: "pytest",
            requestedSchema: {},
            approval_class: { code: "C1", key: "routine" },
            approval_advice: { source: "self", status: "awaiting_self" },
          },
        },
      }),
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          elicitation_id: "el_live_1",
          advice_update: true,
          params: {
            message: "Run unit tests",
            phase: "pre_tool_use",
            policy_name: "claude_native_permission",
            content_preview: "pytest",
            requestedSchema: {},
            approval_class: { code: "C1", key: "routine" },
            approval_advice: {
              source: "self",
              status: "ready",
              recommendation: "approve",
              explanation: "Need to verify unit tests before finishing.",
            },
          },
        },
      }),
    ]);
    expect(initialEvt?.type).toBe("elicitation_request");
    expect(updateEvt?.type).toBe("elicitation_request");
    if (updateEvt?.type === "elicitation_request") {
      expect(updateEvt.adviceUpdate).toBe(true);
      expect(updateEvt.approvalAdvice?.status).toBe("ready");
      expect(updateEvt.approvalAdvice?.explanation).toBe(
        "Need to verify unit tests before finishing.",
      );
    }
  });

  it("distinguishes short, folded complete long commands, incomplete previews, and missing details", () => {
    const shortCmd = "echo '准备启动另一个程序'\necho ok";
    const { rerender } = render(
      <ApprovalCard
        elicitationId="el_short"
        message="Run shell"
        phase="permission_tier"
        policyName="permission_tier_once"
        toolName="sys_os_shell"
        cwd="/opt/work/project"
        contentPreview={JSON.stringify({ command: shortCmd })}
        commandReview={{
          command: shortCmd,
          status: "complete",
          fields: [],
          sandboxDisabled: false,
          requestTruncated: false,
        }}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByTestId("approval-card-command")).toHaveTextContent("echo ok");
    expect(screen.queryByTestId("approval-card-command-toggle")).toBeNull();
    expect(screen.queryByTestId("approval-card-command-incomplete")).toBeNull();
    expect(screen.getByTestId("approval-card-cwd")).toHaveTextContent("/opt/work/project");

    for (const size of [1200, 4400, 16600]) {
      const longCmd = `echo '准备启动另一个程序'\n${"a".repeat(size)}\necho TAIL_${size}`;
      rerender(
        <ApprovalCard
          elicitationId={`el_long_${size}`}
          message="Run long shell"
          phase="permission_tier"
          policyName="permission_tier_once"
          toolName="sys_os_shell"
          contentPreview={JSON.stringify({ command: longCmd }).slice(0, 1024)}
          commandReview={{
            command: longCmd,
            status: "complete",
            fields: [],
            sandboxDisabled: false,
            requestTruncated: false,
          }}
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      expect(screen.getByTestId("approval-card-command-folded")).toBeVisible();
      expect(screen.queryByTestId("approval-card-command-incomplete")).toBeNull();
      expect(screen.getByTestId("approval-card-command").textContent).not.toContain(`TAIL_${size}`);

      fireEvent.click(screen.getByTestId("approval-card-command-toggle"));
      expect(screen.getByTestId("approval-card-command-expanded")).toBeVisible();
      expect(screen.getByTestId("approval-card-command").textContent).toContain(`TAIL_${size}`);

      fireEvent.click(screen.getByTestId("approval-card-command-toggle"));
      expect(screen.getByTestId("approval-card-command-folded")).toBeVisible();
    }

    rerender(
      <ApprovalCard
        elicitationId="el_incomplete"
        message="Run cut shell"
        phase="permission_tier"
        policyName="permission_tier_once"
        toolName="sys_os_shell"
        contentPreview='{"command":"echo 准备启动另一个程序'
        commandReview={{
          command: "echo 准备启动另一个程序",
          status: "incomplete",
          fields: [],
          sandboxDisabled: false,
          requestTruncated: true,
          rawPreview: '{"command":"echo 准备启动另一个程序',
        }}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByTestId("approval-card-command-incomplete")).toBeVisible();
    expect(screen.queryByTestId("approval-card-command-toggle")).toBeNull();
    expect(screen.getByTestId("approval-card-request-text")).toBeVisible();

    rerender(
      <ApprovalCard
        elicitationId="el_missing"
        message="Run missing shell"
        phase="permission_tier"
        policyName="permission_tier_once"
        toolName="sys_os_shell"
        contentPreview=""
        commandReview={{
          command: "",
          status: "missing",
          fields: [],
          sandboxDisabled: false,
          requestTruncated: false,
        }}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByTestId("approval-card-command-missing")).toBeVisible();
    expect(screen.queryByTestId("approval-card-command-toggle")).toBeNull();
  });

  it("folds long Codex commands and warns on truncated non-shell previews", () => {
    const longCodex = Array.from({ length: 12 }, (_, idx) => `echo step_${idx}`).join("\n");
    const { rerender } = render(
      <ApprovalCard
        elicitationId="el_codex_long"
        message="Codex command"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: longCodex,
          cwd: "/opt/work/project",
          reason: "Run multi-step script",
          execPolicyAmendment: null,
        }}
      />,
    );
    expect(screen.getByTestId("approval-card-command-folded")).toBeVisible();
    fireEvent.click(screen.getByTestId("approval-card-command-toggle"));
    expect(screen.getByTestId("approval-card-command").textContent).toContain("echo step_11");

    rerender(
      <ApprovalCard
        elicitationId="el_non_shell_cut"
        message="Claude wants to call **Write**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        toolName="Write"
        contentPreview='Write({"file_path":"/opt/work/a.txt","content":"cut'
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByTestId("approval-card-preview-incomplete")).toBeVisible();
  });
});

describe("ApprovalCard — unified 10-line scroll body and hidden/short states", () => {
  const longSyntheticScript = Array.from(
    { length: 24 },
    (_, i) => `step_${String(i + 1).padStart(2, "0")}=$(printf 'artifact-%02d' ${i + 1})`,
  ).join("\n");

  it("caps long pending AG ACP C4 blind requests at 10lh, preserves blind notice and options outside scroll, and closes expand dialog without declining", () => {
    const onSubmit = vi.fn();
    render(
      <ApprovalCard
        inChat
        elicitationId="acp-c4-blind"
        message={`AG ACP wants to use **ssh deploy@build-host.example.internal 'bash -s' <<'DEPLOY_EOF'\n${longSyntheticScript}\nDEPLOY_EOF`}
        phase="acp_permission"
        policyName="acp_permission"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            answer: {
              type: "string",
              enum: ["Allow once", "Allow always", "Reject once"],
            },
          },
        }}
        status="pending"
        response={null}
        approvalClass={{ code: "C4", key: "secrets", hardLockedNoAuto: true }}
        approvalExpiry={{ windowLabel: "1h", timeoutAction: "deny" }}
        approvalAdvice={{ source: "blind", status: "blind" }}
        approvalBlind
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByTestId("approval-card-class-badge")).toHaveTextContent("C4 · Secrets");
    expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
    expect(screen.queryByTestId("approval-card-advice")).toBeNull();

    const body = screen.getByTestId("approval-card-body");
    expect(body).toHaveAttribute("data-card-body-capped", "true");
    const scroller = within(body).getByTestId("card-body-scroller");
    expect(scroller).toHaveClass("max-h-[10lh]");

    const options = screen.getByTestId("approval-card-options");
    expect(body.contains(options)).toBe(false);
    expect(within(options).getByRole("button", { name: "Allow once" })).toBeVisible();
    expect(within(options).getByRole("button", { name: "Reject once" })).toBeVisible();

    fireEvent.click(within(body).getByTestId("card-body-expand"));
    const dialog = screen.getByTestId("card-body-dialog");
    expect(dialog).toBeVisible();
    expect(dialog).toHaveAttribute("data-escape-owner", "");
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByTestId("card-body-dialog")).toBeNull();
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.click(within(options).getByRole("button", { name: "Allow once" }));
    expect(onSubmit).toHaveBeenCalledWith("acp-c4-blind", "accept", { answer: "Allow once" });
  });

  it("keeps C4-redacted badge and recommendation outside scroll on AG ACP redacted advice cards", () => {
    render(
      <ApprovalCard
        elicitationId="acp-c4-redacted"
        message={`AG ACP wants to use **bash -c '\n${longSyntheticScript}\n'`}
        phase="acp_permission"
        policyName="acp_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C4", key: "secrets", hardLockedNoAuto: true }}
        approvalAdvice={{
          source: "model",
          status: "ready",
          recommendation: "decline",
          explanation: "Synthetic redacted advice rationale.",
          c4Redacted: true,
        }}
      />,
    );

    const body = screen.getByTestId("approval-card-body");
    expect(within(body).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    const advice = screen.getByTestId("approval-card-advice");
    expect(body.contains(advice)).toBe(false);
    expect(advice).toHaveTextContent("Based on redacted content");
    expect(advice).toHaveTextContent("Recommends: Reject");
  });

  it("uses 10lh scroll for forwarded+mirrored, Claude remember, AG native, and Codex command approvals while compact-capping notes", () => {
    const longNote = Array.from({ length: 8 }, (_, i) => `Parent note line ${i + 1}`).join("\n");
    const longCommand = Array.from({ length: 18 }, (_, i) => `echo check-${i + 1}`).join("\n");

    const { rerender } = render(
      <ApprovalCard
        elicitationId="fwd-mirrored"
        message={`Claude wants to use **Bash**\n${longSyntheticScript}`}
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        triage={{
          offerId: "offer-1",
          rootSessionId: "parent-1",
          mode: "answer",
          state: "passed",
          note: longNote,
          recommend: "approve",
        }}
        targetSessionId="child-worker-1"
        source={{
          sessionId: "child-worker-1",
          label: "child-worker-1",
          agent: "claude",
          cwd: "/opt/work/omnigent/fork/example",
        }}
        rememberScope={{ tool: "mcp__example_long_tool_name_for_verification" }}
      />,
    );

    const body = screen.getByTestId("approval-card-body");
    expect(body).toHaveAttribute("data-card-body-capped", "true");
    expect(within(body).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    expect(body.contains(screen.getByTestId("approval-card-source"))).toBe(false);
    expect(body.contains(screen.getByText("Parent recommends: approve"))).toBe(false);
    expect(body.contains(screen.getByTestId("approval-card-remember"))).toBe(false);
    const scrollers = screen.getAllByTestId("card-body-scroller");
    expect(scrollers.some((el) => el.className.includes("max-h-[3.5rem]"))).toBe(true);

    rerender(
      <ApprovalCard
        elicitationId="agy-native-long"
        message={`Antigravity wants to run command\n${longSyntheticScript}`}
        phase="agy_permission"
        policyName="agy_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        agyPermission={{
          actionDescription: "Run synthetic build verification script.",
          alwaysAllowPattern: "bash /opt/work/omnigent/fork/example/scripts/verify-all.sh",
        }}
      />,
    );
    const agyBody = screen.getByTestId("approval-card-body");
    expect(within(agyBody).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    expect(agyBody.contains(screen.getByTestId("approval-card-agy-always-allow"))).toBe(false);

    rerender(
      <ApprovalCard
        elicitationId="codex-cmd-long"
        message="Codex command"
        phase="codex_command_approval"
        policyName="codex_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: longCommand,
          cwd: "/opt/work/omnigent/fork/example",
          reason: "Run synthetic verification command",
          execPolicyAmendment: null,
        }}
      />,
    );
    const codexBody = screen.getByTestId("approval-card-body");
    expect(within(codexBody).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    expect(codexBody.contains(screen.getByTestId("codex-command-actions"))).toBe(false);
  });

  it("leaves short requests uncapped, hides body cleanly when empty or offered, and compact-caps responded cards", () => {
    const { rerender } = render(
      <ApprovalCard
        elicitationId="short-1"
        message="Approve quick read?"
        phase="pre_tool_use"
        policyName="permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    const shortBody = screen.getByTestId("approval-card-body");
    expect(shortBody).toHaveAttribute("data-card-body-capped", "false");
    expect(within(shortBody).queryByTestId("card-body-expand")).toBeNull();

    // Empty body omits scroll wrapper while preserving decision controls.
    rerender(
      <ApprovalCard
        elicitationId="empty-1"
        message="   "
        phase="pre_tool_use"
        policyName="permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByTestId("approval-card-body")).toBeNull();
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();

    // Offered card hides details until toggled open.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    rerender(
      <QueryClientProvider client={queryClient}>
        <ApprovalCard
          elicitationId="offered-1"
          message={longSyntheticScript}
          phase="acp_permission"
          policyName="acp_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          triage={{
            offerId: "offer-2",
            rootSessionId: "parent-1",
            mode: "answer",
            state: "offered",
          }}
        />
      </QueryClientProvider>,
    );
    const details = screen.getByTestId("approval-offer");
    expect(details).not.toHaveAttribute("open");
    details.setAttribute("open", "");
    expect(within(details).getByTestId("approval-card-body")).toHaveAttribute(
      "data-card-body-capped",
      "true",
    );

    // Responded card compact-caps long message and answerer reason.
    rerender(
      <ApprovalCard
        elicitationId="resp-1"
        message={longSyntheticScript}
        phase="pre_tool_use"
        policyName="permission"
        contentPreview=""
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          answeredBy: {
            sessionId: "parent-1",
            title: "Parent review",
            reason: Array.from({ length: 8 }, (_, i) => `Reason line ${i + 1}`).join("\n"),
          },
        }}
      />,
    );
    const scrollers = screen.getAllByTestId("card-body-scroller");
    expect(scrollers.length).toBeGreaterThanOrEqual(2);
    expect(scrollers.every((el) => el.className.includes("max-h-[3.5rem]"))).toBe(true);
  });

  it("compact-caps long responded answers with secret redaction on copy, long plan feedback, and tall ExitPlanModeReview", async () => {
    const clipboardMod = await import("@/lib/clipboard");
    const copySpy = vi.spyOn(clipboardMod, "copyText").mockResolvedValue(undefined);
    const longFeedback = Array.from({ length: 8 }, (_, i) => `Feedback line ${i + 1}`).join("\n");
    const longAnswer = Array.from({ length: 8 }, (_, i) => `Answer line ${i + 1}`).join("\n");
    const longPlan = Array.from({ length: 16 }, (_, i) => `- Plan step ${i + 1}`).join("\n");

    try {
      const { rerender } = render(
        <ApprovalCard
          elicitationId="resp-answers"
          message="Claude has questions"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          askUserQuestion={{
            questions: [
              { question: "API key?", isSecret: true, options: [] },
              { question: "Notes?", options: [] },
            ],
          }}
          status="responded"
          response={{
            action: "accept",
            content: { "API key?": "synthetic-secret-value", "Notes?": longAnswer },
            _meta: { answerFallback: true },
          }}
        />,
      );

      const fallback = screen.getByTestId("answered-card-fallback");
      const fallbackScroller = fallback.closest('[data-testid="card-body-scroller"]');
      expect(fallbackScroller).toHaveClass("max-h-[3.5rem]");
      fireEvent.click(screen.getByTestId("card-body-expand"));
      await act(async () => {
        fireEvent.click(screen.getByTestId("card-body-dialog-copy"));
      });
      expect(copySpy).toHaveBeenCalledTimes(1);
      const copied = copySpy.mock.calls[0]![0];
      expect(copied).toContain("[redacted]");
      expect(copied).not.toContain("synthetic-secret-value");
      expect(copied).toContain("Answer line 8");
      fireEvent.click(screen.getByTestId("card-body-dialog-close"));

      rerender(
        <ApprovalCard
          elicitationId="resp-plan"
          message="ExitPlanMode"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          exitPlanMode={{ plan: longPlan }}
          status="responded"
          response={{ action: "decline", content: { feedback: longFeedback } }}
        />,
      );
      const feedbackEl = screen.getByTestId("plan-rejection-feedback");
      expect(feedbackEl.closest('[data-testid="card-body-scroller"]')).toHaveClass(
        "max-h-[3.5rem]",
      );

      rerender(
        <ApprovalCard
          elicitationId="pending-plan"
          message="ExitPlanMode"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          exitPlanMode={{ plan: longPlan }}
          status="pending"
          response={null}
        />,
      );
      const planReview = screen.getByTestId("exit-plan-mode-review");
      const planScroller = within(planReview).getByTestId("card-body-scroller");
      expect(planScroller).toHaveClass("max-h-[10lh]");
      expect(within(planReview).getByTestId("card-body-expand")).toBeVisible();
      expect(
        planScroller.contains(within(planReview).getByRole("button", { name: /Yes, manually/i })),
      ).toBe(false);
    } finally {
      copySpy.mockRestore();
    }
  });

  it("transitions stale note_only mother waiting advice to can-recommend on expiry in EN and zh-CN", () => {
    vi.useFakeTimers();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["session", "parent"], { title: "" });
    const now = Date.now();
    const makeCard = () => (
      <QueryClientProvider client={client}>
        <ApprovalCard
          elicitationId="note-only-expiry"
          message="Check deployment log?"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          triage={{
            offerId: "offer-note",
            rootSessionId: "parent",
            mode: "note_only",
            state: "unanswered",
          }}
          approvalAdvice={{ source: "mother", status: "loading" }}
          approvalExpiry={{ expiresAt: (now + 1000) / 1000, timeoutAction: "deny" }}
        />
      </QueryClientProvider>
    );
    try {
      const view = render(makeCard());
      expect(screen.getAllByText("Waiting for parent session advice")).toHaveLength(1);
      act(() => vi.advanceTimersByTime(999));
      expect(screen.getAllByText("Waiting for parent session advice")).toHaveLength(1);
      act(() => vi.advanceTimersByTime(1));
      expect(screen.queryByText("Waiting for parent session advice")).toBeNull();
      expect(screen.getByText("The parent session can recommend a decision.")).toBeVisible();

      language.value = "zh-CN";
      view.rerender(makeCard());
      expect(screen.queryByText("等待母会话建议")).toBeNull();
      expect(screen.getByText("母会话可以提供审批建议。")).toBeVisible();
    } finally {
      cleanup();
      client.clear();
      vi.useRealTimers();
    }
  });

  it("renders all expiry actions, fallback timeout minutes, and missing-advice states in EN and zh-CN", () => {
    const cases: {
      action: "deny" | "keep_waiting" | "approve";
      en: string;
      zh: string;
    }[] = [
      { action: "deny", en: "Expires in 45m · Deny on expiry", zh: "45m后过期 · 超时拒绝" },
      {
        action: "keep_waiting",
        en: "Expires in 45m · Keep waiting",
        zh: "45m后过期 · 保持等待",
      },
      { action: "approve", en: "Expires in 45m · Approve on expiry", zh: "45m后过期 · 超时通过" },
    ];
    const view = render(
      <ApprovalCard
        elicitationId="expiry-i18n"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    for (const item of cases) {
      language.value = "en";
      view.rerender(
        <ApprovalCard
          elicitationId="expiry-i18n"
          message="Run check?"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          approvalClass={{ code: "C2", key: "destructive" }}
          approvalExpiry={{ timeoutS: 2700, timeoutAction: item.action }}
          approvalAdvice={{ source: "off", status: "off" }}
        />,
      );
      expect(screen.getByTestId("approval-card-expiry-badge")).toHaveTextContent(item.en);
      expect(screen.getByText("Advice is off for this card.")).toBeVisible();

      language.value = "zh-CN";
      view.rerender(
        <ApprovalCard
          elicitationId="expiry-i18n"
          message="Run check?"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          approvalClass={{ code: "C2", key: "destructive" }}
          approvalExpiry={{ timeoutS: 2700, timeoutAction: item.action }}
          approvalAdvice={{ source: "off", status: "off" }}
        />,
      );
      expect(screen.getByTestId("approval-card-expiry-badge")).toHaveTextContent(item.zh);
      expect(screen.getByText("此卡片已关闭建议。")).toBeVisible();
    }

    // Empty ready advice, unavailable (with/without reason), awaiting_self, fallback explanation-only, c4Redacted, and blind suppression in zh-CN.
    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalClass={{ code: "C4", key: "secrets" }}
        approvalAdvice={{ source: "self", status: "ready" }}
      />,
    );
    expect(screen.getByText("暂无建议")).toBeVisible();

    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAdvice={{ source: "model", status: "unavailable", reason: "provider offline" }}
      />,
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
      "暂无建议: provider offline",
    );

    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAdvice={{ source: "self", status: "unavailable" }}
      />,
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent("暂无建议");

    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAdvice={{ source: "self", status: "awaiting_self" }}
      />,
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent("等待当前会话说明原因…");

    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Run check?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAdvice={{
          source: "self",
          status: "fallback",
          explanation: "仅作参考说明",
          c4Redacted: true,
        }}
      />,
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
      "仅有说明，未建议通过或拒绝",
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
      "由工具调用上下文回退生成",
    );
    expect(screen.getByTestId("approval-card-advice")).toHaveTextContent("基于脱敏内容");

    view.rerender(
      <ApprovalCard
        elicitationId="advice-zh"
        message="Read credential?"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalBlind
        reviewerReason="Should stay hidden"
        approvalAdvice={{ source: "model", status: "ready", explanation: "Hidden advice" }}
        triage={{
          offerId: "offer-hidden",
          rootSessionId: "parent",
          mode: "answer",
          state: "passed",
          note: "Hidden parent note",
          recommend: "approve",
        }}
      />,
    );
    expect(screen.getByTestId("approval-card-blind-banner")).toHaveTextContent(
      "盲审保护：Agent 不可查看且不可建议此卡片。",
    );
    expect(screen.queryByTestId("approval-card-advice")).toBeNull();
    expect(screen.queryByTestId("approval-card-reviewer-reason")).toBeNull();
    expect(screen.queryByText("Hidden parent note")).toBeNull();
    expect(screen.queryByText("Should stay hidden")).toBeNull();
    expect(screen.queryByText("Hidden advice")).toBeNull();

    // Blind mode must also suppress offered and unanswered parent-triage chrome.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["session", "parent-blind"], { title: "Secret Parent" });
    view.rerender(
      <QueryClientProvider client={queryClient}>
        <ApprovalCard
          elicitationId="blind-offered"
          message="Read credential?"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          approvalBlind
          triage={{
            offerId: "offer-blind",
            rootSessionId: "parent-blind",
            mode: "answer",
            state: "offered",
          }}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("approval-offer")).toBeNull();
    expect(screen.queryByText("Secret Parent")).toBeNull();
    expect(screen.queryByText(/正在处理此审批|is handling this/)).toBeNull();
    expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Reject" })).toBeVisible();

    view.rerender(
      <QueryClientProvider client={queryClient}>
        <ApprovalCard
          elicitationId="blind-unanswered"
          message="Read credential?"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          approvalBlind
          approvalAdvice={{ source: "mother", status: "loading" }}
          triage={{
            offerId: "offer-blind-note",
            rootSessionId: "parent-blind",
            mode: "note_only",
            state: "unanswered",
          }}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByText("等待母会话建议")).toBeNull();
    expect(screen.queryByText("母会话可以提供审批建议。")).toBeNull();
    expect(screen.queryByText("只有你可以处理此审批")).toBeNull();
    expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
    queryClient.clear();
  });

  it("keeps compact container stamps, mobile action classes, schema form inputs, and plan feedback outside the scrollable body", () => {
    const onSubmit = vi.fn();
    const { rerender } = render(
      <ApprovalCard
        elicitationId="compact-schema"
        message={`Fill details before continuing.\n${longSyntheticScript}`}
        phase="mcp_elicitation"
        policyName="mcp_policy"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            branch: { type: "string", title: "Target branch" },
          },
          required: ["branch"],
        }}
        status="pending"
        response={null}
        approvalClass={{ code: "C3", key: "external" }}
        approvalExpiry={{ windowLabel: "60 min", timeoutAction: "deny" }}
        onSubmit={onSubmit}
      />,
    );

    const stamps = screen.getByTestId("approval-card-policy-stamps");
    expect(stamps).toHaveClass("@container", "flex", "flex-wrap", "items-center", "gap-1.5");
    expect(screen.getByTestId("approval-card-expiry-badge")).toHaveClass(
      "order-last",
      "@lg:order-none",
    );

    const body = screen.getByTestId("approval-card-body");
    expect(within(body).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
    const schemaForm = screen.getByTestId("elicitation-schema-form");
    expect(body.contains(schemaForm)).toBe(false);
    const branchInput = screen.getByLabelText(/Target branch/);
    act(() => branchInput.focus());
    expect(document.activeElement).toBe(branchInput);
    fireEvent.keyDown(branchInput, { key: "Escape", code: "Escape" });
    expect(onSubmit).not.toHaveBeenCalled();

    rerender(
      <ApprovalCard
        elicitationId="compact-binary"
        message={`Approve long command?\n${longSyntheticScript}`}
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        onSubmit={onSubmit}
      />,
    );
    const approveBtn = screen.getByRole("button", { name: "Approve" });
    const rejectBtn = screen.getByRole("button", { name: "Reject" });
    expect(approveBtn).toHaveClass(
      "mobile-app:min-h-11",
      "mobile-app:min-w-11",
      "mobile-app:w-full",
    );
    expect(rejectBtn).toHaveClass(
      "mobile-app:min-h-11",
      "mobile-app:min-w-11",
      "mobile-app:w-full",
    );
    expect(approveBtn.parentElement).toHaveClass("mobile-app:flex-col", "mobile-app:items-stretch");
    expect(screen.getByTestId("approval-card-body").contains(approveBtn)).toBe(false);

    rerender(
      <ApprovalCard
        elicitationId="compact-plan-feedback"
        message="ExitPlanMode"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        exitPlanMode={{
          plan: Array.from({ length: 16 }, (_, i) => `- Plan item ${i + 1}`).join("\n"),
        }}
        status="pending"
        response={null}
        onSubmit={onSubmit}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Reject with feedback" }));
    const feedback = screen.getByTestId("exit-plan-mode-feedback");
    const planScroller = within(screen.getByTestId("exit-plan-mode-review")).getByTestId(
      "card-body-scroller",
    );
    expect(planScroller.contains(feedback)).toBe(false);
    expect(within(feedback).getByRole("textbox")).toBeVisible();
  });

  it("shows ordinary questions in full by default and keeps permission approvals capped at 10lh", () => {
    const onSubmit = vi.fn();
    const sixteenLines = Array.from({ length: 16 }, (_, i) => `Header line ${i + 1}`).join("\n");
    const twentyFourLines = Array.from({ length: 24 }, (_, i) => `Header line ${i + 1}`).join("\n");
    const discussionsInfo = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, discussions: true },
    };

    const { rerender } = render(
      <CapabilitiesProvider info={discussionsInfo}>
        <ApprovalCard
          elicitationId="ordinary-ask-16"
          message="Choose one"
          phase="async_question"
          policyName="claude_async_question"
          contentPreview=""
          requestedSchema={{}}
          askUserQuestion={{
            context: sixteenLines,
            questions: [
              {
                id: "q1",
                header: "Choice",
                question: "Pick one?",
                options: [{ label: "Yes", description: "Short." }],
              },
            ],
          }}
          status="pending"
          response={null}
          onSubmit={onSubmit}
        />
      </CapabilitiesProvider>,
    );
    const askCtx16 = within(screen.getByTestId("ask-user-question-context"));
    expect(askCtx16.getByTestId("card-body-scroller")).not.toHaveClass("max-h-[18lh]");
    expect(
      askCtx16.getByTestId("card-body-scroller").closest("[data-card-body-capped]"),
    ).toHaveAttribute("data-card-body-capped", "false");
    expect(
      askCtx16
        .getByTestId("card-body-scroller")
        .contains(screen.getByTestId("ask-user-question-submit")),
    ).toBe(false);

    rerender(
      <CapabilitiesProvider info={discussionsInfo}>
        <ApprovalCard
          elicitationId="ordinary-ask-24"
          message="Choose one"
          phase="async_question"
          policyName="claude_async_question"
          contentPreview=""
          requestedSchema={{}}
          askUserQuestion={{
            context: twentyFourLines,
            questions: [
              {
                id: "q2",
                header: "Choice",
                question: "Pick one?",
                options: [{ label: "Yes", description: "Short." }],
              },
            ],
          }}
          status="pending"
          response={null}
          onSubmit={onSubmit}
        />
      </CapabilitiesProvider>,
    );
    const askCtx24 = within(screen.getByTestId("ask-user-question-context"));
    expect(askCtx24.getByTestId("card-body-scroller")).not.toHaveClass("max-h-[18lh]");
    expect(
      askCtx24.getByTestId("card-body-scroller").closest("[data-card-body-capped]"),
    ).toHaveAttribute("data-card-body-capped", "false");

    for (const ordinaryCase of [
      {
        id: "ordinary-multichoice",
        phase: "ask_user_question",
        policyName: "claude_native_ask_user_question",
        requestedSchema: {
          type: "object",
          properties: { answer: { type: "string", enum: ["Alpha", "Beta"] } },
        },
        controlTestId: "approval-card-options",
      },
      {
        id: "ordinary-schema",
        phase: "mcp_elicitation",
        policyName: "mcp_elicitation",
        requestedSchema: {
          type: "object",
          properties: { branch: { type: "string", title: "Target branch" } },
          required: ["branch"],
        },
        controlTestId: "elicitation-schema-form",
      },
      {
        id: "ordinary-discussion",
        phase: "discussion_ask",
        policyName: "discussion_ask",
        requestedSchema: {
          type: "object",
          properties: {
            choice: {
              type: "string",
              enum: ["extend_minutes", "wrap_up"],
              enumNames: ["+5 minutes", "Wrap up"],
            },
          },
          required: ["choice"],
        },
        controlTestId: null,
      },
    ]) {
      rerender(
        <CapabilitiesProvider info={discussionsInfo}>
          <ApprovalCard
            elicitationId={`${ordinaryCase.id}-16`}
            message={sixteenLines}
            phase={ordinaryCase.phase}
            policyName={ordinaryCase.policyName}
            contentPreview=""
            requestedSchema={ordinaryCase.requestedSchema}
            status="pending"
            response={null}
            onSubmit={onSubmit}
          />
        </CapabilitiesProvider>,
      );
      const body16 = screen.getByTestId("approval-card-body");
      expect(body16).toHaveAttribute("data-card-body-capped", "false");
      expect(within(body16).queryByTestId("card-body-expand")).toBeNull();
      if (ordinaryCase.controlTestId) {
        expect(body16.contains(screen.getByTestId(ordinaryCase.controlTestId))).toBe(false);
      } else {
        expect(body16.contains(screen.getByRole("button", { name: "+5 minutes" }))).toBe(false);
      }

      rerender(
        <CapabilitiesProvider info={discussionsInfo}>
          <ApprovalCard
            elicitationId={`${ordinaryCase.id}-24`}
            message={twentyFourLines}
            phase={ordinaryCase.phase}
            policyName={ordinaryCase.policyName}
            contentPreview=""
            requestedSchema={ordinaryCase.requestedSchema}
            status="pending"
            response={null}
            onSubmit={onSubmit}
          />
        </CapabilitiesProvider>,
      );
      const body24 = screen.getByTestId("approval-card-body");
      expect(body24).toHaveAttribute("data-card-body-capped", "false");
      expect(within(body24).getByTestId("card-body-scroller")).not.toHaveClass("max-h-[18lh]");
      fireEvent.click(within(body24).getByTestId("card-body-expand"));
      expect(screen.getByRole("heading", { name: "Question context" })).toBeVisible();
      fireEvent.click(screen.getByTestId("card-body-dialog-close"));
    }

    const permCases: (Pick<
      ComponentProps<typeof ApprovalCard>,
      | "phase"
      | "policyName"
      | "approvalClass"
      | "approvalBlind"
      | "codexCommand"
      | "requestedSchema"
    > & { id: string; buttonName: string })[] = [
      {
        id: "perm-acp-multichoice",
        phase: "acp_permission",
        policyName: "acp_permission",
        requestedSchema: {
          type: "object",
          properties: { answer: { type: "string", enum: ["Allow once", "Reject once"] } },
        },
        buttonName: "Allow once",
      },
      {
        id: "perm-acp-blind",
        phase: "acp_permission",
        policyName: "acp_permission",
        approvalClass: { code: "C4", key: "secrets", hardLockedNoAuto: true },
        approvalBlind: true,
        requestedSchema: {},
        buttonName: "Approve",
      },
      {
        id: "perm-pre-tool",
        phase: "pre_tool_use",
        policyName: "claude_native_permission",
        requestedSchema: {},
        buttonName: "Approve",
      },
      {
        id: "perm-codex-cmd",
        phase: "codex_command_approval",
        policyName: "codex_native_command_approval",
        codexCommand: {
          command: twentyFourLines,
          reason: "Run check",
          cwd: null,
          execPolicyAmendment: null,
        },
        requestedSchema: {},
        buttonName: "Approve",
      },
    ];
    for (const permCase of permCases) {
      rerender(
        <CapabilitiesProvider info={discussionsInfo}>
          <ApprovalCard
            elicitationId={permCase.id}
            message={sixteenLines}
            phase={permCase.phase}
            policyName={permCase.policyName}
            approvalClass={permCase.approvalClass}
            approvalBlind={permCase.approvalBlind}
            codexCommand={permCase.codexCommand}
            contentPreview=""
            requestedSchema={permCase.requestedSchema}
            status="pending"
            response={null}
            onSubmit={onSubmit}
          />
        </CapabilitiesProvider>,
      );
      const body = screen.getByTestId("approval-card-body");
      expect(body).toHaveAttribute("data-card-body-capped", "true");
      expect(within(body).getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");
      expect(body.contains(screen.getByRole("button", { name: permCase.buttonName }))).toBe(false);
      fireEvent.click(within(body).getByTestId("card-body-expand"));
      expect(screen.getByRole("heading", { name: "Approval request" })).toBeVisible();
      fireEvent.click(screen.getByTestId("card-body-dialog-close"));
    }
  });
});
