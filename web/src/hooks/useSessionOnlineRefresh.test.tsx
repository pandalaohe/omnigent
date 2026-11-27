import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useRefreshSessionStateOnRunnerOnline } from "./useSessionOnlineRefresh";

const mocks = vi.hoisted(() => ({
  refreshSessionState: vi.fn(() => Promise.resolve()),
}));

vi.mock("@/store/chatStore", () => ({
  useChatStore: {
    getState: () => ({
      refreshSessionState: mocks.refreshSessionState,
    }),
  },
}));

describe("useRefreshSessionStateOnRunnerOnline", () => {
  beforeEach(() => {
    mocks.refreshSessionState.mockClear();
  });

  it("refreshes the session only on a false -> true runner liveness edge", () => {
    const { rerender } = renderHook(
      ({ online }: { online: boolean | undefined }) =>
        useRefreshSessionStateOnRunnerOnline("conv_abc", online),
      { initialProps: { online: undefined as boolean | undefined } },
    );

    expect(mocks.refreshSessionState).not.toHaveBeenCalled();

    // Initial poll resolving unknown -> online does not duplicate cold-bind refresh.
    rerender({ online: true });
    expect(mocks.refreshSessionState).not.toHaveBeenCalled();

    rerender({ online: true });
    expect(mocks.refreshSessionState).not.toHaveBeenCalled();

    // A genuine offline -> online reconnect edge refreshes the active session.
    rerender({ online: false });
    rerender({ online: true });
    expect(mocks.refreshSessionState).toHaveBeenCalledOnce();
    expect(mocks.refreshSessionState).toHaveBeenLastCalledWith("conv_abc");
  });

  it("does not refresh when switching to another conversation whose runner is already online", () => {
    const { rerender } = renderHook(
      ({ conversationId, online }: { conversationId: string; online: boolean | undefined }) =>
        useRefreshSessionStateOnRunnerOnline(conversationId, online),
      { initialProps: { conversationId: "conv_a", online: true } },
    );

    expect(mocks.refreshSessionState).not.toHaveBeenCalled();

    rerender({ conversationId: "conv_b", online: true });
    expect(mocks.refreshSessionState).not.toHaveBeenCalled();

    // Even switching from an offline session to an online one is not a reconnect edge.
    rerender({ conversationId: "conv_b", online: false });
    rerender({ conversationId: "conv_c", online: true });
    expect(mocks.refreshSessionState).not.toHaveBeenCalled();
  });

  it("does not refresh while no conversation is active", () => {
    const { rerender } = renderHook(
      ({
        conversationId,
        online,
      }: {
        conversationId: string | null;
        online: boolean | undefined;
      }) => useRefreshSessionStateOnRunnerOnline(conversationId, online),
      { initialProps: { conversationId: null, online: true } },
    );

    rerender({ conversationId: null, online: false });
    rerender({ conversationId: null, online: true });

    expect(mocks.refreshSessionState).not.toHaveBeenCalled();
  });
});
