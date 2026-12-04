import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import {
  cachedTreeContains,
  childSessionInfoFromWire,
  childSessionsQueryKey,
  fetchChildSessions,
  MAX_TREE_DEPTH,
  useChildSessions,
  usePastChildSessions,
  useDescendantSession,
  type ChildSessionWire,
} from "./useChildSessions";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));

const fetchMock = vi.mocked(authenticatedFetch);

function wrapper({ children }: PropsWithChildren) {
  return (
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {children}
    </QueryClientProvider>
  );
}

function wireChild(id: string, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id,
    title: null,
    tool: null,
    session_name: null,
    current_task_status: null,
    busy: false,
    ...overrides,
  };
}

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => body,
  } as Response;
}

beforeEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
});

describe("childSessionInfoFromWire", () => {
  const SPARSE: ChildSessionWire = {
    id: "conv_child",
    title: "researcher:auth",
    tool: "researcher",
    session_name: "auth",
    current_task_status: null,
    busy: false,
  };

  it("fills in the optional fields an older server leaves out", () => {
    expect(childSessionInfoFromWire(SPARSE)).toEqual({
      ...SPARSE,
      task_summary: null,
      labels: {},
      last_task_error: null,
      last_message_preview: null,
      pending_elicitations_count: 0,
      routed_model: null,
    });
  });

  it("keeps a whole error, drops a partial one, and leaves a descendant's position out", () => {
    const failed = { code: "runner_lost", message: "The runner stopped." };
    const row = { ...SPARSE, last_task_error: failed, parent_session_id: "conv_root", depth: 2 };
    const info = childSessionInfoFromWire(row);
    expect(info.last_task_error).toEqual(failed);
    expect(info).not.toHaveProperty("parent_session_id");
    expect(info).not.toHaveProperty("depth");
    const partial = { code: "runner_lost", message: "" };
    expect(childSessionInfoFromWire({ ...SPARSE, last_task_error: partial }).last_task_error).toBe(
      null,
    );
  });
});

describe("useChildSessions", () => {
  it("does not fetch child sessions for a provisional conversation", () => {
    const { result } = renderHook(() => useChildSessions("temp:pending-create"), { wrapper });

    expect(result.current.children).toEqual([]);
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("follows every page of direct children", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const after = new URL(String(input), "http://test.local").searchParams.get("after");
      const page =
        after === null
          ? { data: [{ id: "conv_new", busy: false }], last_id: "conv_new", has_more: true }
          : { data: [{ id: "conv_old", busy: true }], has_more: false };
      return new Response(JSON.stringify(page));
    });
    const { result } = renderHook(() => useChildSessions("conv_parent"), { wrapper });

    await waitFor(() => expect(result.current.children.map((c) => c.id)).toHaveLength(2));
    expect(result.current.children.map((c) => [c.id, c.busy])).toEqual([
      ["conv_new", false],
      ["conv_old", true],
    ]);
    expect(vi.mocked(authenticatedFetch).mock.calls.map(([input]) => input)).toEqual([
      "/v1/sessions/conv_parent/child_sessions?zone=active&limit=100",
      "/v1/sessions/conv_parent/child_sessions?zone=active&limit=100&after=conv_new",
    ]);
  });

  it("lists the children again once when a later page's cursor goes stale", async () => {
    let stale = true;
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const after = new URL(String(input), "http://test.local").searchParams.get("after");
      if (after === null) {
        return new Response(
          JSON.stringify({
            data: [{ id: "conv_new", busy: false }],
            last_id: "conv_new",
            has_more: true,
          }),
        );
      }
      if (stale) {
        stale = false;
        return new Response('{"error":{"code":"stale_cursor"}}', { status: 400 });
      }
      return new Response(JSON.stringify({ data: [{ id: "conv_old", busy: false }] }));
    });
    const { result } = renderHook(() => useChildSessions("conv_parent"), { wrapper });

    await waitFor(() => expect(result.current.children).toHaveLength(2));
    expect(result.current.children.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
    expect(authenticatedFetch).toHaveBeenCalledTimes(4);
  });
});

describe("cachedTreeContains", () => {
  it("counts a child cached only in the past zone as a tree member", () => {
    const client = new QueryClient();
    client.setQueryData(childSessionsQueryKey("root"), [wireChild("mid")]);
    client.setQueryData([...childSessionsQueryKey("mid"), "past"], {
      pages: [{ data: [wireChild("archived")] }],
    });

    expect(cachedTreeContains(client, "root", "archived", MAX_TREE_DEPTH)).toBe(true);
  });
});

describe("fetchChildSessions", () => {
  it("requests the active zone and follows the cursor to the last page", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({
          object: "list",
          data: [wireChild("c1")],
          has_more: true,
          last_id: "c1",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          object: "list",
          data: [wireChild("c2")],
          has_more: false,
          last_id: "c2",
        }),
      );

    const children = await fetchChildSessions("conv_parent");

    expect(children.map((child) => child.id)).toEqual(["c1", "c2"]);
    const firstUrl = String(fetchMock.mock.calls[0][0]);
    expect(firstUrl).toContain("zone=active");
    expect(firstUrl).toContain("limit=100");
    expect(firstUrl).not.toContain("after=");
    const secondUrl = String(fetchMock.mock.calls[1][0]);
    expect(secondUrl).toContain("after=c1");
  });

  it("maps the effective placement and agent fields", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        object: "list",
        data: [
          wireChild("c1", {
            host_id: "host-1",
            cwd: "/work/rail",
            git_branch: "feature/scc18",
            harness: "codex-native",
            agent_id: "ag_1",
            agent_name: "codex",
            sub_agent_name: "researcher",
            archived: false,
            archived_at: null,
            created_at: 1700000000,
            warm_state: "warm",
          }),
        ],
        has_more: false,
        last_id: "c1",
      }),
    );

    const [row] = await fetchChildSessions("conv_parent");

    expect(row).toMatchObject({
      host_id: "host-1",
      cwd: "/work/rail",
      git_branch: "feature/scc18",
      harness: "codex-native",
      agent_id: "ag_1",
      agent_name: "codex",
      sub_agent_name: "researcher",
      archived: false,
      archived_at: null,
      created_at: 1700000000,
      warm_state: "warm",
    });
  });

  it("throws when a page claims more with a repeated cursor", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [wireChild("c1")],
        has_more: true,
        last_id: "c1",
      }),
    );

    await expect(fetchChildSessions("conv_parent")).rejects.toThrow(/pagination/i);
  });

  it("throws on a cursor cycle instead of paging forever", async () => {
    // Self-contained: the shared fetch mock keeps earlier tests' calls.
    fetchMock.mockReset();
    const cyclePage = (cursor: string) =>
      jsonResponse({
        object: "list",
        data: [wireChild(cursor)],
        has_more: true,
        last_id: cursor,
      });
    fetchMock
      .mockResolvedValueOnce(cyclePage("A"))
      .mockResolvedValueOnce(cyclePage("B"))
      .mockResolvedValueOnce(cyclePage("A"))
      .mockImplementation(() => Promise.resolve(cyclePage("B")));

    await expect(fetchChildSessions("conv_parent")).rejects.toThrow(/pagination/i);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("throws when a page claims more without a cursor", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [wireChild("c1")],
        has_more: true,
        last_id: null,
      }),
    );

    await expect(fetchChildSessions("conv_parent")).rejects.toThrow(/pagination/i);
  });

  it("surfaces a non-OK response as an error", async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
      json: async () => ({}),
    } as Response);

    await expect(fetchChildSessions("conv_parent")).rejects.toThrow("500");
  });
});

describe("usePastChildSessions", () => {
  it("drops native subagent wrappers from the past page request", async () => {
    // Self-contained: the shared fetch mock keeps earlier tests' calls.
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(
      jsonResponse({ object: "list", data: [], has_more: false, last_id: null }),
    );

    renderHook(() => usePastChildSessions("conv_parent", true), { wrapper });

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const url = String(fetchMock.mock.calls[0][0]);
    expect(url).toContain("zone=past");
    // URL-encoded key=value pair for the Claude Task wrapper.
    expect(url).toContain("exclude_label=omnigent.wrapper%3Dclaude-code-native-ui-subagent");
  });
});

describe("useDescendantSession", () => {
  it("fetches the direct-child list when it is not cached", async () => {
    // WHY: a mirrored card can mount before anything loaded the ancestor's
    // child list; the lookup must fetch it rather than stay unlabeled.
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          object: "list",
          data: [
            {
              id: "conv_child",
              title: "researcher:auth",
              task_summary: "Investigate auth flow",
              tool: "researcher",
              session_name: "auth",
              current_task_status: "in_progress",
              busy: true,
            },
          ],
        }),
      ),
    );
    const { result } = renderHook(() => useDescendantSession("conv_parent", "conv_child"), {
      wrapper,
    });

    expect(result.current).toBeNull();
    await waitFor(() => expect(result.current?.task_summary).toBe("Investigate auth flow"));
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/conv_parent/child_sessions?zone=active&limit=100",
    );
  });
});
