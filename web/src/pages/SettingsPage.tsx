import { BrowserSection } from "./settings/browser/BrowserSection";
/**
 * Settings page (``/settings``).
 *
 * Renders into the AppShell chat outlet (see App.tsx) so the conversations
 * sidebar stays put when you enter settings — only the main area swaps to
 * this view. Inside, a section nav (left) drives a content panel (right),
 * modeled on a desktop-app settings window; a Back link
 * returns to the composer.
 *
 * Sections:
 *
 * - **General** — app-wide behavior preferences.
 * - **Appearance** — theme mode (System / Light / Dark), terminal theme,
 *   default transcript view, Workspace panel and tab defaults, and UI/code font
 *   controls.
 * - **Git** — Git behavior: the global "always use a random worktree" default
 *   and the default base branch pre-filled when naming a new worktree branch.
 * - **Keyboard shortcuts** — the full shortcuts reference, shown inline.
 * - **Account** — only when the accounts auth provider is active. Absorbs
 *   the old sidebar AccountMenu: signed-in identity, change password, and
 *   sign out.
 * - **Members** / **Policies** / **Global instructions** / **Sharing** —
 *   admin-only, server-wide management surfaces rendered as settings
 *   sub-categories (Members and Policies were previously standalone
 *   `/members` and `/policies` pages linked from Account) so entering them
 *   stays inside settings — the sidebar keeps the section nav instead of
 *   snapping back to the conversation list.
 * - **Archived sessions** — archived sessions, moved out of the sidebar
 *   list. Not clickable; each row reveals Delete / Unarchive on hover, and
 *   Unarchive opens the restored session.
 */

import {
  ChatReserveWidthSetting,
  RememberedPanelWidthsSetting,
} from "@/components/ChatReserveWidthSetting";
import { PromptSnippetsSettings } from "@/components/PromptSnippetsSettings";
import {
  getPanelSizePreferencesSnapshot,
  resetInlinePanelWidths,
  subscribePanelSizePreferences,
  writePanelSizePreference,
  writeWideLayoutSetting,
} from "@/lib/panelSizePreferences";
import { interfaceText } from "@/lib/interfaceText";
import { toast } from "sonner";
import {
  type ComponentType,
  lazy,
  type CSSProperties,
  type ReactNode,
  Suspense,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { PickerShell } from "@/components/PickerShell";
import { SelectionList } from "@/components/SelectionList";
import { restoreProjectWithNotice } from "@/components/ArchiveProjectDialog";
import { listArchivedProjectPage, listProjects, type Project } from "@/lib/projectsApi";
import { SettingsPager } from "@/components/SettingsPager";
import { SETTINGS_PAGE_SIZE } from "@/lib/settingsPagination";
import { useSettingsPageCursor } from "@/hooks/useSettingsPageCursor";
import { ApiError } from "@/lib/sessionsApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { paneCornersSetting } from "@/shell/settingsCommands";
import { usePaneCorners } from "@/shell/useFloatingPanes";
import { useViewerId } from "@/hooks/useViewerId";
import { useComments } from "@/hooks/useComments";
import { bulkCommentsDeleteLine, unhandledCommentsDeleteLine } from "@/lib/comments";
import { useProactiveAgentSettings } from "@/hooks/useProactiveAgentSettings";
import {
  ArchiveRestoreIcon,
  AlertTriangleIcon,
  BotIcon,
  CheckIcon,
  ClockIcon,
  DownloadIcon,
  FileDiffIcon,
  FilesIcon,
  GitPullRequestIcon,
  KeyRoundIcon,
  LockIcon,
  ListChecksIcon,
  Loader2Icon,
  LogOutIcon,
  EyeIcon,
  EyeOffIcon,
  FoldVerticalIcon,
  MessagesSquareIcon,
  MinusIcon,
  PanelRightCloseIcon,
  PanelRightIcon,
  PinIcon,
  PlusIcon,
  SquareCheckIcon,
  SquareIcon,
  TerminalIcon,
  Trash2Icon,
  UnlockIcon,
  UploadIcon,
  UserCogIcon,
} from "lucide-react";
import { useTheme } from "next-themes";
import { PageScroll } from "@/components/PageScroll";
import {
  ArchiveLibraryToolbar,
  buildArchiveConversationFilters,
  type ArchiveFilterOption,
  type ArchiveLibraryViewState,
} from "@/components/archive/ArchiveLibraryToolbar";
import { ArchiveTranscriptViewer } from "@/components/archive/ArchiveTranscriptViewer";
import { nativeCodingAgentForAgentName } from "@/lib/nativeCodingAgents";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import { ProactiveAgentSettingControl } from "@/components/ProactiveAgentSettingControl";
import { LOCAL_CLI_ENTRY } from "@/pages/settings/search/catalog/cli";
import {
  CHECK_FOR_UPDATES_ENTRY,
  INSTALL_UPDATES_ON_QUIT_ENTRY,
  UPDATE_MODE_ENTRY,
  UPDATE_MODE_LABELS,
} from "@/pages/settings/search/catalog/updates";
import {
  SettingsEntryLabel,
  SettingsItem,
  useSettingsNavigationClock,
} from "@/pages/settings/search/SettingsItem";
import {
  parseSettingsHash,
  settingsControlId,
  settingsControlProps,
  settingsFileInputProps,
  settingsDescriptionId,
  settingsLabelId,
} from "@/pages/settings/search/settingsControl";
import {
  ARCHIVED_RETENTION_OPTIONS,
  ARCHIVED_ITEMS_ENTRY,
  ARCHIVED_SESSIONS_ENTRY,
  ARCHIVE_LIST_DIVIDER_ENTRY,
  ARCHIVE_TRANSCRIPT_ENTRY,
} from "@/pages/settings/search/catalog/archived";
import {
  SettingsDataRegion,
  SettingsOwner,
  useSettingsOwnership,
  settingsOverlayProps,
  settingsRowOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  ADMIN_VIEW_ENTRY,
  ADVANCE_AFTER_SEND_ENTRY,
  ALWAYS_STEER_ENTRY,
  APPROVAL_TIMEOUT_ENTRY,
  AUTO_REVIEWER_ENTRY,
  BACKGROUND_SESSION_TITLES_ENTRY,
  CARD_FOLD_ENTRY,
  CHILD_SESSIONS_ENTRY,
  CLEAR_BROWSER_DRAFTS_ENTRY,
  CONTEXT_LIMITS_ENTRY,
  FILE_LINK_ACCESS_ENTRY,
  GENERAL_JUMP_LINKS_ENTRY,
  GENERAL_SETTINGS,
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY,
  KEEP_WARM_ENTRY,
  OPEN_AT_LATEST_ENTRY,
  OPEN_IN_DESKTOP_APP_ENTRY,
  OPEN_SUBAGENTS_IN_PANEL_ENTRY,
  PARENT_SESSIONS_ENTRY,
  PROACTIVE_AGENT_ENTRY,
  PROJECT_KANBAN_BOARD_ENTRY,
  QUOTA_RECOVERY_ENTRY,
  SEND_VIEWING_MARKER_ENTRY,
  SESSION_CHOICE_ENTRY,
  SESSION_PEER_REACH_ENTRY,
  SOUND_ALERTS_ENTRY,
  STANDING_APPROVAL_DEFAULTS_ENTRY,
  SUBMIT_WITH_MOD_ENTER_ENTRY,
  TASK_BOARD_ORGANIZER_ENTRY,
  TERMINAL_CLIPBOARD_ENTRY,
  VOICE_INPUT_ENTRY,
} from "@/pages/settings/search/catalog/general";
import type { SettingsEntry } from "@/pages/settings/search/catalog/types";
import {
  useViewingMarkerMode,
  writeViewingMarkerMode,
  type ViewingMarkerMode,
} from "@/lib/fileBrowserPreferences";
import {
  APPEARANCE_DATA_ENTRY,
  CHAT_MINIMUM_WIDTH_ENTRY,
  CODE_FONT_FAMILY_ENTRY,
  CODE_FONT_SIZE_ENTRY,
  CODE_FONT_WEIGHT_ENTRY,
  COLOR_THEME_ENTRY,
  GOAL_MARKERS_ENTRY,
  HOST_COLORS_ENTRY,
  MOBILE_TITLE_ENTRY,
  PEER_SESSION_MESSAGES_ENTRY,
  SHOW_FINAL_ANSWER_ENTRY,
  PANE_CORNERS_ENTRY,
  COLLAPSE_SIDEBAR_FOR_WIDE_CONTENT_ENTRY,
  WIDE_PANEL_DRAG_ENTRY,
  REMEMBERED_PANEL_WIDTHS_ENTRY,
  REMEMBER_WORKSPACE_TAB_ENTRY,
  TERMINAL_THEME_ENTRY,
  THEME_MODE_ENTRY,
  TRANSCRIPT_VIEW_DEFAULT_ENTRY,
  DEFAULT_WORKSPACE_TAB_ENTRY,
  PROJECT_FOLDER_PAGINATION_ENTRY,
  SESSION_ROW_QUICK_ACTIONS_ENTRY,
  UI_FONT_FAMILY_ENTRY,
  UI_FONT_SIZE_ENTRY,
  WORKSPACE_PANEL_DEFAULT_ENTRY,
  WORKSPACE_TABS_ENTRY,
} from "@/pages/settings/search/catalog/appearance";
import { MCP_SERVICES_ENTRY } from "@/pages/settings/search/catalog/mcp";
import {
  ACCOUNT_PASSWORD_ENTRY,
  ACCOUNT_SIGN_OUT_ENTRY,
} from "@/pages/settings/search/catalog/account";
import {
  ALWAYS_USE_WORKTREE_ENTRY,
  DEFAULT_BASE_BRANCH_ENTRY,
  DELETE_WORKTREES_ON_ARCHIVE_ENTRY,
  WORKTREE_LOCATION_ENTRY,
} from "@/pages/settings/search/catalog/git";
import {
  DATABRICKS_CONNECTION_ENTRY,
  GITHUB_CONNECTION_ENTRY,
} from "@/pages/settings/search/catalog/integrations";
import { SessionTitleInstructionsControl } from "@/components/SessionTitleInstructionsControl";
import { ModelProvidersSection } from "@/pages/settings/ModelProvidersSection";
import { VoiceInputSettings } from "@/components/VoiceInputSettings";
import { PermissionReviewerSettings } from "@/components/PermissionReviewerSettings";
import { McpRegistryConnections } from "@/components/McpRegistry";
import { BlindSecretSourcesSection } from "./settings/BlindSecretSourcesSection";
import { ThemeColorPicker } from "@/components/theme/ThemeColorPicker";
import { CardRadioGroup } from "@/components/theme/CardRadioGroup";
import { IconSegmentedControl } from "@/components/theme/IconSegmentedControl";
import { PaletteChip, PaletteSwatchPreview } from "@/components/theme/AppearancePreviews";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Switch } from "@/components/ui/switch";
import { Segmented } from "@/components/ui/segmented";
import { BrowserAgentToolsSettingsGroup } from "@/components/BrowserPane/agentTools/BrowserAgentToolsSettingsGroup";
import { TrustedRemoteHostsSettingsGroup } from "@/components/BrowserPane/agentTools/TrustedRemoteHostsSettingsGroup";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { ALT_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { KeyboardShortcutEditor } from "@/components/KeyboardShortcutEditor";
import { ApprovalTimeoutSettings } from "@/components/ApprovalTimeoutSettings";
import { CardFoldSettings } from "@/components/CardFoldSettings";
import { StandingApprovalDefaults } from "@/components/StandingApprovalDefaults";
import { ArtifactSharingSettings } from "@/components/ArtifactSharingSettings";
import { ContextUsageSettings } from "@/components/ContextUsageSettings";
import { KeepWarmSettings } from "@/components/KeepWarmSettings";
import { SettingRow } from "@/components/SettingsFields";
import { ChildSessionsPanel } from "@/pages/instructions/ChildSessionsPanel";
import { SessionChoiceSettings } from "@/pages/settings/sessionChoice/SessionChoiceSettings";
import { HostColorsSettings, SessionCollabSettings } from "@/components/SessionCollabSettings";
import { SoundAlertSettings } from "@/components/SoundAlertSettings";
import {
  AdvanceAfterSendSetting,
  MobileSessionTitleSetting,
  GoalMarkersSetting,
  OpenAtLatestSetting,
} from "@/components/SessionNavigationSettings";
import { useContextIndicatorMode } from "@/hooks/useContextIndicatorMode";
import {
  CONTEXT_INDICATOR_DEFAULT,
  writeContextIndicatorMode,
} from "@/lib/contextIndicatorPreferences";
import {
  readSessionNavigationPreferences,
  writeSessionNavigationPreferences,
} from "@/lib/sessionNavigationPreferences";
import { changePassword, signOutOfBrowserSession } from "@/lib/accountsApi";
import { useBrowserDraftScope } from "@/lib/browserDrafts";
import { clearCurrentBrowserDrafts } from "@/lib/sessionDrafts";
import {
  beginGithubConnect,
  disconnectGithub,
  fetchGithubStatus,
  type GithubConnectionStatus,
} from "@/lib/githubIntegration";
import {
  beginDatabricksConnect,
  disconnectDatabricks,
  fetchDatabricksStatus,
  type DatabricksConnectionStatus,
} from "@/lib/databricksIntegration";
import {
  authenticatedFetch,
  getCurrentIsAdmin,
  getCurrentUserId,
  resolveIdentity,
  subscribeIdentity,
} from "@/lib/identity";
import { useAdminViewSwitchShown } from "@/hooks/useAdminViewSwitchShown";
import { coldSessionRoute } from "@/lib/sessionArchiveApi";
import { isAdminViewEnabled, setAdminViewEnabled } from "@/lib/adminView";
import { UsageTelemetrySetting } from "./settings/UsageTelemetrySetting";
import { archiveDateRangeBounds } from "@/lib/archiveDateRange";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  usageBoardAvailable,
  taskBoardAvailable,
  taskBoardDigestAvailable,
  isFeatureEnabled,
} from "@/lib/capabilities";
import { TaskBoardSettings, TaskBoardSourceSettings } from "@/pages/taskBoard/TaskBoardSettings";
import { PersonalAttentionSettingsSection } from "@/pages/taskBoard/TaskAttentionSettings";
import { TestNoticeSettings } from "@/pages/taskBoard/TestNoticeSettings";
import { t as taskBoardText } from "@/pages/taskBoard/taskBoardText";
import { t as usageText } from "@/pages/usageBoard/usageText";
import { ParentSessionsSettings } from "@/components/ParentSessionsSettings";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { useOmnigentAnalytics, useOmnigentPageView } from "@/lib/analytics";
import {
  type Conversation,
  ARCHIVE_LOCK_LABEL_KEY,
  type ArchivedDateField,
  invalidateProjectArchiveQueries,
  useArchiveConversation,
  useArchiveLockConversation,
  useArchivedConversations,
  useArchivedSessionFacets,
  useBulkArchiveConversations,
  useBulkArchiveLockConversations,
  useBulkDeleteConversations,
  useProjects,
  useDeleteProject,
  useStopAndDeleteConversation,
} from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useResizableColumn } from "@/hooks/useResizableColumn";
import { conversationDisplayLabel } from "@/shell/sidebarNav";
import { Link, useLocation, useNavigate } from "@/lib/routing";
import {
  readInheritLastRightRailTab,
  writeInheritLastRightRailTab,
} from "@/lib/sessionWorkspaceState";
import {
  sessionCollabAvailable,
  settingsLegacyDestination,
  useSettingsRoute,
} from "@/shell/settingsNav";
import { ImportSessionsPanel } from "@/shell/ImportSessionsPanel";
import { isThemeMode, normalizeThemeMode, type ThemeMode } from "@/components/theme/themeMode";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import {
  applyDesktopUiFontSize,
  applyStoredUiFontSize,
  applyUiFontFamily,
  clampUiFontSizePx,
  readAppliedUiFontSizePx,
  readUiFontFamily,
  UI_FONT_FAMILY_DEFAULT,
  UI_FONT_SIZE_MAX,
  UI_FONT_SIZE_MIN,
  UI_FONT_SIZE_MOBILE_QUERY,
  UI_FONT_SIZE_STEP,
  writeUiFontFamily,
  writeUiFontSizePx,
} from "@/lib/uiFontPreferences";
import {
  clampCodeFontSizePx,
  CODE_FONT_FAMILY_DEFAULT,
  CODE_FONT_SIZE_DEFAULT,
  CODE_FONT_SIZE_MAX,
  CODE_FONT_SIZE_MIN,
  CODE_FONT_SIZE_STEP,
  CODE_FONT_WEIGHT_DEFAULT,
  CODE_FONT_WEIGHT_HEAVIER,
  CODE_FONT_WEIGHT_NORMAL,
  readCodeFontFamily,
  readCodeFontSizePx,
  readCodeFontWeight,
  writeCodeFontFamily,
  writeCodeFontSizePx,
  writeCodeFontWeight,
} from "@/lib/codeFontPreferences";
import {
  CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
  DEFAULT_CODE_BLOCK_WORD_WRAP,
  writeCodeBlockWordWrap,
} from "@/lib/codeWrapPreferences";
import {
  TERMINAL_THEME_DEFAULT,
  writeTerminalThemeMode,
  type TerminalThemeMode,
} from "@/lib/terminalThemePreferences";
import {
  canRememberTerminalClipboardPreference,
  readTerminalClipboardPreference,
  subscribeTerminalClipboardPreference,
  writeTerminalClipboardPreference,
  type TerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import {
  readWorkspacePanelDefault,
  WORKSPACE_PANEL_DEFAULT,
  writeWidenWorkspaceForContent,
  writeWorkspacePanelDefault,
  type WorkspacePanelDefault,
} from "@/lib/workspacePanelPreferences";
import {
  readTranscriptViewDefault,
  TRANSCRIPT_VIEW_DEFAULT,
  writeTranscriptViewDefault,
  type TranscriptViewDefault,
} from "@/lib/transcriptViewPreferences";
import {
  DEFAULT_PEER_SESSION_MESSAGE_DISPLAY,
  usePeerSessionMessageDisplay,
  writePeerSessionMessageDisplay,
  type PeerSessionMessageDisplay,
} from "@/lib/peerSessionMessagePreferences";
import {
  DEFAULT_FOLD_ASSISTANT_NARRATION,
  FOLD_ASSISTANT_NARRATION_STORAGE_KEY,
  useFoldAssistantNarration,
  writeFoldAssistantNarration,
} from "@/lib/foldNarrationPreferences";
import {
  DEFAULT_PROJECT_FOLDER_COLLAPSE,
  parseProjectFolderPageSize,
  PROJECT_FOLDER_COLLAPSE_STORAGE_KEY,
  PROJECT_FOLDER_PAGE_SIZE,
  PROJECT_FOLDER_PAGE_SIZE_MAX,
  PROJECT_FOLDER_PAGE_SIZE_MIN,
  PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY,
  useProjectFolderCollapse,
  useProjectFolderPageSize,
  writeProjectFolderCollapse,
  writeProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import {
  DEFAULT_SESSION_ROW_QUICK_ACTIONS,
  SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
  useSessionRowQuickActions,
  writeSessionRowQuickActions,
} from "@/lib/sessionRowQuickActionsPreferences";
import {
  DEFAULT_WORKSPACE_TAB,
  defaultWorkspaceTabs,
  PINNED_WORKSPACE_TABS_STORAGE_KEY,
  readDefaultWorkspaceTab,
  readPinnedWorkspaceTabs,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
  type DefaultWorkspaceTab,
} from "@/lib/workspaceTabPreferences";
import { readDefaultBaseBranch, writeDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { useAlwaysSteer, writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import {
  THEME_MODE_OPTIONS,
  TERMINAL_THEME_OPTIONS,
  themeModeLabel,
} from "@/components/theme/themeModeOptions";
import { useTerminalThemeMode } from "@/components/theme/useTerminalIsDark";
import {
  readOpenSubagentsInPanel,
  writeOpenSubagentsInPanel,
} from "@/lib/subagentPanelPreferences";
import {
  useHoldNotificationsForBackgroundWork,
  writeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import {
  useProjectKanbanBoardPreference,
  writeProjectKanbanBoard,
} from "@/lib/projectKanbanPreferences";
import {
  readSubmitWithModEnter,
  writeSubmitWithModEnter,
} from "@/lib/composerSendShortcutPreferences";
import { useAlwaysUseWorktree, writeAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  fetchWorktreePathTemplate,
  saveWorktreePathTemplate,
} from "@/lib/worktreeLocationPreference";
import {
  DEFAULT_REBUILDABLE_PATHS,
  useArchiveWorktreePreference,
} from "@/lib/archiveWorktreePreferences";
import { ArchiveWorktreeTierChoices } from "@/components/ArchiveWorktreeTierChoices";
import {
  archivedAtSeconds,
  readRetentionDays,
  writeRetentionDays,
} from "@/lib/retentionPreferences";
import {
  HIDDEN_PICKER_AGENTS_STORAGE_KEY,
  notifyHiddenPickerAgentsChanged,
} from "@/lib/pickerEntryVisibility";
import {
  DEFAULT_PALETTE,
  isThemeSelection,
  PALETTES,
  type ThemeSelection,
} from "@/lib/themePalette";
import {
  commitThemePalette,
  reloadThemePalette,
  useThemePaletteSelection,
} from "@/store/themePalette";
import {
  applyCustomTheme,
  createCustomThemeFromPalette,
  customThemeSwatches,
  DEFAULT_CUSTOM_THEME,
  readCustomTheme,
  type CustomTheme,
  writeCustomTheme,
} from "@/lib/customTheme";
import { useHostTheme, useIsEmbedded } from "@/lib/embedded";
import { getOmnigentThemeSettingsUrl } from "@/lib/host";
import {
  applyImportedSettings,
  collectSettings,
  downloadSettings,
  readSettingsFile,
} from "@/lib/settingsPortability";
import {
  type CliStatus,
  getCliStatus,
  isElectronShell,
  resetCliPath,
  supportsGlobalShortcut,
  supportsWidenWindowForRightSidebar,
  type UpdateConfig,
  type UpdateMode,
  updateBridge,
} from "@/lib/nativeBridge";
import {
  desktopAppHandoffSupported,
  readOpenInDesktopApp,
  writeOpenInDesktopApp,
} from "@/lib/desktopAppHandoff";
import { PROACTIVE_AGENT_DISPLAY_NAME } from "@/lib/proactiveInbox";
import { cn } from "@/lib/utils";
import {
  readBackgroundSessionTitlesEnabled,
  writeBackgroundSessionTitlesEnabled,
} from "@/lib/backgroundSessionTitlesPreferences";
import { SettingsAgentsSection } from "./settings/SettingsAgentsSection";
import { SettingsSkillsSection } from "./settings/SettingsSkillsSection";
import { ApiKeysSettings } from "@/components/ApiKeysSettings";
import { ConnectedAppsSettings } from "@/components/ConnectedAppsSettings";
import { PickerVisibilitySetting } from "./settings/PickerVisibilitySetting";
import { GlobalShortcutControl } from "./settings/GlobalShortcutControl";
import { WidenWindowForRightSidebarControl } from "./settings/WidenWindowForRightSidebarControl";

// Admin-only management surfaces, rendered as the Members / Policies / Global
// instructions / Sharing settings sub-categories. Visible to admins in all
// modes (accounts, OIDC, single-user). Lazy-loaded to keep the settings chunk
// small.
const MembersPage = lazy(() =>
  import("@/pages/MembersPage").then((m) => ({ default: m.MembersPage })),
);
const PoliciesPage = lazy(() =>
  import("@/pages/PoliciesPage").then((m) => ({ default: m.PoliciesPage })),
);
const InstructionsPage = lazy(() =>
  import("@/pages/InstructionsPage").then((m) => ({
    default: m.InstructionsPage,
  })),
);
const SharingPage = lazy(() =>
  import("@/pages/SharingPage").then((m) => ({ default: m.SharingPage })),
);
// The Usage board's settings group is part of the board's own chunk.
const UsageBoardSettingsLazy = lazy(() =>
  import("@/pages/usageBoard").then((m) => ({ default: m.UsageBoardSettings })),
);
const AdminGeneralPage = lazy(() =>
  import("@/pages/AdminGeneralPage").then((m) => ({ default: m.AdminGeneralPage })),
);
const ColdArchivePage = lazy(() =>
  import("@/pages/ColdArchivePage").then((m) => ({ default: m.ColdArchivePage })),
);

/**
 * Settings content panel. The section nav lives in the sidebar card
 * (SettingsSidebarBody); this renders only the selected section into the
 * AppShell main outlet. The active section is read from the URL so the two
 * stay in sync. PageScroll handles clearing the shell's absolute header and
 * the iOS native bars, matching the Inbox / Members pages.
 */
export function SettingsPage() {
  const info = useServerInfo();
  const location = useLocation();
  useSettingsNavigationClock();
  const navigate = useNavigate();
  // A login session exists (accounts OR OIDC) when the server advertises a
  // login_url; gates the Account section so SSO users get it too.
  const hasAuthSession = info !== "loading" && info.login_url !== null;
  const { section } = useSettingsRoute();
  const showAdminView = useAdminViewSwitchShown();
  useEffect(() => {
    // Bookmarks from before General was split still include control parts and search state.
    const target = parseSettingsHash(location.hash);
    if (
      section === "general" &&
      target &&
      (target.id !== "session-collab" || sessionCollabAvailable(info)) &&
      (target.id !== SESSION_PEER_REACH_ENTRY.id || sessionCollabAvailable(info)) &&
      (target.id !== "admin-view" || showAdminView)
    ) {
      const moved =
        target.id === "child-idle" || target.id === "session-collab"
          ? "sessions"
          : GENERAL_SETTINGS.find((entry) => entry.id === target.id)?.section;
      if (moved && moved !== "general") {
        const base = location.pathname.replace(/\/settings(?:\/general)?\/?$/, "/settings");
        if (base.endsWith("/settings")) {
          navigate(`${base}/${moved}${location.search}${location.hash}`, { replace: true });
          return;
        }
      }
    }
    const destination = settingsLegacyDestination(
      location.pathname,
      sessionCollabAvailable(info),
      usageBoardAvailable(info),
    );
    if (destination) {
      const [path, anchor] = destination.split("#");
      const [pathname, destinationSearch] = path.split("?");
      const search = new URLSearchParams(location.search);
      for (const [key, value] of new URLSearchParams(destinationSearch)) search.set(key, value);
      navigate(
        `${pathname}${search.size ? `?${search}` : ""}${anchor ? `#${anchor}` : location.hash}`,
        {
          replace: true,
        },
      );
    }
  }, [info, location.pathname, location.search, location.hash, navigate, section, showAdminView]);
  useEffect(() => {
    const id = location.hash.slice(1);
    if (!id) return;
    const target = document.getElementById(id);
    if (target instanceof HTMLDetailsElement) target.open = true;
    target?.scrollIntoView?.();
  }, [location.hash, section]);
  // Per-section page view: `settings.appearance`, `settings.account`, etc. The
  // hook re-keys on pathname, so switching sections re-fires under the new id.
  // `section` is a closed SettingsSectionId union (no PII / unbounded values).
  useOmnigentPageView(`settings.${section}`);

  // Members / Policies / Global instructions / Sharing are admin-only
  // management surfaces that own their full layout (their own PageScroll +
  // admin gating), so they render directly — NOT inside the shared section
  // PageScroll below, which would nest two scroll containers. All self-gate to
  // admins server-side and client-side.
  // Rendered in ANY multi-user mode (accounts AND OIDC), not gated on
  // `accountsEnabled` — the nav + pages handle admin gating, and Members runs
  // read-only under OIDC (no password actions).
  if (
    section === "admin" ||
    section === "cold-archive" ||
    section === "members" ||
    section === "policies" ||
    section === "instructions" ||
    section === "sharing"
  ) {
    return (
      <Suspense fallback={null}>
        {section === "admin" ? (
          <AdminGeneralPage />
        ) : section === "cold-archive" ? (
          <ColdArchivePage />
        ) : section === "members" ? (
          <MembersPage />
        ) : section === "policies" ? (
          <PoliciesPage />
        ) : section === "instructions" ? (
          <InstructionsPage />
        ) : (
          <SharingPage />
        )}
      </Suspense>
    );
  }

  if (section === "archived") return <ArchivedSection />;

  const wideSection =
    section === "agents" ||
    section === "appearance" ||
    section === "sessions" ||
    section === "routing" ||
    section === "shortcuts" ||
    section === "model-providers";

  return (
    <PageScroll
      maxWidthClassName={wideSection ? "max-w-6xl" : "max-w-4xl"}
      contentClassName="@container/settings px-4 md:px-8"
      extraBottom="2.5rem"
      // Reserve the scrollbar's width so the centered column doesn't shift when
      // switching between a page or tab that scrolls and one that doesn't.
      className="relative [scrollbar-gutter:stable]"
    >
      {section === "appearance" && <AppearanceSection />}
      {section === "general" && <GeneralSection />}
      {section === "sessions" && <SessionsSection />}
      {section === "routing" && (
        <Section title={SESSION_CHOICE_ENTRY.label}>
          <SettingsItem entry={SESSION_CHOICE_ENTRY} id={SESSION_CHOICE_ENTRY.id}>
            <SessionChoiceSettings />
          </SettingsItem>
        </Section>
      )}
      {section === "admin-view" && (
        <Section title={ADMIN_VIEW_ENTRY.label}>
          <AdminViewControl />
        </Section>
      )}
      {section === "approvals" && <ApprovalsSection />}
      {section === "access" && <AccessSection />}
      {section === "devices" && <DevicesSection />}
      {section === "snippets" && (
        <Section title="Saved prompts">
          <PromptSnippetsSettings />
        </Section>
      )}
      {section === "system" && (
        <Section title={interfaceText("settingsSystem")}>
          <UsageTelemetrySetting />
        </Section>
      )}
      {section === "model-providers" && <ModelProvidersSection />}
      {section === "browser" && <BrowserSection />}
      {section === "agents" && <SettingsAgentsSection />}
      {section === "skills" && (
        <Section title="Skills">
          <SettingsSkillsSection />
        </Section>
      )}
      {section === "git" && <GitSection />}
      {section === "integrations" && <IntegrationsSection />}
      {section === "mcp" && (
        <>
          <SettingsItem entry={MCP_SERVICES_ENTRY}>
            <Section title="MCP">
              {info !== "loading" && info.enabled_connections?.includes("mcp") ? (
                <McpRegistryConnections />
              ) : (
                <p className="text-sm text-muted-foreground">
                  {info === "loading"
                    ? "Loading MCP services…"
                    : "MCP services are not configured on this server."}
                </p>
              )}
            </Section>
          </SettingsItem>
          {info !== "loading" && info.features.blind_credentials === true && (
            <BlindSecretSourcesSection />
          )}
        </>
      )}
      {section === "shortcuts" && <ShortcutsSection />}
      {section === "import" && <ImportSection />}
      {section === "account" && hasAuthSession && <AccountSection />}
      {section === "api-keys" && info !== "loading" && info.api_keys_available && (
        <ApiKeysSettings />
      )}
      {section === "cli" && isElectronShell() && <LocalCliSection />}
      {section === "updates" && isElectronShell() && <UpdatesSection />}
    </PageScroll>
  );
}

/** Shared section shell: a title + optional description above the body. */
function Section({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <section>
      <h1 className="text-2xl font-medium">{title}</h1>
      {description && (
        <p className="mt-1 text-sm text-muted-foreground max-md:hidden">{description}</p>
      )}
      <div className="mt-6">{children}</div>
    </section>
  );
}

function ExpandableSettings({
  id,
  title,
  children,
  className,
  aliases,
  entry,
}: {
  id: string;
  title: string;
  children: ReactNode;
  className?: string;
  aliases?: readonly string[];
  entry?: SettingsEntry & { parts: { open: string } };
}) {
  const location = useLocation();
  const { hash } = location;
  const target = parseSettingsHash(hash);
  const matchesHash =
    hash === `#${id}` ||
    (entry !== undefined &&
      target?.id === id &&
      target.part !== undefined &&
      Object.hasOwn(entry.parts, target.part)) ||
    aliases?.includes(hash) === true;
  const [open, setOpen] = useState(matchesHash);
  useEffect(() => {
    if (matchesHash) setOpen(true);
  }, [location, matchesHash]);
  useEffect(() => {
    if (open && matchesHash && hash !== `#${id}`) {
      document.getElementById(hash.slice(1))?.scrollIntoView?.();
    }
  }, [hash, id, location, matchesHash, open]);
  const disclosure = (
    <details
      id={id}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      className={className}
    >
      <summary
        {...(entry ? settingsControlProps(entry, "open") : {})}
        className="cursor-pointer font-medium"
      >
        {title}
      </summary>
      {open && <div className="mt-4">{children}</div>}
    </details>
  );
  return entry ? <SettingsItem entry={entry}>{disclosure}</SettingsItem> : disclosure;
}

const transcriptViewCards: {
  value: TranscriptViewDefault;
  label: string;
  icon: typeof MessagesSquareIcon;
}[] = [
  { value: "chat", label: "Chat", icon: MessagesSquareIcon },
  { value: "terminal", label: "Terminal", icon: TerminalIcon },
];

const peerSessionMessageCards: {
  value: PeerSessionMessageDisplay;
  label: string;
  icon: typeof MessagesSquareIcon;
}[] = [
  { value: "collapse", label: "Collapse", icon: FoldVerticalIcon },
  { value: "show", label: "Show", icon: EyeIcon },
  { value: "hide", label: "Hide", icon: EyeOffIcon },
];

const workspacePanelCards: {
  value: WorkspacePanelDefault;
  label: string;
  icon: typeof PanelRightIcon;
}[] = [
  { value: "open", label: "Open", icon: PanelRightIcon },
  { value: "collapsed", label: "Collapsed", icon: PanelRightCloseIcon },
];

const workspaceTabCards: {
  value: DefaultWorkspaceTab;
  label: string;
  icon: ComponentType<{ className?: string }>;
}[] = [
  { value: "files", label: "Files", icon: FilesIcon },
  { value: "changes", label: "Changes", icon: FileDiffIcon },
  { value: "github", label: "Pull Requests", icon: GitPullRequestIcon },
  { value: "subagents", label: "Agents", icon: BotIcon },
  { value: "tasks", label: "Tasks", icon: ListChecksIcon },
];

/** Each tab's pin control, named on the Sidebar tabs row. */
const WORKSPACE_TAB_PIN_PARTS: Record<
  DefaultWorkspaceTab,
  "pinFiles" | "pinChanges" | "pinPullRequests" | "pinAgents" | "pinTasks"
> = {
  files: "pinFiles",
  changes: "pinChanges",
  github: "pinPullRequests",
  subagents: "pinAgents",
  tasks: "pinTasks",
};

/** Inline icon and label for compact settings choices. */
function iconButtonBody(Icon: ComponentType<{ className?: string }>, label: string) {
  return (
    <>
      <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
      <span className="text-ui font-normal md:font-medium">{label}</span>
    </>
  );
}

/** A labeled Appearance subsection: heading + one-line helper + its control. */
function ThemeSubsection({
  labelId,
  descriptionId,
  title,
  helper,
  children,
}: {
  labelId: string;
  descriptionId?: string;
  title: string;
  helper: string;
  children: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-3">
      <SettingsLabel
        label={title}
        labelId={labelId}
        descriptionId={descriptionId}
        note={null}
        description={helper}
      />
      {children}
    </div>
  );
}

/** Appearance mode: System / Light / Dark. */
function ModeControl() {
  const { theme, setTheme } = useTheme();
  const mode = normalizeThemeMode(theme);
  const followsHost = useHostTheme() !== undefined;
  const themeSettingsUrl = followsHost ? getOmnigentThemeSettingsUrl() : undefined;
  return (
    <SettingsItem entry={THEME_MODE_ENTRY} className="flex items-center justify-between gap-4">
      <div className="flex-1">
        <SettingsEntryLabel
          entry={THEME_MODE_ENTRY}
          description={followsHost ? "Follow Databricks, or force light or dark." : undefined}
        />
        {themeSettingsUrl && (
          <a
            {...settingsControlProps(THEME_MODE_ENTRY, "databricksSettings")}
            href={themeSettingsUrl}
            target="_blank"
            rel="noreferrer"
            className="text-sm font-medium text-primary underline underline-offset-2 hover:text-primary/80"
          >
            Databricks appearance settings
          </a>
        )}
      </div>
      <SettingsOwner entry={THEME_MODE_ENTRY}>
        <IconSegmentedControl<ThemeMode>
          labelledBy={settingsLabelId(THEME_MODE_ENTRY)}
          value={mode}
          onSelect={(next) => setTheme(next)}
          componentId="settings.appearance.theme_mode"
          items={THEME_MODE_OPTIONS.map((option) => ({
            value: option.mode,
            testId: `theme-${option.mode}`,
            label: themeModeLabel(option.mode, followsHost),
            icon: option.icon,
          }))}
        />
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Terminal light/dark/match-app theme — its own section. */
function TerminalThemeControl() {
  const mode = useTerminalThemeMode();
  return (
    <SettingsItem entry={TERMINAL_THEME_ENTRY} className="flex items-center justify-between gap-4">
      <SettingsEntryLabel entry={TERMINAL_THEME_ENTRY} className="flex-1" note={null} />
      <SettingsOwner entry={TERMINAL_THEME_ENTRY}>
        <IconSegmentedControl<TerminalThemeMode>
          labelledBy={settingsLabelId(TERMINAL_THEME_ENTRY)}
          value={mode}
          onSelect={writeTerminalThemeMode}
          componentId="settings.appearance.terminal_theme"
          items={TERMINAL_THEME_OPTIONS.map((option) => ({
            value: option.mode,
            testId: `terminal-theme-${option.mode}`,
            label: option.label,
            icon: option.icon,
          }))}
        />
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Floating panes or sharp corners on this device; the same setting ⌘K's Pane corners row offers. */
function PaneCornersControl() {
  const paneCorners = usePaneCorners();
  const setting = paneCornersSetting(paneCorners);
  const current = setting.choices.find((choice) => choice.value === setting.current);
  return (
    <SettingsItem entry={PANE_CORNERS_ENTRY} className="flex items-center justify-between gap-4">
      <SettingsEntryLabel entry={PANE_CORNERS_ENTRY} className="flex-1" />
      <SettingsOwner entry={PANE_CORNERS_ENTRY}>
        <Select
          value={setting.current}
          onValueChange={(next) => void setting.choose(next)}
          componentId="settings.appearance.pane_corners"
          valueHasNoPii
        >
          <SelectTrigger
            {...settingsControlProps(PANE_CORNERS_ENTRY)}
            data-testid="pane-corners-select"
            className="w-full sm:w-56"
          >
            <SelectValue>{current?.label}</SelectValue>
          </SelectTrigger>
          <SelectContent {...settingsOverlayProps(PANE_CORNERS_ENTRY)}>
            {setting.choices.map((choice) => (
              <SelectItem
                key={choice.value}
                value={choice.value}
                data-testid={`pane-corners-${choice.value}`}
              >
                {choice.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </SettingsOwner>
    </SettingsItem>
  );
}

function PaneCornersRow() {
  if (!usePaneCorners().available) return null;
  return (
    <div className="mt-4 border-t border-border pt-4">
      <PaneCornersControl />
    </div>
  );
}

/** Default surface for terminal-first transcripts without a per-tab choice. */
function TranscriptViewDefaultControl() {
  const [value, setValue] = useState(() => readTranscriptViewDefault());
  const choose = useCallback((next: TranscriptViewDefault) => {
    setValue(next);
    writeTranscriptViewDefault(next);
  }, []);
  return (
    <SettingsItem entry={TRANSCRIPT_VIEW_DEFAULT_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
        descriptionId={settingsDescriptionId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
        title="Default transcript view"
        helper="Open terminal-backed chats in Chat or Terminal view. In-chat choices are remembered for the current tab."
      >
        <SettingsOwner entry={TRANSCRIPT_VIEW_DEFAULT_ENTRY}>
          <CardRadioGroup<TranscriptViewDefault>
            compact
            labelledBy={settingsLabelId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
            value={value}
            onSelect={choose}
            componentId="settings.appearance.transcript_view"
            className="flex flex-wrap gap-2"
            items={transcriptViewCards.map((card) => ({
              value: card.value,
              testId: `transcript-view-default-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/**
 * Default open/collapsed state for the right Workspace rail on brand-new chats.
 * Only applies when a session has no saved per-chat open state — existing
 * sessions keep restoring whatever the user last left them as.
 */
function WorkspacePanelDefaultControl() {
  const [value, setValue] = useState(() => readWorkspacePanelDefault());
  const choose = useCallback((next: WorkspacePanelDefault) => {
    setValue(next);
    writeWorkspacePanelDefault(next);
  }, []);
  return (
    <SettingsItem entry={WORKSPACE_PANEL_DEFAULT_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
        descriptionId={settingsDescriptionId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
        title="Workspace panel"
        helper="Show the Workspace panel in new chats. Opening or closing it updates this default; existing chats keep their layout."
      >
        <SettingsOwner entry={WORKSPACE_PANEL_DEFAULT_ENTRY}>
          <CardRadioGroup<WorkspacePanelDefault>
            compact
            labelledBy={settingsLabelId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
            value={value}
            onSelect={choose}
            componentId="settings.appearance.workspace_panel"
            className="flex flex-wrap gap-2"
            items={workspacePanelCards.map((card) => ({
              value: card.value,
              testId: `workspace-panel-default-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/** Pinned pages and the first tab for sessions without a remembered selection. */
function WorkspaceTabsControl() {
  const [value, setValue] = useState(() => readDefaultWorkspaceTab());
  const [pinned, setPinned] = useState(() => readPinnedWorkspaceTabs());
  const labelId = settingsLabelId(DEFAULT_WORKSPACE_TAB_ENTRY);
  const pinnedLabelId = settingsLabelId(WORKSPACE_TABS_ENTRY);
  const pinnedCards = workspaceTabCards.filter((card) => pinned.includes(card.value));
  const firstTab = pinnedCards.find((card) => card.value === value) ?? pinnedCards[0];
  const previewTabs = firstTab
    ? [firstTab, ...pinnedCards.filter((card) => card !== firstTab)]
    : [];
  const choose = useCallback((next: DefaultWorkspaceTab) => {
    setValue(next);
    writeDefaultWorkspaceTab(next);
  }, []);
  const togglePin = (tab: DefaultWorkspaceTab, checked: boolean) => {
    const next = defaultWorkspaceTabs.filter((item) =>
      item === tab ? checked : pinned.includes(item),
    );
    setPinned(next);
    writePinnedWorkspaceTabs(next);
  };
  return (
    <div className="flex flex-col gap-4">
      <SettingsItem entry={WORKSPACE_TABS_ENTRY}>
        <ThemeSubsection
          labelId={pinnedLabelId}
          descriptionId={settingsDescriptionId(WORKSPACE_TABS_ENTRY)}
          title="Sidebar tabs"
          helper="Pin the pages you use most. Everything else stays in the + menu."
        >
          <div
            role="img"
            aria-label={`Sidebar preview: ${previewTabs.length ? `${previewTabs.map((tab) => tab.label).join(", ")} pinned` : "all pages in the + menu"}.`}
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-muted/25 px-3 py-2.5"
          >
            <span className="text-sm text-muted-foreground">Sidebar preview</span>
            <div aria-hidden="true" className="flex shrink-0 items-center gap-1">
              {previewTabs.map(({ value: tab, icon: Icon }) => (
                <span
                  key={tab}
                  className={cn(
                    "flex size-7 items-center justify-center rounded-md text-muted-foreground",
                    tab === firstTab?.value && "bg-background text-foreground shadow-xs",
                  )}
                >
                  <Icon className="size-4" />
                </span>
              ))}
              {previewTabs.length > 0 && <span className="mx-1 h-4 w-px bg-border" />}
              <span className="flex size-7 items-center justify-center text-muted-foreground">
                <PlusIcon className="size-4" />
              </span>
            </div>
          </div>
          <div role="group" aria-labelledby={pinnedLabelId} className="divide-y divide-border">
            {workspaceTabCards.map(({ value: tab, label, icon: Icon }) => {
              const isPinned = pinned.includes(tab);
              return (
                <div key={tab} className="flex items-center gap-3 py-2.5">
                  <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
                  <span className="flex-1 text-ui">{label}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    {...settingsControlProps(WORKSPACE_TABS_ENTRY, WORKSPACE_TAB_PIN_PARTS[tab])}
                    aria-pressed={isPinned}
                    title={`${isPinned ? "Unpin" : "Pin"} ${label}`}
                    onClick={() => togglePin(tab, !isPinned)}
                    className={cn(
                      "min-w-24",
                      isPinned
                        ? "bg-primary/8 text-primary hover:bg-primary/12"
                        : "text-muted-foreground",
                    )}
                    componentId={`settings.appearance.pin_workspace_${tab}`}
                  >
                    <PinIcon
                      aria-hidden="true"
                      className={cn("size-3.5", isPinned && "fill-current")}
                    />
                    {isPinned ? "Pinned" : "Pin"}
                  </Button>
                </div>
              );
            })}
          </div>
        </ThemeSubsection>
      </SettingsItem>
      {firstTab && (
        <div className="border-t border-border pt-4">
          <SettingsItem entry={DEFAULT_WORKSPACE_TAB_ENTRY}>
            <ThemeSubsection
              labelId={labelId}
              descriptionId={settingsDescriptionId(DEFAULT_WORKSPACE_TAB_ENTRY)}
              title="Default Workspace tab"
              helper="Open this tab first, including in existing chats after reopening or refreshing. Later choices are remembered; file links still open their target."
            >
              <SettingsOwner entry={DEFAULT_WORKSPACE_TAB_ENTRY}>
                <CardRadioGroup<DefaultWorkspaceTab>
                  compact
                  labelledBy={labelId}
                  value={firstTab.value}
                  onSelect={choose}
                  className="flex flex-wrap gap-2"
                  items={pinnedCards.map((card) => ({
                    value: card.value,
                    testId: `workspace-tab-default-${card.value}`,
                    body: iconButtonBody(card.icon, card.label),
                  }))}
                />
              </SettingsOwner>
            </ThemeSubsection>
          </SettingsItem>
        </div>
      )}
    </div>
  );
}

function InheritLastRightRailTabSetting() {
  const [inheritLastTab, setInheritLastTab] = useState(readInheritLastRightRailTab);
  return (
    <SettingRow
      label={REMEMBER_WORKSPACE_TAB_ENTRY.label}
      hint={REMEMBER_WORKSPACE_TAB_ENTRY.description}
    >
      <Switch
        checked={inheritLastTab}
        {...settingsControlProps(REMEMBER_WORKSPACE_TAB_ENTRY, "toggle")}
        onCheckedChange={(checked) => {
          setInheritLastTab(checked);
          writeInheritLastRightRailTab(checked);
        }}
      />
    </SettingRow>
  );
}

function WideWorkspaceLayoutSettings() {
  const prefs = useSyncExternalStore(
    subscribePanelSizePreferences,
    getPanelSizePreferencesSnapshot,
  );
  return (
    <>
      <SettingsItem
        entry={COLLAPSE_SIDEBAR_FOR_WIDE_CONTENT_ENTRY}
        className="flex items-start justify-between gap-3"
      >
        <SettingsEntryLabel entry={COLLAPSE_SIDEBAR_FOR_WIDE_CONTENT_ENTRY} note={null} />
        <Switch
          {...settingsControlProps(COLLAPSE_SIDEBAR_FOR_WIDE_CONTENT_ENTRY)}
          checked={prefs.collapseSidebarForWideContent === true}
          onCheckedChange={(value) =>
            writeWideLayoutSetting("collapseSidebarForWideContent", value)
          }
          className="mt-0.5 shrink-0"
        />
      </SettingsItem>
      <SettingsItem
        entry={WIDE_PANEL_DRAG_ENTRY}
        className="mt-4 flex items-start justify-between gap-3 border-t border-border pt-4"
      >
        <SettingsEntryLabel entry={WIDE_PANEL_DRAG_ENTRY} note={null} />
        <SettingsOwner entry={WIDE_PANEL_DRAG_ENTRY}>
          <Select
            value={prefs.rememberWidePanelDrag ? "remember" : "once"}
            onValueChange={(value) =>
              writeWideLayoutSetting("rememberWidePanelDrag", value === "remember")
            }
          >
            <SelectTrigger
              {...settingsControlProps(WIDE_PANEL_DRAG_ENTRY)}
              size="sm"
              className="w-auto shrink-0"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(WIDE_PANEL_DRAG_ENTRY)}>
              <SelectItem value="once">{WIDE_PANEL_DRAG_ENTRY.choices[0]}</SelectItem>
              <SelectItem value="remember">{WIDE_PANEL_DRAG_ENTRY.choices[1]}</SelectItem>
            </SelectContent>
          </Select>
        </SettingsOwner>
      </SettingsItem>
    </>
  );
}

function ColorThemeControl() {
  // Render each chip in the currently-resolved mode so it matches the app now
  // (honoring the embed's forced theme, not just next-themes' resolvedTheme).
  const isDark = useResolvedThemeMode() === "dark";
  // Shared with the theme picker, so a palette chosen there shows here.
  const selection = useThemePaletteSelection();
  const [customTheme, setCustomTheme] = useState<CustomTheme>(() => readCustomTheme());

  const choose = useCallback(
    (next: ThemeSelection) => {
      if (next === "custom") applyCustomTheme(customTheme);
      commitThemePalette(next);
    },
    [customTheme],
  );

  const selectedPalette =
    selection === "custom"
      ? null
      : (PALETTES.find((palette) => palette.id === selection) ?? PALETTES[0]);
  const editableTheme = selectedPalette
    ? createCustomThemeFromPalette(selectedPalette)
    : customTheme;
  const customSwatches = customThemeSwatches(customTheme);

  const updateCustomTheme = useCallback(
    (patch: Partial<CustomTheme>) => {
      const source =
        selection === "custom"
          ? customTheme
          : createCustomThemeFromPalette(
              PALETTES.find((palette) => palette.id === selection) ?? PALETTES[0],
            );
      const next = { ...source, ...patch };
      setCustomTheme(next);
      writeCustomTheme(next);
      applyCustomTheme(next);
      commitThemePalette("custom");
    },
    [customTheme, selection],
  );

  const selected =
    selection === "custom"
      ? {
          label: "Custom",
          light: customSwatches.light,
          dark: customSwatches.dark,
        }
      : selectedPalette!;
  const paletteDescription =
    selection === "custom"
      ? `Based on ${PALETTES.find((palette) => palette.id === customTheme.basePalette)?.label ?? "Omnigent"}`
      : selectedPalette?.blurb;

  return (
    <SettingsItem entry={COLOR_THEME_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(COLOR_THEME_ENTRY)}
        descriptionId={settingsDescriptionId(COLOR_THEME_ENTRY)}
        title="Color theme"
        helper="Choose a preset, then tune it across light and dark mode."
      >
        <div
          data-testid="color-theme-editor"
          className="overflow-hidden rounded-xl border bg-transparent"
        >
          <div className="flex flex-col gap-3 border-b bg-muted/30 p-4 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex min-w-0 items-center gap-3">
              <div className="w-28 shrink-0 overflow-hidden rounded-lg shadow-sm">
                <PaletteSwatchPreview swatch={isDark ? selected.dark : selected.light} />
              </div>
              <SettingsLabel
                label="Theme palette"
                note={null}
                description={paletteDescription}
                descriptionClassName="truncate"
              />
            </div>
            <Select
              value={selection}
              onValueChange={(next) => {
                if (isThemeSelection(next)) choose(next);
              }}
              componentId="settings.appearance.color_theme"
              valueHasNoPii
            >
              <SelectTrigger
                {...settingsControlProps(COLOR_THEME_ENTRY)}
                data-testid="color-theme-select"
                className="w-full gap-2 sm:w-48"
              >
                <SelectValue>
                  <PaletteChip swatch={isDark ? selected.dark : selected.light} />
                  <span>{selected.label}</span>
                </SelectValue>
              </SelectTrigger>
              <SelectContent {...settingsOverlayProps(COLOR_THEME_ENTRY)}>
                {PALETTES.map((palette) => (
                  <SelectItem
                    key={palette.id}
                    value={palette.id}
                    data-testid={`palette-${palette.id}`}
                  >
                    <PaletteChip swatch={isDark ? palette.dark : palette.light} />
                    <span>{palette.label}</span>
                  </SelectItem>
                ))}
                <SelectItem value="custom" data-testid="palette-custom">
                  <PaletteChip swatch={isDark ? customSwatches.dark : customSwatches.light} />
                  <span>Custom</span>
                </SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="px-4">
            <SettingsOwner entry={COLOR_THEME_ENTRY} part="accent">
              <ThemeColorPicker
                label="Accent"
                value={isDark ? editableTheme.darkAccent : editableTheme.accent}
                testId="custom-theme-accent"
                onChange={(accent) =>
                  updateCustomTheme(isDark ? { darkAccent: accent } : { accent })
                }
              />
            </SettingsOwner>
            <SettingsOwner entry={COLOR_THEME_ENTRY} part="tint">
              <ThemeColorPicker
                label="Background tint"
                value={isDark ? editableTheme.darkTint : editableTheme.tint}
                testId="custom-theme-tint"
                onChange={(tint) => updateCustomTheme(isDark ? { darkTint: tint } : { tint })}
              />
            </SettingsOwner>
            <div className="flex flex-wrap items-center justify-between gap-4 border-b border-border/70 py-4">
              <SettingsLabel
                label="Contrast"
                note={null}
                description="Separates text, borders, and surfaces."
              />
              <div className="flex w-52 max-w-full shrink-0 items-center gap-3">
                <input
                  id="custom-theme-contrast"
                  type="range"
                  min="0"
                  max="100"
                  value={editableTheme.contrast}
                  {...settingsControlProps(COLOR_THEME_ENTRY, "contrast")}
                  data-testid="custom-theme-contrast"
                  onChange={(event) => updateCustomTheme({ contrast: Number(event.target.value) })}
                  className="theme-contrast-range min-w-0 flex-1 cursor-pointer"
                  style={{ "--range-progress": `${editableTheme.contrast}%` } as CSSProperties}
                />
                <output
                  htmlFor="custom-theme-contrast"
                  data-testid="custom-theme-contrast-value"
                  className="w-12 text-right text-sm font-medium tabular-nums"
                >
                  {editableTheme.contrast}
                </output>
              </div>
            </div>
            <div className="flex items-center justify-between gap-4 py-4">
              <SettingsLabel
                label="Translucent sidebars"
                note={null}
                description="Lets the canvas show through the conversation and workspace rails."
              />
              <Switch
                {...settingsControlProps(COLOR_THEME_ENTRY, "translucentSidebars")}
                checked={editableTheme.translucentSidebar}
                onCheckedChange={(translucentSidebar) => updateCustomTheme({ translucentSidebar })}
                data-testid="custom-theme-translucent-sidebar"
                componentId="settings.appearance.translucent_sidebar"
              />
            </div>
          </div>
        </div>
      </ThemeSubsection>
    </SettingsItem>
  );
}

function CompactProgressIndicatorControl() {
  const enabled = useContextIndicatorMode() === "compact";
  const labelId = useId();
  const toggle = useCallback((next: boolean) => {
    writeContextIndicatorMode(next ? "compact" : CONTEXT_INDICATOR_DEFAULT);
  }, []);
  return (
    <div className="flex items-start justify-between gap-6">
      <div className="flex flex-col">
        <span id={labelId} className="text-ui font-medium">
          Compact progress
        </span>
        <span
          className="text-sm text-muted-foreground"
          title="Make the context ring reach 100% at the automatic Compact point instead of the full context total."
        >
          Fill the ring to the Compact point.
        </span>
      </div>
      <Switch
        aria-labelledby={labelId}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="compact-progress-indicator-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.context_usage.compact_progress_indicator"
      />
    </div>
  );
}

/** How messages other sessions send appear in a chat, e.g. a supervisor's. */
function PeerSessionMessageDisplayControl() {
  const value = usePeerSessionMessageDisplay();
  return (
    <SettingsItem entry={PEER_SESSION_MESSAGES_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(PEER_SESSION_MESSAGES_ENTRY)}
        descriptionId={settingsDescriptionId(PEER_SESSION_MESSAGES_ENTRY)}
        title="Messages from other sessions"
        helper="Collapse or hide messages that agents in other sessions send to a chat. The agent still reads them in full."
      >
        <SettingsOwner entry={PEER_SESSION_MESSAGES_ENTRY}>
          <CardRadioGroup<PeerSessionMessageDisplay>
            compact
            labelledBy={settingsLabelId(PEER_SESSION_MESSAGES_ENTRY)}
            value={value}
            onSelect={writePeerSessionMessageDisplay}
            componentId="settings.appearance.peer_session_messages"
            className="flex flex-wrap gap-2"
            items={peerSessionMessageCards.map((card) => ({
              value: card.value,
              testId: `peer-session-messages-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/** Opt-in: fold other agents' progress messages the way Codex turns fold. */
function FoldAssistantNarrationControl() {
  const enabled = useFoldAssistantNarration();
  return (
    <SettingsItem
      entry={SHOW_FINAL_ANSWER_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={SHOW_FINAL_ANSWER_ENTRY} note={null} />
      <Switch
        {...settingsControlProps(SHOW_FINAL_ANSWER_ENTRY)}
        checked={enabled}
        onCheckedChange={writeFoldAssistantNarration}
        data-testid="fold-assistant-narration-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.fold_assistant_narration"
      />
    </SettingsItem>
  );
}

/** On by default: expanded project folders list a page of sessions behind "Show more". */
function ProjectFolderPaginationControl() {
  const collapse = useProjectFolderCollapse();
  const pageSize = useProjectFolderPageSize();
  // The text being typed; null shows the saved size, so a bad entry reverts on blur.
  const [draft, setDraft] = useState<string | null>(null);
  return (
    <SettingsItem entry={PROJECT_FOLDER_PAGINATION_ENTRY}>
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={PROJECT_FOLDER_PAGINATION_ENTRY} />
        <Switch
          {...settingsControlProps(PROJECT_FOLDER_PAGINATION_ENTRY)}
          checked={collapse}
          onCheckedChange={writeProjectFolderCollapse}
          data-testid="project-folder-collapse-toggle"
          className="mt-0.5 shrink-0"
          componentId="settings.appearance.project_folder_collapse"
        />
      </div>
      {collapse && (
        <div className="mt-4 flex items-center justify-between gap-6 border-t border-border pt-4">
          <SettingsLabel
            label='Sessions to show before "Show more"'
            description={`Each Show more click reveals this many more. Use a whole number from ${PROJECT_FOLDER_PAGE_SIZE_MIN} to ${PROJECT_FOLDER_PAGE_SIZE_MAX}.`}
          />
          <Input
            type="number"
            inputMode="numeric"
            min={PROJECT_FOLDER_PAGE_SIZE_MIN}
            max={PROJECT_FOLDER_PAGE_SIZE_MAX}
            step={1}
            {...settingsControlProps(PROJECT_FOLDER_PAGINATION_ENTRY, "pageSize")}
            data-testid="project-folder-page-size-input"
            className="h-9 w-20 shrink-0 tabular-nums"
            value={draft ?? String(pageSize)}
            onChange={(e) => {
              setDraft(e.target.value);
              const next = parseProjectFolderPageSize(e.target.value);
              if (next !== undefined) writeProjectFolderPageSize(next);
            }}
            onBlur={() => setDraft(null)}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
        </div>
      )}
    </SettingsItem>
  );
}

/** On by default: sidebar rows show hover Pin and Archive buttons beside the "…" menu. */
function SessionRowQuickActionsControl() {
  const shown = useSessionRowQuickActions();
  return (
    <SettingsItem
      entry={SESSION_ROW_QUICK_ACTIONS_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={SESSION_ROW_QUICK_ACTIONS_ENTRY} />
      <Switch
        {...settingsControlProps(SESSION_ROW_QUICK_ACTIONS_ENTRY)}
        checked={shown}
        onCheckedChange={writeSessionRowQuickActions}
        data-testid="session-row-quick-actions-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.session_row_quick_actions"
      />
    </SettingsItem>
  );
}

function AppearanceSection() {
  const isEmbedded = useIsEmbedded();
  const themeSettingsUrl = getOmnigentThemeSettingsUrl();
  const { setTheme } = useTheme();
  const [resetKey, setResetKey] = useState(0);
  const [isResetDialogOpen, setIsResetDialogOpen] = useState(false);
  const [isImportDialogOpen, setIsImportDialogOpen] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const resetAppearance = () => {
    // Reset device theme, layout, and typography choices.
    setTheme("system");

    writeTerminalThemeMode(TERMINAL_THEME_DEFAULT);

    commitThemePalette(DEFAULT_PALETTE);
    writeCustomTheme(DEFAULT_CUSTOM_THEME);
    applyCustomTheme(DEFAULT_CUSTOM_THEME);

    writeTranscriptViewDefault(TRANSCRIPT_VIEW_DEFAULT);

    writeWorkspacePanelDefault(WORKSPACE_PANEL_DEFAULT);

    writeDefaultWorkspaceTab(DEFAULT_WORKSPACE_TAB);
    writeInheritLastRightRailTab(true);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", null);
    writePanelSizePreference("chatPreferredWidthPx", null);
    resetInlinePanelWidths();
    writePinnedWorkspaceTabs(defaultWorkspaceTabs);

    writeWidenWorkspaceForContent(true);
    writeWideLayoutSetting("collapseSidebarForWideContent", false);
    writeWideLayoutSetting("rememberWidePanelDrag", false);

    writeSessionNavigationPreferences({
      ...readSessionNavigationPreferences(),
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
    });
    writeFoldAssistantNarration(DEFAULT_FOLD_ASSISTANT_NARRATION);
    writePeerSessionMessageDisplay(DEFAULT_PEER_SESSION_MESSAGE_DISPLAY);
    writeProjectFolderCollapse(DEFAULT_PROJECT_FOLDER_COLLAPSE);
    writeProjectFolderPageSize(PROJECT_FOLDER_PAGE_SIZE);
    writeSessionRowQuickActions(DEFAULT_SESSION_ROW_QUICK_ACTIONS);

    applyUiFontFamily(UI_FONT_FAMILY_DEFAULT);

    writeCodeFontSizePx(CODE_FONT_SIZE_DEFAULT);
    writeCodeFontFamily(CODE_FONT_FAMILY_DEFAULT);
    writeCodeFontWeight(CODE_FONT_WEIGHT_DEFAULT);
    writeCodeBlockWordWrap(DEFAULT_CODE_BLOCK_WORD_WRAP);

    // Remove the persisted keys so this device has no appearance overrides at
    // all. Some write helpers already remove the key for the default value;
    // clearing the list here makes the intent explicit and keeps the reset
    // behavior consistent even if a helper changes later.
    if (typeof window !== "undefined") {
      try {
        for (const key of [
          "omnigent:ui-font-size",
          "omnigent:ui-font-family",
          "omnigent:code-font-size",
          "omnigent:code-font-family",
          "omnigent:code-font-weight",
          CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
          "omnigent:terminal-theme",
          "omnigent:ui-theme-palette",
          "omnigent:custom-theme",
          "omnigent:default-transcript-view",
          "omnigent:default-workspace-panel",
          "omnigent:default-workspace-tab",
          "omnigent:new-session-inherit-right-rail-tab",
          PINNED_WORKSPACE_TABS_STORAGE_KEY,
          FOLD_ASSISTANT_NARRATION_STORAGE_KEY,
          PROJECT_FOLDER_COLLAPSE_STORAGE_KEY,
          PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY,
          SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
          HIDDEN_PICKER_AGENTS_STORAGE_KEY,
        ]) {
          window.localStorage.removeItem(key);
        }
      } catch {
        // localStorage access errors are non-fatal.
      }
      // As with import: a same-tab write fires no storage event.
      notifyHiddenPickerAgentsChanged();
    }
    applyStoredUiFontSize();

    // Remount the controls so they re-read the freshly-cleared defaults from
    // localStorage rather than keeping their stale seeded state.
    setResetKey((k) => k + 1);
  };

  const confirmResetAppearance = () => {
    resetAppearance();
    setIsResetDialogOpen(false);
  };

  const exportSettings = () => {
    const exported = collectSettings();
    if (exported) downloadSettings(exported);
  };

  const handleImportFile = async (file: File) => {
    setImportError(null);
    try {
      const imported = await readSettingsFile(file);
      await applyImportedSettings(imported);

      // Apply DOM side-effects so imported settings take effect immediately.
      // Note: web-theme is stored as plain string by next-themes, not JSON.
      const themeMode = imported.settings["web-theme"];
      if (themeMode && isThemeMode(themeMode)) setTheme(themeMode);
      applyStoredUiFontSize();
      applyUiFontFamily(readUiFontFamily());
      reloadThemePalette();
      applyCustomTheme(readCustomTheme());

      setIsImportDialogOpen(false);
      setResetKey((k) => k + 1);
    } catch (err) {
      setImportError(err instanceof Error ? err.message : "Import failed.");
    }
  };

  return (
    <Section title="Appearance" description="Saved on this device.">
      <div className="flex flex-col gap-6">
        <div key={resetKey} className="flex flex-col gap-6">
          <SettingsGroup title="Theme" testId="settings-group-theme">
            {isEmbedded && !isElectronShell() ? (
              <SettingsItem entry={THEME_MODE_ENTRY} className="flex flex-col gap-3">
                <SettingsEntryLabel
                  entry={THEME_MODE_ENTRY}
                  note="Managed in Databricks preferences."
                  description="Light and dark mode are configured in Databricks preferences."
                />
                {themeSettingsUrl && (
                  <a
                    {...settingsControlProps(THEME_MODE_ENTRY, "databricksSettings", {
                      alternative: "embedded",
                    })}
                    href={themeSettingsUrl}
                    target="_blank"
                    rel="noreferrer"
                    className="text-sm font-medium text-primary underline underline-offset-2"
                  >
                    Open Databricks preferences
                  </a>
                )}
              </SettingsItem>
            ) : (
              <ModeControl />
            )}
            <div className="mt-4 border-t border-border pt-4">
              <ColorThemeControl />
            </div>
            <PaneCornersRow />
            <div className="mt-4 border-t border-border pt-4">
              <TerminalThemeControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <FoldAssistantNarrationControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <PeerSessionMessageDisplayControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Workspace" testId="settings-group-workspace">
            <WorkspacePanelDefaultControl />
            <div className="mt-4 border-t border-border pt-4">
              <WorkspaceTabsControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Sidebar" testId="settings-group-sidebar">
            <SessionRowQuickActionsControl />
            <div className="mt-4 border-t border-border pt-4">
              <ProjectFolderPaginationControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Interface typography" testId="settings-group-interface-type">
            <UiFontSizeControl />
            <div className="mt-4 border-t border-border pt-4">
              <UiFontFamilyControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Code typography" testId="settings-group-code-type">
            <UiCodeFontSizeControl />
            <div className="mt-4 border-t border-border pt-4">
              <UiCodeFontFamilyControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <UiCodeFontWeightControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Session defaults" testId="settings-group-chat">
            <TranscriptViewDefaultControl />
            <div className="mt-4 border-t border-border pt-4">
              <PickerVisibilitySetting />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Workspace layout" testId="settings-group-workspace-layout">
            <SettingsItem entry={CHAT_MINIMUM_WIDTH_ENTRY}>
              <ChatReserveWidthSetting />
            </SettingsItem>
            <div className="mt-4 border-t border-border pt-4">
              <WideWorkspaceLayoutSettings />
            </div>
            <SettingsItem
              entry={REMEMBERED_PANEL_WIDTHS_ENTRY}
              className="mt-4 border-t border-border pt-4"
            >
              <RememberedPanelWidthsSetting />
            </SettingsItem>
            <SettingsItem
              entry={REMEMBER_WORKSPACE_TAB_ENTRY}
              className="mt-4 border-t border-border pt-4"
            >
              <InheritLastRightRailTabSetting />
            </SettingsItem>
          </SettingsGroup>

          <SettingsGroup title="Session markers" testId="settings-group-session-markers">
            <SettingsItem entry={MOBILE_TITLE_ENTRY}>
              <MobileSessionTitleSetting />
            </SettingsItem>
            <SettingsItem entry={GOAL_MARKERS_ENTRY} className="mt-4 border-t border-border pt-4">
              <GoalMarkersSetting />
            </SettingsItem>
            <SettingsItem entry={HOST_COLORS_ENTRY} className="mt-4 border-t border-border pt-4">
              <HostColorsSettings />
            </SettingsItem>
          </SettingsGroup>
        </div>

        <SettingsGroup title="Settings data" testId="settings-group-data">
          <SettingsItem
            entry={APPEARANCE_DATA_ENTRY}
            className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-center md:justify-end"
          >
            <Button
              variant="outline"
              size="sm"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "export")}
              data-testid="export-settings-button"
              onClick={exportSettings}
            >
              <DownloadIcon className="size-4" />
              Export settings
            </Button>
            <Button
              variant="outline"
              size="sm"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "import")}
              data-testid="import-settings-button"
              onClick={() => {
                setImportError(null);
                setIsImportDialogOpen(true);
              }}
            >
              <UploadIcon className="size-4" />
              Import settings
            </Button>
            <Dialog open={isResetDialogOpen} onOpenChange={setIsResetDialogOpen}>
              <DialogTrigger asChild>
                <Button
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(APPEARANCE_DATA_ENTRY, "reset")}
                  data-testid="reset-appearance-button"
                  componentId="settings.appearance.open_reset_dialog"
                >
                  Reset theme, layout &amp; fonts
                </Button>
              </DialogTrigger>
              <DialogContent {...settingsOverlayProps(APPEARANCE_DATA_ENTRY, "reset")}>
                <DialogHeader>
                  <DialogTitle>Reset theme, layout and fonts?</DialogTitle>
                  <DialogDescription>
                    This resets device theme, workspace layout, mobile title and font choices.
                  </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                  <DialogClose asChild>
                    <Button data-settings-dialog-action="Cancel" variant="outline">
                      Cancel
                    </Button>
                  </DialogClose>
                  <Button
                    variant="default"
                    onClick={confirmResetAppearance}
                    {...settingsControlProps(APPEARANCE_DATA_ENTRY, "confirmReset")}
                    data-testid="reset-appearance-confirm"
                    componentId="settings.appearance.reset"
                  >
                    Reset settings
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json"
              hidden
              {...settingsFileInputProps(APPEARANCE_DATA_ENTRY, "chooseFile")}
              data-testid="import-settings-file-input"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void handleImportFile(file);
                e.target.value = "";
              }}
            />
          </SettingsItem>
        </SettingsGroup>
      </div>

      <Dialog open={isImportDialogOpen} onOpenChange={setIsImportDialogOpen}>
        <DialogContent {...settingsOverlayProps(APPEARANCE_DATA_ENTRY, "import")}>
          <DialogHeader>
            <DialogTitle>Import settings</DialogTitle>
            <DialogDescription>
              Choose an exported Omnigent settings file to apply. This will overwrite your current
              appearance and preference settings.
            </DialogDescription>
          </DialogHeader>
          {importError && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
            >
              {importError}
            </div>
          )}
          <DialogFooter>
            <DialogClose asChild>
              <Button data-settings-dialog-action="Cancel" variant="outline">
                Cancel
              </Button>
            </DialogClose>
            <Button
              variant="default"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "chooseFile")}
              data-testid="import-settings-choose-file"
              onClick={() => fileInputRef.current?.click()}
            >
              Choose file
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Section>
  );
}

/** Git behavior settings. */
function GitSection() {
  const info = useServerInfo();
  const archiveWorktreeCleanup = info !== "loading" && info.worktree_status === true;
  return (
    <Section title="Git">
      <SettingsGroup title="Worktrees" testId="settings-group-worktrees">
        <AlwaysUseWorktreeControl />
        <div className="mt-4 border-t border-border pt-4">
          <DefaultBaseBranchControl />
        </div>
        <div className="mt-4 border-t border-border pt-4">
          <WorktreeLocationControl />
        </div>
        {archiveWorktreeCleanup && (
          <div className="mt-4 border-t border-border pt-4">
            <DeleteWorktreesOnArchiveControl />
          </div>
        )}
      </SettingsGroup>
    </Section>
  );
}

/** GitHub brand mark (lucide dropped brand icons, so inline the glyph). */
function GithubMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 16 16" aria-hidden className={className} fill="currentColor">
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z" />
    </svg>
  );
}

/**
 * Which panel connects/disconnects each provider. The server's
 * ``enabled_connections`` list says WHICH panels to show; this map says HOW to
 * render each. Adding a provider is one entry here plus one string server-side.
 */
const CONNECTION_PANELS: Record<string, ComponentType> = {
  github: GithubIntegrationControl,
  databricks: DatabricksIntegrationControl,
};

/**
 * Sandbox Integrations settings. Renders one connect/disconnect panel per
 * provider the server reports in ``enabled_connections``, in that order. The
 * MCP accounts have their own page; the nav hides this section without other providers.
 */
function IntegrationsSection() {
  const info = useServerInfo();
  const providers = info === "loading" ? [] : (info.enabled_connections ?? []);
  return (
    <Section
      title="Sandbox Integrations"
      description="External accounts your sandboxes use on your behalf."
    >
      <SettingsGroup title="Connections" testId="settings-group-integrations">
        {providers.map((provider, index) => {
          const Panel = CONNECTION_PANELS[provider];
          return Panel ? (
            <div key={provider} className={cn(index > 0 && "mt-4 border-t border-border pt-4")}>
              <Panel />
            </div>
          ) : null;
        })}
      </SettingsGroup>
    </Section>
  );
}

/**
 * Connect / disconnect a GitHub account. Once connected, a managed
 * sandbox launched by this user authenticates ``gh`` / git as them and
 * receives their public SSH keys (so they can SSH into their own box).
 * The connect action is a full-page redirect to GitHub; on return the
 * callback lands back here with ``?github=connected|error``.
 */
function GithubIntegrationControl() {
  const [status, setStatus] = useState<GithubConnectionStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<"connected" | "error" | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await fetchGithubStatus());
    } catch {
      setStatus(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
    // Surface the callback outcome carried back in the URL, then strip it
    // so a reload doesn't re-show the banner.
    const params = new URLSearchParams(window.location.search);
    const outcome = params.get("github");
    if (outcome === "connected" || outcome === "error") {
      setNotice(outcome);
      params.delete("github");
      const qs = params.toString();
      window.history.replaceState({}, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
    }
  }, [refresh]);

  const onDisconnect = useCallback(async () => {
    setBusy(true);
    try {
      await disconnectGithub();
      await refresh();
    } finally {
      setBusy(false);
    }
  }, [refresh]);

  const returnTo = `${window.location.pathname}${window.location.search}`;

  if (status === "loading" || status === null) {
    return (
      <SettingsItem entry={GITHUB_CONNECTION_ENTRY}>
        <SettingsEntryLabel entry={GITHUB_CONNECTION_ENTRY} labelClassName="text-sm" />
        <p className="text-sm text-muted-foreground">
          {status === "loading" ? "Checking…" : "GitHub status is unavailable."}
        </p>
      </SettingsItem>
    );
  }

  return (
    <SettingsItem entry={GITHUB_CONNECTION_ENTRY} className="flex flex-col gap-4">
      {notice === "connected" && (
        <div
          role="status"
          className="rounded-md border border-success/40 bg-success/10 px-3 py-2 text-sm"
        >
          GitHub account connected.
        </div>
      )}
      {notice === "error" && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          Couldn't connect your GitHub account. Please try again.
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <SettingsEntryLabel
          entry={GITHUB_CONNECTION_ENTRY}
          note={status.connected && status.login ? `Connected as ${status.login}.` : null}
          className="flex-1"
          description={
            status.connected && status.login
              ? `Connected as ${status.login}. New sandboxes use your gh and git credentials and add your public SSH keys for SSH access.`
              : GITHUB_CONNECTION_ENTRY.description
          }
        />
        <div className="flex shrink-0 items-center gap-2">
          {status.connected ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-9"
              {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "disconnect")}
              disabled={busy}
              data-testid="github-disconnect"
              onClick={() => void onDisconnect()}
            >
              Disconnect GitHub
            </Button>
          ) : (
            <Button
              size="sm"
              className="h-9 gap-2"
              {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "connect")}
              disabled={busy}
              data-testid="github-connect"
              onClick={() => beginGithubConnect(returnTo)}
            >
              <GithubMark className="size-4" />
              Connect GitHub
            </Button>
          )}
        </div>
      </div>

      {status.install_url && (
        <p className="text-xs text-muted-foreground">
          The app may need to be installed on your repositories.{" "}
          <a
            {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "manageInstallation")}
            href={status.install_url}
            target="_blank"
            rel="noreferrer"
            className="underline underline-offset-2"
          >
            Manage installation
          </a>
          .
        </p>
      )}
    </SettingsItem>
  );
}

/**
 * Global default: start every new session in a git workspace in a fresh
 * randomly-named worktree, regardless of which folder the composer lands in.
 * Per-project "Random worktree" settings override this in either direction —
 * this only decides the default for workspaces a project hasn't set a choice on.
 */
function AlwaysUseWorktreeControl() {
  const value = useAlwaysUseWorktree();
  const toggle = useCallback((next: boolean) => {
    writeAlwaysUseWorktree(next);
  }, []);
  return (
    <SettingsItem
      entry={ALWAYS_USE_WORKTREE_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel
        entry={ALWAYS_USE_WORKTREE_ENTRY}
        className="flex-1"
        description="Sessions opened from New Chat start in a separate Git checkout with a random branch name. A project can override this. Agents and tools keep using the parent’s folder unless they specify another folder or worktree. This preference is saved to your account."
      />
      <Switch
        {...settingsControlProps(ALWAYS_USE_WORKTREE_ENTRY)}
        checked={value}
        onCheckedChange={toggle}
        data-testid="settings-always-use-worktree-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.git.always_use_worktree"
      />
    </SettingsItem>
  );
}

function DeleteWorktreesOnArchiveControl() {
  const { preference, save } = useArchiveWorktreePreference();
  const location = useLocation();
  const { hash } = location;
  const labelId = useId();
  const [pathsDraft, setPathsDraft] = useState("");
  const previousPaths = useRef<string | null>(null);
  const directories = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    if (!preference.data) return;
    const next = preference.data.rebuildable_paths.join("\n");
    const previous = previousPaths.current;
    setPathsDraft((draft) => (previous === null || draft === previous ? next : draft));
    previousPaths.current = next;
  }, [preference.data]);
  const disabled = preference.isPending || preference.isError || save.isPending;
  const current = preference.data;
  useEffect(() => {
    const part = parseSettingsHash(hash);
    if (
      directories.current &&
      part?.id === DELETE_WORKTREES_ON_ARCHIVE_ENTRY.id &&
      (part.part === "paths" || part.part === "savePaths" || part.part === "restorePaths")
    ) {
      directories.current.open = true;
    }
  }, [hash, current?.mode]);
  const parsedPaths = pathsDraft
    .split(/\r?\n/)
    .map((path) => path.trim())
    .filter(Boolean);
  const pathsChanged = current && pathsDraft !== current.rebuildable_paths.join("\n");
  return (
    <SettingsItem entry={DELETE_WORKTREES_ON_ARCHIVE_ENTRY}>
      <fieldset
        disabled={disabled}
        aria-describedby={`${labelId}-help`}
        className="min-w-0 space-y-4"
      >
        <legend className="text-ui font-normal md:font-medium">Worktrees on archive</legend>
        <p id={`${labelId}-help`} className="text-sm text-muted-foreground">
          Source changes and Git branches are kept.
        </p>
        <ArchiveWorktreeTierChoices
          settingsEntry={DELETE_WORKTREES_ON_ARCHIVE_ENTRY}
          name={labelId}
          mode={current?.mode ?? "never"}
          onChange={(mode) => {
            if (current) save.mutate({ ...current, mode });
          }}
          disabled={disabled}
        />
        {current?.mode === "yellow_too" && (
          <p className="text-sm text-destructive" role="note">
            Ignored local files outside the rebuildable list can be lost when a worktree is removed.
          </p>
        )}
        <div className="flex items-start justify-between gap-4">
          <label htmlFor={`${labelId}-ask`} className="text-ui font-normal md:font-medium">
            Ask before archiving
          </label>
          <Switch
            id={`${labelId}-ask`}
            checked={current?.ask_before_archive ?? false}
            onCheckedChange={(ask_before_archive) => {
              if (current) save.mutate({ ...current, ask_before_archive });
            }}
            disabled={disabled}
            {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY, "ask")}
            data-testid="settings-archive-worktree-ask"
            componentId="settings.git.archive_worktree_ask"
          />
        </div>
        {current?.mode !== "never" && (
          <details ref={directories} className="space-y-2">
            <summary
              {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY, "directories")}
              className="cursor-pointer text-ui font-normal md:font-medium"
            >
              Rebuildable ignored directories
            </summary>
            <label htmlFor={`${labelId}-paths`} className="sr-only">
              Ignored directory patterns
            </label>
            <p className="text-sm text-muted-foreground">
              One entry per line. Plain names match ignored directories at any depth; paths with
              slashes are relative to the worktree root. Untracked source files never qualify.
            </p>
            <Textarea
              id={`${labelId}-paths`}
              className="min-h-32 w-full min-w-0 font-mono text-sm"
              value={pathsDraft}
              onChange={(event) => setPathsDraft(event.target.value)}
              disabled={disabled}
              spellCheck={false}
              {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY, "paths")}
              data-testid="settings-archive-worktree-paths"
            />
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                disabled={disabled || !pathsChanged}
                onClick={() => {
                  if (current) save.mutate({ ...current, rebuildable_paths: parsedPaths });
                }}
                {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY, "savePaths")}
                data-testid="settings-archive-worktree-paths-save"
              >
                Save directories
              </Button>
              <Button
                {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY, "restorePaths")}
                type="button"
                size="sm"
                variant="outline"
                disabled={disabled}
                onClick={() => {
                  setPathsDraft(DEFAULT_REBUILDABLE_PATHS.join("\n"));
                }}
              >
                Restore defaults
              </Button>
            </div>
          </details>
        )}
        {(preference.error || save.error) && (
          <p role="alert" className="text-sm text-destructive">
            {(preference.error || save.error)?.message}
          </p>
        )}
      </fieldset>
    </SettingsItem>
  );
}

/**
 * Connect / disconnect a Databricks workspace. Once connected, a managed
 * sandbox launched by this user reaches the Databricks Unity Gateway (MCP + model
 * serving) as them, using their per-user OAuth token. Databricks is
 * multi-workspace, so the user supplies their workspace URL. The connect action
 * is a full-page redirect to the workspace OAuth consent; on return the callback
 * lands here with ``?databricks=connected|error``.
 */
function DatabricksIntegrationControl() {
  const [status, setStatus] = useState<DatabricksConnectionStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<"connected" | "error" | null>(null);
  const [workspace, setWorkspace] = useState("");

  const refresh = useCallback(async () => {
    try {
      setStatus(await fetchDatabricksStatus());
    } catch {
      setStatus(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const params = new URLSearchParams(window.location.search);
    const outcome = params.get("databricks");
    if (outcome === "connected" || outcome === "error") {
      setNotice(outcome);
      params.delete("databricks");
      const qs = params.toString();
      window.history.replaceState({}, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
    }
  }, [refresh]);

  const onDisconnect = useCallback(async () => {
    setBusy(true);
    try {
      await disconnectDatabricks();
      await refresh();
    } finally {
      setBusy(false);
    }
  }, [refresh]);

  const returnTo = `${window.location.pathname}${window.location.search}`;

  // Feature not configured on this server: render nothing (like a build without it).
  if (status !== "loading" && status !== null && !status.enabled) {
    return null;
  }
  if (status === "loading" || status === null) {
    return (
      <SettingsItem entry={DATABRICKS_CONNECTION_ENTRY}>
        <SettingsEntryLabel entry={DATABRICKS_CONNECTION_ENTRY} labelClassName="text-sm" />
        <p className="text-sm text-muted-foreground">
          {status === "loading" ? "Checking…" : "Databricks status is unavailable."}
        </p>
      </SettingsItem>
    );
  }

  return (
    <SettingsItem entry={DATABRICKS_CONNECTION_ENTRY} className="flex flex-col gap-4">
      {notice === "connected" && (
        <div
          role="status"
          className="rounded-md border border-success/40 bg-success/10 px-3 py-2 text-sm"
        >
          Databricks workspace connected.
        </div>
      )}
      {notice === "error" && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          Couldn't connect your Databricks workspace. Please try again.
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <SettingsEntryLabel
          entry={DATABRICKS_CONNECTION_ENTRY}
          note={
            status.connected && status.workspace_host
              ? `Connected to ${status.workspace_host}.`
              : null
          }
          className="flex-1"
          description={
            status.connected && status.workspace_host
              ? `Connected to ${status.workspace_host}${status.databricks_user ? ` as ${status.databricks_user}` : ""}. New sandboxes access Unity Gateway (MCP and model serving) as you.`
              : DATABRICKS_CONNECTION_ENTRY.description
          }
        />
        <div className="flex shrink-0 items-center gap-2">
          {status.connected ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-9"
              {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "disconnect")}
              disabled={busy}
              data-testid="databricks-disconnect"
              onClick={() => void onDisconnect()}
            >
              Disconnect Databricks
            </Button>
          ) : (
            <>
              <Input
                {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "workspace")}
                type="text"
                inputMode="url"
                placeholder="workspace-host.cloud.databricks.com"
                className="h-9 w-64"
                value={workspace}
                onChange={(e) => setWorkspace(e.target.value)}
                data-testid="databricks-workspace"
              />
              <Button
                size="sm"
                className="h-9"
                {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "connect")}
                disabled={busy || workspace.trim() === ""}
                data-testid="databricks-connect"
                onClick={() => beginDatabricksConnect(workspace.trim(), returnTo)}
              >
                Connect Databricks
              </Button>
            </>
          )}
        </div>
      </div>
    </SettingsItem>
  );
}

/**
 * Dispatch for messages sent while the agent is working (on by default).
 */
function AlwaysSteerControl() {
  const value = useAlwaysSteer();
  return (
    <SettingsItem entry={ALWAYS_STEER_ENTRY} className="flex items-start justify-between gap-6">
      <SettingsEntryLabel entry={ALWAYS_STEER_ENTRY} className="flex-1" note={null} />
      <Switch
        {...settingsControlProps(ALWAYS_STEER_ENTRY)}
        checked={value}
        onCheckedChange={writeAlwaysSteer}
        data-testid="always-steer-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.always_steer"
      />
    </SettingsItem>
  );
}

function SendViewingMarkerControl() {
  const mode = useViewingMarkerMode();
  const [saveFailed, setSaveFailed] = useState(false);
  return (
    <SettingsItem
      entry={SEND_VIEWING_MARKER_ENTRY}
      className="flex flex-col items-stretch gap-3 @md/settings:flex-row @md/settings:items-start @md/settings:justify-between @md/settings:gap-6"
    >
      <div className="min-w-0 flex-1">
        <SettingsEntryLabel entry={SEND_VIEWING_MARKER_ENTRY} note={null} />
        {saveFailed && (
          <span role="alert" className="text-sm text-destructive">
            Couldn&apos;t save this preference in this browser or app.
          </span>
        )}
      </div>
      <Select
        value={mode}
        onValueChange={(value) =>
          setSaveFailed(!writeViewingMarkerMode(value as ViewingMarkerMode))
        }
        componentId="settings.general.send_viewing_marker"
        valueHasNoPii
      >
        <SelectTrigger
          {...settingsControlProps(SEND_VIEWING_MARKER_ENTRY)}
          className="w-full @md/settings:w-48 @md/settings:shrink-0"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent {...settingsOverlayProps(SEND_VIEWING_MARKER_ENTRY)}>
          <SelectItem value="checked">Checked by default</SelectItem>
          <SelectItem value="unchecked">Unchecked by default</SelectItem>
          <SelectItem value="hidden">Hide Viewing chip</SelectItem>
        </SelectContent>
      </Select>
    </SettingsItem>
  );
}

function ComposerSendShortcutControl() {
  const [enabled, setEnabled] = useState(() => readSubmitWithModEnter());
  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeSubmitWithModEnter(next);
  }, []);

  return (
    <SettingsItem
      entry={SUBMIT_WITH_MOD_ENTER_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel
        entry={SUBMIT_WITH_MOD_ENTER_ENTRY}
        note={
          enabled
            ? `${MOD_KEY}+Enter sends; Enter adds a line.`
            : "Enter sends; Shift+Enter adds a line."
        }
        className="flex-1"
        description={
          <>
            <p>Off: Enter submits and Shift+Enter or {ALT_KEY}+Enter inserts a newline.</p>
            <p>On: Enter inserts a newline and {MOD_KEY}+Enter submits.</p>
          </>
        }
      />
      <Switch
        {...settingsControlProps(SUBMIT_WITH_MOD_ENTER_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="composer-submit-with-mod-enter-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.submit_with_mod_enter"
      />
    </SettingsItem>
  );
}

/** On by default: clicking a project opens its sessions board. */
function ProjectKanbanBoardControl() {
  const enabled = useProjectKanbanBoardPreference();
  return (
    <SettingsItem
      entry={PROJECT_KANBAN_BOARD_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={PROJECT_KANBAN_BOARD_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(PROJECT_KANBAN_BOARD_ENTRY)}
        checked={enabled}
        onCheckedChange={writeProjectKanbanBoard}
        data-testid="project-kanban-board-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.project_kanban_board"
      />
    </SettingsItem>
  );
}

/**
 * Whether a conversation link opened in this browser moves to the running
 * desktop app. Ordinary browsers only; off until the user accepts the page's offer.
 */
function OpenInDesktopAppControl() {
  const [enabled, setEnabled] = useState(readOpenInDesktopApp);
  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeOpenInDesktopApp(next);
  }, []);

  return (
    <SettingsItem
      entry={OPEN_IN_DESKTOP_APP_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={OPEN_IN_DESKTOP_APP_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(OPEN_IN_DESKTOP_APP_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="open-in-desktop-app-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.open_in_desktop_app"
      />
    </SettingsItem>
  );
}

function BackgroundSessionTitlesControl() {
  const [enabled, setEnabled] = useState(readBackgroundSessionTitlesEnabled);

  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeBackgroundSessionTitlesEnabled(next);
  }, []);

  return (
    <SettingsItem
      entry={BACKGROUND_SESSION_TITLES_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel
        entry={BACKGROUND_SESSION_TITLES_ENTRY}
        className="flex-1"
        note="Name sessions after the first message."
      />
      <Switch
        {...settingsControlProps(BACKGROUND_SESSION_TITLES_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="background-session-titles-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.background_session_titles"
      />
    </SettingsItem>
  );
}

function OpenSubagentsInPanelControl() {
  const [enabled, setEnabled] = useState(readOpenSubagentsInPanel);

  const toggle = useCallback((next: boolean) => {
    // Sub-agent clicks read the stored value, so only show what was saved.
    if (writeOpenSubagentsInPanel(next)) setEnabled(next);
    else toast.error("Couldn't save this setting. Check that your browser allows site storage.");
  }, []);

  return (
    <SettingsItem
      entry={OPEN_SUBAGENTS_IN_PANEL_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel
        entry={OPEN_SUBAGENTS_IN_PANEL_ENTRY}
        className="flex-1"
        note="On: opens beside the main chat. Off: replaces the chat."
        description="Applies to a plain click on a sub-agent, in this browser only. Phones always open it full screen."
      />
      <Switch
        {...settingsControlProps(OPEN_SUBAGENTS_IN_PANEL_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="open-subagents-in-panel-toggle"
        componentId="settings.general.open_subagents_in_panel"
      />
    </SettingsItem>
  );
}

function HoldNotificationsForBackgroundWorkControl() {
  const enabled = useHoldNotificationsForBackgroundWork();

  const toggle = useCallback((next: boolean) => {
    if (!writeHoldNotificationsForBackgroundWork(next)) {
      toast.error("Couldn't save this setting. Check that your browser allows site storage.");
    }
  }, []);

  return (
    <SettingsItem
      entry={HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="hold-notifications-for-background-work-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.hold_notifications_for_background_work"
      />
    </SettingsItem>
  );
}

function TerminalClipboardControl() {
  const canRemember = canRememberTerminalClipboardPreference();
  const [preference, setPreference] = useState<TerminalClipboardPreference>(
    readTerminalClipboardPreference,
  );
  const [saveFailed, setSaveFailed] = useState(false);

  useEffect(
    () =>
      subscribeTerminalClipboardPreference((value) => {
        setPreference(value);
        setSaveFailed(false);
      }),
    [],
  );

  const update = (value: string) => {
    if (!canRemember) return;
    if (value !== "ask" && value !== "allow" && value !== "block") return;
    const saved = writeTerminalClipboardPreference(value);
    if (saved) setPreference(value);
    setSaveFailed(!saved);
  };

  return (
    <SettingsItem
      entry={TERMINAL_CLIPBOARD_ENTRY}
      className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3"
    >
      <div className="min-w-0 flex-1">
        <SettingsEntryLabel
          entry={TERMINAL_CLIPBOARD_ENTRY}
          note={
            canRemember
              ? "Choose when terminals can copy to your clipboard."
              : "This connection asks separately for each terminal."
          }
          description={
            canRemember
              ? "Control copying from all sessions and terminals on this server, in this browser or app. Allowing it lets terminal programs silently replace your clipboard with unwanted text or commands."
              : "This connection can’t remember clipboard permissions. You can still allow or block copying for each open terminal."
          }
        />
        {saveFailed && (
          <span role="alert" className="text-sm text-destructive">
            Couldn&apos;t save this preference in this browser or app. Your previous setting is
            unchanged.
          </span>
        )}
      </div>
      <Select
        value={preference}
        disabled={!canRemember}
        onValueChange={update}
        componentId="settings.general.terminal_clipboard"
        valueHasNoPii
      >
        <SelectTrigger
          {...settingsControlProps(TERMINAL_CLIPBOARD_ENTRY)}
          data-testid="terminal-clipboard-preference-select"
          className="w-48 shrink-0"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent {...settingsOverlayProps(TERMINAL_CLIPBOARD_ENTRY)}>
          <SelectItem value="ask">Ask before copying</SelectItem>
          <SelectItem value="allow">Allow copying</SelectItem>
          <SelectItem value="block">Block copying</SelectItem>
        </SelectContent>
      </Select>
    </SettingsItem>
  );
}

function AdminViewControl() {
  if (!useAdminViewSwitchShown()) return null;
  return (
    <SettingsGroup title="Administration">
      <SettingsItem entry={ADMIN_VIEW_ENTRY} className="flex items-center justify-between gap-4">
        <SettingsEntryLabel entry={ADMIN_VIEW_ENTRY} />
        <Switch
          {...settingsControlProps(ADMIN_VIEW_ENTRY)}
          checked={isAdminViewEnabled()}
          onCheckedChange={(enabled) => {
            try {
              setAdminViewEnabled(enabled);
            } catch (error) {
              toast.error(error instanceof Error ? error.message : "Could not change admin view.");
            }
          }}
          componentId="settings.general.admin_view"
        />
      </SettingsItem>
    </SettingsGroup>
  );
}

/** App-wide behavior settings. */
/** The viewer's Omni Advisor switch, where the server offers it. */
function ProactiveAgentGroup() {
  const { available } = useProactiveAgentSettings();
  if (!available) return null;
  return (
    <SettingsGroup title={PROACTIVE_AGENT_DISPLAY_NAME} testId="settings-group-proactive-agent">
      <ProactiveAgentSettingControl scope="me" entry={PROACTIVE_AGENT_ENTRY} />
    </SettingsGroup>
  );
}

function GeneralSection() {
  const info = useServerInfo();
  const globalShortcut = supportsGlobalShortcut();
  return (
    <Section title="General">
      <div className="flex flex-col gap-6">
        <SettingsGroup title="Composer" testId="settings-group-composer">
          <ComposerSendShortcutControl />
          <div className="mt-4 border-t border-border pt-4">
            <AlwaysSteerControl />
          </div>
          <div className="mt-4 border-t border-border pt-4">
            <SendViewingMarkerControl />
          </div>
          <BrowserDraftsSetting />
        </SettingsGroup>
        {isFeatureEnabled(info, "project_kanban") && (
          <SettingsGroup title="Projects" testId="settings-group-projects">
            <ProjectKanbanBoardControl />
          </SettingsGroup>
        )}
        <SettingsGroup title={interfaceText("voiceInput")} testId="settings-group-voice-input">
          <SettingsItem entry={VOICE_INPUT_ENTRY}>
            <VoiceInputSettings />
          </SettingsItem>
        </SettingsGroup>
        {globalShortcut && (
          <SettingsGroup title="Desktop app" testId="settings-group-desktop-app">
            <GlobalShortcutControl />
            {isFeatureEnabled(info, "floating_composer") && (
              // Empty, and hidden, unless the shell can change the panel's shortcut by id.
              <div className="mt-4 border-t border-border pt-4 empty:hidden">
                <GlobalShortcutControl shortcutId="floatingComposer" />
              </div>
            )}
          </SettingsGroup>
        )}
        <SettingsGroup title="Sound alerts" testId="settings-group-sound-alerts">
          <SettingsItem entry={SOUND_ALERTS_ENTRY}>
            <SoundAlertSettings />
          </SettingsItem>
        </SettingsGroup>
        <SettingsGroup title="Notifications" testId="settings-group-notifications">
          <HoldNotificationsForBackgroundWorkControl />
        </SettingsGroup>
        {taskBoardAvailable(info) && (
          <SettingsGroup title={taskBoardText("board.title")} testId="settings-group-task-board">
            <ExpandableSettings
              id="task-board-settings"
              entry={taskBoardDigestAvailable(info) ? TASK_BOARD_ORGANIZER_ENTRY : undefined}
              title={taskBoardText("board.title")}
            >
              <TaskBoardSettings />
              <TaskBoardSourceSettings />
              <PersonalAttentionSettingsSection />
              <TestNoticeSettings />
              {taskBoardDigestAvailable(info) && (
                <SettingRow
                  label={taskBoardText("organizer.title")}
                  hint={taskBoardText("organizer.settingsLink")}
                >
                  <Link
                    {...settingsControlProps(TASK_BOARD_ORGANIZER_ENTRY, "organizer")}
                    to="/task-board#tab=settings&section=organizer"
                    className="inline-flex h-8 items-center rounded-md border border-border px-3 text-ui font-medium hover:bg-accent"
                  >
                    {taskBoardText("organizer.openSettings")}
                  </Link>
                </SettingRow>
              )}
            </ExpandableSettings>
          </SettingsGroup>
        )}
        {usageBoardAvailable(info) && (
          <SettingsGroup title={usageText("boardTitle")} testId="settings-group-usage-settings">
            <div id="usage-settings">
              <Suspense fallback={<div className="h-10" />}>
                <UsageBoardSettingsLazy />
              </Suspense>
            </div>
          </SettingsGroup>
        )}
        <SettingsGroup title="Conversation display" testId="settings-group-conversation-display">
          <CompactProgressIndicatorControl />
        </SettingsGroup>
      </div>
    </Section>
  );
}

function SessionsSection() {
  const info = useServerInfo();
  const sessionCollabEnabled = sessionCollabAvailable(info);
  const durablePeerMessaging = isFeatureEnabled(info, "session_peer_messaging");
  const reachReady = info !== "loading" && info.features?.session_peer_reach_ready === true;
  const titleInstructions = info !== "loading" && info.session_title_instructions === true;
  const sectionLinks = [
    ...(sessionCollabEnabled ? [{ id: "session-collab", label: "Session collaboration" }] : []),
    PARENT_SESSIONS_ENTRY,
    CHILD_SESSIONS_ENTRY,
    KEEP_WARM_ENTRY,
    CONTEXT_LIMITS_ENTRY,
  ];
  return (
    <Section title="Session settings">
      <div className="flex flex-col gap-6">
        <SettingsItem entry={GENERAL_JUMP_LINKS_ENTRY}>
          <SettingsDataRegion entry={GENERAL_JUMP_LINKS_ENTRY} region="sections">
            <nav
              aria-label="Session settings sections"
              className="flex flex-wrap gap-x-4 gap-y-2 text-sm"
            >
              {sectionLinks.map(({ id, label }) => (
                <span key={id} data-settings-region-row>
                  <Link
                    to={`#${id}`}
                    data-settings-row-action="jump"
                    className="text-primary underline underline-offset-2"
                  >
                    {label}
                  </Link>
                </span>
              ))}
            </nav>
          </SettingsDataRegion>
        </SettingsItem>
        <SettingsGroup title="Sessions" testId="settings-group-sessions">
          <BackgroundSessionTitlesControl />
          {titleInstructions && (
            <div className="mt-4 border-t border-border pt-4">
              <SessionTitleInstructionsControl />
            </div>
          )}
          <SettingsItem entry={OPEN_AT_LATEST_ENTRY} className="mt-4 border-t border-border pt-4">
            <OpenAtLatestSetting />
          </SettingsItem>
          <SettingsItem
            entry={ADVANCE_AFTER_SEND_ENTRY}
            className="mt-4 border-t border-border pt-4"
          >
            <AdvanceAfterSendSetting />
          </SettingsItem>
          {sessionCollabEnabled && (
            <ExpandableSettings
              id="session-collab"
              aliases={[
                `#${SESSION_PEER_REACH_ENTRY.id}`,
                `#${SESSION_PEER_REACH_ENTRY.id}:`,
                ...Object.keys(SESSION_PEER_REACH_ENTRY.parts).map(
                  (part) => `#${SESSION_PEER_REACH_ENTRY.id}:${part}`,
                ),
              ]}
              title="Session collaboration"
              className="mt-4 border-t border-border pt-4"
            >
              <SessionCollabSettings ordinaryOnly={!durablePeerMessaging} reachReady={reachReady} />
            </ExpandableSettings>
          )}
          <ExpandableSettings
            id="parent-sessions"
            title={PARENT_SESSIONS_ENTRY.label}
            entry={PARENT_SESSIONS_ENTRY}
            className="mt-4 border-t border-border pt-4"
          >
            <ParentSessionsSettings />
          </ExpandableSettings>
          <ExpandableSettings
            id="child-sessions"
            aliases={[
              "#child-idle",
              `#${OPEN_SUBAGENTS_IN_PANEL_ENTRY.id}`,
              `#${OPEN_SUBAGENTS_IN_PANEL_ENTRY.id}:`,
              `#${QUOTA_RECOVERY_ENTRY.id}`,
              `#${QUOTA_RECOVERY_ENTRY.id}:`,
              ...Object.keys(QUOTA_RECOVERY_ENTRY.parts).map(
                (part) => `#${QUOTA_RECOVERY_ENTRY.id}:${part}`,
              ),
            ]}
            title={CHILD_SESSIONS_ENTRY.label}
            entry={CHILD_SESSIONS_ENTRY}
            className="mt-4 border-t border-border pt-4"
          >
            <ChildSessionsPanel openingControls={<OpenSubagentsInPanelControl />} />
          </ExpandableSettings>
          <ExpandableSettings
            id="keep-warm"
            title={KEEP_WARM_ENTRY.label}
            entry={KEEP_WARM_ENTRY}
            className="mt-4 border-t border-border pt-4"
          >
            <KeepWarmSettings />
          </ExpandableSettings>
        </SettingsGroup>
        <SettingsGroup title="Display & usage" testId="settings-group-display-usage">
          <ExpandableSettings
            id="context-usage"
            title={CONTEXT_LIMITS_ENTRY.label}
            entry={CONTEXT_LIMITS_ENTRY}
          >
            <ContextUsageSettings />
          </ExpandableSettings>
        </SettingsGroup>
        <ProactiveAgentGroup />
      </div>
    </Section>
  );
}

function ApprovalsSection() {
  return (
    <Section title="Approvals & questions">
      <div className="flex flex-col gap-6">
        <SettingsGroup
          title={interfaceText("approvalSettingsGroupTitle")}
          testId="settings-group-approvals"
        >
          <SettingsItem entry={CARD_FOLD_ENTRY}>
            <CardFoldSettings />
          </SettingsItem>
          <SettingsItem entry={APPROVAL_TIMEOUT_ENTRY} className="mt-5 border-t border-border pt-5">
            <ApprovalTimeoutSettings />
          </SettingsItem>
          <SettingsItem
            entry={STANDING_APPROVAL_DEFAULTS_ENTRY}
            className="mt-5 border-t border-border pt-5"
          >
            <StandingApprovalDefaults />
          </SettingsItem>
          <SettingsItem entry={AUTO_REVIEWER_ENTRY} className="mt-5 border-t border-border pt-5">
            <PermissionReviewerSettings />
          </SettingsItem>
        </SettingsGroup>
      </div>
    </Section>
  );
}

function AccessSection() {
  return (
    <Section title="Links and browser">
      <div className="flex flex-col gap-6">
        <SettingsGroup title="Links" testId="settings-group-links">
          <SettingsItem entry={FILE_LINK_ACCESS_ENTRY}>
            <span className="sr-only">{FILE_LINK_ACCESS_ENTRY.label}</span>
            <ArtifactSharingSettings />
          </SettingsItem>
        </SettingsGroup>
        <BrowserAgentToolsSettingsGroup />
        <TrustedRemoteHostsSettingsGroup />
      </div>
    </Section>
  );
}

function DevicesSection() {
  return (
    <Section title="Device settings">
      <div className="flex flex-col gap-6">
        <SettingsGroup title="Terminal" testId="settings-group-terminal">
          <TerminalClipboardControl />
        </SettingsGroup>
        {desktopAppHandoffSupported() && (
          <SettingsGroup title="Conversation links" testId="settings-group-conversation-links">
            <OpenInDesktopAppControl />
          </SettingsGroup>
        )}
        {supportsWidenWindowForRightSidebar() && (
          <SettingsGroup title="Desktop app" testId="settings-group-desktop-app">
            <WidenWindowForRightSidebarControl />
          </SettingsGroup>
        )}
      </div>
    </Section>
  );
}

/**
 * Default base branch for new worktrees. When set, the new-session composer
 * pre-fills the base-branch field as you name a new branch, so the worktree
 * branches off it. Leave blank to keep the field empty (worktrees default to
 * the current branch).
 */
function DefaultBaseBranchControl() {
  const [branch, setBranch] = useState(() => readDefaultBaseBranch() ?? "");

  const update = useCallback((next: string) => {
    setBranch(next);
    writeDefaultBaseBranch(next);
  }, []);

  return (
    <SettingsItem
      entry={DEFAULT_BASE_BRANCH_ENTRY}
      className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3"
    >
      <SettingsEntryLabel
        entry={DEFAULT_BASE_BRANCH_ENTRY}
        className="min-w-min flex-1"
        note={null}
        description="Starting branch for a new worktree. Leave blank to choose when creating one."
      />
      <Input
        {...settingsControlProps(DEFAULT_BASE_BRANCH_ENTRY)}
        type="text"
        data-testid="settings-default-base-branch-input"
        placeholder="e.g. main"
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        className="h-9 w-56 shrink-0"
        value={branch}
        onChange={(e) => update(e.target.value)}
        componentId="settings.git.default_branch"
      />
    </SettingsItem>
  );
}

const PROJECT_WORKTREE_TEMPLATE = "{entry}/.worktrees/{repo}/{branch}";
type WorktreeLocationPreset = "sibling" | "project" | "custom";
const WORKTREE_EXAMPLE_VALUES: Record<string, string> = {
  entry: "/opt/work/project",
  repo_parent: "/opt/work",
  repo: "repo",
  branch: "feature-login",
};

/**
 * Worktree location template for new sessions on every host. Kept on the
 * server (not the localStorage sync) because a refused template must show the
 * server's message; the sync retries silently.
 */
function WorktreeLocationControl() {
  const [stored, setStored] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [preset, setPreset] = useState<WorktreeLocationPreset>("sibling");
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let alive = true;
    void fetchWorktreePathTemplate()
      .then((template) => {
        if (!alive) return;
        setStored(template);
        setDraft(template ?? "");
        setPreset(
          template === null
            ? "sibling"
            : template === PROJECT_WORKTREE_TEMPLATE
              ? "project"
              : "custom",
        );
      })
      .catch(() => {
        if (alive) setLoadFailed(true);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const save = useCallback(async (next: string | null) => {
    setSaving(true);
    setSaveError(null);
    try {
      await saveWorktreePathTemplate(next);
      setStored(next);
      setDraft(next ?? "");
    } catch (e) {
      // Keep the draft so a refused template can be corrected in place.
      setSaveError(e instanceof Error ? e.message : "Saving the worktree location failed.");
    } finally {
      setSaving(false);
    }
  }, []);

  const trimmed = draft.trim();
  const nextTemplate =
    preset === "sibling" ? null : preset === "project" ? PROJECT_WORKTREE_TEMPLATE : trimmed;
  const example =
    nextTemplate === null
      ? "/opt/work/repo-worktrees/feature-login"
      : nextTemplate.replace(
          /\{(entry|repo_parent|repo|branch)\}/g,
          (_, name: string) => WORKTREE_EXAMPLE_VALUES[name],
        );
  const controlsDisabled = loading || loadFailed || saving;
  const canSave = !controlsDisabled && nextTemplate !== "" && nextTemplate !== stored;
  const error = loadFailed ? "Could not load the worktree location." : saveError;

  return (
    <SettingsItem entry={WORKTREE_LOCATION_ENTRY}>
      <fieldset disabled={controlsDisabled} className="min-w-0 space-y-3">
        <SettingsEntryLabel
          entry={WORKTREE_LOCATION_ENTRY}
          note={null}
          description="Where new worktrees are created on every host. Custom paths must include the repository and branch variables and start with {entry}, {repo_parent}, ~ or an absolute path. The server checks the path before saving."
        />
        <Segmented<WorktreeLocationPreset>
          label={WORKTREE_LOCATION_ENTRY.parts.preset}
          {...settingsControlProps(WORKTREE_LOCATION_ENTRY, "preset")}
          value={preset}
          onChange={(value) => {
            setPreset(value);
            setSaveError(null);
          }}
          options={[
            { value: "sibling", label: "Next to repository" },
            { value: "project", label: "Inside project" },
            { value: "custom", label: "Custom" },
          ]}
        />
        {preset === "custom" && (
          <div className="space-y-2">
            <Input
              ref={inputRef}
              type="text"
              {...settingsControlProps(WORKTREE_LOCATION_ENTRY, "template")}
              data-testid="settings-worktree-location-input"
              placeholder="{repo_parent}/{repo}-worktrees/{branch}"
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              className="h-9 w-full min-w-0"
              value={draft}
              onChange={(e) => {
                setDraft(e.target.value);
                setSaveError(null);
              }}
              disabled={controlsDisabled}
              componentId="settings.git.worktree_location"
            />
            <div className="flex flex-wrap gap-2" aria-label="Path variables">
              {(
                [
                  ["entry", "Project folder"],
                  ["repo_parent", "Repository parent"],
                  ["repo", "Repository name"],
                  ["branch", "Branch name"],
                ] as const
              ).map(([variable, label]) => (
                <Button
                  key={variable}
                  type="button"
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(WORKTREE_LOCATION_ENTRY, variable)}
                  onClick={() => {
                    const input = inputRef.current;
                    const start = input?.selectionStart ?? draft.length;
                    const end = input?.selectionEnd ?? start;
                    const token = `{${variable}}`;
                    setDraft(draft.slice(0, start) + token + draft.slice(end));
                    setSaveError(null);
                    requestAnimationFrame(() => {
                      input?.focus();
                      input?.setSelectionRange(start + token.length, start + token.length);
                    });
                  }}
                >
                  {label}
                </Button>
              ))}
            </div>
          </div>
        )}
        {error === null && (
          <p className="text-sm text-muted-foreground">
            Template with sample values (not validated):{" "}
            <span
              data-testid="settings-worktree-location-example"
              className="font-mono wrap-anywhere"
            >
              {example || "Enter a custom path."}
            </span>
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          <Button
            {...settingsControlProps(WORKTREE_LOCATION_ENTRY, "save")}
            size="sm"
            className="h-9"
            disabled={!canSave}
            loading={saving}
            data-testid="settings-worktree-location-save"
            onClick={() => void save(nextTemplate)}
            componentId="settings.git.worktree_location_save"
          >
            Save location
          </Button>
          <Button
            {...settingsControlProps(WORKTREE_LOCATION_ENTRY, "reset")}
            variant="outline"
            size="sm"
            className="h-9"
            disabled={controlsDisabled || stored === null}
            data-testid="settings-worktree-location-reset"
            onClick={() => {
              setPreset("sibling");
              void save(null);
            }}
            componentId="settings.git.worktree_location_reset"
          >
            Use default location
          </Button>
        </div>
        {error !== null && (
          <p
            role="alert"
            data-testid="settings-worktree-location-error"
            className="text-sm text-destructive"
          >
            {error}
          </p>
        )}
      </fieldset>
    </SettingsItem>
  );
}

/**
 * UI font size stepper. Maps one of the supported discrete px values into
 * typography tokens via --desktop-ui-font-size (see lib/uiFontPreferences.ts)
 * without resizing layout or icons. Mobile conversation prose adds 2px;
 * the remaining interface uses the chosen value directly.
 */
function UiFontSizeControl() {
  // `px` is the committed value: clamped, persisted, and applied to the UI.
  // `draft` is the raw text in the box, kept separate so mid-edit states the
  // committed value can't hold — a transient out-of-range number (e.g. "1" on
  // the way to "18") or an empty field while retyping — don't get clamped on
  // every keystroke. We only commit while typing when the draft is already a
  // valid in-range size; blur/Enter clamps and re-syncs the text.
  const [px, setPx] = useState(() => readAppliedUiFontSizePx());
  const [draft, setDraft] = useState(() => String(px));

  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const media = window.matchMedia(UI_FONT_SIZE_MOBILE_QUERY);
    const syncViewportDefault = () => {
      const next = readAppliedUiFontSizePx();
      setPx(next);
      setDraft(String(next));
    };
    media.addEventListener("change", syncViewportDefault);
    return () => media.removeEventListener("change", syncViewportDefault);
  }, []);

  const commit = useCallback((next: number) => {
    const clamped = clampUiFontSizePx(next);
    setPx(clamped);
    setDraft(String(clamped));
    writeUiFontSizePx(clamped);
    applyDesktopUiFontSize(clamped);
  }, []);

  const onDraftChange = useCallback((text: string) => {
    setDraft(text);
    // Apply live only once the field holds a valid, in-range whole number;
    // leave partial/out-of-range/empty drafts untouched until blur.
    if (/^\d+$/.test(text)) {
      const value = Number(text);
      if (value >= UI_FONT_SIZE_MIN && value <= UI_FONT_SIZE_MAX) {
        setPx(value);
        writeUiFontSizePx(value);
        applyDesktopUiFontSize(value);
      }
    }
  }, []);

  // Clamp and re-sync the text to the committed value. An empty or invalid
  // draft reverts to the last committed size rather than a bogus one.
  const commitDraft = useCallback(() => {
    const value = Number(draft);
    const next = Number.isFinite(value) && draft.trim() !== "" ? clampUiFontSizePx(value) : px;
    if (next !== px) commit(next);
    else setDraft(String(px));
  }, [commit, draft, px]);

  const atMin = px <= UI_FONT_SIZE_MIN;
  const atMax = px >= UI_FONT_SIZE_MAX;

  return (
    <SettingsItem entry={UI_FONT_SIZE_ENTRY} className="flex items-center justify-between gap-6">
      <SettingsEntryLabel entry={UI_FONT_SIZE_ENTRY} className="flex-1" note={null} />
      {/* One cohesive pill: [ −  | value px |  + ]. Segments share the pill
          border via inner dividers rather than floating as separate boxes. */}
      <div
        role="group"
        aria-label="Interface font size"
        className={cn(
          "inline-flex h-9 shrink-0 items-stretch overflow-hidden rounded-lg border border-input bg-background transition-colors dark:bg-input",
          "focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50",
        )}
      >
        <SettingsOwner entry={UI_FONT_SIZE_ENTRY} part="decrease">
          <StepperButton
            testId="ui-font-size-dec"
            disabled={atMin}
            onClick={() => commit(px - UI_FONT_SIZE_STEP)}
            componentId="settings.appearance.ui_font_decrease"
          >
            <MinusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
        <div className="flex items-center border-x border-input px-2 tabular-nums">
          <input
            type="number"
            inputMode="numeric"
            min={UI_FONT_SIZE_MIN}
            max={UI_FONT_SIZE_MAX}
            step={UI_FONT_SIZE_STEP}
            {...settingsControlProps(UI_FONT_SIZE_ENTRY, "field")}
            data-testid="ui-font-size-input"
            className="w-8 bg-transparent text-center text-ui font-medium tabular-nums outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onBlur={commitDraft}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
        </div>
        <SettingsOwner entry={UI_FONT_SIZE_ENTRY} part="increase">
          <StepperButton
            testId="ui-font-size-inc"
            disabled={atMax}
            onClick={() => commit(px + UI_FONT_SIZE_STEP)}
            componentId="settings.appearance.ui_font_increase"
          >
            <PlusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
      </div>
    </SettingsItem>
  );
}

/**
 * UI font family picker. Free-text (Cursor-style): type any font installed on
 * this device; blank means "System default", which falls back to the existing
 * --font-sans stack. Applies live and persists on every change via the
 * --ui-font-family variable (see lib/uiFontPreferences.ts). Like the size
 * control it stays visible when embedded — a per-device readability pref that
 * doesn't conflict with host theming.
 */
function UiFontFamilyControl() {
  const [family, setFamily] = useState(() => readUiFontFamily());

  const update = useCallback((next: string) => {
    setFamily(next);
    writeUiFontFamily(next);
    applyUiFontFamily(next);
  }, []);

  const isDefault = family.trim() === UI_FONT_FAMILY_DEFAULT;

  return (
    <SettingsItem
      entry={UI_FONT_FAMILY_ENTRY}
      role="group"
      aria-label="Font family"
      className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-3 md:grid-cols-[minmax(0,1fr)_auto_auto]"
    >
      <SettingsEntryLabel
        entry={UI_FONT_FAMILY_ENTRY}
        note={null}
        className="flex-1"
        description="Use any font installed on this device. Leave blank for the system default."
      />
      {/* Reset sits left of the input so the input is the rightmost element and
          its right edge lines up flush with the font-size stepper above.
          `invisible` (not removed) at the default keeps the row from shifting. */}
      <div role="group" aria-label="Font family" className="flex shrink-0 items-center gap-2">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          {...settingsControlProps(UI_FONT_FAMILY_ENTRY, "reset")}
          data-testid="ui-font-family-reset"
          disabled={isDefault}
          className={cn("h-9", isDefault && "invisible")}
          onClick={() => update(UI_FONT_FAMILY_DEFAULT)}
          componentId="settings.appearance.ui_font_family_reset"
        >
          Reset font
        </Button>
        <Input
          type="text"
          {...settingsControlProps(UI_FONT_FAMILY_ENTRY, "field")}
          data-testid="ui-font-family-input"
          placeholder="System default"
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          className="h-9 w-56"
          value={family}
          onChange={(e) => update(e.target.value)}
        />
      </div>
    </SettingsItem>
  );
}

/**
 * Code font size stepper. Sizes the code editor (Monaco) and terminal (xterm)
 * — fixed-pixel widgets that don't inherit the desktop UI typography tokens, so
 * writing the pref emits to already-mounted editors/terminals (see
 * lib/codeFontPreferences.ts). Same free-editing draft/commit + blur-clamp
 * behavior as UiFontSizeControl; only the bounds and storage differ.
 */
function UiCodeFontSizeControl() {
  // `px` is the committed value; `draft` is the raw text in the box, kept
  // separate so a transient out-of-range/empty mid-edit state isn't clamped or
  // persisted on every keystroke. We only commit while typing when the draft is
  // already a valid in-range size; blur/Enter clamps and re-syncs the text.
  const [px, setPx] = useState(() => readCodeFontSizePx());
  const [draft, setDraft] = useState(() => String(px));

  const commit = useCallback((next: number) => {
    const clamped = clampCodeFontSizePx(next);
    setPx(clamped);
    setDraft(String(clamped));
    writeCodeFontSizePx(clamped);
  }, []);

  const onDraftChange = useCallback((text: string) => {
    setDraft(text);
    // Apply live only once the field holds a valid, in-range whole number;
    // leave partial/out-of-range/empty drafts untouched until blur.
    if (/^\d+$/.test(text)) {
      const value = Number(text);
      if (value >= CODE_FONT_SIZE_MIN && value <= CODE_FONT_SIZE_MAX) {
        setPx(value);
        writeCodeFontSizePx(value);
      }
    }
  }, []);

  // Clamp and re-sync the text to the committed value. An empty or invalid
  // draft reverts to the last committed size rather than a bogus one.
  const commitDraft = useCallback(() => {
    const value = Number(draft);
    commit(Number.isFinite(value) && draft.trim() !== "" ? value : px);
  }, [commit, draft, px]);

  const atMin = px <= CODE_FONT_SIZE_MIN;
  const atMax = px >= CODE_FONT_SIZE_MAX;

  return (
    <SettingsItem entry={CODE_FONT_SIZE_ENTRY} className="flex items-center justify-between gap-6">
      <SettingsEntryLabel entry={CODE_FONT_SIZE_ENTRY} className="flex-1" note={null} />
      {/* One cohesive pill: [ −  | value px |  + ] — same shell as the UI
          font-size control. */}
      <div
        role="group"
        aria-label="Code font size"
        className={cn(
          "inline-flex h-9 shrink-0 items-stretch overflow-hidden rounded-lg border border-input bg-background transition-colors dark:bg-input",
          "focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50",
        )}
      >
        <SettingsOwner entry={CODE_FONT_SIZE_ENTRY} part="decrease">
          <StepperButton
            testId="code-font-size-dec"
            disabled={atMin}
            onClick={() => commit(px - CODE_FONT_SIZE_STEP)}
            componentId="settings.appearance.code_font_decrease"
          >
            <MinusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
        <div className="flex items-center border-x border-input px-2 tabular-nums">
          <input
            type="number"
            inputMode="numeric"
            min={CODE_FONT_SIZE_MIN}
            max={CODE_FONT_SIZE_MAX}
            step={CODE_FONT_SIZE_STEP}
            {...settingsControlProps(CODE_FONT_SIZE_ENTRY, "field")}
            data-testid="code-font-size-input"
            className="w-8 bg-transparent text-center text-ui font-medium tabular-nums outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onBlur={commitDraft}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
          <span className="ml-1 text-sm text-muted-foreground">px</span>
        </div>
        <SettingsOwner entry={CODE_FONT_SIZE_ENTRY} part="increase">
          <StepperButton
            testId="code-font-size-inc"
            disabled={atMax}
            onClick={() => commit(px + CODE_FONT_SIZE_STEP)}
            componentId="settings.appearance.code_font_increase"
          >
            <PlusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
      </div>
    </SettingsItem>
  );
}

/**
 * Code font family picker. Free-text (Cursor-style): type any monospace font
 * installed on this device; blank means the editor/terminal default (the shared
 * mono stack). Applies live and persists on every change via the code-font
 * pub/sub (see lib/codeFontPreferences.ts). Mirrors UiFontFamilyControl.
 */
function UiCodeFontFamilyControl() {
  const [family, setFamily] = useState(() => readCodeFontFamily());

  const update = useCallback((next: string) => {
    setFamily(next);
    writeCodeFontFamily(next);
  }, []);

  const isDefault = family.trim() === CODE_FONT_FAMILY_DEFAULT;

  return (
    <SettingsItem
      entry={CODE_FONT_FAMILY_ENTRY}
      role="group"
      aria-label="Code font family"
      className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-3 md:grid-cols-[minmax(0,1fr)_auto_auto]"
    >
      <SettingsEntryLabel
        entry={CODE_FONT_FAMILY_ENTRY}
        note={null}
        className="flex-1"
        description="Font for the code editor and terminal. Leave blank for the default."
      />
      {/* Reset sits left of the input so the input's right edge lines up flush
          with the size stepper above. `invisible` (not removed) at the default
          keeps the row from shifting. */}
      <div role="group" aria-label="Code font family" className="flex shrink-0 items-center gap-2">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          {...settingsControlProps(CODE_FONT_FAMILY_ENTRY, "reset")}
          data-testid="code-font-family-reset"
          disabled={isDefault}
          className={cn("h-9", isDefault && "invisible")}
          onClick={() => update(CODE_FONT_FAMILY_DEFAULT)}
          componentId="settings.appearance.code_font_family_reset"
        >
          Reset font
        </Button>
        <Input
          type="text"
          {...settingsControlProps(CODE_FONT_FAMILY_ENTRY, "field")}
          data-testid="code-font-family-input"
          placeholder="Editor default"
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          className="h-9 w-56"
          value={family}
          onChange={(e) => update(e.target.value)}
        />
      </div>
    </SettingsItem>
  );
}

/** Font weight preset shared by Monaco and xterm code surfaces. */
function UiCodeFontWeightControl() {
  const [heavier, setHeavier] = useState(() => readCodeFontWeight() === CODE_FONT_WEIGHT_HEAVIER);

  const toggle = (enabled: boolean) => {
    setHeavier(enabled);
    writeCodeFontWeight(enabled ? CODE_FONT_WEIGHT_HEAVIER : CODE_FONT_WEIGHT_NORMAL);
  };

  return (
    <SettingsItem
      entry={CODE_FONT_WEIGHT_ENTRY}
      className="flex items-center justify-between gap-6"
      data-testid="code-font-weight-control"
    >
      <SettingsEntryLabel entry={CODE_FONT_WEIGHT_ENTRY} className="flex-1" note={null} />
      <Switch
        {...settingsControlProps(CODE_FONT_WEIGHT_ENTRY, "toggle")}
        checked={heavier}
        onCheckedChange={toggle}
        data-testid="heavier-code-text-toggle"
        className="shrink-0"
        componentId="settings.appearance.heavier_code_text"
      />
    </SettingsItem>
  );
}

/** Flanking +/- segment of the font-size pill: square, ghost-hover, no border. */
function StepperButton({
  testId,
  disabled,
  onClick,
  componentId,
  children,
}: {
  testId: string;
  disabled: boolean;
  onClick: () => void;
  componentId?: string;
  children: ReactNode;
}) {
  const { trackClick } = useOmnigentAnalytics();
  const owned = useSettingsOwnership();
  return (
    <button
      type="button"
      {...owned.control()}
      data-testid={testId}
      disabled={disabled}
      onClick={() => {
        if (componentId) trackClick(componentId, "button");
        onClick();
      }}
      className={cn(
        "flex w-9 items-center justify-center text-muted-foreground transition-colors",
        "hover:bg-muted hover:text-foreground dark:hover:bg-muted/50",
        "disabled:pointer-events-none disabled:opacity-40",
      )}
    >
      {children}
    </button>
  );
}

function ShortcutsSection() {
  return (
    <Section title="Keyboard shortcuts">
      <KeyboardShortcutEditor />
    </Section>
  );
}

/**
 * Desktop-only: shows which Omnigent CLI binary the shell resolved
 * (auto-detected or a custom override). Read-only — setting a custom path is
 * done on the connect/setup screen (the trusted surface that allows free-text
 * entry); the SPA exposes no path setter. A safe "reset to auto-detected" stays
 * here since it chooses no path.
 */
function LocalCliSection() {
  const [status, setStatus] = useState<CliStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void getCliStatus().then(setStatus);
  }, []);

  const onReset = useCallback(async () => {
    setBusy(true);
    const next = await resetCliPath();
    setBusy(false);
    if (next) setStatus(next); // null only when the bridge is missing (old shell)
  }, []);

  if (status === "loading") {
    return (
      <Section title="Local CLI">
        <SettingsGroup title="CLI status">
          <p className="text-ui text-muted-foreground">Checking…</p>
        </SettingsGroup>
      </Section>
    );
  }

  return (
    <Section
      title="Local CLI"
      description="Run a local server and connect this machine as a runner with the Omnigent CLI."
    >
      <SettingsGroup title="CLI status">
        {status === null ? (
          <p className="text-ui text-muted-foreground">CLI status is unavailable.</p>
        ) : (
          <SettingsItem entry={LOCAL_CLI_ENTRY} className="flex flex-col gap-4">
            <div className="flex items-center gap-2 text-ui">
              <span
                aria-hidden
                className={cn(
                  "size-2 rounded-full",
                  status.installed ? "bg-success" : "bg-muted-foreground/40",
                )}
              />
              <span>
                {status.installed
                  ? `Found${status.version ? ` · ${status.version}` : ""}`
                  : "Not found"}
              </span>
            </div>

            {status.path ? (
              <div className="flex flex-col gap-1">
                <span className="text-sm text-muted-foreground">
                  {status.source === "configured" ? "Path (custom)" : "Path (auto-detected)"}
                </span>
                <code className="block overflow-x-auto rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
                  {status.path}
                </code>
              </div>
            ) : (
              <div className="flex flex-col gap-2">
                <p className="text-sm text-muted-foreground">
                  Install the Omnigent CLI, then set its path from the connect screen:
                </p>
                {status.installCommand && (
                  <code className="block overflow-x-auto rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
                    {status.installCommand}
                  </code>
                )}
              </div>
            )}

            {status.customizationDisabled ? (
              <p className="text-sm text-muted-foreground">
                Managed by your organization. Host enrollment uses <code>isaac omni</code>.
              </p>
            ) : (
              <>
                <p className="text-sm text-muted-foreground">
                  Set a custom path from Server → Change Server… → settings gear. This keeps
                  connected servers from changing the app's CLI binary.
                </p>

                {status.source === "configured" && (
                  <div>
                    <Button
                      {...settingsControlProps(LOCAL_CLI_ENTRY, "reset")}
                      variant="ghost"
                      size="sm"
                      disabled={busy}
                      onClick={() => void onReset()}
                    >
                      Reset to auto-detected
                    </Button>
                  </div>
                )}
              </>
            )}
          </SettingsItem>
        )}
      </SettingsGroup>
    </Section>
  );
}

function UpdatesSection() {
  const bridge = updateBridge();
  const [config, setConfig] = useState<UpdateConfig | null | "loading">("loading");
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [lastCheckError, setLastCheckError] = useState<string | null>(null);
  const [lastCheckNote, setLastCheckNote] = useState<string | null>(null);

  useEffect(() => {
    if (!bridge) {
      setConfig(null);
      return undefined;
    }
    let alive = true;
    void bridge
      .getConfig()
      .then((nextConfig) => {
        if (alive) setConfig(nextConfig);
      })
      .catch((err) => {
        console.warn("[SettingsPage] update config read failed:", err);
        if (alive) setConfig(null);
      });
    const unsubscribe = bridge.onStatus((status) => {
      if (status.state === "error-security") {
        setLastCheckNote(null);
        setLastCheckError(status.lastError ?? "Security verification failed.");
      } else if (status.state === "idle" && status.lastError) {
        setLastCheckNote(null);
        setLastCheckError(status.lastError);
      } else if (status.state === "none" && status.manualOnly) {
        setLastCheckError(null);
        setLastCheckNote("You're up to date.");
      } else if (
        status.state === "checking" ||
        status.state === "available" ||
        status.state === "none"
      ) {
        setLastCheckError(null);
        setLastCheckNote(null);
      }
    });
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [bridge]);

  const persistConfig = useCallback(
    async (patch: Partial<UpdateConfig>) => {
      if (!bridge) return;
      setSaving(true);
      try {
        const next = await bridge.setConfig(patch);
        setConfig(next);
      } finally {
        setSaving(false);
      }
    },
    [bridge],
  );

  const onCheck = useCallback(async () => {
    if (!bridge) return;
    setChecking(true);
    setLastCheckError(null);
    setLastCheckNote(null);
    try {
      await bridge.check();
    } catch (err) {
      setLastCheckError(err instanceof Error ? err.message : String(err));
    } finally {
      setChecking(false);
    }
  }, [bridge]);

  if (config === "loading") {
    return (
      <Section title="Updates">
        <SettingsGroup title="Preferences">
          <p className="text-ui text-muted-foreground">Checking…</p>
        </SettingsGroup>
      </Section>
    );
  }

  return (
    <Section title="Updates" description="Manage desktop app updates on this device.">
      {config === null ? (
        <SettingsGroup title="Preferences">
          <p className="text-ui text-muted-foreground">Update settings are unavailable.</p>
        </SettingsGroup>
      ) : (
        <div className="flex max-w-2xl flex-col gap-6">
          <SettingsGroup title="Actions" testId="settings-group-update-actions">
            <SettingsItem
              entry={CHECK_FOR_UPDATES_ENTRY}
              className="flex flex-wrap items-center gap-3"
            >
              <Button
                {...settingsControlProps(CHECK_FOR_UPDATES_ENTRY, "check")}
                onClick={() => void onCheck()}
                loading={checking}
                componentId="settings.updates.check_now"
              >
                Check for updates now
              </Button>
              {saving && <span className="text-sm text-muted-foreground">Saving…</span>}
              {lastCheckNote && (
                <span role="status" className="text-sm text-muted-foreground">
                  {lastCheckNote}
                </span>
              )}
            </SettingsItem>
          </SettingsGroup>

          <SettingsGroup title="Preferences" testId="settings-group-update-preferences">
            <SettingsItem entry={UPDATE_MODE_ENTRY}>
              <div className="flex flex-col gap-2">
                <label className="flex flex-col gap-2">
                  <span
                    id={settingsLabelId(UPDATE_MODE_ENTRY)}
                    className="text-ui font-normal md:font-medium"
                  >
                    {UPDATE_MODE_ENTRY.label}
                  </span>
                  <Select
                    value={config.mode}
                    onValueChange={(value) => void persistConfig({ mode: value as UpdateMode })}
                    disabled={saving}
                    componentId="settings.updates.mode"
                    valueHasNoPii
                  >
                    <SelectTrigger
                      {...settingsControlProps(UPDATE_MODE_ENTRY)}
                      className="w-full max-w-md"
                      data-testid="update-mode-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent {...settingsOverlayProps(UPDATE_MODE_ENTRY)}>
                      {(Object.keys(UPDATE_MODE_LABELS) as UpdateMode[]).map((mode) => (
                        <SelectItem key={mode} value={mode}>
                          {UPDATE_MODE_LABELS[mode]}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </label>
                <span
                  id={settingsDescriptionId(UPDATE_MODE_ENTRY)}
                  className="text-sm text-muted-foreground"
                >
                  {UPDATE_MODE_ENTRY.description}
                </span>
              </div>
            </SettingsItem>

            {config.deliveryMode !== "manual-download" && (
              <div className="mt-4 border-t border-border pt-4">
                <SettingsItem
                  entry={INSTALL_UPDATES_ON_QUIT_ENTRY}
                  className="flex items-center justify-between gap-4"
                >
                  <SettingsLabel
                    label={INSTALL_UPDATES_ON_QUIT_ENTRY.label}
                    labelId={settingsLabelId(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                    descriptionId={settingsDescriptionId(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                    description={INSTALL_UPDATES_ON_QUIT_ENTRY.description}
                  />
                  <Switch
                    {...settingsControlProps(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                    checked={config.autoInstall}
                    onCheckedChange={(checked) => void persistConfig({ autoInstall: checked })}
                    disabled={saving}
                    componentId="settings.updates.auto_install"
                  />
                </SettingsItem>
              </div>
            )}
          </SettingsGroup>

          {lastCheckError && (
            <div className="flex items-start gap-2 rounded-lg border border-border bg-muted/50 px-3 py-2 text-ui">
              <AlertTriangleIcon className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
              <div>
                <div className="font-medium">Last check failed</div>
                <div className="text-muted-foreground">{lastCheckError}</div>
              </div>
            </div>
          )}
        </div>
      )}
    </Section>
  );
}

function BrowserDraftsSetting() {
  const scope = useBrowserDraftScope();
  const [status, setStatus] = useState<"saving" | "cleared" | "failed">();
  useEffect(() => setStatus(undefined), [scope]);
  if (!scope) return null;
  return (
    <SettingsItem
      entry={CLEAR_BROWSER_DRAFTS_ENTRY}
      className="mt-4 space-y-2 border-t border-border pt-4"
    >
      <Button
        {...settingsControlProps(CLEAR_BROWSER_DRAFTS_ENTRY, "clear")}
        type="button"
        variant="destructive"
        size="sm"
        disabled={status === "saving"}
        onClick={() => {
          setStatus("saving");
          void clearCurrentBrowserDrafts(scope).then((cleared) =>
            setStatus(cleared ? "cleared" : "failed"),
          );
        }}
      >
        {CLEAR_BROWSER_DRAFTS_ENTRY.label}
      </Button>
      {status === "cleared" && (
        <p role="status" className="text-sm">
          {interfaceText("draftsCleared")}
        </p>
      )}
      {status === "failed" && (
        <p role="alert" className="text-sm text-destructive">
          {interfaceText("draftsClearFailed")}
        </p>
      )}
    </SettingsItem>
  );
}

function AccountSection() {
  const info = useServerInfo();
  const capabilitiesLoading = info === "loading" || isBootFallbackInfo(info);
  const accountsEnabled = info !== "loading" && info.accounts_enabled;
  const browserAnnotationsAvailable =
    info !== "loading" && info.browser_annotations_available === true;
  const connectedAppsAvailable = info !== "loading" && info.connected_apps_available === true;
  // Identity for display. Sourced from the mode-agnostic `/v1/me` probe so it
  // works under OIDC too (the accounts-only `/auth/me` doesn't exist there).
  const [me, setMe] = useState<{ id: string; is_admin: boolean } | null | "unknown">("unknown");

  // Change-password dialog state (lifted verbatim from the old AccountMenu).
  // Only used in accounts mode — OIDC identities have no local password.
  const [pwOpen, setPwOpen] = useState(false);
  const [oldPw, setOldPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [confirmPw, setConfirmPw] = useState("");
  const [pwBusy, setPwBusy] = useState(false);
  const [pwError, setPwError] = useState<string | null>(null);
  const [pwDone, setPwDone] = useState(false);

  useEffect(() => {
    if (capabilitiesLoading) return;
    let active = true;
    const update = (userId: string | null) => {
      if (!active) return;
      setMe(userId === null ? null : { id: userId, is_admin: getCurrentIsAdmin() });
    };
    const unsubscribe = subscribeIdentity(() => update(getCurrentUserId()));
    void resolveIdentity().then(update);
    return () => {
      active = false;
      unsubscribe();
    };
  }, [capabilitiesLoading]);

  const onSignOut = useCallback(() => signOutOfBrowserSession(accountsEnabled), [accountsEnabled]);

  const resetPwForm = useCallback(() => {
    setOldPw("");
    setNewPw("");
    setConfirmPw("");
    setPwError(null);
    setPwDone(false);
    setPwBusy(false);
  }, []);

  const onSubmitPassword = useCallback(async () => {
    if (newPw !== confirmPw) {
      setPwError("New passwords don't match.");
      return;
    }
    setPwBusy(true);
    setPwError(null);
    const result = await changePassword({ old_password: oldPw, new_password: newPw });
    setPwBusy(false);
    if (result.ok) {
      setPwDone(true);
      setOldPw("");
      setNewPw("");
      setConfirmPw("");
    } else {
      setPwError(result.error);
    }
  }, [oldPw, newPw, confirmPw]);

  if (me === "unknown" || me === null) {
    return <Section title="Account">{null}</Section>;
  }

  return (
    <Section title="Account">
      <div className="flex flex-col gap-6">
        <div className="flex items-center gap-3">
          <span className="flex size-10 shrink-0 items-center justify-center rounded-md border border-border">
            <UserCogIcon className="size-5" />
          </span>
          <div className="min-w-0">
            <div className="truncate font-medium">
              {me.id}
              {me.is_admin && (
                <span className="ml-1 text-sm font-normal text-muted-foreground">(admin)</span>
              )}
            </div>
          </div>
        </div>

        {/* Members / Policies used to live here as links to standalone pages.
            They're now first-class settings sub-categories in the sidebar nav
            (Admin group), so entering them keeps the settings surface put
            instead of navigating away from /settings. */}

        {connectedAppsAvailable && (
          <ConnectedAppsSettings pairingAvailable={browserAnnotationsAvailable} />
        )}

        <div className="flex flex-col gap-1">
          {/* Change password is accounts-only — an OIDC identity's password
              lives with the IdP, so there's nothing to change here. */}
          {accountsEnabled && (
            <SettingsItem entry={ACCOUNT_PASSWORD_ENTRY}>
              <Button
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "change")}
                variant="ghost"
                className="w-full justify-start gap-2"
                onClick={() => {
                  resetPwForm();
                  setPwOpen(true);
                }}
                componentId="settings.account.change_password"
              >
                <KeyRoundIcon className="size-4" /> Change password
              </Button>
            </SettingsItem>
          )}
          <SettingsItem entry={ACCOUNT_SIGN_OUT_ENTRY}>
            <Button
              {...settingsControlProps(ACCOUNT_SIGN_OUT_ENTRY, "signOut")}
              variant="ghost"
              className="w-full justify-start gap-2"
              onClick={() => void onSignOut()}
              componentId="settings.account.sign_out"
            >
              <LogOutIcon className="size-4" /> Sign out
            </Button>
          </SettingsItem>
        </div>
      </div>

      <Dialog
        open={pwOpen}
        onOpenChange={(open) => {
          setPwOpen(open);
          if (!open) resetPwForm();
        }}
      >
        <DialogContent {...settingsOverlayProps(ACCOUNT_PASSWORD_ENTRY, "change")}>
          <DialogHeader>
            <DialogTitle>Change password</DialogTitle>
            <DialogDescription>
              {pwDone
                ? "Your password has been changed."
                : "Enter your current password and choose a new one."}
            </DialogDescription>
          </DialogHeader>

          {!pwDone && (
            <form
              className="space-y-3"
              onSubmit={(e) => {
                e.preventDefault();
                void onSubmitPassword();
              }}
            >
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "currentPassword")}
                type="password"
                autoComplete="current-password"
                placeholder="Current password"
                value={oldPw}
                onChange={(e) => setOldPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "newPassword")}
                type="password"
                autoComplete="new-password"
                placeholder="New password"
                value={newPw}
                onChange={(e) => setNewPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "confirmPassword")}
                type="password"
                autoComplete="new-password"
                placeholder="Confirm new password"
                value={confirmPw}
                onChange={(e) => setConfirmPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              {pwError !== null && (
                <div
                  role="alert"
                  className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
                >
                  {pwError}
                </div>
              )}
              <DialogFooter>
                <Button
                  {...settingsControlProps(
                    ACCOUNT_PASSWORD_ENTRY,
                    "submit",
                    pwBusy ? { alternative: "busy" } : undefined,
                  )}
                  type="submit"
                  disabled={
                    pwBusy || oldPw.length === 0 || newPw.length === 0 || confirmPw.length === 0
                  }
                  componentId="settings.account.update_password"
                >
                  {pwBusy ? "Changing…" : "Change password"}
                </Button>
              </DialogFooter>
            </form>
          )}

          {pwDone && (
            <DialogFooter>
              <Button
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "done")}
                onClick={() => setPwOpen(false)}
              >
                Done
              </Button>
            </DialogFooter>
          )}
        </DialogContent>
      </Dialog>
    </Section>
  );
}

const ARCHIVED_VIEW_STORAGE_KEY = "omnigent:archived-sessions-view-v1";

type ArchivedViewPreferences = ArchiveLibraryViewState;

const DEFAULT_ARCHIVED_VIEW: ArchivedViewPreferences = {
  searchQuery: "",
  searchScope: "title",
  project: undefined,
  hostId: undefined,
  agentName: undefined,
  dateField: "archived_at",
  dateRange: "",
  agePreset: "lt30d",
  sortField: "archived_at",
  order: "desc",
};

function readArchivedViewPreferences(): ArchivedViewPreferences {
  try {
    const stored = JSON.parse(localStorage.getItem(ARCHIVED_VIEW_STORAGE_KEY) ?? "null") as
      | (Partial<ArchivedViewPreferences> & {
          createdRange?: string;
          archivedRange?: string;
        })
      | null;
    if (!stored) return DEFAULT_ARCHIVED_VIEW;
    const dateField =
      stored.dateField === "created_at" || stored.dateField === "active_at"
        ? stored.dateField
        : "archived_at";
    const legacyRange =
      typeof stored.archivedRange === "string" && stored.archivedRange
        ? stored.archivedRange
        : typeof stored.createdRange === "string"
          ? stored.createdRange
          : "";
    const storedDateRange = typeof stored.dateRange === "string" ? stored.dateRange : legacyRange;
    const dateRange = archiveDateRangeBounds(storedDateRange) ? storedDateRange : "";
    const agePreset =
      stored.agePreset === "any" ||
      stored.agePreset === "lt7d" ||
      stored.agePreset === "lt30d" ||
      stored.agePreset === "lt365d"
        ? dateRange
          ? "any"
          : stored.agePreset
        : dateRange
          ? "any"
          : "lt30d";
    return {
      ...DEFAULT_ARCHIVED_VIEW,
      ...stored,
      searchQuery: typeof stored.searchQuery === "string" ? stored.searchQuery : "",
      project: typeof stored.project === "string" ? stored.project : undefined,
      hostId: typeof stored.hostId === "string" ? stored.hostId : undefined,
      agentName: typeof stored.agentName === "string" ? stored.agentName : undefined,
      searchScope: stored.searchScope === "content" ? "content" : "title",
      dateField,
      dateRange,
      agePreset,
      sortField:
        stored.sortField === "created_at" || stored.sortField === "title"
          ? stored.sortField
          : "archived_at",
      order: stored.order === "asc" ? "asc" : "desc",
    };
  } catch {
    return DEFAULT_ARCHIVED_VIEW;
  }
}

function isArchiveLocked(conversation: Conversation): boolean {
  return conversation.labels?.[ARCHIVE_LOCK_LABEL_KEY] === "1";
}

function archivedTimestamp(
  conversation: Conversation,
  field: ArchivedDateField = "archived_at",
): number {
  if (field === "created_at") return conversation.created_at;
  return conversation.archived_at ?? archivedAtSeconds(conversation);
}

function retentionDaysToSelectValue(days: number | null): string {
  return days === null ? "never" : String(days);
}

function selectValueToRetentionDays(value: string): number | null {
  if (value === "never") return null;
  const parsed = Number.parseInt(value, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function ImportSection() {
  return (
    <Section
      title="Import sessions"
      description="Import local chats from a connected machine. Already imported sessions are skipped."
    >
      <div className="flex flex-col gap-3">
        <h2 className="text-ui font-medium">Import from a machine</h2>
        <div className="rounded-xl border border-border bg-card p-4">
          <ImportSessionsPanel />
        </div>
      </div>
    </Section>
  );
}

function ArchiveTabs({ active }: { active: "sessions" | "projects" }) {
  return (
    <SettingsItem entry={ARCHIVED_ITEMS_ENTRY}>
      <span className="sr-only">{ARCHIVED_ITEMS_ENTRY.label}</span>
      <nav aria-label="Archived items" className="flex gap-1 border-b px-3 py-2">
        <Link
          {...settingsControlProps(ARCHIVED_ITEMS_ENTRY, "sessions")}
          to="/settings/archived"
          aria-current={active === "sessions" ? "page" : undefined}
          className={cn(
            "rounded-md px-3 py-2 text-sm",
            active === "sessions"
              ? "bg-muted font-medium"
              : "text-muted-foreground hover:bg-muted/50",
          )}
        >
          Sessions
        </Link>
        <Link
          {...settingsControlProps(ARCHIVED_ITEMS_ENTRY, "projects")}
          to="/settings/archived?tab=projects"
          aria-current={active === "projects" ? "page" : undefined}
          className={cn(
            "rounded-md px-3 py-2 text-sm",
            active === "projects"
              ? "bg-muted font-medium"
              : "text-muted-foreground hover:bg-muted/50",
          )}
        >
          Projects
        </Link>
      </nav>
    </SettingsItem>
  );
}

const ARCHIVED_PROJECT_PAGE_KEY = ["projects", "archived-page"] as const;

function ArchivedProjectsPane() {
  const queryClient = useQueryClient();
  const { cursor, page, next, previous, restart } = useSettingsPageCursor();
  const {
    data,
    isLoading,
    isError,
    error: loadError,
    isFetching,
    refetch,
  } = useQuery({
    queryKey: [...ARCHIVED_PROJECT_PAGE_KEY, cursor],
    queryFn: ({ signal }) => listArchivedProjectPage(SETTINGS_PAGE_SIZE, cursor, signal),
    retry: (count, cause) => count < 3 && isRetryableRequestError(cause),
  });
  const archivedProjects = data?.data ?? [];
  const nextCursor = data?.has_more ? data.last_id : null;
  const lostCursor =
    page > 0 &&
    loadError instanceof ApiError &&
    loadError.status === 400 &&
    loadError.code === "invalid_input";
  useEffect(() => {
    if (isFetching) return;
    if (lostCursor) {
      void queryClient.invalidateQueries({
        queryKey: ARCHIVED_PROJECT_PAGE_KEY,
        refetchType: "none",
      });
      restart();
    } else if (page > 0 && data?.data.length === 0) {
      previous();
    }
  }, [page, data, isFetching, lostCursor, previous, queryClient, restart]);
  const del = useDeleteProject();
  const [deleting, setDeleting] = useState<Project | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const restore = async (project: Project) => {
    setBusyId(project.id);
    setError(null);
    try {
      await restoreProjectWithNotice(project.id, project.name, queryClient);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusyId(null);
    }
  };
  return (
    <div
      className="h-full overflow-y-auto max-md:overflow-x-hidden max-md:overscroll-x-none pt-[calc(var(--omnigent-header-height)+var(--omnigent-inset-top))]"
      data-testid="archived-projects-pane"
    >
      <ArchiveTabs active="projects" />
      <div className="mx-auto max-w-4xl px-4 py-5 md:px-8">
        <h1 className="mb-4 text-lg font-semibold">Archived projects</h1>
        {isLoading && <p className="text-sm text-muted-foreground">Loading projects…</p>}
        {isError && !lostCursor && (
          <p role="alert" className="text-sm text-destructive">
            Couldn’t load projects.{" "}
            <Button type="button" size="sm" variant="outline" onClick={() => void refetch()}>
              Retry
            </Button>
          </p>
        )}
        {error && (
          <p role="alert" className="mb-3 text-sm text-destructive">
            {error}
          </p>
        )}
        {!isLoading && !isError && page === 0 && archivedProjects.length === 0 && (
          <p className="text-sm text-muted-foreground">No archived projects.</p>
        )}
        <ul className="divide-y rounded-lg border">
          {archivedProjects.map((project) => (
            <li
              key={project.id}
              className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
            >
              <div className="min-w-0">
                <p className="truncate font-medium">{project.name}</p>
                <p className="text-xs text-muted-foreground">
                  {project.archived_at
                    ? new Date(project.archived_at * 1000).toLocaleDateString()
                    : ""}{" "}
                  · {project.archive_summary?.sessions ?? 0} sessions ·{" "}
                  {project.archive_summary?.tasks ?? 0} automations
                </p>
              </div>
              <div className="flex gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busyId === project.id}
                  onClick={() => void restore(project)}
                >
                  Restore project
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={busyId === project.id}
                  onClick={() => setDeleting(project)}
                >
                  Delete
                </Button>
              </div>
            </li>
          ))}
        </ul>
        <SettingsPager
          label="Archived project pages"
          page={page}
          hasNext={Boolean(nextCursor)}
          busy={isFetching}
          onPrevious={previous}
          onNext={() => next(nextCursor)}
        />
      </div>
      <Dialog
        open={deleting !== null}
        onOpenChange={(open) => {
          if (!open) setDeleting(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete archived project?</DialogTitle>
            <DialogDescription>
              This deletes {deleting?.name}. Its sessions will remain archived.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setDeleting(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              loading={del.isPending}
              onClick={() => {
                if (!deleting) return;
                del.mutate(
                  { id: deleting.id, name: deleting.name },
                  {
                    onSuccess: () => setDeleting(null),
                    onError: (cause) => setError(cause.message),
                  },
                );
              }}
            >
              Delete project
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function ArchivedSection() {
  const location = useLocation();
  const tab =
    new URLSearchParams(location.search).get("tab") === "projects" ? "projects" : "sessions";
  const isMobileViewport = useIsMobileViewport();
  const [selectedConversation, setSelectedConversation] = useState<Conversation | null>(null);
  const { width, containerRef, handleProps } = useResizableColumn(420, 300, 720);
  const [containerWidth, setContainerWidth] = useState<number | null>(null);
  const listFocusRef = useRef<HTMLDivElement>(null);
  const singlePane = isMobileViewport || (containerWidth !== null && containerWidth < 680);
  const listWidth =
    containerWidth === null ? width : Math.min(width, Math.max(300, containerWidth - 320));

  useEffect(() => {
    const node = containerRef.current;
    if (!node) return;
    const update = () => {
      const measured = node.getBoundingClientRect().width;
      if (measured > 0) setContainerWidth(measured);
    };
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, [containerRef]);

  useEffect(() => {
    if (singlePane) setSelectedConversation(null);
  }, [singlePane]);

  if (tab === "projects") return <ArchivedProjectsPane />;

  return (
    <div
      ref={(node) => {
        containerRef.current = node;
      }}
      className="flex h-full min-h-0 min-w-0 overflow-hidden pt-[calc(var(--omnigent-header-height)+var(--omnigent-inset-top))] pb-[var(--omnigent-inset-bottom)]"
      data-testid="archive-library"
    >
      <div
        ref={listFocusRef}
        data-testid="archive-list-pane"
        className={cn(
          "min-h-0 shrink-0 overflow-x-hidden overflow-y-auto",
          singlePane && selectedConversation ? "hidden" : singlePane && "w-full",
        )}
        style={singlePane ? undefined : { width: listWidth }}
      >
        <ArchiveTabs active="sessions" />
        <ArchivedListPane
          selectedConversationId={selectedConversation?.id ?? null}
          autoSelectFirst={!singlePane}
          onSelectConversation={setSelectedConversation}
        />
      </div>
      {!singlePane && (
        <SettingsItem entry={ARCHIVE_LIST_DIVIDER_ENTRY} className="contents">
          <span className="sr-only">{ARCHIVE_LIST_DIVIDER_ENTRY.label}</span>
          <div
            {...handleProps}
            {...settingsControlProps(ARCHIVE_LIST_DIVIDER_ENTRY, "resize")}
            title="Drag to resize the archive list and conversation."
            className="group relative w-1 shrink-0 cursor-col-resize border-x border-transparent hover:bg-primary/10"
          >
            <span className="absolute inset-y-0 left-1/2 w-px -translate-x-1/2 bg-border group-hover:bg-primary/50" />
          </div>
        </SettingsItem>
      )}
      {(!singlePane || selectedConversation) && (
        <SettingsItem
          entry={selectedConversation ? ARCHIVE_TRANSCRIPT_ENTRY : undefined}
          className="contents"
        >
          <span className="sr-only">{ARCHIVE_TRANSCRIPT_ENTRY.label}</span>
          <ArchiveTranscriptViewer
            inSettings
            conversation={selectedConversation}
            onBack={singlePane ? () => setSelectedConversation(null) : undefined}
            returnFocusRef={listFocusRef}
          />
        </SettingsItem>
      )}
    </div>
  );
}

function useLocationCheckpoint(): () => () => boolean {
  const { key } = useLocation();
  const currentKey = useRef<string | null>(key);
  useEffect(() => {
    currentKey.current = key;
    return () => {
      currentKey.current = null;
    };
  }, [key]);
  return useCallback(() => {
    const keyAtCheckpoint = currentKey.current;
    return () => keyAtCheckpoint !== null && currentKey.current === keyAtCheckpoint;
  }, []);
}

function ArchivedListPane({
  selectedConversationId,
  autoSelectFirst,
  onSelectConversation,
}: {
  selectedConversationId: string | null;
  autoSelectFirst: boolean;
  onSelectConversation: (conversation: Conversation | null) => void;
}) {
  const location = useLocation();
  const expiryControls = useRef<HTMLDetailsElement>(null);
  const locationCheckpoint = useLocationCheckpoint();
  useLayoutEffect(() => {
    const target = parseSettingsHash(location.hash);
    const part = target?.part ?? ARCHIVED_SESSIONS_ENTRY.focus;
    if (
      target?.id === ARCHIVED_SESSIONS_ENTRY.id &&
      (part === "retention" || part === "deleteExpired" || part === "expiredConfirm") &&
      expiryControls.current
    ) {
      expiryControls.current.open = true;
    }
  }, [location]);
  const [view, setView] = useState<ArchivedViewPreferences>(readArchivedViewPreferences);
  const [debouncedSearchQuery, setDebouncedSearchQuery] = useState(view.searchQuery ?? "");
  const [pageCursors, setPageCursors] = useState<(string | undefined)[]>([undefined]);
  const [retentionDays, setRetentionDays] = useState<number | null>(readRetentionDays);
  const [deleteExpiredOpen, setDeleteExpiredOpen] = useState(false);
  const bulkDelete = useBulkDeleteConversations();
  const viewerId = useViewerId();
  const paginationAnchorRef = useRef<HTMLElement>(null);
  const projectsQuery = useProjects();
  const allProjectsQuery = useQuery({
    queryKey: ["projects", "with-archived"],
    queryFn: () => listProjects({ includeArchived: true }),
  });
  const hostsQuery = useHosts({ includeSandbox: true });
  const pageNumber = pageCursors.length;
  useEffect(() => {
    const timeout = window.setTimeout(
      () => setDebouncedSearchQuery((view.searchQuery ?? "").trim()),
      250,
    );
    return () => window.clearTimeout(timeout);
  }, [view.searchQuery]);
  const queryView = useMemo(
    () => buildArchiveConversationFilters(view, debouncedSearchQuery),
    [debouncedSearchQuery, view],
  );
  const facetsQuery = useArchivedSessionFacets(queryView);
  const listQuery = useArchivedConversations(queryView, pageCursors.at(-1));
  const archived = useMemo(() => listQuery.data?.data ?? [], [listQuery.data]);
  const retentionCutoff = useMemo(
    () => (retentionDays === null ? null : Math.floor(Date.now() / 1000) - retentionDays * 86_400),
    [retentionDays],
  );
  const expiredSessions = useMemo(
    () =>
      retentionCutoff === null
        ? []
        : archived.filter((conversation) => archivedTimestamp(conversation) < retentionCutoff),
    [archived, retentionCutoff],
  );
  const deletableExpiredSessions = useMemo(
    () =>
      expiredSessions.filter((conversation) => {
        const owner = conversation.owner ?? null;
        return (owner === null || owner === viewerId) && !isArchiveLocked(conversation);
      }),
    [expiredSessions, viewerId],
  );

  useEffect(() => {
    if (listQuery.isLoading) return;
    if (archived.length === 0) {
      if (selectedConversationId !== null) onSelectConversation(null);
      return;
    }
    if (selectedConversationId === null) {
      if (autoSelectFirst) onSelectConversation(archived[0]);
      return;
    }
    const selected = archived.find((conversation) => conversation.id === selectedConversationId);
    onSelectConversation(selected ?? null);
  }, [
    archived,
    autoSelectFirst,
    listQuery.isLoading,
    onSelectConversation,
    selectedConversationId,
  ]);

  useEffect(() => {
    localStorage.setItem(ARCHIVED_VIEW_STORAGE_KEY, JSON.stringify(view));
  }, [view]);

  const updateView = useCallback((patch: Partial<ArchivedViewPreferences>) => {
    setPageCursors([undefined]);
    setView((current) => ({ ...current, ...patch }));
  }, []);

  const hostNames = useMemo(
    () => new Map((hostsQuery.data ?? []).map((host) => [host.host_id, host.name])),
    [hostsQuery.data],
  );
  const projectOptions = useMemo(() => {
    return (facetsQuery.data?.projects ?? []).map((name) => ({ value: name, label: name }));
  }, [facetsQuery.data]);
  const hostOptions = useMemo(
    () =>
      (facetsQuery.data?.hostIds ?? []).map((hostId) => ({
        value: hostId,
        label: hostNames.get(hostId) ?? hostId,
        keywords: hostId,
      })),
    [facetsQuery.data, hostNames],
  );
  const agentOptions = useMemo(
    () =>
      (facetsQuery.data?.agentNames ?? []).map((name) => ({
        value: name,
        label:
          nativeCodingAgentForAgentName(name)?.displayName ?? (name === "pi-rpc" ? "Pi" : name),
        keywords: name,
      })),
    [facetsQuery.data],
  );
  const projectNames = useMemo(
    () =>
      new Map(
        [...(projectsQuery.data ?? []), ...(allProjectsQuery.data ?? [])].map((project) => [
          project.id,
          project.name,
        ]),
      ),
    [projectsQuery.data, allProjectsQuery.data],
  );

  useEffect(() => {
    if (!facetsQuery.data) return;
    const normalize = (key: "project" | "hostId" | "agentName", options: ArchiveFilterOption[]) => {
      const current = view[key];
      if (current && !options.some((option) => option.value === current)) {
        updateView({ [key]: undefined });
      }
    };
    normalize("project", projectOptions);
    normalize("hostId", hostOptions);
    normalize("agentName", agentOptions);
  }, [agentOptions, facetsQuery.data, hostOptions, projectOptions, updateView, view]);

  // ── Bulk selection ──
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());

  const toggleSelected = useCallback((id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const selectAll = useCallback(() => {
    setSelectedIds(new Set(archived.map((c) => c.id)));
  }, [archived]);

  const deselectAll = useCallback(() => {
    setSelectedIds(new Set());
  }, []);

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectedIds(new Set());
  }, []);

  // Prune stale selections when archived list changes (rows deleted/unarchived).
  useEffect(() => {
    setSelectedIds((prev) => {
      const ids = new Set(archived.map((c) => c.id));
      const next = new Set([...prev].filter((id) => ids.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [archived]);

  useEffect(() => {
    if (
      pageCursors.length > 1 &&
      listQuery.data !== undefined &&
      !listQuery.isFetching &&
      archived.length === 0
    ) {
      setPageCursors((current) => current.slice(0, -1));
    }
  }, [archived.length, listQuery.data, listQuery.isFetching, pageCursors.length]);

  const goToPreviousPage = useCallback(() => {
    setPageCursors((current) => (current.length > 1 ? current.slice(0, -1) : current));
    paginationAnchorRef.current?.scrollIntoView({ block: "start" });
  }, []);

  const goToNextPage = useCallback(() => {
    const cursor = listQuery.data?.last_id;
    if (!listQuery.data?.has_more || !cursor) return;
    setPageCursors((current) => [...current, cursor]);
    paginationAnchorRef.current?.scrollIntoView({ block: "start" });
  }, [listQuery.data]);

  return (
    <SettingsItem entry={ARCHIVED_SESSIONS_ENTRY}>
      <section ref={paginationAnchorRef} className="scroll-mt-16" aria-label="Archived sessions">
        <div className="flex min-h-11 flex-wrap items-center gap-2 border-b px-2 py-1.5">
          <h1 className="mr-auto text-sm font-semibold">Archived sessions</h1>
          {archived.length > 0 &&
            (selectionMode ? (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "selectAll")}
                  onClick={selectAll}
                >
                  <CheckIcon className="size-3.5" /> Select visible
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "exitSelection")}
                  data-testid="archived-exit-selection"
                  onClick={exitSelectionMode}
                >
                  Exit selection
                </Button>
              </>
            ) : (
              <Button
                type="button"
                variant="outline"
                size="sm"
                {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "select")}
                data-testid="archived-toggle-selection"
                onClick={() => setSelectionMode(true)}
              >
                Select
              </Button>
            ))}
        </div>

        <ArchiveLibraryToolbar
          inSettings
          value={view}
          ageReferenceSeconds={queryView.ageReferenceSeconds}
          projectOptions={projectOptions}
          hostOptions={hostOptions}
          agentOptions={agentOptions}
          onChange={updateView}
        />

        {selectionMode && (
          <div className="px-2 pt-2">
            <ArchivedBulkActionBar
              selectedIds={selectedIds}
              allArchived={archived}
              onDeselectAll={deselectAll}
            />
          </div>
        )}

        {listQuery.isLoading ? (
          <p className="px-3 py-4 text-ui text-muted-foreground">Loading…</p>
        ) : listQuery.isError ? (
          <div className="flex items-center gap-3 px-3 py-4">
            <p className="text-ui text-muted-foreground">Couldn't load archived sessions.</p>
            <Button
              {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "retry")}
              type="button"
              variant="outline"
              size="sm"
              data-testid="archived-retry"
              onClick={() => void listQuery.refetch()}
            >
              Retry
            </Button>
          </div>
        ) : archived.length === 0 ? (
          <p className="px-3 py-4 text-ui text-muted-foreground">No archived sessions match.</p>
        ) : (
          <>
            <SettingsDataRegion entry={ARCHIVED_SESSIONS_ENTRY} region="sessions">
              <ul className="flex flex-col p-1">
                {archived.map((conv) => (
                  <ArchivedRow
                    key={conv.id}
                    conversation={conv}
                    projectName={
                      (conv.project_id ? projectNames.get(conv.project_id) : undefined) ??
                      conv.labels?.omni_project
                    }
                    archivedProject={(allProjectsQuery.data ?? []).find(
                      (project) =>
                        !!project.archived_at &&
                        (project.id === conv.project_id ||
                          (!conv.project_id && project.name === conv.labels?.omni_project)),
                    )}
                    activeProjects={(allProjectsQuery.data ?? []).filter(
                      (project) => !project.archived_at,
                    )}
                    hostName={hostNames.get(conv.host_id ?? "")}
                    cutoff={retentionCutoff}
                    selectionMode={selectionMode}
                    isSelected={selectedIds.has(conv.id)}
                    onToggleSelected={toggleSelected}
                    isActive={selectedConversationId === conv.id}
                    onOpen={onSelectConversation}
                    locationCheckpoint={locationCheckpoint}
                  />
                ))}
              </ul>
            </SettingsDataRegion>
            <SettingsPager
              label="Archived session pages"
              previousControl={settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "previousPage")}
              nextControl={settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "loadMore")}
              page={pageNumber - 1}
              hasNext={Boolean(listQuery.data?.has_more)}
              busy={listQuery.isFetching}
              testIdPrefix="archived-page"
              onPrevious={goToPreviousPage}
              onNext={goToNextPage}
            />
          </>
        )}
        <details ref={expiryControls} className="border-t px-2 py-3">
          <summary
            {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "expiry")}
            className="cursor-pointer text-sm font-medium"
          >
            Expiry &amp; deletion
          </summary>
          <div className="flex min-h-10 flex-wrap items-center gap-2 border-b px-2 py-1.5 text-xs text-muted-foreground">
            <label htmlFor="archived-retention">Mark as expired after</label>
            <Select
              value={retentionDaysToSelectValue(retentionDays)}
              onValueChange={(value) => {
                const days = selectValueToRetentionDays(value);
                setRetentionDays(days);
                writeRetentionDays(days);
              }}
            >
              <SelectTrigger
                id="archived-retention"
                {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "retention")}
                data-testid="archived-retention"
                className="h-8 w-32 text-xs"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent
                {...settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, "retention")}
                position="popper"
                align="start"
              >
                {ARCHIVED_RETENTION_OPTIONS.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {expiredSessions.length > 0 && (
              <span className="ml-auto flex items-center gap-1 text-destructive">
                <ClockIcon className="size-3.5" />
                {expiredSessions.length} expired on this page
              </span>
            )}
            {deletableExpiredSessions.length > 0 && (
              <Button
                type="button"
                variant="destructive"
                size="sm"
                {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "deleteExpired")}
                data-testid="delete-expired"
                disabled={bulkDelete.isPending}
                onClick={() => setDeleteExpiredOpen(true)}
              >
                Delete expired
              </Button>
            )}
          </div>
        </details>

        <Dialog open={deleteExpiredOpen} onOpenChange={setDeleteExpiredOpen}>
          <DialogContent {...settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, "deleteExpired")}>
            <DialogHeader>
              <DialogTitle>Delete expired sessions?</DialogTitle>
              <DialogDescription>
                {deletableExpiredSessions.length === 1
                  ? "1 owned archived session"
                  : deletableExpiredSessions.length + " owned archived sessions"}{" "}
                older than {retentionDays} days on this page will be permanently deleted. Locked and
                shared sessions are skipped. This cannot be undone.
                {listQuery.data?.has_more && (
                  <span className="mt-2 block text-sm">
                    More matching archived sessions exist on later pages; review those pages
                    separately.
                  </span>
                )}
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button
                type="button"
                variant="ghost"
                data-settings-dialog-action="Cancel"
                onClick={() => setDeleteExpiredOpen(false)}
                disabled={bulkDelete.isPending}
              >
                Cancel
              </Button>
              <Button
                {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "expiredConfirm", {
                  runtime: String(deletableExpiredSessions.length),
                  variant: deletableExpiredSessions.length === 1 ? "one" : undefined,
                })}
                type="button"
                variant="destructive"
                disabled={bulkDelete.isPending}
                onClick={() => {
                  bulkDelete.mutate({
                    ids: deletableExpiredSessions.map((conversation) => conversation.id),
                  });
                  setDeleteExpiredOpen(false);
                }}
              >
                Delete{" "}
                {deletableExpiredSessions.length === 1
                  ? "1 session"
                  : deletableExpiredSessions.length + " sessions"}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </section>
    </SettingsItem>
  );
}

/**
 * Bulk action bar for the archived-sessions settings section. Modeled on the
 * sidebar's BulkActionBar but scoped to archived rows — offers Delete and
 * Unarchive, plus Select all / Deselect all / exit controls.
 */
function ArchivedBulkActionBar({
  selectedIds,
  allArchived,
  onDeselectAll,
}: {
  selectedIds: Set<string>;
  allArchived: Conversation[];
  onDeselectAll: () => void;
}) {
  const bulkArchive = useBulkArchiveConversations();
  const bulkLock = useBulkArchiveLockConversations();
  const bulkDelete = useBulkDeleteConversations();
  const viewerId = useViewerId();

  const ownedSelected = useMemo(() => {
    return allArchived.filter((c) => {
      if (!selectedIds.has(c.id)) return false;
      const owner = c.owner ?? null;
      return owner === null || owner === viewerId;
    });
  }, [allArchived, selectedIds, viewerId]);

  const count = selectedIds.size;
  const deletableSelected = ownedSelected.filter((conversation) => !isArchiveLocked(conversation));
  const deleteCommentsLine = bulkCommentsDeleteLine(
    deletableSelected.reduce(
      (total, conversation) => total + (conversation.comments_count ?? 0),
      0,
    ),
  );
  const unlock = ownedSelected.length > 0 && ownedSelected.every(isArchiveLocked);
  const isBusy = bulkArchive.isPending || bulkLock.isPending || bulkDelete.isPending;
  const [confirmAction, setConfirmAction] = useState<"lock" | "unarchive" | "delete" | null>(null);

  function applyConfirmedAction() {
    const ids = ownedSelected.map((conversation) => conversation.id);
    if (confirmAction === "unarchive") {
      bulkArchive.mutate({ ids, archived: false }, { onSuccess: onDeselectAll });
    } else if (confirmAction === "lock") {
      bulkLock.mutate({ ids, locked: !unlock }, { onSuccess: onDeselectAll });
    } else if (confirmAction === "delete") {
      bulkDelete.mutate(
        { ids: deletableSelected.map((conversation) => conversation.id) },
        { onSuccess: onDeselectAll },
      );
    }
    setConfirmAction(null);
  }

  const dialogTitle =
    confirmAction === "delete"
      ? `Delete ${deletableSelected.length} session(s)?`
      : confirmAction === "unarchive"
        ? `Unarchive ${ownedSelected.length} session(s)?`
        : `${unlock ? "Unlock" : "Lock"} ${ownedSelected.length} session(s)?`;

  return (
    <>
      <div className="mb-3 flex min-h-10 flex-wrap items-center gap-1.5 rounded-md border bg-muted/50 px-2 py-1.5">
        <span className="mr-auto text-sm text-muted-foreground">
          {count === 0 ? "None selected" : `${count} selected`}
        </span>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              aria-label={unlock ? "Unlock selected sessions" : "Lock selected sessions"}
              disabled={isBusy || ownedSelected.length === 0}
              onClick={() => setConfirmAction("lock")}
              data-testid="archived-bulk-lock"
            >
              {unlock ? <UnlockIcon className="size-3.5" /> : <LockIcon className="size-3.5" />}
            </Button>
          </TooltipTrigger>
          <TooltipContent>{unlock ? "Unlock selected" : "Lock selected"}</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              aria-label={`Unarchive ${ownedSelected.length} selected session${ownedSelected.length === 1 ? "" : "s"}`}
              disabled={isBusy || ownedSelected.length === 0}
              onClick={() => setConfirmAction("unarchive")}
              data-settings-control={settingsControlId(ARCHIVED_SESSIONS_ENTRY, "bulkUnarchive")}
              data-testid="archived-bulk-unarchive"
            >
              {bulkArchive.isPending ? (
                <Loader2Icon className="size-3 animate-spin" />
              ) : (
                <ArchiveRestoreIcon className="size-3.5" />
              )}
            </Button>
          </TooltipTrigger>
          <TooltipContent>Unarchive selected</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              className="text-destructive"
              aria-label="Delete selected sessions"
              disabled={isBusy || deletableSelected.length === 0}
              onClick={() => setConfirmAction("delete")}
              data-settings-control={settingsControlId(ARCHIVED_SESSIONS_ENTRY, "bulkDelete")}
              data-testid="archived-bulk-delete"
            >
              {bulkDelete.isPending ? (
                <Loader2Icon className="size-3 animate-spin" />
              ) : (
                <Trash2Icon className="size-3.5" />
              )}
            </Button>
          </TooltipTrigger>
          <TooltipContent>
            Delete selected
            {ownedSelected.length !== deletableSelected.length ? " (locked skipped)" : ""}
          </TooltipContent>
        </Tooltip>

        {(bulkArchive.isError || bulkLock.isError || bulkDelete.isError) && (
          <p className="text-xs text-destructive" role="alert">
            Some actions failed.
          </p>
        )}
      </div>

      <Dialog
        open={confirmAction !== null}
        onOpenChange={(open) => !open && setConfirmAction(null)}
      >
        <DialogContent
          {...(confirmAction === "delete"
            ? settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, "bulkDelete")
            : {})}
        >
          <DialogHeader>
            <DialogTitle>{dialogTitle}</DialogTitle>
            <DialogDescription>
              {confirmAction === "delete"
                ? `Permanently removes session history. ${ownedSelected.length - deletableSelected.length} locked session(s) skipped.`
                : confirmAction === "unarchive"
                  ? "Returns the selected sessions to the sidebar."
                  : unlock
                    ? "Removes deletion protection."
                    : "Protects the selected sessions from deletion."}
            </DialogDescription>
          </DialogHeader>
          {confirmAction === "delete" && deleteCommentsLine !== null && (
            <p className="text-sm text-muted-foreground">{deleteCommentsLine}</p>
          )}
          <DialogFooter>
            <Button
              data-settings-dialog-action="Cancel"
              type="button"
              variant="ghost"
              onClick={() => setConfirmAction(null)}
              disabled={isBusy}
            >
              Cancel
            </Button>
            <Button
              {...(confirmAction === "delete"
                ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "bulkConfirm")
                : {})}
              type="button"
              variant={confirmAction === "delete" ? "destructive" : "default"}
              onClick={applyConfirmedAction}
              disabled={isBusy}
            >
              Confirm
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/**
 * One archived-session row. Its primary control opens the read-only transcript;
 * in selection mode the same control toggles its checkbox.
 * Unarchive navigates to the restored session once the PATCH lands.
 */
function ArchivedRow({
  conversation,
  projectName,
  archivedProject,
  activeProjects,
  hostName,
  cutoff,
  selectionMode,
  isSelected,
  onToggleSelected,
  isActive,
  onOpen,
  locationCheckpoint,
}: {
  conversation: Conversation;
  projectName?: string;
  archivedProject?: Project;
  activeProjects: Project[];
  hostName?: string;
  cutoff: number | null;
  selectionMode: boolean;
  isSelected: boolean;
  onToggleSelected: (id: string) => void;
  isActive: boolean;
  onOpen: (conversation: Conversation) => void;
  locationCheckpoint: () => () => boolean;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [moving, setMoving] = useState(false);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [restoreBusy, setRestoreBusy] = useState(false);
  const archive = useArchiveConversation();
  const archiveLock = useArchiveLockConversation();
  const del = useStopAndDeleteConversation();
  const [deleteOpen, setDeleteOpen] = useState(false);
  // Unhandled comments die with the session; fetch them when the delete
  // confirmation opens so the dialog can name the count.
  const { data: deleteComments } = useComments(deleteOpen ? conversation.id : undefined);
  const deleteCommentsLine = unhandledCommentsDeleteLine(deleteComments ?? []);
  const label = conversationDisplayLabel(conversation);
  const locked = isArchiveLocked(conversation);
  const busy = archive.isPending || archiveLock.isPending || del.isPending;
  const archivedAtMs = archivedTimestamp(conversation) * 1000;
  const isExpired = cutoff !== null && archivedAtMs < cutoff * 1000;
  const resolvedHostName =
    hostName ??
    (conversation.host_id
      ? /^[0-9a-f]{32}$/i.test(conversation.host_id) ||
        /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(conversation.host_id)
        ? "Unavailable host"
        : conversation.host_id
      : "Host not recorded");
  const resolvedAgentName = conversation.agent_name
    ? (nativeCodingAgentForAgentName(conversation.agent_name)?.displayName ??
      (conversation.agent_name === "pi-rpc" ? "Pi" : conversation.agent_name))
    : "Agent not recorded";
  const matchCount = conversation.search_match_count ?? (conversation.search_match ? 1 : 0);

  const moveAndRestore = async (projectId: string) => {
    setRestoreBusy(true);
    setRestoreError(null);
    try {
      const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(conversation.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: projectId,
          archived: false,
          labels: { omni_project: "" },
        }),
      });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      await invalidateProjectArchiveQueries(queryClient);
      setMoving(false);
      navigate(`/c/${conversation.id}`);
    } catch (cause) {
      setRestoreError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setRestoreBusy(false);
    }
  };

  return (
    <li
      data-testid="archived-row"
      data-settings-region-row
      data-active={isActive || undefined}
      className={cn(
        "group relative flex items-center gap-2 rounded-md border border-transparent hover:border-border hover:bg-muted/60 max-md:flex-wrap max-md:border-border/60 max-md:bg-muted/20",
        isActive && !selectionMode && "border-primary/30 bg-primary/5",
        isSelected && "bg-muted",
      )}
      onClick={(event) => {
        if (selectionMode && event.target === event.currentTarget) {
          onToggleSelected(conversation.id);
        }
      }}
    >
      <button
        type="button"
        data-testid="archived-open-session"
        data-settings-row-action="open"
        aria-selected={isActive && !selectionMode}
        aria-pressed={selectionMode ? isSelected : undefined}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-2.5 py-2 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
        onClick={() => (selectionMode ? onToggleSelected(conversation.id) : onOpen(conversation))}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !selectionMode) {
            event.preventDefault();
            onOpen(conversation);
            window.setTimeout(
              () =>
                document.querySelector<HTMLElement>('[data-testid="archive-transcript"]')?.focus(),
              0,
            );
            return;
          }
          if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
          event.preventDefault();
          const rows = [
            ...(event.currentTarget
              .closest("ul")
              ?.querySelectorAll<HTMLButtonElement>('[data-testid="archived-open-session"]') ?? []),
          ];
          const index = rows.indexOf(event.currentTarget);
          rows[index + (event.key === "ArrowDown" ? 1 : -1)]?.focus();
        }}
      >
        {selectionMode && (
          <span className="flex shrink-0 items-center">
            {isSelected ? (
              <SquareCheckIcon className="size-4 text-primary" />
            ) : (
              <SquareIcon className="size-4 text-muted-foreground" />
            )}
          </span>
        )}
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="truncate text-sm font-medium" title={label}>
              {label}
            </span>
            {conversation.storage_tier === "cold" && (
              <span className="shrink-0 rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                Cold
              </span>
            )}
            {conversation.storage_tier === "cold" && conversation.archive_month && (
              <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                {conversation.archive_month}
              </span>
            )}
            {projectName && (
              <span className="max-w-28 shrink-0 truncate rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                {projectName}
              </span>
            )}
            {isExpired && (
              <span className="shrink-0 rounded bg-destructive/10 px-1.5 py-0.5 text-[10px] font-medium text-destructive">
                Expired
              </span>
            )}
          </div>
          <div
            className="mt-0.5 flex min-w-0 items-center gap-1.5 truncate text-[11px] text-muted-foreground"
            data-testid="archived-context"
          >
            <span className="truncate" title={conversation.host_id ?? resolvedHostName}>
              {resolvedHostName}
            </span>
            <span aria-hidden="true">·</span>
            <span className="truncate" title={resolvedAgentName}>
              {resolvedAgentName}
            </span>
            <span aria-hidden="true">·</span>
            <time
              className="shrink-0"
              dateTime={new Date(archivedAtMs).toISOString()}
              title={`Archived ${new Date(archivedAtMs).toLocaleString("en-US")}`}
            >
              {new Date(archivedAtMs).toLocaleDateString("en-US", {
                month: "short",
                day: "numeric",
              })}
            </time>
            {conversation.search_match && (
              <span className="shrink-0 text-info">· {matchCount} content match</span>
            )}
          </div>
        </div>
      </button>
      {!selectionMode && conversation.storage_tier === "cold" ? (
        <div className="flex shrink-0 items-center gap-1 pr-2">
          <Button asChild type="button" variant="outline" size="sm">
            <Link
              data-settings-row-action="coldDetail"
              to={coldSessionRoute(
                conversation.archive_month,
                conversation.root_id ?? conversation.id,
              )}
            >
              Cold detail
            </Link>
          </Button>
        </div>
      ) : (
        !selectionMode && (
          <div className="flex shrink-0 items-center gap-1 max-md:mr-14 max-md:ml-auto">
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="max-md:size-11"
                  aria-label={locked ? "Unlock session" : "Lock session"}
                  data-settings-row-action={locked ? "unlock" : "lock"}
                  data-testid="archive-lock-toggle"
                  disabled={busy}
                  onClick={() => archiveLock.mutate({ id: conversation.id, locked: !locked })}
                >
                  {locked ? <LockIcon className="size-4" /> : <UnlockIcon className="size-4" />}
                </Button>
              </TooltipTrigger>
              <TooltipContent>
                {locked ? "Locked · delete protected" : "Protect from delete"}
              </TooltipContent>
            </Tooltip>
            <Tooltip>
              <TooltipTrigger asChild>
                <span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    className="max-md:size-11"
                    aria-label="Delete session"
                    data-settings-row-action="delete"
                    data-testid="delete-archived"
                    disabled={busy || locked}
                    onClick={() => setDeleteOpen(true)}
                  >
                    <Trash2Icon className="size-4 text-destructive" />
                  </Button>
                </span>
              </TooltipTrigger>
              <TooltipContent>
                {locked ? "Unlock before deleting" : "Delete permanently"}
              </TooltipContent>
            </Tooltip>
            {archivedProject ? (
              <div className="flex flex-wrap items-center gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={restoreBusy}
                  onClick={() =>
                    void restoreProjectWithNotice(
                      archivedProject.id,
                      archivedProject.name,
                      queryClient,
                    ).catch((cause) =>
                      setRestoreError(cause instanceof Error ? cause.message : String(cause)),
                    )
                  }
                >
                  Restore project
                </Button>
                <PickerShell
                  title="Move and restore session"
                  open={moving}
                  onOpenChange={setMoving}
                  trigger={
                    <Button type="button" size="sm" variant="outline" disabled={restoreBusy}>
                      Move and restore…
                    </Button>
                  }
                >
                  <SelectionList
                    mode="single"
                    items={activeProjects.map((project) => ({
                      id: project.id,
                      label: project.name,
                    }))}
                    value={null}
                    onChange={(id) => {
                      if (id) void moveAndRestore(id);
                    }}
                    searchLabel="Search projects"
                  />
                </PickerShell>
              </div>
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    className="dark:bg-secondary dark:hover:bg-secondary/80 max-md:size-11"
                    aria-label="Unarchive session"
                    data-settings-row-action="unarchive"
                    data-testid="unarchive-conversation"
                    disabled={busy}
                    onClick={() => {
                      const stillOnArchived = locationCheckpoint();
                      void archive.mutateAsync({ id: conversation.id, archived: false }).then(
                        () => {
                          if (stillOnArchived()) navigate(`/c/${conversation.id}`);
                        },
                        () => undefined,
                      );
                    }}
                  >
                    <ArchiveRestoreIcon className="size-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>Unarchive</TooltipContent>
              </Tooltip>
            )}
          </div>
        )
      )}
      {restoreError && (
        <p role="alert" className="w-full px-2 text-xs text-destructive">
          {restoreError}
        </p>
      )}

      <Dialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <DialogContent {...settingsRowOverlayProps(ARCHIVED_SESSIONS_ENTRY, "sessions", "delete")}>
          <DialogHeader>
            <DialogTitle>Delete session?</DialogTitle>
            <DialogDescription>
              <span className="font-medium break-all">{label}</span> and all of its history will be
              removed. This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          {deleteCommentsLine !== null && (
            <p className="text-sm text-muted-foreground">{deleteCommentsLine}</p>
          )}
          <DialogFooter>
            <Button
              data-settings-row-action="cancel"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={del.isPending}
            >
              Cancel
            </Button>
            <Button
              data-settings-row-action="delete"
              variant="destructive"
              disabled={del.isPending}
              onClick={() => {
                del.mutate({ id: conversation.id });
                setDeleteOpen(false);
              }}
            >
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </li>
  );
}
