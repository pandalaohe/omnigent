import { authenticatedFetch } from "@/lib/identity";
import { isRecord } from "@/lib/toolValue";

export interface DiscussionRow {
  id: string;
  starting_session_id: string;
  question: string;
  status: "starting" | "setup" | "running" | "paused" | "asking" | "closing" | "adjourned";
  round: number;
  max_rounds: number;
  read_only: boolean;
}
export interface AskOption {
  choice: string;
  label: string;
}
export interface Answer {
  choice: string;
  rounds?: number;
  minutes?: number;
}
export interface Evidence {
  id: string;
  title: string;
  by_seat: string;
  round: number;
  excerpt: string;
  authorized: boolean;
  redacted?: boolean;
  full_available?: boolean;
  source: string;
}
export interface SeatApproval {
  seat_letter: string;
  seat_session_id: string;
  seat_title: string;
  elicitation_id: string;
  event: Record<string, unknown>;
}
export type Sourcing = "reuse" | "starter" | "fresh_others" | "fresh_all";
export type SeatSource =
  | { session_id: string; auto_source?: boolean }
  | { create: { agent_id?: string; host_id?: string; workspace?: string } };
export interface DiscussionSetup {
  starting_session_id: string;
  question: string;
  seats: (SeatSource & { letter: string; role: "moderator" | "member" })[];
  settings: {
    seat_sourcing: Sourcing;
    max_seats: number;
    max_rounds: number;
    max_minutes: number;
    at_limit: "ask" | "cut";
    early_stop_resolved: boolean;
    early_stop_no_change: boolean;
  };
}
export interface Summary {
  discussion_id: string;
  starting_session_id: string;
  question: string;
  auto_assembled?: boolean;
  stop_reason?: string;
  settled_points?: unknown[];
  contested_points?: unknown[];
  open_objections?: unknown[];
  dissent?: unknown[];
  gaps?: unknown[];
  follow_ups?: unknown[];
  evidence_ids?: string[];
}
export interface Discussion extends DiscussionRow {
  pending_approvals?: SeatApproval[];
  settings: { at_limit: "cut" | "ask" };
  clock_checkpoint_s: number;
  max_time_s: number;
  seats: {
    letter: string;
    role: string;
    session_id: string;
    state: string;
    owes_reason?: string | null;
  }[];
  decision_version: number;
  decision: {
    points?: { id: string; text: string; agreed: boolean; cites: string[] }[];
    objections?: { id: string; text: string; status: string; by: string; how: string | null }[];
  };
  contributions: {
    id: string;
    seat_letter: string;
    round: number;
    stance: string;
    text: string;
    cites: string[];
    created_at: number;
  }[];
  contributions_next_cursor: string | null;
  open_ask: { ask_id: string; hit_limits: string[]; options: AskOption[] } | null;
  summary: Partial<Summary> | null;
  stop_reason: string | null;
  evidence: Evidence[];
}
export type Action =
  | { action: "pause" | "resume" | "end" }
  | { action: "interject"; target: string; text: string }
  | ({ action: "answer_ask"; ask_id: string } & Answer);

export function summaryFromItem(item: Record<string, unknown>): Summary | null {
  const value = item.resource;
  if (
    item.type !== "resource_event" ||
    item.event_type !== "session.discussion.summary" ||
    item.resource_type !== "discussion_summary" ||
    !isRecord(value) ||
    typeof value.discussion_id !== "string" ||
    !value.discussion_id ||
    typeof value.starting_session_id !== "string" ||
    !value.starting_session_id ||
    typeof value.question !== "string"
  )
    return null;
  return {
    ...value,
    discussion_id: value.discussion_id,
    starting_session_id: value.starting_session_id,
    question: value.question,
  };
}

export function discussionUrl(session: string, id: string) {
  return `/c/${encodeURIComponent(session)}?discussion=${encodeURIComponent(id)}`;
}
export function statusLabel(row: DiscussionRow) {
  return {
    starting: "准备中",
    setup: "准备中",
    running: `第 ${row.round}/${row.max_rounds} 轮`,
    paused: "已暂停",
    asking: "等你决定",
    closing: "收尾中",
    adjourned: "已散会",
  }[row.status];
}

async function request<T>(url: string, options: RequestInit): Promise<T> {
  const response = await authenticatedFetch(url, options);
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(error?.error?.message ?? error?.message ?? `请求失败 (${response.status})`);
  }
  return response.json();
}
export function listDiscussions(session: string, after: string | null, signal: AbortSignal) {
  return request<{ items: DiscussionRow[]; next_cursor: string | null }>(
    `/v1/sessions/${encodeURIComponent(session)}/discussions${after ? "?after=" + encodeURIComponent(after) : ""}`,
    { signal },
  );
}
export function discussionPath(id: string) {
  return "/v1/discussions/" + encodeURIComponent(id);
}
export function createDiscussion(setup: DiscussionSetup) {
  return request<DiscussionRow>("/v1/discussions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(setup),
  });
}
export function getEvidenceText(discussion: string, id: string, signal: AbortSignal) {
  return request<{ id: string; full_text: string; redacted: boolean; host: string }>(
    discussionPath(discussion) + "/evidence/" + encodeURIComponent(id.slice(1)) + "/full",
    { signal, cache: "no-store" },
  );
}
export function getRecord(id: string, signal: AbortSignal, after?: string) {
  return request<Discussion>(
    discussionPath(id) + "?limit=200" + (after ? "&after=" + encodeURIComponent(after) : ""),
    { signal },
  );
}
interface PageTail {
  cursor: string;
  offset: number;
}
type LoadedDiscussion = Discussion & { tail?: PageTail };

// Completed contribution pages are append-only. Refresh the tail with the live record.
export async function loadDiscussion(
  id: string,
  session: string,
  signal: AbortSignal,
  previous?: LoadedDiscussion,
) {
  const contributions = previous?.contributions.slice(0, previous.tail?.offset ?? 0) ?? [];
  async function readPage(tail?: PageTail): Promise<LoadedDiscussion> {
    const record = await getRecord(id, signal, tail?.cursor);
    if (record.starting_session_id !== session) throw new Error("请从发起会话打开讨论");
    contributions.push(...record.contributions);
    if (!record.contributions_next_cursor) return { ...record, contributions, tail };
    return readPage({ cursor: record.contributions_next_cursor, offset: contributions.length });
  }
  return readPage(previous?.tail);
}
export function postAction(id: string, action: Action) {
  return request<{ status?: string }>(discussionPath(id) + "/actions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(action),
  });
}
