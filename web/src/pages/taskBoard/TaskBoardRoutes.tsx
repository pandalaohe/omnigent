import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  ActivityIcon,
  ArchiveIcon,
  BanIcon,
  CalendarClockIcon,
  ChevronRightIcon,
  CircleCheckIcon,
  CircleDotIcon,
  CircleXIcon,
  ClockIcon,
  ExpandIcon,
  FolderTreeIcon,
  HandIcon,
  PackageCheckIcon,
  PauseCircleIcon,
  SearchIcon,
  StarIcon,
  XIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { PaneResizeHandle } from "@/components/PaneResizeHandle";
import { Segmented } from "@/components/ui/segmented";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { boardExitProps } from "@/lib/boardFrame";
import { taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Link } from "@/lib/routing";
import { isOpenTask, taskIdentity, type BoardTask, type TaskSource } from "./taskBoardData";
import type { BoardSchedule, BoardSession } from "./taskBoardNative";
import type { BoardFilters } from "./BoardFilterBar";
import type { BoardViewControls } from "./taskBoardPreferences";
import {
  routeActivityMoment,
  routeClosureMoment,
  routeState,
  taskPlannedMoment,
  type RouteState,
} from "./taskBoardRouteModel";
import { TaskBoardFold } from "./TaskBoardFold";
import { TaskNativeCreate } from "./TaskNativeCreate";
import { TaskBoardSeriesRename } from "./TaskBoardSeriesRename";
import { TaskBoardTimeline, type TimelineTarget } from "./TaskBoardTimeline";
import { mergeOverviewWithSessions, useTaskBoardOverview } from "./taskBoardOverviewData";
import { boardColors } from "./taskBoardVisual";
import { taskTitle } from "./TaskBoardDetail";
import { formatAgeChip, type AttentionRowRecord } from "./taskAttentionApi";
import {
  DONE_MONTH_WINDOW_MS,
  DONE_PAGE,
  DONE_RECENT_WINDOW_MS,
  DONE_TOP,
  activeTaskBoardMark,
  buildHierarchyRows,
  buildProjectRightPane,
  buildSeriesRightPane,
  clipDisplayColumns,
  compareByAttention,
  matchesTreeFilters,
  partitionTreeSeries,
  splitSeriesDone,
  taskHostAndAgent,
  treeRowClass,
  type ProjectSeriesBlock,
  type TreeTaskFilters,
} from "./taskBoardTreeModel";
import {
  fetchSeriesDonePage,
  useParentFamily,
  useScopeOpenTasks,
  useSeriesDoneInitial,
  useTaskBoardTree,
  type TreeProjectNode,
  type TreeSeriesNode,
} from "./taskBoardTreeData";
import {
  deleteTaskBoardFollow,
  dismissTaskBoardFollowNotice,
  makeFollowScopeId,
  putTaskBoardFollow,
  useTaskBoardFollows,
  type FollowScopeKind,
  type TaskBoardFollow,
  type TaskBoardFollowNotice,
  type TaskBoardFollowsPayload,
} from "./taskBoardFollowsData";
import { formatDate, formatNumber, t } from "./taskBoardText";
import { useTaskBoardPaneWidth } from "./useTaskBoardPaneWidth";
import { useBoardTabState } from "./taskBoardTabState";
import "./taskBoardRoutes.css";

export { BoardPager } from "./BoardPane";

const EMPTY_TASKS: BoardTask[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];
const EMPTY_HIDDEN: string[] = [];
const EMPTY_SCHEDULES: BoardSchedule[] = [];
const EMPTY_PROJECTS: TreeProjectNode[] = [];
const EMPTY_FOLLOWS: TaskBoardFollow[] = [];
const EMPTY_FILTERS: BoardFilters = {};

const TreeAttentionContext = createContext<ReadonlyMap<string, AttentionRowRecord> | undefined>(
  undefined,
);

const stateIcons: Record<RouteState, typeof ActivityIcon> = {
  done: CircleCheckIcon,
  ready: PackageCheckIcon,
  running: ActivityIcon,
  user: HandIcon,
  stopped: PauseCircleIcon,
  scheduled: CalendarClockIcon,
  failed: CircleXIcon,
  blocked: BanIcon,
  queued: ClockIcon,
  held: CircleDotIcon,
  shelved: ArchiveIcon,
};

function projectColor(key: string): string {
  let hash = 0;
  for (let i = 0; i < key.length; i++) {
    hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
  }
  return boardColors[hash % boardColors.length];
}

function shortDateTime(ms: number): string {
  return formatDate(ms, {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

function relativeTimeLabel(ms: number | undefined, now: number): string {
  if (ms === undefined || !Number.isFinite(ms)) return "";
  const diffSec = Math.max(0, Math.floor((now - ms) / 1000));
  if (diffSec < 30 * 86_400) return formatAgeChip(diffSec);
  return shortDateTime(ms);
}

function displayProjectName(
  project: { name?: string | null } | undefined,
  fallbackKey: string,
): string {
  if (project?.name) return project.name;
  if (!fallbackKey) return t("tree.unassignedProject");
  return fallbackKey.startsWith("src:") ? fallbackKey.slice(4) : fallbackKey;
}

function displaySeriesName(id: string, name?: string | null): string {
  if (name && name.trim()) return name.trim();
  if (id) return id;
  return t("tree.ungroupedSeries");
}

function FollowNoticeRow({
  notice,
  displayName,
  undoDisabled,
  dismissDisabled,
  onUndo,
  onDismiss,
  onMounted,
}: {
  notice: TaskBoardFollowNotice;
  displayName: string;
  undoDisabled: boolean;
  dismissDisabled: boolean;
  onUndo: (notice: TaskBoardFollowNotice) => void;
  onDismiss: (notice: TaskBoardFollowNotice) => void;
  onMounted: (notice: TaskBoardFollowNotice) => void;
}) {
  useEffect(() => {
    onMounted(notice);
  }, [notice, onMounted]);

  return (
    <div role="status" className="tb-tree-unfollow-notice">
      <CircleCheckIcon className="size-3.5 tb-tree-unfollow-icon" aria-hidden="true" />
      <span className="tb-tree-unfollow-body">
        <span>{t("tree.autoUnfollowed", { name: displayName })}</span>
        <button
          type="button"
          className="tb-tree-unfollow-undo"
          disabled={undoDisabled}
          onClick={() => onUndo(notice)}
        >
          {t("tree.autoUnfollowUndo")}
        </button>
      </span>
      <button
        type="button"
        className="tb-tree-unfollow-dismiss"
        aria-label={t("tree.dismissNotice")}
        disabled={dismissDisabled}
        onClick={() => onDismiss(notice)}
      >
        <XIcon className="size-3" aria-hidden="true" />
      </button>
    </div>
  );
}

function TaskTreeRow({
  task,
  depth,
  now,
  selectedId,
  childrenByParentId,
  expandedIds,
  onToggleExpand,
  sessionsById,
  onOpenTask,
  ancestors,
}: {
  task: BoardTask;
  depth: number;
  now: number;
  selectedId: string | null;
  childrenByParentId: ReadonlyMap<string, BoardTask[]>;
  expandedIds: ReadonlySet<string>;
  onToggleExpand: (id: string) => void;
  sessionsById: ReadonlyMap<string, BoardSession>;
  onOpenTask: (task: BoardTask) => void;
  ancestors?: ReadonlySet<string>;
}) {
  const id = taskIdentity(task);
  const rawChildren = childrenByParentId.get(id) ?? EMPTY_TASKS;
  const children = ancestors
    ? rawChildren.filter((child) => !ancestors.has(taskIdentity(child)))
    : rawChildren;
  const nextAncestors = useMemo(() => {
    const set = new Set(ancestors);
    set.add(id);
    return set;
  }, [ancestors, id]);
  const attentionByRef = useContext(TreeAttentionContext);
  const boardMark = activeTaskBoardMark(task, attentionByRef);
  const isExpanded = expandedIds.has(id);
  const state = routeState(task, sessionsById, now, boardMark);
  const cls = treeRowClass(task, now, sessionsById, boardMark);
  const Icon = stateIcons[state];
  const rawKey = task["omnigent.ai:key"]?.trim() || "";
  const clippedKey = rawKey ? clipDisplayColumns(rawKey, 20) : "";
  const title = taskTitle(task);
  const { liveAgent, liveHost } = taskHostAndAgent(task, sessionsById);
  const planned = taskPlannedMoment(task, now);
  const moment = isOpenTask(task) ? routeActivityMoment(task) : routeClosureMoment(task);
  const isSelected = selectedId === id;

  return (
    <>
      <div
        className={`tb-tree-row tone-${cls} ${isSelected ? "selected" : ""}`}
        data-tree-task={task.uid}
        style={{ "--tb-depth": depth } as React.CSSProperties}
      >
        {children.length > 0 ? (
          <button
            type="button"
            className={`tb-tree-exp ${isExpanded ? "open" : ""}`}
            aria-expanded={isExpanded}
            aria-label={isExpanded ? t("tree.collapseChildren") : t("tree.expandChildren")}
            title={t("tree.childCount", { count: children.length })}
            onClick={() => onToggleExpand(id)}
          >
            <ChevronRightIcon className="size-3.5" aria-hidden="true" />
          </button>
        ) : (
          <span className="tb-tree-exp-spacer" aria-hidden="true" />
        )}
        <button type="button" className="tb-tree-row-main" onClick={() => onOpenTask(task)}>
          <span className={`tb-tree-state-icon tone-${cls}`} aria-hidden="true">
            <Icon className="size-3.5" />
          </span>
          {clippedKey && (
            <span className="tb-tree-key" title={rawKey}>
              {clippedKey}
            </span>
          )}
          <span className="tb-tree-title" title={title}>
            {title}
          </span>
          {children.length > 0 && (
            <span className="tb-tree-kids-badge">
              {t("tree.childCount", { count: children.length })}
            </span>
          )}
          <span className="tb-tree-meta">
            {liveAgent || liveHost ? (
              <span className="tb-tree-live-chip">
                {[liveAgent, liveHost].filter(Boolean).join(" · ")}
              </span>
            ) : planned !== undefined ? (
              <span className="tb-tree-plan-chip">
                <CalendarClockIcon className="size-3" aria-hidden="true" />
                {shortDateTime(planned)}
              </span>
            ) : (
              <span className="tb-tree-ago">{relativeTimeLabel(moment, now)}</span>
            )}
          </span>
        </button>
      </div>
      {isExpanded &&
        children.map((child) => (
          <TaskTreeRow
            key={taskIdentity(child)}
            task={child}
            depth={depth + 1}
            now={now}
            selectedId={selectedId}
            childrenByParentId={childrenByParentId}
            expandedIds={expandedIds}
            onToggleExpand={onToggleExpand}
            sessionsById={sessionsById}
            onOpenTask={onOpenTask}
            ancestors={nextAncestors}
          />
        ))}
    </>
  );
}

function TaskRowList({
  tasks,
  emptyLabel,
  now,
  selectedId,
  expandedIds,
  onToggleExpand,
  sessionsById,
  onOpenTask,
  scopeChildrenByParentId,
}: {
  tasks: BoardTask[];
  emptyLabel?: string;
  now: number;
  selectedId: string | null;
  expandedIds: ReadonlySet<string>;
  onToggleExpand: (id: string) => void;
  sessionsById: ReadonlyMap<string, BoardSession>;
  onOpenTask: (task: BoardTask) => void;
  scopeChildrenByParentId?: ReadonlyMap<string, BoardTask[]>;
}) {
  const localHierarchy = useMemo(() => buildHierarchyRows(tasks), [tasks]);
  const childrenByParentId = scopeChildrenByParentId ?? localHierarchy.childrenByParentId;
  const roots = localHierarchy.roots;
  if (roots.length === 0) {
    return emptyLabel ? <p className="tb-tree-empty">{emptyLabel}</p> : null;
  }
  return (
    <div className="tb-tree-rows">
      {roots.map((task) => (
        <TaskTreeRow
          key={taskIdentity(task)}
          task={task}
          depth={0}
          now={now}
          selectedId={selectedId}
          childrenByParentId={childrenByParentId}
          expandedIds={expandedIds}
          onToggleExpand={onToggleExpand}
          sessionsById={sessionsById}
          onOpenTask={onOpenTask}
        />
      ))}
    </div>
  );
}

function ProjectTimelineFoldBody({
  projectKey,
  seriesId,
  sessions,
  scheduled,
  onSelectTask,
  onExpandTimeline,
}: {
  projectKey: string;
  seriesId: string | null;
  sessions: BoardSession[];
  scheduled: BoardSchedule[];
  onSelectTask: (target: TimelineTarget) => void;
  onExpandTimeline?: (projectKey: string | null, seriesId?: string | null) => void;
}) {
  const overviewQuery = useTaskBoardOverview(projectKey, true, seriesId);
  const merged = useMemo(() => {
    const raw = overviewQuery.data;
    if (!raw || !raw.waiting || !raw.timeline || !raw.tiles) return null;
    return mergeOverviewWithSessions(raw, sessions, scheduled);
  }, [overviewQuery.data, sessions, scheduled]);

  if (overviewQuery.isPending && !merged) {
    return <Spinner aria-label={t("board.loading")} className="mx-auto my-4 size-4" />;
  }
  if (overviewQuery.isError && !merged) {
    return (
      <div role="alert" className="tb-tree-inline-error">
        <span>{t("overview.loadFailed")}</span>
        <Button size="sm" variant="ghost" onClick={() => void overviewQuery.refetch()}>
          {t("board.retry")}
        </Button>
      </div>
    );
  }
  if (!merged) return null;
  return (
    <div className="tb-tree-tl-body">
      <TaskBoardTimeline timeline={merged.timeline} mode="narrow" onSelectTask={onSelectTask} />
      {onExpandTimeline && (
        <div className="tb-tree-tl-actions">
          <button
            type="button"
            className="tb-ov-btn"
            onClick={() =>
              seriesId === null
                ? onExpandTimeline(projectKey)
                : onExpandTimeline(projectKey, seriesId)
            }
          >
            <ExpandIcon className="size-3.5" aria-hidden="true" />
            {t("tree.timelineExpand")}
          </button>
        </div>
      )}
    </div>
  );
}

interface DonePageState {
  entries: BoardTask[];
  nextCursor?: string;
}

function SeriesDonePager({
  project,
  group,
  monthCutoffIso,
  weekCutoffIso,
  initialNextCursor,
  earlierUsesInitialCursor,
  totalPages,
  now,
  selectedId,
  expandedIds,
  onToggleExpand,
  sessionsById,
  onOpenTask,
}: {
  project: string;
  group: string;
  monthCutoffIso: string;
  weekCutoffIso: string;
  initialNextCursor?: string;
  earlierUsesInitialCursor: boolean;
  totalPages: number;
  now: number;
  selectedId: string | null;
  expandedIds: ReadonlySet<string>;
  onToggleExpand: (id: string) => void;
  sessionsById: ReadonlyMap<string, BoardSession>;
  onOpenTask: (task: BoardTask) => void;
}) {
  const [pageIndex, setPageIndex] = useState(0);
  const [pages, setPages] = useState<Record<number, DonePageState>>({});
  const [loading, setLoading] = useState(false);
  const [failedRequest, setFailedRequest] = useState<{ index: number; cursor?: string } | null>(
    null,
  );
  const requestSeq = useRef(0);
  const initialCursorRef = useRef(initialNextCursor);
  initialCursorRef.current = initialNextCursor;

  const loadPage = useCallback(
    async (index: number, cursor?: string) => {
      const seq = ++requestSeq.current;
      setLoading(true);
      setFailedRequest(null);
      try {
        const result = await fetchSeriesDonePage({
          project,
          group,
          closedAfter: monthCutoffIso,
          closedBefore: earlierUsesInitialCursor ? undefined : weekCutoffIso,
          cursor,
          limit: DONE_PAGE,
        });
        if (requestSeq.current !== seq) return;
        setPages((prev) => ({ ...prev, [index]: result }));
        setPageIndex(index);
      } catch {
        if (requestSeq.current !== seq) return;
        setFailedRequest({ index, cursor });
      } finally {
        if (requestSeq.current === seq) setLoading(false);
      }
    },
    [project, group, monthCutoffIso, weekCutoffIso, earlierUsesInitialCursor],
  );

  // Reset and fetch page 1 only when the browsed series scope or its anchored window changes.
  useEffect(() => {
    setPageIndex(0);
    setPages({});
    setFailedRequest(null);
    const startCursor = earlierUsesInitialCursor ? initialCursorRef.current : undefined;
    if (earlierUsesInitialCursor && !startCursor) return;
    void loadPage(0, startCursor);
  }, [project, group, monthCutoffIso, weekCutoffIso, earlierUsesInitialCursor, loadPage]);

  const current = pages[pageIndex];
  const effectivePages = Math.max(1, totalPages);
  const canPrev = pageIndex > 0 && !loading;
  const canNext =
    !loading &&
    (Boolean(pages[pageIndex + 1]) ||
      (Boolean(current?.nextCursor) && pageIndex + 1 < effectivePages));

  const goPrev = () => {
    if (!canPrev) return;
    setPageIndex((p) => Math.max(0, p - 1));
  };

  const goNext = () => {
    if (!canNext) return;
    const nextIdx = pageIndex + 1;
    if (pages[nextIdx]) {
      setPageIndex(nextIdx);
      return;
    }
    if (current?.nextCursor) {
      void loadPage(nextIdx, current.nextCursor);
    }
  };

  if (failedRequest) {
    return (
      <div role="alert" className="tb-tree-inline-error">
        <span>{t("tree.scopeLoadFailed")}</span>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => void loadPage(failedRequest.index, failedRequest.cursor)}
        >
          {t("board.retry")}
        </Button>
      </div>
    );
  }

  return (
    <div className="tb-tree-done-pager">
      {loading && !current ? (
        <Spinner aria-label={t("board.loading")} className="mx-auto my-3 size-4" />
      ) : (
        <TaskRowList
          tasks={current?.entries ?? EMPTY_TASKS}
          now={now}
          selectedId={selectedId}
          expandedIds={expandedIds}
          onToggleExpand={onToggleExpand}
          sessionsById={sessionsById}
          onOpenTask={onOpenTask}
        />
      )}
      <div className="tb-tree-pager-bar">
        <button type="button" className="tb-ov-btn" disabled={!canPrev} onClick={goPrev}>
          {t("tree.donePrevPage")}
        </button>
        <span className="tb-tree-pager-status">
          {t("tree.donePageOf", { page: pageIndex + 1, pages: effectivePages })}
        </span>
        <button type="button" className="tb-ov-btn" disabled={!canNext} onClick={goNext}>
          {t("tree.doneNextPage")}
        </button>
      </div>
    </div>
  );
}

export interface TaskBoardRoutesProps {
  taskHiddenByMark?: (task: BoardTask) => boolean;
  boardControls?: BoardViewControls;
  sessions?: BoardSession[];
  sources?: TaskSource[];
  hiddenSources?: string[];
  scheduled?: BoardSchedule[];
  attentionByRef?: Map<string, AttentionRowRecord>;
  onSelect: (task: BoardTask, contextTasks?: BoardTask[]) => void;
  onSelectTaskRef?: (target: TimelineTarget) => void;
  onScopeTasksChange?: (tasks: BoardTask[], ready: boolean) => void;
  onExpandTimeline?: (projectKey: string | null, seriesId?: string | null) => void;
  onOpenHistory?: (projectKey: string, groupId: string) => void;
}

export function TaskBoardRoutes({
  boardControls,
  taskHiddenByMark,
  sessions = EMPTY_SESSIONS,
  hiddenSources = EMPTY_HIDDEN,
  scheduled = EMPTY_SCHEDULES,
  attentionByRef,
  onSelect,
  onSelectTaskRef,
  onScopeTasksChange,
  onExpandTimeline,
  onOpenHistory,
}: TaskBoardRoutesProps) {
  const { container, resize } = useTaskBoardPaneWidth("tasks");
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const nativeAttentionOn = taskBoardNativeAttentionAvailable(info);
  const filters = boardControls?.filters ?? EMPTY_FILTERS;
  const onFilterChange = boardControls?.onFilterChange;
  const preferences = boardControls?.preferences;
  const updatePreferences = boardControls?.updatePreferences;
  const sidePanel = boardControls?.sidePanel;

  const [selectedProject, setSelectedProject] = useState<string | null>(
    filters.project !== undefined ? filters.project : null,
  );
  const [selectedGroup, setSelectedGroup] = useState<string | null>(
    filters.project !== undefined && filters.group !== undefined ? filters.group : null,
  );
  const [searchText, setSearchText] = useBoardTabState("tasks.search", "");
  const [watchingOnly, setWatchingOnly] = useBoardTabState("tasks.watchingOnly", false);
  const [mobileTreeOpen, setMobileTreeOpen] = useBoardTabState("tasks.mobileTreeOpen", false);
  const [expandedIds, setExpandedIds] = useBoardTabState<Set<string>>(
    "tasks.expanded",
    () => new Set(),
  );
  const [displayedNotices, setDisplayedNotices] = useState<TaskBoardFollowNotice[]>([]);
  const ackedNoticeKeysRef = useRef<Set<string>>(new Set());
  const serverAckedKeysRef = useRef<Set<string>>(new Set());
  const [pendingFollowKey, setPendingFollowKey] = useState<string | null>(null);
  const [dismissingNoticeId, setDismissingNoticeId] = useState<string | null>(null);
  const userSelectedScopeRef = useRef(filters.project !== undefined);
  const [localDensity, setLocalDensity] = useState<"compact" | "final">(
    preferences?.routeRows ?? "final",
  );

  const density: "compact" | "final" = preferences ? preferences.routeRows : localDensity;
  const setDensity = (next: "compact" | "final") => {
    setLocalDensity(next);
    updatePreferences?.({ routeRows: next });
  };

  // Sync URL filter changes (e.g. clicking a project on Overview) into tree selection.
  useEffect(() => {
    if (
      filters.project !== undefined &&
      (filters.project !== selectedProject || (filters.group ?? null) !== selectedGroup)
    ) {
      userSelectedScopeRef.current = true;
      setSelectedProject(filters.project);
      setSelectedGroup(filters.group !== undefined ? filters.group : null);
    }
  }, [filters.project, filters.group, selectedProject, selectedGroup]);

  const treeQuery = useTaskBoardTree(selectedProject, selectedGroup, true);
  const followsQuery = useTaskBoardFollows(true);
  const projects = treeQuery.data?.projects ?? EMPTY_PROJECTS;
  const follows = followsQuery.data?.follows ?? EMPTY_FOLLOWS;

  const canRenderFollows =
    !(treeQuery.isError && !treeQuery.data) && !(treeQuery.isPending && !treeQuery.data);

  // Stage incoming one-shot notices into displayedNotices once the tree surface can render them;
  // server acknowledgment runs from FollowNoticeRow's post-commit effect after the row mounts.
  useEffect(() => {
    if (!canRenderFollows) return;
    const incoming = followsQuery.data?.notices;
    if (!incoming || incoming.length === 0) return;
    const fresh = incoming.filter(
      (notice) => !ackedNoticeKeysRef.current.has(`${notice.id}@${notice.time}`),
    );
    if (fresh.length === 0) return;
    setDisplayedNotices((prev) => {
      const existing = new Set(prev.map((n) => `${n.id}@${n.time}`));
      return [...fresh.filter((n) => !existing.has(`${n.id}@${n.time}`)), ...prev];
    });
  }, [canRenderFollows, followsQuery.data?.notices]);

  const handleAckMountedNotice = useCallback(
    (notice: TaskBoardFollowNotice) => {
      const key = `${notice.id}@${notice.time}`;
      if (ackedNoticeKeysRef.current.has(key)) return;
      ackedNoticeKeysRef.current.add(key);
      void dismissTaskBoardFollowNotice(notice.id)
        .then(() => {
          serverAckedKeysRef.current.add(key);
          queryClient.setQueryData<TaskBoardFollowsPayload>(["taskBoard", "follows"], (prev) =>
            prev
              ? {
                  ...prev,
                  notices: prev.notices.filter(
                    (n) => !(n.id === notice.id && n.time === notice.time),
                  ),
                }
              : prev,
          );
        })
        .catch(() => {
          ackedNoticeKeysRef.current.delete(key);
        });
    },
    [queryClient],
  );

  // Default accordion selection to the first followed scope, falling back to the first project.
  useEffect(() => {
    if (selectedProject !== null || userSelectedScopeRef.current) return;
    if (follows.length > 0) {
      const first = follows[0];
      setSelectedProject(first.project_key);
      setSelectedGroup(first.scope_kind === "series" ? (first.group_id ?? "") : null);
      return;
    }
    if (!followsQuery.isPending && projects.length > 0) {
      setSelectedProject(projects[0].key);
      setSelectedGroup(null);
    }
  }, [selectedProject, follows, followsQuery.isPending, projects]);

  const activeProject = selectedProject ?? projects[0]?.key ?? null;
  const activeProjectNode = useMemo(
    () => projects.find((p) => p.key === activeProject),
    [projects, activeProject],
  );
  const activeGroup = selectedGroup;

  const now = useMemo(() => {
    const parsed = treeQuery.data?.asOf ? Date.parse(treeQuery.data.asOf) : NaN;
    return Number.isFinite(parsed) ? parsed : Date.now();
  }, [treeQuery.data?.asOf]);

  // Anchor the 7d/30d done window per opened (project, group) so background tree asOf refreshes
  // never churn the query key or reset the open 30-day pager back to page 1.
  const doneScopeKey = `${activeProject ?? ""}::${activeGroup ?? ""}`;
  const doneAnchorRef = useRef<{ key: string; ms: number }>({ key: doneScopeKey, ms: now });
  if (doneAnchorRef.current.key !== doneScopeKey) {
    doneAnchorRef.current = { key: doneScopeKey, ms: now };
  }
  const doneAnchorMs = doneAnchorRef.current.ms;
  const monthCutoffIso = useMemo(
    () => new Date(doneAnchorMs - DONE_MONTH_WINDOW_MS).toISOString(),
    [doneAnchorMs],
  );
  const weekCutoffIso = useMemo(
    () => new Date(doneAnchorMs - DONE_RECENT_WINDOW_MS).toISOString(),
    [doneAnchorMs],
  );

  const parentFilterId = filters.parent ?? null;
  const scopeOpenQuery = useScopeOpenTasks(
    activeProject,
    activeGroup,
    activeProject !== null && !parentFilterId,
  );
  const seriesDoneInitialQuery = useSeriesDoneInitial(
    activeProject,
    activeGroup,
    monthCutoffIso,
    activeProject !== null && activeGroup !== null && !parentFilterId,
  );
  const parentFamilyQuery = useParentFamily(parentFilterId, Boolean(parentFilterId));

  const hiddenSet = useMemo(() => new Set(hiddenSources), [hiddenSources]);
  const rawScopeOpenTasks = useMemo(
    () =>
      (scopeOpenQuery.data?.tasks ?? EMPTY_TASKS).filter(
        (task) => !hiddenSet.has(task["omnigent.ai:source"]) && !taskHiddenByMark?.(task),
      ),
    [scopeOpenQuery.data?.tasks, hiddenSet, taskHiddenByMark],
  );
  const rawSeriesDoneInitial = useMemo(
    () =>
      (seriesDoneInitialQuery.data?.entries ?? EMPTY_TASKS).filter(
        (task) => !hiddenSet.has(task["omnigent.ai:source"]),
      ),
    [seriesDoneInitialQuery.data?.entries, hiddenSet],
  );
  const scopeTasksReady = parentFilterId
    ? !parentFamilyQuery.isPending
    : activeProject === null
      ? !treeQuery.isPending
      : !scopeOpenQuery.isPending && (activeGroup === null || !seriesDoneInitialQuery.isPending);

  // Report currently loaded tasks upward so SidePanel and waiting badge stay populated with 0 extra calls.
  useEffect(() => {
    if (!onScopeTasksChange) return;
    if (parentFilterId && parentFamilyQuery.data) {
      const fam = [
        ...(parentFamilyQuery.data.parent ? [parentFamilyQuery.data.parent] : []),
        ...parentFamilyQuery.data.children,
      ];
      onScopeTasksChange(fam, scopeTasksReady);
      return;
    }
    const merged = [...rawScopeOpenTasks, ...rawSeriesDoneInitial];
    onScopeTasksChange(merged, scopeTasksReady);
  }, [
    onScopeTasksChange,
    parentFilterId,
    parentFamilyQuery.data,
    rawScopeOpenTasks,
    rawSeriesDoneInitial,
    scopeTasksReady,
  ]);

  const sessionsById = useMemo(
    () => new Map(sessions.map((session) => [session.id, session])),
    [sessions],
  );

  const watchedRefs = useMemo(() => {
    const refs = new Set<string>();
    if (!attentionByRef) return refs;
    for (const [ref, row] of attentionByRef.entries()) {
      if (row.watched) refs.add(ref);
    }
    return refs;
  }, [attentionByRef]);

  // Extract filter options (hosts, agents, parent tasks) from loaded scope tasks & sessions.
  const filterOptions = useMemo(() => {
    const hosts = new Set<string>();
    const agents = new Set<string>();
    const { childrenByParentId } = buildHierarchyRows(rawScopeOpenTasks);
    const parentChoices: { id: string; label: string }[] = [];
    const seenParents = new Set<string>();

    for (const task of rawScopeOpenTasks) {
      const taskMeta = taskHostAndAgent(task, sessionsById);
      for (const h of taskMeta.hosts) hosts.add(h);
      for (const a of taskMeta.agents) agents.add(a);
      const id = taskIdentity(task);
      const hasChildren =
        (childrenByParentId.get(id)?.length ?? 0) > 0 ||
        Object.values(task.relatedTo ?? {}).some((rel) => Boolean(rel?.relation?.child));
      if (hasChildren && !seenParents.has(id)) {
        seenParents.add(id);
        const key = task["omnigent.ai:key"]?.trim();
        const label = key ? `${clipDisplayColumns(key, 20)} · ${taskTitle(task)}` : taskTitle(task);
        parentChoices.push({ id, label });
      }
    }
    for (const sess of sessions) {
      const host = sess.effective_host_id ?? sess.host_id;
      if (host) hosts.add(host);
      if (sess.agent_id) agents.add(sess.agent_id.toLowerCase());
    }
    return {
      hosts: [...hosts].sort(),
      agents: [...agents].sort(),
      parents: parentChoices.sort((a, b) => a.label.localeCompare(b.label)),
      childrenByParentId,
    };
  }, [rawScopeOpenTasks, sessions, sessionsById]);

  const activeFilters: TreeTaskFilters = useMemo(
    () => ({
      query: searchText,
      host: filters.host,
      agent: filters.agent,
      parent: filters.parent,
      watchingOnly,
      watchedRefs,
    }),
    [searchText, filters.host, filters.agent, filters.parent, watchingOnly, watchedRefs],
  );

  const filteredOpenTasks = useMemo(
    () =>
      rawScopeOpenTasks.filter(
        (task) =>
          activeTaskBoardMark(task, attentionByRef) !== "closed" &&
          matchesTreeFilters(task, activeFilters, filterOptions.childrenByParentId, sessionsById),
      ),
    [
      rawScopeOpenTasks,
      attentionByRef,
      activeFilters,
      filterOptions.childrenByParentId,
      sessionsById,
    ],
  );

  const scopeChildrenByParentId = useMemo(
    () => buildHierarchyRows(filteredOpenTasks).childrenByParentId,
    [filteredOpenTasks],
  );

  const seriesNamesMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const ser of activeProjectNode?.series ?? []) {
      if (ser.name) map.set(ser.id, ser.name);
    }
    return map;
  }, [activeProjectNode]);

  const projectPane = useMemo(
    () =>
      activeGroup === null
        ? buildProjectRightPane(
            filteredOpenTasks,
            seriesNamesMap,
            now,
            sessionsById,
            attentionByRef,
          )
        : null,
    [activeGroup, filteredOpenTasks, seriesNamesMap, now, sessionsById, attentionByRef],
  );

  const seriesPane = useMemo(
    () =>
      activeGroup !== null
        ? buildSeriesRightPane(filteredOpenTasks, now, sessionsById, attentionByRef)
        : null,
    [activeGroup, filteredOpenTasks, now, sessionsById, attentionByRef],
  );

  const seriesDoneSplit = useMemo(() => {
    if (activeGroup === null) return null;
    const filteredInitial = rawSeriesDoneInitial.filter((task) =>
      matchesTreeFilters(
        task,
        { query: searchText, host: filters.host, agent: filters.agent },
        filterOptions.childrenByParentId,
        sessionsById,
      ),
    );
    return splitSeriesDone(filteredInitial, treeQuery.data?.seriesDone ?? null, doneAnchorMs);
  }, [
    activeGroup,
    rawSeriesDoneInitial,
    treeQuery.data?.seriesDone,
    doneAnchorMs,
    searchText,
    filters.host,
    filters.agent,
    filterOptions.childrenByParentId,
    sessionsById,
  ]);

  const selectProject = useCallback(
    (projectKey: string) => {
      userSelectedScopeRef.current = true;
      setSelectedProject(projectKey);
      setSelectedGroup(null);
      setMobileTreeOpen(false);
      onFilterChange?.({
        ...filters,
        project: projectKey || undefined,
        group: undefined,
        parent: undefined,
      });
    },
    [filters, onFilterChange, setMobileTreeOpen],
  );

  const selectSeries = useCallback(
    (projectKey: string, groupId: string) => {
      userSelectedScopeRef.current = true;
      setSelectedProject(projectKey);
      setSelectedGroup(groupId);
      setMobileTreeOpen(false);
      onFilterChange?.({
        ...filters,
        project: projectKey || undefined,
        group: groupId,
        parent: undefined,
      });
    },
    [filters, onFilterChange, setMobileTreeOpen],
  );

  const followedKeys = useMemo(
    () => new Set(follows.map((follow) => `${follow.scope_kind}:${follow.scope_id}`)),
    [follows],
  );

  const handleToggleFollow = useCallback(
    async (scopeKind: FollowScopeKind, scopeId: string) => {
      const key = `${scopeKind}:${scopeId}`;
      if (pendingFollowKey === key) return;
      setPendingFollowKey(key);
      try {
        if (followedKeys.has(key)) {
          await deleteTaskBoardFollow(scopeKind, scopeId);
          showToast(t("tree.unfollowedToast"));
        } else {
          await putTaskBoardFollow({ scope_kind: scopeKind, scope_id: scopeId });
          setDisplayedNotices((prev) =>
            prev.filter((n) => !(n.scope_kind === scopeKind && n.scope_id === scopeId)),
          );
          showToast(t("tree.followedToast"));
        }
        await queryClient.invalidateQueries({ queryKey: ["taskBoard", "follows"] });
      } catch {
        showToast(t("tree.followFailedToast"));
      } finally {
        setPendingFollowKey(null);
      }
    },
    [followedKeys, pendingFollowKey, queryClient],
  );

  const handleUndoNotice = useCallback(
    async (notice: TaskBoardFollowNotice) => {
      const key = `${notice.scope_kind}:${notice.scope_id}`;
      if (pendingFollowKey === key) return;
      setPendingFollowKey(key);
      try {
        await putTaskBoardFollow({
          scope_kind: notice.scope_kind,
          scope_id: notice.scope_id,
          keep_until_new: true,
        });
        setDisplayedNotices((prev) => prev.filter((n) => n.id !== notice.id));
        showToast(t("tree.followRestoredToast"));
        await queryClient.invalidateQueries({ queryKey: ["taskBoard", "follows"] });
      } catch {
        showToast(t("tree.followFailedToast"));
      } finally {
        setPendingFollowKey(null);
      }
    },
    [pendingFollowKey, queryClient],
  );

  const handleDismissNotice = useCallback(
    async (notice: TaskBoardFollowNotice) => {
      const key = `${notice.id}@${notice.time}`;
      if (serverAckedKeysRef.current.has(key)) {
        setDisplayedNotices((prev) =>
          prev.filter((n) => !(n.id === notice.id && n.time === notice.time)),
        );
        return;
      }
      if (dismissingNoticeId === notice.id) return;
      setDismissingNoticeId(notice.id);
      try {
        await dismissTaskBoardFollowNotice(notice.id);
        serverAckedKeysRef.current.add(key);
        ackedNoticeKeysRef.current.add(key);
        queryClient.setQueryData<TaskBoardFollowsPayload>(["taskBoard", "follows"], (prev) =>
          prev
            ? {
                ...prev,
                notices: prev.notices.filter(
                  (n) => !(n.id === notice.id && n.time === notice.time),
                ),
              }
            : prev,
        );
        setDisplayedNotices((prev) =>
          prev.filter((n) => !(n.id === notice.id && n.time === notice.time)),
        );
      } catch {
        showToast(t("tree.followFailedToast"));
      } finally {
        setDismissingNoticeId(null);
      }
    },
    [dismissingNoticeId, queryClient],
  );

  const toggleExpand = useCallback(
    (id: string) => {
      setExpandedIds((prev) => {
        const next = new Set(prev);
        if (next.has(id)) next.delete(id);
        else next.add(id);
        return next;
      });
    },
    [setExpandedIds],
  );

  const handleOpenTask = useCallback(
    (task: BoardTask) => {
      const context = [...rawScopeOpenTasks, ...rawSeriesDoneInitial];
      if (sidePanel) {
        onSelect(task, context);
        sidePanel.open(
          taskIdentity(task),
          document.activeElement instanceof HTMLElement ? document.activeElement : undefined,
        );
      } else {
        onSelect(task, context);
      }
    },
    [onSelect, rawScopeOpenTasks, rawSeriesDoneInitial, sidePanel],
  );

  const handleTimelineSelectTask = useCallback(
    (target: TimelineTarget) => {
      if (onSelectTaskRef) {
        onSelectTaskRef(target);
        return;
      }
      if (sidePanel) {
        sidePanel.open(
          JSON.stringify([target.source, target.uid]),
          document.activeElement instanceof HTMLElement ? document.activeElement : undefined,
        );
      }
    },
    [onSelectTaskRef, sidePanel],
  );

  const projectNameByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const proj of projects) {
      map.set(proj.key, displayProjectName(proj, proj.key));
    }
    return map;
  }, [projects]);

  const activeProjectTitle =
    activeProject !== null ? displayProjectName(activeProjectNode, activeProject) : "";
  const activeSeriesNode = activeProjectNode?.series.find((s) => s.id === activeGroup);
  const activeSeriesTitle =
    activeGroup !== null ? displaySeriesName(activeGroup, activeSeriesNode?.name) : "";
  // A series in a native project carrying native tasks can be renamed in place.
  const activeNativeSeries = useMemo(() => {
    if (!nativeAttentionOn || activeProject === null || activeProject.startsWith("src:"))
      return null;
    if (!activeGroup) return null;
    const native = [...rawScopeOpenTasks, ...rawSeriesDoneInitial].filter(
      (task) =>
        task["omnigent.ai:source"] === "native" && task["omnigent.ai:group"]?.id === activeGroup,
    );
    if (native.length === 0) return null;
    const description = native
      .map((task) => task["omnigent.ai:group"]?.description?.trim())
      .find(Boolean);
    return { projectId: activeProject || null, seriesId: activeGroup, description };
  }, [nativeAttentionOn, activeProject, activeGroup, rawScopeOpenTasks, rawSeriesDoneInitial]);

  const mobileCurrentLabel =
    activeGroup !== null
      ? `${activeProjectTitle} › ${clipDisplayColumns(activeSeriesTitle, 20)}`
      : activeProjectTitle || t("tree.projectsHeading");

  const selectedPanelId = sidePanel?.item ?? null;
  const nativeDefaultProjectId =
    activeProject && !activeProject.startsWith("src:") ? activeProject : undefined;

  const hasActiveFilterChips = Boolean(
    filters.host || filters.agent || filters.parent || watchingOnly,
  );

  const renderStarButton = (scopeKind: FollowScopeKind, scopeId: string, name: string) => {
    const key = `${scopeKind}:${scopeId}`;
    const followed = followedKeys.has(key);
    const title = followed ? t("tree.unfollowAction", { name }) : t("tree.followAction", { name });
    return (
      <button
        type="button"
        className={`tb-tree-star-btn ${followed ? "on" : ""}`}
        data-follow-scope={key}
        aria-pressed={followed}
        aria-label={followed ? t("tree.unfollowLabel") : t("tree.followLabel")}
        title={title}
        disabled={pendingFollowKey === key}
        onClick={(event) => {
          event.stopPropagation();
          void handleToggleFollow(scopeKind, scopeId);
        }}
      >
        <StarIcon className="size-3.5" aria-hidden="true" />
      </button>
    );
  };

  const renderSeriesTreeButton = (proj: TreeProjectNode, ser: TreeSeriesNode) => {
    const isCurrent = activeProject === proj.key && activeGroup === ser.id;
    const fullName = displaySeriesName(ser.id, ser.name);
    const label = clipDisplayColumns(fullName, 20);
    const seriesScopeId = makeFollowScopeId("series", proj.key, ser.id);
    return (
      <div key={ser.id} className="tb-tree-node-row">
        <button
          type="button"
          className={`tb-tree-node tb-tree-ser-node ${isCurrent ? "current" : ""}`}
          aria-current={isCurrent ? "page" : undefined}
          title={fullName}
          onClick={() => selectSeries(proj.key, ser.id)}
        >
          <span className="tb-tree-node-name">{label}</span>
          <span className="tb-tree-node-counts">
            {(ser.stopped ?? 0) > 0 && (
              <span className="tb-tree-cnt tone-stall" title={t("tree.stoppedTitle")}>
                <PauseCircleIcon className="size-3" aria-hidden="true" />
                {formatNumber(ser.stopped!)}
              </span>
            )}
            {(ser.run ?? 0) > 0 && (
              <span className="tb-tree-cnt tone-run">
                <ActivityIcon className="size-3" aria-hidden="true" />
                {formatNumber(ser.run!)}
              </span>
            )}
            {proj.nowComputed && ser.now !== null && ser.activeOpen !== null ? (
              <span className="tb-tree-cnt-muted" title={t("tree.seriesCountTitle")}>
                {t("tree.seriesCountRatio", { now: ser.now, open: ser.activeOpen })}
              </span>
            ) : (
              <span className="tb-tree-cnt-muted">{formatNumber(ser.open)}</span>
            )}
          </span>
        </button>
        {renderStarButton("series", seriesScopeId, fullName)}
      </div>
    );
  };

  const renderProjectSeriesBlock = (block: ProjectSeriesBlock, showAll: boolean) => {
    const doingRows = showAll ? block.allDoing : block.doing;
    const futureRows = showAll ? block.allFuture : block.future;
    const fullName = displaySeriesName(block.id, block.name);
    return (
      <div key={block.id} className="tb-tree-block">
        <div className="tb-tree-block-head">
          <button
            type="button"
            className="tb-tree-series-link"
            title={fullName}
            onClick={() => activeProject !== null && selectSeries(activeProject, block.id)}
          >
            <span>{clipDisplayColumns(fullName, 20)}</span>
            <ChevronRightIcon className="size-3.5" aria-hidden="true" />
          </button>
          <span className="tb-tree-spacer" />
          {!showAll && block.restCount > 0 && (
            <button
              type="button"
              className="tb-ov-link"
              onClick={() => activeProject !== null && selectSeries(activeProject, block.id)}
            >
              {t("tree.restInSeries", { count: block.restCount })}
            </button>
          )}
        </div>
        {doingRows.length > 0 && (
          <div className="tb-tree-subblock">
            <div className="tb-tree-subhead">
              {t("tree.doingTitle")}{" "}
              {formatNumber(showAll ? block.allDoing.length : block.doingTotal)}
            </div>
            <TaskRowList
              tasks={doingRows}
              now={now}
              selectedId={selectedPanelId}
              expandedIds={expandedIds}
              onToggleExpand={toggleExpand}
              sessionsById={sessionsById}
              onOpenTask={handleOpenTask}
              scopeChildrenByParentId={scopeChildrenByParentId}
            />
            {!showAll && block.doingMore > 0 && (
              <button
                type="button"
                className="tb-ov-link tb-tree-more-btn"
                onClick={() => activeProject !== null && selectSeries(activeProject, block.id)}
              >
                {t("tree.moreInSeries", { count: block.doingMore })}
              </button>
            )}
          </div>
        )}
        {futureRows.length > 0 && (
          <div className="tb-tree-subblock">
            <div className="tb-tree-subhead">
              {t("tree.futureTitle")}{" "}
              {formatNumber(showAll ? block.allFuture.length : block.futureTotal)}
            </div>
            <TaskRowList
              tasks={futureRows}
              now={now}
              selectedId={selectedPanelId}
              expandedIds={expandedIds}
              onToggleExpand={toggleExpand}
              sessionsById={sessionsById}
              onOpenTask={handleOpenTask}
              scopeChildrenByParentId={scopeChildrenByParentId}
            />
            {!showAll && block.futureMore > 0 && (
              <button
                type="button"
                className="tb-ov-link tb-tree-more-btn"
                onClick={() => activeProject !== null && selectSeries(activeProject, block.id)}
              >
                {t("tree.moreInSeries", { count: block.futureMore })}
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  const renderParentPane = () => {
    const fam = parentFamilyQuery.data;
    const allFamilyTasks = [...(fam?.parent ? [fam.parent] : []), ...(fam?.children ?? [])].filter(
      (task) =>
        !hiddenSet.has(task["omnigent.ai:source"]) &&
        !taskHiddenByMark?.(task) &&
        matchesTreeFilters(
          task,
          { query: searchText, host: filters.host, agent: filters.agent },
          filterOptions.childrenByParentId,
          sessionsById,
        ),
    );
    const byProject = new Map<string, BoardTask[]>();
    for (const task of allFamilyTasks) {
      const pk = task["omnigent.ai:project"] ?? `src:${task["omnigent.ai:source"]}`;
      const list = byProject.get(pk) ?? [];
      list.push(task);
      byProject.set(pk, list);
    }
    const parentTitle = fam?.parent
      ? [fam.parent["omnigent.ai:key"], taskTitle(fam.parent)].filter(Boolean).join(" · ")
      : (parentFilterId ?? "");

    return (
      <section className="tb-tree-pane" aria-label={t("tree.parentScopeKind")}>
        <header className="tb-tree-pane-head">
          <div className="tb-tree-pane-title">
            <span className="tb-tree-pane-kind">{t("tree.parentScopeKind")}</span>
            <h2>{parentTitle}</h2>
          </div>
          <div className="tb-tree-pane-counts">
            <span className="tb-tree-cnt-muted">
              {t("tree.parentScopeStats", {
                tasks: allFamilyTasks.length,
                projects: byProject.size,
              })}
            </span>
            <button
              type="button"
              className="tb-ov-link"
              onClick={() => onFilterChange?.({ ...filters, parent: undefined })}
            >
              {t("tree.clearFilters")}
            </button>
          </div>
        </header>
        <div className="tb-tree-pane-body">
          {parentFamilyQuery.isPending && !fam ? (
            <Spinner aria-label={t("board.loading")} className="mx-auto my-8 size-5" />
          ) : byProject.size === 0 ? (
            <p className="tb-tree-empty">{t("tree.noMatching")}</p>
          ) : (
            [...byProject.entries()].map(([pk, list]) => (
              <div key={pk} className="tb-tree-block">
                <div className="tb-tree-block-head">
                  <span
                    className="tb-tree-proj-dot"
                    style={{ background: projectColor(pk) }}
                    aria-hidden="true"
                  />
                  <h3>{projectNameByKey.get(pk) ?? displayProjectName(undefined, pk)}</h3>
                  <span className="tb-tree-cnt-muted">{formatNumber(list.length)}</span>
                </div>
                <TaskRowList
                  tasks={[...list].sort((a, b) => compareByAttention(a, b, now))}
                  now={now}
                  selectedId={selectedPanelId}
                  expandedIds={expandedIds}
                  onToggleExpand={toggleExpand}
                  sessionsById={sessionsById}
                  onOpenTask={handleOpenTask}
                />
              </div>
            ))
          )}
        </div>
      </section>
    );
  };

  return (
    <TreeAttentionContext.Provider value={attentionByRef}>
      <section
        className={`tb-tree ${density === "compact" ? "compact" : ""}`}
        aria-label={t("view.routes")}
      >
        <div className="tb-tree-bar">
          <div className="tb-tree-search">
            <SearchIcon className="size-3.5 tb-tree-search-icon" aria-hidden="true" />
            {hasActiveFilterChips && (
              <div className="tb-tree-chips">
                {filters.host && (
                  <span className="tb-tree-chip">
                    <span>{filters.host}</span>
                    <button
                      type="button"
                      aria-label={t("tree.removeFilter", { label: t("filter.host") })}
                      onClick={() => onFilterChange?.({ ...filters, host: undefined })}
                    >
                      <XIcon className="size-3" aria-hidden="true" />
                    </button>
                  </span>
                )}
                {filters.agent && (
                  <span className="tb-tree-chip">
                    <span>{filters.agent}</span>
                    <button
                      type="button"
                      aria-label={t("tree.removeFilter", { label: t("filter.agent") })}
                      onClick={() => onFilterChange?.({ ...filters, agent: undefined })}
                    >
                      <XIcon className="size-3" aria-hidden="true" />
                    </button>
                  </span>
                )}
                {filters.parent && (
                  <span className="tb-tree-chip">
                    <span>{t("filter.parent")}</span>
                    <button
                      type="button"
                      aria-label={t("tree.removeFilter", { label: t("filter.parent") })}
                      onClick={() => onFilterChange?.({ ...filters, parent: undefined })}
                    >
                      <XIcon className="size-3" aria-hidden="true" />
                    </button>
                  </span>
                )}
                {watchingOnly && (
                  <span className="tb-tree-chip">
                    <span>{t("tree.watchingFilter", { count: watchedRefs.size })}</span>
                    <button
                      type="button"
                      aria-label={t("tree.removeFilter", {
                        label: t("tree.watchingFilter", { count: watchedRefs.size }),
                      })}
                      onClick={() => setWatchingOnly(false)}
                    >
                      <XIcon className="size-3" aria-hidden="true" />
                    </button>
                  </span>
                )}
              </div>
            )}
            <input
              type="search"
              value={searchText}
              placeholder={t("tree.searchPlaceholder")}
              aria-label={t("tree.searchLabel")}
              onChange={(event) => setSearchText(event.target.value)}
            />
          </div>

          <div className="tb-tree-controls">
            <label className="tb-tree-select">
              <span>{t("filter.parent")}</span>
              <select
                aria-label={t("filter.parent")}
                value={filters.parent ?? ""}
                onChange={(event) =>
                  onFilterChange?.({ ...filters, parent: event.target.value || undefined })
                }
              >
                <option value="">{t("filter.all")}</option>
                {filterOptions.parents.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
            </label>

            <label className="tb-tree-select">
              <span>{t("filter.host")}</span>
              <select
                aria-label={t("filter.host")}
                value={filters.host ?? ""}
                onChange={(event) =>
                  onFilterChange?.({ ...filters, host: event.target.value || undefined })
                }
              >
                <option value="">{t("filter.all")}</option>
                {filterOptions.hosts.map((host) => (
                  <option key={host} value={host}>
                    {host}
                  </option>
                ))}
              </select>
            </label>

            <label className="tb-tree-select">
              <span>{t("filter.agent")}</span>
              <select
                aria-label={t("filter.agent")}
                value={filters.agent ?? ""}
                onChange={(event) =>
                  onFilterChange?.({ ...filters, agent: event.target.value || undefined })
                }
              >
                <option value="">{t("filter.all")}</option>
                {filterOptions.agents.map((agent) => (
                  <option key={agent} value={agent}>
                    {agent}
                  </option>
                ))}
              </select>
            </label>

            {nativeAttentionOn && (
              <button
                type="button"
                className={`tb-ov-btn ${watchingOnly ? "active" : ""}`}
                aria-pressed={watchingOnly}
                onClick={() => setWatchingOnly((v) => !v)}
              >
                {t("tree.watchingFilter", { count: watchedRefs.size })}
              </button>
            )}

            <Segmented
              label={t("tree.densityLabel")}
              value={density}
              onChange={(value) => setDensity(value)}
              options={[
                { value: "final", label: t("tree.densityComfortable") },
                { value: "compact", label: t("tree.densityCompact") },
              ]}
            />
          </div>
        </div>

        {nativeAttentionOn && (
          <div className="tb-tree-create-row">
            <TaskNativeCreate
              sessions={sessions}
              defaultProjectId={nativeDefaultProjectId}
              onCreated={() => {
                void treeQuery.refetch();
                void scopeOpenQuery.refetch();
              }}
            />
          </div>
        )}

        {treeQuery.isError && !treeQuery.data ? (
          <div role="alert" className="tb-read-error">
            <span>{t("tree.loadFailed")}</span>
            <Button size="sm" variant="ghost" onClick={() => void treeQuery.refetch()}>
              {t("board.retry")}
            </Button>
          </div>
        ) : treeQuery.isPending && !treeQuery.data ? (
          <Spinner aria-label={t("board.loading")} className="mx-auto my-12 size-5" />
        ) : projects.length === 0 && follows.length === 0 && displayedNotices.length === 0 ? (
          <section className="tb-empty">
            <h2>{t("board.empty")}</h2>
            <p>{t("sources.empty")}</p>
            <Link {...boardExitProps()} to="/settings/general#task-board-settings">
              {t("sources.openSettings")}
            </Link>
          </section>
        ) : (
          <div
            ref={container}
            className="tb-tree-layout"
            style={{ "--tb-tree-width": `${resize.width}px` } as React.CSSProperties}
          >
            <nav
              className={`tb-tree-nav ${mobileTreeOpen ? "mopen" : ""}`}
              aria-label={t("tree.navLabel")}
            >
              <div className="tb-tree-resize">
                <PaneResizeHandle resize={resize} grip />
              </div>
              <div className="tb-tree-follows-slot" data-tree-follows-slot="true">
                <section className="tb-tree-follows" aria-label={t("tree.followsHeading")}>
                  <div className="tb-tree-sec-head">
                    <StarIcon className="size-3.5" aria-hidden="true" />
                    <span>{t("tree.followsHeading")}</span>
                  </div>
                  {follows.length > 0 ? (
                    follows.map((follow) => {
                      const projNode = projects.find((p) => p.key === follow.project_key);
                      const serNode =
                        follow.scope_kind === "series"
                          ? projNode?.series.find((s) => s.id === (follow.group_id ?? ""))
                          : undefined;
                      const fullName =
                        follow.scope_kind === "project"
                          ? displayProjectName(
                              projNode ?? (follow.label ? { name: follow.label } : undefined),
                              follow.project_key,
                            )
                          : displaySeriesName(follow.group_id ?? "", serNode?.name ?? follow.label);
                      const label =
                        follow.scope_kind === "series"
                          ? clipDisplayColumns(fullName, 20)
                          : fullName;
                      const isCurrent =
                        !parentFilterId &&
                        activeProject === follow.project_key &&
                        (follow.scope_kind === "project"
                          ? activeGroup === null
                          : activeGroup === (follow.group_id ?? ""));
                      const waitCount =
                        follow.scope_kind === "project"
                          ? (projNode?.wait ?? 0)
                          : (serNode?.wait ?? 0);
                      const mainCount =
                        follow.scope_kind === "project"
                          ? projNode?.nowComputed && projNode.now !== null
                            ? projNode.now
                            : (projNode?.open ?? 0)
                          : projNode?.nowComputed &&
                              serNode?.now !== null &&
                              serNode?.now !== undefined
                            ? serNode.now
                            : (serNode?.open ?? 0);
                      return (
                        <div
                          key={`${follow.scope_kind}:${follow.scope_id}`}
                          className="tb-tree-node-row"
                        >
                          <button
                            type="button"
                            className={`tb-tree-node tb-tree-follow-node ${isCurrent ? "current" : ""}`}
                            aria-current={isCurrent ? "page" : undefined}
                            title={
                              follow.keep_until_new
                                ? `${fullName} · ${t("tree.followKeptHint")}`
                                : fullName
                            }
                            style={
                              { "--pc": projectColor(follow.project_key) } as React.CSSProperties
                            }
                            onClick={() =>
                              follow.scope_kind === "project"
                                ? selectProject(follow.project_key)
                                : selectSeries(follow.project_key, follow.group_id ?? "")
                            }
                          >
                            <span className="tb-tree-proj-dot" aria-hidden="true" />
                            <span className="tb-tree-node-name">{label}</span>
                            <span className="tb-tree-node-counts">
                              {waitCount > 0 && (
                                <span className="tb-tree-cnt tone-wait">
                                  <HandIcon className="size-3" aria-hidden="true" />
                                  {formatNumber(waitCount)}
                                </span>
                              )}
                              <span className="tb-tree-cnt-muted">{formatNumber(mainCount)}</span>
                            </span>
                          </button>
                          {renderStarButton(follow.scope_kind, follow.scope_id, fullName)}
                        </div>
                      );
                    })
                  ) : (
                    <p className="tb-tree-follows-empty">{t("tree.followsEmpty")}</p>
                  )}
                  {displayedNotices.map((notice) => {
                    const rawName =
                      notice.scope_kind === "project"
                        ? notice.label || displayProjectName(undefined, notice.project_key)
                        : displaySeriesName(notice.group_id ?? "", notice.label);
                    const displayName =
                      notice.scope_kind === "series" ? clipDisplayColumns(rawName, 20) : rawName;
                    return (
                      <FollowNoticeRow
                        key={`${notice.id}@${notice.time}`}
                        notice={notice}
                        displayName={displayName}
                        undoDisabled={
                          pendingFollowKey === `${notice.scope_kind}:${notice.scope_id}`
                        }
                        dismissDisabled={dismissingNoticeId === notice.id}
                        onUndo={(n) => void handleUndoNotice(n)}
                        onDismiss={(n) => void handleDismissNotice(n)}
                        onMounted={handleAckMountedNotice}
                      />
                    );
                  })}
                </section>
              </div>
              <button
                type="button"
                className="tb-tree-mobile-toggle"
                aria-expanded={mobileTreeOpen}
                onClick={() => setMobileTreeOpen((open) => !open)}
              >
                <FolderTreeIcon className="size-4" aria-hidden="true" />
                <span className="tb-tree-mobile-label">
                  {t("tree.mobileSwitcher", { label: mobileCurrentLabel })}
                </span>
                <ChevronRightIcon
                  className={`size-4 tb-tree-chev ${mobileTreeOpen ? "rot" : ""}`}
                  aria-hidden="true"
                />
              </button>

              <div className="tb-tree-projects">
                <div className="tb-tree-sec-head">
                  <FolderTreeIcon className="size-3.5" aria-hidden="true" />
                  <span>{t("tree.projectsHeading")}</span>
                  <span className="tb-tree-sec-hint">{t("tree.projectsHint")}</span>
                </div>

                {projects.length === 0 && <p className="tb-tree-empty">{t("tree.empty")}</p>}

                {projects.map((proj) => {
                  const isOpen = activeProject === proj.key;
                  const isProjSelected = isOpen && activeGroup === null && !parentFilterId;
                  const name = displayProjectName(proj, proj.key);
                  const partitioned = isOpen
                    ? partitionTreeSeries(proj.series, proj.nowComputed)
                    : null;

                  return (
                    <div key={proj.key} className={`tb-tree-proj ${isOpen ? "open" : ""}`}>
                      <div className="tb-tree-node-row">
                        <button
                          type="button"
                          className={`tb-tree-node tb-tree-proj-node ${isProjSelected ? "current" : ""}`}
                          aria-expanded={isOpen}
                          aria-current={isProjSelected ? "page" : undefined}
                          style={{ "--pc": projectColor(proj.key) } as React.CSSProperties}
                          onClick={() => selectProject(proj.key)}
                        >
                          <ChevronRightIcon
                            className={`size-3.5 tb-tree-chev ${isOpen ? "rot" : ""}`}
                            aria-hidden="true"
                          />
                          <span className="tb-tree-proj-dot" aria-hidden="true" />
                          <span className="tb-tree-node-name" title={name}>
                            {name}
                          </span>
                          <span className="tb-tree-node-counts">
                            {(proj.stopped ?? 0) > 0 && (
                              <span
                                className="tb-tree-cnt tone-stall"
                                title={t("tree.stoppedTitle")}
                              >
                                <PauseCircleIcon className="size-3" aria-hidden="true" />
                                {formatNumber(proj.stopped!)}
                              </span>
                            )}
                            {(proj.run ?? 0) > 0 && (
                              <span className="tb-tree-cnt tone-run">
                                <ActivityIcon className="size-3" aria-hidden="true" />
                                {formatNumber(proj.run!)}
                              </span>
                            )}
                            <span className="tb-tree-cnt-muted">
                              {formatNumber(
                                proj.nowComputed && proj.now !== null ? proj.now : proj.open,
                              )}
                            </span>
                          </span>
                        </button>
                        {renderStarButton("project", makeFollowScopeId("project", proj.key), name)}
                      </div>

                      {isOpen && partitioned && (
                        <div className="tb-tree-series-list">
                          {partitioned.active.map((ser) => renderSeriesTreeButton(proj, ser))}
                          {partitioned.rest.length > 0 && (
                            <TaskBoardFold
                              id={`tree-rest:${proj.key}`}
                              defaultOpen={partitioned.rest.some((s) => s.id === activeGroup)}
                              summary={t("tree.restSeries", { count: partitioned.rest.length })}
                            >
                              {partitioned.rest.map((ser) => renderSeriesTreeButton(proj, ser))}
                            </TaskBoardFold>
                          )}
                          {partitioned.shelvedOnly.length > 0 && (
                            <TaskBoardFold
                              id={`tree-shelf:${proj.key}`}
                              defaultOpen={partitioned.shelvedOnly.some(
                                (s) => s.id === activeGroup,
                              )}
                              summary={t("tree.shelvedSeries", {
                                count: partitioned.shelvedOnly.length,
                              })}
                            >
                              {partitioned.shelvedOnly.map((ser) => {
                                const fullName = displaySeriesName(ser.id, ser.name);
                                const isCurrent = activeGroup === ser.id;
                                const seriesScopeId = makeFollowScopeId("series", proj.key, ser.id);
                                return (
                                  <div key={ser.id} className="tb-tree-node-row">
                                    <button
                                      type="button"
                                      className={`tb-tree-node tb-tree-ser-node ${isCurrent ? "current" : ""}`}
                                      title={fullName}
                                      onClick={() => selectSeries(proj.key, ser.id)}
                                    >
                                      <span className="tb-tree-node-name">
                                        {clipDisplayColumns(fullName, 20)}
                                      </span>
                                      <span className="tb-tree-cnt-muted">
                                        {t("tree.shelvedCount", { count: ser.shelved ?? ser.open })}
                                      </span>
                                    </button>
                                    {renderStarButton("series", seriesScopeId, fullName)}
                                  </div>
                                );
                              })}
                            </TaskBoardFold>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </nav>

            {parentFilterId ? (
              renderParentPane()
            ) : activeProject !== null ? (
              <section
                className="tb-tree-pane"
                aria-label={activeGroup === null ? activeProjectTitle : activeSeriesTitle}
              >
                <header
                  className="tb-tree-pane-head"
                  style={{ "--pc": projectColor(activeProject) } as React.CSSProperties}
                >
                  <div className="tb-tree-pane-title">
                    {activeGroup === null ? (
                      <span className="tb-tree-pane-kind">{t("tree.projectKind")}</span>
                    ) : (
                      <span className="tb-tree-pane-kind">
                        <button
                          type="button"
                          className="tb-tree-crumb"
                          onClick={() => selectProject(activeProject)}
                        >
                          {t("tree.seriesKind", { project: activeProjectTitle })}
                        </button>
                      </span>
                    )}
                    <div className="tb-tree-pane-name">
                      <h2 title={activeGroup === null ? activeProjectTitle : activeSeriesTitle}>
                        {activeGroup === null ? activeProjectTitle : activeSeriesTitle}
                      </h2>
                      {activeGroup !== null && activeNativeSeries && (
                        <TaskBoardSeriesRename
                          projectId={activeNativeSeries.projectId}
                          seriesId={activeNativeSeries.seriesId}
                          name={activeSeriesTitle}
                        />
                      )}
                    </div>
                    {activeGroup !== null && activeNativeSeries?.description && (
                      <p className="rt-route-desc">{activeNativeSeries.description}</p>
                    )}
                  </div>
                  <div className="tb-tree-pane-counts">
                    {(projectPane?.stopped.length ?? seriesPane?.stopped.length ?? 0) > 0 && (
                      <span className="tb-ov-pill tone-stall">
                        {t("tree.headerStopped", {
                          count: projectPane?.stopped.length ?? seriesPane?.stopped.length ?? 0,
                        })}
                      </span>
                    )}
                    <span className="tb-ov-pill tone-run">
                      {t("tree.headerDoing", {
                        count: projectPane?.doingCount ?? seriesPane?.doingCount ?? 0,
                      })}
                    </span>
                    <span className="tb-ov-pill tone-idle">
                      {t("tree.headerFuture", {
                        count: projectPane?.futureCount ?? seriesPane?.futureCount ?? 0,
                      })}
                    </span>
                    <span className="tb-tree-cnt-muted">
                      {t("tree.headerNowRest", {
                        now: projectPane?.nowCount ?? seriesPane?.nowCount ?? 0,
                        rest: projectPane?.restCount ?? seriesPane?.restCount ?? 0,
                      })}
                    </span>
                  </div>
                </header>

                <div className="tb-tree-pane-body">
                  <TaskBoardFold
                    key={`proj-tl:${activeProject}`}
                    id={`proj-tl:${activeProject}`}
                    lazy
                    className="tb-tree-tl-fold"
                    summary={t("tree.timelineFold")}
                  >
                    <ProjectTimelineFoldBody
                      projectKey={activeProject}
                      seriesId={activeGroup}
                      sessions={sessions}
                      scheduled={scheduled}
                      onSelectTask={handleTimelineSelectTask}
                      onExpandTimeline={onExpandTimeline}
                    />
                  </TaskBoardFold>

                  {scopeOpenQuery.data?.truncated && (
                    <p role="status" className="tb-tree-truncated">
                      {t("tree.truncatedNotice", { count: scopeOpenQuery.data.tasks.length })}
                    </p>
                  )}

                  {scopeOpenQuery.isError && !scopeOpenQuery.data ? (
                    <div role="alert" className="tb-tree-inline-error">
                      <span>{t("tree.scopeLoadFailed")}</span>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => void scopeOpenQuery.refetch()}
                      >
                        {t("board.retry")}
                      </Button>
                    </div>
                  ) : scopeOpenQuery.isPending && !scopeOpenQuery.data ? (
                    <Spinner aria-label={t("board.loading")} className="mx-auto my-8 size-5" />
                  ) : activeGroup === null && projectPane ? (
                    <>
                      {projectPane.stopped.length > 0 && (
                        <div className="tb-tree-block tb-tree-block-wait">
                          <div className="tb-tree-block-head">
                            <PauseCircleIcon className="size-4 tone-stall" aria-hidden="true" />
                            <h3>{t("tree.stoppedTitle")}</h3>
                            <span className="tb-tree-cnt-muted">
                              {formatNumber(projectPane.stopped.length)}
                            </span>
                          </div>
                          <TaskRowList
                            tasks={projectPane.stopped}
                            now={now}
                            selectedId={selectedPanelId}
                            expandedIds={expandedIds}
                            onToggleExpand={toggleExpand}
                            sessionsById={sessionsById}
                            onOpenTask={handleOpenTask}
                            scopeChildrenByParentId={scopeChildrenByParentId}
                          />
                        </div>
                      )}

                      {projectPane.activeSeries.map((block) =>
                        renderProjectSeriesBlock(block, false),
                      )}

                      {projectPane.quietSeries.length > 0 && (
                        <TaskBoardFold
                          id={`proj-quiet:${activeProject}`}
                          className="tb-tree-section-fold"
                          summary={t("tree.quietSeriesFold", {
                            count: projectPane.quietSeries.length,
                            tasks: projectPane.quietSeries.reduce((sum, s) => sum + s.totalOpen, 0),
                          })}
                        >
                          {projectPane.quietSeries.map((block) =>
                            renderProjectSeriesBlock(block, true),
                          )}
                        </TaskBoardFold>
                      )}

                      {projectPane.shelved.length > 0 && (
                        <TaskBoardFold
                          id={`proj-shelf:${activeProject}`}
                          className="tb-tree-section-fold"
                          summary={t("tree.shelvedFold", { count: projectPane.shelved.length })}
                        >
                          <TaskRowList
                            tasks={projectPane.shelved}
                            now={now}
                            selectedId={selectedPanelId}
                            expandedIds={expandedIds}
                            onToggleExpand={toggleExpand}
                            sessionsById={sessionsById}
                            onOpenTask={handleOpenTask}
                            scopeChildrenByParentId={scopeChildrenByParentId}
                          />
                        </TaskBoardFold>
                      )}

                      {projectPane.stopped.length === 0 &&
                        projectPane.activeSeries.length === 0 &&
                        projectPane.quietSeries.length === 0 &&
                        projectPane.shelved.length === 0 && (
                          <p className="tb-tree-empty">{t("tree.noMatching")}</p>
                        )}
                    </>
                  ) : activeGroup !== null && seriesPane ? (
                    <>
                      {seriesPane.stopped.length > 0 && (
                        <div className="tb-tree-block tb-tree-block-wait">
                          <div className="tb-tree-block-head">
                            <PauseCircleIcon className="size-4 tone-stall" aria-hidden="true" />
                            <h3>{t("tree.stoppedTitle")}</h3>
                            <span className="tb-tree-cnt-muted">
                              {formatNumber(seriesPane.stopped.length)}
                            </span>
                          </div>
                          <TaskRowList
                            tasks={seriesPane.stopped}
                            now={now}
                            selectedId={selectedPanelId}
                            expandedIds={expandedIds}
                            onToggleExpand={toggleExpand}
                            sessionsById={sessionsById}
                            onOpenTask={handleOpenTask}
                            scopeChildrenByParentId={scopeChildrenByParentId}
                          />
                        </div>
                      )}

                      <div className="tb-tree-block">
                        <div className="tb-tree-block-head">
                          <ActivityIcon className="size-4 tone-run" aria-hidden="true" />
                          <h3>{t("tree.doingTitle")}</h3>
                          <span className="tb-tree-cnt-muted">
                            {formatNumber(seriesPane.doingCount)}
                          </span>
                        </div>
                        <TaskRowList
                          tasks={seriesPane.doingNow}
                          emptyLabel={t("tree.noNowDoing")}
                          now={now}
                          selectedId={selectedPanelId}
                          expandedIds={expandedIds}
                          onToggleExpand={toggleExpand}
                          sessionsById={sessionsById}
                          onOpenTask={handleOpenTask}
                          scopeChildrenByParentId={scopeChildrenByParentId}
                        />
                        {seriesPane.doingRest.length > 0 && (
                          <TaskBoardFold
                            id={`ser-rest:${activeProject}:${activeGroup}`}
                            summary={t("tree.doingRestFold", {
                              count: seriesPane.doingRest.length,
                            })}
                          >
                            <TaskRowList
                              tasks={seriesPane.doingRest}
                              now={now}
                              selectedId={selectedPanelId}
                              expandedIds={expandedIds}
                              onToggleExpand={toggleExpand}
                              sessionsById={sessionsById}
                              onOpenTask={handleOpenTask}
                              scopeChildrenByParentId={scopeChildrenByParentId}
                            />
                          </TaskBoardFold>
                        )}
                      </div>

                      <div className="tb-tree-block">
                        <div className="tb-tree-block-head">
                          <ClockIcon className="size-4" aria-hidden="true" />
                          <h3>{t("tree.futureTitle")}</h3>
                          <span className="tb-tree-cnt-muted">
                            {formatNumber(seriesPane.futureCount)}
                          </span>
                        </div>
                        <TaskRowList
                          tasks={seriesPane.future}
                          emptyLabel={t("tree.noFuture")}
                          now={now}
                          selectedId={selectedPanelId}
                          expandedIds={expandedIds}
                          onToggleExpand={toggleExpand}
                          sessionsById={sessionsById}
                          onOpenTask={handleOpenTask}
                          scopeChildrenByParentId={scopeChildrenByParentId}
                        />
                      </div>

                      {seriesDoneSplit && (
                        <div className="tb-tree-block">
                          <div className="tb-tree-block-head">
                            <CircleCheckIcon className="size-4 tone-done" aria-hidden="true" />
                            <h3>{t("tree.doneTitle")}</h3>
                            <span className="tb-tree-cnt-muted">
                              {t("tree.doneRecentHint", { count: DONE_TOP })}
                            </span>
                          </div>
                          {seriesDoneInitialQuery.isPending && !seriesDoneInitialQuery.data ? (
                            <Spinner
                              aria-label={t("board.loading")}
                              className="mx-auto my-4 size-4"
                            />
                          ) : (
                            <>
                              <TaskRowList
                                tasks={seriesDoneSplit.top}
                                emptyLabel={t("tree.doneEmpty")}
                                now={now}
                                selectedId={selectedPanelId}
                                expandedIds={expandedIds}
                                onToggleExpand={toggleExpand}
                                sessionsById={sessionsById}
                                onOpenTask={handleOpenTask}
                              />
                              {seriesDoneSplit.earlierCount > 0 && (
                                <TaskBoardFold
                                  key={`ser-done30:${activeProject}:${activeGroup}`}
                                  id={`ser-done30:${activeProject}:${activeGroup}`}
                                  lazy
                                  summary={t("tree.doneEarlierSummary", {
                                    count: seriesDoneSplit.earlierCount,
                                    pageSize: DONE_PAGE,
                                  })}
                                >
                                  <SeriesDonePager
                                    project={activeProject}
                                    group={activeGroup}
                                    monthCutoffIso={monthCutoffIso}
                                    weekCutoffIso={weekCutoffIso}
                                    initialNextCursor={seriesDoneInitialQuery.data?.nextCursor}
                                    earlierUsesInitialCursor={
                                      seriesDoneSplit.earlierUsesInitialCursor
                                    }
                                    totalPages={seriesDoneSplit.earlierPages}
                                    now={now}
                                    selectedId={selectedPanelId}
                                    expandedIds={expandedIds}
                                    onToggleExpand={toggleExpand}
                                    sessionsById={sessionsById}
                                    onOpenTask={handleOpenTask}
                                  />
                                </TaskBoardFold>
                              )}
                              {seriesDoneSplit.hasOlder && onOpenHistory && (
                                <div className="tb-tree-history-handoff">
                                  <span className="tb-tree-cnt-muted">
                                    {t("tree.doneOlderPrompt")}
                                  </span>
                                  <button
                                    type="button"
                                    className="tb-ov-link"
                                    onClick={() => onOpenHistory(activeProject, activeGroup)}
                                  >
                                    {t("tree.doneMoreHistory")}
                                    <ChevronRightIcon
                                      className="size-3.5 inline"
                                      aria-hidden="true"
                                    />
                                  </button>
                                </div>
                              )}
                            </>
                          )}
                        </div>
                      )}

                      {seriesPane.shelved.length > 0 && (
                        <TaskBoardFold
                          id={`ser-shelf:${activeProject}:${activeGroup}`}
                          className="tb-tree-section-fold"
                          summary={t("tree.shelvedFold", { count: seriesPane.shelved.length })}
                        >
                          <TaskRowList
                            tasks={seriesPane.shelved}
                            now={now}
                            selectedId={selectedPanelId}
                            expandedIds={expandedIds}
                            onToggleExpand={toggleExpand}
                            sessionsById={sessionsById}
                            onOpenTask={handleOpenTask}
                          />
                        </TaskBoardFold>
                      )}
                    </>
                  ) : null}
                </div>
              </section>
            ) : null}
          </div>
        )}
      </section>
    </TreeAttentionContext.Provider>
  );
}
