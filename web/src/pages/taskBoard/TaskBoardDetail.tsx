import {
  hasActiveTaskWaitingNote,
  normalizeOmnigentSessionId,
  routeState,
  sessionEffectiveLiveness,
  type RouteState,
} from "./taskBoardRouteModel";
import { useMemo, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  XIcon,
  HandIcon,
  ActivityIcon,
  CalendarClockIcon,
  CircleCheckIcon,
  PackageCheckIcon,
  CircleXIcon,
  BanIcon,
  ClockIcon,
  CircleDotIcon,
  ArchiveIcon,
  PauseCircleIcon,
  SquareTerminalIcon,
  StarIcon,
} from "lucide-react";
import { showToast } from "@/components/ui/toast";
import { formatAgeChip, patchNativeTask } from "./taskAttentionApi";
import { Link } from "@/lib/routing";
import { boardAttention } from "./boardAttentionData";
import { useBoardCadence, useBoardPreferences } from "./taskBoardPreferences";
import type { SourceCache, SourceDisplay } from "./taskBoardSnapshotData";
import {
  isOpenTask,
  readBoardJson,
  safeSourceLink,
  taskIdentity,
  type BoardTask,
} from "./taskBoardData";
import { sessionHostId, useBoardSessionDetails, type BoardSession } from "./taskBoardNative";
import { taskLocalTime } from "./taskBoardRouteData";
import { displayCost, sessionObservation } from "./taskBoardDisplay";
import {
  boardSessionRows,
  boardGroupColors,
  boardSessionLiveness,
  mergeBoardSessionDetail,
  stoppedSessionWaitingNote,
} from "./taskBoardSessionData";
import { formatDate, formatNumber, t } from "./taskBoardText";
import { interfaceText } from "@/lib/interfaceText";
import {
  activityAgentName,
  activityName,
  activityTaskName,
  boardDuration,
} from "./taskBoardPresentation";
import { BoardAgentLogo } from "./BoardIdentityMark";
import { TaskSourceDetails } from "./TaskSourceDetails";
import { TaskCardDocumentsBlock } from "./TaskBoardCardDocuments";
import type { DocJumpTarget } from "./taskBoardDocumentsData";
import { TaskBoardFoldText } from "./TaskBoardFoldText";
import {
  BoardRequestLink,
  boardSessionLink,
  TaskBoardActions,
  taskActions,
} from "./TaskBoardActions";
import { boardExitProps } from "@/lib/boardFrame";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import { hostLabel, Tag } from "./boardTags";
import { TaskAttentionBlocks } from "./TaskAttentionBlocks";
import { clipDisplayWidth, isClippedDisplayWidth } from "./taskBoardWidth";
import { TaskBoardFold } from "./TaskBoardFold";
import {
  TaskChecklistBlock,
  TaskNextSteps,
  TaskRelationsBlock,
  TaskSessionsBlock,
  TaskStateBlock,
  type CardSession,
} from "./TaskBoardCardBlocks";
import { cardRelations, isLookupSummary } from "./taskBoardCardData";
import "./taskBoardDetail.css";

export const taskTitle = (task: BoardTask) => activityTaskName(task);

export function BoardDate({
  value,
  observed,
  zone,
}: {
  value?: string;
  observed?: boolean;
  zone?: string;
}) {
  const time = value ? taskLocalTime(value, zone) : NaN;
  if (!value || !Number.isFinite(time)) return null;
  return (
    <time dateTime={value}>
      {formatDate(new Date(time), { dateStyle: "medium", timeStyle: "short" })}
      {observed && <span className="ml-1 text-muted-foreground">{t("detail.observed")}</span>}
    </time>
  );
}

function Tile({
  label,
  children,
  sub,
  verdict = "",
}: {
  label: string;
  children: ReactNode;
  sub?: ReactNode;
  verdict?: string;
}) {
  return (
    <div className={`tb-dc-tile ${verdict}`}>
      <span>{label}</span>
      <b>{children}</b>
      {sub && <small>{sub}</small>}
    </div>
  );
}
const detailStateIcons: Record<RouteState, typeof ActivityIcon> = {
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
const toolDuration = (seconds: number) => {
  const rounded = Math.round(seconds);
  if (rounded < 60) return t("detail.toolSeconds", { count: rounded });
  if (rounded < 3600) return t("detail.toolMinutes", { count: Math.round(rounded / 60) });
  const hours = Math.floor(rounded / 3600),
    minutes = Math.round((rounded % 3600) / 60);
  return hours >= 24
    ? t("detail.toolDays", { days: Math.floor(hours / 24), hours: hours % 24 })
    : t("detail.toolHours", {
        hours,
        minutes: minutes ? ` ${t("detail.toolMinutes", { count: minutes })}` : "",
      });
};

export function TaskBoardDetail({
  task,
  tasks,
  relationContextReady = true,
  sessions,
  onSelect,
  onClose,
  onOpenSession,
  sourceCache,
  selectedSessionId,
  inSidePanel = false,
  followSeries,
  onOpenDocuments,
  boardMark,
}: {
  task: BoardTask;
  tasks: BoardTask[];
  relationContextReady?: boolean;
  sessions: BoardSession[];
  onSelect: (task: BoardTask) => void;
  onClose: () => void;
  onOpenSession?: (sessionId: string) => void;
  sourceCache?: SourceCache;
  selectedSessionId?: string;
  inSidePanel?: boolean;
  followSeries?: {
    followed: boolean;
    pending?: boolean;
    onToggle: () => void;
  };
  onOpenDocuments?: (target: DocJumpTarget) => void;
  boardMark?: "shelved" | "closed" | null;
}) {
  const [clearingWaitingNote, setClearingWaitingNote] = useState(false);
  const cadence = useBoardCadence();
  const client = useQueryClient();
  const [{ hostAliases }] = useBoardPreferences();
  const hosts = client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? [];
  const archived = Boolean(task["omnigent.ai:gone"]);
  const detailSnapshot = archived ? undefined : sourceCache?.pin?.id;
  const detailGeneration = archived
    ? task["omnigent.ai:sourceGeneration"]
    : (sourceCache?.pin?.sourceGeneration ?? task["omnigent.ai:sourceGeneration"]);
  const query = useQuery({
    queryKey: [
      "taskBoard",
      "item",
      task["omnigent.ai:source"],
      task.uid,
      task.updated,
      detailSnapshot,
      detailGeneration,
    ],
    queryFn: () =>
      readBoardJson<BoardTask>(
        `/v1/me/tasks/item?${new URLSearchParams({
          source: task["omnigent.ai:source"],
          uid: task.uid,
          ...(detailSnapshot ? { snapshot: detailSnapshot } : {}),
          ...(detailGeneration ? { source_generation: detailGeneration } : {}),
        })}`,
      ),
    enabled: archived || !sourceCache || (!!sourceCache.pin && sourceCache.pin.phase !== "staging"),
    retry: false,
    staleTime: 30_000,
    refetchInterval: cadence,
  });
  const archivedDisplay = useQuery({
    queryKey: ["taskBoard", "sourceDisplay", task["omnigent.ai:source"], detailGeneration],
    queryFn: () =>
      readBoardJson<{ display: SourceDisplay }>(
        `/v1/me/tasks/sources/${encodeURIComponent(task["omnigent.ai:source"])}/display${detailGeneration ? `?${new URLSearchParams({ source_generation: detailGeneration })}` : ""}`,
      ),
    enabled: archived,
    retry: false,
    staleTime: 60_000,
  });
  const resolvedSourceDisplay = archived
    ? (archivedDisplay.data?.display ?? sourceCache?.display)
    : sourceCache?.display;
  // A summary from the relation lookup carries no full session rows; show it without them
  // until the item read returns the task itself.
  const current = useMemo(
    () =>
      query.data ??
      (isLookupSummary(task)
        ? {
            ...task,
            "omnigent.ai:sourceDisplay": task["omnigent.ai:sourceDisplay"] && {
              ...task["omnigent.ai:sourceDisplay"],
              sessions: [],
            },
          }
        : task),
    [query.data, task],
  );
  const display = current["omnigent.ai:sourceDisplay"];
  const ids = [
    ...new Set([
      ...(display?.sessions?.map((s) => s.id) ?? []),
      ...(current["omnigent.ai:workedBy"]?.map((s) => s.session) ?? []),
    ]),
  ];
  const legacyIds = new Set(current["omnigent.ai:workedBy"]?.map((span) => span.session) ?? []);
  const legacyNorms = new Set([...legacyIds].map((id) => normalizeOmnigentSessionId(id) ?? id));
  const linkedNorms = new Set(ids.map((id) => normalizeOmnigentSessionId(id) ?? id));
  const baseById = useMemo(() => new Map(sessions.map((s) => [s.id, s])), [sessions]);
  const baseByNorm = useMemo(() => {
    const map = new Map<string, BoardSession>();
    for (const s of sessions) {
      const norm = normalizeOmnigentSessionId(s.id);
      if (norm) map.set(norm, s);
    }
    return map;
  }, [sessions]);
  const detailQueryIds = [
    ...new Set(
      ids.flatMap((id) => {
        const direct = baseById.get(id);
        if (direct) return [direct.id];
        const norm = normalizeOmnigentSessionId(id);
        const listed = norm && baseByNorm.get(norm);
        if (listed) return [listed.id];
        return current["omnigent.ai:source"] === "native" ? [norm ?? id] : [];
      }),
    ),
  ];
  const details = useBoardSessionDetails(detailQueryIds);
  const byId = new Map(baseById);
  details.forEach((detail) => {
    if (detail.data) {
      const dNorm = normalizeOmnigentSessionId(detail.data.id);
      const list = byId.get(detail.data.id) ?? (dNorm ? baseByNorm.get(dNorm) : undefined);
      const key = list?.id ?? detail.data.id;
      byId.set(key, list ? mergeBoardSessionDetail(list, detail.data) : detail.data);
    }
  });
  const groupColor = boardGroupColors(tasks).get(taskIdentity(current));
  const rows = boardSessionRows([current], [...byId.values()]).filter((row) => {
    const rowNorm = normalizeOmnigentSessionId(row.session.id) ?? row.session.id;
    return (
      (ids.includes(row.session.id) || linkedNorms.has(rowNorm)) &&
      (row.task
        ? taskIdentity(row.task) === taskIdentity(current)
        : legacyIds.has(row.session.id) || legacyNorms.has(rowNorm))
    );
  });
  const linked = rows.map((row) => {
    const rowNorm = normalizeOmnigentSessionId(row.session.id) ?? row.session.id;
    return {
      ...row.session,
      createdAt:
        row.session.createdAt ||
        current["omnigent.ai:workedBy"]?.find(
          (span) =>
            span.session === row.session.id ||
            (normalizeOmnigentSessionId(span.session) ?? span.session) === rowNorm,
        )?.from ||
        "",
    };
  });
  const selected = linked.find((s) => s.id === selectedSessionId);
  const live = selected ?? linked.find((s) => s.status !== "archived");
  const asOf = resolvedSourceDisplay?.asOf ?? new Date(Date.now()).toISOString();
  const parsedAsOf = Date.parse(asOf);
  const detailNow = Number.isFinite(parsedAsOf) ? parsedAsOf : Date.now();
  const state = routeState(current, byId, detailNow, boardMark);
  const StateIcon = detailStateIcons[state];
  const stamp = (value: string) =>
    formatDate(Date.parse(value), {
      ...(formatDate(Date.parse(value), { year: "numeric", month: "2-digit", day: "2-digit" }) ===
      formatDate(Date.parse(asOf), { year: "numeric", month: "2-digit", day: "2-digit" })
        ? {}
        : { month: "2-digit" as const, day: "2-digit" as const }),
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    });
  const now = live?.now ?? display?.current;
  const need = isOpenTask(current)
    ? (live?.need ??
      (live?.questions?.length ? live.questions.map((q) => q.text).join("；") : undefined) ??
      display?.need ??
      current["omnigent.ai:waiting"]?.note)
    : undefined;
  const tool = live?.tool;
  const toolClock = live && byId.has(live.id) ? new Date(Date.now()).toISOString() : asOf;
  const toolElapsed = tool
    ? (Date.parse(toolClock) - Date.parse(tool.startedAt)) / 1000
    : undefined;
  const next = live?.next ?? display?.next ?? current["omnigent.ai:next"];
  const actors = new Map(
    (display?.actors ?? []).map((a) => [a.agentId, activityAgentName(a.agentId, a.label)]),
  );
  linked.forEach((s) => {
    if (!actors.has(s.agentId)) actors.set(s.agentId, activityAgentName(s.agentId));
  });
  const last = display?.lastActivity ?? current.updated;
  const checks = display?.checks ?? [];
  const checkHosts = resolvedSourceDisplay?.checkHosts ?? [
    ...new Set(checks.map((check) => check.host)),
  ];
  const verdict = checks.some((c) => c.verdict === "failed")
    ? "failed"
    : checks.some((c) => c.verdict === "flaky")
      ? "flaky"
      : checks.length
        ? "passed"
        : "";
  const commits = [...(display?.commits ?? [])].sort((a, b) => b.at.localeCompare(a.at));
  const roll = displayCost({ version: 1, ...display, sessions: linked });
  const nodes =
    display?.nodeSelection !== "intervals" && linked.length ? linked : (display?.intervals ?? []);
  const intervals = display?.intervals?.length
    ? display.intervals
    : linked.map((s) => ({
        id: s.id,
        from: s.createdAt,
        to: sessionObservation(s, byId.has(s.id) ? new Date(Date.now()).toISOString() : asOf)
          .workEnd,
        agentId: s.agentId,
        live: s.status === "running",
      }));
  const validIntervals = intervals.filter(
    (s) => Number.isFinite(Date.parse(s.from)) && Number.isFinite(Date.parse(s.to ?? asOf)),
  );
  const start = Math.min(
    ...validIntervals.map((s) => Date.parse(s.from)),
    ...(display?.events ?? []).map((e) => Date.parse(e.at)),
  );
  const end = Date.parse(asOf),
    span = Math.max(1, end - start);
  const id = taskIdentity(current);
  const relationSides = useMemo(
    () => cardRelations(current, tasks, undefined, baseById),
    [baseById, current, tasks],
  );
  const hasParent = relationSides.up.kinds.some((kind) => kind.kind === "parent");
  const quote = display?.quotes?.filter((q) => q.text.length > 8) ?? [];
  const namedSessions = linked.map((session) => {
    const native = byId.get(session.id);
    const liveness = native && boardSessionLiveness(native, byId);
    const currentHost =
      native && hosts.find((host) => host.host_id === sessionHostId(native, byId))?.name;
    const host =
      (session.host !== native?.host_id ? session.host : undefined) ??
      current["omnigent.ai:workedBy"]?.find((work) => work.session === session.id)?.host ??
      currentHost;
    return {
      session,
      native,
      host,
      currentHost,
      liveness,
      available: !!native && session.status !== "archived" && liveness !== "offline",
    };
  });
  const primary =
    namedSessions.find((entry) => entry.session.id === selectedSessionId && entry.available) ??
    namedSessions.find((entry) => entry.available);
  const primaryEffectiveLive = primary?.native
    ? sessionEffectiveLiveness(primary.native)
    : undefined;
  const primaryStopped = primaryEffectiveLive === "stopped" || primaryEffectiveLive === "failed";
  const pendingIds = new Set(
    namedSessions.flatMap(({ native }) => native?.pending_approval_ids ?? []),
  );
  const pending = boardAttention(tasks, [...byId.values()], new Set()).waiting.find(
    (row) =>
      row.elicitationId &&
      row.session &&
      (pendingIds.has(row.elicitationId) || ids.includes(row.session.id)),
  );
  const fallbackHost =
    namedSessions.find((entry) => entry.session.id === selectedSessionId)?.host ??
    primary?.host ??
    namedSessions.find((entry) => !!entry.host)?.host;
  const openSessions = new Map<string, string>();
  for (const { session, currentHost, available, liveness } of namedSessions) {
    if (currentHost && available && liveness === "live" && !openSessions.has(currentHost))
      openSessions.set(currentHost, session.id);
  }
  const sourceLink = safeSourceLink(
    Object.values(current.links ?? {}).find((l) => l.rel === "alternate")?.href,
  );
  const facts = (
    <>
      {!!Object.keys(current["omnigent.ai:sourceFields"] ?? {}).length && (
        <dl className="tb-dc-source-fields">
          {Object.entries(current["omnigent.ai:sourceFields"] ?? {}).map(([key, field]) => (
            <div key={key}>
              <dt>{field.label}</dt>
              <dd>{field.value}</dd>
            </div>
          ))}
        </dl>
      )}
      <div className="tb-dc-tiles">
        {actors.size > 0 && (
          <Tile label={t("detail.handlers")} sub={live?.host}>
            <>
              <span className="tb-dc-who">
                {[...actors].map(([agent]) => (
                  <BoardAgentLogo key={agent} id={agent} />
                ))}
              </span>
              {actors.size === 1
                ? [...actors.values()][0]
                : t("detail.actorCount", { count: actors.size })}
            </>
          </Tile>
        )}
        {last && (
          <Tile label={t("detail.lastMovement")} sub={stamp(last)}>
            {t("detail.ago", {
              time: boardDuration(Math.max(60, (end - Date.parse(last)) / 1000)),
            })}
          </Tile>
        )}
        {checks.length > 0 && (
          <Tile
            label={t("detail.tests")}
            verdict={verdict}
            sub={
              checks.length > 0 &&
              checkHosts.map((host) => {
                const check = checks.find((item) => item.host === host);
                return (
                  <span key={host}>
                    {host}{" "}
                    {check ? (
                      <>
                        {t(`sessions.check.${check.verdict}`)}{" "}
                        {t("detail.checkCount", { count: check.count })}
                      </>
                    ) : (
                      t("detail.noCheckRecord")
                    )}
                    <br />
                  </span>
                );
              })
            }
          >
            {t(`sessions.check.${verdict}`)}
          </Tile>
        )}
        {commits.length > 0 && (
          <Tile label={t("detail.commits")} sub={<code>{commits[0].sha}</code>}>
            {t("detail.commitCount", { count: commits.length })}
          </Tile>
        )}
        {roll.amount !== null && (
          <Tile
            label={t("detail.cost")}
            sub={<>{t("detail.segmentCount", { count: nodes.length })}</>}
          >
            <span
              className={`tb-dc-money ${roll.kind}`}
              title={[
                t(`sessions.cost.${roll.kind}.hint`),
                ...new Set(
                  nodes.flatMap((node) => (node.cost?.sourceLabel ? [node.cost.sourceLabel] : [])),
                ),
                roll.unpriced ? t("detail.unpriced", { count: roll.unpriced }) : "",
              ]
                .filter(Boolean)
                .join(" · ")}
            >
              <span>
                {"$"}
                {formatNumber(roll.amount, {
                  minimumFractionDigits: 2,
                  maximumFractionDigits: 2,
                })}
              </span>
              <i>{t(`sessions.cost.${roll.kind}`)}</i>
            </span>
          </Tile>
        )}
      </div>
    </>
  );
  const timeline = validIntervals.length > 0 && (
    <section>
      <h5>{t("detail.workTimeline")}</h5>
      <div className="tb-dc-track">
        {validIntervals.map((s) => {
          const liveSegment = s.to === null || ("live" in s && s.live);
          const to = s.to ?? asOf;
          return (
            <i
              key={s.id}
              className={`tb-dc-segment ag-${s.agentId}${liveSegment ? " live" : ""}`}
              style={{
                left: `${((Date.parse(s.from) - start) / span) * 100}%`,
                width: `${Math.max(0.8, ((Date.parse(to) - Date.parse(s.from)) / span) * 100)}%`,
              }}
              title={`${activityAgentName(s.agentId, actors.get(s.agentId))} ${stamp(s.from)} → ${liveSegment ? t("detail.now") : stamp(to)} (${boardDuration(Math.max(0, (Date.parse(to) - Date.parse(s.from)) / 1000))})`}
            />
          );
        })}
      </div>
      <div className="tb-dc-axis">
        <span>{stamp(new Date(start).toISOString())}</span>
        <span>
          {[...new Set(validIntervals.map((s) => s.agentId))].map((agent) => (
            <BoardAgentLogo key={agent} id={agent} size={16} compact />
          ))}
          {t("detail.segmentCount", { count: validIntervals.length })}
        </span>
        <span>{t("detail.now")}</span>
      </div>
    </section>
  );
  const nowIso = new Date(Date.now()).toISOString();
  const spansBySession = new Map<string, BoardTask[]>();
  for (const item of tasks)
    for (const work of item["omnigent.ai:workedBy"] ?? [])
      if (taskIdentity(item) !== id)
        spansBySession.set(work.session, [...(spansBySession.get(work.session) ?? []), item]);
  const latestSpan = (sessionId: string) =>
    current["omnigent.ai:workedBy"]
      ?.filter((work) => work.session === sessionId)
      .sort((a, b) => b.from.localeCompare(a.from))[0];
  const alsoWorked = (sessionId: string) => [
    ...new Map(
      (spansBySession.get(sessionId) ?? []).map((item) => [taskIdentity(item), item]),
    ).values(),
  ];
  const cardSessions: CardSession[] = namedSessions.map(({ session, native, host, available }) => {
    const observation = sessionObservation(session, native ? nowIso : asOf);
    const work = latestSpan(session.id);
    const effective = native ? sessionEffectiveLiveness(native) : undefined;
    const isStopped = effective === "stopped" || effective === "failed";
    const isArchived = session.status === "archived" || Boolean(native?.archived);
    return {
      id: session.id,
      title: session.title,
      // A native session must be reachable; a source-only session is as live as the source says.
      live:
        (native ? available : true) && ["running", "waiting", "idle"].includes(observation.state),
      stopped: isStopped,
      archived: isArchived,
      waitingTag: isStopped ? stoppedSessionWaitingNote(current, native) : undefined,
      from: work?.from ?? session.createdAt,
      to: work?.to,
      agent: activityAgentName(session.agentId),
      host,
      status: t(`sessions.state.${observation.state}`),
      link: !!native,
      cost: session.cost?.amount ?? undefined,
      alsoWorked: alsoWorked(session.id),
    };
  });
  // Sessions this board no longer lists still worked on the task: list them from their spans.
  for (const work of current["omnigent.ai:workedBy"] ?? []) {
    if (cardSessions.some((entry) => entry.id === work.session)) continue;
    const latest = latestSpan(work.session) ?? work;
    cardSessions.push({
      id: work.session,
      title: t("card.sessionUnlisted", { id: work.session.slice(0, 8) }),
      live: false,
      from: latest.from,
      to: latest.to,
      agent: work.agent ? activityAgentName(work.agent) : undefined,
      host: work.host,
      status: t(latest.to ? "card.sessionEnded" : "card.sessionUnknown"),
      link: false,
      alsoWorked: alsoWorked(work.session),
    });
  }
  const liveSessions = cardSessions.filter((entry) => entry.live).length;
  const hasLiveOrStoppedSession = cardSessions.some(
    (entry) => !entry.archived && (entry.live || entry.stopped),
  );
  const recordedWaiting =
    isOpenTask(current) && current["omnigent.ai:waiting"]?.on === "user"
      ? current["omnigent.ai:waiting"]
      : undefined;
  const canClearWaitingNote = current["omnigent.ai:source"] === "native";
  const noteCounted = state === "user" && hasActiveTaskWaitingNote(current, detailNow);
  const liveNeed = isOpenTask(current)
    ? (live?.need ??
      (live?.questions?.length ? live.questions.map((q) => q.text).join("；") : undefined))
    : undefined;
  const refreshWaitingNote = () =>
    Promise.all(
      ["item", "tasks", "overview", "tree"].map((key) =>
        client.invalidateQueries({ queryKey: ["taskBoard", key] }),
      ),
    );
  const handleClearWaitingNote = async () => {
    if (clearingWaitingNote || !canClearWaitingNote || !recordedWaiting) return;
    setClearingWaitingNote(true);
    try {
      await patchNativeTask(current.uid, { waiting: null });
      await refreshWaitingNote();
      showToast(
        <span className="flex items-center gap-2">
          <span>{t("card.waitingClearedToast")}</span>
          <button
            type="button"
            className="underline"
            onClick={() => {
              void patchNativeTask(current.uid, { waiting: recordedWaiting }).then(
                refreshWaitingNote,
              );
            }}
          >
            {t("actions.undo")}
          </button>
        </span>,
      );
    } catch {
      showToast(t("card.waitingClearFailed"));
    } finally {
      setClearingWaitingNote(false);
    }
  };
  const stateBlock = (
    <TaskStateBlock
      task={current}
      live={liveSessions}
      now={end}
      sessionsById={byId}
      boardMark={boardMark}
    />
  );
  const sessionsBlock = (
    <TaskSessionsBlock
      taskId={id}
      sessions={cardSessions}
      onSelect={onSelect}
      onOpenSession={onOpenSession}
    />
  );
  const relationsBlock = (
    <TaskRelationsBlock
      task={current}
      board={tasks}
      base={relationSides}
      ready={relationContextReady && query.fetchStatus === "idle"}
      sessionsById={baseById}
      onSelect={onSelect}
    />
  );
  const checklistBlock = (current["omnigent.ai:source"] !== "native" || !isOpenTask(current)) && (
    <TaskChecklistBlock
      task={current}
      loading={query.isLoading && !Array.isArray(current["omnigent.ai:history"])}
    />
  );
  const footer = (quote.length > 0 || commits.length > 0) && (
    <footer className="tb-dc-footer">
      {quote.length > 0 && (
        <section>
          <h5>{t("detail.words")}</h5>
          <blockquote>
            {interfaceText("quoteOpen")}
            {quote[0].text.slice(0, 96)}
            {quote[0].text.length > 96 ? "…" : ""}
            {interfaceText("quoteClose")}
            {(quote[0].date || quote.length > 1) && (
              <cite>
                {quote[0].date}
                {quote.length > 1 && (
                  <>
                    {" "}
                    {"· "}
                    {sourceLink ? (
                      <a href={sourceLink} target="_blank" rel="noopener noreferrer">
                        {t("detail.moreQuotes", { count: quote.length - 1 })}
                      </a>
                    ) : (
                      t("detail.moreQuotes", { count: quote.length - 1 })
                    )}
                  </>
                )}
              </cite>
            )}
          </blockquote>
        </section>
      )}
      {commits.length > 0 && (
        <section>
          <h5>{t("detail.recentCommits")}</h5>
          <ul className="tb-dc-commits">
            {commits.slice(0, 3).map((c) => (
              <li key={c.id}>
                <code>{c.sha}</code>
                <span title={c.subject}>{c.subject}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </footer>
  );
  // Continuing in a new session is a standard action on every card.
  const followButton = followSeries && (
    <button
      type="button"
      className={followSeries.followed ? "tb-dc-follow on" : "tb-dc-follow"}
      aria-pressed={followSeries.followed}
      disabled={followSeries.pending}
      onClick={followSeries.onToggle}
    >
      <StarIcon size={14} aria-hidden="true" />
      {t(followSeries.followed ? "detail.followingSeries" : "detail.followSeries")}
    </button>
  );
  const actions = (
    <div className="tb-dc-actions">
      <TaskBoardActions
        actions={taskActions(current["omnigent.ai:actions"])}
        fallbackPrompt={taskTitle(current)}
      />
      {followButton}
      {sourceLink && (
        <a href={sourceLink} target="_blank" rel="noopener noreferrer">
          {t("source.open")}
        </a>
      )}
    </div>
  );
  const fullTaskKey =
    display?.identity?.key?.trim() || current["omnigent.ai:key"]?.trim() || undefined;
  const fullGroupName =
    display?.identity?.groupLabel?.trim() ||
    current["omnigent.ai:group"]?.name?.trim() ||
    undefined;
  const groupDescription = current["omnigent.ai:group"]?.description?.trim() || undefined;
  const showFullIdentity =
    (Boolean(fullTaskKey) && isClippedDisplayWidth(fullTaskKey!)) ||
    (Boolean(fullGroupName) && isClippedDisplayWidth(fullGroupName!)) ||
    Boolean(groupDescription);
  return (
    <section
      className={`tb-dc state-${state}${inSidePanel ? " in-side-panel" : ""}`}
      aria-label={t("detail.title", { title: taskTitle(current) })}
    >
      <header className="tb-dc-header">
        <span className="tb-dc-pill">
          <StateIcon size={14} />
          {t(`detail.state.${state}`)}
        </span>
        <button
          type="button"
          className="tb-dc-title"
          title={taskTitle(current)}
          aria-label={t("detail.closeTitle", { title: taskTitle(current) })}
          aria-expanded={true}
          onClick={onClose}
        >
          {taskTitle(current)}
        </button>
        {fullTaskKey && <code title={fullTaskKey}>{clipDisplayWidth(fullTaskKey)}</code>}
        <span className="tb-dc-group" title={fullGroupName}>
          {display?.identity?.groupBadge && (
            <span
              className="tb-dc-group-badge"
              style={{ background: groupColor ?? "var(--primary)" }}
            >
              {activityName(display.identity.groupBadge) ?? t("g6.other")}
            </span>
          )}
          {fullGroupName ? clipDisplayWidth(fullGroupName) : null}
        </span>
        <button type="button" aria-label={t("detail.close")} onClick={onClose}>
          <XIcon size={15} />
        </button>
      </header>
      {showFullIdentity && (
        <div className="tb-dc-full-identity">
          {fullTaskKey && isClippedDisplayWidth(fullTaskKey) && (
            <span>
              <strong>{t("detail.fullKey")}</strong> <code>{fullTaskKey}</code>
            </span>
          )}
          {fullGroupName && isClippedDisplayWidth(fullGroupName) && (
            <span>
              <strong>{t("detail.fullSeries")}</strong> {fullGroupName}
            </span>
          )}
          {groupDescription && <span className="tb-dc-group-desc">{groupDescription}</span>}
        </div>
      )}
      {!inSidePanel && actions}
      {archived && (
        <p className="tb-dc-archived" role="status">
          {t("hq.archivedDetail", {
            source: resolvedSourceDisplay?.identity?.label ?? current["omnigent.ai:source"],
          })}
        </p>
      )}
      {inSidePanel && (
        <>
          <div className="tb-session-tags tb-dc-tags">
            <Tag
              kind="host"
              text={
                fallbackHost
                  ? hostLabel(
                      {
                        id: hosts.find((host) => host.name === fallbackHost)?.host_id,
                        name: fallbackHost,
                      },
                      hostAliases,
                    )
                  : ""
              }
              title={fallbackHost}
            />
            <Tag
              kind="project"
              text={clipDisplayWidth(
                fullGroupName ??
                  display?.identity?.groupLabel ??
                  current["omnigent.ai:group"]?.name ??
                  "",
              )}
              title={
                fullGroupName ?? display?.identity?.groupLabel ?? current["omnigent.ai:group"]?.name
              }
            />
            <Tag
              kind="kind"
              text={t(
                primary
                  ? primary.session.parentId
                    ? "tag.subAgentSession"
                    : "tag.parentSession"
                  : "tag.externalTask",
              )}
            />
          </div>
          <div className="tb-dc-actions">
            {pending?.session && pending.elicitationId && (
              <BoardRequestLink
                sessionId={pending.session.id}
                elicitationId={pending.elicitationId}
              />
            )}
            {primary &&
              (onOpenSession ? (
                <button type="button" onClick={() => onOpenSession(primary.session.id)}>
                  {t(primaryStopped ? "card.openStoppedSession" : "card.openSession")}
                </button>
              ) : (
                <Link {...boardExitProps()} to={boardSessionLink(primary.session.id)}>
                  {t("sessions.open", { title: primary.session.title })}
                </Link>
              ))}
            <TaskBoardActions
              actions={taskActions(current["omnigent.ai:actions"])}
              fallbackPrompt={taskTitle(current)}
            />
            {followButton}
            {sourceLink && (
              <a href={sourceLink} target="_blank" rel="noopener noreferrer">
                {t("actions.openReport")}
              </a>
            )}
          </div>
          <TaskAttentionBlocks
            task={current}
            sessions={sessions}
            silent={Boolean(
              primary &&
              sessionObservation(primary.session, primary.native ? new Date().toISOString() : asOf)
                .state === "stale",
            )}
          />
        </>
      )}
      <div className="tb-dc-body">
        <div className="tb-dc-main">
          {inSidePanel && <h4>{t("detail.current")}</h4>}
          {(inSidePanel || !selectedSessionId) && (!!now || !need) && (
            <p className={`tb-dc-now ${!now ? "quiet" : ""}`}>
              {now ||
                t(
                  state === "done"
                    ? "detail.closedLead"
                    : state === "running"
                      ? "visual.runningLead"
                      : "detail.quietLead",
                )}
            </p>
          )}
          {tool &&
            toolElapsed !== undefined &&
            toolElapsed >= 0 &&
            (tool.limitSeconds == null || toolElapsed < tool.limitSeconds) && (
              <p
                className="tb-dc-tool"
                title={
                  t("detail.toolLine", {
                    label: tool.label,
                    name: tool.name,
                    elapsed: toolDuration(toolElapsed),
                  }) +
                  (tool.limitSeconds == null
                    ? ""
                    : t("detail.toolLimit", { limit: toolDuration(tool.limitSeconds) }))
                }
              >
                <SquareTerminalIcon size={14} />
                {t("detail.toolLine", {
                  label: tool.label,
                  name: tool.name,
                  elapsed: toolDuration(toolElapsed),
                })}
                {tool.limitSeconds == null
                  ? ""
                  : t("detail.toolLimit", { limit: toolDuration(tool.limitSeconds) })}
              </p>
            )}
          {liveNeed && (
            <div className="tb-dc-need">
              <HandIcon size={16} />
              <TaskBoardFoldText key={liveNeed} value={liveNeed} />
            </div>
          )}
          {recordedWaiting && (
            <div className="tb-dc-need" role="note" aria-label={t("card.recordedWaitingTitle")}>
              <PauseCircleIcon size={16} />
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2 text-xs font-medium">
                  <span>{t("card.recordedWaitingTitle")}</span>
                  {recordedWaiting.since && Number.isFinite(Date.parse(recordedWaiting.since)) && (
                    <span className="text-muted-foreground">
                      {formatAgeChip((end - Date.parse(recordedWaiting.since)) / 1000)}
                    </span>
                  )}
                </div>
                {(recordedWaiting.note || display?.need) && (
                  <TaskBoardFoldText
                    key={recordedWaiting.note ?? display?.need ?? "waiting-note"}
                    value={recordedWaiting.note || display?.need || ""}
                  />
                )}
                {(!hasLiveOrStoppedSession || canClearWaitingNote) && (
                  <div className="space-y-1.5 pt-1 text-xs">
                    {!hasLiveOrStoppedSession && !noteCounted && (
                      <p className="text-muted-foreground">{t("card.waitingNotCounted")}</p>
                    )}
                    <div className="flex flex-wrap items-center gap-2">
                      {!hasLiveOrStoppedSession && (
                        <TaskBoardActions
                          actions={taskActions(current["omnigent.ai:actions"]).slice(0, 1)}
                          fallbackPrompt={recordedWaiting.note || taskTitle(current)}
                          actionLabel={t("card.handleInNewSession")}
                        />
                      )}
                      {canClearWaitingNote && (
                        <button
                          type="button"
                          className="underline text-muted-foreground hover:text-foreground"
                          disabled={clearingWaitingNote}
                          onClick={() => void handleClearWaitingNote()}
                        >
                          {t("card.clearWaitingNote")}
                        </button>
                      )}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}
          {next && (
            <div className="tb-dc-next">
              <em>{t(inSidePanel ? "detail.nextStep" : "detail.next")}</em>
              <div>
                <TaskNextSteps text={next} />
              </div>
            </div>
          )}
          {!inSidePanel && facts}
        </div>
        {!inSidePanel && (
          <div className="tb-dc-side">
            {timeline}
            {relationsBlock}
          </div>
        )}
      </div>
      {stateBlock}
      {inSidePanel && relationsBlock}
      {sessionsBlock}
      {checklistBlock}
      <TaskCardDocumentsBlock
        task={current}
        onOpenDocuments={onOpenDocuments}
        fallback={
          <TaskSourceDetails
            display={display}
            part="files"
            fallbackHost={fallbackHost}
            openSessions={openSessions}
            hosts={hosts}
            aliases={hostAliases}
            hasParent={hasParent}
          />
        }
      />
      {!inSidePanel && <TaskSourceDetails display={display} part="details" hasParent={hasParent} />}
      {inSidePanel ? (
        <TaskBoardFold id={`more:${id}`} className="tb-dc-more" summary={t("detail.more")}>
          {facts}
          {timeline}
          {footer}
          <TaskSourceDetails display={display} part="details" hasParent={hasParent} />
        </TaskBoardFold>
      ) : (
        <>
          <TaskAttentionBlocks
            task={current}
            sessions={sessions}
            silent={Boolean(
              primary &&
              sessionObservation(primary.session, primary.native ? new Date().toISOString() : asOf)
                .state === "stale",
            )}
          />
          {footer}
        </>
      )}
      {query.isError && (
        <div role="status">
          {t("detail.historyFailed")}
          <button type="button" onClick={() => void query.refetch()}>
            {t("board.retry")}
          </button>
        </div>
      )}
    </section>
  );
}
