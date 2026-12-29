import {
  listCallingDefaultCatalogs,
  type CallingDefaultsCatalogRow,
} from "@/lib/callingDefaultsApi";
import { readEffectiveViewingTarget } from "@/lib/activeViewingTarget";
import { usePendingLocalReviewContexts } from "@/lib/localReviewContext";
import {
  applyViewingMarkerToOutgoing,
  beginPendingViewingSubmission,
  buildOutgoingMessage,
  carriesMessageContext,
  claimPendingViewingSubmission,
  finishPendingViewingSubmission,
  isSlashCommandPayload,
  isViewingMarkerEligiblePayload,
  prepareViewingDelivery,
  recallDraftRecord,
  type ViewingBaseDraft,
} from "@/lib/outgoingComposerMessage";
import { useSessionViewingTarget } from "@/hooks/useSessionViewingTarget";
import { ComposerViewingChip } from "@/components/composer/ComposerViewingChip";
import { useWarmSwitchConversationId } from "@/lib/warmSessionSwitch";
import { SelectionPopup } from "@/components/chat/SelectionPopup";
import {
  EditSentMessageContext,
  useEditSentMessage,
  type SentMessage,
} from "@/components/chat/editSentMessage";
import { useLoadedConversation, useLoadedConversationsSelector } from "@/hooks/useSidebarData";
import { useConversationRedirect } from "@/hooks/useConversationRedirect";
import { OpenChatContext, useContinuousChat } from "@/hooks/useContinuousChat";
import { MAIN_CANVAS_ID } from "@/canvas/canvasLayout";
import { CANVAS_QUERY_PARAM, canvasLocation, isCanvasPathname } from "@/canvas/canvasNavigation";
import { useSkills } from "@/hooks/useSkills";
import { useStableCallback } from "@/hooks/useStableCallback";
import { useDismissOnEscape } from "@/hooks/useDismissOnEscape";
import {
  type ForwardedRef,
  type FormEvent,
  type ReactNode,
  type SetStateAction,
  forwardRef,
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { createPortal } from "react-dom";
import { create } from "zustand";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { BotIcon, FileTextIcon, Loader2Icon, SquareTerminalIcon, XIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import {
  composerSendShortcutKeys,
  ESC_KEY,
  KeyboardShortcutTooltipContent,
  useShortcutHint,
} from "@/components/KeyboardShortcut";
import { useLocation, useNavigate, useParams, useRebasePath } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import {
  ChatComposer,
  type ComposerKeyIntent,
  COMPOSER_COLUMN_WIDTH,
  ComposerFeedbackRow,
  ComposerSendButton,
} from "@/components/composer/ChatComposer";
import {
  nativeShellHarness,
  ownerOnlyShellHarness,
  useComposerHighlight,
  usePublishComposerCommands,
} from "@/components/composer/composerHighlight";
import {
  COMPOSER_TAIL_INPUT_ID,
  composerTargetElement,
  isComposerTargetFocused,
  isComposerTextarea,
  type ComposerInputEvent,
  type ComposerKeyboardEvent,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { useRequestedComposerEngine } from "@/components/composer/engine/composerEnginePolicy";
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { ComposerPromptSnippetsButton } from "@/components/composer/ComposerPromptSnippetsButton";
import { PromptSnippetsPicker } from "@/components/composer/PromptSnippetsPicker";
import { BackgroundTaskIndicator } from "@/components/composer/BackgroundTaskIndicator";
import { SubagentTaskIndicator } from "@/components/composer/SubagentTaskIndicator";
import { subAgentComposerLabel } from "@/shell/subagentLabel";
import { ReplyDraftBlocks } from "@/components/composer/ReplyDraftBlocks";
import {
  ComposerWorkspaceBar,
  ComposerPermissionPicker,
  ComposerSpeedPicker,
} from "@/components/composer/ComposerControls";
import { useAppName } from "@/lib/branding";
import { hasPendingOwnElicitation, isPendingBlockingElicitation } from "@/lib/blocks";
import { cn } from "@/lib/utils";
import { isInlineRenameFocused } from "@/lib/inlineRename";
import { preserveStreamModelDisplay, streamModelDisplayRevisions } from "@/lib/modelReference";
import { QueuedMessagesStrip } from "@/pages/QueuedMessagesStrip";
import { DesignOutboxStrip } from "@/components/BrowserPane/designTools/LazyDesignOutboxStrip";
import {
  serverSwitcherHiddenForSurface,
  useAppShellSidebarOpen,
  useSurfaceFrontmost,
} from "@/hooks/useNativeServerSwitcher";
import { shouldHideNativeServerSwitcher } from "@/lib/sessionNavigationPreferences";
import { isIOSShell, onNativeSidebarDrag, setNativeServerSwitcherHidden } from "@/lib/nativeBridge";
import { useSessionNavigationPreferences } from "@/hooks/useSessionNavigationPreferences";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { useRecordReportedContext } from "@/hooks/useRecordReportedContext";
import { useStableProviderUsageLimits } from "@/hooks/useStableProviderUsageLimits";
import {
  USAGE_CONTEXT_CHANGED_EVENT,
  USAGE_CONTEXT_STORAGE_KEY,
  usageContextSourceKey,
} from "@/lib/usageContextPreferences";
import { type Agent, useSessionAgent, useAgents } from "@/hooks/useAgents";
import { isAcpHarness, useFileMentionHarnesses } from "@/lib/agentLabels";
import { useCanStartSideChat, usePermissions, useSessionOwner } from "@/hooks/usePermissions";
import {
  effectiveWorktree,
  type NativeModelOption,
  type Session,
  type SessionStatus,
  type AgentCommandSummary,
  type SkillSummary,
} from "@/lib/types";
import { usePromptHistory } from "@/hooks/usePromptHistory";
import { useReplyDraft } from "@/hooks/useReplyDraft";
import { useModelPickerHotkey } from "@/hooks/useModelPickerHotkey";
import { dispatchSendAdvance } from "@/hooks/useSessionPollingHotkeys";
import { useFocusComposerHotkey } from "@/hooks/useFocusComposerHotkey";
import { useTypeToComposer } from "@/hooks/useTypeToComposer";
import { useAutoGrowTextarea } from "@/hooks/useAutoGrowTextarea";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import { usePromptSnippetHotkeys } from "@/hooks/usePromptSnippetHotkeys";
import { insertComposerText } from "@/lib/composerText";
import { type PromptSnippet, usePromptSnippets } from "@/lib/promptSnippetPreferences";
import {
  derivePermissionLevel,
  isEditorLevel,
  isOwnerLevel,
  isPermissionLevelPending,
  isSessionSharedWithOthers,
} from "@/lib/permissionsApi";
import { getCurrentAuthorId } from "@/lib/identity";
import { toast } from "sonner";
import {
  ApiError,
  createSideChat,
  retrySession,
  sendUserMessage,
  updateSession,
} from "@/lib/sessionsApi";
import { getProject } from "@/lib/projectsApi";
import { PROJECT_LABEL_KEY } from "@/lib/sessionListCache";
import { defaultSpeedForModel, reconcileSpeed, speedOptionsForModel } from "@/lib/speedTiers";
import {
  takeFailedSendDraft,
  consumePendingInitialPrompt,
  holdsInitialDraft,
  isCompactControl,
  isPendingInput,
  isStaleTempConvId,
  onPendingInitialPrompt,
  returnPendingInitialPrompt,
  isTempConvId,
  queuedEditConfirmed,
  liveCodexPermissionSelectedValue,
  retryConversationLoad,
  restoredViewingDismissal,
  sendHandedOffPrompt,
  type ChatState,
  type PendingInitialPrompt,
  type PendingUserMessage,
  useChatStore,
  chatQueryClient,
} from "@/store/chatStore";
import { useUploadProgressStore } from "@/store/uploadProgress";
import { trackPlanStop } from "@/store/planStops";
import {
  registerContinuePlan,
  registerSaveWorkflow,
  registerStartWorkflow,
  registerStopWork,
  registerTaskAction,
  registerTaskReceipt,
  type SendTaskReceipt,
} from "@/store/sessionTasksActions";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { useTrueForAtMost } from "@/hooks/useTrueForAtMost";
import {
  isNativeWrapper as isNativeWrapperLabel,
  nativeCodingAgentForHarness,
  WRAPPER_LABEL_KEY,
} from "@/lib/nativeCodingAgents";
import {
  isSideChatCommand,
  newPendingSideChatId,
  SIDE_CHAT_COMMAND_PREFIX,
  supportsSideChat,
  usesNativeSideChatFork,
} from "@/lib/sideChat";
import { type ComposerSendOptions, shouldQueueSend } from "@/lib/messageQueue";
import { formatLoopInterval, looksLikeCommand, parseLoopCommand } from "@/lib/loopCommand";
import {
  cancelSessionTimer,
  LOOP_TIMER_ORIGIN,
  runSessionTimerMutation,
  sendLoopPrompt,
  sessionTakesSavedTimers,
  setSessionTimer,
  stopSessionLoop,
} from "@/lib/sessionTimersApi";
import { readAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { skillInvocationPrefix } from "@/lib/harnessSetup";
import {
  effectivePermissionOptions,
  sessionActivePermissionEntry,
  useAgentControls,
} from "@/lib/agentControlsApi";
import {
  AGY_NATIVE_PERMISSION_TIERS,
  DEVIN_NATIVE_PERMISSION_MODES,
  PI_PERMISSION_TIERS,
  agyPermissionTierFromSession,
  normalizePiPermissionTier,
  permissionModeConcept,
} from "@/lib/nativeHarnessModes";
import { reviewerMenuSummaryText, usePermissionReviewerSummary } from "@/lib/permissionReviewerApi";
import { acpPermissionOptionDescription } from "@/lib/sessionDefaultModes";
import { readSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import { eventMatchesShortcutAction } from "@/lib/keyboardShortcutPreferences";
import {
  composerInlineMentions,
  findMentionTokens,
  mergeTaggedDrafts,
  presentMentions,
  type SessionMention,
  type TaggedMentions,
  detectMentionAt,
  filterMemberMentions,
  harnessSupportsFileMentions,
  type MentionItem,
  mentionMarkerFor,
  type MentionState,
} from "@/lib/composerMentions";
import { useMentionListings } from "@/hooks/useMentionListings";
import { useMentionBrowser } from "@/hooks/useMentionBrowser";
import { hasMultipleMembers, parseSessionMembers, type SessionMember } from "@/lib/sessionMembers";
import { AGENT_TEMPLATE_LABEL } from "@/lib/customAgentsApi";
import { useChildSessions } from "@/hooks/useChildSessions";
import {
  compactSessionDrafts,
  getSessionDraft,
  getSessionDraftState,
  promoteSessionDraft,
  restoreSessionDraftConflict,
  sessionDraftSubmission,
  setSessionDraft,
  useSessionDraftState,
  type SessionDraftSubmission,
} from "@/lib/sessionDrafts";
import { useBrowserDraftScope } from "@/lib/browserDrafts";
import { interfaceText } from "@/lib/interfaceText";
import { forgetRestoredSend } from "@/lib/unsentSends";
import { quoteTextStart, settleQuoteLines } from "@/lib/replyDraftDocument";
import {
  appendReplyDraft,
  appendReplyQuote,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
  type ComposerDraft,
  type StoredReplyDraft,
} from "@/lib/replyDraft";
import {
  applyFieldEdit,
  assignLabels,
  attachmentBadges,
  deleteTokenAt,
  focusTokenInComposer,
  insertTokenFiles,
  labelOf,
  removeFileTokens,
  restoreRecordDraft,
  tokenAt,
  tokenInsertion,
  tokenText,
} from "@/lib/composerTokens";
import { composerPartsToText, type ComposerDraftPart } from "@/lib/composerContent";
// Re-exported so existing tests importing these from "./ChatPage" keep working
// after the pure helpers moved to the shared lib.
export { detectMentionAt, mentionMarkerFor };
export type { MentionItem, MentionState };
// Bubble rendering, scroll helpers, and the working-indicator cluster moved to
// chatBubbleParts to break the ChatPage ↔ Transcript cycle. Re-exported so
// existing importers (tests + components) that reach them via "./ChatPage"
// keep working. SessionSharedContext and computeIsWorking are also imported
// back below for ChatPage's own use.
export {
  BubbleView,
  ConversationScrollRefBridge,
  HistoryAutoLoader,
  HistoryLoadingIndicator,
  JumpToTopButton,
  KeepBottomOnResize,
  LatestTurnSpacer,
  ScrollToBottomOnSend,
  ScrollToBottomOnSessionOpen,
  SessionSharedContext,
  WORKING_MESSAGES,
  WorkingIndicator,
  bubbleKey,
  buildPendingBubbles,
  collectBubbleMarkdown,
  collectPendingElicitations,
  computeIsWorking,
  containsDisplayMath,
  containsMarkdownTable,
  extractUserText,
  isBackgroundTasksOnly,
  isSystemBubble,
  mergePendingBubbles,
  reorderCommittedRequestElicitations,
  shouldShowAuthorBadge,
  shouldShowWorkingIndicator,
  stripGatedSubagentRoutingChips,
  stripPendingElicitations,
  workingIndicatorLabel,
} from "@/components/chat/chatBubbleParts";
export type { ConversationScroller } from "@/components/chat/chatBubbleParts";
import {
  type ConversationScroller,
  SessionSharedContext,
  computeIsTurnActive,
  computeIsWorking,
} from "@/components/chat/chatBubbleParts";
import { useReportConversationShown } from "@/hooks/useReportConversationShown";
import { useSession } from "@/hooks/useSession";
import { useOpenGithubTab } from "@/shell/FileViewerContext";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useReleaseHostHeldSends } from "@/hooks/useReleaseHostHeldSends";
import { useRefreshSessionStateOnRunnerOnline } from "@/hooks/useSessionOnlineRefresh";
import {
  type LivenessRow,
  type SessionLiveness,
  IMPORT_SOURCE_LABEL_KEY,
  livenessRowFromSession,
  useSessionLiveness,
} from "@/hooks/useSessionLiveness";
import { useMessageDeepLinkChatView } from "@/hooks/useMessageDeepLink";
import { useComments, type Comment } from "@/hooks/useComments";
import { useMarkConversationSeen } from "@/hooks/useUnseenConversations";
import {
  SPACE_FULL_SCREEN_PARAM,
  requestSpaceSessionMenu,
  spaceCoversConversation,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { useComposerAttachments } from "@/hooks/useComposerAttachments";
import { validateAttachments } from "@/lib/attachments";
import { useCommentInput } from "@/lib/commentDelivery";
import { insertIntoQuestionCard, quoteForQuestionCard } from "@/lib/questionCardInput";
import { useSlashCompletion } from "@/hooks/useSlashCompletion";
import {
  INVENTORY_HARNESS_IDS,
  isBrandHarness,
  useHostMcpServers,
  type HostMcpServer,
} from "@/hooks/useHarnessInventory";
import {
  liveMcpNameForHostServer,
  liveMcpRowFields,
  liveMcpStatusNote,
  useReconnectLiveMcpServer,
  useSessionLiveMcpServers,
} from "@/hooks/useSessionLiveMcpServers";
import { useMcpRegistryCatalog, useRegistrySignIn } from "@/hooks/useMcpRegistry";
import {
  getSessionHost,
  sessionRoutingHostId,
  subscribeSessionHostChanges,
} from "@/lib/sessionHost";
import { HostBadge } from "@/components/HostBadge";
import {
  MobileHeaderControlPortal,
  SessionControlPortal,
  useSessionControlSlotOffered,
} from "@/shell/MobileHeaderControlsSlot";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import { PhoneBarScroller } from "@/components/composer/PhoneBarScroller";
import { StandingApprovalChip } from "@/components/StandingApprovalChip";
import { sessionApprovalCardModeFromLabels } from "@/lib/approvalTimeoutPreferences";
import { AutoRotationChip } from "@/components/AutoRotationChip";
import { ModelResolutionChip } from "@/components/ModelResolutionChip";
import {
  closeSpaceComposerDock,
  thenCloseSpaceComposerDock,
  useSpaceComposerDockTarget,
} from "@/lib/spaceComposerDock";
import {
  type McpServerRow,
  BUILTIN_SLASH_COMMANDS,
  isSlashCommandText,
  matchSlashCommandInvocation,
  skillDisplayNames,
  skillMenuDescription,
  SlashCommandMenu,
} from "@/components/SlashCommandMenu";
import { FileMentionMenu } from "@/components/FileMentionMenu";
import { AgentMembersBanner, EditMemberAgentDialog } from "@/components/composer/AgentMembersMenu";
import { ArchivedCommentsBanner } from "@/components/ArchivedCommentsBanner";
import { FileDropOverlay } from "@/components/FileDropOverlay";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { PendingBlindSecretCard } from "@/components/blocks/BlindSecretCard";
import { CodeBlockSendContext } from "@/components/ai-elements/message";
import { isQuestionCardScrollHeld } from "@/components/ai-elements/conversation";
import { useComposerVoiceCleanup } from "@/hooks/useComposerVoiceCleanup";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import { ComposerAttachments } from "@/components/ComposerAttachments";
import { ComposerLocalReviewChips } from "@/components/composer/ComposerLocalReviewChips";
import { isSubagentRoutingSession } from "@/components/CostRoutingControl";
import { type CodexRateLimitsSnapshot, useCodexRateLimits, useHosts } from "@/hooks/useHosts";
import { useSandboxLaunchModelOptions } from "@/hooks/useSandboxModelOptions";
import { useSandboxLaunchSelectionCheck } from "@/hooks/useSandboxLaunchSelectionCheck";
import { useRememberSandboxSessionCatalog } from "@/hooks/useSandboxSessionCatalog";
import { ComposerWorkspaceStatus } from "@/components/composer/ComposerWorkspaceStatus";
import { ComposerPrLink } from "@/components/composer/ComposerPrLink";
import { ComposerContextRing } from "@/components/composer/ComposerContextRing";
import { ComposerGitStatusSource } from "@/components/composer/ComposerGitStatusSource";
import { WorktreeSetupNotice } from "@/components/composer/WorktreeSetupNotice";
import type { ComposerGitStatus } from "@/hooks/useComposerGitStatus";
import { composerContextFromLabels } from "@/lib/composerContextAdapters";
import { formatStatusModelLabel, formatModelEffortStatusLabel } from "@/lib/composerModelLabel";
import {
  formatProviderUsageLimits,
  providerUsageLimitsFromCodex,
  type FormattedProviderUsageLimits,
  type ProviderUsageLimitsSnapshot,
} from "@/lib/providerUsageLimits";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { RewindPicker } from "@/components/RewindPicker";
import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { ChatPaneBody } from "@/shell/ChatPaneBody";
import { MainTerminalSurface } from "@/shell/MainTerminalSurface";
import { LoneChatPaneDropPreview } from "@/shell/PaneDropPreview";
import { useFloatingPanesShown } from "@/shell/useFloatingPanes";
import { useChatInPanes } from "@/shell/panesViewGate";
import { UNTITLED_CONVERSATION_LABEL } from "@/shell/sidebarNav";
import { NewChatLandingScreen } from "@/shell/NewChatDialog";
import { CHAT_COLUMN_WIDTH } from "./chatLayout";
import { ResumeWithDirectoryDialog } from "@/shell/ResumeWithDirectoryDialog";
import { useSessionReconnect, wakeSandboxSession } from "@/hooks/useSessionReconnect";
import { canAutoWakeSandbox, useSandboxAutoWake } from "@/hooks/useSandboxAutoWake";
import { isSandboxLaunchStopped } from "@/lib/sandboxStatus";
import { ReconnectSessionDialog } from "@/shell/ReconnectSessionDialog";
import { useTerminalFirst } from "@/shell/TerminalFirstContext";
import {
  isSdkHarnessSession,
  permissionTierSwitchDisabledReason,
  PERMISSION_TIER_BLOCKED,
  readOnlyReasonForSessionLabels,
} from "@/lib/sessionCapabilities";
import { sdkPermissionOptions } from "@/lib/sdkPermissionModes";
import {
  type SpaceComposerQuote,
  retrySpaceComposerQuotes,
  useSpaceComposerQuotes,
} from "@/lib/spaceComposerQuotes";
import { modelPickerKindForConv, type NativeModelPickerKind } from "@/lib/composerCapabilities";

export {
  effortLevelsForConv,
  modelPickerKindForConv,
  shouldShowModelPicker,
  shouldShowEffortPicker,
} from "@/lib/composerCapabilities";
import {
  CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES,
  claudePermissionModeLabel,
  isClaudeNativeSession,
} from "@/lib/claudePermissionMode";
import {
  CODEX_NATIVE_DISABLED_RUNTIME_OPTIONS,
  CODEX_NATIVE_RUNTIME_PERMISSION_OPTIONS,
  codexApprovalModeLabel,
  isCodexNativeRuntimeOptionDisabled,
} from "@/lib/codexApprovalMode";
import { isCodexNativeSession } from "@/lib/codexPlanMode";
import {
  isPermissionModeCycleKey,
  nextCycledPermissionMode,
  nextPermissionModePress,
} from "@/lib/permissionModeCycle";
import { getCliServerUrl } from "@/lib/host";
import { useOmnigentAnalytics } from "@/lib/analyticsEmit";
import { GoalDialog, CommandGoalDialog, GoalStatusPill, useGoalState } from "@/components/goal";
import { SaveWorkflowDialog } from "@/components/composer/SaveWorkflowDialog";
import { WorkflowDialog, type WorkflowRequest } from "@/components/composer/WorkflowDialog";
import { type SavedWorkflow, useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import {
  continuePlanMessage,
  filterWorkflowSkills,
  offersSaveWorkflow,
  offersWorkflow,
  savedWorkflowMessage,
  saveWorkflowMessage,
  stopPlanMessage,
  type TaskAction,
  taskActionMessage,
  workflowMessage,
} from "@/lib/workflow";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useViewportKeyboardOpen } from "@/hooks/useIOSNativeKeyboardInset";
import { useCodexPermissionReadback } from "@/hooks/useCodexPermissionReadback";
import {
  ConnectionIndicator,
  RunnerLogRunawayBanner,
  RunnerLogRunawayIndicator,
} from "./ChatIndicators";
import { SessionHarnessPicker } from "@/components/composer/SessionHarnessPicker";
import {
  capabilitySourceForSession,
  useSessionPickerInputs,
  type ServerInfoValue,
} from "@/components/composer/sessionPickerInputs";
import {
  isComposerReadOnly,
  useSessionHarnessPickerProps,
} from "@/components/composer/useSessionHarnessPickerProps";
import { nextTranscriptBottomPin, type TranscriptBottomPin } from "./transcriptBottomPin";
import { Transcript } from "@/components/chat/Transcript";
import { canStopResponse, useStopResponsePaletteCommand } from "@/components/chat/stopResponse";

/**
 * Whether the deployment has smart routing at all. `"loading"` (the `/v1/info`
 * probe still in flight) reads as off, so no routing control flashes in and
 * then disappears on a server that has none.
 *
 * Source-agnostic: the gates below key on `smart_routing_enabled` alone because
 * which router answers doesn't change whether a session can be routed.
 */
function smartRoutingEnabled(serverInfo: ServerInfoValue): boolean {
  return serverInfo !== "loading" && serverInfo.smart_routing_enabled;
}

/**
 * Whether the session may control the routing of the sub-agents it spawns —
 * same deployment flag, wider session gate (native Claude/Codex included, and
 * every non-native top-level agent session regardless of harness).
 */
export function isSubagentRoutingEligible(
  serverInfo: ServerInfoValue,
  session: Session | null | undefined,
): boolean {
  return smartRoutingEnabled(serverInfo) && isSubagentRoutingSession(session);
}

/** How often `/mcp` re-reads the host inventory while a server waits on a sign-in. */
const HOST_MCP_SIGN_IN_POLL_MS = 5_000;

/** Only an http(s) page is ever opened from a host's sign-in report. */
const HOST_SIGN_IN_URL_RE = /^https?:\/\//i;

/** The draft's text as sent: a command is trimmed, anything else keeps its leading space. */
function authoredOutgoingText(fullText: string, trimmed: string): string {
  return isSlashCommandText(trimmed) ? trimmed : fullText.trimEnd();
}

/**
 * A sent, queued or failed message as an editable composer draft: generated
 * session markers become tokens again and their tags come back with them.
 */
function recallComposerDraft(
  text: string,
  replyDraft?: StoredReplyDraft,
  source?: Partial<Parameters<typeof restoreRecordDraft>[0]>,
): { text: string; replyDraft?: StoredReplyDraft; sessions: SessionMention[] } {
  const recalled = recallDraftRecord({
    ...source,
    text,
    ...(replyDraft !== undefined ? { replyDraft } : {}),
  });
  return {
    text: recalled.text,
    ...(recalled.replyDraft !== undefined ? { replyDraft: recalled.replyDraft } : {}),
    sessions: recalled.mentions.sessions,
  };
}

/**
 * ``recalled`` merged into a composer that already holds ``current`` tags: a
 * recovered tag whose token an existing tag uses gets a new one, in every segment.
 */
function mergeRecalledDraft(
  current: TaggedMentions,
  recalled: ReturnType<typeof recallComposerDraft>,
): { text: string; replyDraft?: StoredReplyDraft; mentions: TaggedMentions } {
  const incoming = { files: [], sessions: recalled.sessions };
  const rename = (segment: string) =>
    mergeTaggedDrafts(current, { text: segment, mentions: incoming });
  const mentions = rename("").mentions ?? current;
  if (!recalled.replyDraft) return { text: rename(recalled.text).text, mentions };
  const replyDraft: StoredReplyDraft = {
    ...recalled.replyDraft,
    text: rename(recalled.replyDraft.text).text,
    quotes: recalled.replyDraft.quotes.map((quote) => ({
      ...quote,
      before: rename(quote.before).text,
    })),
  };
  return { text: serializeReplyDraft(replyDraft), replyDraft, mentions };
}

// Iterate code points (not UTF-16 units) so emoji aren't cut mid-surrogate;
// prefer the last word boundary within 10 chars of the limit so we don't
// chop a word in half; trimEnd before the ellipsis so we never emit "foo  …".
function truncateTitle(raw: string, max = 60): string {
  const points = Array.from(raw);
  if (points.length <= max) return raw;
  const slice = points.slice(0, max - 1);
  const lastSpace = slice.lastIndexOf(" ");
  const cut = lastSpace > max - 10 ? lastSpace : slice.length;
  return slice.slice(0, cut).join("").trimEnd() + "…";
}

/** A /btw side question's answer, an agent reply like any other. */
export function BtwSidechatAnswer({ answer }: { answer: string }) {
  return (
    <FilePathAwareMessageResponse mode="static" linkPullRequestRefs>
      {answer}
    </FilePathAwareMessageResponse>
  );
}

// Synchronous flag marking direct command dispatches to onSend (e.g. /compact,
// CommandGoalDialog, WorkflowDialog) without changing onSend call arity.
let pendingCommandSend = false;
function runCommandSend(fn: () => void): void {
  const previous = pendingCommandSend;
  pendingCommandSend = true;
  try {
    fn();
  } finally {
    pendingCommandSend = previous;
  }
}

/**
 * Single component that drives the chat surface. Streaming + history
 * state lives in `useChatStore` (a Zustand store at module scope), so
 * this component is reactive but not stateful — it observes the store
 * and triggers `switchTo` when the URL changes. The store owns the
 * items fetch (no useConversationItems here).
 */
export function ChatPage() {
  const { conversationId: urlConvId } = useParams<{ conversationId: string }>();
  const activeConversationId = useChatStore((s) => s.conversationId);
  const rebasePath = useRebasePath();
  const openedId = useWarmSwitchConversationId(urlConvId);
  const warmSwitchPending = openedId !== urlConvId;
  const pageServerInfo = useServerInfo();
  // The startup shell can remount the route when server capabilities settle.
  // Resolve succession only on the settled route, without delaying its own snapshot.
  const { chat: openChat, redirect } = useContinuousChat(
    pageServerInfo === "loading" ? undefined : openedId,
  );
  const effectiveConvId = openChat?.activeId ?? openedId;
  const [sessionUi, setSessionUi] = useState({ conversationId: effectiveConvId, key: 0 });
  if (sessionUi.conversationId !== effectiveConvId) {
    // Session creation promotes the same draft; every other switch starts fresh local UI.
    const promoting =
      isTempConvId(sessionUi.conversationId) &&
      effectiveConvId !== undefined &&
      !isTempConvId(effectiveConvId);
    setSessionUi({ conversationId: effectiveConvId, key: sessionUi.key + (promoting ? 0 : 1) });
  }
  // Client-only temp ids must not reach server-scoped hooks before the session exists.
  const sessionConvId = isTempConvId(effectiveConvId) ? undefined : effectiveConvId;
  const navigate = useNavigate();
  const { pathname, search, key: locationKey } = useLocation();
  const routeVisitKey = `${locationKey}:${pathname}:${effectiveConvId ?? ""}`;
  const routeVisitRef = useRef({ key: routeVisitKey, seq: 1 });
  useLayoutEffect(() => {
    if (routeVisitRef.current.key !== routeVisitKey) {
      routeVisitRef.current = {
        key: routeVisitKey,
        seq: routeVisitRef.current.seq + 1,
      };
    }
  }, [routeVisitKey]);
  useEffect(
    () => () => {
      routeVisitRef.current = { key: "", seq: routeVisitRef.current.seq + 1 };
    },
    [],
  );
  const appName = useAppName();
  const {
    data: agents,
    error: agentsError,
    refetch: refetchAgents,
  } = useAgents({ enabled: !effectiveConvId });
  // Only this session's row: reading the whole list re-renders the chat on every
  // other session's update.
  const conversationsLoaded = useLoadedConversationsSelector((loaded) => loaded.rows !== undefined);
  const sessionRow = useLoadedConversation(sessionConvId);

  // Clear the "unseen messages" sidebar dot for the conversation the
  // user is currently viewing. Re-fires when conversations refresh
  // (every 4 s) so messages arriving while viewing are marked seen. A space
  // filling the screen hides the conversation, so its new messages stay new.
  // That holds from the start: a URL naming the space hides the conversation until the side
  // panel shows the space or finds it can't (then the conversation shows and is read).
  const spacesMaybeOn = pageServerInfo === "loading" || isFeatureEnabled(pageServerInfo, "spaces");
  const urlSpace = spacesMaybeOn ? new URLSearchParams(search).get(SPACE_FULL_SCREEN_PARAM) : null;
  const spaceCoversChat = useSpaceRailRequest((state) =>
    spaceCoversConversation(state, sessionConvId, urlSpace),
  );
  useMarkConversationSeen(spaceCoversChat ? undefined : sessionConvId, sessionRow?.updated_at);

  // The URL identifies the opened segment. The authorized tail owns the
  // stream and composer. The effect is
  // the minimal unified surface for all URL change paths — sidebar
  // clicks (which also navigate), browser Back/Forward (no handler),
  // initial mount with a deep-linked URL, and the eager URL update
  // from `send` (no-op due to switchTo's self-skip).
  //
  // switchTo is async (it fetches items on conv-id transitions); we
  // intentionally don't await it here. The store's `loadingConversation` flag
  // drives the loading UI below; `conversationLoadError` drives the error UI.
  useEffect(() => {
    if (warmSwitchPending) return;
    // A temporary route has no client session after a reload. Return to its
    // board or the landing page so it cannot strand a read-only phantom chat.
    if (isStaleTempConvId(urlConvId)) {
      const canvas = isCanvasPathname(pathname, rebasePath("/canvas"));
      navigate(
        canvas
          ? canvasLocation(new URLSearchParams(search).get(CANVAS_QUERY_PARAM) ?? MAIN_CANVAS_ID)
          : "/",
        { replace: true },
      );
      return;
    }
    void useChatStore.getState().switchTo(effectiveConvId ?? null);
  }, [urlConvId, effectiveConvId, warmSwitchPending, navigate, pathname, search, rebasePath]);

  useConversationRedirect(effectiveConvId, redirect);

  // Subscribe to the bits of store state we render. Each is a
  // primitive selector so re-renders fire only when that specific
  // field changes — no `useShallow` needed.
  //
  // The streaming-hot fields (`blocks`, `activeResponse`,
  // `pendingUserMessages`, `interruptedResponseIds`) are NOT subscribed here:
  // they live in <Transcript>, so an SSE frame re-renders that subtree alone
  // and this root (and the composer/chrome it feeds) bails out. See
  // the edge-stable boolean selectors for pending initial input and elicitations.
  const status = useChatStore((s) => s.status);
  const hasPendingInitialMessage = useChatStore((s) =>
    s.pendingUserMessages.some((message) => message.initialDraft !== undefined),
  );
  const nativeInputPending = useChatStore((s) =>
    hasSentNativeInputPending(s.isNativeTerminalSession, s.pendingUserMessages),
  );
  const sandboxStatus = useChatStore((s) => s.sandboxStatus);
  // True while the session's managed-sandbox launch is still running
  // (a failed launch is NOT "launching" — it gets normal unreachable
  // handling). Overrides the liveness-derived unreachable affordances
  // below, which misread the not-yet-host-bound session as stranded.
  const sandboxLaunching = sandboxStatus !== null && sandboxStatus.stage !== "failed";
  // Read runner liveness from the app-level batch poller (see
  // RunnerHealthProvider). `undefined` = not yet polled — the indicator
  // stays hidden until the first poll for this session resolves.
  const runnerOnline = useSessionRunnerOnline(sessionConvId);
  useRefreshSessionStateOnRunnerOnline(sessionConvId, runnerOnline);
  // OR'd into "Working…" so cross-client turns surface a shimmer.
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  const backgroundTaskCount = useChatStore((s) => s.backgroundTaskCount);
  const loadingConversation = useChatStore((s) => s.loadingConversation);
  const conversationLoadError = useChatStore((s) => s.conversationLoadError);
  const boundAgentId = useChatStore((s) => s.boundAgentId);
  const boundAgentName = useChatStore((s) => s.boundAgentName);
  const composerSessionHarness = useChatStore((s) => s.sessionHarness);
  const composerSessionModelSeeded = useChatStore((s) => s.sessionModelSeeded);
  const composerSeededHostId = useChatStore((s) => s.sessionHostId);
  // Fallback for session-scoped agents (created by `omnigent run --server`):
  // the sessions-derived list only carries id+name, so fetch the full
  // agent object for the active session. Drives the picker's
  // name/description; the same react-query cache also feeds the header
  // info icon (AgentInfoButton) its tools & policies.
  const { data: boundAgentBySession } = useSessionAgent(sessionConvId ?? null);
  const hasMoreHistory = useChatStore((s) => s.hasMoreHistory);
  const loadingMoreHistory = useChatStore((s) => s.loadingMoreHistory);

  // Picker selection. ChatPage stays mounted across `/` to `/c/:id`,
  // so the pick survives sidebar clicks; resets on full page reload.
  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);
  const agentId = selectedAgentId ?? agents?.[0]?.id ?? null;

  // Sync the picker to the conversation's bound agent when switching.
  // `boundAgentId` is `null` on `/`, during the snapshot fetch, and
  // for legacy conversations without an agent binding — leave the
  // picker alone in those cases.
  //
  // On the landing page, if the bound agent isn't in the cached list
  // (e.g. a new agent registered by a fresh `omnigent run` after load),
  // refetch on demand — useAgents is only enabled there.
  useEffect(() => {
    if (boundAgentId === null) return;
    setSelectedAgentId(boundAgentId);
    if (agents && !agents.some((a) => a.id === boundAgentId)) {
      void refetchAgents();
    }
  }, [boundAgentId, agents, refetchAgents]);

  const sendAgentId = initialPromptAgentId({ urlConvId: effectiveConvId, boundAgentId, agentId });
  const dispatchFirstMessage = useCallback(
    (prompt: PendingInitialPrompt, agent: string) => {
      if (!effectiveConvId) return;
      if (prompt.pendingTempId !== undefined) {
        sendHandedOffPrompt(effectiveConvId, prompt, agent);
        return;
      }
      const { send, sendSlashCommand } = useChatStore.getState();
      dispatchInitialPrompt(
        prompt,
        agent,
        (text, id, files) => send(text, id, files, { pinnedConversationId: effectiveConvId }),
        (name, args, id) =>
          sendSlashCommand(name, args, id, { pinnedConversationId: effectiveConvId }),
      );
    },
    [effectiveConvId],
  );
  useInitialPromptDispatch({
    conversationId: effectiveConvId,
    agentId: sendAgentId,
    loadingConversation: loadingConversation || activeConversationId !== effectiveConvId,
    dispatch: dispatchFirstMessage,
  });

  // Open state owned here (not inside MainAgentSurface) so the dialog
  // survives a re-mount of the chat surface. Declared BEFORE the
  // loading/error early-returns below — hooks must run in the same
  // order every render.
  // Unbound coding-clone resume: the directory picker, plus the message
  // the user tried to send (replayed once the bind brings the runner
  // online). Declared before the early-return guards (Rules of Hooks).
  const [resumeDirDialogOpen, setResumeDirDialogOpen] = useState(false);
  // The message the user tried to send into an unbound coding clone,
  // PINNED to the session it was typed in. ChatPage stays mounted across
  // `/c/:a → /c/:b`, so without the `sessionId` pin a stashed prompt
  // would replay into whatever session is active when a runner next comes
  // online — leaking the message into a different conversation. Keyed by
  // session id, it only ever replays into the clone it was meant for.
  const [pendingResumePrompt, setPendingResumePrompt] = useState<{
    sessionId: string;
    text: string;
    files: File[];
    composerParts?: ComposerDraftPart[];
    replyDraft?: StoredReplyDraft;
    viewingEligible?: boolean;
    viewingTagsSessions?: boolean;
    viewingDismissed?: boolean;
    draftSubmission?: SessionDraftSubmission;
  } | null>(null);

  // Replay the queued message once the picker's bind brings the runner
  // online — but ONLY while still viewing the session it was pinned to.
  // Waiting on runnerOnline (not firing immediately after the POST) avoids
  // racing the runner's async boot — same readiness gate the initial-prompt
  // effect uses. If the user switched away before the clone started, the
  // prompt stays pinned and waits; it never floats into another session.
  useEffect(() => {
    if (pendingResumePrompt === null || !agentId || !effectiveConvId) return;
    if (pendingResumePrompt.sessionId !== effectiveConvId) return;
    if (runnerOnline !== true) return;
    const {
      text,
      files,
      composerParts,
      replyDraft,
      viewingEligible,
      viewingTagsSessions,
      viewingDismissed,
      draftSubmission,
    } = pendingResumePrompt;
    setPendingResumePrompt(null);
    const delivery = prepareViewingDelivery(
      { text, files, composerParts, replyDraft },
      effectiveConvId,
      {
        viewingEligible,
        viewingTagsSessions,
        suppressed: viewingDismissed,
      },
    );
    void useChatStore.getState().send(delivery.text, agentId, files, {
      ...(delivery.composerParts ? { composerParts: delivery.composerParts } : {}),
      replyDraft: delivery.replyDraft,
      pinnedConversationId: effectiveConvId,
      ...(draftSubmission ? { draftSubmission } : {}),
      ...(delivery.viewingBaseDraft ? { viewingBaseDraft: delivery.viewingBaseDraft } : {}),
      ...(viewingEligible !== undefined ? { viewingEligible } : {}),
      ...(viewingTagsSessions ? { viewingTagsSessions: true } : {}),
      ...(viewingDismissed !== undefined ? { viewingDismissed } : {}),
    });
  }, [pendingResumePrompt, runnerOnline, agentId, effectiveConvId]);

  // A pending blocking card parks the turn, so suppress shimmer. Must sit before the
  // early returns (Rules of Hooks); a boolean selector avoids re-rendering on every
  // streaming frame.
  const hasPendingElicitation = useChatStore((s) => s.blocks.some(isPendingBlockingElicitation));

  // Single-session snapshot (shared cache with chatStore.bindStream).
  // Must be declared BEFORE the early-return guards below — otherwise
  // the hook is skipped on renders that hit the loading/error branches,
  // tripping React's "rendered fewer hooks than expected".
  const {
    session: activeSession,
    isLoading: sessionLoading,
    error: activeSessionError,
  } = useSession(sessionConvId ?? null);
  const sessionMetadataStale = useChatStore(
    (state) => state.conversationId === sessionConvId && state.sessionMetadataStale,
  );
  useReportConversationShown({
    conversationId: sessionConvId,
    loadedSessionId: activeSession?.id,
    activeConversationId,
    loading: loadingConversation,
    loadError: conversationLoadError,
  });

  // Orchestrator-only: polly's children inherit its agentName, so the gate
  // needs the session predicate (parent linkage), not a bare name check. An
  // eligible session's Smart Routing option lives in the gear modal — Claude
  // Code / Codex fold it into the Model dropdown (the server routes native
  // panes per turn via /model injection); other routable agents get a
  // standalone Switch row. The session's host row feeds the per-family
  // gateway check the external router requires.
  const serverInfo = useServerInfo();
  const { data: hostRows } = useHosts();
  // During the temp window there is no server session, so fall back to the
  // seeded chosen host so routing's per-family gateway guard runs against the
  // real host (not the "unknown host reads as backed" default).
  const effectiveHostId =
    activeSession?.hostId ?? (isTempConvId(activeConversationId) ? composerSeededHostId : null);
  // A just-created (temp) conversation has no server session row yet, so
  // derive routing eligibility from the optimistic seed (bound agent + create
  // harness) through the SAME guards — never assume a temp id is eligible.
  const optimisticRoutingSession =
    activeSession == null && isTempConvId(activeConversationId) && boundAgentName != null
      ? { agentName: boundAgentName, parentSessionId: null, harness: composerSessionHarness }
      : null;
  // Sub-agent routing is a separate knob with a different gate: a native CLI
  // can't per-turn route itself, but the sub-agents it spawns are routed per
  // spawn — where the launch actually installed that apparatus. See
  // isSubagentRoutingSession for which classes qualify; for native sessions
  // this is their only routing control.
  const subagentRoutingEligible = isSubagentRoutingEligible(serverInfo, activeSession);

  // Non-null only when the active session is a sub-agent (child): the
  // composer then peeks a "Chatting with sub-agent …" tray and the
  // scroll-pinned "Working…" tab is suppressed (the tray owns that slot).
  const subAgentLabel = subAgentComposerLabel(activeSession);

  // Hoisted above the early-return guards so the title-update effect can read them.
  const activeConv = sessionConvId ? sessionRow : null;

  // Keep the parent's Stop action live while its turn waits on an elicitation.
  // Child activity and display suppression belong to `showsWorking` below.
  const { isWorking, indicatorSendInFlight } = useWorkingSignals({
    status,
    sessionStatus,
    hasPendingInitialMessage,
    nativeInputPending,
    conversationId: sessionConvId,
  });
  // Managed-sandbox stages own the in-progress slot with specific pipeline
  // copy. A normal terminal runner launch keeps the standard Working shimmer
  // so startup does not introduce a second, special chat state.
  const spinUpInFlight = sandboxLaunching;
  const showsWorking = computeShowsWorking(sessionStatus, {
    hasPendingElicitation,
    runnerOnline,
    backgroundTaskCount,
    // Optimistic: light up the moment this client dispatches, without waiting
    // for the server's ``running``. The sidebar row already reads this same
    // flag (``isStartingUp`` in Sidebar.tsx), so the two agreed only once the
    // server confirmed; now they agree immediately.
    localSendInFlight: indicatorSendInFlight && !spinUpInFlight,
  });

  // A fork of a coding session carries the source id in this label (set by
  // fork_conversation). It is provenance — it persists after the clone is
  // bound — so it identifies the source (for the picker's prefill) but is
  // NOT sufficient to decide whether to OPEN the picker. Prefer the
  // snapshot's labels, falling back to the sidebar row.
  const forkSourceId =
    activeSession?.labels?.["omnigent.fork.source_id"] ??
    activeConv?.labels?.["omnigent.fork.source_id"] ??
    null;
  // Only an *unbound* fork (no workspace yet) routes the offline guard to
  // the directory picker — which binds + launches. A bound fork that is
  // merely offline gets the CLI reconnect dialog like any other session;
  // opening the picker for it would 400 ("already has a runner bound").
  // Mirrors the server's needs_workspace flag (fork label + workspace NULL).
  const isUnboundFork = isUnboundCodingFork({
    forkSourceId,
    workspace: activeSession?.workspace ?? activeConv?.workspace ?? null,
  });
  // An unbound session (no host, no runner — e.g. an imported one) routes the
  // offline guard to the directory picker (bind + launch a runner on a chosen
  // machine) instead of the terminal reconnect dead-end — but only when that
  // resume would actually work. The picker calls launch_runner, which requires
  // the caller to OWN the session (a shared non-owner 404s), and — for imports —
  // only harnesses that reconstruct context from the omnigent transcript carry
  // onto a chosen host (kimi can't resume at all; kiro/qwen resume from a local
  // file that lives on the original machine). Everything else falls through to
  // the reconnect path rather than a picker that would fail or start blank.
  // See unboundSessionResumableInApp. The picker itself handles the no-online-
  // host case, so we don't gate on host availability here.
  const importSource =
    activeSession?.labels?.[IMPORT_SOURCE_LABEL_KEY] ??
    activeConv?.labels?.[IMPORT_SOURCE_LABEL_KEY] ??
    null;
  const canResumeOnLocalHost = unboundSessionResumableInApp({
    unbound:
      (activeSession?.hostId ?? activeConv?.host_id ?? null) === null &&
      (activeSession?.runnerId ?? activeConv?.runner_id ?? null) === null,
    isOwner: isOwnerLevel(activeSession?.permissionLevel ?? activeConv?.permission_level ?? null),
    importSource,
  });
  const routesToResumePicker = opensResumePicker({
    unboundFork: isUnboundFork,
    resumableUnbound: canResumeOnLocalHost,
    sandboxLaunching,
  });

  // Author labels show only once a session is shared. A non-owner viewer
  // already implies a share; the owner needs the grant list (manage-only,
  // which the owner can read) to know they granted access to anyone else.
  // Hooks stay above the early-return guards (rules-of-hooks).
  const viewerId = getCurrentAuthorId();
  const { data: directSessionOwner } = useSessionOwner(
    viewerId !== null && activeConv?.owner == null ? (sessionConvId ?? null) : null,
  );
  const sessionOwner = activeConv?.owner ?? directSessionOwner ?? null;
  const viewerOwnsSession = sessionOwner !== null && sessionOwner === viewerId;
  const { data: ownerGrants } = usePermissions(
    viewerOwnsSession && sessionConvId ? { kind: "session", id: sessionConvId } : null,
  );
  const isSessionShared = isSessionSharedWithOthers(sessionOwner, viewerId, ownerGrants);

  // The open session's derived liveness — the single signal the chat
  // surface switches on to pick the right affordance (normal chat, a
  // non-blocking "wake the runner" hint, or the reconnect
  // dialog). See `useSessionLiveness`. `runnerOnline` above is still read
  // directly for terminal-view gating (the PTY is dead the moment the
  // runner tunnel drops, independent of host state).
  // `turnActive` (the chat-level status is "streaming" the instant a send
  // is dispatched) upgrades an asleep-but-host-up session to `starting`:
  // sending to a stopped runner relaunches it, and the user should see the
  // same "Connecting…" intermediate as a fresh launch rather than a gap.
  //
  // Fall back to the single-session snapshot when the sidebar row is absent
  // (a directly-opened `/c/:id`, a child/sub-agent, or an off-page session)
  // so `host_id` still reaches the hook — otherwise a host-bound, host-down
  // session misclassifies as `local_stranded` and shows the wrong reconnect
  // path. See `livenessRowFromSession`.
  //
  // Always source `host_resumable` from the session snapshot — the sidebar
  // `Conversation` row doesn't carry it. activeSession is loaded for the open
  // session, so a host-bound, host-down session whose host is a resumable
  // managed host classifies as `host_asleep` (composer open, send wakes it)
  // instead of dead-ending on `host_offline`.
  //
  // Also prefer the snapshot's `permissionLevel` over the sidebar row's when
  // it's resolved: the hook derives `host_offline`'s `isOwner` from this
  // level, and a deployment whose session list is owner-only (the caller's
  // effective level omitted, e.g. a managed server) leaves the
  // row's `permission_level` null — which would read permissively as "owner"
  // and offer a non-owner the host-reconnect path. The single-session
  // snapshot always carries the authoritative level.
  const livenessRow: LivenessRow | null = activeConv
    ? {
        ...activeConv,
        permission_level: activeSession?.permissionLevel ?? activeConv.permission_level,
        host_resumable: activeSession?.hostResumable ?? false,
        kind: activeSession?.kind,
        // Skip the cold-boot grace for imports (nothing is booting) so the
        // resume picker shows at once. Snapshot labels win; sidebar row is the
        // fallback for an off-page session.
        imported: Boolean((activeSession?.labels ?? activeConv.labels)?.[IMPORT_SOURCE_LABEL_KEY]),
      }
    : livenessRowFromSession(activeSession);
  // Host-switch launch marker; see the store field. Keeps this surface's
  // liveness in step with AppShell's, which drives the startup spinner.
  const runnerLaunchedAt = useChatStore((s) => s.runnerLaunchedAt);
  const liveness = useSessionLiveness(sessionConvId ?? undefined, livenessRow, {
    turnActive: status === "streaming",
    launchedAt: runnerLaunchedAt,
  });

  // Browser tab title mirrors the header; "● " flags main-session work in background tabs.
  // Sessions missing from the loaded sidebar rows use their snapshot (sub-agent name for
  // children), and untitled sessions read "New session" to match their sidebar row.
  const sessionTabTitle =
    activeSession?.parentSessionId != null
      ? (boundAgentBySession?.name ?? boundAgentName ?? subAgentLabel ?? null)
      : (activeSession?.title ?? null);
  useEffect(() => {
    const fallback = effectiveConvId ? UNTITLED_CONVERSATION_LABEL : appName;
    const base = truncateTitle(activeConv?.title || sessionTabTitle || fallback);
    document.title = showsWorking ? `● ${base}` : base;
  }, [activeConv?.title, sessionTabTitle, showsWorking, effectiveConvId, appName]);

  const sessionModelOptions = useChatStore((s) => s.codexModelOptions);
  const sessionLlmModel = useChatStore((s) => s.llmModel);
  const sessionModelOverride = useChatStore((s) => s.sessionModelOverride);
  const fallbackPickerKind = modelPickerKindForConv({
    labels: activeSession ? (activeSession.labels ?? {}) : (activeConv?.labels ?? {}),
    harness: activeSession?.harness ?? null,
  });
  const historyGeneration = useChatStore((state) => state.historyGeneration);
  const codexRateLimitHostId =
    sessionMetadataStale ||
    activeSessionError ||
    activeSession?.id !== sessionConvId ||
    liveness.kind === "host_offline" ||
    liveness.kind === "host_asleep"
      ? null
      : (activeSession?.hostId ?? activeSession?.effectiveHostId ?? null);
  const codexRateLimitModel =
    sessionModelOverride ??
    sessionLlmModel ??
    activeSession?.modelOverride ??
    activeSession?.running ??
    activeSession?.launched ??
    activeSession?.requested ??
    null;
  const codexRateLimitBindingKey = [
    activeSession?.runnerId ?? "",
    activeSession?.labels?.["omnigent.session_choice"] ?? "",
    activeSession?.labels?.["omnigent.provider_override"] ?? "",
  ].join("\u001f");
  const quotaQuery = useCodexRateLimits(
    codexRateLimitHostId,
    fallbackPickerKind === "codex" && codexRateLimitHostId != null,
    {
      sessionId: sessionConvId ?? null,
      model: codexRateLimitModel,
      historyGeneration,
      bindingKey: codexRateLimitBindingKey,
    },
  );
  // A launching sandbox has no host to probe until it is bound, so fall back to
  // its provider's preview for the harnesses sandboxes run.
  const sandboxPreviewHarness =
    fallbackPickerKind === "claude"
      ? "claude-native"
      : fallbackPickerKind === "codex"
        ? "codex-native"
        : fallbackPickerKind === "pi"
          ? "pi-native"
          : null;
  const sandboxPreviewOptions = useSandboxLaunchModelOptions(
    sandboxStatus,
    activeSession?.hostId ?? null,
    sandboxPreviewHarness,
    activeSession?.agentId ?? null,
    !activeSession?.inferenceConfigured &&
      sandboxPreviewHarness !== null &&
      sessionModelOptions.length === 0,
  );
  // Teach the new-session picker what this sandbox's harness really offers,
  // and drop a launch pick it cannot run once its catalog arrives.
  const { data: sandboxHostRows } = useHosts({ includeSandbox: true });
  const sessionSandboxProvider =
    sandboxHostRows?.find((row) => row.host_id === activeSession?.hostId)?.sandbox_provider ??
    sandboxStatus?.provider ??
    null;
  const sandboxSessionCatalogActive =
    activeSession != null &&
    activeConversationId === activeSession.id &&
    !activeSession.inferenceConfigured;
  useRememberSandboxSessionCatalog(
    sessionSandboxProvider,
    sandboxPreviewHarness,
    activeSession?.agentId ?? null,
    sessionModelOptions,
    sandboxSessionCatalogActive,
  );
  useSandboxLaunchSelectionCheck(
    activeSession?.id ?? null,
    sandboxPreviewHarness,
    sessionModelOptions,
    sandboxSessionCatalogActive,
  );

  // The session is unreachable and a message can't wake it: the host is
  // offline (host-bound) or it isn't host-bound and the runner is down.
  // `runner_asleep` is deliberately NOT here — there the host relaunches
  // the runner on the next message, so the send must go through.
  // An in-flight managed-sandbox launch also looks unreachable to
  // liveness (no host bound yet) but is the opposite: the server parks
  // the next message on the launch rendezvous and forwards it once the
  // sandbox is up, so the send must go through. A FAILED launch keeps
  // normal unreachable handling.
  const isUnreachable =
    !sandboxLaunching && (liveness.kind === "host_offline" || liveness.kind === "local_stranded");

  // Sub-agent (child) sessions aren't returned by the sidebar list, so
  // ``activeConv`` is null for them — the snapshot (fetched above as
  // ``activeSession``) is the only place we can learn the user's
  // effective permission level for a child.
  const permissionLevel = derivePermissionLevel(
    activeSession,
    sessionLoading,
    activeConv,
    effectiveConvId,
    conversationsLoaded,
  );
  const permissionPending = isPermissionLevelPending(
    activeSession,
    sessionLoading,
    activeConv,
    effectiveConvId,
    conversationsLoaded,
  );
  const reconnectHostId = activeSession?.hostId ?? activeConv?.host_id ?? null;
  const reconnectHostOnline = useSessionHostOnline(effectiveConvId ?? undefined);
  const {
    reconnect,
    reconnectsArca,
    sandboxStarting,
    dialogOpen,
    setDialogOpen,
    localReconnect,
    arcaReconnect,
  } = useSessionReconnect({
    sessionId: effectiveConvId ?? null,
    hostId: reconnectHostId,
    hostName: hostRows?.find((row) => row.host_id === reconnectHostId)?.name,
    hostResumable: activeSession?.hostResumable ?? false,
    hostOnline: reconnectHostOnline,
    isOwner: isOwnerLevel(permissionLevel),
  });
  // A message to an offline Arca host reconnects it from the desktop and waits
  // in the queue until the host is back.
  const sendReconnectsArca = isUnreachable && liveness.kind === "host_offline" && reconnectsArca;

  const onSend = useCallback(
    (
      text: string,
      files?: File[],
      // Separate channels: a message can be both a reply and an inline draft.
      replyDraft?: StoredReplyDraft,
      composerParts?: ComposerDraftPart[],
      options?: ComposerSendOptions,
    ) => {
      if (!agentId) return;
      // No server session yet (still creating) — nothing to POST to.
      if (isTempConvId(effectiveConvId)) return;
      const submission = claimPendingViewingSubmission();
      const draftSubmission = submission?.draftSubmission;
      const baseText = submission ? submission.base.text : text;
      const baseFiles = submission ? submission.base.sendFiles : files;
      const baseReplyDraft = submission ? submission.base.replyDraft : replyDraft;
      const baseParts = submission ? submission.base.parts : composerParts;
      const viewingMeta = submission
        ? {
            viewingEligible: submission.viewingEligible,
            ...(submission.tagsSessions ? { viewingTagsSessions: true } : {}),
            ...(submission.viewingDismissed !== undefined
              ? { viewingDismissed: submission.viewingDismissed }
              : {}),
          }
        : undefined;
      // An unbound coding clone (fork-source label) needs a directory before
      // it can run: open the picker and stash this message to replay after
      // the bind. Pin the prompt to THIS session so it replays here, never
      // into a session the user may switch to first; carry any attachments
      // so the replay sends the same payload.
      if (effectiveConvId && runnerOnline === false && routesToResumePicker) {
        setPendingResumePrompt({
          sessionId: effectiveConvId,
          text: baseText,
          files: baseFiles ?? [],
          ...(baseParts ? { composerParts: baseParts } : {}),
          replyDraft: baseReplyDraft,
          ...(draftSubmission ? { draftSubmission } : {}),
          ...viewingMeta,
        });
        setResumeDirDialogOpen(true);
        return;
      }
      // Recover the unreachable host before dispatching another turn.
      if (effectiveConvId && isUnreachable) {
        void reconnect();
        // Posting now could record a failed turn, so the message waits for the host.
        // Preserve the pre-marker 5-arg call shape (no ordered composer parts) so
        // legacy attachment order is unchanged when waiting for host reconnect.
        if (sendReconnectsArca) {
          useChatStore
            .getState()
            .enqueueMessage(baseText, baseFiles, baseReplyDraft, effectiveConvId, {
              waitingForHost: true,
              ...(draftSubmission ? { draftSubmission } : {}),
              ...viewingMeta,
            });
        }
        return;
      }
      // Queue instead of POSTing now (see shouldQueueSend). enqueueMessage flushes
      // FIFO immediately when genuinely idle, so nothing stalls. With the
      // always-steer preference on, a mid-turn follow-up skips the queue and is
      // POSTed now instead.
      const chat = useChatStore.getState();
      // A codex /side command opens its own side chat off the parent thread, so
      // it must POST now even mid-turn rather than park in the queue (see the
      // matching gate in the store's send()). Only the native-fork harness
      // routes /side through send; generic /side is intercepted in the composer.
      const rawMessageText = baseParts ? composerPartsToText(baseParts) : baseText;
      const hasSendAttachments = baseParts
        ? baseParts.some((part) => part.type === "attachment")
        : (baseFiles?.length ?? 0) > 0;
      const opensSideChat =
        usesNativeSideChatFork(chat.sessionHarness) &&
        isSideChatCommand(rawMessageText, hasSendAttachments);
      const isClaudeCompact =
        chat.sessionHarness === "claude-native" &&
        !hasSendAttachments &&
        /^\s*\/compact(?:\s|$)/.test(rawMessageText);
      const isClaudeBtw =
        chat.sessionHarness === "claude-native" &&
        !hasSendAttachments &&
        /^\s*\/btw(?:\s|$)/.test(rawMessageText);
      const isCommandSend = pendingCommandSend || submission?.isCommand === true;
      const canAdvanceAfterSend =
        Boolean(effectiveConvId) &&
        !isCanvasPathname(pathname, rebasePath("/canvas")) &&
        !isCommandSend &&
        !opensSideChat &&
        !isCompactControl(chat.sessionHarness, rawMessageText, baseFiles) &&
        !isClaudeCompact &&
        !isClaudeBtw;
      if (
        shouldQueueSend(
          chat.conversationId,
          chat.status,
          chat.sessionStatus,
          chat.queuedMessages,
          readAlwaysSteer() && options?.queue !== true,
          opensSideChat,
          holdsInitialDraft(chat),
        )
      ) {
        chat.enqueueMessage(baseText, baseFiles, baseParts, baseReplyDraft, effectiveConvId, {
          ...viewingMeta,
          ...(draftSubmission ? { draftSubmission } : {}),
          ...(canAdvanceAfterSend ? { drainInStore: true } : {}),
        });
        if (canAdvanceAfterSend && effectiveConvId) {
          dispatchSendAdvance(effectiveConvId, routeVisitRef.current.key);
        }
        return;
      }
      let sendText = text;
      let sendParts = composerParts;
      let sendReplyDraft = replyDraft;
      let viewingBaseDraft: ViewingBaseDraft | undefined;
      if (submission) {
        if (submission.viewingEligible) {
          const liveTarget = readEffectiveViewingTarget(chat.conversationId, {
            suppressed: submission.viewingDismissed,
          });
          const applied = applyViewingMarkerToOutgoing(submission.base, liveTarget, {
            tagsSessions: submission.tagsSessions,
          });
          sendText = applied.outgoing.text;
          sendParts = applied.outgoing.parts;
          sendReplyDraft = applied.outgoing.replyDraft;
          viewingBaseDraft = applied.viewingBaseDraft;
        } else {
          sendText = submission.base.text;
          sendParts = submission.base.parts;
          sendReplyDraft = submission.base.replyDraft;
        }
      }
      const sendPromise = useChatStore.getState().send(sendText, agentId, baseFiles, {
        ...(sendParts ? { composerParts: sendParts } : {}),
        replyDraft: sendReplyDraft,
        pinnedConversationId: effectiveConvId,
        ...(draftSubmission ? { draftSubmission } : {}),
        ...(viewingBaseDraft ? { viewingBaseDraft } : {}),
        ...viewingMeta,
        onConversationCreated: (newId) => {
          // Eager URL update: the moment the server tells us this
          // conversation's id, promote `/` → `/c/:newId`. Replace (not
          // push) so the back button takes the user wherever they came
          // from rather than to a stale `/`.
          navigate(`/c/${newId}`, { replace: true });
        },
      });
      if (canAdvanceAfterSend && effectiveConvId) {
        const sentFromId = effectiveConvId;
        const sentVisitSeq = routeVisitRef.current.seq;
        const sentRouteKey = routeVisitRef.current.key;
        void sendPromise.then(
          (accepted) => {
            if (
              accepted &&
              routeVisitRef.current.seq === sentVisitSeq &&
              routeVisitRef.current.key === sentRouteKey
            ) {
              dispatchSendAdvance(sentFromId, sentRouteKey);
            }
          },
          () => {},
        );
      }
    },
    [
      agentId,
      effectiveConvId,
      pathname,
      rebasePath,
      runnerOnline,
      routesToResumePicker,
      isUnreachable,
      sendReconnectsArca,
      reconnect,
      navigate,
    ],
  );

  const onSendSlashCommand = useCallback(
    (name: string, args: string) => {
      if (!agentId) return;
      // Slash commands aren't replayed (an edge), but still route an unbound
      // coding clone to the directory picker so it isn't a dead end.
      if (effectiveConvId && runnerOnline === false && routesToResumePicker) {
        setResumeDirDialogOpen(true);
        return;
      }
      if (effectiveConvId && isUnreachable) {
        void reconnect();
        return;
      }
      void useChatStore.getState().sendSlashCommand(name, args, agentId, {
        pinnedConversationId: effectiveConvId,
        onConversationCreated: (newId) => {
          navigate(`/c/${newId}`, { replace: true });
        },
      });
    },
    [
      agentId,
      effectiveConvId,
      runnerOnline,
      routesToResumePicker,
      isUnreachable,
      reconnect,
      navigate,
    ],
  );

  const onStop = useCallback(() => {
    useChatStore.getState().stop();
  }, []);

  // A client-only conversation has no server session to POST to yet. Keep the
  // composer editable so the user can draft the next message during creation,
  // but gate submission until the temp id is promoted below.
  const sendDisabledReason = isTempConvId(effectiveConvId) ? "Starting the session…" : null;
  const advancing =
    openChat &&
    openChat.activeId !== openChat.openedId &&
    (loadingConversation || activeConversationId !== effectiveConvId);
  const readOnlyReason = advancing
    ? "Loading the latest session…"
    : openChat?.boundary
      ? "The next session is unavailable."
      : readOnlyReasonForSessionLabels(activeSession, activeConv);
  // Opening an asleep sandbox's session presses Reconnect host for the user. The
  // snapshot's launch stage counts too: the chat store may not have loaded it yet.
  const autoWakeLaunch = sandboxStatus ?? activeSession?.sandboxStatus ?? null;
  const sandboxAutoWakeAllowed: boolean | null =
    !sessionConvId || !activeSession || liveness.kind === "unknown"
      ? null
      : canAutoWakeSandbox({
          asleep: liveness.kind === "host_asleep",
          launching: autoWakeLaunch !== null && !isSandboxLaunchStopped(autoWakeLaunch),
          // Only where Reconnect host itself is offered and enabled: the composer
          // hides it in a sub-agent view and disables it when read-only (closed, viewer).
          canEdit: isEditorLevel(permissionLevel) && readOnlyReason === null && !subAgentLabel,
          status: activeSession.status,
        });
  useSandboxAutoWake(sessionConvId, sandboxAutoWakeAllowed, () => void reconnect());
  // Once present, the live session snapshot is authoritative. Memoized so the
  // derived props it feeds (modelPickerKind, effortLevels, wrapperLabel) keep a
  // stable identity across the switch's re-render burst.
  const capabilitySource = useMemo(() => {
    if (activeSession) return capabilitySourceForSession(activeSession);
    // Keep the seeded native identity through the temp-to-real ID handoff,
    // until the session snapshot can supply its wrapper label and harness.
    if (
      isTempConvId(effectiveConvId) ||
      (composerSessionModelSeeded && activeConversationId === effectiveConvId)
    ) {
      const nativeAgent = nativeCodingAgentForHarness(composerSessionHarness);
      const seededLabels: Record<string, string | null> = nativeAgent
        ? { [WRAPPER_LABEL_KEY]: nativeAgent.wrapperLabel }
        : {};
      return {
        labels: seededLabels,
        harness: composerSessionHarness,
        parentSessionId: null,
      };
    }
    return { labels: activeConv?.labels ?? {}, harness: null, parentSessionId: null };
  }, [
    activeSession,
    activeConv,
    effectiveConvId,
    composerSessionHarness,
    composerSessionModelSeeded,
    activeConversationId,
  ]);

  // The active conversation's picker inputs; the full-screen view layers its
  // fallbacks (a chat not created yet, a launching sandbox's catalog) on top.
  const {
    costRoutingEligible,
    modelPickerKind,
    showModels,
    effortLevels,
    showEffort,
    codexModelOptions,
    modelLabelOptions,
    modelsFromLaunchPreview,
    inferenceConfigured,
    inferenceError,
  } = useSessionPickerInputs(undefined, activeSession, {
    capabilitySource,
    routingSession: activeSession ?? optimisticRoutingSession,
    routingHostId: effectiveHostId,
    launchPreviewOptions: sandboxPreviewOptions,
  });

  // When inside a session, only show the bound agent — the session is
  // tied 1:1 to its runner and can't be reassigned. Show all agents on
  // `/` (no active session) so the picker still works for future CLI-
  // started sessions.
  // Prefer the full agent object (with mcp_servers) from the session
  // endpoint when viewing a conversation. Fall back to the sessions-
  // derived list for the `/` (no session) picker view.
  const visibleAgents = useMemo(
    () =>
      boundAgentId
        ? boundAgentBySession
          ? [boundAgentBySession]
          : boundAgentName
            ? [{ id: boundAgentId, name: boundAgentName } as Agent]
            : agents?.filter((a) => a.id === boundAgentId)
        : agents,
    [boundAgentId, boundAgentBySession, boundAgentName, agents],
  );

  const onShowReconnectHelp = useCallback(() => {
    // Unbound sessions need a directory; a bound local host can reconnect directly.
    if (routesToResumePicker) setResumeDirDialogOpen(true);
    else void reconnect();
  }, [routesToResumePicker, reconnect]);

  const sessionProjectId =
    activeConv?.project_id !== undefined ? activeConv.project_id : activeSession?.projectId;
  const newSessionProjectLabel = (activeConv?.labels ?? activeSession?.labels)?.[PROJECT_LABEL_KEY];
  const openNewSession = useCallback(async () => {
    try {
      const projectName = sessionProjectId
        ? (await getProject(sessionProjectId)).name
        : newSessionProjectLabel;
      navigate(projectName ? `/?project=${encodeURIComponent(projectName)}` : "/");
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        navigate("/");
        return;
      }
      toast.error("Couldn't open a new session in this project. Please try again.");
    }
  }, [sessionProjectId, newSessionProjectLabel, navigate]);

  // Loading + error gates for `/c/:id` hydration. Placed after all hooks so the
  // early return can't change the hook order between renders.
  if (effectiveConvId) {
    const promotingTempConversation =
      isTempConvId(effectiveConvId) &&
      activeConversationId !== null &&
      !isTempConvId(activeConversationId);
    // A first message held on screen, such as a handed-off launch's, stays up through the load.
    if (
      !advancing &&
      ((loadingConversation && !hasPendingInitialMessage) ||
        (activeConversationId !== effectiveConvId && !promotingTempConversation))
    )
      return <HydratingPlaceholder />;
    if (conversationLoadError) {
      return (
        <ConversationLoadError conversationId={effectiveConvId} error={conversationLoadError} />
      );
    }
  }

  const mainAgent = (
    <MainAgentSurface
      sessionUiKey={sessionUi.key}
      conversationId={effectiveConvId ?? null}
      terminalSession={
        !activeSessionError && !sessionMetadataStale && activeSession?.id === sessionConvId
          ? activeSession
          : null
      }
      status={status}
      isWorking={isWorking}
      showsWorking={showsWorking}
      runnerOnline={runnerOnline}
      lastTaskError={failedSessionLastError(activeSession)}
      liveness={liveness}
      agentsError={agentsError}
      disabled={!agentId || agentsError !== null}
      onSend={onSend}
      onNewSession={openNewSession}
      onSendSlashCommand={onSendSlashCommand}
      onStop={onStop}
      onShowReconnectHelp={onShowReconnectHelp}
      sendReconnectsArca={sendReconnectsArca}
      sandboxStarting={sandboxStarting}
      agents={visibleAgents}
      selectedAgentId={agentId}
      hasMoreHistory={hasMoreHistory}
      loadingMoreHistory={loadingMoreHistory}
      permissionLevel={permissionLevel}
      permissionPending={permissionPending}
      sessionProjectId={sessionProjectId}
      readOnlyReason={readOnlyReason}
      sendDisabledReason={sendDisabledReason}
      effortLevels={effortLevels}
      showEffort={showEffort}
      showModels={showModels}
      modelPickerKind={modelPickerKind}
      codexModelOptions={codexModelOptions}
      codexRateLimits={
        !quotaQuery.data ||
        quotaQuery.isError ||
        !sessionConvId ||
        !codexRateLimitHostId ||
        activeConversationId !== sessionConvId
          ? { session_provider: null, pool: null, captured_at: 0, limits: [] }
          : quotaQuery.data
      }
      inferenceConfigured={inferenceConfigured}
      inferenceError={inferenceError}
      modelsFromLaunchPreview={modelsFromLaunchPreview}
      modelLabelOptions={modelLabelOptions}
      showCodexPlanMode={shouldShowCodexPlanModeControl(capabilitySource)}
      showClaudePermissionMode={
        shouldShowPermissionModeControl(capabilitySource) ||
        activeSession?.permissionTierState != null
      }
      showCodexApprovalMode={shouldShowCodexApprovalModeControl(capabilitySource)}
      showGoalControl={shouldShowGoalControl(capabilitySource)}
      showClaudeGoalControl={
        shouldShowPollyClaudeGoalControl(activeSession) ||
        shouldShowClaudeNativeGoalControl(capabilitySource)
      }
      showPollyCodexGoalControl={shouldShowPollyCodexGoalControl(activeSession)}
      costRoutingEligible={costRoutingEligible}
      subagentRoutingEligible={subagentRoutingEligible}
      subAgentLabel={subAgentLabel}
      wrapperLabel={capabilitySource.labels[WRAPPER_LABEL_KEY] ?? null}
      sessionLabels={activeConv?.labels}
      fallbackSessionLabels={activeSession?.labels}
    />
  );

  // On `/` (no conversation), the composer would let the user POST a
  // first message and silently create a session — but sessions are
  // bound 1:1 to a local runner that only the CLI can launch. Show
  // the CLI instructions instead so users learn the right entry point.
  if (!effectiveConvId) return <NewChatLandingScreen />;

  // Pick the reconnect dialog's state from the session's host binding, not
  // from liveness: the dialog opens both from an unreachable send AND from the
  // composer's host badge, which offers reconnect whenever the host tunnel is
  // down — including states liveness still calls reachable (a runner that
  // outlived its host). A host-bound session always reconnects via
  // `omnigent host`; only an unbound one relaunches locally. Ownership gates
  // the host command — a non-owner can't reach that machine.
  const hostBound = !!(activeSession?.hostId ?? activeConv?.host_id);
  const reconnectState = hostBound ? "host_offline" : "local_stranded";
  const reconnectIsOwner = isOwnerLevel(permissionLevel);

  return (
    <SessionSharedContext.Provider value={isSessionShared}>
      <OpenChatContext.Provider value={openChat}>
        <SessionLayout mainAgent={mainAgent} />
      </OpenChatContext.Provider>
      <ReconnectSessionDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        localReconnect={localReconnect}
        arcaReconnect={arcaReconnect}
        conversationId={effectiveConvId}
        serverUrl={getCliServerUrl()}
        wrapper={activeConv?.labels?.["omnigent.wrapper"]}
        harness={activeSession?.harness}
        state={reconnectState}
        isOwner={reconnectIsOwner}
        // Source prefill for the Clone tab's fork form. Mirrors AppShell's
        // ForkSessionDialog wiring; the title additionally falls back to the
        // sidebar row, which ChatPage has at hand. The directory is the
        // source's effective worktree, what the fork will branch from.
        sourceTitle={activeConv?.title ?? activeSession?.title}
        sourceWorkspace={effectiveWorktree(activeSession ?? {})}
        sourceHostId={activeSession?.hostId}
        sourceGitBranch={activeSession?.gitBranch}
      />
      {((isUnboundFork && forkSourceId) || canResumeOnLocalHost) && (
        <ResumeWithDirectoryDialog
          open={resumeDirDialogOpen}
          onOpenChange={setResumeDirDialogOpen}
          sessionId={effectiveConvId}
          // Fork clone prefills from its source; a host-less session has none
          // and prefills from its own recorded host/worktree/branch instead.
          sourceSessionId={isUnboundFork ? forkSourceId : null}
          prefill={{
            hostId: activeSession?.hostId ?? null,
            workspace: effectiveWorktree(activeSession ?? {}),
            gitBranch: activeSession?.gitBranch ?? null,
          }}
          serverUrl={getCliServerUrl()}
          wrapper={activeConv?.labels?.["omnigent.wrapper"]}
          harness={activeSession?.harness}
        />
      )}
    </SessionSharedContext.Provider>
  );
}

interface SessionLayoutProps {
  mainAgent: React.ReactNode;
}

/**
 * Inside a conversation: wraps the chat surface. The terminals panel
 * and right rail are managed by AppShell and rendered outside this
 * component as flex siblings.
 *
 * The embedded browser pane is NOT here — it lives as the "Browser"
 * tab inside the right Workspace rail (WorkspacePanel), so it never floats as a
 * mid-page column.
 */
function SessionLayout({ mainAgent }: SessionLayoutProps) {
  return (
    <div className="flex min-h-0 flex-1 overflow-hidden">
      {/* `relative`: positions MainAgentSurface's persistent terminal overlay
          and the composer's file-drop overlay (both absolute inset-0) against
          the main column. */}
      <div data-chat-surface className="relative flex min-w-0 flex-1 flex-col">
        {mainAgent}
      </div>
    </div>
  );
}

interface MainAgentSurfaceProps {
  terminalSession?: Session | null;
  sessionUiKey: number;
  sessionProjectId: string | null | undefined;
  onNewSession: () => void;
  /**
   * Active conversation id, or null when on the landing page. Forwarded
   * to MainTerminalView so the inline terminal can target the right
   * session in terminal-first mode.
   */
  conversationId: string | null;
  status: "idle" | "streaming";
  /** Local stream OR cross-client `session.status: running`. Gates the
   *  composer's Stop/Interrupt button — the parent's OWN turn only. */
  isWorking: boolean;
  /** Display-only main-chat indicator after elicitation/offline gates.
   *  Never includes child-session activity and never gates Stop/Interrupt. */
  showsWorking: boolean;
  /**
   * Strict runner-tunnel liveness. The terminal view remains selectable when
   * this is false and uses it to show the stopped-harness resume state.
   */
  runnerOnline: boolean | undefined;
  /** Active session's last task error when it has failed; forwarded to MainTerminalView so the stopped-terminal state shows why. */
  lastTaskError?: Session["lastTaskError"];
  /** Derived open-session liveness — drives the reconnect hint/banner. */
  liveness: SessionLiveness;
  agentsError: unknown;
  disabled: boolean;
  onSend: (
    text: string,
    files?: File[],
    replyDraft?: StoredReplyDraft,
    composerParts?: ComposerDraftPart[],
    options?: ComposerSendOptions,
  ) => void;
  /**
   * Invoke a skill via the `slash_command` event path. Gated off inside
   * `MainAgentSurface` for terminal-first (native) sessions, where `/skill`
   * is sent as plaintext for the vendor TUI to handle. See
   * `ComposerProps.onSendSlashCommand`.
   */
  onSendSlashCommand?: (name: string, args: string) => void;
  onStop: () => void;
  onShowReconnectHelp: () => void;
  /** Sending reconnects the offline Arca host, so the composer stays enabled. */
  sendReconnectsArca: boolean;
  /** Reconnect host is waking this session's sandbox; the composer host dot spins. */
  sandboxStarting: boolean;
  agents: Agent[] | undefined;
  selectedAgentId: string | null;
  /** Whether older messages exist that haven't been loaded yet. */
  hasMoreHistory: boolean;
  /** Whether a load-more fetch is currently in flight. */
  loadingMoreHistory: boolean;
  permissionLevel: number | null;
  /** The level is still loading, so `permissionLevel`'s null doesn't mean owner yet. */
  permissionPending?: boolean;
  /** Forces composer read-only with the given placeholder when non-null. See ``ComposerProps.readOnlyReason``. */
  readOnlyReason: string | null;
  /** Keeps drafting enabled while temporarily blocking submission. */
  sendDisabledReason: string | null;
  effortLevels: readonly string[];
  /** Show effort controls. */
  showEffort: boolean;
  /** Whether the picker dropdown should include a Models section. */
  showModels: boolean;
  /** Native model picker family, when present. */
  modelPickerKind: NativeModelPickerKind | null;
  /** Runner-owned model picker rows for native sessions. */
  codexModelOptions: readonly NativeModelOption[];
  /** Latest structured Codex account limits reported by the bound Host. */
  codexRateLimits?: CodexRateLimitsSnapshot | null;
  inferenceConfigured?: boolean;
  inferenceError?: string | null;
  /** The rows are a launching sandbox's preview, so a pick has no runner to confirm it. */
  modelsFromLaunchPreview?: boolean;
  /** Session catalog for display labels; host-probe rows remain menu-only. */
  modelLabelOptions?: readonly NativeModelOption[];
  /** Show the Codex Plan-mode toggle. */
  showCodexPlanMode: boolean;
  showClaudePermissionMode?: boolean;
  showCodexApprovalMode?: boolean;
  /** Show the session Goal control. */
  showGoalControl?: boolean;
  /** Show the Claude command-backed Goal control (Claude Code native, or Polly on Claude SDK). */
  showClaudeGoalControl?: boolean;
  /** Show Polly's Codex command-backed Goal control. */
  showPollyCodexGoalControl?: boolean;
  /** Session passes `isCostRoutingSession` (polly orchestrator, not a child). */
  costRoutingEligible: boolean;
  /** Session passes `isSubagentRoutingSession` (top-level, native Claude/Codex or non-native). */
  subagentRoutingEligible: boolean;
  /**
   * Sub-agent instance label when the active session is a child, e.g.
   * ``"check-account-eligibility"``; ``null`` for top-level sessions.
   * Drives the composer's "Chatting with sub-agent …" tray and suppresses
   * the scroll-pinned "Working…" tab (the tray takes that slot). See
   * ``subAgentComposerLabel``.
   */
  subAgentLabel: string | null;
  /** The session's ``omnigent.wrapper`` label; see ``ComposerProps``. */
  wrapperLabel: string | null;
  /**
   * The active session's live list labels, e.g.
   * ``{"omnigent.runner_log_runaway": "2026-…"}``. Drives the runaway-log
   * warning banner above the transcript.
   */
  sessionLabels: Record<string, string> | undefined;
  fallbackSessionLabels: Record<string, string> | undefined;
}

/**
 * The failure cause to surface on a session's terminal/stopped UI, or null.
 * Only a failed session exposes it, mirroring the chat error pill; a stale
 * error left on a session that has since recovered stays hidden.
 */
export function failedSessionLastError(
  session: Pick<Session, "status" | "lastTaskError"> | null | undefined,
): Session["lastTaskError"] | null {
  return session?.status === "failed" ? (session.lastTaskError ?? null) : null;
}

/**
 * Whether terminal-first sessions should replace chat with the inline
 * terminal surface. Runner health is intentionally ignored: an offline
 * stopped/resumable session still needs the empty terminal page so the
 * user can resume from there.
 */
export function shouldShowTerminalSurface(
  conversationId: string | null,
  terminalFirst:
    | {
        isTerminalFirst: boolean;
        view: "chat" | "terminal";
      }
    | null
    | undefined,
  _runnerOnline: boolean | undefined,
): boolean {
  return (
    !!conversationId && terminalFirst?.isTerminalFirst === true && terminalFirst.view === "terminal"
  );
}

/**
 * Whether the terminal surface should be MOUNTED (kept alive), as opposed
 * to shown. Broader than {@link shouldShowTerminalSurface}: once a
 * terminal is reachable, the surface mounts hidden behind the chat view
 * so the WS attach pre-warms in the background and survives Chat/Terminal
 * flips — making both the first open and every return near-instant. With
 * no reachable terminal the surface still mounts while the view is open
 * (it owns the "No terminals available" / reconnect states), but a hidden
 * mount would just dial a dead runner, so it stays unmounted.
 */
export function shouldMountTerminalSurface(
  conversationId: string | null,
  terminalFirst:
    | {
        isTerminalFirst: boolean;
        view: "chat" | "terminal";
        terminalsAvailable: boolean;
      }
    | null
    | undefined,
): boolean {
  if (!conversationId || terminalFirst?.isTerminalFirst !== true) return false;
  return terminalFirst.view === "terminal" || terminalFirst.terminalsAvailable;
}

/**
 * One recently-viewed terminal-first session whose terminal surface stays
 * mounted (hidden) after navigating away, so switching back re-reveals a
 * live attach instead of re-dialing. ``readOnly`` is snapshotted from the
 * session's own permission level while it was active — the current
 * session's permissions must never leak onto a warm background surface.
 */
export interface WarmTerminalEntry {
  conversationId: string;
  readOnly: boolean;
}

/**
 * How many sessions' terminal surfaces stay warm at once (the active one
 * included). Each warm surface holds a WebSocket + a runner-side
 * tmux control client, a WebGL context (browsers cap those per page; losing
 * one falls back to xterm's DOM renderer), and keeps parsing any output
 * its TUI streams while hidden — so the cache is bounded rather than
 * unbounded, but sized to cover a working set of sessions, not just a
 * pair. Idle shells cost ~nothing in the background; the practical
 * ceiling is many simultaneously *busy* TUIs.
 */
export const MAX_WARM_TERMINAL_SURFACES = 8;

/**
 * LRU update for the warm terminal-surface cache: move (or insert)
 * *conversationId* at the most-recent end with the given *readOnly*
 * snapshot, evicting the least-recent entry past
 * {@link MAX_WARM_TERMINAL_SURFACES}. Pure — exported for direct unit
 * testing.
 */
export function updateWarmTerminalSurfaces(
  prev: WarmTerminalEntry[],
  conversationId: string,
  readOnly: boolean,
): WarmTerminalEntry[] {
  const rest = prev.filter((e) => e.conversationId !== conversationId);
  return [...rest, { conversationId, readOnly }].slice(-MAX_WARM_TERMINAL_SURFACES);
}

/**
 * The conversation scroll surface + composer — the content of the
 * "Main Agent" tab (and also the standalone view on `/`).
 *
 * In terminal-first sessions, when the header switcher is set to
 * Terminal, the conversation + composer are replaced by an inline
 * `MainTerminalView`. The switcher itself stays visible (in the header,
 * see ViewModeToggle) so the user can flip back to Chat.
 */
const MainAgentSurface = memo(function MainAgentSurfaceImpl({
  sessionUiKey,
  sessionProjectId,
  conversationId,
  terminalSession,
  status,
  isWorking,
  showsWorking,
  runnerOnline,
  lastTaskError,
  liveness,
  agentsError,
  disabled,
  onSend,
  onSendSlashCommand,
  onNewSession,
  onStop,
  onShowReconnectHelp,
  sendReconnectsArca,
  sandboxStarting,
  agents,
  selectedAgentId,
  hasMoreHistory,
  loadingMoreHistory,
  permissionLevel,
  permissionPending,
  readOnlyReason,
  sendDisabledReason,
  effortLevels,
  showEffort,
  showModels,
  modelPickerKind,
  codexModelOptions,
  codexRateLimits,
  inferenceConfigured,
  inferenceError,
  modelsFromLaunchPreview,
  modelLabelOptions,
  showCodexPlanMode,
  showClaudePermissionMode = false,
  showCodexApprovalMode = false,
  showGoalControl = false,
  showClaudeGoalControl = false,
  showPollyCodexGoalControl = false,
  costRoutingEligible,
  subagentRoutingEligible,
  subAgentLabel,
  wrapperLabel,
  sessionLabels,
  fallbackSessionLabels,
}: MainAgentSurfaceProps) {
  const serverInfo = useServerInfo();
  const terminalFirst = useTerminalFirst();
  // Streaming-hot subscriptions and the bubble pipeline live in <Transcript>.
  // The turn rail is a hover minimap with no mobile affordance (CSS-hidden
  // under `md`). Gate its MOUNT — not just its visibility — on the viewport so
  // mobile never mounts observers and history listeners for a rail it can't see.
  const isMobileViewport = useIsMobileViewport();
  // Mirrors ChatPage's `sandboxLaunching`: while the managed-sandbox
  // launch runs, the composer must stay sendable — the server parks
  // the message on the launch rendezvous — even though liveness reads
  // the not-yet-host-bound session as stranded.
  const sandboxStatus = useChatStore((s) => s.sandboxStatus);
  const sandboxLaunching = sandboxStatus !== null && sandboxStatus.stage !== "failed";
  // Render the inline terminal whenever the user has opted in via the
  // connection pill. The terminal surface owns its no-terminal state,
  // including stopped/resumable sessions, and the connection indicator
  // remains below it for offline sessions.
  const showTerminal = shouldShowTerminalSurface(conversationId, terminalFirst, runnerOnline);
  // With the panes view, a split beside the chat stays on screen in Chat, the chat in its pane.
  const {
    inPanes: chatInPanes,
    host: chatPaneHost,
    marked: chatMarked,
  } = useChatInPanes(conversationId, !showTerminal);
  useMessageDeepLinkChatView(conversationId);

  // All hook calls below must run on every render regardless of
  // `showTerminal` — Rules of Hooks. The single return at the bottom
  // renders the persistent terminal overlay and, when the terminal view
  // is closed, the chat surface beside it.
  //
  // The bubble pipeline (buildBubbles, the turn rail, elicitation floats,
  // the working indicator) and its streaming-hot store subscriptions live in
  // `<Transcript>` — the only subtree that re-renders per SSE frame. This
  // surface subscribes to nothing hot, so the composer and chrome below bail
  // out of streaming-frame re-renders.

  const composerRef = useRef<ComposerHandle>(null);
  const sendCodeBlock = useCallback((text: string) => {
    const sent = composerRef.current?.sendText(text) ?? false;
    if (!sent) toast.error("This session can't take a message right now.");
    return sent;
  }, []);

  // Stable, so the memoized transcript doesn't re-render when the composer does.
  const editSentMessage = useCallback(
    (message: SentMessage) => composerRef.current?.editSentMessage(message),
    [],
  );
  // Cold selector (harness rarely changes) — gates the selection popup's "Ask
  // in side chat" action to harnesses that support side chat.
  const selectionSessionHarness = useChatStore((s) => s.sessionHarness);
  const canStartSideChat = useCanStartSideChat(conversationId, permissionLevel);

  // Ref forwarded to SelectionPopup to scope selection detection to the
  // conversation area, preventing selections in the composer from triggering
  // the popup. Mirrored into state (`containerEl`) so JumpToTopButton — which
  // renders inside this wrapper, outside the mask-faded scroll viewport — can
  // attach its hover listeners to the wrapper (the common ancestor of both the
  // scroll area and the pill, so moving the cursor onto the pill keeps it live).
  const conversationRef = useRef<HTMLElement | null>(null);
  const [containerEl, setContainerEl] = useState<HTMLElement | null>(null);
  const setConversationEl = useCallback((el: HTMLDivElement | null) => {
    conversationRef.current = el;
    setContainerEl(el);
  }, []);
  // Typing in the conversation starts a message in the composer.
  useTypeToComposer(() => composerRef.current?.focus(), conversationRef, {
    enabled: !showTerminal,
  });
  const [terminalSurfaceEl, setTerminalSurfaceEl] = useState<HTMLElement | null>(null);
  // True only while the chat/terminal surface is the frontmost thing on screen.
  // Drives both native overlays so neither floats over an opened drawer.
  const surfaceFrontmost = useSurfaceFrontmost(
    showTerminal ? terminalSurfaceEl : containerEl,
    !!conversationId,
  );
  const { nativeMobileHeaderMode, scrollToBottomOnSessionOpen } = useSessionNavigationPreferences();
  const sidebarOpen = useAppShellSidebarOpen();
  useEffect(() => {
    if (!isIOSShell()) return;
    setNativeServerSwitcherHidden(
      shouldHideNativeServerSwitcher({
        frontmost: surfaceFrontmost,
        sidebarOpen,
        headerMode: nativeMobileHeaderMode,
        serverSwitcherHidden: serverSwitcherHiddenForSurface(surfaceFrontmost),
      }),
    );
  }, [nativeMobileHeaderMode, sidebarOpen, surfaceFrontmost]);
  useEffect(() => {
    if (!isIOSShell()) return;
    return () => setNativeServerSwitcherHidden(true);
  }, []);
  // The conversation's scroll container + the StickToBottom controls needed to
  // override its bottom-lock, lifted out of the context by
  // ConversationScrollRefBridge so the pinned-but-unmasked JumpToTopButton can
  // read and drive the scroll.
  const [scroller, setScroller] = useState<ConversationScroller | null>(null);
  const autoScrolledConversationIdRef = useRef<string | null>(null);
  // While the iOS edge-swipe is driving the sidebar drawer, make the transcript
  // ignore the finger so it doesn't scroll along with the drag. On iOS the page
  // is viewport-locked, so the transcript scrolls as an inner overflow:auto
  // element (`scroller.el`) that the native shell can't reach via
  // webView.scrollView — it has to be frozen here in the DOM. The native drag
  // stream marks when a drag is live; for its duration the scroller stops
  // responding to touch (pointer-events:none), its overflow is locked, and its
  // scroll offset is pinned so neither a finger-drag nor leftover momentum can
  // move it. Everything is restored when the drag settles (open/close).
  useEffect(() => {
    const el = scroller?.el;
    if (!el) return;
    let frozenTop: number | null = null;
    const pin = () => {
      if (frozenTop != null) el.scrollTop = frozenTop;
    };
    const freeze = () => {
      if (frozenTop != null) return;
      frozenTop = el.scrollTop;
      el.style.pointerEvents = "none";
      el.style.overflowY = "hidden";
      el.addEventListener("scroll", pin);
    };
    const thaw = () => {
      if (frozenTop == null) return;
      el.removeEventListener("scroll", pin);
      el.style.pointerEvents = "";
      el.style.overflowY = "auto";
      frozenTop = null;
    };
    const unsubscribe = onNativeSidebarDrag((phase) => {
      if (phase === "begin" || phase === "move") freeze();
      else thaw();
    });
    return () => {
      unsubscribe();
      thaw();
    };
  }, [scroller]);
  const [sendScrollNonce, setSendScrollNonce] = useState(0);
  const handleSend = useCallback(
    (...args: Parameters<typeof onSend>) => {
      setSendScrollNonce((n) => n + 1);
      // Forward verbatim: a trailing optional must stay omitted, not `undefined`.
      onSend(...args);
    },
    [onSend],
  );
  // Wrap the slash-command sender the same way (scroll to bottom on send).
  // Gated off for native-wrapper sessions (claude-native / codex-native):
  // there the composer's `/skill` must reach the vendor TUI as plaintext
  // (the server has no slash_command path for native sessions). Undefined
  // → the composer falls through to the plaintext send for these. Keyed
  // on the wrapper label, NOT `isTerminalFirst` — a terminal-first SDK
  // session (embedded Omnigent REPL terminal) runs an in-process harness
  // with the full server-side slash_command path.
  const isTerminalFirst = terminalFirst?.isTerminalFirst === true;
  // The workspace context can lag a warm switch; commands follow the displayed session.
  const isNativeWrapper = isNativeWrapperLabel(wrapperLabel);
  const handleSendSlashCommand = useMemo(
    () =>
      onSendSlashCommand && !isNativeWrapper
        ? (name: string, args: string) => {
            setSendScrollNonce((n) => n + 1);
            onSendSlashCommand(name, args);
          }
        : undefined,
    [onSendSlashCommand, isNativeWrapper],
  );

  // Synchronous bottom re-pin for the composer's growth, called in the same
  // task as the height change (before any paint — the only ordering Gecko
  // doesn't paint past; every async pin leaves one intermediate frame).
  // Guarded by the live lock state, not the public isAtBottom alias, so a
  // reader who scrolled up mid-stream is never yanked down. The spacer
  // re-measures first: its reserved height tracks the viewport, so it must
  // shrink in this same task — otherwise the pin reads a stale scrollHeight
  // and the browser paints the spacer's later RO settle as a visible shift.
  const spacerMeasureRef = useRef<(() => void) | null>(null);
  // Whether the transcript was physically at the bottom as of its last scroll
  // event. Evaluated lazily-per-event (not at pin time) so the write never
  // reads the just-shrunk viewport, where any distance readouts are already
  // off the bottom by the growth amount — an escaped reader must be detected
  // from their escape scroll, not from the shrink it preceded.
  const pinnedToBottomRef = useRef(false);
  useEffect(() => {
    const scrollEl = scroller?.el;
    if (!scrollEl) return;
    // The growth pin's own scroll event can land before the overlay re-measures
    // and read a viewport shortened by the pending growth; only upward movement escapes.
    let pin: TranscriptBottomPin = { pinned: false, anchorScrollTop: scrollEl.scrollTop };
    const update = () => {
      pin = nextTranscriptBottomPin(pin, scrollEl);
      pinnedToBottomRef.current = pin.pinned;
    };
    update();
    scrollEl.addEventListener("scroll", update, { passive: true });
    return () => scrollEl.removeEventListener("scroll", update);
  }, [scroller]);

  const pinScrollOnComposerGrowth = useCallback(() => {
    spacerMeasureRef.current?.();
    // Read through a local so the linter doesn't flag the DOM write as
    // a mutation of the outer `scroller` state ref.
    const scrollEl = scroller?.el;
    if (!scrollEl) return;
    // An escaped reader keeps their position. Check the physical position, not
    // the lock: rows measuring shorter than estimated clamp scrollTop down, which
    // StickToBottom can misread as an escape while still at the bottom.
    if (!pinnedToBottomRef.current || isQuestionCardScrollHeld(scrollEl)) return;
    // Park at the same position stick-to-bottom settles on (one pixel short
    // of the maximum); writing the exact bottom would leave the settle one
    // pixel lower than the library's park and trail a 1px snap-back.
    scrollEl.scrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight - 1);
  }, [scroller]);

  // Pre-warm terminal attaches across Chat/Terminal flips and session switches.
  // Hidden overlays retain layout so FitAddon geometry stays stable; the chat
  // surface unmounts while Terminal is shown.
  const mountTerminal = shouldMountTerminalSurface(conversationId, terminalFirst);
  // As MainTerminalSurface reads it: floating panes leave a hidden split's tab drop preview here.
  const floatingPanesShown = useFloatingPanesShown();
  // Non-owners attach read-only: a shared PTY can't attribute input
  // per-user, so only the owner may type. They drive the agent via the
  // composer instead. Server enforces this too.
  const terminalReadOnly = !isOwnerLevel(permissionLevel);
  const [warmTerminals, setWarmTerminals] = useState<WarmTerminalEntry[]>([]);
  useEffect(() => {
    if (!mountTerminal || !conversationId) return;
    setWarmTerminals((prev) => updateWarmTerminalSurfaces(prev, conversationId, terminalReadOnly));
  }, [mountTerminal, conversationId, terminalReadOnly]);
  // Derive from warmTerminals only — the effect above adds the active session
  // after the first paint, so xterm (a lazy chunk) never loads on the initial
  // render. Previously the active session was included here same-commit to
  // avoid the one-frame delay; that optimization is removed so the terminal
  // chunk defers until after first paint. Returning to an already-warm
  // background session is still same-commit (it's already in warmTerminals).
  const renderedTerminals = warmTerminals;
  const handleTerminalResume = useCallback(async () => {
    if (!conversationId) throw new Error("Session is not available");
    if (liveness.kind === "host_offline" || liveness.kind === "local_stranded") {
      onShowReconnectHelp();
      return;
    }
    // An asleep sandbox joins any wake already on its way, so Resume never races it.
    if (liveness.kind === "host_asleep") {
      await wakeSandboxSession(conversationId);
      return;
    }
    const result = await retrySession(conversationId);
    if (!result.recovered) {
      throw new Error("The session is already connected; no recovery was performed");
    }
  }, [conversationId, liveness.kind, onShowReconnectHelp]);
  const terminalSurfaces = renderedTerminals.map((entry) => {
    const isActive = mountTerminal && entry.conversationId === conversationId;
    const isShown = isActive && (showTerminal || chatInPanes);
    return (
      <div
        key={entry.conversationId}
        // xterm's .visible scrollbar overrides inherited visibility. Opacity
        // hides the entire subtree without disturbing its layout or connection.
        className={cn("absolute inset-0 flex flex-col", !isShown && "invisible opacity-0")}
        aria-hidden={!isShown}
      >
        <MainTerminalSurface
          conversationId={entry.conversationId}
          initialTerminalKey={isActive ? terminalFirst?.terminalViewKey : null}
          visible={isShown}
          runnerOnline={isActive ? runnerOnline : undefined}
          lastTaskError={isActive ? lastTaskError : undefined}
          onResume={isActive ? handleTerminalResume : undefined}
          sandboxOffline={isActive && liveness.kind === "host_asleep"}
          onSurfaceElement={isActive ? setTerminalSurfaceEl : undefined}
          readOnly={entry.readOnly}
          splittable
          chatShown={isActive && !showTerminal}
        />
        {isShown && (
          <>
            <div className="flex shrink-0 items-center px-3 empty:hidden">
              {showCodexApprovalMode && (
                <CodexPermissionReadbackChip
                  session={terminalSession ?? null}
                  permissionLevel={permissionLevel}
                  offline={
                    runnerOnline === false ||
                    liveness.kind === "host_offline" ||
                    liveness.kind === "local_stranded"
                  }
                />
              )}
              <ModelResolutionChip session={terminalSession} />
            </div>
            {!chatInPanes && (
              <ConnectionIndicator liveness={liveness} onShowReconnectHelp={onShowReconnectHelp} />
            )}
          </>
        )}
      </div>
    );
  });

  const composerReadOnly = isComposerReadOnly(permissionLevel, readOnlyReason, sendDisabledReason);
  // A space filling the screen over this session can show this composer next to its Reply; the
  // composer then renders there, so the draft, sending and its controls stay this one's.
  const dockTarget = useSpaceComposerDockTarget(conversationId ?? null);
  useEffect(() => {
    if (dockTarget !== null && showTerminal) terminalFirst?.setView("chat");
  }, [dockTarget, showTerminal, terminalFirst]);
  // Sending from the popover, or sending a skill from it, closes it.
  const sendFromDock = useMemo(() => thenCloseSpaceComposerDock(handleSend), [handleSend]);
  const sendSlashCommandFromDock = useMemo(
    () => handleSendSlashCommand && thenCloseSpaceComposerDock(handleSendSlashCommand),
    [handleSendSlashCommand],
  );
  // A space's Reply and Ask in side chat land here like the transcript's own; the
  // terminal view switches to chat first.
  useSpaceComposerQuotes(conversationId ?? null, (quote) =>
    takeSpaceComposerQuote(quote, {
      permissionPending: !!permissionPending,
      composerReadOnly,
      showTerminal,
      showChat: () => terminalFirst?.setView("chat"),
      composer: composerRef.current,
      sideChat: supportsSideChat(selectionSessionHarness, canStartSideChat),
    }),
  );

  // Single return so both surfaces keep stable fragment positions across
  // view flips — an early return would change the tree shape and remount
  // the terminal overlays, disposing the live attaches they exist to
  // preserve. The chat surface still unmounts entirely while the
  // terminal is shown (a heavy transcript shouldn't render behind it).
  return (
    <>
      {terminalSurfaces}
      {/* A tab dragged over a chat shown alone: its panes wait hidden, so it previews here. */}
      {floatingPanesShown && !showTerminal && !chatInPanes && conversationId && mountTerminal && (
        <LoneChatPaneDropPreview conversationId={conversationId} />
      )}
      {!showTerminal && (
        <ChatPaneBody sessionId={conversationId ?? ""} host={chatPaneHost} marked={chatMarked}>
          {/* The scrolling transcript column owns every streaming-hot store
          subscription and the bubble pipeline, so an SSE frame re-renders it
          alone — this surface's composer and chrome below bail out. */}
          <CodeBlockSendContext.Provider value={composerReadOnly ? null : sendCodeBlock}>
            <EditSentMessageContext.Provider value={composerReadOnly ? null : editSentMessage}>
              <Transcript
                setConversationEl={setConversationEl}
                containerEl={containerEl}
                scroller={scroller}
                setScroller={setScroller}
                sendScrollNonce={sendScrollNonce}
                hasMoreHistory={hasMoreHistory}
                loadingMoreHistory={loadingMoreHistory}
                isMobileViewport={isMobileViewport}
                showsWorking={showsWorking}
                agentsError={agentsError}
                sandboxLaunching={sandboxLaunching}
                conversationId={conversationId}
                scrollToBottomOnSessionOpen={scrollToBottomOnSessionOpen}
                openedConversationIdRef={autoScrolledConversationIdRef}
                spacerMeasureRef={spacerMeasureRef}
              />
            </EditSentMessageContext.Provider>
          </CodeBlockSendContext.Provider>
          {/* Floating reply button — scoped to the conversation container. */}
          {!composerReadOnly && (
            <SelectionPopup
              key={`selection:${sessionUiKey}`}
              containerRef={conversationRef}
              onReply={(text) => {
                if (
                  !conversationId ||
                  insertIntoQuestionCard(conversationId, quoteForQuestionCard(text)) === "absent"
                ) {
                  composerRef.current?.appendReplyQuote(text);
                }
              }}
              onAskInSideChat={
                supportsSideChat(selectionSessionHarness, canStartSideChat)
                  ? (text) => composerRef.current?.startSideChat(text)
                  : undefined
              }
            />
          )}

          {conversationId &&
            !isTempConvId(conversationId) &&
            serverInfo !== "loading" &&
            serverInfo.features.blind_credentials === true &&
            !permissionPending &&
            isOwnerLevel(permissionLevel) && (
              <PendingBlindSecretCard
                key={conversationId}
                sessionId={conversationId}
                working={isWorking}
              />
            )}

          <Composer
            key={sessionUiKey}
            ref={composerRef}
            disabled={disabled}
            status={status}
            isWorking={isWorking}
            onSend={dockTarget ? sendFromDock : handleSend}
            onNewSession={onNewSession}
            onSendSlashCommand={dockTarget ? sendSlashCommandFromDock : handleSendSlashCommand}
            onStop={onStop}
            agents={agents}
            selectedAgentId={selectedAgentId}
            permissionLevel={permissionLevel}
            permissionPending={permissionPending}
            sessionProjectId={sessionProjectId}
            readOnlyReason={readOnlyReason}
            sendDisabledReason={sendDisabledReason}
            effortLevels={effortLevels}
            showEffort={showEffort}
            showModels={showModels}
            modelPickerKind={modelPickerKind}
            codexModelOptions={codexModelOptions}
            codexRateLimits={codexRateLimits}
            inferenceConfigured={inferenceConfigured}
            inferenceError={inferenceError}
            modelsFromLaunchPreview={modelsFromLaunchPreview}
            modelLabelOptions={modelLabelOptions}
            showCodexPlanMode={showCodexPlanMode}
            showClaudePermissionMode={showClaudePermissionMode}
            showCodexApprovalMode={showCodexApprovalMode}
            showGoalControl={showGoalControl}
            runnerOnline={runnerOnline}
            runnerStarting={
              sandboxStatus?.stage !== "failed" &&
              (sandboxLaunching || liveness.kind === "starting")
            }
            showClaudeGoalControl={showClaudeGoalControl}
            showPollyCodexGoalControl={showPollyCodexGoalControl}
            isTerminalFirst={isTerminalFirst}
            isNativeWrapper={isNativeWrapper}
            unreachable={
              !sandboxLaunching &&
              (liveness.kind === "host_offline" || liveness.kind === "local_stranded")
            }
            sendReconnectsArca={sendReconnectsArca}
            sandboxStarting={sandboxStarting}
            onShowReconnectHelp={onShowReconnectHelp}
            costRoutingEligible={costRoutingEligible}
            subagentRoutingEligible={subagentRoutingEligible}
            subAgentLabel={subAgentLabel}
            wrapperLabel={wrapperLabel}
            onViewportShrinkPinScroll={pinScrollOnComposerGrowth}
            runnerLogLabels={sessionLabels}
            runnerLogFallbackLabels={fallbackSessionLabels}
            portalTarget={dockTarget}
            controlsElsewhere={dockTarget !== null}
            onEscape={dockTarget ? closeSpaceComposerDock : undefined}
          />

          {/* Reconnect-or-fork banner when unreachable, nothing otherwise.
          Sits below the composer so its position is consistent with the
          terminal view. */}
          <ConnectionIndicator liveness={liveness} onShowReconnectHelp={onShowReconnectHelp} />
        </ChatPaneBody>
      )}
    </>
  );
});

function HydratingPlaceholder() {
  return (
    <div className="flex flex-1 items-center justify-center gap-2 text-muted-foreground text-ui">
      <Loader2Icon className="size-4 animate-spin" />
      Loading conversation…
    </div>
  );
}

/**
 * Error state for `/c/:id` when the items endpoint fails. Shown
 * verbatim instead of falling through to the chat surface so the user
 * sees the problem (instead of a blank chat that silently posts to a
 * non-existent conversation on next send). Most common cause: invalid
 * conversation id in the URL — surfaces quickly because the store retries
 * only failures a retry can fix.
 */
export function ConversationLoadError({
  conversationId,
  error,
}: {
  conversationId: string;
  error: Error;
}) {
  const navigate = useNavigate();
  const missing = error instanceof ApiError && error.status === 404;
  return (
    <div className="flex flex-1 items-center justify-center px-6">
      <div className="flex max-w-md flex-col items-center gap-3 text-center">
        <h1 className="font-medium text-foreground text-lg">
          {missing ? "Conversation not found" : "Couldn't load this conversation"}
        </h1>
        <p className="text-muted-foreground text-ui">
          Couldn't load{" "}
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-sm">{conversationId}</code>
          : {error.message}
        </p>
        <div className="flex gap-2">
          {isRetryableRequestError(error) && (
            <Button type="button" onClick={() => void retryConversationLoad(conversationId)}>
              Try again
            </Button>
          )}
          {/* Route to the home composer ("/"), which owns session creation. */}
          <Button type="button" variant="outline" onClick={() => navigate("/")}>
            Start a new chat
          </Button>
        </div>
      </div>
    </div>
  );
}

/**
 * Adds a quote a space queued for this session's composer, as Reply and Ask in side chat do
 * for a transcript selection. False keeps it queued, to be tried on a later render.
 */
export function takeSpaceComposerQuote(
  quote: SpaceComposerQuote,
  page: {
    /** The session's permissions are still loading; a loaded session without any isn't. */
    permissionPending: boolean;
    composerReadOnly: boolean;
    showTerminal: boolean;
    showChat: () => void;
    composer: Pick<ComposerHandle, "appendReplyQuote" | "canTakeQuote" | "startSideChat"> | null;
    sideChat: boolean;
  },
): boolean {
  if (page.permissionPending) return false;
  // A read-only session can't use the quote, so it isn't kept.
  if (page.composerReadOnly) return true;
  if (page.showTerminal) {
    page.showChat();
    return false;
  }
  // The composer restores this session's saved draft first, which would replace the quote.
  if (!page.composer?.canTakeQuote()) return false;
  // A composer that can't take it yet (offline, read-only) keeps the quote queued.
  if (quote.kind === "side_chat" && page.sideChat) return page.composer.startSideChat(quote.text);
  return page.composer.appendReplyQuote(quote.text);
}

interface ComposerHandle {
  /** Whether the quote went in; a blocked composer refuses it. */
  appendReplyQuote: (text: string) => boolean;
  /** Whether a quote added now stays: this session's saved draft has been restored. */
  canTakeQuote: () => boolean;
  /** Load a sent message into the composer, confirming before replacing a draft. */
  editSentMessage: (message: SentMessage) => void;
  /** Quote in a side chat; whether the quote was taken (not while offline or read-only). */
  startSideChat: (selectedText: string) => boolean;
  sendText: (text: string) => boolean;
  /** Take keyboard focus for typing (not on phones, or while a /btw answer holds it). */
  focus: () => void;
}

interface ComposerProps {
  sessionProjectId?: string | null;
  /**
   * Where the composer shows instead of in place: a full screen space's popover. It stays the
   * same mounted composer, so its draft and state go with it.
   */
  portalTarget?: HTMLElement | null;
  /**
   * The composer renders over a full screen space, whose Open session menu offers the host,
   * permission and harness controls; they show only there.
   */
  controlsElsewhere?: boolean;
  /** Escape closes the composer's popover (it doesn't stop the turn there). */
  onEscape?: () => void;
  onNewSession: () => void;
  status: "idle" | "streaming";
  /** Local stream OR cross-client `session.status: running`. */
  isWorking: boolean;
  disabled: boolean;
  onSend: (
    text: string,
    files?: File[],
    replyDraft?: StoredReplyDraft,
    composerParts?: ComposerDraftPart[],
    options?: ComposerSendOptions,
  ) => void;
  /**
   * Send a recognised skill as a `slash_command` event (the REPL's wire
   * shape) instead of plaintext. When present and the typed command names
   * a known session skill, `submit()` routes through this; otherwise the
   * command falls through to `onSend` as plaintext. Undefined for
   * native-terminal sessions, which always send `/skill` as plaintext so
   * the vendor TUI loads the skill itself.
   */
  onSendSlashCommand?: (name: string, args: string) => void;
  onStop: () => void;
  agents: Agent[] | undefined;
  selectedAgentId: string | null;
  permissionLevel: number | null;
  /** The level is still loading, so `permissionLevel`'s null doesn't mean owner yet. */
  permissionPending?: boolean;
  /**
   * When non-null, the composer is forced read-only and the string is
   * shown as the textarea placeholder. Distinct from
   * ``permissionLevel === 1`` (which means "user has read-only
   * grant") — this captures the "this session structurally can't be
   * interacted with" case: e.g. a claude-native sub-agent whose
   * transcript is mirrored from disk and has no input surface. ``null``
   * leaves the existing ``permissionLevel`` gate alone.
   */
  readOnlyReason: string | null;
  /** Keeps drafting enabled while temporarily blocking submission. */
  sendDisabledReason?: string | null;
  /** Reasoning-effort options to render in `/effort` and the picker dropdown. */
  effortLevels: readonly string[];
  /** Show `/effort` and the Effort picker section. */
  showEffort: boolean;
  /** Whether the picker dropdown should include a Models section. */
  showModels: boolean;
  /** Native model picker family, when present. */
  modelPickerKind: NativeModelPickerKind | null;
  /** Runner-owned model picker rows for native sessions. */
  codexModelOptions: readonly NativeModelOption[];
  /** Latest structured Codex account limits supplied by the page owner. */
  codexRateLimits?: CodexRateLimitsSnapshot | null;
  inferenceConfigured?: boolean;
  inferenceError?: string | null;
  /** The rows are a launching sandbox's preview, so a pick has no runner to confirm it. */
  modelsFromLaunchPreview?: boolean;
  /** Session catalog for display labels; host-probe rows remain menu-only. */
  modelLabelOptions?: readonly NativeModelOption[];
  /** Show the Codex Plan-mode toggle. */
  showCodexPlanMode: boolean;
  showClaudePermissionMode?: boolean;
  showCodexApprovalMode?: boolean;
  /** Show the session Goal control. */
  showGoalControl?: boolean;
  /** Whether the active session's runner tunnel is connected. */
  runnerOnline?: boolean;
  /** The session is launching or waking its runner or managed sandbox. */
  runnerStarting?: boolean;
  /** Show the Claude command-backed Goal control (Claude Code native, or Polly on Claude SDK). */
  showClaudeGoalControl?: boolean;
  /** Show Polly's Codex command-backed Goal control. */
  showPollyCodexGoalControl?: boolean;
  /**
   * Terminal-first session. Presentation only: tightens the composer's
   * bottom padding to `pb-1.5` (the status line beneath already cushions
   * the edge); non-terminal-first chats use the roomier `pb-3`.
   */
  isTerminalFirst?: boolean;
  /**
   * Native-CLI wrapper session (claude-native / codex-native). Drops the
   * `/model` slash command unless the session also has a model picker
   * (`showModels`); terminal-first SDK sessions (embedded Omnigent REPL
   * terminal) keep it.
   */
  isNativeWrapper?: boolean;
  /**
   * The session is unreachable (`host_offline` / `local_stranded`): a message
   * can't wake it. The composer is blocked (disabled) and the reconnect
   * banner below is the only affordance.
   */
  unreachable?: boolean;
  /**
   * Sending reconnects the session's offline Arca host: the textarea stays
   * enabled while `unreachable`, and the placeholder says so.
   */
  sendReconnectsArca?: boolean;
  /** Reconnect host is waking this session's sandbox; the host badge's dot spins. */
  sandboxStarting?: boolean;
  /**
   * Open the reconnect help dialog. Always wired to the status line's host
   * badge, which turns itself into a clickable reconnect affordance whenever
   * its bound host is offline and reconnectable.
   */
  onShowReconnectHelp?: () => void;
  /** Session passes `isCostRoutingSession` (polly orchestrator, not a child); see that predicate. */
  costRoutingEligible?: boolean;
  /**
   * Session passes `isSubagentRoutingSession` — a top-level session that gets
   * the gear modal's "Subagent routing" row. Wider than `costRoutingEligible`:
   * native-terminal Claude/Codex sessions qualify here too.
   */
  subagentRoutingEligible?: boolean;
  /**
   * Sub-agent instance label when the active session is a child, e.g.
   * ``"check-account-eligibility"``; ``null``/omitted for top-level
   * sessions. When set, the composer peeks a "Chatting with sub-agent …"
   * tray above the card. See ``subAgentComposerLabel``.
   */
  subAgentLabel?: string | null;
  /**
   * The session's ``omnigent.wrapper`` label, or ``null`` when it carries
   * none. Only the identity label reads it — to name the vendor running a
   * native sub-agent child (see ``composerHarnessLabel``). Behavior gates
   * keep using ``modelPickerKind`` / ``isNativeWrapper``.
   */
  wrapperLabel?: string | null;
  /**
   * Synchronous pin: called in the same task as the composer's height
   * change so the transcript stays bottom-locked before the browser
   * paints the now-smaller viewport with the scroll offset stale — Gecko
   * visibly paints that intermediate frame, bouncing the last visible
   * message. A same-task write is the only ordering no engine paints past.
   * The callback itself decides whether the reader is bottom-locked.
   */
  onViewportShrinkPinScroll?: () => void;
  /** Live list labels; a runaway-log flag shows its warning atop the composer stack. */
  runnerLogLabels?: Record<string, string>;
  /** Session snapshot labels, used when the list row is unavailable. */
  runnerLogFallbackLabels?: Record<string, string>;
}

/**
 * Build the full slash-command map for the composer: built-ins
 * first (so they top the menu), then one entry per session skill
 * keyed by the session's skill prefix and name. Insertion order matters — the
 * menu iterates ``Object.entries`` and the user sees built-ins
 * before skills.
 *
 * :param skills: Session skill metadata returned by host discovery.
 * :param showEffort: Whether this session supports Web UI effort controls.
 * :param showModel: Whether to include ``/model`` (in-process sessions
 *     and claude-native, which both honor ``conv.model_override``; see
 *     the call site).
 * :param showPermissions: Whether to include ``/permissions``, which opens
 *     the codex-native approval-mode control in place of Codex's own popup.
 * :returns: Merged ``Record<command, description>``.
 */
export function buildSlashCommandMap(
  skills: readonly SkillSummary[],
  showEffort: boolean,
  showModel: boolean,
  showCompact = true,
  showBtw = false,
  showSide = false,
  skillPrefix: "/" | "$" = "/",
  supportsModelReset = false,
  showMcp = false,
  showClear = false,
  showPermissions = false,
  showRewind = false,
  showGoal = false,
  showLoop = false,
): Record<string, string> {
  const m: Record<string, string> = {};
  for (const [name, description] of Object.entries(BUILTIN_SLASH_COMMANDS)) {
    if (name === "/effort" && !showEffort) continue;
    if (name === "/model" && !showModel) continue;
    if (name === "/compact" && !showCompact) continue;
    if (name === "/mcp" && !showMcp) continue;
    if (name === "/clear" && !showClear) continue;
    if (name === "/permissions" && !showPermissions) continue;
    if (name === "/rewind" && !showRewind) continue;
    if (name === "/goal" && !showGoal) continue;
    if (name === "/loop" && !showLoop) continue;
    // /btw is a Claude Code CLI built-in — only offer it on claude-native.
    if (name === "/btw" && !showBtw) continue;
    if (name === "/side" && !showSide) continue;
    m[name] = name === "/model" && supportsModelReset ? `${description} | default` : description;
  }
  for (const skill of skills) {
    m[`${skillPrefix}${skill.name}`] = skillMenuDescription(skill);
  }
  return m;
}

/** Build the same skill descriptions for leading and inline completion. */
function buildSkillCommandMap(
  skills: readonly SkillSummary[],
  prefix: "/" | "$",
): Record<string, string> {
  return Object.fromEntries(
    skills.map((skill) => [`${prefix}${skill.name}`, skillMenuDescription(skill)]),
  );
}

const EMPTY_AGENT_COMMANDS: readonly AgentCommandSummary[] = [];
const NO_SUBMITTED_REVIEW_COMMENTS: Comment[] = [];

/**
 * Merge Omnigent's offered built-in commands with live ACP agent commands and
 * host-discovered skills for the composer ``/`` menu.
 *
 * Omnigent's own built-ins always win (Omnigent intercepts them locally).
 * Live ACP agent commands take precedence over host-discovered skills on the
 * ``/`` menu so advertised agent commands pass through verbatim as
 * ``/name args`` prompt text. Non-colliding skills stay in the skill set
 * (invoked via ``slash_command``).
 */
export function mergeSlashCommandCatalog(
  offeredBuiltinCommands: Readonly<Record<string, string>>,
  commandSkills: readonly SkillSummary[],
  agentCommands: readonly AgentCommandSummary[],
  skillPrefix: "/" | "$",
): {
  commands: Record<string, string>;
  agentCommandNames: Set<string>;
  skillCommandNames: string[];
} {
  const agentCommandMap: Record<string, string> = {};
  const agentCommandNames = new Set<string>();
  for (const entry of agentCommands) {
    const name = entry.name.trim().replace(/^\/+/, "");
    if (!name) continue;
    const key = `/${name}`;
    if (
      Object.hasOwn(offeredBuiltinCommands, key.toLowerCase()) ||
      Object.hasOwn(agentCommandMap, key)
    ) {
      continue;
    }
    agentCommandMap[key] = entry.description;
    agentCommandNames.add(key);
  }
  const filteredSkills = commandSkills.filter(
    (skill) => !agentCommandNames.has(`${skillPrefix}${skill.name}`),
  );
  const skillMap = buildSkillCommandMap(filteredSkills, skillPrefix);
  return {
    commands: {
      ...offeredBuiltinCommands,
      ...agentCommandMap,
      ...skillMap,
    },
    agentCommandNames,
    skillCommandNames: Object.keys(skillMap),
  };
}

/**
 * True when *text* starts with a live advertised ACP agent command (e.g.
 * ``/audit`` or ``/audit design notes``), so submit-time skill matching yields
 * to the agent command even when a multi-word host skill shares the prefix.
 */
export function matchesAdvertisedAgentCommand(
  text: string,
  agentCommandNames: ReadonlySet<string>,
): boolean {
  if (agentCommandNames.size === 0) return false;
  const trimmed = text.trimStart();
  if (!trimmed.startsWith("/")) return false;
  const token = trimmed.split(/\s+/, 1)[0].toLowerCase();
  for (const name of agentCommandNames) {
    if (name.toLowerCase() === token) return true;
  }
  return false;
}

/**
 * Whether the composer offers ``/clear`` for a session on *harness*.
 *
 * SDK clear requires its capability flag; native clear uses
 * ``session_event_types``. Elsewhere a typed /clear stays plaintext.
 */
export function composerOffersClear(harness: string | null, info: ServerInfo | "loading"): boolean {
  if (info === "loading") return false;
  if (harness === "claude-sdk") return info.session_claude_sdk_clear === true;
  return (
    (harness === "claude-native" ||
      harness === "codex-native" ||
      harness === "antigravity-native" ||
      harness === "pi-native" ||
      harness === "ag-acp") &&
    !!info.session_event_types?.includes("clear")
  );
}

/** Leave /rewind as text or a project skill on older servers. */
export function composerOffersRewind(
  harness: string | null,
  info: ServerInfo | "loading",
): boolean {
  if (info === "loading") return false;
  return (harness === "claude-native" || harness === "claude-sdk") && info.session_rewind === true;
}

/** Harnesses whose sessions the composer offers ``/loop`` on. */
const LOOP_HARNESSES: ReadonlySet<string> = new Set([
  "claude-native",
  "claude-sdk",
  "codex-native",
  "codex",
]);

/** Whether the session supports loop management; creation has its own capability gate. */
export function composerOffersLoop(
  harness: string | null,
  info: ServerInfo | "loading",
  session:
    { parentSessionId?: string | null; labels?: Record<string, string> | null } | null | undefined,
): boolean {
  if (info === "loading") return false;
  if (info.session_loops !== true) return false;
  if (harness === null || !LOOP_HARNESSES.has(harness)) return false;
  return sessionTakesSavedTimers(session);
}

/**
 * Set of slash commands that should fill the textarea with
 * ``"/cmd "`` on menu selection rather than executing immediately.
 * Includes the arg-taking built-ins (each gated on its own capability
 * flag) plus every session skill — skills never auto-execute on
 * selection; the user sends them, and :func:`Composer.submit` routes a
 * known skill to a ``slash_command`` event (in-process) or plaintext
 * (native sessions).
 *
 * :param skills: Session skill metadata returned by host discovery.
 * :param showEffort: Whether ``/effort`` should be selectable.
 * :param showModel: Whether ``/model`` should be selectable (same gate
 *     as :func:`buildSlashCommandMap`'s ``showModel``).
 * :returns: A ``Set`` of prefixed command and skill names.
 */
export function buildSlashCommandWithArgsSet(
  skills: readonly { name: string; description: string }[],
  showEffort: boolean,
  showModel: boolean,
  showBtw = false,
  showSide = false,
  skillPrefix: "/" | "$" = "/",
  agentCommandNames?: ReadonlySet<string>,
  showLoop = false,
): Set<string> {
  const s = new Set<string>();
  if (showEffort) s.add("/effort");
  if (showModel) s.add("/model");
  // Selecting /loop fills "/loop " so the user types the interval and prompt after it.
  if (showLoop) s.add("/loop");
  // Selecting /btw fills "/btw " so the user types the side question after it.
  if (showBtw) s.add("/btw");
  // Selecting /side fills "/side " so the user types the side question after it.
  if (showSide) s.add("/side");
  if (agentCommandNames) {
    for (const name of agentCommandNames) s.add(name);
  }
  for (const skill of skills) s.add(`${skillPrefix}${skill.name}`);
  return s;
}

/** Select and format the active Codex bucket without inventing missing windows. */
export function formatCodexRateLimits(
  snapshot: CodexRateLimitsSnapshot | null | undefined,
  model: string | null | undefined,
  nowSeconds = Math.floor(Date.now() / 1000),
): FormattedProviderUsageLimits | null {
  return formatProviderUsageLimits(providerUsageLimitsFromCodex(snapshot, model), nowSeconds);
}

function ProviderUsageLimitsStatus({ value }: { value: FormattedProviderUsageLimits }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          data-testid="composer-provider-usage-limits"
          className="shrink-0 whitespace-nowrap text-xs tabular-nums text-muted-foreground"
          aria-label={value.ariaLabel}
        >
          {value.text}
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-56 text-center text-sm">
        <p>{value.scope} usage.</p>
      </TooltipContent>
    </Tooltip>
  );
}

// Status-tray model/effort labels are shared with the landing composer — the
// single source of truth lives in @/lib/composerModelLabel (imported above).
// Re-exported here so ChatPage's existing named exports keep resolving for
// consumers (e.g. ChatPage.statusLine.test).
export { formatStatusModelLabel, formatModelEffortStatusLabel };
// Re-exported for existing importers.
export {
  composerHarnessLabel,
  isCostRoutingEligible,
} from "@/components/composer/sessionPickerInputs";

/**
 * Status tray under the composer: plan-mode marker and (fork) the provider
 * usage limits. Pulled up behind the card so a shelf
 * peeks below; skips render when empty. Session cost lives in the header
 * agent-info popover, and the host badge in the composer toolbar.
 */
function readShowProviderUsageLimitsPreference(): boolean {
  try {
    const raw = localStorage.getItem(USAGE_CONTEXT_STORAGE_KEY);
    if (!raw) return true;
    const parsed = JSON.parse(raw) as { showProviderUsageLimits?: unknown };
    return typeof parsed.showProviderUsageLimits === "boolean"
      ? parsed.showProviderUsageLimits
      : true;
  } catch {
    return true;
  }
}

function useShowProviderUsageLimitsPreference(): boolean {
  const [show, setShow] = useState(readShowProviderUsageLimitsPreference);
  useEffect(() => {
    const refresh = () => setShow(readShowProviderUsageLimitsPreference());
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === USAGE_CONTEXT_STORAGE_KEY) refresh();
    };
    window.addEventListener(USAGE_CONTEXT_CHANGED_EVENT, refresh);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(USAGE_CONTEXT_CHANGED_EVENT, refresh);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return show;
}

function useLiveUsageLimits(
  snapshot: ProviderUsageLimitsSnapshot | null,
  expiresAt?: number | null,
) {
  const [deadlineTick, refreshDeadline] = useState(0);
  const nowSeconds = Date.now() / 1000;
  const expired = expiresAt != null && expiresAt <= nowSeconds;
  const rawLimits = expired ? null : snapshot;
  const liveWindows =
    rawLimits?.windows.filter(
      (win) =>
        (win.resetsAt === undefined || win.resetsAt > nowSeconds) &&
        (win.freshUntil === undefined || win.freshUntil > nowSeconds),
    ) ?? [];
  const nextDeadlineSeconds = [
    ...(expiresAt && expiresAt > nowSeconds ? [expiresAt] : []),
    ...liveWindows.flatMap((win) => [
      ...(win.resetsAt && win.resetsAt > nowSeconds ? [win.resetsAt] : []),
      ...(win.freshUntil && win.freshUntil > nowSeconds ? [win.freshUntil] : []),
    ]),
  ].reduce<number | null>((min, value) => (min === null || value < min ? value : min), null);
  useEffect(() => {
    if (nextDeadlineSeconds === null) return;
    const delay = Math.ceil(nextDeadlineSeconds * 1000 - Date.now());
    const timer = window.setTimeout(
      () => refreshDeadline((tick) => tick + 1),
      Math.min(Math.max(delay, 0) + 1, 2_147_483_647),
    );
    return () => window.clearTimeout(timer);
  }, [nextDeadlineSeconds, deadlineTick]);
  const liveSnapshot =
    rawLimits && liveWindows.length > 0 ? { ...rawLimits, windows: liveWindows } : null;
  return { formatted: formatProviderUsageLimits(liveSnapshot, nowSeconds), expired };
}

function ObservationComposerStatusLine({
  codexRateLimits,
  effectiveModel,
  keyboardOpen = false,
}: {
  codexRateLimits: CodexRateLimitsSnapshot;
  effectiveModel: string | null;
  keyboardOpen?: boolean;
}) {
  const conversationId = useChatStore((s) => s.conversationId);
  const codexPlanMode = useChatStore((s) => s.codexPlanMode);
  const showProviderUsageLimits = useShowProviderUsageLimitsPreference();
  const { formatted: formattedRateLimits, expired } = useLiveUsageLimits(
    providerUsageLimitsFromCodex(codexRateLimits, effectiveModel),
    codexRateLimits.route_expires_at,
  );
  const sessionProvider = expired ? null : (codexRateLimits.session_provider ?? null);
  const showPlanMode = !!conversationId && codexPlanMode;
  const showRateLimits =
    !!conversationId &&
    showProviderUsageLimits &&
    (formattedRateLimits != null || !!sessionProvider);
  if (!showPlanMode && !showRateLimits) return null;

  return (
    <div
      data-testid="composer-status-line"
      className={cn(
        "mx-auto -mt-4 flex w-full items-center justify-end gap-3 rounded-b-2xl px-4 pt-5.5",
        keyboardOpen ? "pb-0" : "pb-1.5",
        CHAT_COLUMN_WIDTH,
      )}
    >
      <div className="flex min-w-0 items-center gap-3">
        {showPlanMode && (
          <span
            data-testid="composer-plan-mode"
            className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-sm font-medium text-foreground"
          >
            <FileTextIcon className="ui-icon" />
            <span>Plan mode</span>
          </span>
        )}
        {showRateLimits && (sessionProvider || formattedRateLimits) && (
          <span className="flex min-w-0 items-center gap-1.5">
            {sessionProvider && (
              <span
                data-testid="composer-session-provider"
                className="min-w-0 truncate text-xs text-muted-foreground"
                title={sessionProvider}
              >
                {sessionProvider}
              </span>
            )}
            {formattedRateLimits && <ProviderUsageLimitsStatus value={formattedRateLimits} />}
          </span>
        )}
      </div>
    </div>
  );
}

function useComposerUsageSource() {
  const conversationId = useChatStore((s) => s.conversationId);
  // A client-only temp id has no server session — gate the server-scoped hooks
  // below on it so they never fetch `/v1/sessions/temp:*` during the create
  // window (mirrors ChatPage's top-level `sessionConvId`).
  const sessionId = isTempConvId(conversationId) ? null : conversationId;
  const llmModel = useChatStore((s) => s.llmModel);
  const sessionModelOverride = useChatStore((s) => s.sessionModelOverride);
  const sessionHarness = useChatStore((s) => s.sessionHarness);
  const boundAgentName = useChatStore((s) => s.boundAgentName);
  // The session snapshot feeds `usageSourceKey` below, scoping a usage reading
  // to the host/agent/harness that produced it.
  const { session } = useSession(sessionId);
  const isCodexSession = sessionHarness === "codex" || sessionHarness === "codex-native";
  const effectiveModel = sessionModelOverride ?? llmModel;
  const usageSource = {
    hostId: session?.hostId,
    agentName: boundAgentName,
    harness: sessionHarness,
    model: llmModel,
  };
  const usageSourceKey = usageContextSourceKey(usageSource);
  useRecordReportedContext(null, usageSourceKey);
  return {
    usageSourceKey,
    isCodexSession,
    effectiveModel,
    sessionHarness,
    boundAgentName,
    providerHost: session?.hostId ?? session?.effectiveHostId,
  };
}

function ComposerStatusLine({
  codexRateLimits,
  keyboardOpen = false,
}: {
  codexRateLimits?: CodexRateLimitsSnapshot | null;
  keyboardOpen?: boolean;
}) {
  const source = useComposerUsageSource();
  const { isCodexSession, effectiveModel } = source;
  if (isCodexSession && codexRateLimits?.session_provider !== undefined) {
    return (
      <ObservationComposerStatusLine
        codexRateLimits={codexRateLimits}
        effectiveModel={effectiveModel}
        keyboardOpen={keyboardOpen}
      />
    );
  }
  return (
    <LegacyComposerStatusLine
      source={source}
      codexRateLimits={codexRateLimits}
      keyboardOpen={keyboardOpen}
    />
  );
}

function LegacyComposerStatusLine({
  source,
  codexRateLimits,
  keyboardOpen = false,
}: {
  source: ReturnType<typeof useComposerUsageSource>;
  codexRateLimits?: CodexRateLimitsSnapshot | null;
  keyboardOpen?: boolean;
}) {
  const {
    usageSourceKey,
    isCodexSession,
    effectiveModel,
    sessionHarness,
    boundAgentName,
    providerHost,
  } = source;
  const conversationId = useChatStore((s) => s.conversationId);
  const sessionProviderUsageLimits = useChatStore((s) => s.providerUsageLimits);
  const codexPlanMode = useChatStore((s) => s.codexPlanMode);
  const usageContextPreferences = useUsageContextPreferences();
  const stableProviderUsageLimits = useStableProviderUsageLimits({
    preferences: usageContextPreferences,
    sourceKey: isCodexSession
      ? usageContextSourceKey({
          agentName: boundAgentName,
          harness: sessionHarness,
          hostId: providerHost,
          model: effectiveModel,
        })
      : usageSourceKey,
    fresh: isCodexSession
      ? providerUsageLimitsFromCodex(codexRateLimits, effectiveModel)
      : sessionProviderUsageLimits,
    agentName: boundAgentName,
    harness: sessionHarness,
    pool: isCodexSession ? codexRateLimits?.pool : undefined,
    model: effectiveModel,
  });
  const isAg = stableProviderUsageLimits?.provider === "Antigravity";
  const { formatted: agLimits } = useLiveUsageLimits(isAg ? stableProviderUsageLimits : null);
  const formattedRateLimits = isAg
    ? agLimits
    : formatProviderUsageLimits(stableProviderUsageLimits);
  // The context ring, PR link and goal indicator live in the workspace bar.
  const showPlanMode = !!conversationId && codexPlanMode;
  const showRateLimits =
    !!conversationId &&
    usageContextPreferences.showProviderUsageLimits &&
    formattedRateLimits != null;
  if (!showPlanMode && !showRateLimits) return null;

  return (
    <div
      data-testid="composer-status-line"
      className={cn(
        // -mt-4 tucks under the card; pt-5.5 keeps content below the overlap.
        "mx-auto -mt-4 flex w-full items-center justify-end gap-3 rounded-b-2xl px-4 pt-5.5",
        keyboardOpen ? "pb-0" : "pb-1.5",
        CHAT_COLUMN_WIDTH,
      )}
    >
      <div className="flex min-w-0 shrink-0 items-center gap-3">
        {showPlanMode && (
          <span
            data-testid="composer-plan-mode"
            className="inline-flex items-center gap-1 text-sm font-medium text-foreground"
          >
            <FileTextIcon className="ui-icon" />
            <span>Plan mode</span>
          </span>
        )}
        {showRateLimits && formattedRateLimits && (
          <ProviderUsageLimitsStatus value={formattedRateLimits} />
        )}
      </div>
    </div>
  );
}

/**
 * Sub-agent shelf tucked behind the workspace bar's rounded top.
 * Bottom padding keeps the label above the overlap; opaque surfaces prevent
 * the pink tint from bleeding through the bar.
 */
function SubagentComposerTray({ label }: { label: string }) {
  return (
    <div
      data-testid="composer-subagent-tray"
      className={cn(
        "composer-subagent-surface mx-auto -mb-4 flex w-full items-center gap-1.5 rounded-t-2xl px-4 pt-1.5 pb-5.5 text-sm text-brand-accent",
        CHAT_COLUMN_WIDTH,
      )}
    >
      <BotIcon className="size-3.5 shrink-0" aria-hidden="true" />
      {/* truncate so a long sub-agent name never wraps the tray to two rows */}
      <span className="min-w-0 truncate">
        Chatting with sub-agent <strong className="font-semibold">{label}</strong>
      </span>
    </div>
  );
}

// Re-exported for existing importers; the definition lives with the picker hook.
export { isComposerReadOnly };

// Requests outlive a Composer when the user switches to the terminal view.
const pendingLoopCommands = new Map<string, symbol>();
interface LoopCommandFeedback {
  hint: string;
  restoreDraft?: string;
}
const useLoopCommandFeedback = create<ReadonlyMap<string, LoopCommandFeedback>>(() => new Map());

function setLoopCommandFeedback(sessionId: string, feedback?: LoopCommandFeedback): void {
  useLoopCommandFeedback.setState((previous) => {
    const next = new Map(previous);
    if (feedback) next.set(sessionId, feedback);
    else next.delete(sessionId);
    return next;
  }, true);
}

/**
 * Pill above the composer tallying running background tasks (a dev server, a
 * background shell, a sub-agent), shown independently of the "Working…" shimmer.
 *
 * The tally expands into a card listing each running shell by name: on hover
 * for a mouse, on tap for touch (which focuses it, so a tap outside closes it
 * via blur), and on focus for the keyboard. It morphs in place — the same
 * element tweens width and height to the measured content size at a constant
 * corner radius (CSS can't animate to an `auto` size), growing upward out of an
 * absolute layer over a hidden spacer so the composer below never shifts. A
 * count-only edge (older runner, no per-shell detail) stays a plain tally.
 *
 * The whole pill floats as an overlay pinned just above the composer (its form
 * is `relative`, this is `bottom-full`) rather than taking a flow row — a
 * reserved row would butt against the transcript's bottom overflow edge and
 * clip the last line. Only the pill itself takes pointer events so the
 * transcript underneath stays interactive.
 */
export function BackgroundTaskPill() {
  const bgCount = useChatStore((s) => s.backgroundTaskCount);
  const bgTasks = useChatStore((s) => s.backgroundTasks);
  const [open, setOpen] = useState(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const [box, setBox] = useState<{ width: number; height: number } | null>(null);
  const canExpand = bgTasks.length > 0;

  useEffect(() => {
    if (bgCount <= 0 || !canExpand) setOpen(false);
  }, [bgCount, canExpand]);

  // Measure the current content so the container tweens to a concrete size in
  // both dimensions. Re-measured whenever the state or the task list changes.
  useLayoutEffect(() => {
    const el = contentRef.current;
    if (el) setBox({ width: el.offsetWidth, height: el.offsetHeight });
  }, [open, canExpand, bgCount, bgTasks]);

  if (bgCount <= 0) return null;

  const showCard = open && canExpand;

  return (
    // Floats above the composer instead of taking a flow row: a reserved row
    // would butt against the transcript's bottom overflow edge and clip its
    // last line. Pinned to the composer's top (bottom-full) and re-applying the
    // form's px-4/md:px-6 inset so the pill lines up with the composer card.
    // pointer-events-none lets the transcript underneath stay scrollable /
    // selectable — only the pill itself re-enables them.
    <div className="pointer-events-none absolute inset-x-0 bottom-full px-4 md:px-6">
      <div className={cn("mx-auto flex w-full px-1 pb-1.5", CHAT_COLUMN_WIDTH)}>
        <div className="pointer-events-auto relative">
          {/* Reserves the collapsed footprint so the absolute, upward-growing
            card never shoves the composer. */}
          <div aria-hidden className="invisible px-3 py-1.5 text-sm">
            <div className="flex items-center gap-1.5 whitespace-nowrap">
              <SquareTerminalIcon className="size-3.5 shrink-0" aria-hidden="true" />
              <span>
                {bgCount} background task{bgCount === 1 ? "" : "s"}
              </span>
            </div>
          </div>
          <div
            role="status"
            data-testid="background-task-pill"
            aria-label={`${bgCount} background task${bgCount === 1 ? "" : "s"} still running`}
            tabIndex={canExpand ? 0 : undefined}
            // Hover opens ONLY for a real mouse. On touch, opening on emulated
            // hover triggers iOS's "first tap reveals hover, second tap clicks"
            // heuristic — which swallows the first tap inconsistently. Touch opens
            // via onClick instead, so the first tap always lands.
            onPointerEnter={(e) => {
              if (e.pointerType === "mouse" && canExpand) setOpen(true);
            }}
            onPointerLeave={(e) => {
              if (e.pointerType === "mouse") setOpen(false);
            }}
            // Tap/click: open and focus the pill so onBlur can close it on
            // tap-out (a gesture-driven focus() works even on iOS, where tapping a
            // non-button element otherwise won't focus it).
            onClick={(e) => {
              if (!canExpand) return;
              setOpen(true);
              e.currentTarget.focus({ preventScroll: true });
            }}
            onFocus={() => canExpand && setOpen(true)}
            onBlur={(e) => {
              // Close when focus leaves the pill entirely (tap/click outside,
              // Tab away); staying open if it moves to a child.
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOpen(false);
            }}
            style={box ? { width: box.width, height: box.height } : undefined}
            className={cn(
              "absolute bottom-0 left-0 overflow-hidden rounded-2xl bg-card text-sm shadow-sm ring-1 ring-border transition-[width,height,box-shadow] duration-200 ease-out",
              showCard && "z-10 shadow-menu",
            )}
          >
            <div
              ref={contentRef}
              // Cap at Tailwind's `md` container (28rem/448px), but never wider
              // than the viewport minus a margin so it can't overflow on a narrow
              // screen. The margin exceeds the composer's own px-4/px-6 inset (this
              // pill sits at px-1) so the card's right edge, ring included, stays
              // inside the composer rather than overhanging it.
              style={
                showCard ? { maxWidth: "min(var(--container-md, 28rem), 100vw - 3rem)" } : undefined
              }
              className={cn("w-max text-left", showCard ? "px-3 py-2" : "px-3 py-1.5")}
            >
              {showCard ? (
                <ul className="flex animate-in flex-col gap-1.5 fade-in-0 duration-200">
                  {bgTasks.map((task, i) => {
                    const label = task.description || task.command || "Background shell";
                    const cmd = task.command && task.command !== label ? task.command : null;
                    return (
                      <li key={task.id ?? i} className="flex items-start gap-2">
                        <SquareTerminalIcon
                          className="mt-0.5 size-3.5 shrink-0 text-muted-foreground"
                          aria-hidden="true"
                        />
                        <div className="min-w-0">
                          <div className="truncate text-foreground">{label}</div>
                          {cmd ? (
                            <div className="truncate font-mono text-xs text-muted-foreground">
                              {cmd}
                            </div>
                          ) : null}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <div className="flex items-center gap-1.5 whitespace-nowrap text-muted-foreground">
                  <SquareTerminalIcon className="size-3.5 shrink-0" aria-hidden="true" />
                  <span>
                    {bgCount} background task{bgCount === 1 ? "" : "s"}
                  </span>
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * The message-input composer: textarea, attachments, slash-command
 * suggestions menu, and the send/stop controls. Exported for direct
 * unit testing of the slash-command keyboard behavior.
 */
/** Readback remains available when the terminal surface replaces the composer. */
export function CodexPermissionReadbackChip({
  session,
  permissionLevel,
  offline,
}: {
  session: Pick<Session, "id" | "runnerId" | "labels" | "harness"> | null;
  permissionLevel: number | null;
  offline: boolean;
}) {
  const readback = useCodexPermissionReadback(
    session,
    session?.id ?? null,
    !!session &&
      (session.harness === "codex-native" || isCodexNativeSession(session)) &&
      (permissionLevel === null || permissionLevel >= 1),
    offline,
  );
  if (!readback) return null;
  return (
    <div className="flex shrink-0 items-center py-1">
      <ComposerPermissionPicker
        label="Permission mode"
        value={readback.value}
        selectedValue={readback.selectedValue}
        harness="codex-native"
        options={CODEX_NATIVE_RUNTIME_PERMISSION_OPTIONS}
        disabledOptions={CODEX_NATIVE_DISABLED_RUNTIME_OPTIONS}
        readback={readback}
        disabled
        disabledReason="Change permission modes in the Chat view"
        onSelect={() => {}}
        testIdPrefix="terminal"
      />
    </div>
  );
}

function ComposerImpl(
  {
    status,
    isWorking,
    disabled,
    onSend,
    onSendSlashCommand,
    onNewSession,
    onStop,
    agents,
    selectedAgentId,
    permissionLevel,
    permissionPending = false,
    sessionProjectId,
    readOnlyReason,
    sendDisabledReason = null,
    effortLevels,
    showEffort,
    showModels,
    modelPickerKind,
    codexModelOptions,
    codexRateLimits = null,
    inferenceConfigured,
    inferenceError,
    modelsFromLaunchPreview,
    modelLabelOptions = codexModelOptions,
    showCodexPlanMode,
    showClaudePermissionMode = false,
    showCodexApprovalMode = false,
    showGoalControl = false,
    runnerOnline,
    runnerStarting = false,
    showClaudeGoalControl = false,
    showPollyCodexGoalControl = false,
    isNativeWrapper = false,
    unreachable = false,
    sendReconnectsArca = false,
    sandboxStarting = false,
    onShowReconnectHelp,
    costRoutingEligible = false,
    subAgentLabel = null,
    wrapperLabel = null,
    onViewportShrinkPinScroll,
    runnerLogLabels,
    runnerLogFallbackLabels,
    portalTarget = null,
    controlsElsewhere = false,
    onEscape,
  }: ComposerProps,
  ref: ForwardedRef<ComposerHandle>,
) {
  // Attachment validation limits from the server probe (undefined on an
  // older server → the built-in ceilings).
  const serverInfo = useServerInfo();
  const composerEngine = useRequestedComposerEngine();
  // On the CodeMirror engine the whole draft is one document; ChatComposer says when it switches.
  const {
    draft,
    value,
    setValue: setDraftValue,
    fullText,
    storedReplyDraft,
    replyDocument,
    setReplyDocument,
    setSingleDocument,
    activeTextId,
    getDraftRevision,
    focusText,
    editText,
    replaceText: replaceDraftText,
    appendQuote,
    removeQuote,
  } = useReplyDraft(composerEngine === "codemirror");
  const queuedViewingDismissed = useRef<boolean | undefined>(undefined);
  // Pending id of the queued Claude Code message ArrowUp recalled for editing.
  // Typing and dictation keep editing it; setting the draft any other way ends the edit.
  const editingQueuedIdRef = useRef<string | null>(null);
  const setValue = useCallback(
    (next: SetStateAction<string>) => {
      editingQueuedIdRef.current = null;
      setDraftValue(next);
    },
    [setDraftValue],
  );
  const replaceText = useCallback(
    (text: string, replyDraft?: StoredReplyDraft) => {
      editingQueuedIdRef.current = null;
      queuedViewingDismissed.current = undefined;
      replaceDraftText(text, replyDraft);
    },
    [replaceDraftText],
  );
  const [submitWithModEnter] = useState(() => readSubmitWithModEnter());
  const [commandError, setCommandError] = useState<string | null>(null);
  useDismissOnEscape(commandError !== null, () => setCommandError(null));
  const pendingSideChatSessionsRef = useRef(new Set<string>());
  const [planModeBusy, setPlanModeBusy] = useState(false);
  const [goalDialogOpen, setGoalDialogOpen] = useState(false);
  const [inputFocused, setInputFocused] = useState(false);
  // Active "@"-file-mention being typed, plus its highlighted row and the
  // workspace paths the user has already tagged. ``@``-mention is wired for
  // sessions whose agent reads a workspace file from an "[Attached: ...]" marker
  // (see ``mentionEnabled``), so a tagged path is delivered by prepending that
  // marker at send time - no upload, the agent reads the on-disk file directly.
  // Active "@"-mention token (owned here; the shared useMentionBrowser hook
  // owns the selection index, tagged chips, and attach/drill/keyboard glue).
  const [mention, setMention] = useState<MentionState | null>(null);
  // Attachments pushed in from outside the composer (e.g. the file viewer's
  // "Attach to agent" button). Drained into ``mentionedItems`` below, then
  // cleared from the store so they aren't re-applied.
  const pendingComposerAttachments = useChatStore((s) => s.pendingComposerAttachments);
  // Text + attachments handed back by a send that failed before the server
  // took ownership. Drained below so the message can be retried.
  const failedSendDraft = useChatStore((s) => s.failedSendDraft);
  // A restored failed-send draft whose fate is still unknown — flips to
  // `delivered` when the send turns out to have reached the server, so the
  // retraction effect below can empty the composer.
  const restoredSendDraft = useChatStore((s) => s.restoredSendDraft);
  const pendingFailedSendRestore = useRef<{ stableId: string; draft: typeof draft } | null>(null);
  const hasInitialDraftHold = useChatStore(holdsInitialDraft);
  const initialDraftId = useChatStore(
    (s) => s.pendingUserMessages.find((m) => m.initialDraft !== undefined)?.tempId ?? null,
  );
  const initialDraftUploading = useUploadProgressStore(
    (s) =>
      initialDraftId !== null &&
      Object.keys(s.uploads).some((key) => key.startsWith(`${initialDraftId}/`)),
  );
  const waitingForInitialDispatch = hasInitialDraftHold && !initialDraftUploading;
  // A settled /btw side-chat overlay is open, so Escape dismisses it here
  // (before the "Esc cancels turn" branch) rather than interrupting a turn.
  const btwSidechat = useChatStore((s) => s.btwSidechat);
  const dismissBtwSidechat = useChatStore((s) => s.dismissBtwSidechat);
  // While the /btw "Claude Quick Answer" overlay is open, lock the composer:
  // the side chat is modal (like the terminal overlay), so the next input is
  // Esc / ✕ to dismiss it, not a new message.
  const composerLockedByBtw = btwSidechat !== null;
  // The composer's own Escape handler can't fire while the textarea is
  // disabled (disabled inputs emit no keydown), so close the overlay from a
  // document-level Escape while it's open — matching native Claude Code.
  useEffect(() => {
    if (!composerLockedByBtw) return;
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        dismissBtwSidechat();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [composerLockedByBtw, dismissBtwSidechat]);
  // The conversation whose draft the composer's value/files currently hold.
  // Trails `conversationId` by one commit across a session switch; see the
  // draft-restore effect.
  const [settledConversationId, setSettledConversationId] = useState<string | null>(null);
  const draftConversationIdRef = useRef<string | null>(null);
  // Tagged "@" items saved and restored with each conversation's draft. Filled
  // in once useMentionBrowser below owns the state.
  const taggedMentionsRef = useRef<TaggedMentions>({ files: [], sessions: [] });
  const restoreTaggedMentionsRef = useRef<(mentions: TaggedMentions | undefined) => void>(() => {});
  // Nonce bumped when bare "/model" is submitted; opens the AgentPicker
  // dropdown instead of sending (see submit()).
  const [pickerOpenNonce, setPickerOpenNonce] = useState(0);
  // Bumped by "/permissions" on codex-native to open the approval-mode control
  // instead of sending the command, which would open Codex's popup in its terminal.
  const [permissionPickerOpenNonce, setPermissionPickerOpenNonce] = useState(0);
  // Single send-telemetry point (see submit()). Emitting here rather than via
  // the Button's componentId covers Enter-key sends too — a textarea Enter never
  // submits the form, so it would otherwise bypass the Button entirely.
  const { trackClick } = useOmnigentAnalytics();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<ComposerTextTarget | null>(null);
  const tailTextareaRef = useRef<ComposerTextTarget | null>(null);
  // Held as state too, so an engine switch that replaces the tail node re-binds its mirror.
  const [tailTextareaNode, setTailTextareaNode] = useState<ComposerTextTarget | null>(null);
  const bindTailTextarea = useCallback((element: ComposerTextTarget | null) => {
    tailTextareaRef.current = element;
    setTailTextareaNode(element);
    if (element && !textareaRef.current?.isConnected) textareaRef.current = element;
  }, []);
  const [tailCaret, setTailCaret] = useState<number | null>(null);
  const [hoveredFileIndex, setHoveredFileIndex] = useState<number | null>(null);
  // Caret a state-spliced insertion could not set in the DOM.
  const pendingCaretRef = useRef<{ fieldId: string | null; caret: number } | null>(null);
  // A never-focused field's selection reads as index 0, not its end.
  const focusedFieldRef = useRef(false);
  // An engine switch replaces every input; keep the active one current even without focus.
  const rebindActiveInput = useCallback((target: ComposerTextTarget) => {
    textareaRef.current = target;
  }, []);
  const conversationId = useChatStore((s) => s.conversationId);
  // A take in the one document: the document before it, the one dictation last left, and
  // whether anything else edited it since. See onVoiceDiscard.
  const voiceTakeRef = useRef<{ before: string; last: string; clean: boolean } | null>(null);
  // Set while dictation writes through the editor, so its own change doesn't count as another edit.
  const writingDictationRef = useRef(false);
  // In the one document dictation writes through the editor, so its card rules apply.
  // Only a final is an undo step, so undo takes back a whole utterance and never shows a partial.
  const writeDictation = (
    next: string,
    change?: { from: number; to: number; insert: string },
    final = false,
  ) => {
    const target = textareaRef.current;
    if (replyDocument === null) return setValue(next);
    if (!target || isComposerTextarea(target)) {
      // No editor to apply the card rules, so the document is settled here.
      const settled = settleQuoteLines(next);
      setReplyDocument(settled);
      return settled;
    }
    const take = voiceTakeRef.current;
    if (take && target.value !== take.last) take.clean = false;
    const span = change ?? { from: 0, to: target.value.length, insert: next };
    writingDictationRef.current = true;
    try {
      target.insertText(span.insert, span.from, span.to, { history: final });
    } finally {
      writingDictationRef.current = false;
    }
    if (take) take.last = target.value;
    return target.value;
  };
  const voiceCleanup = useComposerVoiceCleanup(
    replyDocument ?? value,
    writeDictation,
    textareaRef,
    `${conversationId}:${activeTextId}`,
    getDraftRevision,
  );
  // Declared after textareaRef so dictation can place the caret after the
  // text it inserts (and insert at the caret rather than the draft's end).
  const dictation = useDictationInsert(
    replyDocument ?? value,
    voiceCleanup.produce,
    textareaRef,
    // The editor holds the whole document, and a keystroke there can beat its render.
    () => {
      const target = textareaRef.current;
      return replyDocument !== null && target && !isComposerTextarea(target) ? target.value : null;
    },
  );
  const isStreaming = status === "streaming";

  // Read-only when either the user lacks a write grant OR the session
  // is structurally non-interactive (``readOnlyReason``). The
  // structural reason takes priority for the placeholder text since it
  // explains *why* this specific row can't receive input.
  const isReadOnly = isComposerReadOnly(permissionLevel, readOnlyReason, sendDisabledReason);
  // This session's own blocking card parks the turn, so a message sent now
  // would sit unread: lock Send, but keep the textarea editable so focus and
  // keystrokes aren't lost. Mirrored sub-agent and non-blocking cards don't lock it.
  const hasPendingElicitation = useChatStore((s) =>
    hasPendingOwnElicitation(s.blocks, s.conversationId),
  );
  const readyPlaceholder = sendReconnectsArca
    ? "Send a message to reconnect Arca…"
    : "Send a message…";

  const codexPlanMode = useChatStore((s) => s.codexPlanMode);
  // Harness/agent identity shown in the status tray below the card, separate
  // from the composer's read-only model/effort label.
  const sessionHarness = useChatStore((s) => s.sessionHarness);

  const loadDraft = useCallback(
    (record: Parameters<typeof restoreRecordDraft>[0]) => {
      const restored = restoreRecordDraft(record);
      replaceText(serializeReplyDraft(restored), snapshotReplyDraft(restored));
      textareaRef.current = tailTextareaRef.current;
    },
    [replaceText],
  );

  const reviewComments = usePendingLocalReviewContexts(conversationId);
  const [submittedReviewComments, setSubmittedReviewComments] = useState<typeof reviewComments>();
  const localReviewComments =
    reviewComments === submittedReviewComments ? NO_SUBMITTED_REVIEW_COMMENTS : reviewComments;
  const queuedMessages = useChatStore((s) => s.queuedMessages);
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  const boundAgentId = useChatStore((s) => s.boundAgentId);
  const maybeFlushQueuedHead = useChatStore((s) => s.maybeFlushQueuedHead);
  const dequeueMessage = useChatStore((s) => s.dequeueMessage);
  const steerMessage = useChatStore((s) => s.steerMessage);
  const steerAllQueuedMessages = useChatStore((s) => s.steerAllQueuedMessages);
  const reorderQueuedMessage = useChatStore((s) => s.reorderQueuedMessage);
  const editQueuedMessage = useChatStore((s) => s.editQueuedMessage);
  // Drain the queue whenever idle with a waiting head — level-triggered so a
  // message queued right after the turn ended (or after an SSE reconnect that
  // carries no fresh idle transition) still sends instead of stranding. Hold
  // while unreachable: flushing would POST into a void (no executor / no host
  // to wake), bypassing onSend's reconnect dialog. The next reachable render
  // re-fires this effect and drains. `boundAgentId` is a dep because the flush
  // needs it: on navigate-back the binding lands after the status settles, and
  // without this dep the effect wouldn't re-fire to drain a queue for the
  // returned-to conversation.
  useEffect(() => {
    if (unreachable) return;
    maybeFlushQueuedHead();
  }, [
    status,
    sessionStatus,
    queuedMessages,
    conversationId,
    boundAgentId,
    unreachable,
    maybeFlushQueuedHead,
  ]);
  // No server session behind a temp id — gate goal/workspace fetches on it so
  // the create window issues no `/v1/sessions/temp:*` requests.
  const composerSessionId = isTempConvId(conversationId) ? null : conversationId;
  // Over a full screen space the pickers show only in its Open session menu: a shortcut or
  // command opens that menu first, then the picker once the menu offers its slot.
  const [pendingPicker, setPendingPicker] = useState<"harness" | "permission" | null>(null);
  const harnessSlotOffered = useSessionControlSlotOffered(composerSessionId, "harness");
  const permissionSlotOffered = useSessionControlSlotOffered(composerSessionId, "permission");
  const bumpPicker = useCallback((which: "harness" | "permission") => {
    if (which === "harness") setPickerOpenNonce((n) => n + 1);
    else setPermissionPickerOpenNonce((n) => n + 1);
  }, []);
  const openPicker = (which: "harness" | "permission") => {
    const offered = which === "harness" ? harnessSlotOffered : permissionSlotOffered;
    if (!controlsElsewhere || offered || composerSessionId === null) {
      bumpPicker(which);
      return;
    }
    setPendingPicker(which);
    requestSpaceSessionMenu(composerSessionId);
  };
  useEffect(() => {
    if (pendingPicker === null) return;
    const offered = pendingPicker === "harness" ? harnessSlotOffered : permissionSlotOffered;
    if (!offered) return;
    // The picker has just mounted in the menu; a new request opens it.
    bumpPicker(pendingPicker);
    setPendingPicker(null);
  }, [pendingPicker, harnessSlotOffered, permissionSlotOffered, bumpPicker]);
  useStopResponsePaletteCommand({
    conversationId: composerSessionId,
    working: isWorking,
    readOnly: isReadOnly,
    stop: onStop,
  });
  // A send held while the host was offline goes out once the host is back.
  useReleaseHostHeldSends(composerSessionId);
  const { session: composerSession, error: composerSessionError } = useSession(composerSessionId);
  useEffect(() => {
    const source = composerSession?.labels?.["omnigent.permission_tier.migrated_from"];
    if (!composerSessionId || !source || typeof sessionStorage === "undefined") return;
    const noticeKey = `omnigent.permission-tier-migration:${composerSessionId}:${source}`;
    if (sessionStorage.getItem(noticeKey)) return;
    sessionStorage.setItem(noticeKey, "1");
    toast.info(
      source === "auto-strict" || source === "auto-standard"
        ? "Legacy Auto mode was migrated to Auto with fixed, relaxed risk rules."
        : `Legacy permission mode ${source} was migrated to ${composerSession.permissionTier ?? "Auto"}.`,
    );
  }, [composerSession?.labels, composerSession?.permissionTier, composerSessionId]);
  // Archived sessions keep their unhandled comments; fetch them (visitor
  // drafts included) for the continuation banner above the composer.
  const { data: archivedComments } = useComments(
    composerSession?.archived === true ? (composerSessionId ?? undefined) : undefined,
  );
  // Member roster of a joint Agent session, from the F1a snapshot labels. A
  // session without valid member labels parses to [] and keeps today's
  // single-agent composer everywhere below.
  const sessionMembers = useMemo(
    () => parseSessionMembers(composerSession?.labels),
    [composerSession?.labels],
  );
  const multiMemberSession = hasMultipleMembers(sessionMembers);
  const memberTemplateId =
    composerSession?.labels?.[AGENT_TEMPLATE_LABEL] ?? composerSession?.agentTemplateId ?? null;
  const { children: composerChildSessions } = useChildSessions(composerSessionId);
  const [memberEditorOpen, setMemberEditorOpen] = useState(false);
  const composerAgentName =
    composerSession?.subAgentName ??
    agents?.find((agent) => agent.id === selectedAgentId)?.name ??
    agents?.[0]?.name ??
    null;
  const mcpPanelRequested = composerSessionId !== null && value.trim() === "/mcp";
  const inheritedHostId = useSyncExternalStore(subscribeSessionHostChanges, () =>
    composerSessionId === null ? null : getSessionHost(composerSessionId),
  );
  const hostMcpRoutingId =
    sessionRoutingHostId(composerSession?.hostId, composerSession?.labels) ?? inheritedHostId;
  const nativeMcpHarness = nativeCodingAgentForHarness(sessionHarness)?.key;
  // claude-sdk runs the Claude Code CLI, so on a host its /mcp lists the host's Claude servers.
  const sdkHostMcpKey = hostMcpRoutingId !== null ? "claude" : undefined;
  const hostMcpKey = sessionHarness === "claude-sdk" ? sdkHostMcpKey : nativeMcpHarness;
  const hostMcpHarness = hostMcpKey !== undefined && isBrandHarness(hostMcpKey) ? hostMcpKey : null;
  const { data: sessionAgent, isError: sessionAgentFailed } = useSessionAgent(composerSessionId);
  // A claude-sdk session run without setting sources (`skills: none`) loads only managed
  // servers; until the session's agent arrives, or if its request fails, list only those.
  const hostUserServersLoaded =
    sessionHarness !== "claude-sdk" ||
    (!sessionAgentFailed &&
      sessionAgent !== undefined &&
      sessionAgent.loads_user_settings !== false);
  let sdkAgentStatus: string | undefined;
  if (sessionHarness === "claude-sdk" && sessionAgentFailed) {
    sdkAgentStatus = "Couldn’t load this session’s agent, so only managed MCP servers are shown.";
  } else if (sessionHarness === "claude-sdk" && sessionAgent === undefined) {
    sdkAgentStatus = "Loading this session’s agent; only managed MCP servers are shown so far.";
  }
  const isSessionHostServer = useCallback(
    (server: HostMcpServer) =>
      server.harness === hostMcpHarness && (server.managed === true || hostUserServersLoaded),
    [hostMcpHarness, hostUserServersLoaded],
  );
  // Poll while a host server awaits sign-in: the user completes it elsewhere.
  const hostMcpQuery = useHostMcpServers(
    hostMcpRoutingId,
    mcpPanelRequested && hostMcpHarness !== null,
    useCallback(
      (servers: HostMcpServer[] | undefined) =>
        servers?.some(
          (server) => isSessionHostServer(server) && server.auth_status === "sign_in_required",
        )
          ? HOST_MCP_SIGN_IN_POLL_MS
          : false,
      [isSessionHostServer],
    ),
  );
  const hostMcpStatus =
    hostMcpHarness === null
      ? undefined
      : hostMcpRoutingId === null
        ? "Host MCP servers unavailable: this session has no known host."
        : hostMcpQuery.isLoading
          ? "Loading MCP servers…"
          : hostMcpQuery.isError
            ? "Couldn’t load MCP servers from this session’s host."
            : sdkAgentStatus;
  // claude-sdk's CLI reports the connections it holds; other harnesses can't be asked.
  const liveMcpQuery = useSessionLiveMcpServers(
    composerSessionId,
    mcpPanelRequested && sessionHarness === "claude-sdk",
  );
  // A failed refetch keeps the last data; showing it would present old state as live.
  const liveMcp =
    !liveMcpQuery.isError && liveMcpQuery.data?.live ? liveMcpQuery.data.servers : undefined;
  const liveMcpReconnect = useReconnectLiveMcpServer(composerSessionId);
  const mcpSettingsHarness = nativeMcpHarness
    ? sessionHarness
    : hostMcpHarness && INVENTORY_HARNESS_IDS[hostMcpHarness];
  const mcpSettingsHref =
    `/settings/harnesses${mcpSettingsHarness ? `/${mcpSettingsHarness}` : ""}` +
    (hostMcpRoutingId ? `?host=${encodeURIComponent(hostMcpRoutingId)}` : "");
  const composerBranch = useChatStore((s) => s.gitBranch);
  const storedPermissionMode = useChatStore((s) => s.claudePermissionMode);
  const acpHarnessId = composerSession?.harnessNamespace ?? sessionHarness;
  const tierPermissionControl = composerSession?.permissionTierState != null;
  const agyNativePermissionControl = modelPickerKind === "antigravity" && !tierPermissionControl;
  const hostPermissionControl = showClaudePermissionMode || tierPermissionControl;
  const acpSession = isAcpHarness(sessionHarness);
  const acpPermissionControl = acpSession && !tierPermissionControl;
  const acpHostId = composerSession?.effectiveHostId ?? composerSession?.hostId;
  const [acpCatalog, setAcpCatalog] = useState<CallingDefaultsCatalogRow | null>(null);
  useEffect(() => {
    let current = true;
    setAcpCatalog(null);
    if (acpPermissionControl && acpHostId && acpHarnessId) {
      void listCallingDefaultCatalogs()
        .then((rows) => {
          if (current)
            setAcpCatalog(
              rows.find((row) => row.host_id === acpHostId && row.harness === acpHarnessId) ?? null,
            );
        })
        .catch(() => {
          if (current) setAcpCatalog(null);
        });
    }
    return () => {
      current = false;
    };
  }, [acpPermissionControl, acpHostId, acpHarnessId]);
  const acpMode =
    composerSession?.acpSettings?.permissionMode ??
    composerSession?.labels?.["omnigent.acp.session_mode"] ??
    "";
  const acpOptions =
    acpCatalog !== null && acpCatalog.host_id === acpHostId && acpCatalog.harness === acpHarnessId
      ? (acpCatalog.permission_options ?? [])
      : [];
  const navigate = useNavigate();
  const agentControlsQuery = useAgentControls();
  const agentControls = agentControlsQuery.data ?? null;
  const activePermissionEntry = sessionActivePermissionEntry(composerSession);
  const isPiSession = sessionHarness === "pi" || sessionHarness === "pi-native";
  const claudePermissionMode = tierPermissionControl
    ? isPiSession
      ? normalizePiPermissionTier(activePermissionEntry ?? composerSession?.permissionTier)
      : (activePermissionEntry ?? composerSession?.permissionTier ?? "")
    : agyNativePermissionControl
      ? (activePermissionEntry ?? agyPermissionTierFromSession(composerSession))
      : storedPermissionMode;
  const tierDisabledReason = tierPermissionControl
    ? permissionTierSwitchDisabledReason(composerSession)
    : undefined;
  const codexApprovalMode = useChatStore((s) => s.codexApprovalMode);
  const nativePermissionControl = showCodexApprovalMode && sessionHarness === "codex-native";
  const nativePermissionOffline = nativePermissionControl && runnerOnline === false;
  const nativePermissionReadback = useCodexPermissionReadback(
    composerSession,
    composerSessionId,
    nativePermissionControl &&
      !composerSessionError &&
      (permissionLevel === null || permissionLevel >= 1),
    runnerOnline === false || unreachable,
  );
  const [configBusy, setConfigBusy] = useState(false);
  const configBusyRef = useRef(false);
  const speedHarness = sessionHarness === "codex" || sessionHarness === "codex-native";
  const sessionModel = useChatStore((s) => s.sessionModelOverride);
  const sessionDefaultModel = useChatStore((s) => s.llmModel);
  const composerContextWindow = useChatStore((s) => s.contextWindow);
  const composerTokensUsed = useChatStore((s) => s.tokensUsed);
  const composerCompactLimit = useChatStore((s) => s.autoCompactTokenLimit);
  const composerBoundAgentName = useChatStore((s) => s.boundAgentName);
  const speedOptions = speedHarness
    ? speedOptionsForModel(codexModelOptions, sessionModel || sessionDefaultModel)
    : [];
  const currentSpeed = speedHarness
    ? (reconcileSpeed(
        composerSession?.labels?.["omnigent.speed_tier"],
        codexModelOptions,
        sessionModel || sessionDefaultModel,
      ) ?? defaultSpeedForModel(codexModelOptions, sessionModel || sessionDefaultModel))
    : "standard";
  const changeSpeed = async (speed: string) => {
    if (!composerSessionId || isReadOnly || unreachable || configBusyRef.current) return;
    configBusyRef.current = true;
    setConfigBusy(true);
    try {
      const modelDisplayBeforeFetch = streamModelDisplayRevisions(composerSessionId);
      const updated = await updateSession(composerSessionId, { speedTier: speed });
      if (useChatStore.getState().conversationId === composerSessionId) {
        chatQueryClient()?.setQueryData(
          ["session", composerSessionId],
          preserveStreamModelDisplay(updated, modelDisplayBeforeFetch),
        );
      }
    } catch (error) {
      if (useChatStore.getState().conversationId === composerSessionId) {
        const message = error instanceof Error ? error.message : "Unable to change speed";
        setCommandError(message);
        toast.error(message);
      }
    } finally {
      configBusyRef.current = false;
      setConfigBusy(false);
    }
  };
  // The active conversation's picker props; ChatPage's fallbacks arrive through the inputs.
  const sessionHarnessPicker = useSessionHarnessPickerProps({
    sessionId: undefined,
    hostId: composerSession?.hostId,
    inputs: {
      costRoutingEligible,
      modelPickerKind,
      showModels,
      effortLevels,
      showEffort,
      codexModelOptions,
      modelLabelOptions,
      modelsFromLaunchPreview: modelsFromLaunchPreview ?? false,
      inferenceConfigured,
      inferenceError,
    },
    agentName: composerAgentName,
    wrapperLabel,
    isNativeWrapper,
    runnerOnline,
    gates: { permissionLevel, readOnlyReason, sendDisabledReason, unreachable },
  });

  // Ctrl+Shift+M opens the model picker, the keyboard equivalent of bare
  // "/model" (same nonce bump). Gated like the gear's model-open path: a picker
  // exists and the gear isn't disabled (not read-only, unreachable, or busy).
  const modelPickerHotkeyEnabled =
    showModels && codexModelOptions.length > 0 && !isReadOnly && !unreachable && !configBusy;
  useModelPickerHotkey(() => openPicker("harness"), modelPickerHotkeyEnabled);
  const hydratedComposerContext = useMemo(
    () => composerContextFromLabels(composerSession?.labels),
    [composerSession?.labels],
  );
  const sessionWorkspace = composerSession?.workspace;
  const composerWorkspace = sessionWorkspace?.trim()
    ? sessionWorkspace
    : hydratedComposerContext.workingDirectory.kind === "selected"
      ? hydratedComposerContext.workingDirectory.path
      : undefined;
  // Live worktree/branch/PR status for the workspace bar (lane-3 shared hook):
  // git reads use the session's effective worktree (its recorded worktree,
  // else this launch directory), and the branch comes from the host's
  // `git worktree list`, never a PR head.
  const composerGitArgs = {
    sessionId: composerSessionId,
    hostId: composerSession?.hostId ?? null,
    workspace: composerWorkspace ?? null,
    worktree: composerSession?.worktree ?? null,
    creationBranch: composerSession?.gitBranch ?? composerBranch ?? null,
  };
  const composerQueuedMessages = queuedMessages.filter(
    (message) => message.conversationId === conversationId,
  );
  const hasQueuedComposerMessages = composerQueuedMessages.length > 0;
  const tierPickerDisabledReason =
    tierDisabledReason ??
    (tierPermissionControl && hasQueuedComposerMessages
      ? "Wait for queued messages to finish before changing permissions"
      : undefined);
  const openGithubTab = useOpenGithubTab();
  const tabsSidebar = useTabsSidebar();
  const viewing = useSessionViewingTarget(composerSessionId ?? undefined);
  // The tabs sidebar shows a lone PR in its own tab; the classic panel shows it by itself
  // and keeps the section it was on, so it gets the plain open.
  const openComposerGithubTab = useCallback(
    (composerGit: ComposerGitStatus, prUrl?: string) => {
      if (!openGithubTab) return;
      const lonePrUrl =
        composerGit.prCount === 1 && composerGit.prs.length === 1 ? composerGit.prs[0]!.url : null;
      const url = prUrl ?? (tabsSidebar ? lonePrUrl : null);
      if (url) openGithubTab(url);
      else openGithubTab();
    },
    [openGithubTab, tabsSidebar],
  );
  // Devin shares this control but not Claude's vocabulary: its rungs are
  // normal / accept-edits / smart / dangerous, cycled in the TUI.
  const devinPermissionControl = modelPickerKind === "devin";
  const sdkPermissionControl = modelPickerKind === "sdk";
  const basePermissionOptions =
    (acpPermissionControl
      ? acpOptions.map((option) => ({
          ...option,
          description: acpPermissionOptionDescription(option),
        }))
      : null) ??
    (sdkPermissionControl ? sdkPermissionOptions(sessionHarness) : null) ??
    (hostPermissionControl
      ? tierPermissionControl || agyNativePermissionControl
        ? isPiSession
          ? PI_PERMISSION_TIERS
          : AGY_NATIVE_PERMISSION_TIERS
        : devinPermissionControl
          ? DEVIN_NATIVE_PERMISSION_MODES
          : CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES
      : CODEX_NATIVE_RUNTIME_PERMISSION_OPTIONS);
  const permissionOptions = acpPermissionControl
    ? basePermissionOptions
    : effectivePermissionOptions(sessionHarness, agentControls, basePermissionOptions, "create");
  const hasOmniAutomaticOption = permissionOptions.some((option) => {
    const concept =
      "concept" in option && option.concept
        ? option.concept
        : permissionModeConcept(sessionHarness, option.value);
    return concept === "omni-automatic";
  });
  const permissionReviewerQuery = usePermissionReviewerSummary(
    (hostPermissionControl || showCodexApprovalMode) && hasOmniAutomaticOption,
  );
  const permissionLabel = acpPermissionControl
    ? (acpOptions.find((option) => option.value === acpMode)?.label ?? acpMode)
    : hostPermissionControl
      ? tierPermissionControl
        ? composerSession?.permissionTierState === "blocked"
          ? PERMISSION_TIER_BLOCKED
          : (permissionOptions.find((tier) => tier.value === claudePermissionMode)?.label ??
            (isPiSession ? PI_PERMISSION_TIERS : AGY_NATIVE_PERMISSION_TIERS).find(
              (tier) => tier.value === claudePermissionMode,
            )?.label ??
            "Permission state unconfirmed")
        : agyNativePermissionControl
          ? (permissionOptions.find((tier) => tier.value === claudePermissionMode)?.label ??
            AGY_NATIVE_PERMISSION_TIERS.find((tier) => tier.value === claudePermissionMode)
              ?.label ??
            claudePermissionMode)
          : devinPermissionControl
            ? (permissionOptions.find((m) => m.value === claudePermissionMode)?.label ??
              DEVIN_NATIVE_PERMISSION_MODES.find((m) => m.value === claudePermissionMode)?.label ??
              claudePermissionMode)
            : (permissionOptions.find((m) => m.value === claudePermissionMode)?.label ??
              claudePermissionModeLabel(claudePermissionMode))
      : sdkPermissionControl
        ? (permissionOptions.find((mode) => mode.value === codexApprovalMode)?.label ??
          codexApprovalMode)
        : (nativePermissionReadback?.value ?? codexApprovalModeLabel(codexApprovalMode));
  const selectedPermissionMode = nativePermissionControl
    ? (nativePermissionReadback?.selectedValue ?? "")
    : hostPermissionControl
      ? claudePermissionMode
      : codexApprovalMode;
  const permissionControlInteractive =
    (hostPermissionControl ||
      showCodexApprovalMode ||
      (acpPermissionControl && acpOptions.length > 0)) &&
    !isReadOnly &&
    !unreachable &&
    !(tierPermissionControl && runnerOnline === false) &&
    !nativePermissionOffline &&
    !tierPickerDisabledReason &&
    (!nativePermissionControl || Boolean(nativePermissionReadback)) &&
    isOwnerLevel(permissionLevel);
  const permissionOptionDisabled = (mode: string) => {
    if (sessionHarness === "codex-native" && isCodexNativeRuntimeOptionDisabled(mode)) {
      return true;
    }
    const found = permissionOptions.find((option) => option.value === mode);
    return found != null && "liveSwitch" in found && found.liveSwitch === false;
  };
  const cyclePermissionOptions = permissionOptions.filter(
    (option) => !permissionOptionDisabled(option.value),
  );
  // After a Shift+Tab press that didn't land (refused, downgraded or failed),
  // the next press continues past that mode instead of retrying it.
  const cycleCursorRef = useRef<{ sessionId: string | null; from: string; past: string } | null>(
    null,
  );
  const currentPermissionMode = (): string => {
    const state = useChatStore.getState();
    if (tierPermissionControl) {
      const latest = chatQueryClient()?.getQueryData<Session>(["session", state.conversationId]);
      return sessionActivePermissionEntry(latest) ?? latest?.permissionTier ?? claudePermissionMode;
    }
    if (agyNativePermissionControl) {
      const latest =
        chatQueryClient()?.getQueryData<Session>(["session", state.conversationId]) ??
        composerSession;
      return sessionActivePermissionEntry(latest) ?? agyPermissionTierFromSession(latest);
    }
    if (nativePermissionControl) {
      return liveCodexPermissionSelectedValue(
        state.conversationId,
        composerSession,
        runnerOnline === false || unreachable,
      );
    }
    return acpPermissionControl
      ? acpMode
      : showClaudePermissionMode
        ? state.claudePermissionMode
        : state.codexApprovalMode;
  };
  const changePermission = async (mode: string): Promise<boolean> => {
    if (
      isReadOnly ||
      unreachable ||
      (tierPermissionControl && runnerOnline === false) ||
      nativePermissionOffline ||
      tierPickerDisabledReason ||
      permissionOptionDisabled(mode) ||
      configBusyRef.current ||
      !isOwnerLevel(permissionLevel)
    )
      return false;
    configBusyRef.current = true;
    setConfigBusy(true);
    const sourceSessionId = useChatStore.getState().conversationId;
    try {
      const store = useChatStore.getState();
      if (acpPermissionControl && sourceSessionId) {
        const modelDisplayBeforeFetch = streamModelDisplayRevisions(sourceSessionId);
        const updated = await updateSession(sourceSessionId, { claudePermissionMode: mode });
        chatQueryClient()?.setQueryData(
          ["session", sourceSessionId],
          preserveStreamModelDisplay(updated, modelDisplayBeforeFetch),
        );
        void chatQueryClient()?.invalidateQueries({ queryKey: ["session", sourceSessionId] });
        if (updated.acpSettings?.state === "deferred") {
          toast.info("Permission mode saved for the next ACP turn.");
          return false;
        }
        return (
          (updated.acpSettings?.permissionMode ?? updated.labels?.["omnigent.acp.session_mode"]) ===
          mode
        );
      } else if (agyNativePermissionControl && sourceSessionId) {
        const modelDisplayBeforeFetch = streamModelDisplayRevisions(sourceSessionId);
        const updated = await updateSession(sourceSessionId, { claudePermissionMode: mode });
        chatQueryClient()?.setQueryData(
          ["session", sourceSessionId],
          preserveStreamModelDisplay(updated, modelDisplayBeforeFetch),
        );
        void chatQueryClient()?.invalidateQueries({ queryKey: ["session", sourceSessionId] });
        return agyPermissionTierFromSession(updated) === mode;
      } else if (
        tierPermissionControl &&
        sourceSessionId &&
        composerSession?.permissionTierRevision != null
      ) {
        const modelDisplayBeforeFetch = streamModelDisplayRevisions(sourceSessionId);
        const updated = await updateSession(sourceSessionId, {
          permissionTier: mode,
          expectedPermissionTierRevision: composerSession.permissionTierRevision,
        });
        chatQueryClient()?.setQueryData(
          ["session", sourceSessionId],
          preserveStreamModelDisplay(updated, modelDisplayBeforeFetch),
        );
      } else if (showClaudePermissionMode) await store.setClaudePermissionMode(mode);
      else if (showCodexApprovalMode) await store.setCodexApprovalMode(mode);
      if (useChatStore.getState().conversationId !== sourceSessionId) return false;
      // The store reconciles to the mode the server confirms the session reached.
      const landed = currentPermissionMode() === mode;
      if (landed) cycleCursorRef.current = null;
      return landed;
    } catch (error) {
      if (tierPermissionControl && sourceSessionId)
        void chatQueryClient()?.invalidateQueries({ queryKey: ["session", sourceSessionId] });
      if (useChatStore.getState().conversationId === sourceSessionId)
        setCommandError(error instanceof Error ? error.message : "Unable to change permissions");
      return false;
    } finally {
      configBusyRef.current = false;
      setConfigBusy(false);
    }
  };
  // Leaving a mode the chip can't switch back to (e.g. Codex read-only) stays a menu pick.
  const isSwitchableMode = (mode: string) =>
    cyclePermissionOptions.some((option) => option.value === mode);
  const nextFromSelected =
    permissionControlInteractive && !configBusy && isSwitchableMode(selectedPermissionMode)
      ? nextCycledPermissionMode(cyclePermissionOptions, selectedPermissionMode)
      : null;
  const permissionCycleShortcut = useShortcutHint("cyclePermissionMode");
  /** Shift+Tab: step to the next permission mode. Returns whether it took the key. */
  const cyclePermissionMode = (): boolean => {
    if (!permissionControlInteractive) return false;
    // Hold the key while a change is in flight so focus doesn't jump away.
    if (configBusyRef.current) return true;
    const sessionId = useChatStore.getState().conversationId;
    // Read the store, not the render: a change may have landed since the last render.
    const selected = currentPermissionMode();
    if (!isSwitchableMode(selected)) return false;
    const next = nextPermissionModePress(
      cyclePermissionOptions,
      selected,
      sessionId,
      cycleCursorRef.current,
    );
    if (next === null) return false;
    void changePermission(next).then((landed) => {
      if (!landed && useChatStore.getState().conversationId === sessionId)
        cycleCursorRef.current = { sessionId, from: currentPermissionMode(), past: next };
    });
    return true;
  };
  useEffect(() => setGoalDialogOpen(false), [conversationId]);
  const {
    goal,
    goalRevision,
    setGoal: setGoalState,
    refreshGoal,
    refreshGoalAfterActivity,
  } = useGoalState(composerSessionId, showGoalControl, runnerOnline === true);
  useEffect(() => {
    if (isWorking) refreshGoalAfterActivity();
  }, [isWorking, refreshGoalAfterActivity]);
  // "@"-file-mention is scoped to harnesses whose agent opens an on-disk file
  // from the attachment marker (``harnessSupportsFileMentions``); others get no
  // menu, so the workspace listing is never fetched for them. Codex's marker
  // says "Attached file:" while the others say "Attached:" - see
  // ``mentionMarkerFor``. FileViewer's "Attach to agent" gate uses the same helper.
  const fileMentionHarnesses = useFileMentionHarnesses();
  const mentionEnabled = harnessSupportsFileMentions(sessionHarness, fileMentionHarnesses);
  // A 2+ member session opens "@" for its Members section no matter the
  // harness; the file listing itself stays native-only (file mentions keep
  // working exactly where they work today).
  const memberMentionEnabled = multiMemberSession;
  const valueRef = useRef(fullText);
  valueRef.current = fullText;
  // Guards against React StrictMode double-invoke in development:
  // setup → cleanup → setup runs cleanup before the user has touched
  // the input, which would delete the draft. Only save when the user
  // has actually changed the value since the last restore.
  const dirtyRef = useRef(false);
  // While dictation listens, Esc cancels the take instead of interrupting the turn.
  const [dictating, setDictating] = useState(false);
  // On mobile, programmatic focus immediately summons the software keyboard.
  // Keep desktop's fast-type affordance, but let mobile users explicitly tap
  // the composer when switching back from Terminal or changing sessions.
  const isMobile = useIsMobileViewport();
  const keyboardOpen = useViewportKeyboardOpen(isMobile);
  const preventsKeyboardSubmit = isMobile;
  const isMobileRef = useRef(isMobile);
  isMobileRef.current = isMobile;
  // Mobile moves a bound host's button, with its Reconnect host item, into the
  // header; a session with no host still reconnects from the banner below.
  const offlinePlaceholder =
    isMobile && composerSession?.hostId
      ? "Session offline — draft now, reconnect from the host menu to send"
      : "Session offline — draft now, reconnect below to send";

  // Ctrl+Shift+L focuses the composer input from anywhere in the session view.
  // No-op on mobile, where programmatic focus would pop the software keyboard.
  useFocusComposerHotkey(() => {
    if (!isMobileRef.current) textareaRef.current?.focus({ preventScroll: true });
  });

  // Filled in once useMentionBrowser is set up below.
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
  // Attachments — same hook as the landing composer; the live composer's
  // own side effects (dirty tracking, desktop refocus) stay in the
  // callbacks so the hook never learns about sessions or focus.
  const {
    files,
    attachmentError,
    addFiles,
    removeFile: removeAttachment,
    replaceFiles,
    restoreFiles,
    onPaste,
    clearError,
    clear: clearAttachments,
    accept: fileAccept,
  } = useComposerAttachments({
    limits: serverInfo !== "loading" ? serverInfo.attachment_limits : undefined,
    onAccepted: (accepted) => {
      // Fork mod: the hook calls this before it commits the append, so
      // filesRef still holds the prior list — label the batch against it and
      // drop one `[image N]` / `[file N]` token per non-chip file into the active field.
      const trayAccepted = accepted.filter((file) => !pastedChipFilesRef.current.delete(file));
      if (trayAccepted.length > 0 && composerEngine !== "codemirror") {
        assignLabels(trayAccepted, filesRef.current);
        commitFieldEdit(
          activeTextId,
          insertTokenFiles(activeField(), value, trayAccepted, focusedFieldRef.current),
        );
      }
      dirtyRef.current = true;
      // Return focus to the composer so the user can keep typing right
      // after attaching (the file picker / paperclip button steals it).
      if (!isMobileRef.current) textareaRef.current?.focus();
    },
    onRemoved: (removed) => {
      dirtyRef.current = true;
      // A file leaving the tray turns its chips back into plain text.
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
  const filesRef = useRef(files);
  filesRef.current = files;
  // The restore effects below key off conversation state and reach the
  // attachment actions through a ref rather than widening their dependency
  // lists.
  const attachmentsRef = useRef({ restoreFiles, replaceFiles });
  attachmentsRef.current = { restoreFiles, replaceFiles };
  const draftScope = useBrowserDraftScope();
  const savedDraft = useSessionDraftState(conversationId);
  const appliedDraft = useRef(savedDraft);
  useEffect(() => compactSessionDrafts(), [draftScope]);

  useLayoutEffect(() => {
    const previousConversationId = draftConversationIdRef.current;
    const promoted =
      conversationId &&
      previousConversationId &&
      isTempConvId(previousConversationId) &&
      !isTempConvId(conversationId)
        ? promoteSessionDraft(previousConversationId, conversationId)
        : undefined;
    const restored = promoted ?? (conversationId ? getSessionDraft(conversationId) : undefined);
    if (conversationId) appliedDraft.current = getSessionDraftState(conversationId);
    const restoredFiles = restored?.files ?? [];
    loadDraft({ text: restored?.text ?? "", ...restored, files: restoredFiles });
    queuedViewingDismissed.current = restored?.queuedViewingDismissed;
    attachmentsRef.current.restoreFiles(restoredFiles);
    restoreTaggedMentionsRef.current(restored?.mentions);
    dirtyRef.current = false;
    setSubmittedReviewComments(undefined);
    focusedFieldRef.current = false;
    // Publish which conversation the composer's text now belongs to. The
    // failed-send restore below reads value/files through refs, which still
    // hold the OUTGOING conversation's text during this commit — it waits for
    // this to settle rather than mistaking that for "the user is typing".
    setSettledConversationId(conversationId ?? null);
    draftConversationIdRef.current = conversationId ?? null;
    if (!isMobileRef.current && !isInlineRenameFocused() && textareaRef.current) {
      const tail = textareaRef.current;
      tail.focus();
      tail.setSelectionRange(tail.value.length, tail.value.length);
    }
  }, [conversationId, draftScope, loadDraft]);

  useLayoutEffect(() => {
    if (settledConversationId !== conversationId || appliedDraft.current === savedDraft) return;
    if (conversationId && getSessionDraftState(conversationId) !== savedDraft) return;
    const previous = appliedDraft.current;
    appliedDraft.current = savedDraft;
    const restored = savedDraft.draft;
    if (previous.version === savedDraft.version && previous.draft === restored) return;
    if (previous.version !== savedDraft.version || previous.draft?.text !== restored?.text) {
      loadDraft({ text: restored?.text ?? "", ...restored, files: restored?.files ?? [] });
      restoreTaggedMentionsRef.current(restored?.mentions);
      queuedViewingDismissed.current = restored?.queuedViewingDismissed;
    }
    attachmentsRef.current.restoreFiles(restored?.files ?? []);
    dirtyRef.current = false;
  }, [conversationId, loadDraft, savedDraft, settledConversationId]);

  // A rewind can land here before its response brings the prompt back, and its
  // attachments can follow the text; take each unless the user has started
  // typing. The store already saved the draft, so taking it leaves it clean.
  const rewindPrefill = useChatStore((s) => s.rewindPrefill);
  useEffect(() => {
    if (rewindPrefill === null || rewindPrefill.conversationId !== conversationId) return;
    if (settledConversationId !== conversationId) return;
    useChatStore.setState({ rewindPrefill: null });
    if (dirtyRef.current || filesRef.current.length > 0) return;
    if (valueRef.current !== "" && valueRef.current !== rewindPrefill.text) return;
    replaceText(rewindPrefill.text, rewindPrefill.replyDraft);
    attachmentsRef.current.replaceFiles(rewindPrefill.files);
  }, [rewindPrefill, conversationId, settledConversationId, replaceText]);

  // Locked for typing or for sending. An unreachable session only blocks sending, so
  // its draft stays editable; a host that reconnects on send takes both.
  const composerLocked =
    ((disabled || (unreachable && !sendReconnectsArca)) && sendDisabledReason === null) ||
    isReadOnly ||
    composerLockedByBtw;
  const inputDisabled =
    (disabled && sendDisabledReason === null) || isReadOnly || composerLockedByBtw;
  const sendBlockedOffline = composerLocked && !inputDisabled;
  const offlineSendReason = "The session is offline. Reconnect it to send.";
  // A disabled textarea can't take focus, so the focus above is lost while the
  // session starts. Focus it once it enables, unless the user focused something else.
  const inputDisabledRef = useRef(inputDisabled);
  useEffect(() => {
    const wasDisabled = inputDisabledRef.current;
    inputDisabledRef.current = inputDisabled;
    if (!wasDisabled || inputDisabled || isMobileRef.current) return;
    if (document.activeElement !== null && document.activeElement !== document.body) return;
    textareaRef.current?.focus();
  }, [inputDisabled]);

  // Publish edits as they happen so the open sidebar updates immediately,
  // rather than only learning about a draft when this composer unmounts.
  useLayoutEffect(() => {
    if (!conversationId || settledConversationId !== conversationId || !dirtyRef.current) return;
    setSessionDraft(
      conversationId,
      {
        text: fullText,
        files,
        replyDraft: storedReplyDraft,
        // Tagging always edits the text too, so fullText re-runs this effect.
        mentions: taggedMentionsRef.current,
        queuedViewingDismissed: queuedViewingDismissed.current,
        ...(submittedReviewComments ? { reviewComments: localReviewComments } : {}),
      },
      appliedDraft.current.version,
    );
    const current = getSessionDraftState(conversationId);
    if (current.draft?.text === fullText || (fullText === "" && !current.draft))
      appliedDraft.current = current;
  }, [
    conversationId,
    settledConversationId,
    fullText,
    files,
    storedReplyDraft,
    localReviewComments,
    submittedReviewComments,
  ]);

  const terminalPending = useChatStore((s) => s.terminalPending);
  const hostOnline = useSessionHostOnline(composerSessionId ?? undefined);
  const {
    skills: discoveredSkills,
    skillsWarnings,
    agentCommands = EMPTY_AGENT_COMMANDS,
    skillsStatus,
    refetch: refreshSkills,
  } = useSkills({
    target:
      composerSession?.id && composerSession.hostId && composerSession.workspace
        ? {
            sessionId: composerSession.id,
            scope: {
              hostId: composerSession.hostId,
              harness: composerSession.harness,
              workspace: composerSession.workspace,
              agentId: composerSession.agentId,
              subAgentName: composerSession.subAgentName,
            },
          }
        : null,
    enabled: !isReadOnly && hostOnline !== false,
    starting: !isReadOnly && (runnerStarting || terminalPending),
  });
  // Refresh ACP advertised commands right after the first turn completes so
  // `/` shows commands emitted on session/new without waiting for the poll TTL.
  const prevSessionStatusRef = useRef(sessionStatus);
  useEffect(() => {
    const previous = prevSessionStatusRef.current;
    prevSessionStatusRef.current = sessionStatus;
    if (
      acpSession &&
      previous === "running" &&
      sessionStatus === "idle" &&
      agentCommands.length === 0
    ) {
      void refreshSkills();
    }
  }, [acpSession, sessionStatus, agentCommands.length, refreshSkills]);
  // ``/model`` writes ``conv.model_override`` (the same column the REPL's
  // ``/model`` and native pickers write). In-process harnesses re-resolve
  // it each turn; native wrappers expose it only when they have a picker
  // path that the runner can propagate without blocking the vendor TUI.
  const showModel = !isNativeWrapper || showModels;
  const { supportsModelReset } = sessionHarnessPicker;
  const hasAgentCompactCommand = useMemo(
    () => agentCommands.some((cmd) => cmd.name.toLowerCase() === "compact"),
    [agentCommands],
  );
  // /compact is functional for native wrappers (claude-native,
  // codex-native), claude-sdk, ag-acp, and ACP agents advertising `compact`.
  const showCompact =
    isNativeWrapper ||
    sessionHarness === "claude-sdk" ||
    sessionHarness === "ag-acp" ||
    hasAgentCompactCommand;
  const composerServerInfo = useServerInfo();
  const workflowsEnabled = isFeatureEnabled(composerServerInfo, "workflows");
  const skills = useMemo(
    () => filterWorkflowSkills(discoveredSkills, workflowsEnabled),
    [discoveredSkills, workflowsEnabled],
  );
  const showClear = composerOffersClear(sessionHarness, composerServerInfo);
  const showRewind = composerOffersRewind(sessionHarness, composerServerInfo);
  const showLoop =
    composerSessionId !== null &&
    composerOffersLoop(sessionHarness, composerServerInfo, composerSession);
  const loopCreationEnabled =
    composerServerInfo !== "loading" &&
    composerServerInfo.session_timers === true &&
    composerServerInfo.session_loop_creation === true;
  const handlesLoopCommand = (args: string) =>
    showLoop && (loopCreationEnabled || parseLoopCommand(args).kind === "stop");
  const loopFeedback = useLoopCommandFeedback((feedback) =>
    composerSessionId === null ? undefined : feedback.get(composerSessionId),
  );
  // A pending request may finish after another Composer has taken over this session.
  useEffect(() => {
    if (!loopFeedback || composerSessionId === null || settledConversationId !== composerSessionId)
      return;
    if (useLoopCommandFeedback.getState().get(composerSessionId) !== loopFeedback) return;
    setLoopCommandFeedback(composerSessionId);
    setCommandError(loopFeedback.hint);
    if (
      loopFeedback.restoreDraft !== undefined &&
      valueRef.current === "" &&
      filesRef.current.length === 0
    ) {
      dirtyRef.current = true;
      setValue(loopFeedback.restoreDraft);
    }
  }, [loopFeedback, composerSessionId, settledConversationId, setValue]);
  const [rewindPickerOpen, setRewindPickerOpen] = useState(false);
  // Older servers reject queued_message_edit, so Up keeps browsing history there.
  const canEditQueuedInput =
    sessionHarness === "claude-native" &&
    composerServerInfo !== "loading" &&
    !!composerServerInfo.session_event_types?.includes("queued_message_edit");
  // /btw is a Claude Code CLI built-in (side chat), so offer it only on
  // claude-native sessions. Selected/typed, it sends as plaintext to the
  // vendor TUI (see submit) — the forwarder relays its answer to the overlay.
  const showBtw = sessionHarness === "claude-native";
  const skillPrefix = skillInvocationPrefix(sessionHarness);
  // /side is available across harnesses; Codex forks natively once given a question.
  const canStartSideChat = useCanStartSideChat(composerSessionId, permissionLevel);
  const showSide = supportsSideChat(sessionHarness, canStartSideChat);
  // "Run a workflow" opens a dialog that asks for the goal, or a saved workflow's
  // details, and sends the workflow. The "+" menu offers it, and so does the
  // Tasks tab's empty state, which reaches it through the registry below.
  const canStartWorkflow = !isReadOnly && offersWorkflow(skills);
  const savedWorkflows = useSavedWorkflows({ enabled: canStartWorkflow, includeShared: true });
  const [workflowDialogOpen, setWorkflowDialogOpen] = useState(false);
  const [workflowDialogDescription, setWorkflowDialogDescription] = useState("");
  const [savedWorkflowToRun, setSavedWorkflowToRun] = useState<SavedWorkflow | null>(null);
  const openWorkflowDialog = useCallback(
    (description = "", savedWorkflow: SavedWorkflow | null = null) => {
      setWorkflowDialogDescription(description);
      setSavedWorkflowToRun(savedWorkflow);
      setWorkflowDialogOpen(true);
    },
    [],
  );
  // The Tasks tab's Save as workflow opens a dialog for the name, then asks the
  // agent to save the plan.
  const canSaveWorkflow = !isReadOnly && offersSaveWorkflow(skills);
  const [saveWorkflowName, setSaveWorkflowName] = useState<string | null>(null);
  useEffect(() => {
    setWorkflowDialogOpen(false);
    setSaveWorkflowName(null);
  }, [conversationId]);
  useEffect(() => {
    if (!canStartWorkflow || composerSessionId === null) return;
    return registerStartWorkflow(composerSessionId, openWorkflowDialog);
  }, [canStartWorkflow, composerSessionId, openWorkflowDialog]);
  useEffect(() => {
    if (!canSaveWorkflow || composerSessionId === null) return;
    return registerSaveWorkflow(composerSessionId, setSaveWorkflowName);
  }, [canSaveWorkflow, composerSessionId]);
  // A task's ⋯ menu in the Tasks tab asks the agent to run, continue or retry a task.
  const taskActionRef = useRef<(action: TaskAction, taskName: string) => void>(() => undefined);
  useEffect(() => {
    if (isReadOnly || composerSessionId === null) return;
    return registerTaskAction(composerSessionId, (action, taskName) =>
      taskActionRef.current(action, taskName),
    );
  }, [isReadOnly, composerSessionId]);
  const receiptRef = useRef<SendTaskReceipt>(async () => false);
  useEffect(() => {
    if (isReadOnly || composerSessionId === null) return;
    return registerTaskReceipt(composerSessionId, (message, stableId) =>
      receiptRef.current(message, stableId),
    );
  }, [isReadOnly, composerSessionId]);
  // The Tasks tab's play button asks the agent to pick a stopped plan back up.
  const continuePlanRef = useRef<(planName: string | null) => void>(() => undefined);
  useEffect(() => {
    if (isReadOnly || composerSessionId === null) return;
    return registerContinuePlan(composerSessionId, (planName) => continuePlanRef.current(planName));
  }, [isReadOnly, composerSessionId]);
  // The Tasks tab knows whether work remains active in background tasks or other agents.
  const stopRef = useRef<() => void>(() => undefined);
  useEffect(() => {
    if (isReadOnly || composerSessionId === null) return;
    return registerStopWork(composerSessionId, () => stopRef.current());
  }, [isReadOnly, composerSessionId]);
  const showGoal =
    composerSessionId !== null &&
    (showGoalControl || showClaudeGoalControl || showPollyCodexGoalControl);
  // The built-ins this session offers; a gated-off one leaves a same-named
  // custom command to run as a skill.
  const offeredBuiltinCommands = useMemo(
    () =>
      buildSlashCommandMap(
        [],
        showEffort,
        showModel,
        showCompact,
        showBtw,
        showSide,
        skillPrefix,
        supportsModelReset,
        composerSessionId !== null,
        showClear,
        showCodexApprovalMode,
        showRewind,
        showGoal,
        showLoop && loopCreationEnabled,
      ),
    [
      showEffort,
      showModel,
      showCompact,
      showBtw,
      showSide,
      skillPrefix,
      supportsModelReset,
      composerSessionId,
      showClear,
      showCodexApprovalMode,
      showRewind,
      showGoal,
      showLoop,
      loopCreationEnabled,
    ],
  );
  const goalBuiltinNames = useMemo(() => new Set(showGoal ? ["/goal"] : []), [showGoal]);
  const commandSkills = useMemo(
    () =>
      showGoal && skillPrefix === "/"
        ? skills.filter((skill) => skill.name.toLowerCase() !== "goal")
        : skills,
    [skills, showGoal, skillPrefix],
  );
  const skillCommands = useMemo(
    () => buildSkillCommandMap(skills, skillPrefix),
    [skills, skillPrefix],
  );
  const {
    commands: slashCommands,
    agentCommandNames,
    skillCommandNames,
  } = useMemo(
    () =>
      mergeSlashCommandCatalog(offeredBuiltinCommands, commandSkills, agentCommands, skillPrefix),
    [offeredBuiltinCommands, commandSkills, agentCommands, skillPrefix],
  );
  const slashCommandNames = useMemo(() => Object.keys(slashCommands), [slashCommands]);
  // Submission lowercases the first word before matching a built-in, so `/Goal` runs too. Not
  // `/btw` or Codex's `/side`: they go out as typed to case-sensitive handlers.
  const anyCaseBuiltinNames = useMemo(
    () =>
      Object.keys(offeredBuiltinCommands).filter(
        (name) => name !== "/btw" && !(name === "/side" && usesNativeSideChatFork(sessionHarness)),
      ),
    [offeredBuiltinCommands, sessionHarness],
  );
  // Skills and ACP agent commands fill `/name ` so the user can add optional
  // arguments; built-in commands keep their existing fill/execute split.
  const slashCommandsWithArgs = useMemo(
    () =>
      buildSlashCommandWithArgsSet(
        commandSkills,
        showEffort,
        showModel,
        showBtw,
        showSide,
        skillPrefix,
        agentCommandNames,
        showLoop && loopCreationEnabled,
      ),
    [
      commandSkills,
      showEffort,
      showModel,
      showBtw,
      showSide,
      skillPrefix,
      agentCommandNames,
      showLoop,
      loopCreationEnabled,
    ],
  );

  const nativeShell = permissionPending
    ? null
    : nativeShellHarness(sessionHarness, permissionLevel);
  usePublishComposerCommands(conversationId, slashCommandNames, nativeShell);

  const toggleCodexPlanMode = async () => {
    if (planModeBusy) return;
    setCommandError(null);
    setPlanModeBusy(true);
    try {
      await useChatStore.getState().setCodexPlanMode(!codexPlanMode);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setCommandError(`Could not ${codexPlanMode ? "exit" : "enter"} Plan mode: ${message}`);
    } finally {
      setPlanModeBusy(false);
    }
  };
  // Sessions: this session's subagents, then sidebar-loaded rows, then search hits.
  const { children: childSessions } = useChildSessions(conversationId);
  // The "@" menu's rows come from useMentionListings, shared with the grid cell composer.
  const { mentionDir, mentionFilter, mentionEntries, sessionEntries, mentionListingPending } =
    useMentionListings({
      conversationId,
      enabled: mentionEnabled,
      mention,
      subagents: childSessions,
    });
  // Member rows lead the "@" menu in a 2+ member session, sharing the typed
  // filter with the file rows (roles are matched the same way) — but only
  // while the token is root-level. Once it carries a directory path ("@src/")
  // the roles would survive the now-empty filter and steal the top row from
  // the file listing, so a stray Enter/Tab would replace the path with a role.
  const mentionMembers: SessionMember[] =
    memberMentionEnabled && mention && !mention.query.includes("/")
      ? filterMemberMentions(sessionMembers, mentionFilter)
      : [];

  // Shared selection/chip/keyboard glue (see useMentionBrowser); the token state stays here.
  // Sharing keeps this composer and the launcher from drifting. ``setText`` also flags the
  // draft dirty so attach/drill participate in draft persistence.
  const {
    mentionIndex,
    mentionOpen,
    sessionMenu,
    mentionedItems,
    attachMention,
    attachMember,
    openMentionDir,
    mentionedSessions,
    attachSession,
    attachPastedFiles,
    mentionedAttachments,
    dechipFile,
    mentionTokens,
    tagFiles,
    ownedMentionTokens,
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
    mentionMembers,
    sessionEntries,
    text: value,
    setText: (next) => {
      setDraftValue(next);
      dirtyRef.current = true;
    },
    textareaRef,
    isMobile,
    segments: [draft.text, ...draft.quotes.map((quote) => quote.before)],
  });

  // Depends on mentionedItems (from the hook above), so it's computed here.
  // Tagged items whose token is still in the draft; deleting a token untags it.
  const liveMentions = useMemo(
    () =>
      presentMentions(
        composerInlineMentions(
          { files: mentionedItems, sessions: mentionedSessions, attachments: mentionedAttachments },
          sessionHarness,
        ),
        [draft.text, ...draft.quotes.map((quote) => quote.before)],
      ),
    [mentionedItems, mentionedSessions, mentionedAttachments, sessionHarness, draft],
  );
  const hasMentions = liveMentions.length > 0;
  attachPastedFilesRef.current = attachPastedFiles;
  chipTokensRef.current = ownedChipTokens;
  dechipFileRef.current = dechipFile;
  const sendContext = { mentions: liveMentions, reviewComments: localReviewComments };
  // Review comments are appended at send, which can make a bare `!` a command.
  const outgoingClassifyText = useMemo(
    () =>
      buildOutgoingMessage(
        draft,
        authoredOutgoingText(fullText, fullText.trim()),
        { mentions: liveMentions, reviewComments: localReviewComments },
        files,
      ).text,
    [draft, fullText, liveMentions, localReviewComments, files],
  );
  const activeTokenIndex = tailCaret === null ? null : tokenAt(draft.text, tailCaret, files);
  const highlight = useComposerHighlight({
    value: draft.text,
    commandNames: slashCommandNames,
    // With context the text goes out as typed, so only exact-case commands run.
    anyCaseCommandNames: carriesMessageContext(draft, files, sendContext)
      ? []
      : anyCaseBuiltinNames,
    enabled: draft.quotes.length === 0 && files.length === 0,
    // Files go out as separate blocks, so the message is no longer a lone `!` text.
    shellEnabled: files.length === 0,
    nativeShell,
    refusedNativeShell: permissionPending
      ? null
      : ownerOnlyShellHarness(sessionHarness, permissionLevel),
    classifyValue: outgoingClassifyText,
    mentionTokens: draft.quotes.length === 0 ? mentionTokens : [],
    attachments: { files, activeIndex: hoveredFileIndex ?? activeTokenIndex },
    textareaRef: tailTextareaRef,
    textareaNode: tailTextareaNode,
    sendContext: { ...sendContext, quotes: draft.quotes },
  });
  const hasDraft =
    fullText.trim().length > 0 || files.length > 0 || hasMentions || localReviewComments.length > 0;
  const queuedEditHasContextRef = useRef(false);
  queuedEditHasContextRef.current =
    draft.quotes.length > 0 || files.length > 0 || hasMentions || localReviewComments.length > 0;
  useEffect(() => {
    if (settledConversationId === conversationId && !hasDraft)
      queuedViewingDismissed.current = undefined;
  }, [conversationId, hasDraft, settledConversationId]);
  const showInterruptButton =
    isWorking &&
    (!hasDraft ||
      hasPendingElicitation ||
      isTempConvId(conversationId) ||
      waitingForInitialDispatch);

  // Drain externally-queued attachments (file viewer "Attach to agent") into
  // tagged items and inline tokens, deduping against what's already tagged,
  // then clear the store queue so they aren't re-applied.
  taggedMentionsRef.current = { files: mentionedItems, sessions: mentionedSessions };
  restoreTaggedMentionsRef.current = resetMentions;
  // Read at drain time without re-running the effect on every keystroke.
  const tagFilesRef = useRef(tagFiles);
  tagFilesRef.current = tagFiles;
  const ownedMentionTokensRef = useRef(ownedMentionTokens);
  ownedMentionTokensRef.current = ownedMentionTokens;
  useEffect(() => {
    if (pendingComposerAttachments.length === 0) return;
    const tokens = tagFilesRef.current(pendingComposerAttachments);
    // The hook's own scan set, released spellings included, so both agree on what's present.
    const taken = [...ownedMentionTokensRef.current(), ...tokens];
    // Each attachment lands as an inline token at the end of the draft.
    editText(null, (prev) => {
      // Scan with every known token at once, longest first, so a file token is
      // only present when it stands alone, not as the start of a longer token.
      const present = new Set(findMentionTokens(prev, taken).map((range) => range.token));
      const missing = [...new Set(tokens)].filter((token) => !present.has(token));
      if (missing.length === 0) return prev;
      const gap = prev === "" || /\s$/.test(prev) ? "" : " ";
      return `${prev}${gap}${missing.join(" ")} `;
    });
    dirtyRef.current = true;
    useChatStore.getState().clearPendingComposerAttachments();
    textareaRef.current?.focus();
    // Defense-in-depth against the cross-session leak: if the composer unmounts
    // while an entry is still queued (route change, panel close, the
    // loading-conversation gate during a session switch), clear the queue so
    // the next-mounted composer doesn't drain a stale chip. ``switchTo`` also
    // resets the queue, but this closes the non-switch unmount paths too.
    return () => useChatStore.getState().clearPendingComposerAttachments();
  }, [pendingComposerAttachments, editText]);

  // Restore the text (and attachments) of a send that failed, so the user can
  // fix and resend instead of retyping. The composer is empty in the normal
  // case — `submit` clears it optimistically — so only fill it when the user
  // hasn't already started something new; their in-progress text wins, and
  // text recovered when the session loaded goes after it. Files
  // are re-validated on the way in: when the upload itself was what failed
  // (a 415 on an unsupported type), re-arming the same file would only fail
  // again, so it's dropped with the same inline reason a fresh attach gives.
  useEffect(() => {
    if (failedSendDraft === null) return;
    if (failedSendDraft.conversationId !== conversationId) return;
    // Wait for the draft-restore effect to settle this conversation's text
    // into value/files. Reading the refs mid-switch would see the PREVIOUS
    // conversation's draft and wrongly conclude the user is mid-sentence,
    // dropping the failed message on the way back to the session it failed in.
    if (settledConversationId !== conversationId) return;
    // Re-check live delivery and preserve any newer input before consuming the failure.
    const hasNewerInput = valueRef.current.trim() !== "" || filesRef.current.length > 0;
    const failed = takeFailedSendDraft(failedSendDraft.conversationId, hasNewerInput, true);
    if (!failed) return;
    // The failed text carries expanded markers; bring its session tags back as tokens.
    const recalled = recallComposerDraft(failed.text, failed.replyDraft, failed);
    if (hasNewerInput && failed.replaceComposer !== true) {
      const merged = mergeRecalledDraft(taggedMentionsRef.current, recalled);
      const joined = appendReplyDraft(draft, restoreReplyDraft(merged.text, merged.replyDraft));
      replaceText(serializeReplyDraft(joined), snapshotReplyDraft(joined));
      restoreTaggedMentionsRef.current(merged.mentions);
      dirtyRef.current = true;
      return;
    }
    pendingFailedSendRestore.current = failed.stableId
      ? { stableId: failed.stableId, draft }
      : null;
    replaceText(recalled.text, recalled.replyDraft);
    textareaRef.current = tailTextareaRef.current;
    restoreTaggedMentionsRef.current({ files: [], sessions: recalled.sessions });
    dirtyRef.current = true;
    if (failed.replaceComposer) {
      attachmentsRef.current.restoreFiles(failed.files);
      clearError();
      failed.onRestored?.();
    } else if (failed.files.length > 0) {
      attachmentsRef.current.replaceFiles(failed.files);
    }
    if (!isMobileRef.current) textareaRef.current?.focus();
  }, [
    failedSendDraft,
    conversationId,
    settledConversationId,
    loadDraft,
    replaceText,
    draft,
    clearError,
  ]);

  // Retract a restored failed-send draft once its send proves delivered (its
  // committed item arrived over the stream or a reconnect snapshot). Edits win:
  // the text is cleared only while it is exactly what the restore put there.
  useEffect(() => {
    if (restoredSendDraft === null || !restoredSendDraft.delivered) return;
    // A reload's text may now be another account's draft; wait until `/v1/me` names the sender.
    if (restoredSendDraft.senderUnconfirmed) return;
    if (restoredSendDraft.conversationId !== conversationId) return;
    if (settledConversationId !== conversationId) return;
    // Delivery can interrupt the queued text restore with a store render.
    // Wait for the local draft update before deciding whether the user edited it.
    const pending = pendingFailedSendRestore.current;
    if (pending?.stableId === restoredSendDraft.stableId && pending.draft === draft) return;
    pendingFailedSendRestore.current = null;
    useChatStore.setState({ restoredSendDraft: null });
    forgetRestoredSend(restoredSendDraft.conversationId);
    // Compare with what the restore put in the composer, tokens included.
    const restoredDraft = recallComposerDraft(
      restoredSendDraft.text,
      restoredSendDraft.replyDraft,
      restoredSendDraft,
    );
    const expected = serializeReplyDraft(
      restoreReplyDraft(restoredDraft.text, restoredDraft.replyDraft),
    );
    const filesUnedited =
      filesRef.current.length === restoredSendDraft.files.length &&
      filesRef.current.every((f) => restoredSendDraft.files.includes(f));
    if (valueRef.current !== expected || !filesUnedited) return;
    replaceText("");
    restoreTaggedMentionsRef.current(undefined);
    attachmentsRef.current.replaceFiles([]);
    dirtyRef.current = false;
    if (conversationId) setSessionDraft(conversationId, { text: "", files: [] });
  }, [restoredSendDraft, conversationId, settledConversationId, replaceText, draft]);

  /**
   * Execute a slash command by name + optional argument string.
   * Clears the input and error state on success (or sets an error on
   * bad usage). Returns ``true`` when the command was recognised.
   */
  const executeSlashCommand = (cmd: string, arg: string): boolean => {
    switch (cmd) {
      case "/goal": {
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        setGoalDialogOpen(true);
        return true;
      }
      case "/new": {
        if (arg) {
          setCommandError("/new does not accept arguments");
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        onNewSession();
        return true;
      }
      case "/clear": {
        if (sessionHarness === "pi") return false;
        if (!showClear) {
          setCommandError("/clear is not supported for this agent type");
          return true;
        }
        if (arg) {
          setCommandError("/clear does not accept arguments");
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        void useChatStore
          .getState()
          .clearContext()
          .catch((err: unknown) => {
            setCommandError(err instanceof Error ? err.message : "Clear failed");
          });
        return true;
      }
      case "/rewind": {
        if (!showRewind || !composerSessionId) {
          setCommandError("/rewind is not supported for this agent type");
          return true;
        }
        if (arg) {
          setCommandError("/rewind does not accept arguments");
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        setRewindPickerOpen(true);
        return true;
      }
      case "/compact": {
        if (!showCompact) {
          setCommandError("/compact is not supported for this agent type");
          return true;
        }
        if (
          (sessionHarness === "codex-native" ||
            sessionHarness === "claude-sdk" ||
            sessionHarness === "pi-native" ||
            sessionHarness === "ag-acp" ||
            hasAgentCompactCommand) &&
          arg
        ) {
          const harnessName =
            sessionHarness === "codex-native"
              ? "Codex"
              : sessionHarness === "pi-native"
                ? "Pi"
                : sessionHarness === "claude-sdk"
                  ? "Claude SDK"
                  : sessionHarness === "ag-acp"
                    ? "AG ACP"
                    : "this ACP agent";
          setCommandError(`/compact does not accept arguments for ${harnessName}`);
          return true;
        }
        const chat = useChatStore.getState();
        if (
          sessionHarness === "codex-native" &&
          (chat.status === "streaming" || chat.sessionStatus === "running") &&
          !shouldQueueSend(
            chat.conversationId,
            chat.status,
            chat.sessionStatus,
            chat.queuedMessages,
            readAlwaysSteer(),
          )
        ) {
          toast.error("Compact is disabled while a chat is in progress", { richColors: true });
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        if (
          sessionHarness === "claude-native" ||
          sessionHarness === "claude-sdk" ||
          sessionHarness === "codex-native" ||
          sessionHarness === "pi-native" ||
          sessionHarness === "ag-acp"
        ) {
          // Use the message queue; the store dispatches SDK, Codex, Pi and AG ACP as controls.
          const command = arg ? `/compact ${arg}` : "/compact";
          appendEntry(command);
          runCommandSend(() => onSend(command));
          return true;
        }
        void useChatStore
          .getState()
          .compact()
          .catch((err: unknown) => {
            setCommandError(err instanceof Error ? err.message : "Compact failed");
          });
        return true;
      }
      case "/effort": {
        if (!showEffort) return false;
        const valid = [...effortLevels, "default"];
        if (!arg || !valid.includes(arg.toLowerCase())) {
          setCommandError(`Usage: /effort ${valid.join(" | ")}`);
          return true;
        }
        const level = arg.toLowerCase() === "default" ? null : arg.toLowerCase();
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        void useChatStore
          .getState()
          .setEffort(level)
          .catch((err: unknown) => {
            setCommandError(err instanceof Error ? err.message : "Failed to set effort");
          });
        return true;
      }
      case "/model": {
        // The command guard checks only the "/model" token, so both bare
        // gateway ids ("databricks-gpt-5-4") and provider-prefixed ids
        // ("anthropic/claude-opus-4-8") reach here as the argument.
        if (!showModel) return false;
        const target = arg.trim();
        if (!target) {
          const { sessionModelOverride, llmModel } = useChatStore.getState();
          const current = sessionModelOverride
            ? `${sessionModelOverride} (override)`
            : (llmModel ?? "agent default");
          setCommandError(
            `Model: ${current}\nUsage: /model <name>${supportsModelReset ? " | default" : ""}`,
          );
          return true;
        }
        const reset = ["default", "off", "reset"].includes(target.toLowerCase());
        if (reset && !supportsModelReset) {
          setCommandError(
            "This session does not support resetting the model. Choose a model with /model <name>.",
          );
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        // Confirmation is a durable `[System: model changed to X]` note the
        // server appends to the transcript (see _persist_model_change_note) —
        // not a transient composer hint. Surface only failures inline here.
        // Native reported-model sessions additionally show the pending
        // indicator until the harness's own report settles the ask.
        const harness = useChatStore.getState().sessionHarness;
        void useChatStore
          .getState()
          .setModel(reset ? null : target, {
            expectConfirmation: harness === "claude-native" || harness === "codex-native",
          })
          .catch((err: unknown) => {
            setCommandError(err instanceof Error ? err.message : "Failed to set model");
          });
        return true;
      }
      case "/loop": {
        if (!handlesLoopCommand(arg) || composerSessionId === null) return false;
        const loopSessionId = composerSessionId;
        // Validation feedback also supersedes any older command's reply.
        pendingLoopCommands.delete(loopSessionId);
        setLoopCommandFeedback(loopSessionId);
        const command = parseLoopCommand(arg);
        if (command.kind === "error") {
          setCommandError(command.message);
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        const typed = `${cmd} ${arg}`;
        const commandToken = Symbol();
        pendingLoopCommands.set(loopSessionId, commandToken);
        const isCurrentCommand = () => pendingLoopCommands.get(loopSessionId) === commandToken;
        // Late replies must not overwrite a newer loop command's result.
        const report = (hint: string, restoreDraft?: string) => {
          if (isCurrentCommand()) setLoopCommandFeedback(loopSessionId, { hint, restoreDraft });
        };
        void runSessionTimerMutation(loopSessionId, async () => {
          if (command.kind === "stop") {
            const stopped = await stopSessionLoop(loopSessionId);
            report(stopped === null ? "No loop is running in this session." : "Loop stopped.");
            return null;
          }
          // The server shares one slot across tabs and editors.
          report("Saving loop; waiting for the server to confirm…");
          return setSessionTimer(loopSessionId, {
            seconds: command.seconds,
            repeat: true,
            note: command.prompt,
            origin: LOOP_TIMER_ORIGIN,
          });
        })
          .then(async (timer) => {
            if (timer === null || command.kind !== "start") return;
            // Prompt delivery must not hold up a later stop or replacement.
            appendEntry(typed);
            try {
              // Like Claude Code's /loop, run the prompt now rather than waiting for the
              // first tick: the same tagged message every tick sends.
              await sendLoopPrompt(loopSessionId, command.prompt);
            } catch (err: unknown) {
              // Every tick would meet the same refusal, so arm nothing. The server has
              // already stopped the loop this one replaced, so say so.
              const reason = (err instanceof Error ? err.message : "The first run failed").replace(
                /\.$/,
                "",
              );
              const replacedNote =
                timer.replacedTimerId !== null ? " The loop it replaced is already stopped." : "";
              let outcome = "The loop was not armed.";
              try {
                await cancelSessionTimer(loopSessionId, timer.timerId);
              } catch {
                outcome =
                  "The loop could not be cancelled and may still be running; try /loop stop.";
              }
              throw new Error(`${reason}. ${outcome}${replacedNote}`, { cause: err });
            }
            const every = formatLoopInterval(timer.intervalSeconds ?? command.seconds);
            const nextRun = new Date(timer.fireAt);
            const nextRunLabel = Number.isNaN(nextRun.getTime())
              ? ""
              : `, next run at ${nextRun.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
            const replaced = timer.replacedTimerId !== null ? ", replacing the previous loop" : "";
            const asText = looksLikeCommand(command.prompt)
              ? " The prompt looks like a command; the loop sends it as a message, so it may not run as one."
              : "";
            report(
              `Loop armed: every ${every}${nextRunLabel}${replaced}. Running the prompt now; ` +
                `it repeats until /loop stop and survives runner restarts.${asText}`,
            );
          })
          .catch((err: unknown) => {
            if (!isCurrentCommand()) return;
            // Keep the draft available even while the session has no mounted composer.
            const saved = getSessionDraft(loopSessionId);
            if (!saved?.text && !saved?.files.length) {
              setSessionDraft(loopSessionId, { text: typed, files: [] });
            }
            report(err instanceof Error ? err.message : "Loop failed", typed);
          })
          .finally(() => {
            if (isCurrentCommand()) pendingLoopCommands.delete(loopSessionId);
          });
        return true;
      }
      case "/context": {
        const state = useChatStore.getState();
        const { contextWindow, llmModel, sessionModelOverride, tokensUsed, blocks } = state;
        const lines: string[] = [];
        if (sessionModelOverride) lines.push(`Model: ${sessionModelOverride} (override)`);
        else if (llmModel) lines.push(`Model: ${llmModel}`);
        // contextWindow > 0 keeps a zero window out of the division (0/0 → "NaN%").
        if (tokensUsed != null && contextWindow != null && contextWindow > 0) {
          const pct = Math.min(tokensUsed / contextWindow, 1);
          const filled = Math.round(pct * 20);
          const bar = "█".repeat(filled) + "░".repeat(20 - filled);
          const pctStr = (pct * 100).toFixed(1);
          lines.push(
            `${tokensUsed.toLocaleString()} / ${contextWindow.toLocaleString()} tokens (${pctStr}%)`,
          );
          lines.push(bar);
        } else if (tokensUsed != null) {
          lines.push(`${tokensUsed.toLocaleString()} tokens`);
          lines.push("(Context window size unknown)");
        } else {
          lines.push("No usage data yet — send a message first.");
        }
        lines.push(`Items in context: ${blocks.length}`);
        setCommandError(lines.join("\n"));
        return true;
      }
      case "/mcp":
        if (arg) setCommandError("Usage: /mcp");
        return true;
      case "/permissions": {
        // Claude's /permissions edits tool rules, not the mode, so it reaches the CLI.
        if (!showCodexApprovalMode) return false;
        if (arg) {
          setCommandError("/permissions does not accept arguments");
          return true;
        }
        if (!permissionControlInteractive || configBusy) {
          setCommandError(
            !isOwnerLevel(permissionLevel)
              ? "Only the session owner can change the permission mode"
              : "The permission mode can't be changed right now",
          );
          return true;
        }
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
        openPicker("permission");
        return true;
      }
      case "/help": {
        const lines = Object.entries(slashCommands).map(([name, desc]) => `${name} — ${desc}`);
        setCommandError(lines.join("\n"));
        return true;
      }
      default:
        setCommandError(
          `Unknown command: ${cmd}. Available: ${Object.keys(slashCommands).join(", ")}`,
        );
        return false;
    }
  };

  const completeMenuSelection = (cmd: string) => {
    const completion = slashCompletion.complete(cmd);
    setValue(completion.text);
    dirtyRef.current = true;
  };

  // Commands can't wait in the queue for the host, so they stay here while Arca reconnects.
  const holdCommandForArca = () => {
    onShowReconnectHelp?.();
    setCommandError("Send this command again once Arca is back online.");
  };

  // Skills insert at the caret; Enter/click executes standalone no-argument built-ins.
  const applyMenuSelection = (cmd: string) => {
    if (cmd === "/mcp" && !slashCompletion.inline) {
      setValue("/mcp");
      dirtyRef.current = true;
      return;
    }
    if (slashCompletion.inline || slashCommandsWithArgs.has(cmd)) {
      completeMenuSelection(cmd);
    } else if (sendReconnectsArca) {
      completeMenuSelection(cmd);
      holdCommandForArca();
    } else if (sendBlockedOffline) {
      completeMenuSelection(cmd);
      toast.error(offlineSendReason);
    } else {
      // Execute immediately — no argument needed.
      // /compact clears its draft only after the busy guard accepts it.
      if (cmd !== "/compact") setValue("");
      setCommandError(null);
      executeSlashCommand(cmd, "");
    }
  };

  const skillLabels = useMemo(() => skillDisplayNames(skills, skillPrefix), [skills, skillPrefix]);
  const selectedAgent = agents?.find((agent) => agent.id === boundAgentId);
  const registryEnabled =
    composerServerInfo !== "loading" && !!composerServerInfo.enabled_connections?.includes("mcp");
  const hasRegistryServers =
    registryEnabled &&
    (selectedAgent?.mcp_servers ?? []).some((server) => server.transport === "registry");
  // Load account state only while `/mcp` shows registry rows.
  const registryCatalog = useMcpRegistryCatalog(mcpPanelRequested && hasRegistryServers);
  const registrySignIn = useRegistrySignIn(registryCatalog.refresh);
  const { signIn: signInToRegistryService, clearError: clearRegistrySignInError } = registrySignIn;
  const onMcpSignIn = useCallback(
    (name: string) => {
      const service = registryCatalog.services.find((s) => s.id === name);
      if (service) void signInToRegistryService(service);
    },
    [registryCatalog.services, signInToRegistryService],
  );
  // Both can be true at once (an unreachable host and an unreadable catalog).
  const mcpServersStatus =
    [
      hostMcpStatus,
      hasRegistryServers && registryCatalog.error
        ? "Couldn’t check MCP service connections."
        : undefined,
      sessionHarness === "claude-sdk"
        ? liveMcpStatusNote(liveMcpQuery.data, liveMcpQuery.isError)
        : undefined,
    ]
      .filter(Boolean)
      .join(" ") || undefined;
  const mcpServers = useMemo(() => {
    const liveByName = new Map((liveMcp ?? []).map((server) => [server.name, server]));
    const takeLive = (liveName: string) => {
      const live = liveByName.get(liveName);
      // An answer that omits a server means the session did not load it.
      if (live === undefined) return liveMcp ? { live: { status: "not-loaded" } } : {};
      liveByName.delete(liveName);
      return liveMcpRowFields(live);
    };
    // Keyed by harness identity: two plugins can each ship a server with one name.
    const rows = new Map<string, McpServerRow>(
      (hostMcpQuery.data ?? []).filter(isSessionHostServer).map((server) => [
        `host:${liveMcpNameForHostServer(server)}`,
        {
          key: `host:${liveMcpNameForHostServer(server)}`,
          name: server.name,
          description:
            [server.plugin && `${server.plugin} plugin`, server.url_host]
              .filter(Boolean)
              .join(" · ") || undefined,
          connection:
            server.auth_status === "connected"
              ? "connected"
              : server.auth_status === "sign_in_required"
                ? "sign-in-required"
                : undefined,
          // No URL means the state is still worth showing, with nothing to click.
          // The scheme is enforced host-side and again at the frame decoder; this
          // is the last gate before it becomes an href.
          signIn: HOST_SIGN_IN_URL_RE.test(server.sign_in_url ?? "")
            ? { kind: "url", url: server.sign_in_url! }
            : undefined,
          ...takeLive(liveMcpNameForHostServer(server)),
        },
      ]),
    );
    // The CLI also loads servers the host inventory doesn't list, e.g. project ones.
    // Wait for the inventory, or its servers would flash up here before merging.
    if (!hostMcpQuery.isLoading) {
      for (const live of liveByName.values()) {
        const key = `live:${live.name}`;
        rows.set(key, { key, name: live.name, ...liveMcpRowFields(live) });
      }
    }
    const catalogLoaded = !registryCatalog.loading && !registryCatalog.error;
    for (const server of selectedAgent?.mcp_servers ?? []) {
      // A shared name is not a shared endpoint, so an agent server claims none of
      // the host's account state: its Sign in could point at the wrong service.
      const hostKeys = [...rows.entries()]
        .filter(([key, row]) => key.startsWith("host:") && row.name === server.name)
        .map(([key]) => key);
      const row: McpServerRow = {
        key: hostKeys[0] ?? `agent:${server.name}`,
        name: server.name,
        description:
          server.description ?? (hostKeys[0] ? rows.get(hostKeys[0])?.description : undefined),
      };
      // Only a read from this open: a stale row would offer a needless popup.
      if (hasRegistryServers && server.transport === "registry" && catalogLoaded) {
        const service = registryCatalog.services.find((s) => s.id === server.name);
        if (service) {
          row.description = service.description || row.description;
          const unavailable =
            service.status === "unavailable" || (service.auth === "env" && !service.connected);
          row.connection = unavailable
            ? "unavailable"
            : service.connected
              ? "connected"
              : "sign-in-required";
          if (row.connection === "sign-in-required") {
            // A token or workspace URL has to be typed, which the panel has no room for.
            row.signIn =
              service.auth === "bearer" || service.auth === "databricks"
                ? { kind: "settings", href: "/settings/mcp" }
                : { kind: "inline" };
          }
        } else {
          row.connection = "unavailable";
        }
      }
      // Take the first host row's place and drop the rest, as the agent's server wins.
      for (const key of hostKeys.slice(1)) rows.delete(key);
      rows.set(row.key!, row);
    }
    return [...rows.values()];
  }, [
    hasRegistryServers,
    isSessionHostServer,
    hostMcpQuery.data,
    hostMcpQuery.isLoading,
    registryCatalog.error,
    registryCatalog.loading,
    registryCatalog.services,
    selectedAgent?.mcp_servers,
    liveMcp,
  ]);

  const slashCompletionCommands = mcpPanelRequested
    ? { "/mcp": BUILTIN_SLASH_COMMANDS["/mcp"]! }
    : slashCommands;

  // Complete the token at the caret; inline suggestions only insert skills.
  const slashCompletion = useSlashCompletion({
    text: value,
    commands: slashCompletionCommands,
    skills: skillCommands,
    builtinNames: goalBuiltinNames,
    agentCommandNames: mcpPanelRequested ? undefined : agentCommandNames,
    labels: skillLabels,
    textareaRef,
    prefix: skillPrefix,
    status: skillsStatus,
    mobile: isMobile,
    mobileEnterCompletes: false,
    escapeClearsOnlyWithContent: true,
    allowOpen: inputFocused && draft.quotes.length === 0 && files.length === 0,
    onSelect: applyMenuSelection,
    onTabComplete: completeMenuSelection,
    clearText: () => setValue(""),
  });
  const showMcpServers = mcpPanelRequested && !slashCompletion.inline;
  // Clear on both edges: a popup that rejects after the panel closes would
  // otherwise greet the next open with a stale message.
  const { clearError: clearLiveMcpReconnectError } = liveMcpReconnect;
  useEffect(() => {
    clearRegistrySignInError();
    clearLiveMcpReconnectError();
  }, [showMcpServers, clearRegistrySignInError, clearLiveMcpReconnectError]);

  // Mobile reserves the overlay height in the transcript's trailing padding.
  const composerFormRef = useRef<HTMLFormElement>(null);
  // Whether an input method is composing in the composer, for its popover's Escape.
  const formComposingRef = useRef(false);
  const measureComposerOverlayRef = useRef<(() => boolean) | null>(null);
  // Auto-grow the textarea from 1 row up to 10 rows, then let it scroll.
  // The onGrowth pin re-locks the transcript bottom in the same task as the
  // height change, before any paint — see the prop doc on ComposerProps.
  const onGrowthRef = useRef(onViewportShrinkPinScroll);
  useLayoutEffect(() => {
    onGrowthRef.current = onViewportShrinkPinScroll;
  });
  useLayoutEffect(() => {
    if (!isMobile) return;
    const form = composerFormRef.current;
    const surface = form?.closest<HTMLElement>("[data-chat-surface]");
    if (!form || !surface) return;
    let previousHeight = -1;
    const measure = () => {
      const height = form.getBoundingClientRect().height;
      if (height === previousHeight) return false;
      previousHeight = height;
      surface.style.setProperty("--session-composer-height", `${height}px`);
      return true;
    };
    measure();
    measureComposerOverlayRef.current = measure;
    const observer = new ResizeObserver(() => {
      if (measure()) onGrowthRef.current?.();
    });
    observer.observe(form);
    return () => {
      observer.disconnect();
      measureComposerOverlayRef.current = null;
      surface.style.removeProperty("--session-composer-height");
    };
    // Showing over a full screen space moves the form to a new node; measure that one.
  }, [isMobile, portalTarget]);
  // The hook measures on every keystroke, but growth only changes at line
  // wraps: skip the spacer re-measure and transcript pin while the box rests
  // at an unchanged height.
  const lastGrowthPxRef = useRef<number | null>(null);
  const onGrowth = useCallback((px: number) => {
    if (lastGrowthPxRef.current === px) return;
    lastGrowthPxRef.current = px;
    measureComposerOverlayRef.current?.();
    onGrowthRef.current?.();
  }, []);
  useAutoGrowTextarea(tailTextareaRef, draft.text, draft.quotes.length ? Infinity : 10, onGrowth);

  // Scope recall to the active conversation so ArrowUp surfaces only this
  // chat's prompts, not the last thing typed in any other chat.
  const { appendEntry, recallPrevious, recallNext, resetCursor } = usePromptHistory(conversationId);
  // Allow continued navigation through recalled entries with quote cards.
  // User edits and quote changes leave recall mode.
  const recallingRef = useRef(false);
  // An edit put back after its request failed, retracted if Claude Code applies it anyway.
  const restoredQueuedEditRef = useRef<{
    pendingId: string;
    text: string;
    uncertain: boolean;
  } | null>(null);
  // Sessions whose runner predates queued edits, so Up browses history there.
  const queuedEditUnsupportedRef = useRef(new Set<string>());
  useEffect(() => {
    editingQueuedIdRef.current = null;
    restoredQueuedEditRef.current = null;
  }, [conversationId]);
  const queuedInputEdits = useChatStore((s) => s.queuedInputEdits);
  useEffect(() => {
    const restored = restoredQueuedEditRef.current;
    if (restored === null) return;
    if (!queuedEditConfirmed({ queuedInputEdits }, restored.pendingId, restored.text)) return;
    restoredQueuedEditRef.current = null;
    if (valueRef.current !== restored.text || queuedEditHasContextRef.current) return;
    replaceText("");
    toast.success("Claude Code applied your edit.");
  }, [queuedInputEdits, replaceText]);

  // Replace the draft with a message brought back for editing, and focus it.
  // Files recovered from history are validated; queued drafts were checked when added.
  const loadIntoComposer = (
    loadedFiles: File[],
    {
      source,
      recallFileMentions = false,
      validateFiles = false,
    }: {
      source: {
        text: string;
        files?: readonly File[];
        composerParts?: readonly ComposerDraftPart[];
        replyDraft?: StoredReplyDraft;
      };
      recallFileMentions?: boolean;
      validateFiles?: boolean;
    },
  ) => {
    const recalled = recallDraftRecord(source, { recallFileMentions });
    replaceText(recalled.text, recalled.replyDraft);
    dirtyRef.current = true;
    resetCursor();
    recallingRef.current = false;
    textareaRef.current = tailTextareaRef.current;
    resetMentions(recalled.mentions);
    if (validateFiles) replaceFiles(loadedFiles);
    else restoreFiles(loadedFiles);
    textareaRef.current?.focus();
  };
  const { editMessage: editSentMessage, confirmDialog: replaceDraftDialog } = useEditSentMessage({
    target: conversationId,
    // An edited message may land wherever the user could type it.
    canAccept: () => !inputDisabled,
    hasDraft: () => hasDraft,
    loadText: (text: string, message?: SentMessage) => {
      setCommandError(null);
      dismissMention();
      loadIntoComposer([], {
        source: message?.viewingSource ?? { text },
        recallFileMentions: true,
        validateFiles: true,
      });
    },
    focusComposer: () => textareaRef.current?.focus(),
  });

  const replyQuoteInsertedRef = useRef(false);
  // Set when an empty composer is stuffed with a block awaiting the same-commit
  // submit() the layout effect below runs.
  const pendingSendTextRef = useRef(false);
  // A quote a space queued while this composer couldn't take one (its draft still
  // restoring, a Quick Answer open, the host unreachable) is tried again once it can.
  const canTakeQuoteNow = settledConversationId === conversationId && !inputDisabled;
  useEffect(() => {
    if (canTakeQuoteNow) retrySpaceComposerQuotes();
  }, [canTakeQuoteNow]);
  // Shown in a full screen space's popover (by Reply or its draft badge), it takes focus; not on
  // phones, where that would raise the keyboard.
  useEffect(() => {
    if (portalTarget === null || isMobileRef.current) return;
    textareaRef.current?.focus({ preventScroll: true });
  }, [portalTarget]);
  useImperativeHandle(ref, () => ({
    focus() {
      if (isMobileRef.current || composerLockedByBtw) return;
      textareaRef.current?.focus({ preventScroll: true });
    },
    canTakeQuote() {
      // The saved draft must be restored first, or it would replace the quote.
      return settledConversationId === conversationId && !composerLockedByBtw;
    },
    appendReplyQuote(text) {
      const blocked = disabled || isReadOnly;
      if (blocked || composerLockedByBtw || !text.trim()) return false;
      appendQuote(text);
      textareaRef.current = tailTextareaRef.current;
      dirtyRef.current = true;
      replyQuoteInsertedRef.current = true;
      setCommandError(null);
      dismissMention();
      resetCursor();
      recallingRef.current = false;
      return true;
    },
    editSentMessage(message) {
      editSentMessage(message);
    },
    startSideChat(selectedText) {
      // Quote in the visible side chat, or open a pending tab immediately.
      // A pending tab creates its fork only when the user sends.
      const sourceId = useChatStore.getState().conversationId;
      if (disabled || isReadOnly || unreachable || sourceId === null || !selectedText.trim()) {
        return false;
      }
      const store = useChatStore.getState();
      const target = store.sideChatSelectionTarget;
      if (target?.parentId === sourceId) {
        store.updateSideChatComposer(target.childId, (current) => ({
          ...current,
          ...appendReplyQuote(current, selectedText),
        }));
      } else {
        store.openSideChatWithDraft(newPendingSideChatId(), selectedText, sourceId);
      }
      return true;
    },
    sendText(text) {
      const trimmed = text.trim();
      if (!trimmed) return false;
      if (
        disabled ||
        isReadOnly ||
        unreachable ||
        composerLockedByBtw ||
        sendDisabledReason !== null ||
        hasPendingElicitation
      ) {
        return false;
      }
      if (!hasDraft) {
        // Route through the composer's own submit so slash commands, prompt
        // history, telemetry, and clearing behave exactly like an Enter send.
        replaceText(trimmed);
        pendingSendTextRef.current = true;
        return true;
      }
      // A draft in progress stays; the block goes out on its own through the
      // plaintext path.
      trackClick("chat.composer.send", "button");
      appendEntry(trimmed);
      onSend(trimmed);
      return true;
    },
  }));

  // Apply the caret after the updated draft has rendered and auto-grown.
  useLayoutEffect(() => {
    if (!replyQuoteInsertedRef.current) return;
    replyQuoteInsertedRef.current = false;
    const textarea = tailTextareaRef.current;
    if (!textarea) return;
    // Under the new card, set before focus, or the editor would take focus at its start.
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    if (!isMobileRef.current) textarea.focus({ preventScroll: true });
    if (!isComposerTextarea(textarea)) textarea.revealCaret();
    const inputArea = composerTargetElement(textarea).closest("[data-composer-input-area]");
    if (inputArea) inputArea.scrollTop = inputArea.scrollHeight;
    onGrowthRef.current?.();
  });

  // Submit a block stuffed into the empty composer in the same commit, before
  // paint, so it goes through the normal send path (see sendText).
  useLayoutEffect(() => {
    if (!pendingSendTextRef.current) return;
    pendingSendTextRef.current = false;
    submit();
  });

  useLayoutEffect(() => {
    const pending = pendingCaretRef.current;
    if (!pending) return;
    pendingCaretRef.current = null;
    const field = pending.fieldId === null ? tailTextareaRef.current : textareaRef.current;
    field?.setSelectionRange(pending.caret, pending.caret);
  });

  const activeField = () => (activeTextId === null ? tailTextareaRef.current : textareaRef.current);
  /** Commit an edit the DOM could not take: splice state, restore caret. */
  const commitFieldEdit = (
    fieldId: string | null,
    outcome: { applied: boolean; text: string; caret: number },
  ) => {
    if (outcome.applied) return;
    editText(fieldId, outcome.text);
    pendingCaretRef.current = { fieldId, caret: outcome.caret };
  };

  const rememberCommentTarget = useCommentInput(conversationId, null, (text, incoming) => {
    const field = activeField();
    if (!canTakeQuoteNow || !field?.isConnected || dictating) return false;
    const info = serverInfo === "loading" ? null : serverInfo;
    const { errors } = validateAttachments(
      incoming,
      info?.filesystem_attachments,
      info?.attachment_limits,
    );
    if (errors.length) return false;

    // CodeMirror holds the entire document, including quote cards. Insert at
    // the live selection's end without consuming the selected text.
    const original = field.value;
    const at = focusedFieldRef.current ? field.selectionEnd : original.length;
    const before = original.slice(0, at);
    const after = original.slice(at);
    let block = before && !before.endsWith("\n") ? "\n\n" + text : text;
    if (incoming.length) {
      assignLabels(incoming, files);
      block += tokenInsertion(block, block.length, block.length, incoming).insert;
    }
    if (after && !after.startsWith("\n")) block += "\n\n";
    const outcome = applyFieldEdit(
      isMobile && isComposerTextarea(field) ? null : field,
      original,
      { start: at, end: at },
      block,
    );
    if (outcome.text === original) return false;
    commitFieldEdit(activeTextId, outcome);
    if (incoming.length) restoreFiles([...files, ...incoming]);
    dirtyRef.current = true;
    return true;
  });

  // Files dropped anywhere in the chat column attach here, not just on the
  // composer box. Scoped to the column so the sidebar and workspace rail keep
  // their own drag behavior; with no such ancestor the card is the target.
  const composerCardRef = useRef<HTMLDivElement | null>(null);
  const [dropTarget, setDropTarget] = useState<HTMLElement | null>(null);
  const bindComposerCard = useCallback((el: HTMLDivElement | null) => {
    composerCardRef.current = el;
    setDropTarget(el?.closest<HTMLElement>("[data-chat-surface]") ?? el);
  }, []);
  const isDragActive = useFileDropTarget(dropTarget, addFiles);

  const promptSnippets = usePromptSnippets();
  const [promptSnippetsOpen, setPromptSnippetsOpen] = useState(false);
  const savedSnippetSelectionRef = useRef<{ start: number; end: number } | null>(null);

  const openPromptSnippetsPicker = () => {
    if (disabled || isReadOnly || composerLockedByBtw) return;
    const target = activeField();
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
    if (disabled || isReadOnly || composerLockedByBtw) return;
    const target = activeField();
    const liveText =
      target?.isConnected && (replyDocument !== null || activeTextId === null)
        ? target.value
        : (replyDocument ?? value);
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
      if (!isMobileRef.current && !isComposerTargetFocused(target)) {
        target.focus({ preventScroll: true });
      }
      if (!isComposerTextarea(target) || document.activeElement === target) {
        applied = insertComposerText(target, snippet.content, start, end, { separateUndo: true });
        if (applied && !isMobileRef.current) {
          target.focus();
        }
      }
    }
    if (!applied) {
      commitFieldEdit(activeTextId, {
        applied: false,
        text: liveText.slice(0, start) + normalizedContent + liveText.slice(end),
        caret,
      });
      if (!isMobileRef.current) {
        requestAnimationFrame(() => activeField()?.focus());
      }
    }
    dirtyRef.current = true;
    if (!isMobileRef.current) {
      focusedFieldRef.current = true;
    }
    setCommandError(null);
  };

  usePromptSnippetHotkeys({
    enabled: !disabled && !isReadOnly && !composerLockedByBtw,
    pickerOpen: promptSnippetsOpen,
    snippets: promptSnippets,
    containerRef: composerCardRef,
    paletteSourceId: composerSessionId
      ? `chat-prompt-snippets:${composerSessionId}`
      : "chat-prompt-snippets",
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

  // Fork mod: a removed attachment takes its composer tokens with it; the
  // hook then drops the file, clears the notice and marks the draft dirty.
  const removeFile = (index: number) => {
    for (const edit of removeFileTokens(draft, index, files)) editText(edit.fieldId, edit.text);
    removeAttachment(index);
  };

  const clearComposerAfterSend = (resetNativeInputSession: boolean) => {
    const textarea = textareaRef.current;
    if (resetNativeInputSession && textarea !== null) {
      // End the emptied text-input session so native keyboards drop predictions.
      textarea.focus({ preventScroll: true });
      if (isComposerTextarea(textarea)) textarea.value = "";
      textarea.setSelectionRange(0, 0);
      textarea.blur();
    } else if (textarea !== null && isComposerTargetFocused(textarea)) {
      tailTextareaRef.current?.focus({ preventScroll: true });
    }
    replaceText("");
    textareaRef.current = tailTextareaRef.current;
  };

  const openPendingSideChat = (sourceId: string) => {
    const store = useChatStore.getState();
    const pendingId = newPendingSideChatId();
    store.requestSideChatFocus(pendingId);
    store.openSideChatWithDraft(pendingId, "", sourceId);
  };

  const submit = ({
    resetNativeInputSession = false,
    queue = false,
  }: { resetNativeInputSession?: boolean } & ComposerSendOptions = {}) => {
    // The /btw overlay locks the composer — never send while it's open.
    if (composerLockedByBtw) return;
    const trimmed = fullText.trim();
    // Allow send if there's text, attached files, OR "@"-tagged paths.
    if (
      (!trimmed && files.length === 0 && !hasMentions && localReviewComments.length === 0) ||
      disabled ||
      sendDisabledReason !== null ||
      hasPendingElicitation
    )
      return;
    // Offline drafting: Enter and Mod+Enter land here too, so nothing sends until reconnect.
    if (sendBlockedOffline) {
      toast.error(offlineSendReason);
      return;
    }
    if (highlight.refusal !== null) {
      setCommandError(highlight.refusal);
      return;
    }

    const skill =
      onSendSlashCommand &&
      (mcpPanelRequested || !matchesAdvertisedAgentCommand(trimmed, agentCommandNames))
        ? matchSlashCommandInvocation(trimmed, skillCommandNames)
        : null;
    const parts = trimmed.split(/\s+/);
    const cmd = parts[0].toLowerCase();
    const opensGenericSideChat =
      cmd === "/side" &&
      !usesNativeSideChatFork(sessionHarness) &&
      !carriesMessageContext(draft, files, sendContext) &&
      (skill === null || skill.command === parts[0]);
    if (
      opensGenericSideChat &&
      pendingSideChatSessionsRef.current.has(useChatStore.getState().conversationId ?? "")
    )
      return;

    // A restored edit may have been consumed while its request was unanswered.
    const restoredQueuedEdit = restoredQueuedEditRef.current;
    if (
      restoredQueuedEdit?.uncertain &&
      (!isClaudeQueueEditText(trimmed) ||
        !useChatStore
          .getState()
          .pendingUserMessages.some((message) =>
            isPendingInput(message, restoredQueuedEdit.pendingId),
          ))
    ) {
      setCommandError(
        "This edit may already have been applied. Check the conversation before sending it again.",
      );
      return;
    }
    // Commands run as usual, and text for a message Claude has taken sends anew.
    const editingQueuedId = restoredQueuedEdit?.uncertain
      ? restoredQueuedEdit.pendingId
      : editingQueuedIdRef.current;
    editingQueuedIdRef.current = null;
    restoredQueuedEditRef.current = null;
    const queuedEditId =
      editingQueuedId !== null &&
      isClaudeQueueEditText(trimmed) &&
      useChatStore.getState().pendingUserMessages.some((m) => isPendingInput(m, editingQueuedId))
        ? editingQueuedId
        : null;
    if (queuedEditId !== null && queuedEditHasContextRef.current) {
      editingQueuedIdRef.current = queuedEditId;
      setCommandError(
        "A queued message can only be edited as text. Remove the attachments, mentions and quotes, or clear the composer to send a new message.",
      );
      return;
    }

    // A send is actually happening: report it for both pointer clicks (which
    // reach here via the form submit) and Enter-key sends. Placed after the
    // guard so guarded no-ops don't emit, matching the disabled Send button.
    trackClick("chat.composer.send", "button");

    if (queuedEditId !== null) {
      const edited = fullText.trimEnd();
      const editedIn = conversationId;
      appendEntry(edited);
      dirtyRef.current = true;
      setValue("");
      setCommandError(null);
      void editQueuedMessage(queuedEditId, edited).catch((error: unknown) => {
        const refusal = error instanceof ApiError && error.code !== null;
        // Restore the edit to resend it, unless the user has moved on.
        const restored =
          useChatStore.getState().conversationId === editedIn &&
          !valueRef.current &&
          !tailTextareaRef.current?.value &&
          !queuedEditHasContextRef.current;
        const unsupported = refusal && error.code === "runner_capability_mismatch";
        const uncertain =
          (restoredQueuedEdit?.pendingId === queuedEditId && restoredQueuedEdit.uncertain) ||
          !refusal ||
          (error.status >= 500 && !unsupported);
        if (unsupported && editedIn) queuedEditUnsupportedRef.current.add(editedIn);
        const reason = refusal ? error.message : "Couldn't edit the queued message.";
        toast.error(restored ? `${reason} Your edit is back in the composer.` : reason);
        if (!restored) return;
        replaceText(edited);
        restoredQueuedEditRef.current = {
          pendingId: queuedEditId,
          text: edited,
          uncertain,
        };
        // Enter retries the edit only after a failure that may pass.
        if (!refusal || (error.status >= 500 && !unsupported)) {
          editingQueuedIdRef.current = queuedEditId;
        }
      });
      return;
    }

    // Trailing optionals stay OMITTED, not `undefined`: callers and tests read arity.
    const sendWithParts = (
      text: string,
      sendFiles?: File[],
      replyDraft?: StoredReplyDraft,
      messageParts?: ComposerDraftPart[],
    ) => {
      if (messageParts) onSend(text, sendFiles, replyDraft, messageParts);
      else if (replyDraft) onSend(text, sendFiles, replyDraft);
      else onSend(text, sendFiles);
    };

    // Generic `/side <question>` forks server-side on the source's host and seeds the child's
    // composer (not sent) so it isn't fired at a still-launching runner; Codex forks natively.
    const openGenericSideChat = (question: string) => {
      const sourceId = useChatStore.getState().conversationId;
      if (sourceId === null || pendingSideChatSessionsRef.current.has(sourceId)) return;
      pendingSideChatSessionsRef.current.add(sourceId);
      setCommandError(null);
      createSideChat(sourceId)
        .then(
          ({ childSessionId }) => {
            // Clear the composer only once the side chat exists, so a failed
            // create keeps the user's typed question instead of dropping it.
            dirtyRef.current = true;
            setValue("");
            useChatStore.getState().openSideChatWithDraft(childSessionId, question, sourceId);
          },
          // Surface the failure as a toast, not an inline composer error; the
          // composer text is left intact for a retry.
          () => toast.error("Couldn't start a side chat for this session."),
        )
        .finally(() => {
          pendingSideChatSessionsRef.current.delete(sourceId);
        });
    };

    // Slash command path: text that reads as "/name ..." (not a file path) or
    // invokes a known catalog skill by its full name, with no attachments.
    // Built-ins run locally; anything unhandled falls through to plaintext.
    let goalMessage: string | null = null;
    if (
      (skill !== null || isSlashCommandText(trimmed)) &&
      !carriesMessageContext(draft, files, sendContext)
    ) {
      const arg = parts[1] ?? "";
      const sendSkill = (match: { command: string; args: string }) => {
        appendEntry(trimmed);
        onSendSlashCommand?.(match.command.slice(1), match.args);
        dirtyRef.current = true;
        setValue("");
        setCommandError(null);
      };
      // Commands that run here or as a `slash_command` event can't wait in the queue for
      // the host; plain slash text below still goes through `onSend`, which queues it.
      const runCommand = (run: () => void) => {
        if (sendReconnectsArca) holdCommandForArca();
        else run();
      };
      // A multi-word catalog skill outranks a built-in that matches only its
      // first word: "/Help Desk summarize" invokes the skill, not /help.
      if (skill !== null && skill.command !== parts[0]) {
        runCommand(() => sendSkill(skill));
        return;
      }
      if (cmd === "/goal" && showGoal && arg) {
        goalMessage = `/goal ${trimmed.slice(parts[0].length).trim()}`;
      }
      // Bare "/model" when the session has a switchable model (claude-native):
      // sent as plaintext it would open Claude's interactive selector inside the
      // vendor TUI, which the web UI can't render — the session just blocks. Open
      // the composer's config gear modal (which owns the Model dropdown) instead
      // and let the user choose there. "/model <name>" takes the builtin route
      // below to setModel — the same write the modal makes.
      //
      // Runner-backed catalogs (now including claude-native) can arrive after
      // bind. Until rows exist, fall through to the builtin "/model" handler,
      // which surfaces the current model as a read-only hint instead of opening
      // a model-less modal. ("/model <name>" still routes to setModel there.)
      const canOpenModelPicker = codexModelOptions.length > 0;
      if (cmd === "/model" && !arg && showModels && canOpenModelPicker) {
        runCommand(() => {
          dirtyRef.current = true;
          setValue("");
          setCommandError(null);
          openPicker("harness");
        });
        return;
      }
      // /btw is a built-in for menu/autocomplete purposes only — it is NOT
      // executed locally. It must reach the vendor TUI as plaintext so Claude
      // Code opens its side chat and the forwarder relays the answer to the
      // web overlay; fall through to the plaintext send path below.
      if (
        cmd !== "/btw" &&
        cmd !== "/side" &&
        !(cmd === "/goal" && arg) &&
        (cmd === "/loop"
          ? handlesLoopCommand(trimmed.slice(parts[0].length).trim())
          : cmd in offeredBuiltinCommands)
      ) {
        runCommand(() =>
          executeSlashCommand(
            cmd,
            cmd === "/compact" || cmd === "/loop" ? trimmed.slice(parts[0].length).trim() : arg,
          ),
        );
        return;
      }
      // A bare /side opens an empty draft tab; Codex's native fork needs the question first.
      const isBareSide = usesNativeSideChatFork(sessionHarness)
        ? trimmed === "/side"
        : opensGenericSideChat && parts.length === 1;
      if (isBareSide && showSide) {
        runCommand(() => {
          const sourceId = useChatStore.getState().conversationId;
          if (sourceId === null) return;
          dirtyRef.current = true;
          setValue("");
          setCommandError(null);
          openPendingSideChat(sourceId);
        });
        return;
      }
      // Codex questions fall through to its native fork; other harnesses fork server-side.
      if (opensGenericSideChat) {
        runCommand(() => openGenericSideChat(trimmed.slice(cmd.length).trim()));
        return;
      }
      // Known skill on an in-process session: send a `slash_command` event so
      // the server resolves it. Native-terminal sessions have no
      // `onSendSlashCommand`; their vendor TUI loads the skill from plaintext.
      if (skill !== null && !(cmd === "/goal" && showGoal)) {
        runCommand(() => sendSkill(skill));
        return;
      }
    }

    setCommandError(null);
    // Gate `[Viewing: ...]` on the built base payload's routing class (native `!`,
    // `/side`, `/btw`, `/goal`, `/compact`, `/clear`/`/new`, or a known slash
    // command/skill without context) and keep any choice carried by this draft.
    const hasContext = carriesMessageContext(draft, files, sendContext);
    const tagsSessions = sendContext.mentions.some((m) => m.marker.startsWith("[Session: "));
    const base = buildOutgoingMessage(
      draft,
      goalMessage ?? authoredOutgoingText(fullText, trimmed),
      { ...sendContext, viewingTarget: null },
      files,
    );
    const chat = useChatStore.getState();
    const viewingEligibilityContext = {
      harness: chat.sessionHarness,
      hasContext,
      isCompact: isCompactControl(chat.sessionHarness, base.text, base.sendFiles),
      knownCommands: slashCommandNames,
      anyCaseCommands: hasContext ? [] : anyCaseBuiltinNames,
      goalMatched: goalMessage !== null,
      skillMatched: skill !== null,
    };
    const viewingEligible = isViewingMarkerEligiblePayload(base, viewingEligibilityContext);
    const isCommand = isSlashCommandPayload(base, viewingEligibilityContext);
    const opensSideChat =
      usesNativeSideChatFork(chat.sessionHarness) &&
      isSideChatCommand(
        base.parts ? composerPartsToText(base.parts) : base.text,
        base.parts
          ? base.parts.some((part) => part.type === "attachment")
          : (base.sendFiles?.length ?? 0) > 0,
      );
    const deferViewingMarker =
      queue ||
      unreachable ||
      shouldQueueSend(
        chat.conversationId,
        chat.status,
        chat.sessionStatus,
        chat.queuedMessages,
        readAlwaysSteer() && !queue,
        opensSideChat,
        holdsInitialDraft(chat),
      );
    const viewingDismissed = viewingEligible
      ? (queuedViewingDismissed.current ??
        restoredViewingDismissal(
          chat.restoredSendDraft,
          conversationId,
          base.text,
          base.sendFiles,
          base.replyDraft,
        ) ??
        !viewing.included)
      : undefined;
    const immediate =
      !deferViewingMarker && viewingEligible && !viewingDismissed && viewing.target
        ? applyViewingMarkerToOutgoing(base, viewing.target, { tagsSessions }).outgoing
        : base;
    beginPendingViewingSubmission({
      base,
      tagsSessions,
      viewingEligible,
      viewingDismissed,
      isCommand,
      draftSubmission: conversationId ? sessionDraftSubmission(conversationId) : undefined,
    });
    // Sending while a prior response is streaming is fine — the
    // server queues the message and delivers it to the running task
    // (or starts a fresh one once the current drains). Escape still
    // interrupts.
    if (trimmed) appendEntry(fullText, storedReplyDraft);
    let claimed: boolean;
    try {
      if (queue) {
        onSend(base.text, base.sendFiles, base.replyDraft, base.parts, { queue });
      } else {
        sendWithParts(immediate.text, immediate.sendFiles, immediate.replyDraft, immediate.parts);
      }
    } finally {
      ({ claimed } = finishPendingViewingSubmission());
    }
    if (goalMessage) refreshGoalAfterActivity();
    dirtyRef.current = !claimed;
    clearComposerAfterSend(resetNativeInputSession);
    resetMentions();
    clearAttachments();
    // Clear unclaimed text, attachments and comments in the same layout write.
    // A separate comment update would publish the old text before that write.
    setSubmittedReviewComments(reviewComments);
    setMention(null);
  };

  // The workflow dialogs send straight to the chat and leave the draft alone.
  const sendWorkflowMessage = (message: string) => {
    const skill =
      onSendSlashCommand && !matchesAdvertisedAgentCommand(message, agentCommandNames)
        ? matchSlashCommandInvocation(message, skillCommandNames)
        : null;
    setCommandError(null);
    appendEntry(message);
    if (skill !== null) onSendSlashCommand?.(skill.command.slice(1), skill.args);
    else runCommandSend(() => onSend(message));
  };
  const runWorkflow = (request: WorkflowRequest) =>
    sendWorkflowMessage(
      request.savedWorkflow
        ? savedWorkflowMessage(
            skillPrefix,
            request.savedWorkflow,
            request.description,
            request.reviewPlanFirst,
          )
        : workflowMessage(skillPrefix, request.description, request.reviewPlanFirst),
    );
  const saveWorkflow = (name: string) =>
    sendWorkflowMessage(saveWorkflowMessage(skillPrefix, name));
  // Why a message from a dialog or the Tasks tab can't go out now, if it can't.
  const blockedReasonFor = (action: string) =>
    composerLockedByBtw
      ? "Close the side question first."
      : hasPendingElicitation
        ? "Answer the agent's question first."
        : unreachable
          ? `The session is offline. Reconnect it to ${action}.`
          : (sendDisabledReason ??
            (disabled ? "This session can't take messages right now." : null));
  const workflowBlockedReason = blockedReasonFor("run a workflow");
  taskActionRef.current = (action, taskName) => {
    const reason = blockedReasonFor(
      action === "recheck"
        ? "recheck the task"
        : `${action === "proceed" ? "continue" : action} the task`,
    );
    if (reason) toast.error(reason);
    else sendWorkflowMessage(taskActionMessage(action, taskName));
  };
  receiptRef.current = async (message, stableId) => {
    const reason = blockedReasonFor("continue the plan");
    if (reason) toast.error(reason);
    if (reason || !composerSessionId || !boundAgentId || isReadOnly) return false;
    return useChatStore.getState().send(message, boundAgentId, undefined, {
      pinnedConversationId: composerSessionId,
      stableId,
      external: true,
      onError: (error) => toast.error(error),
    });
  };
  continuePlanRef.current = (planName) => {
    const reason = blockedReasonFor("continue the plan");
    if (reason) toast.error(reason);
    else sendWorkflowMessage(continuePlanMessage(planName));
  };
  stopRef.current = () => {
    const reason = blockedReasonFor("stop the workflow");
    if (reason) toast.error(reason);
    else if (conversationId) {
      const sessionId = conversationId;
      const message = stopPlanMessage(null);
      appendEntry(message);
      // Stop must reach the coordinator even while ordinary follow-ups are queued.
      void trackPlanStop(sessionId, async () => {
        try {
          const result = await sendUserMessage(sessionId, message);
          if (!result.denied) return result;
          toast.error("A policy blocked the message.");
        } catch (error) {
          toast.error(error instanceof Error ? error.message : "Couldn't reach the session.");
        }
        return null;
      });
    }
  };

  const handleSubmit = (e: FormEvent) => {
    if (e.target !== e.currentTarget) return;
    e.preventDefault();
    if (showInterruptButton) {
      onStop();
      return;
    }
    submit({ resetNativeInputSession: true });
  };

  const restoreRecalledText = (
    text: string,
    replyDraft?: StoredReplyDraft,
    source: Partial<Parameters<typeof restoreRecordDraft>[0]> = {},
  ) => {
    const recalled = recallComposerDraft(text, replyDraft, source);
    replaceText(recalled.text, recalled.replyDraft);
    textareaRef.current = tailTextareaRef.current;
    resetMentions({ files: [], sessions: recalled.sessions });
  };

  const applyRecall = (
    ta: ComposerTextTarget,
    recalled: ComposerDraft,
    // A queued row keeps its parts; a prompt-history entry has none.
    parts: readonly ComposerDraftPart[] = [],
    sourceFiles: readonly File[] = [],
  ) => {
    recallingRef.current = true;
    restoreRecalledText(recalled.text, recalled.replyDraft, {
      ...recalled,
      composerParts: parts,
      files: [...sourceFiles],
    });
    dirtyRef.current = true;
    // Move the caret to the end after React applies the new value. Without
    // this, the browser leaves the caret at its previous index, which can
    // land mid-word and feels broken.
    queueMicrotask(() => {
      const target = tailTextareaRef.current ?? ta;
      target.setSelectionRange(target.value.length, target.value.length);
    });
  };

  // An empty composer with no attachments or @-mentions; ↑ recalls from the queue here.
  const composerEmptyForRecall =
    fullText === "" && files.length === 0 && !hasMentions && localReviewComments.length === 0;
  // The queued row ↑ recalls: the queue tail, only while the composer takes input and
  // is empty and quote-free.
  const arrowUpRecallQueueId =
    !inputDisabled && composerEmptyForRecall && draft.quotes.length === 0
      ? composerQueuedMessages.at(-1)?.queueId
      : undefined;

  const handleKeyDown = (
    e: ComposerKeyboardEvent,
    {
      shouldSubmitFromKeyboard,
      shouldPreferSendOverCompletion,
      shouldSteerAllFromKeyboard,
    }: ComposerKeyIntent,
    // The authored field this textarea belongs to (null = the tail).
    fieldId: string | null = null,
  ) => {
    // A collapsed caret at a live token's edge deletes the token as a unit.
    // The file stays attached; its tile is then marked unreferenced.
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
        e.currentTarget.value,
        e.currentTarget.selectionStart ?? 0,
        e.key,
        filesRef.current,
      );
      if (outcome !== null) {
        e.preventDefault();
        commitFieldEdit(fieldId, outcome);
        dirtyRef.current = true;
        return;
      }
    }
    // Mod+Enter inverts Always steer mid-turn: with it on, the draft waits in the
    // queue; otherwise the draft joins the queue tail (or sends when idle) and the
    // whole queue is steered into the running turn.
    if (conversationId !== null && !hasPendingElicitation && shouldSteerAllFromKeyboard) {
      e.preventDefault();
      // An empty composer has nothing to queue, so it still steers the backlog.
      if (hasDraft && isWorking && readAlwaysSteer()) {
        if (!mentionListingPending) submit({ queue: true });
        return;
      }
      if (!mentionListingPending) submit();
      // While unreachable the queue waits for the host, so nothing is steered.
      if (!unreachable) steerAllQueuedMessages(conversationId);
      return;
    }
    // "@"-mention menu navigation (shared useMentionBrowser) — mutually
    // exclusive with the slash menu below (a mention token can't also read as a
    // "/"-command). Takes priority over history recall and submission.
    if (!shouldPreferSendOverCompletion && handleMentionKeyDown(e)) return;
    if (handleTokenBackspace(e)) return;

    // Slash-completion menu keys (shared useSlashCompletion) — dismiss,
    // navigate, or complete; takes priority over history recall and
    // submission.
    if (slashCompletion.handleKey(e, { shouldPreferSendOverCompletion })) return;

    if (!slashCompletion.open && isPermissionModeCycleKey(e) && cyclePermissionMode()) {
      e.preventDefault();
      return;
    }

    // Mobile Enter behavior takes precedence over this desktop preference:
    // software-keyboard Enter inserts a newline and Send remains an explicit tap.
    if (shouldSubmitFromKeyboard) {
      e.preventDefault();
      // The mention menu is briefly closed while its listing loads (see
      // ``mentionListingPending``); swallow Enter so the in-progress "@dir/"
      // token isn't sent as a chat message. The menu reopens when entries land.
      if (mentionListingPending) return;
      submit();
      return;
    }
    // Esc closes slash-command output before it can reach the turn.
    if (e.key === "Escape" && commandError !== null) {
      e.preventDefault();
      setCommandError(null);
      return;
    }
    // Esc dismisses the /btw sidechat overlay if open
    if (e.key === "Escape" && btwSidechat) {
      e.preventDefault();
      dismissBtwSidechat();
      return;
    }
    // Over a full screen space, Esc closes the composer's popover; the draft stays.
    if (e.key === "Escape" && onEscape) {
      e.preventDefault();
      onEscape();
      return;
    }
    // Esc cancels an in-flight turn. When idle it's a no-op — clearing on
    // Esc destroys typed prompts with no undo (common muscle memory after
    // dismissing autocomplete suggestions).
    if (
      eventMatchesShortcutAction(e.nativeEvent, "stopResponse") &&
      canStopResponse({ working: isWorking, readOnly: isReadOnly })
    ) {
      e.preventDefault();
      onStop();
      return;
    }
    // ArrowUp/Down recall — only when the caret is already at the very
    // start (ArrowUp) or end (ArrowDown) of the text.  Checking for the
    // absence of "\n" before/after the cursor is not sufficient: long
    // single-line text that wraps visually contains no newlines, so that
    // check always fires and history recall intercepts cursor movement
    // within the wrapped line.  Gating on position 0 / length ensures the
    // browser gets to move the caret through wrapped lines first; only the
    // final ArrowUp-at-start / ArrowDown-at-end triggers recall.
    // The default bindings are unmodified arrows; Cmd/Ctrl/Alt+↑/↓ global
    // hotkeys therefore never match them and still fire mid-compose.
    const recallsPrevious = eventMatchesShortcutAction(e.nativeEvent, "recallPreviousPrompt");
    const recallsNext = eventMatchesShortcutAction(e.nativeEvent, "recallNextPrompt");
    if ((draft.quotes.length === 0 || recallingRef.current) && (recallsPrevious || recallsNext)) {
      const ta = e.currentTarget;
      // In the one document the caret's top is under any cards that open it.
      const top = replyDocument === null ? 0 : quoteTextStart(ta.value);
      if (recallsPrevious && ta.selectionStart === top) {
        // Empty-composer recall takes the last queued row before browsing history.
        if (composerEmptyForRecall) {
          const target = queuedMessages.findLast((m) => m.conversationId === conversationId);
          if (target !== undefined) {
            e.preventDefault();
            resetCursor();
            restoreFiles(target.files ?? []);
            dequeueMessage(target.queueId);
            applyRecall(ta, target, target.composerParts ?? [], target.files ?? []);
            queuedViewingDismissed.current = target.viewingDismissed;
            return;
          }
          // Like Claude Code's own Up, recall a message it has queued for editing.
          const queued =
            canEditQueuedInput &&
            conversationId &&
            !queuedEditUnsupportedRef.current.has(conversationId)
              ? editableQueuedInput(
                  useChatStore.getState().pendingUserMessages,
                  getCurrentAuthorId(),
                )
              : null;
          if (queued !== null) {
            e.preventDefault();
            resetCursor();
            applyRecall(ta, { text: queued.text });
            editingQueuedIdRef.current = queued.pendingId;
            return;
          }
        }
        const recalled = recallPrevious(fullText, storedReplyDraft);
        if (recalled !== null) {
          e.preventDefault();
          applyRecall(ta, recalled);
        }
      } else if (recallsNext && ta.selectionEnd === ta.value.length) {
        const recalled = recallNext();
        if (recalled !== null) {
          e.preventDefault();
          applyRecall(ta, recalled);
        }
      }
    }
  };

  const handleTextChange = (id: string | null, e: ComposerInputEvent) => {
    if (!writingDictationRef.current) voiceCleanup.invalidate("typing");
    const input = e.currentTarget;
    noteMentionTextChange(e);
    slashCompletion.onSelectionChange(input);
    // Any edit but dictation's own keeps the take from being discarded, even one undone by hand.
    if (voiceTakeRef.current && !writingDictationRef.current) voiceTakeRef.current.clean = false;
    if (replyDocument !== null) setReplyDocument(input.value);
    else editText(id, input.value);
    if (!input.value) {
      editingQueuedIdRef.current = null;
      restoredQueuedEditRef.current = null;
    }
    dirtyRef.current = true;
    if (commandError !== null) setCommandError(null);
    if (attachmentError !== null) clearError();
    // Sessions are taggable in every harness; files only in native ones.
    setMention(
      detectMentionAt(
        input.value,
        input.selectionStart ?? input.value.length,
        sessionEntries.map((session) => session.title),
      ),
    );
    recallingRef.current = false;
    resetCursor();
  };

  const handleTextFocus = (id: string | null, element: ComposerTextTarget) => {
    textareaRef.current = element;
    focusedFieldRef.current = true;
    rememberCommentTarget();
    focusText(id);
    dictation.noteFocus();
  };

  const focusToken = (index: number) => {
    const label = files[index] ? labelOf(files[index]!) : undefined;
    if (label) focusTokenInComposer(tokenText(label), tailTextareaRef.current, draft.quotes);
  };

  // One identity each for the memoized controls below, so a keystroke doesn't re-render them.
  const handleVoiceStart = useStableCallback(() => {
    voiceCleanup.begin();
    dictation.beginTake();
    const doc =
      replyDocument !== null && textareaRef.current && !isComposerTextarea(textareaRef.current)
        ? textareaRef.current.value
        : replyDocument;
    voiceTakeRef.current = doc === null ? null : { before: doc, last: doc, clean: true };
  });
  const handleVoiceDiscard = useStableCallback(() => {
    const take = voiceTakeRef.current;
    voiceTakeRef.current = null;
    // A take belongs to the engine it began on; after a switch the draft stays.
    if (replyDocument === null) {
      voiceCleanup.discard();
      return;
    }
    voiceCleanup.cancel();
    // Only a take nothing else edited goes back, so a quote or edit made in it stays.
    const untouched = take?.clean && textareaRef.current?.value === take.last;
    if (untouched && take.last !== take.before) setReplyDocument(take.before);
  });
  const handleListeningChange = useStableCallback((listening: boolean) => {
    setDictating(listening);
    // However a take ends, a partial it leaves is the user's text from now on.
    if (!listening) dictation.release();
    // A take leaves focus on the mic button, where the editor's undo and redo keys
    // don't reach; give it back to the editor once the take ends.
    const active = document.activeElement;
    const onOwnButton =
      active instanceof HTMLButtonElement && composerFormRef.current?.contains(active);
    if (!listening && replyDocument !== null && onOwnButton && !isMobileRef.current) {
      textareaRef.current?.focus({ preventScroll: true });
    }
  });
  const handleVoiceTranscript = useStableCallback((text: string) => {
    if (!voiceCleanup.canContinueTake()) return;
    // In the editor the partial goes first, so the final is inserted as one step.
    if (replyDocument !== null) dictation.replaceInterim("");
    dictation.appendFinal(text);
    dirtyRef.current = true;
    // Dictation is a user-driven edit — exit prompt-recall mode
    // so ArrowUp/ArrowDown don't clobber the dictated text.
    resetCursor();
    if (commandError !== null) setCommandError(null);
  });
  const handleVoiceInterim = useStableCallback((text: string) => {
    if (!voiceCleanup.canContinueTake()) return;
    dictation.replaceInterim(text);
    dirtyRef.current = true;
    resetCursor();
  });
  const handleVoiceReplaceTranscript = useStableCallback(
    (original: string, next: string, range?: { startIndex: number; endIndex: number }) => {
      if (!voiceCleanup.canReplaceSegment()) return;
      dictation.replaceTail(original, next, range);
    },
  );
  const openFilePicker = useStableCallback(() => fileInputRef.current?.click());
  const openGoalDialog = useStableCallback(() => setGoalDialogOpen(true));
  const togglePlanMode = useStableCallback(() => void toggleCodexPlanMode());
  const startSideChatIn = useStableCallback((sessionId: string) => {
    if (useChatStore.getState().conversationId !== sessionId) return;
    if (usesNativeSideChatFork(sessionHarness)) {
      // Codex forks in-process from a typed /side; prefill so
      // the user types the question.
      setValue(SIDE_CHAT_COMMAND_PREFIX);
      setCommandError(null);
      dirtyRef.current = true;
      tailTextareaRef.current?.focus();
      return;
    }
    const sourceId = useChatStore.getState().conversationId;
    if (sourceId === null) return;
    openPendingSideChat(sourceId);
  });
  // Bound to the session it was offered for, so a pick that lands after a switch does nothing.
  const startSideChat = useMemo(
    () => (composerSessionId ? () => startSideChatIn(composerSessionId) : undefined),
    [composerSessionId, startSideChatIn],
  );
  const runSavedWorkflow = useStableCallback((workflow: SavedWorkflow) =>
    openWorkflowDialog("", workflow),
  );
  const hostBadge = useMemo(
    () =>
      composerSessionId && (
        <HostBadge
          sessionId={composerSessionId}
          appearance={isMobile ? "header" : "composer"}
          readOnly={isReadOnly}
          onReconnect={onShowReconnectHelp}
          starting={sandboxStarting}
        />
      ),
    [composerSessionId, isMobile, isReadOnly, onShowReconnectHelp, sandboxStarting],
  );
  const renderHarnessIcon = useCallback(
    (icon: ReactNode) => (
      <SessionControlPortal
        sessionId={composerSessionId}
        slot="icon"
        inPlace={false}
        offered={composerSessionId !== null}
      >
        {icon}
      </SessionControlPortal>
    ),
    [composerSessionId],
  );

  const form = (
    <form
      ref={composerFormRef}
      onSubmit={handleSubmit}
      data-keyboard-open={keyboardOpen ? "true" : undefined}
      // Over a full screen space, Escape from any of the composer's own controls closes its
      // popover; the editor and the composer's menus take Escape first.
      onCompositionStart={() => {
        formComposingRef.current = true;
      }}
      onCompositionEnd={() => {
        formComposingRef.current = false;
      }}
      onKeyDown={
        onEscape
          ? (event) => {
              if (event.key !== "Escape" || event.defaultPrevented) return;
              // An Escape that cancels IME composition stays with the input method.
              if (isImeCompositionKeyEvent(event, formComposingRef.current)) return;
              if (
                !(event.target instanceof Node) ||
                !composerFormRef.current?.contains(event.target)
              )
                return;
              event.preventDefault();
              onEscape();
            }
          : undefined
      }
      className={cn(
        "chat-composer-form relative px-6 pb-[max(20px,env(safe-area-inset-bottom))]",
        isMobile &&
          (keyboardOpen
            ? "z-20 px-4 pb-1"
            : "z-20 px-4 pb-[max(16px,env(safe-area-inset-bottom))]"),
      )}
    >
      {replaceDraftDialog}
      {/* Hidden file input for the attach button */}
      <input
        ref={fileInputRef}
        type="file"
        multiple
        data-testid="composer-file-input"
        accept={fileAccept}
        className="hidden"
        onChange={(e) => {
          if (e.target.files) {
            addFiles(Array.from(e.target.files));
            // Reset so the same file can be re-selected.
            e.target.value = "";
          }
        }}
      />
      {/* Drop cue, spanning the chat column this composer belongs to. */}
      {isDragActive && dropTarget ? <FileDropOverlay container={dropTarget} /> : null}
      {/* The composer stack above the card: trays dock onto the inset
          workspace bar, so they share its column wrapper and its mx-3
          inset — a tray's negative-margin tuck only hides its square
          bottom corners when the surface below is at least as wide,
          otherwise page background shows and the tray floats detached. */}
      <div className={cn("mx-auto", COMPOSER_COLUMN_WIDTH)}>
        {/* Runaway-log warning tops the stack: above the transcript it would push
            the header clearance down into a blank band, and here the overlays
            anchored to this form (background-task pill) float above it. */}
        <RunnerLogRunawayBanner labels={runnerLogLabels} fallbackLabels={runnerLogFallbackLabels} />
        {/* Active Files place chip. */}
        {!isReadOnly && (
          <ComposerViewingChip
            target={viewing.target}
            included={viewing.included}
            onToggle={viewing.toggleIncluded}
          />
        )}
        {/* Design tool requests still on their way to this session. */}
        <DesignOutboxStrip conversationId={conversationId} widthClassName="mx-3 w-auto" />
        {/* Queued messages — peeks above the workspace bar like the
            sub-agent tray. Lists follow-ups held while the agent is busy;
            drains FIFO on idle. Scope to this conversation so a queue held
            elsewhere never leaks in. */}
        <QueuedMessagesStrip
          messages={composerQueuedMessages}
          arrowUpRecallQueueId={arrowUpRecallQueueId}
          onDelete={dequeueMessage}
          onEdit={(queueId) => {
            // Pull the queued message back into the composer for editing:
            // replace the composer's text + attachments with the queued
            // message's, remove it from the queue, and focus the textarea.
            // Re-sending re-queues it (busy) or sends it (idle).
            const target = queuedMessages.find((m) => m.queueId === queueId);
            if (!target) return;
            dequeueMessage(queueId);
            loadIntoComposer(target.files ?? [], { source: target });
            queuedViewingDismissed.current = target.viewingDismissed;
          }}
          onSteer={(queueId) => steerMessage(queueId)}
          onReorder={reorderQueuedMessage}
          widthClassName="mx-3 w-auto"
        />
        {/* Sub-agent context tray — peeks above the workspace bar; reserves
            its own layout slot so the bar sits below it (see
            SubagentComposerTray). Truthy (not just non-null) so an empty
            label never peeks a nameless tray. */}
        {subAgentLabel ? <SubagentComposerTray label={subAgentLabel} /> : null}
        {/* Unavailable members: a session-level condition of a 2+ member
            session (the same gate as the members menu), so the notice sits
            above the composer rather than in the transcript. Self-gates to
            null when every member can run. */}
        {multiMemberSession && <AgentMembersBanner members={sessionMembers} />}
        {composerSession?.archived === true && (
          <ArchivedCommentsBanner
            sessionId={composerSession.id}
            title={composerSession.title ?? "untitled session"}
            directory={composerSession.worktree ?? composerSession.workspace ?? ""}
            agentId={composerSession.agentId ?? null}
            comments={archivedComments ?? []}
          />
        )}
        {/* Mounted on mobile too, where the bar is hidden, so the session's PR reads don't depend on layout. */}
        <ComposerGitStatusSource {...composerGitArgs}>
          {(composerGit) => [
            composerGit.isWorktree === true &&
              composerGit.worktreePath &&
              composerSession?.hostId &&
              sessionProjectId &&
              !composerSession.archived &&
              !permissionPending &&
              isOwnerLevel(permissionLevel) && (
                <WorktreeSetupNotice
                  key={`setup:${sessionProjectId}`}
                  hostId={composerSession.hostId}
                  worktree={composerGit.worktreePath}
                  projectId={sessionProjectId}
                />
              ),
            (!isMobile || composerSessionId) && (
              <ComposerWorkspaceBar
                key="workspace"
                data-testid="composer-workspace-controls"
                className={cn(
                  hasQueuedComposerMessages &&
                    !isMobile &&
                    "rounded-t-none border-t-0 border-border/50 before:pointer-events-none before:absolute before:inset-x-4 before:top-0 before:h-px before:bg-border/50 before:content-['']",
                  isMobile &&
                    "phone-session-bar isolate mx-0! mb-4 h-10! w-full! max-w-none! flex-nowrap! gap-1 rounded-[20px] border-0 px-2! py-0!",
                )}
              >
                {isMobile && <OmniGlassSurface borderRadius={20} className="-z-10" />}
                <PhoneBarScroller enabled={isMobile}>
                  <ComposerWorkspaceStatus
                    workspacePath={composerWorkspace ?? null}
                    worktreePath={composerGit.worktreePath}
                    isWorktree={composerGit.isWorktree}
                    branch={composerGit.branch}
                    branchState={composerGit.branchState}
                    creationBranch={composerGit.creationBranch}
                    showWorktree={composerGit.isWorktree === true}
                  />
                  <ComposerPrLink
                    state={composerGit.githubState}
                    prCount={composerGit.prCount}
                    prNumber={composerGit.prNumber}
                    prNumberPrefix={composerGit.prNumberPrefix}
                    prs={composerGit.prs}
                    prStatus={composerGit.prStatus}
                    onOpen={
                      openGithubTab ? (prUrl) => openComposerGithubTab(composerGit, prUrl) : null
                    }
                    conversationId={composerSessionId ?? undefined}
                  />
                  <div
                    data-testid="composer-status-indicators"
                    className="phone-session-bar-indicators ml-auto flex min-w-0 shrink-0 items-center gap-0"
                  >
                    <div
                      data-testid="composer-task-indicators"
                      className="flex items-center gap-0 empty:hidden"
                    >
                      {/* Phone shows background tasks in the header pill. */}
                      {!isMobile && (
                        <BackgroundTaskIndicator className="gap-0.5 px-1.5 md:px-1.5" />
                      )}
                      <SubagentTaskIndicator conversationId={conversationId} />
                      {goal && (
                        <GoalStatusPill goal={goal} onOpen={() => setGoalDialogOpen(true)} />
                      )}
                      <RunnerLogRunawayIndicator
                        key={conversationId}
                        labels={runnerLogLabels}
                        fallbackLabels={runnerLogFallbackLabels}
                      />
                    </div>
                    {composerSessionId && <ModelResolutionChip session={composerSession} />}
                    {conversationId && (
                      <ComposerContextRing
                        contextWindow={composerContextWindow}
                        tokensUsed={composerTokensUsed}
                        autoCompactTokenLimit={composerCompactLimit}
                        sourceKey={usageContextSourceKey({
                          hostId: composerSession?.hostId,
                          agentName: composerBoundAgentName,
                          harness: sessionHarness,
                          model: sessionDefaultModel,
                        })}
                      />
                    )}
                    {isMobile && composerSessionId && (
                      <>
                        <StandingApprovalChip
                          key={`approval:${composerSessionId}`}
                          sessionId={composerSessionId}
                          appearance="bar"
                          readOnly={
                            composerSession?.parentSessionId != null ||
                            composerSession?.archived === true ||
                            !isEditorLevel(permissionLevel ?? null)
                          }
                          approvalCardMode={sessionApprovalCardModeFromLabels(
                            composerSession?.labels,
                          )}
                          canEditApprovalCardMode={
                            composerSession?.archived !== true &&
                            isEditorLevel(permissionLevel ?? null)
                          }
                        />
                        <AutoRotationChip
                          key={`auto-rotation:${composerSessionId}`}
                          sessionId={composerSessionId}
                          appearance="bar"
                          readOnly={
                            composerSession?.archived === true ||
                            !isEditorLevel(permissionLevel ?? null)
                          }
                        />
                      </>
                    )}
                  </div>
                </PhoneBarScroller>
              </ComposerWorkspaceBar>
            ),
          ]}
        </ComposerGitStatusSource>
      </div>
      <ChatComposer
        appearance={isMobile ? "glass" : "default"}
        hasContent={
          files.length > 0 ||
          hasMentions ||
          attachmentError !== null ||
          commandError !== null ||
          Boolean(btwSidechat)
        }
        keyboard={{ submitWithModEnter, preventsKeyboardSubmit }}
        ref={bindComposerCard}
        className={cn(
          "mx-auto",
          COMPOSER_COLUMN_WIDTH,
          isDragActive && "ring-2 ring-ring ring-inset",
          highlight.cardClassName,
        )}
        data-suggestions-open={slashCompletion.open || mentionOpen ? "true" : undefined}
        engine={composerEngine}
        dictating={dictation.hasInterim}
        draftKey={conversationId ?? null}
        activeInputId={activeTextId ?? COMPOSER_TAIL_INPUT_ID}
        onActiveInputChange={rebindActiveInput}
        onRenderedEngineChange={(engine) => setSingleDocument(engine === "codemirror")}
        input={{
          ref: bindTailTextarea,
          value: replyDocument ?? draft.text,
          replyQuotes: true,
          // Same rules as the textarea mirror: quoted replies get no pills, and files stop the command tint.
          commandToken: highlight.input.commandToken,
          textHighlights: highlight.input.textHighlights,
          mentionTokens: draft.quotes.length === 0 ? mentionTokens : [],
          onChange: (e) => handleTextChange(null, e),
          onSelect: (e) => {
            slashCompletion.onSelectionChange(e.currentTarget);
            setTailCaret(e.currentTarget.selectionStart);
          },
          onFocus: (e) => {
            setInputFocused(true);
            handleTextFocus(null, e.currentTarget);
          },
          onKeyDown: handleKeyDown,
          onBlur: () => {
            // Menu rows preventDefault on mousedown so selecting one keeps focus.
            setInputFocused(false);
            dismissMention();
          },
          onPaste,
          onScroll: highlight.input.onScroll,
          "aria-label": "Message the agent",
          "aria-describedby": highlight.input["aria-describedby"],
          "aria-keyshortcuts": nextFromSelected === null ? undefined : permissionCycleShortcut.aria,
          // Phones have no Esc key, so their placeholders drop the key hints.
          placeholder: composerLockedByBtw
            ? isMobile
              ? "Side chat open"
              : "Side chat open — press Esc to close"
            : readOnlyReason !== null
              ? readOnlyReason
              : isReadOnly
                ? "You have read-only access to this session"
                : sendBlockedOffline && sendDisabledReason === null
                  ? offlinePlaceholder
                  : hasPendingElicitation
                    ? "Respond to the pending request above to continue"
                    : disabled && sendDisabledReason === null
                      ? "Waiting for agents…"
                      : isStreaming
                        ? isMobile
                          ? "Queue a follow-up"
                          : "Send a follow-up (queued) — Esc to stop"
                        : multiMemberSession
                          ? isMobile
                            ? "Message · @role for a member"
                            : "Send a message… — @role hands a part to a member"
                          : readyPlaceholder,
          rows: 1,
          heightMode: draft.quotes.length > 0 && replyDocument === null ? "unbounded" : "compact",
          disabled: inputDisabled,
          "data-slash-command": highlight.input["data-slash-command"],
          "data-shell-command": highlight.input["data-shell-command"],
          "data-has-draft": hasDraft ? "true" : undefined,
          className: cn(
            draft.quotes.length > 0 && "max-h-none overflow-y-hidden",
            highlight.input.className,
          ),
        }}
        slots={{
          inputPrefix:
            draft.quotes.length > 0 && replyDocument === null ? (
              <ReplyDraftBlocks
                quotes={draft.quotes}
                activeTextId={activeTextId}
                keyboard={{ submitWithModEnter, preventsKeyboardSubmit }}
                disabled={disabled || isReadOnly || composerLockedByBtw}
                onGrowth={onViewportShrinkPinScroll}
                onRemove={(id) => {
                  removeQuote(id);
                  resetCursor();
                  recallingRef.current = false;
                  textareaRef.current = tailTextareaRef.current;
                  dirtyRef.current = true;
                  dismissMention();
                }}
                inputFor={(quote) => ({
                  onChange: (e) => handleTextChange(quote.id, e),
                  onFocus: (e) => handleTextFocus(quote.id, e.currentTarget),
                  onBlur: dismissMention,
                  onKeyDown: (e, intent) => handleKeyDown(e, intent, quote.id),
                  onPaste,
                  "data-has-draft": hasDraft ? "true" : undefined,
                })}
              />
            ) : undefined,
          beforeInput: (
            <>
              {showRewind && composerSessionId && (
                <RewindPicker
                  sessionId={composerSessionId}
                  open={rewindPickerOpen}
                  onOpenChange={setRewindPickerOpen}
                  onPick={(prompt) => {
                    setRewindPickerOpen(false);
                    void useChatStore
                      .getState()
                      .rewindToPrompt(prompt.itemId)
                      .catch((err: unknown) => {
                        setCommandError(err instanceof Error ? err.message : "Rewind failed");
                      });
                  }}
                />
              )}
              {/* Slash-command suggestions — floats above the composer box */}
              {slashCompletion.open && (
                <SlashCommandMenu
                  query={slashCompletion.query}
                  activeIndex={slashCompletion.index}
                  onSelect={applyMenuSelection}
                  commands={slashCompletion.commands}
                  builtinNames={slashCompletion.builtinNames}
                  agentCommandNames={slashCompletion.agentCommandNames}
                  labels={slashCompletion.labels}
                  skillsStatus={skillsStatus}
                  skillsWarnings={skillsWarnings}
                  onRetrySkills={() => void refreshSkills()}
                  showMcpServers={showMcpServers}
                  mcpServers={mcpServers}
                  mcpServersStatus={mcpServersStatus}
                  mcpSettingsHref={mcpSettingsHref}
                  onMcpSignIn={onMcpSignIn}
                  mcpAuthorizingName={registrySignIn.authorizing}
                  mcpSignInError={
                    registrySignIn.error
                      ? { name: registrySignIn.error.id, message: registrySignIn.error.message }
                      : null
                  }
                  onMcpReconnect={isReadOnly ? undefined : liveMcpReconnect.reconnect}
                  mcpReconnectingName={liveMcpReconnect.reconnectingName}
                  mcpReconnectError={liveMcpReconnect.error}
                />
              )}
              {/* "@"-mention browser: file rows for native coding-agent
            sessions, led by a Members section in a 2+ member session (any
            harness). Also shown (as a loading row) while the listing is still
            fetching, so "@" isn't silently dead during runner cold-boot. */}
              {(mentionOpen || mentionListingPending) && (
                <FileMentionMenu
                  currentDir={mentionDir}
                  query={mention?.query ?? ""}
                  fileQuery={mentionFilter}
                  activeIndex={mentionIndex}
                  entries={mentionEntries}
                  members={mentionMembers}
                  loading={mentionListingPending}
                  onOpenDir={openMentionDir}
                  onAttach={attachMention}
                  onAttachMember={attachMember}
                  sessionMenu={sessionMenu}
                  onAttachSession={attachSession}
                />
              )}
              {/* /btw side-chat overlay — transient question+answer panel,
            dismissed with Esc / ✕. Never persisted to the transcript. */}
              {btwSidechat && (
                <div
                  data-btw-overlay="true"
                  className="border-b border-border bg-card/50 p-4 backdrop-blur-sm"
                >
                  <div className="mb-3 flex items-start justify-between">
                    <h3 className="text-sm font-medium">Claude Quick Answer</h3>
                    <button
                      type="button"
                      onClick={() => dismissBtwSidechat()}
                      className="rounded-full p-0.5 text-muted-foreground hover:text-foreground"
                      aria-label="Close side chat"
                    >
                      <XIcon className="size-4" />
                    </button>
                  </div>
                  <div className="mb-2">
                    <p className="mb-1 text-xs text-muted-foreground">Question:</p>
                    <p className="text-sm">{btwSidechat.question}</p>
                  </div>
                  <div className="mb-2">
                    <p className="mb-1 text-xs text-muted-foreground">Answer:</p>
                    <div className="prose prose-sm dark:prose-invert max-w-none text-sm">
                      <BtwSidechatAnswer answer={btwSidechat.answer} />
                    </div>
                  </div>
                  {btwSidechat.truncated && (
                    <p className="text-xs italic text-muted-foreground">Answer was truncated</p>
                  )}
                  <p className="mt-2 text-xs text-muted-foreground">Press Esc to close</p>
                </div>
              )}
            </>
          ),
          inputBackdrop: highlight.backdrop,
          inputHint: highlight.hint,
          attachments: (
            <>
              {/* Pending attachments — image thumbnails (click to view) + file rows. */}
              <ComposerAttachments
                files={files}
                onRemove={removeFile}
                badges={attachmentBadges(draft, files)}
                activeIndex={activeTokenIndex}
                onTileHover={setHoveredFileIndex}
                onBadgeClick={focusToken}
              />
              {/* Rejected-attachment feedback: unsupported type or too large */}
              {attachmentError !== null && (
                <ComposerFeedbackRow tone="error">{attachmentError}</ComposerFeedbackRow>
              )}
              {savedDraft.unavailable && (
                <ComposerFeedbackRow tone="error">
                  {interfaceText("draftStorageUnavailable")}
                </ComposerFeedbackRow>
              )}
              {savedDraft.missingFiles.length > 0 && (
                <ComposerFeedbackRow tone="error">
                  {interfaceText("draftMissingAttachments", {
                    files: savedDraft.missingFiles.join(", "),
                  })}
                </ComposerFeedbackRow>
              )}
              {conversationId && savedDraft.conflicted && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => restoreSessionDraftConflict(conversationId)}
                >
                  {interfaceText("draftRestoreOther")}
                </Button>
              )}
              <ComposerLocalReviewChips comments={localReviewComments} />
              {/* Inline slash-command feedback: errors and /help output. It closes on
                  Escape, so page-wide Escape shortcuts leave it the key. */}
              {commandError !== null && (
                <ComposerFeedbackRow data-escape-owner="">{commandError}</ComposerFeedbackRow>
              )}
            </>
          ),
        }}
        actions={{
          leading: (
            <>
              <ComposerAddMenu
                disabled={false}
                attachDisabled={
                  disabled || isReadOnly || hasPendingElicitation || composerLockedByBtw
                }
                onAttach={openFilePicker}
                paletteSource={composerSessionId ? `composer:${composerSessionId}` : undefined}
                showGoal={showGoalControl || showClaudeGoalControl || showPollyCodexGoalControl}
                onGoal={openGoalDialog}
                goalDisabled={!composerSessionId || (!showGoalControl && isReadOnly)}
                goalActive={goal !== null}
                goalDescription={goal ? "View or update your goal" : "Set a goal for this session"}
                showPlan={showCodexPlanMode}
                onPlan={togglePlanMode}
                planDisabled={isReadOnly || planModeBusy}
                planActive={codexPlanMode}
                planLabel={codexPlanMode ? "Exit Plan mode" : "Enter Plan mode"}
                onSideChat={
                  composerSessionId &&
                  !isReadOnly &&
                  supportsSideChat(sessionHarness, canStartSideChat)
                    ? startSideChat
                    : undefined
                }
                onWorkflow={canStartWorkflow ? openWorkflowDialog : undefined}
                savedWorkflows={savedWorkflows.workflows}
                workflowPagination={savedWorkflows.pagination}
                onRunSavedWorkflow={canStartWorkflow ? runSavedWorkflow : undefined}
                onOpen={savedWorkflows.refresh}
              />
              <ComposerPromptSnippetsButton
                open={promptSnippetsOpen}
                onOpen={openPromptSnippetsPicker}
                disabled={disabled || isReadOnly || composerLockedByBtw}
                testIdPrefix="composer"
              />
              {!subAgentLabel && composerSessionId && (
                <MobileHeaderControlPortal
                  sessionId={composerSessionId}
                  popoverSlot="host"
                  inPlace={!controlsElsewhere}
                >
                  {hostBadge}
                </MobileHeaderControlPortal>
              )}
              {isMobile && (
                <MobileHeaderControlPortal sessionId={composerSessionId}>
                  <BackgroundTaskIndicator className="h-11 rounded-full bg-transparent [--icon-container-default:20px] [&_svg]:p-0" />
                </MobileHeaderControlPortal>
              )}
              {(hostPermissionControl ||
                showCodexApprovalMode ||
                (acpPermissionControl && acpOptions.length > 0)) &&
                (!nativePermissionControl || nativePermissionReadback) && (
                  <SessionControlPortal
                    sessionId={composerSessionId}
                    slot="permission"
                    inPlace={!controlsElsewhere}
                    offered={composerSessionId !== null}
                  >
                    <ComposerPermissionPicker
                      openNonce={permissionPickerOpenNonce}
                      onEditTiers={() => navigate("/settings/agents?tab=permission")}
                      reviewerSummary={
                        hasOmniAutomaticOption
                          ? reviewerMenuSummaryText(permissionReviewerQuery.data)
                          : null
                      }
                      onOpenReviewerSettings={
                        hasOmniAutomaticOption
                          ? () => navigate("/settings/general#auto-reviewer")
                          : undefined
                      }
                      shortcut={
                        nextFromSelected === null || inputDisabled
                          ? undefined
                          : permissionCycleShortcut.keys
                      }
                      label="Permission mode"
                      value={permissionLabel || "Permission mode"}
                      harness={sessionHarness}
                      readback={nativePermissionReadback}
                      selectedValue={
                        acpPermissionControl
                          ? acpMode
                          : nativePermissionControl
                            ? nativePermissionReadback?.selectedValue
                            : hostPermissionControl
                              ? claudePermissionMode
                              : codexApprovalMode
                      }
                      options={permissionOptions}
                      disabledOptions={
                        showCodexApprovalMode && sessionHarness === "codex-native"
                          ? CODEX_NATIVE_DISABLED_RUNTIME_OPTIONS
                          : []
                      }
                      disabled={
                        isReadOnly ||
                        unreachable ||
                        nativePermissionOffline ||
                        configBusy ||
                        Boolean(tierPickerDisabledReason) ||
                        !isOwnerLevel(permissionLevel)
                      }
                      disabledReason={
                        !isOwnerLevel(permissionLevel)
                          ? "Only the session owner can change the permission mode"
                          : tierPickerDisabledReason
                      }
                      onSelect={(mode) => void changePermission(mode)}
                    />
                  </SessionControlPortal>
                )}
            </>
          ),
          trailing: (
            <>
              <MobileHeaderControlPortal
                sessionId={composerSessionId}
                popoverSlot={composerSessionId === null ? undefined : "harness"}
                inPlace={!controlsElsewhere}
              >
                <div className="flex min-w-0 items-center rounded-lg">
                  <SessionHarnessPicker
                    appearance={isMobile ? "header" : "composer"}
                    busy={configBusy}
                    busyRef={configBusyRef}
                    setBusy={setConfigBusy}
                    openNonce={pickerOpenNonce}
                    modelPickerShortcutEnabled={modelPickerHotkeyEnabled}
                    renderIcon={renderHarnessIcon}
                    paletteSettingsSource={
                      composerSessionId &&
                      isFeatureEnabled(composerServerInfo, "quick_pick_palette")
                        ? `composer:${composerSessionId}`
                        : undefined
                    }
                    {...sessionHarnessPicker}
                    supportsEffortReset={
                      modelPickerKind === "sdk" && composerSession?.parentSessionId == null
                    }
                    members={sessionMembers}
                    childSessions={composerChildSessions}
                    templateId={memberTemplateId}
                    onEditAgent={() => setMemberEditorOpen(true)}
                  />
                </div>
              </MobileHeaderControlPortal>
              {speedHarness &&
                !multiMemberSession &&
                !(
                  costRoutingEligible && useChatStore.getState().costControlModeOverride === "on"
                ) && (
                  <ComposerSpeedPicker
                    value={currentSpeed}
                    options={speedOptions}
                    onSelect={(speed) => void changeSpeed(speed)}
                    disabled={isReadOnly || unreachable || configBusy || !composerSessionId}
                    testIdPrefix="composer"
                  />
                )}
              <ComposerMicButton
                className="size-8 md:size-7"
                enableHotkey
                disabled={disabled || isReadOnly || hasPendingElicitation || composerLockedByBtw}
                onVoiceStart={handleVoiceStart}
                onVoiceDiscard={handleVoiceDiscard}
                onListeningChange={handleListeningChange}
                inputRef={textareaRef}
                onTranscript={handleVoiceTranscript}
                onInterim={handleVoiceInterim}
                onReplaceTranscript={handleVoiceReplaceTranscript}
              />
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <ComposerSendButton
                      interrupt={showInterruptButton}
                      disabled={
                        showInterruptButton
                          ? isReadOnly
                          : !hasDraft ||
                            disabled ||
                            isReadOnly ||
                            sendBlockedOffline ||
                            sendDisabledReason !== null ||
                            hasPendingElicitation
                      }
                      title={
                        showInterruptButton
                          ? undefined
                          : (sendDisabledReason ??
                            (sendBlockedOffline ? offlineSendReason : undefined))
                      }
                      label={showInterruptButton ? "Interrupt" : "Send"}
                    />
                  </TooltipTrigger>
                  {showInterruptButton ? (
                    // The message box takes Esc to interrupt, so not while it's disabled
                    // or while dictation listens (Esc then cancels the take).
                    <KeyboardShortcutTooltipContent
                      label="Interrupt"
                      keys={inputDisabled || dictating ? [] : [ESC_KEY]}
                    />
                  ) : (
                    !preventsKeyboardSubmit && (
                      <KeyboardShortcutTooltipContent
                        label="Send"
                        keys={composerSendShortcutKeys(submitWithModEnter)}
                      />
                    )
                  )}
                </Tooltip>
              </TooltipProvider>
            </>
          ),
          testId: "composer-action-row",
        }}
      />
      {showGoalControl ? (
        <GoalDialog
          open={goalDialogOpen}
          onOpenChange={setGoalDialogOpen}
          conversationId={composerSessionId}
          readOnly={isReadOnly}
          goal={goal}
          goalRevision={goalRevision}
          onGoalChange={setGoalState}
          refreshGoal={refreshGoal}
        />
      ) : (
        (showClaudeGoalControl || showPollyCodexGoalControl) && (
          <CommandGoalDialog
            open={goalDialogOpen}
            onOpenChange={setGoalDialogOpen}
            readOnly={isReadOnly}
            onStartGoal={(condition) => runCommandSend(() => onSend(`/goal ${condition}`))}
            backendLabel={showClaudeGoalControl ? "Claude" : "Codex"}
          />
        )
      )}
      {canStartWorkflow && (
        <WorkflowDialog
          open={workflowDialogOpen}
          onOpenChange={setWorkflowDialogOpen}
          onRunWorkflow={runWorkflow}
          initialDescription={workflowDialogDescription}
          savedWorkflow={savedWorkflowToRun}
          blockedReason={workflowBlockedReason}
        />
      )}
      {canSaveWorkflow && (
        <SaveWorkflowDialog
          open={saveWorkflowName !== null}
          onOpenChange={(open) => {
            if (!open) setSaveWorkflowName(null);
          }}
          initialName={saveWorkflowName ?? ""}
          onSave={saveWorkflow}
          blockedReason={workflowBlockedReason}
        />
      )}
      {/* The saved Agent behind this session, opened from the members menu.
          A save changes the saved Agent only — this session keeps its roster. */}
      {memberEditorOpen && memberTemplateId !== null && (
        <EditMemberAgentDialog
          templateId={memberTemplateId}
          onClose={() => setMemberEditorOpen(false)}
        />
      )}
      <PromptSnippetsPicker
        open={promptSnippetsOpen}
        onOpenChange={setPromptSnippetsOpen}
        onCancel={() => {
          savedSnippetSelectionRef.current = null;
        }}
        draftText={replyDocument ?? value}
        onInsertSnippet={(snippet) => {
          const captured = savedSnippetSelectionRef.current;
          savedSnippetSelectionRef.current = null;
          insertPromptSnippet(snippet, captured);
        }}
        isMobile={isMobile}
      />
      <ComposerStatusLine codexRateLimits={codexRateLimits} keyboardOpen={keyboardOpen} />
    </form>
  );
  return portalTarget ? createPortal(form, portalTarget) : form;
}

export const Composer = memo(forwardRef(ComposerImpl));

// A native terminal session finishes a send's response once the message reaches the
// terminal, before its agent reports `running`. Measured gaps run 70-350ms.
const NATIVE_PICKUP_GRACE_MS = 3_000;

/**
 * Whether this tab sent a native terminal session input its agent has not consumed yet.
 * Only this tab's sends carry `createdAtS`; input replayed from the snapshot may be
 * waiting on a runner that is offline.
 */
export function hasSentNativeInputPending(
  nativeTerminal: boolean,
  pendingUserMessages: PendingUserMessage[],
): boolean {
  return (
    nativeTerminal &&
    pendingUserMessages.some(
      (message) => message.initialDraft === undefined && message.createdAtS !== undefined,
    )
  );
}

/**
 * The latest queued native message, when the composer can edit it in place: the
 * viewer sent it, the server has accepted it (so it holds a pending id), its
 * content is plain text, and no other queued message has the same text.
 *
 * @param pendingUserMessages - The conversation's optimistic and replayed bubbles.
 * @param viewer - The viewer's author id from `getCurrentAuthorId()`, e.g.
 *   `"alice@example.com"`, or `null` when unattributed.
 * @returns Its server pending id and text, or `null` when it is not editable.
 */
export function editableQueuedInput(
  pendingUserMessages: PendingUserMessage[],
  viewer: string | null,
): { pendingId: string; text: string } | null {
  const message = pendingUserMessages.at(-1);
  if (message === undefined || message.initialDraft !== undefined || !message.received) return null;
  if ((message.author ?? null) !== viewer) return null;
  const pendingId =
    message.pendingId ?? (message.tempId.startsWith("pending_") ? message.tempId : null);
  if (pendingId === null || message.content.length === 0) return null;
  if (!message.content.every((block) => block.type === "input_text")) return null;
  const text = message.content.map((block) => block.text).join("\n");
  if (!isClaudeQueueEditText(text)) return null;
  // Claude Code's queue holds only text, so it can't tell identical messages apart.
  const collapsed = collapseWhitespace(text);
  const duplicated = pendingUserMessages.some(
    (other) =>
      other !== message &&
      other.initialDraft === undefined &&
      collapseWhitespace(
        other.content
          .flatMap((block) => (block.type === "input_text" ? [block.text] : []))
          .join("\n"),
      ) === collapsed,
  );
  return duplicated ? null : { pendingId, text };
}

function isClaudeQueueEditText(text: string): boolean {
  const trimmed = text.trim();
  return (
    trimmed.length > 0 &&
    !trimmed.startsWith("!") &&
    !isSlashCommandText(trimmed) &&
    !["exit", "quit", ":q", ":q!", ":wq", ":wq!"].includes(trimmed.toLowerCase())
  );
}

function collapseWhitespace(text: string): string {
  return text.trim().split(/\s+/).join(" ");
}

/**
 * The chat's two busy signals. `isWorking` drives Stop and Esc and follows the turn's
 * real state. `indicatorSendInFlight` lights Working for a held first message (the
 * terminal's ready `idle` resets the send before it goes out) and, for up to
 * NATIVE_PICKUP_GRACE_MS each time nothing else would, for native input not yet taken up.
 */
export function useWorkingSignals({
  status,
  sessionStatus,
  hasPendingInitialMessage,
  nativeInputPending,
  conversationId,
}: {
  status: ChatState["status"];
  sessionStatus: SessionStatus;
  hasPendingInitialMessage: boolean;
  nativeInputPending: boolean;
  conversationId: string | undefined;
}): { isWorking: boolean; indicatorSendInFlight: boolean } {
  const isWorking =
    computeIsTurnActive(sessionStatus, status === "streaming") || hasPendingInitialMessage;
  // Bounded: a runner that goes offline after accepting the input never consumes it.
  const awaitingNativePickup = useTrueForAtMost(
    nativeInputPending && status !== "streaming" && !computeIsWorking(sessionStatus),
    NATIVE_PICKUP_GRACE_MS,
    conversationId,
  );
  return {
    isWorking,
    indicatorSendInFlight:
      status === "streaming" || awaitingNativePickup || hasPendingInitialMessage,
  };
}

/**
 * Whether the main chat's display-only "Working…" indicator should light up.
 *
 * @param sessionStatus - The main session status, e.g. ``"running"``.
 * @param options - Display gates for the main chat indicator.
 * @param options.hasPendingElicitation - ``true`` when an elicitation prompt
 *   owns the in-progress slot and should suppress the shimmer/pinned pill.
 * @param options.runnerOnline - Runner liveness: ``true`` online, ``false``
 *   known offline, ``undefined`` before the health poll resolves. A known-offline
 *   runner suppresses the indicator ONLY when the session is otherwise idle: a
 *   session actively reporting ``running``/``waiting`` cannot have an offline
 *   runner, so its live status wins over the ``/health`` poll — which polls at a
 *   10s cadence and reads stale-offline during the runner's connect window on a
 *   fresh session's first turn (it would otherwise hide "Working…" for seconds).
 * @param options.backgroundTaskCount - Background shells still running after
 *   the turn ended. A claude-native turn settles to ``idle`` (the status file's
 *   edge) even while shells run, so the bare status alone would hide the
 *   indicator; a positive count keeps it lit so "N background tasks still running"
 *   stays visible.
 * @param options.localSendInFlight - This client's own send is in flight
 *   (``chatStore.status === "streaming"``). Lights the indicator optimistically
 *   the moment the user presses Enter, before any server edge confirms the turn
 *   — the sidebar row already does this (see ``isStartingUp`` in Sidebar.tsx),
 *   so without it the two disagree for the dispatch round-trip. Distinct from
 *   ``sessionStatus``, which mirrors the server: this one means "we asked", not
 *   "the agent is working".
 * @returns ``true`` when the main session's own status should render Working.
 */
export function computeShowsWorking(
  sessionStatus: SessionStatus,
  options: {
    hasPendingElicitation: boolean;
    runnerOnline: boolean | undefined;
    backgroundTaskCount?: number;
    localSendInFlight?: boolean;
  },
): boolean {
  if (options.hasPendingElicitation) return false;
  const isWorking = computeIsWorking(sessionStatus);
  // A running/waiting session is proof the runner is up, so a stale
  // poll-derived ``runnerOnline === false`` must not suppress it. Only gate on
  // known-offline for the not-actively-working case (e.g. a background-shell
  // tally on an idle session). An in-flight local send is the same kind of
  // proof — the user just dispatched — so it also survives the gate.
  if (options.runnerOnline === false && !isWorking && !options.localSendInFlight) return false;
  return isWorking || options.localSendInFlight === true || (options.backgroundTaskCount ?? 0) > 0;
}

/**
 * Decide whether the carried initial prompt should be auto-sent now.
 *
 * The prompt is the optional first message the landing composer hands off via
 * the shared chatStore. It is sent exactly once per conversation, and only once
 * the session is ready: hydrated (snapshot loaded / stream bound) and an
 * agent resolved.
 *
 * We intentionally do NOT gate on runner liveness. The stream-bind gate
 * (``loadingConversation``) is load-bearing — the session stream is
 * live-tail with no replay buffer, so POSTing before ``bindStream``
 * connects would lose the turn's events ("no response"). But the runner
 * itself need not be online yet: the server's ``POST /events`` handler
 * holds the request open while a host-bound runner is spinning up (a 3s
 * connect grace, then a relaunch + 30s wait — see ``post_event`` in
 * ``sessions.py``), and only 503s if no runner ever comes online. So the
 * bubble (pushed synchronously by ``chatStore.send``) renders the moment
 * the stream binds, the server absorbs the runner race, and a genuinely
 * dead host surfaces as a failed send rather than a silently-dropped
 * prompt on an empty composer.
 *
 * @param params.initialPrompt Carried prompt text, or ``null``/``""``
 *   when none was passed, e.g. ``"read the README"``. Falsy text sends
 *   only when the prompt carries attachments (an image-only draft).
 * @param params.initialPromptFileCount Number of attachments on the
 *   carried prompt, e.g. ``1`` for an image-only draft, ``0`` when none.
 *   Files count as content: blank text with files still sends, matching
 *   the landing composer's submit gate.
 * @param params.promptConversationId The conversation id the prompt was
 *   consumed for, or ``null``. Must equal ``conversationId`` — a mismatch
 *   means the user switched sessions before the auto-send fired, so the
 *   prompt would leak into the now-active session.
 * @param params.conversationId Active session id from the URL, or
 *   ``null``/``undefined`` on the new-chat landing, e.g. ``"conv_abc"``.
 * @param params.loadingConversation ``true`` while the snapshot hydrates.
 * @param params.agentId Resolved agent id, or ``null`` before agents
 *   load, e.g. ``"ag_abc123"``.
 * @returns ``true`` only when every gate passes.
 */
export function shouldSendInitialPrompt(params: {
  initialPrompt: string | null;
  initialPromptFileCount: number;
  promptConversationId: string | null;
  conversationId: string | null | undefined;
  loadingConversation: boolean;
  agentId: string | null;
}): boolean {
  // Reject a contentless prompt — falsy text (null or "") AND no files —
  // so a manipulated router state can't fire send(""): defense-in-depth
  // alongside the dialog's blank guard. Blank text WITH attachments is an
  // image-only first message and passes; send() omits the input_text
  // block for blank text, so the wire shape stays valid.
  if (!params.initialPrompt && !params.initialPromptFileCount) return false;
  // The prompt must still belong to the active session. `initialPrompt` is
  // set by an effect whose `setInitialPrompt` doesn't flush until the next
  // render, so when the user switches `/c/:a` → `/c/:b` the auto-send effect
  // re-runs in the SWITCH commit with the STALE prompt (consumed for :a) but
  // the NEW conversationId (:b). send() then pins the live store id (already
  // :b) and the prompt leaks into the other session. Pinning the prompt to
  // the conversation it was consumed for closes that window.
  if (params.promptConversationId !== params.conversationId) return false;
  if (!params.conversationId || params.loadingConversation || !params.agentId) {
    return false;
  }
  return true;
}

/**
 * Auto-send the landing composer's first message through the right wire
 * shape. A message the dialog matched to one of the agent's bundled
 * skills posts a ``slash_command`` event (the REPL's shape) so the
 * server resolves the skill — instead of the agent seeing literal
 * ``"/name"`` text. Everything else posts a plain message. The dialog
 * already kept ``skill`` null for native-terminal sessions (their CLI
 * owns slash commands) and for text that matched no bundled skill, so
 * both fall through to the plain path here. ``POST /events`` holds the
 * request while a host-bound runner boots, so the skill resolves
 * against the runner's real merged skill list once it registers.
 * Exported for unit testing.
 *
 * @param prompt The consumed pending prompt, e.g.
 *   ``{ text: "/review-pr 123", skill: { name: "review-pr", args: "123" } }``.
 * @param agentId Resolved agent id, e.g. ``"ag_abc123"``.
 * @param send ``chatStore.send`` — posts a plain user message with the
 *   prompt's landing attachments (an empty array when none). For an
 *   image-only draft the text is ``""`` and send() omits the
 *   ``input_text`` block, so the message is ``input_image`` blocks alone.
 * @param sendSlashCommand ``chatStore.sendSlashCommand`` — posts a
 *   ``slash_command`` event.
 */
export function dispatchInitialPrompt(
  prompt: PendingInitialPrompt,
  agentId: string,
  send: (
    text: string,
    agentId: string,
    files: File[],
    opts?: { composerParts?: ComposerDraftPart[] },
  ) => Promise<unknown>,
  sendSlashCommand: (name: string, args: string, agentId: string) => Promise<void>,
): void {
  if (prompt.skill && (prompt.files?.length ?? 0) === 0) {
    void sendSlashCommand(prompt.skill.name, prompt.skill.args, agentId);
  } else if (prompt.composerParts) {
    void send(prompt.text, agentId, prompt.files ?? [], {
      composerParts: prompt.composerParts,
    });
  } else {
    void send(prompt.text, agentId, prompt.files ?? []);
  }
}

/**
 * The agent a stashed first message is sent with. On a session route that's the session's bound
 * agent, since the selected one can belong to the previous chat; elsewhere, the selected agent.
 */
export function initialPromptAgentId({
  urlConvId,
  boundAgentId,
  agentId,
}: {
  urlConvId: string | null | undefined;
  boundAgentId: string | null;
  agentId: string | null;
}): string | null {
  return (urlConvId ? boundAgentId : null) ?? agentId;
}

interface HeldPrompt {
  conversationId: string;
  prompt: PendingInitialPrompt;
}

/**
 * Dispatches a stashed first message once after the session hydrates; a prompt not yet sent when
 * the page leaves goes back to the store.
 */
export function useInitialPromptDispatch({
  conversationId,
  agentId,
  loadingConversation,
  dispatch,
}: {
  conversationId: string | null | undefined;
  agentId: string | null;
  loadingConversation: boolean;
  dispatch: (prompt: PendingInitialPrompt, agentId: string) => void;
}): void {
  // The prompt taken from the store for this page but not yet sent. The ref is the current one:
  // a dispatched prompt is no longer in it, so a stale effect closure can't send it again.
  const [held, setHeld] = useState<HeldPrompt | null>(null);
  const heldRef = useRef<HeldPrompt | null>(null);

  // Takes the next stashed prompt, unless one is already held; the rest wait in the store.
  const takeNext = useCallback(() => {
    if (!conversationId || heldRef.current !== null) return;
    const prompt = consumePendingInitialPrompt(conversationId);
    if (prompt === null) return;
    heldRef.current = { conversationId, prompt };
    setHeld(heldRef.current);
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId) return;
    takeNext();
    const stopListening = onPendingInitialPrompt(conversationId, takeNext);
    return () => {
      stopListening();
      const unsent = heldRef.current;
      heldRef.current = null;
      setHeld(null);
      if (unsent?.conversationId === conversationId) {
        returnPendingInitialPrompt(conversationId, unsent.prompt);
      }
    };
  }, [conversationId, takeNext]);

  useEffect(() => {
    if (held === null || heldRef.current !== held) return;
    // A held prompt hasn't been sent, so the predicate's sent-check doesn't apply.
    if (
      !shouldSendInitialPrompt({
        initialPrompt: held.prompt.text,
        initialPromptFileCount: held.prompt.files?.length ?? 0,
        promptConversationId: held.conversationId,
        conversationId,
        loadingConversation,
        agentId,
      })
    ) {
      return;
    }
    // The predicate guarantees these; the re-check narrows the types for dispatch().
    if (!agentId || !conversationId) return;
    heldRef.current = null;
    setHeld(null);
    dispatch(held.prompt, agentId);
    // A prompt stashed while this one was held is next.
    takeNext();
  }, [held, conversationId, loadingConversation, agentId, dispatch, takeNext]);
}

/**
 * Whether a session is an *unbound* coding fork — one that still needs the
 * directory picker to bind a host + workspace before it can run.
 *
 * The ``omnigent.fork.source_id`` label is *provenance*: it stays on the
 * clone forever, including after it is bound. So the label alone can't gate
 * the picker — a bound fork whose runner is merely offline would wrongly
 * open the picker, and the bind endpoint would 400 with "session already
 * has a runner bound". Gating additionally on an empty workspace mirrors the
 * server's ``needs_workspace`` connectivity flag (fork-source label present
 * AND ``workspace`` NULL): once the fork binds, ``workspace`` is set and this
 * returns false, routing an offline bound fork to the CLI reconnect dialog
 * like any other session.
 *
 * @param forkSourceId - The `omnigent.fork.source_id` label value, or null.
 * @param workspace - The session's bound workspace, or null/undefined when
 *   never bound.
 */
export function isUnboundCodingFork(params: {
  forkSourceId: string | null;
  workspace: string | null | undefined;
}): boolean {
  return params.forkSourceId !== null && !params.workspace;
}

// Import sources whose resume reconstructs conversation context from the
// omnigent-stored transcript, so it carries onto any chosen host. Kimi has no
// resume path (blank context regardless of host); kiro/qwen resume only from a
// local recording file that exists on the original machine, so a different host
// starts blank. The in-app resume picker is restricted to this portable set.
const HOST_PORTABLE_IMPORT_SOURCES = new Set(["claude", "codex", "pi", "opencode"]);

/**
 * Whether an unbound session may be resumed in-app via the "Resume on a machine"
 * picker. The picker calls `launch_runner`, which requires the caller to OWN the
 * session, and — for imported sessions — only reconstructs context for
 * host-portable harnesses. Non-owners (who would 404) and kimi/kiro/qwen imports
 * (which would launch with no context) are excluded so they route to the
 * terminal reconnect path instead of a picker that fails or starts blank.
 *
 * @param unbound - Session has no host and no runner.
 * @param isOwner - Caller holds owner level on the session.
 * @param importSource - `omnigent.import.source` label, or null for non-imports
 *   (e.g. an unbound fork, which is host-portable and owned by its creator).
 */
export function unboundSessionResumableInApp(params: {
  unbound: boolean;
  isOwner: boolean;
  importSource: string | null | undefined;
}): boolean {
  if (!params.unbound || !params.isOwner) return false;
  return params.importSource == null || HOST_PORTABLE_IMPORT_SOURCES.has(params.importSource);
}

/**
 * Whether a send (or the reconnect help) in an offline session opens the
 * in-app resume picker (`ResumeWithDirectoryDialog`) instead of going to the
 * server.
 *
 * An in-flight sandbox launch owns binding, so bypass the resume picker.
 * Failed launches retain normal recovery.
 *
 * @param unboundFork - See `isUnboundCodingFork`.
 * @param resumableUnbound - See `unboundSessionResumableInApp`.
 * @param sandboxLaunching - A managed-sandbox launch is in flight (its
 *   `sandboxStatus` is set and not `failed`).
 */
export function opensResumePicker(params: {
  unboundFork: boolean;
  resumableUnbound: boolean;
  sandboxLaunching: boolean;
}): boolean {
  if (params.sandboxLaunching) return false;
  return params.unboundFork || params.resumableUnbound;
}

export function shouldShowCodexPlanModeControl(
  conv: { labels?: Record<string, string | null> | null } | null | undefined,
): boolean {
  return isCodexNativeSession(conv);
}

/**
 * True when the Claude permission-mode picker should be visible.
 *
 * Native Claude switches through its shift+tab cycle; Claude SDK updates
 * the session's next-turn permission mode.
 *
 * :param conv: Session-like object carrying its harness and labels;
 *     a missing session fails closed.
 * :returns: True for native Claude, Claude SDK, and Devin sessions.
 */
export function shouldShowPermissionModeControl(
  conv:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        inferenceConfigured?: boolean;
      }
    | null
    | undefined,
): boolean {
  // Devin cycles its own rungs with Shift+Tab, which the runner drives, so it
  // gets the same control — with its own vocabulary (see `permissionOptions`).
  return (
    isClaudeNativeSession(conv) ||
    modelPickerKindForConv(conv) === "devin" ||
    modelPickerKindForConv(conv) === "antigravity" ||
    (isSdkHarnessSession(conv) && conv?.harness === "claude-sdk")
  );
}

/**
 * True when the Codex approval-mode picker should be visible.
 *
 * Native Codex drives its ``/permissions`` popup; Codex SDK updates the
 * session's next-turn approval mode.
 *
 * :param conv: Session-like object carrying its harness and labels;
 *     a missing session fails closed.
 * :returns: True for native Codex or Codex SDK sessions.
 */
export function shouldShowCodexApprovalModeControl(
  conv:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        inferenceConfigured?: boolean;
      }
    | null
    | undefined,
): boolean {
  return isCodexNativeSession(conv) || (isSdkHarnessSession(conv) && conv?.harness === "codex");
}

/**
 * True when the session Goal control should be visible.
 *
 * @param conv - Session or sidebar row carrying labels. ``null`` or missing
 *   labels fail closed.
 * @returns True only for Codex-native wrapper sessions until the server
 *   advertises a generic goal capability.
 */
export function shouldShowGoalControl(
  conv: { labels?: Record<string, string | null> | null } | null | undefined,
): boolean {
  return isCodexNativeSession(conv);
}

/** True for Claude Code native sessions; the composer sends Claude Code's built-in `/goal`. */
export function shouldShowClaudeNativeGoalControl(
  conv: { labels?: Record<string, string | null> | null } | null | undefined,
): boolean {
  return isClaudeNativeSession(conv);
}

/** True for top-level Polly sessions running on the Claude SDK harness. */
export function shouldShowPollyClaudeGoalControl(
  session: Pick<Session, "agentName" | "harness" | "parentSessionId"> | null | undefined,
): boolean {
  return (
    session?.parentSessionId == null &&
    session?.agentName?.toLowerCase() === "polly" &&
    session?.harness === "claude-sdk"
  );
}

/** True for top-level Polly sessions running on the Codex harness. */
export function shouldShowPollyCodexGoalControl(
  session: Pick<Session, "agentName" | "harness" | "parentSessionId"> | null | undefined,
): boolean {
  return (
    session?.parentSessionId == null &&
    session?.agentName?.toLowerCase() === "polly" &&
    session?.harness === "codex"
  );
}
