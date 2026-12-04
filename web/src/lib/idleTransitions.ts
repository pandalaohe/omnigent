// Pure detection of a conversation finishing a turn (`running` →
// `idle`/`failed`).
//
// Split out from useIdleNotifications so the "which sessions newly
// changed" decision is unit-testable without React or the Notification
// global. The hook owns the previous-snapshot ref; this module only
// diffs two snapshots.
//
// Archived sessions are excluded from every output here — archiving means
// "stop showing me this". The snapshot builders still record them, so
// unarchiving diffs against real prior state, not a phantom transition.

import type { Conversation } from "@/hooks/useConversations";
import { getConversationForegroundStatus } from "@/hooks/useSessionState";
import { pendingApprovalCount } from "@/lib/inbox";
import { RUNNER_LOG_RUNAWAY_LABEL_KEY } from "@/lib/runnerLogRunaway";
import { isConversationMuted, showsUnreadFor } from "@/lib/sessionMute";

// Statuses that mean "the agent stopped working and is waiting on the
// user" — the moment worth surfacing. "running" is excluded (still
// working); "failed" is included (a stop the user should see).
const TERMINAL_STATUSES: ReadonlySet<string> = new Set(["idle", "failed"]);

export type ConversationStatus = NonNullable<Conversation["status"]>;

export interface ElicitationAttention {
  count: number;
  ids?: readonly string[];
  key?: string | null;
}

export function hasNewActionableApproval(
  previous: ElicitationAttention,
  next: ElicitationAttention,
  seen = new Set(previous.ids),
): boolean {
  if (!previous.ids || !next.ids) return next.count > previous.count;
  return (
    next.ids.some((id) => !seen.has(id)) ||
    (next.ids.length > 0 &&
      next.ids.length === previous.ids.length &&
      next.ids.every((id) => previous.ids?.includes(id)) &&
      !!previous.key &&
      !!next.key &&
      next.key !== previous.key)
  );
}

/** Snapshot of each conversation's last-known status, keyed by id. */
export function buildStatusMap(conversations: Conversation[]): Map<string, ConversationStatus> {
  const map = new Map<string, ConversationStatus>();
  for (const conversation of conversations) {
    const status = getConversationForegroundStatus(conversation);
    if (status !== undefined) map.set(conversation.id, status);
  }
  return map;
}

/**
 * Conversations whose status went `running` → `idle`/`failed` between
 * the previous snapshot and the current list.
 *
 * Requiring the *previous* status to be exactly `running` means a fresh
 * page load (empty `previous`) fires nothing, and steady-state idle rows
 * never re-notify on a poll refresh — only a genuine finish does.
 */
export function detectIdleTransitions(
  previous: Map<string, ConversationStatus>,
  conversations: Conversation[],
): Conversation[] {
  return conversations.filter((conversation) => {
    if (conversation.archived || isConversationMuted(conversation)) return false;
    const status = getConversationForegroundStatus(conversation);
    if (status === undefined || !TERMINAL_STATUSES.has(status)) return false;
    return previous.get(conversation.id) === "running";
  });
}

/** Snapshot of each conversation's pending-elicitation count, keyed by id. */
export function buildElicitationMap(
  conversations: Conversation[],
): Map<string, ElicitationAttention> {
  const map = new Map<string, ElicitationAttention>();
  for (const conversation of conversations) {
    map.set(conversation.id, {
      count: pendingApprovalCount(conversation),
      ids: conversation.pending_approval_ids,
      key: conversation.pending_elicitation_key,
    });
  }
  return map;
}

/**
 * Conversations with newly actionable prompt ids. Older servers provide
 * only counts, so count increases remain the fallback for those rows.
 *
 * Requiring a previous entry (\`previous.has(id)\`) means a fresh page load
 * with already-pending elicitations fires nothing; only a genuine increase
 * observed by this client does. A 0 → 1 change fires (previous entry is 0);
 * a steady count or a decrease (the user answered) does not.
 */
export function detectNewElicitations(
  previous: Map<string, ElicitationAttention>,
  conversations: Conversation[],
): Conversation[] {
  const seen = new Set([...previous.values()].flatMap((attention) => attention.ids ?? []));
  const emittedKeys = new Set<string>();
  return conversations.filter((conversation) => {
    if (conversation.archived || isConversationMuted(conversation)) return false;
    const prior = previous.get(conversation.id);
    if (prior === undefined) return false;
    const ids = conversation.pending_approval_ids;
    const key = conversation.pending_elicitation_key;
    if (key && emittedKeys.has(key)) return false;
    const hasNew = hasNewActionableApproval(
      prior,
      { ids, key, count: pendingApprovalCount(conversation) },
      seen,
    );
    for (const id of ids ?? []) seen.add(id);
    if (hasNew && key) emittedKeys.add(key);
    return hasNew;
  });
}

/**
 * Snapshot of each conversation's runaway-log flag value, keyed by id.
 *
 * Unflagged sessions seed as `""` (not absent), so a session that gets
 * flagged after this client first saw it still diffs as a change.
 */
export function buildRunnerLogRunawayMap(conversations: Conversation[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const conversation of conversations) {
    map.set(conversation.id, conversation.labels?.[RUNNER_LOG_RUNAWAY_LABEL_KEY] ?? "");
  }
  return map;
}

/**
 * Conversations whose runaway-log flag value changed since the previous
 * snapshot — i.e. the host reported a new detection (the value is the
 * report instant, so a re-report is a new value).
 *
 * Requiring a previous entry means a fresh page load with an already-set
 * flag fires nothing, mirroring the idle/elicitation fresh-load behavior;
 * an unchanged value never re-fires, which is the session-id + value dedupe.
 */
export function detectNewRunnerLogRunaways(
  previous: Map<string, string>,
  conversations: Conversation[],
): Conversation[] {
  return conversations.filter((conversation) => {
    if (conversation.archived) return false;
    const current = conversation.labels?.[RUNNER_LOG_RUNAWAY_LABEL_KEY] ?? "";
    if (current === "") return false;
    const prior = previous.get(conversation.id);
    return prior !== undefined && prior !== current;
  });
}

/**
 * Pure derivation of the "unread sessions" set that drives the dock/taskbar
 * badge. Recomputed from the full conversation list every tick — no
 * accumulated client-side state — so the badge matches what the sidebar
 * flags as needing attention, including sessions that finished while this
 * window wasn't open.
 *
 * Muted sessions never count, and output held for background work (see
 * `showsUnreadFor`) counts once that work ends. Otherwise a session counts
 * as unread when it is NOT actively viewed (the window is
 * focused AND it's the open conversation — the one suppression rule; a
 * blurred window means even the open conversation counts) AND either:
 *
 *   * it has pending elicitations (the sidebar's "awaiting input" badge), or
 *   * \`isUnseen\` says it has activity since the user last had it open (the
 *     sidebar's unread dot — see \`isConversationUnseen\`).
 *
 * \`isUnseen\` is injected rather than imported so this module stays free of
 * localStorage and directly unit-testable.
 *
 * :param conversations: The current conversation list.
 * :param activeId: The conversation currently open in the UI, or undefined
 *   when on a non-chat route, e.g. \`"conv_a"\`.
 * :param windowFocused: Whether the app window itself has focus.
 * :param isUnseen: Predicate matching \`isConversationUnseen\`'s signature —
 *   whether a session has unseen activity, given its id, \`updated_at\`, and
 *   status.
 * :returns: The unread-session id set; its size is the badge number.
 */
export function computeUnreadBadgeIds(
  conversations: Conversation[],
  activeId: string | undefined,
  windowFocused: boolean,
  isUnseen: (id: string, updatedAt: number, status: string | undefined) => boolean,
): Set<string> {
  const unread = new Set<string>();
  for (const conversation of conversations) {
    if (conversation.archived || isConversationMuted(conversation)) continue;
    if (windowFocused && conversation.id === activeId) continue;
    const awaiting = pendingApprovalCount(conversation) > 0;
    const unseen = isUnseen(
      conversation.id,
      conversation.updated_at,
      getConversationForegroundStatus(conversation),
    );
    if (awaiting || showsUnreadFor(conversation, unseen)) {
      unread.add(conversation.id);
    }
  }
  return unread;
}
