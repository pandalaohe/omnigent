// Tests for the Settings content panel. The section nav lives in the sidebar
// card (see settingsNav); the page renders only the section named by the URL.
// Covers the Appearance theme picker, the auth-gated Account section, and the
// Archived sessions list (which moved here out of the sidebar).

import { Fragment, type ReactNode } from "react";
import { EmbeddedProvider } from "@/lib/embedded";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type * as IdentityApi from "@/lib/identity";
import { PANE_CORNERS_STORAGE_KEY, paneCornersPreference } from "@/lib/paneCornersPreference";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import type { Conversation } from "@/hooks/useConversations";
import { MOBILE_BREAKPOINT_PX } from "@/hooks/useIsMobileViewport";
import type * as UseCommentsModule from "@/hooks/useComments";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as ContextUsageModule from "@/components/ContextUsageSettings";
import { BACKGROUND_SESSION_TITLES_STORAGE_KEY } from "@/lib/backgroundSessionTitlesPreferences";
import { CONTEXT_INDICATOR_STORAGE_KEY } from "@/lib/contextIndicatorPreferences";
import { interfaceText } from "@/lib/interfaceText";
import { OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY } from "@/lib/subagentPanelPreferences";
import { PROJECT_KANBAN_BOARD_STORAGE_KEY } from "@/lib/projectKanbanPreferences";
import { fetchDatabricksStatus } from "@/lib/databricksIntegration";
import { fetchGithubStatus } from "@/lib/githubIntegration";
import {
  useProjectFolderCollapse,
  useProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import * as host from "@/lib/host";
import * as adminView from "@/lib/adminView";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { UPDATE_MODE_ENTRY } from "@/pages/settings/search/catalog/updates";
import { EMPTY_CHOICE } from "@/pages/settings/sessionChoice/sessionChoiceData";
import { settingsDescriptionId } from "@/pages/settings/search/settingsControl";
import { useSettingsAvailability } from "@/pages/settings/search/useSettingsAvailability";
import { UI_FONT_SIZE_MOBILE_QUERY } from "@/lib/uiFontPreferences";
import {
  CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
  useCodeBlockWordWrap,
  writeCodeBlockWordWrap,
} from "@/lib/codeWrapPreferences";
import {
  readTerminalClipboardPreference,
  writeTerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import { readWidenWorkspaceForContent } from "@/lib/workspacePanelPreferences";
import type { ElectronUpdateBridge, UpdateConfig, UpdateStatus } from "@/lib/nativeBridge";
import { useChatStore } from "@/store/chatStore";
import { expectSettingsPages } from "@/test/settingsPaging";
import {
  DEFAULT_USAGE_CONTEXT_PREFERENCES,
  usageContextLevelKey,
  usageContextSourceKey,
  writeUsageContextPreferences,
} from "@/lib/usageContextPreferences";

const mocks = vi.hoisted(() => ({
  setTheme: vi.fn(),
  theme: "system" as string,
  isEmbedded: false,
  archiveMutate: vi.fn(),
  deleteMutate: vi.fn(),
  bulkArchiveMutate: vi.fn(),
  archiveLockMutate: vi.fn(),
  bulkLockMutate: vi.fn(),
  bulkDeleteMutate: vi.fn(),
  accountsEnabled: true,
  worktreeStatusEnabled: false,
  importSessionsPanel: vi.fn(() => null),
  enabledConnections: [] as string[],
  realContextUsage: false,
  // login_url: non-null for any sign-in mode (accounts OR OIDC), null in
  // header mode. Gates the Account section.
  loginUrl: "/login" as string | null,
  // single_user: explicit single-user marker; false for accounts/OIDC/
  // multi-user-header. Gates the settings-route single-user redirect.
  singleUser: false,
  adminViewSupported: true as boolean | undefined,
  bootFallback: false,
  sessionTitleInstructions: false,
  projectKanban: false,
  floatingComposer: false,
  workspaceSidebarV2: false,
  nestedAgents: false,
  advisorAvailable: false,
  // Identity from the mode-agnostic `/v1/me` probe (resolveIdentity returns
  // the id, getCurrentIsAdmin the flag). null → unauthenticated.
  me: { id: "alice", is_admin: false } as { id: string; is_admin: boolean } | null,
  effectiveAdmin: undefined as boolean | undefined,
  conversations: [] as Conversation[],
  // Optional page dataset for pagination tests. Only the page selected by the
  // hook cursor is returned, matching the production bounded-page contract.
  pages: undefined as Conversation[][] | undefined,
  // Picker options come from the Server aggregate endpoint, independently of
  // the currently visible page.
  projectNames: [] as string[],
  hasNextPage: false,
  fetchNextPage: vi.fn(),
  hostIds: [] as string[],
  agentNames: [] as string[],
  hosts: [] as { host_id: string; name: string }[],
  archivedFilters: undefined as Record<string, unknown> | undefined,
  getUserSettings: vi.fn(),
  updateUserSettings: vi.fn(),
  // Network for the server-backed worktree location preference; each test
  // overrides the response it needs.
  authenticatedFetch: vi.fn(),
  // Deployment gate for the Usage board module (server config usage.enabled).
  usageBoardEnabled: true,
  taskBoardEnabled: false,
  sessionCollabEnabled: false,
}));

vi.mock("next-themes", () => ({
  useTheme: () => ({
    theme: mocks.theme,
    systemTheme: "light",
    resolvedTheme: mocks.theme === "dark" ? "dark" : "light",
    setTheme: mocks.setTheme,
  }),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () =>
    mocks.bootFallback
      ? SERVER_INFO_OFFLINE_FALLBACK
      : {
          accounts_enabled: mocks.accountsEnabled,
          worktree_status: mocks.worktreeStatusEnabled,
          usage_board_enabled: mocks.usageBoardEnabled,
          task_board_enabled: mocks.taskBoardEnabled,
          login_url: mocks.loginUrl,
          single_user: mocks.singleUser,
          admin_view: mocks.adminViewSupported,
          sibling_sessions: mocks.nestedAgents,
          enabled_connections: mocks.enabledConnections,
          session_title_instructions: mocks.sessionTitleInstructions,
          proactive_agent_available: mocks.advisorAvailable,
          features: {
            project_kanban: mocks.projectKanban,
            session_peer_messaging: mocks.sessionCollabEnabled,
            floating_composer: mocks.floatingComposer,
            workspace_sidebar_v2: mocks.workspaceSidebarV2,
          },
        },
}));
vi.mock("@/lib/githubIntegration", () => ({
  fetchGithubStatus: vi.fn(async () => ({ connected: false, login: null, install_url: null })),
  beginGithubConnect: vi.fn(),
  disconnectGithub: vi.fn(),
}));
vi.mock("@/lib/databricksIntegration", () => ({
  fetchDatabricksStatus: vi.fn(async () => ({
    enabled: true,
    connected: false,
    workspace_host: null,
    databricks_user: null,
  })),
  beginDatabricksConnect: vi.fn(),
  disconnectDatabricks: vi.fn(),
}));
vi.mock("@/components/SessionTitleInstructionsControl", () => ({
  SessionTitleInstructionsControl: () => <div data-testid="mock-session-title-instructions" />,
}));
vi.mock("@/shell/ImportSessionsPanel", () => ({
  ImportSessionsPanel: mocks.importSessionsPanel,
}));
vi.mock("@/lib/accountsApi", () => ({
  logout: vi.fn(),
  changePassword: vi.fn(),
}));
const identityUpdates = vi.hoisted(() => new Set<() => void>());

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityApi>()),
  authenticatedFetch: (...args: unknown[]) => mocks.authenticatedFetch(...args),
  resolveIdentity: () => Promise.resolve(mocks.me?.id ?? null),
  getCurrentIsAdmin: () => mocks.effectiveAdmin ?? mocks.me?.is_admin ?? false,
  getCurrentAdminEligibility: () => mocks.me?.is_admin ?? false,
  getCurrentUserId: () => mocks.me?.id ?? null,
  subscribeIdentity: (listener: () => void) => {
    identityUpdates.add(listener);
    return () => identityUpdates.delete(listener);
  },
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof UseConversationsModule>();
  return {
    ...actual,
    PROJECT_LABEL_KEY: "omni_project",
    ARCHIVE_LOCK_LABEL_KEY: "omnigent.archive_locked",
    // The Archived view drives the visible list from this hook; filter on the
    // fourth (`project`) arg so the mock mirrors the server-side ?project=
    // scoping.
    useArchivedConversations: (
      filters: {
        project?: string;
        hostId?: string;
        agentName?: string;
        searchQuery?: string;
      },
      after?: string,
    ) => {
      mocks.archivedFilters = filters;
      const source = mocks.pages ?? [mocks.conversations];
      const previousIndex = after ? source.findIndex((rows) => rows.at(-1)?.id === after) : -1;
      const pageIndex = previousIndex + 1;
      const rows = source[pageIndex] ?? [];
      const data = rows.filter((conversation) => {
        if (conversation.archived !== true) return false;
        if (filters.project && conversation.labels?.["omni_project"] !== filters.project) {
          return false;
        }
        if (filters.hostId && conversation.host_id !== filters.hostId) return false;
        if (filters.agentName && conversation.agent_name !== filters.agentName) return false;
        const query = filters.searchQuery?.toLowerCase();
        return (
          !query ||
          `${conversation.title ?? ""} ${conversation.workspace ?? ""}`
            .toLowerCase()
            .includes(query)
        );
      });
      return {
        data: {
          data,
          first_id: data.at(0)?.id ?? null,
          last_id: data.at(-1)?.id ?? null,
          has_more: pageIndex < source.length - 1,
        },
        isLoading: false,
        isFetching: false,
      };
    },
    // Picker options are sourced from this dedicated scan, decoupled from the
    // loaded rows so archived-only projects on later pages still appear.
    useArchivedSessionFacets: () => ({
      data: { projects: mocks.projectNames, hostIds: mocks.hostIds, agentNames: mocks.agentNames },
    }),
    useProjects: () => ({ data: [] }),
    useDeleteProject: actual.useDeleteProject,
    invalidateProjectArchiveQueries: actual.invalidateProjectArchiveQueries,
    useLeaveSession: () => ({ mutate: vi.fn(), isPending: false }),
    // Mirrors react-query's mutate: per-call `onSuccess` runs once the
    // mutation settles, which is what drives the post-unarchive navigation.
    useArchiveConversation: () => ({
      mutate: (vars: { id: string; archived: boolean }, opts?: { onSuccess?: () => void }) => {
        mocks.archiveMutate(vars, opts);
        opts?.onSuccess?.();
      },
      isPending: false,
    }),
    useStopAndDeleteConversation: () => ({ mutate: mocks.deleteMutate, isPending: false }),
    useArchiveLockConversation: () => ({
      mutate: mocks.archiveLockMutate,
      isPending: false,
    }),
    useBulkArchiveConversations: () => ({
      mutate: mocks.bulkArchiveMutate,
      isPending: false,
      isError: false,
    }),
    useBulkDeleteConversations: () => ({
      mutate: mocks.bulkDeleteMutate,
      isPending: false,
      isError: false,
    }),
    useBulkArchiveLockConversations: () => ({
      mutate: mocks.bulkLockMutate,
      isPending: false,
      isError: false,
    }),
  };
});
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: mocks.hosts }),
  useCodexRateLimits: () => ({ data: null, isLoading: false }),
}));
// The archived delete dialogs read the session's comments; these fixtures
// hold none, so the count line stays out of the dialogs under test.
vi.mock("@/hooks/useComments", async (importOriginal) => {
  const actual = await importOriginal<typeof UseCommentsModule>();
  return { ...actual, useComments: () => ({ data: [] }) };
});
vi.mock("@/components/archive/ArchiveTranscriptViewer", () => ({
  ArchiveTranscriptViewer: ({ conversation }: { conversation: Conversation | null }) => (
    <div data-testid="archive-transcript" tabIndex={0}>
      {conversation ? `Transcript: ${conversation.title ?? conversation.id}` : "Select a session"}
    </div>
  ),
}));
// Radix Select uses a portal + pointer events jsdom can't drive; stub it to a
// native <select> so tests can drive both the color-theme dropdown and the
// archived project filter. The real page puts data-testid on SelectTrigger,
// so the stub lifts it from the trigger child onto the native <select>.
vi.mock("@/components/ui/select", async () => {
  const { Children, isValidElement } = await import("react");
  const SelectTrigger = ({ children }: { children?: ReactNode }) => children;
  const Select = ({
    value,
    onValueChange,
    disabled,
    children,
  }: {
    value: string;
    onValueChange: (v: string) => void;
    disabled?: boolean;
    children: ReactNode;
  }) => {
    const kids = Children.toArray(children);
    const trigger = kids.find((c) => isValidElement(c) && c.type === SelectTrigger);
    const triggerProps: Record<string, unknown> =
      isValidElement(trigger) && trigger.props && typeof trigger.props === "object"
        ? (trigger.props as Record<string, unknown>)
        : {};
    const stringProp = (name: string) =>
      typeof triggerProps[name] === "string" ? triggerProps[name] : undefined;
    return (
      <select
        data-testid={stringProp("data-testid")}
        data-settings-control={stringProp("data-settings-control")}
        aria-label={stringProp("aria-label")}
        aria-labelledby={stringProp("aria-labelledby")}
        value={value}
        disabled={disabled}
        onChange={(e) => onValueChange(e.target.value)}
      >
        {kids.filter((c) => !(isValidElement(c) && c.type === SelectTrigger))}
      </select>
    );
  };
  return {
    Select,
    SelectTrigger,
    SelectValue: () => null,
    SelectContent: ({ children }: { children: ReactNode }) => children,
    SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
      <option value={value}>{children}</option>
    ),
  };
});
vi.mock("@/components/ContextUsageSettings", async (importOriginal) => {
  const actual = await importOriginal<typeof ContextUsageModule>();
  return {
    ContextUsageSettings: (props: Parameters<typeof actual.ContextUsageSettings>[0]) =>
      mocks.realContextUsage ? (
        <actual.ContextUsageSettings {...props} />
      ) : (
        <div data-testid="context-usage-settings">
          Context source and overrides
          <span>Show provider usage limits</span>
        </div>
      ),
  };
});
vi.mock("@/components/CliRetentionSettings", () => ({
  CliRetentionSettings: () => (
    <div data-testid="cli-retention-settings">Host-scoped idle CLI retention</div>
  ),
}));
// The admin management surfaces are lazy-loaded and own heavy data layers of
// their own; stub them so these tests only assert SettingsPage's section
// routing (that /settings/members and /settings/policies render the right one).
vi.mock("@/pages/MembersPage", () => ({
  MembersPage: () => <div>members-page-stub</div>,
}));
vi.mock("@/pages/PoliciesPage", () => ({
  PoliciesPage: () => <div>policies-page-stub</div>,
}));
vi.mock("@/pages/AdminGeneralPage", () => ({
  AdminGeneralPage: () => <div>admin-general-page-stub</div>,
}));
vi.mock("@/components/McpRegistry", () => ({
  McpRegistryConnections: () => <div>mcp-accounts-stub</div>,
}));
vi.mock("@/pages/settings/SettingsAgentsSection", () => ({
  SettingsAgentsSection: () => <div data-testid="custom-agent-settings">Agent settings</div>,
}));

import { SettingsPage } from "./SettingsPage";

function conv(id: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    ...partial,
  };
}

/** Exposes the router location so navigation assertions read the real URL. */
function LocationProbe() {
  return <span data-testid="location">{useLocation().pathname}</span>;
}

/** Whether Settings search offers the Admin view row, read beside the page that shows it. */
function AdminViewSearchProbe() {
  return (
    <span data-testid="search-offers-admin-view">
      {String(useSettingsAvailability().adminView)}
    </span>
  );
}

/** Search offers Admin view exactly where the page shows its switch. */
function expectSearchToMatchAdminViewSwitch() {
  const shown = screen.queryByRole("switch", { name: "Admin view" }) !== null;
  expect(screen.getByTestId("search-offers-admin-view")).toHaveTextContent(String(shown));
}

function FullLocationProbe() {
  const location = useLocation();
  return (
    <span data-testid="full-location">
      {location.pathname}
      {location.search}
      {location.hash}
    </span>
  );
}

function renderPage(path = "/settings", navigation?: ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const Embed = mocks.isEmbedded ? EmbeddedProvider : Fragment;
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <SidebarDataProvider identityReady={false}>
          <Embed>
            <MemoryRouter initialEntries={[path]}>
              <SettingsPage />
              <LocationProbe />
              {navigation}
              <AdminViewSearchProbe />
            </MemoryRouter>
          </Embed>
        </SidebarDataProvider>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return { ...view, queryClient };
}

function LegacyChildNavigation() {
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => navigate("/settings/general#child-idle")}>
        Open old child check-ins link
      </button>
      <button type="button" onClick={() => navigate("/settings/general")}>
        Clear hash
      </button>
      <button type="button" onClick={() => navigate(-1)}>
        History back
      </button>
    </>
  );
}

function chooseArchiveFilter(label: string, option: string) {
  fireEvent.click(screen.getByRole("combobox", { name: label }));
  fireEvent.click(screen.getByRole("option", { name: option }));
}

function useMobileViewport(): () => void {
  const original = window.matchMedia;
  window.matchMedia = ((query: string) => ({
    matches: query === `(max-width: ${MOBILE_BREAKPOINT_PX - 0.02}px)`,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
  return () => {
    window.matchMedia = original;
  };
}

beforeEach(() => {
  identityUpdates.clear();
  mocks.setTheme.mockReset();
  mocks.archiveMutate.mockReset();
  mocks.deleteMutate.mockReset();
  mocks.bulkArchiveMutate.mockReset();
  mocks.archiveLockMutate.mockReset();
  mocks.bulkLockMutate.mockReset();
  mocks.bulkDeleteMutate.mockReset();
  mocks.theme = "system";
  mocks.isEmbedded = false;
  mocks.accountsEnabled = true;
  mocks.worktreeStatusEnabled = false;
  mocks.adminViewSupported = true;
  mocks.bootFallback = false;
  mocks.sessionTitleInstructions = false;
  mocks.projectKanban = false;
  mocks.floatingComposer = false;
  mocks.workspaceSidebarV2 = false;
  mocks.nestedAgents = false;
  mocks.advisorAvailable = false;
  mocks.authenticatedFetch.mockReset();
  mocks.importSessionsPanel.mockClear();
  mocks.enabledConnections = [];
  mocks.realContextUsage = false;
  mocks.sessionCollabEnabled = false;
  mocks.loginUrl = "/login";
  mocks.me = { id: "alice", is_admin: false };
  mocks.effectiveAdmin = undefined;
  mocks.conversations = [];
  mocks.pages = undefined;
  mocks.projectNames = [];
  mocks.hostIds = [];
  mocks.agentNames = [];
  mocks.hosts = [];
  mocks.archivedFilters = undefined;
  mocks.authenticatedFetch.mockReset();
  // Default: `/v1/me` reports no worktree location preference and `/v1/model-connections`
  // returns an empty list, so sections that don't opt into a fixture mount cleanly.
  mocks.authenticatedFetch.mockImplementation(
    async () =>
      new Response(JSON.stringify({ connections: [], preferences: { settings: {} } }), {
        status: 200,
      }),
  );
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  // Reset the font-size preference + applied desktop size so the Appearance
  // tests don't leak state into each other.
  localStorage.clear();
  document.documentElement.style.removeProperty("--desktop-ui-font-size");
  // The palette picker sets data-theme on <html>; clear it so a palette
  // selected in one test doesn't leak into the next.
  document.documentElement.removeAttribute("data-theme");
  document.documentElement.removeAttribute("data-custom-translucent-sidebar");
  for (const property of Array.from(document.documentElement.style)) {
    if (property.startsWith("--custom-")) document.documentElement.style.removeProperty(property);
  }
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

describe("Keyboard shortcuts", () => {
  it("offers one merged search field, avoids duplicate rows, and lets Settings search reveal every row", () => {
    renderPage("/settings/shortcuts");

    expect(screen.getByRole("heading", { name: "Keyboard shortcuts" })).toBeTruthy();
    expect(screen.getAllByRole("searchbox", { name: "Search shortcuts" })).toHaveLength(1);
    expect(screen.queryAllByRole("textbox", { name: "Search shortcuts" })).toHaveLength(0);
    expect(screen.getAllByText("Open command palette")).toHaveLength(1);
    expect(
      document.querySelector('[data-settings-item="shortcut.palette.commands"]'),
    ).toHaveTextContent("Open command palette");
    expect(
      screen.getByRole("button", { name: "Record common shortcut for Open command palette" }),
    ).toBeVisible();
    expect(
      document.querySelector('[data-settings-item="shortcut.response.stop"]'),
    ).toHaveTextContent("Stop response");
  });
});

describe("Import sessions", () => {
  it("keeps session imports without the legacy Harness imports section", () => {
    renderPage("/settings/import");

    expect(screen.getByRole("heading", { name: "Import from a machine" })).toBeTruthy();
    expect(mocks.importSessionsPanel).toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "Harness imports" })).toBeNull();
  });
});

it.each(["#child-sessions", "#child-idle"])(
  "opens the child sessions tab from %s and redirects from General",
  async (hash) => {
    mocks.sessionCollabEnabled = true;
    renderPage(`/settings/general${hash}`, <FullLocationProbe />);
    await waitFor(() =>
      expect(screen.getByTestId("full-location").textContent).toBe(
        `/settings/multi-session${hash}`,
      ),
    );
    expect(screen.getAllByRole("tab").map((node) => node.textContent)).toEqual([
      "Session choice",
      "Session collaboration",
      "Parent sessions",
      "Child sessions",
      "Keep-warm",
    ]);
    expect(screen.getByRole("tab", { name: "Child sessions" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const group = screen.getByTestId("settings-group-child-sessions");
    const opening = within(group).getByRole("region", { name: "Opening" });
    const checkins = within(group).getByRole("region", { name: "Check-ins" });
    const offline = within(group).getByRole("region", { name: "Offline hosts" });
    expect(
      within(opening).getByRole("textbox", { name: "Open children per parent" }),
    ).toBeVisible();
    expect(within(checkins).getByTestId("child-idle-settings")).toBeVisible();
    expect(within(offline).getByRole("spinbutton", { name: /Archive children/ })).toHaveValue(0);
    expect(screen.getAllByRole("spinbutton", { name: /Archive children/ })).toHaveLength(1);
    expect(within(group).queryByTestId("open-subagents-in-panel-toggle")).toBeNull();
  },
);

it("scrolls to legacy child check-ins after redirecting during same-page navigation and history", async () => {
  const scrolled: Element[] = [];
  vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(function (this: Element) {
    scrolled.push(this);
  });
  renderPage("/settings/general", <LegacyChildNavigation />);
  expect(screen.queryByRole("region", { name: "Check-ins" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open old child check-ins link" }));
  const checkins = await screen.findByRole("region", { name: "Check-ins" });
  await waitFor(() => expect(scrolled).toContain(checkins));
  fireEvent.click(screen.getByRole("button", { name: "Clear hash" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Check-ins" })).toBeNull());
  scrolled.length = 0;
  fireEvent.click(screen.getByRole("button", { name: "History back" }));
  const restored = await screen.findByRole("region", { name: "Check-ins" });
  await waitFor(() => expect(scrolled).toContain(restored));
});

describe("Omni Advisor", () => {
  it("shows a settings load failure with a retry instead of dropping the switch", async () => {
    mocks.advisorAvailable = true;
    const loadAdvisor = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            workspace_enabled: true,
            user_enabled: true,
            enabled: true,
            can_manage_workspace: false,
          }),
          { status: 200 },
        ),
      );
    mocks.authenticatedFetch.mockImplementation(async (path: string) => {
      if (path === "/v1/proactive-agent/settings") return loadAdvisor();
      return new Response(JSON.stringify({ connections: [], preferences: { settings: {} } }), {
        status: 200,
      });
    });
    renderPage();

    const group = await screen.findByTestId("settings-group-proactive-agent");
    expect(await within(group).findByRole("alert")).toHaveTextContent(
      "Couldn’t load Omni Advisor settings.",
    );
    expect(within(group).queryByRole("switch")).toBeNull();

    fireEvent.click(within(group).getByRole("button", { name: "Retry" }));
    expect(await within(group).findByRole("switch", { name: "Omni Advisor" })).toBeChecked();
    expect(loadAdvisor).toHaveBeenCalledTimes(2);
  });
});

describe("MCP settings", () => {
  it("renders configured MCP accounts at their own URL", () => {
    mocks.enabledConnections = ["mcp"];
    renderPage("/settings/mcp");
    expect(screen.getByText("mcp-accounts-stub")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "MCP" })).toBeInTheDocument();
  });

  it("explains a deep link when MCP is not configured", () => {
    renderPage("/settings/mcp");
    expect(screen.getByText("MCP services are not configured on this server.")).toBeInTheDocument();
    expect(screen.queryByText("mcp-accounts-stub")).not.toBeInTheDocument();
  });
});

const DEFAULT_UPDATE_CONFIG: UpdateConfig = {
  mode: "default",
  autoInstall: true,
  skippedVersion: null,
};

function installUpdateBridge(config: UpdateConfig = DEFAULT_UPDATE_CONFIG) {
  let onStatus: Parameters<ElectronUpdateBridge["onStatus"]>[0] | null = null;
  const unsubscribe = vi.fn();
  const bridge: ElectronUpdateBridge = {
    getConfig: vi.fn().mockResolvedValue(config),
    getStatus: vi.fn().mockResolvedValue({ state: "idle" }),
    check: vi.fn().mockResolvedValue(undefined),
    download: vi.fn().mockResolvedValue(undefined),
    installNow: vi.fn().mockResolvedValue(undefined),
    setConfig: vi.fn().mockImplementation((patch: Partial<UpdateConfig>) =>
      Promise.resolve({
        ...config,
        ...patch,
      }),
    ),
    onStatus: vi.fn((cb) => {
      onStatus = cb;
      return unsubscribe;
    }),
  };
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    setBadgeCount: vi.fn(),
    notify: vi.fn(),
    updates: bridge,
  };
  return {
    bridge,
    emitStatus: (status: UpdateStatus) => onStatus?.(status),
    unsubscribe,
  };
}

describe("SettingsPage", () => {
  it("opens Usage telemetry from the System settings route", () => {
    renderPage("/settings/system");
    expect(
      screen.getByRole("heading", { name: interfaceText("settingsSystem") }),
    ).toBeInTheDocument();
    expect(screen.getByText(interfaceText("usageTelemetry"), { exact: true })).toBeInTheDocument();
  });
  it("mounts one custom-agent section even without the installed-agent flags", () => {
    renderPage("/settings/custom-agents");
    expect(screen.getAllByTestId("custom-agent-settings")).toHaveLength(1);
  });
  it.each([
    [
      "/settings/harnesses/claude-native?host=host%20%26%20two&tab=settings#startup",
      "/settings/agents/claude-native?host=host+%26+two&tab=settings#startup",
    ],
    ["/settings/custom-agents?host=server", "/settings/agents?host=server#custom-agents"],
    [
      "/settings/custom-agents/agent%2Fone?host=server",
      "/settings/agents/custom/agent%2Fone?host=server",
    ],
    ["/settings/system-status?host=server", "/system?host=server&monitor=1"],
  ])("redirects %s while preserving its selected context", async (path, destination) => {
    renderPage(path, <FullLocationProbe />);
    await waitFor(() => expect(screen.getByTestId("full-location").textContent).toBe(destination));
  });

  it.each([
    { supported: false, enabled: true, bootFallback: false },
    { supported: false, enabled: false, bootFallback: false },
    { supported: undefined, enabled: true, bootFallback: false },
    { supported: undefined, enabled: false, bootFallback: true },
  ])(
    "hides admin view with support=$supported, preference=$enabled, boot=$bootFallback",
    ({ supported, enabled, bootFallback }) => {
      mocks.me = { id: "admin", is_admin: true };
      mocks.adminViewSupported = supported;
      mocks.bootFallback = bootFallback;
      if (!enabled) document.cookie = "omnigent_admin_view=off; Path=/";
      try {
        renderPage("/settings/general");
        expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();
        expectSearchToMatchAdminViewSwitch();
      } finally {
        document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
      }
    },
  );

  it("hides admin view in a workspace while on", () => {
    mocks.me = { id: "admin", is_admin: true };
    vi.spyOn(host, "isDatabricksWorkspace").mockReturnValue(true);
    renderPage("/settings/general");
    expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();
    expectSearchToMatchAdminViewSwitch();
  });

  it.each([
    { workspace: false, supported: true, enabled: true },
    { workspace: false, supported: true, enabled: false },
    { workspace: true, supported: true, enabled: false },
    { workspace: false, supported: undefined, enabled: false },
  ])(
    "changes admin view from $enabled (workspace=$workspace, support=$supported)",
    ({ workspace, supported, enabled }) => {
      mocks.me = { id: "admin", is_admin: true };
      mocks.effectiveAdmin = enabled;
      mocks.adminViewSupported = supported;
      mocks.singleUser = false;
      vi.spyOn(host, "isDatabricksWorkspace").mockReturnValue(workspace);
      if (!enabled) document.cookie = "omnigent_admin_view=off; Path=/";
      const update = vi.spyOn(adminView, "setAdminViewEnabled").mockImplementation(() => {});
      try {
        renderPage("/settings/general");
        const control = screen.getByRole("switch", { name: "Admin view" });
        expectSearchToMatchAdminViewSwitch();
        expect(control).toHaveAttribute("aria-checked", String(enabled));
        fireEvent.click(control);
        expect(update).toHaveBeenCalledWith(!enabled);
      } finally {
        document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
      }
    },
  );

  beforeEach(() => {
    localStorage.removeItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY);
    localStorage.removeItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY);
  });

  it("groups General settings into titled outlined cards without a restating subtitle", () => {
    renderPage("/settings/general");

    expect(screen.queryByText("Configure general Omnigent behavior.")).toBeNull();
    expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();

    for (const testId of [
      "settings-group-composer",
      "settings-group-sessions",
      "settings-group-terminal",
    ]) {
      const group = screen.getByTestId(testId);
      expect(group.lastElementChild).toHaveClass(
        "rounded-xl",
        "border",
        "border-border",
        "bg-card",
      );
    }
  });

  it("offers the desktop shortcut only when the shell has both of its calls", async () => {
    const getGlobalShortcut = vi
      .fn()
      .mockResolvedValue({ enabled: false, accelerator: "Alt+Space" });
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    // An older shell can read the shortcut but not save it.
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      getGlobalShortcut,
    };
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      getGlobalShortcut,
      setGlobalShortcut: vi.fn(),
    };
    renderPage("/settings/general");
    expect(
      await screen.findByRole("switch", { name: "Show Omnigent from anywhere" }),
    ).toBeInTheDocument();
  });

  it("offers the New Agent shortcut only with floating_composer on and a shell that takes its id", async () => {
    const getGlobalShortcut = vi.fn(async (id?: string) =>
      id === "floatingComposer"
        ? { enabled: true, accelerator: "CommandOrControl+Shift+Space" }
        : { enabled: false, accelerator: "Alt+Space" },
    );
    const shell = (floatingComposerShortcut: boolean) => {
      const getDesktopFeatures = vi.fn(async () => ({
        floatingComposer: true,
        floatingComposerShortcut,
      }));
      (window as unknown as Record<string, unknown>).omnigentDesktop = {
        kind: "electron",
        setBadgeCount: vi.fn(),
        notify: vi.fn(),
        getGlobalShortcut,
        setGlobalShortcut: vi.fn(),
        getDesktopFeatures,
      };
      return getDesktopFeatures;
    };
    const newAgent = { name: "Open New Agent from anywhere" };

    // An older shell would read and save "show" for any id.
    mocks.floatingComposer = true;
    const oldShellFeatures = shell(false);
    renderPage("/settings/general");
    expect(
      await screen.findByRole("switch", { name: "Show Omnigent from anywhere" }),
    ).toBeInTheDocument();
    // Let the New Agent row's own check answer before asserting it stayed away.
    await waitFor(() => expect(oldShellFeatures).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByRole("switch", newAgent)).toBeNull();
    expect(getGlobalShortcut).not.toHaveBeenCalledWith("floatingComposer");
    cleanup();

    mocks.floatingComposer = false;
    shell(true);
    renderPage("/settings/general");
    await screen.findByRole("switch", { name: "Show Omnigent from anywhere" });
    expect(screen.queryByRole("switch", newAgent)).toBeNull();
    cleanup();

    mocks.floatingComposer = true;
    shell(true);
    renderPage("/settings/general");
    expect(await screen.findByRole("switch", newAgent)).toBeChecked();
    expect(getGlobalShortcut).toHaveBeenCalledWith("floatingComposer");
  });

  it("offers the right sidebar window setting in Desktop app only on shells that have it", async () => {
    const name = { name: "Fit the window to the right panel" };
    const newAgent = { name: "Open New Agent from anywhere" };
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    const rightSidebarWindow = {
      getWidensWindow: vi.fn().mockResolvedValue(false),
      setWidensWindow: vi.fn().mockResolvedValue(true),
      opened: vi.fn(),
      closed: vi.fn(),
    };
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow,
    };
    // A shell without global shortcuts still gets the Desktop app group for this setting.
    renderPage("/settings/general");
    const group = screen.getByTestId("settings-group-desktop-app");
    await waitFor(() => expect(within(group).getByRole("switch", name)).toBeEnabled());
    expect(within(group).queryByRole("switch", newAgent)).toBeNull();
  });

  it("offers the kanban board switch under Composer only when the server has the board", () => {
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-projects")).toBeNull();
    cleanup();

    mocks.projectKanban = true;
    renderPage("/settings/general");
    const projects = screen.getByTestId("settings-group-projects");
    expect(screen.getByTestId("settings-group-composer").nextElementSibling).toBe(projects);
    const toggle = within(projects).getByRole("switch", { name: "Kanban board views" });
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_BOARD_STORAGE_KEY)).toBe("false");
    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_BOARD_STORAGE_KEY)).toBeNull();
  });

  it("renders session auto-rename enabled by default", async () => {
    renderPage("/settings/general");

    expect(await screen.findByTestId("background-session-titles-toggle")).toBeChecked();
  });

  it("keeps the real Keep-warm host matrix outside the ordinary group width cap", async () => {
    mocks.hosts = [
      { host_id: "h1", name: "Hawk" },
      { host_id: "h2", name: "Owl" },
    ];
    mocks.authenticatedFetch.mockImplementation(
      async (input: string) =>
        new Response(
          JSON.stringify(
            input.endsWith("/keep_warm/convert")
              ? {
                  layers: {
                    corner: {},
                    hosts: { "": {}, h1: {}, h2: {} },
                    agents: {},
                    cells: {},
                    hostWins: {},
                  },
                  already: true,
                }
              : input.endsWith("/harnesses")
                ? { data: [], capabilities_by_harness: {} }
                : input.endsWith("/model-connections")
                  ? { connections: [], can_manage: false }
                  : { preferences: { settings: {} } },
          ),
          { status: 200 },
        ),
    );
    renderPage("/settings/general#keep-warm");
    const table = await screen.findByRole("table", {
      name: "Keep-warm by agent and host",
    });
    for (const hostLabel of ["No host", "Hawk", "Owl"])
      expect(
        within(table).getByRole("columnheader", { name: new RegExp(hostLabel) }),
      ).toBeInTheDocument();
    expect(table.closest('[data-testid="settings-group-keep-warm"]')).toHaveClass("max-w-none");
  });

  it("keeps the nested saved-context matrix outside the ordinary group width cap", async () => {
    mocks.realContextUsage = true;
    const previous = useChatStore.getState();
    useChatStore.setState({
      boundAgentName: "A",
      sessionHarness: "pi",
      llmModel: "m",
      conversationId: null,
    });
    writeUsageContextPreferences({
      ...DEFAULT_USAGE_CONTEXT_PREFERENCES,
      overrides: Object.fromEntries(
        ["A", "B", "C", "D"].map((agentName) => [
          usageContextLevelKey({ hostId: "", agentName, harness: "pi", model: "" }, "column"),
          { contextWindowTokens: 1000, autoCompactBufferTokens: 100 },
        ]),
      ),
    });
    try {
      renderPage("/settings/general#context-usage");
      const table = await screen.findByRole("table", { name: "Context limits" });
      expect(within(table).getAllByRole("rowheader")).toHaveLength(5);
      for (const agentName of ["A", "B", "C", "D"])
        expect(
          within(table).getByRole("button", {
            name: new RegExp(`^Edit ${agentName}, all computers:`),
          }),
        ).toBeInTheDocument();
      expect(table.closest('[data-testid="settings-group-context-usage"]')).toHaveClass(
        "max-w-none",
      );
    } finally {
      cleanup();
      useChatStore.setState({
        boundAgentName: previous.boundAgentName,
        sessionHarness: previous.sessionHarness,
        llmModel: previous.llmModel,
        conversationId: previous.conversationId,
      });
    }
  });

  it.each([
    [true, true],
    [false, false],
  ])("shows title instructions only when the server stores them (%s)", async (supported, shown) => {
    mocks.sessionTitleInstructions = supported;
    renderPage("/settings/general");
    const sessions = await screen.findByTestId("settings-group-sessions");

    expect(within(sessions).queryByTestId("mock-session-title-instructions") !== null).toBe(shown);
  });

  it("persists session auto-rename changes", async () => {
    renderPage("/settings/general");
    const toggle = await screen.findByTestId("background-session-titles-toggle");

    fireEvent.click(toggle);

    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY)).toBe("off");
  });

  it("opens sub-agents full screen by default in General Sessions and persists the panel setting", async () => {
    renderPage("/settings/general");
    const toggle = await screen.findByTestId("open-subagents-in-panel-toggle");
    expect(screen.getByTestId("settings-group-sessions")).toContainElement(toggle);
    expect(toggle).toHaveAccessibleName("Open sub-agents in the Workspace panel");
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(localStorage.getItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY)).toBe("on");

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY)).toBeNull();

    // A save that storage refuses leaves the switch showing what is stored.
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("asks before terminal copying by default and explains the scope", () => {
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    expect(select).toHaveValue("ask");
    expect(screen.getByText("Copying from terminals")).toBeInTheDocument();
    expect(
      screen.getByText("Choose when terminals can copy to your clipboard."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "About Copying from terminals" }));
    const help = screen.getByRole("tooltip");
    expect(help).toHaveTextContent(/Control copying from all sessions/);
    expect(help).toHaveTextContent(/Allowing it lets terminal programs silently replace/);
    expect(help).toHaveTextContent(/all sessions and terminals on this server/);
    expect(help).toHaveTextContent(/this browser or app/);
    expect(within(select).getByRole("option", { name: "Allow copying" })).toBeInTheDocument();
    expect(within(select).getByRole("option", { name: "Block copying" })).toBeInTheDocument();
  });

  it("persists terminal clipboard choices and can revoke copying", () => {
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    fireEvent.change(select, { target: { value: "allow" } });
    expect(select).toHaveValue("allow");
    expect(readTerminalClipboardPreference()).toBe("allow");

    fireEvent.change(select, { target: { value: "block" } });
    expect(select).toHaveValue("block");
    expect(readTerminalClipboardPreference()).toBe("block");

    fireEvent.change(select, { target: { value: "ask" } });
    expect(select).toHaveValue("ask");
    expect(readTerminalClipboardPreference()).toBe("ask");
  });

  it("loads a saved terminal clipboard decision and updates from same-tab changes", () => {
    writeTerminalClipboardPreference("allow");
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    expect(select).toHaveValue("allow");

    act(() => {
      writeTerminalClipboardPreference("ask");
    });
    expect(select).toHaveValue("ask");
  });

  it("updates the terminal clipboard control when another tab changes its decision", () => {
    renderPage("/settings/general");
    const key = `omnigent:terminal-clipboard:v1:${JSON.stringify(host.getOmnigentServerIdentity())}`;
    localStorage.setItem(key, "block");
    fireEvent(window, new StorageEvent("storage", { key, storageArea: localStorage }));
    expect(screen.getByTestId("terminal-clipboard-preference-select")).toHaveValue("block");
  });

  it("disables remembered clipboard preferences when the server identity is unavailable", () => {
    vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue(null);
    renderPage("/settings/general");

    expect(screen.getByTestId("terminal-clipboard-preference-select")).toBeDisabled();
    expect(
      screen.getByText("This connection asks separately for each terminal."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "About Copying from terminals" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      "This connection can’t remember clipboard permissions. You can still allow or block copying for each open terminal.",
    );
  });

  it("does not claim terminal clipboard permission was saved when storage fails", () => {
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    try {
      fireEvent.change(select, { target: { value: "allow" } });
      expect(select).toHaveValue("ask");
      expect(screen.getByRole("alert")).toHaveTextContent("Your previous setting is unchanged.");
    } finally {
      write.mockRestore();
    }

    fireEvent.change(select, { target: { value: "allow" } });
    expect(select).toHaveValue("allow");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps current composer guidance visible and detailed help beside the control", () => {
    renderPage("/settings/general");
    const toggle = screen.getByTestId("composer-submit-with-mod-enter-toggle");
    const descriptionId = toggle.getAttribute("aria-describedby");
    const description = descriptionId ? document.getElementById(descriptionId) : null;
    expect(description).toHaveTextContent("Enter sends; Shift+Enter adds a line.");
    expect(description).not.toHaveClass("max-md:hidden");
    const help = screen.getByRole("button", {
      name: /About Submit with (?:⌘|Ctrl) \+ Enter on desktop/,
    });
    expect(help).not.toHaveClass("md:hidden");
    fireEvent.click(help);
    expect(screen.getByRole("tooltip")).toHaveTextContent(/On: Enter inserts a newline/);
    expect(toggle).toHaveAccessibleName(/Submit with (?:⌘|Ctrl) \+ Enter on desktop/);
  });

  it("renders the Appearance section and applies a theme on card click", () => {
    renderPage("/settings/appearance");
    const heading = screen.getByRole("heading", { name: "Appearance" });
    expect(heading).toHaveClass("font-medium");
    expect(heading).not.toHaveClass("font-semibold");
    expect(heading.closest("section")?.parentElement).toHaveClass("max-w-4xl", "px-4", "md:px-8");
    expect(screen.getByRole("button", { name: "About Interface font size" })).not.toHaveClass(
      "md:hidden",
    );
    fireEvent.click(screen.getByRole("button", { name: "About Interface font size" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      "Sets interface and conversation text. Icons and spacing stay fixed.",
    );
    expect(screen.getByText("Saved on this device.")).toBeInTheDocument();
    for (const testId of [
      "settings-group-theme",
      "settings-group-chat",
      "settings-group-sidebar",
      "settings-group-interface-type",
      "settings-group-code-type",
      "settings-group-data",
    ]) {
      expect(screen.getByTestId(testId).lastElementChild).toHaveClass(
        "rounded-xl",
        "border",
        "border-border",
        "bg-card",
      );
    }
    expect(screen.getByTestId("color-theme-editor")).toHaveClass("bg-transparent");
    expect(screen.getByTestId("color-theme-editor")).not.toHaveClass("bg-card");
    // System is selected (theme = "system").
    expect(screen.getByTestId("theme-system")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveClass("border");
    expect(screen.getByTestId("transcript-view-default-chat")).not.toHaveClass("border-2");
    fireEvent.click(screen.getByTestId("theme-dark"));
    expect(mocks.setTheme).toHaveBeenCalledWith("dark");
  });

  it("keeps the other session markers in Appearance without the Agent badges switch", () => {
    renderPage("/settings/appearance");

    expect(screen.queryByRole("switch", { name: "Show Agent badges" })).not.toBeInTheDocument();
    const sessionMarkers = within(screen.getByTestId("settings-group-session-markers"));
    expect(
      sessionMarkers.getByRole("switch", { name: "Show session title in the mobile top bar" }),
    ).toBeVisible();
    expect(
      sessionMarkers.getByRole("switch", { name: "Show Goal markers in the session list" }),
    ).toBeVisible();
    expect(sessionMarkers.getByTestId("host-colors-settings")).toBeVisible();
  });

  it("opens the moved context controls from the old deep link", async () => {
    renderPage("/settings/context-usage");
    const toggle = await screen.findByTestId("compact-progress-indicator-toggle");

    expect(screen.getByRole("heading", { name: "Usage & boards" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Context limits" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/settings/usage");
    expect(screen.getByTestId("context-usage-settings")).toHaveTextContent(
      "Context source and overrides",
    );
    expect(screen.getByTestId("context-usage-settings")).toHaveTextContent(
      "Show provider usage limits",
    );
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem(CONTEXT_INDICATOR_STORAGE_KEY)).toBeNull();

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(localStorage.getItem(CONTEXT_INDICATOR_STORAGE_KEY)).toBe("compact");
  });

  it("moves the old Idle CLI deep link to the page that holds it", async () => {
    // Idle CLI lives on each Host's card on /system: no General group is left
    // to open, and the redirect carries the reader there.
    renderPage("/settings/runtime-resources");

    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/system"));
    expect(screen.queryByTestId("cli-retention-settings")).toBeNull();
  });

  it("places polling in General Sessions and Mobile controls in its own section", async () => {
    const shortcuts = renderPage("/settings/shortcuts");
    expect(screen.getByRole("heading", { name: "Keyboard shortcuts" })).toBeInTheDocument();
    expect(screen.queryByTestId("session-navigation-settings")).toBeNull();
    expect(screen.queryByLabelText("Show key bar on this page")).toBeNull();
    shortcuts.unmount();

    const navigation = renderPage("/settings/navigation", <FullLocationProbe />);
    await waitFor(() =>
      expect(screen.getByTestId("full-location").textContent).toBe(
        "/settings/general#session-polling",
      ),
    );
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByTestId("session-navigation-settings")).toBeInTheDocument();
    navigation.unmount();

    renderPage("/settings/mobile-controls");
    expect(screen.getByRole("heading", { name: "Mobile controls" })).toBeInTheDocument();
    expect(screen.getByLabelText("Show key bar on this page")).toBeInTheDocument();
  });

  it("opens the embedded host's theme settings in a new tab", () => {
    mocks.isEmbedded = true;
    const url = "https://workspace.example.com/settings/user/preferences";
    vi.spyOn(host, "getOmnigentThemeSettingsUrl").mockReturnValue(url);
    renderPage("/settings/appearance");

    expect(screen.queryByTestId("theme-system")).not.toBeInTheDocument();
    for (const name of ["Open Databricks preferences"]) {
      const link = screen.getByRole("link", { name });
      expect(link).toHaveAttribute("href", url);
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noreferrer");
    }
    const link = screen.getByRole("link", { name: "Open Databricks preferences" });
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it("keeps System, Light and Dark in the embedded Electron app", () => {
    mocks.isEmbedded = true;
    Object.defineProperty(window, "omnigentDesktop", {
      value: { kind: "electron" },
      configurable: true,
    });
    renderPage("/settings/appearance");

    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "System",
      }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "Light",
      }),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "Dark",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Databricks appearance settings" }),
    ).not.toBeInTheDocument();
  });

  it("renders the Terminal theme radiogroup with auto selected by default", () => {
    renderPage("/settings/appearance");
    expect(screen.getByRole("radiogroup", { name: "Terminal theme" })).toHaveClass("inline-flex");
    expect(screen.getByText("Terminal theme").closest("[data-testid]")).toHaveAttribute(
      "data-testid",
      "settings-group-theme",
    );
    expect(screen.getByTestId("terminal-theme-auto")).toHaveClass("size-9");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAccessibleName("Match app");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:terminal-theme")).toBeNull();
  });

  it("renders Mode as a compact monitor, sun, and moon segmented control", async () => {
    renderPage("/settings/appearance");

    expect(screen.getByRole("radiogroup", { name: "Mode" })).toHaveClass(
      "inline-flex",
      "gap-0.5",
      "p-0.5",
    );
    expect(screen.getByTestId("theme-system")).toHaveClass("size-9");
    expect(screen.getByTestId("theme-system")).toHaveAccessibleName("System");
    expect(screen.getByTestId("theme-system")).not.toHaveAttribute("title");
    expect(screen.getByTestId("theme-system").querySelector(".lucide-monitor")).toBeInTheDocument();
    expect(screen.getByTestId("theme-light").querySelector(".lucide-sun")).toBeInTheDocument();
    expect(screen.getByTestId("theme-dark").querySelector(".lucide-moon")).toBeInTheDocument();

    fireEvent.focus(screen.getByTestId("theme-system"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("System");
  });

  it("renders Color theme before Terminal theme", () => {
    renderPage("/settings/appearance");
    const terminal = screen.getByText("Terminal theme");
    const color = screen.getByText("Color theme");
    expect(color.compareDocumentPosition(terminal) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("persists dark and light terminal theme choices on card click", () => {
    renderPage("/settings/appearance");

    fireEvent.click(screen.getByTestId("terminal-theme-dark"));
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("dark");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "false");

    fireEvent.click(screen.getByTestId("terminal-theme-light"));
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("light");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "false");
  });

  it("reflects a stored light terminal theme on mount", () => {
    localStorage.setItem("omnigent:terminal-theme", "light");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "false");
  });

  it("defaults transcripts to Chat and persists a Terminal default", () => {
    renderPage("/settings/appearance");

    expect(screen.getByRole("radiogroup", { name: "Default transcript view" })).toBeInTheDocument();
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBeNull();

    fireEvent.click(screen.getByTestId("transcript-view-default-terminal"));
    expect(screen.getByTestId("transcript-view-default-terminal")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBe("terminal");
  });

  it("selects and persists the default Workspace tab", () => {
    renderPage("/settings/appearance");

    const group = screen.getByRole("radiogroup", { name: "Default Workspace tab" });
    const options = within(group).getAllByRole("radio");
    expect(options).toHaveLength(5);
    ["Files", "Changes", "Pull Requests", "Agents", "Tasks"].forEach((label, index) => {
      expect(options[index]).toHaveAccessibleName(label);
    });
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();

    fireEvent.click(screen.getByTestId("workspace-tab-default-subagents"));
    expect(screen.getByTestId("workspace-tab-default-subagents")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", {
        name: "Sidebar preview: Agents, Files, Changes, Pull Requests, Tasks pinned.",
      }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("subagents");
  });

  it("widens the Workspace rail for content by default and persists a toggle off", () => {
    renderPage("/settings/appearance");

    const toggle = screen.getByTestId("widen-workspace-for-content-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(readWidenWorkspaceForContent()).toBe(true);

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(readWidenWorkspaceForContent()).toBe(false);
  });

  it("seeds the preferred Workspace tab and restores it when repinned", () => {
    localStorage.setItem("omnigent:default-workspace-tab", "changes");
    renderPage("/settings/appearance");

    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", {
        name: "Sidebar preview: Changes, Files, Pull Requests, Agents, Tasks pinned.",
      }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("changes");
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });

  it("lets every workspace page be unpinned, remembers the choice, and selects a pinned default", () => {
    writeSessionWorkspaceState("file", {
      rightRailTab: "files",
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    writeSessionWorkspaceState("browser", {
      rightRailTab: "browser",
      openBrowsers: ["one"],
      selectedBrowserId: "one",
    });
    const page = renderPage("/settings/appearance");
    for (const label of ["Files", "Changes", "Pull Requests", "Tasks", "Agents"]) {
      const toggle = screen.getByRole("button", { name: `Pin ${label}` });
      expect(toggle).toHaveAttribute("aria-pressed", "true");
      fireEvent.click(toggle);
      expect(toggle).toHaveAttribute("aria-pressed", "false");
      expect(screen.queryByRole("radio", { name: label })).toBeNull();
    }
    expect(screen.queryByRole("radiogroup", { name: "Default Workspace tab" })).toBeNull();
    expect(
      screen.getByRole("img", { name: "Sidebar preview: all pages in the + menu." }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBe("[]");

    page.unmount();
    renderPage("/settings/appearance");
    expect(screen.getByRole("button", { name: "Pin Files" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", { name: "Sidebar preview: Changes pinned." }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();
    expect(readSessionWorkspaceState("file")).toEqual({
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    expect(readSessionWorkspaceState("browser")).toEqual({
      rightRailTab: "browser",
      openBrowsers: ["one"],
      selectedBrowserId: "one",
    });
  });

  it("renders the color theme dropdown, defaults to Omnigent, and applies a palette on change", () => {
    localStorage.clear();
    renderPage("/settings/appearance");

    const select = screen.getByTestId("color-theme-select") as HTMLSelectElement;
    // Nothing stored → the default (Omnigent) palette is selected and no
    // data-theme override is applied to the document.
    expect(select.value).toBe("omni");
    expect(document.documentElement.getAttribute("data-theme")).toBeNull();

    // Choosing a palette applies it live to <html> and persists it.
    fireEvent.change(select, { target: { value: "github" } });
    expect(select.value).toBe("github");
    expect(document.documentElement.getAttribute("data-theme")).toBe("github");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("github"));
  });

  it("saves this device's Pane corners choice from its dropdown, where the design exists", () => {
    mocks.workspaceSidebarV2 = true;
    onTestFinished(() => void paneCornersPreference.write("automatic"));
    renderPage("/settings/appearance");
    const select = screen.getByTestId("pane-corners-select") as HTMLSelectElement;
    expect(select.value).toBe("automatic");

    fireEvent.change(select, { target: { value: "floating" } });
    expect(select.value).toBe("floating");
    expect(paneCornersPreference.read()).toBe("floating");
    expect(localStorage.getItem(PANE_CORNERS_STORAGE_KEY)).toContain("floating");
  });

  it("creates and applies a custom theme when a guided color control changes", () => {
    renderPage("/settings/appearance");
    const select = screen.getByTestId("color-theme-select") as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "github" } });

    fireEvent.click(screen.getByTestId("custom-theme-accent-trigger"));
    const accent = screen.getByTestId("custom-theme-accent-input") as HTMLInputElement;
    expect(accent.value).toBe("#0969DA");
    fireEvent.change(accent, { target: { value: "#2563eb" } });

    expect(select.value).toBe("custom");
    expect(document.documentElement.getAttribute("data-theme")).toBe("custom");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("custom"));
    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      basePalette: "github",
      accent: "#2563eb",
      darkAccent: "#58a6ff",
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#2563eb",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-light-sidebar-active")).toBe(
      "rgba(37, 99, 235, 0.12)",
    );
    expect(
      document.documentElement.style.getPropertyValue("--custom-light-sidebar-active-foreground"),
    ).toBe("#2563eb");
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#58a6ff",
    );
  });

  it("edits only dark custom colors while dark mode is active", () => {
    mocks.theme = "dark";
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "github" },
    });

    fireEvent.click(screen.getByTestId("custom-theme-accent-trigger"));
    const accent = screen.getByTestId("custom-theme-accent-input") as HTMLInputElement;
    expect(accent.value).toBe("#58A6FF");
    fireEvent.change(accent, { target: { value: "#f59e0b" } });

    fireEvent.click(screen.getByTestId("custom-theme-tint-trigger"));
    const tint = screen.getByTestId("custom-theme-tint-input") as HTMLInputElement;
    expect(tint.value).toBe("#0D1117");
    fireEvent.change(tint, { target: { value: "#160e24" } });

    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      basePalette: "github",
      accent: "#0969da",
      darkAccent: "#f59e0b",
      tint: "#f6f8fa",
      darkTint: "#160e24",
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#0969da",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#f59e0b",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-sidebar-active")).toBe(
      "rgba(245, 158, 11, 0.12)",
    );
    expect(
      document.documentElement.style.getPropertyValue("--custom-dark-sidebar-active-foreground"),
    ).toBe("#f59e0b");
    expect(document.documentElement.style.getPropertyValue("--custom-dark-background")).toBe(
      "#160e24",
    );
  });

  it("keeps the preset primary color when contrast creates a custom theme", () => {
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "github" },
    });

    fireEvent.change(screen.getByTestId("custom-theme-contrast"), {
      target: { value: "68" },
    });

    expect(document.documentElement.getAttribute("data-theme")).toBe("custom");
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#0969da",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#58a6ff",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-background")).toBe(
      "#0d1117",
    );
  });

  it("restores Dracula surfaces when contrast returns to 50", () => {
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "dracula" },
    });

    const contrast = screen.getByTestId("custom-theme-contrast");
    fireEvent.change(contrast, { target: { value: "53" } });
    fireEvent.change(contrast, { target: { value: "50" } });

    const style = document.documentElement.style;
    expect(style.getPropertyValue("--custom-light-background")).toBe("#f7f5fd");
    expect(style.getPropertyValue("--custom-light-card")).toBe("#ffffff");
    expect(style.getPropertyValue("--custom-light-sidebar")).toBe("#f3f0fa");
    expect(style.getPropertyValue("--custom-light-border")).toBe("#e6e0f2");
    expect(style.getPropertyValue("--custom-light-brand-accent")).toBe("#d6409f");
  });

  it("persists the shared contrast and translucent-sidebar controls", () => {
    renderPage("/settings/appearance");

    fireEvent.change(screen.getByTestId("custom-theme-contrast"), {
      target: { value: "68" },
    });
    fireEvent.click(screen.getByTestId("custom-theme-translucent-sidebar"));

    expect(screen.getByTestId("custom-theme-contrast")).toHaveStyle({
      "--range-progress": "68%",
    });
    expect(screen.getByTestId("color-theme-select")).toHaveValue("custom");
    expect(screen.getByTestId("custom-theme-contrast-value")).toHaveTextContent("68");
    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      contrast: 68,
      translucentSidebar: true,
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-sidebar")).toMatch(
      /^rgba\(/,
    );
    expect(document.documentElement).toHaveAttribute("data-custom-translucent-sidebar");
  });

  it("moves the mode selection with arrow keys (radiogroup keyboard nav)", () => {
    renderPage("/settings/appearance");

    // Arrow keys move within the mode radiogroup and select as focus moves (the
    // WAI-ARIA radiogroup pattern). themeCards order is System / Light / Dark,
    // so ArrowRight from System selects Light.
    const system = screen.getByTestId("theme-system");
    system.focus();
    fireEvent.keyDown(system, { key: "ArrowRight" });

    expect(mocks.setTheme).toHaveBeenCalledWith("light");
  });

  it("shows the default UI font size and steps it up, persisting the choice", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;
    // No stored preference uses the 14px desktop default.
    expect(input.value).toBe("14");
    expect(screen.queryByText(/^Interface \d+px · Messages/)).not.toBeInTheDocument();
    expect(screen.getByTestId("ui-font-size-inc").querySelector("svg")).toHaveClass("ui-icon");

    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    expect(input.value).toBe("15");
    // The choice is persisted so it survives a refresh.
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("15");
    // The discrete desktop size is applied live to the document root.
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("15px");
  });

  it("keeps the applied font size current through rotation and edits", () => {
    let narrow = true;
    const widthChanges = new Set<() => void>();
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      get matches() {
        return query === UI_FONT_SIZE_MOBILE_QUERY && narrow;
      },
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
      addEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChanges.add(callback as () => void);
      },
      removeEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChanges.delete(callback as () => void);
      },
    }));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input");
    expect(input).toHaveValue(15);
    act(() => {
      narrow = false;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(14);
    fireEvent.focus(input);
    fireEvent.blur(input);
    expect(localStorage.getItem("omnigent:ui-font-size")).toBeNull();
    expect(input).toHaveValue(14);
    act(() => {
      narrow = true;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(15);
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    expect(input).toHaveValue(16);
    act(() => {
      narrow = false;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(16);
  });

  it("retains the applied font size when saving a font choice fails", () => {
    localStorage.setItem("omnigent:ui-font-size", "18");
    let widthChange = () => {};
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      matches: query === UI_FONT_SIZE_MOBILE_QUERY,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChange = callback as () => void;
      },
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    renderPage("/settings/appearance");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    fireEvent.click(screen.getByTestId("ui-font-size-dec"));
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("17px");
    act(() => widthChange());
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
    cleanup();
    renderPage("/settings/appearance");
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
  });

  it("disables the steppers at the min and max bounds", () => {
    localStorage.setItem("omnigent:ui-font-size", "18");
    renderPage("/settings/appearance");
    // At the 18px max, only the increase button is disabled.
    expect(screen.getByTestId("ui-font-size-inc")).toBeDisabled();
    expect(screen.getByTestId("ui-font-size-dec")).not.toBeDisabled();

    cleanup();
    localStorage.setItem("omnigent:ui-font-size", "11");
    renderPage("/settings/appearance");
    // At the 11px min, only the decrease button is disabled.
    expect(screen.getByTestId("ui-font-size-dec")).toBeDisabled();
    expect(screen.getByTestId("ui-font-size-inc")).not.toBeDisabled();
  });

  it("shows the empty font family default and applies + persists a typed name", () => {
    localStorage.clear();
    document.documentElement.style.removeProperty("--ui-font-family");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-family-input") as HTMLInputElement;
    // No stored preference → empty input, System-default placeholder, no override.
    expect(input.value).toBe("");
    expect(input.placeholder).toBe("System default");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    // Reset has nothing to do at the default.
    expect(screen.getByTestId("ui-font-family-reset")).toBeDisabled();

    fireEvent.change(input, { target: { value: "Inter" } });
    expect(input.value).toBe("Inter");
    // The choice is persisted so it survives a refresh...
    expect(localStorage.getItem("omnigent:ui-font-family")).toBe(JSON.stringify("Inter"));
    // ...and applied live to the document root, with the system stack appended
    // so an uninstalled/partial name degrades to the default sans, not serif.
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe(
      "Inter, var(--font-sans)",
    );
    expect(screen.getByTestId("ui-font-family-reset")).not.toBeDisabled();
  });

  it("reset restores the system default font family", () => {
    localStorage.setItem("omnigent:ui-font-family", JSON.stringify("Georgia"));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-family-input") as HTMLInputElement;
    // The control reflects the stored preference on mount.
    expect(input.value).toBe("Georgia");

    fireEvent.click(screen.getByTestId("ui-font-family-reset"));
    // Reset clears the field, the applied property, and the stored key.
    expect(input.value).toBe("");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    expect(localStorage.getItem("omnigent:ui-font-family")).toBeNull();
  });

  it("resets device theme, layout, right-panel widths and typography without clearing sidebar width or harness prefs", () => {
    localStorage.clear();
    localStorage.setItem(
      "omnigent:panel-size-preferences",
      JSON.stringify({
        sidebarWidthPx: 300,
        inlinePanelWidthPx: 640,
        inlinePanelKindWidthsPx: { subagents: 700 },
        inlinePanelChatReserveWidthPx: 720,
        chatPreferredWidthPx: 1200,
      }),
    );
    renderPage("/settings/appearance");
    expect(screen.getByRole("spinbutton", { name: "Chat minimum width" })).toHaveValue(720);
    expect(screen.getByRole("spinbutton", { name: "Chat preferred width" })).toHaveValue(1200);
    expect(screen.getByTestId("remembered-panel-widths-trigger")).toHaveTextContent("1 kind");

    // Tweak a representative set of appearance preferences.
    mocks.theme = "dark";
    fireEvent.click(screen.getByTestId("theme-dark"));
    fireEvent.click(screen.getByTestId("terminal-theme-dark"));
    fireEvent.change(screen.getByTestId("color-theme-select") as HTMLSelectElement, {
      target: { value: "github" },
    });
    fireEvent.click(screen.getByTestId("transcript-view-default-terminal"));
    fireEvent.click(screen.getByTestId("workspace-panel-default-open"));
    fireEvent.click(screen.getByTestId("workspace-tab-default-subagents"));
    fireEvent.click(
      screen.getByRole("switch", {
        name: "Use last explicitly selected right rail tab for new sessions",
      }),
    );
    fireEvent.click(screen.getByTestId("widen-workspace-for-content-toggle"));
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    fireEvent.click(screen.getByTestId("fold-assistant-narration-toggle"));
    fireEvent.change(screen.getByTestId("project-folder-page-size-input"), {
      target: { value: "3" },
    });
    fireEvent.click(screen.getByTestId("project-folder-collapse-toggle"));
    fireEvent.click(screen.getByTestId("session-row-quick-actions-toggle"));
    const folderPagination = renderHook(() => [
      useProjectFolderCollapse(),
      useProjectFolderPageSize(),
    ]);
    expect(folderPagination.result.current).toEqual([false, 3]);
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    fireEvent.change(screen.getByTestId("ui-font-family-input") as HTMLInputElement, {
      target: { value: "Inter" },
    });
    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    fireEvent.change(screen.getByTestId("code-font-family-input") as HTMLInputElement, {
      target: { value: "Fira Code" },
    });
    fireEvent.click(screen.getByTestId("heavier-code-text-toggle"));
    localStorage.setItem("omnigent:hidden-picker-agents", '["polly"]');
    // Code block wrap is toggled from a code block, not this page.
    act(() => writeCodeBlockWordWrap(false));
    const codeWrap = renderHook(() => useCodeBlockWordWrap());
    expect(codeWrap.result.current).toBe(false);

    // Sanity: the non-default choices were persisted.
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("dark");
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBe("terminal");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("github"));
    expect(localStorage.getItem("omnigent:default-workspace-panel")).toBe("open");
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("subagents");
    expect(localStorage.getItem("omnigent:new-session-inherit-right-rail-tab")).toBe("0");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("16");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("15");
    expect(localStorage.getItem("omnigent:code-font-weight")).toBe("500");
    localStorage.setItem("omnigent:hide-unconfigured-harnesses", "true");
    expect(localStorage.getItem("omnigent:fold-assistant-narration")).toBe("true");
    expect(screen.getByTestId("fold-assistant-narration-toggle")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:session-row-quick-actions")).toBe("false");
    expect(screen.getByTestId("session-row-quick-actions-toggle")).toHaveAttribute(
      "aria-checked",
      "false",
    );

    // Open the confirmation dialog and confirm the reset.
    fireEvent.click(screen.getByTestId("reset-appearance-button"));
    fireEvent.click(screen.getByTestId("reset-appearance-confirm"));

    // Mode is restored to "system".
    expect(mocks.setTheme).toHaveBeenCalledWith("system");

    // Fonts are back to their defaults.
    expect((screen.getByTestId("ui-font-size-input") as HTMLInputElement).value).toBe("14");
    expect((screen.getByTestId("ui-font-family-input") as HTMLInputElement).value).toBe("");
    expect((screen.getByTestId("code-font-size-input") as HTMLInputElement).value).toBe("13");
    expect((screen.getByTestId("code-font-family-input") as HTMLInputElement).value).toBe("");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBeNull();
    expect(localStorage.getItem("omnigent:code-font-size")).toBeNull();
    expect(localStorage.getItem("omnigent:code-font-weight")).toBeNull();
    expect(localStorage.getItem(CODE_BLOCK_WORD_WRAP_STORAGE_KEY)).toBeNull();
    expect(codeWrap.result.current).toBe(true);

    // Color theme is back to Omnigent.
    expect((screen.getByTestId("color-theme-select") as HTMLSelectElement).value).toBe("omni");
    expect(document.documentElement.getAttribute("data-theme")).toBeNull();

    // Terminal theme, transcript view and workspace defaults are restored.
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("workspace-panel-default-collapsed")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();
    expect(localStorage.getItem("omnigent:new-session-inherit-right-rail-tab")).toBeNull();
    expect(JSON.parse(localStorage.getItem("omnigent:panel-size-preferences") ?? "{}")).toEqual({
      sidebarWidthPx: 300,
    });
    expect(screen.getByRole("spinbutton", { name: "Chat minimum width" })).toHaveValue(600);
    expect(screen.getByRole("spinbutton", { name: "Chat preferred width" })).toHaveValue(900);
    expect(screen.getByTestId("remembered-panel-widths-trigger")).toHaveTextContent("0 kinds");
    expect(
      screen.getByRole("switch", {
        name: "Use last explicitly selected right rail tab for new sessions",
      }),
    ).toBeChecked();
    expect(localStorage.getItem("omnigent:hide-unconfigured-harnesses")).toBe("true");
    expect(screen.getByTestId("widen-workspace-for-content-toggle")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBeNull();
    expect(screen.getByRole("button", { name: "Pin Changes" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("fold-assistant-narration-toggle")).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(localStorage.getItem("omnigent:fold-assistant-narration")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBeNull();
    expect(folderPagination.result.current).toEqual([true, 5]);
    expect(localStorage.getItem("omnigent:session-row-quick-actions")).toBeNull();
    expect(screen.getByTestId("session-row-quick-actions-toggle")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:hidden-picker-agents")).toBeNull();
  });

  it("lets you clear and retype the font size without clamping mid-edit", () => {
    localStorage.setItem("omnigent:ui-font-size", "13");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;
    expect(input.value).toBe("13");

    // Deleting a digit leaves "1" — below the 11px min. The box must SHOW "1"
    // (free editing) without snapping to 11 or persisting the transient value.
    fireEvent.change(input, { target: { value: "1" } });
    expect(input.value).toBe("1");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("13");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("");

    // Finishing the number to a valid size applies it live and persists it.
    fireEvent.change(input, { target: { value: "18" } });
    expect(input.value).toBe("18");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("18");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("18px");
  });

  it("clamps a below-min entry to the minimum on blur", () => {
    localStorage.setItem("omnigent:ui-font-size", "16");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: "1" } });
    fireEvent.blur(input);
    // On blur the draft settles to the clamped minimum.
    expect(input.value).toBe("11");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("11");
  });

  it("reverts an empty entry to the committed size on blur", () => {
    localStorage.setItem("omnigent:ui-font-size", "15");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: "" } });
    expect(input.value).toBe("");
    fireEvent.blur(input);
    // An empty field restores the last committed value rather than a bogus one.
    expect(input.value).toBe("15");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("15");
  });

  it("places the Sidebar group after Workspace with Show more on and 5 sessions by default", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const sidebarGroup = screen.getByTestId("settings-group-sidebar");
    expect(screen.getByTestId("settings-group-workspace").nextElementSibling).toBe(sidebarGroup);
    const toggle = within(sidebarGroup).getByRole("switch", {
      name: 'Collapse project sessions behind "Show more"',
    });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(
      within(sidebarGroup).getByRole("spinbutton", { name: 'Sessions to show before "Show more"' }),
    ).toHaveValue(5);
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBeNull();
  });

  it("hides the session count while Show more is off and keeps it for when it returns", () => {
    localStorage.setItem("omnigent:project-folder-page-size", "3");
    renderPage("/settings/appearance");
    const toggle = screen.getByTestId("project-folder-collapse-toggle");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBe("false");
    expect(screen.queryByTestId("project-folder-page-size-input")).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(screen.getByTestId("project-folder-page-size-input")).toHaveValue(3);
  });

  it("saves a custom session count that survives a reload", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("project-folder-page-size-input"), {
      target: { value: "3" },
    });
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBe("3");

    cleanup();
    renderPage("/settings/appearance");
    expect(screen.getByTestId("project-folder-page-size-input")).toHaveValue(3);
  });

  // Other rejected entries are covered by projectFolderPaginationPreferences.test.ts.
  it.each(["51", ""])("keeps the last valid session count when %j is entered", (entry) => {
    localStorage.setItem("omnigent:project-folder-page-size", "7");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("project-folder-page-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: entry } });
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBe("7");
    fireEvent.blur(input);
    expect(input.value).toBe("7");
  });

  it("shows the default code font size and steps it up, persisting the choice", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-size-input") as HTMLInputElement;
    // The code font keeps its own 13px default.
    expect(input.value).toBe("13");

    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    expect(input.value).toBe("14");
    // Persisted under the code-font key (distinct from the chrome font's) so it
    // survives a refresh. It doesn't use --desktop-ui-font-size — the pref
    // reaches the editor/terminal imperatively, not via a CSS variable.
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("14");
  });

  it("disables the code font steppers at the min and max bounds", () => {
    localStorage.setItem("omnigent:code-font-size", "24");
    renderPage("/settings/appearance");
    // At the 24px max, only the increase button is disabled.
    expect(screen.getByTestId("code-font-size-inc")).toBeDisabled();
    expect(screen.getByTestId("code-font-size-dec")).not.toBeDisabled();

    cleanup();
    localStorage.setItem("omnigent:code-font-size", "10");
    renderPage("/settings/appearance");
    // At the 10px min, only the decrease button is disabled.
    expect(screen.getByTestId("code-font-size-dec")).toBeDisabled();
    expect(screen.getByTestId("code-font-size-inc")).not.toBeDisabled();
  });

  it("lets you clear and retype the code font size, clamping below-min on blur", () => {
    localStorage.setItem("omnigent:code-font-size", "13");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-size-input") as HTMLInputElement;
    expect(input.value).toBe("13");

    // Backspacing to "1" is below the 10px min: the box SHOWS "1" (free editing)
    // without snapping or persisting the transient value.
    fireEvent.change(input, { target: { value: "1" } });
    expect(input.value).toBe("1");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("13");

    // Finishing to a valid size applies + persists it.
    fireEvent.change(input, { target: { value: "20" } });
    expect(input.value).toBe("20");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("20");

    // A still-out-of-range draft clamps to the minimum on blur.
    fireEvent.change(input, { target: { value: "2" } });
    fireEvent.blur(input);
    expect(input.value).toBe("10");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("10");
  });

  it("shows the empty code font family default and applies + persists a typed name", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-family-input") as HTMLInputElement;
    // No stored preference → empty input, editor-default placeholder.
    expect(input.value).toBe("");
    expect(input.placeholder).toBe("Editor default");
    // Reset has nothing to do at the default.
    expect(screen.getByTestId("code-font-family-reset")).toBeDisabled();

    fireEvent.change(input, { target: { value: "Fira Code" } });
    expect(input.value).toBe("Fira Code");
    // The choice is persisted under the code-font family key so it survives a refresh.
    expect(localStorage.getItem("omnigent:code-font-family")).toBe(JSON.stringify("Fira Code"));
    expect(screen.getByTestId("code-font-family-reset")).not.toBeDisabled();
  });

  it("reset restores the default code font family", () => {
    localStorage.setItem("omnigent:code-font-family", JSON.stringify("JetBrains Mono"));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-family-input") as HTMLInputElement;
    // The control reflects the stored preference on mount.
    expect(input.value).toBe("JetBrains Mono");

    fireEvent.click(screen.getByTestId("code-font-family-reset"));
    // Reset clears the field and the stored key.
    expect(input.value).toBe("");
    expect(localStorage.getItem("omnigent:code-font-family")).toBeNull();
  });

  it("shows and persists the code font weight", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const toggle = screen.getByTestId("heavier-code-text-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "false");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(localStorage.getItem("omnigent:code-font-weight")).toBe("500");
  });

  it("maps legacy font weights to the supported presets", () => {
    localStorage.setItem("omnigent:code-font-weight", "900");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("heavier-code-text-toggle")).toHaveAttribute("aria-checked", "true");

    cleanup();
    localStorage.setItem("omnigent:code-font-weight", "100");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("heavier-code-text-toggle")).toHaveAttribute("aria-checked", "false");
  });

  it("defaults bare /settings to General regardless of login mode", () => {
    renderPage("/settings");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();

    cleanup();
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    renderPage("/settings");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
  });

  it("renders the Account section at /settings/account for any login session", async () => {
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());

    // Header single-user (no login_url) → the section renders nothing even at
    // its URL.
    cleanup();
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    renderPage("/settings/account");
    expect(screen.queryByText("alice")).toBeNull();
  });

  it("shows account identity after a transient probe recovers without remounting", async () => {
    mocks.me = null;
    const view = renderPage("/settings/account");
    await act(async () => {});
    expect(screen.queryByText("alice")).not.toBeInTheDocument();

    mocks.me = { id: "alice", is_admin: true };
    act(() => {
      for (const listener of identityUpdates) listener();
    });

    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("(admin)")).toBeInTheDocument();
    view.unmount();
    expect(identityUpdates.size).toBe(0);
  });

  it("persists an Updates mode change through the desktop bridge", async () => {
    const { bridge } = installUpdateBridge();

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    const select = screen.getByRole("combobox", { name: "Update mode" }) as HTMLSelectElement;
    expect(select.value).toBe("default");
    fireEvent.change(select, { target: { value: "manual" } });

    await waitFor(() => {
      expect(bridge.setConfig).toHaveBeenCalledWith({ mode: "manual" });
    });
    expect(
      screen.getByRole("switch", { name: "Install downloaded updates on next quit" }),
    ).toBeInTheDocument();
  });

  it("hides the install-on-quit toggle in manual-download delivery mode", async () => {
    installUpdateBridge({ ...DEFAULT_UPDATE_CONFIG, deliveryMode: "manual-download" });

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Update mode" })).toBeInTheDocument();
    expect(
      screen.queryByRole("switch", { name: "Install downloaded updates on next quit" }),
    ).toBeNull();
  });

  it("renders each Updates row from its Settings catalog entry", async () => {
    installUpdateBridge();

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    for (const id of ["update-mode", "install-updates-on-quit", "check-for-updates"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(document.getElementById(settingsDescriptionId(UPDATE_MODE_ENTRY))).toHaveTextContent(
      UPDATE_MODE_ENTRY.description,
    );
    expect(
      screen.getByRole("switch", { name: "Install downloaded updates on next quit" }),
    ).toBeInTheDocument();
  });

  it("surfaces manual update-check failures in Settings", async () => {
    const { bridge, emitStatus } = installUpdateBridge();
    vi.mocked(bridge.check).mockRejectedValueOnce(new Error("Cannot find latest.yml: 404"));

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Check for updates now" }));

    expect(await screen.findByText("Last check failed")).toBeInTheDocument();
    expect(screen.getByText("Cannot find latest.yml: 404")).toBeInTheDocument();

    emitStatus({ state: "checking" });
    await waitFor(() => {
      expect(screen.queryByText("Cannot find latest.yml: 404")).toBeNull();
    });

    emitStatus({ state: "idle", lastError: "Feed provider failed" });
    expect(await screen.findByText("Feed provider failed")).toBeInTheDocument();
  });

  it("unsubscribes from update status events when Settings unmounts", async () => {
    const { unsubscribe } = installUpdateBridge();

    const { unmount } = renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    unmount();

    expect(unsubscribe).toHaveBeenCalledTimes(1);
  });

  it("hides the Updates section outside the Electron shell", () => {
    renderPage("/settings/updates");
    expect(screen.queryByRole("heading", { name: "Updates" })).toBeNull();
  });

  it("renders the Account section under OIDC (accounts off, login_url set)", async () => {
    // #1489: an SSO user must be able to see their identity and sign out.
    mocks.accountsEnabled = false;
    mocks.loginUrl = "/auth/login";
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    // Change password is accounts-only — hidden under OIDC.
    expect(screen.queryByRole("button", { name: /Change password/ })).toBeNull();
    // Sign out is still available.
    expect(screen.getByRole("button", { name: /Sign out/ })).toBeInTheDocument();
  });

  it("renders the Members section at /settings/members when accounts is on", async () => {
    renderPage("/settings/members");
    expect(await screen.findByText("members-page-stub")).toBeInTheDocument();
    expect(screen.queryByText("policies-page-stub")).toBeNull();
  });

  it("renders the Policies section at /settings/policies when accounts is on", async () => {
    renderPage("/settings/policies");
    expect(await screen.findByText("policies-page-stub")).toBeInTheDocument();
    expect(screen.queryByText("members-page-stub")).toBeNull();
  });

  it("renders Admin General at /settings/admin", async () => {
    mocks.nestedAgents = true;
    renderPage("/settings/admin");
    expect(await screen.findByText("admin-general-page-stub")).toBeInTheDocument();
  });

  it("still renders the admin sections when accounts is off (OIDC)", async () => {
    // #1489: Members / Policies are admin surfaces valid under OIDC too. The
    // page itself self-gates to admins (and runs read-only under OIDC); the
    // SettingsPage no longer withholds the section based on accounts_enabled.
    mocks.accountsEnabled = false;
    renderPage("/settings/members");
    expect(await screen.findByText("members-page-stub")).toBeInTheDocument();
  });

  it("no longer links to Members / Policies from the Account section", async () => {
    // They moved to the sidebar nav (Admin group); the Account section — even
    // for an admin — must not re-link to them, or we'd be back to navigating
    // away from /settings.
    mocks.me = { id: "alice", is_admin: true };
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: /Members/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /Policies/ })).toBeNull();
  });

  it("shows an empty default base branch by default and persists a typed value", () => {
    localStorage.clear();
    renderPage("/settings/git");
    expect(screen.getByRole("heading", { name: "Git" })).toBeInTheDocument();
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    expect(screen.getByText("Default base branch").parentElement?.parentElement).toHaveClass(
      "min-w-min",
    );
    // Nothing stored → blank field, so the composer won't auto-fill.
    expect(input.value).toBe("");

    fireEvent.change(input, { target: { value: "main" } });
    expect(input.value).toBe("main");
    // The choice persists so the composer can read it on the next new branch.
    expect(localStorage.getItem("omnigent:default-base-branch")).toBe("main");
  });

  it("reflects a stored default base branch on mount", () => {
    localStorage.setItem("omnigent:default-base-branch", "develop");
    renderPage("/settings/git");
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    expect(input.value).toBe("develop");
  });

  it("clears the default base branch preference when emptied", () => {
    localStorage.setItem("omnigent:default-base-branch", "main");
    renderPage("/settings/git");
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    expect(input.value).toBe("main");

    // Emptying the field turns auto-fill off — the key is removed, not stored blank.
    fireEvent.change(input, { target: { value: "" } });
    expect(input.value).toBe("");
    expect(localStorage.getItem("omnigent:default-base-branch")).toBeNull();
  });

  /** A `/v1/me` response carrying the given worktree location (null = unset). */
  function meResponse(template: string | null): Response {
    return new Response(
      JSON.stringify({
        preferences: {
          settings: template === null ? {} : { worktree_location: { pathTemplate: template } },
        },
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  }

  /** The worktree location PATCH from the mocked fetch, parsed. */
  function worktreeLocationPatch(): { url: string; body: unknown } | undefined {
    const call = mocks.authenticatedFetch.mock.calls.find(
      ([, init]) => (init as RequestInit | undefined)?.method === "PATCH",
    );
    if (!call) return undefined;
    return {
      url: call[0] as string,
      body: JSON.parse((call[1] as RequestInit).body as string),
    };
  }

  it("loads and shows the stored worktree location template", async () => {
    mocks.authenticatedFetch.mockResolvedValue(meResponse("~/worktrees/{repo}/{branch}"));
    renderPage("/settings/git");

    const input = (await screen.findByTestId(
      "settings-worktree-location-input",
    )) as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe("~/worktrees/{repo}/{branch}"));
  });

  it("previews presets and inserts custom variables without saving until requested", async () => {
    mocks.authenticatedFetch.mockResolvedValue(meResponse(null));
    renderPage("/settings/git");
    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "Inside project" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("radio", { name: "Inside project" }));
    expect(screen.getByTestId("settings-worktree-location-example")).toHaveTextContent(
      "/opt/work/project/.worktrees/repo/feature-login",
    );
    expect(worktreeLocationPatch()).toBeUndefined();
    expect(screen.queryByTestId("settings-worktree-location-input")).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "Custom" }));
    const input = screen.getByTestId("settings-worktree-location-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "{entry}/.worktrees/{repo}/" } });
    input.setSelectionRange(input.value.length, input.value.length);
    fireEvent.click(screen.getByRole("button", { name: "Insert branch name" }));
    expect(input).toHaveValue("{entry}/.worktrees/{repo}/{branch}");
    expect(worktreeLocationPatch()).toBeUndefined();
  });

  it("labels custom substitutions as unvalidated sample values without validating locally", async () => {
    mocks.authenticatedFetch.mockResolvedValue(meResponse(null));
    renderPage("/settings/git");
    await waitFor(() => expect(screen.getByRole("radio", { name: "Custom" })).toBeEnabled());
    fireEvent.click(screen.getByRole("radio", { name: "Custom" }));
    fireEvent.change(screen.getByTestId("settings-worktree-location-input"), {
      target: { value: "~/.worktrees/{branch}" },
    });

    const sample = screen.getByTestId("settings-worktree-location-example");
    expect(sample).toHaveTextContent("~/.worktrees/feature-login");
    expect(sample.parentElement).toHaveTextContent("Template with sample values (not validated):");
    expect(screen.getByTestId("settings-worktree-location-save")).toBeEnabled();
    expect(worktreeLocationPatch()).toBeUndefined();
  });

  it("hides sample values while the server rejects the current worktree template", async () => {
    mocks.authenticatedFetch.mockImplementation(async (_url, init) => {
      if ((init as RequestInit | undefined)?.method === "PATCH") {
        return new Response(
          JSON.stringify({ detail: "worktree location template must contain {repo}" }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        );
      }
      return meResponse(null);
    });
    renderPage("/settings/git");
    await waitFor(() => expect(screen.getByRole("radio", { name: "Custom" })).toBeEnabled());
    fireEvent.click(screen.getByRole("radio", { name: "Custom" }));
    const input = screen.getByTestId("settings-worktree-location-input");
    fireEvent.change(input, { target: { value: "{entry}/.worktrees/{branch}" } });
    expect(screen.getByTestId("settings-worktree-location-example")).toBeVisible();
    fireEvent.click(screen.getByTestId("settings-worktree-location-save"));

    expect(await screen.findByTestId("settings-worktree-location-error")).toHaveTextContent(
      "worktree location template must contain {repo}",
    );
    expect(input).toHaveValue("{entry}/.worktrees/{branch}");
    expect(screen.queryByTestId("settings-worktree-location-example")).toBeNull();
    expect(screen.queryByText(/Template with sample values/)).toBeNull();

    fireEvent.change(input, { target: { value: "{entry}/.worktrees/{repo}/{branch}" } });
    expect(screen.queryByTestId("settings-worktree-location-error")).toBeNull();
    expect(screen.getByTestId("settings-worktree-location-example")).toHaveTextContent(
      "/opt/work/project/.worktrees/repo/feature-login",
    );
  });

  it("places Open at latest and the full polling block in General Sessions, outside Shortcuts", () => {
    const general = renderPage("/settings/general");
    const sessions = screen.getByTestId("settings-group-sessions");
    expect(
      within(sessions).getByRole("switch", {
        name: "Scroll to the bottom when opening a session",
      }),
    ).toBeVisible();
    expect(within(sessions).getByLabelText("Polling window")).toBeVisible();
    expect(
      within(sessions).getByRole("switch", {
        name: "Deprioritize background and Goal sessions while polling",
      }),
    ).toBeVisible();
    general.unmount();

    renderPage("/settings/shortcuts");
    fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
      target: { value: "Poll sessions" },
    });
    expect(screen.queryByLabelText("Polling window")).toBeNull();
    expect(
      screen.queryByRole("switch", {
        name: "Deprioritize background and Goal sessions while polling",
      }),
    ).toBeNull();
    expect(
      screen.queryByRole("switch", { name: "Scroll to the bottom when opening a session" }),
    ).toBeNull();
  });

  it("saves the worktree location template and keeps the saved value", async () => {
    mocks.authenticatedFetch.mockImplementation(async (_url, init) => {
      if ((init as RequestInit | undefined)?.method === "PATCH") {
        return new Response(JSON.stringify({ object: "preferences" }), { status: 200 });
      }
      return meResponse(null);
    });
    renderPage("/settings/git");

    await waitFor(() => expect(screen.getByRole("radio", { name: "Custom" })).toBeEnabled());
    fireEvent.click(screen.getByRole("radio", { name: "Custom" }));
    const input = screen.getByTestId("settings-worktree-location-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "{entry}/.worktrees/{repo}/{branch}" } });
    fireEvent.click(screen.getByTestId("settings-worktree-location-save"));

    await waitFor(() =>
      expect(worktreeLocationPatch()).toEqual({
        url: "/v1/me/preferences/worktree_location",
        body: { value: { pathTemplate: "{entry}/.worktrees/{repo}/{branch}" } },
      }),
    );
    expect(screen.queryByTestId("settings-worktree-location-error")).toBeNull();
    expect(input).toHaveValue("{entry}/.worktrees/{repo}/{branch}");
  });

  it("shows a refused template and keeps the draft", async () => {
    mocks.authenticatedFetch.mockImplementation(async (_url, init) => {
      if ((init as RequestInit | undefined)?.method === "PATCH") {
        return new Response(
          JSON.stringify({ detail: "worktree location template must contain {branch}" }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        );
      }
      return meResponse(null);
    });
    renderPage("/settings/git");

    await waitFor(() => expect(screen.getByRole("radio", { name: "Custom" })).toBeEnabled());
    fireEvent.click(screen.getByRole("radio", { name: "Custom" }));
    const input = screen.getByTestId("settings-worktree-location-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "wt/{repo}" } });
    fireEvent.click(screen.getByTestId("settings-worktree-location-save"));

    expect(await screen.findByTestId("settings-worktree-location-error")).toHaveTextContent(
      "worktree location template must contain {branch}",
    );
    // The draft stays so the user can fix the refused template in place.
    expect(input).toHaveValue("wt/{repo}");
    fireEvent.change(input, { target: { value: "{entry}/.worktrees/{repo}/{branch}" } });
    expect(screen.queryByTestId("settings-worktree-location-error")).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "Next to repository" }));
    expect(screen.getByTestId("settings-worktree-location-save")).toBeDisabled();
    expect(screen.queryByTestId("settings-worktree-location-error")).toBeNull();
  });

  it("clears the worktree location with a null value", async () => {
    mocks.authenticatedFetch.mockImplementation(async (_url, init) => {
      if ((init as RequestInit | undefined)?.method === "PATCH") {
        return new Response(JSON.stringify({ object: "preferences" }), { status: 200 });
      }
      return meResponse("{entry}/.worktrees/{repo}/{branch}");
    });
    renderPage("/settings/git");

    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "Inside project" })).toBeChecked(),
    );
    fireEvent.click(screen.getByTestId("settings-worktree-location-reset"));

    await waitFor(() =>
      expect(worktreeLocationPatch()).toEqual({
        url: "/v1/me/preferences/worktree_location",
        body: { value: null },
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "Next to repository" })).toBeChecked(),
    );
    expect(screen.queryByTestId("settings-worktree-location-input")).toBeNull();
  });

  it("reenables the archive prompt and saves the rebuildable list only on request", async () => {
    mocks.worktreeStatusEnabled = true;
    mocks.authenticatedFetch.mockImplementation(async (_url, init) => {
      if ((init as RequestInit | undefined)?.method === "PATCH") {
        return new Response(JSON.stringify({}), { status: 200 });
      }
      return new Response(
        JSON.stringify({
          preferences: {
            settings: {
              worktree_archive: {
                mode: "green_only",
                ask_before_archive: false,
                rebuildable_paths: ["node_modules/"],
              },
            },
          },
        }),
        { status: 200 },
      );
    });
    renderPage("/settings/git");

    const ask = await screen.findByTestId("settings-archive-worktree-ask");
    await waitFor(() => expect(ask).not.toBeDisabled());
    fireEvent.click(ask);
    await waitFor(() =>
      expect(mocks.authenticatedFetch).toHaveBeenCalledWith(
        "/v1/me/preferences/worktree_archive",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({
            value: {
              mode: "green_only",
              ask_before_archive: true,
              rebuildable_paths: ["node_modules/"],
            },
          }),
        }),
      ),
    );

    fireEvent.click(screen.getByText("Rebuildable ignored directories", { selector: "summary" }));
    const list = screen.getByTestId("settings-archive-worktree-paths");
    const patchCount = mocks.authenticatedFetch.mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === "PATCH",
    ).length;
    fireEvent.change(list, { target: { value: "node_modules/\n.generated/" } });
    expect(
      mocks.authenticatedFetch.mock.calls.filter(
        ([, init]) => (init as RequestInit | undefined)?.method === "PATCH",
      ),
    ).toHaveLength(patchCount);
    fireEvent.click(screen.getByTestId("settings-archive-worktree-paths-save"));
    await waitFor(() =>
      expect(mocks.authenticatedFetch).toHaveBeenCalledWith(
        "/v1/me/preferences/worktree_archive",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({
            value: {
              mode: "green_only",
              ask_before_archive: true,
              rebuildable_paths: ["node_modules/", ".generated/"],
            },
          }),
        }),
      ),
    );
    fireEvent.click(screen.getByRole("radio", { name: /Remove clean and ignored/ }));
    await waitFor(() =>
      expect(mocks.authenticatedFetch).toHaveBeenCalledWith(
        "/v1/me/preferences/worktree_archive",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({
            value: {
              mode: "yellow_too",
              ask_before_archive: true,
              rebuildable_paths: ["node_modules/", ".generated/"],
            },
          }),
        }),
      ),
    );
  });

  it("renders the Archived sessions rows from their Settings catalog entries", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    expect(document.querySelector('[data-settings-item="archived-sessions"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="archived-sessions:select"]'),
    ).not.toBeNull();
    screen.getByText("Expiry & deletion").closest("details")!.open = true;
    expect(
      screen.getByRole("combobox", { name: "Mark archived sessions as expired after" }),
    ).toBeInTheDocument();
    const row = screen.getByTestId("archived-row");
    expect(row.querySelector('[data-settings-row-action="delete"]')).not.toBeNull();
    expect(row.querySelector('[data-settings-row-action="unarchive"]')).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Select" }));
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
  });

  it.each(["#archived-sessions", "#archived-sessions:retention"])(
    "opens expiry before focusing retention for %s, including on repeat",
    async (hash) => {
      const target = `/settings/archived${hash}`;
      function RepeatSearch() {
        const navigate = useNavigate();
        return (
          <button type="button" onClick={() => navigate(target)}>
            Repeat settings search
          </button>
        );
      }
      renderPage(target, <RepeatSearch />);

      const retention = screen.getByTestId("archived-retention");
      const expiry = retention.closest("details")!;
      expect(expiry).toHaveAttribute("open");
      await waitFor(() => expect(retention).toHaveFocus());

      expiry.open = false;
      const repeat = screen.getByRole("button", { name: "Repeat settings search" });
      repeat.focus();
      fireEvent.click(repeat);
      expect(expiry).toHaveAttribute("open");
      await waitFor(() => expect(retention).toHaveFocus());
    },
  );

  it("renders the Account rows and the password dialog from their Settings catalog entries", async () => {
    renderPage("/settings/account");
    await screen.findByRole("button", { name: "Sign out" });
    expect(document.querySelector('[data-settings-item="account-sign-out"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="account-password:change"]'),
    ).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(screen.getByPlaceholderText("Current password")).toHaveAccessibleName(
      "Current password",
    );
    expect(screen.getByPlaceholderText("New password")).toHaveAccessibleName("New password");
    expect(screen.getByPlaceholderText("Confirm new password")).toHaveAccessibleName(
      "Confirm new password",
    );
    expect(
      document.querySelector('[data-settings-control="account-password:currentPassword"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="account-password:submit"]'),
    ).not.toBeNull();
  });

  it("renders the Git rows from their Settings catalog entries", () => {
    renderPage("/settings/git");
    for (const id of ["always-use-worktree", "default-base-branch"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="default-base-branch:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-default-base-branch-label");
    expect(
      screen.getByRole("switch", { name: "Always use a random worktree" }),
    ).toHaveAccessibleDescription(/new chat start in a separate git checkout/i);
    expect(screen.getByRole("textbox", { name: "Default base branch" })).toBeInTheDocument();
  });

  it("renders the delete-worktrees row only when the server enables worktree cleanup", () => {
    renderPage("/settings/git");
    expect(document.querySelector('[data-settings-item="delete-worktrees-on-archive"]')).toBeNull();

    cleanup();
    mocks.worktreeStatusEnabled = true;
    renderPage("/settings/git");
    expect(
      document.querySelector('[data-settings-item="delete-worktrees-on-archive"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="delete-worktrees-on-archive:ask"]'),
    ).toBe(screen.getByTestId("settings-archive-worktree-ask"));
  });

  it("renders the Appearance theme rows from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of ["theme-mode", "terminal-theme", "color-theme"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="theme-mode:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-theme-mode-label");
    expect(
      document
        .querySelector('[data-settings-control="color-theme:accent"]')
        ?.getAttribute("aria-label"),
    ).toMatch(/^Accent: #/);
    expect(
      document.querySelector('[data-settings-control="color-theme:translucentSidebars"]'),
    ).toHaveAttribute("aria-label", "Translucent sidebars");
  });

  it("renders the typography rows and their controls from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of [
      "ui-font-size",
      "ui-font-family",
      "code-font-size",
      "code-font-family",
      "code-font-weight",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="ui-font-size:decrease"]'),
    ).toHaveAttribute("aria-label", "Decrease interface font size");
    expect(
      document.querySelector('[data-settings-control="code-font-weight:toggle"]'),
    ).toHaveAttribute("aria-label", "Use heavier code text");
  });

  it("names the Settings data buttons and opens their dialogs as its overlays", async () => {
    renderPage("/settings/appearance");
    expect(document.querySelector('[data-settings-item="appearance-data"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="appearance-data:export"]'),
    ).toHaveAttribute("aria-label", "Export");
    fireEvent.click(screen.getByTestId("reset-appearance-button"));
    const dialog = await screen.findByRole("dialog", { name: "Reset theme, layout and fonts?" });
    expect(dialog).toHaveAttribute("data-settings-overlay-owner", "appearance-data:reset");
    expect(
      document.querySelector('[data-settings-control="appearance-data:confirmReset"]'),
    ).toHaveAttribute("aria-label", "Reset");
  });

  it("renders the chat default rows from their Settings catalog entries", async () => {
    renderPage("/settings/appearance");
    for (const id of [
      "transcript-view-default",
      "picker-visibility",
      "show-final-answer",
      "peer-session-messages",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="picker-visibility:edit"]'),
    ).toHaveAttribute("aria-label", "Edit");
  });

  it("renders the sidebar rows and their pins from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of [
      "workspace-panel-default",
      "workspace-tabs",
      "default-workspace-tab",
      "session-row-quick-actions",
      "project-folder-pagination",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="workspace-tabs:pinPullRequests"]'),
    ).toHaveAttribute("aria-label", "Pin Pull Requests");
    expect(
      document.querySelector('[data-settings-control="project-folder-pagination:pageSize"]'),
    ).toHaveAttribute("aria-label", 'Sessions to show before "Show more"');
  });

  it("renders the General composer, session and sub-agent rows from their Settings catalog entries", () => {
    renderPage("/settings/general#open-subagents-in-panel");
    for (const id of [
      "submit-with-mod-enter",
      "always-steer",
      "background-session-titles",
      "open-subagents-in-panel",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="always-steer:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-always-steer-label");
  });

  it("renders the General terminal clipboard row from its Settings catalog entry", () => {
    renderPage("/settings/general");
    expect(document.querySelector('[data-settings-item="terminal-clipboard"]')).not.toBeNull();
  });

  it("renders the Sandbox Integrations rows from their Settings catalog entries", async () => {
    mocks.enabledConnections = ["github", "databricks"];
    renderPage("/settings/integrations");
    expect(await screen.findByTestId("github-connect")).toBeInTheDocument();
    expect(await screen.findByTestId("databricks-workspace")).toBeInTheDocument();
    for (const id of ["github-connection", "databricks-connection"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="databricks-connection:workspace"]'),
    ).not.toBeNull();
    expect(screen.getByRole("textbox", { name: "Databricks workspace host" })).toBeInTheDocument();
  });

  it("keeps the GitHub and Databricks rows on the page while their status is checking", () => {
    mocks.enabledConnections = ["github", "databricks"];
    renderPage("/settings/integrations");
    for (const id of ["github-connection", "databricks-connection"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
  });

  it("keeps the integration rows on the page when their status can't be read", async () => {
    mocks.enabledConnections = ["github", "databricks"];
    vi.mocked(fetchGithubStatus).mockRejectedValueOnce(new Error("offline"));
    vi.mocked(fetchDatabricksStatus).mockRejectedValueOnce(new Error("offline"));
    renderPage("/settings/integrations");
    expect(
      await screen.findByText("GitHub status is unavailable.", { selector: "p" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Databricks status is unavailable.", { selector: "p" }),
    ).toBeInTheDocument();
    expect(
      document.querySelector('[data-settings-item="github-connection"]')?.textContent,
    ).toContain("GitHub status is unavailable.");
    expect(
      document.querySelector('[data-settings-item="databricks-connection"]')?.textContent,
    ).toContain("Databricks status is unavailable.");
  });

  it("lists archived sessions and unarchives on click", () => {
    mocks.conversations = [
      conv("conv_active"),
      conv("conv_archived", { archived: true, title: "Old chat" }),
    ];
    renderPage("/settings/archived");

    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Old chat")).toBeInTheDocument();

    const unarchive = screen.getByTestId("unarchive-conversation");
    expect(unarchive).toHaveAccessibleName("Unarchive session");
    expect(within(unarchive).queryByText("Unarchive")).toBeNull();
    fireEvent.click(unarchive);
    expect(mocks.archiveMutate.mock.calls[0][0]).toEqual({
      id: "conv_archived",
      archived: false,
    });
    // Unarchiving opens the restored session (the mock mutate runs onSuccess).
    expect(screen.getByTestId("location").textContent).toBe("/c/conv_archived");
  });

  it("moves keyboard focus into the transcript when Return opens a row", async () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");
    const row = screen.getByTestId("archived-open-session");

    row.focus();
    fireEvent.keyDown(row, { key: "Enter" });

    await waitFor(() => expect(screen.getByTestId("archive-transcript")).toHaveFocus());
  });

  it("debounces archive content search before issuing a new list query", async () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Searchable" })];
    renderPage("/settings/archived");
    fireEvent.click(screen.getByRole("radio", { name: "Content" }));
    const input = screen.getByRole("searchbox", {
      name: "Search archived conversation content",
    });

    fireEvent.change(input, { target: { value: "b" } });
    fireEvent.change(input, { target: { value: "bounded" } });
    expect(mocks.archivedFilters?.searchQuery).toBe("");

    await waitFor(() => expect(mocks.archivedFilters?.searchQuery).toBe("bounded"), {
      timeout: 1_000,
    });
  });

  it("resizes the desktop archive list with the keyboard", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");
    const library = screen.getByTestId("archive-library");
    const list = library.firstElementChild as HTMLElement;
    const separator = screen.getByRole("separator", { name: "Resize archive session list" });

    expect(list).toHaveStyle({ width: "420px" });
    expect(separator).toHaveAttribute("aria-valuenow", "420");
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(list).toHaveStyle({ width: "396px" });
    expect(separator).toHaveAttribute("aria-valuenow", "396");
  });

  it("renders the Archive Library outside the narrow shared settings scroller", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];

    renderPage("/settings/archived");

    const library = screen.getByTestId("archive-library");
    expect(library).toHaveClass("h-full", "min-w-0");
    expect(library.closest(".max-w-3xl")).toBeNull();
  });

  it("keeps All selected when one named facet coexists with unfiled rows", async () => {
    mocks.projectNames = ["Alpha"];
    mocks.conversations = [
      conv("filed", { archived: true, labels: { omni_project: "Alpha" } }),
      conv("unfiled", { archived: true }),
    ];

    renderPage("/settings/archived");

    await waitFor(() => expect(screen.getAllByTestId("archived-row")).toHaveLength(2));
    expect(mocks.archivedFilters?.project).toBeUndefined();
    expect(screen.getByRole("combobox", { name: /by project/i })).toHaveTextContent("All projects");
  });

  it("retains expiration cleanup while skipping locked and shared sessions", () => {
    const now = 2_000_000_000_000;
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(now);
    localStorage.setItem("omnigent:archived-retention-days", "7");
    const archivedAt = Math.floor(now / 1000) - 8 * 86_400;
    mocks.conversations = [
      conv("expired", {
        archived: true,
        owner: "alice",
        updated_at: Math.floor(now / 1000),
        labels: { "omnigent.archived_at": String(archivedAt) },
      }),
      conv("locked-expired", {
        archived: true,
        owner: "alice",
        archived_at: archivedAt,
        labels: { "omnigent.archive_locked": "1" },
      }),
      conv("shared-expired", {
        archived: true,
        owner: "bob",
        archived_at: archivedAt,
      }),
    ];

    renderPage("/settings/archived");

    expect(screen.getAllByText("Expired")).toHaveLength(3);
    expect(screen.getByTestId("archived-retention")).not.toBeVisible();
    fireEvent.click(screen.getByText("Expiry & deletion"));
    expect(screen.getByTestId("archived-retention")).toBeVisible();
    expect(screen.getByText("3 expired on this page")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("delete-expired"));
    fireEvent.click(screen.getByRole("button", { name: "Delete 1 session" }));
    expect(mocks.bulkDeleteMutate).toHaveBeenCalledWith({ ids: ["expired"] });
    nowSpy.mockRestore();
  });

  it("keeps the compact archive toolbar available on mobile", () => {
    const restoreViewport = useMobileViewport();
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];

    try {
      renderPage("/settings/archived");

      expect(
        screen.getByRole("searchbox", { name: /Search archived session titles/ }),
      ).toBeVisible();
      expect(screen.getByRole("combobox", { name: /by project/i })).toBeVisible();
      expect(screen.getByRole("button", { name: /Archive sort/ })).toBeVisible();
      expect(screen.getByTestId("archived-row")).toBeInTheDocument();
      expect(screen.queryByTestId("archive-transcript")).toBeNull();
      expect(screen.getByTestId("archive-list-pane")).not.toHaveClass("hidden");

      fireEvent.click(screen.getByTestId("archived-open-session"));
      expect(screen.getByTestId("archive-transcript")).toHaveTextContent("Transcript: Old chat");
      expect(screen.getByTestId("archive-list-pane")).toHaveClass("hidden");
    } finally {
      cleanup();
      restoreViewport();
    }
  });

  it("deletes an archived session after confirming, with no row-click navigation", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    // The row text isn't a link/button target — there's nothing to click into.
    expect(screen.queryByRole("link", { name: /Old chat/ })).toBeNull();

    // Trash → confirm dialog → Delete fires the delete mutation.
    fireEvent.click(screen.getByTestId("delete-archived"));
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.deleteMutate).toHaveBeenCalledWith({ id: "conv_archived" });
  });

  it("scopes the archived list to the project picked in the filter", () => {
    mocks.projectNames = ["Alpha", "Beta"];
    mocks.conversations = [
      conv("conv_a", { archived: true, title: "Alpha chat", labels: { omni_project: "Alpha" } }),
      conv("conv_b", {
        archived: true,
        title: "Beta chat",
        labels: { omni_project: "Beta" },
        owner: "bob",
      }),
      conv("conv_active"),
    ];
    renderPage("/settings/archived");

    // "All projects" includes shared archives as well as owned ones.
    expect(screen.getAllByTestId("archived-row")).toHaveLength(2);
    chooseArchiveFilter("Filter archived sessions by project", "Alpha");
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Alpha chat")).toBeInTheDocument();

    // Back to "All projects" restores the full list.
    chooseArchiveFilter("Filter archived sessions by project", "All projects");
    expect(screen.getAllByTestId("archived-row")).toHaveLength(2);
  });

  it("keeps the fuzzy project filter available when no archived session has a project", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    expect(screen.getByRole("combobox", { name: /by project/i })).toBeInTheDocument();
    expect(screen.getByTestId("archived-row")).toBeInTheDocument();
  });

  it("shows the empty state while keeping the reusable filters available", () => {
    mocks.conversations = [conv("conv_active")];
    renderPage("/settings/archived");

    expect(screen.getByText("No archived sessions match.")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: /by project/i })).toBeInTheDocument();
  });

  it("shows a project-scoped empty state when the picked project has no rows", () => {
    mocks.projectNames = ["Alpha"];
    mocks.conversations = [
      conv("conv_a", { archived: true, title: "Alpha chat", labels: { omni_project: "Alpha" } }),
    ];
    renderPage("/settings/archived");

    // Drop Alpha's only session so the filtered fetch returns nothing, then
    // pick Alpha (still an option because it's in the scanned name set).
    mocks.conversations = [];
    chooseArchiveFilter("Filter archived sessions by project", "Alpha");
    expect(screen.getByText("No archived sessions match.")).toBeInTheDocument();
  });

  it("offers archived-only projects whose sessions are beyond the first loaded page", () => {
    // The visible list's first page has no Gamma row, but the option scan
    // The aggregate facets endpoint found Gamma without loading its row.
    mocks.projectNames = ["Gamma"];
    mocks.conversations = [conv("p1", { archived: true, title: "Page-one chat" })];
    renderPage("/settings/archived");

    chooseArchiveFilter("Filter archived sessions by project", "Gamma");
    expect(screen.getByText("Gamma")).toBeInTheDocument();
  });

  it("treats a project literally named __all__ as a real project, not the clear-filter sentinel", () => {
    mocks.projectNames = ["Other", "__all__"];
    mocks.conversations = [
      conv("x1", { archived: true, title: "Edge chat", labels: { omni_project: "__all__" } }),
      conv("o1", { archived: true, title: "Other chat", labels: { omni_project: "Other" } }),
    ];
    renderPage("/settings/archived");

    // Picking the "__all__" project must FILTER to it (discriminated value
    // `project:__all__`), not clear the filter.
    chooseArchiveFilter("Filter archived sessions by project", "__all__");
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Edge chat")).toBeInTheDocument();
  });

  it("moves between bounded archive pages without accumulating prior rows", () => {
    mocks.pages = [
      [conv("a1", { archived: true, title: "First page chat" })],
      [conv("a2", { archived: true, title: "Second page chat" })],
    ];
    renderPage("/settings/archived");

    expect(
      screen.getByRole("heading", { name: "Archived sessions" }).closest("section"),
    ).toHaveClass("scroll-mt-16");
    expect(screen.getByText("First page chat")).toBeInTheDocument();
    expect(screen.getByText("Page 1")).toBeInTheDocument();
    expect(screen.getByTestId("archived-page-previous")).toBeDisabled();

    fireEvent.click(screen.getByTestId("archived-page-next"));
    expect(screen.queryByText("First page chat")).toBeNull();
    expect(screen.getByText("Second page chat")).toBeInTheDocument();
    expect(screen.getByText("Page 2")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("archived-page-previous"));
    expect(screen.getByText("First page chat")).toBeInTheDocument();
    expect(screen.queryByText("Second page chat")).toBeNull();
  });

  it("pages archived projects and recovers from an empty page or a deleted cursor", async () => {
    let projects = Array.from({ length: 45 }, (_, index) => ({
      id: `project-${index + 1}`,
      name: `Archived project ${index + 1}`,
      archived_at: 1,
    }));
    const requests: string[] = [];
    mocks.authenticatedFetch.mockImplementation(async (url: string) => {
      requests.push(url);
      const after = new URL(url, "https://example.test").searchParams.get("after");
      const start = after ? projects.findIndex((project) => project.id === after) + 1 : 0;
      if (after && start === 0) {
        return new Response(
          JSON.stringify({ error: { code: "invalid_input", message: "Unknown cursor" } }),
          { status: 400 },
        );
      }
      const data = projects.slice(start, start + 20);
      return new Response(
        JSON.stringify({ data, last_id: data.at(-1)?.id, has_more: start + 20 < projects.length }),
      );
    });
    const { queryClient } = renderPage("/settings/archived?tab=projects");
    await screen.findByText("Archived project 1");
    expect(requests.filter((url) => url.startsWith("/v1/projects"))).toEqual([
      "/v1/projects?archived=only&limit=20",
    ]);
    await expectSettingsPages("Archived project pages", (number) => `Archived project ${number}`);
    expect(requests.filter((url) => url.startsWith("/v1/projects"))).toEqual([
      "/v1/projects?archived=only&limit=20",
      "/v1/projects?archived=only&limit=20&after=project-20",
      "/v1/projects?archived=only&limit=20&after=project-40",
    ]);
    projects = projects.slice(0, 40);
    await act(() => queryClient.invalidateQueries({ queryKey: ["projects"] }));
    await screen.findByText("Archived project 21");
    expect(screen.getByText("Page 2")).toBeInTheDocument();
    projects = projects.filter((project) => project.id !== "project-20");
    await act(() => queryClient.invalidateQueries({ queryKey: ["projects"] }));
    await screen.findByText("Page 1");
    await screen.findByText("Archived project 21");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Archived project 22")).toBeInTheDocument();
    expect(requests.at(-1)).toBe("/v1/projects?archived=only&limit=20&after=project-21");
  });

  it.each(["Restore project", "Delete"] as const)(
    "%s refetches archived projects and backs up when the final page empties",
    async (action) => {
      let projects = Array.from({ length: 21 }, (_, index) => ({
        id: `project-${index + 1}`,
        name: `Archived project ${index + 1}`,
        archived_at: 1,
      }));
      const last = projects[20];
      const requests: string[] = [];
      mocks.authenticatedFetch.mockImplementation(async (url: string, init?: RequestInit) => {
        const { pathname, searchParams } = new URL(url, "https://example.test");
        if (pathname === `/v1/projects/${last.id}/unarchive` && init?.method === "POST") {
          projects = projects.filter(({ id }) => id !== last.id);
          return Response.json({
            status: "complete",
            project: { ...last, archived_at: null },
            sessions: { done: [], skipped: [] },
            tasks: { done: [], skipped: [] },
            failed: [],
          });
        }
        if (pathname === "/v1/sessions" && searchParams.get("project") === last.name) {
          return Response.json({ data: [], has_more: false });
        }
        if (pathname === `/v1/projects/${last.id}` && init?.method === "DELETE") {
          projects = projects.filter(({ id }) => id !== last.id);
          return new Response(null, { status: 204 });
        }
        if (pathname !== "/v1/projects") return Response.json({});
        requests.push(url);
        const after = searchParams.get("after");
        const start = after ? projects.findIndex(({ id }) => id === after) + 1 : 0;
        const data = projects.slice(start, start + 20);
        return Response.json({
          data,
          last_id: data.at(-1)?.id ?? null,
          has_more: start + 20 < projects.length,
        });
      });

      renderPage("/settings/archived?tab=projects");
      const pager = within(
        await screen.findByRole("navigation", { name: "Archived project pages" }),
      );
      fireEvent.click(pager.getByRole("button", { name: "Next" }));
      const project = await screen.findByText(last.name);
      const row = project.closest("li")!;
      expect(pager.getByText("Page 2")).toBeInTheDocument();
      fireEvent.click(within(row).getByRole("button", { name: action }));
      if (action === "Delete") {
        const confirm = await screen.findByRole("dialog", { name: "Delete archived project?" });
        fireEvent.click(within(confirm).getByRole("button", { name: "Delete project" }));
      }

      expect(await screen.findByText("Archived project 20")).toBeInTheDocument();
      expect(screen.queryByText(last.name)).not.toBeInTheDocument();
      await waitFor(() =>
        expect(
          screen.queryByRole("navigation", { name: "Archived project pages" }),
        ).not.toBeInTheDocument(),
      );
      expect(requests).toEqual([
        "/v1/projects?archived=only&limit=20",
        "/v1/projects?archived=only&limit=20&after=project-20",
        "/v1/projects?archived=only&limit=20&after=project-20",
        "/v1/projects?archived=only&limit=20",
      ]);
    },
  );

  it("returns to page one when an archive filter changes", () => {
    mocks.projectNames = ["Alpha"];
    mocks.pages = [
      [conv("a1", { archived: true, title: "First page chat", labels: { omni_project: "Alpha" } })],
      [
        conv("a2", {
          archived: true,
          title: "Second page chat",
          labels: { omni_project: "Alpha" },
        }),
      ],
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-page-next"));
    expect(screen.getByText("Page 2")).toBeInTheDocument();

    chooseArchiveFilter("Filter archived sessions by project", "Alpha");
    expect(screen.getByText("Page 1")).toBeInTheDocument();
    expect(screen.getByText("First page chat")).toBeInTheDocument();
  });

  it("keeps archive dates inline instead of adding visual group headers", () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // Use local-time construction so bucket boundaries align with the
    // local-time arithmetic in dateGroupLabel regardless of the test runner's
    // timezone.
    vi.setSystemTime(new Date(2026, 6, 15, 12, 0, 0));

    try {
      const todaySec = new Date(2026, 6, 15, 10, 0, 0).getTime() / 1000;
      const yesterdaySec = new Date(2026, 6, 14, 8, 0, 0).getTime() / 1000;
      const fiveDaysAgoSec = new Date(2026, 6, 10, 8, 0, 0).getTime() / 1000;
      const twentyDaysAgoSec = new Date(2026, 5, 25, 8, 0, 0).getTime() / 1000;
      const oldDate = new Date(2026, 2, 1, 8, 0, 0);
      const oldSec = oldDate.getTime() / 1000;

      mocks.conversations = [
        conv("c_today", { archived: true, title: "Today chat", archived_at: todaySec }),
        conv("c_yesterday", { archived: true, title: "Yesterday chat", archived_at: yesterdaySec }),
        conv("c_week", { archived: true, title: "This week chat", archived_at: fiveDaysAgoSec }),
        conv("c_month", {
          archived: true,
          title: "This month chat",
          archived_at: twentyDaysAgoSec,
        }),
        conv("c_old", { archived: true, title: "Old chat", archived_at: oldSec }),
      ];
      renderPage("/settings/archived");

      expect(screen.getAllByTestId("archived-row")).toHaveLength(5);
      expect(screen.queryByRole("heading", { name: "Today" })).toBeNull();
      expect(screen.getAllByTestId("archived-row")[0].querySelectorAll("time")).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("enters selection mode and selects rows via click", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(2);

    // Clicking a row in selection mode toggles its checkbox.
    fireEvent.click(rows[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    fireEvent.click(rows[1]);
    expect(screen.getByText("2 selected")).toBeInTheDocument();

    // Clicking again deselects.
    fireEvent.click(rows[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();
  });

  it("bulk-deletes selected archived sessions after confirming", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    const rows = screen.getAllByTestId("archived-row");
    fireEvent.click(rows[0]);
    fireEvent.click(rows[1]);

    fireEvent.click(screen.getByTestId("archived-bulk-delete"));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(mocks.bulkDeleteMutate).toHaveBeenCalledWith({ ids: ["a1", "a2"] }, expect.anything());
  });

  it("bulk-unarchives selected archived sessions", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getAllByTestId("archived-row")[0]);

    const bulkUnarchive = screen.getByTestId("archived-bulk-unarchive");
    expect(bulkUnarchive).toHaveAccessibleName("Unarchive 1 selected session");
    expect(within(bulkUnarchive).queryByText(/Unarchive/)).toBeNull();
    fireEvent.click(bulkUnarchive);
    expect(mocks.bulkArchiveMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(mocks.bulkArchiveMutate).toHaveBeenCalledWith(
      { ids: ["a1"], archived: false },
      expect.anything(),
    );
  });

  it("exits selection mode and clears selection", () => {
    mocks.conversations = [conv("a1", { archived: true, title: "Chat A" })];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getAllByTestId("archived-row")[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("archived-exit-selection"));
    expect(screen.queryByText("1 selected")).toBeNull();
    expect(screen.queryByTestId("archived-bulk-delete")).toBeNull();
  });

  it("select-all picks every visible archived row", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
      conv("a3", { archived: true, title: "Chat C" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getByRole("button", { name: "Select visible" }));
    expect(screen.getByText("3 selected")).toBeInTheDocument();
  });

  it("shows a compact title, project, host, agent, and archive date row", () => {
    mocks.hostIds = ["host-win"];
    mocks.agentNames = ["codex-native"];
    mocks.hosts = [{ host_id: "host-win", name: "Windows Workstation" }];
    mocks.conversations = [
      conv("a1", {
        archived: true,
        title: "Archive details",
        host_id: "host-win",
        agent_name: "codex-native",
        workspace: "D:/work/Projects/Omnigent",
        labels: { omni_project: "Omnigent" },
      }),
    ];

    renderPage("/settings/archived");

    expect(screen.queryByText("D:/work/Projects/Omnigent")).toBeNull();
    expect(screen.getByText("Omnigent")).toBeInTheDocument();
    const context = screen.getByTestId("archived-context");
    const row = screen.getByTestId("archived-row");
    expect(within(context).getByText("Windows Workstation")).toBeInTheDocument();
    expect(within(context).getByText("codex-native")).toBeInTheDocument();
    expect(row.querySelectorAll("time")).toHaveLength(1);
  });

  it("persists the compact archive view options", async () => {
    renderPage("/settings/archived");

    expect(mocks.archivedFilters?.agePreset).toBe("lt30d");
    fireEvent.click(screen.getByRole("radio", { name: "Content" }));

    await waitFor(() => {
      const stored = JSON.parse(
        localStorage.getItem("omnigent:archived-sessions-view-v1") ?? "{}",
      ) as Record<string, unknown>;
      expect(stored.searchScope).toBe("content");
      expect(mocks.archivedFilters?.searchScope).toBe("content");
    });
  });

  it("clears the default rolling date preset and preserves that choice", async () => {
    renderPage("/settings/archived");

    fireEvent.click(screen.getByRole("button", { name: "Clear all archive filters" }));

    await waitFor(() => {
      expect(mocks.archivedFilters?.agePreset).toBe("any");
      const stored = JSON.parse(
        localStorage.getItem("omnigent:archived-sessions-view-v1") ?? "{}",
      ) as Record<string, unknown>;
      expect(stored.agePreset).toBe("any");
    });
  });

  it("normalizes invalid legacy date storage to <30d", () => {
    localStorage.setItem(
      "omnigent:archived-sessions-view-v1",
      JSON.stringify({ dateField: "archived_at", dateRange: "202609" }),
    );

    renderPage("/settings/archived");

    expect(mocks.archivedFilters).toMatchObject({ agePreset: "lt30d", dateRange: "" });
  });

  it("preserves an explicitly cleared rolling date preset on reload", () => {
    localStorage.setItem(
      "omnigent:archived-sessions-view-v1",
      JSON.stringify({ dateField: "archived_at", dateRange: "", agePreset: "any" }),
    );

    renderPage("/settings/archived");

    expect(mocks.archivedFilters).toMatchObject({ agePreset: "any", dateRange: "" });
  });

  it("normalizes a valid manual range to override a stored preset", () => {
    localStorage.setItem(
      "omnigent:archived-sessions-view-v1",
      JSON.stringify({
        dateField: "archived_at",
        dateRange: "20260901-20260904",
        agePreset: "lt30d",
      }),
    );

    renderPage("/settings/archived");

    expect(mocks.archivedFilters).toMatchObject({
      agePreset: "any",
      dateRange: "20260901-20260904",
    });
  });

  it("locks a row and protects it from delete", () => {
    mocks.conversations = [
      conv("a1", {
        archived: true,
        labels: { "omnigent.archive_locked": "1" },
      }),
    ];
    renderPage("/settings/archived");

    expect(screen.getByTestId("delete-archived")).toBeDisabled();
    fireEvent.click(screen.getByTestId("archive-lock-toggle"));
    expect(mocks.archiveLockMutate).toHaveBeenCalledWith({ id: "a1", locked: false });
  });

  it("requires confirmation for bulk lock and skips locked rows on bulk delete", () => {
    mocks.conversations = [
      conv("open", { archived: true }),
      conv("locked", {
        archived: true,
        labels: { "omnigent.archive_locked": "1" },
      }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getByRole("button", { name: "Select visible" }));
    fireEvent.click(screen.getByTestId("archived-bulk-lock"));
    expect(mocks.bulkLockMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(mocks.bulkLockMutate).toHaveBeenCalledWith(
      { ids: ["open", "locked"], locked: true },
      expect.anything(),
    );

    fireEvent.click(screen.getByTestId("archived-bulk-delete"));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(mocks.bulkDeleteMutate).toHaveBeenCalledWith({ ids: ["open"] }, expect.anything());
  });

  it("hides the Select button when there are no archived sessions", () => {
    mocks.conversations = [conv("conv_active")];
    renderPage("/settings/archived");

    expect(screen.queryByTestId("archived-toggle-selection")).toBeNull();
  });
});

describe("Usage board group", () => {
  it("is absent when the deployment turns the module off", () => {
    mocks.usageBoardEnabled = false;
    renderPage("/settings/usage");
    expect(screen.queryByTestId("settings-group-usage-settings")).toBeNull();
  });

  it("is present, with its switch, when the deployment allows it", () => {
    mocks.usageBoardEnabled = true;
    renderPage("/settings/usage");
    const group = screen.getByTestId("settings-group-usage-settings");
    expect(within(group).getByRole("heading", { name: "Usage board" })).toBeTruthy();
  });
});

describe("Task board group", () => {
  afterEach(() => {
    mocks.taskBoardEnabled = false;
  });

  it("is absent with the deployment off", () => {
    renderPage("/settings/usage");
    expect(screen.queryByTestId("settings-group-task-board")).toBeNull();
  });

  it("opens the display switch through its legacy settings link", async () => {
    mocks.taskBoardEnabled = true;
    renderPage("/settings/general#task-board-settings", <FullLocationProbe />);
    await waitFor(() =>
      expect(screen.getByTestId("full-location").textContent).toBe(
        "/settings/usage#task-board-settings",
      ),
    );
    const group = screen.getByTestId("settings-group-task-board");
    expect(within(group).getByRole("heading", { name: "Task board" })).toBeTruthy();
    expect(await within(group).findByRole("switch", { name: "Show Task board" })).toBeTruthy();
  });
});

describe("Settings S3 placement moves", () => {
  afterEach(() => {
    mocks.projectKanban = false;
    mocks.sessionCollabEnabled = false;
    mocks.usageBoardEnabled = true;
    mocks.taskBoardEnabled = false;
  });

  it("orders General with Voice input after Composer and flagged Projects while preserving remaining group order", () => {
    renderPage("/settings/general");
    expect(screen.queryByRole("navigation", { name: "General settings sections" })).toBeNull();
    expect(screen.queryByTestId("settings-group-approvals")).toBeNull();
    expect(screen.queryByTestId("settings-group-sound-alerts")).toBeNull();
    expect(screen.queryByTestId("settings-group-context-usage")).toBeNull();
    expect(screen.queryByTestId("settings-group-usage-settings")).toBeNull();
    expect(screen.queryByTestId("settings-group-task-board")).toBeNull();
    const voiceWrapper = screen
      .getByTestId("settings-group-voice-input")
      .closest('[data-settings-item="voice-input"]');
    expect(voiceWrapper).not.toBeNull();
    expect(screen.getByTestId("settings-group-composer").nextElementSibling).toBe(voiceWrapper);
    const terminal = screen.getByTestId("settings-group-terminal");
    const links = screen.getByTestId("settings-group-links");
    const sessions = screen.getByTestId("settings-group-sessions");
    expect(voiceWrapper?.nextElementSibling).toBe(terminal);
    expect(terminal.nextElementSibling).toBe(links);
    expect(links.nextElementSibling).toBe(sessions);
    cleanup();

    mocks.projectKanban = true;
    mocks.advisorAvailable = true;
    renderPage("/settings/general");
    const composer = screen.getByTestId("settings-group-composer");
    const projects = screen.getByTestId("settings-group-projects");
    const voiceItem = screen
      .getByTestId("settings-group-voice-input")
      .closest('[data-settings-item="voice-input"]');
    expect(composer.nextElementSibling).toBe(projects);
    expect(projects.nextElementSibling).toBe(voiceItem);
    const orderedTestIds = [
      "settings-group-composer",
      "settings-group-projects",
      "settings-group-voice-input",
      "settings-group-terminal",
      "settings-group-links",
      "settings-group-sessions",
      "settings-group-conversation-links",
      "settings-group-proactive-agent",
    ].filter((id) => screen.queryByTestId(id) !== null);
    for (let i = 0; i < orderedTestIds.length - 1; i++) {
      const earlier = screen.getByTestId(orderedTestIds[i]);
      const later = screen.getByTestId(orderedTestIds[i + 1]);
      expect(
        Boolean(earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING),
      ).toBe(true);
    }
  });

  it("renders Multi-session tabs without folds, gates Session collaboration, and switches tabs on later hash navigation", async () => {
    function TabNavigator() {
      const navigate = useNavigate();
      return (
        <>
          <button type="button" onClick={() => navigate("/settings/multi-session#parent-sessions")}>
            Jump parent
          </button>
          <button type="button" onClick={() => navigate("/settings/multi-session#child-idle")}>
            Jump check-ins
          </button>
          <button type="button" onClick={() => navigate("/settings/multi-session#keep-warm")}>
            Jump keep-warm
          </button>
        </>
      );
    }

    mocks.sessionCollabEnabled = false;
    renderPage("/settings/multi-session", <TabNavigator />);
    expect(screen.getAllByRole("tab").map((node) => node.textContent)).toEqual([
      "Session choice",
      "Parent sessions",
      "Child sessions",
      "Keep-warm",
    ]);
    expect(screen.getByRole("tab", { name: "Session choice" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("settings-group-session-choice")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Jump parent" }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Parent sessions" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.getByTestId("settings-group-parent-sessions")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Jump check-ins" }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Child sessions" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.getByRole("region", { name: "Check-ins" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Jump keep-warm" }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Keep-warm" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.getByTestId("settings-group-keep-warm")).toBeVisible();
  });

  it("renders Alerts & approvals and writes to the same approval and sound storage keys", () => {
    renderPage("/settings/alerts");
    expect(screen.getByRole("heading", { name: "Alerts & approvals" })).toBeInTheDocument();
    expect(screen.getByTestId("settings-group-approvals")).toBeVisible();
    expect(screen.getByTestId("settings-group-sound-alerts")).toBeVisible();

    const stopTurn = screen.getByRole("switch", {
      name: "Stop the turn when the timeout expires",
    });
    const beforeStop = stopTurn.getAttribute("aria-checked");
    fireEvent.click(stopTurn);
    expect(stopTurn.getAttribute("aria-checked")).not.toBe(beforeStop);
    expect(localStorage.getItem("omnigent:approval-timeout")).not.toBeNull();
  });

  it.each([
    [
      "/settings/general#session-choice",
      "/settings/multi-session#session-choice",
      "settings-group-session-choice",
    ],
    [
      "/settings/general#session-collab",
      "/settings/multi-session#session-collab",
      "settings-group-session-collab",
    ],
    [
      "/settings/session-collab",
      "/settings/multi-session#session-collab",
      "settings-group-session-collab",
    ],
    [
      "/settings/general#parent-sessions",
      "/settings/multi-session#parent-sessions",
      "settings-group-parent-sessions",
    ],
    [
      "/settings/general#child-sessions",
      "/settings/multi-session#child-sessions",
      "settings-group-child-sessions",
    ],
    [
      "/settings/general#child-idle",
      "/settings/multi-session#child-idle",
      "settings-group-child-sessions",
    ],
    [
      "/settings/general#keep-warm",
      "/settings/multi-session#keep-warm",
      "settings-group-keep-warm",
    ],
    ["/settings/keep-warm", "/settings/multi-session#keep-warm", "settings-group-keep-warm"],
    [
      `/settings/general?ctx=${encodeURIComponent('["h1","claude","claude-native","m1"]')}#context-usage`,
      `/settings/usage?ctx=${encodeURIComponent('["h1","claude","claude-native","m1"]')}#context-usage`,
      "settings-group-context-usage",
    ],
    [
      `/settings/context-usage?ctx=${encodeURIComponent('["h1","claude","claude-native","m1"]')}`,
      `/settings/usage?ctx=${encodeURIComponent('["h1","claude","claude-native","m1"]')}#context-usage`,
      "settings-group-context-usage",
    ],
    [
      "/settings/general#usage-settings",
      "/settings/usage#usage-settings",
      "settings-group-usage-settings",
    ],
    [
      "/settings/general#task-board-settings",
      "/settings/usage#task-board-settings",
      "settings-group-task-board",
    ],
    ["/settings/navigation", "/settings/general#session-polling", "session-navigation-settings"],
  ] as const)(
    "redirects %s to %s and renders %s",
    async (from, expectedLocation, expectedTestId) => {
      mocks.sessionCollabEnabled = true;
      mocks.usageBoardEnabled = true;
      mocks.taskBoardEnabled = true;
      renderPage(from, <FullLocationProbe />);
      await waitFor(() =>
        expect(screen.getByTestId("full-location").textContent).toBe(expectedLocation),
      );
      expect(await screen.findByTestId(expectedTestId)).toBeInTheDocument();
    },
  );

  it.each([
    "/settings/general#session-collab",
    "/settings/general#usage-settings",
    "/settings/general#task-board-settings",
  ])("keeps %s redirect gated when its feature flag is off", async (path) => {
    mocks.sessionCollabEnabled = false;
    mocks.usageBoardEnabled = false;
    mocks.taskBoardEnabled = false;

    renderPage(path, <FullLocationProbe />);
    await act(async () => {});
    expect(screen.getByTestId("full-location").textContent).toBe(path);
    expect(screen.queryByTestId("settings-group-session-collab")).toBeNull();
    expect(screen.queryByTestId("settings-group-usage-settings")).toBeNull();
    expect(screen.queryByTestId("settings-group-task-board")).toBeNull();
  });

  it("canonicalizes /settings/context-usage?ctx=... before mounting so ctx clears and stays cleared on reload", async () => {
    mocks.realContextUsage = true;
    writeUsageContextPreferences({
      ...DEFAULT_USAGE_CONTEXT_PREFERENCES,
      contextList: {
        entries: [{ agentName: "claude", harness: "claude-native", model: "" }],
        severalOpen: false,
      },
    });
    const ctx = usageContextSourceKey({
      hostId: "",
      agentName: "claude",
      harness: "claude-native",
      model: "claude-opus-5-5",
    });
    const first = renderPage(
      `/settings/context-usage?ctx=${encodeURIComponent(ctx)}&keep=1`,
      <FullLocationProbe />,
    );
    await waitFor(() =>
      expect(screen.getByTestId("full-location").textContent).toBe(
        "/settings/usage?keep=1#context-usage",
      ),
    );
    expect(await screen.findByRole("spinbutton", { name: /Context total/i })).toBeVisible();
    const landedUrl = screen.getByTestId("full-location").textContent ?? "";
    first.unmount();

    // Reloading at the canonical URL does not reopen the model editor.
    renderPage(landedUrl, <FullLocationProbe />);
    await act(async () => {});
    expect(screen.getByTestId("full-location").textContent).toBe(
      "/settings/usage?keep=1#context-usage",
    );
    expect(screen.queryByRole("spinbutton", { name: /Context total/i })).toBeNull();
  });

  it("redirects /settings/general#session-choice-limits and reveals Limits after the document loads", async () => {
    let resolveChoice!: (response: Response) => void;
    const choicePromise = new Promise<Response>((resolve) => {
      resolveChoice = resolve;
    });
    mocks.authenticatedFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/v1/me/session-choice") && !url.includes("/meters")) {
        return choicePromise;
      }
      return Promise.resolve(
        new Response(
          JSON.stringify({
            connections: [],
            preferences: { settings: {} },
            meters: [],
            running: {},
            floors: {},
            tiles: {},
          }),
          { status: 200 },
        ),
      );
    });
    const scrollIntoView = vi.fn();
    const originalScroll = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      renderPage("/settings/general#session-choice-limits", <FullLocationProbe />);
      await waitFor(() =>
        expect(screen.getByTestId("full-location").textContent).toBe(
          "/settings/multi-session#session-choice-limits",
        ),
      );
      expect(screen.getByRole("tab", { name: "Session choice" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(document.getElementById("session-choice-limits")).toBeNull();

      await act(async () => {
        resolveChoice(
          new Response(
            JSON.stringify({
              revision: "rev-1",
              capabilities: { documentVersions: [1, 2], limitRules: true, effectiveLimits: true },
              settings: { ...EMPTY_CHOICE, schemaVersion: 2 },
            }),
            { status: 200 },
          ),
        );
      });
      await waitFor(() => expect(document.getElementById("session-choice-limits")).not.toBeNull());
      const limitsDetails = document.getElementById("session-choice-limits") as HTMLDetailsElement;
      expect(limitsDetails.open).toBe(true);
      expect(scrollIntoView).toHaveBeenCalled();

      // Collapsing Limits and editing another draft field must not reopen or scroll back.
      limitsDetails.open = false;
      scrollIntoView.mockClear();
      const spending = screen.getByLabelText("Spending") as HTMLSelectElement;
      const nextSpending = spending.value === "drain" ? "balance" : "drain";
      fireEvent.change(spending, { target: { value: nextSpending } });
      expect(spending.value).toBe(nextSpending);
      expect(limitsDetails.open).toBe(false);
      expect(scrollIntoView).not.toHaveBeenCalled();
    } finally {
      Element.prototype.scrollIntoView = originalScroll;
    }
  });

  it("keeps visited Multi-session tabs mounted so switching tabs preserves an unsaved Session choice draft", async () => {
    function SwitchToParentAndBack() {
      const navigate = useNavigate();
      return (
        <>
          <button type="button" onClick={() => navigate("/settings/multi-session#parent-sessions")}>
            Go parent
          </button>
          <button type="button" onClick={() => navigate("/settings/multi-session#session-choice")}>
            Go choice
          </button>
        </>
      );
    }

    mocks.authenticatedFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/v1/me/session-choice") && !url.includes("/meters")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              revision: "rev-1",
              capabilities: { documentVersions: [1, 2], limitRules: true, effectiveLimits: true },
              settings: { ...EMPTY_CHOICE, schemaVersion: 2 },
            }),
            { status: 200 },
          ),
        );
      }
      return Promise.resolve(
        new Response(
          JSON.stringify({
            connections: [],
            preferences: { settings: {} },
            meters: [],
            running: {},
            floors: {},
            tiles: {},
          }),
          { status: 200 },
        ),
      );
    });

    renderPage("/settings/multi-session#session-choice", <SwitchToParentAndBack />);
    const spending = (await screen.findByLabelText("Spending")) as HTMLSelectElement;
    const editedValue = spending.value === "drain" ? "balance" : "drain";
    fireEvent.change(spending, { target: { value: editedValue } });
    expect(spending.value).toBe(editedValue);

    fireEvent.click(screen.getByRole("button", { name: "Go parent" }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Parent sessions" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.getByTestId("settings-group-parent-sessions")).toBeVisible();
    expect(
      screen.getByTestId("settings-group-session-choice").closest('[data-slot="tabs-content"]'),
    ).toHaveAttribute("hidden");

    fireEvent.click(screen.getByRole("button", { name: "Go choice" }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Session choice" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect((screen.getByLabelText("Spending") as HTMLSelectElement).value).toBe(editedValue);
  });

  it("reveals and focuses Voice input, Polling fields and Compact progress directly via hash", async () => {
    renderPage("/settings/general#voice-input");
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Speech source" })).toHaveFocus(),
    );
    cleanup();

    renderPage("/settings/general#session-polling:window");
    await waitFor(() => expect(screen.getByLabelText("Polling window")).toHaveFocus());
    cleanup();

    renderPage("/settings/general#session-polling:background");
    await waitFor(() =>
      expect(
        screen.getByRole("switch", {
          name: "Deprioritize background and Goal sessions while polling",
        }),
      ).toHaveFocus(),
    );
    cleanup();

    renderPage("/settings/usage#compact-progress");
    await waitFor(() =>
      expect(screen.getByTestId("compact-progress-indicator-toggle")).toHaveFocus(),
    );
  });

  it("persists moved polling and mobile-controls settings to their existing keys", () => {
    const general = renderPage("/settings/general");
    fireEvent.change(screen.getByLabelText("Polling window"), { target: { value: "12" } });
    fireEvent.click(
      screen.getByRole("switch", {
        name: "Deprioritize background and Goal sessions while polling",
      }),
    );
    const navPrefs = JSON.parse(localStorage.getItem("omnigent:session-navigation") ?? "{}");
    expect(navPrefs.pollingActiveWindowHours).toBe(12);
    expect(navPrefs.deprioritizeBackgroundSessions).toBe(false);
    general.unmount();

    renderPage("/settings/mobile-controls");
    const preview = screen.getByLabelText("Show key bar on this page");
    expect(preview).toBeInTheDocument();
    expect(document.querySelector('[data-settings-item="mobile-controls"]')).not.toBeNull();
  });
});
