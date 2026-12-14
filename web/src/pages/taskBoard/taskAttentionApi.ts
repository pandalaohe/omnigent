import { uiLanguage } from "@/lib/uiLanguage";
import { statusDuration } from "@/lib/statusFormat";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { ApiError, apiErrorFromResponse, postEvent } from "@/lib/sessionsApi";
import type { BoardEvent } from "./taskBoardActivityData";
import { isOpenTask, type BoardTask } from "./taskBoardData";
import { useBoardCadence } from "./taskBoardPreferences";
import { useBoardReadScope } from "./taskBoardRead";
import { t } from "./taskBoardText";

export type AttentionFilter =
  | "starred"
  | "watched"
  | "stalled"
  | "overdue"
  | "waiting_on_me"
  | "closed_unticked"
  | "stuck"
  | "marked";

export type CloseGateMode = "off" | "remind" | "block";
export type DigestReason =
  "starred" | "watched" | "stalled" | "overdue" | "waiting_on_me" | "closed" | "stuck";

export interface ChecklistLine {
  id: string;
  text: string;
  done: boolean;
  actor: string;
  at: number;
  evidence: string | null;
}

export interface AttentionEvent {
  id: string;
  time: number;
  actor: string;
  kind: string;
  payload: Record<string, unknown>;
}

export interface AttentionRowData {
  ref: string;
  star: -1 | 0 | 1;
  star_actor: string | null;
  star_at: number | null;
  watch: boolean;
  watch_reason: "created" | "dispatched" | "replied" | "manual" | null;
  expected_by: number | null;
  snooze_until: number | null;
  snooze_on_activity: boolean;
  pinned_note: string | null;
  pinned_actor: string | null;
  checklist: ChecklistLine[];
  board_mark?: "shelved" | "closed" | null;
  board_mark_source_updated?: number | null;
  board_mark_active?: boolean;
  updated_at: number | null;
}

export interface AttentionItemDetail extends AttentionRowData {
  events: AttentionEvent[];
  effective_expected_by: number | null;
}

export interface AttentionRowRecord extends AttentionRowData {
  item: BoardTask | null;
  session: {
    id: string;
    title: string;
    project_id: string | null;
    archived: boolean;
    live_status: string | null;
    updated_at: number | null;
  } | null;
  gone: boolean;
  effective_expected_by: number | null;
  starred: boolean;
  watched: boolean;
  overdue: boolean;
  waiting_on_me: boolean;
  stalled: boolean;
  stuck: boolean;
  closed_unticked: boolean;
}

export interface AttentionListResponse {
  items: AttentionRowRecord[];
  next_cursor: string | null;
  partial: string[];
}

export interface DigestSettings {
  id: string;
  name: string;
  schedule: { rrule: string; timezone: string };
  include: DigestReason[];
  scope: { projects: string[]; sources: string[] };
  target: string;
  session_kind: "all" | "root" | "child";
  unseen_only: boolean;
  skip_empty: boolean;
  max_items: number;
  paused?: boolean;
  last_run_at?: number | null;
  next_run_at?: number | null;
  updated_actor?: string | null;
}

export interface PersonalAttentionSettings {
  timezone: string;
  auto_watch: {
    created: boolean;
    dispatched: boolean;
    replied: boolean;
  };
  window_minutes: number;
  wake_cap_hour: number;
  wake_cap_day: number;
  quiet_hours: {
    enabled: boolean;
    start: string;
    end: string;
  };
  digests: DigestSettings[];
}

export interface ProjectAttentionSettings {
  coordinator_session_id: string | null;
  expected_default_hours: number;
  stall_after_minutes: number;
  max_nudges: number;
  close_gate: CloseGateMode;
  done_unticked_nudge: boolean;
}

export interface AttentionSettingsResponse {
  personal: PersonalAttentionSettings;
  project: ProjectAttentionSettings;
  item?: AttentionRowData;
}

export interface ReminderWhen {
  at?: string;
  every_minutes?: number;
  rrule?: string;
  timezone?: string;
  condition?: {
    kind:
      "item_closed" | "item_progress" | "checklist_complete" | "session_archived" | "session_idle";
    ref?: string;
    state?: string;
    session?: string;
    minutes?: number;
  };
  repeat?: boolean;
}

export type ReminderAction =
  "review_close" | "continue_next" | "answer_question" | "check_checklist" | "custom";

export type ReminderChannel = "session_queue" | "inbox" | "daily_digest";

export type ReminderReceiptStatus = "seen" | "done" | "snoozed";

export interface ReminderReceiptRecord {
  event_id: string;
  reminder_id?: string | null;
  delivery_id?: string | null;
  ref?: string | null;
  status: ReminderReceiptStatus | "unconfirmed";
  actor?: string | null;
  sender?: string | null;
  time: number;
  note?: string | null;
  snooze_until?: number | null;
  deadline_at?: number | null;
  target?: string | null;
  text?: string | null;
  sender_notified?: boolean;
  snooze_delivery_id?: string | null;
}

export interface ReminderRecord {
  id: string;
  target: string;
  ref: string | null;
  text: string;
  when: ReminderWhen;
  action?: ReminderAction;
  channel?: ReminderChannel;
  confirm_after_minutes?: number | null;
  last_delivery_id?: string | null;
  last_receipt?: ReminderReceiptRecord | null;
  condition_kind: string | null;
  condition_ref: string | null;
  next_due_at: number | null;
  active: boolean;
  created_actor: string;
  created_at: number;
}

export interface DeliveryRecord {
  id: string;
  target: string;
  kind: string;
  reminder_id: string | null;
  ref: string | null;
  text: string;
  due_at: number;
  window_at: number;
  urgency: "normal" | "decision";
  mode: "wake" | "ride_along" | "digest";
  state: "pending" | "leased" | "delivered" | "expired" | "cancelled" | "failed";
  attempts: number;
  delivered_at: number | null;
  batch_id: string | null;
  created_actor: string;
  created_at: number;
  updated_at?: number;
  receipt?: ReminderReceiptRecord | null;
}

export interface UnifiedScheduleItem {
  id: string;
  origin: "attention_reminder" | "attention_delivery" | "scheduled_task" | "child_checkin_followup";
  kind: string;
  target: string;
  ref: string | null;
  text: string;
  reminder_id?: string | null;
  action?: ReminderAction | null;
  channel?: ReminderChannel | null;
  confirm_after_minutes?: number | null;
  last_delivery_id?: string | null;
  last_receipt?: ReminderReceiptRecord | null;
  receipt?: ReminderReceiptRecord | null;
  next_fire_at: number | null;
  due_at?: number;
  window_at?: number;
  urgency?: "normal" | "decision";
  mode?: "wake" | "ride_along" | "digest";
  state: string;
  can_merge: boolean;
  when?: ReminderWhen;
}

export interface UnifiedScheduleResponse {
  target: string | null;
  reminders: ReminderRecord[];
  deliveries: DeliveryRecord[];
  items: UnifiedScheduleItem[];
  unconfirmed_deliveries?: ReminderReceiptRecord[];
  excluded_sources: string[];
  notes: string;
  window_minutes?: number;
  has_more_history?: boolean;
}

export interface MergeSuggestionEntry extends UnifiedScheduleItem {
  proposed_window_at?: number;
  nearby_ids?: string[];
}

export interface ScheduleSuggestResponse {
  target?: string | null;
  merge_suggestions: MergeSuggestionEntry[];
  other_mergeable?: MergeSuggestionEntry[];
  non_mergeable?: UnifiedScheduleItem[];
  excluded_sources?: string[];
  notes?: string;
}

export interface ScheduleMergeResponse {
  merged: { scheduled_task_id: string; kind: string; reminder: ReminderRecord }[];
  skipped: { id: string; reason: string; kind?: string }[];
}

export interface DigestPreviewResponse {
  digest_id: string;
  name: string;
  target: string;
  item_count: number;
  empty: boolean;
  skipped: boolean;
  partial: string[];
  title: string;
  body_md: string;
  wake_text: string;
}

export interface NativeTaskCreateInput {
  title: string;
  description?: string;
  progress?: "needs-action" | "in-process";
  keywords?: Record<string, boolean>;
  shelved?: boolean;
  project?: string | null;
  key?: string | null;
  series?: string | null;
  group?: { id: string; name?: string } | null;
  owner?: string;
  waiting?: { on: string; note?: string; since?: string } | null;
}

export interface NativeSeriesRenameResult {
  project: string | null;
  series_id: string;
  name: string;
  updated: number;
}

export type AgeTone = "none" | "normal" | "x1" | "x2";

export interface AgeChipInfo {
  label: string;
  tone: AgeTone;
  silent: boolean;
  ratio: number | null;
  elapsedSeconds: number;
}

export const taskRef = (task: Pick<BoardTask, "omnigent.ai:source" | "uid">): string =>
  `${task["omnigent.ai:source"]}/${task.uid}`;

export function formatAgeChip(elapsedSeconds: number): string {
  const safe = Math.max(0, Math.floor(elapsedSeconds));
  if (uiLanguage === "zh-CN") return statusDuration(Math.max(60, Math.floor(safe / 60) * 60));
  if (safe < 3600) {
    const minutes = Math.max(1, Math.floor(safe / 60));
    return `${minutes}m`;
  }
  const hours = Math.floor(safe / 3600);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return `${days}d${remHours}h`;
}

export function taskStartMs(task: BoardTask): number | null {
  const candidates = [
    task.start,
    task.created,
    task["omnigent.ai:workedBy"]?.[0]?.from,
    task.updated,
  ];
  for (const raw of candidates) {
    if (!raw) continue;
    const parsed = Date.parse(raw);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

export function ageChipState(
  startMs: number | null,
  expectedBySec: number | null,
  nowMs = Date.now(),
  silent = false,
): AgeChipInfo | null {
  if (startMs === null || !Number.isFinite(startMs)) return null;
  const elapsedSeconds = Math.max(0, (nowMs - startMs) / 1000);
  const label = formatAgeChip(elapsedSeconds);
  if (expectedBySec === null || !Number.isFinite(expectedBySec)) {
    return { label, tone: "none", silent, ratio: null, elapsedSeconds };
  }
  const startSec = startMs / 1000;
  const budgetSec = expectedBySec - startSec;
  if (budgetSec <= 0) {
    const past = nowMs / 1000 >= expectedBySec;
    return { label, tone: past ? "x2" : "normal", silent, ratio: past ? 2 : 0, elapsedSeconds };
  }
  const ratio = elapsedSeconds / budgetSec;
  const tone: AgeTone = ratio >= 2 ? "x2" : ratio >= 1 ? "x1" : "normal";
  return { label, tone, silent, ratio, elapsedSeconds };
}

export function checklistSummary(lines: ChecklistLine[] | undefined | null) {
  const list = lines ?? [];
  const total = list.length;
  const done = list.filter((line) => line.done).length;
  return { done, total, unticked: total - done };
}

export function formatActorName(actor: string | null | undefined, fallbackUser: string): string {
  if (!actor) return "";
  if (actor.startsWith("user:")) return fallbackUser;
  if (actor.startsWith("session:")) return actor.slice("session:".length, "session:".length + 8);
  if (actor.startsWith("key:")) return actor.slice("key:".length, "key:".length + 10);
  return actor;
}

export function formatAttentionError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.code === "checklist_incomplete") {
      return err.path === "reason" ? t("attn.error.closeReason") : t("attn.error.closeBlocked");
    }
    if (err.code === "checklist_limit") return t("attn.error.checklistLimit");
    if (err.code === "bad_rrule" || (err.code === "bad_value" && err.path?.includes("rrule"))) {
      return t("attn.error.badRrule");
    }
    if (err.code === "bad_value" && err.path?.startsWith("digest")) {
      return t("attn.digest.invalid");
    }
    switch (err.code) {
      case "conflict":
      case "sequence_conflict":
        return t("attn.error.conflict");
      case "close_gate_blocked":
        return t("attn.error.closeBlocked");
      case "close_gate_reason_required":
        return t("attn.error.closeReason");
      case "too_long":
        return t("attn.error.tooLong");
      case "too_wide":
        return err.reason || t("attn.error.tooWide");
      case "bad_value":
      case "bad_type":
        return t("attn.error.badValue");
      case "not_found":
        return t("attn.error.notFound");
      case "root_only":
        return t("attn.error.rootOnly");
      case "forbidden":
        return t("attn.error.forbidden");
      case "denied":
        return err.reason || t("attn.error.denied");
      default:
        return err.reason || err.message || t("attn.error.generic");
    }
  }
  if (err instanceof Error && err.message) return err.message;
  return t("attn.error.generic");
}

async function attentionRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(path, {
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });
  if (!response.ok) {
    throw await apiErrorFromResponse(response);
  }
  return (await response.json()) as T;
}

export function useAttentionList(
  filter?: AttentionFilter,
  project?: string,
  enabledOverride?: boolean,
) {
  const info = useServerInfo();
  const cadence = useBoardCadence();
  const viewerScope = useBoardReadScope();
  const enabled = enabledOverride ?? taskBoardNativeAttentionAvailable(info);
  const query = useInfiniteQuery({
    queryKey: ["taskBoard", "attention", viewerScope, filter ?? "all", project ?? ""],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const params = new URLSearchParams();
      if (filter) params.set("filter", filter);
      if (project) params.set("project", project);
      params.set("limit", "500");
      if (pageParam) params.set("cursor", pageParam);
      return attentionRequest<AttentionListResponse>(`/v1/me/tasks/attention?${params}`);
    },
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    enabled,
    staleTime: 15_000,
    refetchInterval: cadence,
    retry: false,
  });
  const items = query.data ? query.data.pages.flatMap((page) => page.items ?? []) : [];
  const partialSet = new Set<string>();
  for (const page of query.data?.pages ?? []) {
    for (const part of page.partial ?? []) partialSet.add(part);
  }
  const lastPage = query.data?.pages[query.data.pages.length - 1];
  return {
    ...query,
    data: query.data
      ? {
          items,
          next_cursor: lastPage?.next_cursor ?? null,
          partial: [...partialSet],
        }
      : undefined,
    hasMore: Boolean(query.hasNextPage),
    loadingMore: query.isFetchingNextPage,
    loadMore: () => void query.fetchNextPage(),
  };
}

export function useAttentionItem(ref: string | null, enabledOverride?: boolean) {
  const info = useServerInfo();
  const cadence = useBoardCadence();
  const viewerScope = useBoardReadScope();
  const enabled = Boolean(ref) && (enabledOverride ?? taskBoardNativeAttentionAvailable(info));
  return useQuery({
    queryKey: ["taskBoard", "attentionItem", viewerScope, ref],
    queryFn: () =>
      attentionRequest<AttentionItemDetail>(
        `/v1/me/tasks/attention/item?${new URLSearchParams({ ref: ref! })}`,
      ),
    enabled,
    staleTime: 10_000,
    refetchInterval: cadence,
    retry: false,
  });
}

export function useAttentionSettings(projectId?: string, enabledOverride?: boolean) {
  const info = useServerInfo();
  const viewerScope = useBoardReadScope();
  const enabled = enabledOverride ?? taskBoardNativeAttentionAvailable(info);
  return useQuery({
    queryKey: ["taskBoard", "attentionSettings", viewerScope, projectId ?? ""],
    queryFn: () => {
      const params = new URLSearchParams();
      if (projectId) params.set("project", projectId);
      const query = params.toString();
      return attentionRequest<AttentionSettingsResponse>(
        `/v1/me/attention/settings${query ? `?${query}` : ""}`,
      );
    },
    enabled,
    staleTime: 30_000,
    retry: false,
  });
}

export interface LiveSessionOption {
  id: string;
  title?: string | null;
  archived?: boolean;
  parent_session_id?: string | null;
  project_id?: string | null;
}

export function useLiveSessions(enabled: boolean, projectName?: string) {
  const query = useInfiniteQuery({
    queryKey: ["taskBoard", "liveSessions", projectName ?? "all"],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const params = new URLSearchParams({ limit: "100", kind: "default" });
      if (projectName) params.set("project", projectName);
      if (pageParam) params.set("after", pageParam);
      const payload = await attentionRequest<{
        data?: LiveSessionOption[];
        sessions?: LiveSessionOption[];
        has_more?: boolean;
        last_id?: string | null;
      }>(`/v1/sessions?${params}`);
      const rows = (payload.data ?? payload.sessions ?? []).filter((s) => !s.archived);
      return {
        rows,
        nextCursor: payload.has_more && payload.last_id ? payload.last_id : undefined,
      };
    },
    getNextPageParam: (lastPage) => lastPage.nextCursor,
    enabled,
    staleTime: 30_000,
    retry: false,
  });
  const data = query.data ? query.data.pages.flatMap((page) => page.rows) : [];
  return {
    data,
    hasMore: Boolean(query.hasNextPage),
    loadingMore: query.isFetchingNextPage,
    loadMore: () => void query.fetchNextPage(),
  };
}

export function useUnifiedSchedule(
  target?: string,
  enabledOverride?: boolean,
  includeHistory = false,
  includeInactive = false,
) {
  const info = useServerInfo();
  const cadence = useBoardCadence();
  const viewerScope = useBoardReadScope();
  const enabled = enabledOverride ?? attentionHubAvailable(info);
  return useQuery({
    queryKey: [
      "taskBoard",
      "schedule",
      viewerScope,
      target ?? "all",
      includeHistory ? "history" : "upcoming",
      includeInactive ? "all-rem" : "active-rem",
    ],
    queryFn: () => {
      const params = new URLSearchParams();
      if (target) params.set("target", target);
      if (includeHistory) params.set("include_history", "true");
      if (includeInactive) params.set("include_inactive", "true");
      const query = params.toString();
      return attentionRequest<UnifiedScheduleResponse>(
        `/v1/me/schedule${query ? `?${query}` : ""}`,
      );
    },
    enabled,
    staleTime: 15_000,
    refetchInterval: cadence,
    retry: false,
  });
}

export async function createNativeTask(body: NativeTaskCreateInput): Promise<BoardTask> {
  return attentionRequest<BoardTask>("/v1/me/tasks/native", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function patchNativeTask(
  uid: string,
  body: Partial<NativeTaskCreateInput> & { expected_sequence?: number },
): Promise<BoardTask> {
  return attentionRequest<BoardTask>(`/v1/me/tasks/native?${new URLSearchParams({ uid })}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export async function commentNativeTask(uid: string, text: string): Promise<BoardTask> {
  return attentionRequest<BoardTask>(
    `/v1/me/tasks/native/comment?${new URLSearchParams({ uid })}`,
    { method: "POST", body: JSON.stringify({ text }) },
  );
}

export async function closeNativeTask(
  uid: string,
  disposition: "done" | "cancelled" | "duplicate",
  reason?: string,
): Promise<BoardTask> {
  return attentionRequest<BoardTask>(`/v1/me/tasks/native/close?${new URLSearchParams({ uid })}`, {
    method: "POST",
    body: JSON.stringify({ disposition, ...(reason ? { reason } : {}) }),
  });
}

export async function reopenNativeTask(uid: string): Promise<BoardTask> {
  return attentionRequest<BoardTask>(`/v1/me/tasks/native/reopen?${new URLSearchParams({ uid })}`, {
    method: "POST",
  });
}

export async function renameNativeSeries(body: {
  project?: string | null;
  series_id: string;
  name: string;
}): Promise<NativeSeriesRenameResult> {
  return attentionRequest<NativeSeriesRenameResult>("/v1/me/tasks/native/series", {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export async function patchAttentionItem(
  ref: string,
  patch: Partial<{
    star: -1 | 0 | 1;
    reason: string | null;
    watch: boolean;
    watch_reason: "created" | "dispatched" | "replied" | "manual";
    expected_by: number | null;
    snooze_until: number | null;
    snooze_on_activity: boolean;
    pinned_note: string | null;
    board_mark: "shelved" | "closed" | null;
  }>,
): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/item?${new URLSearchParams({ ref })}`,
    { method: "PATCH", body: JSON.stringify(patch) },
  );
}

export async function addChecklistLine(
  ref: string,
  text: string,
  done = false,
): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/checklist?${new URLSearchParams({ ref })}`,
    { method: "POST", body: JSON.stringify(done ? { text, done: true } : { text }) },
  );
}

export async function tickChecklistLine(
  ref: string,
  line: string,
  done: boolean,
  evidence?: string,
): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/checklist?${new URLSearchParams({ ref, line })}`,
    {
      method: "PATCH",
      body: JSON.stringify({ done, ...(evidence ? { evidence } : {}) }),
    },
  );
}

export async function removeChecklistLine(ref: string, line: string): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/checklist?${new URLSearchParams({ ref, line })}`,
    { method: "DELETE" },
  );
}

export async function createReminder(body: {
  target: string;
  text: string;
  when: ReminderWhen;
  ref?: string;
  action?: ReminderAction;
  channel?: ReminderChannel;
  confirm_after_minutes?: number | null;
}): Promise<{ reminder: ReminderRecord; merge_suggestions: MergeSuggestionEntry[] }> {
  return attentionRequest("/v1/me/schedule/reminders", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function patchReminder(
  id: string,
  body: {
    target?: string;
    text?: string;
    when?: ReminderWhen;
    ref?: string | null;
    action?: ReminderAction;
    channel?: ReminderChannel;
    confirm_after_minutes?: number | null;
    active?: boolean;
  },
): Promise<{ reminder: ReminderRecord }> {
  return attentionRequest(`/v1/me/schedule/reminders?${new URLSearchParams({ id })}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export async function deleteReminder(id: string): Promise<{ reminder: ReminderRecord }> {
  return attentionRequest(`/v1/me/schedule/reminders?${new URLSearchParams({ id })}`, {
    method: "DELETE",
  });
}

export async function recordReminderReceipt(body: {
  delivery_id?: string;
  reminder_id?: string;
  status: ReminderReceiptStatus;
  note?: string;
  snooze_minutes?: number;
}): Promise<{ receipt: ReminderReceiptRecord }> {
  return attentionRequest("/v1/me/schedule/reminders/receipt", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function formatReminderTarget(
  target: string,
  sessions: { id: string; title?: string | null }[] = [],
): string {
  if (target === "user") return t("attn.reminders.who.me");
  if (target.startsWith("coordinator:")) return t("attn.reminders.who.coordinator");
  if (target.startsWith("session:")) {
    const sid = target.slice("session:".length);
    const found = sessions.find((session) => session.id === sid);
    return found?.title || sid.slice(0, 8);
  }
  return target;
}

export async function suggestScheduleMerges(target?: string): Promise<ScheduleSuggestResponse> {
  return attentionRequest("/v1/me/schedule/suggest", {
    method: "POST",
    body: JSON.stringify(target ? { target } : {}),
  });
}

export async function mergeScheduleItems(ids: string[]): Promise<ScheduleMergeResponse> {
  return attentionRequest<ScheduleMergeResponse>("/v1/me/schedule/merge", {
    method: "POST",
    body: JSON.stringify({ ids }),
  });
}

export type PersonalAttentionPatch = Partial<
  Omit<PersonalAttentionSettings, "quiet_hours" | "auto_watch">
> & {
  quiet_hours?: Partial<PersonalAttentionSettings["quiet_hours"]>;
  auto_watch?: Partial<PersonalAttentionSettings["auto_watch"]>;
};

export async function patchPersonalAttentionSettings(
  value: PersonalAttentionPatch,
): Promise<Record<string, unknown>> {
  return attentionRequest("/v1/me/preferences/attention", {
    method: "PATCH",
    body: JSON.stringify({ value }),
  });
}

export async function upsertAttentionDigest(
  digest: DigestSettings,
): Promise<Record<string, unknown>> {
  return attentionRequest("/v1/me/preferences/attention", {
    method: "PATCH",
    body: JSON.stringify({ value: {}, attention_digest_upsert: digest }),
  });
}

export async function deleteAttentionDigest(id: string): Promise<Record<string, unknown>> {
  return attentionRequest("/v1/me/preferences/attention", {
    method: "PATCH",
    body: JSON.stringify({ value: {}, attention_digest_delete: id }),
  });
}

export async function previewAttentionDigest(
  digest: DigestSettings | null,
  id?: string,
): Promise<DigestPreviewResponse> {
  const params = new URLSearchParams();
  if (id) params.set("id", id);
  const query = params.toString();
  return attentionRequest(`/v1/me/digests/preview${query ? `?${query}` : ""}`, {
    method: "POST",
    body: JSON.stringify(digest ? { digest } : {}),
  });
}

export async function patchProjectAttentionSettings(
  projectId: string,
  settings: Partial<Omit<ProjectAttentionSettings, "coordinator_session_id">>,
): Promise<ProjectAttentionSettings> {
  return attentionRequest<ProjectAttentionSettings>(
    `/v1/projects/${encodeURIComponent(projectId)}/attention`,
    { method: "PATCH", body: JSON.stringify(settings) },
  );
}

export async function updateProjectCoordinator(
  projectId: string,
  action: "claim" | "release",
  sessionId?: string | null,
): Promise<ProjectAttentionSettings> {
  return attentionRequest<ProjectAttentionSettings>(
    `/v1/projects/${encodeURIComponent(projectId)}/attention/coordinator`,
    {
      method: "POST",
      body: JSON.stringify({ action, ...(sessionId ? { session_id: sessionId } : {}) }),
    },
  );
}

export async function sendTaskFeedback(
  sessionId: string,
  kind: "change" | "question" | "approve",
  text: string,
  taskLabel: string,
  ref: string,
): Promise<void> {
  const content = `[Task feedback · ${kind}] ${taskLabel} (${ref})\n${text.trim()}`;
  const result = (await postEvent(sessionId, {
    type: "message",
    data: {
      role: "user",
      content: [{ type: "input_text", text: content }],
      delivery_mode: "queue",
    } as { role: "user"; content: { type: "input_text"; text: string }[] },
  })) as { queued?: boolean; denied?: boolean; reason?: string } | undefined;
  if (result?.denied === true || result?.queued === false) {
    throw new ApiError(result.reason || t("attn.error.denied"), 403, "denied", {
      reason: result.reason,
    });
  }
}

export function useInvalidateAttention() {
  const client = useQueryClient();
  return (ref?: string) => {
    void client.invalidateQueries({ queryKey: ["taskBoard", "attention"] });
    void client.invalidateQueries({ queryKey: ["taskBoard", "list"] });
    void client.invalidateQueries({ queryKey: ["taskBoard", "schedule"] });
    if (ref) void client.invalidateQueries({ queryKey: ["taskBoard", "attentionItem", ref] });
  };
}

export function mapScheduleToLogEvents(
  schedule: UnifiedScheduleResponse | undefined,
): BoardEvent[] {
  if (!schedule) return [];
  const windowSec = Math.max(60, (schedule.window_minutes ?? 30) * 60);
  const events: BoardEvent[] = [];
  for (const delivery of schedule.deliveries ?? []) {
    const ref = delivery.ref ?? "";
    const slash = ref.indexOf("/");
    const source = slash > 0 ? ref.slice(0, slash) : "schedule";
    const uid = slash > 0 ? ref.slice(slash + 1) : delivery.id;
    let tsSec: number;
    if (delivery.state === "delivered") {
      tsSec =
        delivery.delivered_at ?? delivery.updated_at ?? delivery.window_at ?? delivery.created_at;
    } else if (
      delivery.state === "expired" ||
      delivery.state === "failed" ||
      delivery.state === "cancelled"
    ) {
      tsSec = delivery.updated_at ?? delivery.window_at ?? delivery.due_at ?? delivery.created_at;
    } else {
      tsSec = delivery.window_at ?? delivery.due_at ?? delivery.created_at;
    }
    const time = new Date(tsSec * 1000).toISOString();
    let kindTag: string;
    if (delivery.kind === "merge") {
      kindTag = "reminder_merged";
    } else {
      const deferred =
        delivery.state === "pending" &&
        (delivery.attempts > 0 || delivery.window_at - delivery.due_at > windowSec);
      kindTag = `reminder_${deferred ? "deferred" : delivery.state}`;
    }
    events.push({
      id: `deliv:${delivery.id}`,
      time,
      source,
      uid,
      kind: kindTag,
      label: delivery.text,
      note: `${delivery.kind} · ${delivery.target}`,
      actor: delivery.created_actor,
    });
  }
  return events;
}

export function isWatchedAttentionEligible(
  record: AttentionRowRecord,
  nowSec: number,
  task?: BoardTask,
): boolean {
  if (!record.watched || record.gone || record.star === -1) return false;
  if (record.snooze_until && record.snooze_until > nowSec) return false;
  if (!record.overdue && !record.stalled) return false;
  const resolvedTask = task ?? record.item ?? undefined;
  if (resolvedTask && !isOpenTask(resolvedTask)) return false;
  return true;
}
