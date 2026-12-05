import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";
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
} from "@dnd-kit/core";
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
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
const collisionDetection: CollisionDetection = (event) => {
  const hits = pointerWithin(event);
  if (hits.some(({ id }) => id === pinZone)) return [{ id: pinZone }];
  if (!String(event.active.id).startsWith("lane:")) return [];
  return closestCenter({
    ...event,
    droppableContainers: event.droppableContainers.filter(({ id }) =>
      String(id).startsWith("lane:"),
    ),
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
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  return (
    <DndContext
      sensors={sensors}
      collisionDetection={collisionDetection}
      onDragEnd={({ active, over }) => {
        if (!over) return;
        const item = active.data.current;
        if (!item) return;
        if (over.id === pinZone) {
          onPin(item.kind, item.id);
        } else if (item.kind === "groups") {
          const target = laneIds.find((id) => laneKey(id) === over.id);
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

export function RoutePinZone() {
  const { setNodeRef, isOver } = useDroppable({ id: pinZone });
  return (
    <section
      ref={setNodeRef}
      className="rt-pin-zone"
      aria-label={t("routes.pinned")}
      data-over={isOver || undefined}
    >
      <strong>{t("routes.pinned")}</strong>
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
  const { setNodeRef, listeners, isDragging } = useDraggable({
    id: `task:${id}`,
    data: { kind: "tasks", id, label },
  });
  return (
    <span className="rt-task-actions">
      <button
        type="button"
        ref={setNodeRef}
        {...listeners}
        onKeyDown={undefined}
        tabIndex={-1}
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
    label: group.name || t("group.default"),
    hint: sourceName(group.source),
    color: group.color,
    badge: group.badge,
  });
  const taskChoice = (task: BoardTask, group: MapGroup): Choice => ({
    kind: "tasks",
    id: taskIdentity(task),
    label: taskTitle(task),
    hint: [task["omnigent.ai:key"], group.name].filter(Boolean).join(" · "),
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
