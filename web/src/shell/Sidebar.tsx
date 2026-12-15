import { AgentBadge } from "@/components/AgentBadge";
import { t as usageText } from "@/pages/usageBoard/usageText";
import { WorktreeStatusMark } from "@/components/WorktreeStatusMark";
import { WORKTREE_LIST_POLL_MS, worktreeStatusQueryKey } from "@/hooks/useWorktreeStatus";
import { copyText } from "@/lib/clipboard";
import { AGENT_TEMPLATE_LABEL } from "@/lib/customAgentsApi";
import { HistoryIndicators } from "./HistoryIndicators";
import {
  useNestedSessionDrafts,
  withNestedSessionDrafts,
  removeNestedSessionDraft,
  discardNestedSessionDraft,
  nestedSessionSidebarKey,
} from "@/lib/nestedSessionDrafts";
import {
  heldFolderRows,
  orderSessionFamilies,
  isIndentedSibling,
  isSessionPinned,
  sessionFamilyGroups,
} from "@/lib/sessionFamilies";
import { filterSessionScope } from "@/lib/sessionVisibility";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  forkSourceRegistrations,
  hasPendingForkSources,
  subscribeForkSources,
  takeListedForkSources,
} from "@/lib/forkSources";
import { useGridSessions } from "@/grid/GridSessionsContext";
import { GridSidebar } from "@/grid/GridWorkspace";
import { GridDropTargets, SPLIT_EDGES, type GridDropTarget } from "@/grid/GridDropTargets";
import { gridSessionIds, splitGrid } from "@/grid/gridLayout";
import { getCurrentUserId } from "@/lib/identity";
import { stripBasePath, withBasePath } from "@/lib/basePath";
import { sessionIdAtPath } from "@/lib/sessionRoutes";
import { switchSessionBeforeNavigate } from "@/lib/warmSessionSwitch";
import { PinCapacityContext, SidebarConfigContext } from "@/lib/sidebarConfig";
import {
  useProjectFolderCollapse,
  useProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import { useSessionRowQuickActions } from "@/lib/sessionRowQuickActionsPreferences";
import { offersAnyHarness, useCuratedOutHarnesses } from "@/hooks/useCuratedOutHarnesses";
import { useInertRef } from "@/hooks/useInertRef";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useMenuGuardedTooltip } from "@/hooks/useMenuGuardedTooltip";
import { useSidebarDisplayPagination } from "@/hooks/useSidebarDisplayPagination";
import { useSidebarWorkingIds } from "@/hooks/useSidebarWorkingIds";
import { useSidebarData, useSidebarView, type SidebarListQuery } from "@/hooks/useSidebarData";
import { useArchivedSessions } from "@/hooks/useScopeCache";
import { InfiniteScrollSentinel, type AutoLoadBudget } from "@/components/InfiniteScrollSentinel";
import {
  type ComponentType,
  type CSSProperties,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  type RefObject,
  createContext,
  type ContextType,
  Fragment,
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { createPortal } from "react-dom";
import {
  ActivityIcon,
  AppWindowIcon,
  ArchiveIcon,
  ArrowUpDownIcon,
  ArchiveRestoreIcon,
  BellIcon,
  BellOffIcon,
  BotIcon,
  CheckIcon as CheckMarkIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  ClockIcon,
  ClockPlusIcon,
  CircleAlertIcon,
  CircleStopIcon,
  CopyIcon,
  CornerDownRightIcon,
  FolderGit2Icon,
  FolderIcon,
  FolderInputIcon,
  FolderMinusIcon,
  FolderOpenIcon,
  GaugeIcon,
  PanelsTopLeftIcon,
  GitBranchIcon,
  GitForkIcon,
  GitPullRequestIcon,
  InboxIcon,
  ListChecksIcon,
  ListChevronsDownUpIcon,
  ListChevronsUpDownIcon,
  ListFilterIcon,
  LaptopIcon,
  LayoutDashboardIcon,
  Loader2Icon,
  MailIcon,
  MailOpenIcon,
  MessageCircleCheckIcon,
  MessageCircleDashedIcon,
  MessageCirclePlusIcon,
  Maximize2Icon,
  Minimize2Icon,
  MoreHorizontalIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  PlayIcon,
  PlusIcon,
  SearchIcon,
  Settings2Icon,
  ShareIcon,
  SmilePlusIcon,
  SquareIcon,
  SquareCheckIcon,
  Trash2Icon,
  UserRoundIcon,
  UsersIcon,
  WalletIcon,
  WorkflowIcon,
  XIcon,
  type LucideIcon,
} from "lucide-react";
import {
  DndContext,
  KeyboardSensor,
  type KeyboardSensorOptions,
  DragOverlay,
  type DragEndEvent,
  type DragStartEvent,
  MeasuringStrategy,
  type Modifier,
  MouseSensor,
  closestCenter,
  pointerWithin,
  TouchSensor,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  verticalListSortingStrategy,
  useSortable,
} from "@dnd-kit/sortable";
import { useProjectOrder, useSaveProjectOrder } from "@/hooks/useProjectOrder";
import {
  useIsMutating,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { listProjects, ProjectMembersNotMovedError } from "@/lib/projectsApi";
import { PIN_WRITE_MUTATION_KEY } from "@/lib/sessionListCache";
import {
  canFlagUnread,
  isConversationMuted,
  isInMutedProject,
  isSessionMuted,
  showsUnreadFor,
  useMutedProjects,
} from "@/lib/sessionMute";
import {
  Link,
  ScopedStableNavigation,
  useLocation,
  useNavigate,
  useParams,
  useRebasePath,
} from "@/lib/routing";
import { SidebarHeaderActions, SidebarSearchButton } from "./SidebarHeaderActions";
import omnigentWordmark from "@/assets/omnigent-wordmark.svg";
import { Button } from "@/components/ui/button";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuLabel,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  type Conversation,
  type PinnedConversationsResult,
  useArchiveConversation,
  useBulkArchiveConversations,
  useBulkDeleteConversations,
  useBulkMoveToProject,
  useProjects,
  useProjectSessions,
  useMoveToProject,
  useMoveToNest,
  useSessionSearch,
  useDeleteProject,
  useRenameProject,
  useProjectConfig,
  useUpdateProjectConfig,
  PROJECT_LABEL_KEY,
  PINNED_CONVERSATIONS_KEY,
  useTogglePinnedConversation,
  useReorderPinnedConversations,
  useSetConversationMuted,
  setConversationPinned,
  useRenameConversation,
  useAutomationsEnabled,
} from "@/hooks/useConversations";
import { fetchConversationById, useOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { useHosts, type Host } from "@/hooks/useHosts";
import { bulkCommentsDeleteLine } from "@/lib/comments";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  isFeatureEnabled,
  isSingleUserMode,
  taskBoardAvailable,
  taskBoardNativeAttentionAvailable,
  usageBoardAvailable,
  SHARING_OFF_REASON,
} from "@/lib/capabilities";
import { useProjectKanbanEnabled } from "@/lib/projectKanbanPreferences";
import { useBranding } from "@/lib/branding";
import { relativeTime } from "@/lib/relativeTime";
import { showToast } from "@/components/ui/toast";
import { showArchiveUndoToast } from "./archiveUndoToast";
import {
  type ProjectExpansionCommand,
  type ProjectExpansionId,
  type ProjectMoveDestination,
  type ProjectOrderingFacts,
  type ProjectSortChoice,
  type ProjectSortOrder,
  PROJECT_MOVE_DESTINATIONS,
  PROJECT_MOVE_MENU_LABELS,
} from "./projectCommands/ordering";
import { usePublishProjectOrdering } from "./projectCommands/projectOrderingStore";
import { usePinOrderPaletteCommands } from "./PinOrder";
import { useSidebarNavCommands, useSidebarNavDestinations } from "./sidebarNavCommands";
import {
  projectListControls,
  SELECT_SESSIONS,
  type SelectionScope,
  selectSessionsEntry,
  sidebarEntryPaletteCommands,
} from "./sidebarEntryCommands";
import {
  useQuickPickPaletteCommands,
  useQuickPickPaletteEnabled,
} from "./screenCommands/useQuickPickPaletteCommands";
import {
  GROUPING_LABELS,
  ORDERING_LABELS,
  SHOW_LABELS,
  sidebarFilters,
  sidebarViewChoices,
  sidebarViewCommands,
} from "./sidebarViewCommands";
import { unpinWithUndo } from "./unpinUndoToast";
import { useArchivePrompt } from "./ArchivePrompt";
import type { ArchiveWorktreeMode } from "@/lib/archiveWorktreePreferences";
import { WorktreeDetailsDialog } from "@/components/WorktreeDetailsDialog";
import { SessionActionsProvider, useSessionActions } from "./useSessionActions";
import {
  useBulkSessionPaletteCommands,
  useSessionSelectionPaletteCommands,
} from "./sessionCommands/useBulkSessionPaletteCommands";
import { nestDestinations, nestLabel } from "./nestDestinations";
import { ProjectSettingsDialog } from "./ProjectSettingsDialog";
import { ArchiveProjectDialog, restoreProjectWithNotice } from "@/components/ArchiveProjectDialog";
import { consumeProjectRename, useProjectActionStore } from "./projectCommands/projectActionStore";
import { ProjectRowIcon } from "./ProjectPicker";
import { ProjectIconPicker } from "@/components/ProjectIconPicker";
import {
  BackgroundActivityBadge,
  ColdIdleDot,
  GoalActivityBadge,
  SessionStateBadge,
} from "@/components/SessionStateBadge";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useActiveRootSessionId } from "@/hooks/useSession";
import { ProjectIconGlyph } from "@/lib/tablerIcon";
import { useSessionNavigationPreferences } from "@/hooks/useSessionNavigationPreferences";
import { t as taskBoardText } from "@/pages/taskBoard/taskBoardText";
import { TaskBoardNavBadge } from "@/pages/taskBoard/TaskAttentionGlyphs";
import { useNewSessionTarget } from "@/hooks/useNewSessionTarget";
import {
  newSessionRoute,
  newSessionTargetLabel,
  type NewSessionTarget,
} from "@/lib/newSessionTarget";
import { stateAsOf } from "@/hooks/useSessionPullRequests";
import { isSessionStoppable } from "@/lib/sessionStop";
import { ApiError, retrySession } from "@/lib/sessionsApi";
import { effectiveWorktree } from "@/lib/types";
import { SidebarEditRow } from "./SidebarEditRow";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { isInClosedSidebar, registerSidebarRename } from "./sidebarRename";
import { hasSessionDraft, useHasSessionDraft, useSessionDraftIds } from "@/lib/sessionDrafts";
import { useOptimisticTitle } from "@/lib/optimisticTitles";
import {
  getConversationForegroundStatus,
  withUnreadState,
  type SessionState,
} from "@/hooks/useSessionState";
import { useLatestSessionErrors, useSessionBadgeStates } from "@/hooks/useSessionBadgeStates";
import { rowMark, type RowMark } from "@/lib/rowMark";
import { useSoundAlertPreferences } from "@/hooks/useSoundAlertPreferences";
import { readSoundAlertPreferences, writeSoundAlertPreferences } from "@/lib/soundAlertPreferences";
import { SoundAlertsLockedHint } from "@/components/SoundAlertSettings";
import { useChatStore } from "@/store/chatStore";
import {
  isConversationUnseen,
  isExplicitlyUnread,
  markConversationsSeen,
  markConversationRead,
  markConversationUnread,
  useConversationReadState,
  useReadStateSnapshot,
  useUnseenTick,
} from "@/hooks/useUnseenConversations";
import { collectUnreadInboxItems } from "@/lib/inbox";
import { cn } from "@/lib/utils";
import { useFloatingPanes } from "@/shell/useFloatingPanes";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { isDesktopLayout, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOpenSessionWindow } from "@/hooks/useOpenSessionWindow";
import { isOwnSessionWindow } from "@/lib/sessionWindow";
import {
  isSideBySideSidebarViewport,
  useIsSideBySideSidebarViewport,
} from "@/hooks/useIsSideBySideSidebarViewport";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { useSidebarSwipeToClose } from "@/hooks/useSidebarSwipeToClose";
import { useSidebarSwipeToOpen } from "@/hooks/useSidebarSwipeToOpen";
import { useResizableSidebar } from "@/hooks/useResizableSidebar";
import { useSessionSwitchHotkey } from "@/hooks/useSessionSwitchHotkey";
import { usePinnedSessionHotkeys } from "@/hooks/usePinnedSessionHotkeys";
import { useSessionPollingHotkeys } from "@/hooks/useSessionPollingHotkeys";
import { SESSION_HOTKEY_DIGITS } from "@/hooks/useSessionNumberHotkeys";
import { usePublishSidebarSessionOrder } from "@/hooks/useSidebarSessionOrder";
import {
  leavingSessionOfOpenView,
  leaveSessionView,
  navigateAfterArchiving,
  newSessionPathFor,
} from "./sessionCommands/archiveNavigation";
import { useCommandHoldStore, useCommandHoldTracking } from "@/hooks/useCommandHold";
import { type DesktopCommand, useAvailableDesktopCommands } from "@/lib/desktopCommands";
import {
  isAndroidShell,
  isElectronShell,
  isIOSShell,
  isMacElectronShell,
} from "@/lib/nativeBridge";
import { isCurrentServerLocal } from "@/lib/serverOrigin";
import { isTextEntry } from "@/lib/hotkeys";
import {
  type SessionFilter,
  readSessionFilter,
  writeSessionFilter,
} from "@/lib/sessionFilterPreferences";
import {
  SIDEBAR_GROUPINGS,
  SIDEBAR_SHOW_FIELDS,
  sidebarBaseOrdering,
  type SidebarGrouping,
  type SidebarOrdering,
  type SidebarShowField,
  type SidebarViewPreferences,
} from "@/lib/sidebarViewPreferences";
import { ExtensionPrimaryNavigation } from "@/extensions/ExtensionPrimaryNavigation";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import { useSystemStatusSummary, type SystemStatusLevel } from "@/hooks/useSystemStatus";
import { SpaceSidebarNav, useFullScreenSpaceId } from "@/spaces/ui/SpaceSidebarNav";
import { useViewerId } from "@/hooks/useViewerId";
import { useSidebarLayout } from "@/hooks/useSidebarLayout";
import { useRecentSessions, RecentSessionsUnavailableError } from "@/hooks/useRecentSessions";
import {
  DEFAULT_OTHER_PROJECTS_SECTION_ID,
  favoritesRows,
  insertSection,
  moveSection,
  newSectionId,
  removeFavorite,
  sectionOfProject,
  splitFavoritesReorder,
  type FavoriteRef,
  type SidebarLayout,
  type SidebarSectionDef,
} from "@/lib/sidebarLayout";
import {
  addProjectToFavoritesWithPromotion,
  moveProjectToSectionWithPromotion,
  MoveProjectToSectionMenu,
  NewSectionFallback,
  sectionOrderId,
  SidebarLayoutContext,
  SidebarSection,
  SectionBody,
  useSidebarLayoutContext,
} from "./SidebarSection";
import { useExtensions } from "@/extensions/ExtensionProvider";
import { extensionPathParts, resolveExtensionPageFromPath } from "@/extensions/catalog";
import { NewProjectButton } from "./NewProjectButton";
import { SessionImportStatus } from "./SessionImportStatus";
import { useSessionImportStore } from "@/store/sessionImport";
import { useSettingsRoute, useTrackSettingsReturn } from "./settingsNav";
import { SettingsSidebar } from "./settingsSearch/SettingsSidebar";
import {
  type ActiveChatOverride,
  clearLegacyPinnedConversationIds,
  COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
  computeNextActiveOverride,
  conversationDisplayLabel,
  dedupeConversationsById,
  EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
  groupConversations,
  MAX_STORED_COLLAPSED_SESSION_FAMILIES,
  moveCustomOrder,
  placeForksBelowSources,
  orderByPinnedTimestamp,
  appendPinWrites,
  pinOrderWrites,
  type PinOrderWrite,
  readCollapsedSidebarSectionIds,
  isPinOrderUnit,
  readPinnedConversationIds,
  resolveSidebarDrop,
  type SidebarDropTarget,
  writeCollapsedSidebarSectionIds,
  sortConversations,
  startCustomOrder,
  STATUS_BUCKETS,
  type StatusBucket,
  statusBucket,
  DATE_BUCKETS,
  dateBucket,
  writeLegacyPinnedConversationIds,
  isOwnedByViewer,
  isSharedAutomationRun,
  sessionBelongsToProject,
  sessionInSidebarFolder,
  sessionsListAcceptsDrop,
  UNTITLED_CONVERSATION_LABEL,
  withAutomationFolder,
} from "./sidebarNav";
import { CREATED_BY_SESSION_LABEL_KEY, useSessionCreator } from "./CreatedBySession";
import { SidebarServerPicker } from "./SidebarServerPicker";
import { isRowFullyVisible } from "./sidebarRowVisibility";
import { useHarnessLabels } from "@/lib/agentLabels";
import { nativeCodingAgentForSession } from "@/lib/nativeCodingAgents";
import { usePullRequestInfo } from "@/hooks/usePullRequests";
import {
  getPullRequestStatus,
  hasNewerPullRequestLifecycle,
  pullRequestStatusPresentation,
  type PullRequestStatusSummary,
} from "@/lib/pullRequestStatus";
import {
  SessionHarnessIcon,
  sessionLocationLabel,
  sessionLocationTitle,
  sessionRepoName,
  SessionUpdatedLabel,
  useSessionBranch,
  useSessionEnvironment,
} from "./sessionRowMeta";
import { useHostAlias } from "@/hooks/useHostAliases";
import { AutomationSourcesDeleteNotice } from "@/components/scheduled/AutomationSourceDeleteNotice";
import {
  canCreateAutomationFromSession,
  automationDeletedWith,
  useDeleteSourceAutomations,
} from "@/lib/automationFromSession";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import {
  SIDEBAR_ROW,
  SIDEBAR_ROW_MOBILE_INSET,
  SIDEBAR_HOVER_HIGHLIGHT,
  SIDEBAR_ACTIVE_HIGHLIGHT,
  SIDEBAR_GRID_MEMBER_HIGHLIGHT,
  SIDEBAR_GRID_SELECTED_RING,
  SIDEBAR_OPEN_MENU_HIGHLIGHT,
  SIDEBAR_FAMILY_LINE,
} from "./sidebarStyles";
import { isCanvasPathname } from "@/canvas/canvasNavigation";
import { projectHomePath, projectNameFromHomePath } from "@/projectHome/projectHomeNavigation";
import { getEmbedRoot } from "../lib/host";
import { canCreateProject, projectsMatching } from "./projectChoices";
import {
  useShortcutHint,
  ARCHIVE_SESSION_KEYS,
  CompactShortcutKeys,
  FORK_SESSION_KEYS,
  PIN_SESSION_KEYS,
  sessionNumberAriaShortcut,
  sessionNumberShortcutKeys,
} from "@/components/KeyboardShortcut";

// Positioning for a row's trailing session-state badge. Anchored at the row's
// trailing icon edge in every viewport: on desktop it fades on hover so the pin
// + kebab take its place; on mobile those controls are gone, so the badge holds
// that edge. A held pinned-row shortcut hint fades it the same way.
const SESSION_STATE_SLOT_CLASS =
  "-translate-y-1/2 pointer-events-none absolute flex h-5 items-center transition-opacity md:group-hover:opacity-0 md:group-has-[:focus-visible]:opacity-0 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-0 group-has-[[data-session-shortcut-hint]]:opacity-0";

function isPlainNavigationClick(event: MouseEvent<HTMLAnchorElement>): boolean {
  return (
    !event.defaultPrevented &&
    event.button === 0 &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.shiftKey &&
    !event.altKey
  );
}

// Small markers (running/starting/unseen dot, or the draft pencil when there's
// no session state) get a fixed size-6 centered box so their glyph lands 16px
// from the right edge — lining up vertically with the desktop kebab and the
// size-6 section-header icons above (the marker column) in every viewport. The
// "awaiting" pill keeps its natural width — a fixed box would clip its "Needs
// response" label.
function isDotMarker(state: SessionState | null): boolean {
  return state === null || state.kind !== "awaiting";
}
const SESSION_STATE_DOT_SLOT_CLASS = "w-6 justify-center";

// Per trailing slot: the title's right reserve, and with the w-6 shared icon,
// a wider reserve plus the icon offset that sits it just left of the slot.
const TRAILING_SLOT_LAYOUT = {
  awaiting: { reserve: "pr-29", sharedReserve: "pr-36", sharedIcon: "right-29" },
  marker: { reserve: "pr-8", sharedReserve: "pr-14", sharedIcon: "right-8" },
  updated: { reserve: "pr-11", sharedReserve: "pr-18", sharedIcon: "right-11" },
  none: { reserve: "pr-2", sharedReserve: "pr-8", sharedIcon: "right-1" },
} as const;

function trailingSlotKind(
  state: SessionState | null,
  hasSessionIndicator: boolean,
  showUpdated: boolean,
): keyof typeof TRAILING_SLOT_LAYOUT {
  if (state?.kind === "awaiting") return "awaiting";
  if (hasSessionIndicator) return "marker";
  if (showUpdated) return "updated";
  return "none";
}

const DROP_TARGET_HIGHLIGHT = SIDEBAR_ACTIVE_HIGHLIGHT;

// Stable sensor options keep dnd-kit from rerendering every row on list updates.

const SCROLLBAR_HIDE_DELAY_MS = 700;

// Maps a first-class project id → its name, provided once at the list level so
// each row resolves its ``project_id`` to a folder name without its own
// ``useProjects()`` subscription. Keeps row renders O(1) and avoids spinning up
// a query observer per row (which would also re-run on every project mutation).
const ProjectNamesContext = createContext<Map<string, string>>(new Map());
// Maps a first-class project id → its chosen emoji icon (only projects that
// have one), sharing the same list-level lookup as the names map so a row can
// surface the real project glyph in the pinned flyout without its own query.
const ProjectIconsContext = createContext<Map<string, string>>(new Map());
const HostsByIdContext = createContext<ReadonlyMap<string, Host>>(new Map());
// The filter menu's "Show" toggles: which optional metadata each row renders.
const SidebarShowContext = createContext<readonly SidebarShowField[]>([]);
// The project folder a row is listed in, if any. A row filed there sits under the
// folder's name; another owner's run placed in the automation folder isn't filed there.
const EnclosingProjectFolderContext = createContext<{ id: string | null; name: string } | null>(
  null,
);
// Row-invariant values resolved once at the list owner and shared, so a row
// doesn't run `useIsMobileViewport` (a matchMedia-on-every-render store) or
// `useViewerId` (an identity-resolve effect) per instance.
const IsMobileContext = createContext<boolean>(false);
const ViewerIdContext = createContext<string | null>(null);
// The viewer /v1/me resolved. Leave revokes this id, never one inferred from rows.
const ResolvedViewerIdContext = createContext<string | null>(null);
const ServerInfoContext = createContext<ReturnType<typeof useServerInfo>>("loading");
const RowActivationContext = createContext<
  (id: string, event: MouseEvent<HTMLAnchorElement>, href: string, suppressScroll?: boolean) => void
>(() => {});
// Session id activated by a top-area click (Recent / Pinned) whose active-row
// reveal scroll and folder auto-expand are suppressed for that selection.
const SuppressedScrollIdContext = createContext<RefObject<string | null>>({ current: null });
// True while a pin, unpin, or reorder is saving; pin controls are disabled then.
const PinSavingContext = createContext(false);
// Defers per-row worktree-status polling until the active session has painted.
const SidebarWorktreeStatusEnabledContext = createContext(true);
// Set only around the Pinned section, so its rows become drag-to-reorder targets.
// `draggingId` is the session being dragged; `overId` the row it's over, and
// `below` whether the pointer is in that row's lower half.
const PinOrderContext = createContext<{
  ids: string[];
  draggingId: string | null;
  overId: string | null;
  below: boolean;
} | null>(null);
// Rows report an in-progress inline-rename edit here so ConversationList can
// hold the sort order for the edit's whole duration — the pointer often
// leaves the list while typing, and a reorder then would shuffle rows around
// the open input (and can even blur it mid-edit, committing a half-typed
// title). See the order-freeze block in ConversationList.
const RowEditHoldContext = createContext<(id: string, editing: boolean) => void>(() => {});
const NestMoveContext = createContext<{
  destinations: Conversation[];
  move: (id: string, destination: Conversation | null) => void;
  canJoin: boolean;
  saving: boolean;
} | null>(null);
// Moves a session into another row's slot in the Custom order (row menu Move up/down).
const SessionReorderContext = createContext<(fromId: string, toId: string) => void>(() => {});

// Stable callback identity that always runs the latest `fn` — keeps the row
// handlers from changing on every Sidebar render and defeating the row memo.
function useStableCallback<A extends unknown[], R>(fn: (...args: A) => R): (...args: A) => R {
  const ref = useRef(fn);
  ref.current = fn;
  return useCallback((...args: A) => ref.current(...args), []);
}

// Keep the previous array while a recompute holds the same elements, so a
// context value derived from it doesn't change on unrelated row updates.
function useStableArray<T>(next: T[]): T[] {
  const ref = useRef(next);
  const previous = ref.current;
  if (
    previous !== next &&
    (previous.length !== next.length || next.some((item, index) => item !== previous[index]))
  ) {
    ref.current = next;
  }
  return ref.current;
}

function SidebarRowDataProvider({
  projectNamesById,
  projectIconsById,
  hostsById,
  show,
  isMobile,
  viewerId,
  resolvedViewerId,
  serverInfo,
  onActivate,
  suppressedScrollIdRef,
  onReorder,
  nestMoves,
  worktreeStatusEnabled,
  children,
}: {
  projectNamesById: Map<string, string>;
  projectIconsById: Map<string, string>;
  hostsById: ReadonlyMap<string, Host>;
  show: readonly SidebarShowField[];
  isMobile: boolean;
  viewerId: string | null;
  resolvedViewerId: string | null;
  serverInfo: ReturnType<typeof useServerInfo>;
  onActivate: ContextType<typeof RowActivationContext>;
  suppressedScrollIdRef: RefObject<string | null>;
  onReorder: (fromId: string, toId: string) => void;
  nestMoves: ContextType<typeof NestMoveContext>;
  worktreeStatusEnabled: boolean;
  children: ReactNode;
}) {
  return (
    <ProjectNamesContext.Provider value={projectNamesById}>
      <ProjectIconsContext.Provider value={projectIconsById}>
        <HostsByIdContext.Provider value={hostsById}>
          <SidebarShowContext.Provider value={show}>
            <IsMobileContext.Provider value={isMobile}>
              <ViewerIdContext.Provider value={viewerId}>
                <ServerInfoContext.Provider value={serverInfo}>
                  <RowActivationContext.Provider value={onActivate}>
                    <SuppressedScrollIdContext.Provider value={suppressedScrollIdRef}>
                      <SessionReorderContext.Provider value={onReorder}>
                        <NestMoveContext.Provider value={nestMoves}>
                          <SidebarWorktreeStatusEnabledContext.Provider
                            value={worktreeStatusEnabled}
                          >
                            <ScopedStableNavigation>
                              <SessionActionsProvider>
                                <ResolvedViewerIdContext.Provider value={resolvedViewerId}>
                                  {children}
                                </ResolvedViewerIdContext.Provider>
                              </SessionActionsProvider>
                            </ScopedStableNavigation>
                          </SidebarWorktreeStatusEnabledContext.Provider>
                        </NestMoveContext.Provider>
                      </SessionReorderContext.Provider>
                    </SuppressedScrollIdContext.Provider>
                  </RowActivationContext.Provider>
                </ServerInfoContext.Provider>
              </ViewerIdContext.Provider>
            </IsMobileContext.Provider>
          </SidebarShowContext.Provider>
        </HostsByIdContext.Provider>
      </ProjectIconsContext.Provider>
    </ProjectNamesContext.Provider>
  );
}

/**
 * Which slice of sessions the sidebar shows. ``"mine"``/``"shared"`` split by
 * ownership (see :func:`isOwnedByViewer`); ``"archived"`` is the only slice
 * that includes archived sessions. The vocabulary lives with the persistence
 * helpers, which validate a stored value against it.
 */
type SidebarTab = SessionFilter;

// Shown in place of the list when a filter matches nothing.
const SIDEBAR_FILTER_EMPTY: Record<SidebarTab, string> = {
  all: "No sessions",
  mine: "No sessions",
  shared: "No sessions",
  archived: "No sessions",
};

// Bulk-selection targets either the flat "Sessions" list or the sessions
// nested inside project folders; the active scope decides which rows show
// checkboxes and where the bulk-action bar renders.

interface SidebarProps {
  open: boolean;
  onClose: () => void;
  replaceOverlayOnNavigate?: boolean;
  /**
   * Pin a peeking sidebar fully open (the in-sidebar toggle shown while
   * peeking). Optional (defaults to a no-op) so the sidebar renders standalone
   * in tests.
   */
  onOpen?: () => void;
  /**
   * Live open fraction (0 = closed, 1 = open) while the iOS shell's left-edge
   * swipe is dragging the sidebar; `null` when not dragging. When set, the
   * mobile overlay tracks it directly (transition suppressed) so the drawer
   * follows the finger; on release the parent clears it and toggles `open`,
   * letting the CSS transition animate to the resting state.
   */
  dragProgress?: number | null;
  /**
   * Open the global command palette (⌘K). The sidebar's "Search" button routes
   * here rather than filtering inline: session search (title + chat content)
   * lives in the palette, which the box now doubles as an entry point for.
   * Optional (defaults to a no-op) so the sidebar renders standalone in tests.
   */
  onOpenSearch?: () => void;
  /**
   * Whether the sidebar is peeking.
   */
  peek?: boolean;
}

/**
 * Which top-level nav button (New session / Inbox / Automations) is active for
 * the current route.
 *
 * The inbox/tasks routes have no `:conversationId` param to key off, and the
 * sidebar is basename-agnostic (in embedded mode the routing seam rebases
 * `to="/inbox"` → `${basename}/inbox` behind its back), so `useMatch` /
 * `NavLink` can't be used without knowing the mount path. Instead compare path
 * segments from the end:
 *   - `/tasks` (leaf === "tasks")
 *   - `/tasks/:taskId` (second-to-last segment === "tasks") — the detail route.
 * Conversation ids are `conv_…`-prefixed, so a chat route's leaf can never
 * collide with "inbox" or "tasks".
 */
function useActiveNavItem(): {
  isNewChatPage: boolean;
  isInboxPage: boolean;
  isCanvasPage: boolean;
  isTasksPage: boolean;
  isWorkflowsPage: boolean;
  isSpacePage: boolean;
  isUsagePage: boolean;
  isUsageBoardPage: boolean;
  isTaskBoardPage: boolean;
  isSystemStatusPage: boolean;
  activeExtensionPageId: string | null;
  newSessionProjectName: string | null;
  projectHomeName: string | null;
} {
  const location = useLocation();
  const rebasePath = useRebasePath();
  const extensions = useExtensions();
  const segments = location.pathname.split("/").filter(Boolean);
  const leaf = segments.at(-1);
  const isExtensionRoute = extensionPathParts(location.pathname) !== null;
  const isInboxPage = !isExtensionRoute && leaf === "inbox";
  const isCanvasPage =
    !isExtensionRoute && isCanvasPathname(location.pathname, rebasePath("/canvas"));
  // True for both /tasks (list) and /tasks/:taskId (detail). Basename-agnostic:
  // match the "tasks" segment by position from the end, not an absolute path.
  const isTasksPage = !isExtensionRoute && (leaf === "tasks" || segments.at(-2) === "tasks");
  // Likewise /workflows (list) and /workflows/:workflowId (a workflow's page).
  const isWorkflowsPage =
    !isExtensionRoute && (leaf === "workflows" || segments.at(-2) === "workflows");
  // /space (list), /space/new and /space/:spaceId.
  const isSpacePage = !isExtensionRoute && (leaf === "space" || segments.at(-2) === "space");
  const isUsagePage = !isExtensionRoute && leaf === "usage";
  // The board's routes are `/usage/board`, `/usage/board/<id>` and its
  // settings; the "usage" segment one before the leaf tells them apart.
  const isUsageBoardPage = !isExtensionRoute && segments.at(-2) === "usage";
  const isTaskBoardPage = !isExtensionRoute && leaf === "task-board";
  const isSystemStatusPage = !isExtensionRoute && leaf === "system";
  const activeExtensionPageId =
    resolveExtensionPageFromPath(extensions, location.pathname)?.page.id ?? null;
  const projectKanban = useProjectKanbanEnabled();
  const projectHomeName =
    !isExtensionRoute && projectKanban ? projectNameFromHomePath(location.pathname) : null;
  const isNewSessionRoute =
    location.pathname.replace(/\/+$/, "") === rebasePath("/").replace(/\/+$/, "");
  const searchParams = new URLSearchParams(location.search);
  const requestedProject = isNewSessionRoute ? searchParams.get("project") : null;
  const newSessionProjectName = requestedProject || null;
  // Exclude non-composer routes: they also have no `:conversationId`, so they
  // would otherwise light up the "New session" button. A project-prefilled
  // new session belongs to that project row, and a nested-agent composer to
  // its ghost row, instead of the global nav item.
  const isNewChatPage =
    isNewSessionRoute && newSessionProjectName == null && !searchParams.get("sibling");
  return {
    isNewChatPage,
    isInboxPage,
    isCanvasPage,
    isTasksPage,
    isWorkflowsPage,
    isSpacePage,
    isUsagePage,
    isUsageBoardPage,
    isTaskBoardPage,
    isSystemStatusPage,
    activeExtensionPageId,
    newSessionProjectName,
    projectHomeName,
  };
}

// Amber / red, mirroring the finding levels; an ok summary renders no
// trailing indicator at all. The dot's accessible name carries the level;
// the count is plain text next to it.
const SYSTEM_STATUS_DOT_CLASS: Record<Exclude<SystemStatusLevel, "ok">, string> = {
  amber: "bg-amber-500",
  red: "bg-red-500",
};

/**
 * The "System status" primary-nav row with its live indicator.
 *
 * Reads the payload-free summary query (no interval — refreshed only by the
 * `system_status_changed` nudge or a socket reconnect), so the sidebar adds
 * no resident poll of its own.
 */
function SystemStatusPrimaryNavLink({
  active,
  onClick,
}: {
  active: boolean;
  onClick: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const { data } = useSystemStatusSummary();
  const level = data?.level ?? "ok";
  const count = data?.findings?.length ?? 0;
  return (
    <PrimaryNavLink
      to="/system"
      label="System status"
      icon={ActivityIcon}
      active={active}
      onClick={onClick}
      componentId="sidebar.system_status"
      testId="system-status-nav"
      trailing={
        level === "ok" ? undefined : (
          <span className="ml-auto flex items-center gap-1.5">
            <span
              data-testid="system-status-dot"
              role="img"
              aria-label={`System status: ${level}`}
              className={cn("size-2 shrink-0 rounded-full", SYSTEM_STATUS_DOT_CLASS[level])}
            />
            {count > 0 && (
              <span
                data-testid="system-status-count"
                className={cn(
                  "text-10 font-medium tabular-nums",
                  active ? "text-[var(--sidebar-active-foreground)]" : "text-muted-foreground",
                )}
              >
                {count}
              </span>
            )}
          </span>
        )
      }
    />
  );
}

/**
 * Sidebar — brand mark, "New chat" button, conversations list.
 *
 * Responsive layout (mobile overlay vs desktop push) — see AppShell for
 * the layout side of the contract. Auto-close behavior is also
 * viewport-conditional:
 *
 *   - **Mobile**: navigation actions (New chat, conversation rows)
 *     close the sidebar. The sidebar covers the chat as a full-screen
 *     overlay, so dismissing on action is what reveals the new
 *     destination.
 *   - **Desktop**: navigation actions do NOT close. Only the X button
 *     in the brand row dismisses. Pushing chat content aside to read
 *     scrollback is fine; users typically want the conversations list
 *     to stay visible while they switch around.
 */
/**
 * Compute the set of IDs to add for a shift-click range selection.
 * Returns null when the range can't be computed (missing anchor or id).
 */
export function computeShiftSelectRange(
  visibleIds: readonly string[],
  anchorId: string,
  targetId: string,
): string[] | null {
  const anchorIdx = visibleIds.indexOf(anchorId);
  const targetIdx = visibleIds.indexOf(targetId);
  if (anchorIdx === -1 || targetIdx === -1) return null;
  const [start, end] = anchorIdx < targetIdx ? [anchorIdx, targetIdx] : [targetIdx, anchorIdx];
  return visibleIds.slice(start, end + 1);
}

/** Stable empty array for the pinned-conversations fallback (referential
    equality keeps dependent memos from re-firing while the query loads). */
const EMPTY_CONVERSATIONS: Conversation[] = [];

/**
 * One-time migration of localStorage pins to server-side labels.
 *
 * Pins used to live only in `localStorage` under
 * `PINNED_CONVERSATION_IDS_STORAGE_KEY`. Now they're an `omnigent.pinned`
 * session label so they follow the user across devices. On the first mount
 * after this ships, push any still-local pins the server doesn't already know
 * about (as the label) so no one loses their existing pins.
 *
 * Runs only when `filterHonored` is true — i.e. the server actually applied
 * `?pinned=true`, so it can store server-side pins. A pre-upgrade server that
 * predates this feature ignores the param and returns an unfiltered page;
 * migrating against it would PATCH pins under a key that server can't
 * per-user-scope AND clear the legacy key, so after the eventual server upgrade
 * every pin would read as unpinned. Gating on `filterHonored` keeps the
 * migration inert (localStorage untouched, pins still render via the union in
 * the caller) until the server can honor it — so a UI-before-server upgrade is
 * safe.
 *
 * A legacy id is only dropped from localStorage once its server write is
 * confirmed; anything unwritten (failed, offline, or not-yet-run because the
 * server can't store pins) stays so the next load retries. Runs the writes
 * directly rather than through the mutation hook: this fires once before any
 * user interaction, and it patches the pinned-list cache itself with the
 * confirmed rows — the same cache-patch (not invalidate) strategy
 * `useTogglePinnedConversation` uses, since the `?pinned=true` index lags these
 * writes.
 *
 * @param serverPinnedIds - Ids the server already reports as pinned.
 * @param pinnedLoaded - Whether the server pinned query has settled.
 * @param filterHonored - Whether the server applied the `?pinned=true` filter.
 */
export function useMigrateLocalPinsToServer(
  serverPinnedIds: Set<string>,
  pinnedLoaded: boolean,
  filterHonored: boolean,
  ownedIds?: ReadonlySet<string>,
): void {
  const queryClient = useQueryClient();
  const attempted = useRef(new Set<string>());
  useEffect(() => {
    // Don't migrate until the query settled AND the server proved it honors the
    // pinned filter — an old server ignores it, and migrating there wipes local
    // pins. A later load can retry after the server upgrade.
    if (!pinnedLoaded || !filterHonored) return;
    const legacyIds = readPinnedConversationIds();
    const remaining = legacyIds.filter((id) => !serverPinnedIds.has(id));
    const toMigrate = remaining.filter(
      (id) => !attempted.current.has(id) && (!ownedIds || ownedIds.has(id)),
    );
    // Ids the server already owns can be dropped from the legacy key right away;
    // ids still to migrate stay until their write succeeds (below), so a failed
    // or offline write retries next load instead of losing the pin.
    if (remaining.length === 0) clearLegacyPinnedConversationIds();
    else writeLegacyPinnedConversationIds(remaining);
    if (toMigrate.length === 0) return;
    toMigrate.forEach((id) => attempted.current.add(id));
    void (async () => {
      // Legacy localStorage kept pins most-recently-pinned-first, so preserve
      // that order by synthesizing descending pin timestamps: the oldest pin
      // (last in the list) gets the smallest value and stays at the top of the
      // Pinned section, matching the pre-migration ordering.
      const now = Date.now();
      const results = await Promise.all(
        toMigrate.map((id, i) =>
          setConversationPinned(id, true, now - i)
            .then((conv) => ({ id, conv }))
            .catch(() => ({ id, conv: null as Conversation | null })),
        ),
      );
      // Keep only the ids whose write failed in the legacy key, so the next
      // load retries them; drop the succeeded ones (now server-owned).
      const succeeded = new Set(results.filter((r) => r.conv !== null).map((r) => r.id));
      writeLegacyPinnedConversationIds(
        readPinnedConversationIds().filter((id) => !succeeded.has(id)),
      );
      // Patch the pinned-list cache with the confirmed rows rather than
      // invalidating — the `?pinned=true` index lags these writes, so a refetch
      // here would momentarily drop the just-migrated pins.
      const rows = results.map((r) => r.conv).filter((c): c is Conversation => c != null);
      if (rows.length > 0) {
        queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) => {
          const ids = new Set(rows.map((c) => c.id));
          const prev = old ?? { conversations: [], filterHonored: true };
          return {
            ...prev,
            conversations: [...prev.conversations.filter((c) => !ids.has(c.id)), ...rows],
          };
        });
      }
    })();
    // Retry newly loaded owned IDs; failed writes wait until the next mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pinnedLoaded, filterHonored, ownedIds]);
}

function inboxBadgeLabel(count: number, incomplete: boolean, capped: boolean): string {
  const items = count === 1 ? "1 inbox item waiting" : `${count} inbox items waiting`;
  // The server stops counting suggestions at its limit, so the total is a floor.
  const label = capped ? `At least ${items}` : items;
  return incomplete ? `${label}; more automations not yet checked` : label;
}

const BROWSER_DETACH_WAIT_MS = 2000;
const replayedSidebarClicks = new WeakSet<Event>();

function isPlainPrimaryClick(event: MouseEvent<HTMLElement>): boolean {
  return (
    !event.defaultPrevented &&
    event.button === 0 &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.shiftKey &&
    !event.altKey
  );
}

function SidebarImpl({
  open,
  onClose,
  replaceOverlayOnNavigate,
  onOpen,
  dragProgress = null,
  onOpenSearch,
  peek,
}: SidebarProps) {
  const serverInfo = useServerInfo();
  const navigate = useNavigate();
  const newSessionShortcut = useShortcutHint("newSession");
  const sidebarData = useSidebarData();
  const branding = useBranding();
  const { showGoalSessionMarkers, showTaskBoard } = useSessionNavigationPreferences();
  const { data: newSessionProjects } = useProjects();
  const {
    target: newSessionTarget,
    route: newSessionTargetRoute,
    selectNoProject: selectNoProjectNewSessionTarget,
    selectProject: selectProjectNewSessionTarget,
  } = useNewSessionTarget(newSessionProjects);
  // Canvas and Usage: the same gates and destinations for the nav links and ⌘K.
  const navDestinations = useSidebarNavDestinations();
  useSidebarNavCommands(navDestinations);
  const usagePageEnabled = navDestinations.usage.enabled;
  const usageBoardEnabledPref = useUsageContextPreferences().board.enabled;
  // The board replaces the Usage row only when both are on: the deployment
  // allows the module and this user turned it on.
  const usageBoardOn = usageBoardAvailable(serverInfo) && usageBoardEnabledPref;
  const workflowsPageEnabled = isFeatureEnabled(serverInfo, "workflows");
  const canvasEnabled = navDestinations.canvas.enabled;
  const [selectionMode, setSelectionMode] = useState(false);
  // Which rows the current selection targets: the flat "Sessions" list, or the
  // sessions nested inside project folders. Set when selection mode is entered
  // (from the Sessions header or the Projects header kebab, respectively).
  const [selectionScope, setSelectionScope] = useState<SelectionScope>("sessions");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // A loopback-only server has one user, so "Shared" is meaningless there —
  // the filter menu drops that option. Mirrors AppShell's `shareDisabled`.
  // Read before the filter state, which validates a stored "shared" against it.
  const multiUser = !isCurrentServerLocal() && sidebarData.sharedAvailable;
  // Active filter from the Sessions heading's menu, seeded from the persisted
  // preference so a reload keeps the slice the viewer was last on.
  const [activeTab, setActiveTab] = useState<SidebarTab>(() => readSessionFilter(multiUser));

  const lastSelectedIdRef = useRef<string | null>(null);
  const getVisibleIdsRef = useRef<() => string[]>(() => []);

  const toggleSelected = useCallback((id: string, shiftKey?: boolean) => {
    if (isTempConvId(id)) return;
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (shiftKey && lastSelectedIdRef.current != null) {
        const range = computeShiftSelectRange(
          getVisibleIdsRef.current(),
          lastSelectedIdRef.current,
          id,
        );
        if (range) {
          for (const rid of range) next.add(rid);
          return next;
        }
      }
      if (next.has(id)) next.delete(id);
      else next.add(id);
      lastSelectedIdRef.current = id;
      return next;
    });
  }, []);

  const deselectAll = useCallback(() => {
    setSelectedIds(new Set());
  }, []);

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectionScope("sessions");
    setSelectedIds(new Set());
    lastSelectedIdRef.current = null;
  }, []);

  useSessionSelectionPaletteCommands({
    selecting: selectionMode,
    selected: selectedIds.size,
    selectAll: () => setSelectedIds(new Set(getVisibleIdsRef.current())),
    deselectAll,
  });

  // Enter selection mode targeting a given scope; clear any prior selection so
  // rows from the previous scope don't linger.
  const enterSelectionMode = useCallback((scope: SelectionScope) => {
    setSelectionScope(scope);
    setSelectedIds(new Set());
    lastSelectedIdRef.current = null;
    setSelectionMode(true);
  }, []);

  // Switch the visible scope tab. Selection is a single global set while the
  // tabs show disjoint, ownership-scoped slices, so leaving selection mode on
  // switch keeps the bulk-action count honest with the visible tab (the viewer
  // re-enters per tab) instead of carrying stale rows across. Every path that
  // changes the tab must go through here — not a bare setActiveTab — or the
  // selection cleanup and the persisted preference are skipped (e.g. the
  // "New session" snap-back below).
  const switchTab = useCallback(
    (tab: SidebarTab) => {
      if (selectionMode) exitSelectionMode();
      setActiveTab(tab);
      writeSessionFilter(tab);
    },
    [selectionMode, exitSelectionMode],
  );

  const availableTab = activeTab === "shared" && !sidebarData.sharedAvailable ? "mine" : activeTab;
  useLayoutEffect(() => {
    if (availableTab !== activeTab) switchTab(availableTab);
  }, [activeTab, availableTab, switchTab]);

  useSidebarView(availableTab);
  const archivedQuery = useArchivedSessions(availableTab === "archived", sidebarData.sortBy);
  const displayQuery: SidebarListQuery =
    availableTab === "archived"
      ? archivedQuery
      : availableTab === "mine"
        ? sidebarData.mine
        : availableTab === "shared"
          ? sidebarData.shared
          : sidebarData.all;
  const { conversationId: activeConversationId } = useParams<{ conversationId: string }>();
  // Unread sessions as the Inbox lists them; like its row dot, the open session
  // counts only when marked unread.
  useMutedProjects();
  const unreadInboxCount = useReadStateSnapshot(
    () =>
      collectUnreadInboxItems(
        sidebarData.inboxRows,
        (id, updatedAt, status) =>
          isConversationUnseen(id, updatedAt, status) &&
          (id !== activeConversationId || isExplicitlyUnread(id)),
      ).length,
  );
  const inboxCount = sidebarData.inboxCount + unreadInboxCount;
  // Fork feature — the unread set drives the "mark all seen" affordance. A
  // session already framed by an active goal marker is excluded: its row
  // advertises the goal instead, so counting it as unread double-signals.
  useUnseenTick();
  const unreadConversations = sidebarData.loadedRows.filter(
    (conversation) =>
      !(showGoalSessionMarkers && conversation.goal_state === "active") &&
      (isExplicitlyUnread(conversation.id) ||
        isConversationUnseen(
          conversation.id,
          conversation.updated_at,
          getConversationForegroundStatus(conversation),
        )),
  );
  const inboxCountIncomplete = sidebarData.inboxCountIncomplete;
  const inboxCountCapped = sidebarData.inboxCountCapped;

  // The scrollable list container — used as the IntersectionObserver root for
  // infinite scroll (auto-loading the next page as the sentinel nears view).
  const scrollContainerRef = useRef<HTMLElement>(null);
  const [hasScrolled, setHasScrolled] = useState(false);
  // Show the scrollbar only while actively scrolling; hide it after a pause.
  const [isScrolling, setIsScrolling] = useState(false);
  const scrollIdleTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const markScrolling = useCallback(() => {
    setIsScrolling(true);
    clearTimeout(scrollIdleTimer.current ?? undefined);
    scrollIdleTimer.current = setTimeout(() => setIsScrolling(false), SCROLLBAR_HIDE_DELAY_MS);
  }, []);
  useEffect(() => () => clearTimeout(scrollIdleTimer.current ?? undefined), []);
  const setScrollContainer = useCallback((node: HTMLElement | null) => {
    scrollContainerRef.current = node;
    setHasScrolled((node?.scrollTop ?? 0) > 0);
  }, []);

  const rebasePath = useRebasePath();
  const pendingNavigation = useRef<{ element: HTMLElement; restore: () => void } | null>(null);
  useEffect(
    () => () => {
      const request = pendingNavigation.current;
      pendingNavigation.current = null;
      request?.element.removeAttribute("data-browser-pending");
      request?.restore();
    },
    [],
  );
  const deferBrowserNavigation = useStableCallback(async (event: MouseEvent<HTMLElement>) => {
    if (
      replayedSidebarClicks.has(event.nativeEvent) ||
      !isPlainPrimaryClick(event) ||
      !(event.target instanceof Element)
    )
      return;
    const clicked = event.target;
    if (clicked.closest("[data-section-toggle]")) return;
    const element = clicked.closest<HTMLElement>("a[href], [data-sidebar-href]");
    const anchorHref = element?.getAttribute("href");
    const href = anchorHref ?? element?.dataset.sidebarHref;
    if (
      !element ||
      !href ||
      href.startsWith("#") ||
      element.matches('a[download], a[target]:not([target="_self"])')
    )
      return;
    const url = new URL(anchorHref ? href : withBasePath(rebasePath(href)), window.location.href);
    if (url.origin !== window.location.origin) return;
    const previous = pendingNavigation.current;
    previous?.element.removeAttribute("data-browser-pending");
    pendingNavigation.current = null;
    if (url.pathname === window.location.pathname) {
      previous?.restore();
      return;
    }
    const bridge = window as unknown as {
      omnigentDesktop?: { browserSetActive?: (id: string | null) => Promise<unknown> };
    };
    const setActive = bridge.omnigentDesktop?.browserSetActive;
    const viewId = document
      .querySelector("[data-native-browser-view]")
      ?.getAttribute("data-native-browser-view");
    if (!setActive || !viewId) return;
    const replay = new window.MouseEvent("click", event.nativeEvent);
    event.preventDefault();
    event.stopPropagation();
    const source = window.location.pathname;
    const sourceSessionId = sessionIdAtPath(source, rebasePath);
    const request = {
      element,
      restore: () => {
        void Promise.resolve()
          .then(() => {
            const pathname = window.location.pathname;
            const sameOwner =
              pathname === source ||
              (sourceSessionId !== null &&
                sessionIdAtPath(pathname, rebasePath) === sourceSessionId);
            if (
              sameOwner &&
              !pendingNavigation.current &&
              document
                .querySelector("[data-native-browser-view]")
                ?.getAttribute("data-native-browser-view") === viewId
            )
              return setActive(viewId);
            return undefined;
          })
          .catch((error) => console.warn("[Sidebar] native browser restore failed:", error));
      },
    };
    pendingNavigation.current = request;
    element.dataset.browserPending = "";
    await new Promise<void>((resolve) => {
      const timer = window.setTimeout(resolve, BROWSER_DETACH_WAIT_MS);
      const finish = () => {
        window.clearTimeout(timer);
        resolve();
      };
      void Promise.resolve()
        .then(() => setActive(null))
        .then(finish, (error) => {
          console.warn("[Sidebar] native browser detach failed:", error);
          finish();
        });
    });
    if (pendingNavigation.current !== request) return;
    pendingNavigation.current = null;
    element.removeAttribute("data-browser-pending");
    if (window.location.pathname === source && clicked.isConnected) {
      replayedSidebarClicks.add(replay);
      clicked.dispatchEvent(replay);
    }
    request.restore();
  });

  // Row-Link click handler. The Link navigates natively (so modifier/middle
  // clicks open tabs); we only close the drawer on a plain primary click on
  // mobile. Stable identity (useStableCallback) so it doesn't defeat the row memo.
  const onNavClick = useStableCallback((e: MouseEvent<HTMLAnchorElement>) => {
    if (!isPlainPrimaryClick(e)) return;
    if (replaceOverlayOnNavigate && e.currentTarget.origin === window.location.origin) {
      const { pathname, search, hash } = e.currentTarget;
      e.preventDefault();
      navigate({ pathname: stripBasePath(pathname), search, hash }, { replace: true });
      return;
    }
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });
  // onOpen is optional (the sidebar renders standalone in tests), so fall back to
  // a no-op rather than widening the child's contract. Stable so the memoized
  // header actions skip the sidebar's re-renders.
  const toggleSidebar = useStableCallback(() => (peek ? onOpen?.() : onClose()));
  // A search result that opens its row closes the phone's menu, as a section link does.
  const onSearchNavigate = useStableCallback(() => {
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });

  // Which top-level nav button to highlight for the current route.
  const {
    isNewChatPage: isNewChatRoute,
    isInboxPage,
    isCanvasPage,
    isTasksPage,
    isWorkflowsPage,
    isSpacePage,
    isUsagePage,
    isUsageBoardPage,
    isTaskBoardPage,
    isSystemStatusPage,
    activeExtensionPageId,
    newSessionProjectName,
    projectHomeName,
  } = useActiveNavItem();
  // A space filling the screen beside New session is what the sidebar marks, not New session.
  const fullScreenSpaceId = useFullScreenSpaceId();
  const isNewChatPage = isNewChatRoute && fullScreenSpaceId === null;
  const onNewSessionComposer = isNewChatPage || newSessionProjectName !== null;
  const syncedComposerTargetRef = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (!onNewSessionComposer) {
      syncedComposerTargetRef.current = undefined;
      return;
    }
    if (newSessionProjects === undefined) return;
    const project = newSessionProjects.find(
      (candidate) => candidate.name === newSessionProjectName,
    );
    if (newSessionProjectName !== null && !project) return;
    // Sync each resolved URL scope once. Another tab may select a different
    // target; repeatedly reasserting this tab's URL would ping-pong storage.
    const scope = JSON.stringify([newSessionProjectName, project?.id ?? null]);
    if (syncedComposerTargetRef.current === scope) return;
    syncedComposerTargetRef.current = scope;
    if (newSessionProjectName === null) {
      if (newSessionTarget.kind !== "none") selectNoProjectNewSessionTarget();
      return;
    }
    if (!project) return;
    if (
      newSessionTarget.kind === "project" &&
      newSessionTarget.projectId === project.id &&
      newSessionTarget.projectName === project.name
    ) {
      return;
    }
    selectProjectNewSessionTarget(project);
  }, [
    newSessionProjectName,
    newSessionProjects,
    newSessionTarget,
    onNewSessionComposer,
    selectNoProjectNewSessionTarget,
    selectProjectNewSessionTarget,
  ]);

  const selectProjectTarget = useCallback(
    (project: { id: string | null; name: string }) => {
      selectProjectNewSessionTarget(project);
      if (!onNewSessionComposer) return;
      navigate(
        newSessionRoute({
          kind: "project",
          projectId: project.id,
          projectName: project.name,
        }),
      );
    },
    [navigate, onNewSessionComposer, selectProjectNewSessionTarget],
  );
  const selectNoProjectTarget = useCallback(() => {
    selectNoProjectNewSessionTarget();
    if (!onNewSessionComposer) return;
    navigate("/");
  }, [navigate, onNewSessionComposer, selectNoProjectNewSessionTarget]);

  const routeTarget: NewSessionTarget =
    newSessionProjectName !== null
      ? {
          kind: "project",
          projectId:
            newSessionProjects?.find((project) => project.name === newSessionProjectName)?.id ??
            null,
          projectName: newSessionProjectName,
        }
      : { kind: "none" };
  const displayedNewSessionTarget = onNewSessionComposer ? routeTarget : newSessionTarget;
  const selectedNewSessionProjectName =
    displayedNewSessionTarget.kind === "project" ? displayedNewSessionTarget.projectName : null;
  const noProjectNewSessionTargetSelected = displayedNewSessionTarget.kind === "none";
  const projectKanban = useProjectKanbanEnabled();
  const openProjectHome = useStableCallback((project: { id: string | null; name: string }) => {
    selectProjectNewSessionTarget(project);
    if (project.name !== projectHomeName) navigate(projectHomePath(project.name));
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });
  const automationsEnabled = useAutomationsEnabled();

  // On /settings the card keeps its chrome but swaps the conversation list
  // for the settings section nav (see settingsNav.tsx) — entering settings
  // shouldn't replace the whole sidebar.
  const { inSettings } = useSettingsRoute();
  // Fetched only in Settings, whose nav drops Harnesses when none is offered.
  const curatedOutHarnesses = useCuratedOutHarnesses(inSettings);
  // Remember the pre-settings location so the Back row returns to the
  // conversation the user was viewing, not the home page. Tracked here since
  // the sidebar stays mounted across the transition into settings.
  useTrackSettingsReturn();

  // Pins are stored on the server as an `omnigent.pinned` session label, so
  // they follow the user across devices. `usePinnedConversations` is the
  // authoritative pinned set (independent of the paginated window); the toggle
  // mutation flips the label and refreshes that query.
  const { data: pinnedData, isSuccess: pinnedLoaded } = sidebarData.pinned;
  // Stable empty fallback so downstream memos don't re-fire on every render
  // while the query is still loading (`pinnedData` undefined).
  const pinnedFamilyRows = pinnedData?.conversations ?? EMPTY_CONVERSATIONS;
  const pinnedConversations = useMemo(
    () => pinnedFamilyRows.filter(isPinOrderUnit),
    [pinnedFamilyRows],
  );
  const pinnedFilterHonored = pinnedData?.filterHonored ?? false;
  // Membership is the union of the server's pinned rows and any pins still in
  // the legacy localStorage key — so a not-yet-migrated pin (server too old, or
  // a migration write that hasn't landed) keeps showing in the Pinned section
  // instead of vanishing. The union collapses to just the server set once the
  // migration clears the legacy key. Ordering/rows still come from
  // `pinnedConversations` where available; a legacy-only id renders from the
  // loaded list rows the grouping already has.
  //
  // Caveat: a legacy-only id whose session is OUTSIDE the currently-loaded
  // paginated window has no backing row, so the id is in the pinned set but may
  // not render a row until it's loaded. This is window-scoped and transient —
  // against a new server the migration promotes the id to a real server pinned
  // row (which carries its own row) on the same or next load.
  const ownedPinIds = useMemo(
    () =>
      sidebarData.pinsIncludeShared
        ? undefined
        : new Set(
            filterSessionScope(sidebarData.loadedRows, "mine", getCurrentUserId()).map(
              (row) => row.id,
            ),
          ),
    [sidebarData.pinsIncludeShared, sidebarData.loadedRows],
  );
  const pinnedConversationIds = useMemo(() => {
    const ids = pinnedConversations.map((c) => c.id);
    const seen = new Set(ids);
    for (const row of pinnedFamilyRows) {
      const representative = row.family?.pinned ? row.family.representative_id : undefined;
      if (representative && !seen.has(representative)) {
        seen.add(representative);
        ids.push(representative);
      }
    }
    for (const id of readPinnedConversationIds())
      if (!seen.has(id) && (!ownedPinIds || ownedPinIds.has(id))) ids.push(id);
    return ids;
    // `pinnedLoaded` isn't read but is a dep on purpose: it re-reads the legacy
    // key after the migration (gated on the query settling) mutates it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pinnedConversations, pinnedFamilyRows, pinnedLoaded, ownedPinIds]);
  // The migration compares the legacy key against what the SERVER already owns
  // (not the union — a legacy-only id must still count as "to migrate").
  const serverPinnedIdSet = useMemo(
    () => new Set(pinnedConversations.map((c) => c.id)),
    [pinnedConversations],
  );

  // One-time migration: pins used to live only in localStorage. Push any
  // still-local pins up to the server (as the `omnigent.pinned` label) the
  // first time this build runs, so no one loses their existing pins, then
  // clear the legacy key so this runs at most once.
  useMigrateLocalPinsToServer(serverPinnedIdSet, pinnedLoaded, pinnedFilterHonored, ownedPinIds);

  // Desktop-only drag-to-resize, mirroring the right rail. The width is
  // exposed as a CSS variable consumed by the ``md:w-[var(--sidebar-width)]``
  // class so it only applies on desktop — on mobile the sidebar is a
  // full-screen overlay (``fixed inset-0``) and the variable is ignored.
  const { width: sidebarWidth, resizing, handleProps: resizeHandleProps } = useResizableSidebar();
  const floatingPanes = useFloatingPanes();

  // On the mobile layout, a leftward swipe on the open drawer slides it shut and
  // a rightward swipe across the chat slides the closed one open, both under
  // the finger, reusing the iOS edge swipe's progress rendering below.
  const drawerRef = useRef<HTMLElement>(null);
  const scrimRef = useRef<HTMLButtonElement>(null);
  const [closeSwipeProgress, setCloseSwipeProgress] = useState<number | null>(null);
  const [openSwipeProgress, setOpenSwipeProgress] = useState<number | null>(null);
  const [reorderDragging, setReorderDragging] = useState(false);
  const mobileLayout = useIsMobileViewport();
  // A wide phone (unfolded foldable, landscape) docks the open sidebar beside
  // the chat instead of over it.
  const sideBySide = useIsSideBySideSidebarViewport();
  const closeSwipeEnabled = open && mobileLayout && dragProgress == null && !reorderDragging;
  const openSwipeEnabled = !open && !peek && mobileLayout && dragProgress == null;
  useSidebarSwipeToOpen({
    enabled: openSwipeEnabled,
    drawerRef,
    surfaceSelector: ".app-shell",
    holdMs: SIDEBAR_TOUCH_SENSOR_OPTIONS.activationConstraint.delay,
    onDragProgress: setOpenSwipeProgress,
    onSettle: (shouldOpen) => {
      if (shouldOpen) onOpen?.();
    },
  });
  useSidebarSwipeToClose({
    enabled: closeSwipeEnabled,
    drawerRef,
    scrimRef,
    holdMs: SIDEBAR_TOUCH_SENSOR_OPTIONS.activationConstraint.delay,
    onDragProgress: setCloseSwipeProgress,
    onSettle: (close) => {
      if (close) onClose();
    },
  });
  const liveDragProgress =
    dragProgress ??
    (closeSwipeEnabled ? closeSwipeProgress : null) ??
    (openSwipeEnabled ? openSwipeProgress : null);

  // While a swipe is dragging, the overlay is on-screen and interactive even
  // though `open` hasn't flipped yet — treat a live drag as visually open so it
  // isn't `inert`/`aria-hidden` mid-gesture. The docked side-by-side sidebar
  // can't be partially slid, so there a swipe only settles on release.
  const dragging = liveDragProgress != null && !sideBySide;
  const effectiveOpen = open || dragging || peek;
  useLayoutEffect(() => {
    if (!effectiveOpen || !isMobileViewport() || !scrollContainerRef.current) return;
    scrollContainerRef.current.scrollTop = 0;
    setHasScrolled(false);
  }, [effectiveOpen]);
  const sidebarInertRef = useInertRef<HTMLElement>(!effectiveOpen, drawerRef);
  const nativeSidebarSurface = isIOSShell() || isAndroidShell();

  // The mobile drawer is a `fixed inset-0` overlay, so the iOS shell-lock
  // (useIOSViewportLock) — which only resizes flow content inside .app-shell —
  // doesn't lift it above the soft keyboard. Pad the drawer's bottom by the
  // keyboard inset so every session row can still scroll into view while an
  // inline rename holds the keyboard up. No-op off iOS / keyboard closed.
  const keyboardInset = useIOSNativeKeyboardInset(effectiveOpen);
  // Opening the overlay drawer by swipe leaves the chat composer focused (a tap
  // on the header toggle moves focus itself), and on iOS its soft keyboard then
  // stays up over the drawer. Drop focus held outside the drawer so it goes down.
  // Only on opening: narrowing the window with the sidebar open keeps focus.
  const overlayOpen = open && mobileLayout && !sideBySide;
  const wasOpenRef = useRef(open);
  useLayoutEffect(() => {
    const opened = open && !wasOpenRef.current;
    wasOpenRef.current = open;
    if (!opened || !overlayOpen) return;
    const active = document.activeElement;
    if (
      active instanceof HTMLElement &&
      isTextEntry(active) &&
      !drawerRef.current?.contains(active)
    ) {
      active.blur();
    }
  }, [open, overlayOpen]);
  // The iOS shell disables WebKit's focus reveal: while that padding shrinks the list,
  // center a focused row (an inline rename) when the keyboard opens and on later focus.
  // Centered rather than nearest so the floating Settings action can't cover it.
  useLayoutEffect(() => {
    if (keyboardInset <= 0) return;
    const reveal = (target: EventTarget | null) => {
      if (target instanceof HTMLElement && scrollContainerRef.current?.contains(target)) {
        target.scrollIntoView({ block: "center" });
      }
    };
    reveal(document.activeElement);
    const onFocusIn = (event: FocusEvent) => reveal(event.target);
    document.addEventListener("focusin", onFocusIn);
    return () => document.removeEventListener("focusin", onFocusIn);
  }, [keyboardInset]);

  // While the peek card's entry animation is still fading it in, the card is
  // (nearly) invisible yet already covers the toggle whose hover armed it —
  // taking pointer events then would swallow a click aimed at that toggle,
  // landing it on whatever sidebar content sits under the pointer instead.
  // Stay click-through until the composed entry animation completes.
  // Children's animations bubble too, so only the card's own end unlocks it.
  const [peekInteractive, setPeekInteractive] = useState(false);
  useEffect(() => {
    if (!peek) {
      setPeekInteractive(false);
      return;
    }
    // Do not leave the card click-through if animationend is suppressed or missed.
    const fallback = setTimeout(() => setPeekInteractive(true), 200);
    return () => clearTimeout(fallback);
  }, [peek]);
  const prefersReducedMotion =
    typeof window !== "undefined" &&
    window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  // A dismissed peek card drops back into the flow at width 0; animating that
  // width would push the chat aside, so the motion returns a frame later.
  const [lastPeek, setLastPeek] = useState(Boolean(peek));
  const [peekDismissed, setPeekDismissed] = useState(false);
  if (Boolean(peek) !== lastPeek) {
    setLastPeek(Boolean(peek));
    setPeekDismissed(!peek);
  }
  useEffect(() => {
    if (!peekDismissed) return;
    const frame = requestAnimationFrame(() => setPeekDismissed(false));
    return () => cancelAnimationFrame(frame);
  }, [peekDismissed]);
  const sidebarMotion = !peek && !peekDismissed && !resizing;

  // While peeking, leaving the card closes it after a short grace period;
  // re-entering before that fires cancels the close so a wobble doesn't
  // dismiss it.
  const peekCloseTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelPeekClose = useCallback(() => {
    if (peekCloseTimer.current) {
      clearTimeout(peekCloseTimer.current);
      peekCloseTimer.current = null;
    }
  }, []);
  useEffect(() => cancelPeekClose, [cancelPeekClose]);

  return (
    <>
      {/* Mobile: the drawer stops short of the right edge, leaving a strip of
      the chat visible; this scrim covers that strip so tapping it dismisses the
      drawer — the gesture that replaced the collapse icon. Full-bleed and
      behind the drawer (z-45 vs z-50), so only the strip is actually reachable.
      Tracks the finger during an edge-swipe drag.

      A labeled <button>, not a bare div: with the collapse toggle gone on
      mobile this is the drawer's only non-navigational way out, so it has to be
      reachable by keyboard and announced by a screen reader, not just findable
      by sighted users with a pointer. Parked, it leaves the tab order and the
      a11y tree via tabIndex/aria-hidden rather than the `inert` the drawer
      uses: React 18 doesn't know `inert` as a boolean attribute and drops it,
      so a focusable control relying on it would stay tabbable while closed.

      z-45, not z-40: chat chrome also sits at z-40 (ChatPage's jump-to-top
      pill) and renders after the sidebar, so a same-z peer that ever takes
      pointer events would win the tie inside the exposed strip and swallow the
      dismiss. Strictly between chat chrome and the drawer's z-50. */}
      {!sideBySide && (
        <button
          type="button"
          ref={scrimRef}
          data-testid="sidebar-scrim"
          aria-label="Close sidebar"
          onClick={onClose}
          tabIndex={effectiveOpen ? 0 : -1}
          aria-hidden={!effectiveOpen}
          className={cn(
            "fixed inset-0 z-[45] bg-transparent transition-[opacity,visibility] duration-200 ease-out md:hidden dark:bg-black/25",
            // invisible: the macOS shell makes any rendered button a no-drag title-bar region.
            effectiveOpen ? "opacity-100" : "pointer-events-none invisible opacity-0",
          )}
          style={dragging ? { opacity: liveDragProgress, transition: "none" } : undefined}
        />
      )}
      <aside
        ref={sidebarInertRef}
        aria-label="Conversations"
        onClickCapture={deferBrowserNavigation}
        onAnimationEnd={(event) => {
          if (event.target === event.currentTarget) setPeekInteractive(true);
        }}
        onPointerEnter={cancelPeekClose}
        onPointerLeave={() => {
          if (!peek) return;
          cancelPeekClose();
          // Defer closing if any context menu is open
          const tryClose = () => {
            if (document.querySelector('[role="menu"][data-state="open"]')) {
              peekCloseTimer.current = setTimeout(tryClose, 200);
              return;
            }
            onClose();
          };
          peekCloseTimer.current = setTimeout(tryClose, 200);
        }}
        className={cn(
          // Base: flex column. Desktop open/close animates the width
          // (below); a drag on the resize edge stays instant so it can't lag.
          // conversations-sidebar only matters under the macOS Electron
          // shell, where it pushes the card below the traffic lights
          // (see the [data-electron-mac] rules in index.css).
          "conversations-sidebar flex flex-col md:bg-card md:select-none",
          // Lets a palette brighten sidebar text when its muted text can't get any dimmer,
          // so muted session titles still look muted.
          "text-foreground [--foreground:var(--sidebar-foreground)]",
          "[&_[data-browser-pending]]:bg-[var(--sidebar-active)] [&_[data-browser-pending]]:text-[var(--sidebar-active-foreground)]",
          nativeSidebarSurface ? "omnigent-native-sidebar-surface" : "omnigent-sidebar-panel",
          !isElectronShell() && !nativeSidebarSurface && (open || peek) && "md:pl-1",
          // Mobile (default): a fixed drawer that slides in via translate-x
          // and stops short of the right edge, leaving a tappable strip of the
          // chat behind it. The floating-card treatment below is desktop-only.
          // `max-md:right-14` is the ChatGPT-style peek strip: the drawer covers
          // most of the phone but stops short of the right edge so the chat stays
          // visible (and tappable through the scrim) behind it.
          "fixed inset-0 z-50",
          !sideBySide && "max-md:right-14",
          // Mobile only: animate the slide so the iOS edge-swipe settles
          // smoothly on release. Suppressed inline while a drag is live (the
          // overlay must track the finger 1:1). Scoped to transform so it can't
          // re-introduce the width-animation lag the base comment warns about,
          // and gated to mobile so the desktop floating card is unaffected.
          "max-md:transition-transform max-md:duration-200 max-md:ease-out",
          effectiveOpen ? "translate-x-0" : "-translate-x-full",
          // Side by side: an in-flow panel that pushes the chat aside, opening
          // and collapsing by width like the desktop sidebar.
          sideBySide && [
            "max-md:relative max-md:inset-auto max-md:z-auto max-md:shrink-0 max-md:translate-x-0 max-md:overflow-hidden",
            "max-md:transition-[width,opacity] max-md:duration-200 max-md:ease-in-out",
            effectiveOpen ? "max-md:w-80" : "max-md:w-0 max-md:border-0 max-md:opacity-0",
          ],
          // Desktop: a full-height panel flush to the window edge, carrying
          // the brand gradient canvas (see html:not(.dark) .conversations-sidebar
          // in index.css) and separated from the white content by a right
          // divider — no outer margin or rounding. Width (the user-resizable
          // variable) animates →0 to push main; when closed the border
          // collapses too so nothing lingers.
          "md:translate-x-0 md:overflow-hidden",
          // Opening or collapsing slides the width and fades the content in
          // 200 ms, matching the workspace rail (index.css keeps it under
          // reduced motion, where an instant jump of the layout reads worse).
          sidebarMotion && "md:transition-[width,opacity] md:duration-200 md:ease-in-out",
          // Normal desktop flow: relative panel that pushes main. Suppressed while
          // peeking so its `md:inset-auto`/`md:relative` don't override the
          // floating-card positioning below (same `md:` layer, source order wins).
          !peek && "md:relative md:inset-auto",
          open || peek
            ? "md:m-0 md:w-[var(--sidebar-width)] "
            : "md:m-0 md:w-0 md:border-0 md:opacity-0",
          // Peek: float as a card 4px off the viewport edge (capped at 300px wide),
          // ringed and shadowed, sliding+fading in from the left so it reads as an
          // overlay rather than a push.
          peek &&
            "is-peek md:absolute md:inset-2 p-0 md:max-w-[400px] ring-1 ring-border rounded-xl md:shadow-xl animate-in fade-in slide-in-from-left-4 duration-200 ease-out",
          // Click-through while fading in (see peekInteractive above): the
          // click falls through to the header toggle underneath, which pins
          // the sidebar open — what the user aimed for.
          peek && !prefersReducedMotion && !peekInteractive && "pointer-events-none",
        )}
        style={
          {
            "--sidebar-width": `${sidebarWidth}px`,
            ...(keyboardInset > 0 ? { paddingBottom: keyboardInset } : null),
            // Track the finger: map the 0→1 open fraction to translateX
            // -100%→0% and kill the transition so it follows the drag exactly.
            ...(dragging
              ? { transform: `translateX(${(liveDragProgress - 1) * 100}%)`, transition: "none" }
              : null),
          } as CSSProperties
        }
        // Hide from the accessibility tree when closed so screen readers
        // don't see the empty-state contents while focus is elsewhere.
        aria-hidden={!effectiveOpen}
        data-collapsed={!effectiveOpen || undefined}
        data-sidebar-motion={sidebarMotion || undefined}
        data-floating={peek ? "true" : "false"}
      >
        {mobileLayout && effectiveOpen && (
          <OmniGlassSurface
            variant="menu"
            borderRadius={0}
            className="sidebar-glass-surface -z-10"
          />
        )}
        {/* Right-edge resize handle (desktop only), mirroring the right rail's
          left-edge handle. Hidden on mobile, where the sidebar is a
          full-screen overlay with no resize affordance; the parent's ``inert``
          when closed also keeps it from being draggable while collapsed.
          Hidden while peeking too — the peek card is a fixed-width flyout, not
          a resizable panel. */}
        {!peek && (
          <div
            {...resizeHandleProps}
            className={cn(
              "absolute inset-y-0 right-0 z-10 hidden w-1 cursor-col-resize transition-colors hover:bg-primary/30 active:bg-primary/50 md:block",
              // Where the panes float, 48rem and wider, the cursor band spans the gap with no bar.
              floatingPanes &&
                "min-[48rem]:w-[calc(var(--pane-gap)+5px)] min-[48rem]:hover:bg-transparent min-[48rem]:active:bg-transparent",
            )}
          />
        )}
        {inSettings ? (
          <SettingsSidebar
            onNavClick={onNavClick}
            onCollapse={sideBySide ? onClose : undefined}
            harnessesOffered={offersAnyHarness(curatedOutHarnesses)}
            onNavigate={onSearchNavigate}
          />
        ) : (
          <>
            {/* sidebar-header-row is the hook for the macOS Electron shell. It
          reserves the window's top strip for the traffic lights and title-bar
          actions, then keeps this brand row directly below it (see the
          [data-electron-mac] rules in index.css). Browsers and other platforms
          keep the standard single row. */}
            {/* Mobile Search shares the floating chat controls' compact header height. */}
            <div className="sidebar-header-row flex h-11 shrink-0 items-center justify-between px-3 py-1 md:h-12 md:py-0 md:pr-3 md:pl-4">
              {unreadConversations.length > 0 && !selectionMode && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  aria-label="Mark all sessions as read"
                  data-testid="mark-all-sessions-read-mobile"
                  className="relative size-9 shrink-0 rounded-full p-0 after:pointer-events-auto after:absolute after:-inset-1 after:content-[''] md:hidden max-md:text-foreground"
                  onClick={() => markConversationsSeen(unreadConversations)}
                >
                  <MessageCircleCheckIcon className="size-4" />
                </Button>
              )}
              {/* Brand mark doubles as the "home" affordance: clicking it
            returns to `/`, the new-session composer. Without this there
            is no way back to the landing composer once you're inside a
            session. Reuses onNavClick so a plain primary click closes
            the sidebar on mobile (where it's a full-screen overlay) but
            modifier/middle clicks still open `/` in a new tab. */}
              <Link
                to="/"
                onClick={onNavClick}
                data-testid="sidebar-brand"
                componentId="sidebar.home"
                className={cn(
                  "sidebar-brand rounded-none transition-opacity duration-200 ease-[var(--ease-otto)] hover:opacity-70",
                  unreadConversations.length > 0 && !selectionMode && "max-md:hidden",
                )}
              >
                {branding.app_name ? (
                  <span className="text-[15px] font-semibold tracking-tight">
                    {branding.app_name}
                  </span>
                ) : (
                  <img
                    src={omnigentWordmark}
                    alt="Omnigent"
                    data-testid="sidebar-wordmark"
                    className="h-[15px] w-auto shrink-0 translate-y-px max-md:h-[18px] dark:invert"
                  />
                )}
              </Link>
              {isMacElectronShell() && (
                <SidebarSearchButton
                  onOpenSearch={onOpenSearch}
                  className="hidden md:inline-flex"
                  testId="electron-sidebar-search-button"
                />
              )}
              {/* Hidden on the macOS shell, where Search sits by the wordmark and the
            toggle and Back/Forward live in AppShell's title strip. */}
              <SidebarHeaderActions
                expanded={!peek}
                // Side by side, the chat stays in view with no dismiss strip,
                // so the collapse toggle is the tap-to-close affordance.
                showMobileToggle={sideBySide}
                onToggle={toggleSidebar}
                onOpenSearch={onOpenSearch}
                showSettings={false}
              />
            </div>

            <div
              className={cn(
                "flex flex-col gap-px px-2 pt-2 pb-0 max-md:pt-0",
                SIDEBAR_ROW_MOBILE_INSET,
              )}
              data-testid="sidebar-primary-nav"
            >
              {/* "New session" routes to the home composer ("/"), which now owns
            session creation end-to-end (host/workspace/worktree chips +
            send). Rendered as a Link so cmd/middle-click opens it in a new
            tab; onNavClick still closes the sidebar on a plain mobile tap. */}
              <Button
                asChild
                className={cn(
                  // px-2 + gap-2 puts the icon on the sidebar's left (red) column
                  // and the label on the label (blue) column — matching section
                  // headers and project folders. border-0 drops the Button base's
                  // transparent 1px border so the icon lands exactly on that
                  // column, flush with the Inbox row and folder rows.
                  SIDEBAR_ROW,
                  "group/new-session w-full justify-start border-0 font-normal mobile-touch-target",
                  SIDEBAR_HOVER_HIGHLIGHT,
                  isNewChatPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                )}
                variant="ghost"
                data-testid="new-chat-button"
              >
                {/* New session always creates a session the viewer owns, which
              lands under "My sessions" — so snap the tab back there on click
              (the button stays visible on both tabs). */}
                <Link
                  to={newSessionTargetRoute}
                  componentId="sidebar.new_chat"
                  aria-label={`New session in ${newSessionTargetLabel(newSessionTarget)}`}
                  aria-keyshortcuts={newSessionShortcut.aria}
                  onClick={(e) => {
                    switchTab("mine");
                    onNavClick(e);
                  }}
                >
                  <MessageCirclePlusIcon
                    className={cn(
                      "ui-icon",
                      isNewChatPage
                        ? "text-[var(--sidebar-active-foreground)]"
                        : "text-muted-foreground",
                    )}
                  />
                  <span className="min-w-0 flex-1 truncate">New session</span>
                  <span
                    data-testid="new-session-target-label"
                    className="ml-auto max-w-28 truncate text-sm text-muted-foreground transition-opacity group-focus-visible/new-session:opacity-0 [@media((hover:hover)_and_(pointer:fine))]:group-hover/new-session:opacity-0"
                  >
                    {newSessionTargetLabel(newSessionTarget)}
                  </span>
                  <NewSessionShortcutHint />
                </Link>
              </Button>
              {/* Keep Scheduled in the primary nav group with the same row treatment as New session. */}
              {automationsEnabled && (
                <Button
                  asChild
                  className={cn(
                    // Same shared nav-row construct as "New session" / "Inbox" so
                    // the active-pill, hover, insets, icon column, and text weight
                    // all match post-refactor.
                    SIDEBAR_ROW,
                    "w-full justify-start border-0 font-normal mobile-touch-target",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    isTasksPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                  )}
                  variant="ghost"
                  data-testid="scheduled-tasks-nav"
                >
                  <Link to="/tasks" onClick={onNavClick} componentId="sidebar.tasks">
                    <ClockIcon
                      className={cn(
                        "ui-icon",
                        isTasksPage
                          ? "text-[var(--sidebar-active-foreground)]"
                          : "text-muted-foreground",
                      )}
                    />
                    Automations
                  </Link>
                </Button>
              )}
              {workflowsPageEnabled && (
                <Button
                  asChild
                  className={cn(
                    SIDEBAR_ROW,
                    "w-full justify-start border-0 font-normal mobile-touch-target",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    isWorkflowsPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                  )}
                  variant="ghost"
                  data-testid="workflows-nav"
                >
                  <Link to="/workflows" onClick={onNavClick} componentId="sidebar.workflows">
                    <WorkflowIcon
                      className={cn(
                        "ui-icon",
                        isWorkflowsPage
                          ? "text-[var(--sidebar-active-foreground)]"
                          : "text-muted-foreground",
                      )}
                    />
                    Workflows
                  </Link>
                </Button>
              )}
              <Button
                asChild
                variant="ghost"
                className={cn(
                  SIDEBAR_ROW,
                  "w-full justify-start border-0 font-normal mobile-touch-target",
                  SIDEBAR_HOVER_HIGHLIGHT,
                  isInboxPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                )}
                data-testid="inbox-button"
              >
                <Link to="/inbox" onClick={onNavClick} componentId="sidebar.inbox">
                  <InboxIcon
                    className={cn(
                      "ui-icon",
                      isInboxPage
                        ? "text-[var(--sidebar-active-foreground)]"
                        : "text-muted-foreground",
                    )}
                  />
                  Inbox
                  {(inboxCount > 0 || inboxCountIncomplete) && (
                    <span
                      title={
                        inboxCountIncomplete ? "Open Inbox to check older automations." : undefined
                      }
                      aria-label={inboxBadgeLabel(
                        inboxCount,
                        inboxCountIncomplete,
                        inboxCountCapped,
                      )}
                      className={cn(
                        "ml-auto inline-flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[0.75em] font-medium text-[var(--sidebar-active-foreground)] tabular-nums",
                        // The active Inbox row already paints the --sidebar-active wash;
                        // repainting it on the badge would double-composite to a darker fill.
                        isInboxPage ? "bg-transparent" : "bg-[var(--sidebar-active)]",
                      )}
                    >
                      {inboxCount > 0 ? inboxCount : ""}
                      {inboxCountIncomplete || inboxCountCapped ? "+" : ""}
                    </span>
                  )}
                </Link>
              </Button>
              <SpaceSidebarNav active={isSpacePage} onNavigate={onNavClick} />
              {canvasEnabled && (
                <PrimaryNavLink
                  to={navDestinations.canvas.to}
                  label="Canvas"
                  icon={LayoutDashboardIcon}
                  active={isCanvasPage}
                  onClick={onNavClick}
                  componentId="sidebar.canvas"
                  testId="canvas-nav"
                />
              )}
              <ExtensionPrimaryNavigation
                activePageId={activeExtensionPageId}
                onNavigate={onNavClick}
              />
              {taskBoardAvailable(serverInfo) && showTaskBoard && (
                <PrimaryNavLink
                  to="/task-board"
                  label={taskBoardText("board.title")}
                  icon={PanelsTopLeftIcon}
                  active={isTaskBoardPage}
                  onClick={onNavClick}
                  componentId="sidebar.task_board"
                  testId="task-board-nav"
                  trailing={
                    taskBoardNativeAttentionAvailable(serverInfo) ? (
                      <TaskBoardNavBadge isTaskBoardPage={isTaskBoardPage} />
                    ) : undefined
                  }
                />
              )}
              {usageBoardOn && (
                <Button
                  asChild
                  variant="ghost"
                  className={cn(
                    SIDEBAR_ROW,
                    "w-full justify-start border-0 font-normal",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    isUsageBoardPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                  )}
                  data-testid="usage-settings-nav"
                >
                  <Link to="/usage/board" onClick={onNavClick} componentId="sidebar.usage_board">
                    <GaugeIcon
                      className={cn(
                        "ui-icon",
                        isUsageBoardPage
                          ? "text-[var(--sidebar-active-foreground)]"
                          : "text-muted-foreground",
                      )}
                    />
                    {usageText("boardTitle")}
                  </Link>
                </Button>
              )}
              {/* One entry, not two: with the board on, its row is the usage
                  destination and the per-session Usage page stays reachable
                  from the board's cost page and by its own path. */}
              {usagePageEnabled && !usageBoardOn && (
                <Button
                  asChild
                  variant="ghost"
                  className={cn(
                    SIDEBAR_ROW,
                    "w-full justify-start border-0 font-normal mobile-touch-target",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    isUsagePage && SIDEBAR_ACTIVE_HIGHLIGHT,
                  )}
                  data-testid="usage-nav"
                >
                  <Link
                    to={navDestinations.usage.to}
                    onClick={onNavClick}
                    componentId="sidebar.usage"
                  >
                    <WalletIcon
                      className={cn(
                        "ui-icon",
                        isUsagePage
                          ? "text-[var(--sidebar-active-foreground)]"
                          : "text-muted-foreground",
                      )}
                    />
                    Usage
                  </Link>
                </Button>
              )}
              <SystemStatusPrimaryNavLink active={isSystemStatusPage} onClick={onNavClick} />
            </div>

            <div className="relative flex min-h-0 flex-1 flex-col">
              <div
                aria-hidden="true"
                data-testid="sidebar-scroll-divider"
                className={cn(
                  "pointer-events-none absolute inset-x-0 top-0 z-10 h-px bg-border",
                  hasScrolled ? "opacity-100" : "opacity-0",
                )}
              />
              <nav
                ref={setScrollContainer}
                onScroll={(event) => {
                  setHasScrolled(event.currentTarget.scrollTop > 0);
                  markScrolling();
                }}
                className={cn(
                  "relative flex-1 overflow-y-auto overflow-x-hidden touch-pan-y overscroll-x-none px-2 pt-4 pb-3 max-md:pt-1.5 max-md:pb-2",
                  SIDEBAR_ROW_MOBILE_INSET,
                  // Reserve the gutter even when the list fits, so neither the thumb
                  // nor a section collapsing out of overflow reflows the rows.
                  "[scrollbar-gutter:stable] [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-track]:bg-transparent",
                  isScrolling
                    ? "[scrollbar-color:var(--muted-foreground)_transparent] [&::-webkit-scrollbar-thumb]:bg-muted-foreground"
                    : "[scrollbar-color:transparent_transparent] [&::-webkit-scrollbar-thumb]:bg-transparent",
                )}
              >
                <GridSidebar onNavigate={onNavClick} onOpenSidebar={open ? undefined : onOpen} />
                {sidebarData.identityReady ? (
                  <ConversationList
                    conversationsQuery={displayQuery}
                    unreadConversations={unreadConversations}
                    scrollContainerRef={scrollContainerRef}
                    onRowClick={onNavClick}
                    searchQuery=""
                    selectedNewSessionProjectName={selectedNewSessionProjectName}
                    newSessionProjectName={newSessionProjectName}
                    noProjectNewSessionTargetSelected={noProjectNewSessionTargetSelected}
                    onSelectProjectNewSessionTarget={selectProjectTarget}
                    onSelectNoProjectNewSessionTarget={selectNoProjectTarget}
                    projectHomeName={projectHomeName}
                    onOpenProjectHome={projectKanban ? openProjectHome : undefined}
                    activeTab={availableTab}
                    onActiveTabChange={switchTab}
                    multiUser={multiUser}
                    pinnedConversationIds={pinnedConversationIds}
                    pinnedConversations={pinnedFamilyRows}
                    pinReorderEnabled={pinnedFilterHonored}
                    onEnterSelectionMode={enterSelectionMode}
                    selectionMode={selectionMode}
                    selectionScope={selectionScope}
                    selectedIds={selectedIds}
                    onToggleSelected={toggleSelected}
                    onDeselectAll={deselectAll}
                    onExitSelectionMode={exitSelectionMode}
                    getVisibleIdsRef={getVisibleIdsRef}
                    onReorderDraggingChange={setReorderDragging}
                  />
                ) : (
                  <p role="status" className="px-2 py-1 text-muted-foreground text-sm">
                    Loading sessions…
                  </p>
                )}
              </nav>
            </div>
          </>
        )}
        {/* Profile and Settings stay pinned below either sidebar body. Native
            shells add their existing server-switching actions to its menu. */}
        <SidebarServerPicker />
      </aside>
    </>
  );
}

// Memoized so AppShell's frequent re-renders (chatStore status churn during a
// bind) don't re-render the whole sidebar — its props are stable per switch
// (AppShell stabilizes the callbacks with useCallback).
export const Sidebar = memo(SidebarImpl);

const projectDragId = (name: string) => `project-order:${name}`;
/** The sortable/droppable id of one row inside a favorites section. */
const favItemId = (sectionId: string, type: "session" | "project", id: string) =>
  `fav-item:${sectionId}:${type}:${id}`;
type ProjectHeaderDrag = ReturnType<typeof useSortable>;

// Sessions an expanded project folder lists before, and adds per, "Show more".
const SIDEBAR_MOUSE_SENSOR_OPTIONS = { activationConstraint: { distance: 5 } };
const SIDEBAR_TOUCH_SENSOR_OPTIONS = { activationConstraint: { delay: 250, tolerance: 8 } };
const SIDEBAR_DRAG_MEASURING = { droppable: { strategy: MeasuringStrategy.Always } };
const restrictToVerticalAxis: Modifier = ({ transform }) => ({
  ...transform,
  x: 0,
});
const SIDEBAR_VERTICAL_DRAG_MODIFIERS: Modifier[] = [restrictToVerticalAxis];

/**
 * One project folder. Fetches its own sessions server-side (`?project=`) so it
 * shows ALL its members regardless of how far the global sidebar list has been
 * scrolled. It lists `pageSize` rows at a time; "Show more" reveals the next
 * page, fetching another server page once the loaded rows run out. With no
 * `pageSize` (the Appearance setting turned off) it lists every loaded row and
 * loads further server pages as the sidebar scrolls. Lazy: the fetch is gated
 * on `expanded`, so a collapsed folder costs nothing. The collapsed `marker` is
 * supplied by the parent (best-effort, from the globally-loaded window) since a
 * collapsed folder hasn't fetched yet.
 */
interface ProjectFolderOrdering {
  /** Disables the reorder menu items (a section's own order in alphabetical mode). */
  disabled: boolean;
  /** Disables the header sortable; defaults to `disabled`. Dragging stays on
      even when the menu is off, so a folder can still be moved to a section. */
  dragDisabled?: boolean;
  insertion?: "before" | "after";
  move: (destination: "up" | "down" | "top" | "bottom") => void;
  first: boolean;
  last: boolean;
}

function ProjectFolder({
  name,
  projectId,
  placeholder = false,
  includeSharedRuns = false,
  icon,
  windowConversations,
  archived = false,
  activeConversationId,
  expanded,
  active,
  onSelectNewSessionTarget,
  homeActive = false,
  composerActive = false,
  onToggleCollapsed,
  onActivate,
  collapsedFamilies,
  onToggleFamily,
  pinnedConversationIds,
  sessionShortcutSlots,
  activeOverride,
  frozenSortKeys,
  onRowClick,
  onTogglePinned,
  selectionMode,
  selectedIds,
  onToggleSelected,
  onProjectAssigned,
  onProjectRenamed,
  onConversationsLoaded,
  reorderable,
  ordering,
  favoriteItem,
  headerDrag: headerDragOverride,
  projectOrderId,
  folderInstanceKey,
  rowMeta,
  scrollRoot,
  pageSize,
}: {
  reorderable?: boolean;
  /** Absent in a user `projects` section, whose membership order is the
      section's own `projectIds`. */
  ordering?: ProjectFolderOrdering;
  scrollRoot: RefObject<HTMLElement | null>;
  pageSize?: number;
  name: string;
  /** First-class project id, or null for a label-only folder. */
  projectId: string | null;
  /**
   * The default automation folder shown for shared runs before the viewer has
   * that project: nothing is filed, dropped, reordered or edited through it.
   */
  placeholder?: boolean;
  /** Whether other users' automation runs join the default automation folder. */
  includeSharedRuns?: boolean;
  /** Chosen emoji icon (unicode grapheme), or null/absent for the default
      folder glyph. */
  icon?: string | null;
  /** This folder's members from the globally-loaded window (may lag or lead
      the folder's own pages — e.g. a just-moved row carries its optimistic
      membership here before the folder query returns it). */
  windowConversations: Conversation[];
  archived?: boolean;
  /** The active conversation's resolved top-level root id (see
      ConversationSection) — forwarded to the folder's section for row highlight. */
  activeConversationId: string | null;
  expanded: boolean;
  /** Whether the new-session composer is currently scoped to this project. */
  active: boolean;
  /** Select this project as the destination for global new-session actions. */
  onSelectNewSessionTarget: () => void;
  homeActive?: boolean;
  composerActive?: boolean;
  onToggleCollapsed: () => void;
  /** Header click outside its chevron; unset leaves the whole header a collapse toggle. */
  onActivate?: () => void;
  collapsedFamilies: ReadonlySet<string>;
  onToggleFamily: (familyId: string) => void;
  pinnedConversationIds: string[];
  /** Jump slot per numbered row (the first ten the sidebar lists). */
  sessionShortcutSlots?: ReadonlyMap<string, number>;
  activeOverride: ActiveChatOverride | null;
  /** Pointer-inside sort-key freeze shared with the flat list (see
      ConversationList); null while the pointer is outside the list. */
  frozenSortKeys: Map<string, number> | null;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onProjectAssigned?: (projectName: string) => void;
  onProjectRenamed?: (oldName: string, newName: string) => void;
  /** Report this folder's own loaded (rendered) sessions to the parent. The
      folder paginates independently of the global window, so bulk-selection in
      the projects scope must resolve selected rows against these — not the
      global list — or an out-of-window member would silently drop from the
      action. The copy's instance key keeps a favorite copy's rows separate from
      the owning section copy's. */
  onConversationsLoaded?: (
    name: string,
    conversations: Conversation[],
    instanceKey?: string,
    loadedConversations?: Conversation[],
  ) => void;
  /** Set on a favorites copy: the section it sits in and its row index. The
      copy is a reorder target (not a project drop target) and disables its
      header's project-order drag. */
  favoriteItem?: { sectionId: string; index: number };
  /** Overrides the header's own project-order sortable (a favorites copy drags
      as a favorites item instead). */
  headerDrag?: ProjectHeaderDrag;
  /** Overrides the header sortable id so a copy doesn't collide with the
      section copy's `project-order:<name>` registration. */
  projectOrderId?: string;
  /** The folder copy's identity for registration / child row keys. */
  folderInstanceKey?: string;
  /** Per-row identity for a copy whose rows aren't canonical (favorites). */
  rowMeta?: (conversation: Conversation) => ConversationRowMeta;
}) {
  const { registerFolder, sortBy, customOrder, applyLocalResolutions, pinned, viewerId } =
    useSidebarData();
  const pinsAuthoritative = pinned.data?.filterHonored === true;
  const query = useProjectSessions(name, expanded && !placeholder, sortBy, archived);
  const hidePinnedHomeCopies =
    useSidebarLayoutContext()?.layout.sections.some((section) => section.kind === "favorites") ===
    true;
  const watchedRows = useMemo(
    () => query.data?.pages.flatMap((page) => page.data) ?? [],
    [query.data],
  );
  useEffect(() => {
    if (expanded) registerFolder(name, watchedRows, folderInstanceKey);
  }, [expanded, name, watchedRows, registerFolder, folderInstanceKey]);
  useEffect(
    () => () => registerFolder(name, null, folderInstanceKey),
    [expanded, name, registerFolder, folderInstanceKey],
  );
  const conversations = useMemo(() => {
    // Union the folder's own pages with its members from the globally-loaded
    // window, window rows winning: those carry the move overlay
    // (useMoveToProject), so a just-filed session shows here immediately
    // instead of waiting out the PATCH + folder refetch round-trips.
    // Window rows already carry the answer overlay; only the folder's own rows get it here.
    const byId = new Map<string, Conversation>();
    const pinnedSet = new Set(pinnedConversationIds);
    for (const row of applyLocalResolutions(query.data?.pages.flatMap((page) => page.data) ?? []))
      byId.set(row.id, row);
    for (const c of windowConversations) byId.set(c.id, c);
    // Pinning changes where the row is shown, not its project membership.
    return orderSessionFamilies(
      sortConversations(
        [...byId.values()].filter(
          (c) =>
            (c.archived === true) === archived &&
            sessionInSidebarFolder(c, { id: projectId, name }, viewerId, includeSharedRuns) &&
            (archived ||
              !hidePinnedHomeCopies ||
              !isSessionPinned(c, pinnedSet, pinsAuthoritative)),
        ),
        activeOverride,
        frozenSortKeys,
        sortBy,
        customOrder,
      ),
    );
  }, [
    query.data,
    windowConversations,
    hidePinnedHomeCopies,
    pinnedConversationIds,
    pinsAuthoritative,
    applyLocalResolutions,
    activeOverride,
    frozenSortKeys,
    sortBy,
    customOrder,
    archived,
    projectId,
    name,
    viewerId,
    includeSharedRuns,
  ]);
  // Each expansion, archive switch or re-sort restarts the page count and auto-load
  // budget; when paginated, the open session is never left hidden.
  const listScope = JSON.stringify([expanded, archived, sortBy]);
  const display = useSidebarDisplayPagination(
    conversations,
    listScope,
    pageSize,
    query.hasNextPage,
    query.fetchNextPage,
    expanded ? conversations.findIndex((c) => c.id === activeConversationId) : -1,
  );
  const visibleCount = display.rows.length;
  // The project-scoped composer lists a ghost row at the top of the folder, as a
  // nested-agent draft does under its parent, until the session is created.
  const draftRow = useMemo<Conversation | null>(() => {
    if (!composerActive || archived || selectionMode) return null;
    const now = Math.floor(Date.now() / 1000);
    const labels: Record<string, string> = projectId === null ? { [PROJECT_LABEL_KEY]: name } : {};
    return {
      id: `project-draft:${name}`,
      object: "conversation",
      title: "New session",
      created_at: now,
      updated_at: now,
      labels,
      permission_level: null,
      ...(projectId !== null ? { project_id: projectId } : {}),
      provisional: true,
      project_draft_name: name,
    };
  }, [composerActive, archived, selectionMode, name, projectId]);
  const headerActive = onActivate ? homeActive : active;
  // A Show more click records the list's size; the rows it adds slide in once
  // they render (after the next server page, when one is needed).
  const listRef = useRef<HTMLUListElement>(null);
  const growFrom = useRef<{ height: number; count: number } | null>(null);
  useLayoutEffect(() => {
    const from = growFrom.current;
    growFrom.current = null;
    if (from && listRef.current && visibleCount > from.count) {
      slideOpenAppendedRows(listRef.current, from.height, from.count);
    }
  }, [visibleCount]);
  const showMore = () => {
    growFrom.current = { height: listRef.current?.offsetHeight ?? 0, count: visibleCount };
    return display.loadMore();
  };
  const states = useSessionBadgeStates(conversations);
  const startingConversationId = useChatStore((s) =>
    s.status === "streaming" || s.terminalPending ? s.conversationId : null,
  );
  const { showGoalSessionMarkers } = useSessionNavigationPreferences();
  // A collapsed folder keeps showing the open session and its family until you navigate
  // away, so nested sessions stay reachable. Listed rows own their badges, so the header
  // summarizes only the rows it hides.
  const heldRows = expanded
    ? []
    : heldFolderRows(conversations, activeConversationId, collapsedFamilies);
  const heldIds = new Set(orderSessionFamilies(heldRows, collapsedFamilies).map((row) => row.id));
  const isHidden = (_row: unknown, index: number) => !heldIds.has(conversations[index].id);
  const marker = projectMarkerState(
    conversations.filter(isHidden),
    states.filter(isHidden),
    startingConversationId,
    showGoalSessionMarkers,
  );
  // "Show more" carries the badge of the rows it hides, as a collapsed header does.
  const hiddenMarker =
    expanded && visibleCount < conversations.length
      ? projectMarkerState(
          conversations.slice(visibleCount),
          states.slice(visibleCount),
          startingConversationId,
          showGoalSessionMarkers,
        )
      : null;

  // Publish the folder's loaded rows upward so projects-scope bulk selection
  // resolves them (the parent sources its action set from these, not the global
  // paginated window), and the visible count for keyboard and range selection.
  useEffect(() => {
    onConversationsLoaded?.(name, display.rows, folderInstanceKey, conversations);
  }, [name, display.rows, onConversationsLoaded, folderInstanceKey, conversations]);

  // While the first page loads, show a "Loading…" footer instead of the "No
  // chats" empty state (which would otherwise flash before rows arrive).
  const loadingFirstPage = expanded && query.isLoading;

  // The whole folder (collapsed header included) is a drop target: releasing a
  // dragged session anywhere on it files the session into this project. The
  // `project:` prefix keeps the droppable id clear of conversation ids (the
  // draggable ids) and the ungroup sentinel. A favorite project's header has
  // its own sortable target; the folder body still accepts session drops.
  const { setNodeRef, isOver } = useDroppable({
    id: `project:${name}`,
    data: { type: "project", name },
    disabled: placeholder,
  });

  const { actions: menuActions, dialogs: menuDialogs } = useProjectFolderMenu(
    name,
    projectId,
    icon,
    onProjectRenamed,
  );
  // Double-clicking the name renames it inline, as a session row does. The
  // header shows the committed name until the renamed folder replaces this one.
  const renameProject = useRenameProject();
  const [renamingInline, setRenamingInline] = useState(false);
  const [pendingName, setPendingName] = useState<string | null>(null);
  const shownName = pendingName ?? name;
  const commitInlineRename = async (value: string) => {
    setRenamingInline(false);
    const newName = value.trim();
    if (newName === "" || newName === name) return;
    setPendingName(newName);
    try {
      await renameProject.mutateAsync({ id: projectId, oldName: name, newName });
      onProjectRenamed?.(name, newName);
    } catch (error) {
      if (error instanceof ProjectMembersNotMovedError) {
        // The unmoved sessions keep this folder alive under its old name.
        setPendingName(null);
        onProjectRenamed?.(name, newName);
        showToast(error.message);
        return;
      }
      setPendingName(null);
      const message = error instanceof Error ? error.message : String(error);
      showToast(`Couldn't rename the project: ${message}`);
    }
  };

  const ownHeaderDrag = useSortable({
    id: projectOrderId ?? projectDragId(name),
    data: { type: "project-order", name },
    disabled:
      placeholder ||
      headerDragOverride !== undefined ||
      (ordering?.dragDisabled ?? ordering?.disabled ?? true),
  });
  const headerDrag = headerDragOverride ?? ownHeaderDrag;
  const orderedMenuActions = ordering === undefined ? menuActions : { ...menuActions, ordering };

  const enclosingFolder = useMemo(() => ({ id: projectId, name }), [projectId, name]);
  let footer: ReactNode = null;
  if (loadingFirstPage) {
    footer = (
      <div className="pl-6">
        <p
          className={cn(
            SIDEBAR_ROW,
            "flex w-full flex-col justify-center text-left text-muted-foreground",
          )}
        >
          Loading…
        </p>
      </div>
    );
  } else if (query.isError) {
    footer = (
      <div className="pl-6">
        <p className={cn(SIDEBAR_ROW, "flex w-full items-center gap-1 text-left text-destructive")}>
          Couldn't load sessions.
          <button
            type="button"
            className="font-medium underline-offset-4 hover:underline disabled:opacity-50"
            disabled={query.isFetching}
            onClick={() => void query.refetch()}
          >
            Retry
          </button>
        </p>
      </div>
    );
  } else if (pageSize === undefined) {
    footer = (
      <InfiniteScrollSentinel
        hasMore={query.hasNextPage}
        isFetching={query.isFetchingNextPage}
        fetchMore={query.fetchNextPage}
        scrollRoot={scrollRoot}
        scopeKey={listScope}
        indent
      />
    );
  } else if (display.hasMore) {
    footer = (
      <ProjectShowMoreRow
        loading={query.isFetchingNextPage}
        marker={hiddenMarker?.state ?? null}
        onShowMore={showMore}
      />
    );
  }

  const hasSessions = Boolean(draftRow) || display.rows.length > 0;
  const compactEmptyOnMobile =
    expanded && !hasSessions && !loadingFirstPage && !query.isError && !archived && !placeholder;

  return (
    <div
      ref={setNodeRef}
      className={cn(
        "relative rounded-[var(--radius-otto-sm)] transition-colors duration-200 ease-[var(--ease-otto)]",
        expanded && (compactEmptyOnMobile ? "md:mb-2" : "mb-2"),
        // Subtle background tint on drag-over — no border, no shadow. A
        // favorites copy only reorders, so it doesn't take the file highlight.
        favoriteItem === undefined && isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {ordering?.insertion && (
        <span
          data-testid="project-order-insertion"
          className="pointer-events-none absolute inset-x-0 z-10 h-0.5 bg-primary"
          style={ordering.insertion === "before" ? { top: 0 } : { bottom: 0 }}
        />
      )}
      <EnclosingProjectFolderContext.Provider value={enclosingFolder}>
        <ConversationSection
          headerDrag={placeholder ? undefined : headerDrag}
          title={shownName}
          onRenameHeader={
            placeholder || pendingName !== null ? undefined : () => setRenamingInline(true)
          }
          headerEditor={
            renamingInline ? (
              <SidebarEditRow
                initialTitle={name}
                label="Rename project"
                inputTestId="rename-project-inline-input"
                onCommit={(value) => void commitInlineRename(value)}
                onCancel={() => setRenamingInline(false)}
              />
            ) : undefined
          }
          icon={
            icon ? (
              <span className="text-[14px] leading-none">
                <ProjectIconGlyph icon={icon} />
              </span>
            ) : expanded ? (
              <FolderOpenIcon
                className={cn(
                  "ui-icon",
                  headerActive
                    ? "text-[var(--sidebar-active-foreground)]"
                    : "text-muted-foreground",
                )}
              />
            ) : (
              <FolderIcon
                className={cn(
                  "ui-icon",
                  headerActive
                    ? "text-[var(--sidebar-active-foreground)]"
                    : "text-muted-foreground",
                )}
              />
            )
          }
          active={headerActive}
          onSelect={onSelectNewSessionTarget}
          selectionLabel={onActivate ? `Open ${name} board` : `Use ${name} for new sessions`}
          marker={marker.state}
          backgroundActivityCount={marker.backgroundActivityCount}
          muted={menuActions.mute?.muted}
          conversations={draftRow ? [draftRow, ...display.rows] : display.rows}
          heldConversations={expanded ? undefined : [...(draftRow ? [draftRow] : []), ...heldRows]}
          listRef={listRef}
          activeConversationId={activeConversationId}
          pinnedConversationIds={pinnedConversationIds}
          sessionShortcutSlots={sessionShortcutSlots}
          // Projects default collapsed: shown only when explicitly expanded.
          collapsed={!expanded}
          onToggleCollapsed={onToggleCollapsed}
          onActivate={onActivate}
          collapsedFamilies={collapsedFamilies}
          onToggleFamily={onToggleFamily}
          onRowClick={onRowClick}
          onTogglePinned={onTogglePinned}
          selectionMode={selectionMode}
          selectedIds={selectedIds}
          onToggleSelected={onToggleSelected}
          onProjectAssigned={onProjectAssigned}
          rowMeta={rowMeta}
          reorderGroup={
            reorderable && favoriteItem === undefined
              ? `project:${folderInstanceKey ?? name}`
              : undefined
          }
          emptyMessage={
            loadingFirstPage || query.isError ? undefined : archived ? (
              "No archived sessions"
            ) : placeholder ? (
              "No sessions"
            ) : (
              <span className="block">
                No sessions. Start a{" "}
                <Link
                  to={`/?project=${encodeURIComponent(name)}`}
                  className="font-medium text-primary underline-offset-4 hover:underline"
                  onClick={(e) => {
                    e.stopPropagation();
                    if (isPlainNavigationClick(e)) onSelectNewSessionTarget();
                    onRowClick(e);
                  }}
                >
                  new session
                </Link>
                .
              </span>
            )
          }
          indentRows
          compactEmptyOnMobile={compactEmptyOnMobile}
          headerAction={
            placeholder ? undefined : (
              <ProjectFolderActions
                projectName={name}
                projectId={projectId}
                onNavigate={onRowClick}
                onSelectTarget={onSelectNewSessionTarget}
                showNewSessionOnMobile={compactEmptyOnMobile}
                actions={orderedMenuActions}
              />
            )
          }
          headerContextMenu={
            placeholder ? undefined : (
              <ContextMenuContent
                className="min-w-40"
                onCloseAutoFocus={menuActions.onCloseAutoFocus}
              >
                <ProjectFolderMenuItems
                  components={contextBundle}
                  projectName={name}
                  projectId={projectId}
                  onNavigate={onRowClick}
                  onSelectTarget={onSelectNewSessionTarget}
                  actions={orderedMenuActions}
                />
              </ContextMenuContent>
            )
          }
          footer={footer}
        />
      </EnclosingProjectFolderContext.Provider>
      {menuDialogs}
    </div>
  );
}

/**
 * A project ref rendered inside a favorites section: a copy of the project
 * folder that reorders as a `fav-item` and expands under its own
 * `fav:<sectionId>:<name>` key, independent of the folder's section copy. Its
 * rows are copies too, so only the section copy owns project drops / ordering.
 */
function FavoriteProjectCopy({
  entry,
  sectionId,
  index,
  canonicalInstanceKeys,
  expanded,
  onToggleCollapsed,
  collapsedFamilies,
  onToggleFamily,
  windowConversations,
  activeConversationId,
  selectedNewSessionProjectName,
  onSelectProjectNewSessionTarget,
  pinnedConversationIds,
  activeOverride,
  frozenSortKeys,
  scrollRoot,
  sessionShortcutSlots,
  onRowClick,
  onTogglePinned,
  selectionMode,
  selectedIds,
  onToggleSelected,
  onProjectAssigned,
  onConversationsLoaded,
}: {
  entry: ResolvedProjectGroup;
  sectionId: string;
  index: number;
  canonicalInstanceKeys: Map<string, string>;
  expanded: boolean;
  onToggleCollapsed: () => void;
  collapsedFamilies: ReadonlySet<string>;
  onToggleFamily: (familyId: string) => void;
  windowConversations: Conversation[];
  activeConversationId: string | null;
  selectedNewSessionProjectName: string | null;
  onSelectProjectNewSessionTarget: (project: { id: string | null; name: string }) => void;
  pinnedConversationIds: string[];
  activeOverride: ActiveChatOverride | null;
  frozenSortKeys: Map<string, number> | null;
  scrollRoot: RefObject<HTMLElement | null>;
  sessionShortcutSlots?: Map<string, number>;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onProjectAssigned?: (projectName: string) => void;
  onConversationsLoaded?: (
    name: string,
    conversations: Conversation[],
    instanceKey?: string,
    loadedConversations?: Conversation[],
  ) => void;
}) {
  const projectFolderCollapse = useProjectFolderCollapse();
  const projectFolderPageSize = useProjectFolderPageSize();
  const group = entry.group;
  const headerDrag = useSortable({
    id: favItemId(sectionId, "project", group.id ?? group.name),
    data: {
      type: "fav-item",
      sectionId,
      refType: "project",
      refId: group.id ?? group.name,
      index,
      label: group.name,
    },
  });
  const rowMeta = (conversation: Conversation): ConversationRowMeta => {
    const key = `fav:${sectionId}:${conversation.id}`;
    const isCanonical = canonicalInstanceKeys.get(conversation.id) === key;
    return { instanceKey: isCanonical ? conversation.id : key, canonical: isCanonical };
  };
  return (
    <ProjectFolder
      collapsedFamilies={collapsedFamilies}
      onToggleFamily={onToggleFamily}
      scrollRoot={scrollRoot}
      sessionShortcutSlots={sessionShortcutSlots}
      pageSize={projectFolderCollapse ? projectFolderPageSize : undefined}
      name={group.name}
      projectId={group.id}
      icon={group.icon}
      windowConversations={windowConversations}
      activeConversationId={activeConversationId}
      expanded={expanded}
      active={selectedNewSessionProjectName === group.name}
      onSelectNewSessionTarget={() =>
        onSelectProjectNewSessionTarget({ id: group.id, name: group.name })
      }
      onToggleCollapsed={onToggleCollapsed}
      pinnedConversationIds={pinnedConversationIds}
      activeOverride={activeOverride}
      frozenSortKeys={frozenSortKeys}
      onRowClick={onRowClick}
      onTogglePinned={onTogglePinned}
      selectionMode={selectionMode}
      selectedIds={selectedIds}
      onToggleSelected={onToggleSelected}
      onProjectAssigned={onProjectAssigned}
      onConversationsLoaded={onConversationsLoaded}
      favoriteItem={{ sectionId, index }}
      headerDrag={headerDrag}
      projectOrderId={`fav-project-own:${sectionId}:${group.id ?? group.name}`}
      folderInstanceKey={`fav:${sectionId}`}
      rowMeta={rowMeta}
    />
  );
}

// Timed like the file tree's row fade.
const SHOW_MORE_MOTION: KeyframeAnimationOptions = {
  duration: 180,
  easing: "cubic-bezier(0.4, 0, 0.2, 1)",
};

/** Ease a list open from `fromHeight` while its rows past `fromCount` fade in. */
function slideOpenAppendedRows(list: HTMLElement, fromHeight: number, fromCount: number) {
  if (typeof list.animate !== "function") return;
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
  const toHeight = list.offsetHeight;
  if (toHeight <= fromHeight) return;
  // Clip while it grows so the new rows don't paint over what follows.
  list.animate(
    [
      { height: `${fromHeight}px`, overflow: "hidden" },
      { height: `${toHeight}px`, overflow: "hidden" },
    ],
    SHOW_MORE_MOTION,
  );
  for (const row of Array.from(list.children).slice(fromCount)) {
    row.animate([{ opacity: 0 }, { opacity: 1 }], SHOW_MORE_MOTION);
  }
}

/**
 * A project folder's "Show more" row, aligned with the folder's session rows.
 * `marker` is the badge of the sessions it hides.
 */
function ProjectShowMoreRow({
  loading,
  marker,
  onShowMore,
}: {
  loading: boolean;
  marker: SessionState | null;
  onShowMore: () => unknown;
}) {
  return (
    <div className="pl-6">
      {/* aria-disabled, not disabled, so keyboard focus survives a page load. */}
      <button
        type="button"
        data-testid="project-show-more"
        aria-disabled={loading || undefined}
        onClick={() => {
          if (!loading) void onShowMore();
        }}
        className={cn(
          SIDEBAR_ROW,
          "relative flex w-full cursor-pointer items-center text-left text-muted-foreground transition-colors aria-disabled:cursor-default",
          SIDEBAR_HOVER_HIGHLIGHT,
        )}
      >
        {loading ? (
          <>
            <Loader2Icon aria-hidden className="size-3 animate-spin" />
            Loading…
          </>
        ) : (
          "Show more"
        )}
        {marker && !loading && (
          <span
            className={cn(
              "-translate-y-1/2 pointer-events-none absolute top-1/2 right-1 flex h-5 items-center",
              isDotMarker(marker) && SESSION_STATE_DOT_SLOT_CLASS,
            )}
          >
            <SessionStateBadge state={marker} inSidebar />
          </span>
        )}
      </button>
    </div>
  );
}

interface ConversationListProps {
  conversationsQuery: SidebarListQuery;
  unreadConversations: Conversation[];
  // The scrollable ancestor, used as the infinite-scroll observer root.
  scrollContainerRef: RefObject<HTMLElement | null>;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  searchQuery: string;
  /** Persisted target, overridden while an explicit new-session route is open. */
  selectedNewSessionProjectName: string | null;
  newSessionProjectName: string | null;
  noProjectNewSessionTargetSelected: boolean;
  onSelectProjectNewSessionTarget: (project: { id: string | null; name: string }) => void;
  onSelectNoProjectNewSessionTarget: () => void;
  /** Project whose home page is open, if any. */
  projectHomeName: string | null;
  /** Opens a project's home; when set, clicking a project row opens it instead of toggling. */
  onOpenProjectHome?: (project: { id: string | null; name: string }) => void;
  activeTab: SidebarTab;
  onActiveTabChange: (tab: SidebarTab) => void;
  /** Multi-user server; gates the "Shared" filter option. */
  multiUser: boolean;
  pinnedConversationIds: string[];
  // The server-authoritative pinned sessions, so a pinned session that sits
  // outside the loaded pagination window still renders in the Pinned section.
  pinnedConversations: Conversation[];
  // False against a server that can't store pins (they live in localStorage,
  // which has no order), so drag-to-reorder is off there.
  pinReorderEnabled: boolean;
  onEnterSelectionMode: (scope: SelectionScope) => void;
  selectionMode: boolean;
  selectionScope: SelectionScope;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onDeselectAll: () => void;
  onExitSelectionMode: () => void;
  getVisibleIdsRef: RefObject<() => string[]>;
  onReorderDraggingChange?: (dragging: boolean) => void;
}

// A project folder and the rows it holds. The sidebar resolves each layout
// section once into this shape so the render loop, keyboard order, polling and
// shift-select all walk the same projection.
interface SidebarProjectGroup {
  id: string | null;
  name: string;
  icon?: string | null;
  /** Shown for shared automation runs when the viewer has no such project. */
  placeholder?: boolean;
  conversations: Conversation[];
}

interface ResolvedProjectGroup {
  group: SidebarProjectGroup;
  /** The folder's own rendered rows, falling back to the global window subset. */
  rows: Conversation[];
  /** Set on a favorites project copy: its rows' instance-key prefix. */
  instanceKeyPrefix?: string;
}

interface ResolvedSection {
  section: SidebarSectionDef;
  collapsed: boolean;
  groups: ResolvedProjectGroup[];
  flatSessions: Conversation[];
  /** Favorites: the ordered refs (sessions + projects) the section renders. */
  favoriteOrder?: FavoriteRef[];
}

/** Per-row identity for a section that may render a session more than once. */
interface ConversationRowMeta {
  /** Unique dnd id for this copy; equals the session id on the canonical copy. */
  instanceKey: string;
  /** Whether this copy owns the active-row scroll / drag registration. */
  canonical: boolean;
  /** Trailing muted project name, set on recent copies. */
  projectLabel?: string;
  /** Favorites copy: registers the pin-reorder target and drags to reorder pins. */
  pinReorderCopy?: boolean;
  /** Sessions copy: still drags (to file / unfile) even when non-canonical. */
  moveCopy?: boolean;
  dragDisabled?: boolean;
  /** Top-area copy (recent): clicking opens the session without scrolling the sidebar. */
  suppressScrollOnClick?: boolean;
}

/** A freshly created favorites section; empty, so every pin renders in pin order. */
function newFavoritesSection(): SidebarSectionDef {
  return { id: newSectionId(), kind: "favorites", name: "Favorites", maxRows: 10, items: [] };
}

/** Ensure exactly one favorites section, created at the top when none exists. */
function ensureFavoritesSection(current: SidebarLayout): SidebarLayout {
  return insertSection(current, newFavoritesSection());
}

/** Re-insert a session ref at its old slot, but leave the implicit default favorites untouched. */
function insertFavoriteRefAt(
  current: SidebarLayout,
  ref: FavoriteRef,
  index: number,
): SidebarLayout {
  const favorites = current.sections.find((section) => section.kind === "favorites");
  if (favorites === undefined || favorites.implicit === true) return current;
  const items = favorites.items ?? [];
  if (items.some((item) => item.type === ref.type && item.id === ref.id)) return current;
  const at = Math.max(0, Math.min(index, items.length));
  const next = [...items.slice(0, at), ref, ...items.slice(at)];
  return {
    ...current,
    sections: current.sections.map((section) =>
      section.id === favorites.id ? { ...section, items: next } : section,
    ),
  };
}

/**
 * Reorder a favorites section's stored `items` to the moved resolved order
 * `moved`, replacing each still-resolved ref in place. A ref that no longer
 * resolves (a deleted project, a session unpinned elsewhere) keeps its position;
 * a `moved` entry with no stored counterpart (a pin that had no ref) appends.
 */
function reorderFavoriteItems(
  stored: readonly FavoriteRef[],
  moved: readonly FavoriteRef[],
  isResolved: (ref: FavoriteRef) => boolean,
): FavoriteRef[] {
  const items: FavoriteRef[] = [];
  let cursor = 0;
  for (const ref of stored) {
    if (!isResolved(ref)) {
      items.push(ref);
      continue;
    }
    items.push(moved[cursor] ?? ref);
    cursor += 1;
  }
  for (; cursor < moved.length; cursor += 1) {
    const ref = moved[cursor];
    if (ref !== undefined) items.push(ref);
  }
  return items;
}

/**
 * The session a favorites drag anchors on for the pin-timestamp rewrite: the
 * session the moved one lands beside. A downward move lands the moved session
 * just after its anchor, so the anchor is the nearest session before it; an
 * upward move lands it just before, so the anchor is the nearest session after.
 * A project-ref target holds no pin slot, so the anchor is the nearest session
 * on that side.
 */
function favoriteReorderAnchor(
  order: readonly FavoriteRef[],
  id: string,
  downward: boolean,
): string | null {
  const index = order.findIndex((ref) => ref.type === "session" && ref.id === id);
  if (index < 0) return null;
  if (downward) {
    for (let i = index - 1; i >= 0; i -= 1) {
      const ref = order[i];
      if (ref !== undefined && ref.type === "session") return ref.id;
    }
  } else {
    for (let i = index + 1; i < order.length; i += 1) {
      const ref = order[i];
      if (ref !== undefined && ref.type === "session") return ref.id;
    }
  }
  return null;
}

const ignoreChatStore = () => () => {};

/**
 * The open conversation while it starts up — a send in flight or its terminal
 * launching, before the server reports `running` (the row's `isStartingUp`).
 * Disabled: null and no subscription.
 */
function useStartingConversationId(enabled: boolean): string | null {
  return useSyncExternalStore(enabled ? useChatStore.subscribe : ignoreChatStore, () => {
    if (!enabled) return null;
    const s = useChatStore.getState();
    return s.status === "streaming" || s.terminalPending ? s.conversationId : null;
  });
}

/** Empty host list fallback so ConversationList keeps a stable reference before query data loads. */
const EMPTY_HOSTS: Host[] = [];

/** What the sidebar publishes for Next and Previous session while QuickPick is off. */
const NO_LISTED_SESSIONS: readonly string[] = [];

function ConversationList({
  conversationsQuery,
  unreadConversations,
  scrollContainerRef,
  onRowClick,
  searchQuery,
  selectedNewSessionProjectName,
  newSessionProjectName,
  noProjectNewSessionTargetSelected,
  onSelectProjectNewSessionTarget,
  onSelectNoProjectNewSessionTarget,
  projectHomeName,
  onOpenProjectHome,
  activeTab,
  onActiveTabChange,
  multiUser,
  pinnedConversationIds,
  pinnedConversations,
  pinReorderEnabled,
  onEnterSelectionMode,
  selectionMode,
  selectionScope,
  selectedIds,
  onToggleSelected,
  onDeselectAll,
  onExitSelectionMode,
  getVisibleIdsRef,
  onReorderDraggingChange,
}: ConversationListProps) {
  const serverInfo = useServerInfo();
  const grids = useGridSessions();
  const nestedDrafts = useNestedSessionDrafts();
  const draftQueryClient = useQueryClient();
  const [collapsedFamilies, setCollapsedFamilies] = useState<Set<string>>(
    () => new Set(readStoredStringList(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY)),
  );
  useEffect(() => {
    writeStoredStringList(
      COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
      [...collapsedFamilies].slice(-MAX_STORED_COLLAPSED_SESSION_FAMILIES),
    );
  }, [collapsedFamilies]);
  const toggleFamily = useCallback((familyId: string) => {
    setCollapsedFamilies((previous) => {
      const next = new Set(previous);
      if (next.has(familyId)) next.delete(familyId);
      else next.add(familyId);
      return next;
    });
  }, []);
  // Row-invariant values resolved once here and shared with rows via context
  // (see IsMobileContext etc.), so each row doesn't run its own copy.
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const isMobile = useIsMobileViewport();
  const { layout, saveLayout } = useSidebarLayout();
  // Host metadata is shared by every row tooltip. Resolve it once at the list
  // owner so ordinary rows do not each create their own polling observer.
  const { data: hosts = EMPTY_HOSTS, isLoading: hostsLoading } = useHosts({ includeSandbox: true });
  const hostsById = useMemo(
    () => new Map(hosts.map((host) => [host.host_id, host] as const)),
    [hosts],
  );
  const defaultProjectHostId =
    hosts.find((host) => host.status === "online" && !host.sandbox_provider)?.host_id ?? null;
  // Grouping / ordering / show options from the filter menu, seeded from the
  // persisted per-device preference. With the release flag off the sidebar
  // keeps its default layout and ignores any stored choice.
  const groupingUi = isFeatureEnabled(serverInfo, "sidebar_grouping_ui");
  const {
    view,
    updateView: saveView,
    sortBy,
    customOrder,
    loadedRows,
    pinsIncludeShared,
    pinned: pinnedQuery,
    sharedActive,
    splitShared,
    viewerId,
    resolvedViewerId,
  } = useSidebarData();
  const updateView = useStableCallback((patch: Partial<SidebarViewPreferences>) => {
    // Regrouping swaps which sections (and selection scopes) exist, so leave
    // selection the way a Display switch does.
    if (patch.grouping !== undefined && patch.grouping !== view.grouping && selectionMode) {
      onExitSelectionMode();
    }
    // Custom restores its saved positions, or starts from the order on screen.
    const custom =
      patch.ordering === "custom" && !view.custom
        ? startCustomOrder(sidebarBaseOrdering(view), orderingRows(), activeOverride, frozenKeys)
        : undefined;
    saveView(custom ? { ...patch, custom } : patch);
  });
  // The filter menu's choices, which ⌘K offers as settings running the menu's handlers.
  const viewChoices = useMemo(
    () =>
      sidebarViewChoices({
        filter: activeTab,
        multiUser,
        view: groupingUi ? view : null,
        onFilterChange: onActiveTabChange,
        onViewChange: updateView,
      }),
    [activeTab, multiUser, groupingUi, view, onActiveTabChange, updateView],
  );
  const viewCommands = useMemo(() => sidebarViewCommands(viewChoices), [viewChoices]);
  useQuickPickPaletteCommands("sidebar-view", "Session list", viewCommands);
  const grouped = view.grouping !== "default";
  const harnessLabels = useHarnessLabels(view.grouping === "harness");
  const harnessLabel = useCallback(
    (c: Conversation) =>
      nativeCodingAgentForSession(c)?.displayName ??
      harnessLabels[c.harness ?? ""] ??
      (c.harness || "Unknown harness"),
    [harnessLabels],
  );
  // Status buckets read the unread mirror and the drafts store; only a status
  // view subscribes, so other views don't re-render the list on those writes.
  const statusView = view.grouping === "status";
  const unseenTick = useUnseenTick(statusView);
  const draftIds = useSessionDraftIds(statusView);
  const startingId = useStartingConversationId(statusView);
  const mutedProjects = useMutedProjects();
  const { conversationId: openedId } = useParams<{ conversationId: string }>();
  const activeId = useChatStore((s) =>
    s.continuousRoute && s.continuousRoute.openedId === openedId
      ? s.continuousRoute.activeId
      : openedId,
  );
  const activeRouteKey = activeId ?? "";
  const activeSessionHydrating = useChatStore((s) => {
    if (!activeId || isTempConvId(activeId)) return false;
    return s.loadingConversation || s.conversationId !== activeId;
  });
  const [worktreeStatusReadyRoute, setWorktreeStatusReadyRoute] = useState<string | null>(null);
  useEffect(() => {
    if (activeSessionHydrating) {
      setWorktreeStatusReadyRoute(null);
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    const frame = requestAnimationFrame(() => {
      timer = setTimeout(() => setWorktreeStatusReadyRoute(activeRouteKey), 0);
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(timer);
    };
  }, [activeSessionHydrating, activeRouteKey]);
  const worktreeStatusReady =
    !activeSessionHydrating && worktreeStatusReadyRoute === activeRouteKey;
  const rebasePath = useRebasePath();
  // Resolve the active conversation's top-level root once here (rows get a plain
  // `isActive` prop, not their own query). Falls back to the raw id while the
  // parent walk loads — a top-level session resolves to itself.
  const activeRootSessionId = useActiveRootSessionId(activeId ?? null);
  const resolvedActiveId = activeRootSessionId ?? activeId ?? null;
  // All loaded conversations from the single paginated list (for the flat
  // session list; pinned rows are merged in from the server pinned query).
  const pagedConversations = useMemo(
    () => conversationsQuery.data?.pages.flatMap((page) => page.data) ?? [],
    [conversationsQuery.data],
  );
  // Always list the open session (archived, or older than the loaded pages) from
  // its own row until a list page carries it. Wait for the first page, or the row
  // sits alone at the top, then moves down without being scrolled into view.
  const openSessionMissing =
    activeRootSessionId !== null &&
    !conversationsQuery.isLoading &&
    !pagedConversations.some((c) => c.id === activeRootSessionId) &&
    !pinnedConversations.some((c) => c.id === activeRootSessionId);
  const openSessionRow = useOpenSessionRow(openSessionMissing ? activeRootSessionId : null);
  const missingDraftRows = [
    ...new Set(
      nestedDrafts.flatMap((draft) => [
        draft.source.id,
        draft.source.family?.representative_id,
        ...(draft.created ? [draft.id] : []),
      ]),
    ),
  ].filter(
    (id): id is string =>
      !!id &&
      ![...pagedConversations, ...pinnedConversations, ...loadedRows].some(
        (row) => row.id === id && row.family,
      ),
  );
  const draftBackfills = useQueries({
    queries: missingDraftRows.map((id) => ({
      queryKey: ["conversation-backfill", id],
      queryFn: () => fetchConversationById(id, draftQueryClient),
      staleTime: 30_000,
      retry: 2,
    })),
    combine: (queries) =>
      queries.flatMap((query, index) =>
        query.isSuccess ? [{ id: missingDraftRows[index], row: query.data }] : [],
      ),
  });
  const draftRows = useMemo(
    () =>
      draftBackfills.flatMap(({ id, row }) =>
        row && row.id === id && (row.owner || isOwnerLevel(row.permission_level)) ? [row] : [],
      ),
    [draftBackfills],
  );
  const authoritativeRows = useMemo(() => {
    const pinRows = pinnedQuery.data?.filterHonored ? pinnedConversations : EMPTY_CONVERSATIONS;
    const pinnedSessions = new Map(pinRows.map((row) => [row.id, row]));
    const pinnedFamilies = new Map(
      pinRows.flatMap(({ family }) => (family ? [[family.id, family] as const] : [])),
    );
    const listRows = dedupeConversationsById([
      ...pagedConversations,
      ...pinnedConversations,
      ...(openSessionRow ? [openSessionRow] : []),
    ]);
    return dedupeConversationsById([
      ...listRows.map((row) => {
        // The pin response can already know the next representative after
        // archive while the normal list still carries the old family shape.
        const family =
          pinnedSessions.get(row.id)?.family ??
          (row.family ? pinnedFamilies.get(row.family.id) : undefined);
        if (family) return { ...row, family };
        if (row.family) return row;
        return draftRows.find((detail) => detail.id === row.id && detail.family) ?? row;
      }),
      ...draftRows,
    ]);
  }, [
    pagedConversations,
    pinnedConversations,
    pinnedQuery.data?.filterHonored,
    openSessionRow,
    draftRows,
  ]);
  const unavailableDraftRows = useMemo(
    () =>
      new Set([
        ...draftBackfills.flatMap(({ id, row }) =>
          !row || row.archived || (!row.owner && !isOwnerLevel(row.permission_level)) ? [id] : [],
        ),
        ...authoritativeRows.filter((row) => row.archived).map((row) => row.id),
      ]),
    [draftBackfills, authoritativeRows],
  );
  const allConversations = useMemo(
    () => withNestedSessionDrafts(authoritativeRows, nestedDrafts, unavailableDraftRows),
    [authoritativeRows, nestedDrafts, unavailableDraftRows],
  );
  useEffect(() => {
    const knownRows = [
      ...pagedConversations,
      ...pinnedConversations,
      ...(openSessionRow ? [openSessionRow] : []),
      ...loadedRows,
    ];
    for (const draft of nestedDrafts) {
      if (
        unavailableDraftRows.has(draft.id) ||
        (!draft.creating && unavailableDraftRows.has(draft.source.id)) ||
        (draft.created && knownRows.some((row) => row.id === draft.id && row.family))
      ) {
        removeNestedSessionDraft(draftQueryClient, draft.key);
      }
    }
  }, [
    nestedDrafts,
    pagedConversations,
    pinnedConversations,
    openSessionRow,
    loadedRows,
    unavailableDraftRows,
    draftQueryClient,
  ]);
  const groupOrder = useMemo<readonly string[]>(
    () =>
      view.grouping === "harness"
        ? [...new Set(allConversations.map(harnessLabel))].sort((a, b) => a.localeCompare(b))
        : view.grouping === "status"
          ? STATUS_BUCKETS
          : DATE_BUCKETS.map((bucket) => `${GROUPING_LABELS[view.grouping]} ${bucket}`),
    [view.grouping, allConversations, harnessLabel],
  );
  const workingIds = useSidebarWorkingIds(allConversations, startingId, statusView);

  // Project folders ({ id, name }) for grouping sessions — first-class id
  // and/or the legacy omni_project label, unioned server-side.
  const { data: projects = [] } = useProjects();
  const { data: allProjects = [] } = useQuery({
    queryKey: ["projects", "with-archived"],
    queryFn: () => listProjects({ includeArchived: true }),
    staleTime: 30_000,
  });
  const archivedProjectCount = allProjects.filter((project) => !!project.archived_at).length;
  const projectOrder = useProjectOrder();
  const saveOrder = useSaveProjectOrder();
  const [draggedProject, setDraggedProject] = useState<string | null>(null);
  const [draggedSection, setDraggedSection] = useState<string | null>(null);
  // A favorite project copy being dragged to reorder inside the favorites
  // section (distinct from `draggedProject`, which moves between sections).
  const [draggedFavorite, setDraggedFavorite] = useState<{ refId: string; label: string } | null>(
    null,
  );
  const dragOrigin = useRef<{ left: number; top: number; width: number } | undefined>(undefined);
  const [overProject, setOverProject] = useState<string | null>(null);
  const [overSection, setOverSection] = useState<string | null>(null);
  const [overPin, setOverPin] = useState<string | null>(null);
  const [pinBelow, setPinBelow] = useState(false);
  const { mutateAsync: pinAt } = useTogglePinnedConversation();
  // Pin writes don't overlap (the hooks refuse one while another saves), so the
  // pinned rows stop taking drops until the current write settles.
  const pinWriting = useIsMutating({ mutationKey: PIN_WRITE_MUTATION_KEY }) > 0;
  const { mutate: reorderPins } = useReorderPinnedConversations();
  // Pin (server) plus the favorites layout in one action. The pin path owns the
  // cap / ownership checks and the optimistic cache move; the layout is touched
  // only once the pin is accepted — a refused or failed pin leaves it untouched.
  // A session add needs no ref (an unreferenced pin already appends in pin
  // order), so it only creates a favorites section when none exists; a remove
  // drops the ref only when one exists and the section is explicit.
  const pinFavorite = useStableCallback((id: string) => {
    pinAt({ id, pinned: true })
      .then(() => saveLayout(ensureFavoritesSection))
      .catch(() => {});
  });
  const unpinFavorite = useStableCallback((id: string) => {
    // Remember where the session's ref sat when the drop removes it, so an
    // Undo can restore it among the section's project refs, not append it.
    let removed: { ref: FavoriteRef; index: number } | null = null;
    unpinWithUndo(
      queryClient,
      pinAt,
      id,
      pinnedConversations.find((c) => c.id === id),
      () => {
        saveLayout((current) => {
          const favorites = current.sections.find((section) => section.kind === "favorites");
          if (favorites === undefined || favorites.implicit === true) return current;
          const items = favorites.items ?? [];
          const index = items.findIndex((ref) => ref.type === "session" && ref.id === id);
          if (index < 0) return current;
          removed = { ref: items[index]!, index };
          return removeFavorite(current, { type: "session", id });
        });
      },
      () => {
        if (removed === null) return;
        const { ref, index } = removed;
        saveLayout((current) => insertFavoriteRefAt(current, ref, index));
      },
    );
  });
  const favoriteActions = useMemo(
    () => ({ add: pinFavorite, remove: unpinFavorite }),
    [pinFavorite, unpinFavorite],
  );
  const sidebarLayoutContextValue = useMemo(
    () => ({
      layout,
      saveLayout,
      addFavorite: favoriteActions.add,
      removeFavorite: favoriteActions.remove,
    }),
    [layout, saveLayout, favoriteActions],
  );

  // Any pin path (quick button, mobile Pin item, hotkeys, favorites menu)
  // routes through here.
  const handleTogglePinned = useStableCallback((conversationId: string) => {
    if (pinnedConversationIds.includes(conversationId)) unpinFavorite(conversationId);
    else pinFavorite(conversationId);
  });
  const moveProject = (name: string, destination: ProjectMoveDestination) => {
    if (saveOrder.isPending) return;
    const from = projects.findIndex((p) => p.name === name);
    const to =
      destination === "top"
        ? 0
        : destination === "bottom"
          ? projects.length - 1
          : destination === "up"
            ? from - 1
            : from + 1;
    if (from < 0 || to < 0 || to >= projects.length || from === to) return;
    saveOrder.mutate(arrayMove(projects, from, to));
  };

  // id → name for the rows' project_id lookup, built once here and shared via
  // context so a row doesn't subscribe to useProjects() itself.
  const projectNamesById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of projects) {
      if (p.id !== null) map.set(p.id, p.name);
    }
    return map;
  }, [projects]);

  // id → emoji icon for rows that want to show the real project glyph (e.g. the
  // pinned flyout); built alongside the names map and shared the same way.
  const projectIconsById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of projects) {
      if (p.id !== null && p.icon) map.set(p.id, p.icon);
    }
    return map;
  }, [projects]);

  const [optimisticActiveId, setOptimisticActiveId] = useState<string | null>(null);
  const suppressedScrollIdRef = useRef<string | null>(null);
  useEffect(() => setOptimisticActiveId(null), [activeId]);
  const activateRow = useStableCallback(
    (id: string, event: MouseEvent<HTMLAnchorElement>, href: string, suppressScroll = false) => {
      if (!isPlainPrimaryClick(event)) return;
      suppressedScrollIdRef.current = suppressScroll ? id : null;
      setOptimisticActiveId(id);
      if (href === `/c/${id}`) switchSessionBeforeNavigate(id, rebasePath);
    },
  );
  const displayedActiveId = optimisticActiveId ?? resolvedActiveId;
  const currentActiveId = activeId ?? displayedActiveId;
  useEffect(() => {
    if (suppressedScrollIdRef.current !== currentActiveId) {
      suppressedScrollIdRef.current = null;
    }
  }, [currentActiveId]);
  // Freeze the open chat's sort key until you navigate away, so sending doesn't reorder it.
  const [activeOverride, setActiveOverride] = useState<ActiveChatOverride | null>(null);
  useEffect(() => {
    setActiveOverride((prev) => computeNextActiveOverride(activeId, allConversations, prev));
  }, [activeId, allConversations]);

  // While the pointer is inside the list OR a rename edit is open, pin every
  // row's sort key so background updated_at bumps can't reorder rows under
  // the cursor / around the edit input — a row sliding into place
  // mid-interaction receives the click / right-click and the rename it
  // triggers, hitting a session the user never aimed at; a reorder during an
  // edit can move (and blur) the input, committing a half-typed title. The
  // map accumulates keys lazily inside sortConversations (a render-time ref
  // write) and is cleared once neither hold is active, when the order snaps
  // back to reality.
  const frozenKeysRef = useRef<Map<string, number>>(new Map());
  // Status buckets freeze the same way, so a turn finishing under the cursor
  // doesn't move its row to another group.
  const frozenStatusRef = useRef<Map<string, StatusBucket>>(new Map());
  const [pointerInside, setPointerInside] = useState(false);
  const [editingIds, setEditingIds] = useState<ReadonlySet<string>>(() => new Set());
  const reportRowEditing = useCallback((id: string, editing: boolean) => {
    setEditingIds((prev) => {
      if (prev.has(id) === editing) return prev;
      const next = new Set(prev);
      if (editing) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);
  const orderFrozen = pointerInside || editingIds.size > 0;
  const frozenKeys = orderFrozen ? frozenKeysRef.current : null;
  const frozenStatus = orderFrozen ? frozenStatusRef.current : null;
  useEffect(() => {
    if (orderFrozen) return;
    frozenKeysRef.current.clear();
    frozenStatusRef.current.clear();
  }, [orderFrozen]);
  useEffect(() => {
    frozenKeysRef.current.clear();
    frozenStatusRef.current.clear();
    setPointerInside(false);
  }, [sortBy, view.grouping]);

  // Rows a Custom order places: the list on screen plus the provider's pins and folders.
  const orderingRows = () =>
    dedupeConversationsById([...allConversations, ...loadedRows]).filter((row) => !row.provisional);
  // A move from Created/Updated starts Custom from the order on screen.
  const reorderSessions = useStableCallback((fromId: string, toId: string) => {
    const rows = orderingRows();
    const order =
      (view.ordering === "custom" && view.custom) ||
      startCustomOrder(sidebarBaseOrdering(view), rows, activeOverride, frozenKeys);
    const custom = moveCustomOrder(order, rows, fromId, toId, activeOverride, frozenKeys);
    if (custom) saveView({ ordering: "custom", custom });
  });
  const reorderable = groupingUi && !selectionMode;
  // Other users' automation runs join the default automation folder. My sessions
  // takes them from the shared rows already loaded, so none show when those aren't.
  const includeSharedRuns = activeTab !== "mine" || sharedActive;
  const mineSharedRuns = useMemo(
    () =>
      activeTab === "mine" && includeSharedRuns
        ? loadedRows.filter((c) => c.archived !== true && isSharedAutomationRun(c, viewerId))
        : EMPTY_CONVERSATIONS,
    [activeTab, includeSharedRuns, loadedRows, viewerId],
  );

  // Build sections: Pinned and Archived are peeled off; the rest splits into
  // the viewer's own sessions (Chats) and ones shared with them. Archived
  // sessions render in their own group at the bottom (below "Shared with
  // me"); a pinned-then-archived session shows under Archived, not Pinned.
  const pinnedSet = useMemo(() => new Set(pinnedConversationIds), [pinnedConversationIds]);
  const pinsAuthoritative = pinnedQuery.data?.filterHonored === true;
  const isVisiblePin = useCallback(
    (row: Conversation) =>
      (pinsIncludeShared || isOwnedByViewer(row, viewerId)) &&
      isSessionPinned(row, pinnedSet, pinsAuthoritative),
    [pinsIncludeShared, viewerId, pinnedSet, pinsAuthoritative],
  );
  // Removing Favorites must reveal existing server pins in their home lists.
  const hidePinnedHomeCopies = layout.sections.some((section) => section.kind === "favorites");
  const loadedSections = useMemo(() => {
    // Merge the server pinned set in, so a pinned session outside the loaded
    // paginated window still renders. Dedupe by id: a pinned session is usually
    // also present in the paginated list, and merging both would render it twice.
    const allWithPinned = dedupeConversationsById([...allConversations, ...pinnedConversations]);
    const notArchived = allWithPinned.filter((c) => c.archived !== true);
    // An archived open session lists on the live views too, wherever its row
    // came from; Pinned and project folders keep showing only live sessions.
    const listed = allWithPinned.filter((c) => c.archived !== true || c.id === activeRootSessionId);
    // The filter picks the slice; the Pinned / Projects / Sessions structure is
    // then built from it, so every filter reuses the same layout.
    const tabScoped =
      activeTab === "archived"
        ? allWithPinned.filter((c) => c.archived === true)
        : activeTab === "shared"
          ? listed.filter((c) => !isOwnedByViewer(c, viewerId))
          : activeTab === "mine"
            ? listed.filter((c) => isOwnedByViewer(c, viewerId))
            : listed;

    const pinned = orderSessionFamilies(orderByPinnedTimestamp(notArchived.filter(isVisiblePin)));

    // Folders use live members on All / My and archives on Archived. Filing is
    // owner-only, so Shared and grouped views omit folders; pins precede them.
    // My sessions' own rows hold no shared runs, so they come from the loaded rows.
    const folderCandidates =
      activeTab === "archived"
        ? tabScoped
        : dedupeConversationsById([...notArchived, ...mineSharedRuns]);
    const sharedRunsToFile =
      includeSharedRuns &&
      folderCandidates.some(
        (c) =>
          isSharedAutomationRun(c, viewerId) &&
          (c.archived === true || !hidePinnedHomeCopies || !isVisiblePin(c)),
      );
    const folders =
      grouped || activeTab === "shared"
        ? []
        : withAutomationFolder(
            projects,
            sharedRunsToFile,
            projectOrder.data?.sort_mode === "manual",
          );
    const filedIds = new Set<string>();
    const projectGroups: SidebarProjectGroup[] = folders.map((folder) => {
      const { id, name } = folder;
      // Dual-read membership: a session belongs to this folder if it has
      // the first-class id OR the legacy omni_project label of this name,
      // and (filing being owner-only) the viewer owns it.
      const inProject = folderCandidates.filter((c) =>
        sessionInSidebarFolder(c, { id, name }, viewerId, includeSharedRuns),
      );
      inProject.forEach((c) => filedIds.add(c.id));
      return {
        id,
        name,
        icon: "placeholder" in folder ? null : folder.icon,
        placeholder: "placeholder" in folder,
        conversations: orderSessionFamilies(
          sortConversations(inProject, activeOverride, frozenKeys, sortBy, customOrder),
        ),
      };
    });
    // NOTE: empty projects are intentionally NOT filtered out. A project comes
    // from the server project list (useProjects), so it can have zero *loaded*
    // conversations — either genuinely empty or because its chats live on an
    // unloaded page. We render it as a folder with a "No sessions" placeholder
    // rather than hiding it (matches the target sidebar layout).

    // Pinned rows keep their home position when Favorites is removed.
    // Provisional / `temp:` rows are skipped by Favorites until created, so keep
    // non-nested provisional rows visible in Sessions even if flagged pinned optimistically.
    const allOrdered = sortConversations(
      tabScoped.filter(
        (c) =>
          !filedIds.has(c.id) &&
          (!hidePinnedHomeCopies ||
            c.archived === true ||
            (!c.nested_draft_source_id && (c.provisional === true || isTempConvId(c.id))) ||
            !isVisiblePin(c)),
      ),
      activeOverride,
      frozenKeys,
      sortBy,
      customOrder,
    );
    const statusOf = (c: Conversation): StatusBucket => {
      const frozen = frozenStatus?.get(c.id);
      if (frozen) return frozen;
      const unseen = showsUnreadFor(c, isConversationUnseen(c.id, c.updated_at, c.status));
      const bucket = statusBucket(c, unseen, hasSessionDraft(c.id));
      const live =
        bucket !== "Needs attention" && (c.id === startingId || workingIds.has(c.id))
          ? "Working"
          : bucket;
      frozenStatus?.set(c.id, live);
      return live;
    };
    // Grouped views fold Shared into the groups too, so the first group takes
    // the Projects header's place.
    const shared = splitShared ? allOrdered.filter((c) => !isOwnedByViewer(c, viewerId)) : [];
    const ordered = splitShared
      ? allOrdered.filter((c) => isOwnedByViewer(c, viewerId))
      : allOrdered;
    if (!grouped)
      return {
        pinned,
        shared,
        sessions: orderSessionFamilies(ordered),
        projectGroups,
        groupTitles: null,
      };
    // Buckets use render-time "now", so a day rollover shows on the next list update.
    const now = new Date();
    const groupTitles = new Map<string, string>(
      ordered.map((c) => [
        c.id,
        view.grouping === "status"
          ? statusOf(c)
          : view.grouping === "harness"
            ? harnessLabel(c)
            : `${GROUPING_LABELS[view.grouping]} ${dateBucket(
                view.grouping === "created"
                  ? c.created_at
                  : (frozenKeys?.get(c.id) ??
                      (activeOverride?.id === c.id ? activeOverride.updatedAt : c.updated_at)),
                now,
              )}`,
      ]),
    );
    const familyGroups = new Map<string, string>();
    const familyRows = sessionFamilyGroups(ordered);
    for (const row of ordered) {
      if (!row.family) continue;
      const representative = familyRows.get(row.family.id)?.[0];
      const group = groupTitles.get(
        (view.grouping === "created" || view.grouping === "harness") && representative
          ? representative.id
          : row.id,
      );
      const previous = familyGroups.get(row.family.id);
      if (
        group &&
        (!previous ||
          (view.grouping === "status" && groupOrder.indexOf(group) < groupOrder.indexOf(previous)))
      ) {
        familyGroups.set(row.family.id, group);
      }
    }
    for (const row of ordered) {
      const group = row.family ? familyGroups.get(row.family.id) : undefined;
      if (group) groupTitles.set(row.id, group);
    }
    const sessions = groupConversations(ordered, (c) => groupTitles.get(c.id), groupOrder).flatMap(
      (g) => orderSessionFamilies(g.conversations),
    );
    return { pinned, shared, sessions, projectGroups, groupTitles };
    // `unseenTick` / `draftIds` / `mutedProjects` aren't read here: they version the stores
    // status buckets read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    allConversations,
    activeRootSessionId,
    pinnedConversations,
    isVisiblePin,
    hidePinnedHomeCopies,
    activeOverride,
    frozenKeys,
    frozenStatus,
    projects,
    projectOrder.data?.sort_mode,
    activeTab,
    includeSharedRuns,
    mineSharedRuns,
    viewerId,
    splitShared,
    grouped,
    groupOrder,
    harnessLabel,
    view.grouping,
    sortBy,
    customOrder,
    unseenTick,
    draftIds,
    mutedProjects,
    startingId,
    workingIds,
  ]);

  const config = useContext(SidebarConfigContext);
  // Read here, not in ProjectFolder: in React 18, a store change whose render also
  // resets state (the folder's page window) leaves the next change unnoticed.
  const newSessionShortcut = useShortcutHint("newSession");
  const projectFolderCollapse = useProjectFolderCollapse();
  const projectFolderPageSize = useProjectFolderPageSize();
  // Shared renders above Sessions, so the display window pages through both in that order.
  const listRows = useMemo(
    () => [...loadedSections.shared, ...loadedSections.sessions],
    [loadedSections.shared, loadedSections.sessions],
  );
  const displayPagination = useSidebarDisplayPagination(
    listRows,
    JSON.stringify([activeTab, searchQuery, view.grouping, sortBy]),
    activeTab === "shared"
      ? (config.sharedDisplayPageSize ?? config.displayPageSize)
      : config.displayPageSize,
    conversationsQuery.hasNextPage,
    conversationsQuery.fetchNextPage,
    listRows.findIndex((c) => c.id === resolvedActiveId),
  );
  const sections = useMemo(() => {
    const sharedCount = Math.min(loadedSections.shared.length, displayPagination.rows.length);
    return {
      ...loadedSections,
      shared: displayPagination.rows.slice(0, sharedCount),
      sessions: displayPagination.rows.slice(sharedCount),
    };
  }, [loadedSections, displayPagination.rows]);
  const favoriteSessionsBySlot = useMemo(() => {
    const families = sessionFamilyGroups(sections.pinned);
    const result = new Map<string, readonly Conversation[]>();
    for (const session of sections.pinned) {
      if (session.provisional) continue;
      const slotId = session.family?.representative_id ?? session.id;
      if (!result.has(slotId) && !isTempConvId(slotId)) {
        result.set(
          slotId,
          session.family ? (families.get(session.family.id) ?? [session]) : [session],
        );
      }
    }
    return result;
  }, [sections.pinned]);
  // The paginated Sessions rows split into titled groups; null keeps the single
  // "Sessions" section (default/date grouping with nothing to group).
  const sessionGroups = useMemo(() => {
    const titles = loadedSections.groupTitles;
    if (!titles || (sections.sessions.length === 0 && !statusView)) return null;
    return groupConversations(
      sections.sessions,
      (c) => titles.get(c.id),
      groupOrder,
      statusView ? "Working" : undefined,
    );
  }, [loadedSections.groupTitles, sections.sessions, groupOrder, statusView]);

  // Project groups addressed by their first-class id, for the layout's
  // `projects` sections (which list project ids).
  const projectGroupsById = useMemo(() => {
    const map = new Map<string, (typeof sections.projectGroups)[number]>();
    for (const group of sections.projectGroups) {
      if (group.id !== null) map.set(group.id, group);
    }
    return map;
  }, [sections.projectGroups]);

  // Projects claimed by any `projects` section: the rest render under
  // "Projects". Label-only folders (id null) can never be claimed.
  const claimedProjectIds = useMemo(() => {
    const claimed = new Set<string>();
    for (const section of layout.sections) {
      if (section.kind !== "projects") continue;
      for (const projectId of section.projectIds ?? []) claimed.add(projectId);
    }
    return claimed;
  }, [layout.sections]);

  const favoriteProjectIds = useMemo(() => {
    const favorites = layout.sections.find((section) => section.kind === "favorites");
    return new Set(
      (favorites?.items ?? []).filter((ref) => ref.type === "project").map((ref) => ref.id),
    );
  }, [layout.sections]);

  const unclaimedProjectGroups = useMemo(
    () =>
      sections.projectGroups.filter(
        (group) =>
          group.id === null ||
          (!claimedProjectIds.has(group.id) && !favoriteProjectIds.has(group.id)),
      ),
    [sections.projectGroups, claimedProjectIds, favoriteProjectIds],
  );

  // Scope-active flags: which section owns the current selection UI (checkboxes
  // + bulk-action bar). Only one is true at a time unless the selection is unified.
  const sessionsSelecting = selectionMode && selectionScope === "sessions";
  // With sidebar_grouping_ui on, the default grouping's one "Select sessions" (on
  // the Projects header) selects project folders, Shared and Sessions together.
  // The Shared filter hides Projects, so its list owns selection alone.
  const unifiedSelection = groupingUi && !grouped && activeTab !== "shared";
  const projectsSelecting =
    selectionMode && (selectionScope === "projects" || (unifiedSelection && sessionsSelecting));

  // Collapsed section ids — device-local (never synced), persisted so the
  // preference survives reloads.
  const [collapsedSectionIds, setCollapsedSectionIds] = useState<string[]>(
    readCollapsedSidebarSectionIds,
  );
  const expandSection = useCallback((sectionId: string) => {
    setCollapsedSectionIds((previous) => {
      if (!previous.includes(sectionId)) return previous;
      const next = previous.filter((id) => id !== sectionId);
      writeCollapsedSidebarSectionIds(next);
      return next;
    });
  }, []);
  const toggleSectionCollapsed = useCallback((sectionId: string) => {
    setCollapsedSectionIds((prev) => {
      const next = prev.includes(sectionId)
        ? prev.filter((id) => id !== sectionId)
        : [...prev, sectionId];
      writeCollapsedSidebarSectionIds(next);
      return next;
    });
  }, []);

  // Auto-expand the favorites section when a session is newly pinned, so a
  // freshly-pinned chat can't hide inside a collapsed group. Only reacts to
  // pins being *added* — unpinning or reordering leaves the collapsed
  // preference alone.
  const favoritesSectionId = useMemo(
    () => layout.sections.find((section) => section.kind === "favorites")?.id ?? null,
    [layout.sections],
  );
  const prevPinnedIds = useRef(pinnedConversationIds);
  useEffect(() => {
    const prev = new Set(prevPinnedIds.current);
    const wasPinned = pinnedConversationIds.some((id) => !prev.has(id));
    prevPinnedIds.current = pinnedConversationIds;
    if (!wasPinned || favoritesSectionId === null) return;
    expandSection(favoritesSectionId);
  }, [pinnedConversationIds, favoritesSectionId, expandSection]);

  // When a search query appears, auto-expand all sections so results
  // in collapsed groups are visible. The user can still manually collapse
  // sections while searching. When the search is cleared, restore the
  // persisted collapsed state.
  const prevSearchQuery = useRef(searchQuery);
  const [searchCollapsedSections, setSearchCollapsedSections] = useState<string[]>([]);
  useEffect(() => {
    const wasEmpty = !prevSearchQuery.current;
    const isNonEmpty = !!searchQuery;
    prevSearchQuery.current = searchQuery;
    if (wasEmpty && isNonEmpty) {
      setSearchCollapsedSections([]);
    }
  }, [searchQuery]);
  const effectiveCollapsedSections = searchQuery ? searchCollapsedSections : collapsedSectionIds;
  const effectiveToggleSectionCollapsed = searchQuery
    ? (sectionId: string) => {
        setSearchCollapsedSections((prev) =>
          prev.includes(sectionId) ? prev.filter((id) => id !== sectionId) : [...prev, sectionId],
        );
      }
    : toggleSectionCollapsed;

  // Project folders default to COLLAPSED, so we track the inverse — names the
  // user has expanded — persisted across reloads. A project shows its rows only
  // while its name is in this set.
  const [expandedProjects, setExpandedProjects] = useState<string[]>(readExpandedProjectSections);
  const toggleProjectExpanded = useCallback((projectName: string) => {
    setExpandedProjects((prev) => {
      const next = prev.includes(projectName)
        ? prev.filter((n) => n !== projectName)
        : [...prev, projectName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  // Expand a project (idempotent). Called right after a session is filed into
  // one, so the freshly populated folder — especially a brand-new project —
  // opens to reveal the session instead of appearing collapsed.
  const expandProject = useCallback((projectName: string) => {
    setExpandedProjects((prev) => {
      if (prev.includes(projectName)) return prev;
      const next = [...prev, projectName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  // Expansion is keyed by name, so carry it over a rename; otherwise the
  // renamed folder reopens collapsed, listing only the open session.
  const renameExpandedProject = useCallback((oldName: string, newName: string) => {
    setExpandedProjects((prev) => {
      if (!prev.includes(oldName)) return prev;
      const next = [...prev.filter((n) => n !== oldName && n !== newName), newName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  // The project home is addressed by name, so follow its project to the new name,
  // keeping the query (an open session panel).
  const location = useLocation();
  const handleProjectRenamed = useStableCallback((oldName: string, newName: string) => {
    renameExpandedProject(oldName, newName);
    if (projectHomeName !== oldName) return;
    navigate({ pathname: projectHomePath(newName), search: location.search }, { replace: true });
  });
  // A rename from ⌘K carries the expansion over too, once.
  const quickPickRenames = useQuickPickPaletteEnabled();
  const hostRename = useProjectActionStore((state) => state.lastRename);
  useEffect(() => {
    if (!quickPickRenames || !hostRename) return;
    renameExpandedProject(hostRename.oldName, hostRename.newName);
    consumeProjectRename(hostRename.key);
  }, [quickPickRenames, hostRename, renameExpandedProject]);

  // ── Drag-and-drop: file sessions into / out of projects ────────────────────
  // A session row can be dragged onto a project folder (file it there), onto the
  // "Chats" list / a fallback strip (unfile it), or onto "Pinned" (pin it, which
  // floats it out of its project). "Shared with me" is deliberately not a drop
  // target — you can't file sessions there. The kebab "Move session" menu + the
  // pin button remain the keyboard-accessible session actions.
  const moveToProject = useMoveToProject();
  const moveToNest = useMoveToNest();
  const nestMovesSupported = serverInfo !== "loading" && serverInfo.session_nest_moves === true;
  const moveNest = useStableCallback((id: string, destination: Conversation | null) => {
    if (moveToNest.isPending) return;
    if (destination?.family) {
      setCollapsedFamilies(
        (previous) => new Set([...previous].filter((key) => key !== destination.family!.id)),
      );
      const project =
        projects.find((p) => p.id === destination.project_id)?.name ??
        destination.labels[PROJECT_LABEL_KEY];
      if (project) expandProject(project);
    }
    moveToNest.mutate({ id, destination });
  });
  const canJoinNests = serverInfo !== "loading" && serverInfo.sibling_sessions === true;
  // Every row reads this context, so it must not change when an unrelated row
  // does (a background turn edge): keep the destinations array while its rows are the same.
  const ownedNestRows = useStableArray(
    useMemo(
      () =>
        allConversations.filter(
          (row) => row.family && !row.archived && isOwnedByViewer(row, viewerId),
        ),
      [allConversations, viewerId],
    ),
  );
  const nestMoveValue = useMemo(
    () =>
      nestMovesSupported
        ? {
            destinations: ownedNestRows,
            move: moveNest,
            canJoin: canJoinNests,
            saving: moveToNest.isPending,
          }
        : null,
    [nestMovesSupported, ownedNestRows, moveNest, canJoinNests, moveToNest.isPending],
  );
  // The session currently being dragged (id + source project + pinned state), or
  // null. Set on drag start, cleared on end/cancel; drives the DragOverlay
  // preview and which drop zones light up (ungroup only for a filed session, pin
  // only for an unpinned one).
  const [activeDrag, setActiveDrag] = useState<{
    id: string;
    label: string;
    project: string | null;
    isPinned: boolean;
    /** Favorites copy drag: only pin reorder is a valid outcome. */
    reorderOnly: boolean;
    canDetachNest: boolean;
    canMoveProject: boolean;
  } | null>(null);
  const isReordering =
    activeDrag !== null ||
    draggedProject !== null ||
    draggedSection !== null ||
    draggedFavorite !== null;
  useEffect(() => {
    onReorderDraggingChange?.(isReordering);
  }, [isReordering, onReorderDraggingChange]);
  useEffect(() => () => onReorderDraggingChange?.(false), [onReorderDraggingChange]);
  // Mouse: a small drag threshold so a plain click still navigates / opens the
  // kebab. Touch: a press-and-hold delay so scrolling the list isn't hijacked
  // into a drag. Project headers also support keyboard sorting.
  const keyboardSensorOptions = useMemo<KeyboardSensorOptions>(
    () => ({
      coordinateGetter: (event, args) => {
        const type = args.context.active?.data.current?.type;
        if (type !== "project-order" && type !== "section-order") {
          return sortableKeyboardCoordinates(event, args);
        }
        const containers = args.context.droppableContainers;
        const sortableContainers = {
          getEnabled: () =>
            containers.getEnabled().filter((container) => container.data.current?.type === type),
          get: containers.get.bind(containers),
        } as typeof containers;
        const collisionRect = args.context.collisionRect;
        const activeRect = args.context.active
          ? args.context.droppableRects.get(args.context.active.id)
          : undefined;
        const keyboardCollisionRect =
          collisionRect?.width === 0 && collisionRect.height === 0
            ? (activeRect ?? collisionRect)
            : collisionRect;
        return sortableKeyboardCoordinates(event, {
          ...args,
          context: {
            ...args.context,
            collisionRect: keyboardCollisionRect,
            droppableContainers: sortableContainers,
          },
        });
      },
      keyboardCodes: { start: ["Space"], cancel: ["Escape"], end: ["Space"] },
    }),
    [],
  );
  const sensors = useSensors(
    useSensor(KeyboardSensor, keyboardSensorOptions),
    useSensor(MouseSensor, SIDEBAR_MOUSE_SENSOR_OPTIONS),
    useSensor(TouchSensor, SIDEBAR_TOUCH_SENSOR_OPTIONS),
  );
  // dnd-kit stops the click that ends a drag before React's <Link> sees it, so
  // a row released over itself would follow its href natively; cancel that one.
  const dragClickPending = useRef(false);
  useEffect(() => {
    const cancelDragClick = (event: globalThis.MouseEvent) => {
      if (dragClickPending.current && event.detail > 0) event.preventDefault();
      dragClickPending.current = false;
    };
    const resetDragClick = () => {
      dragClickPending.current = false;
    };
    document.addEventListener("click", cancelDragClick, true);
    document.addEventListener("pointerdown", resetDragClick, true);
    return () => {
      document.removeEventListener("click", cancelDragClick, true);
      document.removeEventListener("pointerdown", resetDragClick, true);
    };
  }, []);
  const handleDragStart = useCallback((event: DragStartEvent) => {
    dragClickPending.current = true;
    const type = event.active.data.current?.type;
    // New drop zones can shift the source row; preserve its position before rendering them.
    const target = event.activatorEvent.target;
    const sourceSelector =
      type === "project-order" || type === "fav-item"
        ? "[data-project-order-name]"
        : type === "section-order"
          ? "[data-section-id]"
          : "[data-sidebar-session-id]";
    const rect =
      ("clientX" in event.activatorEvent || "touches" in event.activatorEvent) &&
      target instanceof Element
        ? target.closest(sourceSelector)?.getBoundingClientRect()
        : undefined;
    dragOrigin.current = rect ? { left: rect.left, top: rect.top, width: rect.width } : undefined;
    if (type === "project-order") {
      setDraggedProject(event.active.data.current?.name as string);
      return;
    }
    if (type === "section-order") {
      setDraggedSection(event.active.data.current?.id as string);
      return;
    }
    if (type === "fav-item") {
      setDraggedFavorite({
        refId: event.active.data.current?.refId as string,
        label: (event.active.data.current?.label as string) ?? "",
      });
      return;
    }
    const data = event.active.data.current as
      | {
          id?: string;
          label?: string;
          project?: string | null;
          isPinned?: boolean;
          reorderOnly?: boolean;
          canDetachNest?: boolean;
          canMoveProject?: boolean;
        }
      | undefined;
    // A non-canonical copy's dnd id is its instanceKey, so read the session id
    // off the draggable data instead.
    const sessionId = data?.id ?? String(event.active.id);
    setActiveDrag({
      id: sessionId,
      label: data?.label ?? sessionId,
      project: data?.project ?? null,
      isPinned: data?.isPinned ?? false,
      reorderOnly: data?.reorderOnly ?? false,
      canDetachNest: data?.canDetachNest === true,
      canMoveProject: data?.canMoveProject === true,
    });
  }, []);
  // Move a project within one `projects` section's own `projectIds` order. The
  // destination is resolved against the freshly read layout so a concurrent
  // edit isn't clobbered.
  const moveProjectInSection = useCallback(
    (
      sectionId: string,
      projectId: string,
      resolveTarget: (ids: string[], from: number) => number,
    ) => {
      saveLayout((current) => {
        const section = current.sections.find((candidate) => candidate.id === sectionId);
        if (section === undefined || section.kind !== "projects") return current;
        const ids = section.projectIds ?? [];
        const from = ids.indexOf(projectId);
        if (from < 0) return current;
        const knownProjectIds = new Set(
          projects.flatMap((project) => (project.id === null ? [] : [project.id])),
        );
        const resolvedPositions = ids
          .map((id, index) => (knownProjectIds.has(id) ? index : -1))
          .filter((index) => index >= 0);
        const fromPosition = resolvedPositions.indexOf(from);
        const targetIndex = Math.max(0, Math.min(resolveTarget(ids, from), ids.length - 1));
        const targetPosition = resolvedPositions.findIndex((index) => index >= targetIndex);
        const toPosition = targetPosition < 0 ? resolvedPositions.length - 1 : targetPosition;
        if (fromPosition < 0 || fromPosition === toPosition) return current;
        const reorderedIds = arrayMove(
          resolvedPositions.map((index) => ids[index]!),
          fromPosition,
          toPosition,
        );
        const projectIds = [...ids];
        resolvedPositions.forEach((index, position) => {
          const id = reorderedIds[position];
          if (id !== undefined) projectIds[index] = id;
        });
        return {
          ...current,
          sections: current.sections.map((candidate) =>
            candidate.id === sectionId ? { ...candidate, projectIds } : candidate,
          ),
        };
      });
    },
    [projects, saveLayout],
  );

  // Reorder the favorites section's items when a row (project copy or session)
  // is dropped onto another favorites row: the new slot pattern goes to the
  // layout, and — when the session subsequence changed — the pin timestamps are
  // rewritten. Refs that no longer resolve keep their place.
  const applyFavoriteReorder = useCallback(
    (activeRef: FavoriteRef, overRef: FavoriteRef) => {
      const pinnedIds = [...favoriteSessionsBySlot.keys()];
      const pinnedIdSet = new Set(pinnedIds);
      const knownProjectIds = new Set(projectGroupsById.keys());
      const isResolved = (ref: FavoriteRef) =>
        ref.type === "project" ? knownProjectIds.has(ref.id) : pinnedIdSet.has(ref.id);
      const pendingWrites: PinOrderWrite[] = [];
      saveLayout((current) => {
        const section = current.sections.find((candidate) => candidate.kind === "favorites");
        if (section === undefined) return current;
        const order = favoritesRows(section, pinnedIds, knownProjectIds);
        const key = (ref: FavoriteRef) => `${ref.type}:${ref.id}`;
        const from = order.findIndex((ref) => key(ref) === key(activeRef));
        const to = order.findIndex((ref) => key(ref) === key(overRef));
        if (from < 0 || to < 0 || from === to) return current;
        const moved = arrayMove(order, from, to);
        const { items: movedItems, sessionOrder } = splitFavoritesReorder(moved);
        if (activeRef.type === "session") {
          const before = splitFavoritesReorder(order).sessionOrder;
          if (before.join("\u0000") !== sessionOrder.join("\u0000")) {
            const target = favoriteReorderAnchor(movedItems, activeRef.id, to > from);
            if (target !== null) {
              pendingWrites.push(...pinOrderWrites(sections.pinned, activeRef.id, target));
            }
          }
        }
        // The implicit default favorites section is never persisted by a
        // pin-only reorder: its sessions render in pin order, so rewriting the
        // timestamps is the whole edit and no layout write is needed.
        if (section.implicit === true) return current;
        const items = reorderFavoriteItems(section.items ?? [], movedItems, isResolved);
        return {
          ...current,
          sections: current.sections.map((candidate) =>
            candidate.id === section.id ? { ...candidate, items } : candidate,
          ),
        };
      });
      // The updater runs synchronously against the stored layout; the mutation
      // stays outside it so the updater stays a pure read-modify-write.
      if (pendingWrites.length > 0) reorderPins(pendingWrites);
    },
    [favoriteSessionsBySlot, sections.pinned, projectGroupsById, saveLayout, reorderPins],
  );

  const handleDragEnd = useCallback(
    (event: DragEndEvent) => {
      const activeType = event.active.data.current?.type;
      if (activeType === "fav-item") {
        setDraggedFavorite(null);
        const over = event.over?.data.current;
        if (over?.type === "fav-item") {
          applyFavoriteReorder(
            { type: "project", id: event.active.data.current?.refId as string },
            { type: over.refType as "session" | "project", id: over.refId as string },
          );
        }
        return;
      }
      if (activeType === "section-order") {
        setDraggedSection(null);
        setOverSection(null);
        if (event.over?.data.current?.type !== "section-order") return;
        const id = event.active.data.current?.id as string;
        const overId = event.over.data.current?.id as string;
        const targetIndex = layout.sections.findIndex((section) => section.id === overId);
        if (targetIndex < 0) return;
        saveLayout((current) => moveSection(current, id, targetIndex));
        return;
      }
      if (activeType === "project-order") {
        setDraggedProject(null);
        setOverProject(null);
        const over = event.over?.data.current;
        const sourceName = event.active.data.current?.name as string;
        const sourceProject = projects.find((project) => project.name === sourceName);
        if (sourceProject === undefined) return;
        // Dropped on a section wrapper (its header or body): file it there.
        if (over?.type === "section") {
          const sectionId = over.kind === "other_projects" ? null : (over.id as string);
          const currentSectionId =
            sourceProject.id === null ? null : sectionOfProject(layout, sourceProject.id);
          if (currentSectionId === sectionId) return;
          void moveProjectToSectionWithPromotion({
            projectId: sourceProject.id,
            projectName: sourceName,
            sectionId,
            saveLayout,
            queryClient,
          });
          return;
        }
        // Dropped on a favorites section: add the project as a favorite ref
        // (promoting a label-only folder first).
        if (over?.type === "favorites") {
          void addProjectToFavoritesWithPromotion({
            projectId: sourceProject.id,
            projectName: sourceName,
            saveLayout,
            queryClient,
          });
          return;
        }
        if (over?.type !== "project-order" || saveOrder.isPending) return;
        const targetName = over.name as string;
        if (targetName === sourceName) return;
        const targetProject = projects.find((project) => project.name === targetName);
        if (targetProject === undefined) return;
        const sourceSectionId =
          sourceProject.id === null ? null : sectionOfProject(layout, sourceProject.id);
        const targetSectionId =
          targetProject.id === null ? null : sectionOfProject(layout, targetProject.id);
        // Dropped on a folder of a different section: move into that section.
        if (sourceSectionId !== targetSectionId) {
          void moveProjectToSectionWithPromotion({
            projectId: sourceProject.id,
            projectName: sourceName,
            sectionId: targetSectionId,
            saveLayout,
            queryClient,
          });
          return;
        }
        if (sourceSectionId === null) {
          // Today's behaviour: reorder unclaimed projects in the global order.
          if (!projectOrder.data) return;
          const from = projects.findIndex((project) => project.name === sourceName);
          const to = projects.findIndex((project) => project.name === targetName);
          if (from >= 0 && to >= 0 && from !== to) {
            saveOrder.mutate(arrayMove(projects, from, to));
          }
          return;
        }
        if (sourceProject.id === null || targetProject.id === null) return;
        // Alphabetical mode renders A–Z, so a same-section reorder is a no-op.
        if (projectOrder.data?.sort_mode !== "manual") return;
        const ids =
          layout.sections.find((section) => section.id === sourceSectionId)?.projectIds ?? [];
        const to = ids.indexOf(targetProject.id);
        if (to < 0) return;
        moveProjectInSection(sourceSectionId, sourceProject.id, () => to);
        return;
      }
      const dragged = activeDrag;
      setActiveDrag(null);
      setOverPin(null);
      if (!dragged) return;
      if (
        event.active.data.current?.canMoveNest &&
        event.over?.data.current?.type === "session-nest"
      ) {
        moveNest(dragged.id, event.over.data.current.destination as Conversation);
        return;
      }
      if (
        event.active.data.current?.canDetachNest &&
        event.over?.data.current?.type === "detach-nest"
      ) {
        moveNest(dragged.id, null);
        return;
      }
      const gridTarget = event.over?.data.current as GridDropTarget | undefined;
      if (gridTarget?.type === "session-grid") {
        grids?.split(gridTarget.targetId, dragged.id, gridTarget.edge);
        return;
      }
      const over = event.over?.data.current;
      if (over?.type === "session-order") {
        if (over.group === event.active.data.current?.reorderGroup)
          reorderSessions(dragged.id, over.id as string);
        return;
      }
      if (event.active.data.current?.canManage === false) return;
      const target = (event.over?.data.current as SidebarDropTarget | undefined) ?? null;
      const action = resolveSidebarDrop(
        {
          id: dragged.id,
          project: dragged.project,
          isPinned: dragged.isPinned,
          favoritesCopy: dragged.reorderOnly,
        },
        target,
      );
      // A favorites copy drags only to reorder pins or to leave favorites; its
      // folder / Sessions twin owns move / ungroup.
      if (dragged.reorderOnly && action.kind !== "reorder-pin" && action.kind !== "unpin") return;
      if (
        (action.kind === "move" || action.kind === "ungroup") &&
        event.active.data.current?.canMoveProject === false
      )
        return;
      if (action.kind === "move") {
        moveToProject.mutate({ id: dragged.id, project: action.project });
        // Open the (possibly brand-new) folder so the session is visible in it.
        expandProject(action.project);
        return;
      }
      // Which half of the pinned row the pointer is in; only rows not yet in the pin order use it.
      const below = event.collisions?.[0]?.data?.below === true;
      if (action.kind === "reorder-pin") {
        if (
          target?.type === "fav-item" &&
          sections.pinned.some(
            (conversation) => conversation.id === dragged.id && isPinOrderUnit(conversation),
          )
        ) {
          // A mixed reorder across any favorites row (session or project):
          // the helper writes the slot pattern and any needed pin timestamps.
          applyFavoriteReorder(
            { type: "session", id: dragged.id },
            { type: target.refType, id: target.refId },
          );
        } else {
          const writes = pinOrderWrites(sections.pinned, dragged.id, action.targetId, below);
          if (writes.length > 0) reorderPins(writes);
        }
        return;
      }
      if (action.kind === "pin" && (action.targetId || pinReorderEnabled)) {
        // Pin into the dropped-on slot (below a row from its lower half), else at the
        // bottom when the server stores pin order. The new pin goes through the toggle
        // (cap / ownership checks); once it's accepted, renumbered neighbours follow.
        const writes = action.targetId
          ? pinOrderWrites(sections.pinned, dragged.id, action.targetId, below)
          : appendPinWrites(sections.pinned, dragged.id);
        const pin = writes.find((w) => w.id === dragged.id);
        const rest = writes.filter((w) => w.id !== dragged.id);
        // Chain on this call's own promise: per-call mutate callbacks are dropped
        // when a later drop calls the mutation again.
        if (pin) {
          pinAt({ id: pin.id, pinned: true, pinnedAt: pin.pinnedAt })
            .then(() => {
              saveLayout(ensureFavoritesSection);
              if (rest.length > 0) reorderPins(rest);
            })
            .catch(() => {});
          return;
        }
        if (action.targetId) return;
      }
      if (action.kind === "pin") {
        // Dropped on the favorites section: pin through the toggle; a favorites
        // section is created only when the layout has none.
        pinAt({ id: dragged.id, pinned: true })
          .then(() => saveLayout(ensureFavoritesSection))
          .catch(() => {});
        return;
      }
      if (action.kind === "unpin") {
        // A favorites copy dropped on the ungroup / Sessions zone leaves
        // favorites: unpin and drop its ref.
        unpinFavorite(dragged.id);
        return;
      }
      if (action.kind === "ungroup") {
        // Unfile silently — a first-class project persists when emptied, so
        // dragging out its last session deletes nothing. Mirrors the kebab flow.
        moveToProject.mutate({ id: dragged.id, project: "" });
      }
    },
    [
      activeDrag,
      grids,
      moveToProject,
      moveNest,
      expandProject,
      projects,
      saveOrder,
      sections.pinned,
      pinAt,
      pinReorderEnabled,
      reorderPins,
      layout,
      saveLayout,
      queryClient,
      moveProjectInSection,
      applyFavoriteReorder,
      unpinFavorite,
      projectOrder.data,
      reorderSessions,
    ],
  );

  const expandAllProjects = useCallback((allNames: string[]) => {
    setExpandedProjects(() => {
      writeExpandedProjectSections(allNames);
      return allNames;
    });
  }, []);
  const collapseAllProjects = useCallback(() => {
    setExpandedProjects(() => {
      writeExpandedProjectSections([]);
      return [];
    });
  }, []);

  // Sessions each expanded ProjectFolder has actually rendered, keyed by project
  // name and the copy's instance key. A folder paginates independently of the
  // global window, so its rows can include members the global list hasn't
  // loaded; projects-scope selection and the projection must resolve against
  // these. A favorite copy reports under its own key, so neither copy's rows
  // overwrite the other's. Folders report via `onConversationsLoaded`; collapsed
  // folders report `[]`.
  const [folderConversations, setFolderConversations] = useState<Map<string, Conversation[]>>(
    () => new Map(),
  );
  // Bulk actions retain selected rows even after they move behind Show more.
  const [folderSelectionConversations, setFolderSelectionConversations] = useState<
    Map<string, Conversation[]>
  >(() => new Map());
  const handleFolderConversationsLoaded = useCallback(
    (name: string, conversations: Conversation[], instanceKey?: string, loaded = conversations) => {
      const key = instanceKey === undefined ? name : `${name}#${instanceKey}`;
      setFolderSelectionConversations((prev) => {
        const existing = prev.get(key);
        if (existing?.length === loaded.length && existing.every((c, i) => c === loaded[i]))
          return prev;
        return new Map(prev).set(key, loaded);
      });
      setFolderConversations((prev) => {
        const existing = prev.get(key);
        // Row objects, not ids: Poll reads pending cards and updated_at from
        // this map, and a changed row arrives as a fresh object while
        // react-query keeps unchanged rows referentially stable.
        if (
          existing &&
          existing.length === conversations.length &&
          existing.every((c, i) => c === conversations[i])
        ) {
          return prev;
        }
        const next = new Map(prev);
        next.set(key, conversations);
        return next;
      });
    },
    [],
  );
  // The recent section's count drives its query; enabled whenever the section
  // exists — a collapsed section still needs its members for the header marker.
  const recentSection = useMemo(
    () => layout.sections.find((section) => section.kind === "recent") ?? null,
    [layout.sections],
  );
  const recentQuery = useRecentSessions(recentSection?.count ?? 5, recentSection !== null);
  const recentUnavailable = recentQuery.error instanceof RecentSessionsUnavailableError;
  // Loaded list rows carry optimistic changes. Retained folder snapshots can
  // outlive their mounted section, so they must not override live Recent rows.
  const recentRows = useMemo(() => {
    const rows = recentQuery.data ?? [];
    if (rows.length === 0) return rows;
    const byId = new Map<string, Conversation>();
    for (const c of sections.pinned) byId.set(c.id, c);
    for (const c of loadedSections.sessions) byId.set(c.id, c);
    for (const group of sections.projectGroups) {
      for (const c of group.conversations) byId.set(c.id, c);
    }
    return rows
      .filter((row) => !hidePinnedHomeCopies || !isVisiblePin(row))
      .map((row) => byId.get(row.id) ?? row);
  }, [
    recentQuery.data,
    sections.pinned,
    sections.projectGroups,
    loadedSections.sessions,
    isVisiblePin,
    hidePinnedHomeCopies,
  ]);
  const projectLabelFor = useCallback(
    (conversation: Conversation): string | undefined => {
      const firstClass =
        conversation.project_id != null ? projectNamesById.get(conversation.project_id) : undefined;
      return firstClass ?? conversation.labels?.[PROJECT_LABEL_KEY] ?? undefined;
    },
    [projectNamesById],
  );

  // The one ordered projection of the layout: each section resolved once, in
  // layout order, into the groups it renders (a `projects` section's ids in
  // alphabetical-or-manual order, `other_projects`' unclaimed folders), its
  // flat sessions, and each folder's rendered rows. Every consumer below walks
  // this so they cannot disagree about section order.
  const projection = useMemo<ResolvedSection[]>(() => {
    const alphabetical = projectOrder.data?.sort_mode !== "manual";
    // A collapsed section unmounts its folders, so their last-reported rows go
    // stale in `folderConversations` and status changes never reach the
    // section's marker. Refresh each snapshot row from the globally loaded
    // window and drop rows the window has since refiled elsewhere; rows the
    // window never loaded keep their snapshot copy, and the snapshot's order
    // keeps a mounted folder identical to what it reported.
    const windowIds = new Set<string>();
    for (const c of allConversations) windowIds.add(c.id);
    for (const c of pinnedConversations) windowIds.add(c.id);
    const withRows = (group: SidebarProjectGroup, instanceKey?: string): ResolvedProjectGroup => {
      const key = instanceKey === undefined ? group.name : `${group.name}#${instanceKey}`;
      const snapshot = folderConversations.get(key);
      if (snapshot === undefined)
        return {
          group,
          rows: group.conversations.filter(
            (c) => !hidePinnedHomeCopies || c.archived === true || !isVisiblePin(c),
          ),
        };
      const current = new Map(group.conversations.map((c) => [c.id, c] as const));
      const rows: Conversation[] = [];
      const seen = new Set<string>();
      for (const row of snapshot) {
        seen.add(row.id);
        const fresh = current.get(row.id);
        if (fresh !== undefined) rows.push(fresh);
        else if (!windowIds.has(row.id)) rows.push(row);
      }
      // A mounted folder reports only its displayed page; the global window
      // must not make rows behind Show more keyboard-navigable.
      const expandedKey = instanceKey === undefined ? group.name : `${instanceKey}:${group.name}`;
      if (!expandedProjects.includes(expandedKey)) {
        for (const row of group.conversations) {
          if (!seen.has(row.id)) rows.push(row);
        }
      }
      return {
        group,
        rows: rows.filter((c) => !hidePinnedHomeCopies || c.archived === true || !isVisiblePin(c)),
      };
    };
    return layout.sections
      .filter(
        (section) =>
          (!grouped && activeTab !== "shared") ||
          (section.kind !== "projects" && section.kind !== "other_projects"),
      )
      .map((section) => {
        const collapsed = effectiveCollapsedSections.includes(section.id);
        let groups: ResolvedProjectGroup[] = [];
        let flatSessions: Conversation[] = [];
        let favoriteOrder: FavoriteRef[] | undefined;
        switch (section.kind) {
          case "favorites": {
            // Walk the slot rule: project refs render in place as folder copies,
            // session refs as rows filled by pin order.
            const knownProjectIds = new Set(projectGroupsById.keys());
            favoriteOrder = favoritesRows(
              section,
              [...favoriteSessionsBySlot.keys()],
              knownProjectIds,
            );
            const prefix = `fav:${section.id}`;
            for (const ref of favoriteOrder) {
              if (ref.type === "session") {
                flatSessions.push(...(favoriteSessionsBySlot.get(ref.id) ?? []));
              } else {
                const group = projectGroupsById.get(ref.id);
                if (group !== undefined)
                  groups.push({ ...withRows(group, prefix), instanceKeyPrefix: prefix });
              }
            }
            break;
          }
          case "projects": {
            const resolved = (section.projectIds ?? [])
              .filter((projectId) => !favoriteProjectIds.has(projectId))
              .map((projectId) => projectGroupsById.get(projectId))
              .filter((group): group is SidebarProjectGroup => group !== undefined);
            if (alphabetical) resolved.sort((a, b) => a.name.localeCompare(b.name));
            groups = resolved.map((group) => withRows(group));
            break;
          }
          case "other_projects":
            groups = unclaimedProjectGroups.map((group) => withRows(group));
            break;
          case "other_sessions":
            flatSessions = [...sections.shared, ...sections.sessions];
            break;
          case "recent":
            flatSessions = recentRows;
            break;
        }
        return { section, collapsed, groups, flatSessions, favoriteOrder };
      });
  }, [
    layout.sections,
    effectiveCollapsedSections,
    favoriteSessionsBySlot,
    sections.shared,
    sections.sessions,
    projectGroupsById,
    unclaimedProjectGroups,
    folderConversations,
    expandedProjects,
    projectOrder.data?.sort_mode,
    recentRows,
    allConversations,
    pinnedConversations,
    isVisiblePin,
    hidePinnedHomeCopies,
    favoriteProjectIds,
    grouped,
    activeTab,
  ]);

  const revealedDrafts = useRef(new Set<string>());
  useEffect(() => {
    if (nestedDrafts.length === 0) revealedDrafts.current.clear();
    for (const draft of nestedDrafts) {
      if (revealedDrafts.current.has(draft.key)) continue;
      const source = allConversations.find((row) => row.id === draft.source.id) ?? draft.source;
      const inFamily = (row: Conversation) => row.id === source.id || row.id === draft.id;
      const folderSection = projection.find(({ groups }) =>
        groups.some(({ rows }) => rows.some(inFamily)),
      );
      const section =
        folderSection ?? projection.find(({ flatSessions }) => flatSessions.some(inFamily));
      if (!section) continue;
      revealedDrafts.current.add(draft.key);
      setCollapsedFamilies(
        (previous) => new Set([...previous].filter((id) => id !== source.family?.id)),
      );
      const folder = folderSection?.groups.find(({ rows }) => rows.some(inFamily));
      if (folder) {
        expandProject(
          folder.instanceKeyPrefix
            ? `${folder.instanceKeyPrefix}:${folder.group.name}`
            : folder.group.name,
        );
      }
      expandSection(section.section.id);
    }
  }, [nestedDrafts, allConversations, projection, expandProject, expandSection]);

  // The visible folder copy wins; otherwise the first visible copy in layout
  // order is canonical.
  const canonicalInstanceKeys = useMemo(() => {
    const firstRendered = new Map<string, string>();
    const folderRendered = new Map<string, string>();
    const record = (id: string, key: string, folder: boolean) => {
      if (!firstRendered.has(id)) firstRendered.set(id, key);
      if (folder && !folderRendered.has(id)) folderRendered.set(id, key);
    };
    for (const { section, collapsed, groups, flatSessions } of projection) {
      if (collapsed) continue;
      const sectionFolder = section.kind === "projects" || section.kind === "other_projects";
      for (const { group, rows, instanceKeyPrefix } of groups) {
        // A favorites project copy expands under its own `fav:<section>:<name>`
        // key, independent of the section copy.
        const expandedKey =
          instanceKeyPrefix !== undefined ? `${instanceKeyPrefix}:${group.name}` : group.name;
        if (!expandedProjects.includes(expandedKey)) continue;
        // Every expanded project folder (including a favorite project copy,
        // which hides its home folder) outranks flat Recent / Sessions rows.
        const folder = true;
        for (const conversation of rows) {
          const key =
            instanceKeyPrefix !== undefined
              ? `${instanceKeyPrefix}:${conversation.id}`
              : sectionFolder
                ? conversation.id
                : `${section.id}:${conversation.id}`;
          record(conversation.id, key, folder);
        }
      }
      if (!sectionFolder) {
        for (const conversation of flatSessions) {
          record(conversation.id, `${section.id}:${conversation.id}`, false);
        }
      }
    }
    const canonical = new Map<string, string>();
    for (const [id, key] of firstRendered) canonical.set(id, folderRendered.get(id) ?? key);
    return canonical;
  }, [projection, expandedProjects]);

  // Section markers summarize errors from the session list or loaded transcripts.
  const sectionMembers = useMemo(() => {
    const members: Conversation[] = [];
    for (const { groups, flatSessions } of projection) {
      for (const { rows } of groups) members.push(...rows);
      members.push(...flatSessions);
    }
    return dedupeConversationsById(members);
  }, [projection]);

  const memberStates = useSessionBadgeStates(sectionMembers);
  const statesById = useMemo(() => {
    const map = new Map<string, SessionState | null>();
    sectionMembers.forEach((conversation, index) => {
      map.set(conversation.id, memberStates[index] ?? null);
    });
    return map;
  }, [sectionMembers, memberStates]);

  const startingConversationId = useChatStore((s) =>
    s.status === "streaming" || s.terminalPending ? s.conversationId : null,
  );
  const { showGoalSessionMarkers } = useSessionNavigationPreferences();

  // A collapsed section's header rolls up the marker a project folder shows,
  // over every session the section would render (all its folders' rows).
  const sectionMarkers = useMemo(() => {
    const markers = new Map<string, ProjectMarkerState>();
    for (const { section, groups, flatSessions } of projection) {
      const members: Conversation[] = [];
      for (const { rows } of groups) members.push(...rows);
      members.push(...flatSessions);
      markers.set(
        section.id,
        projectMarkerState(
          members,
          members.map((conversation) => statesById.get(conversation.id) ?? null),
          startingConversationId,
          showGoalSessionMarkers,
        ),
      );
    }
    return markers;
  }, [projection, statesById, startingConversationId, showGoalSessionMarkers]);

  // Whether any section will actually paint a header. An implicit favorites
  // with no pins paints nothing; if every section is one of those (or the
  // layout is empty), the user needs a fallback entry to create a section.
  const rendersSectionHeader = useMemo(
    () =>
      projection.some(
        ({ section, flatSessions }) =>
          !(section.kind === "favorites" && section.implicit === true && flatSessions.length === 0),
      ),
    [projection],
  );
  // Custom saves a fork made in this tab right below its source once a list
  // shows it; a folder lists its window members and its own loaded rows. A
  // list can show the fork before the fork request returns, so registering
  // its source checks again.
  const forkRegistrations = useSyncExternalStore(subscribeForkSources, forkSourceRegistrations);
  const placeListedForks = useStableCallback(() => {
    if (!hasPendingForkSources()) return;
    const lists = [
      loadedSections.sessions,
      ...loadedSections.projectGroups.map((group) => [
        ...group.conversations,
        ...(folderConversations.get(group.name) ?? []),
      ]),
    ];
    const forkSources = takeListedForkSources((forkId) =>
      lists.some((list) => list.some((row) => row.id === forkId)),
    );
    if (forkSources.size === 0 || view.ordering !== "custom" || !view.custom) return;
    const custom = placeForksBelowSources(
      view.custom,
      orderingRows(),
      lists,
      loadedSections.groupTitles,
      forkSources,
      activeOverride,
      frozenKeys,
    );
    if (custom) saveView({ custom });
  });
  useLayoutEffect(
    () => placeListedForks(),
    [loadedSections, folderConversations, forkRegistrations, placeListedForks],
  );

  // The projects-scope selection pool: the folders' own rendered rows (the
  // authoritative, possibly-out-of-window set) unioned with the global-derived
  // membership as a fallback for folders that haven't reported yet. Deduped by
  // id. This backs the bulk-action bar, the shift-select range, and the
  // stranding guard so all three agree on what's selectable.
  const projectSessionPool = useMemo(() => {
    const byId = new Map<string, Conversation>();
    for (const group of sections.projectGroups) {
      for (const c of group.conversations) byId.set(c.id, c);
    }
    for (const conversations of folderSelectionConversations.values()) {
      for (const c of conversations) byId.set(c.id, c);
    }
    return [...byId.values()].filter(
      (c) => !c.provisional && (!hidePinnedHomeCopies || c.archived === true || !isVisiblePin(c)),
    );
  }, [sections.projectGroups, folderSelectionConversations, isVisiblePin, hidePinnedHomeCopies]);

  // The bulk-action bar lives under the header of the section it targets, so it
  // unmounts when that section empties (e.g. every selected session
  // archived/deleted). Exit selection mode in that case so the user isn't
  // stranded without its controls. Suppressed while the list is refetching: a
  // background refetch can briefly yield an empty page, and exiting on that
  // transient would kick the user out of selection mode mid-task. The projects
  // pool unions global-derived membership with the folder queries, so a single
  // folder's transient-empty refetch can't zero it while any member is still in
  // the global window (only a genuinely empty pool exits).
  useEffect(() => {
    if (!selectionMode || conversationsQuery.isFetching) return;
    const pool =
      selectionScope === "projects"
        ? projectSessionPool.length
        : displayPagination.rows.length + (unifiedSelection ? projectSessionPool.length : 0);
    if (pool === 0) onExitSelectionMode();
  }, [
    selectionMode,
    selectionScope,
    unifiedSelection,
    displayPagination.rows.length,
    projectSessionPool.length,
    conversationsQuery.isFetching,
    onExitSelectionMode,
  ]);

  // A collapsed folder only lists the active session, matching the folder body.
  const listedFolderRows = useCallback(
    (key: string, rows: readonly Conversation[]) =>
      expandedProjects.includes(key)
        ? rows
        : heldFolderRows(rows, displayedActiveId, collapsedFamilies),
    [expandedProjects, displayedActiveId, collapsedFamilies],
  );

  // Visible rows in render order (collapsed sections excluded) for the Cmd+↑/↓
  // session hotkey. Sections render in layout order.
  const orderedConversationIds = useMemo(() => {
    const ids: string[] = [];
    const seen = new Set<string>();
    const push = (list: readonly Conversation[]) => {
      for (const conversation of orderSessionFamilies(list, collapsedFamilies)) {
        if (conversation.provisional || seen.has(conversation.id)) continue;
        seen.add(conversation.id);
        ids.push(conversation.id);
      }
    };
    // A collapsed section hides its folders. A collapsed folder holds its active row.
    for (const { section, collapsed, groups, flatSessions, favoriteOrder } of projection) {
      if (collapsed) continue;
      if (section.kind === "projects" || section.kind === "other_projects") {
        for (const { group, rows } of groups) {
          push(listedFolderRows(group.name, rows));
        }
      } else if (section.kind === "favorites" && favoriteOrder !== undefined) {
        const groupById = new Map(groups.map((entry) => [entry.group.id, entry] as const));
        for (const ref of favoriteOrder) {
          if (ref.type === "session") {
            push(favoriteSessionsBySlot.get(ref.id) ?? []);
          } else {
            const entry = groupById.get(ref.id);
            if (entry !== undefined) {
              push(listedFolderRows(`fav:${section.id}:${entry.group.name}`, entry.rows));
            }
          }
        }
      } else if (section.kind === "other_sessions") {
        if (!effectiveCollapsedSections.includes("Shared")) push(sections.shared);
        if (sessionGroups) {
          for (const group of sessionGroups) {
            if (!effectiveCollapsedSections.includes(group.title)) push(group.conversations);
          }
        } else {
          push(sections.sessions);
        }
      } else {
        push(flatSessions);
      }
    }
    return ids;
  }, [
    projection,
    favoriteSessionsBySlot,
    collapsedFamilies,
    listedFolderRows,
    sections.shared,
    sections.sessions,
    sessionGroups,
    effectiveCollapsedSections,
  ]);

  // Poll's candidate pool in sidebar order: what the rendered sections hold,
  // with each project folder's own paginated rows in place of the global
  // window's subset. A row the sidebar doesn't hold (another page, another
  // filter) is not a target, and polling never fetches a page to find one.
  const pollingPopulation = useMemo(() => {
    const rows = projection.flatMap(({ section, groups, flatSessions }) => [
      ...groups.flatMap((group) => group.rows),
      // The flat list keeps every loaded row (not just the display page) as a
      // candidate; hiddenPollingIds below hides the ones past the page.
      ...(section.kind === "other_sessions"
        ? [...loadedSections.shared, ...loadedSections.sessions]
        : flatSessions),
    ]);
    return dedupeConversationsById(rows).filter((c) => c.archived !== true && !c.provisional);
  }, [projection, loadedSections.shared, loadedSections.sessions]);

  // Rows the rendered sidebar hides: a collapsed section, an unexpanded
  // project folder (or one whose section is collapsed), and flat rows past the
  // display page. Poll's plain cycle skips these; needs-response and unread
  // jumps still reach them.
  const hiddenPollingIds = useMemo(() => {
    const visibleIds = new Set<string>();
    for (const { section, collapsed, groups, flatSessions } of projection) {
      if (collapsed) continue;
      for (const { group, rows, instanceKeyPrefix } of groups) {
        // A favorite copy expands under its own `fav:<section>:<name>` key.
        const expandedKey =
          instanceKeyPrefix !== undefined ? `${instanceKeyPrefix}:${group.name}` : group.name;
        if (!expandedProjects.includes(expandedKey)) continue;
        for (const conversation of orderSessionFamilies(rows, collapsedFamilies))
          visibleIds.add(conversation.id);
      }
      if (section.kind === "other_sessions") {
        if (!effectiveCollapsedSections.includes("Shared")) {
          for (const conversation of orderSessionFamilies(sections.shared, collapsedFamilies))
            visibleIds.add(conversation.id);
        }
        if (sessionGroups) {
          for (const group of sessionGroups) {
            if (effectiveCollapsedSections.includes(group.title)) continue;
            for (const conversation of orderSessionFamilies(group.conversations, collapsedFamilies))
              visibleIds.add(conversation.id);
          }
        } else {
          for (const conversation of orderSessionFamilies(sections.sessions, collapsedFamilies))
            visibleIds.add(conversation.id);
        }
      } else {
        for (const conversation of orderSessionFamilies(flatSessions, collapsedFamilies))
          visibleIds.add(conversation.id);
      }
    }
    const hidden = new Set<string>();
    for (const conversation of pollingPopulation) {
      if (!visibleIds.has(conversation.id)) hidden.add(conversation.id);
    }
    return hidden;
  }, [
    pollingPopulation,
    projection,
    collapsedFamilies,
    expandedProjects,
    sections.shared,
    sections.sessions,
    sessionGroups,
    effectiveCollapsedSections,
  ]);

  const pollingArchive = useArchiveConversation();
  const pollingArchivePrompt = useArchivePrompt(activeId);
  useSessionPollingHotkeys({
    activeId,
    getConversations: async () => pollingPopulation,
    isCollapsed: (conversation) => hiddenPollingIds.has(conversation.id),
    onArchive: (conversation) =>
      new Promise<boolean>((resolve) => {
        pollingArchivePrompt.requestArchive(
          [conversation],
          (keepIds, worktreeArchiveMode) => {
            void pollingArchive
              .mutateAsync({
                id: conversation.id,
                archived: true,
                keepWorktree: keepIds.has(conversation.id),
                ...(worktreeArchiveMode ? { worktreeArchiveMode } : {}),
              })
              .then(
                () => {
                  showArchiveUndoToast(queryClient, [conversation], navigate);
                  resolve(true);
                },
                () => resolve(false),
              );
          },
          () => resolve(false),
        );
      }),
    canArchive: (conversation) => isOwnedByViewer(conversation, viewerId),
  });
  // Getter for the shift-select range, built on demand (at click time). Scopes
  // to whichever section is selectable: the flat Sessions list, or the sessions
  // across expanded project folders (in render order). For projects scope the
  // range uses each folder's own reported rows — the same source the folder
  // renders — so a shift target the global window hasn't loaded still resolves.
  // Rows outside the active scope have no checkboxes, so they never enter a range.
  getVisibleIdsRef.current = () => {
    if (selectionScope === "projects") {
      const ids: string[] = [];
      const seen = new Set<string>();
      for (const { collapsed, groups } of projection) {
        if (collapsed) continue;
        for (const { group, rows } of groups) {
          for (const conversation of orderSessionFamilies(
            listedFolderRows(group.name, rows),
            collapsedFamilies,
          )) {
            if (conversation.provisional || seen.has(conversation.id)) continue;
            seen.add(conversation.id);
            ids.push(conversation.id);
          }
        }
      }
      return ids;
    }
    const sessionsSection = projection.find(({ section }) => section.kind === "other_sessions");
    if (sessionsSection === undefined || sessionsSection.collapsed) return [];
    const projectIds = unifiedSelection
      ? projection.flatMap(({ collapsed, groups }) =>
          collapsed
            ? []
            : groups.flatMap(({ group, rows }) =>
                orderSessionFamilies(listedFolderRows(group.name, rows), collapsedFamilies).map(
                  (c) => c.id,
                ),
              ),
        )
      : [];
    const sharedIds = effectiveCollapsedSections.includes("Shared")
      ? []
      : orderSessionFamilies(sections.shared, collapsedFamilies).map((c) => c.id);
    const sessionIds = sessionGroups
      ? sessionGroups.flatMap((group) =>
          effectiveCollapsedSections.includes(group.title)
            ? []
            : orderSessionFamilies(group.conversations, collapsedFamilies).map((c) => c.id),
        )
      : orderSessionFamilies(sections.sessions, collapsedFamilies).map((c) => c.id);
    return [...new Set([...projectIds, ...sharedIds, ...sessionIds])].filter(
      (id) => !isTempConvId(id),
    );
  };

  useSessionSwitchHotkey(orderedConversationIds, activeId);

  // Cmd/Ctrl+1..9/0 jumps to the first ten pinned sessions (desktop only;
  // see the hook). Empty when the favorites section is collapsed.
  const pinnedSessionIds = useMemo(
    () =>
      favoritesSectionId !== null && collapsedSectionIds.includes(favoritesSectionId)
        ? []
        : sections.pinned
            .filter(isPinOrderUnit)
            .slice(0, SESSION_HOTKEY_DIGITS.length)
            .map((c) => c.id),
    [sections.pinned, collapsedSectionIds, favoritesSectionId],
  );
  usePinnedSessionHotkeys(pinnedSessionIds);
  // With quick_pick_palette, ⌘K's Next and Previous session step through the same rows.
  const publishesSessionOrder = useQuickPickPaletteEnabled();
  const listedSessionIds = useMemo(
    () => (publishesSessionOrder ? [...new Set(orderedConversationIds)] : NO_LISTED_SESSIONS),
    [publishesSessionOrder, orderedConversationIds],
  );
  usePublishSidebarSessionOrder(listedSessionIds, publishesSessionOrder ? resolvedActiveId : null);
  // Holding the command modifier shows each numbered row's jump number. The slots
  // come from the hotkey's own list, so a badge exists only where the key works.
  useCommandHoldTracking();
  const sessionShortcutSlots = useMemo(
    () =>
      new Map<string, number>(
        isMobile ? [] : pinnedSessionIds.map((id, slot): [string, number] => [id, slot]),
      ),
    [isMobile, pinnedSessionIds],
  );
  // ⌘K moves the open pinned session through the same writes a drop on a pin makes.
  const pinnedOrderIds = useMemo(
    () => sections.pinned.filter(isPinOrderUnit).map((c) => c.id),
    [sections.pinned],
  );
  const movePin = (sessionId: string, targetId: string) => {
    const writes = pinOrderWrites(sections.pinned, sessionId, targetId);
    if (writes.length > 0) reorderPins(writes);
  };
  usePinOrderPaletteCommands(
    {
      pinnedIds: pinnedOrderIds,
      reorderable: pinReorderEnabled,
      saving: pinWriting,
      move: movePin,
    },
    resolvedActiveId,
  );
  const pinOrder = useMemo(
    () =>
      pinReorderEnabled && !pinWriting
        ? {
            ids: sections.pinned.filter(isPinOrderUnit).map((c) => c.id),
            draggingId: activeDrag?.id ?? null,
            overId: overPin,
            below: pinBelow,
          }
        : null,
    [pinReorderEnabled, pinWriting, sections.pinned, activeDrag, overPin, pinBelow],
  );

  // Pinned membership is server-authoritative (the `omnigent.pinned` label),
  // so there's no client-side list to normalize against the loaded window —
  // the pinned query returns exactly the pinned sessions, unpinning removes the
  // label, and a deleted session drops out of the query on the server.
  const autoLoadBudget = useRef<AutoLoadBudget>({ scope: activeTab, count: 0 });
  const hasMorePages = displayPagination.hasMore;
  const fetchNextPage = displayPagination.loadMore;
  const { isFetchingNextPage } = conversationsQuery;

  const importing = useSessionImportStore((s) => s.importing);
  const importStatus = importing ? <SessionImportStatus onNavigate={onRowClick} /> : undefined;
  const sessionStatus = conversationsQuery.isError ? (
    <p role="status" className="px-2 py-1 text-destructive text-ui">
      {allConversations.length === 0
        ? `Failed to load: ${conversationsQuery.error instanceof Error ? conversationsQuery.error.message : String(conversationsQuery.error)}`
        : "Some sessions could not be loaded."}{" "}
      <button type="button" onClick={() => void conversationsQuery.refetch?.()}>
        Retry
      </button>
    </p>
  ) : conversationsQuery.isLoading ? (
    <p role="status" className="px-2 py-1 text-muted-foreground text-sm">
      Loading…
    </p>
  ) : undefined;
  const showShared = activeTab === "shared";
  // The Shared section replaces Sessions on the Shared filter (release-flagged).
  const sharedListOnly = groupingUi && !grouped && showShared;
  const unifiedHeaderOnProjects =
    unifiedSelection && projection.some(({ section }) => section.kind === "other_projects");
  const emptyMessage = searchQuery ? "No matching conversations" : "No sessions";
  const sessionsFilterMenu = (
    <SessionFilterMenu
      value={activeTab}
      onChange={onActiveTabChange}
      multiUser={multiUser}
      view={groupingUi ? view : null}
      onViewChange={updateView}
    />
  );

  // The Projects header's controls and the Select sessions entry points: the headers render
  // from these, and ⌘K offers the same rows while they're offered.
  const orderLoaded = projectOrder.data !== undefined;
  const orderSaving = saveOrder.isPending;
  const editingTitles = editingIds.size > 0;
  const orderingFacts = useMemo<ProjectOrderingFacts>(
    () => ({
      orderLoaded,
      saving: orderSaving,
      selecting: selectionMode,
      editing: editingTitles,
    }),
    [orderLoaded, orderSaving, selectionMode, editingTitles],
  );
  const projectsSectionShown = !grouped && !showShared;
  // A unified selection starts from the Projects header's own button.
  const hasProjectSessions = !unifiedSelection && projectSessionPool.length > 0;
  // Pinned rows can't be selected, so they don't make a sessions selection worth starting.
  const hasLooseSessions = sections.shared.length + sections.sessions.length > 0;
  const selectEntry = useMemo(
    () =>
      selectSessionsEntry({
        selectionMode,
        unifiedSelection,
        projectsSectionShown,
        hasLooseSessions,
        hasProjectSessions,
      }),
    [selectionMode, unifiedSelection, projectsSectionShown, hasLooseSessions, hasProjectSessions],
  );
  const manualProjectOrder = projectOrder.data?.sort_mode === "manual";
  const projectNamesInList = useMemo(
    () => unclaimedProjectGroups.map((group) => group.name),
    [unclaimedProjectGroups],
  );
  const otherProjectsSectionId =
    layout.sections.find((section) => section.kind === "other_projects")?.id ??
    DEFAULT_OTHER_PROJECTS_SECTION_ID;
  const projectsSectionCollapsed = effectiveCollapsedSections.includes(otherProjectsSectionId);
  const projectControls = useMemo(
    () =>
      projectListControls({
        selectionMode,
        sectionShown: projectsSectionShown,
        selectProjectSessions: selectEntry.projectMenuItem,
        manualOrder: manualProjectOrder,
        ordering: orderingFacts,
        projectNames: projectNamesInList,
        expandedProjects,
        sectionCollapsed: projectsSectionCollapsed,
      }),
    [
      selectionMode,
      projectsSectionShown,
      selectEntry.projectMenuItem,
      manualProjectOrder,
      orderingFacts,
      projectNamesInList,
      expandedProjects,
      projectsSectionCollapsed,
    ],
  );
  const changeProjectSort = (order: ProjectSortOrder) => {
    const ranks = new Map(projectOrder.data?.ordered_project_ids?.map((id, index) => [id, index]));
    const restored = [...projects].sort(
      (a, b) => (ranks.get(a.id ?? "") ?? Infinity) - (ranks.get(b.id ?? "") ?? Infinity),
    );
    saveOrder.mutate(order === "manual" ? restored : null);
  };
  const runProjectExpansion = (id: ProjectExpansionId) => {
    if (id === "expand-all") expandAllProjects(projectNamesInList);
    else collapseAllProjects();
  };
  // ⌘K's rows run what the controls would run now, not what they ran when the rows were built.
  const latestProjectRun = useRef({
    changeProjectSort,
    runProjectExpansion,
    enterSelection: onEnterSelectionMode,
    moveProject,
  });
  latestProjectRun.current = {
    changeProjectSort,
    runProjectExpansion,
    enterSelection: onEnterSelectionMode,
    moveProject,
  };
  const projectListCommands = useMemo(
    () =>
      sidebarEntryPaletteCommands(projectControls, selectEntry, {
        changeSort: (order) => latestProjectRun.current.changeProjectSort(order),
        runExpansion: (id) => latestProjectRun.current.runProjectExpansion(id),
        enterSelection: (scope) => latestProjectRun.current.enterSelection(scope),
      }),
    [projectControls, selectEntry],
  );
  useQuickPickPaletteCommands("sidebar-projects", "Projects", projectListCommands);
  // ⌘K moves the project in view with the folder menu's facts and move.
  const projectOrderNames = useMemo(() => projects.map((project) => project.name), [projects]);
  const publishedOrdering = useMemo(
    () => ({
      names: projectOrderNames,
      facts: orderingFacts,
      move: (name: string, destination: ProjectMoveDestination) =>
        latestProjectRun.current.moveProject(name, destination),
    }),
    [projectOrderNames, orderingFacts],
  );
  usePublishProjectOrdering(publishedOrdering);
  // The filter stays reachable while bulk-selecting; switching scope just exits
  // selection. Only the "select" entry point hides, being already active.
  // Memoized, as is the header below: the list re-renders on every row update (a
  // background turn edge), and the same element lets React skip these buttons.
  const selectSessionsButton = useMemo(
    () => (
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={SELECT_SESSIONS.menuLabel}
            data-testid="toggle-selection-mode"
            className="text-muted-foreground mobile-touch-target"
            onClick={(event) => {
              event.stopPropagation();
              onEnterSelectionMode("sessions");
            }}
          >
            <ListChecksIcon className="size-3.5" />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">{SELECT_SESSIONS.menuLabel}</TooltipContent>
      </Tooltip>
    ),
    [onEnterSelectionMode],
  );
  // A unified selection puts "Select sessions" on the Projects header instead.
  const sessionsHeaderActions = useMemo(
    () =>
      !selectionMode ? (
        <div className="flex items-center gap-0.5">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                asChild
                variant="ghost"
                size="icon-xs"
                aria-label="New session"
                data-testid="sessions-new-session"
                className="text-muted-foreground mobile-touch-target"
              >
                <Link
                  to="/"
                  componentId="sidebar.sessions_new_chat"
                  onClick={(event) => {
                    event.stopPropagation();
                    onActiveTabChange("mine");
                    onRowClick(event);
                  }}
                >
                  <MessageCirclePlusIcon className="size-3.5" />
                </Link>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom" shortcut={newSessionShortcut.keys}>
              New session
            </TooltipContent>
          </Tooltip>
        </div>
      ) : undefined,
    [selectionMode, onActiveTabChange, onRowClick, newSessionShortcut.keys],
  );

  // Archived sessions are surfaced on the Settings page, not here, so they
  // don't count toward the sidebar's empty-state threshold. Each project
  // counts itself (not just its loaded chats) so an empty project still
  // renders its "Projects" header + "No sessions" folder rather than the global
  // empty-state message. `sections` is tab-scoped, so this counts the active
  // tab only (Projects is empty on the Shared tab).
  const totalVisible =
    sections.pinned.length +
    sections.shared.length +
    sections.sessions.length +
    sections.projectGroups.length +
    sections.projectGroups.reduce((sum, g) => sum + g.conversations.length, 0);

  // The shared ProjectFolder props; only the ordering source and scroll root
  // differ between the Projects group and a user `projects` section.
  const renderProjectFolder = (
    group: SidebarProjectGroup,
    ordering: ProjectFolderOrdering | undefined,
    scrollRoot: RefObject<HTMLElement | null>,
  ) => (
    <ProjectFolder
      collapsedFamilies={collapsedFamilies}
      onToggleFamily={toggleFamily}
      scrollRoot={scrollRoot}
      sessionShortcutSlots={sessionShortcutSlots}
      pageSize={projectFolderCollapse ? projectFolderPageSize : undefined}
      key={group.name}
      ordering={ordering}
      reorderable={reorderable}
      name={group.name}
      projectId={group.id}
      placeholder={group.placeholder}
      includeSharedRuns={includeSharedRuns}
      icon={group.icon}
      windowConversations={group.conversations}
      archived={activeTab === "archived"}
      activeConversationId={displayedActiveId}
      expanded={expandedProjects.includes(group.name)}
      active={selectedNewSessionProjectName === group.name}
      composerActive={newSessionProjectName === group.name}
      homeActive={projectHomeName === group.name}
      onActivate={
        onOpenProjectHome && !group.placeholder ? () => onOpenProjectHome(group) : undefined
      }
      onSelectNewSessionTarget={() =>
        onSelectProjectNewSessionTarget({ id: group.id, name: group.name })
      }
      onToggleCollapsed={() => toggleProjectExpanded(group.name)}
      pinnedConversationIds={pinnedConversationIds}
      activeOverride={activeOverride}
      frozenSortKeys={frozenKeys}
      onRowClick={onRowClick}
      onTogglePinned={handleTogglePinned}
      selectionMode={projectsSelecting}
      selectedIds={selectedIds}
      onToggleSelected={onToggleSelected}
      onProjectAssigned={expandProject}
      onProjectRenamed={handleProjectRenamed}
      onConversationsLoaded={handleFolderConversationsLoaded}
    />
  );

  // Where to draw the folder reorder line, when this folder is the target of a
  // same-section drag. Cross-section drags are moves, not reorders, so they
  // draw no line.
  const projectInsertion = (
    groups: ResolvedProjectGroup[],
    targetName: string,
  ): "before" | "after" | undefined => {
    if (draggedProject === null || overProject !== targetName || draggedProject === targetName) {
      return undefined;
    }
    const from = groups.findIndex(({ group }) => group.name === draggedProject);
    const to = groups.findIndex(({ group }) => group.name === targetName);
    if (from < 0 || to < 0 || from === to) return undefined;
    return from < to ? "after" : "before";
  };

  // Where to draw the section reorder line, when this section is the target.
  const sectionInsertion = (sectionId: string): "before" | "after" | undefined => {
    if (draggedSection === null || overSection !== sectionId || draggedSection === sectionId) {
      return undefined;
    }
    const from = layout.sections.findIndex((section) => section.id === draggedSection);
    const to = layout.sections.findIndex((section) => section.id === sectionId);
    if (from < 0 || to < 0 || from === to) return undefined;
    return from < to ? "after" : "before";
  };

  const sectionDragDisabled = selectionMode || editingIds.size > 0;
  const projectDragActive = draggedProject !== null;
  const projectSortAlphabetical = projectOrder.data?.sort_mode !== "manual";

  // Section structure comes from the muted micro-headers + whitespace
  // alone (Linear-style) — no icons or counts in the headers, no divider
  // rules between groups.
  const removalTargetContainer = scrollContainerRef.current?.parentElement;
  const detachIntoList = activeDrag?.canDetachNest === true && !activeDrag.canMoveProject;
  const showProjectRemoval =
    !showShared &&
    !grouped &&
    activeDrag?.canMoveProject &&
    activeDrag.project !== null &&
    sections.sessions.length === 0;
  return (
    <SidebarRowDataProvider
      projectNamesById={projectNamesById}
      projectIconsById={projectIconsById}
      hostsById={hostsById}
      show={view.show}
      isMobile={isMobile}
      viewerId={viewerId}
      resolvedViewerId={resolvedViewerId}
      serverInfo={serverInfo}
      onActivate={activateRow}
      suppressedScrollIdRef={suppressedScrollIdRef}
      onReorder={reorderSessions}
      nestMoves={nestMoveValue}
      worktreeStatusEnabled={worktreeStatusReady}
    >
      <SidebarLayoutContext.Provider value={sidebarLayoutContextValue}>
        {pollingArchivePrompt.dialog}
        <DndContext
          sensors={sensors}
          modifiers={isMobile ? SIDEBAR_VERTICAL_DRAG_MODIFIERS : undefined}
          collisionDetection={(args) => {
            const activeType = args.active.data.current?.type;
            const isProjectDrag = activeType === "project-order";
            const isSectionDrag = activeType === "section-order";
            const isReorderOnly = args.active.data.current?.reorderOnly === true;
            let collisionRect = args.collisionRect;
            if (collisionRect.width === 0 && collisionRect.height === 0) {
              if (args.pointerCoordinates) {
                const { x: left, y: top } = args.pointerCoordinates;
                collisionRect = { ...collisionRect, left, right: left, top, bottom: top };
              } else {
                const activeRect = args.droppableRects.get(args.active.id);
                if (activeRect) {
                  const atOrigin = collisionRect.left === 0 && collisionRect.top === 0;
                  const left = atOrigin ? activeRect.left : collisionRect.left;
                  const top = atOrigin ? activeRect.top : collisionRect.top;
                  collisionRect = {
                    ...collisionRect,
                    left,
                    right: left + activeRect.width,
                    top,
                    bottom: top + activeRect.height,
                    width: activeRect.width,
                    height: activeRect.height,
                  };
                }
              }
            }
            const droppableContainers = args.droppableContainers.filter((container) => {
              const type = container.data.current?.type;
              // A favorites copy drags only to reorder pins or to leave
              // favorites (the ungroup / Sessions zone).
              if (isReorderOnly)
                return type === "pin-order" || type === "fav-item" || type === "ungroup";
              // A session dropped on a favorite project files into that folder;
              // dragging the project header itself still reorders favorites.
              if (
                activeType === "session" &&
                type === "fav-item" &&
                container.data.current?.refType === "project"
              )
                return false;
              // A project drag may reorder a folder header or land on a
              // section; a session drag must never land on either.
              if (isProjectDrag)
                return type === "project-order" || type === "section" || type === "favorites";
              if (isSectionDrag) return type === "section-order";
              if (type === "detach-nest") return args.active.data.current?.canDetachNest === true;
              if (type === "session-nest") {
                const source = args.active.data.current;
                const destination = container.data.current?.destination;
                return (
                  destination?.id !== source?.id &&
                  (source?.canMoveNest === true ||
                    (source?.canDetachNest === true && destination?.family?.id === source.familyId))
                );
              }
              if (args.active.data.current?.canManage === false) return type === "session-grid";
              if (type === "session-order") {
                const source = args.active.data.current;
                return (
                  source?.reorderGroup !== undefined &&
                  container.data.current?.id !== source?.id &&
                  container.data.current?.group === source.reorderGroup
                );
              }
              // A session drop must not land on the project-only favorites
              // wrapper; the section's own pin target handles it.
              return (
                type !== "project-order" &&
                type !== "section" &&
                type !== "section-order" &&
                type !== "favorites"
              );
            });
            const folderContainers = droppableContainers.filter(
              (container) => container.data.current?.type === "project-order",
            );
            const hasProjectsSection = layout.sections.some(
              (section) => section.kind === "projects",
            );
            if (!args.pointerCoordinates) {
              return closestCenter({
                ...args,
                collisionRect,
                droppableContainers:
                  isProjectDrag && !hasProjectsSection ? folderContainers : droppableContainers,
              });
            }
            if (isSectionDrag) {
              const direct = pointerWithin({ ...args, droppableContainers });
              if (direct.length > 0) return direct;
              const { x, y } = args.pointerCoordinates;
              const sidebar = scrollContainerRef.current?.getBoundingClientRect();
              if (
                sidebar &&
                sidebar.width > 0 &&
                (x < sidebar.left - 24 || x > sidebar.right + 48)
              ) {
                return [];
              }
              const wrappers =
                scrollContainerRef.current?.querySelectorAll<HTMLElement>("[data-section-id]");
              if (wrappers) {
                for (const wrapper of wrappers) {
                  const sectionId = wrapper.getAttribute("data-section-id");
                  if (!sectionId) continue;
                  const rect = wrapper.getBoundingClientRect();
                  if (rect.height > 0 && y >= rect.top && y <= rect.bottom) {
                    const hit = droppableContainers.find((c) => c.data.current?.id === sectionId);
                    if (hit) {
                      return [{ id: hit.id, data: { droppableContainer: hit, value: 0 } }];
                    }
                  }
                }
              }
              const rects = droppableContainers
                .map((c) => args.droppableRects.get(c.id))
                .filter((r) => r != null);
              if (
                rects.length === 0 ||
                y < Math.min(...rects.map((r) => r.top)) - 12 ||
                y > Math.max(...rects.map((r) => r.bottom)) + 12
              ) {
                return [];
              }
              return closestCenter({
                ...args,
                collisionRect: { left: x, right: x, top: y, bottom: y, width: 0, height: 0 },
                droppableContainers,
              });
            }
            if (!isProjectDrag) {
              const collisions = pointerWithin({ ...args, droppableContainers });
              const detach = collisions.find((hit) => hit.id === "detach-nest");
              if (detach) return [detach];
              const source = args.active.data.current;
              const nest = collisions.find((hit) => {
                const container = hit.data?.droppableContainer;
                if (container?.data.current?.type !== "session-nest" || !args.pointerCoordinates)
                  return false;
                const rect = args.droppableRects.get(container.id);
                return (
                  rect &&
                  Math.abs(args.pointerCoordinates.y - (rect.top + rect.height / 2)) <
                    rect.height / 4
                );
              });
              if (nest) {
                const destination = nest.data?.droppableContainer.data.current?.destination;
                return destination?.family?.id === source?.familyId ? [] : [nest];
              }
              const detachToList = collisions.find(
                (hit) => hit.data?.droppableContainer.data.current?.type === "detach-nest",
              );
              if (detachToList) return [detachToList];
              const targets = collisions.filter(
                (hit) => hit.data?.droppableContainer.data.current?.type !== "session-nest",
              );
              const row = targets.find(
                (hit) => hit.data?.droppableContainer.data.current?.type === "session-order",
              );
              if (row) return [row];
              const [first, ...rest] = targets;
              const target = first?.data?.droppableContainer.data.current;
              const rect = first && args.droppableRects.get(first.id);
              if (
                rect &&
                (target?.type === "pin-order" ||
                  (target?.type === "fav-item" && target.refType === "session"))
              ) {
                const below = args.pointerCoordinates.y > rect.top + rect.height / 2;
                return [{ ...first, data: { ...first.data, below } }, ...rest];
              }
              return targets;
            }
            // Dropping a project onto a favorites section adds it there,
            // whether or not a `projects` section exists.
            const favoriteContainers = droppableContainers.filter(
              (container) => container.data.current?.type === "favorites",
            );
            const favoriteCollisions = pointerWithin({
              ...args,
              droppableContainers: favoriteContainers,
            });
            if (favoriteCollisions.length > 0) return favoriteCollisions;
            if (!hasProjectsSection) {
              return closestCenter({
                ...args,
                collisionRect,
                droppableContainers: folderContainers,
              });
            }
            const sectionContainers = droppableContainers.filter(
              (container) => container.data.current?.type === "section",
            );
            // Restrict project drops to the project list inside the sidebar.
            const rects = droppableContainers
              .map((c) => args.droppableRects.get(c.id))
              .filter((r) => r != null);
            const y = args.pointerCoordinates.y;
            const x = args.pointerCoordinates.x;
            const sidebar = scrollContainerRef.current?.getBoundingClientRect();
            if (sidebar && (x < sidebar.left || x > sidebar.right)) return [];
            if (
              !rects.length ||
              y < Math.min(...rects.map((r) => r.top)) - 10 ||
              y > Math.max(...rects.map((r) => r.bottom)) + 10
            )
              return [];
            // A folder header wins over the section wrapper it sits inside, so
            // a drop on a folder reorders / moves to its section, while a drop
            // on a section's header or empty body lands on the section.
            const folderCollisions = pointerWithin({
              ...args,
              droppableContainers: folderContainers,
            });
            if (folderCollisions.length > 0) return folderCollisions;
            const sectionCollisions = pointerWithin({
              ...args,
              droppableContainers: sectionContainers,
            });
            if (sectionCollisions.length === 0) return [];
            const target = sectionContainers.find(
              (container) => container.id === sectionCollisions[0]?.id,
            )?.data.current;
            const sourceName = args.active.data.current?.name as string;
            const source = projects.find((project) => project.name === sourceName);
            const currentSectionId =
              source === undefined || source.id === null
                ? null
                : sectionOfProject(layout, source.id);
            const targetSectionId =
              target?.kind === "other_projects" ? null : (target?.id as string | undefined);
            if (currentSectionId === targetSectionId) {
              // Reordering inside the hit section: only its own folders are
              // candidates, or a folder of a neighbouring section that lies
              // nearer the pointer would win and the drop would read as a
              // cross-section move.
              const sectionProjectIds =
                targetSectionId === null
                  ? null
                  : new Set(
                      layout.sections.find((section) => section.id === targetSectionId)
                        ?.projectIds ?? [],
                    );
              const inHitSection = (name: string) => {
                if (targetSectionId === null) {
                  return unclaimedProjectGroups.some((group) => group.name === name);
                }
                const project = projects.find((candidate) => candidate.name === name);
                return (
                  project !== undefined && project.id !== null && sectionProjectIds!.has(project.id)
                );
              };
              return closestCenter({
                ...args,
                collisionRect,
                droppableContainers: folderContainers.filter((container) =>
                  inHitSection(container.data.current?.name as string),
                ),
              });
            }
            return sectionCollisions;
          }}
          // Always-measure so the transient "remove from project" zone (mounted at
          // drag start) is registered as a drop target without a stale layout cache.
          measuring={SIDEBAR_DRAG_MEASURING}
          onDragStart={handleDragStart}
          onDragEnd={handleDragEnd}
          onDragOver={(event) => {
            const over = event.over?.data.current;
            setOverProject(over?.type === "project-order" ? (over.name as string) : null);
            setOverSection(over?.type === "section-order" ? (over.id as string) : null);
            setOverPin(
              over?.type === "pin-order"
                ? (over.id as string)
                : over?.type === "fav-item" && over.refType === "session"
                  ? (over.refId as string)
                  : null,
            );
          }}
          onDragMove={(event) => setPinBelow(event.collisions?.[0]?.data?.below === true)}
          onDragCancel={() => {
            setActiveDrag(null);
            setOverPin(null);
            setPinBelow(false);
            setDraggedProject(null);
            setOverProject(null);
            setDraggedSection(null);
            setOverSection(null);
            setDraggedFavorite(null);
          }}
        >
          {activeDrag && <GridDropTargets sessionId={activeDrag.id} />}
          {(activeDrag?.canDetachNest || showProjectRemoval) &&
            removalTargetContainer &&
            createPortal(
              <div className="absolute inset-x-0 top-full z-[60] flex h-12 gap-1 px-1">
                {activeDrag?.canDetachNest && <UngroupDropZone nest />}
                {showProjectRemoval && <UngroupDropZone nest={false} />}
              </div>,
              removalTargetContainer,
            )}
          <RowEditHoldContext.Provider value={reportRowEditing}>
            <PinSavingContext.Provider value={pinWriting}>
              <div
                className="flex flex-col gap-6"
                data-testid="sidebar-conversation-list"
                // Freeze the sort order while the pointer is over the list so rows
                // never move under the cursor. The frozen-keys map is cleared by the
                // effect above once no hold (pointer or open rename edit) remains.
                onMouseOver={(event) =>
                  setPointerInside(event.currentTarget.contains(event.target as Node))
                }
                onMouseLeave={() => setPointerInside(false)}
              >
                {totalVisible === 0 && searchQuery && !sessionStatus && !importing ? (
                  <>
                    <p className="px-2 py-1 text-ui text-muted-foreground">{emptyMessage}</p>
                    {/* The list is one paginated stream ordered by updated_at across
              owned + shared sessions, so the current filter can be empty on the
              loaded window while its sessions live on a later page. Keep the
              sentinel mounted so pagination continues instead of stranding the
              user on a false "empty" state. */}
                    {hasMorePages && (
                      <InfiniteScrollSentinel
                        scopeKey={activeTab}
                        budgetRef={autoLoadBudget}
                        maxAutoLoads={displayPagination.maxAutoLoads}
                        hasMore={hasMorePages}
                        isFetching={isFetchingNextPage}
                        fetchMore={fetchNextPage}
                        scrollRoot={scrollContainerRef}
                      />
                    )}
                  </>
                ) : (
                  <SortableContext
                    items={projection
                      .filter(
                        ({ section, flatSessions }) =>
                          section.kind !== "favorites" ||
                          section.implicit !== true ||
                          flatSessions.length > 0,
                      )
                      .map(({ section }) => sectionOrderId(section.id))}
                    strategy={verticalListSortingStrategy}
                  >
                    {projection.map(
                      ({
                        section,
                        collapsed: sectionCollapsed,
                        groups,
                        flatSessions,
                        favoriteOrder,
                      }) => {
                        const toggleCollapsed = () => effectiveToggleSectionCollapsed(section.id);
                        const marker = sectionMarkers.get(section.id);
                        const sectionShellProps = {
                          dragDisabled: sectionDragDisabled,
                          insertion: sectionInsertion(section.id),
                          projectDragActive,
                          dropHighlightClass: DROP_TARGET_HIGHLIGHT,
                        };
                        switch (section.kind) {
                          case "favorites": {
                            // The default favorites section stays hidden while it has
                            // no rows; an explicit one keeps its header and hint.
                            const favoriteGroups = new Map(
                              groups.map((entry) => [entry.group.id, entry] as const),
                            );
                            const hasFavoriteRows = (favoriteOrder ?? []).length > 0;
                            if (section.implicit === true && !hasFavoriteRows) return null;
                            // Drop a session here to pin it — pin-precedence then floats
                            // it out of any project into this section. Active only while
                            // dragging an unpinned session; outline-only highlight.
                            return (
                              <SidebarSection
                                key={section.id}
                                section={section}
                                fallbackScrollRoot={scrollContainerRef}
                                {...sectionShellProps}
                              >
                                {(body, optionsAction, headerDrag) => (
                                  <PinDropZone active={activeDrag != null && !activeDrag.isPinned}>
                                    <PinOrderContext.Provider value={pinOrder}>
                                      <ConversationSection
                                        collapsedFamilies={collapsedFamilies}
                                        onToggleFamily={toggleFamily}
                                        sessionShortcutSlots={sessionShortcutSlots}
                                        headerDrag={headerDrag}
                                        title={section.name}
                                        conversations={flatSessions}
                                        hasRows={hasFavoriteRows}
                                        activeConversationId={displayedActiveId}
                                        pinnedConversationIds={pinnedConversationIds}
                                        marker={marker?.state ?? null}
                                        backgroundActivityCount={
                                          marker?.backgroundActivityCount ?? 0
                                        }
                                        collapsed={sectionCollapsed}
                                        onToggleCollapsed={toggleCollapsed}
                                        onRowClick={onRowClick}
                                        onTogglePinned={handleTogglePinned}
                                        selectionMode={false}
                                        selectedIds={selectedIds}
                                        onToggleSelected={onToggleSelected}
                                        onProjectAssigned={expandProject}
                                        headerAction={optionsAction}
                                        bodyRef={body.bodyRef}
                                        bodyMaxHeight={body.maxHeight}
                                        emptyMessage={
                                          section.implicit === true
                                            ? undefined
                                            : "Drag sessions here or use Add to favorites"
                                        }
                                        renderRows={() => (
                                          <SortableContext
                                            items={(favoriteOrder ?? []).map((ref) =>
                                              favItemId(section.id, ref.type, ref.id),
                                            )}
                                            strategy={verticalListSortingStrategy}
                                          >
                                            <ul className="flex flex-col gap-px">
                                              {(favoriteOrder ?? []).map((ref, index) => {
                                                if (ref.type === "session") {
                                                  const members = favoriteSessionsBySlot.get(
                                                    ref.id,
                                                  );
                                                  if (!members?.length) return null;
                                                  const familyId = members[0].family?.id;
                                                  const expanded =
                                                    familyId !== undefined &&
                                                    !collapsedFamilies.has(familyId);
                                                  const visibleMembers = expanded
                                                    ? members
                                                    : members.slice(0, 1);
                                                  return (
                                                    <Fragment
                                                      key={favItemId(section.id, "session", ref.id)}
                                                    >
                                                      {visibleMembers.map(
                                                        (conversation, memberIndex) => {
                                                          const key = `${section.id}:${conversation.id}`;
                                                          const isCanonical =
                                                            canonicalInstanceKeys.get(
                                                              conversation.id,
                                                            ) === key;
                                                          return (
                                                            <ConversationRow
                                                              key={favItemId(
                                                                section.id,
                                                                "session",
                                                                nestedSessionSidebarKey(
                                                                  conversation.id,
                                                                ),
                                                              )}
                                                              conversation={conversation}
                                                              familyIndented={memberIndex > 0}
                                                              familyNestedCount={
                                                                memberIndex === 0 &&
                                                                members.length > 1
                                                                  ? members.filter(
                                                                      (member, idx) =>
                                                                        idx > 0 &&
                                                                        !member.nested_draft_source_id,
                                                                    ).length || undefined
                                                                  : undefined
                                                              }
                                                              familyParentTitle={
                                                                memberIndex > 0 && members[0]
                                                                  ? conversationDisplayLabel(
                                                                      members[0],
                                                                    )
                                                                  : undefined
                                                              }
                                                              familyParentId={
                                                                memberIndex > 0 && members[0]
                                                                  ? members[0].id
                                                                  : undefined
                                                              }
                                                              familyExpanded={
                                                                memberIndex === 0 &&
                                                                members.length > 1
                                                                  ? expanded
                                                                  : undefined
                                                              }
                                                              onToggleFamily={() =>
                                                                familyId !== undefined &&
                                                                toggleFamily(familyId)
                                                              }
                                                              instanceKey={
                                                                isCanonical ? conversation.id : key
                                                              }
                                                              canonical={isCanonical}
                                                              pinReorderCopy
                                                              suppressScrollOnClick
                                                              favoriteItem={
                                                                conversation.id === ref.id
                                                                  ? { sectionId: section.id, index }
                                                                  : undefined
                                                              }
                                                              isActive={
                                                                conversation.id ===
                                                                  displayedActiveId ||
                                                                !!conversation.nested_draft_source_id
                                                              }
                                                              inActiveGrid={Boolean(
                                                                grids?.activeGrid &&
                                                                gridSessionIds(
                                                                  grids.activeGrid.layout,
                                                                ).includes(conversation.id),
                                                              )}
                                                              gridSelected={
                                                                conversation.id ===
                                                                grids?.selectedSessionId
                                                              }
                                                              gridsEnabled={grids?.enabled ?? false}
                                                              isPinned
                                                              shortcutSlot={sessionShortcutSlots.get(
                                                                conversation.id,
                                                              )}
                                                              onClick={onRowClick}
                                                              onTogglePinned={handleTogglePinned}
                                                              selectionMode={false}
                                                              isSelected={selectedIds.has(
                                                                conversation.id,
                                                              )}
                                                              onToggleSelected={onToggleSelected}
                                                              onProjectAssigned={expandProject}
                                                              showGoalSessionMarkers={
                                                                showGoalSessionMarkers
                                                              }
                                                            />
                                                          );
                                                        },
                                                      )}
                                                    </Fragment>
                                                  );
                                                }
                                                const entry = favoriteGroups.get(ref.id);
                                                if (entry === undefined) return null;
                                                const expandedKey = `fav:${section.id}:${entry.group.name}`;
                                                return (
                                                  <FavoriteProjectCopy
                                                    collapsedFamilies={collapsedFamilies}
                                                    onToggleFamily={toggleFamily}
                                                    sessionShortcutSlots={sessionShortcutSlots}
                                                    key={favItemId(section.id, "project", ref.id)}
                                                    entry={entry}
                                                    sectionId={section.id}
                                                    index={index}
                                                    canonicalInstanceKeys={canonicalInstanceKeys}
                                                    expanded={expandedProjects.includes(
                                                      expandedKey,
                                                    )}
                                                    onToggleCollapsed={() =>
                                                      toggleProjectExpanded(expandedKey)
                                                    }
                                                    windowConversations={entry.group.conversations}
                                                    activeConversationId={displayedActiveId}
                                                    selectedNewSessionProjectName={
                                                      selectedNewSessionProjectName
                                                    }
                                                    onSelectProjectNewSessionTarget={
                                                      onSelectProjectNewSessionTarget
                                                    }
                                                    pinnedConversationIds={pinnedConversationIds}
                                                    activeOverride={activeOverride}
                                                    frozenSortKeys={frozenKeys}
                                                    scrollRoot={body.scrollRoot}
                                                    onRowClick={onRowClick}
                                                    onTogglePinned={handleTogglePinned}
                                                    selectionMode={projectsSelecting}
                                                    selectedIds={selectedIds}
                                                    onToggleSelected={onToggleSelected}
                                                    onProjectAssigned={expandProject}
                                                    onConversationsLoaded={
                                                      handleFolderConversationsLoaded
                                                    }
                                                  />
                                                );
                                              })}
                                            </ul>
                                          </SortableContext>
                                        )}
                                      />
                                    </PinOrderContext.Provider>
                                  </PinDropZone>
                                )}
                              </SidebarSection>
                            );
                          }
                          case "projects": {
                            return (
                              <SidebarSection
                                key={section.id}
                                section={section}
                                fallbackScrollRoot={scrollContainerRef}
                                {...sectionShellProps}
                              >
                                {(body, optionsAction, headerDrag) => (
                                  <SectionGroup
                                    headerDrag={headerDrag}
                                    title={section.name}
                                    collapsed={sectionCollapsed}
                                    onToggleCollapsed={toggleCollapsed}
                                    marker={marker?.state ?? null}
                                    backgroundActivityCount={marker?.backgroundActivityCount ?? 0}
                                    headerAction={optionsAction}
                                  >
                                    <SortableContext
                                      items={groups.map(({ group }) => projectDragId(group.name))}
                                      strategy={verticalListSortingStrategy}
                                    >
                                      <SectionBody body={body} className="flex flex-col gap-px">
                                        {groups.map(({ group }, index) =>
                                          renderProjectFolder(
                                            group,
                                            {
                                              disabled:
                                                projectSortAlphabetical ||
                                                !projectOrder.data ||
                                                saveOrder.isPending ||
                                                selectionMode ||
                                                editingIds.size > 0,
                                              dragDisabled: selectionMode || editingIds.size > 0,
                                              first: index === 0,
                                              last: index === groups.length - 1,
                                              move: (destination) =>
                                                group.id !== null &&
                                                moveProjectInSection(
                                                  section.id,
                                                  group.id,
                                                  (ids, from) => {
                                                    if (destination === "top") return 0;
                                                    if (destination === "bottom")
                                                      return ids.length - 1;
                                                    const adjacent =
                                                      groups[
                                                        index + (destination === "up" ? -1 : 1)
                                                      ];
                                                    if (
                                                      adjacent === undefined ||
                                                      adjacent.group.id === null
                                                    )
                                                      return from;
                                                    const adjacentIndex = ids.indexOf(
                                                      adjacent.group.id,
                                                    );
                                                    return adjacentIndex < 0 ? from : adjacentIndex;
                                                  },
                                                ),
                                              insertion: projectInsertion(groups, group.name),
                                            },
                                            body.scrollRoot,
                                          ),
                                        )}
                                        {groups.length === 0 && !sectionCollapsed && (
                                          <p className="px-2 py-1 text-ui text-muted-foreground">
                                            No projects in this section
                                          </p>
                                        )}
                                      </SectionBody>
                                    </SortableContext>
                                  </SectionGroup>
                                )}
                              </SidebarSection>
                            );
                          }
                          case "other_projects":
                            // Projects claimed by no `projects` section, in the
                            // global project order. The header keeps the full
                            // project-list actions (create, order, expand all).
                            return (
                              <SidebarSection
                                key={section.id}
                                section={section}
                                fallbackScrollRoot={scrollContainerRef}
                                {...sectionShellProps}
                              >
                                {(body, optionsAction, headerDrag) => (
                                  <SectionGroup
                                    headerDrag={headerDrag}
                                    title={section.name}
                                    collapsed={sectionCollapsed}
                                    onToggleCollapsed={toggleCollapsed}
                                    marker={marker?.state ?? null}
                                    backgroundActivityCount={marker?.backgroundActivityCount ?? 0}
                                    afterHeader={
                                      projectsSelecting ? (
                                        <BulkActionBar
                                          selectedIds={selectedIds}
                                          allConversations={
                                            unifiedSelection
                                              ? [...projectSessionPool, ...displayPagination.rows]
                                              : projectSessionPool
                                          }
                                          onDeselectAll={onDeselectAll}
                                          onExit={onExitSelectionMode}
                                          onProjectAssigned={expandProject}
                                        />
                                      ) : undefined
                                    }
                                    persistentHeaderAction={
                                      unifiedHeaderOnProjects ? sessionsFilterMenu : undefined
                                    }
                                    headerAction={
                                      !selectionMode ? (
                                        <>
                                          <ProjectHeaderActions
                                            hostId={defaultProjectHostId}
                                            hosts={hosts}
                                            hostsLoading={hostsLoading}
                                            menuShown={projectControls.menuShown}
                                            sortChoices={projectControls.sort}
                                            onSortChange={changeProjectSort}
                                            expansion={projectControls.expansion}
                                            onExpansion={runProjectExpansion}
                                            selectProjectSessions={selectEntry.projectMenuItem}
                                            onProjectCreated={expandProject}
                                            onEnterSelectionMode={() =>
                                              onEnterSelectionMode("projects")
                                            }
                                          />
                                          {unifiedHeaderOnProjects && selectSessionsButton}
                                          {optionsAction}
                                        </>
                                      ) : undefined
                                    }
                                  >
                                    <SortableContext
                                      items={unclaimedProjectGroups.map((group) =>
                                        projectDragId(group.name),
                                      )}
                                      strategy={verticalListSortingStrategy}
                                    >
                                      <SectionBody body={body} className="flex flex-col gap-px">
                                        {groups.map(({ group }, index) =>
                                          renderProjectFolder(
                                            group,
                                            {
                                              disabled:
                                                !projectOrder.data ||
                                                saveOrder.isPending ||
                                                selectionMode ||
                                                editingIds.size > 0,
                                              dragDisabled: layout.sections.some(
                                                (candidate) => candidate.kind === "projects",
                                              )
                                                ? selectionMode || editingIds.size > 0
                                                : undefined,
                                              first: index === 0,
                                              last: index === groups.length - 1,
                                              move: (destination) =>
                                                moveProject(group.name, destination),
                                              insertion: projectInsertion(groups, group.name),
                                            },
                                            body.scrollRoot,
                                          ),
                                        )}
                                        {groups.length === 0 && !sectionCollapsed && (
                                          <p className="px-2 py-1 text-ui text-muted-foreground">
                                            No projects
                                          </p>
                                        )}
                                      </SectionBody>
                                    </SortableContext>
                                  </SectionGroup>
                                )}
                              </SidebarSection>
                            );
                          case "other_sessions": {
                            // Always rendered, even with no rows: the header carries
                            // the filter menu, so hiding it on an empty slice would
                            // strand the viewer with no way to pick another filter.
                            const renderedGroups = [
                              ...(sections.shared.length > 0 || sharedListOnly
                                ? [{ title: "Shared", conversations: sections.shared }]
                                : []),
                              ...(sharedListOnly
                                ? []
                                : (sessionGroups ?? [
                                    { title: section.name, conversations: sections.sessions },
                                  ])),
                            ];
                            const paginationGroupIndex = renderedGroups.findLastIndex((group) =>
                              group.title === "Shared"
                                ? !effectiveCollapsedSections.includes("Shared")
                                : sessionGroups
                                  ? !effectiveCollapsedSections.includes(group.title)
                                  : !sectionCollapsed,
                            );
                            return (
                              <SidebarSection
                                key={section.id}
                                section={section}
                                fallbackScrollRoot={scrollContainerRef}
                                {...sectionShellProps}
                              >
                                {(body, optionsAction, headerDrag) => (
                                  // Drop a session here to send it to the flat
                                  // "Chats" list — where unfiled, unpinned sessions
                                  // live. Active while dragging a filed session
                                  // (removes it from its project) or a pinned one
                                  // (unpins it), since both have somewhere to land.
                                  <ChatsDropZone
                                    active={
                                      activeDrag != null &&
                                      (detachIntoList ||
                                        sessionsListAcceptsDrop(activeDrag, grouped))
                                    }
                                    detachNest={detachIntoList}
                                  >
                                    {renderedGroups.map((sessionGroup, groupIndex) => (
                                      <ConversationSection
                                        collapsedFamilies={collapsedFamilies}
                                        onToggleFamily={toggleFamily}
                                        sessionShortcutSlots={sessionShortcutSlots}
                                        key={sessionGroup.title}
                                        headerDrag={headerDrag}
                                        title={
                                          sessionGroups &&
                                          sessionGroup.title !== "Shared" &&
                                          groupIndex > 0
                                            ? sessionGroup.title.replace(
                                                /^(?:Created|Updated) (.)/,
                                                (_, initial: string) => initial.toUpperCase(),
                                              )
                                            : sessionGroup.title
                                        }
                                        active={
                                          !sessionGroups &&
                                          sessionGroup.title !== "Shared" &&
                                          noProjectNewSessionTargetSelected
                                        }
                                        onSelect={
                                          sessionGroups || sessionGroup.title === "Shared"
                                            ? undefined
                                            : onSelectNoProjectNewSessionTarget
                                        }
                                        selectionLabel={
                                          sessionGroups || sessionGroup.title === "Shared"
                                            ? undefined
                                            : "Use No Project for new sessions"
                                        }
                                        conversations={sessionGroup.conversations}
                                        reorderGroup={
                                          reorderable && sessionGroup.title !== "Shared"
                                            ? `section:${section.id}:${sessionGroup.title}`
                                            : undefined
                                        }
                                        activeConversationId={displayedActiveId}
                                        marker={marker?.state ?? null}
                                        backgroundActivityCount={
                                          marker?.backgroundActivityCount ?? 0
                                        }
                                        emptyMessage={
                                          groupIndex === 0 && !sessionStatus
                                            ? SIDEBAR_FILTER_EMPTY[activeTab]
                                            : undefined
                                        }
                                        footer={
                                          groupIndex === renderedGroups.length - 1 ||
                                          groupIndex === paginationGroupIndex ? (
                                            <>
                                              {groupIndex === renderedGroups.length - 1 &&
                                                sessionStatus}
                                              {/* Pagination extends this list, so the
                                          sentinel lives inside its body (and
                                          scrolls with it when capped). */}
                                              {groupIndex === paginationGroupIndex &&
                                                hasMorePages && (
                                                  <InfiniteScrollSentinel
                                                    scopeKey={activeTab}
                                                    budgetRef={autoLoadBudget}
                                                    maxAutoLoads={displayPagination.maxAutoLoads}
                                                    hasMore={hasMorePages}
                                                    isFetching={isFetchingNextPage}
                                                    fetchMore={fetchNextPage}
                                                    scrollRoot={body.scrollRoot}
                                                  />
                                                )}
                                            </>
                                          ) : undefined
                                        }
                                        pinnedConversationIds={pinnedConversationIds}
                                        collapsed={
                                          sessionGroup.title === "Shared"
                                            ? effectiveCollapsedSections.includes("Shared")
                                            : sessionGroups
                                              ? effectiveCollapsedSections.includes(
                                                  sessionGroup.title,
                                                )
                                              : sectionCollapsed
                                        }
                                        onToggleCollapsed={
                                          sessionGroup.title === "Shared"
                                            ? () => effectiveToggleSectionCollapsed("Shared")
                                            : sessionGroups
                                              ? () =>
                                                  effectiveToggleSectionCollapsed(
                                                    sessionGroup.title,
                                                  )
                                              : toggleCollapsed
                                        }
                                        rowMeta={(conversation) => {
                                          const key = `${section.id}:${conversation.id}`;
                                          const isCanonical =
                                            canonicalInstanceKeys.get(conversation.id) === key;
                                          return {
                                            instanceKey: isCanonical ? conversation.id : key,
                                            canonical: isCanonical,
                                            moveCopy: true,
                                          };
                                        }}
                                        onRowClick={onRowClick}
                                        onTogglePinned={handleTogglePinned}
                                        selectionMode={sessionsSelecting}
                                        selectedIds={selectedIds}
                                        onToggleSelected={onToggleSelected}
                                        onProjectAssigned={expandProject}
                                        bodyRef={body.bodyRef}
                                        bodyMaxHeight={body.maxHeight}
                                        afterHeader={
                                          groupIndex === 0 &&
                                          sessionsSelecting &&
                                          !unifiedHeaderOnProjects ? (
                                            <BulkActionBar
                                              selectedIds={selectedIds}
                                              allConversations={sections.sessions}
                                              onDeselectAll={onDeselectAll}
                                              onExit={onExitSelectionMode}
                                              onProjectAssigned={expandProject}
                                            />
                                          ) : undefined
                                        }
                                        headerAction={
                                          // The filter stays reachable while bulk-selecting;
                                          // switching scope just exits selection. The read-all
                                          // and select entry points hide while selection owns
                                          // the header.
                                          groupIndex === 0 && !selectionMode ? (
                                            <div className="flex items-center gap-0.5">
                                              {sessionsHeaderActions}
                                              {unreadConversations.length > 0 && (
                                                <Tooltip>
                                                  <TooltipTrigger asChild>
                                                    <Button
                                                      type="button"
                                                      variant="ghost"
                                                      size="icon-xs"
                                                      aria-label="Mark all sessions as read"
                                                      data-testid="mark-all-sessions-read"
                                                      className="text-muted-foreground max-md:hidden"
                                                      onClick={(event) => {
                                                        event.stopPropagation();
                                                        markConversationsSeen(unreadConversations);
                                                      }}
                                                    >
                                                      <MailOpenIcon className="size-3.5" />
                                                    </Button>
                                                  </TooltipTrigger>
                                                  <TooltipContent side="bottom">
                                                    Mark all as read
                                                  </TooltipContent>
                                                </Tooltip>
                                              )}
                                              {!unifiedHeaderOnProjects && selectSessionsButton}
                                              {optionsAction}
                                            </div>
                                          ) : undefined
                                        }
                                        headerStatus={groupIndex === 0 ? importStatus : undefined}
                                        persistentHeaderAction={
                                          groupIndex === 0 && !unifiedHeaderOnProjects
                                            ? sessionsFilterMenu
                                            : undefined
                                        }
                                      />
                                    ))}
                                  </ChatsDropZone>
                                )}
                              </SidebarSection>
                            );
                          }
                          case "recent": {
                            const recentEmptyMessage = recentUnavailable
                              ? "Recent sessions need a newer server."
                              : recentQuery.isLoading
                                ? undefined
                                : "Your sessions will show here.";
                            return (
                              <SidebarSection
                                key={section.id}
                                section={section}
                                fallbackScrollRoot={scrollContainerRef}
                                {...sectionShellProps}
                              >
                                {(body, optionsAction, headerDrag) => (
                                  <ConversationSection
                                    collapsedFamilies={collapsedFamilies}
                                    onToggleFamily={toggleFamily}
                                    sessionShortcutSlots={sessionShortcutSlots}
                                    headerDrag={headerDrag}
                                    title={section.name}
                                    conversations={flatSessions}
                                    activeConversationId={displayedActiveId}
                                    pinnedConversationIds={pinnedConversationIds}
                                    marker={marker?.state ?? null}
                                    backgroundActivityCount={marker?.backgroundActivityCount ?? 0}
                                    collapsed={sectionCollapsed}
                                    onToggleCollapsed={toggleCollapsed}
                                    onRowClick={onRowClick}
                                    onTogglePinned={handleTogglePinned}
                                    selectionMode={false}
                                    selectedIds={selectedIds}
                                    onToggleSelected={onToggleSelected}
                                    onProjectAssigned={expandProject}
                                    headerAction={optionsAction}
                                    bodyRef={body.bodyRef}
                                    bodyMaxHeight={body.maxHeight}
                                    emptyMessage={recentEmptyMessage}
                                    rowMeta={(conversation) => {
                                      const key = `${section.id}:${conversation.id}`;
                                      const isCanonical =
                                        canonicalInstanceKeys.get(conversation.id) === key;
                                      return {
                                        instanceKey: isCanonical ? conversation.id : key,
                                        canonical: isCanonical,
                                        projectLabel: projectLabelFor(conversation),
                                        dragDisabled: true,
                                        suppressScrollOnClick: true,
                                      };
                                    }}
                                  />
                                )}
                              </SidebarSection>
                            );
                          }
                        }
                      },
                    )}
                    {!rendersSectionHeader && <NewSectionFallback />}
                  </SortableContext>
                )}
                {archivedProjectCount > 0 && (
                  <Link
                    to="/settings/archived?tab=projects"
                    className="mx-2 flex min-h-10 items-center gap-2 rounded-md px-3 text-sm text-muted-foreground hover:bg-accent hover:text-foreground"
                    data-testid="archived-projects-link"
                  >
                    <ArchiveIcon className="size-4" />
                    Archived projects ({archivedProjectCount})
                  </Link>
                )}
                {/* Browsers keep audio locked until a gesture; the hint clears
                    itself the moment the context unlocks. */}
                <SoundAlertsLockedHint />
              </div>
            </PinSavingContext.Provider>
          </RowEditHoldContext.Provider>
          {/* The dragged row's preview follows the pointer: a compact card showing
          the session's title. Portaled to <body>: the aside always carries a CSS
          translate (the mobile slide-in), which makes it the containing block for
          fixed descendants, so an inline overlay would resolve its viewport
          coordinates against the aside's box and drift off the cursor whenever
          the aside sits away from (0,0) — e.g. the floating peek card. */}
          {createPortal(
            <DragOverlay
              dropAnimation={null}
              modifiers={isMobile ? SIDEBAR_VERTICAL_DRAG_MODIFIERS : undefined}
              className="pointer-events-none"
              style={dragOrigin.current}
            >
              {activeDrag || draggedProject || draggedSection || draggedFavorite ? (
                <div
                  className="pointer-events-none max-w-[16rem] truncate rounded-md border bg-card-solid px-3 py-2 text-ui shadow-tooltip"
                  style={dragOrigin.current ? { maxWidth: "none" } : undefined}
                >
                  {draggedProject ??
                    draggedFavorite?.label ??
                    (draggedSection !== null
                      ? layout.sections.find((section) => section.id === draggedSection)?.name
                      : null) ??
                    activeDrag?.label}
                </div>
              ) : null}
            </DragOverlay>,
            getEmbedRoot() ?? document.body,
          )}
        </DndContext>
      </SidebarLayoutContext.Provider>
    </SidebarRowDataProvider>
  );
}

/** Wraps the flat "Chats" section as an ungroup drop target: a filed session
    released here is removed from its project (back to the flat list, where
    unfiled sessions live). `active` gates the droppable so it only intercepts
    drops while a filed session is being dragged — at rest it's an inert
    wrapper. Outline-only highlight on drag-over (no background fill), matching
    the project folders. */
function ChatsDropZone({
  active,
  detachNest,
  children,
}: {
  active: boolean;
  detachNest: boolean;
  children: ReactNode;
}) {
  const { setNodeRef, isOver } = useDroppable({
    id: "chats-ungroup",
    data: { type: detachNest ? "detach-nest" : "ungroup" },
    disabled: !active,
  });
  return (
    <div
      ref={setNodeRef}
      data-testid="sidebar-chats-drop-zone"
      className={cn(
        "-my-3 rounded-[var(--radius-otto-sm)] py-3 transition-colors duration-200 ease-[var(--ease-otto)]",
        active && isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {children}
    </div>
  );
}

/** Wraps the "Pinned" section as a pin drop target: a session released here is
    pinned, which (via the list's pin-precedence) floats it out of any project
    into this section. `active` gates the droppable so it only intercepts drops
    while dragging an unpinned session — at rest, or for an already-pinned
    session, it's an inert wrapper. Outline-only highlight on drag-over,
    matching the project folders and {@link ChatsDropZone}. */
function PinDropZone({ active, children }: { active: boolean; children: ReactNode }) {
  const { setNodeRef, isOver } = useDroppable({
    id: "pinned-pin",
    data: { type: "pin" },
    disabled: !active,
  });
  return (
    <div
      ref={setNodeRef}
      data-testid="sidebar-pin-drop-zone"
      // The padding reaches into the list gap so a drop just below the last pin
      // still pins it at the bottom; the negative margin keeps the layout unchanged.
      className={cn(
        "-mb-3 rounded-[var(--radius-otto-sm)] pb-3 transition-colors duration-200 ease-[var(--ease-otto)]",
        active && isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {children}
    </div>
  );
}

/** The footer overlay keeps removal targets clear of session rows. */
function UngroupDropZone({ nest }: { nest: boolean }) {
  const { setNodeRef, isOver } = useDroppable({
    id: nest ? "detach-nest" : "__ungroup__",
    data: { type: nest ? "detach-nest" : "ungroup" },
  });
  return (
    <div
      ref={setNodeRef}
      data-testid={nest ? "detach-nest-target" : "sidebar-ungroup-drop-zone"}
      className={cn(
        "flex min-w-0 flex-1 items-center gap-1.5 rounded-md border border-dashed border-border bg-popover px-2 py-1 text-muted-foreground text-sm shadow-sm transition-colors",
        isOver && cn(DROP_TARGET_HIGHLIGHT, "text-foreground"),
      )}
    >
      <FolderMinusIcon className="size-3.5 shrink-0" />
      {nest ? "Remove from nest" : "Remove from project"}
    </div>
  );
}

/**
 * Aggregate the sidebar marker for a project from its conversations, using the
 * same foreground precedence a row uses (awaiting > running > starting > error
 * > unseen), while summing background activity independently so both can be
 * rendered.
 */
interface ProjectMarkerState {
  state: SessionState | null;
  backgroundActivityCount: number;
}

function projectMarkerState(
  conversations: Conversation[],
  states: readonly (SessionState | null)[],
  startingConversationId: string | null,
  showGoalSessionMarkers: boolean,
): ProjectMarkerState {
  let awaiting = 0;
  let terminalReason: string | undefined;
  let running = false;
  let background = false;
  let backgroundActivityCount = 0;
  let starting = false;
  let error = false;
  let disconnected = false;
  let unseen = false;
  for (const [i, c] of conversations.entries()) {
    backgroundActivityCount += c.background_activity_count ?? 0;
    const unread =
      !(showGoalSessionMarkers && c.goal_state === "active") &&
      showsUnreadFor(
        c,
        isConversationUnseen(c.id, c.updated_at, getConversationForegroundStatus(c)),
      );
    const state = withUnreadState(states[i] ?? null, unread);
    if (state?.kind === "awaiting") {
      awaiting += state.count;
      terminalReason ??= state.terminalReason;
    } else if (state?.kind === "running" && !state.background) {
      running = true;
    } else if (c.id === startingConversationId) {
      starting = true;
    } else if (state?.kind === "running") {
      background = true;
    } else if (state?.kind === "error") {
      error = true;
    } else if (state?.kind === "disconnected") {
      disconnected = true;
    } else if (state?.kind === "unseen") {
      unseen = true;
    }
  }
  const state: SessionState | null =
    awaiting > 0
      ? { kind: "awaiting", count: awaiting }
      : terminalReason
        ? { kind: "awaiting", count: 0, terminalReason }
        : running
          ? { kind: "running" }
          : starting
            ? { kind: "starting" }
            : background
              ? { kind: "running", background: true }
              : error
                ? { kind: "error" }
                : disconnected
                  ? { kind: "disconnected" }
                  : unseen
                    ? { kind: "unseen" }
                    : null;
  return { state, backgroundActivityCount };
}

// The shared collapsible header used by every sidebar section and section
// group, so they all align and animate identically (icon · title · markers ·
// hover-chevron).
function SectionHeader({
  headerDrag,
  title,
  status,
  icon,
  marker,
  backgroundActivityCount = 0,
  muted,
  active = false,
  hasAction,
  hasPersistentAction,
  actionFocusVisible,
  collapsed,
  onToggleCollapsed,
  onSelect,
  selectionLabel,
  onActivate,
  onRename,
  contextMenu,
  contextMenuDisabled,
  hideToggleOnMobile,
}: {
  headerDrag?: ProjectHeaderDrag;
  title: string;
  status?: ReactNode;
  icon?: ReactNode;
  marker?: SessionState | null;
  /** Sum of background work hidden inside this collapsed section. */
  backgroundActivityCount?: number;
  /** Shows the muted bell in the trailing badge slot. */
  muted?: boolean;
  /** Whether this header represents the current page context. */
  active?: boolean;
  /** Whether the section also renders header controls overlaid at the right
      edge. Those overlays are always painted in the mobile layout, so the
      collapsed badges reserve the full control column there; only at rest on
      desktop do the badges return to the rows' badge column. */
  hasAction?: boolean;
  /** Whether an always-visible control sits at the header's right edge (the
      Sessions filter), which the collapsed badges must clear even at rest on
      desktop. */
  hasPersistentAction?: boolean;
  /** Match badge fades to an overlay revealed by focus-visible rather than
      focus-within. Section groups use this to ignore pointer-returned focus. */
  actionFocusVisible?: boolean;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** When present, the name chooses a new-session destination and the
      separately rendered chevron remains the only expand/collapse control. */
  onSelect?: () => void;
  selectionLabel?: string;
  /** When set, a header click outside its chevron runs this instead of toggling;
      the chevron and Left/Right arrows still collapse and expand. */
  onActivate?: () => void;
  /** When set, a double-click outside the chevron runs this (inline rename). */
  onRename?: () => void;
  /** Optional context-menu content for the header button. */
  contextMenu?: ReactNode;
  /** Suppresses the header context menu while another interaction owns it. */
  contextMenuDisabled?: boolean;
  /** Hides the independent expand/collapse toggle on mobile when the folder is known empty. */
  hideToggleOnMobile?: boolean;
}) {
  const showsMarker = collapsed && (marker != null || backgroundActivityCount > 0);
  // The muted bell shares the collapsed badge's trailing slot and layout.
  const hasTrailingBadge = showsMarker || muted;
  // Touch and narrow layouts reserve space for the visible controls. On hover
  // desktops the marker returns to the right edge until the controls appear.
  const clusterRestMargin = hasTrailingBadge ? (icon ? "-mr-1" : "mr-1") : "mr-2";
  const clusterHoverDesktopMargin = hasPersistentAction
    ? "md:mr-7"
    : hasTrailingBadge
      ? icon
        ? "md:-mr-1"
        : "md:mr-1"
      : "md:mr-2";
  const markerFade =
    "md:group-hover/section:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0";
  // The bell fades only when the header's own controls take its place —
  // hovering a child row reveals nothing and must not hide the bell.
  const muteBellFade =
    "md:group-hover/header:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0";
  const actionFocusFade = actionFocusVisible
    ? "md:group-has-[[data-header-controls]_:focus-visible]/header:opacity-0"
    : "md:group-has-[[data-header-controls]:focus-within]/header:opacity-0";
  const button = (
    <button
      ref={
        headerDrag
          ? (node) => {
              headerDrag.setNodeRef(node);
              headerDrag.setActivatorNodeRef(node);
            }
          : undefined
      }
      {...headerDrag?.attributes}
      aria-disabled={undefined}
      // Mouse + touch hold to drag section/project headers without stealing taps on controls/toggle.
      onMouseDown={(event) => headerDrag?.listeners?.onMouseDown?.(event)}
      onTouchStart={(event) => {
        if (
          headerDrag &&
          !headerDrag.attributes["aria-disabled"] &&
          event.currentTarget.contains(event.target as Node) &&
          !(event.target as Element).closest(
            icon ? "[data-header-controls], [data-section-toggle]" : "[data-header-controls]",
          )
        ) {
          headerDrag.listeners?.onTouchStart?.(event);
        }
      }}
      onKeyDown={(event) => {
        const arrowExpands =
          event.key === "ArrowRight" ? true : event.key === "ArrowLeft" ? false : null;
        if (onActivate && arrowExpands !== null) {
          event.preventDefault();
          if (collapsed === arrowExpands) onToggleCollapsed();
          return;
        }
        headerDrag?.listeners?.onKeyDown?.(event);
      }}
      data-project-order-name={headerDrag ? title : undefined}
      data-layout-overlay={onSelect || hasAction || hasPersistentAction ? "hit-area" : undefined}
      type="button"
      data-sidebar-href={onActivate ? projectHomePath(title) : undefined}
      aria-expanded={onSelect ? undefined : !collapsed}
      aria-current={(onActivate || !onSelect) && active ? "page" : undefined}
      aria-pressed={onSelect && !onActivate ? active : undefined}
      aria-label={onSelect ? (selectionLabel ?? `Use ${title} for new sessions`) : undefined}
      onClick={(event) => {
        // A pointer click would otherwise leave the header focus-within,
        // keeping the hover-revealed controls up at rest. Keyboard toggles
        // (detail 0) keep focus for the ring.
        if (event.detail > 0) event.currentTarget.blur();
        const onToggle = (event.target as Element).closest("[data-section-toggle]") !== null;
        if (onActivate && !onToggle) onActivate();
        else if (onSelect && !onToggle) onSelect();
        else onToggleCollapsed();
      }}
      onDoubleClick={
        onRename
          ? (event) => {
              if ((event.target as Element).closest("[data-section-toggle]")) return;
              event.preventDefault();
              onRename();
            }
          : undefined
      }
      className={cn(
        headerDrag &&
          !headerDrag.attributes["aria-disabled"] &&
          cn("cursor-pointer active:cursor-grab", headerDrag.isDragging && "cursor-grab"),
        headerDrag?.isDragging && "opacity-40 touch-none",
        (contextMenu || (headerDrag && !headerDrag.attributes["aria-disabled"])) &&
          "select-none [-webkit-touch-callout:none]",
        icon
          ? cn(
              SIDEBAR_ROW,
              "group flex w-full items-center border-0 text-left text-foreground transition-colors",
              SIDEBAR_HOVER_HIGHLIGHT,
              contextMenu && SIDEBAR_OPEN_MENU_HIGHLIGHT,
              active && SIDEBAR_ACTIVE_HIGHLIGHT,
              hasAction &&
                (!hasTrailingBadge
                  ? // No trailing badge: reserve room for the controls at rest.
                    "pr-8 md:pr-2 md:group-hover/header:pr-14 md:group-has-[[data-header-controls]:focus-within]/header:pr-14 md:group-has-[[data-state=open]]/header:pr-14"
                  : // The badge holds the right edge at rest; reserve for the
                    // controls only while they are revealed, so the bell's
                    // resting alignment (and the title's reach) is unchanged.
                    muted &&
                    "md:group-hover/header:pr-14 md:group-has-[[data-header-controls]:focus-within]/header:pr-14 md:group-has-[[data-state=open]]/header:pr-14"),
            )
          : "group flex h-7 w-full items-center gap-1 border-0 pr-0 pl-2 text-left text-sm font-normal text-muted-foreground transition-colors hover:text-foreground max-md:pl-4",
        onSelect && "pl-8 max-md:pl-8",
        onSelect && !icon && active && cn("rounded-md", SIDEBAR_ACTIVE_HIGHLIGHT),
        (hasAction || hasPersistentAction) && "mobile-touch-target",
        status && "w-auto min-w-0 max-w-1/2 shrink-0",
        "mobile-touch-target mobile-app:h-auto mobile-app:min-w-0 mobile-app:max-w-full mobile-app:pr-2",
      )}
    >
      {icon ? (
        // Headers with a leading icon (project folders) swap the folder for a
        // chevron on desktop hover/focus, so the caret takes the icon's place
        // rather than trailing the name. Mobile (no hover) keeps the folder
        // icon and shows the trailing chevron below.
        <span
          data-section-toggle={!onSelect || undefined}
          className="relative flex size-4 shrink-0 items-center justify-center"
        >
          <span
            className={cn(
              "flex",
              !onSelect &&
                "md:transition-opacity md:group-hover:opacity-0 md:group-focus-visible:opacity-0",
            )}
          >
            {icon}
          </span>
          {!onSelect && (
            <ChevronRightIcon
              className={cn(
                "absolute size-3.5 opacity-0 transition-[transform,opacity]",
                !collapsed && "rotate-90",
                "hidden md:flex md:group-hover:opacity-100 md:group-focus-visible:opacity-100",
              )}
            />
          )}
        </span>
      ) : null}
      {/* Project folder names sit heavier than their session rows. */}
      <span className={cn("min-w-0 truncate", icon && "font-medium")}>{title}</span>
      {/* Trailing chevron, rotating on expand. Headers without a leading icon
            reveal it on desktop hover/focus; icon headers show it only on mobile
            (no hover) since desktop swaps the folder for the chevron above. */}
      {!onSelect && (
        <ChevronRightIcon
          data-section-toggle
          className={cn(
            "size-3.5 shrink-0 transition-[transform,opacity]",
            !collapsed && "rotate-90",
            icon
              ? "md:hidden"
              : "md:opacity-0 md:group-hover:opacity-100 md:group-focus-visible:opacity-100",
          )}
        />
      )}
      {/* A hidden row inside this collapsed section carries a marker — surface
            the exact same badge a row would show, pinned to the right edge. A
            muted project shows its bell there instead; a live state wins. */}
      {hasTrailingBadge && (
        <span
          className={cn(
            "ml-auto flex shrink-0 items-center justify-center transition-opacity mobile-app:mr-0 mobile-app:opacity-100",
            // Mobile project rows have one menu; desktop also gets a shortcut.
            hasAction
              ? cn(icon ? "mr-7" : "mr-14", clusterHoverDesktopMargin)
              : hasPersistentAction
                ? "mr-7"
                : clusterRestMargin,
            // Dots/spinners and the mute bell use a w-6 box (centered 16px from the edge, like rows);
            // the "awaiting" pill keeps its natural width so its label isn't clipped.
            (!showsMarker || (isDotMarker(marker ?? null) && backgroundActivityCount === 0)) &&
              "w-6",
            // Fade out so the revealed kebab takes the marker's place,
            // mirroring a row's time/marker slot.
            hasAction && cn(showsMarker ? markerFade : muteBellFade, actionFocusFade),
          )}
        >
          {showsMarker ? (
            <>
              {marker && <SessionStateBadge state={marker} inSidebar />}
              {backgroundActivityCount > 0 && (
                <BackgroundActivityBadge count={backgroundActivityCount} />
              )}
            </>
          ) : (
            <BellOffIcon
              role="img"
              aria-label="Muted"
              data-testid="project-muted-icon"
              className="size-3.5 shrink-0 text-muted-foreground"
            />
          )}
        </span>
      )}
    </button>
  );

  return (
    <h2
      className={cn(
        "relative mobile-app:min-w-0",
        status && "flex min-w-0 flex-1 items-center gap-1",
      )}
    >
      {contextMenu && !contextMenuDisabled ? (
        <ContextMenu>
          <ContextMenuTrigger asChild>{button}</ContextMenuTrigger>
          {contextMenu}
        </ContextMenu>
      ) : (
        button
      )}
      {onSelect && (
        <button
          type="button"
          aria-label={title}
          aria-expanded={!collapsed}
          onClick={(event) => {
            event.stopPropagation();
            if (event.detail > 0) event.currentTarget.blur();
            onToggleCollapsed();
          }}
          className={cn(
            "-translate-y-1/2 absolute top-1/2 left-1 z-10 flex size-6 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            hideToggleOnMobile && "max-md:hidden",
          )}
        >
          <ChevronRightIcon
            className={cn("size-3.5 transition-transform", !collapsed && "rotate-90")}
          />
        </button>
      )}
      {status}
    </h2>
  );
}

// Scope filter on the Sessions heading. A radio group: the options are
// mutually exclusive slices of one list.

// Mobile has no room for a side flyout, so filter submenus replace the main
// menu body in place. `open` is the shown submenu's test id, or null for the main list.
interface FilterMenuPages {
  open: string | null;
  setOpen: (testId: string | null) => void;
}

const FILTER_MENU_OPTIONS_CLASS =
  "[&_[role=menuitemradio]]:text-ui [&_[role=menuitemcheckbox]]:text-ui";

// A filter-menu submenu whose trigger shows the current pick at its right edge.
function FilterMenuSub({
  label,
  value,
  testId,
  pages,
  children,
}: {
  label: string;
  value?: string;
  testId: string;
  pages?: FilterMenuPages;
  children: ReactNode;
}) {
  const triggerLabel = (
    <span className="flex-1 flex justify-between">
      {label}
      {value && <span className="ml-auto text-muted-foreground">{value}</span>}
    </span>
  );
  if (!pages) {
    return (
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className="mobile-touch-target" data-testid={testId}>
          {triggerLabel}
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent className={cn("min-w-40", FILTER_MENU_OPTIONS_CLASS)}>
          {children}
        </DropdownMenuSubContent>
      </DropdownMenuSub>
    );
  }
  if (pages.open === null) {
    return (
      <DropdownMenuItem
        className="mobile-touch-target"
        data-testid={testId}
        onSelect={(event) => {
          event.preventDefault();
          pages.setOpen(testId);
        }}
      >
        {triggerLabel}
        <ChevronRightIcon className="ml-auto" />
      </DropdownMenuItem>
    );
  }
  if (pages.open !== testId) return null;
  return (
    <div className={FILTER_MENU_OPTIONS_CLASS}>
      <DropdownMenuItem
        className="mobile-touch-target"
        data-testid="session-filter-menu-back"
        aria-label={`Back from ${label}`}
        onSelect={(event) => {
          event.preventDefault();
          pages.setOpen(null);
        }}
      >
        <ChevronLeftIcon className="size-3.5" />
        {label}
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      {children}
    </div>
  );
}

// Memoized: the list owner re-renders on every row update, which never changes the menu.
const SessionFilterMenu = memo(function SessionFilterMenu({
  value,
  onChange,
  multiUser,
  view,
  onViewChange,
}: {
  value: SidebarTab;
  onChange: (value: SidebarTab) => void;
  multiUser: boolean;
  /** Null while the sidebar_grouping_ui release flag is off: only Display is offered. */
  view: SidebarViewPreferences | null;
  onViewChange: (patch: Partial<SidebarViewPreferences>) => void;
}) {
  const triggerLabel = view === null ? "Filter sessions" : "Group, sort, and filter sessions";
  const [menuOpen, setMenuOpen] = useState(false);
  const [openPage, setOpenPage] = useState<string | null>(null);
  const isMobile = useIsMobileViewport();
  const pages = isMobile ? { open: openPage, setOpen: setOpenPage } : undefined;
  const tooltip = useMenuGuardedTooltip(menuOpen);
  const filters = sidebarFilters(multiUser);
  const displayOptions = (
    <DropdownMenuRadioGroup value={value} onValueChange={(next) => onChange(next as SidebarTab)}>
      {filters.map((filter) => (
        <DropdownMenuRadioItem
          className="mobile-touch-target"
          key={filter.value}
          value={filter.value}
          data-testid={`session-filter-${filter.value}`}
        >
          {filter.label}
        </DropdownMenuRadioItem>
      ))}
    </DropdownMenuRadioGroup>
  );
  return (
    <DropdownMenu
      onOpenChange={(open) => {
        setMenuOpen(open);
        if (!open) setOpenPage(null);
      }}
    >
      <Tooltip disableHoverableContent open={tooltip.open} onOpenChange={tooltip.onOpenChange}>
        <TooltipTrigger asChild>
          {/* Separate nodes keep the Radix tooltip and menu trigger states independent. */}
          <span className="inline-flex shrink-0" {...tooltip.triggerProps}>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={triggerLabel}
                data-testid="session-filter"
                className="text-muted-foreground mobile-touch-target"
                onClick={(event) => event.stopPropagation()}
              >
                <ListFilterIcon className="size-3.5" />
              </Button>
            </DropdownMenuTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="bottom" data-noninteractive-tooltip>
          {triggerLabel}
        </TooltipContent>
      </Tooltip>
      {view === null ? (
        // Remove with the sidebar_grouping_ui flag (review by 0.19.0).
        <DropdownMenuContent align="end" className="min-w-44 [&_[role=menuitemradio]]:text-ui">
          <DropdownMenuLabel className="text-muted-foreground text-sm">Display</DropdownMenuLabel>
          {displayOptions}
        </DropdownMenuContent>
      ) : (
        <DropdownMenuContent align="end" className="min-w-56">
          <FilterMenuSub
            label="Grouping"
            value={GROUPING_LABELS[view.grouping]}
            testId="session-grouping-menu"
            pages={pages}
          >
            <DropdownMenuRadioGroup
              value={view.grouping}
              onValueChange={(next) => onViewChange({ grouping: next as SidebarGrouping })}
            >
              {SIDEBAR_GROUPINGS.map((grouping) => (
                <DropdownMenuRadioItem
                  className="mobile-touch-target"
                  key={grouping}
                  value={grouping}
                  data-testid={`session-grouping-${grouping}`}
                >
                  {GROUPING_LABELS[grouping]}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </FilterMenuSub>
          <FilterMenuSub
            label="Display"
            value={filters.find((filter) => filter.value === value)?.label}
            testId="session-display-menu"
            pages={pages}
          >
            {displayOptions}
          </FilterMenuSub>
          <FilterMenuSub
            label="Ordering"
            value={ORDERING_LABELS[view.ordering]}
            testId="session-ordering-menu"
            pages={pages}
          >
            <DropdownMenuRadioGroup
              value={view.ordering}
              onValueChange={(next) => onViewChange({ ordering: next as SidebarOrdering })}
            >
              {Object.entries(ORDERING_LABELS).map(([ordering, label]) => (
                <DropdownMenuRadioItem
                  className="mobile-touch-target"
                  key={ordering}
                  value={ordering}
                  data-testid={`session-ordering-${ordering}`}
                >
                  {label}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </FilterMenuSub>
          {!pages?.open && <DropdownMenuSeparator />}
          <FilterMenuSub label="Show" testId="session-show-menu" pages={pages}>
            {SIDEBAR_SHOW_FIELDS.map((field) => (
              <DropdownMenuCheckboxItem
                className="mobile-touch-target"
                key={field}
                checked={view.show.includes(field)}
                data-testid={`session-show-${field}`}
                // Keep the menu open so several fields can be toggled in one go.
                onSelect={(event) => event.preventDefault()}
                onCheckedChange={(checked) =>
                  onViewChange({
                    show: SIDEBAR_SHOW_FIELDS.filter((f) =>
                      f === field ? checked : view.show.includes(f),
                    ),
                  })
                }
              >
                {SHOW_LABELS[field]}
              </DropdownMenuCheckboxItem>
            ))}
          </FilterMenuSub>
        </DropdownMenuContent>
      )}
    </DropdownMenu>
  );
});

function ProjectHeaderActions({
  hostId,
  hosts,
  hostsLoading,
  menuShown,
  sortChoices,
  onSortChange,
  expansion,
  onExpansion,
  selectProjectSessions,
  onProjectCreated,
  onEnterSelectionMode,
}: {
  hostId: string | null;
  hosts: Host[];
  hostsLoading: boolean;
  /** Whether the project list menu shows, from the shared model ⌘K reads. */
  menuShown: boolean;
  /** From the shared ordering model, as ⌘K offers them. */
  sortChoices: readonly ProjectSortChoice[];
  onSortChange: (order: ProjectSortOrder) => void;
  /** Expand all and collapse all, only where each would change something. */
  expansion: readonly ProjectExpansionCommand[];
  onExpansion: (id: ProjectExpansionId) => void;
  /** Whether the menu's Select sessions item shows, as `selectSessionsEntry` decides. */
  selectProjectSessions: boolean;
  onProjectCreated: (projectName: string) => void;
  onEnterSelectionMode: () => void;
}) {
  const sortReason = sortChoices.find((choice) => !choice.availability.available)?.availability;
  return (
    <div className="flex items-center gap-0.5">
      <NewProjectButton
        onCreated={onProjectCreated}
        hostId={hostId}
        hosts={hosts}
        hostsLoading={hostsLoading}
        inPalette
      />
      {menuShown && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              aria-label="Project list actions"
              data-testid="project-list-actions"
              className="text-muted-foreground mobile-touch-target"
              onClick={(event) => event.stopPropagation()}
            >
              <MoreHorizontalIcon className="size-3.5" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-40">
            <DropdownMenuLabel>Project list actions</DropdownMenuLabel>
            <DropdownMenuSeparator />
            <DropdownMenuSub>
              <DropdownMenuSubTrigger disabled={sortReason !== undefined}>
                Sort projects by
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent className="min-w-40">
                <DropdownMenuRadioGroup
                  value={sortChoices.find((choice) => choice.selected)?.value}
                  onValueChange={(value) => onSortChange(value as ProjectSortOrder)}
                >
                  {sortChoices.map((choice) => (
                    <DropdownMenuRadioItem key={choice.value} value={choice.value}>
                      {choice.menuLabel}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuSubContent>
            </DropdownMenuSub>
            {expansion.map((command) => {
              const Icon = command.id === "expand-all" ? Maximize2Icon : Minimize2Icon;
              return (
                <DropdownMenuItem
                  key={command.id}
                  data-testid={
                    command.id === "expand-all" ? "expand-all-projects" : "collapse-all-projects"
                  }
                  onSelect={() => onExpansion(command.id)}
                >
                  <Icon className="size-3.5" />
                  {command.menuLabel}
                </DropdownMenuItem>
              );
            })}
            {selectProjectSessions && (
              <DropdownMenuItem
                data-testid="projects-select-sessions"
                onSelect={() => onEnterSelectionMode()}
              >
                <ListChecksIcon className="size-3.5" />
                {SELECT_SESSIONS.menuLabel}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

// A collapsible group that nests other sections under a single header (e.g.
// "Projects" wrapping each project folder). Reuses SectionHeader so the group
// header is visually identical to a leaf section header.
function SectionGroup({
  headerDrag,
  title,
  collapsed,
  onToggleCollapsed,
  marker,
  backgroundActivityCount = 0,
  headerAction,
  persistentHeaderAction,
  afterHeader,
  children,
}: {
  headerDrag?: ProjectHeaderDrag;
  title: string;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** Aggregate marker of the rows hidden while the group is collapsed. */
  marker?: SessionState | null;
  /** Sum of background work hidden inside this collapsed group. */
  backgroundActivityCount?: number;
  /** Optional control overlaid at the group header's right edge (e.g. the
      "collapse all projects" toggle). Always shown in the mobile layout and
      hover/focus-revealed on desktop. */
  headerAction?: ReactNode;
  /** Optional control that remains visible at the header's right edge. */
  persistentHeaderAction?: ReactNode;
  /** Optional content rendered directly under the header, above the children
      (and shown even when collapsed) — e.g. the bulk-selection action bar. */
  afterHeader?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section>
      <div className="group/header relative mobile-app:grid mobile-app:grid-cols-[minmax(0,1fr)_auto] mobile-app:items-center mobile-app:gap-1">
        <SectionHeader
          headerDrag={headerDrag}
          title={title}
          marker={marker}
          backgroundActivityCount={backgroundActivityCount}
          hasAction={headerAction != null}
          hasPersistentAction={persistentHeaderAction != null}
          actionFocusVisible
          collapsed={collapsed}
          onToggleCollapsed={onToggleCollapsed}
        />
        {persistentHeaderAction ? (
          <div
            data-header-controls
            className="mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center gap-0.5"
          >
            {headerAction && (
              <div className="flex items-center gap-0.5 transition-opacity md:opacity-0 md:has-[:focus-visible]:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-hover/header:opacity-100">
                {headerAction}
              </div>
            )}
            {persistentHeaderAction}
          </div>
        ) : (
          headerAction && (
            // Always visible (and hit-testable) in the mobile layout, where the
            // "New project" control lives here (the only way to create a project).
            // On desktop it's hover/keyboard-focus-revealed.
            // Reveal on :focus-visible (keyboard) — NOT :focus-within — so
            // clicking the button with the mouse doesn't leave it stuck visible:
            // React reuses the same node when it swaps expand↔revert, so the
            // clicked button keeps focus afterward.
            <div
              data-header-controls
              className="mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center transition-opacity md:opacity-0 md:has-[:focus-visible]:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-hover/header:opacity-100"
            >
              {headerAction}
            </div>
          )
        )}
      </div>
      {afterHeader}
      {!collapsed && <div className="flex flex-col gap-px pt-1">{children}</div>}
    </section>
  );
}

function ConversationSection({
  headerDrag,
  title,
  icon,
  marker,
  backgroundActivityCount,
  muted,
  active,
  conversations,
  heldConversations,
  activeConversationId,
  pinnedConversationIds,
  collapsed,
  onToggleCollapsed,
  onSelect,
  selectionLabel,
  onActivate,
  onRenameHeader,
  headerEditor,
  collapsedFamilies,
  onToggleFamily,
  onRowClick,
  onTogglePinned,
  selectionMode,
  selectedIds,
  onToggleSelected,
  emptyMessage,
  indentRows,
  headerAction,
  headerStatus,
  headerContextMenu,
  persistentHeaderAction,
  afterHeader,
  footer,
  sessionShortcutSlots,
  onProjectAssigned,
  rowMeta,
  renderRows,
  hasRows,
  bodyRef,
  bodyMaxHeight,
  reorderGroup,
  listRef,
  compactEmptyOnMobile,
}: {
  headerDrag?: ProjectHeaderDrag;
  title?: string;
  /** Optional icon rendered before the title (e.g. project folder icon). */
  icon?: ReactNode;
  /** When collapsed, the aggregate marker of hidden rows (same badge as a row). */
  marker?: SessionState | null;
  /** Aggregate background work surfaced only while the section is collapsed. */
  backgroundActivityCount?: number;
  /** Whether the header's project is muted (bell pinned to the trailing slot). */
  muted?: boolean;
  /** Whether this section header represents the current page context. */
  active?: boolean;
  conversations: Conversation[];
  /** Rows still listed while collapsed (a project folder's open session). */
  heldConversations?: Conversation[];
  /** The active conversation's resolved top-level root id, or null — each row
      derives its own `isActive` by comparing against this. Resolved once by the
      list owner so a row never runs the (multi-step) active-root query itself. */
  activeConversationId: string | null;
  pinnedConversationIds: string[];
  /** Jump slot per numbered row (the first ten the sidebar lists). */
  sessionShortcutSlots?: ReadonlyMap<string, number>;
  /** Whether this section is currently collapsed. */
  collapsed: boolean;
  onToggleCollapsed: () => void;
  onSelect?: () => void;
  selectionLabel?: string;
  /** Header click outside its chevron (see SectionHeader). */
  onActivate?: () => void;
  /** Header double-click outside its chevron, ignored in selection mode. */
  onRenameHeader?: () => void;
  /** Shown in place of the header and its controls while the title is edited. */
  headerEditor?: ReactNode;
  collapsedFamilies: ReadonlySet<string>;
  onToggleFamily: (familyId: string) => void;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  /** Placeholder shown when expanded with no rows (e.g. an empty project). */
  emptyMessage?: ReactNode;
  /** Indent the rows one extra step (used to nest a project's chats). */
  indentRows?: boolean;
  /** Optional control overlaid at the header's right edge. */
  headerAction?: ReactNode;
  /** Progress displayed beside the title, including while collapsed. */
  headerStatus?: ReactNode;
  /** Optional context-menu content opened from the header button. */
  headerContextMenu?: ReactNode;
  /** Optional control that remains visible at the header's right edge. */
  persistentHeaderAction?: ReactNode;
  /** Optional content rendered directly under the header, above the rows (and
      shown even when collapsed) — e.g. the bulk-selection action bar. */
  afterHeader?: ReactNode;
  /** Optional content rendered after the rows inside the expanded body (e.g. a
      project folder's "Show more" / loading row). */
  footer?: ReactNode;
  /** Called with the project name when a row is filed into one, so the sidebar
      can expand that (possibly brand-new) project folder. */
  onProjectAssigned?: (projectName: string) => void;
  /** Per-row identity and canonical marker for sections that can duplicate a
      session (recent). Defaults to the row's own id as canonical. */
  rowMeta?: (conversation: Conversation) => ConversationRowMeta;
  /** Replaces the default row list (favorites interleaves folders and rows). */
  renderRows?: () => ReactNode;
  /** Whether the body has rows; defaults to `conversations.length > 0`. */
  hasRows?: boolean;
  /** Ref to the body container, so a capped section can scroll it and root the
      infinite-scroll observers on it. */
  bodyRef?: RefObject<HTMLDivElement | null>;
  /** Caps the body (max height in px) and makes it scroll. */
  bodyMaxHeight?: number | null;
  /** The list rows reorder within in the Custom order; unset takes no reorders. */
  reorderGroup?: string;
  /** The rows list, for a project folder's Show more slide. */
  listRef?: RefObject<HTMLUListElement | null>;
  /** Keeps expanded empty project folders to a single row on mobile. */
  compactEmptyOnMobile?: boolean;
}) {
  const { showGoalSessionMarkers } = useSessionNavigationPreferences();
  const pinnedSet = new Set(pinnedConversationIds);
  const { pinned, pinsIncludeShared } = useSidebarData();
  const pinsAuthoritative = pinned.data?.filterHonored === true;
  const viewerId = useViewerId();
  const location = useLocation();
  const rebasePath = useRebasePath();
  const activeDraftSourceId =
    location.pathname === rebasePath("/")
      ? new URLSearchParams(location.search).get("sibling")
      : null;
  // An untitled section is always open — there's no header to collapse it.
  const isCollapsed = title != null && collapsed;
  const rows = isCollapsed ? (heldConversations ?? []) : conversations;
  const families = sessionFamilyGroups(rows);
  const familyRepresentative = (row: Conversation) =>
    row.family ? families.get(row.family.id)?.[0] : undefined;
  const isNestedFamilyRow = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative !== undefined && representative.id !== row.id;
  };
  // Counts loaded rows only; an unsent nested-agent draft isn't a session yet.
  const familyNestedCount = (row: Conversation) => {
    const members = row.family ? families.get(row.family.id) : undefined;
    if (!members || members[0].id !== row.id) return undefined;
    return members.filter((member) => member !== row && !member.nested_draft_source_id).length;
  };
  const familyParentTitle = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative && representative.id !== row.id
      ? conversationDisplayLabel(representative)
      : undefined;
  };
  const familyParentId = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative && representative.id !== row.id ? representative.id : undefined;
  };
  const familyExpandedState = (row: Conversation) =>
    row.family &&
    familyRepresentative(row)?.id === row.id &&
    families.get(row.family.id)!.length > 1
      ? !collapsedFamilies.has(row.family.id)
      : undefined;
  const visibleFamilyRows = orderSessionFamilies(rows, collapsedFamilies);
  // Project rows already have an indent; other lists need room for family chevrons.
  const reserveFamilyGutter =
    !indentRows && visibleFamilyRows.some((row) => familyExpandedState(row) !== undefined);
  const reorderRows = visibleFamilyRows.filter((row) => !isNestedFamilyRow(row));

  const groupingEmptyState = isFeatureEnabled(useContext(ServerInfoContext), "sidebar_grouping_ui");
  const grids = useGridSessions();
  const gridMembers = new Set(grids?.activeGrid ? gridSessionIds(grids.activeGrid.layout) : []);
  // A provisional row has no server id yet, so it can't be a Move up/down target.
  const reorderNeighbour = (row: Conversation | undefined) =>
    reorderGroup && row && !row.provisional ? row.id : undefined;
  // Collapsed badges and the muted bell share the header's right edge with the
  // absolutely-positioned controls, so both need the same click-through gate.
  const protectsTrailingBadge = (isCollapsed && marker != null) || muted;
  return (
    <section className="group/section relative">
      {title && headerEditor}
      {title && !headerEditor && (
        // Header + its hover-revealed kebab share a `group/header` scope so the
        // kebab keys off hovering the header alone — NOT the whole section,
        // which would also reveal it when hovering a child row.
        <div
          className={cn(
            "group/header relative mobile-app:grid mobile-app:grid-cols-[minmax(0,1fr)_auto] mobile-app:items-center mobile-app:gap-1",
            headerStatus && "flex items-center gap-1",
          )}
        >
          <SectionHeader
            title={title}
            status={headerStatus}
            icon={icon}
            marker={marker}
            backgroundActivityCount={backgroundActivityCount}
            muted={muted}
            active={active}
            hasAction={headerAction != null}
            hasPersistentAction={persistentHeaderAction != null}
            collapsed={isCollapsed}
            onToggleCollapsed={onToggleCollapsed}
            onSelect={onSelect}
            selectionLabel={selectionLabel}
            onActivate={selectionMode ? undefined : onActivate}
            onRename={selectionMode ? undefined : onRenameHeader}
            headerDrag={headerDrag}
            contextMenu={headerContextMenu}
            contextMenuDisabled={selectionMode}
            hideToggleOnMobile={compactEmptyOnMobile}
          />
          {(headerAction || persistentHeaderAction) && (
            // The pointer-events gate lives on this OUTER positioned box: CSS
            // hit-testing on a pointer-events-none child falls through to its
            // nearest interactive ancestor, so gating only the inner wrapper
            // would leave this box swallowing clicks aimed at the badges
            // beneath it. The always-visible control re-enables hit-testing
            // for itself; the inner wrapper carries the opacity reveal only.
            // The focus reveal is scoped to focus WITHIN this control cluster
            // (not the whole header): keyboard focus on the header button must
            // not paint hit-testable controls over the still-visible badges —
            // the same scoping the badge fades use, keeping fade and reveal
            // symmetric.
            <div
              data-header-controls
              className={cn(
                headerStatus
                  ? "ml-auto flex shrink-0 items-center gap-0.5 pr-1"
                  : "mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center gap-0.5",
                protectsTrailingBadge &&
                  "md:pointer-events-none md:group-has-[[data-header-controls]:focus-within]/header:pointer-events-auto md:group-hover/header:pointer-events-auto md:group-has-[[data-state=open]]/header:pointer-events-auto md:group-has-[[data-testid=session-filter][aria-expanded=true]]/header:pointer-events-auto md:has-[[aria-expanded=true]]:pointer-events-auto",
              )}
            >
              {headerAction && (
                // Reveal keys off focus WITHIN the controls cluster (not the
                // whole header): clicking the toggle to expand/collapse focuses
                // the toggle inside SectionHeader — not this cluster — so it no
                // longer pins the actions visible, and keyboard-focusing the
                // control itself still reveals it.
                <div
                  className={cn(
                    "flex items-center rounded transition-opacity",
                    "md:opacity-0 md:group-has-[[data-header-controls]:focus-within]/header:opacity-100 md:group-hover/header:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-has-[[data-testid=session-filter][aria-expanded=true]]/header:opacity-100 md:has-[[aria-expanded=true]]:opacity-100",
                  )}
                >
                  {headerAction}
                </div>
              )}
              {persistentHeaderAction && (
                <div className="pointer-events-auto flex items-center">
                  {persistentHeaderAction}
                </div>
              )}
            </div>
          )}
        </div>
      )}
      {afterHeader}
      {(!isCollapsed || rows.length > 0) && (
        <div
          ref={bodyRef}
          data-testid="sidebar-section-body"
          className={cn(
            "pt-1",
            bodyMaxHeight != null &&
              "overflow-y-auto overflow-x-hidden touch-pan-y overscroll-x-none",
            compactEmptyOnMobile && (hasRows ?? rows.length > 0) === false && "max-md:hidden",
          )}
          style={bodyMaxHeight != null ? { maxHeight: bodyMaxHeight } : undefined}
        >
          {(hasRows ?? rows.length > 0) === false && emptyMessage ? (
            // Expanded but empty — a project with no loaded chats (indented, in a
            // dashed well) or a top-level list whose filter matched nothing.
            indentRows ? (
              <div className="pl-6">
                <div
                  className={cn(
                    SIDEBAR_ROW,
                    "relative flex w-full flex-col justify-center text-left text-muted-foreground",
                    groupingEmptyState && "items-center text-center",
                  )}
                >
                  {groupingEmptyState && (
                    <span
                      aria-hidden
                      className="pointer-events-none absolute inset-0 rounded-[var(--radius-otto-button)] border border-dashed border-border"
                    />
                  )}
                  <p>{emptyMessage}</p>
                </div>
              </div>
            ) : (
              <p className="px-2 py-1 text-ui text-muted-foreground">{emptyMessage}</p>
            )
          ) : renderRows !== undefined ? (
            renderRows()
          ) : (
            // Indent project chats a step under the project-folder name above.
            <ul
              ref={listRef}
              className={cn(
                "flex flex-col gap-px",
                indentRows && "pl-6",
                reserveFamilyGutter && "pl-4",
              )}
            >
              {visibleFamilyRows.map((conv) => {
                const meta = rowMeta?.(conv) ?? {
                  instanceKey: conv.id,
                  canonical: true,
                };
                return (
                  <ConversationRow
                    key={meta.canonical ? nestedSessionSidebarKey(conv.id) : meta.instanceKey}
                    conversation={conv}
                    familyIndented={isNestedFamilyRow(conv)}
                    familyNestedCount={familyNestedCount(conv)}
                    familyParentTitle={familyParentTitle(conv)}
                    familyParentId={familyParentId(conv)}
                    familyExpanded={familyExpandedState(conv)}
                    onToggleFamily={() => onToggleFamily(conv.family!.id)}
                    instanceKey={meta.instanceKey}
                    canonical={meta.canonical}
                    pinReorderCopy={meta.pinReorderCopy}
                    moveCopy={meta.moveCopy}
                    dragDisabled={meta.dragDisabled}
                    suppressScrollOnClick={meta.suppressScrollOnClick}
                    projectLabel={meta.projectLabel}
                    isActive={
                      conv.id === activeConversationId ||
                      (activeDraftSourceId !== null &&
                        conv.nested_draft_source_id === activeDraftSourceId) ||
                      conv.project_draft_name !== undefined
                    }
                    inActiveGrid={gridMembers.has(conv.id)}
                    gridSelected={conv.id === grids?.selectedSessionId}
                    gridsEnabled={grids?.enabled ?? false}
                    isPinned={
                      (pinsIncludeShared || isOwnedByViewer(conv, viewerId)) &&
                      isSessionPinned(conv, pinnedSet, pinsAuthoritative)
                    }
                    shortcutSlot={meta.canonical ? sessionShortcutSlots?.get(conv.id) : undefined}
                    onClick={onRowClick}
                    onTogglePinned={onTogglePinned}
                    selectionMode={selectionMode}
                    isSelected={selectedIds.has(conv.id)}
                    onToggleSelected={onToggleSelected}
                    onProjectAssigned={onProjectAssigned}
                    showGoalSessionMarkers={showGoalSessionMarkers}
                    reorderGroup={
                      meta.dragDisabled || meta.pinReorderCopy || isNestedFamilyRow(conv)
                        ? undefined
                        : reorderGroup
                    }
                    previousId={reorderNeighbour(reorderRows[reorderRows.indexOf(conv) - 1])}
                    nextId={reorderNeighbour(reorderRows[reorderRows.indexOf(conv) + 1])}
                    reorderIndex={reorderGroup ? reorderRows.indexOf(conv) : undefined}
                  />
                );
              })}
            </ul>
          )}
          {!isCollapsed && footer}
        </div>
      )}
    </section>
  );
}

// The minimal item-prop shape shared by the dropdown- and context-menu
// primitive families (both wrappers accept a superset). Typing the bundle
// against this — rather than `ComponentProps<typeof DropdownMenuItem>` — lets
// either family satisfy `MenuComponents` so `ConversationMenuItems` can author
// the menu body once and render it under either menu kind.
interface MenuItemProps {
  asChild?: boolean;
  children?: ReactNode;
  className?: string;
  disabled?: boolean;
  "aria-disabled"?: boolean;
  "aria-describedby"?: string;
  textValue?: string;
  variant?: "default" | "destructive";
  // Radix's menu `onSelect` receives a native Event in both families.
  onSelect?: (event: Event) => void;
  "data-testid"?: string;
}

export interface MenuComponents {
  Item: ComponentType<MenuItemProps>;
  Separator: ComponentType<{ className?: string }>;
  Sub: ComponentType<{ children?: ReactNode }>;
  SubTrigger: ComponentType<{
    children?: ReactNode;
    className?: string;
    "data-testid"?: string;
  }>;
  SubContent: ComponentType<{ children?: ReactNode; className?: string }>;
}

// Two stable bundles, one per Radix menu family. Annotated so a future prop
// divergence surfaces here rather than at the call site.
const dropdownBundle: MenuComponents = {
  Item: DropdownMenuItem,
  Separator: DropdownMenuSeparator,
  Sub: DropdownMenuSub,
  SubTrigger: DropdownMenuSubTrigger,
  SubContent: DropdownMenuSubContent,
};

const contextBundle: MenuComponents = {
  Item: ContextMenuItem,
  Separator: ContextMenuSeparator,
  Sub: ContextMenuSub,
  SubTrigger: ContextMenuSubTrigger,
  SubContent: ContextMenuSubContent,
};

// The row menu of a session that isn't open lists no Session chords.
const NO_DESKTOP_COMMANDS: ReadonlySet<DesktopCommand> = new Set();

/**
 * The conversation row's action menu body — authored once and rendered under
 * both the kebab {@link DropdownMenu} and the row's right-click {@link ContextMenu}
 * via the {@link MenuComponents} bundle, so the two menus stay identical.
 *
 * Radix requires a menu's Content and its Item/Sub* descendants to come from the
 * same primitive family (roving focus / keyboard nav), so the items can't simply
 * be shared as elements — they're rendered through the injected `components` set.
 */
export function ConversationMenuItems({
  components: C = dropdownBundle,
  kanbanCard = false,
  conversation,
  sessionShortcuts = NO_DESKTOP_COMMANDS,
  onNavigate,
  isPinned = false,
  isArchived,
  isOwner,
  sharingOff,
  isSingleUser,
  canStop,
  canResume,
  resumePending,
  onResume,
  canMarkUnread,
  currentProject,
  onTogglePinned,
  onAddToFavorites,
  onRemoveFromFavorites,
  onMarkUnread,
  onMarkRead,
  onProjectAssigned,
  moveToProject,
  setShareOpen,
  setForkOpen,
  canCreateAutomation,
  setAutomationOpen,
  setIsEditing,
  setStopOpen,
  setDeleteOpen,
  setLeaveOpen,
  setWorktreeDetailsOpen,
  setMenuOpen,
  runArchive,
  reorder,
}: {
  /** The menu family to render items from; the kebab's dropdown by default. */
  components?: MenuComponents;
  /** On a kanban card, only actions that change the board: no nested agent, grid, new window, pin, share or automation. */
  kanbanCard?: boolean;
  conversation: Conversation;
  /** Session menu commands whose chords to list (the open session's row only). */
  sessionShortcuts?: ReadonlySet<DesktopCommand>;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  isPinned?: boolean;
  isArchived: boolean;
  isOwner: boolean;
  // Server-wide sharing kill switch (OMNIGENT_SHARING_MODE=off): disables the
  // Share item for everyone, independent of the per-user ownership check.
  sharingOff: boolean;
  // Single-user mode: hide the Share item entirely (no other users to share
  // with), rather than disabling it like sharingOff does.
  isSingleUser: boolean;
  canStop: boolean;
  canResume?: boolean;
  resumePending?: boolean;
  onResume?: () => void;
  // Whether "Mark as unread" applies: any row not already showing the
  // unread dot (the active thread and running sessions included).
  canMarkUnread: boolean;
  currentProject: string | null;
  onTogglePinned?: (conversationId: string) => void;
  onAddToFavorites?: (conversationId: string) => void;
  onRemoveFromFavorites?: (conversationId: string) => void;
  onMarkUnread: () => void;
  onMarkRead: () => void;
  onProjectAssigned?: (projectName: string) => void;
  moveToProject: ReturnType<typeof useMoveToProject>;
  setShareOpen: (open: boolean) => void;
  setForkOpen: (open: boolean) => void;
  /** Whether "Create automation" applies to this session. */
  canCreateAutomation: boolean;
  setAutomationOpen: (open: boolean) => void;
  setIsEditing: (editing: boolean) => void;
  setStopOpen: (open: boolean) => void;
  setDeleteOpen: (open: boolean) => void;
  setLeaveOpen: (open: boolean) => void;
  setWorktreeDetailsOpen?: (open: boolean) => void;
  // Closes the controlled kebab after a project pick; a no-op for the
  // (uncontrolled) context menu, which Radix closes on select automatically.
  setMenuOpen: (open: boolean) => void;
  runArchive: () => void;
  /** The neighbours Move up/down swap with in the Custom order. */
  reorder?: { previousId?: string; nextId?: string };
}) {
  const info = useServerInfo();
  useMutedProjects();
  const isMuted = isSessionMuted(conversation);
  // Only the project's own menu can lift a mute that comes from the project, and
  // while it applies the session's own toggle would change nothing visible.
  const mutedByProject = isInMutedProject(conversation);
  const setMuted = useSetConversationMuted();
  const atPinCap = useContext(PinCapacityContext);
  const pinSaving = useContext(PinSavingContext);
  // Sound mutes are account-scoped and synced; the menu mounts lazily, so
  // reading them here doesn't subscribe every row to preference changes.
  const { account: soundAccount } = useSoundAlertPreferences();
  const soundsMuted = soundAccount.mutedSessionIds.includes(conversation.id);
  const nestMoves = useContext(NestMoveContext);
  const canMoveNest = !!nestMoves && !isArchived && !conversation.parent_session_id;
  const moveSession = useContext(SessionReorderContext);
  const grids = useGridSessions();
  const gridLayout = grids?.enabled
    ? (grids.activeGrid?.layout ?? grids.conversationId)
    : undefined;
  const gridOptions = gridLayout
    ? gridSessionIds(gridLayout).flatMap((targetId, index) =>
        SPLIT_EDGES.filter(
          (edge) => splitGrid(gridLayout, targetId, conversation.id, edge) !== null,
        ).map((edge) => ({
          targetId,
          edge,
          label: `${typeof gridLayout === "string" ? "Session" : `Pane ${index + 1}`} · split ${edge}`,
        })),
      )
    : [];
  const { forkDisabledReason } = useSessionActionRestrictions(conversation.id, conversation);
  const showQuickActions = useSessionRowQuickActions();
  // Mobile lacks the horizontal room for a side-opening submenu, so the
  // project picker replaces the menu body in place instead of flying out
  // to the side. `view` swaps between the main actions and that sub-view;
  // desktop always renders the native side-flyout submenu regardless.
  const isMobile = useIsMobileViewport();
  const openSessionWindow = useOpenSessionWindow();
  const { conversationId: routeSessionId } = useParams<{ conversationId: string }>();
  const showsOwnSessionWindow = isOwnSessionWindow(conversation.id, routeSessionId);
  const { trackClick } = useOmnigentAnalytics();
  const [view, setView] = useState<"main" | "move" | "projects" | "nests">("main");

  // The project pick / create / remove flow — shared verbatim by the desktop
  // side-flyout submenu and the mobile in-place sub-view so both behave
  // identically (same moveToProject.mutate, confirmation, and menu close).
  const handleProjectSelect = (project: string) => {
    setMenuOpen(false);
    // Moving to another project is harmless — apply it now, and expand that
    // (possibly new) project so the session is visible in it rather than
    // hidden in a collapsed folder.
    if (project !== "") {
      moveToProject.mutate({ id: conversation.id, project });
      onProjectAssigned?.(project);
      return;
    }
    // Removing just unfiles the session (project_id=""). No confirmation: a
    // first-class project persists when emptied, so removal deletes nothing —
    // the folder stays and can be deleted explicitly from its own kebab.
    moveToProject.mutate({ id: conversation.id, project: "" });
  };

  const picker = (target: "projects" | "nests") =>
    target === "projects" ? (
      <ProjectPickerMenu
        components={C}
        currentProject={currentProject}
        onSelect={handleProjectSelect}
      />
    ) : (
      <NestPickerMenu components={C} conversation={conversation} close={() => setMenuOpen(false)} />
    );
  const choices = (["projects", "nests"] as const)
    .filter((target) => (target === "projects" ? !isIndentedSibling(conversation) : canMoveNest))
    .map((target) =>
      isMobile ? (
        <C.Item
          key={target}
          className="mobile-touch-target"
          onSelect={(event) => {
            event.preventDefault();
            setView(target);
          }}
        >
          {target === "projects" ? (
            <FolderIcon aria-hidden className="size-3.5" />
          ) : (
            <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
          )}
          {target === "projects" ? "Projects" : "Nests"}
          <ChevronRightIcon className="ml-auto size-3.5" />
        </C.Item>
      ) : (
        <C.Sub key={target}>
          <C.SubTrigger>
            {target === "projects" ? (
              <FolderIcon aria-hidden className="size-3.5" />
            ) : (
              <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
            )}
            {target === "projects" ? "Projects" : "Nests"}
          </C.SubTrigger>
          <C.SubContent className="min-w-56">{picker(target)}</C.SubContent>
        </C.Sub>
      ),
    );
  if (isMobile && view !== "main")
    return (
      <>
        <C.Item
          data-testid="project-picker-back"
          className="mobile-touch-target"
          onSelect={(event) => {
            event.preventDefault();
            setView(view !== "move" && canMoveNest ? "move" : "main");
          }}
        >
          <ChevronLeftIcon className="size-3.5" />
          Back
        </C.Item>
        <C.Separator />
        {view === "move" ? choices : picker(view)}
      </>
    );

  return (
    <>
      {!kanbanCard && isOwner && !isArchived && info !== "loading" && info.sibling_sessions && (
        <>
          <C.Item asChild data-testid="add-sibling-session">
            <Link to={`/?sibling=${encodeURIComponent(conversation.id)}`} onClick={onNavigate}>
              <PlusIcon className="size-3.5" />
              Add nested agent
            </Link>
          </C.Item>
          <C.Separator />
        </>
      )}
      {!kanbanCard && !isArchived && gridOptions.length > 0 && (
        <C.Sub>
          <C.SubTrigger className="mobile-touch-target">Open in grid</C.SubTrigger>
          <C.SubContent>
            {gridOptions.map(({ targetId, edge, label }) => (
              <C.Item
                className="mobile-touch-target"
                key={`${targetId}:${edge}`}
                onSelect={() => grids?.split(targetId, conversation.id, edge)}
              >
                {label}
              </C.Item>
            ))}
          </C.SubContent>
        </C.Sub>
      )}
      {openSessionWindow && !kanbanCard && !showsOwnSessionWindow && (
        <C.Item
          className="mobile-touch-target"
          data-testid="open-session-window"
          onSelect={() => openSessionWindow(conversation.id)}
        >
          <AppWindowIcon className="size-3.5" />
          Open in new window
        </C.Item>
      )}
      {/* Desktop pins from the hover button unless Settings hides it; archived
          rows omit Pin (archive outranks pin). */}
      {onTogglePinned && !kanbanCard && !isArchived && !isIndentedSibling(conversation) && (
        <C.Item
          data-testid="pin-conversation"
          disabled={pinSaving || (!isPinned && atPinCap)}
          className={cn("mobile-touch-target", showQuickActions && "md:hidden")}
          onSelect={() => onTogglePinned(conversation.id)}
        >
          {isPinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
          {isPinned ? "Unpin" : "Pin"}
        </C.Item>
      )}
      {/* Desktop favorites affordance: pin (server) plus the layout ref in one
          action. Hidden below `md`, where the Pin/Unpin item above covers it. */}
      {!isArchived && (onAddToFavorites !== undefined || onRemoveFromFavorites !== undefined) && (
        <C.Item
          data-testid="favorite-conversation"
          disabled={pinSaving || (!isPinned && atPinCap)}
          className="max-md:hidden"
          onSelect={() => {
            setMenuOpen(false);
            if (isPinned) onRemoveFromFavorites?.(conversation.id);
            else onAddToFavorites?.(conversation.id);
          }}
        >
          {isPinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
          {isPinned ? "Remove from favorites" : "Add to favorites"}
        </C.Item>
      )}
      {/* Single-user mode has no other users to share with — omit the item
          entirely rather than showing it disabled. */}
      {!kanbanCard &&
        !isSingleUser &&
        (isOwner && !sharingOff ? (
          <C.Item
            className="mobile-touch-target"
            data-testid="share-conversation"
            onSelect={() => setShareOpen(true)}
          >
            <ShareIcon className="size-3.5" />
            Share
          </C.Item>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <C.Item className="mobile-touch-target" data-testid="share-conversation" disabled>
                  <ShareIcon className="size-3.5" />
                  Share
                </C.Item>
              </div>
            </TooltipTrigger>
            {/* Sharing-off is server-wide, so it outranks the per-user owner
                reason when both apply. */}
            <TooltipContent side="left">
              {sharingOff ? SHARING_OFF_REASON : "Only the session owner can share this session"}
            </TooltipContent>
          </Tooltip>
        ))}
      <SessionActionMenuItem
        className="mobile-touch-target"
        Item={C.Item}
        data-testid="fork-conversation"
        disabledReason={forkDisabledReason}
        onSelect={() => setForkOpen(true)}
      >
        <GitForkIcon className="size-3.5" />
        Fork
        {sessionShortcuts.has("fork-session") && (
          <CompactShortcutKeys keys={FORK_SESSION_KEYS} className="ml-auto pl-4" />
        )}
      </SessionActionMenuItem>
      {!kanbanCard && (
        <C.Item
          data-testid="copy-session-id"
          onSelect={() => {
            void copyText(conversation.id).then(
              () => showToast("Session ID copied"),
              () => showToast("Couldn't copy the session ID"),
            );
          }}
        >
          <CopyIcon className="size-3.5" />
          Copy session ID
        </C.Item>
      )}
      {setWorktreeDetailsOpen && (
        <C.Item data-testid="worktree-details" onSelect={() => setWorktreeDetailsOpen(true)}>
          <FolderGit2Icon className="size-3.5" />
          Worktree details
        </C.Item>
      )}
      {isOwner ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="rename-conversation"
          onSelect={() => {
            trackClick("sidebar.conversation.rename", "button");
            setIsEditing(true);
          }}
        >
          <PencilIcon className="size-3.5" />
          Rename
        </C.Item>
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <div>
              <C.Item className="mobile-touch-target" data-testid="rename-conversation" disabled>
                <PencilIcon className="size-3.5" />
                Rename
              </C.Item>
            </div>
          </TooltipTrigger>
          <TooltipContent side="left">
            Only the session owner can rename this session
          </TooltipContent>
        </Tooltip>
      )}
      {/* Older servers would share the mute label with every collaborator. */}
      {info !== "loading" && info.session_mute === true && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mute-conversation"
          disabled={mutedByProject}
          onSelect={() => setMuted.mutate({ id: conversation.id, muted: !isMuted })}
        >
          {isMuted || mutedByProject ? (
            <BellIcon className="size-3.5" />
          ) : (
            <BellOffIcon className="size-3.5" />
          )}
          {mutedByProject ? "Muted with project" : isMuted ? "Unmute" : "Mute"}
        </C.Item>
      )}
      {/* Muted sessions can clear unread state, but cannot be flagged unread here. */}
      {canFlagUnread(conversation) && canMarkUnread && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mark-unread-conversation"
          onSelect={() => {
            onMarkUnread();
            setMenuOpen(false);
          }}
        >
          <MailIcon className="size-3.5" />
          Mark as unread
        </C.Item>
      )}
      {!canMarkUnread && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mark-read-conversation"
          onSelect={() => {
            onMarkRead();
            setMenuOpen(false);
          }}
        >
          <MailOpenIcon className="size-3.5" />
          Mark as read
        </C.Item>
      )}
      {!kanbanCard && canCreateAutomation && (
        <C.Item
          className="mobile-touch-target"
          data-testid="create-automation-from-session"
          onSelect={() => setAutomationOpen(true)}
        >
          <ClockPlusIcon className="size-3.5" />
          Create automation
        </C.Item>
      )}
      {!kanbanCard && (
        <C.Item
          data-testid={soundsMuted ? "unmute-sounds-conversation" : "mute-sounds-conversation"}
          onSelect={() => {
            // Read at select time so back-to-back mutes don't overwrite each
            // other with the account snapshot this menu rendered with.
            const preferences = readSoundAlertPreferences();
            const mutedSessionIds = preferences.mutedSessionIds.includes(conversation.id)
              ? preferences.mutedSessionIds.filter((id) => id !== conversation.id)
              : [...preferences.mutedSessionIds, conversation.id];
            writeSoundAlertPreferences({ ...preferences, mutedSessionIds });
            setMenuOpen(false);
          }}
        >
          {soundsMuted ? <BellIcon className="size-3.5" /> : <BellOffIcon className="size-3.5" />}
          {soundsMuted ? "Unmute sounds" : "Mute sounds"}
        </C.Item>
      )}
      {/* The keyboard path for drag-to-reorder within the session's list. */}
      {reorder &&
        (["up", "down"] as const).map((direction) => {
          const targetId = direction === "up" ? reorder.previousId : reorder.nextId;
          return (
            <C.Item
              key={direction}
              data-testid={`move-session-${direction}`}
              disabled={targetId === undefined}
              onSelect={() => {
                if (targetId !== undefined) moveSession(conversation.id, targetId);
                setMenuOpen(false);
              }}
            >
              <ArrowUpDownIcon className="size-3.5" />
              Move {direction}
            </C.Item>
          );
        })}
      {/* Projects are a My-sessions-only tool, so filing is owner-only — a
          shared session shows no project affordance. */}
      {isOwner &&
        (!isIndentedSibling(conversation) || canMoveNest) &&
        (isMobile ? (
          // Mobile: no room for a side flyout, so this item swaps the menu
          // body to the project picker in place (see the `view === "projects"`
          // branch above). `preventDefault` keeps the menu open on select.
          <C.Item
            data-testid="move-to-project"
            className="mobile-touch-target whitespace-nowrap"
            onSelect={(e) => {
              e.preventDefault();
              setView(canMoveNest ? "move" : "projects");
            }}
          >
            <FolderInputIcon className="size-3.5" />
            {/* "Add to project" until the session is filed, then "Move
                session" to switch or remove it. */}
            {canMoveNest || currentProject ? "Move session" : "Add to project"}
          </C.Item>
        ) : (
          <C.Sub>
            <C.SubTrigger
              data-testid="move-to-project"
              className="mobile-touch-target whitespace-nowrap"
            >
              <FolderInputIcon className="size-3.5" />
              {canMoveNest || currentProject ? "Move session" : "Add to project"}
            </C.SubTrigger>
            <C.SubContent className="min-w-56">
              {/* A native submenu flyout — no separate popover layer, so no
                  open/dismiss race with the parent menu. */}
              {canMoveNest ? choices : picker("projects")}
            </C.SubContent>
          </C.Sub>
        ))}
      {/* Stop / Resume / Archive / Delete are grouped at the bottom, below a
          divider: lifecycle-ending actions separated from the everyday
          ones above. */}
      <C.Separator />
      {canResume && onResume && (
        <C.Item
          data-testid="resume-conversation"
          disabled={!isOwner || resumePending}
          onSelect={() => {
            setMenuOpen(false);
            onResume();
          }}
        >
          {resumePending ? (
            <Loader2Icon className="size-3.5 animate-spin" />
          ) : (
            <PlayIcon className="size-3.5" />
          )}
          <span title={!isOwner ? "Only the session owner can resume this session" : undefined}>
            {resumePending ? "Resuming…" : "Resume session"}
          </span>
        </C.Item>
      )}
      {/* Stop session — only on stoppable sessions whose runner isn't
        already known-offline (canStop). Owner-gated like Delete:
        non-owners see it disabled with an explanatory tooltip. */}
      {canStop &&
        (isOwner ? (
          <C.Item
            className="mobile-touch-target"
            data-testid="stop-conversation"
            variant="destructive"
            onSelect={() => setStopOpen(true)}
          >
            <CircleStopIcon className="size-3.5" />
            Stop session
          </C.Item>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <C.Item className="mobile-touch-target" data-testid="stop-conversation" disabled>
                  <CircleStopIcon className="size-3.5" />
                  Stop session
                </C.Item>
              </div>
            </TooltipTrigger>
            <TooltipContent side="left">
              Only the session owner can stop this session
            </TooltipContent>
          </Tooltip>
        ))}
      {isOwner ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="archive-conversation"
          onSelect={runArchive}
        >
          {isArchived ? (
            <ArchiveRestoreIcon className="size-3.5" />
          ) : (
            <ArchiveIcon className="size-3.5" />
          )}
          {isArchived ? "Unarchive" : "Archive"}
          {sessionShortcuts.has("archive-session") && (
            <CompactShortcutKeys keys={ARCHIVE_SESSION_KEYS} className="ml-auto pl-4" />
          )}
        </C.Item>
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <div>
              <C.Item className="mobile-touch-target" data-testid="archive-conversation" disabled>
                {isArchived ? (
                  <ArchiveRestoreIcon className="size-3.5" />
                ) : (
                  <ArchiveIcon className="size-3.5" />
                )}
                {isArchived ? "Unarchive" : "Archive"}
              </C.Item>
            </div>
          </TooltipTrigger>
          <TooltipContent side="left">
            Only the session owner can {isArchived ? "unarchive" : "archive"} this session
          </TooltipContent>
        </Tooltip>
      )}
      {/* One destructive slot, resolved by ownership — NOT two items. The owner
          deletes the session; a shared-with viewer leaves it (gives up their own
          grant). Non-owners used to get Delete rendered disabled here, an
          always-dead row; Leave is the action that row should have offered all
          along, so it reuses the slot, the trash icon, and the destructive
          styling rather than adding a button beneath it. Single-user mode has no
          sharing, so it keeps the plain owner Delete. */}
      {isOwner || isSingleUser ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="delete-conversation"
          variant="destructive"
          onSelect={() => setDeleteOpen(true)}
        >
          <Trash2Icon className="size-3.5" />
          Delete
        </C.Item>
      ) : (
        <C.Item
          className="mobile-touch-target"
          data-testid="leave-conversation"
          variant="destructive"
          onSelect={() => setLeaveOpen(true)}
        >
          <Trash2Icon className="size-3.5" />
          Leave session
        </C.Item>
      )}
    </>
  );
}

function SessionErrorHint() {
  return (
    <p className="mt-1 flex items-center gap-1.5 text-sm text-destructive">
      <CircleAlertIcon aria-hidden className="size-3.5 shrink-0" />
      <span>Latest message is an error</span>
    </p>
  );
}

// Who a row's people icon says the session is shared with: others (the viewer owns
// it) or the viewer (an automation run shared with them).
type SessionSharing = "with_others" | "with_you";

const SESSION_SHARING_LABEL: Record<SessionSharing, string> = {
  with_others: "Shared with others",
  with_you: "Shared with you",
};

// Explains the row's people icon, which can't hold a tooltip of its own: it
// sits over the row link and fades out on hover.
function SessionSharedHint({ sharing }: { sharing: SessionSharing }) {
  return (
    <p
      data-testid="session-shared-hint"
      className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
    >
      <UsersIcon aria-hidden className="size-3.5 shrink-0" />
      <span>{SESSION_SHARING_LABEL[sharing]}</span>
    </p>
  );
}

// A row's second line: the "Show" project, environment, repo and branch, each omitted when empty.
function SessionMetaLine({
  project,
  environment,
  repo,
  branch,
}: {
  project: { name: string; icon: string | null } | null;
  environment: ReactNode;
  repo: string | null;
  branch: string | null;
}) {
  const metaIcon = (Icon: LucideIcon) => <Icon aria-hidden className="size-3.5 shrink-0" />;
  const parts: { key: string; icon: ReactNode; value: ReactNode }[] = [];
  if (project !== null)
    parts.push({
      key: "project",
      icon: <ProjectRowIcon icon={project.icon} />,
      value: project.name,
    });
  if (environment != null)
    parts.push({ key: "environment", icon: metaIcon(LaptopIcon), value: environment });
  if (repo !== null) parts.push({ key: "repo", icon: metaIcon(FolderGit2Icon), value: repo });
  if (branch !== null) parts.push({ key: "branch", icon: metaIcon(GitBranchIcon), value: branch });
  if (parts.length === 0) return null;
  return (
    <span
      data-testid="session-row-meta"
      className="flex w-full min-w-0 items-center gap-1.5 text-sm text-muted-foreground"
    >
      {parts.map(({ key, icon, value }, i) => (
        <Fragment key={key}>
          {i > 0 && <span aria-hidden>·</span>}
          <span className="flex min-w-0 items-center gap-1">
            {icon}
            <span className="truncate">{value}</span>
          </span>
        </Fragment>
      ))}
    </span>
  );
}

// A label-left, value-right line in the session tooltip's details block. A
// `suffix` stays visible when a long value truncates.
function SessionTooltipDetail({
  label,
  icon: Icon,
  testId,
  suffix,
  children,
}: {
  label: string;
  icon: LucideIcon;
  testId: string;
  suffix?: string;
  children: ReactNode;
}) {
  return (
    <div data-testid={testId} className="flex items-center justify-between gap-3 text-sm">
      <span className="shrink-0 text-muted-foreground">{label}</span>
      <span className="flex min-w-0 items-center gap-1.5">
        <Icon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
        <span className="truncate">{children}</span>
        {suffix && <span className="shrink-0 text-muted-foreground">{suffix}</span>}
      </span>
    </div>
  );
}

// The session that started this one. The card mounts on open, so each opening
// rechecks access; a creator the viewer can't read is never named.
function SessionCreatorDetail({ sessionId }: { sessionId: string }) {
  const { settled, creator } = useSessionCreator(sessionId);
  return (
    <SessionTooltipDetail
      label="Created by"
      icon={BotIcon}
      testId="session-tooltip-creator"
      suffix={settled && creator?.archived ? " · archived" : undefined}
    >
      {settled && creator ? (
        creator.title || UNTITLED_CONVERSATION_LABEL
      ) : (
        <span className="text-muted-foreground">{settled ? "Another session" : "…"}</span>
      )}
    </SessionTooltipDetail>
  );
}

// The divider-topped group holding a session card's label/value rows.
function SessionTooltipDetailsBlock({ children }: { children: ReactNode }) {
  return <div className="mt-2.5 flex flex-col gap-1 border-t border-border pt-2.5">{children}</div>;
}

// The tooltip's detail rows. Repo, PR and a non-worktree branch come from the
// session's GitHub info, fetched only while the tooltip is open (Radix mounts
// its content on open) and shared with the GitHub panel's cache.
function SessionTooltipDetails({
  conversation,
  familyDetail,
  familyParentId,
}: {
  conversation: Conversation;
  familyDetail?: ReactNode;
  familyParentId?: string;
}) {
  const viewerId = useContext(ViewerIdContext);
  // Only a workspace-bound session has a checkout to read GitHub state from.
  const githubInfo = usePullRequestInfo(conversation.workspace ? conversation.id : undefined);
  const github = githubInfo.data;
  // A session another session started names that creator; the owner then reads as "Owner".
  const creatorId = conversation.labels?.[CREATED_BY_SESSION_LABEL_KEY] ?? null;
  // The creator row replaces a "Nested in" row that would name the same session.
  const shownFamilyDetail =
    creatorId !== null && familyParentId === creatorId ? null : familyDetail;
  // `owner` is null when permissions are off; there's no owner to name then.
  const owner = conversation.owner ?? null;
  const createdBy = owner !== null && isOwnedByViewer(conversation, viewerId) ? "You" : owner;
  // The server's stored first PR stands in while the host is offline.
  const stored = conversation.pull_request ?? null;
  const repo =
    github?.repo?.name_with_owner?.split("/").pop() ?? stored?.repository.split("/").pop() ?? null;
  // Prefer the resolved PR (carries state); fall back to the tracked association
  // (number only) so the row still shows when gh can't resolve state — e.g. gh
  // isn't authenticated on the host.
  const pr = github?.pr ?? null;
  const association =
    github?.prs?.find((p) => p.url === github.selected_pr_url) ?? github?.prs?.[0] ?? null;
  const prNumber = pr?.number ?? association?.number ?? stored?.number ?? null;
  const storedIsNewer =
    !!pr &&
    !!stored &&
    stored.url === pr.url &&
    hasNewerPullRequestLifecycle(stored, pr, githubInfo.dataUpdatedAt ?? 0);
  const fromStored = storedIsNewer || (!pr && !association && !!stored?.state);
  let statusSource: PullRequestStatusSummary | null = fromStored ? stored : pr;
  if (pr && !fromStored && (githubInfo.isError || githubInfo.isEnabled === false)) {
    statusSource = { state: pr.state, is_draft: pr.is_draft };
  }
  const prStatus = statusSource
    ? pullRequestStatusPresentation(getPullRequestStatus(statusSource))
    : null;
  // The stored state may be old while the host is offline; say how old.
  const asOf = fromStored ? stateAsOf(stored?.state_checked_at) : null;
  const branch = conversation.git_branch ?? github?.branch ?? null;
  if (
    !shownFamilyDetail &&
    creatorId === null &&
    createdBy === null &&
    repo === null &&
    prNumber === null &&
    branch === null
  ) {
    return null;
  }
  return (
    <SessionTooltipDetailsBlock>
      {shownFamilyDetail}
      {creatorId !== null && <SessionCreatorDetail sessionId={creatorId} />}
      {createdBy !== null && (
        <SessionTooltipDetail
          label={creatorId === null ? "Created by" : "Owner"}
          icon={UserRoundIcon}
          testId="session-tooltip-owner"
        >
          {createdBy}
        </SessionTooltipDetail>
      )}
      {repo !== null && (
        <SessionTooltipDetail label="Repo" icon={FolderGit2Icon} testId="session-tooltip-repo">
          {repo}
        </SessionTooltipDetail>
      )}
      {prNumber !== null && (
        <SessionTooltipDetail
          label="PR"
          icon={prStatus?.Icon ?? GitPullRequestIcon}
          testId="session-tooltip-pr"
        >
          #{prNumber}
          {prStatus ? ` · ${prStatus.label}` : ""}
          {asOf ? ` (as of ${asOf})` : ""}
        </SessionTooltipDetail>
      )}
      {branch !== null && (
        <SessionTooltipDetail label="Branch" icon={GitBranchIcon} testId="session-tooltip-branch">
          {branch}
        </SessionTooltipDetail>
      )}
    </SessionTooltipDetailsBlock>
  );
}

/** Tooltip detail row naming a session's place in its family: parent or nested. */
function SessionFamilyDetail({
  nestedCount,
  parentTitle,
}: {
  nestedCount?: number;
  parentTitle?: string;
}) {
  if (nestedCount) {
    return (
      <SessionTooltipDetail
        label="Nested sessions"
        icon={ListChevronsUpDownIcon}
        testId="session-tooltip-family"
      >
        {nestedCount}
      </SessionTooltipDetail>
    );
  }
  if (parentTitle === undefined) return null;
  return (
    <SessionTooltipDetail
      label="Nested in"
      icon={CornerDownRightIcon}
      testId="session-tooltip-family"
    >
      {parentTitle}
    </SessionTooltipDetail>
  );
}

// The tooltip before the sidebar_grouping_ui release flag; remove with the flag
// (review by 0.19.0).
function LegacySessionTooltipContent({
  conversation,
  hostsById,
  hostAlias,
  hasError,
  shared,
  familyDetail,
}: {
  conversation: Conversation;
  hostsById: ReadonlyMap<string, Host>;
  hostAlias: string;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
}) {
  const location = sessionLocationLabel(conversation, hostsById, hostAlias);
  const locationTitle = sessionLocationTitle(conversation, hostsById, location);
  return (
    <TooltipContent
      side="right"
      align="start"
      sideOffset={8}
      data-testid="session-tooltip-content"
      // Mirror PinnedProjectFlyoutContent's compact HoverCard look: title,
      // then muted, small-icon metadata lines.
      className="menu-surface w-64 max-w-[calc(100vw-2rem)] flex-col items-stretch rounded-lg p-2.5 text-popover-foreground whitespace-normal shadow-menu"
    >
      <p className="sidebar-compact-text line-clamp-3 font-medium">
        {conversation.title ?? conversation.id}
        <span className="font-normal text-muted-foreground">
          {" · "}
          {relativeTime(conversation.updated_at * 1000)}
        </span>
      </p>
      <p
        data-testid="session-tooltip-location"
        className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
      >
        <LaptopIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate">
          {location}
          {locationTitle && <span className="sr-only"> ({locationTitle})</span>}
        </span>
      </p>
      {conversation.workspace && (
        <p
          data-testid="session-tooltip-workspace"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <FolderIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{conversation.workspace}</span>
        </p>
      )}
      {conversation.worktree && conversation.worktree !== conversation.workspace && (
        <p
          data-testid="session-tooltip-worktree"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <FolderGit2Icon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{conversation.worktree}</span>
        </p>
      )}
      {conversation.git_branch && (
        <p
          data-testid="session-tooltip-branch"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <GitBranchIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{conversation.git_branch}</span>
        </p>
      )}
      {familyDetail && <SessionTooltipDetailsBlock>{familyDetail}</SessionTooltipDetailsBlock>}
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </TooltipContent>
  );
}

function splitWorkspacePath(workspace: string): { prefix: string; tail: string } {
  const match = /^(.*[\\/])([^\\/]+)$/.exec(workspace);
  return match ? { prefix: match[1]!, tail: match[2]! } : { prefix: "", tail: workspace };
}

function SessionWorkspaceDetail({ workspace }: { workspace: string }) {
  const { prefix, tail } = splitWorkspacePath(workspace);
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-testid="session-workspace-detail"
          aria-label={`Working directory: ${workspace}`}
          className="mx-2 mb-1 ml-8 flex min-w-0 max-w-[calc(100%-6rem)] items-center gap-1 rounded px-1 text-left text-xs text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onPointerDown={(event) => {
            event.preventDefault();
            event.stopPropagation();
          }}
          onClick={(event) => event.stopPropagation()}
          onDoubleClick={(event) => event.stopPropagation()}
        >
          <FolderIcon aria-hidden className="size-3 shrink-0" />
          <span
            data-testid="session-workspace-path"
            className="flex min-w-0 max-w-full items-baseline overflow-hidden"
          >
            {prefix && (
              <span data-testid="session-workspace-prefix" className="min-w-0 truncate">
                {prefix}
              </span>
            )}
            <span data-testid="session-workspace-tail" className="shrink-0">
              {tail}
            </span>
          </span>
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="bottom"
        align="start"
        collisionPadding={16}
        className="w-auto max-w-[calc(100vw-2rem)] p-2.5 text-sm"
      >
        <p className="font-medium">Working directory</p>
        <p className="mt-1 max-w-80 break-all font-mono text-xs text-muted-foreground">
          {workspace}
        </p>
      </PopoverContent>
    </Popover>
  );
}

function SessionTooltipContent({
  conversation,
  hostsById,
  hostAlias,
  hasError,
  shared,
  familyDetail,
  familyParentId,
}: {
  conversation: Conversation;
  hostsById: ReadonlyMap<string, Host>;
  hostAlias: string;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
  familyParentId?: string;
}) {
  const serverInfo = useContext(ServerInfoContext);
  const location = sessionLocationLabel(conversation, hostsById, hostAlias);
  const locationTitle = sessionLocationTitle(conversation, hostsById, location);
  if (!isFeatureEnabled(serverInfo, "sidebar_grouping_ui")) {
    return (
      <LegacySessionTooltipContent
        conversation={conversation}
        hostsById={hostsById}
        hostAlias={hostAlias}
        hasError={hasError}
        shared={shared}
        familyDetail={familyDetail}
      />
    );
  }
  return (
    <TooltipContent
      side="right"
      align="start"
      sideOffset={8}
      data-testid="session-tooltip-content"
      // Mirror PinnedProjectFlyoutContent's compact HoverCard look: title and a
      // muted "updated · harness · environment" line, then label/value rows.
      className="menu-surface w-72 max-w-[calc(100vw-2rem)] flex-col items-stretch rounded-lg p-2.5 text-popover-foreground whitespace-normal shadow-menu"
    >
      <p className="sidebar-compact-text line-clamp-3 font-medium">
        {conversation.title ?? conversation.id}
      </p>
      <p className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground">
        <span className="shrink-0">{relativeTime(conversation.updated_at * 1000)}</span>
        <span aria-hidden>·</span>
        <SessionHarnessIcon conversation={conversation} testId="session-tooltip-harness" />
        <span data-testid="session-tooltip-location" className="flex min-w-0 items-center gap-1.5">
          <LaptopIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">
            {location}
            {locationTitle && <span className="sr-only"> ({locationTitle})</span>}
          </span>
        </span>
      </p>
      <SessionTooltipDetails
        conversation={conversation}
        familyDetail={familyDetail}
        familyParentId={familyParentId}
      />
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </TooltipContent>
  );
}

// Max gap between the first click and the dblclick of one double-click.
// Browsers pair clicks within ~500ms; the margin absorbs event-loop delay.
const DOUBLE_CLICK_PAIR_WINDOW_MS = 750;

/** Whether a sidebar row should poll/render its worktree mark. Precedence: active work (running, starting, awaiting, background, pending elicitations) always suppresses the mark; idle kept-warm rows are also suppressed unless status === "failed". */
export function isSidebarWorktreeEligible(
  conversation: Pick<
    Conversation,
    | "status"
    | "foreground_status"
    | "background_work_running"
    | "background_activity_count"
    | "pending_elicitations_count"
    | "child_pending_elicitations_count"
    | "keep_warm"
  >,
  mark: Pick<RowMark, "state" | "background">,
): boolean {
  if (
    mark.state === "running" ||
    mark.state === "starting" ||
    mark.state === "awaiting" ||
    mark.background ||
    conversation.status === "running" ||
    conversation.foreground_status === "running" ||
    conversation.background_work_running === true ||
    (conversation.background_activity_count ?? 0) > 0 ||
    (conversation.pending_elicitations_count ?? 0) > 0 ||
    (conversation.child_pending_elicitations_count ?? 0) > 0
  ) {
    return false;
  }
  if (conversation.status !== "failed" && conversation.keep_warm?.state === "on") {
    return false;
  }
  return true;
}

const MAX_PENDING_STOP_WORKTREE_REFRESH = 512;
// Key pending post-run refreshes by QueryClient + queryKey rather than per-row
// refs so status-grouped or favorite/session remounts preserve them across
// group transitions and duplicate mounted rows consume each refresh once.
const PENDING_STOP_WORKTREE_REFRESH = new WeakMap<QueryClient, Set<string>>();

function pendingStopWorktreeRefreshFor(queryClient: QueryClient): Set<string> {
  let pending = PENDING_STOP_WORKTREE_REFRESH.get(queryClient);
  if (!pending) {
    pending = new Set();
    PENDING_STOP_WORKTREE_REFRESH.set(queryClient, pending);
  }
  return pending;
}

function SidebarWorktreeStatusMark({
  sessionId,
  eligible,
}: {
  sessionId: string;
  eligible: boolean;
}) {
  const enabled = useContext(SidebarWorktreeStatusEnabledContext);
  const queryClient = useQueryClient();

  useEffect(() => {
    const queryKey = worktreeStatusQueryKey(sessionId);
    if (!queryKey[3]) return;
    const key = JSON.stringify(queryKey);
    const pending = pendingStopWorktreeRefreshFor(queryClient);
    if (!eligible) {
      pending.delete(key);
      pending.add(key);
      while (pending.size > MAX_PENDING_STOP_WORKTREE_REFRESH) {
        const oldest = pending.values().next().value;
        if (oldest === undefined) break;
        pending.delete(oldest);
      }
      return;
    }
    if (!enabled || !pending.delete(key)) return;
    const state = queryClient.getQueryState(queryKey);
    if (state?.dataUpdatedAt && state.fetchStatus !== "fetching") {
      void queryClient.invalidateQueries({ queryKey, exact: true }, { cancelRefetch: false });
    }
  }, [eligible, enabled, queryClient, sessionId]);

  return (
    <WorktreeStatusMark
      sessionId={sessionId}
      enabled={enabled && eligible}
      pollMs={WORKTREE_LIST_POLL_MS}
      variant="sidebar"
    />
  );
}

function ConversationRowImpl({
  conversation,
  instanceKey,
  canonical,
  pinReorderCopy,
  moveCopy,
  dragDisabled,
  suppressScrollOnClick,
  favoriteItem,
  projectLabel,
  familyIndented = false,
  familyExpanded,
  familyNestedCount,
  familyParentTitle,
  familyParentId,
  onToggleFamily,
  isActive,
  inActiveGrid,
  gridSelected,
  gridsEnabled,
  isPinned,
  shortcutSlot,
  onClick,
  onTogglePinned,
  selectionMode,
  isSelected,
  onToggleSelected,
  onProjectAssigned,
  showGoalSessionMarkers,
  reorderGroup,
  previousId,
  nextId,
  reorderIndex,
}: {
  conversation: Conversation;
  /** Unique dnd id for this copy; defaults to the session id. */
  instanceKey?: string;
  /** Whether this copy carries the canonical marker and drag registration. */
  canonical?: boolean;
  /** Favorites copy: pin-reorder target + pin-reorder drag. */
  pinReorderCopy?: boolean;
  /** Sessions copy: still drags (to file / unfile) even when non-canonical. */
  moveCopy?: boolean;
  dragDisabled?: boolean;
  /** Top-area copy (recent): clicking opens the session without scrolling the sidebar. */
  suppressScrollOnClick?: boolean;
  /** Favorites row: its section and index, so it's a `fav-item` reorder target. */
  favoriteItem?: { sectionId: string; index: number };
  /** Trailing muted project name; recent copies only. */
  projectLabel?: string;
  familyIndented?: boolean;
  familyExpanded?: boolean;
  /** Loaded nested sessions under this family parent, for its tooltip. */
  familyNestedCount?: number;
  /** The family parent's title, for a nested session's tooltip. */
  familyParentTitle?: string;
  /** The family parent's id, so a card that names it as creator can skip "Nested in". */
  familyParentId?: string;
  onToggleFamily?: () => void;
  // Computed by the list owner against the resolved top-level root (so a
  // sub-agent view keeps its owning row highlighted). A prop, not a per-row
  // read, so only the two rows whose value flips re-render on a switch.
  isActive: boolean;
  inActiveGrid: boolean;
  gridSelected: boolean;
  gridsEnabled: boolean;
  isPinned: boolean;
  /** Jump slot of a pinned row that has a number hint; undefined elsewhere. */
  shortcutSlot?: number;
  onClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  isSelected: boolean;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onProjectAssigned?: (projectName: string) => void;
  showGoalSessionMarkers: boolean;
  /** The list this row reorders within (see ConversationSection), its neighbours and index there. */
  reorderGroup?: string;
  previousId?: string;
  nextId?: string;
  reorderIndex?: number;
}) {
  const atPinCap = useContext(PinCapacityContext);
  const pinSaving = useContext(PinSavingContext);
  const layoutContext = useSidebarLayoutContext();
  const resolvedInstanceKey = instanceKey ?? conversation.id;
  const isCanonical = canonical ?? true;
  // The copy's role decides the drag: a favorites-section copy only reorders
  // pins (or leaves favorites), regardless of which copy is canonical; a folder
  // / Sessions copy only files / unfiles and never changes the pin.
  const reorderOnly = pinReorderCopy === true;
  let pinTooltip = isPinned ? "Unpin" : "Pin";
  if (pinSaving) pinTooltip = "Saving pins…";
  else if (!isPinned && atPinCap) pinTooltip = "Unpin a session first";
  // The desktop Session menu's chords act on the open session, so only its row lists
  // them, and only while the session's header handles them (not for a child or shared view).
  const desktopCommands = useAvailableDesktopCommands();
  const sessionShortcuts = isActive ? desktopCommands : NO_DESKTOP_COMMANDS;
  const hostsById = useContext(HostsByIdContext);
  // The row follows only its own host's alias: editing another host repaints
  // nothing here. Served to the metadata label and both tooltips.
  const hostAlias = useHostAlias(conversation.host_id);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // A client-only `temp:` row (navigate-first create window): no server session
  // yet, so per-row mutations are disabled until it's rekeyed to the real id —
  // otherwise they'd POST to `/v1/sessions/temp:*`. The row still navigates.
  const isProvisionalRow = conversation.provisional === true;
  // Mobile has no real hover, so a tap that navigates would also trip the
  // project flyout's HoverCard and leave it lingering over the chat. Gate the
  // flyout off below the `md` breakpoint (see `projectFlyoutName`).
  const isMobile = useContext(IsMobileContext);
  const suppressedScrollIdRef = useContext(SuppressedScrollIdContext);
  // When this row becomes active (e.g. a new session navigated to via `/c/:id`),
  // center it if it is offscreen. A row already fully visible stays put, so
  // clicking it does not slide the list.
  const rowRef = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (!isActive || !isCanonical || isMobile) return;
    if (suppressedScrollIdRef.current === conversation.id) return;
    const row = rowRef.current;
    if (!row || isRowFullyVisible(row)) return;
    row.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [isActive, isCanonical, isMobile, conversation.id, suppressedScrollIdRef]);
  const rename = useRenameConversation();
  // Settings → Appearance can keep Pin and Archive in the menus only.
  const showQuickActions = useSessionRowQuickActions();
  const moveToProject = useMoveToProject();
  const resumeSession = useMutation({
    mutationFn: async () => {
      const result = await retrySession(conversation.id);
      if (!result.recovered) throw new Error("No recovery was performed; refresh and try again");
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session", conversation.id] });
      navigate(`/c/${conversation.id}?view=terminal`);
    },
    onError: (error) => showToast(`Couldn't resume the session: ${error.message}`),
  });
  const isArchived = conversation.archived === true;
  const [isEditing, setIsEditing] = useState(false);
  // Hold the list's sort order while this row's rename input is open — the
  // pointer usually drifts out of the sidebar during typing, and a reorder
  // then would shuffle rows around (or move + blur) the input. Cleanup covers
  // commit, cancel, and unmount alike. Layout effect (not passive): rename
  // can start with the pointer already outside the list (context menu is a
  // portal), and a passive effect would leave a post-paint frame where churn
  // could reorder — and blur — the just-mounted input before the hold lands.
  const reportRowEditing = useContext(RowEditHoldContext);
  const activateRow = useContext(RowActivationContext);
  useLayoutEffect(() => {
    if (!isEditing) return;
    reportRowEditing(conversation.id, true);
    return () => reportRowEditing(conversation.id, false);
  }, [isEditing, conversation.id, reportRowEditing]);
  const [worktreeDetailsOpen, setWorktreeDetailsOpen] = useState(false);
  // The kebab menu is controlled so the project submenu can close the whole
  // menu after a pick (a plain click inside the submenu wouldn't otherwise).
  const [menuOpen, setMenuOpen] = useState(false);
  const gitBranch = conversation.git_branch ?? null;
  // Every row action gates on ownership alone — the sidebar carries no
  // effective-permission level, so rename/share/move/drag are owner-only and
  // non-owners get a read-only row. (Finer-grained edit/manage affordances
  // live on the open-session view, which fetches the caller's real level.)
  const viewerId = useContext(ViewerIdContext);
  const resolvedViewerId = useContext(ResolvedViewerIdContext);
  const isOwner = isOwnedByViewer(conversation, viewerId);
  // Server-wide sharing kill switch (OMNIGENT_SHARING_MODE=off) reported by
  // /v1/info — disables the row's Share item even for managers. Fail open
  // (share enabled) while the capability probe is still loading. From context.
  const serverInfo = useContext(ServerInfoContext);
  const sharingOff = serverInfo !== "loading" && serverInfo.sharing_mode === "off";
  const canCreateAutomation = canCreateAutomationFromSession({
    info: serverInfo,
    automationsEnabled: serverInfo !== "loading" && serverInfo.automations_enabled !== false,
    conversation,
    isOwner,
  });
  // Single-user mode has no other users to share with, so the Share item is
  // hidden entirely (not just disabled) — mirrors the header Share button.
  const isSingleUser = isSingleUserMode(serverInfo);
  // Gates the kebab's "Stop session" item. `false` = runner known-offline
  // (already stopped — hide the destructive control); `undefined` = not yet
  // observed, don't block. A stopped host-bound session offers Resume in the
  // same menu, without sending another message.
  const runnerOnline = useSessionRunnerOnline(conversation.id);
  const canStop =
    isSessionStoppable({
      labels: conversation.labels,
      hostId: conversation.host_id,
      runnerId: conversation.runner_id,
    }) && runnerOnline !== false;
  const canResume = !isArchived && Boolean(conversation.host_id) && runnerOnline === false;

  // The session's current project NAME, or null when unfiled — drives the
  // kebab submenu label ("Add to project" vs "Move session") and the pinned
  // flyout. Dual-read: prefer the first-class membership (project_id → name via
  // the list-level map from context — no per-row query), falling back to the
  // legacy omni_project label.
  const projectNamesById = useContext(ProjectNamesContext);
  const firstClassProjectName =
    conversation.project_id != null ? projectNamesById.get(conversation.project_id) : undefined;
  const currentProject = firstClassProjectName ?? conversation.labels?.[PROJECT_LABEL_KEY] ?? null;
  const unfiledWorkspace = currentProject === null ? conversation.workspace : "";
  // Pinned sessions are lifted OUT of their project folder into the flat
  // "Pinned" section, so the row no longer shows which project it belongs to.
  // For those rows only, surface the project in a hover flyout. Non-pinned
  // rows already sit inside their project folder, so they don't need it.
  // Disabled on mobile: there's no hover, so a tap would open the HoverCard
  // and leave it overlaying the chat after navigation. Forcing null there
  // routes the row through the plain ContextMenu/link path and restores the
  // native `title` tooltip.
  const projectFlyoutName = !isMobile && isPinned ? currentProject : null;
  // First-class projects can carry a chosen emoji; label-only projects have
  // none, so the flyout falls back to the folder glyph for those.
  const projectIconsById = useContext(ProjectIconsContext);
  const projectFlyoutIcon =
    conversation.project_id != null
      ? (projectIconsById.get(conversation.project_id) ?? null)
      : null;

  // The title the user just committed. The rename's cache write reaches this
  // row as a prop from the list above, which re-renders a tick after the row's
  // own `setIsEditing(false)` — until then the row would repaint the old name.
  const [pendingTitle, setPendingTitle] = useState<string | null>(null);
  useEffect(() => {
    if (pendingTitle === null) return;
    // Cleared once the prop carries the committed name, or once the PATCH
    // settles — the hook overlays the server's title (or rolls back on
    // failure) before flipping status, so the prop is authoritative by then.
    if (conversation.title === pendingTitle || rename.isSuccess || rename.isError) {
      setPendingTitle(null);
    }
  }, [conversation.title, pendingTitle, rename.isSuccess, rename.isError]);

  const label = pendingTitle ?? conversationDisplayLabel(conversation);
  const {
    setShareOpen,
    setForkOpen,
    setAutomationOpen,
    setStopOpen,
    setDeleteOpen,
    setLeaveOpen,
    runArchive,
    runUnarchive,
    dialogs: actionDialogs,
  } = useSessionActions({
    conversation,
    label,
    viewerId: resolvedViewerId,
    serverInfo,
    // Leaving the open session leaves its view, as ⌘K's actions do.
    onLeave: isActive
      ? (cause) =>
          leaveSessionView(cause, { conversation, source: "sidebar_menu", navigate, queryClient })
      : undefined,
    componentIdPrefix: "sidebar.conversation",
  });
  // Subscribed so the just-recorded optimistic label flips the row
  // immediately instead of at the next conversations poll.
  const optimisticTitle = useOptimisticTitle(conversation.id);
  const isProvisionalLabel =
    pendingTitle === null && conversation.title == null && optimisticTitle !== undefined;
  const hasDraft = useHasSessionDraft(conversation.id);
  // The dot shows when the conversation is content-unseen AND either the
  // row isn't the one you're viewing OR you explicitly marked it unread.
  // `isConversationUnseen` still gates on status, so a *running* turn never
  // shows the dot — marking a working session unread is recorded but stays
  // invisible until the turn finishes (then the dot lights like any unseen
  // row). The explicit override only lifts the active-row suppression, so
  // flagging the thread you're currently viewing surfaces the dot at once.
  // A write for another conversation leaves this primitive snapshot unchanged,
  // so useSyncExternalStore skips the heavy row render. The status fed in is the
  // fork's foreground status rather than the raw one, so a session busy only in
  // the background still reads as idle here.
  const readState = useConversationReadState(
    conversation.id,
    conversation.updated_at,
    getConversationForegroundStatus(conversation),
  );
  useMutedProjects();
  const isLogicallyUnread = readState.unseen && (!isActive || readState.explicitlyUnread);
  // "Mark as unread" is offered on any row not already showing the dot.
  const isMuted = isConversationMuted(conversation);
  const canMarkUnread = !isLogicallyUnread;
  // Badge precedence: a pending approval ("Needs response") outranks the
  // unread dot — a session that's both unread and awaiting input should
  // surface the actionable approval tag. The row still renders bold (the
  // unread signal) via `hasUnseenMessages` below. Failures join approvals
  // ahead of the dot without clearing read state.
  const errorConversations = useMemo(() => [conversation], [conversation]);
  const [latestError] = useLatestSessionErrors(errorConversations);
  // The bound session's launch/relaunch window: a send is in flight (local
  // status "streaming") or the runner is auto-creating the PTY
  // (`terminalPending`), but the server hasn't confirmed `running` yet — a
  // cold boot, or a send waking a disconnected runner. Without this the row
  // shows nothing while the session is visibly "Starting up…" in the chat.
  // Only the bound (open) conversation has this store state; other rows read
  // false, and the server-derived states above win once they land.
  const isStartingUp = useChatStore(
    (s) => s.conversationId === conversation.id && (s.status === "streaming" || s.terminalPending),
  );
  const foregroundActive = useChatStore(
    (s) => s.conversationId === conversation.id && s.sessionStatus === "running",
  );
  const mark = rowMark(conversation, {
    unseen: showsUnreadFor(conversation, isLogicallyUnread),
    latestError,
    showGoalMarkers: showGoalSessionMarkers,
    starting: isStartingUp,
    foregroundActive,
  });
  const goalState = mark.goal === "none" ? null : mark.goal;
  // A session already framed by an active goal marker advertises the goal
  // instead of the dot, so it never double-signals.
  const hasUnseenMessages =
    showsUnreadFor(conversation, isLogicallyUnread) && goalState !== "active";
  const sessionState: SessionState | null =
    mark.state === "awaiting"
      ? { kind: "awaiting", count: mark.awaitingCount }
      : mark.state === "running"
        ? mark.backgroundWork
          ? { kind: "running", background: true }
          : { kind: "running" }
        : mark.state === "starting"
          ? { kind: "starting" }
          : mark.state === "error"
            ? { kind: "error" }
            : mark.state === "disconnected"
              ? { kind: "disconnected" }
              : mark.state === "unseen"
                ? { kind: "unseen" }
                : null;
  // Cold keep-warm: recolor the unseen dot / awaiting tag, and show a blue
  // dot of its own when the idle row has no other session state to display.
  const isCold = conversation.warm_state === "cold";
  const keepWarm = conversation.keep_warm ?? null;
  const hasColdIdleDot = mark.state === "cold";
  const backgroundActivityCount = Math.max(0, conversation.background_activity_count ?? 0);
  const hasBackgroundActivity = backgroundActivityCount > 0;
  const hasGoalMarker = goalState === "active" || goalState === "paused";
  // Drafts share the row's trailing indicator slot, but the active session's
  // composer already makes its draft visible. Live session state wins while
  // present; otherwise only an inactive row needs the draft marker.
  const showDraftIndicator = hasDraft && !isActive && !hasBackgroundActivity && !hasGoalMarker;
  const hasSessionIndicator =
    sessionState !== null ||
    hasColdIdleDot ||
    hasBackgroundActivity ||
    hasGoalMarker ||
    isMuted ||
    showDraftIndicator;
  const compactMarkerCount =
    (isMuted && sessionState === null && !hasColdIdleDot && !showDraftIndicator ? 1 : 0) +
    ((sessionState !== null && sessionState.kind !== "awaiting") || hasColdIdleDot ? 1 : 0) +
    (hasBackgroundActivity ? 1 : 0) +
    (hasGoalMarker ? 1 : 0);
  // The server reports `shared_with_others` only to the owner; absent means not shared.
  // A shared automation run sits among the viewer's own, so it says it's shared too.
  const sharing: SessionSharing | null =
    isOwner && conversation.shared_with_others === true
      ? "with_others"
      : isSharedAutomationRun(conversation, viewerId)
        ? "with_you"
        : null;
  const showSharedIndicator = sharing !== null;
  // The "Show → Updated" timestamp takes the indicator slot only when it's free.
  const show = useContext(SidebarShowContext);
  const showUpdated = show.includes("updated") && !hasSessionIndicator;
  const trailingLayout =
    TRAILING_SLOT_LAYOUT[trailingSlotKind(sessionState, hasSessionIndicator, showUpdated)];
  const showHarness = show.includes("harness");
  // A row in its own project's folder already sits under that name; pins, other
  // groupings and runs placed in the automation folder don't.
  const enclosingFolder = useContext(EnclosingProjectFolderContext);
  const inOwnProjectFolder =
    enclosingFolder !== null && sessionBelongsToProject(conversation, enclosingFolder, viewerId);
  const metaProject =
    show.includes("project") && !inOwnProjectFolder && currentProject !== null
      ? { name: currentProject, icon: projectFlyoutIcon }
      : null;
  // The sidebar opts in to the board's host short names; the label's title
  // keeps the full host name one hover away.
  const environment = useSessionEnvironment(conversation, hostsById, hostAlias, true);
  const metaEnvironment = show.includes("environment") ? environment.label : null;
  const metaRepo = show.includes("repo") ? sessionRepoName(conversation) : null;
  const metaBranch = useSessionBranch(conversation, show.includes("branch"));
  // Overlays (checkbox, badges, controls; each also `-translate-y-1/2`) center on
  // the row, or on the title line — padding + half its 20px box — above a meta line.
  const overlayTop =
    metaProject !== null || metaEnvironment !== null || metaRepo !== null || metaBranch !== null
      ? "top-4 md:top-3.5"
      : "top-1/2";

  // Owners' live rows reorder; any row in the same list is a target.
  const canReorder =
    reorderGroup !== undefined && isOwner && !isArchived && !dragDisabled && !reorderOnly;
  const nestMoves = useContext(NestMoveContext);
  const canMoveNest =
    !!nestMoves &&
    isOwner &&
    !isArchived &&
    !conversation.parent_session_id &&
    !reorderOnly &&
    !dragDisabled;
  const { setNodeRef: setNestNodeRef, isOver: isNestTarget } = useDroppable({
    id: `nest:${resolvedInstanceKey}`,
    data: { type: "session-nest", destination: conversation },
    disabled: !canMoveNest || !canonical || !conversation.family,
  });
  // Drag-and-drop: a row is grabbable when the viewer owns it (re-filing is
  // owner-only, like the Move-to-project kebab item), outside selection /
  // archive / rename modes. Dragging it onto a project folder files it there;
  // onto "Chats" unfiles it; onto "Pinned" pins it. The list-level <DndContext>
  // routes the drop; the row only advertises itself and its source project +
  // pinned state via the draggable `data`.
  const {
    listeners: dragListeners,
    setNodeRef: setDragNodeRef,
    isDragging,
  } = useDraggable({
    id: resolvedInstanceKey,
    data: {
      type: "session",
      id: conversation.id,
      label,
      project: currentProject,
      isPinned,
      reorderOnly,
      canManage: isOwner && !familyIndented && !isIndentedSibling(conversation),
      canMoveProject: !isIndentedSibling(conversation),
      canMoveNest: canMoveNest && nestMoves.canJoin,
      canDetachNest: canMoveNest && !!conversation.family,
      familyId: conversation.family?.id,
      reorderGroup: canReorder ? reorderGroup : undefined,
      reorderIndex,
    },
    disabled:
      ((familyIndented || isIndentedSibling(conversation)) && !gridsEnabled && !canMoveNest) ||
      nestMoves?.saving ||
      (!isOwner && !gridsEnabled) ||
      selectionMode ||
      isArchived ||
      isEditing ||
      isProvisionalRow ||
      dragDisabled ||
      (!isCanonical && !pinReorderCopy && !moveCopy),
  });
  const {
    setNodeRef: setSessionOrderNodeRef,
    isOver: isReorderTarget,
    active: reorderDrag,
  } = useDroppable({
    id: `session-order:${resolvedInstanceKey}`,
    data: { type: "session-order", id: conversation.id, group: reorderGroup },
    disabled:
      reorderGroup === undefined || isEditing || isProvisionalRow || dragDisabled || reorderOnly,
  });
  // Like pins, a row dragged down lands below this one; one dragged up, above it.
  let reorderInsertion: "before" | "after" | undefined;
  if (isReorderTarget && reorderIndex !== undefined) {
    const from = reorderDrag?.data.current?.reorderIndex as number;
    reorderInsertion = from < reorderIndex ? "after" : "before";
  }
  // In the Pinned section each row is also a reorder target for other pins. A
  // favorites row instead exposes a `fav-item` target so a mixed (project +
  // session) reorder can land on it.
  const pinOrder = useContext(PinOrderContext);
  const { setNodeRef: setPinOrderNodeRef } = useDroppable(
    favoriteItem !== undefined
      ? {
          id: favItemId(favoriteItem.sectionId, "session", conversation.id),
          data: {
            type: "fav-item",
            sectionId: favoriteItem.sectionId,
            refType: "session",
            refId: conversation.id,
            index: favoriteItem.index,
          },
          // Favorites reorder writes pins, so it follows the same gate as the
          // pin-order target (off while a write is saving, or pins unsupported).
          disabled: pinOrder === null || !isPinOrderUnit(conversation),
        }
      : {
          id: `pin-order:${resolvedInstanceKey}`,
          data: { type: "pin-order", id: conversation.id },
          disabled:
            !pinOrder || !isPinned || !pinReorderCopy || !pinOrder.ids.includes(conversation.id),
        },
  );
  // Existing pins follow drag direction; a new pin follows the pointer side.
  let pinInsertion: "before" | "after" | undefined;
  if (pinOrder?.draggingId && pinOrder.overId === conversation.id) {
    const from = pinOrder.ids.indexOf(pinOrder.draggingId);
    const after = from < 0 ? pinOrder.below : from < pinOrder.ids.indexOf(conversation.id);
    pinInsertion = after ? "after" : "before";
  }
  const insertion = (pinOrder?.draggingId !== conversation.id && pinInsertion) || reorderInsertion;
  // Merge the drag/drop node refs with the row ref used for scroll-into-view.
  const setRowRef = useCallback(
    (node: HTMLLIElement | null) => {
      rowRef.current = node;
      setDragNodeRef(node);
      setPinOrderNodeRef(node);
      setSessionOrderNodeRef(node);
      setNestNodeRef(node);
    },
    [setDragNodeRef, setPinOrderNodeRef, setSessionOrderNodeRef, setNestNodeRef],
  );
  // Timestamps of the last two clicks this row received, for the dblclick
  // rename guard: the list can reorder between the two clicks of a
  // double-click (an updated_at bump slides another row under the cursor),
  // and only a row that saw both clicks may enter rename.
  const recentClickTimesRef = useRef<number[]>([]);
  // The rename shortcut edits this row, like its Rename menu item, while the
  // row is on screen; otherwise the header title takes the edit.
  const canRenameInline = isOwner && !isProvisionalRow && !selectionMode;
  useEffect(() => {
    if (!canRenameInline) return;
    return registerSidebarRename(conversation.id, () => {
      const row = rowRef.current;
      if (!row?.isConnected || isInClosedSidebar(row)) return false;
      if (!isEditing) setIsEditing(true);
      return true;
    });
  }, [canRenameInline, conversation.id, isEditing]);

  if (isEditing) {
    return (
      <li ref={rowRef}>
        <SidebarEditRow
          // Prefer the just-committed name so a rename reopened before the
          // prop catches up starts from what the row shows.
          initialTitle={pendingTitle ?? conversation.title ?? ""}
          maxLength={USER_SESSION_TITLE_MAX_CHARS}
          onCommit={(title) => {
            // Bail on no-op edits so we don't fire an unnecessary PATCH.
            const trimmed = title.trim();
            if (trimmed && trimmed !== (pendingTitle ?? conversation.title ?? "")) {
              // Set with the same event as `setIsEditing` so both land in one
              // render: the row swaps the input for the new name directly.
              setPendingTitle(trimmed);
              rename.mutate({ id: conversation.id, title: trimmed });
            }
            setIsEditing(false);
          }}
          onCancel={() => setIsEditing(false)}
        />
      </li>
    );
  }

  // Shared by the kebab dropdown and the right-click context menu so the two
  // menus render identical items. `setMenuOpen` is supplied per-call (the
  // controlled kebab passes the real setter; the uncontrolled context menu a
  // no-op — Radix closes it on select).
  const menuItemProps = {
    conversation,
    sessionShortcuts,
    onNavigate: onClick,
    isPinned,
    isArchived,
    isOwner,
    sharingOff,
    isSingleUser,
    canStop,
    canResume,
    resumePending: resumeSession.isPending,
    onResume: () => resumeSession.mutate(),
    canMarkUnread,
    currentProject,
    onTogglePinned,
    onAddToFavorites: layoutContext?.addFavorite,
    onRemoveFromFavorites: layoutContext?.removeFavorite,
    onMarkUnread: () => markConversationUnread(conversation.id, conversation.updated_at),
    onMarkRead: () => markConversationRead(conversation.id, conversation.updated_at),
    onProjectAssigned,
    moveToProject,
    setShareOpen,
    setForkOpen,
    canCreateAutomation,
    setAutomationOpen,
    setIsEditing,
    setStopOpen,
    setDeleteOpen,
    setLeaveOpen,
    setWorktreeDetailsOpen,
    runArchive,
    reorder: canReorder && !isProvisionalRow ? { previousId, nextId } : undefined,
  };

  const familyDetail =
    familyNestedCount || familyParentTitle !== undefined ? (
      <SessionFamilyDetail nestedCount={familyNestedCount} parentTitle={familyParentTitle} />
    ) : null;

  const rowText = (
    <>
      {/* Row 1: the session name. Working, needs-approval, unseen, and draft
          markers render in the shared trailing indicator slot below. */}
      <div className="flex w-full items-center gap-1.5">
        <AgentBadge
          agentId={
            conversation.labels[AGENT_TEMPLATE_LABEL] ??
            conversation.agent_template_id ??
            conversation.agent_id ??
            null
          }
        />
        <SidebarWorktreeStatusMark
          sessionId={conversation.id}
          eligible={isSidebarWorktreeEligible(conversation, mark)}
        />
        <span
          className={cn(
            "relative min-w-0 truncate",
            // The optimistic first-prompt label is a placeholder until the
            // server's title lands — dim it so it doesn't read as final.
            isProvisionalLabel && "italic text-muted-foreground",
            (conversation.nested_draft_source_id ||
              conversation.project_draft_name !== undefined) &&
              "italic",
            isMuted && "text-muted-foreground",
          )}
        >
          {label}
          {hasUnseenMessages && <span className="sr-only"> (unread)</span>}
        </span>
        {!conversation.archived && conversation.labels?.["omnigent.succeeds"] && (
          <HistoryIndicators id={conversation.id} />
        )}
        {projectLabel && (
          <span
            data-testid="conversation-project-label"
            className="max-w-[76px] shrink-0 truncate text-muted-foreground text-xs"
          >
            {projectLabel}
          </span>
        )}
      </div>
      {/* Row 2: the "Show" metadata, each part omitted when it has no value. */}
      <SessionMetaLine
        project={metaProject}
        environment={metaEnvironment}
        repo={metaRepo}
        branch={metaBranch}
      />
    </>
  );

  let rowHref = `/c/${conversation.id}`;
  if (selectionMode) rowHref = "#";
  else if (conversation.nested_draft_source_id) {
    rowHref = `/?sibling=${encodeURIComponent(conversation.nested_draft_source_id)}`;
  } else if (conversation.project_draft_name !== undefined) {
    rowHref = `/?project=${encodeURIComponent(conversation.project_draft_name)}`;
  }

  // The clickable row surface. Extracted so it can be rendered bare (selection
  // mode) or wrapped in the right-click ContextMenuTrigger below.
  const rowLink = (
    <div className="relative">
      {familyExpanded !== undefined && (
        <button
          type="button"
          aria-label={familyExpanded ? "Collapse session family" : "Expand session family"}
          aria-expanded={familyExpanded}
          onClick={onToggleFamily}
          className={cn(
            "absolute top-1/2 left-2 z-10 -translate-y-1/2 rounded p-0.5",
            !selectionMode && isActive
              ? "text-[var(--sidebar-active-foreground)]"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {familyExpanded ? (
            <ListChevronsDownUpIcon aria-hidden className="size-3.5" />
          ) : (
            <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
          )}
        </button>
      )}
      <Link
        to={rowHref}
        componentId="sidebar.conversation_switcher"
        data-layout-overlay={!selectionMode && !isProvisionalRow ? "hit-area" : undefined}
        aria-keyshortcuts={
          shortcutSlot !== undefined
            ? sessionNumberAriaShortcut(SESSION_HOTKEY_DIGITS[shortcutSlot])
            : undefined
        }
        draggable={gridsEnabled ? false : undefined}
        onDragStart={gridsEnabled ? (event) => event.preventDefault() : undefined}
        className={cn(
          SIDEBAR_ROW,
          "relative flex text-left text-foreground transition-colors",
          // With the harness icon the row takes a project row's shape: a leading
          // icon centered against the title and meta column.
          showHarness ? "items-center" : "flex-col justify-center",
          SIDEBAR_HOVER_HIGHLIGHT,
          // Full width (not 100%+1rem) so the highlight stays inset from the
          // right edge, aligning with the project/folder rows above.
          "w-full",
          "mobile-touch-target",
          // Aligns the parent title with its nested rows' titles (ml-6 + px-2).
          familyExpanded !== undefined && "pl-8",
          // Narrow rows reserve a separate slot for the always-visible menu.
          !selectionMode &&
            (sessionState?.kind === "awaiting"
              ? hasBackgroundActivity && hasGoalMarker
                ? "pr-[10.25rem] max-md:pr-[12.5rem]"
                : hasBackgroundActivity || hasGoalMarker
                  ? "pr-[8.75rem] max-md:pr-44"
                  : "pr-29 max-md:pr-38"
              : showUpdated && !hasSessionIndicator
                ? "pr-11 max-md:pr-20"
                : compactMarkerCount >= 3
                  ? "pr-17 max-md:pr-26"
                  : compactMarkerCount === 2
                    ? "pr-12 max-md:pr-21"
                    : hasSessionIndicator
                      ? "pr-8 max-md:pr-17"
                      : "pr-2 max-md:pr-11"),
          !selectionMode &&
            showSharedIndicator &&
            (sessionState?.kind === "awaiting"
              ? hasBackgroundActivity && hasGoalMarker
                ? "pr-[12rem] max-md:pr-[14.25rem]"
                : hasBackgroundActivity || hasGoalMarker
                  ? "pr-[10.5rem] max-md:pr-51"
                  : "pr-36 max-md:pr-45"
              : compactMarkerCount >= 3
                ? "pr-24 max-md:pr-33"
                : compactMarkerCount === 2
                  ? "pr-19 max-md:pr-28"
                  : hasSessionIndicator
                    ? "pr-15 max-md:pr-24"
                    : "pr-9 max-md:pr-18"),
          // The narrowed reserve must track exactly when the trailing controls
          // appear and the state marker fades — both keyed on `:focus-visible`.
          // `focus-within` also fires for a plain click, which shrank the reserve
          // on the selected row while the marker stayed put, sliding the title
          // under it.
          !selectionMode && "md:group-hover:pr-20 md:group-has-[:focus-visible]:pr-20",
          !selectionMode && menuOpen && "md:pr-20",
          // Same room as the hover controls, so a held hint never covers the title.
          shortcutSlot !== undefined && "group-has-[[data-session-shortcut-hint]]:pr-20",
          selectionMode && "pr-2 pl-8",
          !selectionMode && isActive && SIDEBAR_ACTIVE_HIGHLIGHT,
          !selectionMode && !isActive && inActiveGrid && SIDEBAR_GRID_MEMBER_HIGHLIGHT,
          !selectionMode && gridSelected && SIDEBAR_GRID_SELECTED_RING,
          selectionMode && isSelected && SIDEBAR_ACTIVE_HIGHLIGHT,
        )}
        data-goal-state={goalState ?? undefined}
        onClick={(e) => {
          recentClickTimesRef.current = [
            ...recentClickTimesRef.current.slice(-1),
            performance.now(),
          ];
          if (selectionMode) {
            e.preventDefault();
            e.stopPropagation();
            if (!isProvisionalRow) onToggleSelected(conversation.id, e.shiftKey);
            return;
          }
          activateRow(conversation.id, e, rowHref, Boolean(suppressScrollOnClick));
          onClick(e);
        }}
        onDoubleClick={(e) => {
          if (selectionMode) return;
          if (!isOwner) return;
          if (isProvisionalRow) return; // no rename before the real session exists
          e.preventDefault();
          // The dblclick's own second click was already recorded above, so
          // exactly ONE recent click means the first click landed on a different
          // row — the list reordered mid-double-click and renaming here would
          // hit the wrong session. Zero recent clicks (synthetic dblclick with
          // no click events, e.g. in tests) stays allowed.
          const now = performance.now();
          const recent = recentClickTimesRef.current.filter(
            (t) => now - t <= DOUBLE_CLICK_PAIR_WINDOW_MS,
          );
          if (recent.length === 1) return;
          setIsEditing(true);
        }}
        title={isMobile ? (conversation.title ?? conversation.id) : undefined}
      >
        {showHarness ? (
          <>
            <span className="flex size-4 shrink-0 items-center justify-center">
              <SessionHarnessIcon
                conversation={conversation}
                testId="session-row-harness"
                withFallback
              />
            </span>
            <div className="flex min-w-0 flex-1 flex-col justify-center gap-2">{rowText}</div>
          </>
        ) : (
          rowText
        )}
      </Link>
    </div>
  );

  // Provisional rows only support local actions until the session exists.
  if (isProvisionalRow) {
    const draftSourceId = conversation.nested_draft_source_id;
    return (
      <li
        ref={rowRef}
        data-sidebar-session-id={conversation.family ? conversation.id : undefined}
        data-sibling-session={familyIndented ? "true" : undefined}
        className={cn("group relative", familyIndented && "ml-6")}
      >
        {familyIndented && <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />}
        {draftSourceId && !selectionMode ? (
          <ContextMenu>
            <ContextMenuTrigger asChild>{rowLink}</ContextMenuTrigger>
            <ContextMenuContent className="min-w-44">
              <ContextMenuItem
                variant="destructive"
                onSelect={() => {
                  if (discardNestedSessionDraft(queryClient, conversation.id) && isActive) {
                    navigate(`/c/${draftSourceId}`);
                  }
                }}
              >
                <Trash2Icon className="size-3.5" />
                Delete draft
              </ContextMenuItem>
            </ContextMenuContent>
          </ContextMenu>
        ) : (
          rowLink
        )}
        {shortcutSlot !== undefined && (
          <SessionShortcutHint slot={shortcutSlot} overlayTop={overlayTop} />
        )}
      </li>
    );
  }

  return (
    // Drag props on the <li> so the whole row is grabbable; `isDragging` dims
    // it. `setRowRef` merges the drag node ref with the scroll-into-view ref.
    <li
      ref={setRowRef}
      data-sidebar-session-id={conversation.id}
      data-sidebar-canonical={isCanonical ? "true" : undefined}
      onMouseDown={(event) => {
        // Portaled dialogs bubble through this row but must not start a drag.
        if (event.currentTarget.contains(event.target as Node)) {
          dragListeners?.onMouseDown?.(event);
        }
      }}
      onTouchStart={(event) => {
        if (
          event.currentTarget.contains(event.target as Node) &&
          !(event.target as Element).closest("button")
        ) {
          dragListeners?.onTouchStart?.(event);
        }
      }}
      className={cn(
        "group relative",
        familyIndented && "ml-6",
        isDragging && "opacity-40 touch-none",
        isNestTarget && DROP_TARGET_HIGHLIGHT,
      )}
      data-sibling-session={familyIndented || undefined}
    >
      {familyIndented && <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />}
      {insertion && (
        <span
          data-testid={pinInsertion ? "pin-order-insertion" : "session-order-insertion"}
          className="pointer-events-none absolute inset-x-0 z-10 h-0.5 bg-primary"
          style={insertion === "before" ? { top: 0 } : { bottom: 0 }}
        />
      )}
      {/* Right-click anywhere on the row opens the same actions as the kebab.
          Suppressed in selection mode (bulk-select owns the row), where the
          bare link is rendered instead. ContextMenuTrigger preventDefaults the
          native contextmenu event, so right-click never navigates; asChild
          merges its handler onto the row surface, preserving left-click /
          double-click. Pinned, project-owned rows nest a HoverCardTrigger around
          that same surface so hovering still opens the project flyout. */}
      {selectionMode ? (
        projectFlyoutName ? (
          <HoverCard openDelay={150} closeDelay={0}>
            <HoverCardTrigger asChild>{rowLink}</HoverCardTrigger>
            <PinnedProjectFlyoutContent
              title={conversation.title ?? conversation.id}
              projectName={projectFlyoutName}
              projectIcon={projectFlyoutIcon}
              gitBranch={gitBranch}
              hasError={sessionState?.kind === "error"}
              shared={sharing}
              familyDetail={familyDetail}
            />
          </HoverCard>
        ) : isMobile ? (
          rowLink
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>{rowLink}</TooltipTrigger>
            <SessionTooltipContent
              conversation={conversation}
              hostsById={hostsById}
              hostAlias={hostAlias}
              hasError={sessionState?.kind === "error"}
              shared={sharing}
              familyDetail={familyDetail}
              familyParentId={familyParentId}
            />
          </Tooltip>
        )
      ) : projectFlyoutName ? (
        <HoverCard openDelay={150} closeDelay={0}>
          <ContextMenu>
            <ContextMenuTrigger asChild>
              <HoverCardTrigger asChild>{rowLink}</HoverCardTrigger>
            </ContextMenuTrigger>
            <ContextMenuContent className="min-w-44">
              <ConversationMenuItems
                components={contextBundle}
                setMenuOpen={() => {}}
                {...menuItemProps}
              />
            </ContextMenuContent>
          </ContextMenu>
          <PinnedProjectFlyoutContent
            title={conversation.title ?? conversation.id}
            projectName={projectFlyoutName}
            projectIcon={projectFlyoutIcon}
            gitBranch={gitBranch}
            hasError={sessionState?.kind === "error"}
            shared={sharing}
            familyDetail={familyDetail}
          />
        </HoverCard>
      ) : isMobile ? (
        <ContextMenu>
          <ContextMenuTrigger asChild>{rowLink}</ContextMenuTrigger>
          <ContextMenuContent className="min-w-44">
            <ConversationMenuItems
              components={contextBundle}
              setMenuOpen={() => {}}
              {...menuItemProps}
            />
          </ContextMenuContent>
        </ContextMenu>
      ) : (
        <Tooltip>
          <ContextMenu>
            <ContextMenuTrigger asChild>
              <div className="w-full">
                <TooltipTrigger asChild>{rowLink}</TooltipTrigger>
              </div>
            </ContextMenuTrigger>
            <ContextMenuContent className="min-w-44">
              <ConversationMenuItems
                components={contextBundle}
                setMenuOpen={() => {}}
                {...menuItemProps}
              />
            </ContextMenuContent>
          </ContextMenu>
          <SessionTooltipContent
            conversation={conversation}
            hostsById={hostsById}
            hostAlias={hostAlias}
            hasError={sessionState?.kind === "error"}
            shared={sharing}
            familyDetail={familyDetail}
            familyParentId={familyParentId}
          />
        </Tooltip>
      )}
      {!selectionMode && unfiledWorkspace && (
        <SessionWorkspaceDetail workspace={unfiledWorkspace} />
      )}
      {selectionMode ? (
        <span
          className={cn(
            "-translate-y-1/2 pointer-events-none absolute left-2 flex items-center",
            overlayTop,
          )}
        >
          {isSelected ? (
            <SquareCheckIcon className="size-4 text-primary" />
          ) : (
            <SquareIcon className="size-4 text-muted-foreground" />
          )}
        </span>
      ) : hasSessionIndicator ? (
        <span
          className={cn(
            SESSION_STATE_SLOT_CLASS,
            "right-1 max-md:right-10",
            unfiledWorkspace ? "top-4" : overlayTop,
            // The wide "awaiting" pill keeps its natural width; every other
            // marker (running/starting/unseen/cold dot, or the draft pencil)
            // sits in the fixed centered box so it lines up under the kebab.
            (isDotMarker(sessionState) || hasColdIdleDot) &&
              (compactMarkerCount >= 3
                ? "w-16 justify-center gap-1"
                : compactMarkerCount === 2
                  ? "w-11 justify-center gap-1"
                  : SESSION_STATE_DOT_SLOT_CLASS),
            sessionState?.kind === "awaiting" &&
              (hasBackgroundActivity || hasGoalMarker) &&
              "gap-1",
          )}
        >
          {sessionState !== null ? (
            <SessionStateBadge state={sessionState} cold={isCold} keepWarm={keepWarm} inSidebar />
          ) : hasColdIdleDot ? (
            <ColdIdleDot keepWarm={keepWarm} />
          ) : isMuted && !showDraftIndicator ? (
            <BellOffIcon
              role="img"
              aria-label="Muted"
              data-testid="conversation-muted-icon"
              className="size-3.5 shrink-0 text-muted-foreground"
            />
          ) : showDraftIndicator ? (
            <span
              role="img"
              aria-label="Draft"
              data-testid="conversation-draft-indicator"
              className="inline-flex h-5 shrink-0 items-center justify-center text-muted-foreground"
            >
              <MessageCircleDashedIcon aria-hidden className="size-3.5" />
            </span>
          ) : null}
          {hasBackgroundActivity && <BackgroundActivityBadge count={backgroundActivityCount} />}
          {hasGoalMarker && <GoalActivityBadge state={goalState} />}
        </span>
      ) : showUpdated ? (
        <span
          data-testid="session-row-updated"
          className={cn(
            SESSION_STATE_SLOT_CLASS,
            overlayTop,
            "right-2 text-sm text-muted-foreground",
          )}
        >
          <SessionUpdatedLabel updatedAt={conversation.updated_at} />
        </span>
      ) : null}
      {!selectionMode && sharing !== null && (
        <span
          role="img"
          // The row's hover surface carries the visible explanation.
          aria-label={SESSION_SHARING_LABEL[sharing]}
          // Shares the state slot's classes so it fades on every trigger the
          // badge does (hover, focus, open menu, shortcut hint).
          className={cn(
            SESSION_STATE_SLOT_CLASS,
            SESSION_STATE_DOT_SLOT_CLASS,
            "shrink-0 text-muted-foreground",
            overlayTop,
            trailingLayout.sharedIcon,
          )}
        >
          <UsersIcon className="size-3.5" aria-hidden="true" />
        </span>
      )}
      {/* Trailing controls (pin + kebab) share one absolutely-positioned flex
          row, so their spacing is defined once (gap-0.5) and stays aligned
          with the project-folder header actions, which use the same pattern.
          The kebab is the rightmost child (pinned to right-1); the pin sits a
          gap to its left. Hidden entirely while selecting (bulk mode owns the
          row controls). */}
      {!selectionMode && (
        <ContextMenu>
          <ContextMenuTrigger asChild>
            <div
              className={cn(
                "-translate-y-1/2 absolute right-1 flex items-center gap-0.5",
                unfiledWorkspace ? "top-4" : overlayTop,
                "group-has-[[data-session-shortcut-hint]]:hidden",
              )}
            >
              {/* Archived rows omit the pin entirely: pinning is meaningless there
              (archive outranks pin), so there's no pin action even on hover. */}
              {showQuickActions &&
                !isArchived &&
                !familyIndented &&
                !isIndentedSibling(conversation) && (
                  <Tooltip disableHoverableContent>
                    <TooltipContent
                      shortcut={
                        sessionShortcuts.has("toggle-pin-session") ? PIN_SESSION_KEYS : undefined
                      }
                    >
                      {pinTooltip}
                    </TooltipContent>
                    <TooltipTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={isPinned ? "Unpin conversation" : "Pin conversation"}
                        data-testid="quick-pin-conversation"
                        aria-disabled={pinSaving || (!isPinned && atPinCap)}
                        className={cn(
                          // Desktop-only quick affordance: hidden on mobile (the kebab's
                          // Pin item below covers that), hover/focus-revealed from `md`
                          // up. Pinned rows no longer keep a persistent pin marker, since
                          // the "Pinned" section header (and pinned-first ordering inside
                          // a project) already conveys the pinned state. Revealed glyph:
                          // unpin if pinned, pin otherwise.
                          //
                          // `md:inline-flex` (not `md:block`): the Button base is
                          // `inline-flex` and relies on it for `items-center
                          // justify-center` to center the icon. `md:block` would override
                          // that display and collapse the centering, leaving the glyph
                          // pinned to the top-left of the button — so keep the flex
                          // display when revealing it.
                          "text-muted-foreground transition-opacity",
                          "hidden md:inline-flex",
                          "md:opacity-0 md:group-hover:opacity-100",
                          "md:group-has-[:focus-visible]:opacity-100 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-100",
                        )}
                        onClick={(e) => {
                          // Keep the toggle click off the surrounding Link (no navigation).
                          e.preventDefault();
                          e.stopPropagation();
                          if (pinSaving) return;
                          onTogglePinned?.(conversation.id);
                        }}
                      >
                        {isPinned ? (
                          <PinOffIcon className="size-3.5" data-icon-size="14" />
                        ) : (
                          <PinIcon className="size-3.5" data-icon-size="14" />
                        )}
                      </Button>
                    </TooltipTrigger>
                  </Tooltip>
                )}
              {/* Archive is owner-only, same as the kebab's Archive item; non-owners
              don't get the quick affordance and instead see that item disabled
              with an explanation. */}
              {showQuickActions && isOwner && (
                <Tooltip disableHoverableContent>
                  <TooltipContent
                    shortcut={
                      sessionShortcuts.has("archive-session") ? ARCHIVE_SESSION_KEYS : undefined
                    }
                  >
                    {isArchived ? "Unarchive" : "Archive"}
                  </TooltipContent>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      aria-label={isArchived ? "Unarchive conversation" : "Archive conversation"}
                      data-testid="quick-archive-conversation"
                      className={cn(
                        "text-muted-foreground transition-opacity",
                        "hidden md:inline-flex",
                        "md:opacity-0 md:group-hover:opacity-100",
                        "md:group-has-[:focus-visible]:opacity-100 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-100",
                      )}
                      onClick={(e) => {
                        // Keep the toggle click off the surrounding Link (no navigation).
                        e.preventDefault();
                        e.stopPropagation();
                        if (!isArchived) {
                          runArchive();
                        } else {
                          runUnarchive();
                        }
                      }}
                    >
                      {isArchived ? (
                        <ArchiveRestoreIcon className="size-3.5" data-icon-size="14" />
                      ) : (
                        <ArchiveIcon className="size-3.5" data-icon-size="14" />
                      )}
                    </Button>
                  </TooltipTrigger>
                </Tooltip>
              )}

              <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-label="Conversation actions"
                    data-testid="conversation-actions"
                    // Keep lifecycle actions reachable on touch-sized screens.
                    className={cn(
                      "text-muted-foreground transition-opacity",
                      "inline-flex size-8 md:size-6",
                      "md:opacity-0 md:group-hover:opacity-100 md:group-has-[:focus-visible]:opacity-100",
                      "md:aria-expanded:opacity-100",
                    )}
                    onClick={(e) => {
                      // Keep the trigger click from bubbling into the Link.
                      e.preventDefault();
                      e.stopPropagation();
                    }}
                  >
                    <MoreHorizontalIcon className="size-3.5" data-icon-size="14" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="min-w-44">
                  <ConversationMenuItems
                    components={dropdownBundle}
                    setMenuOpen={setMenuOpen}
                    {...menuItemProps}
                  />
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </ContextMenuTrigger>
          <ContextMenuContent className="min-w-44">
            <ConversationMenuItems
              components={contextBundle}
              setMenuOpen={() => {}}
              {...menuItemProps}
            />
          </ContextMenuContent>
        </ContextMenu>
      )}
      {shortcutSlot !== undefined && (
        <SessionShortcutHint slot={shortcutSlot} overlayTop={overlayTop} />
      )}
      {actionDialogs}
      {worktreeDetailsOpen && (
        <WorktreeDetailsDialog
          sessionId={conversation.id}
          open={worktreeDetailsOpen}
          onOpenChange={setWorktreeDetailsOpen}
        />
      )}
    </li>
  );
}

// The `conversation` fields the row renders. The comparator below compares
// these (not object identity), so a live-updates merge that only touches an
// unrendered field (e.g. an updated_at bump) doesn't re-render the row.
// Keep in sync with the row + its helpers (conversationDisplayLabel,
// getSessionState, isOwnedByViewer, isSessionStoppable).
const RENDERED_CONVERSATION_FIELDS: readonly (keyof Conversation)[] = [
  "id",
  "title",
  "archived",
  "status",
  "updated_at",
  "git_branch",
  "host_id",
  "workspace",
  "worktree",
  "runner_id",
  "project_id",
  "owner",
  "pending_elicitations_count",
  "child_pending_elicitations_count",
  "goal_state",
  "foreground_status",
  "background_activity_count",
  "warm_state",
  "keep_warm",
  "agent_id",
  "agent_template_id",
  "background_work_running",
  "blocked_on",
  "provisional",
  "nested_draft_source_id",
  "project_draft_name",
  "shared_with_others",
  "family",
];

function conversationRenderEqual(a: Conversation, b: Conversation): boolean {
  if (a === b) return true;
  for (const key of RENDERED_CONVERSATION_FIELDS) {
    if (key === "keep_warm") {
      // Structured value: each frame/merge yields a fresh object, so compare
      // by content or every snapshot would re-render every cold row.
      if (JSON.stringify(a.keep_warm ?? null) !== JSON.stringify(b.keep_warm ?? null)) return false;
      continue;
    }
    if (a[key] !== b[key]) return false;
  }
  // `labels` is an object; compare by value (rename/project moves ride here).
  return JSON.stringify(a.labels) === JSON.stringify(b.labels);
}

// Memoized with a render-field comparator (not shallow identity): a row
// re-renders only when its displayed data or `isActive` changes. Handler props
// are stabilized at the list owner so they don't defeat it.
const ConversationRow = memo(ConversationRowImpl, (prev, next) => {
  return (
    prev.instanceKey === next.instanceKey &&
    prev.canonical === next.canonical &&
    prev.pinReorderCopy === next.pinReorderCopy &&
    prev.moveCopy === next.moveCopy &&
    prev.dragDisabled === next.dragDisabled &&
    prev.suppressScrollOnClick === next.suppressScrollOnClick &&
    prev.favoriteItem?.sectionId === next.favoriteItem?.sectionId &&
    prev.favoriteItem?.index === next.favoriteItem?.index &&
    prev.projectLabel === next.projectLabel &&
    prev.familyIndented === next.familyIndented &&
    prev.familyExpanded === next.familyExpanded &&
    prev.familyNestedCount === next.familyNestedCount &&
    prev.familyParentTitle === next.familyParentTitle &&
    prev.familyParentId === next.familyParentId &&
    prev.isActive === next.isActive &&
    prev.inActiveGrid === next.inActiveGrid &&
    prev.gridSelected === next.gridSelected &&
    prev.gridsEnabled === next.gridsEnabled &&
    prev.isPinned === next.isPinned &&
    prev.showGoalSessionMarkers === next.showGoalSessionMarkers &&
    prev.shortcutSlot === next.shortcutSlot &&
    prev.selectionMode === next.selectionMode &&
    prev.isSelected === next.isSelected &&
    prev.onClick === next.onClick &&
    prev.onTogglePinned === next.onTogglePinned &&
    prev.onToggleSelected === next.onToggleSelected &&
    prev.onProjectAssigned === next.onProjectAssigned &&
    prev.reorderGroup === next.reorderGroup &&
    prev.previousId === next.previousId &&
    prev.nextId === next.nextId &&
    prev.reorderIndex === next.reorderIndex &&
    conversationRenderEqual(prev.conversation, next.conversation)
  );
});

/**
 * The New session row's chord, shown on hover, keyboard focus, or while the command
 * modifier is held (with the numbered rows' chips). Only it subscribes to the hold.
 */
function NewSessionShortcutHint() {
  const shortcut = useShortcutHint("newSession");
  const held = useCommandHoldStore((state) => state.held);
  return (
    <CompactShortcutKeys
      keys={shortcut.keys}
      className={cn(
        "pointer-events-none absolute top-1/2 right-2 -translate-y-1/2 opacity-0 transition-opacity group-focus-visible/new-session:opacity-100 [&_kbd]:w-auto [&_kbd]:min-w-4 [&_kbd]:px-0.5 [&_kbd]:font-sans [&_kbd]:text-[10px] md:group-hover/new-session:opacity-100",
        held && "opacity-100",
      )}
    />
  );
}

/**
 * Jump-number chip for a numbered row, shown only while the command modifier is
 * held. It subscribes to the hold store alone, so a hold re-renders the chips,
 * not the list. The row hides its trailing controls while a chip is mounted.
 */
function SessionShortcutHint({ slot, overlayTop }: { slot: number; overlayTop: string }) {
  const held = useCommandHoldStore((state) => state.held);
  if (!held) return null;
  return (
    <span
      data-session-shortcut-hint
      className={cn("-translate-y-1/2 pointer-events-none absolute right-1", overlayTop)}
    >
      <CompactShortcutKeys
        keys={sessionNumberShortcutKeys(SESSION_HOTKEY_DIGITS[slot])}
        className="[&_kbd]:w-auto [&_kbd]:min-w-4 [&_kbd]:px-0.5 [&_kbd]:font-sans [&_kbd]:text-[10px]"
      />
    </span>
  );
}

/**
 * Hover flyout body for a pinned, project-owned conversation row.
 *
 * Pinning lifts a session out of its project folder into the flat "Pinned"
 * section, dropping the visual project cue the folder provided. Hovering the
 * row surfaces it again: the session title, project name, and optional branch.
 * Uses a Cursor-style placement (right / top-aligned) and the muted,
 * small-icon foreground used elsewhere in the sidebar.
 */
function PinnedProjectFlyoutContent({
  title,
  projectName,
  projectIcon,
  gitBranch,
  hasError,
  shared,
  familyDetail,
}: {
  title: string;
  projectName: string;
  projectIcon: string | null;
  gitBranch: string | null;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
}) {
  return (
    <HoverCardContent
      side="right"
      align="start"
      sideOffset={8}
      className="w-64"
      data-testid="pinned-project-flyout"
    >
      {/* Titles have no length cap (server + rename input are unbounded), so
          clamp to 3 wrapped lines to keep the card tidy — full text stays in
          the DOM. */}
      <p className="sidebar-compact-text line-clamp-3 font-medium">{title}</p>
      <p className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground">
        <ProjectRowIcon icon={projectIcon} />
        <span className="truncate">{projectName}</span>
      </p>
      {gitBranch && (
        <p
          data-testid="pinned-project-flyout-branch"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <GitBranchIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{gitBranch}</span>
        </p>
      )}
      {familyDetail && <SessionTooltipDetailsBlock>{familyDetail}</SessionTooltipDetailsBlock>}
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </HoverCardContent>
  );
}

function ProjectFolderActions({
  projectName,
  projectId,
  onNavigate,
  onSelectTarget,
  showNewSessionOnMobile = false,
  actions,
}: {
  projectName: string;
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  onSelectTarget: () => void;
  showNewSessionOnMobile?: boolean;
  actions: ProjectFolderMenuActions;
}) {
  return (
    <div className="flex items-center gap-0.5">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            asChild
            variant="ghost"
            size="icon-xs"
            aria-label={`New session in ${projectName}`}
            data-testid="project-new-session"
            className={cn(
              "text-muted-foreground",
              showNewSessionOnMobile ? "flex" : "hidden md:flex",
            )}
          >
            <Link
              to={`/?project=${encodeURIComponent(projectName)}`}
              onClick={(e) => {
                e.stopPropagation();
                if (isPlainNavigationClick(e)) onSelectTarget();
                onNavigate(e);
              }}
            >
              <MessageCirclePlusIcon className="size-3.5" data-icon-size="14" />
            </Link>
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">New session in project</TooltipContent>
      </Tooltip>
      <ProjectFolderMenu
        projectName={projectName}
        projectId={projectId}
        onNavigate={onNavigate}
        onSelectTarget={onSelectTarget}
        actions={actions}
      />
    </div>
  );
}

// ── ProjectFolderMenu ─────────────────────────────────────────────────────────

/** The menu body shared by the project-folder kebab and context menu. */
function ProjectFolderMenuItems({
  components: C,
  projectName,
  projectId,
  onNavigate,
  onSelectTarget,
  actions,
  hideNewSessionOnDesktop = false,
}: {
  components: MenuComponents;
  projectName: string;
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  onSelectTarget: () => void;
  actions: ProjectFolderMenuActions;
  hideNewSessionOnDesktop?: boolean;
}) {
  const { onMenuOpen, onMenuClose } = actions;
  const layoutContext = useSidebarLayoutContext();
  const queryClient = useQueryClient();
  useEffect(() => {
    onMenuOpen();
    return onMenuClose;
  }, [onMenuOpen, onMenuClose]);

  // The project is a favorite when a favorites section references its id.
  const isFavorite =
    projectId !== null &&
    (layoutContext?.layout.sections.some(
      (section) =>
        section.kind === "favorites" &&
        (section.items ?? []).some((ref) => ref.type === "project" && ref.id === projectId),
    ) ??
      false);
  const toggleFavorite = () => {
    if (layoutContext === null) return;
    if (isFavorite && projectId !== null) {
      layoutContext.saveLayout((current) =>
        removeFavorite(current, { type: "project", id: projectId }),
      );
      return;
    }
    void addProjectToFavoritesWithPromotion({
      projectId,
      projectName,
      saveLayout: layoutContext.saveLayout,
      queryClient,
    });
  };

  return (
    <>
      <C.Item
        asChild
        data-testid="project-new-session-menu"
        className={hideNewSessionOnDesktop ? "md:hidden" : undefined}
      >
        <Link
          to={`/?project=${encodeURIComponent(projectName)}`}
          onClick={(e) => {
            e.stopPropagation();
            if (isPlainNavigationClick(e)) onSelectTarget();
            onNavigate(e);
          }}
        >
          <MessageCirclePlusIcon className="size-3.5" />
          New session
        </Link>
      </C.Item>
      <C.Item data-testid="rename-project" onSelect={actions.openRename}>
        <PencilIcon className="size-3.5" />
        Rename project
      </C.Item>
      <C.Item data-testid="project-settings" onSelect={actions.openSettings}>
        <Settings2Icon className="size-3.5" />
        Project settings
      </C.Item>
      {projectId && (
        <C.Item data-testid="archive-project" onSelect={actions.openArchive}>
          <ArchiveIcon className="size-3.5" />
          Archive project
        </C.Item>
      )}
      {layoutContext !== null && (
        <C.Item data-testid="favorite-project" onSelect={toggleFavorite}>
          {isFavorite ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
          {isFavorite ? "Remove from favorites" : "Add to favorites"}
        </C.Item>
      )}
      {actions.mute && (
        <C.Item
          data-testid="mute-project"
          disabled={actions.mute.disabled}
          onSelect={actions.mute.toggle}
        >
          {actions.mute.muted ? (
            <BellIcon className="size-3.5" />
          ) : (
            <BellOffIcon className="size-3.5" />
          )}
          {actions.mute.muted ? "Unmute project" : "Mute project"}
        </C.Item>
      )}
      {actions.ordering && (
        <C.Sub>
          <C.SubTrigger data-testid="move-project">
            <ArrowUpDownIcon className="size-3.5" />
            Move
          </C.SubTrigger>
          <C.SubContent>
            {PROJECT_MOVE_DESTINATIONS.map((destination) => (
              <C.Item
                key={destination}
                disabled={
                  actions.ordering!.disabled ||
                  (destination === "up" || destination === "top"
                    ? actions.ordering!.first
                    : actions.ordering!.last)
                }
                onSelect={() => actions.ordering!.move(destination)}
              >
                {PROJECT_MOVE_MENU_LABELS[destination]}
              </C.Item>
            ))}
          </C.SubContent>
        </C.Sub>
      )}
      <MoveProjectToSectionMenu components={C} projectId={projectId} projectName={projectName} />
      <C.Separator />
      <C.Item data-testid="delete-project" variant="destructive" onSelect={actions.openDelete}>
        <Trash2Icon className="size-3.5" />
        Delete project
      </C.Item>
    </>
  );
}

export interface ProjectFolderMenuActions {
  ordering?: {
    disabled: boolean;
    first: boolean;
    last: boolean;
    move: (destination: "up" | "down" | "top" | "bottom") => void;
  };
  /** Mute or unmute every session in the project; absent on servers that can't store it. */
  mute?: { muted: boolean; disabled: boolean; toggle: () => void };
  openRename: () => void;
  openSettings: () => void;
  openArchive: () => void;
  openDelete: () => void;
  onMenuOpen: () => void;
  onMenuClose: () => void;
  onCloseAutoFocus: (event: Event) => void;
}

/** Owns the dialogs and mutations shared by the project-folder menus and the project home. */
export function useProjectFolderMenu(
  projectName: string,
  projectId: string | null,
  icon?: string | null,
  onRenamed?: (oldName: string, newName: string) => void,
  onDeleted?: () => void,
): { actions: ProjectFolderMenuActions; dialogs: ReactNode } {
  const [menuOpen, setMenuOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  // Set once the first Delete click finds members whose agents are working.
  const [deleteRunningCount, setDeleteRunningCount] = useState<number | null>(null);
  const [deleteTicketCount, setDeleteTicketCount] = useState<number | "unknown" | null>(null);
  const [deleteTicketsRemaining, setDeleteTicketsRemaining] = useState<number | null>(null);
  const [renameOpen, setRenameOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [emojiOpen, setEmojiOpen] = useState(false);
  const [renameValue, setRenameValue] = useState(projectName);
  const renameInputRef = useRef<HTMLInputElement>(null);
  const menuOpenedDialogRef = useRef(false);
  // The icon staged in the rename modal, committed only on Confirm:
  //   undefined = untouched (show the saved icon), string = a picked emoji,
  //   null = staged removal. Reset to `undefined` each time the modal opens.
  const [pendingIcon, setPendingIcon] = useState<string | null | undefined>(undefined);
  const deleteProject = useDeleteProject();
  const renameProject = useRenameProject();
  const updateConfig = useUpdateProjectConfig();
  const queryClient = useQueryClient();
  const { data: allProjects = [] } = useQuery({
    queryKey: ["projects", "with-archived"],
    queryFn: () => listProjects({ includeArchived: true }),
    staleTime: 30_000,
  });
  const archivedNameConflict =
    renameProject.error instanceof ApiError && renameProject.error.code === "project_name_archived";
  const archivedNameMatch = archivedNameConflict
    ? allProjects.find((project) => project.archived_at && project.name === renameValue.trim())
    : undefined;
  // Fetch the full config only while the menu or rename modal is open, so we can
  // merge the icon onto the other stored defaults (host / workspace / agent)
  // without a per-folder request on every sidebar render — and without wiping
  // those defaults on save.
  const { data: iconConfig, isError: iconConfigError } = useProjectConfig(
    menuOpen || renameOpen ? projectId : null,
  );
  // The config PATCH replaces the whole blob, so an ICON save must merge onto a
  // fully-loaded config or it silently wipes the other defaults. "Ready" means
  // the config actually resolved (`!== undefined` — `isLoading` alone is false
  // on a query *error* too, leaving no data to merge onto) — except a
  // label-only folder (`projectId === null`), whose base is legitimately `{}`.
  // This gates only the icon path; renaming the name never needs the config.
  const configReady = projectId === null || iconConfig !== undefined;
  const savedIcon = iconConfig !== undefined ? iconConfig?.icon : icon;
  // What the modal's tile shows: the staged pick when touched, else the saved
  // icon. `null` (staged removal) renders as the empty folder.
  const displayIcon = pendingIcon !== undefined ? pendingIcon : savedIcon;

  const info = useServerInfo();
  const muteSupported = info !== "loading" && info.project_mute === true;
  const projectMuted = useMutedProjects().some((project) => project.id === projectId);
  const saveConfig = updateConfig.mutate;
  const mute = useMemo<ProjectFolderMenuActions["mute"]>(() => {
    if (!muteSupported) return undefined;
    return {
      muted: projectMuted,
      // Like the icon, the mute merges onto the whole config the PATCH replaces.
      disabled: !configReady,
      toggle: () => {
        if (!configReady) return;
        const config = { ...(iconConfig ?? {}) };
        if (projectMuted) delete config.muted;
        else config.muted = true;
        saveConfig(
          { id: projectId, name: projectName, config, expectedConfig: iconConfig ?? {} },
          {
            onError: () =>
              showToast(
                projectMuted ? "Couldn't unmute the project." : "Couldn't mute the project.",
              ),
          },
        );
      },
    };
  }, [muteSupported, projectMuted, configReady, iconConfig, projectId, projectName, saveConfig]);

  const baseActions = useMemo<ProjectFolderMenuActions>(
    () => ({
      openRename: () => {
        menuOpenedDialogRef.current = true;
        setRenameValue(projectName);
        setPendingIcon(undefined);
        setRenameOpen(true);
      },
      openSettings: () => {
        menuOpenedDialogRef.current = true;
        setSettingsOpen(true);
      },
      openArchive: () => {
        menuOpenedDialogRef.current = true;
        setArchiveOpen(true);
      },
      openDelete: () => {
        menuOpenedDialogRef.current = true;
        setDeleteRunningCount(null);
        setDeleteTicketCount(null);
        setDeleteTicketsRemaining(null);
        setDeleteOpen(true);
      },
      onMenuOpen: () => {
        menuOpenedDialogRef.current = false;
        setMenuOpen(true);
      },
      onMenuClose: () => setMenuOpen(false),
      onCloseAutoFocus: (event) => {
        // The dialog owns focus; restoring the menu trigger reselects typed text.
        if (menuOpenedDialogRef.current) event.preventDefault();
      },
    }),
    [projectName],
  );
  // Kept apart so the menu's open/close callbacks stay stable as the mute loads.
  const actions = useMemo(
    () => (mute ? { ...baseActions, mute } : baseActions),
    [baseActions, mute],
  );

  function deleteDescription() {
    if (deleteTicketCount !== null)
      return (
        <DialogDescription>
          This permanently deletes{" "}
          {deleteTicketCount === "unknown"
            ? "all"
            : deleteTicketCount >= 5000
              ? "5,000+"
              : deleteTicketCount}{" "}
          tickets and their comments and activity, deletes the project, and archives its sessions.
          Ticket deletion cannot be undone.
          {deleteRunningCount !== null && " Working agents will also be stopped."}
        </DialogDescription>
      );
    if (deleteRunningCount === null)
      return (
        <DialogDescription>
          This deletes the project{" "}
          <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em] break-all">
            {projectName}
          </span>{" "}
          and archives <span className="font-medium">all of its sessions</span>. Their history is
          kept. You can find and restore them anytime from Settings.
        </DialogDescription>
      );
    return (
      <DialogDescription data-testid="delete-project-running-warning">
        {deleteRunningCount === 1 ? "1 session in " : `${deleteRunningCount} sessions in `}
        <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em] break-all">
          {projectName}
        </span>{" "}
        {deleteRunningCount === 1
          ? "has an agent still working. Deleting the project archives it, which stops its agent."
          : "have agents still working. Deleting the project archives them, which stops their agents."}
      </DialogDescription>
    );
  }

  function deleteConfirmLabel() {
    if (deleteTicketCount !== null) return "Delete tickets and project";
    if (deleteRunningCount !== null) return "Delete anyway";
    return "Delete project";
  }

  const dialogs = (
    <>
      <Dialog open={renameOpen} onOpenChange={setRenameOpen}>
        <DialogContent
          onClick={(e) => e.stopPropagation()}
          onOpenAutoFocus={(e) => {
            e.preventDefault();
            renameInputRef.current?.focus();
            renameInputRef.current?.select();
          }}
          // emoji-mart preventDefaults the pointer event, so Radix's own
          // outside-dismissal never fires for clicks elsewhere in the modal.
          // Catch them in the capture phase and close the picker ourselves,
          // unless the pointer is inside the picker or on its trigger tile.
          onPointerDownCapture={(e) => {
            if (!emojiOpen) return;
            const target = e.target as Element;
            if (
              target.closest('[data-slot="popover-content"]') ||
              target.closest('[data-testid="rename-project-icon"]')
            )
              return;
            setEmojiOpen(false);
          }}
        >
          <DialogHeader>
            <DialogTitle>Rename project</DialogTitle>
          </DialogHeader>
          {/* A <form> so Enter in the input submits natively (Radix Dialog
              doesn't wrap children in one) instead of relying on a manual
              key handler + button lookup. */}
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              const newName = renameValue.trim();
              const nameChanged = newName !== "" && newName !== projectName;
              const iconChanged = pendingIcon !== undefined && pendingIcon !== (savedIcon ?? null);
              // Only the icon write needs a loaded config to merge onto; a
              // name-only rename must proceed even if the config fetch failed.
              if (iconChanged && !configReady) return;
              try {
                // Name first: it promotes a label-only folder (creating the
                // first-class row) and reconciles members. Capture the resolved
                // id so the icon write below targets that row — passing the
                // stale render-time `null` would make the config write try to
                // create the project a second time and 409 on the duplicate.
                let targetId = projectId;
                if (nameChanged) {
                  targetId = await renameProject.mutateAsync({
                    id: projectId,
                    oldName: projectName,
                    newName,
                  });
                  onRenamed?.(projectName, newName);
                }
                if (iconChanged) {
                  const next = { ...(iconConfig ?? {}) };
                  if (pendingIcon === null) delete next.icon;
                  else next.icon = pendingIcon;
                  await updateConfig.mutateAsync({
                    id: targetId,
                    name: nameChanged ? newName : projectName,
                    config: next,
                    expectedConfig: iconConfig ?? {},
                  });
                }
              } catch (error) {
                // Errors surface via the mutation state below. A rename that
                // lands before a failed icon write or member move is already
                // persisted; only the rest needs retrying.
                if (error instanceof ProjectMembersNotMovedError) {
                  onRenamed?.(projectName, newName);
                }
                return;
              }
              setRenameOpen(false);
              setMenuOpen(false);
            }}
          >
            {/* One combined control: emoji tile (left) + name (right) share a
                single border, so it reads as a single input. The tile opens a
                picker popover; the pick is staged and committed on Confirm. */}
            <div className="flex items-stretch overflow-hidden rounded-lg border border-input">
              <Popover open={emojiOpen} onOpenChange={setEmojiOpen}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    aria-label="Change project icon"
                    data-testid="rename-project-icon"
                    disabled={!configReady}
                    className={cn(
                      "flex size-[38px] shrink-0 cursor-pointer items-center justify-center outline-none transition-colors disabled:cursor-default disabled:opacity-50",
                      displayIcon ? "bg-muted" : "bg-tag-pink",
                    )}
                  >
                    {displayIcon ? (
                      <span className="text-xl leading-none">
                        <ProjectIconGlyph icon={displayIcon} />
                      </span>
                    ) : (
                      <SmilePlusIcon className="size-4 text-brand-accent" />
                    )}
                  </button>
                </PopoverTrigger>
                <PopoverContent
                  align="start"
                  // Publish the collision-aware available viewport height (Radix
                  // exposes it as a CSS var), less the optional "Remove icon"
                  // header and capped at the picker's natural size, so the
                  // .emoji-picker-popover rule in index.css shrinks emoji-mart to
                  // fit — it then scrolls its grid internally (nav + search
                  // pinned) instead of clipping on short screens.
                  collisionPadding={8}
                  style={
                    {
                      "--emoji-picker-height": `min(420px, calc(var(--radix-popover-content-available-height) - ${displayIcon ? "38px" : "0px"}))`,
                    } as CSSProperties
                  }
                  className="emoji-picker-popover flex max-h-[var(--radix-popover-content-available-height)] w-auto flex-col overflow-hidden p-0"
                  // The rename Dialog's scroll lock (react-remove-scroll)
                  // preventDefaults wheel events over the picker — it can't see
                  // emoji-mart's scroll region inside shadow DOM. Stop the wheel
                  // from reaching the document-level lock so the grid scrolls.
                  onWheel={(e) => e.stopPropagation()}
                  // Nested in the rename Dialog, emoji-mart's own focus handling
                  // swallows Radix's default outside-pointer dismissal, so a
                  // click elsewhere in the modal wouldn't close the picker.
                  // Close it explicitly on any outside interaction.
                >
                  {displayIcon ? (
                    <div className="shrink-0 border-b p-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="w-full justify-start"
                        data-testid="rename-project-remove-icon"
                        onClick={() => {
                          setPendingIcon(null);
                          setEmojiOpen(false);
                        }}
                      >
                        <Trash2Icon className="size-3.5" />
                        Remove icon
                      </Button>
                    </div>
                  ) : null}
                  <ProjectIconPicker
                    onSelect={(native) => {
                      setPendingIcon(native);
                      setEmojiOpen(false);
                    }}
                  />
                </PopoverContent>
              </Popover>
              <input
                ref={renameInputRef}
                className="w-full bg-transparent px-3 py-2 text-ui outline-none"
                value={renameValue}
                onChange={(e) => setRenameValue(e.target.value)}
              />
            </div>
            {iconConfigError && (
              <p className="text-ui text-destructive" role="alert">
                Couldn&apos;t load this project&apos;s icon settings. You can still rename it;
                changing the icon is unavailable until this loads.
              </p>
            )}
            {(renameProject.isError || updateConfig.isError) && (
              <p className="text-ui text-destructive" role="alert">
                {archivedNameConflict
                  ? "An archived project has this name."
                  : ((renameProject.error ?? updateConfig.error) as Error).message}
                {archivedNameMatch && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="ml-2"
                    onClick={() =>
                      void restoreProjectWithNotice(
                        archivedNameMatch.id,
                        archivedNameMatch.name,
                        queryClient,
                      ).then(() => setRenameOpen(false))
                    }
                  >
                    Restore project
                  </Button>
                )}
              </p>
            )}
            <DialogFooter className="border-t-0 bg-transparent">
              <Button
                type="button"
                variant="ghost"
                onClick={() => setRenameOpen(false)}
                disabled={renameProject.isPending || updateConfig.isPending}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                data-testid="rename-project-confirm"
                loading={renameProject.isPending || updateConfig.isPending}
                disabled={renameValue.trim() === ""}
                componentId="sidebar.project.rename"
              >
                Confirm
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      {/* Mount the settings dialog only while open — like the row share modal,
          it runs a full hook tree even when closed. */}
      {settingsOpen && (
        <ProjectSettingsDialog
          open={settingsOpen}
          onOpenChange={(o) => {
            setSettingsOpen(o);
            if (!o) setMenuOpen(false);
          }}
          projectId={projectId}
          projectName={projectName}
          onArchive={() => {
            setSettingsOpen(false);
            setArchiveOpen(true);
          }}
        />
      )}
      {projectId && (
        <ArchiveProjectDialog
          projectId={projectId}
          projectName={projectName}
          open={archiveOpen}
          onOpenChange={setArchiveOpen}
        />
      )}
      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          if (!deleteProject.isPending) setDeleteOpen(open);
        }}
      >
        <DialogContent onClick={(e) => e.stopPropagation()}>
          <DialogHeader>
            <DialogTitle>Delete project?</DialogTitle>
            {deleteDescription()}
          </DialogHeader>
          {deleteProject.isError && (
            <p className="text-ui text-destructive" role="alert">
              {deleteProject.error instanceof Error
                ? deleteProject.error.message
                : "Project deletion failed. Try again to continue."}
            </p>
          )}
          {deleteTicketsRemaining !== null && (
            <p role="status">
              {deleteTicketsRemaining >= 5000 ? "5,000+" : deleteTicketsRemaining} tickets remaining
            </p>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={deleteProject.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              loading={deleteProject.isPending}
              onClick={() => {
                setDeleteTicketsRemaining(null);
                deleteProject.mutate(
                  {
                    id: projectId,
                    name: projectName,
                    ...(deleteRunningCount !== null ? { stopRunning: true } : {}),
                    ...(deleteTicketCount !== null
                      ? { deleteTickets: true, onTicketProgress: setDeleteTicketsRemaining }
                      : {}),
                  },
                  {
                    onSuccess: (result) => {
                      if (result.status === "needs_running_confirmation") {
                        setDeleteRunningCount(result.runningCount);
                        return;
                      }
                      if (result.status === "needs_ticket_confirmation") {
                        setDeleteTicketCount(result.ticketCount);
                        return;
                      }
                      setDeleteOpen(false);
                      setMenuOpen(false);
                      onDeleted?.();
                    },
                  },
                );
              }}
            >
              {deleteConfirmLabel()}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );

  return { actions, dialogs };
}

function ProjectFolderMenu({
  projectName,
  projectId,
  onNavigate,
  onSelectTarget,
  actions,
}: {
  projectName: string;
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  onSelectTarget: () => void;
  actions: ProjectFolderMenuActions;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label={`Project actions for ${projectName}`}
          data-testid="project-actions"
          className="text-muted-foreground"
          onClick={(e) => e.stopPropagation()}
        >
          <MoreHorizontalIcon className="size-3.5" data-icon-size="14" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="min-w-40"
        onCloseAutoFocus={actions.onCloseAutoFocus}
      >
        <ProjectFolderMenuItems
          components={dropdownBundle}
          hideNewSessionOnDesktop
          projectName={projectName}
          projectId={projectId}
          onNavigate={onNavigate}
          onSelectTarget={onSelectTarget}
          actions={actions}
        />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function NestPickerMenu({
  components: C,
  conversation,
  close,
}: {
  components: MenuComponents;
  conversation: Conversation;
  close: () => void;
}) {
  const nests = useContext(NestMoveContext)!;
  const viewerId = useContext(ViewerIdContext);
  const [search, setSearch] = useState("");
  const query = useDebouncedValue(search.trim(), 300);
  const result = useSessionSearch(query, "title", {
    enabled: nests.canJoin,
    includeArchived: false,
    limit: 20,
  });
  const destinations = nests.canJoin
    ? nestDestinations({
        conversation,
        loaded: nests.destinations,
        searchHits:
          query === search.trim() ? (result.data?.pages.flatMap((p) => p.data) ?? []) : [],
        search,
        viewerId,
      })
    : [];
  const select = (destination: Conversation | null) => {
    nests.move(conversation.id, destination);
    close();
  };
  return (
    <>
      <div className="flex items-center gap-2 border-b px-2 py-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <input
          aria-label="Search nests"
          placeholder="Search nests"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onKeyDown={(event) => event.stopPropagation()}
          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
        />
      </div>
      <div className="max-h-48 overflow-y-auto">
        {destinations.map((row) => (
          <C.Item
            key={row.family!.id}
            disabled={nests.saving}
            textValue={nestLabel(row)}
            onSelect={() => select(row)}
          >
            <GitBranchIcon className="size-3.5" />
            {nestLabel(row)}
          </C.Item>
        ))}
        {!destinations.length && !result.isFetching && query === search.trim() && (
          <p className="px-2 py-2 text-sm text-muted-foreground">No other nests</p>
        )}
        {result.isFetching && <p className="px-2 py-2 text-sm text-muted-foreground">Searching…</p>}
        {(result.hasNextPage || result.isError) && (
          <C.Item
            onSelect={(event) => {
              event.preventDefault();
              void (result.isError ? result.refetch() : result.fetchNextPage());
            }}
          >
            {result.isError ? "Retry" : "Show more"}
          </C.Item>
        )}
      </div>
      {conversation.family && (
        <div className="border-t pt-1">
          <C.Item disabled={nests.saving} onSelect={() => select(null)}>
            Remove from nest
          </C.Item>
        </div>
      )}
    </>
  );
}

// ── ProjectPickerMenu ─────────────────────────────────────────────────────────

/**
 * Project picker rendered as the body of a {@link DropdownMenuSubContent}.
 *
 * Lives inside the kebab menu's submenu flyout rather than a separate popover —
 * that avoids the open/dismiss race that made a standalone popover flash open
 * and vanish. The search / new-project inputs stop key events from bubbling so
 * the menu's built-in typeahead and arrow-key navigation don't hijack typing.
 */
function ProjectPickerMenu({
  components: C,
  currentProject,
  onSelect,
}: {
  components: MenuComponents;
  currentProject: string | null;
  onSelect: (project: string) => void;
}) {
  const { data: projects = [] } = useProjects();
  const [search, setSearch] = useState("");

  const trimmed = search.trim();
  const filtered = projectsMatching(projects, search);
  // Offer create only when the typed name isn't already an exact project.
  const canCreate = canCreateProject(projects, search);
  const currentProjectIcon = projects.find((p) => p.name === currentProject)?.icon;

  // Keep keystrokes inside the inputs from reaching the menu's typeahead /
  // navigation handlers (which would otherwise steal letters and arrows).
  const swallowKeys = (e: KeyboardEvent<HTMLInputElement>) => e.stopPropagation();

  return (
    <>
      {/* Combobox-style search: a leading magnifier inside a borderless input,
          with a divider beneath separating it from the results. */}
      <div className="flex items-center gap-2 border-b px-2 py-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <input
          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Search or create project"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          onKeyDown={swallowKeys}
        />
      </div>
      <div className="max-h-48 overflow-y-auto">
        {filtered.map((p) => (
          <C.Item
            key={p.name}
            className="px-2 py-1"
            textValue={p.name}
            onSelect={() => onSelect(p.name)}
          >
            <ProjectRowIcon icon={p.icon} />
            <span className="flex-1 truncate text-left">{p.name}</span>
            {currentProject === p.name && (
              <CheckMarkIcon className="size-3.5 shrink-0 text-primary" />
            )}
          </C.Item>
        ))}
        {filtered.length === 0 && !canCreate && (
          <p className="px-2 py-1.5 text-sm text-muted-foreground">No projects yet.</p>
        )}
      </div>
      {canCreate && (
        <div className="border-t pt-1">
          <C.Item className="px-2 py-1" onSelect={() => onSelect(trimmed)}>
            <PlusIcon className="size-3.5 shrink-0 text-muted-foreground" />
            Create{" "}
            <span className="truncate rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {trimmed}
            </span>
          </C.Item>
        </div>
      )}
      {currentProject && (
        <div className="border-t pt-1">
          <C.Item
            className="px-2 py-1"
            textValue={`Remove from ${currentProject}`}
            onSelect={() => onSelect("")}
          >
            <ProjectRowIcon icon={currentProjectIcon} />
            Remove from{" "}
            <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {currentProject}
            </span>
          </C.Item>
        </div>
      )}
    </>
  );
}

function BulkActionBar({
  selectedIds,
  allConversations,
  onDeselectAll,
  onExit,
  onProjectAssigned,
}: {
  selectedIds: Set<string>;
  allConversations: Conversation[];
  onDeselectAll: () => void;
  onExit: () => void;
  onProjectAssigned?: (projectName: string) => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const quickPick = useQuickPickPaletteEnabled();
  const { conversationId: activeId } = useParams<{ conversationId: string }>();
  const bulkArchive = useBulkArchiveConversations();
  const archivePrompt = useArchivePrompt();
  const bulkDelete = useBulkDeleteConversations();
  const bulkMove = useBulkMoveToProject();
  const { data: projects = [] } = useProjects();
  const { viewerId } = useSidebarData();

  const selectedConversations = useMemo(
    () => allConversations.filter((c) => !c.provisional && selectedIds.has(c.id)),
    [allConversations, selectedIds],
  );

  // Subscribed so the read-state action below flips read↔unread the moment
  // the mirror is written (e.g. a background turn lighting a selected row's
  // dot while the bar is open). Computed per render — the selection is small.
  useUnseenTick();
  // Mirrors the row menu's read-state action (active-row suppression included).
  // Muted rows can be marked read but are never flagged unread.
  const unreadSelected = selectedConversations.filter(
    (c) =>
      isConversationUnseen(c.id, c.updated_at, c.status) &&
      (c.id !== activeId || isExplicitlyUnread(c.id)),
  );
  const flaggableSelected = selectedConversations.filter(canFlagUnread);

  const ownedSelected = useMemo(
    () => selectedConversations.filter((c) => isOwnedByViewer(c, viewerId)),
    [selectedConversations, viewerId],
  );
  // Selected sessions automations run from: those automations are deleted first.
  const serverInfo = useServerInfo();
  const automationSourceTaskIds = useMemo(
    () => ownedSelected.flatMap((c) => automationDeletedWith(serverInfo, c) ?? []),
    [ownedSelected, serverInfo],
  );
  const deleteSourceAutomations = useDeleteSourceAutomations();

  const archivedSelected = useMemo(
    () => ownedSelected.filter((c) => c.archived === true),
    [ownedSelected],
  );

  const nonArchivedSelected = useMemo(
    () => ownedSelected.filter((c) => c.archived !== true),
    [ownedSelected],
  );

  const allSelectedSameArchiveGroup =
    ownedSelected.length > 0 && (archivedSelected.length === 0 || nonArchivedSelected.length === 0);

  const count = selectedIds.size;
  const isBusy = bulkArchive.isPending || bulkDelete.isPending || bulkMove.isPending;

  // Delete acts only on owned rows, so surface that count on the control when it
  // differs from "N selected" — otherwise a mixed-ownership selection (reachable
  // in projects scope, where a folder can hold others' sessions) reads
  // "3 selected" while Delete hits fewer. Used for both the tooltip (visual) and
  // the aria-label (assistive tech). Archive needs no such hint: its gate
  // (`allSelectedSameArchiveGroup`) only enables it when every owned row shares
  // one archive state, and archived rows never appear in a selectable section.
  const deleteLabel =
    ownedSelected.length > 0 && ownedSelected.length !== count
      ? `Delete ${ownedSelected.length}`
      : "Delete";
  const deleteCommentsLine = bulkCommentsDeleteLine(
    ownedSelected.reduce((total, c) => total + (c.comments_count ?? 0), 0),
  );

  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [moveSearch, setMoveSearch] = useState("");
  const [moveMenuOpen, setMoveMenuOpen] = useState(false);
  const moveTooltip = useMenuGuardedTooltip(moveMenuOpen);
  // Worktree sessions among the selection each carry one local git branch
  // (git_branch); the delete modal lists them so each branch can be opted
  // into cleanup individually. `branchesToDelete` holds the session ids whose
  // branch the user ticked — default empty (opt-in, matching single-session
  // delete, since branch deletion is irreversible).
  const [branchesToDelete, setBranchesToDelete] = useState<Set<string>>(new Set());

  const worktreeSelected = useMemo(
    () => ownedSelected.filter((c) => c.git_branch),
    [ownedSelected],
  );
  const allBranchesSelected =
    worktreeSelected.length > 0 && worktreeSelected.every((c) => branchesToDelete.has(c.id));
  // Drives the header checkbox's indeterminate ([-]) state: some but not all
  // branches ticked.
  const someBranchesSelected =
    !allBranchesSelected && worktreeSelected.some((c) => branchesToDelete.has(c.id));

  function toggleBranch(id: string, checked: boolean) {
    setBranchesToDelete((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleAllBranches() {
    setBranchesToDelete(
      allBranchesSelected ? new Set() : new Set(worktreeSelected.map((c) => c.id)),
    );
  }

  const canMoveSelection =
    ownedSelected.length > 0 &&
    ownedSelected.every(
      (row) =>
        !isIndentedSibling(row) ||
        ownedSelected.some((other) => other.id === row.family?.representative_id),
    );

  function handleMoveToProject(project: string) {
    if (!canMoveSelection) return;
    const ids = ownedSelected.filter((row) => !isIndentedSibling(row)).map((c) => c.id);
    if (ids.length === 0) return;
    bulkMove.mutate(
      { ids, project },
      {
        onSuccess: () => {
          if (project) onProjectAssigned?.(project);
          onExit();
        },
      },
    );
  }

  // Read state is per-viewer (not ownership-gated, matching the row menu),
  // so both actions apply to every selected row. The store writes are
  // synchronous with a fire-and-forget server sync, so the bar can exit
  // immediately, matching the other bulk actions.
  function handleMarkRead() {
    for (const c of unreadSelected) markConversationRead(c.id, c.updated_at);
    onExit();
  }

  function handleMarkUnread() {
    for (const c of flaggableSelected) markConversationUnread(c.id, c.updated_at);
    onExit();
  }

  function handleArchive() {
    if (nonArchivedSelected.length === 0) return;
    const toArchive = nonArchivedSelected;
    archivePrompt.requestArchive(toArchive, (keepWorktreeIds, mode) =>
      archiveNow(toArchive, keepWorktreeIds, mode),
    );
  }

  function archiveNow(
    toArchive: Conversation[],
    keepWorktreeIds: ReadonlySet<string>,
    worktreeArchiveMode?: ArchiveWorktreeMode,
  ) {
    // The rows leave the sidebar optimistically (useBulkArchiveConversations
    // flips their cached `archived` flag in onMutate), so this bar unmounts
    // with the selection. Navigate and deselect NOW rather than in a
    // mutate-level callback — a callback on the unmounted observer never fires,
    // and it would carry a stale `activeId` that could jump the user off a
    // session they switched to meanwhile. Mirrors handleDelete.
    const leavingIds = toArchive.map((c) => c.id);
    // With quick_pick_palette, a sub-agent's view also leaves with its archived parent.
    const leavingWithOpenView = quickPick
      ? leavingSessionOfOpenView(queryClient, activeId, leavingIds)
      : leavingIds.find((id) => id === activeId);
    const leaving = toArchive.find((c) => c.id === leavingWithOpenView);
    if (leaving) {
      // New session, if nothing is left to open, starts in that session's project.
      navigateAfterArchiving({
        leavingIds,
        source: "bulk",
        navigate,
        newSessionPath: newSessionPathFor(queryClient, leaving),
        queryClient,
      });
    }
    onDeselectAll();
    bulkArchive.mutate({
      ids: toArchive.map((c) => c.id),
      archived: true,
      keepWorktreeIds,
      ...(worktreeArchiveMode ? { worktreeArchiveMode } : {}),
    });
    // Offer Undo for the whole batch. Fire now, before this bar unmounts with
    // the cleared selection; the toast is driven by module state + the
    // app-level Toaster, so it outlives this component.
    showArchiveUndoToast(queryClient, toArchive, navigate);
  }

  function handleUnarchive() {
    if (archivedSelected.length === 0) return;
    onDeselectAll();
    bulkArchive.mutate({ ids: archivedSelected.map((c) => c.id), archived: false });
  }

  async function handleDelete() {
    const ids = ownedSelected.map((c) => c.id);
    if (ids.length === 0) return;
    setConfirmDeleteOpen(false);
    // The rows leave the sidebar optimistically, so the selection is already
    // meaningless and the chat surface would be sitting on an id that's about
    // to 404. Both are settled here rather than in a mutate-level callback:
    // this bar unmounts with the selection, and callbacks on an unmounted
    // observer never fire. Deleting their automations first leaves the page itself.
    if (automationSourceTaskIds.length === 0) {
      if (activeId && ids.includes(activeId)) navigate("/", { replace: true });
    } else if (!(await deleteSourceAutomations(automationSourceTaskIds, ids))) {
      showToast("Couldn't delete every automation, so the sessions were kept");
      return;
    }
    onDeselectAll();
    bulkDelete.mutate({ ids, deleteBranchIds: branchesToDelete });
  }

  useBulkSessionPaletteCommands({
    facts: {
      selected: count,
      unread: unreadSelected.length,
      flaggable: flaggableSelected.length,
      owned: ownedSelected.length,
      ownedArchived: archivedSelected.length,
      canMove: canMoveSelection,
      busy: isBusy,
    },
    selection: selectedIds,
    projects: projects.map((project) => project.name),
    run: {
      "mark-read": handleMarkRead,
      "mark-unread": handleMarkUnread,
      archive: handleArchive,
      unarchive: handleUnarchive,
      delete: () => setConfirmDeleteOpen(true),
    },
    moveToProject: handleMoveToProject,
  });

  return (
    <>
      {archivePrompt.dialog}
      <div className="mt-1 mb-1 flex flex-col gap-1.5">
        <div className="flex items-center gap-2 rounded-lg border border-border bg-transparent p-1.5">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className="shrink-0"
                aria-label="Exit selection mode"
                data-testid="toggle-selection-mode"
                onClick={onExit}
              >
                <XIcon className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">Exit selection</TooltipContent>
          </Tooltip>
          <span className="sidebar-compact-text shrink-0 whitespace-nowrap font-medium">
            {count} selected
          </span>

          <div className="ml-auto flex items-center gap-0.5">
            {unreadSelected.length > 0 ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy}
                    onClick={handleMarkRead}
                    aria-label="Mark selected as read"
                    data-testid="bulk-mark-read"
                  >
                    <MailOpenIcon className="size-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Mark as read</TooltipContent>
              </Tooltip>
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy || flaggableSelected.length === 0}
                    onClick={handleMarkUnread}
                    aria-label="Mark selected as unread"
                    data-testid="bulk-mark-unread"
                  >
                    <MailIcon className="size-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Mark as unread</TooltipContent>
              </Tooltip>
            )}
            {!(allSelectedSameArchiveGroup && archivedSelected.length > 0) && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy || nonArchivedSelected.length === 0}
                    onClick={handleArchive}
                    aria-label="Archive selected"
                    data-testid="bulk-archive"
                  >
                    {bulkArchive.isPending ? (
                      <Loader2Icon className="size-3.5 animate-spin" />
                    ) : (
                      <ArchiveIcon className="size-3.5" />
                    )}
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Archive</TooltipContent>
              </Tooltip>
            )}
            {allSelectedSameArchiveGroup && archivedSelected.length > 0 && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy}
                    onClick={handleUnarchive}
                    aria-label="Unarchive selected"
                    data-testid="bulk-unarchive"
                  >
                    {bulkArchive.isPending ? (
                      <Loader2Icon className="size-3.5 animate-spin" />
                    ) : (
                      <ArchiveRestoreIcon className="size-3.5" />
                    )}
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Unarchive</TooltipContent>
              </Tooltip>
            )}
            <DropdownMenu
              onOpenChange={(open) => {
                setMoveMenuOpen(open);
                if (!open) setMoveSearch("");
              }}
            >
              <Tooltip
                disableHoverableContent
                open={moveTooltip.open}
                onOpenChange={moveTooltip.onOpenChange}
              >
                <TooltipTrigger asChild>
                  {/* Separate nodes keep the Radix tooltip and menu trigger states independent. */}
                  <span className="inline-flex shrink-0" {...moveTooltip.triggerProps}>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        disabled={isBusy || !canMoveSelection}
                        aria-label="Move to project"
                        data-testid="bulk-move-to-project"
                      >
                        {bulkMove.isPending ? (
                          <Loader2Icon className="size-3.5 animate-spin" />
                        ) : (
                          <FolderInputIcon className="size-3.5" />
                        )}
                      </Button>
                    </DropdownMenuTrigger>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom" data-noninteractive-tooltip>
                  Move to project
                </TooltipContent>
              </Tooltip>
              <DropdownMenuContent align="end" className="w-52">
                <div className="flex items-center gap-2 border-b px-2 py-1.5">
                  <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
                  <input
                    className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                    placeholder="Search projects"
                    value={moveSearch}
                    onChange={(e) => setMoveSearch(e.target.value)}
                    onKeyDown={(e) => e.stopPropagation()}
                  />
                </div>
                <div className="max-h-48 overflow-y-auto">
                  {(moveSearch
                    ? projects.filter((p) =>
                        p.name.toLowerCase().includes(moveSearch.toLowerCase()),
                      )
                    : projects
                  ).map((p) => (
                    <DropdownMenuItem
                      key={p.name}
                      className="px-2 py-1"
                      onSelect={() => handleMoveToProject(p.name)}
                    >
                      <span className="flex-1 truncate text-left">{p.name}</span>
                    </DropdownMenuItem>
                  ))}
                  {projects.length === 0 && (
                    <p className="px-2 py-1.5 text-sm text-muted-foreground">No projects yet.</p>
                  )}
                </div>
              </DropdownMenuContent>
            </DropdownMenu>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className={cn("shrink-0", ownedSelected.length > 0 && "text-destructive")}
                  disabled={isBusy || ownedSelected.length === 0}
                  onClick={() => setConfirmDeleteOpen(true)}
                  aria-label={deleteLabel}
                  data-testid="bulk-delete"
                >
                  {bulkDelete.isPending ? (
                    <Loader2Icon className="size-3.5 animate-spin" />
                  ) : (
                    <Trash2Icon className="size-3.5" />
                  )}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{deleteLabel}</TooltipContent>
            </Tooltip>
          </div>
        </div>

        {(bulkArchive.isError || bulkDelete.isError || bulkMove.isError) && (
          <p className="text-sm text-destructive" role="alert">
            Some actions failed. Retry or dismiss.
          </p>
        )}
      </div>

      <Dialog
        open={confirmDeleteOpen}
        onOpenChange={(open) => {
          setConfirmDeleteOpen(open);
          // Reset the branch selection on close so it doesn't carry over to
          // the next delete.
          if (!open) setBranchesToDelete(new Set());
        }}
      >
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>
              {automationSourceTaskIds.length > 0
                ? `Delete ${ownedSelected.length} ${ownedSelected.length === 1 ? "session" : "sessions"} and ${automationSourceTaskIds.length} ${automationSourceTaskIds.length === 1 ? "automation" : "automations"}?`
                : `Delete ${ownedSelected.length} session(s)?`}
            </DialogTitle>
            <DialogDescription>
              This will permanently delete the selected sessions and all their history. This cannot
              be undone.
            </DialogDescription>
          </DialogHeader>
          {deleteCommentsLine !== null && (
            <p className="text-sm text-muted-foreground">{deleteCommentsLine}</p>
          )}
          {automationSourceTaskIds.length > 0 && (
            <AutomationSourcesDeleteNotice
              taskIds={automationSourceTaskIds}
              onNavigate={() => {
                setConfirmDeleteOpen(false);
                setBranchesToDelete(new Set());
              }}
            />
          )}
          {worktreeSelected.length > 0 && (
            <div className="flex flex-col gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-3">
              <p className="text-sm text-muted-foreground">
                Optionally delete the local git branches for these worktree sessions. These actions
                are <span className="font-semibold text-destructive">irreversible</span>.
              </p>
              <div className="max-h-56 overflow-y-auto">
                <table className="w-full border-collapse text-left text-ui">
                  <thead>
                    <tr className="border-b border-destructive/20 text-sm text-muted-foreground">
                      <th scope="col" className="w-8 py-1.5 pr-2 font-medium">
                        <input
                          type="checkbox"
                          ref={(el) => {
                            if (el) el.indeterminate = someBranchesSelected;
                          }}
                          checked={allBranchesSelected}
                          onChange={toggleAllBranches}
                          aria-label="Select all branches"
                          data-testid="bulk-delete-branch-toggle-all"
                          className="mt-1 size-4 shrink-0 accent-destructive"
                        />
                      </th>
                      <th scope="col" className="py-1.5 pr-3 font-medium">
                        Branch
                      </th>
                      <th scope="col" className="py-1.5 font-medium">
                        Session
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {worktreeSelected.map((c) => (
                      <tr key={c.id} className="align-top">
                        <td className="py-2 pr-2">
                          <input
                            type="checkbox"
                            data-testid="bulk-delete-branch-checkbox"
                            checked={branchesToDelete.has(c.id)}
                            onChange={(e) => toggleBranch(c.id, e.target.checked)}
                            aria-label={`Delete branch ${c.git_branch}`}
                            className="mt-0.5 size-4 shrink-0 cursor-pointer accent-destructive"
                          />
                        </td>
                        <td className="py-2 pr-3">
                          <span className="flex items-start gap-1.5">
                            <GitBranchIcon className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
                            <span className="min-w-0">
                              <code className="break-all rounded bg-muted px-1 py-0.5 text-sm">
                                {c.git_branch}
                              </code>
                              {effectiveWorktree(c) !== null && (
                                <span
                                  data-testid="bulk-delete-branch-worktree-path"
                                  className="mt-0.5 block break-all font-mono text-xs text-muted-foreground"
                                >
                                  {effectiveWorktree(c)}
                                </span>
                              )}
                            </span>
                          </span>
                        </td>
                        <td className="py-2 text-sm text-muted-foreground">
                          <span className="line-clamp-2 break-all">
                            {conversationDisplayLabel(c)}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                setConfirmDeleteOpen(false);
                setBranchesToDelete(new Set());
              }}
              disabled={bulkDelete.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => void handleDelete()}
              disabled={bulkDelete.isPending}
            >
              Delete {ownedSelected.length} session(s)
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/**
 * Returns true on mobile viewports (below the `md` breakpoint). Used to
 * gate the auto-close-on-navigation behavior — on
 * mobile the sidebar is a full-screen overlay so dismissing on action
 * is what reveals the destination; on desktop the sidebar pushes content
 * aside and staying open is more useful.
 *
 * SSR-safe (returns false when window is undefined).
 */
export function isMobileViewport(): boolean {
  if (typeof window === "undefined") return false;
  return !isDesktopLayout();
}

// Project folders default to collapsed, so the persisted set is the EXPANDED
// names (empty by default = every project starts collapsed).
function readExpandedProjectSections(): string[] {
  return readStoredStringList(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY);
}

function writeExpandedProjectSections(names: string[]) {
  writeStoredStringList(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, names);
}

// Same contract as pins: corrupt storage means "back to defaults", never a
// broken sidebar.
function readStoredStringList(storageKey: string): string[] {
  if (typeof window === "undefined") return [];
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(storageKey) ?? "null");
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((value): value is string => typeof value === "string");
  } catch {
    return [];
  }
}

function writeStoredStringList(storageKey: string, values: readonly string[]) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(values));
  } catch {
    // Collapse state is a local navigation preference; losing it is fine.
  }
}
