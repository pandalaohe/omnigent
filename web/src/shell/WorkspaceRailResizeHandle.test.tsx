import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RESIZE_HANDLE_TITLE } from "@/hooks/useResizableInlinePanel";
import { WorkspaceRailEdgeHandle, WorkspaceRailGutterHandle } from "./WorkspaceRailResizeHandle";

function handleProps(onMouseDown = vi.fn(), onKeyDown = vi.fn(), onDoubleClick = vi.fn()) {
  return {
    onMouseDown,
    onDoubleClick,
    onKeyDown,
    title: RESIZE_HANDLE_TITLE,
    role: "separator" as const,
    "aria-orientation": "vertical" as const,
    "aria-label": "Resize panel",
    "aria-disabled": false,
    tabIndex: 0,
  };
}

/** The rail with its separator, and the gutter band beside it, as a floating-panes page has. */
function renderFloatingRail({ pending = false } = {}) {
  const props = handleProps();
  const page = (shown: boolean) => (
    <div>
      <aside aria-label="Workspace">
        <WorkspaceRailEdgeHandle handleProps={props} pending={pending} bare />
      </aside>
      <WorkspaceRailGutterHandle
        onMouseDown={props.onMouseDown}
        onDoubleClick={props.onDoubleClick}
        title={props.title}
        pending={pending}
        railWidth={400}
        shown={shown}
      />
    </div>
  );
  const view = render(page(true));
  const gutter = document.querySelector<HTMLElement>("[data-workspace-rail-gutter-handle]")!;
  return { props, gutter, close: () => view.rerender(page(false)) };
}

afterEach(cleanup);

describe("the workspace rail's resize handle beside floating panes", () => {
  it("has one separator, inside the rail, for the keyboard and assistive tech", () => {
    const { gutter } = renderFloatingRail();
    const rail = screen.getByRole("complementary", { name: "Workspace" });
    const [separator] = screen.getAllByRole("separator");
    expect(screen.getAllByRole("separator")).toHaveLength(1);
    expect(rail).toContainElement(separator!);
    expect(separator).toHaveAccessibleName("Resize panel");
    expect(separator).toHaveAttribute("tabindex", "0");
    expect(separator).toHaveAttribute("title", RESIZE_HANDLE_TITLE);
    expect(gutter).toHaveAttribute("aria-hidden", "true");
    expect(gutter).toHaveAttribute("title", RESIZE_HANDLE_TITLE);
    expect(gutter).not.toHaveAttribute("tabindex");
  });

  it("drags and double-clicks from both the gutter band and edge handle", () => {
    const { props, gutter } = renderFloatingRail();
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    fireEvent.mouseDown(gutter);
    fireEvent.doubleClick(gutter);
    fireEvent.doubleClick(separator);
    expect(props.onMouseDown).toHaveBeenCalledTimes(1);
    expect(props.onDoubleClick).toHaveBeenCalledTimes(2);
    expect(gutter.style.right).toBe("395px");
    // Wide enough to grab even where the page's styles set no gap.
    expect(gutter.style.width).toBe("calc(var(--pane-gap, 5px) + 5px)");
  });

  it("neither drags, double-clicks, nor takes focus while the session is created", () => {
    const { props, gutter } = renderFloatingRail({ pending: true });
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    expect(separator).toHaveAttribute("aria-disabled", "true");
    expect(separator).toHaveAttribute("tabindex", "-1");
    expect(separator).not.toHaveAttribute("title");
    expect(gutter).not.toHaveAttribute("title");
    fireEvent.mouseDown(gutter);
    fireEvent.mouseDown(separator);
    fireEvent.doubleClick(gutter);
    fireEvent.doubleClick(separator);
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(props.onMouseDown).not.toHaveBeenCalled();
    expect(props.onDoubleClick).not.toHaveBeenCalled();
    expect(props.onKeyDown).not.toHaveBeenCalled();
  });

  it("stays mounted but hidden while the rail is closed, so the rail never becomes the last child", () => {
    const { props, gutter, close } = renderFloatingRail();
    expect(gutter).toHaveClass("md:min-[48rem]:block");
    close();
    expect(document.querySelector("[data-workspace-rail-gutter-handle]")).toBe(gutter);
    expect(gutter).not.toHaveClass("md:min-[48rem]:block");
    fireEvent.mouseDown(gutter);
    fireEvent.doubleClick(gutter);
    expect(props.onMouseDown).not.toHaveBeenCalled();
    expect(props.onDoubleClick).not.toHaveBeenCalled();
  });
});
