// Read-only client-side preview for Office Open XML documents (.docx, .xlsx, .pptx).
//
// Powered by `@silurus/ooxml` (MIT, Rust/WASM parsers + HTML5 Canvas 2D), loaded
// lazily per format so neither the main bundle nor unopened Office formats pay
// for unused WASM/JS. Runs fully offline with system font fallback and CJK
// script resolution — no server conversion and no outbound network requests.

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type RefObject,
} from "react";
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
import { cn } from "@/lib/utils";
import { getOfficeFormat, type OfficeFormat } from "./codeViewerHelpers";
import { DataTableView } from "./DataTablePreview";
import {
  describeOfficeLoadError,
  OFFICE_RESOURCE_LIMITS,
  officeFormatLabel,
  officeFormatShortLabel,
  officeViewerDeskTheme,
  resolveOfficeCjkFallback,
  type OfficeLoadErrorInfo,
} from "./officeHelpers";
import { readWorkbook, WorkbookError, type WorkbookSheet } from "./xlsx";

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
}

function OfficeDegradedCard({ info, onDownload }: DegradedCardProps) {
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
      <Button type="button" variant="outline" size="sm" onClick={onDownload}>
        <DownloadIcon className="size-4" aria-hidden="true" />
        Download file
      </Button>
    </div>
  );
}

/** Fallback sortable/filterable data-table mode for `.xlsx` workbooks. */
function XlsxTableFallback({
  sourceBlob,
  path,
  onDownload,
}: {
  sourceBlob: Blob;
  path: string;
  onDownload: () => void;
}) {
  const [state, setState] = useState<
    | { status: "loading" }
    | { status: "error"; message: string }
    | { status: "ready"; sheets: WorkbookSheet[] }
  >({ status: "loading" });
  const [activeSheet, setActiveSheet] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    sourceBlob
      .arrayBuffer()
      .then((buf) => readWorkbook(new Uint8Array(buf)))
      .then(
        (sheets) => {
          if (cancelled) return;
          setActiveSheet(0);
          setState({ status: "ready", sheets });
        },
        (error: unknown) => {
          if (cancelled) return;
          setState({
            status: "error",
            message:
              error instanceof WorkbookError
                ? error.message
                : "This workbook could not be read as a table.",
          });
        },
      );
    return () => {
      cancelled = true;
    };
  }, [sourceBlob]);

  if (state.status === "loading") {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-sm text-muted-foreground">
        Reading workbook table…
      </div>
    );
  }
  if (state.status === "error") {
    return (
      <OfficeDegradedCard
        info={{ title: "Table view unavailable", detail: state.message }}
        onDownload={onDownload}
      />
    );
  }
  if (state.sheets.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-sm text-muted-foreground">
        This workbook has no sheets.
      </div>
    );
  }

  const index = Math.min(activeSheet, state.sheets.length - 1);
  const sheet = state.sheets[index];
  const moveTab = (event: KeyboardEvent<HTMLDivElement>) => {
    const step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const next = (index + step + state.sheets.length) % state.sheets.length;
    setActiveSheet(next);
    event.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]')[next]?.focus();
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {state.sheets.length > 1 && (
        <div
          role="tablist"
          aria-label="Sheets"
          onKeyDown={moveTab}
          className="flex shrink-0 gap-1 overflow-x-auto border-b px-2 pt-1.5"
        >
          {state.sheets.map((candidate, candidateIndex) => (
            <button
              // eslint-disable-next-line react/no-array-index-key
              key={candidateIndex}
              type="button"
              role="tab"
              aria-selected={candidateIndex === index}
              tabIndex={candidateIndex === index ? 0 : -1}
              onClick={() => setActiveSheet(candidateIndex)}
              className={cn(
                "shrink-0 rounded-t-md border border-b-0 px-3 py-1 text-sm",
                candidateIndex === index
                  ? "bg-background font-medium text-foreground"
                  : "border-transparent text-muted-foreground hover:text-foreground",
              )}
            >
              {candidate.name}
            </button>
          ))}
        </div>
      )}
      <div role={state.sheets.length > 1 ? "tabpanel" : undefined} className="min-h-0 flex-1">
        {sheet.table ? (
          <DataTableView
            key={index}
            table={sheet.table}
            path={state.sheets.length > 1 ? `${path}, sheet ${sheet.name}` : path}
            truncated={false}
          />
        ) : (
          <div className="p-8 text-sm text-muted-foreground">
            {sheet.message ?? "This sheet is empty."}
          </div>
        )}
      </div>
    </div>
  );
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

  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [errorInfo, setErrorInfo] = useState<OfficeLoadErrorInfo | null>(null);
  const [currentIndex, setCurrentIndex] = useState(0);
  const [totalCount, setTotalCount] = useState(0);
  const [scale, setScale] = useState(1);
  const [partFailureCount, setPartFailureCount] = useState(0);
  const [xlsxMode, setXlsxMode] = useState<"visual" | "table">("visual");

  // In-document search state.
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
  const findGenRef = useRef(0);

  // Reset xlsx mode and find state when navigating to a different file.
  useEffect(() => {
    setXlsxMode("visual");
    setSearchQuery("");
    setMatchCount(0);
    setMatchIndex(0);
    setPartFailureCount(0);
  }, [conversationId, path]);

  const handleDownload = useCallback(() => {
    downloadWorkspaceFile(conversationId, path).catch(() => toast.error("Download failed"));
  }, [conversationId, path]);

  // Mount and load the format-specific `@silurus/ooxml` viewer lazily.
  useEffect(() => {
    if (format === "xlsx" && xlsxMode === "table") {
      viewerRef.current?.destroy();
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
    setStatus("loading");
    setErrorInfo(null);
    setCurrentIndex(0);
    setTotalCount(0);
    setScale(1);
    setPartFailureCount(0);

    const mountViewer = async (officeFormat: OfficeFormat) => {
      const buffer = await sourceBlob.arrayBuffer();
      if (disposed) return;

      const cjkFallback = resolveOfficeCjkFallback();
      const desk = deskThemeRef.current;
      const commonFailure = () => {
        if (!disposed) setPartFailureCount((n) => n + 1);
      };
      const commonRuntimeError = (err: Error) => {
        if (disposed) return;
        setErrorInfo(describeOfficeLoadError(err, officeFormat));
        setStatus("error");
      };

      if (officeFormat === "docx") {
        const { DocxScrollViewer } = await import("@silurus/ooxml/docx");
        if (disposed) return;
        const viewer = new DocxScrollViewer(container, {
          cjkFallback,
          resourceLimits: OFFICE_RESOURCE_LIMITS,
          enableTextSelection: true,
          enableHyperlinks: true,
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
          viewer.destroy();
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
          resourceLimits: OFFICE_RESOURCE_LIMITS,
          enableTextSelection: true,
          enableHyperlinks: true,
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
          viewer.destroy();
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
          resourceLimits: OFFICE_RESOURCE_LIMITS,
          enableHyperlinks: true,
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
          viewer.destroy();
          return;
        }
        setTotalCount(viewer.sheetCount);
        setCurrentIndex(viewer.sheetIndex);
        setScale(viewer.getScale());
        setPartFailureCount(viewer.partFailures.length);
        setStatus("ready");
      }
    };

    mountViewer(format).catch((err: unknown) => {
      if (instance) {
        try {
          instance.destroy();
        } catch {
          // Best-effort cleanup on failed load.
        }
        if (viewerRef.current === instance) viewerRef.current = null;
        instance = null;
      }
      if (disposed) return;
      setErrorInfo(describeOfficeLoadError(err, format));
      setStatus("error");
    });

    return () => {
      disposed = true;
      if (instance) {
        try {
          instance.destroy();
        } catch {
          // Viewer may already have been destroyed on error.
        }
        if (viewerRef.current === instance) viewerRef.current = null;
        instance = null;
      }
      container.replaceChildren();
    };
  }, [format, sourceBlob, truncated, xlsxMode]);

  // Keep Cmd/Ctrl+F wired to this viewer's in-document find bar while open.
  useEffect(() => {
    if (!panelOpen || (format === "xlsx" && xlsxMode === "table")) return;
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
    format,
    xlsxMode,
    ownsFindShortcut,
    isSearchOpen,
    setEffectiveSearchOpen,
    effectiveSearchInputRef,
  ]);

  // Run or clear `@silurus/ooxml` find whenever the query or open state changes.
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!isSearchOpen) {
      setSearchQuery("");
      setMatchCount(0);
      setMatchIndex(0);
      try {
        viewer?.clearFind();
      } catch {
        // Ignore clear on unmounted viewer.
      }
      return;
    }
    if (!viewer || status !== "ready") return;
    const trimmed = searchQuery.trim();
    const gen = ++findGenRef.current;
    if (!trimmed) {
      viewer.clearFind();
      setMatchCount(0);
      setMatchIndex(0);
      return;
    }
    viewer
      .findText(trimmed)
      .then((matches) => {
        if (findGenRef.current !== gen) return;
        setMatchCount(matches.length);
        setMatchIndex(matches.length > 0 ? 1 : 0);
      })
      .catch(() => {
        if (findGenRef.current !== gen) return;
        setMatchCount(0);
        setMatchIndex(0);
      });
  }, [isSearchOpen, searchQuery, status]);

  const handleFindStep = useCallback(
    (direction: "next" | "prev") => {
      const viewer = viewerRef.current;
      if (!viewer || matchCount === 0) return;
      const op = direction === "next" ? viewer.findNext() : viewer.findPrev();
      void op.then(() => {
        setMatchIndex((prev) => {
          if (matchCount <= 0) return 0;
          if (direction === "next") return (prev % matchCount) + 1;
          return ((prev - 2 + matchCount) % matchCount) + 1;
        });
      });
    },
    [matchCount],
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
  const showTableMode = format === "xlsx" && xlsxMode === "table" && sourceBlob !== null;
  const scalePct = Math.round(scale * 100);

  return (
    <div
      data-testid="office-viewer"
      data-office-format={format ?? "unknown"}
      className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden bg-background"
    >
      {/* Compact control bar: format badge, page/slide/sheet indicator, zoom, find, table toggle */}
      {format && status !== "error" && (
        <div
          data-testid="office-toolbar"
          className="flex min-w-0 shrink-0 items-center justify-between gap-1.5 border-b border-border bg-card/80 px-2.5 py-1.5 text-xs"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="inline-flex shrink-0 items-center rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] font-medium text-muted-foreground">
              {officeFormatShortLabel(format)}
            </span>
            {isPaged && totalCount > 0 && (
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
            {format === "xlsx" && !showTableMode && totalCount > 0 && (
              <span
                data-testid="office-sheet-indicator"
                className="truncate text-xs text-muted-foreground tabular-nums"
              >
                {currentIndex + 1} / {totalCount}
              </span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-0.5">
            {!showTableMode && (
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
                <Button
                  type="button"
                  variant={isSearchOpen ? "default" : "ghost"}
                  size="icon-sm"
                  className="size-6"
                  aria-label="Find in document"
                  disabled={status !== "ready"}
                  onClick={() => {
                    const next = !isSearchOpen;
                    setEffectiveSearchOpen(next);
                    if (next) setTimeout(() => effectiveSearchInputRef.current?.focus(), 0);
                  }}
                >
                  <SearchIcon className="size-3.5" />
                </Button>
              </>
            )}
            {format === "xlsx" && sourceBlob && (
              <Button
                type="button"
                variant={showTableMode ? "default" : "ghost"}
                size="sm"
                className="h-6 gap-1 px-2 text-xs"
                aria-label={showTableMode ? "Switch to sheet view" : "Switch to table view"}
                onClick={() => setXlsxMode((m) => (m === "visual" ? "table" : "visual"))}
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

      {/* In-document find bar */}
      {isSearchOpen && !showTableMode && status !== "error" && (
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
              if (e.key === "Enter" && matchCount > 0) {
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
              ? matchCount > 0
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
            disabled={matchCount === 0}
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
            disabled={matchCount === 0}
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
      {showTableMode ? (
        <XlsxTableFallback sourceBlob={sourceBlob} path={path} onDownload={handleDownload} />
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
              <OfficeDegradedCard info={errorInfo} onDownload={handleDownload} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
