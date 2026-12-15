import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { OpenChatContext, type OpenChat } from "@/hooks/useContinuousChat";
import type { Bubble } from "@/lib/renderItems";
import type { MessageItem } from "@/lib/conversationItems";
import type * as Api from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { useChatHistory } from "./useChatHistory";
import { SegmentFiles } from "./SegmentFiles";
import { FileViewerContext, useFileViewer } from "@/shell/FileViewerContext";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("@/lib/routing", async (original) => ({
  ...(await original<object>()),
  useNavigate: () => navigate,
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", () => ({ useWorkspaceEnvironment: () => ({}) }));

const { page, jump } = vi.hoisted(() => ({ page: vi.fn(), jump: vi.fn() }));
vi.mock("@/lib/sessionsApi", async (original) => ({
  ...(await original<typeof Api>()),
  fetchSessionItemsPage: page,
  fetchSessionItemsWindow: jump,
}));
const original = useChatStore.getState();
afterEach(() => {
  cleanup();
  useChatStore.setState(original, true);
  page.mockReset();
  jump.mockReset();
});
const chat: OpenChat = {
  openedId: "old",
  activeId: "new",
  older_cursor: null,
  newer_cursor: null,
  boundary: null,
  segments: ["new", "old"].map((id) => ({
    id,
    created_at: 1,
    updated_at: 2,
    tier: "hot",
    pinned: false,
    handover: null,
    edge_committed_at: null,
  })),
};
const items = ["visible", "hidden"].map((id): MessageItem => ({
  type: "message",
  id,
  response_id: `response-${id}`,
  status: "completed",
  role: "user",
  content: [{ type: "input_text", text: id }],
}));
function mount() {
  useChatStore.setState({
    conversationId: "new",
    loadingConversation: false,
    hasMoreHistory: false,
  });
  const filter = (rows: Bubble[]) => rows.slice(0, 1);
  return renderHook(() => useChatHistory(null, null, () => false, filter, true), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <OpenChatContext.Provider value={chat}>{children}</OpenChatContext.Provider>
    ),
  }).result;
}
it("keeps a divider on the visible row and offers history again after returning to latest", async () => {
  page.mockResolvedValue({ items, hasMore: false });
  const result = mount();
  await waitFor(() => expect(result.current.prefix).toHaveLength(1));
  expect(result.current.dividers.get(result.current.prefix[0])?.id).toBe("old");
  expect(result.current.canRead).toBe(false);
  act(() => result.current.latest());
  expect(result.current.prefix).toHaveLength(0);
  expect(result.current.canRead).toBe(true);
  expect(page).toHaveBeenCalledTimes(1);
});
it("retries Find on the active session, while a shared message targets the opened session", async () => {
  page.mockResolvedValue({ items, hasMore: false });
  jump
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({ items, hasOlder: true, hasNewer: true });
  const result = mount();
  await waitFor(() => expect(result.current.prefix).toHaveLength(1));
  act(() => result.current.findWindow("visible"));
  await waitFor(() => expect(result.current.error).toBe(true));
  act(() => result.current.retry());
  await waitFor(() => expect(result.current.gap).toBe(true));
  act(() => result.current.loadWindow("visible"));
  await waitFor(() => expect(result.current.busy).toBe(false));
  expect(jump.mock.calls.map(([id, hit]) => [id, hit])).toEqual([
    ["new", "visible"],
    ["new", "visible"],
    ["old", "visible"],
  ]);
});
const guard = vi.fn();
const viewer = {
  conversationId: "new",
  workspaceRoot: null,
  workspaceHome: null,
  guardFileNavigation: guard,
  openGithubTab: vi.fn(),
  isChangedPath: () => false,
  openFile: vi.fn(),
};
it("treats an identical path on another session as leaving the editor and retains its citation", () => {
  const { result } = renderHook(useFileViewer, {
    wrapper: ({ children }) => (
      <FileViewerContext.Provider value={viewer}>
        <SegmentFiles sessionId="old">{children}</SegmentFiles>
      </FileViewerContext.Provider>
    ),
  });
  const citation = { line: 10, column: 3, endLine: 11 };
  result.current?.("README.md", citation);
  expect(guard.mock.calls[0][0]).toBeNull();
  expect(navigate).not.toHaveBeenCalled();
  guard.mock.calls[0][2]();
  expect(navigate).toHaveBeenCalledWith(
    "/c/old?file=README.md&fullscreen=1&line=10&column=3&endLine=11",
  );
});
it("keeps an authorized earlier page when a refresh exposes another predecessor", async () => {
  page.mockResolvedValue({ items, hasMore: false });
  useChatStore.setState({
    conversationId: "new",
    loadingConversation: false,
    hasMoreHistory: false,
  });
  let current = chat;
  const filter = (rows: Bubble[]) => rows;
  const { result, rerender } = renderHook(
    () => useChatHistory(null, null, () => false, filter, false),
    {
      wrapper: ({ children }) => (
        <OpenChatContext.Provider value={current}>{children}</OpenChatContext.Provider>
      ),
    },
  );
  await waitFor(() => expect(result.current.prefix).toHaveLength(2));
  current = { ...chat, older_cursor: "old" };
  rerender();
  expect(result.current.prefix).toHaveLength(2);
  expect(page).toHaveBeenCalledTimes(1);
  expect(result.current.canRead).toBe(true);
});
const old = chat.segments[1];
const start: OpenChat = { ...chat, activeId: "old", segments: [old], older_cursor: "old" };
it("keeps the visible previous segment during a cold successor bind and reopens its anchor", async () => {
  useChatStore.setState({
    conversationId: "old",
    loadingConversation: false,
    hasMoreHistory: false,
  });
  let current = start;
  const filter = (rows: Bubble[]) => rows;
  const { result, rerender } = renderHook(
    () => useChatHistory(null, null, () => false, filter, false),
    {
      wrapper: ({ children }) => (
        <OpenChatContext.Provider value={current}>{children}</OpenChatContext.Provider>
      ),
    },
  );
  const earlier = { ...old, id: "earlier" };
  page.mockResolvedValue({ items, hasMore: false });
  await act(() => result.current.read("older", undefined, earlier));
  expect(result.current.prefix).toHaveLength(2);
  current = {
    ...chat,
    older_cursor: "old",
    anchor: { segmentId: "earlier", messageId: "visible", offset: 17 },
  };
  act(() => useChatStore.setState({ conversationId: "new", loadingConversation: true }));
  rerender();
  expect(result.current.prefix).toHaveLength(2);
  jump.mockResolvedValue({ items, hasOlder: false, hasNewer: false });
  act(() => useChatStore.setState({ loadingConversation: false }));
  await waitFor(() => expect(jump).toHaveBeenCalledWith("earlier", "visible", expect.anything()));
});
