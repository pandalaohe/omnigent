// Typed client for the `/v1/projects` first-class projects CRUD
// (`omnigent/server/routes/projects.py`). Projects are owner-private
// containers that group sessions and exist independently of their members —
// so they can be empty, renamed, and deleted without touching sessions.
//
// Session→project membership lives on the session, not here: file/unfile a
// session with `PATCH /v1/sessions/{id}` `{ project_id }` (see sessionsApi).
//
// All requests go through the existing Vite `/v1` proxy. TS surface is
// camelCase-friendly, but the project shape is already flat snake_case-free
// (`id`, `name`), so no boundary conversion is needed.

import type { ProjectApprovalPolicyOverride } from "./approvalTimeoutPreferences";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import type { WorktreeSetupStep } from "./worktreeSetup";

/** One harness's model / effort override under a host's calling defaults. */
export interface ProjectCallingDefaultsHarness {
  model?: string;
  effort?: string;
  speed?: string;
  permission?: string;
  harness_wide?: ("model" | "effort" | "speed" | "permission")[];
}

/** One host's per-project default agent and harness overrides. */
export interface ProjectCallingDefaultsHost {
  agent_id?: string;
  harnesses?: Record<string, ProjectCallingDefaultsHarness>;
}

/**
 * Default session settings a project stores, pre-filled into the new-chat
 * composer. All fields optional — an unset key means "no default for this
 * slot". The vocabulary is client-owned; the server persists the object whole
 * and never acts on it, so adding a key here needs no backend change — except
 * `calling_defaults`, whose shape the server validates on PATCH.
 */
export interface ProjectConfig {
  /** Default host id, or the sandbox sentinel. */
  host_id?: string;
  /** Default working directory / repo path on that host. */
  workspace?: string;
  /**
   * Repository the project was created with. A connected-host project has it
   * checked out at `workspace`; a sandbox project clones it into each new session.
   */
  repository?: { url: string; branch?: string };
  /** Sandbox provider a sandbox project runs on, e.g. "modal". */
  sandbox_provider?: string;
  /** Default agent id for new sessions. */
  agent_id?: string;
  /** Harness inherited by Factory role sessions unless the role overrides it. */
  harness?: string;
  /** Chosen emoji icon (a unicode grapheme, e.g. "🔥"). Unset → default folder. */
  icon?: string;
  /**
   * The owner muted every session in the project: no notifications, unread
   * dots, or badge counts, as if each were muted. Unset = not muted.
   */
  muted?: boolean;
  /**
   * Per-project worktree default. When `true`, a new session in a git workspace
   * starts in a fresh randomly-named worktree; when `false`, it starts directly
   * in the workspace. Both are meaningful: a set value overrides the user-global
   * "always use a worktree" default (Settings › Git). An unset key falls through
   * to that global default.
   */
  use_worktree?: boolean;
  /**
   * Default base branch a new worktree forks from, pre-filled into the
   * composer's base-branch field. Takes precedence over the user-global default
   * (Settings › Git); an unset key falls through to that global default. Blank
   * is never stored (treated the same as unset).
   */
  base_branch?: string;
  /** Owner-declared commands to show when a marker is absent from a linked worktree. */
  worktree_setup?: WorktreeSetupStep[];
  /**
   * Default model for new sessions when the default agent is a native coding
   * harness with a model choice (e.g. Claude Code's version-agnostic "opus"
   * alias, or a Codex model id resolved on the host). Only meaningful
   * alongside an `agent_id` whose harness takes a model override; unset =
   * the harness's own configured default.
   */
  model?: string;
  /**
   * Per-host default agent plus `harness -> {model, effort}` overrides, keyed
   * by host id. The server validates this key's shape on PATCH; an unset host
   * falls through the resolution chain to the user's master table.
   */
  calling_defaults?: Record<string, ProjectCallingDefaultsHost>;
  /** Per-host (and `"*"` all-hosts) blocked catalog agent ids. */
  blocked_agents?: Record<string, string[]>;
  orchestration?: {
    child_cap?: number | "none";
    session_choice?: "off" | { pin: string };
    standing_approval?: { remove?: string[]; exceptions?: string[] };
    standing_pass?: { remove?: string[]; exceptions?: string[] };
    approval_policy?: ProjectApprovalPolicyOverride;
  };
  /**
   * Default reasoning effort for new sessions with the default agent (e.g.
   * `"high"`), from that harness's ladder; Codex validates it against the
   * model's ladder. Unset = the harness's own configured effort.
   */
  effort?: string;
}

/** A first-class project. Mirrors the `ProjectObject` response shape. */
export interface Project {
  id: string;
  name: string;
  /** Owner user id; `null` in single-user / OSS mode. */
  user_id?: string | null;
  created_at?: number;
  updated_at?: number | null;
  /** Stored default session settings; `{}` when the project has none. */
  config?: ProjectConfig;
  /** Content revision used by narrow project-default writes. */
  config_revision?: string;
  archived_at?: number | null;
  archive_summary?: { sessions: number; tasks: number };
}

export interface ProjectArchivePreview {
  sessions: {
    id: string;
    title: string;
    status: string;
    project_id: string | null;
    parent_id?: string | null;
    belongs_to_project?: boolean;
    via_parent_outside_project: boolean;
    host_keeps_cli: boolean;
  }[];
  scheduled_tasks: {
    id: string;
    name: string;
    state: string;
    next_run_at: string | null;
    last_run_status: string | null;
  }[];
  health_check_uses_project: boolean;
}

export interface ProjectArchiveResult {
  status: "complete" | "incomplete";
  project: Project;
  batch: string | null;
  sessions: { done: string[]; skipped: { id: string; reason: string }[] };
  tasks: {
    done: { id: string; name: string; next_run_at: string | null }[];
    skipped: { id: string; reason: string }[];
  };
  failed: { id: string; kind: string; error: string }[];
}

interface ProjectListResponse {
  object: "list";
  data: Project[];
}

async function readError(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { error?: { message?: string }; message?: string };
    return body.error?.message ?? body.message ?? `${res.status} ${res.statusText}`;
  } catch {
    return `${res.status} ${res.statusText}`;
  }
}

/** List the caller's projects in their preferred display order. */
export async function listProjects(options?: {
  includeArchived?: boolean;
  archivedOnly?: boolean;
}): Promise<Project[]> {
  const suffix = options?.archivedOnly
    ? "?archived=only"
    : options?.includeArchived
      ? "?include_archived=true"
      : "";
  const res = await authenticatedFetch(`/v1/projects${suffix}`);
  if (!res.ok) throw new Error(await readError(res));
  const body = (await res.json()) as ProjectListResponse;
  return body.data;
}

export async function listArchivedProjectPage(limit: number, after?: string, signal?: AbortSignal) {
  const params = new URLSearchParams({ archived: "only", limit: String(limit) });
  if (after) params.set("after", after);
  const res = await authenticatedFetch(`/v1/projects?${params}`, { signal });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectListResponse & { last_id: string | null; has_more: boolean };
}

export async function previewProjectArchive(id: string): Promise<ProjectArchivePreview> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/archive-preview`);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectArchivePreview;
}

export async function archiveProject(id: string): Promise<ProjectArchiveResult> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/archive`, {
    method: "POST",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectArchiveResult;
}

export async function unarchiveProject(id: string): Promise<ProjectArchiveResult> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/unarchive`, {
    method: "POST",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectArchiveResult;
}

/** Fetch a single project (including its `config`) by id. 404s if not owned. */
export async function getProject(id: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

export interface ProjectHostRoot {
  host_id: string;
  workspace: string;
  source: "entry" | "binding" | "config";
  /**
   * Repository a worktree is created from on that host, or `null` when none
   * is registered. Absent on servers that predate the field.
   */
  checkout?: string | null;
}

export interface ProjectHostRoots {
  roots: ProjectHostRoot[];
  default_host_id: string | null;
  default_host_reason: "config" | "single_root" | "ambiguous" | "none";
}

export async function getProjectHostRoots(id: string): Promise<ProjectHostRoots> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/host-roots`);
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProjectHostRoots;
}

/** A project's entry directory on one host — where its sessions open. */
export interface ProjectHostEntry {
  host_id: string;
  /** Canonical directory path on that host, as the host returned it. */
  workspace: string;
  updated_at: number | null;
  /**
   * Whether the host checked the path on the PUT that returned this entry.
   * Response-only: absent on list reads and on servers that predate it; a
   * stored-but-unchecked path means the host was offline.
   */
  checked?: boolean;
  host_agent_id?: string;
  initialization_notice?: string;
}

interface ProjectEntryListResponse {
  entries: ProjectHostEntry[];
}

/** List a project's per-host entry directories. Empty when none are set. */
export async function listProjectEntries(id: string): Promise<ProjectHostEntry[]> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/entries`);
  const body = await readCollaborationJsonOrThrow<ProjectEntryListResponse>(res);
  return body.entries;
}

/**
 * Validate and store one host's entry directory. The host canonicalises the
 * typed path; the returned entry carries what was actually stored, plus the
 * post-bind hook outcome (absent on servers that predate the hook).
 */
export async function putProjectEntry(
  id: string,
  hostId: string,
  workspace: string,
  agentContext?: { agent_id: string | null; project_agent_id: string | null },
): Promise<ProjectHostEntry & { post_bind?: PostBindResult }> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/entries/${encodeURIComponent(hostId)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace, ...agentContext }),
    },
  );
  return readCollaborationJsonOrThrow<ProjectHostEntry & { post_bind?: PostBindResult }>(res);
}

/** Delete one host's entry directory. 404s when the host has none. */
export async function deleteProjectEntry(id: string, hostId: string): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/entries/${encodeURIComponent(hostId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/**
 * Create a project, optionally with initial `config` defaults. Rejects with the
 * server's message on a duplicate name (409) so callers can surface it inline.
 */
export async function createProject(name: string, config?: ProjectConfig): Promise<Project> {
  const res = await authenticatedFetch("/v1/projects", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config ? { name, config } : { name }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/** Rename a project (O(1) — members reference the id, not the name string). */
export async function renameProject(id: string, name: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/**
 * Replace a project's stored `config` defaults. Passing `{}` clears them
 * (the server treats `{}` as "clear", distinct from omitting the field, which
 * leaves config unchanged). Only `config` is sent, so the name is untouched.
 */
export async function updateProjectConfig(
  id: string,
  config: ProjectConfig,
  expectedConfig?: ProjectConfig,
): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      config,
      ...(expectedConfig ? { expected_config: expectedConfig } : {}),
    }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/** Patch only selected defaults on one host/harness after a fresh project read. */
export async function patchProjectCallingDefaults(
  id: string,
  patch: {
    expected_revision: string;
    host_id: string;
    harness: string;
    fields: Partial<Record<"model" | "effort" | "speed" | "permission", string | null>>;
    copy_agent?: boolean;
    agent_id?: string | null;
  },
): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/calling-defaults`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/**
 * Delete a project. Only the container is removed; member sessions are kept
 * (never cascade-deleted). Their `project_id` is left dangling server-side, but
 * the dual-read listing joins against the (now-absent) project, so they surface
 * as unfiled. Returns 404 if not found / not owned.
 */
export async function deleteProject(id: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(await readError(res));
}

/** A repository registered on a collaboration project. */
export interface ProjectRepository {
  id: string;
  project_id: string;
  name: string;
  /** `"code"` is the repository the project changes; `"related"` is context. */
  role: "code" | "related";
  remote_url: string;
  default_branch: string;
  context_manifest_path: string;
  revision: number;
  created_at: number;
  updated_at: number | null;
}

/**
 * Outcome of the host's post-bind hook on a binding PUT/verify. Response-only
 * (never persisted), and absent entirely on servers that predate the hook.
 */
export interface PostBindResult {
  status: string;
  exit_code: number | null;
  output: string | null;
  error: string | null;
}

/** A per-host directory binding of a collaboration project. */
export interface ProjectHostBinding {
  id: string;
  project_id: string;
  host_id: string;
  name: string;
  is_primary: boolean;
  repository_id: string;
  workspace: string;
  enabled: boolean;
  revision: number;
  path_verified_at: number | null;
  created_at: number;
  updated_at: number | null;
  initialization_notice?: string;
  /** Hook outcome from the PUT/verify that returned this binding, if any. */
  post_bind?: PostBindResult;
  /**
   * Whether the host checked the path on the PUT/verify that returned this
   * binding. Response-only: absent on list reads and on servers that predate
   * it; a stored-but-unchecked path means the host was offline.
   */
  checked?: boolean;
}

/**
 * The latest host setup command outcome for one folder, kept in memory by the
 * server since it started (`at` is that run's ISO timestamp).
 */
export interface SetupOutcome {
  host_id: string;
  kind: "entry" | "binding";
  /** Binding name for `"binding"`, or `null` for the project folder entry. */
  target: string | null;
  status: string;
  exit_code: number | null;
  output: string | null;
  error: string | null;
  at: string;
}

/** Machine-readable collaboration config problem. */
export interface ProjectCollaborationProblem {
  code: "dangling_repository";
  binding_id: string;
  host_id: string;
  repository_id: string;
}

/** Collaboration config plus validation status for a project. */
export interface ProjectCollaboration {
  repositories: ProjectRepository[];
  bindings: ProjectHostBinding[];
  problems: ProjectCollaborationProblem[];
  /** Absent on servers that predate per-folder setup outcomes. */
  setup_outcomes?: SetupOutcome[];
}

/** Body for `PUT .../repositories/{name}` (extra keys forbidden server-side). */
export interface PutProjectRepositoryBody {
  remote_url: string;
  default_branch: string;
  /** Omitted keeps the stored role; `"related"` on create. */
  role?: "code" | "related";
  context_manifest_path?: string;
}

/** Body for `PUT .../hosts/{host_id}/bindings/{name}`. */
export interface PutProjectHostBindingBody {
  workspace: string;
  repository_name: string;
  /**
   * @deprecated Ignored by the server; the primary binding is derived from
   * the code repository. Kept for callers from before the Code tab; removal
   * target 0.17.0.
   */
  is_primary?: boolean;
  enabled?: boolean;
}

async function readCollaborationJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

/** Fetch a project's collaboration config plus validation status. */
export async function getProjectCollaboration(id: string): Promise<ProjectCollaboration> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/collaboration`);
  return readCollaborationJsonOrThrow<ProjectCollaboration>(res);
}

/** Register a repository or revise its registration. */
export async function putProjectRepository(
  id: string,
  name: string,
  body: PutProjectRepositoryBody,
): Promise<ProjectRepository> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/repositories/${encodeURIComponent(name)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readCollaborationJsonOrThrow<ProjectRepository>(res);
}

/** Delete a registered repository. */
export async function deleteProjectRepository(id: string, name: string): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/repositories/${encodeURIComponent(name)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/** Validate and store a host binding. */
export async function putProjectHostBinding(
  id: string,
  hostId: string,
  name: string,
  body: PutProjectHostBindingBody,
): Promise<ProjectHostBinding> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/hosts/${encodeURIComponent(hostId)}/bindings/${encodeURIComponent(name)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readCollaborationJsonOrThrow<ProjectHostBinding>(res);
}

/** Delete a host binding. */
export async function deleteProjectHostBinding(
  id: string,
  hostId: string,
  name: string,
): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/hosts/${encodeURIComponent(hostId)}/bindings/${encodeURIComponent(name)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/** Re-run host validation for the stored binding path. */
export async function verifyProjectHostBinding(
  id: string,
  hostId: string,
  name: string,
): Promise<ProjectHostBinding> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/hosts/${encodeURIComponent(hostId)}/bindings/${encodeURIComponent(name)}/verify`,
    { method: "POST" },
  );
  return readCollaborationJsonOrThrow<ProjectHostBinding>(res);
}

/** Live git facts for one folder on a host, as the host reported them. */
export interface HostFolderFacts {
  exists: boolean;
  is_dir: boolean;
  is_repo: boolean;
  /** Work-tree root, or `null` when git could not name one. */
  toplevel: string | null;
  /** Checked-out branch, or `null` when detached or unborn. */
  branch: string | null;
  /** Locally recorded remote default branch, then main/master; absent on older hosts. */
  default_branch?: string | null;
  /** Full HEAD commit sha, or `null` when unresolvable. */
  head: string | null;
  detached: boolean;
  /** `null` when the status read timed out — unknown, not clean. */
  dirty: boolean | null;
  /** Credential-free fetch remotes; normalized to `[]` on a partial read. */
  remotes: { name: string; url: string }[];
  setup_command_configured: boolean;
  error: string | null;
}

/**
 * Result of a folder-facts read. `offline` covers an unreachable host and a
 * timed-out read; `unsupported` is a host build without the facts frame.
 */
export type HostFolderFactsResult =
  | { state: "ok"; facts: HostFolderFacts }
  | { state: "offline" }
  | { state: "unsupported" }
  | { state: "error"; message: string };

/**
 * Read live git facts for a folder on a host. Resolves a discriminated result
 * instead of throwing: the Code tab renders every state as a fact.
 */
export async function getHostFolderFacts(
  hostId: string,
  path: string,
): Promise<HostFolderFactsResult> {
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/folder-facts?path=${encodeURIComponent(path)}`,
  );
  if (res.status === 409) return { state: "offline" };
  if (res.status === 501) return { state: "unsupported" };
  if (!res.ok) return { state: "error", message: await readError(res) };
  const facts = (await res.json()) as HostFolderFacts;
  return { state: "ok", facts: { ...facts, remotes: facts.remotes ?? [] } };
}

/** The text an agent receives at session start, and whether it was delivered. */
export interface AgentCodeNote {
  text: string | null;
  delivered: boolean;
  reason: "host_offline" | "host_update_needed" | null;
}

/** Fetch the code-location preview for one host (same text the agent gets). */
export async function getAgentCodeNote(projectId: string, hostId: string): Promise<AgentCodeNote> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/hosts/${encodeURIComponent(hostId)}/agent-code-note`,
  );
  return readCollaborationJsonOrThrow<AgentCodeNote>(res);
}

export interface TicketDeletionProgress {
  deleted: number;
  removed_rows: number;
  remaining: number | "unknown";
}

/** Preview or remove one bounded batch; preview never changes the project. */
export async function deleteProjectTickets(
  id: string,
  dryRun = false,
): Promise<TicketDeletionProgress> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/tickets:delete-all${dryRun ? "?dry_run=true" : ""}`,
    { method: "POST" },
  );
  if (dryRun && res.status === 404) {
    // API-only and bundled-UI servers have different missing-route response bodies.
    const infoResponse = await authenticatedFetch("/v1/info");
    if (infoResponse.ok) {
      const info = await infoResponse.json();
      if (
        typeof info?.accounts_enabled === "boolean" &&
        (info.factory_ticket_cleanup === undefined || info.factory_ticket_cleanup === false)
      ) {
        return { deleted: 0, removed_rows: 0, remaining: "unknown" };
      }
    }
  }
  if (!res.ok) throw new Error(await readError(res));
  const progress = (await res.json()) as TicketDeletionProgress;
  if (
    ![progress.deleted, progress.removed_rows, progress.remaining].every(
      (value) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0,
    )
  ) {
    throw new Error("Invalid ticket cleanup response; the project was not deleted.");
  }
  return progress;
}

// Each request removes up to 5,000 rows (25 batches of 200), so one click clears up to
// 50,000 rows. Larger boards need another click.
const CLEANUP_REQUESTS_PER_CLICK = 10;

/** Clear tickets with bounded retries, including tickets spanning several batches. */
export async function clearProjectTickets(
  id: string,
  onProgress?: (remaining: number) => void,
): Promise<void> {
  for (let request = 0; request < CLEANUP_REQUESTS_PER_CLICK; request++) {
    // Each cleanup request must finish before the next one starts.
    // oxlint-disable-next-line no-await-in-loop
    const progress = await deleteProjectTickets(id);
    if (progress.remaining === "unknown") {
      throw new Error("Ticket cleanup is unavailable on this server.");
    }
    onProgress?.(progress.remaining);
    if (progress.remaining === 0) return;
  }
  throw new Error(
    "Ticket cleanup is incomplete. The project was not deleted. Click Delete again to continue.",
  );
}

export interface ProjectOrder {
  ordered_project_ids: string[] | null;
  sort_mode: "alphabetical" | "manual";
}

export async function getProjectOrder(): Promise<ProjectOrder> {
  const res = await authenticatedFetch("/v1/projects/order");
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProjectOrder;
}

export async function saveProjectOrder(ids: string[] | null): Promise<ProjectOrder> {
  const res = await authenticatedFetch("/v1/projects/order", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ordered_project_ids: ids }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProjectOrder;
}

/** The project was renamed, but some of its sessions weren't moved to the new name. */
export class ProjectMembersNotMovedError extends Error {
  constructor(reason: string) {
    super(`Renamed the project, but some of its sessions weren't moved: ${reason}`);
    this.name = "ProjectMembersNotMovedError";
  }
}
