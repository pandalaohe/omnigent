import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { Comment } from "@/hooks/useComments";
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
  pageTextByNumber: new Map<number, string>(),
  getTextContentCalls: [] as number[],
  textDelayMs: 0,
  failPagesOnce: new Set<number>(),
  deferredTextByPage: new Map<
    number,
    { promise: Promise<string>; resolve: (text: string) => void }
  >(),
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
                getTextContent: async () => {
                  pdfjsSpy.getTextContentCalls.push(pageNumber);
                  if (pdfjsSpy.failPagesOnce.delete(pageNumber)) {
                    throw new Error(`Transient read failure on page ${pageNumber}`);
                  }
                  const deferred = pdfjsSpy.deferredTextByPage.get(pageNumber);
                  if (deferred) {
                    const text = await deferred.promise;
                    return { items: [{ str: text, hasEOL: false }] };
                  }
                  if (pdfjsSpy.textDelayMs > 0) {
                    await new Promise<void>((done) => {
                      setTimeout(done, pdfjsSpy.textDelayMs);
                    });
                  }
                  const text = pdfjsSpy.pageTextByNumber.get(pageNumber) ?? `Page ${pageNumber}`;
                  return { items: [{ str: text, hasEOL: false }] };
                },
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
      onGetTextSuccess,
      onRenderTextLayerSuccess,
      children,
    }: {
      pageNumber: number;
      width?: number;
      onLoadSuccess?: (page: {
        getViewport: (params: { scale: number }) => { width: number; height: number };
        originalWidth: number;
        originalHeight: number;
      }) => void;
      onGetTextSuccess?: (textContent: { items: { str: string; hasEOL?: boolean }[] }) => void;
      onRenderTextLayerSuccess?: () => void;
      children?: ReactNode;
    }) => {
      const pageText = pdfjsSpy.pageTextByNumber.get(pageNumber) ?? `Page ${pageNumber}`;
      React.useEffect(() => {
        const vp = pdfjsSpy.pageViewportByNumber.get(pageNumber) ?? { width: 612, height: 792 };
        onLoadSuccess?.({
          // Deliberately pass unrotated raw MediaBox (612x792) alongside rotated
          // viewport so tests verify PdfViewer uses getViewport({ scale: 1 }).
          originalWidth: 612,
          originalHeight: 792,
          getViewport: () => vp,
        });
        onGetTextSuccess?.({ items: [{ str: pageText, hasEOL: false }] });
        onRenderTextLayerSuccess?.();
      }, [pageNumber, pageText, onLoadSuccess, onGetTextSuccess, onRenderTextLayerSuccess]);
      return (
        <div
          data-testid={`pdf-page-${pageNumber}`}
          data-page-number={pageNumber}
          data-width={width}
        >
          <div className="react-pdf__Page__textContent textLayer">
            <span role="presentation">{pageText}</span>
          </div>
          {children}
        </div>
      );
    },
  };
});

import { PdfViewer } from "./PdfViewer";
import { encodeElementAnchor } from "./annotationAnchor";
import { buildSurfaceAnchor } from "./annotate/useSurfaceAnnotate";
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
    pdfjsSpy.pageTextByNumber.clear();
    pdfjsSpy.getTextContentCalls = [];
    pdfjsSpy.textDelayMs = 0;
    pdfjsSpy.failPagesOnce.clear();
    pdfjsSpy.deferredTextByPage.clear();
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
    document.getSelection()?.removeAllRanges();
    globalThis.ResizeObserver = originalResizeObserver;
  });

  it.each(["keyboard", "mouse"])(
    "preserves selected PDF lines and geometry via %s",
    async (input) => {
      const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
      const onSetActiveSelection = vi.fn();
      const { container } = render(
        <PdfViewer
          blob={blob}
          conversationId="conv_1"
          onSetActiveSelection={onSetActiveSelection}
        />,
      );
      const scroller = container.querySelector<HTMLElement>(".pdf-viewer")!;
      mockScrollContainerMetrics(scroller);
      fireEvent.scroll(scroller);
      const page = await screen.findByTestId("pdf-page-1");
      page.getBoundingClientRect = () => new DOMRect(0, 0, 400, 800);
      const range = document.createRange();
      const textLayer = page.querySelector(".textLayer")!;
      textLayer.innerHTML = "<span>Page 1</span><br><span>Caption</span>";
      range.selectNodeContents(textLayer);
      range.getClientRects = () => [new DOMRect(100, 200, 100, 200)] as unknown as DOMRectList;
      const selection = document.getSelection()!;
      selection.addRange(range);
      // jsdom does not include rendered line breaks in native selections.
      const nativeText = vi.spyOn(selection, "toString").mockReturnValue("Page 1\nCaption");
      try {
        if (input === "keyboard") {
          expect(
            fireEvent.keyDown(document.body, {
              key: "Ç",
              code: "KeyC",
              altKey: true,
              shiftKey: true,
            }),
          ).toBe(false);
          fireEvent.keyUp(document.body, { code: "KeyC" });
        } else {
          fireEvent.mouseUp(textLayer);
          fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
        }
        expect(onSetActiveSelection).toHaveBeenCalledExactlyOnceWith(
          encodePdfAnchor(1, [{ x: 0.25, y: 0.25, w: 0.25, h: 0.25 }], "Page 1\nCaption"),
        );
      } finally {
        nativeText.mockRestore();
      }
    },
  );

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

  it("searches virtualized unmounted pages, highlights mounted matches, and jumps across pages", async () => {
    pdfjsSpy.numPagesToReport = 80;
    pdfjsSpy.pageTextByNumber.set(1, "Intro: 架构设计 overview and architecture notes.");
    pdfjsSpy.pageTextByNumber.set(42, "Chapter 42: 架构设计 deep dive with second 架构设计 hit.");
    pdfjsSpy.pageTextByNumber.set(78, "Appendix: 架构设计 summary.");

    const originalGetClientRects = Range.prototype.getClientRects;
    Range.prototype.getClientRects = function () {
      const pageEl = this.startContainer.parentElement?.closest("[data-page-number]");
      const pageRect = pageEl?.getBoundingClientRect() ?? {
        left: 0,
        top: 0,
        width: 612,
        height: 792,
      };
      return [
        {
          left: pageRect.left + 40,
          top: pageRect.top + 120 + this.startOffset * 2,
          width: 80,
          height: 18,
        } as DOMRect,
      ] as unknown as DOMRectList;
    };
    const originalPageBcr = HTMLElement.prototype.getBoundingClientRect;
    const bcrSpy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: HTMLElement) {
        if (this.hasAttribute("data-page-number")) {
          return {
            left: 16,
            top: 0,
            width: 612,
            height: 792,
            right: 628,
            bottom: 792,
            x: 16,
            y: 0,
            toJSON: () => ({}),
          } as DOMRect;
        }
        return originalPageBcr.call(this);
      });

    const { restore } = installScrollToMock();
    try {
      const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
      const { container } = render(<PdfViewer blob={blob} conversationId="conv_1" />);
      await waitFor(() => expect(screen.getByText("80 pages")).toBeInTheDocument());

      // Page 42 and 78 are NOT mounted yet (virtualized).
      expect(screen.queryByTestId("pdf-page-42")).toBeNull();
      expect(screen.queryByTestId("pdf-page-78")).toBeNull();

      // Open via toolbar Find button.
      fireEvent.click(screen.getByRole("button", { name: "Find in PDF" }));
      const input = screen.getByTestId("pdf-find-input") as HTMLInputElement;
      expect(document.activeElement).toBe(input);

      // Search Chinese term across all 80 pages (including unmounted pages 42 and 78).
      fireEvent.change(input, { target: { value: "架构设计" } });
      await waitFor(() =>
        expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("1 of 4"),
      );

      // Mounted page 1 renders an active highlight overlay without mutating TextLayer.
      await waitFor(() => {
        const layer = screen.getByTestId("pdf-find-layer-1");
        expect(layer.querySelectorAll("[data-pdf-find-match]")).toHaveLength(1);
        expect(layer.querySelectorAll("[data-pdf-find-active='true']")).toHaveLength(1);
      });

      // Press Enter to jump to match 2 of 4 on virtualized page 42.
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() =>
        expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("2 of 4"),
      );
      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-42")).toBeInTheDocument());
      await waitFor(() => {
        const layer42 = screen.getByTestId("pdf-find-layer-42");
        expect(layer42.querySelectorAll("[data-pdf-find-match]")).toHaveLength(2);
        expect(layer42.querySelectorAll("[data-pdf-find-active='true']")).toHaveLength(1);
      });

      // Step to match 3 (second hit on page 42), then match 4 (page 78).
      fireEvent.click(screen.getByRole("button", { name: "Next match" }));
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("3 of 4");
      fireEvent.click(screen.getByRole("button", { name: "Next match" }));
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("4 of 4");
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-78")).toBeInTheDocument());

      // Wrap around to 1 of 4, then Shift+Enter steps backward to 4 of 4.
      fireEvent.keyDown(input, { key: "Enter" });
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("1 of 4");
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("4 of 4");

      // Invalid regex reports "Invalid pattern" without crashing.
      fireEvent.click(screen.getByRole("button", { name: "Use regular expression" }));
      fireEvent.change(input, { target: { value: "[unclosed" } });
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("Invalid pattern");

      // Esc closes the find bar and removes highlights cleanly.
      fireEvent.keyDown(input, { key: "Escape" });
      expect(screen.queryByTestId("pdf-find-bar")).toBeNull();
      expect(container.querySelectorAll("[data-pdf-find-match]")).toHaveLength(0);
    } finally {
      Range.prototype.getClientRects = originalGetClientRects;
      bcrSpy.mockRestore();
      restore();
    }
  });

  it("deduplicates and cancels in-flight deferred page scans on retype/close and retries failed pages", async () => {
    pdfjsSpy.numPagesToReport = 12;
    pdfjsSpy.pageTextByNumber.set(1, "Alpha one");
    pdfjsSpy.pageTextByNumber.set(11, "Retry target hit");
    pdfjsSpy.failPagesOnce.add(11);

    // Hold pages 6..9 in flight so we exercise real in-flight deduplication and cancellation.
    const resolvers = new Map<number, (text: string) => void>();
    for (const p of [6, 7, 8, 9]) {
      let resolvePage!: (text: string) => void;
      const promise = new Promise<string>((res) => {
        resolvePage = res;
      });
      pdfjsSpy.deferredTextByPage.set(p, { promise, resolve: resolvePage });
      resolvers.set(p, resolvePage);
    }

    const blobA = new Blob(["%PDF-1.4-A"], { type: "application/pdf" });
    const blobB = new Blob(["%PDF-1.4-B"], { type: "application/pdf" });
    const { rerender } = render(<PdfViewer blob={blobA} conversationId="conv_1" />);
    await waitFor(() => expect(screen.getByText("12 pages")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Find in PDF" }));
    const input = screen.getByTestId("pdf-find-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Alpha" } });

    // Wait until the 4 deferred pages (6..9) are genuinely in-flight.
    await waitFor(() => {
      expect(pdfjsSpy.getTextContentCalls.filter((p) => p >= 6 && p <= 9)).toHaveLength(4);
    });

    // Retyping while pages 6..9 are in-flight must reuse those promises (no duplicate reads).
    fireEvent.change(input, { target: { value: "Alpha one" } });
    await new Promise<void>((done) => {
      setTimeout(done, 20);
    });
    expect(pdfjsSpy.getTextContentCalls.filter((p) => p === 6)).toHaveLength(1);
    expect(pdfjsSpy.getTextContentCalls.filter((p) => p >= 10)).toHaveLength(0);

    // Closing while pages 6..9 are in-flight stops scheduling pages 10..12 even after they resolve.
    fireEvent.click(screen.getByRole("button", { name: "Close find" }));
    expect(screen.queryByTestId("pdf-find-bar")).toBeNull();
    act(() => {
      for (const [p, resolvePage] of resolvers) resolvePage(`Deferred page ${p}`);
    });
    await new Promise<void>((done) => {
      setTimeout(done, 20);
    });
    expect(pdfjsSpy.getTextContentCalls.filter((p) => p >= 10)).toHaveLength(0);

    // Re-opening and searching hits transient failure on page 11 -> surfaces incomplete scan,
    // does NOT cache page 11 as empty, and succeeds on the retry search.
    pdfjsSpy.deferredTextByPage.clear();
    fireEvent.click(screen.getByRole("button", { name: "Find in PDF" }));
    fireEvent.change(screen.getByTestId("pdf-find-input"), { target: { value: "Retry target" } });
    await waitFor(() =>
      expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("Scan incomplete"),
    );
    fireEvent.change(screen.getByTestId("pdf-find-input"), {
      target: { value: "Retry target hit" },
    });
    await waitFor(() => expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("1 of 1"));

    // Switching PDF resets find query and clears state.
    rerender(<PdfViewer blob={blobB} conversationId="conv_1" />);
    await waitFor(() =>
      expect((screen.getByTestId("pdf-find-input") as HTMLInputElement).value).toBe(""),
    );
  });

  it("yields Escape and omits data-escape-owner when controlled by an inactive FileViewer", async () => {
    pdfjsSpy.numPagesToReport = 2;
    const onSearchOpenChange = vi.fn();
    const ownsFindShortcut = vi.fn(() => false);
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const { container } = render(
      <PdfViewer
        blob={blob}
        conversationId="conv_1"
        searchOpen={true}
        onSearchOpenChange={onSearchOpenChange}
        ownsFindShortcut={ownsFindShortcut}
      />,
    );
    await waitFor(() => expect(screen.getByTestId("pdf-find-bar")).toBeInTheDocument());

    // Controlled PdfViewer relies on FileViewer's surface-aware data-escape-owner.
    expect(container.querySelector("[data-escape-owner]")).toBeNull();

    // Escape outside the find bar does NOT close PDF find while chat owns shortcuts.
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onSearchOpenChange).not.toHaveBeenCalled();

    // Once the file viewer owns shortcuts again, Escape closes PDF find cleanly.
    ownsFindShortcut.mockReturnValue(true);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onSearchOpenChange).toHaveBeenCalledWith(false);
  });

  it("invalidates stale highlights and pending jumps synchronously when the query changes", async () => {
    pdfjsSpy.numPagesToReport = 4;
    pdfjsSpy.pageTextByNumber.set(1, "Alpha line on page one");
    pdfjsSpy.pageTextByNumber.set(2, "Beta target on page two");

    const originalGetClientRects = Range.prototype.getClientRects;
    Range.prototype.getClientRects = function () {
      const pageEl = this.startContainer.parentElement?.closest("[data-page-number]");
      const pageRect = pageEl?.getBoundingClientRect() ?? {
        left: 0,
        top: 0,
        width: 612,
        height: 792,
      };
      return [
        {
          left: pageRect.left + 40,
          top: pageRect.top + 120 + this.startOffset * 2,
          width: 80,
          height: 18,
        } as DOMRect,
      ] as unknown as DOMRectList;
    };
    const originalPageBcr = HTMLElement.prototype.getBoundingClientRect;
    const bcrSpy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: HTMLElement) {
        if (this.hasAttribute("data-page-number")) {
          return {
            left: 16,
            top: 0,
            width: 612,
            height: 792,
            right: 628,
            bottom: 792,
            x: 16,
            y: 0,
            toJSON: () => ({}),
          } as DOMRect;
        }
        return originalPageBcr.call(this);
      });

    const { restore } = installScrollToMock();
    try {
      const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
      render(<PdfViewer blob={blob} conversationId="conv_1" />);
      await waitFor(() => expect(screen.getByText("4 pages")).toBeInTheDocument());

      fireEvent.click(screen.getByRole("button", { name: "Find in PDF" }));
      const input = screen.getByTestId("pdf-find-input") as HTMLInputElement;
      fireEvent.change(input, { target: { value: "Alpha" } });
      await waitFor(() => {
        expect(screen.getByTestId("pdf-find-layer-1")).toBeInTheDocument();
      });

      // Switch to a non-matching query: page 1 highlight layer must disappear cleanly.
      fireEvent.change(input, { target: { value: "NonExistentTerm" } });
      await waitFor(() => {
        expect(screen.queryByTestId("pdf-find-layer-1")).toBeNull();
        expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("No results");
      });

      // Switch to a page-2 query: page 1 must stay unhighlighted while page 2 highlights.
      fireEvent.change(input, { target: { value: "Beta" } });
      await waitFor(() => {
        expect(screen.getByTestId("pdf-find-status")).toHaveTextContent("1 of 1");
        expect(screen.queryByTestId("pdf-find-layer-1")).toBeNull();
      });
    } finally {
      Range.prototype.getClientRects = originalGetClientRects;
      bcrSpy.mockRestore();
      restore();
    }
  });

  it("publishes the box toggle, outlines saved boxes on their page and jumps to a selected one", async () => {
    pdfjsSpy.viewportHeight = 400;
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const anchor = buildSurfaceAnchor({
      surface: { type: "pdf", page: 150 },
      box: { x: 0.1, y: 0.5, w: 0.3, h: 0.1 },
      width: 612,
      height: 792,
      text: "",
    })!;
    const comment: Comment = {
      id: "box-1",
      conversation_id: "conv_1",
      path: "docs/report.pdf",
      start_index: 15_049_910,
      end_index: 15_049_910,
      body: "tighten this",
      status: "draft",
      created_at: 0,
      updated_at: 0,
      anchor_content: encodeElementAnchor(anchor),
      created_by: null,
    };
    const onAnnotateControlChange = vi.fn();
    const { restore } = installScrollToMock();
    try {
      const { container } = render(
        <PdfViewer
          blob={blob}
          conversationId="conv_1"
          path="docs/report.pdf"
          comments={[comment]}
          activeSelection={{
            start_index: comment.start_index,
            end_index: comment.end_index,
            anchor_content: comment.anchor_content!,
            comment_id: comment.id,
          }}
          onSetActiveSelection={vi.fn()}
          onAnnotateControlChange={onAnnotateControlChange}
        />,
      );
      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());
      await waitFor(() =>
        expect(onAnnotateControlChange).toHaveBeenLastCalledWith(
          expect.objectContaining({ on: false }),
        ),
      );
      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      act(() => {
        fireEvent.scroll(scroller);
      });
      const page = await screen.findByTestId("pdf-page-150");
      expect(page.querySelector('[data-testid="region-outline"]')).not.toBeNull();
      expect(screen.getByRole("button", { name: "Annotation 1" })).toBeInTheDocument();

      act(() => onAnnotateControlChange.mock.lastCall![0].toggle());
      await waitFor(() =>
        expect(page.querySelector('[data-testid="region-select-layer"]')).toHaveAttribute(
          "data-active",
          "true",
        ),
      );
    } finally {
      restore();
    }
  });

  it("withholds box annotation when caller-narrowed canEdit={false}", async () => {
    pdfjsSpy.numPagesToReport = 200;
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const onAnnotateControlChange = vi.fn();
    render(
      <PdfViewer
        blob={blob}
        conversationId="conv_1"
        path="docs/report.pdf"
        canEdit={false}
        onSetActiveSelection={vi.fn()}
        onAnnotateControlChange={onAnnotateControlChange}
      />,
    );
    await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());
    expect(onAnnotateControlChange.mock.calls.filter(([control]) => control !== null)).toEqual([]);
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
