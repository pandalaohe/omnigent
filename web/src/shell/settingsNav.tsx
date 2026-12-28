// Shared model + sidebar body for the Settings surface.
//
// Entering /settings doesn't swap out the conversations sidebar card — the
// SAME card just renders this nav in place of the conversation list, while
// the main area shows the selected section's content (SettingsPage). Section
// selection is URL-driven (/settings/<section>) so the nav (in the sidebar)
// and the content (in the outlet) stay in sync without shared state.

import { type ReactNode, useEffect } from "react";
import {
  ArchiveIcon,
  ArrowLeftIcon,
  BlocksIcon,
  BookOpenIcon,
  DownloadIcon,
  FileTextIcon,
  GitBranchIcon,
  GlobeIcon,
  KeyboardIcon,
  MessagesSquareIcon,
  MonitorIcon,
  PaletteIcon,
  PanelRightOpenIcon,
  PlugIcon,
  SettingsIcon,
  Share2Icon,
  ShieldCheckIcon,
  TerminalIcon,
  UserCogIcon,
  UsersIcon,
  VectorSquareIcon,
} from "lucide-react";
import { Link, useLocation } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  adminGeneralSettingsAvailable,
  customAgentsSettingsEnabled,
  isFeatureEnabled,
  isSingleUserMode,
  type ServerInfo,
} from "@/lib/capabilities";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useAdminViewSwitchShown } from "@/hooks/useAdminViewSwitchShown";
import { isElectronShell, supportsBrowser } from "@/lib/nativeBridge";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";
import { SIDEBAR_ROW } from "./sidebarStyles";

export type SettingsSectionId =
  | "appearance"
  | "agents"
  | "skills"
  | "general"
  | "sessions"
  | "routing"
  | "admin-view"
  | "approvals"
  | "access"
  | "devices"
  | "snippets"
  | "system"
  | "git"
  | "integrations"
  | "mcp"
  | "shortcuts"
  | "import"
  | "api-keys"
  | "account"
  | "admin"
  | "cold-archive"
  | "members"
  | "policies"
  | "instructions"
  | "sharing"
  | "archived"
  | "cli"
  | "updates"
  | "model-providers"
  | "browser";

const SECTION_IDS: readonly SettingsSectionId[] = [
  "appearance",
  "agents",
  "skills",
  "general",
  "sessions",
  "routing",
  "admin-view",
  "approvals",
  "access",
  "devices",
  "snippets",
  "system",
  "git",
  "integrations",
  "mcp",
  "shortcuts",
  "import",
  "api-keys",
  "account",
  "admin",
  "cold-archive",
  "members",
  "policies",
  "instructions",
  "sharing",
  "archived",
  "cli",
  "updates",
  "model-providers",
  "browser",
];

/** Where a section lives; the sidebar link and its ⌘K command both go here. */
export function settingsSectionPath(id: SettingsSectionId): string {
  return `/settings/${id}`;
}

export interface SettingsNavItem {
  id: SettingsSectionId;
  label: string;
  icon: typeof PaletteIcon;
  /** Hide this item on mobile (e.g. keyboard shortcuts on a touch device). */
  hideOnMobile?: boolean;
}

interface SettingsNavGroup {
  title: string;
  items: SettingsNavItem[];
}

/**
 * Nav groups for the current deploy. The Account section appears whenever the
 * deploy has a login session (accounts OR OIDC/SSO — i.e. a `login_url`
 * exists), so an SSO user can see who they're signed in as and sign out; it's
 * absent only in header single-user mode. The Admin group (Members / Policies)
 * appears for admins in ANY multi-user mode since both accounts and OIDC share
 * the `users.is_admin` flag and the server enforces admin on every route; the
 * Local CLI and Updates items appear only in the Electron shell. Harnesses is
 * left out when the deployment curated out every harness.
 */
export function settingsNavGroups(
  hasAuthSession: boolean,
  isDesktop: boolean,
  isAdmin = false,
  isSingleUser = false,
  integrationsEnabled = false,
  _customAgentsEnabled = false,
  mcpEnabled = false,
  apiKeysAvailable = false,
  nestedAgentsEnabled = false,
  browserSupported = false,
  harnessesOffered = true,
  adminGeneralEnabled = nestedAgentsEnabled,
  showAdminView = false,
): SettingsNavGroup[] {
  const harnesses: SettingsNavItem = {
    id: "agents",
    label: "Agents",
    icon: VectorSquareIcon,
  };
  const instructions: SettingsNavItem = {
    id: "instructions",
    label: "Startup prompts",
    icon: FileTextIcon,
  };
  const connections: SettingsNavItem[] = [
    { id: "access", label: "Links and browser", icon: GlobeIcon },
  ];
  if (integrationsEnabled) {
    connections.push({ id: "integrations", label: "Sandbox Integrations", icon: BlocksIcon });
  }
  if (mcpEnabled) connections.push({ id: "mcp", label: "MCP", icon: PlugIcon });

  const account: SettingsNavItem[] = [];
  if (hasAuthSession) account.push({ id: "account", label: "Account", icon: UserCogIcon });
  if (apiKeysAvailable) account.push({ id: "api-keys", label: "API keys", icon: ShieldCheckIcon });
  account.push(
    { id: "system", label: interfaceText("settingsSystem"), icon: MonitorIcon },
    { id: "import", label: "Import sessions", icon: DownloadIcon },
    { id: "archived", label: "Archived sessions", icon: ArchiveIcon },
  );

  const devices: SettingsNavItem[] = [
    { id: "devices", label: "Device settings", icon: MonitorIcon },
  ];
  if (isDesktop) {
    if (browserSupported) devices.push({ id: "browser", label: "Browser", icon: GlobeIcon });
    devices.push(
      { id: "cli", label: "Local CLI", icon: TerminalIcon },
      { id: "updates", label: "Updates", icon: DownloadIcon },
    );
  }

  const groups: SettingsNavGroup[] = [
    {
      title: "Preferences",
      items: [
        { id: "general", label: "General", icon: SettingsIcon },
        { id: "appearance", label: "Appearance", icon: PaletteIcon },
        { id: "shortcuts", label: "Keyboard shortcuts", icon: KeyboardIcon },
      ],
    },
    {
      title: "Sessions",
      items: [
        { id: "sessions", label: "Session settings", icon: MessagesSquareIcon },
        { id: "routing", label: "Session routing", icon: VectorSquareIcon },
        { id: "approvals", label: "Approvals & questions", icon: ShieldCheckIcon },
      ],
    },
    {
      title: "Customize",
      items: [
        ...(harnessesOffered ? [harnesses] : []),
        { id: "skills", label: "Skills", icon: BookOpenIcon },
        { id: "snippets", label: "Saved prompts", icon: FileTextIcon },
        instructions,
      ],
    },
    { title: "Connections & access", items: connections },
    { title: "Code & Git", items: [{ id: "git", label: "Git", icon: GitBranchIcon }] },
    { title: "Account & data", items: account },
    { title: "Desktop & devices", items: devices },
  ];
  // Single-user servers permit these settings without an admin identity.
  const adminItems: SettingsNavItem[] = [];
  if (showAdminView) adminItems.push({ id: "admin-view", label: "Admin view", icon: UserCogIcon });
  if ((isAdmin || isSingleUser) && adminGeneralEnabled) {
    adminItems.push({ id: "admin", label: "General", icon: SettingsIcon });
  }
  if (isAdmin) {
    adminItems.push({ id: "model-providers", label: "Model providers", icon: PlugIcon });
    // Members (manage other accounts) and Sharing (grant sessions to other
    // users) have no meaning in single-user mode — there are no other users —
    // so drop both from the nav there. Policies stays: global policies apply
    // to a solo user's own sessions too.
    if (!isSingleUser) adminItems.push({ id: "members", label: "Members", icon: UsersIcon });
    adminItems.push({ id: "policies", label: "Policies", icon: ShieldCheckIcon });
    if (!isSingleUser) adminItems.push({ id: "sharing", label: "Sharing", icon: Share2Icon });
  }
  if (adminItems.length > 0) groups.push({ title: "Admin", items: adminItems });
  return groups;
}

export function sessionCollabAvailable(info: ServerInfo | "loading"): boolean {
  return (
    isFeatureEnabled(info, "session_peer_messaging") || isFeatureEnabled(info, "session_peer_reach")
  );
}

/**
 * Parse the active route into a settings descriptor. `inSettings` gates the
 * sidebar body swap; `section` drives the content. Bare `/settings` (no
 * section segment) and unknown sections default to General. Basename-agnostic
 * — matches the `settings` segment wherever it lands, same approach as the
 * sidebar's top-level nav detection. `harness` is the third segment of
 * /settings/harnesses/<harness> (the harness details page), when present.
 */
export function useSettingsRoute(): {
  inSettings: boolean;
  section: SettingsSectionId;
  harness?: string;
  agentId?: string;
} {
  const info = useServerInfo();
  const defaultSection: SettingsSectionId = "general";
  const showAdminView = useAdminViewSwitchShown();

  const segments = useLocation().pathname.split("/").filter(Boolean);
  const idx = segments.lastIndexOf("settings");
  if (idx === -1) return { inSettings: false, section: defaultSection };
  const next = segments[idx + 1];
  if (next === "harnesses") {
    return { inSettings: true, section: "agents", harness: segments[idx + 2] };
  }
  if (
    next === "custom-agents" ||
    (next === "agents" && segments[idx + 2] === "custom" && segments[idx + 3])
  ) {
    const encodedId = segments[idx + (next === "custom-agents" ? 2 : 3)];
    try {
      return {
        inSettings: true,
        section: "agents",
        agentId: encodedId ? decodeURIComponent(encodedId) : undefined,
      };
    } catch {
      return { inSettings: true, section: "agents" };
    }
  }
  const legacySection = LEGACY_SETTINGS_SECTIONS[next];
  if (legacySection && (next !== "session-collab" || sessionCollabAvailable(info))) {
    return { inSettings: true, section: legacySection.section };
  }
  // Preserve old deep links after Navigation and Mobile controls moved into
  // Keyboard shortcuts. They no longer appear as duplicate sidebar sections.
  if (next === "navigation" || next === "mobile-controls") {
    return { inSettings: true, section: "shortcuts" };
  }
  // Members / Policies / Sharing are admin sections valid in ANY multi-user
  // mode (accounts AND OIDC). They're gated in the nav on `is_admin` and the
  // pages self-gate + the server 403s, so no accounts-mode carve-out here.
  // Members and Sharing are the exception: single-user mode has no other
  // users, so a direct hit to either falls back to the default section.
  const singleUser = isSingleUserMode(info);
  const isValidSection =
    (SECTION_IDS as readonly string[]).includes(next) &&
    !(singleUser && (next === "members" || next === "sharing")) &&
    !(next === "admin-view" && !showAdminView) &&
    !(next === "admin" && !adminGeneralSettingsAvailable(info)) &&
    !(next === "cold-archive" && (info === "loading" || info.session_archive_available !== true));
  const section = isValidSection ? (next as SettingsSectionId) : defaultSection;
  let harness: string | undefined;
  try {
    harness =
      section === "agents" && segments[idx + 2] ? decodeURIComponent(segments[idx + 2]) : undefined;
  } catch {
    /* A malformed bookmarked slug falls back to the list. */
  }
  return harness ? { inSettings: true, section, harness } : { inSettings: true, section };
}

const LEGACY_SETTINGS_SECTIONS: Record<string, { section: SettingsSectionId; anchor?: string }> = {
  "global-instructions": { section: "instructions" },
  "keep-warm": { section: "sessions", anchor: "keep-warm" },
  "calling-defaults": { section: "agents", anchor: "calling-defaults" },
  "session-collab": { section: "sessions", anchor: "session-collab" },
  "context-usage": { section: "sessions", anchor: "context-usage" },
};

export function settingsLegacyDestination(
  pathname: string,
  sessionCollabEnabled: boolean,
  usageBoardEnabled = false,
): string | null {
  const segments = pathname.split("/");
  const index = segments.lastIndexOf("settings");
  if (index >= 0 && segments[index + 1] === "harnesses") {
    return `${segments.slice(0, index + 1).join("/")}/agents${segments[index + 2] ? `/${segments.slice(index + 2).join("/")}` : ""}`;
  }
  if (index >= 0 && segments[index + 1] === "custom-agents") {
    const id = segments[index + 2];
    return `${segments.slice(0, index + 1).join("/")}/agents${id ? `/custom/${id}` : "#custom-agents"}`;
  }
  // The System status settings form is gone: its values are edited on the
  // page that shows them, so its links land there with the panel open.
  if (index >= 0 && segments[index + 1] === "system-status") {
    return `${segments.slice(0, index).join("/")}/system?monitor=1`;
  }
  // Idle CLI moved to each Host's card on the same page.
  if (index >= 0 && segments[index + 1] === "runtime-resources") {
    return `${segments.slice(0, index).join("/")}/system`;
  }
  // Usage settings live in the module's in-page Settings drawer when enabled.
  if (index >= 0 && segments[index + 1] === "quota") {
    return usageBoardEnabled
      ? `${segments.slice(0, index).join("/")}/usage/board?settings=1`
      : null;
  }
  const legacy = LEGACY_SETTINGS_SECTIONS[segments[index + 1]];
  if (index < 0 || !legacy || (segments[index + 1] === "session-collab" && !sessionCollabEnabled))
    return null;
  return `${segments.slice(0, index + 1).join("/")}/${legacy.section}${legacy.anchor ? `#${legacy.anchor}` : ""}`;
}

// Last location the user was on before entering /settings — path + search so
// the conversation (and its ?file= etc.) is preserved. The Back row
// returns here instead of the home page. Module-scoped: the sidebar stays
// mounted across the settings transition, so the value captured on the last
// non-settings render survives into settings.
let settingsReturnPath = "/";
export function getSettingsReturnPath() {
  return settingsReturnPath;
}

/**
 * Record the current location as the settings return target whenever the user
 * is NOT in settings. Call from a component that stays mounted across the
 * transition into /settings (the Sidebar) so the last conversation is captured
 * before the swap.
 */
export function useTrackSettingsReturn(): void {
  const { pathname, search } = useLocation();
  const { inSettings } = useSettingsRoute();
  useEffect(() => {
    if (!inSettings) settingsReturnPath = `${pathname}${search}`;
  }, [inSettings, pathname, search]);
}

/**
 * Settings nav rendered inside the sidebar card, replacing the conversation
 * list on /settings. Its Back row matches the navigation rows below it.
 */
/** The sections Settings shows here: this viewer's, this deploy's and this build's. */
export function useSettingsNavGroups(harnessesOffered = true): SettingsNavGroup[] {
  const info = useServerInfo();
  // Account section shows whenever there's a login session (accounts OR OIDC).
  const hasAuthSession = info !== "loading" && info.login_url !== null;
  // Admin gating for the Members / Policies sub-categories. Sourced from
  // `/v1/me` (mode-agnostic) so the group appears for admins under OIDC too,
  // not just accounts deploys. Non-admins never see it.
  const isAdmin = useIsAdmin();
  const integrationsEnabled =
    info !== "loading" && (info.enabled_connections ?? []).some((provider) => provider !== "mcp");
  const mcpEnabled = info !== "loading" && (info.enabled_connections ?? []).includes("mcp");
  return settingsNavGroups(
    hasAuthSession,
    isElectronShell(),
    isAdmin,
    isSingleUserMode(info),
    integrationsEnabled,
    false,
    mcpEnabled,
    info !== "loading" && info.api_keys_available === true,
    info !== "loading" && info.sibling_sessions === true,
    supportsBrowser(),
    harnessesOffered || customAgentsSettingsEnabled(info),
    adminGeneralSettingsAvailable(info),
    useAdminViewSwitchShown(),
  );
}

export function SettingsSidebarBody({
  onNavClick,
  onCollapse,
  harnessesOffered = true,
  search,
  searching = false,
}: {
  onNavClick: (e: React.MouseEvent<HTMLAnchorElement>) => void;
  /** Shown while the menu docks beside the page, which leaves no strip to tap away. */
  onCollapse?: () => void;
  /** False when the deployment curated out every harness, which drops Harnesses. */
  harnessesOffered?: boolean;
  /** The search field, shown under Back; a search's results take the section nav's place. */
  search?: ReactNode;
  searching?: boolean;
}) {
  const { section } = useSettingsRoute();
  const groups = useSettingsNavGroups(harnessesOffered);

  return (
    <>
      {/* settings-sidebar-header carries the same traffic-light clearance the
      home sidebar's header row gets: with the sidebar now starting at the
      window's top edge on the macOS shell, this Back row would otherwise sit
      underneath the window controls (see index.css). Inert elsewhere. */}
      <div className="settings-sidebar-header flex items-center justify-between px-3 pt-3">
        <Button
          asChild
          variant="ghost"
          className={cn(
            SIDEBAR_ROW,
            "w-fit justify-start border-0 font-normal text-muted-foreground",
          )}
        >
          {/* Returns to wherever the user was before entering settings (the
          conversation they were viewing, or home) — see settingsReturnPath.
          No onNavClick here: on mobile the sidebar is an overlay.
          Leaving /settings swaps the sidebar back to the conversation list —
          but we keep the overlay OPEN so mobile lands on that list rather than
          closing onto the content behind it. On desktop onNavClick is a no-op
          (persistent card), so dropping it changes nothing there. */}
          <Link to={settingsReturnPath} componentId="settings.back_to_omnigent">
            <ArrowLeftIcon className="ui-icon" />
            Back
          </Link>
        </Button>
        {onCollapse && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Close sidebar"
            onClick={onCollapse}
            className="size-6 text-muted-foreground hover:text-foreground"
          >
            <PanelRightOpenIcon className="size-4" />
          </Button>
        )}
      </div>
      {search}
      {searching ? null : (
        <nav className="flex flex-1 flex-col gap-4 overflow-y-auto px-3 py-3">
          {groups.map((group) => (
            <div key={group.title} className="flex flex-col">
              <h2 className="flex h-7 items-center px-2 text-sm font-normal text-muted-foreground">
                {group.title}
              </h2>
              <div className="mt-1 flex flex-col gap-px">
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const selected = section === item.id;
                  return (
                    <Button
                      key={item.id}
                      asChild
                      variant="ghost"
                      className={cn(
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal",
                        selected &&
                          "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)] dark:hover:bg-[var(--sidebar-active)] dark:hover:text-[var(--sidebar-active-foreground)]",
                        item.hideOnMobile && "max-md:hidden",
                      )}
                    >
                      <Link
                        to={settingsSectionPath(item.id)}
                        onClick={onNavClick}
                        data-testid={`settings-nav-${item.id}`}
                        componentId={`settings.nav.${item.id}`}
                        aria-current={selected ? "page" : undefined}
                      >
                        <Icon
                          className={cn(
                            "ui-icon",
                            selected
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        {item.label}
                      </Link>
                    </Button>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>
      )}
    </>
  );
}
