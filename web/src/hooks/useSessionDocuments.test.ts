import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ConversationItem } from "@/lib/conversationItems";
import { fetchSessionItemsPage } from "@/lib/sessionsApi";
import { useSessionDocuments } from "./useSessionDocuments";

const { children, truncatedRoots, refetchDescendants } = vi.hoisted(() => ({
  children: new Map<string, string[]>(),
  truncatedRoots: new Set<string>(),
  refetchDescendants: vi.fn(),
}));

vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string | null) => ({ session: id ? { title: `Session ${id}` } : null }),
}));
vi.mock("@/hooks/useSessionDescendants", () => ({
  useSessionDescendants: (id: string | null) => ({
    data: {
      rows: (children.get(id ?? "") ?? []).map((childId) => ({
        info: { id: childId, title: `Child ${childId}` },
        parentId: id,
        depth: 1,
      })),
      truncated: truncatedRoots.has(id ?? ""),
    },
    isPending: false,
    isError: false,
    refetch: refetchDescendants,
  }),
}));
vi.mock("@/lib/sessionsApi", () => ({ fetchSessionItemsPage: vi.fn() }));

const fetchPage = vi.mocked(fetchSessionItemsPage);

function item(id: string, type: string, fields: Record<string, unknown>): ConversationItem {
  return { id, type, response_id: "response", status: "completed", created_at: 100, ...fields };
}

function openEvent(id: string, path: unknown) {
  return item(id, "resource_event", {
    event_type: "artifact.open_request",
    resource_type: "panel_open",
    resource: { path },
  });
}

function call(callId: string, name: string, args: Record<string, unknown>) {
  return item(`call-${callId}`, "function_call", {
    call_id: callId,
    name,
    arguments: JSON.stringify(args),
  });
}

function output(callId: string, result: string, fields: Record<string, unknown> = {}) {
  return item(`output-${callId}`, "function_call_output", {
    call_id: callId,
    output: result,
    created_at: 101,
    ...fields,
  });
}

beforeEach(() => {
  children.clear();
  truncatedRoots.clear();
  refetchDescendants.mockReset().mockResolvedValue({});
  fetchPage.mockReset().mockResolvedValue({ items: [], hasMore: false });
});

describe("useSessionDocuments", () => {
  it("includes persisted and historical requests even when no viewers received them", async () => {
    fetchPage.mockResolvedValueOnce({
      items: [
        call("live", "open_in_panel", { path: "docs/no-extension" }),
        call("offline", "mcp__omnigent__open_in_panel", { path: "//workspace/report.html" }),
        output("offline", '{"status":"not_delivered","subscribers":0}'),
        call("denied", "open_in_panel", { path: "docs/denied.md" }),
        output("denied", '{"error":"denied"}'),
        openEvent("malformed", "docs/../bad.txt"),
        openEvent("durable", "source/job.py"),
        item("other-event", "resource_event", {
          event_type: "session.resource.created",
          resource_type: "file",
          resource: { path: "notes.md" },
        }),
      ],
      hasMore: false,
    });
    const { result } = renderHook(() => useSessionDocuments("root"));

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.documents).toEqual(
      [
        { path: "source/job.py", itemId: "durable" },
        { path: "/workspace/report.html", itemId: "call-offline" },
        { path: "docs/no-extension", itemId: "call-live" },
      ].map((entry) => ({
        ...entry,
        title: "Session root",
        sessionId: "root",
        source: "open",
        createdAt: 100,
      })),
    );
  });

  it("matches results to calls across pages without mixing sessions", async () => {
    children.set("root", ["child"]);
    fetchPage.mockImplementation(async (id, options) => {
      if (id === "child") {
        return { items: [call("shared", "write", { path: "notes.md" })], hasMore: false };
      }
      if (options?.olderThan) {
        return { items: [call("shared", "Write", { file_path: "notes.md" })], hasMore: false };
      }
      return {
        items: [output("shared", "File created successfully at: notes.md")],
        hasMore: true,
      };
    });
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.documents).toEqual([]);
    expect(result.current.hasMore).toBe(true);

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(fetchPage).toHaveBeenLastCalledWith(
      "root",
      expect.objectContaining({ olderThan: "output-shared" }),
    );
    expect(result.current.documents).toEqual([
      {
        sessionId: "root",
        title: "Session root",
        path: "notes.md",
        itemId: "call-shared",
        source: "write",
        createdAt: 101,
      },
    ]);
    expect(result.current.hasMore).toBe(false);
  });

  it("indexes successful document writes, including a rename destination, and skips other edits", async () => {
    fetchPage.mockResolvedValueOnce({
      items: [
        call("multi", "MultiEdit", { file_path: "docs/notes.md" }),
        output("multi", "Applied 2 edits to docs/notes.md"),
        call("edit", "Edit", { file_path: "docs/notes.txt" }),
        output("edit", "The file docs/notes.txt has been updated"),
        call("pi", "write", { path: "./docs/report.md" }),
        output(
          "pi",
          '{"content":[{"type":"text","text":"Successfully wrote 20 bytes to report.md"}]}',
        ),
        call("mcp", "mcp__omnigent__sys_os_write", { path: "/workspace/table.csv" }),
        output("mcp", '{"bytes_written":0}'),
        call("mcp-edit", "sys_os_edit", { path: "docs/report.rst" }),
        output("mcp-edit", '{"replacements":1}'),
        call("noop", "sys_os_edit", { path: "docs/noop.md" }),
        output("noop", '{"replacements":0}'),
        call("patch", "apply_patch", {
          changes: [
            { path: "docs/old.md", kind: { type: "update", move_path: "docs/new.md" } },
            { path: "docs/local.html", kind: { type: "add" } },
            { path: "docs/deleted.md", kind: { type: "delete" } },
            { path: "docs/unreported.md", kind: { type: "update" } },
          ],
        }),
        output("patch", "update docs/old.md\nadd docs/local.html\ndelete docs/deleted.md"),
        call("patch-applied", "apply_patch", {
          changes: [{ path: "docs/applied.md", kind: { type: "update" } }],
        }),
        output("patch-applied", "File change applied."),
        call("bad-patch", "apply_patch", {
          changes: [{ path: "docs/error.md", kind: { type: "add" } }],
        }),
        output("bad-patch", "add docs/error.md", { is_error: true }),
        call("failure", "Edit", { file_path: "docs/denied.md" }),
        output("failure", "Error: permission denied"),
        call("bad-envelope", "write", { path: "docs/failed.md" }),
        output(
          "bad-envelope",
          '{"is_error":true,"content":[{"type":"text","text":"Successfully wrote 1 bytes to failed.md"}]}',
        ),
        call("async", "Write", { file_path: "docs/running.md" }),
        output("async", "File created successfully at: docs/running.md", { is_async: true }),
        call("build", "Write", { file_path: "dist/index.html" }),
        output("build", "File created successfully at: dist/index.html"),
        call("code", "Write", { file_path: "src/main.ts" }),
        output("code", "File created successfully at: src/main.ts"),
        call("shell", "Bash", { command: "touch docs/shell.md" }),
        output("shell", "File created successfully at: docs/shell.md"),
        item("invalid", "function_call", { name: "Write", call_id: "invalid", arguments: "{" }),
        output("invalid", "File created successfully at: docs/invalid.md"),
      ],
      hasMore: false,
    });
    const { result } = renderHook(() => useSessionDocuments("root"));

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.documents.map((entry) => entry.path).sort()).toEqual(
      [
        "docs/notes.md",
        "docs/notes.txt",
        "docs/report.md",
        "/workspace/table.csv",
        "docs/report.rst",
        "docs/new.md",
        "docs/local.html",
        "docs/applied.md",
      ].sort(),
    );
  });

  it("bounds page requests, prioritizes unseen descendants, and pages successful histories after a 403", async () => {
    children.set("root", ["one", "two", "three", "four", "five", "six", "seven"]);
    fetchPage.mockImplementation(async (id, options) => {
      if (id === "two") throw Object.assign(new Error("Forbidden"), { status: 403 });
      return {
        items: [openEvent(`${id}-${options?.olderThan ? "older" : "newest"}`, "docs/report.md")],
        hasMore: !options?.olderThan,
      };
    });
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(fetchPage.mock.calls.map(([id]) => id)).toEqual(["root", "one", "two", "three"]);
    expect(result.current.isError).toBe(true);
    expect(result.current.documents.map(({ sessionId }) => sessionId)).toEqual([
      "root",
      "one",
      "three",
    ]);

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(fetchPage.mock.calls.slice(4).map(([id]) => id)).toEqual([
      "four",
      "five",
      "six",
      "seven",
    ]);
    expect(result.current.documents).toContainEqual(
      expect.objectContaining({ sessionId: "seven", title: "Child seven" }),
    );

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(fetchPage.mock.calls.slice(8).map(([id, options]) => [id, options?.olderThan])).toEqual([
      ["root", "root-newest"],
      ["one", "one-newest"],
      ["three", "three-newest"],
      ["four", "four-newest"],
    ]);
  });

  it("abandons an old root request and refreshes from the newest page", async () => {
    let resolveOldPage:
      ((page: Awaited<ReturnType<typeof fetchSessionItemsPage>>) => void) | undefined;
    fetchPage
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOldPage = resolve;
          }),
      )
      .mockResolvedValueOnce({ items: [openEvent("new", "docs/new.md")], hasMore: false })
      .mockResolvedValueOnce({ items: [openEvent("fresh", "docs/fresh.md")], hasMore: false });
    const { result, rerender } = renderHook(({ id }) => useSessionDocuments(id), {
      initialProps: { id: "old" },
    });
    await waitFor(() => expect(fetchPage).toHaveBeenCalledTimes(1));
    const oldSignal = fetchPage.mock.calls[0]?.[1]?.signal;

    rerender({ id: "new" });
    await waitFor(() =>
      expect(result.current.documents.map(({ itemId }) => itemId)).toEqual(["new"]),
    );
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => {
      resolveOldPage?.({ items: [openEvent("old", "docs/old.md")], hasMore: false });
    });
    expect(result.current.documents.map(({ itemId }) => itemId)).toEqual(["new"]);

    act(() => result.current.refresh());
    await waitFor(() =>
      expect(result.current.documents.map(({ itemId }) => itemId)).toEqual(["fresh"]),
    );
    expect(refetchDescendants).toHaveBeenCalledTimes(1);
    expect(fetchPage).toHaveBeenLastCalledWith(
      "new",
      expect.objectContaining({ olderThan: undefined }),
    );
  });

  it("rechecks the newest pages for the current and previously read descendant sessions", async () => {
    children.set("root", ["child"]);
    truncatedRoots.add("root");
    const newest = openEvent("head", "docs/head.md");
    const older = openEvent("older", "docs/older.md");
    const childNote = openEvent("child-note", "docs/child.md");
    let refreshing = false;
    fetchPage.mockImplementation(async (id, options) => {
      if (id === "child") {
        return {
          items: refreshing
            ? [childNote, openEvent("child-fresh", "docs/child-fresh.md")]
            : [childNote],
          hasMore: false,
        };
      }
      if (options?.olderThan === "head") return { items: [older], hasMore: true };
      if (options?.olderThan === "older") return { items: [], hasMore: false };
      return {
        items: refreshing ? [newest, openEvent("fresh", "docs/fresh.md")] : [newest],
        hasMore: true,
      };
    });
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isTruncated).toBe(true);
    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.documents).toHaveLength(3));

    refreshing = true;
    act(() => result.current.refreshLatest());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(result.current.documents.map(({ itemId }) => itemId).sort()).toEqual([
      "child-fresh",
      "child-note",
      "fresh",
      "head",
      "older",
    ]);
    expect(fetchPage.mock.calls.slice(3).map(([id, options]) => [id, options?.olderThan])).toEqual([
      ["root", undefined],
      ["child", undefined],
    ]);
    expect(refetchDescendants).not.toHaveBeenCalled();

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.hasMore).toBe(false));
    expect(fetchPage).toHaveBeenLastCalledWith(
      "root",
      expect.objectContaining({ olderThan: "older" }),
    );
  });

  it("can match a new write result to its older call after an overlapping head refresh", async () => {
    const write = call("pending", "Write", { file_path: "docs/report.md" });
    const overlap = item("overlap", "message", { role: "assistant", content: [] });
    const resultItem = output("pending", "File created successfully at: docs/report.md");
    fetchPage
      .mockResolvedValueOnce({ items: [write, overlap], hasMore: false })
      .mockResolvedValueOnce({ items: [overlap, resultItem], hasMore: true })
      .mockResolvedValueOnce({ items: [write], hasMore: false });
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.documents).toEqual([]);

    act(() => result.current.refreshLatest());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    if (result.current.documents.length === 0) {
      expect(result.current.hasMore).toBe(true);
      act(() => result.current.loadMore());
      await waitFor(() => expect(result.current.isFetching).toBe(false));
      expect(fetchPage).toHaveBeenLastCalledWith(
        "root",
        expect.objectContaining({ olderThan: "overlap" }),
      );
    }

    expect(result.current.documents).toEqual([
      expect.objectContaining({ path: "docs/report.md", itemId: write.id, source: "write" }),
    ]);
  });

  it("makes remaining descendant head refreshes reachable after a four-session batch", async () => {
    children.set("root", ["one", "two", "three", "four", "five"]);
    let revision = "old";
    fetchPage.mockImplementation(async (id) => ({
      items: [openEvent(`${id}-${revision}`, `docs/${revision}.md`)],
      hasMore: false,
    }));
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.documents).toHaveLength(6));
    expect(result.current.hasMore).toBe(false);

    revision = "fresh";
    act(() => result.current.refreshLatest());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(fetchPage.mock.calls.slice(6).map(([id]) => id)).toEqual([
      "root",
      "one",
      "two",
      "three",
    ]);
    expect(result.current.hasMore).toBe(true);

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(fetchPage.mock.calls.slice(10).map(([id, options]) => [id, options?.olderThan])).toEqual(
      [
        ["four", undefined],
        ["five", undefined],
      ],
    );
    expect(result.current.documents.map(({ itemId }) => itemId).sort()).toEqual([
      "five-fresh",
      "four-fresh",
      "one-fresh",
      "root-fresh",
      "three-fresh",
      "two-fresh",
    ]);
    expect(result.current.hasMore).toBe(false);
  });

  it("continues from a disjoint refreshed head and deduplicates previously loaded items", async () => {
    const previousHead = openEvent("previous", "docs/previous.md");
    fetchPage
      .mockResolvedValueOnce({ items: [previousHead], hasMore: false })
      .mockResolvedValueOnce({ items: [openEvent("fresh", "docs/fresh.md")], hasMore: true })
      .mockResolvedValueOnce({ items: [previousHead], hasMore: false });
    const { result } = renderHook(() => useSessionDocuments("root"));
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    act(() => result.current.refreshLatest());
    await waitFor(() => expect(result.current.hasMore).toBe(true));
    expect(result.current.documents.map(({ itemId }) => itemId)).toEqual(["fresh", "previous"]);

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.hasMore).toBe(false));
    expect(fetchPage).toHaveBeenLastCalledWith(
      "root",
      expect.objectContaining({ olderThan: "fresh" }),
    );
    expect(result.current.documents.map(({ itemId }) => itemId)).toEqual(["fresh", "previous"]);
  });

  it("disables requests for missing or temporary session ids", () => {
    const { result, rerender } = renderHook(({ id }) => useSessionDocuments(id), {
      initialProps: { id: undefined as string | undefined },
    });
    expect(result.current.isLoading).toBe(false);
    rerender({ id: "temp:pending" });
    act(() => result.current.refresh());
    expect(fetchPage).not.toHaveBeenCalled();
    expect(refetchDescendants).not.toHaveBeenCalled();
  });
});
