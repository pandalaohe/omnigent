// Every searchable Settings row, by section. A new section is a type error here until it
// lists its rows, even if it has none yet.

import type { SettingsSectionId } from "@/shell/settingsNav";

import { ACCOUNT_SETTINGS } from "./account";
import { ADMIN_SETTINGS } from "./admin";
import { APPEARANCE_SETTINGS, HIDE_UNCONFIGURED_HARNESSES_ENTRY } from "./appearance";
import { ARCHIVED_SETTINGS, COLD_DETAIL_ENTRY } from "./archived";
import { OPEN_LINKS_IN_APP_ENTRY } from "./browser";
import { CLI_SETTINGS } from "./cli";
import { CUSTOM_AGENTS_SETTINGS } from "./customAgents";
import { GENERAL_SETTINGS } from "./general";
import { GIT_SETTINGS } from "./git";
import { HARNESS_SETTINGS } from "./harnesses";
import { IMPORT_SETTINGS } from "./import";
import { INTEGRATION_SETTINGS } from "./integrations";
import { MCP_SETTINGS } from "./mcp";
import { MEMBERS_SETTINGS } from "./members";
import { POLICIES_SETTINGS } from "./policies";
import { SHARING_SETTINGS } from "./sharing";
import { SHORTCUTS_SETTINGS } from "./shortcuts";
import { SKILL_INVENTORY_ENTRY } from "./skills";
import type { SettingsEntry } from "./types";
import { UPDATES_SETTINGS } from "./updates";

export const SECTION_CATALOGS: Readonly<Record<SettingsSectionId, readonly SettingsEntry[]>> = {
  appearance: APPEARANCE_SETTINGS,
  agents: [...HARNESS_SETTINGS, ...CUSTOM_AGENTS_SETTINGS, HIDE_UNCONFIGURED_HARNESSES_ENTRY],
  skills: [SKILL_INVENTORY_ENTRY],
  general: GENERAL_SETTINGS.filter((entry) => entry.section === "general"),
  routing: GENERAL_SETTINGS.filter((entry) => entry.section === "routing"),
  "admin-view": GENERAL_SETTINGS.filter((entry) => entry.section === "admin-view"),
  sessions: GENERAL_SETTINGS.filter((entry) => entry.section === "sessions"),
  approvals: GENERAL_SETTINGS.filter((entry) => entry.section === "approvals"),
  access: GENERAL_SETTINGS.filter((entry) => entry.section === "access"),
  devices: GENERAL_SETTINGS.filter((entry) => entry.section === "devices"),
  snippets: GENERAL_SETTINGS.filter((entry) => entry.section === "snippets"),
  system: [],
  git: GIT_SETTINGS,
  integrations: INTEGRATION_SETTINGS,
  mcp: MCP_SETTINGS,
  // Its other rows are generated from the shortcut registry; see shortcutEntries.ts.
  shortcuts: SHORTCUTS_SETTINGS,
  import: IMPORT_SETTINGS,
  "api-keys": [],
  account: ACCOUNT_SETTINGS,
  admin: ADMIN_SETTINGS,
  "cold-archive": [COLD_DETAIL_ENTRY],
  members: MEMBERS_SETTINGS,
  policies: POLICIES_SETTINGS,
  sharing: SHARING_SETTINGS,
  archived: ARCHIVED_SETTINGS,
  cli: CLI_SETTINGS,
  updates: UPDATES_SETTINGS,
  instructions: [],
  "model-providers": [],
  browser: [OPEN_LINKS_IN_APP_ENTRY],
};

export const SETTINGS_ENTRIES: readonly SettingsEntry[] = Object.values(SECTION_CATALOGS).flat();

const ENTRIES_BY_ID = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));

export function settingsEntryById(id: string): SettingsEntry | undefined {
  return ENTRIES_BY_ID.get(id);
}
