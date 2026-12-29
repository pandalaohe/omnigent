import { ALT_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { t as autoRotationText } from "@/lib/autoRotationText";
import { interfaceText } from "@/lib/interfaceText";
import { PROACTIVE_AGENT_DISPLAY_NAME } from "@/lib/proactiveInbox";
import { BUILTIN_SOUNDS, type SoundLevel } from "@/lib/soundAlertPreferences";
import { t as taskBoardText } from "@/pages/taskBoard/taskBoardText";

import { settingsEntry, settingsEntryFamily } from "./types";

export const SUBMIT_WITH_MOD_ENTER_ENTRY = settingsEntry({
  id: "submit-with-mod-enter",
  section: "general",
  label: `Submit with ${MOD_KEY} + Enter on desktop`,
  description: `Off: Enter submits and Shift+Enter or ${ALT_KEY}+Enter inserts a newline. On: Enter inserts a newline and ${MOD_KEY}+Enter submits.`,
  keywords: ["composer", "enter", "newline", "send", "submit", "keyboard"],
});

export const ALWAYS_STEER_ENTRY = settingsEntry({
  id: "always-steer",
  section: "general",
  label: "Always steer",
  description:
    "Send follow-ups into the running turn. Harnesses without steering support use them on the next turn.",
  keywords: ["composer", "queue", "follow-up", "send", "interrupt", "running turn"],
});

export const PROMPT_SNIPPETS_ENTRY = settingsEntry({
  id: "prompt-snippets",
  section: "snippets",
  label: "Saved prompts",
  description:
    "Save reusable prompts with short abbreviations and direct keyboard shortcuts for the chat composer.",
  keywords: [
    "prompt",
    "prompts",
    "snippet",
    "snippets",
    "saved",
    "favorite",
    "shortcut",
    "abbreviation",
    "composer",
  ],
  parts: {
    add: "New prompt",
    abbreviation: "Abbreviation",
    title: "Title",
    content: "Prompt text",
    shortcut: "Shortcut",
    clearShortcut: "Clear shortcut",
    save: "Save prompt",
    cancel: "Cancel",
  },
  presence: {
    abbreviation: { states: ["editing"] },
    title: { states: ["editing"] },
    content: { states: ["editing"] },
    shortcut: { states: ["editing"] },
    clearShortcut: { states: ["editing", "has shortcut"] },
    save: { states: ["editing"] },
    cancel: { states: ["editing"] },
  },
  regions: {
    items: {
      rowActions: {
        edit: { dataName: true },
        delete: { dataName: true },
      },
    },
  },
  focus: "add",
});

export const SEND_VIEWING_MARKER_ENTRY = settingsEntry({
  id: "send-viewing-marker",
  section: "general",
  label: "Viewing chip",
  description:
    "Choose how the Viewing chip starts in each session. When checked, it includes the open file’s path with messages.",
  keywords: ["composer", "file", "files", "viewing", "marker", "path", "context"],
});

export const CLEAR_BROWSER_DRAFTS_ENTRY = settingsEntry({
  id: "clear-browser-drafts",
  section: "general",
  available: (availability) => availability.browserDraftScope === true,
  label: interfaceText("draftsClear"),
  description: interfaceText("draftsClearDescription"),
  keywords: ["draft", "storage", "attachments", "composer"],
  parts: { clear: interfaceText("draftsClear") },
  focus: "clear",
});

export const BACKGROUND_SESSION_TITLES_ENTRY = settingsEntry({
  id: "background-session-titles",
  section: "sessions",
  label: "Automatically name new sessions",
  description: "Name sessions after the first message. Turn off to keep default names.",
  keywords: ["sessions", "titles", "rename", "auto name"],
});

export const SESSION_TITLE_INSTRUCTIONS_ENTRY = settingsEntry({
  id: "session-title-instructions",
  section: "sessions",
  available: (availability) => availability.sessionTitleInstructions,
  label: "Title instructions",
  description:
    "Guidance for automatic session titles, such as a format, language or prefix. Leave blank to use the server's title instructions, or the default prompt.",
  keywords: [
    "session titles",
    "title format",
    "title prefix",
    "title language",
    "naming",
    "prompt",
  ],
  parts: {
    save: "Save title instructions",
    clear: "Clear title instructions",
    retry: "Retry loading title instructions",
  },
  // Each is revealed in place; while it isn't shown, the reveal lands on the field or Retry.
  presence: {
    save: { states: ["loaded", "saved"] },
    clear: { states: ["saved"] },
    retry: { states: ["load failed"] },
  },
});

export const OPEN_SUBAGENTS_IN_PANEL_ENTRY = settingsEntry({
  id: "open-subagents-in-panel",
  section: "sessions",
  label: "Open sub-agents in the Workspace panel",
  description: "Open sub-agent chats beside the main chat. On phones, they still open full screen.",
  keywords: ["sessions", "sub-agents", "subagents", "workspace", "panel", "side by side"],
  revealedBy: "child-sessions",
});

export const QUOTA_RECOVERY_ENTRY = settingsEntry({
  id: "quota-recovery",
  section: "sessions",
  label: "Quota recovery",
  description:
    "Choose whether child sessions wait for a confirmed quota reset or report stops to the parent.",
  keywords: ["quota", "recovery", "reset", "wait", "child", "parent", "automatic", "continuation"],
  revealedBy: "child-sessions",
  parts: {
    report: "Report quota stops to the parent",
    maxWait: "Maximum automatic wait",
    save: "Save quota settings",
  },
  nameAlternatives: {
    save: { busy: "Saving quota settings…" },
  },
  focus: "report",
});

export const OPEN_AT_LATEST_ENTRY = settingsEntry({
  id: "open-session-at-latest",
  section: "sessions",
  label: "Open at latest",
  description: "Scroll to the newest content when you open a session.",
  parts: { toggle: "Scroll to the bottom when opening a session" },
});

export const ADVANCE_AFTER_SEND_ENTRY = settingsEntry({
  id: "advance-after-send",
  section: "sessions",
  label: "Move to next session after sending",
  description:
    "After sending a message, open the next session waiting for your answer or with unread replies, using the same order and skip rules as Poll sessions. Stays put when nothing needs you.",
  keywords: [
    "sessions",
    "poll",
    "polling",
    "advance",
    "next session",
    "send",
    "phone",
    "mobile",
    "triage",
    "unread",
  ],
  choices: ["Off", "Phone only", "Everywhere"],
});

const ADVANCED_MODE = { states: ["advanced mode"] } as const;
const SIMPLE_MODE = { states: ["simple mode"] } as const;

const DEGREE_ALL_CHOICES = [
  "Auto (parent / reviewer)",
  "Advise only",
  "Blind (hidden from agents)",
] as const;
const DEGREE_LOCKED_CHOICES = ["Advise only", "Blind (hidden from agents)"] as const;
const ADVICE_CLASS_CHOICES = [
  "Follow account default",
  "Own session (self-explained)",
  "Configured model",
  "Off",
] as const;
const TIMEOUT_ALL_CHOICES = [
  "Deny on expiry",
  "Keep waiting (up to 24 h)",
  "Approve on expiry",
] as const;
const TIMEOUT_LOCKED_CHOICES = ["Deny on expiry", "Keep waiting (up to 24 h)"] as const;
const PARENT_LEVEL_CHOICES = [
  interfaceText("parentApprovalLevelHidden"),
  interfaceText("parentApprovalLevelAdvice"),
  interfaceText("parentApprovalLevelApprove"),
] as const;

export const APPROVAL_TIMEOUT_ENTRY = settingsEntry({
  id: "approval-timeout",
  section: "approvals",
  label: "Approval policy",
  description:
    "Set approval expiry, agent advice sources, parent routing, account-wide delegation, and per-class rules.",
  keywords: [
    "approval timeout",
    "approval expiry",
    "async approvals",
    "stop turn",
    "advice source",
    "mother first",
    "parent approval preference",
    "c4",
    "blind",
    "审批策略",
    "审批超时",
    "母会话代批",
    "高危覆盖",
    "审批指引",
    "拒绝续办指引",
  ],
  parts: {
    mode: "Approval mode",
    minutes: "Expiry window",
    stop: interfaceText("approvalTimeoutStopLabel"),
    async: interfaceText("approvalTimeoutAsyncLabel"),
    adviceSource: "Advice source",
    motherFirst: "Route child approvals to parent first",
    parentBulkHidden: interfaceText("parentApprovalBulkHidden"),
    parentBulkAdvice: interfaceText("parentApprovalBulkAdvice"),
    parentBulkApprove: interfaceText("parentApprovalBulkApprove"),
    parentLevelC1: interfaceText("approvalClassC1"),
    parentLevelC2: interfaceText("approvalClassC2"),
    parentLevelC3: interfaceText("approvalClassC3"),
    parentLevelC4: interfaceText("approvalClassC4"),
    parentLevelC5: interfaceText("approvalClassC5"),
    parentHighRiskClearAll: interfaceText("parentHighRiskClearAll"),
    parentHighRiskSelectAll: interfaceText("parentHighRiskSelectAll"),
    parentHighRiskDestructiveOps: interfaceText("parentHighRiskDestructiveOps"),
    parentHighRiskExternalActions: interfaceText("parentHighRiskExternalActions"),
    parentHighRiskSecretsCredentials: interfaceText("parentHighRiskSecretsCredentials"),
    parentHighRiskGovernanceControls: interfaceText("parentHighRiskGovernanceControls"),
    parentConfirmExpansion: interfaceText("parentApprovalExpansionConfirm"),
    parentOfferGuidance: interfaceText("parentOfferGuidanceLabel"),
    parentOfferGuidanceReset: interfaceText("parentOfferGuidanceReset"),
    parentOfferGuidanceClear: interfaceText("parentOfferGuidanceClear"),
    parentDeclineGuidance: interfaceText("parentDeclineGuidanceLabel"),
    parentDeclineGuidanceReset: interfaceText("parentDeclineGuidanceReset"),
    parentDeclineGuidanceClear: interfaceText("parentDeclineGuidanceClear"),
    openAdvancedDelegation: interfaceText("parentApprovalOpenAdvanced"),
    parentFull: interfaceText("parentApprovalFull"),
    saveParentApprovalPreference: interfaceText("parentApprovalSave"),
    cancelParentApprovalPreference: interfaceText("parentApprovalCancel"),
    revokeAllParentApprovalPreference: interfaceText("parentApprovalRevokeAll"),
    reloadParentApprovalPreference: interfaceText("parentApprovalRefresh"),
    simpleTimeoutAction: "On expiry",
    c4Redacted: "Also advise on C4 (redacted first)",
    c1Degree: "C1 handling",
    c1Advice: "C1 advice source",
    c1Timeout: "C1 on expiry",
    c2Degree: "C2 handling",
    c2Advice: "C2 advice source",
    c2Timeout: "C2 on expiry",
    c3Degree: "C3 handling",
    c3Advice: "C3 advice source",
    c3Timeout: "C3 on expiry",
    c4Degree: "C4 handling",
    c4Advice: "C4 advice source",
    c4Timeout: "C4 on expiry",
    c5Degree: "C5 handling",
    c5Advice: "C5 advice source",
    c5Timeout: "C5 on expiry",
  },
  partLabels: {
    minutes: "Expiry window",
    stop: interfaceText("approvalTimeoutStopLabel"),
    async: interfaceText("approvalTimeoutAsyncLabel"),
    motherFirst: "Route child approvals to parent first",
    c4Redacted: "Also advise on C4 (redacted first)",
  },
  partChoices: {
    mode: ["Simple", "Advanced"],
    adviceSource: ["Own session (self-explained)", "Configured model", "Off"],
    simpleTimeoutAction: ["Deny on expiry", "Keep waiting (up to 24 h)"],
    parentLevelC1: [...PARENT_LEVEL_CHOICES],
    parentLevelC2: [...PARENT_LEVEL_CHOICES],
    parentLevelC3: [...PARENT_LEVEL_CHOICES],
    parentLevelC4: [...PARENT_LEVEL_CHOICES],
    parentLevelC5: [...PARENT_LEVEL_CHOICES],
    c1Degree: [...DEGREE_ALL_CHOICES],
    c2Degree: [...DEGREE_ALL_CHOICES],
    c3Degree: [...DEGREE_ALL_CHOICES],
    c4Degree: [...DEGREE_LOCKED_CHOICES],
    c5Degree: [...DEGREE_LOCKED_CHOICES],
    c1Advice: [...ADVICE_CLASS_CHOICES],
    c2Advice: [...ADVICE_CLASS_CHOICES],
    c3Advice: [...ADVICE_CLASS_CHOICES],
    c4Advice: [...ADVICE_CLASS_CHOICES],
    c5Advice: [...ADVICE_CLASS_CHOICES],
    c1Timeout: [...TIMEOUT_ALL_CHOICES],
    c2Timeout: [...TIMEOUT_ALL_CHOICES],
    c3Timeout: [...TIMEOUT_ALL_CHOICES],
    c4Timeout: [...TIMEOUT_LOCKED_CHOICES],
    c5Timeout: [...TIMEOUT_LOCKED_CHOICES],
  },
  presence: {
    simpleTimeoutAction: SIMPLE_MODE,
    c4Redacted: SIMPLE_MODE,
    openAdvancedDelegation: SIMPLE_MODE,
    parentFull: ADVANCED_MODE,
    parentBulkHidden: ADVANCED_MODE,
    parentBulkAdvice: ADVANCED_MODE,
    parentBulkApprove: ADVANCED_MODE,
    parentLevelC1: ADVANCED_MODE,
    parentLevelC2: ADVANCED_MODE,
    parentLevelC3: ADVANCED_MODE,
    parentLevelC4: ADVANCED_MODE,
    parentLevelC5: ADVANCED_MODE,
    parentHighRiskClearAll: ADVANCED_MODE,
    parentHighRiskSelectAll: ADVANCED_MODE,
    parentHighRiskDestructiveOps: ADVANCED_MODE,
    parentHighRiskExternalActions: ADVANCED_MODE,
    parentHighRiskSecretsCredentials: ADVANCED_MODE,
    parentHighRiskGovernanceControls: ADVANCED_MODE,
    parentConfirmExpansion: { states: ["expanding parent delegation"] },
    parentOfferGuidance: ADVANCED_MODE,
    parentOfferGuidanceReset: ADVANCED_MODE,
    parentOfferGuidanceClear: ADVANCED_MODE,
    parentDeclineGuidance: ADVANCED_MODE,
    parentDeclineGuidanceReset: ADVANCED_MODE,
    parentDeclineGuidanceClear: ADVANCED_MODE,
    saveParentApprovalPreference: ADVANCED_MODE,
    cancelParentApprovalPreference: ADVANCED_MODE,
    revokeAllParentApprovalPreference: ADVANCED_MODE,
    reloadParentApprovalPreference: ADVANCED_MODE,
    c1Degree: ADVANCED_MODE,
    c1Advice: ADVANCED_MODE,
    c1Timeout: ADVANCED_MODE,
    c2Degree: ADVANCED_MODE,
    c2Advice: ADVANCED_MODE,
    c2Timeout: ADVANCED_MODE,
    c3Degree: ADVANCED_MODE,
    c3Advice: ADVANCED_MODE,
    c3Timeout: ADVANCED_MODE,
    c4Degree: ADVANCED_MODE,
    c4Advice: ADVANCED_MODE,
    c4Timeout: ADVANCED_MODE,
    c5Degree: ADVANCED_MODE,
    c5Advice: ADVANCED_MODE,
    c5Timeout: ADVANCED_MODE,
  },
  overlays: {
    adviceSource: {},
    simpleTimeoutAction: {},
    parentLevelC1: {},
    parentLevelC2: {},
    parentLevelC3: {},
    parentLevelC4: {},
    parentLevelC5: {},
    c1Degree: {},
    c1Advice: {},
    c1Timeout: {},
    c2Degree: {},
    c2Advice: {},
    c2Timeout: {},
    c3Degree: {},
    c3Advice: {},
    c3Timeout: {},
    c4Degree: {},
    c4Advice: {},
    c4Timeout: {},
    c5Degree: {},
    c5Advice: {},
    c5Timeout: {},
  },
  focus: "minutes",
});

const CARD_FOLD_LABELS = {
  question: interfaceText("cardFoldQuestion"),
  questionLines: interfaceText("cardFoldQuestionLines"),
  approval: interfaceText("cardFoldApproval"),
  approvalLines: interfaceText("cardFoldApprovalLines"),
};

export const CARD_FOLD_ENTRY = settingsEntry({
  id: "question-cards",
  section: APPROVAL_TIMEOUT_ENTRY.section,
  label: interfaceText("cardFoldTitle"),
  description: interfaceText("cardFoldDescription"),
  keywords: [
    "question cards",
    "approval",
    "collapse",
    "fold",
    "lines",
    "问答卡",
    "授权卡",
    "折叠",
    "保留行数",
  ],
  parts: CARD_FOLD_LABELS,
  partLabels: CARD_FOLD_LABELS,
  presence: {
    questionLines: { states: ["questions folded"] },
    approvalLines: { states: ["approvals folded"] },
  },
  reachedBy: { questionLines: "question", approvalLines: "approval" },
  focus: "question",
});

export const STANDING_APPROVAL_DEFAULTS_ENTRY = settingsEntry({
  id: "standing-approval-defaults",
  section: "approvals",
  label: "Standing approval",
  description: "Pre-approve standing actions for new parent sessions and their children.",
  keywords: ["standing approval", "child approvals", "install", "merge", "release"],
  parts: {
    presetInstall: "Install",
    presetMerge: "Merge",
    presetRelease: "Release",
    presetChildApprovals: "Answer child approvals",
    anotherAction: "Another action",
    addKind: "Add kind",
    removeCustom: "Remove custom kind",
  },
  nameTemplates: {
    removeCustom: { before: "Remove " },
  },
  presence: {
    removeCustom: { states: ["has custom kinds"] },
  },
});

export const SOUND_ALERT_LEVEL_LABELS: Record<SoundLevel, string> = {
  done: "Done (unread dot)",
  error: "Error",
  needs_response: "Needs response",
};

const builtInSoundLabels = BUILTIN_SOUNDS.map(({ label }) => label);

export const SOUND_ALERTS_ENTRY = settingsEntry({
  id: "sound-alerts",
  section: "general",
  label: "Sound alerts",
  description: "Choose which session events play a sound, its volume and the device that plays it.",
  parts: {
    enabled: "Play sounds on this device",
    volume: "Sound volume",
    primary: "Make this the primary device",
    donePlay: `Play sound for ${SOUND_ALERT_LEVEL_LABELS.done}`,
    doneSound: `${SOUND_ALERT_LEVEL_LABELS.done} sound`,
    donePreview: "Preview sound",
    errorPlay: `Play sound for ${SOUND_ALERT_LEVEL_LABELS.error}`,
    errorSound: `${SOUND_ALERT_LEVEL_LABELS.error} sound`,
    errorPreview: "Preview sound",
    needs_responsePlay: `Play sound for ${SOUND_ALERT_LEVEL_LABELS.needs_response}`,
    needs_responseSound: `${SOUND_ALERT_LEVEL_LABELS.needs_response} sound`,
    needs_responsePreview: "Preview sound",
    backgroundDone: "Done sound during background work",
    quiet: "Quiet hours",
    quietStart: "Quiet hours start",
    quietEnd: "Quiet hours end",
    unmute: "Unmute all",
  },
  partLabels: { primary: "Primary device" },
  presence: {
    primary: { states: ["secondary device"] },
    unmute: { states: ["has muted sessions"] },
  },
  overlays: {
    doneSound: { runtimeChoices: { fixed: builtInSoundLabels } },
    errorSound: { runtimeChoices: { fixed: builtInSoundLabels } },
    needs_responseSound: { runtimeChoices: { fixed: builtInSoundLabels } },
  },
});

export const FILE_LINK_ACCESS_ENTRY = settingsEntry({
  id: "file-link-access",
  section: "access",
  label: "External access",
  description: "Choose who can open shared file links and whether visitors can comment.",
  parts: {
    external: "External access",
    code: "Share code",
    save: "Save code",
    comments: "Visitor comments",
    retry: "Retry",
    clear: "Clear code",
  },
  presence: {
    external: { states: ["loaded"] },
    code: { states: ["loaded"] },
    save: { states: ["loaded"] },
    comments: { states: ["loaded"] },
    retry: { states: ["load failed"] },
    clear: { states: ["code set"] },
  },
  focus: "external",
});

const PARENT_SESSIONS_LABEL = autoRotationText("parentSessionsTitle");

export const GENERAL_JUMP_LINKS_ENTRY = settingsEntry({
  id: "general-section-links",
  section: "sessions",
  label: "Session settings",
  description: "Jump to a group of session settings.",
  regions: {
    sections: {
      rowActions: { jump: { dataName: true } },
    },
  },
});

export const PARENT_SESSIONS_ENTRY = settingsEntry({
  id: "parent-sessions",
  section: "sessions",
  label: PARENT_SESSIONS_LABEL,
  description: "Configure parent sessions and their rotation.",
  parts: { open: PARENT_SESSIONS_LABEL, continuousChat: autoRotationText("continuousChatLabel") },
  presence: { continuousChat: { states: ["parent sessions open"] } },
});

export const CHILD_SESSIONS_ENTRY = settingsEntry({
  id: "child-sessions",
  section: "sessions",
  label: "Child sessions",
  description: "Choose how child sessions open, recover after a quota reset, and check in.",
  parts: { open: "Child sessions" },
});

export const KEEP_WARM_ENTRY = settingsEntry({
  id: "keep-warm",
  section: "sessions",
  label: "Keep-warm",
  description: "Choose which agents and hosts keep sessions warm.",
  parts: { open: "Keep-warm" },
});

export const CONTEXT_LIMITS_ENTRY = settingsEntry({
  id: "context-usage",
  section: "sessions",
  label: "Context limits",
  description: "Set context limits and how context use is displayed.",
  parts: { open: "Context limits", refreshModelCatalog: "Refresh models" },
  presence: { refreshModelCatalog: { states: ["context limits open"] } },
});

export const HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY = settingsEntry({
  id: "hold-notifications-for-background-work",
  section: "general",
  label: "Wait for background work before notifying",
  description:
    "Don't notify about a finished turn, or mark the session unread, while its background tasks, sub-agents or MCP tasks are still running. Approvals and questions still notify.",
  keywords: ["notifications", "unread", "badge", "background tasks", "sub-agents", "mcp", "quiet"],
});

export const TERMINAL_CLIPBOARD_ENTRY = settingsEntry({
  id: "terminal-clipboard",
  section: "devices",
  label: "Copying from terminals",
  description:
    "Control copying from all sessions and terminals on this server, in this browser or app. Allowing it lets terminal programs silently replace your clipboard with unwanted text or commands.",
  keywords: ["clipboard", "copy", "osc 52", "paste", "terminal programs"],
  // As the preference select names them.
  choices: ["Ask before copying", "Allow copying", "Block copying"],
});

export const OPEN_IN_DESKTOP_APP_ENTRY = settingsEntry({
  id: "open-in-desktop-app",
  available: (availability) => availability.desktopAppHandoff,
  section: "devices",
  label: "Open conversations in the desktop app",
  description:
    "When a conversation link opens in this browser and the Omnigent desktop app is running, open it there. Your browser may ask once to let this site reach apps on this device.",
  keywords: ["desktop", "app", "links", "browser", "open", "conversation", "hand off"],
});

export const ADMIN_VIEW_ENTRY = settingsEntry({
  id: "admin-view",
  available: (availability) => availability.adminView,
  section: "admin-view",
  label: "Admin view",
  description: "Turn off to use your normal session access.",
  keywords: ["admin", "administrator", "access", "permissions", "view"],
});

export const PROJECT_KANBAN_BOARD_ENTRY = settingsEntry({
  id: "project-kanban-board",
  section: "general",
  available: (availability) => availability.projectKanban,
  label: "Kanban board views",
  description: "Monitor a project's agents in one view and respond the moment one needs you.",
  keywords: ["kanban", "board", "projects", "agents", "view"],
});

export const BROWSER_AGENT_TOOLS_ENTRY = settingsEntry({
  id: "browser-agent-tools",
  section: "access",
  available: (availability) => availability.inAppBrowser,
  label: "Advanced browser tools for agents",
  description:
    "Let agents go back and forward, reload, manage tabs, hover, right-click, double-click, drag, scroll, press keys, and use dropdowns and checkboxes in the in-app browser. New sessions use this setting. Turning it off also stops these actions in existing sessions on this device.",
  keywords: ["browser", "agent", "tools", "tabs", "hover", "scroll", "desktop"],
});

export const TRUSTED_REMOTE_HOSTS_ENTRY = settingsEntry({
  id: "trusted-remote-hosts",
  section: "access",
  available: (availability) => availability.inAppBrowser,
  label: "Trusted remote hosts for localhost previews",
  description:
    "Remote hosts whose sessions may open localhost pages in the in-app browser. Trust stays in place until removed; a host id is stable across restarts, so only a brand-new host needs a new entry.",
  keywords: ["trusted", "remote", "host", "localhost", "preview", "sandbox", "desktop"],
  parts: {
    remove: "Remove trusted host",
    add: "Trust host",
    serverUrl: "Server URL",
    hostId: "Host ID",
  },
  nameTemplates: { remove: { before: "Remove trusted host " } },
});

export const PROACTIVE_AGENT_ENTRY = settingsEntry({
  id: "proactive-agent",
  section: "sessions",
  available: (availability) => availability.proactiveAgent,
  label: PROACTIVE_AGENT_DISPLAY_NAME,
  description:
    "Reads your recent sessions on a schedule and posts follow-ups, related information, and reminders to your Inbox.",
  keywords: ["proactive", "advisor", "inbox", "follow-ups", "reminders", "agent"],
  parts: { toggle: PROACTIVE_AGENT_DISPLAY_NAME, retry: "Retry" },
  presence: { retry: { states: ["could not load"] } },
});

/** The desktop app's shortcut that brings it forward; a row only desktop builds show. */
export const GLOBAL_SHORTCUT_ENTRY = settingsEntry({
  id: "global-shortcut",
  available: (availability) => availability.globalShortcut,
  section: "general",
  label: "Show Omnigent from anywhere",
  description:
    "A system-wide shortcut: it brings Omnigent to the front from any app, even when Omnigent is in the background.",
  keywords: [
    "shortcut",
    "hotkey",
    "keyboard",
    "global",
    "system-wide",
    "any app",
    "desktop",
    "bring to front",
    "window",
  ],
  // Named by the chord it holds, or by the prompt while it records one. The suggestion names
  // the free chord it proposes.
  parts: { recorder: "Shortcut", suggestion: "Use suggested shortcut" },
  nameTemplates: {
    recorder: { before: "Shortcut: " },
    suggestion: { before: "Use ", after: " instead" },
  },
  // Offered only after the shell couldn't register the chord.
  presence: { suggestion: { states: ["shortcut taken by another app"] } },
});

/** The desktop app's shortcut that opens the New Agent panel; macOS, with `floating_composer`. */
export const FLOATING_COMPOSER_SHORTCUT_ENTRY = settingsEntry({
  id: "floating-composer-shortcut",
  available: (availability) => availability.floatingComposerShortcut,
  section: "general",
  label: "Open New Agent from anywhere",
  description:
    "A system-wide shortcut: it opens the New Agent panel from any app, even when Omnigent is in the background.",
  keywords: [
    "shortcut",
    "hotkey",
    "keyboard",
    "global",
    "system-wide",
    "any app",
    "desktop",
    "new agent",
    "panel",
  ],
  // Named by the chord it holds, or by the prompt while it records one. The suggestion names
  // the free chord it proposes.
  parts: { recorder: "New Agent shortcut", suggestion: "Use suggested New Agent shortcut" },
  nameTemplates: {
    recorder: { before: "New Agent shortcut: " },
    suggestion: { before: "Use ", after: " instead" },
  },
  // Offered only after the shell couldn't register the chord.
  presence: { suggestion: { states: ["shortcut taken by another app"] } },
});

/** The desktop app's opt-in to size the window for the right panel; a row only desktop builds show. */
export const WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_ENTRY = settingsEntry({
  id: "widen-window-for-right-sidebar",
  available: (availability) => availability.widenWindowForRightSidebar,
  section: "devices",
  label: "Fit the window to the right panel",
  description:
    "Grows within the screen for wide content and shrinks back. Maximized and full-screen windows keep their size.",
  keywords: [
    "window",
    "resize",
    "wider",
    "width",
    "sidebar",
    "workspace",
    "panel",
    "desktop",
    "fit",
  ],
});

/** Both system-wide shortcuts' rows, by the shell's shortcut id; one control renders either. */
export const GLOBAL_SHORTCUT_ENTRIES = settingsEntryFamily({
  key: "global-shortcuts",
  members: ["show", "floatingComposer"],
  build: (shortcut) =>
    shortcut === "show" ? GLOBAL_SHORTCUT_ENTRY : FLOATING_COMPOSER_SHORTCUT_ENTRY,
});

export const LINK_PERMISSION_CHOICES = [
  { value: "", label: "Host default" },
  { value: "ask", label: "Ask" },
  { value: "plan", label: "Plan" },
  { value: "accept-edits", label: "Accept edits" },
  { value: "auto", label: "Auto" },
] as const;

const EDITING_LIMIT_SCOPE = { states: ["editing a limit scope"] } as const;

export const SESSION_CHOICE_ENTRY = settingsEntry({
  id: "session-choice",
  section: "routing",
  label: "Session routing",
  description: "Choose agents, permission tiers and running limits for the sessions agents open.",
  keywords: ["session choice"],
  parts: {
    open: "Session routing",
    linkPermission: "Link permission tier",
    addGroup: "Add group cap",
    addMember: "+ Add member",
    removeMember: "Remove member",
    clearReserve: "Clear reserve fields",
    groupMaximum: "Group max running",
    scopeAgent: "Limit scope agent",
    scopeHost: "Limit scope host",
    scopeModel: "Limit scope model",
    refreshModel: "Refresh models",
    refreshModels: "Refresh models",
  },
  partChoices: { linkPermission: LINK_PERMISSION_CHOICES.map((choice) => choice.label) },
  nameTemplates: {
    removeMember: { before: "Remove member " },
    scopeAgent: { before: "", after: " agent" },
    scopeHost: { before: "", after: " host" },
    scopeModel: { before: "", after: " model" },
    refreshModels: { before: "Refresh models for " },
  },
  overlays: {
    scopeAgent: { runtimeChoices: {} },
    scopeHost: { runtimeChoices: {} },
    scopeModel: { runtimeChoices: {} },
  },
  presence: {
    linkPermission: { states: ["editing a link"] },
    addGroup: { states: ["session choice open"] },
    addMember: { states: ["editing a group"] },
    removeMember: { states: ["group has several members"] },
    clearReserve: { states: ["group has reserve fields"] },
    groupMaximum: { states: ["editing a group"] },
    scopeAgent: EDITING_LIMIT_SCOPE,
    scopeHost: EDITING_LIMIT_SCOPE,
    scopeModel: EDITING_LIMIT_SCOPE,
    refreshModel: { states: ["agent model field has host"] },
    refreshModels: { states: ["agent with harness"] },
  },
});

export const AUTO_REVIEWER_ENTRY = settingsEntry({
  id: "auto-reviewer",
  section: "approvals",
  label: "Auto reviewer",
  description:
    "Configure the auto-permission reviewer for Pi's Auto mode and Antigravity's Omni auto (provider, model, fallback, reasoning effort, and review rules).",
  keywords: ["auto reviewer", "permission reviewer", "approvals", "omni auto", "pi", "自动审查员"],
  parts: {
    open: interfaceText("reviewerTitle"),
    enabled: interfaceText("reviewerEnableLabel"),
    provider: interfaceText("reviewerProviderLabel"),
    manageProviders: interfaceText("reviewerManageProviders"),
    model: interfaceText("reviewerModelLabel"),
    fallback: interfaceText("reviewerFallbackLabel"),
    effort: interfaceText("reviewerEffortLabel"),
    rules: interfaceText("reviewerRulesLabel"),
    restore: interfaceText("reviewerRulesRestore"),
    test: interfaceText("reviewerTestButton"),
    save: interfaceText("reviewerSaveButton"),
  },
  partChoices: {
    effort: [
      interfaceText("reviewerEffortDefault"),
      interfaceText("reviewerEffortOff"),
      interfaceText("reviewerEffortLow"),
      interfaceText("reviewerEffortMedium"),
      interfaceText("reviewerEffortHigh"),
    ],
  },
  presence: { manageProviders: { states: ["no providers"] } },
  nameAlternatives: {
    test: { busy: interfaceText("reviewerTesting") },
    save: { busy: interfaceText("reviewerSaving") },
  },
  overlays: {
    provider: { runtimeChoices: {} },
    model: { runtimeChoices: {} },
    fallback: { runtimeChoices: {} },
  },
});

const THIRD_PARTY_SPEECH = { states: ["third-party speech"] } as const;
const SEPARATE_CLEANUP = { states: ["separate cleanup"] } as const;

export const VOICE_INPUT_ENTRY = settingsEntry({
  id: "voice-input",
  section: "general",
  label: interfaceText("voiceInput"),
  description: "Choose speech-to-text and cleanup providers, instructions and a word list.",
  parts: {
    source: "Speech source",
    speechProvider: "Speech provider",
    speechModel: "Speech model",
    speechMethod: "Speech method",
    speechTest: "Test",
    oneStep: "Also clean up in the same request",
    transcriptInstructions: "Transcription instructions",
    transcriptRestore: "Restore transcription default",
    words: "Voice word list",
    cleanup: "Voice cleanup mode",
    cleanupProvider: "Cleanup provider",
    cleanupModel: "Voice cleanup model",
    cleanupTest: "Test",
    timeout: "Voice cleanup timeout",
    instructions: "Voice cleanup instructions",
    restore: "Restore default",
    save: "Save voice settings",
  },
  partChoices: {
    source: ["Built-in · server first", "Built-in · browser first", "Third-party provider"],
    speechMethod: ["Audio transcription", "Audio chat + cleanup"],
    cleanup: ["On", "Off"],
  },
  presence: {
    speechProvider: THIRD_PARTY_SPEECH,
    speechModel: THIRD_PARTY_SPEECH,
    speechMethod: THIRD_PARTY_SPEECH,
    speechTest: THIRD_PARTY_SPEECH,
    oneStep: { states: ["speech supports audio chat"] },
    transcriptInstructions: THIRD_PARTY_SPEECH,
    transcriptRestore: THIRD_PARTY_SPEECH,
    cleanupProvider: SEPARATE_CLEANUP,
    cleanupModel: SEPARATE_CLEANUP,
    cleanupTest: SEPARATE_CLEANUP,
  },
  nameAlternatives: {
    speechTest: { busy: "Testing…" },
    cleanupTest: { busy: "Testing…" },
    save: { busy: "Saving…" },
  },
  overlays: {
    source: {},
    speechProvider: { runtimeChoices: {} },
    speechModel: { runtimeChoices: {} },
    speechMethod: {},
    cleanup: {},
    cleanupProvider: { runtimeChoices: {} },
    cleanupModel: { runtimeChoices: {} },
  },
  focus: "source",
});

export const TASK_BOARD_ATTENTION_ENTRY = settingsEntry({
  id: "task-board-attention",
  section: "general",
  available: (availability) => availability.taskBoardAttention,
  label: "Reminders and digests",
  description: "Time zone, wake caps, quiet hours, auto-watch, and digest schedules.",
  keywords: [
    "task board",
    "attention",
    "reminders",
    "digests",
    "quiet hours",
    "timezone",
    "auto-watch",
  ],
  parts: {
    timezone: "Time zone",
    useBrowserTz: "Use browser time zone",
    windowMinutes: "Merge window",
    capHour: "Max wakes per session per hour",
    capDay: "Max wakes per session per day",
    quietHours: "Quiet hours",
    quietStart: "Quiet hours start",
    quietEnd: "Quiet hours end",
    autoWatchCreated: "Created",
    autoWatchDispatched: "Assigned",
    autoWatchReplied: "Commented",
    addMorningDigest: "Add morning digest",
    addCustomDigest: "Add custom digest",
    previewDigest: "Preview digest",
    editDigest: "Edit digest",
    deleteDigest: "Delete digest",
    digestName: "Digest name",
    digestRrule: "Schedule (RRULE)",
    digestTarget: "Deliver to",
    loadMoreSessions: "Load more sessions",
    digestSessionKind: "Sessions counted",
    digestScopeProject: "Scope project",
    digestScopeSources: "Sources (comma-separated, empty = all)",
    digestReason: "Digest category",
    digestUnseenOnly: "Only changes since last run",
    digestSkipEmpty: "Skip when empty",
    previewEditingDigest: "Preview",
    cancelDigest: "Cancel",
    saveDigest: "Save",
  },
  nameTemplates: {
    previewDigest: { before: "Preview " },
    editDigest: { before: "Edit " },
    deleteDigest: { before: "Delete " },
    digestScopeProject: { before: "Include project " },
    digestReason: { before: "Digest category: " },
  },
  presence: {
    useBrowserTz: { states: ["different timezone"] },
    quietStart: { states: ["quiet hours enabled"] },
    quietEnd: { states: ["quiet hours enabled"] },
    previewDigest: { states: ["has digests"] },
    editDigest: { states: ["has digests"] },
    deleteDigest: { states: ["has digests"] },
    digestName: { states: ["editing digest"] },
    digestRrule: { states: ["editing digest"] },
    digestTarget: { states: ["editing digest"] },
    loadMoreSessions: { states: ["more sessions"] },
    digestSessionKind: { states: ["editing digest"] },
    digestScopeProject: { states: ["editing digest"] },
    digestScopeSources: { states: ["editing digest"] },
    digestReason: { states: ["editing digest"] },
    digestUnseenOnly: { states: ["editing digest"] },
    digestSkipEmpty: { states: ["editing digest"] },
    previewEditingDigest: { states: ["editing digest"] },
    cancelDigest: { states: ["editing digest"] },
    saveDigest: { states: ["editing digest"] },
  },
  overlays: {
    timezone: { runtimeChoices: {} },
    digestTarget: { runtimeChoices: {} },
  },
  partChoices: {
    windowMinutes: ["15 min", "30 min", "60 min"],
    capHour: ["1×", "2×", "3×", "5×", "10×"],
    capDay: ["10×", "20×", "40×", "60×"],
    digestSessionKind: ["All sessions", "Root sessions only", "Child sessions only"],
  },
});

export const TEST_NOTICE_ENTRY = settingsEntry({
  id: "test-run-notices",
  section: "general",
  available: (availability) => availability.taskBoardTestNotices,
  label: "Test run notices",
  description: "Choose when a finished test run notifies the session that submitted it.",
  keywords: ["task board", "test runs", "notifications", "test environments"],
  parts: { environment: "Test run notification policy" },
  partChoices: { environment: ["Only on failure", "Every finished run", "Never"] },
  nameTemplates: { environment: { before: "Notification policy for " } },
});

export const TASK_BOARD_ORGANIZER_ENTRY = settingsEntry({
  id: "task-board-settings",
  section: "general",
  available: (availability) => availability.taskBoardOrganizer === true,
  label: taskBoardText("board.title"),
  description: taskBoardText("organizer.settingsLink"),
  parts: { open: taskBoardText("board.title"), organizer: taskBoardText("organizer.openSettings") },
  partLabels: { organizer: taskBoardText("organizer.title") },
  presence: { organizer: { states: ["task board open"] } },
});

export const SESSION_PEER_REACH_ENTRY = settingsEntry({
  id: "session-peer-reach",
  section: "sessions",
  available: (availability) => availability.sessionCollab === true,
  label: interfaceText("peerReachTitle"),
  description: interfaceText("peerReachDescription"),
  keywords: [
    "session collaboration",
    "peer reach",
    "messages between sessions",
    "child sessions",
    "cross-tree",
    "scope",
    "restore default",
    "会话协作",
    "会话间消息",
    "子会话",
    "跨树",
    "默认范围",
  ],
  parts: {
    childPeerReach: interfaceText("peerReachChildLabel"),
    crossTreeInitiator: interfaceText("peerReachCrossTreeLabel"),
    restoreDefault: interfaceText("peerReachRestoreDefault"),
    retry: interfaceText("peerReachRetry"),
  },
  partChoices: {
    childPeerReach: [
      interfaceText("peerReachChildNone"),
      interfaceText("peerReachChildTree"),
      interfaceText("peerReachChildProject"),
      interfaceText("peerReachChildOwner"),
    ],
    crossTreeInitiator: [
      interfaceText("peerReachCrossTreeNone"),
      interfaceText("peerReachCrossTreeParent"),
      interfaceText("peerReachCrossTreeChild"),
      interfaceText("peerReachCrossTreeBoth"),
    ],
  },
  presence: {
    retry: { states: ["save failed"] },
  },
  focus: "childPeerReach",
});

export const GENERAL_SETTINGS = [
  TASK_BOARD_ORGANIZER_ENTRY,
  AUTO_REVIEWER_ENTRY,
  VOICE_INPUT_ENTRY,
  SUBMIT_WITH_MOD_ENTER_ENTRY,
  ALWAYS_STEER_ENTRY,
  SEND_VIEWING_MARKER_ENTRY,
  PROMPT_SNIPPETS_ENTRY,
  CLEAR_BROWSER_DRAFTS_ENTRY,
  BACKGROUND_SESSION_TITLES_ENTRY,
  SESSION_TITLE_INSTRUCTIONS_ENTRY,
  SESSION_CHOICE_ENTRY,
  SESSION_PEER_REACH_ENTRY,
  OPEN_AT_LATEST_ENTRY,
  ADVANCE_AFTER_SEND_ENTRY,
  CARD_FOLD_ENTRY,
  APPROVAL_TIMEOUT_ENTRY,
  STANDING_APPROVAL_DEFAULTS_ENTRY,
  SOUND_ALERTS_ENTRY,
  FILE_LINK_ACCESS_ENTRY,
  GENERAL_JUMP_LINKS_ENTRY,
  PARENT_SESSIONS_ENTRY,
  CHILD_SESSIONS_ENTRY,
  KEEP_WARM_ENTRY,
  CONTEXT_LIMITS_ENTRY,
  OPEN_SUBAGENTS_IN_PANEL_ENTRY,
  QUOTA_RECOVERY_ENTRY,
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY,
  TERMINAL_CLIPBOARD_ENTRY,
  OPEN_IN_DESKTOP_APP_ENTRY,
  ADMIN_VIEW_ENTRY,
  PROJECT_KANBAN_BOARD_ENTRY,
  BROWSER_AGENT_TOOLS_ENTRY,
  TRUSTED_REMOTE_HOSTS_ENTRY,
  PROACTIVE_AGENT_ENTRY,
  TASK_BOARD_ATTENTION_ENTRY,
  TEST_NOTICE_ENTRY,

  GLOBAL_SHORTCUT_ENTRY,
  FLOATING_COMPOSER_SHORTCUT_ENTRY,
  WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_ENTRY,
] as const;
