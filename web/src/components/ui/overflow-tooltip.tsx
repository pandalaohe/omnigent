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
  return width > room;
}

/** True when the element, or a control or text inside it, cuts its text off. */
export function isTextClipped(element: HTMLElement | null): boolean {
  if (!element) return false;
  return [element, ...element.querySelectorAll<HTMLElement>("*")].some((node) =>
    node instanceof HTMLSelectElement
      ? selectTextClipped(node)
      : node.scrollWidth > node.clientWidth,
  );
}

/**
 * Shows `text` on hover and keyboard focus, but only while the wrapped element
 * (or a field inside it) clips it, so narrow panels can still reveal the value.
 */
export const OverflowTooltip = React.forwardRef<
  HTMLElement,
  React.HTMLAttributes<HTMLElement> & { text: string; children: React.ReactElement }
>(function OverflowTooltip({ text, children, ...props }, ref) {
  const [open, setOpen] = React.useState(false);
  const trigger = React.useRef<HTMLElement | null>(null);
  const setTrigger = React.useCallback(
    (node: HTMLElement | null) => {
      trigger.current = node;
      if (typeof ref === "function") ref(node);
      else if (ref) ref.current = node;
    },
    [ref],
  );
  return (
    <TooltipProvider delayDuration={300}>
      <Tooltip
        open={open}
        onOpenChange={(next) => setOpen(next && text !== "" && isTextClipped(trigger.current))}
      >
        <TooltipTrigger asChild {...props} ref={setTrigger}>
          {children}
        </TooltipTrigger>
        <TooltipContent className="max-w-[min(calc(100vw-2rem),28rem)] break-all whitespace-pre-line">
          {text}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
});
