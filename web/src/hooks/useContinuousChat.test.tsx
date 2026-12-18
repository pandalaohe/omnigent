import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { basenamedRouting, RoutingProvider, useLocation } from "@/lib/routing";
import {
  SESSION_COLLAB_STORAGE_KEY,
  SESSION_COLLAB_CHANGED_EVENT,
} from "@/lib/sessionCollabPreferences";
import { useChatStore } from "@/store/chatStore";
import { useContinuousChat } from "./useContinuousChat";
import { useConversationRedirect } from "./useConversationRedirect";
import type * as Identity from "@/lib/identity";

const read = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: read,
}));
const initial = useChatStore.getState();
afterEach(() => {
  cleanup();
  useChatStore.setState(initial, true);
  localStorage.clear();
  read.mockReset();
});
function page(ids: string[], boundary: string | null = null) {
  return Response.json({
    segments: ids.map((id) => ({ id })),
    boundary,
    older_cursor: null,
    newer_cursor: null,
  });
}
function mount() {
  useChatStore.setState({ conversationId: "a", redirectToConversationId: null });
  const routing = basenamedRouting("");
  return renderHook(
    () => {
      const state = useContinuousChat("a");
      useConversationRedirect(state.activeId, state.redirect);
      return { ...state, location: useLocation() };
    },
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <MemoryRouter initialEntries={["/c/a?file=notes.txt&fullscreen=1"]}>
          <RoutingProvider value={routing}>{children}</RoutingProvider>
        </MemoryRouter>
      ),
    },
  );
}
it("resolves a single segment once, then catches up two rotations without replacing the file link", async () => {
  read
    .mockResolvedValueOnce(page(["a"]))
    .mockImplementation(() => Promise.resolve(page(["c", "b", "a"])));
  const { result } = mount();
  await waitFor(() => expect(result.current.chat?.activeId).toBe("a"));
  expect(read).toHaveBeenCalledTimes(1);
  act(() => useChatStore.setState({ redirectToConversationId: "b" }));
  await waitFor(() => expect(result.current.activeId).toBe("c"));
  expect(result.current.location.pathname).toBe("/c/a");
  expect(result.current.location.search).toBe("?file=notes.txt&fullscreen=1");
  expect(useChatStore.getState().continuousRoute).toEqual({ openedId: "a", activeId: "c" });
  expect(useChatStore.getState().redirectToConversationId).toBeNull();
});
it("never follows an unreadable hint", async () => {
  read.mockImplementation(() => Promise.resolve(page(["a"], "unavailable")));
  const { result } = mount();
  act(() => useChatStore.setState({ redirectToConversationId: "private" }));
  await waitFor(() => expect(result.current.chat?.boundary).toBe("unavailable"));
  expect(result.current.activeId).toBe("a");
  expect(useChatStore.getState().continuousRoute).toBeNull();
  expect(result.current.location.pathname).toBe("/c/a");
});
it("retains the confirmed tail across a failed reconnect and a metadata-only update", async () => {
  read
    .mockResolvedValueOnce(page(["b", "a"]))
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce(
      Response.json({
        segments: [{ id: "b", updated_at: 12 }, { id: "a" }],
        boundary: null,
        older_cursor: null,
        newer_cursor: null,
      }),
    );
  const { result } = mount();
  await waitFor(() => expect(result.current.activeId).toBe("b"));
  const original = result.current.chat;
  await act(async () => {
    window.dispatchEvent(new CustomEvent("session-stream-reconnected", { detail: "b" }));
  });
  expect(result.current.activeId).toBe("b");
  await act(async () => {
    window.dispatchEvent(new Event("focus"));
  });
  expect(read).toHaveBeenCalledTimes(3);
  expect(result.current.chat).toBe(original);
});
it("falls back to the clear redirect when no committed rotation exists", async () => {
  read.mockImplementation(() => Promise.resolve(page(["a"])));
  const { result } = mount();
  act(() => useChatStore.setState({ redirectToConversationId: "fork" }));
  await waitFor(() => expect(result.current.location.pathname).toBe("/c/fork"));
});
it("uses the original redirect path without fetching lineage when disabled", () => {
  localStorage.setItem(
    SESSION_COLLAB_STORAGE_KEY,
    JSON.stringify({ continuousChatAcrossRotation: false }),
  );
  const { result } = mount();
  act(() => useChatStore.setState({ redirectToConversationId: "b" }));
  expect(result.current.location.pathname).toBe("/c/b");
  expect(result.current.chat).toBeNull();
  expect(useChatStore.getState().continuousRoute).toBeNull();
  expect(read).not.toHaveBeenCalled();
});
it("responds to a saved preference change and focus", async () => {
  read.mockImplementation(() => Promise.resolve(page(["a"])));
  const { result } = mount();
  await waitFor(() => expect(result.current.chat?.activeId).toBe("a"));
  read.mockImplementation(() => Promise.resolve(page(["b", "a"])));
  act(() => window.dispatchEvent(new Event("focus")));
  await waitFor(() => expect(result.current.activeId).toBe("b"));
  act(() => {
    localStorage.setItem(
      SESSION_COLLAB_STORAGE_KEY,
      JSON.stringify({ continuousChatAcrossRotation: false }),
    );
    window.dispatchEvent(new Event(SESSION_COLLAB_CHANGED_EVENT));
  });
  expect(result.current.chat).toBeNull();
  expect(useChatStore.getState().continuousRoute).toBeNull();
});

it("marks continuousRoutePendingId while initial lineage resolves and keeps it on transient errors", async () => {
  let resolve!: (value: Response) => void;
  let reject!: (error: Error) => void;
  read.mockImplementationOnce(
    () =>
      new Promise<Response>((res, rej) => {
        resolve = res;
        reject = rej;
      }),
  );
  mount();
  expect(useChatStore.getState().continuousRoutePendingId).toBe("a");

  await act(async () => {
    resolve(page(["c", "a"]));
  });
  await waitFor(() => {
    expect(useChatStore.getState().continuousRoutePendingId).toBeNull();
    expect(useChatStore.getState().continuousRoute).toEqual({ openedId: "a", activeId: "c" });
  });

  cleanup();
  expect(useChatStore.getState().continuousRoutePendingId).toBeNull();
  expect(useChatStore.getState().continuousRoute).toBeNull();

  // Transient transport failure preserves continuousRoutePendingId until a later refresh settles.
  read.mockImplementationOnce(
    () =>
      new Promise<Response>((res, rej) => {
        resolve = res;
        reject = rej;
      }),
  );
  mount();
  expect(useChatStore.getState().continuousRoutePendingId).toBe("a");
  await act(async () => {
    reject(new Error("network down"));
  });
  await act(async () => {});
  expect(useChatStore.getState().continuousRoutePendingId).toBe("a");

  read.mockImplementationOnce(() => Promise.resolve(page(["c", "a"])));
  act(() => window.dispatchEvent(new Event("focus")));
  await waitFor(() => {
    expect(useChatStore.getState().continuousRoutePendingId).toBeNull();
    expect(useChatStore.getState().continuousRoute).toEqual({ openedId: "a", activeId: "c" });
  });

  cleanup();
  read.mockImplementationOnce(() =>
    Promise.resolve(
      new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        statusText: "Not Found",
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
  mount();
  await waitFor(() => expect(useChatStore.getState().continuousRoutePendingId).toBeNull());
});
