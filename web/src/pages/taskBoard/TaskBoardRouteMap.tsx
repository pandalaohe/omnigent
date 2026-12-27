import { Segmented } from "@/components/ui/segmented";
import { boardSourceColors } from "./taskBoardVisual";
import {
  Fragment,
  createContext,
  useContext,
  useCallback,
  useEffect,
  useLayoutEffect,
  useId,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  RotateCcwIcon,
  ChevronDownIcon,
  ChevronsDownUpIcon,
  ChevronsUpDownIcon,
  ClockIcon,
  CircleHelpIcon,
  MinusIcon,
  PlusIcon,
  RouteIcon,
  XIcon,
  HandIcon,
  CircleCheckIcon,
  CircleXIcon,
  CircleDotIcon,
  BanIcon,
  PackageCheckIcon,
  ActivityIcon,
  PinIcon,
  Rows3Icon,
  Rows4Icon,
} from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Link } from "@/lib/routing";
import {
  isOpenTask,
  readTaskBoard,
  type BoardData,
  taskIdentity,
  type BoardTask,
  type TaskSource,
} from "./taskBoardData";
import type { BoardSchedule, BoardSession } from "./taskBoardNative";
import type { SourceCache } from "./taskBoardSnapshotData";
import {
  DAY,
  HOUR,
  MIN_SPAN,
  detailLevel,
  taskLocalTime,
  type TimeWindow,
} from "./taskBoardRouteData";
import {
  clampMapWindow,
  mapDensity,
  mapOverview,
  mapGroups,
  mapHubs,
  routeNodeRadius,
  mapRelations,
  mapScene,
  routeAttention,
  routeActivityMoment,
  routeClosureMoment,
  routeMoment,
  routeQueued,
  routeState,
  stepMapWindow,
  mapAxisTicks,
  routeLabelLines,
  placeMapLabels,
  routeEntries,
  type MapRelation,
  type MapNode,
  type MapLane,
  type MapEdge,
} from "./taskBoardRouteModel";
import { taskTitle } from "./TaskBoardDetail";
import { TaskBoardTaskHover } from "./TaskBoardTaskHover";
import { TaskBoardRouteFocus } from "./TaskBoardRouteFocus";
import { TaskBoardRoutePins } from "./TaskBoardRoutePins";
import { useRouteViewSettings, useStableList, type RoutePins } from "./taskBoardRouteView";
import { BoardPager } from "./BoardPane";
import { useBoardPreferences, useBoardCadence } from "./taskBoardPreferences";
import { useBoardSchedule } from "./taskBoardNative";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useBoardReadScope } from "./taskBoardRead";
import { taskScopeGroupId, taskScopeProjectKey } from "./taskBoardTreeModel";
import type { TimelineTarget } from "./TaskBoardTimeline";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { BoardIdentityMark } from "./BoardIdentityMark";
import { formatDate, formatNumber, t } from "./taskBoardText";
import { activityName, boardMoment } from "./taskBoardPresentation";
import { createPortal } from "react-dom";
import type { useBoardSidePanel } from "./SidePanel";
import "./taskBoardRouteMap.css";

interface MapProps {
  project: string | null;
  series: string | null;
  now: number;
  projects: ReadonlyMap<string, string | null>;
  sessions: BoardSession[];
  hiddenSources: string[];
  onSelectTask: (target: TimelineTarget) => void;
}

function useRouteTasks() {
  const scope = useBoardReadScope();
  const cadence = useBoardCadence();
  const client = useQueryClient();
  const queryKey = ["taskBoard", "routeTasks", scope];
  return useQuery({
    queryKey,
    queryFn: () => readTaskBoard(client.getQueryData<BoardData>(queryKey)),
    staleTime: 30_000,
    refetchInterval: cadence,
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export function TaskBoardRouteMap({
  project,
  series,
  now,
  projects,
  sessions,
  hiddenSources,
  onSelectTask,
}: MapProps) {
  const query = useRouteTasks();
  const schedule = useBoardSchedule();
  const [preferences] = useBoardPreferences();
  const [mode, setMode] = useState<"order" | "time">("time");
  const [focus, setFocus] = useState<string[]>([]);
  const tasks = useMemo(
    () =>
      (query.data?.tasks ?? []).filter(
        (task) =>
          (project === null || taskScopeProjectKey(task) === project) &&
          (series === null || taskScopeGroupId(task) === series) &&
          !hiddenSources.includes(task["omnigent.ai:source"]),
      ),
    [query.data, project, series, hiddenSources],
  );
  const incomplete = Object.keys(query.data?.sourceStates ?? {}).length > 0;
  const scoped = project !== null || series !== null;
  const sources = useMemo(
    () => (query.data?.sources ?? []).filter((s) => !hiddenSources.includes(s.id)),
    [query.data, hiddenSources],
  );
  const aliases = useMemo(
    () =>
      Object.fromEntries(
        sources.map((source) => [
          source.id,
          preferences.aliases[source.id] ||
            source.name ||
            projects.get("src:" + source.id) ||
            source.id,
        ]),
      ),
    [sources, preferences.aliases, projects],
  );
  return (
    <div className="tb-route-map" role="region" aria-label={t("routes.map")}>
      {(query.isError || incomplete) && (
        <div role="alert">
          {t(query.isError ? "board.loadFailed" : "board.sourceUpdating")}{" "}
          <button type="button" onClick={() => void query.refetch()}>
            {t("board.retry")}
          </button>
        </div>
      )}
      {query.isPending ? (
        <div role="status">{t("board.loading")}</div>
      ) : query.data && (!incomplete || tasks.length > 0) ? (
        <RouteMap
          projectNames={projects}
          allTasks={query.data.tasks}
          tasks={tasks}
          sources={sources}
          aliases={aliases}
          scheduled={scoped ? [] : (schedule.data?.scheduled_tasks ?? [])}
          sourceCaches={scoped ? undefined : query.data.sourceCaches}
          now={now}
          sessions={sessions}
          mode={mode}
          onMode={setMode}
          focus={focus}
          onFocus={setFocus}
          boardHours={preferences.boardHours}
          lodStation={preferences.lodStation}
          lodPhase={preferences.lodPhase}
          onSelect={(task) => onSelectTask({ source: task["omnigent.ai:source"], uid: task.uid })}
        />
      ) : null}
    </div>
  );
}

const emptyCaches: Record<string, SourceCache> = {};

interface OpenPanel {
  lane: string;
  tasks: BoardTask[];
}
/** Hover keeps identities only; each render resolves them against the current scene. */
interface Hover {
  node?: string;
  edge?: string;
  x: number;
  y: number;
}
const nodeKey = (node: MapNode) => (node.tasks.length ? taskIdentity(node.tasks[0]) : node.id);
const currentNode = (nodes: MapNode[], key?: string) =>
  key === undefined
    ? undefined
    : nodes.find((node) =>
        node.tasks.length ? node.tasks.some((task) => taskIdentity(task) === key) : node.id === key,
      );
const currentEdge = (edges: MapEdge[], relation?: string) =>
  relation === undefined
    ? undefined
    : edges.find((edge) => edge.relations.some((item) => item.id === relation));
const currentHub = (nodes: MapNode[], hub: string | null) =>
  hub !== null &&
  nodes.some((node) => node.hub && node.tasks.some((task) => taskIdentity(task) === hub));
const badgeStyle = (color: string) => ({ "--rt-color": color }) as CSSProperties;
const dayKey = (time: number) => {
  const date = new Date(time);
  return `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
};
const stateName = (state: string) =>
  t(
    state === "stopped" || state === "scheduled"
      ? `detail.state.${state}`
      : `sessions.taskState.${state}`,
  );
type StateOf = (task: BoardTask) => ReturnType<typeof routeState>;
const nodeLabel = (node: MapNode) =>
  node.tasks.length > 1
    ? t(
        node.timeCluster
          ? "routes.stops"
          : node.queued
            ? "routes.queuedCount"
            : "routes.earlierCount",
        { count: node.tasks.length },
      )
    : (node.tasks[0]["omnigent.ai:sourceDisplay"]?.identity?.label ?? taskTitle(node.tasks[0]));
function Station({
  stateOf,
  tasks,
  extent = 0,
  time = false,
}: {
  tasks: BoardTask[];
  stateOf: StateOf;
  extent?: number;
  time?: boolean;
}) {
  if (tasks.length > 1)
    return (
      <span
        style={{ width: extent + 29 }}
        className={`rt-capsule${tasks.every(routeQueued) ? " queued" : time && tasks.some((task) => stateOf(task) === "failed") ? " hot" : ""}`}
      >
        {formatNumber(tasks.length)}
      </span>
    );
  const task = tasks[0],
    state = stateOf(task),
    session = task["omnigent.ai:sourceDisplay"]?.sessions?.find(
      (item) => item.status === "running",
    );
  return (
    <span className={`rt-symbol rt-${state}`}>
      {state === "running" && session ? (
        <RouteAgentMark
          id={session.agentId}
          label={session.agentId}
          product={session.agentId}
          size={22}
        />
      ) : state === "failed" ? (
        <XIcon size={13} />
      ) : null}
    </span>
  );
}
const taskKey = (task: BoardTask) =>
  task["omnigent.ai:sourceDisplay"]?.identity?.key || task["omnigent.ai:key"] || taskTitle(task);
const endpointName = (task: BoardTask) =>
  [...new Set([taskKey(task), taskTitle(task)])].join(" · ");
function RouteAgentMark(props: Parameters<typeof BoardIdentityMark>[0]) {
  return props.product === "claude" ? (
    <span className="tb-identity-mark tb-brand-claude" aria-hidden="true">
      <svg viewBox="0 0 24 24" width={props.size} height={props.size}>
        <path
          fill="currentColor"
          fillRule="evenodd"
          clipRule="evenodd"
          d="M20.998 10.949H24v3.102h-3v3.028h-1.487V20H18v-2.921h-1.487V20H15v-2.921H9V20H7.488v-2.921H6V20H4.487v-2.921H3V14.05H0V10.95h3V5h17.998v5.949zM6 10.949h1.488V8.102H6v2.847zm10.51 0H18V8.102h-1.49v2.847z"
        />
      </svg>
    </span>
  ) : (
    <BoardIdentityMark {...props} />
  );
}
function PhoneStation({ task, stateOf }: { task: BoardTask; stateOf: StateOf }) {
  const state = stateOf(task),
    Icon = {
      running: ActivityIcon,
      user: HandIcon,
      done: CircleCheckIcon,
      failed: CircleXIcon,
      ready: PackageCheckIcon,
      held: CircleDotIcon,
      queued: ClockIcon,
      blocked: BanIcon,
      stopped: CircleXIcon,
      scheduled: ClockIcon,
      shelved: CircleDotIcon,
    }[state],
    session = task["omnigent.ai:sourceDisplay"]?.sessions?.find(
      (item) => item.status === "running",
    );
  return (
    <i className={`rt-phone-icon state-${state}`}>
      {state === "running" && session ? (
        <RouteAgentMark
          id={session.agentId}
          label={session.agentId}
          product={session.agentId}
          size={16}
        />
      ) : (
        <Icon size={14} />
      )}
    </i>
  );
}
const measureLabel = (() => {
  let context: CanvasRenderingContext2D | null = null;
  const measured = new Map<string, number>();
  return (text: string, size: number, weight: number) => {
    const font = 'ui-sans-serif,system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif',
      key = font + size + weight + text;
    if (measured.has(key)) return measured.get(key)!;
    if (typeof document !== "undefined" && !navigator.userAgent.includes("jsdom"))
      context ??= document.createElement("canvas").getContext("2d");
    if (context) context.font = `${weight} ${size}px ${font}`;
    const width = context
      ? context.measureText(text).width
      : [...text].reduce((n, char) => n + size * (char.charCodeAt(0) > 127 ? 1 : 0.56), 0);
    measured.set(key, width);
    return width;
  };
})();
const maxFlows = 12;
const timeWindow = (now: number) => ({ from: now - DAY, to: now + 12 * HOUR });
function zoomWindow(view: TimeWindow, direction: number, oldest: number, now: number) {
  const hours = (view.to - view.from) / HOUR;
  if (view.from <= now && view.to >= now && direction < 0 && hours > 12 && hours <= 36)
    return { from: now - 6 * HOUR, to: now + 6 * HOUR };
  if (
    view.from <= now &&
    view.to >= now &&
    ((direction > 0 && hours < 36) || (direction < 0 && hours > 36 && hours <= 48))
  )
    return timeWindow(now);
  return stepMapWindow(view, direction, oldest, now);
}
/** Pause looping motion while the tab is hidden. */
function usePageHidden() {
  const [hidden, setHidden] = useState(() => typeof document !== "undefined" && document.hidden);
  useEffect(() => {
    const update = () => setHidden(document.hidden);
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  return hidden;
}
const noMarks = { changed: new Set<string>(), added: new Set<string>() };
/** Cards whose state changed or that appeared since the previous refresh, marked for a moment. */
function useStateMarks(tasks: BoardTask[], stateOf: StateOf) {
  const [marks, setMarks] = useState(noMarks),
    seen = useRef<Map<string, string> | null>(null);
  useEffect(() => {
    const before = seen.current,
      next = new Map(tasks.map((task) => [taskIdentity(task), stateOf(task)]));
    seen.current = next;
    if (!before) return;
    const changed = new Set<string>(),
      added = new Set<string>();
    for (const [id, state] of next)
      if (!before.has(id)) added.add(id);
      else if (before.get(id) !== state) changed.add(id);
    if (!changed.size && !added.size) return;
    setMarks({ changed, added });
    const timer = setTimeout(() => setMarks(noMarks), 2400);
    return () => clearTimeout(timer);
  }, [tasks, stateOf]);
  return marks;
}
/** One compact label line, cut with an ellipsis at `max` pixels. */
function clipLabel(text: string, max: number) {
  if (measureLabel(text, 12, 700) <= max) return text;
  let low = 1,
    high = text.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (measureLabel(text.slice(0, middle) + "…", 12, 700) <= max) low = middle;
    else high = middle - 1;
  }
  return text.slice(0, low) + "…";
}
/** Draw and hit-test only the two ends. The hidden middle must not intercept other rows. */
function rayEnd(edge: MapEdge, outgoing: boolean, lanes: Map<string, MapLane>, width: number) {
  const a = outgoing ? edge.from : edge.to,
    b = outgoing ? edge.to : edge.from;
  const dx = b.x - a.x,
    dy = b.y - a.y;
  const length = Math.hypot(dx, dy) || 1;
  const point = (distance: number) => ({
    x: a.x + (dx * distance) / length,
    y: a.y + (dy * distance) / length,
  });
  const start = point(routeNodeRadius(a) + 1),
    end = point(Math.min(68, length * 0.44));
  const tip = point(Math.min(36, length * 0.33));
  const far = lanes.get(b.lane);
  const label = clipLabel(far?.badge || far?.name || t("group.default"), 52);
  const arrow = (Math.atan2(dy, dx) * 180) / Math.PI + (outgoing ? 0 : 180);
  const x = Math.min(
    width - 32,
    Math.max(32, end.x + (Math.abs(dx) < Math.abs(dy) ? (outgoing ? 22 : -22) : 0)),
  );
  const y = end.y + (Math.abs(dx) < Math.abs(dy) ? 4 : dy > 0 ? 12 : -5);
  return { start, end, tip, arrow, label, x, y, path: `M${start.x} ${start.y}L${end.x} ${end.y}` };
}

function RelationFacts({
  relations,
  onSelect,
}: {
  relations: MapRelation[];
  onSelect?: (task: BoardTask) => void;
}) {
  return (
    <div className="rt-relation-facts">
      {relations.map((relation) => (
        <div key={relation.id}>
          {[relation.from, relation.to].map((task) =>
            onSelect ? (
              <button type="button" key={taskIdentity(task)} onClick={() => onSelect(task)}>
                {endpointName(task)}
              </button>
            ) : (
              <div key={taskIdentity(task)}>{endpointName(task)}</div>
            ),
          )}
          <p>
            {t(
              relation.labelKey
                ? "routes.explain.next"
                : relation.kind === "dependency"
                  ? relation.waitingForFrom
                    ? "routes.direction.dependency"
                    : "routes.explain.dependency"
                  : `routes.direction.${relation.kind}`,
              { from: taskKey(relation.from), to: taskKey(relation.to) },
            )}
          </p>
          {relation.label && <small>{relation.label}</small>}
          {relation.provenance && <small>{relation.provenance}</small>}
          {relation.since && (
            <small>{t("routes.attachedAt", { date: relation.since.slice(0, 10) })}</small>
          )}
        </div>
      ))}
    </div>
  );
}
// The map already owns the scoped, live task snapshot. Mount its list in the
// board's fixed panel without a second query or a copy of the selected tasks.
const childrenPanel = "timeline:children";
interface ChildPosition {
  id: string;
  top: number;
}
export function useRouteHubPanel(panel: ReturnType<typeof useBoardSidePanel>) {
  const [outlet, setOutlet] = useState<HTMLDivElement | null>(null);
  const parent = panel.item === childrenPanel ? panel.selection : undefined;
  const active = parent !== undefined;
  const [position, setPosition] = useState<ChildPosition | null>(null);
  return {
    active,
    outlet,
    setOutlet,
    parent: active ? parent : null,
    open(task: BoardTask, trigger: HTMLButtonElement) {
      if (active && parent === taskIdentity(task)) {
        panel.close();
        return;
      }
      setPosition(null);
      panel.open(childrenPanel, trigger, taskIdentity(task));
    },
    select(id: string) {
      setPosition({ id, top: outlet?.parentElement?.scrollTop ?? 0 });
      panel.openNested(id);
    },
    position,
  };
}

export const RouteHubContext = createContext<ReturnType<typeof useRouteHubPanel> | null>(null);

function HubChildren({
  tasks,
  members,
  stateOf,
  projectNames,
  sourceNames,
  select,
  position,
}: {
  tasks: BoardTask[];
  members: Set<string>;
  stateOf: StateOf;
  projectNames?: ReadonlyMap<string, string | null>;
  sourceNames: Record<string, string>;
  select: (id: string) => void;
  position: ChildPosition | null;
}) {
  const selected = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (!position || !selected.current) return;
    const body = selected.current.closest(".tb-side-panel-body");
    if (body) body.scrollTop = position.top;
    selected.current.focus({ preventScroll: true });
  }, [position]);
  const projects = new Map<string, BoardTask[]>();
  for (const task of tasks) {
    if (!members.has(taskIdentity(task))) continue;
    const key = taskScopeProjectKey(task);
    const children = projects.get(key) ?? [];
    children.push(task);
    projects.set(key, children);
  }
  return (
    <section className="rt-children" aria-label={t("routes.hubTitle")}>
      <h3>{t("routes.hubCount", { count: members.size })}</h3>
      {[...projects].map(([project, children]) => {
        const source = children[0]["omnigent.ai:source"];
        const label = projectNames?.get(project);
        const name =
          activityName(
            label !== project && label !== source ? label : undefined,
            sourceNames[source] !== source ? sourceNames[source] : undefined,
          ) ?? t("tag.noProject");
        return (
          <section key={project}>
            <h4>
              <span>{name}</span>
              <small>{formatNumber(children.length)}</small>
            </h4>
            <ul>
              {children.map((task) => {
                const state = stateOf(task);
                const at = task.updated ? Date.parse(task.updated) : routeActivityMoment(task);
                return (
                  <li key={taskIdentity(task)}>
                    <button
                      type="button"
                      ref={position?.id === taskIdentity(task) ? selected : undefined}
                      onClick={() => select(taskIdentity(task))}
                    >
                      <span className="rt-child-state" data-state={state} title={stateName(state)}>
                        <span className="sr-only">{stateName(state)}</span>
                      </span>
                      <span className="rt-child-title">
                        {activityName(
                          task.title,
                          task["omnigent.ai:sourceDisplay"]?.identity?.label,
                        ) ?? t("task.untitled")}
                      </span>
                      {at !== undefined && Number.isFinite(at) ? (
                        <time dateTime={new Date(at).toISOString()}>{boardMoment(at)}</time>
                      ) : (
                        <span>—</span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
    </section>
  );
}

interface RouteProps {
  projectNames?: ReadonlyMap<string, string | null>;
  allTasks?: BoardTask[];
  sessions: BoardSession[];
  tasks: BoardTask[];
  sources: TaskSource[];
  aliases: Record<string, string>;
  mode: "order" | "time";
  onMode: (mode: "order" | "time") => void;
  focus: string[];
  onFocus: (ids: string[]) => void;
  onSelect: (task: BoardTask) => void;
  scheduled: BoardSchedule[];
  sourceCaches?: Record<string, SourceCache>;
  boardHours?: number;
  lodStation?: number;
  lodPhase?: number;
  now: number;
}

export function RouteMap({
  sessions,
  tasks: suppliedTasks,
  projectNames,
  allTasks,
  sources: suppliedSources,
  aliases,
  mode: routeMode,
  onMode,
  focus,
  onFocus,
  onSelect,
  scheduled,
  sourceCaches = emptyCaches,
  boardHours = 24,
  lodStation = 2,
  lodPhase = 14,
  now,
}: RouteProps) {
  const mode = routeMode;
  // The page filters on every render; equal contents keep one identity so layouts stay cached.
  const tasks = useStableList(suppliedTasks),
    sources = useStableList(suppliedSources);
  const [settings, updateSettings] = useRouteViewSettings(),
    compact = settings.rows === "compact",
    pins = settings.pins;
  const caches = useMemo(
    () =>
      Object.fromEntries(
        Object.entries(sourceCaches).filter(([id]) => sources.some((source) => source.id === id)),
      ),
    [sourceCaches, sources],
  );
  const groups = useMemo(
      () => mapGroups(tasks, sources, caches, now, boardHours),
      [tasks, sources, caches, now, boardHours],
    ),
    relations = useMemo(() => {
      // Resolve references and competing dependencies before hiding out-of-scope endpoints.
      const visible = new Set(tasks);
      return mapRelations(allTasks ?? tasks).filter(
        ({ from, to }) => visible.has(from) && visible.has(to),
      );
    }, [tasks, allTasks]);
  const sessionsById = useMemo(
    () => new Map(sessions.map((session) => [session.id, session])),
    [sessions],
  );
  const stateOf = useCallback(
    (task: BoardTask) => routeState(task, sessionsById, now),
    [sessionsById, now],
  );
  const activity = useMemo(
    () =>
      mode === "time"
        ? new Map(
            routeEntries(groups, sessionsById).map(({ task, at }) => [taskIdentity(task), at]),
          )
        : undefined,
    [groups, sessionsById, mode],
  );
  const moment = useCallback(
    (task: BoardTask) =>
      activity ? activity.get(taskIdentity(task)) : routeMoment(task, now, sessionsById),
    [activity, now, sessionsById],
  );
  const relationCounts = useMemo(() => {
    const counts = new Map<string, { outgoing: number; incoming: number }>();
    for (const relation of relations) {
      const from = taskIdentity(relation.from),
        to = taskIdentity(relation.to);
      if (!counts.has(from)) counts.set(from, { outgoing: 0, incoming: 0 });
      if (!counts.has(to)) counts.set(to, { outgoing: 0, incoming: 0 });
      counts.get(from)!.outgoing++;
      counts.get(to)!.incoming++;
    }
    return counts;
  }, [relations]);
  const hubs = useMemo(() => mapHubs(tasks, relations), [tasks, relations]);
  const [connection, setConnection] = useState<{
    id: string;
    anchor: SVGPathElement;
    path: string | null;
    x: number;
    y: number;
  } | null>(null);
  const gradientPrefix = useId();
  const [manualView, setView] = useState<TimeWindow | null>(null),
    view = useMemo(() => manualView ?? timeWindow(now), [manualView, now]),
    [width, setWidth] = useState(1100);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({}),
    [allExpanded, setAllExpanded] = useState<boolean | null>(null),
    [quiet, setQuiet] = useState<Record<string, boolean>>({});
  const [sourcePage, setSourcePage] = useState(0),
    [groupPages, setGroupPages] = useState<Record<string, number>>({}),
    [phonePages, setPhonePages] = useState<Record<string, number>>({});
  const [selection, setOpen] = useState<OpenPanel | null>(null),
    [panelPage, setPanelPage] = useState(0),
    [panelHeight, setPanelHeight] = useState(240),
    [help, setHelp] = useState(false),
    [hoverStore] = useState(createHoverStore);
  const [focusOpen, setFocusOpen] = useState(false),
    [pinsOpen, setPinsOpen] = useState(false);
  const open = useMemo<OpenPanel | null>(() => {
    if (!selection) return null;
    const byId = new Map(tasks.map((task) => [taskIdentity(task), task]));
    const updated = selection.tasks.flatMap((task) => byId.get(taskIdentity(task)) ?? []);
    return updated.length ? { ...selection, tasks: updated } : null;
  }, [selection, tasks]);
  const mapRef = useRef<HTMLDivElement>(null),
    overviewRef = useRef<HTMLDivElement>(null),
    axisRef = useRef<HTMLDivElement>(null),
    axisTrackRef = useRef<HTMLDivElement>(null),
    panelRef = useRef<HTMLDivElement>(null),
    svgRef = useRef<SVGSVGElement>(null),
    plotRef = useRef<HTMLDivElement>(null);
  const pointer = useRef<{
      kind: "map" | "overview";
      edge: string;
      x: number;
      view: TimeWindow;
    } | null>(null),
    pointers = useRef(new Map<number, { x: number; y: number }>()),
    pinch = useRef<{ distance: number; view: TimeWindow } | null>(null),
    wheelAt = useRef(0),
    dragged = useRef(false);
  const phone = width <= 620,
    level = detailLevel(view.to - view.from, lodStation, lodPhase),
    gutter = phone ? 14 : 208,
    right = width - (mode === "order" ? 58 : 14);
  const oldest = useMemo(
    () =>
      Math.min(
        now - DAY,
        ...tasks.flatMap((task) => {
          const at =
            (activity
              ? undefined
              : Date.parse(task["omnigent.ai:sourceDisplay"]?.historyState?.first ?? "")) ||
            moment(task);
          return at === undefined ? [] : [at];
        }),
        ...Object.values(activity ? emptyCaches : caches).flatMap((cache) =>
          (cache.display.closedDays ?? []).map((day) =>
            taskLocalTime(`${day.date}T00:00:00`, cache.display.timeZone),
          ),
        ),
      ),
    [tasks, caches, now, activity, moment],
  );
  const sourceName = useCallback(
    (id: string) =>
      aliases[id] ||
      caches[id]?.display.identity?.label ||
      sources.find((source) => source.id === id)?.name ||
      id,
    [aliases, caches, sources],
  );
  const sourceBadge = useCallback(
    (id: string) => caches[id]?.display.identity?.badge ?? sourceName(id).slice(0, 1).toUpperCase(),
    [caches, sourceName],
  );
  const sourceColors = useMemo(() => boardSourceColors(tasks), [tasks]);
  const sourceColor = useCallback(
    (id: string) => sourceColors.get(id) ?? "var(--muted-foreground)",
    [sourceColors],
  );
  const nowOn = view.from <= now && view.to >= now;
  // Discrete window jumps ease from the previous window; drags and wheel pans follow the pointer.
  const easeFrom = useRef<TimeWindow | null>(null);
  const moveWindow = (next: TimeWindow, ease = false) => {
    if (ease) easeFrom.current = view;
    setView(
      next.from === now - DAY && next.to === now + 12 * HOUR
        ? null
        : clampMapWindow(next, oldest, now),
    );
    setOpen(null);
    hoverStore.set({ hover: null });
  };
  const zoom = useCallback(
    (direction: number) => {
      setView((manual) => {
        const current = manual ?? timeWindow(now);
        const next = zoomWindow(current, direction, oldest, now);
        if (next !== current) easeFrom.current = current;
        return next;
      });
      setOpen(null);
      hoverStore.set({ hover: null });
    },
    [oldest, now, hoverStore],
  );
  const future = useMemo(() => {
    const items = new Map<
      string,
      {
        id: string;
        label: string;
        at: number;
        sourceLabel?: string;
        native?: boolean;
        task?: BoardTask;
      }
    >();
    for (const item of scheduled)
      if (item.state === "active" && item.next_run_at)
        items.set(item.id, {
          id: item.id,
          label: item.name,
          at: Date.parse(item.next_run_at),
          native: true,
        });
    for (const task of tasks) {
      const planned = task.start ?? task.due;
      if (!planned || !routeQueued(task)) continue;
      const at = taskLocalTime(planned, task.timeZone);
      if (at > now)
        items.set(`task:${taskIdentity(task)}`, {
          id: `task:${taskIdentity(task)}`,
          label: taskTitle(task),
          at,
          task,
        });
    }
    for (const cache of Object.values(caches))
      for (const item of cache.display.future ?? []) {
        const native = items.get(item.id);
        items.set(item.id, {
          id: item.id,
          label: item.label,
          at: Date.parse(item.at),
          sourceLabel: item.sourceLabel,
          ...(native ? { native: true } : {}),
        });
      }
    return [...items.values()]
      .filter((item) => Number.isFinite(item.at))
      .sort((a, b) => a.at - b.at);
  }, [scheduled, caches, tasks, now]);
  const unfinished = mode === "order" && settings.scope === "unfinished";
  const densityCaches = unfinished || activity ? emptyCaches : caches;
  const activityOf = activity ? moment : undefined;
  const selectedGroups = useMemo(
    () =>
      groups
        .filter((group) => !focus.length || focus.includes(group.id))
        .map((group) => ({
          ...group,
          tasks: group.tasks.filter((task) => {
            const openTask = isOpenTask(task);
            if (unfinished && !openTask) return false;
            if (mode === "order") {
              if (
                openTask ||
                pins.groups.includes(group.id) ||
                pins.tasks.includes(taskIdentity(task))
              )
                return true;
              const closed = routeClosureMoment(task);
              return closed === undefined || closed >= now - boardHours * HOUR;
            }
            if (level === "segment") return true;
            if (!activity && routeQueued(task)) return nowOn && level === "station";
            const at = moment(task);
            return at !== undefined && at >= view.from && at <= view.to;
          }),
        }))
        .filter((group) =>
          mode === "time" && level === "segment"
            ? mapDensity(group.tasks, view, width - gutter, now, undefined, activityOf).length > 0
            : group.tasks.length > 0,
        )
        .sort((a, b) => Number(b.tasks.some(isOpenTask)) - Number(a.tasks.some(isOpenTask))),
    [
      groups,
      focus,
      mode,
      now,
      boardHours,
      level,
      nowOn,
      view,
      pins,
      unfinished,
      width,
      gutter,
      activity,
      activityOf,
      moment,
    ],
  );
  const isExpanded = useCallback(
    (source: string) =>
      expanded[source] ??
      allExpanded ??
      ((mode === "order" || level === "station") &&
        selectedGroups.some(
          (group) =>
            group.source === source &&
            group.tasks.some((task) => isOpenTask(task) || routeAttention(task)),
        )),
    [expanded, allExpanded, mode, level, selectedGroups],
  );
  const visibleTasks = useMemo(
    () => selectedGroups.flatMap((group) => group.tasks),
    [selectedGroups],
  );
  const sourceIds = [
    ...new Set([
      ...selectedGroups.map((group) => group.source),
      ...(mode === "time" && level === "segment"
        ? sources
            .filter((source) => {
              const cache = densityCaches[source.id];
              return (
                cache?.display.closedDays?.length &&
                mapDensity([], view, width - gutter, now, cache).length
              );
            })
            .map((source) => source.id)
        : []),
    ]),
  ];
  const pageCount = Math.max(1, Math.ceil(sourceIds.length / 12)),
    currentPage = Math.min(sourcePage, pageCount - 1);
  const sourceSliceKey = JSON.stringify(sourceIds.slice(currentPage * 12, (currentPage + 1) * 12));
  const sourceSlice = useMemo<string[]>(() => JSON.parse(sourceSliceKey), [sourceSliceKey]);
  const model = useMemo(() => {
    const lanes: MapLane[] = [];
    let top = 0;
    const countTasks = (items: BoardTask[], source?: string) =>
      mode === "order"
        ? items.length
        : level === "segment"
          ? mapDensity(
              items,
              view,
              width,
              now,
              source ? densityCaches[source] : undefined,
              activityOf,
            ).reduce((sum, bucket) => sum + bucket.count, 0)
          : items.filter((task) =>
              !activity && routeQueued(task)
                ? nowOn && level === "station"
                : moment(task)! >= view.from && moment(task)! <= view.to,
            ).length;
    const append = (lane: Omit<MapLane, "top" | "nodes">) => {
      const historical = lane.header
        ? groups.filter((group) => group.source === lane.source).flatMap((group) => group.tasks)
        : (groups.find((group) => group.id === lane.id)?.tasks ?? lane.tasks);
      lanes.push({
        ...lane,
        top,
        nodes: [],
        count: countTasks(lane.tasks, lane.collapsed ? lane.source : undefined),
        historyStart: Math.min(...historical.map((task) => moment(task) ?? Infinity)),
      });
      top += lane.height;
      if (open?.lane === lane.id) top += panelHeight;
    };
    for (const source of sourceSlice) {
      const candidates = selectedGroups.filter((group) => group.source === source);
      const inactive =
        !activity && mode === "time" && level === "station"
          ? candidates.filter(
              (group) =>
                !pins.groups.includes(group.id) &&
                group.tasks.every(
                  (task) => routeQueued(task) && !pins.tasks.includes(taskIdentity(task)),
                ),
            )
          : [];
      const list = quiet[source]
        ? candidates
        : candidates.filter((group) => !inactive.includes(group));
      const sourceTasks = candidates.flatMap((group) => group.tasks);
      const opened = isExpanded(source);
      if (!sourceTasks.length && !densityCaches[source]?.display.closedDays?.length) continue;
      append({
        id: `source:${source}`,
        source,
        name: sourceName(source),
        badge: sourceBadge(source),
        color: sourceColor(source),
        tasks: sourceTasks,
        summary: (() => {
          const counts = ["running", "user", "failed"].flatMap((state) => {
            const count = sourceTasks.filter((task) => stateOf(task) === state).length;
            return count ? [t(`routes.summary.${state}`, { count })] : [];
          });
          return counts.join(" · ") || t("routes.groupCount", { count: candidates.length });
        })(),
        header: true,
        collapsed: !opened,
        height: opened ? (phone || compact ? 34 : 40) : phone ? 92 : compact ? 58 : 64,
      });
      if (!opened) continue;
      const page = Math.min(groupPages[source] ?? 0, Math.max(0, Math.ceil(list.length / 10) - 1));
      for (const group of list.slice(page * 10, (page + 1) * 10))
        append({
          ...group,
          height:
            mode === "order"
              ? compact
                ? 80
                : 136
              : level === "station"
                ? phone
                  ? 150
                  : compact
                    ? 80
                    : 136
                : level === "phase"
                  ? phone
                    ? 96
                    : compact
                      ? 60
                      : 84
                  : phone
                    ? 66
                    : compact
                      ? 36
                      : 46,
        });
      if (inactive.length)
        append({
          id: `quiet:${source}`,
          source,
          name: "",
          badge: "",
          color: sourceColor(source),
          tasks: [],
          quiet: inactive.length,
          height: 32,
        });
      if (list.length > 10)
        append({
          id: `pager:${source}`,
          source,
          name: "",
          badge: "",
          color: sourceColor(source),
          tasks: [],
          pager: true,
          total: list.length,
          page,
          pages: Math.ceil(list.length / 10),
          height: 40,
        });
    }
    const scene = mapScene(
      lanes,
      mode,
      view,
      width,
      now,
      level,
      relations,
      hubs,
      densityCaches,
      (node) => {
        if (node.timeCluster) {
          const times = node.tasks.map((task) => moment(task)!),
            first = Math.min(...times),
            last = Math.max(...times),
            hm = (time: number) =>
              formatDate(time, { hour: "2-digit", minute: "2-digit", hour12: false });
          const day = (time: number) => formatDate(time, { month: "2-digit", day: "2-digit" });
          if (compact) return { lines: [t("routes.stops", { count: node.tasks.length })], sub: "" };
          return {
            lines: [t("routes.stops", { count: node.tasks.length })],
            sub:
              level === "station"
                ? `${hm(first)}–${hm(last)}`
                : day(first) === day(last)
                  ? day(first)
                  : `${day(first)}–${day(last)}`,
          };
        }
        const task = node.tasks[0];
        if (compact)
          return {
            lines: [
              node.tasks.length > 1
                ? mode === "time" && node.queued
                  ? t("routes.queuedMore")
                  : nodeLabel(node)
                : clipLabel(nodeLabel(node), 150),
            ],
            sub: "",
          };
        return {
          lines:
            node.tasks.length > 1
              ? [mode === "time" && node.queued ? t("routes.queuedMore") : nodeLabel(node)]
              : routeLabelLines(nodeLabel(node)),
          sub:
            node.tasks.length === 1
              ? mode === "time" && stateOf(task) === "user"
                ? t("sessions.taskState.user")
                : !routeQueued(task) && !["running", "user"].includes(stateOf(task)) && moment(task)
                  ? boardMoment(moment(task)!)
                  : ""
              : "",
        };
      },
      measureLabel,
      {
        compact,
        activityOf,
        important: (task) => routeAttention(task) || pins.tasks.includes(taskIdentity(task)),
      },
    );
    return { ...scene, height: top + scene.grown };
  }, [
    compact,
    selectedGroups,
    groups,
    sourceSlice,
    sourceName,
    sourceBadge,
    sourceColor,
    isExpanded,
    nowOn,
    groupPages,
    mode,
    level,
    view,
    width,
    open?.lane,
    panelHeight,
    densityCaches,
    pins,
    quiet,
    now,
    phone,
    relations,
    hubs,
    activity,
    activityOf,
    moment,
    stateOf,
  ]);
  // Flow dashes mark the segment a live session is on, capped like the final's busiest screen.
  const flows = useMemo(() => {
    const out: { id: string; lane: string; x1: number; x2: number; y: number }[] = [];
    for (const lane of model.lanes)
      lane.nodes.slice(1).forEach((node, index) => {
        const previous = lane.nodes[index],
          live = mode === "order" ? previous : node;
        if (
          out.length < maxFlows &&
          !node.density &&
          live.tasks.length === 1 &&
          stateOf(live.tasks[0]) === "running"
        )
          out.push({ id: "flow" + node.id, lane: lane.id, x1: previous.x1, x2: node.x, y: node.y });
      });
    return out;
  }, [model, mode, stateOf]);
  const hidden = usePageHidden(),
    marks = useStateMarks(tasks, stateOf);
  const x = (time: number) =>
      gutter + ((time - view.from) / (view.to - view.from)) * (right - gutter),
    axis = mapAxisTicks(view, right - gutter),
    ticks = mode === "time" ? axis.ticks : [];
  const tickText = (date: Date, step: number) =>
    step < DAY
      ? date.getHours() === 0
        ? dayKey(+date) === dayKey(now)
          ? t("routes.today")
          : dayKey(+date) === dayKey(now - DAY)
            ? t("routes.yesterday")
            : dayKey(+date) === dayKey(now + DAY)
              ? t("routes.tomorrow")
              : dayKey(+date)
        : formatDate(date, { hour: "2-digit", minute: "2-digit", hour12: false })
      : step < 28 * DAY
        ? dayKey(+date)
        : date.getMonth() === 0
          ? t("routes.year", { year: date.getFullYear() })
          : `${String(date.getFullYear()).slice(2)}-${String(date.getMonth() + 1).padStart(2, "0")}`;
  const nowLabel = `${t("routes.now")} ${formatDate(now, { hour: "2-digit", minute: "2-digit", hour12: false })}`;
  const nowHalf = Math.ceil(measureLabel(nowLabel, 12, 700) / 2) + 9;
  const nowX = Math.max(nowHalf + 4, Math.min(x(now), width - nowHalf - 4));
  const backNowReserve = Math.ceil(measureLabel(t("routes.backNow"), 13, 600)) + 34;
  const axisTicks = ticks.flatMap((date) => {
    const pos = x(+date);
    const major = axis.step < DAY ? date.getHours() === 0 : date.getDate() === 1;
    const label = tickText(date, axis.step);
    const half = Math.ceil(measureLabel(label, 12, major ? 700 : 400) / 2) + 6;
    const leftEdge = Math.max(gutter + 4, half);
    const rightEdge = Math.min(right - 6, nowOn ? width - half : width - backNowReserve - half);
    if (pos < leftEdge || pos > rightEdge) return [];
    if (nowOn && Math.abs(pos - nowX) < nowHalf + half + 4) return [];
    return [{ date, pos, major, label }];
  });
  const overviewAxis = mapAxisTicks({ from: oldest, to: now }, width, width < 500 ? 84 : 70);
  const shading: { from: number; to: number }[] = [];
  if (mode === "time" && axis.step < 2 * DAY) {
    const day = new Date(view.from);
    day.setHours(0, 0, 0, 0);
    for (; +day < view.to; day.setDate(day.getDate() + 1)) {
      const number = Math.floor((+day - day.getTimezoneOffset() * 60000) / DAY);
      if (number % 2) continue;
      const end = new Date(day);
      end.setDate(end.getDate() + 1);
      const from = Math.max(gutter, x(+day)),
        to = Math.min(right, x(+end), nowOn ? x(now) : Infinity);
      if (to > from) shading.push({ from, to });
    }
  }
  const scheduledVisible =
    mode === "time" && level === "station" && nowOn
      ? future.filter((item) => item.at > now && item.at >= view.from && item.at <= view.to)
      : [];
  const scheduleGroups = scheduledVisible.reduce<(typeof scheduledVisible)[]>((out, item) => {
    const previous = out.at(-1);
    if (previous && x(item.at) - x(previous.at(-1)!.at) < 92) previous.push(item);
    else out.push([item]);
    return out;
  }, []);
  const scheduleLabels: MapNode[] = scheduleGroups.map((items) => ({
    id: items[0].id,
    lane: "scheduled",
    tasks: [],
    x: x(items[0].at),
    x1: Math.max(x(items.at(-1)!.at), x(items[0].at) + (items.length > 1 ? 2 : 0)),
    y: model.height + (phone ? 96 : 88) / 2 + (phone ? 8 : 7),
    top: model.height,
    height: phone ? 96 : 88,
    color: "var(--foreground)",
    queued: false,
    scheduled: true,
    lines: items.length > 1 ? [t("routes.items", { count: items.length })] : [items[0].label],
    sub:
      items.length > 1
        ? `${formatDate(items[0].at, { hour: "2-digit", minute: "2-digit", hour12: false })}–${formatDate(items.at(-1)!.at, { hour: "2-digit", minute: "2-digit", hour12: false })}`
        : boardMoment(items[0].at),
  }));
  if (scheduleLabels.length)
    placeMapLabels(
      scheduleLabels,
      [
        { a: { x: x(now), y: 0 }, b: { x: x(now), y: 99999 }, half: 1 },
        {
          a: { x: x(now), y: scheduleLabels[0].y },
          b: { x: Math.max(...scheduleLabels.map((node) => node.x1)), y: scheduleLabels[0].y },
          half: 1.5,
        },
      ],
      [
        {
          id: "scheduled",
          source: "",
          name: "",
          badge: "",
          color: "",
          tasks: [],
          height: phone ? 96 : 88,
          top: model.height,
          nodes: [],
        },
      ],
      width,
      phone ? 4 : 168,
      measureLabel,
    );
  const rays = useMemo(() => {
    const lanes = new Map(model.lanes.map((lane) => [lane.id, lane]));
    return model.edges
      .filter((edge) => edge.long && !edge.hub)
      .map((edge) => ({
        edge,
        ends: [rayEnd(edge, true, lanes, width), rayEnd(edge, false, lanes, width)],
      }));
  }, [model, width]);
  const openEdge = currentEdge(model.edges, connection?.id) ?? null;
  const panel = useContext(RouteHubContext);
  const openHub = panel?.parent ?? null;
  const members = openHub ? hubs.get(openHub) : undefined;
  useLayoutEffect(() => {
    if (!connection) return;
    if (!openEdge || !connection.anchor.isConnected) setConnection(null);
    else if (connection.path !== connection.anchor.getAttribute("d")) {
      const rect = connection.anchor.getBoundingClientRect();
      const area = svgRef.current!.getBoundingClientRect();
      setConnection({
        ...connection,
        path: connection.anchor.getAttribute("d"),
        x: rect.left + rect.width / 2 - area.left,
        y: rect.top + rect.height / 2 - area.top,
      });
    }
  }, [connection, openEdge]);
  const panelTasks = open?.tasks ?? [];
  const overview = useMemo(
      () =>
        mapOverview(
          tasks,
          activity ? emptyCaches : caches,
          { from: oldest, to: now },
          width,
          now,
          activityOf,
        ),
      [tasks, caches, oldest, now, width, activity, activityOf],
    ),
    overviewMax = Math.max(1, ...overview.map((bucket) => bucket.count));
  const selectTask = (task: BoardTask, trigger?: HTMLElement) => {
    const id = taskIdentity(task);
    const origin =
      trigger ??
      Array.from(mapRef.current?.querySelectorAll<HTMLElement>("[data-route-members]") ?? []).find(
        (button) => JSON.parse(button.dataset.routeMembers!).includes(id),
      ) ??
      mapRef.current;
    if (origin) {
      origin.dataset.selectedTask = id;
      origin.focus({ preventScroll: true });
    }
    hoverStore.set({ hover: null, hub: null });
    setConnection(null);
    onSelect(task);
  };
  const selectPanelTask = (task: BoardTask) => {
    setOpen(null);
    selectTask(task);
  };
  const openNode = (node: MapNode, trigger: HTMLButtonElement) => {
    if (node.density) {
      const span = Math.max(MIN_SPAN, (node.density.to - node.density.from) * 2);
      moveWindow({ from: node.density.from - span / 4, to: node.density.from + span * 0.75 }, true);
      return;
    }
    if (node.tasks.length === 1) {
      selectTask(node.tasks[0], trigger);
      return;
    }
    if (mode === "time" && view.to - view.from > MIN_SPAN + 1) {
      const times = node.tasks.flatMap((task) => moment(task) ?? []);
      const from = Math.min(...times) - 40 * 60_000,
        to = Math.max(...times) + 40 * 60_000;
      moveWindow({ from, to: Math.max(to, from + MIN_SPAN) }, true);
    } else {
      setOpen({ lane: node.lane, tasks: node.tasks });
      setPanelPage(0);
    }
    hoverStore.set({ hover: null });
  };
  const showConnection = (
    edge: MapEdge,
    anchor: SVGPathElement,
    point?: { x: number; y: number },
  ) => {
    clearTimeout(edgeIntent.current);
    const rect = anchor.getBoundingClientRect();
    const area = svgRef.current!.getBoundingClientRect();
    const anchorX = (point?.x ?? rect.left + rect.width / 2) - area.left;
    const anchorY = (point?.y ?? rect.top + rect.height / 2) - area.top;
    anchor.focus({ preventScroll: true });
    setConnection({
      id: edge.relations[0].id,
      anchor,
      path: anchor.getAttribute("d"),
      x: anchorX,
      y: anchorY,
    });
    hoverStore.set({ hover: null, hub: null });
  };
  const edgeIntent = useRef<ReturnType<typeof setTimeout>>(undefined),
    shownScene = useRef(model);
  useEffect(() => () => clearTimeout(edgeIntent.current), []);
  const showHover = (value: Omit<Hover, "x" | "y">, element: Element) => {
    if (openEdge) return;
    const rect = element.getBoundingClientRect();
    hoverStore.set({ hover: { ...value, x: rect.left + rect.width / 2, y: rect.bottom + 8 } });
  };
  useEffect(() => {
    const element = mapRef.current;
    if (!element) return;
    const measure = () => setWidth(element.clientWidth || 1100);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  useLayoutEffect(() => {
    const element = panelRef.current;
    if (!element) return;
    const measure = () => setPanelHeight(element.getBoundingClientRect().height);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [selection]);
  useLayoutEffect(() => {
    const from = easeFrom.current;
    easeFrom.current = null;
    if (
      !from ||
      mode !== "time" ||
      globalThis.matchMedia?.("(prefers-reduced-motion: reduce)").matches
    )
      return;
    // Draw the new window where the old one stood, then let it settle (compositor-only transform).
    const scale = (view.to - view.from) / (from.to - from.from),
      shift =
        gutter +
        ((view.from - from.from) / (from.to - from.from)) * (right - gutter) -
        scale * gutter;
    if (scale < 1 / 8 || scale > 8 || Math.abs(shift) > 2 * width) return;
    for (const element of [svgRef.current, plotRef.current, axisTrackRef.current])
      element?.animate?.(
        [{ transform: `translateX(${shift}px) scaleX(${scale})` }, { transform: "none" }],
        { duration: 260, easing: "cubic-bezier(.2, .7, .2, 1)" },
      );
  }, [view, mode, gutter, right, width]);
  // Connector hover dims the map through one class; the map itself never re-renders on hover.
  // A refreshed scene drops hover whose station, connector or hub is gone.
  useLayoutEffect(() => {
    shownScene.current = model;
    const { hover, hub } = hoverStore.get();
    if (
      hover &&
      !(hover.edge ? currentEdge(model.edges, hover.edge) : currentNode(model.nodes, hover.node))
    )
      hoverStore.set({ hover: null });
    if (hub && !currentHub(model.nodes, hub)) hoverStore.set({ hub: null });
    const sync = () =>
      svgRef.current?.classList.toggle(
        "rt-edge-hover",
        !!currentEdge(model.edges, hoverStore.get().hover?.edge),
      );
    sync();
    return hoverStore.subscribe(sync);
  }, [hoverStore, model]);
  useEffect(() => {
    if (mode !== "time") return;
    const cleanups: (() => void)[] = [];
    for (const [element, kind] of [
      [mapRef.current, "map"],
      [overviewRef.current, "overview"],
      [axisRef.current, "axis"],
    ] as const) {
      if (!element) continue;
      const wheel = (event: WheelEvent) => {
        if (
          kind === "map" &&
          !event.ctrlKey &&
          !event.metaKey &&
          Math.abs(event.deltaY) >= Math.abs(event.deltaX)
        )
          return;
        event.preventDefault();
        event.stopPropagation();
        if (event.ctrlKey || event.metaKey) {
          if (performance.now() - wheelAt.current < 160) return;
          wheelAt.current = performance.now();
          zoom(event.deltaY > 0 ? 1 : -1);
        } else {
          const delta = event.deltaX || event.deltaY;
          setView((manual) => {
            const current = manual ?? timeWindow(now);
            const shift =
              (delta / (width || 1)) *
              (kind === "overview" ? now - oldest : current.to - current.from);
            return clampMapWindow(
              { from: current.from + shift, to: current.to + shift },
              oldest,
              now,
            );
          });
          setOpen(null);
          hoverStore.set({ hover: null });
        }
      };
      element.addEventListener("wheel", wheel, { passive: false });
      cleanups.push(() => element.removeEventListener("wheel", wheel));
    }
    return () => cleanups.forEach((cleanup) => cleanup());
  }, [mode, width, oldest, now, zoom, hoverStore]);
  const pointerDown = (event: ReactPointerEvent<HTMLDivElement>, kind: "map" | "overview") => {
    if (
      mode !== "time" ||
      (kind === "map" && (event.target as Element).closest("button,a,[role=button]"))
    )
      return;
    const target = event.target as HTMLElement,
      handle = target.closest(".rt-overview-window")?.getBoundingClientRect();
    const edge =
      handle &&
      event.clientX > handle.left + handle.width * 0.25 &&
      event.clientX < handle.right - handle.width * 0.25
        ? "move"
        : (target.dataset.edge ?? "move");
    pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    pointer.current = {
      kind,
      edge,
      x: event.clientX,
      view,
    };
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()];
      pinch.current = { distance: Math.hypot(a.x - b.x, a.y - b.y), view };
    }
    event.currentTarget.setPointerCapture(event.pointerId);
    dragged.current = false;
  };
  const pointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!pointer.current) return;
    if (pointers.current.has(event.pointerId))
      pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pinch.current && pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()],
        distance = Math.hypot(a.x - b.x, a.y - b.y),
        ratio = distance / pinch.current.distance;
      if (ratio > 1.25 || ratio < 0.8) {
        const next = zoomWindow(pinch.current.view, ratio > 1 ? -1 : 1, oldest, now);
        moveWindow(next);
        pinch.current = { distance, view: next };
      }
      return;
    }
    const start = pointer.current,
      dx = event.clientX - start.x;
    if (Math.abs(dx) > 4) dragged.current = true;
    const delta =
        ((start.kind === "overview" ? now - oldest : -(start.view.to - start.view.from)) * dx) /
        width,
      next =
        start.edge === "left"
          ? { from: Math.min(start.view.from + delta, start.view.to - MIN_SPAN), to: start.view.to }
          : start.edge === "right"
            ? {
                from: start.view.from,
                to: Math.max(start.view.to + delta, start.view.from + MIN_SPAN),
              }
            : { from: start.view.from + delta, to: start.view.to + delta };
    moveWindow(next);
  };
  const pointerEnd = (event: ReactPointerEvent<HTMLDivElement>) => {
    pointers.current.delete(event.pointerId);
    pointer.current = null;
    pinch.current = null;
  };
  const mapKey = (key: string) => {
    if (key === "0") {
      easeFrom.current = view;
      setView(null);
      setOpen(null);
      return;
    }
    if (key === "+" || key === "-") zoom(key === "+" ? -1 : 1);
    else {
      const delta = (key === "ArrowLeft" ? -1 : 1) * (view.to - view.from) * 0.1;
      moveWindow({ from: view.from + delta, to: view.to + delta }, true);
    }
  };
  const changeSource = (lane: MapLane) => {
    setExpanded((current) => ({ ...current, [lane.source]: !!lane.collapsed }));
    setOpen(null);
  };
  const quietButton = (lane: MapLane) => (
    <button
      type="button"
      className="rt-quiet"
      onClick={() => setQuiet((current) => ({ ...current, [lane.source]: !current[lane.source] }))}
    >
      <ChevronDownIcon size={14} />
      {t(quiet[lane.source] ? "routes.hideQuiet" : "routes.showQuiet", { count: lane.quiet ?? 0 })}
    </button>
  );
  const groupPager = (lane: MapLane) => (
    <BoardPager
      page={lane.page ?? 0}
      pages={lane.pages ?? 1}
      total={lane.total}
      onChange={(value) => {
        setGroupPages((current) => ({ ...current, [lane.source]: value }));
        setOpen(null);
      }}
    />
  );
  const hit = (edge: MapEdge, path: string, side: string) => (
    <path
      key={edge.id + side}
      className="rt-edge-hit"
      data-ray={side === "short" ? undefined : side === "0" ? "out" : "in"}
      d={path}
      role="button"
      tabIndex={0}
      aria-label={edge.relations
        .map((relation) =>
          t("routes.edge", {
            from: taskTitle(relation.from),
            to: taskTitle(relation.to),
            kind: t(relation.labelKey ?? `relation.${relation.kind}`),
          }),
        )
        .join("; ")}
      aria-haspopup="dialog"
      aria-expanded={openEdge === edge}
      onMouseEnter={(event) => {
        const target = event.currentTarget;
        clearTimeout(edgeIntent.current);
        edgeIntent.current = setTimeout(() => {
          const relation = edge.relations[0].id;
          if (target.isConnected && currentEdge(shownScene.current.edges, relation))
            showHover({ edge: relation }, target);
        }, 120);
      }}
      onMouseLeave={() => {
        clearTimeout(edgeIntent.current);
        hoverStore.set({ hover: null });
      }}
      onFocus={(event) => showHover({ edge: edge.relations[0].id }, event.currentTarget)}
      onBlur={() => hoverStore.set({ hover: null })}
      onClick={(event) =>
        showConnection(
          edge,
          event.currentTarget,
          event.detail ? { x: event.clientX, y: event.clientY } : undefined,
        )
      }
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          showConnection(edge, event.currentTarget);
        }
      }}
    />
  );
  const panelLane = model.lanes.find((lane) => lane.id === open?.lane);
  const renderPanel = () =>
    open && panelLane ? (
      <div
        ref={panelRef}
        className="rt-panel"
        style={{
          top: panelLane.top + panelLane.height,
        }}
      >
        <section aria-label={t("routes.clusterTitle")}>
          <header>
            <b>
              {t("routes.stops", {
                count: panelTasks.length,
              })}
            </b>
            <button type="button" onClick={() => setOpen(null)} aria-label={t("detail.close")}>
              <XIcon size={16} />
            </button>
          </header>
          <ul>
            {panelTasks
              .slice(
                Math.min(panelPage, Math.max(0, Math.ceil(panelTasks.length / 12) - 1)) * 12,
                (Math.min(panelPage, Math.max(0, Math.ceil(panelTasks.length / 12) - 1)) + 1) * 12,
              )
              .map((task) => (
                <li key={taskIdentity(task)}>
                  <button type="button" onClick={() => selectPanelTask(task)}>
                    {task["omnigent.ai:sourceDisplay"]?.identity?.key && (
                      <code>{task["omnigent.ai:sourceDisplay"].identity.key}</code>
                    )}
                    <span>{taskTitle(task)}</span>
                  </button>
                </li>
              ))}
          </ul>
          <BoardPager
            page={Math.min(panelPage, Math.max(0, Math.ceil(panelTasks.length / 12) - 1))}
            pages={Math.ceil(panelTasks.length / 12)}
            onChange={setPanelPage}
          />
        </section>
      </div>
    ) : null;
  return (
    <div
      className={`tb-routes rt-routes${compact ? " rt-compact" : ""}${hidden ? " rt-paused" : ""}`}
      data-route-level={mode === "order" ? "order" : level}
    >
      <div className="rt-toolbar">
        <Segmented
          className="rt-segment"
          label={t("routes.mode")}
          value={mode}
          onChange={(value) => {
            onMode(value);
            setOpen(null);
            hoverStore.set({ hover: null, hub: null });
          }}
          options={(["order", "time"] as const).map((value) => ({
            value,
            label: (
              <>
                {value === "order" ? <RouteIcon size={15} /> : <ClockIcon size={15} />}
                {t(`routes.${value}`)}
              </>
            ),
          }))}
        />
        <div className="rt-controls">
          {mode === "time" && (
            <>
              <div className="rt-presets" role="group" aria-label={t("routes.timeWindow")}>
                {[12, 24, 36, 72, 168, 720, 2160, 8760, 0].map((hours) => {
                  const window =
                    hours === 12
                      ? { from: now - 6 * HOUR, to: now + 6 * HOUR }
                      : hours === 36
                        ? timeWindow(now)
                        : hours === 24
                          ? { from: now - 12 * HOUR, to: now + 12 * HOUR }
                          : { from: hours ? now + DAY - hours * HOUR : oldest, to: now + DAY };
                  const span = window.to - window.from;
                  const format = (at: number) =>
                    formatDate(at, {
                      month: "short",
                      day: "numeric",
                      hour: "numeric",
                      minute: "2-digit",
                    });
                  return (
                    <button
                      key={hours}
                      type="button"
                      disabled={hours > 36 && hours * HOUR > (now - oldest) * 0.9}
                      aria-pressed={Math.abs(view.to - view.from - span) < span * 0.04}
                      title={`${format(window.from)} – ${format(window.to)}`}
                      onClick={() => moveWindow(window, true)}
                    >
                      {hours === 0
                        ? t("routes.allTime")
                        : hours <= 36
                          ? t("routes.hours", { count: hours })
                          : hours === 8760
                            ? "1Y"
                            : t("routes.days", { count: hours / 24 })}
                    </button>
                  );
                })}
              </div>
              <div className="rt-zoom">
                <button type="button" aria-label={t("routes.reset")} onClick={() => mapKey("0")}>
                  <RotateCcwIcon size={15} />
                </button>
                <button type="button" aria-label={t("routes.zoomOut")} onClick={() => zoom(1)}>
                  <MinusIcon size={15} />
                </button>
                <button
                  type="button"
                  aria-label={t("routes.zoomIn")}
                  disabled={
                    JSON.stringify(zoomWindow(view, -1, oldest, now)) === JSON.stringify(view)
                  }
                  onClick={() => zoom(-1)}
                >
                  <PlusIcon size={15} />
                </button>
              </div>
            </>
          )}
          {mode === "order" && (
            <Segmented
              className="rt-segment"
              label={t("routes.scope")}
              value={settings.scope}
              onChange={(scope) => {
                updateSettings({ scope });
                setOpen(null);
              }}
              options={(["unfinished", "all"] as const).map((value) => ({
                value,
                label: t(`routes.scope.${value}`),
              }))}
            />
          )}
          {
            <button
              type="button"
              className="rt-focus-toggle rt-pins-toggle"
              aria-pressed={pinsOpen}
              aria-label={t("routes.pinsTitle")}
              onClick={() => setPinsOpen(!pinsOpen)}
            >
              <PinIcon size={14} />
              {t("routes.add")}
              {pins.groups.length + pins.tasks.length > 0 && (
                <em>{pins.groups.length + pins.tasks.length}</em>
              )}
            </button>
          }
          <button
            type="button"
            className="rt-focus-toggle rt-rows-toggle"
            aria-pressed={compact}
            aria-label={t(compact ? "routes.rowsFinal" : "routes.rowsCompact")}
            title={t(compact ? "routes.rowsFinal" : "routes.rowsCompact")}
            onClick={() => {
              updateSettings({ rows: compact ? "final" : "compact" });
              setOpen(null);
            }}
          >
            {compact ? <Rows3Icon size={14} /> : <Rows4Icon size={14} />}
            <span className="rt-rows-label">{t("routes.rowsCompact")}</span>
            <span className="rt-rows-label-short">{t("routes.rowsCompactShort")}</span>
          </button>
          {
            <button
              type="button"
              className="rt-focus-toggle"
              aria-pressed={focusOpen}
              onClick={() => setFocusOpen(!focusOpen)}
            >
              {t("routes.focus")}
              {focus.length > 0 && <em>{focus.length}</em>}
            </button>
          }
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="rt-icon"
                  aria-label={t(allExpanded ? "routes.collapseAll" : "routes.expandAll")}
                  onClick={() => {
                    setExpanded({});
                    setAllExpanded(!allExpanded);
                    setOpen(null);
                  }}
                >
                  {allExpanded ? (
                    <ChevronsDownUpIcon size={16} />
                  ) : (
                    <ChevronsUpDownIcon size={16} />
                  )}
                </button>
              </TooltipTrigger>
              <TooltipContent>
                {t(allExpanded ? "routes.collapseAll" : "routes.expandAll")}
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
          <button
            type="button"
            className="rt-icon"
            aria-label={t("routes.help")}
            aria-expanded={help}
            onClick={() => setHelp(!help)}
          >
            <CircleHelpIcon size={16} />
          </button>
        </div>
      </div>
      <div className="rt-legend rt-legend-always" aria-label={t("routes.legend")}>
        {[
          "running",
          "user",
          "failed",
          "ready",
          "held",
          "queued",
          "stopped",
          "scheduled",
          "shelved",
          "blocked",
        ].map((state) => {
          const count = visibleTasks.filter((task) => stateOf(task) === state).length;
          if (!count && ["stopped", "scheduled", "shelved", "blocked"].includes(state)) return null;
          return (
            <span key={state} className={count ? "" : "zero"}>
              <i className={`rt-symbol rt-${state}`} />
              {stateName(state)} <b>{count}</b>
            </span>
          );
        })}
        <span>
          <i className="rt-line-key done" />
          {t("visual.donePath")}
        </span>
        <span>
          <i className="rt-line-key queued" />
          {t("sessions.taskState.queued")}
        </span>
        <span>
          <i className="rt-line-key running" />
          {t("visual.runningPath")}
        </span>
      </div>
      {help && (
        <section className="rt-help" aria-label={t("routes.help")}>
          <b>
            {t(mode === "order" ? "routes.orderHelpTitle" : "routes.timeHelpTitle", {
              level: t(`routes.${level}`),
            })}
          </b>
          <p>
            {t(mode === "order" ? "routes.orderHelp" : "routes.timeHelp", {
              hours: boardHours,
              station: lodStation,
              phase: lodPhase,
            })}
          </p>
          <p>{t("routes.scopeHelp")}</p>
          <p>{t("routes.gestureHelp")}</p>
        </section>
      )}
      {focusOpen && (
        <TaskBoardRouteFocus
          groups={groups}
          selected={focus}
          sourceName={sourceName}
          sourceColor={sourceColor}
          onClose={() => setFocusOpen(false)}
          onChange={(ids) => {
            onFocus(ids);
            setSourcePage(0);
            setOpen(null);
          }}
        />
      )}
      {pinsOpen && (
        <TaskBoardRoutePins
          groups={groups}
          pins={pins}
          sourceName={sourceName}
          onClose={() => setPinsOpen(false)}
          onChange={(next: RoutePins) => {
            updateSettings({ pins: next });
            setOpen(null);
          }}
        />
      )}
      {mode === "time" && (
        <div
          ref={overviewRef}
          className="rt-overview"
          role="region"
          tabIndex={0}
          aria-label={t("routes.overview")}
          onClickCapture={(event) => {
            if (dragged.current) {
              event.preventDefault();
              event.stopPropagation();
              dragged.current = false;
            }
          }}
          onPointerDown={(event) => pointerDown(event, "overview")}
          onPointerMove={pointerMove}
          onPointerUp={pointerEnd}
          onPointerCancel={pointerEnd}
          onKeyDown={(event) => {
            if (["ArrowLeft", "ArrowRight", "+", "-"].includes(event.key)) {
              event.preventDefault();
              mapKey(event.key);
            }
          }}
        >
          <svg width="100%" height="52" aria-hidden="true">
            {overview.map((bucket) => (
              <rect
                key={bucket.from}
                x={((bucket.from - oldest) / (now - oldest)) * width}
                y={32 - Math.max(2, Math.sqrt(bucket.count / overviewMax) * 30)}
                width={Math.max(1, width / 240 - 0.6)}
                height={bucket.count ? Math.max(2, Math.sqrt(bucket.count / overviewMax) * 30) : 0}
                rx="1"
              />
            ))}
            {overviewAxis.ticks.flatMap((date) => {
              const tx = ((+date - oldest) / (now - oldest)) * width;
              const label = tickText(date, overviewAxis.step);
              const edge = Math.max(22, Math.ceil(measureLabel(label, 11, 400) / 2) + 4);
              if (tx <= edge || tx >= width - edge) return [];
              return [
                <text key={+date} x={tx} y="48">
                  {label}
                </text>,
              ];
            })}
          </svg>
          <div
            className="rt-overview-window"
            style={{
              left: Math.min(
                Math.max(0, ((view.from - oldest) / (now - oldest)) * width),
                Math.max(
                  0,
                  width -
                    Math.min(
                      width,
                      Math.max(
                        24,
                        ((Math.min(now, view.to) - Math.max(oldest, view.from)) / (now - oldest)) *
                          width,
                      ),
                    ),
                ),
              ),
              width: Math.min(
                width,
                Math.max(
                  24,
                  ((Math.min(now, view.to) - Math.max(oldest, view.from)) / (now - oldest)) * width,
                ),
              ),
            }}
          >
            {(["left", "right"] as const).map((edge) => (
              <span
                key={edge}
                data-edge={edge}
                className={`rt-grip ${edge}`}
                role="slider"
                tabIndex={0}
                aria-label={t(edge === "left" ? "routes.windowStart" : "routes.windowEnd")}
                aria-valuemin={edge === "left" ? oldest : view.from + MIN_SPAN}
                aria-valuemax={edge === "left" ? view.to - MIN_SPAN : now + DAY}
                aria-valuenow={edge === "left" ? view.from : view.to}
                onKeyDown={(event) => {
                  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
                    event.preventDefault();
                    event.stopPropagation();
                    const delta =
                      (event.key === "ArrowLeft" ? -1 : 1) * (view.to - view.from) * 0.1;
                    moveWindow(
                      edge === "left"
                        ? { from: Math.min(view.from + delta, view.to - MIN_SPAN), to: view.to }
                        : { from: view.from, to: Math.max(view.to + delta, view.from + MIN_SPAN) },
                    );
                  }
                }}
              />
            ))}
          </div>
        </div>
      )}
      <div
        ref={mapRef}
        className={`rt-map rt-${mode}${phone ? " rt-phone" : ""}`}
        role="region"
        aria-label={t("view.routes")}
        tabIndex={0}
        data-window-from={view.from}
        data-window-to={view.to}
        onPointerDown={(event) => pointerDown(event, "map")}
        onPointerMove={pointerMove}
        onPointerUp={pointerEnd}
        onPointerCancel={pointerEnd}
        onClickCapture={(event) => {
          if (dragged.current) {
            event.preventDefault();
            event.stopPropagation();
            dragged.current = false;
          }
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape" && !event.defaultPrevented) {
            const { hover, hub } = hoverStore.get();
            if (open || hover || hub) {
              event.preventDefault();
              setOpen(null);
              hoverStore.set({ hover: null, hub: null });
            }
          }
          if (
            mode === "time" &&
            event.target === event.currentTarget &&
            ["ArrowLeft", "ArrowRight", "+", "-", "0"].includes(event.key)
          ) {
            event.preventDefault();
            mapKey(event.key);
          }
        }}
      >
        {mode === "time" && (
          <div ref={axisRef} className="rt-axis">
            <div ref={axisTrackRef} className="rt-axis-track">
              {axisTicks.map(({ date, pos, major, label }) => (
                <span
                  className={`${major ? "major" : ""} ${+date > now ? "future" : ""}`}
                  key={+date}
                  style={{ left: pos }}
                >
                  {label}
                </span>
              ))}
              {nowOn && (
                <span className="rt-now-chip" style={{ left: nowX }}>
                  {nowLabel}
                </span>
              )}
            </div>
            {!nowOn && (
              <button
                className="rt-back-now"
                type="button"
                onClick={() => {
                  easeFrom.current = view;
                  setView(null);
                  setOpen(null);
                }}
              >
                {t("routes.backNow")}
              </button>
            )}
          </div>
        )}
        {mode === "order" && phone ? (
          <div className="rt-phone-order">
            {model.lanes
              .filter((lane) => lane.header)
              .map((band) => (
                <section key={band.id} style={badgeStyle(band.color)}>
                  <button
                    type="button"
                    className="rt-phone-source"
                    aria-expanded={!band.collapsed}
                    onClick={() => changeSource(band)}
                  >
                    <ChevronDownIcon size={15} />
                    <i className="rt-bullet round">{band.badge}</i>
                    <span>
                      <b>{band.name}</b>
                      <small>
                        {t("board.tasks", { count: band.count ?? band.tasks.length })}
                        {" · "}
                        {band.summary}
                      </small>
                    </span>
                  </button>
                  {!band.collapsed &&
                    model.lanes
                      .filter((lane) => lane.source === band.source && !lane.header && !lane.pager)
                      .map((lane) => {
                        const sorted = [
                            ...lane.tasks.filter(routeAttention),
                            ...lane.tasks.filter((task) => !routeAttention(task)).reverse(),
                          ],
                          page = Math.min(
                            phonePages[lane.id] ?? 0,
                            Math.max(0, Math.ceil(sorted.length / 8) - 1),
                          );
                        return (
                          <section
                            key={lane.id}
                            className="rt-phone-lane"
                            style={badgeStyle(lane.color)}
                          >
                            <h3>
                              <i className="rt-bullet">{lane.badge}</i>
                              {lane.name}
                              <small>{t("board.tasks", { count: lane.tasks.length })}</small>
                            </h3>
                            <ol>
                              {sorted.slice(page * 8, (page + 1) * 8).map((task) => (
                                <Fragment key={taskIdentity(task)}>
                                  <li>
                                    <button
                                      aria-label={taskTitle(task)}
                                      data-route-task={task.uid}
                                      type="button"
                                      onClick={(event) => selectTask(task, event.currentTarget)}
                                    >
                                      <PhoneStation stateOf={stateOf} task={task} />
                                      <span>
                                        <b>{taskTitle(task)}</b>
                                        <small>
                                          {stateName(stateOf(task))}
                                          {!routeQueued(task) &&
                                          !["running", "user"].includes(stateOf(task)) &&
                                          moment(task)
                                            ? ` · ${boardMoment(moment(task)!)}`
                                            : ""}
                                          {!!relationCounts.get(taskIdentity(task))?.outgoing &&
                                            ` · ${t("routes.connectedTo", { count: relationCounts.get(taskIdentity(task))!.outgoing })}`}
                                          {!!relationCounts.get(taskIdentity(task))?.incoming &&
                                            ` · ${t("routes.connectedFrom", { count: relationCounts.get(taskIdentity(task))!.incoming })}`}
                                        </small>
                                      </span>
                                    </button>
                                  </li>
                                </Fragment>
                              ))}
                            </ol>
                            <BoardPager
                              page={page}
                              pages={Math.ceil(sorted.length / 8)}
                              total={sorted.length}
                              onChange={(value) =>
                                setPhonePages((current) => ({ ...current, [lane.id]: value }))
                              }
                            />
                          </section>
                        );
                      })}
                  {!band.collapsed &&
                    model.lanes
                      .filter((lane) => lane.source === band.source && lane.pager)
                      .map((lane) => <Fragment key={lane.id}>{groupPager(lane)}</Fragment>)}
                </section>
              ))}
          </div>
        ) : (
          <div
            className="rt-scene"
            style={{ height: model.height + (scheduledVisible.length ? (phone ? 96 : 88) : 0) }}
          >
            <svg
              ref={svgRef}
              className={`rt-svg${openEdge ? " rt-edge-focus" : ""}${currentEdge(model.edges, hoverStore.get().hover?.edge) ? " rt-edge-hover" : ""}`}
              width={width}
              height={model.height + (scheduledVisible.length ? (phone ? 96 : 88) : 0)}
              aria-label={t("routes.map")}
            >
              {mode === "time" && nowOn && view.to - view.from <= 2 * DAY && (
                <rect
                  className="rt-future-bg"
                  x={x(now)}
                  y={0}
                  width={Math.max(0, right - x(now) + 14)}
                  height="100%"
                />
              )}
              {shading.map((band) => (
                <rect
                  key={band.from}
                  className="rt-day-band"
                  x={band.from}
                  width={band.to - band.from}
                  height="100%"
                />
              ))}
              {rays.map(({ edge, ends }, i) => (
                <g className="rt-rays" key={edge.id}>
                  {ends.map(
                    ({ path, start, end, tip, arrow, label, x: labelX, y: labelY }, side) => {
                      const id = `${gradientPrefix}-${i}-${side}`;
                      return (
                        <g key={id}>
                          <linearGradient
                            id={id}
                            gradientUnits="userSpaceOnUse"
                            x1={start.x}
                            y1={start.y}
                            x2={end.x}
                            y2={end.y}
                          >
                            <stop stopColor={edge.from.color} />
                            <stop offset="1" stopColor={edge.from.color} stopOpacity={0} />
                          </linearGradient>
                          <path
                            className="rt-connection rt-ray"
                            d={path}
                            stroke={`url(#${id})`}
                            strokeDasharray={
                              edge.relations.every((r) => r.kind === "dependency")
                                ? "7 5"
                                : undefined
                            }
                          />
                          <path
                            transform={`translate(${tip.x} ${tip.y}) rotate(${arrow})`}
                            d="M-4 -4 L1 0 L-4 4"
                            fill="none"
                            stroke={edge.from.color}
                            strokeWidth={2}
                          />
                          <text x={labelX} y={labelY} className="rt-ray-name" textAnchor="middle">
                            {label}
                          </text>
                        </g>
                      );
                    },
                  )}
                </g>
              ))}
              {mode === "time" &&
                ticks.map((date) => (
                  <line
                    key={+date}
                    x1={x(+date)}
                    x2={x(+date)}
                    y1="0"
                    y2={model.height}
                    className={`rt-grid${axis.step < DAY ? (date.getHours() === 0 ? " major" : "") : date.getDate() === 1 ? " major" : ""}`}
                  />
                ))}
              {mode === "time" && nowOn && (
                <line x1={x(now)} x2={x(now)} y1="0" y2="100%" className="rt-now" />
              )}
              {model.edges
                .filter((edge) => !edge.long && !edge.hub)
                .map((edge) => (
                  <g key={edge.id}>
                    <path d={edge.path} fill="none" stroke="var(--card-solid)" strokeWidth="9" />
                    <path
                      className="rt-connection"
                      d={edge.path}
                      stroke={edge.from.color}
                      strokeWidth={
                        edge.relations.every((relation) => relation.kind === "parent") ? 3 : 4.5
                      }
                      strokeDasharray={
                        edge.relations.every((relation) => relation.kind === "dependency")
                          ? "10 8"
                          : undefined
                      }
                    />
                  </g>
                ))}
              {model.lanes.map((lane) => (
                <g key={lane.id}>
                  {mode === "time" &&
                    lane.nodes.some((node) => !node.queued && !node.density) &&
                    (() => {
                      // Wrapped rows below carry only waiting stations; the rail runs on the first.
                      const past = lane.nodes.filter(
                        (node) => !node.queued && !node.density && node.top === lane.top,
                      );
                      const earliest = lane.historyStart ?? Infinity;
                      return (
                        <line
                          className="rt-rail"
                          x1={earliest < view.from ? gutter : past[0].x}
                          x2={past.at(-1)!.x1}
                          y1={past[0].y}
                          y2={past[0].y}
                          stroke={lane.color}
                          strokeWidth={lane.collapsed ? 7 : level === "station" ? 11 : 9}
                          strokeLinecap="round"
                        />
                      );
                    })()}
                  {lane.nodes
                    .slice(1)
                    .filter((node) => !node.density && (mode === "order" || node.queued))
                    .map((node) => (
                      <line
                        key={node.id}
                        className="rt-rail"
                        x1={(() => {
                          const previous = lane.nodes[lane.nodes.indexOf(node) - 1];
                          return previous?.top === node.top ? previous.x1 : node.x;
                        })()}
                        x2={node.x}
                        y1={node.y}
                        y2={node.y}
                        stroke={node.color}
                        strokeWidth={node.queued ? 4 : lane.collapsed ? 7 : 11}
                        strokeDasharray={node.queued ? "1 10" : undefined}
                        strokeLinecap="round"
                      />
                    ))}
                  {lane.nodes
                    .filter((node) => node.density)
                    .map((node) => (
                      <rect
                        key={node.id}
                        x={node.x}
                        y={node.y - node.height / 2}
                        width={Math.max(1, node.x1 - node.x - 0.8)}
                        height={node.height}
                        fill={node.color}
                      />
                    ))}
                  {lane.nodes.some((node) => node.density) && (
                    <line
                      x1={lane.nodes[0].x}
                      x2={lane.nodes.at(-1)!.x1}
                      y1={lane.nodes[0].y}
                      y2={lane.nodes[0].y}
                      stroke={lane.color}
                      strokeWidth={2.5}
                      opacity={0.4}
                    />
                  )}
                  {flows
                    .filter((flow) => flow.lane === lane.id)
                    .map((flow) => (
                      <line
                        key={flow.id}
                        className="rt-flow"
                        x1={flow.x1}
                        x2={flow.x2}
                        y1={flow.y}
                        y2={flow.y}
                        stroke="var(--card-solid)"
                        strokeWidth={2.5}
                        strokeDasharray="3 9"
                        strokeLinecap="round"
                      />
                    ))}
                </g>
              ))}
              {model.edges
                .filter((edge) => !edge.hub && !edge.long && edge.badge)
                .map((edge) => (
                  <g className="rt-edge-count" key={"count" + edge.id}>
                    <circle
                      cx={edge.badge!.x}
                      cy={edge.badge!.y}
                      r={9}
                      fill="var(--card-solid)"
                      stroke={edge.from.color}
                      strokeWidth={2}
                    />
                    <text x={edge.badge!.x} y={edge.badge!.y + 4} textAnchor="middle">
                      {edge.relations.length}
                    </text>
                  </g>
                ))}
              {model.edges
                .filter((edge) => !edge.hub && !edge.long)
                .map((edge) => hit(edge, edge.path, "short"))}
              {openHub &&
                model.edges
                  .filter((edge) => edge.hub && taskIdentity(edge.relations[0].from) === openHub)
                  // The last SVG hit path wins. Keep nearer destinations above collinear links.
                  .sort((a, b) => hubLength(b) - hubLength(a))
                  .map((edge) => hit(edge, edge.path, "short"))}
              {rays.map(({ edge, ends }) => (
                <Fragment key={edge.id}>
                  {ends.map((end, i) => hit(edge, end.path, String(i)))}
                </Fragment>
              ))}
            </svg>
            <RouteHighlights
              store={hoverStore}
              nodes={model.nodes}
              edges={model.edges}
              hubs={hubs}
              openEdge={openEdge && (currentEdge(model.edges, openEdge.relations[0]?.id) ?? null)}
              openHub={openHub}
              width={width}
              height={model.height + (scheduledVisible.length ? (phone ? 96 : 88) : 0)}
            />
            {model.lanes.map((lane) => (
              <div
                key={lane.id}
                className={`rt-lane${lane.header ? " rt-source" : ""}${lane.header && !lane.collapsed ? " thin" : ""}${lane.quiet ? " quiet" : ""}`}
                style={
                  {
                    ...badgeStyle(lane.color),
                    "--rt-band-color": sourceColor(lane.source),
                    top: lane.top,
                    height: lane.height,
                  } as CSSProperties
                }
              >
                {lane.quiet ? (
                  quietButton(lane)
                ) : lane.pager ? (
                  groupPager(lane)
                ) : (
                  <div className="rt-lane-heading">
                    {lane.header ? (
                      <button
                        type="button"
                        aria-expanded={!lane.collapsed}
                        onClick={() => changeSource(lane)}
                      >
                        <ChevronDownIcon size={14} className={lane.collapsed ? "-rotate-90" : ""} />
                        <i className="rt-bullet round">{lane.badge}</i>
                        <span>
                          <b>{lane.name}</b>
                          <small>
                            <span>
                              {t("board.tasks", { count: lane.count ?? lane.tasks.length })}
                            </span>
                            <span className="rt-summary">
                              {lane.tasks.filter((task) => stateOf(task) === "running").length >
                                0 && (
                                <em className="running">
                                  {t("sessions.taskState.running")}{" "}
                                  {lane.tasks.filter((task) => stateOf(task) === "running").length}
                                </em>
                              )}
                              {lane.tasks.filter((task) => stateOf(task) === "user").length > 0 && (
                                <em className="user">
                                  {t("sessions.taskState.user")}{" "}
                                  {lane.tasks.filter((task) => stateOf(task) === "user").length}
                                </em>
                              )}
                            </span>
                          </small>
                        </span>
                      </button>
                    ) : (
                      <>
                        <i className="rt-bullet">{lane.badge}</i>
                        <span>
                          <h3>{lane.name || t("group.default")}</h3>
                          <small>
                            {t("board.tasks", { count: lane.count ?? lane.tasks.length })}
                          </small>
                        </span>
                      </>
                    )}
                  </div>
                )}
              </div>
            ))}
            <div className="rt-plot" ref={plotRef}>
              {model.nodes.map((node) => (
                <Fragment
                  key={node.density ? node.id : JSON.stringify(node.tasks.map(taskIdentity))}
                >
                  {node.density ? (
                    <button
                      type="button"
                      className="rt-density-hit"
                      style={{
                        left: node.x,
                        top: node.y - 22,
                        width: Math.max(5, node.x1 - node.x),
                        height: 44,
                      }}
                      aria-label={t("routes.densityCount", {
                        count: node.density.count,
                        from: boardMoment(node.density.from),
                        to: boardMoment(node.density.to),
                      })}
                      onMouseEnter={(event) =>
                        showHover({ node: nodeKey(node) }, event.currentTarget)
                      }
                      onMouseLeave={() => hoverStore.set({ hover: null })}
                      onClick={(event) => openNode(node, event.currentTarget)}
                    />
                  ) : (
                    <>
                      <button
                        type="button"
                        className={`rt-stop${node.tasks.some((task) => marks.changed.has(taskIdentity(task))) ? " rt-changed" : ""}${node.tasks.every((task) => marks.added.has(taskIdentity(task))) ? " rt-new" : ""}`}
                        data-route-task={node.tasks.length === 1 ? node.tasks[0].uid : undefined}
                        data-route-members={JSON.stringify(node.tasks.map(taskIdentity))}
                        title={nodeLabel(node)}
                        style={{
                          left: (node.x + node.x1) / 2,
                          top: node.y,
                          ...badgeStyle(node.color),
                        }}
                        aria-label={
                          node.tasks.length > 1
                            ? t("routes.openCluster", { count: node.tasks.length })
                            : nodeLabel(node)
                        }
                        onMouseEnter={(event) => {
                          showHover({ node: nodeKey(node) }, event.currentTarget);
                          if (
                            node.tasks.length === 1 &&
                            hubs.get(taskIdentity(node.tasks[0]))?.size
                          )
                            hoverStore.set({ hub: taskIdentity(node.tasks[0]) });
                        }}
                        onMouseLeave={() => {
                          hoverStore.set({ hover: null, hub: null });
                        }}
                        onFocus={(event) => showHover({ node: nodeKey(node) }, event.currentTarget)}
                        onBlur={() => hoverStore.set({ hover: null })}
                        onClick={(event) => openNode(node, event.currentTarget)}
                      >
                        <Station
                          stateOf={stateOf}
                          tasks={node.tasks}
                          extent={node.x1 - node.x}
                          time={mode === "time"}
                        />
                      </button>
                      {node.label && (
                        <span
                          className={`rt-label${node.hub ? " hub" : ""} rt-label-${node.tasks.length === 1 ? stateOf(node.tasks[0]) : "cluster"}`}
                          style={{ left: node.label.x, top: node.label.y, width: node.label.width }}
                        >
                          <b>
                            {node.lines?.map((line, index) => (
                              <Fragment key={line}>
                                {index > 0 && <br />}
                                {line}
                              </Fragment>
                            ))}
                          </b>
                          {node.sub && <small>{node.sub}</small>}
                        </span>
                      )}
                      {node.hub &&
                        node.tasks
                          .filter((task) => hubs.has(taskIdentity(task)))
                          .map((parent, index) => (
                            <button
                              type="button"
                              key={taskIdentity(parent)}
                              className="rt-hub-badge"
                              style={{
                                left: Math.min(width - 32, node.x + 16) - index * 32,
                                top: node.y - 25,
                              }}
                              aria-label={t("routes.hubCount", {
                                count: hubs.get(taskIdentity(parent))!.size,
                              })}
                              onMouseEnter={() => hoverStore.set({ hub: taskIdentity(parent) })}
                              onMouseLeave={() => hoverStore.set({ hub: null })}
                              onFocus={() => hoverStore.set({ hub: taskIdentity(parent) })}
                              onBlur={() => hoverStore.set({ hub: null })}
                              aria-expanded={openHub === taskIdentity(parent)}
                              onClick={(event) => {
                                setOpen(null);
                                panel?.open(parent, event.currentTarget);
                                hoverStore.set({ hover: null, hub: null });
                              }}
                            >
                              {hubs.get(taskIdentity(parent))!.size}
                            </button>
                          ))}
                    </>
                  )}
                </Fragment>
              ))}
            </div>
            {scheduledVisible.length > 0 && (
              <div className="rt-future" style={{ top: model.height, height: phone ? 96 : 88 }}>
                <div className="rt-lane-heading">
                  <i className="rt-bullet round">{"◆"}</i>
                  <span>
                    <b>{t("routes.scheduledTitle")}</b>
                    <small>{t("routes.items", { count: scheduledVisible.length })}</small>
                  </span>
                </div>
                <svg className="rt-svg" width={width} height={phone ? 96 : 88} aria-hidden="true">
                  <line
                    x1={x(now)}
                    x2={Math.max(...scheduledVisible.map((item) => x(item.at)))}
                    y1={(phone ? 96 : 88) / 2 + (phone ? 8 : 7)}
                    y2={(phone ? 96 : 88) / 2 + (phone ? 8 : 7)}
                    stroke="var(--muted-foreground)"
                    strokeWidth={2.5}
                  />
                </svg>
                {scheduleGroups.map((items) => {
                  const first = x(items[0].at),
                    last = Math.max(x(items.at(-1)!.at), first + (items.length > 1 ? 2 : 0)),
                    center = (first + last) / 2,
                    cy = (phone ? 96 : 88) / 2 + (phone ? 8 : 7);
                  return (
                    <Fragment key={items[0].id}>
                      <details className="rt-future-cluster" style={{ left: center, top: cy }}>
                        <summary
                          aria-label={
                            items.length > 1
                              ? t("routes.futureCount", { count: items.length })
                              : items[0].label
                          }
                        >
                          {items.length > 1 ? (
                            <span className="rt-capsule" style={{ width: last - first + 29 }}>
                              {items.length}
                            </span>
                          ) : (
                            <span className="rt-symbol rt-scheduled" />
                          )}
                        </summary>
                        <ul>
                          {items.map((item) => (
                            <li key={item.id}>
                              {item.native ? (
                                <Link to={`/tasks/${encodeURIComponent(item.id)}`}>
                                  {item.label}
                                </Link>
                              ) : item.task ? (
                                <button
                                  type="button"
                                  data-route-task={item.task.uid}
                                  onClick={(event) => selectTask(item.task!, event.currentTarget)}
                                >
                                  {item.label}
                                </button>
                              ) : (
                                <b>{item.label}</b>
                              )}
                              <small>
                                {boardMoment(item.at)}
                                {" · "}
                                {item.sourceLabel}
                              </small>
                            </li>
                          ))}
                        </ul>
                      </details>
                      {scheduleLabels.find((node) => node.id === items[0].id)?.label &&
                        (() => {
                          const node = scheduleLabels.find((label) => label.id === items[0].id)!;
                          return (
                            <span
                              className="rt-label"
                              style={{
                                left: node.label!.x,
                                top: node.label!.y - model.height,
                                width: node.label!.width,
                              }}
                            >
                              <b>
                                {node.lines!.map((line, index) => (
                                  <Fragment key={line}>
                                    {index > 0 && <br />}
                                    {line}
                                  </Fragment>
                                ))}
                              </b>
                              <small>{node.sub}</small>
                            </span>
                          );
                        })()}
                    </Fragment>
                  );
                })}
              </div>
            )}
            {renderPanel()}
            {connection && openEdge && (
              <Popover
                open
                onOpenChange={(visible) => {
                  if (!visible) setConnection(null);
                }}
              >
                <PopoverAnchor
                  className="absolute pointer-events-none"
                  style={{ left: connection.x, top: connection.y }}
                />
                <PopoverContent
                  aria-label={t("routes.relationTitle")}
                  side="bottom"
                  collisionPadding={10}
                  className="rt-connection-popover max-h-[min(55dvh,var(--radix-popover-content-available-height))] w-80 max-w-[calc(100vw-20px)] overflow-auto"
                  onEscapeKeyDown={(event) => {
                    event.stopPropagation();
                    connection.anchor.focus({ preventScroll: true });
                  }}
                  onCloseAutoFocus={(event) => event.preventDefault()}
                >
                  <header className="flex items-center justify-between gap-2">
                    <b>
                      {t(
                        openEdge.relations.length > 1
                          ? "routes.relationCount"
                          : "routes.relationTitle",
                        { count: openEdge.relations.length },
                      )}
                    </b>
                    <button
                      type="button"
                      aria-label={t("detail.close")}
                      onClick={() => {
                        setConnection(null);
                        connection.anchor.focus({ preventScroll: true });
                      }}
                    >
                      <XIcon size={16} />
                    </button>
                  </header>
                  <RelationFacts
                    relations={openEdge.relations}
                    onSelect={(task) => selectTask(task)}
                  />
                </PopoverContent>
              </Popover>
            )}
          </div>
        )}
        {!model.lanes.length && !scheduledVisible.length && (
          <div className="tb-empty">
            {tasks.length ? (
              <p>
                {t(
                  unfinished && !tasks.some(isOpenTask) ? "routes.unfinishedEmpty" : "search.empty",
                )}
              </p>
            ) : (
              <>
                <h2>{t("board.empty")}</h2>
                <Link to="/settings/general#task-board-settings">{t("sources.openSettings")}</Link>
              </>
            )}
          </div>
        )}
      </div>
      <BoardPager
        page={currentPage}
        pages={pageCount}
        total={sourceIds.length}
        onChange={(value) => {
          setSourcePage(value);
          setOpen(null);
        }}
      />
      {panel?.active &&
        panel.outlet &&
        createPortal(
          members ? (
            <HubChildren
              tasks={tasks}
              members={members}
              stateOf={stateOf}
              projectNames={projectNames}
              sourceNames={aliases}
              select={panel.select}
              position={panel.position}
            />
          ) : (
            <p>{t("sidePanel.missing")}</p>
          ),
          panel.outlet,
        )}
      {!phone && !openEdge && (
        <RouteTooltip store={hoverStore} nodes={model.nodes} edges={model.edges} tasks={tasks} />
      )}
    </div>
  );
}

type HoverStore = ReturnType<typeof createHoverStore>;
/** Pointer hover lives outside React state so hovering re-renders only the tooltip and highlights. */
function createHoverStore() {
  let state: { hover: Hover | null; hub: string | null } = { hover: null, hub: null };
  const listeners = new Set<() => void>();
  return {
    get: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    set(patch: Partial<typeof state>) {
      const next = { ...state, ...patch };
      if (next.hover === state.hover && next.hub === state.hub) return;
      state = next;
      listeners.forEach((listener) => listener());
    },
  };
}
const useHover = (store: HoverStore) => useSyncExternalStore(store.subscribe, store.get);
const hubLength = (edge: MapEdge) => Math.hypot(edge.to.x - edge.from.x, edge.to.y - edge.from.y);
/** Active connector, hub fan-out and their endpoint rings, drawn over the map. */
function RouteHighlights({
  store,
  nodes,
  edges,
  hubs,
  openEdge,
  openHub,
  width,
  height,
}: {
  store: HoverStore;
  nodes: MapNode[];
  edges: MapEdge[];
  hubs: Map<string, Set<string>>;
  openEdge: MapEdge | null;
  openHub: string | null;
  width: number;
  height: number;
}) {
  const { hover, hub } = useHover(store);
  const activeEdge = currentEdge(edges, hover?.edge) ?? openEdge,
    activeHub = (currentHub(nodes, hub) ? hub : null) ?? openHub;
  if (!activeEdge && !activeHub) return null;
  const ringed = activeEdge
    ? nodes.filter((node) => node.id === activeEdge.from.id || node.id === activeEdge.to.id)
    : nodes.filter((node) =>
        node.tasks.some((task) => hubs.get(activeHub!)?.has(taskIdentity(task))),
      );
  return (
    <svg className="rt-svg rt-highlights" width={width} height={height} aria-hidden="true">
      {activeEdge && (
        <path
          className={`rt-connection${activeEdge.long ? " rt-long" : ""} active`}
          d={activeEdge.path}
          strokeDasharray={
            activeEdge.relations.every((relation) => relation.kind === "dependency")
              ? "10 8"
              : undefined
          }
        />
      )}
      {!activeEdge &&
        edges
          .filter((edge) => edge.hub && taskIdentity(edge.relations[0].from) === activeHub)
          .map((edge) => {
            // Keep the count on the destination row, even when several paths share a trunk.
            const ratio = Math.min(0.5, 32 / hubLength(edge));
            const cx = edge.to.x + (edge.from.x - edge.to.x) * ratio;
            const cy = edge.to.y + (edge.from.y - edge.to.y) * ratio;
            return (
              <g key={edge.id} className="rt-hub-edge">
                <path d={edge.path} stroke={edge.from.color} />
                <circle cx={cx} cy={cy} r="10" stroke={edge.from.color} />
                <text x={cx} y={cy + 4} textAnchor="middle">
                  {edge.relations.length}
                </text>
              </g>
            );
          })}
      {ringed.map((node) => (
        <ellipse
          key={node.id}
          cx={(node.x + node.x1) / 2}
          cy={node.y}
          rx={(node.x1 - node.x) / 2 + 21}
          ry="21"
          className="rt-endpoint"
        />
      ))}
    </svg>
  );
}
function RouteTooltip({
  store,
  nodes,
  edges,
  tasks,
}: {
  store: HoverStore;
  nodes: MapNode[];
  edges: MapEdge[];
  tasks: BoardTask[];
}) {
  const { hover } = useHover(store);
  const edge = currentEdge(edges, hover?.edge),
    node = edge ? undefined : currentNode(nodes, hover?.node);
  const ref = useRef<HTMLDivElement>(null),
    [size, setSize] = useState({ width: 340, height: 240 });
  useLayoutEffect(() => {
    const rect = ref.current?.getBoundingClientRect();
    if (rect) setSize({ width: rect.width, height: rect.height });
  }, [hover, edge, node]);
  if (!hover || !(edge || node)) return null;
  return (
    <div
      ref={ref}
      role="tooltip"
      className="tb-session-hover rt-tooltip"
      style={{
        left: Math.max(8, Math.min(globalThis.innerWidth - size.width - 8, hover.x + 12)),
        top: Math.max(8, Math.min(globalThis.innerHeight - size.height - 8, hover.y)),
      }}
    >
      {edge ? (
        <>
          <b>
            {t(edge.relations.length > 1 ? "routes.relationCount" : "routes.relationTitle", {
              count: edge.relations.length,
            })}
          </b>
          <RelationFacts relations={edge.relations.slice(0, 4)} />
        </>
      ) : node?.density ? (
        <>
          <b>{t("routes.stops", { count: node.density.count })}</b>
          <p>
            {boardMoment(node.density.from)}
            {" — "}
            {boardMoment(node.density.to)}
          </p>
        </>
      ) : node?.tasks.length === 1 ? (
        <TaskBoardTaskHover task={node.tasks[0]} tasks={tasks} />
      ) : (
        <>
          <b>{t("routes.stops", { count: node?.tasks.length ?? 0 })}</b>
          <ul>
            {node?.tasks.slice(0, 6).map((task) => (
              <li key={taskIdentity(task)}>{taskTitle(task)}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
