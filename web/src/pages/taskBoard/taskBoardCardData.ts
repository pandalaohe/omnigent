import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { isOpenTask, taskIdentity, taskProgress, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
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
  stopped: 0,
  failed: 1,
  running: 1,
  scheduled: 2,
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
  sessionsById?: ReadonlyMap<string, BoardSession>,
) {
  const { task } = entry;
  if (!entry.ref) return { ...entry, group: "gone" as const, rank: 9 };
  if (task) {
    const open = isOpenTask(task);
    return {
      ...entry,
      group: open ? ("open" as const) : ("closed" as const),
      rank: open ? (RANK[routeState(task, sessionsById)] ?? 4) : 9,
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
function relationEntries(
  item: BoardTask,
  known: Map<string, BoardTask>,
  sessionsById?: ReadonlyMap<string, BoardSession>,
): CardRelation[] {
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
          sessionsById,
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
        sessionsById,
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
          add(
            classify(
              { key: other.uid, kind, side: SIDE[kind], ref, task: other },
              undefined,
              sessionsById,
            ),
          );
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
  sessionsById?: ReadonlyMap<string, BoardSession>,
): { up: RelationSideView; down: RelationSideView } {
  const known = new Map(board.map((task) => [taskIdentity(task), task]));
  const looked = new Map(summaries.map((task) => [taskIdentity(task), task]));
  const all = relationEntries(item, known, sessionsById);
  const rerank = (entry: CardRelation) => {
    const task = entry.ref && !entry.task ? looked.get(identity(entry.ref)) : undefined;
    return task ? classify({ ...entry, task }, undefined, sessionsById) : entry;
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
export interface CardChecklistItem {
  state: ChecklistState;
  text: string;
  evidence?: string;
}
export interface CardChecklist {
  atClose: boolean;
  items: CardChecklistItem[];
  done: number;
  total: number;
}

const CHECKLIST_TEXT_LIMIT = 300;
const markdownParser = unified().use(remarkParse).use(remarkGfm);

interface MdastNode {
  type?: string;
  checked?: boolean | null;
  value?: string;
  children?: MdastNode[];
}

function mdastText(node: MdastNode): string {
  if (typeof node.value === "string") return node.value;
  if (!Array.isArray(node.children)) return "";
  return node.children.map(mdastText).join("");
}

function listItemLabel(node: MdastNode): string {
  const first = node.children?.[0];
  if (!first || first.type !== "paragraph") return "";
  return mdastText(first).trim();
}

function descriptionCheckboxes(markdown: string): { text: string; state: "open" | "done" }[] {
  const tree = markdownParser.parse(markdown) as MdastNode;
  const items: { text: string; state: "open" | "done" }[] = [];
  const walk = (node: MdastNode) => {
    if (node.type === "listItem" && typeof node.checked === "boolean") {
      const text = listItemLabel(node);
      if (text) items.push({ text, state: node.checked ? "done" : "open" });
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) walk(child);
    }
  };
  walk(tree);
  return items;
}

function latestCloseChecklist(task: BoardTask): unknown[] | undefined {
  const history = task["omnigent.ai:history"];
  if (!Array.isArray(history)) return undefined;
  for (let index = history.length - 1; index >= 0; index -= 1) {
    const entry = history[index];
    if (entry?.kind === "closed") {
      return Array.isArray(entry.checklist) ? entry.checklist : undefined;
    }
  }
  return undefined;
}

function parseChecklistEntries(raw: unknown, allowDoneFallback = false): CardChecklistItem[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((item): CardChecklistItem[] => {
    if (!item || typeof item !== "object" || typeof item.text !== "string") return [];
    const candidateState =
      typeof item.state === "string" && ["open", "done", "dropped"].includes(item.state)
        ? (item.state as ChecklistState)
        : allowDoneFallback && typeof item.done === "boolean"
          ? item.done
            ? "done"
            : "open"
          : null;
    if (!candidateState) return [];
    const evidence =
      typeof item.evidence === "string" && item.evidence.trim() ? item.evidence : undefined;
    return [
      evidence
        ? { state: candidateState, text: item.text, evidence }
        : { state: candidateState, text: item.text },
    ];
  });
}

/** True when a closed native task's latest close history entry carries a recorded snapshot. */
export function hasCloseChecklistSnapshot(task: BoardTask): boolean {
  return (
    task["omnigent.ai:source"] === "native" &&
    !["needs-action", "in-process"].includes(taskProgress(task)) &&
    latestCloseChecklist(task) !== undefined
  );
}

/** Reported checklist from the source, or for a closed native task, its close history snapshot. */
export function cardChecklist(task: BoardTask): CardChecklist {
  const atClose = !["needs-action", "in-process"].includes(taskProgress(task));
  const items =
    task["omnigent.ai:source"] === "native"
      ? atClose
        ? parseChecklistEntries(latestCloseChecklist(task), true)
        : []
      : parseChecklistEntries(task["omnigent.ai:checklist"], false);
  return {
    atClose,
    items,
    done: items.filter((item) => item.state !== "open").length,
    total: items.length,
  };
}

export interface ChecklistSuggestion {
  text: string;
  state: "open" | "done";
  origin: "source" | "description";
  mounted: boolean;
}

function normalizeChecklistText(value: string): string {
  return value.trim().replace(/\s+/g, " ");
}

function clipChecklistText(value: string): string {
  const trimmed = value.trim();
  const chars = Array.from(trimmed);
  if (chars.length <= CHECKLIST_TEXT_LIMIT) return trimmed;
  return `${chars
    .slice(0, CHECKLIST_TEXT_LIMIT - 1)
    .join("")
    .trimEnd()}…`;
}

/** One-click mountable checklist items from a reported feed and GFM checkboxes in description. */
export function cardChecklistSuggestions(
  task: BoardTask,
  existing: { text: string }[] = [],
): ChecklistSuggestion[] {
  const existingKeys = new Set(existing.map((line) => normalizeChecklistText(line.text)));
  const seen = new Set<string>();
  const result: ChecklistSuggestion[] = [];
  const push = (rawText: string, state: "open" | "done", origin: "source" | "description") => {
    const text = clipChecklistText(rawText);
    const key = normalizeChecklistText(text);
    if (!key || seen.has(key)) return;
    seen.add(key);
    result.push({ text, state, origin, mounted: existingKeys.has(key) });
  };

  if (Array.isArray(task["omnigent.ai:checklist"])) {
    for (const item of task["omnigent.ai:checklist"]) {
      if (typeof item?.text !== "string") continue;
      if (item.state === "open" || item.state === "done") {
        push(item.text, item.state, "source");
      }
    }
  }

  if (typeof task.description === "string" && task.description) {
    for (const item of descriptionCheckboxes(task.description)) {
      push(item.text, item.state, "description");
    }
  }

  return result;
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
