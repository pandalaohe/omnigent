// Typed clients for the `/v1/calling-defaults` routes
// (`omnigent/server/routes/calling_defaults.py`): the cached model catalogs
// that fill the settings dropdowns, and the read-only resolution preview used
// by New Chat seeding. The chain itself is server-side only.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import type { NativeModelOption } from "./types";
import { selectableModelCatalog, type ModelResolutionNote } from "./modelReference";

/** One cached `(host, harness)` model catalog plus its staleness. */
export interface CallingDefaultsCatalogRow {
  host_id: string;
  harness: string;
  models: NativeModelOption[];
  preview_models?: NativeModelOption[];
  permission_options?: { value: string; label: string; description?: string; concept?: string }[];
  injects_prompt?: boolean | null;
  /** Unix epoch seconds of the last successful sync; `null` when none. */
  fetched_at: number | null;
  /** The last sync failed, or the host is offline on this replica. */
  stale: boolean;
  /** The last sync's failure text (e.g. `"unsupported"`), or `null`. */
  error: string | null;
}

/** One default-sourced value the cached catalog does not offer. */
export interface CallingDefaultsProblem {
  field: string;
  setting: string;
  message: string;
}

/** One create's resolved calling triple, with per-field sources and problems. */
export interface CallingDefaultsResolution {
  notes?: ModelResolutionNote[];
  agent_id: string | null;
  harness: string | null;
  model: string | null;
  default_model?: string | null;
  /** Where `default_model` came from: the host's own default or the managed
   * provider's (`sandbox`). Absent from older servers. */
  default_source?: "host" | "sandbox" | null;
  effort: string | null;
  speed?: string | null;
  permission?: string | null;
  /** Source tokens keyed by field: `agent`, `model`, `effort`. */
  sources: Record<string, string>;
  level?: Record<string, "cell" | "host" | "row" | "corner">;
  problems: CallingDefaultsProblem[];
}

export interface CallingDefaultsSyncOptions {
  hostId?: string;
  harness?: string;
}

export interface CallingDefaultsResolveOptions {
  projectId?: string;
  /** Omitted / `null` resolves the project's host-independent layers only. */
  hostId?: string | null;
  agentId?: string;
  harness?: string;
  /**
   * The managed provider a hostless create would launch on. With no host it
   * resolves `default_model` against that provider's catalog, which is the
   * model a Default pick really starts.
   */
  sandboxProvider?: string | null;
}

async function readCatalogRows(res: Response): Promise<CallingDefaultsCatalogRow[]> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  const body = (await res.json()) as { rows?: CallingDefaultsCatalogRow[] };
  return (body.rows ?? []).map((row) => {
    const models = selectableModelCatalog(row.models);
    return models.length === row.models.length
      ? row
      : { ...row, models, preview_models: row.models };
  });
}

/** Refresh the caller's cached model catalogs; both filters narrow the sync. */
export async function syncCallingDefaults(
  options: CallingDefaultsSyncOptions = {},
): Promise<CallingDefaultsCatalogRow[]> {
  const body: Record<string, string> = {};
  if (options.hostId) body.host_id = options.hostId;
  if (options.harness) body.harness = options.harness;
  const res = await authenticatedFetch("/v1/calling-defaults/sync", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return readCatalogRows(res);
}

/** Read back the caller's cached catalogs, stale rows included. */
export async function listCallingDefaultCatalogs(): Promise<CallingDefaultsCatalogRow[]> {
  const res = await authenticatedFetch("/v1/calling-defaults/catalogs?cached_only=true");
  return readCatalogRows(res);
}

/** Resolve one create's agent / harness / model / effort; a pure read. */
export async function resolveCallingDefaults(
  options: CallingDefaultsResolveOptions = {},
): Promise<CallingDefaultsResolution> {
  const params = new URLSearchParams();
  if (options.projectId) params.set("project_id", options.projectId);
  if (options.hostId) params.set("host_id", options.hostId);
  if (options.agentId) params.set("agent_id", options.agentId);
  if (options.harness) params.set("harness", options.harness);
  if (options.sandboxProvider) params.set("sandbox_provider", options.sandboxProvider);
  const query = params.toString();
  const res = await authenticatedFetch(`/v1/calling-defaults/resolve${query ? `?${query}` : ""}`);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as CallingDefaultsResolution;
}
