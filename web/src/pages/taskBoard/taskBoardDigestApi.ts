import { keepPreviousData, useQuery, type QueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { useBoardCadence } from "./taskBoardPreferences";
import { t } from "./taskBoardText";

export type DigestStatus =
  "awaiting_acceptance" | "needs_you" | "running" | "not_moving" | "done" | "shelved";

export type NotMovingReason =
  | "session_failed"
  | "host_offline"
  | "blocked_by_item"
  | "session_stopped"
  | "inactive_72h"
  | "scheduled_future"
  | "unassigned"
  | "telemetry_unknown";

export type OutcomeCode =
  "accepted" | "auto_accepted" | "completed" | "cancelled" | "failed" | "closed_mark";

export type OverviewFilterMode = "all" | "need" | "stopped" | "running";

export interface DigestCounts {
  shelved: number;
  done_48h: number;
  awaiting_acceptance: number;
  needs_you: number;
  running: number;
  not_moving: number;
  possible_related: number;
}

export interface AcceptanceOfferDto {
  source: string;
  offer_id: string;
  ask_id: string | null;
  uid: string | null;
  project_key: string;
  state: "pending" | "accepted" | "auto_accepted" | "rejected" | "withdrawn";
  offered_at: string;
  expires_at: string | null;
  remaining_seconds: number;
  decided_at: string | null;
  delivery_summary: string | null;
  delivery_ref: string | null;
  feedback_text: string | null;
  followup_ask_id: string | null;
  undo_until: string | null;
  can_undo: boolean;
  daily_notice_date: string | null;
  responded_rev: number;
}

export interface OverviewProjectTopNeed {
  ask_id: string | null;
  source?: string | null;
  uid?: string | null;
  title: string;
  status: DigestStatus;
  reason_code: NotMovingReason | null;
  reason: string;
}

export interface OverviewProjectCardDto {
  project_key: string;
  project_name: string;
  counts: DigestCounts;
  headline: string;
  top_need: OverviewProjectTopNeed | null;
  last_activity_at: string | null;
  last_organized_at: string | null;
  dirty: boolean;
}

export interface OverviewActionRowDto {
  project_key: string;
  project_name: string;
  kind: "ask" | "unlinked_item";
  ask_id: string | null;
  source: string | null;
  uid: string | null;
  title: string;
  status: DigestStatus;
  reason_code: NotMovingReason | null;
  reason_text: string;
  waiting_note: string | null;
  blocker_title: string | null;
  current_sessions: string[];
  pending_offer: AcceptanceOfferDto | null;
  updated_at: string;
  actions: string[];
}

export interface OverviewRecoveryRowDto {
  category?:
    "failed_unowned" | "interrupted_mid_turn" | "unfinished_work_idle" | "leftover_resources";
  warm_state?: "warm" | "cold" | null;
  context_tokens?: number | null;
  context_window?: number | null;
  held_terminal_count?: number;
  has_dirty_worktree?: boolean;
  session_title?: string;
  session_updated_at?: number;
  idle_since?: number | null;
  host_id?: string | null;
  agent_id?: string | null;
  liveness?: "failed" | "stopped" | "background";
  task_key?: string | null;
  session_id: string;
  project_key: string;
  project_name: string;
  kind: "session_recovery";
  ask_id: string | null;
  source: string | null;
  uid: string | null;
  title: string;
  status: DigestStatus;
  reason_code: "session_failed" | "session_stopped";
  reason_text: string;
  waiting_note: string | null;
  blocker_title: string | null;
  current_sessions: string[];
  pending_offer: null;
  affected_count: number;
  actions: string[];
  updated_at: string;
}

export interface OverviewProgressResponse {
  stopped_partial?: boolean;
  folded_count?: number;
  as_of: string;
  filter: OverviewFilterMode;
  view_kind: "projects" | "action_rows" | "recovery_rows";
  backfill_days: number;
  filter_counts: {
    all: number;
    need: number;
    stopped: number;
    running: number;
  };
  totals: DigestCounts & {
    active_projects: number;
    summary_line: string;
  };
  projects: OverviewProjectCardDto[];
  rows: (OverviewActionRowDto | OverviewRecoveryRowDto)[];
  has_more: boolean;
  next_cursor: string | null;
}

export interface DigestLinkedItemSummary {
  source: string;
  uid: string;
  key?: string | null;
  title: string;
  progress: string;
  closed: boolean;
}

export interface DigestAskCardDto {
  kind: "ask" | "unlinked_item";
  ask_id: string | null;
  source?: string | null;
  uid?: string | null;
  key?: string | null;
  title: string;
  quote: string | null;
  origin_url: string | null;
  origin_session_id?: string | null;
  reopened_from_ask_id?: string | null;
  summary_text: string | null;
  status: DigestStatus;
  outcome_code: OutcomeCode | null;
  reason_code: NotMovingReason | null;
  reason_text: string;
  waiting_note: string | null;
  blocker_title: string | null;
  step: { completed: number; total: number; label: string };
  items: DigestLinkedItemSummary[];
  current_sessions: string[];
  pending_offer: AcceptanceOfferDto | null;
  updated_at: string;
}

export interface DigestDayEventDto {
  time: string;
  kind: string;
  label: string;
  source?: string;
  uid?: string;
}

export interface DigestDayGroupDto {
  kind: "ask" | "unlinked_item";
  ask_id: string | null;
  source?: string | null;
  uid?: string | null;
  title: string;
  quote?: string | null;
  origin_url?: string | null;
  summary_text?: string | null;
  status: DigestStatus;
  outcome_code?: OutcomeCode | null;
  reason_code?: NotMovingReason | null;
  reason_text: string;
  events: DigestDayEventDto[];
  landed_notice: boolean;
  landed_offer_id?: string | null;
  event_at: string;
}

export interface DigestDoneItemDto {
  ask_id: string | null;
  source?: string | null;
  uid?: string | null;
  title: string;
  summary_text: string | null;
  status: "done";
  outcome_code: OutcomeCode | null;
  reason_text: string;
  closed_at: string;
  origin_url: string | null;
}

export interface DigestShelvedWithin7dRow {
  ref_id: string;
  title: string;
  shelved_at: string;
  age_days: number;
  series_name?: string | null;
  origin_url?: string | null;
  can_restore?: boolean;
}

export interface DigestShelvedSeriesRow {
  series_id: string | null;
  series_name: string;
  count: number;
  latest_shelved_at: string;
  sample_titles: string[];
}

export interface DigestShelvedOlderItem {
  ref_id: string;
  title: string;
  shelved_at: string;
  age_days: number;
}

export interface DigestPossibleRelatedDetail {
  source: string;
  uid: string;
  title: string;
  confidence: number | null;
  reason: string | null;
}

export type DigestPossibleRelatedItem =
  | {
      kind: "suggested_group";
      candidate_ask_id: string;
      suggested_title: string;
      reason: string | null;
      items: DigestPossibleRelatedDetail[];
    }
  | {
      kind: "suggested_links";
      ask_id: string;
      ask_title: string;
      items: DigestPossibleRelatedDetail[];
    };

export interface ProjectDigestResponse {
  as_of: string;
  project_key: string;
  project_name: string;
  top_line: {
    counts: DigestCounts;
    summary_line: string;
    organizer_summary: string | null;
    organizer_last_run_at: string | null;
    organizer_dirty: boolean;
  };
  waiting_you: {
    items: DigestAskCardDto[];
    total: number;
    has_more: boolean;
    next_cursor: string | null;
  };
  recent_undoable_decisions: AcceptanceOfferDto[];
  recent_24h: {
    window: {
      day: string;
      tz_offset_minutes: number;
      start_at: string;
      end_at: string;
      prev_day: string;
      next_day: string | null;
      has_older: boolean;
    };
    groups: DigestDayGroupDto[];
    total: number;
    has_more: boolean;
    next_cursor: string | null;
  };
  in_progress: {
    items: DigestAskCardDto[];
    total: number;
    remaining_count: number;
    has_more: boolean;
    next_cursor: string | null;
  };
  recent_done_48h: {
    items: DigestDoneItemDto[];
    total: number;
    has_more: boolean;
    next_cursor: string | null;
  };
  shelved: {
    total: number;
    shelved_open: boolean;
    within_7d: DigestShelvedWithin7dRow[];
    days_7_to_30_by_series: DigestShelvedSeriesRow[];
    older_than_30d_count: number;
    older_than_30d_items?: DigestShelvedOlderItem[];
  };
  possible_related: {
    items: DigestPossibleRelatedItem[];
    total: number;
  };
}

export interface AskLinkRecord {
  ask_id: string;
  source_id: string;
  uid: string;
  ref: string;
  link_state: "confirmed" | "suggested" | "rejected";
  link_origin: string;
  user_locked: boolean;
  suggested_group_id: string | null;
  confidence: number | null;
  reason: string | null;
  updated_at: string;
}

export interface AskDetailOfferRecord {
  source_id: string;
  offer_id: string;
  ask_id: string | null;
  uid: string | null;
  project_key: string;
  state: string;
  offered_at: string;
  expires_at: string | null;
  decided_at: string | null;
  delivery_summary: string | null;
  delivery_ref: string | null;
  feedback_text: string | null;
  followup_ask_id: string | null;
  undo_until: string | null;
  daily_notice_date: string | null;
  responded_rev: number;
}

export interface AskDetailResponse {
  ask_id: string;
  source_id: string | null;
  external_ask_id: string | null;
  project_key: string;
  source_kind: string;
  title: string;
  quote: string | null;
  origin_session_id: string | null;
  origin_message_id: string | null;
  origin_url: string | null;
  reopened_from_ask_id: string | null;
  shelved_at: string | null;
  closed_at: string | null;
  evidence_rev: number;
  summary_text: string | null;
  summary_evidence_rev: number | null;
  created_at: string;
  updated_at: string;
  links?: AskLinkRecord[];
  offers?: AskDetailOfferRecord[];
}

export type OrganizerMode = "builtin" | "custom";
export type OrganizerCadence = "daily" | "6h" | "2h" | "manual" | "off";
export type OrganizerProjectCadence = "inherit" | OrganizerCadence;

export interface OrganizerSettings {
  mode: OrganizerMode;
  agent_id: string;
  connection: string;
  model_row: string;
  model: string;
  cadence: OrganizerCadence;
  project_cadences: Record<string, OrganizerProjectCadence>;
  auto_accept_days: 0 | 3 | 7;
  backfill_days: 0 | 7 | 30;
  prompt: string;
  injections: string;
  timeout_seconds: number;
}

export interface OrganizerAgentOption {
  mode: OrganizerMode;
  agent_id: string;
  name: string;
  harness: string | null;
  model: string | null;
  supported: boolean;
  disabled_reason: string | null;
}

export interface OrganizerSettingsResponse {
  settings: OrganizerSettings;
  defaults: {
    prompt: string;
    injections: string;
  };
  agent_options: OrganizerAgentOption[];
  queues?: {
    project_key: string;
    dirty_rev: number;
    processed_rev: number;
    remaining_backlog: number;
    last_run_at: string | null;
    last_error: string | null;
    last_summary: string | null;
  }[];
}

export interface OrganizerRunResponse {
  ran: boolean;
  dry_run: boolean;
  skipped_reason?: string;
  llm_calls: number;
  model?: string;
  remaining_backlog?: number;
  proposed?: {
    ask_summaries: { ask_id: string; summary_text: string }[];
    candidate_links: { ask_id: string; source_id: string; uid: string; reason?: string | null }[];
    candidate_groups: {
      candidate_title?: string | null;
      item_refs: { source_id: string; uid: string }[];
      reason?: string | null;
    }[];
    project_summary: string | null;
  };
}

export interface OfferMutationDto {
  source_id: string;
  offer_id: string;
  ask_id: string | null;
  uid: string | null;
  project_key: string;
  state: string;
  offered_at: string;
  expires_at: string | null;
  decided_at: string | null;
  delivery_summary: string | null;
  delivery_ref: string | null;
  feedback_text: string | null;
  followup_ask_id: string | null;
  undo_until: string | null;
  daily_notice_date: string | null;
  responded_rev: number;
}

export interface OfferRespondResult {
  applied: boolean;
  conflict: boolean;
  reason: string | null;
  offer: OfferMutationDto;
  followup_ask: AskDetailResponse | null;
}

export function isOfferUndoable(
  offer: { undo_until?: string | null; can_undo?: boolean } | null | undefined,
): boolean {
  if (!offer) return false;
  if (offer.undo_until) {
    const ms = Date.parse(offer.undo_until);
    return Number.isFinite(ms) && ms > Date.now();
  }
  return offer.can_undo === true;
}

export function offerUndoDurationMs(
  offer: { undo_until?: string | null; can_undo?: boolean } | null | undefined,
): number | undefined {
  if (!isOfferUndoable(offer)) return undefined;
  if (offer?.undo_until) {
    const remaining = Date.parse(offer.undo_until) - Date.now();
    if (Number.isFinite(remaining) && remaining > 0) {
      return Math.max(4_000, Math.min(35_000, Math.round(remaining)));
    }
  }
  return 30_000;
}

export function offerSourceId(offer: { source_id?: string; source?: string }): string {
  return offer.source_id || offer.source || "native";
}

export class DigestApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly conflict: boolean;
  readonly payload?: unknown;

  constructor(
    message: string,
    options: { status: number; code?: string; conflict?: boolean; payload?: unknown },
  ) {
    super(message);
    this.name = "DigestApiError";
    this.status = options.status;
    this.code = options.code;
    this.conflict = options.conflict ?? options.status === 409;
    this.payload = options.payload;
  }
}

export function localTzOffsetMinutes(): number {
  return -new Date().getTimezoneOffset();
}

export async function handOverStoppedSession(id: string) {
  const path = `/v1/sessions/${encodeURIComponent(id)}`;
  const stopped = { "X-Omnigent-If-Stopped": "1" };
  const target = await digestJsonMutation<{ id: string }>(
    `${path}/successor`,
    "POST",
    undefined,
    stopped,
  );
  if (!target.id) throw new Error("Missing successor");
  const result = await digestJsonMutation<{ status: string; successor_id?: string }>(
    `${path}/succession`,
    "POST",
    {
      target_session_id: target.id,
      allow_empty: true,
      extractive_handover: true,
    },
    stopped,
  );
  if (result.status === "retired" && result.successor_id)
    return { id: result.successor_id, pending: false };
  if (result.status !== "done" && result.status !== "pending")
    throw new Error("Incomplete succession");
  return { id: target.id, pending: result.status === "pending" };
}

async function digestJsonMutation<T>(
  path: string,
  method: string,
  body?: unknown,
  headers?: Record<string, string>,
): Promise<T> {
  const response = await authenticatedFetch(path, {
    method,
    headers: { "Content-Type": "application/json", ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let parsed: unknown;
  try {
    parsed = await response.json();
  } catch {
    parsed = null;
  }
  const obj = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  if (!response.ok) {
    const nested =
      obj?.error && typeof obj.error === "object" ? (obj.error as Record<string, unknown>) : null;
    const code =
      typeof obj?.code === "string"
        ? obj.code
        : typeof nested?.code === "string"
          ? nested.code
          : typeof obj?.reason === "string"
            ? obj.reason
            : undefined;
    const message =
      (typeof nested?.message === "string" && nested.message) ||
      (typeof obj?.message === "string" && obj.message) ||
      (typeof obj?.detail === "string" && obj.detail) ||
      (typeof obj?.error === "string" && obj.error) ||
      `Request failed (${response.status})`;
    throw new DigestApiError(message, {
      status: response.status,
      code,
      conflict: response.status === 409 || obj?.conflict === true,
      payload: parsed,
    });
  }
  return parsed as T;
}

export function formatStatusLabel(status: DigestStatus): string {
  return t(`digest.status.${status}`);
}

export function formatReasonLabel(
  reasonCode: NotMovingReason | null | undefined,
  blockerTitle?: string | null,
  fallbackText?: string | null,
): string {
  if (!reasonCode) return fallbackText ?? "";
  if (reasonCode === "blocked_by_item" && blockerTitle) {
    return t("digest.reason.blocked_by_itemNamed", { title: blockerTitle });
  }
  return t(`digest.reason.${reasonCode}`);
}

export function formatOutcomeLabel(
  outcome: OutcomeCode | null | undefined,
  fallbackText?: string | null,
): string {
  if (!outcome) return fallbackText ?? t("digest.outcome.completed");
  return t(`digest.outcome.${outcome}`);
}

export function formatRemainingAcceptance(offer: AcceptanceOfferDto): string {
  if (!offer.expires_at) return t("digest.offer.manualOnly");
  const hours = Math.max(1, Math.ceil(offer.remaining_seconds / 3600));
  if (hours >= 24) {
    return t("digest.offer.remainingDays", { days: Math.ceil(hours / 24) });
  }
  return t("digest.offer.remainingHours", { hours });
}

export function useOverviewProgress({
  filter = "all",
  cursor = null,
  pageSize = 4,
  project = null,
  enabled = true,
}: {
  filter?: OverviewFilterMode;
  cursor?: string | null;
  pageSize?: number;
  project?: string | null;
  enabled?: boolean;
}) {
  const cadence = useBoardCadence();
  const scope = useBoardReadScope();
  const tzOffset = localTzOffsetMinutes();
  return useQuery({
    queryKey: [
      "taskBoard",
      "progress",
      "overview",
      scope,
      filter,
      cursor ?? "",
      pageSize,
      project ?? "",
    ],
    enabled,
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({
        filter,
        page_size: String(pageSize),
        tz_offset_minutes: String(tzOffset),
      });
      if (cursor) params.set("cursor", cursor);
      if (project) params.set("project", project);
      return readBoardJson<OverviewProgressResponse>(
        `/v1/me/tasks/progress/overview?${params}`,
        signal,
      );
    },
    refetchInterval: () => {
      const configured = cadence();
      return configured === false ? false : Math.max(configured, 60_000);
    },
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export function useProjectDigest({
  project,
  day = null,
  waitCursor = null,
  dayCursor = null,
  openCursor = null,
  doneCursor = null,
  shelvedOpen = false,
  inProgressLimit = 5,
  pageSize = 7,
  enabled = true,
}: {
  project: string;
  day?: string | null;
  waitCursor?: string | null;
  dayCursor?: string | null;
  openCursor?: string | null;
  doneCursor?: string | null;
  shelvedOpen?: boolean;
  inProgressLimit?: number;
  pageSize?: number;
  enabled?: boolean;
}) {
  const cadence = useBoardCadence();
  const scope = useBoardReadScope();
  const tzOffset = localTzOffsetMinutes();
  return useQuery({
    queryKey: [
      "taskBoard",
      "progress",
      "project",
      scope,
      project,
      day ?? "",
      waitCursor ?? "",
      dayCursor ?? "",
      openCursor ?? "",
      doneCursor ?? "",
      shelvedOpen ? "1" : "0",
      inProgressLimit,
      pageSize,
    ],
    enabled,
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({
        project,
        tz_offset_minutes: String(tzOffset),
        shelved_open: shelvedOpen ? "1" : "0",
        in_progress_limit: String(inProgressLimit),
        page_size: String(pageSize),
      });
      if (day) params.set("day", day);
      if (waitCursor) params.set("wait_cursor", waitCursor);
      if (dayCursor) params.set("day_cursor", dayCursor);
      if (openCursor) params.set("open_cursor", openCursor);
      if (doneCursor) params.set("done_cursor", doneCursor);
      return readBoardJson<ProjectDigestResponse>(
        `/v1/me/tasks/progress/project?${params}`,
        signal,
      );
    },
    refetchInterval: () => {
      const configured = cadence();
      return configured === false ? false : Math.max(configured, 60_000);
    },
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export function useAskDetail(askId: string | null, enabled = true) {
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "asks", scope, askId ?? ""],
    enabled: enabled && Boolean(askId),
    queryFn: ({ signal }) =>
      readBoardJson<AskDetailResponse>(`/v1/me/tasks/asks/${encodeURIComponent(askId!)}`, signal),
    staleTime: 15_000,
    retry: false,
  });
}

export function useOrganizerSettings(enabled = true) {
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "organizer", "settings", scope],
    enabled,
    queryFn: ({ signal }) =>
      readBoardJson<OrganizerSettingsResponse>("/v1/me/tasks/organizer/settings", signal),
    staleTime: 30_000,
    retry: false,
  });
}

export function createAsk(body: {
  project?: string;
  title: string;
  quote?: string | null;
  origin_session_id?: string | null;
  origin_message_id?: string | null;
  origin_url?: string | null;
  origin_span?: string | null;
  reopened_from_ask_id?: string | null;
}) {
  return digestJsonMutation<{ ask: AskDetailResponse; deduped: boolean }>(
    "/v1/me/tasks/asks",
    "POST",
    body,
  );
}

export function updateAskLink(
  askId: string,
  body: { ref?: string; source_id?: string; uid?: string; action: "confirm" | "reject" | "unlink" },
) {
  return digestJsonMutation<AskDetailResponse>(
    `/v1/me/tasks/asks/${encodeURIComponent(askId)}/links`,
    "POST",
    body,
  );
}

export function confirmAskGroup(
  askId: string | null,
  body: { project: string; title?: string | null; item_refs: string[] },
) {
  const path = askId
    ? `/v1/me/tasks/asks/${encodeURIComponent(askId)}/confirm-group`
    : "/v1/me/tasks/asks/confirm-group";
  return digestJsonMutation<AskDetailResponse>(path, "POST", body);
}

export function shelveAsk(askId: string, shelved: boolean) {
  return digestJsonMutation<AskDetailResponse>(
    `/v1/me/tasks/asks/${encodeURIComponent(askId)}/shelve`,
    "PATCH",
    { shelved },
  );
}

export function reopenAsk(askId: string, title?: string | null) {
  return digestJsonMutation<AskDetailResponse>(
    `/v1/me/tasks/asks/${encodeURIComponent(askId)}/reopen`,
    "POST",
    title ? { title } : {},
  );
}

export function respondAcceptanceOffer(
  offerId: string,
  body: {
    decision: "accept" | "reject";
    feedback?: string | null;
    source?: string | null;
    expected_rev?: number | null;
  },
) {
  return digestJsonMutation<OfferRespondResult>(
    `/v1/me/tasks/offers/${encodeURIComponent(offerId)}/respond`,
    "POST",
    {
      ...body,
      tz_offset_minutes: localTzOffsetMinutes(),
    },
  );
}

export function undoAcceptanceOffer(
  offerId: string,
  body: { source?: string | null; expected_rev: number },
) {
  return digestJsonMutation<OfferRespondResult>(
    `/v1/me/tasks/offers/${encodeURIComponent(offerId)}/undo`,
    "POST",
    body,
  );
}

export function patchOrganizerSettings(patch: Partial<OrganizerSettings>) {
  return digestJsonMutation<OrganizerSettingsResponse>(
    "/v1/me/tasks/organizer/settings",
    "PATCH",
    patch,
  );
}

export function previewOrganizer(project: string, settings?: Partial<OrganizerSettings>) {
  return digestJsonMutation<OrganizerRunResponse>("/v1/me/tasks/organizer/preview", "POST", {
    project,
    ...(settings ? { settings } : {}),
  });
}

export function runOrganizerNow(project: string, settings?: Partial<OrganizerSettings>) {
  return digestJsonMutation<OrganizerRunResponse>("/v1/me/tasks/organizer/run", "POST", {
    project,
    ...(settings ? { settings } : {}),
  });
}

export function invalidateDigestQueries(client: QueryClient) {
  return Promise.all([
    client.invalidateQueries({ queryKey: ["taskBoard", "progress"] }),
    client.invalidateQueries({ queryKey: ["taskBoard", "overview"] }),
    client.invalidateQueries({ queryKey: ["taskBoard", "tree"] }),
    client.invalidateQueries({ queryKey: ["taskBoard", "asks"] }),
    client.invalidateQueries({ queryKey: ["taskBoard", "organizer"] }),
  ]);
}
