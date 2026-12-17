// The app-wide commands the ⌘K palette lists in its Actions group, and how a
// typed query filters them.

import { useMemo } from "react";
import { toast } from "sonner";
import {
  BookmarkIcon,
  CalendarClockIcon,
  InboxIcon,
  type LucideIcon,
  PanelLeftIcon,
  PanelRightIcon,
  SettingsIcon,
  SparklesIcon,
  SquarePenIcon,
} from "lucide-react";

import {
  newSessionShortcutKeys,
  rightSidebarToggleShortcutKeys,
  settingsShortcutKeys,
  sidebarToggleShortcutKeys,
  useKeyboardShortcutsVersion,
} from "@/components/KeyboardShortcut";
import { useActivePromptSnippetsOpener } from "@/hooks/usePromptSnippetHotkeys";
import type { ProjectSummary } from "@/hooks/useConversations";
import type { UseNewSessionTargetResult } from "@/hooks/useNewSessionTarget";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  isShortcutActionEnabled,
  resolveShortcutBindings,
  shortcutBindingLabels,
} from "@/lib/keyboardShortcutPreferences";
import { useLocation, useNavigate } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { canBootstrapQuickPick, writeUiFeatureOverride } from "@/lib/uiFeatureOverrides";
import { useSettingsRoute } from "@/shell/settingsNav";
import { settingsSearchCommand } from "@/shell/settingsSearch/settingsSearchCommand";

export interface ActionCommand {
  id: string;
  label: string;
  /** Mirrors the icon on the equivalent button elsewhere in the UI. */
  icon: LucideIcon;
  /** Extra terms the client-side filter matches against (beyond the label). */
  keywords: string[];
  run: () => void;
  /** Chord shown beside the row when the same action has a shortcut. */
  shortcut?: readonly string[];
  /** Only the old palette's filter honors this; QuickPick lists every command. */
  searchOnly?: boolean;
}

export interface AppCommandOptions {
  /** Flip the left (Conversations) sidebar, owned by AppShell. */
  onToggleLeftSidebar: () => void;
  /** Flip the right (Workspace) sidebar, owned by AppShell. */
  onToggleRightSidebar: () => void;
  /** False on grid routes, where ⌘⌥] belongs to the grid's own workspace. */
  rightSidebarShortcutEnabled: boolean;
  newSession?: Pick<UseNewSessionTargetResult, "target" | "route">;
  projects?: readonly ProjectSummary[];
}

/** Commands available everywhere, in the order the palette lists them. */
export function useAppCommands({
  onToggleLeftSidebar,
  onToggleRightSidebar,
  rightSidebarShortcutEnabled,
  newSession,
  projects,
}: AppCommandOptions): ActionCommand[] {
  const navigate = useNavigate();
  const target = newSession?.target;
  const targetRoute = newSession?.route ?? "/";
  const { inSettings } = useSettingsRoute();
  const { pathname, search } = useLocation();
  const mobile = useIsMobileViewport();
  const info = useServerInfo();
  const canEnableQuickPick = canBootstrapQuickPick(info);
  const openPromptSnippets = useActivePromptSnippetsOpener();
  const shortcutVersion = useKeyboardShortcutsVersion();
  const promptSnippetsShortcut = useMemo(() => {
    void shortcutVersion;
    if (!openPromptSnippets || !isShortcutActionEnabled("openPromptSnippets")) return undefined;
    const primary = resolveShortcutBindings("openPromptSnippets")[0];
    return primary ? shortcutBindingLabels(primary) : undefined;
  }, [openPromptSnippets, shortcutVersion]);
  return useMemo<ActionCommand[]>(
    () => [
      {
        id: "new-chat",
        label:
          target?.kind === "project"
            ? `New session in ${target.projectName}`
            : target
              ? "New session — No Project"
              : "New chat",
        icon: SquarePenIcon,
        keywords: ["compose", "start", "new session"],
        run: () => navigate(targetRoute),
        shortcut: newSessionShortcutKeys(),
      },
      ...(projects ?? [])
        .filter(
          (project) =>
            target?.kind !== "project" ||
            (project.id !== target.projectId && project.name !== target.projectName),
        )
        .map((project) => ({
          id: `new-session-project:${project.id ?? project.name}`,
          label: `New session in ${project.name}`,
          icon: SquarePenIcon,
          keywords: ["compose", "start", "new session", "project"],
          run: () => navigate(`/?project=${encodeURIComponent(project.name)}`),
        })),
      {
        id: "go-inbox",
        label: "Go to Inbox",
        icon: InboxIcon,
        keywords: ["notifications", "comments", "needs response"],
        run: () => navigate("/inbox"),
      },
      {
        id: "go-tasks",
        label: "Go to Automations",
        icon: CalendarClockIcon,
        keywords: ["scheduled", "recurring", "cron", "automation", "schedule"],
        run: () => navigate("/tasks"),
      },
      {
        id: "go-settings",
        label: "Go to Settings",
        icon: SettingsIcon,
        keywords: ["preferences", "configuration", "account"],
        run: () => navigate("/settings"),
        shortcut: settingsShortcutKeys(),
      },
      settingsSearchCommand({
        settingsLocation: inSettings ? { pathname, search } : null,
        mobile,
        navigate,
      }),
      {
        id: "toggle-left-sidebar",
        label: "Toggle conversations sidebar",
        icon: PanelLeftIcon,
        keywords: ["panel", "left", "sessions list"],
        run: onToggleLeftSidebar,
        shortcut: sidebarToggleShortcutKeys(),
      },
      {
        id: "toggle-right-sidebar",
        label: "Toggle workspace sidebar",
        icon: PanelRightIcon,
        keywords: ["panel", "right", "files", "terminal"],
        run: onToggleRightSidebar,
        shortcut: rightSidebarShortcutEnabled ? rightSidebarToggleShortcutKeys() : undefined,
      },
      ...(openPromptSnippets
        ? [
            {
              id: "open-prompt-snippets",
              label: "Open saved prompts",
              icon: BookmarkIcon,
              keywords: ["snippet", "prompt", "saved", "favorite", "template", "abbreviation"],
              run: () => queueMicrotask(openPromptSnippets),
              ...(promptSnippetsShortcut ? { shortcut: promptSnippetsShortcut } : {}),
            },
          ]
        : []),
      ...(canEnableQuickPick
        ? [
            {
              id: "enable-quick-pick-preview",
              label: "Enable feature preview: new QuickPick command palette",
              icon: SparklesIcon,
              keywords: [
                "feature preview",
                "preview",
                "quickpick",
                "quick pick",
                "command palette",
                "new palette",
                "feature flag",
              ],
              searchOnly: true,
              run: () => {
                if (writeUiFeatureOverride("quick_pick_palette", true)) location.reload();
                else toast.error("Couldn't save the feature preview on this device.");
              },
            },
          ]
        : []),
    ],
    [
      navigate,
      pathname,
      search,
      inSettings,
      mobile,
      onToggleLeftSidebar,
      onToggleRightSidebar,
      projects,
      rightSidebarShortcutEnabled,
      openPromptSnippets,
      promptSnippetsShortcut,
      target,
      targetRoute,
      canEnableQuickPick,
    ],
  );
}

/** Match labels or keywords ignoring case; blank queries omit search-only commands. */
export function filterAppCommands<
  Command extends { label: string; keywords: readonly string[]; searchOnly?: boolean },
>(commands: readonly Command[], query: string): readonly Command[] {
  const q = query.trim().toLowerCase();
  if (q === "")
    return commands.some((command) => command.searchOnly)
      ? commands.filter((command) => !command.searchOnly)
      : commands;
  return commands.filter(
    (command) =>
      command.label.toLowerCase().includes(q) ||
      command.keywords.some((keyword) => keyword.toLowerCase().includes(q)),
  );
}
