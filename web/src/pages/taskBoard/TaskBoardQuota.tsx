import {
  closestCenter,
  DndContext,
  KeyboardSensor,
  MouseSensor,
  TouchSensor,
  useSensor,
  useSensors,
  type Announcements,
  type DragEndEvent,
  type Modifier,
} from "@dnd-kit/core";
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { ArrowDownIcon, ArrowUpIcon, GripVerticalIcon } from "lucide-react";
import { useEffect, useMemo, useRef, type CSSProperties, type ReactNode } from "react";
import { DRAG_MOUSE_SENSOR_OPTIONS, DRAG_TOUCH_SENSOR_OPTIONS } from "@/lib/dragSensorOptions";
import type { UsageBoardPreferences } from "@/lib/usageContextPreferences";
import type { UsageAccountView, UsageWindowView } from "@/pages/usageBoard/usageBoardData";
import { onBoardAccounts } from "@/pages/usageBoard/usageBoardLayout";
import { QUOTA_ORDER_LIMIT } from "./taskBoardPreferences";
import { formatDate, formatNumber, t } from "./taskBoardText";

const isEligibleRailAccount = (account: UsageAccountView) =>
  account.state !== "disabled" && account.windows.length > 0;

/** Accounts shown in the Usage rail/order list: visible on the Usage board, enabled, and carrying windows. */
export function railEligibleAccounts(
  accounts: UsageAccountView[],
  board: UsageBoardPreferences,
): UsageAccountView[] {
  return onBoardAccounts(board, accounts).filter(isEligibleRailAccount);
}

export const quotaWindows = (account: UsageAccountView) =>
  account.windows.filter(
    (window) =>
      !window.past_reset &&
      !["paused", "stale"].includes(window.state) &&
      window.percent_used != null,
  );
export const quotaReading = (account: UsageAccountView) =>
  [...quotaWindows(account)].sort((a, b) => b.percent_used! - a.percent_used!)[0];
/** Readable accounts: the user's order first, then the rest by their fullest window. */
export function quotaAccounts(accounts: UsageAccountView[], order: string[]) {
  const live = accounts
    .filter(
      (account) =>
        account.freshness === "fresh" &&
        account.state !== "paused" &&
        account.state !== "disabled" &&
        quotaReading(account),
    )
    .sort((a, b) => quotaReading(b)!.percent_used! - quotaReading(a)!.percent_used!);
  return [
    ...order.flatMap((id) => live.filter((account) => account.id === id)),
    ...live.filter((account) => !order.includes(account.id)),
  ];
}
export const windowLabel = (window: UsageWindowView) =>
  window.window_minutes != null
    ? window.window_minutes >= 1440
      ? `${formatNumber(window.window_minutes / 1440)}d`
      : `${formatNumber(window.window_minutes / 60)}h`
    : window.label || window.id;
export const resetLabel = (window: UsageWindowView) =>
  window.resets_at == null
    ? undefined
    : formatDate(window.resets_at * 1000, {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
export const quotaPercent = (window: UsageWindowView) =>
  `${formatNumber(window.percent_used!, { maximumFractionDigits: 2 })}%`;
export function BoardMeter({ value, warm, hot }: { value: number; warm?: boolean; hot?: boolean }) {
  return (
    <i className={`tb-meter ${hot ? "hot" : warm ? "warm" : ""}`}>
      <u style={{ width: `${Math.max(0, Math.min(100, value))}%` }} />
    </i>
  );
}
/** Eligible accounts without a usable reading (not among `readable`). */
export function quotaUnreadable(accounts: UsageAccountView[], readable: UsageAccountView[]) {
  const ids = new Set(readable.map((account) => account.id));
  return accounts.filter((account) => !ids.has(account.id));
}
/** Merge an updated visible order back into saved slots; unread ids keep their slots. */
function mergeQuotaSlots(order: string[], shown: string[], next: string[]) {
  const visible = new Set(shown);
  const slots = [...order, ...shown.filter((item) => !order.includes(item))];
  let filled = 0;
  const result = slots.map((item) => (visible.has(item) ? next[filled++] : item));
  // Over the limit, unread ids give way from the end so the shown order always fits.
  for (let index = result.length - 1; result.length > QUOTA_ORDER_LIMIT && index >= 0; index--)
    if (!visible.has(result[index])) result.splice(index, 1);
  return result.slice(0, QUOTA_ORDER_LIMIT);
}
/** Move one shown account to `toId`'s slot. Ids not shown now (no reading) keep their saved slots. */
export function reorderQuotaOrder(order: string[], shown: string[], fromId: string, toId: string) {
  const from = shown.indexOf(fromId);
  const to = shown.indexOf(toId);
  const next = from >= 0 && to >= 0 && from !== to ? arrayMove(shown, from, to) : [...shown];
  return mergeQuotaSlots(order, shown, next);
}
/** Swap one shown account with its neighbour. Ids not shown now (no reading) keep their saved slots. */
export function moveQuotaOrder(order: string[], shown: string[], id: string, step: -1 | 1) {
  const from = shown.indexOf(id);
  const to = from + step;
  const target = from >= 0 && to >= 0 && to < shown.length ? shown[to] : id;
  return reorderQuotaOrder(order, shown, id, target);
}
const restrictToVerticalAxis: Modifier = ({ transform }) => ({ ...transform, x: 0 });
/** Shared drag-and-drop list wrapper for vertical quota account lists. */
export function QuotaSortableList({
  ids,
  names,
  disabled = false,
  onReorder,
  children,
}: {
  ids: string[];
  names: ReadonlyMap<string, string>;
  disabled?: boolean;
  onReorder: (fromId: string, toId: string) => void;
  children: ReactNode;
}) {
  const sensors = useSensors(
    useSensor(MouseSensor, DRAG_MOUSE_SENSOR_OPTIONS),
    useSensor(TouchSensor, DRAG_TOUCH_SENSOR_OPTIONS),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const namesRef = useRef(names);
  useEffect(() => {
    namesRef.current = names;
  }, [names]);
  const announcements = useMemo<Announcements>(() => {
    const labelOf = (id: string | number) => namesRef.current.get(String(id)) ?? String(id);
    return {
      onDragStart: ({ active }) => t("quota.dragStart", { name: labelOf(active.id) }),
      onDragOver: () => undefined,
      onDragEnd: ({ active, over }) =>
        over && active.id !== over.id
          ? t("quota.dragEnd", { name: labelOf(active.id) })
          : t("quota.dragCancel", { name: labelOf(active.id) }),
      onDragCancel: ({ active }) => t("quota.dragCancel", { name: labelOf(active.id) }),
    };
  }, []);
  const sortableDisabled = disabled || ids.length <= 1;
  const handleDragEnd = ({ active, over }: DragEndEvent) => {
    if (sortableDisabled || !over || active.id === over.id) return;
    const fromId = String(active.id);
    const toId = String(over.id);
    if (!ids.includes(fromId) || !ids.includes(toId)) return;
    onReorder(fromId, toId);
  };
  return (
    <DndContext
      sensors={sensors}
      collisionDetection={closestCenter}
      modifiers={[restrictToVerticalAxis]}
      accessibility={{
        announcements,
        container: typeof document !== "undefined" ? document.body : undefined,
      }}
      onDragEnd={handleDragEnd}
    >
      <SortableContext
        items={ids}
        strategy={verticalListSortingStrategy}
        disabled={sortableDisabled}
      >
        {children}
      </SortableContext>
    </DndContext>
  );
}
/** Bind one quota row to `@dnd-kit/sortable` using a dedicated activator handle. */
export function useQuotaSortable(id: string) {
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });
  const style: CSSProperties | undefined =
    transform || transition
      ? {
          transform: transform ? `translate3d(0, ${Math.round(transform.y)}px, 0)` : undefined,
          transition,
        }
      : undefined;
  return {
    setNodeRef,
    handleRef: setActivatorNodeRef,
    attributes,
    listeners,
    style,
    isDragging,
  };
}
type QuotaSortableResult = ReturnType<typeof useQuotaSortable>;
/** Accessible grip button driving mouse, touch, and keyboard drag-to-reorder. */
export function QuotaDragHandle({
  name,
  handleRef,
  attributes,
  listeners,
}: {
  name: string;
  handleRef: QuotaSortableResult["handleRef"];
  attributes: QuotaSortableResult["attributes"];
  listeners: QuotaSortableResult["listeners"];
}) {
  return (
    <button
      ref={handleRef}
      type="button"
      className="tb-quota-grip"
      aria-label={t("quota.dragHandle", { name })}
      {...attributes}
      {...listeners}
    >
      <GripVerticalIcon className="size-3.5" aria-hidden="true" />
    </button>
  );
}
/** The moved row re-renders in a new place; keep focus on its arrow, or the other one at an end. */
function keepFocus(button: HTMLButtonElement) {
  requestAnimationFrame(() => {
    if (!button.isConnected) return;
    const other = button.parentElement?.querySelector<HTMLButtonElement>("button:not(:disabled)");
    (button.disabled ? other : button)?.focus();
  });
}
export function QuotaMoveButtons({
  name,
  first,
  last,
  onMove,
}: {
  name: string;
  first: boolean;
  last: boolean;
  onMove: (step: -1 | 1) => void;
}) {
  return (
    <span className="tb-quota-move">
      <button
        type="button"
        aria-label={t("quota.moveUp", { name })}
        disabled={first}
        onClick={(event) => {
          keepFocus(event.currentTarget);
          onMove(-1);
        }}
      >
        <ArrowUpIcon className="size-3.5" aria-hidden="true" />
      </button>
      <button
        type="button"
        aria-label={t("quota.moveDown", { name })}
        disabled={last}
        onClick={(event) => {
          keepFocus(event.currentTarget);
          onMove(1);
        }}
      >
        <ArrowDownIcon className="size-3.5" aria-hidden="true" />
      </button>
    </span>
  );
}
