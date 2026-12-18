import type { TestEnvironment, TestRun, TestRunLink } from "@/lib/testEnvironmentsApi";

export interface TestQueueGroup {
  key: string;
  label: string;
  environmentId: string;
  environmentLabel: string;
  task: string | null;
  link: TestRunLink | null;
  members: TestRun[];
  running: TestRun[];
  queued: TestRun[];
  runningCount: number;
  queuedCount: number;
  /** Earliest valid `started_at` among running members, in epoch ms. */
  oldestStartMs: number | null;
  /** Best (lowest) rank among queued members. */
  firstQueuedRank: number | null;
}

export interface TestQueueSummary {
  groups: TestQueueGroup[];
  totalGroups: number;
  totalShards: number;
  runningGroupCount: number;
  waitingGroupCount: number;
  liveEnvironments: TestEnvironment[];
  staleEnvironments: TestEnvironment[];
}

type GroupKind = "group" | "task" | "link" | "label";

interface DraftGroup {
  key: string;
  kind: GroupKind;
  label: string;
  environmentId: string;
  environmentLabel: string;
  runs: TestRun[];
}

function parseTimestamp(value: string | null): number {
  if (value === null) return Number.NaN;
  return Date.parse(value);
}

function compareNumbersFiniteLast(left: number, right: number): number {
  const leftFinite = Number.isFinite(left);
  const rightFinite = Number.isFinite(right);
  if (leftFinite && rightFinite) return left - right;
  if (leftFinite) return -1;
  if (rightFinite) return 1;
  return 0;
}

function runDescriptor(environment: TestEnvironment, run: TestRun): DraftGroup {
  let kind: GroupKind;
  let value: string;
  let label: string;
  if (run.group !== null) {
    kind = "group";
    value = run.group.id;
    label = run.group.label;
  } else if (run.task !== null && run.task !== "") {
    kind = "task";
    value = run.task;
    label = run.task;
  } else if (run.link !== null) {
    kind = "link";
    value = run.link.url;
    label = run.link.label;
  } else {
    kind = "label";
    value = run.label;
    label = run.label;
  }
  return {
    key: JSON.stringify([kind, environment.id, value]),
    kind,
    label,
    environmentId: environment.id,
    environmentLabel: environment.label,
    runs: [run],
  };
}

function uniqueStrings(values: (string | null | undefined)[]): string[] {
  const unique: string[] = [];
  for (const value of values) {
    if (value && !unique.includes(value)) unique.push(value);
  }
  return unique;
}

function commonLink(members: TestRun[]): TestRunLink | null {
  const links: TestRunLink[] = [];
  for (const run of members) {
    if (run.link === null) continue;
    if (!links.some((link) => link.url === run.link?.url)) links.push(run.link);
  }
  return links.length === 1 ? links[0] : null;
}

function finalizeGroup(draft: DraftGroup): TestQueueGroup {
  const running = draft.runs
    .filter((run) => run.status === "running")
    .sort((left, right) => {
      const byStart = compareNumbersFiniteLast(
        parseTimestamp(left.started_at),
        parseTimestamp(right.started_at),
      );
      return byStart !== 0 ? byStart : left.id.localeCompare(right.id);
    });
  const queued = draft.runs
    .filter((run) => run.status === "queued")
    .sort((left, right) => {
      const byRank = compareNumbersFiniteLast(
        left.rank ?? Number.POSITIVE_INFINITY,
        right.rank ?? Number.POSITIVE_INFINITY,
      );
      return byRank !== 0 ? byRank : left.id.localeCompare(right.id);
    });
  const members = [...running, ...queued];
  const tasks = uniqueStrings(members.map((run) => run.task));
  const task = tasks[0] ?? null;
  const linkLabels = uniqueStrings(members.map((run) => run.link?.label));
  const group = members.find((run) => run.group !== null)?.group ?? null;
  let label = draft.label;
  if (group !== null) label = group.label;
  else if (draft.kind === "task" && linkLabels.length === 1) label = linkLabels[0];
  else if (draft.kind === "task" && task !== null) label = task;
  const starts = running.map((run) => parseTimestamp(run.started_at)).filter(Number.isFinite);
  const oldestStartMs = starts.length > 0 ? Math.min(...starts) : null;
  const ranks = queued
    .map((run) => run.rank)
    .filter((rank): rank is number => rank !== null && Number.isFinite(rank));
  const firstQueuedRank = ranks.length > 0 ? Math.min(...ranks) : null;
  return {
    key: draft.key,
    label,
    environmentId: draft.environmentId,
    environmentLabel: draft.environmentLabel,
    task,
    link: commonLink(members),
    members,
    running,
    queued,
    runningCount: running.length,
    queuedCount: queued.length,
    oldestStartMs,
    firstQueuedRank,
  };
}

/**
 * Collapse live test runs into one row per submission group.
 *
 * Until snapshots carry `group: {id, label}`, group by task, then by link URL,
 * then by run label. A group with any running shard sits in the running part
 * (earliest start first); groups with only queued shards follow by best rank.
 * Stale environments contribute no groups or counts.
 */
export function summarizeTestEnvironments(environments: TestEnvironment[]): TestQueueSummary {
  const drafts = new Map<string, DraftGroup>();
  const liveEnvironments: TestEnvironment[] = [];
  const staleEnvironments: TestEnvironment[] = [];
  for (const environment of environments) {
    if (environment.state === "stale") {
      staleEnvironments.push(environment);
      continue;
    }
    liveEnvironments.push(environment);
    for (const run of environment.runs) {
      const descriptor = runDescriptor(environment, run);
      const existing = drafts.get(descriptor.key);
      if (existing === undefined) {
        drafts.set(descriptor.key, descriptor);
      } else {
        existing.runs.push(run);
      }
    }
  }
  const allGroups = Array.from(drafts.values(), finalizeGroup);
  const runningGroups = allGroups
    .filter((group) => group.runningCount > 0)
    .sort((left, right) => {
      const byStart = compareNumbersFiniteLast(
        left.oldestStartMs ?? Number.NaN,
        right.oldestStartMs ?? Number.NaN,
      );
      if (byStart !== 0) return byStart;
      return left.label.localeCompare(right.label) || left.key.localeCompare(right.key);
    });
  const waitingGroups = allGroups
    .filter((group) => group.runningCount === 0)
    .sort((left, right) => {
      const byRank = compareNumbersFiniteLast(
        left.firstQueuedRank ?? Number.NaN,
        right.firstQueuedRank ?? Number.NaN,
      );
      if (byRank !== 0) return byRank;
      return left.label.localeCompare(right.label) || left.key.localeCompare(right.key);
    });
  const groups = [...runningGroups, ...waitingGroups];
  const totalShards = groups.reduce(
    (sum, group) => sum + group.runningCount + group.queuedCount,
    0,
  );
  return {
    groups,
    totalGroups: groups.length,
    totalShards,
    runningGroupCount: runningGroups.length,
    waitingGroupCount: waitingGroups.length,
    liveEnvironments,
    staleEnvironments,
  };
}
