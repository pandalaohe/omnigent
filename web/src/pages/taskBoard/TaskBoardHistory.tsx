import { useQuery, useQueryClient } from "@tanstack/react-query";
import { HistoryIcon, SearchIcon } from "lucide-react";
import { useEffect, useMemo, type FormEvent } from "react";
import { Segmented } from "@/components/ui/segmented";
import { useProjects } from "@/hooks/useConversations";
import { boardIdentityColor } from "./BoardIdentityMark";
import { activityMoney, activityNumber } from "./TaskBoardActivityParts";
import { DAY } from "./taskBoardHistoryData";
import { taskIdentity, type BoardTask, type TaskSource } from "./taskBoardData";
import { activityTaskKey, activityTaskName, boardMoment } from "./taskBoardPresentation";
import { clipDisplayWidth } from "./taskBoardWidth";
import {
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
  readHistoryOptions,
  readHistoryPage,
  readProjectSummary,
  readProjectUsage,
  type HistoryDirection,
  type HistoryFilters,
  type HistoryRequest,
  type HistorySort,
  type HistoryTask,
  type ProjectSummaryRow,
  type ProjectUsage,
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
        <HistorySummary now={now} projectLabel={projectLabel} onProject={openProject} />
      )}
    </div>
  );
}

function summaryPercent(done: number, open: number) {
  return done + open > 0 ? Math.round((done / (done + open)) * 100) : 0;
}

function runningTime(seconds: number) {
  return seconds < 3600
    ? t("hq.minutes", { count: Math.round(seconds / 60) })
    : t("hq.hours", { count: activityNumber(Math.round(seconds / 3600)) });
}

function SummaryKpi({ label, value, note }: { label: string; value: string; note: string }) {
  return (
    <div className="hq-kpi">
      <span>{label}</span>
      <b>{value}</b>
      <small>{note}</small>
    </div>
  );
}

function HistorySummary({
  now,
  projectLabel,
  onProject,
}: {
  now: number;
  projectLabel: (key: string | undefined) => string;
  onProject: (project: string) => void;
}) {
  const summary = useQuery({
    queryKey: ["taskBoard", "historySummary"],
    queryFn: readProjectSummary,
    retry: false,
  });
  const usage = useQuery({
    queryKey: ["taskBoard", "projectUsage"],
    queryFn: readProjectUsage,
    retry: false,
  });
  const usageByProject = new Map<string, ProjectUsage>(
    (usage.data?.projects ?? []).map((row) => [row.project_id, row]),
  );
  const rows = [...(summary.data?.projects ?? [])].sort(
    (a, b) =>
      b.done + b.open + b.cancelled - (a.done + a.open + a.cancelled) ||
      a.project.localeCompare(b.project),
  );
  const usageReady = usage.isSuccess && usage.data !== null;
  const usageMissing = usage.isSuccess && usage.data === null;
  const usageTruncated = Boolean(usage.data?.truncated);
  const totals = rows.reduce(
    (sum, row) => ({
      done: sum.done + row.done,
      open: sum.open + row.open,
      cancelled: sum.cancelled + row.cancelled,
    }),
    { done: 0, open: 0, cancelled: 0 },
  );
  // Cost and running time cover every project with recorded usage, like their labels say.
  const spent = (usage.data?.projects ?? []).reduce(
    (sum, row) => ({
      cost: sum.cost + row.cost_usd,
      seconds: sum.seconds + (row.active_seconds ?? 0),
    }),
    { cost: 0, seconds: 0 },
  );
  const activeSince = (usage.data?.projects ?? [])
    .map((row) => row.active_since)
    .filter((day): day is string => Boolean(day))
    .sort()[0];
  const sinceNote = activeSince
    ? t("hq.activeSince", {
        date: formatDate(Date.parse(`${activeSince}T00:00:00Z`), {
          dateStyle: "medium",
          timeZone: "UTC",
        }),
      })
    : "";
  return (
    <section className="hq-summary" aria-label={t("hq.summary")}>
      {summary.isError && (
        <p role="alert">
          {t("hq.summaryFailed")}{" "}
          <button type="button" onClick={() => void summary.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      {usage.isError && (
        <p role="alert">
          {t("hq.usageFailed")}{" "}
          <button type="button" onClick={() => void usage.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      <div className="hq-kpis">
        <SummaryKpi
          label={t("hq.col.project")}
          value={activityNumber(rows.length)}
          note={t("hq.kpi.projects")}
        />
        <SummaryKpi
          label={t("hq.col.tasks")}
          value={activityNumber(totals.done + totals.open + totals.cancelled)}
          note={t("hq.kpi.tasks", { done: totals.done, open: totals.open })}
        />
        <SummaryKpi
          label={t("hq.col.progress")}
          value={`${summaryPercent(totals.done, totals.open)}%`}
          note={t("hq.kpi.progress")}
        />
        <SummaryKpi
          label={t("hq.col.cost")}
          value={usageReady ? activityMoney(spent.cost) : "—"}
          note={t("hq.kpi.cost")}
        />
        <SummaryKpi
          label={t("hq.col.time")}
          value={usageReady ? runningTime(spent.seconds) : "—"}
          note={sinceNote ? `${t("hq.kpi.time")} · ${sinceNote}` : t("hq.kpi.time")}
        />
      </div>
      <div className="hq-table-wrap">
        <table className="hq-table hq-summary-table">
          <thead>
            <tr>
              <th scope="col">{t("hq.col.project")}</th>
              <th scope="col">{t("hq.col.cost")}</th>
              <th scope="col">{t("hq.col.time")}</th>
              <th scope="col">{t("hq.col.tasks")}</th>
              <th scope="col">{t("hq.col.progress")}</th>
              <th scope="col">{t("hq.col.lastDone")}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const spend = usageByProject.get(row.project);
              const firstAt = row.firstAt ? Date.parse(row.firstAt) : undefined;
              const percent = summaryPercent(row.done, row.open);
              return (
                <tr
                  key={row.project}
                  className="hq-row"
                  onClick={(event) => {
                    if ((event.target as Element).closest("button, a, input, select")) return;
                    onProject(row.project);
                  }}
                >
                  <th scope="row" data-label={t("hq.col.project")}>
                    <button
                      type="button"
                      className="hq-project"
                      style={{ borderColor: boardIdentityColor(row.project) }}
                      onClick={() => onProject(row.project)}
                      title={t("hq.openProject")}
                    >
                      {projectLabel(row.project)}
                    </button>
                    {firstAt !== undefined && (
                      <small>
                        {t("hq.workedDays", {
                          count: Math.max(1, Math.round((now - firstAt) / DAY)),
                        })}
                      </small>
                    )}
                  </th>
                  <td data-label={t("hq.col.cost")}>
                    {spend ? activityMoney(spend.cost_usd) : "—"}
                  </td>
                  <td data-label={t("hq.col.time")}>
                    {spend?.active_seconds ? runningTime(spend.active_seconds) : "—"}
                  </td>
                  <td data-label={t("hq.col.tasks")}>
                    <b>{activityNumber(row.done + row.open + row.cancelled)}</b>
                    <small>
                      {row.cancelled
                        ? t("hq.taskSplitCancelled", {
                            done: row.done,
                            open: row.open,
                            cancelled: row.cancelled,
                          })
                        : t("hq.taskSplit", { done: row.done, open: row.open })}
                    </small>
                  </td>
                  <td data-label={t("hq.col.progress")}>
                    <span
                      className="hq-progress"
                      role="img"
                      aria-label={t("hq.progressLabel", { percent })}
                    >
                      <span className="hq-progress-track">
                        <i style={{ width: `${percent}%` }} />
                      </span>
                      <span className="hq-progress-value">
                        {t("hq.progressValue", { percent })}
                      </span>
                    </span>
                  </td>
                  <td data-label={t("hq.col.lastDone")}>
                    {row.lastDoneAt ? boardMoment(Date.parse(row.lastDoneAt)) : "—"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {summary.isSuccess && !rows.length && <p className="hq-empty">{t("hq.noProjects")}</p>}
      </div>
      <p className="hq-note">
        {usageMissing
          ? t("hq.usageMissing")
          : usageTruncated
            ? t("hq.usageTruncated")
            : t("hq.usageNote")}
      </p>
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
                    count: page * 20 + (result.data?.entries.length ?? 0),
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
