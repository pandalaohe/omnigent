import {
  addNestedSessionDraft,
  updateNestedSessionDraft,
  removeNestedSessionDraft,
} from "@/lib/nestedSessionDrafts";
import { PROMPT_APPEND_PARAM, SPACE_START_PARAM } from "@/spaces/host/spacePages";
import { landingDraftKey, landingDrafts, ownedLandingDraft } from "./landingDrafts";
import { useSiblingSessionDestinations } from "@/hooks/useSharing";
import { useLoadedConversations } from "@/hooks/useSidebarData";
import { NewChatChoiceNotice } from "@/pages/settings/sessionChoice/NewChatChoiceNotice";
import { useStableCallback } from "@/hooks/useStableCallback";
import { useComposerContext } from "@/hooks/useComposerContext";
import { useSlashCompletion } from "@/hooks/useSlashCompletion";
import { useMcpRegistrySelection } from "@/hooks/useMcpRegistry";
import { McpRegistryLaunchPicker } from "./McpRegistryLaunchPicker";
import {
  HarnessPicker,
  HarnessPickerEntry,
  HarnessPickerConfigPage,
  HarnessPickerSubContent,
} from "@/components/composer/HarnessPicker";
import {
  lazy,
  type ReactNode,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { HostTerminalLink } from "@/components/HostTerminalLink";
import { MAIN_CANVAS_ID } from "@/canvas/canvasLayout";
import { CANVAS_QUERY_PARAM, canvasLocation } from "@/canvas/canvasNavigation";
import { projectHomePath } from "@/projectHome/projectHomeNavigation";
import { MobileHeaderControlPortal, SessionControlPortal } from "./MobileHeaderControlsSlot";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import {
  ComposerWorkspaceBar,
  ComposerWorkspaceTrigger,
  ComposerHostTrigger,
  ComposerPermissionPicker,
  ComposerSpeedPicker,
  ComposerConfigTooltipRows,
  ComposerMenuTooltip,
} from "@/components/composer/ComposerControls";
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { ComposerPromptSnippetsButton } from "@/components/composer/ComposerPromptSnippetsButton";
import { PromptSnippetsPicker } from "@/components/composer/PromptSnippetsPicker";
import { WorkflowDialog } from "@/components/composer/WorkflowDialog";
import { type SavedWorkflow, useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import {
  filterWorkflowSkills,
  offersWorkflow,
  savedWorkflowMessage,
  workflowMessage,
} from "@/lib/workflow";
import {
  COMPOSER_HARNESS_MENU_SIZE,
  HarnessMenuNavigationLabel,
  PickerSectionHeader,
} from "@/components/composer/HarnessMenuRow";
import {
  ComposerConfigSections,
  type ComposerConfigSection,
} from "@/components/composer/ComposerConfigSections";
import { useComposerConfigCycleHotkeys } from "@/hooks/useComposerConfigCycleHotkeys";
import { buildFusionSections } from "@/components/composer/fusionSections";
import {
  compactModelTriggerLabel,
  nativeModelTooltip,
  normalizeEffortLabel,
} from "@/lib/composerModelLabel";
import {
  applyCodexApprovalSelection,
  codexCreateApprovalOptions,
} from "@/lib/codexApprovalOptions";
import {
  CODEX_CONFIGURED_PERMISSION_OPTION,
  CODEX_CONFIGURED_PERMISSIONS_LABEL_KEY,
} from "@/lib/codexApprovalMode";
import {
  ChatComposer,
  COMPOSER_COLUMN_WIDTH,
  COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
  ComposerFeedbackRow,
  ComposerSendButton,
} from "@/components/composer/ChatComposer";
import { useRequestedComposerEngine } from "@/components/composer/engine/composerEnginePolicy";
import {
  isComposerTargetFocused,
  isComposerTextarea,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import {
  SHELL_MENTION_REFUSAL,
  useComposerHighlight,
} from "@/components/composer/composerHighlight";
import {
  SandboxProfilePicker,
  useSandboxProfileCatalog,
  type SandboxProfileSelection,
} from "@/components/SandboxProfilePicker";
import { SANDBOX_PROFILES_QUERY_KEY } from "@/lib/sandboxProfilesApi";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  MonitorCloudIcon,
  CircleHelpIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  GitBranchIcon,
  FileTextIcon,
  FolderGit2Icon,
  FolderIcon,
  FolderOpenIcon,
  PlusIcon,
  RefreshCwIcon,
  ShuffleIcon,
  WandSparklesIcon,
  TriangleAlertIcon,
  XIcon,
} from "lucide-react";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { defaultLevelLabel } from "@/components/ui/level-meter";
import { Spinner } from "@/components/ui/spinner";
import { ComposerAgentIcon } from "@/components/composer/ComposerAgentIcon";
import { showToast } from "@/components/ui/toast";
import {
  CLAUDE_NATIVE_EFFORTS,
  PI_NATIVE_EFFORTS,
  EFFORT_SELECT_NONE,
  EFFORT_UNAVAILABLE_PLACEHOLDER,
  MODEL_SELECT_DEFAULT,
  MODEL_SELECT_SMART,
  defaultModelLabel,
  nativeEffortOptions,
  nativeModelLabel,
} from "@/components/HarnessConfigControls";
import { ProjectLandingIcon } from "@/components/ProjectIconPicker";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuCheckboxItem,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuItem } from "@/components/ui/menu-item";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { authenticatedFetch, getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { backgroundSessionTitlesRequestHeaders } from "@/lib/backgroundSessionTitlesPreferences";
import { timezoneRequestHeaders } from "@/lib/timezones";
import { composerContextToLabels } from "@/lib/composerContextAdapters";
import { managedSandboxHostId } from "@/lib/managedSandboxHost";
import { randomUUID } from "@/lib/randomUUID";
import { sessionRoutingHostId, setSessionHost } from "@/lib/sessionHost";
import { readSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import {
  composerPartsFromProjection,
  composerPartsToText,
  legacyComposerParts,
  normalizeComposerParts,
} from "@/lib/composerContent";
import { ComposerAttachments } from "@/components/ComposerAttachments";
import {
  assignLabels,
  attachmentBadges,
  bindDraft,
  deleteTokenAt,
  focusTokenInComposer,
  insertTokenFiles,
  labelOf,
  reconcileLabels,
  removeFileTokens,
  tokenAt,
  tokenText,
} from "@/lib/composerTokens";
import { recordOptimisticTitle } from "@/lib/optimisticTitles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  MAX_SANDBOX_REPOS,
  SANDBOX_WORKSPACE_LENGTH_MESSAGE,
  composeSandboxWorkspaces,
  deriveRepoName,
  isValidSandboxBranch,
  isValidSandboxRepoUrl,
  isValidSandboxWorkspaceLength,
} from "@/lib/sandboxRepositories";

export {
  SANDBOX_REPO_LABEL_KEY,
  composeSandboxWorkspace,
  composeSandboxWorkspaces,
  deriveRepoName,
  isValidSandboxRepoUrl,
  splitSandboxWorkspace,
} from "@/lib/sandboxRepositories";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { HarnessFixDialog } from "@/pages/settings/HarnessFixDialog";
import { applyHarnessFixResult, harnessFixMode, harnessStatus } from "@/lib/harnessFix";
import { HarnessSetupDialog } from "@/shell/HarnessSetupDialog";
import {
  harnessReadinessOnHost,
  harnessUnavailableReasonOnHost,
  harnessUnconfiguredOnHost,
  harnessWarningBadgeText,
  isCodexHarness,
  isNativeCursorHarness,
  isNativeOpenCodeHarness,
  MIN_TMUX_VERSION,
  skillInvocationPrefix,
  supportsNativeShellInput,
} from "@/lib/harnessSetup";

// Re-exported for tests that import the readiness helpers from this module.
export { harnessUnavailableReasonOnHost, harnessUnconfiguredOnHost, harnessWarningBadgeText };
import {
  isFeatureEnabled,
  pickerCuration,
  sandboxOptionLabel,
  sandboxProviderOptions,
  sandboxProfilesEnabled,
} from "@/lib/capabilities";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { useHeading, usePoweredBy } from "@/lib/branding";
import {
  isSlashCommandText,
  matchSlashCommandInvocation,
  skillDisplayNames,
  skillMenuDescription,
  SlashCommandMenu,
} from "@/components/SlashCommandMenu";
import {
  type PendingInitialPrompt,
  beginLocalConversation,
  hasPendingLocalMessage,
  hydrateLocalConversation,
  removeLocalConversation,
  setPendingInitialPrompt,
} from "@/store/chatStore";
import { markSessionCreated } from "@/store/interactionTelemetry";
import {
  beginSessionCreation,
  noteSessionCreatedHere,
  noteSessionCreationFailed,
  noteFirstInputAccepted,
} from "@/lib/sessionCreations";
import { useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { appendPromptHistoryEntry } from "@/hooks/usePromptHistory";
import { DesktopWindowContext, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { MODEL_PICKER_KEYS, useModelPickerHotkey } from "@/hooks/useModelPickerHotkey";
import { usePromptSnippetHotkeys } from "@/hooks/usePromptSnippetHotkeys";
import { insertComposerText } from "@/lib/composerText";
import { type PromptSnippet, usePromptSnippets } from "@/lib/promptSnippetPreferences";
import { CliCommandBlock, renderTextWithInlineCode } from "./CliCommandBlock";
import { isAbsoluteHostPath, isNavigablePath, parentOf } from "./WorkspacePicker";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";
import { RecentWorkspaceList } from "./RecentWorkspaceList";
import {
  WORKTREE_RADIO_SELECTOR_INPUT_CLASS,
  WORKTREE_RADIO_SELECTOR_ROW_CLASS,
  WorktreeRadioRow,
  worktreeDisplayName,
} from "./WorktreeRadioRow";
import {
  initialPrefillState,
  prefillDone,
  projectPrefillStep,
  projectRepository,
  type ProjectPrefillConfig,
  type ProjectPrefillState,
} from "./projectPrefill";
import { callingLastContext, resolveCallingSeed } from "@/lib/callingDefaultsSeed";
import { readCallingLast, recordCallingLast, callingDefaultHasModels } from "@/lib/callingDefaults";
import { HelpTip } from "@/components/HelpTip";
import { PromptNotSent } from "@/components/PromptNotSent";
import { listCallingDefaultCatalogs, type CallingDefaultsProblem } from "@/lib/callingDefaultsApi";
import { callingDefaultCatalogQueryKey } from "@/lib/callingDefaultCatalogQuery";
import { interfaceText } from "@/lib/interfaceText";
import { getCliServerUrl, getOmnigentHostConfig, getOmnigentServerIdentity } from "@/lib/host";
import { quoteShellArgument } from "@/lib/shell";
import { readLastAgentId, writeLastAgentId } from "@/lib/agentPreferences";
import {
  readLastHostChoice,
  writeLastHostChoice,
  readLastSandboxProvider,
  writeLastSandboxProvider,
  SANDBOX_HOST_CHOICE,
} from "@/lib/hostPreferences";
import {
  readLastHarness,
  resolveHarnessPreference,
  writeLastHarness,
} from "@/lib/harnessPreferences";
import { readHideUnconfiguredHarnesses } from "@/lib/harnessVisibilityPreferences";
import { useHiddenPickerAgents } from "@/hooks/useHiddenPickerAgents";
import { readDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { useAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  type LastSandboxRepo,
  readLastSandboxRepos,
  writeLastSandboxRepos,
} from "@/lib/repoPreferences";
import { readLastSandboxProfile, writeLastSandboxProfile } from "@/lib/sandboxProfilePreferences";
import { readHarnessOptions, writeHarnessOption, type HarnessOptions } from "@/lib/modePreferences";
import {
  getNewChatPickerCacheKey,
  readNewChatPermissionCache,
  readNewChatPickerCache,
  readNewChatPickerOptionsCache,
  readNewChatWorkspaceCache,
  writeNewChatPermissionCache,
  writeNewChatPickerCache,
  writeNewChatPickerOptionsCache,
  writeNewChatWorkspaceCache,
  type NewChatPermissionPreview,
  type NewChatPickerPreview,
  type NewChatPickerOptions,
  type NewChatWorkspacePreview,
} from "@/lib/newChatPickerCache";
import {
  AUTO_HARNESS_DESCRIPTION,
  AUTO_HARNESS_ID,
  AUTO_NATIVE_HARNESS_ID,
  isAcpHarness,
  isAutoHarness,
  SMART_ROUTING_LABEL,
  useBrainHarnessLabels,
  useHarnessCapabilities,
} from "@/lib/agentLabels";
import {
  ACP_HOST_TIER_OPTIONS,
  acpPermissionOptionDescription,
  sessionDefaultModeOptions,
  sessionModeHandler,
  type HarnessCapabilityMap,
} from "@/lib/sessionDefaultModes";
import {
  SMART_ROUTING_ARMS,
  hostBacksHarnessWithGateway,
  smartRoutingDroppedMessage,
  smartRoutingSourceFor,
  smartRoutingUnavailableReason,
  type SmartRoutingUnavailableCause,
} from "@/lib/smartRoutingAvailability";
import {
  isSdkAgent,
  partitionAgentsByKind,
  partitionPickerEntries,
  sdkProductVendor,
  selectableSessionAgents,
} from "@/lib/agentGrouping";
import { resolvePinnedAgentIds, useAgentPins } from "@/lib/agentPins";
import { rankHostPickerEntries } from "@/lib/harnessRanking";
import { useProjectHostAgents } from "@/lib/projectHostAgents";
import { cn } from "@/lib/utils";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { isCurrentServerLocal } from "@/lib/serverOrigin";
import {
  isNativeCodingAgent,
  nativeAgentHasCapability,
  nativeCodingAgentForAvailableAgent,
  nativeWrapperLabelsForAgent,
} from "@/lib/nativeCodingAgents";
import {
  CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  CLAUDE_NATIVE_PERMISSION_MODES,
} from "@/lib/claudePermissionMode";
import { sdkInitialPermissionMode, sdkPermissionOptions } from "@/lib/sdkPermissionModes";
import {
  effectiveCatalogModelFor,
  effectivePermissionOptions,
  isCatalogModelAvailable,
  mappedModelForHarness,
  useAgentControls,
} from "@/lib/agentControlsApi";
import {
  AGY_NATIVE_DEFAULT_PERMISSION_TIER,
  normalizeAgyPermissionTier,
  AGY_NATIVE_PERMISSION_TIERS,
  AGY_NATIVE_FULL_PERMISSION_TIER,
  PI_PERMISSION_TIERS,
  normalizePiPermissionTier,
  AUTO_PERMISSION_MODE,
  CODEX_NATIVE_APPROVAL_MODES,
  CODEX_NATIVE_BYPASS_APPROVAL_OPTION,
  CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
  CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
  CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
  CURSOR_NATIVE_DEFAULT_EXEC_MODE,
  CURSOR_NATIVE_EXEC_MODES,
  DEVIN_NATIVE_DEFAULT_PERMISSION_MODE,
  DEVIN_NATIVE_PERMISSION_MODES,
} from "@/lib/nativeHarnessModes";
import {
  fetchHostsNow,
  refreshHostModelOptions,
  useHostModelOptions,
  useHosts,
  withoutSandboxHosts,
  type Host,
} from "@/hooks/useHosts";
import { defaultSpeedForModel, reconcileSpeed, speedOptionsForModel } from "@/lib/speedTiers";
import { CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY } from "@/lib/codexPlanMode";
import {
  sandboxModelOptionsKey,
  useSandboxUnsupportedAgents,
} from "@/hooks/useSandboxModelOptions";
import {
  newSandboxModelOptions,
  noReachableModelsMessage,
  useNewSandboxModelCatalog,
} from "@/hooks/useNewSandboxModelCatalog";
import { markSandboxLaunch } from "@/hooks/useSandboxLaunchSelectionCheck";
import { useSkills } from "@/hooks/useSkills";
import { useOnboardingRunnerHost } from "@/hooks/useOnboardingRunnerHost";
import { findConnectedArcaHost, readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";
import {
  connectArcaHost,
  controlHost,
  getDesktopFeatures,
  getHostIdentity,
  isElectronShell,
  onHostStatusChanged,
  type HostIdentity,
} from "@/lib/nativeBridge";
import { SshConnectForm, useSshConnectAvailable } from "./SshConnectForm";
import { projectBlockedAgents } from "@/lib/projectAgentBlocks";
import {
  fetchUserAgents,
  USER_AGENTS_QUERY_KEY,
  useAvailableAgents,
  prefetchAvailableAgentDetails,
  type AvailableAgent,
} from "@/hooks/useAvailableAgents";
import { useAutoGrowTextarea } from "@/hooks/useAutoGrowTextarea";
import { readLastCreatedWorkspace, writeLastCreatedWorkspace } from "@/lib/lastCreatedWorkspace";
import { useComposerAttachments } from "@/hooks/useComposerAttachments";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import {
  useRecentHarnesses,
  useRecentIds,
  useRecentPickerEntries,
  RECENT_AGENTS_KEY,
  RECENT_SDK_KEY,
} from "@/hooks/useRecentHarnesses";
import { useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { useHostFilesystem, type HostFilesystemEntry } from "@/hooks/useHostFilesystem";
import {
  matchWorktree,
  useHostWorktrees,
  useVerifiedGitWorktrees,
  type HostWorktree,
} from "@/hooks/useHostWorktrees";
import {
  useAppShellSidebarOpen,
  useNativeServerSwitcherForMainSurface,
} from "@/hooks/useNativeServerSwitcher";
import { useSessionNavigationPreferences } from "@/hooks/useSessionNavigationPreferences";
import type { WorkspaceFile } from "@/hooks/useWorkspaceChangedFiles";
import type { Conversation, ProjectSummary } from "@/hooks/useConversations";
import { effectiveWorktree, type NativeModelOption } from "@/lib/types";
import { codexEffortLevelsForModel } from "@/lib/codexNativeModels";
import {
  effortLevelsFor,
  startEffortLevelsFor,
  reconcileStartEffortOnModelChange,
} from "@/lib/modelEffortOptions";
import {
  currentFusionCombo,
  fusionModelLabel,
  fusionOption,
  isFusionModelUid,
} from "@/lib/devinFusion";
import { modelConfigurationSourceRows } from "@/lib/modelConfigurationSource";
import {
  useProjectConfig,
  useProjectHostRoots,
  useProjects,
  moveConversationToProject,
  PROJECT_LABEL_KEY,
} from "@/hooks/useConversations";
import type { SessionListWireItem } from "@/lib/sessionListCache";
import { getProjectCollaboration } from "@/lib/projectsApi";
import { nextPushedSession } from "@/lib/sessionUpdatesSocket";
import { CLIENT_CREATE_TOKEN_LABEL, newTempConversation } from "@/lib/tempConversationId";
import { FileMentionMenu } from "@/components/FileMentionMenu";
import { FileDropOverlay } from "@/components/FileDropOverlay";
import { useMentionBrowser } from "@/hooks/useMentionBrowser";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import {
  MENTION_SEARCH_DEBOUNCE_MS,
  useSessionMentionEntries,
} from "@/hooks/useSessionMentionEntries";
import {
  composerInlineMentions,
  expandMentionTokens,
  presentMentions,
  type TaggedMentions,
  withSessionMentionHint,
  detectMentionAt,
  type MentionState,
  parseMentionToken,
  rankMentionEntries,
} from "@/lib/composerMentions";
import { BrandLogo } from "@/components/BrandLogo";
import { PoweredByOmnigent } from "@/components/PoweredByOmnigent";
import { SkillPills } from "@/components/SkillPills";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import type { CostControlMode } from "@/components/CostRoutingControl";
import {
  ARIA_MOD_KEY,
  composerSendShortcutKeys,
  CompactShortcutKeys,
  KeyboardShortcutTooltipContent,
} from "@/components/KeyboardShortcut";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { CreateAgentDialog } from "./CreateAgentDialog";
import { AgentBadge } from "@/components/AgentBadge";
import { AgentNameTag } from "@/components/AgentNameTag";
import { useAgentBadgePreferences } from "@/hooks/useAgentBadgePreferences";
import { agentBadgeFor } from "@/lib/agentBadgePreferences";
import { AgentEditor, BuiltinAgentView } from "@/components/AgentEditor";
import {
  AGENT_TEMPLATE_LABEL,
  CUSTOM_AGENTS_QUERY_KEY,
  customAgentBundle,
  customAgentForPicker,
  useCustomAgents,
  type CustomAgent,
  type CustomAgentDetail,
} from "@/lib/customAgentsApi";
import { writeNewSessionTarget } from "@/lib/newSessionTarget";
import { useComposerPresentation, type ComposerAppPage } from "./composerPresentation";
import { panelAllowsHost, panelDestinations } from "./floatingComposer/panelDestinations";
import { buildAgentBundle, type AgentBundleInput } from "@/lib/agentBundle";
import { installAgentBundle } from "@/lib/agentsApi";
import {
  createBundledSession,
  launchRunner,
  getSessionSlim,
  PERMISSION_TIERS_PROTOCOL_HEADERS,
} from "@/lib/sessionsApi";
import { promoteSessionDraft, recoverFailedSessionDraft } from "@/lib/sessionDrafts";
import {
  NEW_SESSION_HANDOFF_PARAM,
  forgetNewSessionHandoff,
  newSessionLocation,
  peekNewSessionHandoff,
} from "@/lib/newSessionHandoff";

const LazyProjectSettingsDialog = lazy(() =>
  import("./ProjectSettingsDialog").then((m) => ({ default: m.ProjectSettingsDialog })),
);

// Re-exported for the composer and settings, whose import paths predate the
// leaf module extraction.
export { ComposerAgentIcon };

// Short picker-row blurbs — the spec descriptions are long paragraphs that
// truncate badly in the dropdown; other dialogs keep the server values.
const AGENT_PICKER_DESCRIPTIONS: Record<string, string> = {
  polly: "Multi-agent coding",
  debby: "Multi-agent debate",
};

// Agents whose bundled skills render as always-visible pills under the
// landing composer. Deliberately an allowlist while the pattern proves
// out — other agents keep the "/" menu as the only skill surface.
const SKILL_PILL_AGENTS = new Set(["polly", "debby"]);

function createdHarnessOptions({
  harness,
  supportsPermissionMode,
  supportsApprovalMode,
  supportsCursorMode,
  supportsAgyPermissionTier,
  supportsGenericPermission,
  supportsDevinMode,
  supportsModelPicker,
  supportsEffortPicker,
  permissionMode,
  approvalMode,
  bypassSandbox,
  cursorExecMode,
  agySkipMode,
  devinPermissionMode,
  pickedModel,
  pickedEffort,
  pickedSpeed,
  smartRoutingEligible,
  costControlMode,
}: {
  harness: string | null;
  supportsPermissionMode: boolean;
  supportsApprovalMode: boolean;
  supportsCursorMode: boolean;
  supportsAgyPermissionTier: boolean;
  supportsGenericPermission: boolean;
  supportsDevinMode: boolean;
  supportsModelPicker: boolean;
  supportsEffortPicker: boolean;
  permissionMode: string;
  approvalMode: string;
  bypassSandbox: boolean;
  cursorExecMode: string;
  agySkipMode: string;
  devinPermissionMode: string;
  pickedModel: string;
  pickedEffort: string;
  pickedSpeed: string;
  smartRoutingEligible: boolean;
  costControlMode: CostControlMode;
}): HarnessOptions | null {
  if (harness === null) return null;

  const options: HarnessOptions = {};
  if (supportsModelPicker) options.model = pickedModel;
  if (supportsEffortPicker && !supportsPermissionMode) options.effort = pickedEffort;
  if (harness === "codex" || harness === "codex-native") options.speed = pickedSpeed;
  if (supportsPermissionMode) {
    options.mode = permissionMode;
    options.effort = pickedEffort;
  } else if (supportsApprovalMode) {
    options.mode = bypassSandbox ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE : approvalMode;
  } else if (supportsCursorMode) {
    options.mode = cursorExecMode;
  } else if (supportsAgyPermissionTier) {
    options.mode = agySkipMode;
    options.model = pickedModel;
    options.effort = pickedEffort;
  } else if (supportsGenericPermission) {
    options.mode = permissionMode;
  } else if (supportsDevinMode) {
    // Devin's permission mode rides `terminal_launch_args`, not the gated
    // `permission_mode` field, so it is remembered like any other mode knob.
    options.mode = devinPermissionMode;
    options.model = pickedModel;
    options.effort = pickedEffort;
  }

  if (smartRoutingEligible) {
    options.routing = costControlMode === "on" ? "on" : "off";
  }
  return Object.keys(options).length > 0 ? options : null;
}

/** Resolve the effective concrete catalog model id for capabilities/effort/speed checks. */
function resolveEffectiveSelectionModel({
  rows,
  candidate,
  harness,
  agentControls,
  serverMapsCatalogDefault,
  sandboxDefaultModel,
  serverDefaultModel,
}: {
  rows: readonly NativeModelOption[];
  candidate: string | null | undefined;
  harness: string | null | undefined;
  agentControls: ReturnType<typeof useAgentControls>["data"] | null;
  serverMapsCatalogDefault: boolean;
  sandboxDefaultModel: string | null | undefined;
  serverDefaultModel: string | null | undefined;
}): string | undefined {
  if (candidate) {
    return effectiveCatalogModelFor(rows, agentControls, harness, candidate) || candidate;
  }
  if (serverMapsCatalogDefault) {
    const raw = rows.find((option) => option.isDefault)?.id ?? sandboxDefaultModel;
    return raw ? effectiveCatalogModelFor(rows, agentControls, harness, raw) || raw : undefined;
  }
  if (serverDefaultModel) {
    return (
      rows.find((option) => option.id === serverDefaultModel || option.model === serverDefaultModel)
        ?.id ?? serverDefaultModel
    );
  }
  return rows.find((option) => option.isDefault)?.id;
}

/** Use a local-friendly label only when the desktop shell proves the host id is this machine. */
export function displayNameForHost(
  host: Pick<Host, "host_id" | "name">,
  thisMachineHostId: string | null,
  userAgent: string,
): string {
  if (thisMachineHostId === null || host.host_id !== thisMachineHostId) return host.name;
  return localMachineLabel(userAgent, host.name);
}

/** Name the current device without claiming a platform the browser cannot identify. */
export function localMachineLabel(userAgent: string, fallback = "This machine"): string {
  if (/iPhone/i.test(userAgent)) return "This iPhone";
  if (/iPad/i.test(userAgent)) return "This iPad";
  if (/Android/i.test(userAgent)) return "This Android";
  if (/Windows/i.test(userAgent)) return "This Windows";
  if (/Macintosh|Mac OS X/i.test(userAgent)) return "This Mac";
  if (/Linux|X11/i.test(userAgent)) return "This machine";
  return fallback;
}

/** Resolve this machine exactly from Electron, or conservatively from a local single-host server. */
export function resolveThisMachineHostId(
  desktopHostId: string | null,
  serverIsLocal: boolean,
  onlineHostIds: readonly string[],
): string | null {
  if (desktopHostId !== null) return desktopHostId;
  return serverIsLocal && onlineHostIds.length === 1 ? onlineHostIds[0] : null;
}

function HostOption({
  host,
  displayName = host.name,
  subtitle,
  action,
  cloud = false,
}: {
  host: Host;
  displayName?: string;
  subtitle?: string;
  action?: ReactNode;
  cloud?: boolean;
}) {
  const isOnline = host.status === "online";
  return (
    <span className="flex w-full min-w-0 items-center gap-1">
      <span className="flex size-4 shrink-0 items-center justify-center">
        {cloud ? (
          <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
        ) : (
          <span
            aria-hidden
            className={cn(
              "size-2 rounded-full",
              isOnline ? "bg-success" : "border-[1.5px] border-muted-foreground",
            )}
          />
        )}
      </span>
      <span className="min-w-0 flex-1 truncate">
        {displayName}
        {displayName !== host.name && (
          <span className="text-xs text-muted-foreground"> • {host.name}</span>
        )}
        {subtitle && <span className="text-xs text-muted-foreground"> • {subtitle}</span>}
      </span>
      {action}
      <span className="sr-only">{host.status}</span>
    </span>
  );
}

function ConnectingText({ className }: { className?: string }) {
  return (
    <span className={className}>
      Connecting<span className="animate-pulse">…</span>
    </span>
  );
}

export function ConnectHostInstructions({
  serverUrl,
  label,
  onSshConnected,
}: {
  serverUrl: string;
  label?: string;
  /** After the desktop shell connects a machine over SSH, with its host id. */
  onSshConnected?: (hostId: string) => void;
}) {
  // Managed servers add the Lakebox connect path. Other builds show only the
  // plain `omni host` command. Driven by /v1/info.
  const info = useServerInfo();
  // "loading" counts as no managed hints until the probe resolves, so the
  // Lakebox option never flashes in.
  const databricksFeatures = info !== "loading" && info.databricks_features;
  const quotedServerUrl = quoteShellArgument(serverUrl);
  const sshConnectAvailable = useSshConnectAvailable();
  return (
    <div className="flex flex-col gap-4 rounded-lg border border-dashed border-border p-4">
      {label && <p className="text-sm text-muted-foreground">{label}</p>}
      {databricksFeatures ? (
        <Tabs defaultValue="local" componentId="new_chat.host_tabs">
          <TabsList className="w-full">
            <TabsTrigger value="local" className="text-sm">
              Local machine
            </TabsTrigger>
            <TabsTrigger value="lakebox" className="text-sm">
              Databricks Lakebox
            </TabsTrigger>
          </TabsList>
          <TabsContent value="local">
            <CliCommandBlock
              command={`omni host --server ${quotedServerUrl}`}
              testIdPrefix="connect-host"
            />
          </TabsContent>
          <TabsContent value="lakebox" className="flex flex-col gap-1.5">
            <CliCommandBlock
              command="omni sandbox create --provider lakebox"
              testIdPrefix="connect-lakebox-create"
            />
            <CliCommandBlock
              command={`omni sandbox connect --provider lakebox --sandbox-id <id> --server ${quotedServerUrl}`}
              testIdPrefix="connect-lakebox-connect"
            />
          </TabsContent>
        </Tabs>
      ) : (
        <CliCommandBlock
          command={`omni host --server ${quotedServerUrl}`}
          testIdPrefix="connect-host"
        />
      )}
      {sshConnectAvailable && <SshConnectForm onConnected={onSshConnected} />}
    </div>
  );
}

/**
 * Return true when ``workspace`` is acceptable to send to the backend.
 *
 * Per designs/SESSION_WORKSPACE_SELECTION.md: only fully-absolute
 * POSIX or Windows paths are accepted. Tilde-prefixed and
 * relative paths are rejected because the server never expands ``~``
 * — that's the host's job, and the workspace request body must be
 * an unambiguous absolute path. Empty / whitespace-only input is
 * also rejected so the submit button is disabled until the user
 * has typed something usable.
 *
 * @param workspace Value the user typed in the workspace input.
 * @returns true when ``workspace.trimStart()`` is absolute for the target host.
 */
export function isValidWorkspace(workspace: string): boolean {
  return isAbsoluteHostPath(workspace.trimStart());
}

/**
 * Normalize a host filesystem path for equality comparison.
 *
 * Trims leading whitespace and strips trailing slashes so ``"/repo/"`` and
 * ``"/repo"`` compare equal, preserving the root ``"/"``. Blank/whitespace
 * input returns ``null`` (no path), never the root. Lexical only — no ``..``
 * or symlink resolution — which suffices because the server stores canonical
 * absolute workspaces, so a freshly typed absolute path matches directly.
 *
 * @param path A host path, e.g. ``"/opt/work/repo/"``.
 * @returns The normalized path, e.g. ``"/opt/work/repo"``; ``null`` for blank.
 */
export function normalizeWorkspacePath(path: string): string | null {
  const trimmed = path.trimStart();
  if (trimmed === "") return null;
  if (/^[A-Za-z]:[\\/]+$/.test(trimmed)) {
    return `${trimmed.slice(0, 2)}\\`;
  }
  const stripped = trimmed.replace(/[\\/]+$/, "");
  // All-slashes input (e.g. "///") collapses to the root.
  return stripped === "" ? "/" : stripped;
}

/**
 * Shorten an absolute path to its last two segments with a leading
 * ellipsis, so worktree rows show the disambiguating tail (e.g.
 * ``"…/myrepo-worktrees/feature-x"``) instead of a shared prefix that
 * truncates to the same string for every entry.
 *
 * @param path Absolute path, e.g. ``"/opt/work/myrepo-worktrees/feature-x"``.
 * @returns The tail, prefixed with ``"…/"`` when segments were dropped;
 *   the original path when it already has two or fewer segments.
 */
export function worktreePathTail(path: string): string {
  const segments = path.replace(/\/+$/, "").split("/").filter(Boolean);
  if (segments.length <= 2) return path;
  return `…/${segments.slice(-2).join("/")}`;
}

interface ComposerWorktreeHeaderInput {
  workspace: string;
  worktrees: HostWorktree[];
  worktreesResolved: boolean;
  branchName: string;
  autoSeededBranch: string;
}

export interface ComposerWorktreeHeaderState {
  repositoryLabel: string;
  branchLabel: string;
  branchDescription: string;
}

export function composerWorktreeHeaderState({
  workspace,
  worktrees,
  worktreesResolved,
  branchName,
  autoSeededBranch,
}: ComposerWorktreeHeaderInput): ComposerWorktreeHeaderState {
  const currentWorktrees = worktreesResolved ? worktrees : [];
  const mainWorktree = currentWorktrees.find((worktree) => worktree.is_main) ?? null;
  const selectedWorktree = matchWorktree(currentWorktrees, workspace);
  const selectedDirectoryLabel =
    workspace.split("/").filter(Boolean).pop() ?? (workspace.trim() || "Working directory");
  const repositoryLabel =
    mainWorktree?.path.split("/").filter(Boolean).pop() ?? selectedDirectoryLabel;
  const requestedBranch = branchName.trim();
  const autoGeneratedRequest =
    requestedBranch !== "" && requestedBranch === autoSeededBranch.trim();

  if (requestedBranch !== "") {
    return {
      repositoryLabel,
      branchLabel: requestedBranch,
      branchDescription: autoGeneratedRequest
        ? `New auto-generated worktree branch: ${requestedBranch}`
        : `New worktree branch: ${requestedBranch}`,
    };
  }

  if (!worktreesResolved) {
    return {
      repositoryLabel: selectedDirectoryLabel,
      branchLabel: "None",
      branchDescription: "Worktree status loading",
    };
  }

  if (selectedWorktree !== null && !selectedWorktree.is_main) {
    if (selectedWorktree.detached || selectedWorktree.branch === null) {
      return {
        repositoryLabel,
        branchLabel: worktreeDisplayName(selectedWorktree.path),
        branchDescription: `Existing detached worktree: ${selectedWorktree.path}`,
      };
    }
    return {
      repositoryLabel,
      branchLabel: worktreeDisplayName(selectedWorktree.path),
      branchDescription: `Existing worktree branch: ${selectedWorktree.branch}`,
    };
  }

  if (selectedWorktree?.is_main) {
    const mainState = selectedWorktree.detached
      ? "detached main repository"
      : `main repository${selectedWorktree.branch ? ` branch: ${selectedWorktree.branch}` : ""}`;
    return {
      repositoryLabel,
      branchLabel: "None",
      branchDescription: `Create or select a worktree from ${mainState}`,
    };
  }

  return {
    repositoryLabel,
    branchLabel: "None",
    branchDescription: "Create or select a worktree",
  };
}

/**
 * Existing sessions that would share an on-disk working directory with a new
 * session created in ``workspace`` on ``hostId``.
 *
 * Matches on host plus normalized effective worktree: a session whose recorded
 * ``worktree`` (else its ``workspace``) equals the picked directory works in
 * that same directory. A project-entry session whose launch directory is the
 * entry therefore only matches when the picked directory is its worktree, and
 * entry sessions with different worktrees never conflict with each other.
 *
 * Only *connected* sessions count — ``isRunnerOnline(s.id)`` must hold. An
 * offline or unbound session has no live process that could write the
 * directory, so it isn't a conflict. The caller backs this predicate with
 * the shared runner-health poll — the same ``/health`` signal as the
 * sidebar's connectivity dots — so the hint agrees with what the sidebar
 * shows.
 * Deleted sessions (≈ openui's archived) are already filtered out
 * server-side. An errored (``failed``) session whose runner is still online
 * counts, mirroring openui: only *disconnected* agents are excluded, not
 * merely errored ones.
 *
 * Returns ``[]`` when ``hostId`` is unset or ``workspace`` is blank.
 *
 * @param sessions The caller's sessions from ``useDirectorySessions``.
 * @param hostId The selected host id, or ``null`` when none is picked.
 * @param workspace The picked absolute directory, e.g. ``"/opt/work/repo"``.
 * @param isRunnerOnline Predicate: is this session's runner online right now?
 *   Backed by the shared runner-health poll in the component.
 * @returns Matching connected sessions; callers use ``.length`` for the count.
 */
export function sessionsSharingDirectory(
  sessions: Conversation[],
  hostId: string | null,
  workspace: string,
  isRunnerOnline: (sessionId: string) => boolean,
): Conversation[] {
  if (!hostId) return [];
  const target = normalizeWorkspacePath(workspace);
  if (target === null) return [];
  // TODO: headless agents (no `os_env`, no filesystem access) still get a
  // workspace via the web flow, so they count here — a false positive, since
  // they can't write. SessionListItem doesn't expose filesystem capability to
  // filter on; revisit (expose a flag + skip them) if headless agents with
  // working directories become common.
  return sessions.filter((s) => {
    const dir = effectiveWorktree(s);
    return (
      s.host_id === hostId &&
      dir != null &&
      normalizeWorkspacePath(dir) === target &&
      // Only a session whose runner is actually online has a live process
      // that could write here — same connectivity signal as the sidebar.
      isRunnerOnline(s.id)
    );
  });
}

/**
 * Best-effort human-readable message for a failed POST /v1/sessions.
 *
 * Recognizes the OmnigentError shape (``{error: {message}}``) and
 * FastAPI's ``{detail}``; falls back to the status code otherwise.
 *
 * @param res Non-OK response from the session-create call.
 * @returns A message to show the user; falls back to the status code
 *   when the body isn't a recognizable error shape.
 */
export async function describeCreateError(res: Response): Promise<string> {
  try {
    const body: unknown = await res.json();
    if (body && typeof body === "object") {
      // FastAPI HTTPException → {detail}; OpenResponses → {error:{message}}.
      const b = body as Record<string, unknown>;
      if (typeof b.detail === "string") return b.detail;
      if (
        b.detail &&
        typeof b.detail === "object" &&
        "message" in b.detail &&
        typeof b.detail.message === "string"
      ) {
        return b.detail.message;
      }
      if (
        Array.isArray(b.detail) &&
        b.detail.length > 0 &&
        typeof (b.detail[0] as Record<string, unknown>)?.msg === "string"
      ) {
        return (b.detail[0] as Record<string, unknown>).msg as string;
      }
      if (typeof b.message === "string") return b.message;
      const err = b.error;
      if (typeof err === "string") return err;
      if (
        err &&
        typeof err === "object" &&
        typeof (err as Record<string, unknown>).message === "string"
      ) {
        return (err as Record<string, unknown>).message as string;
      }
    }
  } catch {
    // Non-JSON body — fall through to the generic message.
  }
  return `Couldn't create the session (HTTP ${res.status}).`;
}

/**
 * The pre-feature "run omni setup" guidance (ReactNode), shown under the
 * composer when the UI-driven setup feature is OFF.
 *
 * The ``needs-auth`` / ``binary-missing`` copy is Codex-specific ("run codex
 * login" / "set OMNIGENT_CODEX_PATH"), so it's gated on {@link isCodexHarness}.
 * Other harnesses that report those structured reasons (claude-native /
 * opencode-native now do) fall through to the generic "run omni setup"
 * message — matching the pre-feature behavior, where only Codex ever produced
 * these reasons and everything else showed the generic text.
 */
function harnessWarningMessage(
  agentName: string | undefined,
  hostName: string | undefined,
  reason: string | null,
  harness: string | null | undefined,
): ReactNode {
  if (reason === "platform-unsupported") {
    return (
      <>
        {agentName} runs a native terminal, which {hostName} (Windows) can&apos;t host — pick an SDK
        agent for this host.
      </>
    );
  }
  const isCodex = !!harness && isCodexHarness(harness);
  if (reason === "needs-auth" && isCodex) {
    return (
      <>
        {agentName} needs Codex authentication on {hostName} — run <code>codex login</code> on that
        machine.
      </>
    );
  }
  if (reason === "needs-auth" && !!harness && isNativeCursorHarness(harness)) {
    return (
      <>
        {agentName} needs Cursor login on {hostName} — run <code>cursor-agent login</code> on that
        machine.
      </>
    );
  }
  // OpenCode 2.x ships as a new npm package; an in-place 1.x upgrade can't reach it.
  if (reason === "version-too-low" && !!harness && isNativeOpenCodeHarness(harness)) {
    return (
      <>
        {agentName} needs OpenCode 2.0 on {hostName} — run{" "}
        <code>npm i -g @opencode/cli@2.0.32</code> (after <code>npm rm -g opencode-ai</code>) or{" "}
        <code>omni setup</code> on that machine.
      </>
    );
  }
  // Native harnesses run in tmux on the host. The desktop app keeps the PATH it
  // started with, so a tmux installed later may need an app restart to be seen.
  if (reason === "tmux-unavailable") {
    return (
      <>
        {agentName} needs tmux {MIN_TMUX_VERSION} or newer on {hostName}. Install it (macOS:{" "}
        <code>brew install tmux</code>), then check again. If Omnigent still can&apos;t find it,
        quit and reopen the Omnigent app.
      </>
    );
  }
  // ``version-too-low`` is a uniform state across all CLI harnesses now that
  // the server checks supported version ranges. Keep the message generic so
  // the user is nudged toward setup rather than being told the CLI is missing.
  if (reason === "version-too-low") {
    return (
      <>
        {agentName} has an outdated CLI on {hostName} — run <code>omni setup</code>, or upgrade the
        CLI directly on that machine.
      </>
    );
  }
  if (reason === "cli-unresponsive") {
    return (
      <>
        {agentName}&apos;s CLI on {hostName} did not respond to a version check — run it on that
        machine and finish any setup prompt it shows.
      </>
    );
  }
  return (
    <>
      {agentName} isn&apos;t configured on {hostName} — run <code>omni setup</code> on that machine.
    </>
  );
}

/**
 * Amber "harness not ready on this host" notice under the composer, for the
 * currently-selected agent (case A: surfaced without opening the picker).
 *
 * Gated on the setup feature: when OFF, renders the original "run omnigent
 * setup" guidance so the flag-off UI is unchanged. When ON, offers a "Set up
 * <agent>" action that repairs native agents on user hosts in place, or opens
 * the setup checklist for other agents and managed hosts. An unresponsive CLI
 * keeps its timeout explanation, since setup would not change it.
 */
function HarnessSetupNotice({
  agentName,
  hostName,
  harness,
  reason,
  featureEnabled,
  onSetup,
}: {
  agentName: string | undefined;
  hostName: string | undefined;
  harness: string | null | undefined;
  reason: string | null;
  featureEnabled: boolean;
  onSetup: () => void;
}) {
  const { trackClick } = useOmnigentAnalytics();
  return (
    <p
      // pl-2 lines the icon up with the chips tray directly above (which has
      // pl-2), so the notice reads as part of the composer, not indented left.
      className="flex items-center gap-2 pl-2 text-sm text-amber-600 dark:text-amber-500"
      data-testid="new-chat-landing-harness-warning"
    >
      <TriangleAlertIcon className="size-3.5 shrink-0" />
      {featureEnabled && reason !== "platform-unsupported" && reason !== "cli-unresponsive" ? (
        <>
          <span>
            {agentName} isn&apos;t ready on {hostName}.
          </span>
          {/* Compact bordered chip — small enough to sit on the sentence's line
              (h-5, text-sm), so it reads as part of the notice. */}
          <button
            type="button"
            data-testid="new-chat-landing-harness-setup"
            className="inline-flex h-5 shrink-0 items-center rounded-md border border-amber-300 px-2 text-sm font-medium text-amber-700 hover:bg-amber-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-amber-400 dark:border-amber-500/40 dark:text-amber-400 dark:hover:bg-amber-500/20"
            onClick={() => {
              trackClick("new_chat.setup", "button");
              onSetup();
            }}
          >
            Set up {agentName}
          </button>
        </>
      ) : (
        <span>{harnessWarningMessage(agentName, hostName, reason, harness)}</span>
      )}
    </p>
  );
}

/**
 * Sanitize a user-typed initial prompt before it is sent.
 *
 * Strips C0/C1 control characters that could corrupt a terminal
 * agent's input when the runner injects the text via ``tmux
 * send-keys`` (Claude Code / Codex native), while preserving newlines
 * (``\n``) and tabs (``\t``) so multi-line prompts survive. Mirrors
 * openui's server-side terminal-input sanitization. Preserve Markdown
 * indentation; whitespace-only prompts still collapse to "".
 *
 * @param prompt Raw textarea value the user typed, e.g.
 *   ``"read the README\nand summarize"``.
 * @returns The sanitized prompt; ``""`` when there's nothing to send.
 */
export function sanitizeInitialPrompt(prompt: string): string {
  // Intentional control-char class: strips C0 (\x00-\x1f) and C1
  // (\x7f-\x9f) ranges EXCEPT \t (\x09) and \n (\x0a), which multi-line
  // prompts need. The control chars in the class are the point of the
  // rule, so suppress no-control-regex here (oxlint honors this).
  // eslint-disable-next-line no-control-regex
  const sanitized = prompt.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
  return isSlashCommandText(sanitized) ? sanitized.trim() : sanitized.trimEnd();
}

/**
 * Match a first message against the available bundled and host skills.
 *
 * The message must be ``/`` plus an available skill's full name (which may
 * contain spaces or punctuation), followed by nothing or by whitespace and
 * args that may carry anything, including paths and URLs, e.g.
 * ``"/review-pr https://github.com/..."``. File paths like ``/etc/hosts``
 * never match because no skill has that name; unknown commands are sent as
 * plain text.
 *
 * @param text The sanitized first message, e.g. ``"/review-pr 123"``.
 * @param skills The chosen agent's bundled skills and the selected host's catalog.
 * @returns The skill name and argument string, or ``null`` when the
 *   text is not an invocation of an available skill.
 */
export function matchSkillInvocation(
  text: string,
  skills: readonly { name: string }[],
): { name: string; args: string } | null {
  const match = matchSlashCommandInvocation(
    text,
    skills.map((s) => `/${s.name}`),
  );
  return match && { name: match.command.slice(1), args: match.args };
}

/**
 * Derive a host's home directory from a listing of its home contents.
 *
 * The filesystem endpoint returns home's entries with absolute paths (e.g.
 * ``"/Users/you/projects"``), so home is the parent of any entry. Returns
 * ``null`` for an empty listing — a literally empty home dir is the one case
 * this can't resolve, and the caller falls back to a blank field (the picker
 * still opens straight onto home).
 *
 * @param entries Entries from listing the host's home directory.
 * @returns The home directory path, or ``null`` when it can't be derived.
 */
export function deriveHomeDir(entries: HostFilesystemEntry[]): string | null {
  const first = entries[0];
  if (!first) return null;
  return parentOf(first.path);
}

/**
 * The home-page ("/") landing composer.
 *
 * Owns session creation end-to-end: the textarea is the first message and the
 * workspace shell plus the compact host, permission, and agent controls supply
 * every required parameter. Hitting send POSTs /v1/sessions and
 * navigates to the new session — there is no modal.
 */

function visibleModelLabel(label: string): string {
  return label.replaceAll("`", "");
}

const EMPTY_HARNESS_TRIGGER_DETAILS: readonly { label: string; value: string }[] = [];
type ModelCatalogAvailability = "available" | "unavailable" | "unknown";

function agentHasModelSettings(
  agent: AvailableAgent | undefined,
  capabilities: HarnessCapabilityMap,
): boolean {
  return (
    nativeAgentHasCapability(agent, "modelPicker") ||
    // devinMode owns Devin's own Model + Effort rows (see nativeCodingAgents).
    nativeAgentHasCapability(agent, "devinMode") ||
    (agent?.harness != null && callingDefaultHasModels(agent.harness, capabilities)) ||
    nativeCodingAgentForAvailableAgent(agent)?.harness === "codex-native"
  );
}

function agentHasAdvancedSettings(
  agent: AvailableAgent | undefined,
  brainHarnessLabels: Readonly<Record<string, string>>,
): boolean {
  return (
    agent?.harness != null &&
    agent.harness in brainHarnessLabels &&
    !nativeAgentHasCapability(agent, "permissionMode") &&
    !nativeAgentHasCapability(agent, "approvalMode") &&
    !nativeAgentHasCapability(agent, "cursorMode") &&
    !nativeAgentHasCapability(agent, "devinPermission")
  );
}

function NewChatPickerLoading({
  label,
  testId,
  className,
}: {
  label: string;
  testId: string;
  className?: string;
}) {
  return (
    <span
      role="status"
      aria-label={label}
      aria-busy="true"
      data-testid={testId}
      className={cn("flex h-8 items-center px-2 text-muted-foreground md:h-7", className)}
    >
      <Spinner className="size-4" aria-hidden="true" />
    </span>
  );
}

/**
 * Unified two-level agent/harness picker for the landing composer.
 *
 * Groups harnesses and agents, with Edit flyouts for model, effort, and SDK
 * selection where supported. Entries without those settings are plain
 * selectable rows; permissions live in the composer's hand menu. Rows select
 * directly, while Edit selects the entry before opening its settings.

 */
export function AgentHarnessPicker({
  appearance = "composer",
  agentEntries,
  harnessEntries,
  effectiveAgentId,
  agentLabel,
  hasAgents,
  loading = false,
  interactiveWhileLoading = false,
  disabledLabel,
  cacheKey = null,
  host,
  defaultAgentId,
  onSelectHost,
  onSelectAgent,
  onEditSavedAgent,
  onViewBuiltinAgent,
  leadHostByAgentId,
  hosts,
  pendingAgent,
  pendingAgentId,
  onSelectPending,
  onCreateCustomAgent,
  sandboxSelected,
  allowCreateCustomAgent = true,
  onOpenChange,
  open: controlledOpen,
  dropdownModal = false,
  contentClassName,
  contentAlign = "end",
  triggerClassName,
  triggerLabelClassName,
  triggerTooltip,
  triggerTooltipRows,
  triggerDetails = EMPTY_HARNESS_TRIGGER_DETAILS,
  triggerEffortLevel,
  modelCatalogAvailability,
  triggerIcon,
  selectedConfigContent,
  isEntryConfigurable,
  entrySummaries,
  autoHarnessAvailable = false,
  autoHarnessActive = false,
  onSelectAutoHarness,
  openNonce = 0,
  shortcutKeys,
  cyclePreview,
  onDismissCyclePreview,
  blockedReasons,
  onPrefetchEntries,
  curatedEntries,
  entriesFailed = false,
  projectBlockedCount = 0,
  onOpenProjectSettings,
}: {
  appearance?: "composer" | "header";
  agentEntries: AvailableAgent[];
  harnessEntries: AvailableAgent[];
  effectiveAgentId: string | null;
  agentLabel: string;
  hasAgents: boolean;
  loading?: boolean;
  interactiveWhileLoading?: boolean;
  /** Non-interactive placeholder when no execution target is selected. */
  disabledLabel?: string;
  cacheKey?: string | null;
  host: Host | undefined | null;
  /** Host's default agent id (sorts first in the host's installed top list). */
  defaultAgentId?: string | null;
  /** Optional callback to switch the active host directly from the picker header. */
  onSelectHost?: (hostId: string) => void;
  onSelectAgent: (agent: AvailableAgent) => void;
  /** Edit affordance for a saved (`ca_`) Agent row; omitted → no Edit. */
  onEditSavedAgent?: (agent: AvailableAgent) => void;
  /** Edit affordance for a built-in composed Agent row; omitted → no Edit. */
  onViewBuiltinAgent?: (agent: AvailableAgent) => void;
  /** Saved Agents' lead host (null = session host), for host-first "Other…"
   *  ordering: an Agent that would run on the selected host leads the list. */
  leadHostByAgentId?: ReadonlyMap<string, string | null>;
  /** The user's hosts (any status). A saved Agent whose lead host is here
   *  resolves its row readiness against that host — the one picking it moves
   *  the chip to — instead of the currently selected one. */
  hosts?: readonly Host[];
  pendingAgent: AgentBundleInput | null;
  pendingAgentId: string;
  onSelectPending: () => void;
  onCreateCustomAgent?: () => void;
  sandboxSelected: boolean;
  /** Whether to offer the "Create custom agent" action. Defaults true; an
   *  embedder that only picks an existing agent (e.g. project settings) can
   *  hide it since it has no interactive create flow. */
  allowCreateCustomAgent?: boolean;
  // ── Optional reuse hooks (all default-undefined) ─────────────────────────
  // These let a host OTHER than the composer footer embed the picker without
  // changing its default behavior. The interactive New Chat call site passes
  // none of them, so it renders exactly as before. The scheduled-task create
  // dialog passes them to: forward the dropdown open/close into its own
  // outside-click dismiss guard (`onOpenChange`), bound + left-align the menu
  // in a tall modal (`contentClassName` / `contentAlign`), and style the
  // trigger to match sibling <Select> fields (`triggerClassName` /
  // `triggerLabelClassName`).
  /** Notified when the picker dropdown opens/closes. */
  onOpenChange?: (open: boolean) => void;
  /** Controlled visibility; pair with onOpenChange and update open when it fires.
   * Omit open to let the picker manage its own visibility. */
  open?: boolean;
  /** Whether the dropdown blocks outside interaction. Defaults false so composer clicks reach their target. */
  dropdownModal?: boolean;
  /** Extra classes merged onto the dropdown content (e.g. a tighter max-h). */
  contentClassName?: string;
  /** Dropdown alignment. Defaults to "end" (composer footer). */
  contentAlign?: "start" | "center" | "end";
  /** Extra classes merged onto the trigger Button. */
  triggerClassName?: string;
  /** Extra classes merged onto the trigger's label span. */
  triggerLabelClassName?: string;
  /** Hover text explaining the current pick, when the label alone doesn't say
   *  what runs (e.g. "Auto"). Omitted → no tooltip, as before. */
  triggerTooltip?: string;
  /** Structured label/value rows for the trigger's hover tooltip — the same
   *  merged config summary the session composer's pill shows, with bold keys.
   *  Takes precedence over `triggerTooltip`. */
  triggerTooltipRows?: readonly { label: string; value: string }[];
  /** Model / effort values joined inside the harness trigger. */
  triggerDetails?: readonly { label: string; value: string }[];
  /** Effort rung shown beside the trigger text, including on narrow screens. */
  triggerEffortLevel?: { level: number; total: number; title?: string; inherited?: boolean };
  /** Explicit status for the selected model catalog. `unknown` means there is
   * no known catalog because lookup is disabled or still loading; omit it for
   * consumers without catalog state. */
  modelCatalogAvailability?: ModelCatalogAvailability;
  /** Harness glyph rendered before the joined model / effort label. */
  triggerIcon?: ReactNode;
  /** Integrated configuration menu for the currently selected entry. */
  selectedConfigContent?: ReactNode;
  /** Whether an entry has model settings or a configurable agent harness. */
  isEntryConfigurable?: (agent: AvailableAgent) => boolean;
  entrySummaries?: Readonly<Record<string, string>>;
  /** Whether the top-level Smart Routing row is offered (routing enabled and
   *  both native CLIs ready). Defaults off, so an embedder that doesn't wire
   *  routing never shows it. */
  autoHarnessAvailable?: boolean;
  /** Whether Smart Routing is the current pick. It rides a placeholder agent,
   *  so this also suppresses that agent's row highlight — otherwise two rows
   *  would look selected at once. */
  autoHarnessActive?: boolean;
  onSelectAutoHarness?: () => void;
  /** Bump to open the menu imperatively (the landing's model-picker hotkey). */
  openNonce?: number;
  /** The chord that opens this picker, for callers that bind one (the landing). */
  shortcutKeys?: readonly string[];
  cyclePreview?: ComposerConfigSection;
  onDismissCyclePreview?: () => void;
  /** Agent id → why the target can't run it; those rows render disabled. */
  blockedReasons?: ReadonlyMap<string, string>;
  /** Called with the ids of rows the menu is about to show. */
  onPrefetchEntries?: (agentIds: string[]) => void;
  /** Set when the deployment curates New Chat: exactly these rows, in this
   *  order, as one flat list. Other embedders leave it unset. */
  curatedEntries?: AvailableAgent[];
  /** Whether the roster could not be loaded, so an empty curated list is a
   *  failed fetch rather than the deployment's doing. */
  entriesFailed?: boolean;
  /** Number of catalog agents hidden because the active project blocks them on this host. */
  projectBlockedCount?: number;
  /** Opens project settings when the user clicks the blocked-agents footer line. */
  onOpenProjectSettings?: () => void;
}) {
  // Controlled so picking a row can close the menu.
  const [internalOpen, setInternalOpen] = useState(false);
  const open = controlledOpen ?? internalOpen;
  const changeOpen = useCallback(
    (next: boolean) => {
      if (!next) {
        pendingConfigAgentId.current = null;
        setFocusConfigAgentId(null);
      }
      setInternalOpen(next);
      onOpenChange?.(next);
    },
    [onOpenChange],
  );
  // Tracks the last-applied openNonce so the imperative-open effect (below,
  // after the drill-in state it drives) skips the initial value.
  const appliedOpenNonce = useRef(0);
  const pendingConfigAgentId = useRef<string | null>(null);
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const { recentHarnesses } = useRecentHarnesses();
  const { recentPickerEntries } = useRecentPickerEntries();
  // The two Codex rows are ranked from separate lists: a recent native Codex
  // must not promote the SDK row and vice versa (the bare `codex` id is the
  // SDK harness, while native Codex stores `codex-native`).
  const { recentIds: recentSdkHarnesses } = useRecentIds(RECENT_SDK_KEY);
  const { recentIds: recentAgentIds } = useRecentIds(RECENT_AGENTS_KEY);
  const projectHostAgents = useProjectHostAgents();
  const [localHostId, setLocalHostId] = useState<string | null>(null);
  const effectiveHost = sandboxSelected
    ? undefined
    : (host ?? hosts?.find((candidate) => candidate.host_id === localHostId) ?? undefined);
  const resolvedDefaultAgentId =
    defaultAgentId ?? (effectiveHost ? (projectHostAgents[effectiveHost.host_id] ?? null) : null);
  const callingLastAtByAgentId = useMemo(() => {
    if (!effectiveHost?.host_id) return undefined;
    const stored = readCallingLast();
    const byAgent = new Map<string, number>();
    for (const projectHosts of Object.values(stored.projects)) {
      const hostEntry = projectHosts[effectiveHost.host_id];
      if (!hostEntry) continue;
      for (const [agentId, entryInfo] of Object.entries(hostEntry.agents)) {
        const prev = byAgent.get(agentId) ?? 0;
        if (entryInfo.at > prev) byAgent.set(agentId, entryInfo.at);
      }
    }
    return byAgent.size > 0 ? byAgent : undefined;
    // Re-read localStorage when the menu opens or host changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectiveHost?.host_id, open]);
  // Feature ON → single "needs setup" badge; OFF → per-reason original text.
  const collapsedBadge = isFeatureEnabled(info, "harness_install");
  // The badge is the Agent's optional visual identity; Smart Routing has no
  // single agent, hence the null. Resolved before the early return so the
  // trigger can skip its wrapper entirely when no badge is configured.
  const triggerBadge = agentBadgeFor(
    useAgentBadgePreferences(),
    autoHarnessActive ? null : effectiveAgentId,
  );
  const triggerSdk = triggerDetails.find((detail) => detail.label === "SDK");
  const triggerModel = triggerDetails.find((detail) => detail.label === "Model");
  const triggerEffort = triggerDetails.find(
    (detail) => detail.label === "Effort" || detail.label === "Thinking level",
  );
  const selectedEntry = [...harnessEntries, ...agentEntries].find(
    (agent) => agent.id === effectiveAgentId,
  );
  const selectedReadiness = harnessReadinessOnHost(selectedEntry?.harness, effectiveHost);
  const selectedUnavailable =
    selectedEntry != null &&
    !(selectedEntry.id.startsWith("ca_") && !selectedEntry.harness) &&
    !selectedReadiness.selectable &&
    selectedReadiness.fallbackRelevant;
  const selectedWarningMessage = selectedUnavailable
    ? harnessWarningMessage(
        selectedEntry.display_name,
        effectiveHost?.name,
        selectedReadiness.reason,
        selectedEntry.harness,
      )
    : null;
  const triggerModelText = triggerModel ? compactModelTriggerLabel(triggerModel.value) : "";
  const triggerEffortText = triggerEffort ? compactModelTriggerLabel(triggerEffort.value) : "";
  const modelCatalogUnavailable = modelCatalogAvailability === "unavailable";
  const visibleModelText = selectedUnavailable
    ? ""
    : modelCatalogUnavailable
      ? "Models unavailable"
      : triggerModelText;
  const visibleEffortText =
    triggerEffortText === "Default" || triggerEffortText === "—" ? "" : triggerEffortText;
  const triggerAccessibleDetails = triggerDetails
    .map((detail) =>
      detail.label === "Model" && modelCatalogUnavailable
        ? "Model unavailable"
        : `${detail.label} ${compactModelTriggerLabel(detail.value)}`,
    )
    .join(", ");
  const hasOnlineHost = (hosts ?? []).some((candidate) => candidate.status === "online");
  const needsHostChoice = !sandboxSelected && !effectiveHost && hasOnlineHost;
  const triggerAccessibleName = needsHostChoice
    ? "Select host"
    : [
        hasAgents ? agentLabel : "No agents",
        selectedUnavailable ? "unavailable" : triggerAccessibleDetails,
      ]
        .filter(Boolean)
        .join(", ");
  const triggerText = needsHostChoice
    ? "Select host"
    : triggerSdk
      ? agentLabel
      : visibleModelText ||
        (triggerModel === undefined ? (hasAgents ? agentLabel : "No agents") : "");
  const triggerSecondaryText = needsHostChoice
    ? ""
    : triggerSdk
      ? [compactModelTriggerLabel(triggerSdk.value), visibleModelText, visibleEffortText]
          .filter(Boolean)
          .join(" ")
      : visibleEffortText;
  const previewOnly = loading && !interactiveWhileLoading;
  const cachedPreview = previewOnly ? readNewChatPickerCache(cacheKey) : null;
  const visibleCachedPreview =
    selectedUnavailable || modelCatalogUnavailable ? null : cachedPreview;
  const resolvedPreview = useMemo<NewChatPickerPreview | null>(
    () =>
      selectedEntry &&
      hasAgents &&
      !selectedUnavailable &&
      modelCatalogAvailability !== "unavailable" &&
      modelCatalogAvailability !== "unknown"
        ? {
            agent: { name: selectedEntry.name, harness: selectedEntry.harness },
            label: triggerAccessibleName,
            model: triggerText,
            effort: triggerSecondaryText,
            smartRouting: autoHarnessActive,
          }
        : null,
    [
      selectedEntry,
      hasAgents,
      selectedUnavailable,
      modelCatalogAvailability,
      triggerAccessibleName,
      triggerText,
      triggerSecondaryText,
      autoHarnessActive,
    ],
  );
  useEffect(() => {
    if (!loading) writeNewChatPickerCache(cacheKey, resolvedPreview);
  }, [cacheKey, loading, resolvedPreview]);

  const isMobile = useIsMobileViewport();
  const hasSelectedConfig = selectedConfigContent != null;
  const [menuPage, setMenuPage] = useState<"custom" | "config" | null>(null);
  const [foldedOpen, setFoldedOpen] = useState(false);
  const [configAgentId, setConfigAgentId] = useState<string | null>(null);
  const [focusConfigAgentId, setFocusConfigAgentId] = useState<string | null>(null);
  // Reset to the main list whenever the menu closes so it never reopens on a
  // stale drill-in page or expanded fold.
  useEffect(() => {
    if (!open) {
      setMenuPage(null);
      setFoldedOpen(false);
      setConfigAgentId(null);
      pendingConfigAgentId.current = null;
      setFocusConfigAgentId(null);
    }
  }, [open]);
  useEffect(() => {
    setFoldedOpen(false);
  }, [effectiveHost?.host_id]);

  const selectedFoldedRef = useRef(false);

  // The landing's model-picker hotkey (Ctrl+Shift+M) bumps openNonce. Open the menu and
  // drill straight into the selected harness's edit submenu (Models / Effort),
  // the same jump the row's Edit affordance performs, so the chord lands on the
  // model list rather than the harness list. Falls back to the list when the
  // selected entry has no config to edit.
  useEffect(() => {
    if (!openNonce || openNonce === appliedOpenNonce.current) return;
    appliedOpenNonce.current = openNonce;
    pendingConfigAgentId.current = null;
    setFocusConfigAgentId(null);
    if (effectiveAgentId && hasSelectedConfig) {
      if (isMobile) {
        setConfigAgentId(effectiveAgentId);
        setMenuPage("config");
      } else {
        if (selectedFoldedRef.current) setFoldedOpen(true);
        if (open) {
          setFocusConfigAgentId(effectiveAgentId);
          setConfigAgentId(effectiveAgentId);
        } else {
          setFocusConfigAgentId(effectiveAgentId);
          pendingConfigAgentId.current = effectiveAgentId;
        }
      }
    }
    changeOpen(true);
  }, [openNonce, effectiveAgentId, hasSelectedConfig, isMobile, open, changeOpen]);

  // A row's Agent action: a saved (`ca_`) Agent opens the Settings editor, a
  // built-in opens the read-only view that can duplicate it. Harness rows never
  // take one, and a row that cannot be picked (unavailable, or a `ca_` row on a
  // sandbox target) takes no action either.
  const agentActionFor = (
    agent: AvailableAgent,
    group: "harness" | "agent",
    unavailable: boolean,
  ): { label: string; run: () => void } | undefined => {
    if (group !== "agent" || unavailable || (sandboxSelected && agent.id.startsWith("ca_"))) {
      return undefined;
    }
    if (agent.id.startsWith("ca_") && onEditSavedAgent) {
      return { label: "Edit agent…", run: () => onEditSavedAgent(agent) };
    }
    if (agent.builtin === true && onViewBuiltinAgent) {
      return { label: "View agent…", run: () => onViewBuiltinAgent(agent) };
    }
    return undefined;
  };
  const renderAgentAction = (
    agentId: string,
    action: { label: string; run: () => void },
  ): ReactNode => (
    <>
      <DropdownMenuItem
        data-testid={`new-chat-landing-agent-action-${agentId}`}
        onSelect={() => action.run()}
      >
        {action.label}
      </DropdownMenuItem>
      <DropdownMenuSeparator />
    </>
  );

  const hideUnconfigured = useMemo(() => readHideUnconfiguredHarnesses(), []);
  // Per-entry hides from Settings › Appearance; the selected entry is never
  // hidden, so a stored pick can't vanish from its own picker.
  const hiddenAgents = useHiddenPickerAgents();
  const isHiddenEntry = useCallback(
    (agent: AvailableAgent) => agent.id !== effectiveAgentId && hiddenAgents.has(agent.name),
    [hiddenAgents, effectiveAgentId],
  );
  const { builtins: allBundleEntries } = useMemo(
    () => partitionAgentsByKind(agentEntries),
    [agentEntries],
  );
  const { customs: customEntries } = useMemo(
    () => partitionAgentsByKind(agentEntries.filter((agent) => !isHiddenEntry(agent))),
    [agentEntries, isHiddenEntry],
  );
  const allSdkEntries = useMemo(() => allBundleEntries.filter(isSdkAgent), [allBundleEntries]);
  const allComposedEntries = useMemo(
    () => allBundleEntries.filter((entry) => !isSdkAgent(entry)),
    [allBundleEntries],
  );
  const ranked = useMemo(
    () =>
      rankHostPickerEntries({
        primaryEntries: [...harnessEntries, ...allSdkEntries],
        multiAgentEntries: allComposedEntries,
        host: effectiveHost,
        hosts,
        leadHostByAgentId,
        sandboxSelected,
        blockedReasons,
        defaultAgentId: resolvedDefaultAgentId,
        recentPickerEntries,
        recentHarnesses,
        recentSdkHarnesses,
        recentAgentIds,
        callingLastAtByAgentId,
        hideUnconfigured,
        hiddenAgentNames: hiddenAgents,
        selectedId: effectiveAgentId,
      }),
    [
      harnessEntries,
      allSdkEntries,
      allComposedEntries,
      effectiveHost,
      hosts,
      leadHostByAgentId,
      sandboxSelected,
      blockedReasons,
      resolvedDefaultAgentId,
      recentPickerEntries,
      recentHarnesses,
      recentSdkHarnesses,
      recentAgentIds,
      callingLastAtByAgentId,
      hideUnconfigured,
      hiddenAgents,
      effectiveAgentId,
    ],
  );
  const hidOfferedHarness = ranked.hidOffered;

  const renderEntry = (agent: AvailableAgent, group: "harness" | "agent"): ReactNode => {
    const active = !autoHarnessActive && agent.id === effectiveAgentId;
    const displayLabel = ranked.displayLabels.get(agent.id) ?? agent.display_name;
    const statusLabel = ranked.statusLabels.get(agent.id) ?? null;
    const blurb =
      agent.mine || agent.builtin === false || agent.id.startsWith("ca_")
        ? (agent.description ?? undefined)
        : (AGENT_PICKER_DESCRIPTIONS[agent.name] ?? agent.description ?? undefined);
    const details = active
      ? triggerDetails
          .map((detail) => compactModelTriggerLabel(detail.value))
          .filter((value) => value !== "Default" && value !== EFFORT_UNAVAILABLE_PLACEHOLDER)
          .join(" ")
      : "";
    const summary = details || entrySummaries?.[agent.id] || "Default";
    const blockedReason = blockedReasons?.get(agent.id);
    const configEditable =
      selectedConfigContent !== undefined && (isEntryConfigurable?.(agent) ?? true);
    // A saved Agent whose lead has a known host runs there: picking it moves
    // the chip to that host, so its readiness must be judged against it — the
    // row would otherwise be disabled on the selected host and never pickable.
    // An unknown/deleted lead host keeps the current host (the chip stays).
    const leadHostId = agent.id.startsWith("ca_") ? leadHostByAgentId?.get(agent.id) : null;
    const leadHost =
      leadHostId != null && leadHostId !== effectiveHost?.host_id
        ? hosts?.find((entry) => entry.host_id === leadHostId)
        : undefined;
    const readinessHost = leadHost ?? effectiveHost;
    const readiness = harnessReadinessOnHost(agent.harness, readinessHost);
    // A saved Agent without a harness id launches from its bundle, so the
    // null-harness readiness verdict does not apply to it.
    const unavailable =
      Boolean(blockedReason) ||
      (!(agent.id.startsWith("ca_") && !agent.harness) &&
        !readiness.selectable &&
        readiness.fallbackRelevant);
    const rowDisabled = unavailable || (sandboxSelected && agent.id.startsWith("ca_"));
    const agentAction = agentActionFor(agent, group, unavailable);
    const warning = harnessWarningBadgeText(readiness.reason, collapsedBadge);
    const warningMessage =
      blockedReason ??
      harnessWarningMessage(displayLabel, readinessHost?.name, readiness.reason, agent.harness);
    return (
      <HarnessPickerEntry
        key={agent.id}
        open={configAgentId === agent.id}
        onOpenChange={(next) => {
          if (next) {
            onSelectAgent(agent);
            setConfigAgentId(agent.id);
            if (isMobile) setMenuPage("config");
          } else {
            setConfigAgentId((current) => (current === agent.id ? null : current));
          }
        }}
        onSelect={() => onSelectAgent(agent)}
        onEdit={agentAction?.run}
        configContent={
          active && configEditable ? (
            <>
              {agentAction && renderAgentAction(agent.id, agentAction)}
              {selectedConfigContent}
            </>
          ) : null
        }
        focusConfig={focusConfigAgentId === agent.id}
        onConfigFocused={() => {
          setFocusConfigAgentId((current) => (current === agent.id ? null : current));
        }}
        testId={`new-chat-landing-agent-${agent.id}`}
        icon={<ComposerAgentIcon agent={agent} showSdkMark={false} />}
        label={displayLabel}
        labelContent={
          <AgentNameTag agentId={agent.id} name={displayLabel} harness={agent.harness} />
        }
        summary={summary}
        description={blurb}
        active={active}
        editable={configEditable && !rowDisabled}
        isMobile={isMobile}
        // A library agent is bound to its uploaded bundle, which only a
        // connected computer can run — a managed sandbox has no path for it.
        disabled={rowDisabled}
        tooltip={unavailable ? warningMessage : undefined}
        tooltipTestId={unavailable ? `new-chat-landing-agent-tooltip-${agent.id}` : undefined}
        summaryTestId={`new-chat-landing-agent-summary-${agent.id}`}
        editTestId={`new-chat-landing-agent-config-${agent.id}`}
        statusBadge={
          statusLabel ? (
            <span
              aria-label={unavailable ? warning : undefined}
              data-testid={unavailable ? `new-chat-landing-agent-warning-${agent.id}` : undefined}
              className="inline-flex shrink-0 items-center"
            >
              <span
                data-testid={`new-chat-landing-agent-status-${agent.id}`}
                className="inline-flex shrink-0 items-center rounded border border-border/80 bg-muted/50 px-1.5 py-0.5 text-[11px] leading-3.5 font-normal text-muted-foreground"
              >
                {statusLabel}
              </span>
            </span>
          ) : undefined
        }
        warning={
          unavailable &&
          !statusLabel && (
            <span
              aria-label={warning}
              data-testid={`new-chat-landing-agent-warning-${agent.id}`}
              className="flex size-4 shrink-0 items-center justify-center text-amber-700 dark:text-amber-300"
            >
              <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
            </span>
          )
        }
      />
    );
  };
  const selectedAgentAction = selectedEntry
    ? agentActionFor(
        selectedEntry,
        agentEntries.some((entry) => entry.id === selectedEntry.id) ? "agent" : "harness",
        selectedUnavailable,
      )
    : undefined;

  // A curated list keeps the deployment's order but honours the same per-entry
  // hides and "hide unconfigured harnesses" preference as the grouped menu, with
  // the selected row always kept so the trigger's choice stays in the list.
  const visibleCuratedEntries = useMemo(() => {
    if (curatedEntries === undefined) return undefined;
    const harnessIds = new Set(harnessEntries.map((agent) => agent.id));
    return curatedEntries.filter((agent) => {
      if (isHiddenEntry(agent)) return false;
      if (agent.id === effectiveAgentId || !hideUnconfigured || !harnessIds.has(agent.id)) {
        return true;
      }
      const readiness = harnessReadinessOnHost(agent.harness, effectiveHost);
      return readiness.selectable || !readiness.fallbackRelevant;
    });
  }, [
    curatedEntries,
    harnessEntries,
    hideUnconfigured,
    isHiddenEntry,
    effectiveAgentId,
    effectiveHost,
  ]);
  // Why a curated list is empty, which is not always the deployment's doing:
  // a failed roster fetch and a harness this host lacks read differently.
  const curatedEmptyState = entriesFailed
    ? { title: "Agents could not be loaded.", detail: "Check your connection and try again." }
    : curatedEntries?.some(isHiddenEntry)
      ? {
          title: "Every entry is hidden.",
          detail: "Turn some back on in Settings, under Appearance.",
        }
      : {
          title: "No agents are available here.",
          detail:
            curatedEntries?.length === 0
              ? "This deployment limits which agents New Chat offers."
              : "The offered harnesses are not set up on this host and are hidden by your settings.",
        };
  // What a menu open prefetches sandbox support for: every visible harness row.
  const prefetchIds = useMemo(
    () =>
      (visibleCuratedEntries ?? ranked.top)
        .filter((agent) => harnessEntries.some((entry) => entry.id === agent.id))
        .map((agent) => agent.id),
    [visibleCuratedEntries, ranked.top, harnessEntries],
  );
  const prefetchedOpenNonce = useRef<number | null>(null);
  useEffect(() => {
    if (!open) {
      prefetchedOpenNonce.current = null;
      return;
    }
    if (prefetchedOpenNonce.current === openNonce) return;
    prefetchedOpenNonce.current = openNonce;
    for (const agent of [...harnessEntries, ...agentEntries]) {
      void prefetchAvailableAgentDetails(agent, queryClient);
    }
    onPrefetchEntries?.(prefetchIds);
  }, [open, openNonce, harnessEntries, agentEntries, queryClient, onPrefetchEntries, prefetchIds]);

  const foldedEntries = useMemo(
    () => [...ranked.foldedInstalled, ...ranked.foldedNeedsSetup, ...ranked.foldedNotInstalled],
    [ranked.foldedInstalled, ranked.foldedNeedsSetup, ranked.foldedNotInstalled],
  );
  const selectedFolded = foldedEntries.find((agent) => agent.id === effectiveAgentId);
  selectedFoldedRef.current = selectedFolded !== undefined;
  const selectedFoldedLabel = selectedFolded
    ? (ranked.displayLabels.get(selectedFolded.id) ?? selectedFolded.display_name)
    : null;
  const foldedBaseLabel =
    ranked.foldedInstalled.length === 0 && ranked.foldedNeedsSetup.length === 0
      ? `Not installed (${ranked.foldedNotInstalled.length})`
      : `More (${foldedEntries.length})`;
  const otherHarnessLabel =
    selectedFoldedLabel && !autoHarnessActive
      ? `${foldedBaseLabel} · ${selectedFoldedLabel}`
      : foldedBaseLabel;

  // Multi-agent section (Debby, Polly, and any upstream composed built-ins)
  // renders last. When the user has explicit custom pins, honour them; by
  // default every installed built-in multi-agent appears in this section and
  // custom agents + Create custom agent live under its "Other..." submenu.
  const { storedIds: pinnedAgentIds } = useAgentPins();
  const pinCandidates = useMemo(
    () => [...ranked.multiAgent, ...customEntries],
    [ranked.multiAgent, customEntries],
  );
  const { pinnedEntries, otherEntries } = useMemo(() => {
    const recentRank = new Map(recentAgentIds.map((id, index) => [id, index]));
    const selectedHostKey = effectiveHost?.host_id ?? null;
    const hostRank = (agent: AvailableAgent): number =>
      selectedHostKey !== null && leadHostByAgentId?.get(agent.id) === selectedHostKey ? 0 : 1;
    const sortOther = (entries: AvailableAgent[]) =>
      entries.sort((first, second) => {
        const hostDelta = hostRank(first) - hostRank(second);
        if (hostDelta !== 0) return hostDelta;
        return (
          (recentRank.get(first.id) ?? Number.POSITIVE_INFINITY) -
          (recentRank.get(second.id) ?? Number.POSITIVE_INFINITY)
        );
      });
    if (pinnedAgentIds === null) {
      return {
        pinnedEntries: ranked.multiAgent,
        otherEntries: sortOther([...customEntries]),
      };
    }
    const pinnedIds = resolvePinnedAgentIds(pinnedAgentIds, pinCandidates);
    const pinned = new Set(pinnedIds);
    return {
      pinnedEntries: pinnedIds
        .map((id) => pinCandidates.find((agent) => agent.id === id))
        .filter((agent): agent is AvailableAgent => agent !== undefined),
      otherEntries: sortOther(pinCandidates.filter((agent) => !pinned.has(agent.id))),
    };
  }, [
    pinnedAgentIds,
    ranked.multiAgent,
    customEntries,
    pinCandidates,
    recentAgentIds,
    effectiveHost,
    leadHostByAgentId,
  ]);

  const curated = curatedEntries !== undefined;
  // "Create custom agent" is reachable on any non-sandbox target (a managed
  // sandbox has no create path for an uploaded bundle), unless the embedder
  // opts out (it has no create flow to route the action to).
  const canCreateAgent = !sandboxSelected && allowCreateCustomAgent;
  const createAgentItem = canCreateAgent ? (
    <DropdownMenuItem
      data-testid="new-chat-landing-create-agent"
      onSelect={onCreateCustomAgent}
      className="mobile-touch-target text-muted-foreground"
    >
      <PlusIcon className="size-3.5" />
      Create custom agent
    </DropdownMenuItem>
  ) : null;
  // The "Other..." submenu holds the unpinned Agents, the pending upload, and
  // the create action. It shows whenever any of those exist, so on a fresh
  // server creation stays in one stable place instead of an inline row.
  const hasOtherAgents = otherEntries.length > 0 || pendingAgent != null;
  const hasOtherGroup = hasOtherAgents || canCreateAgent;
  // Shared body for the "Other..." submenu (desktop flyout + mobile page).
  const otherAgentsBody = (
    <>
      {otherEntries.map((agent) => renderEntry(agent, "agent"))}
      {pendingAgent && (
        <DropdownMenuItem
          key={pendingAgentId}
          data-testid="new-chat-landing-agent-pending"
          data-active={effectiveAgentId === pendingAgentId ? "true" : undefined}
          onSelect={onSelectPending}
          className="mobile-touch-target items-start data-[active=true]:bg-muted data-[active=true]:text-foreground dark:data-[active=true]:bg-muted/50"
        >
          <div className="flex min-w-0 flex-1 items-baseline gap-2.5">
            <span className="truncate">{pendingAgent.name}</span>
            <span className="truncate text-sm text-muted-foreground/70">Custom</span>
          </div>
        </DropdownMenuItem>
      )}
      {canCreateAgent && (
        <>
          {hasOtherAgents && <DropdownMenuSeparator />}
          {createAgentItem}
        </>
      )}
    </>
  );
  const selectedOtherAgent = otherEntries.find((agent) => agent.id === effectiveAgentId);
  const otherAgentLabel =
    selectedOtherAgent && !autoHarnessActive
      ? `Other... (${selectedOtherAgent.display_name})`
      : "Other...";
  // Nothing is left to pick and the per-entry hides removed at least one row,
  // so point at Settings ("Create custom agent" may still render).
  const allEntriesHidden =
    (hidOfferedHarness || agentEntries.some(isHiddenEntry)) &&
    !autoHarnessAvailable &&
    ranked.top.length === 0 &&
    foldedEntries.length === 0 &&
    ranked.multiAgent.length === 0 &&
    customEntries.length === 0 &&
    pendingAgent == null;
  const showCustom = isMobile && menuPage === "custom" && hasOtherGroup;
  const showConfig = isMobile && menuPage === "config" && selectedConfigContent != null;
  // If the open page's group disappears (or the viewport grows to desktop),
  // fall back to the main list so a reopened menu never lands on an empty page.
  useEffect(() => {
    if (menuPage === "custom" && !showCustom) setMenuPage(null);
    if (menuPage === "config" && !showConfig) setMenuPage(null);
  }, [menuPage, showCustom, showConfig]);

  const switchableHosts = useMemo(() => {
    if (!hosts || hosts.length === 0) return [];
    return [...hosts].sort((first, second) => {
      const firstOnline = first.status === "online" ? 0 : 1;
      const secondOnline = second.status === "online" ? 0 : 1;
      return firstOnline - secondOnline;
    });
  }, [hosts]);
  const showHostSwitcher =
    !sandboxSelected &&
    switchableHosts.length > 0 &&
    (switchableHosts.length > 1 ? Boolean(onSelectHost || !host) : !host);
  const rowGroupFor = (agent: AvailableAgent): "harness" | "agent" =>
    harnessEntries.some((entry) => entry.id === agent.id) ? "harness" : "agent";

  // Structured rows (bold keys, like the session composer's pill) win over
  // prose; either renders as a real tooltip surface, never the unstyled
  // native `title` hover.
  const triggerTooltipContent = selectedWarningMessage ? (
    <span className="text-xs leading-5 text-popover-foreground">{selectedWarningMessage}</span>
  ) : triggerTooltipRows?.length ? (
    <ComposerConfigTooltipRows rows={triggerTooltipRows} />
  ) : (
    triggerTooltip || null
  );

  // Without a badge the trigger icon must stay exactly upstream's expression
  // (disabled → nothing, else warning / cached-preview glyph / caller icon)
  // with no wrapper element: an empty wrapper makes ComposerHarnessTrigger
  // treat the trigger as icon-bearing and hide the label when the composer row
  // collapses.
  const triggerIconContent = selectedUnavailable ? (
    <span
      className="flex size-4 shrink-0 items-center justify-center text-amber-700 dark:text-amber-300"
      data-testid="new-chat-landing-agent-warning"
    >
      <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
    </span>
  ) : visibleCachedPreview ? (
    <span
      className="flex h-4 shrink-0 items-center justify-center"
      data-testid="new-chat-landing-agent-icon"
    >
      {visibleCachedPreview.smartRouting ? (
        <WandSparklesIcon className="size-4" aria-hidden="true" />
      ) : (
        // The id lets the SDK mark yield to a user badge set on this row's
        // Agent.
        <ComposerAgentIcon
          agent={{ ...visibleCachedPreview.agent, id: effectiveAgentId ?? undefined }}
        />
      )}
    </span>
  ) : (
    triggerIcon
  );

  if (previewOnly && cachedPreview === null) {
    return (
      <NewChatPickerLoading
        label="Loading session configuration"
        testId="new-chat-landing-picker-loading"
        className={appearance === "header" ? "size-11 justify-center" : undefined}
      />
    );
  }

  return (
    <HarnessPicker
      modal={dropdownModal}
      cyclePreview={cyclePreview}
      onDismissCyclePreview={onDismissCyclePreview}
      open={open}
      onOpenChange={changeOpen}
      trigger={{
        appearance,
        disabled:
          disabledLabel !== undefined ||
          previewOnly ||
          (!hasAgents && !curated && !needsHostChoice),
        "aria-busy": loading || undefined,
        label: disabledLabel ?? visibleCachedPreview?.label ?? triggerAccessibleName,
        model: disabledLabel ?? visibleCachedPreview?.model ?? triggerText,
        effort:
          disabledLabel === undefined
            ? (visibleCachedPreview?.effort ?? triggerSecondaryText)
            : undefined,
        effortLevel:
          disabledLabel === undefined && !visibleCachedPreview ? triggerEffortLevel : undefined,
        icon:
          disabledLabel !== undefined ? (
            appearance === "header" ? (
              (triggerIcon ?? <WandSparklesIcon className="size-5" aria-hidden="true" />)
            ) : undefined
          ) : triggerBadge ? (
            <span className="flex items-center gap-1">
              <AgentBadge agentId={autoHarnessActive ? null : effectiveAgentId} />
              {triggerIconContent}
            </span>
          ) : (
            triggerIconContent
          ),
        className: cn(
          triggerClassName,
          (loading || disabledLabel !== undefined) && "disabled:opacity-100",
        ),
        labelClassName: triggerLabelClassName,
        testIdPrefix: "new-chat-landing",
        "data-testid": "new-chat-landing-agent-select",
      }}
      // The shortcut row joins the content only when there is a shortcut, so a picker
      // with neither keeps no tooltip.
      tooltip={
        disabledLabel === undefined && shortcutKeys ? (
          <>
            {visibleCachedPreview?.label ?? triggerTooltipContent}
            <span className="flex items-center gap-2 pt-1 text-muted-foreground">
              Open model picker
              <CompactShortcutKeys keys={shortcutKeys} />
            </span>
          </>
        ) : (
          (disabledLabel ?? visibleCachedPreview?.label ?? triggerTooltipContent)
        )
      }
      tooltipTestId="new-chat-landing-agent-tooltip"
      tooltipVariant="session-info"
      contentAlign={contentAlign}
      contentSide="bottom"
      contentSideOffset={6}
      contentClassName={cn(
        "max-h-[min(clamp(28rem,62vh,40rem),var(--radix-dropdown-menu-content-available-height))]",
        showConfig && "composer-agent-config-menu",
        contentClassName,
        showConfig && "w-[calc(100vw-1.5rem)]",
      )}
      configOpen={configAgentId !== null}
      onInitialSelectionFocus={
        focusConfigAgentId === null
          ? undefined
          : () => {
              const agentId = pendingConfigAgentId.current;
              if (!agentId) return;
              pendingConfigAgentId.current = null;
              setConfigAgentId(agentId);
            }
      }
    >
      {showConfig ? (
        <HarnessPickerConfigPage
          backTestId="new-chat-landing-page-back"
          onBack={() => setMenuPage(null)}
        >
          {selectedEntry &&
            selectedAgentAction &&
            renderAgentAction(selectedEntry.id, selectedAgentAction)}
          {selectedConfigContent}
        </HarnessPickerConfigPage>
      ) : showCustom ? (
        // Mobile drill-in page for the Agents outside the pins.
        <div className="animate-in fade-in-0 slide-in-from-right-2 duration-150">
          <DropdownMenuItem
            data-testid="new-chat-landing-page-back"
            onSelect={(e) => {
              e.preventDefault();
              setMenuPage(null);
            }}
            className="mobile-touch-target items-center font-medium"
          >
            <ChevronLeftIcon className="size-4 shrink-0 opacity-70" />
            <span className="truncate">Other</span>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          {otherAgentsBody}
        </div>
      ) : (
        <>
          {/* Host comes first: keep the host header/switcher above curated, hidden, and standard lists. */}
          {showHostSwitcher ? (
            <DropdownMenuRadioGroup
              value={effectiveHost?.host_id ?? ""}
              onValueChange={(hostId) => {
                if (!hostId) return;
                if (onSelectHost) onSelectHost(hostId);
                else setLocalHostId(hostId);
              }}
              data-testid="new-chat-landing-picker-host-bar"
              aria-label="Host"
              className="mb-1 flex flex-wrap items-center gap-1 border-b border-border/60 px-2 pt-1 pb-2"
            >
              <span className="mr-0.5 text-[11px] font-medium text-muted-foreground">Host</span>
              {switchableHosts.map((candidate) => {
                const activeHost = effectiveHost?.host_id === candidate.host_id;
                const offline = candidate.status !== "online";
                return (
                  <DropdownMenuRadioItem
                    key={candidate.host_id}
                    value={candidate.host_id}
                    disabled={offline}
                    data-testid={`new-chat-landing-picker-host-${candidate.host_id}`}
                    onSelect={(event) => {
                      event.preventDefault();
                    }}
                    className={cn(
                      "inline-flex w-auto max-w-[9.5rem] cursor-pointer items-center gap-1 rounded-md border px-2 py-0.5 text-xs leading-5 transition-colors [&_[data-slot=dropdown-menu-radio-item-indicator]]:hidden",
                      activeHost
                        ? "border-foreground/25 bg-muted font-medium text-foreground"
                        : "border-transparent bg-transparent text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                      offline && "opacity-60",
                    )}
                  >
                    <span
                      aria-hidden="true"
                      className={cn(
                        "size-1.5 shrink-0 rounded-full",
                        offline ? "bg-muted-foreground/50" : "bg-emerald-500",
                      )}
                    />
                    <span className="truncate">{candidate.name || candidate.host_id}</span>
                  </DropdownMenuRadioItem>
                );
              })}
            </DropdownMenuRadioGroup>
          ) : effectiveHost && !curated ? (
            <PickerSectionHeader
              className="mb-1 border-b border-border/60 pb-1.5"
              data-testid="new-chat-landing-picker-host-header"
            >
              Host · {effectiveHost.name || effectiveHost.host_id}
            </PickerSectionHeader>
          ) : null}
          {needsHostChoice ? (
            <div
              data-testid="new-chat-landing-picker-select-host"
              role="status"
              className="px-2 py-2.5 text-xs leading-4 whitespace-normal text-muted-foreground"
            >
              Select a host above to see its installed agents.
            </div>
          ) : curated ? (
            // One flat list: the agents this deployment offers, in its order.
            <div data-testid="new-chat-landing-curated">
              {visibleCuratedEntries?.length === 0 ? (
                <div
                  data-testid="new-chat-landing-no-agents"
                  role="status"
                  // The menu is whitespace-nowrap; this copy is a sentence and has to wrap.
                  className="px-2 py-3 text-ui whitespace-normal text-muted-foreground"
                >
                  {curatedEmptyState.title}
                  <div className="text-xs leading-4">{curatedEmptyState.detail}</div>
                </div>
              ) : (
                visibleCuratedEntries?.map((agent) => renderEntry(agent, rowGroupFor(agent)))
              )}
            </div>
          ) : allEntriesHidden ? (
            <>
              <div
                data-testid="new-chat-landing-all-hidden"
                role="status"
                className="px-2 py-3 text-ui whitespace-normal text-muted-foreground"
              >
                Every entry is hidden.
                <div className="text-xs leading-4">
                  Turn some back on in Settings, under Appearance.
                </div>
              </div>
              {createAgentItem}
            </>
          ) : (
            <>
              {/* Smart Routing sits above the host's agents when enabled. */}
              {autoHarnessAvailable && (
                <>
                  <DropdownMenuItem
                    data-testid="new-chat-landing-harness-smart-routing"
                    data-active={autoHarnessActive ? "true" : undefined}
                    onSelect={() => {
                      if (!autoHarnessAvailable) return;
                      onSelectAutoHarness?.();
                    }}
                    className="mobile-touch-target group/routing items-center text-13 data-[active=true]:bg-muted data-[active=true]:text-foreground dark:data-[active=true]:bg-muted/50"
                  >
                    <WandSparklesIcon className="size-4" aria-hidden="true" />
                    <span
                      data-harness-menu-choice-label=""
                      className="min-w-0 flex-1 truncate text-left"
                    >
                      {SMART_ROUTING_LABEL}
                    </span>
                    <span className="min-w-0 truncate text-right text-xs text-muted-foreground opacity-0 group-hover/routing:opacity-100 group-focus/routing:opacity-100">
                      Harness + model
                    </span>
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                </>
              )}
              {/* Top list: installed agents on this host (default first, then recent, max 6). */}
              {ranked.top.map((agent) => renderEntry(agent, rowGroupFor(agent)))}
              {ranked.top.length === 0 && foldedEntries.length > 0 && effectiveHost && (
                <div
                  data-testid="new-chat-landing-no-installed-agents"
                  role="status"
                  className="px-2 py-1.5 text-xs leading-4 whitespace-normal text-muted-foreground"
                >
                  {ranked.foldedNotInstalled.length === foldedEntries.length
                    ? `No agents installed on ${effectiveHost.name || effectiveHost.host_id}.`
                    : ranked.foldedNeedsSetup.some(
                          (entry) => ranked.statusLabels.get(entry.id) === "Status unknown",
                        )
                      ? `Waiting for ${effectiveHost.name || effectiveHost.host_id} to report installed agents.`
                      : `No ready agents on ${effectiveHost.name || effectiveHost.host_id}.`}
                </div>
              )}
              {/* Folded section (collapsed by default): installed overflow + secondary AG,
                then needs-setup, then agents not installed on this host ordered last. */}
              {foldedEntries.length > 0 && (
                <>
                  <DropdownMenuItem
                    data-testid="new-chat-landing-harness-more"
                    aria-expanded={foldedOpen}
                    onSelect={(event) => {
                      event.preventDefault();
                      if (!foldedOpen) {
                        onPrefetchEntries?.(
                          foldedEntries
                            .filter((agent) => rowGroupFor(agent) === "harness")
                            .map((agent) => agent.id),
                        );
                      }
                      setFoldedOpen((current) => !current);
                    }}
                    className="mobile-touch-target cursor-pointer items-center text-muted-foreground"
                  >
                    {foldedOpen ? (
                      <ChevronDownIcon className="size-4 shrink-0 text-muted-foreground/70" />
                    ) : (
                      <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground/70" />
                    )}
                    <HarnessMenuNavigationLabel>{otherHarnessLabel}</HarnessMenuNavigationLabel>
                  </DropdownMenuItem>
                  {foldedOpen && (
                    <div
                      data-testid="new-chat-landing-folded-section"
                      role="group"
                      aria-label="More agents"
                    >
                      {ranked.foldedInstalled.map((agent) =>
                        renderEntry(agent, rowGroupFor(agent)),
                      )}
                      {ranked.foldedNeedsSetup.map((agent) =>
                        renderEntry(agent, rowGroupFor(agent)),
                      )}
                      {ranked.foldedNotInstalled.length > 0 && (
                        <>
                          {(ranked.foldedInstalled.length > 0 ||
                            ranked.foldedNeedsSetup.length > 0) && (
                            <PickerSectionHeader
                              className="pt-1.5"
                              data-testid="new-chat-landing-not-installed-header"
                            >
                              Not installed
                            </PickerSectionHeader>
                          )}
                          {ranked.foldedNotInstalled.map((agent) =>
                            renderEntry(agent, rowGroupFor(agent)),
                          )}
                        </>
                      )}
                    </div>
                  )}
                </>
              )}
              {/* Multi-agent section (Debby, Polly, and upstream additions) renders last. */}
              {(pinnedEntries.length > 0 || hasOtherGroup) && (
                <>
                  {(ranked.top.length > 0 || foldedEntries.length > 0 || autoHarnessAvailable) && (
                    <DropdownMenuSeparator />
                  )}
                  <PickerSectionHeader data-testid="new-chat-landing-multi-agent-header">
                    Multi-agent
                  </PickerSectionHeader>
                  {pinnedEntries.map((agent) => renderEntry(agent, "agent"))}
                  {hasOtherGroup &&
                    (isMobile ? (
                      // Touch: drill into an "Other" page in place (with Back).
                      <DropdownMenuItem
                        data-testid="new-chat-landing-custom-agents"
                        onSelect={(e) => {
                          e.preventDefault();
                          setMenuPage("custom");
                        }}
                        className="mobile-touch-target items-center"
                      >
                        <HarnessMenuNavigationLabel>{otherAgentLabel}</HarnessMenuNavigationLabel>
                        <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground/70" />
                      </DropdownMenuItem>
                    ) : (
                      // Desktop: hover flyout submenu.
                      <DropdownMenuSub>
                        <DropdownMenuSubTrigger
                          data-testid="new-chat-landing-custom-agents"
                          className="mobile-touch-target cursor-pointer items-center"
                        >
                          <HarnessMenuNavigationLabel>{otherAgentLabel}</HarnessMenuNavigationLabel>
                        </DropdownMenuSubTrigger>
                        <HarnessPickerSubContent
                          sideOffset={-4}
                          className="composer-agent-menu max-h-[var(--radix-dropdown-menu-content-available-height)] w-[17.5rem] min-w-0 max-w-[calc(100vw-2rem)] overflow-y-auto p-2"
                        >
                          {otherAgentsBody}
                        </HarnessPickerSubContent>
                      </DropdownMenuSub>
                    ))}
                </>
              )}
            </>
          )}
        </>
      )}
      {!showConfig && !showCustom && projectBlockedCount > 0 && (
        <>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            data-testid="new-chat-landing-project-blocked-note"
            onSelect={() => onOpenProjectSettings?.()}
            disabled={!onOpenProjectSettings}
            className="whitespace-normal break-words text-xs text-muted-foreground"
          >
            {projectBlockedCount} agents blocked for this project on this host
          </DropdownMenuItem>
        </>
      )}
    </HarnessPicker>
  );
}

// Drafts survive navigation within this page load, with one slot per source.
// Successful creation clears only its slot; a page refresh starts clean.
export interface LandingDraft {
  /** Parked at prompt-link consumption: the composer keeps it in step with edits. */
  fromLink?: boolean;
  /**
   * The space whose start message a link put in this draft. A link from anywhere else, or a
   * copied message, replaces the text and clears it.
   */
  spaceId?: string;
  mcpRegistryServices?: string[];
  // `?project=` context the draft was composed under ("" = plain visit).
  // A draft restored under a DIFFERENT project only brings back its text and
  // attachments — the agent/host/workspace slots are discarded so the new
  // project's stored defaults win (the prefill writes are fill-empty-only).
  project: string;
  message: string;
  files: File[];
  /** Files and sessions tagged with "@" in ``message``. */
  mentions?: TaggedMentions;
  pickedAgentId: string | null;
  selectedHostId: string | null;
  sandboxSelected: boolean;
  sandboxProvider: string | null;
  sandboxProfile: SandboxProfileSelection | null;
  sandboxRepoSelections: LastSandboxRepo[];
  workspace: string;
  branchName: string;
  autoSeededBranch: string;
  permissionMode: string;
  approvalMode: string;
  bypassSandbox: boolean;
  codexPlanMode: boolean;
  cursorExecMode: string;
  agySkipMode: string;
  devinPermissionMode: string;
  pickedHarness: string | null;
  pickedModel: string;
  pickedEffort: string;
  pickedSpeed: string;
  costControlMode: CostControlMode;
  // Whether the agent / model / effort picker was touched this visit. Parked
  // so a same-project detour keeps a user pick authoritative over the
  // calling-defaults seed (D28).
  agentTouched: boolean;
  modelTouched: boolean;
  effortTouched: boolean;
  speedTouched: boolean;
  permissionTouched: boolean;
  // Whether the workspace slot still holds an untouched project-config seed
  // (drives the create's field omission). Parked so a same-project detour
  // neither turns an untouched seed into an "explicit" value nor the reverse.
  workspaceFromConfig: boolean;
}

const LANDING_IMPORT_DISMISSED_STORAGE_KEY = "omnigent:landing-import-dismissed";
export interface LandingDraftState {
  draft: LandingDraft | null;
  revision: number;
  nestedProvisional?: ReturnType<typeof newTempConversation>;
}

function writeLandingDraft(state: LandingDraftState, draft: LandingDraft | null): void {
  state.draft = draft;
  state.revision += 1;
}

// Test-only: clears the preserved landing draft so each case starts from a
// clean module state (the draft is module-scoped and survives unmount by
// design, which would otherwise leak between tests).
export function resetLandingDraft(): void {
  landingDrafts.clear();
  submittedKeptPromptIds.clear();
}

// An embedding host can remount or reload the page right after the composer
// strips `?prompt=`, and a remount renders before the old composer parks its
// draft, so the consumed prompt is parked at once and kept briefly here.
const LINKED_PROMPT_TTL_MS = 60_000;

// Kept prompts whose create is in flight in this document: another composer
// must not restore them, but a failed create hands them back (and a reload
// starts with an empty set, so recovery still works).
const submittedKeptPromptIds = new Set<string>();

interface KeptLinkedPrompt {
  /** Identifies this consumption; `at` only drives expiry. */
  id: string;
  text: string;
  at: number;
}

// Scoped to the server and composer; only the confirmed viewer may restore it.
function linkedPromptStorageKey(siblingSourceId: string | null): string | null {
  const server = getOmnigentServerIdentity();
  return server === null
    ? null
    : `omnigent:linked-prompt:${JSON.stringify([server, siblingSourceId])}`;
}

function keepLinkedPrompt(siblingSourceId: string | null, text: string): KeptLinkedPrompt | null {
  const key = linkedPromptStorageKey(siblingSourceId);
  const user = getCurrentUserId();
  if (key === null || user === null) return null;
  const kept = {
    id: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`,
    text,
    at: Date.now(),
  };
  try {
    sessionStorage.setItem(key, JSON.stringify({ ...kept, user }));
  } catch {
    // Nothing was kept for this prompt, and an older one must not outlive it.
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Storage is unusable; only the reload case is lost.
    }
    return null;
  }
  return kept;
}

function parseKeptLinkedPrompt(raw: string | null): (KeptLinkedPrompt & { user?: unknown }) | null {
  if (raw === null) return null;
  const kept: unknown = JSON.parse(raw);
  return typeof kept === "object" &&
    kept !== null &&
    "id" in kept &&
    "text" in kept &&
    "at" in kept &&
    typeof kept.id === "string" &&
    typeof kept.text === "string" &&
    typeof kept.at === "number"
    ? { id: kept.id, text: kept.text, at: kept.at, user: "user" in kept ? kept.user : undefined }
    : null;
}

function readKeptLinkedPrompt(siblingSourceId: string | null): KeptLinkedPrompt | null {
  const key = linkedPromptStorageKey(siblingSourceId);
  const viewer = getCurrentUserId();
  if (key === null || viewer === null) return null;
  try {
    const raw = sessionStorage.getItem(key);
    if (raw === null) return null;
    const kept = parseKeptLinkedPrompt(raw);
    if (
      kept !== null &&
      kept.text.trim() !== "" &&
      Date.now() - kept.at < LINKED_PROMPT_TTL_MS &&
      kept.user === viewer
    ) {
      if (submittedKeptPromptIds.has(kept.id)) return null;
      return { id: kept.id, text: kept.text, at: kept.at };
    }
    sessionStorage.removeItem(key);
  } catch {
    // Unreadable storage means there is nothing to restore.
  }
  return null;
}

/** Forget the kept prompt; with `owned`, only if it is still that record. */
function forgetKeptLinkedPrompt(
  siblingSourceId: string | null,
  owned: KeptLinkedPrompt | null,
): void {
  const key = linkedPromptStorageKey(siblingSourceId);
  if (key === null) return;
  try {
    if (owned !== null) {
      const stored = parseKeptLinkedPrompt(sessionStorage.getItem(key));
      if (stored === null || stored.id !== owned.id) return;
    }
    sessionStorage.removeItem(key);
  } catch {
    // Nothing was kept.
  }
}

function NewChatWorkspaceControls({
  children,
  disabled,
}: {
  children: ReactNode;
  disabled: boolean;
}) {
  const isMobile = useIsMobileViewport();
  if (!isMobile) return children;
  return (
    <fieldset
      disabled={disabled}
      className="new-chat-workspace-controls relative isolate z-30 min-w-0 max-w-full self-center rounded-[20px] [--omni-glass-drop-shadow:0_0_#0000]"
    >
      <OmniGlassSurface borderRadius={20} className="-z-10" />
      {children}
    </fieldset>
  );
}

/**
 * `projectName` scopes the composer to a project, as `?project=` does, for the
 * project home's floating composer; `onSessionStarted` hides it after a start.
 */
export function NewChatLandingScreen({
  seed: composerSeed,
  onCreatingChange,
  projectName,
  onSessionStarted,
  onClose,
}: {
  projectName?: string;
  onSessionStarted?: () => void;
  seed?: { project: string; prompt: string };
  onCreatingChange?: (creating: boolean) => void;
  onClose?: () => void;
} = {}) {
  const floating = useComposerPresentation().kind === "floating";
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const siblingSourceId = params.get("sibling");
  const info = useServerInfo();
  const supportsNested = info !== "loading" && info.sibling_sessions === true;
  const source = useQuery({
    queryKey: ["sibling-source", siblingSourceId],
    queryFn: () => getSessionSlim(siblingSourceId!),
    enabled: siblingSourceId !== null && supportsNested,
  });
  if (siblingSourceId && info !== "loading" && !supportsNested)
    return (
      <div role="alert" className="p-6">
        Nested agents are not available on this server.
      </div>
    );
  if (siblingSourceId && source.isPending)
    return (
      <div role="status" className="p-6">
        Loading source session…
      </div>
    );
  if (siblingSourceId && source.isError)
    return (
      <div role="alert" className="space-y-3 p-6">
        <p>Source session is unavailable.</p>
        <Button
          variant="outline"
          onClick={() => {
            const draft = ownedLandingDraft(landingDrafts.get(landingDraftKey(siblingSourceId)));
            navigate(draft ? newSessionLocation(draft.message, draft.files) : "/");
          }}
        >
          Continue in a new session
        </Button>
      </div>
    );
  const content = (
    <NewChatLandingContent
      key={siblingSourceId ?? "standalone"}
      composerSeed={composerSeed}
      onCreatingChange={onCreatingChange}
      siblingSourceId={siblingSourceId}
      siblingSource={source.data}
      projectHomeName={projectName}
      onSessionStarted={onSessionStarted}
      onClose={onClose}
    />
  );
  // The panel is a desktop window narrower than the mobile breakpoint by design.
  return floating ? (
    <DesktopWindowContext.Provider value>{content}</DesktopWindowContext.Provider>
  ) : (
    content
  );
}

function NewChatLandingContent({
  composerSeed,
  onCreatingChange,
  siblingSourceId,
  siblingSource,
  projectHomeName,
  onSessionStarted,
  onClose,
}: {
  composerSeed?: { project: string; prompt: string };
  onCreatingChange?: (creating: boolean) => void;
  siblingSourceId: string | null;
  siblingSource?: Awaited<ReturnType<typeof getSessionSlim>>;
  projectHomeName?: string;
  onSessionStarted?: () => void;
  onClose?: () => void;
}) {
  const harnessCapabilities = useHarnessCapabilities();
  const [draftServer] = useState(getOmnigentServerIdentity);
  const [draftViewer] = useState(getCurrentUserId);
  const [draftState] = useState<LandingDraftState>(() => {
    if (composerSeed) return { draft: null, revision: 0 };
    const key = landingDraftKey(siblingSourceId, draftServer, draftViewer);
    const state = landingDrafts.get(key) ?? { draft: null, revision: 0 };
    landingDrafts.set(key, state);
    return state;
  });
  const [landingDraft] = useState(() => ownedLandingDraft(draftState));
  const navigate = useNavigate();
  const replaceSearchParams = useReplaceSearchParams();
  const [searchParams] = useSearchParams();
  const linkedPrompt = composerSeed?.prompt ?? searchParams.get("prompt");
  // Text to add after the message already here (a space's later Reply); without one, the prompt.
  const linkedAppend = searchParams.get(PROMPT_APPEND_PARAM);
  const handoffToken = searchParams.get(NEW_SESSION_HANDOFF_PARAM);
  // A copied message replaces the whole draft, even with no text or files. Read
  // once: the link effect below releases the token.
  const [handoff] = useState(() => peekNewSessionHandoff(handoffToken));
  const queryClient = useQueryClient();
  const isMobileViewport = useIsMobileViewport();
  const preventsKeyboardSubmit = isMobileViewport;
  // The floating New Agent panel renders this same screen with its own chrome.
  const presentation = useComposerPresentation();
  const floating = presentation.kind === "floating" ? presentation : null;
  const openAppPage = (page: ComposerAppPage) =>
    floating ? floating.openAppPage(page) : navigate(page);
  const [savedSubmitWithModEnter] = useState(() => readSubmitWithModEnter());
  // A panel prompt is often drafted across lines, so only ⌘↵ sends there.
  const submitWithModEnter = floating !== null || savedSubmitWithModEnter;
  // Single send-telemetry point (see handleCreate). Emitting there rather than
  // via the Start button's componentId covers Enter-key sends too, which never
  // submit the form and would otherwise bypass the Button entirely.
  const { trackClick } = useOmnigentAnalytics();
  const heading = useHeading();
  const poweredBy = usePoweredBy();
  const serverUrl = getCliServerUrl();

  // Project driving this visit, when the sidebar's per-project "new session"
  // pencil landed here with a `?project=` query param. Empty otherwise.
  const [embeddedProject, setEmbeddedProject] = useState(composerSeed?.project ?? "");
  const projectParam = composerSeed
    ? embeddedProject
    : (projectHomeName ?? searchParams.get("project") ?? "");
  const onProjectHome = projectHomeName !== undefined;
  const [cacheUser, setCacheUser] = useState(getCurrentUserId);
  useEffect(() => {
    if (cacheUser !== null) return;
    let cancelled = false;
    // Share the boot identity probe; never read another account's preview.
    void resolveIdentity().then((user) => {
      if (!cancelled) setCacheUser(user);
    });
    return () => {
      cancelled = true;
    };
  }, [cacheUser]);
  const pickerCacheKey = getNewChatPickerCacheKey(
    siblingSourceId ? `sibling:${siblingSourceId}` : projectParam,
    cacheUser,
  );
  // Snapshot once per scope: editing a cached menu changes the saved preferences.
  const cachedPickerOptions = useMemo(
    () => readNewChatPickerOptionsCache(pickerCacheKey),
    [pickerCacheKey],
  );
  // Project config supplies placement (host / workspace / worktree) hints;
  // host roots supply real-host placement. The agent / model / effort come
  // from the server calling-defaults chain once the host is known.
  // `?project=` carries the project NAME, so resolve it to the first-class id
  // the config endpoint needs; a label-only folder (id null) or plain visit
  // has no config to read.
  const { data: projectList, isLoading: projectListLoading } = useProjects();
  const configProjectId = useMemo(
    () =>
      projectParam !== ""
        ? ((projectList ?? []).find((p) => p.name === projectParam)?.id ?? null)
        : null,
    [projectList, projectParam],
  );
  const { data: storedProjectConfig, isLoading: projectConfigLoading } =
    useProjectConfig(configProjectId);
  // Same query key as the Code settings section, so both read one cached
  // collaboration snapshot. Only a real project has a code repository.
  const { data: projectCollaboration, isPending: projectCollaborationPending } = useQuery({
    queryKey: ["project-collaboration", configProjectId],
    queryFn: () => getProjectCollaboration(configProjectId as string),
    enabled: configProjectId !== null,
    retry: false,
  });
  const {
    data: projectHostRoots,
    isLoading: projectHostRootsLoading,
    isError: projectHostRootsError,
  } = useProjectHostRoots(configProjectId);
  // Normalize into the machine's shape. `undefined` = still loading (the machine
  // waits so a generic default can't win the race); `{}` = nothing to wait for
  // (plain visit / label-only folder / genuinely empty config), so it settles
  // immediately and the generic defaults take over.
  const prefillConfig = useMemo<ProjectPrefillConfig | undefined>(() => {
    // A project-scoped visit must resolve name → id via the projects list
    // before we know whether there's a config to read — until it loads, the id
    // is falsely null, so wait rather than settle prematurely.
    if (projectParam !== "" && projectListLoading) return undefined;
    if (configProjectId !== null && projectConfigLoading) return undefined;
    const c = storedProjectConfig;
    if (!c) return {};
    return {
      hostId: c.host_id,
      workspace: c.workspace,
      useWorktree: c.use_worktree,
      sandboxProvider: c.sandbox_provider,
      repository: projectRepository(c.repository),
    };
  }, [
    projectParam,
    projectListLoading,
    configProjectId,
    projectConfigLoading,
    storedProjectConfig,
  ]);

  // Agent the calling-defaults seed resolved for this project visit; pinned
  // into discovery so a per-host default outside the first page stays pickable.
  const [callingSeedAgentId, setCallingSeedAgentId] = useState<string | null>(null);
  // Preserve a seeded agent through name deduplication when it is in the
  // catalog or first 30 Mine sessions. Templates render while Mine is loading.
  const {
    data: agents,
    isLoading: agentsLoading,
    isError: agentsError,
    isPlaceholderData: agentsArePlaceholder,
  } = useAvailableAgents({
    pinnedAgentIds: callingSeedAgentId != null ? [callingSeedAgentId] : [],
  });
  // The fork's managed agent library: server-side custom agents that are not
  // in the session-derived catalog. Merged into the picker below.
  const customCatalog = useCustomAgents();
  // Each saved Agent's lead host (null = the session's picked host): the
  // picker's host-first "Other…" ordering, and picking an Agent moves the
  // host chip to its lead host.
  const savedAgentLeadHosts = useMemo(() => {
    const map = new Map<string, string | null>();
    for (const row of customCatalog.data ?? []) {
      map.set(row.id, row.members?.find((member) => member.lead)?.host_id ?? null);
    }
    return map;
  }, [customCatalog.data]);
  const info = useServerInfo();
  // refetchOnFocus: returning from a terminal `omni setup` must clear the
  // readiness badge even if the live push was missed while the tab was hidden.
  const {
    data: destinationHosts,
    isLoading: hostsLoading,
    isError: hostsError,
  } = useHosts({ refetchOnFocus: true, sourceHostId: siblingSource?.hostId });
  const { data: liveSiblingDestinations } = useSiblingSessionDestinations(
    !!siblingSourceId && info !== "loading" && info.sibling_sessions === true,
  );
  const siblingDestinationPolicy =
    liveSiblingDestinations ??
    (info !== "loading" ? (info.sibling_session_destinations ?? "any_host") : "current_host");
  const bundleWorkspacesSupported = info !== "loading" && info.session_bundle_workspaces === true;
  const siblingMayUseOtherHosts = !siblingSourceId || siblingDestinationPolicy === "any_host";
  const hosts = useMemo(
    () =>
      siblingSourceId && siblingDestinationPolicy !== "any_host"
        ? destinationHosts?.filter((host) => host.host_id === siblingSource?.hostId)
        : destinationHosts,
    [destinationHosts, siblingDestinationPolicy, siblingSource?.hostId, siblingSourceId],
  );

  // Offer an import affordance on the empty landing: a brand-new user with no
  // Omnigent sessions can pull in their existing local CLI history. Same query
  // key ChatPage already holds, so this reuses the cache. Wait for data before
  // deciding so the button doesn't flash for returning users.
  const { data: conversationsData } = useLoadedConversations();
  const hasNoSessions =
    conversationsData !== undefined &&
    conversationsData.pages.every((page) => page.data.length === 0);
  const [importPromptDismissed, setImportPromptDismissed] = useState(() => {
    try {
      return localStorage.getItem(LANDING_IMPORT_DISMISSED_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  // Filter and order selectable agents by deployment curation.
  const curation = pickerCuration(info);
  const agentList = useMemo(() => {
    const selectable = selectableSessionAgents([
      // A session-derived row for an agent that came from a library template
      // is a duplicate of the catalog entry below, so it is dropped — unless
      // the seed pinned that exact id, which must stay selectable.
      ...((agentsLoading ? cachedPickerOptions?.agents : undefined) ?? agents ?? []).filter(
        (agent) => !agent.templateId || agent.id === callingSeedAgentId,
      ),
      ...(customCatalog.data ?? []).map(customAgentForPicker),
    ]);
    if (curation.restrictToAgentNames.size === 0) return selectable;
    const allowed = selectable.filter((agent) => curation.restrictToAgentNames.has(agent.name));
    const order = [...curation.restrictToAgentNames];
    return allowed.sort((first, second) => order.indexOf(first.name) - order.indexOf(second.name));
  }, [
    agents,
    agentsLoading,
    cachedPickerOptions,
    customCatalog.data,
    callingSeedAgentId,
    curation.restrictToAgentNames,
  ]);

  // Split the picker into "Harnesses" (harness-backed picks — the native
  // terminal CLIs plus generic-ACP harness agents like Grok / Devin / Kilocode)
  // and "Agents" (composed SDK / bundle agents like Polly & Debby plus custom
  // user-registered agents). Harness-backed vs composed, NOT the builtins/customs
  // split: Polly & Debby are built-ins but are composed agents, so they stay
  // under "Agents". ACP agents aren't native, so they fold into "More". The
  // user's own agents stay under "Agents" even on a native harness, so one never
  // passes for a harness row (or for the Claude Code wrapper Smart Routing binds).
  const { harnesses: harnessEntries, agents: agentEntries } = useMemo(
    () => partitionPickerEntries(agentList),
    [agentList],
  );

  // "Create custom agent" dialog state and pending bundle. When the user
  // creates a custom agent via the dialog, the bundle input is stored
  // here and the picker switches to a virtual "pending" agent entry. On
  // form submit, handleCreate detects the pending bundle, builds the
  // tar.gz, and uses multipart POST instead of the normal JSON path.
  const [createAgentOpen, setCreateAgentOpen] = useState(false);
  const [pendingAgent, setPendingAgent] = useState<AgentBundleInput | null>(null);
  // Picker Edit targets: a saved Agent opens the Settings editor on its
  // catalog row, a built-in opens the read-only view that can duplicate it.
  const [editingAgent, setEditingAgent] = useState<CustomAgent | null>(null);
  const [viewingBuiltinAgent, setViewingBuiltinAgent] = useState<AvailableAgent | null>(null);
  // Sentinel id for the pending custom agent in the picker dropdown.
  const PENDING_AGENT_ID = "__pending_custom_agent__";

  // Surface element backing the iOS native server switcher overlay. In title
  // mode the top row stays clear on every main surface, including this landing
  // screen; opening the sidebar moves the switcher there just like ChatPage.
  const [landingSurface, setLandingSurface] = useState<HTMLElement | null>(null);
  const { nativeMobileHeaderMode } = useSessionNavigationPreferences();
  const sidebarOpen = useAppShellSidebarOpen();
  useNativeServerSwitcherForMainSurface(landingSurface, true, {
    headerMode: nativeMobileHeaderMode,
    sidebarOpen,
  });

  // Draft restore is project-scoped: the user's text and attachments always
  // come back, but agent/host/workspace slots parked under another project's
  // visit (or a plain one) must not beat THIS visit's project defaults —
  // strip them so the prefill machine (fill-empty-only) can seed. Read once
  // per mount; only the lazy state initializers below consume it.
  const restoredDraft: LandingDraft | null = composerSeed
    ? null
    : landingDraft === null || landingDraft.project === projectParam
      ? landingDraft
      : {
          ...landingDraft,
          pickedAgentId: null,
          pickedHarness: null,
          selectedHostId: null,
          sandboxSelected: false,
          sandboxProvider: null,
          sandboxProfile: null,
          // The repo inputs compose the managed create's workspace string, so
          // they are location state too — keeping them would clone another
          // project's repository into this project's sandbox.
          sandboxRepoSelections: [],
          workspace: "",
          branchName: "",
          // The branch may be the worktree-default's auto-seed, generated for
          // the other visit's workspace — drop the marker with it so the
          // seed/retract machinery starts clean for this visit.
          autoSeededBranch: "",
          // Slots parked under another project's visit are dropped with their
          // touched flags, so this project's calling defaults seed cleanly.
          agentTouched: false,
          modelTouched: false,
          effortTouched: false,
        };

  // Touched pickers for the calling-defaults seed; a same-project remount
  // restores them with the drafted picks.
  const agentTouchedRef = useRef(restoredDraft?.agentTouched ?? false);
  const modelTouchedRef = useRef(restoredDraft?.modelTouched ?? false);
  const effortTouchedRef = useRef(restoredDraft?.effortTouched ?? false);

  // Restore from storage only without a parked draft. A parked draft with the
  // same text takes over cleanup of the kept copy; a different one (e.g. a
  // failed create's recovered text) supersedes it.
  const [keptLinkedPrompt] = useState(() =>
    !composerSeed && handoff === null && !linkedPrompt?.trim()
      ? readKeptLinkedPrompt(siblingSourceId)
      : null,
  );
  const restoresKeptLinkedPrompt = keptLinkedPrompt !== null && landingDraft === null;
  const [ownsKeptLinkedPrompt] = useState(
    () => restoresKeptLinkedPrompt || landingDraft?.message === keptLinkedPrompt?.text,
  );
  const keptLinkedRef = useRef<KeptLinkedPrompt | null>(
    ownsKeptLinkedPrompt ? keptLinkedPrompt : null,
  );
  const submittedLinkedPromptRef = useRef<KeptLinkedPrompt | null>(null);
  const delayedLinkRef = useRef<string | null>(null);
  const mayRestoreAfterIdentityRef = useRef(
    !composerSeed &&
      handoff === null &&
      !linkedPrompt?.trim() &&
      landingDraft === null &&
      cacheUser === null,
  );
  // A prompt restored from storage joins the same lifecycle as a consumed link.
  const syncsParkedDraftRef = useRef(landingDraft?.fromLink === true || restoresKeptLinkedPrompt);
  useEffect(() => {
    if (keptLinkedPrompt !== null && !ownsKeptLinkedPrompt) {
      forgetKeptLinkedPrompt(siblingSourceId, keptLinkedPrompt);
    }
  }, [keptLinkedPrompt, ownsKeptLinkedPrompt, siblingSourceId]);
  // A handoff or prompt link replaces the parked draft's text, and with it the
  // tags that text's tokens pointed at.
  const restoresDraftText =
    !composerSeed && handoff === null && !linkedPrompt?.trim() && !restoresKeptLinkedPrompt;
  // A link that adds text after the parked message keeps that message, and so its tags.
  const appendsToRestoredDraft =
    !composerSeed &&
    handoff === null &&
    Boolean(linkedPrompt?.trim()) &&
    Boolean(linkedAppend?.trim()) &&
    (restoredDraft?.message ?? "").trim() !== "";
  const [message, setMessage] = useState<string>(() => {
    if (composerSeed) return composerSeed.prompt;
    if (handoff !== null) return handoff.text;
    // Its tags only survive if the parked text is in the box from the start.
    if (appendsToRestoredDraft)
      return `${(restoredDraft?.message ?? "").trimEnd()}\n\n${linkedAppend}`;
    if (linkedPrompt?.trim()) return linkedPrompt;
    if (restoresKeptLinkedPrompt) return keptLinkedPrompt?.text ?? "";
    return restoredDraft?.message ?? "";
  });
  // The message a link mounting this composer found here, before its prompt took the box: what
  // the link's added text goes after. Null once used, or when the composer mounted without one.
  const messageBeforeLinkRef = useRef<string | null>(
    handoff === null && linkedPrompt?.trim() ? (restoredDraft?.message ?? "") : null,
  );
  // Filled in once the mention browser below owns the tags.
  const clearTaggedMentionsRef = useRef<() => void>(() => {});
  // The link last taken: React's development replay of this effect, before the link's query is
  // removed, must not add its text a second time. Another navigation, even with the same text,
  // is a new link.
  const consumedLinkRef = useRef<URLSearchParams | null>(null);
  // The space whose start message is in the draft; see `LandingDraft.spaceId`.
  const linkSpaceRef = useRef<string | undefined>(restoredDraft?.spaceId);
  useEffect(() => {
    if (composerSeed || (!searchParams.has("prompt") && handoffToken === null)) return;
    if (consumedLinkRef.current === searchParams) return;
    consumedLinkRef.current = searchParams;
    if (linkedPrompt?.trim()) {
      mayRestoreAfterIdentityRef.current = false;
      const current = messageBeforeLinkRef.current ?? draftRef.current.message;
      messageBeforeLinkRef.current = null;
      const appending = Boolean(linkedAppend?.trim()) && current.trim() !== "";
      const next = appending ? `${current.trimEnd()}\n\n${linkedAppend}` : linkedPrompt;
      // Added text keeps the draft's space; a replacing link's text is from its own.
      if (!appending) linkSpaceRef.current = searchParams.get(SPACE_START_PARAM) ?? undefined;
      setMessage(next);
      // Added text keeps the message's tags; a replacing link's text is literal, so the parked
      // copy carries none of the old tags.
      if (!appending) clearTaggedMentionsRef.current();
      writeLandingDraft(draftState, {
        ...draftRef.current,
        message: next,
        ...(appending ? {} : { mentions: undefined }),
        fromLink: true,
        spaceId: linkSpaceRef.current,
      });
      syncsParkedDraftRef.current = true;
      keptLinkedRef.current = keepLinkedPrompt(siblingSourceId, next);
      delayedLinkRef.current = getCurrentUserId() === null ? next : null;
    } else if (handoff !== null) {
      // The handoff replaced the draft, so a prompt kept for this composer is stale.
      linkSpaceRef.current = undefined;
      keptLinkedRef.current = null;
      delayedLinkRef.current = null;
      forgetKeptLinkedPrompt(siblingSourceId, null);
    }
    // Consume the link once so returning to the composer preserves edits.
    const remaining = new URLSearchParams(searchParams);
    remaining.delete("prompt");
    remaining.delete(PROMPT_APPEND_PARAM);
    remaining.delete(NEW_SESSION_HANDOFF_PARAM);
    forgetNewSessionHandoff(handoffToken);
    replaceSearchParams(remaining);
  }, [
    composerSeed,
    linkedPrompt,
    linkedAppend,
    handoffToken,
    handoff,
    searchParams,
    replaceSearchParams,
    draftState,
    siblingSourceId,
  ]);
  useEffect(() => {
    if (cacheUser === null) {
      if (message !== "") mayRestoreAfterIdentityRef.current = false;
      return;
    }
    const delayed = delayedLinkRef.current;
    delayedLinkRef.current = null;
    if (delayed !== null && message === delayed && !submittedRef.current) {
      keptLinkedRef.current = keepLinkedPrompt(siblingSourceId, delayed);
    }
    if (!mayRestoreAfterIdentityRef.current) return;
    mayRestoreAfterIdentityRef.current = false;
    if (message !== "") return;
    const kept = readKeptLinkedPrompt(siblingSourceId);
    if (kept === null) return;
    keptLinkedRef.current = kept;
    syncsParkedDraftRef.current = true;
    setMessage(kept.text);
  }, [cacheUser, message, siblingSourceId]);
  // Once the user acts on the prompt, a reload must not bring the link's text
  // back over their work. Any change to the text counts (typing, dictation,
  // slash completion, clearing).
  useEffect(() => {
    const kept = keptLinkedRef.current;
    if (kept === null || message === kept.text) return;
    keptLinkedRef.current = null;
    forgetKeptLinkedPrompt(siblingSourceId, kept);
  }, [message, siblingSourceId]);
  // A draft parked at link consumption is the only copy a same-commit remount can
  // read, so it follows every edit; a submitted draft stays spent.
  useEffect(() => {
    if (
      !syncsParkedDraftRef.current ||
      submittedRef.current ||
      (siblingSourceId && draftState.nestedProvisional !== nestedProvisionalRef.current)
    )
      return;
    // The render's snapshot can predate the link that just set the draft's space.
    writeLandingDraft(draftState, {
      ...draftRef.current,
      fromLink: true,
      spaceId: linkSpaceRef.current,
    });
  }, [message, draftState, siblingSourceId]);
  const [mcpAuthorizing, setMcpAuthorizing] = useState(false);
  // Composer text captured when voice dictation starts, so Esc can revert to it.
  const voiceSnapshotRef = useRef("");
  // Stable, so typing doesn't re-render the memoized mic button.
  const handleVoiceStart = useStableCallback(() => {
    voiceSnapshotRef.current = message;
  });
  const handleVoiceDiscard = useStableCallback(() => setMessage(voiceSnapshotRef.current));
  const textareaRef = useRef<ComposerTextTarget | null>(null);
  // Held as state too, so an engine switch that replaces the input re-binds the mention mirror.
  const [textareaNode, setTextareaNode] = useState<ComposerTextTarget | null>(null);
  const bindTextarea = useCallback((element: ComposerTextTarget | null) => {
    textareaRef.current = element;
    setTextareaNode(element);
  }, []);
  const composerEngine = useRequestedComposerEngine();
  const [tailCaret, setTailCaret] = useState<number | null>(null);
  const [hoveredFileIndex, setHoveredFileIndex] = useState<number | null>(null);
  // Caret a state-spliced token insertion could not set in the DOM, and
  // whether the user has ever put a caret in the field (an unfocused field
  // inserts at its end, not at index 0).
  const pendingCaretRef = useRef<{ caret: number } | null>(null);
  const focusedFieldRef = useRef(false);
  const submitTooltipTriggerRef = useRef<HTMLSpanElement>(null);
  const [submitTooltipState, setSubmitTooltipState] = useState<"closed" | "open" | "pinned">(
    "closed",
  );
  // Declared after textareaRef so dictation can place the caret after the
  // text it inserts (and insert at the caret rather than the draft's end).
  const dictation = useDictationInsert(message, setMessage, textareaRef);
  // The CSS max-height keeps the reference's 180px scrolling cap while the
  // shared hook continues to grow from the one-row minimum.
  useAutoGrowTextarea(textareaRef, message, 9);
  // A restored draft's caret belongs after its text, not at index 0.
  const initialCaretPlacedRef = useRef(false);
  useLayoutEffect(() => {
    if (initialCaretPlacedRef.current) return;
    initialCaretPlacedRef.current = true;
    if (message.length > 0) textareaRef.current?.setSelectionRange(message.length, message.length);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  useLayoutEffect(() => {
    const pending = pendingCaretRef.current;
    if (!pending) return;
    pendingCaretRef.current = null;
    textareaRef.current?.setSelectionRange(pending.caret, pending.caret);
  });

  // The chip inserter comes from useMentionBrowser, set up further down.
  const attachPastedFilesRef = useRef<
    (
      files: File[],
      target: ComposerTextTarget,
      trayFiles: File[],
    ) => { placed: File[]; refused: File[] }
  >(() => ({ placed: [], refused: [] }));
  const chipTokensRef = useRef<() => readonly string[]>(() => []);
  const dechipFileRef = useRef<(file: File) => void>(() => {});
  // Track files placed directly as `@filename` chips in CodeMirror so `onAccepted`
  // doesn't also stamp `[image N]` / `[file N]` tokens over them.
  const pastedChipFilesRef = useRef<Set<File>>(new Set());

  // Attachments for the first message — same affordances as the in-session
  // composer (paperclip + paste); carried to ChatPage via the pending
  // initial prompt and sent with the auto-dispatched first turn. Validation
  // rejects unsupported types and oversized files before the session exists
  // — without it the upload only fails after the session is created and
  // navigated into, where the first turn's 415 strands the typed message in
  // a session the user never wanted.
  const {
    files,
    attachmentError,
    accept: fileAccept,
    addFiles,
    removeFile: removeAttachment,
    restoreFiles,
    onPaste,
    clearError,
  } = useComposerAttachments({
    initialFiles: composerSeed
      ? (restoredDraft?.files ?? [])
      : (handoff?.files ?? restoredDraft?.files ?? []),
    limits: info !== "loading" ? info.attachment_limits : undefined,
    // Fork mod: accepted files take their `[image N]` / `[file N]` label and a
    // visible token at the caret. Runs before the append commits, so `files`
    // is still the prior list the labels count from.
    onAccepted: (accepted) => {
      const trayAccepted = accepted.filter((file) => !pastedChipFilesRef.current.delete(file));
      if (trayAccepted.length > 0 && composerEngine !== "codemirror") {
        assignLabels(trayAccepted, files);
        const outcome = insertTokenFiles(
          textareaRef.current,
          message,
          trayAccepted,
          focusedFieldRef.current,
        );
        if (!outcome.applied) {
          setMessage(outcome.text);
          pendingCaretRef.current = { caret: outcome.caret };
        }
      }
    },
    // A file leaving the tray turns its chips back into plain text.
    onRemoved: (removed) => {
      for (const file of removed) dechipFileRef.current(file);
    },
    onPasteChips:
      composerEngine === "codemirror"
        ? (pasted, target, trayFiles) => {
            const result = attachPastedFilesRef.current(pasted, target, trayFiles);
            for (const file of result.placed) pastedChipFilesRef.current.add(file);
            return result;
          }
        : undefined,
    chipTokens: () => chipTokensRef.current(),
  });
  const fileInputRef = useRef<HTMLInputElement>(null);
  // Fork mod: removing a tile also removes its token from the text.
  const removeFile = (index: number) => {
    const edit = removeFileTokens({ quotes: [], text: message }, index, files)[0];
    if (edit) setMessage(edit.text);
    removeAttachment(index);
  };

  // The panel's prompt takes the keyboard each time the panel does, after any kept draft.
  useEffect(() => {
    if (!floating) return;
    return floating.subscribeShown(() => {
      const input = textareaRef.current;
      if (!input) return;
      const end = input.value.length;
      input.setSelectionRange(end, end);
      input.focus({ preventScroll: true });
      // Setting the caret doesn't scroll, so a long draft shows its end where typing goes.
      if (isComposerTextarea(input)) input.scrollTop = input.scrollHeight;
      else input.revealCaret();
    });
  }, [floating]);
  // A cancelled native picker fires `cancel`, which React has no prop for.
  useEffect(() => {
    const input = fileInputRef.current;
    if (!floating || !input) return;
    const closed = () => floating.onFilePicker("closed");
    input.addEventListener("cancel", closed);
    return () => input.removeEventListener("cancel", closed);
  }, [floating]);

  // Drag-and-drop — as in the in-session composer, a file dropped anywhere on
  // the landing surface attaches here. Declared after ``landingSurface``.
  const isDragActive = useFileDropTarget(landingSurface, addFiles);

  // Gates the sandbox host option: only servers whose sandbox
  // config can actually serve a managed launch advertise it. "loading"
  // fails closed (option hidden) until the boot probe resolves.
  const profilesEnabled = sandboxProfilesEnabled(info);
  const managedSandboxesEnabled =
    info !== "loading" &&
    info.managed_sandboxes_enabled &&
    (!siblingSourceId || siblingDestinationPolicy !== "current_host");
  const mcpRegistryEnabled = info !== "loading" && !!info.enabled_connections?.includes("mcp");
  const {
    selected: mcpRegistryServices,
    draftSelection: mcpRegistryDraftSelection,
    toggle: toggleMcpRegistryService,
    catalog: mcpRegistryCatalog,
    selectionError: mcpSelectionError,
    servicesForLaunch: mcpServicesForLaunch,
  } = useMcpRegistrySelection(restoredDraft?.mcpRegistryServices, mcpRegistryEnabled);
  const smartRoutingEnabled = info !== "loading" && info.smart_routing_enabled;
  // Which router can answer a pick. The external AI-Gateway router only covers
  // a family the host runs through the gateway; the built-in judge covers any
  // family. Read once here and reused by every routing gate below. "loading"
  // reads as neither, so no routing surface flashes in before the probe lands.
  const externalRoutingConfigured = info !== "loading" && info.smart_routing_sources.external;
  const ossRoutingConfigured = info !== "loading" && info.smart_routing_sources.oss;
  // Gates the whole UI-driven setup experience (Set up affordance + dialog +
  // collapsed badge). OFF → the composer/picker fall back to the original
  // "run omni setup" guidance, so a disabled flag is a no-op on the UI.
  const harnessInstallEnabled = isFeatureEnabled(info, "harness_install");
  // Unfiltered brain-harness labels: safe for membership checks and for
  // labelling an existing pick, but the OPTIONS offered in the gear modal use
  // the gated `brainHarnessLabels` below, which drops the fully-auto row when
  // neither router can back both arms.
  const brainHarnessLabelsAll = useBrainHarnessLabels(smartRoutingEnabled);
  // Provider-named label for the sandbox option (e.g. "Modal Sandbox"),
  // falling back to the generic "New Sandbox" when the server names no
  // provider.
  const sandboxLabel = sandboxOptionLabel(info !== "loading" ? info.sandbox_provider : null);
  // One picker row per configured provider; a single-provider server
  // yields exactly one.
  const sandboxProviderRows = useMemo(
    () => (info !== "loading" ? sandboxProviderOptions(info) : []),
    [info],
  );
  // The provider a sandbox pick defaults to: the sticky last pick when the
  // server still offers it, else the first offered row. Mirrors the sticky
  // host choice — the composer reopens on the provider used last. Null until
  // the rows load (info still resolving) so callers hold off seeding.
  const defaultSandboxProvider = useCallback((): string | null => {
    if (sandboxProviderRows.length === 0) return null;
    const stored = readLastSandboxProvider();
    if (stored !== null && sandboxProviderRows.includes(stored)) return stored;
    return sandboxProviderRows[0];
  }, [sandboxProviderRows]);
  // Embed-only docs seam: when the host passes additional docs and managed
  // sandboxes are unavailable, keep the sandbox row visible but disabled and
  // attach a help tooltip with a clickable link.
  const docsLinks = getOmnigentHostConfig().docsLinks;
  const newSandboxTooltipContent = docsLinks?.newSandbox;
  // Embed-only docs seam for Databricks git auth setup. Standalone leaves this
  // undefined, so no tooltip is rendered.
  const databricksGitCredentialsTooltipContent = docsLinks?.databricksGitCredentials;
  const showDisabledSandboxWithDocs =
    !managedSandboxesEnabled &&
    !!newSandboxTooltipContent &&
    (!siblingSourceId || siblingDestinationPolicy !== "current_host");

  // Seeded from the persisted last pick so a returning user starts on the
  // agent they used last; validated against the live list in
  // effectiveAgentId below (a stale id falls back to the default). A
  // project-driven visit defers to the project-prefill effect instead
  // (which falls back to the same last pick).
  const [pickedAgentId, setPickedAgentId] = useState<string | null>(
    () => restoredDraft?.pickedAgentId ?? (projectParam !== "" ? null : readLastAgentId()),
  );
  const agentExplicitlySelectedRef = useRef(false);
  const [selectedHostId, setSelectedHostId] = useState<string | null>(
    () => restoredDraft?.selectedHostId ?? siblingSource?.hostId ?? null,
  );
  // Sessions on the selected host — fetched only when a host is selected,
  // to avoid registering hundreds of sessions into the health poll at idle.
  const { data: directorySessions } = useDirectorySessions(selectedHostId !== null);
  // True when the user picked the sandbox option instead of a connected
  // host — the server provisions a sandbox host at create time
  // (host_type: "managed"), so no host_id or workspace is sent.
  const [sandboxSelected, setSandboxSelected] = useState(
    () => restoredDraft?.sandboxSelected ?? false,
  );
  // Provider the sandbox pick launches on. Seeded to the sticky last pick (or
  // the first offered row) once the picker rows load; null both before that
  // seed and for a single-provider server that names no provider.
  const [sandboxProvider, setSandboxProvider] = useState<string | null>(
    () => restoredDraft?.sandboxProvider ?? null,
  );
  const [sandboxProfile, setSandboxProfile] = useState<SandboxProfileSelection | null>(
    () => restoredDraft?.sandboxProfile ?? null,
  );
  useEffect(() => {
    if (info !== "loading" && !profilesEnabled) setSandboxProfile(null);
  }, [info, profilesEnabled]);
  const hostSelected = !sandboxSelected && selectedHostId !== null;
  const rememberedHostChoice = readLastHostChoice();
  const executionTargetSelectionPending =
    !sandboxSelected &&
    selectedHostId === null &&
    (hostsLoading ||
      info === "loading" ||
      (rememberedHostChoice === SANDBOX_HOST_CHOICE
        ? managedSandboxesEnabled
        : rememberedHostChoice
          ? (hosts ?? []).some((host) => host.host_id === rememberedHostChoice)
          : managedSandboxesEnabled || (hosts ?? []).some((host) => host.status === "online")));
  const noExecutionTargetSelected =
    !sandboxSelected && selectedHostId === null && !executionTargetSelectionPending;
  // Desktop-shell host status for THIS machine (null outside Electron), so the
  // picker can tag the current machine and offer to auto-connect it.
  const [desktopHost, setDesktopHost] = useState<HostIdentity | null>(null);
  // Whether the shell has answered, so the floating panel can wait for that answer.
  const [desktopHostAnswered, setDesktopHostAnswered] = useState(false);
  // The runner picked during desktop onboarding, preselected once it's online.
  const onboardingHost = useOnboardingRunnerHost(hosts);
  // Applied (or given up) once, after the first prefill; later resets use the usual defaults.
  const onboardingHostSettled = useRef(false);
  const [connectingThisMachine, setConnectingThisMachine] = useState(false);
  const [hostMenuOpen, setHostMenuOpen] = useState(false);
  // Error surfaced when "Run on this machine" fails (sign-in needed, enrollment
  // declined, server unreachable). Rendered in the composer body with a retry,
  // so the failure isn't silently swallowed and the user isn't stranded on the
  // "No hosts" state.
  const [connectError, setConnectError] = useState<string | null>(null);
  // Defer the connect until the dropdown has actually closed (set on select,
  // consumed in the menu's onOpenChange) — connecting while the menu is open
  // looks janky. A ref so the close handler sees it synchronously.
  const pendingConnectRef = useRef(false);
  // The desktop shell reports whether Arca is enabled. When it is, the picker
  // offers connecting the user's Arca instance as a host.
  const [arcaEnabled, setArcaEnabled] = useState(false);
  const [arcaPreviewRecovery, setArcaPreviewRecovery] = useState(false);
  const [connectingArca, setConnectingArca] = useState(false);
  const [arcaError, setArcaError] = useState<string | null>(null);
  // Mirrors pendingConnectRef for the Arca row: connect after the menu closes.
  const pendingArcaConnectRef = useRef(false);
  // Sandbox repository inputs — composed into the managed create's
  // `workspace` string (`<url>[#<branch>]`); both blank = empty
  // server-created workspace.
  // Seed from the in-session draft, else the last repos the user launched with
  // (remembered across visits) so returning users don't re-pick them. The repo
  // combobox derives its selection from each URL, so a remembered repo the
  // account can no longer access just shows unselected.
  const [sandboxRepoSelections, setSandboxRepoSelections] = useState<LastSandboxRepo[]>(
    () => restoredDraft?.sandboxRepoSelections ?? readLastSandboxRepos(),
  );
  // Whether the launch provider clones several repos (server-declared per
  // provider via /v1/info). A single-repo provider caps the picker at one, so
  // it reads as a plain single-repo picker and never offers a multi-repo menu.
  // Falls back to the server's default provider when none is picked yet, which
  // is what the launch will use.
  const effectiveSandboxProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  // The profile last picked on this provider seeds the picker, like the last provider.
  // Reread after each pick, so a composer reset in place (another project) starts on it.
  const [sandboxProfilePicks, setSandboxProfilePicks] = useState(0);
  const rememberedSandboxProfileId = useMemo(
    () => readLastSandboxProfile(effectiveSandboxProvider),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- a pick changes the stored value
    [effectiveSandboxProvider, sandboxProfilePicks],
  );
  const { launchError: sandboxProfileError, selection: selectedSandboxProfile } =
    useSandboxProfileCatalog(
      sandboxSelected ? effectiveSandboxProvider : null,
      sandboxProfile,
      rememberedSandboxProfileId,
    );
  const sandboxMultiRepo =
    info !== "loading" &&
    effectiveSandboxProvider !== null &&
    info.sandbox_provider_capabilities?.[effectiveSandboxProvider]?.multi_repo === true;
  const maxSandboxRepos = sandboxMultiRepo ? MAX_SANDBOX_REPOS : 1;
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const [sandboxRepoPopoverOpen, setSandboxRepoPopoverOpen] = useState(false);
  const sandboxRepoPopoverRef = useRef<HTMLDivElement>(null);
  const [workspace, setWorkspace] = useState<string>(
    () => restoredDraft?.workspace ?? siblingSource?.workspace ?? "",
  );
  useEffect(() => {
    if (!siblingSourceId || !siblingSource || info === "loading") return;
    if (
      (siblingDestinationPolicy === "current_host" && sandboxSelected) ||
      (siblingDestinationPolicy !== "any_host" &&
        !sandboxSelected &&
        selectedHostId !== siblingSource.hostId)
    ) {
      if (siblingDestinationPolicy === "current_host") setSandboxSelected(false);
      setSelectedHostId(siblingSource.hostId ?? null);
      setWorkspace(siblingSource.workspace ?? "");
    }
  }, [
    info,
    siblingDestinationPolicy,
    siblingSourceId,
    siblingSource,
    selectedHostId,
    sandboxSelected,
  ]);

  // Source tracking for the create's field-omission contract: true while the
  // workspace slot holds an untouched project root seed. Any user pick,
  // including an identical value, clears the ref and is sent.
  const workspaceFromConfigRef = useRef<boolean>(restoredDraft?.workspaceFromConfig ?? false);
  const [branchName, setBranchName] = useState<string>(() => restoredDraft?.branchName ?? "");
  // Branch the worktree-default effect auto-seeded (empty = none), so it can
  // retract its own seed when the default turns off. In the preserved draft so
  // it survives the composer unmounting (e.g. a trip to Settings) and remounting.
  const [autoSeededBranch, setAutoSeededBranch] = useState<string>(
    () => restoredDraft?.autoSeededBranch ?? "",
  );
  // The base branch auto-fills from the configured default (Settings › Git)
  // when the user names a worktree branch, and is left alone once the user
  // touches it — clearing the branch name re-arms the auto-fill (see the effect
  // below). `baseBranchEdited` tracks that hand-off; any edit (including
  // clearing the field) sets it so a later re-seed won't clobber the choice.
  const [baseBranch, _setBaseBranch] = useState<string>("");
  const [baseBranchEdited, setBaseBranchEdited] = useState<boolean>(false);
  const setBaseBranch = useCallback((next: string) => {
    _setBaseBranch(next);
    setBaseBranchEdited(true);
  }, []);

  // Project to file the new session under. Empty = unfiled. Stamped as the
  // `omni_project` label at create (so the row is filed from its first sidebar
  // appearance), then promoted to first-class `project_id` right after.
  // Pre-filled from the `?project=` param so the sidebar's per-project
  // "new session" pencil lands here with the project already selected.
  const [selectedProject, setSelectedProject] = useState<string>(() => projectParam);
  const [projectSettingsOpen, setProjectSettingsOpen] = useState(false);
  // The landing screen stays mounted while the `?project=` param changes (e.g.
  // clicking a different project's pencil), so the lazy initializer above won't
  // re-run — sync the selection to the param whenever it changes.
  useEffect(() => {
    setSelectedProject(projectParam);
  }, [projectParam]);
  const activeProjectRecord = useMemo(
    () =>
      selectedProject !== ""
        ? ((projectList ?? []).find((p) => p.name === selectedProject) ?? null)
        : null,
    [projectList, selectedProject],
  );
  const { data: selectedProjectConfig } = useProjectConfig(
    activeProjectRecord?.id && activeProjectRecord.id !== configProjectId
      ? activeProjectRecord.id
      : null,
  );
  const activeProjectConfig =
    activeProjectRecord?.id === configProjectId ? storedProjectConfig : selectedProjectConfig;
  const projectBlockHostId = sandboxSelected ? null : selectedHostId;
  const projectBlockedIds = useMemo(
    () => projectBlockedAgents(activeProjectConfig, projectBlockHostId),
    [activeProjectConfig, projectBlockHostId],
  );
  const visibleAgentList = useMemo(
    () =>
      projectBlockedIds.size === 0
        ? agentList
        : agentList.filter((agent) => !projectBlockedIds.has(agent.id)),
    [agentList, projectBlockedIds],
  );
  const visibleHarnessEntries = useMemo(
    () =>
      projectBlockedIds.size === 0
        ? harnessEntries
        : harnessEntries.filter((agent) => !projectBlockedIds.has(agent.id)),
    [harnessEntries, projectBlockedIds],
  );
  const visibleAgentEntries = useMemo(
    () =>
      projectBlockedIds.size === 0
        ? agentEntries
        : agentEntries.filter((agent) => !projectBlockedIds.has(agent.id)),
    [agentEntries, projectBlockedIds],
  );
  const projectBlockedCount = agentList.length - visibleAgentList.length;
  // Claude Code permission mode, selected from the composer permissions menu.
  const [permissionMode, setPermissionMode] = useState<string>(
    () => restoredDraft?.permissionMode ?? CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  );
  // Codex approval preset, selected from the composer permissions menu.
  const [approvalMode, setApprovalMode] = useState<string>(
    () => restoredDraft?.approvalMode ?? CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
  );
  // Codex's full-bypass approval option uses a conversation label instead of
  // preset CLI flags; the runner ignores the preset while bypass is enabled.
  const [bypassSandbox, setBypassSandbox] = useState<boolean>(
    () => restoredDraft?.bypassSandbox ?? false,
  );
  // Codex Plan mode armed before the first prompt; sent as the session's
  // collaboration-mode label, which the in-session Plan toggle also drives.
  const [codexPlanMode, setCodexPlanMode] = useState<boolean>(
    () => restoredDraft?.codexPlanMode ?? false,
  );
  // Execution mode for Cursor (cursor-agent --mode / --yolo). Only meaningful
  // for the cursor-native wrapper; ignored otherwise.
  const [cursorExecMode, setCursorExecMode] = useState<string>(
    () => restoredDraft?.cursorExecMode ?? CURSOR_NATIVE_DEFAULT_EXEC_MODE,
  );
  const [agySkipMode, setAgySkipMode] = useState<string>(
    () =>
      normalizeAgyPermissionTier(restoredDraft?.agySkipMode) ?? AGY_NATIVE_DEFAULT_PERMISSION_TIER,
  );
  // Devin's `--permission-mode`. Only meaningful for the devin-native wrapper.
  const [devinPermissionMode, setDevinPermissionMode] = useState<string>(
    () => restoredDraft?.devinPermissionMode ?? DEVIN_NATIVE_DEFAULT_PERMISSION_MODE,
  );
  // Per-session brain-harness override for bundle agents (polly / debby).
  // null = the agent spec's declared harness (no override sent). On agent
  // switch, seeded from the user's last stored pick for that agent.
  const [pickedHarness, setPickedHarness] = useState<string | null>(
    () =>
      restoredDraft?.pickedHarness ??
      readLastHarness(restoredDraft?.pickedAgentId ?? readLastAgentId()),
  );
  // Per-session model + reasoning effort for the claude-native model picker.
  // "" = unselected: nothing is checked and `model_override` / `reasoning_effort`
  // are omitted from the create, so Claude Code uses its own configured model.
  // An explicit pick rides along and is remembered (seeded back on a later visit
  // via the harness-seed effect below).
  const [pickedModel, _setPickedModel] = useState<string>(() => restoredDraft?.pickedModel ?? "");
  const [pickedEffort, setPickedEffort] = useState<string>(() => restoredDraft?.pickedEffort ?? "");
  const [pickedSpeed, setPickedSpeed] = useState<string>(() => restoredDraft?.pickedSpeed ?? "");
  const [speedTouched, setSpeedTouched] = useState(() => restoredDraft?.speedTouched ?? false);
  const [permissionTouched, setPermissionTouched] = useState(
    () => restoredDraft?.permissionTouched ?? false,
  );
  const [pickerEdits, setPickerEdits] = useState<{
    agentId: string | null;
    harness: string | null;
    options: HarnessOptions;
    pendingValidation: boolean;
  } | null>(null);
  // Per-session cost-control switch ("Cost Optimized" pill). Unset
  // (null) defers to the agent spec's default and is omitted from
  // the create body.
  const [costControlMode, _setCostControlMode] = useState<CostControlMode>(
    () => restoredDraft?.costControlMode ?? null,
  );
  // Model selection and smart routing are mutually exclusive: enabling
  // routing clears the explicit model pick, and picking a model turns
  // routing off.
  const setPickedModel = useCallback((model: string) => {
    _setPickedModel(model);
    if (model) _setCostControlMode(null);
  }, []);
  const setCostControlMode = useCallback((mode: CostControlMode) => {
    _setCostControlMode(mode);
    if (mode === "on") {
      sandboxCallingModelSeedRef.current = null;
      _setPickedModel("");
    }
  }, []);
  // Controls the working-directory popover so picking a directory closes it.
  const [workspacePopoverOpen, setWorkspacePopoverOpen] = useState(false);
  const [workspacePickerOpen, setWorkspacePickerOpen] = useState(false);
  const [workspacePickerInitialPath, setWorkspacePickerInitialPath] = useState<string | undefined>(
    undefined,
  );
  // Controlled so selecting an existing worktree can close the popover.
  const [worktreePopoverOpen, setWorktreePopoverOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  useEffect(() => {
    onCreatingChange?.(creating);
  }, [creating, onCreatingChange]);
  const createAttemptRef = useRef<symbol | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  // "Connect a host" instructions modal, opened from the host dropdown.
  const [connectOpen, setConnectOpen] = useState(false);
  const [offlineHostLimit, setOfflineHostLimit] = useState(0);
  // Harness "Set up" dialog target, opened from the composer notice or a picker
  // row; null when closed. One dialog serves every entry point.
  const [setupTarget, setSetupTarget] = useState<{
    agentName: string | undefined;
    nativeAgent: ReturnType<typeof nativeCodingAgentForAvailableAgent>;
    harness: string | null;
    host: Host | undefined | null;
  } | null>(null);

  const fixStatus = setupTarget?.nativeAgent
    ? harnessStatus(setupTarget.nativeAgent.harness, setupTarget.host ?? null)
    : null;
  const fixTarget =
    harnessInstallEnabled &&
    setupTarget?.host &&
    !setupTarget.host.sandbox_provider &&
    setupTarget.nativeAgent &&
    fixStatus?.needsSetup
      ? {
          host: setupTarget.host,
          harness: setupTarget.nativeAgent.harness,
          label: setupTarget.nativeAgent.displayName,
          mode: harnessFixMode(fixStatus.reason),
        }
      : null;

  // Ctrl+Shift+M opens the agent/model picker here, the keyboard equivalent of the
  // existing-chat model-picker shortcut. The picker owns model selection on the
  // landing, so the hotkey bumps a nonce the picker opens on.
  const [modelPickerOpenNonce, setModelPickerOpenNonce] = useState(0);
  useModelPickerHotkey(() => setModelPickerOpenNonce((n) => n + 1));

  // Mirror the current draft fields into a ref every render so the unmount
  // cleanup below can snapshot the latest values without re-subscribing.
  // `submittedRef` is flipped once the draft is submitted, so the
  // snapshot is dropped instead of resurrected.
  const submittedRef = useRef(false);
  const [nestedProvisional, setNestedProvisional] = useState(
    () => (draftState.nestedProvisional ??= newTempConversation()),
  );
  const nestedProvisionalRef = useRef(nestedProvisional);
  nestedProvisionalRef.current = nestedProvisional;
  const clearNestedDraft = useCallback(
    (id: string) => {
      if (draftState.nestedProvisional?.id !== id) return;
      draftState.nestedProvisional = undefined;
      writeLandingDraft(draftState, null);
      forgetKeptLinkedPrompt(siblingSourceId, null);
    },
    [draftState, siblingSourceId],
  );
  const siblingSourceRef = useRef(siblingSource);
  siblingSourceRef.current = siblingSource;
  const siblingSourceKey = siblingSource?.id;
  useEffect(() => {
    const source = siblingSourceRef.current;
    if (!source || draftState.nestedProvisional !== nestedProvisional) return;
    addNestedSessionDraft(queryClient, nestedProvisional.id, source, clearNestedDraft);
  }, [queryClient, nestedProvisional, siblingSourceKey, clearNestedDraft, draftState]);
  const submittedDraftRevisionRef = useRef<number | null>(null);
  // Whether this composer is still on screen. The create POST can outlive
  // it — the user opens another session while the session bootstraps — and
  // the post-create navigation must not follow them there.
  const onScreenRef = useRef(true);
  const draftRef = useRef<LandingDraft>(null as unknown as LandingDraft);
  draftRef.current = {
    fromLink: syncsParkedDraftRef.current || undefined,
    mcpRegistryServices: mcpRegistryDraftSelection,
    project: projectParam,
    message,
    files,
    pickedAgentId,
    selectedHostId,
    sandboxSelected,
    sandboxProvider,
    sandboxProfile,
    sandboxRepoSelections,
    workspace,
    branchName,
    autoSeededBranch,
    permissionMode,
    approvalMode,
    bypassSandbox,
    codexPlanMode,
    cursorExecMode,
    agySkipMode,
    devinPermissionMode,
    pickedHarness,
    pickedModel,
    pickedEffort,
    pickedSpeed,
    costControlMode,
    agentTouched: agentTouchedRef.current,
    modelTouched: modelTouchedRef.current,
    effortTouched: effortTouchedRef.current,
    speedTouched,
    permissionTouched,
    workspaceFromConfig: workspaceFromConfigRef.current,
    spaceId: linkSpaceRef.current,
  };
  useLayoutEffect(() => {
    if (
      composerSeed ||
      draftViewer !== null ||
      cacheUser === null ||
      draftServer !== getOmnigentServerIdentity()
    ) {
      return;
    }
    const pendingKey = landingDraftKey(siblingSourceId, draftServer, null);
    if (landingDrafts.get(pendingKey) !== draftState) return;
    const confirmedKey = landingDraftKey(siblingSourceId, draftServer, cacheUser);
    // A blank composer awaiting identity must not replace the account's draft.
    if (
      landingDrafts.get(confirmedKey)?.draft &&
      !message &&
      files.length === 0 &&
      !syncsParkedDraftRef.current
    ) {
      return;
    }
    // Keep the object (and its revision) so a pending create uses the same slot.
    if (!submittedRef.current) writeLandingDraft(draftState, draftRef.current);
    landingDrafts.set(confirmedKey, draftState);
    landingDrafts.delete(pendingKey);
  }, [
    cacheUser,
    composerSeed,
    draftServer,
    draftState,
    draftViewer,
    files,
    message,
    siblingSourceId,
  ]);
  useEffect(() => {
    // Re-set on setup so StrictMode's setup→cleanup→setup double-invoke
    // doesn't leave the screen marked gone.
    onScreenRef.current = true;
    return () => {
      onScreenRef.current = false;
      if (composerSeed) return;
      if (!submittedRef.current) {
        if (!siblingSourceId || draftState.nestedProvisional === nestedProvisionalRef.current) {
          writeLandingDraft(draftState, { ...draftRef.current, spaceId: linkSpaceRef.current });
        }
      } else if (submittedDraftRevisionRef.current === draftState.revision) {
        writeLandingDraft(draftState, null);
      }
    };
  }, [composerSeed, draftState, siblingSourceId]);

  const { recent, addRecent } = useRecentWorkspaces(selectedHostId);
  const lastCreatedWorkspace = useMemo(
    () => readLastCreatedWorkspace(selectedHostId),
    [selectedHostId],
  );
  const { addRecentHarness } = useRecentHarnesses();
  const { addRecentPickerEntry } = useRecentPickerEntries();
  const { addRecentId: addRecentSdkHarness } = useRecentIds(RECENT_SDK_KEY);
  const { addRecentId: addRecentAgent } = useRecentIds(RECENT_AGENTS_KEY);
  const hostDefaultAgents = useProjectHostAgents();

  const allHosts = hosts ?? [];
  const onlineHosts = allHosts.filter((h) => h.status === "online");
  const offlineHosts = allHosts.filter((h) => h.status === "offline");

  // Identify this machine exactly through Electron. A standalone browser cannot
  // read local host config, so a loopback server with exactly one online host
  // uses that host as a conservative local-development fallback.
  const thisMachineHostId = resolveThisMachineHostId(
    desktopHost?.hostId ?? null,
    isCurrentServerLocal(),
    onlineHosts.map((host) => host.host_id),
  );
  // When it's already in the host list (online or offline) we connect via that
  // row. With another live host there is already a valid place to run, so do
  // not add a competing local-machine action.
  const thisMachineInList =
    thisMachineHostId != null && allHosts.some((h) => h.host_id === thisMachineHostId);
  const canConnectThisMachine = Boolean(desktopHost?.cliInstalled);
  // The floating panel offers online hosts, this Mac and new sandboxes. In the desktop shell
  // only the shell's own answer names this Mac, never the loopback guess, and a missing
  // identity names no host; outside the shell only the loopback rule applies.
  const panel = panelDestinations({
    thisMacHostId: !isElectronShell()
      ? thisMachineHostId
      : desktopHostAnswered
        ? (desktopHost?.hostId ?? null)
        : undefined,
    hosts: hostsLoading ? null : allHosts,
    sandboxesOffered: info === "loading" ? null : managedSandboxesEnabled,
  });
  const panelHostId = panel.thisMac?.hostId ?? null;
  // The panel labels a host as this Mac only on the shell's word.
  const thisMachineLabelHostId = floating ? panelHostId : thisMachineHostId;
  const showConnectThisMachine =
    siblingMayUseOtherHosts &&
    canConnectThisMachine &&
    (floating
      ? // The panel trusts only the shell's identity, and offers this Mac beside other hosts.
        !panel.pending && panel.thisMac === null
      : !thisMachineInList && onlineHosts.length === 0);

  // Track this machine's host status from the desktop shell (no-op in a browser).
  useEffect(() => {
    if (!isElectronShell()) return;
    let cancelled = false;
    const refresh = () => {
      void getHostIdentity().then((s) => {
        if (cancelled) return;
        setDesktopHost(s);
        setDesktopHostAnswered(true);
      });
    };
    refresh();
    const unsubscribe = onHostStatusChanged(refresh);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  // Desktop feature gates. Read once per mount, so reopening the composer
  // picks up a change.
  useEffect(() => {
    if (!isElectronShell()) return;
    let cancelled = false;
    void getDesktopFeatures().then((features) => {
      if (!cancelled) {
        setArcaEnabled(features?.databricksInternalFeatures === true);
        setArcaPreviewRecovery(features?.arcaPreviewRecovery === true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // State machine driving the project prefill: a location seed from host
  // roots. The generic host/workspace defaults below hold off until it
  // settles so they can't win the race against the project's placement.
  const [prefill, setPrefill] = useState<ProjectPrefillState>(() =>
    initialPrefillState(projectParam),
  );
  const prefillSettled = prefill.phase === "settled";
  // Calling-defaults seed (K8): the agent / model / effort for a project visit
  // resolve from the server chain once the host is known. Touched flags are
  // per visit; the applied key is (project, host, agent-pick generation).
  const [callingSeedNotices, setCallingSeedNotices] = useState<string[]>([]);
  const [callingSeedProblems, setCallingSeedProblems] = useState<CallingDefaultsProblem[]>([]);
  const callingSeedAppliedRef = useRef<string | null>(null);
  const callingPermissionSeedRef = useRef<{ key: string; harness: string; mode: string } | null>(
    null,
  );
  const callingSpeedSeedRef = useRef<{ key: string; harness: string; speed: string } | null>(null);
  const sandboxCallingModelSeedRef = useRef<{
    key: string;
    harness: string | null;
    model: string;
  } | null>(null);
  const [callingAgentDefault, setCallingAgentDefault] = useState<{
    key: string;
    agentId: string | null;
    harness: string | null;
    model: string | null;
  } | null>(null);
  const agentPickGenerationRef = useRef(0);
  // Host whose workspace was already seeded once, so a host re-pick doesn't
  // clobber the field (used by the per-host seeding effect below).
  const seededHostRef = useRef<string | null>(null);
  // Workspace the opt-in worktree effect already acted on, so it fires at most
  // once per settled workspace (and can't loop once it sets a branch name).
  const worktreeSeededForRef = useRef<string | null>(null);

  // Signature of the stored config the machine last settled from. Lets a later
  // save be noticed even when the pencil re-opens the SAME project — the config
  // content changes while `projectParam` does not. `null` = not yet seeded.
  const seededConfigSigRef = useRef<string | null>(null);
  const prefillConfigSig = useMemo(
    () => (prefillConfig === undefined ? null : JSON.stringify(prefillConfig)),
    [prefillConfig],
  );

  // The landing screen stays mounted while `?project=` changes (clicking
  // another project's pencil), so re-create a fresh visit by hand: clear
  // every seedable slot and restart the machine. Values the user set are
  // reset too — a pencil click means "set me up for this project". Also
  // restart when the SAME project's stored defaults change (the user edited
  // its settings, then re-opened its composer): `projectParam` stays put, so
  // without this the already-settled machine would keep the stale seeds.
  useEffect(() => {
    const projectChanged = prefill.project !== projectParam;
    const configChanged =
      !projectChanged &&
      projectParam !== "" &&
      prefillConfigSig !== null &&
      seededConfigSigRef.current !== null &&
      prefillConfigSig !== seededConfigSigRef.current;
    if (!projectChanged && !configChanged) return;
    setSandboxSelected(false);
    setSandboxProfile(null);
    setSelectedHostId(null);
    setPickedAgentId(projectParam !== "" ? null : readLastAgentId());
    agentExplicitlySelectedRef.current = false;
    setWorkspace("");
    setBranchName("");
    setAutoSeededBranch("");
    // Drafted sandbox repo fields are location state too — left in place they
    // would clone the previous project's repo into this project's sandbox.
    setSandboxRepoSelections([]);
    setPendingRepoUrl("");
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
    worktreeSeededForRef.current = null;
    setPickerEdits(null);
    seededConfigSigRef.current = prefillConfigSig;
    callingSeedAppliedRef.current = null;
    sandboxCallingModelSeedRef.current = null;
    callingPermissionSeedRef.current = null;
    callingSpeedSeedRef.current = null;
    agentPickGenerationRef.current = 0;
    agentTouchedRef.current = false;
    // A settings edit re-seeds the agent and placed defaults but keeps this
    // visit's model / effort picks, matching the pre-resolve behavior.
    if (projectChanged) {
      modelTouchedRef.current = false;
      effortTouchedRef.current = false;
      setSpeedTouched(false);
      setPermissionTouched(false);
    }
    setCallingSeedNotices([]);
    setCallingSeedProblems([]);
    setCallingSeedAgentId(null);
    setPrefill(initialPrefillState(projectParam));
  }, [projectParam, prefill.project, prefillConfigSig]);

  // Record the config the machine settled from, once it's loaded and the
  // machine is done, so the reseed effect above can spot a later change to it
  // (the reseed on a project switch runs before the config has loaded, leaving
  // the signature `null` until this fills it in).
  useEffect(() => {
    if (prefill.project !== projectParam) return;
    if (prefillConfigSig === null || !prefillDone(prefill)) return;
    seededConfigSigRef.current = prefillConfigSig;
  }, [prefill, projectParam, prefillConfigSig]);

  // Auto-select an option so a session can be started without an explicit
  // pick. Prefer the user's last explicit choice (persisted across visits);
  // otherwise fall back to the FIRST AVAILABLE option in menu order — the
  // sandbox when the server supports it (it's pinned first in the picker),
  // else the first online host. Only fills an empty slot; an explicit choice
  // already in state (or restored from the in-memory draft) is never
  // overridden. Holds off while a project prefill is deciding.
  useEffect(() => {
    if (siblingSourceId && siblingSource?.hostId) return;
    if (!prefillSettled) return;
    // The panel waits to learn which host is this Mac before it picks any place.
    if (floating && panel.pending) return;
    if (configProjectId !== null && projectHostRoots?.default_host_reason !== "none") return;
    if (!onboardingHostSettled.current) {
      if (onboardingHost.pending) return;
      onboardingHostSettled.current = true;
      const onboardingTarget = (hosts ?? []).find((h) => h.host_id === onboardingHost.hostId);
      if (
        onboardingHost.hostId &&
        !sandboxSelected &&
        selectedHostId === null &&
        // The panel takes only a host it offers, like the remembered pick below.
        (!floating || (onboardingTarget && panelAllowsHost(panelHostId, onboardingTarget)))
      ) {
        writeLastHostChoice(onboardingHost.hostId);
        setSelectedHostId(onboardingHost.hostId);
        return;
      }
    }
    if (sandboxSelected) return;
    if (selectedHostId !== null) return;

    // Read the persisted pick once, as a mount-time seed — deliberately NOT a
    // dependency: it only matters until the slot is filled, and re-running on
    // its value would fight an explicit in-session selection.
    const lastChoice = readLastHostChoice();
    if (lastChoice === SANDBOX_HOST_CHOICE) {
      // Wait for the server-info probe before acting on a sandbox pick: until
      // it resolves we don't know whether the sandbox is offered, and falling
      // through to a connected host would strand the returning sandbox user
      // (this effect wouldn't re-run to correct it once a host is set).
      if (info === "loading") return;
      if (managedSandboxesEnabled) {
        setSandboxSelected(true);
        setSandboxProvider(defaultSandboxProvider());
        return;
      }
      // Sandbox no longer offered (e.g. the server dropped it) — fall through.
    } else if (lastChoice) {
      // Restore offline hosts too; availability gates creation, not selection.
      // Wait for the list so a remembered host cannot lose to a default.
      if (hostsLoading) return;
      const stored = (hosts ?? []).find((h) => h.host_id === lastChoice);
      if (stored && (!floating || panelAllowsHost(panelHostId, stored))) {
        setSelectedHostId(stored.host_id);
        return;
      }
      // A transient host-list gap must not replace the saved VM with the local
      // or sandbox default. Leave the slot empty until it returns or the user picks again.
      // The panel hides that host, so it takes its default.
      if (!floating) return;
    }

    if (managedSandboxesEnabled) {
      setSandboxSelected(true);
      setSandboxProvider(defaultSandboxProvider());
      return;
    }
    const online = (hosts ?? []).filter((h) => h.status === "online");
    // Prefer this Mac so the panel's default matches the shell's identity.
    const firstOnline =
      (floating ? online.find((h) => h.host_id === panelHostId) : undefined) ?? online[0];
    if (firstOnline) setSelectedHostId(firstOnline.host_id);
  }, [
    hosts,
    hostsLoading,
    selectedHostId,
    sandboxSelected,
    managedSandboxesEnabled,
    info,
    prefillSettled,
    configProjectId,
    projectHostRoots,
    defaultSandboxProvider,
    onboardingHost.pending,
    onboardingHost.hostId,
    siblingSourceId,
    siblingSource?.hostId,
    floating,
    panel.pending,
    panelHostId,
  ]);

  // Fall back to the host's home directory when it has no recorded recents, so
  // the working-directory field is pre-filled and the user can send in one
  // click. Derived from the same home listing the picker uses (entries carry
  // absolute paths); only fetched when there's no recent to fall back to.
  // A project root must not be replaced by the host's unrelated home directory.
  const needsHomeFallback =
    configProjectId === null &&
    selectedHostId !== null &&
    lastCreatedWorkspace === null &&
    recent.length === 0;
  const {
    data: homeListing,
    isLoading: homeListingLoading,
    isPlaceholderData: homeListingIsPlaceholder,
  } = useHostFilesystem(selectedHostId, needsHomeFallback ? "" : null);
  // The hook serves the PREVIOUS query's data as a placeholder while a new
  // fetch is in flight (an anti-flicker nicety for the picker), so right
  // after a host switch the listing briefly belongs to the old host.
  // Deriving home from it would seed the old host's path and lock the
  // once-per-host guard below — treat placeholder data as not-yet-loaded.
  const derivedHome = useMemo(
    () => (homeListingIsPlaceholder ? null : deriveHomeDir(homeListing?.entries ?? [])),
    [homeListing, homeListingIsPlaceholder],
  );

  // Fill the branch field with a unique auto-generated name so the user can
  // spin up a throwaway worktree without inventing one. Uses the secure-context-
  // safe UUID helper (a plain-http self-hosted origin has no `crypto.randomUUID`);
  // the short prefix keeps the dir/branch readable (worktree-1a2b3c4d).
  const generateBranchName = useCallback(() => {
    const suffix = randomUUID().replace(/-/g, "").slice(0, 8);
    const name = `worktree-${suffix}`;
    setBranchName(name);
    return name;
  }, []);
  // The project's stored default base branch (Project settings), trimmed. Wins
  // over the code repository's default branch (Code settings), then over the
  // user-global default (Settings › Git); unset values fall through the chain.
  const projectBaseBranch = storedProjectConfig?.base_branch?.trim() || null;
  const projectCodeRepository =
    projectCollaboration?.repositories.find((repository) => repository.role === "code") ?? null;
  const projectCodeDefaultBranch = projectCodeRepository?.default_branch?.trim() || null;

  // The path the once-per-host auto-seed WOULD land on: the most-recent path,
  // else the derived home. Exposed as a memo so we can probe its repo for
  // worktrees before committing to it (see the fork-fresh redirect below).
  const autoSeedCandidate = useMemo(
    () => lastCreatedWorkspace ?? recent[0] ?? derivedHome ?? null,
    [lastCreatedWorkspace, recent, derivedHome],
  );
  // "Fork fresh from default": when the project defines a default base branch,
  // a fresh new-chat must NOT silently continue in the last-used worktree — it
  // should fork a new branch off that default. The auto-seed can land on a
  // linked worktree (a recent path that happens to be one), which prefills its
  // branch and suppresses the base-branch fill. So when a default is set, probe
  // the seed candidate's repo and redirect the seed to the MAIN work tree. Only
  // armed until the host is seeded (the once-per-host guard), and skipped for
  // sandboxes (no host worktrees).
  const forkFreshArmed =
    configProjectId === null &&
    !siblingSourceId &&
    prefillSettled &&
    selectedHostId !== null &&
    !sandboxSelected &&
    projectBaseBranch !== null &&
    seededHostRef.current !== selectedHostId &&
    autoSeedCandidate !== null;
  const {
    data: seedWorktrees,
    isPlaceholderData: seedWorktreesArePlaceholder,
    isError: seedWorktreesErrored,
  } = useHostWorktrees(
    forkFreshArmed ? selectedHostId : null,
    forkFreshArmed ? autoSeedCandidate : null,
  );
  // Resolve the fork-fresh redirect to a STABLE value so the seed effect can
  // depend on the decision, not the worktree array (whose identity churns every
  // render). `undefined` = probe still loading (wait); `null` = not armed or no
  // redirect (seed the candidate as-is); a string = the MAIN repo path to
  // redirect the seed to (the candidate is a linked worktree we should fork off
  // the project default instead of reusing).
  const forkFreshMainPath = useMemo<string | null | undefined>(() => {
    if (!forkFreshArmed) return null;
    // A failed probe leaves no data. Keep the candidate as-is instead of
    // waiting forever and leaving the workspace blank.
    if (seedWorktreesErrored) return null;
    if (seedWorktreesArePlaceholder || seedWorktrees === undefined) return undefined;
    const norm = normalizeWorkspacePath(autoSeedCandidate);
    const candIsLinkedWorktree = seedWorktrees.some(
      (w) => !w.is_main && normalizeWorkspacePath(w.path) === norm,
    );
    const mainPath = seedWorktrees.find((w) => w.is_main)?.path ?? null;
    return candIsLinkedWorktree && mainPath !== null ? mainPath : null;
  }, [
    forkFreshArmed,
    seedWorktrees,
    seedWorktreesArePlaceholder,
    seedWorktreesErrored,
    autoSeedCandidate,
  ]);

  useEffect(() => {
    if (!prefillSettled || configProjectId === null || !projectHostRoots) return;
    if (sandboxSelected || selectedHostId === null) return;
    const root = projectHostRoots.roots.find((item) => item.host_id === selectedHostId);
    if (!root) return;
    if (seededHostRef.current === selectedHostId) {
      if (workspaceFromConfigRef.current && workspace !== (root?.workspace ?? "")) {
        setWorkspace(root?.workspace ?? "");
      }
      return;
    }
    seededHostRef.current = selectedHostId;
    if (workspace === "" || workspaceFromConfigRef.current) {
      workspaceFromConfigRef.current = true;
      setWorkspace(root?.workspace ?? "");
    }
  }, [
    prefillSettled,
    configProjectId,
    projectHostRoots,
    sandboxSelected,
    selectedHostId,
    workspace,
  ]);

  // Seed the working directory once per host, into an empty field only, so an
  // explicit pick isn't clobbered. Prefer the most-recent path; else the
  // derived home (which can arrive a render later, hence the dep). Holds
  // off while a project prefill is deciding on a workspace of its own.
  useEffect(() => {
    if (!prefillSettled) return;
    if (configProjectId !== null) return;
    if (selectedHostId === null) return;
    if (seededHostRef.current === selectedHostId) return;
    if (autoSeedCandidate === null) return;
    // Fork-fresh redirect pending: wait for the probe rather than seeding the
    // wrong path (and locking the once-per-host guard).
    if (forkFreshMainPath === undefined) return;

    const didForkFresh = forkFreshMainPath !== null;
    const candidate = didForkFresh ? forkFreshMainPath : autoSeedCandidate;
    seededHostRef.current = selectedHostId;
    // Seed into an empty field only, so a config-supplied (or explicitly
    // picked) workspace isn't clobbered.
    const seededWorkspace = workspace === "";
    if (seededWorkspace) {
      workspaceFromConfigRef.current = false;
      setWorkspace((current) => current || candidate);
    }
    // Fork fresh only when we actually seeded the redirect AND no branch is set
    // — a project that supplies its own workspace keeps a plain launch, and a
    // branch typed/picked while the probe was loading isn't overwritten (the
    // same guards the opt-in-worktree effect below enforces).
    if (didForkFresh && seededWorkspace && branchName === "") {
      // Preempt the opt-in-worktree effect so it can't also seed a branch, then
      // name one here to fork fresh off the project default. Store the ref in
      // the raw representation that effect compares against (workspaceValue).
      worktreeSeededForRef.current = candidate;
      // Not tracked as a retractable auto-seed: this fork-fresh branch is driven
      // by the project's base_branch (to fork off it), independent of the
      // worktree default, so it must survive the default being toggled off.
      generateBranchName();
    }
  }, [
    selectedHostId,
    autoSeedCandidate,
    prefillSettled,
    configProjectId,
    projectHostRoots,
    forkFreshMainPath,
    workspace,
    branchName,
    generateBranchName,
  ]);

  // A pick only wins while it exists in the list — a persisted id whose
  // agent has since been unregistered (or hidden) falls back to the default.
  // The pending custom agent sentinel also wins when set.
  // A configured agent absent from templates and the first 30 Mine sessions
  // stays unavailable until the user explicitly chooses another agent.
  const configuredAgentUnavailable =
    projectParam !== "" &&
    callingSeedAgentId != null &&
    agents !== undefined &&
    !agentsArePlaceholder &&
    !agentList.some((a) => a.id === callingSeedAgentId);
  // While the list is catalog-only placeholder data, a persisted pick that
  // isn't in it yet may be a scan-discovered agent still loading — hold the
  // selection empty instead of silently defaulting to the first catalog row.
  const pickUnresolvedOnPlaceholder =
    agentsArePlaceholder &&
    pickedAgentId !== null &&
    pickedAgentId !== PENDING_AGENT_ID &&
    !agentList.some((a) => a.id === pickedAgentId);
  const selectedHost = allHosts.find((host) => host.host_id === selectedHostId);
  // Readiness is meaningful only for a connected host; managed sandboxes
  // provision their own tooling and should not drive fallback warnings.
  const harnessWarningHost = !sandboxSelected ? selectedHost : undefined;
  const rememberedNativeAgent = visibleHarnessEntries.find((agent) => agent.id === pickedAgentId);
  const rememberedHarnessResolution = useMemo(
    () =>
      resolveHarnessPreference(
        visibleHarnessEntries.map((agent) => ({
          harness: nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness ?? "",
          readiness: harnessReadinessOnHost(agent.harness, harnessWarningHost),
          value: agent,
        })),
        rememberedNativeAgent?.harness,
      ),
    [visibleHarnessEntries, harnessWarningHost, rememberedNativeAgent?.harness],
  );
  const automaticHarnessFallback =
    projectParam === "" &&
    !sandboxSelected &&
    !agentExplicitlySelectedRef.current &&
    rememberedNativeAgent != null &&
    rememberedHarnessResolution.source === "fallback"
      ? rememberedHarnessResolution
      : null;
  const pendingAgentAllowedOnTarget = !sandboxSelected || bundleWorkspacesSupported;
  const projectDefaultAgentId =
    (projectBlockHostId
      ? activeProjectConfig?.calling_defaults?.[projectBlockHostId]?.agent_id
      : undefined) ??
    activeProjectConfig?.agent_id ??
    null;
  const projectDefaultFallbackId =
    projectDefaultAgentId && visibleAgentList.some((a) => a.id === projectDefaultAgentId)
      ? projectDefaultAgentId
      : null;
  const defaultEffectiveAgentId =
    pickedAgentId === PENDING_AGENT_ID && pendingAgent !== null && pendingAgentAllowedOnTarget
      ? PENDING_AGENT_ID
      : visibleAgentList.some((a) => a.id === pickedAgentId)
        ? pickedAgentId
        : pickedAgentId !== null && projectBlockedIds.has(pickedAgentId)
          ? (projectDefaultFallbackId ??
            visibleAgentList.find((agent) => agent.name === curation.defaultAgentName)?.id ??
            visibleAgentList[0]?.id ??
            null)
          : configuredAgentUnavailable ||
              pickUnresolvedOnPlaceholder ||
              // A library agent that left the catalog (deleted, or not visible on
              // this target) resolves to nothing rather than silently falling
              // through to whatever happens to sit first in the list.
              pickedAgentId?.startsWith("ca_")
            ? null
            : (agentsLoading || prefillConfig === undefined) &&
                visibleAgentList.some((agent) => agent.id === cachedPickerOptions?.agent.id)
              ? cachedPickerOptions!.agent.id
              : // No remembered pick: use the project default, configured default, else the first agent.
                (projectDefaultFallbackId ??
                visibleAgentList.find((agent) => agent.name === curation.defaultAgentName)?.id ??
                visibleAgentList[0]?.id ??
                null);
  const effectiveAgentId = automaticHarnessFallback?.candidate?.value.id ?? defaultEffectiveAgentId;
  // The remembered agent is not one this deployment offers, so the configured
  // default runs in its place. Drives the harness re-seed below: an override
  // belongs to the agent it was stored under, not to whatever runs instead.
  const curationRejectedTheRememberedPick =
    curation.restrictToAgentNames.size > 0 &&
    agents !== undefined &&
    !agentsArePlaceholder &&
    pickedAgentId !== null &&
    pickedAgentId !== PENDING_AGENT_ID &&
    !agentList.some((agent) => agent.id === pickedAgentId);
  const blocklistRejectedTheRememberedPick =
    pickedAgentId !== null &&
    pickedAgentId !== PENDING_AGENT_ID &&
    projectBlockedIds.has(pickedAgentId);
  const selectedAgent = useMemo(
    () =>
      effectiveAgentId === PENDING_AGENT_ID && pendingAgent
        ? ({
            id: PENDING_AGENT_ID,
            name: pendingAgent.name,
            display_name: pendingAgent.name,
            description: pendingAgent.description ?? null,
            harness: pendingAgent.harness ?? null,
            skills: [],
          } satisfies AvailableAgent)
        : agentList.find((a) => a.id === effectiveAgentId),
    [agentList, effectiveAgentId, pendingAgent],
  );
  // The selected native harness persists and restores harness-specific model,
  // effort, and permission knobs.
  const selectedNativeHarness = nativeCodingAgentForAvailableAgent(selectedAgent)?.harness ?? null;
  const selectedAgentHasAdvancedSettings = agentHasAdvancedSettings(
    selectedAgent,
    brainHarnessLabelsAll,
  );
  const activeSdk = selectedAgentHasAdvancedSettings
    ? (pickedHarness ?? selectedAgent?.harness ?? null)
    : null;
  const sdkHarness =
    !sandboxSelected &&
    effectiveAgentId !== PENDING_AGENT_ID &&
    (activeSdk === "claude-sdk" || activeSdk === "codex" || activeSdk === "pi")
      ? activeSdk
      : null;
  const effectiveHarness = activeSdk ?? selectedAgent?.harness ?? null;
  const selectionHarness =
    selectedNativeHarness ??
    sdkHarness ??
    (effectiveHarness &&
    (isAcpHarness(effectiveHarness, harnessCapabilities) ||
      sessionModeHandler(effectiveHarness, "permission", harnessCapabilities) ||
      sessionModeHandler(effectiveHarness, "speed", harnessCapabilities) ||
      callingDefaultHasModels(effectiveHarness, harnessCapabilities))
      ? effectiveHarness
      : null);
  // Probe only the selected, available harness. Older hosts without readiness
  // metadata remain eligible, matching the picker's setup warnings. A CLI that
  // missed its version check still launches, so its catalog stays loadable.
  const hostModelsBlocked = (harness: string) => {
    const unavailableReason = harnessUnavailableReasonOnHost(harness, selectedHost);
    return unavailableReason !== null && unavailableReason !== "cli-unresponsive";
  };
  const canLoadHostModels = (harness: string) =>
    selectionHarness === harness &&
    hostSelected &&
    selectedHost?.status === "online" &&
    !hostModelsBlocked(harness);
  const genericModelHarness =
    !sandboxSelected &&
    effectiveAgentId !== PENDING_AGENT_ID &&
    selectionHarness &&
    selectionHarness !== AUTO_HARNESS_ID &&
    selectionHarness !== AUTO_NATIVE_HARNESS_ID &&
    sdkHarness === null &&
    !["claude-native", "codex-native", "pi-native", "antigravity-native", "devin-native"].includes(
      selectionHarness,
    )
      ? selectionHarness
      : null;
  const genericModels = useHostModelOptions(
    selectedHostId,
    genericModelHarness ?? "",
    genericModelHarness !== null && canLoadHostModels(genericModelHarness),
    { poll: genericModelHarness !== null },
  );
  const genericModelOptions = useMemo(() => genericModels.data ?? [], [genericModels.data]);
  const {
    data: hostClaudeModelOptions,
    isLoading: hostClaudeModelsLoading,
    error: hostClaudeModelsError,
  } = useHostModelOptions(selectedHostId, "claude-native", canLoadHostModels("claude-native"), {
    poll: selectedNativeHarness === "claude-native",
  });
  const codexCatalog = useHostModelOptions(
    selectedHostId,
    "codex-native",
    canLoadHostModels("codex-native"),
    {
      poll: selectedNativeHarness === "codex-native",
      previewOnMiss: true,
    },
  );
  const {
    data: hostCodexModelOptions,
    isLoading: hostCodexModelsLoading,
    error: hostCodexModelsError,
  } = codexCatalog;
  const {
    data: hostSdkModelOptions,
    isLoading: hostSdkModelsLoading,
    error: hostSdkModelsError,
  } = useHostModelOptions(
    selectedHostId,
    sdkHarness ?? "",
    sdkHarness !== null && canLoadHostModels(sdkHarness),
    { poll: sdkHarness !== null },
  );
  const sdkModelOptions = useMemo(() => hostSdkModelOptions ?? [], [hostSdkModelOptions]);
  const { data: hostPiModelOptions, isLoading: hostPiModelsLoading } = useHostModelOptions(
    selectedHostId,
    "pi-native",
    canLoadHostModels("pi-native"),
    { poll: selectedNativeHarness === "pi-native" },
  );
  // Keep this host's cached choices while requests wait for readiness.
  // A fetched catalog, including an empty one, takes precedence.
  const cachedHostModels =
    cachedPickerOptions &&
    !sandboxSelected &&
    !cachedPickerOptions.sandboxSelected &&
    (selectedHostId === cachedPickerOptions.hostId ||
      (selectedHostId === null &&
        (hostsLoading || hosts?.some((host) => host.host_id === cachedPickerOptions.hostId))))
      ? cachedPickerOptions.models
      : undefined;
  const hostReadinessPending = hostSelected && (hostsLoading || selectedHost?.status === "offline");
  const availableHostModels = (
    harness: string,
    models: NativeModelOption[] | undefined,
    loading: boolean,
    cached?: NativeModelOption[],
  ) =>
    models ??
    (selectedNativeHarness !== harness ||
    loading ||
    hostReadinessPending ||
    hostModelsBlocked(harness) ||
    selectedHostId === null
      ? cached
      : undefined);
  const availableClaudeModels = availableHostModels(
    "claude-native",
    hostClaudeModelOptions,
    hostClaudeModelsLoading,
    cachedHostModels?.claude,
  );
  const availableCodexModels = availableHostModels(
    "codex-native",
    hostCodexModelOptions,
    hostCodexModelsLoading,
    cachedHostModels?.codex,
  );
  const availablePiModels = availableHostModels(
    "pi-native",
    hostPiModelOptions,
    hostPiModelsLoading,
    cachedHostModels?.pi,
  );
  const {
    data: hostDevinModelOptions,
    isLoading: hostDevinModelsLoading,
    error: hostDevinModelsError,
  } = useHostModelOptions(selectedHostId, "devin-native", canLoadHostModels("devin-native"), {
    poll: selectedNativeHarness === "devin-native",
  });
  const {
    data: hostAgyModelOptions,
    isLoading: hostAgyModelsLoading,
    error: hostAgyModelsError,
  } = useHostModelOptions(
    selectedHostId,
    "antigravity-native",
    canLoadHostModels("antigravity-native"),
    {
      poll: selectedNativeHarness === "antigravity-native",
    },
  );
  const previewHarness = selectedNativeHarness ?? pickedHarness ?? selectedAgent?.harness ?? null;
  const previewSandboxProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  const {
    preview: sandboxModels,
    previewsOffered: sandboxPreviewsOffered,
    previewEnabled: sandboxPreviewEnabled,
    defaultModelsEnabled: sandboxDefaultModelsEnabled,
    sessionCatalog: sandboxSessionCatalog,
    inferenceConfigured: sandboxInferenceConfigured,
    pending: sandboxCatalogPending,
    unsupported: sandboxSelectedUnsupported,
    boundCatalogError: sandboxBoundCatalogError,
    defaultCatalogError: sandboxDefaultCatalogError,
    catalog: sandboxCatalog,
  } = useNewSandboxModelCatalog(
    previewSandboxProvider,
    previewHarness,
    effectiveAgentId,
    cacheUser,
    sandboxSelected,
  );
  // Only harness rows gray out; agents can switch brains, so the submit check blocks them.
  const sandboxPreviewEntries = useMemo(
    () =>
      harnessEntries.flatMap((agent) => {
        const harness = nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness;
        return harness ? [{ agentId: agent.id, harness }] : [];
      }),
    [harnessEntries],
  );
  const { unsupported: sandboxUnsupportedAgents, prefetch: prefetchSandboxPreviews } =
    useSandboxUnsupportedAgents(
      previewSandboxProvider,
      sandboxPreviewEntries,
      cacheUser,
      sandboxPreviewsOffered,
    );
  const sandboxBlockedReasons = useMemo(
    () =>
      new Map(
        harnessEntries.flatMap((agent) => {
          if (!sandboxUnsupportedAgents.has(agent.id)) return [];
          const reason = sandboxUnsupportedAgents.get(agent.id);
          return [[agent.id, reason ?? noReachableModelsMessage(agent.display_name)] as const];
        }),
      ),
    [sandboxUnsupportedAgents, harnessEntries],
  );
  const sandboxHasModelCatalog = sandboxInferenceConfigured || sandboxDefaultModelsEnabled;
  const sandboxBlockedName =
    selectedNativeHarness === null && pickedHarness !== null
      ? (brainHarnessLabelsAll[pickedHarness] ?? pickedHarness)
      : selectedAgent?.display_name;
  const sandboxCatalogError = sandboxSelectedUnsupported
    ? (sandboxModels.data?.error ?? noReachableModelsMessage(sandboxBlockedName))
    : sandboxBoundCatalogError;
  // Saved session rows keep the harness's in-session effort ladder.
  const sandboxEffortLevels = useCallback(
    (models: readonly NativeModelOption[], model: string | null | undefined): readonly string[] =>
      sandboxSessionCatalog !== undefined
        ? (
            nativeEffortOptions(previewHarness, models, model, {
              allowPersistent: previewHarness === "codex-native",
            }) ?? []
          ).map((option) => option.value)
        : codexEffortLevelsForModel(models, model),
    [sandboxSessionCatalog, previewHarness],
  );
  // With no sandbox catalog for the harness, a bare launch runs the harness's own default.
  const sandboxUsesHarnessDefault =
    sandboxSelected &&
    info !== "loading" &&
    !sandboxCatalogError &&
    (!sandboxPreviewEnabled || sandboxModels.data?.status === "unconfigured");
  const claudeModelOptions = useMemo(
    () =>
      sandboxSelected
        ? newSandboxModelOptions(
            "claude-native",
            sandboxCatalog,
            sandboxCatalogPending || Boolean(sandboxCatalogError),
          )
        : (availableClaudeModels ?? []).map((option) => ({
            id: option.id,
            model: option.model,
            displayName: nativeModelLabel(option),
            // Keep the catalog's default marker: the Default row names the
            // model a bare launch truly runs, for claude exactly as codex.
            isDefault: option.isDefault,
            source: option.source,
          })),
    [
      availableClaudeModels,
      sandboxSelected,
      sandboxCatalog,
      sandboxCatalogPending,
      sandboxCatalogError,
    ],
  );
  const codexModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (availableCodexModels ?? [])),
    [availableCodexModels, sandboxSelected, sandboxCatalog],
  );
  // Devin model *families* (claude-opus-5, swe-2, …). Effort is a separate
  // axis Omnigent carries as reasoning_effort and the runner recombines onto
  // the id at launch (resolve_devin_launch_model), so the list stays short
  // instead of enumerating every effort variant.
  const devinModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (hostDevinModelOptions ?? [])),
    [hostDevinModelOptions, sandboxSelected, sandboxCatalog],
  );
  const agyModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (hostAgyModelOptions ?? [])),
    [hostAgyModelOptions, sandboxSelected, sandboxCatalog],
  );
  const piModelOptions = useMemo(
    () =>
      sandboxSelected
        ? (sandboxCatalog ?? [])
        : (availablePiModels ?? []).map((option) => ({
            id: option.id,
            model: option.model,
            displayName: nativeModelLabel(option),
            isDefault: option.isDefault,
            source: option.source,
          })),
    [availablePiModels, sandboxSelected, sandboxCatalog],
  );
  const acpHarness = isAcpHarness(selectionHarness, harnessCapabilities) ? selectionHarness : null;
  const { data: callingCatalogs } = useQuery({
    queryKey: callingDefaultCatalogQueryKey(),
    queryFn: listCallingDefaultCatalogs,
    enabled: acpHarness !== null && selectedHostId !== null,
  });
  const acpPermissionOptions = useMemo(
    () =>
      callingCatalogs?.find((row) => row.host_id === selectedHostId && row.harness === acpHarness)
        ?.permission_options ?? [],
    [callingCatalogs, selectedHostId, acpHarness],
  );
  const supportsPermissionMode = nativeAgentHasCapability(selectedAgent, "permissionMode");
  const supportsAgyMode =
    selectionHarness !== null && callingDefaultHasModels(selectionHarness, harnessCapabilities);
  const supportsDevinMode = nativeAgentHasCapability(selectedAgent, "devinMode");
  const supportsApprovalMode = nativeAgentHasCapability(selectedAgent, "approvalMode");
  const supportsCursorMode = nativeAgentHasCapability(selectedAgent, "cursorMode");
  const supportsDevinPermission = nativeAgentHasCapability(selectedAgent, "devinPermission");
  const supportsAgyPermissionTier =
    selectionHarness !== null &&
    sessionModeHandler(selectionHarness, "permission", harnessCapabilities) === "agy-tier";
  const agentControlsQuery = useAgentControls();
  const agentControls = agentControlsQuery.data ?? null;
  const declaredPermissionOptions = useMemo(
    () =>
      acpHarness
        ? [
            { value: "", label: "Default" },
            ...acpPermissionOptions.map((option) => ({
              ...option,
              description: acpPermissionOptionDescription(option),
            })),
            ...ACP_HOST_TIER_OPTIONS,
          ]
        : selectionHarness
          ? effectivePermissionOptions(
              selectionHarness,
              agentControls,
              sessionDefaultModeOptions(
                selectionHarness,
                "permission",
                [],
                null,
                "create",
                harnessCapabilities,
              ),
              "create",
            )
          : [],
    [selectionHarness, harnessCapabilities, acpHarness, acpPermissionOptions, agentControls],
  );
  const hasDeclaredPermissionMode =
    selectionHarness !== null &&
    (acpHarness !== null
      ? acpHarness === "ag-acp" ||
        acpHarness === "acp" ||
        acpHarness.startsWith("acp:") ||
        acpPermissionOptions.length > 0 ||
        harnessCapabilities[acpHarness]?.integration_mode === "acp-subprocess"
      : harnessCapabilities[selectionHarness]?.session_modes?.permission != null);
  const hasGenericPermissionMode =
    hasDeclaredPermissionMode &&
    !supportsPermissionMode &&
    !supportsApprovalMode &&
    !supportsCursorMode &&
    !supportsAgyPermissionTier &&
    !supportsDevinPermission &&
    sdkHarness === null;
  const supportsModelPicker = nativeAgentHasCapability(selectedAgent, "modelPicker");
  const hideUnconfiguredHarnesses = useMemo(() => readHideUnconfiguredHarnesses(), []);
  // Smart Routing as a Model choice is offered on the two native harnesses
  // whose running CLI accepts a per-turn model switch (the server injects
  // ``/model`` when cost_control_mode_override is "on"). Everything else routes
  // via the fully-auto harness instead, which picks harness + model up front.
  // Each family gates on its OWN source: the external router's apply layer
  // rewrites the model through the workspace Unity Gateway, so a host whose Claude
  // Code runs off something else falls back to the built-in judge for that
  // family instead of losing the row — and loses it only when neither router
  // can answer.
  const smartRoutingEligible =
    !sandboxHasModelCatalog &&
    smartRoutingEnabled &&
    selectedNativeHarness !== null &&
    SMART_ROUTING_ARMS.some((harness) => harness === selectedNativeHarness) &&
    smartRoutingSourceFor({
      externalConfigured: externalRoutingConfigured,
      ossConfigured: ossRoutingConfigured,
      gatewayBacked: hostBacksHarnessWithGateway(harnessWarningHost, selectedNativeHarness),
    }) !== null;
  // Top-level Smart Routing (the "Harnesses" row, no bundle agent): the router
  // picks native Claude Code or Codex per task. It rides a placeholder wrapper
  // agent for the create call, so the pick lives in pickedHarness alone.
  const smartRoutingHarnessSelected = pickedHarness === AUTO_NATIVE_HARNESS_ID;
  const agentBadgePreferences = useAgentBadgePreferences();
  const triggerIconShowsSdkMark =
    !smartRoutingHarnessSelected &&
    Boolean(selectedAgent && sdkProductVendor(selectedAgent)) &&
    !agentBadgeFor(agentBadgePreferences, effectiveAgentId ?? selectedAgent?.id);
  const brainRoutable = SMART_ROUTING_ARMS.every(
    (harness) =>
      smartRoutingSourceFor({
        externalConfigured: externalRoutingConfigured,
        ossConfigured: ossRoutingConfigured,
        gatewayBacked: hostBacksHarnessWithGateway(harnessWarningHost, harness),
      }) !== null,
  );
  const brainHarnessLabels = useMemo(() => {
    if (brainRoutable) return brainHarnessLabelsAll;
    const { [AUTO_HARNESS_ID]: _dropped, ...rest } = brainHarnessLabelsAll;
    return rest;
  }, [brainHarnessLabelsAll, brainRoutable]);
  const isEntryConfigurable = (agent: AvailableAgent) =>
    // A library agent launches the configuration saved in its bundle, so it
    // exposes no run-config knobs and gets no gear.
    !agent.id.startsWith("ca_") &&
    ((sandboxHasModelCatalog && agent.id === effectiveAgentId) ||
      agentHasModelSettings(agent, harnessCapabilities) ||
      agentHasAdvancedSettings(agent, brainHarnessLabelsAll));
  // Only an eligible harness can display active per-turn Smart Routing.
  const routingOn = smartRoutingEligible && costControlMode === "on";
  // Both fully-auto flavors own harness and model, but only top-level Smart
  // Routing changes the composer identity; a bundle keeps its agent identity.
  const autoRoutingSelected =
    smartRoutingHarnessSelected ||
    (pickedHarness === AUTO_HARNESS_ID &&
      selectedAgent?.harness != null &&
      selectedAgent.harness in brainHarnessLabelsAll);
  const baseConfigSummary = useMemo((): { label: string; value: string }[] => {
    const findOption = (options: readonly NativeModelOption[], targetId: string) =>
      options.find((option) => option.id === targetId) ??
      options.find(
        (option) =>
          option.id ===
          effectiveCatalogModelFor(options, agentControls, selectionHarness, targetId),
      );
    const sourceRows = (options: readonly NativeModelOption[]) => {
      if (routingOn) return [];
      if (sandboxHasModelCatalog && sandboxModels.data?.provider_label) {
        return [{ label: "Connection", value: sandboxModels.data.provider_label }];
      }
      const source =
        findOption(options, pickedModel)?.source ?? options.find((option) => option.source)?.source;
      return modelConfigurationSourceRows(source);
    };
    if (sandboxHasModelCatalog && selectedNativeHarness === null) {
      const model = findOption(sandboxCatalog ?? [], pickedModel);
      return [
        {
          label: "Model",
          value: model
            ? nativeModelLabel(model)
            : pickedModel || defaultModelLabel(sandboxCatalog ?? []),
        },
        ...(pickedEffort ? [{ label: "Effort", value: normalizeEffortLabel(pickedEffort) }] : []),
        ...(sandboxModels.data?.provider_label
          ? [{ label: "Connection", value: sandboxModels.data.provider_label }]
          : []),
      ];
    }
    if (smartRoutingHarnessSelected) {
      // Routing inherits the picked harness's defaults, not a previous selection's mode.
      return [{ label: "Permission mode", value: AUTO_PERMISSION_MODE.label }];
    }
    if (supportsModelPicker && !supportsPermissionMode) {
      const modelValue =
        findOption(piModelOptions, pickedModel)?.displayName ??
        (pickedModel || defaultModelLabel(piModelOptions));
      const thinkingLevelValue = normalizeEffortLabel(pickedEffort);
      return [
        { label: "Model", value: modelValue },
        ...(selectedNativeHarness === "pi-native" && thinkingLevelValue
          ? [{ label: "Thinking level", value: thinkingLevelValue }]
          : []),
        ...sourceRows(piModelOptions),
      ];
    }
    if (supportsPermissionMode) {
      const modelValue = visibleModelLabel(
        routingOn
          ? SMART_ROUTING_LABEL
          : (findOption(claudeModelOptions, pickedModel)?.displayName ??
              (pickedModel || defaultModelLabel(claudeModelOptions))),
      );
      // Routing owns effort per turn, so the summary shows an em-dash.
      const effortValue = routingOn
        ? EFFORT_UNAVAILABLE_PLACEHOLDER
        : normalizeEffortLabel(pickedEffort);
      const permissionValue =
        CLAUDE_NATIVE_PERMISSION_MODES.find((m) => m.value === permissionMode)?.label ??
        permissionMode;
      return [
        { label: "Model", value: modelValue },
        ...(effortValue ? [{ label: "Effort", value: effortValue }] : []),
        { label: "Permission mode", value: permissionValue },
        ...sourceRows(claudeModelOptions),
      ];
    }
    // Codex folds routing into its Model row, so report it the same way Claude
    // does above rather than as a separate toggle row.
    const routingRow: { label: string; value: string }[] = routingOn
      ? [{ label: "Model", value: SMART_ROUTING_LABEL }]
      : [];
    if (supportsApprovalMode) {
      const isCodex = nativeCodingAgentForAvailableAgent(selectedAgent)?.harness === "codex-native";
      // Bypass takes precedence over the underlying approval preset in the hand menu.
      const approvalValue =
        isCodex && bypassSandbox
          ? CODEX_NATIVE_BYPASS_APPROVAL_OPTION.label
          : ((isCodex ? codexCreateApprovalOptions() : CODEX_NATIVE_APPROVAL_MODES).find(
              (m) => m.value === approvalMode,
            )?.label ?? approvalMode);
      const pickedCodexRow = findOption(codexModelOptions, pickedModel);
      const modelRows =
        routingOn || !isCodex
          ? routingRow
          : [
              {
                label: "Model",
                value: visibleModelLabel(
                  pickedCodexRow
                    ? nativeModelLabel(pickedCodexRow)
                    : pickedModel || defaultModelLabel(codexModelOptions),
                ),
              },
            ];
      const effortRows =
        !isCodex || (!routingOn && !pickedEffort)
          ? []
          : [
              {
                label: "Effort",
                value: routingOn
                  ? EFFORT_UNAVAILABLE_PLACEHOLDER
                  : normalizeEffortLabel(pickedEffort),
              },
            ];
      return [
        ...modelRows,
        ...effortRows,
        { label: "Permission mode", value: approvalValue },
        ...(isCodex ? sourceRows(codexModelOptions) : []),
      ];
    }
    if (supportsCursorMode) {
      const modeValue =
        CURSOR_NATIVE_EXEC_MODES.find((m) => m.value === cursorExecMode)?.label ?? cursorExecMode;
      return [{ label: "Mode", value: modeValue }, ...routingRow];
    }
    if (supportsAgyPermissionTier) {
      const isPiSelection = selectionHarness === "pi" || selectionHarness === "pi-native";
      const fallbackTierOptions = isPiSelection ? PI_PERMISSION_TIERS : AGY_NATIVE_PERMISSION_TIERS;
      const agyOptions = effectivePermissionOptions(
        selectionHarness ?? "antigravity-native",
        agentControls,
        fallbackTierOptions,
        "create",
      );
      const skipValue =
        agyOptions.find((m) => m.value === agySkipMode)?.label ??
        fallbackTierOptions.find((m) => m.value === agySkipMode)?.label ??
        agySkipMode;
      const modelOptions =
        sdkHarness === "pi"
          ? sdkModelOptions
          : selectionHarness === "antigravity-native"
            ? agyModelOptions
            : piModelOptions;
      return [
        {
          label: "Model",
          value: pickedModel
            ? nativeModelLabel(
                modelOptions.find((row) => row.id === pickedModel) ?? { id: pickedModel },
              )
            : defaultModelLabel(modelOptions),
        },
        ...(pickedEffort
          ? [
              {
                label: sdkHarness === "pi" ? "Thinking level" : "Effort",
                value: normalizeEffortLabel(pickedEffort),
              },
            ]
          : []),
        { label: "Permission mode", value: skipValue },
        ...routingRow,
      ];
    }
    if (supportsDevinPermission) {
      const devinValue =
        DEVIN_NATIVE_PERMISSION_MODES.find((m) => m.value === devinPermissionMode)?.label ??
        devinPermissionMode;
      return [{ label: "Permission mode", value: devinValue }, ...routingRow];
    }
    if (selectedAgent?.harness != null && selectedAgent.harness in brainHarnessLabelsAll) {
      const active = pickedHarness ?? selectedAgent.harness;
      const sdkModes = sdkPermissionOptions(sdkHarness);
      const sdkMode = sdkHarness === "claude-sdk" ? permissionMode : approvalMode;
      return [
        { label: "SDK", value: brainHarnessLabelsAll[active] ?? active },
        ...(sdkHarness
          ? [
              {
                label: "Model",
                value: pickedModel
                  ? visibleModelLabel(
                      nativeModelLabel(
                        sdkModelOptions.find((model) => model.id === pickedModel) ?? {
                          id: pickedModel,
                        },
                      ),
                    )
                  : "Harness default",
              },
              ...(pickedEffort
                ? [
                    {
                      label: sdkHarness === "pi" ? "Thinking level" : "Effort",
                      value: normalizeEffortLabel(pickedEffort),
                    },
                  ]
                : []),
              ...(sdkModes
                ? [
                    {
                      label: "Permission mode",
                      value: sdkModes.find((mode) => mode.value === sdkMode)?.label ?? sdkMode,
                    },
                  ]
                : []),
              ...sourceRows(sdkModelOptions),
            ]
          : []),
        ...routingRow,
      ];
    }
    return routingRow;
  }, [
    sandboxHasModelCatalog,
    sandboxCatalog,
    sandboxModels.data?.provider_label,
    smartRoutingHarnessSelected,
    supportsPermissionMode,
    supportsApprovalMode,
    supportsCursorMode,
    supportsAgyPermissionTier,
    supportsDevinPermission,
    devinPermissionMode,
    supportsModelPicker,
    selectedAgent,
    brainHarnessLabelsAll,
    routingOn,
    pickedModel,
    claudeModelOptions,
    codexModelOptions,
    piModelOptions,
    agyModelOptions,
    pickedEffort,
    permissionMode,
    approvalMode,
    bypassSandbox,
    cursorExecMode,
    agySkipMode,
    agentControls,
    pickedHarness,
    selectedNativeHarness,
    selectionHarness,
    sdkHarness,
    sdkModelOptions,
  ]);
  const configSummary = useMemo(
    () =>
      genericModelHarness
        ? [
            {
              label: "Model",
              value: pickedModel
                ? visibleModelLabel(
                    nativeModelLabel(
                      genericModelOptions.find((row) => row.id === pickedModel) ?? {
                        id: pickedModel,
                      },
                    ),
                  )
                : "Agent's default",
            },
            ...(pickedEffort
              ? [{ label: "Effort", value: normalizeEffortLabel(pickedEffort) }]
              : []),
            ...baseConfigSummary.filter((row) => row.label !== "Model" && row.label !== "Effort"),
            ...modelConfigurationSourceRows(
              genericModelOptions.find((row) => row.id === pickedModel)?.source ??
                genericModelOptions[0]?.source,
            ),
          ]
        : baseConfigSummary,
    [genericModelHarness, genericModelOptions, pickedModel, pickedEffort, baseConfigSummary],
  );
  const harnessTriggerDetails = configSummary.filter(
    (row) =>
      row.label === "SDK" ||
      row.label === "Model" ||
      row.label === "Effort" ||
      row.label === "Thinking level",
  );
  const permissionConfigRow = useMemo(
    () =>
      configSummary.find((row) => row.label === "Permission mode" || row.label === "Mode") ??
      (hasGenericPermissionMode
        ? {
            label: "Permission mode",
            value:
              declaredPermissionOptions.find((option) => option.value === permissionMode)?.label ??
              "Default",
          }
        : null),
    [configSummary, hasGenericPermissionMode, declaredPermissionOptions, permissionMode],
  );
  const pickerModelOptions: readonly NativeModelOption[] = sandboxHasModelCatalog
    ? (sandboxCatalog ?? [])
    : supportsPermissionMode
      ? claudeModelOptions
      : selectedNativeHarness === "antigravity-native"
        ? agyModelOptions
        : selectedNativeHarness === "devin-native"
          ? devinModelOptions
          : selectedNativeHarness === "pi-native"
            ? piModelOptions
            : selectedNativeHarness === "codex-native"
              ? codexModelOptions
              : sdkHarness
                ? sdkModelOptions
                : genericModelOptions;
  const [pickerModelSearch, setPickerModelSearch] = useState("");
  const [modelRefreshBusy, setModelRefreshBusy] = useState(false);
  const [modelRefreshError, setModelRefreshError] = useState<string | null>(null);
  const refreshTarget =
    selectedHostId && selectionHarness ? `${selectedHostId}\u0000${selectionHarness}` : "";
  const refreshTargetRef = useRef(refreshTarget);
  const refreshRequestId = useRef(0);
  refreshTargetRef.current = refreshTarget;
  useEffect(() => {
    refreshRequestId.current += 1;
    setModelRefreshBusy(false);
    setModelRefreshError(null);
  }, [refreshTarget]);
  const refreshModels = async () => {
    if (!selectedHostId || !selectionHarness || sandboxSelected || modelRefreshBusy) return;
    const target = refreshTarget;
    const requestId = ++refreshRequestId.current;
    setModelRefreshBusy(true);
    setModelRefreshError(null);
    try {
      await refreshHostModelOptions(queryClient, selectedHostId, selectionHarness);
    } catch (error) {
      if (refreshTargetRef.current === target && refreshRequestId.current === requestId) {
        setModelRefreshError(error instanceof Error ? error.message : "Model refresh failed");
      }
    } finally {
      if (refreshTargetRef.current === target && refreshRequestId.current === requestId)
        setModelRefreshBusy(false);
    }
  };
  const pickerModelsLoading =
    sandboxCatalogPending ||
    (!sandboxSelected &&
      selectedHostId !== null &&
      (selectedNativeHarness === "claude-native"
        ? hostClaudeModelsLoading
        : selectedNativeHarness === "codex-native"
          ? hostCodexModelsLoading
          : selectedNativeHarness === "pi-native"
            ? hostPiModelsLoading
            : selectedNativeHarness === "antigravity-native"
              ? hostAgyModelsLoading
              : selectedNativeHarness === "devin-native"
                ? hostDevinModelsLoading
                : sdkHarness !== null
                  ? hostSdkModelsLoading
                  : genericModelHarness !== null && genericModels.isLoading));
  const pickerModelsError = sandboxSelected
    ? sandboxCatalogError || sandboxDefaultCatalogError
      ? new Error((sandboxCatalogError ?? sandboxDefaultCatalogError)!)
      : null
    : selectedNativeHarness === "claude-native"
      ? hostClaudeModelsError
      : selectedNativeHarness === "codex-native"
        ? hostCodexModelsError
        : selectedNativeHarness === "antigravity-native"
          ? hostAgyModelsError
          : selectedNativeHarness === "devin-native"
            ? hostDevinModelsError
            : sdkHarness !== null
              ? hostSdkModelsError
              : genericModels.error;
  const modelCatalogLookupEnabled = sandboxSelected
    ? sandboxPreviewEnabled && sandboxHasModelCatalog
    : selectionHarness !== null && canLoadHostModels(selectionHarness);
  const modelCatalogAvailability: ModelCatalogAvailability | undefined =
    harnessTriggerDetails.some((row) => row.label === "Model") && !routingOn
      ? pickerModelOptions.length > 0
        ? "available"
        : !modelCatalogLookupEnabled || pickerModelsLoading
          ? "unknown"
          : "unavailable"
      : undefined;
  // The default launch does not need the optional host preview. Keep the menu
  // loading and explicit selections pending until their metadata is available.
  const waitingForSelection =
    pickerModelsLoading &&
    !(
      selectedNativeHarness === "codex-native" &&
      "isHostPreview" in codexCatalog &&
      !sandboxSelected &&
      !pickedModel &&
      !pickedEffort &&
      !pickerEdits?.options.model
    );
  const pickerDataLoadingBesidesCatalog =
    agentsLoading ||
    (cachedPickerOptions !== null && (hostsLoading || info === "loading")) ||
    (projectParam !== "" &&
      (projectListLoading ||
        projectConfigLoading ||
        ((!prefillDone(prefill) || prefill.project !== projectParam) &&
          !agentsError &&
          !hostsError))) ||
    (!sandboxSelected &&
      !autoRoutingSelected &&
      !routingOn &&
      harnessTriggerDetails.some((row) => row.label === "Model") &&
      (hostsLoading || info === "loading" || waitingForSelection));
  const pickerDataLoading = sandboxCatalogPending || pickerDataLoadingBesidesCatalog;
  const pickerTarget = JSON.stringify([
    projectParam,
    selectedHostId,
    sandboxSelected,
    sandboxPreviewEnabled ? previewSandboxProvider : null,
    sandboxPreviewEnabled ? previewHarness : null,
  ]);
  const [pickerReadyTarget, setPickerReadyTarget] = useState<string | null>(null);
  // Keep one placeholder through host selection and saved-model restoration.
  // Cached background refreshes have data, so they never reset this readiness.
  useEffect(() => {
    setPickerReadyTarget(pickerDataLoading ? null : pickerTarget);
  }, [pickerDataLoading, pickerTarget]);
  // The embed shows an offline fallback after 1.5s; it carries no curation.
  const curationPending = info === "loading" || isBootFallbackInfo(info);
  const pickerLoading = pickerDataLoading || pickerReadyTarget !== pickerTarget || curationPending;
  const [interactiveCacheKey, setInteractiveCacheKey] = useState<string | null>(null);
  useEffect(() => {
    setInteractiveCacheKey(cachedPickerOptions ? pickerCacheKey : null);
  }, [cachedPickerOptions, pickerCacheKey]);
  // A cached roster is only safe to open once the server's curation is known:
  // before that it could show agents this deployment does not offer.
  const interactiveWhileLoading =
    cachedPickerOptions !== null &&
    interactiveCacheKey === pickerCacheKey &&
    !curationPending &&
    selectedAgent !== undefined &&
    (!harnessTriggerDetails.some((row) => row.label === "Model") ||
      pickerModelOptions.length > 0 ||
      routingOn);
  // Keep the menu open while only the sandbox catalog loads; submit stays gated.
  const pickerInteractiveWhileLoading =
    interactiveWhileLoading ||
    (sandboxPreviewEnabled && selectedAgent !== undefined && !pickerDataLoadingBesidesCatalog);
  const pickerOptions = useMemo<NewChatPickerOptions | null>(
    () =>
      selectedAgent && selectedAgent.id !== PENDING_AGENT_ID
        ? {
            agent: selectedAgent,
            agents: agentList,
            hostId: selectedHostId,
            sandboxSelected,
            model: pickedModel,
            models: {
              claude: availableClaudeModels,
              codex: availableCodexModels,
              pi: availablePiModels,
            },
          }
        : null,
    [
      selectedAgent,
      agentList,
      selectedHostId,
      sandboxSelected,
      pickedModel,
      availableClaudeModels,
      availableCodexModels,
      availablePiModels,
    ],
  );
  useEffect(() => {
    if (!pickerLoading) writeNewChatPickerOptionsCache(pickerCacheKey, pickerOptions);
  }, [
    pickerCacheKey,
    pickerLoading,
    pickerOptions,
    pickedAgentId,
    pickedHarness,
    pickedEffort,
    permissionMode,
    approvalMode,
    bypassSandbox,
    cursorExecMode,
    agySkipMode,
    costControlMode,
  ]);
  const cachedPermission = pickerLoading ? readNewChatPermissionCache(pickerCacheKey) : null;
  const permissionPreview = useMemo<NewChatPermissionPreview | null>(
    () =>
      selectedAgent
        ? {
            agent: { name: selectedAgent.name, harness: selectedAgent.harness },
            row: permissionConfigRow ?? null,
          }
        : null,
    [selectedAgent, permissionConfigRow],
  );
  useEffect(() => {
    if (!pickerLoading) writeNewChatPermissionCache(pickerCacheKey, permissionPreview);
  }, [pickerCacheKey, pickerLoading, permissionPreview]);
  const visiblePermissionRow =
    pickerLoading && !interactiveWhileLoading ? cachedPermission?.row : permissionConfigRow;
  useEffect(() => setPickerModelSearch(""), [selectionHarness]);
  const pickerEffortRows = sandboxHasModelCatalog
    ? pickerModelOptions
    : genericModelHarness !== null
      ? genericModelOptions
      : sdkHarness !== null
        ? sdkModelOptions
        : selectedNativeHarness === "antigravity-native"
          ? agyModelOptions
          : selectedNativeHarness === "devin-native"
            ? devinModelOptions
            : codexModelOptions;
  const serverDefaultModel =
    callingAgentDefault !== null &&
    callingAgentDefault.key === callingSeedAppliedRef.current &&
    callingAgentDefault.agentId === effectiveAgentId &&
    (callingAgentDefault.harness === null || callingAgentDefault.harness === selectionHarness)
      ? callingAgentDefault.model
      : null;
  const serverMapsCatalogDefault =
    sandboxInferenceConfigured && Boolean(sandboxModels.data?.default_model);
  const effectiveSelectionModel = (
    rows: readonly NativeModelOption[],
    candidate: string | null | undefined,
    harness: string | null | undefined = selectionHarness,
  ): string | undefined =>
    resolveEffectiveSelectionModel({
      rows,
      candidate,
      harness,
      agentControls,
      serverMapsCatalogDefault,
      sandboxDefaultModel: sandboxModels.data?.default_model,
      serverDefaultModel,
    });
  const pickerEffortModel = effectiveSelectionModel(pickerEffortRows, pickedModel);
  const pickerEffortOptions = (
    sandboxHasModelCatalog
      ? sandboxEffortLevels(pickerEffortRows, pickerEffortModel)
      : startEffortLevelsFor(selectionHarness, pickerEffortRows, pickerEffortModel, {
          allowPersistent: selectionHarness === "codex-native",
        })
  ).map((value) => ({ value, label: normalizeEffortLabel(value) }));
  const pickerStartOnlyEffort =
    acpHarness !== null &&
    pickerEffortOptions.length > 0 &&
    (effortLevelsFor(selectionHarness, pickerEffortRows, pickerEffortModel) ?? []).length === 0;
  const pickerInheritedEffort =
    pickerEffortRows.find((option) => option.id === pickerEffortModel)?.defaultReasoningEffort ??
    null;
  const speedHarness = selectionHarness === "codex" || selectionHarness === "codex-native";
  const leadMember = selectedAgent?.members?.find((member) => member.lead);
  const defaultSpeedRaw =
    (leadMember?.harness === selectionHarness ? leadMember.model : null) ||
    (effectiveAgentId === PENDING_AGENT_ID && pendingAgent?.harness === selectionHarness
      ? pendingAgent.model
      : null);
  const presetSpeedModel =
    effectiveSelectionModel(pickerModelOptions, pickedModel || defaultSpeedRaw) ?? null;
  const pickerSpeedOptions = speedHarness
    ? speedOptionsForModel(pickerModelOptions, presetSpeedModel)
    : [];
  const explicitSpeed = speedHarness
    ? reconcileSpeed(pickedSpeed, pickerModelOptions, presetSpeedModel)
    : null;
  const selectedSpeed = speedHarness
    ? (explicitSpeed ??
      reconcileSpeed(
        leadMember?.harness === selectionHarness ? leadMember.speed : pendingAgent?.speed,
        pickerModelOptions,
        presetSpeedModel,
      ) ??
      defaultSpeedForModel(pickerModelOptions, presetSpeedModel))
    : "standard";
  const rememberPickerOptions = (harness: string, options: HarnessOptions) => {
    const previous = pickerEdits;
    setPickerEdits({
      agentId: effectiveAgentId,
      harness,
      pendingValidation: pickerLoading || previous?.pendingValidation === true,
      options: {
        ...(previous?.agentId === effectiveAgentId && previous.harness === harness
          ? previous.options
          : {}),
        ...options,
      },
    });
    writeHarnessOption(harness, options);
  };
  const selectPickerModel = (model: string) => {
    const modelSelectionHarness =
      selectionHarness ?? (sandboxHasModelCatalog ? previewHarness : null);
    if (!modelSelectionHarness) return;
    if (model === MODEL_SELECT_SMART) {
      // Routing is not a model value: it owns the model per turn, so it does
      // not count as touching the model pick (a project default may still
      // take the field back on a later seed).
      setPickedModel("");
      setPickedEffort("");
      if (speedHarness) setPickedSpeed("");
      setCostControlMode("on");
      rememberPickerOptions(modelSelectionHarness, {
        routing: "on",
        model: "",
        effort: "",
        ...(speedHarness ? { speed: "" } : {}),
      });
      return;
    }
    modelTouchedRef.current = true;
    sandboxCallingModelSeedRef.current = null;
    // Picking the Fusion family lands on its default combo id, which the Lead /
    // Effort / Sidekick selectors then refine.
    const fusionDescriptor = fusionOption(pickerModelOptions)?.fusion;
    if (fusionDescriptor !== undefined && model === fusionOption(pickerModelOptions)?.id) {
      setPickedModel(fusionDescriptor.default);
      setPickedEffort("");
      setCostControlMode(null);
      rememberPickerOptions(modelSelectionHarness, {
        model: fusionDescriptor.default,
        effort: "",
        routing: "off",
      });
      return;
    }
    const picked = model === MODEL_SELECT_DEFAULT ? "" : model;
    // Gateway catalogs carry no default row, so Default keeps no effort.
    const effortModel = sandboxDefaultModelsEnabled
      ? picked
        ? effectiveCatalogModelFor(
            pickerModelOptions,
            agentControls,
            modelSelectionHarness,
            picked,
          ) || picked
        : ""
      : (effectiveSelectionModel(pickerEffortRows, picked, modelSelectionHarness) ?? "");
    const effort = sandboxDefaultModelsEnabled
      ? sandboxEffortLevels(pickerModelOptions, effortModel).includes(pickedEffort)
        ? pickedEffort
        : ""
      : (reconcileStartEffortOnModelChange(
          modelSelectionHarness,
          pickerEffortRows,
          effortModel,
          pickedEffort,
          { allowPersistent: modelSelectionHarness === "codex-native" },
        ) ?? "");
    setPickedModel(picked);
    setPickedEffort(effort);
    const nextSpeed = speedHarness
      ? reconcileSpeed(
          pickedSpeed,
          pickerModelOptions,
          effectiveSelectionModel(
            pickerModelOptions,
            picked || defaultSpeedRaw,
            modelSelectionHarness,
          ) ?? null,
        )
      : null;
    if (speedHarness) {
      if (nextSpeed !== pickedSpeed) setPickedSpeed(nextSpeed ?? "");
    }
    setCostControlMode(null);
    rememberPickerOptions(modelSelectionHarness, {
      model: picked,
      effort,
      routing: "off",
      ...(speedHarness ? { speed: nextSpeed ?? "" } : {}),
    });
  };
  const selectPickerEffort = (effort: string) => {
    const effortSelectionHarness =
      selectionHarness ?? (sandboxHasModelCatalog ? previewHarness : null);
    if (!effortSelectionHarness) return;
    effortTouchedRef.current = true;
    const picked = effort === EFFORT_SELECT_NONE ? "" : effort;
    setPickedEffort(picked);
    rememberPickerOptions(effortSelectionHarness, { effort: picked });
  };
  const selectPickerSpeed = (speed: string) => {
    if (!selectionHarness || !speedHarness) return;
    const next = speed === "standard" ? "standard" : speed;
    setPickedSpeed(next);
    setSpeedTouched(true);
    rememberPickerOptions(selectionHarness, { speed: next });
  };
  const handleSetPickedHarness = useCallback(
    (harness: string | null, agentId?: string) => {
      setSmartRoutingDropped(null);
      setPickerEdits(null);
      setPickedHarness(harness);
      writeLastHarness(agentId ?? effectiveAgentId, harness);
      _setCostControlMode(isAutoHarness(harness) ? "on" : null);
    },
    [effectiveAgentId],
  );
  const sdkEntries = selectedAgentHasAdvancedSettings
    ? Object.entries(brainHarnessLabels).filter(
        ([id]) =>
          id === activeSdk ||
          !hideUnconfiguredHarnesses ||
          !harnessUnconfiguredOnHost(id, harnessWarningHost),
      )
    : [];
  // Devin Fusion: the composed `fusion-…` variant id IS the model, so it lands
  // in pickedModel with no separate effort (the lead effort is baked in).
  const pickerFusion = fusionOption(pickerModelOptions)?.fusion;
  const pickerFusionIsDefault = fusionOption(pickerModelOptions)?.isDefault === true;
  const fusionSelected =
    pickerFusion !== undefined &&
    (isFusionModelUid(pickedModel) || (pickedModel === "" && pickerFusionIsDefault));
  const fusionModelUid = isFusionModelUid(pickedModel)
    ? pickedModel
    : (pickerFusion?.default ?? "");
  const selectFusionModel = (modelUid: string) => {
    if (!selectedNativeHarness) return;
    modelTouchedRef.current = true;
    sandboxCallingModelSeedRef.current = null;
    setPickedModel(modelUid);
    setPickedEffort("");
    setCostControlMode(null);
    rememberPickerOptions(selectedNativeHarness, { model: modelUid, effort: "", routing: "off" });
  };
  // Smart Routing owns the model while it is on, so the menu keeps
  // "Models unavailable" and offers no harness Default row.
  const sandboxOffersHarnessDefault = sandboxUsesHarnessDefault && !routingOn;
  const modelSection: ComposerConfigSection | undefined =
    sandboxHasModelCatalog ||
    supportsModelPicker ||
    supportsPermissionMode ||
    supportsDevinMode ||
    supportsAgyMode ||
    selectedNativeHarness === "codex-native" ||
    sdkHarness !== null ||
    genericModelHarness !== null
      ? {
          testId: "new-chat-landing-agent-models",
          header: "Models",
          leading: (
            <>
              {!sandboxSelected && selectedHostId && selectionHarness && (
                <div className="flex items-center justify-between px-2 py-1 text-xs text-muted-foreground">
                  <span>{modelRefreshError ?? "Models on this host"}</span>
                  <button
                    type="button"
                    aria-label="Refresh models"
                    title="Refresh models"
                    data-testid="new-chat-model-refresh"
                    disabled={modelRefreshBusy || creating}
                    onClick={(event) => {
                      event.stopPropagation();
                      void refreshModels();
                    }}
                    className="rounded p-1 hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-50"
                  >
                    <RefreshCwIcon
                      className={`size-3.5 ${modelRefreshBusy ? "animate-spin" : ""}`}
                    />
                  </button>
                </div>
              )}
              {sandboxHasModelCatalog &&
                !sandboxSelectedUnsupported &&
                sandboxModels.data?.provider_label && (
                  <div
                    className="px-2 py-1 text-xs text-muted-foreground"
                    data-testid="sandbox-model-provider"
                  >
                    {sandboxModels.data.provider_label}
                  </div>
                )}
              {selectedNativeHarness === "pi-native" && (
                <Input
                  aria-label="Search models"
                  placeholder="Search models…"
                  value={pickerModelSearch}
                  onChange={(event) => setPickerModelSearch(event.target.value)}
                  onKeyDown={(event) => event.stopPropagation()}
                  data-testid="new-chat-landing-agent-model-search"
                />
              )}
              {pickerModelsLoading && pickerModelOptions.length === 0 && (
                <div className="px-2 py-1 text-xs text-muted-foreground">Loading models…</div>
              )}
              {!pickerModelsLoading &&
                pickerModelOptions.length === 0 &&
                !sandboxOffersHarnessDefault && (
                  <div className="whitespace-normal px-2 py-1 text-xs text-muted-foreground">
                    {(sandboxSelected && pickerModelsError?.message) ||
                      interfaceText("modelCatalogUnavailable")}
                  </div>
                )}
            </>
          ),
          choices: [
            ...(!sandboxSelectedUnsupported &&
            !(
              acpHarness && pickerModelOptions.some((option) => option.isActive || option.isDefault)
            ) &&
            (sandboxDefaultModelsEnabled ||
              (!sandboxInferenceConfigured &&
                (sdkHarness !== null ||
                  genericModelHarness !== null ||
                  sandboxOffersHarnessDefault ||
                  (pickerModelOptions.length > 0 &&
                    !pickerModelOptions.some((option) => option.isDefault)))))
              ? [
                  {
                    key: "__default__",
                    label: acpHarness ? "Agent's default" : "Default",
                    checked: !routingOn && pickedModel === "",
                    onSelect: () => selectPickerModel(MODEL_SELECT_DEFAULT),
                    testId: "new-chat-landing-agent-model-default",
                  },
                ]
              : []),
            ...pickerModelOptions.map((option) => ({
              key: option.id,
              label:
                acpHarness && (option.isActive || option.isDefault)
                  ? `${visibleModelLabel(nativeModelLabel(option))} (Agent's default)`
                  : visibleModelLabel(nativeModelLabel(option)),
              checked:
                !routingOn &&
                (option.fusion !== undefined
                  ? isFusionModelUid(pickedModel) ||
                    (pickedModel === "" && option.isDefault === true)
                  : pickedModel === option.id ||
                    (sdkHarness === null &&
                      pickedModel === "" &&
                      (option.isDefault === true ||
                        (acpHarness !== null && option.isActive === true)))),
              // The Fusion row always opens its Lead/Sidekick selectors,
              // even when Fusion is the catalog default (routing it
              // through MODEL_SELECT_DEFAULT would hide them).
              onSelect: option.fusion
                ? () => selectFusionModel(option.fusion!.default)
                : () =>
                    selectPickerModel(
                      (option.isDefault || (acpHarness !== null && option.isActive)) &&
                        sdkHarness === null
                        ? MODEL_SELECT_DEFAULT
                        : option.id,
                    ),
              testId: `new-chat-landing-agent-model-${option.id}`,
              title: nativeModelTooltip(option),
              className: "whitespace-normal break-words [&>span:last-child]:min-w-0",
            })),
          ],
        }
      : undefined;
  const visibleModelSection =
    modelSection && pickerModelSearch.trim()
      ? {
          ...modelSection,
          choices: modelSection.choices.filter(
            (choice) =>
              choice.key.startsWith("__") ||
              pickerModelOptions.some(
                (option) =>
                  option.id === choice.key &&
                  pickerModelSearch
                    .toLowerCase()
                    .trim()
                    .split(/\s+/)
                    .every((term) =>
                      `${option.id} ${nativeModelLabel(option)}`.toLowerCase().includes(term),
                    ),
              ),
          ),
        }
      : modelSection;
  const effortHeader =
    selectionHarness === "pi-native" || selectionHarness === "pi" ? "Thinking level" : "Effort";
  const effortSection: ComposerConfigSection | undefined =
    pickerEffortOptions.length > 0
      ? {
          testId: "new-chat-landing-agent-efforts",
          header: (
            <span className="inline-flex items-center gap-1">
              {effortHeader}
              {pickerStartOnlyEffort && (
                <HelpTip label="About this thinking setting">Applies when a chat starts.</HelpTip>
              )}
            </span>
          ),
          level: {
            label: effortHeader,
            inherited: pickerInheritedEffort,
            onUnset: () => selectPickerEffort(EFFORT_SELECT_NONE),
            unsetTestId: "new-chat-landing-agent-effort-default",
          },
          choices: [
            {
              key: "__default__",
              label: defaultLevelLabel(
                pickerInheritedEffort ? normalizeEffortLabel(pickerInheritedEffort) : undefined,
              ),
              checked: !routingOn && pickedEffort === "",
              disabled: routingOn,
              onSelect: () => selectPickerEffort(EFFORT_SELECT_NONE),
              testId: "new-chat-landing-agent-effort-default",
            },
            ...pickerEffortOptions.map((option) => ({
              key: option.value,
              label: option.label,
              checked: !routingOn && pickedEffort === option.value,
              disabled: routingOn,
              onSelect: () => selectPickerEffort(option.value),
              testId: `new-chat-landing-agent-effort-${option.value}`,
            })),
          ],
        }
      : undefined;
  const currentPickerEffort = pickedEffort || pickerInheritedEffort;
  const triggerEffortLevel =
    effortSection && !routingOn
      ? {
          level:
            pickerEffortOptions.findIndex((option) => option.value === currentPickerEffort) + 1,
          total: pickerEffortOptions.length,
          inherited: pickedEffort === "",
          title: `${effortHeader}: ${
            pickedEffort
              ? normalizeEffortLabel(pickedEffort)
              : defaultLevelLabel(
                  pickerInheritedEffort ? normalizeEffortLabel(pickerInheritedEffort) : undefined,
                )
          }`,
        }
      : undefined;
  const fusionSections =
    pickerFusion !== undefined && fusionSelected && !routingOn
      ? buildFusionSections({
          descriptor: pickerFusion,
          modelUid: fusionModelUid,
          testIdPrefix: "new-chat-landing-agent",
          onChange: selectFusionModel,
        })
      : undefined;
  const { preview, dismissPreview } = useComposerConfigCycleHotkeys(
    modelSection?.choices,
    effortSection?.choices ?? fusionSections?.[1]?.choices.filter(({ key }) => key !== "__fast__"),
    !!selectedAgent &&
      isEntryConfigurable(selectedAgent) &&
      !noExecutionTargetSelected &&
      !creating &&
      (!pickerLoading || pickerInteractiveWhileLoading),
  );
  const selectedConfigContent =
    selectedAgent && isEntryConfigurable(selectedAgent) ? (
      <>
        {smartRoutingEligible && (
          <>
            <DropdownMenuCheckboxItem
              checked={routingOn}
              // Unchecking returns to the harness default, so the pick stays
              // reversible even when the Models list below has no row to click.
              onCheckedChange={(checked) =>
                selectPickerModel(checked ? MODEL_SELECT_SMART : MODEL_SELECT_DEFAULT)
              }
              onSelect={(event) => event.preventDefault()}
              data-testid="new-chat-landing-agent-model-smart-routing"
            >
              <WandSparklesIcon className="size-4" aria-hidden="true" />
              {SMART_ROUTING_LABEL}
            </DropdownMenuCheckboxItem>
            <DropdownMenuSeparator />
          </>
        )}
        <ComposerConfigSections
          sdk={
            selectedAgentHasAdvancedSettings && selectedAgent
              ? {
                  testId: "new-chat-landing-config-harness",
                  header: "Agent SDK",
                  choices: sdkEntries.map(([id, label]) => ({
                    key: id,
                    label: (
                      <span className="flex min-w-0 items-center gap-2">
                        <span className="truncate">{label}</span>
                        {id === AUTO_HARNESS_ID && (
                          <span className="truncate text-[11px] text-muted-foreground/70">
                            {AUTO_HARNESS_DESCRIPTION}
                          </span>
                        )}
                        {harnessUnconfiguredOnHost(id, harnessWarningHost) && (
                          <Badge
                            variant="outline"
                            className="border-amber-300 bg-amber-50 text-sm text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-400"
                            data-testid={`new-chat-landing-harness-warning-${id}`}
                          >
                            {harnessWarningBadgeText(
                              harnessUnavailableReasonOnHost(id, harnessWarningHost),
                              harnessInstallEnabled,
                            )}
                          </Badge>
                        )}
                      </span>
                    ),
                    checked: id === activeSdk,
                    onSelect: () => {
                      agentPickGenerationRef.current += 1;
                      handleSetPickedHarness(
                        id === selectedAgent.harness ? null : id,
                        selectedAgent.id,
                      );
                    },
                    testId: `new-chat-landing-harness-${id}`,
                    className: "whitespace-normal [&>span:last-child]:min-w-0",
                  })),
                }
              : undefined
          }
          models={visibleModelSection}
          efforts={effortSection}
          extra={fusionSections}
        />
      </>
    ) : null;
  const hostModelCatalogs: Record<string, NativeModelOption[] | undefined> = {
    "claude-native": availableClaudeModels,
    "codex-native": availableCodexModels,
    "pi-native": availablePiModels,
    "devin-native": hostDevinModelOptions,
    "antigravity-native": hostAgyModelOptions,
  };
  const pickerEntrySummaries = Object.fromEntries(
    [...harnessEntries, ...agentEntries].map((agent) => {
      const native = nativeCodingAgentForAvailableAgent(agent);
      if (!native) {
        const harness = agent.id === effectiveAgentId ? pickedHarness : readLastHarness(agent.id);
        return [agent.id, brainHarnessLabelsAll[harness ?? agent.harness ?? ""] ?? "Default"];
      }
      const saved = readHarnessOptions(native.harness);
      if (saved.routing === "on") return [agent.id, SMART_ROUTING_LABEL];
      const catalogSuppressed = sandboxHasModelCatalog && native.harness !== previewHarness;
      const catalog = catalogSuppressed
        ? []
        : native.iconKind === "claude"
          ? claudeModelOptions
          : native.iconKind === "codex"
            ? codexModelOptions
            : native.iconKind === "pi"
              ? piModelOptions
              : native.iconKind === "antigravity"
                ? agyModelOptions
                : native.iconKind === "devin"
                  ? devinModelOptions
                  : [];
      const savedFusion = fusionOption(catalog)?.fusion;
      // Preserve saved IDs while host data is absent; an empty result is authoritative.
      const hostCatalogUnavailable =
        !sandboxSelected &&
        native.harness in hostModelCatalogs &&
        hostModelCatalogs[native.harness] === undefined;
      const model =
        catalog.find((option) => option.id === saved.model) ??
        (hostCatalogUnavailable && saved.model ? { id: saved.model } : undefined);
      const label = visibleModelLabel(
        savedFusion !== undefined && isFusionModelUid(saved.model)
          ? // A fusion id isn't a catalog row id, so label it from the combo.
            fusionModelLabel(savedFusion, saved.model ?? "")
          : model
            ? nativeModelLabel(model)
            : defaultModelLabel(catalog),
      );
      const efforts = native.iconKind === "pi" ? PI_NATIVE_EFFORTS : CLAUDE_NATIVE_EFFORTS;
      const effort =
        native.iconKind === "codex"
          ? normalizeEffortLabel(saved.effort ?? "")
          : efforts.find((option) => option.value === saved.effort)?.label;
      return [agent.id, [compactModelTriggerLabel(label), effort].filter(Boolean).join(" ")];
    }),
  );
  const baseDirectModeOptions = smartRoutingHarnessSelected
    ? []
    : hasDeclaredPermissionMode
      ? selectedNativeHarness === "codex-native"
        ? [
            CODEX_CONFIGURED_PERMISSION_OPTION,
            ...declaredPermissionOptions,
            ...(declaredPermissionOptions.some(
              (option) => option.value === CODEX_NATIVE_BYPASS_APPROVAL_OPTION.value,
            ) ||
            agentControls?.agents?.["codex-native"]?.entries.some(
              (entry) => entry.id === CODEX_NATIVE_BYPASS_APPROVAL_OPTION.value && entry.hidden,
            )
              ? []
              : [CODEX_NATIVE_BYPASS_APPROVAL_OPTION]),
          ]
        : declaredPermissionOptions
      : sdkHarness === "claude-sdk" || sdkHarness === "codex"
        ? (sdkPermissionOptions(sdkHarness) ?? [])
        : supportsPermissionMode
          ? CLAUDE_NATIVE_PERMISSION_MODES
          : supportsApprovalMode
            ? selectedNativeHarness === "codex-native"
              ? codexCreateApprovalOptions()
              : CODEX_NATIVE_APPROVAL_MODES
            : supportsCursorMode
              ? CURSOR_NATIVE_EXEC_MODES
              : supportsAgyPermissionTier
                ? selectionHarness === "pi" || selectionHarness === "pi-native"
                  ? PI_PERMISSION_TIERS
                  : AGY_NATIVE_PERMISSION_TIERS
                : supportsDevinPermission
                  ? DEVIN_NATIVE_PERMISSION_MODES
                  : [];
  const directModeOptions =
    !smartRoutingHarnessSelected && !acpHarness && selectionHarness && !hasDeclaredPermissionMode
      ? effectivePermissionOptions(selectionHarness, agentControls, baseDirectModeOptions, "create")
      : baseDirectModeOptions;
  // Unsaved custom agents launch through the host runners route, which cannot
  // refuse a host too old to start Codex in Plan mode.
  const codexPlanLaunchEnabled = isFeatureEnabled(info, "codex_plan_at_launch");
  const codexPlanModeSelectable =
    codexPlanLaunchEnabled &&
    !smartRoutingHarnessSelected &&
    selectedNativeHarness === "codex-native" &&
    effectiveAgentId !== PENDING_AGENT_ID;
  const toggleCodexPlanMode = codexPlanModeSelectable
    ? () => setCodexPlanMode((armed) => !armed)
    : undefined;
  const codexPlanToggleLabel = codexPlanMode ? "Exit Plan mode" : "Enter Plan mode";
  const selectDirectMode = (mode: string) => {
    setPermissionTouched(true);
    if (sdkHarness === "claude-sdk" || sdkHarness === "codex") {
      if (sdkHarness === "claude-sdk") setPermissionMode(mode);
      else setApprovalMode(mode);
      rememberPickerOptions(sdkHarness, { mode });
      return;
    }
    if (!selectionHarness) return;
    if (supportsPermissionMode) setPermissionMode(mode);
    else if (supportsApprovalMode) {
      if (selectedNativeHarness === "codex-native") {
        // Bypass is launch-only and preserves the underlying approval preset.
        const selection = applyCodexApprovalSelection(mode, approvalMode);
        setApprovalMode(selection.approvalMode);
        setBypassSandbox(selection.bypass);
        rememberPickerOptions(selectedNativeHarness, {
          mode: selection.bypass ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE : selection.approvalMode,
        });
        return;
      }
      setApprovalMode(mode);
      setBypassSandbox(false);
    } else if (supportsCursorMode) setCursorExecMode(mode);
    else if (supportsAgyPermissionTier) {
      setAgySkipMode(mode);
    } else if (supportsDevinPermission) setDevinPermissionMode(mode);
    else if (hasGenericPermissionMode) setPermissionMode(mode);
    rememberPickerOptions(selectionHarness!, { mode });
  };
  // Clear shared state on agent changes; the harness seed restores its own
  // saved options. Initial agent resolution must preserve the landing draft.
  const prevAgentIdRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    const prev = prevAgentIdRef.current;
    prevAgentIdRef.current = effectiveAgentId;
    if (prev === undefined || prev === null || prev === effectiveAgentId) return;
    setBypassSandbox(false);
    setCodexPlanMode(false);
    setCostControlMode(null);
    setPermissionTouched(false);
    setSpeedTouched(false);
  }, [effectiveAgentId, setCostControlMode]);
  // A first-class project visit owns model / effort through the calling-defaults
  // seed, so the per-harness localStorage memory (and its remembered routing)
  // must not reseed them here — only the permission-mode knobs stay remembered.
  const projectVisit = configProjectId !== null;
  // Seed the harness's knobs from the user's last picks when the selected
  // harness changes (including the first mount), so a returning user starts a
  // new session on the options they used last for that harness instead of the
  // default. Keyed on the harness so an in-composer edit isn't clobbered on
  // re-render — only a harness switch reseeds.
  useEffect(() => {
    if (!selectionHarness) return;
    // In-memory edits survive late catalogs even when persistence is unavailable.
    const editedOptions =
      pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === selectionHarness
        ? pickerEdits.options
        : {};
    const stored = {
      ...readHarnessOptions(selectionHarness),
      ...editedOptions,
    };
    const hasCatalogModel = (
      rows: readonly NativeModelOption[],
      candidate: string | null | undefined,
    ) =>
      isCatalogModelAvailable(rows, agentControls, selectionHarness, candidate) ||
      (sandboxSelected &&
        Boolean(candidate) &&
        mappedModelForHarness(agentControls, selectionHarness, candidate) !== candidate);
    const effectiveOrDefault = (
      rows: readonly NativeModelOption[],
      candidate: string | null | undefined,
    ) => effectiveSelectionModel(rows, candidate, selectionHarness);
    const storedRoutingOn = stored.routing === "on";
    const seededModel =
      sandboxSelected &&
      !storedRoutingOn &&
      sandboxCallingModelSeedRef.current?.key === callingSeedAppliedRef.current &&
      (sandboxCallingModelSeedRef.current.harness === null ||
        sandboxCallingModelSeedRef.current.harness === selectionHarness)
        ? sandboxCallingModelSeedRef.current.model
        : null;
    const candidateModel = seededModel ?? stored.model;
    if (sdkHarness === "codex" || selectedNativeHarness === "codex-native") {
      const rows = sdkHarness === "codex" ? sdkModelOptions : codexModelOptions;
      if (!projectVisit) {
        const seededSpeed =
          !speedTouched &&
          callingSpeedSeedRef.current?.key === callingSeedAppliedRef.current &&
          callingSpeedSeedRef.current.harness === selectionHarness
            ? callingSpeedSeedRef.current.speed
            : null;
        const rememberedModel =
          sdkHarness === "codex"
            ? candidateModel != null &&
              (hostSdkModelOptions === undefined ||
                hasCatalogModel(sdkModelOptions, candidateModel))
              ? candidateModel
              : ""
            : !storedRoutingOn &&
                candidateModel != null &&
                hasCatalogModel(codexModelOptions, candidateModel)
              ? candidateModel
              : "";
        setPickedSpeed(
          reconcileSpeed(
            seededSpeed ?? stored.speed,
            rows,
            effectiveOrDefault(rows, seededSpeed ? (seededModel ?? pickedModel) : rememberedModel),
          ) ?? "",
        );
      }
    } else {
      setPickedSpeed("");
    }
    // Resolve the mode to the stored value when it's still valid for this
    // harness, else the harness default. The else branch must RESET (not
    // early-return) because codex-native and opencode-native share the single
    // approvalMode state: returning early would leave the previously-selected
    // harness's mode in place — e.g. codex's "full-access" carried onto
    // OpenCode — and flow into the launch args unchanged. A stale value not in
    // the current list resolves to the default for the same reason.
    const resolve = (modes: readonly { value: string }[], dflt: string) =>
      stored.mode != null && modes.some((m) => m.value === stored.mode) ? stored.mode : dflt;
    const seededPermission =
      !permissionTouched &&
      callingPermissionSeedRef.current?.key === callingSeedAppliedRef.current &&
      callingPermissionSeedRef.current.harness === selectionHarness
        ? callingPermissionSeedRef.current.mode
        : null;
    // A remembered "route every turn" outranks a remembered concrete model: the
    // two are mutually exclusive, and sending both makes the server treat the
    // session as model-pinned and never route. Read from storage (not state) so
    // this holds on every run of this effect — including the re-run when the
    // model catalog resolves.
    if (sdkHarness !== null) {
      const sdkModes = sdkPermissionOptions(sdkHarness);
      const initialMode = sdkInitialPermissionMode(sdkHarness);
      if (sdkModes && initialMode) {
        const sdkMode = seededPermission ?? resolve(sdkModes, initialMode);
        if (sdkHarness === "claude-sdk") setPermissionMode(sdkMode);
        else setApprovalMode(sdkMode);
      }
      if (!projectVisit) {
        const model =
          candidateModel != null &&
          (hostSdkModelOptions === undefined || hasCatalogModel(sdkModelOptions, candidateModel))
            ? candidateModel
            : "";
        setPickedModel(model);
        setPickedEffort(
          stored.effort != null &&
            (hostSdkModelOptions === undefined ||
              effortLevelsFor(
                sdkHarness,
                sdkModelOptions,
                effectiveOrDefault(sdkModelOptions, model),
              )?.includes(stored.effort))
            ? stored.effort
            : "",
        );
      }
    } else if (selectedNativeHarness === "pi-native" && !projectVisit) {
      setPickedModel(
        candidateModel != null && hasCatalogModel(piModelOptions, candidateModel)
          ? candidateModel
          : "",
      );
      setPickedEffort(
        stored.effort != null && PI_NATIVE_EFFORTS.some((e) => e.value === stored.effort)
          ? stored.effort
          : "",
      );
    }
    if (supportsPermissionMode) {
      setPermissionMode(
        seededPermission ??
          resolve(CLAUDE_NATIVE_PERMISSION_MODES, CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE),
      );
      if (!projectVisit) {
        // The model + effort picker remembers its own last pick (same per-harness
        // snapshot the mode knob uses), validated against the current vocab. With
        // nothing stored (or a retired id) it resolves to "" — unselected, so the
        // create omits the override and Claude Code uses its own configured model.
        setPickedModel(
          !storedRoutingOn &&
            candidateModel != null &&
            hasCatalogModel(claudeModelOptions, candidateModel)
            ? candidateModel
            : "",
        );
        setPickedEffort(
          !storedRoutingOn &&
            stored.effort != null &&
            CLAUDE_NATIVE_EFFORTS.some((e) => e.value === stored.effort)
            ? stored.effort
            : "",
        );
      }
    } else if (supportsApprovalMode) {
      setBypassSandbox(
        selectedNativeHarness === "codex-native" &&
          stored.mode === CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
      );
      setApprovalMode(
        seededPermission ??
          resolve(
            selectedNativeHarness === "codex-native"
              ? codexCreateApprovalOptions()
              : CODEX_NATIVE_APPROVAL_MODES,
            CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
          ),
      );
      if (!projectVisit) {
        // A remembered routing "on" outranks a remembered concrete model, and
        // also drops any model/effort left in the shared state (e.g. seeded for
        // Claude Code before the harness switch).
        const seededCodexModel =
          !storedRoutingOn &&
          selectedNativeHarness === "codex-native" &&
          candidateModel != null &&
          hasCatalogModel(codexModelOptions, candidateModel)
            ? candidateModel
            : "";
        setPickedModel(seededCodexModel);
        // Restore the remembered Codex effort only while the seeded model's
        // ladder (the catalog default's when no model is pinned) still offers
        // it — anything else resolves to "" so a level another harness left in
        // the shared state never rides a Codex create.
        setPickedEffort(
          !storedRoutingOn &&
            selectedNativeHarness === "codex-native" &&
            stored.effort != null &&
            stored.effort !== "persistent" &&
            codexEffortLevelsForModel(
              codexModelOptions,
              effectiveOrDefault(codexModelOptions, seededCodexModel) ?? null,
              { allowPersistent: true },
            ).includes(stored.effort)
            ? stored.effort
            : "",
        );
      }
    } else if (supportsCursorMode) {
      setCursorExecMode(resolve(CURSOR_NATIVE_EXEC_MODES, CURSOR_NATIVE_DEFAULT_EXEC_MODE));
    } else if (supportsAgyPermissionTier) {
      const isPiSelection = selectionHarness === "pi" || selectionHarness === "pi-native";
      const savedTier = isPiSelection
        ? normalizePiPermissionTier(seededPermission ?? stored.mode)
        : normalizeAgyPermissionTier(seededPermission ?? stored.mode);
      const validTiers = effectivePermissionOptions(
        selectionHarness,
        agentControls,
        isPiSelection ? PI_PERMISSION_TIERS : AGY_NATIVE_PERMISSION_TIERS,
        "create",
      );
      setAgySkipMode(
        validTiers.some((option) => option.value === savedTier)
          ? savedTier!
          : AGY_NATIVE_DEFAULT_PERMISSION_TIER,
      );
      if (!projectVisit && selectedNativeHarness === "antigravity-native") {
        const model =
          candidateModel != null && hasCatalogModel(agyModelOptions, candidateModel)
            ? candidateModel
            : "";
        setPickedModel(model);
        setPickedEffort(
          stored.effort &&
            effortLevelsFor(
              "antigravity-native",
              agyModelOptions,
              effectiveOrDefault(agyModelOptions, model),
            )?.includes(stored.effort)
            ? stored.effort
            : "",
        );
      }
    } else if (supportsDevinPermission) {
      setDevinPermissionMode(
        resolve(DEVIN_NATIVE_PERMISSION_MODES, DEVIN_NATIVE_DEFAULT_PERMISSION_MODE),
      );
    } else if (hasGenericPermissionMode) {
      setPermissionMode(seededPermission ?? resolve(declaredPermissionOptions, ""));
    }
    if (genericModelHarness !== null && !projectVisit) {
      const model =
        candidateModel &&
        (genericModelOptions.length === 0 || hasCatalogModel(genericModelOptions, candidateModel))
          ? candidateModel
          : "";
      setPickedModel(model);
      setPickedEffort(
        stored.effort &&
          startEffortLevelsFor(
            genericModelHarness,
            genericModelOptions,
            effectiveOrDefault(genericModelOptions, model),
          )?.includes(stored.effort)
          ? stored.effort
          : "",
      );
    }
    // Reseed on harness changes and when the selected host's catalog resolves;
    // capability flags are derived from the same harness and stay omitted.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    sandboxInferenceConfigured,
    selectionHarness,
    sdkHarness,
    hostSdkModelOptions,
    sdkModelOptions,
    genericModelHarness,
    genericModelOptions,
    claudeModelOptions,
    codexModelOptions,
    piModelOptions,
    agyModelOptions,
    configProjectId,
    harnessCapabilities,
    agentControls,
    serverMapsCatalogDefault,
    sandboxModels.data?.default_model,
    serverDefaultModel,
  ]);
  useEffect(() => {
    if (!sandboxDefaultModelsEnabled || !previewHarness || projectVisit) return;
    const edited =
      pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === previewHarness
        ? pickerEdits.options
        : {};
    const saved = { ...readHarnessOptions(previewHarness), ...edited };
    const seededSandboxModel =
      saved.routing !== "on" &&
      sandboxCallingModelSeedRef.current?.key === callingSeedAppliedRef.current &&
      (sandboxCallingModelSeedRef.current.harness === null ||
        sandboxCallingModelSeedRef.current.harness === previewHarness)
        ? sandboxCallingModelSeedRef.current.model
        : null;
    const candidate = seededSandboxModel ?? (saved.model || undefined);
    const rows = sandboxCatalog ?? [];
    const modelOffered = candidate
      ? isCatalogModelAvailable(rows, agentControls, previewHarness, candidate)
      : false;
    const mappedCandidate = candidate
      ? mappedModelForHarness(agentControls, previewHarness, candidate)
      : "";
    const keepMappedMissing = Boolean(
      candidate && mappedCandidate && mappedCandidate !== candidate,
    );
    const restoredModel = (modelOffered || keepMappedMissing) && candidate ? candidate : "";
    setPickedModel(restoredModel);
    const effectiveEffortTarget = resolveEffectiveSelectionModel({
      rows,
      candidate: restoredModel,
      harness: previewHarness,
      agentControls,
      serverMapsCatalogDefault,
      sandboxDefaultModel: sandboxModels.data?.default_model,
      serverDefaultModel,
    });
    const effortLevels = sandboxEffortLevels(rows, effectiveEffortTarget);
    const effortCandidate = saved.effort;
    setPickedEffort(
      effortCandidate && effortLevels.includes(effortCandidate) ? effortCandidate : "",
    );
  }, [
    sandboxDefaultModelsEnabled,
    previewHarness,
    effectiveAgentId,
    sandboxCatalog,
    sandboxEffortLevels,
    pickerEdits,
    projectVisit,
    setPickedModel,
    agentControls,
    serverMapsCatalogDefault,
    sandboxModels.data?.default_model,
    serverDefaultModel,
  ]);
  useEffect(() => {
    if (!sandboxInferenceConfigured || sandboxModels.data?.status !== "ready") return;
    const rows = sandboxCatalog ?? [];
    if (
      pickedModel &&
      !isCatalogModelAvailable(rows, agentControls, selectionHarness, pickedModel)
    ) {
      const mappedTarget = mappedModelForHarness(agentControls, selectionHarness, pickedModel);
      if (mappedTarget && mappedTarget !== pickedModel) {
        setPickedEffort("");
        return;
      }
      setPickedModel("");
      setPickedEffort("");
    }
  }, [
    sandboxInferenceConfigured,
    sandboxModels.data?.configuration_revision,
    sandboxModels.data?.status,
    sandboxCatalog,
    pickedModel,
    setPickedModel,
    agentControls,
    selectionHarness,
  ]);
  // Smart Routing is remembered per harness alongside the mode/model
  // knobs, in its own effect because eligibility depends on the server flag
  // (which resolves after mount — this must reseed when it lands). A stored
  // "on" on a server without routing resolves to Default, so the create sends
  // no override. Nothing stored → leave the current value alone, so a restored
  // landing draft isn't downgraded.
  // Keyed on the agent too (not just the harness) so it re-runs after the
  // agent-change reset above, which clears routing for every agent switch —
  // including one between two agents on the same harness. Fully-auto owns the
  // switch itself (the router always routes), so it's left alone.
  useEffect(() => {
    if (!selectedNativeHarness || autoRoutingSelected) return;
    // A project visit's model / effort / routing are resolve-owned; the
    // remembered routing must not re-enter and clear a seeded model.
    if (projectVisit) return;
    const storedRouting =
      (pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === selectedNativeHarness
        ? pickerEdits.options.routing
        : undefined) ?? readHarnessOptions(selectedNativeHarness).routing;
    if (storedRouting === undefined) return;
    setCostControlMode(smartRoutingEligible && storedRouting === "on" ? "on" : null);
  }, [
    selectedNativeHarness,
    smartRoutingEligible,
    effectiveAgentId,
    autoRoutingSelected,
    projectVisit,
    setCostControlMode,
    pickerEdits,
  ]);
  // Top-level Smart Routing pins permissions to Default (no override sent), so
  // entering it resets the mode rather than restoring one: nothing is remembered
  // for the sentinel, and a value left over from a previously selected native
  // harness must not ride along into the router's pick. The bundle-agent flavor
  // is untouched — its create call (claude-sdk) carries no permission field, and
  // resetting would clobber the mode of whatever native harness comes next.
  useEffect(() => {
    if (pickedHarness !== AUTO_NATIVE_HARNESS_ID) return;
    setPermissionMode(CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE);
  }, [pickedHarness]);
  // Native harnesses receive skill invocations as plain text for their CLI to interpret.
  const isNativeTerminalAgent = isNativeCodingAgent(selectedAgent);
  const selectedAgentUnconfigured = harnessUnconfiguredOnHost(
    selectedAgent?.harness,
    harnessWarningHost,
  );
  // What Create session in a full screen space's menu sends: the composer's own text, which
  // full screen hides, however it got there (typed, a prompt link, or the space). The menu
  // shows it unless that same menu already shows the same text as one its space wrote.
  const spaceWrittenReview = useSpaceRailRequest((state) => state.createSessionReview);
  const spaceReviewShownFor = useSpaceRailRequest((state) => state.createSessionReviewShownFor);
  const spaceCreateDraft = message.trim();
  const spaceCreateDraftShown =
    spaceCreateDraft !== "" &&
    !(
      spaceWrittenReview !== null &&
      spaceReviewShownFor === spaceWrittenReview.spaceId &&
      spaceWrittenReview.prompt.trim() === spaceCreateDraft
    );
  // New session only warns about a harness the host can't run (the host re-checks at launch),
  // but a full screen space's menu hides that warning: there Create session waits for one the
  // host can run, and says why.
  const spaceCreateHarnessBlocker =
    selectedAgentUnconfigured &&
    harnessWarningHost != null &&
    !harnessReadinessOnHost(selectedAgent?.harness, harnessWarningHost).selectable
      ? harnessWarningMessage(
          selectedAgent?.display_name,
          harnessWarningHost.name,
          harnessUnavailableReasonOnHost(selectedAgent?.harness, harnessWarningHost),
          selectedAgent?.harness,
        )
      : null;
  // Smart Routing routes between native Claude Code and Codex, so both wrapper
  // agents must be registered and both CLIs ready on the target host — a router
  // with one arm is just that arm. The Claude wrapper is the placeholder the
  // create binds; the server rebinds to whichever the router picks.
  const smartRoutingWrappers = useMemo(() => {
    const byHarness = (harness: string) =>
      harnessEntries.find((a) => nativeCodingAgentForAvailableAgent(a)?.harness === harness);
    return {
      claude: byHarness("claude-native"),
      codex: byHarness("codex-native"),
    };
  }, [harnessEntries]);
  // Why Smart Routing can't be offered right now, or null when it can. The
  // notice below quotes this, so "unavailable" is never reported as the wrong
  // cause (a server with routing off is not a host missing a CLI).
  const smartRoutingUnavailableCause = useMemo(
    (): SmartRoutingUnavailableCause | null =>
      smartRoutingUnavailableReason({
        routingEnabled: smartRoutingEnabled,
        wrappersRegistered:
          smartRoutingWrappers.claude != null && smartRoutingWrappers.codex != null,
        unreadyHarnesses: SMART_ROUTING_ARMS.filter((harness) =>
          harnessUnconfiguredOnHost(harness, harnessWarningHost),
        ),
        // Picking the harness is the external router's job alone, so the row
        // needs it configured AND both families on the gateway its apply layer
        // rewrites through. The built-in judge routes a model inside one
        // harness and can't stand in here.
        externalRoutingAvailable: externalRoutingConfigured,
        notGatewayBackedHarnesses: SMART_ROUTING_ARMS.filter(
          (harness) => !hostBacksHarnessWithGateway(harnessWarningHost, harness),
        ),
      }),
    [smartRoutingEnabled, smartRoutingWrappers, harnessWarningHost, externalRoutingConfigured],
  );
  // The curated menu has no Smart Routing row, so a remembered pick of it has
  // nothing behind it either.
  const smartRoutingCuratedAway = curation.restrictToAgentNames.size > 0;
  const smartRoutingHarnessAvailable =
    smartRoutingUnavailableCause === null && !smartRoutingCuratedAway;
  // The fully-auto brain needs SOME router able to answer for both model
  // families — the router may land the session's work on either, and an arm the
  // external router can't reach (off the workspace Unity Gateway) is only a loss
  // when the built-in judge can't cover it either. The judge picks the bundle
  // brain's harness as well as its model, so unlike the native-pane row above
  // this surface stays on a judge-only deployment. Source availability ONLY:
  // the bundle brain routes across SDK harnesses, so the native wrappers/CLIs
  // are deliberately not required here. Gates the OPTIONS map only — membership
  // checks and the summary label for an existing pick keep reading
  // `brainHarnessLabelsAll`.
  // Whether we know enough to judge availability: before the agent list, the
  // server flags, and the target (host or sandbox) land, "unavailable" only
  // means "not loaded yet". The target matters as much as the rest — with no
  // host resolved the arms read as ready, so judging early would report the
  // auto-selected host's own arms as a loss the user caused.
  const smartRoutingAvailabilityKnown =
    agents !== undefined &&
    info !== "loading" &&
    !hostsLoading &&
    (sandboxSelected || selectedHost !== undefined || allHosts.length === 0);
  // A restored (or newly unsupported) Smart Routing pick with no row behind it —
  // routing disabled server-side, or either native arm missing on this host —
  // would strand a "Smart Routing" chip the user can't switch away from. Drop
  // back to the default pick, as if nothing had been stored; the stored value
  // stays put, since the arm may come back.
  // Silently swapping a pick the user just made reads as the UI forgetting it,
  // so a loss of availability *while the landing is open* (a host switch) is
  // announced in the harness-readiness slot. A pick restored from localStorage
  // onto a host that never had routing is dropped quietly: the user did nothing
  // to lose it, and the row they'd be told about isn't in the picker either.
  const [smartRoutingDropped, setSmartRoutingDropped] =
    useState<SmartRoutingUnavailableCause | null>(null);
  const routingWasAvailable = useRef(false);
  useEffect(() => {
    if (!smartRoutingAvailabilityKnown) return;
    const wasAvailable = routingWasAvailable.current;
    routingWasAvailable.current = smartRoutingHarnessAvailable;
    if (!smartRoutingHarnessSelected || smartRoutingHarnessAvailable) return;
    setPickedHarness(null);
    _setCostControlMode(null);
    // The placeholder wrapper was picked only to carry Smart Routing; under
    // curation the configured default decides instead of that leftover.
    if (smartRoutingCuratedAway) setPickedAgentId(null);
    if (wasAvailable && smartRoutingUnavailableCause !== null) {
      setSmartRoutingDropped(smartRoutingUnavailableCause);
    }
  }, [
    smartRoutingHarnessSelected,
    smartRoutingAvailabilityKnown,
    smartRoutingHarnessAvailable,
    smartRoutingUnavailableCause,
    smartRoutingCuratedAway,
  ]);
  // Routing came back (host switched again, or the missing arm installed) —
  // there is nothing left to explain. An explicit pick clears it too, from the
  // pick handlers (a state-derived clear would race the drop's own re-render).
  useEffect(() => {
    if (smartRoutingHarnessAvailable) setSmartRoutingDropped(null);
  }, [smartRoutingHarnessAvailable]);
  // Same degrade for the bundle-agent flavor: a remembered fully-auto brain pick
  // on Polly / Debby has no row behind it once the server switches routing off,
  // so the harness select would show a blank value with no way back while the
  // create still sent harness_override "auto". Quiet, like the top-level flavor —
  // the user did nothing this visit to lose it, and the stored pick stays put in
  // case routing returns.
  useEffect(() => {
    if (info === "loading" || smartRoutingEnabled) return;
    if (pickedHarness !== AUTO_HARNESS_ID) return;
    setPickedHarness(null);
    _setCostControlMode(null);
  }, [info, smartRoutingEnabled, pickedHarness]);
  // Leading whitespace is never meaningful in a path, but a trailing space is
  // mid-typing, so the value the picker and the create call read only trims the
  // front. `workspaceTrimmed` stays for the presence/equality checks that want
  // whitespace-only input to read as empty.
  const workspaceValue = workspace.trimStart();
  // Curation replaced the remembered agent: re-seed brain and cost control
  // from the agent that runs.
  useEffect(() => {
    if (!curationRejectedTheRememberedPick || effectiveAgentId === null) return;
    const remembered = readLastHarness(effectiveAgentId);
    // Top-level Smart Routing has no curated row either, so its sentinel is no
    // more adopted here than it is restored above.
    const inherited = remembered === AUTO_NATIVE_HARNESS_ID ? null : remembered;
    setPickedHarness(inherited);
    _setCostControlMode(isAutoHarness(inherited) ? "on" : null);
  }, [curationRejectedTheRememberedPick, effectiveAgentId]);
  // Project blocklist replaced the remembered agent: clear stale overrides so
  // the fallback agent does not inherit a blocked agent's harness or model.
  useEffect(() => {
    if (!blocklistRejectedTheRememberedPick) return;
    setPickedAgentId(effectiveAgentId);
    const remembered = effectiveAgentId !== null ? readLastHarness(effectiveAgentId) : null;
    const inherited = remembered === AUTO_NATIVE_HARNESS_ID ? null : remembered;
    setPickedHarness(inherited);
    _setPickedModel("");
    setPickedEffort("");
    setPickedSpeed("");
  }, [blocklistRejectedTheRememberedPick, effectiveAgentId]);
  const workspaceTrimmed = workspace.trim();
  const workspaceValid = isValidWorkspace(workspace);
  const isCloudHost =
    sandboxSelected || (selectedHost?.name?.toLowerCase().includes("cloud") ?? false);

  // Only register loaded owned sessions on the selected host with a working
  // tree for live directory-conflict checks.
  const conflictCandidates = useMemo(
    () =>
      (directorySessions ?? []).filter(
        (s) => s.host_id === selectedHostId && effectiveWorktree(s) != null,
      ),
    [directorySessions, selectedHostId],
  );
  const runnerHealth = useRunnerHealthRegistration(conflictCandidates);
  // Count of live agents per normalized directory on this host. The file
  // browser uses this to warn when you navigate into an occupied directory.
  const occupancyByDir = useMemo(() => {
    const counts = new Map<string, number>();
    for (const s of conflictCandidates) {
      const dir = effectiveWorktree(s);
      if (dir == null || runnerHealth.get(s.id) !== true) continue;
      const normalized = normalizeWorkspacePath(dir);
      if (normalized === null) continue;
      counts.set(normalized, (counts.get(normalized) ?? 0) + 1);
    }
    return counts;
  }, [conflictCandidates, runnerHealth]);

  // Git worktrees are listed from the repository the branch comes from: when
  // the picked directory is the project's entry, its registered checkout (the
  // source the server branches from); otherwise the picked directory itself.
  // A non-project visit, or an entry without a checkout, keeps the picked path.
  const worktreeRepoPath = useMemo(() => {
    const normalized = normalizeWorkspacePath(workspaceValue);
    if (configProjectId === null || projectHostRoots === undefined || normalized === null) {
      return workspaceValue;
    }
    const root = projectHostRoots.roots.find(
      (item) =>
        item.host_id === selectedHostId && normalizeWorkspacePath(item.workspace) === normalized,
    );
    return root?.source === "entry" && root.checkout ? root.checkout : workspaceValue;
  }, [configProjectId, projectHostRoots, selectedHostId, workspaceValue]);

  // Existing git worktrees of that repository, for the worktree picker.
  // Skipped for sandbox sessions (server-managed) and when no directory is
  // picked. A non-git path resolves to [].
  const worktreesEnabled = !sandboxSelected && selectedHostId !== null && workspaceTrimmed !== "";
  const {
    data: hostWorktrees,
    isLoading: hostWorktreesLoading,
    isPlaceholderData: hostWorktreesArePlaceholder,
  } = useHostWorktrees(
    worktreesEnabled ? selectedHostId : null,
    worktreesEnabled ? worktreeRepoPath : null,
  );
  const verifiedGitWorktrees = useVerifiedGitWorktrees({
    hostId: selectedHostId,
    requestedPath: worktreesEnabled ? worktreeRepoPath : null,
    worktrees: hostWorktrees,
    resolved: !hostWorktreesArePlaceholder && hostWorktrees !== undefined,
  });
  const workspaceIsGit = verifiedGitWorktrees.length > 0;
  const workspaceIsNonGit =
    worktreesEnabled && !hostWorktreesArePlaceholder && hostWorktrees?.length === 0;

  // Discard worktree choices only after the current directory is confirmed non-Git.
  useEffect(() => {
    if (!workspaceIsNonGit) return;
    setBranchName("");
    setAutoSeededBranch("");
    worktreeSeededForRef.current = null;
    setWorktreePopoverOpen(false);
  }, [workspaceIsNonGit]);
  // Linked worktrees (exclude the main work tree — "starting in the main
  // repo" is just picking that directory, not selecting a worktree).
  const linkedWorktrees = useMemo(
    () => verifiedGitWorktrees.filter((worktree) => !worktree.is_main),
    [verifiedGitWorktrees],
  );
  const mainWorktree = useMemo(
    () => verifiedGitWorktrees.find((worktree) => worktree.is_main) ?? null,
    [verifiedGitWorktrees],
  );
  // The worktree the picked directory currently points at, if any. Set when
  // the user navigated the picker straight into a worktree folder, or clicked
  // one in the list below.
  const currentWorktree = useMemo(
    () => matchWorktree(verifiedGitWorktrees, workspaceValue),
    [verifiedGitWorktrees, workspaceValue],
  );
  const activeWorktree = currentWorktree?.is_main ? null : currentWorktree;
  // An empty New field means the selected workspace itself is authoritative.
  // A non-empty field is exclusively a request to create a new worktree.
  const startInExistingWorktree =
    workspaceIsGit &&
    activeWorktree !== null &&
    activeWorktree.branch !== null &&
    branchName.trim() === "";
  // A new, isolated worktree is created only when a branch is named and the
  // workspace isn't already sitting on that existing worktree.
  const shouldCreateWorktree =
    workspaceIsGit && branchName.trim() !== "" && !startInExistingWorktree;
  // While a real project's collaboration read is in flight, an untouched base
  // would seed from the user-global default and Submit would send it
  // explicitly — forking from the wrong branch before the code repository's
  // default branch is known. Hold Submit until that read settles; an explicit
  // edit (including a cleared field) is never held, and an error falls through
  // the seed chain to the user-global default, then blank.
  const projectBaseBranchPending =
    configProjectId !== null &&
    projectBaseBranch === null &&
    shouldCreateWorktree &&
    !baseBranchEdited &&
    projectCollaborationPending;
  const { state: composerContextState, setState: setComposerContextState } = useComposerContext({
    workingDirectoryGitState: workspaceIsNonGit ? "not_git" : workspaceIsGit ? "git" : "unknown",
  });
  useEffect(() => {
    setComposerContextState({
      workingDirectory:
        workspaceTrimmed === "" ? { kind: "unset" } : { kind: "selected", path: workspaceTrimmed },
      worktree: startInExistingWorktree
        ? {
            kind: "existing",
            path: activeWorktree!.path,
            branch: activeWorktree!.branch!,
          }
        : shouldCreateWorktree
          ? {
              kind: "new",
              branchName: branchName.trim(),
              baseBranch: baseBranch.trim() || null,
            }
          : { kind: "none" },
    });
  }, [
    activeWorktree,
    baseBranch,
    branchName,
    setComposerContextState,
    shouldCreateWorktree,
    startInExistingWorktree,
    workspaceTrimmed,
  ]);
  const worktreeVerificationPending =
    worktreesEnabled &&
    !workspaceIsNonGit &&
    !workspaceIsGit &&
    (hostWorktreesArePlaceholder || hostWorktrees === undefined);
  // Auto-fill the base branch when a new-worktree branch is named, but only
  // until the user touches the base field — then their choice (including a
  // cleared field) stands. Clearing the branch name (so the base field goes
  // away) re-arms the auto-fill, so naming a branch again starts fresh from the
  // Nested agents use the selected checkout's branch. Other sessions use
  // the project or repository default, then the user-global preference.
  useEffect(() => {
    if (!shouldCreateWorktree) {
      if (worktreeVerificationPending && branchName.trim() !== "") return;
      // No base field shown: reset so the next named branch re-seeds cleanly.
      setBaseBranchEdited(false);
      _setBaseBranch("");
      return;
    }
    if (!baseBranchEdited) {
      _setBaseBranch(
        siblingSourceId
          ? (currentWorktree?.branch ?? "")
          : (projectBaseBranch ?? projectCodeDefaultBranch ?? readDefaultBaseBranch() ?? ""),
      );
    }
  }, [
    shouldCreateWorktree,
    worktreeVerificationPending,
    branchName,
    baseBranchEdited,
    projectBaseBranch,
    projectCodeDefaultBranch,
    siblingSourceId,
    currentWorktree?.branch,
  ]);
  // Existing worktrees stay visible while a new branch name is drafted. The
  // two actions are deliberately separate: radio selection binds an existing
  // worktree; the text field requests a new one.
  // Project prefill: seed host / workspace from roots. The agent / model /
  // effort seed comes from the calling-defaults effect below once the host is
  // known. An opt-in worktree is generated by the dedicated effect below once
  // the workspace is in place.
  useEffect(() => {
    if (prefill.project !== projectParam || prefillDone(prefill)) return;
    if (prefillConfig?.hostId === SANDBOX_HOST_CHOICE && info === "loading") return;
    const step = projectPrefillStep(prefill, {
      hosts,
      sandboxSelected,
      managedSandboxesEnabled,
      selectedHostId,
      config: prefillConfig,
      roots: configProjectId === null ? null : projectHostRoots,
    });
    if (step === null) return;
    const { writes } = step;
    if (writes.selectSandbox) {
      setSandboxSelected(true);
      // A stored provider the server no longer offers falls back to the default.
      const storedProvider = writes.sandboxProvider;
      setSandboxProvider(
        storedProvider !== undefined && sandboxProviderRows.includes(storedProvider)
          ? storedProvider
          : defaultSandboxProvider(),
      );
    }
    if (writes.sandboxRepos !== undefined) {
      setSandboxRepoSelections(writes.sandboxRepos);
    }
    if (writes.hostId !== undefined) setSelectedHostId((cur) => cur ?? writes.hostId!);
    if (writes.workspace !== undefined) {
      setWorkspace((cur) => {
        if (cur !== "") return cur;
        workspaceFromConfigRef.current = true;
        return writes.workspace!;
      });
    }
    setPrefill(step.state);
  }, [
    prefill,
    projectParam,
    hosts,
    sandboxSelected,
    managedSandboxesEnabled,
    info,
    selectedHostId,
    prefillConfig,
    configProjectId,
    projectHostRoots,
    defaultSandboxProvider,
    sandboxProviderRows,
  ]);

  const projectBlockedKey = useMemo(
    () => [...projectBlockedIds].sort().join(","),
    [projectBlockedIds],
  );
  const agentControlsSeedKey = useMemo(
    () => JSON.stringify(agentControls?.agents ?? null),
    [agentControls?.agents],
  );
  // Calling-defaults seed (K8): once project + host are known, resolve the
  // agent / model / effort through the server chain and seed the untouched
  // pickers. A touched pick survives a host switch only while the new host
  // still offers it (D28/D30); otherwise the resolved value replaces it with
  // a notice. Re-runs per (project, host, agent-pick generation, model rules).
  useEffect(() => {
    if (projectParam !== "" && configProjectId === null) return;
    // A sandbox has no concrete host; the project's legacy / master layers
    // still seed its agent, model and effort (a hostless resolve).
    const seedHostId = sandboxSelected ? null : selectedHostId;
    if (seedHostId === null && !sandboxSelected) return;
    const seedProjectId = configProjectId ?? "";
    if (!seedProjectId && effectiveAgentId === null) return;
    const seedProvider = seedHostId === null ? effectiveSandboxProvider : null;
    const seedKey = `${seedProjectId}|${seedHostId ?? "sandbox"}|${seedProvider ?? ""}|${agentPickGenerationRef.current}|${projectBlockedKey}|${agentControlsSeedKey}`;
    if (callingSeedAppliedRef.current === seedKey) return;
    let active = true;
    let settled = false;
    // Claim the key before the fetch: a failure leaves today's generic
    // defaults in place instead of retrying on every render.
    callingSeedAppliedRef.current = seedKey;
    const seedHost =
      seedHostId === null ? null : (allHosts.find((host) => host.host_id === seedHostId) ?? null);
    const { enabled: carryEnabled, carry } =
      seedHostId === null
        ? { enabled: false, carry: null }
        : seedProjectId
          ? callingLastContext(seedProjectId, seedHostId)
          : { enabled: false, carry: null };
    // The picks the seed is computed from: an apply only overwrites a field
    // that still holds this value, so a pick made while the fetch was in
    // flight survives (the touched rules already ran inside the seed).
    const seedFromModel = pickedModel;
    const seedFromEffort = pickedEffort;
    const seedFromSpeed = pickedSpeed;
    const seedFromApprovalMode = approvalMode;
    const seedFromClaudeMode = permissionMode;
    const seedFromAgySkipMode = agySkipMode;
    const seedFromPermission =
      selectionHarness === "codex" || selectionHarness === "codex-native"
        ? approvalMode
        : permissionMode;
    void resolveCallingSeed({
      projectId: seedProjectId,
      hostId: seedHostId,
      // A hostless target launches on this provider, so Default is resolved
      // against its catalog rather than the host's.
      sandboxProvider: seedProvider,
      hostLabel:
        seedHostId === null
          ? seedProvider !== null
            ? sandboxOptionLabel(seedProvider)
            : sandboxLabel
          : (seedHost?.name ?? seedHostId),
      current: {
        agentId: effectiveAgentId,
        model: seedFromModel,
        effort: seedFromEffort,
        speed: seedFromSpeed,
        permission: seedFromPermission,
      },
      touched: {
        agent: agentTouchedRef.current,
        model: modelTouchedRef.current,
        effort: effortTouchedRef.current,
        speed: speedTouched,
        permission: permissionTouched,
      },
      preserveAgent: !seedProjectId,
      harnessOverride: sdkHarness,
      carryEnabled,
      carry,
      agentControls,
      isAgentUsable: (agentId) => {
        if (projectBlockedIds.has(agentId)) return false;
        const entry = agentList.find((candidate) => candidate.id === agentId);
        if (!entry) return false;
        const harness = nativeCodingAgentForAvailableAgent(entry)?.harness ?? entry.harness ?? null;
        return harness === null || !harnessUnconfiguredOnHost(harness, seedHost);
      },
      agentLabel: (agentId) => {
        if (agentId === null) return "the default agent";
        const entry = agentList.find((candidate) => candidate.id === agentId);
        return entry?.display_name ?? agentId;
      },
    }).then(
      (seed) => {
        settled = true;
        // A newer seed (host switch or agent pick) claimed the key meanwhile.
        if (!active || callingSeedAppliedRef.current !== seedKey) return;
        setCallingAgentDefault({
          key: seedKey,
          agentId: seed.agentId,
          harness: seed.harness,
          model: seed.serverDefaultModel ?? null,
        });
        setCallingSeedProblems(seed.problems);
        setCallingSeedNotices(seed.notices);
        const seedHarness = seed.harness ?? selectionHarness;
        if (seedProjectId) setCallingSeedAgentId(seed.agentId);
        if (seedProjectId && seed.agentId !== effectiveAgentId) {
          setPickedAgentId(seed.agentId);
          if (seed.agentId !== null) setPickedHarness(readLastHarness(seed.agentId));
        }
        // A pick committed while the resolve was in flight outranks the seed.
        if (
          seedHostId === null &&
          seed.model &&
          !modelTouchedRef.current &&
          mappedModelForHarness(agentControls, seedHarness, seed.model) !== seed.model
        ) {
          // Keep the hostless source model while the sandbox catalog settles.
          sandboxCallingModelSeedRef.current = {
            key: seedKey,
            harness: seedHarness ?? null,
            model: seed.model,
          };
        } else {
          sandboxCallingModelSeedRef.current = null;
        }
        _setPickedModel((current) => (current === seedFromModel ? (seed.model ?? "") : current));
        setPickedEffort((current) => (current === seedFromEffort ? (seed.effort ?? "") : current));
        if (seedProjectId || seed.speed) {
          if (seed.speed && seedHarness) {
            callingSpeedSeedRef.current = {
              key: seedKey,
              harness: seedHarness,
              speed: seed.speed,
            };
          }
          setPickedSpeed((current) => (current === seedFromSpeed ? (seed.speed ?? "") : current));
        }
        if (!permissionTouched && seed.permission && seedHarness) {
          callingPermissionSeedRef.current = {
            key: seedKey,
            harness: seedHarness,
            mode: seed.permission,
          };
          if (seedHarness === "codex" || seedHarness === "codex-native") {
            setApprovalMode((current) =>
              current === seedFromApprovalMode ? seed.permission! : current,
            );
          } else if (["antigravity-native", "pi", "pi-native"].includes(seedHarness)) {
            setAgySkipMode((current) =>
              current === seedFromAgySkipMode
                ? (normalizeAgyPermissionTier(seed.permission) ?? current)
                : current,
            );
          } else if (seedHarness === "claude-sdk" || seedHarness === "claude-native") {
            setPermissionMode((current) =>
              current === seedFromClaudeMode ? seed.permission! : current,
            );
          }
        }
        // A routed session never pins a model, so a seeded model clears it.
        if (seedProjectId && seed.model !== null) setCostControlMode(null);
      },
      () => {
        settled = true;
        // Resolve failure keeps today's generic / remembered defaults.
      },
    );
    return () => {
      active = false;
      if (!settled && callingSeedAppliedRef.current === seedKey) {
        callingSeedAppliedRef.current = null;
      }
    };
    // Reads the live picks at resolve time; only host / project / agent picks
    // start a new seed (the applied key guards the rest).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    projectParam,
    configProjectId,
    selectedHostId,
    sandboxSelected,
    effectiveSandboxProvider,
    effectiveAgentId,
    projectBlockedKey,
    agentControlsSeedKey,
  ]);

  // While a project's config is still loading, the last cached picker snapshot
  // (this user × project) previews its model so the composer doesn't flash
  // "Models unavailable"; the resolve seed replaces it once the host is known.
  const cachedPreviewModel =
    prefillConfig === undefined &&
    cachedPickerOptions !== null &&
    cachedPickerOptions.model !== "" &&
    cachedPickerOptions.agent.id === effectiveAgentId
      ? cachedPickerOptions.model
      : null;
  useEffect(() => {
    if (cachedPreviewModel === null) return;
    _setPickedModel((current) => (current === "" ? cachedPreviewModel : current));
  }, [cachedPreviewModel]);

  const alwaysUseWorktree = useAlwaysUseWorktree();
  // Nested agents reuse their source checkout unless a new worktree is explicitly chosen.
  const defaultUseWorktree =
    !siblingSourceId && (prefillConfig?.useWorktree ?? alwaysUseWorktree) === true;
  // Seed a fresh worktree branch once the workspace settles, from the effective
  // default (project `use_worktree` wins, else the user-global setting).
  // Ref-guarded to fire once per workspace and only into an empty branch.
  useEffect(() => {
    if (prefill.project !== projectParam || !prefillDone(prefill)) return;
    if (!defaultUseWorktree) return;
    if (sandboxSelected || selectedHostId === null || workspaceValue === "") return;
    if (branchName !== "" || activeWorktree !== null) return;
    if (worktreeSeededForRef.current === workspaceValue) return;
    // Need the git-ness probe for the CURRENT workspace resolved (not the
    // anti-flicker placeholder from a previous path).
    if (hostWorktreesArePlaceholder || hostWorktrees === undefined) return;
    if (!workspaceIsGit) return;
    worktreeSeededForRef.current = workspaceValue;
    if (hostWorktrees.some((w) => w.is_main)) setAutoSeededBranch(generateBranchName());
  }, [
    defaultUseWorktree,
    prefill,
    projectParam,
    sandboxSelected,
    selectedHostId,
    workspaceValue,
    branchName,
    activeWorktree,
    hostWorktrees,
    hostWorktreesArePlaceholder,
    workspaceIsGit,
    generateBranchName,
  ]);

  // Retract our own auto-seeded branch when the effective default is now off
  // (the seed effect only fills, never clears) — e.g. after flipping the global
  // default off in Settings. Only clears while the field still holds OUR seed.
  useEffect(() => {
    if (autoSeededBranch === "" || branchName !== autoSeededBranch) return;
    if (defaultUseWorktree) return;
    setBranchName("");
    setAutoSeededBranch("");
    // Re-arm the seed guard so flipping the default back on can seed again.
    worktreeSeededForRef.current = null;
  }, [defaultUseWorktree, branchName, autoSeededBranch]);

  // Keep provider changes and unfinished URL edits from silently dropping repositories.
  const sandboxRepoOverCap = sandboxRepoSelections.length > maxSandboxRepos;
  const sandboxRepoPending = pendingRepoUrl.trim() !== "";
  const sandboxBranchesValid = sandboxRepoSelections.every((repo) =>
    isValidSandboxBranch(repo.branch),
  );
  const sandboxWorkspaceLengthsValid = sandboxRepoSelections.every((repo) =>
    isValidSandboxWorkspaceLength(repo.url, repo.branch),
  );
  const sandboxRepoValid =
    sandboxRepoSelections.every((repo) => isValidSandboxRepoUrl(repo.url)) &&
    sandboxBranchesValid &&
    sandboxWorkspaceLengthsValid &&
    !sandboxRepoOverCap &&
    !sandboxRepoPending;

  const skillsHarness = autoRoutingSelected
    ? null
    : (selectedNativeHarness ?? pickedHarness ?? selectedAgent?.harness ?? null);
  // Native prompts stay plain text; SDK skill invocations require the sandbox's catalog.
  const arcletSkills =
    sandboxSelected && effectiveSandboxProvider === "arclet" && isNativeTerminalAgent;
  function getSkillsHost() {
    if (!sandboxSelected) return selectedHost;
    if (arcletSkills) return findConnectedArcaHost(allHosts, readArcaHostId());
    return undefined;
  }
  const skillsHost = getSkillsHost();
  const skillsHostId = sandboxSelected ? skillsHost?.host_id : selectedHostId;
  const skillsPath = sandboxSelected ? "~" : workspaceTrimmed;
  function getSkillsUnavailableMessage() {
    if (sandboxSelected && !arcletSkills) {
      return "Host skills will be available after the sandbox starts.";
    }
    if (selectedAgent?.id === PENDING_AGENT_ID) {
      return "Skills will be available after this session starts.";
    }
    if (!skillsHostId) {
      if (arcletSkills) return "Connect your Arca to discover skills before the sandbox starts.";
      return "Choose a host to discover skills.";
    }
    if (!sandboxSelected && skillsHost?.status !== "online") {
      return "Skills unavailable while the host is offline.";
    }
    if (!sandboxSelected && !workspaceValid) {
      return "Choose a working directory to discover skills.";
    }
    if (!skillsHarness) return "Choose a harness to discover host skills.";
    return undefined;
  }
  const skillsUnavailableMessage = getSkillsUnavailableMessage();
  const canDiscoverHostSkills = skillsUnavailableMessage === undefined;
  const {
    skills: hostSkills,
    skillsWarnings,
    skillsStatus,
    refetch: refreshSkills,
  } = useSkills({
    target:
      skillsHostId && skillsHarness && skillsPath
        ? {
            hostId: skillsHostId,
            harness: skillsHarness,
            path: skillsPath,
            agentId: selectedAgent?.id,
          }
        : null,
    enabled: canDiscoverHostSkills,
    allowPending: true,
    starting: (!sandboxSelected || arcletSkills) && (hostsLoading || agentsLoading),
  });
  const workflowsEnabled = isFeatureEnabled(info, "workflows");
  const availableSkills = useMemo(
    () =>
      filterWorkflowSkills(
        skillsStatus === "ready" ? hostSkills : (selectedAgent?.skills ?? []),
        workflowsEnabled,
      ),
    [skillsStatus, hostSkills, selectedAgent?.skills, workflowsEnabled],
  );

  // Pre-session suggestions contain skills; built-ins such as /model need a live session.
  const [inputFocused, setInputFocused] = useState(false);
  const skillPrefix = skillInvocationPrefix(skillsHarness);
  const canStartWorkflow = offersWorkflow(availableSkills);
  const savedWorkflows = useSavedWorkflows({ enabled: canStartWorkflow, includeShared: true });
  const [workflowDialogOpen, setWorkflowDialogOpen] = useState(false);
  // Run a workflow starts from the draft, or from text typed in the saved-workflow search.
  const [workflowDialogDescription, setWorkflowDialogDescription] = useState<string | null>(null);
  const [savedWorkflowToRun, setSavedWorkflowToRun] = useState<SavedWorkflow | null>(null);
  const openWorkflowDialog = (description?: string, savedWorkflow: SavedWorkflow | null = null) => {
    setWorkflowDialogDescription(description || null);
    setSavedWorkflowToRun(savedWorkflow);
    setWorkflowDialogOpen(true);
  };
  // A workflow from the dialog becomes the first message, then starts the session.
  const [workflowToSend, setWorkflowToSend] = useState<string | null>(null);
  const skillCommands = useMemo(
    () =>
      Object.fromEntries(
        availableSkills.map((skill) => [
          `${skillPrefix}${skill.name}`,
          skillMenuDescription(skill),
        ]),
      ),
    [availableSkills, skillPrefix],
  );
  const skillLabels = useMemo(
    () => skillDisplayNames(availableSkills, skillPrefix),
    [availableSkills, skillPrefix],
  );
  // Insert the selected skill at the caret while preserving surrounding text.
  function applySlashSelection(cmd: string) {
    setMessage(slashCompletion.complete(cmd).text);
  }
  const slashCompletion = useSlashCompletion({
    text: message,
    commands: skillCommands,
    skills: skillCommands,
    labels: skillLabels,
    textareaRef,
    prefix: skillPrefix,
    status: skillsStatus,
    mobile: isMobileViewport,
    mobileEnterCompletes: true,
    escapeClearsOnlyWithContent: false,
    allowOpen: inputFocused,
    onSelect: applySlashSelection,
    clearText: () => setMessage(""),
  });
  const pendingSkillCompletion = slashCompletion.pendingCompletion;

  // Always-visible skill pills for the allowlisted orchestrators, fed by
  // the same bundled-skills list as the "/" menu.
  const pillSkills =
    selectedAgent && SKILL_PILL_AGENTS.has(selectedAgent.name) ? selectedAgent.skills : [];

  // Pills only render over an empty draft, so there's never args to preserve.
  function applySkillPill(name: string) {
    setMessage(`/${name} `);
    textareaRef.current?.focus();
  }

  // ── "@"-file-mention browser (parity with the in-session composer) ────────
  // Only for native terminal agents on a real local host with an absolute
  // workspace. No session/runner exists yet, so the listing comes from the
  // host filesystem endpoint (absolute paths) rather than the session-scoped
  // workspace API; each tagged path is delivered as an "[Attached: …]" marker
  // prepended to the first message, which the runner reads from that workspace.
  const [mention, setMention] = useState<MentionState | null>(null);
  const mentionEnabled =
    isNativeTerminalAgent && !sandboxSelected && !!selectedHostId && workspaceValid;
  const { dir: mentionDir, filter: mentionFilter } = parseMentionToken(mention?.query ?? "");
  const workspaceRoot = workspaceValue.replace(/\/+$/, "");
  // Absolute dir to list = workspace root + the drilled sub-path.
  const mentionAbsDir =
    mentionEnabled && mention
      ? mentionDir
        ? `${workspaceRoot}/${mentionDir}`
        : workspaceRoot
      : null;
  const mentionFsQuery = useHostFilesystem(
    mentionEnabled && mention ? selectedHostId : null,
    mentionAbsDir,
  );
  // Map host entries (absolute paths) to workspace-relative WorkspaceFile rows,
  // then rank (folders-first, filtered, capped) via the shared helper.
  const mentionEntries: WorkspaceFile[] = useMemo(() => {
    if (!mentionEnabled || !mention) return [];
    // ``useHostFilesystem`` keeps the previous directory's rows as placeholder
    // data (no flicker on navigate). When the user drills into a folder a new
    // fetch starts but ``data`` still holds the *parent's* entries — ``isLoading``
    // is false, only ``isPlaceholderData`` is true. Returning those stale rows
    // here would show the parent's files while purporting to be inside the
    // child, so a click/Enter could attach the wrong entry. Suppress them until
    // the current directory's own listing arrives.
    if (mentionFsQuery.isPlaceholderData) return [];
    const rows = (mentionFsQuery.data?.entries ?? [])
      .filter((e) => e.type === "directory" || e.type === "file")
      .map((e): WorkspaceFile => ({
        path: e.path.startsWith(workspaceRoot)
          ? e.path.slice(workspaceRoot.length).replace(/^\/+/, "")
          : e.name,
        name: e.name,
        type: e.type === "directory" ? "directory" : "file",
        bytes: e.bytes,
        modified_at: e.modified_at,
      }));
    return rankMentionEntries(rows, mentionFilter);
  }, [
    mentionEnabled,
    mention,
    mentionFsQuery.data,
    mentionFsQuery.isPlaceholderData,
    mentionFilter,
    workspaceRoot,
  ]);
  // Other sessions are taggable for every agent (no session exists yet, so
  // there are no subagents to list).
  const sessionEntries = useSessionMentionEntries({
    mention,
    debouncedQuery: useDebouncedValue(mention?.query ?? "", MENTION_SEARCH_DEBOUNCE_MS),
    currentSessionId: null,
  });
  // Closed-but-loading window: don't let Enter send the half-typed "@dir/".
  // ``isPlaceholderData`` covers the drill-down window where react-query is
  // still serving the previous directory's rows (``isLoading`` stays false).
  const mentionListingPending =
    mentionEnabled &&
    mention != null &&
    (mentionFsQuery.isLoading || mentionFsQuery.isPlaceholderData);

  // Shared selection/chip/keyboard glue — see useMentionBrowser. Only the
  // host-filesystem source + token state above are launcher-specific.
  const {
    mentionIndex,
    mentionOpen,
    sessionMenu,
    mentionedItems,
    attachMention,
    openMentionDir,
    mentionedSessions,
    attachSession,
    attachPastedFiles,
    mentionedAttachments,
    dechipFile,
    mentionTokens,
    ownedChipTokens,
    resetMentions,
    noteTextChange: noteMentionTextChange,
    handleTokenBackspace,
    handleKeyDown: handleMentionKeyDown,
    dismiss: dismissMention,
  } = useMentionBrowser({
    mention,
    setMention,
    mentionEntries,
    sessionEntries,
    text: message,
    setText: setMessage,
    textareaRef,
    initialMentions:
      restoresDraftText || appendsToRestoredDraft ? restoredDraft?.mentions : undefined,
  });
  clearTaggedMentionsRef.current = resetMentions;
  // The draft snapshot is built above the hook; add the tags it owns.
  draftRef.current.mentions = { files: mentionedItems, sessions: mentionedSessions };
  attachPastedFilesRef.current = attachPastedFiles;
  chipTokensRef.current = ownedChipTokens;
  dechipFileRef.current = dechipFile;
  const skillCommandNames = useMemo(() => Object.keys(skillCommands), [skillCommands]);
  const taggedMentions = useMemo(
    () =>
      presentMentions(
        composerInlineMentions(
          { files: mentionedItems, sessions: mentionedSessions, attachments: mentionedAttachments },
          selectedAgent?.harness ?? null,
        ),
        [message],
      ),
    [mentionedItems, mentionedSessions, mentionedAttachments, selectedAgent?.harness, message],
  );
  const activeTokenIndex = tailCaret === null ? null : tokenAt(message, tailCaret, files);
  const highlight = useComposerHighlight({
    value: message,
    commandNames: skillCommandNames,
    enabled: files.length === 0,
    nativeShell: supportsNativeShellInput(skillsHarness) ? skillsHarness : null,
    classifyValue: sanitizeInitialPrompt(message),
    mentionTokens,
    textareaRef,
    textareaNode,
    attachments: { files, activeIndex: hoveredFileIndex ?? activeTokenIndex },
    sendContext: { mentions: taggedMentions },
  });
  // However the tag goes (an edit, Backspace over its token), its refusal goes with it.
  useEffect(() => {
    if (highlight.refusal === null && createError === SHELL_MENTION_REFUSAL) setCreateError(null);
  }, [highlight.refusal, createError]);

  const workspaceTarget = JSON.stringify([projectParam, selectedHostId, sandboxSelected]);
  const [workspaceReadyTarget, setWorkspaceReadyTarget] = useState<string | null>(null);
  const workspaceSettling = workspaceReadyTarget !== workspaceTarget;
  const worktreeDiscoveryPending =
    worktreesEnabled && (hostWorktreesLoading || hostWorktreesArePlaceholder);
  // What a session start waits for. Worktree discovery is left out: a host
  // whose `git worktree list` is slow must not hold the start, so it only
  // drives the chip's loading state and the worktree control.
  const workspaceStartLoading =
    !sandboxSelected &&
    (hostsLoading ||
      info === "loading" ||
      (projectParam !== "" &&
        (projectListLoading ||
          projectConfigLoading ||
          projectHostRootsLoading ||
          ((!prefillSettled || prefill.project !== projectParam) && !hostsError))) ||
      (workspaceSettling &&
        selectedHostId !== null &&
        workspaceTrimmed === "" &&
        ((configProjectId === null && autoSeedCandidate !== null) ||
          (needsHomeFallback && (homeListingLoading || homeListingIsPlaceholder)))));
  const workspaceDataLoading =
    workspaceStartLoading || (!sandboxSelected && workspaceSettling && worktreeDiscoveryPending);
  // Directory and worktree defaults settle independently of the model catalog.
  useEffect(() => {
    setWorkspaceReadyTarget(workspaceDataLoading ? null : workspaceTarget);
  }, [workspaceDataLoading, workspaceTarget]);
  const workspaceLoading = workspaceDataLoading || workspaceSettling;
  // A drafted branch needs the discovery result unless the repository is
  // already verified; the always-use-worktree default needs it to seed one.
  const worktreeRequestPending =
    worktreeDiscoveryPending && (branchName.trim() !== "" ? !workspaceIsGit : defaultUseWorktree);
  const worktreeHeader = composerWorktreeHeaderState({
    workspace: workspaceTrimmed,
    worktrees: hostWorktrees ?? [],
    worktreesResolved: !hostWorktreesArePlaceholder && hostWorktrees !== undefined,
    branchName,
    autoSeededBranch,
  });
  const workspacePreview = useMemo<NewChatWorkspacePreview | null>(
    () =>
      !sandboxSelected && selectedHostId !== null && workspaceValid
        ? {
            hostId: selectedHostId,
            workspace: workspaceTrimmed,
            repositoryLabel: worktreeHeader.repositoryLabel,
            branchLabel: worktreeHeader.branchLabel,
            branchDescription: worktreeHeader.branchDescription,
          }
        : null,
    [
      sandboxSelected,
      selectedHostId,
      workspaceValid,
      workspaceTrimmed,
      worktreeHeader.repositoryLabel,
      worktreeHeader.branchLabel,
      worktreeHeader.branchDescription,
    ],
  );
  const workspaceMetadataReady =
    !worktreesEnabled || (!hostWorktreesArePlaceholder && hostWorktrees !== undefined);
  useEffect(() => {
    if (!workspaceLoading && workspaceMetadataReady) {
      writeNewChatWorkspaceCache(pickerCacheKey, workspacePreview);
    }
  }, [pickerCacheKey, workspaceLoading, workspaceMetadataReady, workspacePreview]);
  const storedWorkspacePreview =
    workspaceLoading && configProjectId === null ? readNewChatWorkspaceCache(pickerCacheKey) : null;
  const cachedWorkspace =
    storedWorkspacePreview &&
    (selectedHostId === null || selectedHostId === storedWorkspacePreview.hostId) &&
    (workspaceTrimmed === "" || workspaceTrimmed === storedWorkspacePreview.workspace)
      ? storedWorkspacePreview
      : null;
  const visibleWorkspace = cachedWorkspace?.workspace ?? workspaceTrimmed;
  const visibleWorktreeHeader = cachedWorkspace ?? worktreeHeader;

  const mappedSelectionHarness = selectionHarness ?? previewHarness;
  const mappedSelectionTarget =
    sandboxSelected && pickedModel && !routingOn
      ? mappedModelForHarness(agentControls, mappedSelectionHarness, pickedModel)
      : null;
  const mappedSandboxTargetUnavailable =
    sandboxSelected &&
    !pickerLoading &&
    pickedModel !== "" &&
    mappedSelectionTarget !== null &&
    mappedSelectionTarget !== pickedModel &&
    (sandboxHasModelCatalog
      ? !isCatalogModelAvailable(
          pickerModelOptions,
          agentControls,
          mappedSelectionHarness,
          pickedModel,
        )
      : !sandboxModels.isLoading);
  const pickerSelectionError = mappedSandboxTargetUnavailable
    ? `Model "${mappedSelectionTarget}" (from mapping ${pickedModel} \u2192 ${mappedSelectionTarget}) is not offered by this sandbox provider.`
    : sandboxDefaultModelsEnabled &&
        !pickerLoading &&
        pickerEdits?.agentId === effectiveAgentId &&
        pickerEdits.harness === previewHarness &&
        pickerEdits.options.model &&
        !isCatalogModelAvailable(
          pickerModelOptions,
          agentControls,
          previewHarness,
          pickerEdits.options.model,
        )
      ? "The selected model is unavailable. Choose another model or Default."
      : pickerLoading || !pickerEdits?.pendingValidation
        ? null
        : pickerEdits && pickerEdits.agentId !== effectiveAgentId
          ? "The selected agent is no longer available. Choose an agent to continue."
          : pickerEdits?.options.model &&
              !(genericModelHarness !== null && pickerModelOptions.length === 0) &&
              !isCatalogModelAvailable(
                pickerModelOptions,
                agentControls,
                selectionHarness ?? previewHarness,
                pickerEdits.options.model,
              )
            ? "The selected model is no longer available. Choose a model to continue."
            : null;
  useEffect(() => {
    if (!pickerLoading && pickerSelectionError === null && pickerEdits?.pendingValidation) {
      setPickerEdits({ ...pickerEdits, pendingValidation: false });
    }
  }, [pickerLoading, pickerSelectionError, pickerEdits]);

  const selectedHostDisplayName = selectedHost
    ? displayNameForHost(selectedHost, thisMachineLabelHostId, navigator.userAgent)
    : null;
  const projectHostUnavailable =
    configProjectId !== null &&
    selectedHostId === null &&
    !sandboxSelected &&
    projectHostRoots !== undefined &&
    (projectHostRoots.default_host_reason === "config" ||
      projectHostRoots.default_host_reason === "single_root") &&
    projectHostRoots.default_host_id !== null &&
    !allHosts.some((host) => host.host_id === projectHostRoots.default_host_id);
  const projectRootMissing =
    configProjectId !== null &&
    projectHostRoots !== undefined &&
    selectedHostId !== null &&
    workspaceTrimmed === "" &&
    !projectHostRoots.roots.some((root) => root.host_id === selectedHostId);
  const projectLocationError = projectHostRootsError
    ? "This project's directories could not be loaded. Try again."
    : projectHostUnavailable
      ? "This project's host is not available. Choose a host."
      : configProjectId !== null &&
          projectHostRoots?.default_host_reason === "ambiguous" &&
          selectedHostId === null &&
          !sandboxSelected
        ? "This project has a directory on several hosts. Choose a host."
        : projectRootMissing
          ? `This project has no directory on ${selectedHostDisplayName ?? selectedHostId}. Choose a folder, or set one in project settings.`
          : null;

  // Keep the disabled reason and its recovery target in the same priority order.
  const submitBlocker = ((): {
    field: "sandboxRepo" | "other";
    message: string | null;
  } | null => {
    if (projectLocationError !== null) return { field: "other", message: projectLocationError };
    if (projectBaseBranchPending) return { field: "other", message: "Loading project defaults…" };
    if (
      effectiveAgentId === PENDING_AGENT_ID &&
      siblingSourceId &&
      (shouldCreateWorktree || startInExistingWorktree) &&
      !bundleWorkspacesSupported
    ) {
      return {
        field: "other",
        message:
          "This server needs an update to create a custom agent in a worktree. Choose an existing agent or use the current folder.",
      };
    }
    if (mcpAuthorizing || mcpSelectionError !== null) {
      return {
        field: "other",
        message: mcpSelectionError ?? "Finish signing in to the MCP service…",
      };
    }
    if (pendingSkillCompletion) return { field: "other", message: "Loading skills…" };
    if (pickerLoading || workspaceStartLoading || worktreeRequestPending) {
      return { field: "other", message: "Loading session configuration…" };
    }
    if (
      pickerSelectionError !== null ||
      sandboxCatalogError !== null ||
      sandboxProfileError !== null
    ) {
      return {
        field: "other",
        message: pickerSelectionError ?? sandboxCatalogError ?? sandboxProfileError,
      };
    }
    if (floating && panel.pending)
      return { field: "other", message: "Finding where this can run…" };
    if (sandboxSelected && effectiveAgentId?.startsWith("ca_"))
      return { field: "other", message: "Custom agents require a connected computer" };
    if (sandboxSelected) {
      if (sandboxRepoOverCap) {
        return {
          field: "sandboxRepo",
          message: `This sandbox provider clones at most ${maxSandboxRepos} ${maxSandboxRepos === 1 ? "repository" : "repositories"} — remove the extras`,
        };
      }
      if (sandboxRepoPending) {
        return {
          field: "sandboxRepo",
          message: "Finish or clear the repository URL before starting",
        };
      }
      if (!sandboxWorkspaceLengthsValid) {
        return { field: "sandboxRepo", message: SANDBOX_WORKSPACE_LENGTH_MESSAGE };
      }
      if (!sandboxBranchesValid) {
        return { field: "sandboxRepo", message: "Please enter a valid repository branch" };
      }
      if (!sandboxRepoValid) {
        return { field: "sandboxRepo", message: "Please enter a valid repository URL" };
      }
    } else {
      if (selectedHostId && selectedHost?.status !== "online") {
        return {
          field: "other",
          message: "Selected host is unavailable. Reconnect it or choose another host.",
        };
      }
      if (!selectedHostId || !workspaceValid) {
        return { field: "other", message: "Please choose a host and working directory" };
      }
    }
    if (configuredAgentUnavailable && selectedAgent == null) {
      return {
        field: "other",
        message: "This project's configured agent is unavailable — pick an agent to continue",
      };
    }
    if (message.trim().length === 0 && files.length === 0) {
      return { field: "other", message: "Enter a message to get started" };
    }
    if (selectedAgent == null || creating) return { field: "other", message: null };
    return null;
  })();
  const canSubmit = submitBlocker === null;
  const submitDisabledReason = submitBlocker?.message ?? null;
  useLayoutEffect(() => {
    const wrapper = submitTooltipTriggerRef.current;
    if (submitDisabledReason !== null || document.activeElement !== wrapper) return;
    wrapper?.querySelector<HTMLButtonElement>('button[type="submit"]')?.focus();
    setSubmitTooltipState("closed");
  }, [submitDisabledReason]);

  function focusSandboxRepositoryIssue(): boolean {
    const field = sandboxRepoPopoverRef.current?.querySelector<HTMLElement>(
      sandboxRepoPending ? "#new-chat-landing-repo-input" : '[aria-invalid="true"]',
    );
    field?.focus();
    return field !== undefined && field !== null;
  }

  function handleBlockedSubmit(): void {
    if (submitBlocker?.field === "sandboxRepo") {
      setSubmitTooltipState("closed");
      setSandboxRepoPopoverOpen(true);
      focusSandboxRepositoryIssue();
    } else if (submitDisabledReason !== null) {
      setSubmitTooltipState("pinned");
    }
  }

  // Names the picked provider, else the server's default label.
  const selectedSandboxLabel =
    sandboxProvider !== null ? sandboxOptionLabel(sandboxProvider) : sandboxLabel;
  // The Arca row is remembered by host ID, never inferred from its machine hostname.
  // A recovery-capable desktop restores preview identity on demand. Older
  // shells keep Run on Arca visible because reconnecting is their only recovery.
  const arcaHostId = arcaEnabled ? readArcaHostId() : null;
  const arcaHostOnline = arcaHostId !== null && onlineHosts.some((h) => h.host_id === arcaHostId);
  const showArcaOption =
    !floating &&
    arcaEnabled &&
    (siblingMayUseOtherHosts || arcaHostId === siblingSource?.hostId) &&
    (!arcaPreviewRecovery || !arcaHostOnline);
  const hostLabel = connectingThisMachine
    ? "Connecting…"
    : connectingArca
      ? "Connecting to Arca…"
      : sandboxSelected
        ? selectedSandboxLabel
        : (selectedHostDisplayName ?? "No host selected");
  const hostTooltipRows =
    connectingThisMachine || connectingArca
      ? [
          {
            label: "Host",
            value: connectingArca ? "Arca" : localMachineLabel(navigator.userAgent),
          },
          { label: "Status", value: "Connecting…" },
        ]
      : sandboxSelected
        ? [
            { label: "Host", value: selectedSandboxLabel },
            { label: "Status", value: "Starts when you send" },
          ]
        : selectedHostDisplayName !== null
          ? [
              { label: "Host", value: selectedHostDisplayName },
              {
                label: "Status",
                value: selectedHost?.status === "online" ? "Connected" : "Disconnected",
              },
            ]
          : [{ label: "Host", value: "None" }];
  const hostChipStatus =
    sandboxSelected || connectingThisMachine || connectingArca ? undefined : selectedHost?.status;
  const hostChipLabel = hostChipStatus
    ? `Host: ${hostLabel}, ${hostChipStatus === "online" ? "Online" : "Offline"}`
    : `Host: ${hostLabel}`;
  const worktreeControlAvailable =
    !sandboxSelected &&
    workspaceIsGit &&
    (branchName.trim() !== "" ||
      (worktreesEnabled && (hostWorktrees === undefined || hostWorktrees.length > 0)));
  // Sandbox repository chip label: the single repo's name[#branch] (server's
  // clone-dir rule), a count when several, or a placeholder when none.
  const sandboxRepoLabel =
    sandboxRepoSelections.length === 0
      ? "Repository"
      : sandboxRepoSelections.length === 1
        ? ((only) => {
            const name = deriveRepoName(only.url) ?? "repository";
            return only.branch.trim() ? `${name}#${only.branch.trim()}` : name;
          })(sandboxRepoSelections[0])
        : `${sandboxRepoSelections.length} repositories`;
  // The trigger label is just the agent name; the run-config knobs live in
  // the picker's per-entry submenu, so duplicating their values here would be
  // redundant. Top-level Smart Routing is the exception: it has no agent of its
  // own (the wrapper it binds is a placeholder), so naming that wrapper would
  // misreport what runs. A bundle agent whose brain is routed still runs as that
  // agent, so the chip keeps naming it — the routed brain is a knob, not a
  // different selection.
  const agentLabel = smartRoutingHarnessSelected
    ? SMART_ROUTING_LABEL
    : selectedAgent
      ? selectedAgent.display_name
      : configuredAgentUnavailable
        ? "Agent unavailable"
        : "Select agent";
  // Rows for the trigger's hover tooltip: the pick itself plus its model /
  // effort / connection summary — the same union the session composer's pill
  // tooltip shows. Rows only render for native-harness picks (a Model/Effort
  // detail exists), where the agent label names the harness.
  const harnessTriggerTooltipRows = [
    { label: selectedAgentHasAdvancedSettings ? "Agent" : "Harness", value: agentLabel },
    ...harnessTriggerDetails,
    ...configSummary.filter((detail) => detail.label === "Connection"),
  ];

  // A user agent pick this visit: the calling-defaults seed must not replace
  // it (D28), and the generation lets the seed effect re-run for the new agent.
  function markAgentTouched(): void {
    agentTouchedRef.current = true;
    agentPickGenerationRef.current += 1;
  }

  // Pick top-level Smart Routing. The create call needs a concrete agent_id, so
  // bind the Claude wrapper as a placeholder — the server routes from the first
  // message and rebinds to the wrapper it picked, which is why the picker
  // suppresses that row's highlight while this sentinel is active.
  // Persisted as the placeholder's last harness, like every other harness pick,
  // so a return visit starts on Smart Routing again. A restored sentinel with no
  // row behind it degrades to the default pick (see the guard above).
  const handleSelectSmartRoutingHarness = () => {
    agentExplicitlySelectedRef.current = true;
    markAgentTouched();
    setSmartRoutingDropped(null);
    const placeholder = smartRoutingWrappers.claude;
    if (placeholder == null) return;
    setPickerEdits(null);
    setPickedAgentId(placeholder.id);
    writeLastAgentId(placeholder.id);
    setPickedHarness(AUTO_NATIVE_HARNESS_ID);
    writeLastHarness(placeholder.id, AUTO_NATIVE_HARNESS_ID);
    _setCostControlMode("on");
  };

  // Select an agent/harness from the picker. Switching agents seeds the
  // harness override from the user's last pick for that agent (so a
  // returning user lands on the harness they used last); explicit picks
  // persist via localStorage.
  const handleSelectAgent = (agent: AvailableAgent) => {
    agentExplicitlySelectedRef.current = true;
    markAgentTouched();
    setSmartRoutingDropped(null);
    if (agent.id !== effectiveAgentId) {
      const remembered = readLastHarness(agent.id);
      // Smart Routing is stored under the wrapper it binds as a placeholder, but
      // clicking that wrapper's own row is a pick of the wrapper — clear the
      // sentinel so the explicit choice is what survives a reload.
      if (remembered === AUTO_NATIVE_HARNESS_ID) handleSetPickedHarness(null, agent.id);
      else setPickedHarness(remembered);
    }
    // Re-picking the placeholder leaves top-level Smart Routing. A bundle's
    // routed brain stays configured until changed through Agent Harness.
    else if (pickedHarness === AUTO_NATIVE_HARNESS_ID) handleSetPickedHarness(null, agent.id);
    setPickedAgentId(agent.id);
    writeLastAgentId(agent.id);
    if (pickerEdits?.agentId !== agent.id) {
      setPickerEdits(
        pickerLoading
          ? {
              agentId: agent.id,
              harness: nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness,
              options: {},
              pendingValidation: true,
            }
          : null,
      );
    }
    // A saved Agent whose lead has a host runs there: move the host chip to
    // that host when it is still known. The user can pick another host after.
    const leadHostId = savedAgentLeadHosts.get(agent.id) ?? null;
    if (
      leadHostId !== null &&
      leadHostId !== selectedHostId &&
      allHosts.some((entry) => entry.host_id === leadHostId)
    ) {
      selectHost(leadHostId);
    }
  };
  const handleSelectPending = () => {
    agentExplicitlySelectedRef.current = true;
    markAgentTouched();
    setPickerEdits(null);
    setPickedAgentId(PENDING_AGENT_ID);
    setPickedHarness(null);
  };

  /** Re-read the saved-Agent list the picker renders, awaiting the refetch so
   *  an editor can close on post-refresh data. */
  const refreshSavedAgents = useCallback(
    () => queryClient.invalidateQueries({ queryKey: CUSTOM_AGENTS_QUERY_KEY }),
    [queryClient],
  );

  /** Edit a saved Agent from the picker. The editor saves against the catalog
   *  row (its `version` is what a PATCH's conflict check takes). */
  const handleEditSavedAgent = (agent: AvailableAgent) => {
    const saved = (customCatalog.data ?? []).find((row) => row.id === agent.id);
    if (saved) setEditingAgent(saved);
  };

  /** A duplicated built-in: refresh the library, then edit the copy. A sandbox
   *  target disables `ca_` rows, so moving the pick there would only block
   *  Start — the copy is still created and opened for editing. */
  const handleDuplicatedBuiltin = async (copy: CustomAgentDetail) => {
    await refreshSavedAgents();
    setViewingBuiltinAgent(null);
    if (!sandboxSelected) handleSelectAgent(customAgentForPicker(copy));
    setEditingAgent(copy);
  };

  function selectHost(hostId: string) {
    // Persist the explicit pick even when it matches the current selection, so
    // clicking the auto-selected host still records it as the sticky default
    // for the next visit.
    if (!hosts?.find((host) => host.host_id === hostId)?.sandbox_provider) {
      writeLastHostChoice(hostId);
    }
    // Re-selecting the current host is a no-op. Clearing the workspace here
    // would empty the field for good: the seeding effect's deps (host id,
    // recents, derived home) are all unchanged on a same-host pick, so it
    // never re-runs to fill the field back in — and a host the user already
    // has selected (e.g. the auto-picked first online host) is exactly the
    // one they're most likely to click in the menu.
    if (hostId === selectedHostId) return;
    setSandboxSelected(false);
    setSelectedHostId(hostId);
    // Returning to the source host restores its checkout, not an unrelated recent path.
    setWorkspace(hostId === siblingSource?.hostId ? (siblingSource.workspace ?? "") : "");
    if (siblingSourceId) setBranchName("");
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
  }

  function selectSandbox(provider: string | null = null) {
    if (provider !== sandboxProvider) setSandboxProfile(null);
    // Persist the explicit sandbox pick (as the reserved sentinel) even when
    // it's already selected, mirroring selectHost — so the sandbox becomes the
    // sticky default for the next visit, on the provider just picked.
    writeLastHostChoice(SANDBOX_HOST_CHOICE);
    writeLastSandboxProvider(provider);
    // Recorded even when already selected, so re-picking a different
    // provider still switches which one launches.
    setSandboxProvider(provider);
    if (sandboxSelected) return;
    // Mirror selectHost: a managed session's host and workspace are both
    // server-chosen, so clear any prior host pick and its workspace.
    setSandboxSelected(true);
    setSelectedHostId(null);
    setWorkspace("");
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
  }

  // Connect THIS desktop machine as a host for the current server, then select
  // it — so the user doesn't have to run `omni host` in a terminal first. The
  // bridge's controlHost resolves once the host is connected; we then read its
  // id, refresh the host list, and pick it.
  async function connectThisMachine() {
    if (connectingThisMachine) return;
    setConnectingThisMachine(true);
    setConnectError(null);
    try {
      // A single controlHost("start") blocks through the whole enrollment →
      // sign-in (browser OAuth) → connect sequence, so on success the machine is
      // already authed and connected — no separate retry needed. On failure we
      // MUST surface it: this used to `return` silently, dropping the user back
      // on "No hosts" with no clue why. An auth failure gets sign-in-flavored
      // copy; the rendered error carries a "Try again" affordance.
      const res = await controlHost("start");
      if (!res.ok) {
        setConnectError(
          res.authError
            ? (res.error ??
                "Sign-in didn't complete. A browser should have opened — finish signing in, then try again.")
            : (res.error ?? "Couldn't run on this machine."),
        );
        return;
      }
      const identity = await getHostIdentity();
      setDesktopHost(identity);
      await queryClient.invalidateQueries({ queryKey: ["hosts"] });
      if (identity?.hostId) selectHost(identity.hostId);
    } finally {
      setConnectingThisMachine(false);
    }
  }

  // Connect the user's Arca instance as a host, then select it. The bridge
  // resolves once the remote daemon starts. The daemon registers a moment
  // later, so poll the host list briefly for the host that came online.
  async function connectArca() {
    if (connectingArca) return;
    setConnectingArca(true);
    setArcaError(null);
    const onlineBefore = new Set(
      allHosts.filter((h) => h.status === "online").map((h) => h.host_id),
    );
    try {
      const res = await connectArcaHost();
      if (!res.ok) {
        // Deliberate dismissals are not failures, and failures the connect
        // console already displayed must not be echoed as a second error —
        // this strip is only for gate failures with no other surface (e.g.
        // the feature being unavailable to this window).
        if (!res.canceled && !res.shownInConsole) {
          setArcaError(res.error ?? "Couldn't connect to Arca.");
        }
        return;
      }
      if (res.identity) {
        writeArcaHostId(res.identity.hostId);
        await queryClient.invalidateQueries({ queryKey: ["hosts"] });
        selectHost(res.identity.hostId);
        return;
      }
      // The box's daemon was already connected — its host has been in the
      // list all along (just not recognized as Arca, e.g. enrolled before
      // this app remembered ids), so waiting for a NEW online host would
      // hang out the full grace window and then mislead.
      if (res.alreadyRunning) {
        await queryClient.invalidateQueries({ queryKey: ["hosts"] });
        showToast("Arca is already connected to this server — pick its host from the list.");
        return;
      }
      // Sequential by design: each poll must see the previous one's result.
      /* oxlint-disable no-await-in-loop */
      const deadline = Date.now() + 30_000;
      while (Date.now() < deadline) {
        const hostList = withoutSandboxHosts(await fetchHostsNow(queryClient));
        const fresh = hostList.find((h) => h.status === "online" && !onlineBefore.has(h.host_id));
        if (fresh) {
          // Remember which host is the Arca instance so the picker can tag it.
          writeArcaHostId(fresh.host_id);
          selectHost(fresh.host_id);
          return;
        }
        await new Promise((resolve) => {
          setTimeout(resolve, 1500);
        });
      }
      /* oxlint-enable no-await-in-loop */
      // The daemon started but its registration hasn't landed — soft-fail so
      // the user knows to look at the host list rather than re-running.
      setArcaError(
        "Arca started, but the host hasn't appeared yet — it should show up in the host list shortly.",
      );
    } finally {
      setConnectingArca(false);
    }
  }

  // No session was created after all, so the draft is the user's again —
  // including when they navigated away and the unmount cleanup already
  // dropped it on the strength of the submit.
  function returnDraftToUser(temporaryConversationId?: string) {
    if (
      siblingSource &&
      !submittedRef.current &&
      draftState.nestedProvisional !== nestedProvisional
    )
      return;
    submittedRef.current = false;
    if (submittedLinkedPromptRef.current !== null) {
      submittedKeptPromptIds.delete(submittedLinkedPromptRef.current.id);
      submittedLinkedPromptRef.current = null;
    }
    submittedDraftRevisionRef.current = null;
    removeNestedSessionDraft(queryClient, nestedProvisional.id);
    if (siblingSource) {
      const provisional = (draftState.nestedProvisional ??= newTempConversation());
      addNestedSessionDraft(queryClient, provisional.id, siblingSource, clearNestedDraft);
      if (onScreenRef.current) setNestedProvisional(provisional);
    }
    const originalDraft =
      temporaryConversationId && !hasPendingLocalMessage(temporaryConversationId)
        ? { ...draftRef.current, message: "", files: [] }
        : draftRef.current;
    const returnedDraft = recoverFailedSessionDraft(originalDraft, temporaryConversationId);
    // The merged draft can carry two files that each took `[image 1]`.
    // Reconcile once, before branching, so the saved draft gets the same
    // relabelled text as the on-screen setter.
    const reconciledMessage = reconcileLabels(
      { quotes: [], text: returnedDraft.message },
      returnedDraft.files,
    ).text;
    if (onScreenRef.current) {
      setMessage(reconciledMessage);
      // The draft's files were validated when the user attached them, so
      // they come back verbatim rather than through a re-validating replace.
      restoreFiles(returnedDraft.files);
      // Merged tags, so recovered tokens still expand to their own targets.
      if (returnedDraft.mentions) {
        resetMentions(returnedDraft.mentions);
      }
    } else if (!composerSeed) {
      writeLandingDraft(draftState, { ...returnedDraft, message: reconciledMessage });
    }
  }

  async function handleCreate() {
    if (siblingSource && draftState.nestedProvisional !== nestedProvisional) return;
    // Captured before any await: a newer prompt link can replace the kept record
    // while an earlier submit is still waiting on a pre-create check.
    const submittedLinkedPrompt = keptLinkedRef.current;
    // Mirror the Send button's disabled condition (canSubmit) so the Enter-key
    // and form-submit paths that call this directly can't create a session with
    // a blank message, host, agent, or workspace.
    if (!canSubmit) {
      handleBlockedSubmit();
      return;
    }
    if (highlight.refusal !== null) {
      setCreateError(highlight.refusal);
      return;
    }
    if (createAttemptRef.current !== null) return;
    const createAttempt = Symbol();
    createAttemptRef.current = createAttempt;
    // BrowserRouter may defer its React update even though history already
    // changed. Remember the submit location so a late create cannot redirect
    // after the user has navigated elsewhere while this component is still
    // mounted in the outgoing transition tree.
    const createLocation = window.location.href;
    if (siblingSourceId && (!siblingSource || info === "loading" || !info.sibling_sessions)) return;
    const returnToCanvas = searchParams.has(CANVAS_QUERY_PARAM) && isFeatureEnabled(info, "canvas");
    let createdCanvasId = selectedProject
      ? (configProjectId ?? `name:${selectedProject}`)
      : MAIN_CANVAS_ID;
    const sessionLocation = (sessionId: string) =>
      returnToCanvas ? canvasLocation(createdCanvasId, sessionId) : `/c/${sessionId}`;
    const stillViewingLocalSession = (sessionId: string) => {
      const destination = sessionLocation(sessionId);
      return window.location.pathname.endsWith(
        typeof destination === "string" ? destination : destination.pathname,
      );
    };
    setCreating(true);
    setCreateError(null);
    let localConv: {
      tempConvId: string;
      pendingMsgTempId: string;
      createToken: string;
    } | null = null;
    let createdSessionId: string | undefined;
    // A page waiting on this create (a space's New session) learns of the session only once
    // it took its first message; any other end of this call reports the attempt failed.
    const creationAttempt = beginSessionCreation();
    let creationNoted = false;
    let undeliveredPrompt: PendingInitialPrompt | null = null;
    // Single teardown for EVERY create-failure exit (the `catch` and the
    // `"error" in created` early return): drop the client-only conversation and,
    // if the user is still on it, send them back to landing so the restored
    // draft (and the create error) have somewhere to surface. Without this, a
    // failure after the navigate-first jump strands a read-only phantom chat.
    const tearDownLocalConversation = () => {
      if (localConv === null) return;
      const stillOnTempRoute = stillViewingLocalSession(localConv.tempConvId);
      const wasViewing = removeLocalConversation(localConv.tempConvId);
      // Gated on `wasViewing` (not `onScreenRef` — the landing already unmounted).
      if (wasViewing && stillOnTempRoute) {
        // Back where the create started, keeping a space's New session (and full screen):
        // a failed create is not the viewer leaving the space behind.
        navigate(
          returnToCanvas || siblingSourceId || searchParams.has(SPACE_START_PARAM)
            ? { pathname: "/", search: `?${searchParams.toString()}` }
            : "/",
        );
      }
    };
    try {
      if (siblingSource && draftState.nestedProvisional !== nestedProvisional) return;
      // Spend the draft only once provisioning starts.
      // A composer remounted in this commit would otherwise restore the submitted text.
      if (draftState.draft !== null) writeLandingDraft(draftState, null);
      submittedDraftRevisionRef.current = draftState.revision;
      submittedRef.current = true;
      draftState.nestedProvisional = undefined;
      submittedLinkedPromptRef.current = submittedLinkedPrompt;
      if (submittedLinkedPrompt !== null) submittedKeptPromptIds.add(submittedLinkedPrompt.id);
      if (siblingSource) updateNestedSessionDraft(queryClient, nestedProvisional.id);
      trackClick("new_chat.start_session", "button");
      if (sandboxRepoSelections.length > 0) {
        writeLastSandboxRepos(sandboxRepoSelections);
      }
      const trimmedBranch = branchName.trim();
      const composerContextLabels = composerContextToLabels(composerContextState);
      // `shouldCreateWorktree` (component scope): true only when a branch is
      // named and the workspace isn't already an existing worktree. Starting
      // in an existing worktree sends no git opts — the workspace is bound
      // straight to that dir, which also sidesteps the "branch already
      // exists" guard.
      const agent = agentList.find((a) => a.id === effectiveAgentId);
      const nativeAgent = nativeCodingAgentForAvailableAgent(agent);
      const nativeLabels = nativeWrapperLabelsForAgent(agent);
      const agentSupportsPermissionMode = nativeAgentHasCapability(agent, "permissionMode");
      const agentSupportsApprovalMode = nativeAgentHasCapability(agent, "approvalMode");
      const agentSupportsCursorMode = nativeAgentHasCapability(agent, "cursorMode");
      const agentSupportsAgyPermissionTier =
        selectionHarness !== null &&
        sessionModeHandler(selectionHarness, "permission", harnessCapabilities) === "agy-tier";
      const agentSupportsDevinPermission = nativeAgentHasCapability(agent, "devinPermission");
      const agentSupportsModelPicker = nativeAgentHasCapability(agent, "modelPicker");
      // Smart Routing — server-side. The fully-auto harness always routes
      // (harness + model), so send "on" to keep the persisted state consistent
      // with the lit routing icon. Otherwise only send it when routing is
      // eligible for the effective harness, so a stale "on" can't ride along
      // invisibly with no control to clear it.
      const costControlOverride =
        pickedHarness === AUTO_HARNESS_ID || smartRoutingHarnessSelected
          ? "on"
          : smartRoutingEligible
            ? (costControlMode ?? undefined)
            : undefined;
      // Belt and braces: the server routes a turn only while the session has no
      // pinned model ("on" plus no `model_override` is what makes it route), so
      // sending both would silently disable routing for the whole session. Never
      // pin a model or an effort alongside routing, whatever the UI state says.
      const routingOwnsModel = costControlOverride === "on";
      // A pinned native pane routes its MODEL at create too: the terminal
      // launches with the session row and its turns start in the TUI, so
      // routing after the fact means blocking the first prompt and replaying
      // it. Sending the prompt here pins `model_override` before the pane
      // exists. Bundle agents are excluded — they route on the first message
      // event by design.
      const pinnedNativeRoutes =
        routingOwnsModel &&
        !smartRoutingHarnessSelected &&
        SMART_ROUTING_ARMS.some((harness) => harness === nativeAgent?.harness);

      // Normalized create-time model / effort — shared by the optimistic seed
      // and the POST body so the temp composer shows exactly what the create
      // request pins. Never pinned alongside routing.
      // A stored Fusion id can go stale (host switch, or a restored draft after
      // the combo was retired). The controls display it through
      // `currentFusionCombo` (which falls back to a real combo), so resolve the
      // SAME way here — otherwise Create would send a combo Devin no longer
      // offers while the picker showed a different one.
      const submittedModel =
        fusionSelected && pickerFusion !== undefined
          ? currentFusionCombo(pickerFusion, fusionModelUid).modelUid
          : pickedModel;
      const normalizedModelOverride =
        !smartRoutingHarnessSelected &&
        !routingOwnsModel &&
        // devin's Model+Effort live under its own `devinMode` capability (not
        // `modelPicker`), so — like codex-native — pin the pick by harness or
        // the New-Chat selection never reaches `_auto_create_devin_terminal`
        // and Devin launches on its own config default.
        (sandboxHasModelCatalog ||
          agentSupportsModelPicker ||
          nativeAgent?.harness === "codex-native" ||
          nativeAgent?.harness === "devin-native" ||
          nativeAgent?.harness === "antigravity-native" ||
          sdkHarness !== null ||
          genericModelHarness !== null) &&
        submittedModel
          ? submittedModel
          : null;
      const concretePickerEffort =
        pickedEffort ||
        (pickerEffortOptions.length > 0 &&
        pickerInheritedEffort &&
        pickerEffortOptions.some((option) => option.value === pickerInheritedEffort)
          ? pickerInheritedEffort
          : "");
      const normalizedReasoningEffort =
        !smartRoutingHarnessSelected &&
        !routingOwnsModel &&
        (sandboxDefaultModelsEnabled ||
          agentSupportsPermissionMode ||
          selectedNativeHarness === "pi-native" ||
          nativeAgent?.harness === "codex-native" ||
          nativeAgent?.harness === "devin-native" ||
          nativeAgent?.harness === "antigravity-native" ||
          sdkHarness !== null ||
          genericModelHarness !== null) &&
        concretePickerEffort
          ? concretePickerEffort
          : null;
      // Resolved default (shown when nothing is pinned): the catalog's default
      // row's provider-facing model id, else its row id.
      const defaultModelRow = pickerModelOptions.find((option) => option.isDefault);
      const resolvedDefaultModel = defaultModelRow?.model ?? defaultModelRow?.id ?? null;

      // Prepend each "@"-tagged path as an attachment marker on its own line —
      // the same wording the native executors emit and that title-seeding
      // strips. The runner, rooted at this workspace, reads the on-disk file
      // from the marker; no upload happens. Folders carry a trailing "/".
      // Computed BEFORE the create so `smart_routing_message` classifies the
      // prompt the agent actually receives, not the raw textarea value.
      const bound = bindDraft({ quotes: [], text: message }, files, (d) => d.text, {
        transformText: (text) => expandMentionTokens(text, taggedMentions),
      });
      const submittedFiles = bound.files;
      const promptParts =
        bound.bound > 0
          ? composerPartsFromProjection(sanitizeInitialPrompt(bound.projection), submittedFiles)
          : legacyComposerParts(sanitizeInitialPrompt(bound.snapshot.text), submittedFiles);
      const tagsSessions = taggedMentions.some((m) => m.marker.startsWith("[Session: "));
      const hint = tagsSessions ? withSessionMentionHint("", true) : "";
      const orderedPromptParts = normalizeComposerParts([
        ...promptParts,
        ...(hint ? [{ type: "text" as const, text: hint }] : []),
      ]);
      const initialPrompt = composerPartsToText(orderedPromptParts);
      // Native terminal agents open terminal-first: `omnigent.ui: terminal`
      // tells the UI to render the terminal wrapper, and `omnigent.wrapper`
      // selects which CLI bridge the runner launches — the values are the
      // registered wrapper ids the runner keys off, not the display name. The
      // DANGEROUS codex full-bypass opt-in rides along as an extra label (only
      // when the toggle is armed for a codex-native agent) so the runner
      // launches with --dangerously-bypass-approvals-and-sandbox and the choice
      // survives reload.
      const permissionLabels =
        !effectiveAgentId?.startsWith("ca_") && agentSupportsApprovalMode && bypassSandbox
          ? { ...(nativeLabels ?? {}), [CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY]: "1" }
          : selectedNativeHarness === "codex-native" && approvalMode === "configured"
            ? { ...(nativeLabels ?? {}), [CODEX_CONFIGURED_PERMISSIONS_LABEL_KEY]: "1" }
            : nativeLabels;
      const baseLabels = {
        ...(permissionLabels ?? {}),
        ...(codexPlanModeSelectable && codexPlanMode
          ? { [CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY]: "plan" }
          : {}),
      };
      // First-class project filing: a project-driven visit whose `?project=`
      // name resolved to a real project id sends `project_id` so the server
      // files the session atomically at create (born filed, no follow-up
      // move). A label-only folder (no first-class row yet) keeps the legacy
      // label + post-create move, which creates the project row on demand.
      const createProjectId = selectedProject !== "" ? configProjectId : null;
      const localProject =
        selectedProject !== "" ? { id: createProjectId, name: selectedProject } : undefined;
      let rememberedProjectId = createProjectId;
      // The server fills an untouched host root seed. A user pick clears the
      // source ref even when the picked value is identical.
      const workspaceFromProjectConfig =
        createProjectId !== null &&
        workspaceFromConfigRef.current &&
        prefillConfig?.workspace != null &&
        workspaceValue === prefillConfig.workspace;
      const workspaceFromProjectRoot =
        createProjectId !== null &&
        workspaceFromConfigRef.current &&
        projectHostRoots?.roots.some(
          (root) => root.host_id === selectedHostId && root.workspace === workspaceValue,
        );
      // When filing into a project by LABEL, stamp its legacy `omni_project`
      // label at create so the session is BORN FILED. The sidebar dual-reads
      // project membership from this label OR the first-class `project_id` the
      // follow-up move sets, so the row groups under its project from its very
      // first sidebar appearance instead of flashing through the ungrouped
      // "Sessions" section while the search-indexed session list catches up to
      // the move. A `project_id` create needs no label: the row is born with
      // first-class membership (and a label would go stale on project rename).
      const inheritedLabels = selectedAgent?.templateId
        ? { ...(baseLabels ?? {}), [AGENT_TEMPLATE_LABEL]: selectedAgent.templateId }
        : baseLabels;
      const createLabels: Record<string, string> =
        selectedProject && createProjectId === null
          ? {
              ...(inheritedLabels ?? {}),
              [PROJECT_LABEL_KEY]: selectedProject,
              ...composerContextLabels,
            }
          : { ...(inheritedLabels ?? {}), ...composerContextLabels };
      if (speedHarness && !routingOwnsModel && explicitSpeed) {
        createLabels["omnigent.speed_tier"] = explicitSpeed;
      }

      if (siblingSource) createLabels[CLIENT_CREATE_TOKEN_LABEL] = nestedProvisional.token;
      const skill =
        isNativeTerminalAgent || submittedFiles.length > 0
          ? null
          : matchSkillInvocation(initialPrompt, availableSkills);
      const serverOwnsInitialInput =
        sandboxSelected &&
        bound.bound === 0 &&
        info !== "loading" &&
        info.durable_initial_input === true;
      if (!serverOwnsInitialInput) {
        undeliveredPrompt = {
          text: initialPrompt,
          skill,
          files: submittedFiles,
          composerParts: orderedPromptParts,
        };
      }
      const initialInput =
        skill !== null
          ? {
              type: "slash_command",
              data: { kind: "skill", name: skill.name, arguments: skill.args },
            }
          : {
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: initialPrompt }] },
            };
      let data: { id: string };

      const customTemplate = customCatalog.data?.find((entry) => entry.id === effectiveAgentId);
      if ((effectiveAgentId === PENDING_AGENT_ID && pendingAgent) || customTemplate) {
        // Custom agents upload their bundle with the session. Sibling and managed
        // creates launch server-side; ordinary connected-host creates launch below.
        const bundle = customTemplate
          ? await customAgentBundle(customTemplate.id)
          : await buildAgentBundle(pendingAgent!);
        let bundledGitOptions: Parameters<typeof launchRunner>[3];
        if (shouldCreateWorktree) {
          bundledGitOptions = {
            branchName: trimmedBranch,
            baseBranch: baseBranch.trim() || undefined,
          };
        } else if (startInExistingWorktree) {
          bundledGitOptions = { branchName: activeWorktree!.branch!, existingWorktree: true };
        }
        const metadata: Record<string, unknown> = {
          labels: {
            ...(createLabels ?? {}),
            ...(customTemplate ? { [AGENT_TEMPLATE_LABEL]: customTemplate.id } : {}),
          },
        };
        if (siblingSourceId) metadata.sibling_source_id = siblingSourceId;
        // The new sandbox's host id, minted client-side as the JSON create does.
        const managedBundleHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
        if (sandboxSelected) {
          metadata.host_type = "managed";
          if (managedBundleHostId) metadata.host_id = managedBundleHostId;
          metadata.workspaces = composeSandboxWorkspaces(sandboxRepoSelections);
          if (sandboxProvider !== null) metadata.sandbox_provider = sandboxProvider;
          if (selectedSandboxProfile !== null) {
            metadata.sandbox_profile_id = selectedSandboxProfile.id;
            metadata.sandbox_profile_revision = selectedSandboxProfile.revision;
          }
          if (createProjectId !== null) {
            metadata.workspace = null;
            metadata.git = null;
          }
          if (serverOwnsInitialInput) metadata.initial_input = initialInput;
        } else if (siblingSourceId && selectedHostId) {
          metadata.host_id = selectedHostId;
          if (bundledGitOptions) {
            metadata.git = {
              branch_name: bundledGitOptions.branchName,
              base_branch: bundledGitOptions.baseBranch,
              existing_worktree: bundledGitOptions.existingWorktree,
            };
          }
        }
        if (mcpServicesForLaunch !== undefined) {
          metadata.mcp_registry_services = mcpServicesForLaunch;
        }
        // A config-seeded workspace is omitted on a `project_id` create so the
        // server default-fills it (same field semantics as the JSON path).
        if (
          !sandboxSelected &&
          workspaceValue &&
          (siblingSourceId || !workspaceFromProjectConfig)
        ) {
          metadata.workspace = workspaceValue;
        }
        if (createProjectId !== null) {
          // Atomic filing: the server sets first-class `project_id` at create.
          metadata.project_id = createProjectId;
        } else if (selectedProject) {
          // Born-filed: stamp the project's `omni_project` label so a bundled
          // session groups under its project from its first sidebar appearance,
          // same as the JSON path (see `createLabels`).
        }
        const bundled = await createBundledSession(
          bundle,
          metadata,
          serverOwnsInitialInput ? files : [],
        );
        for (const warning of bundled.warnings ?? []) showToast(warning);
        data = { id: bundled.id };
        createdSessionId = data.id;
        // Route the new session's first requests by the host id it was created with.
        if (managedBundleHostId) setSessionHost(data.id, managedBundleHostId);
        // Register create_session for the custom-agent (bundled) path too —
        // otherwise both sandbox and computer bundled creates emit nothing. Split
        // by the picked host; interactionTelemetry completes/settles the span.
        markSessionCreated(data.id, sandboxSelected ? "sandbox" : "computer");
        if (!siblingSourceId && !sandboxSelected && selectedHostId && workspaceValue) {
          await launchRunner(selectedHostId, data.id, workspaceValue, bundledGitOptions);
        }
        // Only now does the session exist for this create: a runner that failed to launch
        // leaves the draft with the viewer, and nothing counts it delivered.
        noteSessionCreatedHere(data.id, initialPrompt, creationAttempt);
        creationNoted = true;
        // A create that carried the first message is its acceptance; otherwise the first send is.
        if (serverOwnsInitialInput) noteFirstInputAccepted(data.id, initialPrompt);
        // Clear pending agent after successful creation.
        setPendingAgent(null);
      } else {
        // Normal path: bind to an existing registered agent.
        const provisional = siblingSource ? nestedProvisional : newTempConversation();
        if (!composerSeed && !floating) {
          try {
            localConv = beginLocalConversation(
              initialPrompt,
              submittedFiles,
              provisional,
              localProject,
              {
                // Seed the temp session with the NORMALIZED create identity so the
                // optimistic composer shows the model/effort/harness/routing being
                // created, not state projected from the previously active session.
                modelOverride: normalizedModelOverride,
                // The SDK catalog's default belongs to the host, not the bound agent.
                llmModel: sdkHarness !== null ? null : resolvedDefaultModel,
                reasoningEffort: normalizedReasoningEffort,
                claudePermissionMode: sdkHarness === "claude-sdk" ? permissionMode : undefined,
                codexApprovalMode: sdkHarness === "codex" ? approvalMode : undefined,
                // The RESOLVED native wrapper harness (e.g. "codex-native"), not the
                // usually-null pickedHarness for a native agent — so the temp page
                // adapter can re-derive the native model/effort/permission identity.
                harness: smartRoutingHarnessSelected
                  ? null
                  : (selectionHarness ?? pickedHarness ?? null),
                costControlModeOverride: costControlOverride ?? null,
                boundAgentId: effectiveAgentId,
                // Name (not just id) so the in-session temp composer can evaluate
                // routing eligibility (isCostRoutingSession needs a bound agent).
                boundAgentName: agent?.display_name ?? agent?.name ?? null,
                // Chosen host so temp routing's per-family gateway guard uses the
                // real host (null for a sandbox create).
                hostId: sandboxSelected ? null : selectedHostId,
              },
              // Visual order of the inline attachments, so the optimistic bubble
              // shows them where the user put them rather than in a trailing row.
              submittedFiles.length > 0 ? orderedPromptParts : undefined,
            );
            if (localConv !== null && !onProjectHome)
              navigate(sessionLocation(localConv.tempConvId));
          } catch {
            /* non-fatal: the response still opens the server session */
          }
        }
        const createToken = localConv?.createToken ?? provisional.token;
        const matchOwnCreate = (item: SessionListWireItem) =>
          item.parent_session_id == null &&
          item.labels?.[CLIENT_CREATE_TOKEN_LABEL] === createToken;
        const managedHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
        const createPayload = JSON.stringify({
          ...(siblingSourceId ? { sibling_source_id: siblingSourceId } : {}),
          ...(serverOwnsInitialInput ? { initial_input: initialInput } : {}),
          // The dialog sends the agent it shows (the calling-defaults seed
          // included), so the server receives an explicit value.
          agent_id: effectiveAgentId,
          mcp_registry_services: mcpServicesForLaunch,
          ...(createProjectId !== null ? { project_id: createProjectId } : {}),
          ...(sandboxSelected
            ? {
                host_type: "managed",
                // The repos to clone in parallel; the agent starts in the one
                // repo, or the parent that holds them all. Empty = empty
                // sandbox workspace.
                workspaces: composeSandboxWorkspaces(sandboxRepoSelections),
                // On a `project_id` create an ABSENT (path) workspace would be
                // default-filled with the config's path workspace, which a
                // managed create rejects — pin an explicit null (explicit
                // values are never replaced by project hints). Same guard for
                // a config-stored `git` block: a sandbox has no host for the
                // server to create a worktree on.
                ...(createProjectId !== null ? { workspace: null, git: null } : {}),
                // Omitted when null so a default create is unchanged.
                ...(sandboxProvider !== null ? { sandbox_provider: sandboxProvider } : {}),
                ...(selectedSandboxProfile !== null
                  ? {
                      sandbox_profile_id: selectedSandboxProfile.id,
                      sandbox_profile_revision: selectedSandboxProfile.revision,
                    }
                  : {}),
                // The new sandbox host's id, in the server's minted shape;
                // keys the create and the session's requests until it binds.
                ...(managedHostId ? { host_id: managedHostId } : {}),
                ...(sandboxPreviewEnabled && sandboxModels.data?.configuration_revision
                  ? {
                      inference_configuration_revision: sandboxModels.data.configuration_revision,
                    }
                  : {}),
              }
            : {
                host_id: selectedHostId,
                // The server fills an untouched root seed for this host.
                ...(workspaceFromProjectRoot ? {} : { workspace: workspaceValue }),
                // Create a new worktree, or bind an existing one
                // (`existing_worktree` records the branch for the sidebar +
                // delete flow without creating anything), or neither. Always
                // explicit when set: the branch name is generated (or typed)
                // client-side, so the server cannot default-fill it.
                git: shouldCreateWorktree
                  ? { branch_name: trimmedBranch, base_branch: baseBranch.trim() || undefined }
                  : startInExistingWorktree
                    ? { branch_name: activeWorktree!.branch!, existing_worktree: true }
                    : createProjectId !== null && workspaceIsNonGit
                      ? null
                      : undefined,
              }),
          // Native-wrapper labels + codex bypass + the born-filed project
          // label (see `createLabels` above).
          // Smart Routing sends none of these: the bound agent is only a
          // placeholder, so the placeholder's wrapper labels, launch args and
          // model would all describe a CLI the router may not pick. The
          // server stamps the routed wrapper's labels once it has rebound.
          labels: {
            ...(smartRoutingHarnessSelected ? {} : createLabels),
            [CLIENT_CREATE_TOKEN_LABEL]: createToken,
          },
          // Send the selected permission entry id so the server resolves any
          // account-level agent_controls mapping into concrete CLI flags.
          ...(smartRoutingHarnessSelected
            ? {}
            : agentSupportsPermissionMode &&
                (permissionMode !== CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE ||
                  agentControls?.agents?.[selectionHarness ?? "claude-native"]?.entries?.some(
                    (entry) => entry.id === permissionMode && entry.source === "custom",
                  ))
              ? { permission_mode: permissionMode }
              : agentSupportsApprovalMode && !bypassSandbox && approvalMode !== "configured"
                ? { permission_mode: approvalMode }
                : agentSupportsCursorMode &&
                    (cursorExecMode !== CURSOR_NATIVE_DEFAULT_EXEC_MODE ||
                      agentControls?.agents?.["cursor-native"]?.entries?.some(
                        (entry) => entry.id === cursorExecMode && entry.source === "custom",
                      ))
                  ? { permission_mode: cursorExecMode }
                  : agentSupportsDevinPermission &&
                      (devinPermissionMode !== DEVIN_NATIVE_DEFAULT_PERMISSION_MODE ||
                        agentControls?.agents?.["devin-native"]?.entries?.some(
                          (entry) => entry.id === devinPermissionMode && entry.source === "custom",
                        ))
                    ? { permission_mode: devinPermissionMode }
                    : {}),
          // Model + reasoning effort, persisted on the session row before
          // the runner launches. An unselected ("") knob is normally omitted;
          // on a project visit a knob the user touched and cleared must ride
          // as an explicit null, or the server refills it from the project's
          // defaults.
          model_override: blocklistRejectedTheRememberedPick
            ? undefined
            : (normalizedModelOverride ??
              (createProjectId !== null && modelTouchedRef.current ? null : undefined)),
          reasoning_effort: blocklistRejectedTheRememberedPick
            ? undefined
            : (normalizedReasoningEffort ??
              (createProjectId !== null && effortTouchedRef.current ? null : undefined)),
          ...(hasGenericPermissionMode &&
          acpHarness !== null &&
          permissionMode.startsWith("host-tier:")
            ? { permission_tier: permissionMode.slice("host-tier:".length) }
            : sdkHarness === "claude-sdk" || hasGenericPermissionMode
              ? { permission_mode: permissionMode || undefined }
              : {}),
          ...(sdkHarness === "codex" ? { approval_mode: approvalMode } : {}),
          ...(agentSupportsAgyPermissionTier && !smartRoutingHarnessSelected
            ? { permission_tier: agySkipMode }
            : {}),
          cost_control_mode_override: costControlOverride,
          // Top-level Smart Routing sends the same "auto" sentinel the bundle
          // path does; the server tells them apart by the bound agent being a
          // native wrapper, and routes at create time (the terminal launches
          // with the row, so there is no first message to wait for). The
          // message text rides along for routing only — the client still
          // delivers the real message after navigation.
          harness_override: blocklistRejectedTheRememberedPick
            ? undefined
            : smartRoutingHarnessSelected
              ? AUTO_HARNESS_ID
              : (pickedHarness ?? undefined),
          smart_routing_message:
            smartRoutingHarnessSelected || pinnedNativeRoutes ? initialPrompt : undefined,
        });
        const createForm =
          serverOwnsInitialInput && submittedFiles.length > 0 ? new FormData() : null;
        if (createForm !== null) {
          createForm.append("metadata", createPayload);
          for (const file of submittedFiles) createForm.append("initial_files", file, file.name);
        }
        const createRequest = authenticatedFetch("/v1/sessions", {
          method: "POST",
          headers: {
            ...(createForm === null ? { "Content-Type": "application/json" } : {}),
            ...PERMISSION_TIERS_PROTOCOL_HEADERS,
            ...backgroundSessionTitlesRequestHeaders(),
            ...timezoneRequestHeaders(),
          },
          body: createForm ?? createPayload,
        });
        // Managed launch validation continues after the row is announced, so
        // only its HTTP response can resolve the temp chat.
        const abortPush = new AbortController();
        const pushedRow = sandboxSelected
          ? Promise.resolve(null)
          : nextPushedSession(matchOwnCreate, abortPush.signal);
        const confirmed = (async (): Promise<{ id: string } | { error: string }> => {
          const response = await createRequest;
          if (!response.ok) {
            if (sandboxSelected) {
              void queryClient.invalidateQueries({ queryKey: SANDBOX_PROFILES_QUERY_KEY });
            }
            if (sandboxPreviewEnabled && response.status === 409) {
              void queryClient.invalidateQueries({
                queryKey: sandboxModelOptionsKey(
                  previewSandboxProvider,
                  previewHarness,
                  effectiveAgentId,
                  cacheUser,
                ),
              });
            }
            return { error: await describeCreateError(response) };
          }
          const created = (await response.json()) as {
            id: string;
            labels?: Record<string, string>;
            warnings?: string[];
          };
          for (const warning of created.warnings ?? []) showToast(warning);
          // Route the new session's first requests by its chosen host id
          // before any snapshot of it loads. Only seeds: a null here would
          // erase a host the session's snapshot already recorded.
          const requestedHostId = sessionRoutingHostId(null, created.labels);
          if (requestedHostId !== null) setSessionHost(created.id, requestedHostId);
          return { id: created.id };
        })();
        // Once the create answers, its id is authoritative — stop listening.
        void confirmed.finally(() => abortPush.abort()).catch(() => {});
        const created = await new Promise<{ id: string } | { error: string }>((resolve, reject) => {
          // Only a match settles this; an abort resolves null and leaves the
          // response to decide.
          void pushedRow.then((row) => {
            if (row !== null) resolve({ id: row.id });
          });
          confirmed.then(resolve, reject);
        });
        abortPush.abort();
        // A row is only written (and announced) after the create has validated
        // the workspace and agent, so winning on the push can't skip past an
        // error the user needed to see on this screen.
        if ("error" in created) {
          returnDraftToUser(localConv?.tempConvId);
          // On the navigate-first path the landing screen is unmounted, so tear
          // down the phantom chat, return to landing, and surface the error as a
          // toast (survives the remount); inline error only when still on landing.
          tearDownLocalConversation();
          if (localConv !== null) showToast(created.error);
          else setCreateError(created.error);
          return;
        }
        data = { id: created.id };
        createdSessionId = data.id;
        // Register create_session (created → first AI activity), split by host.
        // New Chat is the only create path that can produce a managed sandbox;
        // interactionTelemetry completes/settles the span once the session runs.
        markSessionCreated(created.id, sandboxSelected ? "sandbox" : "computer");
        noteSessionCreatedHere(created.id, initialPrompt, creationAttempt);
        creationNoted = true;
        if (serverOwnsInitialInput) noteFirstInputAccepted(created.id, initialPrompt);
        if (sandboxSelected) {
          const launchedRow = sandboxCatalog?.find((row) => row.id === normalizedModelOverride);
          markSandboxLaunch(created.id, {
            model: normalizedModelOverride ?? null,
            effort: normalizedReasoningEffort ?? null,
            modelLabel: launchedRow ? nativeModelLabel(launchedRow) : null,
          });
        }
      }
      // Persist the configuration that actually launched. Modal Save updates
      // storage eagerly so an immediate Send cannot observe stale state; this
      // successful-create snapshot also covers restored drafts and every
      // harness-specific creation path.
      if (!smartRoutingHarnessSelected && !customTemplate) {
        const launchedOptions = createdHarnessOptions({
          harness: selectionHarness,
          supportsPermissionMode: agentSupportsPermissionMode || sdkHarness === "claude-sdk",
          supportsDevinMode,
          supportsApprovalMode: agentSupportsApprovalMode || sdkHarness === "codex",
          supportsCursorMode: agentSupportsCursorMode,
          supportsAgyPermissionTier: agentSupportsAgyPermissionTier,
          supportsGenericPermission: hasGenericPermissionMode,
          supportsModelPicker:
            agentSupportsModelPicker ||
            nativeAgent?.harness === "codex-native" ||
            sdkHarness !== null ||
            genericModelHarness !== null,
          supportsEffortPicker:
            selectedNativeHarness === "pi-native" ||
            selectedNativeHarness === "codex-native" ||
            sdkHarness !== null ||
            genericModelHarness !== null,
          permissionMode,
          approvalMode,
          bypassSandbox,
          cursorExecMode,
          agySkipMode,
          devinPermissionMode,
          pickedModel,
          pickedEffort,
          pickedSpeed: explicitSpeed ?? "",
          smartRoutingEligible: effectiveAgentId !== PENDING_AGENT_ID && smartRoutingEligible,
          costControlMode,
        });
        if (launchedOptions !== null) {
          writeHarnessOption(selectionHarness, launchedOptions);
        }
      }
      if (createProjectId !== null) {
        // The create filed the session atomically via first-class
        // `project_id` — no follow-up move. Still refresh the project lists:
        // the target folder fetches its own paginated list
        // (useProjectSessions), separate from the global conversations list.
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
        void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      } else if (selectedProject) {
        // Promote the born-filed session to first-class project membership.
        // The create above already stamped the `omni_project` label (so the
        // row groups under its project immediately); this move sets the
        // first-class `project_id` and clears that label — the single source
        // of truth after the dual-read transition. Non-fatal if it fails: the
        // session stays filed by its label, so it still shows under the
        // project either way.
        try {
          // File via first-class project_id; the helper resolves the picked
          // name to a project id, creating an empty project on demand when the
          // name is new or label-only.
          const moved = await moveConversationToProject(data.id, selectedProject);
          rememberedProjectId = moved.project_id ?? rememberedProjectId;
          if (moved?.project_id) createdCanvasId = moved.project_id;
          void queryClient.invalidateQueries({ queryKey: ["projects"] });
          // Refetch the target project folder's own paginated list so the new
          // session shows up immediately (the folder fetches via
          // useProjectSessions, separate from the global conversations list).
          void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
        } catch {
          // Non-fatal: the create already stamped the `omni_project` label, so
          // the session stays filed under its project by label even if this
          // `project_id` promotion fails — the sidebar's dual-read grouping
          // still shows it under the project.
        }
      }
      if (selectedProject) {
        // Keep the project-list cache ahead of the persisted target write. A
        // label-only project may have been promoted by the move above, while an
        // invalidation still exposes the old list for one render; without this
        // small overlay the target reconciler could misread that gap as delete.
        queryClient.setQueryData<ProjectSummary[]>(["projects"], (current = []) => {
          const project = {
            id: rememberedProjectId,
            name: selectedProject,
          };
          const withoutMatch = current.filter(
            (candidate) =>
              !(
                (rememberedProjectId !== null && candidate.id === rememberedProjectId) ||
                candidate.name === selectedProject
              ),
          );
          return [...withoutMatch, project];
        });
      }
      // Carry-over memory (K3): only a project session records, and only after
      // a successful create. The values are the ones the dialog showed and
      // sent; a sandbox create has no host to key on.
      if (
        rememberedProjectId !== null &&
        !sandboxSelected &&
        selectedHostId !== null &&
        effectiveAgentId !== null &&
        effectiveAgentId !== PENDING_AGENT_ID &&
        !smartRoutingHarnessSelected &&
        selectionHarness !== null
      ) {
        recordCallingLast(rememberedProjectId, selectedHostId, effectiveAgentId, {
          harness: selectionHarness,
          model: normalizedModelOverride,
          effort: normalizedReasoningEffort,
          speed: explicitSpeed,
        });
      }
      // A successful create becomes the remembered destination for every
      // global new-session entry point. First-class projects retain their id;
      // a legacy name-only folder is promoted when the Sidebar next observes
      // the project row created by the move above.
      writeNewSessionTarget(
        selectedProject
          ? {
              kind: "project",
              projectId: rememberedProjectId,
              projectName: selectedProject,
            }
          : { kind: "none" },
      );
      // Sandbox creates have no user-picked workspace to remember.
      if (!sandboxSelected) {
        writeLastCreatedWorkspace(selectedHostId, workspaceValue);
        addRecent(workspaceValue);
      }
      const launchedHarness = selectedNativeHarness ?? acpHarness;
      if (launchedHarness) {
        addRecentHarness(launchedHarness);
      } else if (selectedAgent && isSdkAgent(selectedAgent)) {
        // The standalone SDK products rank their own list, keyed by their
        // harness id (`claude-sdk` / `codex`) so the native Codex recents stay
        // untouched.
        if (selectedAgent.harness) addRecentSdkHarness(selectedAgent.harness);
      } else if (selectedAgent && selectedAgent.id !== PENDING_AGENT_ID) {
        // A composed built-in or saved Agent: the Agents group ranks by the id
        // the picker addresses it by. A pending upload has no stable id yet.
        addRecentAgent(selectedAgent.id);
      }
      if (!smartRoutingHarnessSelected && selectedAgent && selectedAgent.id !== PENDING_AGENT_ID) {
        addRecentPickerEntry(selectedAgent.id);
      }
      // Scope the recall entry to the new session id so ArrowUp surfaces it in
      // the freshly-opened chat. Sanitized text so recall reproduces what was sent.
      appendPromptHistoryEntry(initialPrompt, data.id);
      // The session was created — drop any draft a detour back to this
      // screen stashed, so the next visit starts clean.
      if (submittedLinkedPrompt !== null) {
        if (keptLinkedRef.current === submittedLinkedPrompt) keptLinkedRef.current = null;
        forgetKeptLinkedPrompt(siblingSourceId, submittedLinkedPrompt);
        submittedKeptPromptIds.delete(submittedLinkedPrompt.id);
      }
      if (!composerSeed && submittedDraftRevisionRef.current === draftState.revision) {
        writeLandingDraft(draftState, null);
      }

      if (siblingSource) updateNestedSessionDraft(queryClient, nestedProvisional.id, data.id);
      // `localConv` is set only when a real agent id was resolved up front.
      if (localConv !== null && effectiveAgentId !== null) {
        const tempConvId = localConv.tempConvId;
        promoteSessionDraft(localConv.tempConvId, data.id);
        // Hydrate the temp id, binding server-owned input or sending on older servers.
        hydrateLocalConversation(
          localConv.tempConvId,
          data.id,
          effectiveAgentId,
          initialPrompt,
          submittedFiles,
          localConv.pendingMsgTempId,
          skill,
          returnToCanvas
            ? (_to, options) => navigate(sessionLocation(data.id), options)
            : // Still on the temporary session's page: its requests, such as a cited file, move too.
              (to, options) => navigate(`${to}${window.location.search}`, options),
          () => stillViewingLocalSession(tempConvId),
          {
            project: localProject,
            composerParts: orderedPromptParts,
            initialInputAccepted: serverOwnsInitialInput,
          },
        );
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
      } else {
        // Server-first: a pending custom agent (or no client cache in tests).
        // Keep a browser delivery draft only when the create did not accept the input.
        recordOptimisticTitle(data.id, initialPrompt);
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
        if (floating) {
          // The panel opens the session in a main window and delivers the first message.
          floating.launch({
            sessionId: data.id,
            text: initialPrompt,
            skill,
            files: submittedFiles,
            ...(submittedFiles.length > 0 ? { composerParts: orderedPromptParts } : {}),
            inputAccepted: serverOwnsInitialInput,
          });
        } else {
          if (!serverOwnsInitialInput) {
            setPendingInitialPrompt(data.id, {
              text: initialPrompt,
              skill,
              files: submittedFiles,
              composerParts: orderedPromptParts,
            });
          }
          // Only the full chat delivers a pending prompt, so the project home hands off to it.
          if (
            (!onProjectHome || !serverOwnsInitialInput) &&
            onScreenRef.current &&
            window.location.href === createLocation
          ) {
            navigate(sessionLocation(data.id));
          }
        }
      }
      if (onProjectHome && onScreenRef.current) onSessionStarted?.();
    } catch {
      if (siblingSource && createdSessionId) {
        const stillViewing = localConv
          ? stillViewingLocalSession(localConv.tempConvId)
          : onScreenRef.current && window.location.href === createLocation;
        if (
          undeliveredPrompt &&
          (localConv === null || hasPendingLocalMessage(localConv.tempConvId))
        ) {
          setPendingInitialPrompt(createdSessionId, undeliveredPrompt);
        }
        if (localConv) removeLocalConversation(localConv.tempConvId);
        updateNestedSessionDraft(queryClient, nestedProvisional.id, createdSessionId);
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
        showToast("Session created, but setup didn't finish. Open the session to continue.");
        if (stillViewing) {
          navigate(sessionLocation(createdSessionId));
        }
        return;
      }
      const msg = "Couldn't reach the server. Check your connection and try again.";
      returnDraftToUser(localConv?.tempConvId);
      tearDownLocalConversation();
      // Toast when the landing screen is gone (navigate-first); inline otherwise.
      if (localConv !== null) showToast(msg);
      else setCreateError(msg);
    } finally {
      if (!creationNoted) noteSessionCreationFailed(creationAttempt);
      if (createAttemptRef.current === createAttempt) {
        createAttemptRef.current = null;
        setCreating(false);
      }
    }
  }

  const handleCreateRef = useRef(handleCreate);
  handleCreateRef.current = handleCreate;
  useEffect(() => {
    if (workflowToSend === null || message !== workflowToSend) return;
    setWorkflowToSend(null);
    void handleCreateRef.current();
  }, [workflowToSend, message]);

  const placeholderText = siblingSourceId
    ? "What should this agent work on?"
    : isMobileViewport
      ? "Describe a task..."
      : selectedProject
        ? `Start a new session in ${selectedProject}`
        : "Describe a task to start a new session…";

  const focusToken = (index: number) => {
    const label = files[index] ? labelOf(files[index]!) : undefined;
    if (label) focusTokenInComposer(tokenText(label), textareaRef.current, []);
  };

  const isCloudHostEntry = (host: Host) =>
    !!host.sandbox_provider || host.name.toLowerCase().includes("cloud");
  const isReconnectRow = (host: Host) =>
    host.status === "offline" && host.host_id === thisMachineHostId && canConnectThisMachine;
  // The panel hides offline hosts other than this Mac; the main window offers them.
  // The selected host stays listed (disabled while offline) so the chip's choice is visible.
  const pickable = (host: Host) =>
    !floating || host.host_id === selectedHostId || panelAllowsHost(panelHostId, host);
  const hidesOfflineHosts = offlineHosts.some((host) => !pickable(host));
  // Keep the selected host and this machine's reconnect action above the fold.
  const listedHosts = [
    ...onlineHosts,
    ...offlineHosts.filter((host) => host.host_id === selectedHostId || isReconnectRow(host)),
  ].filter(pickable);
  // Preserve /v1/hosts order: most recently updated first.
  const otherOfflineHosts = offlineHosts.filter(
    (host) => host.host_id !== selectedHostId && !isReconnectRow(host) && pickable(host),
  );
  const cloudHosts = listedHosts.filter(isCloudHostEntry);
  const localHosts = listedHosts.filter((host) => !isCloudHostEntry(host));
  const myMachines = allHosts.filter((host) => !isCloudHostEntry(host) && pickable(host));
  let myMachinesEmptyText: string | null = null;
  if (myMachines.length === 0) {
    myMachinesEmptyText = "No hosts connected yet.";
  } else if (!myMachines.some((host) => host.status === "online")) {
    myMachinesEmptyText = "No hosts online.";
  }
  const hasCloudOptions =
    managedSandboxesEnabled ||
    showDisabledSandboxWithDocs ||
    cloudHosts.length > 0 ||
    showArcaOption;
  const renderHostMenuItem = (host: Host) => {
    const reconnect = isReconnectRow(host);
    return (
      <div key={host.host_id} className="flex min-w-0 items-center gap-1">
        <DropdownMenuItem
          onSelect={() => {
            if (reconnect) pendingConnectRef.current = true;
            else selectHost(host.host_id);
          }}
          disabled={reconnect ? connectingThisMachine : host.status !== "online"}
          data-testid={
            reconnect
              ? "new-chat-landing-run-on-this-machine"
              : `new-chat-landing-host-${host.host_id}`
          }
          data-active={!sandboxSelected && host.host_id === selectedHostId ? "true" : undefined}
          title={`${host.name} — ${host.status}`}
          className={cn("mobile-touch-target min-w-0 flex-1", reconnect && "group")}
        >
          <HostOption
            host={host}
            cloud={isCloudHostEntry(host)}
            displayName={displayNameForHost(host, thisMachineLabelHostId, navigator.userAgent)}
            subtitle={host.host_id === arcaHostId ? "Arca instance" : undefined}
            action={
              reconnect ? (
                <span
                  className="inline-flex h-6 shrink-0 items-center rounded-md px-2 text-xs font-medium text-muted-foreground group-hover:text-foreground"
                  data-testid="new-chat-landing-use-this-machine"
                >
                  {connectingThisMachine ? <ConnectingText /> : "Use this machine"}
                </span>
              ) : undefined
            }
          />
        </DropdownMenuItem>
        {!reconnect && <HostTerminalLink host={host} inMenu />}
      </div>
    );
  };

  const mcpRegistryPicker = mcpRegistryEnabled ? (
    <McpRegistryLaunchPicker
      key="mcp-registry-picker"
      selected={mcpRegistryServices}
      catalog={mcpRegistryCatalog}
      disabled={creating}
      onAuthorizingChange={setMcpAuthorizing}
      onToggle={toggleMcpRegistryService}
    />
  ) : null;

  // The two compact triggers preserve the existing directory and worktree
  // actions while exposing their distinct state truthfully.
  const workspaceChip = (
    <ComposerWorkspaceTrigger
      kind="directory"
      label={noExecutionTargetSelected ? "No host selected" : visibleWorktreeHeader.repositoryLabel}
      iconOnly={noExecutionTargetSelected}
      icon={
        workspaceIsGit ? (
          <FolderGit2Icon
            className="size-3.5 shrink-0"
            data-testid="new-chat-landing-workspace-icon-git"
          />
        ) : (
          <FolderIcon
            className="size-3.5 shrink-0"
            data-testid="new-chat-landing-workspace-icon-folder"
          />
        )
      }
      aria-label={
        noExecutionTargetSelected
          ? "Working directory: No host selected"
          : `Working directory: ${visibleWorkspace || "Not selected"}`
      }
      tooltip={
        noExecutionTargetSelected
          ? "No host selected"
          : visibleWorkspace
            ? `Working directory: ${visibleWorkspace}`
            : "Working directory not selected"
      }
      menuOpen={workspacePopoverOpen}
      disabled={noExecutionTargetSelected || workspaceLoading}
      aria-busy={workspaceLoading || undefined}
      className={noExecutionTargetSelected || workspaceLoading ? "disabled:opacity-100" : undefined}
      data-testid="new-chat-landing-workspace-chip"
    />
  );

  const workspaceTrailingContent = (
    <>
      {mcpRegistryPicker}
      {onClose && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="ml-auto shrink-0 text-muted-foreground"
              aria-label="Close new session composer"
              onClick={onClose}
            >
              <XIcon />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Close</TooltipContent>
        </Tooltip>
      )}
    </>
  );
  const workspaceControls = (
    <NewChatWorkspaceControls disabled={creating}>
      {/* Keep the tray mounted while the execution target changes. */}
      <div
        className="mb-1.5 px-2 text-xs text-muted-foreground max-md:mb-0 max-md:px-3.5 max-md:pt-2.5"
        data-testid="new-chat-landing-project-line"
      >
        Project: <span className="text-foreground">{selectedProject || "No Project"}</span>
      </div>
      {sandboxSelected && (
        <ComposerWorkspaceBar
          key="workspace-controls"
          className="px-2 py-0.5 mobile-app:[--composer-context-padding-block:2px] md:h-[37px] md:px-3 md:py-1.5"
          data-testid="new-chat-landing-workspace-controls"
          trailingContent={workspaceTrailingContent}
        >
          {/* Sandbox repository chip — the sandbox counterpart of the
              working-directory chip. There is no filesystem to browse
              before the sandbox exists, so the workspace is specified as
              a git repository URL (+ optional branch) the server clones
              at create time. Blank = empty server-created workspace. */}
          <Popover open={sandboxRepoPopoverOpen} onOpenChange={setSandboxRepoPopoverOpen}>
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label={`Sandbox repositories: ${
                  sandboxRepoSelections.length > 0 ? sandboxRepoLabel : "None selected"
                }`}
                className="relative inline-flex h-6 min-w-10 mobile-touch-target mobile-app:h-auto max-w-[calc(50%-0.25rem)] cursor-pointer items-center gap-1 rounded-md border border-transparent bg-transparent px-1 text-xs leading-4 font-normal text-muted-foreground transition-colors hover:bg-muted hover:text-foreground md:min-w-11"
                data-testid="new-chat-landing-repo-chip"
              >
                <GitBranchIcon className="ui-icon" />
                <span
                  data-workspace-collapse-label=""
                  className={cn(
                    "min-w-0 truncate text-left",
                    COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
                  )}
                >
                  {sandboxRepoLabel}
                </span>
                <ChevronDownIcon className="size-3.5 shrink-0 opacity-60" />
              </button>
            </PopoverTrigger>
            <PopoverContent
              ref={sandboxRepoPopoverRef}
              align="start"
              side="top"
              className="w-96 mobile-app:max-w-[calc(100vw-1rem)] p-3"
              onOpenAutoFocus={(event) => {
                if (focusSandboxRepositoryIssue()) event.preventDefault();
              }}
              onPointerDownOutside={(event) => {
                if (
                  !sandboxRepoValid &&
                  submitTooltipTriggerRef.current?.contains(event.target as Node)
                ) {
                  event.preventDefault();
                }
              }}
            >
              <div className="flex flex-col gap-2">
                <div className="flex items-center gap-1.5">
                  <span className="text-sm font-medium text-foreground">
                    Repositories (optional)
                  </span>
                  {databricksGitCredentialsTooltipContent && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex size-4 items-center justify-center rounded-sm text-muted-foreground transition-colors hover:text-foreground"
                          aria-label="How to set up Databricks git credentials"
                        >
                          <CircleHelpIcon className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-64">
                        {databricksGitCredentialsTooltipContent}
                      </TooltipContent>
                    </Tooltip>
                  )}
                </div>
                <SandboxRepositoryPicker
                  selections={sandboxRepoSelections}
                  onChange={setSandboxRepoSelections}
                  maxRepos={maxSandboxRepos}
                  pendingUrl={pendingRepoUrl}
                  onPendingUrlChange={setPendingRepoUrl}
                />
                <p className="text-sm text-muted-foreground">
                  {maxSandboxRepos > 1
                    ? "Cloned into the sandbox at startup. Several repos are cloned side by side and the agent starts in the parent that holds them; pick one and it starts directly inside it. Leave empty for a blank workspace."
                    : "Cloned into the sandbox at startup as the working directory. Leave empty for a blank workspace."}
                </p>
              </div>
            </PopoverContent>
          </Popover>
          <SandboxProfilePicker
            provider={effectiveSandboxProvider}
            value={sandboxProfile}
            onChange={(profile) => {
              setSandboxProfile(profile);
              // Saved on pick, like the agent, harness and sandbox provider.
              if (profile) {
                writeLastSandboxProfile(profile.provider, profile.id);
                setSandboxProfilePicks((picks) => picks + 1);
              }
            }}
            rememberedProfileId={rememberedSandboxProfileId}
          />
        </ComposerWorkspaceBar>
      )}
      {!sandboxSelected && (
        <ComposerWorkspaceBar
          key="workspace-controls"
          className="px-2 py-0.5 md:h-[37px] md:px-3 md:py-1.5"
          data-testid="new-chat-landing-workspace-controls"
          trailingContent={workspaceTrailingContent}
        >
          {workspaceLoading && cachedWorkspace === null && (
            <NewChatPickerLoading
              label="Loading working directory"
              testId="new-chat-landing-workspace-loading"
              className="h-6 md:h-6"
            />
          )}
          <Popover open={workspacePopoverOpen} onOpenChange={setWorkspacePopoverOpen}>
            {(!workspaceLoading || cachedWorkspace !== null) && (
              <PopoverTrigger asChild>{workspaceChip}</PopoverTrigger>
            )}
            <PopoverContent
              align="start"
              sideOffset={4}
              className="w-[31rem] max-w-[calc(100vw-2rem)] gap-1 p-1.5"
            >
              {recent.length > 0 && (
                <>
                  <div className="px-2 py-0.5 text-xs font-medium text-muted-foreground">
                    Recents
                  </div>
                  <RecentWorkspaceList
                    hostId={selectedHostId}
                    paths={recent}
                    selectedPath={workspaceTrimmed}
                    onSelect={(path) => {
                      workspaceFromConfigRef.current = false;
                      setWorkspace(path);
                      addRecent(path);
                      setWorkspacePopoverOpen(false);
                    }}
                    onBrowse={(path) => {
                      setWorkspacePopoverOpen(false);
                      setWorkspacePickerInitialPath(isNavigablePath(path) ? path : undefined);
                      setWorkspacePickerOpen(true);
                    }}
                  />
                  <div className="my-1 h-px bg-border" />
                </>
              )}
              <MenuItem asChild density="compact">
                <button
                  type="button"
                  className="w-full text-left"
                  onClick={() => {
                    setWorkspacePopoverOpen(false);
                    setWorkspacePickerInitialPath(
                      isNavigablePath(workspaceTrimmed) ? workspaceTrimmed : undefined,
                    );
                    setWorkspacePickerOpen(true);
                  }}
                  data-testid="new-chat-landing-workspace-open-folder"
                >
                  <FolderOpenIcon
                    className="size-4 shrink-0 text-muted-foreground"
                    data-testid="new-chat-landing-workspace-open-folder-icon"
                  />
                  Open folder
                </button>
              </MenuItem>
            </PopoverContent>
          </Popover>
          {/* Worktree selection stays a separate real action from the directory picker. */}
          {(!workspaceLoading || cachedWorkspace !== null) &&
            (noExecutionTargetSelected || workspaceIsGit) && (
              <Popover open={worktreePopoverOpen} onOpenChange={setWorktreePopoverOpen}>
                <PopoverTrigger asChild>
                  <ComposerWorkspaceTrigger
                    kind="worktree"
                    label={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : visibleWorktreeHeader.branchLabel
                    }
                    iconOnly={noExecutionTargetSelected}
                    aria-label={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : visibleWorktreeHeader.branchDescription
                    }
                    tooltip={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : workspaceLoading || worktreeControlAvailable
                          ? visibleWorktreeHeader.branchDescription
                          : "Choose a Git working directory to use worktrees"
                    }
                    menuOpen={worktreePopoverOpen}
                    disabled={
                      noExecutionTargetSelected || workspaceLoading || !worktreeControlAvailable
                    }
                    aria-busy={workspaceLoading || undefined}
                    className={workspaceLoading ? "disabled:opacity-100" : undefined}
                    data-testid="new-chat-landing-branch-chip"
                  />
                </PopoverTrigger>
                <PopoverContent
                  align="start"
                  collisionPadding={16}
                  className="flex max-h-[var(--radix-popover-content-available-height)] w-[min(20rem,calc(100vw-2rem))] flex-col gap-0 overflow-hidden rounded-xl p-2"
                >
                  <div className="flex min-h-0 flex-1 flex-col gap-0">
                    <div
                      className="flex min-h-0 flex-1 flex-col"
                      role="radiogroup"
                      aria-label="Choose a worktree"
                    >
                      <MenuItem
                        asChild
                        active={branchName.trim() === "" && activeWorktree === null}
                        density="compact"
                      >
                        <label
                          className={cn("cursor-pointer", WORKTREE_RADIO_SELECTOR_ROW_CLASS)}
                          data-testid="new-chat-landing-no-worktree-option"
                        >
                          <input
                            type="radio"
                            name="new-chat-existing-worktree"
                            checked={branchName.trim() === "" && activeWorktree === null}
                            onChange={() => {
                              workspaceFromConfigRef.current = false;
                              if (activeWorktree !== null && mainWorktree !== null) {
                                setWorkspace(mainWorktree.path);
                              }
                              setBranchName("");
                              setAutoSeededBranch("");
                              setWorktreePopoverOpen(false);
                            }}
                            className={cn(
                              "size-4 shrink-0 accent-primary",
                              WORKTREE_RADIO_SELECTOR_INPUT_CLASS,
                            )}
                          />
                          <span className="font-normal text-foreground">No worktree</span>
                        </label>
                      </MenuItem>
                      {linkedWorktrees.length > 0 && (
                        <>
                          <div className="my-1 h-px shrink-0 bg-border" />
                          <div
                            className="flex min-h-0 flex-1 flex-col"
                            data-testid="new-chat-landing-worktree-section"
                          >
                            <span
                              className="shrink-0 px-2 py-1 text-xs font-medium leading-4 text-muted-foreground"
                              data-testid="new-chat-landing-worktree-heading"
                            >
                              Worktrees
                            </span>
                            <div
                              className="flex min-h-0 max-h-80 flex-1 flex-col gap-px overflow-y-auto [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-border [&::-webkit-scrollbar-track]:bg-transparent"
                              data-testid="new-chat-landing-worktree-dropdown"
                            >
                              <TooltipProvider>
                                {linkedWorktrees.map((worktree) => (
                                  <WorktreeRadioRow
                                    key={worktree.path}
                                    worktree={worktree}
                                    checked={
                                      branchName.trim() === "" &&
                                      activeWorktree?.path === worktree.path
                                    }
                                    name="new-chat-existing-worktree"
                                    onSelect={() => {
                                      workspaceFromConfigRef.current = false;
                                      setWorkspace(worktree.path);
                                      setBranchName("");
                                      setAutoSeededBranch("");
                                      setWorktreePopoverOpen(false);
                                    }}
                                    testId="new-chat-landing-worktree-option"
                                    variant="selector"
                                  />
                                ))}
                              </TooltipProvider>
                            </div>
                          </div>
                        </>
                      )}
                    </div>
                    <div className="my-1 h-px shrink-0 bg-border" />
                    <label
                      htmlFor="landing-branch-name"
                      className="shrink-0 px-2 py-1 text-sm leading-5 text-muted-foreground"
                    >
                      New
                    </label>
                    <div className="relative flex shrink-0 flex-col">
                      <input
                        id="landing-branch-name"
                        type="text"
                        value={branchName}
                        onChange={(e) => setBranchName(e.target.value)}
                        placeholder="feature/my-branch"
                        // Suppress the browser's native autofill dropdown so it
                        // doesn't overlay our worktree combobox. `off` alone is
                        // ignored by some browsers, so also disable spellcheck /
                        // autocorrect and give it an unrecognized name.
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="off"
                        spellCheck={false}
                        name="omnigent-worktree-branch"
                        // pr-9 leaves room for the generate button overlaid at
                        // the right edge.
                        className="rounded-md border border-input bg-background py-2 pr-9 pl-3 text-sm outline-none transition-colors focus-visible:border-ring"
                        data-testid="new-chat-landing-branch-input"
                      />
                      {/* Fill a unique branch name for a throwaway worktree.
                        onMouseDown so it fires before the input's blur closes
                        the combobox and preventDefault keeps focus on the
                        input. */}
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          generateBranchName();
                        }}
                        title="Generate a unique branch name"
                        aria-label="Generate a unique branch name"
                        className="absolute top-0 right-0 flex h-9 w-9 items-center justify-center text-muted-foreground transition-colors hover:text-foreground"
                        data-testid="new-chat-landing-branch-generate"
                      >
                        <ShuffleIcon className="size-4" />
                      </button>
                    </div>
                    {branchName.trim() !== "" && (
                      <input
                        type="text"
                        value={baseBranch}
                        onChange={(e) => setBaseBranch(e.target.value)}
                        placeholder="Base branch (defaults to current)"
                        aria-label="Base branch"
                        className="shrink-0 rounded-md border border-input bg-background px-3 py-2 text-sm outline-none transition-colors focus-visible:border-ring"
                        data-testid="new-chat-landing-base-branch-input"
                      />
                    )}
                  </div>
                </PopoverContent>
              </Popover>
            )}
        </ComposerWorkspaceBar>
      )}
    </NewChatWorkspaceControls>
  );

  // The chord the panel advertises beside Send, in ARIA's spelling.
  const sendKeyShortcuts = submitWithModEnter ? `${ARIA_MOD_KEY}+Enter` : "Enter";
  let composerAppearance: "panel" | "glass" | "default" = "default";
  if (floating) composerAppearance = "panel";
  else if (isMobileViewport) composerAppearance = "glass";
  // The panel's prompt sits under the window's top edge, so suggestions open below it.
  const suggestionPlacement = floating ? "below" : "above";

  const composerCardRef = useRef<HTMLDivElement | null>(null);
  const promptSnippets = usePromptSnippets();
  const [promptSnippetsOpen, setPromptSnippetsOpen] = useState(false);
  const savedSnippetSelectionRef = useRef<{ start: number; end: number } | null>(null);

  const openPromptSnippetsPicker = () => {
    if (creating) return;
    const target = textareaRef.current;
    if (target?.isConnected && (focusedFieldRef.current || isComposerTargetFocused(target))) {
      savedSnippetSelectionRef.current = {
        start: target.selectionStart ?? target.value.length,
        end: target.selectionEnd ?? target.value.length,
      };
    } else {
      savedSnippetSelectionRef.current = null;
    }
    setPromptSnippetsOpen(true);
  };

  const insertPromptSnippet = (
    snippet: PromptSnippet,
    capturedSelection: { start: number; end: number } | null = null,
  ) => {
    if (creating) return;
    const target = textareaRef.current;
    const liveText =
      target?.isConnected && composerEngine === "codemirror" && !isComposerTextarea(target)
        ? target.value
        : message;
    let start: number;
    let end: number;
    if (capturedSelection) {
      start = Math.min(capturedSelection.start, liveText.length);
      end = Math.min(capturedSelection.end, liveText.length);
    } else if (target && (focusedFieldRef.current || isComposerTargetFocused(target))) {
      start = Math.min(target.selectionStart ?? liveText.length, liveText.length);
      end = Math.min(target.selectionEnd ?? liveText.length, liveText.length);
    } else {
      start = liveText.length;
      end = liveText.length;
    }
    const normalizedContent = snippet.content.replace(/\r\n?/g, "\n");
    const caret = start + normalizedContent.length;
    let applied = false;
    if (target?.isConnected) {
      // Focus on desktop before execCommand so insertText targets the composer,
      // not an exiting dialog search input, and preserves native undo. On mobile
      // (unfocused textarea), fall back to React state so we don't summon the
      // keyboard or leak execCommand into another element.
      if (!isMobileViewport && !isComposerTargetFocused(target)) {
        target.focus({ preventScroll: true });
      }
      if (!isComposerTextarea(target) || document.activeElement === target) {
        applied = insertComposerText(target, snippet.content, start, end, { separateUndo: true });
        if (applied && !isMobileViewport) {
          target.focus();
        }
      }
    }
    if (!applied) {
      setMessage(liveText.slice(0, start) + normalizedContent + liveText.slice(end));
      pendingCaretRef.current = { caret };
      if (!isMobileViewport) {
        requestAnimationFrame(() => textareaRef.current?.focus());
      }
    }
    if (!isMobileViewport) {
      focusedFieldRef.current = true;
    }
  };

  usePromptSnippetHotkeys({
    enabled: !creating,
    pickerOpen: promptSnippetsOpen,
    snippets: promptSnippets,
    containerRef: composerCardRef,
    paletteSourceId: "new-chat-prompt-snippets",
    onTogglePicker: () => {
      if (promptSnippetsOpen) {
        savedSnippetSelectionRef.current = null;
        setPromptSnippetsOpen(false);
      } else {
        openPromptSnippetsPicker();
      }
    },
    onOpenPicker: openPromptSnippetsPicker,
    onInsertSnippet: (snippet) => insertPromptSnippet(snippet, null),
  });

  return (
    // Desktop keeps the centered composition; mobile docks the composer. The
    // project home floats just the composer over its board.
    <div
      ref={setLandingSurface}
      className={cn(
        "relative flex",
        floating
          ? "min-h-0 flex-1 overflow-y-auto"
          : !onProjectHome &&
              "min-h-0 flex-1 items-stretch justify-center md:items-center md:pb-24",
      )}
      data-testid="new-chat-landing"
      data-presentation={presentation.kind}
    >
      {/* Padding lives inside the 800px cap, so the composer surface reaches
          its shared 48rem column (800 − 32 = 768px) on desktop. px-4 (16px
          gutters) keeps the composer from feeling cramped against the
          viewport edges on phones. */}
      <div
        className={cn(
          "flex min-h-0 w-full flex-col md:select-none",
          floating
            ? "flex-1"
            : !onProjectHome &&
                "max-w-[800px] items-center px-4 pt-8 pb-[max(16px,env(safe-area-inset-bottom))] md:pb-16",
        )}
      >
        {/* The panel has its own header, so it shows no heading. */}
        {floating ? null : onProjectHome ? (
          isMobileViewport && workspaceControls
        ) : (
          /* On phones the heading yields its height first, so a long draft cannot
            push Send below the keyboard. */
          <div className="mb-6 flex w-full flex-1 flex-col items-center justify-center gap-3.5 max-md:min-h-0 max-md:overflow-hidden md:flex-none">
            {siblingSourceId ? (
              <div aria-hidden="true" className="flex h-16 shrink-0 items-center">
                <span className="flex size-14 items-center justify-center rounded-xl bg-tag-pink">
                  <PlusIcon className="size-6 text-brand-accent" />
                </span>
              </div>
            ) : selectedProject ? (
              // Landing inside a project: swap Otto's eyes for the project's
              // icon — the default pink folder, or a chosen emoji — and name the
              // project. Sized to Otto's h-16 box so the centered composer doesn't
              // shift when toggling between the two landings.
              <ProjectLandingIcon
                projectId={configProjectId}
                projectName={selectedProject}
                config={storedProjectConfig}
                // Gate editing until the config resolves: the PATCH replaces the
                // whole blob, so a write before the name→id and config have loaded
                // would wipe the project's other defaults. A label-only folder
                // (`configProjectId === null`) has no first-class config to lose.
                configReady={
                  !projectListLoading &&
                  (configProjectId === null || storedProjectConfig !== undefined)
                }
              />
            ) : (
              <BrandLogo variant="eyes" className="h-14 w-auto shrink-0" />
            )}
            {siblingSourceId || isMobileViewport || selectedProject || heading ? (
              <h1 className="min-w-0 break-words text-center text-[28px] md:text-[2.15em] font-normal tracking-[-0.05em] text-foreground line-clamp-2 sm:text-left">
                {siblingSourceId
                  ? "Add nested agent"
                  : isMobileViewport
                    ? "Start a new session in"
                    : selectedProject || heading}
              </h1>
            ) : null}
            {siblingSourceId && (
              <p
                className="max-w-full break-words text-center text-sm text-muted-foreground line-clamp-2"
                data-testid="sibling-composer-context"
              >
                A new conversation alongside{" "}
                <span className="font-medium text-foreground">
                  {siblingSource?.title?.trim() || "Untitled"}
                </span>
              </p>
            )}
            {isMobileViewport && workspaceControls}
          </div>
        )}
        {/* Drop cue, spanning the landing surface. */}
        {isDragActive && landingSurface ? <FileDropOverlay container={landingSurface} /> : null}
        <fieldset
          disabled={creating}
          className={cn(
            "relative flex min-w-0 flex-col gap-0",
            floating ? "min-h-0 w-full flex-1" : COMPOSER_COLUMN_WIDTH,
          )}
          data-testid="new-chat-landing-composer-surface"
        >
          {!isMobileViewport && workspaceControls}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void handleCreate();
            }}
            className={cn("relative z-30", floating && "flex min-h-0 flex-1 flex-col")}
          >
            {callingCatalogs?.find(
              (row) => row.host_id === selectedHostId && row.harness === acpHarness,
            )?.injects_prompt === false && (
              <div className="mb-2">
                <PromptNotSent
                  name={selectedAgent?.display_name ?? selectedAgent?.name ?? "This agent"}
                />
              </div>
            )}
            <ChatComposer
              ref={composerCardRef}
              engine={composerEngine}
              dictating={dictation.hasInterim}
              onActiveInputChange={bindTextarea}
              appearance={composerAppearance}
              hasContent={
                files.length > 0 ||
                mentionedItems.length > 0 ||
                mentionedSessions.length > 0 ||
                attachmentError !== null
              }
              keyboard={{ submitWithModEnter, preventsKeyboardSubmit }}
              className={cn(isDragActive && "ring-2 ring-ring ring-inset", highlight.cardClassName)}
              data-testid="new-chat-landing-composer"
              input={{
                ref: bindTextarea,
                value: message,
                ...highlight.input,
                mentionTokens,
                onSelect: (e) => {
                  slashCompletion.onSelectionChange(e.currentTarget);
                  setTailCaret(e.currentTarget.selectionStart);
                },
                onChange: (e) => {
                  noteMentionTextChange(e);
                  slashCompletion.onSelectionChange(e.currentTarget);
                  setMessage(e.currentTarget.value);
                  // A rejected attachment is never added, so there's no chip to
                  // remove and nothing else would ever clear this. Left sticky it
                  // reads as a blocker on a composer the user can actually submit.
                  if (attachmentError !== null) clearError();
                  // The refusal names the draft as typed, so any edit makes it stale.
                  if (createError === SHELL_MENTION_REFUSAL) setCreateError(null);
                  // Recompute the active "@"-mention from the caret each keystroke.
                  // Sessions are taggable for every agent; files need ``mentionEnabled``.
                  setMention(
                    detectMentionAt(
                      e.currentTarget.value,
                      e.currentTarget.selectionStart ?? e.currentTarget.value.length,
                      sessionEntries.map((session) => session.title),
                    ),
                  );
                },
                onFocus: () => {
                  setInputFocused(true);
                  focusedFieldRef.current = true;
                  // From here the textarea's caret is one the user placed, so
                  // dictation inserts there instead of at the end of the draft.
                  dictation.noteFocus();
                },
                onBlur: () => {
                  // Menu rows preventDefault on mousedown so selecting one keeps focus.
                  setInputFocused(false);
                  dismissMention();
                },
                onKeyDown: (e, { shouldSubmitFromKeyboard, shouldPreferSendOverCompletion }) => {
                  // A collapsed caret at a token's edge deletes it whole.
                  if (
                    (e.key === "Backspace" || e.key === "Delete") &&
                    !e.metaKey &&
                    !e.ctrlKey &&
                    !e.altKey &&
                    !e.shiftKey &&
                    e.currentTarget.selectionStart === e.currentTarget.selectionEnd
                  ) {
                    const outcome = deleteTokenAt(
                      e.currentTarget,
                      message,
                      e.currentTarget.selectionStart ?? 0,
                      e.key,
                      files,
                    );
                    if (outcome !== null) {
                      e.preventDefault();
                      if (!outcome.applied) {
                        setMessage(outcome.text);
                        pendingCaretRef.current = { caret: outcome.caret };
                      }
                      return;
                    }
                  }
                  // "@"-mention menu navigation (shared useMentionBrowser) —
                  // mutually exclusive with the slash menu (a token can't be both)
                  // and takes priority over submission.
                  if (!shouldPreferSendOverCompletion && handleMentionKeyDown(e)) return;
                  if (handleTokenBackspace(e)) return;

                  // Slash-completion menu keys (shared useSlashCompletion) —
                  // navigate, complete, or dismiss; takes priority over
                  // submission (same UX as the in-session composer).
                  if (slashCompletion.handleKey(e, { shouldPreferSendOverCompletion })) return;

                  if (shouldSubmitFromKeyboard) {
                    e.preventDefault();
                    // The mention menu is briefly closed while its listing loads;
                    // swallow Enter so the in-progress "@dir/" token isn't sent.
                    if (mentionListingPending) return;
                    void handleCreate();
                  }
                },
                onPaste,
                placeholder: pillSkills.length > 0 ? "" : placeholderText,
                "aria-label": placeholderText,
                rows: 1,
                autoFocus: !isMobileViewport,
                "data-testid": "new-chat-landing-input",
                className: cn(highlight.input.className),
              }}
              slots={{
                inputBackdrop: highlight.backdrop,
                beforeInput: (
                  <>
                    {/* Skill suggestions — floats above the composer box. */}
                    {slashCompletion.open && (
                      <SlashCommandMenu
                        query={slashCompletion.query}
                        activeIndex={slashCompletion.index}
                        placement={suggestionPlacement}
                        onSelect={applySlashSelection}
                        commands={slashCompletion.commands}
                        builtinNames={slashCompletion.builtinNames}
                        labels={slashCompletion.labels}
                        skillsStatus={skillsStatus}
                        skillsWarnings={skillsWarnings}
                        skillsUnavailableMessage={skillsUnavailableMessage}
                        onRetrySkills={() => void refreshSkills()}
                      />
                    )}
                    {/* "@"-file-mention browser — native terminal agents with a workspace */}
                    {(mentionOpen || mentionListingPending) && (
                      <FileMentionMenu
                        currentDir={mentionDir}
                        query={mention?.query ?? ""}
                        fileQuery={mentionFilter}
                        activeIndex={mentionIndex}
                        placement={suggestionPlacement}
                        entries={mentionEntries}
                        loading={mentionListingPending}
                        onOpenDir={openMentionDir}
                        onAttach={attachMention}
                        sessionMenu={sessionMenu}
                        onAttachSession={attachSession}
                      />
                    )}
                  </>
                ),
                inputHint: (
                  <>
                    {highlight.hint}
                    {/* Gated on an empty draft so it reads as the placeholder.
                  pointer-events-none lets clicks fall through to focus the
                  textarea; the pills themselves opt back in. */}
                    {pillSkills.length > 0 && message.length === 0 && (
                      <div className="pointer-events-none absolute inset-x-3 top-3 flex flex-wrap items-center gap-2 max-md:inset-x-4 max-md:top-4">
                        <span className="composer-input-text text-ui text-muted-foreground">
                          {isMobileViewport ? placeholderText : "Describe a task, or try a skill"}
                        </span>
                        <SkillPills skills={pillSkills} onPick={applySkillPill} />
                      </div>
                    )}
                  </>
                ),
                attachments: (
                  <>
                    {/* Hidden file input for the attach button. */}
                    <input
                      ref={fileInputRef}
                      type="file"
                      multiple
                      accept={fileAccept}
                      className="hidden"
                      data-testid="new-chat-landing-file-input"
                      onChange={(e) => {
                        floating?.onFilePicker("closed");
                        if (e.target.files) {
                          addFiles(Array.from(e.target.files));
                          // Reset so the same file can be re-selected.
                          e.target.value = "";
                        }
                      }}
                    />
                    {/* Pending attachments — image thumbnails (click to view) + file rows. */}
                    <ComposerAttachments
                      files={files}
                      onRemove={removeFile}
                      badges={attachmentBadges({ quotes: [], text: message }, files)}
                      activeIndex={activeTokenIndex}
                      onTileHover={setHoveredFileIndex}
                      onBadgeClick={focusToken}
                    />
                    {/* Rejected-attachment feedback: unsupported type or too large */}
                    {attachmentError !== null && (
                      <ComposerFeedbackRow
                        tone="error"
                        data-testid="new-chat-landing-attachment-error"
                      >
                        {attachmentError}
                      </ComposerFeedbackRow>
                    )}
                    {/* No own bg — the pill paints the surface. An explicit bg-card
                here would also catch the .dark .bg-card glass rule (border +
                shadow) and visually split the pill in half. */}
                  </>
                ),
              }}
              actions={{
                leading: (
                  <>
                    <div className="flex shrink-0 items-center">
                      <ComposerAddMenu
                        testIdPrefix="new-chat-landing"
                        disabled={creating}
                        onAttach={() => {
                          // The panel stays up while the native picker is open.
                          floating?.onFilePicker("open");
                          fileInputRef.current?.click();
                        }}
                        onPlan={
                          directModeOptions.some((mode) => mode.value === "plan")
                            ? () => selectDirectMode("plan")
                            : toggleCodexPlanMode
                        }
                        planActive={
                          (supportsPermissionMode && permissionMode === "plan") ||
                          (supportsCursorMode && cursorExecMode === "plan") ||
                          (codexPlanModeSelectable && codexPlanMode)
                        }
                        planLabel={codexPlanModeSelectable ? codexPlanToggleLabel : undefined}
                        planUnavailableReason={
                          selectedNativeHarness === "codex-native"
                            ? !codexPlanLaunchEnabled
                              ? "This server does not support starting Codex in Plan mode"
                              : effectiveAgentId === PENDING_AGENT_ID
                                ? "Turn Plan mode on after this custom agent's session starts"
                                : undefined
                            : undefined
                        }
                        projects={projectList ?? []}
                        onProjectSelect={(name) => {
                          if (composerSeed) {
                            setEmbeddedProject(name);
                            requestAnimationFrame(() => textareaRef.current?.focus());
                            return;
                          }
                          if (projectHomeName !== undefined) {
                            navigate(projectHomePath(name));
                          } else {
                            const params = new URLSearchParams(searchParams);
                            params.set("project", name);
                            navigate(`/?${params.toString()}`);
                          }
                          requestAnimationFrame(() => textareaRef.current?.focus());
                        }}
                        onWorkflow={canStartWorkflow ? openWorkflowDialog : undefined}
                        savedWorkflows={savedWorkflows.workflows}
                        workflowPagination={savedWorkflows.pagination}
                        onRunSavedWorkflow={
                          canStartWorkflow
                            ? (workflow) => openWorkflowDialog(undefined, workflow)
                            : undefined
                        }
                        onOpen={savedWorkflows.refresh}
                      />
                      {canStartWorkflow && (
                        <WorkflowDialog
                          open={workflowDialogOpen}
                          onOpenChange={setWorkflowDialogOpen}
                          // The draft becomes the description, since the workflow replaces it.
                          initialDescription={workflowDialogDescription ?? message}
                          savedWorkflow={savedWorkflowToRun}
                          onRunWorkflow={({ description, reviewPlanFirst, savedWorkflow }) => {
                            const text = savedWorkflow
                              ? savedWorkflowMessage(
                                  skillPrefix,
                                  savedWorkflow,
                                  description,
                                  reviewPlanFirst,
                                )
                              : workflowMessage(skillPrefix, description, reviewPlanFirst);
                            setMessage(text);
                            setWorkflowToSend(text);
                          }}
                        />
                      )}
                    </div>
                    <ComposerPromptSnippetsButton
                      open={promptSnippetsOpen}
                      onOpen={openPromptSnippetsPicker}
                      disabled={creating}
                      testIdPrefix="new-chat-landing"
                    />
                    {/* Host chip */}
                    <MobileHeaderControlPortal sessionId={null} popoverSlot="host">
                      <DropdownMenu
                        onOpenChange={(open) => {
                          setHostMenuOpen(open);
                          if (!open) setOfflineHostLimit(0);
                          // Run a requested "connect this machine" only once the menu
                          // has closed.
                          if (!open && pendingConnectRef.current) {
                            pendingConnectRef.current = false;
                            void connectThisMachine();
                          }
                          if (!open && pendingArcaConnectRef.current) {
                            pendingArcaConnectRef.current = false;
                            void connectArca();
                          }
                        }}
                      >
                        <ComposerMenuTooltip
                          menuOpen={hostMenuOpen}
                          content={<ComposerConfigTooltipRows rows={hostTooltipRows} />}
                          variant="session-info"
                          testId="new-chat-landing-host-tooltip"
                          className="shrink-0"
                          // Two short rows: size to the text, wrapping at the pill's width.
                          contentClassName="w-max max-w-64"
                        >
                          <DropdownMenuTrigger asChild>
                            <ComposerHostTrigger
                              appearance={isMobileViewport ? "header" : "composer"}
                              disabled={creating}
                              label={hostChipLabel}
                              status={
                                sandboxSelected ? undefined : (selectedHost?.status ?? "offline")
                              }
                              cloud={isCloudHost}
                              className={cn(
                                connectingThisMachine &&
                                  "w-auto gap-1 pr-2 after:animate-pulse after:text-xs after:font-normal after:content-['Connecting…']",
                              )}
                              testIdPrefix="new-chat-landing"
                              data-testid="new-chat-landing-host-chip"
                            />
                          </DropdownMenuTrigger>
                        </ComposerMenuTooltip>
                        <DropdownMenuContent
                          align="start"
                          sideOffset={6}
                          className="composer-host-menu min-w-[220px] max-w-[min(360px,calc(100vw-24px))]"
                          data-testid="new-chat-landing-host-menu"
                        >
                          {hasCloudOptions && (
                            <div className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75">
                              Cloud
                            </div>
                          )}
                          {/* Server-provisioned sandbox — only advertised when
                    /v1/info reports managed_sandboxes_enabled. Pinned
                    first, above the connected-host list. */}
                          {(managedSandboxesEnabled || showDisabledSandboxWithDocs) &&
                            (managedSandboxesEnabled ? (
                              sandboxProviderRows.map((provider, index) => (
                                <DropdownMenuItem
                                  key={provider ?? "default"}
                                  onSelect={() => selectSandbox(provider)}
                                  // First row keeps the original testid; later
                                  // rows get a scoped one.
                                  data-testid={
                                    index === 0
                                      ? "new-chat-landing-sandbox-option"
                                      : `new-chat-landing-sandbox-option-${provider}`
                                  }
                                  data-active={
                                    sandboxSelected && sandboxProvider === provider
                                      ? "true"
                                      : undefined
                                  }
                                  className="mobile-touch-target text-sm data-[active=true]:bg-muted dark:data-[active=true]:bg-muted/50"
                                >
                                  <span className="flex items-center gap-1">
                                    <span className="flex size-4 shrink-0 items-center justify-center">
                                      <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                                    </span>
                                    <span className="text-sm">{sandboxOptionLabel(provider)}</span>
                                  </span>
                                </DropdownMenuItem>
                              ))
                            ) : (
                              <DropdownMenuItem
                                aria-disabled="true"
                                onSelect={(e) => e.preventDefault()}
                                className="mobile-touch-target flex items-center justify-between px-2 py-1.5 text-sm text-muted-foreground opacity-60"
                                data-testid="new-chat-landing-sandbox-option-disabled"
                              >
                                <span className="flex items-center gap-1">
                                  <span className="flex size-4 shrink-0 items-center justify-center">
                                    <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                                  </span>
                                  <span className="text-sm">New Sandbox</span>
                                </span>
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <button
                                      type="button"
                                      className="inline-flex size-4 items-center justify-center rounded-sm text-muted-foreground/80 hover:text-foreground"
                                      aria-label="Why New Sandbox is unavailable"
                                      onClick={(e) => e.stopPropagation()}
                                      onKeyDown={(e) => {
                                        if (e.key === "Enter" || e.key === " ") e.stopPropagation();
                                      }}
                                    >
                                      <CircleHelpIcon className="size-3.5" />
                                    </button>
                                  </TooltipTrigger>
                                  <TooltipContent className="max-w-64">
                                    {newSandboxTooltipContent}
                                  </TooltipContent>
                                </Tooltip>
                              </DropdownMenuItem>
                            ))}
                          {cloudHosts.map(renderHostMenuItem)}
                          {showArcaOption && (
                            <DropdownMenuItem
                              className="mobile-touch-target"
                              onSelect={() => {
                                pendingArcaConnectRef.current = true;
                              }}
                              disabled={connectingArca}
                              data-testid="new-chat-landing-run-on-arca"
                            >
                              <span className="flex size-4 shrink-0 items-center justify-center">
                                <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                              </span>
                              <span>{connectingArca ? "Connecting to Arca…" : "Run on Arca"}</span>
                            </DropdownMenuItem>
                          )}
                          {hasCloudOptions && <DropdownMenuSeparator />}
                          <div className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75">
                            My machines
                          </div>
                          {localHosts.length === 0 &&
                            !showConnectThisMachine &&
                            myMachinesEmptyText && (
                              <div className="px-2 py-1.5 text-sm text-muted-foreground">
                                {myMachinesEmptyText}
                              </div>
                            )}
                          {localHosts.map(renderHostMenuItem)}
                          {/* Desktop shell, no active host and machine not listed:
                    show the disconnected local-machine state inline. */}
                          {showConnectThisMachine && (
                            <DropdownMenuItem
                              onSelect={() => {
                                pendingConnectRef.current = true;
                              }}
                              disabled={connectingThisMachine}
                              data-testid="new-chat-landing-run-on-this-machine"
                              className="mobile-touch-target group gap-1 text-sm"
                            >
                              <span className="flex size-4 shrink-0 items-center justify-center">
                                <span
                                  aria-hidden
                                  className="size-2 rounded-full border-[1.5px] border-muted-foreground"
                                />
                              </span>
                              <span className="min-w-0 flex-1 truncate text-sm">
                                {localMachineLabel(navigator.userAgent)}
                              </span>
                              <span
                                className="inline-flex h-6 shrink-0 items-center rounded-md px-2 text-xs font-medium text-muted-foreground group-hover:text-foreground"
                                data-testid="new-chat-landing-use-this-machine"
                              >
                                {connectingThisMachine ? <ConnectingText /> : "Use this machine"}
                              </span>
                            </DropdownMenuItem>
                          )}
                          {otherOfflineHosts.length > 0 && (
                            <>
                              <DropdownMenuSeparator />
                              <DropdownMenuItem
                                aria-expanded={offlineHostLimit > 0}
                                onSelect={(event) => {
                                  event.preventDefault();
                                  setOfflineHostLimit((limit) => (limit > 0 ? 0 : 5));
                                }}
                                className="mobile-touch-target text-muted-foreground"
                              >
                                {offlineHostLimit > 0 ? (
                                  <ChevronDownIcon className="size-4" />
                                ) : (
                                  <ChevronRightIcon className="size-4" />
                                )}
                                Offline hosts ({otherOfflineHosts.length})
                              </DropdownMenuItem>
                              {offlineHostLimit > 0 && (
                                <>
                                  <div
                                    role="group"
                                    aria-label="Offline hosts"
                                    className="max-h-48 overflow-y-auto"
                                  >
                                    {otherOfflineHosts
                                      .slice(0, offlineHostLimit)
                                      .map(renderHostMenuItem)}
                                  </div>
                                  {offlineHostLimit < otherOfflineHosts.length && (
                                    <DropdownMenuItem
                                      onSelect={(event) => {
                                        event.preventDefault();
                                        setOfflineHostLimit((limit) => limit + 5);
                                      }}
                                      className="mobile-touch-target text-muted-foreground"
                                    >
                                      Show more ({otherOfflineHosts.length - offlineHostLimit}{" "}
                                      remaining)
                                    </DropdownMenuItem>
                                  )}
                                </>
                              )}
                            </>
                          )}
                          {hidesOfflineHosts && (
                            <>
                              <DropdownMenuSeparator />
                              <div
                                className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75"
                                data-testid="new-chat-landing-offline-hosts-hint"
                              >
                                Offline hosts: open the main window to use them
                              </div>
                            </>
                          )}
                          {siblingMayUseOtherHosts && (
                            <>
                              <DropdownMenuSeparator />
                              {/* Persistent escape hatch: open the connect-a-host
                    instructions. Present even with zero hosts so a fresh user
                    is never stuck. */}
                              <DropdownMenuItem
                                onSelect={() => setConnectOpen(true)}
                                data-testid="new-chat-landing-connect-host"
                                className="mobile-touch-target composer-host-connect text-muted-foreground"
                              >
                                <PlusIcon className="size-4" />
                                Connect new host
                              </DropdownMenuItem>
                            </>
                          )}
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </MobileHeaderControlPortal>

                    <SessionControlPortal sessionId={null} slot="permission">
                      {noExecutionTargetSelected ? (
                        <ComposerPermissionPicker
                          label="Permission mode"
                          value="No host selected"
                          harness={selectedNativeHarness}
                          disabled
                          iconOnly
                          options={directModeOptions}
                          onSelect={selectDirectMode}
                          onEditTiers={() => navigate("/settings/agents?tab=permission")}
                          testIdPrefix="new-chat-landing"
                        />
                      ) : pickerLoading && !interactiveWhileLoading && cachedPermission === null ? (
                        <NewChatPickerLoading
                          label="Loading permissions"
                          testId="new-chat-landing-permission-loading"
                        />
                      ) : visiblePermissionRow ? (
                        <ComposerPermissionPicker
                          label={visiblePermissionRow.label}
                          value={visiblePermissionRow.value}
                          harness={selectionHarness}
                          selectedValue={
                            sdkHarness === "claude-sdk"
                              ? permissionMode
                              : sdkHarness === "codex"
                                ? approvalMode
                                : selectedNativeHarness === "claude-native"
                                  ? permissionMode
                                  : selectedNativeHarness === "codex-native"
                                    ? bypassSandbox
                                      ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE
                                      : approvalMode
                                    : selectedNativeHarness === "cursor-native"
                                      ? cursorExecMode
                                      : supportsAgyPermissionTier
                                        ? agySkipMode
                                        : selectedNativeHarness === "devin-native"
                                          ? devinPermissionMode
                                          : hasGenericPermissionMode
                                            ? permissionMode
                                            : undefined
                          }
                          loading={pickerLoading}
                          interactiveWhileLoading={interactiveWhileLoading}
                          options={directModeOptions}
                          onSelect={selectDirectMode}
                          onEditTiers={() => navigate("/settings/agents?tab=permission")}
                          testIdPrefix="new-chat-landing"
                        />
                      ) : null}
                    </SessionControlPortal>
                    {codexPlanModeSelectable && codexPlanMode && (
                      <span
                        data-testid="new-chat-landing-plan-mode"
                        className="inline-flex shrink-0 items-center gap-1 px-1 text-sm font-medium text-foreground"
                      >
                        <FileTextIcon className="ui-icon" />
                        <span>Plan mode</span>
                      </span>
                    )}

                    {/* The session's project membership (from a `?project=` landing)
                is shown in the hero heading instead of a tray chip; filing on
                create still uses `selectedProject`. */}
                  </>
                ),
                trailing: (
                  <>
                    {/* Create session, in the full screen space's menu: starts this session
                    as the Start button does, while the space stays full screen. */}
                    <SessionControlPortal sessionId={null} slot="create" inPlace={false}>
                      <div className="flex flex-col gap-2">
                        {createError && (
                          <p role="alert" className="text-xs text-destructive">
                            {createError}
                          </p>
                        )}
                        {spaceCreateDraftShown && (
                          <div
                            data-testid="space-create-session-draft"
                            data-space-draft-review
                            className="max-w-[min(36rem,calc(100vw-2rem))] rounded-md border bg-muted/50 p-2 text-sm"
                          >
                            <p className="mb-1 text-xs text-muted-foreground">
                              Create session sends this to your agent.
                            </p>
                            <p className="max-h-48 overflow-y-auto break-words whitespace-pre-wrap">
                              {message}
                            </p>
                          </div>
                        )}
                        {submitDisabledReason !== null && !creating && (
                          <p className="text-xs text-muted-foreground">{submitDisabledReason}</p>
                        )}
                        {submitDisabledReason === null &&
                          spaceCreateHarnessBlocker !== null &&
                          !creating && (
                            <p
                              className="text-xs text-muted-foreground"
                              data-testid="space-create-session-harness"
                            >
                              {spaceCreateHarnessBlocker} Pick another harness to start here.
                            </p>
                          )}
                        <Button
                          type="button"
                          size="sm"
                          className="w-full"
                          disabled={
                            creating ||
                            submitDisabledReason !== null ||
                            spaceCreateHarnessBlocker !== null
                          }
                          loading={creating}
                          data-testid="space-create-session"
                          onClick={() => void handleCreate()}
                        >
                          <PlusIcon className="size-4" aria-hidden />
                          Create session
                        </Button>
                      </div>
                    </SessionControlPortal>
                    {/* The harness New session will start, on the full screen space's Open
                    session button. */}
                    {selectedAgent && (
                      <SessionControlPortal sessionId={null} slot="icon" inPlace={false}>
                        {smartRoutingHarnessSelected ? (
                          <WandSparklesIcon aria-hidden="true" />
                        ) : (
                          <ComposerAgentIcon agent={selectedAgent} showSdkMark={false} />
                        )}
                      </SessionControlPortal>
                    )}
                    <MobileHeaderControlPortal sessionId={null} popoverSlot="harness">
                      <div className="flex min-w-0 items-center rounded-lg">
                        {/* One trigger combines the harness glyph with model / effort;
                    the selected entry's submenu owns run configuration. */}
                        <AgentHarnessPicker
                          appearance={isMobileViewport ? "header" : "composer"}
                          openNonce={modelPickerOpenNonce}
                          shortcutKeys={MODEL_PICKER_KEYS}
                          cyclePreview={
                            preview === "models"
                              ? modelSection
                              : preview === "efforts"
                                ? (effortSection ?? fusionSections?.[1])
                                : undefined
                          }
                          onDismissCyclePreview={dismissPreview}
                          agentEntries={visibleAgentEntries}
                          harnessEntries={visibleHarnessEntries}
                          blockedReasons={sandboxSelected ? sandboxBlockedReasons : undefined}
                          onPrefetchEntries={prefetchSandboxPreviews}
                          effectiveAgentId={effectiveAgentId}
                          agentLabel={
                            noExecutionTargetSelected &&
                            siblingMayUseOtherHosts &&
                            allHosts.some(
                              (candidate) => pickable(candidate) && candidate.status === "online",
                            )
                              ? "Select host"
                              : agentLabel
                          }
                          hasAgents={visibleAgentList.length > 0 || projectBlockedCount > 0}
                          curatedEntries={
                            curation.restrictToAgentNames.size > 0 ? visibleAgentList : undefined
                          }
                          projectBlockedCount={projectBlockedCount}
                          onOpenProjectSettings={
                            selectedProject !== "" ? () => setProjectSettingsOpen(true) : undefined
                          }
                          entriesFailed={agentsError}
                          loading={pickerLoading}
                          interactiveWhileLoading={pickerInteractiveWhileLoading}
                          disabledLabel={
                            noExecutionTargetSelected &&
                            !(
                              siblingMayUseOtherHosts &&
                              allHosts.some(
                                (candidate) => pickable(candidate) && candidate.status === "online",
                              )
                            )
                              ? "No host selected"
                              : undefined
                          }
                          cacheKey={pickerCacheKey}
                          host={harnessWarningHost}
                          defaultAgentId={
                            projectDefaultAgentId ??
                            (harnessWarningHost
                              ? (hostDefaultAgents[harnessWarningHost.host_id] ?? null)
                              : null)
                          }
                          onSelectHost={siblingMayUseOtherHosts ? selectHost : undefined}
                          onSelectAgent={handleSelectAgent}
                          onEditSavedAgent={handleEditSavedAgent}
                          onViewBuiltinAgent={setViewingBuiltinAgent}
                          leadHostByAgentId={savedAgentLeadHosts}
                          hosts={allHosts.filter(pickable)}
                          pendingAgent={pendingAgentAllowedOnTarget ? pendingAgent : null}
                          pendingAgentId={PENDING_AGENT_ID}
                          onSelectPending={handleSelectPending}
                          onCreateCustomAgent={() => setCreateAgentOpen(true)}
                          sandboxSelected={sandboxSelected}
                          triggerTooltip={
                            smartRoutingHarnessSelected ? AUTO_HARNESS_DESCRIPTION : undefined
                          }
                          triggerTooltipRows={
                            !smartRoutingHarnessSelected && harnessTriggerDetails.length > 0
                              ? harnessTriggerTooltipRows
                              : undefined
                          }
                          triggerDetails={harnessTriggerDetails}
                          triggerEffortLevel={triggerEffortLevel}
                          modelCatalogAvailability={modelCatalogAvailability}
                          triggerIcon={
                            selectedAgent ? (
                              <span
                                className={cn(
                                  "flex shrink-0 items-center justify-center",
                                  triggerIconShowsSdkMark
                                    ? isMobileViewport
                                      ? "h-5 min-w-5"
                                      : "h-4 min-w-4"
                                    : isMobileViewport
                                      ? "size-5"
                                      : "size-4",
                                )}
                                data-testid="new-chat-landing-agent-icon"
                              >
                                {smartRoutingHarnessSelected ? (
                                  <WandSparklesIcon className="size-4" aria-hidden="true" />
                                ) : (
                                  <ComposerAgentIcon
                                    agent={{
                                      ...selectedAgent,
                                      id: effectiveAgentId ?? selectedAgent.id,
                                    }}
                                    className={isMobileViewport ? "size-5" : undefined}
                                  />
                                )}
                              </span>
                            ) : null
                          }
                          selectedConfigContent={selectedConfigContent}
                          isEntryConfigurable={isEntryConfigurable}
                          entrySummaries={pickerEntrySummaries}
                          autoHarnessAvailable={smartRoutingHarnessAvailable}
                          autoHarnessActive={smartRoutingHarnessSelected}
                          onSelectAutoHarness={handleSelectSmartRoutingHarness}
                          contentClassName={COMPOSER_HARNESS_MENU_SIZE}
                          triggerClassName="text-ui leading-5"
                        />
                      </div>
                    </MobileHeaderControlPortal>
                    {speedHarness && !routingOn && (
                      <ComposerSpeedPicker
                        value={selectedSpeed}
                        options={pickerSpeedOptions}
                        onSelect={selectPickerSpeed}
                        disabled={creating || noExecutionTargetSelected || pickerLoading}
                        testIdPrefix="new-chat"
                      />
                    )}
                    <ComposerMicButton
                      className="size-8 md:size-7"
                      enableHotkey
                      disabled={creating}
                      onVoiceStart={() => {
                        handleVoiceStart();
                        dictation.beginTake();
                      }}
                      onVoiceDiscard={() => {
                        if (dictation.ownsDraft() || message === voiceSnapshotRef.current) {
                          handleVoiceDiscard();
                        }
                      }}
                      inputRef={textareaRef}
                      onTranscript={dictation.appendFinal}
                      onInterim={dictation.replaceInterim}
                      onReplaceTranscript={dictation.replaceTail}
                    />
                    {/* Plain ↵ adds a line in the panel, so its send chord stays in view. */}
                    {floating && (
                      <span className="px-1" data-testid="new-chat-landing-send-shortcut">
                        <CompactShortcutKeys keys={composerSendShortcutKeys(submitWithModEnter)} />
                      </span>
                    )}
                    <TooltipProvider>
                      <Tooltip
                        open={submitTooltipState !== "closed"}
                        onOpenChange={(open) =>
                          setSubmitTooltipState((current) =>
                            current === "pinned" ? current : open ? "open" : "closed",
                          )
                        }
                      >
                        <TooltipTrigger asChild>
                          <span
                            ref={submitTooltipTriggerRef}
                            role={submitDisabledReason !== null ? "group" : undefined}
                            tabIndex={submitDisabledReason !== null ? 0 : -1}
                            aria-label={submitDisabledReason !== null ? "Start session" : undefined}
                            aria-disabled={submitDisabledReason !== null ? true : undefined}
                            onPointerDown={(event) => {
                              if (submitDisabledReason === null) return;
                              event.preventDefault();
                              handleBlockedSubmit();
                            }}
                            onKeyDown={(event) => {
                              if (
                                submitDisabledReason !== null &&
                                (event.key === "Enter" || event.key === " ")
                              ) {
                                event.preventDefault();
                                handleBlockedSubmit();
                              }
                            }}
                            onBlur={() => setSubmitTooltipState("closed")}
                            className={cn(
                              "inline-flex shrink-0 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring",
                              !canSubmit && "cursor-not-allowed",
                            )}
                          >
                            <ComposerSendButton
                              disabled={!canSubmit}
                              label={creating ? "Starting session" : "Start session"}
                              busy={creating}
                              aria-keyshortcuts={floating ? sendKeyShortcuts : undefined}
                              data-testid="new-chat-landing-submit"
                            />
                          </span>
                        </TooltipTrigger>
                        {submitDisabledReason != null ? (
                          <TooltipContent
                            className="border border-border bg-popover text-popover-foreground shadow-menu ring-1 ring-foreground/10"
                            data-testid="new-chat-landing-submit-error-tooltip"
                            onPointerDownOutside={(event) => {
                              if (submitTooltipTriggerRef.current?.contains(event.target as Node)) {
                                event.preventDefault();
                              } else {
                                setSubmitTooltipState("closed");
                              }
                            }}
                            onEscapeKeyDown={() => setSubmitTooltipState("closed")}
                          >
                            {submitDisabledReason}
                          </TooltipContent>
                        ) : !creating && !preventsKeyboardSubmit ? (
                          <KeyboardShortcutTooltipContent
                            label="Start session"
                            keys={composerSendShortcutKeys(submitWithModEnter)}
                          />
                        ) : null}
                      </Tooltip>
                    </TooltipProvider>
                  </>
                ),
                testId: "new-chat-landing-actions",
                leadingTestId: "new-chat-landing-left-controls",
                trailingTestId: "new-chat-landing-right-controls",
              }}
            />
          </form>
          {/* The notices' 4px top gap completes the 32px session status slot.
              Sized, not display-toggled: a display flip in this fieldset on resize
              leaves the action row's children unrendered (Chromium). */}
          <div
            aria-hidden="true"
            className="h-7 shrink-0 md:h-0"
            data-testid="new-chat-landing-status-space"
          />
          <WorkspacePickerDialog
            open={workspacePickerOpen}
            onOpenChange={setWorkspacePickerOpen}
            hostId={selectedHostId}
            initialPath={workspacePickerInitialPath}
            description="Choose a folder for the new session."
            onConfirm={(path) => {
              workspaceFromConfigRef.current = false;
              setWorkspace(path);
              addRecent(path);
            }}
            occupancyForPath={
              !shouldCreateWorktree
                ? (absolutePath) =>
                    occupancyByDir.get(normalizeWorkspacePath(absolutePath) ?? "") ?? 0
                : undefined
            }
          />
          <PromptSnippetsPicker
            open={promptSnippetsOpen}
            onOpenChange={setPromptSnippetsOpen}
            onCancel={() => {
              savedSnippetSelectionRef.current = null;
            }}
            draftText={message}
            onInsertSnippet={(snippet) => {
              const captured = savedSnippetSelectionRef.current;
              savedSnippetSelectionRef.current = null;
              insertPromptSnippet(snippet, captured);
            }}
            isMobile={isMobileViewport}
          />
        </fieldset>
        <div
          className="mt-1 flex w-full flex-col gap-1 max-md:empty:hidden"
          data-testid="new-chat-landing-notices"
        >
          <NewChatChoiceNotice
            host={selectedHostId}
            agent={effectiveAgentId}
            model={pickedModel}
            enabled={!sandboxSelected && !autoRoutingSelected}
          />
          {supportsAgyPermissionTier &&
            !autoRoutingSelected &&
            agySkipMode === AGY_NATIVE_FULL_PERMISSION_TIER && (
              <div
                role="alert"
                data-testid="new-chat-landing-agy-skip-banner"
                className="flex items-start gap-1.5 rounded-md border border-destructive bg-destructive/10 px-2 py-1.5 text-xs font-medium leading-relaxed text-destructive"
              >
                <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
                <span>Full access bypasses tier approvals and risk rules for this session.</span>
              </div>
            )}
          {/* Warn (don't block) when the selected agent's harness isn't
              configured on the selected host — the host re-checks at
              launch, so submitting surfaces a specific error if it
              really can't run. Normal-flow directly under the composer
              (like the createError line below) so it reads as part of it. */}
          {selectedAgentUnconfigured && (
            <HarnessSetupNotice
              agentName={selectedAgent?.display_name}
              hostName={harnessWarningHost?.name}
              harness={selectedAgent?.harness ?? null}
              reason={harnessUnavailableReasonOnHost(selectedAgent?.harness, harnessWarningHost)}
              featureEnabled={harnessInstallEnabled}
              onSetup={() =>
                setSetupTarget({
                  agentName: selectedAgent?.display_name,
                  nativeAgent: nativeCodingAgentForAvailableAgent(selectedAgent),
                  harness: selectedAgent?.harness ?? null,
                  host: harnessWarningHost,
                })
              }
            />
          )}

          {/* Same slot, same styling as the readiness notice above: the host
              switch took Smart Routing away, so say so instead of quietly
              leaving a different agent selected. Suppressed while the
              readiness notice is up — one slot, and "set up this harness" is
              the more actionable of the two. */}
          {smartRoutingDropped && !selectedAgentUnconfigured && (
            <p
              className="flex items-center gap-2 pl-2 text-xs text-amber-600 dark:text-amber-500"
              data-testid="new-chat-landing-smart-routing-dropped"
            >
              <TriangleAlertIcon className="size-3.5 shrink-0" />
              <span>
                {smartRoutingDroppedMessage(smartRoutingDropped, {
                  hostName: harnessWarningHost?.name,
                  fallbackAgentName: selectedAgent?.display_name,
                })}
              </span>
            </p>
          )}

          {/* Host switch replaced a touched pick with the new host's default
              (D30) — name the field so the swap is never silent. */}
          {callingSeedNotices.length > 0 && !selectedAgentUnconfigured && (
            <div
              className="flex flex-col gap-1 pl-2 text-xs text-amber-600 dark:text-amber-500"
              data-testid="new-chat-landing-calling-notice"
            >
              {callingSeedNotices.map((notice) => (
                <p key={notice} className="flex items-center gap-2">
                  <TriangleAlertIcon className="size-3.5 shrink-0" />
                  <span>{notice}</span>
                </p>
              ))}
            </div>
          )}

          {/* A project default the cached catalog does not offer. Advisory:
              the create still goes through with the shown (explicit) values. */}
          {callingSeedProblems.length > 0 && (
            <div
              className="flex flex-col gap-1 pl-2 text-xs text-amber-600 dark:text-amber-500"
              data-testid="new-chat-landing-calling-problems"
            >
              {callingSeedProblems.map((problem) => (
                <p key={`${problem.field}:${problem.message}`} className="flex items-center gap-2">
                  <TriangleAlertIcon className="size-3.5 shrink-0" />
                  <span>{problem.message}</span>
                </p>
              ))}
            </div>
          )}

          {automaticHarnessFallback?.candidate && automaticHarnessFallback.rejectedPreference && (
            <p
              className="flex items-center gap-2 pl-2 text-xs text-amber-600 dark:text-amber-500"
              data-testid="new-chat-landing-harness-fallback"
            >
              <TriangleAlertIcon className="size-3.5 shrink-0" />
              <span>
                {automaticHarnessFallback.rejectedPreference.readiness.explanation?.label ??
                  "Preferred harness unavailable"}
                . Using {automaticHarnessFallback.candidate.value.display_name} instead. You can
                choose another harness from the picker.
              </span>
            </p>
          )}

          {sandboxCatalogError && (
            <p
              className="flex flex-wrap items-center gap-x-1.5 text-sm text-destructive"
              role="alert"
            >
              <span>{sandboxCatalogError}</span>
              {sandboxCatalogError.includes("Connect Databricks") && (
                <button
                  type="button"
                  className="underline underline-offset-2 hover:no-underline"
                  onClick={() => openAppPage("/settings/integrations")}
                  data-testid="sandbox-catalog-error-integrations-link"
                >
                  Go to Integrations
                </button>
              )}
            </p>
          )}
          {sandboxProfileError && (
            <p className="text-sm text-muted-foreground" role="status">
              {sandboxProfileError}
            </p>
          )}
          {pickerSelectionError && (
            <p className="mt-3 text-sm text-destructive" role="alert">
              {pickerSelectionError}
            </p>
          )}
          {createError && (
            <p className="text-sm text-destructive" data-testid="new-chat-landing-error">
              {createError}
            </p>
          )}

          {connectError && (
            <p
              className="flex flex-wrap items-center gap-x-1.5 text-sm text-destructive select-text"
              data-testid="new-chat-landing-connect-error"
            >
              <span>{renderTextWithInlineCode(connectError)}</span>
              <button
                type="button"
                className="underline underline-offset-2 hover:no-underline disabled:opacity-60"
                onClick={() => void connectThisMachine()}
                disabled={connectingThisMachine}
                data-testid="new-chat-landing-connect-error-retry"
              >
                Try again
              </button>
            </p>
          )}

          {arcaError && (
            <p
              className="flex flex-wrap items-center gap-x-1.5 text-sm text-destructive"
              data-testid="new-chat-landing-arca-error"
            >
              <span>{arcaError}</span>
              <button
                type="button"
                className="underline underline-offset-2 hover:no-underline disabled:opacity-60"
                onClick={() => void connectArca()}
                disabled={connectingArca}
                data-testid="new-chat-landing-arca-error-retry"
              >
                Try again
              </button>
            </p>
          )}
        </div>
        {hasNoSessions && !floating && !importPromptDismissed ? (
          <div className="mt-5 flex items-center justify-center gap-2">
            <Button
              variant="outline"
              className="mobile-touch-target mobile-app:h-auto"
              onClick={() => navigate("/settings/import")}
              data-testid="landing-import-sessions"
            >
              Import your recent sessions
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="mobile-touch-target text-muted-foreground"
              aria-label="Dismiss import suggestion"
              onClick={() => {
                setImportPromptDismissed(true);
                try {
                  localStorage.setItem(LANDING_IMPORT_DISMISSED_STORAGE_KEY, "true");
                } catch {
                  // Dismissal still works when browser storage is unavailable.
                }
              }}
            >
              <XIcon className="size-4" aria-hidden="true" />
            </Button>
          </div>
        ) : null}
      </div>

      {poweredBy ? (
        <footer className="pointer-events-none absolute inset-x-0 bottom-0 flex justify-center pb-4">
          <div className="pointer-events-auto">
            <PoweredByOmnigent />
          </div>
        </footer>
      ) : null}

      {/* Connect-host instructions, reachable from the host dropdown even when
          no hosts are online — the zero-host escape hatch. */}
      <Dialog open={connectOpen} onOpenChange={setConnectOpen}>
        <DialogContent className="sm:max-w-lg" data-testid="connect-host-dialog">
          <DialogHeader>
            <DialogTitle>Connect a host</DialogTitle>
          </DialogHeader>
          <ConnectHostInstructions
            serverUrl={serverUrl}
            label="Run this on the machine you want to use, then pick it from the host menu:"
            onSshConnected={(hostId) => {
              setConnectOpen(false);
              selectHost(hostId);
            }}
          />
        </DialogContent>
      </Dialog>

      {fixTarget ? (
        <HarnessFixDialog
          open
          onOpenChange={(open) => !open && setSetupTarget(null)}
          mode={fixTarget.mode}
          host={fixTarget.host}
          harness={fixTarget.harness}
          harnessLabel={fixTarget.label}
          onFixed={(result) => applyHarnessFixResult(queryClient, fixTarget.host.host_id, result)}
        />
      ) : (
        <HarnessSetupDialog
          open={setupTarget !== null}
          onOpenChange={(open) => {
            if (!open) setSetupTarget(null);
          }}
          agentName={setupTarget?.agentName}
          harness={setupTarget?.harness ?? null}
          host={setupTarget?.host}
        />
      )}

      {/* Create custom agent dialog — opened from the agent picker dropdown. */}
      <CreateAgentDialog
        open={createAgentOpen}
        onOpenChange={setCreateAgentOpen}
        catalogHostId={selectedHostId ?? cachedPickerOptions?.hostId ?? undefined}
        onCreate={(input) => {
          setPendingAgent(input);
          handleSelectPending();
        }}
        onImport={
          info !== "loading" && info.agent_install === true
            ? async (bundle) => {
                const installed = await installAgentBundle(bundle);
                try {
                  const { agents: mine } = await queryClient.fetchQuery({
                    queryKey: USER_AGENTS_QUERY_KEY,
                    queryFn: fetchUserAgents,
                    staleTime: 0,
                  });
                  // The composer resolves its pick against the merged picker list, so
                  // wait for it; while it still waits on sessions, your agents decide.
                  await queryClient.invalidateQueries({ queryKey: ["available-agents"] });
                  const lists = queryClient
                    .getQueriesData<AvailableAgent[]>({ queryKey: ["available-agents"] })
                    .flatMap(([, data]) => (data ? [data] : []));
                  const agent = (lists.length > 0 ? lists.flat() : mine).find(
                    (a) => a.id === installed.id,
                  );
                  if (!agent) throw new Error("it is not in the agent list");
                  handleSelectAgent(agent);
                } catch (err) {
                  const reason = err instanceof Error ? err.message : String(err);
                  throw new Error(
                    `Installed ${installed.name}, but couldn't select it: ${reason}`,
                    {
                      cause: err,
                    },
                  );
                }
              }
            : undefined
        }
      />

      {/* The Settings saved-Agent editor, opened from the picker's Edit. The
          selection stays on whichever Agent the picker already holds. */}
      {editingAgent && (
        <AgentEditor
          key={editingAgent.id}
          agent={editingAgent}
          onClose={() => setEditingAgent(null)}
          onSaved={refreshSavedAgents}
        />
      )}

      {/* Built-in read-only view — Edit on a built-in Agent row. Duplicating
          selects the copy and opens the editor on it. */}
      {viewingBuiltinAgent && (
        <BuiltinAgentView
          key={viewingBuiltinAgent.id}
          agent={viewingBuiltinAgent}
          onClose={() => setViewingBuiltinAgent(null)}
          onDuplicated={handleDuplicatedBuiltin}
        />
      )}

      {selectedProject !== "" && projectSettingsOpen && (
        <Suspense fallback={null}>
          <LazyProjectSettingsDialog
            open={projectSettingsOpen}
            onOpenChange={setProjectSettingsOpen}
            projectId={activeProjectRecord?.id ?? null}
            projectName={selectedProject}
          />
        </Suspense>
      )}
    </div>
  );
}
