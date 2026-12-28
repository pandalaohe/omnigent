import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArchiveIcon,
  ClockIcon,
  SettingsIcon,
  SquareIcon,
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
import { Link, useNavigate } from "@/lib/routing";
import { BoardWorkBlocks } from "@/shell/WorkBlockList";
import { toast } from "sonner";
import { continueArchivedSession } from "@/lib/sessionsApi";
import { isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import { getCurrentUserId } from "@/lib/identity";
import { downloadSessionFile } from "@/lib/filesApi";
import { triggerBrowserDownload } from "@/hooks/useFileContent";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { TaskSessionDocumentsBlock } from "./TaskBoardCardDocuments";
import type { DocJumpTarget } from "./taskBoardDocumentsData";
import {
  isMovingState,
  isStoppedState,
  sessionActivityState,
  useArchivedBoardSessions,
} from "./taskBoardLiveness";
import {
  StoppedSessionActions,
  StoppedSessionTags,
  type StoppedListProps,
  type useBoardSessionActions,
} from "./TaskBoardStopped";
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
const EMPTY_SESSIONS: BoardSession[] = [];

function childActivityCount(rows: BoardSession[], id: string, now: number) {
  return rows.filter(
    (row) => row.parent_session_id === id && isMovingState(sessionActivityState(row, now)),
  ).length;
}

type VisualSessionState =
  | "waiting"
  | "running"
  | "idle"
  | "archived"
  | "disconnected"
  | "stale"
  | "failed"
  | "stopped"
  | "settling"
  | "timer"
  | "background"
  | "keep_warm"
  | "children"
  | "parent_wait";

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
  const activity = sessionActivityState(native, Date.parse(asOf));
  if (activity === "offline") return "disconnected";
  if (activity === "inbox") return "waiting";
  if (activity) return activity;
  if (offline) return "disconnected";
  if (needsMe) return "waiting";
  const obs = sessionObservation(session, asOf);
  if (obs.state === "failed") return "failed";
  if (obs.state === "stale") return "stale";
  if (session.status === "running") return "running";
  return "idle";
}

const sessionIcons = {
  waiting: MessageSquareIcon,
  running: PlayIcon,
  settling: PlayIcon,
  children: PlayIcon,
  background: SettingsIcon,
  keep_warm: PauseIcon,
  timer: ClockIcon,
  parent_wait: MessageSquareIcon,
  stopped: SquareIcon,
  failed: SquareIcon,
  archived: ArchiveIcon,
  disconnected: WifiOffIcon,
  stale: PauseIcon,
  idle: PauseIcon,
} satisfies Record<VisualSessionState, typeof PlayIcon>;

function SessionStatusIcon({ state }: { state: VisualSessionState }) {
  const Icon = sessionIcons[state];
  const fill = ["running", "settling", "stopped", "failed"].includes(state);
  return (
    <span
      className="tb-s2-icon"
      data-state={state}
      title={t(`sessions.state.${state}`)}
      aria-hidden="true"
    >
      <Icon size={14} fill={fill ? "currentColor" : "none"} />
    </span>
  );
}

function backgroundCount(row?: BoardSession) {
  const work = row?.background;
  return work ? work.shells + work.async_calls + work.sub_agents + work.queued_inputs : 0;
}

function activityText(row: SessionRow, state: VisualSessionState, asOf: string): string {
  const { session, native } = row;
  const obs = sessionObservation(session, asOf);
  if (state === "archived") {
    return session.archivedAt
      ? t("sessions.activity.archived", { time: clock(session.archivedAt) })
      : t("sessions.activity.archivedUnknown");
  }
  if (state === "disconnected") return t("sessions.activity.disconnected");
  if (state === "running") return t("sessions.activity.running");
  if (
    state === "settling" ||
    state === "waiting" ||
    state === "parent_wait" ||
    state === "keep_warm"
  )
    return t(`sessions.state.${state}`);
  if (state === "children") return t("sessions.state.children");
  if (state === "background")
    return t("sessions.activity.background", { count: backgroundCount(native) });
  if (state === "timer")
    return native?.next_wake_at == null
      ? t("sessions.state.timer")
      : t("sessions.activity.wake", {
          time: clock(new Date(native.next_wake_at * 1000).toISOString()),
        });
  if (state === "stopped" || state === "failed") {
    const stoppedAt = native?.idle_since ?? native?.ended_at ?? native?.updated_at;
    return stoppedAt == null
      ? t(`sessions.state.${state}`)
      : t(state === "failed" ? "stopped.failedFor" : "stopped.stoppedFor", {
          duration: durationText(Math.max(0, Date.parse(asOf) / 1000 - stoppedAt)),
        });
  }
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

function ArchivedSessionDocuments({ sessionId }: { sessionId: string }) {
  const scope = useBoardReadScope();
  const files = useQuery({
    queryKey: ["taskBoard", "sessionDocuments", scope, sessionId],
    retry: false,
    queryFn: ({ signal }) =>
      readBoardJson<{ data: { id: string; name: string }[] }>(
        `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files?limit=20`,
        signal,
      ),
  });
  return (
    <div className="tb-sd-block">
      <header>{t("view.documents")}</header>
      <div className="tb-sd-block-body">
        {files.isPending ? (
          <p>{t("board.loading")}</p>
        ) : files.isError ? (
          <button className="tb-ov-btn" type="button" onClick={() => void files.refetch()}>
            {t("board.retry")}
          </button>
        ) : !files.data.data?.length ? (
          <p>{t("sessions.noDocuments")}</p>
        ) : (
          <ul className="tb-sd-task-list">
            {files.data.data.map(({ id, name }) => (
              <li key={id}>
                <button
                  type="button"
                  className="tb-sd-task-row"
                  onClick={async () => {
                    try {
                      triggerBrowserDownload(await downloadSessionFile(sessionId, id, name), name);
                    } catch {
                      toast.error(t("sessions.documentFailed"));
                    }
                  }}
                >
                  {name}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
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
  contextOnly = false,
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
  contextOnly?: boolean;
}) {
  const { session, task } = row;
  const waiting = sessionWaitingState(row, replyTier, offline, replyTierEnabled);
  const state = visualSessionState(row, asOf, waiting.needsMe, offline);
  const plan = sessionPlanSummary(session);
  const preview = sessionPreviewText(row);
  const rawKey = row.native?.linked_task?.key ?? (task ? activityTaskKey(task) : undefined);
  const clippedKey = rawKey ? clipDisplayColumns(rawKey, 20) : undefined;
  const displayTitle = row.native?.linked_task?.title ?? (task ? taskTitle(task) : session.label);
  const actLabel = activityText(row, state, asOf);
  const tierLabel = replyTier ? t(`legend.task.${replyTier}`) : undefined;
  const mobileMeta = [agentLabel, host, projectName].filter(Boolean).join(" · ");
  const projColor =
    projectId || projectName ? boardIdentityColor(projectId || projectName || "") : undefined;

  return (
    <div
      className={`tb-session-line tb-s2-row ${kind} state-${state} ${open ? "is-open" : ""} ${contextOnly ? "tb-s2-context" : ""}`}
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
          {state === "waiting" && waiting.needsMe && (
            <span className="tb-s2-flag is-wait">
              <HandIcon size={12} aria-hidden="true" />
              {t(waiting.kind === "reply" ? "sessions.badge.reply" : "sessions.badge.card")}
            </span>
          )}
          {!row.native?.liveness && !waiting.needsMe && waiting.offeredToParent && (
            <span className="tb-s2-flag is-mother" title={t("sessions.badge.offeredHint")}>
              <MessageSquareIcon size={12} aria-hidden="true" />
              {t("sessions.badge.offeredToParent")}
            </span>
          )}
        </div>
        {row.native?.liveness && <StoppedSessionTags row={row.native} />}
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
  seed,
  sessions,
  tasks,
  activityNow = Date.now(),
  sessionActions,
  sourceCaches,
  sidePanel,
  onOpenDocuments,
}: {
  sessionId: string;
  seed?: BoardSession;
  activityNow?: number;
  sessionActions?: ReturnType<typeof useBoardSessionActions>;
  sessions: BoardSession[];
  tasks: BoardTask[];
  sourceCaches?: Record<string, SourceCache>;
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  onOpenDocuments?: (target: DocJumpTarget) => void;
}) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const [continuing, setContinuing] = useState(false);
  const hosts = client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? [];
  const [{ hostAliases, replyTier: replyTierEnabled }] = useBoardPreferences();
  const details = useBoardSessionDetails([sessionId]);
  const live = details[0]?.data?.id === sessionId ? details[0].data : undefined;
  const hydrated = useMemo(() => {
    const list = sessions.find((session) => session.id === sessionId);
    if (list && !live) return sessions;
    if (list)
      return sessions.map((session) =>
        session.id === sessionId ? mergeBoardSessionDetail(session, live) : session,
      );
    if (seed) return [...sessions, mergeBoardSessionDetail(seed, live)];
    return live ? [...sessions, live] : sessions;
  }, [live, seed, sessionId, sessions]);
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

  if (!row) return <p>{t(details[0]?.isPending ? "board.loading" : "sidePanel.missing")}</p>;

  const asOf = row.asOf ?? new Date(activityNow).toISOString();
  const nativeById = new Map(hydrated.map((session) => [session.id, session]));
  const offline = isSessionOffline(row.native, nativeById);
  const waiting = sessionWaitingState(
    row,
    replyTierEnabled && row.native ? sessionReplyTier(row.native) : undefined,
    offline,
    replyTierEnabled,
  );
  const state = visualSessionState(row, asOf, waiting.needsMe, offline);
  const archived = state === "archived";
  const native = row.native;
  const movingChildren = childActivityCount(hydrated, sessionId, activityNow);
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

      {archived && (
        <p className="tb-sd-block-body tb-sd-archived">{t("sessions.archivedBanner")}</p>
      )}
      <div className="tb-sd-actions">
        {row.native && (
          <Link
            to={
              archived && sessionActions
                ? `/archive/${encodeURIComponent(sessionId)}`
                : boardSessionLink(sessionId)
            }
            className="tb-sd-btn-primary"
          >
            <ArrowUpRightIcon size={14} aria-hidden="true" />
            {t(archived && sessionActions ? "sessions.openRecord" : "sessions.detail.openSession")}
          </Link>
        )}
        {archived && native && sessionActions && (
          <>
            {isOwnerLevel(native.permission_level ?? null) && (
              <button
                type="button"
                className="tb-ov-btn"
                disabled={sessionActions.archivePendingId === sessionId}
                onClick={() => void sessionActions.setArchived(sessionId, false)}
              >
                {t("sessions.restore")}
              </button>
            )}
            {isEditorLevel(native.permission_level ?? null) && (
              <button
                type="button"
                className="tb-ov-btn"
                disabled={continuing}
                onClick={async () => {
                  setContinuing(true);
                  try {
                    const next = await continueArchivedSession(sessionId);
                    navigate(boardSessionLink(next.id));
                  } catch {
                    toast.error(t("sessions.continueArchivedFailed"));
                  } finally {
                    setContinuing(false);
                  }
                }}
              >
                {t("actions.continueNew")}
              </button>
            )}
          </>
        )}
        {!archived &&
          native &&
          sessionActions &&
          !native.parent_session_id &&
          (isStoppedState(sessionActivityState(native, activityNow)) ||
            native.recovery?.liveness === "background") && (
            <StoppedSessionActions row={native} actions={sessionActions} />
          )}
        {!archived && explicitTask && (
          <TaskBoardActions
            actions={taskActions(explicitTask["omnigent.ai:actions"]).slice(0, 1)}
            fallbackPrompt={taskTitle(explicitTask)}
            actionLabel={t("actions.continueNew")}
          />
        )}
      </div>

      {archived && native && (
        <div className="tb-sd-block">
          <header>{t("sessions.activityDates")}</header>
          <dl className="tb-sd-block-body tb-sd-signals">
            {(
              [
                ["created", native.created_at],
                ["updated", native.updated_at],
                ["archived", native.archived_at],
              ] as const
            ).map(([label, value]) =>
              value == null ? null : (
                <div key={label}>
                  <dt>{t(`sessions.date.${label}`)}</dt>
                  <dd>{formatDate(value * 1000, { dateStyle: "medium", timeStyle: "short" })}</dd>
                </div>
              ),
            )}
          </dl>
        </div>
      )}
      {!archived && native?.liveness && (
        <div className="tb-sd-block">
          <header>{t("sessions.signals.title")}</header>
          <dl className="tb-sd-block-body tb-sd-signals">
            {(
              [
                [
                  "turn",
                  state === "running",
                  t(
                    `sessions.state.${native.foreground_status === "running" ? "running" : native.foreground_status === "failed" ? "failed" : "idle"}`,
                  ),
                ],
                [
                  "question",
                  state === "waiting" || state === "parent_wait",
                  state === "waiting" || state === "parent_wait"
                    ? t(`sessions.state.${state}`)
                    : null,
                ],
                [
                  "children",
                  state === "children",
                  movingChildren > 0
                    ? t("sessions.signals.childCount", { count: movingChildren })
                    : null,
                ],
                [
                  "background",
                  state === "background",
                  backgroundCount(native) > 0
                    ? t("sessions.activity.background", { count: backgroundCount(native) })
                    : native.background?.unknown
                      ? t("sessions.signals.backgroundUnknown")
                      : null,
                ],
                [
                  "wake",
                  state === "timer",
                  native.next_wake_at != null
                    ? formatDate(native.next_wake_at * 1000, {
                        dateStyle: "short",
                        timeStyle: "short",
                      })
                    : null,
                ],
                [
                  "host",
                  state !== "disconnected",
                  t(
                    state === "disconnected"
                      ? "sessions.signals.offline"
                      : "sessions.signals.online",
                  ),
                ],
              ] as const
            ).map(([label, active, value]) => (
              <div key={label} data-active={active}>
                <dt>{t(`sessions.signals.${label}`)}</dt>
                <dd>{value ?? t("sessions.noValue")}</dd>
              </div>
            ))}
            <div>
              <dt>{t("sessions.signals.verdict")}</dt>
              <dd>{t(`sessions.state.${state}`)}</dd>
            </div>
          </dl>
        </div>
      )}

      {!archived && waiting.needsMe && (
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

      <BoardWorkBlocks
        key={sessionId}
        session={sessionId}
        version={String(row.native?.updated_at ?? "")}
        fallback={
          planSteps.length > 0 && (
            <div className="tb-sd-block">
              <header>
                <ListChecksIcon size={14} aria-hidden="true" />
                <span>{t("sessions.detail.planTitle")}</span>
                {planSummary && (
                  <span className="tb-sd-meta">
                    {t("sessions.planProgress", {
                      done: planSummary.done,
                      total: planSummary.total,
                    })}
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
          )
        }
      />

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

      <TaskSessionDocumentsBlock tasks={mergedBoundTasks} onOpenDocuments={onOpenDocuments} />

      {archived && sessionActions ? (
        <ArchivedSessionDocuments sessionId={sessionId} />
      ) : (
        !archived && <TaskScheduleList sessionId={sessionId} />
      )}
    </section>
  );
}

export function TaskBoardSessions({
  sessions,
  tasks,
  modern = false,
  selectedScope,
  onSelectScope,
  activityNow = Date.now(),
  stoppedRows = EMPTY_SESSIONS,
  stoppedList,
  loadStopped,
  loadingMoreStopped,
  replyTier = false,
  sourceCaches,
  sidePanel,
}: {
  sessions: BoardSession[];
  tasks: BoardTask[];
  modern?: boolean;
  selectedScope?: SessionScope;
  onSelectScope?: (scope: SessionScope) => void;
  activityNow?: number;
  stoppedRows?: BoardSession[];
  stoppedList?: StoppedListProps;
  loadStopped?: () => void;
  loadingMoreStopped?: boolean;
  replyTier?: boolean;
  sourceCaches?: Record<string, SourceCache>;
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  onView?: (view: "history" | "today") => void;
}) {
  const [legacyScope, setLegacyScope] = useBoardTabState<"run" | "alive" | "me" | "all">(
    "sessions.legacyScope",
    "run",
  );
  const scope = modern ? (selectedScope ?? "move") : legacyScope;
  const scopes: readonly (SessionScope | "run" | "alive" | "me")[] = modern
    ? ["move", "stop", "all", "archived"]
    : ["run", "alive", "me", "all"];
  const [query, setQuery] = useBoardTabState("sessions.query", "");
  const [hostFilter, setHostFilter] = useBoardTabState("sessions.host", "");
  const [sort, setSort] = useBoardTabState<SessionSort>("sessions.sort", "recent");
  const [page, setPage] = useBoardTabState("sessions.page", 0);
  const [childPages, setChildPages] = useBoardTabState<Record<string, number>>(
    "sessions.childPages",
    {},
  );

  const lastScope = useRef(scope);
  useEffect(() => {
    if (lastScope.current === scope) return;
    lastScope.current = scope;
    setPage(0);
  }, [scope, setPage]);
  const archive = useArchivedBoardSessions(
    scope === "archived" || (!modern && scope === "all"),
    query,
    hostFilter,
  );
  const archivedRows = archive.data?.pages.flatMap((entry) => entry.data) ?? EMPTY_SESSIONS;
  const client = useQueryClient();
  const viewerScope = useBoardReadScope();
  const hosts =
    client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? EMPTY_HOSTS;
  const { data: projects } = useProjects({
    enabled: sessions.some((session) => !!session.project_id),
  });
  const [{ hostAliases }] = useBoardPreferences();
  const asOf = new Date(activityNow).toISOString();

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

  const stoppedById = new Map(stoppedRows.map((row) => [row.id, row]));
  const activeIds = new Set(hydrated.map(({ id }) => id));
  const live: BoardSession[] = hydrated.map((row) => ({
    ...stoppedById.get(row.id),
    ...row,
    linked_task: stoppedById.get(row.id)?.linked_task,
  }));
  for (const row of stoppedRows) {
    if (!activeIds.has(row.id)) live.push(row);
  }
  const rows = boardSessionRows(
    scope === "archived" ? [] : tasks,
    scope === "archived"
      ? archivedRows
      : !modern && scope === "all"
        ? [...live, ...archivedRows]
        : live,
    sourceCaches,
  );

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

  const offlineHosts = new Set(
    hosts.filter((host) => host.state === "offline").map((host) => host.host_id),
  );
  const { families, counts } = sessionFamilyView(rows, asOf, {
    stoppedIds: modern ? stoppedById : undefined,
    scope,
    query,
    hostFilter,
    sort: sort === "longest" && scope !== "stop" ? "recent" : sort,
    now: activityNow,
    viewer: getCurrentUserId(),
    legacy: !modern,
    projectNames,
    hostLabels,
    hostIds,
    offlineHosts,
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

  const renderRow = (row: SessionRow, kind: "root" | "child", depth = 0, contextOnly = false) => {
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
        contextOnly={contextOnly}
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
          {scopes.map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={scope === key}
              onClick={() => {
                if (key === "run" || key === "alive" || key === "me" || (!modern && key === "all"))
                  setLegacyScope(key);
                else onSelectScope?.(key);
              }}
            >
              <span>{t(`sessions.scope.${key}`)}</span>
              {key !== "archived" && scope !== "archived" && (
                <span className="tb-s2-cnt">
                  {formatNumber(key === "stop" && stoppedList ? stoppedList.count : counts[key])}
                  {key === "stop" && loadStopped ? "+" : ""}
                </span>
              )}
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

        {scope === "archived" ? (
          <span className="tb-s2-muted">{t("sessions.archivedSort")}</span>
        ) : (
          <label className="tb-s2-select-wrap">
            <SortDescIcon size={14} aria-hidden="true" />
            <select
              aria-label={t("sessions.sortLabel")}
              value={sort === "longest" && scope !== "stop" ? "recent" : sort}
              onChange={(event) => {
                setSort(event.currentTarget.value as SessionSort);
                setPage(0);
              }}
            >
              {(modern
                ? scope === "stop"
                  ? ["recent", "proj", "longest"]
                  : ["recent", "proj"]
                : ["recent", "me", "proj"]
              ).map((key) => (
                <option key={key} value={key}>
                  {t(`sessions.sort.${key}`)}
                </option>
              ))}
            </select>
          </label>
        )}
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
            {scope === "stop" && stoppedList?.failed ? (
              <button type="button" onClick={stoppedList.retry}>
                {t("board.retry")}
              </button>
            ) : scope === "stop" && stoppedList?.loading ? (
              t("board.loading")
            ) : scope === "archived" && archive.isPending ? (
              t("board.loading")
            ) : scope === "archived" && archive.isError ? (
              <button type="button" onClick={() => void archive.refetch()}>
                {t("board.retry")}
              </button>
            ) : rows.length === 0 ? (
              t("sessions.empty")
            ) : scope === "run" && counts.alive > 0 && !query && !hostFilter ? (
              <>
                <span>{t("sessions.emptyRunning")}</span>
                <button
                  type="button"
                  onClick={() => {
                    setLegacyScope("alive");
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
                {renderRow(family.root, "root", 0, family.contextOnly)}
                {scope === "stop" && family.root.native && stoppedList && (
                  <div className="tb-stopped-actions">
                    <StoppedSessionActions
                      row={family.root.native}
                      actions={stoppedList.actions}
                      primary
                    />
                  </div>
                )}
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

      {scope === "stop" && loadStopped && (
        <button
          type="button"
          className="tb-ov-btn"
          disabled={loadingMoreStopped}
          onClick={loadStopped}
        >
          {t("stopped.loadMore")}
        </button>
      )}
      {scope === "archived" && archive.hasNextPage && (
        <button
          type="button"
          className="tb-ov-btn"
          disabled={archive.isFetchingNextPage}
          onClick={() => {
            void archive.fetchNextPage().then((result) => {
              if (!result.isFetchNextPageError && result.data)
                setPage(result.data.pages.length - 1);
            });
          }}
        >
          {t(archive.isFetchNextPageError ? "board.retry" : "sessions.loadArchived")}
        </button>
      )}
      {details.some((detail) => detail.isError) && (
        <p role="status">{t("sessions.detailsFailed")}</p>
      )}
    </section>
  );
}
