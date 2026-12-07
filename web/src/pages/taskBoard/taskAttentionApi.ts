import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { postEvent } from "@/lib/sessionsApi";
import type { BoardEvent } from "./taskBoardActivityData";
import type { BoardTask } from "./taskBoardData";
import { useBoardCadence } from "./taskBoardPreferences";

export type AttentionFilter =
  "starred" | "watched" | "stalled" | "overdue" | "waiting_on_me" | "closed_unticked" | "stuck";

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

export interface ReminderRecord {
  id: string;
  target: string;
  ref: string | null;
  text: string;
  when: ReminderWhen;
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
  mode: "wake" | "ride_along";
  state: "pending" | "leased" | "delivered" | "expired" | "cancelled" | "failed";
  attempts: number;
  delivered_at: number | null;
  batch_id: string | null;
  created_actor: string;
  created_at: number;
}

export interface UnifiedScheduleItem {
  id: string;
  origin: "attention_reminder" | "attention_delivery" | "scheduled_task" | "child_checkin_followup";
  kind: string;
  target: string;
  ref: string | null;
  text: string;
  next_fire_at: number | null;
  due_at?: number;
  window_at?: number;
  urgency?: "normal" | "decision";
  mode?: "wake" | "ride_along";
  state: string;
  can_merge: boolean;
  when?: ReminderWhen;
}

export interface UnifiedScheduleResponse {
  target: string | null;
  reminders: ReminderRecord[];
  deliveries: DeliveryRecord[];
  items: UnifiedScheduleItem[];
  excluded_sources: string[];
  notes: string;
}

export interface MergeSuggestionCluster {
  target: string;
  window_slot?: number;
  anchor_id?: string;
  items: UnifiedScheduleItem[];
  ids: string[];
}

export interface ScheduleSuggestResponse {
  suggestions: MergeSuggestionCluster[];
  non_mergeable?: UnifiedScheduleItem[];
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
  group?: { id: string; name?: string };
  owner?: string;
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

async function readApiError(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as {
      detail?: string | { message?: string; code?: string };
      error?: string | { message?: string };
      message?: string;
    };
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (body.detail && typeof body.detail === "object" && body.detail.message)
      return body.detail.message;
    if (typeof body.error === "string" && body.error) return body.error;
    if (body.error && typeof body.error === "object" && body.error.message)
      return body.error.message;
    if (body.message) return body.message;
  } catch {
    // Non-JSON response; fall through to HTTP status text.
  }
  return response.statusText || `HTTP ${response.status}`;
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
    throw new Error(await readApiError(response));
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
  const enabled = enabledOverride ?? taskBoardNativeAttentionAvailable(info);
  return useQuery({
    queryKey: ["taskBoard", "attention", filter ?? "all", project ?? ""],
    queryFn: () => {
      const params = new URLSearchParams();
      if (filter) params.set("filter", filter);
      if (project) params.set("project", project);
      params.set("limit", "500");
      return attentionRequest<AttentionListResponse>(`/v1/me/tasks/attention?${params}`);
    },
    enabled,
    staleTime: 15_000,
    refetchInterval: cadence,
    retry: false,
  });
}

export function useAttentionItem(ref: string | null, enabledOverride?: boolean) {
  const info = useServerInfo();
  const cadence = useBoardCadence();
  const enabled = Boolean(ref) && (enabledOverride ?? taskBoardNativeAttentionAvailable(info));
  return useQuery({
    queryKey: ["taskBoard", "attentionItem", ref],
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
  const enabled = enabledOverride ?? taskBoardNativeAttentionAvailable(info);
  return useQuery({
    queryKey: ["taskBoard", "attentionSettings", projectId ?? ""],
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

export function useLiveSessions(enabled: boolean) {
  return useQuery({
    queryKey: ["taskBoard", "liveSessions"],
    queryFn: async () => {
      const payload = await attentionRequest<{
        data?: {
          id: string;
          title?: string | null;
          archived?: boolean;
          parent_session_id?: string | null;
          project_id?: string | null;
        }[];
        sessions?: {
          id: string;
          title?: string | null;
          archived?: boolean;
          parent_session_id?: string | null;
          project_id?: string | null;
        }[];
      }>("/v1/sessions?archived=false&limit=100");
      return payload.data ?? payload.sessions ?? [];
    },
    enabled,
    staleTime: 30_000,
    retry: false,
  });
}

export function useUnifiedSchedule(target?: string, enabledOverride?: boolean) {
  const info = useServerInfo();
  const cadence = useBoardCadence();
  const enabled = enabledOverride ?? attentionHubAvailable(info);
  return useQuery({
    queryKey: ["taskBoard", "schedule", target ?? "all"],
    queryFn: () => {
      const params = new URLSearchParams();
      if (target) params.set("target", target);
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
  }>,
): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/item?${new URLSearchParams({ ref })}`,
    { method: "PATCH", body: JSON.stringify(patch) },
  );
}

export async function addChecklistLine(ref: string, text: string): Promise<AttentionRowData> {
  return attentionRequest<AttentionRowData>(
    `/v1/me/tasks/attention/checklist?${new URLSearchParams({ ref })}`,
    { method: "POST", body: JSON.stringify({ text }) },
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
}): Promise<{ reminder: ReminderRecord; merge_suggestions: UnifiedScheduleItem[] }> {
  return attentionRequest("/v1/me/schedule/reminders", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function deleteReminder(id: string): Promise<{ reminder: ReminderRecord }> {
  return attentionRequest(`/v1/me/schedule/reminders?${new URLSearchParams({ id })}`, {
    method: "DELETE",
  });
}

export async function suggestScheduleMerges(target?: string): Promise<ScheduleSuggestResponse> {
  return attentionRequest("/v1/me/schedule/suggest", {
    method: "POST",
    body: JSON.stringify(target ? { target } : {}),
  });
}

export async function mergeScheduleItems(ids: string[]): Promise<Record<string, unknown>> {
  return attentionRequest("/v1/me/schedule/merge", {
    method: "POST",
    body: JSON.stringify({ ids }),
  });
}

export async function patchPersonalAttentionSettings(
  value: Partial<PersonalAttentionSettings>,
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
  settings: Omit<ProjectAttentionSettings, "coordinator_session_id">,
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
  await postEvent(sessionId, {
    type: "message",
    data: {
      role: "user",
      content: [{ type: "input_text", text: content }],
      delivery_mode: "queue",
    } as { role: "user"; content: { type: "input_text"; text: string }[] },
  });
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
  const events: BoardEvent[] = [];
  for (const delivery of schedule.deliveries ?? []) {
    const ref = delivery.ref ?? "";
    const slash = ref.indexOf("/");
    const source = slash > 0 ? ref.slice(0, slash) : "schedule";
    const uid = slash > 0 ? ref.slice(slash + 1) : delivery.id;
    const tsSec =
      delivery.delivered_at ?? delivery.window_at ?? delivery.due_at ?? delivery.created_at;
    const time = new Date(tsSec * 1000).toISOString();
    const deferred =
      delivery.state === "pending" &&
      (delivery.attempts > 0 || delivery.window_at - delivery.due_at > 1800);
    const stateTag = deferred ? "deferred" : delivery.state;
    events.push({
      id: `deliv:${delivery.id}`,
      time,
      source,
      uid,
      kind: `reminder_${stateTag}`,
      label: delivery.text,
      note: `${delivery.kind} · ${delivery.target}`,
      actor: delivery.created_actor,
    });
  }
  return events;
}

/** Shared live waiting count published by TaskBoardPage so the sidebar badge stays in sync. */
let publishedWaitingCount: number | null = null;
const waitingListeners = new Set<() => void>();

export function publishTaskBoardWaitingCount(count: number | null) {
  if (publishedWaitingCount === count) return;
  publishedWaitingCount = count;
  for (const listener of waitingListeners) listener();
}

export function useTaskBoardBadgeCount(enabled: boolean): number {
  const [liveCount, setLiveCount] = useState<number | null>(() => publishedWaitingCount);
  useEffect(() => {
    const sync = () => setLiveCount(publishedWaitingCount);
    waitingListeners.add(sync);
    sync();
    return () => {
      waitingListeners.delete(sync);
    };
  }, []);
  const watchedQuery = useQuery({
    queryKey: ["taskBoard", "attention", "watched", ""],
    queryFn: () =>
      attentionRequest<AttentionListResponse>("/v1/me/tasks/attention?filter=watched&limit=200"),
    enabled: enabled && liveCount === null,
    staleTime: 60_000,
    refetchInterval: 60_000,
    retry: false,
  });
  if (!enabled) return 0;
  if (liveCount !== null) return liveCount;
  return (watchedQuery.data?.items ?? []).filter(
    (row) => !row.gone && (row.stalled || row.overdue || row.waiting_on_me),
  ).length;
}
