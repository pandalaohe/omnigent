import { PROACTIVE_AGENT_DISPLAY_NAME, PROACTIVE_AGENT_SCOPE_COPY } from "@/lib/proactiveInbox";

import { settingsEntry } from "./types";

/** The workspace's Omni Advisor switch, which only an admin sees. */
export const PROACTIVE_AGENT_WORKSPACE_ENTRY = settingsEntry({
  id: "proactive-agent-workspace",
  section: "admin",
  label: PROACTIVE_AGENT_DISPLAY_NAME,
  description: PROACTIVE_AGENT_SCOPE_COPY.workspace,
  keywords: ["omni advisor", "proactive", "workspace", "admin", "inbox"],
  parts: {
    retry: "Retry",
    prompt: "Prompt",
    save: "Save prompt",
    reset: "Restore default",
    users: "Users to run now",
    run: "Run now",
  },
  presence: {
    // The retry button shows only after the settings fail to load.
    retry: { states: ["load failed"] },
    // The admin controls show once the settings have loaded or failed; the editor, once the
    // prompt has loaded, as its own read.
    prompt: { states: ["prompt loaded"] },
    save: { states: ["prompt loaded"] },
    reset: { states: ["prompt loaded"] },
    users: { states: ["settings loaded", "load failed"] },
    run: { states: ["settings loaded", "load failed"] },
  },
  available: (availability) => availability.proactiveAgent,
});

export const NESTED_AGENT_DESTINATIONS_ENTRY = settingsEntry({
  id: "nested-agent-destinations",
  section: "admin",
  label: "Nested agent destinations",
  description:
    "Where agents added to a session can run: only its host, its host or a new sandbox, or any available host.",
  keywords: ["nested agents", "add agent", "sibling sessions", "hosts", "sandbox", "server"],
  choices: ["Current host only", "Current host or new sandbox", "Any available host"],
  overlays: { "": {} },
});

export const ATTACHMENT_SIZE_LIMIT_ENTRY = settingsEntry({
  id: "attachment-size-limit",
  section: "admin",
  label: "Attachment size limit",
  description:
    "Maximum size per uploaded file in MB (0 for unlimited). Files above the inline budget are delivered to the agent as workspace files when supported.",
  keywords: ["attachment", "upload", "file size", "limit", "mb", "pdf", "image", "server"],
  parts: {
    save: "Save",
  },
});

export const SESSION_ARCHIVE_RETENTION_ENTRY = settingsEntry({
  id: "session-archive-retention",
  section: "admin",
  label: "Cold archive retention",
  description:
    "Whole UTC months kept in the live database besides the current month before archived trees are packed to cold storage (0 disables).",
  keywords: ["retention", "cold archive", "archive", "months", "storage", "restore", "pack"],
  parts: {
    save: "Save",
    preview: "Preview",
    initialize: "Initialize",
    browse: "Browse cold archive",
  },
  presence: {
    initialize: { states: ["not initialized"] },
  },
});

export const SESSION_ARCHIVE_AUTO_ENTRY = settingsEntry({
  id: "session-archive-auto",
  section: "admin",
  label: "Auto-archive idle sessions",
  description:
    "Idle days before a stopped top-level session or child session is archived automatically (0 turns that tier off). Running, waiting and scheduled sessions, pins and live children are never archived.",
  keywords: [
    "auto archive",
    "idle",
    "inactive",
    "sessions",
    "days",
    "archive",
    "retention",
    "server",
  ],
  parts: {
    "top-days": "Top-level idle days",
    "child-days": "Child idle days",
    save: "Save idle windows",
    preview: "Preview idle archive",
  },
});

export const ADMIN_SETTINGS = [
  PROACTIVE_AGENT_WORKSPACE_ENTRY,
  NESTED_AGENT_DESTINATIONS_ENTRY,
  ATTACHMENT_SIZE_LIMIT_ENTRY,
  SESSION_ARCHIVE_RETENTION_ENTRY,
  SESSION_ARCHIVE_AUTO_ENTRY,
] as const;
