import { Segmented } from "@/components/ui/segmented";
import { boardAttention, countWaitingRows } from "./boardAttentionData";
import { TaskBoardAttention } from "./TaskBoardAttention";
import { boardExitProps } from "@/lib/boardFrame";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import { Link, useLocation, useNavigate } from "@/lib/routing";
import { Spinner } from "@/components/ui/spinner";
import { taskIdentity, useTaskBoardData, type BoardTask, type TaskSource } from "./taskBoardData";
import { clipDisplayWidth } from "./taskBoardWidth";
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
import { TaskBoardDetail, BoardDate, taskTitle } from "./TaskBoardDetail";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import { TaskBoardSearch } from "./TaskBoardSearch";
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
import { useAttentionList, useUnifiedSchedule, type AttentionRowRecord } from "./taskAttentionApi";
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

const EMPTY_ATTENTION_ITEMS: AttentionRowRecord[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];
const EMPTY_TASKS: BoardTask[] = [];
const EMPTY_SOURCES: TaskSource[] = [];
const EMPTY_SCHEDULES: BoardSchedule[] = [];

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
  const overviewScope = timelineRoute.active ? timelineRoute.scope : null;

  const overviewQuery = useTaskBoardOverview(overviewScope, isOverviewSurface);
  const tasksQuery = useTaskBoardData(!isOverviewSurface);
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
  const [taskSelection, setTaskSelection] = useState<string[]>([]);
  const [panel, setPanel] = useState<
    "waiting" | "exceptions" | "running" | "quota" | "hosts" | null
  >(null);
  const [overviewWaitKind, setOverviewWaitKind] = useState<WaitKindId | "all" | null>(null);
  const quotaCosts = useBoardQuotaCosts(panel === "quota");
  const liveTasks = tasksQuery.data?.tasks;
  const tasks = liveTasks ?? EMPTY_TASKS;
  const sources = tasksQuery.data?.sources ?? EMPTY_SOURCES;
  const sessions = sessionsQuery.data ?? EMPTY_SESSIONS;
  const scheduledTasks = schedule.data?.scheduled_tasks ?? EMPTY_SCHEDULES;

  const sidePanelTasks = useMemo(() => {
    const base = liveTasks ?? [];
    if (!sidePanelContextTasks.length) return base;
    const byId = new Map(base.map((task) => [taskIdentity(task), task]));
    for (const extra of sidePanelContextTasks) {
      const id = taskIdentity(extra);
      if (!byId.has(id)) byId.set(id, extra);
    }
    return [...byId.values()];
  }, [liveTasks, sidePanelContextTasks]);

  const selected =
    selectedTask &&
    (tasks.find((task) => taskIdentity(task) === taskIdentity(selectedTask)) ??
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

  const silentSessions = useBoardSilentSessions(sessions);
  const silentIds = useMemo(
    () => new Set(silentSessions.map((session) => session.id)),
    [silentSessions],
  );
  const prompts = useBoardPromptSessions(sessions);
  const info = useServerInfo();
  const nativeAttentionOn = taskBoardNativeAttentionAvailable(info);
  const hubEnabled = attentionHubAvailable(info);
  const attentionList = useAttentionList(
    undefined,
    undefined,
    nativeAttentionOn && (!isOverviewSurface || panel !== null),
  );
  const hubSchedule = useUnifiedSchedule(undefined, hubEnabled);
  const attentionItems = nativeAttentionOn
    ? (attentionList.data?.items ?? EMPTY_ATTENTION_ITEMS)
    : EMPTY_ATTENTION_ITEMS;
  const attentionByRef = useMemo(
    () => new Map<string, AttentionRowRecord>(attentionItems.map((row) => [row.ref, row])),
    [attentionItems],
  );
  const reminderCountsByRef = useMemo(() => {
    const counts = new Map<string, number>();
    if (!hubEnabled) return counts;
    for (const rem of hubSchedule.data?.reminders ?? []) {
      if (rem.active && rem.ref) counts.set(rem.ref, (counts.get(rem.ref) ?? 0) + 1);
    }
    return counts;
  }, [hubEnabled, hubSchedule.data?.reminders]);

  const mergedOverview = useMemo(() => {
    const raw = overviewQuery.data;
    if (!raw || !raw.waiting || !raw.timeline || !raw.tiles) return null;
    return mergeOverviewWithSessions(raw, prompts.sessions, scheduledTasks);
  }, [overviewQuery.data, prompts.sessions, scheduledTasks]);

  const attention = useMemo(
    () =>
      boardAttention(
        tasks,
        prompts.sessions,
        silentIds,
        undefined,
        preferences.replyTier,
        attentionItems,
      ),
    [tasks, prompts.sessions, silentIds, preferences.replyTier, attentionItems],
  );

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
  const select = (task: BoardTask) => {
    if (!document.activeElement?.closest(".tb-dc"))
      detailTrigger.current = document.activeElement as HTMLElement;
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
      });
      switchTab("routes");
    },
    [boardFilters, switchTab],
  );

  const inlineDetail = selected && (
    <TaskBoardDetail
      key={taskIdentity(selected)}
      task={selected}
      sourceCache={tasksQuery.data?.sourceCaches?.[selected["omnigent.ai:source"]]}
      tasks={tasks}
      sessions={sessions}
      onSelect={select}
      onClose={closeDetail}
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
            options={(
              [
                ["overview", LayoutDashboardIcon],
                ["sessions", ListTreeIcon],
                ["routes", RouteIcon],
                ["history", HistoryIcon],
              ] as const
            ).map(([value, Icon]) => ({
              value,
              label: (
                <>
                  <Icon className="size-4" />
                  {t(`view.${value}`)}
                </>
              ),
            }))}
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
      {!isOverviewSurface && tasksQuery.isError && (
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

      {!timelineRoute.active && preferences.view === "routes" && (
        <div className="mb-3 flex justify-end">
          <TaskBoardSearch
            options={tasks.map((task) => ({
              id: taskIdentity(task),
              label: taskTitle(task),
              hint: [
                task["omnigent.ai:key"] ? clipDisplayWidth(task["omnigent.ai:key"]) : undefined,
                task["omnigent.ai:source"],
              ]
                .filter(Boolean)
                .join(" · "),
            }))}
            selected={taskSelection}
            onChange={setTaskSelection}
          />
        </div>
      )}
      {!isOverviewSurface && Object.keys(tasksQuery.data?.sourceStates ?? {}).length > 0 && (
        <p role="status" className="tb-band-empty">
          {t("board.sourceUpdating")}
        </p>
      )}
      {!timelineRoute.active &&
        (["log", "history", "today"] as const).map((view) =>
          preferences.view === view && tasksQuery.data ? (
            <TaskBoardActivity
              inlineDetail={nativeAttentionOn || panel ? undefined : inlineDetail}
              detailSelection={
                nativeAttentionOn || panel || selected
                  ? undefined
                  : { task: selectedTask, close: closeDetail }
              }
              key={view}
              view={view}
              boardControls={boardControls}
              hiddenSources={view === "history" ? preferences.hiddenSources : []}
              sourceCaches={tasksQuery.data?.sourceCaches}
              sources={tasksQuery.data?.sources}
              tasks={tasks}
              sessions={sessions}
              onSelect={(task, contextTasks) => {
                if (nativeAttentionOn) {
                  setSidePanelContextTasks(contextTasks?.length ? contextTasks : [task]);
                  sidePanel.open(
                    taskIdentity(task),
                    document.activeElement instanceof HTMLElement
                      ? document.activeElement
                      : undefined,
                  );
                } else {
                  select(task);
                }
              }}
              attentionByRef={attentionByRef}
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
        ) : tasksQuery.isPending ||
          (!tasks.length && Object.keys(tasksQuery.data?.sourceStates ?? {}).length > 0) ? (
          <Spinner aria-label={t("board.loading")} className="mx-auto my-12 size-5" />
        ) : (
          <TaskBoardRoutes
            boardControls={boardControls}
            sourceCaches={tasksQuery.data?.sourceCaches}
            sessions={sessions}
            tasks={tasks.filter(
              (task) =>
                !preferences.hiddenSources.includes(task["omnigent.ai:source"]) &&
                (!taskSelection.length || taskSelection.includes(taskIdentity(task))),
            )}
            sources={sources.filter((source) => !preferences.hiddenSources.includes(source.id))}
            aliases={preferences.aliases}
            boardHours={preferences.boardHours}
            lodStation={preferences.lodStation}
            lodPhase={preferences.lodPhase}
            mode={preferences.mode}
            onMode={(mode) => updatePreferences({ mode })}
            focus={preferences.focus}
            onFocus={(focus) => updatePreferences({ focus })}
            onSelect={select}
            scheduled={scheduledTasks}
            attentionByRef={attentionByRef}
            reminderCountsByRef={reminderCountsByRef}
            silentIds={silentIds}
          />
        ))}
      {!timelineRoute.active &&
        preferences.view === "routes" &&
        preferences.mode === "time" &&
        scheduledTasks.some((task) => task.state === "active" && task.next_run_at) && (
          <section className="tb-scheduled">
            <h2>{t("schedule.title")}</h2>
            <ul>
              {scheduledTasks
                .filter((task) => task.state === "active" && task.next_run_at)
                .map((task) => (
                  <li key={task.id}>
                    <Link {...boardExitProps()} to={`/tasks/${encodeURIComponent(task.id)}`}>
                      {task.name}
                    </Link>
                    <BoardDate value={task.next_run_at ?? undefined} />
                  </li>
                ))}
            </ul>
          </section>
        )}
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
            const task = tasks[linkedIndex + direction];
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
        ) : (!isOverviewSurface && tasksQuery.isPending) ||
          (singleItemQuery.isPending && singleItemQuery.fetchStatus !== "idle") ? (
          <Spinner aria-label={t("board.loading")} />
        ) : (
          <p>{t("sidePanel.missing")}</p>
        )}
      </SidePanel>
    </div>
  );
}
