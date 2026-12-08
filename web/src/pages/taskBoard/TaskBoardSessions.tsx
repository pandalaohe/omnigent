import {
  Fragment,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { clipDisplayWidth } from "./taskBoardWidth";
import {
  ActivityIcon,
  ArrowLeftRightIcon,
  ArrowUpRightIcon,
  BookOpenIcon,
  ChevronDownIcon,
  CircleCheckIcon,
  CodeXmlIcon,
  BugIcon,
  EyeIcon,
  HardDriveDownloadIcon,
  DatabaseBackupIcon,
  DraftingCompassIcon,
  FilePlusIcon,
  FileTextIcon,
  FlagTriangleRightIcon,
  FlaskConicalIcon,
  GitMergeIcon,
  HandIcon,
  HistoryIcon,
  ListChecksIcon,
  LogInIcon,
  LogOutIcon,
  NetworkIcon,
  QuoteIcon,
  RocketIcon,
  SearchIcon,
  SquareTerminalIcon,
} from "lucide-react";
import { boardExitProps } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import { useProjects } from "@/hooks/useConversations";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import { BoardIdentityMark } from "./BoardIdentityMark";
import { TaskBoardDetail, taskTitle } from "./TaskBoardDetail";
import { TaskBoardTaskHover } from "./TaskBoardTaskHover";
import { BoardPager, FixedPane, PinnedPager } from "./BoardPane";
import { useBoardPagination } from "./boardPaging";
import { BoardStateGlyph, hostLabel, Tag } from "./boardTags";
import { sessionReplyTier } from "./boardAttentionData";
import { useBoardPreferences } from "./taskBoardPreferences";
import type { useBoardSidePanel } from "./SidePanel";
import "./taskBoardSessions.css";
import { taskIdentity, type BoardTask } from "./taskBoardData";
import { sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import { useBoardSessionDetails, type BoardSession } from "./taskBoardNative";
import {
  archivedToday,
  boardSessionRows,
  mergeBoardSessionDetail,
  recentSessionFacts,
  sessionGroups,
  type SessionRow,
} from "./taskBoardSessionData";
import type { SourceCache } from "./taskBoardSnapshotData";
import { formatDate, formatNumber, t } from "./taskBoardText";
import { boardDuration } from "./taskBoardPresentation";
import { interfaceText } from "@/lib/interfaceText";
import { TaskScheduleList } from "./TaskScheduleList";

const sessionPaneUnit = 136;
const minRootHeight = 60;

const icons: Record<string, typeof ActivityIcon> = {
  read: BookOpenIcon,
  plan: ListChecksIcon,
  network: NetworkIcon,
  search: SearchIcon,
  design: DraftingCompassIcon,
  code: CodeXmlIcon,
  debug: BugIcon,
  review: EyeIcon,
  report: FileTextIcon,
  test: FlaskConicalIcon,
  test2: FlaskConicalIcon,
  merge: GitMergeIcon,
  ship: RocketIcon,
  install: HardDriveDownloadIcon,
  you: HandIcon,
  you2: HandIcon,
  backup: DatabaseBackupIcon,
  backup2: DatabaseBackupIcon,
};
const eventIcons: Record<string, typeof ActivityIcon> = {
  open: FilePlusIcon,
  start: LogInIcon,
  transfer: ArrowLeftRightIcon,
  stop: LogOutIcon,
  outcome: CircleCheckIcon,
  check: FlaskConicalIcon,
  other: ActivityIcon,
};
const clock = (value: string) =>
  formatDate(Date.parse(value), { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
function duration(seconds?: number) {
  if (seconds == null || !Number.isFinite(seconds)) return t("sessions.unknown");
  return boardDuration(seconds);
}
function SessionCost({ session }: { session: DisplaySession }) {
  const cost = session.cost;
  if (!cost) return null;
  return (
    <span
      className={`tb-session-money ${cost.kind}`}
      title={[t(`sessions.cost.${cost.kind}.hint`), cost.sourceLabel].filter(Boolean).join(" · ")}
    >
      {cost.amount == null
        ? "—"
        : `$${formatNumber(cost.amount, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
      {cost.amount != null && <i>{t(`sessions.cost.${cost.kind}`)}</i>}
    </span>
  );
}
function SessionHover({ session, asOf }: { session: DisplaySession; asOf: string }) {
  const observation = sessionObservation(session, asOf);
  const tool = session.tool,
    liveTool =
      tool &&
      Date.parse(asOf) >= Date.parse(tool.startedAt) &&
      (tool.limitSeconds == null ||
        Date.parse(asOf) - Date.parse(tool.startedAt) < tool.limitSeconds * 1000);
  return (
    <>
      <div className="tb-session-hover-meta">
        <span>
          {[session.agentId || t("sessions.unknown"), session.model].filter(Boolean).join(" · ")}
        </span>
        <span>
          {session.status === "archived"
            ? t("sessions.archiveStamp", {
                time: session.archivedAt
                  ? formatDate(Date.parse(session.archivedAt), {
                      dateStyle: "medium",
                      timeStyle: "short",
                    })
                  : t("sessions.unknown"),
              })
            : `${t(`sessions.state.${observation.state}`)} · ${duration(
                observation.state === "running"
                  ? observation.runningSeconds
                  : observation.idleSeconds,
              )}`}
        </span>
      </div>
      {liveTool && (
        <p>
          <SquareTerminalIcon size={13} />
          {`${tool.label} (${tool.name}) · `}
          {duration((Date.parse(asOf) - Date.parse(tool.startedAt)) / 1000)}
          {tool.limitSeconds != null && ` / ${duration(tool.limitSeconds)}`}
        </p>
      )}
      {session.next && (
        <p>
          <FlagTriangleRightIcon size={13} />
          {session.next}
        </p>
      )}
      {session.context != null && (
        <div className="tb-session-context">
          <span>{t("sessions.context")}</span>
          <i>
            <b
              className={session.context > 0.85 ? "hot" : undefined}
              style={{ width: `${Math.max(0, Math.min(100, session.context * 100))}%` }}
            />
          </i>
          <em>{`${formatNumber(session.context * 100)}%`}</em>
        </div>
      )}
    </>
  );
}
function Steps({
  session,
  onHover,
}: {
  session: DisplaySession;
  onHover: (content: ReactNode) => void;
}) {
  const steps = session.steps ?? [];
  if (!steps.length) return null;
  const current = steps.findIndex((step) => step.state === "current"),
    compact = steps.length > 8;
  const focus = current < 0 ? steps.length - 1 : current;
  const position = (index: number) => (steps.length === 1 ? 0 : (index / (steps.length - 1)) * 100);
  const done = current < 0 ? 100 : position(current);
  return (
    <div
      className={`tb-session-track ${current >= 0 || compact ? "has-current" : ""}`}
      aria-label={t("sessions.steps")}
    >
      <i className="tb-session-track-base" />
      <i className="tb-session-track-done" style={{ width: `${done}%` }} />
      {steps.flatMap((step, index) => {
        if (compact && index !== focus) return [];
        const state = compact ? "current" : step.state,
          Icon = icons[step.kind] ?? BookOpenIcon;
        const tooltip = (
          <>
            <b>{step.label}</b>
            <small>
              {t("sessions.stepPosition", { index: index + 1, count: steps.length })}
              {" · "}
              {t(`sessions.step.${step.state}`)}
            </small>
            {step.state === "current" && <p>{session.now}</p>}
          </>
        );
        return [
          <button
            type="button"
            key={step.id}
            aria-label={t("sessions.stepLabel", {
              label: step.label,
              index: index + 1,
              count: steps.length,
              state: t(`sessions.step.${step.state}`),
            })}
            className={`tb-session-station ${state} ${step.kind.startsWith("you") ? "waiting" : ""}`}
            style={{ left: `${position(index)}%` }}
            onMouseEnter={(event) => {
              event.stopPropagation();
              onHover(tooltip);
            }}
            onFocus={() => onHover(tooltip)}
            onClick={(event) => {
              event.stopPropagation();
              onHover(tooltip);
            }}
          >
            <Icon size={state === "current" ? 15 : 13} />
            {state === "current" && (
              <em>
                {step.label}
                {compact ? ` · ${index + 1}/${steps.length}` : ""}
              </em>
            )}
          </button>,
        ];
      })}
    </div>
  );
}

function SessionLine({
  row,
  kind,
  expanded,
  onToggle,
  open,
  onOpen,
  asOf,
  onHover,
  onHoverOff,
  onPointer,
  depth,
  host,
  fullHost,
  replyTier,
}: {
  row: SessionRow;
  kind: "root" | "child" | "archived";
  expanded?: boolean;
  onToggle?: () => void;
  open: boolean;
  onOpen: (element: HTMLElement) => void;
  asOf: string;
  onHover: (content: ReactNode) => void;
  onHoverOff: () => void;
  onPointer: (x: number, y: number) => void;
  depth: number;
  host: string;
  fullHost?: string;
  replyTier?: ReturnType<typeof sessionReplyTier>;
}) {
  const { session, task, native } = row,
    observation = sessionObservation(session, asOf);
  const tool = session.tool,
    toolLive =
      tool &&
      observation.state === "running" &&
      Date.parse(asOf) >= Date.parse(tool.startedAt) &&
      (tool.limitSeconds == null ||
        Date.parse(asOf) - Date.parse(tool.startedAt) < tool.limitSeconds * 1000);
  const tag =
    observation.state === "waiting"
      ? t("session.waiting")
      : observation.state === "stale"
        ? t("sessions.staleFor", { duration: duration(observation.idleSeconds) })
        : toolLive
          ? t("sessions.toolFor", { duration: duration(observation.runningSeconds) })
          : "";
  const hoverContent = <SessionHover session={session} asOf={asOf} />;
  const tierLabel = replyTier && t(`legend.task.${replyTier}`);
  const state =
    kind === "archived"
      ? "archived"
      : native?.runner_online === false
        ? "disconnected"
        : observation.state === "waiting"
          ? "waiting"
          : session.status === "running"
            ? "running"
            : "idle";
  return (
    <div
      className={`tb-session-line ${kind} state-${observation.state} ${open ? "is-open" : ""}`}
      style={{ "--session-color": row.color, "--tb-session-depth": depth } as CSSProperties}
      role="button"
      tabIndex={0}
      aria-expanded={open}
      aria-label={t("sessions.details", { title: session.label })}
      aria-description={tierLabel}
      data-session-id={session.id}
      onClick={(event) => onOpen(event.currentTarget)}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (["Enter", " "].includes(event.key)) {
          event.preventDefault();
          onOpen(event.currentTarget);
        }
        if (event.key === "Escape") {
          onHoverOff();
          if (open) {
            event.preventDefault();
            onOpen(event.currentTarget);
          }
        }
      }}
      onMouseMove={(event) => onPointer(event.clientX, event.clientY)}
      onMouseEnter={(event) => {
        onPointer(event.clientX, event.clientY);
        onHover(hoverContent);
      }}
      onMouseLeave={onHoverOff}
      onFocus={(event) => {
        if (event.target !== event.currentTarget) return;
        const rect = event.currentTarget.getBoundingClientRect();
        onPointer(rect.left, rect.bottom);
        onHover(hoverContent);
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) onHoverOff();
      }}
    >
      <div className="tb-session-who">
        {kind === "root" && onToggle && (
          <button
            type="button"
            className="tb-session-fold"
            aria-expanded={expanded}
            aria-label={t(expanded ? "sessions.collapse" : "sessions.expand", {
              title: session.label,
            })}
            onClick={(event) => {
              event.stopPropagation();
              onToggle();
            }}
          >
            <ChevronDownIcon
              size={15}
              style={{ transform: expanded ? undefined : "rotate(-90deg)" }}
            />
          </button>
        )}
        <BoardIdentityMark
          id={session.agentId}
          product={session.agentId}
          label={session.agentId || session.label}
          neutral
          size={kind === "root" ? 34 : kind === "archived" ? 26 : 30}
        />
      </div>
      <div className="tb-session-title">
        <b>{session.label}</b>
        <small>
          <span title={t(`legend.session.${state}`)}>
            <BoardStateGlyph kind="session" state={state} />
          </span>
          {kind !== "archived" && task && (
            <i
              className={`tb-session-bullet ${(task["omnigent.ai:sourceDisplay"]?.identity?.groupBadge?.length ?? 0) > 1 ? "code" : ""}`}
              style={{ background: row.color }}
            >
              {task["omnigent.ai:sourceDisplay"]?.identity?.groupBadge ||
                task["omnigent.ai:group"]?.name?.slice(0, 1) ||
                "·"}
            </i>
          )}
          <span>
            {[
              (() => {
                const rawKey =
                  task?.["omnigent.ai:sourceDisplay"]?.identity?.key ?? task?.["omnigent.ai:key"];
                return rawKey ? clipDisplayWidth(rawKey) : undefined;
              })(),
              kind === "archived" && session.archivedAt
                ? t("sessions.archivedAt", { time: clock(session.archivedAt) })
                : undefined,
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
          <Tag kind="host" text={host} title={fullHost} />
          {replyTier && (
            <u className={replyTier === "needsReply" ? "waiting" : undefined}>
              <BoardStateGlyph kind="task" state={replyTier} /> {tierLabel}
            </u>
          )}
          {tag && kind !== "archived" && <u className={observation.state}>{tag}</u>}
        </small>
      </div>
      {kind !== "archived" && (
        <div className="tb-session-steps">
          <Steps session={session} onHover={onHover} />
        </div>
      )}
      <div className="tb-session-now">
        {kind === "archived"
          ? session.last
          : session.need && observation.state === "waiting"
            ? session.need
            : session.questions?.length
              ? t("sessions.questions", { count: session.questions.length })
              : session.now}
      </div>
      <div className="tb-session-cost">
        <SessionCost session={session} />
      </div>
      <div className="tb-session-go">
        {native && (
          <Link
            {...boardExitProps()}
            to={`/c/${encodeURIComponent(session.id)}`}
            aria-label={t("sessions.open", { title: session.label })}
            onClick={(event) => event.stopPropagation()}
          >
            <ArrowUpRightIcon size={14} />
          </Link>
        )}
      </div>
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
  const details = useBoardSessionDetails(
    sessions.some((session) => session.id === sessionId) ? [sessionId] : [],
  );
  const live = details[0]?.data;
  const hydrated = live
    ? sessions.map((session) =>
        session.id === live.id ? mergeBoardSessionDetail(session, live) : session,
      )
    : sessions;
  const row = boardSessionRows(tasks, hydrated, sourceCaches).find(
    ({ session }) => session.id === sessionId,
  );
  if (!row) return <p>{t("sidePanel.missing")}</p>;
  if (row.task) {
    return (
      <>
        <TaskBoardDetail
          inSidePanel
          task={row.task}
          selectedSessionId={sessionId}
          tasks={tasks}
          sessions={hydrated}
          sourceCache={sourceCaches?.[row.task["omnigent.ai:source"]]}
          onSelect={(task) => sidePanel.open(taskIdentity(task))}
          onClose={sidePanel.close}
        />
        <TaskScheduleList sessionId={sessionId} />
      </>
    );
  }
  return (
    <section
      className="tb-session-detail"
      aria-label={t("sessions.details", { title: row.session.label })}
    >
      <h3>{row.session.title}</h3>
      <SessionHover session={row.session} asOf={row.asOf ?? new Date().toISOString()} />
      <SessionCost session={row.session} />
      <p>{t("sessions.noTask")}</p>
      {row.native && (
        <Link {...boardExitProps()} to={`/c/${encodeURIComponent(sessionId)}`}>
          {t("sessions.open", { title: row.session.label })}
        </Link>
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
  onView,
}: {
  sessions: BoardSession[];
  tasks: BoardTask[];
  replyTier?: boolean;
  sourceCaches?: Record<string, SourceCache>;
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  onView: (view: "log" | "today") => void;
}) {
  const [closed, setClosed] = useState<string[]>([]);
  const [opened, setOpened] = useState<string[]>([]);
  const [childPages, setChildPages] = useState<Record<string, number>>({});
  const [archiveOpen, setArchiveOpen] = useState(false),
    [archivePage, setArchivePage] = useState(0);
  const [hover, setHover] = useState<ReactNode>(null),
    [pointer, setPointer] = useState({ x: 0, y: 0 });
  const [hoverEvent, setHoverEvent] = useState<string | null>(null);
  const focusedPreview = useRef<HTMLButtonElement>(null);
  const previewHasFocus = () => document.activeElement === focusedPreview.current;
  const tooltipId = useId();
  const tooltip = useRef<HTMLDivElement>(null);
  const [hoverSize, setHoverSize] = useState({ width: 330, height: 180 });
  useLayoutEffect(() => {
    if (!hover || !tooltip.current) return;
    const { width, height } = tooltip.current.getBoundingClientRect();
    setHoverSize((old) => (old.width === width && old.height === height ? old : { width, height }));
  }, [hover]);
  const client = useQueryClient();
  const hosts = client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? [];
  const { data: projects } = useProjects({
    enabled: sessions.some((session) => !!session.project_id),
  });
  const [{ maxUnits, hostAliases }] = useBoardPreferences();
  const now = Date.now(),
    asOf = new Date(now).toISOString();
  // The list owns reply_state. A turn can clear it without advancing updated_at.
  const replyTiers = replyTier
    ? new Map(sessions.map((session) => [session.id, sessionReplyTier(session)] as const))
    : undefined;
  const hydrated = sessions.map((session) => {
    const detail = client.getQueryData<BoardSession>(["taskBoard", "session", session.id]);
    return mergeBoardSessionDetail(session, detail);
  });
  const rows = boardSessionRows(tasks, hydrated, sourceCaches);
  const groups = sessionGroups(rows, asOf);
  const projectSections = new Map<string, typeof groups>();
  for (const group of groups) {
    const projectId = group.root.native?.project_id ?? "";
    const current = projectSections.get(projectId);
    if (current) current.push(group);
    else projectSections.set(projectId, [group]);
  }
  const projectNames = new Map(
    (Array.isArray(projects) ? projects : []).map(({ id, name }) => [id, name]),
  );
  const [groupHeights, setGroupHeights] = useState<Record<string, number>>({});
  const [paneHeight, setPaneHeight] = useState(0);
  const tree = useRef<HTMLDivElement>(null);
  const frozen =
    sidePanel.item !== null ||
    opened.some((id) => groups.some(({ root }) => root.session.id === id));
  const { pages, page, setPage } = useBoardPagination(
    [...projectSections.values()].flat(),
    ({ root }) => root.session.id,
    ({ root }) => groupHeights[root.session.id] ?? minRootHeight,
    { maxUnits: paneHeight || maxUnits * sessionPaneUnit, filterKey: "sessions", frozen },
  );
  const groupsOnPage = pages[page] ?? [];
  const visibleGroups = JSON.stringify(groupsOnPage.map(({ root }) => root.session.id));
  useLayoutEffect(() => {
    const pane = tree.current?.querySelector<HTMLElement>(".tb-fixed-pane-body");
    if (!pane) return;
    const elements = Array.from(pane.querySelectorAll<HTMLElement>("[data-session-group]"));
    const measure = () => {
      if (pane.clientHeight > 0) setPaneHeight(pane.clientHeight);
      const projectGap =
        parseFloat(getComputedStyle(pane).getPropertyValue("--tb-session-project-gap")) || 0;
      const heights: Record<string, number> = {};
      for (const group of elements) {
        const children = group.querySelector<HTMLElement>(":scope > .tb-session-children");
        const heading = group.parentElement?.querySelector<HTMLElement>(":scope > h3");
        const style = getComputedStyle(group);
        const headingStyle = heading && getComputedStyle(heading);
        // A group may be first in its project on the next page.
        const chrome =
          (heading?.getBoundingClientRect().height ?? 0) +
          (parseFloat(headingStyle?.marginBottom ?? "") || 0) +
          projectGap;
        const collapsed =
          group.getBoundingClientRect().height - (children?.getBoundingClientRect().height ?? 0);
        if (collapsed > 0)
          heights[group.dataset.sessionGroup!] = Math.ceil(
            collapsed + chrome + (parseFloat(style.marginBottom) || 0),
          );
      }
      setGroupHeights((previous) =>
        Object.entries(heights).some(([id, height]) => previous[id] !== height)
          ? { ...previous, ...heights }
          : previous,
      );
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(pane);
    for (const group of elements) observer.observe(group);
    for (const heading of pane.querySelectorAll(".tb-session-project > h3"))
      observer.observe(heading);
    return () => observer.disconnect();
  }, [maxUnits, visibleGroups]);
  const childPage = (group: (typeof groups)[number]) =>
    Math.min(
      childPages[group.root.session.id] ?? 0,
      Math.max(0, Math.ceil(group.children.length / 8) - 1),
    );
  const archived = archivedToday(rows, now),
    lastArchive = Math.max(0, Math.ceil(archived.length / 10) - 1),
    archiveCurrent = Math.min(archivePage, lastArchive);
  const visibleIds = groupsOnPage
    .flatMap((group) => [
      group.root,
      ...(closed.includes(group.root.session.id)
        ? []
        : group.children
            .slice(childPage(group) * 8, childPage(group) * 8 + 8)
            .map((child) => child.row)),
    ])
    .concat(archiveOpen ? archived.slice(archiveCurrent * 10, archiveCurrent * 10 + 10) : [])
    .flatMap((row) => (row.native ? [row.session.id] : []));
  // Keep cached observations subscribed when a transition moves a row off-page.
  const details = useBoardSessionDetails(
    sessions.map((session) => session.id),
    visibleIds,
  );
  const renderRow = (
    row: SessionRow,
    kind: "root" | "child" | "archived",
    depth = 0,
    childrenCount = 0,
  ) => {
    const id = row.session.id;
    const item = sessionPanelId(id);
    const open = sidePanel.item === item;
    const hostId = row.native?.host_id ?? undefined;
    const fullHost =
      hosts.find((host) => host.host_id === hostId)?.name ?? row.session.host ?? hostId;
    return (
      <SessionLine
        key={id}
        row={row}
        kind={kind}
        depth={depth}
        host={hostLabel({ id: hostId, name: fullHost }, hostAliases)}
        fullHost={fullHost}
        replyTier={kind === "root" ? replyTiers?.get(id) : undefined}
        expanded={!closed.includes(id)}
        onToggle={
          kind === "root" && childrenCount
            ? () => {
                const wasClosed = closed.includes(id);
                setClosed((value) =>
                  wasClosed ? value.filter((key) => key !== id) : [...value, id],
                );
                setOpened((value) =>
                  wasClosed ? [...value, id] : value.filter((key) => key !== id),
                );
              }
            : undefined
        }
        open={open}
        onOpen={(element) => {
          if (open) sidePanel.close();
          else sidePanel.open(item, element);
          setHover(null);
        }}
        asOf={row.asOf ?? asOf}
        onHover={(content) => {
          if (previewHasFocus()) return;
          setHoverEvent(null);
          setHover(content);
        }}
        onHoverOff={() => {
          if (!previewHasFocus()) setHover(null);
        }}
        onPointer={(x, y) => {
          if (!previewHasFocus()) setPointer({ x, y });
        }}
      />
    );
  };
  const renderGroup = (group: (typeof groups)[number]) => (
    <div
      className="tb-session-group"
      key={group.root.session.id}
      data-session-group={group.root.session.id}
    >
      {renderRow(group.root, "root", 0, group.children.length)}
      {!closed.includes(group.root.session.id) && group.children.length > 0 && (
        <div className="tb-session-children">
          {group.children
            .slice(childPage(group) * 8, childPage(group) * 8 + 8)
            .map(({ row, depth }) =>
              renderRow(row, row.session.status === "archived" ? "archived" : "child", depth),
            )}
          <BoardPager
            page={childPage(group)}
            pages={Math.ceil(group.children.length / 8)}
            onChange={(value) => setChildPages({ ...childPages, [group.root.session.id]: value })}
          />
        </div>
      )}
      {group.root.native && (
        <Link {...boardExitProps()} to="/settings/archived" className="tb-session-older">
          {t("sessions.olderArchived")}
        </Link>
      )}
    </div>
  );
  const pageGroups = new Map<string, typeof groups>();
  for (const group of groupsOnPage) {
    const projectId = group.root.native?.project_id ?? "";
    const project = pageGroups.get(projectId);
    if (project) project.push(group);
    else pageGroups.set(projectId, [group]);
  }
  const recent = recentSessionFacts(tasks);
  return (
    <section className="tb-sessions" aria-label={t("view.sessions")}>
      {!rows.some((row) => row.session.status !== "archived") && (
        <p className="tb-empty">{t("sessions.empty")}</p>
      )}
      {groups.length > 0 && (
        <div
          ref={tree}
          className="tb-session-tree"
          style={
            {
              "--tb-session-unit": `${sessionPaneUnit}px`,
              "--tb-root-min-height": `${minRootHeight}px`,
            } as CSSProperties
          }
        >
          <FixedPane
            units={maxUnits}
            label={t("sessions.projectTree")}
            pager={
              <PinnedPager
                page={page}
                pages={pages.length}
                onChange={(index) => {
                  sidePanel.dismissUnpinned();
                  setPage(index);
                  setHover(null);
                }}
              />
            }
          >
            {[...pageGroups].map(([projectId, projectGroups]) => (
              <section key={projectId} className="tb-session-project">
                <h3>{projectNames.get(projectId) ?? t("tag.noProject")}</h3>
                {projectGroups.map(renderGroup)}
              </section>
            ))}
          </FixedPane>
        </div>
      )}
      <button
        type="button"
        className="tb-session-archive"
        aria-expanded={archiveOpen}
        onClick={() => setArchiveOpen(!archiveOpen)}
      >
        <ChevronDownIcon
          size={15}
          style={{ transform: archiveOpen ? undefined : "rotate(-90deg)" }}
        />
        {t("sessions.archivedToday", { count: archived.length })}
      </button>
      {archiveOpen && (
        <div className="tb-session-archived">
          {archived
            .slice(archiveCurrent * 10, archiveCurrent * 10 + 10)
            .map((row) => renderRow(row, "archived"))}
          <BoardPager page={archiveCurrent} pages={lastArchive + 1} onChange={setArchivePage} />
        </div>
      )}
      {details.some((detail) => detail.isError) && (
        <p role="status">{t("sessions.detailsFailed")}</p>
      )}
      <div className="tb-session-recent">
        <section>
          <h4>
            <HistoryIcon size={14} />
            {t("sessions.recent")}
            <button type="button" onClick={() => onView("log")}>
              {t("sessions.allLog")}
            </button>
          </h4>
          {recent.events.map(({ event, task }) => {
            const Icon = eventIcons[event.kind] ?? ActivityIcon;
            const eventKey = JSON.stringify([taskIdentity(task), event.id]);
            const taskHover = <TaskBoardTaskHover task={task} tasks={tasks} />;
            const check =
              event.kind === "check"
                ? task["omnigent.ai:sourceDisplay"]?.checks?.find(
                    (item) => item.id === event.checkId,
                  )
                : undefined;
            return (
              <Fragment key={eventKey}>
                <button
                  type="button"
                  className="tb-recent-event"
                  aria-describedby={hover && hoverEvent === eventKey ? tooltipId : undefined}
                  onMouseEnter={(pointerEvent) => {
                    if (previewHasFocus()) return;
                    setHoverEvent(eventKey);
                    setPointer({ x: pointerEvent.clientX, y: pointerEvent.clientY });
                    setHover(taskHover);
                  }}
                  onMouseMove={(pointerEvent) => {
                    if (!previewHasFocus()) {
                      setPointer({ x: pointerEvent.clientX, y: pointerEvent.clientY });
                    }
                  }}
                  onMouseLeave={() => {
                    if (!previewHasFocus()) setHover(null);
                  }}
                  onFocus={(focusEvent) => {
                    focusedPreview.current = focusEvent.currentTarget;
                    setHoverEvent(eventKey);
                    const rect = focusEvent.currentTarget.getBoundingClientRect();
                    setPointer({ x: rect.left, y: rect.top });
                    setHover(taskHover);
                  }}
                  onBlur={(focusEvent) => {
                    if (focusedPreview.current === focusEvent.currentTarget) {
                      focusedPreview.current = null;
                      setHover(null);
                    }
                  }}
                  onKeyDown={(keyEvent) => {
                    if (keyEvent.key === "Escape") setHover(null);
                  }}
                  onClick={(click) => {
                    setHover(null);
                    sidePanel.open(taskIdentity(task), click.currentTarget);
                  }}
                >
                  <time dateTime={event.at}>{clock(event.at)}</time>
                  <BoardIdentityMark
                    id={event.agentId ?? event.host ?? ""}
                    product={event.agentId}
                    label={event.agentId ?? event.host ?? "?"}
                    neutral
                    size={24}
                  />
                  <i className={`tb-recent-kind ${event.kind} ${check?.verdict ?? ""}`}>
                    <Icon size={12} />
                  </i>
                  <span>
                    <b>{task["omnigent.ai:sourceDisplay"]?.identity?.label || taskTitle(task)}</b>{" "}
                    <small className={check?.verdict}>
                      {check
                        ? `${check.host} ${t(`sessions.check.${check.verdict}`)}`
                        : event.kind === "check"
                          ? event.label || t("sessions.check.unknown")
                          : event.label || t(`sessions.event.${event.kind}`)}
                    </small>
                  </span>
                  <em>
                    {check
                      ? t("sessions.checkCount", { count: check.count })
                      : event.workSeconds
                        ? duration(event.workSeconds)
                        : ""}
                  </em>
                </button>
              </Fragment>
            );
          })}
        </section>
        <section>
          <h4>
            <QuoteIcon size={14} />
            {t("sessions.decisions")}
            <button type="button" onClick={() => onView("today")}>
              {t("sessions.seeToday")}
            </button>
          </h4>
          {recent.quotes.map(({ quote, task }) => (
            <Fragment key={JSON.stringify([taskIdentity(task), quote.id])}>
              <button
                type="button"
                className="tb-recent-quote"
                onClick={(event) => sidePanel.open(taskIdentity(task), event.currentTarget)}
                title={quote.date || quote.at}
              >
                <blockquote>
                  {interfaceText("quoteOpen")}
                  {quote.text.slice(0, 58)}
                  {quote.text.length > 58 ? "…" : ""}
                  {interfaceText("quoteClose")}
                  <cite>
                    {task["omnigent.ai:sourceDisplay"]?.identity?.label || taskTitle(task)}
                    {" · "}
                    {clipDisplayWidth(
                      task["omnigent.ai:sourceDisplay"]?.identity?.key ||
                        task["omnigent.ai:key"] ||
                        task.uid,
                    )}
                  </cite>
                </blockquote>
              </button>
            </Fragment>
          ))}
        </section>
      </div>
      {hover && (
        <div
          className="tb-session-hover"
          id={tooltipId}
          ref={tooltip}
          role="tooltip"
          style={{
            left:
              pointer.x + 18 + hoverSize.width > window.innerWidth - 10
                ? Math.max(10, pointer.x - hoverSize.width - 18)
                : pointer.x + 18,
            top: Math.max(10, Math.min(pointer.y + 14, window.innerHeight - hoverSize.height - 10)),
          }}
        >
          {hover}
        </div>
      )}
    </section>
  );
}
