// Read-only client-side preview for Office Open XML documents (.docx, .xlsx, .pptx).
//
// Powered by `@silurus/ooxml` (MIT, Rust/WASM parsers + HTML5 Canvas 2D), loaded
// lazily per format so neither the main bundle nor unopened Office formats pay
// for unused WASM/JS. Runs fully offline with system font fallback, CJK script
// resolution, built-in archive limits (256 MiB total inflated, 128 MiB entry,
// 4096 entries), and disabled document hyperlinks — no server conversion and no
// outbound network requests.

import { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import {
  AlertTriangleIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  ChevronUpIcon,
  DownloadIcon,
  FileSpreadsheetIcon,
  Maximize2Icon,
  MinusIcon,
  PlusIcon,
  SearchIcon,
  TableIcon,
  XIcon,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import {
  downloadWorkspaceFile,
  fileContentToBlob,
  type FileContentResponse,
} from "@/hooks/useFileContent";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { hasCommandModifier } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { getOfficeFormat, type OfficeFormat } from "./codeViewerHelpers";
import {
  describeOfficeLoadError,
  officeFormatLabel,
  officeFormatShortLabel,
  officeViewerDeskTheme,
  resolveOfficeCjkFallback,
  type OfficeLoadErrorInfo,
} from "./officeHelpers";
import { PreviewSearchBar } from "./PreviewSearchBar";
import { SpreadsheetPreview } from "./SpreadsheetPreview";
import { useScrollRestore } from "./useScrollRestore";

interface OfficeViewerHandle {
  zoomIn: () => void;
  zoomOut: () => void;
  fitWidth: () => void;
  getScale: () => number;
  findText: (query: string) => Promise<readonly unknown[]>;
  findNext: () => Promise<unknown | null>;
  findPrev: () => Promise<unknown | null>;
  clearFind: () => void;
  scrollToPage?: (index: number) => void;
  scrollToSlide?: (index: number) => void;
  destroy: () => void;
}

export interface OfficeViewerProps {
  blob?: Blob;
  contentType?: string | null;
  data?: FileContentResponse;
  conversationId: string;
  path: string;
  panelOpen?: boolean;
  ownsFindShortcut?: () => boolean;
  searchOpen?: boolean;
  setSearchOpen?: (open: boolean) => void;
  searchInputRef?: RefObject<HTMLInputElement | null>;
}

interface DegradedCardProps {
  info: OfficeLoadErrorInfo;
  onDownload: () => void;
  onOpenTable?: () => void;
}

function OfficeDegradedCard({ info, onDownload, onOpenTable }: DegradedCardProps) {
  return (
    <div
      role="alert"
      data-testid="office-preview-degraded"
      className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center"
    >
      <AlertTriangleIcon className="size-6 shrink-0 text-muted-foreground" aria-hidden="true" />
      <div className="max-w-md space-y-1">
        <p className="text-sm font-medium text-foreground">{info.title}</p>
        <p className="text-sm text-muted-foreground">{info.detail}</p>
      </div>
      <div className="flex flex-wrap items-center justify-center gap-2">
        {onOpenTable && (
          <Button type="button" variant="default" size="sm" onClick={onOpenTable}>
            <TableIcon className="size-4" aria-hidden="true" />
            Open in Table view
          </Button>
        )}
        <Button type="button" variant="outline" size="sm" onClick={onDownload}>
          <DownloadIcon className="size-4" aria-hidden="true" />
          Download file
        </Button>
      </div>
    </div>
  );
}

function extractMatchIndex(match: unknown): number | null {
  if (!match || typeof match !== "object") return null;
  const candidate = (match as { matchIndex?: unknown }).matchIndex;
  return typeof candidate === "number" && Number.isInteger(candidate) && candidate >= 0
    ? candidate
    : null;
}

export function OfficeViewer({
  blob,
  contentType,
  data,
  conversationId,
  path,
  panelOpen = true,
  ownsFindShortcut,
  searchOpen = false,
  setSearchOpen,
  searchInputRef,
}: OfficeViewerProps) {
  const mode = useResolvedThemeMode();
  const isMobile = useIsMobileViewport();
  const deskTheme = officeViewerDeskTheme(mode);
  const deskThemeRef = useRef(deskTheme);
  deskThemeRef.current = deskTheme;
  const isMobileRef = useRef(isMobile);
  isMobileRef.current = isMobile;

  const effectiveContentType = contentType ?? data?.content_type ?? null;
  const format = getOfficeFormat(path, effectiveContentType);
  const truncated = data?.truncated ?? false;

  const sourceBlob = useMemo(() => {
    if (blob) return blob;
    if (data) return fileContentToBlob(data);
    return null;
  }, [blob, data]);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const viewerRef = useRef<OfficeViewerHandle | null>(null);
  const localSearchInputRef = useRef<HTMLInputElement | null>(null);
  const effectiveSearchInputRef = searchInputRef ?? localSearchInputRef;

  // Shared refs for upstream SpreadsheetPreview in XLSX Table mode (Find + scroll restore).
  const tablePreviewRef = useRef<HTMLDivElement>(null);
  const [tableScroller, setTableScroller] = useState(false);
  const [tableRowsVersion, setTableRowsVersion] = useState(0);

  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [errorInfo, setErrorInfo] = useState<OfficeLoadErrorInfo | null>(null);
  const [currentIndex, setCurrentIndex] = useState(0);
  const [totalCount, setTotalCount] = useState(0);
  const [scale, setScale] = useState(1);
  const [partFailureCount, setPartFailureCount] = useState(0);
  const [xlsxMode, setXlsxMode] = useState<"visual" | "table">("visual");

  // In-document search state (used for DOCX/PPTX visual find and XLSX Table PreviewSearchBar).
  const [localSearchOpen, setLocalSearchOpen] = useState(false);
  const isSearchOpen = setSearchOpen ? searchOpen : localSearchOpen;
  const setEffectiveSearchOpen = useCallback(
    (next: boolean) => {
      if (setSearchOpen) setSearchOpen(next);
      else setLocalSearchOpen(next);
    },
    [setSearchOpen],
  );
  const [searchQuery, setSearchQuery] = useState("");
  const [matchCount, setMatchCount] = useState(0);
  const [matchIndex, setMatchIndex] = useState(0);
  const [findPending, setFindPending] = useState(false);
  const findQueryGenRef = useRef(0);
  const findStepGenRef = useRef(0);
  // Serialize in-flight async loads per component so a cancelled PPTX acquisition
  // cannot race a freshly started viewer mount.
  const activeLoadRef = useRef<Promise<void>>(Promise.resolve());

  const canToggleTable = format === "xlsx" && sourceBlob !== null && !truncated;
  const showTableMode = canToggleTable && xlsxMode === "table";
  // Visual XLSX find scans hidden sheets inside @silurus/ooxml@0.90.2 even with
  // hiddenSheetMode: "skip", so visual Find is limited to DOCX/PPTX while XLSX
  // search uses upstream SpreadsheetPreview (visible sheets only) in Table mode.
  const supportsVisualFind = format === "docx" || format === "pptx";
  const canOpenFind = (supportsVisualFind && status === "ready") || showTableMode;

  // Activate the scroll key only in Table mode so useScrollRestore rearms
  // restoration whenever the user toggles Table -> Sheet -> Table.
  const tableScrollKey =
    showTableMode && conversationId && path ? `viewer-preview:${conversationId}:${path}` : null;
  const handleTableScroll = useScrollRestore(
    tablePreviewRef,
    tableScrollKey,
    showTableMode && tableScroller,
  );
  const handleTableRowsChange = useCallback(
    () => setTableRowsVersion((version) => version + 1),
    [],
  );
  const tableSearchVersion = useMemo(
    () => [sourceBlob, tableRowsVersion],
    [sourceBlob, tableRowsVersion],
  );

  // Reset xlsx mode and find state when navigating to a different file.
  useEffect(() => {
    findQueryGenRef.current++;
    findStepGenRef.current++;
    setXlsxMode("visual");
    setSearchQuery("");
    setMatchCount(0);
    setMatchIndex(0);
    setFindPending(false);
    setPartFailureCount(0);
    setTableScroller(false);
  }, [conversationId, path]);

  const handleDownload = useCallback(() => {
    downloadWorkspaceFile(conversationId, path).catch(() => toast.error("Download failed"));
  }, [conversationId, path]);

  const handleToggleXlsxMode = useCallback(() => {
    findQueryGenRef.current++;
    findStepGenRef.current++;
    setSearchQuery("");
    setMatchCount(0);
    setMatchIndex(0);
    setFindPending(false);
    setEffectiveSearchOpen(false);
    setXlsxMode((m) => (m === "visual" ? "table" : "visual"));
  }, [setEffectiveSearchOpen]);

  // Mount and load the format-specific `@silurus/ooxml` viewer lazily.
  useEffect(() => {
    if (showTableMode) {
      findQueryGenRef.current++;
      findStepGenRef.current++;
      setFindPending(false);
      try {
        viewerRef.current?.destroy();
      } catch {
        // Ignore already-destroyed viewer.
      }
      viewerRef.current = null;
      return;
    }

    const container = containerRef.current;
    if (!container) return;

    if (!format) {
      setStatus("error");
      setErrorInfo({
        title: "Unsupported Office file",
        detail:
          "This file format is not supported by the inline Office viewer. Download it to open locally.",
      });
      return;
    }

    if (truncated) {
      setStatus("error");
      setErrorInfo({
        title: `${officeFormatLabel(format)} is too large to preview`,
        detail:
          "Only a partial file was available while the host runner was offline. Download the file to open it locally.",
      });
      return;
    }

    if (!sourceBlob) {
      setStatus("error");
      setErrorInfo({
        title: `Could not preview ${officeFormatLabel(format).toLowerCase()}`,
        detail: "No file content was received. Download the file to open it locally.",
      });
      return;
    }

    let disposed = false;
    let instance: OfficeViewerHandle | null = null;

    const disposeInstance = () => {
      disposed = true;
      findQueryGenRef.current++;
      findStepGenRef.current++;
      if (instance) {
        try {
          instance.destroy();
        } catch {
          // Viewer may already have been destroyed.
        }
        if (viewerRef.current === instance) viewerRef.current = null;
        instance = null;
      }
      container.replaceChildren();
    };

    setStatus("loading");
    setErrorInfo(null);
    setCurrentIndex(0);
    setTotalCount(0);
    setScale(1);
    setPartFailureCount(0);

    const mountViewer = async (officeFormat: OfficeFormat) => {
      // Wait for any previous load teardown to settle so an in-flight PPTX
      // acquisition cannot hold overlapping packages or mutate the container.
      await activeLoadRef.current.catch(() => {});
      if (disposed) return;

      const buffer = await sourceBlob.arrayBuffer();
      if (disposed) return;

      const cjkFallback = resolveOfficeCjkFallback();
      const desk = deskThemeRef.current;
      const commonFailure = () => {
        if (!disposed) setPartFailureCount((n) => n + 1);
      };
      const commonRuntimeError = (err: Error) => {
        if (disposed) return;
        disposeInstance();
        setErrorInfo(describeOfficeLoadError(err, officeFormat));
        setStatus("error");
      };

      if (officeFormat === "docx") {
        const { DocxScrollViewer } = await import("@silurus/ooxml/docx");
        if (disposed) return;
        const viewer = new DocxScrollViewer(container, {
          cjkFallback,
          enableTextSelection: true,
          enableHyperlinks: false,
          enableZoom: true,
          refitOnResize: true,
          gap: isMobileRef.current ? 12 : 20,
          paddingTop: isMobileRef.current ? 12 : 20,
          paddingBottom: isMobileRef.current ? 12 : 20,
          paddingLeft: isMobileRef.current ? 8 : 16,
          paddingRight: isMobileRef.current ? 8 : 16,
          background: desk.background,
          pageShadow: desk.pageShadow,
          onVisiblePageChange: (topIndex, total) => {
            if (disposed) return;
            setCurrentIndex(topIndex);
            setTotalCount(total);
          },
          onScaleChange: (nextScale) => {
            if (!disposed) setScale(nextScale);
          },
          onPartFailure: commonFailure,
          onError: commonRuntimeError,
        });
        instance = viewer;
        viewerRef.current = viewer;
        await viewer.load(buffer);
        if (disposed) {
          disposeInstance();
          return;
        }
        setTotalCount(viewer.pageCount);
        setScale(viewer.getScale());
        setPartFailureCount(viewer.partFailures.length);
        setStatus("ready");
      } else if (officeFormat === "pptx") {
        const { PptxScrollViewer } = await import("@silurus/ooxml/pptx");
        if (disposed) return;
        const viewer = new PptxScrollViewer(container, {
          cjkFallback,
          enableTextSelection: true,
          enableHyperlinks: false,
          enableZoom: true,
          refitOnResize: true,
          gap: isMobileRef.current ? 12 : 20,
          paddingTop: isMobileRef.current ? 12 : 20,
          paddingBottom: isMobileRef.current ? 12 : 20,
          paddingLeft: isMobileRef.current ? 8 : 16,
          paddingRight: isMobileRef.current ? 8 : 16,
          background: desk.background,
          pageShadow: desk.pageShadow,
          onVisibleSlideChange: (topIndex, total) => {
            if (disposed) return;
            setCurrentIndex(topIndex);
            setTotalCount(total);
          },
          onScaleChange: (nextScale) => {
            if (!disposed) setScale(nextScale);
          },
          onPartFailure: commonFailure,
          onError: commonRuntimeError,
        });
        instance = viewer;
        viewerRef.current = viewer;
        await viewer.load(buffer);
        if (disposed) {
          disposeInstance();
          return;
        }
        setTotalCount(viewer.slideCount);
        setScale(viewer.getScale());
        setPartFailureCount(viewer.partFailures.length);
        setStatus("ready");
      } else {
        const { XlsxViewer } = await import("@silurus/ooxml/xlsx");
        if (disposed) return;
        const viewer = new XlsxViewer(container, {
          cjkFallback,
          hiddenSheetMode: "skip",
          enableHyperlinks: false,
          showZoomSlider: !isMobileRef.current,
          onReady: (sheetNames) => {
            if (!disposed) setTotalCount(sheetNames.length);
          },
          onSheetChange: (index, total) => {
            if (disposed) return;
            setCurrentIndex(index);
            setTotalCount(total);
          },
          onScaleChange: (nextScale) => {
            if (!disposed) setScale(nextScale);
          },
          onPartFailure: commonFailure,
          onError: commonRuntimeError,
        });
        instance = viewer;
        viewerRef.current = viewer;
        await viewer.load(buffer);
        if (disposed) {
          disposeInstance();
          return;
        }
        setTotalCount(viewer.sheetCount);
        setCurrentIndex(viewer.sheetIndex);
        setScale(viewer.getScale());
        setPartFailureCount(viewer.partFailures.length);
        setStatus("ready");
      }
    };

    const loadTask = mountViewer(format).catch((err: unknown) => {
      const wasDisposed = disposed;
      disposeInstance();
      if (wasDisposed) return;
      setErrorInfo(describeOfficeLoadError(err, format));
      setStatus("error");
    });
    activeLoadRef.current = loadTask;

    return () => {
      disposeInstance();
    };
  }, [format, sourceBlob, truncated, showTableMode]);

  // Keep Cmd/Ctrl+F wired to visual Find (DOCX/PPTX) or Table PreviewSearchBar (XLSX).
  useEffect(() => {
    if (!panelOpen || !canOpenFind) return;
    const handler = (e: globalThis.KeyboardEvent) => {
      if (
        hasCommandModifier(e) &&
        !e.altKey &&
        !e.shiftKey &&
        e.key.toLowerCase() === "f" &&
        !e.defaultPrevented
      ) {
        if (ownsFindShortcut && !ownsFindShortcut()) return;
        e.preventDefault();
        setEffectiveSearchOpen(true);
        setTimeout(() => effectiveSearchInputRef.current?.focus(), 0);
      } else if (e.key === "Escape" && isSearchOpen) {
        e.preventDefault();
        setEffectiveSearchOpen(false);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [
    panelOpen,
    canOpenFind,
    ownsFindShortcut,
    isSearchOpen,
    setEffectiveSearchOpen,
    effectiveSearchInputRef,
  ]);

  // Run or clear `@silurus/ooxml` visual find for DOCX/PPTX whenever query,
  // mode, open state, or viewer readiness changes.
  useEffect(() => {
    const queryGen = ++findQueryGenRef.current;
    findStepGenRef.current++;
    const viewer = viewerRef.current;
    if (!isSearchOpen || !supportsVisualFind || showTableMode) {
      setSearchQuery("");
      setMatchCount(0);
      setMatchIndex(0);
      setFindPending(false);
      try {
        viewer?.clearFind();
      } catch {
        // Ignore clear on unmounted viewer.
      }
      return;
    }
    if (!viewer || status !== "ready") {
      setFindPending(false);
      return;
    }
    const trimmed = searchQuery.trim();
    if (!trimmed) {
      setFindPending(false);
      try {
        viewer.clearFind();
      } catch {
        // Ignore clear on unmounted viewer.
      }
      setMatchCount(0);
      setMatchIndex(0);
      return;
    }
    setFindPending(true);
    viewer
      .findText(trimmed)
      .then((matches) => {
        if (findQueryGenRef.current !== queryGen || viewerRef.current !== viewer) return;
        setFindPending(false);
        setMatchCount(matches.length);
        setMatchIndex(matches.length > 0 ? 1 : 0);
      })
      .catch(() => {
        if (findQueryGenRef.current !== queryGen || viewerRef.current !== viewer) return;
        setFindPending(false);
        setMatchCount(0);
        setMatchIndex(0);
      });
  }, [isSearchOpen, searchQuery, status, supportsVisualFind, showTableMode]);

  const handleFindStep = useCallback(
    (direction: "next" | "prev") => {
      const viewer = viewerRef.current;
      if (!viewer || !supportsVisualFind || showTableMode || findPending || matchCount === 0) {
        return;
      }
      const queryGen = findQueryGenRef.current;
      const stepGen = ++findStepGenRef.current;
      const op = direction === "next" ? viewer.findNext() : viewer.findPrev();
      void op
        .then((match) => {
          if (
            findQueryGenRef.current !== queryGen ||
            findStepGenRef.current !== stepGen ||
            viewerRef.current !== viewer ||
            match === null
          ) {
            return;
          }
          const reportedIndex = extractMatchIndex(match);
          if (reportedIndex !== null) {
            setMatchIndex(reportedIndex + 1);
            return;
          }
          setMatchIndex((prev) => {
            if (matchCount <= 0) return 0;
            if (direction === "next") return (prev % matchCount) + 1;
            return ((prev - 2 + matchCount) % matchCount) + 1;
          });
        })
        .catch(() => {
          // Ignore navigation errors from a disposed or invalidated viewer.
        });
    },
    [findPending, matchCount, showTableMode, supportsVisualFind],
  );

  const handlePageStep = useCallback(
    (delta: number) => {
      const viewer = viewerRef.current;
      if (!viewer || totalCount <= 0) return;
      const target = Math.max(0, Math.min(totalCount - 1, currentIndex + delta));
      if (format === "docx") viewer.scrollToPage?.(target);
      else if (format === "pptx") viewer.scrollToSlide?.(target);
    },
    [currentIndex, format, totalCount],
  );

  const isPaged = format === "docx" || format === "pptx";
  const showToolbar = Boolean(format) && (status !== "error" || canToggleTable);
  const scalePct = Math.round(scale * 100);

  return (
    <div
      data-testid="office-viewer"
      data-office-format={format ?? "unknown"}
      className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden bg-background"
    >
      {/* Compact control bar: format badge, page/slide/sheet indicator, zoom, find, table toggle */}
      {showToolbar && format && (
        <div
          data-testid="office-toolbar"
          className="flex min-w-0 shrink-0 items-center justify-between gap-1.5 border-b border-border bg-card/80 px-2.5 py-1.5 text-xs"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="inline-flex shrink-0 items-center rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] font-medium text-muted-foreground">
              {officeFormatShortLabel(format)}
            </span>
            {isPaged && status !== "error" && totalCount > 0 && (
              <div className="flex shrink-0 items-center gap-0.5">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="size-6"
                  aria-label={format === "docx" ? "Previous page" : "Previous slide"}
                  disabled={currentIndex <= 0}
                  onClick={() => handlePageStep(-1)}
                >
                  <ChevronLeftIcon className="size-3.5" />
                </Button>
                <span
                  data-testid="office-page-indicator"
                  className="px-1 text-xs text-muted-foreground tabular-nums"
                >
                  {currentIndex + 1} / {totalCount}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="size-6"
                  aria-label={format === "docx" ? "Next page" : "Next slide"}
                  disabled={currentIndex >= totalCount - 1}
                  onClick={() => handlePageStep(1)}
                >
                  <ChevronRightIcon className="size-3.5" />
                </Button>
              </div>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-0.5">
            {!showTableMode && status !== "error" && (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="size-6"
                  aria-label="Zoom out"
                  disabled={status !== "ready"}
                  onClick={() => viewerRef.current?.zoomOut()}
                >
                  <MinusIcon className="size-3.5" />
                </Button>
                <span
                  data-testid="office-zoom-label"
                  className="min-w-[2.75rem] text-center text-xs text-muted-foreground tabular-nums"
                >
                  {scalePct}%
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="size-6"
                  aria-label="Zoom in"
                  disabled={status !== "ready"}
                  onClick={() => viewerRef.current?.zoomIn()}
                >
                  <PlusIcon className="size-3.5" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="size-6"
                  aria-label="Fit width"
                  disabled={status !== "ready"}
                  onClick={() => viewerRef.current?.fitWidth()}
                >
                  <Maximize2Icon className="size-3.5" />
                </Button>
              </>
            )}
            {canOpenFind && (
              <Button
                type="button"
                variant={isSearchOpen ? "default" : "ghost"}
                size="icon-sm"
                className="size-6"
                aria-label="Find in document"
                onClick={() => {
                  const next = !isSearchOpen;
                  setEffectiveSearchOpen(next);
                  if (next) setTimeout(() => effectiveSearchInputRef.current?.focus(), 0);
                }}
              >
                <SearchIcon className="size-3.5" />
              </Button>
            )}
            {canToggleTable && (
              <Button
                type="button"
                variant={showTableMode ? "default" : "ghost"}
                size="sm"
                className="h-6 gap-1 px-2 text-xs"
                aria-label={showTableMode ? "Switch to sheet view" : "Switch to table view"}
                onClick={handleToggleXlsxMode}
              >
                {showTableMode ? (
                  <>
                    <FileSpreadsheetIcon className="size-3.5" />
                    Sheet
                  </>
                ) : (
                  <>
                    <TableIcon className="size-3.5" />
                    Table
                  </>
                )}
              </Button>
            )}
          </div>
        </div>
      )}

      {/* In-document find bar (DOCX/PPTX visual find) */}
      {isSearchOpen && supportsVisualFind && !showTableMode && status !== "error" && (
        <div
          data-testid="office-find-bar"
          className="flex min-w-0 shrink-0 items-center gap-1.5 border-b border-border bg-card/90 px-3 py-1.5"
        >
          <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
          <input
            ref={effectiveSearchInputRef}
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            onKeyDown={(e) => {
              if (isImeCompositionKeyEvent(e)) return;
              if (e.key === "Enter" && !findPending && matchCount > 0) {
                e.preventDefault();
                handleFindStep(e.shiftKey ? "prev" : "next");
              } else if (e.key === "Escape") {
                e.preventDefault();
                setEffectiveSearchOpen(false);
              }
            }}
            placeholder="Find in document…"
            className="min-w-0 flex-1 bg-transparent text-sm outline-none"
          />
          <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
            {searchQuery.trim()
              ? findPending
                ? "Searching…"
                : matchCount > 0
                  ? `${matchIndex} / ${matchCount}`
                  : "No results"
              : ""}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="size-6"
            aria-label="Previous match"
            disabled={findPending || matchCount === 0}
            onClick={() => handleFindStep("prev")}
          >
            <ChevronUpIcon className="size-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="size-6"
            aria-label="Next match"
            disabled={findPending || matchCount === 0}
            onClick={() => handleFindStep("next")}
          >
            <ChevronDownIcon className="size-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="size-6"
            aria-label="Close find"
            onClick={() => setEffectiveSearchOpen(false)}
          >
            <XIcon className="size-3.5" />
          </Button>
        </div>
      )}

      {/* Non-fatal partial-parse notice */}
      {partFailureCount > 0 && status === "ready" && !showTableMode && (
        <div
          role="status"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-border bg-warning/10 px-3 py-1.5 text-xs text-foreground"
        >
          <span className="flex min-w-0 items-center gap-1.5">
            <AlertTriangleIcon className="size-3.5 shrink-0 text-warning" />
            <span className="truncate">
              {partFailureCount === 1
                ? "1 document part could not be displayed."
                : `${partFailureCount} document parts could not be displayed.`}
            </span>
          </span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-2 text-xs"
            onClick={handleDownload}
          >
            Download
          </Button>
        </div>
      )}

      {/* Main surface */}
      {showTableMode && sourceBlob ? (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          <PreviewSearchBar
            containerRef={tablePreviewRef}
            contentVersion={tableSearchVersion}
            open={isSearchOpen}
            onClose={() => setEffectiveSearchOpen(false)}
            inputRef={effectiveSearchInputRef}
          />
          <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
            <SpreadsheetPreview
              blob={sourceBlob}
              content=""
              encoding="base64"
              path={path}
              truncated={truncated}
              rootRef={tablePreviewRef}
              onScroll={handleTableScroll}
              onRowsChange={handleTableRowsChange}
              onScrollerChange={setTableScroller}
            />
          </div>
        </div>
      ) : (
        <div
          className="relative min-h-0 min-w-0 flex-1 overflow-hidden"
          style={isPaged ? { background: deskTheme.background } : undefined}
        >
          <div
            ref={containerRef}
            data-testid="office-viewer-surface"
            className="h-full w-full min-w-0 overflow-hidden"
          />
          {status === "loading" && (
            <div className="absolute inset-0 flex items-center justify-center bg-background/80 p-8 text-sm text-muted-foreground">
              Loading {format ? officeFormatShortLabel(format) : "Office"} preview…
            </div>
          )}
          {status === "error" && errorInfo && (
            <div className="absolute inset-0 bg-background">
              <OfficeDegradedCard
                info={errorInfo}
                onDownload={handleDownload}
                onOpenTable={canToggleTable ? handleToggleXlsxMode : undefined}
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
