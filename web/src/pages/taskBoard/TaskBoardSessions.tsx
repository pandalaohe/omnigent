import { useMemo, type CSSProperties } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArchiveIcon,
  ArrowUpRightIcon,
  GitBranchIcon,
  HandIcon,
  ListChecksIcon,
  MessageSquareIcon,
  MonitorIcon,
  PauseIcon,
  PlayIcon,
  SearchIcon,
  SortDescIcon,
  SquareTerminalIcon,
  WifiOffIcon,
  XIcon,
} from "lucide-react";
import { boardExitProps } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import { useProjects } from "@/hooks/useConversations";
import type { SystemStatusHost, SystemStatusView } from "@/hooks/useSystemStatus";
import { BoardIdentityMark, boardIdentityColor } from "./BoardIdentityMark";
import { BoardPager } from "./BoardPane";
import { BoardStateGlyph, hostLabel, type BoardTaskState } from "./boardTags";
import { sessionReplyTier } from "./boardAttentionData";
import { useBoardPreferences } from "./taskBoardPreferences";
import type { useBoardSidePanel } from "./SidePanel";
import { useBoardTabState } from "./taskBoardTabState";
import { boardSessionLink, TaskBoardActions, taskActions } from "./TaskBoardActions";
import { taskTitle } from "./TaskBoardDetail";
import { TaskScheduleList } from "./TaskScheduleList";
import { isOpenTask, taskIdentity, type BoardTask } from "./taskBoardData";
import { sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import {
  boardSessionDetailKey,
  sessionHostId,
  useBoardSessionDetails,
  type BoardSession,
} from "./taskBoardNative";
import { useBoardReadScope } from "./taskBoardRead";
import { activityAgentName, activityTaskKey, boardDuration } from "./taskBoardPresentation";
import {
  boardSessionRows,
  clipDisplayColumns,
  fetchSessionBoundTasks,
  isSessionOffline,
  mergeBoardSessionDetail,
  paginateSessionFamilies,
  sessionFamilyView,
  sessionPlanSummary,
  sessionPreviewText,
  sessionWaitingState,
  type SessionBoundTask,
  type SessionRow,
  type SessionScope,
  type SessionSort,
} from "./taskBoardSessionData";
import type { SourceCache } from "./taskBoardSnapshotData";
import { formatDate, formatNumber, t } from "./taskBoardText";
import "./taskBoardSessions.css";

const FAMILIES_PER_PAGE = 20;
const CHILDREN_PER_PAGE = 8;
const MAX_HYDRATED_ROWS = 24;
const EMPTY_HOSTS: SystemStatusHost[] = [];

type VisualSessionState =
  "waiting" | "running" | "idle" | "archived" | "disconnected" | "stale" | "failed";

const clock = (value: string) =>
  formatDate(Date.parse(value), { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

function durationText(seconds?: number) {
  if (seconds == null || !Number.isFinite(seconds)) return t("sessions.unknown");
  return boardDuration(seconds);
}

function visualSessionState(
  row: SessionRow,
  asOf: string,
  needsMe: boolean,
  offline = false,
): VisualSessionState {
  const { session, native } = row;
  if (session.status === "archived" || native?.archived) return "archived";
  if (offline) return "disconnected";
  if (needsMe) return "waiting";
  const obs = sessionObservation(session, asOf);
  if (obs.state === "failed") return "failed";
  if (obs.state === "stale") return "stale";
  if (session.status === "running") return "running";
  return "idle";
}

function SessionStatusIcon({ state }: { state: VisualSessionState }) {
  const titleKey =
    state === "waiting"
      ? "sessions.state.waiting"
      : state === "running"
        ? "sessions.state.running"
        : state === "archived"
          ? "sessions.state.archived"
          : state === "disconnected"
            ? "legend.session.disconnected"
            : state === "stale"
              ? "sessions.state.stale"
              : state === "failed"
                ? "sessions.state.failed"
                : "sessions.state.idle";
  const Icon =
    state === "waiting"
      ? HandIcon
      : state === "running"
        ? PlayIcon
        : state === "disconnected"
          ? WifiOffIcon
          : state === "archived"
            ? ArchiveIcon
            : PauseIcon;
  return (
    <span className="tb-s2-icon" data-state={state} title={t(titleKey)} aria-hidden="true">
      <Icon size={14} />
    </span>
  );
}

function activityText(row: SessionRow, state: VisualSessionState, asOf: string): string {
  const { session } = row;
  const obs = sessionObservation(session, asOf);
  if (state === "archived") {
    return session.archivedAt
      ? t("sessions.activity.archived", { time: clock(session.archivedAt) })
      : t("sessions.activity.archivedUnknown");
  }
  if (state === "disconnected") return t("sessions.activity.disconnected");
  if (state === "running") return t("sessions.activity.running");
  if (state === "stale") return t("sessions.staleFor", { duration: durationText(obs.idleSeconds) });
  if (obs.idleSeconds != null && obs.idleSeconds < 60) return t("sessions.activity.idleJustNow");
  if (obs.idleSeconds != null) {
    return t("sessions.activity.idle", { duration: durationText(obs.idleSeconds) });
  }
  return t("sessions.state.idle");
}

function taskStateGlyph(task: BoardTask): BoardTaskState {
  if (!isOpenTask(task)) return "done";
  if (task["omnigent.ai:waiting"]?.on === "user") return "waiting";
  if (task.keywords?.shelved) return "shelved";
  if (task.progress === "in-process") return "running";
  return "queued";
}

function formatWorkRange(work?: { firstAt?: string; lastAt?: string }): string {
  if (!work?.lastAt) return "";
  const lastMs = Date.parse(work.lastAt);
  if (!Number.isFinite(lastMs)) return "";
  return formatDate(lastMs, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

function SessionCost({ session }: { session: DisplaySession }) {
  const cost = session.cost;
  if (!cost) return null;
  return (
    <span
      className={`tb-sd-chip ${cost.kind}`}
      title={[t(`sessions.cost.${cost.kind}.hint`), cost.sourceLabel].filter(Boolean).join(" · ")}
    >
      {cost.amount == null
        ? t("sessions.noValue")
        : `$${formatNumber(cost.amount, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
    </span>
  );
}

function SessionRowView({
  row,
  kind,
  depth,
  open,
  onOpen,
  asOf,
  host,
  fullHost,
  projectName,
  projectId,
  agentLabel,
  replyTier,
  replyTierEnabled = true,
  offline = false,
}: {
  row: SessionRow;
  kind: "root" | "child";
  depth: number;
  open: boolean;
  onOpen: (element: HTMLElement) => void;
  asOf: string;
  host: string;
  fullHost?: string;
  projectName?: string;
  projectId?: string;
  agentLabel: string;
  replyTier?: ReturnType<typeof sessionReplyTier>;
  replyTierEnabled?: boolean;
  offline?: boolean;
}) {
  const { session, task } = row;
  const waiting = sessionWaitingState(row, replyTier, offline, replyTierEnabled);
  const state = visualSessionState(row, asOf, waiting.needsMe, offline);
  const plan = sessionPlanSummary(session);
  const preview = sessionPreviewText(row);
  const rawKey = task ? activityTaskKey(task) : undefined;
  const clippedKey = rawKey ? clipDisplayColumns(rawKey, 20) : undefined;
  const displayTitle = task ? taskTitle(task) : session.label;
  const actLabel = activityText(row, state, asOf);
  const tierLabel = replyTier ? t(`legend.task.${replyTier}`) : undefined;
  const mobileMeta = [agentLabel, host, projectName].filter(Boolean).join(" · ");
  const projColor =
    projectId || projectName ? boardIdentityColor(projectId || projectName || "") : undefined;

  return (
    <div
      className={`tb-session-line tb-s2-row ${kind} state-${state} ${open ? "is-open" : ""}`}
      style={{ "--tb-session-depth": depth } as CSSProperties}
      role="button"
      tabIndex={0}
      aria-expanded={open}
      aria-label={t("sessions.details", { title: session.label })}
      aria-description={tierLabel}
      data-session-id={session.id}
      onClick={(event) => onOpen(event.currentTarget)}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onOpen(event.currentTarget);
        }
        if (event.key === "Escape" && open) {
          event.preventDefault();
          onOpen(event.currentTarget);
        }
      }}
    >
      <SessionStatusIcon state={state} />
      <div className="tb-s2-main">
        <div className="tb-s2-l1">
          {clippedKey && (
            <span
              className="tb-s2-key"
              style={{ "--tb-key-color": row.color } as CSSProperties}
              title={rawKey}
            >
              {clippedKey}
            </span>
          )}
          <span className="tb-s2-title" title={displayTitle}>
            {displayTitle}
          </span>
          {waiting.needsMe && (
            <span className="tb-s2-flag is-wait">
              <HandIcon size={12} aria-hidden="true" />
              {t(waiting.kind === "reply" ? "sessions.badge.reply" : "sessions.badge.card")}
            </span>
          )}
          {!waiting.needsMe && waiting.offeredToParent && (
            <span className="tb-s2-flag is-mother" title={t("sessions.badge.offeredHint")}>
              <MessageSquareIcon size={12} aria-hidden="true" />
              {t("sessions.badge.offeredToParent")}
            </span>
          )}
        </div>
        {preview && (
          <div className="tb-s2-l2" title={preview}>
            {preview}
          </div>
        )}
        {mobileMeta && <div className="tb-s2-mobile-meta">{mobileMeta}</div>}
      </div>
      <div
        className="tb-s2-col tb-s2-plan"
        title={plan?.currentLabel || t("sessions.col.planHint")}
      >
        {plan ? (
          <>
            <span className="tb-s2-plan-bar" aria-hidden="true">
              <i style={{ width: `${plan.percent}%` }} />
            </span>
            <span>{t("sessions.planProgress", { done: plan.done, total: plan.total })}</span>
          </>
        ) : (
          <span className="tb-s2-muted">{t("sessions.noValue")}</span>
        )}
      </div>
      <div
        className="tb-s2-col is-agent"
        title={[agentLabel, fullHost].filter(Boolean).join(" · ")}
      >
        <BoardIdentityMark
          id={session.agentId}
          product={session.agentId}
          label={agentLabel}
          neutral
          size={16}
        />
        <span>{agentLabel}</span>
        {host && <span className="tb-s2-muted">{`· ${host}`}</span>}
      </div>
      <div className="tb-s2-col is-proj">
        {projectName ? (
          <span
            className="tb-s2-proj-chip"
            style={{ "--tb-proj-color": projColor } as CSSProperties}
            title={projectName}
          >
            {projectName}
          </span>
        ) : (
          <span className="tb-s2-muted">{t("sessions.noValue")}</span>
        )}
      </div>
      <div className={`tb-s2-col is-act tb-s2-act is-${state}`}>{actLabel}</div>
    </div>
  );
}

const sessionPanelPrefix = "session:";
export const sessionPanelId = (id: string) => sessionPanelPrefix + id;
export const sessionIdForPanel = (item: string | null) =>
  item?.startsWith(sessionPanelPrefix) ? item.slice(sessionPanelPrefix.length) : undefined;

export function TaskBoardSessionDetail({
  sessionId,
  sessions,
  tasks,
  sourceCaches,
  sidePanel,
}: {
  sessionId: string;
  sessions: BoardSession[];
  tasks: BoardTask[];
  sourceCaches?: Record<string, SourceCache>;
  sidePanel: ReturnType<typeof useBoardSidePanel>;
}) {
  const client = useQueryClient();
  const hosts = client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? [];
  const [{ hostAliases, replyTier: replyTierEnabled }] = useBoardPreferences();
  const details = useBoardSessionDetails(
    sessions.some((session) => session.id === sessionId) ? [sessionId] : [],
  );
  const live = details[0]?.data;
  const hydrated = useMemo(
    () =>
      live
        ? sessions.map((session) =>
            session.id === live.id ? mergeBoardSessionDetail(session, live) : session,
          )
        : sessions,
    [live, sessions],
  );
  const allRows = useMemo(
    () => boardSessionRows(tasks, hydrated, sourceCaches),
    [hydrated, sourceCaches, tasks],
  );
  const row = allRows.find(({ session }) => session.id === sessionId);

  const { data: projects } = useProjects({
    enabled: Boolean(row?.native?.project_id),
  });

  // S9 reverse-index query: fetched strictly on demand when this session detail is open.
  const boundTasksQuery = useInfiniteQuery({
    queryKey: ["taskBoard", "sessionTasks", sessionId],
    queryFn: ({ pageParam }) => fetchSessionBoundTasks(sessionId, pageParam, 20),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) => lastPage.cursor ?? undefined,
    enabled: Boolean(row),
    retry: false,
    staleTime: 30_000,
  });

  if (!row) return <p>{t("sidePanel.missing")}</p>;

  const asOf = row.asOf ?? new Date().toISOString();
  const nativeById = new Map(hydrated.map((session) => [session.id, session]));
  const offline = isSessionOffline(row.native, nativeById);
  const waiting = sessionWaitingState(
    row,
    replyTierEnabled && row.native ? sessionReplyTier(row.native) : undefined,
    offline,
    replyTierEnabled,
  );
  const state = visualSessionState(row, asOf, waiting.needsMe, offline);
  const hostId = row.native ? sessionHostId(row.native, nativeById) : undefined;
  const fullHost =
    hosts.find((host) => host.host_id === hostId)?.name ?? row.session.host ?? hostId;
  const shortHost = hostLabel({ id: hostId, name: fullHost }, hostAliases);
  const projectName = (Array.isArray(projects) ? projects : []).find(
    (project) => project.id === row.native?.project_id,
  )?.name;
  const agentName = activityAgentName(row.session.agentId);
  const planSteps = row.session.steps ?? [];
  const planSummary = sessionPlanSummary(row.session);
  const preview = sessionPreviewText(row);
  const childRows = allRows.filter((candidate) => candidate.session.parentId === sessionId);

  const taskIdsInBoard = new Set(tasks.map((item) => taskIdentity(item)));
  const mergedBoundTasks: SessionBoundTask[] = [];
  const seenTaskIds = new Set<string>();
  const addBoundTask = (candidate: SessionBoundTask | undefined) => {
    if (!candidate) return;
    const id = taskIdentity(candidate);
    if (seenTaskIds.has(id)) return;
    seenTaskIds.add(id);
    mergedBoundTasks.push(candidate);
  };
  for (const page of boundTasksQuery.data?.pages ?? []) {
    for (const entry of page.entries ?? []) addBoundTask(entry);
  }
  addBoundTask(row.task);

  // Header resume CTA stays tied to the session's explicitly attached task, not historical S9 hits.
  const explicitTask = row.task;
  const boundTasksError = boundTasksQuery.isError || boundTasksQuery.isFetchNextPageError;
  const tool = row.session.tool;
  const liveTool =
    tool &&
    Date.parse(asOf) >= Date.parse(tool.startedAt) &&
    (tool.limitSeconds == null ||
      Date.parse(asOf) - Date.parse(tool.startedAt) < tool.limitSeconds * 1000);

  return (
    <section
      className="tb-session-detail"
      aria-label={t("sessions.details", { title: row.session.label })}
    >
      <div className="tb-sd-head">
        <div className="tb-sd-chips">
          <span className="tb-sd-pill" data-state={state}>
            {t(
              state === "disconnected" ? "legend.session.disconnected" : `sessions.state.${state}`,
            )}
          </span>
          <span className="tb-sd-chip">
            <BoardIdentityMark
              id={row.session.agentId}
              product={row.session.agentId}
              label={agentName}
              neutral
              size={14}
            />
            {[agentName, row.session.model, row.session.effort].filter(Boolean).join(" · ")}
          </span>
          {shortHost && (
            <span className="tb-sd-chip" title={fullHost}>
              <MonitorIcon size={12} aria-hidden="true" />
              {shortHost}
            </span>
          )}
          {projectName && <span className="tb-sd-chip">{projectName}</span>}
          <SessionCost session={row.session} />
        </div>
        <h3 className="tb-sd-title">{row.session.title}</h3>
        {row.session.context != null && (
          <div className="tb-sd-context">
            <span>{t("sessions.context")}</span>
            <span className="tb-sd-context-bar" aria-hidden="true">
              <b
                className={row.session.context > 0.85 ? "hot" : undefined}
                style={{ width: `${Math.max(0, Math.min(100, row.session.context * 100))}%` }}
              />
            </span>
            <span>{`${formatNumber(row.session.context * 100)}%`}</span>
          </div>
        )}
      </div>

      <div className="tb-sd-actions">
        {row.native && (
          <Link
            {...boardExitProps()}
            to={boardSessionLink(sessionId)}
            className="tb-sd-btn-primary"
          >
            <ArrowUpRightIcon size={14} aria-hidden="true" />
            {t("sessions.detail.openSession")}
          </Link>
        )}
        {explicitTask && (
          <TaskBoardActions
            actions={taskActions(explicitTask["omnigent.ai:actions"]).slice(0, 1)}
            fallbackPrompt={taskTitle(explicitTask)}
            actionLabel={t("actions.continueNew")}
          />
        )}
      </div>

      {waiting.needsMe && (
        <div className="tb-sd-block is-wait">
          <header>
            <HandIcon size={14} aria-hidden="true" />
            <span>
              {t(
                waiting.kind === "reply"
                  ? "sessions.detail.waitingReply"
                  : "sessions.detail.pendingCard",
              )}
            </span>
          </header>
          <div className="tb-sd-block-body">
            {waiting.questions.length > 0 ? (
              <ol className="tb-sd-steps">
                {waiting.questions.map((question) => (
                  <li key={question.id}>{question.text}</li>
                ))}
              </ol>
            ) : row.session.need ? (
              <p className="tb-sd-preview">{row.session.need}</p>
            ) : null}
            {row.native && (
              <div className="tb-sd-actions">
                <Link
                  {...boardExitProps()}
                  to={boardSessionLink(sessionId, waiting.elicitationId)}
                  className="tb-sd-btn-warn"
                >
                  <MessageSquareIcon size={14} aria-hidden="true" />
                  {t(
                    waiting.kind === "reply"
                      ? "sessions.detail.openSession"
                      : "sessions.detail.answerCard",
                  )}
                </Link>
              </div>
            )}
          </div>
        </div>
      )}

      {planSteps.length > 0 && (
        <div className="tb-sd-block">
          <header>
            <ListChecksIcon size={14} aria-hidden="true" />
            <span>{t("sessions.detail.planTitle")}</span>
            {planSummary && (
              <span className="tb-sd-meta">
                {t("sessions.planProgress", { done: planSummary.done, total: planSummary.total })}
              </span>
            )}
          </header>
          <div className="tb-sd-block-body">
            <ol className="tb-sd-steps">
              {planSteps.map((step) => (
                <li key={step.id} className={step.state}>
                  {step.label}
                </li>
              ))}
            </ol>
          </div>
        </div>
      )}

      {(preview || row.session.next || liveTool) && (
        <div className="tb-sd-block">
          <header>
            <MessageSquareIcon size={14} aria-hidden="true" />
            <span>{t("sessions.detail.latestTitle")}</span>
            <span className="tb-sd-meta">{activityText(row, state, asOf)}</span>
          </header>
          <div className="tb-sd-block-body">
            {liveTool && (
              <p className="tb-sd-next">
                <SquareTerminalIcon size={13} aria-hidden="true" /> {`${tool.label} (${tool.name})`}
              </p>
            )}
            {preview && <p className="tb-sd-preview">{preview}</p>}
            {row.session.next && (
              <p className="tb-sd-next">
                <b>{t("sessions.detail.nextLabel")}</b> {row.session.next}
              </p>
            )}
          </div>
        </div>
      )}

      <div className="tb-sd-block">
        <header>
          <ListChecksIcon size={14} aria-hidden="true" />
          <span>{t("sessions.detail.boundTasksTitle")}</span>
          {mergedBoundTasks.length > 0 && (
            <span className="tb-sd-meta">{formatNumber(mergedBoundTasks.length)}</span>
          )}
        </header>
        <div className="tb-sd-block-body">
          {boundTasksQuery.isPending && mergedBoundTasks.length === 0 ? (
            <p className="tb-sd-next">{t("board.loading")}</p>
          ) : mergedBoundTasks.length === 0 && !boundTasksError ? (
            <p className="tb-sd-next">{t("sessions.detail.boundTasksEmpty")}</p>
          ) : (
            <>
              {mergedBoundTasks.length > 0 && (
                <ul className="tb-sd-task-list">
                  {mergedBoundTasks.map((entry) => {
                    const id = taskIdentity(entry);
                    const key = activityTaskKey(entry);
                    const clipped = key ? clipDisplayColumns(key, 20) : undefined;
                    const title = taskTitle(entry);
                    const glyph = taskStateGlyph(entry);
                    const workTime = formatWorkRange(entry["omnigent.ai:sessionWork"]);
                    const inBoard = taskIdsInBoard.has(id);
                    if (inBoard) {
                      return (
                        <li key={id}>
                          <button
                            type="button"
                            className="tb-sd-task-row"
                            onClick={() => sidePanel.openNested(id)}
                          >
                            <BoardStateGlyph kind="task" state={glyph} />
                            <span className="tb-sd-task-title">
                              {clipped && (
                                <span className="tb-s2-key" title={key}>
                                  {clipped}
                                </span>
                              )}
                              <span title={title}>{title}</span>
                            </span>
                            {workTime && <span className="tb-sd-task-time">{workTime}</span>}
                          </button>
                        </li>
                      );
                    }
                    return (
                      <li key={id}>
                        <details className="tb-sd-task-details">
                          <summary>
                            <BoardStateGlyph kind="task" state={glyph} />
                            <span className="tb-sd-task-title">
                              {clipped && (
                                <span className="tb-s2-key" title={key}>
                                  {clipped}
                                </span>
                              )}
                              <span title={title}>{title}</span>
                            </span>
                            {workTime && <span className="tb-sd-task-time">{workTime}</span>}
                          </summary>
                          <div className="tb-sd-task-extra">
                            {entry["omnigent.ai:next"] && <span>{entry["omnigent.ai:next"]}</span>}
                            {entry.description && <span>{entry.description}</span>}
                            <span>{t("sessions.detail.archivedTaskSummary")}</span>
                          </div>
                        </details>
                      </li>
                    );
                  })}
                </ul>
              )}
              {boundTasksError && (
                <div className="tb-sd-error" role="alert">
                  <span>{t("sessions.detail.boundTasksFailed")}</span>
                  <button
                    type="button"
                    className="tb-sd-load-more"
                    disabled={boundTasksQuery.isFetching || boundTasksQuery.isFetchingNextPage}
                    onClick={() =>
                      void (boundTasksQuery.isFetchNextPageError
                        ? boundTasksQuery.fetchNextPage()
                        : boundTasksQuery.refetch())
                    }
                  >
                    {t("board.retry")}
                  </button>
                </div>
              )}
              {boundTasksQuery.hasNextPage && !boundTasksQuery.isFetchNextPageError && (
                <button
                  type="button"
                  className="tb-sd-load-more"
                  disabled={boundTasksQuery.isFetchingNextPage}
                  onClick={() => void boundTasksQuery.fetchNextPage()}
                >
                  {t("sessions.detail.loadMoreTasks")}
                </button>
              )}
            </>
          )}
        </div>
      </div>

      {childRows.length > 0 && (
        <div className="tb-sd-block">
          <header>
            <GitBranchIcon size={14} aria-hidden="true" />
            <span>{t("sessions.detail.childSessions")}</span>
            <span className="tb-sd-meta">{formatNumber(childRows.length)}</span>
          </header>
          <div className="tb-sd-block-body">
            <ul className="tb-sd-kid-list">
              {childRows.map((child) => {
                const childOffline = isSessionOffline(child.native, nativeById);
                const childWaiting = sessionWaitingState(
                  child,
                  undefined,
                  childOffline,
                  replyTierEnabled,
                );
                const childState = visualSessionState(
                  child,
                  child.asOf ?? asOf,
                  childWaiting.needsMe,
                  childOffline,
                );
                return (
                  <li key={child.session.id}>
                    <button
                      type="button"
                      className="tb-sd-kid-row"
                      onClick={() => sidePanel.openNested(sessionPanelId(child.session.id))}
                    >
                      <SessionStatusIcon state={childState} />
                      <span className="tb-sd-task-title">
                        <span title={child.session.title}>{child.session.label}</span>
                      </span>
                      <span className="tb-sd-task-time">
                        {activityAgentName(child.session.agentId)}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        </div>
      )}

      <TaskScheduleList sessionId={sessionId} />
    </section>
  );
}

export function TaskBoardSessions({
  sessions,
  tasks,
  replyTier = false,
  sourceCaches,
  sidePanel,
}: {
  sessions: BoardSession[];
  tasks: BoardTask[];
  replyTier?: boolean;
  sourceCaches?: Record<string, SourceCache>;
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  onView?: (view: "history" | "today") => void;
}) {
  const [scope, setScope] = useBoardTabState<SessionScope>("sessions.scope", "run");
  const [query, setQuery] = useBoardTabState("sessions.query", "");
  const [hostFilter, setHostFilter] = useBoardTabState("sessions.host", "");
  const [sort, setSort] = useBoardTabState<SessionSort>("sessions.sort", "recent");
  const [page, setPage] = useBoardTabState("sessions.page", 0);
  const [childPages, setChildPages] = useBoardTabState<Record<string, number>>(
    "sessions.childPages",
    {},
  );

  const client = useQueryClient();
  const viewerScope = useBoardReadScope();
  const hosts =
    client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? EMPTY_HOSTS;
  const { data: projects } = useProjects({
    enabled: sessions.some((session) => !!session.project_id),
  });
  const [{ hostAliases }] = useBoardPreferences();
  const now = Date.now(),
    asOf = new Date(now).toISOString();

  const replyTiers = useMemo(
    () =>
      replyTier
        ? new Map(sessions.map((session) => [session.id, sessionReplyTier(session)] as const))
        : undefined,
    [replyTier, sessions],
  );

  const hydrated = sessions.map((session) => {
    const detail = client.getQueryData<BoardSession>(
      boardSessionDetailKey(session.id, viewerScope),
    );
    return mergeBoardSessionDetail(session, detail);
  });

  const rows = boardSessionRows(tasks, hydrated, sourceCaches);

  const projectNames = useMemo(
    () =>
      new Map(
        (Array.isArray(projects) ? projects : []).flatMap(({ id, name }) =>
          id ? [[id, name] as const] : [],
        ),
      ),
    [projects],
  );

  const nativeById = new Map(hydrated.map((session) => [session.id, session]));
  const hostLabels = new Map<string, string>();
  const hostFullNames = new Map<string, string | undefined>();
  const hostIds = new Map<string, string | undefined>();
  const distinctHostMap = new Map<string, string>();
  for (const row of rows) {
    const hostId = row.native ? sessionHostId(row.native, nativeById) : undefined;
    const fullHost =
      hosts.find((host) => host.host_id === hostId)?.name ?? row.session.host ?? hostId;
    const label = hostLabel({ id: hostId, name: fullHost }, hostAliases);
    hostLabels.set(row.session.id, label);
    hostFullNames.set(row.session.id, fullHost);
    const id = hostId ?? row.session.host ?? "";
    hostIds.set(row.session.id, id || undefined);
    if (id && label && !distinctHostMap.has(id)) distinctHostMap.set(id, label);
  }
  const hostInfoBySession = { labels: hostLabels, fullNames: hostFullNames };
  const distinctHosts = [...distinctHostMap.entries()].sort((a, b) => a[1].localeCompare(b[1]));

  const { families, counts } = sessionFamilyView(rows, asOf, {
    scope,
    query,
    hostFilter,
    sort,
    projectNames,
    hostLabels,
    hostIds,
    replyTiers,
    replyTierEnabled: replyTier,
  });

  const pages = paginateSessionFamilies(
    families,
    FAMILIES_PER_PAGE,
    MAX_HYDRATED_ROWS,
    CHILDREN_PER_PAGE,
  );
  const totalPages = Math.max(1, pages.length);
  const currentPage = Math.min(page, totalPages - 1);
  const familiesOnPage = pages[currentPage] ?? [];

  const childPageFor = (family: (typeof families)[number]) =>
    Math.min(
      childPages[family.root.session.id] ?? 0,
      Math.max(0, Math.ceil(family.children.length / CHILDREN_PER_PAGE) - 1),
    );

  // Every visible native row on the active page fits within MAX_HYDRATED_ROWS (no incomplete rows).
  const visibleIds = familiesOnPage
    .flatMap((family) => [
      family.root,
      ...family.children
        .slice(
          childPageFor(family) * CHILDREN_PER_PAGE,
          (childPageFor(family) + 1) * CHILDREN_PER_PAGE,
        )
        .map((child) => child.row),
    ])
    .flatMap((row) => (row.native ? [row.session.id] : []));

  // Keep existing per-row detail hydration scoped only to visible native rows (no extra poll).
  const details = useBoardSessionDetails(
    sessions.map((session) => session.id),
    visibleIds,
  );

  const activeHostLabel = distinctHosts.find(([id]) => id === hostFilter)?.[1] ?? hostFilter;

  const renderRow = (row: SessionRow, kind: "root" | "child", depth = 0) => {
    const id = row.session.id;
    const item = sessionPanelId(id);
    const open = sidePanel.item === item;
    const projectId = row.native?.project_id ?? undefined;
    return (
      <SessionRowView
        key={id}
        row={row}
        kind={kind}
        depth={depth}
        open={open}
        onOpen={(element) => {
          if (open) sidePanel.close();
          else sidePanel.open(item, element);
        }}
        asOf={row.asOf ?? asOf}
        host={hostInfoBySession.labels.get(id) ?? ""}
        fullHost={hostInfoBySession.fullNames.get(id)}
        projectId={projectId}
        projectName={projectId ? projectNames.get(projectId) : undefined}
        agentLabel={activityAgentName(row.session.agentId)}
        replyTier={kind === "root" ? replyTiers?.get(id) : undefined}
        replyTierEnabled={replyTier}
        offline={isSessionOffline(row.native, nativeById)}
      />
    );
  };

  return (
    <section className="tb-sessions" aria-label={t("view.sessions")}>
      <div className="tb-s2-toolbar">
        <div className="tb-s2-scopes" role="group" aria-label={t("sessions.scopeLabel")}>
          {(["run", "alive", "me", "all"] as const).map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={scope === key}
              onClick={() => {
                setScope(key);
                setPage(0);
              }}
            >
              <span>{t(`sessions.scope.${key}`)}</span>
              <span className="tb-s2-cnt">{formatNumber(counts[key])}</span>
            </button>
          ))}
        </div>

        <label className="tb-s2-search">
          <SearchIcon size={14} aria-hidden="true" />
          {hostFilter && (
            <span className="tb-s2-host-chip">
              <MonitorIcon size={12} aria-hidden="true" />
              <span>{activeHostLabel}</span>
              <button
                type="button"
                aria-label={t("sessions.clearHost")}
                onClick={() => {
                  setHostFilter("");
                  setPage(0);
                }}
              >
                <XIcon size={12} aria-hidden="true" />
              </button>
            </span>
          )}
          <input
            type="search"
            value={query}
            aria-label={t("sessions.searchLabel")}
            placeholder={t("sessions.searchPlaceholder")}
            onChange={(event) => {
              setQuery(event.currentTarget.value);
              setPage(0);
            }}
          />
        </label>

        {distinctHosts.length > 0 && (
          <label className="tb-s2-select-wrap">
            <MonitorIcon size={14} aria-hidden="true" />
            <select
              aria-label={t("sessions.filterHost")}
              value={hostFilter}
              onChange={(event) => {
                setHostFilter(event.currentTarget.value);
                setPage(0);
              }}
            >
              <option value="">{t("sessions.allHosts")}</option>
              {distinctHosts.map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        )}

        <label className="tb-s2-select-wrap">
          <SortDescIcon size={14} aria-hidden="true" />
          <select
            aria-label={t("sessions.sortLabel")}
            value={sort}
            onChange={(event) => {
              setSort(event.currentTarget.value as SessionSort);
              setPage(0);
            }}
          >
            {(["recent", "me", "proj"] as const).map((key) => (
              <option key={key} value={key}>
                {t(`sessions.sort.${key}`)}
              </option>
            ))}
          </select>
        </label>
      </div>

      <div className="tb-s2-list">
        <div className="tb-s2-head" aria-hidden="true">
          <span />
          <span>{t("sessions.col.session")}</span>
          <span title={t("sessions.col.planHint")}>{t("sessions.col.plan")}</span>
          <span className="tb-s2-head-agent">{t("sessions.col.agentHost")}</span>
          <span className="tb-s2-head-proj">{t("sessions.col.project")}</span>
          <span className="tb-s2-head-act">{t("sessions.col.activity")}</span>
        </div>

        {familiesOnPage.length === 0 ? (
          <div className="tb-s2-empty">
            {rows.length === 0 ? (
              t("sessions.empty")
            ) : scope === "run" && counts.alive > 0 && !query && !hostFilter ? (
              <>
                <span>{t("sessions.emptyRunning")}</span>
                <button
                  type="button"
                  onClick={() => {
                    setScope("alive");
                    setPage(0);
                  }}
                >
                  {t("sessions.showOnline")}
                </button>
              </>
            ) : (
              t("sessions.emptyMatch")
            )}
          </div>
        ) : (
          familiesOnPage.map((family) => {
            const cPage = childPageFor(family);
            const cPages = Math.ceil(family.children.length / CHILDREN_PER_PAGE);
            return (
              <div
                className="tb-s2-family tb-session-group"
                key={family.root.session.id}
                data-session-group={family.root.session.id}
              >
                {renderRow(family.root, "root", 0)}
                {family.children.length > 0 && (
                  <div className="tb-s2-kids tb-session-children">
                    {family.children
                      .slice(cPage * CHILDREN_PER_PAGE, (cPage + 1) * CHILDREN_PER_PAGE)
                      .map(({ row, depth }) => renderRow(row, "child", depth))}
                    <BoardPager
                      page={cPage}
                      pages={cPages}
                      onChange={(value) =>
                        setChildPages((prev) => ({ ...prev, [family.root.session.id]: value }))
                      }
                    />
                  </div>
                )}
              </div>
            );
          })
        )}

        <BoardPager
          page={currentPage}
          pages={totalPages}
          onChange={(index) => {
            sidePanel.dismissUnpinned();
            setPage(index);
          }}
        />
      </div>

      {details.some((detail) => detail.isError) && (
        <p role="status">{t("sessions.detailsFailed")}</p>
      )}
      <p className="tb-s2-foot-hint">{t("sessions.scopeHint")}</p>
    </section>
  );
}
