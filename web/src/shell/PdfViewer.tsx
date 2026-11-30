// Render a PDF file inline via react-pdf (pdf.js). Owns one pdf.js loading
// task (and AuthenticatedPdfRangeTransport when streaming via HTTP Range) per
// source so unmount, source changes, and range errors destroy pending tasks
// immediately without leaking worker state.
//
// The pages render in a virtualized scrollable column fit to the container
// width, with a toolbar for zoom and page count. This module is lazy-loaded
// from CodeViewer, so react-pdf/pdf.js and its worker only load when a PDF is
// actually opened.
//
// Comment support: text-layer selections open the comments panel (same flow as
// code/markdown/HTML). Saved comments paint browser-only highlight overlays on
// top of the rendered pages — nothing is written into the PDF bytes.

import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import type { PDFDocumentProxy, PDFWorker } from "pdfjs-dist";
import { Page, PasswordResponses, pdfjs } from "react-pdf";
import DocumentContext from "react-pdf/dist/esm/DocumentContext.js";
import LinkService from "react-pdf/dist/esm/LinkService.js";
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
// Own one module-scoped PDFWorker on the port and pass it explicitly to every
// getDocument() call so destroying one loading task never marks the shared
// worker `_pendingDestroy` while a replacement PDF starts loading.
const pdfWorkerPort = new Worker(new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url), {
  type: "module",
});
pdfjs.GlobalWorkerOptions.workerPort = pdfWorkerPort;
const sharedPdfWorker: PDFWorker | undefined =
  typeof pdfjs.PDFWorker?.fromPort === "function"
    ? (pdfjs.PDFWorker.fromPort({ port: pdfWorkerPort }) as PDFWorker)
    : undefined;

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

interface ZoomScrollAnchor {
  pageIndex: number;
  fraction: number;
}

interface DocumentLoadState {
  source: unknown;
  status: "loading" | "ready" | "error";
  pdf: PDFDocumentProxy | null;
  defaultAspectRatio: number;
}

export interface PdfViewerProps {
  blob?: Blob;
  pdfRange?: PdfRangeSource;
  data?: FileContentResponse;
  conversationId: string;
  comments?: Comment[];
  activeSelection?: ActiveSelection | null;
  onSetActiveSelection?: (sel: ActiveSelection | null) => void;
  /** Re-probe when a ranged PDF's `ETag` changes on disk mid-read. */
  onRangeStale?: () => Promise<unknown> | void;
  /** Reports page-1 natural width (points * 96/72 + 48) for right-panel auto-fit. */
  onContentFitWidth?: (width: number | null) => void;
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
  onRangeStale,
  onContentFitWidth,
}: PdfViewerProps) {
  const canEdit = useCanEdit(conversationId);
  const truncated = data?.truncated ?? false;
  const sourceIdentity: unknown = truncated ? null : (pdfRange ?? blob ?? data ?? null);
  const [loadState, setLoadState] = useState<DocumentLoadState>({
    source: null,
    status: "loading",
    pdf: null,
    defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
  });
  const [scale, setScale] = useState(1);
  const containerRef = useRef<HTMLDivElement>(null);
  const virtualColumnRef = useRef<HTMLDivElement>(null);
  const pageRatiosRef = useRef<Map<number, number>>(new Map());
  const zoomAnchorRef = useRef<ZoomScrollAnchor | null>(null);
  const pendingSelectionRef = useRef<{
    pageIndex: number;
    rect?: { y: number; h: number };
  } | null>(null);
  const expectedScrollTopRef = useRef<number | null>(null);
  const staleRetrySourceRef = useRef<unknown>(null);
  const docInstanceSeqRef = useRef(0);
  const lastKeyedSourceRef = useRef<unknown>(sourceIdentity);
  if (lastKeyedSourceRef.current !== sourceIdentity) {
    lastKeyedSourceRef.current = sourceIdentity;
    docInstanceSeqRef.current += 1;
  }
  const docInstanceId = docInstanceSeqRef.current;
  const linkServiceRef = useRef<LinkService | null>(null);
  if (!linkServiceRef.current) {
    linkServiceRef.current = new LinkService();
  }
  const pagesRef = useRef<Map<number, HTMLDivElement>>(new Map());
  const [containerWidth, setContainerWidth] = useState<number | null>(null);
  const [floating, setFloating] = useState<FloatingAnchor | null>(null);

  const loadedPdf =
    loadState.source === sourceIdentity && loadState.status === "ready" ? loadState.pdf : null;
  const numPages = loadedPdf?.numPages ?? 0;
  const defaultAspectRatio =
    loadState.source === sourceIdentity ? loadState.defaultAspectRatio : DEFAULT_PAGE_ASPECT_RATIO;
  const errored =
    truncated ||
    !sourceIdentity ||
    (loadState.source === sourceIdentity && loadState.status === "error");

  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  onSetActiveSelectionRef.current = onSetActiveSelection;
  const onRangeStaleRef = useRef(onRangeStale);
  onRangeStaleRef.current = onRangeStale;
  const onContentFitWidthRef = useRef(onContentFitWidth);
  onContentFitWidthRef.current = onContentFitWidth;
  const numPagesRef = useRef(numPages);
  numPagesRef.current = numPages;

  // Single owner per source for transport + pdf.js loadingTask. Destroying the
  // loadingTask directly on failure, source switch, or unmount tears down
  // pending range readers immediately (unlike react-pdf's <Document> which
  // waits for loadingTask.promise to settle before calling destroy()).
  useEffect(() => {
    pageRatiosRef.current.clear();
    zoomAnchorRef.current = null;
    if (containerRef.current) {
      containerRef.current.scrollTop = 0;
    }
    if (!sourceIdentity || truncated) {
      return;
    }

    let cancelled = false;
    let transport: AuthenticatedPdfRangeTransport | null = null;
    let loadingTask: ReturnType<typeof pdfjs.getDocument> | null = null;
    let resolvedPdf: PDFDocumentProxy | null = null;

    setLoadState({
      source: sourceIdentity,
      status: "loading",
      pdf: null,
      defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
    });

    const teardown = () => {
      transport?.abort();
      transport = null;
      const task = loadingTask;
      loadingTask = null;
      const pdf = resolvedPdf;
      resolvedPdf = null;
      if (task) {
        (task as { onPassword: unknown }).onPassword = null;
        void task.destroy().catch(() => {});
      } else if (pdf) {
        void pdf.destroy().catch(() => {});
      }
    };

    const failLoad = () => {
      if (cancelled) return;
      teardown();
      setLoadState({
        source: sourceIdentity,
        status: "error",
        pdf: null,
        defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
      });
    };

    void (async () => {
      try {
        if (pdfRange) {
          transport = new AuthenticatedPdfRangeTransport(pdfRange, {
            onError: failLoad,
            onStale: () => {
              if (cancelled) return;
              teardown();
              if (onRangeStaleRef.current && staleRetrySourceRef.current !== sourceIdentity) {
                staleRetrySourceRef.current = sourceIdentity;
                setLoadState({
                  source: sourceIdentity,
                  status: "loading",
                  pdf: null,
                  defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
                });
                const maybePromise = onRangeStaleRef.current();
                if (maybePromise && typeof maybePromise.then === "function") {
                  void maybePromise.then(
                    () => {
                      if (!cancelled) failLoad();
                    },
                    () => {
                      if (!cancelled) failLoad();
                    },
                  );
                }
              } else {
                failLoad();
              }
            },
          });
          loadingTask = pdfjs.getDocument({
            ...(sharedPdfWorker ? { worker: sharedPdfWorker } : {}),
            range: transport,
            length: pdfRange.totalBytes,
            rangeChunkSize: pdfRange.chunkSize,
            disableAutoFetch: true,
            disableStream: true,
          });
        } else {
          const rawBlob = blob ?? (data ? fileContentToBlob(data) : null);
          if (!rawBlob) {
            failLoad();
            return;
          }
          const bytes = new Uint8Array(await rawBlob.arrayBuffer());
          if (cancelled) return;
          loadingTask = pdfjs.getDocument({
            ...(sharedPdfWorker ? { worker: sharedPdfWorker } : {}),
            data: bytes,
          });
        }

        // Preserve react-pdf's password prompt behavior for encrypted PDFs.
        // Throw when cancelled or dismissed so pdf.js rejects #passwordCapability
        // instead of stranding loadingTask.destroy().
        loadingTask.onPassword = (callback: (password: string) => void, reason: number) => {
          if (cancelled) {
            throw new Error("PDF load cancelled");
          }
          const promptText =
            reason === PasswordResponses.INCORRECT_PASSWORD
              ? "Invalid password. Please try again."
              : "Enter the password to open this PDF file.";
          const password = window.prompt(promptText);
          if (cancelled || password === null) {
            if (!cancelled) failLoad();
            throw new Error("Password prompt cancelled");
          }
          callback(password);
        };

        const pdf = await loadingTask.promise;
        if (cancelled) {
          void pdf.destroy().catch(() => {});
          return;
        }
        resolvedPdf = pdf;
        pagesRef.current.clear();
        linkServiceRef.current?.setDocument(pdf);
        setLoadState({
          source: sourceIdentity,
          status: "ready",
          pdf,
          defaultAspectRatio: DEFAULT_PAGE_ASPECT_RATIO,
        });

        if (pdf.numPages > 0 && typeof pdf.getPage === "function") {
          void pdf
            .getPage(1)
            .then((page) => {
              if (cancelled) return;
              const viewport = page.getViewport({ scale: 1 });
              if (viewport.width > 0 && viewport.height > 0) {
                onContentFitWidthRef.current?.(Math.round((viewport.width * 96) / 72) + 48);
                const ratio = viewport.height / viewport.width;
                pageRatiosRef.current.set(1, ratio);
                setLoadState((prev) =>
                  prev.source === sourceIdentity ? { ...prev, defaultAspectRatio: ratio } : prev,
                );
              }
            })
            .catch(() => {});
        }
      } catch {
        failLoad();
      }
    })();

    return () => {
      cancelled = true;
      teardown();
    };
  }, [sourceIdentity, truncated, pdfRange, blob, data]);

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
    // Scope item keys to the active document instance so measured row sizes
    // from one PDF never bleed into a replacement PDF.
    getItemKey: (index) => `${docInstanceId}:${index + 1}`,
  });

  const estimatePageHeightRef = useRef(estimatePageHeight);
  estimatePageHeightRef.current = estimatePageHeight;

  const handleItemClick = useCallback(
    ({ pageIndex }: { pageIndex: number }) => {
      if (pageIndex >= 0 && pageIndex < numPagesRef.current) {
        virtualizer.getTotalSize();
        virtualizer.scrollToIndex(pageIndex, { align: "start" });
      }
    },
    [virtualizer],
  );

  useEffect(() => {
    linkServiceRef.current?.setViewer({
      scrollPageIntoView: ({ pageIndex, pageNumber }) => {
        const idx = pageIndex ?? (pageNumber ? pageNumber - 1 : -1);
        if (idx >= 0 && idx < numPagesRef.current) {
          virtualizer.getTotalSize();
          virtualizer.scrollToIndex(idx, { align: "start" });
        }
      },
    });
  }, [virtualizer]);

  const registerPage = useCallback((pageIndex: number, ref: HTMLDivElement) => {
    pagesRef.current.set(pageIndex, ref);
  }, []);

  const unregisterPage = useCallback((pageIndex: number) => {
    pagesRef.current.delete(pageIndex);
  }, []);

  const documentContextValue = useMemo(
    () => ({
      imageResourcesPath: undefined,
      linkService: linkServiceRef.current!,
      onItemClick: handleItemClick,
      pdf: loadedPdf ?? undefined,
      registerPage,
      renderMode: undefined,
      rotate: undefined,
      unregisterPage,
    }),
    [handleItemClick, loadedPdf, registerPage, unregisterPage],
  );

  const scrollToHighlight = useCallback(
    (pageIndex: number, rect?: { y: number; h: number }) => {
      const totalSize = virtualizer.getTotalSize();
      const scroller = containerRef.current;
      const item = virtualizer.measurementsCache[pageIndex];
      if (rect && scroller && scroller.clientHeight > 0 && item) {
        const pageHeight = item.size || estimatePageHeightRef.current(pageIndex);
        const rectCenter = item.start + (rect.y + rect.h / 2) * pageHeight;
        const maxScroll = Math.max(0, totalSize - scroller.clientHeight);
        const targetOffset = Math.max(
          0,
          Math.min(maxScroll, Math.round(rectCenter - scroller.clientHeight / 2)),
        );
        expectedScrollTopRef.current = targetOffset;
        virtualizer.scrollToOffset(targetOffset);
      } else {
        const offsetInfo = virtualizer.getOffsetForIndex(pageIndex, "center");
        expectedScrollTopRef.current = offsetInfo ? offsetInfo[0] : (scroller?.scrollTop ?? null);
        virtualizer.scrollToIndex(pageIndex, { align: "center" });
      }
    },
    [virtualizer],
  );

  const prevLayoutRef = useRef({
    docInstanceId,
    width: estimatedPageWidth,
    ratio: defaultAspectRatio,
  });
  useLayoutEffect(() => {
    const prev = prevLayoutRef.current;
    const docChanged = prev.docInstanceId !== docInstanceId;
    const ratioChanged = prev.ratio !== defaultAspectRatio;
    const widthChanged = prev.width !== estimatedPageWidth;
    if (!docChanged && !widthChanged && !ratioChanged) {
      return;
    }
    prevLayoutRef.current = {
      docInstanceId,
      width: estimatedPageWidth,
      ratio: defaultAspectRatio,
    };
    // Always clear TanStack's cached item sizes on source switch (even while
    // numPages is still 0) so old document keys do not accumulate.
    if (docChanged) {
      pendingSelectionRef.current = null;
      virtualizer.measure();
    }
    if (numPages <= 0) return;
    if (!docChanged) {
      virtualizer.measure();
    }
    const nextTotalSize = virtualizer.getTotalSize();
    if (virtualColumnRef.current) {
      virtualColumnRef.current.style.height = `${nextTotalSize}px`;
    }
    const anchor = zoomAnchorRef.current;
    if (anchor) {
      zoomAnchorRef.current = null;
      pendingSelectionRef.current = null;
      expectedScrollTopRef.current = null;
      const item = virtualizer.measurementsCache[anchor.pageIndex];
      if (item) {
        const targetOffset = Math.max(0, item.start + Math.round(anchor.fraction * item.size));
        virtualizer.scrollToOffset(targetOffset);
      }
    } else if (ratioChanged && pendingSelectionRef.current) {
      const pending = pendingSelectionRef.current;
      if (pending.pageIndex < numPages) {
        scrollToHighlight(pending.pageIndex, pending.rect);
      }
    }
  }, [
    docInstanceId,
    estimatedPageWidth,
    defaultAspectRatio,
    numPages,
    scrollToHighlight,
    virtualizer,
  ]);

  const handlePageLoadSuccess = useCallback(
    (
      pageNumber: number,
      page: {
        getViewport?: (params: { scale: number }) => { width: number; height: number };
        originalWidth?: number;
        originalHeight?: number;
        width?: number;
        height?: number;
      },
    ) => {
      // Prefer rotation-aware viewport over raw MediaBox/CropBox dimensions so
      // 90°/270° rotated pages never overlap the next virtualized row.
      const viewport =
        typeof page.getViewport === "function" ? page.getViewport({ scale: 1 }) : null;
      const w = viewport?.width || page.originalWidth || page.width;
      const h = viewport?.height || page.originalHeight || page.height;
      if (!w || !h || w <= 0 || h <= 0) return;
      const ratio = h / w;
      const prev = pageRatiosRef.current.get(pageNumber) ?? defaultAspectRatio;
      pageRatiosRef.current.set(pageNumber, ratio);
      if (Math.abs(ratio - prev) > 0.005) {
        const nextHeight = Math.max(1, Math.round(estimatedPageWidth * ratio));
        virtualizer.resizeItem(pageNumber - 1, nextHeight);
        const pending = pendingSelectionRef.current;
        if (pending) {
          if (pending.pageIndex === pageNumber - 1) {
            scrollToHighlight(pending.pageIndex, pending.rect);
          } else if (containerRef.current) {
            // Keep expectedScrollTop synced with TanStack's resize compensation.
            expectedScrollTopRef.current = containerRef.current.scrollTop;
          }
        }
      }
    },
    [defaultAspectRatio, estimatedPageWidth, scrollToHighlight, virtualizer],
  );

  const applyScale = useCallback(
    (nextScale: (current: number) => number) => {
      pendingSelectionRef.current = null;
      const scroller = containerRef.current;
      if (scroller && numPages > 0) {
        const scrollTop = scroller.scrollTop;
        const items = virtualizer.getVirtualItems();
        const anchorItem = items.find((item) => item.end > scrollTop) ?? items[0];
        if (anchorItem) {
          zoomAnchorRef.current = {
            pageIndex: anchorItem.index,
            fraction: Math.max(
              0,
              Math.min(1, (scrollTop - anchorItem.start) / Math.max(1, anchorItem.size)),
            ),
          };
        }
      }
      setScale(nextScale);
    },
    [numPages, virtualizer],
  );

  const zoomOut = () => applyScale((s) => Math.max(MIN_SCALE, s - SCALE_STEP));
  const zoomIn = () => applyScale((s) => Math.min(MAX_SCALE, s + SCALE_STEP));
  const resetZoom = () => applyScale(() => 1);

  const handleCommentClick = useCallback((comment: Comment) => {
    onSetActiveSelectionRef.current?.({
      start_index: comment.start_index,
      end_index: comment.end_index,
      anchor_content: comment.anchor_content ?? "",
      comment_id: comment.id,
    });
    setFloating(null);
  }, []);

  // Scroll the virtualized page (and target highlight rect) into the viewport.
  // Keyed to selection + document only so zoom does not snap back to a prior comment.
  useEffect(() => {
    if (!activeSelection || numPages <= 0) {
      pendingSelectionRef.current = null;
      return;
    }
    const anchor = decodePdfAnchor(activeSelection.anchor_content);
    if (!anchor || anchor.page < 1 || anchor.page > numPages) {
      pendingSelectionRef.current = null;
      return;
    }
    const pageIndex = anchor.page - 1;
    const firstRect = anchor.rects[0];
    pendingSelectionRef.current = { pageIndex, rect: firstRect };
    scrollToHighlight(pageIndex, firstRect);
  }, [activeSelection, docInstanceId, numPages, scrollToHighlight]);

  // Clear pending comment re-alignment once the user manually scrolls away
  // from our programmatic jump target. Bound via JSX `onScroll` so it survives
  // error -> recovery remounts and handles async browser scroll event delivery.
  const handleScrollerScroll = useCallback(() => {
    const scroller = containerRef.current;
    if (!scroller || !pendingSelectionRef.current) return;
    const expected = expectedScrollTopRef.current;
    if (expected !== null && Math.abs(scroller.scrollTop - expected) <= 2) {
      return;
    }
    expectedScrollTopRef.current = null;
    pendingSelectionRef.current = null;
  }, []);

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

      <div
        ref={containerRef}
        onScroll={handleScrollerScroll}
        className="pdf-viewer min-h-0 flex-1 overflow-auto bg-muted/30 p-4"
      >
        <div className="react-pdf__Document w-full">
          {!loadedPdf ? (
            centered("Loading PDF…")
          ) : (
            <DocumentContext.Provider value={documentContextValue}>
              {numPages > 0 && (
                <div
                  ref={virtualColumnRef}
                  className="relative mx-auto w-full"
                  style={{
                    height: `${virtualizer.getTotalSize()}px`,
                    minWidth: pageWidth ? `${pageWidth}px` : undefined,
                  }}
                >
                  {virtualizer.getVirtualItems().map((virtualItem) => {
                    const pageNumber = virtualItem.index + 1;
                    const pageHeight = virtualItem.size;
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
            </DocumentContext.Provider>
          )}
        </div>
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
