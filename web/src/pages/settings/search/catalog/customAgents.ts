import { settingsEntry } from "./types";

/** Back to the Agents overview. */
const BACK_TO_LIST = { before: "Back to " } as const;

export const CUSTOM_AGENTS_LIST_ENTRY = settingsEntry({
  id: "custom-agents-list",
  section: "agents",
  label: "Search agents",
  description: "The agents you can start sessions with: the server's own, and the ones you made.",
  available: (availability) => availability.customAgentControls,
  keywords: ["agents", "custom agent", "create agent", "new agent", "server agents", "built-in"],
  parts: {
    search: "Search agents",
    create: "Create custom agent",
    retry: "Retry loading agents",
    showBadges: "Show Agent badges",
  },
  presence: {
    retry: { states: ["agents failed"] },
  },
  focus: "search",
});

/** The create page, reached from the list's Create; the shell's create dialog shares its form. */
export const CUSTOM_AGENT_CREATE_ENTRY = settingsEntry({
  id: "custom-agent-create",
  section: "agents",
  label: "Create custom agent",
  description:
    "Make an agent of your own: its name, harness, model, system instructions and MCP tools.",
  available: (availability) => availability.customAgentControls,
  keywords: ["new agent", "create agent", "custom agent", "system instructions", "mcp tools"],
  parts: {
    back: "Back to Agents",
    name: "Name",
    description: "Description",
    harness: "Harness, model, effort, speed",
    harnessPicker: "Harness",
    modelPicker: "Model",
    effortPicker: "Effort",
    speedPicker: "Speed",
    instructions: "System instructions",
    saveToLibrary: "Save to your agent library",
    showBadge: "Show badge",
    addServer: "Add server",
    serverName: "Server name",
    serverTransport: "Transport",
    removeServer: "Remove server",
    command: "Command",
    arguments: "Arguments",
    environment: "Environment variables",
    url: "Server URL",
    headers: "HTTP headers",
    cancel: "Cancel",
    submit: "Save agent",
  },
  // Every server shows the same fields, so each is named after its server, or its place in the
  // list for its own name; only the static names are searchable.
  nameTemplates: {
    back: BACK_TO_LIST,
    harnessPicker: { before: "Harness: " },
    modelPicker: { before: "Model: " },
    effortPicker: { before: "Effort: " },
    speedPicker: { before: "Speed: " },
    serverName: { before: "Name for server " },
    serverTransport: { before: "Transport for " },
    removeServer: { before: "Remove " },
    command: { before: "Command for " },
    arguments: { before: "Arguments for " },
    environment: { before: "Environment variables for " },
    url: { before: "URL for " },
    headers: { before: "HTTP headers for " },
  },
  partChoices: { serverTransport: ["stdio", "http"] },
  presence: {
    harnessPicker: { overlay: "harness" },
    modelPicker: { overlay: "harness" },
    effortPicker: { overlay: "harness", states: ["offers effort"] },
    speedPicker: { overlay: "harness", states: ["offers speed"] },
    saveToLibrary: { states: ["supports both agent stores"] },
    serverName: { states: ["has servers"] },
    serverTransport: { states: ["has servers"] },
    removeServer: { states: ["has servers"] },
    command: { states: ["stdio server"] },
    arguments: { states: ["stdio server"] },
    environment: { states: ["stdio server"] },
    url: { states: ["http server"] },
    headers: { states: ["http server"] },
  },
  overlays: {
    // The harnesses the server knows, named by their labels.
    harness: { runtimeChoices: {} },
    serverTransport: { captured: true },
  },
  focus: "name",
  revealedBy: "custom-agents-list",
});

/** The outer section tabs of an editable custom agent detail page. */
export const CUSTOM_AGENT_SECTION_LABELS = {
  limits: "Defaults & limits",
  config: "Configuration",
} as const;

const CUSTOM_AGENT_SECTIONS = [
  CUSTOM_AGENT_SECTION_LABELS.limits,
  CUSTOM_AGENT_SECTION_LABELS.config,
] as const;

/**
 * One agent's page, reached from the list, so search reveals it through the list. Back and
 * Retry aren't parts yet: Back's name would change, and Retry's is shared with other lists.
 */
export const CUSTOM_AGENT_DETAIL_ENTRY = settingsEntry({
  id: "custom-agent-detail",
  section: "agents",
  label: "Agent configuration",
  description:
    "One agent's description, harness, model and instructions, which you can edit for an agent you made.",
  available: (availability) => availability.customAgentControls,
  keywords: ["agent", "instructions", "model", "harness", "description", "delete agent", "edit"],
  parts: {
    back: "Back to Agents",
    section: "Agent sections",
    defaultsMatrix: "Defaults per host",
    contextMatrix: "Context limits",
    contextComputer: "Computer",
    contextInheritedToggle: "Inherited model limits",
    refreshModel: "Refresh models",
    delete: "Delete agent",
    confirmDelete: "Delete",
    retry: "Retry loading this agent",
    retryConfiguration: "Retry loading the configuration",
    name: "Name",
    description: "Description",
    harness: "Harness",
    model: "Model",
    instructions: "Instructions",
    addServer: "Add server",
    reloadLatest: "Reload latest",
    cancel: "Cancel",
    save: "Save changes",
    discard: "Discard changes",
  },
  nameTemplates: { back: BACK_TO_LIST },
  partChoices: { section: [...CUSTOM_AGENT_SECTIONS] },
  nameAlternatives: { confirmDelete: { inUse: "Remove anyway" } },
  // An agent you made can be deleted; one you can edit shows its form once it loads.
  presence: {
    section: { states: ["editing"] },
    defaultsMatrix: { states: ["configured host"] },
    contextMatrix: { states: ["has harness"] },
    contextComputer: { states: ["multiple computers"] },
    contextInheritedToggle: { states: ["has inherited models"] },
    refreshModel: { states: ["refreshable host model"] },
    delete: { states: ["owned"] },
    confirmDelete: { overlay: "delete" },
    retry: { states: ["load failed"] },
    retryConfiguration: { states: ["configuration failed"] },
    name: { states: ["editing"] },
    description: { states: ["editing"] },
    harness: { states: ["editing"] },
    model: { states: ["editing"] },
    instructions: { states: ["editing"] },
    addServer: { states: ["editing"] },
    reloadLatest: { states: ["edit conflict"] },
    cancel: { states: ["editing"] },
    save: { states: ["editing"] },
    discard: { overlay: "cancel" },
  },
  overlays: {
    delete: { dialogActions: ["Cancel"], captured: true },
    // Back, Cancel and Reload latest ask before discarding a draft; Cancel names the dialog.
    cancel: { dialogActions: ["Keep editing"], captured: true },
    contextComputer: { runtimeChoices: {} },
  },
  // The agent's MCP servers, each with its arguments and credentials; none of their data is
  // searchable. A field is named after its server, or its place in the list for a new one.
  regions: {
    contextCells: { rowActions: { edit: { dataName: true } } },
    defaultsCells: { rowActions: { edit: { dataName: true } } },
    servers: {
      rowActions: {
        remove: "Remove server",
        undoRemove: "Undo removal",
        addArgument: "Add argument",
        addHeader: "Add header",
        addVariable: "Add variable",
      },
      rowFields: {
        name: { before: "Name for server " },
        transport: { before: "Transport for " },
        description: { before: "Description for " },
        url: { before: "URL for " },
        command: { before: "Command for " },
      },
    },
    arguments: {
      rowActions: { remove: { dataName: true } },
      rowFields: { value: { before: "Argument " } },
    },
    credentials: {
      rowActions: { remove: "Remove credential" },
      rowFields: {
        name: { before: "Name for credential " },
        action: { before: "Action for " },
        value: { before: "Value for " },
      },
    },
  },
  // Each agent's own page, so the list stands in for it.
  revealedBy: "custom-agents-list",
});

/** Parts of `CUSTOM_AGENT_DETAIL_ENTRY` revealed inside its `Configuration` section tab. */
export const CUSTOM_AGENT_CONFIG_PARTS: ReadonlySet<string> = new Set([
  "name",
  "description",
  "harness",
  "model",
  "instructions",
  "addServer",
  "reloadLatest",
  "cancel",
  "save",
  "discard",
  "retryConfiguration",
]);

export const CUSTOM_AGENTS_SETTINGS = [
  CUSTOM_AGENTS_LIST_ENTRY,
  CUSTOM_AGENT_CREATE_ENTRY,
  CUSTOM_AGENT_DETAIL_ENTRY,
] as const;
