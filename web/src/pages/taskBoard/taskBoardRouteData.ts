import { taskIdentity, type BoardTask } from "./taskBoardData";
import type { routeModes } from "./taskBoardPreferences";

export const HOUR = 3_600_000;
export const DAY = 24 * HOUR;
export const MIN_SPAN = 12 * HOUR;
export interface TimeWindow {
  from: number;
  to: number;
}
export type RouteMode = (typeof routeModes)[number] | "order";
export type DetailLevel = "station" | "phase" | "segment";
export const detailLevel = (span: number, stationDays = 2, phaseDays = 14): DetailLevel =>
  span <= stationDays * DAY ? "station" : span <= phaseDays * DAY ? "phase" : "segment";
export const initialWindow = (now = Date.now()): TimeWindow => ({ from: now - DAY, to: now + DAY });
/** JSCalendar's local date/time carries its zone separately from the wall-clock string. */
export function taskLocalTime(value: string, zone?: string): number {
  if (!zone || /(?:Z|[+-]\d\d:\d\d)$/.test(value)) return Date.parse(value);
  const expected = Date.parse(`${value}Z`);
  if (!Number.isFinite(expected)) return NaN;
  const formatter = new Intl.DateTimeFormat("en-US", {
    timeZone: zone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
  let result = expected;
  for (let pass = 0; pass < 2; pass++) {
    const parts = Object.fromEntries(
      formatter.formatToParts(result).map((part) => [part.type, part.value]),
    );
    const wall = Date.UTC(
      +parts.year,
      +parts.month - 1,
      +parts.day,
      +parts.hour,
      +parts.minute,
      +parts.second,
    );
    result += expected - wall;
  }
  return result;
}
export interface TaskRelation {
  from: BoardTask;
  to?: BoardTask;
  target?: { source: string; uid: string };
  uid: string;
  kind: "parent" | "next" | "dependency";
}

const SOURCE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const SESSION_ID_RE =
  /^(?:(?:ag|conv|host|pol|file|cmt|msg|fc|fco|err|rs|cmp|nt|rse|sc|tc|rd|agy_conv)_)?[0-9a-f]{32}$/i;

function qualifiedTarget(key: string): [string, string] | undefined {
  const slash = key.indexOf("/");
  if (slash <= 0) return undefined;
  const targetSource = key.slice(0, slash);
  const targetUid = key.slice(slash + 1);
  if (!targetUid || !SOURCE_ID_RE.test(targetSource)) return undefined;
  return [targetSource, targetUid];
}

export function taskRelations(tasks: BoardTask[]): TaskRelation[] {
  const bySource = new Map(tasks.map((task) => [taskIdentity(task), task]));
  const byUid = new Map<string, BoardTask[]>();
  tasks.forEach((task) => byUid.set(task.uid, [...(byUid.get(task.uid) ?? []), task]));
  const edges = new Map<string, TaskRelation>();
  for (const task of tasks)
    for (const [uid, { relation }] of Object.entries(task.relatedTo ?? {})) {
      const serverTarget = task["omnigent.ai:relatedTargets"]?.[uid];
      const qualified = qualifiedTarget(uid);
      const target = serverTarget
        ? bySource.get(JSON.stringify([serverTarget.source, serverTarget.uid]))
        : (uid.startsWith("session:") && SESSION_ID_RE.test(uid.slice(8).replaceAll("-", ""))) ||
            task["omnigent.ai:unresolved"]?.includes(uid)
          ? undefined
          : ((qualified ? bySource.get(JSON.stringify(qualified)) : undefined) ??
            bySource.get(JSON.stringify([task["omnigent.ai:source"], uid])) ??
            (byUid.get(uid)?.length === 1 ? byUid.get(uid)![0] : undefined));
      for (const [key, enabled] of Object.entries(relation)) {
        if (!enabled) continue;
        const kind = ["parent", "child"].includes(key)
          ? "parent"
          : ["next", "first"].includes(key)
            ? "next"
            : key === "omnigent.ai:depends-on"
              ? "dependency"
              : undefined;
        if (!kind) continue;
        const reverse = ["parent", "first", "omnigent.ai:depends-on"].includes(key);
        const from = reverse && target ? target : task;
        const to = reverse && target ? task : target;
        const edge: TaskRelation = {
          from,
          to,
          ...(serverTarget ? { target: serverTarget } : {}),
          uid,
          kind,
        };
        edges.set(JSON.stringify([taskIdentity(from), to ? taskIdentity(to) : uid, kind]), edge);
      }
    }
  return [...edges.values()];
}
