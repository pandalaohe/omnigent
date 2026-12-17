import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  markConversationUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import type * as Identity from "@/lib/identity";
import { SESSION_COLLAB_STORAGE_KEY } from "@/lib/sessionCollabPreferences";
import type { Segment } from "@/lib/sessionLineage";
import { HistoryIndicators } from "./HistoryIndicators";

const read = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: read,
}));

function segment(id: string, overrides: Partial<Segment> = {}): Segment {
  return {
    id,
    created_at: 100,
    updated_at: 200,
    pinned: false,
    edge_committed_at: 150,
    tier: "archived_hot",
    handover: null,
    ...overrides,
  };
}

function lineagePage(segments: Segment[], olderCursor: string | null = null) {
  return Response.json({
    segments,
    older_cursor: olderCursor,
    newer_cursor: null,
    boundary: null,
  });
}

function mount(id: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <HistoryIndicators id={id} />
      </QueryClientProvider>,
    ),
  };
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  resetReadStateForTests();
  read.mockReset();
});

describe("HistoryIndicators", () => {
  it("omits unread counts even when earlier segments are explicitly unread and unseen", async () => {
    seedReadState([
      { id: "seg-1", updated_at: 10 },
      { id: "seg-2", updated_at: 10 },
    ]);
    markConversationUnread("seg-1", 100);
    read.mockClear();
    read.mockResolvedValueOnce(
      lineagePage([
        segment("seg-2", { updated_at: 200, pinned: false }),
        segment("seg-1", { updated_at: 100, pinned: false }),
      ]),
    );

    const { client, container } = mount("seg-3");

    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(read).toHaveBeenCalledWith(
      "/v1/sessions/seg-3/lineage?direction=older&cursor=seg-3",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(container.querySelector('[title="Unread earlier sessions"]')).toBeNull();
    expect(screen.queryByLabelText("Pinned earlier session")).toBeNull();
    expect(container.textContent).toBe("");
  });

  it("renders the pinned-earlier-session icon while omitting any unread count", async () => {
    markConversationUnread("seg-1", 100);
    markConversationUnread("seg-2", 200);
    read.mockClear();
    read.mockResolvedValueOnce(
      lineagePage([
        segment("seg-2", { updated_at: 200, pinned: false }),
        segment("seg-1", { updated_at: 100, pinned: true }),
      ]),
    );

    const { container } = mount("seg-3");

    expect(await screen.findByLabelText("Pinned earlier session")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[title="Unread earlier sessions"]')).toBeNull();
    expect(container.textContent).toBe("");
  });

  it("short-circuits older pagination as soon as a pinned segment is found", async () => {
    read.mockResolvedValueOnce(lineagePage([segment("seg-2", { pinned: true })], "seg-2"));

    mount("seg-3");

    expect(await screen.findByLabelText("Pinned earlier session")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("continues paging when an earlier page has no pin and finds a pin on a later page", async () => {
    read
      .mockResolvedValueOnce(lineagePage([segment("seg-2", { pinned: false })], "seg-2"))
      .mockResolvedValueOnce(lineagePage([segment("seg-1", { pinned: true })], null));

    mount("seg-3");

    expect(await screen.findByLabelText("Pinned earlier session")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
    expect(read).toHaveBeenNthCalledWith(
      2,
      "/v1/sessions/seg-2/lineage?direction=older&cursor=seg-2",
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("stops safely when a lineage response repeats the starting segment id", async () => {
    read.mockResolvedValueOnce(lineagePage([segment("seg-3", { pinned: true })], "seg-3"));

    const { client, container } = mount("seg-3");

    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(container.textContent).toBe("");
    expect(screen.queryByLabelText("Pinned earlier session")).toBeNull();
  });

  it("stops safely when a lineage response repeats an already-seen cursor", async () => {
    read.mockResolvedValueOnce(lineagePage([segment("seg-2", { pinned: false })], "seg-3"));

    const { client, container } = mount("seg-3");

    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(container.textContent).toBe("");
    expect(screen.queryByLabelText("Pinned earlier session")).toBeNull();
  });

  it("skips the lineage fetch when continuousChatAcrossRotation is disabled", () => {
    localStorage.setItem(
      SESSION_COLLAB_STORAGE_KEY,
      JSON.stringify({ continuousChatAcrossRotation: false }),
    );

    const { container } = mount("seg-3");

    expect(read).not.toHaveBeenCalled();
    expect(container.textContent).toBe("");
    expect(screen.queryByLabelText("Pinned earlier session")).toBeNull();
  });

  it("renders nothing when the lineage request fails", async () => {
    read.mockResolvedValueOnce(new Response("forbidden", { status: 403 }));

    const { client, container } = mount("seg-3");

    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(container.textContent).toBe("");
    expect(screen.queryByLabelText("Pinned earlier session")).toBeNull();
    expect(container.querySelector('[title="Unread earlier sessions"]')).toBeNull();
  });
});
