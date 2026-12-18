import { type FilePosition, FileViewerContext, type OpenFileOptions } from "./FileViewerContext";
import {
  BotIcon,
  ArchiveIcon,
  CheckIcon,
  ChevronDownIcon,
  EllipsisIcon,
  GlobeIcon,
  MaximizeIcon,
  MessagesSquareIcon,
  MinimizeIcon,
  PlusIcon,
  TerminalIcon,
  XIcon,
} from "lucide-react";
import { toast } from "sonner";
import {
  type CSSProperties,
  type KeyboardEvent,
  type ReactElement,
  type ReactNode,
  type RefObject,
  lazy,
  memo,
  startTransition,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { cn } from "@/lib/utils";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { PaneResizeHandle } from "@/components/PaneResizeHandle";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useRememberedPaneWidth } from "@/hooks/useRememberedPaneWidth";
import {
  CompactShortcutKeys,
  ESC_KEY,
  shortcutKeys,
  useKeyboardShortcutsVersion,
  useShortcutHint,
} from "@/components/KeyboardShortcut";
import { useDesktopCommand } from "@/lib/desktopCommands";

import {
  focusedBrowserView,
  measureBrowserContentWidth,
  onBrowserContentWidth,
} from "@/lib/nativeBridge";
import {
  type DefaultWorkspaceTab,
  defaultWorkspaceTabs,
  isDefaultWorkspaceTab,
  readDefaultWorkspaceTab,
  readPinnedWorkspaceTabs,
} from "@/lib/workspaceTabPreferences";
import {
  eventMatchesShortcutAction,
  isShortcutActionEnabled,
  ownsShortcutKey,
  resolveShortcutBindings,
  shortcutAriaKeys,
  type ShortcutActionId,
} from "@/lib/keyboardShortcutPreferences";
import { isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { BrowserPane } from "@/components/BrowserPane/BrowserPane";
import { ArchiveLibraryRail } from "@/components/archive/ArchiveLibraryRail";
import { classifyWorkspacePanelKind, type PanelKind } from "@/lib/panelKind";
import type { InlinePanelContent } from "@/hooks/useResizableInlinePanel";
import { browserViewId, useBrowserTabs } from "@/hooks/useBrowserTabs";
import { useInertRef } from "@/hooks/useInertRef";
import { useNewBrowserHotkey } from "@/hooks/useNewBrowserHotkey";
import { WorkspaceMaskPlaceholder, useMaskFocusPark } from "./WorkspaceMaskPlaceholder";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
import { useWorkspaceTabHotkeys } from "@/hooks/useWorkspaceTabHotkeys";
import { useSideChats } from "@/hooks/useSideChats";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { MobilePanelDrawer } from "./MobilePanelDrawer";
import { useFloatingPanesShown } from "./useFloatingPanes";
import { WorkspaceRailEdgeHandle, WorkspaceRailGutterHandle } from "./WorkspaceRailResizeHandle";
import { SUBAGENT_TAB_FALLBACK_LABEL, SubagentTabPane, useSubagentTabLabels } from "./SubagentTab";
import { type SubagentPanelOpener, SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { useChatStore } from "@/store/chatStore";
import { useCanStartSideChat } from "@/hooks/usePermissions";
import { supportsSideChat } from "@/lib/sideChat";
import { startSideChat, stopSideChat } from "./sideChatLifecycle";
import { subagentSessionIdFromTab } from "@/lib/subagentTabs";
import { useSessionAgent } from "@/hooks/useAgents";
import type { SessionLiveness } from "@/hooks/useSessionLiveness";
import {
  findAgentTerminal,
  terminalDisplayLabel,
  terminalTabKey,
  useCreateTerminal,
  useTerminals,
  type TerminalInfo,
} from "@/hooks/useTerminals";
import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";
import { ShellMenuEntry } from "./ShellMenuEntry";
import { FileTypeIcon } from "./FileTypeIcon";
import { sanitizeBrowserFaviconUrl } from "@/lib/sessionWorkspaceState";
import {
  revealWorkspaceTab,
  WorkspaceTabsScroller,
  type WorkspaceTabStripLayoutInfo,
} from "./WorkspaceTabsScroller";
import { FilesPanel } from "./FilesPanel";
import {
  DOCKED_FILE_TREE_MIN_WIDTH_PX,
  DOCKED_FILE_TREE_WIDTH_SPEC,
  shouldDockFileTree,
} from "./workspaceDockedFileTree";
import { resolveWorkspaceActiveView } from "./workspaceActiveView";
import { ContentSearchPanel } from "./ContentSearchPanel";
import { FileViewer } from "./FileViewer";
import { ResponsiveViewerSlot } from "./ResponsiveViewerSlot";
import { TasksPanel } from "./TasksPanel";
import { TASK_COUNT_COLOR, useTaskCount } from "@/hooks/useTaskCount";
import { SessionDescendantRuns } from "@/components/workflows/WorkflowRunRow";
import { PullRequestPanel } from "./PullRequestPanel";
import type { ChangedSort } from "./FlatFileList";
import { SubagentsPanel } from "./SubagentsPanel";
import { useTerminalStatuses } from "./useTerminalStatuses";
import { TerminalAgentAccess, useTerminalPasteBarControl } from "./TerminalAgentAccess";
import { useTerminalFirst } from "./TerminalFirstContext";
import type { RightRailTab } from "./railTabs";
import {
  WORKSPACE_PANEL_TABS,
  type WorkspacePanelTab,
  workspacePanelTabPresentation,
} from "./workspacePanelTabs";
import { Button } from "../components/ui/button";
import {
  SpaceFullScreenSlot,
  SpaceMobileDrawer,
  type SpaceRailNewItem,
  SpaceRailTabStrip,
  useSpaceRailTabState,
} from "@/spaces/ui/SpaceRailTabs";
import { SpaceOpenSessionButton } from "@/spaces/ui/SpaceOpenSessionButton";

const TerminalView = lazy(() =>
  import("@/components/blocks/TerminalView").then((m) => ({ default: m.TerminalView })),
);

function WorkspaceMenuShortcut({
  keys,
  className,
}: {
  keys: readonly string[];
  className?: string;
}) {
  return <CompactShortcutKeys keys={keys} className={className} />;
}

function workspaceTabActionId(tabNumber: number): ShortcutActionId | null {
  return tabNumber >= 1 && tabNumber <= 4
    ? (`selectWorkspaceTab${tabNumber}` as ShortcutActionId)
    : null;
}

export function WorkspaceTabTooltip({
  label,
  shortcut,
  className,
  open,
  onOpenChange,
  children,
}: {
  label: string;
  shortcut?: string | readonly string[];
  className?: string;
  /** Controlled open state; omitted, the tooltip manages its own. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactElement;
}) {
  useKeyboardShortcutsVersion();
  // A bound select-tab action replaces the two-step toggle+digit hint; with no
  // binding (the default) the digit only works after focusing the tab strip.
  const tabAction = shortcut ? workspaceTabActionId(Number(shortcut)) : null;
  const tabKeys = tabAction ? shortcutKeys(tabAction) : [];
  return (
    <Tooltip open={open} onOpenChange={onOpenChange}>
      <TooltipTrigger asChild>
        <span className={cn("inline-flex shrink-0", className)}>{children}</span>
      </TooltipTrigger>
      <TooltipContent
        side="bottom"
        shortcut={
          Array.isArray(shortcut)
            ? shortcut
            : shortcut
              ? tabKeys.length > 0
                ? [tabKeys]
                : [shortcutKeys("toggleWorkspaceSidebar"), [shortcut]]
              : undefined
        }
      >
        <span>{label}</span>
      </TooltipContent>
    </Tooltip>
  );
}

/** Outcome callbacks for a shell close, which first waits on the user's confirmation. */
export interface ShellCloseCallbacks {
  /** The user confirmed; the shells' kill requests are on their way. */
  onConfirmed?: () => void;
  /** The kill request for this shell's tab failed, so the tab stays. */
  onFailed?: (key: string) => void;
}

/** Close commands for an open tab; an absent command shows disabled. */
interface OpenTabCloseActions {
  close?: () => void;
  closeOthers?: () => void;
  closeAll?: () => void;
}

const NO_CLOSING_TERMINALS: readonly string[] = [];

/** Right-click commands for an open workspace tab, with optional tooltip on collapsed chips. */
function OpenTabMenu({
  actions,
  tooltip,
  children,
}: {
  actions: OpenTabCloseActions;
  tooltip?: string;
  children: ReactElement;
}) {
  return (
    <Tooltip>
      <ContextMenu>
        <TooltipTrigger asChild>
          <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
        </TooltipTrigger>
        <ContextMenuContent onCloseAutoFocus={(event) => event.preventDefault()}>
          <SuppressBrowserView />
          <ContextMenuItem disabled={!actions.close} onSelect={actions.close}>
            Close
          </ContextMenuItem>
          <ContextMenuSeparator />
          <ContextMenuItem disabled={!actions.closeOthers} onSelect={actions.closeOthers}>
            Close other tabs
          </ContextMenuItem>
          <ContextMenuItem disabled={!actions.closeAll} onSelect={actions.closeAll}>
            Close all tabs
          </ContextMenuItem>
        </ContextMenuContent>
      </ContextMenu>
      {tooltip ? (
        <TooltipContent side="bottom">
          <span>{tooltip}</span>
        </TooltipContent>
      ) : null}
    </Tooltip>
  );
}

// ---------------------------------------------------------------------------
// NewTabMenu — the "+" affordance in the tab strip. Opens a small dropdown
// ("Open new") to spin up a Shell as a rail tab. A single "Shell" item both
// launches and picks the type: clicking its label launches the remembered
// default (the last-picked type, else the first declared name), and the item
// names that default inline — "Shell (zsh)". When several types are declared,
// the same row carries a flyout (chevron) listing the OTHER types; picking one
// launches it and remembers it as the new default. Gated on the agent's spec
// declaring terminal access — renders nothing otherwise.
//
// The "Shell" item also reflects the session's liveness so opening a shell on
// a disconnected session isn't a silent 502:
//   - online / wakeable (runner_asleep, host_asleep, starting): the item stays
//     enabled — the server transparently reconnects the runner on create (see
//     `ensure_runner_connected`). While the create is in flight on a wakeable
//     session it reads "Reconnecting…" with a spinner, since the cold wake can
//     take tens of seconds.
//   - offline (host_offline, local_stranded): the web can't reconnect from the
//     browser (a CLI `omnigent host` / `--resume` is required), so the item is
//     disabled and labeled "Offline" — the chat reconnect banner owns recovery.
// ---------------------------------------------------------------------------

/** How the "Shell" item should behave given the session's liveness. */
type ShellConnectState = "ready" | "wakeable" | "offline";

function shellConnectState(liveness: SessionLiveness | undefined): ShellConnectState {
  switch (liveness?.kind) {
    case "host_offline":
    case "local_stranded":
      return "offline";
    case "runner_asleep":
    case "host_asleep":
    case "starting":
      return "wakeable";
    // online, unknown, or absent: treat as ready (never block on an
    // unresolved poll — matches useSessionLiveness's "assume online").
    default:
      return "ready";
  }
}

const NO_EXTRA_ITEMS: readonly SpaceRailNewItem[] = [];

function NewTabMenu({
  conversationId,
  panels,
  onOpenPanel,
  onOpenTerminal,
  onOpenBrowser,
  onOpen,
  onOpenSideChat,
  extraItems = NO_EXTRA_ITEMS,
  onCreateStart,
  onCreateError,
  liveness,
  canEdit = true,
  menuAlign,
}: {
  conversationId: string;
  panels: readonly DefaultWorkspaceTab[];
  onOpenPanel: (tab: DefaultWorkspaceTab) => void;
  /** Open a freshly-created terminal as a rail tab by its tab key. */
  onOpenTerminal: (key: string) => void;
  onOpenBrowser?: () => void;
  /** Called as the menu opens, before it takes focus, so its caller can note what had it. */
  onOpen?: () => void;
  /** Open a new side chat (a fork of this conversation) as a rail tab. Absent
   *  when the session can't host one (e.g. Codex uses its typed `/side`). */
  onOpenSideChat?: () => void;
  /** More tabs to open, after Side chat, such as a new space. */
  extraItems?: readonly SpaceRailNewItem[];
  /** Called when a shell create is initiated (before the POST resolves), so
   *  the shell can be focused as soon as its tab appears in the list. */
  onCreateStart?: () => void;
  /** Called when the shell create POST fails, so the caller can disarm the
   *  focus snapshot armed by ``onCreateStart``. */
  /** The create failed; *opened* is the shell tab opened early, if any. */
  onCreateError?: (opened?: TerminalInfo) => void;
  /** Open session's derived liveness — drives the "Shell" item's connect
   *  affordance. Absent is treated as ready. */
  liveness?: SessionLiveness;
  /** Whether the caller holds edit access to open a new shell. */
  canEdit?: boolean;
  /** Menu edge to line up with the trigger: "end" once "+" sits at the right edge. */
  menuAlign: "start" | "end";
}) {
  const { data: agent } = useSessionAgent(conversationId);
  const create = useCreateTerminal(conversationId);
  const newShellShortcut = useShortcutHint("newShell");
  const newBrowserShortcut = useShortcutHint("newBrowserTab");
  const connectState = shellConnectState(liveness);
  // Controlled so a launch can force the menu closed on select.
  const [menuOpen, setMenuOpen] = useState(false);
  const onMenuOpenChange = (open: boolean) => {
    if (open) onOpen?.();
    setMenuOpen(open);
  };
  // Shell access mirrors NewTerminalButton's gate: the agent's spec must
  // declare a non-empty ``terminals:`` block, and creation requires edit access.
  const declaredTerminals = agent?.terminals ?? [];
  const canOpenShell = canEdit && declaredTerminals.length > 0;
  if (
    !canOpenShell &&
    !onOpenBrowser &&
    !onOpenSideChat &&
    extraItems.length === 0 &&
    panels.length === 0
  )
    return null;

  const launchShell = (name: string, elevated = false) => {
    setMenuOpen(false);
    // Signal the create is starting so the shell gets focused the moment its
    // tab lands in the list — not only when this POST resolves. On a waking
    // (runner-asleep) session the POST can lag the tab's arrival by seconds;
    // ``onOpenTerminal`` on success is a backstop for when it's already open.
    onCreateStart?.();
    create.launch(name, {
      elevated,
      onOpen: (info) => onOpenTerminal(terminalTabKey(info)),
      onError: (error, opened) => {
        onCreateError?.(opened);
        toast.error(
          `Couldn't open ${elevated ? "an admin terminal" : "a shell"}: ${error.message}`,
        );
      },
    });
  };

  const shellDisabled = create.isPending || connectState === "offline";

  return (
    <DropdownMenu open={menuOpen} onOpenChange={onMenuOpenChange}>
      <WorkspaceTabTooltip label="Open new">
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Open new"
            className="size-6 shrink-0 text-muted-foreground hover:text-foreground"
          >
            <PlusIcon className="size-4" />
          </Button>
        </DropdownMenuTrigger>
      </WorkspaceTabTooltip>
      {/* min-w-44 floors the content wide enough for the longest item label
          ("Reconnecting…" + spinner, and the sub-trigger's chevron) — the
          default min-w-32 tracks the 32px "+" trigger and clips it. */}
      <DropdownMenuContent
        align={menuAlign}
        className="min-w-56"
        // On close, Radix restores focus to the "+" trigger, which re-opens its
        // tooltip for a frame before blur dismisses it — a visible flash after a
        // shell launch. Suppress the focus restore to keep the tooltip closed.
        onCloseAutoFocus={(e) => e.preventDefault()}
      >
        {/* Hide the native browser view while this menu is open so it doesn't
            paint over the dropdown (#3980). Only this rail menu needs it. */}
        <SuppressBrowserView />
        <DropdownMenuLabel>Open new</DropdownMenuLabel>
        {panels.map((tab) => {
          const { label, icon: Icon } = WORKSPACE_PANEL_TABS[tab];
          return (
            <DropdownMenuItem
              key={tab}
              onSelect={() => onOpenPanel(tab)}
              className="cursor-pointer"
            >
              <Icon className="size-4" />
              {label}
            </DropdownMenuItem>
          );
        })}
        {panels.length > 0 &&
          (onOpenBrowser || onOpenSideChat || extraItems.length > 0 || canOpenShell) && (
            <DropdownMenuSeparator />
          )}
        {onOpenBrowser && (
          <DropdownMenuItem onSelect={onOpenBrowser} className="cursor-pointer">
            <GlobeIcon className="size-4" />
            Browser
            <WorkspaceMenuShortcut keys={newBrowserShortcut.keys} className="ml-auto pl-4" />
          </DropdownMenuItem>
        )}
        {onOpenSideChat && (
          <DropdownMenuItem onSelect={onOpenSideChat} className="cursor-pointer">
            <MessagesSquareIcon className="size-4" />
            Side chat
          </DropdownMenuItem>
        )}
        {extraItems.map(({ key, label, detail, icon: Icon, onSelect }) => (
          <DropdownMenuItem key={key} onSelect={onSelect} className="cursor-pointer">
            <Icon className="size-4" />
            <span className="min-w-0 truncate">{label}</span>
            {detail && <span className="ml-auto pl-4 text-muted-foreground">{detail}</span>}
          </DropdownMenuItem>
        ))}
        {canOpenShell && (
          <ShellMenuEntry
            conversationId={conversationId}
            onCreated={onOpenTerminal}
            disabled={shellDisabled}
            status={
              connectState === "offline"
                ? "Offline"
                : create.isPending && connectState === "wakeable"
                  ? "Reconnecting…"
                  : undefined
            }
            onDefaultOpen={launchShell}
            shortcut={<WorkspaceMenuShortcut keys={newShellShortcut.keys} />}
          />
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Site favicon for a browser tab, allowing only safe bounded data:image URIs with globe fallback. */
function BrowserTabFavicon({ url }: { url?: string }) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const safeDataUrl = sanitizeBrowserFaviconUrl(url);
  if (!safeDataUrl || failedUrl === safeDataUrl) {
    return <GlobeIcon className="size-4 shrink-0" />;
  }
  return (
    <img
      src={safeDataUrl}
      alt=""
      aria-hidden
      className="size-4 shrink-0 rounded-xs object-contain"
      onError={() => setFailedUrl(safeDataUrl)}
    />
  );
}

/**
 * Shared tab-strip item for all open workspace tabs. When `collapsed` is true,
 * renders as a 24x24 square icon chip with a styled tooltip on hover/focus.
 */
function WorkspaceStripTab({
  label,
  tooltip,
  icon,
  active,
  collapsed,
  hidden = false,
  showMoreAction,
  closable,
  closing = false,
  mode,
  tabRef,
  closeActions,
  onSelect,
  onClose,
}: {
  label: string;
  tooltip: string;
  icon: ReactNode;
  active: boolean;
  collapsed: boolean;
  hidden?: boolean;
  showMoreAction: boolean;
  closable: boolean;
  closing?: boolean;
  mode: "container-button" | "inner-tab";
  tabRef?: RefObject<HTMLDivElement | null>;
  closeActions: OpenTabCloseActions;
  onSelect: () => void;
  onClose?: () => void;
}) {
  const hasMenuActions = Boolean(
    closeActions.close || closeActions.closeOthers || closeActions.closeAll,
  );
  const actions = !collapsed ? (
    <span className="flex shrink-0 items-center gap-0.5">
      {active && showMoreAction && hasMenuActions && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              aria-label={`More actions for ${label}`}
              title="Tab actions"
              className="flex size-4 shrink-0 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-0 focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
              onClick={(event) => event.stopPropagation()}
            >
              <EllipsisIcon className="size-3.5" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <SuppressBrowserView />
            <DropdownMenuItem disabled={!closeActions.close} onSelect={closeActions.close}>
              Close
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              disabled={!closeActions.closeOthers}
              onSelect={closeActions.closeOthers}
            >
              Close other tabs
            </DropdownMenuItem>
            <DropdownMenuItem disabled={!closeActions.closeAll} onSelect={closeActions.closeAll}>
              Close all tabs
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
      {closable && onClose && (
        <button
          type="button"
          aria-label={`Close ${label}`}
          className="flex size-4 shrink-0 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-0 focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          onClick={(event) => {
            event.stopPropagation();
            onClose();
          }}
        >
          <XIcon className={mode === "container-button" ? "size-4" : "size-3"} />
        </button>
      )}
    </span>
  ) : null;

  const baseClass = cn(
    "group/tab relative flex h-[24px] min-w-0 shrink-0 overflow-hidden items-center rounded-md text-ui font-medium leading-5",
    "transition-[width,background-color,color,border-color] duration-180 ease-[cubic-bezier(0.2,0,0,1)] motion-reduce:transition-none",
    collapsed
      ? "w-6 justify-center gap-0 px-0 border border-border/50 bg-[color-mix(in_srgb,var(--foreground)_4%,transparent)] hover:border-border"
      : cn("max-w-[320px] gap-[6px] px-2", mode === "container-button" && "justify-center"),
    active
      ? "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground"
      : "text-muted-foreground hover:bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] hover:text-foreground",
    closing ? "pointer-events-none opacity-50" : mode === "container-button" && "cursor-pointer",
  );

  const useStyledChipTooltip = collapsed && !hidden;
  const element =
    mode === "container-button" ? (
      <div
        data-workspace-tab
        data-collapsed-chip={collapsed ? "true" : undefined}
        data-tab-title={tooltip}
        ref={tabRef}
        role="button"
        tabIndex={closing ? -1 : 0}
        aria-current={active}
        aria-busy={closing || undefined}
        aria-label={collapsed ? label : undefined}
        title={useStyledChipTooltip ? undefined : tooltip}
        onClick={() => !closing && onSelect()}
        onAuxClick={(event) => {
          if (event.button === 1 && !closing && closable && onClose) {
            event.preventDefault();
            onClose();
          }
        }}
        onKeyDown={(event) => {
          if (event.target !== event.currentTarget) return;
          if (!closing && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            onSelect();
          }
        }}
        className={cn(
          baseClass,
          "focus-visible:outline-0 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
        )}
      >
        {icon}
        <span className={cn("min-w-0 flex-1 truncate", collapsed && "sr-only")}>{label}</span>
        {actions}
      </div>
    ) : (
      <div
        data-workspace-tab
        data-collapsed-chip={collapsed ? "true" : undefined}
        data-tab-title={tooltip}
        ref={tabRef}
        className={baseClass}
      >
        <button
          type="button"
          role="tab"
          aria-label={label}
          aria-selected={active}
          title={useStyledChipTooltip ? undefined : tooltip}
          className={cn(
            "flex min-w-0 flex-1 items-center rounded-md focus-visible:outline-0 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
            collapsed ? "h-full justify-center gap-0" : "gap-1",
          )}
          onAuxClick={(event) => {
            if (event.button === 1 && closable && onClose) {
              event.preventDefault();
              onClose();
            }
          }}
          onClick={onSelect}
        >
          {icon}
          <span className={cn("min-w-0 flex-1 truncate text-left", collapsed && "sr-only")}>
            {label}
          </span>
        </button>
        {actions}
      </div>
    );

  return (
    <OpenTabMenu actions={closeActions} tooltip={useStyledChipTooltip ? tooltip : undefined}>
      {element}
    </OpenTabMenu>
  );
}

// ---------------------------------------------------------------------------
// FileTabsStrip — open file tabs rendered in the top rail tab strip, as peers
// of the fixed Files/Terminals/Agents tabs. Each tab shows its file-type icon,
// filename, and actions when active or fitting comfortably.
// ---------------------------------------------------------------------------

function FileTabsStrip({
  openFiles,
  activeFilePath,
  collapsedMode,
  showMoreAction,
  isHiddenIndex,
  indexOffset,
  onFileSelect,
  onCloseFile,
  closeActionsFor,
}: {
  /** Ordered list of open file paths. */
  openFiles: string[];
  /** Currently active file path, or null when a scope/other tab is active. */
  activeFilePath: string | null;
  collapsedMode: boolean;
  showMoreAction: boolean;
  isHiddenIndex: (index: number) => boolean;
  indexOffset: number;
  /** Activate a tab by path. */
  onFileSelect: (path: string) => void;
  /** Close a tab by path. */
  onCloseFile: (path: string) => void;
  /** Bulk close commands for the tab with this strip key (``file:<path>``). */
  closeActionsFor: (key: string) => OpenTabCloseActions;
}) {
  // A newly selected overflow tab replaces the last visible tab.
  const activeTabRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    revealWorkspaceTab(activeTabRef.current);
  }, [activeFilePath]);
  // Render nothing (not an empty flex row) when there are no files — an empty
  // wrapper would still consume a slot in the parent's gap-0.5 and leave a
  // phantom gap before the next element.
  if (openFiles.length === 0) return null;
  return (
    <div className="contents">
      {openFiles.map((path, index) => {
        const name = path.split("/").pop() ?? path;
        const active = path === activeFilePath;
        return (
          <WorkspaceStripTab
            key={path}
            tabRef={active ? activeTabRef : undefined}
            label={name}
            tooltip={path}
            icon={<FileTypeIcon path={path} />}
            active={active}
            collapsed={collapsedMode && !active}
            hidden={isHiddenIndex(indexOffset + index)}
            showMoreAction={showMoreAction}
            closable
            mode="container-button"
            closeActions={closeActionsFor(`file:${path}`)}
            onSelect={() => onFileSelect(path)}
            onClose={() => onCloseFile(path)}
          />
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// TerminalTabsStrip — open shell tabs rendered in the top rail strip, as peers
// of the open file tabs. Keys are ``terminalTabKey`` values; the label falls
// back to the raw key when the terminal hasn't loaded into the query cache yet.
// ---------------------------------------------------------------------------

function TerminalTabsStrip({
  openTerminals,
  activeTerminalKey,
  closingKeys,
  canClose,
  collapsedMode,
  showMoreAction,
  isHiddenIndex,
  indexOffset,
  labelFor,
  onSelect,
  onClose,
  closeActionsFor,
}: {
  /** Ordered list of open terminal tab keys. */
  openTerminals: string[];
  /** Currently active terminal key, or null when another tab is active. */
  activeTerminalKey: string | null;
  /** Tab keys whose close (kill) is in flight — greyed + non-interactive. */
  closingKeys: readonly string[];
  /** Whether the viewer may close (kill) a shell. Closing is server-gated on
   *  edit access, so a read-only viewer gets no close affordance. */
  canClose: boolean;
  collapsedMode: boolean;
  showMoreAction: boolean;
  isHiddenIndex: (index: number) => boolean;
  indexOffset: number;
  /** Resolve a tab key to its display label (shell name / session). */
  labelFor: (key: string) => string;
  /** Activate a terminal tab by key. */
  onSelect: (key: string) => void;
  /** Close a terminal tab by key. */
  onClose: (key: string) => void;
  /** Bulk close commands for the tab with this key. */
  closeActionsFor: (key: string) => OpenTabCloseActions;
}) {
  const activeTabRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    revealWorkspaceTab(activeTabRef.current);
  }, [activeTerminalKey]);
  // Render nothing (not an empty flex row) when there are no shells — an empty
  // wrapper would still consume a slot in the parent's gap-0.5 and leave a
  // phantom gap before the next element (e.g. the trailing "+").
  if (openTerminals.length === 0) return null;
  return (
    <div className="contents">
      {openTerminals.map((key, index) => {
        const name = labelFor(key);
        const active = key === activeTerminalKey;
        const closing = closingKeys.includes(key);
        return (
          <WorkspaceStripTab
            key={key}
            tabRef={active ? activeTabRef : undefined}
            label={name}
            tooltip={name}
            icon={<TerminalIcon className="size-4 shrink-0" />}
            active={active}
            collapsed={collapsedMode && !active}
            hidden={isHiddenIndex(indexOffset + index)}
            showMoreAction={showMoreAction}
            closable={canClose}
            closing={closing}
            mode="container-button"
            closeActions={closeActionsFor(key)}
            onSelect={() => onSelect(key)}
            onClose={() => onClose(key)}
          />
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// RailTerminalView — the xterm for the active shell tab, mounted in the rail's
// content slot. A thin wrapper around TerminalView that resolves the terminal
// id from its tab key and tracks per-terminal connection/activity status.
// ---------------------------------------------------------------------------

export function RailTerminalView({
  conversationId,
  terminalKey,
  readOnly,
  autoFocus,
}: {
  conversationId: string;
  terminalKey: string;
  readOnly: boolean;
  /** Grab keyboard focus when the WS connects. Only for a shell the user just
   *  opened by hand — a shell restored on a session switch leaves focus in the
   *  chat composer. */
  autoFocus: boolean;
}) {
  const { terminals } = useTerminals(conversationId);
  const { setTerminalConnectionState, markTerminalActive } = useTerminalStatuses(terminals);
  const isMobile = useIsMobileViewport();
  const terminal = terminals.find((t) => terminalTabKey(t) === terminalKey) ?? null;
  const terminalScopeKey = terminal ? `${terminal.id}:${terminal.instanceId ?? ""}` : "";
  const {
    control: pasteControl,
    onPasteReady,
    onPasteOutcome,
    onConnectionState,
  } = useTerminalPasteBarControl({
    readOnly,
    running: Boolean(terminal?.running),
    resetKey: terminalScopeKey,
  });
  if (!terminal) {
    return (
      <div className="flex flex-1 items-center justify-center text-muted-foreground text-ui">
        Shell not available.
      </div>
    );
  }
  return (
    <div key={terminalScopeKey} className="flex h-full min-h-0 flex-col">
      <TerminalAgentAccess
        conversationId={conversationId}
        terminal={terminal}
        pasteControl={!isMobile ? pasteControl : undefined}
      />
      <Suspense fallback={null}>
        <TerminalView
          {...(terminal.hostId
            ? { hostId: terminal.hostId }
            : { sessionId: conversationId, directAttachUrl: terminal.directAttachUrl })}
          terminalId={terminal.hostTerminalId ?? terminal.id}
          readOnly={readOnly}
          showKeyRows={false}
          scrollPastEnd
          focusOnConnect={autoFocus}
          onPasteReady={onPasteReady}
          onPasteOutcome={onPasteOutcome}
          onStateChange={(state) => {
            onConnectionState(state);
            setTerminalConnectionState(terminal.id, state);
          }}
          onActivity={() => markTerminalActive(terminal.id)}
        />
      </Suspense>
    </div>
  );
}

/**
 * A side chat follows the main view's Chat/Terminal choice: in Terminal view it
 * shows its own agent terminal when it has one. The chat stays mounted behind it
 * so drafts, queued sends, and a seeded first question survive the switch.
 */
function SideChatSurface({
  childId,
  terminalReadOnly,
  children,
}: {
  childId: string;
  terminalReadOnly: boolean;
  children: ReactNode;
}) {
  const terminalFirst = useTerminalFirst();
  const followTerminal =
    terminalFirst?.isTerminalFirst === true &&
    terminalFirst.view === "terminal" &&
    !terminalFirst.isShellView &&
    !childId.startsWith("pending:");
  const { terminals } = useTerminals(followTerminal ? childId : null);
  const agentTerminal = followTerminal ? findAgentTerminal(terminals) : null;
  const chatRef = useInertRef<HTMLDivElement>(agentTerminal !== null);
  return (
    <div data-testid="side-chat-surface" className="flex min-h-0 flex-1 flex-col">
      <div
        ref={chatRef}
        className={cn("flex min-h-0 flex-1 flex-col", agentTerminal !== null && "hidden")}
      >
        {children}
      </div>
      {agentTerminal !== null && (
        <RailTerminalView
          conversationId={childId}
          terminalKey={terminalTabKey(agentTerminal)}
          readOnly={terminalReadOnly}
          autoFocus={false}
        />
      )}
    </div>
  );
}

/**
 * Props for {@link WorkspacePanel}. All state lives in AppShell; this
 * component is a pure view. Handlers wrap the AppShell setters so the
 * shell keeps single-source-of-truth over file/terminal/panel state.
 */
interface WorkspacePanelProps {
  browserActive?: boolean;
  /** Keep the panel and its viewers inside an independently scoped grid workspace. */
  contained?: boolean;
  /** Whether app-wide workspace hotkeys act here; a grid sets it on its selected cell. */
  keyboardTarget?: boolean;
  sessionHarness?: ReturnType<typeof useChatStore.getState>["sessionHarness"];
  agentId?: string | null;

  /** Active session id — panels read the workspace against it. */
  conversationId: string;
  /** Session id that owns terminal creation/inventory when rotated in continuous chat. */
  terminalSessionId?: string;
  terminalPermissionLevel?: number | null;
  terminalLiveness?: SessionLiveness;
  /** Project and Host from the active session seed the Archive Library filters. */
  archiveInitialProject?: string | null;
  archiveInitialHostId?: string | null;
  /** Show inert panel chrome while the server session id is still pending. */
  pending?: boolean;
  /** Current rail width (px), driven by the resize handle. */
  width: number;
  /** Whether the panel is closed/collapsed (hides it from keyboard nav + assistive tech). */
  inert?: boolean;
  /**
   * Hide the panel's contents behind a placeholder while a warm session switch
   * is pending, so the outgoing session's tabs, file and tree never show under
   * the incoming session's header. Purely visual: the tree stays mounted.
   */
  masked?: boolean;
  /** Visual presence state; false collapses the panel. */
  open?: boolean;
  /** Animate this open/close transition; false keeps width changes immediate. */
  animateVisibility?: boolean;
  /** Suppress motion while the resize handle is actively dragging. */
  resizing?: boolean;
  /**
   * Props for the left-edge resize handle (onMouseDown/onKeyDown + ARIA),
   * from ``useResizableInlinePanel().handleProps``.
   */
  handleProps: React.HTMLAttributes<HTMLDivElement> & { tabIndex: number };
  /** Selected rail tab, e.g. ``"files"``. */
  rightRailTab: RightRailTab | null;
  /** Tab-strip ref used to move focus into a keyboard-opened rail. */
  tabListRef?: RefObject<HTMLDivElement | null>;
  /**
   * Switch rail tabs. AppShell owns the side effects (clearing any open
   * file + its comments + URL) so they can't drift from the tab state.
   * ``explicit: false`` marks an automatic redirect, and ``fixed`` restores
   * a page without creating an unpinned strip tab for it.
   */
  onRightRailTabChange: (
    next: RightRailTab | null,
    opts?: { explicit?: boolean; fixed?: boolean },
  ) => void;
  /** Unpinned built-in pages opened as closable tabs for this session. */
  openPanels: DefaultWorkspaceTab[];
  onClosePanel: (tab: DefaultWorkspaceTab) => void;
  /** Whether the Files/Changes tabs are available (agent spec exposes an os_env). */
  showFilesPanel: boolean;
  showContentSearch?: boolean;
  /** Whether the Pull Requests tab is available (same on-disk-workspace gate as Files). */
  showGithubTab: boolean;
  /** Whether the session has a Tasks tab. */
  showTasksTab?: boolean;
  /** Whether Browser soft tabs are available — hidden without a browser bridge. */
  showBrowserTab: boolean;
  /** Reveal the workspace after a Browser tab is opened by a global shortcut. */
  onBrowserTabOpened?: () => void;
  /** Route a select-tab shortcut to the tab's surface: the matching mobile
   *  drawer on a phone viewport, else the rail tab itself. */
  onTabShortcut?: (tab: RightRailTab) => void;
  /** Reveal the workspace when a global shortcut opens a tab. */
  onReveal?: () => void;
  /** Count of changed files, shown as the Changes tab badge. */
  changedCount: number;
  /** How many child agents are actively working (Agents tab badge). */
  subagentsWorking: number;
  /**
   * Total agents in the session tree, main agent included (Agents tab
   * badge denominator) — starts at 1 for a lone agent.
   */
  agentCount: number;
  /**
   * The "root" session id for the Agents tab — the active session's
   * parent when inside a child, else the active id. May be null while
   * the session snapshot loads.
   */
  rootSessionId: string | null;
  /** Active file path, or null when the Files tab shows a scope view. */
  selectedFilePath: string | null;
  filePosition?: FilePosition;
  mobileFileTarget?: HTMLElement | null;
  onMobileFileClose?: () => void;
  /** Ordered list of open file tabs, shown as a strip in the Files panel. */
  openFiles: string[];
  /** Open a file in the inline viewer (adds/activates its tab). */
  openFileViewer: (path: string, options?: OpenFileOptions) => void;
  /** Close a single open file tab by path. */
  onCloseFile: (path: string) => void;
  /** Deselect the active file tab to reveal the scope view (Changed/All). */
  onShowScopeView: () => void;
  /** Surface the file viewer's comments-open state up to AppShell (it
   *  widens the rail to fit the comments column). */
  onCommentsOpenChange: (open: boolean) => void;
  fileMinimumWidth?: number;
  onShareFile?: () => void;
  shareDisabledReason?: string;
  /** Open a shell as a rail tab (adds/activates its tab), surfacing its
   *  xterm in the content slot. */
  openTerminalTab: (key: string, options?: { focus?: boolean }) => void;
  /** Ordered list of open shell tab keys, shown as a strip beside the file
   *  tabs. */
  openTerminals: string[];
  /** Active shell tab key, or null when no shell tab is selected. */
  selectedTerminalKey: string | null;
  /** Whether the selected shell was just opened by an explicit user gesture
   *  (clicking a tab / "+"→Shell) and so may grab keyboard focus on connect.
   *  False when the shell is merely restored on a session switch — then focus
   *  stays in the chat composer. */
  autoFocusSelectedTerminal?: boolean;
  /** Tab keys whose close (terminal kill) is in flight — rendered greyed and
   *  non-interactive until they disappear. */
  closingTerminalKeys?: readonly string[];
  /** Close a single open shell tab by key. */
  onCloseTerminal: (key: string, callbacks?: ShellCloseCallbacks) => void;
  /** Close several shell tabs at once, behind a single confirmation. */
  onCloseTerminals: (keys: string[], callbacks?: ShellCloseCallbacks) => void;
  /** Whether the rail is maximized (occupies the full content area). */
  maximized: boolean;
  /** Toggle the rail's maximized state. */
  onToggleMaximized: () => void;
  /** Maximizes the rail and leaves the sidebar open, for a space opened from the sidebar. */
  onMaximizeKeepingSidebar?: () => void;
  /** Whether the sidebar is open, for a full screen space's bar. */
  sidebarOpen?: boolean;
  /** Opens the sidebar from a full screen space's bar. */
  onOpenSidebar?: (peek?: boolean) => void;
  /** Viewer's permission level (gates edit affordances). */
  permissionLevel: number | null;
  /** Changed-files sort order, shared with the viewer's prev/next order. */
  filesPanelSort: ChangedSort;
  /** Change the changed-files sort order. */
  onSortChange: (sort: ChangedSort) => void;
  /** Whether the Files panel shows dotfiles/hidden entries. */
  filesPanelShowHidden: boolean;
  /** Toggle hidden-file visibility in the Files panel. */
  onShowHiddenChange: (show: boolean) => void;
  /** Open session's derived liveness — drives the "+ New shell" menu's
   *  connect affordance (Reconnecting… / Offline). Absent is treated as
   *  ready. */
  liveness?: SessionLiveness;
  /** Called when a shell create is initiated from the "+" menu, so the new
   *  shell is focused as soon as its tab lands (not only on the create POST). */
  onShellCreateStart?: () => void;
  /** Called when the shell create POST fails, so the focus snapshot armed by
   *  ``onShellCreateStart`` is disarmed and can't grab an unrelated shell. */
  onShellCreateFailed?: (opened?: TerminalInfo) => void;
  /** Whether the mobile side-chats drawer is open. The rail is hidden on
   *  phones, so side chats render in this drawer instead. */
  mobileSideChatsOpen?: boolean;
  /** Open or close the mobile side-chats drawer. */
  onMobileSideChatsOpenChange?: (open: boolean) => void;
  /** Reports the rail's active content kind, item identity, open items, and fit width for sizing. */
  onContentChange?: (content: InlinePanelContent) => void;
  /** Reports whether a side-chat or sub-agent tab is open, so a phone can reach the drawer. */
  onHasSideChatTabsChange?: (hasSideChatTabs: boolean) => void;
  /** Opens a sub-agent from the Agents tab as a rail tab; absent where unsupported (Grid panes). */
  subagentPanelOpener?: SubagentPanelOpener;
}

/** A closed tab that Reopen Closed Tab (⇧⌘T) can bring back. */
type ClosedTab =
  | { kind: "file"; path: string }
  | { kind: "panel"; tab: DefaultWorkspaceTab }
  | { kind: "browser"; url: string | undefined };

// Newest last, per session. Shells and side chats end when closed, so they aren't kept.
const closedTabsBySession = new Map<string, ClosedTab[]>();
// Browser tabs still reopening keep their place in the history in case that fails.
const reopeningTabs = new WeakSet<ClosedTab>();
// Browser views being closed, across mounts of the rail, so a second Close of one (from a
// rail mounted since) doesn't record it twice.
const closingBrowserViews = new Set<string>();

// A close takes its place in the history when it starts, so a browser tab whose close
// finishes after a later close still reopens after it.
let lastCloseOrder = 0;
const closeOrders = new WeakMap<ClosedTab, number>();
function nextCloseOrder(): number {
  lastCloseOrder += 1;
  return lastCloseOrder;
}

function rememberClosedTab(
  conversationId: string,
  tab: ClosedTab,
  order: number = nextCloseOrder(),
): void {
  closeOrders.set(tab, order);
  const closed = closedTabsBySession.get(conversationId) ?? [];
  const later = closed.findIndex((entry) => (closeOrders.get(entry) ?? 0) > order);
  const next =
    later === -1 ? [...closed, tab] : [...closed.slice(0, later), tab, ...closed.slice(later)];
  closedTabsBySession.set(conversationId, next.slice(-20));
}

/**
 * The tab and focus that preceded a new browser, for restoring focus if the
 * same tab is selected when the browser closes.
 */
interface ReturnPoint {
  tabId: string;
  railTab: string | null;
  /** An element outside the rail (such as the chat box), that tab's page or address bar, or the rail. */
  focus: { element: HTMLElement } | { browser: "address" | "page" } | { rail: true } | null;
  /** Set once the new tab is on screen; switching away after that forgets the point. */
  shown: boolean;
  closing: boolean;
}

function DeferredWorkspaceContent({
  conversationId,
  visible,
  preserve,
  children,
}: {
  conversationId: string;
  visible: boolean;
  preserve: boolean;
  children: ReactNode;
}) {
  const [content, setContent] = useState({ conversationId, ready: true, generation: 0 });
  const changed = content.conversationId !== conversationId;
  const immediate = visible || preserve;
  if (changed) {
    setContent({ conversationId, ready: immediate, generation: content.generation + 1 });
  } else if (immediate && !content.ready) {
    setContent({ ...content, ready: true });
  }
  const deferred = !immediate && (changed || !content.ready);
  useEffect(() => {
    if (!deferred) return;
    // Give the transcript a paint opportunity before mounting the hidden pane.
    let task: ReturnType<typeof setTimeout> | undefined;
    const frame = requestAnimationFrame(() => {
      task = setTimeout(() => {
        startTransition(() => {
          setContent((current) =>
            current.generation === content.generation ? { ...current, ready: true } : current,
          );
        });
      }, 0);
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(task);
    };
  }, [conversationId, deferred, content.generation]);
  return deferred ? null : children;
}

/**
 * WorkspacePanel — the desktop right "Workspace" rail, rendered as a
 * floating card (bg-card, rounded, bordered, shadowed) sitting below the
 * full-width chat header band. Internally tabbed between Files, Changes,
 * Terminals and Agents so each can claim the full rail height
 * instead of competing for a vertically-split slot.
 *
 * Desktop-only (``hidden md:flex``): on mobile the rail's contents are
 * reached via the header's session-menu FAB → full-screen drawers. The
 * card is drag-resizable via a handle on its left edge.
 *
 * Render gating (default-open, hidden while a push panel owns the
 * right side) lives in AppShell — this component assumes it should
 * render when mounted.
 */
function WorkspacePanelImpl({
  conversationId,
  terminalSessionId,
  terminalPermissionLevel,
  terminalLiveness,
  archiveInitialProject,
  archiveInitialHostId,
  browserActive = true,
  contained = false,
  keyboardTarget = !contained,
  sessionHarness,
  agentId,
  pending = false,
  width,
  handleProps,
  inert,
  masked = false,
  open = true,
  animateVisibility = false,
  resizing = false,
  rightRailTab,
  tabListRef,
  onRightRailTabChange,
  openPanels,
  onClosePanel,
  showFilesPanel,
  showContentSearch = false,
  showGithubTab,
  showTasksTab = false,
  showBrowserTab,
  onBrowserTabOpened,
  onTabShortcut,
  onReveal,
  changedCount,
  subagentsWorking,
  agentCount,
  rootSessionId,
  selectedFilePath,
  filePosition,
  mobileFileTarget = null,
  onMobileFileClose,
  openFiles,
  openFileViewer,
  onCloseFile,
  onShowScopeView,
  onCommentsOpenChange,
  fileMinimumWidth,
  onShareFile,
  shareDisabledReason,
  openTerminalTab,
  openTerminals,
  selectedTerminalKey,
  autoFocusSelectedTerminal = false,
  closingTerminalKeys = NO_CLOSING_TERMINALS,
  onCloseTerminal,
  onCloseTerminals,
  maximized,
  onToggleMaximized,
  onMaximizeKeepingSidebar,
  sidebarOpen,
  onOpenSidebar,
  permissionLevel,
  filesPanelSort,
  onSortChange,
  filesPanelShowHidden,
  onShowHiddenChange,
  liveness,
  onShellCreateStart,
  onShellCreateFailed,
  mobileSideChatsOpen = false,
  onMobileSideChatsOpenChange,
  onContentChange,
  onHasSideChatTabsChange,
  subagentPanelOpener,
}: WorkspacePanelProps) {
  const terminalConvId = terminalSessionId ?? conversationId;
  const terminalPermLevel =
    terminalPermissionLevel === undefined ? permissionLevel : terminalPermissionLevel;
  const terminalLive = terminalLiveness ?? liveness;
  const contentSearchInputRef = useRef<HTMLInputElement>(null);
  const contentSearchShortcut = useShortcutHint("searchWorkspaceContents");
  const [contentSearchFocusSession, setContentSearchFocusSession] = useState<string | null>(null);
  const railRef = useRef<HTMLElement | null>(null);
  const railContentRef = useRef<HTMLDivElement | null>(null);
  const measuredContentWidth = useElementWidth(railContentRef);
  const browsers = useBrowserTabs(conversationId);
  const browserViewIds = useMemo(
    () => browsers.tabs.map((id) => browserViewId(conversationId, id)),
    [browsers.tabs, conversationId],
  );
  const sideChats = useSideChats(conversationId);
  const mobileViewport = useIsMobileViewport();
  const isMobile = mobileViewport && !contained;
  // The spaces shown beside the session, as tabs after its side chats.
  const spaceRail = useSpaceRailTabState(conversationId, {
    readOnly: pending || !isEditorLevel(permissionLevel),
    showing: rightRailTab === "space" && selectedFilePath === null && selectedTerminalKey === null,
    onShow: () => onRightRailTabChange("space"),
    onReveal,
    maximized,
    onMaximizedChange: (next, options) => {
      if (next === maximized) return;
      if (next && options?.keepSidebar && onMaximizeKeepingSidebar) onMaximizeKeepingSidebar();
      else onToggleMaximized();
    },
    // Phones have no rail: a requested space covers the session in its own drawer.
    mobile: isMobile,
    routed: !contained,
  });
  const floatingPanes = useFloatingPanesShown();
  const activeView = resolveWorkspaceActiveView(
    {
      rightRailTab,
      selectedFilePath,
      selectedTerminalKey,
      selectedBrowserId: browsers.selected,
      selectedSideChatId: sideChats.selected,
      selectedSpaceKey: spaceRail.selected,
    },
    {
      terminalPresent: (key) => openTerminals.includes(key),
      showBrowserTab,
      showGithubTab,
      showTasksTab: showTasksTab && Boolean(conversationId),
      showContentSearch,
      hasAgentTree: Boolean(rootSessionId),
      mobile: isMobile,
    },
  );
  const { browserSelected, sideChatSelected, spaceSelected } = activeView;
  const terminalShown = activeView.terminalKey !== null;
  // In full screen a space shows alone: the strip holds its controls and Open session.
  const spaceFullScreen = maximized && spaceSelected;
  const [spaceToolbar, setSpaceToolbar] = useState<HTMLElement | null>(null);
  const fullScreenLabel = maximized ? "Exit full screen" : "Full screen";
  const returnPointRef = useRef<ReturnPoint | null>(null);
  // Shells the user confirmed closing, by strip key, so a slow kill isn't requested again.
  // Entries go once their tab leaves or the kill fails.
  const closeIntentsRef = useRef(new Set<string>());
  // Bumped when the session changes or this rail unmounts, so late work can tell it left.
  const sessionVisitRef = useRef(0);
  // A return point belongs to its session: leaving the session, or this rail unmounting,
  // drops it, so a close that finishes later can't change the rail shown then.
  useEffect(
    () => () => {
      returnPointRef.current = null;
      sessionVisitRef.current += 1;
    },
    [conversationId],
  );
  // One-shot focus for a browser tab's pane: its address bar or its page.
  const [browserFocus, setBrowserFocus] = useState<{
    viewId: string;
    target: "address" | "page";
  } | null>(null);
  const clearBrowserFocus = useCallback(() => setBrowserFocus(null), []);
  const closeBrowserTab = async (tabId: string) => {
    const viewId = browserViewId(conversationId, tabId);
    if (closingBrowserViews.has(viewId)) return;
    closingBrowserViews.add(viewId);
    const order = nextCloseOrder();
    const returnPoint = returnPointRef.current?.tabId === tabId ? returnPointRef.current : null;
    if (returnPoint) returnPoint.closing = true;
    try {
      // Just after returning to a session the strip may not have the page yet; the view does.
      let url: string | undefined;
      const result = await browsers.close(tabId, {
        beforeClose: async () => {
          url = await browsers.pageUrl(tabId);
        },
      });
      if (result !== "closed" && returnPoint) returnPoint.closing = false;
      if (result === "failed") {
        toast.error("Couldn't close browser tab. Try again.");
        return;
      }
      // "kept": an agent navigation reused the tab, so nothing closed.
      if (result === "kept") return;
      rememberClosedTab(conversationId, { kind: "browser", url }, order);
    } finally {
      closingBrowserViews.delete(viewId);
    }
  };
  const activeBrowserRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    revealWorkspaceTab(activeBrowserRef.current);
  }, [browsers.selected, rightRailTab]);
  const [filePresentation, setFilePresentation] = useState<{
    conversationId: string;
    path: string;
    htmlPreview: boolean;
    contentType: string | null;
  } | null>(null);
  const handleFilePresentationChange = useCallback(
    (info: { path: string; htmlPreview: boolean; contentType: string | null }) => {
      setFilePresentation((prev) =>
        prev &&
        prev.conversationId === conversationId &&
        prev.path === info.path &&
        prev.htmlPreview === info.htmlPreview &&
        prev.contentType === info.contentType
          ? prev
          : { conversationId, ...info },
      );
    },
    [conversationId],
  );
  const [fileFitWidths, setFileFitWidths] = useState<Readonly<Record<string, number | null>>>({});
  useEffect(() => {
    const prefix = `${conversationId}:file:`;
    const openFileKeys = new Set<string>();
    for (const p of openFiles) openFileKeys.add(`${prefix}${p}`);
    if (activeView.filePath !== null) openFileKeys.add(`${prefix}${activeView.filePath}`);
    setFileFitWidths((prev) => {
      let changed = false;
      const next: Record<string, number | null> = {};
      for (const [key, val] of Object.entries(prev)) {
        if (key.startsWith(prefix) && !openFileKeys.has(key)) {
          changed = true;
          continue;
        }
        next[key] = val;
      }
      return changed ? next : prev;
    });
  }, [conversationId, openFiles, activeView.filePath]);
  const handleFileContentFitWidth = useCallback(
    (fit: number | null) => {
      if (!activeView.filePath) return;
      const key = `${conversationId}:file:${activeView.filePath}`;
      setFileFitWidths((prev) => (prev[key] === fit ? prev : { ...prev, [key]: fit }));
    },
    [conversationId, activeView.filePath],
  );
  const [browserFitWidths, setBrowserFitWidths] = useState<Readonly<Record<string, number | null>>>(
    {},
  );
  // Only the first real load of a browser tab sets its fit; later navigations wait for double-click.
  const browserFitLockedRef = useRef(new Set<string>());
  const browserViewIdsRef = useRef(browserViewIds);
  browserViewIdsRef.current = browserViewIds;
  useEffect(() => {
    const openSet = new Set(browserViewIds);
    for (const id of browserFitLockedRef.current) {
      if (
        (id === conversationId || id.startsWith(`browser-tab:${conversationId}:`)) &&
        !openSet.has(id)
      ) {
        browserFitLockedRef.current.delete(id);
      }
    }
    setBrowserFitWidths((prev) => {
      let changed = false;
      const next: Record<string, number | null> = {};
      for (const [id, val] of Object.entries(prev)) {
        if (
          (id === conversationId || id.startsWith(`browser-tab:${conversationId}:`)) &&
          !openSet.has(id)
        ) {
          changed = true;
          continue;
        }
        next[id] = val;
      }
      return changed ? next : prev;
    });
  }, [browserViewIds, conversationId]);
  useEffect(() => {
    return onBrowserContentWidth(({ conversationId: viewId, width: measured }) => {
      if (!browserViewIdsRef.current.includes(viewId)) return;
      if (browserFitLockedRef.current.has(viewId)) return;
      browserFitLockedRef.current.add(viewId);
      setBrowserFitWidths((prev) =>
        prev[viewId] === measured ? prev : { ...prev, [viewId]: measured },
      );
    });
  }, []);
  const activeBrowserViewId = activeView.browserSelected ? browsers.viewId : null;
  const handleBrowserRefit = useMemo(() => {
    if (!activeBrowserViewId) return undefined;
    const viewId = activeBrowserViewId;
    return () => {
      void measureBrowserContentWidth(viewId).then((result) => {
        if (!result.ok || !browserViewIdsRef.current.includes(viewId)) return;
        browserFitLockedRef.current.add(viewId);
        setBrowserFitWidths((prev) =>
          prev[viewId] === result.width ? prev : { ...prev, [viewId]: result.width },
        );
      });
    };
  }, [activeBrowserViewId]);
  const previousKindRef = useRef<PanelKind | null>(null);
  const activeFilePresentation =
    activeView.filePath !== null &&
    filePresentation?.conversationId === conversationId &&
    filePresentation.path === activeView.filePath
      ? filePresentation
      : null;
  const activePanelKind = classifyWorkspacePanelKind({
    pending,
    previousKind: previousKindRef.current,
    activeView,
    fileContentType: activeFilePresentation?.contentType,
    htmlPreview: activeFilePresentation?.htmlPreview,
  });
  if (!pending) previousKindRef.current = activePanelKind;
  const activeItemId = useMemo(() => {
    if (activePanelKind === null) return null;
    if (activeView.terminalKey !== null)
      return `${conversationId}:terminal:${activeView.terminalKey}`;
    if (activeView.filePath !== null) return `${conversationId}:file:${activeView.filePath}`;
    if (activePanelKind === "browser" && browsers.viewId) return browsers.viewId;
    if (activePanelKind === "sidechat" && sideChats.selected) {
      return `${conversationId}:sidechat:${sideChats.selected}`;
    }
    return `${conversationId}:tab:${activePanelKind}`;
  }, [
    activePanelKind,
    activeView.terminalKey,
    activeView.filePath,
    browsers.viewId,
    sideChats.selected,
    conversationId,
  ]);
  const openItemIdsKey = useMemo(() => {
    const ids = new Set<string>(browserViewIds);
    for (const p of openFiles) ids.add(`${conversationId}:file:${p}`);
    for (const k of openTerminals) ids.add(`${conversationId}:terminal:${k}`);
    for (const id of sideChats.tabs) ids.add(`${conversationId}:sidechat:${id}`);
    for (const tab of readPinnedWorkspaceTabs()) ids.add(`${conversationId}:tab:${tab}`);
    for (const tab of openPanels) ids.add(`${conversationId}:tab:${tab}`);
    if (showContentSearch) ids.add(`${conversationId}:tab:content-search`);
    if (activeItemId) ids.add(activeItemId);
    return Array.from(ids).join("\0");
  }, [
    browserViewIds,
    openFiles,
    openTerminals,
    sideChats.tabs,
    openPanels,
    showContentSearch,
    activeItemId,
    conversationId,
  ]);
  const openItemIds = useMemo(
    () => (openItemIdsKey ? openItemIdsKey.split("\0") : []),
    [openItemIdsKey],
  );
  const activeFitWidth =
    activeView.filePath !== null && activeItemId !== null
      ? (fileFitWidths[activeItemId] ?? null)
      : activePanelKind === "browser" && activeBrowserViewId !== null
        ? (browserFitWidths[activeBrowserViewId] ?? null)
        : null;
  const activeMinimumWidth = activeView.filePath !== null ? fileMinimumWidth : undefined;
  const reportedContent = useMemo<InlinePanelContent>(
    () => ({
      ownerId: conversationId,
      kind: activePanelKind,
      itemId: activeItemId,
      openItemIds,
      fitWidth: activeFitWidth,
      minimumWidth: activeMinimumWidth,
      onRefit: activePanelKind === "browser" ? handleBrowserRefit : undefined,
    }),
    [
      conversationId,
      activePanelKind,
      activeItemId,
      openItemIds,
      activeFitWidth,
      activeMinimumWidth,
      handleBrowserRefit,
    ],
  );
  // A layout effect so the shell resizes before paint.
  useLayoutEffect(() => {
    onContentChange?.(reportedContent);
  }, [onContentChange, reportedContent]);
  const guardFileNavigation = useContext(FileViewerContext)?.guardFileNavigation;
  // The browser page that took keyboard focus from this page, if any. Clicking into
  // a page leaves this page's focus where it was, so only the shell can tell.
  // `pending` is the shell's answer while it's still on its way.
  const pageFocusRef = useRef<{ viewId: string | null; pending: Promise<string | null> | null }>({
    viewId: null,
    pending: null,
  });
  useEffect(() => {
    const onWindowBlur = () => {
      const query = focusedBrowserView();
      pageFocusRef.current = { viewId: null, pending: query };
      void query.then((viewId) => {
        if (pageFocusRef.current.pending === query)
          pageFocusRef.current = { viewId, pending: null };
      });
    };
    // Focus moving within this page means no browser page has it.
    const onFocusIn = () => {
      pageFocusRef.current = { viewId: null, pending: null };
    };
    window.addEventListener("blur", onWindowBlur);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      window.removeEventListener("blur", onWindowBlur);
      document.removeEventListener("focusin", onFocusIn);
    };
  }, []);
  // What had focus when the "+" menu opened, since the menu takes it.
  const menuOriginRef = useRef<{ element: Element | null; page: typeof pageFocusRef.current }>({
    element: null,
    page: { viewId: null, pending: null },
  });
  const noteMenuOrigin = useCallback(() => {
    menuOriginRef.current = { element: document.activeElement, page: pageFocusRef.current };
  }, []);
  const addBrowserFromMenu = () => {
    const { element, page } = menuOriginRef.current;
    if (!page.pending) {
      addBrowser(page.viewId, element);
      return;
    }
    // The shell may still be answering which page had focus when the menu opened. A tab
    // asked for in a session the user has since left isn't opened in the next one's rail.
    const visit = sessionVisitRef.current;
    void page.pending.then((viewId) => {
      if (sessionVisitRef.current === visit) addBrowser(viewId, element);
    });
  };
  // `focusedViewId` names the browser page that had keyboard focus, if any, and
  // `focusBefore` the element that had it.
  const addBrowser = (
    focusedViewId: string | null = null,
    focusBefore: Element | null = document.activeElement,
  ) => {
    const active = focusBefore;
    const inRail = railRef.current?.contains(active) === true;
    let focus: ReturnPoint["focus"] = null;
    if (browserSelected && focusedViewId !== null && focusedViewId === browsers.viewId) {
      focus = { browser: "page" };
    } else if (inRail) {
      focus =
        browserSelected && active instanceof HTMLInputElement
          ? { browser: "address" }
          : { rail: true };
    } else if (
      !inRail &&
      active instanceof HTMLElement &&
      active !== document.body &&
      !active.closest('[role="menu"]')
    ) {
      focus = { element: active };
    }
    const openBrowser = () => {
      const tabId = browsers.add();
      returnPointRef.current = {
        tabId,
        railTab: open ? (panelOptions.find((option) => option.active)?.key ?? null) : null,
        focus,
        shown: false,
        closing: false,
      };
      setBrowserFocus({ viewId: browserViewId(conversationId, tabId), target: "address" });
      onRightRailTabChange("browser");
      (onReveal ?? onBrowserTabOpened)?.();
    };
    // A new browser tab replaces the file on screen, so its viewer confirms unsaved edits first.
    if (selectedFilePath !== null && guardFileNavigation) {
      guardFileNavigation(null, undefined, openBrowser);
    } else {
      openBrowser();
    }
  };
  useDesktopCommand(
    "new-browser-tab",
    showBrowserTab && !pending && !contained ? (event) => addBrowser(event.browserViewId) : null,
  );

  useNewBrowserHotkey(addBrowser, showBrowserTab && !pending && !contained);

  // ── Side chats: rail tabs backed by forked child conversations. ──────────
  // Open tabs stay reachable even where this viewer can't start a side chat.
  const hasSideChatTabs = sideChats.tabs.length > 0;
  useEffect(() => {
    onHasSideChatTabsChange?.(hasSideChatTabs);
    return () => onHasSideChatTabsChange?.(false);
  }, [hasSideChatTabs, onHasSideChatTabsChange]);
  const activeHarness = useChatStore((s) => s.sessionHarness);
  const sideChatHarness = sessionHarness === undefined ? activeHarness : sessionHarness;
  const sideChatToOpen = useChatStore((s) => s.sideChatToOpen);
  const clearSideChatToOpen = useChatStore((s) => s.clearSideChatToOpen);
  const activeSideChatRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    revealWorkspaceTab(activeSideChatRef.current);
  }, [sideChats.selected, rightRailTab]);
  // Pending tabs awaiting a real child id, in submit order. Only Codex uses this
  // queue — its child arrives asynchronously via session_created with no id to
  // pair on, so a signal rekeys the OLDEST awaiting tab (FIFO). A single ref
  // would cross-assign when two launches overlap; the generic path skips the
  // queue entirely and rekeys its own tab directly (see startPendingSideChat).
  const awaitingPendingIdsRef = useRef<string[]>([]);
  // A side chat the server just created (Codex's native fork, or the generic
  // fork) announces itself via `sideChatToOpen`. If a pending tab is awaiting,
  // rekey it in place; otherwise open a fresh tab. AppShell reveals the rail.
  useLayoutEffect(() => {
    if (sideChatToOpen === null) return;
    // Only the parent that owns this side chat consumes (and clears) the signal
    // — a fork that resolves after the user navigated elsewhere waits for its
    // own parent's rail rather than landing in whatever conversation is on
    // screen now.
    if (sideChatToOpen.parentId !== conversationId) return;
    const { childId } = sideChatToOpen;
    const subagentId = subagentSessionIdFromTab(childId);
    if (subagentId !== null && sideChats.tabs.includes(subagentId)) {
      // Already open as a side chat (a Codex /side fork is listed as a sub-agent).
      sideChats.select(subagentId);
    } else if (childId.startsWith("pending:") || subagentId !== null) {
      // "Ask in side chat" (a not-yet-forked tab) and sub-agent tabs (an
      // existing session) must not take a slot in the Codex awaiting queue.
      sideChats.open(childId);
    } else {
      const awaiting = awaitingPendingIdsRef.current.shift();
      if (awaiting !== undefined) {
        sideChats.rekey(awaiting, childId);
        useChatStore.getState().clearSideChatComposer(awaiting);
      } else {
        // Generic already rekeyed its own tab; this just re-selects it (idempotent).
        sideChats.open(childId);
      }
    }
    onRightRailTabChange("sidechat");
    clearSideChatToOpen();
  }, [sideChatToOpen, conversationId, sideChats, onRightRailTabChange, clearSideChatToOpen]);
  // "New side chat" opens an EMPTY tab; the fork isn't created until the first
  // message is sent in it (startPendingSideChat below). Offered on every harness
  // that supports side chat.
  const activeAgentId = useChatStore((s) => s.boundAgentId);
  const parentAgentId = agentId === undefined ? activeAgentId : agentId;
  const canStartSideChat = useCanStartSideChat(conversationId, permissionLevel);
  const discoverSideChats = !pending && supportsSideChat(sideChatHarness, canStartSideChat);
  const { data: savedSideChats } = useQuery({
    queryKey: ["conversation", conversationId, "side_chats"],
    queryFn: async ({ signal }): Promise<{ id: string }[]> => {
      const response = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(conversationId)}/side_chats?limit=20`,
        { signal },
      );
      if (response.status === 404) return [];
      if (!response.ok) throw new Error("Could not load side chats");
      return (await response.json()).data;
    },
    enabled: discoverSideChats,
  });
  const restoreSideChats = sideChats.restore;
  useEffect(() => {
    if (savedSideChats && discoverSideChats) {
      restoreSideChats(savedSideChats.map((chat) => chat.id));
    }
  }, [savedSideChats, discoverSideChats, restoreSideChats]);
  const onNewSideChat = supportsSideChat(sideChatHarness, canStartSideChat)
    ? () => {
        useChatStore.getState().requestSideChatFocus(sideChats.openPending());
        onRightRailTabChange("sidechat");
      }
    : undefined;
  // First message sent in a pending side-chat tab: create the fork now. The
  // pending tab stays put and is rekeyed to the real child once it arrives (via
  // the sideChatToOpen effect above), so there's no disappear/reappear.
  const startPendingSideChat = (pendingId: string, text: string): Promise<void> =>
    startSideChat({
      conversationId,
      harness: sideChatHarness,
      parentAgentId,
      draftKey: pendingId,
      text,
      awaitingDrafts: awaitingPendingIdsRef,
      onCreated: (childId) => sideChats.rekey(pendingId, childId),
    });
  // The selected side chat's pane, shown in the rail or the mobile drawer. A
  // `pending:` tab has no child yet; its first send creates the fork.
  useEffect(() => {
    if (!showContentSearch || !showFilesPanel || pending || isMobile) return;
    const handleKeyDown = (event: globalThis.KeyboardEvent) => {
      if (
        !eventMatchesShortcutAction(event, "searchWorkspaceContents") ||
        event.repeat ||
        event.isComposing
      )
        return;
      event.preventDefault();
      event.stopPropagation();
      leaveFileRef.current(null, () => {
        onRightRailTabChange("content-search");
        onReveal?.();
        setContentSearchFocusSession(conversationId);
      });
    };
    // Capture so workspace search also works from Monaco and terminal inputs.
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [
    showContentSearch,
    showFilesPanel,
    pending,
    isMobile,
    onRightRailTabChange,
    onReveal,
    conversationId,
  ]);
  useEffect(() => {
    if (contentSearchFocusSession === null) return;
    if (
      contentSearchFocusSession !== conversationId ||
      rightRailTab !== "content-search" ||
      selectedFilePath !== null ||
      terminalShown
    ) {
      setContentSearchFocusSession(null);
      return;
    }
    if (!open || inert) return;
    contentSearchInputRef.current?.focus();
    setContentSearchFocusSession(null);
  }, [
    contentSearchFocusSession,
    conversationId,
    open,
    inert,
    rightRailTab,
    selectedFilePath,
    terminalShown,
  ]);
  const subagentTabLabels = useSubagentTabLabels(sideChats.tabs);
  // Number only side chats so their labels stay put as sub-agent tabs open and close.
  const chatTabLabels: Record<string, string> = {};
  let sideChatNumber = 0;
  for (const tabId of sideChats.tabs) {
    chatTabLabels[tabId] = subagentTabLabels[tabId] ?? `Side chat ${++sideChatNumber}`;
  }
  const railInertRef = useInertRef<HTMLElement>(inert ?? false, railRef);
  const maskPlaceholderRef = useMaskFocusPark(masked, railRef);
  const selectedSideChat = sideChats.selected;
  const selectedSubagentId =
    selectedSideChat === null ? null : subagentSessionIdFromTab(selectedSideChat);
  const renderSelectedSideChatPane = () => {
    if (selectedSideChat === null) return null;
    if (selectedSubagentId !== null) {
      return (
        <SubagentTabPane
          key={selectedSideChat}
          sessionId={selectedSubagentId}
          label={chatTabLabels[selectedSideChat] ?? SUBAGENT_TAB_FALLBACK_LABEL}
        />
      );
    }
    return (
      <SideChatSurface
        key={selectedSideChat}
        childId={selectedSideChat}
        terminalReadOnly={!isOwnerLevel(permissionLevel)}
      >
        <SideChatPane
          childId={selectedSideChat}
          selectionParentId={
            (isMobile ? mobileSideChatsOpen : open && sideChatSelected) ? conversationId : undefined
          }
          onStart={(text) => startPendingSideChat(selectedSideChat, text)}
          pendingHarness={sideChatHarness}
        />
      </SideChatSurface>
    );
  };
  const selectedSideChatPane = renderSelectedSideChatPane();
  const closeSpace = (key: string) => {
    if (!spaceRail.canClose) return;
    closeIntentsRef.current.add(`space:${key}`);
    spaceRail.close(key);
  };
  const spaceStripState = { ...spaceRail, close: closeSpace };
  const closeSideChat = (childId: string) =>
    stopSideChat(childId, () => {
      closeIntentsRef.current.add(`sidechat:${childId}`);
      sideChats.close(childId);
    });

  // Closing the file on screen asks its viewer first, which confirms before
  // dropping edits it hasn't saved. Other file tabs have no mounted editor.
  // Memoized so FileViewer's Escape-to-close effect doesn't re-subscribe its
  // window keydown listener on every render — an inline arrow would change
  // identity each render and thrash the effect's add/remove cycle.
  // Closes a file tab without asking its viewer about unsaved edits.
  // Closing a file tab never collapses the rail; it returns to the prior view or Files.
  const closeFileNow = useCallback(
    (path: string) => {
      rememberClosedTab(conversationId, { kind: "file", path });
      onCloseFile(path);
    },
    [conversationId, onCloseFile],
  );
  const closeFile = useCallback(
    (path: string) => {
      const close = () => closeFileNow(path);
      if (path === selectedFilePath && guardFileNavigation) {
        guardFileNavigation(null, undefined, close);
      } else {
        close();
      }
    },
    [closeFileNow, guardFileNavigation, selectedFilePath],
  );
  const handleCloseTab = useCallback(() => {
    if (selectedFilePath !== null) closeFile(selectedFilePath);
  }, [closeFile, selectedFilePath]);
  const closePanel = (tab: DefaultWorkspaceTab) => {
    rememberClosedTab(conversationId, { kind: "panel", tab });
    onClosePanel(tab);
  };
  // Resolve shell tab keys to display labels. The terminals list is already
  // fetched elsewhere for the session, so this shares the same query cache.
  const { terminals } = useTerminals(terminalConvId);
  const terminalLabelFor = useCallback(
    (key: string) => {
      const t = terminals.find((term) => terminalTabKey(term) === key);
      if (!t) return key.replace(/^terminal:/, "");
      return terminalDisplayLabel(t);
    },
    [terminals],
  );
  const defaultTab = readDefaultWorkspaceTab();
  const tabOrder = [defaultTab, ...defaultWorkspaceTabs.filter((tab) => tab !== defaultTab)];
  const availablePanels = tabOrder.filter((tab) => {
    if (tab === "subagents") return true;
    if (tab === "github") return pending || showGithubTab;
    if (tab === "tasks") return showTasksTab;
    return pending || showFilesPanel;
  });
  const pinnedTabs = readPinnedWorkspaceTabs();
  const visiblePermanentTabs = [
    ...availablePanels.filter((tab) => pinnedTabs.includes(tab)),
    ...(showContentSearch && (pending || showFilesPanel) ? ["content-search" as const] : []),
  ];
  const unpinnedTabs = availablePanels.filter((tab) => !pinnedTabs.includes(tab));
  const visibleOpenPanels = openPanels.filter((tab) => unpinnedTabs.includes(tab));
  // Shells close only once the user confirms and their kill succeeds.
  const shellCloseCallbacks = (keys: string[]): ShellCloseCallbacks => ({
    onConfirmed: () => {
      for (const key of keys) closeIntentsRef.current.add(key);
    },
    onFailed: (key) => closeIntentsRef.current.delete(key),
  });
  const closeTerminal = (key: string) => onCloseTerminal(key, shellCloseCallbacks([key]));
  const [stripLayout, setStripLayout] = useState<WorkspaceTabStripLayoutInfo>({
    mode: "full",
    overflowCount: 0,
    activeWidth: 240,
    visible: [],
  });
  const collapsedMode = stripLayout.mode === "priority-collapse";
  const showMoreAction = collapsedMode && stripLayout.activeWidth >= 104;
  const visibleStripSet = useMemo(() => new Set(stripLayout.visible), [stripLayout.visible]);
  const isHiddenStripIndex = (index: number) =>
    stripLayout.overflowCount > 0 && !visibleStripSet.has(index);
  const filesOffset = visibleOpenPanels.length;
  const terminalsOffset = filesOffset + openFiles.length;
  const browsersOffset = terminalsOffset + openTerminals.length;
  const sideChatsOffset = browsersOffset + (showBrowserTab ? browsers.tabs.length : 0);
  const activePanelRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    revealWorkspaceTab(activePanelRef.current);
  }, [rightRailTab]);
  const openTabKeys = [
    ...visibleOpenPanels,
    ...openFiles.map((path) => `file:${path}`),
    ...openTerminals,
    ...(showBrowserTab ? browsers.tabs : []).map((tabId) => `browser:${tabId}`),
    ...sideChats.tabs.map((childId) => `sidechat:${childId}`),
    ...spaceRail.tabs.map((tab) => `space:${tab.key}`),
  ];
  const openTabsSignature = JSON.stringify(openTabKeys);
  // Forget confirmed shell closes once their tab leaves or the session changes.
  const previousTabsRef = useRef({ conversationId, signature: openTabsSignature });
  useEffect(() => {
    const previous = previousTabsRef.current;
    previousTabsRef.current = { conversationId, signature: openTabsSignature };
    if (previous.conversationId !== conversationId) {
      closeIntentsRef.current.clear();
      return;
    }
    const current: string[] = JSON.parse(openTabsSignature);
    for (const key of JSON.parse(previous.signature) as string[]) {
      if (!current.includes(key)) closeIntentsRef.current.delete(key);
    }
  }, [conversationId, openTabsSignature]);
  const showOpenTabs =
    !pending &&
    (visibleOpenPanels.length > 0 ||
      openFiles.length > 0 ||
      openTerminals.length > 0 ||
      sideChats.tabs.length > 0 ||
      spaceRail.tabs.length > 0 ||
      (showBrowserTab && browsers.tabs.length > 0));
  const newTabMenu = (menuAlign: "start" | "end") => (
    <NewTabMenu
      conversationId={terminalConvId}
      panels={unpinnedTabs}
      onOpenPanel={selectPermanentTab}
      onOpenBrowser={showBrowserTab ? addBrowserFromMenu : undefined}
      onOpen={noteMenuOrigin}
      onOpenSideChat={onNewSideChat}
      extraItems={spaceRail.newItems}
      onOpenTerminal={openTerminalTab}
      onCreateStart={onShellCreateStart}
      onCreateError={onShellCreateFailed}
      liveness={terminalLive}
      canEdit={isEditorLevel(terminalPermLevel)}
      menuAlign={menuAlign}
    />
  );
  // Floating panes leave a gutter beside the rail; dragging it resizes the rail too.
  const gutterHandle = floatingPanes && !contained && !maximized;
  const shortcutFor = (tab: RightRailTab) => {
    const index = visiblePermanentTabs.findIndex((candidate) => candidate === tab);
    return index === -1 ? undefined : String(index + 1);
  };
  const tabAriaShortcut = (tab: RightRailTab) => {
    const number = shortcutFor(tab);
    const action = number ? workspaceTabActionId(Number(number)) : null;
    const binding =
      action && isShortcutActionEnabled(action) ? resolveShortcutBindings(action)[0] : undefined;
    return binding ? shortcutAriaKeys(binding) : undefined;
  };
  const commitPermanentTab = (
    tab: RightRailTab,
    onSelect: (tab: RightRailTab) => void = onRightRailTabChange,
  ) => {
    // Files, Changes and Pull Requests need the session's host, so picking one wakes
    // an asleep sandbox.
    if ((tab === "files" || tab === "changes" || tab === "github") && conversationId) {
      requestSandboxWake(conversationId);
    }
    onSelect(tab);
  };
  const selectPermanentTab = (
    tab: RightRailTab,
    onSelect: (tab: RightRailTab) => void = onRightRailTabChange,
  ) => {
    leaveFileRef.current(null, () => commitPermanentTab(tab, onSelect));
  };
  useWorkspaceTabHotkeys((tabNumber) => {
    const tab = visiblePermanentTabs[tabNumber - 1];
    if (!tab) return;
    selectPermanentTab(tab, onTabShortcut);
  }, !pending && keyboardTarget);
  const handlePermanentTabNumber = (event: KeyboardEvent<HTMLDivElement>) => {
    if (
      !event.currentTarget.contains(event.target as Node) ||
      pending ||
      event.repeat ||
      !ownsShortcutKey(event.nativeEvent)
    ) {
      return;
    }
    // A saved platform default is the same logical digit range as an implicit default.
    const [binding] = resolveShortcutBindings("workspace.tab");
    const recorded = binding?.code !== "Digit*" || binding.modifiers.length !== 0;
    if (recorded) {
      if (!eventMatchesShortcutAction(event.nativeEvent, "workspace.tab")) return;
    } else if (
      !isShortcutActionEnabled("workspace.tab") ||
      event.shiftKey ||
      event.metaKey ||
      event.ctrlKey ||
      event.altKey
    )
      return;
    const digit = recorded ? (event.code.match(/^Digit([1-9])$/)?.[1] ?? event.key) : event.key;
    const tab = /^[1-9]$/.test(digit) ? visiblePermanentTabs[Number(digit) - 1] : undefined;
    if (!tab) return;
    event.preventDefault();
    event.stopPropagation();
    selectPermanentTab(tab);
  };
  const fixedPage =
    selectedFilePath === null &&
    selectedTerminalKey === null &&
    rightRailTab !== null &&
    (rightRailTab === "archive" ||
      visiblePermanentTabs.some((tab) => tab === rightRailTab) ||
      ((rightRailTab === "files" || rightRailTab === "subagents") &&
        !visibleOpenPanels.includes(rightRailTab)))
      ? rightRailTab
      : null;
  const fixedPageBeforeTabsRef = useRef<RightRailTab | null>(null);
  const hasNonFileTabs = openTabKeys.some((key) => !key.startsWith("file:"));
  const openTabCount = openTabKeys.length;
  const previousPageTabsRef = useRef({ conversationId, hasNonFileTabs });
  useEffect(() => {
    const previous = previousPageTabsRef.current;
    previousPageTabsRef.current = { conversationId, hasNonFileTabs };
    if (!open || previous.conversationId !== conversationId) fixedPageBeforeTabsRef.current = null;

    const point = returnPointRef.current;
    const closedPoint = point?.shown && !browsers.tabs.includes(point.tabId) ? point : null;
    if (closedPoint) returnPointRef.current = null;
    const restoreBrowserFocus = (key: string) => {
      if (!open || !closedPoint?.closing || closedPoint.railTab !== key) return;
      const focus = closedPoint.focus;
      if (focus && "element" in focus && focus.element.isConnected) {
        focus.element.focus();
      } else if (focus && "browser" in focus && key.startsWith("browser:")) {
        setBrowserFocus({
          viewId: browserViewId(conversationId, key.slice("browser:".length)),
          target: focus.browser,
        });
      }
    };
    // A soft tab can replace the scope selection (browser, side chat or
    // an unpinned page). Remember the fixed page while that selection is away.
    // AppShell already restores file-only closes, including their mobile drawer.
    const before = fixedPageBeforeTabsRef.current;
    const lastTabLeft =
      previous.conversationId === conversationId && openTabCount === 0 && previous.hasNonFileTabs;
    const returnPage = before ?? (showFilesPanel ? "files" : "subagents");
    if (open && lastTabLeft && rightRailTab !== returnPage) {
      onRightRailTabChange(returnPage, { explicit: false, fixed: true });
      restoreBrowserFocus(returnPage);
      return;
    }
    if (open && fixedPage !== null) fixedPageBeforeTabsRef.current = fixedPage;

    if (
      ((rightRailTab === "browser" && browsers.selected === null) ||
        (rightRailTab === "sidechat" &&
          sideChats.selected === null &&
          sideChatToOpen?.parentId !== conversationId) ||
        // A saved space tab waits for the session's spaces before it counts as gone.
        (rightRailTab === "space" && spaceRail.selected === null && !spaceRail.loading)) &&
      selectedFilePath === null &&
      selectedTerminalKey === null
    ) {
      if (open && !isMobile) {
        const keys = JSON.parse(openTabsSignature) as string[];
        const remaining = panelOptionsRef.current.filter(
          (option) => keys.includes(option.key) && !option.disabled,
        );
        // Browser tabs sit before side chats. Prefer the closest tab to the
        // left, then the first one to the right.
        const neighbour =
          rightRailTab === "browser"
            ? (remaining.findLast((option) => !option.key.startsWith("sidechat:")) ?? remaining[0])
            : remaining.at(-1);
        if (neighbour !== undefined) {
          if (isDefaultWorkspaceTab(neighbour.key)) {
            onRightRailTabChange(neighbour.key, { explicit: false });
          } else if (
            closedPoint?.closing &&
            closedPoint.railTab === neighbour.key &&
            openTerminals.includes(neighbour.key)
          ) {
            openTerminalTab(neighbour.key, {
              focus: closedPoint.focus !== null && "rail" in closedPoint.focus,
            });
          } else {
            neighbour.select();
          }
          restoreBrowserFocus(neighbour.key);
          return;
        }
      }
      onRightRailTabChange(returnPage, { explicit: false, fixed: true });
      restoreBrowserFocus(returnPage);
    } else if (browserSelected && browsers.selected !== null) {
      restoreBrowserFocus(`browser:${browsers.selected}`);
    }
  }, [
    rightRailTab,
    browserSelected,
    browsers.selected,
    browsers.tabs,
    sideChats.selected,
    sideChatToOpen,
    conversationId,
    spaceRail.selected,
    spaceRail.loading,
    selectedFilePath,
    selectedTerminalKey,
    open,
    isMobile,
    openTerminalTab,
    openTerminals,
    openTabsSignature,
    openTabCount,
    hasNonFileTabs,
    fixedPage,
    showFilesPanel,
    onRightRailTabChange,
  ]);
  // Whether the picker's current interaction came from the pointer or the
  // keyboard; decides whether closing it hands focus back to the trigger.
  const pickerInputRef = useRef<"pointer" | "keyboard">("keyboard");
  const markPickerPointer = useCallback(() => {
    pickerInputRef.current = "pointer";
  }, []);
  const markPickerKeyboard = useCallback(() => {
    pickerInputRef.current = "keyboard";
  }, []);
  const panelOptions: {
    key: string;
    label: string;
    active: boolean;
    select: () => void;
    disabled: boolean;
  }[] = [
    ...[...visiblePermanentTabs, ...visibleOpenPanels].map((tab) => ({
      key: tab,
      label: WORKSPACE_PANEL_TABS[tab].label,
      active:
        selectedFilePath === null &&
        selectedTerminalKey === null &&
        !browserSelected &&
        !sideChatSelected &&
        rightRailTab === tab,
      select: () => commitPermanentTab(tab),
      disabled: false,
    })),
    ...openFiles.map((path) => ({
      key: `file:${path}`,
      label: path,
      active: selectedFilePath === path,
      select: () => openFileViewer(path),
      disabled: false,
    })),
    ...openTerminals.map((key) => ({
      key,
      label: terminalLabelFor(key),
      active: selectedTerminalKey === key,
      select: () => openTerminalTab(key),
      disabled: closingTerminalKeys.includes(key),
    })),
    ...(showBrowserTab ? browsers.tabs : []).map((tabId, index) => ({
      key: `browser:${tabId}`,
      label: browsers.labelFor(tabId, index),
      active: browserSelected && browsers.selected === tabId,
      select: () => {
        browsers.select(tabId);
        onRightRailTabChange("browser");
      },
      disabled: false,
    })),
    ...sideChats.tabs.map((childId) => ({
      key: `sidechat:${childId}`,
      label: chatTabLabels[childId] ?? childId,
      active: sideChatSelected && sideChats.selected === childId,
      select: () => {
        sideChats.select(childId);
        onRightRailTabChange("sidechat");
      },
      disabled: false,
    })),
    ...spaceRail.tabs.map((tab) => ({
      key: `space:${tab.key}`,
      label: tab.label,
      active: spaceSelected && spaceRail.selected === tab.key,
      select: () => spaceRail.select(tab.key),
      disabled: false,
    })),
  ];
  const taskCount = useTaskCount(conversationId);
  const renderTabTrigger = (tab: WorkspacePanelTab) => {
    const presentation = workspacePanelTabPresentation(WORKSPACE_PANEL_TABS[tab], {
      contentSearchShortcutKeys: contentSearchShortcut.keys,
      contentSearchAriaShortcut: contentSearchShortcut.aria,
      pending,
      showFilesPanel,
      showGithubTab,
      showTasksTab,
      showContentSearch,
      changedCount,
      agentCount,
      subagentsWorking,
      digit: shortcutFor(tab),
      digitAriaShortcut: tabAriaShortcut(tab),
    });
    if (presentation === null) return null;
    const { icon: Icon, badge } = presentation;
    const summary = tab === "tasks" ? taskCount : null;
    const label = summary ?? presentation.label;
    return (
      <WorkspaceTabTooltip key={tab} label={label} shortcut={presentation.tooltipShortcut}>
        <TabsTrigger
          value={tab}
          aria-label={summary ?? presentation.ariaLabel}
          aria-keyshortcuts={presentation.ariaKeyShortcuts}
          data-workspace-tab={tab}
          disabled={pending}
          className={cn(
            "h-6 shrink-0 p-0 hover:border-1 hover:border-muted rounded-md!",
            summary ? "w-auto px-1" : "w-6",
          )}
        >
          <Icon />
          <span className={summary ? cn("text-xs font-medium", TASK_COUNT_COLOR) : "sr-only"}>
            {label}
          </span>
          {badge && <span className={badge.className}>{badge.text}</span>}
        </TabsTrigger>
      </WorkspaceTabTooltip>
    );
  };
  // The selected tab's view, beneath any open file or shell tab.
  const scopeView = activeView.scope;
  const frontTerminalKey = activeView.terminalKey;
  const frontFilePath = activeView.filePath;
  const fileViewerInFront = !pending && frontTerminalKey === null && frontFilePath !== null;
  const [unsafeToUnmount, setUnsafeToUnmount] = useState(false);
  const effectivePanelWidth = !open
    ? 0
    : maximized
      ? measuredContentWidth > 0
        ? measuredContentWidth
        : width
      : width;
  const dockedTreeResize = useRememberedPaneWidth(
    DOCKED_FILE_TREE_WIDTH_SPEC,
    railContentRef,
    effectivePanelWidth > 0 ? effectivePanelWidth : null,
  );
  // Dock the file tree beside the open file only when the right panel already has room for both.
  // Keep docked during an active drag while the panel can still fit the minimum tree and viewer.
  const canDockFileTree = showFilesPanel && !pending && fileViewerInFront && !isMobile && open;
  const fileTreeDocked =
    canDockFileTree &&
    ((dockedTreeResize.resizing &&
      shouldDockFileTree(effectivePanelWidth, DOCKED_FILE_TREE_MIN_WIDTH_PX)) ||
      shouldDockFileTree(effectivePanelWidth, dockedTreeResize.preferredWidth));
  // Latch the full tree once shown while a file stays open so undocking preserves expansion,
  // scroll, and search/filter inputs; Changes stays mounted independently with its own state.
  const [dockedTreeLatch, setDockedTreeLatch] = useState<{
    conversationId: string;
    active: boolean;
  }>({ conversationId, active: false });
  useEffect(() => {
    if (!fileViewerInFront) {
      setDockedTreeLatch((prev) =>
        prev.active || prev.conversationId !== conversationId
          ? { conversationId, active: false }
          : prev,
      );
      return;
    }
    if (fileTreeDocked) {
      setDockedTreeLatch((prev) =>
        prev.active && prev.conversationId === conversationId
          ? prev
          : { conversationId, active: true },
      );
      return;
    }
    setDockedTreeLatch((prev) =>
      prev.conversationId !== conversationId ? { conversationId, active: false } : prev,
    );
  }, [fileViewerInFront, fileTreeDocked, conversationId]);
  const dockedTreeLatched =
    dockedTreeLatch.active &&
    dockedTreeLatch.conversationId === conversationId &&
    fileViewerInFront;
  const changesPanelMounted =
    showFilesPanel && !pending && scopeView === "files" && activeView.flat;
  const changesPanelVisible = changesPanelMounted && !terminalShown && selectedFilePath === null;
  // Stays mounted behind a file or shell to keep tree expansion, listing and scroll.
  const fullTreeMounted =
    showFilesPanel &&
    !pending &&
    ((scopeView === "files" && !activeView.flat) || fileTreeDocked || dockedTreeLatched);
  const fullTreeActive =
    fullTreeMounted &&
    scopeView === "files" &&
    !activeView.flat &&
    !terminalShown &&
    selectedFilePath === null;
  const fullTreeVisible = fullTreeActive || fileTreeDocked;
  // Desktop Close (⌘W / Ctrl+W) while the rail, or its embedded browser view,
  // has focus: close the tab on screen. A fixed page consumes Close so
  // only the workspace collapse control and shortcut can hide the rail.
  // Otherwise AppShell's handler leaves the session.
  useDesktopCommand(
    "close",
    (event) => {
      const browserFocused =
        event.browserViewId !== null && event.browserViewId === browsers.viewId;
      if (!browserFocused && !railRef.current?.contains(document.activeElement)) return false;
      if (pending) return true;
      // Like the tab strip, a page counts as selected only with no shell selected.
      const openPanel =
        selectedTerminalKey === null
          ? visibleOpenPanels.find((tab) => tab === rightRailTab)
          : undefined;
      if (terminalShown && selectedTerminalKey !== null) {
        // Viewers can't close shells; the tab shows no close button for them either.
        if (!isEditorLevel(terminalPermLevel)) return true;
        // A terminal already closing gets no second request.
        if (!closingTerminalKeys.includes(selectedTerminalKey)) closeTerminal(selectedTerminalKey);
      } else if (selectedFilePath !== null) {
        handleCloseTab();
      } else if (scopeView === "sidechat" && sideChats.selected !== null) {
        void closeSideChat(sideChats.selected);
      } else if (scopeView === "space" && spaceRail.selected !== null) {
        closeSpace(spaceRail.selected);
      } else if (scopeView === "browser" && browsers.selected !== null) {
        void closeBrowserTab(browsers.selected);
      } else if (openPanel !== undefined) {
        closePanel(openPanel);
      } else {
        return true;
      }
      // Keep focus in the rail, so the next Close closes the tab shown next.
      railContentRef.current?.focus({ preventScroll: true });
      return true;
    },
    { priority: 10 },
  );
  useEffect(() => {
    const point = returnPointRef.current;
    if (!point) return;
    if (browserSelected && browsers.selected === point.tabId) point.shown = true;
    // Closing the tab also moves the selection; only a switch while it's open forgets.
    else if (point.shown && browsers.tabs.includes(point.tabId)) returnPointRef.current = null;
  });
  // Desktop ⇧⌘[ / ⇧⌘] step through the tabs in strip order; ⇧⌘T reopens the last closed one.
  // Leaves the file on screen, if any, once its viewer allows it (it confirms unsaved
  // edits). A ref, so a reopen that finishes later asks about the file shown by then.
  const leaveFileRef = useRef<(path: string | null, commit: () => void) => void>((_path, commit) =>
    commit(),
  );
  leaveFileRef.current = (path, commit) => {
    if (selectedFilePath !== null && guardFileNavigation) {
      guardFileNavigation(path, undefined, commit);
    } else {
      commit();
    }
  };
  const showAdjacentTab = (step: -1 | 1) => {
    const options = panelOptions.filter((option) => !option.disabled);
    const index = options.findIndex((option) => option.active);
    const target =
      index === -1 && step === -1 ? options.at(-1) : options.at((index + step) % options.length);
    if (!target) return;
    const show = () => {
      target.select();
      onReveal?.();
    };
    // Opening a file asks about the one on screen itself; any other tab replaces it here.
    if (target.key.startsWith("file:")) show();
    else leaveFileRef.current(null, show);
  };
  // Tabs that "Close other tabs" and "Close all tabs" close, in strip order. Shells
  // kill their processes, so they close together after one confirmation.
  const canCloseShells = isEditorLevel(terminalPermLevel);
  const bulkClosableTabs: {
    key: string;
    closeNow: () => void;
    shell?: true;
  }[] = [
    ...visibleOpenPanels.map((tab) => ({
      key: tab,
      closeNow: () => closePanel(tab),
    })),
    ...openFiles.map((path) => ({
      key: `file:${path}`,
      closeNow: () => closeFileNow(path),
    })),
    // A confirmed shell close stays recorded until its tab leaves, so a slow kill isn't
    // requested again.
    ...(canCloseShells ? openTerminals : [])
      .filter((key) => !closingTerminalKeys.includes(key) && !closeIntentsRef.current.has(key))
      .map((key) => ({ key, closeNow: () => {}, shell: true as const })),
    ...(showBrowserTab ? browsers.tabs : []).map((tabId) => ({
      key: `browser:${tabId}`,
      closeNow: () => void closeBrowserTab(tabId),
    })),
    ...sideChats.tabs.map((childId) => ({
      key: `sidechat:${childId}`,
      closeNow: () => void closeSideChat(childId),
    })),
    ...(spaceRail.canClose ? spaceRail.tabs : []).map((tab) => ({
      key: `space:${tab.key}`,
      closeNow: () => closeSpace(tab.key),
    })),
  ];
  // The tab a bulk close keeps, selected once the closed tabs (and any file viewer among
  // them) have left the screen, so opening it doesn't ask about the closed file again.
  const [pendingSelectKey, setPendingSelectKey] = useState<string | null>(null);
  const panelOptionsRef = useRef(panelOptions);
  panelOptionsRef.current = panelOptions;
  useEffect(() => {
    if (pendingSelectKey === null) return;
    setPendingSelectKey(null);
    const option = panelOptionsRef.current.find((candidate) => candidate.key === pendingSelectKey);
    if (option && !option.active) option.select();
  }, [pendingSelectKey]);
  // Closes every bulk-closable tab except `keepKey`, which is then shown.
  const closeTabsExcept = (keepKey: string | null) => {
    const closing = bulkClosableTabs.filter((tab) => tab.key !== keepKey);
    if (closing.length === 0) return;
    const commit = () => {
      const browserReturn = returnPointRef.current;
      if (browserReturn && closing.some((tab) => tab.key === `browser:${browserReturn.tabId}`)) {
        returnPointRef.current = null;
      }
      const shellKeys: string[] = [];
      for (const tab of closing) {
        if (tab.shell) shellKeys.push(tab.key);
        else tab.closeNow();
      }
      if (shellKeys.length > 0) onCloseTerminals(shellKeys, shellCloseCallbacks(shellKeys));
      setPendingSelectKey(keepKey);
    };
    // The file on screen confirms unsaved edits once for the whole batch.
    const closesShownFile =
      selectedFilePath !== null && closing.some((tab) => tab.key === `file:${selectedFilePath}`);
    if (closesShownFile) leaveFileRef.current(null, commit);
    else commit();
  };
  const singleCloseFor = new Map<string, () => void>([
    ...visibleOpenPanels.map((tab) => [tab, () => closePanel(tab)] as const),
    ...openFiles.map((path) => [`file:${path}`, () => closeFile(path)] as const),
    ...(canCloseShells ? openTerminals : [])
      .filter((key) => !closingTerminalKeys.includes(key))
      .map((key) => [key, () => closeTerminal(key)] as const),
    ...(showBrowserTab ? browsers.tabs : []).map(
      (tabId) => [`browser:${tabId}`, () => void closeBrowserTab(tabId)] as const,
    ),
    ...sideChats.tabs.map(
      (childId) => [`sidechat:${childId}`, () => void closeSideChat(childId)] as const,
    ),
  ]);
  const closeActionsFor = (key: string): OpenTabCloseActions => ({
    close: singleCloseFor.get(key),
    closeOthers: bulkClosableTabs.some((tab) => tab.key !== key)
      ? () => closeTabsExcept(key)
      : undefined,
    closeAll: bulkClosableTabs.length > 0 ? () => closeTabsExcept(null) : undefined,
  });
  const pickerOverflowDescId = useId();
  const pickerSlotRef = useRef<HTMLSpanElement>(null);
  const hasPickerOverflowBadge = showOpenTabs && stripLayout.overflowCount > 0;
  const activeTabKey = panelOptions.find((option) => option.active)?.key ?? null;
  // The session and what its rail shows, apart from the browser tab a reopen selects itself.
  const railView = [
    conversationId,
    rightRailTab,
    selectedFilePath,
    selectedTerminalKey,
    sideChats.selected,
  ].join("\n");
  // Counts changes to it, so picking another tab and coming back still counts as a pick.
  const railViewRef = useRef({ view: railView, changes: 0 });
  if (railViewRef.current.view !== railView) {
    railViewRef.current = { view: railView, changes: railViewRef.current.changes + 1 };
  }
  const reopenCountRef = useRef(0);
  // The latest reopen that brought the rail to its browser tab.
  const shownReopenRef = useRef(0);
  // A reopen that finishes after this panel unmounted leaves the next session's rail alone.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  // Reopens a closed browser tab at its page; the history entry goes once the view opens.
  const reopenBrowserTab = (closed: ClosedTab, url: string, reopenId: number) => {
    const history = closedTabsBySession.get(conversationId) ?? [];
    if (!history.includes(closed) || reopeningTabs.has(closed)) return;
    reopeningTabs.add(closed);
    const changesBefore = railViewRef.current.changes;
    // Anything the user shows in the rail meanwhile (a file, even one closed again) keeps
    // the reopened tab in the background.
    const railUnchanged = () => mountedRef.current && railViewRef.current.changes === changesBefore;
    void browsers.reopen(url, { mayShow: railUnchanged }).then(({ ok, error }) => {
      reopeningTabs.delete(closed);
      if (!ok) {
        // It stays in the history so the next Reopen Closed Tab can try again.
        toast.error(`Couldn't reopen the browser tab${error ? `: ${error}` : "."}`);
        return;
      }
      const current = closedTabsBySession.get(conversationId) ?? [];
      if (current.includes(closed)) current.splice(current.indexOf(closed), 1);
      // A tab picked while the page loaded, or a later reopen already shown, keeps the
      // rail where it is. A later reopen that failed doesn't.
      const showable = () => reopenId > shownReopenRef.current && railUnchanged();
      if (!showable()) return;
      // A file opened while the page loaded asks again before the rail leaves it.
      leaveFileRef.current(null, () => {
        if (!showable()) return;
        shownReopenRef.current = reopenId;
        onRightRailTabChange("browser");
      });
    });
    onReveal?.();
  };
  const reopenClosedTab = () => {
    const closedTabs = closedTabsBySession.get(conversationId) ?? [];
    const index = closedTabs.findLastIndex((tab) => !reopeningTabs.has(tab));
    const closed = closedTabs[index];
    if (!closed) return;
    const reopenId = ++reopenCountRef.current;
    if (closed.kind === "browser" && closed.url !== undefined) {
      const { url } = closed;
      // Ask about the file on screen first, so keeping its edits reopens nothing.
      leaveFileRef.current(null, () => reopenBrowserTab(closed, url, reopenId));
      return;
    }
    // The tab leaves the history only once it reopens; keeping a file's edits keeps it there.
    leaveFileRef.current(closed.kind === "file" ? closed.path : null, () => {
      const current = closedTabsBySession.get(conversationId) ?? [];
      if (!current.includes(closed)) return;
      current.splice(current.indexOf(closed), 1);
      // This reopen is shown now, so an earlier browser reopen still loading stays behind it.
      shownReopenRef.current = reopenId;
      if (closed.kind === "file") openFileViewer(closed.path);
      else if (closed.kind === "panel") commitPermanentTab(closed.tab);
      else {
        browsers.add();
        onRightRailTabChange("browser");
      }
      onReveal?.();
    });
  };
  const tabCommandsActive = !pending && !contained;
  useDesktopCommand("previous-tab", tabCommandsActive ? () => showAdjacentTab(-1) : null);
  useDesktopCommand("next-tab", tabCommandsActive ? () => showAdjacentTab(1) : null);
  useDesktopCommand("reopen-closed-tab", tabCommandsActive ? reopenClosedTab : null);
  const rail = (
    <aside
      aria-label="Workspace"
      ref={railInertRef}
      aria-hidden={!open}
      tabIndex={-1}
      // The resize hook can starve the rail to width 0 while it stays mounted;
      // marking it collapsed keeps index.css's safe-area padding off it so a
      // zero-width rail can't paint a ghost bg-card strip on native shells.
      data-collapsed={width === 0 || undefined}
      // Full-height desktop surface flush to the window edge, separated from
      // the main content by a left divider — no outer margin, rounding, or
      // shadow (mirrors the left sidebar). AppShell reserves the panel width
      // from ChatHeader, so the pane extends to the top without sitting under
      // the existing session action cluster.
      // ``@container/rail`` makes the rail a named container-query context so
      // the tab strip can switch scroll behavior on the rail's own width
      // (see the strip below) without a JS width listener.
      //
      // Maximized: break out of the flex row and stretch across the content
      // region (absolute inset-0) so the rail owns the full width, keeping the
      // same flush/bordered styling — only the width changes. The resize
      // handle is suppressed in that state — there's no neighbor to resize
      // against.
      data-maximized={maximized || undefined}
      data-state={open ? "open" : "closed"}
      data-animate-visibility={animateVisibility || undefined}
      data-resizing={resizing || undefined}
      className={cn(
        "workspace-panel-motion @container/rail relative z-40 hidden md:flex md:min-h-0 md:flex-col md:overflow-hidden md:border-l md:border-border md:bg-card",
        maximized ? "md:absolute md:inset-0" : "md:shrink-0",
        // A full screen space meets the window's edge with the sidebar closed.
        spaceFullScreen && !sidebarOpen && "md:border-l-0",
        contained &&
          "flex min-h-0 flex-col overflow-hidden border-l border-border bg-card shrink-0",
        contained && maximized && "absolute inset-0",
      )}
      // Width is fixed by the resize handle normally; maximized ignores it and
      // stretches to the absolute inset instead. The width doubles as the
      // reservation index.css caps the rail's lateral safe-area insets to.
      style={
        maximized
          ? undefined
          : ({
              width: open ? width : 0,
              "--omnigent-reserved-width": `${width}px`,
            } as CSSProperties)
      }
    >
      <div
        data-workspace-panel-inner
        className={cn(
          "relative flex h-full min-h-0 shrink-0 flex-col",
          // Skips rendering the subtree without discarding it, so a warm switch
          // never shows the outgoing session's contents but pays no full recalc.
          masked && "[content-visibility:hidden]",
        )}
        style={{ width: maximized ? "100%" : width }}
      >
        {/* Left-edge horizontal resize handle — suppressed while maximized. */}
        {!maximized && (
          <WorkspaceRailEdgeHandle
            handleProps={handleProps}
            pending={pending}
            bare={gutterHandle}
          />
        )}
        {/* The default nav tab comes first; the remaining tabs keep their relative order. */}
        {/* Narrow rails use the picker for fixed panels, leaving room for open tabs. */}
        <div
          ref={tabListRef}
          role="toolbar"
          aria-label="Workspace tabs"
          onKeyDown={handlePermanentTabNumber}
          tabIndex={-1}
          className="workspace-tab-strip shrink-0 flex items-center overflow-x-hidden border-b border-border px-2 py-3"
        >
          {!spaceFullScreen && (visiblePermanentTabs.length > 0 || true) && (
            <Tabs
              className={cn("shrink-0", showOpenTabs && "@max-[400px]/rail:hidden")}
              // Soft tabs own their highlight. A vanished shell falls back to a
              // fixed page, so only live shell selections suppress its highlight.
              value={
                pending
                  ? "__pending__"
                  : selectedFilePath !== null ||
                      browserSelected ||
                      sideChatSelected ||
                      spaceSelected ||
                      terminalShown
                    ? "__tab__"
                    : (rightRailTab ?? "__empty__")
              }
              onValueChange={(value) => selectPermanentTab(value as RightRailTab)}
              componentId="chat.right_rail.tabs"
            >
              <TabsList variant="pill" className="gap-1">
                {visiblePermanentTabs.map(renderTabTrigger)}
                <WorkspaceTabTooltip label="Archive Library">
                  <TabsTrigger
                    value="archive"
                    aria-label="Archive Library"
                    className="size-6 shrink-0 p-0 hover:border-1 hover:border-muted rounded-md!"
                  >
                    <ArchiveIcon />
                    <span className="sr-only">Archive Library</span>
                  </TabsTrigger>
                </WorkspaceTabTooltip>
              </TabsList>
            </Tabs>
          )}
          {/* The divider follows the fixed panel icons' visibility. */}
          {!spaceFullScreen && visiblePermanentTabs.length > 0 && (
            <div
              aria-hidden
              className={cn(
                "mx-2 h-[14px] w-px shrink-0 self-center bg-border-strong",
                showOpenTabs && "@max-[400px]/rail:hidden",
              )}
            />
          )}
          {!spaceFullScreen && showOpenTabs && (
            <>
              {/* Open tabs fill the space before the pinned trailing controls. */}
              <WorkspaceTabsScroller
                overflowReservePx={24}
                hasOverflowBadge={hasPickerOverflowBadge}
                trailingPickerRef={pickerSlotRef}
                unbadgedPickerWidthPx={24}
                badgedPickerWidthPx={48}
                onLayoutChange={setStripLayout}
              >
                {visibleOpenPanels.map((tab, index) => {
                  const { label, icon: Icon } = WORKSPACE_PANEL_TABS[tab];
                  const active =
                    rightRailTab === tab &&
                    selectedFilePath === null &&
                    selectedTerminalKey === null;
                  return (
                    <WorkspaceStripTab
                      key={tab}
                      tabRef={active ? activePanelRef : undefined}
                      label={label}
                      tooltip={label}
                      icon={<Icon className="size-4 shrink-0" />}
                      active={active}
                      collapsed={collapsedMode && !active}
                      hidden={isHiddenStripIndex(index)}
                      showMoreAction={showMoreAction}
                      closable
                      mode="inner-tab"
                      closeActions={closeActionsFor(tab)}
                      onSelect={() => selectPermanentTab(tab)}
                      onClose={() => closePanel(tab)}
                    />
                  );
                })}
                <FileTabsStrip
                  openFiles={openFiles}
                  activeFilePath={selectedFilePath}
                  collapsedMode={collapsedMode}
                  showMoreAction={showMoreAction}
                  isHiddenIndex={isHiddenStripIndex}
                  indexOffset={filesOffset}
                  onFileSelect={openFileViewer}
                  onCloseFile={closeFile}
                  closeActionsFor={closeActionsFor}
                />
                <TerminalTabsStrip
                  openTerminals={openTerminals}
                  activeTerminalKey={selectedTerminalKey}
                  closingKeys={closingTerminalKeys}
                  canClose={canCloseShells}
                  collapsedMode={collapsedMode}
                  showMoreAction={showMoreAction}
                  isHiddenIndex={isHiddenStripIndex}
                  indexOffset={terminalsOffset}
                  labelFor={terminalLabelFor}
                  onSelect={openTerminalTab}
                  onClose={closeTerminal}
                  closeActionsFor={closeActionsFor}
                />
                {showBrowserTab &&
                  browsers.tabs.map((tabId, index) => {
                    const active = browserSelected && browsers.selected === tabId;
                    const label = browsers.labelFor(tabId, index);
                    return (
                      <WorkspaceStripTab
                        key={tabId}
                        tabRef={active ? activeBrowserRef : undefined}
                        label={label}
                        tooltip={label}
                        icon={<BrowserTabFavicon url={browsers.faviconFor(tabId)} />}
                        active={active}
                        collapsed={collapsedMode && !active}
                        hidden={isHiddenStripIndex(browsersOffset + index)}
                        showMoreAction={showMoreAction}
                        closable
                        mode="inner-tab"
                        closeActions={closeActionsFor(`browser:${tabId}`)}
                        onSelect={() => {
                          browsers.select(tabId);
                          onRightRailTabChange("browser");
                        }}
                        onClose={() => void closeBrowserTab(tabId)}
                      />
                    );
                  })}
                {sideChats.tabs.map((childId, index) => {
                  const active = sideChatSelected && sideChats.selected === childId;
                  const label = chatTabLabels[childId] ?? childId;
                  return (
                    <WorkspaceStripTab
                      key={childId}
                      tabRef={active ? activeSideChatRef : undefined}
                      label={label}
                      tooltip={label}
                      icon={<MessagesSquareIcon className="size-4 shrink-0" />}
                      active={active}
                      collapsed={collapsedMode && !active}
                      hidden={isHiddenStripIndex(sideChatsOffset + index)}
                      showMoreAction={showMoreAction}
                      closable
                      mode="inner-tab"
                      closeActions={closeActionsFor(`sidechat:${childId}`)}
                      onSelect={() => {
                        sideChats.select(childId);
                        onRightRailTabChange("sidechat");
                      }}
                      onClose={() => closeSideChat(childId)}
                    />
                  );
                })}
                <SpaceRailTabStrip state={spaceStripState} active={spaceSelected} />
              </WorkspaceTabsScroller>
            </>
          )}
          {/* With no open tabs, "+" sits right after the nav tabs. */}
          {!pending && !spaceFullScreen && !showOpenTabs && newTabMenu("start")}
          {/* A full screen space fills the bar with its own controls. */}
          {spaceFullScreen && (
            <SpaceFullScreenSlot
              onToolbar={setSpaceToolbar}
              sidebarOpen={sidebarOpen}
              onOpenSidebar={onOpenSidebar}
            />
          )}
          {/* The picker and fullscreen toggle form the trailing control group,
            pinned right outside the tab viewport; "+" joins it once tabs exist. */}
          <div className="ml-auto flex shrink-0 items-center gap-1 pl-1">
            {!spaceFullScreen && showOpenTabs && newTabMenu("end")}
            {!spaceFullScreen && panelOptions.length > 0 && (
              <span ref={pickerSlotRef} className="inline-flex shrink-0">
                <DropdownMenu
                  onOpenChange={(isOpen) => {
                    if (isOpen) markPickerKeyboard();
                  }}
                >
                  <WorkspaceTabTooltip label="Select panel">
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        className={cn(
                          "shrink-0",
                          hasPickerOverflowBadge
                            ? "h-6 w-12 justify-center gap-0.5 px-1 text-xs font-medium tabular-nums"
                            : "size-6",
                        )}
                        aria-label="Select panel"
                        aria-describedby={hasPickerOverflowBadge ? pickerOverflowDescId : undefined}
                        disabled={pending}
                      >
                        {hasPickerOverflowBadge && (
                          <>
                            <span aria-hidden>+{stripLayout.overflowCount}</span>
                            <span id={pickerOverflowDescId} className="sr-only">
                              {stripLayout.overflowCount} hidden open{" "}
                              {stripLayout.overflowCount === 1 ? "tab" : "tabs"}
                            </span>
                          </>
                        )}
                        <ChevronDownIcon className="size-3.5 shrink-0" />
                      </Button>
                    </DropdownMenuTrigger>
                  </WorkspaceTabTooltip>
                  <DropdownMenuContent
                    align="end"
                    className="max-w-[min(32rem,calc(100vw-2rem))]"
                    onPointerDown={markPickerPointer}
                    // A press that began on the trigger selects on release, with no
                    // pointerdown inside the menu.
                    onPointerUp={markPickerPointer}
                    onPointerDownOutside={markPickerPointer}
                    onKeyDown={markPickerKeyboard}
                    // Restoring focus after a mouse pick reopens the trigger's tooltip and
                    // leaves it hanging; keyboard picks keep Radix's focus restore.
                    onCloseAutoFocus={(event) => {
                      if (pickerInputRef.current === "pointer") event.preventDefault();
                    }}
                  >
                    <SuppressBrowserView />
                    <DropdownMenuLabel>Panels</DropdownMenuLabel>
                    {panelOptions.map((option) => (
                      <DropdownMenuItem
                        key={option.key}
                        onSelect={() => {
                          if (option.key.startsWith("file:")) option.select();
                          else leaveFileRef.current(null, option.select);
                        }}
                        disabled={option.disabled}
                        title={option.label}
                        aria-current={option.active ? "true" : undefined}
                      >
                        <span className="min-w-0 flex-1 truncate">{option.label}</span>
                        {option.active && <CheckIcon className="size-4" aria-hidden />}
                      </DropdownMenuItem>
                    ))}
                    {bulkClosableTabs.length > 0 && (
                      <>
                        <DropdownMenuSeparator />
                        {/* With nothing shown there's no tab to keep, so "other" would mean all. */}
                        <DropdownMenuItem
                          disabled={
                            activeTabKey === null ||
                            !bulkClosableTabs.some((tab) => tab.key !== activeTabKey)
                          }
                          onSelect={() => {
                            if (activeTabKey !== null) closeTabsExcept(activeTabKey);
                          }}
                        >
                          Close other tabs
                        </DropdownMenuItem>
                        <DropdownMenuItem onSelect={() => closeTabsExcept(null)}>
                          Close all tabs
                        </DropdownMenuItem>
                      </>
                    )}
                  </DropdownMenuContent>
                </DropdownMenu>
              </span>
            )}
            {spaceFullScreen ? (
              // Leaving a full screen space shows its session, so the button shows the session's
              // harness, with its composer controls in a popover.
              <SpaceOpenSessionButton
                sessionId={conversationId}
                onOpenSession={onToggleMaximized}
                className="text-muted-foreground hover:text-foreground"
              />
            ) : (
              <WorkspaceTabTooltip
                label={fullScreenLabel}
                // Escape exits full screen only from a file; other tabs keep Escape for themselves.
                shortcut={fileViewerInFront && maximized && !isMobile ? [ESC_KEY] : undefined}
              >
                <Button
                  type="button"
                  variant="ghost"
                  aria-label={fullScreenLabel}
                  aria-pressed={maximized}
                  onClick={onToggleMaximized}
                  disabled={pending}
                  size="icon-xs"
                  className="flex size-6 text-muted-foreground hover:text-foreground"
                >
                  {maximized ? (
                    <MinimizeIcon className="size-4" />
                  ) : (
                    <MaximizeIcon className="size-4" />
                  )}
                </Button>
              </WorkspaceTabTooltip>
            )}
          </div>
        </div>
        {/* Content slot: docked file tree + file viewer when wide, else one active view. */}
        <div
          ref={railContentRef}
          data-workspace-panel-content
          // A click on any part of a tab focuses the rail, so Close (⌘W) closes that tab.
          tabIndex={-1}
          className={cn(
            "relative flex min-h-0 flex-1 overflow-hidden focus:outline-none",
            fileTreeDocked ? "flex-row" : "flex-col",
          )}
        >
          <DeferredWorkspaceContent
            conversationId={conversationId}
            visible={
              isMobile
                ? fileViewerInFront && mobileFileTarget !== null
                : open && !inert && (maximized || width > 0)
            }
            preserve={
              unsafeToUnmount ||
              (!pending &&
                frontTerminalKey === null &&
                frontFilePath === null &&
                rightRailTab === "archive")
            }
          >
            <RenderErrorBoundary
              name="this workspace pane"
              resetKey={JSON.stringify([
                conversationId,
                rightRailTab,
                frontFilePath,
                frontTerminalKey,
                sideChats.selected,
                browsers.viewId,
                spaceRail.selected,
              ])}
            >
              {/* Phones use AppShell's drawer instead; one mounted panel keeps the input state single-owner. */}
              {showContentSearch && showFilesPanel && !pending && !isMobile && (
                <div
                  className={cn(
                    "min-h-0 flex-1 flex-col",
                    rightRailTab === "content-search" && selectedFilePath === null && !terminalShown
                      ? "flex"
                      : "hidden",
                  )}
                >
                  <RenderErrorBoundary
                    name="this workspace pane"
                    resetKey={JSON.stringify([conversationId, rightRailTab === "content-search"])}
                  >
                    <ContentSearchPanel
                      inputRef={contentSearchInputRef}
                      key={conversationId}
                      conversationId={conversationId}
                      onFileSelect={openFileViewer}
                    />
                  </RenderErrorBoundary>
                </div>
              )}
              {changesPanelMounted && (
                <div
                  className={cn(
                    "flex min-h-0 flex-1 flex-col",
                    !changesPanelVisible && "invisible absolute inset-0",
                  )}
                >
                  <RenderErrorBoundary
                    name="this workspace pane"
                    resetKey={JSON.stringify([conversationId, "changes"])}
                  >
                    <FilesPanel
                      conversationId={contained ? conversationId : undefined}
                      frameless
                      onFileSelect={openFileViewer}
                      flatView
                      showHidden={filesPanelShowHidden}
                      onShowHiddenChange={onShowHiddenChange}
                      sort={filesPanelSort}
                      onSortChange={onSortChange}
                    />
                  </RenderErrorBoundary>
                </div>
              )}
              {fullTreeMounted && (
                <div
                  data-testid={fileTreeDocked ? "workspace-docked-file-tree" : undefined}
                  className={cn(
                    "flex min-h-0 flex-col",
                    fileTreeDocked ? "relative shrink-0 border-r border-border" : "flex-1",
                    // Not display:none: hidden rows would measure 0px and collapse
                    // the virtualized tree's height, losing its scroll position.
                    !fullTreeVisible && "invisible absolute inset-0",
                  )}
                  style={fileTreeDocked ? { width: dockedTreeResize.width } : undefined}
                >
                  <RenderErrorBoundary
                    name="this workspace pane"
                    resetKey={JSON.stringify([conversationId, "files"])}
                  >
                    <FilesPanel
                      conversationId={contained ? conversationId : undefined}
                      frameless
                      onFileSelect={openFileViewer}
                      flatView={false}
                      visible={fullTreeVisible}
                      showHidden={filesPanelShowHidden}
                      onShowHiddenChange={onShowHiddenChange}
                      sort={filesPanelSort}
                      onSortChange={onSortChange}
                      activeFilePath={fileTreeDocked ? frontFilePath : null}
                    />
                  </RenderErrorBoundary>
                  {fileTreeDocked && (
                    <PaneResizeHandle
                      resize={dockedTreeResize}
                      testId="workspace-docked-file-tree-resize-handle"
                      grip
                    />
                  )}
                </div>
              )}
              {pending ? (
                <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 text-muted-foreground">
                  <Spinner />
                  <span className="text-ui">Starting workspace…</span>
                </div>
              ) : frontTerminalKey !== null ? (
                // Show the selected shell's xterm only while its terminal is actually
                // present. The selection is sticky (AppShell never prunes it off the
                // list), so during a transient terminals-list churn this falls back to
                // the default view and the xterm reappears when the terminal returns.
                <RailTerminalView
                  conversationId={terminalConvId}
                  terminalKey={frontTerminalKey}
                  readOnly={!isOwnerLevel(terminalPermLevel)}
                  autoFocus={autoFocusSelectedTerminal}
                />
              ) : frontFilePath !== null ? (
                <div
                  data-testid="workspace-file-view-slot"
                  className={cn(
                    "flex min-h-0 min-w-0 flex-1 flex-col",
                    dockedTreeResize.resizing && "pointer-events-none",
                  )}
                >
                  <ResponsiveViewerSlot mobile={isMobile} mobileTarget={mobileFileTarget}>
                    <FileViewer
                      syncUrl={!contained}
                      agentId={agentId}
                      mobileOverlay={isMobile}
                      frameless
                      open
                      mediaActive={isMobile ? mobileFileTarget != null : open}
                      conversationId={conversationId}
                      path={frontFilePath}
                      position={filePosition}
                      onClose={isMobile && onMobileFileClose ? onMobileFileClose : onShowScopeView}
                      onCloseTab={
                        isMobile && onMobileFileClose ? onMobileFileClose : handleCloseTab
                      }
                      onExitFullScreen={maximized && !isMobile ? onToggleMaximized : undefined}
                      onNavigateTo={openFileViewer}
                      permissionLevel={permissionLevel}
                      onCommentsOpenChange={onCommentsOpenChange}
                      onUnsafeToUnmountChange={setUnsafeToUnmount}
                      onFilePresentationChange={handleFilePresentationChange}
                      onContentFitWidth={handleFileContentFitWidth}
                      contentFitBaselineOffsetPx={fileTreeDocked ? dockedTreeResize.width : 0}
                      onShare={onShareFile}
                      shareDisabledReason={shareDisabledReason}
                      sort={filesPanelSort}
                    />
                  </ResponsiveViewerSlot>
                </div>
              ) : scopeView === "archive" ? (
                <ArchiveLibraryRail
                  activeConversationId={conversationId}
                  initialProject={archiveInitialProject}
                  initialHostId={archiveInitialHostId}
                />
              ) : scopeView === "space" && spaceRail.selected !== null ? (
                // Phones show the space in its drawer; the hidden rail keeps only the
                // selection for a return to desktop, so the space never runs twice.
                isMobile ? null : (
                  spaceRail.render(spaceRail.selected, {
                    fullScreen: spaceFullScreen,
                    toolbar: spaceFullScreen ? spaceToolbar : null,
                  })
                )
              ) : scopeView === "sidechat" ? (
                // A side chat: a forked child conversation streamed here in its own
                // scoped surface, beside the still-active main chat. Phones show it
                // in the side-chats drawer instead, so it never mounts twice.
                selectedSideChatPane
              ) : scopeView === "browser" ? (
                // Browser soft tab — BrowserPane self-gates and measures this rail
                // slot to position the native view over it.
                <BrowserPane
                  key={browsers.viewId}
                  conversationId={browsers.viewId!}
                  active={open && browserActive}
                  focus={browserFocus?.viewId === browsers.viewId ? browserFocus.target : null}
                  onFocused={clearBrowserFocus}
                  className="min-h-0 flex-1"
                />
              ) : scopeView === "github" ? (
                <RenderErrorBoundary name="pull requests" resetKey={conversationId}>
                  <PullRequestPanel conversationId={conversationId} active={open && !inert} />
                </RenderErrorBoundary>
              ) : scopeView === "tasks" && conversationId ? (
                <RenderErrorBoundary name="tasks" resetKey={conversationId}>
                  <TasksPanel
                    conversationId={conversationId}
                    active={open && !inert}
                    renderWorkflowRuns={(workflowId) => (
                      <SessionDescendantRuns sessionId={conversationId} workflowId={workflowId} />
                    )}
                  />
                </RenderErrorBoundary>
              ) : scopeView === "subagents" && rootSessionId ? (
                <SubagentPanelOpenerContext.Provider value={subagentPanelOpener ?? null}>
                  <SubagentsPanel conversationId={conversationId} rootSessionId={rootSessionId} />
                </SubagentPanelOpenerContext.Provider>
              ) : scopeView === "empty" ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center text-muted-foreground">
                  <PlusIcon className="size-6" />
                  <p className="text-sm">Open a Workspace tab from the + menu.</p>
                </div>
              ) : null}
            </RenderErrorBoundary>
          </DeferredWorkspaceContent>
        </div>
      </div>
      {masked && <WorkspaceMaskPlaceholder ref={maskPlaceholderRef} />}
    </aside>
  );
  return (
    <>
      {rail}
      {isMobile && <SpaceMobileDrawer state={spaceRail} />}
      {gutterHandle && (
        <WorkspaceRailGutterHandle
          onMouseDown={handleProps.onMouseDown}
          onDoubleClick={handleProps.onDoubleClick}
          title={handleProps.title}
          pending={pending}
          railWidth={width}
          shown={open}
        />
      )}
      {/* The rail is `hidden` on phones, so the drawer renders beside it. A
        portal to the body would escape the embed's scoped styles. */}
      {isMobile && (
        <MobilePanelDrawer
          open={mobileSideChatsOpen}
          title="Side chats"
          onClose={() => onMobileSideChatsOpenChange?.(false)}
          testId="side-chats-panel-drawer"
          // Keep live side-chat work mounted while the drawer is closed.
          keepMounted
        >
          <div
            role="tablist"
            aria-label="Side chats"
            className="flex shrink-0 items-center gap-1 overflow-x-auto border-border border-b px-2 py-1.5"
          >
            {sideChats.tabs.map((childId) => {
              const active = sideChats.selected === childId;
              const label = chatTabLabels[childId] ?? childId;
              return (
                <div
                  key={childId}
                  className={cn(
                    "flex h-8 shrink-0 items-center gap-1.5 rounded-md px-2 text-ui font-medium",
                    active ? "bg-muted text-foreground" : "text-muted-foreground",
                  )}
                >
                  <button
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className="flex items-center gap-1"
                    onClick={() => sideChats.select(childId)}
                  >
                    {subagentSessionIdFromTab(childId) !== null && (
                      <BotIcon className="size-4 shrink-0" />
                    )}
                    <span className="max-w-[16ch] truncate">{label}</span>
                  </button>
                  <button
                    type="button"
                    aria-label={`Close ${label}`}
                    className="flex size-6 items-center justify-center rounded"
                    onClick={() => closeSideChat(childId)}
                  >
                    <XIcon className="size-3.5" />
                  </button>
                </div>
              );
            })}
            {onNewSideChat && (
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="New side chat"
                onClick={onNewSideChat}
              >
                <PlusIcon className="size-4" />
              </Button>
            )}
          </div>
          {selectedSideChatPane ?? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
              <MessagesSquareIcon className="size-6 text-muted-foreground" />
              <p className="max-w-[36ch] text-sm text-muted-foreground">
                Tap + to ask a question without affecting the main conversation.
              </p>
            </div>
          )}
        </MobilePanelDrawer>
      )}
    </>
  );
}

export const WorkspacePanel = memo(WorkspacePanelImpl);
