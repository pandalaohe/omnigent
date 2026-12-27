import { interfaceText } from "@/lib/interfaceText";
import { settingsEntry } from "./types";

/** How long an archived session is kept before it's marked expired: the select's choices. */
export const ARCHIVED_RETENTION_OPTIONS: readonly {
  label: string;
  value: string;
  days: number | null;
}[] = [
  { label: "Never", value: "never", days: null },
  { label: "After 7 days", value: "7", days: 7 },
  { label: "After 30 days", value: "30", days: 30 },
  { label: "After 60 days", value: "60", days: 60 },
  { label: "After 90 days", value: "90", days: 90 },
];

/** "Delete 2 sessions", or "Delete 1 session". */
const DELETE_SESSIONS = {
  before: "Delete ",
  after: " sessions",
  variants: { one: { before: "Delete ", after: " session" } },
} as const;

export const ARCHIVED_SESSIONS_ENTRY = settingsEntry({
  id: "archived-sessions",
  section: "archived",
  label: "Archived sessions",
  description: "Restore archived sessions to the sidebar or delete them permanently.",
  keywords: [
    "archive",
    "archived",
    "unarchive",
    "restore",
    "delete",
    "expired",
    "retention",
    "cleanup",
    "project",
    "select",
    "search",
    "find",
  ],
  parts: {
    search: "Search archived sessions",
    scope: "Archive search scope",
    retention: "Mark archived sessions as expired after",
    projectFilter: "Filter archived sessions by project",
    hostFilter: "Filter archived sessions by host",
    agentFilter: "Filter archived sessions by agent",
    projectQuery: "Search projects",
    hostQuery: "Search hosts",
    agentQuery: "Search agents",
    sort: "Archive sort order",
    dateFilter: "Filter archive by date",
    clearFilters: "Clear all archive filters",
    expiry: "Expiry & deletion",
    select: "Select",
    selectAll: "Select visible",
    exitSelection: "Exit selection mode",
    bulkUnarchive: "Unarchive",
    bulkDelete: "Delete",
    bulkConfirm: "Confirm",
    deleteExpired: "Delete expired",
    expiredConfirm: "Delete expired sessions",
    loadMore: "Next",
    previousPage: "Previous",
    retry: "Retry",
  },
  partChoices: {
    retention: ARCHIVED_RETENTION_OPTIONS.map((option) => option.label),
    scope: ["Title", "Content"],
  },
  // The selection bar replaces Select while choosing; the rest show only when they apply.
  presence: {
    projectQuery: { overlay: "projectFilter" },
    hostQuery: { overlay: "hostFilter" },
    agentQuery: { overlay: "agentFilter" },
    clearFilters: { states: ["has filters"] },
    select: { states: ["browsing"] },
    selectAll: { states: ["selecting"] },
    exitSelection: { states: ["selecting"] },
    bulkUnarchive: { states: ["selecting"] },
    bulkDelete: { states: ["selecting"] },
    bulkConfirm: { overlay: "bulkDelete" },
    deleteExpired: { states: ["expired sessions"] },
    expiredConfirm: { overlay: "deleteExpired" },
    loadMore: { states: ["more pages"] },
    previousPage: { states: ["more pages"] },
    retry: { states: ["load failed"] },
  },
  nameAlternatives: {
    search: {
      title: "Search archived session titles",
      content: "Search archived conversation content",
    },
    loadMore: { loading: "Loading…" },
  },
  // Counts of the sessions each acts on; only the static names are searchable.
  nameTemplates: {
    bulkUnarchive: { before: "Unarchive " },
    bulkDelete: { before: "Delete " },
    expiredConfirm: DELETE_SESSIONS,
    sort: { before: "Archive sort: " },
  },
  overlays: {
    retention: {},
    // The projects that have archived sessions, after All projects.
    projectFilter: { runtimeChoices: { fixed: ["All projects"] } },
    hostFilter: { runtimeChoices: { fixed: ["All hosts"] } },
    agentFilter: { runtimeChoices: { fixed: ["All agents"] } },
    bulkDelete: { dialogActions: ["Cancel"], captured: true },
    deleteExpired: { dialogActions: ["Cancel"], captured: true },
  },
  // Each archived session's own Delete and Unarchive, and the confirmation Delete opens.
  regions: {
    sessions: {
      rowActions: {
        open: { dataName: true },
        coldDetail: "Cold detail",
        lock: "Lock session",
        unlock: "Unlock session",
        delete: "Delete session",
        unarchive: "Unarchive session",
      },
      rowOverlays: { delete: { rowActions: { cancel: "Cancel", delete: "Delete" } } },
    },
  },
  focus: "retention",
});

export const ARCHIVED_ITEMS_ENTRY = settingsEntry({
  id: "archived-items",
  section: "archived",
  label: "Archived",
  description: "Browse archived sessions or projects.",
  parts: { sessions: "Sessions", projects: "Projects" },
});

export const ARCHIVE_LIST_DIVIDER_ENTRY = settingsEntry({
  id: "archive-list-divider",
  section: "archived",
  label: "Resize archive session list",
  description: "Change the width of the archived session list.",
  revealedBy: "archived-sessions",
  parts: { resize: "Resize archive session list" },
});

export const ARCHIVE_TRANSCRIPT_ENTRY = settingsEntry({
  id: "archive-transcript",
  section: "archived",
  label: "Archived conversation",
  description: "Read the selected archived session and search inside it.",
  revealedBy: "archived-sessions",
  parts: {
    search: "Search this archived session",
    coldBack: "Back to archived list",
    coldRestore: "Restore tree",
    coldOpen: "Open in Cold Archive",
    cardText: interfaceText("cardBodyDialogDescription"),
    cardOpen: interfaceText("cardBodyExpand"),
    cardCopy: interfaceText("cardBodyCopy"),
    cardClose: interfaceText("cardBodyClose"),
  },
  presence: {
    coldBack: { states: ["narrow cold preview"] },
    coldRestore: { states: ["restorable cold preview"] },
    coldOpen: { states: ["cold preview"] },
    cardText: { states: ["overflowing card"] },
    cardOpen: { states: ["long card"] },
    cardCopy: { overlay: "cardOpen", states: ["copyable card"] },
    cardClose: { overlay: "cardOpen" },
  },
  nameAlternatives: {
    coldRestore: { pending: "Restoring..." },
    cardOpen: { view: interfaceText("cardBodyView") },
    cardCopy: {
      copied: interfaceText("cardBodyCopied"),
      failed: interfaceText("cardBodyCopyFailed"),
    },
  },
  overlays: {
    cardOpen: { captured: true },
  },
  focus: "search",
  regions: {
    answers: {
      rowActions: {
        toggle: { dataName: true },
        previous: interfaceText("questionPrevious"),
        next: interfaceText("questionNext"),
      },
    },
    transcript: {
      rowActions: {
        back: "Back to archive list",
        copyId: "Copy session ID",
        copyLink: "Copy session link",
        openFull: "Open full session",
        previousMatch: "Previous session search match",
        nextMatch: "Next session search match",
        citation: "Copy citation",
        previousTurn: "Previous turn",
        nextTurn: "Next turn",
        fullConversation: "View full conversation",
        loadEarlier: "Load earlier conversation",
        loadingEarlier: "Loading…",
        end: "Jump to end of session",
        transcript: "Archived conversation",
        match: { dataName: true },
        messageCitation: "Copy message citation",
        messageLink: "Copy message link",
      },
    },
  },
});

export const COLD_DETAIL_ENTRY = settingsEntry({
  id: "cold-session-detail",
  section: "cold-archive",
  label: "Cold session details",
  description: "Restore the selected session tree and open the restored session.",
  parts: { restore: "Restore tree", open: "Open session" },
  nameAlternatives: { restore: { pending: "Restoring..." } },
  presence: { restore: { states: ["can manage"] }, open: { states: ["restored"] } },
});

export const ARCHIVED_SETTINGS = [
  ARCHIVED_ITEMS_ENTRY,
  ARCHIVED_SESSIONS_ENTRY,
  ARCHIVE_LIST_DIVIDER_ENTRY,
  ARCHIVE_TRANSCRIPT_ENTRY,
] as const;
