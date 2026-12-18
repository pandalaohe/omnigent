import { authenticatedFetch } from "@/lib/identity";

export interface TestRunLink {
  label: string;
  url: string;
}

export interface TestRun {
  id: string;
  label: string;
  status: "running" | "queued";
  rank: number | null;
  started_at: string | null;
  task: string | null;
  session: string | null;
  link: TestRunLink | null;
}

export interface TestEnvironment {
  id: string;
  label: string;
  state: "live" | "stale";
  reported_at: string | null;
  running: number;
  queued: number;
  runs: TestRun[];
}

function textOrNull(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function numberOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parseLink(value: unknown): TestRunLink | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  return typeof record.label === "string" && typeof record.url === "string"
    ? { label: record.label, url: record.url }
    : null;
}

function parseRun(value: unknown): TestRun | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  if (
    typeof record.id !== "string" ||
    typeof record.label !== "string" ||
    (record.status !== "running" && record.status !== "queued")
  ) {
    return null;
  }
  return {
    id: record.id,
    label: record.label,
    status: record.status,
    rank: numberOrNull(record.rank),
    started_at: textOrNull(record.started_at),
    task: textOrNull(record.task),
    session: textOrNull(record.session),
    link: parseLink(record.link),
  };
}

function parseEnvironment(value: unknown): TestEnvironment | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  if (
    typeof record.id !== "string" ||
    typeof record.label !== "string" ||
    (record.state !== "live" && record.state !== "stale")
  ) {
    return null;
  }
  const runs = Array.isArray(record.runs)
    ? record.runs.map(parseRun).filter((run): run is TestRun => run !== null)
    : [];
  return {
    id: record.id,
    label: record.label,
    state: record.state,
    reported_at: textOrNull(record.reported_at),
    running: numberOrNull(record.running) ?? 0,
    queued: numberOrNull(record.queued) ?? 0,
    runs,
  };
}

export async function fetchTestEnvironments(options?: {
  signal?: AbortSignal;
}): Promise<TestEnvironment[]> {
  const response = await authenticatedFetch("/v1/test-environments", {
    cache: "no-store",
    signal: options?.signal,
  });
  if (!response.ok) throw new Error(`Test environments request failed (${response.status})`);
  const body: unknown = await response.json();
  const raw =
    body &&
    typeof body === "object" &&
    Array.isArray((body as { environments?: unknown }).environments)
      ? (body as { environments: unknown[] }).environments
      : [];
  return raw.map(parseEnvironment).filter((entry): entry is TestEnvironment => entry !== null);
}
