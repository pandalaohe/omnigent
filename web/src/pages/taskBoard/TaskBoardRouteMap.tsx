import { useMemo, useRef, useState, useLayoutEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  MinusIcon,
  PlusIcon,
  RotateCcwIcon,
} from "lucide-react";
import { Popover, PopoverTrigger, PopoverContent } from "@/components/ui/popover";
import { Close } from "radix-ui/popover";
import { readTaskBoard, taskIdentity, type BoardData, type BoardTask } from "./taskBoardData";
import { taskScopeGroupId, taskScopeProjectKey } from "./taskBoardTreeModel";
import { useBoardReadScope } from "./taskBoardRead";
import { useBoardCadence } from "./taskBoardPreferences";
import { DAY, HOUR, detailLevel } from "./taskBoardRouteData";
import {
  mapAxisTicks,
  mapGroups,
  mapRelations,
  mapScene,
  routeMoment,
  routeState,
  type MapLane,
  type MapNode,
} from "./taskBoardRouteModel";
import { boardSourceColors } from "./taskBoardVisual";
import { taskTitle } from "./TaskBoardDetail";
import { formatDate, t } from "./taskBoardText";
import type { TimelineTarget } from "./TaskBoardTimeline";
import type { BoardSession } from "./taskBoardNative";
import { clipDisplayWidth } from "./taskBoardWidth";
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

const spans = [12, 36, 72, 168, 720];
const displayKey = (task: BoardTask) =>
  task["omnigent.ai:sourceDisplay"]?.identity?.key || task["omnigent.ai:key"];
const title = (task: BoardTask) =>
  [...new Set([displayKey(task), taskTitle(task)].filter(Boolean))].join(" · ");
const target = (task: BoardTask) => ({ source: task["omnigent.ai:source"], uid: task.uid });
const momentLabel = (at: number, long: boolean) =>
  formatDate(
    at,
    long
      ? { month: "numeric", day: "numeric" }
      : { hour: "2-digit", minute: "2-digit", hourCycle: "h23" },
  );

function measureText() {
  const context =
    typeof document !== "undefined" && !navigator.userAgent.includes("jsdom")
      ? document.createElement("canvas").getContext("2d")
      : null;
  return (text: string, size: number, weight: number) => {
    if (!context) return text.length * size;
    context.font = `${weight} ${size}px system-ui, sans-serif`;
    return context.measureText(text).width;
  };
}

function Station({
  node,
  onSelectTask,
  sessions,
}: {
  node: MapNode;
  onSelectTask: MapProps["onSelectTask"];
  sessions: ReadonlyMap<string, BoardSession>;
}) {
  const task = node.tasks[0];
  const many = node.tasks.length > 1;
  const state = many ? "cluster" : routeState(task, sessions);
  const ref = useRef<HTMLButtonElement>(null);
  const caption = many ? t("routes.openCluster", { count: node.tasks.length }) : title(task);
  const select = (item: BoardTask) => {
    if (ref.current) ref.current.dataset.selectedTask = taskIdentity(item);
    ref.current?.focus({ preventScroll: true });
    onSelectTask(target(item));
  };
  const button = (
    <button
      type="button"
      ref={ref}
      className="rt-stop"
      data-state={state}
      style={{
        left: (node.x + node.x1) / 2,
        top: node.y,
        width: Math.max(44, node.x1 - node.x + 30),
        color: node.color,
      }}
      title={caption}
      aria-label={caption}
      data-route-task={many ? undefined : task.uid}
      data-route-members={JSON.stringify(node.tasks.map(taskIdentity))}
      onClick={many ? undefined : () => select(task)}
    >
      <span className="rt-marker">
        {many ? node.tasks.length : state === "failed" ? "!" : null}
      </span>
      {node.label && (
        <span
          className="rt-label"
          style={{
            left: `calc(50% + ${node.label.x - (node.x + node.x1) / 2}px)`,
            top: node.label.y - node.y + 22,
            width: node.label.width,
          }}
        >
          {node.lines?.join(" ")}
        </span>
      )}
    </button>
  );
  if (!many) return button;
  return (
    <Popover>
      <PopoverTrigger asChild>{button}</PopoverTrigger>
      <PopoverContent
        className="max-h-[60dvh] max-w-[90vw] overflow-auto"
        onCloseAutoFocus={(event) => event.preventDefault()}
      >
        <strong>{t("routes.clusterTitle")}</strong>
        {node.tasks.map((item) => (
          <Close key={taskIdentity(item)} asChild>
            <button
              type="button"
              className="min-h-11 shrink-0 text-left wrap-anywhere"
              onClick={() => select(item)}
            >
              {title(item)}
            </button>
          </Close>
        ))}
      </PopoverContent>
    </Popover>
  );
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
  const [zoom, setZoom] = useState(1);
  const [offset, setOffset] = useState(0);
  const [folded, setFolded] = useState<Set<string>>(() => new Set());
  const [compact, setCompact] = useState(true);
  const [width, setWidth] = useState(800);
  const host = useRef<HTMLDivElement>(null);
  const span = spans[zoom] * HOUR;
  const latest = now + Math.min(12 * HOUR, span / 3);
  const earliest = now - 365 * DAY + span;
  const end = Math.max(earliest, latest + offset);
  const start = end - span;
  const query = useRouteTasks();
  const phone = width <= 620;
  const gutter = phone ? 14 : 208;
  const x = (at: number) => gutter + ((at - start) / span) * (width - gutter - 14);
  const view = useMemo(() => ({ from: start, to: end }), [start, end]);
  const byId = useMemo(() => new Map(sessions.map((row) => [row.id, row])), [sessions]);
  const measure = useMemo(measureText, []);
  const axis = mapAxisTicks(view, width - gutter - 14, phone ? 80 : 98);
  const pan = (direction: number) =>
    setOffset(Math.min(0, Math.max(earliest, end + (direction * span) / 2) - latest));
  const reset = () => {
    setOffset(0);
    setZoom(1);
  };
  useLayoutEffect(() => {
    const element = host.current;
    if (!element) return;
    const resize = () => {
      if (element.clientWidth) setWidth(element.clientWidth);
    };
    resize();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const data = useMemo(() => {
    const activityOf = (task: BoardTask) => routeMoment(task, now, byId);
    const visible = (query.data?.tasks ?? []).filter((task) => {
      const at = activityOf(task);
      return (
        (project === null || taskScopeProjectKey(task) === project) &&
        (series === null || taskScopeGroupId(task) === series) &&
        at !== undefined &&
        at >= start &&
        at <= end &&
        !hiddenSources.includes(task["omnigent.ai:source"])
      );
    });
    const colors = boardSourceColors(visible);
    const groups = mapGroups(visible, [], {}, now);
    return { activityOf, colors, groups, relations: mapRelations(visible) };
  }, [query.data, project, series, now, start, end, byId, hiddenSources]);
  const scene = useMemo(() => {
    const lanes: MapLane[] = [];
    let top = 0;
    const bySource = new Map<string, typeof data.groups>();
    for (const group of data.groups) {
      const key = group.tasks[0]["omnigent.ai:project"] || "src:" + group.source;
      const list = bySource.get(key) ?? [];
      list.push(group);
      bySource.set(key, list);
    }
    for (const [id, groups] of bySource) {
      const source = groups[0].source;
      const name = projects.get(id) || projects.get("src:" + source) || source;
      const tasks = groups.flatMap((group) => group.tasks);
      lanes.push({
        id: "header:" + id,
        source,
        name,
        badge: name.slice(0, 1),
        tasks,
        header: true,
        nodes: [],
        color: data.colors.get(source) ?? "currentColor",
        height: 44,
        top,
      });
      top += 44;
      if (folded.has(id)) continue;
      for (const group of groups) {
        const height = phone ? 150 : compact ? 92 : 136;
        lanes.push({ ...group, nodes: [], top, height });
        top += height;
      }
    }
    const layout = mapScene(
      lanes,
      "time",
      view,
      width,
      now,
      detailLevel(span, 2, 31),
      data.relations,
      new Map(),
      {},
      (node) => ({
        lines: [
          node.tasks.length > 1
            ? t("routes.stops", { count: node.tasks.length })
            : clipDisplayWidth(title(node.tasks[0]), phone ? 14 : 24),
        ],
        sub: "",
      }),
      measure,
      { compact: true, activityOf: data.activityOf },
    );
    return { ...layout, height: top + layout.grown };
  }, [data, projects, folded, phone, compact, view, width, now, span, measure]);
  const changeFold = (id: string) =>
    setFolded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const [relation, setRelation] = useState<string>();
  const relations = useRef<HTMLDetailsElement>(null);
  const drag = useRef<number | undefined>(undefined);
  const focused = scene.edges.find((edge) => edge.id === relation);
  const incomplete = Object.keys(query.data?.sourceStates ?? {}).length > 0;
  const range =
    momentLabel(start, true) +
    " " +
    momentLabel(start, false) +
    " – " +
    momentLabel(end, true) +
    " " +
    momentLabel(end, false);
  return (
    <div
      ref={host}
      className="tb-route-map"
      data-phone={phone || undefined}
      role="region"
      aria-label={t("routes.map")}
    >
      <div className="rt-tools">
        <strong aria-live="polite">{range}</strong>
        <div>
          <button
            type="button"
            disabled={end <= earliest}
            title={t("tree.donePrevPage")}
            aria-label={t("tree.donePrevPage")}
            onClick={() => pan(-1)}
          >
            <ChevronLeftIcon />
          </button>
          <button
            type="button"
            disabled={!offset}
            title={t("tree.doneNextPage")}
            aria-label={t("tree.doneNextPage")}
            onClick={() => pan(1)}
          >
            <ChevronRightIcon />
          </button>
          <button
            type="button"
            disabled={zoom === spans.length - 1}
            title={t("routes.zoomOut")}
            aria-label={t("routes.zoomOut")}
            onClick={() => setZoom(zoom + 1)}
          >
            <MinusIcon />
          </button>
          <button
            type="button"
            disabled={!zoom}
            title={t("routes.zoomIn")}
            aria-label={t("routes.zoomIn")}
            onClick={() => setZoom(zoom - 1)}
          >
            <PlusIcon />
          </button>
          <button
            type="button"
            title={t("routes.reset")}
            aria-label={t("routes.reset")}
            onClick={reset}
          >
            <RotateCcwIcon />
          </button>
          {!phone && (
            <button type="button" aria-pressed={compact} onClick={() => setCompact(!compact)}>
              {t("routes.rowsCompact")}
            </button>
          )}
        </div>
      </div>
      <div
        className="rt-overview"
        aria-label={t("routes.timeWindow")}
        role="group"
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          if (event.target instanceof HTMLButtonElement) return;
          drag.current = event.clientX;
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerUp={(event) => {
          if (drag.current === undefined) return;
          const delta = event.clientX - drag.current;
          drag.current = undefined;
          const shift =
            Math.round(((delta / event.currentTarget.clientWidth) * span * 3) / HOUR) * HOUR;
          if (Math.abs(delta) > 4) setOffset(Math.min(0, Math.max(earliest, end + shift) - latest));
        }}
        onPointerCancel={() => {
          drag.current = undefined;
        }}
      >
        <div
          className="rt-window"
          style={{ left: Math.max(0, 100 * (2 / 3 + offset / (span * 3))) + "%" }}
        />
        {spans.map((hours, index) => (
          <button
            key={hours}
            type="button"
            aria-pressed={index === zoom}
            onClick={() => setZoom(index)}
          >
            {hours % 24 === 0
              ? t("routes.days", { count: hours / 24 })
              : t("routes.hours", { count: hours })}
          </button>
        ))}
      </div>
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
      ) : !query.data ? null : !scene.nodes.length && !scene.lanes.length ? (
        !incomplete && <p>{t("overview.timeline.noActivity")}</p>
      ) : (
        <>
          <div className="rt-axis">
            {axis.ticks
              .map(Number)
              .filter((at) => x(at) > 42 && x(at) < width - 42 && Math.abs(x(at) - x(now)) > 76)
              .map((at) => (
                <span key={at} style={{ left: x(at) }}>
                  {momentLabel(at, axis.step >= DAY)}
                </span>
              ))}
            {start <= now && now <= end && (
              <strong style={{ left: Math.min(width - 45, x(now)) }}>
                {t("routes.now")} {momentLabel(now, false)}
              </strong>
            )}
          </div>
          <div className="rt-plot" style={{ height: scene.height }}>
            <svg width={width} height={scene.height} aria-hidden="true">
              {axis.ticks.map(Number).map((at) => (
                <line key={at} x1={x(at)} x2={x(at)} y2="100%" className="rt-grid" />
              ))}
              {start <= now && now <= end && (
                <line x1={x(now)} x2={x(now)} y2="100%" className="rt-now" />
              )}
              {scene.edges.map((edge) => (
                <g key={edge.id}>
                  <path
                    className="rt-connection"
                    d={edge.path}
                    stroke={edge.from.color}
                    strokeWidth={focused === edge ? 6 : 3.5}
                    strokeDasharray={
                      edge.relations.every((r) => r.kind === "dependency") ? "10 7" : undefined
                    }
                  />
                  <path
                    d={edge.path}
                    className="rt-hit"
                    stroke="transparent"
                    strokeWidth="44"
                    onClick={() => {
                      setRelation(edge.id);
                      if (relations.current) {
                        relations.current.open = true;
                        const index = scene.edges.indexOf(edge);
                        const links =
                          relations.current.querySelectorAll<HTMLElement>(".rt-pair-group");
                        links[index]?.querySelector("button")?.focus();
                      }
                    }}
                  >
                    <title>
                      {edge.relations
                        .map((link) =>
                          t(`routes.direction.${link.kind}`, {
                            from: title(link.from),
                            to: title(link.to),
                          }),
                        )
                        .join(" · ")}
                    </title>
                  </path>
                </g>
              ))}
              {scene.lanes.map((lane) => {
                const first = lane.nodes[0],
                  last = lane.nodes.at(-1);
                return first && last ? (
                  <line
                    key={lane.id}
                    x1={first.x}
                    y1={first.y}
                    x2={last.x1}
                    y2={last.y}
                    stroke={lane.color}
                    strokeWidth="10"
                    strokeLinecap="round"
                  />
                ) : null;
              })}
            </svg>
            {scene.lanes.map((lane) =>
              lane.header ? (
                <button
                  key={lane.id}
                  type="button"
                  className="rt-project"
                  style={{ top: lane.top }}
                  aria-expanded={!folded.has(lane.id.slice(7))}
                  onClick={() => changeFold(lane.id.slice(7))}
                >
                  <ChevronDownIcon />
                  <i style={{ background: lane.color }} />
                  <b>{lane.name}</b>
                  <span>{t("routes.items", { count: lane.tasks.length })}</span>
                </button>
              ) : (
                <div
                  className="rt-group"
                  key={lane.id}
                  style={{ top: lane.top, height: lane.height, borderLeftColor: lane.color }}
                >
                  <span title={lane.name}>
                    <i style={{ background: lane.color }} />
                    {lane.name || t("tree.ungroupedSeries")}
                  </span>
                </div>
              ),
            )}
            {scene.nodes.map((node) => (
              <Station
                key={JSON.stringify(node.tasks.map(taskIdentity))}
                node={node}
                sessions={byId}
                onSelectTask={onSelectTask}
              />
            ))}
          </div>
          {scene.edges.length > 0 && (
            <details className="rt-relations" ref={relations}>
              <summary>
                {t("routes.relationTitle")}
                {" · "}
                {scene.edges.length}
              </summary>
              {scene.edges.map((edge) => (
                <div
                  key={JSON.stringify(edge.relations.map((link) => link.id))}
                  className="rt-pair-group"
                >
                  {edge.relations.map((link) => (
                    <div className="rt-pair" key={link.id}>
                      <button
                        type="button"
                        data-selected-task={taskIdentity(link.from)}
                        onClick={() => onSelectTask(target(link.from))}
                      >
                        {title(link.from)}
                      </button>
                      <button
                        type="button"
                        aria-pressed={focused === edge}
                        onClick={() => setRelation(focused === edge ? undefined : edge.id)}
                      >
                        {t(
                          `relation.${link.kind === "parent" ? "childTask" : link.kind === "include" ? "includes" : "dependency"}`,
                        )}{" "}
                        {"→"}
                      </button>
                      <button
                        type="button"
                        data-selected-task={taskIdentity(link.to)}
                        onClick={() => onSelectTask(target(link.to))}
                      >
                        {title(link.to)}
                      </button>
                    </div>
                  ))}
                </div>
              ))}
            </details>
          )}
        </>
      )}
    </div>
  );
}
