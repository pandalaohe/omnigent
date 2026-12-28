import { readBoardJson } from "@/pages/taskBoard/taskBoardRead";
import type { JournalEntry, StepProgress } from "@/lib/sessionJournal";

export interface WorkLayout {
  block_id: string;
  title: string;
  kind: "management" | "delivery";
  steps: string[];
}

export interface WorkDetail extends WorkLayout {
  project_id: string;
  series_id: string;
  state: string;
  restricted?: boolean;
  outcome: string;
  done: number;
  total: number;
  owner_session?: string;
  owner_archived?: boolean;
  task_refs: { source_id: string; uid: string; progress: string }[];
  step_details: {
    id: string;
    name: string;
    status: string;
    status_id: string | null;
    waiting_on: string[];
    updated_at: number | null;
    completed_at?: number;
  }[];
}

export interface WorkSnapshot {
  revision: string | null;
  lineage_id?: string;
  items: WorkDetail[];
  ungrouped: WorkDetail["step_details"];
  server_time: number;
}

export async function fetchWorkBlocks(session: string): Promise<WorkSnapshot> {
  const snapshot = await readBoardJson<WorkSnapshot>(
    `/v1/sessions/${encodeURIComponent(session)}/journal/work-blocks?limit=100`,
  );
  if (
    !Array.isArray(snapshot.items) ||
    (snapshot.items.length &&
      (!Array.isArray(snapshot.ungrouped) ||
        !snapshot.items.every(
          (block) => Array.isArray(block.step_details) && Array.isArray(block.task_refs),
        )))
  )
    throw new Error("Source unavailable");
  return snapshot;
}

export function matchesWorkSnapshot(
  data: WorkSnapshot,
  plan: JournalEntry,
  progress: readonly StepProgress[],
) {
  if (data.revision !== plan.id || data.lineage_id !== plan.content.lineage_id) return false;
  const statuses = new Map(progress.map((row) => [row.step.id, row.status?.id ?? null]));
  const matches = (step: WorkDetail["step_details"][number]) =>
    statuses.get(step.id) === step.status_id;
  return (
    data.ungrouped.every(matches) && data.items.every((block) => block.step_details.every(matches))
  );
}

export function workLayout(plan: JournalEntry | null): WorkLayout[] {
  const blocks = plan?.content.work_blocks_v1;
  return Array.isArray(blocks) ? blocks : [];
}

export function currentWorkProgress(plan: JournalEntry | null, progress: StepProgress[]) {
  const since = plan?.content.work_since as Record<string, number> | undefined;
  if (!since || !Object.keys(since).length) return progress;
  const outdated = new Set(
    progress
      .filter((row) => row.status && row.status.position < since[row.step.id])
      .map((row) => row.step.id),
  );
  const done = new Set(
    progress
      .filter((row) => row.state === "done" && !outdated.has(row.step.id))
      .map((row) => row.step.id),
  );
  return progress.map((row): StepProgress => {
    const waiting = row.step.depends_on.some((id) => !done.has(id));
    if (outdated.has(row.step.id))
      return { ...row, status: null, startedAt: null, state: waiting ? "waiting" : "ready" };
    return waiting && row.state === "ready" ? { ...row, state: "waiting" } : row;
  });
}

export function groupedSteps(layout: WorkLayout[], progress: readonly StepProgress[]) {
  const remaining = new Map(progress.map((row) => [row.step.id, row]));
  const groups = layout.map((block, index) => {
    const rows: StepProgress[] = [];
    for (const id of block.steps) {
      const row = remaining.get(id);
      if (row) rows.push(row);
      remaining.delete(id);
    }
    return { block, rows, number: String(index + 1).padStart(2, "0") };
  });
  return { groups, ungrouped: [...remaining.values()] };
}

export function olderCompletion(row: StepProgress, now: number) {
  if (row.state !== "done" || !row.status) return false;
  const original = row.status.content.work_completed_at;
  const completed = typeof original === "number" ? original : row.status.created_at;
  return completed < now - 48 * 60 * 60;
}

export function boardWorkLink(session: string, lineage: string, block: string) {
  const query = new URLSearchParams({ detail: `session:${session}`, lineage, block });
  return `/task-board?${query}#tab=sessions`;
}
