// Render a PDF file inline via react-pdf (pdf.js). Mirrors ImageViewer's blob
// lifecycle: build an object URL from the file response, revoke on cleanup, and
// treat a truncated (partial, unparseable) byte stream as an error.
//
// The pages render in a scrollable column fit to the container width, with a
// small toolbar for zoom and page count. This module is lazy-loaded from
// CodeViewer, so the react-pdf/pdf.js bundle and its worker only load when a PDF
// is actually opened.
//
// Comment support: text-layer selections open the comments panel (same flow as
// code/markdown/HTML). Saved comments paint browser-only highlight overlays on
// top of the rendered pages — nothing is written into the PDF bytes.

import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { Document, Page, pdfjs } from "react-pdf";
import "react-pdf/dist/Page/AnnotationLayer.css";
import "react-pdf/dist/Page/TextLayer.css";
import { MessageSquarePlusIcon, MinusIcon, PlusIcon } from "lucide-react";
import { fileContentToBlob, type FileContentResponse } from "@/hooks/useFileContent";
import type { Comment } from "@/hooks/useComments";
import { useCanEdit } from "@/hooks/usePermissions";
import { Button } from "@/components/ui/button";
import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import type { ActiveSelection } from "./codeViewerHelpers";
import {
  commentsMatchOffsets,
  decodePdfAnchor,
  encodePdfAnchor,
  findPageElement,
  getPageNumber,
  getSelectionNormalizedRects,
  highlightRectsForPage,
} from "./pdfCommentHelpers";
import type { PdfRangeSource } from "./pdfRangeHelpers";
import { AuthenticatedPdfRangeTransport } from "./pdfRangeTransport";
import { TruncatedBanner } from "./TruncatedBanner";
import "./pdfViewer.css";

// Point pdf.js at its worker via a real Worker instance, mirroring
// monacoSetup.ts. Only the `new Worker(new URL(..., import.meta.url))` pattern
// gets emitted as a content-hashed asset by BOTH Vite (standalone) and the
// embed library build (which the universe monolith's rspack then re-emits). A
// `workerSrc` string — whether from `?url` or `new URL(...).toString()` — is
// treated as a generic asset and INLINED as a `data:` URL in the embed lib
// build; the browser can't load a module worker from a data: URL, which is why
// managed omnigent failed to render PDFs.
//
// Eager at module scope, but this module is lazy-loaded (only when a PDF opens,
// via CodeViewer) so the worker is created once and reused for the app
// lifetime. It bypasses pdf.js's fake-worker fallback, so a restrictive worker
// CSP or a non-Worker environment (jsdom) throws on import — importing tests
// must mock this module (CodeViewer.test.tsx already mocks ./PdfViewer).
// The app's pdfjs-dist must match react-pdf's; Dependabot skips it (.github/dependabot.yml).
pdfjs.GlobalWorkerOptions.workerPort = new Worker(
  new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url),
  { type: "module" },
);

const MIN_SCALE = 0.5;
const MAX_SCALE = 3;
const SCALE_STEP = 0.25;
const DEFAULT_PAGE_ASPECT_RATIO = 792 / 612;
const DEFAULT_PAGE_WIDTH_PX = 612;
const PAGE_GAP_PX = 16;
const VIRTUAL_OVERSCAN = 2;
const EMPTY_COMMENTS: Comment[] = [];

interface FloatingAnchor {
  x: number;
  y: number;
  selection: ActiveSelection;
}

export interface PdfViewerProps {
  blob?: Blob;
  pdfRange?: PdfRangeSource;
  data?: FileContentResponse;
  conversationId: string;
  comments?: Comment[];
  activeSelection?: ActiveSelection | null;
  onSetActiveSelection?: (sel: ActiveSelection | null) => void;
}

function centered(message: string, tone: "muted" | "error" = "muted") {
  return (
    <div
      className={
        tone === "error"
          ? "flex items-center justify-center p-8 text-destructive text-ui"
          : "flex items-center justify-center p-8 text-muted-foreground text-ui"
      }
    >
      {message}
    </div>
  );
}

function PdfCommentHighlights({
  page,
  comments,
  activeSelection,
  onCommentClick,
}: {
  page: number;
  comments: Comment[];
  activeSelection: ActiveSelection | null;
  onCommentClick: (comment: Comment) => void;
}) {
  const highlights = highlightRectsForPage(page, comments, activeSelection);
  if (highlights.length === 0) return null;

  return (
    <div className="pdf-comment-layer" aria-hidden>
      {highlights.map((h) =>
        h.rects.map((rect) => (
          <div
            key={`${h.key}-${rect.x}-${rect.y}-${rect.w}-${rect.h}`}
            className={cn("pdf-comment", h.active && "pdf-comment-active")}
            style={{
              left: `${rect.x * 100}%`,
              top: `${rect.y * 100}%`,
              width: `${rect.w * 100}%`,
              height: `${rect.h * 100}%`,
            }}
            onClick={(e) => {
              e.stopPropagation();
              if (h.comment) onCommentClick(h.comment);
            }}
          />
        )),
      )}
    </div>
  );
}

export function PdfViewer({
  blob,
  pdfRange,
  data,
  conversationId,
  comments = EMPTY_COMMENTS,
  activeSelection = null,
  onSetActiveSelection,
}: PdfViewerProps) {
  const canEdit = useCanEdit(conversationId);
  const truncated = data?.truncated ?? false;
  const sourceIdentity: unknown = truncated ? null : (pdfRange ?? blob ?? data ?? null);
  const [loadedDoc, setLoadedDoc] = useState<{
    source: unknown;
    numPages: number;
    defaultAspectRatio: number;
  }>({ source: null, numPages: 0, defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO });
  const [erroredSource, setErroredSource] = useState<unknown>(null);
  const [scale, setScale] = useState(1);
  const [rangeTransport, setRangeTransport] = useState<AuthenticatedPdfRangeTransport | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const pageRatiosRef = useRef<Map<number, number>>(new Map());
  const docLoadGenRef = useRef(0);
  const prevSourceRef = useRef<unknown>(sourceIdentity);
  const sourceIdentityRef = useRef<unknown>(sourceIdentity);
  sourceIdentityRef.current = sourceIdentity;
  const [containerWidth, setContainerWidth] = useState<number | null>(null);
  const [floating, setFloating] = useState<FloatingAnchor | null>(null);

  const numPages = loadedDoc.source === sourceIdentity ? loadedDoc.numPages : 0;
  const defaultAspectRatio =
    loadedDoc.source === sourceIdentity ? loadedDoc.defaultAspectRatio : DEFAULT_PAGE_ASPECT_RATIO;
  const errored = truncated || !sourceIdentity || erroredSource === sourceIdentity;

  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  onSetActiveSelectionRef.current = onSetActiveSelection;
  const activeSelectionRef = useRef(activeSelection);
  activeSelectionRef.current = activeSelection;

  // Create the range transport inside an effect so React StrictMode remounts
  // always get an un-aborted transport with a fresh copy of initialBytes.
  useEffect(() => {
    if (!pdfRange || truncated) {
      setRangeTransport(null);
      return;
    }
    const transport = new AuthenticatedPdfRangeTransport(pdfRange, {
      onError: () => setErroredSource(pdfRange),
    });
    setRangeTransport(transport);
    return () => {
      transport.abort();
    };
  }, [pdfRange, truncated]);

  // Hand pdf.js either our authenticated range transport (for multi-chunk PDFs
  // served with HTTP 206) or a Blob (small PDFs / host-backed fallback). Never
  // pass a raw URL string: pdf.js's own fetch bypasses `authenticatedFetch` and
  // fails under managed embedded hosts. A Blob is re-read via FileReader on
  // each load so pdf.js transferring the ArrayBuffer never detaches cached data.
  const pdfFile = useMemo(() => {
    if (truncated) return null;
    if (pdfRange) {
      return rangeTransport ? { range: rangeTransport, length: pdfRange.totalBytes } : null;
    }
    if (blob) return blob;
    return data ? fileContentToBlob(data) : null;
  }, [truncated, pdfRange, rangeTransport, blob, data]);

  const documentOptions = useMemo(
    () =>
      pdfRange
        ? {
            rangeChunkSize: pdfRange.chunkSize,
            disableAutoFetch: true,
            disableStream: true,
          }
        : undefined,
    [pdfRange],
  );

  // Clear cached per-page aspect ratios and reset scroll only when switching
  // to a different source; state is already scoped by `sourceIdentity` above so
  // initial mount never races with `<Document>`'s `onLoadSuccess`.
  useEffect(() => {
    if (prevSourceRef.current === sourceIdentity) return;
    prevSourceRef.current = sourceIdentity;
    docLoadGenRef.current += 1;
    pageRatiosRef.current.clear();
    if (containerRef.current) {
      containerRef.current.scrollTop = 0;
    }
  }, [sourceIdentity]);

  // Measure the container so pages fit its width (minus padding) at scale 1.
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const measure = () => setContainerWidth(el.clientWidth);
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // 32px accounts for the horizontal padding around the page column.
  const pageWidth = useMemo(
    () => (containerWidth ? Math.max(0, containerWidth - 32) * scale : undefined),
    [containerWidth, scale],
  );

  const estimatedPageWidth = pageWidth ?? DEFAULT_PAGE_WIDTH_PX;
  const estimatePageHeight = useCallback(
    (index: number) => {
      const ratio = pageRatiosRef.current.get(index + 1) ?? defaultAspectRatio;
      return Math.max(1, Math.round(estimatedPageWidth * ratio));
    },
    [estimatedPageWidth, defaultAspectRatio],
  );

  const virtualizer = useVirtualizer({
    count: numPages,
    getScrollElement: () => containerRef.current,
    estimateSize: estimatePageHeight,
    gap: PAGE_GAP_PX,
    overscan: VIRTUAL_OVERSCAN,
    getItemKey: (index) => index + 1,
  });

  const prevLayoutRef = useRef({ width: estimatedPageWidth, ratio: defaultAspectRatio });
  useEffect(() => {
    const prev = prevLayoutRef.current;
    if (prev.width === estimatedPageWidth && prev.ratio === defaultAspectRatio) return;
    prevLayoutRef.current = { width: estimatedPageWidth, ratio: defaultAspectRatio };
    if (numPages > 0) {
      virtualizer.measure();
    }
  }, [estimatedPageWidth, defaultAspectRatio, numPages, virtualizer]);

  const handleDocumentLoadSuccess = useCallback(
    (doc: {
      numPages: number;
      getPage?: (pageNumber: number) => Promise<{
        getViewport: (params: { scale: number }) => { width: number; height: number };
      }>;
    }) => {
      const currentSource = sourceIdentityRef.current;
      setLoadedDoc({
        source: currentSource,
        numPages: doc.numPages,
        defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
      });
      if (doc.numPages <= 0 || typeof doc.getPage !== "function") return;
      const gen = docLoadGenRef.current;
      void doc
        .getPage(1)
        .then((page) => {
          if (docLoadGenRef.current !== gen || sourceIdentityRef.current !== currentSource) return;
          const viewport = page.getViewport({ scale: 1 });
          if (viewport.width > 0 && viewport.height > 0) {
            const ratio = viewport.height / viewport.width;
            pageRatiosRef.current.set(1, ratio);
            setLoadedDoc((prev) =>
              prev.source === currentSource ? { ...prev, defaultAspectRatio: ratio } : prev,
            );
          }
        })
        .catch(() => {});
    },
    [],
  );

  const handleDocumentLoadError = useCallback(() => {
    setErroredSource(sourceIdentityRef.current);
  }, []);

  const handlePageLoadSuccess = useCallback(
    (
      pageNumber: number,
      page: { originalWidth?: number; originalHeight?: number; width?: number; height?: number },
    ) => {
      const w = page.originalWidth || page.width;
      const h = page.originalHeight || page.height;
      if (!w || !h || w <= 0 || h <= 0) return;
      const ratio = h / w;
      const prev = pageRatiosRef.current.get(pageNumber) ?? defaultAspectRatio;
      pageRatiosRef.current.set(pageNumber, ratio);
      if (Math.abs(ratio - prev) > 0.005) {
        virtualizer.measure();
      }
    },
    [defaultAspectRatio, virtualizer],
  );

  const zoomOut = () => setScale((s) => Math.max(MIN_SCALE, s - SCALE_STEP));
  const zoomIn = () => setScale((s) => Math.min(MAX_SCALE, s + SCALE_STEP));
  const resetZoom = () => setScale(1);

  const handleCommentClick = useCallback((comment: Comment) => {
    onSetActiveSelectionRef.current?.({
      start_index: comment.start_index,
      end_index: comment.end_index,
      anchor_content: comment.anchor_content ?? "",
      comment_id: comment.id,
    });
    setFloating(null);
  }, []);

  // Scroll the virtualized page containing the active comment into view.
  useEffect(() => {
    if (!activeSelection || numPages <= 0) return;
    const anchor = decodePdfAnchor(activeSelection.anchor_content);
    if (!anchor || anchor.page < 1 || anchor.page > numPages) return;
    // Ensure measurementsCache is populated if layout just triggered measure().
    virtualizer.getTotalSize();
    virtualizer.scrollToIndex(anchor.page - 1, { align: "center" });
  }, [activeSelection, numPages, virtualizer]);

  // Drop the native selection once our overlay covers it — otherwise the app
  // theme's ::selection highlight stacks underneath and looks misaligned.
  useEffect(() => {
    if (!activeSelection) return;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) sel.removeAllRanges();
  }, [activeSelection]);

  // Capture text-layer selections and show the floating "Add comment" button.
  useEffect(() => {
    const container = containerRef.current;
    if (!container || !onSetActiveSelection) return;

    const handleMouseUp = (e: MouseEvent) => {
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);

      if (sel.isCollapsed) {
        if (!container.contains(range.commonAncestorContainer)) return;
        // Highlight overlays activate comments on click; don't clear here.
        if ((e.target as Element).closest(".pdf-comment")) return;
        onSetActiveSelectionRef.current?.(null);
        setFloating(null);
        return;
      }

      if (!canEdit) return;
      if (!container.contains(range.commonAncestorContainer)) return;
      const text = sel.toString();
      if (!text.trim()) return;

      const pageEl = findPageElement(range.commonAncestorContainer, container);
      if (!pageEl) return;
      const rects = getSelectionNormalizedRects(range, pageEl);
      if (rects.length === 0) return;

      const page = getPageNumber(pageEl);
      const selection = encodePdfAnchor(page, rects, text);

      const existing = commentsRef.current.find(
        (c) => c.status === "draft" && commentsMatchOffsets(selection, c),
      );
      if (existing) {
        onSetActiveSelectionRef.current?.({
          start_index: existing.start_index,
          end_index: existing.end_index,
          anchor_content: existing.anchor_content ?? "",
          comment_id: existing.id,
        });
        setFloating(null);
        return;
      }

      const firstRect = range.getClientRects()[0] ?? range.getBoundingClientRect();
      setFloating({
        x: firstRect.left,
        y: firstRect.top - 6,
        selection,
      });
    };

    container.addEventListener("mouseup", handleMouseUp);
    return () => container.removeEventListener("mouseup", handleMouseUp);
  }, [canEdit, onSetActiveSelection]);

  // Dismiss the floating button on mousedown outside or scroll.
  useEffect(() => {
    const handleMouseDown = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest("[data-add-comment-btn]")) setFloating(null);
    };
    const handleScroll = () => setFloating(null);
    document.addEventListener("mousedown", handleMouseDown);
    window.addEventListener("scroll", handleScroll, true);
    return () => {
      document.removeEventListener("mousedown", handleMouseDown);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, []);

  useEffect(() => {
    setFloating(null);
  }, [scale, pdfRange, blob, data]);

  const handleItemClick = useCallback(
    ({ pageIndex }: { pageIndex: number }) => {
      if (pageIndex >= 0 && pageIndex < numPages) {
        virtualizer.scrollToIndex(pageIndex, { align: "start" });
      }
    },
    [numPages, virtualizer],
  );

  if (errored) {
    const body = centered(
      truncated
        ? "PDF is too large to preview (truncated by the server)."
        : "Unable to render PDF.",
    );
    if (!truncated) return body;
    return (
      <div className="flex h-full flex-col">
        <TruncatedBanner />
        {body}
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      {/* Toolbar: page count + zoom controls. */}
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-1.5">
        <span className="text-sm text-muted-foreground tabular-nums">
          {numPages > 0 ? `${numPages} page${numPages === 1 ? "" : "s"}` : ""}
        </span>
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Zoom out"
            disabled={scale <= MIN_SCALE}
            onClick={zoomOut}
          >
            <MinusIcon className="size-4" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Reset zoom"
            title="Reset zoom"
            disabled={scale === 1}
            onClick={resetZoom}
            className="w-12 tabular-nums text-muted-foreground"
          >
            {Math.round(scale * 100)}%
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Zoom in"
            disabled={scale >= MAX_SCALE}
            onClick={zoomIn}
          >
            <PlusIcon className="size-4" />
          </Button>
        </div>
      </div>

      <div ref={containerRef} className="pdf-viewer min-h-0 flex-1 overflow-auto bg-muted/30 p-4">
        {pdfFile && (
          <Document
            file={pdfFile}
            options={documentOptions}
            onLoadSuccess={handleDocumentLoadSuccess}
            onLoadError={handleDocumentLoadError}
            onItemClick={handleItemClick}
            loading={centered("Loading PDF…")}
            error={centered("Unable to render PDF.", "error")}
            className="w-full"
          >
            {numPages > 0 && (
              <div
                className="relative mx-auto w-full"
                style={{
                  height: `${virtualizer.getTotalSize()}px`,
                  minWidth: pageWidth ? `${pageWidth}px` : undefined,
                }}
              >
                {virtualizer.getVirtualItems().map((virtualItem) => {
                  const pageNumber = virtualItem.index + 1;
                  const pageHeight = estimatePageHeight(virtualItem.index);
                  return (
                    <div
                      key={virtualItem.key}
                      data-index={virtualItem.index}
                      className="absolute top-0 left-0 flex w-full justify-center"
                      style={{
                        height: `${pageHeight}px`,
                        transform: `translateY(${virtualItem.start}px)`,
                      }}
                    >
                      <div
                        className="bg-background shadow-md"
                        style={{
                          width: pageWidth ? `${pageWidth}px` : undefined,
                          height: `${pageHeight}px`,
                        }}
                      >
                        <Page
                          pageNumber={pageNumber}
                          width={pageWidth}
                          loading=""
                          onLoadSuccess={(page) => handlePageLoadSuccess(pageNumber, page)}
                        >
                          <PdfCommentHighlights
                            page={pageNumber}
                            comments={comments}
                            activeSelection={activeSelection}
                            onCommentClick={handleCommentClick}
                          />
                        </Page>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </Document>
        )}
      </div>

      {floating &&
        canEdit &&
        onSetActiveSelection &&
        createPortal(
          <button
            data-add-comment-btn
            type="button"
            className={`fixed z-50 ${ADD_COMMENT_BUTTON_CLASS_NAME}`}
            style={{ left: floating.x, top: floating.y, transform: "translateY(-100%)" }}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => {
              onSetActiveSelection(floating.selection);
              setFloating(null);
            }}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
          </button>,
          getEmbedRoot() ?? document.body,
        )}
    </div>
  );
}
