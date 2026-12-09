import { Segmented } from "@/components/ui/segmented";
import { boardAttention, countWaitingRows, nextAttentionDeadlineMs } from "./boardAttentionData";
import { TaskBoardAttention } from "./TaskBoardAttention";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  CheckIcon,
  CircleAlertIcon,
  HandIcon,
  HistoryIcon,
  LayoutDashboardIcon,
  ListTreeIcon,
  RefreshCwIcon,
  RouteIcon,
  SettingsIcon,
} from "lucide-react";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { useLocation, useNavigate } from "@/lib/routing";
import { Spinner } from "@/components/ui/spinner";
import { taskIdentity, useTaskBoardData, type BoardTask, type TaskSource } from "./taskBoardData";
import {
  useBoardQuota,
  useBoardQuotaCosts,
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
  boardViews,
  useBoardPreferences,
  type BoardView,
} from "./taskBoardPreferences";
import {
  BoardAppearanceControls,
  BoardClock,
  TaskBoardDisplaySettings,
  useBoardAppearance,
} from "./TaskBoardDisplaySettings";
import { TaskBoardQuotaPanel } from "./TaskBoardQuota";
import { TaskBoardHostsPanel } from "./TaskBoardHosts";
import { TaskBoardDetail } from "./TaskBoardDetail";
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
import { useBoardFilters } from "./BoardFilterBar";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { isLookupSummary } from "./taskBoardCardData";
import { BoardLegend } from "./boardTags";
import {
  useAttentionList,
  useUnifiedSchedule,
  type AttentionRowRecord,
  type ReminderReceiptRecord,
} from "./taskAttentionApi";
import {
  formatTimelineHash,
  mergeOverviewWithSessions,
  parseTimelineHash,
  useTaskBoardItem,
  useTaskBoardOverview,
  type WaitKindId,
} from "./taskBoardOverviewData";
import { TaskBoardOverview, TaskBoardOverviewWaitDrawer } from "./TaskBoardOverview";
import { TaskBoardTimelinePage, type TimelineTarget } from "./TaskBoardTimeline";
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
const EMPTY_REMINDERS: ReminderReceiptRecord[] = [];

const BOARD_VIEW_ICONS: Record<BoardView, typeof LayoutDashboardIcon> = {
  overview: LayoutDashboardIcon,
  sessions: ListTreeIcon,
  routes: RouteIcon,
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
  return (
    <BoardRefreshContext.Provider value={preferences.refresh}>
      <TaskBoardContent
        preferences={preferences}
        updatePreferences={updatePreferences}
        storage={storage}
      />
    </BoardRefreshContext.Provider>
  );
}

function TaskBoardContent({
  preferences,
  updatePreferences,
  storage,
}: {
  preferences: ReturnType<typeof useBoardPreferences>[0];
  updatePreferences: ReturnType<typeof useBoardPreferences>[1];
  storage: string;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [followToggling, setFollowToggling] = useState(false);
  const timelineRoute = useMemo(() => parseTimelineHash(location.hash), [location.hash]);
  const timelineReturnRef = useRef<{
    view: ReturnType<typeof useBoardPreferences>[0]["view"];
    scrollY: number;
    pushed: boolean;
  }>({ view: "overview", scrollY: 0, pushed: false });
  const prevTimelineActiveRef = useRef(timelineRoute.active);

  useEffect(() => {
    if (prevTimelineActiveRef.current && !timelineRoute.active) {
      const saved = timelineReturnRef.current;
      timelineReturnRef.current = { view: "overview", scrollY: 0, pushed: false };
      requestAnimationFrame(() => window.scrollTo(0, saved.scrollY));
    }
    prevTimelineActiveRef.current = timelineRoute.active;
  }, [timelineRoute.active]);

  const isOverviewSurface = timelineRoute.active || preferences.view === "overview";
  const isTreeSurface = !timelineRoute.active && preferences.view === "routes";
  const overviewScope = timelineRoute.active ? timelineRoute.scope : null;

  const overviewQuery = useTaskBoardOverview(overviewScope, isOverviewSurface);
  const tasksQuery = useTaskBoardData(!isOverviewSurface && !isTreeSurface);
  const sessionsQuery = useBoardSessions();
  const system = useBoardSystem();
  const quota = useBoardQuota();
  const schedule = useBoardSchedule();
  const appearance = useBoardAppearance(preferences);
  const boardFilters = useBoardFilters();
  const detailReturnTarget = useRef<HTMLDivElement>(null);
  const sidePanel = useBoardSidePanel(detailReturnTarget);
  const boardControls = { ...boardFilters, sidePanel, preferences, updatePreferences };
  const [selectedTask, setSelectedTask] = useState<BoardTask | null>(null);
  const [sidePanelContextTasks, setSidePanelContextTasks] = useState<BoardTask[]>([]);
  const [treeScopeTasks, setTreeScopeTasks] = useState<BoardTask[]>([]);
  const [panel, setPanel] = useState<
    "waiting" | "exceptions" | "running" | "quota" | "hosts" | null
  >(null);
  const [overviewWaitKind, setOverviewWaitKind] = useState<WaitKindId | "all" | null>(null);
  const quotaCosts = useBoardQuotaCosts(panel === "quota");
  const liveTasks = tasksQuery.data?.tasks;
  const tasks = liveTasks ?? EMPTY_TASKS;
  const activeBoardTasks = isTreeSurface ? treeScopeTasks : tasks;
  const sources = tasksQuery.data?.sources ?? EMPTY_SOURCES;
  const sessions = sessionsQuery.data ?? EMPTY_SESSIONS;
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

  const selected =
    selectedTask &&
    (sidePanelTasks.find((task) => taskIdentity(task) === taskIdentity(selectedTask)) ??
      (isLookupSummary(selectedTask) ? selectedTask : undefined));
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
  const activeCardTask = linkedTask ?? selected;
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
  const attentionItems = nativeAttentionOn
    ? (attentionList.data?.items ?? EMPTY_ATTENTION_ITEMS)
    : EMPTY_ATTENTION_ITEMS;
  const hubEnabled = attentionHubAvailable(info);
  const hubSchedule = useUnifiedSchedule(
    undefined,
    hubEnabled && (!isOverviewSurface || panel !== null),
  );
  const unconfirmedReminders = hubEnabled
    ? (hubSchedule.data?.unconfirmed_deliveries ?? EMPTY_REMINDERS)
    : EMPTY_REMINDERS;
  const attentionByRef = useMemo(
    () => new Map<string, AttentionRowRecord>(attentionItems.map((row) => [row.ref, row])),
    [attentionItems],
  );

  const mergedOverview = useMemo(() => {
    const raw = overviewQuery.data;
    if (!raw || !raw.waiting || !raw.timeline || !raw.tiles) return null;
    return mergeOverviewWithSessions(raw, prompts.sessions, scheduledTasks);
  }, [overviewQuery.data, prompts.sessions, scheduledTasks]);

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
        unconfirmedReminders,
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
    unconfirmedReminders,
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
  const running = attention.running;
  const selectedRows =
    panel === "waiting"
      ? attention.waiting
      : panel === "exceptions"
        ? attention.anomalies
        : running;

  const detailTrigger = useRef<HTMLElement | null>(null);
  const closeDetail = () => {
    setSelectedTask(null);
    detailTrigger.current?.focus();
  };
  const select = (task: BoardTask, contextTasks?: BoardTask[]) => {
    if (!document.activeElement?.closest(".tb-dc"))
      detailTrigger.current = document.activeElement as HTMLElement;
    setSidePanelContextTasks(contextTasks?.length ? contextTasks : []);
    setSelectedTask(task);
  };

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

  const openTimelinePage = useCallback(
    (scope: string | null) => {
      timelineReturnRef.current = {
        view: preferences.view,
        scrollY: window.scrollY,
        pushed: true,
      };
      setOverviewWaitKind(null);
      setPanel(null);
      navigate({
        pathname: location.pathname,
        search: location.search,
        hash: formatTimelineHash(scope),
      });
      window.scrollTo(0, 0);
    },
    [location.pathname, location.search, navigate, preferences.view],
  );

  const closeTimelinePage = useCallback(() => {
    const saved = timelineReturnRef.current;
    if (saved.pushed) {
      navigate(-1);
      return;
    }
    navigate(
      {
        pathname: location.pathname,
        search: location.search,
        hash: "",
      },
      { replace: true },
    );
    updatePreferences({ view: saved.view === "settings" ? "overview" : saved.view });
    requestAnimationFrame(() => window.scrollTo(0, saved.scrollY));
  }, [location.pathname, location.search, navigate, updatePreferences]);

  const switchTab = useCallback(
    (view: BoardView | "settings") => {
      if (timelineRoute.active) {
        timelineReturnRef.current = { view: "overview", scrollY: 0, pushed: false };
        navigate(
          {
            pathname: location.pathname,
            search: location.search,
            hash: "",
          },
          { replace: true },
        );
      }
      setOverviewWaitKind(null);
      setPanel(null);
      updatePreferences({ view });
    },
    [location.pathname, location.search, navigate, timelineRoute.active, updatePreferences],
  );

  const handleSelectProject = useCallback(
    (projectKey: string) => {
      boardFilters.onFilterChange({
        ...boardFilters.filters,
        project: projectKey || undefined,
        group: undefined,
        parent: undefined,
      });
      switchTab("routes");
    },
    [boardFilters, switchTab],
  );

  const handleOpenHistory = useCallback(
    (projectKey: string, groupId: string) => {
      boardFilters.onFilterChange({
        ...boardFilters.filters,
        project: projectKey || undefined,
        group: projectKey ? groupId : groupId || undefined,
      });
      switchTab("history");
    },
    [boardFilters, switchTab],
  );

  const inlineDetail = selected && (
    <TaskBoardDetail
      key={taskIdentity(selected)}
      task={selected}
      sourceCache={tasksQuery.data?.sourceCaches?.[selected["omnigent.ai:source"]]}
      tasks={sidePanelTasks}
      sessions={sessions}
      onSelect={(task) =>
        select(
          task,
          sidePanelContextTasks.length
            ? sidePanelContextTasks.some((item) => taskIdentity(item) === taskIdentity(task))
              ? sidePanelContextTasks
              : [...sidePanelContextTasks, task]
            : undefined,
        )
      }
      onClose={closeDetail}
      followSeries={cardFollowAction}
    />
  );

  const navValue: BoardView | "" =
    !timelineRoute.active && (boardViews as readonly string[]).includes(preferences.view)
      ? (preferences.view as BoardView)
      : "";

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
      <header className="tb-page-header">
        <nav className="tb-view-tabs" aria-label={t("board.views")}>
          <Segmented
            label={t("board.views")}
            className="flex-wrap"
            value={navValue as BoardView}
            onChange={(view) => switchTab(view)}
            options={boardViews.map((value) => {
              const Icon = BOARD_VIEW_ICONS[value];
              return {
                value,
                label: (
                  <>
                    <Icon className="size-4" />
                    {t(`view.${value}`)}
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
          <button
            type="button"
            className={`tb-ov-wait-chip ${waiting === 0 ? "calm" : ""}`}
            aria-label={t("band.count", { count: waiting, label: t("band.waiting") })}
            aria-expanded={isOverviewSurface ? overviewWaitKind !== null : panel === "waiting"}
            onClick={() => {
              if (isOverviewSurface && mergedOverview) {
                setPanel(null);
                setOverviewWaitKind((current) => (current ? null : "all"));
              } else {
                setPanel((current) => (current === "waiting" ? null : "waiting"));
              }
            }}
          >
            <HandIcon className="size-3.5" aria-hidden="true" />
            {t("overview.waitChip", { count: waiting })}
          </button>
          {exceptions > 0 && (
            <button
              type="button"
              className="tb-ov-wait-chip tb-ov-exc-chip"
              aria-label={t("band.count", { count: exceptions, label: t("band.exceptions") })}
              aria-expanded={panel === "exceptions"}
              onClick={() => {
                setOverviewWaitKind(null);
                setPanel((current) => (current === "exceptions" ? null : "exceptions"));
              }}
            >
              <CircleAlertIcon className="size-3.5" aria-hidden="true" />
              {t("band.count", { count: exceptions, label: t("band.exceptions") })}
            </button>
          )}
          {preferences.view !== "settings" && <BoardLegend />}
          <BoardClock />
          <BoardAppearanceControls preferences={preferences} update={updatePreferences} />
          <button
            type="button"
            className="tb-gear"
            aria-label={t("display.settings")}
            aria-pressed={!timelineRoute.active && preferences.view === "settings"}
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

      {overviewWaitKind !== null && mergedOverview && (
        <TaskBoardOverviewWaitDrawer
          merged={mergedOverview}
          filterKind={overviewWaitKind}
          onClose={() => setOverviewWaitKind(null)}
          onSelectTask={openTaskRefInPanel}
          onSelectSession={openSessionInPanel}
        />
      )}

      {(panel === "quota" || panel === "hosts") && (
        <section className="tb-attention" aria-label={t(`band.${panel}`)}>
          <header>
            <h2>{t(`band.${panel}`)}</h2>
            <Button variant="ghost" size="sm" onClick={() => setPanel(null)}>
              {t("detail.close")}
            </Button>
          </header>
          {panel === "quota" ? (
            <TaskBoardQuotaPanel
              accounts={quota.data?.accounts ?? []}
              costs={quotaCosts.data?.accounts}
              preferences={preferences}
              update={updatePreferences}
            />
          ) : (
            <TaskBoardHostsPanel hosts={system.data?.hosts ?? []} />
          )}
        </section>
      )}
      {panel && panel !== "quota" && panel !== "hosts" && (
        <section className="tb-attention" aria-label={t(`band.${panel}`)}>
          <header>
            <h2>{t(`band.${panel}`)}</h2>
            <Button variant="ghost" size="sm" onClick={() => setPanel(null)}>
              {t("detail.close")}
            </Button>
          </header>
          {!selectedRows.length && (
            <p>{t(panel === "waiting" && prompts.loading ? "board.loading" : "waiting.empty")}</p>
          )}
          <TaskBoardAttention
            key={panel}
            rows={selectedRows}
            sidePanel={sidePanel}
            orderable={panel === "waiting"}
            clearedCount={panel === "waiting" ? attention.clearedSinceYesterday : undefined}
          />
        </section>
      )}

      {isOverviewSurface && !timelineRoute.active && overviewQuery.isError && (
        <ReadFailure label={t("overview.loadFailed")} retry={() => void overviewQuery.refetch()} />
      )}
      {!isOverviewSurface && !isTreeSurface && tasksQuery.isError && (
        <ReadFailure label={t("board.loadFailed")} retry={() => void tasksQuery.refetch()} />
      )}
      {sessionsQuery.isError && (
        <ReadFailure label={t("sessions.failed")} retry={() => void sessionsQuery.refetch()} />
      )}
      {timelineRoute.active ? (
        <TaskBoardTimelinePage
          timeline={mergedOverview?.timeline ?? null}
          scopeTitle={scopeTitle}
          loading={overviewQuery.isPending && !mergedOverview}
          error={overviewQuery.isError && !mergedOverview}
          onRetry={() => void overviewQuery.refetch()}
          onClose={closeTimelinePage}
          onSelectTask={openTaskRefInPanel}
        />
      ) : preferences.view === "overview" ? (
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
            onNavigateView={(view) => switchTab(view)}
            onOpenWaitingPanel={(kind) => {
              setPanel(null);
              setOverviewWaitKind(kind);
            }}
            onOpenQuota={() => {
              setOverviewWaitKind(null);
              setPanel((current) => (current === "quota" ? null : "quota"));
            }}
            onExpandTimeline={() => openTimelinePage(null)}
            onSelectTask={openTaskRefInPanel}
            onSelectSession={openSessionInPanel}
            onSelectProject={handleSelectProject}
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
      {!timelineRoute.active &&
        (["history", "today"] as const).map((view) =>
          preferences.view === view && tasksQuery.data ? (
            <TaskBoardActivity
              inlineDetail={nativeAttentionOn || panel ? undefined : inlineDetail}
              key={view}
              view={view}
              hiddenSources={view === "history" ? preferences.hiddenSources : []}
              historyScope={
                view === "history" && (boardFilters.filters.project || boardFilters.filters.group)
                  ? { project: boardFilters.filters.project, group: boardFilters.filters.group }
                  : undefined
              }
              sourceCaches={tasksQuery.data?.sourceCaches}
              sources={tasksQuery.data?.sources}
              tasks={tasks}
              sessions={sessions}
              onSelect={(task, contextTasks) => {
                const extra = contextTasks?.length ? contextTasks : [task];
                if (nativeAttentionOn) {
                  setSidePanelContextTasks(extra);
                  sidePanel.open(
                    taskIdentity(task),
                    document.activeElement instanceof HTMLElement
                      ? document.activeElement
                      : undefined,
                  );
                } else {
                  select(task, extra);
                }
              }}
            />
          ) : null,
        )}
      {!timelineRoute.active && preferences.view === "settings" && (
        <TaskBoardDisplaySettings
          preferences={preferences}
          update={updatePreferences}
          storage={storage}
          sources={sources}
          accounts={quota.data?.accounts ?? []}
          hosts={system.data?.hosts ?? []}
        />
      )}
      {!timelineRoute.active &&
        (preferences.view === "sessions" || preferences.view === "routes") &&
        (preferences.view === "sessions" ? (
          sessionsQuery.isPending ? (
            <Spinner aria-label={t("board.loading")} className="mx-auto my-12 size-5" />
          ) : (
            <TaskBoardSessions
              sessions={sessions}
              tasks={tasks}
              replyTier={preferences.replyTier}
              sourceCaches={tasksQuery.data?.sourceCaches}
              sidePanel={sidePanel}
              onView={(view) => switchTab(view as BoardView)}
            />
          )
        ) : (
          <TaskBoardRoutes
            boardControls={boardControls}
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
            onScopeTasksChange={setTreeScopeTasks}
            onExpandTimeline={openTimelinePage}
            onOpenHistory={handleOpenHistory}
          />
        ))}
    </div>
  );

  return (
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
            if (next) sidePanel.open(sessionPanelId(next));
          } else {
            const task = sidePanelTasks[linkedIndex + direction];
            if (task) sidePanel.open(taskIdentity(task));
          }
        }}
      >
        {panelSessionId ? (
          <TaskBoardSessionDetail
            sessionId={panelSessionId}
            sessions={prompts.sessions}
            tasks={tasks}
            sourceCaches={tasksQuery.data?.sourceCaches}
            sidePanel={sidePanel}
          />
        ) : linkedTask ? (
          <TaskBoardDetail
            key={taskIdentity(linkedTask)}
            inSidePanel
            task={linkedTask}
            sourceCache={tasksQuery.data?.sourceCaches?.[linkedTask["omnigent.ai:source"]]}
            tasks={sidePanelTasks.length ? sidePanelTasks : [linkedTask]}
            sessions={prompts.sessions}
            followSeries={cardFollowAction}
            onSelect={(task) => {
              // A related task the board has not loaded joins the panel's context to open.
              if (isLookupSummary(task))
                setSidePanelContextTasks((context) => [
                  ...context.filter((item) => taskIdentity(item) !== taskIdentity(task)),
                  task,
                ]);
              sidePanel.open(taskIdentity(task));
            }}
            onClose={sidePanel.close}
          />
        ) : singleItemQuery.isError ? (
          <ReadFailure label={t("board.loadFailed")} retry={() => void singleItemQuery.refetch()} />
        ) : (!isOverviewSurface && !isTreeSurface && tasksQuery.isPending) ||
          (singleItemQuery.isPending && singleItemQuery.fetchStatus !== "idle") ? (
          <Spinner aria-label={t("board.loading")} />
        ) : (
          <p>{t("sidePanel.missing")}</p>
        )}
      </SidePanel>
    </div>
  );
}
