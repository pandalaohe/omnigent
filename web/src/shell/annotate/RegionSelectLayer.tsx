// Overlay over an image or a rendered PDF page. It always paints this surface's
// saved boxes as numbered outlines; while annotate mode is on it also turns a
// drag (mouse, pen or one finger) into a box in fractions of the layer.

import { type PointerEvent as ReactPointerEvent, useRef, useState } from "react";
import { cn } from "@/lib/utils";
import type { SurfaceBox } from "./surfaceCrop";

/** Below this travel (CSS px) a press is a tap, not a box. */
const MIN_DRAG_PX = 4;

export interface SavedSurfaceBox {
  id: string;
  n: number;
  box: SurfaceBox;
  active: boolean;
}

export interface RegionSelectLayerProps {
  active: boolean;
  saved: SavedSurfaceBox[];
  /** The box waiting for its note, kept visible while the note box is open. */
  pending?: SurfaceBox | null;
  onBox: (box: SurfaceBox, layerRect: DOMRect) => void;
  /** A press that never travelled far enough to draw a box, at its point in the layer. */
  onTap?: (point: { x: number; y: number }, layerRect: DOMRect) => void;
  onSelectSaved: (commentId: string) => void;
}

function clamp01(value: number): number {
  return Math.min(1, Math.max(0, value));
}

/** The drag's box as fractions of the layer, clamped to it. */
export function dragBox(
  start: { x: number; y: number },
  end: { x: number; y: number },
  width: number,
  height: number,
): SurfaceBox | null {
  if (!(width > 0 && height > 0)) return null;
  const x1 = clamp01(Math.min(start.x, end.x) / width);
  const y1 = clamp01(Math.min(start.y, end.y) / height);
  const x2 = clamp01(Math.max(start.x, end.x) / width);
  const y2 = clamp01(Math.max(start.y, end.y) / height);
  if (!(x2 > x1 && y2 > y1)) return null;
  return { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
}

function boxStyle(box: SurfaceBox) {
  return {
    left: `${box.x * 100}%`,
    top: `${box.y * 100}%`,
    width: `${box.w * 100}%`,
    height: `${box.h * 100}%`,
  };
}

export function RegionSelectLayer({
  active,
  saved,
  pending,
  onBox,
  onTap,
  onSelectSaved,
}: RegionSelectLayerProps) {
  const dragRef = useRef<{ pointerId: number; x: number; y: number; moved: boolean } | null>(null);
  const [draft, setDraft] = useState<SurfaceBox | null>(null);

  const local = (event: ReactPointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return { rect, x: event.clientX - rect.left, y: event.clientY - rect.top };
  };

  const reset = () => {
    dragRef.current = null;
    setDraft(null);
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!active || dragRef.current || (event.pointerType === "mouse" && event.button !== 0)) return;
    event.preventDefault();
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // A pointer the browser no longer tracks: the drag still works without capture.
    }
    const point = local(event);
    dragRef.current = { pointerId: event.pointerId, x: point.x, y: point.y, moved: false };
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const point = local(event);
    if (!drag.moved && Math.hypot(point.x - drag.x, point.y - drag.y) < MIN_DRAG_PX) return;
    drag.moved = true;
    setDraft(dragBox(drag, point, point.rect.width, point.rect.height));
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const point = local(event);
    // A release far enough away is a box even when no move event crossed the threshold.
    const moved = drag.moved || Math.hypot(point.x - drag.x, point.y - drag.y) >= MIN_DRAG_PX;
    const box = moved ? dragBox(drag, point, point.rect.width, point.rect.height) : null;
    reset();
    if (box) onBox(box, point.rect);
    else if (!moved) onTap?.({ x: point.x, y: point.y }, point.rect);
  };

  return (
    <div
      data-testid="region-select-layer"
      data-active={active ? "true" : undefined}
      className={cn(
        "absolute inset-0 select-none",
        active ? "pointer-events-auto cursor-crosshair" : "pointer-events-none",
      )}
      style={active ? { touchAction: "none" } : undefined}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
      onPointerCancel={reset}
    >
      {saved.map((entry) => (
        <div
          key={entry.id}
          data-testid="region-outline"
          className={cn(
            "pointer-events-none absolute rounded-sm border-2",
            entry.active ? "border-primary bg-primary/10" : "border-primary/60",
          )}
          style={boxStyle(entry.box)}
        >
          <button
            type="button"
            aria-label={`Annotation ${entry.n}`}
            className="pointer-events-auto absolute -top-2.5 -left-2.5 flex size-5 items-center justify-center rounded-full bg-primary text-[11px] font-semibold text-primary-foreground shadow"
            onPointerDown={(event) => event.stopPropagation()}
            onClick={(event) => {
              event.stopPropagation();
              onSelectSaved(entry.id);
            }}
          >
            {entry.n}
          </button>
        </div>
      ))}
      {(draft ?? pending) && (
        <div
          data-testid="region-draft"
          className="pointer-events-none absolute rounded-sm border-2 border-dashed border-primary bg-primary/10"
          style={boxStyle((draft ?? pending)!)}
        />
      )}
    </div>
  );
}
