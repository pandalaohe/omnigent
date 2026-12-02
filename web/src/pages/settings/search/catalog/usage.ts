import { settingsEntry } from "./types";

export const COMPACT_PROGRESS_ENTRY = settingsEntry({
  id: "compact-progress",
  section: "usage",
  label: "Compact progress",
  description: "Fill the ring to the Compact point.",
  keywords: ["compact", "progress", "ring", "context", "indicator"],
});

export const CONTEXT_USAGE_ENTRY = settingsEntry({
  id: "context-usage",
  section: "usage",
  label: "Context limits",
  description: "Compact progress indicator, provider usage limits and model context overrides.",
  keywords: ["context", "limits", "compact", "tokens", "window", "usage"],
});

export const USAGE_BOARD_ENTRY = settingsEntry({
  id: "usage-settings",
  section: "usage",
  available: (availability) => availability.usageBoard,
  label: "Usage board",
  description: "Usage board visibility, quota thresholds, accounts and pricing sources.",
  keywords: ["usage", "board", "quota", "pricing", "accounts", "cost"],
});

export const TASK_BOARD_ENTRY = settingsEntry({
  id: "task-board-settings",
  section: "usage",
  available: (availability) => availability.taskBoard,
  label: "Task board",
  description: "Task board visibility and connected task sources.",
  keywords: ["task", "board", "sources"],
});

export const USAGE_SETTINGS = [
  COMPACT_PROGRESS_ENTRY,
  CONTEXT_USAGE_ENTRY,
  USAGE_BOARD_ENTRY,
  TASK_BOARD_ENTRY,
] as const;
