import { Segmented } from "@/components/ui/segmented";
import { boardAttention, countWaitingRows, nextAttentionDeadlineMs } from "./boardAttentionData";
import { TaskBoardAttention } from "./TaskBoardAttention";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  CheckIcon,
  CircleAlertIcon,
  ClockIcon,
  FilesIcon,
  HandIcon,
  HistoryIcon,
  LayoutDashboardIcon,
  ListTreeIcon,
  MenuIcon,
  RefreshCwIcon,
  RouteIcon,
  SettingsIcon,
  SquareIcon,
} from "lucide-react";
import { taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { toast } from "sonner";
import { useLocation } from "@/lib/routing";
import { isFramePath } from "@/lib/boardFrame";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { getCurrentUserId } from "@/lib/identity";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { Spinner } from "@/components/ui/spinner";
import { taskIdentity, useTaskBoardData, type BoardTask, type TaskSource } from "./taskBoardData";
import {
  useBoardQuota,
  useBoardSchedule,
  useBoardSessions,
  useBoardPromptSessions,
  useBoardSilentSessions,
  useBoardSystem,
  type BoardSchedule,
  type BoardSession,
} from "./taskBoardNative";
import {
  BoardRefreshContext,
  boardPageFromHash,
  boardViews,
  useBoardPreferences,
  type BoardPage,
  type BoardView,
} from "./taskBoardPreferences";
import {
  BoardAppearanceControls,
  BoardClock,
  TaskBoardDisplaySettings,
  useBoardAppearance,
} from "./TaskBoardDisplaySettings";
import { TaskBoardDetail } from "./TaskBoardDetail";
import { TaskBoardDocuments } from "./TaskBoardDocuments";
import type { DocJumpTarget } from "./taskBoardDocumentsData";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import { taskScopeGroupId, taskScopeProjectKey } from "./taskBoardTreeModel";
import {
  sessionPanelId,
  sessionIdForPanel,
  TaskBoardSessionDetail,
  TaskBoardSessions,
} from "./TaskBoardSessions";
import { t } from "./taskBoardText";
import { TaskBoardActivity } from "./TaskBoardActivity";
import {
  useBoardFilters,
  readBoardFilters,
  writeBoardFilters,
  type BoardFilters,
} from "./BoardFilterBar";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { isLookupSummary } from "./taskBoardCardData";
import { BoardLegend } from "./boardTags";
import {
  patchAttentionItem,
  taskRef,
  useAttentionList,
  type AttentionRowRecord,
} from "./taskAttentionApi";
import {
  formatTimelineHash,
  mergeOverviewWithSessions,
  parseTimelineHash,
  useTaskBoardItem,
  useTaskBoardOverview,
  type WaitKindId,
  type OverviewTaskItem,
} from "./taskBoardOverviewData";
import {
  TaskBoardOverview,
  TaskBoardOverviewWaitDrawer,
  TaskBoardUnattendedList,
  unattendedTaskRevision,
  type MovingListProps,
} from "./TaskBoardOverview";
import {
  TaskBoardStoppedList,
  useBoardSessionActions,
  type StoppedListProps,
} from "./TaskBoardStopped";
import {
  isMovingState,
  isStoppedState,
  sessionActivityState,
  useSessionHoldClock,
  useStoppedSessions,
} from "./taskBoardLiveness";
import type { SessionScope } from "./taskBoardSessionData";
import { TaskBoardTimelinePage, type TimelineTarget } from "./TaskBoardTimeline";
import { BoardTabState, useBoardTabMemory, useBoardTabState } from "./taskBoardTabState";
import { BOARD_OPEN_ITEM_PARAM, BoardLayers } from "./taskBoardLayers";
import { useBoardKeyboard } from "./boardKeyboard";
import {
  deleteTaskBoardFollow,
  makeFollowScopeId,
  putTaskBoardFollow,
  useTaskBoardFollows,
} from "./taskBoardFollowsData";

const EMPTY_ATTENTION_ITEMS: AttentionRowRecord[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];
const EMPTY_TASKS: BoardTask[] = [];
const EMPTY_SOURCES: TaskSource[] = [];
const EMPTY_SCHEDULES: BoardSchedule[] = [];

const BOARD_VIEW_ICONS: Record<BoardView, typeof LayoutDashboardIcon> = {
  overview: LayoutDashboardIcon,
  sessions: ListTreeIcon,
  routes: RouteIcon,
  timeline: ClockIcon,
  documents: FilesIcon,
  history: HistoryIcon,
};

function parseTaskIdentityRef(item: string | null): TimelineTarget | null {
  if (!item || sessionIdForPanel(item)) return null;
  try {
    const parsed = JSON.parse(item) as unknown;
    if (
      Array.isArray(parsed) &&
      parsed.length === 2 &&
      typeof parsed[0] === "string" &&
      typeof parsed[1] === "string"
    ) {
      return { source: parsed[0], uid: parsed[1] };
    }
  } catch {
    return null;
  }
  return null;
}

function ReadFailure({ label, retry }: { label: string; retry: () => void }) {
  return (
    <div role="alert" className="tb-read-error">
      <span>{label}</span>
      <Button size="sm" variant="ghost" onClick={retry}>
        {t("board.retry")}
      </Button>
    </div>
  );
}

export function TaskBoardPage() {
  const [preferences, updatePreferences, storage] = useBoardPreferences();
  const { state, owner } = useBoardTabMemory();
  return (
    <BoardRefreshContext.Provider value={preferences.refresh}>
      <BoardTabState.Provider value={state.tabState}>
        <TaskBoardContent
          key={owner}
          memory={state}
          preferences={preferences}
          updatePreferences={updatePreferences}
          storage={storage}
        />
      </BoardTabState.Provider>
    </BoardRefreshContext.Provider>
  );
}

function TaskBoardContent({
  preferences,
  updatePreferences,
  storage,
  memory,
}: {
  preferences: ReturnType<typeof useBoardPreferences>[0];
  updatePreferences: ReturnType<typeof useBoardPreferences>[1];
  storage: string;
  memory: ReturnType<typeof useBoardTabMemory>["state"];
}) {
  const location = useLocation();
  const mobile = useIsMobileViewport();
  const queryClient = useQueryClient();
  const [followToggling, setFollowToggling] = useState(false);
  const [docJump, setDocJump] = useState<DocJumpTarget | null>(null);
  const [unattendedMarks, setUnattendedMarks] = useBoardTabState<ReadonlyMap<string, string>>(
    "overview.unattendedMarks",
    () => new Map(),
  );
  const view = boardPageFromHash(location.hash) ?? preferences.view;
  const timelineRoute = useMemo(() => parseTimelineHash(location.hash), [location.hash]);
  const isTimeline = view === "timeline";
  const isOverviewSurface = isTimeline || view === "overview";
  const isTreeSurface = view === "routes";
  const [sessionScope, setSessionScope] = useBoardTabState<SessionScope>("sessions.scope", "move");
  const overviewScope = isTimeline ? timelineRoute.scope : null;

  const overviewQuery = useTaskBoardOverview(overviewScope, true, timelineRoute.series);
  const documentsAvailable = view === "documents" || Boolean(overviewQuery.data?.docs_today);
  const historyQuery =
    view === "history" ? new URLSearchParams(location.hash.slice(1)).get("q") : null;
  const tasksQuery = useTaskBoardData(!isOverviewSurface && !isTreeSurface && view !== "documents");
  const sessionsQuery = useBoardSessions();
  const system = useBoardSystem();
  const quota = useBoardQuota();
  const schedule = useBoardSchedule();
  const appearance = useBoardAppearance(preferences);
  const boardFilters = useBoardFilters(memory.filters);
  const pageHeader = useRef<HTMLElement>(null);
  const detailReturnTarget = useRef<HTMLDivElement>(null);
  const sidePanel = useBoardSidePanel(detailReturnTarget, boardFilters.search);
  const panelOpen = sidePanel.item !== null;
  const stoppedPanel = sidePanel.item === "overview:stopped";
  const { tabRoutes, tabScroll } = memory;
  useLayoutEffect(() => {
    const params = new URLSearchParams(boardFilters.search);
    params.delete(BOARD_OPEN_ITEM_PARAM);
    tabRoutes.set(view, { hash: location.hash, search: params.toString() });
  }, [boardFilters.search, location.hash, tabRoutes, view]);
  useLayoutEffect(() => {
    const scroll = detailReturnTarget.current?.closest<HTMLElement>(
      "[data-testid=task-board-scroll]",
    );
    if (!scroll) return;
    const target = tabScroll.get(view) ?? 0;
    scroll.scrollTop = target;
    const initial = scroll.scrollTop;
    let restore: ResizeObserver | undefined;
    const cancelRestore = () => {
      restore?.disconnect();
      restore = undefined;
    };
    const save = () => {
      // Assigning the requested offset to a short page can itself emit scroll.
      if (restore && scroll.scrollTop === initial) return;
      cancelRestore();
      tabScroll.set(view, scroll.scrollTop);
    };
    const content = detailReturnTarget.current;
    if (content && initial < target && typeof ResizeObserver !== "undefined") {
      restore = new ResizeObserver(() => {
        if (scroll.scrollTop !== initial) {
          save();
          return;
        }
        if (scroll.scrollHeight - scroll.clientHeight < target) return;
        cancelRestore();
        scroll.scrollTop = target;
      });
      restore.observe(content);
    }
    scroll.addEventListener("scroll", save, { passive: true });
    return () => {
      cancelRestore();
      scroll.removeEventListener("scroll", save);
    };
  }, [tabScroll, view]);
  useLayoutEffect(() => {
    if (!panelOpen) return;
    const header = pageHeader.current;
    const layout = detailReturnTarget.current?.parentElement;
    const scroll = layout?.closest<HTMLElement>("[data-testid=task-board-scroll]");
    if (!header || !layout || !scroll) return;
    const placePanel = () => {
      const top = Math.max(
        header.getBoundingClientRect().bottom,
        scroll.getBoundingClientRect().top,
      );
      layout.style.setProperty("--tb-panel-top", `${top}px`);
    };
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(placePanel);
    observer?.observe(header);
    observer?.observe(scroll);
    scroll.addEventListener("scroll", placePanel, { passive: true });
    placePanel();
    return () => {
      observer?.disconnect();
      scroll.removeEventListener("scroll", placePanel);
      layout.style.removeProperty("--tb-panel-top");
    };
  }, [panelOpen]);
  useBoardKeyboard({ Escape: sidePanel.closeTop }, sidePanel.top?.kind === "sheet");
  const boardControls = { ...boardFilters, sidePanel, preferences, updatePreferences };
  const [sidePanelContextTasks, setSidePanelContextTasks] = useState<BoardTask[]>([]);
  const [treeScope, setTreeScope] = useState({ tasks: EMPTY_TASKS, ready: false });
  const treeScopeTasks = treeScope.tasks;
  const updateTreeScope = useCallback((tasks: BoardTask[], ready: boolean) => {
    setTreeScope({ tasks, ready });
  }, []);
  const panel =
    sidePanel.item === "attention:waiting"
      ? "waiting"
      : sidePanel.item === "attention:exceptions"
        ? "exceptions"
        : null;
  const waitPrefix = "overview:waiting:";
  const overviewWaitKind = sidePanel.item?.startsWith(waitPrefix)
    ? (sidePanel.item.slice(waitPrefix.length) as WaitKindId | "all")
    : null;
  const liveTasks = tasksQuery.data?.tasks;
  const tasks = liveTasks ?? EMPTY_TASKS;
  const activeBoardTasks = isTreeSurface ? treeScopeTasks : tasks;
  const sources = tasksQuery.data?.sources ?? EMPTY_SOURCES;
  const sessions = sessionsQuery.data ?? EMPTY_SESSIONS;
  const sessionCounts = overviewQuery.data?.sessions;
  const stoppedQuery = useStoppedSessions(
    Boolean(sessionCounts) && (view === "overview" || stoppedPanel || view === "sessions"),
    overviewQuery.dataUpdatedAt,
  );
  const activityNow = useSessionHoldClock(
    sessions,
    view === "overview" || view === "sessions" || stoppedPanel,
  );
  const stoppedRows = useMemo(() => {
    const cached = new Map(sessions.map((row) => [row.id, row]));
    const page = new Map(
      (stoppedQuery.data?.pages ?? []).flatMap(({ items }) =>
        items.map((row) => [row.id, row] as const),
      ),
    );
    const result = [...page.values()].flatMap((row) => {
      const latest = cached.get(row.id);
      if (!latest || (latest.updated_at ?? 0) < (row.updated_at ?? 0)) return [row];
      const state = sessionActivityState(latest, activityNow);
      if (state && !isStoppedState(state)) return [];
      return [
        {
          ...row,
          ...latest,
          liveness: state ?? row.liveness,
          linked_task: row.linked_task,
          last_message_preview: row.last_message_preview ?? latest.last_message_preview,
        },
      ];
    });
    if (sessionCounts) {
      for (const row of sessions) {
        if (
          !page.has(row.id) &&
          isOwnerLevel(row.permission_level ?? null) &&
          row.liveness === "settling" &&
          sessionActivityState(row, activityNow) === "stopped"
        )
          result.push({ ...row, liveness: "stopped" });
      }
    }
    return result;
  }, [sessions, stoppedQuery.data, activityNow, sessionCounts]);
  const stoppedById = useMemo(
    () => new Map(stoppedRows.map((row) => [row.id, row])),
    [stoppedRows],
  );
  const actionRows = useMemo(() => {
    const rows = new Map(stoppedById);
    for (const row of sessions) rows.set(row.id, row);
    return rows;
  }, [sessions, stoppedById]);
  const sessionActions = useBoardSessionActions(actionRows);
  const viewerId = getCurrentUserId();
  const movingRows = useMemo(() => {
    const offlineHosts = new Set(
      (system.data?.hosts ?? []).filter((h) => h.state === "offline").map((h) => h.host_id),
    );
    const items = sessions.filter((row) => {
      if (row.owner != null && row.owner !== viewerId) return false;
      const state = sessionActivityState(row, activityNow);
      if (state) return isMovingState(state);
      const hid = row.effective_host_id ?? row.host_id;
      const hostOnline =
        (row.hostObservation?.hostOnline ?? row.host_online) !== false &&
        (!hid || !offlineHosts.has(hid));
      return !row.archived && row.status !== "archived" && row.status === "running" && hostOnline;
    });
    items.sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
    return items;
  }, [sessions, system.data?.hosts, viewerId, activityNow]);
  const scheduledTasks = schedule.data?.scheduled_tasks ?? EMPTY_SCHEDULES;

  const sidePanelTasks = useMemo(() => {
    const base = isTreeSurface ? treeScopeTasks : (liveTasks ?? []);
    if (!sidePanelContextTasks.length) return base;
    const byId = new Map(base.map((task) => [taskIdentity(task), task]));
    for (const extra of sidePanelContextTasks) {
      const id = taskIdentity(extra);
      if (!byId.has(id)) byId.set(id, extra);
    }
    return [...byId.values()];
  }, [isTreeSurface, liveTasks, sidePanelContextTasks, treeScopeTasks]);

  const linkedIndex =
    sidePanel.item === null
      ? -1
      : sidePanelTasks.findIndex((task) => taskIdentity(task) === sidePanel.item);
  const linkedFromList = sidePanelTasks[linkedIndex];
  const panelSessionId = sessionIdForPanel(sidePanel.item);
  const sidePanelTaskRef = useMemo(() => parseTaskIdentityRef(sidePanel.item), [sidePanel.item]);
  const singleItemQuery = useTaskBoardItem(
    sidePanelTaskRef?.source ?? null,
    sidePanelTaskRef?.uid ?? null,
    !panelSessionId && !linkedFromList && Boolean(sidePanelTaskRef),
  );
  const linkedTask = linkedFromList ?? singleItemQuery.data;
  const activeCardTask = linkedTask;
  const cardFollowsQuery = useTaskBoardFollows(Boolean(activeCardTask));
  const cardSeriesScopeId = useMemo(() => {
    if (!activeCardTask) return null;
    const projectKey = taskScopeProjectKey(activeCardTask);
    const groupId = taskScopeGroupId(activeCardTask);
    return makeFollowScopeId("series", projectKey, groupId);
  }, [activeCardTask]);
  const cardSeriesFollowed = useMemo(() => {
    if (!cardSeriesScopeId) return false;
    return (cardFollowsQuery.data?.follows ?? []).some(
      (f) => f.scope_kind === "series" && f.scope_id === cardSeriesScopeId,
    );
  }, [cardFollowsQuery.data?.follows, cardSeriesScopeId]);
  const handleToggleCardSeriesFollow = useCallback(async () => {
    if (!cardSeriesScopeId || followToggling) return;
    setFollowToggling(true);
    try {
      if (cardSeriesFollowed) {
        await deleteTaskBoardFollow("series", cardSeriesScopeId);
        showToast(t("tree.unfollowedToast"));
      } else {
        await putTaskBoardFollow({ scope_kind: "series", scope_id: cardSeriesScopeId });
        showToast(t("tree.followedToast"));
      }
      await queryClient.invalidateQueries({ queryKey: ["taskBoard", "follows"] });
    } catch {
      showToast(t("tree.followFailedToast"));
    } finally {
      setFollowToggling(false);
    }
  }, [cardSeriesFollowed, cardSeriesScopeId, followToggling, queryClient]);
  const cardFollowAction = cardSeriesScopeId
    ? {
        followed: cardSeriesFollowed,
        pending: followToggling,
        onToggle: () => void handleToggleCardSeriesFollow(),
      }
    : undefined;

  const silentSessions = useBoardSilentSessions(sessions);
  const silentKey = silentSessions.map((session) => session.id).join("\0");
  const silentIds = useMemo(() => new Set(silentKey ? silentKey.split("\0") : []), [silentKey]);
  const prompts = useBoardPromptSessions(sessions);
  const info = useServerInfo();
  const nativeAttentionOn = taskBoardNativeAttentionAvailable(info);
  const attentionList = useAttentionList(
    undefined,
    undefined,
    nativeAttentionOn && (!isOverviewSurface || panel !== null),
  );
  const markedAttentionList = useAttentionList(
    "marked",
    undefined,
    nativeAttentionOn && (!isOverviewSurface || panel !== null),
  );
  const attentionItems = nativeAttentionOn
    ? (attentionList.data?.items ?? EMPTY_ATTENTION_ITEMS)
    : EMPTY_ATTENTION_ITEMS;
  const attentionByRef = useMemo(() => {
    const map = new Map<string, AttentionRowRecord>(attentionItems.map((row) => [row.ref, row]));
    if (nativeAttentionOn) {
      for (const row of markedAttentionList.data?.items ?? EMPTY_ATTENTION_ITEMS) {
        map.set(row.ref, row);
      }
    }
    return map;
  }, [attentionItems, markedAttentionList.data?.items, nativeAttentionOn]);

  const mergedOverview = useMemo(() => {
    const raw = overviewQuery.data;
    if (!raw || !raw.waiting || !raw.timeline || !raw.tiles) return null;
    return mergeOverviewWithSessions(raw, prompts.sessions, scheduledTasks);
  }, [overviewQuery.data, prompts.sessions, scheduledTasks]);
  const serverUnattended = overviewQuery.data?.waiting?.stalled;
  useEffect(() => {
    // A failed or scoped refresh cannot confirm a reported task's server mark.
    if (!nativeAttentionOn || !overviewQuery.isSuccess || overviewScope || !serverUnattended)
      return;
    setUnattendedMarks((marks) => {
      if (!marks.size) return marks;
      const stillListed = new Set(
        serverUnattended.map((task) => JSON.stringify([task.source, task.uid])),
      );
      const pending = new Map([...marks].filter(([key]) => stillListed.has(key)));
      return pending.size === marks.size ? marks : pending;
    });
  }, [
    nativeAttentionOn,
    overviewQuery.isSuccess,
    overviewScope,
    serverUnattended,
    setUnattendedMarks,
  ]);
  const unattended = mergedOverview?.overview.waiting.stalled ?? [];
  const visibleUnattended = unattended.filter(
    (task) =>
      unattendedMarks.get(JSON.stringify([task.source, task.uid])) !== unattendedTaskRevision(task),
  );
  const taskHiddenByMark = useCallback(
    (task: BoardTask) => unattendedMarks.get(taskIdentity(task)) === unattendedTaskRevision(task),
    [unattendedMarks],
  );
  async function markReportedTask(task: OverviewTaskItem, shelve: boolean) {
    const key = JSON.stringify([task.source, task.uid]);
    const revision = unattendedTaskRevision(task);
    const ref = taskRef({ "omnigent.ai:source": task.source, uid: task.uid });
    const clearMark = () =>
      setUnattendedMarks((previous) => {
        if (previous.get(key) !== revision) return previous;
        const remaining = new Map(previous);
        remaining.delete(key);
        return remaining;
      });
    const persist = async (mark: "shelved" | "closed" | null) => {
      if (!nativeAttentionOn) return;
      await patchAttentionItem(ref, { board_mark: mark });
      await Promise.all(
        ["overview", "tasks", "tree", "attention"].map((queryName) =>
          queryClient.invalidateQueries({ queryKey: ["taskBoard", queryName] }),
        ),
      );
    };
    setUnattendedMarks((previous) => new Map(previous).set(key, revision));
    try {
      await persist(shelve ? "shelved" : "closed");
    } catch {
      clearMark();
      toast.error(t("stopped.taskActionFailed"));
      return;
    }
    toast.success(t(shelve ? "stopped.reportShelved" : "stopped.reportClosed"), {
      action: {
        label: t("stopped.undo"),
        onClick: () => {
          void persist(null).then(clearMark, () => toast.error(t("stopped.taskActionFailed")));
        },
      },
    });
  }

  const [attentionClockTick, setAttentionClockTick] = useState(0);
  const { attention, nextAttentionDeadline } = useMemo(() => {
    void attentionClockTick;
    const now = Date.now();
    return {
      attention: boardAttention(
        activeBoardTasks,
        prompts.sessions,
        silentIds,
        now,
        preferences.replyTier,
        attentionItems,
      ),
      nextAttentionDeadline: nextAttentionDeadlineMs(
        activeBoardTasks,
        prompts.sessions,
        attentionItems,
        now,
      ),
    };
  }, [
    activeBoardTasks,
    prompts.sessions,
    silentIds,
    preferences.replyTier,
    attentionItems,
    attentionClockTick,
  ]);
  useEffect(() => {
    if (nextAttentionDeadline === null) return;
    const delay = Math.max(1, Math.min(nextAttentionDeadline - Date.now(), 2_147_483_647));
    const timer = setTimeout(() => setAttentionClockTick((tick) => tick + 1), delay);
    return () => clearTimeout(timer);
  }, [nextAttentionDeadline, attentionClockTick]);

  const waiting =
    isOverviewSurface && mergedOverview
      ? mergedOverview.waitCount
      : countWaitingRows(attention.waiting);
  const exceptions = attention.anomalies.length;
  const selectedRows = panel === "waiting" ? attention.waiting : attention.anomalies;

  const openTaskRefInPanel = useCallback(
    (target: TimelineTarget) => {
      const id = JSON.stringify([target.source, target.uid]);
      sidePanel.open(
        id,
        document.activeElement instanceof HTMLElement ? document.activeElement : undefined,
      );
    },
    [sidePanel],
  );

  const openSessionInPanel = useCallback(
    (sessionId: string) => {
      sidePanel.open(
        sessionPanelId(sessionId),
        document.activeElement instanceof HTMLElement ? document.activeElement : undefined,
      );
    },
    [sidePanel],
  );

  const switchTab = useCallback(
    (nextView: BoardPage, filters?: BoardFilters, targetHash?: string) => {
      setSidePanelContextTasks([]);
      const saved = tabRoutes.get(nextView);
      const search = writeBoardFilters(
        new URLSearchParams(location.search),
        filters ?? readBoardFilters(new URLSearchParams(saved?.search)),
      ).toString();
      const hash =
        targetHash ??
        (nextView === view
          ? location.hash
          : saved?.hash || (nextView === "timeline" ? "#tab=tl" : `#tab=${nextView}`));
      sidePanel.changeTab(hash, search, nextView === view);
    },
    [location.hash, location.search, sidePanel, tabRoutes, view],
  );

  function openSessionScope(scope: SessionScope) {
    if (view !== "sessions") memory.tabState.set("sessions.page", 0);
    setSessionScope(scope);
    switchTab("sessions");
  }

  const overviewProjectNames = useMemo(
    () => new Map((overviewQuery.data?.projects ?? []).map(({ key, name }) => [key, name ?? key])),
    [overviewQuery.data?.projects],
  );
  const overviewHostNames = useMemo(
    () =>
      new Map((system.data?.hosts ?? []).map(({ host_id, name }) => [host_id, name || host_id])),
    [system.data?.hosts],
  );

  const stoppedList: StoppedListProps = {
    rows: stoppedRows,
    count: sessionCounts?.stopped ?? 0,
    now: activityNow,
    loading: Boolean(sessionCounts) && stoppedQuery.isPending,
    failed: stoppedQuery.isError && !stoppedQuery.data,
    retry: () => void stoppedQuery.refetch(),
    loadMore: stoppedQuery.hasNextPage ? () => void stoppedQuery.fetchNextPage() : undefined,
    loadingMore: stoppedQuery.isFetchingNextPage,
    actions: sessionActions,
    askPrefixes: preferences.askPrefixes,
    projectNames: overviewProjectNames,
    hostNames: overviewHostNames,
    onSelectTask: openTaskRefInPanel,
    onSelectSession: openSessionInPanel,
    onOpenSessions: () => openSessionScope("stop"),
  };

  const movingCounts = sessionCounts?.moving;
  const movingList: MovingListProps = {
    rows: movingRows,
    count: movingCounts
      ? movingCounts.running + movingCounts.background + movingCounts.timer
      : (mergedOverview?.runningSessionCount ?? movingRows.length),
    loading: sessionsQuery.isPending && sessions.length === 0,
    failed: sessionsQuery.isError && sessions.length === 0,
    retry: () => void sessionsQuery.refetch(),
    now: activityNow,
    projectNames: overviewProjectNames,
    hostNames: overviewHostNames,
    onSelectTask: openTaskRefInPanel,
    onSelectSession: openSessionInPanel,
    onOpenSessions: () => openSessionScope("move"),
  };

  const renderUnattendedActions = (task: OverviewTaskItem) => (
    <>
      <button className="tb-ov-btn" type="button" onClick={() => void markReportedTask(task, true)}>
        {t("stopped.shelveTask")}
      </button>
      <button
        className="tb-ov-btn"
        type="button"
        onClick={() => void markReportedTask(task, false)}
      >
        {t("stopped.closeTask")}
      </button>
    </>
  );

  const openTimelinePage = useCallback(
    (project: string | null, series?: string | null) =>
      switchTab("timeline", undefined, formatTimelineHash(project, series)),
    [switchTab],
  );

  const handleSelectProject = useCallback(
    (projectKey: string) => {
      switchTab("routes", {
        project: projectKey || undefined,
      });
    },
    [switchTab],
  );

  const handleOpenHistory = useCallback(
    (projectKey: string, groupId: string | undefined, query?: string) => {
      switchTab(
        "history",
        { project: projectKey || undefined, group: groupId },
        query ? `#${new URLSearchParams({ tab: "history", q: query })}` : "#tab=history",
      );
    },
    [switchTab],
  );

  const navValue = boardViews.find((tab) => tab === view);
  const counts: Partial<Record<BoardView, number>> = {
    sessions: sessionCounts
      ? sessionCounts.moving.running + sessionCounts.moving.background + sessionCounts.moving.timer
      : mergedOverview?.runningSessionCount,
    routes: mergedOverview?.overview.tiles.now,
    documents: overviewQuery.data?.docs_today?.n,
  };

  const openDocuments = useCallback(
    (target?: DocJumpTarget) => {
      if (target) setDocJump(target);
      if (view === "documents") {
        sidePanel.close();
      } else {
        switchTab("documents");
      }
    },
    [view, sidePanel, switchTab],
  );

  const scopeTitle = useMemo(() => {
    if (!overviewScope || !overviewQuery.data) return null;
    const match = overviewQuery.data.projects.find((p) => p.key === overviewScope);
    return match?.name || overviewScope;
  }, [overviewScope, overviewQuery.data]);

  const board = (
    <div
      className={`tb-page ${appearance.dark ? "dark" : ""}`}
      ref={detailReturnTarget}
      tabIndex={-1}
    >
      <header ref={pageHeader} className="tb-page-header">
        <div className="tb-board-heading">
          {mobile && !isFramePath(location.pathname) && (
            <button
              type="button"
              className="tb-board-menu tb-ov-btn"
              aria-label={t("board.openNavigation")}
              aria-expanded={sidePanel.top?.kind === "sidebar"}
              onClick={() => sidePanel.openLayer("sidebar", "app")}
            >
              <MenuIcon className="size-4" aria-hidden="true" />
            </button>
          )}
          <h1>{t("board.title")}</h1>
        </div>
        <nav className="tb-view-tabs" aria-label={t("board.views")}>
          <Segmented
            label={t("board.views")}
            className="flex-wrap"
            value={navValue as BoardView}
            onChange={(nextView) => switchTab(nextView)}
            options={boardViews.map((value) => {
              const Icon = BOARD_VIEW_ICONS[value];
              return {
                value,
                label: (
                  <>
                    <Icon className="size-4" aria-hidden="true" />
                    {t(`view.${value}`)}
                    {counts[value] !== undefined && (
                      <span className="tb-view-count" aria-hidden="true">
                        {counts[value]}
                      </span>
                    )}
                  </>
                ),
              };
            })}
          />
        </nav>
        <div className="tb-header-controls">
          {isOverviewSurface && (
            <button
              type="button"
              className="tb-ov-btn"
              aria-label={t("overview.refreshNow")}
              title={t("overview.refreshNow")}
              onClick={() => void overviewQuery.refetch()}
            >
              <RefreshCwIcon className="size-3.5" aria-hidden="true" />
            </button>
          )}
          {sessionCounts && (
            <button
              type="button"
              className="tb-ov-wait-chip tb-stopped-chip"
              aria-label={t("stopped.count", { count: sessionCounts.stopped })}
              aria-expanded={stoppedPanel}
              onClick={(event) => {
                if (stoppedPanel) sidePanel.close();
                else sidePanel.open("overview:stopped", event.currentTarget);
              }}
            >
              <SquareIcon className="size-3" fill="currentColor" aria-hidden />
              {t("stopped.count", { count: sessionCounts.stopped })}
              {sessionCounts.failed > 0 && (
                <span className="tb-stopped-chip-failed">
                  {t("stopped.failCount", { count: sessionCounts.failed })}
                </span>
              )}
            </button>
          )}
          {!sessionCounts && (
            <button
              type="button"
              className={`tb-ov-wait-chip ${waiting === 0 ? "calm" : ""}`}
              aria-label={t("band.count", { count: waiting, label: t("band.waiting") })}
              aria-expanded={isOverviewSurface ? overviewWaitKind !== null : panel === "waiting"}
              onClick={(event) => {
                if (overviewWaitKind || panel === "waiting") sidePanel.close();
                else
                  sidePanel.open(
                    isOverviewSurface && mergedOverview ? `${waitPrefix}all` : "attention:waiting",
                    event.currentTarget,
                  );
              }}
            >
              <HandIcon className="size-3.5" aria-hidden="true" />
              {t("overview.waitChip", { count: waiting })}
            </button>
          )}
          {!sessionCounts && exceptions > 0 && (
            <button
              type="button"
              className="tb-ov-wait-chip tb-ov-exc-chip"
              aria-label={t("band.count", { count: exceptions, label: t("band.exceptions") })}
              aria-expanded={panel === "exceptions"}
              onClick={(event) => {
                if (panel === "exceptions") sidePanel.close();
                else sidePanel.open("attention:exceptions", event.currentTarget);
              }}
            >
              <CircleAlertIcon className="size-3.5" aria-hidden="true" />
              {t("band.count", { count: exceptions, label: t("band.exceptions") })}
            </button>
          )}
          {view !== "settings" && (
            <span className="tb-header-legend">
              <BoardLegend />
            </span>
          )}
          <BoardClock />
          <BoardAppearanceControls preferences={preferences} update={updatePreferences} />
          <button
            type="button"
            className="tb-gear"
            aria-label={t("display.settings")}
            aria-pressed={view === "settings"}
            onClick={() => switchTab("settings")}
          >
            <SettingsIcon size={17} />
          </button>
        </div>
      </header>

      {!isOverviewSurface && nativeAttentionOn && attention.watchedCount > 0 && (
        <p className="tb-watched-sub">
          {t("attn.band.watchedSummary", { count: attention.watchedCount })}
        </p>
      )}
      {!isOverviewSurface && nativeAttentionOn && attention.clearedSinceYesterday > 0 && (
        <p className="tb-cleared-summary">
          <CheckIcon size={13} aria-hidden="true" />
          {t("attn.band.cleared", { count: attention.clearedSinceYesterday })}
        </p>
      )}
      {nativeAttentionOn && attentionList.isError && (
        <ReadFailure
          label={t("attn.error.loadAttention")}
          retry={() => void attentionList.refetch()}
        />
      )}
      {!isOverviewSurface &&
        nativeAttentionOn &&
        (attentionList.data?.partial?.length ?? 0) > 0 && (
          <p role="status" className="tb-band-empty">
            {t("attn.partialNotice")}
          </p>
        )}
      {!isOverviewSurface && nativeAttentionOn && attentionList.hasMore && (
        <div className="mb-2 flex justify-end">
          <Button
            size="sm"
            variant="ghost"
            type="button"
            disabled={attentionList.loadingMore}
            onClick={attentionList.loadMore}
          >
            {t("attn.loadMore")}
          </Button>
        </div>
      )}

      {view === "overview" && overviewQuery.isError && (
        <ReadFailure label={t("overview.loadFailed")} retry={() => void overviewQuery.refetch()} />
      )}
      {!isOverviewSurface && !isTreeSurface && tasksQuery.isError && (
        <ReadFailure label={t("board.loadFailed")} retry={() => void tasksQuery.refetch()} />
      )}
      {sessionsQuery.isError && (
        <ReadFailure label={t("sessions.failed")} retry={() => void sessionsQuery.refetch()} />
      )}
      {isTimeline ? (
        <TaskBoardTimelinePage
          timeline={mergedOverview?.timeline ?? null}
          overview={overviewQuery.data}
          scopeTitle={scopeTitle}
          loading={overviewQuery.isPending && !mergedOverview}
          error={overviewQuery.isError && !mergedOverview}
          onRetry={() => void overviewQuery.refetch()}
          project={overviewScope}
          series={timelineRoute.series ?? null}
          onScopeChange={openTimelinePage}
          onSelectTask={openTaskRefInPanel}
        />
      ) : view === "overview" ? (
        overviewQuery.isPending && !mergedOverview ? (
          <Spinner aria-label={t("board.loading")} className="mx-auto my-12 size-5" />
        ) : mergedOverview ? (
          <TaskBoardOverview
            merged={mergedOverview}
            hosts={system.data?.hosts ?? []}
            accounts={quota.data?.accounts ?? []}
            preferences={preferences}
            hostsLoading={system.isPending}
            hostsFailed={system.isError}
            onRetryHosts={() => void system.refetch()}
            stopped={stoppedList}
            movingList={movingList}
            unattendedTasks={visibleUnattended}
            renderUnattendedActions={renderUnattendedActions}
            hiddenUnattended={unattended.length - visibleUnattended.length}
            onOpenMoving={() => openSessionScope("move")}
            updatePreferences={updatePreferences}
            saveFailed={storage === "failed"}
            onExpandTimeline={() => openTimelinePage(null)}
            onSelectTask={openTaskRefInPanel}
            onSelectProject={handleSelectProject}
            onOpenDocuments={documentsAvailable ? openDocuments : undefined}
          />
        ) : null
      ) : null}

      {!isOverviewSurface &&
        !isTreeSurface &&
        Object.keys(tasksQuery.data?.sourceStates ?? {}).length > 0 && (
          <p role="status" className="tb-band-empty">
            {t("board.sourceUpdating")}
          </p>
        )}
      {view === "documents" && (
        <TaskBoardDocuments
          sessions={prompts.sessions}
          hosts={system.data?.hosts ?? []}
          preferences={preferences}
          updatePreferences={updatePreferences}
          jumpTarget={docJump}
          onConsumeJump={() => setDocJump(null)}
          onOpenTask={(target) => {
            if ("source" in target) openTaskRefInPanel(target);
            else sidePanel.open(taskIdentity(target));
          }}
          onOpenSession={openSessionInPanel}
          onOpenHistory={({ project, group, query }) =>
            handleOpenHistory(project ?? "", group, query)
          }
        />
      )}
      {(["history", "today"] as const).map((activityView) =>
        view === activityView && tasksQuery.data ? (
          <TaskBoardActivity
            key={activityView}
            view={activityView}
            hiddenSources={activityView === "history" ? preferences.hiddenSources : []}
            historyScope={
              activityView === "history" &&
              (boardFilters.filters.project ||
                boardFilters.filters.group !== undefined ||
                historyQuery)
                ? {
                    project: boardFilters.filters.project,
                    group: boardFilters.filters.group,
                    query: historyQuery ?? undefined,
                  }
                : undefined
            }
            sourceCaches={tasksQuery.data?.sourceCaches}
            sources={tasksQuery.data?.sources}
            tasks={tasks}
            sessions={sessions}
            onSelect={(task, contextTasks) => {
              setSidePanelContextTasks(contextTasks?.length ? contextTasks : [task]);
              sidePanel.open(taskIdentity(task));
            }}
          />
        ) : null,
      )}
      {view === "settings" && (
        <TaskBoardDisplaySettings
          preferences={preferences}
          update={updatePreferences}
          storage={storage}
          sources={sources}
          accounts={quota.data?.accounts ?? []}
          hosts={system.data?.hosts ?? []}
        />
      )}
      {(view === "sessions" || view === "routes") &&
        (view === "sessions" ? (
          sessionsQuery.isPending ? (
            <Spinner aria-label={t("board.loading")} className="mx-auto my-12 size-5" />
          ) : (
            <TaskBoardSessions
              sessions={sessions}
              activityNow={activityNow}
              stoppedRows={stoppedRows}
              modern={Boolean(sessionCounts)}
              selectedScope={sessionScope}
              onSelectScope={setSessionScope}
              tasks={tasks}
              replyTier={preferences.replyTier}
              sourceCaches={tasksQuery.data?.sourceCaches}
              sidePanel={sidePanel}
              onView={switchTab}
            />
          )
        ) : (
          <TaskBoardRoutes
            boardControls={boardControls}
            taskHiddenByMark={taskHiddenByMark}
            sessions={sessions}
            sources={sources.filter((source) => !preferences.hiddenSources.includes(source.id))}
            hiddenSources={preferences.hiddenSources}
            scheduled={scheduledTasks}
            attentionByRef={attentionByRef}
            onSelect={(task, contextTasks) => {
              if (contextTasks?.length) setSidePanelContextTasks(contextTasks);
              else setSidePanelContextTasks([task]);
            }}
            onSelectTaskRef={openTaskRefInPanel}
            onScopeTasksChange={updateTreeScope}
            onExpandTimeline={openTimelinePage}
            onOpenHistory={handleOpenHistory}
          />
        ))}
    </div>
  );

  return (
    <BoardLayers.Provider value={sidePanel}>
      <div
        className={`tb-side-panel-layout ${appearance.dark ? "dark" : ""}`}
        style={appearance.style}
      >
        {board}
        <SidePanel
          controller={sidePanel}
          title={t("sidePanel.title")}
          onStep={(direction) => {
            if (panelSessionId) {
              const visible = [
                ...new Set(
                  Array.from(
                    detailReturnTarget.current?.querySelectorAll<HTMLElement>(
                      ".tb-session-line[data-session-id]",
                    ) ?? [],
                    (row) => row.dataset.sessionId!,
                  ),
                ),
              ];
              const index = visible.indexOf(panelSessionId);
              const next = index >= 0 ? visible[index + direction] : undefined;
              if (next) sidePanel.replace(sessionPanelId(next));
            } else {
              const task = sidePanelTasks[linkedIndex + direction];
              if (task) sidePanel.replace(taskIdentity(task));
            }
          }}
        >
          {stoppedPanel ? (
            <TaskBoardStoppedList
              {...stoppedList}
              onSelectTask={({ source, uid }) =>
                sidePanel.openNested(JSON.stringify([source, uid]))
              }
              onSelectSession={(id) => sidePanel.openNested(sessionPanelId(id))}
            />
          ) : sidePanel.item === "overview:unattended" && mergedOverview ? (
            <TaskBoardUnattendedList
              tasks={visibleUnattended}
              onSelectTask={({ source, uid }) =>
                sidePanel.openNested(JSON.stringify([source, uid]))
              }
              renderActions={renderUnattendedActions}
            />
          ) : overviewWaitKind && mergedOverview ? (
            <TaskBoardOverviewWaitDrawer
              merged={mergedOverview}
              filterKind={overviewWaitKind}
              nativeAttentionOn={nativeAttentionOn}
              onClose={sidePanel.close}
              onSelectTask={({ source, uid }) =>
                sidePanel.openNested(JSON.stringify([source, uid]))
              }
              onSelectSession={(sessionId) => sidePanel.openNested(sessionPanelId(sessionId))}
            />
          ) : panel ? (
            <section className="tb-attention" aria-label={t(`band.${panel}`)}>
              <h2>{t(`band.${panel}`)}</h2>
              {!selectedRows.length && (
                <p>
                  {t(panel === "waiting" && prompts.loading ? "board.loading" : "waiting.empty")}
                </p>
              )}
              <TaskBoardAttention
                key={panel}
                rows={selectedRows}
                sidePanel={sidePanel}
                inPanel
                orderable={panel === "waiting"}
                clearedCount={panel === "waiting" ? attention.clearedSinceYesterday : undefined}
              />
            </section>
          ) : panelSessionId ? (
            <TaskBoardSessionDetail
              sessionId={panelSessionId}
              sessions={prompts.sessions}
              seed={stoppedById.get(panelSessionId)}
              activityNow={activityNow}
              sessionActions={sessionCounts ? sessionActions : undefined}
              tasks={tasks}
              sourceCaches={tasksQuery.data?.sourceCaches}
              sidePanel={sidePanel}
              onOpenDocuments={documentsAvailable ? openDocuments : undefined}
            />
          ) : linkedTask ? (
            <TaskBoardDetail
              key={taskIdentity(linkedTask)}
              inSidePanel
              task={linkedTask}
              sourceCache={tasksQuery.data?.sourceCaches?.[linkedTask["omnigent.ai:source"]]}
              tasks={sidePanelTasks.length ? sidePanelTasks : [linkedTask]}
              relationContextReady={!isTreeSurface || treeScope.ready}
              sessions={prompts.sessions}
              followSeries={cardFollowAction}
              boardMark={(() => {
                const row = attentionByRef.get(taskRef(linkedTask));
                return row && row.board_mark_active !== false ? (row.board_mark ?? null) : null;
              })()}
              onOpenSession={(sessionId) => sidePanel.openNested(sessionPanelId(sessionId))}
              onSelect={(task) => {
                // A related task the board has not loaded joins the panel's context to open.
                if (isLookupSummary(task))
                  setSidePanelContextTasks((context) => [
                    ...context.filter((item) => taskIdentity(item) !== taskIdentity(task)),
                    task,
                  ]);
                sidePanel.openNested(taskIdentity(task));
              }}
              onClose={sidePanel.close}
              onOpenDocuments={documentsAvailable ? openDocuments : undefined}
            />
          ) : singleItemQuery.isError ? (
            <ReadFailure
              label={t("board.loadFailed")}
              retry={() => void singleItemQuery.refetch()}
            />
          ) : (!isOverviewSurface && !isTreeSurface && tasksQuery.isPending) ||
            (singleItemQuery.isPending && singleItemQuery.fetchStatus !== "idle") ? (
            <Spinner aria-label={t("board.loading")} />
          ) : (
            <p>{t("sidePanel.missing")}</p>
          )}
        </SidePanel>
      </div>
    </BoardLayers.Provider>
  );
}
