import { useEffect, useMemo, useRef, useState, Fragment, type ReactNode } from "react";
import {
  AppWindowIcon,
  ArchiveIcon,
  ArchiveRestoreIcon,
  BellIcon,
  BellOffIcon,
  ChevronLeftIcon,
  CircleStopIcon,
  CopyIcon,
  ClockPlusIcon,
  DownloadIcon,
  FileTextIcon,
  EllipsisIcon,
  FolderInputIcon,
  GitBranchIcon,
  GitForkIcon,
  InfoIcon,
  MailIcon,
  MailOpenIcon,
  MessageCircleIcon,
  MessagesSquareIcon,
  PanelsTopLeftIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  PanelRightOpenIcon,
  PlayIcon,
  PlusIcon,
  SearchIcon,
  ShareIcon,
  Trash2Icon,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { CompactShortcutKeys, useRegistryShortcutKeys } from "@/components/KeyboardShortcut";
import { shortcutAriaKeys } from "@/lib/shortcuts/registry";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { DiscussionSetupDialog } from "@/discussion/DiscussionSetupDialog";
import { isIndentedSibling, isSessionPinned } from "@/lib/sessionFamilies";
import { PIN_WRITE_MUTATION_KEY } from "@/lib/sessionListCache";
import { canFlagUnread } from "@/lib/sessionMute";
import { exportSessionTranscript, retrySession } from "@/lib/sessionsApi";
import { copyText } from "@/lib/clipboard";
import { isSessionStoppable } from "@/lib/sessionStop";
import { nativeCodingAgentForSubagentWrapper, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { useRunnerHealthRegistration, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { unhandledCommentsDeleteLine } from "@/lib/comments";
import { useComments } from "@/hooks/useComments";
import { effectiveWorktree } from "@/lib/types";
import { triggerBrowserDownload } from "@/hooks/useFileContent";
import {
  type Conversation,
  useArchiveConversation,
  useMoveToProject,
  useStopAndDeleteConversation,
  useStopSession,
  useTogglePinnedConversation,
  useAutomationsEnabled,
} from "@/hooks/useConversations";
import { CreateAutomationFromSessionDialog } from "@/components/scheduled/CreateAutomationFromSessionDialog";
import { AutomationSourceDeleteNotice } from "@/components/scheduled/AutomationSourceDeleteNotice";
import {
  canCreateAutomationFromSession,
  automationDeletedWith,
  useDeleteSourceAutomations,
} from "@/lib/automationFromSession";
import { type OpenSessionCommandId, useOpenSessionPaletteCommands } from "./openSessionCommands";
import { ProjectPicker } from "./ProjectPicker";
import {
  markConversationRead,
  markConversationUnread,
  useConversationReadState,
} from "@/hooks/useUnseenConversations";
import { useSoundAlertPreferences } from "@/hooks/useSoundAlertPreferences";
import { readSoundAlertPreferences, writeSoundAlertPreferences } from "@/lib/soundAlertPreferences";
import { useChatStore } from "@/store/chatStore";
import { useAddSiblingSessionHotkey } from "@/hooks/useAddSiblingSessionHotkey";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { menuRow, type MobileMenuPinId, type PinnableMenuRow } from "@/lib/mobileMenuPins";
import { toggleMobileMenuPin, useMobileMenuPins } from "@/lib/mobileMenuPinPreferences";
import {
  ReceiveAnnotationsMenuItem,
  type AnnotationReceiverState,
} from "@/components/ReceiveAnnotationsButton";
import { interfaceText } from "@/lib/interfaceText";
import { MobileMenuPinToggle, PIN_TRAILING_PADDING, withPinControl } from "./MobileMenuPinToggle";
import { useOpenSessionWindow } from "@/hooks/useOpenSessionWindow";
import { isTempConvId } from "@/lib/tempConversationId";
import { useRevealSpaceInSession, useSessionSpaceChoices } from "@/spaces/ui/spaceQueries";
import { isOwnSessionWindow } from "@/lib/sessionWindow";
import { useDesktopCommand } from "@/lib/desktopCommands";
import { supportsDesktopCommands } from "@/lib/nativeBridge";
import { useLocation, useNavigate } from "@/lib/routing";
import { showArchiveUndoToast } from "./archiveUndoToast";
import { leaveSessionView } from "./sessionCommands/archiveNavigation";
import { unpinWithUndo } from "./unpinUndoToast";
import { useArchivePrompt } from "./ArchivePrompt";
import type { ArchiveWorktreeMode } from "@/lib/archiveWorktreePreferences";
import { WorktreeDetailsDialog } from "@/components/WorktreeDetailsDialog";
import { cn } from "@/lib/utils";
import { MOBILE_GLASS_SURFACE } from "./mobileGlass";
import { conversationDisplayLabel } from "./sidebarNav";
import { MobileHeaderButton } from "./MobileHeaderButton";
import { RenameSessionDialog } from "./RenameSessionDialog";
import { SessionMenuHeader } from "./SessionMenuHeader";

interface HeaderConversationMenuProps {
  conversation: Conversation;
  workingDirectory?: string | null;
  currentProject: string | null;
  canShare: boolean;
  canFork: boolean;
  forkDisabledReason?: string;
  shareDisabled?: boolean;
  shareDisabledReason?: string;
  onShare: () => void;
  onFork: () => void;
  /** Open the in-conversation find bar for the active session. */
  onFindInChat?: (returnFocusTo?: HTMLElement | null) => void;
  hasAgentInfo?: boolean;
  onAgentInfo?: () => void;
  /**
   * Whether the "Peer messages" entry should render — the server's
   * `session_peer_messaging` feature is on.
   */
  showPeerMessages?: boolean;
  /** Open the peer-messages held panel (`PeerHeldPanel`) for this session. */
  onPeerMessages?: () => void;
  /** Web-annotation receiving state owned by the header so toggles survive menu close. */
  receiveAnnotations?: AnnotationReceiverState | null;
  /**
   * Mobile Chat/Terminal view switch (ViewModeMenuItems) — leads the menu on
   * terminal-first sessions and carries its own trailing separator. `null`
   * otherwise.
   */
  viewItems?: ReactNode;
  /**
   * Mobile workspace-rail entries (Files · Agents · Shells · Logs). Each row
   * carries the id its pin toggle uses; the same rows render in the fallback
   * kebab, which doesn't pin.
   */
  workspaceItems?: PinnableMenuRow[] | null;
  trigger?: ReactNode;
  initiallyOpen?: boolean;
  canManage?: boolean;
  surface?: "header" | "row";
}

export function HeaderConversationMenu({
  conversation,
  workingDirectory = conversation.workspace,
  currentProject,
  canShare,
  canFork,
  forkDisabledReason,
  shareDisabled = false,
  shareDisabledReason,
  onShare,
  onFork,
  onFindInChat,
  hasAgentInfo = false,
  onAgentInfo,
  showPeerMessages = false,
  onPeerMessages,
  receiveAnnotations = null,
  viewItems = null,
  workspaceItems = null,
  trigger,
  initiallyOpen = false,
  canManage = true,
  surface = "header",
}: HeaderConversationMenuProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const info = useServerInfo();
  const queryClient = useQueryClient();
  const isMobile = useIsMobileViewport();
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const pendingFindInChatRef = useRef(false);
  const openSessionWindow = useOpenSessionWindow();
  const mobileMenuPins = useMobileMenuPins();
  const { trackClick } = useOmnigentAnalytics();
  const togglePinned = useTogglePinnedConversation();
  // The spaces this session can show, hidden ones included, for Show space.
  const spaceChoices = useSessionSpaceChoices(conversation.id, !isTempConvId(conversation.id));
  const revealSpace = useRevealSpaceInSession(conversation.id);
  // Pin writes don't overlap, so Pin/Unpin is disabled while one is saving.
  const pinSaving = useIsMutating({ mutationKey: PIN_WRITE_MUTATION_KEY }) > 0;
  const moveToProject = useMoveToProject();
  const archive = useArchiveConversation();
  const archivePrompt = useArchivePrompt(conversation.id);
  const deleteConversation = useStopAndDeleteConversation();
  const stopSession = useStopSession();
  const { account: soundAccount } = useSoundAlertPreferences();
  const readState = useConversationReadState(
    conversation.id,
    conversation.updated_at,
    conversation.status,
  );
  const [menuOpen, setMenuOpen] = useState(initiallyOpen);
  // A pinned row unmounts from one group and mounts in the other; remember
  // which control to focus at its new position, then forget it once it took.
  const [pendingPinFocus, setPendingPinFocus] = useState<string | null>(null);
  useEffect(() => {
    if (pendingPinFocus !== null) setPendingPinFocus(null);
  }, [pendingPinFocus]);
  const healthSessions = useMemo(
    () => (menuOpen ? [{ id: conversation.id }] : []),
    [menuOpen, conversation.id],
  );
  useRunnerHealthRegistration(healthSessions);
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [stopOpen, setStopOpen] = useState(false);
  const [deleteBranch, setDeleteBranch] = useState(false);
  // Unhandled comments die with the session; fetch them when the delete
  // confirmation opens so the dialog can name the count.
  const { data: deleteComments } = useComments(deleteOpen ? conversation.id : undefined);
  const deleteCommentsLine = unhandledCommentsDeleteLine(deleteComments ?? []);
  const [archivePending, setArchivePending] = useState(false);
  const [worktreeDetailsOpen, setWorktreeDetailsOpen] = useState(false);
  const mountedRef = useRef(false);
  const archiveRequestRef = useRef(false);
  const currentConversationIdRef = useRef(conversation.id);
  const currentLocationRef = useRef(location);
  const [automationOpen, setAutomationOpen] = useState(false);
  const [discussionOpen, setDiscussionOpen] = useState(false);
  const canDiscuss =
    isFeatureEnabled(info, "discussions") &&
    !conversation.archived &&
    !isTempConvId(conversation.id) &&
    (conversation.permission_level ?? 2) >= 2;
  const automationsEnabled = useAutomationsEnabled();
  // This menu is only offered to the session's owner (see ChatHeader).
  const canCreateAutomation = canCreateAutomationFromSession({
    info,
    automationsEnabled,
    conversation,
    isOwner: true,
  });
  const automationSourceOf = automationDeletedWith(info, conversation);
  const deleteSourceAutomations = useDeleteSourceAutomations();
  const previousConversationId = useRef(conversation.id);
  const isPinned = isSessionPinned(conversation);
  const isArchived = conversation.archived === true;
  const isChild = conversation.parent_session_id != null;
  const canPin = !isChild && !isIndentedSibling(conversation);
  const runnerOnline = useSessionRunnerOnline(conversation.id);
  const canStop =
    !isArchived &&
    runnerOnline !== false &&
    (isChild ||
      isSessionStoppable({
        labels: conversation.labels,
        hostId: conversation.host_id,
        runnerId: conversation.runner_id,
      }));
  const canResume =
    !isArchived &&
    Boolean(conversation.host_id) &&
    runnerOnline === false &&
    !nativeCodingAgentForSubagentWrapper(conversation.labels[WRAPPER_LABEL_KEY]);
  const resume = useMutation({
    mutationFn: async () => {
      const result = await retrySession(conversation.id);
      if (!result.recovered) throw new Error("No recovery was performed; refresh and try again");
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["session", conversation.id] });
      navigate(`/c/${conversation.id}?view=terminal`);
    },
    onError: (error) => toast.error(`Couldn't resume the session: ${error.message}`),
  });
  const soundsMuted = soundAccount.mutedSessionIds.includes(conversation.id);
  const canAddAgent = !isArchived && info !== "loading" && info.sibling_sessions;
  const addAgentPath = `/?sibling=${encodeURIComponent(conversation.id)}`;
  const label = conversationDisplayLabel(conversation);
  // Mobile taps need a bigger target than the dense desktop row. The pin
  // control's own row height lives in `withPinControl`, so a row this menu did
  // not build still fits it.
  const itemClass = cn("mobile-touch-target", isMobile && "gap-2.5 px-2.5 py-2");
  // Share and Agent info reach this menu on mobile from the header's legacy
  // Share · Agent info menu, which reported them under these ids. Keep
  // emitting the same ones so the metric series stays continuous, and only on
  // mobile — the desktop kebab is a different surface.
  const trackMobile = (componentId: string) => {
    if (isMobile) trackClick(componentId, "button");
  };
  const gitBranch = conversation.git_branch ?? null;
  // The directory a branch cleanup removes: the recorded worktree, else the
  // session's launch directory. Shown in the delete offer; the gate above
  // stays the recorded branch.
  const branchWorktree = gitBranch !== null ? effectiveWorktree(conversation) : null;

  currentConversationIdRef.current = conversation.id;
  currentLocationRef.current = location;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (previousConversationId.current === conversation.id) return;
    previousConversationId.current = conversation.id;
    setMenuOpen(false);
    setProjectPickerOpen(false);
    setRenameOpen(false);
    setDeleteOpen(false);
    setStopOpen(false);
    setWorktreeDetailsOpen(false);
    setDeleteBranch(false);
    setAutomationOpen(false);
    setDiscussionOpen(false);
  }, [conversation.id]);

  useAddSiblingSessionHotkey(() => navigate(addAgentPath), !!canAddAgent);

  const closeMenu = () => {
    setMenuOpen(false);
    setProjectPickerOpen(false);
  };

  const handleProjectSelect = (project: string) => {
    closeMenu();
    moveToProject.mutate({ id: conversation.id, project });
  };

  const confirmDelete = async () => {
    setDeleteOpen(false);
    setDeleteBranch(false);
    // "Delete both": the automation first, so no run starts from a missing session.
    if (automationSourceOf === null) {
      if (location.pathname === `/c/${conversation.id}`) navigate("/", { replace: true });
    } else if (!(await deleteSourceAutomations([automationSourceOf], [conversation.id]))) {
      toast.error("Couldn't delete the automation, so the session was kept");
      return;
    }
    deleteConversation.mutate({
      id: conversation.id,
      deleteBranch: gitBranch !== null && deleteBranch,
    });
  };

  const exportConversation = async () => {
    try {
      const jsonl = await exportSessionTranscript(conversation.id);
      triggerBrowserDownload(
        new Blob([jsonl], { type: "application/jsonl" }),
        `${conversation.id}.jsonl`,
      );
    } catch {
      toast.error("Export failed");
    }
  };

  const copySessionId = async () => {
    try {
      await copyText(conversation.id);
      toast.success("Session ID copied");
    } catch {
      toast.error("Couldn't copy session ID");
    }
  };

  const archiveConversation = () => {
    // The local ref closes the same-tick gap before React Query's isPending
    // state reaches the menu, while the disabled state communicates progress
    // and blocks later duplicate selections.
    if (archiveRequestRef.current || archive.isPending) return;
    closeMenu();
    if (isArchived) {
      // Unarchiving keeps the user on the session — no redirect home and no
      // Undo toast (mirrors the sidebar row's Unarchive).
      archive.mutate({ id: conversation.id, archived: false });
      return;
    }
    archivePrompt.requestArchive([conversation], (keepWorktreeIds, mode) => {
      void archiveNow(keepWorktreeIds.has(conversation.id), mode);
    });
  };

  const archiveNow = async (keepWorktree: boolean, worktreeArchiveMode?: ArchiveWorktreeMode) => {
    if (!mountedRef.current || currentConversationIdRef.current !== conversation.id) return;
    if (archiveRequestRef.current || archive.isPending) return;
    archiveRequestRef.current = true;
    setArchivePending(true);
    const requestedConversationId = conversation.id;
    const requestedLocation = location;

    try {
      await archive.mutateAsync({
        id: requestedConversationId,
        archived: true,
        keepWorktree,
        ...(worktreeArchiveMode ? { worktreeArchiveMode } : {}),
      });
    } catch {
      // useArchiveConversation owns the error toast and optimistic-cache
      // rollback. Staying on this route makes the restored session usable.
      return;
    } finally {
      archiveRequestRef.current = false;
      if (mountedRef.current) setArchivePending(false);
    }

    // The Undo toast survives this menu unmounting when an Agents row leaves
    // the active tree after its archive succeeds.
    showArchiveUndoToast(queryClient, [conversation], navigate);

    // A completed request must not pull the user away from a destination they
    // chose while it was in flight, nor from a newer active session rendered
    // into this same header instance.
    const activeLocation = currentLocationRef.current;
    if (
      !mountedRef.current ||
      currentConversationIdRef.current !== requestedConversationId ||
      activeLocation.pathname !== `/c/${requestedConversationId}` ||
      activeLocation.key !== requestedLocation.key ||
      activeLocation.pathname !== requestedLocation.pathname ||
      activeLocation.search !== requestedLocation.search ||
      activeLocation.hash !== requestedLocation.hash
    ) {
      return;
    }

    leaveSessionView("archive", { conversation, source: "header_menu", navigate, queryClient });
  };

  const togglePin = () =>
    isPinned
      ? unpinWithUndo(queryClient, togglePinned.mutateAsync, conversation.id, conversation)
      : togglePinned.mutate({ id: conversation.id, pinned: true });
  // Desktop Session → Pin (⌥⌘P), Archive (⇧⌘A) and Fork (⌥⌘F) act on the session shown here.
  // Like the menu item, Pin waits out a pending pin write (from any row).
  useDesktopCommand("toggle-pin-session", pinSaving || !canPin ? null : togglePin, {
    active: isPinned,
  });
  useDesktopCommand("archive-session", archiveConversation, { active: isArchived });
  useDesktopCommand("fork-session", canFork && !forkDisabledReason ? onFork : null);
  const desktopShortcuts = supportsDesktopCommands();
  const addSiblingKeys = useRegistryShortcutKeys("session.addSibling");
  const pinKeys = useRegistryShortcutKeys("session.pin");
  const forkKeys = useRegistryShortcutKeys("session.fork");
  const archiveKeys = useRegistryShortcutKeys("session.archive");
  const findKeys = useRegistryShortcutKeys("find.open");
  const runOpenSessionCommand = (id: OpenSessionCommandId) => {
    switch (id) {
      case "add-nested-agent":
        navigate(addAgentPath);
        return;
      case "pin":
      case "unpin":
        togglePin();
        return;
      case "share":
        onShare();
        return;
      case "fork":
        onFork();
        return;
      case "export":
        void exportConversation();
        return;
      case "rename":
        setRenameOpen(true);
        return;
      case "mark-unread":
        markConversationUnread(conversation.id, conversation.updated_at);
        return;
      case "create-automation":
        setAutomationOpen(true);
        return;
      case "archive":
      case "unarchive":
        archiveConversation();
        return;
      case "delete":
        setDeleteOpen(true);
        return;
    }
  };
  // ⌘K offers these same items for the session shown here.
  useOpenSessionPaletteCommands({
    conversationId: conversation.id,
    facts: {
      canAddAgent: canAddAgent === true,
      pinnable: canPin,
      pinned: isPinned,
      pinSaving,
      canShare,
      shareDisabledReason: shareDisabled
        ? (shareDisabledReason ?? "Sharing is unavailable.")
        : undefined,
      canFork,
      forkDisabledReason,
      canMarkUnread: canFlagUnread(conversation),
      canCreateAutomation,
      archived: isArchived,
      desktopShortcuts,
    },
    onRun: runOpenSessionCommand,
  });

  // The menu's own rows, each declared once. The same node renders either in
  // the pinned group or in its usual place, and the surface draws the pin
  // control beside whichever copy shows.
  const sessionRows: PinnableMenuRow[] = [
    ...(canAddAgent
      ? [
          menuRow(
            "add-nested-agent",
            "Add nested agent",
            () => (
              <DropdownMenuItem
                data-testid="add-sibling-session"
                className={itemClass}
                aria-keyshortcuts={
                  addSiblingKeys.length ? shortcutAriaKeys("session.addSibling") : undefined
                }
                onSelect={() => navigate(addAgentPath)}
              >
                <PlusIcon className="size-3.5" />
                Add nested agent
              </DropdownMenuItem>
            ),
            // The rule that separated the nested-agent action from the session
            // actions; a pinned copy brings none (the group has its own).
            { dividerAfter: true },
          ),
        ]
      : []),
    ...(canPin
      ? [
          menuRow("session-pin", "session", () => (
            <DropdownMenuItem
              data-testid="header-pin-conversation"
              className={itemClass}
              disabled={pinSaving}
              onSelect={togglePin}
            >
              {isPinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
              {isPinned ? "Unpin" : "Pin"}
              {desktopShortcuts && <CompactShortcutKeys keys={pinKeys} className="ml-auto pl-4" />}
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(canShare
      ? [
          menuRow("share", "Share", () => (
            <DropdownMenuItem
              data-testid="header-share-conversation"
              className={itemClass}
              disabled={shareDisabled}
              title={shareDisabledReason}
              onSelect={
                shareDisabled
                  ? undefined
                  : () => {
                      trackMobile("chat.header.mobile_share");
                      onShare();
                    }
              }
            >
              <ShareIcon className="size-3.5" />
              Share
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(canFork
      ? [
          menuRow("fork", "Fork", () => (
            <SessionActionMenuItem
              data-testid="header-fork-conversation"
              disabledReason={forkDisabledReason}
              className={itemClass}
              onSelect={onFork}
            >
              <GitForkIcon className="size-3.5" />
              Fork
              {desktopShortcuts && <CompactShortcutKeys keys={forkKeys} className="ml-auto pl-4" />}
            </SessionActionMenuItem>
          )),
        ]
      : []),
    ...(onFindInChat
      ? [
          menuRow("find-in-chat", "Find in chat", () => (
            <DropdownMenuItem
              data-testid="header-find-in-chat"
              className={itemClass}
              aria-keyshortcuts={shortcutAriaKeys("find.open")}
              onSelect={() => {
                pendingFindInChatRef.current = true;
                trackClick("chat.header.find", "button");
                onFindInChat(triggerRef.current);
              }}
            >
              <SearchIcon className="size-3.5" />
              Find in chat
              {!isMobile && <CompactShortcutKeys keys={findKeys} className="ml-auto pl-4" />}
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(spaceChoices.data !== undefined && spaceChoices.data.length > 0
      ? [
          menuRow("show-space", "Show space…", () => (
            <DropdownMenuSub>
              <DropdownMenuSubTrigger data-testid="header-show-space" className="whitespace-nowrap">
                <PanelsTopLeftIcon className="size-3.5" />
                Show space…
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent className="min-w-56">
                {spaceChoices.data.map((space) => (
                  <DropdownMenuItem
                    key={space.id}
                    data-testid="header-show-space-item"
                    onSelect={() => void revealSpace(space)}
                  >
                    <span className="min-w-0 truncate">{space.name}</span>
                    {!space.shown && (
                      <span className="ml-auto pl-4 text-muted-foreground">Hidden</span>
                    )}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          )),
        ]
      : []),
    menuRow("export", "Export", () => (
      <DropdownMenuItem
        data-testid="header-export-conversation"
        className={itemClass}
        onSelect={() => void exportConversation()}
      >
        <DownloadIcon className="size-3.5" />
        Export
      </DropdownMenuItem>
    )),
    menuRow("instructions", "View instructions", () => (
      <DropdownMenuItem
        data-testid="header-view-instructions"
        className={itemClass}
        onSelect={() =>
          navigate(`/settings/instructions?session=${encodeURIComponent(conversation.id)}`)
        }
      >
        <FileTextIcon className="size-3.5" />
        View instructions
      </DropdownMenuItem>
    )),
    ...(surface === "header" && receiveAnnotations
      ? [
          menuRow("receive-annotations", interfaceText("annotationReceiveLabel"), (withPin) => (
            <ReceiveAnnotationsMenuItem
              state={receiveAnnotations}
              className={cn(itemClass, withPin && PIN_TRAILING_PADDING)}
            />
          )),
        ]
      : []),
    ...(showPeerMessages && onPeerMessages
      ? [
          menuRow("peer-messages", "Peer messages", () => (
            <DropdownMenuItem
              data-testid="header-peer-messages"
              className={itemClass}
              onSelect={onPeerMessages}
            >
              <MessageCircleIcon className="size-3.5" />
              Peer messages
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(hasAgentInfo && onAgentInfo
      ? [
          menuRow("agent-info", "Agent info", () => (
            <DropdownMenuItem
              data-testid="header-agent-info"
              className={itemClass}
              onSelect={() => {
                trackMobile("chat.header.mobile_agent_info");
                onAgentInfo();
              }}
            >
              <InfoIcon className="size-3.5" />
              Agent info
            </DropdownMenuItem>
          )),
        ]
      : []),
    menuRow("worktree", "Worktree details", () => (
      <DropdownMenuItem
        data-testid="header-worktree-details"
        className={itemClass}
        onSelect={() => setWorktreeDetailsOpen(true)}
      >
        <InfoIcon className="size-3.5" /> Worktree details
      </DropdownMenuItem>
    )),
    // Rename is also reachable on desktop by clicking the breadcrumb title
    // (HeaderTitle); on mobile the native shells hide the breadcrumb, so this
    // menu is the sole entry point.
    menuRow("rename", "Rename", () => (
      <DropdownMenuItem
        data-testid="header-rename-conversation"
        className={itemClass}
        disabled={!canManage}
        title={canManage ? undefined : "Only the session owner can rename this session"}
        onSelect={() => setRenameOpen(true)}
      >
        <PencilIcon className="size-3.5" />
        Rename
      </DropdownMenuItem>
    )),
    ...(canFlagUnread(conversation)
      ? [
          readState.explicitlyUnread || readState.unseen
            ? menuRow("mark-unread", "Mark as read", () => (
                <DropdownMenuItem
                  data-testid="header-mark-read-conversation"
                  className={itemClass}
                  onSelect={() => markConversationRead(conversation.id, conversation.updated_at)}
                >
                  <MailOpenIcon className="size-3.5" /> Mark as read
                </DropdownMenuItem>
              ))
            : menuRow("mark-unread", "Mark as unread", () => (
                <DropdownMenuItem
                  data-testid="header-mark-unread-conversation"
                  className={itemClass}
                  onSelect={() => markConversationUnread(conversation.id, conversation.updated_at)}
                >
                  <MailIcon className="size-3.5" /> Mark as unread
                </DropdownMenuItem>
              )),
        ]
      : []),
    ...(surface === "row"
      ? [
          menuRow("copy-session-id", "Copy session ID", () => (
            <DropdownMenuItem
              data-testid="header-copy-session-id"
              className={itemClass}
              onSelect={() => void copySessionId()}
            >
              <CopyIcon className="size-3.5" /> Copy session ID
            </DropdownMenuItem>
          )),
          menuRow("sounds", soundsMuted ? "Unmute sounds" : "Mute sounds", () => (
            <DropdownMenuItem
              data-testid="header-toggle-session-sounds"
              className={itemClass}
              onSelect={() => {
                const preferences = readSoundAlertPreferences();
                const mutedSessionIds = preferences.mutedSessionIds.includes(conversation.id)
                  ? preferences.mutedSessionIds.filter((id) => id !== conversation.id)
                  : [...preferences.mutedSessionIds, conversation.id];
                writeSoundAlertPreferences({ ...preferences, mutedSessionIds });
              }}
            >
              {soundsMuted ? (
                <BellIcon className="size-3.5" />
              ) : (
                <BellOffIcon className="size-3.5" />
              )}
              {soundsMuted ? "Unmute sounds" : "Mute sounds"}
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(isChild
      ? [
          menuRow("open-in-panel", "Open in panel", () => (
            <DropdownMenuItem
              data-testid="header-open-in-panel"
              className={itemClass}
              onSelect={() => {
                useChatStore.setState({
                  sideChatToOpen: {
                    childId: conversation.id,
                    parentId: conversation.parent_session_id!,
                  },
                });
                if (location.pathname !== `/c/${conversation.parent_session_id}`)
                  navigate(`/c/${conversation.parent_session_id}`);
              }}
            >
              <PanelRightOpenIcon className="size-3.5" /> Open in panel
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(canCreateAutomation
      ? [
          menuRow("automation", "Create automation", () => (
            <DropdownMenuItem
              data-testid="header-create-automation"
              className={itemClass}
              onSelect={() => setAutomationOpen(true)}
            >
              <ClockPlusIcon className="size-3.5" />
              Create automation
            </DropdownMenuItem>
          )),
        ]
      : []),
    // Move to project is also reachable on desktop via the breadcrumb's folder
    // tag (HeaderProjectTag); on mobile the native shells hide the breadcrumb,
    // so this menu is the sole entry point.
    ...(!isChild && !isIndentedSibling(conversation)
      ? [
          menuRow("move", currentProject ? "Move session" : "Add to project", () =>
            isMobile ? (
              // Mobile has no room for a side flyout, so this item swaps the menu
              // body to the project picker in place (see the `projectPickerOpen`
              // branch).
              <DropdownMenuItem
                data-testid="header-move-to-project"
                className={cn("whitespace-nowrap", itemClass)}
                onSelect={(event) => {
                  event.preventDefault();
                  setProjectPickerOpen(true);
                }}
              >
                <FolderInputIcon className="size-3.5" />
                {currentProject ? "Move session" : "Add to project"}
              </DropdownMenuItem>
            ) : (
              <DropdownMenuSub>
                <DropdownMenuSubTrigger
                  data-testid="header-move-to-project"
                  className="whitespace-nowrap"
                >
                  <FolderInputIcon className="size-3.5" />
                  {currentProject ? "Move session" : "Add to project"}
                </DropdownMenuSubTrigger>
                {/* A native submenu flyout — no separate popover layer, so no
                  open/dismiss race with the parent menu. */}
                <DropdownMenuSubContent className="min-w-56">
                  <ProjectPicker currentProject={currentProject} onSelect={handleProjectSelect} />
                </DropdownMenuSubContent>
              </DropdownMenuSub>
            ),
          ),
        ]
      : []),
  ];

  const tailRows: PinnableMenuRow[] = [
    ...(canResume
      ? [
          menuRow("resume", "Resume session", () => (
            <DropdownMenuItem
              data-testid="header-resume-session"
              className={itemClass}
              disabled={!canManage || resume.isPending}
              title={canManage ? undefined : "Only the session owner can resume this session"}
              onSelect={() => resume.mutate()}
            >
              <PlayIcon className="size-3.5" /> {resume.isPending ? "Resuming…" : "Resume session"}
            </DropdownMenuItem>
          )),
        ]
      : []),
    ...(surface === "row" && canStop
      ? [
          menuRow("stop", "Stop session", () => (
            <DropdownMenuItem
              data-testid="header-stop-session"
              className={itemClass}
              disabled={!canManage}
              title={canManage ? undefined : "Only the session owner can stop this session"}
              onSelect={() => setStopOpen(true)}
            >
              <CircleStopIcon className="size-3.5" /> Stop session
            </DropdownMenuItem>
          )),
        ]
      : []),
  ];

  const workspaceRows = workspaceItems ?? [];
  // Archive and Delete stay where they are: they end the session, so they are
  // never offered at the top of the menu.
  const fixedTailItems = (
    <>
      <DropdownMenuItem
        data-testid="header-archive-conversation"
        className={itemClass}
        disabled={!canManage || archivePending || archive.isPending}
        title={
          canManage ? undefined : "Only the session owner can archive or unarchive this session"
        }
        onSelect={archiveConversation}
      >
        {isArchived ? (
          <ArchiveRestoreIcon className="size-3.5" />
        ) : (
          <ArchiveIcon className="size-3.5" />
        )}
        {isArchived ? "Unarchive" : "Archive"}
        {desktopShortcuts && <CompactShortcutKeys keys={archiveKeys} className="ml-auto pl-4" />}
      </DropdownMenuItem>
      <DropdownMenuItem
        data-testid="header-delete-conversation"
        className={itemClass}
        variant="destructive"
        disabled={!canManage}
        title={canManage ? undefined : "Only the session owner can delete this session"}
        onSelect={() => setDeleteOpen(true)}
      >
        <Trash2Icon className="size-3.5" />
        Delete this session
      </DropdownMenuItem>
    </>
  );

  // Pinning is a phone affordance: the desktop kebab keeps its order and shows
  // no toggles.
  const pinnedIds = isMobile ? mobileMenuPins : [];
  const pinnedSet = new Set<MobileMenuPinId>(pinnedIds);
  const allRows = [...sessionRows, ...workspaceRows, ...tailRows];
  const orderedPinnedRows: PinnableMenuRow[] = [];
  for (const id of pinnedIds) {
    const row = allRows.find((candidate) => candidate.id === id);
    if (row) orderedPinnedRows.push(row);
  }
  const renderRow = (row: PinnableMenuRow): ReactNode => (
    <Fragment key={row.id}>
      {withPinControl(
        isMobile ? (
          <MobileMenuPinToggle
            itemId={row.id}
            label={row.label}
            pinned={pinnedSet.has(row.id)}
            autoFocus={pendingPinFocus === row.id}
            onToggle={() => {
              setPendingPinFocus(row.id);
              toggleMobileMenuPin(row.id);
            }}
          />
        ) : null,
        row.render(isMobile),
      )}
    </Fragment>
  );
  const renderUnpinned = (rows: PinnableMenuRow[]) =>
    rows
      .filter((row) => !pinnedSet.has(row.id))
      .flatMap((row) => [
        renderRow(row),
        ...(row.dividerAfter ? [<DropdownMenuSeparator key={`${row.id}-divider`} />] : []),
      ]);

  const mainItems = (
    <>
      {/* Chat/Terminal renders its own trailing separator, and leads because
          the pinned group sits right after it — or first when a session has
          no switcher. */}
      {viewItems}
      {orderedPinnedRows.length > 0 && (
        <>
          {orderedPinnedRows.map(renderRow)}
          <DropdownMenuSeparator />
        </>
      )}
      {renderUnpinned(sessionRows.filter((row) => row.id === "add-nested-agent"))}
      {canDiscuss && (
        <DropdownMenuItem className={itemClass} onSelect={() => setDiscussionOpen(true)}>
          <MessagesSquareIcon className="size-3.5" />
          发起讨论…
        </DropdownMenuItem>
      )}
      {openSessionWindow && !isOwnSessionWindow(conversation.id, conversation.id) && (
        <DropdownMenuItem
          data-testid="header-open-session-window"
          className={itemClass}
          onSelect={() => openSessionWindow(conversation.id)}
        >
          <AppWindowIcon className="size-3.5" />
          Open in new window
        </DropdownMenuItem>
      )}
      {renderUnpinned(sessionRows.filter((row) => row.id !== "add-nested-agent"))}
      {workspaceRows.some((row) => !pinnedSet.has(row.id)) && (
        <>
          <DropdownMenuSeparator />
          {renderUnpinned(workspaceRows)}
        </>
      )}
      <DropdownMenuSeparator />
      {renderUnpinned(tailRows)}
      {fixedTailItems}
    </>
  );

  return (
    <>
      <DropdownMenu
        open={menuOpen}
        // Radix's modal mode sets `pointer-events: none` on <body> while the
        // menu is open, leaving the menu as the only touch target on screen.
        // Browser touch-target adjustment then snaps outside taps near the
        // menu onto it, so on a phone the menu can't be dismissed. Non-modal
        // keeps the page interactive, so an outside tap lands on real content
        // and dismisses the menu.
        modal={!isMobile}
        onOpenChange={(open) => {
          if (open) pendingFindInChatRef.current = false;
          setMenuOpen(open);
          if (!open) setProjectPickerOpen(false);
        }}
      >
        <DropdownMenuTrigger asChild>
          {trigger ?? (
            <MobileHeaderButton
              ref={triggerRef}
              type="button"
              variant="ghost"
              size={isMobile ? "icon" : "icon-xs"}
              aria-label="Conversation actions"
              data-testid="header-conversation-actions"
              className="mobile-touch-target shrink-0 border-none text-muted-foreground hover:text-foreground max-md:size-11"
            >
              <EllipsisIcon className={isMobile ? "size-5" : "size-3.5"} />
            </MobileHeaderButton>
          )}
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align={isMobile ? "end" : "start"}
          collisionPadding={isMobile ? 16 : undefined}
          onCloseAutoFocus={(event) => {
            if (!pendingFindInChatRef.current) return;
            pendingFindInChatRef.current = false;
            // Keep focus in the opened find bar instead of restoring the trigger;
            // desktop modal menus also trap focus during onSelect, so focus the find input
            // once the menu's focus scope tears down.
            event.preventDefault();
            const findInput = document.querySelector<HTMLInputElement>(
              '[data-testid="chat-find-bar"] input',
            );
            findInput?.focus();
            findInput?.select();
          }}
          className={cn(
            "min-w-56",
            MOBILE_GLASS_SURFACE,
            isMobile && "w-[calc(100vw-2rem)] max-w-[calc(100vw-2rem)]",
          )}
        >
          {isMobile && !projectPickerOpen && (
            <SessionMenuHeader title={label} workingDirectory={workingDirectory} />
          )}
          {projectPickerOpen ? (
            <>
              <DropdownMenuItem
                data-testid="header-project-picker-back"
                className={itemClass}
                onSelect={(event) => {
                  event.preventDefault();
                  setProjectPickerOpen(false);
                }}
              >
                <ChevronLeftIcon className="size-3.5" />
                Back
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <ProjectPicker currentProject={currentProject} onSelect={handleProjectSelect} />
            </>
          ) : (
            mainItems
          )}
        </DropdownMenuContent>
      </DropdownMenu>

      {archivePrompt.dialog}
      {canDiscuss && discussionOpen && (
        <DiscussionSetupDialog
          key={conversation.id}
          starter={conversation}
          close={() => setDiscussionOpen(false)}
        />
      )}
      {worktreeDetailsOpen && (
        <WorktreeDetailsDialog
          sessionId={conversation.id}
          open={worktreeDetailsOpen}
          onOpenChange={setWorktreeDetailsOpen}
        />
      )}
      <Dialog open={stopOpen} onOpenChange={setStopOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Stop session?</DialogTitle>
            <DialogDescription>
              This stops <span className="font-medium">{label}</span>. Its conversation and history
              are kept.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setStopOpen(false)}>
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              data-testid="header-stop-session-confirm"
              disabled={stopSession.isPending}
              onClick={() => {
                setStopOpen(false);
                stopSession.mutate(conversation.id, {
                  onError: () => toast.error("Couldn't stop the session"),
                });
              }}
            >
              Stop session
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {automationOpen && (
        <CreateAutomationFromSessionDialog
          conversation={conversation}
          open
          onOpenChange={setAutomationOpen}
        />
      )}
      <RenameSessionDialog
        conversation={conversation}
        open={renameOpen}
        onOpenChange={setRenameOpen}
        inputTestId="header-rename-conversation-input"
      />

      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          setDeleteOpen(open);
          if (!open) setDeleteBranch(false);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {automationSourceOf !== null ? "Delete session and automation?" : "Delete session?"}
            </DialogTitle>
            <DialogDescription>
              <span className="font-medium break-all">{label}</span> and all of its history will be
              removed. This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          {deleteCommentsLine !== null && (
            <p className="text-sm text-muted-foreground">{deleteCommentsLine}</p>
          )}
          {automationSourceOf !== null && (
            <AutomationSourceDeleteNotice
              taskId={automationSourceOf}
              onNavigate={() => {
                setDeleteOpen(false);
                setDeleteBranch(false);
              }}
            />
          )}
          {gitBranch !== null && (
            <div className="flex flex-col gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-3">
              <p className="text-sm text-muted-foreground">
                Optionally clean up the git worktree. These actions are{" "}
                <span className="font-semibold text-destructive">irreversible</span>.
              </p>
              <label className="flex cursor-pointer items-start gap-2 text-ui">
                <input
                  type="checkbox"
                  data-testid="header-delete-branch-checkbox"
                  checked={deleteBranch}
                  onChange={(event) => setDeleteBranch(event.target.checked)}
                  className="mt-0.5 size-4 shrink-0 accent-destructive"
                />
                <GitBranchIcon className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
                <span className="min-w-0">
                  Delete local branch{" "}
                  <code className="break-all rounded bg-muted px-1 py-0.5 text-sm">
                    {gitBranch}
                  </code>
                  {branchWorktree !== null && (
                    <span
                      data-testid="header-delete-branch-worktree-path"
                      className="mt-0.5 block break-all font-mono text-xs text-muted-foreground"
                    >
                      {branchWorktree}
                    </span>
                  )}
                </span>
              </label>
            </div>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={deleteConversation.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => void confirmDelete()}
              disabled={deleteConversation.isPending}
            >
              {automationSourceOf !== null ? "Delete both" : "Delete"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
