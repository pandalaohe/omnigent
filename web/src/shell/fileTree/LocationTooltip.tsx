import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
  type TouchEvent,
} from "react";

import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

export const DESKTOP_TOOLTIP_DELAY_MS = 400;
export const TOUCH_HOLD_TOOLTIP_DELAY_MS = 500;
const TOUCH_MOVE_CANCEL_PX = 8;

export interface LocationTooltipProps {
  fullPath: string;
  hostLine: string;
  accessLine?: string | null;
  className?: string;
  children: ReactNode;
}

/**
 * Displays full location path, host name, and access status on a 0.4 s desktop hover
 * or 0.5 s mobile touch hold. A short tap never opens the tooltip.
 */
export function LocationTooltip({
  fullPath,
  hostLine,
  accessLine,
  className,
  children,
}: LocationTooltipProps) {
  const [open, setOpen] = useState(false);
  const hoverTimerRef = useRef<number | null>(null);
  const touchTimerRef = useRef<number | null>(null);
  const touchStartRef = useRef<{ x: number; y: number } | null>(null);
  const suppressNextClickRef = useRef(false);

  const clearTimers = useCallback(() => {
    if (hoverTimerRef.current !== null) {
      window.clearTimeout(hoverTimerRef.current);
      hoverTimerRef.current = null;
    }
    if (touchTimerRef.current !== null) {
      window.clearTimeout(touchTimerRef.current);
      touchTimerRef.current = null;
    }
  }, []);

  useEffect(() => clearTimers, [clearTimers]);

  const scheduleHoverOpen = () => {
    clearTimers();
    hoverTimerRef.current = window.setTimeout(() => {
      hoverTimerRef.current = null;
      setOpen(true);
    }, DESKTOP_TOOLTIP_DELAY_MS);
  };

  const closeAll = () => {
    clearTimers();
    setOpen(false);
  };

  const handlePointerEnter = (event: PointerEvent) => {
    if (event.pointerType === "touch") return;
    scheduleHoverOpen();
  };

  const handlePointerLeave = (event: PointerEvent) => {
    if (event.pointerType === "touch") return;
    closeAll();
  };

  const handleTouchStart = (event: TouchEvent) => {
    const touch = event.touches[0];
    clearTimers();
    suppressNextClickRef.current = false;
    touchStartRef.current = touch ? { x: touch.clientX, y: touch.clientY } : null;
    touchTimerRef.current = window.setTimeout(() => {
      touchTimerRef.current = null;
      suppressNextClickRef.current = true;
      setOpen(true);
    }, TOUCH_HOLD_TOOLTIP_DELAY_MS);
  };

  const handleTouchMove = (event: TouchEvent) => {
    const start = touchStartRef.current;
    const touch = event.touches[0];
    if (!start || !touch) {
      if (touchTimerRef.current !== null) {
        window.clearTimeout(touchTimerRef.current);
        touchTimerRef.current = null;
      }
      return;
    }
    const dx = touch.clientX - start.x;
    const dy = touch.clientY - start.y;
    if (dx * dx + dy * dy > TOUCH_MOVE_CANCEL_PX * TOUCH_MOVE_CANCEL_PX) {
      if (touchTimerRef.current !== null) {
        window.clearTimeout(touchTimerRef.current);
        touchTimerRef.current = null;
      }
    }
  };

  const handleTouchEndOrCancel = () => {
    if (touchTimerRef.current !== null) {
      window.clearTimeout(touchTimerRef.current);
      touchTimerRef.current = null;
    }
    touchStartRef.current = null;
  };

  const handleClickCapture = (event: MouseEvent) => {
    if (suppressNextClickRef.current) {
      suppressNextClickRef.current = false;
      event.preventDefault();
      event.stopPropagation();
    } else if (open) {
      setOpen(false);
    }
  };

  return (
    <TooltipProvider delayDuration={DESKTOP_TOOLTIP_DELAY_MS}>
      <Tooltip
        open={open}
        onOpenChange={(next) => {
          if (!next) closeAll();
        }}
      >
        <TooltipTrigger asChild>
          <span
            className={cn("inline-flex", className)}
            onPointerEnter={handlePointerEnter}
            onPointerLeave={handlePointerLeave}
            onTouchStart={handleTouchStart}
            onTouchMove={handleTouchMove}
            onTouchEnd={handleTouchEndOrCancel}
            onTouchCancel={handleTouchEndOrCancel}
            onClickCapture={handleClickCapture}
          >
            {children}
          </span>
        </TooltipTrigger>
        <TooltipContent
          side="bottom"
          align="start"
          data-testid="location-tooltip"
          className="max-w-72 space-y-1 p-2.5 text-left"
        >
          <p className="font-mono text-[11px] leading-snug break-all">{fullPath}</p>
          <p className="text-xs opacity-85">{hostLine}</p>
          {accessLine ? <p className="text-xs opacity-85">{accessLine}</p> : null}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
