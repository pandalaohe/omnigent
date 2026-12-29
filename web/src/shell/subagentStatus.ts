// Canonical status classification + dot palette shared by the Subagents
// list (SubagentsPanel) and the graph/tree view (SubagentsGraphView), so
// the two never drift. The list view is the source of truth; both views
// classify an agent's activity and color its status dot from here.

import type { ChildSessionInfo, ChildSessionDisplayActivity } from "@/hooks/useChildSessions";
import { sanitizeRouterRefusalMessage } from "@/lib/poolRecoveryText";
import { uiLanguage } from "@/lib/uiLanguage";
import { childStatusText, type ChildActivity, type ChildStatusOptions } from "./ChildStatus";

// Collapsed activity of an agent, shared by the main row (derived from the
// parent session's snapshot status) and the child rows (derived from the
// server's authoritative display_activity evidence, with conservative
// fallbacks for legacy summaries).
export type AgentActivity = ChildActivity;

export interface AgentStatus {
  activity: AgentActivity;
  /** Human label, shown inline for notable states and always in the tooltip. */
  label: string;
  /** Concise localized reason (or error detail) for the tooltip / accessible label. */
  details?: string;
}

export type ChildDisplayActivity = ChildSessionDisplayActivity;

// Error codes that mean "the runner went away", not "the task failed".
// ``runner_disconnected`` is published when the SSE relay's tunnel drops
// mid-stream; ``runner_failed_to_start`` / ``runner_process_crash`` when a bound
// runner reports an unexpected exit. Both are surfaced via ``last_task_error.code`` (child
// rows) / the session snapshot's ``lastTaskError.code`` (main row). A
// genuine task failure carries any other code (or none), so it still
// renders the red "Failed" pill.
const RUNNER_DISCONNECT_CODES = new Set([
  "runner_disconnected",
  "runner_failed_to_start",
  "runner_process_crash",
]);

export function isRunnerDisconnectCode(code: string | null | undefined): boolean {
  return code != null && RUNNER_DISCONNECT_CODES.has(code);
}

function firstErrorLine(message: string): string {
  const first = message
    .split(/\r?\n/)
    .map((line) => line.trim())
    .find(Boolean);
  return first ?? message;
}

function sanitizedRecoveryDetail(message: string): string {
  const clean = sanitizeRouterRefusalMessage(message) ?? message;
  return firstErrorLine(clean);
}

// Dot color per dot-rendered state — the single source of truth for both
// views. Working uses the animated running treatment and awaiting uses the
// "Needs response" treatment, so both are excluded here. Active quiet states
// read in the blue --session-active hue; lost/uncertain/passive states read
// in the neutral grey --muted-foreground; only failed is destructive.
const DOT_TONE: Record<Exclude<AgentActivity, "working" | "awaiting">, string> = {
  done: "bg-session-active/55",
  failed: "bg-destructive",
  disconnected: "bg-muted-foreground",
  unverified: "bg-muted-foreground",
  idle: "bg-session-active/55",
  launching: "bg-session-active/70",
  queued: "bg-session-active/55",
  "test-queued": "bg-session-active/70",
  testing: "bg-session-active",
  parent: "bg-muted-foreground",
  peer: "bg-muted-foreground",
  waiting: "bg-muted-foreground",
  pending: "bg-muted-foreground",
  cancelled: "bg-muted-foreground",
};

/**
 * Map an agent activity to its status-dot color className. Shared by the list
 * and graph views so a given status renders an identical dot in both.
 * ``working`` and ``awaiting`` are rendered specially and are excluded.
 */
export function activityDotClassName(
  activity: Exclude<AgentActivity, "working" | "awaiting">,
): string {
  return DOT_TONE[activity];
}

function statusWithCopy(
  activity: ChildActivity,
  language: string,
  options?: ChildStatusOptions,
  detailOverride?: string,
): AgentStatus {
  const copy = childStatusText(activity, language, options);
  return { activity, label: copy.label, details: detailOverride ?? copy.details };
}

function displayStatus(
  child: ChildSessionInfo,
  display: ChildDisplayActivity,
  language: string,
): AgentStatus {
  const options: ChildStatusOptions = {
    test: display.test,
    ahead: display.ahead,
    needsResponse: display.needs_response === true,
    queueReason: display.queue_reason,
    background: display.background === true,
    target: display.state === "peer" ? display.target : undefined,
  };
  let detailOverride: string | undefined;
  if ((display.state === "failed" || display.state === "disconnected") && child.last_task_error) {
    detailOverride = sanitizedRecoveryDetail(child.last_task_error.message);
  }
  return statusWithCopy(display.state, language, options, detailOverride);
}

function legacyStatus(child: ChildSessionInfo, language: string): AgentStatus {
  // Actionable pending input wins over any legacy busy flag.
  if (child.pending_elicitations_count > 0) {
    return statusWithCopy("awaiting", language);
  }
  if (child.activity_unverified) {
    return statusWithCopy("unverified", language);
  }
  if (child.native_activity_unverified && child.busy && !child.last_task_error) {
    return statusWithCopy("unverified", language);
  }
  // A runner disconnect/exit is NOT a task failure — branch on the error
  // code before the generic failed paths so it renders the quiet grey
  // disconnected state instead of the red "Failed" state.
  if (isRunnerDisconnectCode(child.last_task_error?.code)) {
    const details = child.last_task_error
      ? sanitizedRecoveryDetail(child.last_task_error.message)
      : undefined;
    return statusWithCopy("disconnected", language, undefined, details);
  }
  if (child.last_task_error) {
    return statusWithCopy(
      "failed",
      language,
      undefined,
      sanitizedRecoveryDetail(child.last_task_error.message),
    );
  }
  if (child.current_task_status === "failed") {
    return statusWithCopy("failed", language);
  }
  if (["cancelled", "stopped", "killed"].includes(child.current_task_status ?? "")) {
    return statusWithCopy("cancelled", language);
  }
  if (child.current_task_status === "waiting") {
    return statusWithCopy("waiting", language);
  }
  if (child.current_task_status === "queued") {
    return statusWithCopy("queued", language);
  }
  if (child.current_task_status === "launching") {
    return statusWithCopy("launching", language);
  }
  // Older servers also report "completed" on idle, including unfinished waits.
  // Legacy busy/in_progress, idle, null and arbitrary statuses lack current
  // server evidence: surface uncertainty instead of checking or spinning
  // without proof.
  return statusWithCopy("unverified", language);
}

/**
 * Resolve a child session's display status.
 *
 * @param child - One child-session summary from the poll.
 * @param language - UI language (defaults to the active UI language).
 * @returns The collapsed activity + its localized label and reason.
 */
export function childStatus(child: ChildSessionInfo, language: string = uiLanguage): AgentStatus {
  const display = child.display_activity;
  if (display) return displayStatus(child, display, language);
  return legacyStatus(child, language);
}

/**
 * Resolve the parent ("main"/root) session's display status from its snapshot.
 *
 * @param status - ``session.status`` from the snapshot, e.g. ``"running"``,
 *   or ``undefined`` while the snapshot is still loading.
 * @param lastTaskError - The snapshot's ``lastTaskError`` (code + message),
 *   used to tell a benign runner disconnect/exit apart from a real failure
 *   when ``status === "failed"``.
 * @returns The collapsed activity + its label.
 */
export function sessionStatus(
  status: string | undefined,
  lastTaskError?: { code: string; message: string } | null,
): AgentStatus {
  if (status === "launching") return { activity: "launching", label: "Launching" };
  if (status === "running") return { activity: "working", label: "Working" };
  if (status === "failed") {
    // A runner disconnect/exit collapses the snapshot to ``failed`` but
    // preserves the cause in ``lastTaskError.code`` — branch on it before
    // the generic failed path so it reads as a quiet grey disconnected dot,
    // not a real failure.
    if (isRunnerDisconnectCode(lastTaskError?.code)) {
      const clean = lastTaskError
        ? (sanitizeRouterRefusalMessage(lastTaskError.message) ?? lastTaskError.message)
        : undefined;
      return {
        activity: "disconnected",
        label: "Disconnected",
        details: clean ? firstErrorLine(clean) : undefined,
      };
    }
    return { activity: "failed", label: "Failed" };
  }
  return { activity: "idle", label: "Idle" };
}
