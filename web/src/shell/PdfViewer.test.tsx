import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { PDF_RANGE_CHUNK_SIZE, type PdfRangeSource } from "./pdfRangeHelpers";

// Unmock @tanstack/react-virtual so we test real windowing over a 200-page PDF.
vi.unmock("@tanstack/react-virtual");

interface MockLoadingTask {
  params: Record<string, unknown>;
  promise: Promise<unknown>;
  destroy: ReturnType<typeof vi.fn>;
  destroyed: boolean;
  resolve: (pdf: unknown) => void;
  reject: (err: Error) => void;
}

const pdfjsSpy = vi.hoisted(() => ({
  tasks: [] as MockLoadingTask[],
  numPagesToReport: 200,
  autoResolve: true,
  pageViewportByNumber: new Map<number, { width: number; height: number }>(),
}));

vi.hoisted(() => {
  // PdfViewer creates a module-scoped Web Worker for pdf.js at import time.
  if (typeof globalThis.Worker === "undefined") {
    globalThis.Worker = class {
      postMessage() {}
      terminate() {}
      addEventListener() {}
      removeEventListener() {}
      dispatchEvent() {
        return false;
      }
      onmessage = null;
      onmessageerror = null;
      onerror = null;
    } as unknown as typeof Worker;
  }
});

vi.mock("@/hooks/usePermissions", () => ({
  useCanEdit: () => true,
}));

vi.mock("react-pdf", async () => {
  const React = await import("react");
  const { PDFDataRangeTransport } = await import("pdfjs-dist");
  return {
    pdfjs: {
      GlobalWorkerOptions: { workerPort: null as Worker | null },
      PDFDataRangeTransport,
      getDocument: (params: Record<string, unknown>) => {
        let resolve!: (pdf: unknown) => void;
        let reject!: (err: Error) => void;
        const promise = new Promise<unknown>((res, rej) => {
          resolve = res;
          reject = rej;
        });
        const task: MockLoadingTask = {
          params,
          promise,
          destroyed: false,
          destroy: vi.fn(async () => {
            task.destroyed = true;
            const range = params.range as { abort?: () => void } | undefined;
            range?.abort?.();
            reject(new Error("Destroyed"));
          }),
          resolve,
          reject,
        };
        pdfjsSpy.tasks.push(task);
        if (pdfjsSpy.autoResolve) {
          queueMicrotask(() => {
            if (task.destroyed) return;
            resolve({
              numPages: pdfjsSpy.numPagesToReport,
              destroy: vi.fn(async () => {}),
              getPage: async (pageNumber: number) => ({
                getViewport: () =>
                  pdfjsSpy.pageViewportByNumber.get(pageNumber) ?? { width: 612, height: 792 },
              }),
            });
          });
        }
        return task;
      },
    },
    Page: ({
      pageNumber,
      width,
      onLoadSuccess,
      children,
    }: {
      pageNumber: number;
      width?: number;
      onLoadSuccess?: (page: {
        getViewport: (params: { scale: number }) => { width: number; height: number };
        originalWidth: number;
        originalHeight: number;
      }) => void;
      children?: ReactNode;
    }) => {
      React.useEffect(() => {
        const vp = pdfjsSpy.pageViewportByNumber.get(pageNumber) ?? { width: 612, height: 792 };
        onLoadSuccess?.({
          // Deliberately pass unrotated raw MediaBox (612x792) alongside rotated
          // viewport so tests verify PdfViewer uses getViewport({ scale: 1 }).
          originalWidth: 612,
          originalHeight: 792,
          getViewport: () => vp,
        });
      }, [pageNumber, onLoadSuccess]);
      return (
        <div
          data-testid={`pdf-page-${pageNumber}`}
          data-page-number={pageNumber}
          data-width={width}
        >
          Page {pageNumber}
          {children}
        </div>
      );
    },
  };
});

import { PdfViewer } from "./PdfViewer";
import { AuthenticatedPdfRangeTransport } from "./pdfRangeTransport";

function mockScrollContainerMetrics(
  container: HTMLElement,
  { width = 644, height = 900 }: { width?: number; height?: number } = {},
) {
  Object.defineProperty(container, "clientWidth", { configurable: true, value: width });
  Object.defineProperty(container, "clientHeight", { configurable: true, value: height });
  Object.defineProperty(container, "offsetHeight", { configurable: true, value: height });
  Object.defineProperty(container, "scrollHeight", {
    configurable: true,
    get() {
      const inner = container.querySelector<HTMLElement>(".react-pdf__Document > div");
      const parsed = inner ? Number.parseFloat(inner.style.height) : 0;
      return Number.isFinite(parsed) && parsed > height ? parsed : height;
    },
  });
  container.getBoundingClientRect = () =>
    ({
      width,
      height,
      top: 0,
      left: 0,
      bottom: height,
      right: width,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    }) as DOMRect;
}

function installScrollToMock() {
  const originalScrollTo = Element.prototype.scrollTo;
  const scrollToSpy = vi.fn(function (this: HTMLElement, options: ScrollToOptions | number) {
    const top = typeof options === "number" ? undefined : options?.top;
    if (typeof top === "number") {
      Object.defineProperty(this, "scrollTop", {
        configurable: true,
        writable: true,
        value: top,
      });
      queueMicrotask(() => {
        this.dispatchEvent(new Event("scroll"));
      });
    }
  });
  Element.prototype.scrollTo = scrollToSpy as unknown as typeof Element.prototype.scrollTo;
  return {
    scrollToSpy,
    restore: () => {
      Element.prototype.scrollTo = originalScrollTo;
    },
  };
}

describe("PdfViewer virtualization and range streaming", () => {
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    pdfjsSpy.tasks = [];
    pdfjsSpy.numPagesToReport = 200;
    pdfjsSpy.autoResolve = true;
    pdfjsSpy.pageViewportByNumber.clear();
    globalThis.ResizeObserver = class {
      private cb: ResizeObserverCallback;
      constructor(cb: ResizeObserverCallback) {
        this.cb = cb;
      }
      observe(target: Element) {
        const el = target as HTMLElement;
        if (el.classList.contains("pdf-viewer")) {
          mockScrollContainerMetrics(el, { width: 644, height: 900 });
          this.cb(
            [
              {
                target: el,
                contentRect: el.getBoundingClientRect(),
                borderBoxSize: [{ inlineSize: 644, blockSize: 900 }],
                contentBoxSize: [{ inlineSize: 644, blockSize: 900 }],
                devicePixelContentBoxSize: [{ inlineSize: 644, blockSize: 900 }],
              } as unknown as ResizeObserverEntry,
            ],
            this as unknown as ResizeObserver,
          );
        }
      }
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  });

  afterEach(() => {
    cleanup();
    globalThis.ResizeObserver = originalResizeObserver;
  });

  it("mounts only visible pages plus overscan for a 200-page PDF and updates on scroll", async () => {
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const { container } = render(<PdfViewer blob={blob} conversationId="conv_1" />);

    await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());

    const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
    mockScrollContainerMetrics(scroller, { width: 644, height: 900 });
    act(() => {
      fireEvent.scroll(scroller);
    });

    await waitFor(() => {
      expect(screen.getByTestId("pdf-page-1")).toBeInTheDocument();
    });

    const initialMounted = container.querySelectorAll("[data-page-number]");
    expect(initialMounted.length).toBeGreaterThan(0);
    expect(initialMounted.length).toBeLessThan(12);
    expect(screen.queryByTestId("pdf-page-100")).toBeNull();
    expect(screen.queryByTestId("pdf-page-200")).toBeNull();

    // Scroll roughly halfway down (~page 100: 100 * (792 + 16) = 80_800px).
    act(() => {
      Object.defineProperty(scroller, "scrollTop", {
        configurable: true,
        writable: true,
        value: 80_800,
      });
      fireEvent.scroll(scroller);
    });

    await waitFor(() => {
      const mountedPages = Array.from(container.querySelectorAll("[data-page-number]")).map((el) =>
        Number(el.getAttribute("data-page-number")),
      );
      expect(mountedPages.some((p) => p >= 95 && p <= 105)).toBe(true);
      expect(mountedPages).not.toContain(1);
      expect(mountedPages.length).toBeLessThan(12);
    });
  });

  it("destroys the pending PDF.js loading task immediately on unmount and isolates source switches", async () => {
    pdfjsSpy.autoResolve = false;
    const rangeA: PdfRangeSource = {
      url: "/v1/sessions/conv_1/resources/environments/default/filesystem/a.pdf?download=true&wake=false",
      totalBytes: 5 * 1024 * 1024,
      initialBytes: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
      chunkSize: PDF_RANGE_CHUNK_SIZE,
      etag: '"a"',
    };
    const rangeB: PdfRangeSource = {
      url: "/v1/sessions/conv_1/resources/environments/default/filesystem/b.pdf?download=true&wake=false",
      totalBytes: 2 * 1024 * 1024,
      initialBytes: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
      chunkSize: PDF_RANGE_CHUNK_SIZE,
      etag: '"b"',
    };

    const { rerender, unmount } = render(<PdfViewer pdfRange={rangeA} conversationId="conv_1" />);

    await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(1));
    const taskA = pdfjsSpy.tasks[0]!;
    expect(taskA.params.range).toBeInstanceOf(AuthenticatedPdfRangeTransport);
    expect(taskA.params.length).toBe(rangeA.totalBytes);
    expect(taskA.params.rangeChunkSize).toBe(PDF_RANGE_CHUNK_SIZE);
    expect(taskA.params.disableAutoFetch).toBe(true);
    expect(taskA.params.disableStream).toBe(true);

    // Switching sources destroys taskA immediately and pairs taskB only with rangeB.
    rerender(<PdfViewer pdfRange={rangeB} conversationId="conv_1" />);
    await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(2));
    expect(taskA.destroy).toHaveBeenCalled();
    expect(taskA.destroyed).toBe(true);

    const taskB = pdfjsSpy.tasks[1]!;
    expect(taskB.params.range).toBeInstanceOf(AuthenticatedPdfRangeTransport);
    expect(taskB.params.range).not.toBe(taskA.params.range);
    expect(taskB.params.length).toBe(rangeB.totalBytes);

    // Late rejection from taskA must not error out taskB.
    taskA.reject(new Error("late failure"));
    await Promise.resolve();
    expect(screen.queryByText("Unable to render PDF.")).toBeNull();

    // Unmounting while taskB is still pending destroys taskB immediately.
    unmount();
    expect(taskB.destroy).toHaveBeenCalled();
    expect(taskB.destroyed).toBe(true);
  });

  it("scrolls an off-screen comment highlight into the visible viewport on page 150", async () => {
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const anchor = encodePdfAnchor(150, [{ x: 0.1, y: 0.8, w: 0.3, h: 0.04 }], "Late quote");
    const { restore } = installScrollToMock();
    try {
      const { container } = render(
        <PdfViewer blob={blob} conversationId="conv_1" activeSelection={anchor} />,
      );

      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());
      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-150")).toBeInTheDocument());

      const row = container.querySelector<HTMLElement>("[data-index='149']");
      expect(row).not.toBeNull();
      const translateMatch = /translateY\((-?\d+(?:\.\d+)?)px\)/.exec(row!.style.transform);
      const rowTop = Number(translateMatch?.[1]);
      const rowHeight = Number.parseFloat(row!.style.height);
      const highlightTop = rowTop + 0.8 * rowHeight;
      const highlightBottom = rowTop + 0.84 * rowHeight;
      const viewportTop = scroller.scrollTop;
      const viewportBottom = viewportTop + scroller.clientHeight;
      expect(highlightBottom).toBeGreaterThan(viewportTop);
      expect(highlightTop).toBeLessThan(viewportBottom);
    } finally {
      restore();
    }
  });

  it("sizes rotated pages from getViewport without overlapping the next row and preserves reading position across zoom", async () => {
    // Page 2 is rotated 90° (landscape 792x612 -> ratio 612/792 instead of 792/612).
    pdfjsSpy.pageViewportByNumber.set(2, { width: 792, height: 612 });
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const { restore } = installScrollToMock();
    try {
      const { container } = render(<PdfViewer blob={blob} conversationId="conv_1" />);
      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());

      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      act(() => {
        fireEvent.scroll(scroller);
      });

      // Wait for page 2's rotated viewport height to apply (~473px at 612px width)
      // and verify row 3 starts strictly below row 2's bottom (no overlap).
      await waitFor(() => {
        const row2 = container.querySelector<HTMLElement>("[data-index='1']");
        const row3 = container.querySelector<HTMLElement>("[data-index='2']");
        expect(row2).not.toBeNull();
        expect(row3).not.toBeNull();
        const row2Height = Number.parseFloat(row2!.style.height);
        const row2Top = Number(
          /translateY\((-?\d+(?:\.\d+)?)px\)/.exec(row2!.style.transform)?.[1],
        );
        const row3Top = Number(
          /translateY\((-?\d+(?:\.\d+)?)px\)/.exec(row3!.style.transform)?.[1],
        );
        expect(row2Height).toBeLessThan(550);
        expect(row3Top).toBeGreaterThanOrEqual(row2Top + row2Height + 16);
      });

      // Scroll to page 150, then zoom from 100% -> 125% and verify page 150 stays visible.
      const page150Offset = 149 * (792 + 16);
      act(() => {
        Object.defineProperty(scroller, "scrollTop", {
          configurable: true,
          writable: true,
          value: page150Offset,
        });
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-150")).toBeInTheDocument());

      fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
      await waitFor(() => expect(screen.getByText("125%")).toBeInTheDocument());
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-150")).toBeInTheDocument());
    } finally {
      restore();
    }
  });

  it("shows the truncated banner and error message without loading pdf.js for truncated data", () => {
    render(
      <PdfViewer
        data={{
          object: "session.environment.filesystem.file_content",
          path: "huge.pdf",
          content_type: "application/pdf",
          encoding: "base64",
          content: "",
          bytes: 10_000_000,
          truncated: true,
        }}
        conversationId="conv_1"
      />,
    );
    expect(
      screen.getByText("PDF is too large to preview (truncated by the server)."),
    ).toBeInTheDocument();
    expect(pdfjsSpy.tasks).toHaveLength(0);
  });
});
