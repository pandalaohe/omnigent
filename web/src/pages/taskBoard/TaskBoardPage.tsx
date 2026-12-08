import { Segmented } from "@/components/ui/segmented";
import { boardAttention, countWaitingRows, nextAttentionDeadlineMs } from "./boardAttentionData";
import { TaskBoardAttention } from "./TaskBoardAttention";
import { boardExitProps } from "@/lib/boardFrame";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ActivityIcon,
  CheckIcon,
  CircleAlertIcon,
  HandIcon,
  ListTreeIcon,
  RouteIcon,
  HistoryIcon,
  CalendarDaysIcon,
  ScrollTextIcon,
  SettingsIcon,
} from "lucide-react";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Button } from "@/components/ui/button";
import { Link } from "@/lib/routing";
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
  type BoardSession,
} from "./taskBoardNative";
import { BoardRefreshContext, useBoardPreferences } from "./taskBoardPreferences";
import {
  BoardAppearanceControls,
  BoardClock,
  TaskBoardDisplaySettings,
  useBoardAppearance,
} from "./TaskBoardDisplaySettings";
import { TaskBoardQuotaBand, TaskBoardQuotaPanel } from "./TaskBoardQuota";
import { TaskBoardHostsBand, TaskBoardHostsPanel } from "./TaskBoardHosts";
import { TaskBoardDetail, BoardDate, taskTitle } from "./TaskBoardDetail";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import { TaskBoardSearch } from "./TaskBoardSearch";
import {
  sessionPanelId,
  sessionIdForPanel,
  TaskBoardSessionDetail,
  TaskBoardSessions,
} from "./TaskBoardSessions";
import { formatNumber, t } from "./taskBoardText";

import { TaskBoardActivity } from "./TaskBoardActivity";
import { useBoardFilters } from "./BoardFilterBar";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { BoardLegend } from "./boardTags";
import { useAttentionList, useUnifiedSchedule, type AttentionRowRecord } from "./taskAttentionApi";

const EMPTY_ATTENTION_ITEMS: AttentionRowRecord[] = [];
const EMPTY_TASKS: BoardTask[] = [];
const EMPTY_SOURCES: TaskSource[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];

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
  const tasksQuery = useTaskBoardData(),
    sessionsQuery = useBoardSessions(),
    system = useBoardSystem(),
    quota = useBoardQuota(),
    schedule = useBoardSchedule();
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
  const quotaCosts = useBoardQuotaCosts(panel === "quota");
  const liveTasks = tasksQuery.data?.tasks;
  const tasks = liveTasks ?? EMPTY_TASKS,
    sources = tasksQuery.data?.sources ?? EMPTY_SOURCES,
    sessions = sessionsQuery.data ?? EMPTY_SESSIONS;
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
    selectedTask && tasks.find((task) => taskIdentity(task) === taskIdentity(selectedTask));
  const linkedIndex =
    sidePanel.item === null
      ? -1
      : sidePanelTasks.findIndex((task) => taskIdentity(task) === sidePanel.item);
  const linkedTask = sidePanelTasks[linkedIndex];
  const panelSessionId = sessionIdForPanel(sidePanel.item);
  const silentSessions = useBoardSilentSessions(sessions);
  const silentKey = silentSessions.map((session) => session.id).join("\0");
  const silentIds = useMemo(() => new Set(silentKey ? silentKey.split("\0") : []), [silentKey]);
  const prompts = useBoardPromptSessions(sessions);
  const info = useServerInfo();
  const nativeAttentionOn = taskBoardNativeAttentionAvailable(info);
  const hubEnabled = attentionHubAvailable(info);
  const attentionList = useAttentionList(undefined, undefined, nativeAttentionOn);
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
  const [attentionClockTick, setAttentionClockTick] = useState(0);
  const { attention, nextAttentionDeadline } = useMemo(() => {
    void attentionClockTick;
    const now = Date.now();
    return {
      attention: boardAttention(
        tasks,
        prompts.sessions,
        silentIds,
        now,
        preferences.replyTier,
        attentionItems,
      ),
      nextAttentionDeadline: nextAttentionDeadlineMs(tasks, prompts.sessions, attentionItems, now),
    };
  }, [
    tasks,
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
  const waiting = countWaitingRows(attention.waiting),
    exceptions = attention.anomalies.length;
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
            value={preferences.view}
            onChange={(view) => updatePreferences({ view })}
            options={(
              [
                ["sessions", ListTreeIcon],
                ["routes", RouteIcon],
                ["log", ScrollTextIcon],
                ["history", HistoryIcon],
                ["today", CalendarDaysIcon],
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
          {preferences.view !== "settings" && <BoardLegend />}
          <BoardClock />
          <BoardAppearanceControls preferences={preferences} update={updatePreferences} />
          <button
            type="button"
            className="tb-gear"
            aria-label={t("display.settings")}
            aria-pressed={preferences.view === "settings"}
            onClick={() => updatePreferences({ view: "settings" })}
          >
            <SettingsIcon size={17} />
          </button>
        </div>
      </header>
      <div className="tb-top-band">
        <section className="tb-status-band" aria-label={t("band.status")}>
          <h2>{t("band.status")}</h2>
          <div className="tb-status-items">
            {(
              [
                ["waiting", HandIcon, waiting, "tb-waiting"],
                ["exceptions", CircleAlertIcon, exceptions, "tb-exceptions"],
                ["running", ActivityIcon, running.length, "tb-running"],
              ] as const
            ).map(([id, Icon, count, color]) => {
              const exception = attention.anomalies[0];
              const preview =
                sessionsQuery.isError || tasksQuery.isError || (id === "waiting" && prompts.failed)
                  ? t("band.unavailable")
                  : id === "waiting"
                    ? attention.waiting[0]?.text ||
                      t(prompts.loading ? "board.loading" : "band.noWaiting")
                    : id === "exceptions"
                      ? exception
                        ? t("band.exceptionPreview", {
                            title: exception.caption,
                            text: exception.text,
                          })
                        : t("band.noExceptions")
                      : running.length
                        ? t("band.runningPreview", {
                            tools: formatNumber(running.filter((row) => row.toolRunning).length),
                            idle: formatNumber(attention.idle),
                          })
                        : t("band.noRunning");
              return (
                <button
                  type="button"
                  key={id}
                  className={count ? color : ""}
                  onClick={() => setPanel(panel === id ? null : id)}
                  aria-expanded={panel === id}
                  aria-label={t("band.count", { count, label: t(`band.${id}`) })}
                  title={t(`band.help.${id}`)}
                >
                  <b>
                    <Icon className="size-3.5" />
                    {t(`band.${id}`)}
                  </b>
                  <strong>
                    {t(id === "running" ? "band.sessionTotal" : "band.itemTotal", {
                      count,
                      number: formatNumber(count),
                    })}
                  </strong>
                  <small title={preview}>{preview}</small>
                  {id === "waiting" && attention.watchedCount > 0 && (
                    <small className="tb-watched-sub">
                      {t("attn.band.watchedSummary", { count: attention.watchedCount })}
                    </small>
                  )}
                </button>
              );
            })}
          </div>
        </section>
        <TaskBoardQuotaBand
          accounts={quota.data?.accounts ?? []}
          preferences={preferences}
          onOpen={() => setPanel(panel === "quota" ? null : "quota")}
          loading={quota.isPending}
          failed={quota.isError}
          retry={() => void quota.refetch()}
        />
        <TaskBoardHostsBand
          hosts={system.data?.hosts ?? []}
          onOpen={() => setPanel(panel === "hosts" ? null : "hosts")}
          loading={system.isPending}
          failed={system.isError}
          retry={() => void system.refetch()}
        />
      </div>
      {nativeAttentionOn && attention.clearedSinceYesterday > 0 && (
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
      {nativeAttentionOn && (attentionList.data?.partial?.length ?? 0) > 0 && (
        <p role="status" className="tb-band-empty">
          {t("attn.partialNotice")}
        </p>
      )}
      {nativeAttentionOn && attentionList.hasMore && (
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
      {tasksQuery.isError && (
        <ReadFailure label={t("board.loadFailed")} retry={() => void tasksQuery.refetch()} />
      )}
      {sessionsQuery.isError && (
        <ReadFailure label={t("sessions.failed")} retry={() => void sessionsQuery.refetch()} />
      )}
      {preferences.view === "routes" && (
        <div className="mb-3 flex justify-end">
          <TaskBoardSearch
            options={tasks.map((task) => ({
              id: taskIdentity(task),
              label: taskTitle(task),
              hint: [task["omnigent.ai:key"], task["omnigent.ai:source"]]
                .filter(Boolean)
                .join(" · "),
            }))}
            selected={taskSelection}
            onChange={setTaskSelection}
          />
        </div>
      )}
      {Object.keys(tasksQuery.data?.sourceStates ?? {}).length > 0 && (
        <p role="status" className="tb-band-empty">
          {t("board.sourceUpdating")}
        </p>
      )}
      {(["log", "history", "today"] as const).map((view) =>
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
      {preferences.view === "settings" && (
        <TaskBoardDisplaySettings
          preferences={preferences}
          update={updatePreferences}
          storage={storage}
          sources={sources}
          accounts={quota.data?.accounts ?? []}
          hosts={system.data?.hosts ?? []}
        />
      )}
      {(preferences.view === "sessions" || preferences.view === "routes") &&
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
              onView={(view) => updatePreferences({ view })}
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
            scheduled={schedule.data?.scheduled_tasks ?? []}
            attentionByRef={attentionByRef}
            reminderCountsByRef={reminderCountsByRef}
            silentIds={silentIds}
          />
        ))}
      {preferences.view === "routes" &&
        preferences.mode === "time" &&
        schedule.data?.scheduled_tasks.some(
          (task) => task.state === "active" && task.next_run_at,
        ) && (
          <section className="tb-scheduled">
            <h2>{t("schedule.title")}</h2>
            <ul>
              {schedule.data.scheduled_tasks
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
            inSidePanel
            task={linkedTask}
            sourceCache={tasksQuery.data?.sourceCaches?.[linkedTask["omnigent.ai:source"]]}
            tasks={sidePanelTasks}
            sessions={prompts.sessions}
            onSelect={(task) => sidePanel.open(taskIdentity(task))}
            onClose={sidePanel.close}
          />
        ) : tasksQuery.isPending ? (
          <Spinner aria-label={t("board.loading")} />
        ) : (
          <p>{t("sidePanel.missing")}</p>
        )}
      </SidePanel>
    </div>
  );
}
