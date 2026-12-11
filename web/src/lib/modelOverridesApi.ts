import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export interface ModelOverrideTarget {
  project_id?: string;
  host_id?: string | null;
  harness?: string | null;
}

export interface OverrideDestination {
  host_id: string;
  host_name: string;
  harness: string;
  status: "valid" | "stale" | "unverified";
  inherited?: string | null;
  inherited_source?: string;
  comparison?: "equal" | "different" | "unknown";
  clearable?: boolean;
}

export interface ModelOverrideRow {
  kind: "project" | "account";
  target: ModelOverrideTarget;
  name: string;
  saved: string;
  revision: string;
  destinations: OverrideDestination[];
  clearable: boolean;
  replacement_ids: string[];
}

interface ModelOverridePage {
  rows: ModelOverrideRow[];
  next_after: string | null;
}

const endpoint = "/v1/calling-defaults/model-overrides";

async function request<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await authenticatedFetch(url, {
    method,
    ...(body === undefined
      ? {}
      : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export async function listModelOverrides(): Promise<ModelOverrideRow[]> {
  const rows: ModelOverrideRow[] = [];
  let after: string | null = null;
  do {
    // oxlint-disable-next-line no-await-in-loop -- Each response supplies the next cursor.
    const page: ModelOverridePage = await request<ModelOverridePage>(
      after ? `${endpoint}?after=${encodeURIComponent(after)}` : endpoint,
    );
    rows.push(...page.rows);
    after = page.next_after;
  } while (after);
  return rows;
}

export function previewModelOverrides(targets: ModelOverrideTarget[]) {
  return request<{
    rows: ModelOverrideRow[];
    revisions: Record<string, string>;
    confirmation: Record<string, string>;
  }>(`${endpoint}/preview`, "POST", {
    targets,
  });
}

export function clearModelOverrides(
  targets: ModelOverrideTarget[],
  revisions: Record<string, string>,
  confirmation: Record<string, string>,
) {
  return request<{ results: { project_id: string; status: string; reason?: string }[] }>(
    `${endpoint}/clear`,
    "POST",
    { targets, expected_revisions: revisions, confirmation },
  );
}

export function replaceModelOverride(row: ModelOverrideRow, model: string) {
  if (row.kind === "account") {
    return request("/v1/me/calling-defaults", "PATCH", {
      ...row.target,
      expected_revision: row.revision,
      fields: { model },
    });
  }
  return request(`${endpoint}/replace`, "POST", {
    target: row.target,
    expected_revision: row.revision,
    model,
  });
}
