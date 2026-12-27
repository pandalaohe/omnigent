import { withBasePath } from "@/lib/basePath";
import { sessionIdAtPath } from "@/lib/sessionRoutes";
import { useWarmSwitchConversationId } from "@/lib/warmSessionSwitch";
import {
  useLoadedConversation,
  useLoadedConversations,
  useLoadedConversationsSelector,
} from "@/hooks/useSidebarData";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { PaneLoading } from "@/components/PageLoading";
import { GridSessionsProvider, useGridSessions } from "@/grid/GridSessionsContext";
import { GridWorkspace } from "@/grid/GridWorkspace";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { PullRequestLinkHost } from "@/shell/pullRequestLinks/PullRequestLinkHost";
import {
  LazyFileActionHost,
  LazyGoToFileHost,
  LazyShowAllPullRequestsCommand,
  LazyWorkspaceTabsHost,
  routeToWorkspaceTabs,
  showAgentBrowserTab,
  showWorkspaceBrowserView,
  showWorkspaceTabOrChooser,
  useTabsSidebar,
} from "@/shell/workspaceTabsRouting";
import {
  type ComponentProps,
  type CSSProperties,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  ShellCommandContext,
  ShellCommandDraftContext,
  shellCommandLanguages,
  shellForCommandLanguage,
} from "./ShellCommandContext";
import { useSplitOnScreen } from "./chatPaneToolbarHost";
import { ChatPaneStrip } from "./ChatPaneStrip";
import { HeldMessageBanner } from "@/discussion/DiscussionLinks";
import { DiscussionView } from "@/discussion/DiscussionView";
import { usePanesView } from "./panesViewGate";
import { useFloatingPanes, useFloatingPanesShown } from "./useFloatingPanes";
import {
  Outlet,
  useLocation,
  useNavigate,
  useParams,
  useRebasePath,
  useSearchParams,
} from "@/lib/routing";
import { useDesktopCommand } from "@/lib/desktopCommands";
import { isTaskBoardSidebarEntry, taskBoardSidebarState } from "@/pages/taskBoard/taskBoardLayers";
import { CANVAS_CONVERSATION_MIN_WIDTH } from "@/canvas/CanvasWorkspace";
import { isCanvasPathname } from "@/canvas/canvasNavigation";
import { useCanvasSidebar } from "@/canvas/useCanvasSidebar";
import {
  PROJECT_LABEL_KEY,
  type Conversation,
  useProjects,
  useSyncMutedProjects,
} from "@/hooks/useConversations";
import { effectiveWorktree } from "@/lib/types";
import { conversationDisplayLabel, UNTITLED_CONVERSATION_LABEL } from "./sidebarNav";
import { useSessionAgent } from "@/hooks/useAgents";
import { useOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { useStableCallback } from "@/hooks/useStableCallback";
import type { Session, SessionStatus } from "@/lib/types";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import { useDeadKeyShortcutGuard } from "@/hooks/useDeadKeyShortcutGuard";
import { useFocusQuestionCardHotkey } from "@/hooks/useQuestionCardHotkeys";
import { useFloatingComposerSupport } from "@/hooks/useFloatingComposerSupport";
import { useSidebarToggleHotkeys } from "@/hooks/useSidebarToggleHotkeys";
import { useSessionNavigationPreferences } from "@/hooks/useSessionNavigationPreferences";
import { useWorkspaceFullScreenCommand } from "@/shell/workspaceCommands/useWorkspaceFullScreenCommand";
import { rightPanelCollapsesItself } from "./rightPanelCollapse";
import { useRailControlsWidth } from "./workspaceTabs/railControlsWidth";
import { useCommandPaletteHotkey } from "@/hooks/useCommandPaletteHotkey";
import { useHistoryNavigation } from "@/hooks/useHistoryNavigation";
import { useNewSessionHotkey } from "@/hooks/useNewSessionHotkey";
import { useNewShellHotkey } from "@/hooks/useNewShellHotkey";
import { useSettingsHotkey } from "@/hooks/useSettingsHotkey";
import { useIsEmbedded } from "@/lib/embedded";
import { AgentInfoContent, agentHasInfo } from "@/components/AgentInfo";
import { useIdleNotifications } from "@/hooks/useIdleNotifications";
import { useSoundAlerts } from "@/hooks/useSoundAlerts";
import { useSystemStatusNotifications } from "@/hooks/useSystemStatusNotifications";
import { useSeedReadState } from "@/hooks/useUnseenConversations";
import { useToggleUnreadHotkey } from "@/hooks/useToggleUnreadHotkey";
import { useIOSViewportLock } from "@/hooks/useIOSViewportLock";
import { DesktopAppHandoffPage } from "@/components/DesktopAppHandoffPage";
import { useDesktopAppHandoff } from "@/hooks/useDesktopAppHandoff";
import { isDesktopLayout, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { isSessionWindow } from "@/lib/sessionWindow";
import { useIsSideBySideSidebarViewport } from "@/hooks/useIsSideBySideSidebarViewport";
import { useReportLocalTimezone } from "@/hooks/useReportLocalTimezone";
import { readFilesPanelPreferences, writeFilesPanelPreferences } from "@/lib/filesPanelPreferences";
import { useOptimisticTitle } from "@/lib/optimisticTitles";
import {
  clearClassicViewingTarget,
  clearViewingSourceMode,
  publishClassicViewingTarget,
  setViewingSourceMode,
} from "@/lib/activeViewingTarget";
import { derivePermissionLevel, isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import {
  cancelPendingRightSidebarFit,
  closeDesktopWindow,
  confirmDesktopQuit,
  fitWindowToRightSidebar,
  isAndroidShell,
  isIOSShell,
  isMacElectronShell,
  onNativeSidebarDrag,
  releaseWindowFromRightSidebar,
  reportRightSidebarVisibility,
  subscribeWidenWindowForRightSidebarChange,
  subscribeRightSidebarFitTarget,
  supportsBrowser,
  supportsFitWindowToRightSidebar,
  supportsWidenWindowForRightSidebar,
  updateBridge,
} from "@/lib/nativeBridge";
import { onBrowserActionClaimed } from "@/lib/browserActionBus";
import { useArtifactOpenRequest } from "@/hooks/useArtifactOpenRequest";
import { readAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { shouldQueueSend } from "@/lib/messageQueue";
import { onInAppLinkOpen } from "@/lib/openLinkInApp";
import {
  buildDesignModePrompt,
  dataUrlToFile,
  type DesignModeElement,
} from "@/lib/designModePrompt";
import {
  readInheritLastRightRailTab,
  readLastExplicitRightRailTabOrNull,
  readSessionWorkspaceState,
  writeLastExplicitRightRailTab,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import {
  readDefaultWorkspacePanelOpen,
  writeDefaultWorkspacePanelOpen,
} from "@/lib/workspacePanelPreferences";
import { readTranscriptViewDefault } from "@/lib/transcriptViewPreferences";
import {
  type DefaultWorkspaceTab,
  isDefaultWorkspaceTab,
  readInitialWorkspaceTab,
  readPinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  cachedTreeContains,
  executionLogTabKey,
  MAIN_EXECUTION_LOG_KEY,
  MAX_TREE_DEPTH,
  useChildSessions,
} from "@/hooks/useChildSessions";
import { useDebugMode } from "@/hooks/useDebugMode";
import { useBrowserAgentRelay } from "@/hooks/useBrowserAgentRelay";
import { browserViewOwnerId, openBrowserTab, readBrowserTabsState } from "@/hooks/useBrowserTabs";
import { useRevealBrowserOnAgentTabs } from "@/components/BrowserPane/agentTools/useRevealBrowserOnAgentTabs";
import { resyncBrowserSuppression } from "@/hooks/useSuppressBrowserView";
import { startSavingBrowserPages } from "@/lib/browserTabPages";
import {
  isAgentTerminalKey,
  PANEL_NO_TERMINAL_KEY,
  terminalTabKey,
  terminalDisplayLabel,
  useCreateTerminal,
  useDeleteTerminal,
  type TerminalInfo,
} from "@/hooks/useTerminals";
import { useWorkspaceResources } from "./useWorkspaceResources";
import { relativizeToWorkspace } from "@/hooks/useWorkspaceChangedFiles";
import { isShareableWorkspacePath } from "./fileCommands/model";
import { useUiOpenFile } from "@/hooks/useUiOpenFile";
import { citedFilePosition } from "./filePositionState";
import { fileLinkOpenOptions, useArrivedFileLink } from "./arrivedFileLink";
import { cn } from "@/lib/utils";
import {
  isNativeWrapper as isNativeWrapperLabel,
  nativeCodingAgentForSubagentWrapper,
  WRAPPER_LABEL_KEY,
} from "@/lib/nativeCodingAgents";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled, isSingleUserMode, SHARING_OFF_REASON } from "@/lib/capabilities";
import { useProjectKanbanEnabled } from "@/lib/projectKanbanPreferences";
import { isCurrentServerLocal } from "@/lib/serverOrigin";
import { holdsInitialDraft, isTempConvId, useChatStore } from "@/store/chatStore";
import { useSessionTasksActions } from "@/store/sessionTasksActions";
import { useCanStartSideChat } from "@/hooks/usePermissions";
import { supportsSideChat } from "@/lib/sideChat";
import { subagentTabId } from "@/lib/subagentTabs";
import {
  STARTING_GRACE_S,
  livenessRowFromSession,
  useSessionLiveness,
} from "@/hooks/useSessionLiveness";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { type InlinePanelContent, useResizableInlinePanel } from "@/hooks/useResizableInlinePanel";
import { panelKindFamily } from "@/lib/panelKind";
import {
  getPanelSizePreferencesSnapshot,
  subscribePanelSizePreferences,
} from "@/lib/panelSizePreferences";
import { useResizableSidebar } from "@/hooks/useResizableSidebar";
import { ChatHeader } from "./ChatHeader";
import type { ChildSessionLike } from "./subagentRailGroups";
import { ProjectHomeHeaderActions, ProjectHomeTitle } from "@/projectHome/ProjectHomeHeader";
import { projectNameFromHomePath } from "@/projectHome/projectHomeNavigation";
import { MobileHeaderControlsProvider } from "./MobileHeaderControlsSlot";
import type {
  FilePosition,
  OpenFileOptions,
  FileNavigationGuard,
  PullRequestsTarget,
  ShowPullRequestsOptions,
} from "./FileViewerContext";
import { revealFolderInFilesPanel } from "./FilesPanel";
import { selectPullRequestInPanel } from "./PullRequestPanel";
import type { ChangedSort } from "./FlatFileList";
import { SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { isMobileViewport, Sidebar } from "./Sidebar";
import { MobilePanelDrawer } from "./MobilePanelDrawer";
import { ResponsiveViewerSlot } from "./ResponsiveViewerSlot";
import { SidebarHeaderActions } from "./SidebarHeaderActions";
import { useSettingsRoute } from "./settingsNav";
import { useOpenSidebarForSettingsSearch } from "./settingsSearch/settingsSearchFocus";
import { isCachedAncestor, useRootSessionId, useSession } from "@/hooks/useSession";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import {
  TerminalFirstContextProvider,
  type TerminalFirstContextValue,
} from "./TerminalFirstContext";
import { AppShellWorkspacePanels } from "./AppShellWorkspacePanels";
import { PermissionsModal } from "@/components/PermissionsModal";
import { PeerHeldPanel } from "@/components/PeerHeldPanel";
import { AppShellOverlays } from "./AppShellOverlays";
import { WorkspaceFileFinder } from "./WorkspaceFileFinder";
import { MarkAllReadPaletteCommand } from "./markAllReadPaletteCommand";
import { ResumeSandboxPaletteCommand } from "./resumeSandboxCommand";
import { AppShellRootProviders } from "./AppShellRootProviders";
import { replaceThemePicker } from "@/store/themePicker";
import { replaceFeatureFlagsPicker } from "@/store/featureFlagsPicker";
import { commandViewForPath, useCommandSession } from "./commandContext";
import { CloseShellDialog } from "./CloseShellDialog";
import { joinShellTabsCloses, type ShellTabsClose, useShellCloseRequest } from "./shellCloseCheck";
import { CloseWindowDialog } from "./CloseWindowDialog";
import { QuitDialog } from "./QuitDialog";
import { ForkSessionDialog } from "./ForkSessionDialog";
import { ForkDialogContextProvider, type ForkDialogContextValue } from "./ForkDialogContext";
import { resolveDefaultShell } from "./preferredShell";
import { type ShellCloseCallbacks, WorkspacePanel } from "./WorkspacePanel";
import { SessionRail } from "./SessionRail";
import {
  SessionCostButton,
  SessionOverview,
  useDockedOverviewOpen,
  useIsWideViewport,
} from "./SessionOverview";
import type { RightRailTab } from "./railTabs";
import { requestSpaceRailTab, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { spaceRailKey } from "@/spaces/host/spaceSession";
import { SpaceNewSessionPanel } from "@/spaces/ui/SpaceRailTabs";
import { useSessionSpaces } from "@/spaces/ui/spaceQueries";
import { useAdoptStartedSpaceSession } from "@/spaces/ui/useAdoptStartedSpaceSession";

/**
 * Top-level layout. The sidebar and right panels are responsive:
 *
 *   - **Mobile (`< md`)**: fixed full-screen overlays. When open they cover
 *     the chat with a translate-x slide-in. The sidebar's own X button
 *     dismisses (no backdrop — the overlay covers the viewport edge-to-edge,
 *     so there is no "outside" to click, and a `bg-black/20` layer behind
 *     it caused a persistent grey artifact at the iOS safe-area insets).
 *   - **Desktop (`md+`)**: static flex siblings. Open ↔ closed animates
 *     each panel's width, pushing the main content accordingly. No backdrop —
 *     side panels aren't covering anything.
 *
 * The right slot holds either `FilesPanel` (file tree / changed list) or
 * `FileViewer` (code + comments) — never both at once. Selecting a file
 * transitions from the list to the code view in the same slot. The "← Back"
 * button in `FileViewer` returns to the list.
 *
 * Default open state is taken from the initial viewport: the left sidebar is
 * open on desktop and closed on mobile. The right files panel starts closed.
 *
 * **Mobile session-rail entry**: the desktop right column has no room on
 * a phone, so the rail's contents are reached via a top-right FAB that
 * opens a dropdown with "Files", "Changes" and "Terminals" (the latter
 * only when one or more terminals exist). Each entry opens the matching
 * push panel — the FAB and the desktop rail tabs route through the same
 * open*() handlers.
 *
 * **Right rail tabs (desktop)**: the aside is internally tabbed between
 * Files, Changes, Terminals and Agents so each can claim the full rail
 * height instead of competing for a vertically-split slot. Files (full
 * folder tree) and Changes (changed-files-only flat list) are peer tabs —
 * the selected tab *is* the scope. Opening a file (chat link or rail click)
 * forces the rail to a files scope so the viewer is visible. Terminal-first
 * sessions render the terminal inline in main. Shells have no nav tab — they
 * open as closable soft tabs in the rail's tab strip. The Agents tab only
 * appears once there's more than one agent (the root has at least one child).
 */

// `null` in panel state means Chat view, but an absent sessionStorage entry
// means "use the configured default." Keep an explicit marker so choosing Chat
// can override a Terminal default when the user returns to that conversation.
const CHAT_VIEW_STORAGE_VALUE = "__chat__";
const NO_RUNNER_HEALTH_SESSIONS: { id: string }[] = [];

/**
 * Resolve the terminal-view target for `?view=terminal`.
 *
 * The URL param names only the SURFACE (chat vs terminal), never which
 * terminal, so restoring straight from it would rewrite a rail-opened shell
 * to the agent pane. The precise target lives in the per-session store, which
 * the panel setter writes alongside the param — prefer it, and fall back to
 * the agent terminal for a deep link that carries no stored target.
 *
 * :param stored: Per-session stored panel key (null when absent).
 * :param agentKey: The session's agent-terminal key (or the no-target sentinel).
 * :returns: The terminal key the view should open on.
 */
/**
 * The rail open-state a session restores to: its saved choice, else the Appearance
 * default. A deep link to a file, a comment or the Agents tab reveals the rail
 * without rewriting the saved choice.
 */
function restoredRailOpen(
  conversationId: string,
  canvasMode: boolean,
  searchParams: URLSearchParams,
): boolean {
  return (
    (readSessionWorkspaceState(conversationId).open ??
      (canvasMode ? false : readDefaultWorkspacePanelOpen())) ||
    hasWorkspaceUrlSignal(searchParams)
  );
}

/** Whether the URL asks the rail for a file, a comment or the Agents tab. */
function hasWorkspaceUrlSignal(searchParams: URLSearchParams): boolean {
  const file = searchParams.get("file");
  const comment = searchParams.get("comment");
  return (
    searchParams.get("panel") === "agents" ||
    (file !== null && file !== "") ||
    (comment !== null && comment !== "")
  );
}

function resolveTerminalViewKey(stored: string | null, agentKey: string): string {
  return stored !== null && stored !== CHAT_VIEW_STORAGE_VALUE ? stored : agentKey;
}

/** The rail tab a session with nothing remembered opens on. Two preferences
    meet here: "carry my last pick forward" (on by default) only applies once
    there IS a pick, so until then — and whenever it is off — the Appearance
    default decides. */
function inheritedOrDefaultRightRailTab(): RightRailTab | null {
  const lastExplicit = readInheritLastRightRailTab() ? readLastExplicitRightRailTabOrNull() : null;
  return lastExplicit ?? readInitialWorkspaceTab();
}

/**
 * Working fields for an off-window session's archive confirmation. The streamed
 * open-session row decides, or the snapshot until it loads; a row fetched by id
 * lacks the background flag until the stream settles it, so the snapshot's stands
 * in. The live store only adds work, since a fresh bind starts idle.
 */
function offWindowArchiveState(
  row: Conversation | null,
  snapshot: Pick<Session, "status" | "pendingElicitations" | "backgroundTaskCount">,
  boundStatus: SessionStatus | null,
  boundBackgroundTaskCount: number,
): Pick<Conversation, "status" | "pending_elicitations_count" | "background_work_running"> {
  const snapshotBackground =
    snapshot.status === "waiting" || (snapshot.backgroundTaskCount ?? 0) > 0;
  const reportedStatus: string | undefined = row ? row.status : snapshot.status;
  let status: Conversation["status"] = "idle";
  if (boundStatus === "running" || reportedStatus === "running") status = "running";
  else if (reportedStatus === "failed") status = "failed";
  return {
    status,
    pending_elicitations_count: row
      ? (row.pending_elicitations_count ?? 0)
      : (snapshot.pendingElicitations?.length ?? 0),
    // `waiting` is the loop parked on background work, which rows report separately.
    background_work_running:
      (row?.background_work_running ?? snapshotBackground) ||
      reportedStatus === "waiting" ||
      boundStatus === "waiting" ||
      boundBackgroundTaskCount > 0,
  };
}

function isKnownTopLevelConversation(
  id: string | undefined,
  row: Conversation | null,
  session: Session | null,
): boolean {
  return row != null || (session != null && session.id === id && session.parentSessionId == null);
}

function sessionShareDisabledReason(
  canShare: boolean,
  info: ReturnType<typeof useServerInfo>,
): string | undefined {
  if (!canShare) return undefined;
  if (isCurrentServerLocal()) return "Sharing is unavailable from a local server.";
  return info !== "loading" && info.sharing_mode === "off" ? SHARING_OFF_REASON : undefined;
}

function sessionActionGates({
  conversationId,
  isKnownTopLevel,
  isChildSession,
  permissionLevel,
  serverInfo,
}: {
  conversationId: string | undefined;
  isKnownTopLevel: boolean;
  isChildSession: boolean;
  permissionLevel: number | null;
  serverInfo: ReturnType<typeof useServerInfo>;
}) {
  const canShare =
    !!conversationId &&
    isKnownTopLevel &&
    isOwnerLevel(permissionLevel) &&
    !isSingleUserMode(serverInfo);
  // Any viewer can fork, sub-agents included (that promotes a child to top level),
  // once the session kind is known so the action doesn't flicker in.
  const canFork =
    !!conversationId &&
    (isKnownTopLevel || isChildSession) &&
    (permissionLevel === null || permissionLevel >= 1);
  return {
    canShare,
    canFork,
    shareDisabledReason: sessionShareDisabledReason(canShare, serverInfo),
  };
}

function useHeaderConversation(conversationId: string | undefined, conversationsLoading: boolean) {
  const serverConversationId = isTempConvId(conversationId) ? undefined : conversationId;
  // By-id reads, so other sessions' row updates skip the shell.
  const activeConv = useLoadedConversation(serverConversationId) ?? null;
  const conversationsLoaded = useLoadedConversationsSelector((loaded) => loaded.rows !== undefined);
  const { session: activeSession, isLoading: sessionLoading } = useSession(serverConversationId);
  const { data: boundAgent } = useSessionAgent(serverConversationId ?? null);
  const permissionLevel = derivePermissionLevel(
    activeSession,
    sessionLoading,
    activeConv,
    conversationId,
    conversationsLoaded,
  );
  const optimisticConversationTitle = useOptimisticTitle(conversationId ?? "");
  // Temporary rows supply display text, not server-side actions.
  const temporaryRow = useLoadedConversation(isTempConvId(conversationId) ? conversationId : null);
  const provisionalConv = temporaryRow?.provisional === true ? temporaryRow : null;
  const isChildSession = activeSession?.parentSessionId != null;
  const parentConv = useLoadedConversation(activeSession?.parentSessionId) ?? null;
  const { session: parentSession } = useSession(activeSession?.parentSessionId);
  const { data: projectSummaries } = useProjects();
  const breadcrumbConv = isChildSession ? parentConv : (activeConv ?? provisionalConv);
  const headerConversationTitle =
    breadcrumbConv?.title ||
    (isChildSession ? parentSession?.title : activeSession?.title) ||
    (breadcrumbConv ? conversationDisplayLabel(breadcrumbConv) : null) ||
    (isTempConvId(conversationId)
      ? (optimisticConversationTitle ?? UNTITLED_CONVERSATION_LABEL)
      : null) ||
    (isChildSession || activeSession?.id === conversationId ? UNTITLED_CONVERSATION_LABEL : null);
  const headerProjectSummary =
    breadcrumbConv?.project_id != null
      ? projectSummaries?.find((p) => p.id === breadcrumbConv.project_id)
      : undefined;
  const headerProjectName =
    headerProjectSummary?.name ?? breadcrumbConv?.labels?.[PROJECT_LABEL_KEY] ?? null;
  const headerProjectIcon = headerProjectSummary?.icon ?? null;
  const headerTitleLinkTo =
    isChildSession && activeSession?.parentSessionId
      ? `/c/${activeSession.parentSessionId}`
      : undefined;
  const isKnownTopLevel = isKnownTopLevelConversation(conversationId, activeConv, activeSession);
  const activeSessionMatchesConversation = activeSession?.id === conversationId;
  // The off-window archive confirmation's sources; see `offWindowArchiveState`.
  const openSessionRow = useOpenSessionRow(
    !conversationsLoading && !activeConv && isKnownTopLevel && isOwnerLevel(permissionLevel)
      ? (serverConversationId ?? null)
      : null,
  );
  const boundSessionStatus = useChatStore((s) =>
    s.conversationId === serverConversationId ? s.sessionStatus : null,
  );
  const boundBackgroundTaskCount = useChatStore((s) =>
    s.conversationId === serverConversationId ? s.backgroundTaskCount : 0,
  );
  const actionConversation = useMemo<Conversation | null>(() => {
    if (!isOwnerLevel(permissionLevel)) return null;
    if (activeConv) return activeConv;
    if (!activeSessionMatchesConversation || !activeSession) return null;
    return {
      id: activeSession.id,
      object: "conversation",
      title: activeSession.title,
      created_at: activeSession.createdAt,
      updated_at: activeSession.createdAt,
      labels: activeSession.labels ?? {},
      // Only the snapshot carries the archive flag for off-window sessions.
      archived: activeSession.archived ?? false,
      permission_level: activeSession.permissionLevel,
      runner_id: activeSession.runnerId ?? null,
      host_id: activeSession.hostId ?? null,
      workspace: activeSession.workspace ?? null,
      agent_id: activeSession.agentId,
      agent_name: activeSession.agentName,
      family: activeSession.family,
      git_branch: activeSession.gitBranch ?? null,
      parent_session_id: activeSession.parentSessionId ?? null,
      // `useArchivePrompt` applies `isSessionWorking` to these.
      ...offWindowArchiveState(
        openSessionRow,
        activeSession,
        boundSessionStatus,
        boundBackgroundTaskCount,
      ),
    };
  }, [
    activeConv,
    activeSession,
    activeSessionMatchesConversation,
    boundBackgroundTaskCount,
    boundSessionStatus,
    openSessionRow,
    permissionLevel,
  ]);
  const serverInfo = useServerInfo();
  const { canShare, canFork, shareDisabledReason } = sessionActionGates({
    conversationId,
    isKnownTopLevel,
    isChildSession,
    permissionLevel,
    serverInfo,
  });
  const hasAgentInfo =
    serverConversationId != null && agentHasInfo(boundAgent, serverConversationId);
  const { forkDisabledReason } = useSessionActionRestrictions(serverConversationId, activeConv);
  return {
    activeConv,
    activeSession,
    boundAgent,
    permissionLevel,
    isChildSession,
    conversationTitle: headerConversationTitle,
    projectName: headerProjectName,
    projectIcon: headerProjectIcon,
    titleLinkTo: headerTitleLinkTo,
    actionConversation,
    canShare,
    canFork,
    shareDisabled: shareDisabledReason !== undefined,
    shareDisabledReason,
    hasAgentInfo,
    hasHeaderMenu: canShare || hasAgentInfo,
    forkDisabledReason,
    serverConversationId,
    wrapperLabel:
      activeSession?.labels?.[WRAPPER_LABEL_KEY] ?? activeConv?.labels?.[WRAPPER_LABEL_KEY] ?? null,
  };
}

export function AppShell() {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const setDraft = useCallback((key: string, command: string | null) => {
    setDrafts((current) => {
      if (command !== null) return { ...current, [key]: command };
      const { [key]: _discarded, ...remaining } = current;
      return remaining;
    });
  }, []);
  const draftContext = useMemo(() => ({ drafts, setDraft }), [drafts, setDraft]);
  return (
    <GridSessionsProvider>
      <MobileHeaderControlsProvider>
        <ShellCommandDraftContext.Provider value={draftContext}>
          <AppShellImpl />
        </ShellCommandDraftContext.Provider>
      </MobileHeaderControlsProvider>
    </GridSessionsProvider>
  );
}

// Reads grid context here so pane focus changes don't re-render the whole shell.
function GridSessionMain(props: ComponentProps<"main">) {
  const grids = useGridSessions();
  return <main {...props} data-grid-session={grids?.enabled ? grids.conversationId : undefined} />;
}

function AppShellImpl() {
  const { nativeMobileHeaderMode, showGoalSessionMarkers } = useSessionNavigationPreferences();
  const shellDrafts = useContext(ShellCommandDraftContext);
  // Cmd/Ctrl+Enter accepts the pending harness approval prompt. Bound once
  // here so it works on every chat route, regardless of where focus sits.
  useApproveHotkey();
  // Suppress the accent a dead-key chord (⌥`) leaves in the IME-editable field.
  useDeadKeyShortcutGuard();
  // Cmd+Shift+G on macOS, Alt+Shift+G elsewhere, focuses the pending question card.
  useFocusQuestionCardHotkey();
  // On macOS desktop with floating_composer on, ⇧⌘Space opens the New Agent panel.
  useFloatingComposerSupport();

  // Lock the iOS shell to the visual viewport so the soft keyboard can't pan
  // the whole document (which would hide the header and break the layout).
  // No-op off the iOS shell. Scoped here so auth pages keep normal scrolling.
  useIOSViewportLock();

  // Report this browser's timezone for future agent-created automations.
  useReportLocalTimezone();

  const desktopUpdates = useMemo(() => updateBridge(), []);
  const [updateOverlayHeight, setUpdateOverlayHeight] = useState(0);
  useEffect(() => {
    if (!desktopUpdates?.getOverlayHeight || !desktopUpdates.onOverlayHeight) return;
    let alive = true;
    let receivedPush = false;
    const unsubscribe = desktopUpdates.onOverlayHeight((height) => {
      receivedPush = true;
      setUpdateOverlayHeight(Math.max(0, Math.round(Number(height) || 0)));
    });
    void desktopUpdates
      .getOverlayHeight()
      .then((height) => {
        if (alive && !receivedPush) {
          setUpdateOverlayHeight(Math.max(0, Math.round(Number(height) || 0)));
        }
      })
      .catch(() => {
        // Older/mismatched shells may expose the method before registering IPC.
      });
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [desktopUpdates]);

  // Read early: the conversationId scopes the per-session workspace state
  // (rail open/width/tab/open files) used throughout this component.
  const { conversationId, extensionId, gridId } = useParams<{
    conversationId: string;
    extensionId: string;
    gridId: string;
  }>();
  const headerConversationId = useWarmSwitchConversationId(conversationId);
  const location = useLocation();
  const navigateTo = useNavigate();
  const taskBoardSidebar = isTaskBoardSidebarEntry(location.state);
  const rebasePath = useRebasePath();
  const serverInfo = useServerInfo();
  const canvasMode =
    extensionId === undefined &&
    isCanvasPathname(location.pathname, rebasePath("/canvas")) &&
    isFeatureEnabled(serverInfo, "canvas");
  const [canvasReservedWidth, setCanvasReservedWidth] = useState(0);
  // A client-only temp id (`temp:*`, shown while `createSession` is in flight)
  // has no server session behind it. Feed every server-scoped hook this instead
  // of the raw route id so none of them fetch `/v1/sessions/temp:*` during the
  // create window (or on a stale temp reload, before ChatPage redirects).
  const serverConversationId = isTempConvId(conversationId) ? undefined : conversationId;
  const shellSessionId = useChatStore((s) =>
    s.continuousRoute && s.continuousRoute.openedId === serverConversationId
      ? s.continuousRoute.activeId
      : serverConversationId,
  );
  const shellRotated = shellSessionId !== undefined && shellSessionId !== serverConversationId;
  const shellRoutePending = useChatStore(
    (s) =>
      serverConversationId !== undefined && s.continuousRoutePendingId === serverConversationId,
  );
  const shellSessionRef = useRef<string | undefined>(shellSessionId);
  shellSessionRef.current = shellSessionId;
  const pendingConversation = conversationId != null && serverConversationId == null;
  const handedOverConversation = useDesktopAppHandoff(
    serverConversationId,
    !isCanvasPathname(location.pathname, rebasePath("/canvas")) &&
      !new URLSearchParams(location.search).has("file"),
  );
  // With tabs enabled, links, pages and shells open there. The session ref stays null
  // until a new session has its real id: there are no tabs to open in before that.
  const tabsSidebar = useTabsSidebar();
  // Pull Requests v2 shows each pull request in its own sidebar tab, and gives chat PR links a menu.
  const pullRequestsV2 = usePullRequestsV2();
  const floatingPanes = useFloatingPanes();
  const floatingPanesShown = useFloatingPanesShown();
  const panesView = usePanesView();
  // The panes view shows the incoming session's panes from the store's switch, before the route
  // commits; its column switches with them, so they never paint in the outgoing session's card.
  const columnConversationId = panesView ? headerConversationId : conversationId;
  const splitSessionId =
    columnConversationId === conversationId && shellSessionId
      ? shellSessionId
      : columnConversationId;
  const splitOnScreen = useSplitOnScreen(splitSessionId);
  const tabsModeRef = useRef(false);
  tabsModeRef.current = tabsSidebar;
  const tabsSessionRef = useRef<string | null>(null);
  tabsSessionRef.current = tabsSidebar ? (serverConversationId ?? null) : null;
  // A narrow window shows the tabs in a drawer over the chat, as it does each classic panel.
  const [tabsDrawerOpen, setTabsDrawerOpen] = useState(false);
  const [tabsDrawerTarget, setTabsDrawerTarget] = useState<HTMLDivElement | null>(null);
  // The classic drawers answer only in a narrow window without the tabs.
  const classicDrawers = () => isMobileViewport() && !tabsModeRef.current;
  const [fileViewerCommentsOpen, setFileViewerCommentsOpen] = useState(false);
  const [mobileFileTarget, setMobileFileTarget] = useState<HTMLDivElement | null>(null);
  const [rightRailTab, setRightRailTab] = useState<RightRailTab | null>(() => {
    if (!conversationId) return "files";
    const persistedTab = readSessionWorkspaceState(conversationId).rightRailTab;
    if (persistedTab) return persistedTab;
    return inheritedOrDefaultRightRailTab();
  });
  const [openPanels, setOpenPanels] = useState<DefaultWorkspaceTab[]>(() =>
    conversationId ? (readSessionWorkspaceState(conversationId).openPanels ?? []) : [],
  );
  const [restoredFixedPage, setRestoredFixedPage] = useState<RightRailTab | undefined>(() =>
    conversationId ? readSessionWorkspaceState(conversationId).restoredFixedPage : undefined,
  );
  const restoreFixedRailPage = useCallback((tab: RightRailTab) => {
    // A restored page stays available without becoming a closable strip tab.
    setRestoredFixedPage(tab);
    setRightRailTab(tab);
  }, []);
  const selectRightRailTab = useCallback((next: RightRailTab | null) => {
    setRestoredFixedPage(undefined);
    // The tabs sidebar shows a page in its tab; the classic selection stays as it was saved.
    if (tabsModeRef.current) {
      const tabsSession = tabsSessionRef.current;
      if (tabsSession === null) return;
      void routeToWorkspaceTabs(async (tabs) =>
        tabs.isWorkspacePage(next) ? tabs.openWorkspacePage(tabsSession, next) : { ok: true },
      );
      return;
    }
    setRightRailTab(next);
    if (isDefaultWorkspaceTab(next) && !readPinnedWorkspaceTabs().includes(next)) {
      setOpenPanels((previous) => (previous.includes(next) ? previous : [...previous, next]));
    }
  }, []);
  const [searchParams, setSearchParams] = useSearchParams();
  const discussionsOn = !!serverConversationId && isFeatureEnabled(serverInfo, "discussions");
  const discussionId = discussionsOn ? searchParams.get("discussion") : null;
  const agentsPanelRequested = searchParams.get("panel") === "agents";
  const [sidebarOpenPreference, setSidebarOpen] = useCanvasSidebar(canvasMode, initialSidebarOpen);
  // Extension pages own their top chrome. The shell header only carries the
  // collapsed-sidebar toggle there, so skip it while the sidebar is open and
  // let the page use the full height (ExtensionViewHost drops its inset).
  const extensionOwnsHeader = extensionId !== undefined && sidebarOpenPreference;
  const [sidebarPeek, setSidebarPeek] = useState(false);
  useEffect(() => {
    if (canvasMode) setSidebarPeek(false);
  }, [canvasMode]);

  // Desktop settings and the mobile landing show the settings navigation.
  // Mobile section links keep the drawer state chosen by navigation.
  // Restore the prior sidebar preference when leaving settings.
  const { inSettings } = useSettingsRoute();
  const mobileViewport = useIsMobileViewport();
  const previousSettingsMobileRef = useRef(mobileViewport);
  const sidebarOpenBeforeSettingsRef = useRef<boolean | null>(null);
  const settingsLanding =
    location.pathname.replace(/\/$/, "") === rebasePath("/settings") && location.hash === "";
  useEffect(() => {
    const enteringMobile = mobileViewport && !previousSettingsMobileRef.current;
    previousSettingsMobileRef.current = mobileViewport;
    if (inSettings) {
      // Stash inside the updater so it reads the CURRENT value rather than a
      // closure captured before the pin, and so a re-render while already on
      // /settings can't overwrite the stash with the pinned-open value.
      setSidebarOpen((wasOpen) => {
        if (sidebarOpenBeforeSettingsRef.current === null) {
          sidebarOpenBeforeSettingsRef.current = wasOpen;
        }
        // A desktop pin is not a user-opened mobile drawer.
        return !isMobileViewport() || settingsLanding || (!enteringMobile && wasOpen);
      });
      setSidebarPeek(false);
      return;
    }
    // Leaving /settings: restore, then clear the stash so the next visit
    // captures fresh state.
    if (sidebarOpenBeforeSettingsRef.current !== null) {
      setSidebarOpen(sidebarOpenBeforeSettingsRef.current);
      sidebarOpenBeforeSettingsRef.current = null;
    }
  }, [inSettings, settingsLanding, setSidebarOpen, mobileViewport]);

  // ⌘K's "Search settings…" opens the sidebar so its field can be seen. From outside Settings the
  // sidebar's state is recorded first, so Back restores a collapsed sidebar, as after any other trip.
  useOpenSidebarForSettingsSearch(() => {
    setSidebarOpen((wasOpen) => {
      if (!inSettings && sidebarOpenBeforeSettingsRef.current === null) {
        sidebarOpenBeforeSettingsRef.current = wasOpen;
      }
      return true;
    });
  });

  // Below md an open sidebar is a full-window drawer, so narrowing closes it
  // (except the settings menu) and remembers the desktop state for widening.
  // The tabs host sits in the Workspace drawer once a narrow window has mounted it.
  const tabsInDrawer = mobileViewport && tabsDrawerTarget !== null;
  const railControlsWidth = useRailControlsWidth(conversationId);
  const sideBySideSidebar = useIsSideBySideSidebarViewport();
  const atSettingsRoot =
    inSettings &&
    location.pathname.replace(/\/$/, "") === rebasePath("/settings") &&
    location.hash === "";
  const lastMobileViewportRef = useRef(mobileViewport);
  const lastSidebarOpenRef = useRef(sidebarOpenPreference);
  const sidebarOpenBeforeNarrowRef = useRef(false);
  useLayoutEffect(() => {
    const opened = sidebarOpenPreference && !lastSidebarOpenRef.current;
    lastSidebarOpenRef.current = sidebarOpenPreference;
    if (lastMobileViewportRef.current === mobileViewport) {
      // Opening the drawer while narrow replaces the remembered desktop state.
      if (mobileViewport && opened && !inSettings) sidebarOpenBeforeNarrowRef.current = false;
      return;
    }
    lastMobileViewportRef.current = mobileViewport;
    if (!mobileViewport) {
      const reopen = sidebarOpenBeforeNarrowRef.current;
      sidebarOpenBeforeNarrowRef.current = false;
      if (inSettings && reopen) sidebarOpenBeforeSettingsRef.current = true;
      if (inSettings || reopen) setSidebarOpen(true);
      return;
    }
    if (inSettings) {
      // Hold the settings stash here so leaving settings while narrow can't open a drawer.
      sidebarOpenBeforeNarrowRef.current = sidebarOpenBeforeSettingsRef.current ?? false;
      sidebarOpenBeforeSettingsRef.current = false;
    } else {
      sidebarOpenBeforeNarrowRef.current = sidebarOpenPreference;
    }
    if (atSettingsRoot) return;
    setSidebarOpen(false);
    setSidebarPeek(false);
  }, [mobileViewport, sidebarOpenPreference, inSettings, atSettingsRoot, setSidebarOpen]);

  // Reads the same module-level store Sidebar drives, so the rail's ceiling
  // tracks the live sidebar width (including a drag) rather than a guess.
  const { width: sidebarWidth } = useResizableSidebar();
  // ?sidebar=open surfaces the session list on phone-width shells where the
  // sidebar is closed by default — the destination for a "N sessions need
  // your attention" notification tap, which would otherwise land on a bare
  // composer. One-shot: applied then stripped from the URL.
  useEffect(() => {
    if (searchParams.get("sidebar") !== "open") return;
    setSidebarOpen(true);
    const next = new URLSearchParams(searchParams);
    next.delete("sidebar");
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams, setSidebarOpen]);
  // Live open fraction (0→1) while the iOS edge-swipe drags the sidebar; null
  // when not dragging. Drives the mobile overlay's finger-tracking transform.
  const [sidebarDragProgress, setSidebarDragProgress] = useState<number | null>(null);
  // The iOS shell repurposes the left-edge swipe (normally back-navigation) to
  // drive the sidebar as an interactive drawer, streaming it over the native
  // bridge. begin/move track the finger (mobile overlay only — the desktop
  // width-based sidebar can't be partially slid, so it just settles); open/close
  // are the settle decision on release. No-op outside the iOS shell.
  useEffect(
    () =>
      onNativeSidebarDrag((phase, progress) => {
        if (phase === "open" || phase === "close") {
          setSidebarDragProgress(null);
          setSidebarOpen(phase === "open");
          return;
        }
        if (!isMobileViewport()) return;
        setSidebarDragProgress(progress);
      }),
    [setSidebarOpen],
  );
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(() =>
    conversationId ? (readSessionWorkspaceState(conversationId).selectedFilePath ?? null) : null,
  );
  // Comments panel min width applies only while the inline FileViewer is shown.
  const fileMinimumWidth = fileViewerCommentsOpen ? 720 : undefined;
  // Explicit opens override the URL, including opens without a cited position.
  const [fileNavigation, setFileNavigation] = useState<{
    conversationId: string | undefined;
    path: string;
    position: FilePosition | undefined;
  }>();
  const citationPath = searchParams.get("file");
  const citationLine = searchParams.get("line");
  const citationColumn = searchParams.get("column");
  const citationEndLine = searchParams.get("endLine");
  // Keep URL requests stable across viewer remounts, just like citation clicks.
  const urlNavigation = useMemo(() => {
    const position = citedFilePosition({
      line: Number(citationLine),
      column: Number(citationColumn),
      endLine: Number(citationEndLine),
    });
    if (!citationPath || !position) return undefined;
    return { conversationId, path: citationPath, position };
  }, [conversationId, citationPath, citationLine, citationColumn, citationEndLine]);
  const filePosition =
    fileNavigation?.conversationId === conversationId && fileNavigation?.path === selectedFilePath
      ? fileNavigation.position
      : urlNavigation?.path === selectedFilePath
        ? urlNavigation.position
        : undefined;
  // Ordered list of open file tabs. ``selectedFilePath`` is the active tab
  // (null = a scope view, Changed/All, is active). Tabs persist when the user
  // switches to a scope view or another rail tab; only ``closeFile`` removes
  // an entry. Seeded from the per-session store; a ?file= URL param is merged
  // in by the conversation-restore effect below.
  const [openFiles, setOpenFiles] = useState<string[]>(() =>
    conversationId ? (readSessionWorkspaceState(conversationId).openFiles ?? []) : [],
  );
  // ``selectedTerminalKey`` is the active shell tab (mutually exclusive with
  // ``selectedFilePath`` — the rail's content slot shows one thing). The set of
  // tabs itself is not stored: it derives 1:1 from the session's shell
  // inventory (see ``openTerminals`` below), so the tab strip always mirrors the
  // live terminal list. Persisted per-session so a switch/reload restores which
  // shell was focused; the prune effect clears it if that terminal is gone.
  const [selectedTerminalKey, setSelectedTerminalKey] = useState<string | null>(() =>
    conversationId ? (readSessionWorkspaceState(conversationId).selectedTerminalKey ?? null) : null,
  );
  // A shell opened by an explicit gesture may grab focus on connect; a restored
  // one may not. Scoped per session: a switch restores the next shell first.
  const autoFocusTerminalRef = useRef<{ conversationId: string; key: string } | null>(null);
  // Whether the workspace rail is maximized (covers the full content region,
  // hiding the chat column). Session-transient — a fresh visit starts docked.
  const [rightPanelMaximized, setRightPanelMaximized] = useState(false);
  // Sidebar open-state captured when entering full screen, so exiting can
  // restore whatever the user had (collapsed stays collapsed; open reopens).
  const sidebarOpenBeforeMaximizeRef = useRef(false);
  // Set while a full screen left the sidebar as it was, so leaving it does too.
  const maximizeKeptSidebarRef = useRef(false);
  // Scope of the mobile Files drawer: false = full folder tree, true =
  // changed-files-only flat list. On desktop the scope is the selected rail
  // tab (Files vs Changes); on a phone there's no tab strip, so the two FAB
  // entries open this drawer pinned to their scope.
  const [filesDrawerFlatView, setFilesDrawerFlatView] = useState(false);
  // Tracks which conversation the current rail tab / open-files state belongs
  // to, so the persist effect targets the right session even before a switch's
  // restore has re-rendered. Set by the conversation-restore effect.
  const stateConvRef = useRef<string | null>(conversationId ?? null);
  // Hidden (dot-prefixed) files are shown by default; the eye toggle hides them.
  const [filesPanelShowHidden, setFilesPanelShowHidden] = useState(true);
  // Lifted so the Changes list order and the FileViewer prev/next order
  // share one source of truth (otherwise the "X/N" index won't match the
  // list position). It starts from the last choice, or the alphabetical default.
  const [filesPanelSort, setFilesPanelSort] = useState<ChangedSort>(
    () => readFilesPanelPreferences().sort,
  );
  const [panelInitialKey, setPanelInitialKeyState] = useState<string | null>(null);
  const rememberTerminalDrawer = useCallback(
    (key: string | null) => {
      setPanelInitialKeyState(key);
      if (conversationId) {
        const storageKey = `omnigent.web.panel-key:${conversationId}`;
        sessionStorage.setItem(storageKey, key === null ? CHAT_VIEW_STORAGE_VALUE : key);
      }
    },
    [conversationId],
  );
  const [executionLogsKey, setExecutionLogsKey] = useState<string | null>(null);
  const [filesPanelOpen, setFilesPanelOpen] = useState(false);
  const [archivePanelOpen, setArchivePanelOpen] = useState(false);
  // Mobile-only full-screen drawers for the rail tabs that have no desktop
  // push panel of their own. On desktop these are tabs in the workspace rail;
  // on a phone they open as full-screen overlays from the session-menu FAB.
  const [subagentsPanelOpen, setSubagentsPanelOpen] = useState(false);
  const [shellsPanelOpen, setShellsPanelOpen] = useState(false);
  const [githubPanelOpen, setGithubPanelOpen] = useState(false);
  const [contentSearchPanelOpen, setContentSearchPanelOpen] = useState(false);
  const [tasksPanelOpen, setTasksPanelOpen] = useState(false);
  const [sideChatsPanelOpen, setSideChatsPanelOpen] = useState(false);
  // The right "Workspace" rail (WorkspacePanel) remembers its open/closed
  // state per session. A brand-new session (no saved `open`) follows the
  // Appearance "Workspace panel" default; reopening a session restores how
  // the user last left it. Toggled via the header's PanelRightIcon, mirroring
  // the sidebar collapse. With no conversation the rail can't render, so the
  // state stays false — leaving it true would let rail-gated side effects fire
  // on non-session routes like the home page.
  const [rightPanelOpen, setRightPanelOpen] = useState(() =>
    conversationId
      ? (readSessionWorkspaceState(conversationId).open ??
        (canvasMode ? false : readDefaultWorkspacePanelOpen()))
      : false,
  );
  const workspaceTabListRef = useRef<HTMLDivElement>(null);
  const focusWorkspaceTabsOnOpenRef = useRef(false);
  const rightPanelOpenRef = useRef(rightPanelOpen);
  const pendingRailCollapseRef = useRef<{ conversationId: string; search: string } | null>(null);
  const localFileUrlRef = useRef<URLSearchParams | null>(null);
  rightPanelOpenRef.current = rightPanelOpen;
  const [rightPanelVisibilityAnimating, setRightPanelVisibilityAnimating] = useState(false);
  // The rail frame follows the transcript while the router is still catching up.
  const [restoredRail, setRestoredRail] = useState<{
    conversationId: string | undefined;
    canvasMode: boolean;
  } | null>(null);
  if (
    restoredRail === null ||
    restoredRail.conversationId !== headerConversationId ||
    restoredRail.canvasMode !== canvasMode
  ) {
    const params =
      headerConversationId === conversationId
        ? searchParams
        : new URLSearchParams(window.location.search);
    setRestoredRail({ conversationId: headerConversationId, canvasMode });
    // ?file= / ?comment= deep links reveal the rail even if the session left it closed.
    // No session → no rail (false, so rail-gated effects stay quiet off session routes).
    setRightPanelOpen(
      headerConversationId ? restoredRailOpen(headerConversationId, canvasMode, params) : false,
    );
    setRightPanelVisibilityAnimating(false);
  }
  const rightPanelMotionTimerRef = useRef<number | null>(null);
  const cancelRightPanelVisibilityMotion = useCallback(() => {
    if (rightPanelMotionTimerRef.current !== null) {
      window.clearTimeout(rightPanelMotionTimerRef.current);
      rightPanelMotionTimerRef.current = null;
    }
    setRightPanelVisibilityAnimating(false);
  }, []);
  const setRightPanelOpenImmediately = useCallback(
    (open: boolean) => {
      cancelRightPanelVisibilityMotion();
      rightPanelOpenRef.current = open;
      setRightPanelOpen(open);
    },
    [cancelRightPanelVisibilityMotion],
  );
  const setRightPanelOpenAnimated = useCallback((open: boolean) => {
    if (rightPanelOpenRef.current === open) return;
    rightPanelOpenRef.current = open;
    if (rightPanelMotionTimerRef.current !== null) {
      window.clearTimeout(rightPanelMotionTimerRef.current);
    }
    setRightPanelVisibilityAnimating(true);
    setRightPanelOpen(open);
    rightPanelMotionTimerRef.current = window.setTimeout(() => {
      rightPanelMotionTimerRef.current = null;
      setRightPanelVisibilityAnimating(false);
      // Just past the rail's 200 ms transition in index.css.
    }, 250);
  }, []);
  /** Show the tabs sidebar: its drawer in a narrow window, else the rail. */
  const revealTabsSidebar = useCallback(() => {
    if (isMobileViewport()) setTabsDrawerOpen(true);
    else setRightPanelOpenAnimated(true);
  }, [setRightPanelOpenAnimated]);
  // Another session's tabs start with their drawer put away.
  useEffect(() => setTabsDrawerOpen(false), [conversationId]);
  useEffect(
    () => () => {
      if (rightPanelMotionTimerRef.current !== null) {
        window.clearTimeout(rightPanelMotionTimerRef.current);
      }
    },
    [],
  );
  const [shareOpen, setShareOpen] = useState(false);
  const [peerMessagesOpen, setPeerMessagesOpen] = useState(false);
  const [sharedConversationId, setSharedConversationId] = useState<string | null>(null);
  const [sharedFilePath, setSharedFilePath] = useState<string | undefined>();
  const [forkOpen, setForkOpen] = useState(false);
  const [forkSourceSessionId, setForkSourceSessionId] = useState<string | null>(null);
  const [forkHostSessionId, setForkHostSessionId] = useState<string | null>(null);
  // Truncation point for a "fork from here" opened from a message's
  // actions (ChatPage, via ForkDialogContext). `null` = full clone —
  // the mobile menu Clone entry's behavior. Cleared whenever the dialog
  // opens fresh or closes, so a later Clone doesn't silently truncate.
  const [forkUpToResponseId, setForkUpToResponseId] = useState<string | null>(null);
  const [forkWorkspaceRecovery, setForkWorkspaceRecovery] = useState(false);
  // Agent tools & policies dialog — the mobile counterpart of the desktop
  // AgentInfoButton popover, opened from the header's three-dot menu.
  const [agentInfoOpen, setAgentInfoOpen] = useState(false);
  // Single source of truth for "terminal view on" — toggle and rail
  // both route through setPanelInitialKey so they can't disagree.
  const panelOpen = panelInitialKey !== null;
  const executionLogsOpen = executionLogsKey !== null;
  const fileViewerOpen = selectedFilePath !== null;
  // Drives the Terminal-pill spinner for terminal-first sessions while
  // the runner is auto-creating the terminal. Surfaced via
  // TerminalFirstContext below.
  const terminalPending = useChatStore((s) => s.terminalPending);

  const debugMode = useDebugMode();
  // Reuse sidebar rows; the active-session snapshot covers sessions outside its cache.
  const conversationsLoaded = useLoadedConversationsSelector((loaded) => loaded.rows !== undefined);
  const { data: conversationsData, isLoading: conversationsLoading } = useLoadedConversations();
  // Mirror muted projects into the store that notifications and rows read.
  useSyncMutedProjects();
  // Surface sessions needing attention as OS notifications + a dock badge.
  // Mounted here (inside the Router) so it can navigate on click and knows
  // the active conversation id, which suppresses the notification/badge for
  // the session the user is actively viewing.
  useIdleNotifications(conversationId);
  // Play a local sound when a session newly needs the user's response; the
  // open conversation only rings for prompts (see the ringer's viewing rule).
  useSoundAlerts(conversationId);
  // New resource-monitor findings ride the same notification path (this hook
  // reads the sidebar's nudge-driven summary; it adds no poll).
  useSystemStatusNotifications();
  // Seed the per-user read-state (unread/seen) mirror from the conversation
  // list, so the sidebar dots reflect what the user did on any device.
  // `undefined` while the query is still loading (vs `[]` for a loaded-but-
  // empty list) so the seed — and the `hydrated` gate it flips — waits for
  // the real read-state, not the transient empty list on a deep-link/reload.
  const allConversations = useMemo(
    () => conversationsData?.pages.flatMap((p) => p.data),
    [conversationsData],
  );
  useSeedReadState(allConversations);
  const header = useHeaderConversation(headerConversationId, conversationsLoading);
  const activeConv = useLoadedConversation(serverConversationId) ?? null;
  const goalFrameState = showGoalSessionMarkers ? (activeConv?.goal_state ?? null) : null;
  // What ⌘K commands act on. The level is only authoritative once this route's snapshot loads.
  const commandSession = useCommandSession(serverConversationId, activeConv);
  const commandView = commandViewForPath(location.pathname, rebasePath);
  // Single-conversation snapshot (shared cache with chatStore.bindStream).
  // For sub-agent (child) sessions the sidebar list omits the row, so this
  // is the only path through which the UI learns the user's permission
  // level. ``derivePermissionLevel`` prefers this over ``activeConv``.
  const { session: activeSession, isLoading: sessionLoading } = useSession(serverConversationId);
  const focusLabel = discussionsOn
    ? (activeSession ?? activeConv)?.labels?.["omnigent.discussion_focus"]
    : null;
  const { session: sharedSession } = useSession(sharedConversationId);
  const sharedConv = useLoadedConversation(sharedConversationId);
  const { session: scopedForkSourceSession, error: scopedForkSourceError } =
    useSession(forkSourceSessionId);
  const { session: forkHostSession } = useSession(forkHostSessionId);
  const forkSourceSession = forkSourceSessionId ? scopedForkSourceSession : activeSession;
  const effectiveForkSourceSessionId = forkSourceSessionId ?? serverConversationId;
  const forkSourceReady = !forkSourceSessionId || scopedForkSourceSession !== null;
  // While a warm switch pends (store switched, router not committed), the rail
  // frame already shows the incoming session but its contents still render the
  // outgoing session's — mask them until the commit lands, matching file or not.
  const workspacePanelMasked = headerConversationId !== conversationId;
  const browserActive =
    !workspacePanelMasked &&
    sessionIdAtPath(withBasePath(location.pathname), rebasePath) === conversationId;
  useEffect(() => {
    if (
      !forkSourceSessionId ||
      scopedForkSourceSession !== null ||
      scopedForkSourceError === null ||
      !forkOpen
    )
      return;
    setForkOpen(false);
    toast.error("Couldn't load the session to fork. Try again.");
  }, [forkOpen, forkSourceSessionId, scopedForkSourceError, scopedForkSourceSession]);
  // Same liveness the chat surface switches on (see ChatPage / useSessionLiveness).
  // AppShell reads it only to drive the Terminal pill's "loading" state: a session
  // in `starting` (a relaunch the moment a message is sent — `turnActive`) is
  // coming up. Snapshot fallback so an off-sidebar/child session still gets its
  // `host_id`.
  const chatStatus = useChatStore((s) => s.status);
  // Server session status (driven by `session.status` SSE + snapshot). A
  // `failed` session suppresses the terminal-startup spinner so a crashed
  // runner shows only the error banner, not a spinner that can never resolve.
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  // Set when this client launches a runner outside the send path (a host
  // switch); extends the liveness startup grace so the move spins.
  const runnerLaunchedAt = useChatStore((s) => s.runnerLaunchedAt);
  const livenessRow = activeConv ?? livenessRowFromSession(activeSession);
  const liveness = useSessionLiveness(conversationId ?? undefined, livenessRow, {
    turnActive: chatStatus === "streaming",
    launchedAt: runnerLaunchedAt,
  });
  // Workspace relays and terminal inventory stay on the URL-scoped agent.
  const { data: boundAgent } = useSessionAgent(serverConversationId ?? null);
  const permissionLevel = derivePermissionLevel(
    activeSession,
    sessionLoading,
    activeConv,
    conversationId,
    conversationsLoaded,
  );
  const rotatedShellConv = useLoadedConversation(shellRotated ? shellSessionId : undefined) ?? null;
  const { session: rotatedShellSession, isLoading: rotatedShellSessionLoading } = useSession(
    shellRotated ? shellSessionId : undefined,
  );
  const { data: rotatedShellAgent } = useSessionAgent(shellRotated ? shellSessionId : null);
  const shellConv = shellRotated ? rotatedShellConv : activeConv;
  const shellSession = shellRotated ? rotatedShellSession : activeSession;
  const shellBoundAgent = shellRotated ? rotatedShellAgent : boundAgent;
  const shellPermissionLevel = shellRotated
    ? derivePermissionLevel(
        rotatedShellSession,
        rotatedShellSessionLoading,
        rotatedShellConv,
        shellSessionId,
        conversationsLoaded,
      )
    : permissionLevel;
  const rotatedShellLivenessRow = shellRotated
    ? (rotatedShellConv ?? livenessRowFromSession(rotatedShellSession))
    : null;
  const rotatedShellLiveness = useSessionLiveness(
    shellRotated ? shellSessionId : undefined,
    rotatedShellLivenessRow,
    {
      turnActive: chatStatus === "streaming",
      launchedAt: runnerLaunchedAt,
    },
  );
  const shellLiveness = shellRotated ? rotatedShellLiveness : liveness;
  const rotatedHealthSessions = useMemo(
    () => (shellRotated && shellSessionId ? [{ id: shellSessionId }] : NO_RUNNER_HEALTH_SESSIONS),
    [shellRotated, shellSessionId],
  );
  useRunnerHealthRegistration(rotatedHealthSessions);
  // Labels can come from the sidebar row (``activeConv``) for top-level
  // sessions OR the per-session snapshot (``activeSession``) for ALL
  // sessions including children. The sidebar list omits child (sub-agent)
  // rows, so for a user-added agent ``activeConv`` is null and only the
  // snapshot carries ``omnigent.ui``/``omnigent.wrapper`` — without
  // this merge an added claude-native agent loses its terminal-first
  // toggle. Snapshot wins on conflict; spreading undefined is a no-op.
  const sessionLabels = useMemo(
    () => ({ ...activeConv?.labels, ...activeSession?.labels }),
    [activeConv?.labels, activeSession?.labels],
  );
  const shellLabels = useMemo(() => {
    if (!shellRotated || (rotatedShellConv === null && rotatedShellSession === null)) {
      return sessionLabels;
    }
    return { ...rotatedShellConv?.labels, ...rotatedShellSession?.labels };
  }, [shellRotated, rotatedShellConv, rotatedShellSession, sessionLabels]);
  const terminalFirst = shellLabels["omnigent.ui"] === "terminal";
  const {
    terminals,
    agentTerminal,
    openTerminals,
    environmentQuery,
    showFilesPanel,
    changedCount,
    changedFiles,
    isChangedPath,
  } = useWorkspaceResources({
    sessionId: serverConversationId,
    terminalSessionId: shellSessionId,
    permissionLevel: activeSession?.permissionLevel ?? activeConv?.permission_level ?? null,
    shareWorkspaceFiles: activeSession?.shareWorkspaceFiles,
    terminalFirst,
    terminalPending,
  });
  const isClaudeNative = shellLabels["omnigent.wrapper"] === "claude-code-native-ui";
  // Native-CLI wrapper of either family. Keys harness behavior gates
  // (composer slash commands, `/model`); terminal-first SDK sessions
  // (embedded Omnigent REPL terminal) have NO wrapper label and must
  // keep regular chat behavior. See TerminalFirstContext.tsx.
  const isNativeWrapper = isNativeWrapperLabel(shellLabels["omnigent.wrapper"]);
  // A sub-agent runs in its parent's working directory but records no
  // host/workspace of its own (the parent owns the tmux pane), which would drop
  // the fork dialog into its no-directory mode. The parent's sidebar row backs
  // the child's missing values so promoting a child offers the same host +
  // directory choices as forking any other session.
  const parentConv = useLoadedConversation(activeSession?.parentSessionId) ?? null;
  const forkHostConv = useLoadedConversation(forkHostSessionId) ?? null;
  // Child header identity: the session's own title / sub-agent name plus the
  // server-computed effective placement, normalized to the rail's child shape
  // so the badge, label and chip share one rule with the rail.
  const childBreadcrumbSession = useMemo<ChildSessionLike | null>(() => {
    if (!header.isChildSession || !header.activeSession) return null;
    return {
      id: header.activeSession.id,
      title: header.activeSession.title,
      sub_agent_name: header.activeSession.subAgentName,
      agent_name: header.activeSession.agentName,
      agent_id: header.activeSession.agentId,
      agent_template_id: header.activeSession.agentTemplateId,
      harness: header.activeSession.harness,
      host_id: header.activeSession.effectiveHostId ?? null,
      labels: header.activeSession.labels,
    };
  }, [header.isChildSession, header.activeSession]);
  const childBreadcrumbCwd = header.isChildSession
    ? (header.activeSession?.effectiveCwd ?? null)
    : null;
  const projectKanban = useProjectKanbanEnabled();
  const projectHomeName =
    extensionId === undefined && projectKanban ? projectNameFromHomePath(location.pathname) : null;
  // Beside a docked tablet sidebar the header is empty on plain pages, so they skip its clearance.
  const headerClearanceHidden =
    sideBySideSidebar &&
    sidebarOpenPreference &&
    !conversationId &&
    projectHomeName === null &&
    !canvasMode;
  useToggleUnreadHotkey(activeConv);
  const { forkDisabledReason } = useSessionActionRestrictions(serverConversationId, activeConv);
  // Held-messages panel entry — gated on the server's feature flag; the panel
  // itself reads the open session, so no owner/permission check here beyond
  // having a session to show it for.
  const showPeerMessages =
    !!conversationId && isFeatureEnabled(serverInfo, "session_peer_messaging");
  // The live snapshot is authoritative; the sidebar row is only a fallback
  // (it is absent entirely for sub-agent children, which the list omits).
  const wrapperLabel =
    activeSession?.labels?.[WRAPPER_LABEL_KEY] ?? activeConv?.labels?.[WRAPPER_LABEL_KEY] ?? null;
  // Claude-native sub-agents have no terminal of their own — the parent
  // owns the tmux pane.
  const isClaudeNativeSubagent = wrapperLabel === "claude-code-native-ui-subagent";
  // Hide shells (the mobile Shells drawer entry) only for claude-native
  // sub-agents — they have no terminals of their own (the parent owns the
  // tmux pane). Native top-level sessions get shells like SDK ones; their
  // vendor pane is excluded from the inventory like the SDK REPL (see
  // ``inventoryTerminals``).
  const hideTerminalsTab = isClaudeNativeSubagent;
  const deleteTerminalMutation = useDeleteTerminal(shellSessionId ?? "");
  // While a close is in flight, grey the tabs being killed so the delay between
  // confirming and a tab disappearing (the DELETE round-trip + its
  // ``resource.deleted``) reads as "closing", not frozen. A bulk close kills
  // several shells at once, and the mutation's ``variables`` holds only the last.
  const [killingTerminalIds, setKillingTerminalIds] = useState<readonly string[]>([]);
  const deletingTerminalId = deleteTerminalMutation.isPending
    ? deleteTerminalMutation.variables
    : undefined;
  const closingTerminalKeys = useMemo(
    () =>
      [
        ...new Set([...killingTerminalIds, ...(deletingTerminalId ? [deletingTerminalId] : [])]),
      ].map((id) => `terminal:${id}`),
    [killingTerminalIds, deletingTerminalId],
  );
  // A user-initiated "+"→Shell create: snapshot the shell tabs present when it
  // starts so the effect below can focus the newly-created shell the instant
  // its tab lands in the list. That's decoupled from the create POST, which on
  // a waking (runner-asleep) session resolves well after the reconcile poll /
  // SSE has already surfaced the tab.
  const pendingShellCreateRef = useRef<Set<string> | null>(null);
  // The rail as it stood before a "+"→Shell create: the new shell's tab is
  // selected before its create returns, so a failed create puts this back.
  const railSelection = {
    conversationId,
    rightRailTab,
    openPanels,
    terminalKey: selectedTerminalKey,
    terminalDrawerKey: panelInitialKey,
    filePath: selectedFilePath,
    executionLogsKey,
    filesPanelOpen,
    filesDrawerFlatView,
    subagentsPanelOpen,
    shellsPanelOpen,
    githubPanelOpen,
    tasksPanelOpen,
    contentSearchPanelOpen,
    archivePanelOpen,
    sideChatsPanelOpen,
    rightPanelOpen,
    rightPanelMaximized,
    sidebarOpen: sidebarOpenPreference,
  };
  const railSelectionRef = useRef(railSelection);
  railSelectionRef.current = railSelection;
  const openFilesRef = useRef(openFiles);
  openFilesRef.current = openFiles;
  const selectedFilePathRef = useRef(selectedFilePath);
  selectedFilePathRef.current = selectedFilePath;
  const openTerminalsRef = useRef(openTerminals);
  openTerminalsRef.current = openTerminals;
  type MobileWorkspaceView =
    | "files"
    | "changes"
    | "content-search"
    | "github"
    | "subagents"
    | "shells"
    | "tasks"
    | "archive"
    | "sidechat";
  interface DesktopViewBeforeFile {
    tab: RightRailTab | null;
    terminalKey: string | null;
  }
  const viewBeforeFileRef = useRef<{
    conversationId: string | undefined;
    desktop: DesktopViewBeforeFile | null;
    mobile: MobileWorkspaceView | null;
  }>({ conversationId: undefined, desktop: null, mobile: null });
  const mobileFileStackRef = useRef<{
    conversationId: string | undefined;
    paths: string[];
  }>({ conversationId: undefined, paths: [] });
  // Mobile Back returns to Content search only for the conversation and file
  // its result committed; any other file navigation clears it.
  const contentSearchFileRef = useRef<string | null>(null);
  const getMobileWorkspaceView = useCallback((): MobileWorkspaceView | null => {
    const current = railSelectionRef.current;
    return current.filesPanelOpen
      ? current.filesDrawerFlatView
        ? "changes"
        : "files"
      : current.contentSearchPanelOpen
        ? "content-search"
        : current.githubPanelOpen
          ? "github"
          : current.subagentsPanelOpen
            ? "subagents"
            : current.shellsPanelOpen
              ? "shells"
              : current.tasksPanelOpen
                ? "tasks"
                : current.archivePanelOpen
                  ? "archive"
                  : current.sideChatsPanelOpen
                    ? "sidechat"
                    : null;
  }, []);
  const captureViewBeforeFile = useCallback(
    (mobileOriginOverride?: MobileWorkspaceView | null) => {
      // Use the synchronous ref so two opens in one React batch cannot overwrite
      // the return target captured by the first open.
      if (selectedFilePathRef.current !== null) return;
      const current = railSelectionRef.current;
      const mobile = isMobileViewport()
        ? mobileOriginOverride !== undefined
          ? mobileOriginOverride
          : getMobileWorkspaceView()
        : null;
      if (rightPanelOpenRef.current) {
        viewBeforeFileRef.current = {
          conversationId,
          desktop: { tab: current.rightRailTab, terminalKey: current.terminalKey },
          mobile,
        };
      } else {
        // Opened into a collapsed panel: no earlier view, so fall back to Files.
        viewBeforeFileRef.current = { conversationId, desktop: null, mobile };
        setRightRailTab("files");
      }
    },
    [conversationId, getMobileWorkspaceView],
  );
  const recordMobileFileOpen = useCallback(
    (path: string, wasViewingFile: boolean, mobileOriginOverride?: MobileWorkspaceView | null) => {
      captureViewBeforeFile(mobileOriginOverride);
      if (!isMobileViewport()) {
        viewBeforeFileRef.current = { ...viewBeforeFileRef.current, mobile: null };
        mobileFileStackRef.current = { conversationId, paths: [] };
        return;
      }
      const explicitOrigin = mobileOriginOverride !== undefined;
      if (explicitOrigin) {
        const prev = viewBeforeFileRef.current;
        viewBeforeFileRef.current = {
          conversationId,
          desktop: prev.conversationId === conversationId ? prev.desktop : null,
          mobile: mobileOriginOverride,
        };
      }
      const priorMobileStack =
        mobileFileStackRef.current.conversationId === conversationId
          ? mobileFileStackRef.current.paths
          : [];
      mobileFileStackRef.current = {
        conversationId,
        paths: pushMobileFileStack(priorMobileStack, path, !wasViewingFile || explicitOrigin),
      };
    },
    [captureViewBeforeFile, conversationId],
  );
  useEffect(() => {
    if (selectedFilePath === null) {
      viewBeforeFileRef.current = { conversationId, desktop: null, mobile: null };
      mobileFileStackRef.current = { conversationId, paths: [] };
      contentSearchFileRef.current = null;
    }
  }, [conversationId, selectedFilePath]);
  const railBeforeShellCreateRef = useRef<typeof railSelection | null>(null);
  const markShellCreateStarted = useCallback(() => {
    pendingShellCreateRef.current = new Set(openTerminals);
    railBeforeShellCreateRef.current = railSelectionRef.current;
  }, [openTerminals]);
  // The create POST failed — disarm the focus snapshot so a later
  // agent-spawned shell isn't mistaken for the one the user tried to open,
  // and restore the rail if the failed shell is still what it shows.
  const clearShellCreatePending = useCallback(
    (failed?: TerminalInfo) => {
      pendingShellCreateRef.current = null;
      const before = railBeforeShellCreateRef.current;
      railBeforeShellCreateRef.current = null;
      const now = railSelectionRef.current;
      if (!failed || !before || before.conversationId !== now.conversationId) return;
      const failedKey = terminalTabKey(failed);
      const restoreDrawer = now.terminalDrawerKey === failedKey;
      if (now.terminalKey !== failedKey && !restoreDrawer) return;
      setRightRailTab(before.rightRailTab);
      setOpenPanels(before.openPanels);
      setSelectedTerminalKey(before.terminalKey);
      if (restoreDrawer) rememberTerminalDrawer(before.terminalDrawerKey);
      setExecutionLogsKey(before.executionLogsKey);
      setFilesPanelOpen(before.filesPanelOpen);
      setSubagentsPanelOpen(before.subagentsPanelOpen);
      setShellsPanelOpen(before.shellsPanelOpen);
      if (before.filePath) setSelectedFilePath(before.filePath);
      if (before.filePath || (terminalFirst && restoreDrawer)) {
        setSearchParams(
          (prev) => {
            const params = new URLSearchParams(prev);
            if (before.filePath) {
              params.set("file", before.filePath);
              if (before.rightPanelMaximized) params.set("fullscreen", "1");
              else params.delete("fullscreen");
            }
            if (terminalFirst && restoreDrawer) {
              params.set("view", before.terminalDrawerKey === null ? "chat" : "terminal");
            }
            localFileUrlRef.current = params;
            return params;
          },
          { replace: true },
        );
      }
      setRightPanelOpenAnimated(before.rightPanelOpen);
      if (now.rightPanelMaximized !== before.rightPanelMaximized) {
        setRightPanelMaximized(before.rightPanelMaximized);
        setSidebarOpen(before.sidebarOpen);
      }
    },
    [
      rememberTerminalDrawer,
      setSearchParams,
      setRightPanelOpenAnimated,
      setSidebarOpen,
      terminalFirst,
    ],
  );
  // Whether the agent's spec declares shell access (a ``terminals:`` block).
  // The desktop rail's Shells TAB shows only once a shell exists (creation is
  // via the tab-strip "+" menu), but the MOBILE Shells drawer — which has no
  // "+" menu — must be reachable at zero shells so its "+ New shell" row is the
  // create entry point. So mobile gates on declared access too.
  const agentSupportsShells = (shellBoundAgent?.terminals ?? []).length > 0;
  // The "root" session for the Subagents tab. The rail renders the whole
  // spawn tree from the top-level session, so when the user is inside a
  // descendant we walk the parent chain to the top via ``useRootSessionId``
  // (cache-backed — usually zero network for trees the user navigated).
  //
  // Sticky resolution: while the session snapshot loads ``activeSession``
  // is null, and while the parent walk runs ``walkedRoot`` is null. A naive
  // fallback momentarily re-roots the rail at the clicked session (or its
  // immediate parent), collapsing the tree for one render, flipping
  // ``showSubagentsTab`` false, and yanking the user off Agents onto Files.
  // Instead, when the navigation target is a known member of the last
  // root's cached tree, we hold that root until the authoritative
  // resolution lands (a no-op transition once it does).
  const stickyRootRef = useRef<string | null>(null);
  const queryClient = useQueryClient();
  // Derive the root from `serverConversationId` (undefined for a temp id) so the
  // fallback below never yields `temp:*` — otherwise `useChildSessions` would
  // fetch `GET /v1/sessions/temp:*/child_sessions` during the create window.
  const walkedRoot = useRootSessionId(serverConversationId ?? null, activeSession?.parentSessionId);
  const { rootSessionId, rootSessionResolved } = useMemo(() => {
    if (!serverConversationId) return { rootSessionId: null, rootSessionResolved: false };
    // Snapshot resolved for a top-level session → it is its own root.
    if (activeSession && activeSession.parentSessionId == null) {
      return { rootSessionId: serverConversationId, rootSessionResolved: true };
    }
    // Snapshot resolved for a descendant + walk complete → authoritative.
    if (activeSession && walkedRoot) {
      return { rootSessionId: walkedRoot, rootSessionResolved: true };
    }
    // Snapshot or walk still loading → hold the last root while the target
    // is that root itself or a known member of its cached tree.
    const sticky = stickyRootRef.current;
    if (
      sticky !== null &&
      (sticky === serverConversationId ||
        cachedTreeContains(queryClient, sticky, serverConversationId, MAX_TREE_DEPTH))
    ) {
      return { rootSessionId: sticky, rootSessionResolved: true };
    }
    // No sticky context (e.g. a deep link straight into a sub-agent):
    // fall back one hop until the walk resolves the true root.
    return {
      rootSessionId: activeSession?.parentSessionId ?? serverConversationId,
      rootSessionResolved: false,
    };
  }, [serverConversationId, activeSession, walkedRoot, queryClient]);
  // One-shot fetch (no polling) for the Subagents tab's count badge.
  // SubagentsPanel mounts its own polling usage of the hook against
  // the same rootSessionId, so the cache is shared.
  const { children: childSessions } = useChildSessions(rootSessionId);
  // Remember the resolved root so a later click into one of its tree
  // members can hold it steady (see ``rootSessionId`` above).
  useEffect(() => {
    if (rootSessionResolved) stickyRootRef.current = rootSessionId;
  }, [rootSessionId, rootSessionResolved]);
  // The desktop rail sizes per content kind and content fit while WorkspacePanel reports its view.
  const [railContent, setRailContent] = useState<InlinePanelContent | null>(null);
  const handleRailContentChange = useCallback((next: InlinePanelContent) => {
    setRailContent((prev) => {
      if (
        prev &&
        prev.ownerId === next.ownerId &&
        prev.kind === next.kind &&
        prev.itemId === next.itemId &&
        prev.fitWidth === next.fitWidth &&
        prev.minimumWidth === next.minimumWidth &&
        prev.onRefit === next.onRefit &&
        prev.openItemIds.length === next.openItemIds.length &&
        prev.openItemIds.every((id, i) => id === next.openItemIds[i])
      ) {
        return prev;
      }
      return next;
    });
  }, []);
  const inlinePanelContent = useMemo<InlinePanelContent | null>(() => {
    if (mobileViewport || !railContent) return null;
    return railContent;
  }, [mobileViewport, railContent]);
  const inlinePanelMinWidth =
    mobileViewport && selectedFilePath !== null
      ? fileMinimumWidth
      : inlinePanelContent?.minimumWidth;
  const wideEpisode = Boolean(
    !canvasMode &&
    conversationId &&
    rightPanelOpen &&
    railContent?.kind &&
    panelKindFamily(railContent.kind) !== "normal",
  );
  const inlinePanelVisible = Boolean(
    !mobileViewport &&
    !inSettings &&
    !rightPanelMaximized &&
    conversationId &&
    rightPanelOpen &&
    (terminalFirst || !panelOpen) &&
    !executionLogsOpen &&
    !filesPanelOpen &&
    !archivePanelOpen &&
    railContent !== null,
  );
  const { collapseSidebarForWideContent: collapseForWideContent, inlinePanelChatReserveWidthPx } =
    useSyncExternalStore(
      subscribePanelSizePreferences,
      getPanelSizePreferencesSnapshot,
      getPanelSizePreferencesSnapshot,
    );
  const [wideSidebarOverride, setWideSidebarOverride] = useState<boolean | null>(null);
  const [previousWideEpisode, setPreviousWideEpisode] = useState(wideEpisode);
  if (wideEpisode !== previousWideEpisode) {
    setPreviousWideEpisode(wideEpisode);
    if (!wideEpisode) setWideSidebarOverride(null);
  }
  const sidebarOpen =
    wideEpisode && inlinePanelVisible
      ? (wideSidebarOverride ?? (sidebarOpenPreference && !collapseForWideContent))
      : sidebarOpenPreference;
  const setSidebarOpenFromControl = useCallback(
    (open: boolean) => {
      if (wideEpisode && inlinePanelVisible) {
        setWideSidebarOverride(open);
        if (open) setSidebarOpen(true);
      } else {
        setSidebarOpen(open);
      }
    },
    [wideEpisode, inlinePanelVisible, setSidebarOpen],
  );
  const [wideMotion, setWideMotion] = useState<"animate" | "instant">();
  const wideMotionReady = useRef(false);
  const wideLayoutCanAnimate = useCallback(
    () => wideMotionReady.current && !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
    [],
  );
  const previousWideLayout = useRef({
    wideEpisode,
    mobileViewport,
    rightPanelMaximized,
    collapseForWideContent,
    sidebarOpen,
  });
  const initialRailReady =
    !pendingConversation &&
    (!rightPanelOpen || railContent?.ownerId === conversationId) &&
    (!citationPath || wideEpisode);
  useEffect(() => {
    if (!initialRailReady || wideMotionReady.current) return;
    let secondFrame = 0;
    const firstFrame = requestAnimationFrame(() => {
      secondFrame = requestAnimationFrame(() => {
        wideMotionReady.current = true;
      });
    });
    return () => {
      cancelAnimationFrame(firstFrame);
      cancelAnimationFrame(secondFrame);
    };
  }, [initialRailReady]);
  useLayoutEffect(() => {
    const previous = previousWideLayout.current;
    previousWideLayout.current = {
      wideEpisode,
      mobileViewport,
      rightPanelMaximized,
      collapseForWideContent,
      sidebarOpen,
    };
    const wideLayoutChanged =
      previous.wideEpisode !== wideEpisode ||
      (wideEpisode &&
        (previous.collapseForWideContent !== collapseForWideContent ||
          previous.sidebarOpen !== sidebarOpen));
    if (
      !wideLayoutChanged ||
      mobileViewport ||
      previous.mobileViewport ||
      rightPanelMaximized ||
      previous.rightPanelMaximized
    ) {
      setWideMotion(undefined);
      return;
    }
    setWideMotion(wideLayoutCanAnimate() ? "animate" : "instant");
    const timer = window.setTimeout(() => setWideMotion(undefined), 160);
    return () => window.clearTimeout(timer);
  }, [
    wideEpisode,
    mobileViewport,
    rightPanelMaximized,
    collapseForWideContent,
    sidebarOpen,
    wideLayoutCanAnimate,
  ]);
  const warmRailSessionId =
    headerConversationId !== conversationId ? header.serverConversationId : undefined;
  const warmRailRoot = useRootSessionId(
    warmRailSessionId ?? null,
    warmRailSessionId ? header.activeSession?.parentSessionId : undefined,
  );
  const railWidthSessionId = warmRailSessionId
    ? (warmRailRoot ??
      (rootSessionId &&
      cachedTreeContains(queryClient, rootSessionId, warmRailSessionId, MAX_TREE_DEPTH)
        ? rootSessionId
        : (header.activeSession?.parentSessionId ?? warmRailSessionId)))
    : rootSessionId;
  const {
    panelWidth: inlinePanelWidth,
    windowNeed: inlinePanelWindowNeed,
    preferredContentWidth: preferredConversationWidth,
    handleProps: inlinePanelHandleProps,
    isDragging: inlinePanelResizing,
  } = useResizableInlinePanel(
    railWidthSessionId,
    inlinePanelContent,
    inlinePanelMinWidth,
    (sidebarOpen ? sidebarWidth : 0) + (canvasMode ? canvasReservedWidth : 0),
    rootSessionResolved && !warmRailSessionId,
    canvasMode ? CANVAS_CONVERSATION_MIN_WIDTH : undefined,
    canvasMode,
    conversationId ?? null,
    {
      wideResizeLockEnabled: inlinePanelVisible,
      smartWideEpisode: canvasMode || mobileViewport ? undefined : wideEpisode,
      subscribeFitTarget: subscribeRightSidebarFitTarget,
    },
  );
  // How many children are actively working — surfaced in the tab badge so
  // "something's happening" is visible without opening the panel.
  const subagentsWorking = childSessions.filter((c) => c.busy).length;
  // Total agents in the session tree, main agent included — the Agents
  // tab badge starts at 1 for a lone agent and the tab is ALWAYS shown
  // (the panel's "main" row links back to the root, so an empty tree is
  // a one-entry list, not a dead end).
  const agentCount = childSessions.length + 1;

  const hasNativeTasks = useChatStore((s) => s.todos.length > 0);
  const conversationSnapshotPending = useChatStore(
    (state) =>
      serverConversationId !== undefined &&
      (state.conversationId !== serverConversationId || state.loadingConversation),
  );
  // Per-tab availability for the right workspace rail — the single source
  // of truth shared by the tab-fallback effect below, the rail's mount
  // gate, and the header's collapse toggle, so they can never disagree.
  const railTabsAvailable = useMemo(
    () =>
      ({
        files: showFilesPanel,
        "content-search":
          showFilesPanel && isFeatureEnabled(serverInfo, "workspace_content_search"),
        // Changes tab shares the Files gate — same on-disk workspace, just the
        // changed-files scope.
        changes: showFilesPanel,
        // Pull Requests tab: shares the Files/workspace gate. Non-git workspaces and
        // other unavailable reasons are shown as empty states in the panel.
        github: showFilesPanel,
        // Existing native tasks remain available without workflow capabilities.
        tasks:
          hasNativeTasks ||
          (isFeatureEnabled(serverInfo, "workflows") &&
            serverInfo !== "loading" &&
            serverInfo.session_journal === true),
        // Browser soft tabs: available only when the shell hosts the embedded
        // WebContentsView. Plain web and older desktop builds hide the "+"
        // option entirely so they never surface a dead tab whose calls no-op.
        browser: supportsBrowser(),
        // Agents tab is unconditional: the panel always lists at least
        // the main agent (its "main" row), so there's never a dead end.
        subagents: true,
        // Archive Library is session-independent data, but lives in the rail
        // while the user works so references can be collected without leaving.
        archive: true,
        // Shells have no nav tab — they open as closable soft tabs in the
        // rail's tab strip (see WorkspacePanel's TerminalTabsStrip / "+"
        // menu). Mobile keeps a shells drawer (see ``showShellsTab`` below).
      }) as const,
    [showFilesPanel, serverInfo, hasNativeTasks],
  );
  // Whether the rail has anything at all to show. When false the workspace
  // card doesn't mount and the header hides its collapse toggle — a
  // no-filesystem agent with no terminals/sub-agents would otherwise
  // render an empty white card with no way to dismiss it.
  const hasRailContent = Object.values(railTabsAvailable).some(Boolean);
  const initialWorkspaceTab = readInitialWorkspaceTab();
  const fallbackWorkspaceTab =
    initialWorkspaceTab !== null && railTabsAvailable[initialWorkspaceTab]
      ? initialWorkspaceTab
      : (readPinnedWorkspaceTabs().find((tab) => railTabsAvailable[tab]) ?? null);
  // Mount the relay at the always-present shell level (not BrowserPane, which
  // only mounts while its tab is selected) so it's listening before the first
  // browser_navigate. No-op outside Electron / with no conversation.
  useBrowserAgentRelay(conversationId);

  // Clear a stale browser-view suppression left by a renderer reload/crash: the
  // main-process flag persists but this renderer's overlay count reset to 0, so
  // a dialog open across the reload would strand the pane hidden. Re-assert our
  // real state once on mount. No-op outside a browser-capable shell.
  useEffect(() => {
    resyncBrowserSuppression();
  }, []);

  // Keep each browser tab's address and title after the shell destroys its view.
  useEffect(() => startSavingBrowserPages(), []);

  // Design-mode submit routing. Lives here (with the hoisted relay) because the
  // in-page popup posts back via preload IPC delivered to the always-mounted
  // shell, not BrowserPane. On submit: build the `[Design Mode — …]` message,
  // attach the cropped screenshot, send via the NORMAL chat path (no backend
  // route), then signal the result back for green/red. Dismiss is a no-op.
  // Routes to the conversation's own bound agent (the picked element belongs to
  // the page it drives). The screenshot arrives on the earlier element-selected
  // event, so we stash the latest per conversation and pair it at submit time.
  const designShotRef = useRef<Map<string, string>>(new Map());
  const boundAgentId = boundAgent?.id ?? null;
  useEffect(() => {
    if (!supportsBrowser()) return;
    const w = window as unknown as {
      omnigentDesktop?: {
        onBrowserElementSelected?: (
          cb: (p: { conversationId?: string; screenshot?: string | null }) => void,
        ) => () => void;
        onBrowserElementPromptSubmit?: (
          cb: (p: {
            conversationId?: string;
            id?: number;
            element?: DesignModeElement;
            prompt?: string;
          }) => void,
        ) => () => void;
        onBrowserElementPromptDismiss?: (
          cb: (p: { conversationId?: string }) => void,
        ) => () => void;
        browserSignalDesignResult?: (
          conversationId: string,
          result: { id: number; ok: boolean; message?: string },
        ) => Promise<{ ok: boolean; error?: string }>;
      };
    };
    const desktop = w.omnigentDesktop;
    if (!desktop) return;

    const unsubSelected = desktop.onBrowserElementSelected?.((payload) => {
      const cid = payload.conversationId;
      if (!cid) return;
      if (typeof payload.screenshot === "string") {
        designShotRef.current.set(cid, payload.screenshot);
      } else {
        designShotRef.current.delete(cid);
      }
    });

    const unsubSubmit = desktop.onBrowserElementPromptSubmit?.((payload) => {
      const cid = payload.conversationId;
      const submitId = typeof payload.id === "number" ? payload.id : 0;
      const signal = (ok: boolean, message: string) => {
        if (cid) void desktop.browserSignalDesignResult?.(cid, { id: submitId, ok, message });
      };
      if (!cid || !payload.element || !payload.prompt) {
        signal(false, "Missing element or prompt.");
        return;
      }
      if (!boundAgentId) {
        signal(false, "No agent bound to this session yet.");
        return;
      }
      try {
        const text = buildDesignModePrompt(payload.element, payload.prompt);
        const shot = designShotRef.current.get(cid);
        const file = dataUrlToFile(shot, `design-element-${submitId}.png`);
        const chat = useChatStore.getState();
        // `cid` is the browser view ID; user-opened tabs encode their owning session.
        const ownerId = browserViewOwnerId(cid);
        if (ownerId !== chat.conversationId) {
          designShotRef.current.delete(cid);
          signal(false, "Return to this session before sending.");
          return;
        }
        const files = file ? [file] : undefined;
        if (
          shouldQueueSend(
            ownerId,
            chat.status,
            chat.sessionStatus,
            chat.queuedMessages,
            readAlwaysSteer(),
            false,
            holdsInitialDraft(chat),
          )
        ) {
          chat.enqueueMessage(text, files);
          signal(true, "Queued for agent.");
        } else {
          void chat
            .send(text, boundAgentId, files)
            .then(() => signal(true, "Sent to agent."))
            .catch((err: unknown) => signal(false, `Send failed: ${String(err)}`));
        }
        // Clear the stashed screenshot so a later submit without a fresh pick
        // doesn't reuse a stale crop.
        designShotRef.current.delete(cid);
      } catch (err) {
        signal(false, `Error: ${String(err)}`);
      }
    });

    // Dismiss is a no-op on the React side — the in-page popup tears its own
    // UI down; we just don't want an unhandled subscription.
    const unsubDismiss = desktop.onBrowserElementPromptDismiss?.(() => {});

    return () => {
      unsubSelected?.();
      unsubSubmit?.();
      unsubDismiss?.();
    };
  }, [boundAgentId]);

  // Persist the Chat/TUI toggle position per-conversation so leaving and
  // re-entering a native session restores the view the user chose instead of
  // reapplying the global default. Keep the explicit choice in the URL too so
  // a refresh or shared link restores either surface.
  const setPanelInitialKey = useCallback(
    (key: string | null) => {
      rememberTerminalDrawer(key);
      if (terminalFirst) {
        setSearchParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.set("view", key === null ? "chat" : "terminal");
            return next;
          },
          { replace: true },
        );
      }
    },
    [rememberTerminalDrawer, setSearchParams, terminalFirst],
  );

  const sideChatToOpen = useChatStore((s) => s.sideChatToOpen);

  // Restore saved and URL workspace state during render (on mount and on every
  // switch) so the session's first frame is correct.
  const [restoredWorkspace, setRestoredWorkspace] = useState<{
    conversationId: string | undefined;
    canvasMode: boolean;
    exitedMaximized: boolean;
    desktopBeforeFile?: DesktopViewBeforeFile | null;
  } | null>(null);
  // The root as of the previous render, so restoration can tell whether the
  // switch stays inside the visible Agents tree.
  const [previousRootSessionId, setPreviousRootSessionId] = useState<string | null>(null);
  if (
    restoredWorkspace === null ||
    restoredWorkspace.conversationId !== conversationId ||
    restoredWorkspace.canvasMode !== canvasMode
  ) {
    // Keep a dialog already opened for the incoming session.
    const sharingIncomingSession =
      restoredWorkspace?.conversationId !== conversationId &&
      sharedConversationId === conversationId;
    if (!sharingIncomingSession) {
      setShareOpen(false);
      setSharedConversationId(conversationId ?? null);
    }
    setSharedFilePath(undefined);
    setExecutionLogsKey(null);
    setFilesPanelOpen(false);
    setArchivePanelOpen(false);
    setSubagentsPanelOpen(false);
    setShellsPanelOpen(false);
    setGithubPanelOpen(false);
    setTasksPanelOpen(false);
    setContentSearchPanelOpen(false);
    setSideChatsPanelOpen(false);
    setFilesPanelShowHidden(true);
    setFileNavigation(undefined);
    if (!conversationId) {
      setRestoredWorkspace({ conversationId, canvasMode, exitedMaximized: false });
      setRightRailTab(null);
      setRestoredFixedPage(undefined);
      setOpenPanels([]);
      setSelectedFilePath(null);
      setOpenFiles([]);
      setSelectedTerminalKey(null);
      setPanelInitialKeyState(null);
    } else {
      const persisted = readSessionWorkspaceState(conversationId);
      const showAgents = searchParams.get("panel") === "agents";
      const showSideChat = sideChatToOpen?.parentId === conversationId;

      const storageKey = `omnigent.web.panel-key:${conversationId}`;
      const stored = sessionStorage.getItem(storageKey);
      const requestedView = terminalFirst ? searchParams.get("view") : null;
      const terminalKey =
        agentTerminal === null ? PANEL_NO_TERMINAL_KEY : terminalTabKey(agentTerminal);
      const defaultToTerminal = terminalFirst && readTranscriptViewDefault() === "terminal";
      setPanelInitialKeyState(
        showAgents || showSideChat || requestedView === "chat"
          ? null
          : requestedView === "terminal"
            ? resolveTerminalViewKey(stored, terminalKey)
            : stored === CHAT_VIEW_STORAGE_VALUE
              ? null
              : (stored ?? (defaultToTerminal ? terminalKey : null)),
      );

      // A remembered per-session tab wins; otherwise use the Appearance default.
      // Navigating within the visible Agents tree is one continuous rail action,
      // so keep that tab while moving between its root and descendants.
      const keepAgentsAcrossTreeNavigation =
        rightRailTab === "subagents" &&
        rootSessionId !== null &&
        previousRootSessionId === rootSessionId;
      let nextTab: RightRailTab | null =
        persisted.rightRailTab ??
        (keepAgentsAcrossTreeNavigation ? "subagents" : inheritedOrDefaultRightRailTab());
      // Browser is a dynamic soft-tab mode, not a permanent nav destination.
      // A stale pre-soft-tab selection (or a closed last tab) restores to the
      // configured static default instead of showing an unselected rail.
      const persistedBrowsers = persisted.openBrowsers ?? [];
      if (
        nextTab === "browser" &&
        (persisted.selectedBrowserId === null ||
          persisted.selectedBrowserId === undefined ||
          !persistedBrowsers.includes(persisted.selectedBrowserId))
      ) {
        nextTab = readInitialWorkspaceTab();
      }

      // Restore the open file tabs from the per-session store, then merge the
      // URL ?file= param: a deep-link selects (and, if absent, opens) that file
      // without discarding the other remembered tabs.
      const fileParam = searchParams.get("file");
      const urlFile = fileParam === null || fileParam === "" ? null : fileParam;
      const persistedFiles = persisted.openFiles ?? [];
      const nextOpenFiles =
        urlFile && !persistedFiles.includes(urlFile)
          ? [...persistedFiles, urlFile]
          : persistedFiles;
      const nextSelected =
        showAgents || showSideChat ? null : (urlFile ?? persisted.selectedFilePath ?? null);
      setOpenFiles(nextOpenFiles);
      setSelectedFilePath(nextSelected);
      // The tab strip derives from the live terminal list, so there's nothing to
      // restore for the tabs themselves — only which shell was focused. The prune
      // effect clears that selection if its terminal no longer exists once this
      // session's list loads. A restored shell selection must not coexist with a
      // file selection (one content slot).
      setSelectedTerminalKey(nextSelected ? null : (persisted.selectedTerminalKey ?? null));
      // A maximized rail is transient too — the incoming session starts docked.
      // The effect below restores the sidebar collapsed on entry.
      setRightPanelMaximized(false);
      const restoredDesktopBeforeFile: DesktopViewBeforeFile | null =
        urlFile &&
        !showAgents &&
        !showSideChat &&
        persisted.open === true &&
        !persisted.selectedFilePath
          ? {
              tab: nextTab,
              terminalKey: persisted.selectedTerminalKey ?? null,
            }
          : null;
      setRestoredWorkspace({
        conversationId,
        canvasMode,
        exitedMaximized: rightPanelMaximized,
        desktopBeforeFile: restoredDesktopBeforeFile,
      });
      // A selected file must be visible in the rail. The Files and Changes tabs
      // both surface the inline viewer; the Agents/Browser tabs don't, so
      // pull the rail to Files unless it's already on a files scope.
      if (nextSelected && nextTab !== "files" && nextTab !== "changes") {
        nextTab = "files";
      }
      if (showAgents) {
        nextTab = "subagents";
        setSelectedTerminalKey(null);
        setSubagentsPanelOpen(classicDrawers());
      }
      if (showSideChat) {
        nextTab = "sidechat";
        setSelectedTerminalKey(null);
        setSideChatsPanelOpen(isMobileViewport());
      }
      setRightRailTab(nextTab);
      const collapsingPending =
        Boolean(conversationId) &&
        pendingRailCollapseRef.current?.conversationId === conversationId &&
        pendingRailCollapseRef.current.search === searchParams.toString();
      const restoredPanels = persisted.openPanels ?? [];
      const fixedPage =
        showAgents || showSideChat || collapsingPending ? undefined : persisted.restoredFixedPage;
      const nextRailOpen = collapsingPending
        ? false
        : showSideChat || restoredRailOpen(conversationId, canvasMode, searchParams);
      setRestoredFixedPage(fixedPage);
      // A collapsed rail's remembered selection doesn't add a tab to its strip.
      setOpenPanels(
        nextRailOpen &&
          isDefaultWorkspaceTab(nextTab) &&
          nextTab !== fixedPage &&
          !readPinnedWorkspaceTabs().includes(nextTab) &&
          !nextSelected &&
          !restoredPanels.includes(nextTab)
          ? [...restoredPanels, nextTab]
          : restoredPanels,
      );
      // ?file= / ?comment= deep links reveal the rail even if this session left
      // it closed, so the linked target isn't rendered into a collapsed panel.
      setRightPanelOpen(nextRailOpen);
    }
  }
  if (previousRootSessionId !== rootSessionId) setPreviousRootSessionId(rootSessionId);

  // The parts of a session switch that can't run during render: ref writes and
  // the sidebar, which belongs to another hook. A still-armed shell-create ref
  // would otherwise auto-focus an unrelated shell in the new session.
  useEffect(() => {
    pendingShellCreateRef.current = null;
    autoFocusTerminalRef.current = null;
    stateConvRef.current = conversationId ?? null;
    viewBeforeFileRef.current = {
      conversationId,
      desktop: restoredWorkspace?.desktopBeforeFile ?? null,
      mobile: null,
    };
    mobileFileStackRef.current = { conversationId, paths: [] };
    contentSearchFileRef.current = null;
    cancelRightPanelVisibilityMotion();
    if (restoredWorkspace?.exitedMaximized) restoreSidebarAfterMaximize();
  }, [restoredWorkspace]); // eslint-disable-line react-hooks/exhaustive-deps

  const fileNavigationGuardsRef = useRef(new Set<FileNavigationGuard>());
  const registerNavigationGuard = useCallback((guard: FileNavigationGuard) => {
    fileNavigationGuardsRef.current.add(guard);
    return () => {
      fileNavigationGuardsRef.current.delete(guard);
    };
  }, []);
  const guardFileNavigation = useCallback(
    (path: string | null, options: OpenFileOptions | undefined, commit: () => void) => {
      const guards = [...fileNavigationGuardsRef.current];
      const navigate = (index: number) => {
        const guard = guards[index];
        if (guard) guard(path, options, () => navigate(index + 1));
        else commit();
      };
      navigate(0);
    },
    [],
  );
  const urlFilePath = searchParams.get("file") || null;
  const urlFileFullscreen = searchParams.get("fullscreen") === "1";
  const fullscreenRestoreRef = useRef<typeof restoredWorkspace>(null);
  const visibleFileUrlRef = useRef(searchParams);
  const fileLinkLocationRef = useRef(location);
  fileLinkLocationRef.current = location;
  const guardedFileLinkRef = useRef<{
    locationKey: string;
    restoredParams: URLSearchParams | null;
  } | null>(null);
  useEffect(
    () => () => {
      guardedFileLinkRef.current = null;
    },
    [],
  );
  if (urlFilePath === selectedFilePath && urlFileFullscreen === rightPanelMaximized) {
    visibleFileUrlRef.current = searchParams;
  }
  // Honor incoming links even when the current session is already open.
  useEffect(() => {
    // The tabs sidebar opens a linked file in its tab instead (see below).
    if (tabsModeRef.current) return;
    if (
      conversationId &&
      pendingRailCollapseRef.current?.conversationId === conversationId &&
      pendingRailCollapseRef.current.search === searchParams.toString()
    ) {
      return;
    }
    const sessionJustRestored = fullscreenRestoreRef.current !== restoredWorkspace;
    fullscreenRestoreRef.current = restoredWorkspace;
    const localFileUrl = localFileUrlRef.current;
    localFileUrlRef.current = null;
    // Local actions already established the rail selection and visibility motion.
    if (
      !sessionJustRestored &&
      localFileUrl &&
      (localFileUrl.get("file") || null) === urlFilePath &&
      (localFileUrl.get("fullscreen") === "1") === urlFileFullscreen
    ) {
      if (guardedFileLinkRef.current?.restoredParams === localFileUrl) {
        guardedFileLinkRef.current.locationKey = location.key;
      } else {
        guardedFileLinkRef.current = null;
      }
      return;
    }
    guardedFileLinkRef.current = null;
    const applyIncomingLink = () => {
      if (conversationId && urlFilePath) {
        const wasViewingFile = selectedFilePathRef.current !== null;
        contentSearchFileRef.current = null;
        recordMobileFileOpen(urlFilePath, wasViewingFile, null);
        const nextFiles = openFilesRef.current.includes(urlFilePath)
          ? openFilesRef.current
          : [...openFilesRef.current, urlFilePath];
        openFilesRef.current = nextFiles;
        selectedFilePathRef.current = urlFilePath;
        setSelectedFilePath(urlFilePath);
        setSelectedTerminalKey(null);
        setOpenFiles(nextFiles);
        setRightPanelOpenImmediately(true);
        setFilesPanelOpen(false);
        setSubagentsPanelOpen(false);
        setShellsPanelOpen(false);
        setGithubPanelOpen(false);
        setTasksPanelOpen(false);
        setArchivePanelOpen(false);
        setSideChatsPanelOpen(false);
        setContentSearchPanelOpen(false);
        setExecutionLogsKey(null);
        if (!terminalFirst) setPanelInitialKeyState(null);
      }
      const maximized = !!conversationId && !!urlFilePath && urlFileFullscreen;
      const currentLayout = railSelectionRef.current;
      if (maximized && !currentLayout.rightPanelMaximized) {
        if (!sessionJustRestored || !restoredWorkspace?.exitedMaximized) {
          sidebarOpenBeforeMaximizeRef.current = currentLayout.sidebarOpen;
        }
        maximizeKeptSidebarRef.current = false;
        setSidebarOpen(false);
      } else if (!maximized && currentLayout.rightPanelMaximized) {
        restoreSidebarAfterMaximize();
      }
      setRightPanelMaximized(maximized);
    };
    if (!sessionJustRestored && conversationId && urlFilePath && urlFilePath !== selectedFilePath) {
      const request = { locationKey: location.key, restoredParams: null as URLSearchParams | null };
      guardedFileLinkRef.current = request;
      let committed = false;
      guardFileNavigation(urlFilePath, undefined, () => {
        if (
          guardedFileLinkRef.current !== request ||
          fileLinkLocationRef.current.key !== request.locationKey
        )
          return;
        committed = true;
        guardedFileLinkRef.current = null;
        if (request.restoredParams) {
          localFileUrlRef.current = searchParams;
          setSearchParams(searchParams, { replace: true });
        }
        applyIncomingLink();
      });
      if (!committed) {
        const currentParams = new URLSearchParams(visibleFileUrlRef.current);
        if (selectedFilePath) currentParams.set("file", selectedFilePath);
        else currentParams.delete("file");
        if (selectedFilePath && rightPanelMaximized) currentParams.set("fullscreen", "1");
        else currentParams.delete("fullscreen");
        request.restoredParams = currentParams;
        localFileUrlRef.current = currentParams;
        setSearchParams(currentParams, { replace: true });
      }
    } else {
      applyIncomingLink();
    }
    // Sidebar and maximize state are captured only when the URL request changes.
  }, [conversationId, urlFilePath, urlFileFullscreen, restoredWorkspace]); // eslint-disable-line react-hooks/exhaustive-deps

  // Session metadata can arrive after the restore effect above. Once the
  // terminal-first label is known, apply URL state first, then the per-tab
  // choice, then the configured default.
  useEffect(() => {
    if (!conversationId || !terminalFirst) return;
    const requestedView = searchParams.get("view");
    const stored = sessionStorage.getItem(`omnigent.web.panel-key:${conversationId}`);
    const terminalKey =
      agentTerminal === null ? PANEL_NO_TERMINAL_KEY : terminalTabKey(agentTerminal);
    if (requestedView === "chat") {
      setPanelInitialKeyState(null);
    } else if (requestedView === "terminal") {
      setPanelInitialKeyState(resolveTerminalViewKey(stored, terminalKey));
    } else if (agentsPanelRequested || stored === CHAT_VIEW_STORAGE_VALUE) {
      setPanelInitialKeyState(null);
    } else if (stored !== null) {
      setPanelInitialKeyState(stored);
    } else if (readTranscriptViewDefault() === "terminal") {
      setPanelInitialKeyState(terminalKey);
    }
  }, [agentTerminal, agentsPanelRequested, conversationId, searchParams, terminalFirst]);

  // Validate the latest selection, including a tab queued by session restoration.
  useEffect(() => {
    setRightRailTab((tab) => {
      const fallbackTab =
        openPanels.filter((panel) => railTabsAvailable[panel]).at(-1) ?? fallbackWorkspaceTab;
      // "sidechat" is a dynamic mode (a side-chat tab is selected), not a
      // gated nav tab — always valid, and never a fallback target.
      if (tab === null) return fallbackTab;
      // A space tab is a dynamic mode too; the rail falls back itself when it goes away.
      if (tab === "sidechat" || tab === "space") return tab;
      if (tab === "content-search" && serverInfo === "loading") return tab;
      if (tab === "tasks" && (serverInfo === "loading" || conversationSnapshotPending)) return tab;
      if (railTabsAvailable[tab]) return tab;
      return fallbackTab;
    });
  }, [
    railTabsAvailable,
    rightRailTab,
    openPanels,
    fallbackWorkspaceTab,
    serverInfo,
    conversationSnapshotPending,
  ]);

  // Closing a file must not reveal an unpinned scope that was never opened.
  useEffect(() => {
    if (
      selectedFilePath === null &&
      selectedTerminalKey === null &&
      isDefaultWorkspaceTab(rightRailTab) &&
      restoredFixedPage !== rightRailTab &&
      !readPinnedWorkspaceTabs().includes(rightRailTab) &&
      !openPanels.includes(rightRailTab)
    )
      setRightRailTab(
        openPanels.filter((tab) => railTabsAvailable[tab]).at(-1) ?? fallbackWorkspaceTab,
      );
  }, [
    restoredFixedPage,
    rightRailTab,
    openPanels,
    selectedFilePath,
    selectedTerminalKey,
    fallbackWorkspaceTab,
    railTabsAvailable,
  ]);

  // Selecting the current agent removes the panel query without changing sessions.
  useEffect(() => {
    if (!conversationId || !agentsPanelRequested) {
      setSubagentsPanelOpen(false);
      return;
    }
    if (
      conversationId &&
      pendingRailCollapseRef.current?.conversationId === conversationId &&
      pendingRailCollapseRef.current.search === searchParams.toString()
    ) {
      return;
    }
    setPanelInitialKeyState(null);
    sessionStorage.setItem(`omnigent.web.panel-key:${conversationId}`, CHAT_VIEW_STORAGE_VALUE);
    setSelectedFilePath(null);
    setSelectedTerminalKey(null);
    setExecutionLogsKey(null);
    setFilesPanelOpen(false);
    setShellsPanelOpen(false);
    setGithubPanelOpen(false);
    setTasksPanelOpen(false);
    setContentSearchPanelOpen(false);
    selectRightRailTab("subagents");
    if (tabsModeRef.current) revealTabsSidebar();
    else setRightPanelOpenImmediately(true);
    setSubagentsPanelOpen(classicDrawers());
  }, [conversationId, agentsPanelRequested, setRightPanelOpenImmediately, selectRightRailTab]); // eslint-disable-line react-hooks/exhaustive-deps

  // Persist the per-session rail tab + open file tabs whenever they change, to
  // the session the state belongs to (stateConvRef, set after each restore).
  useEffect(() => {
    const id = stateConvRef.current;
    if (!id) return;
    writeSessionWorkspaceState(id, {
      rightRailTab,
      restoredFixedPage,
      openPanels,
      openFiles,
      selectedFilePath,
      selectedTerminalKey,
    });
  }, [
    rightRailTab,
    restoredFixedPage,
    openPanels,
    openFiles,
    selectedFilePath,
    selectedTerminalKey,
  ]);

  const handleFilesSortChange = useCallback((s: ChangedSort) => {
    setFilesPanelSort(s);
    writeFilesPanelPreferences({ ...readFilesPanelPreferences(), sort: s });
  }, []);

  const commitFileNavigation = useCallback(
    (
      path: string,
      options?: OpenFileOptions,
      mobileOriginOverride?: MobileWorkspaceView | null,
    ) => {
      if (tabsModeRef.current) {
        const tabsSession = tabsSessionRef.current;
        if (tabsSession === null) return;
        // The file shows in its tab, or in the Changes review on screen when that shows it;
        // the URL and the classic selection stay untouched.
        void routeToWorkspaceTabs((tabs) =>
          tabs.openWorkspaceFileLink(tabsSession, path, options, "user"),
        );
        setExecutionLogsKey(null);
        revealTabsSidebar();
        writeSessionWorkspaceState(tabsSession, { open: true });
        return;
      }
      const position = citedFilePosition(options);
      const wasViewingFile = selectedFilePathRef.current !== null;
      recordMobileFileOpen(path, wasViewingFile, mobileOriginOverride);
      const nextFiles = openFilesRef.current.includes(path)
        ? openFilesRef.current
        : [...openFilesRef.current, path];
      openFilesRef.current = nextFiles;
      selectedFilePathRef.current = path;
      setSelectedFilePath(path);
      setFileNavigation({ conversationId, path, position });
      // A file and a shell tab can't both own the rail's content slot —
      // opening a file deselects any active shell tab (its tab stays in the
      // strip).
      setSelectedTerminalKey(null);
      // Add the path to the open tabs if it isn't already open; activating an
      // already-open tab just re-selects it (no duplicate).
      setOpenFiles(nextFiles);
      // Close the terminal drawer so the file viewer is unobscured —
      // but only in non-terminal-first sessions, where opening a file
      // and viewing the terminal compete for the same rail slot. In
      // terminal-first sessions the terminal renders inline in main
      // (no drawer) and the rail stays visible alongside it, so we
      // must NOT reset `panelInitialKey` here — that would silently
      // flip the connection-pill view back to Chat (#bug from PR
      // review: clicking a file collapsed Terminal view).
      if (!terminalFirst) {
        setPanelInitialKey(null);
      }
      setExecutionLogsKey(null); // close execution-logs panel
      setFilesPanelOpen(false); // close files drawer so the viewer is unobscured
      setSubagentsPanelOpen(false); // close mobile agents drawer
      setShellsPanelOpen(false); // close mobile shells drawer
      setGithubPanelOpen(false); // close mobile github drawer
      setArchivePanelOpen(false); // close mobile archive drawer
      // A side chat's reply can link into the workspace: close its full-screen
      // drawer so the file viewer the tap just opened is what the user sees.
      setSideChatsPanelOpen(false); // close mobile side-chats drawer
      setContentSearchPanelOpen(false); // close mobile content-search drawer
      setTasksPanelOpen(false); // close mobile tasks drawer
      // Reveal the rail so the viewer is actually visible — a session the user
      // collapsed (or one that started collapsed via the Appearance default)
      // would otherwise route the file into an invisible panel. Persist
      // open=true so the rail stays in sync with the open file on the next
      // visit (mirroring the header toggle's persistence).
      setRightPanelOpenAnimated(true);
      if (conversationId) writeSessionWorkspaceState(conversationId, { open: true });
      // Set URL in the callback (not a useEffect) to avoid racing with
      // FileViewer's diff-sync effect which can clobber it on mount.
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.set("file", path);
          if (rightPanelMaximized) next.set("fullscreen", "1");
          else next.delete("fullscreen");
          next.delete("comment"); // stale comment belongs to the previous file
          // The agent's open_in_panel asks for the rendered preview; the intent
          // rides the open path to the viewer. A plain open clears it so the
          // sticky source/preview preference applies as usual.
          if (options?.preview) next.set("preview", "1");
          else next.delete("preview");
          // A citation's cited line rides along so the viewer can land on it;
          // a plain open clears any previous citation's line.
          if (position?.line != null) next.set("line", String(position.line));
          else next.delete("line");
          if (position?.column != null) next.set("column", String(position.column));
          else next.delete("column");
          if (position?.endLine != null) next.set("endLine", String(position.endLine));
          else next.delete("endLine");
          localFileUrlRef.current = next;
          return next;
        },
        { replace: true },
      );
    },
    [
      revealTabsSidebar,
      recordMobileFileOpen,
      setPanelInitialKey,
      terminalFirst,
      setSearchParams,
      conversationId,
      setRightPanelOpenAnimated,
      rightPanelMaximized,
    ],
  );

  const openFileViewer = useCallback(
    (path: string, options?: OpenFileOptions) =>
      guardFileNavigation(path, options, () => {
        contentSearchFileRef.current = null;
        commitFileNavigation(path, options);
      }),
    [guardFileNavigation, commitFileNavigation],
  );
  const openUiFileViewer = useCallback(
    (path: string, options?: OpenFileOptions) =>
      guardFileNavigation(path, options, () => {
        contentSearchFileRef.current = null;
        commitFileNavigation(path, options, null);
      }),
    [guardFileNavigation, commitFileNavigation],
  );
  const openContentSearchResult = useCallback(
    (path: string, options?: OpenFileOptions) =>
      guardFileNavigation(path, options, () => {
        commitFileNavigation(path, options, "content-search");
        contentSearchFileRef.current = isMobileViewport() ? `${conversationId}\n${path}` : null;
      }),
    [guardFileNavigation, commitFileNavigation, conversationId],
  );

  useArtifactOpenRequest(
    serverConversationId,
    showFilesPanel &&
      !(gridId !== undefined && isFeatureEnabled(serverInfo, "grid_sessions_display_ui")),
    openFileViewer,
  );
  useUiOpenFile(serverConversationId, showFilesPanel, openUiFileViewer);

  // Strip the file-viewer URL params (file/diff/comment). Memoized on
  // ``setSearchParams`` so it always closes over react-router's *current*
  // ``navigate`` — which is bound to the live ``locationPathname`` — rather
  // than a stale one captured at first mount (see ``showScopeView`` below).
  const clearFileViewerUrl = useCallback(
    (clearAgents = false) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.delete("file");
          next.delete("diff");
          next.delete("comment");
          next.delete("line");
          next.delete("column");
          next.delete("endLine");
          next.delete("fullscreen");
          if (clearAgents && next.get("panel") === "agents") next.delete("panel");
          localFileUrlRef.current = next;
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );
  // In the tabs sidebar, a ?file= link opens the file's tab at its cited line, its diff in
  // Changes, or its comment's thread, and the request leaves the URL once it's handed over.
  // It opens as it arrived: before the sidebar choice is known, the classic one can rewrite it.
  const arrivedFileLink = useArrivedFileLink();
  useEffect(() => {
    const tabsSession = tabsSessionRef.current;
    if (tabsSession === null || !citationPath) return;
    const link = arrivedFileLink.peek(citationPath) ?? searchParams;
    const options = fileLinkOpenOptions(link);
    void routeToWorkspaceTabs((tabs) =>
      tabs.openWorkspaceFileLink(tabsSession, citationPath, options, "link"),
    );
    if (isMobileViewport()) setTabsDrawerOpen(true);
    else {
      setRightPanelOpenImmediately(true);
      // ?fullscreen=1 fills the window with the sidebar, as its Full screen button does. Arriving
      // from another session's full screen, the left sidebar it closed is the one to restore.
      if (link.get("fullscreen") === "1" && !rightPanelMaximized) {
        const leftFullScreen =
          tabsLinkRestoreRef.current !== restoredWorkspace && !!restoredWorkspace?.exitedMaximized;
        if (!leftFullScreen) sidebarOpenBeforeMaximizeRef.current = sidebarOpenPreference;
        setSidebarOpen(false);
        setRightPanelMaximized(true);
      }
    }
    clearFileViewerUrl();
  }, [tabsSidebar, conversationId, citationPath, urlNavigation, clearFileViewerUrl]); // eslint-disable-line react-hooks/exhaustive-deps
  // Strip the incoming link only after the router owns that session.
  useEffect(() => {
    const pending = pendingRailCollapseRef.current;
    if (pending?.conversationId !== headerConversationId) {
      pendingRailCollapseRef.current = null;
      return;
    }
    if (!conversationId || pending?.conversationId !== conversationId) return;
    pendingRailCollapseRef.current = null;
    if (pending.search !== searchParams.toString()) return;
    clearFileViewerUrl(true);
    setRightPanelOpenImmediately(false);
  }, [
    conversationId,
    headerConversationId,
    searchParams,
    clearFileViewerUrl,
    setRightPanelOpenImmediately,
  ]);
  // The session restore the link effect above saw, so it knows the commit that restored one.
  const tabsLinkRestoreRef = useRef(restoredWorkspace);
  useEffect(() => {
    tabsLinkRestoreRef.current = restoredWorkspace;
  });
  const restoreSelectedFileUrl = useCallback(
    (fullscreen: boolean = rightPanelMaximized) => {
      // The tabs sidebar keeps its own files; the classic selection would open as a tab.
      if (!selectedFilePath || tabsModeRef.current) return;
      setSearchParams(
        (prev) => {
          const params = new URLSearchParams(prev);
          params.set("file", selectedFilePath);
          if (fullscreen) params.set("fullscreen", "1");
          else params.delete("fullscreen");
          localFileUrlRef.current = params;
          return params;
        },
        { replace: true },
      );
    },
    [selectedFilePath, rightPanelMaximized, setSearchParams],
  );

  // Toggle the right (Workspace) sidebar — shared by the header's collapse
  // button and the ⌘⌥]/Ctrl+Alt+] hotkey so they can't drift. Beyond flipping the
  // open-state it persists the choice and keeps the deep-link URL in sync:
  // re-add ?file= on reopen (the FileViewer diff-sync race makes an effect
  // unsafe here), and strip file/diff/comment on collapse so the URL never
  // advertises a panel that isn't shown.
  const toggleRightPanel = useCallback(() => {
    if (tabsModeRef.current && isMobileViewport()) {
      setTabsDrawerOpen((open) => !open);
      return;
    }
    const next = !rightPanelOpen;
    if (headerConversationId) {
      writeSessionWorkspaceState(headerConversationId, { open: next });
      // Remember the choice app-wide as well, so a collapsed rail stays
      // collapsed in the next chat the user opens (and on reload) until they
      // reopen it. Sessions with their own saved open-state still win over
      // this. Guarded on a conversation like the per-session write: off a
      // session route the rail can't render, so the hotkey's flip is inert and
      // must not rewrite the remembered state.
      writeDefaultWorkspacePanelOpen(next);
    }
    if (headerConversationId !== conversationId) {
      const params = new URLSearchParams(window.location.search);
      pendingRailCollapseRef.current =
        !next && headerConversationId && hasWorkspaceUrlSignal(params)
          ? { conversationId: headerConversationId, search: params.toString() }
          : null;
    } else {
      if (next) {
        // Reopening lands back on the remembered file, so keep its URL shareable.
        // URL-only diff/comment state intentionally stays cleared.
        restoreSelectedFileUrl();
      } else {
        // Collapsing the rail hides the workspace, so strip the deep-
        // link params that point into it; otherwise the URL advertises
        // a workspace view a reload would re-open.
        clearFileViewerUrl();
      }
    }
    setRightPanelOpenAnimated(next);
  }, [
    rightPanelOpen,
    conversationId,
    headerConversationId,
    clearFileViewerUrl,
    restoreSelectedFileUrl,
    setRightPanelOpenAnimated,
  ]);
  const focusWorkspaceTabs = useCallback(() => {
    const tabList = workspaceTabListRef.current;
    const selectedTab = tabList?.querySelector<HTMLElement>(
      '[role="tab"][aria-selected="true"], [role="button"][aria-current="true"]',
    );
    const visibleSelectedTab = (selectedTab?.checkVisibility?.() ?? true) ? selectedTab : null;
    // The rail is still sliding in from past the window edge; scrolling to it would shift the page.
    (visibleSelectedTab ?? tabList)?.focus({ preventScroll: true });
  }, []);
  const revealRightPanel = useCallback(() => {
    if (!headerConversationId) return;
    pendingRailCollapseRef.current = null;
    if (tabsModeRef.current && isMobileViewport()) {
      setTabsDrawerOpen(true);
      return;
    }
    if (!terminalFirst) setPanelInitialKey(null);
    setExecutionLogsKey(null);
    setFilesPanelOpen(false);
    if (rightPanelOpen) return;
    writeSessionWorkspaceState(headerConversationId, { open: true });
    writeDefaultWorkspacePanelOpen(true);
    setRightPanelOpenAnimated(true);
  }, [
    headerConversationId,
    rightPanelOpen,
    setPanelInitialKey,
    setRightPanelOpenAnimated,
    terminalFirst,
  ]);
  // One press toggles: a rail on screen closes, a closed or covered one opens
  // with focus on its tabs.
  const toggleRightPanelFromHotkey = useCallback(() => {
    const hiddenByCompetingPanel =
      (!terminalFirst && panelOpen) || executionLogsOpen || filesPanelOpen;
    if (hiddenByCompetingPanel) {
      focusWorkspaceTabsOnOpenRef.current = !!conversationId && hasRailContent;
      restoreSelectedFileUrl();
      revealRightPanel();
      return;
    }
    focusWorkspaceTabsOnOpenRef.current = !rightPanelOpen && !!conversationId && hasRailContent;
    toggleRightPanel();
  }, [
    rightPanelOpen,
    terminalFirst,
    panelOpen,
    executionLogsOpen,
    filesPanelOpen,
    conversationId,
    hasRailContent,
    restoreSelectedFileUrl,
    revealRightPanel,
    toggleRightPanel,
  ]);

  // The hotkey (⌘B, or ⌘⌥[ in a browser) and command-palette toggle for the left sidebar. A peeking
  // sidebar counts as open, so toggling collapses it; either way peek is
  // cleared so we never leave `sidebarOpen` and `sidebarPeek` both true (a
  // floating-card layout the rest of the shell treats as a pushing panel).
  const toggleLeftSidebar = () => {
    // Desktop settings uses the sidebar as a persistent navigation column, so
    // refuse collapse there. Mobile settings uses it as an ordinary full-screen
    // drawer and must allow the header/hotkey/palette to open or close it.
    if (inSettings && !mobileViewport) {
      setSidebarOpen(true);
      setSidebarPeek(false);
      return;
    }
    if (!sidebarPeek || sidebarOpen) setSidebarOpenFromControl(!sidebarOpen);
    setSidebarPeek(false);
  };

  // Dwell-to-peek for the macOS title-bar toggle. ChatHeader owns this for its
  // own collapsed-state button, but that button is hidden on the mac shell (the
  // title-bar cluster replaces it), so the behaviour has to exist here too or
  // dwell-to-peek would only work on a button the user can no longer see.
  // Same 400ms as ChatHeader: a quick pass-over must not open the card.
  const titleBarPeekTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const titleBarPeekRequest = useRef(0);
  const cancelTitleBarPeek = useCallback(() => {
    titleBarPeekRequest.current += 1;
    if (titleBarPeekTimer.current) {
      clearTimeout(titleBarPeekTimer.current);
      titleBarPeekTimer.current = null;
    }
  }, []);
  const armTitleBarPeek = useCallback(() => {
    cancelTitleBarPeek();
    const request = titleBarPeekRequest.current;
    titleBarPeekTimer.current = setTimeout(() => {
      titleBarPeekTimer.current = null;
      if (titleBarPeekRequest.current !== request) return;
      setSidebarPeek(true);
    }, 400);
  }, [cancelTitleBarPeek]);
  useEffect(() => cancelTitleBarPeek, [cancelTitleBarPeek]);

  // Dismiss a peeking card when the pointer is clearly elsewhere.
  //
  // The card closes itself on its own pointerleave, which is enough when peek is
  // armed from a button INSIDE it. The title-bar trigger sits outside, so a
  // pointer that dwells there and then moves away without ever crossing the card
  // leaves it with no pointerenter — and therefore no pointerleave — so nothing
  // closes it and the card sits open indefinitely. Watch the document instead:
  // once the pointer is over neither the card nor the trigger, dismiss on the
  // same 200ms grace the card uses, so a wobble between the two doesn't.
  //
  // A click outside dismisses immediately: at that point the user has committed
  // their attention elsewhere and waiting out a grace period just feels sticky.
  const peekDismissTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    if (!sidebarPeek) return;
    const cancel = () => {
      if (peekDismissTimer.current) {
        clearTimeout(peekDismissTimer.current);
        peekDismissTimer.current = null;
      }
    };
    // Anything the peek card legitimately spawns outside its own subtree (Radix
    // menus, tooltips, dialogs) must not count as "outside", or opening a row's
    // context menu would dismiss the card under it. Both peek triggers count as
    // inside too: while the card's entry animation keeps it click-through, the
    // pointer still rests on the chat-header toggle beneath it, and a wobble
    // there must not arm the dismiss timer.
    const insidePeekSurface = (target: EventTarget | null) => {
      if (!(target instanceof Element)) return false;
      return !!target.closest(
        [
          "aside.conversations-sidebar",
          ".chat-header-sidebar-toggle",
          ".electron-sidebar-header-actions",
          "[data-radix-popper-content-wrapper]",
          '[role="menu"]',
          '[role="dialog"]',
          '[role="tooltip"]',
        ].join(","),
      );
    };
    const onPointerMove = (e: PointerEvent) => {
      if (insidePeekSurface(e.target)) {
        cancel();
        return;
      }
      if (peekDismissTimer.current) return;
      peekDismissTimer.current = setTimeout(() => {
        peekDismissTimer.current = null;
        setSidebarPeek(false);
      }, 200);
    };
    const onPointerDown = (e: PointerEvent) => {
      if (insidePeekSurface(e.target)) return;
      cancel();
      setSidebarPeek(false);
    };
    document.addEventListener("pointermove", onPointerMove);
    document.addEventListener("pointerdown", onPointerDown, true);
    return () => {
      cancel();
      document.removeEventListener("pointermove", onPointerMove);
      document.removeEventListener("pointerdown", onPointerDown, true);
    };
  }, [sidebarPeek]);

  // Toggle the workspace rail's full-screen (maximized) state. Entering
  // collapses the left sidebar (the maximized rail wants the full width) after
  // stashing its prior open-state; exiting restores that state. The sidebar
  // side effect is done here — outside any state updater — so the maximize
  // setter stays a plain boolean flip. ``restoreSidebarAfterMaximize`` is
  // shared with the session-switch reset, which also drops out of full screen.
  const restoreSidebarAfterMaximize = useCallback(() => {
    if (maximizeKeptSidebarRef.current) {
      maximizeKeptSidebarRef.current = false;
      return;
    }
    setSidebarOpen(sidebarOpenBeforeMaximizeRef.current);
  }, [setSidebarOpen]);
  // A space opened from inside Omnigent fills the screen and leaves the sidebar as it was, open
  // or closed, and leaving full screen leaves it as the viewer then has it. A space tab never
  // has a file selected, so the file URL is left alone.
  const maximizeRightPanelKeepingSidebar = useCallback(() => {
    if (rightPanelMaximized) return;
    maximizeKeptSidebarRef.current = true;
    setRightPanelMaximized(true);
  }, [rightPanelMaximized]);
  const toggleRightPanelMaximized = useCallback(() => {
    if (!rightPanelMaximized) {
      maximizeKeptSidebarRef.current = false;
      sidebarOpenBeforeMaximizeRef.current = sidebarOpenPreference;
      setSidebarOpen(false);
    } else {
      restoreSidebarAfterMaximize();
    }
    setRightPanelMaximized((prev) => !prev);
    restoreSelectedFileUrl(!rightPanelMaximized);
  }, [
    rightPanelMaximized,
    sidebarOpenPreference,
    restoreSidebarAfterMaximize,
    setSidebarOpen,
    restoreSelectedFileUrl,
  ]);

  // ⌘B / ⇧⌘B in the desktop app (⌘⌥[ / ⌘⌥] in a browser) toggle the left and
  // right sidebars. Bound here where both panels' open-state lives. A grid route
  // replaces this rail with the grid's own workspace, which binds its own toggle.
  const gridRoute =
    gridId !== undefined && isFeatureEnabled(serverInfo, "grid_sessions_display_ui");
  useSidebarToggleHotkeys({
    onToggleLeft: toggleLeftSidebar,
    onToggleRight: gridRoute ? undefined : toggleRightPanelFromHotkey,
  });

  // ⌘K (Ctrl+K) toggles the command palette. Bound capture-phase, so in the
  // embedded build we claim the chord ahead of any host-page ⌘K listener.
  // Bound here where the palette's open-state lives.
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  // The palette only calls these from events; one identity keeps the memoized overlays still.
  const paletteToggleLeftSidebar = useStableCallback(toggleLeftSidebar);
  const paletteToggleRightPanel = useStableCallback(toggleRightPanel);
  const [sessionSearch, setSessionSearch] = useState(false);
  // The palette replaces the theme and feature-flag pickers rather than stacking on them.
  useEffect(() => {
    if (commandPaletteOpen) {
      replaceThemePicker();
      replaceFeatureFlagsPicker();
    }
  }, [commandPaletteOpen]);
  // Stable handlers so the memoized Sidebar doesn't re-render on AppShell's
  // frequent re-renders (chatStore status churn during a bind). Inline
  // callbacks would give it fresh props each time and defeat the memo.
  const handleSidebarClose = useCallback(() => {
    if (taskBoardSidebar) {
      navigateTo(-1);
      return;
    }
    if (!sidebarPeek) setSidebarOpenFromControl(false);
    setSidebarPeek(false);
  }, [sidebarPeek, setSidebarOpenFromControl, taskBoardSidebar, navigateTo]);
  useEffect(() => {
    if (!taskBoardSidebar) return;
    const close = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      event.preventDefault();
      handleSidebarClose();
    };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [handleSidebarClose, taskBoardSidebar]);
  const onTaskBoardRoute =
    location.pathname === rebasePath("/task-board") ||
    location.pathname === `${rebasePath("/task-board")}/`;
  const handleSidebarOpen = useCallback(
    (peek = false) => {
      if (!peek && mobileViewport && onTaskBoardRoute && !taskBoardSidebar) {
        navigateTo(
          { pathname: location.pathname, search: location.search, hash: location.hash },
          { state: taskBoardSidebarState(location) },
        );
        return;
      }
      if (!peek) setSidebarOpenFromControl(true);
      setSidebarPeek(peek);
    },
    [
      setSidebarOpenFromControl,
      mobileViewport,
      onTaskBoardRoute,
      taskBoardSidebar,
      navigateTo,
      location,
    ],
  );
  const handleOpenSearch = useCallback(() => {
    setSessionSearch(false);
    setCommandPaletteOpen(true);
  }, []);
  // ⌘K's Go to Session…: the open palette continues as the session switcher.
  const handleGoToSession = useCallback(() => setSessionSearch(true), []);
  const isEmbedded = useIsEmbedded();
  useCommandPaletteHotkey(
    () => {
      setSessionSearch(false);
      setCommandPaletteOpen((prev) => sessionSearch || !prev);
    },
    true,
    undefined,
    () => {
      setSessionSearch(true);
      setCommandPaletteOpen((prev) => !sessionSearch || !prev);
    },
  );
  useNewSessionHotkey();
  useSettingsHotkey();
  useHistoryNavigation();

  const selectNeighborFileUrl = useCallback(
    (neighbor: string) => {
      setSearchParams(
        (sp) => {
          const params = new URLSearchParams(sp);
          params.set("file", neighbor);
          params.delete("comment");
          params.delete("line"); // stale citation belongs to the closed file
          params.delete("column");
          params.delete("endLine");
          localFileUrlRef.current = params;
          return params;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const showMobileWorkspaceView = useCallback((view: MobileWorkspaceView) => {
    if (view === "files" || view === "changes") {
      setFilesDrawerFlatView(view === "changes");
      setFilesPanelOpen(true);
    } else if (view === "content-search") setContentSearchPanelOpen(true);
    else if (view === "github") setGithubPanelOpen(true);
    else if (view === "subagents") setSubagentsPanelOpen(true);
    else if (view === "shells") setShellsPanelOpen(true);
    else if (view === "tasks") setTasksPanelOpen(true);
    else if (view === "archive") setArchivePanelOpen(true);
    else setSideChatsPanelOpen(true);
  }, []);

  // Mobile back button: close the open file. When other files were opened in
  // this mobile viewing chain, step back to the previous one; when closing the
  // last file, return to the prior mobile drawer or straight to chat when no
  // drawer was open.
  function closeFileViewer() {
    const activePath = selectedFilePathRef.current;
    const saved = viewBeforeFileRef.current;
    const mobileBefore = saved.conversationId === conversationId ? saved.mobile : null;
    if (activePath !== null) {
      const stack =
        mobileFileStackRef.current.conversationId === conversationId
          ? mobileFileStackRef.current.paths
          : [];
      const transition = closeMobileFileTransition(openFilesRef.current, stack, activePath);
      openFilesRef.current = transition.openFiles;
      mobileFileStackRef.current = { conversationId, paths: transition.mobileStack };
      selectedFilePathRef.current = transition.nextFile;
      setOpenFiles(transition.openFiles);
      setSelectedFilePath(transition.nextFile);
      if (transition.nextFile !== null) {
        selectNeighborFileUrl(transition.nextFile);
        return;
      }
    }
    viewBeforeFileRef.current = { conversationId, desktop: null, mobile: null };
    mobileFileStackRef.current = { conversationId, paths: [] };
    setFileViewerCommentsOpen(false);
    clearFileViewerUrl();
    if (rightPanelMaximized) {
      setRightPanelMaximized(false);
      restoreSidebarAfterMaximize();
    }
    const mobileTarget =
      contentSearchFileRef.current === `${conversationId}\n${activePath}`
        ? "content-search"
        : mobileBefore;
    if (mobileTarget !== null) {
      showMobileWorkspaceView(mobileTarget);
    }
    contentSearchFileRef.current = null;
  }

  // Deselect the active file tab to reveal the scope view (Changed/All list
  // or tree). Keeps ``openFiles`` intact — the tabs stay available; only the
  // active selection clears. Invoked when the user clicks a scope button.
  //
  // Depends on ``clearFileViewerUrl`` (NOT ``[]``): AppShell is a layout route
  // that never remounts across ``/c/:a`` → ``/c/:b``, so a ``[]``-frozen
  // callback would keep calling react-router's first-render ``navigate``, whose
  // relative ``setSearchParams`` resolves against the pathname captured at
  // first mount. Clicking a scope button would then strip the file params *and*
  // yank the URL back to whichever conversation was open when AppShell mounted.
  // Tracking ``clearFileViewerUrl`` (→ ``setSearchParams`` → ``navigate`` →
  // ``locationPathname``) keeps it bound to the conversation in view now.
  const showScopeView = useCallback(() => {
    if (selectedFilePathRef.current === null) return;
    contentSearchFileRef.current = null;
    selectedFilePathRef.current = null;
    setSelectedFilePath(null);
    setFileViewerCommentsOpen(false);
    clearFileViewerUrl();
  }, [clearFileViewerUrl]);
  const closeFileViewerToScope = useCallback(() => {
    showScopeView();
    if (rightPanelMaximized) {
      setRightPanelMaximized(false);
      restoreSidebarAfterMaximize();
    }
  }, [showScopeView, rightPanelMaximized, restoreSidebarAfterMaximize]);

  const restoreDesktopViewAfterLastFile = useCallback(() => {
    const saved = viewBeforeFileRef.current;
    const before = saved.conversationId === conversationId ? saved.desktop : null;
    const openShells = openTerminalsRef.current;
    if (before?.terminalKey && openShells.includes(before.terminalKey)) {
      setSelectedTerminalKey(before.terminalKey);
      if (before.tab !== null) setRightRailTab(before.tab);
      return;
    }

    // File tabs sit after the unpinned pages and before shells and soft tabs.
    const pinned = readPinnedWorkspaceTabs();
    const page = railSelectionRef.current.openPanels.findLast(
      (tab) => railTabsAvailable[tab] && !pinned.includes(tab),
    );
    if (page !== undefined) {
      setRightRailTab(page);
    } else if (openShells[0] !== undefined) {
      setSelectedTerminalKey(openShells[0]);
    } else if (
      conversationId &&
      railTabsAvailable.browser &&
      readBrowserTabsState(conversationId).tabs.length
    ) {
      setRightRailTab("browser");
    } else {
      const persisted = conversationId ? readSessionWorkspaceState(conversationId) : null;
      if (persisted?.openSideChats?.length || persisted?.openSubagentTabs?.length) {
        setRightRailTab("sidechat");
      } else if (
        before?.tab &&
        before.tab !== "sidechat" &&
        before.tab !== "browser" &&
        before.tab !== "space" &&
        railTabsAvailable[before.tab]
      ) {
        setRightRailTab(before.tab);
      } else {
        restoreFixedRailPage(showFilesPanel ? "files" : "subagents");
      }
    }
  }, [conversationId, railTabsAvailable, restoreFixedRailPage, showFilesPanel]);

  // Close a single file tab. Computes the next open-file selection purely once
  // before applying URL/layout/view side effects so React updater replays and
  // synchronous bulk closes stay deterministic.
  const closeFile = useCallback(
    (path: string) => {
      const transition = closeFileTabTransition(
        openFilesRef.current,
        selectedFilePathRef.current,
        path,
      );
      if (!transition.changed) return;
      openFilesRef.current = transition.openFiles;
      selectedFilePathRef.current = transition.selectedFilePath;
      if (contentSearchFileRef.current === `${conversationId}\n${path}`) {
        contentSearchFileRef.current = null;
      }
      if (mobileFileStackRef.current.conversationId === conversationId) {
        mobileFileStackRef.current = {
          conversationId,
          paths: mobileFileStackRef.current.paths.filter((entry) => entry !== path),
        };
      }
      setOpenFiles(transition.openFiles);
      setSelectedFilePath(transition.selectedFilePath);
      if (transition.closedLastActive) {
        contentSearchFileRef.current = null;
        mobileFileStackRef.current = { conversationId, paths: [] };
        setFileViewerCommentsOpen(false);
        clearFileViewerUrl();
        if (rightPanelMaximized) {
          setRightPanelMaximized(false);
          restoreSidebarAfterMaximize();
        }
        restoreDesktopViewAfterLastFile();
        viewBeforeFileRef.current = { conversationId, desktop: null, mobile: null };
      } else if (transition.switchedNeighbor !== null) {
        selectNeighborFileUrl(transition.switchedNeighbor);
      }
    },
    [
      clearFileViewerUrl,
      conversationId,
      selectNeighborFileUrl,
      rightPanelMaximized,
      restoreSidebarAfterMaximize,
      restoreDesktopViewAfterLastFile,
    ],
  );

  // Switch the workspace rail's tab. The side effect (closing any open
  // file + its comments + URL) lives here, not in WorkspacePanel, so the
  // tab state and the file state can't drift apart — the rail stays a
  // dumb view. The Files/Changes tabs own the viewer, so there's no
  // per-tab file to stash and restore; switching tabs just closes any
  // open file to reveal the picked tab's scope list.
  const handleRightRailTabChange = useCallback(
    (next: RightRailTab | null, opts?: { explicit?: boolean; fixed?: boolean }) => {
      if (opts?.fixed && next !== null) {
        restoreFixedRailPage(next);
      } else {
        selectRightRailTab(next);
      }
      // Browser/side-chat are dynamic soft-tab modes, and WorkspacePanel's
      // fallback redirect is automatic — neither is the user's own pick, so
      // neither becomes the last explicit tab new sessions inherit.
      if (opts?.explicit !== false && next !== null && next !== "browser" && next !== "sidechat") {
        writeLastExplicitRightRailTab(next);
      }
      if (selectedFilePath !== null) {
        selectedFilePathRef.current = null;
        setSelectedFilePath(null);
        setFileViewerCommentsOpen(false);
        clearFileViewerUrl();
      }
      // Clicking a static nav tab deselects any active shell tab (it stays in
      // the strip) so the picked tab's content shows in the single slot.
      if (selectedTerminalKey !== null) {
        setSelectedTerminalKey(null);
      }
    },
    [
      restoreFixedRailPage,
      selectedFilePath,
      selectedTerminalKey,
      clearFileViewerUrl,
      selectRightRailTab,
    ],
  );
  const closeWorkspacePanel = useCallback(
    (tab: DefaultWorkspaceTab) => {
      // Functional updates, so closing several panels in one pass drops them all.
      setOpenPanels((previous) => {
        const remaining = previous.filter((panel) => panel !== tab);
        setRightRailTab((current) =>
          current === tab
            ? (remaining.filter((panel) => railTabsAvailable[panel]).at(-1) ?? fallbackWorkspaceTab)
            : current,
        );
        return remaining;
      });
    },
    [fallbackWorkspaceTab, railTabsAvailable],
  );

  // Show a claimed browser target or a chat link the user routed in-app.
  // Browser-capable shells only (neither source fires without the bridge).
  useEffect(() => {
    if (!supportsBrowser()) return;
    const surfaceBrowserTab = (sourceConversationId: string, tabId: string) => {
      if (tabsModeRef.current) {
        const current = sourceConversationId === conversationId;
        // Recorded as the classic rail records it, so the next click on this link reuses it.
        openBrowserTab(sourceConversationId, tabId);
        void showWorkspaceBrowserView(sourceConversationId, tabId, { background: !current });
        if (current) revealTabsSidebar();
        return;
      }
      // The mounted WorkspacePanel hook owns the active session's tab state.
      // Persist here only for background sessions that have no mounted hook.
      if (sourceConversationId !== conversationId) openBrowserTab(sourceConversationId, tabId);
      if (sourceConversationId === conversationId) {
        handleRightRailTabChange("browser");
        setRightPanelOpenAnimated(true);
      }
    };
    const unsubscribeLink = onInAppLinkOpen(surfaceBrowserTab);
    const unsubscribeAction = onBrowserActionClaimed(surfaceBrowserTab);
    return () => {
      unsubscribeLink();
      unsubscribeAction();
    };
  }, [conversationId, handleRightRailTabChange, setRightPanelOpenAnimated, revealTabsSidebar]);
  // An agent opening or selecting a tab (browser_tabs) surfaces the pane.
  useRevealBrowserOnAgentTabs(conversationId, (request) => {
    if (tabsModeRef.current) {
      const tabsSession = tabsSessionRef.current;
      if (tabsSession === null) return;
      showAgentBrowserTab(tabsSession, request);
      revealTabsSidebar();
      return;
    }
    handleRightRailTabChange("browser");
    setRightPanelOpenAnimated(true);
  });

  const mobileViewBeforeTabsRef = useRef<{
    conversationId: string | undefined;
    view: MobileWorkspaceView | null;
  } | null>(null);
  const captureMobileViewBeforeTabs = useCallback(() => {
    const view = getMobileWorkspaceView();
    if (view === "shells" || view === "sidechat") return;
    mobileViewBeforeTabsRef.current = { conversationId, view };
  }, [conversationId, getMobileWorkspaceView]);

  // Mobile FAB → "Side chats" opens the session's side chats as a full-screen
  // drawer (the desktop rail shows them as soft tabs). Also used when a side
  // chat the user just started resolves, so it is visible on a phone.
  const openSideChatsPanel = useCallback(() => {
    captureMobileViewBeforeTabs();
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setArchivePanelOpen(false); // close mobile archive drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setSideChatsPanelOpen(true);
  }, [captureMobileViewBeforeTabs, clearFileViewerUrl, setPanelInitialKey]);

  // A side chat the user just opened must be visible: reveal the surface that
  // shows it — the Workspace rail, or the drawer on a phone. WorkspacePanel
  // owns opening/selecting the tab and clearing the one-shot `sideChatToOpen`
  // signal (it holds the side-chat tab state, like the browser tabs).
  useEffect(() => {
    // Only the parent that owns the side chat reveals it: a fork that resolves
    // after the user moved to another conversation must not surface over the
    // one on screen (WorkspacePanel applies the same test before taking the
    // signal, so it stays queued). Keyed on `conversationId` too, so coming
    // back to the owner re-runs this and still reveals the tab.
    if (sideChatToOpen === null || sideChatToOpen.parentId !== conversationId) return;
    if (tabsModeRef.current) {
      revealTabsSidebar();
      return;
    }
    setRightPanelOpenAnimated(true);
    // Phones hide the rail, so the side chat opens in its drawer instead.
    if (isMobileViewport()) openSideChatsPanel();
  }, [
    sideChatToOpen,
    conversationId,
    openSideChatsPanel,
    setRightPanelOpenAnimated,
    revealTabsSidebar,
  ]);
  // A space tab requested for this session shows the rail too.
  const spaceRailRequest = useSpaceRailRequest((state) => state.requested);
  useEffect(() => {
    if (spaceRailRequest !== null && spaceRailRequest.conversationId === conversationId)
      setRightPanelOpenAnimated(true);
  }, [spaceRailRequest, conversationId, setRightPanelOpenAnimated]);
  // A session started beside a space shows that space once it is created.
  useAdoptStartedSpaceSession();
  // Phones list the session's spaces in its menu, which opens one over the session.
  const sessionSpaces = useSessionSpaces(
    serverConversationId ?? "",
    serverConversationId !== undefined,
  );
  const mobileSpaceItems = useMemo(
    () =>
      conversationId
        ? (sessionSpaces ?? []).map((space) => ({
            key: spaceRailKey(space.id),
            label: space.name,
            onSelect: () =>
              requestSpaceRailTab(conversationId, spaceRailKey(space.id), { maximize: true }),
          }))
        : [],
    [conversationId, sessionSpaces],
  );
  // A click on the task preview or a task's marker, or the agent's first plan, asks for its
  // Tasks tab; clear the one-shot request, then show it. Opening a session keeps its own tab.
  const tasksTabToOpen = useSessionTasksActions((state) => state.tasksTabToOpen);
  useEffect(() => {
    if (tasksTabToOpen === null || tasksTabToOpen !== conversationId) return;
    const requestedBy = useSessionTasksActions.getState().tasksTabRequestedBy;
    useSessionTasksActions.setState({ tasksTabToOpen: null, tasksTabRequestedBy: "click" });
    if (!railTabsAvailable.tasks) return;
    if (isMobileViewport()) {
      // Only a click opens the phone drawer; automatic requests would cover the chat.
      if (requestedBy !== "click") return;
      if (!tabsModeRef.current) {
        openTasksPanel();
        return;
      }
    }
    selectRightRailTab("tasks");
    if (tabsModeRef.current) revealTabsSidebar();
    else setRightPanelOpenAnimated(true);
  });
  const canStartSideChat = useCanStartSideChat(serverConversationId, permissionLevel);
  const showSideChats = supportsSideChat(
    useChatStore((s) => s.sessionHarness),
    canStartSideChat,
  );
  // With the panel setting on, sub-agent links open a rail tab beside this chat,
  // revealing the rail if another panel covers it. Ancestors still navigate.
  const parentSessionId = activeSession?.parentSessionId;
  const workspacePanelMounted = hasRailContent || selectedFilePath !== null;
  const openSubagentInPanel = useCallback(
    (childSessionId: string) => {
      if (
        !conversationId ||
        pendingConversation ||
        !workspacePanelMounted ||
        childSessionId === conversationId ||
        childSessionId === rootSessionId ||
        isCachedAncestor(queryClient, parentSessionId, childSessionId) ||
        // The parent chain may still be loading; the Agents tree's cache shows ancestry too.
        cachedTreeContains(queryClient, childSessionId, conversationId, MAX_TREE_DEPTH)
      ) {
        return false;
      }
      revealRightPanel();
      useChatStore.setState({
        sideChatToOpen: { childId: subagentTabId(childSessionId), parentId: conversationId },
      });
      return true;
    },
    [
      conversationId,
      pendingConversation,
      workspacePanelMounted,
      rootSessionId,
      parentSessionId,
      queryClient,
      revealRightPanel,
    ],
  );
  // Side-chat and sub-agent tabs opened elsewhere must stay reachable from a
  // phone's drawer even where this viewer or harness can't start side chats.
  const [hasSideChatTabs, setHasSideChatTabs] = useState(false);
  const restoreMobileWorkspaceAfterLastTab = useCallback(() => {
    const saved = mobileViewBeforeTabsRef.current;
    showMobileWorkspaceView(
      (saved?.conversationId === conversationId ? saved?.view : null) ??
        (showFilesPanel ? "files" : "subagents"),
    );
  }, [conversationId, showFilesPanel, showMobileWorkspaceView]);
  const mobileTabDrawer =
    panelOpen && !terminalFirst
      ? "expanded-shell"
      : shellsPanelOpen
        ? "shells"
        : sideChatsPanelOpen
          ? "sidechat"
          : null;
  const mobileDrawerHasTabs =
    mobileTabDrawer === "sidechat" ? hasSideChatTabs : openTerminals.length > 0;
  const previousMobileTabsRef = useRef({
    conversationId,
    drawer: mobileTabDrawer,
    hasTabs: mobileDrawerHasTabs,
  });
  useEffect(() => {
    const previous = previousMobileTabsRef.current;
    previousMobileTabsRef.current = {
      conversationId,
      drawer: mobileTabDrawer,
      hasTabs: mobileDrawerHasTabs,
    };
    if (
      !mobileViewport ||
      mobileTabDrawer === null ||
      mobileDrawerHasTabs ||
      previous.conversationId !== conversationId ||
      previous.drawer !== mobileTabDrawer ||
      !previous.hasTabs
    )
      return;

    if (mobileTabDrawer === "expanded-shell") setPanelInitialKey(null);
    else if (mobileTabDrawer === "shells") setShellsPanelOpen(false);
    else setSideChatsPanelOpen(false);
    restoreMobileWorkspaceAfterLastTab();
  }, [
    conversationId,
    mobileViewport,
    mobileTabDrawer,
    mobileDrawerHasTabs,
    restoreMobileWorkspaceAfterLastTab,
    setPanelInitialKey,
  ]);

  const openTerminalsPanel = useCallback(
    (key: string) => {
      if (mobileViewport) captureMobileViewBeforeTabs();
      setSelectedFilePath(null); // close file viewer
      clearFileViewerUrl();
      setExecutionLogsKey(null); // close execution-logs panel
      setFilesPanelOpen(false); // close files drawer
      setArchivePanelOpen(false); // close mobile archive drawer
      setSubagentsPanelOpen(false); // close mobile agents drawer
      setShellsPanelOpen(false); // close mobile shells drawer
      setGithubPanelOpen(false); // close mobile github drawer
      setPanelInitialKey(key);
    },
    [captureMobileViewBeforeTabs, clearFileViewerUrl, mobileViewport, setPanelInitialKey],
  );

  // Open a shell as a tab in the desktop workspace rail (the mobile path
  // still uses ``openTerminalsPanel`` → full-screen drawer). Adds the key to
  // the open-tabs strip if new, activates it, and reveals the rail. Clearing
  // the selected file keeps the rail's single content slot unambiguous — a
  // shell tab and a file tab can't both be "active".
  const openTerminalTab = useCallback(
    (key: string, { focus = true }: { focus?: boolean } = {}) => {
      if (tabsModeRef.current) {
        const tabsSession = tabsSessionRef.current;
        if (tabsSession === null) return;
        autoFocusTerminalRef.current = focus ? { conversationId: tabsSession, key } : null;
        void routeToWorkspaceTabs((tabs) => tabs.openWorkspaceTerminal(tabsSession, key));
        setExecutionLogsKey(null);
        revealTabsSidebar();
        writeSessionWorkspaceState(tabsSession, { open: true });
        return;
      }
      // The tab already exists (tabs derive 1:1 from the terminal list); this
      // just focuses it and reveals the rail. The selection is sticky (never
      // pruned off the list), so a fresh create that's still landing stays
      // selected and its xterm surfaces the instant the terminal appears.
      // `focus: false` shows the shell but leaves keyboard focus where it is.
      if (!rightPanelOpenRef.current) setRightRailTab("files");
      autoFocusTerminalRef.current = focus && conversationId ? { conversationId, key } : null;
      setSelectedTerminalKey(key);
      setSelectedFilePath(null);
      setFileViewerCommentsOpen(false);
      clearFileViewerUrl();
      setExecutionLogsKey(null);
      setFilesPanelOpen(false);
      setSubagentsPanelOpen(false);
      setShellsPanelOpen(false);
      setRightPanelOpenAnimated(true);
      if (conversationId) writeSessionWorkspaceState(conversationId, { open: true });
    },
    [clearFileViewerUrl, conversationId, setRightPanelOpenAnimated, revealTabsSidebar],
  );

  // ⌃` and ⌘⌥T (Ctrl+Alt+T) open a new shell, as does the desktop menu's New
  // Terminal — the keyboard path for the tab-strip "+" menu, launching the
  // remembered default type via the same create +
  // focus path the menu uses (mark-start snapshot, then focus the tab). Gated
  // on the session declaring shell access and being reachable: an offline
  // session can't be reconnected from the browser, so the chord is inert there,
  // matching the menu item's disabled state. Also inert while a create is in
  // flight, so two quick presses can't spawn two shells (the menu disables its
  // item on create.isPending for the same reason).
  const createTerminal = useCreateTerminal(shellSessionId ?? "");
  const shellLaunchable =
    !shellRoutePending &&
    agentSupportsShells &&
    isEditorLevel(shellPermissionLevel) &&
    !!shellSessionId &&
    !createTerminal.isPending &&
    shellLiveness?.kind !== "host_offline" &&
    shellLiveness?.kind !== "local_stranded";
  const launchDefaultShell = useCallback(() => {
    const name = resolveDefaultShell(shellBoundAgent?.terminals ?? []);
    if (name === null) return;
    markShellCreateStarted();
    createTerminal.launch(name, {
      onOpen: (info) => {
        const key = terminalTabKey(info);
        if (isMobileViewport()) openTerminalsPanel(key);
        else openTerminalTab(key);
      },
      onError: (_error, opened) => clearShellCreatePending(opened),
    });
  }, [
    shellBoundAgent,
    createTerminal,
    markShellCreateStarted,
    clearShellCreatePending,
    openTerminalTab,
    openTerminalsPanel,
  ]);
  const latestShellLaunchRef = useRef({
    sessionId: shellSessionId,
    launchable: shellLaunchable,
    launch: launchDefaultShell,
  });
  latestShellLaunchRef.current = {
    sessionId: shellSessionId,
    launchable: shellLaunchable,
    launch: launchDefaultShell,
  };
  // A new shell replaces the file on screen, so its viewer confirms unsaved edits first.
  const launchShellFromShortcut = useCallback(() => {
    const originSessionId = shellSessionId;
    guardFileNavigation(null, undefined, () => {
      const current = latestShellLaunchRef.current;
      if (!current.launchable || current.sessionId !== originSessionId) return;
      current.launch();
    });
  }, [guardFileNavigation, shellSessionId]);
  useNewShellHotkey(launchShellFromShortcut, shellLaunchable);
  useDesktopCommand("new-terminal", shellLaunchable ? launchShellFromShortcut : null);

  const shellCommandAction = useMemo(() => {
    const sessionShells = shellBoundAgent?.terminals ?? [];
    const languages = shellCommandLanguages(sessionShells);
    if (!isOwnerLevel(shellPermissionLevel) || gridRoute || languages.length === 0) return null;
    return {
      disabled: !shellLaunchable,
      languages,
      open: (command: string, language: string) => {
        if (!shellLaunchable || !conversationId || !shellSessionId || !command.trim()) return;
        const shell = shellForCommandLanguage(sessionShells, language);
        if (!shell) return;
        const targetSessionId = shellSessionId;
        void createTerminal.mutateAsync(shell).then(
          (info) => {
            shellDrafts?.setDraft(`${targetSessionId}:${info.id}`, command);
            if (
              railSelectionRef.current.conversationId !== conversationId ||
              shellSessionRef.current !== targetSessionId
            )
              return;
            guardFileNavigation(null, undefined, () => {
              if (
                railSelectionRef.current.conversationId !== conversationId ||
                shellSessionRef.current !== targetSessionId
              )
                return;
              const key = terminalTabKey(info);
              if (classicDrawers()) openTerminalsPanel(key);
              else openTerminalTab(key);
            });
          },
          (error: unknown) =>
            toast.error(error instanceof Error ? error.message : "Couldn't open the shell."),
        );
      },
    };
  }, [
    shellBoundAgent?.terminals,
    shellPermissionLevel,
    gridRoute,
    shellLaunchable,
    conversationId,
    shellSessionId,
    createTerminal,
    shellDrafts,
    guardFileNavigation,
    openTerminalsPanel,
    openTerminalTab,
  ]);

  // Desktop Close (⌘W / Ctrl+W), once the workspace rail has passed on it:
  // leave the open session or page for the new-session page; from the
  // new-session page itself, confirm, then close the window.
  const atNewSessionPage =
    location.pathname.replace(/\/$/, "") === rebasePath("/").replace(/\/$/, "");
  const [closeWindowPrompt, setCloseWindowPrompt] = useState<{ quits: boolean } | null>(null);
  useDesktopCommand("close", (event) => {
    if (atNewSessionPage) setCloseWindowPrompt({ quits: event.closingQuits });
    // An open file with unsaved edits asks before the session (and its viewer) goes away.
    else guardFileNavigation(null, undefined, () => navigateTo("/"));
  });
  // Desktop Quit (⌘Q / Ctrl+Q) asks here first, over any page; a second ⌘Q
  // leaves the open prompt to answer.
  const [quitPrompt, setQuitPrompt] = useState<{ detail: string | null } | null>(null);
  useDesktopCommand("quit", (event) =>
    setQuitPrompt((current) => current ?? { detail: event.quitDetail }),
  );
  // Desktop Reload (⌘R) reloads the app unless a browser tab's toolbar took it.
  useDesktopCommand("reload", () => window.location.reload());

  // Focus a shell the user just created ("+"→Shell) as soon as its tab appears
  // — a new non-agent terminal key that wasn't present when the create started.
  // This runs off the live list, so it fires on the reconcile poll / SSE even
  // before the create POST resolves (which lags on a waking runner), so the
  // opened shell doesn't sit unselected while its tab is already showing.
  useEffect(() => {
    const known = pendingShellCreateRef.current;
    if (known === null) return;
    const fresh = openTerminals.find((k) => !known.has(k) && !isAgentTerminalKey(k));
    if (fresh !== undefined) {
      pendingShellCreateRef.current = null;
      openTerminalTab(fresh);
    }
  }, [openTerminals, openTerminalTab]);

  // Kill the tabs' terminals; if the active one closes, focus the previous kept neighbor,
  // else the next, so the rail doesn't snap back to Files.
  const closeTerminalTabs = useCallback(
    (keys: string[], callbacks?: ShellCloseCallbacks) => {
      setSelectedTerminalKey((active) => {
        if (active === null || !keys.includes(active)) return active;
        const idx = openTerminals.indexOf(active);
        const kept = (key: string) => !keys.includes(key);
        return (
          openTerminals.slice(0, Math.max(idx, 0)).findLast(kept) ??
          openTerminals.slice(idx + 1).find(kept) ??
          null
        );
      });
      if (!shellSessionId) return;
      callbacks?.onConfirmed?.();
      for (const key of keys) {
        const info = terminals.find((t) => terminalTabKey(t) === key);
        if (!info) continue;
        setKillingTerminalIds((ids) => [...ids, info.id]);
        // mutateAsync settles per call; mutate's own callbacks fire only for the last one.
        deleteTerminalMutation
          .mutateAsync(info.id)
          .catch(() => callbacks?.onFailed?.(key))
          .finally(() => setKillingTerminalIds((ids) => ids.filter((id) => id !== info.id)));
      }
    },
    [openTerminals, terminals, shellSessionId, deleteTerminalMutation],
  );
  // Closing a tab kills its terminal: the rail's shell tabs close through the "Close shell?" flow.
  const closeShell = useShellCloseRequest<ShellTabsClose>(
    shellSessionId,
    "rail_tab_close",
    (closes) => {
      const { keys, callbacks } = joinShellTabsCloses(closes);
      closeTerminalTabs(keys, callbacks);
    },
  );
  const terminalPendingClose = closeShell.pending
    ? joinShellTabsCloses(closeShell.pending.items)
    : null;
  // User closed shell tabs. Idle shells close at once and anything else asks first; a bulk close
  // asks once for all of its shells.
  const requestCloseShell = closeShell.request;
  const requestCloseTerminals = useCallback(
    (keys: string[], callbacks?: ShellCloseCallbacks) => {
      if (keys.length === 0) return;
      const ids = keys.flatMap((key) => {
        const info = terminals.find((t) => terminalTabKey(t) === key);
        return info ? [info.id] : [];
      });
      requestCloseShell({ keys, callbacks }, ids.length === keys.length ? ids : null);
    },
    [terminals, requestCloseShell],
  );
  const requestCloseTerminal = useCallback(
    (key: string, callbacks?: ShellCloseCallbacks) => requestCloseTerminals([key], callbacks),
    [requestCloseTerminals],
  );

  // The active shell selection is sticky: it changes only on explicit user
  // action (opening a shell/file, switching a nav tab, closing the active
  // shell). We deliberately do NOT clear it off the terminal list — the list
  // churns transiently (runner health-poll clearing the cache, create/SSE
  // races), and pruning against those windows was stranding a just-opened shell
  // unselected once its tab recovered. Instead the rail only *shows* the
  // selected shell's xterm while its terminal is actually present
  // (``WorkspacePanel`` gates on ``openTerminals``); a selection whose terminal
  // is momentarily or permanently absent falls back to the default view, and
  // reappears the instant the terminal returns.

  function openExecutionLogsPanel(key: string) {
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setFilesPanelOpen(false); // close files drawer
    setArchivePanelOpen(false); // close mobile archive drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setExecutionLogsKey(key);
  }

  // Mobile FAB → "Files" / "Changes" both open the files drawer (mirroring the
  // desktop rail's two tabs); the entry picks the scope the drawer opens in.
  const openFilesDrawer = useCallback(
    (flatView: boolean) => {
      setSelectedFilePath(null); // close file viewer
      clearFileViewerUrl();
      setPanelInitialKey(null); // close terminals panel
      setExecutionLogsKey(null); // close execution-logs panel
      setArchivePanelOpen(false); // close mobile archive drawer
      setSubagentsPanelOpen(false); // close mobile agents drawer
      setShellsPanelOpen(false); // close mobile shells drawer
      setGithubPanelOpen(false); // close mobile github drawer
      setTasksPanelOpen(false); // close mobile tasks drawer
      setContentSearchPanelOpen(false); // close mobile content-search drawer
      setSideChatsPanelOpen(false); // close mobile side-chats drawer
      setFilesDrawerFlatView(flatView);
      setFilesPanelOpen(true);
    },
    [clearFileViewerUrl, setPanelInitialKey],
  );
  const openFilesPanel = () => openFilesDrawer(false);
  const openChangesPanel = () => openFilesDrawer(true);

  // Mobile FAB → "Agents" opens the subagents list (the desktop rail's
  // Agents tab) as a full-screen drawer.
  function openSubagentsPanel() {
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setArchivePanelOpen(false); // close mobile archive drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setSubagentsPanelOpen(true);
  }

  // Mobile FAB → "Shells" opens the session's shells list as a full-screen
  // drawer (there is no desktop Shells tab; desktop opens shells as soft
  // tabs). This preserves the "+ New shell" empty state on phones instead
  // of requiring an existing shell before the entry works.
  function openShellsPanel() {
    captureMobileViewBeforeTabs();
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setArchivePanelOpen(false); // close mobile archive drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setShellsPanelOpen(true);
  }

  // Mobile FAB → "Pull Requests" opens the pull request panel as a full-screen
  // drawer (matches the desktop rail's Pull Requests tab; the panel handles all
  // states — not-a-git-repo, no provider CLI, unauthenticated, no PR — itself).
  const openGithubPanel = useCallback(() => {
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setArchivePanelOpen(false); // close mobile archive drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setGithubPanelOpen(true);
  }, [clearFileViewerUrl, setPanelInitialKey]);

  // Mobile FAB → "Tasks" opens the desktop rail's Tasks tab as a
  // full-screen drawer.
  function openTasksPanel() {
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setContentSearchPanelOpen(false); // close mobile content-search drawer
    setTasksPanelOpen(true);
  }

  // Mobile FAB → "Content search" opens the desktop rail's Content search tab
  // as a full-screen drawer.
  function openContentSearchPanel() {
    setSelectedFilePath(null); // close file viewer
    clearFileViewerUrl();
    setPanelInitialKey(null); // close terminals panel
    setExecutionLogsKey(null); // close execution-logs panel
    setFilesPanelOpen(false); // close files drawer
    setSubagentsPanelOpen(false); // close mobile agents drawer
    setShellsPanelOpen(false); // close mobile shells drawer
    setGithubPanelOpen(false); // close mobile github drawer
    setTasksPanelOpen(false); // close mobile tasks drawer
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setContentSearchPanelOpen(true);
  }

  /** Show a built-in page in the tabs sidebar, as the session menu's entries do. */
  function showTabsPage(
    page: "files" | "changes" | "github" | "subagents" | "tasks" | "content-search",
  ) {
    selectRightRailTab(page);
    revealTabsSidebar();
  }

  /** Show the tabs sidebar's shell or side chat, or a New tab to choose one in. */
  function showTabsTabOf(kind: "terminal" | "chat") {
    const tabsSession = tabsSessionRef.current;
    if (tabsSession === null) return;
    void showWorkspaceTabOrChooser(tabsSession, kind);
    revealTabsSidebar();
  }

  // Composer links open the mobile drawer or reveal the desktop Pull Requests tab.
  // Deselect files/shells so the chosen panel owns its content slot.
  const openGithubTab = useCallback(
    (prUrl?: string) => {
      if (prUrl && conversationId) selectPullRequestInPanel(queryClient, conversationId, prUrl);
      if (classicDrawers()) {
        openGithubPanel();
        return;
      }
      if (tabsModeRef.current) {
        const tabsSession = tabsSessionRef.current;
        if (tabsSession === null) return;
        // All of the session's pull requests, or the linked one, in a tab of its own.
        void routeToWorkspaceTabs((tabs) =>
          tabs.showWorkspacePullRequests(
            tabsSession,
            prUrl ? { kind: "pull", url: prUrl, overview: true } : { kind: "overview" },
          ),
        );
        revealTabsSidebar();
        writeSessionWorkspaceState(tabsSession, { open: true });
        return;
      }
      setSelectedFilePath(null);
      setSelectedTerminalKey(null);
      if (!terminalFirst) setPanelInitialKey(null);
      setExecutionLogsKey(null);
      setFilesPanelOpen(false);
      setSubagentsPanelOpen(false);
      selectRightRailTab("github");
      setRightPanelOpenAnimated(true);
      if (conversationId) writeSessionWorkspaceState(conversationId, { open: true });
    },
    [
      revealTabsSidebar,
      conversationId,
      queryClient,
      terminalFirst,
      setPanelInitialKey,
      openGithubPanel,
      selectRightRailTab,
      setRightPanelOpenAnimated,
    ],
  );
  // In the tabs sidebar, one PR or the list shows in a tab of its own; elsewhere, as `options` say.
  const showPullRequests = useCallback(
    (target: PullRequestsTarget, options: ShowPullRequestsOptions) => {
      const tabsSession = tabsSessionRef.current;
      if (!tabsModeRef.current || tabsSession === null) {
        if (options.classic === "open")
          openGithubTab(target.kind === "pull" ? target.url : undefined);
        return;
      }
      void routeToWorkspaceTabs((tabs) =>
        tabs.showWorkspacePullRequests(tabsSession, target, { background: options.background }),
      );
      if (options.background) return;
      revealTabsSidebar();
      writeSessionWorkspaceState(tabsSession, { open: true });
    },
    [openGithubTab, revealTabsSidebar],
  );

  // Select-tab hotkey from the rail: the mobile drawer for that tab, else the
  // rail tab itself plus a reveal (the rail is hidden on a phone viewport, so
  // switching its tab there would show nothing).
  function handleWorkspaceTabShortcut(tab: RightRailTab) {
    if (isMobileViewport()) {
      if (tab === "files") openFilesPanel();
      else if (tab === "changes") openChangesPanel();
      else if (tab === "github") openGithubPanel();
      else if (tab === "subagents") openSubagentsPanel();
      return;
    }
    handleRightRailTabChange(tab);
    revealRightPanel();
  }

  function openArchivePanel() {
    setSelectedFilePath(null);
    clearFileViewerUrl();
    setPanelInitialKey(null);
    setExecutionLogsKey(null);
    setFilesPanelOpen(false);
    setSubagentsPanelOpen(false);
    setShellsPanelOpen(false);
    setGithubPanelOpen(false);
    setSideChatsPanelOpen(false); // close mobile side-chats drawer
    setArchivePanelOpen(true);
  }

  function openMainExecutionLog() {
    // Mobile FAB → "Execution logs" jumps straight to the main thread.
    // Children are reachable via the panel's tab switcher.
    openExecutionLogsPanel(executionLogTabKey(MAIN_EXECUTION_LOG_KEY));
  }

  // A chat link to a folder browses the Files tree there (drawer on mobile).
  const openFolderInFiles = useCallback(
    (absolutePath: string) =>
      guardFileNavigation(absolutePath, undefined, () => {
        if (!conversationId) return;
        revealFolderInFilesPanel(conversationId, absolutePath);
        if (classicDrawers()) {
          openFilesDrawer(false);
          return;
        }
        showScopeView();
        setSelectedTerminalKey(null);
        if (!terminalFirst) setPanelInitialKey(null);
        setExecutionLogsKey(null);
        setFilesPanelOpen(false);
        setSubagentsPanelOpen(false);
        selectRightRailTab("files");
        if (tabsModeRef.current) revealTabsSidebar();
        else setRightPanelOpenAnimated(true);
        writeSessionWorkspaceState(conversationId, { open: true });
      }),
    [
      revealTabsSidebar,
      guardFileNavigation,
      conversationId,
      openFilesDrawer,
      showScopeView,
      terminalFirst,
      setPanelInitialKey,
      selectRightRailTab,
      setRightPanelOpenAnimated,
    ],
  );

  // Workspace root + runner home let chat path-links collapse absolute or
  // ``~``-relative paths the agent mentions onto workspace-relative ones.
  // Sourced from the same environment query that gates the files panel.
  const workspaceRoot = environmentQuery.data?.root ?? null;
  const workspaceHome = environmentQuery.data?.home ?? null;
  const relativeFilePath = relativizeToWorkspace(selectedFilePath, workspaceRoot);
  const shareableFilePath = isShareableWorkspacePath(relativeFilePath) ? relativeFilePath : null;
  const shareFile = useMemo(
    () =>
      header.canShare && shareableFilePath
        ? () => {
            setSharedFilePath(shareableFilePath);
            setSharedConversationId(serverConversationId ?? null);
            setShareOpen(true);
          }
        : undefined,
    [header.canShare, shareableFilePath, serverConversationId],
  );
  const classicViewingSourceRef = useRef<symbol | null>(null);
  useLayoutEffect(() => {
    const source = (classicViewingSourceRef.current ??= Symbol("AppShellClassicViewing"));
    setViewingSourceMode(source, tabsSidebar ? "tabs" : "classic");
    return () => clearViewingSourceMode(source);
  }, [tabsSidebar]);
  useLayoutEffect(() => {
    const source = (classicViewingSourceRef.current ??= Symbol("AppShellClassicViewing"));
    if (tabsSidebar || canvasMode || !conversationId) {
      clearClassicViewingTarget(source);
      return;
    }
    publishClassicViewingTarget(source, conversationId, selectedFilePath);
    return () => clearClassicViewingTarget(source);
  }, [tabsSidebar, canvasMode, conversationId, selectedFilePath]);

  const showsPullRequestTabs = pullRequestsV2 && !!serverConversationId;
  const fileViewerContextValue = useMemo(
    () => ({
      openFile: openFileViewer,
      registerNavigationGuard,
      guardFileNavigation,
      openGithubTab,
      showPullRequests,
      showsPullRequestTabs,
      openFolder: showFilesPanel ? openFolderInFiles : undefined,
      isChangedPath,
      conversationId,
      workspaceRoot,
      workspaceHome,
      sessionHostId: activeSession?.hostId ?? null,
      viewingFilePath: !tabsSidebar ? selectedFilePath : undefined,
    }),
    [
      openFileViewer,
      registerNavigationGuard,
      guardFileNavigation,
      openGithubTab,
      showPullRequests,
      showsPullRequestTabs,
      showFilesPanel,
      openFolderInFiles,
      isChangedPath,
      conversationId,
      workspaceRoot,
      workspaceHome,
      activeSession?.hostId,
      tabsSidebar,
      selectedFilePath,
    ],
  );

  // Context for descendants — ChatPage's ConnectionIndicator reads
  // this to render the inline Chat/Terminal segmented pill. `setView`
  // routes through the same `setPanelInitialKey` setter as the rail,
  // so all surfaces share one source of truth.
  const setView = useCallback(
    (view: "chat" | "terminal") => {
      if (view === "chat") {
        setPanelInitialKey(null);
        return;
      }
      if (agentTerminal === null) {
        if (terminalFirst) setPanelInitialKey(PANEL_NO_TERMINAL_KEY);
        return;
      }
      // The pill targets only the agent's REPL/vendor pane. A user shell may
      // be the only cached terminal briefly, but it belongs in the workspace
      // rail and must never become the main Terminal view.
      setPanelInitialKey(terminalTabKey(agentTerminal));
    },
    [terminalFirst, agentTerminal, setPanelInitialKey],
  );

  // Shells do not make the Terminal-view toggle available: that control owns
  // only the session's agent REPL/vendor pane.
  const terminalsAvailable = agentTerminal !== null;
  // Single pill-facing "loading" signal: the PTY is not ready, but is coming up —
  // either the runner is launching/relaunching (liveness `starting`, known the
  // instant a message is sent) or it's up and auto-creating the PTY
  // (`terminalPending`). Idle stopped sessions are neither → no spinner.
  // Suppressed once the session has failed AND no send is in flight: a runner
  // that crashed before connecting (`runner_failed_to_start`), or a host that
  // refused the launch (`harness_not_configured`), sits in the `starting` grace
  // window but can never come up — so drop the spinner and let the error banner
  // stand alone. A runner *disconnect* also marks the session failed, though,
  // and that status lingers until the relaunched runner pushes a fresh edge —
  // so an in-flight send (`chatStatus === "streaming"`, which is what upgrades
  // liveness to `starting`) overrides the suppression: the host is relaunching
  // the runner right now and the user must see the spinner, not a silent gap.
  // If the relaunch fails, the fresh `session.status: failed` edge settles the
  // local send lifecycle back to `idle` and the suppression re-engages.
  // `sessionStatus` (declared above) is set by both the live
  // `session.status:failed` push and the snapshot reload.
  // A host switch tears down the old runner, which can push a lingering
  // `failed` before the new one connects — so a just-requested launch lifts
  // the failed-suppression exactly like an in-flight send does.
  const launchPending =
    runnerLaunchedAt !== null && Date.now() - runnerLaunchedAt < STARTING_GRACE_S * 1000;
  // A managed sandbox can take minutes to come up, past every grace here; until
  // `ready` its session has no runner, so only the launch status says it is coming.
  const sandboxStatus = useChatStore((s) => s.sandboxStatus);
  const sandboxLaunching = sandboxStatus !== null && sandboxStatus.stage !== "failed";
  // Until the liveness row or session snapshot hydrates, a brand-new
  // session is indistinguishable from a stopped one — treat the unobserved
  // window as starting so the stopped UI can't flash during startup.
  const livenessRowPending = shellRotated
    ? shellConv === null &&
      shellSession === null &&
      (conversationsLoading || rotatedShellSessionLoading)
    : activeConv === null && activeSession === null && (conversationsLoading || sessionLoading);
  // The runner can register online before its auto-created PTY reaches the
  // inventory; hold startup through that gap inside the cold-boot grace. A
  // PTY seen for THIS conversation and then removed is a stop, not a gap.
  const createdAtS = (shellRotated ? rotatedShellLivenessRow : livenessRow)?.created_at;
  const hadPtyForConvRef = useRef<string | null>(null);
  useEffect(() => {
    if (agentTerminal) hadPtyForConvRef.current = shellSessionId ?? null;
  }, [shellSessionId, agentTerminal]);
  const freshOnlineGrace =
    terminalFirst &&
    shellLiveness.kind === "online" &&
    hadPtyForConvRef.current !== (shellSessionId ?? null) &&
    typeof createdAtS === "number" &&
    createdAtS > 0 &&
    Date.now() / 1000 - createdAtS < STARTING_GRACE_S;
  // A native sub-agent mirror — a codex `/side` side chat, or a sub-agent codex
  // spawned — is a thread inside the parent's CLI and never gets a terminal of
  // its own, so this spinner would spin forever instead of resolving.
  const isNativeSubagentMirror =
    nativeCodingAgentForSubagentWrapper(shellLabels[WRAPPER_LABEL_KEY]) !== undefined;
  const terminalStartingUp =
    !isNativeSubagentMirror &&
    !terminalsAvailable &&
    (sessionStatus !== "failed" || chatStatus === "streaming" || launchPending) &&
    (livenessRowPending ||
      launchPending ||
      sandboxLaunching ||
      // terminal_pending is the runner's own "creating the PTY" signal,
      // accurate in the snapshot after a reload; gate on an alive-ish
      // liveness so a stale flag from a dead runner can't pin the spinner.
      ((terminalPending || shellSession?.terminalPending === true) &&
        (shellLiveness.kind === "online" ||
          shellLiveness.kind === "starting" ||
          shellLiveness.kind === "unknown")) ||
      // A send in flight is this client (re)launching the runner now.
      (chatStatus === "streaming" && shellLiveness.kind !== "online") ||
      freshOnlineGrace);
  // A rail-opened shell (any open terminal key other than the agent's
  // own terminal) takes over the main view chrome-free:
  // ViewModeToggle hides the header Chat/Terminal switcher while this
  // is true, and MainTerminalView renders the shell with its own close
  // affordance. The PANEL_NO_TERMINAL_KEY sentinel ("") is falsy, so
  // "open with no target" keeps the switcher.
  const isShellView = terminalFirst && !!panelInitialKey && !isAgentTerminalKey(panelInitialKey);
  // With floating panes a split on screen draws cards of its own, so the session's column is no
  // card then; marking it "terminal" takes the chat card's styling off, as the Terminal view's does.
  const panesDrawCards = floatingPanesShown && panesView && splitOnScreen;
  let mainColumnView: "chat" | "terminal" | undefined;
  if (columnConversationId) mainColumnView = panesDrawCards ? "terminal" : "chat";
  // The column's session's own labels and view, also while a warm switch is pending.
  const columnPending = columnConversationId !== conversationId;
  const columnTerminalFirst = columnPending
    ? { ...header.activeConv?.labels, ...header.activeSession?.labels }["omnigent.ui"] ===
      "terminal"
    : terminalFirst;
  // A terminal-first chat's card has a row of its own, which takes the Chat/Terminal switch
  // wherever the cards float. A sidebar shell in the main view has no switch to hold.
  const chatPaneStrip =
    floatingPanesShown &&
    !!columnConversationId &&
    columnTerminalFirst &&
    !(isShellView && !columnPending) &&
    !panesDrawCards;
  const shellViewTargetAvailable =
    isShellView && terminals.some((terminal) => terminalTabKey(terminal) === panelInitialKey);

  // If an explicit user shell disappears, close its inline view. On phones
  // the final user shell returns to the previous workspace drawer.
  // The agent-terminal view is different — it remains selectable when
  // the runner is offline and owns the resume affordance shown in that state.
  // Edge-triggered + startingUp-guarded so a shell relaunch isn't yanked.
  const lastVisibleShellRef = useRef<{
    conversationId: string | undefined;
    key: string | null;
  } | null>(null);
  useEffect(() => {
    const previous = lastVisibleShellRef.current;
    lastVisibleShellRef.current = shellViewTargetAvailable
      ? { conversationId: shellSessionId, key: panelInitialKey }
      : null;
    if (
      terminalFirst &&
      panelOpen &&
      isShellView &&
      previous !== null &&
      previous.conversationId === shellSessionId &&
      previous.key === panelInitialKey &&
      !shellViewTargetAvailable &&
      !terminalStartingUp
    ) {
      setPanelInitialKey(null);
      if (mobileViewport && openTerminals.length === 0) restoreMobileWorkspaceAfterLastTab();
    }
  }, [
    shellSessionId,
    panelInitialKey,
    terminalFirst,
    panelOpen,
    isShellView,
    shellViewTargetAvailable,
    terminalStartingUp,
    setPanelInitialKey,
    mobileViewport,
    openTerminals.length,
    restoreMobileWorkspaceAfterLastTab,
  ]);

  const terminalFirstContextValue = useMemo<TerminalFirstContextValue>(
    () => ({
      isClaudeNative,
      isNativeWrapper,
      isTerminalFirst: terminalFirst,
      isShellView,
      view: panelOpen ? "terminal" : "chat",
      terminalViewKey: panelInitialKey,
      setView,
      terminalsAvailable,
      terminalStartingUp,
    }),
    [
      isClaudeNative,
      isNativeWrapper,
      terminalFirst,
      isShellView,
      panelOpen,
      panelInitialKey,
      setView,
      terminalsAvailable,
      terminalStartingUp,
    ],
  );

  // Opener for the fork/clone dialog, shared by the header menu and descendants
  // through ForkDialogContext's per-message "Fork from here" action.
  const forkDialogContextValue = useMemo<ForkDialogContextValue>(
    () => ({
      currentSessionId: serverConversationId ?? null,
      canFork: header.canFork,
      disabledReason: forkDisabledReason,
      openForkDialog: (opts) => {
        const sourceSessionId =
          opts?.sourceSessionId && opts.sourceSessionId !== serverConversationId
            ? opts.sourceSessionId
            : null;
        // A scoped source resolves its own restrictions in the form, independently
        // of the session currently displayed by the shell.
        if (forkDisabledReason && !sourceSessionId) return;
        const sourceState = sourceSessionId
          ? queryClient.getQueryState(["session", sourceSessionId])
          : undefined;
        if (sourceSessionId && sourceState?.status === "error" && sourceState.data === undefined) {
          void queryClient.resetQueries({ queryKey: ["session", sourceSessionId], exact: true });
        }
        setForkSourceSessionId(sourceSessionId);
        setForkHostSessionId(sourceSessionId ? (serverConversationId ?? null) : null);
        setForkUpToResponseId(opts?.upToResponseId ?? null);
        setForkWorkspaceRecovery(opts?.workspaceRecovery ?? false);
        setForkOpen(true);
      },
    }),
    [header.canFork, forkDisabledReason, queryClient, serverConversationId],
  );
  const workspacePanelVisible = Boolean(
    conversationId &&
    hasRailContent &&
    rightPanelOpen &&
    (terminalFirst || !panelOpen) &&
    !executionLogsOpen &&
    !filesPanelOpen &&
    !archivePanelOpen,
  );
  // Desktop window follows right-panel content transitions (fit / release), coalesced to
  // one message per frame and skipped when unchanged. Drags, resizes, sidebar toggles, push
  // panels, full screen, Settings, Canvas, and pending sessions hold the window as-is.
  const inlinePanelWindowNeedRef = useRef(inlinePanelWindowNeed);
  inlinePanelWindowNeedRef.current = inlinePanelWindowNeed;
  const [windowFitSettingVersion, setWindowFitSettingVersion] = useState(0);
  useEffect(() => {
    return subscribeWidenWindowForRightSidebarChange(() => {
      setWindowFitSettingVersion((v) => v + 1);
    });
  }, []);
  const canFitWindow = Boolean(
    workspacePanelVisible &&
    wideEpisode &&
    railContent?.ownerId === conversationId &&
    !mobileViewport &&
    !rightPanelMaximized &&
    !canvasMode &&
    !pendingConversation &&
    !inSettings,
  );
  const shouldReleaseWindow =
    !conversationId ||
    ((!rightPanelOpen || (workspacePanelVisible && railContent !== null && !wideEpisode)) &&
      !mobileViewport &&
      !rightPanelMaximized &&
      !canvasMode &&
      !pendingConversation &&
      !inSettings &&
      (terminalFirst || !panelOpen) &&
      !executionLogsOpen &&
      !filesPanelOpen &&
      !archivePanelOpen);
  const windowFitTransitionKey = canFitWindow
    ? `${windowFitSettingVersion}|${conversationId}|wide|${inlinePanelMinWidth}|${inlinePanelChatReserveWidthPx}|${collapseForWideContent}`
    : shouldReleaseWindow
      ? `release|${windowFitSettingVersion}|${conversationId ?? ""}`
      : "hidden";
  useLayoutEffect(() => {
    const hasFit = supportsFitWindowToRightSidebar();
    if (!hasFit && !supportsWidenWindowForRightSidebar()) return;
    if (windowFitTransitionKey === "hidden") {
      if (hasFit) cancelPendingRightSidebarFit(true);
      return;
    }
    const isRelease = windowFitTransitionKey.startsWith("release|");
    const frame = requestAnimationFrame(() => {
      const animate = wideLayoutCanAnimate();
      if (isRelease) {
        if (hasFit) releaseWindowFromRightSidebar(animate);
        else reportRightSidebarVisibility(false, 0, animate);
        return;
      }
      const need = inlinePanelWindowNeedRef.current;
      const shortfall = need - window.innerWidth;
      if (shortfall <= 0) {
        if (hasFit) cancelPendingRightSidebarFit();
        return;
      }
      if (hasFit) fitWindowToRightSidebar(need, { growOnly: true, animate });
      else reportRightSidebarVisibility(true, shortfall, animate);
    });
    return () => cancelAnimationFrame(frame);
  }, [windowFitTransitionKey, wideLayoutCanAnimate]);
  // ⇧⌘F and its ⌘K row: a hidden workspace opens straight into full screen.
  const toggleWorkspaceFullScreen = useCallback(() => {
    if (!workspacePanelVisible) {
      revealRightPanel();
      if (!rightPanelMaximized) toggleRightPanelMaximized();
      return;
    }
    toggleRightPanelMaximized();
  }, [workspacePanelVisible, revealRightPanel, rightPanelMaximized, toggleRightPanelMaximized]);
  // Only the tabs sidebar fills the window; a phone shows the workspace as its own screen, and
  // a grid route has its own rail.
  const workspaceCanFillWindow =
    tabsSidebar && !!conversationId && hasRailContent && !gridRoute && !mobileViewport;
  useWorkspaceFullScreenCommand({
    conversationId: conversationId ?? null,
    fullScreen: workspaceCanFillWindow ? rightPanelMaximized && workspacePanelVisible : null,
    toggle: toggleWorkspaceFullScreen,
  });
  // WIP(session_overview): docks beside chat when a wide window leaves the right side
  // free; otherwise it opens as a popover from the header cost.
  const sessionOverviewEnabled =
    serverConversationId !== undefined && isFeatureEnabled(serverInfo, "session_overview");
  const wideViewport = useIsWideViewport();
  const sessionOverviewDocked =
    wideViewport &&
    !workspacePanelVisible &&
    !panelOpen &&
    !executionLogsOpen &&
    !filesPanelOpen &&
    !canvasMode;
  const [sessionOverviewDockedOpen, setSessionOverviewDockedOpen] = useDockedOverviewOpen();
  const [sessionOverviewOverlayOpen, setSessionOverviewOverlayOpen] = useState(false);
  const sessionOverviewOpen =
    sessionOverviewEnabled &&
    (sessionOverviewDocked ? sessionOverviewDockedOpen : sessionOverviewOverlayOpen);
  const setSessionOverviewOpen = sessionOverviewDocked
    ? setSessionOverviewDockedOpen
    : setSessionOverviewOverlayOpen;
  // One card for both placements; only one of them mounts it at a time.
  const sessionOverviewCard = (
    <SessionOverview
      onClose={() => setSessionOverviewOpen(false)}
      changesSessionId={showFilesPanel ? serverConversationId : undefined}
    />
  );
  useEffect(() => {
    if (!workspacePanelVisible || !focusWorkspaceTabsOnOpenRef.current) return;
    focusWorkspaceTabsOnOpenRef.current = false;
    focusWorkspaceTabs();
  }, [workspacePanelVisible, focusWorkspaceTabs]);

  return (
    <AppShellRootProviders
      command={{
        session: commandSession,
        view: commandView,
        workspaceTab: workspacePanelVisible ? rightRailTab : null,
        filePath: selectedFilePath,
      }}
      fileViewer={fileViewerContextValue}
    >
      <AppShellListObservers conversationId={conversationId} />
      {/* Covers the page until the user chooses to stay in the browser. */}
      {handedOverConversation && <DesktopAppHandoffPage conversationId={handedOverConversation} />}
      {/* One for the whole window, so a grid of sidebars runs each request once. */}
      {/* A host that breaks only disables the file actions. */}
      {tabsSidebar && (
        <RenderErrorBoundary name="file actions" fallback={null}>
          <Suspense fallback={null}>
            <LazyFileActionHost />
          </Suspense>
        </RenderErrorBoundary>
      )}
      {/* Runs links asked for from chat PR link menus, even after the menu closes. */}
      {pullRequestsV2 && <PullRequestLinkHost />}
      {/* Mounted only for a tabs sidebar session, so without the flag nothing runs. */}
      {tabsSidebar && serverConversationId && (
        <Suspense fallback={null}>
          <LazyShowAllPullRequestsCommand
            sessionId={serverConversationId}
            pullRequestsAvailable={railTabsAvailable.github}
            showAll={() => openGithubTab()}
          />
        </Suspense>
      )}
      {/* The finder serves every window with the tabs sidebar, at any width: Go to File and Search
        Text for its session, Sessions on any page. Its code, with the preview's editor, loads only
        then. */}
      {tabsSidebar && (
        <Suspense fallback={null}>
          <LazyGoToFileHost
            key={serverConversationId ?? "no-session"}
            // Files and Text only where the session's files can be browsed; Sessions always.
            sessionId={showFilesPanel ? (serverConversationId ?? null) : null}
            openFile={openFileViewer}
            showTextSearch={() => showTabsPage("content-search")}
            textSearch={railTabsAvailable["content-search"]}
          />
        </Suspense>
      )}
      <TerminalFirstContextProvider value={terminalFirstContextValue}>
        <ForkDialogContextProvider value={forkDialogContextValue}>
          {/* `app-shell` paints the shared canvas behind the sidebar and
        workspace surfaces (see index.css).

        The frameless-window CSS in index.css is scoped by data-electron-mac
        on <html> (set at boot): the macOS Electron shell hides the native
        title bar (titleBarStyle "hiddenInset"), so the web layer drops the
        sidebar below the traffic lights and supplies a drag strip in the
        freed space. */}
          <div
            className="app-shell relative flex h-dvh overflow-x-clip bg-sidebar text-foreground"
            style={
              {
                "--app-sidebar-width": `${sidebarOpen ? sidebarWidth : 0}px`,
              } as CSSProperties
            }
            // Reflect the docked sidebar's open state so CSS can drop the
            // traffic-light clearance on surfaces the sidebar covers (see the
            // maximized workspace rail's tab strip in index.css): with the
            // sidebar open over the window corner there are no lights to clear.
            data-sidebar-open={sidebarOpen ? "true" : undefined}
            data-wide-panel-motion={wideMotion}
            data-floating-panes={floatingPanes ? "" : undefined}
            data-ios-native={isIOSShell() ? "true" : undefined}
            data-android-native={isAndroidShell() ? "true" : undefined}
            data-native-mobile-header={nativeMobileHeaderMode}
          >
            {/* Frameless-window titlebar stand-in (macOS Electron only): the
          sidebar's electron top margin (see index.css) frees this strip of
          canvas for the traffic lights, and the strip is the window's one
          drag surface — content below and right stays fully clickable. */}
            {isMacElectronShell() && <div className="electron-drag-strip" aria-hidden="true" />}
            {/* macOS shell: the toggle and Back/Forward stay fixed beside the traffic
          lights. Search joins them when collapsed; Settings is in the profile footer. */}
            {/* Hidden on /settings: the settings nav replaces the session list
          INSIDE the sidebar, and its "Back" row is the only way out. Leaving a
          collapse toggle up here would let the user hide the one exit and strand
          themselves on the settings page (the row exists but is clipped and
          inert). So on /settings the sidebar is pinned open — see
          forceSidebarOpenInSettings — and these controls step aside rather than
          offer an action that would break the page. */}
            {isMacElectronShell() && !inSettings && (
              <div className="electron-sidebar-header-actions">
                <SidebarHeaderActions
                  // Real docked state — NOT `|| sidebarPeek`. During a peek the
                  // sidebar isn't pinned open, and `onToggle` below pins it open
                  // (the else branch, since sidebarOpen is false), so the button
                  // must read "Open" and expand. Counting peek as expanded made
                  // it show "Collapse" while a click actually expanded — the
                  // icon/tooltip lied until the sidebar was really open.
                  expanded={sidebarOpen}
                  showSearch={!sidebarOpen}
                  onOpenSearch={handleOpenSearch}
                  onToggle={() => {
                    cancelTitleBarPeek();
                    // Mirrors the ⌘⌥[ hotkey: a peeking sidebar counts as open,
                    // so toggling from peek pins it open rather than collapsing.
                    if (sidebarOpen) {
                      setSidebarOpenFromControl(false);
                    } else {
                      setSidebarOpenFromControl(true);
                    }
                    setSidebarPeek(false);
                  }}
                  showSettings={false}
                  // Dwell-to-peek moves here with the button: on mac this cluster
                  // replaces ChatHeader's collapsed-state toggle, which is where
                  // peek was armed, so without this the affordance would vanish.
                  // Only meaningful while collapsed — peeking or open, there is
                  // nothing to peek at.
                  onTogglePointerEnter={sidebarOpen || sidebarPeek ? undefined : armTitleBarPeek}
                  onTogglePointerDown={cancelTitleBarPeek}
                  onTogglePointerLeave={cancelTitleBarPeek}
                />
              </div>
            )}
            {/* The server picker is NOT here: it lives at the bottom of the
          sidebar (SidebarServerPicker). This strip is shared with the chat
          header — which is taller and also anchored at top-0 — so a centered
          "<thread> — <host>" label here collided with the header's action
          cluster on a narrow window. The strip stays pure drag surface. */}
            <Sidebar
              open={sidebarOpen || (mobileViewport && taskBoardSidebar)}
              replaceOverlayOnNavigate={mobileViewport && taskBoardSidebar}
              onOpen={handleSidebarOpen}
              peek={sidebarPeek}
              dragProgress={sidebarDragProgress}
              onClose={handleSidebarClose}
              onOpenSearch={handleOpenSearch}
            />

            {/* Content region (everything right of the sidebar): a relative
          flex row holding the chat+workspace group and the push panels
          as siblings. */}
            <GridWorkspace
              active={canvasMode}
              conversationId={conversationId}
              minConversationWidth={workspacePanelVisible ? preferredConversationWidth : undefined}
              onCanvasWidthChange={setCanvasReservedWidth}
              onOpenSidebar={sidebarOpen ? undefined : handleSidebarOpen}
            >
              {/* Chat + workspace group. The full-width header overlay is
            scoped to this group, so it spans the chat *and* the right
            workspace card but never reaches over the push panels (which
            render their own top chrome as siblings outside the group).
            Hidden on desktop when the TerminalsPanel push panel takes
            over — *except* in terminal-first sessions, where the terminal
            renders inline in main (via MainTerminalView) and the
            workspace card stays visible alongside. */}
              <div
                data-workspace-panel-resizing={inlinePanelResizing || undefined}
                data-workspace-panel-animate={rightPanelVisibilityAnimating || undefined}
                // A session's chat floats as one pane; the panes view floats its own cards.
                data-main-view={mainColumnView}
                className={cn(
                  "relative flex min-h-0 min-w-0 flex-1",
                  panelOpen && !terminalFirst && "md:hidden",
                )}
                style={
                  {
                    // Only an inline rail takes room beside the header; below md it's a drawer.
                    "--workspace-panel-offset":
                      workspacePanelVisible && !mobileViewport ? `${inlinePanelWidth}px` : "0px",
                    "--omnigent-header-height": headerClearanceHidden ? "0px" : undefined,
                  } as CSSProperties
                }
              >
                {!extensionOwnsHeader && (
                  <ChatHeader
                    sessionOverviewControl={
                      sessionOverviewEnabled && (
                        <SessionCostButton
                          docked={sessionOverviewDocked}
                          open={sessionOverviewOpen}
                          onOpenChange={setSessionOverviewOpen}
                        >
                          {sessionOverviewCard}
                        </SessionCostButton>
                      )
                    }
                    // Real docked state — deliberately NOT `|| sidebarPeek`. Peek
                    // is a transient card floating over the collapsed layout (the
                    // docked sidebar stays w-0), so the header must keep its
                    // collapsed left slot. Treating peek as open relaid it out —
                    // the toggle unmounted and the breadcrumb slid left into its
                    // spot — shifting the title sideways the instant the peek card
                    // appeared. Left collapsed, the breadcrumb stays put beneath
                    // the floating card (and in the title-bar strip on mac).
                    sidebarOpen={sidebarOpen}
                    settingsMode={inSettings}
                    onOpenSidebar={handleSidebarOpen}
                    isChildSession={header.isChildSession}
                    subAgentName={header.activeSession?.subAgentName ?? null}
                    childSession={childBreadcrumbSession}
                    childCwd={childBreadcrumbCwd}
                    conversationId={headerConversationId}
                    workspaceConversationId={columnConversationId ?? null}
                    // The switch reads the routed session's view, so it waits for the route.
                    viewToggleHidden={columnPending}
                    workingDirectory={
                      header.activeSession?.workspace ?? header.activeConv?.workspace
                    }
                    permissionLevel={header.permissionLevel}
                    actionConversation={header.actionConversation}
                    conversationTitle={header.conversationTitle}
                    projectName={header.projectName}
                    projectIcon={header.projectIcon}
                    titleLinkTo={header.titleLinkTo}
                    pageTitle={
                      projectHomeName !== null ? (
                        <ProjectHomeTitle projectName={projectHomeName} />
                      ) : undefined
                    }
                    pageActions={
                      projectHomeName !== null ? (
                        <ProjectHomeHeaderActions projectName={projectHomeName} />
                      ) : undefined
                    }
                    boundAgent={header.boundAgent}
                    wrapperLabel={header.wrapperLabel}
                    canShare={header.canShare}
                    canFork={header.canFork}
                    forkDisabledReason={header.forkDisabledReason}
                    shareDisabled={header.shareDisabled}
                    shareDisabledReason={header.shareDisabledReason}
                    onShare={() => {
                      setSharedFilePath(undefined);
                      setSharedConversationId(header.serverConversationId ?? null);
                      setShareOpen(true);
                    }}
                    onFork={() => {
                      forkDialogContextValue.openForkDialog({
                        sourceSessionId: header.serverConversationId,
                      });
                      setForkHostSessionId(header.activeSession?.parentSessionId ?? null);
                    }}
                    hasAgentInfo={header.hasAgentInfo}
                    onAgentInfo={() => setAgentInfoOpen(true)}
                    showPeerMessages={showPeerMessages}
                    onPeerMessages={() => setPeerMessagesOpen(true)}
                    hasHeaderMenu={header.hasHeaderMenu}
                    showFilesPanel={showFilesPanel}
                    hasRailContent={hasRailContent}
                    rightPanelOpen={rightPanelOpen}
                    onToggleRightPanel={toggleRightPanel}
                    // The floating tabs sidebar collapses from its own corner button, where the toggle sits.
                    rightPanelCollapsesItself={rightPanelCollapsesItself({
                      floatingPanesShown,
                      tabsSidebar,
                      tabsInDrawer,
                      rightPanelOpen,
                      railWidth: inlinePanelWidth,
                      controlsWidth: railControlsWidth,
                    })}
                    pending={isTempConvId(headerConversationId)}
                    archived={Boolean(
                      header.activeSession?.archived || header.activeConv?.archived,
                    )}
                    startupHold={header.activeSession?.startupHold ?? null}
                    mobileMenu={{
                      fileViewerOpen,
                      panelOpen,
                      terminalFirst,
                      executionLogsOpen,
                      filesPanelOpen,
                      archivePanelOpen,
                      subagentsPanelOpen,
                      shellsPanelOpen,
                      githubPanelOpen,
                      tasksPanelOpen,
                      contentSearchPanelOpen,
                      sideChatsPanelOpen,
                      showSideChats: showSideChats || hasSideChatTabs,
                      hideTerminalsTab,
                      // Mobile: reachable when a shell exists OR the agent
                      // declares shell access (so the drawer's "+ New shell" row
                      // can create the first one). Desktop rail tab stays gated
                      // on an existing shell (railTabsAvailable.terminals).
                      showShellsTab:
                        !hideTerminalsTab && (openTerminals.length > 0 || agentSupportsShells),
                      terminalsLength: openTerminals.length,
                      debugMode,
                      changedCount,
                      subagentsWorking,
                      agentCount,
                      // With the tabs, each entry opens the Workspace drawer on its page.
                      onOpenFiles: tabsSidebar ? () => showTabsPage("files") : openFilesPanel,
                      onOpenChanges: tabsSidebar ? () => showTabsPage("changes") : openChangesPanel,
                      onOpenShells: tabsSidebar ? () => showTabsTabOf("terminal") : openShellsPanel,
                      onOpenSubagents: tabsSidebar
                        ? () => showTabsPage("subagents")
                        : openSubagentsPanel,
                      onOpenGithub: tabsSidebar ? () => showTabsPage("github") : openGithubPanel,
                      onOpenArchive: openArchivePanel,
                      showTasks: railTabsAvailable.tasks,
                      onOpenTasks: tabsSidebar ? () => showTabsPage("tasks") : openTasksPanel,
                      showContentSearch: railTabsAvailable["content-search"],
                      onOpenContentSearch: tabsSidebar
                        ? () => showTabsPage("content-search")
                        : openContentSearchPanel,
                      onOpenSideChats: tabsSidebar
                        ? () => showTabsTabOf("chat")
                        : openSideChatsPanel,
                      spaces: mobileSpaceItems,
                      onOpenMainExecutionLog: openMainExecutionLog,
                    }}
                  />
                )}
                <GridSessionMain
                  className="relative flex min-h-0 min-w-0 flex-1 flex-col"
                  data-flyout-boundary=""
                  data-shell-header={extensionOwnsHeader ? "hidden" : "visible"}
                  data-session-id={columnConversationId}
                  data-chat-pane-strip={chatPaneStrip ? "" : undefined}
                  data-chat-pane-strip-over-chat={chatPaneStrip && !panelOpen ? "" : undefined}
                >
                  {chatPaneStrip && columnConversationId && (
                    <ChatPaneStrip conversationId={columnConversationId} overChat={!panelOpen} />
                  )}
                  <SubagentPanelOpenerContext.Provider value={openSubagentInPanel}>
                    <RenderErrorBoundary name="this page" resetKey={location.pathname}>
                      <ShellCommandContext.Provider value={shellCommandAction}>
                        {/* A lazy page loading its chunk must not suspend the whole shell. */}
                        <Suspense fallback={<PaneLoading />}>
                          {discussionId && serverConversationId ? (
                            <div className="flex min-h-0 flex-1 flex-col pt-[calc(var(--omnigent-header-height)+var(--omnigent-inset-top))] pb-[var(--omnigent-inset-bottom)]">
                              <DiscussionView
                                key={discussionId}
                                id={discussionId}
                                session={serverConversationId}
                                canEdit={permissionLevel == null || permissionLevel >= 2}
                              />
                            </div>
                          ) : (
                            <>
                              {focusLabel && <HeldMessageBanner label={focusLabel} />}
                              <Outlet />
                            </>
                          )}
                        </Suspense>
                      </ShellCommandContext.Provider>
                    </RenderErrorBoundary>
                  </SubagentPanelOpenerContext.Provider>
                </GridSessionMain>

                {sessionOverviewOpen && sessionOverviewDocked && (
                  <aside
                    aria-label="Session overview"
                    className="flex w-64 shrink-0 flex-col overflow-y-auto px-2 pb-3 pt-12"
                  >
                    {sessionOverviewCard}
                  </aside>
                )}

                {/* Debug-mode execution-logs rail — desktop only, hidden when a
              push panel is open (the panel itself becomes the focus). Only
              rendered in debug mode so the column doesn't occupy space in
              normal use. */}
                {serverConversationId && debugMode && !panelOpen && !executionLogsOpen && (
                  <div className="hidden md:flex md:flex-col md:w-56 md:shrink-0 md:border-l md:border-border md:overflow-y-auto md:px-2 md:pb-2 md:pt-12 md:gap-2">
                    <SessionRail
                      conversationId={serverConversationId}
                      onExpandExecutionLogs={openExecutionLogsPanel}
                      suppressed={false}
                    />
                  </div>
                )}

                {/* Right workspace card — gated on conversationId (panels have
              no workspace to read without a session), default-open,
              hidden when any push panel takes the right side, *except* in
              terminal-first sessions where the terminal renders inline
              (not as a push panel) and the card should remain visible
              alongside it. Also gated on the rail having at least one
              available tab — otherwise the card renders as an empty white
              rectangle (e.g. a no-filesystem agent with no terminals).
              Sits inside the group so the header overlay spans it; the
              push panels below sit outside the group. */}
                {conversationId && workspacePanelMounted && tabsSidebar && (
                  // One host for the rail and the narrow drawer, so a resize moves it with its drafts.
                  <ResponsiveViewerSlot
                    mobile={mobileViewport}
                    mobileTarget={tabsDrawerTarget}
                    layout="contents"
                    keepsScroll
                  >
                    <Suspense fallback={null}>
                      <LazyWorkspaceTabsHost
                        placement={tabsInDrawer ? "drawer" : "rail"}
                        conversationId={conversationId}
                        terminalSessionId={shellSessionId}
                        terminalInventoryPending={shellRoutePending}
                        pending={pendingConversation}
                        browserActive={browserActive}
                        width={inlinePanelWidth}
                        inert={
                          tabsInDrawer
                            ? !tabsDrawerOpen
                            : !workspacePanelVisible || inlinePanelWidth === 0
                        }
                        open={tabsInDrawer ? tabsDrawerOpen : workspacePanelVisible}
                        masked={
                          workspacePanelMasked &&
                          (tabsInDrawer ? tabsDrawerOpen : workspacePanelVisible)
                        }
                        resizing={inlinePanelResizing}
                        onContentChange={handleRailContentChange}
                        animateVisibility={rightPanelVisibilityAnimating}
                        handleProps={inlinePanelHandleProps}
                        tabListRef={workspaceTabListRef}
                        showFilesPanel={showFilesPanel}
                        showGithubTab={railTabsAvailable.github}
                        showTasksTab={railTabsAvailable.tasks}
                        showContentSearch={railTabsAvailable["content-search"]}
                        showBrowserTab={railTabsAvailable.browser}
                        onReveal={revealRightPanel}
                        // The drawer's own Close puts it away.
                        onHide={!tabsInDrawer && rightPanelOpen ? toggleRightPanel : undefined}
                        changedCount={changedCount}
                        changedFiles={changedFiles}
                        subagentsWorking={subagentsWorking}
                        agentCount={agentCount}
                        rootSessionId={rootSessionId}
                        terminals={terminals}
                        // Until the session's labels load, its agent's own terminal can pass for a shell.
                        terminalKeys={
                          shellConv != null || shellSession != null ? openTerminals : null
                        }
                        appPaneAgentKey={
                          terminalFirst && agentTerminal ? terminalTabKey(agentTerminal) : null
                        }
                        autoFocusTerminalKey={
                          autoFocusTerminalRef.current?.conversationId === conversationId
                            ? autoFocusTerminalRef.current.key
                            : null
                        }
                        openTerminalTab={openTerminalTab}
                        maximized={rightPanelMaximized}
                        onToggleMaximized={toggleRightPanelMaximized}
                        permissionLevel={permissionLevel}
                        terminalPermissionLevel={shellRoutePending ? null : shellPermissionLevel}
                        filesPanelSort={filesPanelSort}
                        onSortChange={handleFilesSortChange}
                        filesPanelShowHidden={filesPanelShowHidden}
                        onShowHiddenChange={setFilesPanelShowHidden}
                        liveness={liveness}
                        terminalLiveness={shellLiveness}
                        onShellCreateStart={markShellCreateStarted}
                        onShellCreateFailed={clearShellCreatePending}
                        subagentPanelOpener={openSubagentInPanel}
                      />
                    </Suspense>
                  </ResponsiveViewerSlot>
                )}
                {conversationId && workspacePanelMounted && !tabsSidebar && (
                  <WorkspacePanel
                    conversationId={conversationId}
                    terminalSessionId={shellSessionId}
                    pending={pendingConversation}
                    archiveInitialProject={header.projectName}
                    archiveInitialHostId={livenessRow?.host_id}
                    browserActive={browserActive}
                    width={inlinePanelWidth}
                    inert={!workspacePanelVisible || inlinePanelWidth === 0}
                    open={workspacePanelVisible}
                    masked={workspacePanelMasked && workspacePanelVisible}
                    resizing={inlinePanelResizing}
                    animateVisibility={rightPanelVisibilityAnimating}
                    handleProps={inlinePanelHandleProps}
                    rightRailTab={rightRailTab}
                    tabListRef={workspaceTabListRef}
                    onRightRailTabChange={handleRightRailTabChange}
                    openPanels={openPanels}
                    onClosePanel={closeWorkspacePanel}
                    showFilesPanel={showFilesPanel}
                    showGithubTab={railTabsAvailable.github}
                    showTasksTab={railTabsAvailable.tasks}
                    showContentSearch={railTabsAvailable["content-search"]}
                    showBrowserTab={railTabsAvailable.browser}
                    onBrowserTabOpened={revealRightPanel}
                    onTabShortcut={handleWorkspaceTabShortcut}
                    onReveal={revealRightPanel}
                    changedCount={changedCount}
                    subagentsWorking={subagentsWorking}
                    agentCount={agentCount}
                    rootSessionId={rootSessionId}
                    selectedFilePath={selectedFilePath}
                    filePosition={filePosition}
                    mobileFileTarget={mobileFileTarget}
                    onMobileFileClose={closeFileViewer}
                    openFiles={openFiles}
                    openFileViewer={openFileViewer}
                    onCloseFile={closeFile}
                    onShowScopeView={closeFileViewerToScope}
                    onCommentsOpenChange={setFileViewerCommentsOpen}
                    fileMinimumWidth={fileMinimumWidth}
                    onShareFile={shareFile}
                    shareDisabledReason={header.shareDisabledReason}
                    openTerminalTab={openTerminalTab}
                    openTerminals={openTerminals}
                    selectedTerminalKey={selectedTerminalKey}
                    autoFocusSelectedTerminal={
                      autoFocusTerminalRef.current !== null &&
                      autoFocusTerminalRef.current.conversationId === conversationId &&
                      autoFocusTerminalRef.current.key === selectedTerminalKey
                    }
                    closingTerminalKeys={closingTerminalKeys}
                    onCloseTerminal={requestCloseTerminal}
                    onCloseTerminals={requestCloseTerminals}
                    maximized={rightPanelMaximized}
                    onToggleMaximized={toggleRightPanelMaximized}
                    onMaximizeKeepingSidebar={maximizeRightPanelKeepingSidebar}
                    sidebarOpen={sidebarOpen}
                    onOpenSidebar={handleSidebarOpen}
                    permissionLevel={permissionLevel}
                    terminalPermissionLevel={shellRoutePending ? null : shellPermissionLevel}
                    filesPanelSort={filesPanelSort}
                    onSortChange={handleFilesSortChange}
                    filesPanelShowHidden={filesPanelShowHidden}
                    onShowHiddenChange={setFilesPanelShowHidden}
                    liveness={liveness}
                    terminalLiveness={shellLiveness}
                    onShellCreateStart={markShellCreateStarted}
                    onShellCreateFailed={clearShellCreatePending}
                    mobileSideChatsOpen={sideChatsPanelOpen}
                    onMobileSideChatsOpenChange={setSideChatsPanelOpen}
                    onHasSideChatTabsChange={setHasSideChatTabs}
                    subagentPanelOpener={openSubagentInPanel}
                    onContentChange={handleRailContentChange}
                  />
                )}
                {(goalFrameState === "active" || goalFrameState === "paused") && (
                  <div
                    aria-hidden="true"
                    data-testid="session-goal-frame"
                    data-goal-state={goalFrameState}
                    className={cn(
                      "pointer-events-none absolute inset-y-0 left-0 z-50 ring-2 ring-inset",
                      goalFrameState === "active" && "ring-status-green/80",
                      goalFrameState === "paused" && "ring-status-yellow/80",
                    )}
                    style={{ right: "var(--workspace-panel-offset)" }}
                  />
                )}
                {/* The space a New session starts from, beside its composer. */}
                <SpaceNewSessionPanel
                  active={!conversationId}
                  sidebarOpen={sidebarOpen}
                  onOpenSidebar={handleSidebarOpen}
                  onSidebarOpenChange={setSidebarOpen}
                />
              </div>

              {conversationId && workspacePanelMounted && tabsSidebar && mobileViewport && (
                // The narrow layout's Workspace drawer, where the one tabs host moves; kept
                // mounted so its shells and pages stay live.
                <MobilePanelDrawer
                  open={tabsDrawerOpen}
                  title="Workspace"
                  onClose={() => setTabsDrawerOpen(false)}
                  testId="workspace-tabs-drawer"
                  keepMounted
                >
                  <div ref={setTabsDrawerTarget} className="contents" />
                </MobilePanelDrawer>
              )}
              <AppShellWorkspacePanels
                conversationId={conversationId}
                terminalSessionId={shellSessionId}
                terminalFirst={terminalFirst}
                panelOpen={panelOpen}
                panelInitialKey={panelInitialKey}
                setPanelInitialKey={setPanelInitialKey}
                permissionLevel={permissionLevel}
                terminalPermissionLevel={shellRoutePending ? null : shellPermissionLevel}
                terminalLiveness={shellLiveness}
                executionLogsOpen={executionLogsOpen}
                executionLogsKey={executionLogsKey}
                setExecutionLogsKey={setExecutionLogsKey}
                showFilesPanel={showFilesPanel}
                filesPanelOpen={filesPanelOpen}
                setFilesPanelOpen={setFilesPanelOpen}
                openFileViewer={openFileViewer}
                filesDrawerFlatView={filesDrawerFlatView}
                filesPanelShowHidden={filesPanelShowHidden}
                setFilesPanelShowHidden={setFilesPanelShowHidden}
                filesPanelSort={filesPanelSort}
                handleFilesSortChange={handleFilesSortChange}
                rootSessionId={rootSessionId}
                subagentsPanelOpen={subagentsPanelOpen}
                setSubagentsPanelOpen={setSubagentsPanelOpen}
                archivePanelOpen={archivePanelOpen}
                setArchivePanelOpen={setArchivePanelOpen}
                shellsPanelOpen={shellsPanelOpen}
                setShellsPanelOpen={setShellsPanelOpen}
                openTerminalsPanel={openTerminalsPanel}
                githubPanelOpen={githubPanelOpen}
                setGithubPanelOpen={setGithubPanelOpen}
                tasksPanelOpen={tasksPanelOpen}
                setTasksPanelOpen={setTasksPanelOpen}
                mobileViewport={mobileViewport}
                railTabsAvailable={railTabsAvailable}
                contentSearchPanelOpen={contentSearchPanelOpen}
                setContentSearchPanelOpen={setContentSearchPanelOpen}
                openContentSearchResult={openContentSearchResult}
                setMobileFileTarget={setMobileFileTarget}
              />
            </GridWorkspace>
          </div>
          {sharedConversationId && (
            <PermissionsModal
              key={`${sharedConversationId}:${sharedFilePath ?? ""}`}
              sessionId={sharedConversationId}
              filePath={sharedFilePath}
              workspace={sharedSession?.workspace ?? sharedConv?.workspace}
              open={shareOpen}
              onOpenChange={setShareOpen}
            />
          )}
          {conversationId && showPeerMessages && (
            <PeerHeldPanel
              sessionId={conversationId}
              open={peerMessagesOpen}
              onOpenChange={setPeerMessagesOpen}
            />
          )}
          {effectiveForkSourceSessionId && forkSourceReady && (
            <ForkSessionDialog
              // Remount per source so source-derived form defaults reset when
              // a side-chat bubble opens the app-wide dialog.
              key={`fork-session-dialog-${effectiveForkSourceSessionId}-${forkWorkspaceRecovery}`}
              sourceSessionId={effectiveForkSourceSessionId}
              sourceTitle={forkSourceSession?.title}
              sourceWorkspace={
                effectiveWorktree(forkSourceSession ?? {}) ??
                (forkSourceSessionId
                  ? (effectiveWorktree(forkHostSession ?? {}) ??
                    effectiveWorktree(forkHostConv ?? {}))
                  : effectiveWorktree(parentConv ?? {}))
              }
              sourceHostId={
                forkSourceSession?.hostId ??
                (forkSourceSessionId
                  ? (forkHostSession?.hostId ?? forkHostConv?.host_id)
                  : parentConv?.host_id)
              }
              sourceGitBranch={forkSourceSession?.gitBranch}
              upToResponseId={forkUpToResponseId}
              workspaceRecovery={forkWorkspaceRecovery}
              open={forkOpen}
              onOpenChange={(open) => {
                setForkOpen(open);
                // A later opener replaces the source; only truncation must
                // clear immediately so Clone never forks partial history.
                if (!open) {
                  setForkUpToResponseId(null);
                  setForkWorkspaceRecovery(false);
                }
              }}
            />
          )}
          <CloseShellDialog
            open={terminalPendingClose !== null}
            shellCount={terminalPendingClose?.keys.length}
            shellLabel={(() => {
              if (terminalPendingClose?.keys.length !== 1) return null;
              const info = terminals.find(
                (t) => terminalTabKey(t) === terminalPendingClose.keys[0],
              );
              if (!info) return null;
              return terminalDisplayLabel(info);
            })()}
            busy={closeShell.pending?.busy}
            onConfirm={closeShell.confirm}
            onCancel={closeShell.cancel}
          />
          <CloseWindowDialog
            prompt={closeWindowPrompt}
            onConfirm={() => {
              setCloseWindowPrompt(null);
              void closeDesktopWindow();
            }}
            onCancel={() => setCloseWindowPrompt(null)}
          />
          <QuitDialog
            prompt={quitPrompt}
            onConfirm={(dontAskAgain) => {
              setQuitPrompt(null);
              void confirmDesktopQuit(dontAskAgain);
            }}
            onCancel={() => setQuitPrompt(null)}
          />
          {/* Agent tools & policies — the mobile counterpart of the desktop
        AgentInfoButton popover, opened from the header's three-dot menu. */}
          {header.hasAgentInfo && (
            <Dialog open={agentInfoOpen} onOpenChange={setAgentInfoOpen}>
              <DialogContent className="max-h-[85vh] overflow-y-auto">
                <DialogHeader>
                  <DialogTitle>Agent</DialogTitle>
                  <DialogDescription className="sr-only">
                    Tools and policies configured for the active agent.
                  </DialogDescription>
                </DialogHeader>
                <AgentInfoContent
                  agent={header.boundAgent}
                  sessionId={headerConversationId}
                  permissionLevel={header.permissionLevel}
                />
              </DialogContent>
            </Dialog>
          )}

          <AppShellOverlays
            isEmbedded={isEmbedded}
            serverInfo={serverInfo}
            sessionSearch={sessionSearch}
            commandPaletteOpen={commandPaletteOpen}
            setCommandPaletteOpen={setCommandPaletteOpen}
            toggleLeftSidebar={paletteToggleLeftSidebar}
            toggleRightPanel={paletteToggleRightPanel}
            goToSession={handleGoToSession}
            gridRoute={gridRoute}
            serverConversationId={serverConversationId}
            updateOverlayHeight={updateOverlayHeight}
          />
          <WorkspaceFileFinder
            sessionId={serverConversationId ?? null}
            available={showFilesPanel}
            openFile={openFileViewer}
            selectedFilePath={selectedFilePath}
            onBeforeOpen={() => setCommandPaletteOpen(false)}
            onTextSearch={() => {
              if (tabsModeRef.current) showTabsPage("content-search");
              else if (classicDrawers()) openContentSearchPanel();
              else {
                selectRightRailTab("content-search");
                setRightPanelOpenImmediately(true);
              }
            }}
          />
          {/* ⌘K's Mark all as read and Resume sandbox, with the label and action their own
              surfaces use. */}
          {isFeatureEnabled(serverInfo, "quick_pick_palette") && (
            <>
              <MarkAllReadPaletteCommand />
              <ResumeSandboxPaletteCommand />
            </>
          )}
        </ForkDialogContextProvider>
      </TerminalFirstContextProvider>
    </AppShellRootProviders>
  );
}

/**
 * The shell's effects that need every loaded row. A child, so a row update
 * re-renders it instead of the whole shell.
 */
function AppShellListObservers({ conversationId }: { conversationId: string | undefined }) {
  const { data: conversationsData } = useLoadedConversations();
  // Mirror muted projects into the store that notifications and rows read.
  useSyncMutedProjects();
  // Surface sessions needing attention as OS notifications + a dock badge.
  // Mounted here (inside the Router) so it can navigate on click and knows
  // the active conversation id, which suppresses the notification/badge for
  // the session the user is actively viewing.
  useIdleNotifications(conversationId);
  // Seed the per-user read-state (unread/seen) mirror from the conversation
  // list, so the sidebar dots reflect what the user did on any device.
  // `undefined` while the query is still loading (vs `[]` for a loaded-but-
  // empty list) so the seed — and the `hydrated` gate it flips — waits for
  // the real read-state, not the transient empty list on a deep-link/reload.
  const allConversations = useMemo(
    () => conversationsData?.pages.flatMap((p) => p.data),
    [conversationsData],
  );
  useSeedReadState(allConversations);
  return null;
}

/**
 * Initial sidebar open state — open on desktop, closed on mobile and in a
 * popped-out session window, which shows just its session. SSR-safe (returns
 * false when window is undefined). The threshold is Tailwind's `md` breakpoint,
 * used in the Sidebar's responsive classes.
 */
function initialSidebarOpen(): boolean {
  if (typeof window === "undefined") return false;
  return isDesktopLayout() && !isSessionWindow();
}

/** Pure next-state calculation for closing one open file tab. */
function closeFileTabTransition(
  openFiles: readonly string[],
  activeFile: string | null,
  closingPath: string,
): {
  changed: boolean;
  openFiles: string[];
  selectedFilePath: string | null;
  closedLastActive: boolean;
  switchedNeighbor: string | null;
} {
  const idx = openFiles.indexOf(closingPath);
  if (idx === -1) {
    return {
      changed: false,
      openFiles: [...openFiles],
      selectedFilePath: activeFile,
      closedLastActive: false,
      switchedNeighbor: null,
    };
  }
  const next = openFiles.filter((path) => path !== closingPath);
  if (activeFile !== closingPath) {
    return {
      changed: true,
      openFiles: next,
      selectedFilePath: activeFile,
      closedLastActive: false,
      switchedNeighbor: null,
    };
  }
  if (next.length === 0) {
    return {
      changed: true,
      openFiles: next,
      selectedFilePath: null,
      closedLastActive: true,
      switchedNeighbor: null,
    };
  }
  const neighbor = next[idx - 1] ?? next[idx] ?? next[0];
  return {
    changed: true,
    openFiles: next,
    selectedFilePath: neighbor,
    closedLastActive: false,
    switchedNeighbor: neighbor,
  };
}

/** Track files opened during the active mobile viewing chain without leaking hidden desktop tabs. */
function pushMobileFileStack(stack: readonly string[], path: string, reset: boolean): string[] {
  if (reset) return [path];
  return [...stack.filter((entry) => entry !== path), path];
}

/** Pure next-state calculation for closing the active file on mobile. */
function closeMobileFileTransition(
  openFiles: readonly string[],
  mobileStack: readonly string[],
  activeFile: string,
): {
  openFiles: string[];
  mobileStack: string[];
  nextFile: string | null;
} {
  const nextOpenFiles = openFiles.filter((path) => path !== activeFile);
  const remainingStack = mobileStack.filter(
    (path) => path !== activeFile && nextOpenFiles.includes(path),
  );
  return {
    openFiles: nextOpenFiles,
    mobileStack: remainingStack,
    nextFile: remainingStack.at(-1) ?? null,
  };
}
