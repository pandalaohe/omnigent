import { CheckIcon, CopyIcon, Maximize2Icon } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { copyText } from "@/lib/clipboard";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";

const OVERFLOW_TOLERANCE_PX = 2;
const COPY_FEEDBACK_MS = 2_000;

const SIZE_STYLES = {
  compact: {
    maxHeightClass: "max-h-[3.5rem]",
    fadeHeightClass: "h-4",
    fallbackLines: 4,
    fallbackChars: 240,
  },
  default: {
    maxHeightClass: "max-h-[7.5rem]",
    fadeHeightClass: "h-5",
    fallbackLines: 6,
    fallbackChars: 360,
  },
  tall: {
    maxHeightClass: "max-h-[10lh]",
    fadeHeightClass: "h-4",
    fallbackLines: 10,
    fallbackChars: 600,
  },
};

type CollapsibleCardBodySize = keyof typeof SIZE_STYLES;

export interface CollapsibleCardBodyProps {
  children: ReactNode;
  /** Full plain-text representation copied by the Dialog's Copy button (and used for 0/0 layout fallback). */
  copyText?: string | null;
  /** Title shown in the full-text dialog header; defaults to `interfaceText("cardBodyDialogTitle")`. */
  dialogTitle?: string;
  /** `"default"` caps at ~5–6 lines (`7.5rem`); `"compact"` caps at ~2–3 lines (`3.5rem`); `"tall"` caps at `10lh`. */
  size?: CollapsibleCardBodySize;
  /** Optional classes on the outer wrapper. */
  className?: string;
  /** Optional classes on the inner scrollable viewport. */
  contentClassName?: string;
  /** Optional `data-testid` on the outer wrapper. */
  "data-testid"?: string;
}

function exceedsTextFallback(
  text: string | null | undefined,
  size: CollapsibleCardBodySize,
): boolean {
  const trimmed = (text ?? "").trim();
  if (!trimmed) return false;
  const { fallbackLines, fallbackChars } = SIZE_STYLES[size];
  const lines = trimmed.split(/\r?\n/).length;
  return lines > fallbackLines || trimmed.length > fallbackChars;
}

/**
 * Caps tall card body content inside a scrollable viewport and offers an
 * expand action that opens the full body in a modal dialog with Copy and Close.
 */
export function CollapsibleCardBody({
  children,
  copyText: copyValue,
  dialogTitle,
  size = "default",
  className,
  contentClassName,
  "data-testid": testId,
}: CollapsibleCardBodyProps) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const copyTimerRef = useRef<number | null>(null);
  const [isOverflowing, setIsOverflowing] = useState(false);
  const [open, setOpen] = useState(false);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");

  const measureOverflow = useCallback(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    if (viewport.clientHeight > 0 || viewport.scrollHeight > 0) {
      // Subtract the overflow-only bottom fade padding so shrinking content does not stay stuck overflowing.
      const inner = innerRef.current;
      const pad =
        inner?.dataset.overflowPad === "true"
          ? parseFloat(getComputedStyle(inner).paddingBottom) || 0
          : 0;
      const effectiveScrollHeight = viewport.scrollHeight - pad;
      setIsOverflowing(effectiveScrollHeight > viewport.clientHeight + OVERFLOW_TOLERANCE_PX);
      return;
    }
    // Unmeasured DOM environments (such as jsdom) report 0/0 heights; fall back to text size.
    setIsOverflowing(exceedsTextFallback(copyValue, size));
  }, [copyValue, size]);

  useLayoutEffect(() => {
    measureOverflow();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => measureOverflow());
    if (viewportRef.current) observer.observe(viewportRef.current);
    if (innerRef.current) observer.observe(innerRef.current);
    return () => observer.disconnect();
  }, [measureOverflow]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  const normalizedCopyValue = (copyValue ?? "").trim();
  const hasCopyText = normalizedCopyValue.length > 0;

  const handleOpenChange = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (!nextOpen) {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
      setCopyState("idle");
    }
  };

  const handleCopy = async () => {
    if (!hasCopyText) return;
    try {
      await copyText(normalizedCopyValue);
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => {
      setCopyState("idle");
      copyTimerRef.current = null;
    }, COPY_FEEDBACK_MS);
  };

  const { maxHeightClass, fadeHeightClass } = SIZE_STYLES[size];

  return (
    <div
      className={cn("flex min-w-0 max-w-full flex-col gap-1", className)}
      data-testid={testId}
      data-card-body-capped={isOverflowing ? "true" : "false"}
    >
      <div className="relative min-w-0 max-w-full">
        <div
          ref={viewportRef}
          data-testid="card-body-scroller"
          tabIndex={isOverflowing ? 0 : undefined}
          className={cn(
            "min-w-0 max-w-full overflow-y-auto overscroll-contain [overflow-wrap:anywhere] [&_pre]:max-h-none [&_code]:max-h-none",
            maxHeightClass,
            contentClassName,
          )}
        >
          <div
            ref={innerRef}
            data-overflow-pad={isOverflowing ? "true" : undefined}
            className={cn("min-w-0 max-w-full", isOverflowing && "pb-4")}
          >
            {children}
          </div>
        </div>
        {isOverflowing && (
          <div
            aria-hidden="true"
            className={cn(
              "pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-card to-transparent",
              fadeHeightClass,
            )}
          />
        )}
      </div>
      {isOverflowing && (
        <Button
          type="button"
          variant="ghost"
          size="xs"
          className="h-6 self-start gap-1 px-1.5 text-xs text-muted-foreground hover:text-foreground"
          data-testid="card-body-expand"
          onClick={() => handleOpenChange(true)}
        >
          <Maximize2Icon className="size-3 shrink-0" aria-hidden="true" />
          {interfaceText("cardBodyExpand")}
        </Button>
      )}
      {(isOverflowing || open) && (
        <Dialog open={open} onOpenChange={handleOpenChange}>
          <DialogContent
            aria-modal="true"
            data-escape-owner=""
            data-testid="card-body-dialog"
            className="flex max-h-[85vh] max-w-[calc(100vw-2rem)] flex-col gap-3 overflow-hidden sm:max-w-2xl"
          >
            <DialogHeader className="shrink-0">
              <DialogTitle>{dialogTitle ?? interfaceText("cardBodyDialogTitle")}</DialogTitle>
              <DialogDescription className="sr-only">
                {interfaceText("cardBodyDialogDescription")}
              </DialogDescription>
            </DialogHeader>
            <div
              data-testid="card-body-dialog-content"
              className="min-h-0 min-w-0 max-w-full flex-1 overflow-y-auto overscroll-contain break-words [overflow-wrap:anywhere] rounded-md border border-border bg-muted/30 p-3 text-sm text-foreground [&_pre]:max-h-none [&_code]:max-h-none"
            >
              {children}
            </div>
            <DialogFooter className="shrink-0 flex-row items-center justify-end gap-2 pt-2">
              {hasCopyText && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  data-testid="card-body-dialog-copy"
                  onClick={() => void handleCopy()}
                >
                  {copyState === "copied" ? (
                    <CheckIcon className="mr-1 size-3.5 shrink-0" aria-hidden="true" />
                  ) : (
                    <CopyIcon className="mr-1 size-3.5 shrink-0" aria-hidden="true" />
                  )}
                  {copyState === "copied"
                    ? interfaceText("cardBodyCopied")
                    : copyState === "failed"
                      ? interfaceText("cardBodyCopyFailed")
                      : interfaceText("cardBodyCopy")}
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                data-testid="card-body-dialog-close"
                onClick={() => handleOpenChange(false)}
              >
                {interfaceText("cardBodyClose")}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}
