// A session's journal: the plan its agent follows, step statuses and notes.
// The server pages it by position; the session stream pushes new entries.
// The UI shows a plan's steps as tasks, and falls back to the agent's own
// task list when the session has no plan.

import { authenticatedFetch } from "@/lib/identity";
import { relativeTime } from "@/lib/relativeTime";

export type JournalEntryKind =
  "status" | "note" | "dispatch" | "dispatch_result" | "plan" | "plan_status";

export type StepStatus = "started" | "queued" | "done" | "needs_input" | "failed";

const STEP_STATUSES: readonly string[] = ["started", "queued", "done", "needs_input", "failed"];

/** What a task waiting for the user says, in pink. */
export const WAITING_FOR_YOU = "Waiting for you";

/** The phase of a workflow question's prompt, which already marks its own task waiting. */
export const WORKFLOW_QUESTION_PHASE = "workflow_request_input";

/** What an agent last wrote about its work: a step's status and the few words it gave. */
export interface StatusText {
  status: StepStatus;
  text: string;
}

/**
 * The newest status text among *statuses*: the words the agent gave for the
 * status it wrote last, e.g. "Opened 2 PRs". A status without text, such as
 * `started`, doesn't count. `null` when no status has any.
 *
 * @param statuses - Status entries, e.g. each step's newest from a run's plan.
 */
export function latestStatusText(statuses: readonly JournalEntry[]): StatusText | null {
  let newest: JournalEntry | null = null;
  let found: StatusText | null = null;
  for (const entry of statuses) {
    const status = statusOf(entry);
    const text = textOf(entry)?.trim();
    if (entry.kind !== "status" || !status || !text) continue;
    if (newest === null || entry.position > newest.position) {
      newest = entry;
      found = { status, text };
    }
  }
  return found;
}

/** One plan step, as a plan entry's content lists it. */
export interface JournalPlanStep {
  id: string;
  name: string;
  goal: string | null;
  depends_on: string[];
}

/** One entry of a session's journal, as `GET /v1/sessions/{id}/journal` returns it. */
export interface JournalEntry {
  id: string;
  position: number;
  /** Epoch seconds. */
  created_at: number;
  scheduled_task_run_id: string | null;
  step: string | null;
  author: { type: "agent" | "omnigent" };
  kind: JournalEntryKind;
  content: Record<string, unknown>;
  /** The saved workflow a plan runs or was saved as, and the entries written under it; absent from older servers. */
  workflow_id?: string | null;
}

export interface LinkedSessionSummaryWire {
  id: string;
  title?: string | null;
  archived?: boolean;
  busy?: boolean;
  current_task_status?: string | null;
  pending_elicitations_count?: number;
  last_task_error?: { code?: string; message?: string } | null;
  activity_unverified?: boolean;
  host_id?: string | null;
}

export type LinkedSessionStatus =
  | "running"
  | "waiting_user"
  | "idle"
  | "failed"
  | "offline"
  | "unverified"
  | "archived"
  | "unavailable";

export interface LinkedSessionChip {
  id: string;
  label: string;
  fullLabel: string;
  status: LinkedSessionStatus;
  archived: boolean;
  waitingUser: boolean;
  available: boolean;
}

export interface LinkedSessionLive extends LinkedSessionSummaryWire {
  hostOffline?: boolean;
  sessionName?: string | null;
  tool?: string | null;
}

export interface StepWaitSummaryWire {
  kind: "user_card" | "timer" | "peer_message";
  id: string;
  active: boolean;
  elicitation_id?: string | null;
  qid?: string | null;
  fire_at?: number | null;
  durable?: boolean | null;
  position?: number | null;
  peer_session_id?: string | null;
  terminal_state?: string | null;
}

export interface JournalPage {
  object: "list";
  data: JournalEntry[];
  first_id: string | null;
  last_id: string | null;
  has_more: boolean;
  linked_sessions?: Record<string, LinkedSessionSummaryWire>;
  step_waits?: Record<string, StepWaitSummaryWire[]>;
}

export function sessionJournalKey(conversationId: string | undefined) {
  return ["session-journal", conversationId] as const;
}

/**
 * Fetch one page of the session's journal.
 *
 * @param query - e.g. `{ order: "desc", limit: "100" }`, or `{ order: "asc",
 *   after: "<entry id>" }` to catch up after a reconnect.
 */
export async function fetchJournalPage(
  conversationId: string,
  query: Record<string, string>,
): Promise<JournalPage> {
  const params = new URLSearchParams(query);
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/journal?${params}`,
  );
  if (!response.ok) {
    throw new Error(`Couldn't load the session's tasks (${response.status})`, {
      cause: response.status,
    });
  }
  return (await response.json()) as JournalPage;
}

/**
 * Where an entry sits in the session's journal, from the entry just before it: positions run
 * 0, 1, 2, … without gaps.
 *
 * @returns The entry's position, or null when the journal doesn't hold it.
 */
export async function fetchJournalEntryPosition(
  conversationId: string,
  entryId: string,
  signal?: AbortSignal,
): Promise<number | null> {
  const params = new URLSearchParams({ order: "desc", after: entryId, limit: "1" });
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/journal?${params}`,
    { signal },
  );
  if (response.status === 400 && (await response.clone().text()).includes("stale_cursor"))
    return null;
  if (!response.ok) throw new Error(`Couldn't place the journal entry (${response.status})`);
  const page = (await response.json()) as JournalPage;
  return page.data.length > 0 ? page.data[0].position + 1 : 0;
}

/** Entries in position order, without duplicates; later copies of an entry win. */
export function mergeJournalEntries(...lists: readonly JournalEntry[][]): JournalEntry[] {
  const byId = new Map<string, JournalEntry>();
  for (const list of lists) for (const entry of list) byId.set(entry.id, entry);
  return [...byId.values()].sort((a, b) => a.position - b.position);
}

export function statusOf(entry: JournalEntry): StepStatus | null {
  const status = entry.content.status;
  return typeof status === "string" && STEP_STATUSES.includes(status)
    ? (status as StepStatus)
    : null;
}

export function textOf(entry: JournalEntry): string | null {
  return typeof entry.content.text === "string" ? entry.content.text : null;
}

export function planSteps(entry: JournalEntry): JournalPlanStep[] {
  const steps = entry.content.steps;
  return Array.isArray(steps) ? (steps as JournalPlanStep[]) : [];
}

/** A plan's name, its goal in a few words, e.g. "Cut GET /orders p95 by 20%". */
export function planName(entry: JournalEntry | null): string | null {
  const name = entry?.content.name;
  return typeof name === "string" && name.trim() ? name : null;
}

/** The workflow description a planning chat proposed with this plan, or null. */
export function planDescription(entry: JournalEntry): string | null {
  const description = entry.content.description;
  return typeof description === "string" && description.trim() ? description : null;
}

/** Whether *entry* is an explicit clear revision that leaves no active plan. */
export function isClearedPlan(entry: JournalEntry | null): boolean {
  return entry?.kind === "plan" && entry.content.cleared === true;
}

/** The label a step's status shows. A started step runs only while the session works. */
export function stepStatusLabel(
  status: StepStatus,
  createdAtSeconds: number,
  sessionWorking: boolean,
  nowMs: number = Date.now(),
): string {
  if (status === "started") {
    if (sessionWorking) return "In progress";
    const ago = relativeTime(createdAtSeconds * 1000, nowMs);
    return ago === "now" ? "Started just now" : `Started ${ago} ago`;
  }
  return { queued: "Queued", done: "Completed", needs_input: WAITING_FOR_YOU, failed: "Failed" }[
    status
  ];
}

/** Whether *entry* is the session's first plan, which the agent writes when it starts a workflow. */
export function isFirstPlan(entry: JournalEntry): boolean {
  return entry.kind === "plan" && entry.content.version === 1;
}

/** The newest plan among the entries, which are in position order. */
export function currentPlan(entries: readonly JournalEntry[]): JournalEntry | null {
  return entries.findLast((entry) => entry.kind === "plan") ?? null;
}

/** The current graph's revision, preserved across saves that only change plan metadata. */
export function planGraphRevision(entries: readonly JournalEntry[]): string | number | undefined {
  const plan = currentPlan(entries);
  if (!plan) return undefined;
  const recorded = plan.content.graph_revision;
  if (typeof recorded === "string" || typeof recorded === "number") return recorded;
  const graphKey = (entry: JournalEntry) => {
    const graph = planSteps(entry).map((step) => [step.id, [...step.depends_on].sort()] as const);
    graph.sort(([left], [right]) => left.localeCompare(right));
    return JSON.stringify(graph);
  };
  const key = graphKey(plan);
  let position = plan.position;
  let previousPosition = plan.position;
  for (let index = entries.indexOf(plan) - 1; index >= 0; index -= 1) {
    const entry = entries[index];
    if (entry.position !== previousPosition - 1) break;
    previousPosition = entry.position;
    if (entry.kind === "plan_status") break;
    if (entry.kind !== "plan") continue;
    if (graphKey(entry) !== key) break;
    position = entry.position;
  }
  return position;
}

/** Entries belonging to the current run (after the latest run boundary or cleared plan). */
export function currentRunEntries(entries: readonly JournalEntry[]): JournalEntry[] {
  const boundary = entries.findLastIndex(
    (entry) => entry.kind === "plan_status" || isClearedPlan(entry),
  );
  return boundary < 0 ? [...entries] : entries.slice(boundary + 1);
}

/**
 * The saved workflow the current plan came from. Only the plan that starts a
 * run names it, so a replan that keeps one of that plan's steps came from it
 * too; a plan that shares none, such as one that replaced it, didn't.
 */
export function planWorkflowId(entries: readonly JournalEntry[]): string | null {
  const invocation = currentRunEntries(entries);
  const plan = currentPlan(invocation);
  if (!plan) return null;
  if (plan.workflow_id) return plan.workflow_id;
  const start = invocation.findLast((entry) => entry.kind === "plan" && entry.workflow_id);
  if (!start?.workflow_id) return null;
  const startStepIds = new Set(planSteps(start).map((step) => step.id));
  return planSteps(plan).some((step) => startStepIds.has(step.id)) ? start.workflow_id : null;
}

/**
 * Where a step stands. A started step is running only while the session
 * works; a step with no status is ready once every step it depends on is done.
 * A step waits for the user (`needs_input`) when it says so, or while it runs
 * with a question or permission prompt waiting for an answer.
 */
export type StepState =
  "waiting" | "ready" | "running" | "stopped" | "queued" | "needs_input" | "done" | "failed";

/** What a task, a plan step or an item of the agent's own task list, holds. */
export interface StepProgress {
  step: JournalPlanStep;
  state: StepState;
  /** The step's newest status; null until it has one. */
  status: JournalEntry | null;
  /** When the step's current attempt first started, in epoch seconds, if it wrote a start. */
  startedAt: number | null;
  /** True for an item of the agent's own task list, which has no history. */
  native: boolean;
  /** What the agent says it's doing while an item of its own list is in progress. */
  activeForm: string | null;
  /** Linked child/peer sessions resolved for this step in the current run. */
  linkedSessions?: LinkedSessionChip[];
  /** Present when ``needs_input`` was derived from a linked waiting child session. */
  derivedChildWait?: { sessionId: string; label: string } | null;
  /** Present when ``needs_input`` was derived from an active ``ask_user_async`` card. */
  derivedUserCardWait?: { elicitationId: string; qid: string | null } | null;
  /** Clickable peer session chips derived from ``peer_message`` waits. */
  peerWaitChips?: LinkedSessionChip[];
  /** Derived status reason on a mother plan when not directly repeating status.text. */
  derivedReason?: string | null;
}

/** Browser-local 24-hour ``HH:MM`` clock label for an epoch-seconds timestamp. */
export function formatLocalHourMinute(epochSeconds: number): string {
  const date = new Date(epochSeconds * 1000);
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}

const NON_DURABLE_TIMER_GRACE_S = 30;

const LINKED_SESSIONS_MAX = 16;

function shortSessionId(id: string): string {
  if (id.startsWith("conv_") && id.length > 11) return id.slice(0, 11);
  return id.length > 8 ? id.slice(0, 8) : id;
}

/** Keep the unfiltered journal for history while projecting only current inputs. */
export function currentStepEntries(entries: readonly JournalEntry[]): JournalEntry[] {
  const run = currentRunEntries(entries);
  const since = currentPlan(run)?.content.work_since as Record<string, number> | undefined;
  if (!since) return run;
  return run.filter(
    (entry) =>
      !entry.step || !Object.hasOwn(since, entry.step) || entry.position >= since[entry.step],
  );
}

/**
 * Resolve each step's active linked session IDs in the current run.
 *
 * ``dispatch`` entries append unique session IDs in order; a ``status`` entry
 * that includes ``linked_sessions`` replaces the step's list (``[]`` clears);
 * a ``status`` entry omitting ``linked_sessions`` leaves active links intact.
 */
export function resolveStepLinks(entries: readonly JournalEntry[]): Map<string, string[]> {
  const links = new Map<string, string[]>();
  const redactedSteps = new Set<string>();
  for (const entry of currentStepEntries(entries)) {
    if (!entry.step) continue;
    if (entry.kind === "dispatch") {
      const waitKind = entry.content.wait_kind;
      if (typeof waitKind === "string" && waitKind !== "session") continue;
      if (entry.content.redacted === true) {
        redactedSteps.add(entry.step);
        continue;
      }
      const sid = entry.content.session_id;
      if (typeof sid !== "string" || !sid.trim()) continue;
      const list = links.get(entry.step) ?? [];
      if (!list.includes(sid) && list.length < LINKED_SESSIONS_MAX) {
        links.set(entry.step, [...list, sid]);
      }
    } else if (entry.kind === "status" && Array.isArray(entry.content.linked_sessions)) {
      const next: string[] = [];
      for (const raw of entry.content.linked_sessions) {
        if (typeof raw === "string" && raw.trim() && !next.includes(raw)) {
          next.push(raw);
          if (next.length >= LINKED_SESSIONS_MAX) break;
        }
      }
      if (typeof entry.content.redacted_links === "number" && entry.content.redacted_links > 0) {
        redactedSteps.add(entry.step);
      } else {
        redactedSteps.delete(entry.step);
      }
      links.set(entry.step, next);
    }
  }
  for (const step of redactedSteps) {
    const list = links.get(step) ?? [];
    links.set(step, [...list, "redacted:hidden"]);
  }
  return links;
}

/** Whether any step in the current run has linked session references. */
export function hasAnyStepLink(entries: readonly JournalEntry[]): boolean {
  for (const list of resolveStepLinks(entries).values()) {
    if (list.length > 0) return true;
  }
  return false;
}

/** Classify a linked session ID using live child/peer/journal summary metadata. */
export function classifyLinkedSession(
  id: string,
  live: LinkedSessionLive | undefined,
): LinkedSessionChip {
  const isRedacted = id.startsWith("redacted:");
  const fallback = isRedacted ? "—" : shortSessionId(id);
  if (!live) {
    return {
      id,
      label: fallback,
      fullLabel: "Linked session unavailable",
      status: "unavailable",
      archived: false,
      waitingUser: false,
      available: false,
    };
  }
  const rawTitle = live.title?.trim() || null;
  const sessionName = live.sessionName?.trim() || null;
  const label = sessionName || rawTitle || fallback;
  const fullLabel =
    rawTitle && rawTitle !== id ? `${rawTitle} (${id})` : label !== id ? `${label} (${id})` : id;
  let status: LinkedSessionStatus = "idle";
  const archived = live.archived === true;
  const waitingUser = !archived && (live.pending_elicitations_count ?? 0) > 0;
  if (archived) status = "archived";
  else if (waitingUser) status = "waiting_user";
  else if (live.activity_unverified) status = "unverified";
  else if (live.hostOffline) status = "offline";
  else if (live.busy || live.current_task_status === "launching") status = "running";
  else if (live.last_task_error || live.current_task_status === "failed") status = "failed";
  return {
    id,
    label,
    fullLabel,
    status,
    archived,
    waitingUser,
    available: true,
  };
}

/**
 * The first start of the attempt that wrote a step's newest status, if it
 * wrote one. Only done or failed ends an attempt, as for {@link isRestart}, so
 * a start the agent restates or resumes after waiting keeps the attempt's time.
 */
function attemptStart(statuses: readonly JournalEntry[]): JournalEntry | null {
  let first: JournalEntry | null = null;
  for (let index = statuses.length - 1; index >= 0; index -= 1) {
    const status = statusOf(statuses[index]);
    // An earlier attempt finished here, so the newest one began after it.
    if (index < statuses.length - 1 && (status === "done" || status === "failed")) break;
    if (status === "started") first = statuses[index];
  }
  return first;
}

/**
 * Whether a status restarts its step: a start after the step was done or
 * failed. A start after waiting, a block, a queued pause or an earlier start
 * resumes it.
 */
export function isRestart(entry: JournalEntry, earlier: readonly JournalEntry[]): boolean {
  if (statusOf(entry) !== "started") return false;
  // A queued pause between a terminal status and a retry stays part of the retry check.
  const previous = earlier.findLast((other) => {
    if (other.step !== entry.step) return false;
    const status = statusOf(other);
    return status !== null && status !== "queued";
  });
  const status = previous ? statusOf(previous) : null;
  return status === "done" || status === "failed";
}

export interface StepProgressOptions {
  /** Render using mother-plan 5-state derivation (no ready / waiting / stopped). */
  motherPlan?: boolean;
  /** Whether the session's own loop is busy, isolated from sibling children. */
  selfWorking?: boolean;
  /** Live + journal-hydrated summaries keyed by session ID. */
  linkedSessions?: ReadonlyMap<string, LinkedSessionLive>;
  /** Server-projected current-run automatic wait summaries keyed by step ID. */
  stepWaits?: Readonly<Record<string, readonly StepWaitSummaryWire[]>>;
  /** Elicitation IDs already answered in live client state for zero-reload clearing. */
  respondedElicitationIds?: ReadonlySet<string>;
  /** Current epoch seconds used to bound expired non-durable timer waits. */
  nowSeconds?: number;
}

/**
 * Where each step stands, in the given order.
 *
 * @param entries - Loaded entries in position order.
 * @param sessionWorking - Whether the session is working now.
 * @param awaitingUser - Whether a question or permission prompt waits for the user.
 * @param options - Mother-plan & linked-session options.
 */
export function stepProgress(
  steps: readonly JournalPlanStep[],
  entries: readonly JournalEntry[],
  sessionWorking: boolean,
  awaitingUser = false,
  options?: StepProgressOptions,
): StepProgress[] {
  const motherPlan = options?.motherPlan ?? false;
  const selfWorking = options?.selfWorking ?? sessionWorking;
  const linkedMap = options?.linkedSessions;
  const stepWaits = options?.stepWaits;
  const respondedIds = options?.respondedElicitationIds;
  const nowSeconds = options?.nowSeconds ?? Math.floor(Date.now() / 1000);
  const isWorkflowPlan = planWorkflowId(entries) !== null;
  const stepLinks = resolveStepLinks(entries);
  const since = currentPlan(entries)?.content.work_since as Record<string, number> | undefined;
  const statuses = new Map<string, JournalEntry[]>();
  for (const entry of currentStepEntries(entries)) {
    if (!entry.step || entry.kind !== "status" || !statusOf(entry)) continue;
    const list = statuses.get(entry.step);
    if (list) list.push(entry);
    else statuses.set(entry.step, [entry]);
  }
  const progress: StepProgress[] = steps.map((step) => {
    const history = statuses.get(step.id) ?? [];
    const status = history.at(-1) ?? null;
    const label = status ? statusOf(status) : null;
    const rawText = status ? textOf(status) : null;
    const linkIds = stepLinks.get(step.id) ?? [];
    const chips = linkIds.map((id) => classifyLinkedSession(id, linkedMap?.get(id)));

    const projected =
      !isWorkflowPlan && stepWaits && Object.hasOwn(stepWaits, step.id)
        ? (stepWaits[step.id] ?? [])
        : [];
    const rawWaits =
      since && Object.hasOwn(since, step.id)
        ? projected.filter((wait) => (wait.position ?? -1) >= since[step.id])
        : projected;
    const activeCard =
      rawWaits.find(
        (wait) =>
          wait.kind === "user_card" &&
          wait.active &&
          !(wait.elicitation_id && respondedIds?.has(wait.elicitation_id)),
      ) ?? null;
    const activeTimer =
      rawWaits
        .filter(
          (wait) =>
            wait.kind === "timer" &&
            wait.active &&
            typeof wait.fire_at === "number" &&
            (wait.durable !== false || nowSeconds <= wait.fire_at + NON_DURABLE_TIMER_GRACE_S),
        )
        .sort((left, right) => (left.fire_at ?? 0) - (right.fire_at ?? 0))[0] ?? null;
    const activePeers = rawWaits.filter((wait) => wait.kind === "peer_message" && wait.active);
    const latestPeer = rawWaits.findLast((wait) => wait.kind === "peer_message") ?? null;
    const terminalPeer =
      latestPeer &&
      !latestPeer.active &&
      typeof latestPeer.terminal_state === "string" &&
      latestPeer.terminal_state.length > 0 &&
      !(
        status !== null &&
        typeof latestPeer.position === "number" &&
        status.position > latestPeer.position
      )
        ? latestPeer
        : null;
    const peerChipFor = (wait: StepWaitSummaryWire): LinkedSessionChip =>
      wait.peer_session_id
        ? classifyLinkedSession(wait.peer_session_id, linkedMap?.get(wait.peer_session_id))
        : classifyLinkedSession("redacted:peer", undefined);
    const peerChipMap = new Map<string, LinkedSessionChip>();
    for (const wait of activePeers) {
      const chip = peerChipFor(wait);
      if (!peerChipMap.has(chip.id)) peerChipMap.set(chip.id, chip);
    }
    if (activePeers.length === 0 && terminalPeer && (label === null || label === "queued")) {
      const chip = peerChipFor(terminalPeer);
      if (!peerChipMap.has(chip.id)) peerChipMap.set(chip.id, chip);
    }
    const peerWaitChips = [...peerChipMap.values()];
    const waitingChild = motherPlan
      ? chips.find((chip) => !chip.archived && chip.status === "waiting_user")
      : undefined;

    const applyActiveWait = (): Pick<
      StepProgress,
      "state" | "derivedUserCardWait" | "derivedChildWait" | "derivedReason"
    > | null => {
      if (label === "done" || label === "failed" || isWorkflowPlan) {
        return null;
      }
      if (activeCard && activeCard.elicitation_id) {
        const qid = typeof activeCard.qid === "string" && activeCard.qid ? activeCard.qid : null;
        return {
          state: "needs_input",
          derivedUserCardWait: { elicitationId: activeCard.elicitation_id, qid },
          derivedReason: qid ? `Answer card #${qid}` : "Answer card",
        };
      }
      if (label === "needs_input") return null;
      if (waitingChild) {
        return {
          state: "needs_input",
          derivedChildWait: { sessionId: waitingChild.id, label: waitingChild.label },
          derivedReason: "Waiting on linked session",
        };
      }
      if (activeTimer && typeof activeTimer.fire_at === "number") {
        return {
          state: "queued",
          derivedReason: `Queued until ${formatLocalHourMinute(activeTimer.fire_at)}`,
        };
      }
      if (activePeers.length > 0) {
        const firstChip = peerChipFor(activePeers[0]);
        return {
          state: "queued",
          derivedReason: `Waiting for ${firstChip.label} reply`,
        };
      }
      if (terminalPeer && (label === null || label === "queued")) {
        const failedChip = peerChipFor(terminalPeer);
        return {
          state: "queued",
          derivedReason: `Peer reply failed: ${terminalPeer.terminal_state} (${failedChip.label})`,
        };
      }
      return null;
    };

    const waitOverride = applyActiveWait();
    if (!motherPlan) {
      let state: StepState = "waiting";
      if (waitOverride) {
        state = waitOverride.state;
      } else if (label === "started") {
        state = awaitingUser ? "needs_input" : sessionWorking ? "running" : "stopped";
      } else if (label) {
        state = label;
      }
      return {
        step,
        state,
        status,
        startedAt: attemptStart(history)?.created_at ?? null,
        native: false,
        activeForm: null,
        ...(chips.length > 0 ? { linkedSessions: chips } : {}),
        ...(peerWaitChips.length > 0 ? { peerWaitChips } : {}),
        ...(waitOverride?.derivedUserCardWait
          ? { derivedUserCardWait: waitOverride.derivedUserCardWait }
          : {}),
        ...(waitOverride?.derivedReason ? { derivedReason: waitOverride.derivedReason } : {}),
      };
    }

    let state: StepState;
    let derivedChildWait: { sessionId: string; label: string } | null = null;
    let derivedUserCardWait: { elicitationId: string; qid: string | null } | null = null;
    let derivedReason: string | null = null;

    if (label === "done" || label === "failed") {
      state = label;
    } else if (waitOverride) {
      state = waitOverride.state;
      derivedChildWait = waitOverride.derivedChildWait ?? null;
      derivedUserCardWait = waitOverride.derivedUserCardWait ?? null;
      derivedReason = waitOverride.derivedReason ?? null;
    } else if (label === "needs_input") {
      state = "needs_input";
    } else if (chips.length > 0) {
      if (chips.some((chip) => !chip.archived && chip.status === "running")) {
        state = "running";
      } else if (chips.every((chip) => chip.available && chip.archived)) {
        state = "queued";
        if (!(label === "queued" && rawText)) derivedReason = "Linked session archived";
      } else if (chips.every((chip) => !chip.available || chip.archived)) {
        if (label === "started") {
          state = "running";
          if (!rawText) derivedReason = "Linked session unavailable";
        } else {
          state = "queued";
          if (!(label === "queued" && rawText)) derivedReason = "Linked session unavailable";
        }
      } else if (label === "started") {
        state = "running";
        if (!rawText) derivedReason = "Linked session idle, awaiting parent";
      } else if (label === "queued") {
        state = "queued";
        if (!rawText) derivedReason = "Waiting for a session";
      } else {
        state = "running";
        derivedReason = "Linked session idle, awaiting parent";
      }
    } else if (label === "queued") {
      state = "queued";
      if (!rawText) derivedReason = "Waiting for a session";
    } else if (label === "started") {
      if (awaitingUser) {
        state = "needs_input";
      } else if (selfWorking) {
        state = "running";
      } else {
        state = "queued";
        if (!rawText) derivedReason = "Waiting to continue";
      }
    } else {
      state = "queued";
    }

    return {
      step,
      state,
      status,
      startedAt: attemptStart(history)?.created_at ?? null,
      native: false,
      activeForm: null,
      ...(chips.length > 0 ? { linkedSessions: chips } : {}),
      ...(peerWaitChips.length > 0 ? { peerWaitChips } : {}),
      ...(derivedChildWait ? { derivedChildWait } : {}),
      ...(derivedUserCardWait ? { derivedUserCardWait } : {}),
      ...(derivedReason ? { derivedReason } : {}),
    };
  });
  if (!motherPlan) {
    const done = new Set(
      progress.filter((item) => item.state === "done").map((item) => item.step.id),
    );
    for (const item of progress) {
      if (item.state === "waiting" && item.step.depends_on.every((id) => done.has(id))) {
        item.state = "ready";
      }
    }
  } else {
    const byId = new Map(progress.map((item) => [item.step.id, item]));
    const joinNames = (names: readonly string[]) =>
      names.length < 2 ? (names[0] ?? "") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
    for (const item of progress) {
      if (
        !item.status &&
        !(item.linkedSessions && item.linkedSessions.length > 0) &&
        !item.derivedUserCardWait &&
        !item.derivedReason
      ) {
        const failedNames: string[] = [];
        const pendingNames: string[] = [];
        for (const depId of item.step.depends_on) {
          const dep = byId.get(depId);
          if (dep?.state === "failed") failedNames.push(dep.step.name);
          else if (dep && dep.state !== "done") pendingNames.push(dep.step.name);
        }
        if (failedNames.length > 0) {
          item.derivedReason = `Waiting · ${joinNames(failedNames)} failed`;
        } else if (pendingNames.length > 0) {
          item.derivedReason = `Waiting for ${joinNames(pendingNames)} to finish`;
        } else {
          item.derivedReason = "Waiting for a session";
        }
      }
    }
  }
  return progress;
}

function recordMin(map: Map<string, number>, key: string, value: number): void {
  const existing = map.get(key);
  if (existing === undefined || value < existing) {
    map.set(key, value);
  }
}

/**
 * Order task rows linearly by a single effective timestamp per step for the
 * current run without altering live attempt timing (`startedAt`):
 *
 * 1. Earliest `started` status entry for the step in the current scheduled
 *    occurrence (never later completion, update, or retry).
 * 2. Otherwise, earliest non-plan step entry in the current scheduled
 *    occurrence (for example `queued`, `dispatch`, `done`, `failed`, or `note`).
 * 3. Otherwise, earliest plan entry that includes the step in this run.
 * 4. Otherwise, genuinely missing (`null`, never fabricated).
 *
 * All rows with an effective timestamp sort ascending across all entry types;
 * cross-type ties keep original `progress` order, and missing timestamps sort
 * last in original order.
 */
export function sortProgressChronologically(
  progress: readonly StepProgress[],
  entries: readonly JournalEntry[],
): StepProgress[] {
  const firstStartedAt = new Map<string, number>();
  const earliestStepEntryAt = new Map<string, number>();
  const firstPlanInclusionAt = new Map<string, number>();
  const runEntries = currentRunEntries(entries);
  const activeRunId = runEntries.at(-1)?.scheduled_task_run_id ?? null;

  let occurrenceStart = 0;
  for (let index = runEntries.length - 1; index >= 0; index -= 1) {
    const entry = runEntries[index];
    if (entry.kind === "plan") continue;
    if ((entry.scheduled_task_run_id ?? null) !== activeRunId) {
      occurrenceStart = index + 1;
      break;
    }
  }

  for (let index = 0; index < runEntries.length; index += 1) {
    const entry = runEntries[index];
    if (entry.kind === "plan") {
      for (const step of planSteps(entry)) {
        recordMin(firstPlanInclusionAt, step.id, entry.created_at);
      }
      continue;
    }
    if (index < occurrenceStart || !entry.step || entry.kind === "plan_status") continue;
    recordMin(earliestStepEntryAt, entry.step, entry.created_at);
    if (entry.kind === "status" && statusOf(entry) === "started") {
      recordMin(firstStartedAt, entry.step, entry.created_at);
    }
  }

  return progress
    .map((item, index) => {
      const id = item.step.id;
      const time =
        firstStartedAt.get(id) ??
        earliestStepEntryAt.get(id) ??
        firstPlanInclusionAt.get(id) ??
        null;
      return { item, time, index };
    })
    .sort((left, right) => {
      if (left.time === null && right.time === null) return left.index - right.index;
      if (left.time === null) return 1;
      if (right.time === null) return -1;
      return left.time - right.time || left.index - right.index;
    })
    .map((entry) => entry.item);
}

/** Rolling visibility window for completed rows in grouped view (48 hours). */
export const COMPLETED_WINDOW_SECONDS = 48 * 60 * 60;
export const COMPLETED_WINDOW_MS = COMPLETED_WINDOW_SECONDS * 1000;

function isValidEpochSeconds(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function isCarriedEntry(entry: JournalEntry): boolean {
  return entry.content.carried_from != null && typeof entry.content.carried_from === "object";
}

/**
 * Resolve each completed non-native step's reliable original completion time
 * (epoch seconds) in the current run.
 *
 * Walks backwards through contiguous trailing `done` entries so post-completion
 * edits/relinks preserve the original completion time while any non-`done` status
 * (reopen/redo) restarts the clock. Entries copied across session handover
 * (`carried_from`) or lacking a valid timestamp are omitted (unknown stays visible).
 * When `hasOlder` is true, traversal stops at unloaded position gaps.
 */
export function reliableCompletedAtMap(
  progress: readonly StepProgress[],
  entries: readonly JournalEntry[],
  hasOlder = false,
): Map<string, number> {
  const runEntries = currentRunEntries(entries);
  const statusesByStep = new Map<string, { entry: JournalEntry; runIndex: number }[]>();
  for (let runIndex = 0; runIndex < runEntries.length; runIndex += 1) {
    const entry = runEntries[runIndex]!;
    if (!entry.step || entry.kind !== "status" || statusOf(entry) === null) continue;
    const list = statusesByStep.get(entry.step);
    if (list) list.push({ entry, runIndex });
    else statusesByStep.set(entry.step, [{ entry, runIndex }]);
  }

  const completedAt = new Map<string, number>();
  for (const item of progress) {
    if (item.state !== "done" || item.native || !item.status || statusOf(item.status) !== "done") {
      continue;
    }
    const history = statusesByStep.get(item.step.id);
    if (!history || history.length === 0) continue;
    let streakFirst = history[history.length - 1]!;
    if (statusOf(streakFirst.entry) !== "done") continue;
    for (let index = history.length - 2; index >= 0; index -= 1) {
      const candidate = history[index]!;
      if (statusOf(candidate.entry) !== "done") break;
      if (
        (candidate.entry.scheduled_task_run_id ?? null) !==
        (streakFirst.entry.scheduled_task_run_id ?? null)
      ) {
        break;
      }
      if (
        hasOlder &&
        streakFirst.entry.position - candidate.entry.position !==
          streakFirst.runIndex - candidate.runIndex
      ) {
        break;
      }
      streakFirst = candidate;
    }
    if (isCarriedEntry(streakFirst.entry)) continue;
    if (!isValidEpochSeconds(streakFirst.entry.created_at)) continue;
    completedAt.set(item.step.id, streakFirst.entry.created_at);
  }
  return completedAt;
}

export interface CompletedWindowPartition {
  visibleCompleted: StepProgress[];
  hiddenCompleted: StepProgress[];
  hiddenCompletedIds: ReadonlySet<string>;
  /** First epoch ms at which a visible known-time completed step becomes strictly older than windowMs, or null. */
  nextExpiryAtMs: number | null;
}

/**
 * Partition grouped completed rows against a rolling window: strictly older
 * (`nowMs - completedAtMs > windowMs`) hides; exact boundary and unknown timestamps stay visible.
 */
export function partitionCompletedByWindow(
  completed: readonly StepProgress[],
  completedAtByStep: ReadonlyMap<string, number>,
  nowMs: number,
  windowMs = COMPLETED_WINDOW_MS,
): CompletedWindowPartition {
  const visibleCompleted: StepProgress[] = [];
  const hiddenCompleted: StepProgress[] = [];
  const hiddenCompletedIds = new Set<string>();
  let nextExpiryAtMs: number | null = null;
  for (const item of completed) {
    const completedAt = completedAtByStep.get(item.step.id);
    if (completedAt === undefined) {
      visibleCompleted.push(item);
      continue;
    }
    const completedAtMs = completedAt * 1000;
    if (nowMs - completedAtMs > windowMs) {
      hiddenCompleted.push(item);
      hiddenCompletedIds.add(item.step.id);
      continue;
    }
    visibleCompleted.push(item);
    const expiryAtMs = completedAtMs + windowMs + 1;
    if (nextExpiryAtMs === null || expiryAtMs < nextExpiryAtMs) {
      nextExpiryAtMs = expiryAtMs;
    }
  }
  return { visibleCompleted, hiddenCompleted, hiddenCompletedIds, nextExpiryAtMs };
}

/** Whether older journal pages are still needed to hold the current run without position gaps. */
export function hasIncompleteCurrentRunHistory(
  entries: readonly JournalEntry[],
  hasOlder: boolean,
): boolean {
  if (!hasOlder || entries.length === 0) return false;
  const newest = entries.at(-1)!;
  const boundaryIndex = entries.findLastIndex(
    (entry) => entry.kind === "plan_status" || isClearedPlan(entry),
  );
  if (boundaryIndex >= 0) {
    const boundary = entries[boundaryIndex];
    return entries.length - boundaryIndex < newest.position - boundary.position + 1;
  }
  return entries[0].position > 0 || entries.length < newest.position + 1;
}

/** The steps to show when the agent wrote statuses or dispatches without a plan. */
export function stepsWithoutPlan(entries: readonly JournalEntry[]): JournalPlanStep[] {
  const ids = new Set<string>();
  for (const entry of currentRunEntries(entries)) {
    if ((entry.kind === "status" || entry.kind === "dispatch") && entry.step) ids.add(entry.step);
  }
  return [...ids].map((id) => ({ id, name: id, goal: null, depends_on: [] }));
}

/**
 * The tasks that can't start because a task they wait on failed, directly or
 * through tasks that haven't started either: each one's failed tasks by ID,
 * nearest first. A failed task that runs again clears them.
 */
export function failedUpstream(
  progress: readonly StepProgress[],
): ReadonlyMap<string, readonly string[]> {
  const byId = new Map(progress.map((item) => [item.step.id, item]));
  const blocked = new Map<string, string[]>();
  for (const item of progress) {
    if (item.state !== "waiting") continue;
    const failed: string[] = [];
    const seen = new Set<string>();
    const pending = [...item.step.depends_on];
    for (let id = pending.shift(); id !== undefined; id = pending.shift()) {
      if (seen.has(id)) continue;
      seen.add(id);
      const upstream = byId.get(id);
      if (upstream?.state === "failed") failed.push(id);
      // A task that hasn't started passes on whatever keeps it from starting.
      else if (upstream?.state === "waiting") pending.push(...upstream.step.depends_on);
    }
    if (failed.length > 0) blocked.set(item.step.id, failed);
  }
  return blocked;
}

/** How many steps are in each state. */
export function planTally(progress: readonly StepProgress[]): Record<StepState, number> {
  const tally: Record<StepState, number> = {
    waiting: 0,
    ready: 0,
    running: 0,
    stopped: 0,
    queued: 0,
    needs_input: 0,
    done: 0,
    failed: 0,
  };
  for (const item of progress) tally[item.state] += 1;
  return tally;
}

/** Completed final steps supersede older statuses; newer plans or statuses can add unfinished work. */
export function isPlanComplete(
  progress: readonly StepProgress[],
  planRevision?: string | number,
): boolean {
  const dependencies = new Set(progress.flatMap((item) => item.step.depends_on));
  const finalSteps = progress.filter((item) => !dependencies.has(item.step.id));
  const byId = new Map(progress.map((item) => [item.step.id, item]));
  return (
    finalSteps.length > 0 &&
    finalSteps.every((finalStep) => {
      if (finalStep.state !== "done") return false;
      const finalStatus = finalStep.status;
      const graphChangedAfterCompletion =
        finalStatus !== null &&
        (typeof planRevision === "number"
          ? planRevision > finalStatus.position
          : planRevision !== undefined && planRevision !== finalStatus.content.graph_revision);
      const pending = [...finalStep.step.depends_on];
      const seen = new Set<string>();
      for (let id = pending.pop(); id !== undefined; id = pending.pop()) {
        if (seen.has(id)) continue;
        seen.add(id);
        const upstream = byId.get(id);
        if (!upstream) continue;
        if (
          upstream.state !== "done" &&
          (graphChangedAfterCompletion ||
            (upstream.status && finalStatus && upstream.status.position > finalStatus.position))
        )
          return false;
        pending.push(...upstream.step.depends_on);
      }
      return true;
    })
  );
}

/** How many tasks are finished: done or failed, since a failed task's work is over too. */
export function finishedTaskCount(progress: readonly StepProgress[]): number {
  return progress.filter((item) => item.state === "done" || item.state === "failed").length;
}

/** One item of the agent's own task list, as its harness reports it (e.g. Claude's tasks). */
export interface NativeTask {
  /** The harness's own ID for the task (Claude's task IDs); absent for Codex's plan. */
  id?: string;
  content: string;
  status: "pending" | "in_progress" | "completed";
  activeForm: string;
}

/**
 * Where each item of the agent's own task list stands. An item in progress is
 * running only while the session works; items have no dependencies or history.
 */
export function nativeTaskProgress(
  tasks: readonly NativeTask[],
  sessionWorking: boolean,
  awaitingUser = false,
): StepProgress[] {
  return tasks.map((task, index) => {
    let state: StepState = "waiting";
    if (task.status === "completed") state = "done";
    else if (task.status === "in_progress") {
      state = awaitingUser ? "needs_input" : sessionWorking ? "running" : "stopped";
    }
    return {
      step: { id: task.id ?? `task-${index + 1}`, name: task.content, goal: null, depends_on: [] },
      state,
      status: null,
      startedAt: null,
      native: true,
      activeForm:
        task.status === "in_progress" && task.activeForm && task.activeForm !== task.content
          ? task.activeForm
          : null,
    };
  });
}

/** A session's tasks: its plan's steps when it has a plan, otherwise the agent's own list. */
export interface SessionTaskList {
  /** The plan the tasks come from; null for the agent's own list. */
  plan: JournalEntry | null;
  progress: StepProgress[];
  /** True when the tasks are the agent's own list. */
  native: boolean;
  /** True when rendered under mother-plan 5-state semantics. */
  motherPlan?: boolean;
}

/**
 * The tasks to show for a session. A plan, or statuses written without one,
 * win over the agent's own list, so a workflow never shows two lists.
 *
 * @param entries - Loaded journal entries in position order.
 * @param nativeTasks - The agent's own task list.
 */
export function sessionTaskList(
  entries: readonly JournalEntry[],
  nativeTasks: readonly NativeTask[],
  sessionWorking: boolean,
  awaitingUser = false,
  options?: StepProgressOptions,
): SessionTaskList {
  const motherPlan = options?.motherPlan ?? false;
  const plan = currentPlan(entries);
  if (plan && isClearedPlan(plan)) {
    const afterClear = entries.filter((entry) => entry.position > plan.position);
    const steps = stepsWithoutPlan(afterClear);
    if (steps.length > 0) {
      const progress = stepProgress(steps, afterClear, sessionWorking, awaitingUser, options);
      return { plan: null, progress, native: false, ...(motherPlan ? { motherPlan } : {}) };
    }
    if (nativeTasks.length > 0) {
      const progress = nativeTaskProgress(nativeTasks, sessionWorking, awaitingUser);
      return { plan: null, progress, native: true };
    }
    return { plan: null, progress: [], native: false, ...(motherPlan ? { motherPlan } : {}) };
  }
  const steps = plan ? planSteps(plan) : stepsWithoutPlan(entries);
  if (steps.length > 0) {
    const progress = stepProgress(steps, entries, sessionWorking, awaitingUser, options);
    return { plan, progress, native: false, ...(motherPlan ? { motherPlan } : {}) };
  }
  const progress = nativeTaskProgress(nativeTasks, sessionWorking, awaitingUser);
  return { plan: null, progress, native: true };
}

/** Why an idle list isn't moving: see {@link pausedLabel}. */
export type PausedLabel = "Paused" | "Run ended";

/**
 * What an idle list says when it has tasks the agent could run and none waits
 * for the user, so it never looks about to run: "Run ended" when an automation
 * run wrote the newest entry, else "Paused". Null while the session works or on
 * mother plans (which never show Paused).
 */
export function pausedLabel(
  progress: readonly StepProgress[],
  entries: readonly JournalEntry[],
  sessionWorking: boolean,
  planRevision = planGraphRevision(entries),
  motherPlan = false,
): PausedLabel | null {
  if (
    motherPlan ||
    sessionWorking ||
    (planRevision !== undefined && isPlanComplete(progress, planRevision)) ||
    progress.some((item) => item.state === "needs_input")
  )
    return null;
  const runnable = progress.some(
    (item) =>
      item.state === "ready" ||
      item.state === "stopped" ||
      (item.native && item.state === "waiting"),
  );
  if (!runnable) return null;
  return entries.at(-1)?.scheduled_task_run_id ? "Run ended" : "Paused";
}

/** The state the chat's one-line preview leads with, for its shared state glyph. */
export function taskPreviewLead(
  progress: readonly StepProgress[],
  planRevision?: string | number,
): { state: StepState; blocked: boolean } | null {
  if (progress.length === 0) return null;
  const failedCount = progress.filter((item) => item.state === "failed").length;
  const finishedState: StepState = failedCount === 0 ? "done" : "failed";
  const livePrompt = progress.some(
    (item) => item.state === "needs_input" && item.status && statusOf(item.status) === "started",
  );
  if (!livePrompt && isPlanComplete(progress, planRevision)) {
    return { state: finishedState, blocked: false };
  }
  const order: StepState[] = ["needs_input", "running", "stopped", "queued", "ready", "waiting"];
  for (const state of order) {
    const item = progress.find((candidate) => candidate.state === state);
    if (!item) continue;
    if (state === "waiting" && failedUpstream(progress).get(item.step.id)?.[0]) {
      return { state: "failed", blocked: false };
    }
    return { state, blocked: false };
  }
  return { state: finishedState, blocked: false };
}

/**
 * A few words on where the tasks stand, for the chat's one-line preview: a task
 * waiting for the user, else the task in progress, else the next one, else how
 * the list ended ("All done", or "Finished, 1 failed").
 *
 * @param paused - What an idle list says, from {@link pausedLabel}.
 * @param planRevision - Graph revision ID or legacy position, to recognize new prerequisites.
 */
export function taskPreviewText(
  progress: readonly StepProgress[],
  paused: PausedLabel | null = null,
  planRevision?: string | number,
): string | null {
  if (progress.length === 0) return null;
  const failedCount = progress.filter((item) => item.state === "failed").length;
  const finished = failedCount === 0 ? "All done" : `Finished, ${failedCount} failed`;
  const livePrompt = progress.some(
    (item) => item.state === "needs_input" && item.status && statusOf(item.status) === "started",
  );
  if (!livePrompt && isPlanComplete(progress, planRevision)) return finished;
  const order: StepState[] = ["needs_input", "running", "stopped", "queued", "ready", "waiting"];
  for (const state of order) {
    const item = progress.find((candidate) => candidate.state === state);
    if (!item) continue;
    if (state === "needs_input") return `${WAITING_FOR_YOU}: ${item.step.name}`;
    if (state === "running") return item.activeForm ?? item.step.name;
    if (state === "stopped") return `Paused: ${item.step.name}`;
    if (state === "queued") return `Queued: ${item.step.name}`;
    if (state === "waiting") {
      // Nothing else can run, so name the failure that holds the rest up.
      const failedId = failedUpstream(progress).get(item.step.id)?.[0];
      const failed = progress.find((candidate) => candidate.step.id === failedId);
      if (failed) return `Failed: ${failed.step.name}`;
    }
    return paused ? `${paused} · Next: ${item.step.name}` : `Next: ${item.step.name}`;
  }
  return finished;
}
