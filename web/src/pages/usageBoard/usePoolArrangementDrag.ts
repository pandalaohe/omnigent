import { useDraggable, useDroppable } from "@dnd-kit/core";
import { useCallback, useId } from "react";

export interface PoolDropTarget {
  bandId: string;
  accountId?: string;
}

export function usePoolArrangementDrag(target: PoolDropTarget, enabled: boolean) {
  const fallbackId = useId();
  const id = enabled
    ? target.accountId === undefined
      ? `group:${target.bandId}`
      : `pool:${target.accountId}`
    : fallbackId;
  const { setNodeRef: setDropRef, isOver } = useDroppable({ id, data: target, disabled: !enabled });
  const {
    setNodeRef: setDragRef,
    attributes,
    listeners,
    transform,
  } = useDraggable({
    id,
    data: target,
    disabled: !enabled,
  });
  const ref = useCallback(
    (node: HTMLElement | null) => {
      setDragRef(node);
      setDropRef(node);
    },
    [setDragRef, setDropRef],
  );
  return {
    ref,
    over: isOver,
    style: transform
      ? { transform: `translate3d(${transform.x}px, ${transform.y}px, 0)`, zIndex: 2 }
      : undefined,
    handle: { ...attributes, ...listeners },
  };
}
