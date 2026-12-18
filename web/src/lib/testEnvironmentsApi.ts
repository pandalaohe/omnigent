import { authenticatedFetch } from "@/lib/identity";

export interface TestRunLink {
  label: string;
  url: string;
}

/** Optional submission grouping exposed by newer snapshot readers. */
export interface TestRunGroup {
  id: string;
  label: string;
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
  /** Absent from version-1 snapshots; tolerate it arriving later. */
  group: TestRunGroup | null;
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

function printableText(value: unknown, limit: number): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (text === "" || text.length > limit || /[\p{Cc}\p{Cf}]/u.test(text)) return null;
  return text;
}

function parseLink(value: unknown): TestRunLink | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  const label = printableText(record.label, 32);
  const url = printableText(record.url, 500);
  if (label === null || url === null) return null;
  try {
    const parsed = new URL(url);
    if ((parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.hostname) {
      return { label, url };
    }
  } catch {
    // A malformed URL is dropped rather than rendered as a link.
  }
  return null;
}

function parseGroup(value: unknown): TestRunGroup | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  const id = printableText(record.id, 128);
  if (id === null) return null;
  const label = printableText(record.label, 80) ?? id;
  return { id, label };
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
    group: parseGroup(record.group),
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
