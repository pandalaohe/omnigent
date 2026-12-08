import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { clipDisplayWidth } from "./taskBoardWidth";
import { EllipsisIcon, GripVerticalIcon, XIcon } from "lucide-react";
import {
  closestCenter,
  defaultAnnouncements,
  DndContext,
  DragOverlay,
  KeyboardSensor,
  MouseSensor,
  pointerWithin,
  TouchSensor,
  useDndContext,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
  type CollisionDetection,
  type KeyboardCoordinateGetter,
  type UniqueIdentifier,
} from "@dnd-kit/core";
import {
  arrayMove,
  SortableContext,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { taskIdentity, type BoardTask } from "./taskBoardData";
import { taskTitle } from "./TaskBoardDetail";
import type { MapGroup } from "./taskBoardRouteModel";
import type { RoutePins } from "./taskBoardRouteView";
import { t } from "./taskBoardText";

const pinZone = "route-pins";
const laneKey = (id: string) => `lane:${id}`;
const isLane = (id: string | number) => String(id).startsWith("lane:");
const pointerCollisions: CollisionDetection = (event) => {
  const hits = pointerWithin(event);
  if (hits.some(({ id }) => id === pinZone)) return [{ id: pinZone }];
  if (!isLane(event.active.id)) return [];
  return closestCenter({
    ...event,
    droppableContainers: event.droppableContainers.filter(({ id }) => isLane(id)),
  });
};

export function RouteDragControls({
  laneIds,
  onPin,
  onReorder,
  children,
}: {
  laneIds: string[];
  onPin: (kind: keyof RoutePins, id: string) => void;
  onReorder: (laneIds: string[], moved: string, over: string) => void;
  children: ReactNode;
}) {
  // The keyboard sensor may adjust the coordinates to scroll a container before dropping.
  const keyboardTarget = useRef<UniqueIdentifier | null>(null);
  const coordinates: KeyboardCoordinateGetter = useCallback(
    (event, { active, context }) => {
      if (!event.code.startsWith("Arrow")) return;
      event.preventDefault();
      if (event.code !== "ArrowUp" && event.code !== "ArrowDown") return;
      const { collisionRect, draggingNodeRect, droppableRects } = context;
      if (!collisionRect) return;
      const direction = event.code === "ArrowUp" ? -1 : 1;
      let target: UniqueIdentifier | undefined = direction < 0 ? pinZone : active;
      if (isLane(active)) {
        const targets: UniqueIdentifier[] = [
          pinZone,
          ...laneIds.map(laneKey).filter((id) => droppableRects.has(id)),
        ];
        target = targets[targets.indexOf(keyboardTarget.current ?? active) + direction];
      }
      if (target === undefined) return;
      const rect =
        target === active && !isLane(active) ? draggingNodeRect : droppableRects.get(target);
      if (!rect) return;
      keyboardTarget.current = target;
      return {
        x: rect.left + (rect.width - collisionRect.width) / 2,
        y: rect.top + (rect.height - collisionRect.height) / 2,
      };
    },
    [laneIds],
  );
  const collisionDetection: CollisionDetection = (event) => {
    if (event.pointerCoordinates) return pointerCollisions(event);
    const target = keyboardTarget.current ?? event.active.id;
    return event.droppableContainers.some(({ id }) => id === target) ? [{ id: target }] : [];
  };
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: coordinates }),
  );
  return (
    <DndContext
      sensors={sensors}
      collisionDetection={collisionDetection}
      onDragStart={() => {
        keyboardTarget.current = null;
      }}
      onDragCancel={() => {
        keyboardTarget.current = null;
      }}
      onDragEnd={({ activatorEvent, active, over }) => {
        const destination =
          activatorEvent instanceof KeyboardEvent ? keyboardTarget.current : over?.id;
        keyboardTarget.current = null;
        if (destination == null) return;
        const item = active.data.current;
        if (!item) return;
        if (destination === pinZone) {
          onPin(item.kind, item.id);
        } else if (item.kind === "groups") {
          const target = laneIds.find((id) => laneKey(id) === destination);
          if (target && target !== item.id) {
            const from = laneIds.indexOf(item.id);
            if (from !== -1)
              onReorder(arrayMove(laneIds, from, laneIds.indexOf(target)), item.id, target);
          }
        }
      }}
      accessibility={{
        announcements: {
          ...defaultAnnouncements,
          onDragEnd: ({ active, over }) =>
            over ? t("routes.dragAnnounce", { item: active.data.current?.label }) : undefined,
        },
      }}
    >
      <SortableContext items={laneIds.map(laneKey)} strategy={verticalListSortingStrategy}>
        {children}
      </SortableContext>
      <RouteDragPreview />
    </DndContext>
  );
}

function RouteDragPreview() {
  const { active } = useDndContext();
  const label = active?.data.current?.label;
  return createPortal(
    <DragOverlay dropAnimation={null}>
      {label && <span className="rt-drag-preview">{label}</span>}
    </DragOverlay>,
    document.body,
  );
}

export function RoutePinZone({ children }: { children?: ReactNode }) {
  const { setNodeRef, isOver } = useDroppable({ id: pinZone });
  return (
    <section
      ref={setNodeRef}
      className="rt-pin-zone"
      aria-label={t("routes.pinned")}
      data-over={isOver || undefined}
    >
      <strong>{t("routes.pinned")}</strong>
      {children && <div className="rt-route-stations">{children}</div>}
    </section>
  );
}

function PinMenu({
  pinned,
  label,
  onToggle,
}: {
  pinned: boolean;
  label: string;
  onToggle: () => void;
}) {
  const action = pinned ? "routes.unpin" : "routes.pin";
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button type="button" className="rt-drag-handle" aria-label={`${t(action)} · ${label}`}>
          <EllipsisIcon size={16} />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onSelect={onToggle}>{t(action)}</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

interface PinItemProps {
  id: string;
  label: string;
  pinned: boolean;
  onToggle: () => void;
}

export function SortableRouteLane({
  id,
  label,
  pinned,
  onToggle,
  children,
}: PinItemProps & { children: (actions: ReactNode) => ReactNode }) {
  const {
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    attributes,
    listeners,
    isDragging,
  } = useSortable({ id: laneKey(id), data: { kind: "groups", id, label } });
  return (
    <article
      ref={setNodeRef}
      className="rt-route-lane"
      data-dragging={isDragging || undefined}
      data-pinned={pinned || undefined}
      style={{
        transform: transform ? `translate3d(${transform.x}px, ${transform.y}px, 0)` : undefined,
        transition,
      }}
    >
      {children(
        <>
          <button
            type="button"
            ref={setActivatorNodeRef}
            {...attributes}
            {...listeners}
            className="rt-drag-handle"
            aria-label={`${t("routes.dragLane")} · ${label}`}
          >
            <GripVerticalIcon size={16} />
          </button>
          <PinMenu label={label} pinned={pinned} onToggle={onToggle} />
        </>,
      )}
    </article>
  );
}

export function RouteTaskPin({ id, label, pinned, onToggle }: PinItemProps) {
  const { setNodeRef, setActivatorNodeRef, attributes, listeners, isDragging } = useDraggable({
    id: `task:${id}`,
    data: { kind: "tasks", id, label },
  });
  const setGrip = useCallback(
    (node: HTMLButtonElement | null) => {
      setNodeRef(node);
      setActivatorNodeRef(node);
    },
    [setNodeRef, setActivatorNodeRef],
  );
  return (
    <span className="rt-task-actions">
      <button
        type="button"
        ref={setGrip}
        {...attributes}
        {...listeners}
        className="rt-drag-handle"
        data-dragging={isDragging || undefined}
        aria-label={`${t("routes.dragTask")} · ${label}`}
      >
        <GripVerticalIcon size={14} />
      </button>
      <PinMenu label={label} pinned={pinned} onToggle={onToggle} />
    </span>
  );
}

interface Choice {
  kind: "groups" | "tasks";
  id: string;
  label: string;
  hint: string;
  color: string;
  badge: string;
}
/** Search a task or group and pin it into the attention view; pinned rows unpin in place. */
export function TaskBoardRoutePins({
  groups,
  pins,
  onChange,
  sourceName,
  onClose,
}: {
  groups: MapGroup[];
  pins: RoutePins;
  onChange: (pins: RoutePins) => void;
  sourceName: (source: string) => string;
  onClose: () => void;
}) {
  const [query, setQuery] = useState(""),
    input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    input.current?.focus();
  }, []);
  const groupChoice = (group: MapGroup): Choice => ({
    kind: "groups",
    id: group.id,
    label: clipDisplayWidth(group.name || t("group.default")),
    hint: sourceName(group.source),
    color: group.color,
    badge: group.badge,
  });
  const taskChoice = (task: BoardTask, group: MapGroup): Choice => ({
    kind: "tasks",
    id: taskIdentity(task),
    label: taskTitle(task),
    hint: [
      task["omnigent.ai:key"] ? clipDisplayWidth(task["omnigent.ai:key"]) : undefined,
      group.name ? clipDisplayWidth(group.name) : undefined,
    ]
      .filter(Boolean)
      .join(" · "),
    color: group.color,
    badge: group.badge,
  });
  const needle = query.trim().toLowerCase();
  const pinned: Choice[] = [],
    found: Choice[] = [];
  for (const group of groups) {
    const choice = groupChoice(group);
    if (pins.groups.includes(group.id)) pinned.push(choice);
    else if (needle && (choice.label + choice.badge + choice.hint).toLowerCase().includes(needle))
      found.push(choice);
    for (const task of group.tasks) {
      const item = taskChoice(task, group);
      if (pins.tasks.includes(item.id)) pinned.push(item);
      else if (needle && (item.label + item.hint).toLowerCase().includes(needle)) found.push(item);
    }
  }
  const shown = found.slice(0, 24);
  const toggle = (choice: Choice) => {
    const list = pins[choice.kind];
    onChange({
      ...pins,
      [choice.kind]: list.includes(choice.id)
        ? list.filter((id) => id !== choice.id)
        : [...list, choice.id],
    });
  };
  const row = (choice: Choice, on: boolean) => (
    <label key={choice.kind + choice.id}>
      <input type="checkbox" checked={on} onChange={() => toggle(choice)} />
      <i className="rt-bullet" style={{ "--rt-color": choice.color } as CSSProperties}>
        {choice.badge}
      </i>
      <span>
        {choice.label}
        <small>{choice.hint}</small>
      </span>
    </label>
  );
  return (
    <section className="rt-focus rt-pins" aria-label={t("routes.pinsTitle")}>
      <header>
        <b>{t("routes.pinsTitle")}</b>
        <input
          ref={input}
          value={query}
          placeholder={t("routes.pinsPlaceholder")}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && shown[0]) {
              event.preventDefault();
              toggle(shown[0]);
            }
            if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              if (query) setQuery("");
              else onClose();
            }
          }}
        />
        <button
          type="button"
          className="rt-focus-close"
          aria-label={t("detail.close")}
          onClick={onClose}
        >
          <XIcon size={14} />
        </button>
      </header>
      <div className="rt-focus-list">
        {pinned.length > 0 && (
          <section>
            <h6>{t("routes.pinned", { count: pinned.length })}</h6>
            {pinned.map((choice) => row(choice, true))}
          </section>
        )}
        {needle && (
          <section>
            {shown.map((choice) => row(choice, false))}
            {!shown.length && <p>{t("routes.pinsEmpty")}</p>}
            {found.length > shown.length && (
              <p>{t("routes.pinsMore", { count: found.length - shown.length })}</p>
            )}
          </section>
        )}
      </div>
      <footer>{t("routes.pinsHint")}</footer>
    </section>
  );
}
