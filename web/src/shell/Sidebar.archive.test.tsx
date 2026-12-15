import type { ComponentProps } from "react";
import { conversationPage } from "@/test/sidebarMockHelpers";
import type * as WorktreeStatusMarkModule from "@/components/WorktreeStatusMark";
import type * as UseWorktreeStatusModule from "@/hooks/useWorktreeStatus";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Archiving from a row sends only the PATCH (the server stops the runner) and
// the row leaves optimistically, except the open session's (Sidebar.openSession.test.tsx).
// Settings unarchive: SettingsPage.test.tsx; cache overlays: useConversations.test.ts.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import * as identity from "@/lib/identity";
import { ARCHIVE_SESSION_ACTION_EVENT } from "@/hooks/useSessionPollingHotkeys";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";

// Controllable archive + stop mutations, declared via vi.hoisted so the
// vi.mock factory can reference them.
const mocks = vi.hoisted(() => ({
  archive: { mutate: vi.fn(), mutateAsync: vi.fn() },
  bulkArchive: { mutate: vi.fn() },
  stop: { mutate: vi.fn() },
  preference: vi.fn(),
  savePreference: vi.fn(),
  status: vi.fn(),
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useArchiveConversation: () => mocks.archive,
    useBulkArchiveConversations: () => mocks.bulkArchive,
    useStopSession: () => mocks.stop,
  };
});

const useRealWorktreeMark = vi.hoisted(() => ({ current: false }));

vi.mock("@/components/WorktreeStatusMark", async (original) => {
  const actual = await original<typeof WorktreeStatusMarkModule>();
  return {
    ...actual,
    WorktreeStatusMark: (
      props: ComponentProps<typeof WorktreeStatusMarkModule.WorktreeStatusMark>,
    ) => (useRealWorktreeMark.current ? <actual.WorktreeStatusMark {...props} /> : null),
  };
});
vi.mock("@/lib/archiveWorktreePreferences", () => ({
  fetchArchiveWorktreePreference: mocks.preference,
  saveArchiveWorktreePreference: mocks.savePreference,
}));
vi.mock("@/hooks/useWorktreeStatus", async (original) => {
  const actual = await original<typeof UseWorktreeStatusModule>();
  return {
    ...actual,
    fetchSessionWorktreeStatus: mocks.status,
    useWorktreeStatus: (
      sessionId: string | null | undefined,
      options?: Parameters<typeof UseWorktreeStatusModule.useWorktreeStatus>[1],
    ) =>
      useRealWorktreeMark.current
        ? actual.useWorktreeStatus(sessionId, options)
        : { data: null, supported: false, isError: false, isFetching: false },
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import {
  useWorktreeStatus,
  WORKTREE_LIST_POLL_MS,
  worktreeStatusQueryKey,
} from "@/hooks/useWorktreeStatus";
import { Toaster } from "@/components/ui/sonner";
import { useChatStore } from "@/store/chatStore";
import { useRecentSessionSwitchStore } from "@/hooks/useRecentSessionSwitch";
import { isSidebarWorktreeEligible, Sidebar } from "./Sidebar";
import { resetArchiveNavigationForTests } from "./sessionCommands/archiveNavigation";

const useConvMock = vi.mocked(useConversations);

// Owner (permission_level null) → archivable.
const CONV: Conversation = {
  id: "conv_1",
  object: "conversation",
  title: "My Session",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_000,
  labels: { "omnigent.wrapper": "claude-code-native-ui" },
  permission_level: null,
  status: "idle",
};

function mockConversations(conversations: Conversation[]) {
  const result = conversationPage(conversations);
  useConvMock.mockImplementation(() => result);
}

const CLEANUP_SERVER: ServerInfo = { ...FALLBACK_SERVER_INFO, worktree_status: true };

function LocationProbe() {
  return <output data-testid="archive-location">{useLocation().pathname}</output>;
}

function renderSidebar(serverInfo: ServerInfo = FALLBACK_SERVER_INFO, route = "/") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider info={serverInfo}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={[route]}>
              <Routes>
                <Route
                  path="/c/:conversationId"
                  element={<Sidebar open={true} onClose={vi.fn()} />}
                />
                <Route path="*" element={<Sidebar open={true} onClose={vi.fn()} />} />
              </Routes>
              <LocationProbe />
              <Toaster />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

/** Open the row's action dropdown and click the archive/unarchive item. */
function clickArchive() {
  // Radix DropdownMenu opens on pointerdown, not click.
  fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
  fireEvent.click(screen.getByTestId("archive-conversation"));
}

beforeEach(() => {
  mocks.archive.mutate.mockReset();
  mocks.archive.mutateAsync.mockReset().mockResolvedValue({});
  mocks.bulkArchive.mutate.mockReset();
  mocks.stop.mutate.mockReset();
  mocks.preference.mockReset().mockResolvedValue({
    mode: "green_only",
    ask_before_archive: true,
    rebuildable_paths: ["node_modules/"],
  });
  mocks.savePreference.mockReset().mockResolvedValue(undefined);
  mocks.status.mockReset().mockResolvedValue({
    own: { state: "clean", reason: "clean worktree", path: "/opt/work/sample-app/feature-x" },
    aggregate: { state: "clean", reason: null },
    blockers: [],
    session_count: 1,
  });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  useRealWorktreeMark.current = false;
  vi.restoreAllMocks();
});

describe("archive flow", () => {
  it("archives with a single PATCH and no client-side stop", () => {
    mockConversations([CONV]);
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    expect(screen.getAllByTestId("archive-conversation")).toHaveLength(1);
    expect(screen.queryByTestId("archive-keep-worktree")).toBeNull();
    fireEvent.click(screen.getByTestId("archive-conversation"));

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    // Just the flag — the optimistic overlay + error reconcile live in the
    // hook, and the toast fires synchronously (not in a mutate callback, which
    // wouldn't fire once the optimistic overlay unmounts the row).
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      keepWorktree: false,
    });
    // The server owns the stop. A client stop here would race it against
    // the same runner and put its timeouts in front of the flag flip.
    expect(mocks.stop.mutate).not.toHaveBeenCalled();
  });

  it("opens worktree details for a session without a recorded branch", async () => {
    mockConversations([CONV]);
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("worktree-details"));

    expect(await screen.findByTestId("worktree-details-dialog")).toBeInTheDocument();
    expect(
      screen.getByText("Worktree details are unavailable on this server."),
    ).toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("does not show an 'Archiving…' status row — the row leaves optimistically", () => {
    // No spinner: the cached `archived` flag flips in onMutate and the row
    // unmounts, like delete. (The mocked mutate doesn't model the overlay, so
    // the interactive row is still here — the point is only that no status row
    // replaced it.)
    mockConversations([CONV]);
    renderSidebar();
    clickArchive();

    expect(screen.queryByTestId("conversation-archiving")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
  });

  it("shows an Undo toast (with a View archived action) on archive", async () => {
    mockConversations([CONV]);
    renderSidebar();
    clickArchive();

    // The toast fires synchronously on click (the row is about to unmount, so
    // it can't wait for a mutate callback) — no need to drive onSuccess.
    // Singular copy for one session — never "session(s)".
    expect(await screen.findByText("Archived 1 session")).toBeInTheDocument();
    expect(screen.queryByText(/session\(s\)/)).not.toBeInTheDocument();
    // Undo and the View archived pointer are the toast's two actions.
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "View archived" })).toBeInTheDocument();
  });

  it("archives from the row's quick-archive hover button", () => {
    mockConversations([CONV]);
    renderSidebar();

    fireEvent.click(screen.getByTestId("quick-archive-conversation"));

    // Same single-PATCH contract as the kebab item, just a different affordance.
    // An idle session skips the running-session confirmation.
    expect(screen.queryByTestId("archive-running-dialog")).not.toBeInTheDocument();
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      keepWorktree: false,
    });
    expect(mocks.stop.mutate).not.toHaveBeenCalled();
  });

  it("unarchives from the quick button on an archived row", () => {
    // Archived rows render under the "Archived sessions" filter; the quick
    // button flips to its unarchive affordance there.
    mockConversations([{ ...CONV, archived: true }]);
    renderSidebar();
    // Radix menu opens on pointerdown; pick the Archived filter.
    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0 });
    fireEvent.click(screen.getByTestId("session-filter-archived"));

    fireEvent.click(screen.getByTestId("quick-archive-conversation"));

    expect(mocks.archive.mutate).toHaveBeenCalledWith({ id: "conv_1", archived: false });
  });
});

describe("worktree archive choice", () => {
  const WORKTREE_CONV: Conversation = {
    ...CONV,
    git_branch: "feature/x",
    worktree: "/opt/work/sample-app/feature-x",
  };

  it("routes keyboard archive through cancellation and a one-time tier", async () => {
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER, "/c/conv_1");
    act(() => window.dispatchEvent(new Event(ARCHIVE_SESSION_ACTION_EVENT)));
    await screen.findByTestId("archive-worktree-dialog");
    expect(mocks.archive.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByTestId("archive-worktree-dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId("archive-location")).toHaveTextContent("/c/conv_1");
    act(() => window.dispatchEvent(new Event(ARCHIVE_SESSION_ACTION_EVENT)));
    await screen.findByTestId("archive-worktree-dialog");
    fireEvent.click(screen.getByRole("radio", { name: /Remove clean and ignored/ }));
    fireEvent.click(screen.getByTestId("archive-worktree-confirm"));
    await waitFor(() =>
      expect(mocks.archive.mutateAsync).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: false,
        worktreeArchiveMode: "yellow_too",
      }),
    );
    expect(mocks.savePreference).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByTestId("archive-location")).toHaveTextContent(/^\/$/));
  });

  it("offers the first prompt even when the global default keeps every worktree", async () => {
    mocks.preference.mockResolvedValue({
      mode: "never",
      ask_before_archive: true,
      rebuildable_paths: ["node_modules/"],
    });
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await screen.findByTestId("archive-worktree-dialog");
    expect(screen.getByRole("radio", { name: /Keep all/ })).toBeChecked();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("archive-worktree-confirm"));
    await waitFor(() =>
      expect(mocks.archive.mutate).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: false,
        worktreeArchiveMode: "never",
      }),
    );
  });

  it("saves the selected tier only when Don't ask again is checked", async () => {
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await screen.findByTestId("archive-worktree-dialog");
    fireEvent.click(screen.getByRole("radio", { name: /Remove clean and ignored/ }));
    fireEvent.click(screen.getByTestId("archive-worktree-remember"));
    fireEvent.click(screen.getByTestId("archive-worktree-confirm"));
    await waitFor(() =>
      expect(mocks.savePreference).toHaveBeenCalledWith({
        mode: "yellow_too",
        ask_before_archive: false,
        rebuildable_paths: ["node_modules/"],
      }),
    );
    await waitFor(() =>
      expect(mocks.archive.mutate).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: false,
        worktreeArchiveMode: "yellow_too",
      }),
    );
  });

  it("cancels without archiving when the prompt is dismissed", async () => {
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    const dialog = await screen.findByTestId("archive-worktree-dialog");
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("archives without a prompt when Ask before archiving is off", async () => {
    mocks.preference.mockResolvedValue({
      mode: "never",
      ask_before_archive: false,
      rebuildable_paths: ["node_modules/"],
    });
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await waitFor(() =>
      expect(mocks.archive.mutate).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: false,
      }),
    );
    expect(screen.queryByTestId("archive-worktree-dialog")).not.toBeInTheDocument();
  });

  it("retains trees if preferences cannot be read", async () => {
    mocks.preference.mockRejectedValue(new Error("offline"));
    mockConversations([WORKTREE_CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await waitFor(() =>
      expect(mocks.archive.mutate).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: true,
      }),
    );
  });

  it("offers the prompt for recorded worktrees even when the branch is absent", async () => {
    mockConversations([{ ...WORKTREE_CONV, git_branch: null }]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await screen.findByTestId("archive-worktree-dialog");
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("skips the prompt for old sessions without a bound worktree", async () => {
    mocks.status.mockResolvedValue({ own: { state: "none" }, worktrees: [] });
    mockConversations([CONV]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();
    await waitFor(() =>
      expect(mocks.archive.mutate).toHaveBeenCalledWith({
        id: "conv_1",
        archived: true,
        keepWorktree: false,
      }),
    );
    expect(mocks.status).toHaveBeenCalledWith("conv_1", true);
  });
});

describe("archive running-session prompt", () => {
  const RUNNING_CONV: Conversation = { ...CONV, status: "running" };

  it("asks before archiving a running session from the quick button, and Cancel keeps it", async () => {
    mockConversations([RUNNING_CONV]);
    renderSidebar();
    fireEvent.click(screen.getByTestId("quick-archive-conversation"));

    const dialog = await screen.findByTestId("archive-running-dialog");
    expect(dialog).toHaveTextContent("Archive running session?");
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("archive-running-cancel"));

    expect(screen.queryByTestId("archive-running-dialog")).not.toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
  });

  it("archives a running session from the row menu once confirmed", async () => {
    mockConversations([RUNNING_CONV]);
    renderSidebar();
    clickArchive();

    await screen.findByTestId("archive-running-dialog");
    fireEvent.click(screen.getByTestId("archive-running-confirm"));

    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      keepWorktree: false,
    });
    expect(await screen.findByText("Archived 1 session")).toBeInTheDocument();
  });

  it("cancels the archive when the running prompt is dismissed", async () => {
    mockConversations([RUNNING_CONV]);
    renderSidebar();
    clickArchive();

    const dialog = await screen.findByTestId("archive-running-dialog");
    fireEvent.keyDown(dialog, { key: "Escape" });

    expect(screen.queryByTestId("archive-running-dialog")).not.toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("continues to the worktree prompt after confirming a running worktree session", async () => {
    mockConversations([{ ...RUNNING_CONV, git_branch: "feature/x" }]);
    renderSidebar(CLEANUP_SERVER);
    clickArchive();

    fireEvent.click(await screen.findByTestId("archive-running-confirm"));
    await screen.findByTestId("archive-worktree-dialog");
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("archive-worktree-confirm"));

    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      keepWorktree: false,
      worktreeArchiveMode: "green_only",
    });
  });

  it("asks once for a bulk archive that includes a running session", async () => {
    mockConversations([
      { ...CONV, id: "conv_idle", title: "Idle Session" },
      { ...RUNNING_CONV, id: "conv_busy", title: "Busy Session" },
    ]);
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
    fireEvent.click(screen.getByRole("link", { name: /Idle Session/ }));
    fireEvent.click(screen.getByRole("link", { name: /Busy Session/ }));
    fireEvent.click(screen.getByTestId("bulk-archive"));

    const dialog = await screen.findByTestId("archive-running-dialog");
    expect(dialog).toHaveTextContent("Archive a running session?");
    expect(dialog).toHaveTextContent("1 of the 2 sessions you're archiving has an agent");
    expect(mocks.bulkArchive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("archive-running-confirm"));

    expect(mocks.bulkArchive.mutate).toHaveBeenCalledTimes(1);
    const [{ ids, archived }] = mocks.bulkArchive.mutate.mock.calls[0];
    expect(archived).toBe(true);
    expect([...ids].sort()).toEqual(["conv_busy", "conv_idle"]);
  });
});

describe("archiving the open session", () => {
  const SESSIONS = [
    { ...CONV, id: "conv_a", title: "Alpha" },
    { ...CONV, id: "conv_b", title: "Bravo" },
    { ...CONV, id: "conv_c", title: "Charlie" },
  ];
  const QUICK_PICK: ServerInfo = {
    ...FALLBACK_SERVER_INFO,
    features: { quick_pick_palette: true },
  };

  function ArchiveLocationProbe() {
    const { pathname, search } = useLocation();
    return <output data-testid="location">{pathname + search}</output>;
  }

  // On a session route, so the sidebar knows which session is open.
  function renderOnSession(
    sessionId: string,
    {
      info = FALLBACK_SERVER_INFO,
      parentOf = {},
    }: { info?: ServerInfo; parentOf?: Record<string, string> } = {},
  ) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    for (const [childId, parentSessionId] of Object.entries(parentOf)) {
      qc.setQueryData(["session", childId], { parentSessionId });
    }
    render(
      <QueryClientProvider client={qc}>
        <CapabilitiesProvider info={info}>
          <SidebarDataProvider>
            <TooltipProvider>
              <MemoryRouter initialEntries={[`/c/${sessionId}`]}>
                <Routes>
                  <Route path="/c/:conversationId" element={<Sidebar open onClose={vi.fn()} />} />
                </Routes>
                <ArchiveLocationProbe />
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  /** The recent-session host's registration, as quick_pick_palette mounts it. */
  function registerRecentSessions(history: string[]) {
    useRecentSessionSwitchStore.setState({
      history,
      readLiveSessionIds: () => new Set(SESSIONS.map((session) => session.id)),
      sessionsKnown: true,
      sessionsFailed: false,
    });
  }

  const location = () => screen.getByTestId("location").textContent;
  const openRowMenu = (title: string) => {
    const row = screen.getByRole("link", { name: new RegExp(title) }).closest("li")!;
    fireEvent.pointerDown(within(row).getByTestId("conversation-actions"), { button: 0 });
  };

  afterEach(() => {
    resetArchiveNavigationForTests();
    useRecentSessionSwitchStore.setState({
      history: [],
      readLiveSessionIds: null,
      sessionsKnown: false,
      sessionsFailed: false,
    });
  });

  it("opens the session visited before it from the row menu, as ⌃[ would", () => {
    mockConversations(SESSIONS);
    registerRecentSessions(["conv_b", "conv_c", "conv_a"]);
    renderOnSession("conv_b", { info: QUICK_PICK });
    openRowMenu("Bravo");
    fireEvent.click(screen.getByTestId("archive-conversation"));

    expect(mocks.archive.mutate).toHaveBeenCalledWith(
      expect.objectContaining({ id: "conv_b", archived: true }),
    );
    expect(location()).toBe("/c/conv_c");
  });

  it("opens the most recent session not being archived after a bulk archive", () => {
    mockConversations(SESSIONS);
    registerRecentSessions(["conv_b", "conv_c", "conv_a"]);
    renderOnSession("conv_b", { info: QUICK_PICK });
    fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
    fireEvent.click(screen.getByRole("link", { name: /Bravo/ }));
    fireEvent.click(screen.getByRole("link", { name: /Charlie/ }));
    fireEvent.click(screen.getByTestId("bulk-archive"));

    expect(mocks.bulkArchive.mutate).toHaveBeenCalledTimes(1);
    const { ids } = mocks.bulkArchive.mutate.mock.calls[0][0];
    expect([...ids].sort()).toEqual(["conv_b", "conv_c"]);
    expect(location()).toBe("/c/conv_a");
  });

  it("starts New session in the project of the archived parent the open sub-agent leaves with", () => {
    const inProject = (session: Conversation, project: string) => ({
      ...session,
      labels: { ...session.labels, omni_project: project },
    });
    const [alpha, bravo] = SESSIONS;
    mockConversations([inProject(alpha, "Ops"), inProject(bravo, "Payments")]);
    useRecentSessionSwitchStore.setState({
      history: ["conv_child", "conv_a", "conv_b"],
      readLiveSessionIds: () => new Set(["conv_a", "conv_b"]),
      sessionsKnown: true,
      sessionsFailed: false,
    });
    renderOnSession("conv_child", { info: QUICK_PICK, parentOf: { conv_child: "conv_a" } });
    fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
    fireEvent.click(screen.getByRole("link", { name: /Alpha/ }));
    fireEvent.click(screen.getByRole("link", { name: /Bravo/ }));
    fireEvent.click(screen.getByTestId("bulk-archive"));

    // Nothing live is left to open, so New session opens in Alpha's project, not Bravo's.
    expect(location()).toBe("/?project=Ops");
  });

  it("leaves a sub-agent's view with its bulk-archived parent only with quick_pick_palette", () => {
    const bulkArchiveFrom = (info: ServerInfo) => {
      renderOnSession("conv_child", { info, parentOf: { conv_child: "conv_b" } });
      fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
      fireEvent.click(screen.getByRole("link", { name: /Bravo/ }));
      fireEvent.click(screen.getByTestId("bulk-archive"));
      const landed = location();
      cleanup();
      return landed;
    };
    mockConversations(SESSIONS);
    registerRecentSessions(["conv_child", "conv_b", "conv_c", "conv_a"]);
    // Without the flag the selection bar leaves only the archived session's own view, as before.
    expect(bulkArchiveFrom(FALLBACK_SERVER_INFO)).toBe("/c/conv_child");
    expect(
      bulkArchiveFrom({ ...FALLBACK_SERVER_INFO, features: { quick_pick_palette: true } }),
    ).toBe("/c/conv_c");
  });

  it("goes home, as before, without quick_pick_palette's recent-session host", () => {
    mockConversations(SESSIONS);
    renderOnSession("conv_b");
    openRowMenu("Bravo");
    fireEvent.click(screen.getByTestId("archive-conversation"));

    expect(mocks.archive.mutate).toHaveBeenCalled();
    expect(location()).toBe("/");
  });
});

describe("session row quick actions setting", () => {
  it("keeps Pin and Archive in the row menu only when the quick buttons are turned off", () => {
    localStorage.setItem("omnigent:session-row-quick-actions", "false");
    mockConversations([CONV]);
    renderSidebar();

    expect(screen.queryByTestId("quick-pin-conversation")).not.toBeInTheDocument();
    expect(screen.queryByTestId("quick-archive-conversation")).not.toBeInTheDocument();
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    expect(screen.getByTestId("archive-conversation")).toBeInTheDocument();
    // Desktop hides the menu's Pin only while the hover button stands in for it.
    expect(screen.getByTestId("pin-conversation")).not.toHaveClass("md:hidden");
  });
});

describe("sidebar worktree status deferral", () => {
  it("defers real row worktree-status HTTP requests until paint, resets synchronously on switch, and keeps sibling enabled observers working", async () => {
    vi.useFakeTimers();
    useRealWorktreeMark.current = true;
    const prevState = useChatStore.getState();
    const requestedUrls: string[] = [];
    const worktreeResponse = {
      own: {
        state: "clean",
        reason: null,
        path: "/opt/work/sample-app/feature-x",
        branch: "feature/x",
        merged: false,
        merge_target: "main",
        files: [],
      },
      aggregate: { state: "clean", reason: null },
      blockers: [],
      session_count: 1,
    };
    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/worktree-status")) {
          requestedUrls.push(url);
          return Promise.resolve(
            new Response(JSON.stringify(worktreeResponse), {
              status: 200,
              headers: { "content-type": "application/json" },
            }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      });

    const conv2: Conversation = { ...CONV, id: "conv_2", title: "Second Session" };
    const conv3: Conversation = { ...CONV, id: "conv_3", title: "Third Session" };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let navigateTo!: (to: string) => void;
    function RouteDriver() {
      navigateTo = useNavigate();
      return null;
    }
    function LiveObserver({ sessionId }: { sessionId: string }) {
      const status = useWorktreeStatus(sessionId, { enabled: true });
      return (
        <output data-testid="live-worktree-observer">
          {status.isError ? "error" : (status.data?.own.state ?? "pending")}
        </output>
      );
    }

    try {
      useChatStore.setState({ conversationId: null, loadingConversation: false });
      mockConversations([CONV, conv2]);
      const renderTree = () => (
        <QueryClientProvider client={qc}>
          <CapabilitiesProvider info={CLEANUP_SERVER}>
            <SidebarDataProvider>
              <TooltipProvider>
                <MemoryRouter initialEntries={["/c/conv_1"]}>
                  <Routes>
                    <Route
                      path="/c/:conversationId"
                      element={<Sidebar open={true} onClose={vi.fn()} />}
                    />
                    <Route path="*" element={<Sidebar open={true} onClose={vi.fn()} />} />
                  </Routes>
                  <RouteDriver />
                  <LiveObserver sessionId="conv_1" />
                </MemoryRouter>
              </TooltipProvider>
            </SidebarDataProvider>
          </CapabilitiesProvider>
        </QueryClientProvider>
      );
      const { rerender } = render(renderTree());

      // Flush TanStack Query notifications + microtasks without advancing the 16 ms rAF boundary.
      const flushZero = async () => {
        await vi.advanceTimersByTimeAsync(0);
      };
      await act(flushZero);
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_1/worktree-status")),
      ).toHaveLength(1);
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_2/worktree-status")),
      ).toHaveLength(0);
      expect(screen.getByTestId("live-worktree-observer")).toHaveTextContent("clean");

      // Invalidating while Sidebar's deferred observer shares conv_1's key must keep LiveObserver working.
      await act(async () => {
        await qc.invalidateQueries({ queryKey: ["session-worktree-status"] });
        await flushZero();
      });
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_1/worktree-status")),
      ).toHaveLength(2);
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_2/worktree-status")),
      ).toHaveLength(0);
      expect(screen.getByTestId("live-worktree-observer")).toHaveTextContent("clean");

      // Hydrate conv_1 -> still deferred until post-paint frame + task.
      act(() => {
        useChatStore.setState({ conversationId: "conv_1", loadingConversation: false });
      });
      await act(flushZero);
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_2/worktree-status")),
      ).toHaveLength(0);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_2/worktree-status")),
      ).toHaveLength(1);

      // Switch from an already-hydrated session (conv_1) to conv_2 with a fresh uncached row (conv_3):
      // the very first hydrating commit must NOT fire conv_3's worktree-status request.
      mockConversations([CONV, conv2, conv3]);
      await act(async () => {
        useChatStore.setState({ conversationId: "conv_2", loadingConversation: true });
        navigateTo("/c/conv_2");
        rerender(renderTree());
        await flushZero();
      });
      expect(screen.getByText("Third Session")).toBeInTheDocument();
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_3/worktree-status")),
      ).toHaveLength(0);

      // Even advancing timers while conv_2 is still hydrating keeps conv_3 deferred.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_3/worktree-status")),
      ).toHaveLength(0);

      // Once conv_2 finishes hydrating and paints, conv_3 polls.
      act(() => {
        useChatStore.setState({ conversationId: "conv_2", loadingConversation: false });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(
        requestedUrls.filter((u) => u.includes("/v1/sessions/conv_3/worktree-status")),
      ).toHaveLength(1);
    } finally {
      fetchSpy.mockRestore();
      useChatStore.setState({
        conversationId: prevState.conversationId,
        loadingConversation: prevState.loadingConversation,
      });
      vi.useRealTimers();
    }
  });

  it("suppresses polling and marks on running/kept-warm rows, shows red only on stopped dirty rows without grey flash, and keeps local warnings in archive prompt", async () => {
    useRealWorktreeMark.current = true;
    const prevState = useChatStore.getState();
    const requestedIds: string[] = [];
    let holdDirtyRefetch = false;
    let refetchStarted = false;
    let resolveHeldRefetch: () => void = () => {};
    const statesById: Record<string, "clean" | "local" | "dirty"> = {
      conv_running: "dirty",
      conv_background: "dirty",
      conv_awaiting: "dirty",
      conv_keep_warm: "local",
      conv_failed_warm: "dirty",
      conv_stopped_local: "local",
      conv_stopped_clean: "clean",
      conv_stopped_dirty: "dirty",
    };
    const makePayload = (id: string) => {
      const st = statesById[id] ?? "clean";
      return {
        own: {
          state: st,
          reason: st === "local" ? "local files" : st === "dirty" ? "source changes" : null,
          path: `/opt/work/sample-app/worktrees/${id}`,
          branch: `feature/${id}`,
          merged: false,
          merge_target: "main",
          files:
            st === "local"
              ? [{ path: "notes.local.md", status: "!!", kind: "local" }]
              : st === "dirty"
                ? [{ path: "src/app.ts", status: " M", kind: "source" }]
                : [],
        },
        aggregate: { state: st, reason: null },
        blockers: [],
        session_count: 1,
      };
    };

    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        const match = url.match(/\/v1\/sessions\/([^/]+)\/worktree-status/);
        if (match) {
          const id = decodeURIComponent(match[1]);
          requestedIds.push(id);
          const body = JSON.stringify(makePayload(id));
          if (holdDirtyRefetch && id === "conv_stopped_dirty") {
            refetchStarted = true;
            return new Promise<Response>((resolve) => {
              resolveHeldRefetch = () =>
                resolve(
                  new Response(body, {
                    status: 200,
                    headers: { "content-type": "application/json" },
                  }),
                );
            });
          }
          return Promise.resolve(
            new Response(body, { status: 200, headers: { "content-type": "application/json" } }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      });
    mocks.status.mockImplementation((id: string) => Promise.resolve(makePayload(id)));

    const warmEpisode = { pings: 2, cost_usd: 0.01, estimated: false };
    const warmTotal = { pings: 2, cost_usd: 0.01, estimated: false };
    const sessions: Conversation[] = [
      { ...CONV, id: "conv_running", title: "Running Row", status: "running" },
      { ...CONV, id: "conv_background", title: "Background Row", background_work_running: true },
      { ...CONV, id: "conv_awaiting", title: "Awaiting Row", pending_elicitations_count: 1 },
      {
        ...CONV,
        id: "conv_keep_warm",
        title: "KeepWarm Row",
        keep_warm: { state: "on", episode: warmEpisode, total: warmTotal },
      },
      {
        ...CONV,
        id: "conv_failed_warm",
        title: "Failed Warm Row",
        status: "failed",
        keep_warm: { state: "on", episode: warmEpisode, total: warmTotal },
      },
      {
        ...CONV,
        id: "conv_stopped_local",
        title: "Stopped Local Row",
        worktree: "/opt/work/sample-app/worktrees/conv_stopped_local",
      },
      { ...CONV, id: "conv_stopped_clean", title: "Stopped Clean Row" },
      { ...CONV, id: "conv_stopped_dirty", title: "Stopped Dirty Row" },
    ];
    mockConversations(sessions);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    try {
      useChatStore.setState({ conversationId: "conv_stopped_dirty", loadingConversation: false });
      render(
        <QueryClientProvider client={qc}>
          <CapabilitiesProvider info={CLEANUP_SERVER}>
            <SidebarDataProvider>
              <TooltipProvider>
                <MemoryRouter initialEntries={["/c/conv_stopped_dirty"]}>
                  <Routes>
                    <Route
                      path="/c/:conversationId"
                      element={<Sidebar open={true} onClose={vi.fn()} />}
                    />
                    <Route path="*" element={<Sidebar open={true} onClose={vi.fn()} />} />
                  </Routes>
                </MemoryRouter>
              </TooltipProvider>
            </SidebarDataProvider>
          </CapabilitiesProvider>
        </QueryClientProvider>,
      );

      const rowFor = (id: string) =>
        document.querySelector(`li[data-sidebar-session-id="${id}"]`) as HTMLElement;
      const worktreeMarkFor = (id: string) => rowFor(id).querySelector("[data-worktree-state]");

      // Stopped eligible rows & failed rows do poll, and dirty rows render red in the sidebar.
      await waitFor(() => {
        expect(requestedIds).toContain("conv_failed_warm");
        expect(requestedIds).toContain("conv_stopped_local");
        expect(requestedIds).toContain("conv_stopped_clean");
        expect(requestedIds).toContain("conv_stopped_dirty");
        expect(worktreeMarkFor("conv_stopped_dirty")).toHaveAttribute(
          "data-worktree-state",
          "dirty",
        );
        expect(worktreeMarkFor("conv_failed_warm")).toHaveAttribute("data-worktree-state", "dirty");
      });

      // Running / background / awaiting / active keep_warm rows never poll or show a sidebar icon.
      expect(requestedIds).not.toContain("conv_running");
      expect(requestedIds).not.toContain("conv_background");
      expect(requestedIds).not.toContain("conv_awaiting");
      expect(requestedIds).not.toContain("conv_keep_warm");

      for (const hiddenId of [
        "conv_running",
        "conv_background",
        "conv_awaiting",
        "conv_keep_warm",
        "conv_stopped_local",
        "conv_stopped_clean",
      ]) {
        expect(worktreeMarkFor(hiddenId)).toBeNull();
      }

      expect(worktreeMarkFor("conv_stopped_dirty")).toHaveClass("text-destructive");

      // Background refetch must keep red dirty without flashing grey "unknown".
      holdDirtyRefetch = true;
      void qc.invalidateQueries({ queryKey: ["session-worktree-status"] });
      await waitFor(() => expect(refetchStarted).toBe(true));
      expect(worktreeMarkFor("conv_stopped_dirty")).toHaveAttribute("data-worktree-state", "dirty");
      resolveHeldRefetch();

      // Local yellow files still surface in ArchivePrompt when archiving a stopped local row.
      fireEvent.pointerDown(
        within(rowFor("conv_stopped_local")).getByTestId("conversation-actions"),
        {
          button: 0,
        },
      );
      fireEvent.click(screen.getByTestId("archive-conversation"));
      await waitFor(() => expect(mocks.status).toHaveBeenCalledWith("conv_stopped_local", true));
      expect(await screen.findByTestId("archive-worktree-dialog")).toHaveTextContent(
        /local files/i,
      );
    } finally {
      fetchSpy.mockRestore();
      useChatStore.setState({
        conversationId: prevState.conversationId,
        loadingConversation: prevState.loadingConversation,
      });
    }
  });

  it("refreshes a row's warm clean cache once when it transitions stopped -> running -> stopped without refetching on ordinary session switches", async () => {
    useRealWorktreeMark.current = true;
    const prevState = useChatStore.getState();
    let targetState: "clean" | "dirty" = "clean";
    let targetCalls = 0;
    let freshCalls = 0;

    const makePayload = (id: string, state: "clean" | "dirty") => ({
      own: {
        state,
        reason: state === "dirty" ? "source changes" : null,
        path: `/opt/work/sample-app/worktrees/${id}`,
        branch: `feature/${id}`,
        merged: false,
        merge_target: "main",
        files: state === "dirty" ? [{ path: "src/app.ts", status: " M", kind: "source" }] : [],
      },
      aggregate: { state, reason: null },
      blockers: [],
      session_count: 1,
    });

    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        const match = url.match(/\/v1\/sessions\/([^/]+)\/worktree-status/);
        if (match) {
          const id = decodeURIComponent(match[1]);
          if (id === "conv_target") targetCalls += 1;
          if (id === "conv_fresh") freshCalls += 1;
          const st = id === "conv_target" ? targetState : "clean";
          return Promise.resolve(
            new Response(JSON.stringify(makePayload(id, st)), {
              status: 200,
              headers: { "content-type": "application/json" },
            }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      });

    let navigateTo!: (to: string) => void;
    function RouteDriver() {
      navigateTo = useNavigate();
      return null;
    }

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const renderTree = () => (
      <QueryClientProvider client={qc}>
        <CapabilitiesProvider info={CLEANUP_SERVER}>
          <SidebarDataProvider>
            <TooltipProvider>
              <MemoryRouter initialEntries={["/c/conv_other"]}>
                <Routes>
                  <Route
                    path="/c/:conversationId"
                    element={<Sidebar open={true} onClose={vi.fn()} />}
                  />
                  <Route path="*" element={<Sidebar open={true} onClose={vi.fn()} />} />
                </Routes>
                <RouteDriver />
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );

    try {
      mockConversations([
        { ...CONV, id: "conv_target", title: "Target Row", status: "idle" },
        { ...CONV, id: "conv_other", title: "Other Row", status: "idle" },
      ]);
      useChatStore.setState({ conversationId: "conv_other", loadingConversation: false });
      const { rerender } = render(renderTree());

      await waitFor(() => expect(targetCalls).toBe(1));
      const rowForTarget = () =>
        document.querySelector('li[data-sidebar-session-id="conv_target"]') as HTMLElement;
      expect(rowForTarget().querySelector("[data-worktree-state]")).toBeNull();

      // Transition to running (polling suppressed, cached clean stays in QueryClient within 5-min staleTime).
      mockConversations([
        { ...CONV, id: "conv_target", title: "Target Row", status: "running" },
        { ...CONV, id: "conv_other", title: "Other Row", status: "idle" },
      ]);
      rerender(renderTree());
      expect(targetCalls).toBe(1);
      expect(rowForTarget().querySelector("[data-worktree-state]")).toBeNull();

      // Worktree becomes dirty during the run; once stopped again, Sidebar invalidates warm cache immediately.
      targetState = "dirty";
      mockConversations([
        { ...CONV, id: "conv_target", title: "Target Row", status: "idle" },
        { ...CONV, id: "conv_other", title: "Other Row", status: "idle" },
      ]);
      rerender(renderTree());

      await waitFor(() => {
        expect(targetCalls).toBe(2);
        expect(rowForTarget().querySelector("[data-worktree-state]")).toHaveAttribute(
          "data-worktree-state",
          "dirty",
        );
      });

      // Ordinary route + store session switch toggles SidebarWorktreeStatusEnabledContext off then back on post-paint:
      // uncached conv_fresh fetches once post-paint proves re-enable completed without refetching warm conv_target.
      mockConversations([
        { ...CONV, id: "conv_target", title: "Target Row", status: "idle" },
        { ...CONV, id: "conv_other", title: "Other Row", status: "idle" },
        { ...CONV, id: "conv_fresh", title: "Fresh Row", status: "idle" },
      ]);
      await act(async () => {
        useChatStore.setState({ conversationId: "conv_target", loadingConversation: true });
        navigateTo("/c/conv_target");
        rerender(renderTree());
      });
      expect(freshCalls).toBe(0);
      act(() => {
        useChatStore.setState({ conversationId: "conv_target", loadingConversation: false });
      });
      await waitFor(() => expect(freshCalls).toBe(1));
      expect(targetCalls).toBe(2);
    } finally {
      fetchSpy.mockRestore();
      useChatStore.setState({
        conversationId: prevState.conversationId,
        loadingConversation: prevState.loadingConversation,
      });
    }
  });

  it("refreshes a warm clean cache across status-grouped remounts (Done -> Working -> Needs attention)", async () => {
    useRealWorktreeMark.current = true;
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
    const prevState = useChatStore.getState();
    let serverState: "clean" | "dirty" = "clean";
    let calls = 0;

    const makePayload = (state: "clean" | "dirty") => ({
      own: {
        state,
        reason: state === "dirty" ? "source changes" : null,
        path: "/opt/work/sample-app/worktrees/conv_grouped",
        branch: "feature/grouped",
        merged: false,
        merge_target: "main",
        files: state === "dirty" ? [{ path: "src/app.ts", status: " M", kind: "source" }] : [],
      },
      aggregate: { state, reason: null },
      blockers: [],
      session_count: 1,
    });

    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/v1/sessions/conv_grouped/worktree-status")) {
          calls += 1;
          return Promise.resolve(
            new Response(JSON.stringify(makePayload(serverState)), {
              status: 200,
              headers: { "content-type": "application/json" },
            }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      });

    const groupedServer: ServerInfo = {
      ...CLEANUP_SERVER,
      features: { ...CLEANUP_SERVER.features, sidebar_grouping_ui: true },
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const renderTree = () => (
      <QueryClientProvider client={qc}>
        <CapabilitiesProvider info={groupedServer}>
          <SidebarDataProvider>
            <TooltipProvider>
              <MemoryRouter initialEntries={["/"]}>
                <Sidebar open={true} onClose={vi.fn()} />
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );

    const groupSection = (title: string) => screen.getByText(title).closest("section")!;
    try {
      mockConversations([{ ...CONV, id: "conv_grouped", title: "Grouped Row", status: "idle" }]);
      useChatStore.setState({ conversationId: null, loadingConversation: false });
      const { rerender } = render(renderTree());

      await waitFor(() => expect(calls).toBe(1));
      const doneRow = within(groupSection("Done"))
        .getByText("Grouped Row")
        .closest("li") as HTMLElement;
      expect(doneRow.querySelector("[data-worktree-state]")).toBeNull();

      // Move Done -> Working (row unmounts/remounts in Working, mark becomes ineligible).
      mockConversations([{ ...CONV, id: "conv_grouped", title: "Grouped Row", status: "running" }]);
      rerender(renderTree());
      const workingRow = within(groupSection("Working"))
        .getByText("Grouped Row")
        .closest("li") as HTMLElement;
      expect(workingRow.querySelector("[data-worktree-state]")).toBeNull();
      expect(calls).toBe(1);

      // Worktree gets dirty; session fails -> moves Working -> Needs attention and remounts fresh mark.
      serverState = "dirty";
      mockConversations([{ ...CONV, id: "conv_grouped", title: "Grouped Row", status: "failed" }]);
      rerender(renderTree());

      await waitFor(() => {
        expect(calls).toBe(2);
        const attentionRow = within(groupSection("Needs attention"))
          .getByText("Grouped Row")
          .closest("li") as HTMLElement;
        const mark = attentionRow.querySelector("[data-worktree-state]");
        expect(mark).toHaveAttribute("data-worktree-state", "dirty");
        expect(mark).toHaveClass("text-destructive");
      });
    } finally {
      fetchSpy.mockRestore();
      useChatStore.setState({
        conversationId: prevState.conversationId,
        loadingConversation: prevState.loadingConversation,
      });
    }
  });

  it("avoids aborting stale post-stop fetches and consumes each stop refresh once across duplicate mounted rows", async () => {
    useRealWorktreeMark.current = true;
    const prevState = useChatStore.getState();
    let staleState: "clean" | "dirty" = "dirty";
    let dualState: "clean" | "dirty" = "clean";
    const startsById: Record<string, number> = { conv_stale: 0, conv_dual: 0 };
    const abortsById: Record<string, number> = { conv_stale: 0, conv_dual: 0 };

    const makePayload = (id: string, state: "clean" | "dirty") => ({
      own: {
        state,
        reason: state === "dirty" ? "source changes" : null,
        path: `/opt/work/sample-app/worktrees/${id}`,
        branch: `feature/${id}`,
        merged: false,
        merge_target: "main",
        files: state === "dirty" ? [{ path: "src/app.ts", status: " M", kind: "source" }] : [],
      },
      aggregate: { state, reason: null },
      blockers: [],
      session_count: 1,
    });

    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const match = url.match(/\/v1\/sessions\/([^/]+)\/worktree-status/);
        if (match) {
          const id = decodeURIComponent(match[1]);
          if (id in startsById) startsById[id] += 1;
          init?.signal?.addEventListener("abort", () => {
            if (id in abortsById) abortsById[id] += 1;
          });
          const state = id === "conv_stale" ? staleState : dualState;
          return new Promise<Response>((resolve) => {
            queueMicrotask(() => {
              resolve(
                new Response(JSON.stringify(makePayload(id, state)), {
                  status: 200,
                  headers: { "content-type": "application/json" },
                }),
              );
            });
          });
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // Seed a stale cached clean entry (> WORKTREE_LIST_POLL_MS old) before mount.
    qc.setQueryData(worktreeStatusQueryKey("conv_stale"), makePayload("conv_stale", "clean"), {
      updatedAt: Date.now() - WORKTREE_LIST_POLL_MS - 10_000,
    });

    const renderDualTree = () => (
      <QueryClientProvider client={qc}>
        <CapabilitiesProvider info={CLEANUP_SERVER}>
          <SidebarDataProvider>
            <TooltipProvider>
              <MemoryRouter initialEntries={["/"]}>
                <Sidebar open={true} onClose={vi.fn()} />
                <Sidebar open={true} onClose={vi.fn()} />
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );

    try {
      useChatStore.setState({ conversationId: null, loadingConversation: false });
      mockConversations([
        { ...CONV, id: "conv_stale", title: "Stale Row", status: "running" },
        { ...CONV, id: "conv_dual", title: "Dual Row", status: "idle" },
      ]);
      const { rerender } = render(renderDualTree());

      await waitFor(() => expect(startsById.conv_dual).toBe(1));
      expect(document.querySelectorAll('li[data-sidebar-session-id="conv_dual"]')).toHaveLength(2);
      expect(startsById.conv_stale).toBe(0);
      expect(abortsById.conv_stale).toBe(0);
      expect(abortsById.conv_dual).toBe(0);

      // Move dual row to running too, then stop both (conv_stale has stale cache; conv_dual has fresh cache & 2 copies).
      mockConversations([
        { ...CONV, id: "conv_stale", title: "Stale Row", status: "running" },
        { ...CONV, id: "conv_dual", title: "Dual Row", status: "running" },
      ]);
      rerender(renderDualTree());
      expect(startsById.conv_dual).toBe(1);

      staleState = "dirty";
      dualState = "dirty";
      mockConversations([
        { ...CONV, id: "conv_stale", title: "Stale Row", status: "idle" },
        { ...CONV, id: "conv_dual", title: "Dual Row", status: "idle" },
      ]);
      rerender(renderDualTree());

      await waitFor(() => {
        expect(
          document.querySelector('li[data-sidebar-session-id="conv_stale"] [data-worktree-state]'),
        ).toHaveAttribute("data-worktree-state", "dirty");
        const dualMarks = document.querySelectorAll(
          'li[data-sidebar-session-id="conv_dual"] [data-worktree-state="dirty"]',
        );
        expect(dualMarks).toHaveLength(2);
      });

      expect(startsById.conv_stale).toBe(1);
      expect(abortsById.conv_stale).toBe(0);
      expect(startsById.conv_dual).toBe(2);
      expect(abortsById.conv_dual).toBe(0);
    } finally {
      fetchSpy.mockRestore();
      useChatStore.setState({
        conversationId: prevState.conversationId,
        loadingConversation: prevState.loadingConversation,
      });
    }
  });

  it("enforces active work > failed > keep_warm precedence in isSidebarWorktreeEligible", () => {
    const warm = {
      state: "on" as const,
      episode: { pings: 1, cost_usd: 0, estimated: false },
      total: { pings: 1, cost_usd: 0, estimated: false },
    };
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "failed", keep_warm: warm },
        { state: "error", background: false },
      ),
    ).toBe(true);
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "failed", keep_warm: warm },
        { state: "starting", background: false },
      ),
    ).toBe(false);
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "failed", keep_warm: warm },
        { state: "awaiting", background: false },
      ),
    ).toBe(false);
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "failed", keep_warm: warm },
        { state: "running", background: false },
      ),
    ).toBe(false);
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "failed", pending_elicitations_count: 1, keep_warm: warm },
        { state: "error", background: false },
      ),
    ).toBe(false);
    expect(
      isSidebarWorktreeEligible(
        { ...CONV, status: "idle", keep_warm: warm },
        { state: "none", background: false },
      ),
    ).toBe(false);
    expect(
      isSidebarWorktreeEligible({ ...CONV, status: "idle" }, { state: "none", background: false }),
    ).toBe(true);
  });
});
