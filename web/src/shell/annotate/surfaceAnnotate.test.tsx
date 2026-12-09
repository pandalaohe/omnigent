// Image/PDF box annotations: crop geometry, the drag layer, the region anchor
// and saved-box numbering, and the mode hook's save path.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { type ReactNode, createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Comment } from "@/hooks/useComments";
import { authenticatedFetch } from "@/lib/identity";
import { ELEMENT_ANCHOR_PREFIX, encodeElementAnchor } from "../annotationAnchor";
import { RegionSelectLayer, dragBox } from "./RegionSelectLayer";
import { surfaceCropGeometry } from "./surfaceCrop";
import {
  type SurfacePick,
  type UseSurfaceAnnotateArgs,
  buildSurfaceAnchor,
  surfaceAnnotations,
  useSurfaceAnnotate,
} from "./useSurfaceAnnotate";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/hooks/CommentSenderContext", () => ({ useOptionalCommentSender: () => null }));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));

const fetchMock = vi.mocked(authenticatedFetch);

function layerRect(): DOMRect {
  return {
    x: 10,
    y: 20,
    left: 10,
    top: 20,
    width: 200,
    height: 100,
    right: 210,
    bottom: 120,
    toJSON: () => ({}),
  } as DOMRect;
}

describe("surfaceCropGeometry", () => {
  it("adds a 16 px margin clipped to the source and keeps the box inside the clip", () => {
    const geometry = surfaceCropGeometry(1000, 500, { x: 0.01, y: 0.5, w: 0.2, h: 0.1 });
    expect(geometry).toEqual({
      clip: { x: 0, y: 234, w: 226, h: 82 },
      mark: { x: 10, y: 250, w: 200, h: 50 },
      scale: 1,
    });
  });

  it("scales the long edge down to 1600 px and rejects empty sources or boxes", () => {
    const geometry = surfaceCropGeometry(4000, 3000, { x: 0, y: 0, w: 1, h: 1 });
    expect(geometry?.scale).toBeCloseTo(0.4);
    expect(surfaceCropGeometry(0, 100, { x: 0, y: 0, w: 1, h: 1 })).toBeNull();
    expect(surfaceCropGeometry(100, 100, { x: 0.5, y: 0.5, w: 0, h: 0.1 })).toBeNull();
  });
});

describe("RegionSelectLayer", () => {
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(layerRect());
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  function renderLayer(active: boolean) {
    const onBox = vi.fn();
    const onSelectSaved = vi.fn();
    render(
      <RegionSelectLayer
        active={active}
        saved={[{ id: "c1", n: 1, box: { x: 0.1, y: 0.1, w: 0.2, h: 0.2 }, active: false }]}
        onBox={onBox}
        onSelectSaved={onSelectSaved}
      />,
    );
    return { layer: screen.getByTestId("region-select-layer"), onBox, onSelectSaved };
  }

  it("takes a release past 4 px as a box even with no move between, and a press as a tap", () => {
    const onBox = vi.fn();
    const onTap = vi.fn();
    render(
      <RegionSelectLayer active saved={[]} onBox={onBox} onTap={onTap} onSelectSaved={vi.fn()} />,
    );
    const layer = screen.getByTestId("region-select-layer");
    fireEvent.pointerDown(layer, { pointerId: 1, clientX: 30, clientY: 40 });
    fireEvent.pointerUp(layer, { pointerId: 1, clientX: 90, clientY: 70 });
    expect(onBox).toHaveBeenCalledTimes(1);
    expect(onTap).not.toHaveBeenCalled();
    fireEvent.pointerDown(layer, { pointerId: 2, clientX: 50, clientY: 50 });
    fireEvent.pointerUp(layer, { pointerId: 2, clientX: 52, clientY: 51 });
    expect(onTap).toHaveBeenCalledWith({ x: 42, y: 31 }, expect.anything());
    expect(onBox).toHaveBeenCalledTimes(1);
  });

  it("turns a drag into a fractional box, clamped to the layer", () => {
    const { layer, onBox } = renderLayer(true);
    expect(layer.style.touchAction).toBe("none");
    expect(layer.className).toContain("pointer-events-auto");
    fireEvent.pointerDown(layer, { pointerId: 1, clientX: 30, clientY: 40 });
    fireEvent.pointerMove(layer, { pointerId: 1, clientX: 90, clientY: 70 });
    expect(screen.getByTestId("region-draft")).toBeInTheDocument();
    fireEvent.pointerUp(layer, { pointerId: 1, clientX: 400, clientY: 70 });
    expect(onBox).toHaveBeenCalledTimes(1);
    expect(onBox.mock.calls[0]![0]).toEqual({ x: 0.1, y: 0.2, w: 0.9, h: 0.3 });
  });

  it("ignores a tap, drops a cancelled drag, and takes no gesture while inactive", () => {
    const active = renderLayer(true);
    fireEvent.pointerDown(active.layer, { pointerId: 1, clientX: 30, clientY: 40 });
    fireEvent.pointerUp(active.layer, { pointerId: 1, clientX: 32, clientY: 41 });
    fireEvent.pointerDown(active.layer, { pointerId: 2, clientX: 30, clientY: 40 });
    fireEvent.pointerMove(active.layer, { pointerId: 2, clientX: 90, clientY: 70 });
    fireEvent.pointerCancel(active.layer, { pointerId: 2 });
    fireEvent.pointerUp(active.layer, { pointerId: 2, clientX: 90, clientY: 70 });
    expect(active.onBox).not.toHaveBeenCalled();
    expect(screen.queryByTestId("region-draft")).toBeNull();
  });

  it("keeps saved boxes clickable while the mode is off", () => {
    const { layer, onBox, onSelectSaved } = renderLayer(false);
    // Everything but the numbered badges lets clicks through to the preview.
    expect(layer.className).toContain("pointer-events-none");
    expect(screen.getAllByTestId("region-outline")[0]!.className).toContain("pointer-events-none");
    expect(screen.getByRole("button", { name: "Annotation 1" }).className).toContain(
      "pointer-events-auto",
    );
    fireEvent.pointerDown(layer, { pointerId: 1, clientX: 30, clientY: 40 });
    fireEvent.pointerUp(layer, { pointerId: 1, clientX: 90, clientY: 70 });
    expect(onBox).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Annotation 1" }));
    expect(onSelectSaved).toHaveBeenCalledWith("c1");
  });

  it("dragBox rejects a zero-area drag", () => {
    expect(dragBox({ x: 5, y: 5 }, { x: 5, y: 40 }, 100, 100)).toBeNull();
  });
});

describe("surface anchors", () => {
  it("builds a canonical region anchor carrying the surface and the box text", () => {
    const anchor = buildSurfaceAnchor({
      surface: { type: "pdf", page: 3 },
      box: { x: 0.1, y: 0.2, w: 0.3, h: 0.4 },
      width: 612,
      height: 792,
      text: "  Revenue\n grew  ",
    });
    expect(anchor).toMatchObject({
      kind: "region",
      surface: { type: "pdf", page: 3 },
      rect: { x: 0.1, y: 0.2, w: 0.3, h: 0.4 },
      region: { x: 0.1, y: 0.2, w: 0.3, h: 0.4 },
      target: { label: "PDF page 3 region", text: "Revenue grew" },
      selectedText: "Revenue grew",
      page: { url: "", vw: 612, vh: 792 },
    });
  });

  it("refuses a box outside the unit square", () => {
    expect(
      buildSurfaceAnchor({
        surface: { type: "image" },
        box: { x: 0.9, y: 0, w: 0.5, h: 0.5 },
        width: 10,
        height: 10,
        text: "",
      }),
    ).toBeNull();
  });

  it("numbers this path's surface annotations in page, top, left order", () => {
    function surfaceComment(id: string, page: number, y: number, path = "doc.pdf"): Comment {
      const anchor = buildSurfaceAnchor({
        surface: { type: "pdf", page },
        box: { x: 0.1, y, w: 0.1, h: 0.1 },
        width: 100,
        height: 100,
        text: "",
      })!;
      const start = page * 100_000 + Math.round(y * 999) * 100;
      return {
        id,
        path,
        conversation_id: "conv_1",
        start_index: start,
        end_index: start,
        body: "",
        status: "draft",
        created_at: 0,
        updated_at: 0,
        anchor_content: encodeElementAnchor(anchor),
        created_by: null,
      };
    }
    const list = surfaceAnnotations(
      [
        surfaceComment("late", 2, 0.1),
        surfaceComment("early", 1, 0.5),
        surfaceComment("other-file", 1, 0.1, "other.pdf"),
      ],
      "doc.pdf",
    );
    expect(list.map((entry) => [entry.id, entry.n])).toEqual([
      ["early", 1],
      ["late", 2],
    ]);
  });
});

describe("useSurfaceAnnotate", () => {
  function setup(initial: Partial<UseSurfaceAnnotateArgs> = {}) {
    const container = document.createElement("div");
    vi.spyOn(container, "getClientRects").mockReturnValue({ length: 1 } as unknown as DOMRectList);
    const onAnnotateControlChange = vi.fn();
    const onAnnotationStacked = vi.fn();
    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const view = renderHook((props: UseSurfaceAnnotateArgs) => useSurfaceAnnotate(props), {
      initialProps: {
        sessionId: "conv_1",
        path: "photo.png",
        comments: [],
        canEdit: true,
        ready: true,
        containerRef: { current: container },
        onAnnotateControlChange,
        onAnnotationStacked,
        ...initial,
      },
      wrapper,
    });
    return { ...view, onAnnotateControlChange, onAnnotationStacked };
  }

  function makePick(): SurfacePick {
    const box = { x: 0.1, y: 0.1, w: 0.5, h: 0.5 };
    return {
      anchor: buildSurfaceAnchor({
        surface: { type: "image" },
        box,
        width: 10,
        height: 10,
        text: "",
      })!,
      screenshot: null,
      rect: { x: 0, y: 0, w: 5, h: 5 },
    };
  }

  beforeEach(() => {
    fetchMock.mockReset();
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("publishes the control only when ready and editable, and withdraws it on unmount", () => {
    const hidden = setup({ canEdit: false });
    expect(hidden.onAnnotateControlChange).toHaveBeenLastCalledWith(null);
    hidden.unmount();

    const shown = setup();
    expect(shown.onAnnotateControlChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ on: false }),
    );
    shown.unmount();
    expect(shown.onAnnotateControlChange).toHaveBeenLastCalledWith(null);
  });

  it("ignores a pick while off, holds one while on, and Escape closes it before leaving", () => {
    const { result } = setup();
    act(() => result.current.pick(makePick()));
    expect(result.current.pendingPick).toBeNull();

    act(() => result.current.toggle());
    act(() => result.current.pick(makePick()));
    expect(result.current.pendingPick?.anchor.target.label).toBe("image region");

    act(() => {
      document.body.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
      );
    });
    expect(result.current.pendingPick).toBeNull();
    expect(result.current.on).toBe(true);
    act(() => {
      document.body.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
      );
    });
    expect(result.current.on).toBe(false);
  });

  it("saves a stacked box as an element draft and reports the stack", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "c-new", start_index: 10 }),
    } as unknown as Response);
    const { result, onAnnotationStacked } = setup();
    act(() => result.current.toggle());
    act(() => result.current.pick(makePick()));
    act(() => result.current.submit("crop this", "stack"));
    expect(result.current.pendingPick).toBeNull();

    await waitFor(() => expect(onAnnotationStacked).toHaveBeenCalledTimes(1));
    const body = JSON.parse((fetchMock.mock.calls[0]![1] as RequestInit).body as string);
    expect(body.path).toBe("photo.png");
    expect(body.body).toBe("crop this");
    const anchor = JSON.parse(body.anchor_content.slice(ELEMENT_ANCHOR_PREFIX.length));
    expect(anchor.surface).toEqual({ type: "image" });
  });

  it("leaves the mode when the path changes", () => {
    const { result, rerender, onAnnotateControlChange } = setup();
    act(() => result.current.toggle());
    expect(result.current.on).toBe(true);
    rerender({
      sessionId: "conv_1",
      path: "other.png",
      comments: [],
      canEdit: true,
      ready: true,
      containerRef: { current: document.createElement("div") },
      onAnnotateControlChange,
      onAnnotationStacked: vi.fn(),
    });
    expect(result.current.on).toBe(false);
  });
});
