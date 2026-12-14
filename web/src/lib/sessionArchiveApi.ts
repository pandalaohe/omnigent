/**
 * Admin API client and React Query hooks for monthly cold-archive retention.
 *
 * Restoring a cold tree invalidates the ``["conversations"]`` query family so
 * the sidebar session list immediately reflects the restored root session.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";

export type SessionArchiveEffectiveState = "running" | "dry-run" | "blocked" | "off";

export interface SessionArchiveMonthSummary {
  month: string;
  tree_count: number;
  session_count: number;
  size_bytes: number;
  restorable_tree_count: number;
  restored_tree_count: number;
}

export interface SessionArchiveLastRun {
  mode: string;
  trees_seen?: number;
  trees_packed?: number;
  trees_deleted?: number;
  sessions_deleted?: number;
  skipped?: number;
  errors?: number;
  capped?: boolean;
  blocked_reason?: string | null;
  blocked_detail?: string | null;
  cutoff?: number | null;
  ran_at?: number | null;
}

/** One idle auto-archive sweep, as the status JSON records it. */
export interface SessionAutoArchiveLastRun {
  mode: string;
  days?: number;
  child_days?: number;
  archived?: number;
  would_archive?: number;
  top_level_archived?: number;
  child_archived?: number;
  skipped?: number;
  errors?: number;
  capped?: boolean;
  orphaned_under_archived?: number;
  excluded_counts?: Record<string, number>;
  top_level_cutoff?: number | null;
  child_cutoff?: number | null;
  ran_at?: number | null;
}

/**
 * The idle auto-archive windows. ``0`` turns a tier off; a positive window
 * archives unarchived sessions idle past it, unless a protection holds them.
 */
export interface SessionArchiveAutoArchive {
  days: number;
  days_config_default: number;
  days_override: number | null;
  child_days: number;
  child_days_config_default: number;
  child_days_override: number | null;
  max_days: number;
  dry_run: boolean;
  state: "off" | "dry-run" | "running" | "unavailable";
  last_run: SessionAutoArchiveLastRun | null;
}

export interface SessionAutoArchiveCandidate {
  id: string;
  title: string;
  tier: "top_level" | "child";
  parent_id: string | null;
  root_id: string;
  updated_at: number;
  idle_seconds: number;
  parent_archived: boolean;
}

export interface SessionAutoArchivePreview {
  workspace_id: number;
  days: number;
  child_days: number;
  top_level_cutoff: number | null;
  top_level_cutoff_iso: string | null;
  child_cutoff: number | null;
  child_cutoff_iso: string | null;
  top_level_count: number;
  child_count: number;
  total_count: number;
  truncated: boolean;
  excluded_counts: Record<string, number>;
  orphaned_under_archived: number;
  candidates: SessionAutoArchiveCandidate[];
  dry_run: boolean;
  state: string;
  ran_at: number;
}

export interface SessionArchiveState {
  object: "session_archive";
  archive_dir: string | null;
  retention_days: number;
  retention_days_config_default: number;
  retention_days_override: number | null;
  retention_days_max: number;
  dry_run: boolean;
  state: SessionArchiveEffectiveState;
  folder_ready: boolean;
  blocked_reason: string | null;
  blocked_detail: string | null;
  archive_id: string | null;
  free_bytes: number | null;
  can_initialize: boolean;
  cutoff: number | null;
  cutoff_iso: string | null;
  search_index_unindexed_count?: number;
  last_run: SessionArchiveLastRun | null;
  auto_archive: SessionArchiveAutoArchive;
  months: SessionArchiveMonthSummary[];
}

export interface SessionArchivePreviewTree {
  root_id: string;
  title: string;
  member_count: number;
  archived_at: number;
  last_activity: number;
}

export interface SessionArchivePreview {
  workspace_id: number;
  days: number;
  cutoff: number | null;
  cutoff_iso: string | null;
  tree_count: number;
  session_count: number;
  trees: SessionArchivePreviewTree[];
}

export interface SessionArchiveTree {
  root_id: string;
  title: string;
  month: string;
  member_count: number;
  last_activity: number;
  archived_at: number;
  packed_at: number;
  size_bytes: number;
  status: string;
  generations_count: number;
  missing_blob_count: number;
  live_member_count: number;
}

export interface SessionArchiveMonthResponse {
  workspace_id: number;
  month: string;
  trees: SessionArchiveTree[];
}

export interface SessionArchiveRestoreResult {
  workspace_id: number;
  root_id: string;
  inserted: string[];
  skipped_live: string[];
  missing_blobs: string[];
  generations_used: string[];
  upgraded_from_revision: string | null;
}

export interface ColdSessionDetail {
  object: "cold_session_detail";
  session_id: string;
  root_id: string;
  title: string;
  archive_month: string | null;
  project: string | null;
  agent_name: string | null;
  host_id: string | null;
  git_branch: string | null;
  labels_text: string;
  digest_text: string;
  created_at: number;
  updated_at: number;
  archived_at: number | null;
  packed_at: number | null;
  member_count: number;
}

export function coldSessionRoute(archiveMonth: string | null | undefined, rootId: string): string {
  const params = new URLSearchParams();
  if (archiveMonth) params.set("month", archiveMonth);
  params.set("root", rootId);
  return `/settings/cold-archive?${params.toString()}`;
}

const SESSION_ARCHIVE_QUERY_KEY = ["session-archive"] as const;
const sessionArchiveMonthKey = (month: string) => ["session-archive", "month", month] as const;

async function readErrorMessage(res: Response): Promise<string> {
  const body = await res.json().catch(() => ({}));
  return body?.error?.message ?? body?.detail ?? `${res.status} ${res.statusText}`;
}

export async function fetchSessionArchive(): Promise<SessionArchiveState> {
  const res = await authenticatedFetch("/v1/session-archive");
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveState;
}

export async function updateSessionArchiveDays(
  retentionDays: number,
): Promise<SessionArchiveState> {
  const res = await authenticatedFetch("/v1/session-archive", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ retention_days: retentionDays }),
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveState;
}

export async function updateSessionAutoArchiveDays(update: {
  days?: number;
  childDays?: number;
}): Promise<SessionArchiveState> {
  const res = await authenticatedFetch("/v1/session-archive", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ...(update.days === undefined ? {} : { auto_archive_days: update.days }),
      ...(update.childDays === undefined ? {} : { auto_archive_child_days: update.childDays }),
    }),
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveState;
}

export async function previewSessionAutoArchive(
  params: { days?: number; childDays?: number; limit?: number } = {},
): Promise<SessionAutoArchivePreview> {
  const res = await authenticatedFetch("/v1/session-archive/auto-archive-preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ...(params.days === undefined ? {} : { days: params.days }),
      ...(params.childDays === undefined ? {} : { child_days: params.childDays }),
      ...(params.limit === undefined ? {} : { limit: params.limit }),
    }),
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionAutoArchivePreview;
}

export async function initializeSessionArchive(): Promise<SessionArchiveState> {
  const res = await authenticatedFetch("/v1/session-archive/init", {
    method: "POST",
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveState;
}

export async function previewSessionArchive(days?: number): Promise<SessionArchivePreview> {
  const res = await authenticatedFetch("/v1/session-archive/preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(days === undefined ? {} : { days }),
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchivePreview;
}

export async function fetchSessionArchiveMonth(
  month: string,
): Promise<SessionArchiveMonthResponse> {
  const res = await authenticatedFetch(`/v1/session-archive/months/${encodeURIComponent(month)}`);
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveMonthResponse;
}

export async function restoreSessionArchiveTree(
  rootId: string,
): Promise<SessionArchiveRestoreResult> {
  const res = await authenticatedFetch("/v1/session-archive/restore", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ root_id: rootId }),
  });
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as SessionArchiveRestoreResult;
}

export async function fetchColdSessionDetail(rootId: string): Promise<ColdSessionDetail> {
  const res = await authenticatedFetch(`/v1/sessions/cold/${encodeURIComponent(rootId)}`);
  if (!res.ok) throw new Error(await readErrorMessage(res));
  return (await res.json()) as ColdSessionDetail;
}

export function useColdSessionDetail(rootId: string | null, enabled = true) {
  return useQuery({
    queryKey: ["session-archive", "cold-detail", rootId ?? "none"],
    queryFn: () => fetchColdSessionDetail(rootId!),
    enabled: enabled && Boolean(rootId),
    staleTime: 10_000,
    retry: false,
  });
}

export function useSessionArchive({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: SESSION_ARCHIVE_QUERY_KEY,
    queryFn: fetchSessionArchive,
    staleTime: 5_000,
    enabled,
  });
}

export function useUpdateSessionArchiveDays() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (retentionDays: number) => updateSessionArchiveDays(retentionDays),
    onSuccess: (next) => {
      queryClient.setQueryData(SESSION_ARCHIVE_QUERY_KEY, next);
    },
  });
}

export function useUpdateSessionAutoArchiveDays() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (update: { days?: number; childDays?: number }) =>
      updateSessionAutoArchiveDays(update),
    onSuccess: (next) => {
      queryClient.setQueryData(SESSION_ARCHIVE_QUERY_KEY, next);
    },
  });
}

export function usePreviewSessionAutoArchive() {
  return useMutation({
    mutationFn: (params: { days?: number; childDays?: number; limit?: number }) =>
      previewSessionAutoArchive(params),
  });
}

export function useInitializeSessionArchive() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => initializeSessionArchive(),
    onSuccess: (next) => {
      queryClient.setQueryData(SESSION_ARCHIVE_QUERY_KEY, next);
    },
  });
}

export function usePreviewSessionArchive() {
  return useMutation({
    mutationFn: (days?: number) => previewSessionArchive(days),
  });
}

export function useSessionArchiveMonth(month: string | null, enabled = true) {
  return useQuery({
    queryKey: month ? sessionArchiveMonthKey(month) : ["session-archive", "month", "none"],
    queryFn: () => fetchSessionArchiveMonth(month!),
    enabled: enabled && month !== null,
    staleTime: 5_000,
  });
}

export function useRestoreSessionArchiveTree() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (rootId: string) => restoreSessionArchiveTree(rootId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: SESSION_ARCHIVE_QUERY_KEY });
    },
  });
}

export function formatArchiveBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}
