import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Every Settings section that can be audited now, rendered by the real page with its real
// controls, providers and queries, against an explicit table of server answers. Every control
// it renders answers to the catalog, and every row of an audited section renders somewhere.
// What's left out, and why, is listed below rather than skipped silently.

import { writeRetentionDays } from "@/lib/retentionPreferences";
import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
  createDefaultApprovalCardPolicy,
} from "@/lib/approvalTimeoutPreferences";
import { EmbeddedProvider } from "@/lib/embedded";
import { writeThemePalette } from "@/lib/themePalette";
import { PROJECT_LABEL_KEY } from "@/lib/sessionListCache";
import {
  MOBILE_ASSISTANT_STORAGE_KEY,
  readMobileAssistantPreferences,
} from "@/lib/mobileAssistantPreferences";
import { resolveTerminalKeys } from "@/lib/terminalKeys";
import { defaultVoiceInputSettings } from "@/lib/voiceInputApi";
import { readSoundAlertPreferences, SOUND_ALERTS_STORAGE_KEY } from "@/lib/soundAlertPreferences";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, type NavigateFunction, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ArchiveTranscriptViewer } from "@/components/archive/ArchiveTranscriptViewer";
import { CollapsibleCardBody } from "@/components/blocks/CollapsibleCardBody";
import {
  useShortcutPageContext,
  useShortcutPageGroups,
} from "@/components/KeyboardShortcutsDialog";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { SettingsPage } from "@/pages/SettingsPage";
import { buildMergedShortcutGroups } from "@/pages/settings/mergedShortcuts";
import type { SettingsSectionId } from "@/shell/settingsNav";
import {
  accessibleName,
  auditOpenedPortals,
  auditSettingsDomFindings,
  domAuditProblems,
  settingsCoverageProblems,
  type SettingsDomFinding,
  type SettingsDomScenarioAudit,
} from "@/test/settingsDomAudit";
import { type SettingsRoute, settingsRouteTable } from "@/test/settingsPageRoutes";
import {
  observeRendered,
  provenOverlayOrigin,
  waitUntilSettled,
  type Witness,
  wholePageProblems,
  witnessed,
  witnessedNow,
} from "@/test/settingsPageSteps";

import { SECTION_CATALOGS, SETTINGS_ENTRIES } from "./catalog";
import { ARCHIVE_LIST_DIVIDER_ENTRY, ARCHIVE_TRANSCRIPT_ENTRY } from "./catalog/archived";
import { MCP_SERVICES_ENTRY } from "./catalog/mcp";
import { SettingsOwner } from "./settingsOwnership";
import {
  OPEN_SUBAGENTS_IN_PANEL_ENTRY,
  PARENT_SESSIONS_ENTRY,
  QUOTA_RECOVERY_ENTRY,
  SESSION_CHOICE_ENTRY,
  SESSION_PEER_REACH_ENTRY,
  TASK_BOARD_ORGANIZER_ENTRY,
} from "./catalog/general";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";
import type { SettingsEntry } from "./catalog/types";
import { searchSettings, settingsSearchPath, settingsSearchTargets } from "./settingsSearchIndex";
import { editableShortcutSettingsEntry, shortcutSettingsEntry } from "./shortcutEntries";
import { EMPTY_CHOICE } from "../sessionChoice/sessionChoiceData";
import { UNOWNED_CONTROLS } from "./settingsUnownedBaseline";
import {
  AGENT_CALLING_DEFAULTS_ENTRY,
  harnessName,
  FIX_DIALOG_PARTS,
  HARNESS_CREDENTIAL_ENTRIES,
  HARNESS_DETAIL_ENTRIES,
  HARNESS_DETAIL_OTHER_ENTRY,
  HARNESS_TERMINAL_ACCESS_ENTRIES,
  HARNESS_TERMINAL_ACCESS_OTHER_ENTRY,
  HARNESS_PLUGIN_ENTRIES,
  HARNESS_SKILL_ENTRIES,
  isInventoryPageHarness,
  isSkillPageHarness,
  MCP_SERVER_LIST_ENTRIES,
  NATIVE_HARNESS_IDS,
  type NativeHarnessId,
} from "./catalog/harnesses";

const SERVER_INFO: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  accounts_enabled: true,
  login_url: "/login",
  sibling_sessions: true,
  enabled_connections: ["mcp"],
  session_title_instructions: true,
  agent_install: true,
  agent_detail: true,
  attachment_limits: { file_bytes: 500 * 1024 * 1024, upload_bytes: 2 * 1024 ** 3 },
  attachment_oversize_to_filesystem: true,
  features: { custom_agents_settings_ui: true },
} as ServerInfo;

const MANAGED_AGENT = {
  id: "ag_polly",
  name: "polly",
  description: "Polly",
  harness: "claude-sdk",
  version: 1,
  created_at: 1_780_000_000,
  updated_at: null,
  builtin: true,
  skills: [],
};
const USER_AGENT = {
  ...MANAGED_AGENT,
  id: "ag_mine",
  name: "my-reviewer",
  harness: "claude-native",
  builtin: false,
};
/** An agent's own page replaces the list. */
const AGENT_PAGE = "An agent's own page replaces the agent list.";
const ARCHIVE_NOW = 1_790_000_000_000;
const ARCHIVE_WINDOW_START = ARCHIVE_NOW / 1_000 - 30 * 86_400;
const ARCHIVE_LIST = `/v1/sessions?visibility=archived&archived_only=true&limit=20&order=desc&sort_by=archived_at&archived_after=${ARCHIVE_WINDOW_START}`;
const ARCHIVE_FACETS = `/v1/sessions/archived-facets?archived_after=${ARCHIVE_WINDOW_START}`;
const ARCHIVED_PAGE = {
  data: [
    {
      id: "sess_archived_1",
      object: "conversation",
      title: "Archived planning session",
      created_at: 1_780_000_000,
      updated_at: 1_780_005_000,
      labels: {},
      permission_level: null,
      owner: "alice",
      archived: true,
      archived_at: ARCHIVE_NOW / 1_000 - 8 * 86_400,
    },
  ],
  first_id: "sess_archived_1",
  last_id: "sess_archived_1",
  has_more: false,
};
/** The archived session, filed in a project. */
const ARCHIVED_IN_PROJECT = {
  ...ARCHIVED_PAGE.data[0],
  labels: { [PROJECT_LABEL_KEY]: "Docs site" },
};
const page = (data: unknown[]) => ({ data, has_more: false, last_id: null });
const STARTUP = { resolved_path: "/usr/local/bin/agent", command_source: "default", arg_count: 0 };
/** A harness's detail page asks the host for its startup command, MCP servers, plugins and skills. */
const harnessDetailRoutes = (harness: string, command: string): SettingsRoute[] => [
  { url: `/v1/hosts/host_1/harnesses/${harness}/startup`, body: { ...STARTUP, command } },
  { url: `/v1/hosts/host_1/harnesses/${harness}/model-options`, body: { models: [] } },
  {
    url: `/v1/hosts/host_1/agent-settings/${harness}`,
    body: {
      family: harness,
      root: "/opt/example/agent",
      choosable: true,
      exists: true,
      read_only_reason: null,
      revision: null,
      fields:
        harness === "claude-sdk"
          ? [
              {
                key: "model",
                present: true,
                value: "catalog-model",
                writable: true,
                undo_available: false,
              },
            ]
          : [],
      account: null,
    },
  },
  {
    url: `/v1/skills?host_id=host_1&harness=${harness}&path=%7E`,
    body: { skills: [], warnings: [] },
  },
];

const SHARING_BODY = {
  object: "sharing",
  sharing_mode: "on",
  editable: true,
  options: ["on", "read_only", "restricted_read_only", "off"],
  public_sharing_enabled: true,
  public_sharing_editable: true,
  public_sharing_max_level: "read",
  public_sharing_max_level_editable: true,
  public_sharing_max_level_options: ["read", "edit"],
  default_public_sessions: "off",
  default_public_sessions_editable: true,
  default_public_sessions_options: ["off", "sandbox", "all"],
  peer_session_messaging_enabled: true,
  peer_session_messaging_editable: true,
  sibling_session_destinations: "any_host",
  sibling_session_destinations_editable: true,
  sibling_session_destinations_options: ["current_host", "current_host_or_new_sandbox", "any_host"],
  attachment_max_file_bytes: 500 * 1024 * 1024,
  attachment_max_file_bytes_editable: true,
};

const ROUTES: readonly SettingsRoute[] = [
  { url: "/v1/me", body: { user_id: "alice", is_admin: true } },
  {
    url: "/v1/agents",
    body: { object: "list", data: [{ ...MANAGED_AGENT }], has_more: false, last_id: null },
  },
  { url: "/v1/agents?limit=20", body: page([MANAGED_AGENT]) },
  { url: "/v1/agents?limit=20&scope=user", body: page([USER_AGENT]) },
  { url: "/v1/agents?scope=user&limit=50", body: page([USER_AGENT]) },
  { url: "/v1/custom-agents?limit=100&offset=0", body: page([]) },
  { url: "/v1/agents/with-sessions", body: { agent_ids: [] } },
  {
    url: "/v1/me/preferences/keep_warm/convert",
    method: "POST",
    body: { already: true, layers: { corner: {}, hosts: {}, agents: {}, cells: {}, hostWins: {} } },
  },
  { url: "/v1/calling-defaults/catalogs", body: { rows: [] } },
  { url: "/v1/calling-defaults/catalogs?cached_only=true", body: { rows: [] } },
  { url: "/v1/calling-defaults/model-overrides", body: { rows: [], next_after: null } },
  {
    url: "/v1/agent-controls",
    body: { version: 1, unreadable: false, warnings: [], document: {}, tiers: {}, agents: {} },
  },
  { url: "/v1/hosts/host_1/harnesses/claude-sdk/model-options", body: { models: [] } },
  {
    url: "/v1/instruction-layers",
    body: { data: [], agents: [], order: [], route_sizes: [], size_reminder_chars: 10_000 },
  },
  { url: "/v1/model-connections", body: { connections: [], can_manage: false } },
  {
    url: "/v1/me/permission-reviewer",
    body: {
      enabled: false,
      connection: "",
      row: "",
      model: "",
      fallback_row: "",
      fallback_model: "",
      effort: "default",
      policy: "",
      resolved_model: null,
      resolved_fallback_model: null,
      default_policy: "Default reviewer rules.",
      default_policy_version: "v1",
      prompt_digest: "digest-default",
      status: "not_configured",
      status_label: "未配置",
      providers: [],
    },
  },
  {
    url: "/v1/artifact-sharing",
    body: { external: false, share_code_set: false, allow_comments: false },
  },
  {
    url: "/v1/harnesses",
    body: {
      object: "list",
      data: [{ id: "claude-native", label: "Claude Code", capabilities: { effort: "anthropic" } }],
      setup_steps: {},
    },
  },
  {
    url: "/v1/hosts",
    body: {
      hosts: [
        {
          host_id: "host_1",
          name: "laptop",
          owner: "alice",
          status: "online",
          sandbox_provider: null,
          configured_harnesses: { "claude-native": true, "codex-native": true },
        },
      ],
    },
  },
  { url: "/v1/settings/session-title-instructions", body: { instructions: null, max_chars: 500 } },
  {
    url: "/v1/mcp-registry/services?limit=20",
    body: {
      data: [
        {
          id: "tracker",
          title: "Tracker",
          description: "Issue tracker",
          auth: "oauth",
          connected: false,
          tools: ["search_issues"],
          connect_provider: "mcp-tracker",
        },
      ],
      next_cursor: null,
    },
  },
  {
    url: "/v1/mcp-registry/admin/services",
    body: {
      services: [
        {
          id: "tracker",
          title: "Tracker",
          description: "Issue tracker",
          url: "https://tracker.example.test/mcp",
          auth: "oauth",
          header: "Authorization",
          header_format: "bearer",
          token_env: null,
          secret_set: false,
          oauth: {
            authorize_url: "https://auth.example.test/authorize",
            token_url: "https://auth.example.test/token",
            client_id: "demo",
            client_secret_env: null,
            client_secret_set: false,
            scopes: [],
            resource: null,
            registration_url: null,
          },
          tools: ["search_issues"],
          default: false,
          timeout: 60,
          allow_http: false,
          apps_enabled: false,
          source: "file",
          overrides_file: false,
          editable: false,
          status: "available",
          status_reason: null,
        },
      ],
      capabilities: {
        cipher_configured: true,
        cipher_backend: "local",
        oauth_state_secret_configured: true,
        public_url_configured: true,
        max_services: 40,
      },
    },
  },
  {
    url: "/v1/policies",
    body: {
      object: "list",
      data: [
        {
          id: "p1",
          object: "default_policy",
          name: "block_external",
          type: "python",
          handler: "omnigent.policies.block_external",
          factory_params: null,
          enabled: true,
          created_at: 1,
          updated_at: null,
          created_by: null,
        },
      ],
    },
  },
  {
    url: "/v1/policy-registry",
    body: {
      object: "list",
      data: [
        {
          handler: "omnigent.policies.block_external",
          kind: "callable",
          name: "block_external",
          description: "Blocks external requests",
          params_schema: null,
        },
      ],
    },
  },
  {
    url: "/v1/sharing",
    body: SHARING_BODY,
  },
  {
    url: "/auth/users",
    body: {
      users: [
        {
          id: "alice",
          is_admin: true,
          created_at: 1_780_000_000,
          last_login_at: null,
          has_password: true,
        },
      ],
    },
  },
  {
    url: "/v1/hosts/host_1/mcp-servers",
    body: {
      mcp_servers: ["claude", "codex"].map((harness) => ({
        name: "docs",
        harness,
        transport: "http",
        scope: "user",
        enabled: true,
        url_host: "mcp.example.com",
      })),
    },
  },
  { url: "/v1/hosts/host_1/plugins", body: { plugins: [] } },
  ...NATIVE_HARNESS_IDS.flatMap((harness) =>
    harnessDetailRoutes(harness, harness.replace(/-native$/, "")),
  ),
  ...["mine", "shared"].flatMap((visibility) =>
    [false, true].map((pinned) => ({
      url: `/v1/sessions?order=desc&sort_by=updated_at&limit=30&visibility=${visibility}${pinned ? "&pinned=true" : ""}&expand_families=true`,
      body: page([]),
    })),
  ),
  { url: "/v1/sessions/projects", body: [] },
  { url: "/v1/projects?include_archived=true", body: { data: [] } },
  { url: ARCHIVE_FACETS, body: { projects: [], host_ids: [], agent_names: [] } },
  { url: ARCHIVE_LIST, body: ARCHIVED_PAGE },
  { url: "/v1/sessions/sess_archived_1/items?limit=100&order=desc", body: page([]) },
  {
    url: "/v1/sessions/sess_archived_1/comments?include_visitor_drafts=1&include_pr_comments=true&limit=100",
    body: { comments: [], next_cursor: null },
  },
];

/** What shows the section has loaded its data: text it renders, a catalog row, or a labelled control. */
/**
 * Something a scenario opens after its own audit, such as a dialog or a popover, audited as
 * `section › scenario › name`. Its witness shows the opened content is ready.
 */
interface ScenarioAction {
  name: string;
  /**
   * For a captured overlay, the opener it opens from, `entry:part`: proved rendered and owned
   * before `open` runs, it stands in for that opener while the overlay stays open.
   */
  origin?: string;
  /** Puts the page where its opener shows, such as starting a selection, before the origin's proof. */
  prepare?: () => Promise<void>;
  open: () => Promise<void>;
  witness: Witness;
  /** The states the opened content puts its entries in, beside the scenario's own. */
  states?: Readonly<Record<string, readonly string[]>>;
  /** The scenario's states it ends while open, such as browsing once a selection starts. */
  leaves?: Readonly<Record<string, readonly string[]>>;
  /** What happens next while it stays open, each audited in turn before it closes. */
  steps?: readonly ScenarioStep[];
}

/** One step of an open action: something done, its witness, and the states it leaves. */
interface ScenarioStep {
  name: string;
  run: () => Promise<void>;
  witness: Witness;
  states?: Readonly<Record<string, readonly string[]>>;
}

/**
 * Content that opens inside the page, such as a form in a row, not in a portal: audited with
 * the whole page as its own snapshot, which must be clean, and then closed by `close`.
 */
interface InlineAction {
  name: string;
  open: () => Promise<void>;
  witness: Witness;
  /** The states the opened content puts its entries in, beside the scenario's own. */
  states?: Readonly<Record<string, readonly string[]>>;
  close: () => Promise<void>;
}

/** No Electron shell: the page's own starting state, before a scenario installs one. */
function resetScenario() {
  localStorage.clear();
  setOmnigentHostConfig({});
}

interface SettingsAuditScenario {
  section: SettingsSectionId | "custom-agents" | "harnesses";
  /** The shell (web or Electron), then the state it puts the page in. */
  scenario: string;
  /** Server info that differs from SERVER_INFO in this scenario. */
  info?: Partial<ServerInfo>;
  /** Rendered inside a browser embed, which follows its host's appearance. */
  embedded?: boolean;
  /** Defaults to the section's own page. */
  path?: string;
  /** Server answers that differ from ROUTES in this scenario. */
  routes?: readonly SettingsRoute[];
  /**
   * The states this scenario puts entries in, by entry id. Parts declared to show in one of
   * them must show; the rest of the entry's state parts must not. `ready` witnesses each.
   */
  states?: Readonly<Record<string, readonly string[]>>;
  /** Rendered once loaded; the audit waits for each, and fails if one never appears. */
  ready: readonly Witness[];
  /** Rows this scenario can't show, with why; another scenario must show each. */
  hides?: Readonly<Record<string, string>>;
  /** Puts the page's own stores in this scenario's state, after the reset and before rendering. */
  setup?: () => void;
  /** Drives the page's own controls before taking the first snapshot. */
  drive?: () => Promise<void>;
  /** Portals to open one at a time after the scenario's audit, each audited while open. */
  actions?: readonly ScenarioAction[];
  /** Content to open inside the page, one at a time, each audited as its own snapshot. */
  inlineActions?: readonly InlineAction[];
}

const ALL_HARNESSES = NATIVE_HARNESS_IDS;
const ON_DETAIL_PAGE = "It's on the harness's own page.";
// The grid shows none of the harness pages' rows.
const HARNESS_PAGE_HIDES = Object.fromEntries(
  [
    ...ALL_HARNESSES.flatMap((harness) => [
      HARNESS_DETAIL_ENTRIES.entry(harness).id,
      HARNESS_TERMINAL_ACCESS_ENTRIES.entry(harness).id,
      HARNESS_CREDENTIAL_ENTRIES.entry(harness).id,
    ]),
    HARNESS_DETAIL_OTHER_ENTRY.id,
    HARNESS_TERMINAL_ACCESS_OTHER_ENTRY.id,
    ...HARNESS_PLUGIN_ENTRIES.members.map((harness) => HARNESS_PLUGIN_ENTRIES.entry(harness).id),
    ...HARNESS_SKILL_ENTRIES.members.map((harness) => HARNESS_SKILL_ENTRIES.entry(harness).id),
    ...MCP_SERVER_LIST_ENTRIES.members.map((harness) => MCP_SERVER_LIST_ENTRIES.entry(harness).id),
  ].map((id) => [id, ON_DETAIL_PAGE]),
);
const HARNESS_OVERVIEW_ONLY = {
  "hide-unconfigured-harnesses": "The toggle is on the harness overview.",
};
const HARNESS_SETUP_STATES = [
  "configured host",
  "multiple computers",
  "settings folder loaded",
  "settings folder choosable",
  "model list shown",
];
const harnessHost = (overrides: Record<string, unknown> = {}) => ({
  host_id: "host_1",
  name: "laptop",
  owner: "alice",
  status: "online",
  sandbox_provider: null,
  configured_harnesses: { "claude-native": true, "codex-native": true },
  ...overrides,
});
const hostsRoute = (hosts: readonly object[]): SettingsRoute => ({
  url: "/v1/hosts",
  body: { hosts },
});
// Settings installs harnesses here: the server offers it and lists which ones.
// What shows the title instructions loaded empty, saved, or failed to load, apart from their buttons.
const DESKTOP_ONLY = "Only the desktop shell shows it.";
const ADMIN_VIEW_NOT_LOADED =
  "Shows only to an admin whose identity is loaded, which no scenario loads yet.";
const PROJECT_KANBAN_OFF =
  "Shows only when the server turns on project kanban, which no scenario does.";
const PROACTIVE_AGENT_OFF =
  "Shows only where the server offers the proactive agent, which no scenario sets up yet.";
const TASK_BOARD_ATTENTION_OFF =
  "Shows only when the server turns on task board native attention, which no scenario sets up yet.";
const TASK_BOARD_NOTICES_OFF =
  "Shows only when the server turns on the task board, which no scenario sets up yet.";
const OMNI_ADVISOR_OFF = "The server doesn't offer Omni Advisor.";
const OMNI_ADVISOR_SETTINGS: SettingsRoute = {
  url: "/v1/proactive-agent/settings",
  body: { workspace_enabled: true, user_enabled: true, enabled: true, can_manage_workspace: true },
};
const OMNI_ADVISOR_SETTINGS_FAIL: SettingsRoute = {
  url: "/v1/proactive-agent/settings",
  status: 500,
  body: { detail: "Try again." },
};
const OMNI_ADVISOR_PROMPT: SettingsRoute = {
  url: "/v1/proactive-agent/prompt",
  body: { prompt: "Be useful.", default_prompt: "Be useful.", overridden: false },
};
const FLOATING_PANES_UNAVAILABLE =
  "Shows only where sidebar v2 or floating panes is on; the web › sidebar v2 scenario checks it.";
const APPEARANCE_HIDES = { "pane-corners": FLOATING_PANES_UNAVAILABLE };
const GENERAL_WEB_HIDES = {
  "task-board-settings": "The web fixture has no task board. The organizer scenario enables it.",
  "open-links-in-app": DESKTOP_ONLY,
  "global-shortcut": DESKTOP_ONLY,
  "floating-composer-shortcut": DESKTOP_ONLY,
  "widen-window-for-right-sidebar": DESKTOP_ONLY,
  "browser-agent-tools": DESKTOP_ONLY,
  "trusted-remote-hosts": DESKTOP_ONLY,
  "admin-view": ADMIN_VIEW_NOT_LOADED,
  "project-kanban-board": PROJECT_KANBAN_OFF,
  "proactive-agent": PROACTIVE_AGENT_OFF,
  "task-board-attention": TASK_BOARD_ATTENTION_OFF,
  "test-run-notices": TASK_BOARD_NOTICES_OFF,
  "session-peer-reach": "Shows only when session collaboration is enabled.",
};
const APPROVAL_STATES = {
  "approval-timeout": ["simple mode"],
  "question-cards": ["approvals folded"],
  "auto-reviewer": ["no providers"],
};
const GENERAL_STATES = {
  "sound-alerts": ["secondary device"],
  "voice-input": ["separate cleanup"],
};
const TITLES_LOADED = "0 / 500 characters";
const TITLES_SAVED = "16 / 500 characters";
const TITLES_FAILED = "Couldn't load your title instructions.";
const NO_CONNECTIONS = "The server lists no GitHub or Databricks connection.";

/** A managed MCP service as the registry lists it. */
function service(id: string, title: string, auth: string, connected: boolean) {
  return {
    id,
    title,
    description: `${title} service`,
    auth,
    connected,
    tools: ["search"],
    connect_provider: `mcp-${id}`,
  };
}

/** A managed MCP service as the admin endpoint lists it. */
function adminService(
  id: string,
  title: string,
  auth: string,
  source: "file" | "settings" = "file",
) {
  return {
    id,
    title,
    description: `${title} service`,
    url: `https://${id}.example.test/mcp`,
    auth,
    header: "Authorization",
    header_format: "bearer",
    token_env: null,
    secret_set: auth === "api_key",
    oauth:
      auth === "oauth"
        ? {
            authorize_url: "https://auth.example.test/authorize",
            token_url: "https://auth.example.test/token",
            client_id: "demo",
            client_secret_env: null,
            client_secret_set: false,
            client_secret_stored: false,
            scopes: [],
            resource: null,
            registration_url: null,
          }
        : null,
    tools: ["search"],
    default: false,
    timeout: 60,
    allow_http: false,
    apps_enabled: false,
    source,
    overrides_file: false,
    editable: source === "settings",
    status: "available",
    status_reason: null,
  };
}

const ADMIN_MCP_CAPABILITIES = {
  cipher_configured: true,
  cipher_backend: "local",
  oauth_state_secret_configured: true,
  public_url_configured: true,
  max_services: 40,
};

/** A button in one catalog row, by the row's entry id and the button's name. */
function rowButton(entryId: string, name: string): HTMLElement {
  const row = document.querySelector<HTMLElement>(`[data-settings-item="${CSS.escape(entryId)}"]`);
  if (!row) throw new Error(`no row ${entryId}`);
  return within(row).getByRole("button", { name });
}

/** A button of one service's card, by the service's title. */
function serviceCard(title: string, button: string): HTMLElement {
  const card = screen.getByText(title).closest(".rounded-md") as HTMLElement;
  return within(card).getByRole("button", { name: button });
}

/** The password change's reply, held until the scenario's step releases it. */
const PASSWORD_CHANGE = (() => {
  let release: () => void = () => {};
  const reply = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { reply, release: () => release() };
})();

const INSTALL_URL = "https://github.example.com/apps/omnigent/installations/new";

/**
 * Sandbox Integrations with both connections listed, each status answered as given; null
 * answers it with a server error, as when the status can't be read.
 */
function integrationScenario({
  scenario,
  github,
  databricks,
  ready,
  hides,
  states,
}: {
  scenario: string;
  github: Record<string, unknown> | null;
  databricks: Record<string, unknown> | null;
  ready: readonly Witness[];
  hides?: Readonly<Record<string, string>>;
  states: Readonly<Record<string, readonly string[]>>;
}): SettingsAuditScenario {
  const answer = (url: string, body: Record<string, unknown> | null): SettingsRoute =>
    body ? { url, body } : { url, status: 500, body: {} };
  return {
    section: "integrations",
    scenario: `web › ${scenario}`,
    info: { enabled_connections: ["github", "databricks", "mcp"] },
    routes: [
      answer("/v1/connections/github/status", github),
      answer("/v1/connections/databricks/status", databricks),
    ],
    ready,
    hides,
    states,
  };
}

/** A harness's plugin and skill pages' rows, where it has those pages. */
const nestedPageIds = (harness: NativeHarnessId) => [
  ...(isInventoryPageHarness(harness) ? [HARNESS_PLUGIN_ENTRIES.entry(harness).id] : []),
  ...(isSkillPageHarness(harness) ? [HARNESS_SKILL_ENTRIES.entry(harness).id] : []),
];
/** A harness page's rows: its own, its credential card's, its MCP list's and its nested pages'. */
const pageRowIds = (harness: NativeHarnessId) => [
  HARNESS_DETAIL_ENTRIES.entry(harness).id,
  HARNESS_TERMINAL_ACCESS_ENTRIES.entry(harness).id,
  HARNESS_CREDENTIAL_ENTRIES.entry(harness).id,
  ...(isInventoryPageHarness(harness) ? [MCP_SERVER_LIST_ENTRIES.entry(harness).id] : []),
  ...nestedPageIds(harness),
];
const ON_OTHER_PAGE = "It's on another harness's page.";
const NESTED_PAGE_CLOSED = "Its page opens only from its row, and none is open.";
/** On a harness's own page, the other harness pages are elsewhere. */
const onHarnessPage = (harness: NativeHarnessId): Record<string, string> => ({
  ...Object.fromEntries(
    ALL_HARNESSES.filter((other) => other !== harness)
      .flatMap(pageRowIds)
      .map((id) => [id, ON_OTHER_PAGE]),
  ),
  [HARNESS_DETAIL_OTHER_ENTRY.id]: ON_OTHER_PAGE,
  [HARNESS_TERMINAL_ACCESS_OTHER_ENTRY.id]: ON_OTHER_PAGE,
  ...Object.fromEntries(nestedPageIds(harness).map((id) => [id, NESTED_PAGE_CLOSED])),
});

/** A harness's own page, on a host that has it configured and ready. */
function harnessPageScenario(harness: NativeHarnessId): SettingsAuditScenario {
  const entry = HARNESS_DETAIL_ENTRIES.entry(harness);
  return {
    section: "harnesses",
    scenario: `web › ${harnessName(harness)} page`,
    path: `/settings/harnesses/${harness}?host=host_1`,
    routes: [hostsRoute([harnessHost({ configured_harnesses: { [harness]: true } })])],
    ready: [{ row: entry.id }, { label: "Change settings folder" }],
    hides: { ...onHarnessPage(harness), ...HARNESS_OVERVIEW_ONLY },
    states: { [entry.id]: HARNESS_SETUP_STATES },
  };
}

const SCENARIOS: readonly SettingsAuditScenario[] = [
  {
    section: "access",
    scenario: "desktop trusted hosts",
    ready: ["https://server.example.com/"],
    hides: {
      ...Object.fromEntries(
        Object.entries(GENERAL_WEB_HIDES).filter(
          ([id]) =>
            !["trusted-remote-hosts", "browser-agent-tools", "open-links-in-app"].includes(id),
        ),
      ),
      "open-in-desktop-app": "Already running in the desktop app.",
    },
    states: { "file-link-access": ["loaded"] },
    setup: () => {
      vi.stubGlobal("omnigentDesktop", {
        kind: "electron",
        browserOpenOrNavigate: vi.fn(),
        getDesktopFeatures: async () => ({ trustedRemoteLocalhostPreview: true }),
        getTrustedRemoteHosts: async () => ({
          ok: true,
          serverUrl: "https://server.example.com/",
          hosts: [{ server_url: "https://server.example.com/", host_id: "example-host" }],
        }),
        addTrustedRemoteHost: vi.fn(),
        removeTrustedRemoteHost: vi.fn(),
      });
    },
  },
  {
    section: "harnesses",
    scenario: "web › unified overview",
    ready: ["Session picker", { label: "Search agents" }],
    hides: HARNESS_PAGE_HIDES,
  },
  {
    section: "skills",
    scenario: "web › host skill inventory",
    ready: [{ label: "Host" }, { label: "Project" }, { label: "Agent" }],
    states: { "skill-inventory": ["has hosts", "has projects", "has agents"] },
    routes: [
      {
        url: "/v1/skill-inventory?host_id=host_1",
        body: {
          items: [
            {
              name: "review",
              path: "/opt/work/docs/.agents/skills/review",
              target: null,
              readers: ["codex"],
              scope: "project",
              project_ids: ["docs"],
              source: "Native",
              version: null,
              generation: null,
              status: "ready",
            },
          ],
          projects: [{ id: "docs", name: "Docs" }],
          warnings: [],
        },
      },
    ],
  },
  ...NATIVE_HARNESS_IDS.filter((harness) => !isInventoryPageHarness(harness)).map(
    harnessPageScenario,
  ),
  {
    section: "harnesses",
    scenario: "web › SDK harness setup",
    path: "/settings/harnesses/claude-sdk?host=host_1&tab=setup",
    routes: [
      hostsRoute([harnessHost({ configured_harnesses: { "claude-sdk": true } })]),
      ...harnessDetailRoutes("claude-sdk", "claude"),
    ],
    ready: [{ row: HARNESS_TERMINAL_ACCESS_OTHER_ENTRY.id }],
    states: { [HARNESS_DETAIL_OTHER_ENTRY.id]: HARNESS_SETUP_STATES },
    inlineActions: [
      {
        name: "edit the settings folder model",
        open: async () => {
          await userEvent.click(await screen.findByRole("button", { name: "Change Model" }));
        },
        witness: { label: "New Model" },
        states: { [HARNESS_DETAIL_OTHER_ENTRY.id]: ["refreshable host model"] },
        close: async () => {
          await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
        },
      },
    ],
    hides: {
      ...Object.fromEntries(
        Object.entries(HARNESS_PAGE_HIDES).filter(
          ([id]) =>
            id !== HARNESS_DETAIL_OTHER_ENTRY.id && id !== HARNESS_TERMINAL_ACCESS_OTHER_ENTRY.id,
        ),
      ),
      ...HARNESS_OVERVIEW_ONLY,
    },
  },
  { section: "custom-agents", scenario: "web", ready: [{ label: "my-reviewer details" }] },
  {
    section: "custom-agents",
    scenario: "web › agent list retry",
    routes: [{ url: "/v1/agents?limit=20&scope=user", status: 500, body: {} }],
    ready: [{ label: "Retry loading agents" }],
    states: { "custom-agents-list": ["agents failed"] },
  },
  {
    section: "custom-agents",
    scenario: "web › creating an agent",
    path: "/settings/custom-agents/new",
    ready: [{ label: "System instructions" }, { label: "Save to your agent library" }],
    states: { "custom-agent-create": ["supports both agent stores"] },
    hides: { "custom-agents-list": AGENT_PAGE, "custom-agent-detail": AGENT_PAGE },
    actions: [
      {
        name: "harness list",
        open: () =>
          userEvent.click(screen.getByRole("button", { name: "Harness, model, effort, speed" })),
        witness: "Claude SDK",
        states: { "custom-agent-create": ["offers effort", "offers speed"] },
      },
      {
        name: "a server's transport list",
        origin: "custom-agent-create:serverTransport",
        prepare: () => userEvent.click(screen.getByRole("button", { name: "Add server" })),
        open: () =>
          userEvent.click(screen.getByRole("combobox", { name: "Transport for server 1" })),
        witness: { option: "http" },
        states: { "custom-agent-create": ["has servers", "stdio server"] },
      },
    ],
    inlineActions: [
      {
        name: "an HTTP server",
        open: async () => {
          await userEvent.click(screen.getByRole("combobox", { name: "Transport for server 1" }));
          await userEvent.click(await screen.findByRole("option", { name: "http" }));
        },
        witness: { label: "URL for server 1" },
        states: { "custom-agent-create": ["has servers", "http server"] },
        close: () => userEvent.click(screen.getByRole("button", { name: "Remove server 1" })),
      },
    ],
  },
  {
    section: "general",
    scenario: "web",
    ready: [{ row: "sound-alerts" }],
    hides: GENERAL_WEB_HIDES,
    states: GENERAL_STATES,
  },
  {
    section: "devices",
    scenario: "web",
    ready: [{ row: "terminal-clipboard" }],
    hides: GENERAL_WEB_HIDES,
  },
  {
    section: "approvals",
    scenario: "web",
    ready: [{ row: "approval-timeout" }],
    states: APPROVAL_STATES,
  },
  {
    section: "routing",
    scenario: "web",
    ready: [{ label: "Session routing" }],
    states: { "session-choice": ["session choice open"] },
    routes: [
      { url: "/v1/me/session-choice", body: { settings: null, revision: "sample" } },
      {
        url: "/v1/me/session-choice/meters?host_id=host_1",
        body: { meters: [], running: {}, floors: {} },
      },
      { url: "/v1/me/usage/lines?running=1", body: { tiles: {} } },
    ],
  },
  {
    section: "sessions",
    scenario: "web",
    ready: [TITLES_LOADED],
    hides: GENERAL_WEB_HIDES,
    states: { "session-title-instructions": ["loaded"] },
  },
  {
    section: "snippets",
    scenario: "web",
    ready: [{ row: "prompt-snippets" }],
    inlineActions: [
      {
        name: "the saved prompt editor",
        open: async () => {
          await userEvent.click(screen.getByRole("button", { name: "New prompt" }));
          await userEvent.click(screen.getByRole("button", { name: "Shortcut" }));
          fireEvent.keyDown(window, {
            code: "Digit9",
            key: "(",
            altKey: true,
            shiftKey: true,
          });
        },
        witness: { label: "Clear shortcut" },
        states: { "prompt-snippets": ["editing", "has shortcut"] },
        close: async () => {
          await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
        },
      },
    ],
  },
  {
    section: "general",
    scenario: "web › muted sessions",
    ready: [{ row: "sound-alerts" }],
    hides: GENERAL_WEB_HIDES,
    states: {
      ...GENERAL_STATES,
      "sound-alerts": ["secondary device", "has muted sessions"],
    },
    setup: () =>
      localStorage.setItem(
        SOUND_ALERTS_STORAGE_KEY,
        JSON.stringify({
          ...readSoundAlertPreferences(),
          mutedSessionIds: ["sample"],
        }),
      ),
  },
  {
    section: "access",
    scenario: "web › sharing code",
    ready: [{ row: "file-link-access" }],
    hides: GENERAL_WEB_HIDES,
    states: { "file-link-access": ["loaded", "code set"] },
    routes: [{ url: "/v1/artifact-sharing", body: { external: true, share_code_set: true } }],
  },
  {
    section: "sessions",
    scenario: "web › title instructions saved",
    ready: [TITLES_SAVED],
    hides: GENERAL_WEB_HIDES,
    states: { "session-title-instructions": ["saved"] },
    routes: [
      {
        url: "/v1/settings/session-title-instructions",
        body: { instructions: "Use short titles", max_chars: 500 },
      },
    ],
  },
  {
    section: "access",
    scenario: "web › sharing unavailable",
    ready: [{ row: "file-link-access" }],
    hides: GENERAL_WEB_HIDES,
    states: { "file-link-access": ["load failed"] },
    routes: [{ url: "/v1/artifact-sharing", status: 400, body: { detail: "Unavailable" } }],
  },
  {
    section: "sessions",
    scenario: "web › title instructions failed to load",
    ready: [TITLES_FAILED],
    hides: GENERAL_WEB_HIDES,
    states: {
      "session-title-instructions": ["load failed"],
    },
    routes: [
      {
        url: "/v1/settings/session-title-instructions",
        body: { detail: "Unavailable" },
        status: 503,
      },
    ],
  },
  {
    section: "approvals",
    scenario: "web › advanced approval policy",
    ready: [{ row: "approval-timeout" }, "Off · existing approval rules apply"],
    hides: GENERAL_WEB_HIDES,
    setup: () => {
      localStorage.setItem("omnigent:question-card-fold", "true");
      localStorage.setItem(
        APPROVAL_TIMEOUT_STORAGE_KEY,
        JSON.stringify({
          timeoutMinutes: 60,
          stopTurn: true,
          asyncApprovals: true,
          policy: { ...createDefaultApprovalCardPolicy(), mode: "advanced" },
        }),
      );
    },
    states: {
      ...APPROVAL_STATES,
      "approval-timeout": ["advanced mode"],
      "question-cards": ["questions folded", "approvals folded"],
    },
    routes: [
      {
        url: "/v1/me/parent-approval-preference",
        body: {
          version: 2,
          enabled: false,
          has_explicit_levels: true,
          has_explicit_high_risk_categories: false,
          high_risk_categories: [],
          available_high_risk_categories: [
            "destructive_ops",
            "external_actions",
            "secrets_credentials",
            "governance_controls",
          ],
          levels: {
            C1: "hidden",
            C2: "hidden",
            C3: "hidden",
            C4: "hidden",
            C5: "hidden",
          },
          offer_guidance: null,
          decline_guidance: null,
          default_offer_guidance: "Default offer guidance.",
          default_decline_guidance: "Default decline guidance.",
          guidance_max_chars: 2000,
          revision: "initial",
          eligible_classes: [],
          constraint: "restricted",
        },
      },
    ],
    inlineActions: [
      {
        name: "expanding parent approval delegation",
        open: async () => {
          await userEvent.click(screen.getByTestId("parent-level-C1-approve"));
        },
        witness: {
          label:
            "I understand expanding these classes lets the parent session see redacted facts or decide eligible new child requests in the selected classes.",
        },
        states: { "approval-timeout": ["expanding parent delegation"] },
        close: async () => {
          await userEvent.click(screen.getByRole("button", { name: "Cancel draft" }));
        },
      },
    ],
  },
  {
    section: "general",
    scenario: "web › third-party voice provider",
    ready: [{ label: "Also clean up in the same request" }],
    hides: GENERAL_WEB_HIDES,
    states: {
      ...GENERAL_STATES,
      "voice-input": ["third-party speech", "speech supports audio chat", "separate cleanup"],
    },
    routes: [
      {
        url: "/v1/me",
        body: {
          user_id: "alice",
          is_admin: true,
          preferences: {
            settings: {
              voice_input: {
                ...defaultVoiceInputSettings,
                speech_source: "third",
                speech_connection: "voice",
              },
            },
          },
        },
      },
      {
        url: "/v1/model-connections",
        body: {
          connections: [
            {
              name: "voice",
              display_name: "Voice provider",
              wire_api: "chat",
              editable: true,
              models: [],
            },
          ],
          can_manage: false,
        },
      },
    ],
  },
  {
    section: "git",
    scenario: "web",
    ready: ["Always use a random worktree"],
    hides: { "delete-worktrees-on-archive": "The server doesn't offer worktree cleanup." },
  },
  {
    section: "git",
    scenario: "web › worktree cleanup on",
    info: { worktree_status: true },
    routes: [
      {
        url: "/v1/me",
        body: {
          user_id: "alice",
          is_admin: true,
          preferences: { settings: { worktree_archive: { mode: "delete_safe" } } },
        },
      },
    ],
    ready: ["Remove clean and ignored", "Rebuildable ignored directories"],
    states: { "delete-worktrees-on-archive": ["cleanup enabled"] },
  },
  {
    section: "git",
    scenario: "web › a custom worktree location",
    path: "/settings/git#worktree-location",
    routes: [
      {
        url: "/v1/me",
        body: {
          user_id: "alice",
          is_admin: true,
          preferences: {
            settings: { worktree_location: { pathTemplate: "{entry}/checkout/{repo}/{branch}" } },
          },
        },
      },
    ],
    ready: [{ label: "Worktree location template" }],
    hides: { "delete-worktrees-on-archive": "The server doesn't offer worktree cleanup." },
    states: { "worktree-location": ["custom location"] },
  },
  {
    section: "integrations",
    scenario: "web",
    ready: ["Connections"],
    hides: {
      "github-connection": NO_CONNECTIONS,
      "databricks-connection": NO_CONNECTIONS,
    },
  },
  integrationScenario({
    scenario: "not connected",
    github: {
      enabled: true,
      connected: false,
      login: null,
      scopes: null,
      install_url: INSTALL_URL,
    },
    databricks: { enabled: true, connected: false, workspace_host: null, databricks_user: null },
    ready: ["Connect GitHub to use your gh", "Connect Databricks"],
    states: {
      "github-connection": ["not connected", "install link"],
      "databricks-connection": ["not connected"],
    },
  }),
  integrationScenario({
    scenario: "connected",
    github: { enabled: true, connected: true, login: "alice", scopes: "repo", install_url: null },
    databricks: {
      enabled: true,
      connected: true,
      workspace_host: "workspace.example.com",
      databricks_user: "alice@example.com",
    },
    ready: ["Connected as alice.", "Connected to workspace.example.com."],
    states: { "github-connection": ["connected"], "databricks-connection": ["connected"] },
  }),
  integrationScenario({
    scenario: "status unavailable",
    github: null,
    databricks: null,
    ready: ["GitHub status is unavailable.", "Databricks status is unavailable."],
    hides: {},
    states: {},
  }),
  {
    section: "mcp",
    scenario: "web",
    ready: ["Tracker"],
    hides: { "blind-secret-sources": "Shows only when blind credentials are enabled." },
    states: { "mcp-services": ["admin"] },
  },
  {
    section: "mcp",
    scenario: "web › member",
    setup: () => setOmnigentHostConfig({ serverIdentity: "member-audit" }),
    routes: [{ url: "/v1/me", body: { user_id: "bob", is_admin: false } }],
    ready: ["Tracker"],
    hides: { "blind-secret-sources": "Shows only when blind credentials are enabled." },
  },
  {
    section: "mcp",
    scenario: "web › services not connected",
    routes: [
      {
        url: "/v1/mcp-registry/services?limit=20",
        body: {
          data: [
            service("tracker", "Tracker", "oauth", false),
            service("notes", "Notes", "bearer", false),
          ],
          next_cursor: null,
        },
      },
      {
        url: "/v1/mcp-registry/admin/services",
        body: {
          services: [
            adminService("tracker", "Tracker", "oauth", "file"),
            adminService("notes", "Notes", "bearer", "file"),
          ],
          capabilities: ADMIN_MCP_CAPABILITIES,
        },
      },
    ],
    ready: ["Tracker", "Notes"],
    hides: { "blind-secret-sources": "Shows only when blind credentials are enabled." },
    states: { "mcp-services": ["admin"] },
  },
  {
    section: "mcp",
    scenario: "web › connected services",
    routes: [
      {
        url: "/v1/mcp-registry/services?limit=20",
        body: {
          data: [
            service("tracker", "Tracker", "oauth", true),
            service("notes", "Notes", "bearer", true),
            service("repos", "Repos", "github", true),
            service("weather", "Weather", "none", true),
            service("docs", "Docs", "api_key", true),
          ],
          next_cursor: null,
        },
      },
      {
        url: "/v1/mcp-registry/admin/services",
        body: {
          services: [
            adminService("tracker", "Tracker", "oauth", "file"),
            adminService("notes", "Notes", "bearer", "file"),
            adminService("repos", "Repos", "github", "file"),
            adminService("weather", "Weather", "none", "file"),
            adminService("docs", "Docs", "api_key", "settings"),
          ],
          capabilities: ADMIN_MCP_CAPABILITIES,
        },
      },
    ],
    ready: ["Notes", "Uses your shared GitHub connection.", "Docs"],
    hides: { "blind-secret-sources": "Shows only when blind credentials are enabled." },
    states: { "mcp-services": ["admin"] },
    inlineActions: [
      {
        name: "Notes' token form",
        open: () => userEvent.click(serviceCard("Notes", "Update token")),
        witness: { label: "Token for Notes" },
        close: () => userEvent.click(serviceCard("Notes", "Update token")),
      },
    ],
    actions: [
      {
        name: "remove service dialog",
        open: () => userEvent.click(serviceCard("Docs", "Remove")),
        witness: "Remove “Docs”?",
      },
    ],
  },
  {
    section: "mcp",
    scenario: "web › blind secret sources",
    info: { features: { ...SERVER_INFO.features, blind_credentials: true } },
    routes: [
      {
        url: "/v1/me/blind-secret-sources",
        body: {
          sources: [
            {
              kind: "bitwarden",
              configured: true,
              revision: "rev-1",
              base_url: "https://bitwarden.example.com",
              scope: "proj-1",
              organization_id: "org-1",
            },
          ],
        },
      },
    ],
    ready: ["Tracker", "Bitwarden Secrets Manager"],
    states: { "mcp-services": ["admin"] },
    actions: [
      {
        name: "save source credential dialog",
        prepare: () => userEvent.click(screen.getByRole("button", { name: "Replace" })),
        open: () => userEvent.click(screen.getByRole("button", { name: "Continue to credential" })),
        witness: "Save source credential",
      },
    ],
    inlineActions: [
      {
        name: "Bitwarden source configuration form",
        open: async () => {
          const replace = screen.queryByRole("button", { name: "Replace" });
          if (replace) await userEvent.click(replace);
        },
        witness: "Continue to credential",
        close: () => userEvent.click(screen.getByRole("button", { name: "Cancel" })),
      },
    ],
  },
  {
    section: "shortcuts",
    scenario: "web › macOS editor",
    setup: () => vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel"),
    hides: { "shortcut-group.files": "Shows only when workspace tabs are enabled." },
    ready: [{ label: "Changed only" }, { label: "Use Windows key positions" }],
    actions: [
      {
        name: "platform overrides",
        open: () =>
          userEvent.click(
            rowButton("shortcut.session.new", "Add system override for Start a new session"),
          ),
        witness: "Windows",
      },
    ],
  },
  {
    section: "shortcuts",
    scenario: "web › custom terminal mapping and saved mobile key bar",
    path: "/settings/shortcuts?tab=menus",
    setup: () => {
      vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
      localStorage.setItem(
        MOBILE_ASSISTANT_STORAGE_KEY,
        JSON.stringify({
          ...readMobileAssistantPreferences(),
          terminalKeysPreset: { shell: resolveTerminalKeys({}).keys.shell },
          terminalKeyboard: {
            modifierMap: { windows: { ctrl: "ctrl", alt: "ctrl", meta: "cmd" } },
          },
        }),
      );
    },
    ready: [{ label: "Hardware modifier mapping" }, "Load my preset"],
    drive: async () => {
      await userEvent.click(screen.getByText("Terminal", { selector: "summary" }));
      const mapping = screen.getByRole("combobox", { name: "Hardware modifier mapping" });
      await userEvent.selectOptions(mapping, "custom");
      await screen.findByRole("combobox", { name: "Physical Ctrl" });
    },
    hides: {
      "shortcuts-mac-key-positions": "This scenario is on Windows.",
      "shortcut-group.files": "Shows only when workspace tabs are enabled.",
    },
    states: { "terminal-shortcuts": ["custom"], "mobile-key-bar": ["preset"] },
  },
  {
    section: "shortcuts",
    scenario: "web › sidebar v2 files group",
    path: "/settings/shortcuts?tab=menus",
    info: { features: { ...SERVER_INFO.features, workspace_sidebar_v2: true } },
    setup: () => vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel"),
    ready: [{ label: "Changed only" }, "In files"],
  },
  {
    section: "account",
    scenario: "web",
    ready: ["alice"],
    routes: [
      {
        method: "POST",
        url: "/auth/users/me/password",
        body: {},
        hold: PASSWORD_CHANGE.reply,
      },
    ],
    actions: [
      {
        name: "password dialog",
        open: () => userEvent.click(screen.getByRole("button", { name: "Change password" })),
        witness: "Enter your current password and choose a new one.",
        states: { "account-password": ["editing"] },
        steps: [
          {
            name: "saving",
            run: async () => {
              const dialog = within(screen.getByRole("dialog"));
              await userEvent.type(dialog.getByLabelText("Current password"), "old secret");
              await userEvent.type(dialog.getByLabelText("New password"), "new secret");
              await userEvent.type(dialog.getByLabelText("Confirm new password"), "new secret");
              await userEvent.click(dialog.getByRole("button", { name: "Change password" }));
            },
            witness: "Changing…",
            states: { "account-password": ["busy"] },
          },
          {
            name: "changed",
            run: async () => PASSWORD_CHANGE.release(),
            witness: "Your password has been changed.",
            states: { "account-password": ["password changed"] },
          },
        ],
      },
    ],
  },
  {
    section: "admin",
    scenario: "web",
    ready: [{ row: "nested-agent-destinations" }],
    hides: {
      "proactive-agent-workspace": OMNI_ADVISOR_OFF,
      "session-archive-retention": "Server did not advertise session_archive_available.",
      "session-archive-auto": "Server did not advertise session_archive_available.",
    },
  },
  {
    section: "admin",
    scenario: "web › Session archive offered",
    info: { session_archive_available: true },
    routes: [
      {
        url: "/v1/session-archive",
        body: {
          object: "session_archive",
          archive_dir: "/opt/work/omnigent/cold",
          retention_days: 60,
          retention_days_config_default: 60,
          retention_days_override: null,
          retention_days_max: 3650,
          dry_run: true,
          state: "blocked",
          folder_ready: false,
          blocked_reason: "not_initialized",
          blocked_detail: "Archive folder has not been initialized yet.",
          archive_id: null,
          free_bytes: 10_737_418_240,
          can_initialize: true,
          cutoff: 1790812800,
          cutoff_iso: "2026-10-01T00:00:00Z",
          last_run: null,
          auto_archive: {
            days: 7,
            days_config_default: 7,
            days_override: null,
            child_days: 7,
            child_days_config_default: 7,
            child_days_override: null,
            max_days: 3650,
            dry_run: false,
            state: "running",
            last_run: null,
          },
          months: [],
        },
      },
    ],
    ready: [
      { row: "nested-agent-destinations" },
      { row: "session-archive-retention" },
      { row: "session-archive-auto" },
    ],
    hides: { "proactive-agent-workspace": OMNI_ADVISOR_OFF },
    states: { "session-archive-retention": ["not initialized"] },
  },
  {
    section: "admin",
    scenario: "web › Omni Advisor offered",
    info: { proactive_agent_available: true },
    routes: [OMNI_ADVISOR_SETTINGS, OMNI_ADVISOR_PROMPT],
    ready: [{ row: "nested-agent-destinations" }],
    hides: {
      "session-archive-retention": "Server did not advertise session_archive_available.",
      "session-archive-auto": "Server did not advertise session_archive_available.",
    },
    states: { "proactive-agent-workspace": ["prompt loaded", "settings loaded"] },
  },
  {
    section: "admin",
    scenario: "web › Omni Advisor failed to load",
    info: { proactive_agent_available: true },
    routes: [OMNI_ADVISOR_SETTINGS_FAIL, OMNI_ADVISOR_PROMPT],
    ready: [{ row: "nested-agent-destinations" }],
    hides: {
      "session-archive-retention": "Server did not advertise session_archive_available.",
      "session-archive-auto": "Server did not advertise session_archive_available.",
    },
    states: { "proactive-agent-workspace": ["load failed", "prompt loaded"] },
  },
  {
    section: "archived",
    scenario: "web",
    setup: () => void vi.spyOn(Date, "now").mockReturnValue(ARCHIVE_NOW),
    ready: ["Archived planning session"],
    states: { "archived-sessions": ["browsing", "has filters"] },
    actions: [
      {
        name: "retention list",
        prepare: () => userEvent.click(screen.getByText("Expiry & deletion")),
        open: () =>
          userEvent.click(
            screen.getByRole("combobox", { name: "Mark archived sessions as expired after" }),
          ),
        witness: { option: "After 7 days" },
      },
      {
        name: "a session's delete dialog",
        open: () => userEvent.click(screen.getByRole("button", { name: "Delete session" })),
        witness: "Delete session?",
      },
      // Last: the selection it starts stays on the page.
      {
        name: "bulk delete dialog",
        origin: "archived-sessions:bulkDelete",
        prepare: async () => {
          await userEvent.click(screen.getByRole("button", { name: "Select" }));
          await userEvent.click(screen.getByTestId("archived-row"));
        },
        open: () =>
          userEvent.click(screen.getByRole("button", { name: "Delete selected sessions" })),
        witness: "Delete 1 session(s)?",
        states: { "archived-sessions": ["selecting"] },
        leaves: { "archived-sessions": ["browsing"] },
      },
    ],
  },
  {
    section: "archived",
    scenario: "web › list failed",
    // A 400 isn't retried, so the failure shows at once.
    setup: () => {
      vi.spyOn(Date, "now").mockReturnValue(ARCHIVE_NOW);
    },
    routes: [
      {
        url: ARCHIVE_FACETS,
        body: { projects: [], host_ids: [], agent_names: [] },
      },
      {
        url: ARCHIVE_LIST,
        status: 400,
        body: { detail: "Bad request" },
      },
    ],
    ready: ["Couldn't load archived sessions."],
    hides: {
      "archive-transcript": "There is no archived session to read when the list fails.",
    },
    states: { "archived-sessions": ["load failed", "has filters"] },
  },
  {
    section: "archived",
    scenario: "web › expired, in a project, with more pages",
    // Kept 7 days, so the old session is expired; filed in a project; and a page follows.
    setup: () => {
      vi.spyOn(Date, "now").mockReturnValue(ARCHIVE_NOW);
      writeRetentionDays(7);
    },
    routes: [
      {
        url: ARCHIVE_FACETS,
        body: { projects: ["Docs site"], host_ids: [], agent_names: [] },
      },
      {
        url: ARCHIVE_LIST,
        body: { ...ARCHIVED_PAGE, data: [ARCHIVED_IN_PROJECT], has_more: true },
      },
    ],
    ready: [
      "Archived planning session",
      "Expired",
      { label: "Filter archived sessions by project" },
    ],
    states: { "archived-sessions": ["browsing", "has filters", "expired sessions", "more pages"] },
    actions: [
      {
        name: "project list",
        open: () =>
          userEvent.click(
            screen.getByRole("combobox", { name: "Filter archived sessions by project" }),
          ),
        witness: { option: "Docs site" },
      },
      {
        name: "host list",
        open: () =>
          userEvent.click(
            screen.getByRole("combobox", { name: "Filter archived sessions by host" }),
          ),
        witness: { option: "All hosts" },
      },
      {
        name: "agent list",
        open: () =>
          userEvent.click(
            screen.getByRole("combobox", { name: "Filter archived sessions by agent" }),
          ),
        witness: { option: "All agents" },
      },
      {
        name: "delete expired dialog",
        origin: "archived-sessions:deleteExpired",
        prepare: () => userEvent.click(screen.getByText("Expiry & deletion")),
        open: () => userEvent.click(screen.getByRole("button", { name: "Delete expired" })),
        witness: "Delete expired sessions?",
      },
    ],
  },
  {
    section: "appearance",
    hides: APPEARANCE_HIDES,
    scenario: "web",
    ready: ["Settings data"],
    // Collapsing project sessions is on by default, so its page size shows.
    states: { "project-folder-pagination": ["collapsed"] },
    actions: [
      {
        name: "settings import dialog",
        open: () => userEvent.click(screen.getByRole("button", { name: "Import" })),
        witness: "Import settings",
      },
      {
        name: "reset dialog",
        open: () => userEvent.click(screen.getByRole("button", { name: "Reset to defaults" })),
        witness: "Reset theme, layout and fonts?",
      },
      {
        name: "agent picker list",
        open: () => userEvent.click(rowButton("picker-visibility", "Edit")),
        witness: { label: "Filter harnesses and agents" },
      },
    ],
  },
  {
    section: "appearance",
    scenario: "web › sidebar v2",
    info: { features: { ...SERVER_INFO.features, workspace_sidebar_v2: true } },
    ready: ["Settings data"],
    states: { "project-folder-pagination": ["collapsed"] },
  },
  {
    section: "appearance",
    hides: APPEARANCE_HIDES,
    scenario: "web › custom palette",
    setup: () => writeThemePalette("custom"),
    ready: ["Background tint"],
    states: { "project-folder-pagination": ["collapsed"] },
    actions: [
      {
        name: "accent picker",
        open: () => userEvent.click(screen.getByRole("button", { name: /^Accent: / })),
        witness: { label: "Accent hue" },
      },
      {
        name: "background tint picker",
        open: () => userEvent.click(screen.getByRole("button", { name: /^Background tint: / })),
        witness: { label: "Background tint hue" },
      },
    ],
  },
  {
    section: "appearance",
    hides: APPEARANCE_HIDES,
    scenario: "web › agents failed to load",
    routes: [{ url: "/v1/agents", status: 500, body: {} }],
    ready: ["Couldn't load this server's harnesses and agents."],
    states: { "picker-visibility": ["load failed"], "project-folder-pagination": ["collapsed"] },
  },
  {
    section: "appearance",
    hides: APPEARANCE_HIDES,
    scenario: "web › in a Databricks embed",
    embedded: true,
    setup: () =>
      setOmnigentHostConfig({
        themeSettingsUrl: "https://workspace.example.com/settings/appearance",
      }),
    ready: ["Open Databricks preferences"],
    states: { "theme-mode": ["follows Databricks"], "project-folder-pagination": ["collapsed"] },
  },
  {
    section: "members",
    scenario: "web",
    ready: ["alice"],
    routes: [
      {
        method: "POST",
        url: "/auth/invite",
        body: {
          token: "invite-token",
          register_url: "https://omnigent.example.com/register/invite-token",
          expires_at: 1_780_086_400,
          is_admin: false,
        },
      },
    ],
    actions: [
      {
        name: "invite dialog",
        open: () => userEvent.click(screen.getByRole("button", { name: "Invite member" })),
        witness: "Create invite",
        states: { "members-invite": ["choosing"] },
      },
      {
        name: "invite created",
        open: async () => {
          await userEvent.click(screen.getByRole("button", { name: "Invite member" }));
          await userEvent.click(await screen.findByRole("button", { name: "Create invite" }));
        },
        witness: "Send this URL to the new member",
        states: { "members-invite": ["invite created"] },
      },
    ],
  },
];
/** The theme color picker's popover controls, which the source guard's baseline already counts. */
const COLOR_PICKER = "src/components/theme/ThemeColorPicker.tsx › ThemeColorPicker";
const COLOR_SPECTRUM = "src/components/theme/ColorSpectrum.tsx › ColorSpectrum";
/**
 * Those controls by section, tag and accessible name, each mapped to its baseline key. The picker's
 * trigger is owned under the Settings page, so only the popover's controls can be unowned here.
 */
const ROUTING_EDITOR =
  "src/pages/settings/sessionChoice/SessionChoiceSettings.tsx › SessionChoiceSettings";
const POLICY_EDITOR =
  "src/pages/settings/sessionChoice/ChoicePolicyEditor.tsx › ChoicePolicyEditor";
const LIMIT_RULES = "src/pages/settings/sessionChoice/ChoiceLimitRules.tsx › ChoiceLimitRules";
const BASELINE_CONTROLS: Readonly<Record<string, string>> = {
  "general › button › Compact progress":
    "src/pages/SettingsPage.tsx › CompactProgressIndicatorControl › Switch",
  "routing › select › Spending": `${ROUTING_EDITOR} › select`,
  "routing › select › Host": `${ROUTING_EDITOR} › select`,
  "routing › button › Recommended": `${POLICY_EDITOR} › Button`,
  "routing › button › Simple": `${POLICY_EDITOR} › Button`,
  "routing › button › + Work type": `${POLICY_EDITOR} › Button`,
  "routing › button › + New preset": `${POLICY_EDITOR} › Button`,
  "routing › summary › Limits": `${LIMIT_RULES} › summary`,
  "routing › button › Add rule": `${LIMIT_RULES} › Button`,
  "routing › summary › Legacy pool limits and current readings": `${ROUTING_EDITOR} › summary`,
  "routing › select › Add legacy pool limit": `${ROUTING_EDITOR} › select`,
  "routing › button › Save session routing": `${ROUTING_EDITOR} › Button`,
  "routing › button › Clear": `${ROUTING_EDITOR} › Button`,
  ...Object.fromEntries(
    ["Accent", "Background tint"].flatMap((label) => [
      [`appearance › button › Randomize ${label.toLowerCase()}`, `${COLOR_PICKER} › button`],
      [`appearance › div › ${label} saturation and brightness`, `${COLOR_SPECTRUM} › div`],
      [`appearance › input › ${label} hue`, `${COLOR_SPECTRUM} › input`],
      [`appearance › input › ${label} hex value`, `${COLOR_PICKER} › input`],
    ]),
  ),
};

/**
 * Drops the unowned findings that the baseline accepts, as many as its count allows, from one
 * audited snapshot: the page, or one portal open in it.
 */
function withoutBaselineControls(
  section: string,
  findings: readonly SettingsDomFinding[],
): SettingsDomFinding[] {
  const used = new Map<string, number>();
  return findings.filter((finding) => {
    const { element } = finding;
    if (finding.kind !== "unowned" || element === undefined) return true;
    const key = `${section} › ${element.tagName.toLowerCase()} › ${accessibleName(element)}`;
    const baseline = BASELINE_CONTROLS[key];
    if (baseline === undefined) return true;
    const count = (used.get(baseline) ?? 0) + 1;
    used.set(baseline, count);
    return count > (UNOWNED_CONTROLS[baseline]?.count ?? 0);
  });
}

function CaptureShortcutEntries({ entries }: { entries: Map<string, SettingsEntry> }) {
  const groups = buildMergedShortcutGroups(useShortcutPageGroups(), useShortcutPageContext());
  for (const group of groups) {
    for (const item of group.items) {
      const entry =
        item.kind === "readonly"
          ? shortcutSettingsEntry(item.row, { title: group.label })
          : item.anchorRow
            ? shortcutSettingsEntry(item.anchorRow, { title: group.label })
            : editableShortcutSettingsEntry(item.actionId, group.label);
      entries.set(entry.id, entry);
    }
  }
  return null;
}

function CaptureNavigate({ onNavigate }: { onNavigate: (navigate: NavigateFunction) => void }) {
  const navigate = useNavigate();
  onNavigate(navigate);
  return null;
}

/** Renders the real page at `path` under its providers, kept mounted until the audit ends. */
function renderSettingsPage(
  path: string,
  info: Partial<ServerInfo> = {},
  embedded = false,
  shortcuts?: Map<string, SettingsEntry>,
  onNavigate?: (navigate: NavigateFunction) => void,
): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const settings = <SettingsPage />;
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...SERVER_INFO, ...info }}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            <SidebarDataProvider identityReady={false}>
              {onNavigate && <CaptureNavigate onNavigate={onNavigate} />}
              {shortcuts && <CaptureShortcutEntries entries={shortcuts} />}
              {embedded ? <EmbeddedProvider>{settings}</EmbeddedProvider> : settings}
            </SidebarDataProvider>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

const rowSelector = (id: string) => `[data-settings-item="${CSS.escape(id)}"]`;

/**
 * Runs an action and waits for its witness. What it opened is what's new in the body, found
 * whatever its markers say, so content that lost its owner marker is still audited.
 */
async function openAction(where: string, action: ScenarioAction): Promise<Element[]> {
  const before = new Set(document.body.children);
  await action.open();
  await witnessed(action.witness).catch((error: unknown) => {
    throw new Error(`${where} never showed ${JSON.stringify(action.witness)}`, { cause: error });
  });
  // The overlay primitive's focus guards only hold focus inside it; they aren't controls.
  const opened = [...document.body.children].filter(
    (node) => !before.has(node) && !node.matches("[data-radix-focus-guard]"),
  );
  if (opened.length === 0) throw new Error(`${where} opened nothing`);
  return opened;
}

/** Closes what an action opened, as Escape does, and waits for it to go. */
async function closeAction(opened: readonly Element[]) {
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(opened.filter((node) => node.isConnected)).toEqual([]), {
    timeout: 5_000,
  });
}

beforeEach(() => {
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** What auditing a set of scenarios found, and what rendered, for the whole page's checks. */
interface ScenarioAudits {
  audits: SettingsDomScenarioAudit[];
  problems: string[];
  observedRows: Set<string>;
  observedParts: Set<string>;
}

/** Renders and audits each of `scenarios` in turn; a scenario that fails is reported, not thrown. */
async function auditScenarios(scenarios: readonly SettingsAuditScenario[], shared: ScenarioAudits) {
  const entries = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));
  for (const scenario of scenarios) {
    // oxlint-disable-next-line no-await-in-loop -- each scenario renders its own page
    await auditOneScenario(scenario, { ...shared, entries });
  }
}

/** Audits one scenario, recording what fails in it rather than throwing past the others. */
async function auditOneScenario(
  scenario: SettingsAuditScenario,
  shared: ScenarioAudits & { entries: Map<string, SettingsEntry> },
) {
  try {
    await auditScenario(scenario, shared);
  } catch (error) {
    shared.problems.push(error instanceof Error ? error.message : String(error));
  } finally {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    document.body.innerHTML = "";
  }
}

async function auditScenario(
  {
    section,
    scenario,
    info,
    embedded,
    path = `/settings/${section}`,
    routes: changed = [],
    ready,
    hides = {},
    setup,
    drive,
    actions = [],
    inlineActions = [],
    states = {},
  }: SettingsAuditScenario,
  {
    audits,
    problems,
    observedRows,
    observedParts,
    entries,
  }: ScenarioAudits & {
    entries: Map<string, SettingsEntry>;
  },
) {
  {
    const where = `${section} › ${scenario}`;
    const sectionId = section === "custom-agents" || section === "harnesses" ? "agents" : section;
    resetScenario();
    setup?.();
    const routes = settingsRouteTable([...ROUTES, ...changed]);
    vi.stubGlobal("fetch", routes.fetch);
    const shortcutEntries = section === "shortcuts" ? new Map<string, SettingsEntry>() : undefined;
    const client = renderSettingsPage(path, info, embedded, shortcutEntries);
    for (const witness of ready) {
      // oxlint-disable-next-line no-await-in-loop -- each witness in turn
      await witnessed(witness).catch((error: unknown) => {
        const text = document.body.textContent?.replace(/\s+/g, " ").slice(0, 300);
        const unanswered = [...new Set(routes.unmatched)].join(", ");
        throw new Error(
          `${where} never showed ${JSON.stringify(witness)}; it shows: ${text}${unanswered ? `; unanswered requests: ${unanswered}` : ""}`,
          { cause: error },
        );
      });
    }
    await waitUntilSettled({ client, routes });
    await drive?.();
    for (const [id, entry] of shortcutEntries ?? []) entries.set(id, entry);
    const agentOverview = sectionId === "agents" && path === `/settings/${section}`;
    const fold = agentOverview
      ? screen.queryByRole("button", { name: /^Not installed \(\d+\)$/ })
      : null;
    if (agentOverview && !scenario.includes("no machine")) {
      expect(fold, where).not.toBeNull();
    }
    for (const [id, reason] of Object.entries(hides)) {
      if (document.querySelector(rowSelector(id))) {
        problems.push(`${where}: ${id} renders, though the scenario hides it (${reason})`);
      }
    }
    const sectionCatalog =
      section === "custom-agents"
        ? SECTION_CATALOGS.agents.filter(
            (entry) =>
              entry.id.startsWith("custom-agent") || entry.id === AGENT_CALLING_DEFAULTS_ENTRY.id,
          )
        : section === "harnesses"
          ? SECTION_CATALOGS.agents.filter((entry) => !entry.id.startsWith("custom-agent"))
          : SECTION_CATALOGS[section];
    const catalog = sectionCatalog.filter(
      (entry) => entry.id !== AGENT_CALLING_DEFAULTS_ENTRY.id || agentOverview,
    );
    const expected = catalog.filter((entry) => !(entry.id in hides));
    const drivenStates = new Map(
      Object.entries(states).map(([id, driven]) => [id, new Set(driven)]),
    );
    if (fold) {
      drivenStates.set(
        AGENT_CALLING_DEFAULTS_ENTRY.id,
        new Set([
          ...(drivenStates.get(AGENT_CALLING_DEFAULTS_ENTRY.id) ?? []),
          "uninstalled rows",
          "session options with host",
          "agent rows",
          "editable agent rows",
          "editable agent cells",
          "agent controls available",
        ]),
      );
    }
    let pageFindings = auditSettingsDomFindings({
      roots: [document.body],
      entries,
      expected,
      drivenStates,
    });
    if (fold) {
      expect(fold).toHaveAttribute("aria-expanded", "false");
      const table = fold.closest("table")!;
      // Expand the table to audit its legacy rows. Snapshot the surrounding page only once
      // so any independent data arriving after the click doesn't change that snapshot.
      pageFindings = pageFindings.filter(
        (finding) => !finding.element || !table.contains(finding.element),
      );
      fireEvent.click(fold);
      pageFindings.push(...auditSettingsDomFindings({ roots: [table], entries }));
    }
    observeRendered(entries, observedRows, observedParts);
    audits.push({
      section: sectionId,
      scenario,
      findings: withoutBaselineControls(section, pageFindings),
    });
    const withStates = (
      more: Readonly<Record<string, readonly string[]>> = {},
      left: Readonly<Record<string, readonly string[]>> = {},
    ) => {
      const merged = new Map(drivenStates);
      for (const [id, driven] of Object.entries(more)) {
        merged.set(id, new Set([...(merged.get(id) ?? []), ...driven]));
      }
      for (const [id, ended] of Object.entries(left)) {
        merged.set(
          id,
          new Set([...(merged.get(id) ?? [])].filter((state) => !ended.includes(state))),
        );
      }
      return merged;
    };
    for (const action of actions) {
      // oxlint-disable-next-line no-await-in-loop -- each action from where the last one left
      await action.prepare?.();
      const origins = action.origin ? [provenOverlayOrigin(action.origin)] : [];
      // oxlint-disable-next-line no-await-in-loop -- one portal open at a time
      const opened = await openAction(`${where} › ${action.name}`, action);
      const snapshots = [{ name: action.name, states: action.states }];
      for (let index = 0; index <= (action.steps?.length ?? 0); index++) {
        const step = index === 0 ? undefined : action.steps![index - 1]!;
        if (step) {
          // oxlint-disable-next-line no-await-in-loop -- each step after the one before
          await step.run();
          // oxlint-disable-next-line no-await-in-loop -- its own witness
          await witnessed(step.witness).catch((error: unknown) => {
            throw new Error(`${where} › ${action.name} › ${step.name} never showed it`, {
              cause: error,
            });
          });
          snapshots.push({ name: `${action.name} › ${step.name}`, states: step.states });
        }
        const snapshot = snapshots[snapshots.length - 1]!;
        const findings = withoutBaselineControls(
          section,
          auditOpenedPortals({
            roots: [document.body],
            opened,
            entries,
            expected,
            drivenStates: withStates(snapshot.states, action.leaves),
            origins,
          }),
        );
        audits.push({ section: sectionId, scenario: `${scenario} › ${snapshot.name}`, findings });
        observeRendered(entries, observedRows, observedParts);
      }
      // oxlint-disable-next-line no-await-in-loop -- closed before the next opens
      await closeAction(opened);
    }
    for (const inline of inlineActions) {
      const inlineWhere = `${where} › ${inline.name}`;
      // oxlint-disable-next-line no-await-in-loop -- one inline action at a time
      await inline.open();
      // oxlint-disable-next-line no-await-in-loop -- its witness, then the page settles
      await witnessed(inline.witness).catch((error: unknown) => {
        throw new Error(`${inlineWhere} never showed ${JSON.stringify(inline.witness)}`, {
          cause: error,
        });
      });
      // oxlint-disable-next-line no-await-in-loop -- every request it started
      await waitUntilSettled({ client, routes });
      // Its own snapshot of the whole page: nothing in it may be unowned or wrong.
      problems.push(
        ...wholePageProblems({
          where: inlineWhere,
          catalog,
          entries,
          hides,
          drivenStates: withStates(inline.states),
        }),
      );
      observeRendered(entries, observedRows, observedParts);
      // oxlint-disable-next-line no-await-in-loop -- closed before the next opens
      await inline.close();
      // oxlint-disable-next-line no-await-in-loop -- and gone
      await waitFor(() => expect(() => witnessedNow(inline.witness)).toThrow());
    }
    for (const request of new Set(routes.unmatched)) {
      problems.push(`${where}: no test route answers ${request}`);
    }
  }
}

// Agents is audited on its own, for its detail journeys; the findings and coverage are
// still checked over every section together, once both have run.
const ALL_AUDITS: ScenarioAudits = {
  audits: [],
  problems: [],
  observedRows: new Set(),
  observedParts: new Set(),
};

/**
 * What this audit leaves out, and why. A section or entry here is neither audited nor checked
 * for coverage; putting one back is a deliberate change to this list.
 */
const LEFT_OUT_SECTIONS: Partial<Record<SettingsSectionId, string>> = {
  sharing:
    "The scope radios' help buttons, About Managed hosts only and About All sessions, have no owner: no rule owns a choice's help button, and the source guard doesn't read the label component that draws it.",
  policies:
    'Its list\'s heading reads "Global Policies", not its catalog name, and the add dialog\'s parameter help buttons have no owner: a multi-select\'s field is named "Parameter values: …", which no rule matches.',
  import:
    'The mode row\'s visible label is "Import", not its catalog name "What to import", and the run button shares "Import".',
  cli: "Its row needs the desktop shell's CLI bridge.",
  updates: "Its rows need the desktop shell's update bridge.",
  "cold-archive": "Dedicated cold-archive browser reached from Admin settings.",
  system: "Its usage-telemetry setting has no catalog row yet.",
  "admin-view": ADMIN_VIEW_NOT_LOADED,
  "api-keys": "Its key list has no catalog rows yet.",
  instructions: "The startup prompts page has no catalog rows yet.",
  "model-providers": "The model providers split view has no catalog rows yet.",
  browser: "Its only row, Open links in app, needs the desktop shell's browser bridge.",
};
/**
 * The fix dialog's parts, and the buttons that open it on the harness rows, aren't checked for
 * coverage: this audit doesn't open the dialog yet.
 */
const FIX_DIALOG_OPENERS = ["setUp", "fixAction", "credentialAction"];
const FIX_DIALOG_LEFT_OUT = new Set([...Object.keys(FIX_DIALOG_PARTS), ...FIX_DIALOG_OPENERS]);
/** Parts from MDL-001/STG-001 whose conditional panels/editors aren't opened by scenarios yet. */
const UNEXERCISED_AGENT_PARTS = new Set([
  "refreshCellCatalog",
  "legacyDrafts",
  "overrideView",
  "overrideRefresh",
  "overrideSelectAll",
  "overridePreview",
  "overrideCancel",
  "overrideClear",
  "overrideSelect",
  "overrideReplacement",
  "overrideReplace",
  "contextInheritedToggle",
  "refreshModel",
]);
const UNEXERCISED_GENERAL_PARTS: Readonly<Record<string, ReadonlySet<string>>> = {
  "context-usage": new Set(["refreshModelCatalog"]),
  "session-choice": new Set(["refreshModel"]),
  "standing-approval-defaults": new Set(["removeCustom"]),
};
/** An entry as coverage sees it: rows without dialog/conditional parts no scenario opens yet. */
function auditedParts(entry: SettingsEntry): SettingsEntry {
  if (!entry.parts) return entry;
  if (entry.section === "agents") {
    return {
      ...entry,
      parts: Object.fromEntries(
        Object.entries(entry.parts).filter(
          ([part]) => !FIX_DIALOG_LEFT_OUT.has(part) && !UNEXERCISED_AGENT_PARTS.has(part),
        ),
      ),
    };
  }
  const excluded = UNEXERCISED_GENERAL_PARTS[entry.id];
  if (!excluded) return entry;
  return {
    ...entry,
    parts: Object.fromEntries(Object.entries(entry.parts).filter(([part]) => !excluded.has(part))),
  };
}

const LEFT_OUT_ENTRIES: Readonly<Record<string, string>> = {
  ...Object.fromEntries(
    SECTION_CATALOGS.agents
      .filter((entry) => entry.id.startsWith("custom-agent-detail"))
      .map((entry) => [
        entry.id,
        "Its row is named by its form's accessible name, not by text in the row.",
      ]),
  ),
  ...Object.fromEntries(
    [
      "open-links-in-app",
      "global-shortcut",
      "floating-composer-shortcut",
      "widen-window-for-right-sidebar",
      "browser-agent-tools",
    ].map((id) => [id, DESKTOP_ONLY]),
  ),
  "admin-view": ADMIN_VIEW_NOT_LOADED,
  "project-kanban-board": PROJECT_KANBAN_OFF,
  "proactive-agent": PROACTIVE_AGENT_OFF,
  "task-board-attention": TASK_BOARD_ATTENTION_OFF,
  "test-run-notices": TASK_BOARD_NOTICES_OFF,
  // A page with tabs keeps its tab list above its rows, and its MCP list and Credential card in
  // tabs, so none of its rows is audited yet.
  ...Object.fromEntries(
    NATIVE_HARNESS_IDS.filter(isInventoryPageHarness)
      .flatMap(pageRowIds)
      .map((id) => [id, "Its tab list sits above its rows, so its page isn't audited yet."]),
  ),
};

describe("every Settings section, rendered by the real page", () => {
  it("answers to the catalog in audited sections outside Agents and Shortcuts", async () => {
    const own = { ...ALL_AUDITS, problems: [] as string[] };
    await auditScenarios(
      SCENARIOS.filter(
        (scenario) =>
          scenario.section !== "harnesses" &&
          scenario.section !== "custom-agents" &&
          scenario.section !== "shortcuts",
      ),
      own,
    );
    ALL_AUDITS.problems.push(...own.problems);
    expect(own.problems).toEqual([]);
  }, 300_000);

  it("answers to the catalog on the Shortcuts page", async () => {
    const own = { ...ALL_AUDITS, problems: [] as string[] };
    await auditScenarios(
      SCENARIOS.filter((scenario) => scenario.section === "shortcuts"),
      own,
    );
    ALL_AUDITS.problems.push(...own.problems);
    expect(own.problems).toEqual([]);
  }, 300_000);

  it("answers to the catalog on the Agents overview and detail pages", async () => {
    const own = { ...ALL_AUDITS, problems: [] as string[] };
    await auditScenarios(
      SCENARIOS.filter(
        (scenario) => scenario.section === "harnesses" || scenario.section === "custom-agents",
      ),
      own,
    );
    ALL_AUDITS.problems.push(...own.problems);
    expect(own.problems).toEqual([]);
  }, 300_000);

  it("owns the controls inside the session choice editor", async () => {
    resetScenario();
    const routes = settingsRouteTable([
      ...ROUTES,
      {
        url: "/v1/me/session-choice",
        body: {
          revision: "limits",
          capabilities: { documentVersions: [1, 2], limitRules: true, effectiveLimits: true },
          settings: {
            ...EMPTY_CHOICE,
            schemaVersion: 2,
            presets: [{ id: "audit-preset", name: "Audit preset", links: [{ agent: "" }] }],
            limitRules: [
              {
                id: "audit-group",
                members: [{ agent: "" }],
                maxRunning: 2,
                reserve: { pct: 10 },
              },
            ],
          },
        },
      },
      {
        url: "/v1/me/session-choice/meters?host_id=host_1",
        body: { meters: [], running: {}, floors: {} },
      },
      hostsRoute([
        harnessHost(),
        ...Array.from({ length: 5 }, (_, index) =>
          harnessHost({ host_id: `host_${index + 2}`, name: `Machine ${index + 2}` }),
        ),
      ]),
      { url: "/v1/me/usage/lines?running=1", body: { tiles: {} } },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    renderSettingsPage("/settings/general#session-choice");
    await userEvent.click(await screen.findByRole("button", { name: "Audit preset" }));
    await userEvent.click(screen.getByRole("button", { name: /^Rule 1 · Group cap/ }));
    const row = document.querySelector(rowSelector(SESSION_CHOICE_ENTRY.id))!;
    const editor = within(row as HTMLElement);
    const entries = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));
    const choiceEntries = new Map([[SESSION_CHOICE_ENTRY.id, SESSION_CHOICE_ENTRY]]);
    const editing = [
      "session choice open",
      "editing a link",
      "editing a group",
      "editing a limit scope",
    ];
    function auditEditor(...states: string[]) {
      // The broad General snapshots keep their existing closed editor. Here the declared
      // parts must each render in the right row and state alongside the legacy controls.
      const findings = auditSettingsDomFindings({
        roots: [row.parentElement!],
        entries,
        expected: [SESSION_CHOICE_ENTRY],
        drivenStates: new Map([[SESSION_CHOICE_ENTRY.id, new Set([...editing, ...states])]]),
      });
      expect(
        findings.filter(
          (finding) =>
            finding.kind === "problem" &&
            (finding.element
              ? row.contains(finding.element)
              : finding.message.includes(SESSION_CHOICE_ENTRY.id)),
        ),
      ).toEqual([]);
      observeRendered(choiceEntries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
    }
    auditEditor("group has reserve fields");
    await userEvent.click(editor.getByRole("button", { name: "Clear reserve fields" }));
    await userEvent.click(editor.getByRole("button", { name: "+ Add member" }));
    auditEditor("group has several members", "agent with harness");
    const host = editor.getByRole("combobox", { name: "Member 1 host" });
    expect(host).toHaveAttribute("data-settings-control", "session-choice:scopeHost");
    await userEvent.click(host);
    const option = await screen.findByRole("option", { name: "All hosts" });
    expect(option).toHaveAttribute("data-settings-runtime-choice", "session-choice:scopeHost");
    expect(option.closest("[data-settings-overlay-owner]")).toHaveAttribute(
      "data-settings-overlay-owner",
      "session-choice:scopeHost",
    );
  }, 90_000);

  it("owns the controls inside the MCP service editor and OAuth token details", async () => {
    resetScenario();
    const docsAdmin = {
      ...adminService("docs", "Docs", "api_key", "settings"),
      tool_mode: "fixed",
    };
    const autoAdmin = {
      ...adminService("auto_svc", "Auto", "api_key", "settings"),
      tools: [],
      tool_mode: "automatic",
    };
    const linearAdmin = {
      ...adminService("linear", "Linear", "oauth", "settings"),
      oauth: {
        ...adminService("linear", "Linear", "oauth", "settings").oauth!,
        scopes: ["read"],
      },
      tools: ["list_issues"],
      tool_mode: "fixed",
    };
    const routes = settingsRouteTable([
      ...ROUTES,
      {
        url: "/v1/mcp-registry/services?limit=20",
        body: {
          data: [
            { ...service("docs", "Docs", "api_key", true), tools: ["search"] },
            {
              ...service("auto_svc", "Auto", "api_key", true),
              tools: [],
              tool_mode: "automatic",
            },
            {
              ...service("linear", "Linear", "oauth", true),
              tools: ["list_issues"],
              oauth_status: "active",
              expires_at: 1_800_000_000,
            },
          ],
          next_cursor: null,
        },
      },
      {
        url: "/v1/mcp-registry/admin/services",
        body: {
          services: [docsAdmin, autoAdmin, linearAdmin],
          capabilities: ADMIN_MCP_CAPABILITIES,
        },
      },
      {
        method: "POST",
        url: "/v1/mcp-registry/admin/services/test",
        body: { tools: ["search", "fetch"] },
      },
      {
        method: "POST",
        url: "/v1/mcp-registry/admin/oauth/discover",
        body: {
          authorize_url: "https://auth.example.test/authorize",
          token_url: "https://auth.example.test/token",
          registration_url: null,
          scopes_supported: ["read", "offline_access"],
          resource: null,
          supports_dynamic_registration: false,
        },
      },
      {
        method: "PUT",
        url: "/v1/mcp-registry/admin/services/docs",
        status: 409,
        body: { detail: { field_errors: { tools: "Saved elsewhere." } } },
      },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    renderSettingsPage("/settings/mcp");
    const tokenSummary = await screen.findByText("Token details");
    expect(tokenSummary).toHaveAttribute("data-settings-row-action", "tokenDetails");
    expect(tokenSummary.closest("[data-settings-region]")).toHaveAttribute(
      "data-settings-region",
      "mcp-services:services",
    );

    const row = document.querySelector(rowSelector(MCP_SERVICES_ENTRY.id))!;
    const entries = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));
    const mcpEntries = new Map([[MCP_SERVICES_ENTRY.id, MCP_SERVICES_ENTRY]]);
    const pageFindings = auditSettingsDomFindings({
      roots: [row.parentElement!],
      entries,
      expected: [MCP_SERVICES_ENTRY],
      drivenStates: new Map([[MCP_SERVICES_ENTRY.id, new Set(["admin"])]]),
    });
    expect(withoutBaselineControls("mcp", pageFindings)).toEqual([]);
    observeRendered(mcpEntries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);

    const origin = provenOverlayOrigin("mcp-services:add");
    const MCP_FORM_SITE = "src/components/McpServiceForm.tsx › McpServiceForm";
    const MCP_FORM_BASELINE: Readonly<Record<string, string>> = {
      "button › Replace": `${MCP_FORM_SITE} › Button`,
      "button › Clear": `${MCP_FORM_SITE} › Button`,
      "button › Keep saved": `${MCP_FORM_SITE} › Button`,
      "button › Cancel": `${MCP_FORM_SITE} › Button`,
      "button › Discover OAuth": `${MCP_FORM_SITE} › Button`,
      "button › Test connection": `${MCP_FORM_SITE} › Button`,
      "button › Add": `${MCP_FORM_SITE} › Button`,
      "button[role=switch] › Dynamic client": `${MCP_FORM_SITE} › Switch`,
      "button[role=switch] › On for new sessions": `${MCP_FORM_SITE} › Switch`,
      "input › Name": `${MCP_FORM_SITE} › Input`,
      "input › ID": `${MCP_FORM_SITE} › Input`,
      "input › Description": `${MCP_FORM_SITE} › Input`,
      "input › URL": `${MCP_FORM_SITE} › Input`,
      "input › Header": `${MCP_FORM_SITE} › Input`,
      "input › Key / token": `${MCP_FORM_SITE} › Input`,
      "input › Authorize URL": `${MCP_FORM_SITE} › Input`,
      "input › Token URL": `${MCP_FORM_SITE} › Input`,
      "input › Scopes": `${MCP_FORM_SITE} › Input`,
      "input › Client ID": `${MCP_FORM_SITE} › Input`,
      "input › Client secret": `${MCP_FORM_SITE} › Input`,
      "input › Token name": `${MCP_FORM_SITE} › Input`,
      "input › Add tool names manually": `${MCP_FORM_SITE} › Input`,
      "input › Timeout": `${MCP_FORM_SITE} › Input`,
    };
    const MCP_FORM_MAP_SITES: readonly {
      readonly match: (tag: string, role: string | null, element: Element) => boolean;
      readonly labels: ReadonlySet<string>;
      readonly site: string;
    }[] = [
      {
        match: (tag, role) => tag === "button" && role === null,
        labels: new Set(["None", "API key / token", "OAuth", "Server env"]),
        site: `${MCP_FORM_SITE} › button`,
      },
      {
        match: (tag, role) => tag === "button" && role === null,
        labels: new Set(["Bearer", "Raw"]),
        site: `${MCP_FORM_SITE} › button`,
      },
      {
        match: (tag, _role, element) =>
          tag === "input" && element.getAttribute("type") === "checkbox",
        labels: new Set(["search", "fetch", "list_issues"]),
        site: `${MCP_FORM_SITE} › input`,
      },
    ];
    function withoutMcpFormBaselineControls(
      findings: readonly SettingsDomFinding[],
    ): SettingsDomFinding[] {
      const used = new Map<string, number>();
      const seenLabelsBySite = new Map<number, Set<string>>();
      return findings.filter((finding) => {
        const { element } = finding;
        if (finding.kind !== "unowned" || element === undefined) return true;
        const tag = element.tagName.toLowerCase();
        const role = element.getAttribute("role");
        const name = accessibleName(element);
        const mapIndex = MCP_FORM_MAP_SITES.findIndex(
          (entry) => entry.match(tag, role, element) && entry.labels.has(name),
        );
        if (mapIndex !== -1) {
          const site = MCP_FORM_MAP_SITES[mapIndex]!.site;
          let seen = seenLabelsBySite.get(mapIndex);
          if (seen === undefined) {
            seen = new Set<string>();
            seenLabelsBySite.set(mapIndex, seen);
            used.set(site, (used.get(site) ?? 0) + 1);
          }
          if (seen.has(name)) return true;
          seen.add(name);
          return (used.get(site) ?? 0) > (UNOWNED_CONTROLS[site]?.count ?? 0);
        }
        const lookup = `${tag}${role ? `[role=${role}]` : ""} › ${name}`;
        const baseline = MCP_FORM_BASELINE[lookup];
        if (baseline === undefined) return true;
        const count = (used.get(baseline) ?? 0) + 1;
        used.set(baseline, count);
        return count > (UNOWNED_CONTROLS[baseline]?.count ?? 0);
      });
    }
    const bearerBtn = () => {
      const button = document.createElement("button");
      button.textContent = "Bearer";
      return button;
    };
    const searchCheckbox = () => {
      const input = document.createElement("input");
      input.type = "checkbox";
      input.setAttribute("aria-label", "search");
      return input;
    };
    const dupFindings: SettingsDomFinding[] = [
      { kind: "unowned", element: bearerBtn(), message: "bearer 1" },
      { kind: "unowned", element: bearerBtn(), message: "bearer 2" },
      { kind: "unowned", element: searchCheckbox(), message: "search 1" },
      { kind: "unowned", element: searchCheckbox(), message: "search 2" },
    ];
    expect(withoutMcpFormBaselineControls(dupFindings).map((finding) => finding.message)).toEqual([
      "bearer 2",
      "search 2",
    ]);
    function auditMcpDialog(...states: string[]) {
      const dialog = screen.getByRole("dialog");
      const findings = auditOpenedPortals({
        roots: [document.body],
        opened: [dialog],
        entries,
        expected: [MCP_SERVICES_ENTRY],
        drivenStates: new Map([[MCP_SERVICES_ENTRY.id, new Set(["admin", ...states])]]),
        origins: [origin],
      });
      expect(withoutMcpFormBaselineControls(findings)).toEqual([]);
      observeRendered(mcpEntries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
    }

    // 1. Add mode: pasteCommand, applyCommand, toolAuto, toolFixed
    await userEvent.click(rowButton(MCP_SERVICES_ENTRY.id, "Add service"));
    const addDialog = within(await screen.findByRole("dialog"));
    expect(addDialog.getByLabelText("Paste install command")).toHaveAttribute(
      "data-settings-control",
      "mcp-services:pasteCommand",
    );
    expect(addDialog.getByRole("button", { name: "Fill fields" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:applyCommand",
    );
    expect(addDialog.getByRole("button", { name: "Automatic" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:toolAuto",
    );
    expect(addDialog.getByRole("button", { name: "Fixed list" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:toolFixed",
    );
    auditMcpDialog("adding service");
    await userEvent.click(addDialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // 2. Edit fixed service: tool search/batch, confirm automatic, restore, url changed, 409 reload
    await userEvent.click(serviceCard("Docs", "Edit"));
    const docsDialog = within(await screen.findByRole("dialog"));
    expect(docsDialog.getByRole("searchbox", { name: "Find tools" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:toolSearch",
    );
    expect(docsDialog.getByRole("button", { name: "Select matches" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:selectToolMatches",
    );
    expect(docsDialog.getByRole("button", { name: "Clear matches" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:clearToolMatches",
    );
    auditMcpDialog("tools listed");

    await userEvent.click(docsDialog.getByRole("button", { name: "Test connection" }));
    await docsDialog.findByRole("checkbox", { name: "fetch" });
    await userEvent.click(docsDialog.getByRole("button", { name: "Automatic" }));
    expect(docsDialog.getByRole("button", { name: "Enable automatic selection" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:enableAutomaticTools",
    );
    expect(docsDialog.getByRole("button", { name: "Keep fixed list" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:keepFixedTools",
    );
    auditMcpDialog("confirming automatic", "tools listed");

    await userEvent.click(docsDialog.getByRole("button", { name: "Keep fixed list" }));
    await userEvent.click(docsDialog.getByRole("button", { name: "Clear matches" }));
    expect(docsDialog.getByRole("button", { name: "Restore selection" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:restoreToolSelection",
    );
    auditMcpDialog("tools listed", "tools modified");

    await userEvent.click(docsDialog.getByRole("button", { name: "Restore selection" }));
    expect(docsDialog.queryByRole("button", { name: "Restore selection" })).toBeNull();
    auditMcpDialog("tools listed");

    const urlInput = docsDialog.getByLabelText("URL");
    fireEvent.change(urlInput, { target: { value: "https://docs-new.example.test/mcp" } });
    expect(
      docsDialog.getByRole("checkbox", { name: "Apply this selection to the new URL" }),
    ).toHaveAttribute("data-settings-control", "mcp-services:confirmToolsForNewUrl");
    auditMcpDialog("url changed", "tools modified");

    fireEvent.change(urlInput, { target: { value: "https://docs.example.test/mcp" } });
    await userEvent.click(docsDialog.getByRole("button", { name: "Save changes" }));
    const reloadButton = await docsDialog.findByRole("button", { name: "Reload saved settings" });
    expect(reloadButton).toHaveAttribute(
      "data-settings-control",
      "mcp-services:reloadSavedSettings",
    );
    auditMcpDialog("save conflict", "tools listed");
    const adminGetsBefore = routes
      .answered()
      .filter((entry) => entry === "GET /v1/mcp-registry/admin/services").length;
    await userEvent.click(reloadButton);
    await waitFor(() =>
      expect(
        routes.answered().filter((entry) => entry === "GET /v1/mcp-registry/admin/services").length,
      ).toBeGreaterThan(adminGetsBefore),
    );
    await userEvent.click(docsDialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // 3. Edit automatic service: disable all tools button
    await userEvent.click(serviceCard("Auto", "Edit"));
    const autoDialog = within(await screen.findByRole("dialog"));
    expect(autoDialog.getByRole("button", { name: "Disable all tools" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:disableAllTools",
    );
    auditMcpDialog("editing automatic");
    await userEvent.click(autoDialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // 4. Edit OAuth service: scopes region Radix Checkbox, restoreOAuthScopes, restoreOAuthConnection
    await userEvent.click(serviceCard("Linear", "Edit"));
    const oauthDialog = within(await screen.findByRole("dialog"));
    await userEvent.click(oauthDialog.getByRole("button", { name: "Discover OAuth" }));
    const offline = await oauthDialog.findByRole("checkbox", { name: "offline_access" });
    expect(offline).not.toBeChecked();
    expect(offline).toHaveAttribute("data-settings-row-action", "select");
    expect(offline).toHaveAttribute("aria-describedby", "mcp-offline-hint");
    expect(offline.closest("[data-settings-region-row]")).not.toBeNull();
    expect(offline.closest("[data-settings-region]")).toHaveAttribute(
      "data-settings-region",
      "mcp-services:scopes",
    );

    await userEvent.click(offline);
    expect(oauthDialog.getByRole("button", { name: "Restore scopes" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:restoreOAuthScopes",
    );
    auditMcpDialog("oauth scopes changed", "tools listed");

    await userEvent.click(oauthDialog.getByRole("button", { name: "Restore scopes" }));
    expect(oauthDialog.getByLabelText("Scopes")).toHaveValue("read");
    expect(oauthDialog.queryByRole("button", { name: "Restore scopes" })).toBeNull();

    fireEvent.change(oauthDialog.getByLabelText("Authorize URL"), {
      target: { value: "https://auth-new.example.test/authorize" },
    });
    expect(oauthDialog.getByRole("button", { name: "Restore connection" })).toHaveAttribute(
      "data-settings-control",
      "mcp-services:restoreOAuthConnection",
    );
    auditMcpDialog("oauth connection changed", "tools listed");

    await userEvent.click(oauthDialog.getByRole("button", { name: "Restore connection" }));
    expect(oauthDialog.getByLabelText("Authorize URL")).toHaveValue(
      "https://auth.example.test/authorize",
    );
    await userEvent.click(oauthDialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(routes.unmatched).toEqual([]);

    const assertEditFocus = async (part: "restoreOAuthScopes" | "restoreOAuthConnection") => {
      cleanup();
      renderSettingsPage(`/settings/mcp#${MCP_SERVICES_ENTRY.id}:${part}`);
      await screen.findByText("Token details");
      await waitFor(() => {
        expect(document.activeElement).toHaveAttribute("data-settings-row-action", "edit");
      });
    };
    await assertEditFocus("restoreOAuthScopes");
    await assertEditFocus("restoreOAuthConnection");
    let releaseAdminInventory!: () => void;
    const adminInventoryGate = new Promise<void>((resolve) => {
      releaseAdminInventory = resolve;
    });
    const baseFetch = routes.fetch;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (
        url.includes("/v1/mcp-registry/admin/services") &&
        (!init?.method || init.method === "GET")
      ) {
        await adminInventoryGate;
      }
      return baseFetch(input, init);
    });
    cleanup();
    renderSettingsPage(`/settings/mcp#${MCP_SERVICES_ENTRY.id}:reloadSavedSettings`);
    const addServiceButton = await screen.findByRole("button", { name: "Add service" });
    await act(async () => {
      await Promise.resolve();
    });
    expect(document.activeElement).not.toBe(addServiceButton);
    await act(async () => {
      releaseAdminInventory();
    });
    await waitFor(() => {
      expect(document.activeElement).toHaveAttribute("data-settings-row-action", "edit");
    });
    expect(routes.unmatched).toEqual([]);
  }, 90_000);

  it("reveals the sub-agent opening setting inside the Child sessions disclosure", async () => {
    resetScenario();
    const routes = settingsRouteTable([
      ...ROUTES,
      { url: "/v1/child-checkin/defaults", body: { instructions: "Check on the child." } },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    const entry = OPEN_SUBAGENTS_IN_PANEL_ENTRY;
    renderSettingsPage(`/settings/${entry.section}#${entry.id}`);
    const toggle = await screen.findByRole("switch", { name: entry.label });
    expect(toggle).toHaveAttribute("data-settings-control", `${entry.id}:`);
    const row = toggle.closest(rowSelector(entry.id));
    expect(row).not.toBeNull();
    const entries = new Map([[entry.id, entry]]);
    expect(auditSettingsDomFindings({ roots: [row!], entries })).toEqual([]);
    observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
  });

  it("reveals the quota recovery settings inside the Child sessions disclosure", async () => {
    resetScenario();
    const routes = settingsRouteTable([
      ...ROUTES,
      { url: "/v1/child-checkin/defaults", body: { instructions: "Check on the child." } },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    const entry = QUOTA_RECOVERY_ENTRY;
    renderSettingsPage(`/settings/${entry.section}#${entry.id}`);
    const toggle = await screen.findByRole("switch", { name: entry.parts.report });
    expect(toggle).toHaveAttribute("data-settings-control", `${entry.id}:report`);
    const row = toggle.closest(rowSelector(entry.id));
    expect(row).not.toBeNull();
    expect(
      within(row as HTMLElement).getByRole("textbox", { name: entry.parts.maxWait }),
    ).toHaveAttribute("data-settings-control", `${entry.id}:maxWait`);
    expect(
      within(row as HTMLElement).getByRole("button", { name: entry.parts.save }),
    ).toHaveAttribute("data-settings-control", `${entry.id}:save`);
    const entries = new Map([[entry.id, entry]]);
    expect(auditSettingsDomFindings({ roots: [row!], entries })).toEqual([]);
    observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
  });

  it("reveals and audits the session peer reach settings inside Session collaboration", async () => {
    resetScenario();
    const routes = settingsRouteTable(ROUTES);
    vi.stubGlobal("fetch", routes.fetch);
    const patchFetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ detail: "rejected" }, { status: 422 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, patchFetcher, "alice");
    try {
      const entry = SESSION_PEER_REACH_ENTRY;
      const searchTargets = settingsSearchTargets(
        [entry],
        [{ id: "sessions", label: "Sessions" }],
        {
          globalShortcut: false,
          floatingComposerShortcut: false,
          widenWindowForRightSidebar: false,
          inAppBrowser: false,
          desktopAppHandoff: false,
          adminView: false,
          accountsEnabled: false,
          customAgentControls: false,
          archiveWorktreeCleanup: false,
          mcpServices: false,
          integrationProviders: { github: false, databricks: false },
          projectKanban: false,
          sessionTitleInstructions: false,
          floatingPanes: false,
          proactiveAgent: false,
          taskBoardAttention: false,
          workspaceTabs: false,
          blindCredentials: false,
          taskBoardTestNotices: false,
          sessionCollab: true,
        },
      );
      const match = searchSettings(entry.parts.crossTreeInitiator, searchTargets).find(
        (result) => result.target.key === `${entry.id}:crossTreeInitiator`,
      );
      expect(match).toBeDefined();
      const targetPath = settingsSearchPath(match!.target);
      expect(targetPath).toBe(`/settings/${entry.section}#${entry.id}:crossTreeInitiator`);
      let navigate!: NavigateFunction;
      renderSettingsPage(
        `/settings/${entry.section}`,
        {
          features: {
            ...SERVER_INFO.features,
            session_peer_reach: true,
            session_peer_reach_ready: true,
          },
        },
        false,
        undefined,
        (nextNavigate) => {
          navigate = nextNavigate;
        },
      );
      await act(async () => {
        navigate(targetPath);
      });
      const crossTreeSelect = await screen.findByRole("combobox", {
        name: entry.parts.crossTreeInitiator,
      });
      expect(crossTreeSelect).toHaveAttribute(
        "data-settings-control",
        `${entry.id}:crossTreeInitiator`,
      );
      await waitFor(() => expect(document.activeElement).toBe(crossTreeSelect));
      const summary = screen.getByText("Session collaboration", { selector: "summary" });
      await userEvent.click(summary);
      await waitFor(() =>
        expect(screen.queryByRole("combobox", { name: entry.parts.crossTreeInitiator })).toBeNull(),
      );
      await act(async () => {
        navigate(targetPath);
      });
      const reopenedCrossTree = await screen.findByRole("combobox", {
        name: entry.parts.crossTreeInitiator,
      });
      await waitFor(() => expect(document.activeElement).toBe(reopenedCrossTree));
      const childSelect = screen.getByRole("combobox", { name: entry.parts.childPeerReach });
      expect(childSelect).toHaveAttribute("data-settings-control", `${entry.id}:childPeerReach`);
      const row = childSelect.closest(rowSelector(entry.id));
      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).getByRole("combobox", { name: entry.parts.crossTreeInitiator }),
      ).toHaveAttribute("data-settings-control", `${entry.id}:crossTreeInitiator`);
      const restoreButton = within(row as HTMLElement).getByRole("button", {
        name: entry.parts.restoreDefault,
      });
      expect(restoreButton).toHaveAttribute("data-settings-control", `${entry.id}:restoreDefault`);
      const entries = new Map([[entry.id, entry]]);
      const relevantFindings = (findings: readonly SettingsDomFinding[]) =>
        findings.filter((finding) =>
          finding.element
            ? row!.contains(finding.element)
            : finding.message.includes(entry.id) || finding.kind === "problem",
        );
      expect(
        relevantFindings(
          auditSettingsDomFindings({
            roots: [row!.parentElement!],
            entries,
            expected: [entry],
          }),
        ),
      ).toEqual([]);
      await userEvent.click(restoreButton);
      const retryButton = await within(row as HTMLElement).findByRole("button", {
        name: entry.parts.retry,
      });
      expect(retryButton).toHaveAttribute("data-settings-control", `${entry.id}:retry`);
      expect(
        relevantFindings(
          auditSettingsDomFindings({
            roots: [row!.parentElement!],
            entries,
            expected: [entry],
            drivenStates: new Map([[entry.id, new Set(["save failed"])]]),
          }),
        ),
      ).toEqual([]);
      observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
    } finally {
      resetUserPreferencesSyncForTests();
    }
  });

  it.each([
    [PARENT_SESSIONS_ENTRY, "continuousChat", "switch"],
    [TASK_BOARD_ORGANIZER_ENTRY, "organizer", "link"],
  ] as const)("reveals and owns the control in $0.id", async (entry, part, role) => {
    resetScenario();
    vi.stubGlobal("fetch", settingsRouteTable(ROUTES).fetch);
    renderSettingsPage(`/settings/${entry.section}#${entry.id}:${part}`, {
      task_board_enabled: true,
      task_board_digest_contract: 1,
    });
    const control = await screen.findByRole(role, { name: (entry as SettingsEntry).parts![part] });
    expect(control).toHaveAttribute("data-settings-control", `${entry.id}:${part}`);
    expect(control.closest(rowSelector(entry.id))).not.toBeNull();
    const entries = new Map<string, SettingsEntry>([[entry.id, entry]]);
    expect(auditSettingsDomFindings({ roots: [control], entries })).toEqual([]);
    observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
  });

  it("owns the cold preview and full-text dialog in the archived conversation", async () => {
    resetScenario();
    const entry = ARCHIVE_TRANSCRIPT_ENTRY;
    const entries = new Map([[entry.id, entry]]);
    const body = "A long detail\n".repeat(30);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={{ ...SERVER_INFO, single_user: true }}>
          <MemoryRouter>
            <div data-settings-item={entry.id}>
              <ArchiveTranscriptViewer
                inSettings
                onBack={vi.fn()}
                conversation={{
                  ...ARCHIVED_PAGE.data[0],
                  object: "conversation",
                  storage_tier: "cold",
                }}
              />
              <SettingsOwner entry={entry} part="cardText">
                <CollapsibleCardBody copyText={body}>{body}</CollapsibleCardBody>
              </SettingsOwner>
            </div>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    for (const part of ["coldBack", "coldRestore", "coldOpen", "cardOpen"] as const) {
      expect(screen.getByRole("button", { name: entry.parts[part] })).toHaveAttribute(
        "data-settings-control",
        `${entry.id}:${part}`,
      );
    }
    expect(screen.getByTestId("card-body-scroller")).toHaveAttribute(
      "data-settings-control",
      `${entry.id}:cardText`,
    );
    expect(auditSettingsDomFindings({ roots: [document.body], entries })).toEqual([]);
    const origin = provenOverlayOrigin(`${entry.id}:cardOpen`);
    await userEvent.click(screen.getByTestId("card-body-expand"));
    expect(screen.getByTestId("card-body-dialog")).toHaveAttribute(
      "data-settings-overlay-owner",
      origin,
    );
    expect(
      auditSettingsDomFindings({ roots: [document.body], entries, origins: [origin] }),
    ).toEqual([]);
    observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
  });

  it.each([390, 1280])(
    "audits the archive list and selected transcript at %i px",
    async (width) => {
      resetScenario();
      const now = vi.spyOn(Date, "now").mockReturnValue(ARCHIVE_NOW);
      const measure = Element.prototype.getBoundingClientRect;
      const archiveSize = vi
        .spyOn(Element.prototype, "getBoundingClientRect")
        .mockImplementation(function (this: Element) {
          return this.getAttribute("data-testid") === "archive-library"
            ? new DOMRect(0, 0, width, 800)
            : measure.call(this);
        });
      try {
        const routes = settingsRouteTable(ROUTES);
        vi.stubGlobal("fetch", routes.fetch);
        const client = renderSettingsPage("/settings/archived");
        const archive = await screen.findByTestId("archive-library");
        const archivedSession = await within(archive).findByTestId("archived-open-session");
        await waitUntilSettled({ client, routes });
        const divider = ARCHIVE_LIST_DIVIDER_ENTRY;
        const transcript = ARCHIVE_TRANSCRIPT_ENTRY;
        const narrow = width === 390;
        expect(archive.querySelectorAll(rowSelector(divider.id))).toHaveLength(narrow ? 0 : 1);

        await userEvent.click(archivedSession);
        await within(archive).findByRole("searchbox", { name: transcript.parts.search });
        await waitUntilSettled({ client, routes });
        const entries = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));
        const findings = auditSettingsDomFindings({
          roots: [archive],
          entries,
          expected: narrow ? [transcript] : [transcript, divider],
        });
        expect(withoutBaselineControls("archived", findings)).toEqual([]);
        expect(routes.unmatched).toEqual([]);
        observeRendered(entries, ALL_AUDITS.observedRows, ALL_AUDITS.observedParts);
      } finally {
        archiveSize.mockRestore();
        now.mockRestore();
      }
    },
  );

  it("finds an owner for every control it renders, and shows every row and part somewhere", () => {
    const { audits, observedRows, observedParts } = ALL_AUDITS;
    const audited = SETTINGS_ENTRIES.filter(
      (entry) => !(entry.section in LEFT_OUT_SECTIONS) && !(entry.id in LEFT_OUT_ENTRIES),
    ).map(auditedParts);
    expect([
      ...domAuditProblems(audits),
      // Every row, and every part of it, renders in at least one scenario.
      ...settingsCoverageProblems(audited, observedRows, observedParts),
    ]).toEqual([]);
  });

  it("audits every section it doesn't leave out, and leaves out only what exists", () => {
    const sectionIds = Object.keys(SECTION_CATALOGS);
    const audited = sectionIds.filter((id) => !(id in LEFT_OUT_SECTIONS));
    expect(
      audited.filter((id) =>
        SCENARIOS.every(
          (scenario) =>
            scenario.section !== id &&
            !(
              id === "agents" &&
              (scenario.section === "custom-agents" || scenario.section === "harnesses")
            ),
        ),
      ),
    ).toEqual([]);
    expect(Object.keys(LEFT_OUT_SECTIONS).filter((id) => !sectionIds.includes(id))).toEqual([]);
    const ids = new Set(SETTINGS_ENTRIES.map((entry) => entry.id));
    expect(Object.keys(LEFT_OUT_ENTRIES).filter((id) => !ids.has(id))).toEqual([]);
  });
});
