import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  WorkspaceTabsScroller,
  workspaceTabLayout,
  scrollTabIntoView,
  scrollViewportToShow,
} from "./WorkspaceTabsScroller";

function rect(left: number, width: number): DOMRect {
  return { left, right: left + width, width, top: 0, bottom: 20, height: 20 } as DOMRect;
}

/** A 200px-wide tab strip at x=100 holding one 50px tab at `tabLeft`. */
function strip(tabLeft: number, tabWidth = 50) {
  const page = document.createElement("div");
  const viewport = document.createElement("div");
  viewport.setAttribute("data-workspace-tabs-viewport", "");
  const tab = document.createElement("div");
  viewport.append(tab);
  page.append(viewport);
  document.body.append(page);
  let scrollLeft = 40;
  Object.defineProperty(viewport, "scrollLeft", {
    get: () => scrollLeft,
    set: (value: number) => (scrollLeft = value),
  });
  Object.defineProperty(viewport, "clientWidth", { value: 200 });
  viewport.getBoundingClientRect = () => rect(100, 200);
  tab.getBoundingClientRect = () => rect(tabLeft, tabWidth);
  return { page, viewport, tab };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("scrollTabIntoView", () => {
  // Without a visible width, showing a box uses the strip's whole width, as a tab does.
  it.each([
    ["a tab", (_viewport: HTMLElement, tab: HTMLElement) => scrollTabIntoView(tab)],
    [
      "a box",
      (viewport: HTMLElement, tab: HTMLElement) =>
        scrollViewportToShow(viewport, tab.getBoundingClientRect()),
    ],
  ])("scrolls only the strip to show %s past its right edge", (_shape, show) => {
    const { viewport, tab } = strip(280);
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    show(viewport, tab);
    expect(viewport.scrollLeft).toBe(70);
    expect(scrollIntoView).not.toHaveBeenCalled();
  });
});

describe("workspaceTabLayout", () => {
  it("keeps full-width equal tabs when they fit comfortably", () => {
    const layout = workspaceTabLayout(252, 2, 1);
    expect(layout).toEqual({
      mode: "full",
      visible: [0, 1],
      widths: [125, 125],
      width: 125,
      overflowCount: 0,
    });
  });

  it("collapses inactive tabs to 24px icon chips and caps the active tab when crowded", () => {
    const layout = workspaceTabLayout(600, 6, 2);
    expect(layout.mode).toBe("priority-collapse");
    expect(layout.visible).toEqual([0, 1, 2, 3, 4, 5]);
    expect(layout.widths).toEqual([24, 24, 180, 24, 24, 24]);
    expect(layout.overflowCount).toBe(0);
  });

  it("keeps the active tab visible and overflows excess chips when even chips do not fit", () => {
    const layout = workspaceTabLayout(252, 12, 11);
    expect(layout.mode).toBe("priority-collapse");
    expect(layout.visible).toContain(11);
    const activePos = layout.visible.indexOf(11);
    expect(layout.widths[activePos]).toBeGreaterThanOrEqual(104);
    expect(layout.widths[activePos]).toBeLessThanOrEqual(180);
    for (let i = 0; i < layout.widths.length; i++) {
      if (i !== activePos) expect(layout.widths[i]).toBe(24);
    }
    const used = layout.widths.reduce((sum, w) => sum + w, 0) + (layout.widths.length - 1) * 2;
    expect(used).toBeLessThanOrEqual(252);
    expect(layout.overflowCount).toBe(12 - layout.visible.length);
    expect(layout.overflowCount).toBeGreaterThan(0);
  });

  it("collapses all open tabs to chips when no open tab is active", () => {
    const layout = workspaceTabLayout(200, 6, -1);
    expect(layout.mode).toBe("priority-collapse");
    expect(layout.visible).toEqual([0, 1, 2, 3, 4, 5]);
    expect(layout.widths).toEqual([24, 24, 24, 24, 24, 24]);
    expect(layout.overflowCount).toBe(0);
  });

  it("caps wide tabs, sends all to overflow below 24px when activeIndex=-1, and handles empty strips", () => {
    expect(workspaceTabLayout(900, 2, 0).width).toBe(240);
    expect(workspaceTabLayout(0, 0, -1)).toMatchObject({ width: 0, visible: [] });
    expect(workspaceTabLayout(23, 5, -1)).toEqual({
      mode: "priority-collapse",
      visible: [],
      widths: [],
      width: 24,
      overflowCount: 5,
    });
  });

  it("avoids overflow-badge sticking or looping across threshold shrink-then-grow and disables transition on visible-set switches", async () => {
    // 12 tabs fit as 11 chips + 104px active tab at 390px. With invariant rowSpace =
    // viewport + picker (unbadged 24px, badged 46px with max budget 48px), crossing
    // 438px -> 437px -> 438px toggles overflow cleanly without sticking or oscillating.
    let rowSpace = 438;
    let pickerWidth = 24;
    let resizeCb: ResizeObserverCallback | null = null;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(cb: ResizeObserverCallback) {
          resizeCb = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
    const pickerEl = document.createElement("span");
    pickerEl.getBoundingClientRect = () => rect(0, pickerWidth);
    const trailingPickerRef = { current: pickerEl };
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(
      () => rowSpace - pickerWidth,
    );
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() =>
      rect(0, rowSpace - pickerWidth),
    );
    const tabs = (selected: number) =>
      Array.from({ length: 12 }, (_, index) => (
        <div key={index} data-workspace-tab aria-current={index === selected}>
          <button type="button">Close {index}</button>
        </div>
      ));
    let overflowCount = 0;
    const onLayoutChange = vi.fn((info: { overflowCount: number }) => {
      overflowCount = info.overflowCount;
    });
    const { container, rerender } = render(
      <WorkspaceTabsScroller
        overflowReservePx={24}
        hasOverflowBadge={false}
        trailingPickerRef={trailingPickerRef}
        unbadgedPickerWidthPx={24}
        badgedPickerWidthPx={48}
        onLayoutChange={onLayoutChange}
      >
        {tabs(0)}
      </WorkspaceTabsScroller>,
    );
    expect(overflowCount).toBe(0);

    // Shrink by 1px into overflow: even if badged picker only expands to 46px (leaving 2px less
    // delta than 24px), rowSpace invariant keeps overflowCount stable at 1 with no loop.
    rowSpace = 437;
    act(() => resizeCb?.([], {} as ResizeObserver));
    expect(overflowCount).toBe(1);
    pickerWidth = 46;
    act(() => resizeCb?.([], {} as ResizeObserver));
    expect(overflowCount).toBe(1);

    // Widen back +1px to 438px while badge is still mounted: overflow clears to 0 cleanly.
    rowSpace = 438;
    act(() => resizeCb?.([], {} as ResizeObserver));
    expect(overflowCount).toBe(0);

    // Switching to permanent panel (activeIndex -1) updates the visible set with data-instant-reflow.
    const viewport = container.querySelector("[data-workspace-tabs-viewport]")!;
    rowSpace = 204;
    pickerWidth = 24;
    rerender(
      <WorkspaceTabsScroller
        overflowReservePx={24}
        hasOverflowBadge={false}
        trailingPickerRef={trailingPickerRef}
        unbadgedPickerWidthPx={24}
        badgedPickerWidthPx={48}
        onLayoutChange={onLayoutChange}
      >
        {tabs(-1)}
      </WorkspaceTabsScroller>,
    );
    await act(async () => {});
    expect(viewport).toHaveAttribute("data-instant-reflow", "true");
  });

  it("marks collapsed chips on inactive tabs, moves expanded state on switch, and reports layout", async () => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(220);
    const onLayoutChange = vi.fn();
    const tabs = (selected: number) =>
      Array.from({ length: 12 }, (_, index) => (
        <div key={index} data-workspace-tab aria-current={index === selected}>
          <button type="button">Close {index}</button>
        </div>
      ));
    const { container, rerender } = render(
      <WorkspaceTabsScroller onLayoutChange={onLayoutChange}>{tabs(0)}</WorkspaceTabsScroller>,
    );
    expect(container.querySelector("[data-workspace-tabs-viewport]")).toHaveAttribute(
      "data-priority-collapsed",
      "true",
    );
    const firstRenderTabs = Array.from(
      container.querySelectorAll<HTMLElement>("[data-workspace-tab]"),
    );
    expect(firstRenderTabs[0]).not.toHaveAttribute("data-collapsed-chip");
    expect(firstRenderTabs[1]).toHaveAttribute("data-collapsed-chip", "true");
    expect(onLayoutChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ mode: "priority-collapse", overflowCount: expect.any(Number) }),
    );

    rerender(
      <WorkspaceTabsScroller onLayoutChange={onLayoutChange}>{tabs(11)}</WorkspaceTabsScroller>,
    );
    await act(async () => {});
    const switchedTabs = Array.from(
      container.querySelectorAll<HTMLElement>("[data-workspace-tab]"),
    );
    expect(switchedTabs[11].style.display).toBe("flex");
    expect(switchedTabs[11]).not.toHaveAttribute("data-collapsed-chip");
    expect(container.firstElementChild?.scrollLeft).toBe(0);

    rerender(
      <WorkspaceTabsScroller onLayoutChange={onLayoutChange}>
        {tabs(0).slice(0, 1)}
      </WorkspaceTabsScroller>,
    );
    await act(async () => {});
    expect(container.querySelectorAll('[style*="display: flex"]')).toHaveLength(1);
    expect(onLayoutChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ mode: "full", overflowCount: 0 }),
    );
  });
});

describe("scrollViewportToShow", () => {
  it("shows a box within the strip's visible width, when part of the strip is covered", () => {
    const { viewport } = strip(0);
    // The box ends at x=280: inside the strip's 200px, but past its first 150px.
    scrollViewportToShow(viewport, rect(230, 50));
    expect(viewport.scrollLeft).toBe(40);
    scrollViewportToShow(viewport, rect(230, 50), 150);
    expect(viewport.scrollLeft).toBe(70);
  });
});
