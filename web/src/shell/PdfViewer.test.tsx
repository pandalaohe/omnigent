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
  onPassword: ((callback: (password: string) => void, reason: number) => void) | null;
  resolve: (pdf: unknown) => void;
  reject: (err: Error) => void;
}

const pdfjsSpy = vi.hoisted(() => ({
  tasks: [] as MockLoadingTask[],
  sharedWorker: { id: "shared-pdf-worker", destroyed: false },
  numPagesToReport: 200,
  autoResolve: true,
  viewportHeight: 900,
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
    PasswordResponses: {
      NEED_PASSWORD: 1,
      INCORRECT_PASSWORD: 2,
    },
    pdfjs: {
      GlobalWorkerOptions: { workerPort: null as Worker | null },
      PDFDataRangeTransport,
      PDFWorker: {
        fromPort: () => pdfjsSpy.sharedWorker,
      },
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
          onPassword: null,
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
      const maxScroll = Math.max(0, this.scrollHeight - this.clientHeight);
      const clamped = Math.max(0, Math.min(top, maxScroll));
      Object.defineProperty(this, "scrollTop", {
        configurable: true,
        writable: true,
        value: clamped,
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
    pdfjsSpy.viewportHeight = 900;
    pdfjsSpy.pageViewportByNumber.clear();
    globalThis.ResizeObserver = class {
      private cb: ResizeObserverCallback;
      constructor(cb: ResizeObserverCallback) {
        this.cb = cb;
      }
      observe(target: Element) {
        const el = target as HTMLElement;
        if (el.classList.contains("pdf-viewer")) {
          const height = pdfjsSpy.viewportHeight;
          mockScrollContainerMetrics(el, { width: 644, height });
          this.cb(
            [
              {
                target: el,
                contentRect: el.getBoundingClientRect(),
                borderBoxSize: [{ inlineSize: 644, blockSize: height }],
                contentBoxSize: [{ inlineSize: 644, blockSize: height }],
                devicePixelContentBoxSize: [{ inlineSize: 644, blockSize: height }],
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

  it("passes the shared PDFWorker, destroys pending tasks on switch/unmount, and handles password and stale re-probe", async () => {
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
    const onRangeStale = vi.fn();

    const { rerender, unmount } = render(
      <PdfViewer pdfRange={rangeA} conversationId="conv_1" onRangeStale={onRangeStale} />,
    );

    await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(1));
    const taskA = pdfjsSpy.tasks[0]!;
    expect(taskA.params.worker).toBe(pdfjsSpy.sharedWorker);
    expect(taskA.params.range).toBeInstanceOf(AuthenticatedPdfRangeTransport);
    expect(taskA.params.length).toBe(rangeA.totalBytes);
    expect(taskA.params.rangeChunkSize).toBe(PDF_RANGE_CHUNK_SIZE);
    expect(taskA.params.disableAutoFetch).toBe(true);
    expect(taskA.params.disableStream).toBe(true);

    // Password prompt callback is installed and forwards user input.
    const promptSpy = vi.spyOn(window, "prompt").mockReturnValueOnce("secret-pw");
    const pwCallback = vi.fn();
    taskA.onPassword?.(pwCallback, 1);
    expect(promptSpy).toHaveBeenCalledWith("Enter the password to open this PDF file.");
    expect(pwCallback).toHaveBeenCalledWith("secret-pw");
    promptSpy.mockRestore();

    // Switching sources clears onPassword and destroys taskA immediately.
    const savedOnPassword = taskA.onPassword;
    rerender(<PdfViewer pdfRange={rangeB} conversationId="conv_1" onRangeStale={onRangeStale} />);
    await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(2));
    expect(taskA.onPassword).toBeNull();
    expect(() => savedOnPassword?.(vi.fn(), 1)).toThrow();
    expect(taskA.destroy).toHaveBeenCalled();
    expect(taskA.destroyed).toBe(true);

    const taskB = pdfjsSpy.tasks[1]!;
    expect(taskB.params.worker).toBe(pdfjsSpy.sharedWorker);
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

  it("triggers onRangeStale once and destroys the stale task when a ranged PDF changes mid-read", async () => {
    pdfjsSpy.autoResolve = false;
    const range: PdfRangeSource = {
      url: "/v1/sessions/conv_1/resources/environments/default/filesystem/live.pdf?download=true&wake=false",
      totalBytes: 200_000,
      initialBytes: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
      chunkSize: PDF_RANGE_CHUNK_SIZE,
      etag: '"v1"',
    };
    const staleRes = new Response(new Uint8Array(100), {
      status: 200,
      headers: { etag: '"v2"' },
    });
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(staleRes);
    let resolveRefetch!: () => void;
    const onRangeStale = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveRefetch = resolve;
        }),
    );

    try {
      render(<PdfViewer pdfRange={range} conversationId="conv_1" onRangeStale={onRangeStale} />);
      await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(1));
      const task = pdfjsSpy.tasks[0]!;
      const transport = task.params.range as AuthenticatedPdfRangeTransport;
      transport.requestDataRange(65536, 131072);

      await waitFor(() => expect(onRangeStale).toHaveBeenCalledTimes(1));
      expect(task.destroy).toHaveBeenCalled();

      // If refetch settles without producing a new source, viewer surfaces error rather than hanging.
      act(() => resolveRefetch());
      await waitFor(() => expect(screen.getByText("Unable to render PDF.")).toBeInTheDocument());
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it("scrolls a bottom highlight on the last page into a short viewport and keeps zoom position independent", async () => {
    // Use a 400px viewport so centering a 792px page leaves y=0.92 offscreen;
    // the highlight must still intersect [scrollTop, scrollTop + clientHeight].
    pdfjsSpy.viewportHeight = 400;
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const anchor = encodePdfAnchor(200, [{ x: 0.1, y: 0.92, w: 0.3, h: 0.04 }], "Last-page footer");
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
      await waitFor(() => expect(screen.getByTestId("pdf-page-200")).toBeInTheDocument());

      const row = container.querySelector<HTMLElement>("[data-index='199']");
      expect(row).not.toBeNull();
      const translateMatch = /translateY\((-?\d+(?:\.\d+)?)px\)/.exec(row!.style.transform);
      const rowTop = Number(translateMatch?.[1]);
      const rowHeight = Number.parseFloat(row!.style.height);
      const highlightTop = rowTop + 0.92 * rowHeight;
      const highlightBottom = rowTop + 0.96 * rowHeight;
      const viewportTop = scroller.scrollTop;
      const viewportBottom = viewportTop + scroller.clientHeight;
      expect(highlightBottom).toBeGreaterThan(viewportTop);
      expect(highlightTop).toBeLessThan(viewportBottom);

      // Scroll away to page 50 and zoom to 125%: activeSelection must NOT snap back to page 200.
      act(() => {
        Object.defineProperty(scroller, "scrollTop", {
          configurable: true,
          writable: true,
          value: 49 * (792 + 16),
        });
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-50")).toBeInTheDocument());

      fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
      await waitFor(() => expect(screen.getByText("125%")).toBeInTheDocument());
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-50")).toBeInTheDocument());
      expect(screen.queryByTestId("pdf-page-200")).toBeNull();
    } finally {
      restore();
    }
  });

  it("sizes rotated pages from getViewport without overlap, resets row sizes across doc switch, and preserves zoom position", async () => {
    // Doc A: Page 2 is rotated 90° (landscape 792x612 -> ~473px at 612px width).
    pdfjsSpy.pageViewportByNumber.set(2, { width: 792, height: 612 });
    const blobA = new Blob(["%PDF-1.4-A"], { type: "application/pdf" });
    const blobB = new Blob(["%PDF-1.4-B"], { type: "application/pdf" });
    const { restore } = installScrollToMock();
    try {
      const { container, rerender } = render(<PdfViewer blob={blobA} conversationId="conv_1" />);
      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());

      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      act(() => {
        fireEvent.scroll(scroller);
      });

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

      // Switch to Doc B where page 2 is normal portrait (792px): Doc A's 473px must not persist.
      pdfjsSpy.pageViewportByNumber.clear();
      rerender(<PdfViewer blob={blobB} conversationId="conv_1" />);
      await waitFor(() => {
        const row2 = container.querySelector<HTMLElement>("[data-index='1']");
        expect(row2).not.toBeNull();
        expect(Number.parseFloat(row2!.style.height)).toBe(792);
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

  it("repositions a pending comment highlight jump when delayed page-1 geometry settles", async () => {
    pdfjsSpy.viewportHeight = 400;
    pdfjsSpy.autoResolve = false;
    pdfjsSpy.pageViewportByNumber.set(200, { width: 792, height: 612 });
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const anchor = encodePdfAnchor(200, [{ x: 0.1, y: 0.92, w: 0.3, h: 0.04 }], "Delayed jump");
    const { restore } = installScrollToMock();
    try {
      const { container } = render(
        <PdfViewer blob={blob} conversationId="conv_1" activeSelection={anchor} />,
      );
      await waitFor(() => expect(pdfjsSpy.tasks).toHaveLength(1));
      let resolvePage1!: (page: { getViewport: () => { width: number; height: number } }) => void;
      const page1Promise = new Promise<{ getViewport: () => { width: number; height: number } }>(
        (resolve) => {
          resolvePage1 = resolve;
        },
      );
      act(() => {
        pdfjsSpy.tasks[0]!.resolve({
          numPages: 200,
          destroy: vi.fn(async () => {}),
          getPage: async () => page1Promise,
        });
      });

      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());

      // Deliver the browser's async scroll event in a macrotask (after microtasks)
      // BEFORE page-1 geometry settles, confirming our own scrollTo does not cancel
      // the pending highlight re-alignment.
      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
      act(() => {
        fireEvent.scroll(scroller);
      });

      // Now settle page-1 with a landscape aspect ratio (792x612 instead of default 612x792),
      // changing the whole document's row geometry after the initial comment jump.
      act(() => {
        resolvePage1({ getViewport: () => ({ width: 792, height: 612 }) });
      });

      await waitFor(() => {
        act(() => {
          fireEvent.scroll(scroller);
        });
        const row = container.querySelector<HTMLElement>("[data-index='199']");
        expect(row).not.toBeNull();
        const rowHeight = Number.parseFloat(row!.style.height);
        expect(rowHeight).toBeLessThan(550);
        const rowTop = Number(/translateY\((-?\d+(?:\.\d+)?)px\)/.exec(row!.style.transform)?.[1]);
        const highlightTop = rowTop + 0.92 * rowHeight;
        const highlightBottom = rowTop + 0.96 * rowHeight;
        expect(highlightBottom).toBeGreaterThan(scroller.scrollTop);
        expect(highlightTop).toBeLessThan(scroller.scrollTop + scroller.clientHeight);
      });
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

  it("reports page-1 natural width (points * 96/72 + 48) via onContentFitWidth", async () => {
    const onContentFitWidth = vi.fn();
    pdfjsSpy.pageViewportByNumber.set(1, { width: 612, height: 792 });
    render(
      <PdfViewer
        blob={new Blob(["%PDF-1.4"], { type: "application/pdf" })}
        conversationId="conv_1"
        onContentFitWidth={onContentFitWidth}
      />,
    );
    await waitFor(() => {
      // Letter: 612 pt * 96 / 72 + 48 = 864 px.
      expect(onContentFitWidth).toHaveBeenCalledWith(864);
    });
  });
});
