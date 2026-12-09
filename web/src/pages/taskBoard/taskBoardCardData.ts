import { isOpenTask, taskIdentity, taskProgress, type BoardTask } from "./taskBoardData";
import { routeClosureMoment, routeState, type RouteState } from "./taskBoardRouteModel";

/** Task summaries read by the relation lookup; a card may open one the board has not loaded. */
const lookupSummaries = new WeakSet<BoardTask>();
export const markLookupSummary = (task: BoardTask) => lookupSummaries.add(task);
export const isLookupSummary = (task: BoardTask | null | undefined) =>
  !!task && lookupSummaries.has(task);

/** A card lists at most this many relations per side; the rest open in the overlay. */
export const CARD_RELATIONS_PER_SIDE = 10;
/** Past sessions listed before 「earlier」 folds the rest. */
export const CARD_PAST_SESSIONS = 5;
/** Relations per overlay page, one lookup each. */
export const RELATION_PAGE = 50;

export type RelationKind =
  "parent" | "includedBy" | "previous" | "dependsOn" | "child" | "includes" | "next" | "blocks";
export type RelationSide = "up" | "down";
export type RelationGroup = "open" | "closed" | "gone";
export interface TaskRef {
  source: string;
  uid: string;
}
export interface CardRelation {
  /** The relatedTo key, or the other task's uid for an edge read from that task. */
  key: string;
  kind: RelationKind;
  side: RelationSide;
  group: RelationGroup;
  ref?: TaskRef;
  task?: BoardTask;
  closed?: number;
  rank: number;
}
export interface RelationKindCount {
  kind: RelationKind;
  total: number;
  open: number;
  closed: number;
  gone: number;
}
export interface RelationSideView {
  total: number;
  shown: CardRelation[];
  more: number;
  kinds: RelationKindCount[];
  all: CardRelation[];
}

const KIND_ORDER: RelationKind[] = [
  "parent",
  "includedBy",
  "previous",
  "dependsOn",
  "child",
  "includes",
  "next",
  "blocks",
];
const SIDE: Record<RelationKind, RelationSide> = {
  parent: "up",
  includedBy: "up",
  includes: "down",
  previous: "up",
  dependsOn: "up",
  child: "down",
  next: "down",
  blocks: "down",
};
type DisplayEdge = NonNullable<
  NonNullable<BoardTask["omnigent.ai:sourceDisplay"]>["relations"]
>[number];
/** A display edge's kind as seen from its `from` end and from its `to` end. */
const DISPLAY_KIND: Record<DisplayEdge["kind"], [RelationKind, RelationKind]> = {
  parent: ["child", "parent"],
  include: ["includes", "includedBy"],
  dependency: ["blocks", "dependsOn"],
};
/** What a relation key on this task makes the other task. */
const OWN: Record<string, RelationKind> = {
  parent: "parent",
  first: "previous",
  "omnigent.ai:depends-on": "dependsOn",
  child: "child",
  next: "next",
};
/** What a relation key on another task, pointing here, makes that task. */
const REVERSE: Record<string, RelationKind> = {
  parent: "child",
  child: "parent",
  next: "previous",
  first: "next",
  "omnigent.ai:depends-on": "blocks",
};
/** Open work first: waiting on you, running, in progress, blocked, not started, shelved. */
const RANK: Partial<Record<RouteState, number>> = {
  user: 0,
  failed: 1,
  running: 1,
  held: 2,
  blocked: 3,
  ready: 3,
  queued: 4,
  shelved: 5,
};
const GROUP_ORDER: Record<RelationGroup, number> = { open: 0, closed: 1, gone: 2 };
const identity = (ref: TaskRef) => JSON.stringify([ref.source, ref.uid]);

function classify(
  entry: Omit<CardRelation, "group" | "rank">,
  state?: { progress: string; closed?: string },
) {
  const { task } = entry;
  if (!entry.ref) return { ...entry, group: "gone" as const, rank: 9 };
  if (task) {
    const open = isOpenTask(task);
    return {
      ...entry,
      group: open ? ("open" as const) : ("closed" as const),
      rank: open ? (RANK[routeState(task)] ?? 4) : 9,
      closed: open ? undefined : routeClosureMoment(task),
    };
  }
  if (state && !["needs-action", "in-process"].includes(state.progress)) {
    const closed = Date.parse(state.closed ?? "");
    return {
      ...entry,
      group: "closed" as const,
      rank: 9,
      closed: Number.isFinite(closed) ? closed : undefined,
    };
  }
  return { ...entry, group: "open" as const, rank: state?.progress === "in-process" ? 2 : 4 };
}

function compare(a: CardRelation, b: CardRelation) {
  return (
    GROUP_ORDER[a.group] - GROUP_ORDER[b.group] ||
    a.rank - b.rank ||
    (b.closed ?? 0) - (a.closed ?? 0) ||
    a.key.localeCompare(b.key)
  );
}

/** Every relation of a task with what is known about the other end. */
function relationEntries(item: BoardTask, known: Map<string, BoardTask>): CardRelation[] {
  const source = item["omnigent.ai:source"];
  const targets = item["omnigent.ai:relatedTargets"] ?? {};
  const states = item["omnigent.ai:relationStates"] ?? {};
  const unresolved = new Set(item["omnigent.ai:unresolved"] ?? []);
  const entries = new Map<string, CardRelation>();
  const add = (entry: CardRelation) => {
    const id = JSON.stringify([entry.kind, entry.ref ? identity(entry.ref) : entry.key]);
    if (!entries.has(id)) entries.set(id, entry);
  };
  for (const [key, { relation }] of Object.entries(item.relatedTo ?? {})) {
    if (key.startsWith("session:")) continue;
    const ref = targets[key] ?? (unresolved.has(key) ? undefined : { source, uid: key });
    for (const [name, enabled] of Object.entries(relation)) {
      const kind = OWN[name];
      if (!enabled || !kind) continue;
      add(
        classify(
          { key, kind, side: SIDE[kind], ref, task: ref && known.get(identity(ref)) },
          states[key],
        ),
      );
    }
  }
  const me = taskIdentity(item);
  // Display-block edges from this task and from every other loaded task (never the board's
  // older copy of this one); `add` keeps one entry per kind and target.
  const holders = [item, ...[...known.values()].filter((task) => taskIdentity(task) !== me)];
  const displayEdges = holders.flatMap(
    (holder) => holder["omnigent.ai:sourceDisplay"]?.relations ?? [],
  );
  for (const edge of displayEdges) {
    const fromHere = identity(edge.from) === me;
    if (!fromHere && identity(edge.to) !== me) continue;
    const kind = DISPLAY_KIND[edge.kind][fromHere ? 0 : 1];
    const ref = fromHere ? edge.to : edge.from;
    add(
      classify(
        { key: ref.uid, kind, side: SIDE[kind], ref, task: known.get(identity(ref)) },
        states[ref.uid],
      ),
    );
  }
  for (const other of known.values()) {
    if (taskIdentity(other) === me) continue;
    const otherUnresolved = new Set(other["omnigent.ai:unresolved"] ?? []);
    for (const [key, { relation }] of Object.entries(other.relatedTo ?? {})) {
      if (otherUnresolved.has(key)) continue;
      const target = other["omnigent.ai:relatedTargets"]?.[key] ?? {
        source: other["omnigent.ai:source"],
        uid: key,
      };
      if (identity(target) !== me) continue;
      const ref = { source: other["omnigent.ai:source"], uid: other.uid };
      for (const [name, enabled] of Object.entries(relation)) {
        const kind = REVERSE[name];
        if (enabled && kind)
          add(classify({ key: other.uid, kind, side: SIDE[kind], ref, task: other }));
      }
    }
  }
  return [...entries.values()];
}

function sideView(all: CardRelation[], rerank: (entry: CardRelation) => CardRelation) {
  const byKind = KIND_ORDER.map((kind) => all.filter((entry) => entry.kind === kind).sort(compare));
  let left = CARD_RELATIONS_PER_SIDE;
  const shown: CardRelation[] = [];
  for (const entries of byKind) {
    // Pick with what the board already knows, then order the picks by their looked-up state,
    // so a lookup never changes which relations are shown.
    const picked = entries.slice(0, Math.max(0, left)).map(rerank).sort(compare);
    left -= picked.length;
    shown.push(...picked);
  }
  const ordered = byKind.flat();
  return {
    total: ordered.length,
    shown,
    more: ordered.length - shown.length,
    kinds: byKind
      .filter((entries) => entries.length)
      .map((entries) => ({
        kind: entries[0].kind,
        total: entries.length,
        open: entries.filter((entry) => entry.group === "open").length,
        closed: entries.filter((entry) => entry.group === "closed").length,
        gone: entries.filter((entry) => entry.group === "gone").length,
      })),
    all: ordered,
  };
}

/**
 * The card's two relation sides. `board` holds the tasks already loaded; `summaries` holds
 * lookup results, which only re-order what is shown.
 */
export function cardRelations(
  item: BoardTask,
  board: BoardTask[],
  summaries: BoardTask[] = [],
): { up: RelationSideView; down: RelationSideView } {
  const known = new Map(board.map((task) => [taskIdentity(task), task]));
  const looked = new Map(summaries.map((task) => [taskIdentity(task), task]));
  const all = relationEntries(item, known);
  const rerank = (entry: CardRelation) => {
    const task = entry.ref && !entry.task ? looked.get(identity(entry.ref)) : undefined;
    return task ? classify({ ...entry, task }) : entry;
  };
  return {
    up: sideView(
      all.filter((entry) => entry.side === "up"),
      rerank,
    ),
    down: sideView(
      all.filter((entry) => entry.side === "down"),
      rerank,
    ),
  };
}

/** Refs a card or overlay page must look up: shown relations the board has not loaded. */
export function relationLookupRefs(entries: CardRelation[]): TaskRef[] {
  const refs = new Map<string, TaskRef>();
  for (const entry of entries)
    if (entry.ref && !entry.task) refs.set(identity(entry.ref), entry.ref);
  return [...refs.values()];
}

export function overlayGroups(entries: CardRelation[]) {
  return KIND_ORDER.flatMap((kind) =>
    (["open", "closed", "gone"] as const).flatMap((group) => {
      const matching = entries.filter((entry) => entry.kind === kind && entry.group === group);
      return matching.length ? [{ kind, group, entries: matching }] : [];
    }),
  );
}

/** The badge shows the task's own key and nothing else. */
export const cardBadge = (task: BoardTask): string | undefined =>
  task["omnigent.ai:sourceDisplay"]?.identity?.key?.trim() ||
  task["omnigent.ai:key"]?.trim() ||
  undefined;

/** Split a free-text next step into an intro and items: (1) (2) markers or 「; 」 lists. */
export function cardSteps(text: string): { intro: string; items: string[] } {
  const clean = (items: string[]) =>
    items.map((item) => item.replace(/^[;,\s]+|[;,\s]+$/g, "")).filter(Boolean);
  const numbered = text.split(/\s*\((\d{1,2})\)\s*/);
  if (numbered.length > 2)
    return {
      intro: numbered[0].trim(),
      items: clean(numbered.filter((_, index) => index >= 2 && index % 2 === 0)),
    };
  const listed = text.split(/;\s+/);
  if (listed.length > 2) return { intro: "", items: clean(listed) };
  return { intro: "", items: clean([text]) };
}

export type ChecklistState = "open" | "done" | "dropped";
export interface CardChecklist {
  atClose: boolean;
  items: { state: ChecklistState; text: string }[];
  done: number;
  total: number;
}
/** The checklist a source reports; on a closed task it is the list as it stood at close. */
export function cardChecklist(task: BoardTask): CardChecklist {
  const reported = task["omnigent.ai:checklist"];
  const items = (Array.isArray(reported) ? reported : []).flatMap((item) =>
    typeof item?.text === "string" && ["open", "done", "dropped"].includes(item.state)
      ? [{ state: item.state as ChecklistState, text: item.text }]
      : [],
  );
  return {
    atClose: !["needs-action", "in-process"].includes(taskProgress(task)),
    items,
    done: items.filter((item) => item.state !== "open").length,
    total: items.length,
  };
}

/** Linked sessions: every current one, the latest past ones, the rest folded as earlier. */
export function cardSessionGroups<T extends { live: boolean; from?: string }>(sessions: T[]) {
  const newest = (a: T, b: T) => (b.from ?? "").localeCompare(a.from ?? "");
  const past = sessions.filter((session) => !session.live).sort(newest);
  return {
    current: sessions.filter((session) => session.live).sort(newest),
    past: past.slice(0, CARD_PAST_SESSIONS),
    earlier: past.slice(CARD_PAST_SESSIONS),
  };
}
