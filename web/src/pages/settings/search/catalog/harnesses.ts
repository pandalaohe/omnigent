import {
  type InventoryHarness,
  INVENTORY_HARNESS_IDS,
  INVENTORY_HARNESSES,
} from "@/hooks/useHarnessInventory";
import { HARNESS_CREDENTIAL_COPY } from "@/lib/harnessSetup";
import { NATIVE_CODING_AGENTS } from "@/lib/nativeCodingAgents";

import type { CUSTOM_AGENT_DETAIL_ENTRY } from "./customAgents";
import { type SettingsEntry, settingsEntry, settingsEntryFamily } from "./types";

/** A harness the app knows, by its native id, such as `claude-native`. */
export type NativeHarnessId = (typeof NATIVE_CODING_AGENTS)[number]["harness"];

/** The registry's harnesses, in its own order. */
export const NATIVE_HARNESS_IDS: readonly NativeHarnessId[] = NATIVE_CODING_AGENTS.map(
  (spec) => spec.harness,
);

/** A harness's name as the registry gives it, such as "Claude Code". */
export const harnessName = (harness: NativeHarnessId): string =>
  NATIVE_CODING_AGENTS.find((spec) => spec.harness === harness)!.displayName;

// One line per harness, keyed by native id. The server's harness list carries no descriptions.
export const HARNESS_DESCRIPTIONS: Readonly<Record<NativeHarnessId, string>> = {
  "claude-native": "Anthropic’s agent for coding and development workflows.",
  "codex-native": "OpenAI’s coding agent for building features and fixing bugs.",
  "opencode-native": "An open-source coding agent for terminal, IDE, and desktop.",
  "cursor-native": "An AI editor with agents for navigating and editing code.",
  "pi-native": "A minimal, extensible terminal coding agent.",
  "devin-native": "Cognition’s autonomous coding agent.",
  "antigravity-native": "Google Antigravity’s agent platform for software development.",
  "kiro-native": "An agentic IDE for spec-driven development.",
  "qwen-native": "An open-source terminal coding agent powered by Qwen.",
  "goose-native": "An open-source local agent for coding and automation.",
  "kimi-native": "A terminal coding agent for editing code and running commands.",
  "hermes-native": "An agent that learns reusable skills from experience.",
};

/** The credential form's controls, shown in the fix dialog's credentials step. */
const CREDENTIAL_FORM_PARTS = {
  adoptCredential: "Use it for the detected credential",
  apiKey: "API key",
  saveKey: "Save API key",
  gatewayUrl: "Gateway base URL",
  gatewayKey: "Gateway API key",
  saveGateway: "Save gateway",
} as const;

/** The fix dialog's controls, by part. Each is shown inside the dialog that one of its openers opens. */
export const FIX_DIALOG_PARTS = {
  ...CREDENTIAL_FORM_PARTS,
  installAction: "Install",
  authenticate: "Authenticate",
  checkAgain: "Check again",
  retry: "Try again",
  credentialChoice: "Credential",
  useCredentialForm: "Use an API key or gateway URL instead",
  openSignIn: "Open sign-in page",
  copySignInLink: "Copy sign-in link",
  copyCode: "Copy one-time code",
  copyLoginCommand: "Copy login command",
  copyOmniSetup: "Copy omni setup",
  copyTmuxInstall: "Copy brew install tmux",
  switchConfirm: "Sign out and switch",
  accountHint: "Account to sign in with",
} as const;

/** The credential choice's two cards, named by their labels. */
const FIX_DIALOG_PART_CHOICES = {
  credentialChoice: Object.values(HARNESS_CREDENTIAL_COPY).map((copy) => copy.label),
};

/** The controls that open the fix dialog: a card's Set up, a page's fix, and the Credential card's action. */
export type FixOpener = "setUp" | "fixAction" | "credentialAction";

const FIX_DIALOG_ALTERNATIVES = {
  installAction: { update: "Update" },
  authenticate: { install: "Install", checking: "Checking…" },
  checkAgain: { checking: "Checking…" },
} as const;

/** The dialog's Cancel and Close only dismiss it, so they name it rather than being parts. */
const FIX_DIALOG_OVERLAY = { dialogActions: ["Cancel", "Close"], captured: true } as const;

/** Each fix dialog part is shown only inside the dialog `opener` opens. */
function fixDialogPresence<const Opener extends FixOpener>(opener: Opener) {
  return Object.fromEntries(
    Object.keys(FIX_DIALOG_PARTS).map((part) => [part, { overlay: opener }]),
  ) as { readonly [Part in keyof typeof FIX_DIALOG_PARTS]: { readonly overlay: Opener } };
}

/** The fix a harness page's setup warning offers, by its name's key: "Set up" unless one of these. */
export type HarnessFixActionName = "install" | "update" | "reconfigure" | "tmux";

/** The Credential card's button by key: "Reconfigure" unless one of these. */
export type HarnessCredentialActionName = "switch" | "signInAgain";

/** A harness's own page: the setup warning's fix, section tabs, and its title row. */
export type HarnessDetailEntry = SettingsEntry & {
  readonly id: `harness-${NativeHarnessId}-detail`;
  readonly parts: Readonly<Record<"back" | "fixAction" | "section", string>>;
  readonly nameAlternatives: {
    readonly fixAction: Readonly<Record<HarnessFixActionName, string>>;
  };
};

/** A harness page that lists its host's inventory, which also has the inventory tab list. */
export type InventoryHarnessDetailEntry = HarnessDetailEntry & {
  readonly parts: Readonly<Record<"back" | "fixAction" | "section" | "tab", string>>;
};

/** The outer section tabs of a harness detail page. */
export const HARNESS_SECTION_LABELS = {
  limits: "Defaults & limits",
  setup: "Machine setup",
  connections: "Prompt & connections",
} as const;

const HARNESS_SECTIONS = [
  HARNESS_SECTION_LABELS.limits,
  HARNESS_SECTION_LABELS.setup,
  HARNESS_SECTION_LABELS.connections,
] as const;

const MACHINE_SETUP_PARTS = {
  folderPath: "Copy path",
  changeFolder: "Change settings folder",
  refreshModels: "Refresh",
  connectModels: "Connect your own",
} as const;

const MACHINE_SETUP_PRESENCE = {
  folderPath: { states: ["settings folder loaded"] },
  changeFolder: { states: ["settings folder choosable"] },
  refreshModels: { states: ["model list shown"] },
  connectModels: { states: ["model list shown"] },
} as const;

const MACHINE_SETUP_REGIONS = {
  folderStatus: { rowActions: { retry: "Retry" } },
  modelGuide: { rowActions: { copy: "Copy rules" } },
  contextCells: { rowActions: { edit: { dataName: true } } },
  defaultsCells: { rowActions: { edit: { dataName: true } } },
  folderFields: {
    rowActions: {
      change: { dataName: true },
      undo: { dataName: true },
      save: "Save",
      cancel: "Cancel",
    },
    rowFields: { value: { before: "New " } },
  },
} as const;

/** A harness's Credential card, whose button signs in again or switches account. */
export type HarnessCredentialEntry = SettingsEntry & {
  readonly parts: Readonly<Record<"credentialAction", string>>;
  readonly nameAlternatives: {
    readonly credentialAction: Readonly<Record<HarnessCredentialActionName, string>>;
  };
};

function inventoryFamilyOf(harness: NativeHarnessId): InventoryHarness | undefined {
  return INVENTORY_HARNESSES.find((family) => INVENTORY_HARNESS_IDS[family] === harness);
}

/** A harness's plugin page, reached from its Plugins tab: its own Skills and MCPs tabs. */
export type HarnessPluginEntry = SettingsEntry & {
  readonly parts: Readonly<Record<"back" | "tab", string>>;
};

/** A harness's skill page, reached from its Skills tab or from a plugin: the skill's document. */
export type HarnessSkillEntry = SettingsEntry;

/** The entries of one inventory harness's pages; only the families with skill contents have `skill`. */
export interface InventoryPageEntries {
  readonly family: InventoryHarness;
  readonly harness: InventoryPageHarnessId;
  readonly plugin: HarnessPluginEntry;
  readonly skill?: HarnessSkillEntry;
  readonly mcp: SettingsEntry;
}

/**
 * The inventory a harness's page lists, with its entries. A harness without an inventory has
 * none of these pages.
 */
export function harnessInventoryPage(harness: NativeHarnessId): InventoryPageEntries | undefined {
  const family = inventoryFamilyOf(harness);
  if (family === undefined || !isInventoryPageHarness(harness)) return undefined;
  return {
    family,
    harness,
    plugin: HARNESS_PLUGIN_ENTRIES.entry(harness),
    skill: hasSkillPage(family) ? HARNESS_SKILL_ENTRIES.entry(harness) : undefined,
    mcp: MCP_SERVER_LIST_ENTRIES.entry(harness),
  };
}

/** The names of an inventory page's tabs, which the page shows as they are. */
export const INVENTORY_KIND_LABELS = {
  mcps: "MCP servers",
  skills: "Skills",
  plugins: "Plugins",
} as const;

/** Between a tab's name and its count, such as "Skills · 2". */
export const INVENTORY_COUNT_SEPARATOR = " · ";

const INVENTORY_KINDS = [
  INVENTORY_KIND_LABELS.mcps,
  INVENTORY_KIND_LABELS.skills,
  INVENTORY_KIND_LABELS.plugins,
] as const;
// A list whose rows each open a page, named by the row's own data, so none of it is searchable.
const OPENS_BY_NAME = { rowActions: { open: { dataName: true } } } as const;

/** The families whose skills open a page of their own, which also show their contents. */
export const SKILL_PAGE_FAMILIES = [
  "claude",
  "codex",
  "cursor",
] as const satisfies readonly InventoryHarness[];

function hasSkillPage(family: InventoryHarness): boolean {
  return (SKILL_PAGE_FAMILIES as readonly InventoryHarness[]).includes(family);
}

/** The skill-page harnesses by native id, which their skill entries are built for. */
export const SKILL_PAGE_HARNESSES = [
  "claude-native",
  "codex-native",
  "cursor-native",
] as const satisfies readonly NativeHarnessId[];

export type SkillPageHarnessId = (typeof SKILL_PAGE_HARNESSES)[number];

export function isSkillPageHarness(harness: string): harness is SkillPageHarnessId {
  return (SKILL_PAGE_HARNESSES as readonly string[]).includes(harness);
}

/** The harnesses whose page lists their inventory, by native id; their entries are built for these. */
export const INVENTORY_PAGE_HARNESSES = [
  "claude-native",
  "codex-native",
  "cursor-native",
  "pi-native",
] as const satisfies readonly NativeHarnessId[];

export type InventoryPageHarnessId = (typeof INVENTORY_PAGE_HARNESSES)[number];

/** An MCP server list's entry, whose switch is its `enabled` part; only Claude's and Codex's lists have one. */
export type McpServerListEntry = SettingsEntry & {
  readonly parts: Readonly<Record<"enabled", string>>;
};

export function isInventoryPageHarness(harness: string): harness is InventoryPageHarnessId {
  return (INVENTORY_PAGE_HARNESSES as readonly string[]).includes(harness);
}

/**
 * Each harness's own page, named by its title. Its setup warning's button is "Set up", or, by
 * what the host needs, Install, Update, Reconfigure or Set up tmux. Outer section tabs organize
 * Defaults & limits, Machine setup, and Prompt & connections; harnesses with host inventory also
 * expose the inner MCP servers / Skills / Plugins tab list inside Prompt & connections.
 */
export const HARNESS_DETAIL_ENTRIES = settingsEntryFamily({
  key: "harness-details",
  members: NATIVE_HARNESS_IDS,
  build: (harness): HarnessDetailEntry => {
    const name = harnessName(harness);
    const hasInventory = inventoryFamilyOf(harness) !== undefined;
    const page = {
      id: `harness-${harness}-detail` as const,
      section: "agents" as const,
      harness,
      label: name,
      description: hasInventory
        ? `${name} on a machine: its MCP servers, skills and plugins, and its setup.`
        : `${name} on a machine, and how to set it up.`,
      keywords: ["harness", "agent", "setup"],
      parts: {
        back: "Back to Agents",
        fixAction: "Set up",
        section: `${name} sections`,
        defaultsMatrix: "Defaults per host",
        contextMatrix: "Context limits",
        contextComputer: "Computer",
        contextInheritedToggle: "Inherited model limits",
        refreshModel: "Refresh models",
        ...MACHINE_SETUP_PARTS,
        ...FIX_DIALOG_PARTS,
      },
      partChoices: { ...FIX_DIALOG_PART_CHOICES, section: [...HARNESS_SECTIONS] },
      nameAlternatives: {
        folderPath: {
          finder: "Open in Finder",
          explorer: "Open in File Explorer",
          fileManager: "Open in file manager",
        },
        fixAction: {
          install: "Install",
          update: "Update",
          reconfigure: "Reconfigure",
          tmux: "Set up tmux",
        },
        ...FIX_DIALOG_ALTERNATIVES,
      },
      presence: {
        fixAction: { states: ["needs setup"] },
        defaultsMatrix: { states: ["configured host"] },
        contextComputer: { states: ["multiple computers"] },
        contextInheritedToggle: { states: ["has inherited models"] },
        refreshModel: { states: ["refreshable host model"] },
        ...MACHINE_SETUP_PRESENCE,
        ...fixDialogPresence("fixAction"),
      },
      regions: MACHINE_SETUP_REGIONS,
      overlays: {
        fixAction: FIX_DIALOG_OVERLAY,
        connectModels: { captured: true as const },
        contextComputer: { runtimeChoices: {} },
      },
    };
    if (!hasInventory) return settingsEntry(page);
    return settingsEntry({
      ...page,
      parts: { ...page.parts, tab: `${name} view` },
      partChoices: { ...page.partChoices, tab: INVENTORY_KINDS },
      // While the inventory loads, a tab shows its plain name; once loaded, its count.
      choiceTemplates: {
        tab: Object.fromEntries(
          INVENTORY_KINDS.map((kind) => [
            kind,
            { before: `${kind}${INVENTORY_COUNT_SEPARATOR}`, count: true },
          ]),
        ),
      },
      presence: { ...page.presence, tab: { states: ["lists its inventory"] } },
      // Each plugin and skill row opens its own page, where its harness has one.
      regions: { ...page.regions, plugins: OPENS_BY_NAME, skills: OPENS_BY_NAME },
    }) as InventoryHarnessDetailEntry;
  },
});

/**
 * Each harness's Credential card on its page. Its button is "Reconfigure" when the credential
 * needs fixing, or Switch account or Sign in again where the host can do that.
 */
export const HARNESS_CREDENTIAL_ENTRIES = settingsEntryFamily({
  key: "harness-credentials",
  members: NATIVE_HARNESS_IDS,
  build: (harness): HarnessCredentialEntry =>
    settingsEntry({
      id: `harness-${harness}-credential`,
      section: "agents",
      harness,
      label: "Sign-in",
      description: `How ${harnessName(harness)} signs in on a machine, and changing it.`,
      keywords: ["credential", "sign in", "account", "login", "api key"],
      parts: {
        credentialAction: "Reconfigure",
        ...FIX_DIALOG_PARTS,
      },
      partChoices: FIX_DIALOG_PART_CHOICES,
      nameAlternatives: {
        credentialAction: { switch: "Switch account", signInAgain: "Sign in again" },
        ...FIX_DIALOG_ALTERNATIVES,
      },
      presence: {
        credentialAction: { states: ["has a credential action"] },
        ...fixDialogPresence("credentialAction"),
      },
      overlays: { credentialAction: FIX_DIALOG_OVERLAY },
      revealedBy: {
        entry: `harness-${harness}-detail`,
        part: "section",
        choice: HARNESS_SECTION_LABELS.setup,
      },
    }),
});

const INVENTORY_NATIVE_IDS = NATIVE_HARNESS_IDS.filter(
  (harness) => inventoryFamilyOf(harness) !== undefined,
);
const SKILL_PAGE_NATIVE_IDS = INVENTORY_NATIVE_IDS.filter((harness) =>
  hasSkillPage(inventoryFamilyOf(harness)!),
);

const PLUGIN_KINDS = ["Skills", "MCPs"] as const;

/** Each inventory harness's plugin page, named by its own tabs; a link to it lands on the Plugins tab. */
export const HARNESS_PLUGIN_ENTRIES = settingsEntryFamily({
  key: "harness-plugins",
  members: INVENTORY_NATIVE_IDS,
  build: (harness): HarnessPluginEntry =>
    settingsEntry({
      id: `harness-${harness}-plugin`,
      section: "agents",
      harness,
      label: "Plugin",
      description: `A plugin's skills and MCP servers in ${harnessName(harness)}.`,
      keywords: ["plugin", "skills", "mcp"],
      parts: { back: "Back to Plugins", tab: "Plugin view" },
      partChoices: { tab: [...PLUGIN_KINDS] },
      choiceTemplates: {
        tab: Object.fromEntries(
          PLUGIN_KINDS.map((kind) => [kind, { before: `${kind} · `, count: true }]),
        ),
      },
      regions: { skills: OPENS_BY_NAME },
      revealedBy: { entry: `harness-${harness}-detail`, part: "tab", choice: "Plugins" },
    }),
});

/** Each skill-page family's skill page: the skill's own document, whose links are its content. */
export const HARNESS_SKILL_ENTRIES = settingsEntryFamily({
  key: "harness-skills",
  members: SKILL_PAGE_NATIVE_IDS,
  build: (harness): HarnessSkillEntry =>
    settingsEntry({
      id: `harness-${harness}-skill`,
      section: "agents",
      harness,
      label: "Skill",
      description: `A skill's own instructions in ${harnessName(harness)}.`,
      keywords: ["skill", "instructions"],
      // Back to Skills, or, opened from a plugin, back to that plugin.
      parts: { back: "Back to Skills" },
      nameTemplates: { back: { before: "Back to " } },
      contentAreas: ["skill"],
      revealedBy: { entry: `harness-${harness}-detail`, part: "tab", choice: "Skills" },
    }),
});

// A server's row opens to its tools, and a tool's row to its description. Each is named by the
// server or the tool, so none of it is searchable.
const MCP_SERVER_REGIONS = {
  servers: OPENS_BY_NAME,
  tools: { rowActions: { expand: { dataName: true } } },
} as const;

/**
 * Each inventory harness's MCP list on its page. Claude Code's and Codex's turn each server on
 * or off for Omnigent sessions; the other harnesses' only list them.
 */
export const MCP_SERVER_LIST_ENTRIES = settingsEntryFamily({
  key: "mcp-server-lists",
  members: INVENTORY_NATIVE_IDS,
  build: (harness): SettingsEntry => {
    const name = harnessName(harness);
    const family = inventoryFamilyOf(harness)!;
    const list = {
      id: `mcp-servers-${family}`,
      section: "agents" as const,
      harness,
      label: `MCP servers for ${name}`,
      regions: { ...MCP_SERVER_REGIONS, listed: {} },
      // The list isn't a row of its own, so its page's MCP servers tab stands in for it.
      revealedBy: {
        entry: `harness-${harness}-detail`,
        part: "tab",
        choice: INVENTORY_KIND_LABELS.mcps,
      },
    };
    if (harness === "claude-native" || harness === "codex-native") {
      return {
        ...list,
        description: `Turn each MCP server on or off for Omnigent sessions in ${name}.`,
        keywords: [
          "mcp",
          "model context protocol",
          "tools",
          "plugins",
          "servers",
          "enable",
          "disable",
        ],
        parts: { enabled: "Enable MCP server" },
        // Named by the server it switches, and the harness it's for.
        nameTemplates: { enabled: { before: "Enable MCP server: ", after: ` for ${family}` } },
        // Only a server whose host reports it on or off has a switch; a plugin's may not.
        presence: { enabled: { states: ["lists a switchable server"] } },
      };
    }
    return {
      ...list,
      description: `The MCP servers ${name} uses on a machine, and their tools.`,
      keywords: ["mcp", "model context protocol", "tools", "servers"],
    };
  },
});

export const AGENT_CALLING_DEFAULTS_ENTRY = settingsEntry({
  id: "agent-calling-defaults",
  section: "agents",
  label: "Agents",
  description: "Review agent settings across hosts, including agents installed on no host.",
  keywords: [
    "harness",
    "set up an agent",
    "permission tiers",
    "Omni auto",
    "composite tiers",
    "agent controls",
    "model names",
    "model mapping",
  ],
  parts: {
    fold: "Not installed",
    field: "Agent setting",
    settingsHelp: "About agent settings",
    syncModels: "Sync models",
    defaultsHelp: "About agent defaults",
    selectCells: "Select cells",
    sessionOptions: "New session options",
    sessionHelp: "How session defaults are chosen",
    carryOver: "Reuse last session choices",
    projectAgent: "New project agent",
    agentLink: "Agent details",
    agentEdit: "Edit agent defaults",
    agentCell: "Edit agent on host",
    agentModels: "Edit agent model names",
    refreshCellCatalog: "Refresh models",
    legacyDrafts: "Earlier offline edits",
    reviewOverrides: "Review overrides",
    overrideView: "Saved model overrides",
    overrideRefresh: "Refresh models",
    overrideSelectAll: "Select listed overrides",
    overridePreview: "Review selected",
    overrideCancel: "Cancel",
    overrideClear: "Clear selected overrides",
    overrideSelect: "Select override",
    overrideReplacement: "Choose a replacement model",
    overrideReplace: "Replace",
  },
  partChoices: {
    field: ["Model", "Thinking", "Permission", "Prompt", "Provider", "Speed"],
    overrideView: ["Project overrides", "Stale and unverified"],
  },
  nameAlternatives: { selectCells: { done: "Done selecting" } },
  regions: {
    hosts: { rowActions: { choose: { dataName: true } } },
  },
  nameTemplates: {
    fold: { before: "Not installed (", after: ")" },
    agentLink: { before: "", after: " details" },
    agentEdit: { before: "Edit ", variants: { select: { before: "Select " } } },
    agentCell: { before: "Edit ", variants: { select: { before: "Select " } } },
    overridePreview: { before: "Review ", after: " selected" },
    overrideSelect: { before: "Select " },
    agentModels: {
      before: "Edit ",
      after: " model names",
      variants: {
        permissions: { before: "Edit ", after: " permission tiers" },
        modelsZh: { before: "编辑 ", after: " 模型名称" },
        permissionsZh: { before: "编辑 ", after: " 权限档位" },
      },
    },
  },
  presence: {
    fold: { states: ["uninstalled rows"] },
    projectAgent: { states: ["session options with host"] },
    agentLink: { states: ["agent rows"] },
    agentEdit: { states: ["editable agent rows"] },
    agentCell: { states: ["editable agent cells"] },
    agentModels: { states: ["agent controls available"] },
    refreshCellCatalog: { states: ["empty host catalog"] },
    legacyDrafts: { states: ["has earlier offline edits"] },
    overrideView: { states: ["reviewing overrides"] },
    overrideRefresh: { states: ["reviewing overrides"] },
    overrideSelectAll: { states: ["reviewing overrides"] },
    overridePreview: { states: ["reviewing overrides"] },
    overrideCancel: { states: ["reviewing overrides"] },
    overrideClear: { states: ["reviewing overrides"] },
    overrideSelect: { states: ["reviewing overrides"] },
    overrideReplacement: { states: ["reviewing overrides"] },
    overrideReplace: { states: ["reviewing overrides"] },
  },
  overlays: {
    projectAgent: { runtimeChoices: { fixed: ["No template", "Unavailable agent"] } },
    overrideReplacement: { runtimeChoices: {} },
  },
});

export const HARNESS_TERMINAL_ACCESS_ENTRIES = settingsEntryFamily({
  key: "harness-terminal-access",
  members: NATIVE_HARNESS_IDS,
  build: (harness): SettingsEntry =>
    settingsEntry({
      id: `harness-${harness}-terminal-access`,
      section: "agents",
      harness,
      label: "Allow terminal use",
      description: `Allow ${harnessName(harness)} sessions on all hosts to use Omnigent terminal tools.`,
      keywords: ["terminal", "terminals", "shell", "tools", "all hosts", "允许使用终端"],
      revealedBy: {
        entry: `harness-${harness}-detail`,
        part: "section",
        choice: HARNESS_SECTION_LABELS.setup,
      },
    }),
});

export const HARNESS_DETAIL_OTHER_ENTRY = settingsEntry({
  id: "harness-other-detail",
  section: "agents",
  label: "Agent details",
  // The generic DOM owner is shared by runtime harness routes and has no route of its own.
  available: () => false,
  description: "Settings sections for a host-reported or SDK agent.",
  keywords: ["agent", "harness", "setup", "defaults", "limits"],
  parts: {
    back: "Back to Agents",
    section: "Harness sections",
    defaultsMatrix: "Defaults per host",
    contextMatrix: "Context limits",
    contextComputer: "Computer",
    contextInheritedToggle: "Inherited model limits",
    refreshModel: "Refresh models",
    ...MACHINE_SETUP_PARTS,
  },
  partChoices: { section: [...HARNESS_SECTIONS] },
  nameAlternatives: {
    folderPath: {
      finder: "Open in Finder",
      explorer: "Open in File Explorer",
      fileManager: "Open in file manager",
    },
  },
  presence: {
    defaultsMatrix: { states: ["configured host"] },
    contextComputer: { states: ["multiple computers"] },
    contextInheritedToggle: { states: ["has inherited models"] },
    refreshModel: { states: ["refreshable host model"] },
    ...MACHINE_SETUP_PRESENCE,
  },
  regions: MACHINE_SETUP_REGIONS,
  overlays: {
    connectModels: { captured: true },
    contextComputer: { runtimeChoices: {} },
  },
});

export type HarnessDetailOwner = HarnessDetailEntry | typeof HARNESS_DETAIL_OTHER_ENTRY;
export type AgentMatrixOwner = HarnessDetailOwner | typeof CUSTOM_AGENT_DETAIL_ENTRY;

export const HARNESS_TERMINAL_ACCESS_OTHER_ENTRY = settingsEntry({
  id: "harness-other-terminal-access",
  section: "agents",
  label: "Allow terminal use",
  available: () => false,
  description: "Allow sessions for this agent on all hosts to use Omnigent terminal tools.",
  keywords: ["terminal", "terminals", "shell", "tools", "all hosts", "允许使用终端"],
  revealedBy: {
    entry: "harness-other-detail",
    part: "section",
    choice: HARNESS_SECTION_LABELS.setup,
  },
});

export const HARNESS_SETTINGS: readonly SettingsEntry[] = [
  AGENT_CALLING_DEFAULTS_ENTRY,
  ...HARNESS_DETAIL_ENTRIES.entries,
  HARNESS_DETAIL_OTHER_ENTRY,
  ...HARNESS_TERMINAL_ACCESS_ENTRIES.entries,
  HARNESS_TERMINAL_ACCESS_OTHER_ENTRY,
  ...HARNESS_CREDENTIAL_ENTRIES.entries,
  ...HARNESS_PLUGIN_ENTRIES.entries,
  ...HARNESS_SKILL_ENTRIES.entries,
  ...MCP_SERVER_LIST_ENTRIES.entries,
];
