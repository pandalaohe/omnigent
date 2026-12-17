import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { nativeCodingAgentForHarness, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { SEND_ADVANCE_ACTION_EVENT } from "@/hooks/useSessionPollingHotkeys";
import { initChatStore, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { ChatPage } from "./ChatPage";

const initialStoreState = useChatStore.getState();

const emptySidebarData = {
  mine: {
    data: {
      pages: [
        {
          object: "list",
          data: [
            {
              id: "sess-1",
              object: "conversation",
              agent_id: "agent_1",
              agent_name: "Example agent",
              created_at: 1,
              updated_at: 1,
              labels: {},
            },
          ],
          first_id: "sess-1",
          last_id: "sess-1",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    },
    error: null,
    isError: false,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  },
  all: { isLoading: false },
  loadedData: undefined,
} as unknown as NonNullable<React.ContextType<typeof SidebarDataContext>>;

function RouteControls({
  onNavigateReady,
}: {
  onNavigateReady?: (navigate: ReturnType<typeof useNavigate>) => void;
}) {
  const navigate = useNavigate();
  onNavigateReady?.(navigate);
  return null;
}

function renderChatRoute(
  initialPath: string,
  queryClient: QueryClient,
  onNavigateReady?: (navigate: ReturnType<typeof useNavigate>) => void,
) {
  return render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <SidebarDataContext.Provider value={emptySidebarData}>
          <TooltipProvider>
            <MemoryRouter initialEntries={[initialPath]}>
              <RouteControls onNavigateReady={onNavigateReady} />
              <Routes>
                <Route path="/" element={<ChatPage />} />
                <Route path="/c/:conversationId" element={<ChatPage />} />
                <Route path="/canvas/c/:conversationId" element={<ChatPage />} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataContext.Provider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

function seedExistingSession(queryClient: QueryClient, id = "sess-1") {
  queryClient.setQueryData(["hosts", { includeSandbox: true }], []);
  queryClient.setQueryData(["sessionOwner", id], "local");
  queryClient.setQueryData(["session", id], {
    id,
    agentId: "agent_1",
    permissionLevel: 4,
    status: "idle",
    harness: "claude-sdk",
    labels: {},
  });
  queryClient.setQueryData(["session-agent", id], {
    id: "agent_1",
    name: "Example agent",
    mcp_servers: [],
    policies: [],
    terminals: [],
  });
  useChatStore.setState({
    conversationId: id,
    abortController: new AbortController(),
    boundAgentId: "agent_1",
    sessionHarness: "claude-sdk",
    status: "idle",
    sessionStatus: "idle",
    queuedMessages: [],
    loadingConversation: false,
    conversationLoadError: null,
  });
}

describe("ChatPage send-advance dispatch", () => {
  const originalSend = useChatStore.getState().send;
  const originalEnqueue = useChatStore.getState().enqueueMessage;
  const originalSwitchTo = useChatStore.getState().switchTo;
  let receivedEvents: string[];
  let listener: (event: Event) => void;
  const defaultFetchImpl = async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input instanceof Request ? input.url : "";
    if (url.includes("/v1/hosts")) {
      return new Response(JSON.stringify({ hosts: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/v1/sessions/projects")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/v1/agents") && !url.includes("scope=user")) {
      return new Response(
        JSON.stringify({
          object: "list",
          data: [
            {
              id: "agent_1",
              name: "Example agent",
              description: null,
              harness: "claude-sdk",
              skills: [],
              builtin: true,
            },
          ],
          first_id: "agent_1",
          last_id: "agent_1",
          has_more: false,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(
      JSON.stringify({
        object: "list",
        data: [],
        first_id: null,
        last_id: null,
        has_more: false,
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    receivedEvents = [];
    listener = (event: Event) => {
      if (event instanceof CustomEvent && typeof event.detail?.fromSessionId === "string") {
        receivedEvents.push(event.detail.fromSessionId);
      }
    };
    window.addEventListener(SEND_ADVANCE_ACTION_EVENT, listener);
    vi.spyOn(globalThis, "fetch").mockImplementation(defaultFetchImpl);
  });

  afterEach(() => {
    window.removeEventListener(SEND_ADVANCE_ACTION_EVENT, listener);
    cleanup();
    conversationRegistry.clear();
    useChatStore.setState({
      ...initialStoreState,
      send: originalSend,
      enqueueMessage: originalEnqueue,
      switchTo: originalSwitchTo,
    });
    vi.restoreAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("dispatches send-advance when send resolves true on /c/:id", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");
    const sendSpy = vi.fn().mockResolvedValue(true);
    useChatStore.setState({
      send: sendSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    renderChatRoute("/c/sess-1", qc);
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());
    fireEvent.change(input, { target: { value: "hello world" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(receivedEvents).toEqual(["sess-1"]));
  });

  it("does not dispatch send-advance when send resolves false", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");
    const sendSpy = vi.fn().mockResolvedValue(false);
    useChatStore.setState({
      send: sendSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    renderChatRoute("/c/sess-1", qc);
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());
    fireEvent.change(input, { target: { value: "will fail" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(1));
    await act(async () => Promise.resolve());
    expect(receivedEvents).toEqual([]);
  });

  it("dispatches send-advance when queueing a follow-up on a reachable running session", async () => {
    localStorage.setItem("omnigent:always-steer", "false");
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");
    const enqueueSpy = vi.fn();
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      enqueueMessage: enqueueSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    renderChatRoute("/c/sess-1", qc);
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());
    fireEvent.change(input, { target: { value: "queued follow-up" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(enqueueSpy).toHaveBeenCalledTimes(1);
    expect(receivedEvents).toEqual(["sess-1"]);
  });

  it("skips /compact, canvas routes, and Claude /btw", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");
    const sendSpy = vi.fn().mockResolvedValue(true);
    useChatStore.setState({
      send: sendSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    const first = renderChatRoute("/c/sess-1", qc);
    const compactInput = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(compactInput).toBeEnabled());
    fireEvent.change(compactInput, { target: { value: "/compact" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(1));
    await act(async () => Promise.resolve());
    expect(receivedEvents).toEqual([]);
    first.unmount();

    const canvas = renderChatRoute("/canvas/c/sess-1", qc);
    const canvasInput = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(canvasInput).toBeEnabled());
    fireEvent.change(canvasInput, { target: { value: "canvas msg" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(2));
    await act(async () => Promise.resolve());
    expect(receivedEvents).toEqual([]);
    canvas.unmount();

    useChatStore.setState({ sessionHarness: "claude-native" });
    const btw = renderChatRoute("/c/sess-1", qc);
    const btwInput = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(btwInput).toBeEnabled());
    fireEvent.change(btwInput, { target: { value: "/btw quick check" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(3));
    await act(async () => Promise.resolve());
    expect(receivedEvents).toEqual([]);
    btw.unmount();
  });

  it("drains a queued follow-up off-screen for a deep-linked session absent from sidebar cache", async () => {
    localStorage.setItem("omnigent:always-steer", "false");
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      queuedMessages: [],
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    const postedPayloads: { url: string; body: unknown }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof Request ? input.url : "";
      if (url.endsWith("/v1/sessions/sess-1/events") && init?.method === "POST") {
        postedPayloads.push({ url, body: JSON.parse(String(init.body ?? "{}")) });
        return new Response(JSON.stringify({ id: "evt_q1", type: "message" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return defaultFetchImpl(input);
    });

    renderChatRoute("/c/sess-1", qc);
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());
    fireEvent.change(input, { target: { value: "queued follow-up" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(receivedEvents).toEqual(["sess-1"]);
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);

    // Navigate away off-screen: sess-1 is NOT in queryClient ["conversations"] cache.
    act(() => useChatStore.setState({ conversationId: "sess-2" }));
    act(() => {
      conversationRegistry.peek("sess-1")?.setState({ status: "idle", sessionStatus: "idle" });
      useChatStore.getState().flushBackgroundQueues();
    });

    await waitFor(() => expect(postedPayloads).toHaveLength(1));
    expect(postedPayloads[0]).toEqual({
      url: expect.stringContaining("/v1/sessions/sess-1/events"),
      body: expect.objectContaining({
        type: "message",
        data: expect.objectContaining({
          content: [{ type: "input_text", text: "queued follow-up" }],
          delivery_mode: "queue",
        }),
      }),
    });
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("cancels send-advance if the user moves to canvas or leaves and returns before send settles", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedExistingSession(qc, "sess-1");

    let resolveSend!: (accepted: boolean) => void;
    const sendSpy = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          resolveSend = resolve;
        }),
    );
    useChatStore.setState({
      send: sendSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    let routeNavigate!: ReturnType<typeof useNavigate>;
    const first = renderChatRoute("/c/sess-1", qc, (fn) => {
      routeNavigate = fn;
    });
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());
    fireEvent.change(input, { target: { value: "move to canvas mid-send" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(1));

    act(() => routeNavigate("/canvas/c/sess-1"));
    await act(async () => {
      resolveSend(true);
      await Promise.resolve();
    });
    expect(receivedEvents).toEqual([]);
    first.unmount();

    const second = renderChatRoute("/c/sess-1", qc, (fn) => {
      routeNavigate = fn;
    });
    const secondInput = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(secondInput).toBeEnabled());
    fireEvent.change(secondInput, { target: { value: "leave and come back" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(2));

    act(() => routeNavigate("/c/sess-2"));
    act(() => routeNavigate(-1));
    await act(async () => {
      resolveSend(true);
      await Promise.resolve();
    });
    expect(receivedEvents).toEqual([]);
    second.unmount();

    const third = renderChatRoute("/c/sess-1", qc);
    const thirdInput = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(thirdInput).toBeEnabled());
    fireEvent.change(thirdInput, { target: { value: "unmount before settle" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(3));
    third.unmount();
    await act(async () => {
      resolveSend(true);
      await Promise.resolve();
    });
    expect(receivedEvents).toEqual([]);
  });

  it("skips Claude-native /compact, /compact with instructions, and /goal dispatches", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    const claudeWrapper = nativeCodingAgentForHarness("claude-native")!.wrapperLabel;
    seedExistingSession(qc, "sess-1");
    qc.setQueryData(["session", "sess-1"], {
      id: "sess-1",
      agentId: "agent_1",
      permissionLevel: 4,
      status: "idle",
      harness: "claude-native",
      labels: { [WRAPPER_LABEL_KEY]: claudeWrapper },
    });
    const sendSpy = vi.fn().mockResolvedValue(true);
    useChatStore.setState({
      sessionHarness: "claude-native",
      send: sendSpy,
      switchTo: vi.fn().mockResolvedValue(undefined),
    });

    renderChatRoute("/c/sess-1", qc);
    const input = await screen.findByLabelText("Message the agent");
    await waitFor(() => expect(input).toBeEnabled());

    fireEvent.change(input, { target: { value: "/compact" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(sendSpy).toHaveBeenCalledWith("/compact", "agent_1", undefined, expect.anything()),
    );

    fireEvent.change(input, { target: { value: "/compact preserve decisions" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(2));

    fireEvent.change(input, { target: { value: "/goal Finish all checks" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(3));

    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-goal-action"));
    await screen.findByTestId("goal-condition");
    fireEvent.change(screen.getByTestId("goal-condition"), {
      target: { value: "Verify dialog goal command" },
    });
    fireEvent.click(screen.getByTestId("goal-start"));
    await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(4));

    await act(async () => Promise.resolve());
    expect(receivedEvents).toEqual([]);
  });
});
