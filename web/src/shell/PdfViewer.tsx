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
import { ADD_COMMENT_BUTTON_CLASS_NAME, commentControlPosition } from "./addCommentButtonStyles";
import { AddCommentShortcutKeys } from "./CommentSelectionActions";
import { liveCommentSelection, useAddCommentShortcut } from "./useAddCommentShortcut";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import type { PDFDocumentProxy, PDFWorker } from "pdfjs-dist";
import { Page, PasswordResponses, pdfjs } from "react-pdf";
import DocumentContext from "react-pdf/dist/esm/DocumentContext.js";
import LinkService from "react-pdf/dist/esm/LinkService.js";
import "react-pdf/dist/Page/AnnotationLayer.css";
import "react-pdf/dist/Page/TextLayer.css";
import { MessageSquarePlusIcon, MinusIcon, PlusIcon, SearchIcon } from "lucide-react";
import { fileContentToBlob, type FileContentResponse } from "@/hooks/useFileContent";
import type { Comment } from "@/hooks/useComments";
import { useCanEdit } from "@/hooks/usePermissions";
import { DEFAULT_FIND_OPTIONS, FindBar, type FindOptions } from "@/components/FindBar";
import { shortcutText, useShortcutHint } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { TooltipProvider } from "@/components/ui/tooltip";
import { getEmbedRoot } from "@/lib/host";
import { isFocusInDialogOrMenu, isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import { cn } from "@/lib/utils";
import { AnnotationComposer } from "./AnnotationComposer";
import { decodeElementAnchor } from "./annotationAnchor";
import { RegionSelectLayer, type SavedSurfaceBox } from "./annotate/RegionSelectLayer";
import { cropSurfaceRegion, type SurfaceBox } from "./annotate/surfaceCrop";
import {
  buildSurfaceAnchor,
  surfaceAnnotations,
  useSurfaceAnnotate,
} from "./annotate/useSurfaceAnnotate";
import type { ActiveSelection } from "./codeViewerHelpers";
import type { AnnotateControl } from "./HtmlCommentViewer";
import {
  commentsMatchOffsets,
  decodePdfAnchor,
  encodePdfAnchor,
  findPageElement,
  getPageNumber,
  getSelectionNormalizedRects,
  highlightRectsForPage,
  pdfTextInBox,
} from "./pdfCommentHelpers";
import {
  compilePdfFindQuery,
  extractPdfPageText,
  findInitialMatchIndex,
  formatPdfFindStatus,
  measurePageMatchRects,
  stepPdfFindIndex,
  type PdfFindMatch,
  type PdfMeasuredPageMatch,
  type PdfPageTextMatch,
  type PdfTextContentLike,
} from "./pdfFind";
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
const FIND_SCAN_CONCURRENCY = 4;
const FIND_SCAN_SNAPSHOT_INTERVAL_MS = 150;
const EMPTY_COMMENTS: Comment[] = [];
const EMPTY_FIND_MATCHES: PdfFindMatch[] = [];
const EMPTY_MEASURED_MATCHES: PdfMeasuredPageMatch[] = [];
const EMPTY_MEASURED_BY_PAGE: Record<number, PdfMeasuredPageMatch[]> = {};

interface FloatingAnchor {
  x: number;
  y: number;
  selection: ActiveSelection;
}

interface ZoomScrollAnchor {
  pageIndex: number;
  fraction: number;
}

interface PendingFindJump {
  searchKey: string;
  pageNumber: number;
  matchIndexInPage: number;
  fineCentered: boolean;
}

interface FindMatchesState {
  searchKey: string;
  matches: PdfFindMatch[];
}

interface MeasuredHighlightsState {
  searchKey: string;
  byPage: Record<number, PdfMeasuredPageMatch[]>;
}

interface PageTextExtractor {
  active: number;
  cache: Map<number, string>;
  inFlight: Map<number, Promise<string | null>>;
  waiters: (() => void)[];
}

function createPageTextExtractor(): PageTextExtractor {
  return { active: 0, cache: new Map(), inFlight: new Map(), waiters: [] };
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
  /** Controlled find-bar visibility lifted from FileViewer (optional for standalone use). */
  searchOpen?: boolean;
  /** Bumped on each Cmd/Ctrl+F so an already-open find bar refocuses its query input. */
  searchFocusNonce?: number;
  /** Notifies parent when the user opens or closes the PDF find bar. */
  onSearchOpenChange?: (open: boolean) => void;
  /** Whether the enclosing file viewer currently owns keyboard shortcuts over chat. */
  ownsFindShortcut?: () => boolean;
  /** Reports page-1 natural width (points * 96/72 + 48) for right-panel auto-fit. */
  onContentFitWidth?: (width: number | null) => void;
  /** The file's workspace path; box annotations need it. */
  path?: string;
  /** Lifts the box-annotation toggle for the panel toolbar. */
  onAnnotateControlChange?: (control: AnnotateControl | null) => void;
  /** Called after a box annotation is stacked while this PDF still shows it. */
  onAnnotationStacked?: () => void;
  /** Optional caller-narrowed edit permission (falls back to session permission when omitted). */
  canEdit?: boolean;
}

const EMPTY_SAVED_BOXES: SavedSurfaceBox[] = [];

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

function PdfFindHighlights({
  pageNumber,
  matches,
  activeMatchIndexInPage,
}: {
  pageNumber: number;
  matches: readonly PdfMeasuredPageMatch[];
  activeMatchIndexInPage: number | null;
}) {
  if (matches.length === 0) return null;

  return (
    <div className="pdf-find-layer" data-testid={`pdf-find-layer-${pageNumber}`} aria-hidden="true">
      {matches.map((match) => {
        const isActive = activeMatchIndexInPage === match.matchIndexInPage;
        return match.rects.map((rect) => (
          <div
            key={`${match.matchIndexInPage}-${rect.x}-${rect.y}-${rect.w}-${rect.h}`}
            data-pdf-find-match=""
            data-pdf-find-active={isActive ? "true" : undefined}
            className={cn("pdf-find-match", isActive && "pdf-find-match-active")}
            style={{
              left: `${rect.x * 100}%`,
              top: `${rect.y * 100}%`,
              width: `${rect.w * 100}%`,
              height: `${rect.h * 100}%`,
            }}
          />
        ));
      })}
    </div>
  );
}

interface PdfPageLoadInfo {
  getViewport?: (params: { scale: number }) => { width: number; height: number };
  originalWidth?: number;
  originalHeight?: number;
  width?: number;
  height?: number;
}

const PdfVirtualPageRow = memo(function PdfVirtualPageRow({
  pageIndex,
  pageNumber,
  pageWidth,
  pageHeight,
  start,
  comments,
  activeSelection,
  findMatches,
  activeFindMatchIndexInPage,
  onPageLoadSuccess,
  onPageTextSuccess,
  onTextLayerRenderSuccess,
  onCommentClick,
  annotateActive,
  savedBoxes,
  pendingBox,
  onRegionBox,
  onSelectRegion,
}: {
  pageIndex: number;
  pageNumber: number;
  pageWidth: number | undefined;
  pageHeight: number;
  start: number;
  comments: Comment[];
  activeSelection: ActiveSelection | null;
  findMatches: readonly PdfMeasuredPageMatch[];
  activeFindMatchIndexInPage: number | null;
  onPageLoadSuccess: (pageNumber: number, page: PdfPageLoadInfo) => void;
  onPageTextSuccess: (pageNumber: number, textContent: unknown) => void;
  onTextLayerRenderSuccess: (pageNumber: number) => void;
  onCommentClick: (comment: Comment) => void;
  annotateActive: boolean;
  savedBoxes: SavedSurfaceBox[];
  pendingBox: SurfaceBox | null;
  onRegionBox: (
    pageNumber: number,
    box: SurfaceBox,
    layerRect: DOMRect,
    pageEl: HTMLElement | null,
  ) => void;
  onSelectRegion: (commentId: string) => void;
}) {
  const pageBoxRef = useRef<HTMLDivElement>(null);
  const handleRegionBox = useCallback(
    (box: SurfaceBox, layerRect: DOMRect) =>
      onRegionBox(pageNumber, box, layerRect, pageBoxRef.current),
    [onRegionBox, pageNumber],
  );
  // Stable per-page callbacks so react-pdf's TextLayer effect never tears down
  // and re-renders the text layer when unrelated find/UI state updates.
  const handleLoadSuccess = useCallback(
    (page: PdfPageLoadInfo) => onPageLoadSuccess(pageNumber, page),
    [onPageLoadSuccess, pageNumber],
  );
  const handleGetTextSuccess = useCallback(
    (textContent: unknown) => onPageTextSuccess(pageNumber, textContent),
    [onPageTextSuccess, pageNumber],
  );
  const handleRenderTextLayerSuccess = useCallback(
    () => onTextLayerRenderSuccess(pageNumber),
    [onTextLayerRenderSuccess, pageNumber],
  );

  return (
    <div
      data-index={pageIndex}
      className="absolute top-0 left-0 flex w-full justify-center"
      style={{
        height: `${pageHeight}px`,
        transform: `translateY(${start}px)`,
      }}
    >
      <div
        ref={pageBoxRef}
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
          onLoadSuccess={handleLoadSuccess}
          onGetTextSuccess={handleGetTextSuccess}
          onRenderTextLayerSuccess={handleRenderTextLayerSuccess}
        >
          <PdfFindHighlights
            pageNumber={pageNumber}
            matches={findMatches}
            activeMatchIndexInPage={activeFindMatchIndexInPage}
          />
          <PdfCommentHighlights
            page={pageNumber}
            comments={comments}
            activeSelection={activeSelection}
            onCommentClick={onCommentClick}
          />
          {(annotateActive || savedBoxes.length > 0 || pendingBox) && (
            <div className="pointer-events-none absolute inset-0 z-[4]">
              <RegionSelectLayer
                active={annotateActive}
                saved={savedBoxes}
                pending={pendingBox}
                onBox={handleRegionBox}
                onSelectSaved={onSelectRegion}
              />
            </div>
          )}
        </Page>
      </div>
    </div>
  );
});

export function PdfViewer({
  blob,
  pdfRange,
  data,
  conversationId,
  comments = EMPTY_COMMENTS,
  activeSelection = null,
  onSetActiveSelection,
  onRangeStale,
  searchOpen,
  searchFocusNonce,
  onSearchOpenChange,
  ownsFindShortcut,
  onContentFitWidth,
  path,
  onAnnotateControlChange,
  onAnnotationStacked,
  canEdit: canEditProp,
}: PdfViewerProps) {
  const hookCanEdit = useCanEdit(conversationId);
  const canEdit = canEditProp ?? hookCanEdit;
  const addCommentShortcut = useShortcutHint("addComment");
  const annotatePreviewRef = useRef<HTMLDivElement>(null);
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

  // In-document find state: works across virtualized (unmounted) pages via
  // pdf.js `getTextContent()` and overlays measured rects onto mounted TextLayers.
  const [uncontrolledSearchOpen, setUncontrolledSearchOpen] = useState(false);
  const isSearchControlled = searchOpen !== undefined;
  const effectiveSearchOpen = isSearchControlled ? searchOpen : uncontrolledSearchOpen;
  const [localFocusNonce, setLocalFocusNonce] = useState(0);
  const findFocusRequest = `${searchFocusNonce ?? 0}:${localFocusNonce}`;
  const [findQuery, setFindQuery] = useState("");
  const [findOptions, setFindOptions] = useState<FindOptions>(DEFAULT_FIND_OPTIONS);
  const searchKey = effectiveSearchOpen
    ? `${docInstanceId}:${findQuery}:${findOptions.caseSensitive ? 1 : 0}${findOptions.wholeWord ? 1 : 0}${findOptions.regexp ? 1 : 0}`
    : `${docInstanceId}:closed`;
  const searchKeyRef = useRef(searchKey);
  searchKeyRef.current = searchKey;
  const [findMatchesState, setFindMatchesState] = useState<FindMatchesState>({
    searchKey: "",
    matches: EMPTY_FIND_MATCHES,
  });
  const [activeFindIndex, setActiveFindIndex] = useState(-1);
  const [findScanning, setFindScanning] = useState(false);
  const [findIncomplete, setFindIncomplete] = useState(false);
  const [textLayerVersions, setTextLayerVersions] = useState<Record<number, number>>({});
  const [measuredHighlights, setMeasuredHighlights] = useState<MeasuredHighlightsState>({
    searchKey: "",
    byPage: EMPTY_MEASURED_BY_PAGE,
  });
  const pageTextExtractorRef = useRef<PageTextExtractor>(createPageTextExtractor());
  const selectedMatchKeyRef = useRef<{ pageNumber: number; matchIndexInPage: number } | null>(null);
  const pendingFindJumpRef = useRef<PendingFindJump | null>(null);
  const onSearchOpenChangeRef = useRef(onSearchOpenChange);
  onSearchOpenChangeRef.current = onSearchOpenChange;
  const ownsFindShortcutRef = useRef(ownsFindShortcut);
  ownsFindShortcutRef.current = ownsFindShortcut;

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
  const pageWidthRef = useRef(pageWidth);
  pageWidthRef.current = pageWidth;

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
    (pageIndex: number, rect?: { x?: number; y: number; w?: number; h: number }) => {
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
        if (
          rect.x !== undefined &&
          rect.w !== undefined &&
          scroller.scrollWidth > scroller.clientWidth
        ) {
          const contentWidth = pageWidthRef.current ?? DEFAULT_PAGE_WIDTH_PX;
          const horizontalOffset = Math.max(0, (scroller.scrollWidth - contentWidth) / 2);
          const rectLeft = horizontalOffset + rect.x * contentWidth;
          const rectRight = rectLeft + rect.w * contentWidth;
          if (
            rectLeft < scroller.scrollLeft ||
            rectRight > scroller.scrollLeft + scroller.clientWidth
          ) {
            const targetLeft = Math.max(
              0,
              Math.round((rectLeft + rectRight) / 2 - scroller.clientWidth / 2),
            );
            scroller.scrollLeft = targetLeft;
          }
        }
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
      pendingFindJumpRef.current = null;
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
        const pendingFind = pendingFindJumpRef.current;
        if (pendingFind && pendingFind.searchKey === searchKeyRef.current) {
          if (pendingFind.pageNumber === pageNumber && !pendingFind.fineCentered) {
            scrollToHighlight(pageNumber - 1);
          } else if (containerRef.current) {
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
      pendingFindJumpRef.current = null;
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

  const annotate = useSurfaceAnnotate({
    sessionId: conversationId,
    path: path ?? "",
    comments,
    canEdit: canEdit && !!path && !!onSetActiveSelection,
    ready: numPages > 0,
    containerRef: annotatePreviewRef,
    onAnnotateControlChange,
    onAnnotationStacked,
  });
  const annotateActive = annotate.on && !annotate.pendingPick;
  const pickRegion = annotate.pick;
  const activeCommentId = activeSelection?.comment_id;
  const savedBoxesByPage = useMemo(() => {
    const byPage: Record<number, SavedSurfaceBox[]> = {};
    if (!path) return byPage;
    for (const entry of surfaceAnnotations(comments, path)) {
      if (entry.surface.type !== "pdf") continue;
      (byPage[entry.surface.page] ??= []).push({
        ...entry,
        active: entry.id === activeCommentId,
      });
    }
    return byPage;
  }, [comments, path, activeCommentId]);

  const handleRegionBox = useCallback(
    (pageNumber: number, box: SurfaceBox, layerRect: DOMRect, pageEl: HTMLElement | null) => {
      const preview = annotatePreviewRef.current;
      if (!preview || !pageEl) return;
      const surface = { type: "pdf" as const, page: pageNumber };
      const anchor = buildSurfaceAnchor({
        surface,
        box,
        width: layerRect.width,
        height: layerRect.height,
        text: pdfTextInBox(pageEl, layerRect, box),
      });
      if (!anchor) return;
      const canvas = pageEl.querySelector("canvas");
      const previewRect = preview.getBoundingClientRect();
      pickRegion({
        anchor,
        screenshot: canvas ? cropSurfaceRegion(canvas, canvas.width, canvas.height, box) : null,
        rect: {
          x: layerRect.left - previewRect.left + box.x * layerRect.width,
          y: layerRect.top - previewRect.top + box.y * layerRect.height,
          w: box.w * layerRect.width,
          h: box.h * layerRect.height,
        },
      });
    },
    [pickRegion],
  );

  const handleCommentClick = useCallback((comment: Comment) => {
    onSetActiveSelectionRef.current?.({
      start_index: comment.start_index,
      end_index: comment.end_index,
      anchor_content: comment.anchor_content ?? "",
      comment_id: comment.id,
    });
    setFloating(null);
  }, []);
  const commentsForSelectRef = useRef(comments);
  commentsForSelectRef.current = comments;
  const handleSelectRegion = useCallback(
    (commentId: string) => {
      const comment = commentsForSelectRef.current.find((c) => c.id === commentId);
      if (comment) handleCommentClick(comment);
    },
    [handleCommentClick],
  );

  // Scroll the virtualized page (and target highlight rect) into the viewport.
  // Keyed to selection + document only so zoom does not snap back to a prior comment.
  useEffect(() => {
    if (!activeSelection || numPages <= 0) {
      pendingSelectionRef.current = null;
      return;
    }
    const anchor =
      decodePdfAnchor(activeSelection.anchor_content) ??
      surfacePdfTarget(activeSelection.anchor_content);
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
    if (!scroller) return;
    if (!pendingSelectionRef.current && !pendingFindJumpRef.current) return;
    const expected = expectedScrollTopRef.current;
    if (expected !== null && Math.abs(scroller.scrollTop - expected) <= 2) {
      return;
    }
    expectedScrollTopRef.current = null;
    pendingSelectionRef.current = null;
    pendingFindJumpRef.current = null;
  }, []);

  const compiledFindQuery = useMemo(
    () => compilePdfFindQuery(findQuery, findOptions),
    [findQuery, findOptions],
  );

  const findMatches =
    findMatchesState.searchKey === searchKey ? findMatchesState.matches : EMPTY_FIND_MATCHES;
  const currentMeasuredByPage =
    measuredHighlights.searchKey === searchKey ? measuredHighlights.byPage : EMPTY_MEASURED_BY_PAGE;

  const findMatchesByPage = useMemo(() => {
    const grouped = new Map<number, PdfPageTextMatch[]>();
    for (const match of findMatches) {
      let list = grouped.get(match.pageNumber);
      if (!list) {
        list = [];
        grouped.set(match.pageNumber, list);
      }
      list.push({ start: match.start, end: match.end });
    }
    return grouped;
  }, [findMatches]);

  const activeFindMatch =
    activeFindIndex >= 0 && activeFindIndex < findMatches.length
      ? findMatches[activeFindIndex]!
      : null;

  const measuredHighlightsRef = useRef(measuredHighlights);
  measuredHighlightsRef.current = measuredHighlights;

  const clearFindState = useCallback(() => {
    pendingFindJumpRef.current = null;
    selectedMatchKeyRef.current = null;
    const emptyMeasured: MeasuredHighlightsState = {
      searchKey: "",
      byPage: EMPTY_MEASURED_BY_PAGE,
    };
    measuredHighlightsRef.current = emptyMeasured;
    setFindQuery("");
    setFindMatchesState({ searchKey: "", matches: EMPTY_FIND_MATCHES });
    setActiveFindIndex(-1);
    setFindScanning(false);
    setFindIncomplete(false);
    setMeasuredHighlights(emptyMeasured);
  }, []);

  const openFind = useCallback(() => {
    if (isSearchControlled) {
      onSearchOpenChangeRef.current?.(true);
    } else {
      setUncontrolledSearchOpen(true);
    }
    setLocalFocusNonce((n) => n + 1);
  }, [isSearchControlled]);

  const closeFind = useCallback(() => {
    clearFindState();
    if (isSearchControlled) {
      onSearchOpenChangeRef.current?.(false);
    } else {
      setUncontrolledSearchOpen(false);
    }
  }, [clearFindState, isSearchControlled]);

  const toggleFind = useCallback(() => {
    if (effectiveSearchOpen) {
      closeFind();
    } else {
      openFind();
    }
  }, [closeFind, effectiveSearchOpen, openFind]);

  // Keep every close path identical, including when the parent toggles searchOpen off.
  useEffect(() => {
    if (!effectiveSearchOpen) {
      clearFindState();
    }
  }, [clearFindState, effectiveSearchOpen]);

  // Clear cached/in-flight page text and search results whenever the PDF source switches.
  useEffect(() => {
    const prev = pageTextExtractorRef.current;
    pageTextExtractorRef.current = createPageTextExtractor();
    // Wake any queued waiters on the replaced document so they observe cancellation.
    while (prev.waiters.length > 0) prev.waiters.shift()?.();
    setTextLayerVersions({});
    clearFindState();
  }, [clearFindState, docInstanceId]);

  const jumpToFindMatch = useCallback(
    (match: PdfFindMatch) => {
      if (match.pageNumber < 1 || match.pageNumber > numPagesRef.current) return;
      const activeSearchKey = searchKeyRef.current;
      const currentMeasured = measuredHighlightsRef.current;
      const pageMeasured =
        currentMeasured.searchKey === activeSearchKey
          ? currentMeasured.byPage[match.pageNumber]
          : undefined;
      const measuredMatch = pageMeasured?.find(
        (item) => item.matchIndexInPage === match.matchIndexInPage,
      );
      const firstRect = measuredMatch?.rects[0];
      if (firstRect) {
        pendingFindJumpRef.current = {
          searchKey: activeSearchKey,
          pageNumber: match.pageNumber,
          matchIndexInPage: match.matchIndexInPage,
          fineCentered: true,
        };
        scrollToHighlight(match.pageNumber - 1, firstRect);
      } else {
        pendingFindJumpRef.current = {
          searchKey: activeSearchKey,
          pageNumber: match.pageNumber,
          matchIndexInPage: match.matchIndexInPage,
          fineCentered: false,
        };
        scrollToHighlight(match.pageNumber - 1);
      }
    },
    [scrollToHighlight],
  );

  const getVisiblePageNumber = useCallback(() => {
    const items = virtualizer.getVirtualItems();
    const scroller = containerRef.current;
    if (items.length === 0) return 1;
    if (!scroller) return items[0]!.index + 1;
    const scrollTop = scroller.scrollTop;
    const visible = items.find((item) => item.end > scrollTop) ?? items[0]!;
    return visible.index + 1;
  }, [virtualizer]);

  // Document-wide cancellable scan across all pages (mounted and virtualized).
  // Page text extraction is deduplicated and concurrency-bounded per loaded PDF
  // so rapid retyping never multiplies concurrent Range requests.
  useEffect(() => {
    selectedMatchKeyRef.current = null;
    pendingFindJumpRef.current = null;
    const emptyMeasured: MeasuredHighlightsState = {
      searchKey,
      byPage: EMPTY_MEASURED_BY_PAGE,
    };
    measuredHighlightsRef.current = emptyMeasured;
    setMeasuredHighlights(emptyMeasured);

    if (
      !effectiveSearchOpen ||
      !loadedPdf ||
      numPages <= 0 ||
      compiledFindQuery.empty ||
      !compiledFindQuery.valid
    ) {
      setFindMatchesState({ searchKey, matches: EMPTY_FIND_MATCHES });
      setActiveFindIndex(-1);
      setFindScanning(false);
      setFindIncomplete(false);
      return;
    }

    let cancelled = false;
    const extractor = pageTextExtractorRef.current;
    const pageMatchesByPage = new Map<number, PdfPageTextMatch[]>();
    const missingPages: number[] = [];
    let failedCount = 0;
    let hasCommittedHit = false;
    let lastSnapshotAt = 0;

    const buildOrderedMatches = (): PdfFindMatch[] => {
      const ordered: PdfFindMatch[] = [];
      for (let pageNumber = 1; pageNumber <= numPages; pageNumber++) {
        const hits = pageMatchesByPage.get(pageNumber);
        if (!hits || hits.length === 0) continue;
        for (let i = 0; i < hits.length; i++) {
          const hit = hits[i]!;
          ordered.push({
            pageNumber,
            matchIndexInPage: i,
            start: hit.start,
            end: hit.end,
          });
        }
      }
      return ordered;
    };

    const commitSnapshot = () => {
      if (cancelled) return;
      lastSnapshotAt = performance.now();
      const ordered = buildOrderedMatches();
      setFindMatchesState({ searchKey, matches: ordered });
      setFindIncomplete(failedCount > 0);
      if (ordered.length === 0) {
        setActiveFindIndex(-1);
        return;
      }
      hasCommittedHit = true;
      const prevKey = selectedMatchKeyRef.current;
      if (prevKey) {
        const preservedIdx = ordered.findIndex(
          (m) =>
            m.pageNumber === prevKey.pageNumber && m.matchIndexInPage === prevKey.matchIndexInPage,
        );
        if (preservedIdx !== -1) {
          setActiveFindIndex(preservedIdx);
          return;
        }
      }
      const initialIdx = findInitialMatchIndex(ordered, getVisiblePageNumber());
      if (initialIdx !== -1) {
        const chosen = ordered[initialIdx]!;
        selectedMatchKeyRef.current = {
          pageNumber: chosen.pageNumber,
          matchIndexInPage: chosen.matchIndexInPage,
        };
        setActiveFindIndex(initialIdx);
        jumpToFindMatch(chosen);
      }
    };

    for (let pageNumber = 1; pageNumber <= numPages; pageNumber++) {
      const cached = extractor.cache.get(pageNumber);
      if (cached !== undefined) {
        const hits = compiledFindQuery.matchPage(cached);
        if (hits.length > 0) pageMatchesByPage.set(pageNumber, hits);
      } else {
        missingPages.push(pageNumber);
      }
    }

    commitSnapshot();
    if (missingPages.length === 0) {
      setFindScanning(false);
      return;
    }

    const extractPageTextOnce = async (pageNumber: number): Promise<string | null> => {
      const cached = extractor.cache.get(pageNumber);
      if (cached !== undefined) return cached;
      const existing = extractor.inFlight.get(pageNumber);
      if (existing) return existing;

      // Wait for one of the document-wide extraction slots, aborting immediately if cancelled.
      const acquire = async (): Promise<boolean> => {
        if (cancelled) return false;
        if (extractor.active < FIND_SCAN_CONCURRENCY) {
          extractor.active += 1;
          return true;
        }
        await new Promise<void>((resolve) => {
          extractor.waiters.push(resolve);
        });
        return acquire();
      };

      const acquired = await acquire();
      if (!acquired) return null;

      // Re-check cache/inFlight after waiting for a slot.
      const postWaitCached = extractor.cache.get(pageNumber);
      if (postWaitCached !== undefined) {
        extractor.active -= 1;
        extractor.waiters.shift()?.();
        return postWaitCached;
      }
      const postWaitInFlight = extractor.inFlight.get(pageNumber);
      if (postWaitInFlight) {
        extractor.active -= 1;
        extractor.waiters.shift()?.();
        return postWaitInFlight;
      }

      const task = (async (): Promise<string | null> => {
        try {
          const page = await loadedPdf.getPage(pageNumber);
          if (typeof page.getTextContent !== "function") {
            extractor.cache.set(pageNumber, "");
            return "";
          }
          const content = await page.getTextContent();
          const text = extractPdfPageText(content as PdfTextContentLike);
          extractor.cache.set(pageNumber, text);
          return text;
        } catch {
          // Never cache a rejected page read so transient getTextContent failures
          // retry on later searches (pdf.js-cached getPage failures still surface
          // as an incomplete scan until the PDF is reloaded).
          return null;
        } finally {
          extractor.inFlight.delete(pageNumber);
          extractor.active -= 1;
          extractor.waiters.shift()?.();
        }
      })();

      extractor.inFlight.set(pageNumber, task);
      return task;
    };

    setFindScanning(true);
    let cursor = 0;
    const scanPage = async (pageNumber: number): Promise<void> => {
      const text = await extractPageTextOnce(pageNumber);
      if (cancelled) return;
      if (text === null) {
        failedCount += 1;
        return;
      }
      const hits = compiledFindQuery.matchPage(text);
      if (hits.length > 0) {
        pageMatchesByPage.set(pageNumber, hits);
        // Publish immediately on the first hit, then throttle intermediate
        // rebuilds by wall clock so large matching PDFs stay responsive.
        if (
          !hasCommittedHit ||
          performance.now() - lastSnapshotAt >= FIND_SCAN_SNAPSHOT_INTERVAL_MS
        ) {
          commitSnapshot();
        }
      }
    };
    const runNext = (): Promise<void> => {
      if (cancelled || cursor >= missingPages.length) return Promise.resolve();
      const pageNumber = missingPages[cursor++]!;
      return scanPage(pageNumber).then(runNext);
    };

    void Promise.all(
      Array.from({ length: Math.min(FIND_SCAN_CONCURRENCY, missingPages.length) }, () => runNext()),
    ).then(() => {
      if (cancelled) return;
      commitSnapshot();
      setFindScanning(false);
    });

    return () => {
      cancelled = true;
      // Wake any waiters queued by this scan so they drop out immediately.
      while (extractor.waiters.length > 0) extractor.waiters.shift()?.();
    };
  }, [
    compiledFindQuery,
    docInstanceId,
    effectiveSearchOpen,
    getVisiblePageNumber,
    jumpToFindMatch,
    loadedPdf,
    numPages,
    searchKey,
  ]);

  const stepFindMatch = useCallback(
    (delta: 1 | -1) => {
      if (findMatches.length === 0) return;
      const nextIdx = stepPdfFindIndex(activeFindIndex, findMatches.length, delta);
      if (nextIdx === -1) return;
      const nextMatch = findMatches[nextIdx]!;
      selectedMatchKeyRef.current = {
        pageNumber: nextMatch.pageNumber,
        matchIndexInPage: nextMatch.matchIndexInPage,
      };
      setActiveFindIndex(nextIdx);
      jumpToFindMatch(nextMatch);
    },
    [activeFindIndex, findMatches, jumpToFindMatch],
  );

  const handlePageTextSuccess = useCallback((pageNumber: number, textContent: unknown) => {
    if (
      textContent &&
      typeof textContent === "object" &&
      Array.isArray((textContent as PdfTextContentLike).items)
    ) {
      pageTextExtractorRef.current.cache.set(
        pageNumber,
        extractPdfPageText(textContent as PdfTextContentLike),
      );
    }
  }, []);

  const handleTextLayerRenderSuccess = useCallback((pageNumber: number) => {
    setTextLayerVersions((prev) => ({ ...prev, [pageNumber]: (prev[pageNumber] ?? 0) + 1 }));
  }, []);

  const virtualItems = virtualizer.getVirtualItems();
  const mountedPagesKey = virtualItems.map((item) => item.index + 1).join(",");

  // Measure highlight rectangles on currently mounted pages whenever matches,
  // mounted pages, scale, or TextLayer renders update, and fine-center any
  // pending jump onto its exact rendered match rectangle.
  useLayoutEffect(() => {
    const container = containerRef.current;
    if (pendingFindJumpRef.current && pendingFindJumpRef.current.searchKey !== searchKey) {
      pendingFindJumpRef.current = null;
    }
    if (!effectiveSearchOpen || !container || findMatchesByPage.size === 0) {
      const emptyMeasured: MeasuredHighlightsState = {
        searchKey,
        byPage: EMPTY_MEASURED_BY_PAGE,
      };
      measuredHighlightsRef.current = emptyMeasured;
      setMeasuredHighlights((prev) =>
        prev.searchKey === searchKey && Object.keys(prev.byPage).length === 0
          ? prev
          : emptyMeasured,
      );
      return;
    }

    const nextByPage: Record<number, PdfMeasuredPageMatch[]> = {};
    const pageEls = container.querySelectorAll<HTMLElement>("[data-page-number]");
    for (const pageEl of pageEls) {
      const pageNumber = getPageNumber(pageEl);
      const pageMatches = findMatchesByPage.get(pageNumber);
      if (!pageMatches || pageMatches.length === 0) continue;
      const rects = measurePageMatchRects(pageEl, compiledFindQuery, pageMatches);
      if (rects.length > 0) {
        nextByPage[pageNumber] = rects;
      }
    }
    const nextState: MeasuredHighlightsState = { searchKey, byPage: nextByPage };
    measuredHighlightsRef.current = nextState;
    setMeasuredHighlights(nextState);

    const pending = pendingFindJumpRef.current;
    if (pending && pending.searchKey === searchKey && !pending.fineCentered) {
      const targetMatch = nextByPage[pending.pageNumber]?.find(
        (m) => m.matchIndexInPage === pending.matchIndexInPage,
      );
      const firstRect = targetMatch?.rects[0];
      if (firstRect) {
        pending.fineCentered = true;
        scrollToHighlight(pending.pageNumber - 1, firstRect);
      }
    }
  }, [
    compiledFindQuery,
    containerWidth,
    effectiveSearchOpen,
    findMatchesByPage,
    mountedPagesKey,
    scale,
    scrollToHighlight,
    searchKey,
    textLayerVersions,
  ]);

  // Escape closes PDF find even when focus moved out of the find bar onto a PDF
  // page, but only while this viewer owns shortcuts (never while chat is active).
  useEffect(() => {
    if (!effectiveSearchOpen) return;
    const handler = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.key !== "Escape") return;
      if (ownsFindShortcutRef.current && !ownsFindShortcutRef.current()) return;
      if (isFocusInDialogOrMenu() || isKeyOwningOverlayOpen()) return;
      e.preventDefault();
      e.stopPropagation();
      closeFind();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [closeFind, effectiveSearchOpen]);

  const findStatus = formatPdfFindStatus({
    query: findQuery,
    activeIndex: activeFindIndex,
    total: findMatches.length,
    searching: findScanning,
    invalid: !compiledFindQuery.valid,
    incomplete: findIncomplete,
  });

  // Drop the native selection once our overlay covers it — otherwise the app
  // theme's ::selection highlight stacks underneath and looks misaligned.
  useEffect(() => {
    if (!activeSelection) return;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) sel.removeAllRanges();
  }, [activeSelection]);

  const resolveCommentSelection = useCallback(
    (range: Range, text: string, container: HTMLElement) => {
      const pageEl = findPageElement(range.commonAncestorContainer, container);
      if (!pageEl) return null;
      const rects = getSelectionNormalizedRects(range, pageEl);
      if (rects.length === 0) return null;
      return encodePdfAnchor(getPageNumber(pageEl), rects, text);
    },
    [],
  );
  const addComment = (selection: ActiveSelection) => {
    if (!canEdit || !onSetActiveSelection) return false;
    onSetActiveSelection(selection);
    setFloating(null);
    return true;
  };
  useAddCommentShortcut({
    enabled: canEdit && !!onSetActiveSelection,
    surface: () => containerRef.current,
    onAddComment: () => {
      const container = containerRef.current;
      const nativeSelection = liveCommentSelection(container);
      if (!nativeSelection || !container) return false;
      const selection = resolveCommentSelection(
        nativeSelection.range,
        nativeSelection.text,
        container,
      );
      return !!selection && addComment(selection);
    },
  });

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
      const nativeSelection = liveCommentSelection(container, sel);
      if (!nativeSelection) return;
      const selection = resolveCommentSelection(
        nativeSelection.range,
        nativeSelection.text,
        container,
      );
      if (!selection) return;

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
  }, [canEdit, onSetActiveSelection, resolveCommentSelection]);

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
    <div
      ref={annotatePreviewRef}
      className="relative flex h-full flex-col"
      data-escape-owner={!isSearchControlled && effectiveSearchOpen ? "" : undefined}
    >
      {/* Toolbar: page count + find + zoom controls. */}
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-1.5">
        <span className="text-sm text-muted-foreground tabular-nums">
          {numPages > 0 ? `${numPages} page${numPages === 1 ? "" : "s"}` : ""}
        </span>
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant={effectiveSearchOpen ? "secondary" : "ghost"}
            size="icon-sm"
            aria-label="Find in PDF"
            aria-pressed={effectiveSearchOpen}
            title={`Find in PDF (${shortcutText(shortcutKeys("find.open"))})`}
            disabled={!loadedPdf || numPages === 0}
            onClick={toggleFind}
          >
            <SearchIcon className="size-4" />
          </Button>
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

      {effectiveSearchOpen && (
        <div
          data-testid="pdf-find-bar"
          className="shrink-0 border-b border-border bg-card/95 px-2 py-1"
        >
          <TooltipProvider>
            <FindBar
              label="Find in PDF"
              query={findQuery}
              onQueryChange={setFindQuery}
              options={findOptions}
              onOptionsChange={setFindOptions}
              status={findStatus}
              hasMatches={findMatches.length > 0}
              searching={findScanning}
              onNext={() => stepFindMatch(1)}
              onPrevious={() => stepFindMatch(-1)}
              onClose={closeFind}
              focusRequest={findFocusRequest}
              testIdPrefix="pdf-find"
              className="w-full max-w-full rounded-md border-border/70 bg-background/80 shadow-none"
            />
          </TooltipProvider>
        </div>
      )}

      <div
        ref={containerRef}
        tabIndex={-1}
        onScroll={handleScrollerScroll}
        className="pdf-viewer min-h-0 flex-1 overflow-auto bg-muted/30 p-4 outline-none"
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
                  {virtualItems.map((virtualItem) => {
                    const pageNumber = virtualItem.index + 1;
                    return (
                      <PdfVirtualPageRow
                        key={virtualItem.key}
                        pageIndex={virtualItem.index}
                        pageNumber={pageNumber}
                        pageWidth={pageWidth}
                        pageHeight={virtualItem.size}
                        start={virtualItem.start}
                        comments={comments}
                        activeSelection={activeSelection}
                        findMatches={currentMeasuredByPage[pageNumber] ?? EMPTY_MEASURED_MATCHES}
                        activeFindMatchIndexInPage={
                          activeFindMatch?.pageNumber === pageNumber
                            ? activeFindMatch.matchIndexInPage
                            : null
                        }
                        onPageLoadSuccess={handlePageLoadSuccess}
                        onPageTextSuccess={handlePageTextSuccess}
                        onTextLayerRenderSuccess={handleTextLayerRenderSuccess}
                        onCommentClick={handleCommentClick}
                        annotateActive={annotateActive}
                        savedBoxes={savedBoxesByPage[pageNumber] ?? EMPTY_SAVED_BOXES}
                        pendingBox={
                          annotate.pendingPick?.anchor.surface?.type === "pdf" &&
                          annotate.pendingPick.anchor.surface.page === pageNumber
                            ? annotate.pendingPick.anchor.region
                            : null
                        }
                        onRegionBox={handleRegionBox}
                        onSelectRegion={handleSelectRegion}
                      />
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
            aria-keyshortcuts={addCommentShortcut.aria}
            className={`fixed z-50 ${ADD_COMMENT_BUTTON_CLASS_NAME}`}
            style={commentControlPosition(floating.x, floating.y)}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => addComment(floating.selection)}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
            <AddCommentShortcutKeys keys={addCommentShortcut.keys} />
          </button>,
          getEmbedRoot() ?? document.body,
        )}
      {annotate.pendingPick && (
        <AnnotationComposer
          label={annotate.pendingPick.anchor.target.label}
          viewportRect={annotate.pendingPick.rect}
          previewRef={annotatePreviewRef}
          iframe={null}
          onSubmit={annotate.submit}
          onCancel={annotate.cancel}
        />
      )}
    </div>
  );
}

/** The page and box of a PDF box annotation, in the shape the scroll jump takes. */
function surfacePdfTarget(
  anchorContent: string,
): { page: number; rects: { x: number; y: number; w: number; h: number }[] } | null {
  const anchor = decodeElementAnchor(anchorContent);
  if (anchor?.surface?.type !== "pdf" || !anchor.region) return null;
  return { page: anchor.surface.page, rects: [anchor.region] };
}
