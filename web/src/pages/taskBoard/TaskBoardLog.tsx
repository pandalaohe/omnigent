import { Fragment, useEffect, useState, type CSSProperties } from "react";
import {
  ArrowRightLeft,
  ChevronDown,
  CircleCheck,
  Clock,
  FilePlus2,
  FlaskConical,
  GitBranch,
  LogIn,
  LogOut,
  Pause,
  Network,
  Route,
  Play,
} from "lucide-react";
import { taskIdentity, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import {
  BoardFilterBar,
  type BoardFilterOptions,
  type BoardFilters,
  type SavedBoardFilter,
} from "./BoardFilterBar";
import { routeState } from "./taskBoardRouteModel";
import { eventMother, localDay, type BoardEvent } from "./taskBoardActivityData";
import { boardSourceColors } from "./taskBoardVisual";
import { BoardIdentityMark } from "./BoardIdentityMark";
import { TaskBoardFoldText } from "./TaskBoardFoldText";
import { activityHistoryValue, activityName, boardMoment } from "./taskBoardPresentation";
import { clipDisplayWidth } from "./taskBoardWidth";
import type { TaskDisplay } from "./taskBoardDisplay";
import { t } from "./taskBoardText";
import {
  activityNumber,
  activityAgentName,
  activityEventLabel,
  activityFieldName,
  activitySourceName,
  activityTaskName,
  activityTaskKey,
  ActivityPages,
  ActivitySegments,
  activityDuration,
} from "./TaskBoardActivityParts";

const kinds: Record<string, string> = {
  start: "claim",
  transfer: "takeover",
  stop: "release",
  outcome: "done",
  check: "test",
  created: "open",
  closed: "done",
  parent: "relation",
};
const icons = {
  open: FilePlus2,
  claim: LogIn,
  takeover: ArrowRightLeft,
  release: LogOut,
  done: CircleCheck,
  test: FlaskConical,
  commit: GitBranch,
};
type LogCategory = "created" | "done" | "relation" | "changes" | "activity" | "reminder";
type RichEvent = NonNullable<TaskDisplay["events"]>[number];
interface LogEvent extends BoardEvent {
  rich?: { task: BoardTask; event: RichEvent };
}
interface LogRow {
  event: LogEvent;
  category: LogCategory;
  changeBreakdown?: string[];
  changes?: LogEvent[];
}
/** Time windows the filter bar offers, keyed to their string keys. */
const logWindows: Record<string, { label: string; ms: number }> = {
  "24h": { label: "last24Hours", ms: 86400000 },
  "3d": { label: "last3Days", ms: 3 * 86400000 },
  "7d": { label: "last7Days", ms: 7 * 86400000 },
  "30d": { label: "last30Days", ms: 30 * 86400000 },
};
const EMPTY_FILTERS: BoardFilters = {};

/** Keep the first label per value so a filter never offers the same choice twice. */
function filterOptions(choices: [string | undefined, string | undefined][]) {
  const seen = new Map<string, string>();
  for (const [value, label] of choices)
    if (value && label && !seen.has(value)) seen.set(value, label);
  return [...seen].map(([value, label]) => ({ value, label }));
}
const logCategory = (kind: string): LogCategory => {
  if (kind.startsWith("reminder")) return "reminder";
  if (["field", "assignee", "other"].includes(kind)) return "changes";
  if (["open", "created"].includes(kind)) return "created";
  if (["outcome", "done", "closed"].includes(kind)) return "done";
  if (["relation", "parent"].includes(kind)) return "relation";
  return "activity";
};
const eventCommits = (
  display: TaskDisplay | undefined,
  rich: RichEvent | undefined,
  time: string,
) =>
  (display?.commits ?? []).filter(
    (commit) =>
      rich?.commitIds?.includes(commit.id) ||
      (rich?.from &&
        Date.parse(commit.at) >= Date.parse(rich.from) &&
        Date.parse(commit.at) <= Date.parse(time)),
  );

function RichEventDetail({
  display,
  event,
  time,
}: {
  display?: TaskDisplay;
  event?: RichEvent;
  time: string;
}) {
  const commits = eventCommits(display, event, time);
  return (
    <>
      {event && (
        <p>
          {activityAgentName(
            event.agentId,
            display?.actors?.find((a) => a.agentId === event.agentId)?.label,
          )}
          {event.host && ` · ${activityName(event.host) ?? t("g6.otherHost")}`}
          {event.workSeconds !== undefined && ` · ${activityDuration(event.workSeconds)}`}
        </p>
      )}
      {event?.from && (
        <div className="dc-tiles">
          <div>{boardMoment(Date.parse(event.from))}</div>
          <div>{boardMoment(Date.parse(time))}</div>
          <div>
            {activityNumber(commits.length)} {t("g6.commits")}
          </div>
        </div>
      )}
      <ul className="lgd-c">
        {commits.slice(0, 4).map((commit) => (
          <li key={commit.id}>
            <code>{commit.sha}</code>
            <em>{boardMoment(Date.parse(commit.at), true)}</em>
            <span>{commit.subject}</span>
          </li>
        ))}
      </ul>
    </>
  );
}
export function TaskBoardLog({
  tasks,
  sessions,
  events,
  sourceLabels,
  onSelect,
  filters = EMPTY_FILTERS,
  onFilterChange,
  savedFilters,
  showReminderKind = false,
}: {
  tasks: BoardTask[];
  sessions: BoardSession[];
  events: BoardEvent[];
  sourceLabels?: Record<string, string>;
  onSelect: (task: BoardTask) => void;
  /** Shared board filters, owned by the page; absent filters show every row. */
  filters?: BoardFilters;
  /** Writes the shared filters; without it the bar offers no controls. */
  onFilterChange?: (filters: BoardFilters) => void;
  savedFilters?: SavedBoardFilter[];
  showReminderKind?: boolean;
}) {
  const [by, setBy] = useState("time"),
    [kind, setKind] = useState("all"),
    [paused, setPaused] = useState<{
      rows: LogRow[];
      cutoff?: number;
      rawIds: string[];
      effective: string;
    } | null>(null),
    [open, setOpen] = useState<string | null>(null),
    [page, setPage] = useState(0),
    [pages, setPages] = useState<Record<string, number>>({});
  const taskMap = new Map(tasks.map((task) => [taskIdentity(task), task])),
    colors = boardSourceColors(tasks);
  const roots = new Map(
    tasks.flatMap((task) =>
      (task["omnigent.ai:sourceDisplay"]?.sessions ?? []).map(
        (session) => [session.id, session] as const,
      ),
    ),
  );
  const rich = tasks.flatMap((task) =>
    (task["omnigent.ai:sourceDisplay"]?.events ?? []).map((event) => ({
      task,
      event,
      key: JSON.stringify([event.task.source, event.task.uid, event.id]),
    })),
  );
  const richMap = new Map(rich.map((r) => [r.key, r]));
  const combined = new Map<string, LogEvent>(
    events.map((e) => [JSON.stringify([e.source, e.uid, e.id]), e]),
  );
  rich.forEach(({ task, event, key }) =>
    combined.set(key, {
      ...combined.get(key),
      id: event.id,
      time: event.at,
      source: event.task.source,
      uid: event.task.uid,
      kind: kinds[event.kind] ?? event.kind,
      label: event.label ?? combined.get(key)?.label,
      rich: { task, event },
    }),
  );
  const rawLive = [...combined.values()].sort(
    (a, b) =>
      Date.parse(b.time) - Date.parse(a.time) ||
      (richMap.get(JSON.stringify([a.source, a.uid, a.id]))?.event.rank ?? 0) -
        (richMap.get(JSON.stringify([b.source, b.uid, b.id]))?.event.rank ?? 0),
  );
  const rawIdOf = (event: LogEvent) => JSON.stringify([event.source, event.uid, event.id]);
  const taskOf = (event: LogEvent) => taskMap.get(JSON.stringify([event.source, event.uid]));
  const richOf = (event: LogEvent) =>
    richMap.get(JSON.stringify([event.source, event.uid, event.id]))?.event;
  /** The actor a row shows: the rich projection's agent, else the canonical actor. */
  const eventActor = (event: LogEvent) => richOf(event)?.agentId ?? event.actor?.split(/[@/]/)[0];
  /**
   * The host a row shows, resolved once for rendering, choices and matching. A check
   * row prints its receipt's host, so the receipt wins over the event's own host.
   */
  const eventHost = (event: LogEvent) => {
    const projection = richOf(event);
    if (projection?.checkId)
      return taskOf(event)?.["omnigent.ai:sourceDisplay"]?.checks?.find(
        (check) => check.id === projection.checkId,
      )?.host;
    return projection?.host;
  };
  /**
   * A group identity is source-scoped, so a selection carries the source with the
   * id, and an ungrouped task uses Routes' empty-string id.
   */
  const groupIdOf = (event: LogEvent) => {
    const task = taskOf(event),
      groupId =
        task?.["omnigent.ai:sourceDisplay"]?.identity?.groupId ?? task?.["omnigent.ai:group"]?.id;
    return groupId ?? "";
  };
  const eventGroup = (event: LogEvent) => {
    const groupId = groupIdOf(event);
    if (event.source === "native") {
      const eventProject = taskOf(event)?.["omnigent.ai:project"] ?? "";
      if (groupId && groupId !== eventProject) {
        return JSON.stringify([event.source, eventProject, groupId]);
      }
    }
    return JSON.stringify([event.source, groupId]);
  };
  /**
   * Routes and older saved filters may carry a bare group id, which matches that
   * group in any source; a qualified value matches its own source and id.
   */
  const matchesGroup = (event: LogEvent, selected: string) => {
    const source = event.source,
      groupId = groupIdOf(event);
    if (selected.startsWith("[")) {
      const parsed = JSON.parse(selected) as string[];
      if (parsed.length === 3 && parsed[0] === "native") {
        const task = taskOf(event);
        const eventProject = task?.["omnigent.ai:project"] ?? "";
        return source === "native" && eventProject === parsed[1] && groupId === parsed[2];
      }
      const [selectedSource, selectedId] = parsed;
      return selectedSource === source && selectedId === groupId;
    }
    return selected === groupId;
  };
  const groupLabelOf = (event: LogEvent) => {
    const task = taskOf(event),
      identity = task?.["omnigent.ai:sourceDisplay"]?.identity,
      label = activityName(
        identity?.groupLabel,
        task?.["omnigent.ai:group"]?.name,
        groupIdOf(event),
        t("group.default"),
      );
    return label ? { label: clipDisplayWidth(label), source: event.source } : undefined;
  };
  const eventState = (event: LogEvent) => {
    const task = taskOf(event);
    return task ? routeState(task) : undefined;
  };
  /** A filter that can hide a row; sort alone never empties the log. */
  const narrowing = Boolean(
    filters.group || filters.state || filters.host || filters.agent || filters.window,
  );
  /** Pause freezes the cutoff with its rows; resuming reads the live one again. */
  const cutoffOf = (moment: number) => {
    const window = filters.window ? logWindows[filters.window] : undefined;
    return window ? moment - window.ms : undefined;
  };
  const matchesFilters = (event: LogEvent, cutoff: number | undefined) => {
    if (filters.group && !matchesGroup(event, filters.group)) return false;
    if (filters.state && eventState(event) !== filters.state) return false;
    if (filters.host && eventHost(event) !== filters.host) return false;
    if (filters.agent && eventActor(event) !== filters.agent) return false;
    if (cutoff !== undefined && Date.parse(event.time) < cutoff) return false;
    return true;
  };
  const liveCutoff = cutoffOf(Date.now());
  const pausedCutoff = paused?.cutoff;
  const cutoff = paused ? pausedCutoff : liveCutoff;
  /**
   * A snapshot belongs to the filter values it was taken under. Any change,
   * including one arriving through the `filters` prop, drops it and its pager.
   */
  const effective = JSON.stringify(filters);
  useEffect(() => {
    if (paused && paused.effective !== effective) {
      setPaused(null);
      setPage(0);
      setPages({});
    }
  }, [effective, paused]);
  /** One pause snapshot shape: rows, the cutoff in force, and the raw IDs behind it. */
  const snapshot = () => ({
    rows: live,
    cutoff: liveCutoff,
    rawIds: rawLive.map(rawIdOf),
    effective,
  });
  // Predicates run on the original events, so a summary counts only what matched.
  const filtered = rawLive.filter((event) => matchesFilters(event, cutoff));
  const changeGroups = new Map<
    string,
    { event: LogEvent; kinds: Map<string, number>; changes: LogEvent[] }
  >();
  const live: LogRow[] = [];
  for (const event of filtered) {
    if (logCategory(event.kind) !== "changes") {
      live.push({ event, category: logCategory(event.kind) });
      continue;
    }
    const key = JSON.stringify([event.source, event.uid, localDay(event.time)]);
    const current = changeGroups.get(key) ?? {
      event,
      kinds: new Map<string, number>(),
      changes: [],
    };
    if (Date.parse(event.time) > Date.parse(current.event.time)) current.event = event;
    current.changes.push(event);
    const label = activityFieldName(event.field ?? event.kind, taskOf(event));
    current.kinds.set(label, (current.kinds.get(label) ?? 0) + 1);
    changeGroups.set(key, current);
  }
  for (const { event, kinds: breakdown, changes } of changeGroups.values())
    live.push({
      event: {
        ...event,
        id: `changes:${event.source}:${event.uid}:${localDay(event.time)}`,
        kind: "other",
        label: t("g6.changeSummary", { count: [...breakdown.values()].reduce((a, b) => a + b, 0) }),
      },
      category: "changes",
      changeBreakdown: [...breakdown].map(([label, count]) =>
        t("g6.changeBreakdown", { label, count }),
      ),
      changes,
    });
  live.sort((a, b) => Date.parse(b.event.time) - Date.parse(a.event.time));
  const shown = paused ? paused.rows : live,
    // Raw IDs recorded at pause, so events the filter already excluded never
    // count as newly buffered.
    pausedKeys = new Set(paused?.rawIds ?? []);
  const buffered = paused ? rawLive.filter((event) => !pausedKeys.has(rawIdOf(event))).length : 0;
  const groups = new Map<
    string,
    { label: string; subtitle?: string; agent?: string; rows: LogRow[] }
  >();
  for (const item of shown) {
    const event = item.event;
    if (kind !== "all" && item.category !== kind) continue;
    const task = taskOf(event),
      mother = eventMother(event, task, sessions),
      identity = task?.["omnigent.ai:sourceDisplay"]?.identity;
    const root = richOf(event)?.rootSessionId;
    const key =
      by === "time"
        ? localDay(event.time)
        : by === "mother"
          ? (root ?? mother?.id ?? "none")
          : eventGroup(event);
    const rootSession = root ? roots.get(root) : mother ? roots.get(mother.id) : undefined;
    const day = localDay(event.time);
    const label =
      by === "time"
        ? day === localDay(Date.now())
          ? t("view.today")
          : day === localDay(Date.now() - 86400000)
            ? t("routes.yesterday")
            : day.slice(5)
        : by === "mother"
          ? (activityName(
              rootSession?.label,
              sessions.find((s) => s.id === root)?.title,
              mother?.label !== mother?.id ? mother?.label : undefined,
            ) ?? t("activity.unassigned"))
          : clipDisplayWidth(
              activityName(identity?.groupLabel, task?.["omnigent.ai:group"]?.name) ??
                activitySourceName(event.source, task, sourceLabels),
            );
    if (!groups.has(key))
      groups.set(key, {
        label,
        subtitle: by === "time" ? day.slice(5) : activityName(rootSession?.title),
        agent: by === "mother" ? rootSession?.agentId : undefined,
        rows: [],
      });
    groups.get(key)!.rows.push(item);
  }
  const oldest = filters.sort === "oldest";
  interface LogGroup {
    label: string;
    subtitle?: string;
    agent?: string;
    rows: LogRow[];
  }
  const firstRow = (rows: LogRow[]) => rows[0];
  // Rows follow the chosen direction; a group then sorts by its own first row in
  // that same direction, so the group holding the earliest displayed row leads.
  const ordered: [string, LogGroup][] = [...groups].map(([key, group]) => {
    const rows = [...group.rows].sort((a, b) =>
      oldest
        ? Date.parse(a.event.time) - Date.parse(b.event.time)
        : Date.parse(b.event.time) - Date.parse(a.event.time),
    );
    return [key, { ...group, rows }];
  });
  const headline = new Map(
    ordered.map(([key, group]) => [key, Date.parse(firstRow(group.rows).event.time)]),
  );
  ordered.sort((a, b) =>
    oldest ? headline.get(a[0])! - headline.get(b[0])! : headline.get(b[0])! - headline.get(a[0])!,
  );
  groups.clear();
  for (const [key, group] of ordered) groups.set(key, group);
  // Choices come from the original events before any predicate runs, so narrowing
  // the log never empties the picker and a summary's members still offer their own
  // host and actor.
  const filterChoices: BoardFilterOptions = {
    group: filterOptions(
      rawLive.map((event): [string | undefined, string | undefined] => {
        const group = groupLabelOf(event);
        return [eventGroup(event), group && `${group.label} (${group.source})`];
      }),
    ),
    state: filterOptions(
      rawLive.map((event): [string | undefined, string | undefined] => {
        const state = eventState(event);
        return [state, state && t(`sessions.taskState.${state}`)];
      }),
    ),
    host: filterOptions(
      rawLive.map((event): [string | undefined, string | undefined] => {
        const host = eventHost(event);
        return [host, activityName(host) ?? host];
      }),
    ),
    agent: filterOptions(
      rawLive.map((event): [string | undefined, string | undefined] => {
        const actor = eventActor(event);
        return [actor, actor && activityAgentName(actor)];
      }),
    ),
    window: filterOptions(
      Object.entries(logWindows).map(([key, value]) => [key, t(`filter.${value.label}`)]),
    ),
    sort: filterOptions([
      ["newest", t("filter.newest")],
      ["oldest", t("filter.oldest")],
    ]),
  };
  const change = (setter: (v: string) => void) => (v: string) => {
    setter(v);
    setPaused(null);
    setPage(0);
    setPages({});
    setOpen(null);
  };
  return (
    <div className="tb-log">
      <div className="l-bar">
        <ActivitySegments
          value={by}
          small={false}
          onChange={change(setBy)}
          items={["time", "mother", "line"].map((k) => [
            k,
            t(`g6.log.by.${k}`),
            k === "time" ? (
              <Clock key={k} size={13} />
            ) : k === "mother" ? (
              <Network key={k} size={13} />
            ) : (
              <Route key={k} size={13} />
            ),
          ])}
        />
        <ActivitySegments
          value={kind}
          small={false}
          onChange={change(setKind)}
          items={[
            "all",
            "created",
            "done",
            "relation",
            "changes",
            "activity",
            ...(showReminderKind || rawLive.some((event) => logCategory(event.kind) === "reminder")
              ? ["reminder"]
              : []),
          ].map((k) => [k, t(`g6.log.kind.${k}`)])}
        />
        <button
          type="button"
          className={`l-play ${paused ? "on" : ""}`}
          disabled={by !== "time" && !paused}
          onClick={() => setPaused(paused ? null : snapshot())}
        >
          {paused ? <Play size={14} /> : <Pause size={14} />}
          <span>{t(paused ? "g6.resume" : "g6.pause")}</span>
          {buffered > 0 && <i className="l-n">{activityNumber(buffered)}</i>}
        </button>
        {onFilterChange && (
          <div className="l-filters">
            <BoardFilterBar
              filters={filters}
              onFilterChange={(next) => {
                onFilterChange(next);
                setPaused(null);
                setPage(0);
                setPages({});
                setOpen(null);
              }}
              options={filterChoices}
              savedFilters={savedFilters}
            />
          </div>
        )}
      </div>
      {[...groups]
        .slice(
          Math.min(page, Math.max(0, Math.ceil(groups.size / 6) - 1)) * 6,
          Math.min(page, Math.max(0, Math.ceil(groups.size / 6) - 1)) * 6 + 6,
        )
        .map(([key, g]) => {
          // Resuming can shrink a group under an open page index; clamp once so the
          // slice, the shown rows and the pager agree.
          const rowPage = Math.min(
            Math.max(pages[key] ?? 0, 0),
            Math.max(0, Math.ceil(g.rows.length / 25) - 1),
          );
          return (
            <section className="l-g" key={key}>
              <h4>
                {g.agent && (
                  <BoardIdentityMark
                    id={g.agent}
                    product={g.agent}
                    label={activityAgentName(g.agent)}
                    size={18}
                  />
                )}
                {g.label}
                {g.subtitle && <small>{g.subtitle}</small>}
                <em>{activityNumber(g.rows.length)}</em>
              </h4>
              <div className="l-rows">
                {g.rows.slice(rowPage * 25, rowPage * 25 + 25).map((item) => {
                  const row = item.event,
                    id = JSON.stringify([row.source, row.uid, row.id]),
                    task = taskMap.get(JSON.stringify([row.source, row.uid])),
                    d = task?.["omnigent.ai:sourceDisplay"],
                    r = richMap.get(id)?.event,
                    actor = r?.agentId ?? row.actor?.split(/[@/]/)[0],
                    k = kinds[row.kind] ?? row.kind,
                    Icon = icons[k as keyof typeof icons] ?? Clock,
                    check = d?.checks?.find((c) => c.id === r?.checkId),
                    commits = eventCommits(d, r, row.time);
                  const other = d?.checks
                    ?.filter((c) => c.host !== check?.host)
                    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))[0];
                  return (
                    <Fragment key={id}>
                      <div
                        role="button"
                        tabIndex={0}
                        aria-expanded={open === id}
                        className={`lr lr-${k} ${open === id ? "is-open" : ""}`}
                        style={
                          {
                            "--lc": task ? colors.get(row.source) : undefined,
                          } as CSSProperties
                        }
                        onClick={() => {
                          setPaused(paused ?? snapshot());
                          setOpen(open === id ? null : id);
                        }}
                        onKeyDown={(e) => {
                          if (e.target !== e.currentTarget) return;
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            setPaused(paused ?? snapshot());
                            setOpen(open === id ? null : id);
                          }
                        }}
                      >
                        <span className="lr-t">{boardMoment(Date.parse(row.time), true)}</span>
                        <span className="lr-who">
                          <BoardIdentityMark
                            id={actor ?? r?.host ?? row.source}
                            label={
                              activityAgentName(actor, r?.host) ??
                              activitySourceName(row.source, task, sourceLabels)
                            }
                            product={actor === "ag" ? "antigravity" : actor}
                            size={24}
                          />
                        </span>
                        <span
                          className={`lr-ev ev-${k === "test" || k === "done" ? "green" : k === "claim" ? "blue" : k === "takeover" ? "violet" : "neutral"} ${check ? "v-" + check.verdict : ""}`}
                          title={activityEventLabel(k)}
                        >
                          <Icon size={14} />
                          <span>
                            {item.category === "changes" ? row.label : activityEventLabel(k)}
                          </span>
                        </span>
                        <span className="lr-main">
                          <b>
                            {task ? (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setPaused(paused ?? snapshot());
                                  onSelect(task);
                                }}
                              >
                                {activityTaskName(task)}
                              </button>
                            ) : (
                              t("g6.untitledTask")
                            )}
                          </b>
                          <span
                            className={`lt ${check ? "v-" + check.verdict : k === "commit" ? "mono" : ""}`}
                          >
                            {item.changeBreakdown?.length
                              ? `${row.label}: ${item.changeBreakdown.join(" · ")}`
                              : check
                                ? `${check.host} ${t("sessions.check." + check.verdict)}`
                                : k === "commit"
                                  ? (commits[0]?.subject ?? row.label ?? row.note)
                                  : `${activityAgentName(r?.agentId ?? row.actor, d?.actors?.find((a) => a.agentId === r?.agentId)?.label)} ${activityHistoryValue(activityEventLabel(k, row.label, row.note) ?? "")}`}
                          </span>
                        </span>
                        <span className="lr-sub">
                          {r?.workSeconds ? activityDuration(r.workSeconds) : ""}
                          {check
                            ? `${activityNumber(check.count)} · ${activityDuration(check.seconds ?? 0)} ${check.head ?? ""}`
                            : r?.host}
                          {commits.length > 0 &&
                            ` · ${activityNumber(commits.length)} ${t("g6.commits")}`}
                        </span>
                        <span className="lr-line">
                          <BoardIdentityMark
                            id={row.source}
                            color={colors.get(row.source)}
                            label={activitySourceName(row.source, task, sourceLabels)}
                            size={18}
                          />
                          <span>{activitySourceName(row.source, task, sourceLabels)}</span>
                          {task && activityTaskKey(task) && (
                            <code title={activityTaskKey(task)}>
                              {clipDisplayWidth(activityTaskKey(task)!)}
                            </code>
                          )}
                        </span>
                        <ChevronDown size={14} className="lr-chev" />
                      </div>
                      {open === id && (
                        <div className="lgd">
                          {item.changeBreakdown?.length ? (
                            <div className="lgd-changes">
                              <p>{item.changeBreakdown.join(" · ")}</p>
                              <ol>
                                {item.changes
                                  ?.slice((pages[id] ?? 0) * 25, (pages[id] ?? 0) * 25 + 25)
                                  .map((event) => {
                                    const original = event.rich;
                                    return (
                                      <li key={event.id}>
                                        <time>{boardMoment(Date.parse(event.time), true)}</time>
                                        {" · "}
                                        <b>{activityFieldName(event.field ?? event.kind, task)}</b>
                                        {event.label && (
                                          <span>
                                            {" · "}
                                            {activityHistoryValue(event.label)}
                                          </span>
                                        )}
                                        {event.actor && (
                                          <span>
                                            {" · "}
                                            {activityAgentName(event.actor)}
                                          </span>
                                        )}
                                        {event.from !== undefined && (
                                          <div>
                                            <small>{t("g6.changedFrom")}</small>
                                            <TaskBoardFoldText
                                              value={activityHistoryValue(event.from)}
                                            />
                                          </div>
                                        )}
                                        {event.to !== undefined && (
                                          <div>
                                            <small>{t("g6.changedTo")}</small>
                                            <TaskBoardFoldText
                                              value={activityHistoryValue(event.to)}
                                            />
                                          </div>
                                        )}
                                        {original && (
                                          <RichEventDetail
                                            display={original.task["omnigent.ai:sourceDisplay"]}
                                            event={original.event}
                                            time={event.time}
                                          />
                                        )}
                                        {event.note && (
                                          <span>
                                            {" · "}
                                            {activityHistoryValue(event.note)}
                                          </span>
                                        )}
                                      </li>
                                    );
                                  })}
                              </ol>
                              <ActivityPages
                                page={pages[id] ?? 0}
                                total={item.changes?.length ?? 0}
                                size={25}
                                onChange={(p) => setPages({ ...pages, [id]: p })}
                              />
                            </div>
                          ) : check ? (
                            <div className="dc-tiles">
                              <div>
                                <small>{other?.host ?? t("g6.otherHost")}</small>
                                <b>
                                  {other ? t("sessions.check." + other.verdict) : t("g6.noReceipt")}
                                </b>
                                {other && (
                                  <small>
                                    {activityNumber(other.count)}
                                    {"·"}
                                    {boardMoment(Date.parse(other.at))}
                                  </small>
                                )}
                              </div>
                              <div>
                                <small>{t("g6.finishedAt")}</small>
                                <b>{boardMoment(Date.parse(row.time))}</b>
                              </div>
                            </div>
                          ) : (
                            <RichEventDetail display={d} event={r} time={row.time} />
                          )}
                        </div>
                      )}
                    </Fragment>
                  );
                })}
                <ActivityPages
                  page={rowPage}
                  total={g.rows.length}
                  size={25}
                  onChange={(p) => setPages({ ...pages, [key]: p })}
                />
              </div>
            </section>
          );
        })}
      {!groups.size && <p>{t(narrowing ? "filter.noResults" : "activity.empty")}</p>}
      <ActivityPages page={page} total={groups.size} size={6} onChange={setPage} />
    </div>
  );
}
