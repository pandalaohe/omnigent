import { settingsEntry } from "./types";

export const MULTI_SESSION_TABS = [
  { id: "session-choice", label: "Session choice" },
  { id: "session-collab", label: "Session collaboration" },
  { id: "parent-sessions", label: "Parent sessions" },
  { id: "child-sessions", label: "Child sessions" },
  { id: "keep-warm", label: "Keep-warm" },
] as const;

export type MultiSessionTabId = (typeof MULTI_SESSION_TABS)[number]["id"];

export const MULTI_SESSION_TABS_ENTRY = settingsEntry({
  id: "multi-session",
  section: "multi-session",
  label: "Multi-session",
  description: "Session choice, collaboration, parent auto-rotation, child sessions and keep-warm.",
  keywords: [
    "multi-session",
    "session choice",
    "collaboration",
    "parent sessions",
    "child sessions",
    "keep-warm",
  ],
  parts: { tab: "Multi-session view" },
  partChoices: { tab: MULTI_SESSION_TABS.map((tab) => tab.label) },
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
  section: "multi-session",
  label: "Session choice",
  description: "Choose agents, permission tiers and running limits for new sessions.",
  revealedBy: {
    entry: MULTI_SESSION_TABS_ENTRY.id,
    part: "tab",
    choice: MULTI_SESSION_TABS[0].label,
  },
  parts: {
    linkPermission: "Link permission tier",
    addGroup: "Add group cap",
    addMember: "+ Add member",
    removeMember: "Remove member",
    clearReserve: "Clear reserve fields",
    groupMaximum: "Group max running",
    scopeAgent: "Limit scope agent",
    scopeHost: "Limit scope host",
    scopeModel: "Limit scope model",
  },
  partChoices: { linkPermission: LINK_PERMISSION_CHOICES.map((choice) => choice.label) },
  nameTemplates: {
    removeMember: { before: "Remove member " },
    scopeAgent: { before: "", after: " agent" },
    scopeHost: { before: "", after: " host" },
    scopeModel: { before: "", after: " model" },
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
  },
});

export const SESSION_COLLAB_ENTRY = settingsEntry({
  id: "session-collab",
  section: "multi-session",
  available: (availability) => availability.sessionCollab,
  label: "Session collaboration",
  description: "Peer messaging and cross-session collaboration defaults.",
  keywords: ["collaboration", "peer", "messaging", "multi-session"],
  revealedBy: {
    entry: MULTI_SESSION_TABS_ENTRY.id,
    part: "tab",
    choice: MULTI_SESSION_TABS[1].label,
  },
});

export const PARENT_SESSIONS_ENTRY = settingsEntry({
  id: "parent-sessions",
  section: "multi-session",
  label: "Parent sessions",
  description: "Auto-rotation thresholds for parent sessions running low on context.",
  keywords: ["parent", "auto-rotation", "handover", "compactions", "multi-session"],
  revealedBy: {
    entry: MULTI_SESSION_TABS_ENTRY.id,
    part: "tab",
    choice: MULTI_SESSION_TABS[2].label,
  },
});

export const CHILD_SESSIONS_ENTRY = settingsEntry({
  id: "child-sessions",
  section: "multi-session",
  label: "Child sessions",
  description:
    "Child session limits, standing approvals, idle check-ins and offline host archiving.",
  keywords: ["child", "sub-agents", "standing approvals", "check-ins", "idle", "offline hosts"],
  revealedBy: {
    entry: MULTI_SESSION_TABS_ENTRY.id,
    part: "tab",
    choice: MULTI_SESSION_TABS[3].label,
  },
});

export const KEEP_WARM_ENTRY = settingsEntry({
  id: "keep-warm",
  section: "multi-session",
  label: "Keep-warm",
  description: "Keep-warm schedules and limits by agent and host.",
  keywords: ["keep-warm", "warm", "ping", "cache", "hosts", "agents"],
  revealedBy: {
    entry: MULTI_SESSION_TABS_ENTRY.id,
    part: "tab",
    choice: MULTI_SESSION_TABS[4].label,
  },
});

export const MULTI_SESSION_SETTINGS = [
  MULTI_SESSION_TABS_ENTRY,
  SESSION_CHOICE_ENTRY,
  SESSION_COLLAB_ENTRY,
  PARENT_SESSIONS_ENTRY,
  CHILD_SESSIONS_ENTRY,
  KEEP_WARM_ENTRY,
] as const;
