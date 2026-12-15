import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useWorktreeStatus, type SessionWorktreeStatus } from "@/hooks/useWorktreeStatus";
import { WorktreeStatusMark } from "./WorktreeStatusMark";

vi.mock("@/hooks/useWorktreeStatus", () => ({ useWorktreeStatus: vi.fn() }));
const hook = vi.mocked(useWorktreeStatus);
const base: SessionWorktreeStatus = {
  own: {
    state: "clean",
    reason: null,
    path: "/opt/work/sample-app/worktrees/ui",
    branch: "feature/ui",
    merged: true,
    merge_target: "main",
    files: [],
  },
  aggregate: { state: "clean", reason: null },
  blockers: [],
  session_count: 1,
};

function show(state: string, overrides: Record<string, unknown> = {}) {
  hook.mockReturnValue({
    supported: true,
    isError: false,
    isFetching: false,
    data: {
      ...base,
      own: { ...base.own, state },
      aggregate: { state, reason: null },
      ...overrides,
    },
  } as unknown as ReturnType<typeof useWorktreeStatus>);
  return render(
    <TooltipProvider delayDuration={0}>
      <a href="/sessions/one">
        <WorktreeStatusMark sessionId="one" />
      </a>
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  hook.mockReset();
});

describe("WorktreeStatusMark", () => {
  it.each([
    ["clean", "Clean or rebuildable worktree", "text-success"],
    ["local", "Worktree has local files", "text-warning"],
    ["dirty", "Worktree has uncommitted changes", "text-destructive"],
    ["unknown", "Worktree status unknown", "text-muted-foreground"],
    ["protected", "Worktree kept by rule", "text-foreground"],
    ["shared", "Worktree shared with another session", "text-foreground"],
    ["removed", "Worktree removed", "opacity-45"],
  ])("shows %s as an accessible 14px tree in a 20px slot", (state, label, color) => {
    show(state);
    const mark = screen.getByRole("img", { name: label });
    expect(mark).toHaveAttribute("data-worktree-state", state);
    expect(mark).toHaveClass("size-5", "shrink-0", color);
    expect(mark.querySelector("svg")).toHaveAttribute("width", "14");
    expect(mark.querySelector("svg")).toHaveAttribute("height", "14");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("uses dashed branches and hollow terminals for an unknown read", () => {
    show("unknown");
    const svg = screen.getByTestId("worktree-tree-glyph");
    expect(svg.querySelector("path")?.getAttribute("stroke-dasharray")).toBe("2.4 2");
    expect(svg.querySelectorAll('rect[fill="none"]')).toHaveLength(4);
  });

  it("distinguishes rule-kept worktrees with the short bar", () => {
    show("protected");
    expect(
      screen.getByTestId("worktree-tree-glyph").querySelector('path[d="M4.5 20.5h7"]'),
    ).toBeInTheDocument();
  });

  it("hides none, unsupported, and absent sessions", () => {
    const { rerender } = show("none");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    hook.mockReturnValue({ supported: false } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" />
      </TooltipProvider>,
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId={null} />
      </TooltipProvider>,
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("keeps parent's own state and lists only two relevant children without root duplication", async () => {
    show("protected", {
      own: { ...base.own, state: "protected", reason: "project entry" },
      aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
      blockers: [
        { session_id: "one", title: "Parent", state: "protected", reason: "project entry" },
        { session_id: "past", title: "Past child", state: "dirty", reason: "Untracked notes" },
        { session_id: "second", title: "Second child", state: "local", reason: "local files" },
        { session_id: "third", title: "Third child", state: "unknown", reason: "offline" },
      ],
      session_count: 4,
    });
    const mark = screen.getByRole("img", {
      name: "Worktree kept by rule; 3 child worktrees need attention",
    });
    expect(mark).toHaveTextContent(/^$/);
    fireEvent.focus(mark);
    expect(await screen.findByText("Worktree kept by rule · kept on archive")).toBeInTheDocument();
    expect(
      await screen.findByText(/Past child: Worktree has uncommitted changes/),
    ).not.toHaveTextContent("Untracked notes");
    expect(screen.getByText("1 more child worktrees")).toBeInTheDocument();
    expect(screen.queryByText(/Third child/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Parent:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Branch:/)).not.toBeInTheDocument();
    expect(mark.closest("a")).toHaveAttribute("href", "/sessions/one");
  });

  it("falls back to unknown on errors or initial fetch, without flashing unknown during background refetches", () => {
    hook.mockReturnValue({
      supported: true,
      isError: true,
      isFetching: false,
      data: base,
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    const { rerender } = render(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" />
      </TooltipProvider>,
    );
    expect(hook).toHaveBeenCalledWith("one", {
      enabled: true,
      keepPreviousWhileFetching: true,
    });
    expect(screen.getByRole("img")).toHaveAttribute("data-worktree-state", "unknown");
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: true,
      data: undefined,
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" />
      </TooltipProvider>,
    );
    expect(screen.getByRole("img")).toHaveAttribute("data-worktree-state", "unknown");
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: true,
      data: base,
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" />
      </TooltipProvider>,
    );
    expect(screen.getByRole("img")).toHaveAttribute("data-worktree-state", "clean");
  });

  it("still signals a child problem when the parent has no worktree", () => {
    show("none", {
      blockers: [{ session_id: "child", title: "Child", state: "dirty", reason: "source changes" }],
    });
    expect(
      screen.getByRole("img", { name: "No worktree; 1 child worktrees need attention" }),
    ).toHaveTextContent(/^$/);
  });

  it("forwards enabled=false to useWorktreeStatus and renders nothing while deferred", () => {
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: undefined,
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    render(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" enabled={false} />
      </TooltipProvider>,
    );
    expect(hook).toHaveBeenCalledWith("one", {
      enabled: false,
      keepPreviousWhileFetching: true,
    });
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it.each(["clean", "local", "protected", "shared", "removed", "none", "unknown"] as const)(
    "hides %s in sidebar variant unless a descendant blocker is dirty",
    (state) => {
      hook.mockReturnValue({
        supported: true,
        isError: false,
        isFetching: false,
        data: {
          ...base,
          own: { ...base.own, state },
          aggregate: { state, reason: null },
          blockers: [
            { session_id: "child", title: "Local child", state: "local", reason: "local" },
          ],
        },
      } as unknown as ReturnType<typeof useWorktreeStatus>);
      render(
        <TooltipProvider>
          <WorktreeStatusMark sessionId="one" variant="sidebar" />
        </TooltipProvider>,
      );
      expect(screen.queryByRole("img")).not.toBeInTheDocument();
    },
  );

  it("hides sidebar variant on error or uncached initial fetch, and holds red dirty across refetch", () => {
    hook.mockReturnValue({
      supported: true,
      isError: true,
      isFetching: false,
      data: { ...base, own: { ...base.own, state: "dirty" } },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    const { rerender } = render(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();

    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: true,
      data: undefined,
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();

    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: true,
      data: {
        ...base,
        own: { ...base.own, state: "dirty" },
        aggregate: { state: "dirty", reason: null },
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    const mark = screen.getByRole("img", { name: "Worktree has uncommitted changes" });
    expect(mark).toHaveAttribute("data-worktree-state", "dirty");
    expect(mark).toHaveClass("text-destructive");
  });

  it("shows red dirty in sidebar variant when a child blocker is dirty and omits non-dirty child blockers", async () => {
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "protected", reason: "project entry" },
        aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
        blockers: [
          {
            session_id: "child-local",
            title: "Local child",
            state: "local",
            reason: "local files",
          },
          {
            session_id: "child-dirty",
            title: "Dirty child",
            state: "dirty",
            reason: "Untracked notes",
          },
        ],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    render(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    const mark = screen.getByRole("img", {
      name: "Child worktree has uncommitted changes",
    });
    expect(mark).toHaveAttribute("data-worktree-state", "dirty");
    expect(mark).toHaveClass("text-destructive");
    fireEvent.focus(mark);
    expect(
      await screen.findByText("Child worktree has uncommitted changes · kept on archive"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/Dirty child: Worktree has uncommitted changes/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Local child/)).not.toBeInTheDocument();
  });

  it("announces child uncommitted changes instead of parent local-files warning in sidebar variant", async () => {
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "local", reason: "other ignored local files" },
        aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
        blockers: [
          {
            session_id: "child-dirty-1",
            title: "Dirty child 1",
            state: "dirty",
            reason: "uncommitted source files",
          },
        ],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    const { rerender } = render(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    const single = screen.getByRole("img", { name: "Child worktree has uncommitted changes" });
    expect(single).toHaveAttribute("data-worktree-state", "dirty");
    fireEvent.focus(single);
    expect(
      await screen.findByText("Child worktree has uncommitted changes · kept on archive"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Worktree has local files/)).not.toBeInTheDocument();
    expect(screen.queryByText(/follows archive setting/)).not.toBeInTheDocument();

    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "local", reason: "other ignored local files" },
        aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
        blockers: [
          { session_id: "c1", title: "Dirty 1", state: "dirty", reason: "source" },
          { session_id: "c2", title: "Dirty 2", state: "dirty", reason: "source" },
        ],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(
      screen.getByRole("img", { name: "2 child worktrees have uncommitted changes" }),
    ).toHaveAttribute("data-worktree-state", "dirty");

    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "dirty", reason: "uncommitted source files" },
        aggregate: { state: "dirty", reason: "uncommitted source files" },
        blockers: [{ session_id: "c1", title: "Dirty 1", state: "dirty", reason: "source" }],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(
      screen.getByRole("img", {
        name: "Worktree has uncommitted changes; 1 child worktrees need attention",
      }),
    ).toHaveAttribute("data-worktree-state", "dirty");
  });

  it("hides active dirty child blockers in sidebar variant while keeping inactive blockers", () => {
    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "clean", reason: null },
        aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
        blockers: [
          {
            session_id: "c-active",
            title: "Running child",
            state: "dirty",
            reason: "uncommitted source files",
            active: true,
          },
        ],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    const { rerender } = render(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();

    hook.mockReturnValue({
      supported: true,
      isError: false,
      isFetching: false,
      data: {
        ...base,
        own: { ...base.own, state: "clean", reason: null },
        aggregate: { state: "dirty", reason: "descendant worktree needs attention" },
        blockers: [
          {
            session_id: "c-active",
            title: "Running child",
            state: "dirty",
            reason: "uncommitted source files",
            active: true,
          },
          {
            session_id: "c-stopped",
            title: "Stopped child",
            state: "dirty",
            reason: "uncommitted source files",
            active: false,
          },
        ],
      },
    } as unknown as ReturnType<typeof useWorktreeStatus>);
    rerender(
      <TooltipProvider delayDuration={0}>
        <WorktreeStatusMark sessionId="one" variant="sidebar" />
      </TooltipProvider>,
    );
    expect(
      screen.getByRole("img", { name: "Child worktree has uncommitted changes" }),
    ).toHaveAttribute("data-worktree-state", "dirty");
  });
});
