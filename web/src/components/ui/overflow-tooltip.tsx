import * as React from "react";

import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "./tooltip";

function selectTextClipped(select: HTMLSelectElement): boolean {
  const text = select.selectedOptions[0]?.text ?? "";
  if (!text) return false;
  const style = getComputedStyle(select);
  const probe = document.createElement("span");
  probe.textContent = text;
  probe.style.cssText = `position:absolute;visibility:hidden;white-space:pre;font:${style.font}`;
  document.body.append(probe);
  const width = probe.offsetWidth;
  probe.remove();
  // The native dropdown arrow takes roughly 1rem beside the padding.
  const room =
    select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 16;
  return width > room + 1;
}

/** True when the element, or a control or text inside it, cuts its text off. */
export function isTextClipped(element: HTMLElement | null): boolean {
  if (!element) return false;
  return [element, ...element.querySelectorAll<HTMLElement>("*")].some((node) =>
    node instanceof HTMLSelectElement
      ? selectTextClipped(node)
      : node.scrollWidth > node.clientWidth + 1,
  );
}

/**
 * Shows `text` on hover, keyboard focus, and touch tap, but only while the
 * wrapped element (or a field inside it) clips it, so narrow panels can still
 * reveal the value.
 */
export const OverflowTooltip = React.forwardRef<
  HTMLElement,
  React.HTMLAttributes<HTMLElement> & {
    text: string;
    suppressed?: boolean;
    children: React.ReactElement;
  }
>(function OverflowTooltip({ text, suppressed = false, children, onPointerDown, ...props }, ref) {
  const [open, setOpen] = React.useState(false);
  const trigger = React.useRef<HTMLElement | null>(null);
  const touchOpenRef = React.useRef(false);
  const setTrigger = React.useCallback(
    (node: HTMLElement | null) => {
      trigger.current = node;
      if (typeof ref === "function") ref(node);
      else if (ref) ref.current = node;
    },
    [ref],
  );

  React.useEffect(() => {
    if (suppressed) setOpen(false);
  }, [suppressed]);

  React.useEffect(() => {
    if (!open || suppressed) return;
    function handleOutsidePointerDown(event: PointerEvent) {
      if (
        trigger.current &&
        event.target instanceof Node &&
        trigger.current.contains(event.target)
      ) {
        return;
      }
      setOpen(false);
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") setOpen(false);
    }
    document.addEventListener("pointerdown", handleOutsidePointerDown, true);
    document.addEventListener("keydown", handleKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", handleOutsidePointerDown, true);
      document.removeEventListener("keydown", handleKeyDown, true);
    };
  }, [open, suppressed]);

  const handlePointerDown = (event: React.PointerEvent<HTMLElement>) => {
    onPointerDown?.(event);
    if (event.defaultPrevented) return;
    if (
      event.pointerType === "touch" &&
      !suppressed &&
      text !== "" &&
      isTextClipped(trigger.current)
    ) {
      if (!open) {
        touchOpenRef.current = true;
        queueMicrotask(() => {
          touchOpenRef.current = false;
        });
        setOpen(true);
      } else {
        setOpen(false);
      }
    }
  };

  return (
    <TooltipProvider delayDuration={300}>
      <Tooltip
        open={open && !suppressed}
        onOpenChange={(next) => {
          if (!next && touchOpenRef.current) {
            touchOpenRef.current = false;
            return;
          }
          setOpen(next && !suppressed && text !== "" && isTextClipped(trigger.current));
        }}
      >
        <TooltipTrigger asChild {...props} ref={setTrigger} onPointerDown={handlePointerDown}>
          {children}
        </TooltipTrigger>
        <TooltipContent className="max-w-[min(calc(100vw-2rem),28rem)] break-words [overflow-wrap:anywhere] whitespace-pre-line">
          {text}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
});
