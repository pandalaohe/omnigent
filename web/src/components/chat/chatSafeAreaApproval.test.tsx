import type { ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type * as StickToBottomModule from "use-stick-to-bottom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApprovalCard, ElicitationCard } from "@/components/blocks/ApprovalCard";
import { TooltipProvider } from "@/components/ui/tooltip";
import * as automationInboxHook from "@/hooks/useAutomationInbox";
import * as commentInboxHook from "@/hooks/useCommentInbox";
import type { Conversation } from "@/hooks/useConversations";
import * as conversationsHook from "@/hooks/useConversations";
import * as proactiveInboxHook from "@/hooks/useProactiveInbox";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import type { Bubble, RenderItem } from "@/lib/renderItems";
import * as sessionsApi from "@/lib/sessionsApi";
import { ApprovePage } from "@/pages/ApprovePage";
import { InboxPage } from "@/pages/InboxPage";
import { useChatStore } from "@/store/chatStore";
import {
  collectPendingElicitations,
  LatestTurnSpacer,
  projectChildApprovalVerdicts,
} from "./chatBubbleParts";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
vi.mock("@/hooks/useConversations", async (importActual) => ({
  ...(await importActual<typeof conversationsHook>()),
  useConversations: vi.fn(),
}));
vi.mock("@/hooks/useAutomationInbox", () => ({ useAutomationInbox: vi.fn() }));
vi.mock("@/hooks/useProactiveInbox", () => ({ useProactiveInbox: vi.fn() }));
vi.mock("@/hooks/useCommentInbox", () => ({ useCommentInbox: vi.fn() }));
vi.mock("@/hooks/useProactiveAgentSettings", () => ({
  useProactiveAgentSettings: () => ({
    available: false,
    settings: undefined,
    query: { isPending: false, isError: false, refetch: vi.fn() },
  }),
}));
vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  getSession: vi.fn(),
  getDeclineGuidanceStatus: vi.fn(),
  approve: vi.fn(),
}));

vi.mock("use-stick-to-bottom", async (importOriginal) => ({
  ...(await importOriginal<typeof StickToBottomModule>()),
  useStickToBottomContext: () => ({ scrollRef: { current: null } }),
}));

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "viewer-1" }));

type ElicitationItem = Extract<RenderItem, { kind: "elicitation" }>;

function makeElicitation(overrides: Partial<ElicitationItem> = {}): ElicitationItem {
  return {
    kind: "elicitation",
    itemId: "item-eli-1",
    elicitationId: "eli-1",
    message: "Run verification script?",
    phase: "codex_command_approval",
    policyName: "codex_native_permission",
    contentPreview: "echo check",
    requestedSchema: {},
    status: "pending",
    response: null,
    asyncKind: "approval",
    ...overrides,
  };
}

function makeAssistantBubble(id: string, items: ElicitationItem[]): Bubble {
  return {
    kind: "assistant",
    responseId: id,
    stableId: id,
    lifecycle: "completed",
    error: null,
    items,
  };
}

function makeConversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: "sess-parent",
    object: "conversation",
    title: "Parent session",
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    labels: {},
    permission_level: 2,
    pending_elicitations_count: 1,
    archived: false,
    ...overrides,
  };
}

function stubBorderBoxObserver() {
  const callbacks: (() => void)[] = [];
  const observed: { target: Element; options?: ResizeObserverOptions }[] = [];
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: ResizeObserverCallback) {
        callbacks.push(() => callback([], this as unknown as ResizeObserver));
      }
      observe(target: Element, options?: ResizeObserverOptions) {
        observed.push({ target, options });
      }
      unobserve() {}
      disconnect() {}
    },
  );
  return {
    observed,
    notify() {
      for (const callback of callbacks) callback();
    },
  };
}

function createTranscriptHarness() {
  const observer = stubBorderBoxObserver();
  const scrollEl = document.createElement("div");
  scrollEl.dataset.testScroller = "";
  Object.defineProperty(scrollEl, "clientHeight", { value: 874 });
  const user = document.createElement("div");
  user.dataset.role = "user";
  user.dataset.userMessageId = "u1";
  vi.spyOn(user, "getBoundingClientRect").mockReturnValue({ top: 118 } as DOMRect);
  scrollEl.append(user);
  document.body.append(scrollEl);

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const anchorBubbles: Bubble[] = [
    { kind: "user", itemId: "u1", content: [{ type: "input_text", text: "first" }] },
  ];
  let spacerTop = 678;
  let contentBottom = 828;
  let attached: HTMLElement | null = null;

  const tree = (node: ReactElement) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <TooltipProvider>
          <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
            <div data-chat-surface="">
              <div className="chat-conversation-content pt-20" style={{ paddingTop: "118px" }}>
                {node}
                <LatestTurnSpacer
                  scrollElement={scrollEl}
                  conversationId="sess-parent"
                  committedUserIds={new Set(["u1"])}
                  hasCommittedAnchor
                  anchorBubbles={anchorBubbles}
                />
              </div>
            </div>
          </CapabilitiesProvider>
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );

  const mount = (node: ReactElement) => {
    const view = render(tree(node));
    const spacer = view.container.querySelector<HTMLElement>("[data-latest-turn-spacer]")!;
    const content = spacer.parentElement!;
    attached = spacer;
    vi.spyOn(spacer, "getBoundingClientRect").mockImplementation(
      () => ({ top: spacerTop, bottom: spacerTop }) as DOMRect,
    );
    vi.spyOn(content, "getBoundingClientRect").mockImplementation(
      () => ({ bottom: contentBottom }) as DOMRect,
    );
    return {
      view,
      spacer,
      content,
      rerender: (next: ReactElement) => view.rerender(tree(next)),
      shiftCardGeometry: (nextSpacerTop: number, nextContentBottom: number) => {
        spacerTop = nextSpacerTop;
        contentBottom = nextContentBottom;
        act(() => observer.notify());
      },
      growPaddingTop: (paddingTop: string) => {
        content.style.paddingTop = paddingTop;
        act(() => observer.notify());
      },
      notify: () => act(() => observer.notify()),
      assertObservedBorderBox: () => {
        expect(observer.observed).toContainEqual({
          target: attached?.parentElement,
          options: { box: "border-box" },
        });
      },
    };
  };

  return { mount };
}

function jsonResponse(body: unknown, { ok = true, status = 200 } = {}): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as unknown as Response;
}

describe("safe-area layout and approval UI integration", () => {
  const originalStoreState = {
    conversationId: useChatStore.getState().conversationId,
    blocks: useChatStore.getState().blocks,
    submitApproval: useChatStore.getState().submitApproval,
  };

  beforeEach(() => {
    window.localStorage.removeItem("omnigent:inbox-filter");
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer-1");
    vi.spyOn(identity, "captureIdentityFence").mockReturnValue(() => true);
    vi.spyOn(identity, "subscribeIdentity").mockReturnValue(() => {});
    useChatStore.setState({ conversationId: "sess-parent", blocks: [] });
    vi.mocked(conversationsHook.useConversations).mockReturnValue({
      data: { pages: [{ data: [] }] },
      isLoading: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    } as unknown as ReturnType<typeof conversationsHook.useConversations>);
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue({
      items: [],
      isLoading: false,
      failedCount: 0,
      retryFailed: vi.fn(),
    });
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue({
      items: [],
      isLoading: false,
      isError: false,
      hasNextPage: false,
      markRead: vi.fn(),
      refetch: vi.fn(),
      fetchNextPage: vi.fn(),
    } as unknown as ReturnType<typeof automationInboxHook.useAutomationInbox>);
    vi.mocked(sessionsApi.getSession).mockReset();
    vi.mocked(sessionsApi.getDeclineGuidanceStatus).mockReset();
    vi.mocked(sessionsApi.approve).mockReset();
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue({
      enabled: false,
      items: [],
      unreadCount: 0,
      unreadCountCapped: false,
      isLoading: false,
      isError: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
      refetch: vi.fn(),
      update: vi.fn().mockResolvedValue(true),
    } as unknown as ReturnType<typeof proactiveInboxHook.useProactiveInbox>);
  });

  afterEach(() => {
    cleanup();
    document.querySelectorAll("[data-test-scroller]").forEach((element) => element.remove());
    useChatStore.setState(originalStoreState);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("projects settled mirror verdicts and removes duplicate pending approval entries", () => {
    const mirrorA = makeElicitation({
      itemId: "item-a",
      elicitationId: "eli-mirror-1",
      targetSessionId: "sess-child",
    });
    const mirrorB = makeElicitation({
      itemId: "item-b",
      elicitationId: "eli-mirror-1",
      targetSessionId: "sess-child",
    });
    const pendingBubbles = [
      makeAssistantBubble("resp-1", [mirrorA]),
      makeAssistantBubble("resp-2", [mirrorB]),
    ];
    const deduped = collectPendingElicitations(projectChildApprovalVerdicts(pendingBubbles));
    expect(deduped).toHaveLength(1);
    expect(deduped[0]?.itemId).toBe("item-b");

    const settledBubbles = [
      makeAssistantBubble("resp-1", [mirrorA]),
      makeAssistantBubble("resp-2", [
        { ...mirrorB, status: "responded", response: { action: "decline" } },
      ]),
    ];
    const projected = projectChildApprovalVerdicts(settledBubbles);
    expect(collectPendingElicitations(projected)).toEqual([]);
    const firstBubble = projected[0];
    expect(firstBubble?.kind).toBe("assistant");
    if (firstBubble?.kind === "assistant") {
      expect(firstBubble.items[0]).toMatchObject({
        kind: "elicitation",
        status: "responded",
        response: { action: "decline" },
      });
    }
  });

  it("re-measures the transcript spacer across approval guidance transitions and answered questions", async () => {
    // jsdom stubs geometry/ResizeObserver; computed CSS cascade and layout belong to browser verification.
    const onSubmit = vi.fn().mockResolvedValue(true);
    const statusMock = vi
      .mocked(sessionsApi.getDeclineGuidanceStatus)
      .mockResolvedValueOnce("pending")
      .mockResolvedValueOnce("acknowledged")
      .mockResolvedValueOnce("continued")
      .mockResolvedValueOnce("unavailable");

    const pendingItem = makeElicitation({
      targetSessionId: "sess-child",
      declineGuidanceFingerprint: "fp-chat-1",
      declineGuidanceStructured: true,
      source: { sessionId: "sess-child", label: "Child worker" },
    });

    const settledQuestion = makeElicitation({
      elicitationId: "eli-question-1",
      asyncKind: "question",
      phase: "async_question",
      policyName: "claude_async_question",
      status: "responded",
      askUserQuestion: {
        questions: [
          {
            id: "platforms",
            header: "Platforms",
            question: "Which target?",
            options: [{ label: "Phone" }, { label: "Desktop" }],
            multiSelect: true,
          },
          {
            header: "Fallback",
            question: "Which target?",
            options: [{ label: "Later" }],
            multiSelect: false,
          },
        ],
      },
      response: {
        action: "accept",
        content: {
          platforms: ["Phone", "Desktop"],
          "Which target?": "stale prompt answer",
        },
      },
    });

    const harness = createTranscriptHarness().mount(
      <ElicitationCard item={pendingItem} onSubmit={onSubmit} />,
    );
    harness.assertObservedBorderBox();
    harness.notify();
    expect(harness.spacer.style.height).toBe("46px");

    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    const confirm = screen.getByRole("button", { name: "Confirm rejection with guidance" });
    expect(confirm).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
      target: { value: "Too broad." },
    });
    expect(confirm).toBeDisabled();
    expect(screen.getByText("Enter both a reason and a next step.")).toBeVisible();
    fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
      target: { value: "Use the narrower command." },
    });
    expect(confirm).toBeEnabled();
    await act(async () => {
      fireEvent.click(confirm);
    });
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("eli-1", "decline", {
      decline_reason: "Too broad.",
      next_step: "Use the narrower command.",
      decline_guidance_version: 2,
      request_fingerprint: "fp-chat-1",
    });

    harness.rerender(
      <>
        <ElicitationCard
          item={{ ...pendingItem, status: "responded", response: { action: "decline" } }}
          onSubmit={onSubmit}
        />
        <ElicitationCard item={settledQuestion} />
      </>,
    );
    harness.shiftCardGeometry(708, 858);
    expect(harness.spacer.style.height).toBe("16px");

    const check = screen.getByRole("button", { name: "Check guidance status" });
    const checkStatus = async (text: string, calls: number) => {
      await act(async () => {
        fireEvent.click(check);
      });
      expect(await screen.findByText(text)).toBeVisible();
      expect(statusMock).toHaveBeenCalledTimes(calls);
    };
    await checkStatus("Guidance is awaiting delivery.", 1);
    await checkStatus("Guidance was delivered. Continuation is unconfirmed.", 2);
    await checkStatus("The session continued after receiving your guidance.", 3);
    await checkStatus("Guidance status is unavailable.", 4);
    expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
    expect(statusMock).toHaveBeenLastCalledWith(
      "sess-child",
      "eli-1",
      "fp-chat-1",
      expect.any(AbortSignal),
    );

    fireEvent.click(screen.getByRole("button", { name: /Which target\?/ }));
    expect(screen.getByText("Phone; Desktop")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next question" }));
    expect(screen.queryByText("stale prompt answer")).toBeNull();
    expect(screen.getByText("Answer details unavailable")).toBeVisible();

    harness.growPaddingTop("130px");
    expect(harness.spacer.style.height).toBe("4px");
  });

  it("derives Inbox guidance permissions from the row and keeps settled non-chat cards unexpanded", async () => {
    const readOnlyRow = makeConversation({
      id: "sess-ro",
      title: "Read-only session",
      permission_level: 1,
      updated_at: 1_700_000_002,
    });
    const editableRow = makeConversation({
      id: "sess-rw",
      title: "Editable session",
      permission_level: 2,
      updated_at: 1_700_000_001,
    });
    vi.mocked(conversationsHook.useConversations).mockReturnValue({
      data: { pages: [{ data: [readOnlyRow, editableRow] }] },
      isLoading: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    } as unknown as ReturnType<typeof conversationsHook.useConversations>);
    vi.mocked(sessionsApi.getSession).mockImplementation(async (sessionId: string) => {
      if (sessionId === "sess-ro") {
        return {
          pendingElicitations: [
            {
              elicitation_id: "eli-ro",
              params: {
                message: "Read-only prompt?",
                mode: "form",
                async_kind: "approval",
                decline_guidance_v1: true,
                decline_guidance_structured: true,
                decline_guidance_fingerprint: "fp-ro",
              },
            },
          ],
        } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>;
      }
      if (sessionId === "sess-rw") {
        return {
          pendingElicitations: [
            {
              elicitation_id: "eli-rw",
              params: {
                message: "Editable prompt?",
                mode: "form",
                async_kind: "approval",
                decline_guidance_v1: true,
                decline_guidance_structured: true,
                decline_guidance_fingerprint: "fp-rw",
              },
            },
          ],
        } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>;
      }
      throw new Error(`Unexpected getSession: ${sessionId}`);
    });
    const approveSpy = vi
      .mocked(sessionsApi.approve)
      .mockResolvedValue({ queued: false } as Awaited<ReturnType<typeof sessionsApi.approve>>);

    const inboxClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const inboxView = render(
      <QueryClientProvider client={inboxClient}>
        <TooltipProvider>
          <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
            <SidebarDataProvider>
              <MemoryRouter>
                <InboxPage />
              </MemoryRouter>
            </SidebarDataProvider>
          </CapabilitiesProvider>
        </TooltipProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Read-only prompt?")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Approval needed: Editable session" }));
    expect(await screen.findByText("Editable prompt?")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
      target: { value: "Wrong scope." },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
      target: { value: "Stay inside repo." },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
    });
    expect(approveSpy).toHaveBeenCalledExactlyOnceWith("sess-rw", "eli-rw", {
      action: "decline",
      content: {
        decline_reason: "Wrong scope.",
        next_step: "Stay inside repo.",
        decline_guidance_version: 2,
        request_fingerprint: "fp-rw",
      },
    });
    inboxView.unmount();

    render(
      <TooltipProvider>
        <MemoryRouter>
          <ApprovalCard
            elicitationId="eli-inbox-done"
            cardSessionId="sess-child"
            targetSessionId="sess-child"
            asyncKind="question"
            declineGuidanceFingerprint="fp-inbox-done"
            declineGuidanceStructured
            message="Settled question?"
            phase="async_question"
            policyName="claude_async_question"
            contentPreview=""
            requestedSchema={{}}
            askUserQuestion={{
              questions: [{ question: "Done?", options: [{ label: "Yes" }], multiSelect: false }],
            }}
            status="responded"
            response={{ action: "accept", content: { "Done?": "Yes" } }}
            onSubmit={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );
    expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
    expect(screen.queryByTestId("answered-question")).toBeNull();
  });

  it("enforces standalone ApprovePage guidance limitations with a strict fetch boundary", async () => {
    const requests: string[] = [];
    const resolveBodies: unknown[] = [];
    const routes = new Map<string, (init?: RequestInit) => Response>([
      [
        "GET /v1/sessions/sess-standalone/elicitations/eli-plain",
        () =>
          jsonResponse({
            status: "pending",
            message: "Run standalone command?",
            phase: "pre_tool_use",
            policy_name: "policy_check",
            content_preview: "echo standalone",
          }),
      ],
      [
        "GET /v1/sessions/sess-standalone/elicitations/eli-classified",
        () =>
          jsonResponse({
            status: "pending",
            async_kind: "approval",
            approval_class: { code: "C2", key: "destructive" },
            decline_guidance_v1: true,
            decline_guidance_structured: true,
            decline_guidance_fingerprint: "fp-standalone-1",
            message: "Run classified command?",
            phase: "pre_tool_use",
            policy_name: "codex_native_permission",
            content_preview: "echo classified",
          }),
      ],
      [
        "POST /v1/sessions/sess-standalone/elicitations/eli-classified/resolve",
        (init) => {
          resolveBodies.push(JSON.parse(String(init?.body)));
          return jsonResponse({ status: "resolved" });
        },
      ],
      [
        "GET /v1/sessions/sess-standalone/elicitations/eli-resolved",
        () => jsonResponse({ status: "resolved" }),
      ],
    ]);

    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      const key = `${init?.method ?? "GET"} ${url}`;
      requests.push(key);
      const handler = routes.get(key);
      if (!handler) throw new Error(`Unexpected authenticatedFetch: ${key}`);
      return handler(init);
    });

    const renderApprove = (elicitationId: string) =>
      render(
        <TooltipProvider>
          <MemoryRouter initialEntries={[`/approve/sess-standalone/${elicitationId}`]}>
            <Routes>
              <Route
                path="/approve/:sessionId/:elicitationId"
                element={
                  <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
                    <ApprovePage />
                  </CapabilitiesProvider>
                }
              />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>,
      );

    const plain = renderApprove("eli-plain");
    expect(await screen.findByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
    expect(
      screen.queryByText("Guidance is unavailable for this request. You can still reject it."),
    ).toBeNull();
    plain.unmount();

    const classified = renderApprove("eli-classified");
    expect(
      await screen.findByText("Guidance is unavailable for this request. You can still reject it."),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Check guidance status" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(await screen.findByText("Rejected")).toBeVisible();
    await waitFor(() => expect(resolveBodies).toEqual([{ action: "decline" }]));
    classified.unmount();

    renderApprove("eli-resolved");
    expect(await screen.findByText("Elicitation resolved")).toBeVisible();
    expect(screen.queryByTestId("answered-question")).toBeNull();

    expect(requests).toEqual([
      "GET /v1/sessions/sess-standalone/elicitations/eli-plain",
      "GET /v1/sessions/sess-standalone/elicitations/eli-classified",
      "POST /v1/sessions/sess-standalone/elicitations/eli-classified/resolve",
      "GET /v1/sessions/sess-standalone/elicitations/eli-resolved",
    ]);
  });
});
