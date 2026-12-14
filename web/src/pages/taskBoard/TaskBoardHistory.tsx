import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, ChevronDownIcon, HistoryIcon, SearchIcon, XIcon } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Segmented } from "@/components/ui/segmented";
import { boardExitProps } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import { useProjects } from "@/hooks/useConversations";
import { BoardAgentLogo, BoardIdentityMark, boardIdentityColor } from "./BoardIdentityMark";
import {
  activityDuration,
  activityMoney,
  activityNumber,
  ActivityPages,
  ActivitySegments,
} from "./TaskBoardActivityParts";
import { taskIdentity, type BoardTask, type TaskSource } from "./taskBoardData";
import { activityTaskKey, activityTaskName, boardMoment } from "./taskBoardPresentation";
import type { BoardSession } from "./taskBoardNative";
import { clipDisplayWidth } from "./taskBoardWidth";
import { summaryAmount, TaskBoardHistoryChart } from "./TaskBoardHistoryChart";
import {
  DAY_MS,
  DEFAULT_SUMMARY_PERIOD,
  defaultHistoryDirection,
  defaultHistorySort,
  emptyHistoryFilters,
  historyNeedsBound,
  historyPresets,
  historyRanges,
  historySortColumns,
  historyStates,
  historyTaskArchived,
  historyTaskEnd,
  localDayEnd,
  localDayStart,
  readAccountSpend,
  readHistoryOptions,
  readHistoryPage,
  readItemSessions,
  readProjectSummary,
  readProjectUsage,
  readSummaryCounts,
  readSummaryGroups,
  readSummaryTasks,
  summaryOutcomes,
  summaryPeriods,
  utcDay,
  type HistoryDirection,
  type HistoryFilters,
  type HistoryRequest,
  type HistorySort,
  type HistoryTask,
  type ProjectSummaryRow,
  type ProjectUsage,
  type SummaryOutcome,
  type SummaryPeriod,
} from "./taskBoardHistoryQuery";
import { formatDate, t } from "./taskBoardText";
import { useBoardTabState } from "./taskBoardTabState";
import "./taskBoardHistory.css";

type HistoryMode = "query" | "summary";

function useProjectLabels(sources: TaskSource[] | undefined) {
  const { data: projects } = useProjects();
  return useMemo(() => {
    const names = new Map<string, string>();
    for (const project of Array.isArray(projects) ? projects : [])
      if (project.id) names.set(project.id, project.name ?? project.id);
    for (const source of sources ?? []) names.set(`src:${source.id}`, source.name ?? source.id);
    return (key: string | undefined) =>
      !key ? t("tag.noProject") : (names.get(key) ?? key.replace(/^src:/, ""));
  }, [projects, sources]);
}

export interface HistoryScope {
  project?: string;
  group?: string;
  query?: string;
}

function scopeFilters(scope?: HistoryScope): HistoryFilters {
  return {
    ...emptyHistoryFilters,
    project: scope?.project ?? "",
    series: scope?.group ?? "",
    q: scope?.query ?? "",
  };
}

export function TaskBoardHistory({
  tasks,
  sources,
  now,
  onSelect,
  initialScope,
}: {
  tasks: BoardTask[];
  sources?: TaskSource[];
  now: number;
  onSelect: (task: BoardTask, contextTasks?: BoardTask[]) => void;
  initialScope?: HistoryScope;
}) {
  const scopeKey = JSON.stringify([
    initialScope?.project,
    initialScope?.group,
    initialScope?.query,
  ]);
  const hasScope = Boolean(initialScope?.project || initialScope?.group || initialScope?.query);
  const [mode, setMode] = useBoardTabState<HistoryMode>("history.mode", "query");
  const [request, setRequest] = useBoardTabState<HistoryRequest | null>("history.request", () =>
    hasScope
      ? { filters: scopeFilters(initialScope), anchoredAt: Date.now(), sort: "end", dir: "desc" }
      : null,
  );
  const [draft, setDraft] = useBoardTabState<HistoryFilters>("history.draft", () =>
    scopeFilters(initialScope),
  );
  const [appliedScope, setAppliedScope] = useBoardTabState("history.scope", scopeKey);
  useEffect(() => {
    if (appliedScope === scopeKey) return;
    setAppliedScope(scopeKey);
    if (!hasScope) return;
    const filters = scopeFilters(initialScope);
    setDraft(filters);
    setRequest({ filters, anchoredAt: Date.now(), sort: "end", dir: "desc" });
    setMode("query");
  }, [
    appliedScope,
    hasScope,
    initialScope,
    scopeKey,
    setAppliedScope,
    setDraft,
    setMode,
    setRequest,
  ]);
  const projectLabel = useProjectLabels(sources);
  const openProject = (project: string) => {
    const filters = { ...emptyHistoryFilters, project };
    setDraft(filters);
    setRequest({ filters, anchoredAt: Date.now(), sort: "end", dir: "desc" });
    setMode("query");
  };
  return (
    <div className="hq">
      <Segmented
        label={t("hq.mode")}
        value={mode}
        onChange={setMode}
        options={[
          {
            value: "query",
            label: (
              <>
                <SearchIcon className="size-4" />
                {t("hq.query")}
              </>
            ),
          },
          {
            value: "summary",
            label: (
              <>
                <HistoryIcon className="size-4" />
                {t("hq.summary")}
              </>
            ),
          },
        ]}
      />
      {mode === "query" ? (
        <HistoryQuery
          tasks={tasks}
          draft={draft}
          setDraft={setDraft}
          request={request}
          setRequest={setRequest}
          projectLabel={projectLabel}
          onSelect={onSelect}
        />
      ) : (
        <HistorySummary
          now={now}
          projectLabel={projectLabel}
          onProject={openProject}
          onSelect={onSelect}
        />
      )}
    </div>
  );
}

function summaryPercent(done: number, open: number) {
  return done + open > 0 ? Math.round((done / (done + open)) * 100) : 0;
}

function SummaryKpi({
  label,
  value,
  note,
  track,
  children,
}: {
  label: string;
  value: string;
  note?: string;
  track?: number;
  children?: React.ReactNode;
}) {
  return (
    <div className="hq-kpi">
      <span>{label}</span>
      <b>{value}</b>
      {track !== undefined && (
        <div className="hq-progress-track">
          <i style={{ width: `${Math.max(0, Math.min(100, track))}%` }} />
        </div>
      )}
      {children}
      {note ? <small className="hq-kpi-note">{note}</small> : null}
    </div>
  );
}

/** Daily closes of one project or series: bars plus a done / failed / cancelled ratio bar. */
function SummaryStrip({
  days,
  from,
  to,
  color,
  outcomes,
}: {
  days: { day: string; done: number; failed: number; cancelled: number }[];
  from: number;
  to: number;
  color: string;
  outcomes: SummaryOutcome[];
}) {
  const bucket = useRef<SVGSVGElement>(null);
  const [width, setWidth] = useState(220);
  useEffect(() => {
    const parent = bucket.current?.parentElement;
    if (!parent) return;
    const update = () => setWidth(Math.max(120, Math.min(360, parent.clientWidth)));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(parent);
    return () => observer.disconnect();
  }, []);
  const span = Math.max(1, to - from);
  const W = width,
    Y = 12,
    columns = Math.max(1, Math.floor(W / 4)),
    step = W / columns,
    bins = Array.from({ length: columns }, (_, index) => ({
      start: from + (index / columns) * span,
      amount: 0,
    }));
  for (const row of days) {
    const at = Date.parse(`${row.day}T00:00:00`);
    if (!Number.isFinite(at)) continue;
    const amount = summaryAmount(row, outcomes);
    if (!amount) continue;
    const bin = Math.max(0, Math.min(columns - 1, Math.floor(((at - from) / span) * columns)));
    bins[bin].amount += amount;
  }
  const max = Math.max(6, ...bins.map((bin) => bin.amount));
  const totals = days.reduce(
    (sum, row) => ({
      done: sum.done + row.done,
      failed: sum.failed + row.failed,
      cancelled: sum.cancelled + row.cancelled,
    }),
    { done: 0, failed: 0, cancelled: 0 },
  );
  const selected = {
    done: outcomes.includes("done") ? totals.done : 0,
    failed: outcomes.includes("failed") ? totals.failed : 0,
    cancelled: outcomes.includes("cancelled") ? totals.cancelled : 0,
  };
  const count = selected.done + selected.failed + selected.cancelled;
  return (
    <svg ref={bucket} className="s-strip" width={W} height={31} viewBox={`0 0 ${W} 31`}>
      <title>
        {t("g6.stripOutcome", {
          good: activityNumber(selected.done),
          warn: activityNumber(selected.failed),
          muted: activityNumber(selected.cancelled),
        })}
      </title>
      {bins.map((bin, index) =>
        bin.amount ? (
          <rect
            key={bin.start}
            x={index * step}
            y={Y - Math.sqrt(bin.amount / max) * 10}
            width={Math.max(1, step - 0.8)}
            height={Math.max(3, Math.sqrt(bin.amount / max) * 20)}
            fill={color}
          />
        ) : null,
      )}
      {[selected.done, selected.failed, selected.cancelled].map((amount, index, all) => (
        <rect
          key={["done", "failed", "cancelled"][index]}
          x={(all.slice(0, index).reduce((sum, value) => sum + value, 0) / Math.max(1, count)) * W}
          y={27}
          width={Math.max(0, (amount / Math.max(1, count)) * W - 1)}
          height={3}
          rx={1}
          fill={["var(--good)", "var(--warn)", "var(--fg3)"][index]}
        />
      ))}
    </svg>
  );
}

const SUMMARY_PERIOD_LABEL: Record<SummaryPeriod, string> = {
  7: "hq.period.7",
  28: "hq.period.28",
  84: "hq.period.84",
  182: "hq.period.182",
  365: "hq.period.365",
};

function SummaryCheckList<T extends string>({
  options,
  selected,
  onChange,
  label,
  title,
}: {
  options: { value: T; label: string; count?: number }[];
  selected: T[];
  onChange: (next: T[]) => void;
  label: string;
  title?: string;
}) {
  const [open, setOpen] = useState(false);
  const chosen = selected.filter((value) => options.some((option) => option.value === value));
  return (
    <div className="s-pick">
      <button
        type="button"
        className={`s-pick-btn ${chosen.length ? "has" : ""}`}
        aria-expanded={open}
        title={title}
        onClick={() => setOpen(!open)}
      >
        <span>{label}</span>
        <em>
          {chosen.length ? `${activityNumber(chosen.length)} / ` : ""}
          {activityNumber(options.length)}
        </em>
        <ChevronDownIcon size={13} />
      </button>
      {open && (
        <div className="s-pick-pop" role="group" aria-label={label}>
          <div className="s-pick-head">
            <button type="button" onClick={() => onChange([])}>
              {t("hq.all")}
            </button>
            <button type="button" onClick={() => setOpen(false)} aria-label={t("detail.close")}>
              <XIcon size={14} />
            </button>
          </div>
          {options.map((option) => (
            <button
              type="button"
              key={option.value}
              aria-pressed={chosen.includes(option.value)}
              className={chosen.includes(option.value) ? "on" : ""}
              onClick={() =>
                onChange(
                  chosen.includes(option.value)
                    ? chosen.filter((value) => value !== option.value)
                    : [...chosen, option.value],
                )
              }
            >
              <i className="s-check">{chosen.includes(option.value) ? "✓" : ""}</i>
              <span>{option.label}</span>
              {option.count !== undefined && <em>{activityNumber(option.count)}</em>}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/** A summary node id; JSON keeps a project key or task uid holding a pipe intact. */
function summaryNodeId(kind: "project" | "group" | "task", ...parts: string[]): string {
  return JSON.stringify([kind, ...parts]);
}

function parseSummaryNodeId(id: string): string[] | null {
  try {
    const parts: unknown = JSON.parse(id);
    return Array.isArray(parts) && parts.every((part) => typeof part === "string")
      ? (parts as string[])
      : null;
  } catch {
    return null;
  }
}

/** The ids enclosing a summary node, from the chain root down to its parent. */
function parentIds(id: string): string[] {
  const parts = parseSummaryNodeId(id);
  if (!parts) return [];
  if (parts[0] === "task")
    return [summaryNodeId("project", parts[1]), summaryNodeId("group", parts[1], parts[2])];
  if (parts[0] === "group") return [summaryNodeId("project", parts[1])];
  return [];
}

/** True when *open* names *id* or a node below it. */
function isBelow(open: string, id: string): boolean {
  const child = parseSummaryNodeId(open);
  const parent = parseSummaryNodeId(id);
  return Boolean(
    child &&
    parent &&
    child.length > parent.length &&
    parent.every((part, index) => child[index] === part),
  );
}

/** Series of one expanded project; loads its own read and pages 8 per screen. */
function ProjectGroups({
  project,
  from,
  to,
  color,
  outcomes,
  agents,
  openIds,
  toggle,
  projectLabel,
  onSelect,
}: {
  project: string;
  from: number;
  to: number;
  color: string;
  outcomes: SummaryOutcome[];
  agents: string[];
  openIds: string[];
  toggle: (id: string) => void;
  projectLabel: (key: string | undefined) => string;
  onSelect: (task: BoardTask, context?: BoardTask[]) => void;
}) {
  const groups = useQuery({
    queryKey: ["taskBoard", "summaryGroups", project, from, to],
    queryFn: () => readSummaryGroups(project, from, to),
    retry: false,
  });
  const [page, setPage] = useState(0);
  // A series filtered out by outcome still closes tasks elsewhere, so it must not
  // occupy a page slot; the selected outcome total decides whether it is shown.
  const visible = (groups.data?.groups ?? []).filter(
    (group) => !outcomes.length || summaryAmount(group, outcomes) > 0,
  );
  const size = 8;
  const current = Math.min(page, Math.max(0, Math.ceil(visible.length / size) - 1));
  return (
    <div className="h-sub s-sub">
      {groups.isError && (
        <p role="alert">
          {t("hq.groupsFailed")}{" "}
          <button type="button" onClick={() => void groups.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      {visible.slice(current * size, current * size + size).map((group) => {
        const id = summaryNodeId("group", project, group.group);
        const expanded = openIds.includes(id);
        const total = summaryAmount(group, outcomes);
        return (
          <div key={group.group} className={`s-series ${expanded ? "expanded" : ""}`}>
            <button
              type="button"
              className="s-series-row"
              aria-expanded={expanded}
              onClick={() => toggle(id)}
            >
              <BoardIdentityMark id={group.group} label={group.label ?? group.group} size={22} />
              <span className="s-name">
                <b>{group.label ?? group.group}</b>
                <small>
                  {projectLabel(project)}
                  {" · "}
                  {group.latest
                    ? formatDate(Date.parse(group.latest), {
                        month: "2-digit",
                        day: "2-digit",
                      })
                    : "—"}
                </small>
              </span>
              <span className="s-line">
                <SummaryStrip
                  days={group.days}
                  from={from}
                  to={to}
                  color={color}
                  outcomes={outcomes}
                />
              </span>
              <span className="s-num">
                <b>{activityNumber(total)}</b>
                <small className="s-split">
                  <i className="c-good">
                    {outcomes.length && !outcomes.includes("done") ? 0 : group.done}
                  </i>
                  <i className="c-warn">
                    {outcomes.length && !outcomes.includes("failed") ? 0 : group.failed}
                  </i>
                  <i className="c-mut">
                    {outcomes.length && !outcomes.includes("cancelled") ? 0 : group.cancelled}
                  </i>
                </small>
              </span>
              <span className="h-act">
                <i className="chev">
                  <ChevronDownIcon size={14} />
                </i>
              </span>
            </button>
            {expanded && (
              <SeriesTasks
                project={project}
                group={group.group}
                from={from}
                to={to}
                outcomes={outcomes}
                agents={agents}
                openIds={openIds}
                toggle={toggle}
                onSelect={onSelect}
              />
            )}
          </div>
        );
      })}
      {groups.isSuccess && !visible.length && <p className="hq-empty">{t("hq.noGroups")}</p>}
      <ActivityPages page={current} total={visible.length} size={size} onChange={setPage} />
    </div>
  );
}

/** Closed tasks of one series; the agent filter narrows this list only. */
function SeriesTasks({
  project,
  group,
  from,
  to,
  outcomes,
  agents,
  openIds,
  toggle,
  onSelect,
}: {
  project: string;
  group: string;
  from: number;
  to: number;
  outcomes: SummaryOutcome[];
  agents: string[];
  openIds: string[];
  toggle: (id: string) => void;
  onSelect: (task: BoardTask, context?: BoardTask[]) => void;
}) {
  const { data, isError, isSuccess, refetch } = useQuery({
    queryKey: ["taskBoard", "summaryTasks", project, group, from, to],
    queryFn: () => readSummaryTasks(project, group, from, to),
    retry: false,
  });
  const [page, setPage] = useState(0);
  const tasks = (data?.entries ?? []).filter(
    (task) =>
      (!outcomes.length || outcomes.includes(outcomeOf(task))) &&
      (!agents.length ||
        (task["omnigent.ai:workedBy"] ?? []).some(
          (worked) => worked.agent && agents.includes(worked.agent),
        )),
  );
  const size = 10;
  const current = Math.min(page, Math.max(0, Math.ceil(tasks.length / size) - 1));
  return (
    <div className="s-tasks">
      {isError && (
        <p role="alert">
          {t("hq.tasksFailed")}{" "}
          <button type="button" onClick={() => void refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      {tasks.slice(current * size, current * size + size).map((task) => {
        const id = summaryNodeId("task", project, group, taskIdentity(task));
        const expanded = openIds.includes(id);
        const source = task["omnigent.ai:source"] ?? "";
        const span = workSpan(task);
        return (
          <div key={id} className={`s-task ${expanded ? "expanded" : ""}`}>
            <button
              type="button"
              className="s-task-row"
              aria-expanded={expanded}
              onClick={() => toggle(id)}
            >
              <span className={`s-dot o-${dotOf(task)}`} />
              <span className="s-title">
                {activityTaskKey(task) ? <code>{activityTaskKey(task)}</code> : null}
                {activityTaskName(task)}
                <small>
                  {"· "}
                  {t(`hq.outcome.${outcomeOf(task)}`)}
                  {" · "}
                  {taskEndMoment(task)}
                </small>
              </span>
              <span className="s-agents">
                {[
                  ...new Set(
                    (task["omnigent.ai:workedBy"] ?? [])
                      .map((worked) => worked.agent ?? "")
                      .filter(Boolean),
                  ),
                ].map((agent) => (
                  <BoardAgentLogo key={agent} id={agent} size={15} />
                ))}
              </span>
              <span className="s-dur">{activityDuration(span)}</span>
              <span className="h-act">
                <i className="chev">
                  <ChevronDownIcon size={14} />
                </i>
              </span>
            </button>
            {expanded && (
              <div className="s-task-panel">
                {task.uid ? <TaskSessions source={source} uid={task.uid} /> : null}
                <button
                  type="button"
                  className="s-open-task"
                  onClick={() => onSelect(task, data?.entries ?? [])}
                >
                  {t("hq.openTask")}
                </button>
              </div>
            )}
          </div>
        );
      })}
      {isSuccess && !tasks.length && <p className="hq-empty">{t("g6.noRecords")}</p>}
      {data?.truncated && <p className="hq-hint">{t("hq.tasksTruncated")}</p>}
      <ActivityPages page={current} total={tasks.length} size={size} onChange={setPage} />
    </div>
  );
}

/**
 * Sessions that worked one task: the task's work span, plus host, agent and price
 * from the board's authorized session list. Token totals are not read here: the
 * task's spans come from a report and authorize nothing on their own.
 */
function TaskSessions({ source, uid }: { source: string; uid: string }) {
  const queryClient = useQueryClient();
  const { data, isError, isSuccess, refetch } = useQuery({
    queryKey: ["taskBoard", "summarySessions", source, uid],
    queryFn: () => readItemSessions(source, uid),
    retry: false,
  });
  // Read the board's authorized session list from the cache without installing a
  // second observer: a no-op query function would replace those rows on invalidation.
  const board = queryClient.getQueryData<{ rows: BoardSession[]; startedAt: number }>([
    "taskBoard",
    "sessions",
  ]);
  const sessionById = new Map((board?.rows ?? []).map((session) => [session.id, session]));
  const [page, setPage] = useState(0);
  const rows = data?.sessions ?? [];
  const size = 8;
  const current = Math.min(page, Math.max(0, Math.ceil(rows.length / size) - 1));
  return (
    <div className="s-sessions">
      {isError && (
        <p role="alert">
          {t("hq.sessionsFailed")}{" "}
          <button type="button" onClick={() => void refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      {rows.slice(current * size, current * size + size).map((session) => {
        const start = Date.parse(session.firstAt),
          end = Date.parse(session.lastAt);
        const known = sessionById.get(session.session);
        return (
          <div className="s-session" key={session.session}>
            {known?.agent_id ? (
              <BoardAgentLogo id={known.agent_id} size={18} />
            ) : (
              <BoardIdentityMark id={session.session} label={session.session} size={18} />
            )}
            <span className="s-span" title={known?.title ?? session.session}>
              {boardMoment(start)} {t("g6.to")} {boardMoment(end)}
            </span>
            <span className="s-dur">{activityDuration(Math.max(0, (end - start) / 1000))}</span>
            <span className="s-host" title={known?.host_id ?? undefined}>
              {known?.host_id ? known.host_id.slice(0, 8) : "—"}
            </span>
            <span className="s-cost">
              {known?.total_cost_usd === undefined || known.total_cost_usd === null
                ? "—"
                : activityMoney(known.total_cost_usd)}
            </span>
            <Link {...boardExitProps()} to={`/c/${encodeURIComponent(session.session)}`}>
              <ArrowUpRight size={14} />
            </Link>
          </div>
        );
      })}
      {isSuccess && !rows.length && <p className="hq-empty">{t("g6.noNodes")}</p>}
      {data?.truncated && <p className="hq-hint">{t("hq.sessionsTruncated")}</p>}
      <ActivityPages page={current} total={rows.length} size={size} onChange={setPage} />
    </div>
  );
}

const outcomeOf = (task: HistoryTask): SummaryOutcome =>
  task.progress === "completed" ? "done" : task.progress === "failed" ? "failed" : "cancelled";

const dotOf = (task: HistoryTask) =>
  task.progress === "completed" ? "good" : task.progress === "failed" ? "warn" : "muted";

function taskEndMoment(task: HistoryTask) {
  const end = historyTaskEnd(task, "closed") ?? task.updated;
  return end ? boardMoment(Date.parse(end)) : "—";
}

/** Seconds covered by the task's workedBy spans. */
function workSpan(task: HistoryTask) {
  return (task["omnigent.ai:workedBy"] ?? []).reduce((sum, worked) => {
    const start = Date.parse(worked.from),
      end = worked.to ? Date.parse(worked.to) : Date.now();
    return Number.isFinite(start) && Number.isFinite(end)
      ? sum + Math.max(0, (end - start) / 1000)
      : sum;
  }, 0);
}

function HistorySummary({
  now,
  projectLabel,
  onProject,
  onSelect,
}: {
  now: number;
  projectLabel: (key: string | undefined) => string;
  onProject: (project: string) => void;
  onSelect: (task: BoardTask, context?: BoardTask[]) => void;
}) {
  const [period, setPeriod] = useBoardTabState<SummaryPeriod>(
    "history.summary.period",
    DEFAULT_SUMMARY_PERIOD,
  );
  const [custom, setCustom] = useBoardTabState<[number, number] | null>(
    "history.summary.range",
    null,
  );
  const [projects, setProjects] = useBoardTabState<string[]>("history.summary.projects", []);
  const [outcomes, setOutcomes] = useBoardTabState<SummaryOutcome[]>(
    "history.summary.outcomes",
    [],
  );
  const [cost, setCost] = useBoardTabState<"all" | "priced" | "10" | "50">(
    "history.summary.cost",
    "all",
  );
  const [sort, setSort] = useBoardTabState<"recent" | "cost" | "time" | "size">(
    "history.summary.sort",
    "recent",
  );
  const [openIds, setOpenIds] = useBoardTabState<string[]>("history.summary.open", []);
  const [page, setPage] = useBoardTabState<number>("history.summary.page", 0);
  const [agents, setAgents] = useBoardTabState<string[]>("history.summary.agents", []);

  const range = custom ?? [localDayStart(now - (period - 1) * DAY_MS), localDayEnd(now)];
  const [from, to] = range;
  const counts = useQuery({
    queryKey: ["taskBoard", "summaryCounts", from, to],
    queryFn: () => readSummaryCounts(from, to, { includeGroups: true }),
    retry: false,
  });
  const summary = useQuery({
    queryKey: ["taskBoard", "historySummary"],
    queryFn: readProjectSummary,
    retry: false,
    staleTime: 60_000,
  });
  const usage = useQuery({
    queryKey: ["taskBoard", "projectUsage", utcDay(from), utcDay(to - 1)],
    queryFn: () => readProjectUsage(utcDay(from), utcDay(to - 1)),
    retry: false,
  });
  const spend = useQuery({
    queryKey: ["taskBoard", "accountSpend", utcDay(from), utcDay(to - 1)],
    queryFn: () => readAccountSpend(utcDay(from), utcDay(to - 1)),
    retry: false,
  });
  const agentOptions = useQuery({
    queryKey: ["taskBoard", "historyOptions"],
    queryFn: readHistoryOptions,
    retry: false,
    staleTime: 300_000,
  });

  const usageByProject = new Map<string, ProjectUsage>(
    (usage.data?.projects ?? []).map((row) => [row.project_id, row]),
  );
  const summaryByProject = new Map<string, ProjectSummaryRow>(
    (summary.data?.projects ?? []).map((row) => [row.project, row]),
  );
  const chosen = (project: string) => !projects.length || projects.includes(project);
  const amount = (row: { done: number; failed: number; cancelled: number }) =>
    outcomes.length ? summaryAmount(row, outcomes) : row.done + row.failed + row.cancelled;

  const rows = (counts.data?.projects ?? [])
    .filter((row) => chosen(row.project))
    .map((row) => {
      const days = (counts.data?.days ?? []).filter(
        (day) =>
          day.project === row.project && (!outcomes.length || summaryAmount(day, outcomes) > 0),
      );
      const current = usageByProject.get(row.project);
      const lifetime = summaryByProject.get(row.project);
      // The rollup has no explicit pricing flag and a token-only turn stores no cost,
      // so recorded spend is the only evidence: a running-time-only row is unpriced.
      const priced = (current?.cost_usd ?? 0) > 0;
      return {
        project: row.project,
        closed: amount(row),
        // The row's split follows the outcome filter, like its total.
        done: outcomes.length && !outcomes.includes("done") ? 0 : row.done,
        failed: outcomes.length && !outcomes.includes("failed") ? 0 : row.failed,
        cancelled: outcomes.length && !outcomes.includes("cancelled") ? 0 : row.cancelled,
        groups: row.groups,
        days,
        firstDay: days[0]?.day ?? null,
        lastDay: days.at(-1)?.day ?? null,
        cost: current?.cost_usd ?? 0,
        seconds: current?.active_seconds ?? 0,
        priced,
        allDone: lifetime?.done ?? 0,
        allOpen: lifetime?.open ?? 0,
        firstAt: lifetime?.firstAt ? Date.parse(lifetime.firstAt) : null,
        lastDoneAt: lifetime?.lastDoneAt ? Date.parse(lifetime.lastDoneAt) : null,
        latest: row.latest,
      };
    })
    .filter((row) => {
      if (cost === "all") return true;
      if (cost === "priced") return row.priced;
      return row.priced && row.cost >= Number(cost);
    })
    .sort((a, b) =>
      sort === "cost"
        ? b.cost - a.cost
        : sort === "time"
          ? b.seconds - a.seconds
          : sort === "size"
            ? b.closed - a.closed
            : (Date.parse(b.latest ?? "") || 0) - (Date.parse(a.latest ?? "") || 0) ||
              b.closed - a.closed,
    );

  const totals = rows.reduce(
    (sum, row) => ({
      closed: sum.closed + row.closed,
      done: sum.done + row.done,
      failed: sum.failed + row.failed,
      cancelled: sum.cancelled + row.cancelled,
      groups: sum.groups + row.groups,
      seconds: sum.seconds + row.seconds,
      cost: sum.cost + row.cost,
    }),
    { closed: 0, done: 0, failed: 0, cancelled: 0, groups: 0, seconds: 0, cost: 0 },
  );
  const shown = {
    done: outcomes.length ? (outcomes.includes("done") ? totals.done : 0) : totals.done,
    failed: outcomes.length ? (outcomes.includes("failed") ? totals.failed : 0) : totals.failed,
    cancelled: outcomes.length
      ? outcomes.includes("cancelled")
        ? totals.cancelled
        : 0
      : totals.cancelled,
  };
  // All-time progress covers every lifetime record of the selected projects, not
  // only the projects with a close in this period.
  const lifetimeRows = (summary.data?.projects ?? []).filter((row) => chosen(row.project));
  const lifetime = {
    done: lifetimeRows.reduce((sum, row) => sum + row.done, 0),
    open: lifetimeRows.reduce((sum, row) => sum + row.open, 0),
  };
  const progress = summaryPercent(lifetime.done, lifetime.open);
  const pageCount = Math.max(0, Math.ceil(rows.length / 10));
  const current = Math.min(page, Math.max(0, pageCount - 1));
  const missingProjects = !counts.isSuccess || !summary.isSuccess;
  const projectOptions = [
    ...new Map(
      [
        ...(counts.data?.projects ?? []),
        ...(summary.data?.projects ?? []).map((row) => ({
          project: row.project,
          closed: row.done + row.open + row.cancelled,
        })),
      ].map((row) => [row.project, row]),
    ).values(),
  ]
    .sort((a, b) => b.closed - a.closed || a.project.localeCompare(b.project))
    .map((row) => ({
      value: row.project,
      label: projectLabel(row.project),
      count: row.closed,
    }));
  const outcomeOptions: { value: SummaryOutcome; label: string; count: number }[] = [
    { value: "done", label: t("hq.outcome.done"), count: totals.done },
    { value: "failed", label: t("hq.outcome.failed"), count: totals.failed },
    { value: "cancelled", label: t("hq.outcome.cancelled"), count: totals.cancelled },
  ];
  // Keep the ancestor chain expanded: a series' task read only mounts while its
  // project is open, and collapsing a parent drops everything below it.
  const descendants = (id: string) => openIds.filter((open) => isBelow(open, id));
  const toggle = (id: string) => {
    if (openIds.includes(id)) {
      setOpenIds(openIds.filter((open) => open !== id && !descendants(id).includes(open)));
      return;
    }
    setOpenIds([...new Set([...openIds, ...parentIds(id), id])]);
  };
  const setRange = (next: [number, number]) => {
    setCustom(next);
    setOpenIds([]);
    setPage(0);
  };
  const resetPeriod = (days: SummaryPeriod) => {
    setPeriod(days);
    setCustom(null);
    setOpenIds([]);
    setPage(0);
  };
  const usagePending = usage.isPending;
  const spendPending = spend.isPending;
  const usageReady = usage.isSuccess && usage.data !== null;
  const knownSeconds = usageReady;
  const agentList = [...new Set([...(agentOptions.data?.agents ?? []), ...agents])].sort();
  const note = `${activityNumber(rows.length)} ${t("hq.col.projects")} · ${activityNumber(totals.groups)} ${t("hq.groups")}`;
  return (
    <section className="hq-summary" aria-label={t("hq.summary")}>
      {(counts.isError || summary.isError || usage.isError || spend.isError) && (
        <p role="alert">
          {t("hq.summaryFailed")}{" "}
          <button
            type="button"
            onClick={() => {
              void counts.refetch();
              void summary.refetch();
              void usage.refetch();
              void spend.refetch();
            }}
          >
            {t("board.retry")}
          </button>
        </p>
      )}
      <div className="s-range">
        <b>
          {formatDate(from, { month: "long", day: "numeric" })} {t("g6.to")}{" "}
          {formatDate(to - 1, { month: "long", day: "numeric" })}
        </b>
        <ActivitySegments
          value={String(period)}
          items={summaryPeriods.map((days) => [String(days), t(SUMMARY_PERIOD_LABEL[days])])}
          onChange={(value) => resetPeriod(Number(value) as SummaryPeriod)}
        />
        {custom && (
          <button
            type="button"
            className="s-range-chip"
            title={t("hq.customRangeHint")}
            onClick={() => resetPeriod(period)}
          >
            {t("hq.customRange")} {formatDate(from, { month: "2-digit", day: "2-digit" })}
            {" – "}
            {formatDate(to - 1, { month: "2-digit", day: "2-digit" })} <XIcon size={12} />
          </button>
        )}
      </div>
      <div className="hq-kpis s-kpis">
        <SummaryKpi
          label={t("hq.col.tasks")}
          value={activityNumber(shown.done + shown.failed + shown.cancelled)}
          note={note}
        >
          <small className="s-split">
            <i className="c-good">
              {t("hq.outcome.done")} {activityNumber(shown.done)}
            </i>
            <i className="c-warn">
              {t("hq.outcome.failed")} {activityNumber(shown.failed)}
            </i>
            <i className="c-mut">
              {t("hq.outcome.cancelled")} {activityNumber(shown.cancelled)}
            </i>
          </small>
        </SummaryKpi>
        <SummaryKpi
          label={`${t("hq.col.progress")} ${t("hq.allTime")}`}
          value={`${progress}%`}
          track={progress}
          note={`${t("hq.outcome.done")} ${activityNumber(lifetime.done)} · ${t("hq.open")} ${activityNumber(lifetime.open)}`}
        />
        <SummaryKpi
          label={t("hq.col.time")}
          value={usagePending ? "…" : usageReady ? activityDuration(totals.seconds) : "—"}
          note={t("hq.kpi.time")}
        />
        <SummaryKpi
          label={`${t("hq.col.cost")} ${t("hq.estimate")}`}
          value={usagePending ? "…" : usageReady ? activityMoney(totals.cost) : "—"}
          note={t("hq.kpi.cost")}
        />
        <SummaryKpi
          label={`${t("hq.allAccounts")} ${t("hq.estimate")}`}
          value={spendPending ? "…" : spend.data ? activityMoney(spend.data.cost_usd) : "—"}
          note={t("hq.kpi.accounts")}
        />
      </div>
      {usage.isSuccess && usage.data === null && <p className="hq-note">{t("hq.usageMissing")}</p>}
      {usage.data?.truncated && <p className="hq-note">{t("hq.usageTruncated")}</p>}
      {spend.isSuccess && spend.data === null && (
        <p className="hq-note">{t("hq.accountSpendMissing")}</p>
      )}
      {summary.isError && (
        <p role="alert">
          {t("hq.summaryFailed")}{" "}
          <button type="button" onClick={() => void summary.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      <TaskBoardHistoryChart
        now={now}
        firstAt={rows.length ? Math.min(...rows.map((row) => row.firstAt ?? now)) : null}
        from={from}
        to={to}
        outcomes={outcomes.length ? outcomes : [...summaryOutcomes]}
        selectedProjects={projects}
        projectLabel={projectLabel}
        projectColor={(project) => boardIdentityColor(project)}
        onProject={(project) => setProjects(project ? [project] : [])}
        onRange={(nextFrom, nextTo) => setRange([localDayStart(nextFrom), localDayEnd(nextTo - 1)])}
      />
      <div className="s-filters">
        <SummaryCheckList
          label={t("hq.col.projects")}
          options={projectOptions}
          selected={projects}
          onChange={(next) => {
            setProjects(next);
            setPage(0);
          }}
        />
        <SummaryCheckList
          label={t("hq.state")}
          options={outcomeOptions}
          selected={outcomes}
          onChange={setOutcomes}
        />
        {agentList.length ? (
          <SummaryCheckList
            label={t("hq.agent")}
            title={t("hq.agentHint")}
            options={agentList.map((agent) => ({ value: agent, label: agent }))}
            selected={agents}
            onChange={setAgents}
          />
        ) : null}
        <span className="f-sep" />
        <span className="f-l">{t("g6.cost")}</span>
        <ActivitySegments
          value={cost}
          items={[
            ["all", t("g6.cost.all")],
            ["priced", t("g6.cost.priced")],
            ["10", t("g6.cost.10")],
            ["50", t("g6.cost.50")],
          ]}
          onChange={(value) => {
            setCost(value as typeof cost);
            setPage(0);
          }}
        />
        <span className="f-sep" />
        <span className="f-l">{t("g6.sort")}</span>
        <ActivitySegments
          value={sort}
          items={[
            ["recent", t("g6.sort.recent")],
            ["cost", t("g6.sort.cost")],
            ["time", t("g6.sort.time")],
            ["size", t("g6.sort.size")],
          ]}
          onChange={(value) => {
            setSort(value as typeof sort);
            setPage(0);
          }}
        />
        {(projects.length || outcomes.length || cost !== "all") && (
          <button
            type="button"
            className="s-clear"
            onClick={() => {
              setProjects([]);
              setOutcomes([]);
              setCost("all");
              setPage(0);
            }}
          >
            {t("g6.clear")}
          </button>
        )}
      </div>
      <div className="s-list">
        <div className="s-list-head">
          <h3>
            {t("hq.projectCount", {
              count: activityNumber(rows.length),
            })}
          </h3>
          <span>{t("g6.hierarchyHint", { count: activityNumber(totals.closed) })}</span>
        </div>
        <div className="s-cols" aria-hidden="true">
          <span />
          <span>{t("hq.col.project")}</span>
          <span className="s-axis">
            <em>{from ? formatDate(from, { month: "2-digit", day: "2-digit" }) : ""}</em>
            <em>{t("hq.stripLegend")}</em>
            <em>{formatDate(to - 1, { month: "2-digit", day: "2-digit" })}</em>
          </span>
          <span>{t("hq.col.tasks")}</span>
          <span>
            {t("hq.col.progress")} {t("hq.allTime")}
          </span>
          <span>{t("hq.col.time")}</span>
          <span>{t("hq.col.cost")}</span>
          <span>{t("hq.col.lastDone")}</span>
          <span />
        </div>
        {rows.slice(current * 10, current * 10 + 10).map((row) => {
          const id = summaryNodeId("project", row.project);
          const expanded = openIds.includes(id);
          const percent = summaryPercent(row.allDone, row.allOpen);
          const color = boardIdentityColor(row.project);
          return (
            <section key={row.project} className={`s-project ${expanded ? "expanded" : ""}`}>
              <div className="s-row" onClick={() => toggle(id)}>
                <span className="s-bullet" style={{ background: color }}>
                  {projectLabel(row.project).slice(0, 1).toUpperCase()}
                </span>
                <span className="s-name">
                  <b>{projectLabel(row.project)}</b>
                  <small>
                    {t("hq.workedDays", {
                      count: activityNumber(
                        Math.max(1, Math.round((now - (row.firstAt ?? now)) / DAY_MS)),
                      ),
                    })}{" "}
                    {"· "}
                    {t("hq.groupsCount", { count: activityNumber(row.groups) })}
                    {" · "}
                    {row.firstDay
                      ? `${row.firstDay.slice(5)} ${t("g6.to")} ${row.lastDay?.slice(5)}`
                      : "—"}
                  </small>
                </span>
                <span className="s-line">
                  <SummaryStrip
                    days={row.days}
                    from={from}
                    to={to}
                    color={color}
                    outcomes={outcomes.length ? outcomes : [...summaryOutcomes]}
                  />
                </span>
                <span className="s-num">
                  <b>{activityNumber(row.closed)}</b>
                  <small className="s-split">
                    <i className="c-good">{row.done}</i>
                    <i className="c-warn">{row.failed}</i>
                    <i className="c-mut">{row.cancelled}</i>
                  </small>
                </span>
                <span className="hq-progress" title={t("hq.progressHint")}>
                  <span className="hq-progress-track">
                    <i style={{ width: `${percent}%` }} />
                  </span>
                  <span className="hq-progress-value">{t("hq.progressValue", { percent })}</span>
                </span>
                <span className="s-num">
                  <b className="s-small">{knownSeconds ? activityDuration(row.seconds) : "—"}</b>
                </span>
                <span className="s-num">
                  <b className="s-small">{row.priced ? activityMoney(row.cost) : "—"}</b>
                </span>
                <span className="s-last">{row.lastDoneAt ? boardMoment(row.lastDoneAt) : "—"}</span>
                <span className="h-act">
                  {row.project ? (
                    <button
                      type="button"
                      title={t("hq.openProject")}
                      aria-label={t("hq.openProject")}
                      onClick={(event) => {
                        event.stopPropagation();
                        onProject(row.project);
                      }}
                    >
                      <SearchIcon size={14} />
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="s-expand"
                    aria-label={t("hq.toggleProject")}
                    aria-expanded={expanded}
                    onClick={(event) => {
                      event.stopPropagation();
                      toggle(id);
                    }}
                  >
                    <i className="chev">
                      <ChevronDownIcon size={14} />
                    </i>
                  </button>
                </span>
                <span className="m-meta">
                  <span>{knownSeconds ? activityDuration(row.seconds) : "—"}</span>
                  <span>{row.priced ? activityMoney(row.cost) : "—"}</span>
                  <span>{row.lastDoneAt ? boardMoment(row.lastDoneAt) : ""}</span>
                </span>
              </div>
              {expanded && (
                <ProjectGroups
                  project={row.project}
                  from={from}
                  to={to}
                  color={color}
                  outcomes={outcomes.length ? outcomes : [...summaryOutcomes]}
                  agents={agents}
                  openIds={openIds}
                  toggle={toggle}
                  projectLabel={projectLabel}
                  onSelect={onSelect}
                />
              )}
            </section>
          );
        })}
        {!rows.length && !missingProjects && <p className="hq-empty">{t("hq.noProjects")}</p>}
        <ActivityPages page={current} total={rows.length} size={10} onChange={setPage} />
        <p className="hq-note">{t("hq.scopeNote")}</p>
        {missingProjects && (
          <p className="hq-note" role="status">
            {t("hq.loading")}
          </p>
        )}
      </div>
    </section>
  );
}

function HistoryQuery({
  tasks,
  draft,
  setDraft,
  request,
  setRequest,
  projectLabel,
  onSelect,
}: {
  tasks: BoardTask[];
  draft: HistoryFilters;
  setDraft: (filters: HistoryFilters) => void;
  request: HistoryRequest | null;
  setRequest: (request: HistoryRequest) => void;
  projectLabel: (key: string | undefined) => string;
  onSelect: (task: BoardTask, contextTasks?: BoardTask[]) => void;
}) {
  const [cursorState, setCursorState] = useBoardTabState<{
    request: HistoryRequest | null;
    cursors: (string | undefined)[];
  }>("history.cursors", { request, cursors: [undefined] });
  const cursors = cursorState.request === request ? cursorState.cursors : [undefined];
  const setCursors = (next: (string | undefined)[]) => setCursorState({ request, cursors: next });
  const [pageSort, setPageSort] = useBoardTabState<"title" | "state" | null>("history.sort", null);
  const [optionsRequested, setOptionsRequested] = useBoardTabState(
    "history.optionsRequested",
    false,
  );
  const [summaryRequested, setSummaryRequested] = useBoardTabState(
    "history.summaryRequested",
    false,
  );
  const page = cursors.length - 1;
  const cachedSummary = useQueryClient().getQueryData<{ projects: ProjectSummaryRow[] }>([
    "taskBoard",
    "historySummary",
  ]);
  const summaryOptions = useQuery({
    queryKey: ["taskBoard", "historySummary"],
    queryFn: readProjectSummary,
    enabled: summaryRequested,
    retry: false,
    staleTime: 60_000,
  });
  const options = useQuery({
    queryKey: ["taskBoard", "historyOptions"],
    queryFn: readHistoryOptions,
    enabled: optionsRequested || request !== null,
    retry: false,
    staleTime: 60_000,
  });
  const result = useQuery({
    queryKey: ["taskBoard", "historySearch", request, cursors[page]],
    queryFn: () => readHistoryPage(request!, cursors[page]),
    enabled: request !== null,
    retry: false,
  });
  const submit = (filters: HistoryFilters, sort?: HistorySort, dir?: HistoryDirection) => {
    setDraft(filters);
    if (historyNeedsBound(filters)) return;
    const nextSort = sort ?? defaultHistorySort(filters);
    setCursors([undefined]);
    setPageSort(null);
    setRequest({
      filters,
      anchoredAt: Date.now(),
      sort: nextSort,
      dir: dir ?? defaultHistoryDirection(nextSort),
    });
  };
  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    submit(draft);
  };
  const sortBy = (column: HistorySort) => {
    if (!request) return;
    const dir =
      request.sort === column
        ? request.dir === "asc"
          ? "desc"
          : "asc"
        : defaultHistoryDirection(column);
    submit(request.filters, column, dir);
  };
  const projectKeys = [
    ...new Set(
      [
        ...(summaryOptions.data?.projects ?? cachedSummary?.projects ?? []).map(
          (row) => row.project,
        ),
        ...tasks.map((task) => (task as HistoryTask)["omnigent.ai:project"]),
        draft.project,
      ].filter((key): key is string => Boolean(key)),
    ),
  ].sort((a, b) => projectLabel(a).localeCompare(projectLabel(b)));
  const seriesIds = [
    ...new Set(
      [
        ...(options.data?.series ?? []),
        ...tasks
          .filter(
            (task) =>
              !draft.project || (task as HistoryTask)["omnigent.ai:project"] === draft.project,
          )
          .map((task) => task["omnigent.ai:group"]?.id),
        draft.series,
      ].filter((id): id is string => Boolean(id)),
    ),
  ].sort();
  const entries = useMemo(() => {
    const rows = [...(result.data?.entries ?? [])];
    if (pageSort === "title")
      rows.sort((a, b) => activityTaskName(a).localeCompare(activityTaskName(b)));
    if (pageSort === "state")
      rows.sort((a, b) => (a.progress ?? "").localeCompare(b.progress ?? ""));
    return rows;
  }, [result.data, pageSort]);
  const state = request?.filters.state ?? draft.state;
  const select = (task: HistoryTask) => onSelect(task, entries);
  const update = (patch: Partial<HistoryFilters>) => setDraft({ ...draft, ...patch });
  const filterSelect = (
    name: keyof HistoryFilters,
    label: string,
    values: [string, string][],
    onOpen?: () => void,
  ) => (
    <label className="hq-field">
      <span className="sr-only">{label}</span>
      <select
        aria-label={label}
        value={draft[name]}
        onFocus={onOpen}
        onPointerDown={onOpen}
        onChange={(event) => update({ [name]: event.target.value } as Partial<HistoryFilters>)}
      >
        {values.map(([value, text]) => (
          <option key={value} value={value}>
            {text}
          </option>
        ))}
      </select>
    </label>
  );
  const sortHeader = (column: HistorySort, label: string) => (
    <th
      scope="col"
      aria-sort={
        request?.sort === column ? (request.dir === "asc" ? "ascending" : "descending") : "none"
      }
    >
      <button type="button" className="hq-sort" onClick={() => sortBy(column)}>
        {label}
        {request?.sort === column ? (request.dir === "asc" ? " ▲" : " ▼") : ""}
      </button>
    </th>
  );
  const pageHeader = (column: "title" | "state", label: string) => (
    <th scope="col">
      <button
        type="button"
        className="hq-sort"
        title={t("hq.pageSortHint")}
        onClick={() => setPageSort(pageSort === column ? null : column)}
      >
        {label}
        {pageSort === column ? " ·" : ""}
      </button>
    </th>
  );
  const hasTerm = Boolean(request?.filters.q.trim());
  return (
    <section className="hq-query" aria-label={t("hq.query")}>
      <form className="hq-form" role="search" onSubmit={onSubmit}>
        <div className="hq-search">
          <SearchIcon className="size-4" aria-hidden />
          <input
            type="search"
            aria-label={t("hq.searchLabel")}
            placeholder={t("hq.searchPlaceholder")}
            value={draft.q}
            maxLength={200}
            onChange={(event) => update({ q: event.target.value })}
          />
          <button type="submit" className="hq-run">
            {t("hq.run")}
          </button>
        </div>
        <div className="hq-filters">
          {filterSelect(
            "project",
            t("hq.col.project"),
            [
              ["", t("hq.allProjects")],
              ...projectKeys.map((key) => [key, projectLabel(key)] as [string, string]),
            ],
            () => setSummaryRequested(true),
          )}
          {filterSelect(
            "series",
            t("hq.series"),
            [["", t("hq.allSeries")], ...seriesIds.map((id) => [id, id] as [string, string])],
            () => setOptionsRequested(true),
          )}
          {filterSelect(
            "state",
            t("hq.state"),
            historyStates.map((value) => [value, t(`hq.state.${value}`)]),
          )}
          {filterSelect(
            "range",
            t("hq.range"),
            historyRanges.map((value) => [value, t(`hq.range.${value}`)]),
          )}
          {filterSelect(
            "host",
            t("hq.host"),
            [
              ["", t("hq.allHosts")],
              ...[...new Set([...(options.data?.hosts ?? []), draft.host].filter(Boolean))].map(
                (host) => [host, host] as [string, string],
              ),
            ],
            () => setOptionsRequested(true),
          )}
          {filterSelect(
            "agent",
            t("hq.agent"),
            [
              ["", t("hq.allAgents")],
              ...[...new Set([...(options.data?.agents ?? []), draft.agent].filter(Boolean))].map(
                (agent) => [agent, agent] as [string, string],
              ),
            ],
            () => setOptionsRequested(true),
          )}
        </div>
        <div className="hq-presets" role="group" aria-label={t("hq.presets")}>
          {(Object.keys(historyPresets) as (keyof typeof historyPresets)[]).map((name) => (
            <button
              key={name}
              type="button"
              onClick={() => submit({ ...emptyHistoryFilters, ...historyPresets[name] })}
            >
              {t(`hq.preset.${name}`)}
            </button>
          ))}
        </div>
        {historyNeedsBound(draft) && <p className="hq-hint">{t("hq.needsBound")}</p>}
      </form>
      {request === null ? (
        <p className="hq-empty">{t("hq.idle")}</p>
      ) : (
        <div className="hq-results">
          <div className="hq-results-head">
            <span role="status">
              {result.isFetching && !result.data
                ? t("hq.loading")
                : t(result.data?.more ? "hq.pageMore" : "hq.pageLast", {
                    page: page + 1,
                    count: page * 20 + (result.data?.entries?.length ?? 0),
                  })}
            </span>
            <span className="hq-pager">
              <button
                type="button"
                disabled={page === 0}
                onClick={() => setCursors(cursors.slice(0, -1))}
              >
                {t("hq.previous")}
              </button>
              <button
                type="button"
                disabled={!result.data?.more}
                onClick={() => setCursors([...cursors, result.data?.cursor])}
              >
                {t("hq.next")}
              </button>
            </span>
          </div>
          {result.isError && (
            <p role="alert">
              {t("hq.failed")}{" "}
              <button type="button" onClick={() => void result.refetch()}>
                {t("board.retry")}
              </button>
            </p>
          )}
          <div className="hq-table-wrap">
            <table className="hq-table hq-result-table">
              <thead>
                <tr>
                  {hasTerm && sortHeader("relevance", t("hq.col.relevance"))}
                  {sortHeader(historySortColumns[1], t("hq.col.key"))}
                  {pageHeader("title", t("hq.col.title"))}
                  {sortHeader(historySortColumns[2], t("hq.col.project"))}
                  {sortHeader(
                    historySortColumns[0],
                    t(state === "open" ? "hq.col.updated" : "hq.col.end"),
                  )}
                  {pageHeader("state", t("hq.state"))}
                  <th scope="col">{t("hq.col.listed")}</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((task) => {
                  const end = historyTaskEnd(task, state);
                  const relevance = task["omnigent.ai:relevance"];
                  const archived = historyTaskArchived(task);
                  return (
                    <tr
                      key={taskIdentity(task)}
                      className="hq-row"
                      onClick={(event) => {
                        if ((event.target as Element).closest("button, a, input, select")) return;
                        event.currentTarget
                          .querySelector<HTMLButtonElement>(".hq-title button")
                          ?.focus();
                        select(task);
                      }}
                    >
                      {hasTerm && (
                        <td data-label={t("hq.col.relevance")}>
                          <span
                            className="hq-relevance"
                            role="img"
                            aria-label={t(`hq.relevance.${relevance ?? 3}`)}
                            title={t(`hq.relevance.${relevance ?? 3}`)}
                          >
                            <i style={{ width: `${(4 - (relevance ?? 3)) * 25}%` }} />
                          </span>
                        </td>
                      )}
                      <td data-label={t("hq.col.key")}>
                        {activityTaskKey(task) ? (
                          <code className="hq-key" title={activityTaskKey(task)}>
                            {clipDisplayWidth(activityTaskKey(task)!)}
                          </code>
                        ) : null}
                      </td>
                      <td className="hq-title" data-label={t("hq.col.title")}>
                        <button type="button" onClick={() => select(task)}>
                          {activityTaskName(task)}
                        </button>
                      </td>
                      <td data-label={t("hq.col.project")}>
                        <span
                          className="hq-project-tag"
                          style={{
                            borderColor: boardIdentityColor(task["omnigent.ai:project"] ?? ""),
                          }}
                        >
                          {projectLabel(task["omnigent.ai:project"])}
                        </span>
                      </td>
                      <td data-label={t(state === "open" ? "hq.col.updated" : "hq.col.end")}>
                        {end ? boardMoment(Date.parse(end)) : "—"}
                      </td>
                      <td data-label={t("hq.state")}>
                        {t(`hq.progress.${task.progress ?? "needs-action"}`)}
                      </td>
                      <td data-label={t("hq.col.listed")}>
                        <span
                          className={archived ? "hq-archived" : "hq-listed"}
                          title={t(archived ? "hq.archivedHint" : "hq.listedHint")}
                        >
                          {t(archived ? "hq.archived" : "hq.listed")}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {result.isSuccess && !entries.length && <p className="hq-empty">{t("g6.noRecords")}</p>}
          </div>
        </div>
      )}
    </section>
  );
}
