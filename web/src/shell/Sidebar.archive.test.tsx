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
    WorktreeStatusMark: (props: {
      sessionId: string | null | undefined;
      className?: string;
      enabled?: boolean;
    }) => (useRealWorktreeMark.current ? <actual.WorktreeStatusMark {...props} /> : null),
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
    useWorktreeStatus: (sessionId: string | null | undefined, options?: { enabled?: boolean }) =>
      useRealWorktreeMark.current
        ? actual.useWorktreeStatus(sessionId, options)
        : { data: null, supported: false, isError: false, isFetching: false },
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import { useWorktreeStatus } from "@/hooks/useWorktreeStatus";
import { Toaster } from "@/components/ui/sonner";
import { useChatStore } from "@/store/chatStore";
import { useRecentSessionSwitchStore } from "@/hooks/useRecentSessionSwitch";
import { Sidebar } from "./Sidebar";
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
});
