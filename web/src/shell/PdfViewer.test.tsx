import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { PDF_RANGE_CHUNK_SIZE, type PdfRangeSource } from "./pdfRangeHelpers";

// Unmock @tanstack/react-virtual so we test real windowing over a 200-page PDF.
vi.unmock("@tanstack/react-virtual");

const docPropsSpy = vi.hoisted(() => ({
  file: null as unknown,
  options: undefined as Record<string, unknown> | undefined,
  onLoadSuccess: undefined as
    | ((doc: {
        numPages: number;
        getPage: (
          pageNumber: number,
        ) => Promise<{ getViewport: () => { width: number; height: number } }>;
      }) => void)
    | undefined,
  onLoadError: undefined as ((error: Error) => void) | undefined,
  numPagesToReport: 200,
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
    },
    Document: ({
      file,
      options,
      onLoadSuccess,
      onLoadError,
      children,
      className,
    }: {
      file: unknown;
      options?: Record<string, unknown>;
      onLoadSuccess?: typeof docPropsSpy.onLoadSuccess;
      onLoadError?: (error: Error) => void;
      children?: ReactNode;
      className?: string;
    }) => {
      docPropsSpy.file = file;
      docPropsSpy.options = options;
      docPropsSpy.onLoadSuccess = onLoadSuccess;
      docPropsSpy.onLoadError = onLoadError;
      React.useEffect(() => {
        if (!file) return;
        onLoadSuccess?.({
          numPages: docPropsSpy.numPagesToReport,
          getPage: async () => ({
            getViewport: () => ({ width: 612, height: 792 }),
          }),
        });
      }, [file, onLoadSuccess]);
      return (
        <div data-testid="mock-pdf-document" className={className}>
          {children}
        </div>
      );
    },
    Page: ({
      pageNumber,
      width,
      children,
    }: {
      pageNumber: number;
      width?: number;
      children?: ReactNode;
    }) => (
      <div data-testid={`pdf-page-${pageNumber}`} data-page-number={pageNumber} data-width={width}>
        Page {pageNumber}
        {children}
      </div>
    ),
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
      const inner = container.querySelector<HTMLElement>("[data-testid='mock-pdf-document'] > div");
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

describe("PdfViewer virtualization and range streaming", () => {
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    docPropsSpy.file = null;
    docPropsSpy.options = undefined;
    docPropsSpy.numPagesToReport = 200;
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
    expect(scroller).not.toBeNull();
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

  it("wires AuthenticatedPdfRangeTransport with disableAutoFetch/disableStream and aborts on unmount", async () => {
    const pdfRange: PdfRangeSource = {
      url: "/v1/sessions/conv_1/resources/environments/default/filesystem/book.pdf?download=true&wake=false",
      totalBytes: 5 * 1024 * 1024,
      initialBytes: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
      chunkSize: PDF_RANGE_CHUNK_SIZE,
    };

    const { unmount } = render(<PdfViewer pdfRange={pdfRange} conversationId="conv_1" />);

    await waitFor(() => {
      const file = docPropsSpy.file as { range?: unknown; length?: number } | null;
      expect(file?.range).toBeInstanceOf(AuthenticatedPdfRangeTransport);
      expect(file?.length).toBe(pdfRange.totalBytes);
    });

    expect(docPropsSpy.options).toEqual({
      rangeChunkSize: PDF_RANGE_CHUNK_SIZE,
      disableAutoFetch: true,
      disableStream: true,
    });

    const transport = (docPropsSpy.file as { range: AuthenticatedPdfRangeTransport }).range;
    const abortSpy = vi.spyOn(transport, "abort");
    unmount();
    expect(abortSpy).toHaveBeenCalledTimes(1);
  });

  it("scrolls to an off-screen page when activeSelection targets a comment on page 150", async () => {
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    const anchor = encodePdfAnchor(150, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Late quote");
    const scrollToSpy = vi.fn(function (this: HTMLElement, options: ScrollToOptions | number) {
      const top = typeof options === "number" ? undefined : options?.top;
      if (typeof top === "number") {
        Object.defineProperty(this, "scrollTop", {
          configurable: true,
          writable: true,
          value: top,
        });
        // Real browsers dispatch `scroll` asynchronously after scrollTo().
        queueMicrotask(() => {
          this.dispatchEvent(new Event("scroll"));
        });
      }
    });
    const originalScrollTo = Element.prototype.scrollTo;
    Element.prototype.scrollTo = scrollToSpy as unknown as typeof Element.prototype.scrollTo;
    try {
      const { container } = render(
        <PdfViewer blob={blob} conversationId="conv_1" activeSelection={anchor} />,
      );

      await waitFor(() => expect(screen.getByText("200 pages")).toBeInTheDocument());
      expect(scrollToSpy).toHaveBeenCalled();
      const scroller = container.querySelector(".pdf-viewer") as HTMLElement;
      expect(scroller.scrollTop).toBeGreaterThan(100_000);
      act(() => {
        fireEvent.scroll(scroller);
      });
      await waitFor(() => expect(screen.getByTestId("pdf-page-150")).toBeInTheDocument());
    } finally {
      Element.prototype.scrollTo = originalScrollTo;
    }
  });

  it("shows the truncated banner and error message without mounting Document for truncated data", () => {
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
    expect(screen.queryByTestId("mock-pdf-document")).toBeNull();
  });
});
