import { type KeyboardEvent, type ReactNode, type RefObject, useLayoutEffect, useRef } from "react";

export const TAB_GAP = 2;
export const CHIP_WIDTH = 24;
export const MAX_FULL_TAB_WIDTH = 240;
export const COMFORTABLE_MIN_TAB_WIDTH = 120;
export const ACTIVE_MAX_WIDTH = 180;
export const ACTIVE_MIN_WIDTH = 104;

export type WorkspaceTabStripMode = "full" | "priority-collapse";

export interface WorkspaceTabStripLayoutInfo {
  mode: WorkspaceTabStripMode;
  overflowCount: number;
  activeWidth: number;
  visible: readonly number[];
}

export interface WorkspaceTabLayoutResult {
  mode: WorkspaceTabStripMode;
  visible: number[];
  widths: number[];
  width: number;
  overflowCount: number;
}

/** Recompute visibility when a tab is selected, without moving any scroller. */
export function revealWorkspaceTab(tab: HTMLElement | null): void {
  tab?.closest("[data-workspace-tabs-viewport]")?.dispatchEvent(new Event("workspace-tab-reveal"));
}

/**
 * Scrolls the tab strip just far enough to show `tab`. Unlike `scrollIntoView`, it
 * moves no other scroller: the rail slides in from past the window's right edge,
 * so revealing a tab there would shift the whole page sideways.
 */
export function scrollTabIntoView(tab: HTMLElement | null): void {
  const viewport = tab?.closest<HTMLElement>("[data-workspace-tabs-viewport]");
  if (!tab || !viewport) return;
  scrollViewportToShow(viewport, tab.getBoundingClientRect());
}

/** Scroll `viewport` just far enough to show `box`, of which `width` pixels are visible. */
export function scrollViewportToShow(
  viewport: HTMLElement,
  box: DOMRect,
  width = viewport.clientWidth,
): void {
  const left = viewport.getBoundingClientRect().left + viewport.clientLeft;
  const right = left + width;
  if (box.left < left) {
    // A tab wider than the strip whose end already shows keeps its close button in view.
    if (box.right <= right && box.width > width) return;
    viewport.scrollLeft -= left - box.left;
  } else if (box.right > right) {
    // A tab wider than the strip keeps its start in view.
    viewport.scrollLeft += Math.min(box.right - right, box.left - left);
  }
}

function computePriorityCollapse(
  budgetWidth: number,
  count: number,
  activeIndex: number,
): WorkspaceTabLayoutResult {
  const hasActive = activeIndex >= 0 && activeIndex < count;
  if (!hasActive) {
    const capacity = Math.max(0, Math.floor((budgetWidth + TAB_GAP) / (CHIP_WIDTH + TAB_GAP)));
    const visibleCount = Math.min(count, capacity);
    return {
      mode: "priority-collapse",
      visible: Array.from({ length: visibleCount }, (_, index) => index),
      widths: Array.from({ length: visibleCount }, () => CHIP_WIDTH),
      width: CHIP_WIDTH,
      overflowCount: count - visibleCount,
    };
  }

  const inactiveCount = count - 1;
  const allChipsCost = inactiveCount * (CHIP_WIDTH + TAB_GAP);
  const activeMin = Math.min(ACTIVE_MIN_WIDTH, budgetWidth);
  const activeWidth = Math.floor(
    Math.min(ACTIVE_MAX_WIDTH, Math.max(activeMin, budgetWidth - allChipsCost)),
  );
  const remainingForChips = Math.max(0, budgetWidth - activeWidth - TAB_GAP);
  const maxChips = Math.floor((remainingForChips + TAB_GAP) / (CHIP_WIDTH + TAB_GAP));
  const visibleChips = Math.min(inactiveCount, maxChips);
  const visibleTotal = 1 + visibleChips;

  const start =
    visibleTotal < count
      ? Math.max(0, Math.min(count - visibleTotal, activeIndex - Math.floor(visibleChips / 2)))
      : 0;
  const visible = Array.from({ length: visibleTotal }, (_, offset) => start + offset);
  const widths = visible.map((index) => (index === activeIndex ? activeWidth : CHIP_WIDTH));
  return {
    mode: "priority-collapse",
    visible,
    widths,
    width: activeWidth,
    overflowCount: count - visible.length,
  };
}

/**
 * Keep equal-width tabs when all tabs fit comfortably; otherwise collapse inactive
 * tabs into square icon chips and keep the active tab expanded at a compact cap.
 */
export function workspaceTabLayout(
  width: number,
  count: number,
  activeIndex: number,
  overflowReservePx = 0,
): WorkspaceTabLayoutResult {
  if (count <= 0 || !Number.isFinite(width) || width <= 0) {
    return { mode: "full", visible: [], widths: [], width: 0, overflowCount: 0 };
  }
  if (count === 1) {
    const singleWidth = Math.floor(Math.min(MAX_FULL_TAB_WIDTH, width));
    return {
      mode: "full",
      visible: [0],
      widths: [singleWidth],
      width: singleWidth,
      overflowCount: 0,
    };
  }
  const equalSplit = (width - TAB_GAP * (count - 1)) / count;
  if (equalSplit >= COMFORTABLE_MIN_TAB_WIDTH) {
    const sharedWidth = Math.floor(Math.min(MAX_FULL_TAB_WIDTH, equalSplit));
    return {
      mode: "full",
      visible: Array.from({ length: count }, (_, index) => index),
      widths: Array.from({ length: count }, () => sharedWidth),
      width: sharedWidth,
      overflowCount: 0,
    };
  }

  // Reserve the overflow picker's badge expansion only when the unbadged layout overflows.
  const unbadged = computePriorityCollapse(width, count, activeIndex);
  if (unbadged.overflowCount === 0 || overflowReservePx <= 0) return unbadged;
  return computePriorityCollapse(
    width - Math.min(overflowReservePx, Math.max(0, width - 1)),
    count,
    activeIndex,
  );
}

function focusTargetOfTab(tab: HTMLElement): HTMLElement {
  return tab.querySelector<HTMLElement>('[role="tab"]') ?? tab;
}

/** Fit tabs to the strip with priority collapse; excess tabs use the panel picker. */
export function WorkspaceTabsScroller({
  children,
  overflowReservePx = 0,
  hasOverflowBadge = false,
  trailingPickerRef,
  unbadgedPickerWidthPx = 24,
  badgedPickerWidthPx = 48,
  onLayoutChange,
}: {
  children: ReactNode;
  overflowReservePx?: number;
  hasOverflowBadge?: boolean;
  trailingPickerRef?: RefObject<HTMLElement | null>;
  unbadgedPickerWidthPx?: number;
  badgedPickerWidthPx?: number;
  onLayoutChange?: (info: WorkspaceTabStripLayoutInfo) => void;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const onLayoutChangeRef = useRef(onLayoutChange);
  onLayoutChangeRef.current = onLayoutChange;
  const overflowReservePxRef = useRef(overflowReservePx);
  overflowReservePxRef.current = overflowReservePx;
  const hasOverflowBadgeRef = useRef(hasOverflowBadge);
  hasOverflowBadgeRef.current = hasOverflowBadge;
  const trailingPickerRefLatest = useRef(trailingPickerRef);
  trailingPickerRefLatest.current = trailingPickerRef;
  const pickerWidthsRef = useRef({ unbadged: unbadgedPickerWidthPx, badged: badgedPickerWidthPx });
  pickerWidthsRef.current = { unbadged: unbadgedPickerWidthPx, badged: badgedPickerWidthPx };
  const lastReportedRef = useRef<WorkspaceTabStripLayoutInfo | null>(null);
  const prevVisibleKeyRef = useRef<string | null>(null);
  const reflowRafRef = useRef<number | null>(null);

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const layout = () => {
      // Closed rails have no measurable slot until they become visible.
      if (viewport.clientWidth === 0) return;
      const tabs = Array.from(viewport.querySelectorAll<HTMLElement>("[data-workspace-tab]"));
      const activeIndex = tabs.findIndex(
        (tab) =>
          tab.matches('[aria-current="true"]') || !!tab.querySelector('[aria-selected="true"]'),
      );
      const viewportRectWidth = viewport.getBoundingClientRect().width;
      const pickerRectWidth =
        trailingPickerRefLatest.current?.current?.getBoundingClientRect().width ?? 0;
      const { unbadged, badged } = pickerWidthsRef.current;
      let widthForLayout = viewport.clientWidth;
      let reserve = hasOverflowBadgeRef.current ? 0 : overflowReservePxRef.current;
      if (viewportRectWidth > 0 && pickerRectWidth > 0) {
        // Use the invariant viewport + picker sum so toggling +N never shifts the threshold.
        const rowSpace = viewportRectWidth + pickerRectWidth;
        widthForLayout = Math.floor(Math.max(1, rowSpace - unbadged));
        reserve = Math.max(0, badged - unbadged);
      }
      const result = workspaceTabLayout(widthForLayout, tabs.length, activeIndex, reserve);
      const visibleKey = result.visible.join(",");
      if (prevVisibleKeyRef.current !== null && prevVisibleKeyRef.current !== visibleKey) {
        if (reflowRafRef.current !== null) cancelAnimationFrame(reflowRafRef.current);
        viewport.setAttribute("data-instant-reflow", "true");
        // Keep transitions off across the first painted frame so width/chip swaps do not clip.
        reflowRafRef.current = requestAnimationFrame(() => {
          reflowRafRef.current = requestAnimationFrame(() => {
            reflowRafRef.current = null;
            viewport.removeAttribute("data-instant-reflow");
          });
        });
      }
      prevVisibleKeyRef.current = visibleKey;

      if (result.mode === "priority-collapse") {
        viewport.setAttribute("data-priority-collapsed", "true");
      } else {
        viewport.removeAttribute("data-priority-collapsed");
      }

      const visibleSlots = new Map<number, number>();
      result.visible.forEach((tabIndex, pos) => {
        visibleSlots.set(tabIndex, result.widths[pos]);
      });

      tabs.forEach((tab, index) => {
        const slotWidth = visibleSlots.get(index);
        if (slotWidth === undefined) {
          tab.style.display = "none";
          tab.removeAttribute("data-collapsed-chip");
          return;
        }
        tab.style.display = "flex";
        tab.style.width = `${slotWidth}px`;
        const isChip = result.mode === "priority-collapse" && index !== activeIndex;
        if (isChip) tab.setAttribute("data-collapsed-chip", "true");
        else tab.removeAttribute("data-collapsed-chip");
      });

      const nextInfo: WorkspaceTabStripLayoutInfo = {
        mode: result.mode,
        overflowCount: result.overflowCount,
        activeWidth: result.width,
        visible: result.visible,
      };
      const prev = lastReportedRef.current;
      const sameVisible =
        prev !== null &&
        prev.visible.length === nextInfo.visible.length &&
        prev.visible.every((idx, i) => idx === nextInfo.visible[i]);
      if (
        !prev ||
        prev.mode !== nextInfo.mode ||
        prev.overflowCount !== nextInfo.overflowCount ||
        prev.activeWidth !== nextInfo.activeWidth ||
        !sameVisible
      ) {
        lastReportedRef.current = nextInfo;
        onLayoutChangeRef.current?.(nextInfo);
      }
    };
    const observer = new ResizeObserver(layout);
    const mutation = new MutationObserver(layout);
    observer.observe(viewport);
    mutation.observe(viewport, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["aria-selected", "aria-current"],
    });
    viewport.addEventListener("workspace-tab-reveal", layout);
    layout();
    return () => {
      if (reflowRafRef.current !== null) {
        cancelAnimationFrame(reflowRafRef.current);
        reflowRafRef.current = null;
      }
      observer.disconnect();
      mutation.disconnect();
      viewport.removeEventListener("workspace-tab-reveal", layout);
    };
  }, []);

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    if (
      event.key !== "ArrowLeft" &&
      event.key !== "ArrowRight" &&
      event.key !== "Home" &&
      event.key !== "End"
    ) {
      return;
    }
    const target = event.target as HTMLElement | null;
    if (!target || target.closest("input, textarea, [contenteditable]")) return;
    const currentTab = target.closest<HTMLElement>("[data-workspace-tab]");
    if (!currentTab) return;
    const visibleTabs = Array.from(
      viewport.querySelectorAll<HTMLElement>("[data-workspace-tab]"),
    ).filter((tab) => tab.style.display !== "none");
    if (visibleTabs.length === 0) return;
    const currentIndex = visibleTabs.indexOf(currentTab);
    if (currentIndex === -1) return;

    let nextIndex = currentIndex;
    if (event.key === "ArrowRight") nextIndex = (currentIndex + 1) % visibleTabs.length;
    else if (event.key === "ArrowLeft")
      nextIndex = (currentIndex - 1 + visibleTabs.length) % visibleTabs.length;
    else if (event.key === "Home") nextIndex = 0;
    else if (event.key === "End") nextIndex = visibleTabs.length - 1;

    event.preventDefault();
    focusTargetOfTab(visibleTabs[nextIndex]).focus();
  };

  return (
    <div
      ref={viewportRef}
      data-workspace-tabs-viewport
      onKeyDown={handleKeyDown}
      className="no-drag flex min-w-0 flex-1 items-center gap-0.5 overflow-hidden"
    >
      {children}
    </div>
  );
}
