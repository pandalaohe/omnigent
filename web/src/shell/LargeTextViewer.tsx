// Fast read-only virtualized viewer for large text and log files.
//
// Paints the initial 32 KiB Range first screen immediately without loading
// Monaco or downloading the full file, then streams additional 256 KiB byte
// ranges on demand up to a strict 4 MiB retained-memory ceiling and supports
// O(1) tail jumps (`Range: bytes=(total-64KiB)-(total-1)`), find-in-loaded,
// line wrapping, and on-demand handoff to the full editor.

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  AlertTriangleIcon,
  ArrowDownToLineIcon,
  ArrowUpToLineIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  Loader2Icon,
  PencilLineIcon,
  RefreshCwIcon,
  SearchIcon,
  WrapTextIcon,
  XIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { fetchLargeTextByteRange } from "@/hooks/useFileContent";
import {
  codeFontFamilyForEditor,
  readCodeFont,
  subscribeCodeFont,
} from "@/lib/codeFontPreferences";
import { hasCommandModifier } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { cn } from "@/lib/utils";
import { formatBytes } from "./fileStatusUtils";
import {
  appendChunkLines,
  decodeRangeChunk,
  LARGE_TEXT_CHUNK_BYTES,
  LARGE_TEXT_EDIT_MAX_BYTES,
  LARGE_TEXT_MAX_RETAINED_BYTES,
  LARGE_TEXT_TAIL_BYTES,
  splitLinesForViewer,
  type LargeTextFirstScreen,
} from "./largeTextHelpers";

const DEFAULT_LINE_HEIGHT_PX = 20;
const VIRTUAL_OVERSCAN = 20;
const AUTO_LOAD_REMAINING_ROWS = 24;

export interface LargeTextViewerProps {
  path: string;
  source: LargeTextFirstScreen;
  /** Whether the viewer has edit permission on this session. */
  canEdit?: boolean;
  /** Soft-wrap long lines instead of scrolling horizontally. */
  wrapLines?: boolean;
  /** Optional wrap toggle for surfaces without an outer wrap button. */
  onToggleWrap?: () => void;
  /** Whether the viewer panel is active (gates Cmd+F). */
  panelOpen?: boolean;
  /** True when the file viewer owns the Cmd+F shortcut (vs chat). */
  ownsFindShortcut?: () => boolean;
  searchOpen?: boolean;
  setSearchOpen?: (open: boolean) => void;
  searchInputRef?: RefObject<HTMLInputElement | null>;
  /** Switches to the full editor (Monaco / CodeMirror) on demand. */
  onOpenInEditor: () => void;
  /** Re-probes the file from byte 0 when the on-disk ETag changed. */
  onReload: () => void | Promise<unknown>;
}

interface TailState {
  lines: string[];
  startByte: number;
  endByte: number;
}

function highlightMatches(line: string, query: string, isCurrent: boolean): ReactNode {
  if (!query) return line;
  const lowerLine = line.toLowerCase();
  const lowerQuery = query.toLowerCase();
  const parts: ReactNode[] = [];
  let cursor = 0;
  let matchIdx = lowerLine.indexOf(lowerQuery, cursor);
  while (matchIdx !== -1) {
    if (matchIdx > cursor) {
      parts.push(line.slice(cursor, matchIdx));
    }
    const end = matchIdx + query.length;
    parts.push(
      <mark
        key={matchIdx}
        className={cn(
          "rounded-xs px-0 text-inherit",
          isCurrent
            ? "bg-yellow-400/70 dark:bg-yellow-500/60"
            : "bg-yellow-300/40 dark:bg-yellow-500/30",
        )}
      >
        {line.slice(matchIdx, end)}
      </mark>,
    );
    cursor = end;
    matchIdx = lowerLine.indexOf(lowerQuery, cursor);
  }
  if (cursor < line.length) {
    parts.push(line.slice(cursor));
  }
  return parts.length > 0 ? parts : line;
}

export function LargeTextViewer({
  path,
  source,
  canEdit = true,
  wrapLines = false,
  onToggleWrap,
  panelOpen = true,
  ownsFindShortcut,
  searchOpen = false,
  setSearchOpen,
  searchInputRef,
  onOpenInEditor,
  onReload,
}: LargeTextViewerProps) {
  const editableInFull = canEdit && source.totalBytes <= LARGE_TEXT_EDIT_MAX_BYTES;
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const localSearchInputRef = useRef<HTMLInputElement | null>(null);
  const resolvedSearchInputRef = searchInputRef ?? localSearchInputRef;

  // Track the active code font preference so text matches Monaco/terminals.
  const [codeFont, setCodeFont] = useState(() => readCodeFont());
  useEffect(() => subscribeCodeFont(setCodeFont), []);
  const lineHeightPx = Math.max(DEFAULT_LINE_HEIGHT_PX, Math.round(codeFont.sizePx * 1.45));

  // Head mode state (progressive byte ranges starting from offset 0).
  const sourceKey = `${source.url}\0${source.etag}\0${source.totalBytes}\0${source.nextByteOffset}`;
  const [headLines, setHeadLines] = useState<string[]>(() =>
    splitLinesForViewer(source.initialText),
  );
  const headEndsWithNewlineRef = useRef(source.initialEndsWithNewline);
  const [loadedBytes, setLoadedBytes] = useState<number>(source.nextByteOffset);
  const [viewMode, setViewMode] = useState<"head" | "tail">("head");
  const [tailState, setTailState] = useState<TailState | null>(null);
  const [loadingChunk, setLoadingChunk] = useState(false);
  const [reloading, setReloading] = useState(false);
  const [chunkError, setChunkError] = useState<{
    message: string;
    operation: "head" | "tail";
  } | null>(null);
  const [fileStale, setFileStale] = useState(false);

  // Find-in-loaded state.
  const [searchQuery, setSearchQuery] = useState("");
  const [currentMatchIdx, setCurrentMatchIdx] = useState(0);

  // Refs to prevent concurrent chunk fetches and abort cleanly on file switch/unmount.
  const fetchAbortRef = useRef<AbortController | null>(null);
  const inFlightRef = useRef(false);
  const prevSourceKeyRef = useRef(sourceKey);

  // Reset viewer state when switching files or receiving a fresh revision.
  useEffect(() => {
    if (prevSourceKeyRef.current === sourceKey) return;
    prevSourceKeyRef.current = sourceKey;
    fetchAbortRef.current?.abort();
    fetchAbortRef.current = null;
    inFlightRef.current = false;
    setHeadLines(splitLinesForViewer(source.initialText));
    headEndsWithNewlineRef.current = source.initialEndsWithNewline;
    setLoadedBytes(source.nextByteOffset);
    setViewMode("head");
    setTailState(null);
    setLoadingChunk(false);
    setReloading(false);
    setChunkError(null);
    setFileStale(false);
    setCurrentMatchIdx(0);
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = 0;
      el.dispatchEvent(new Event("scroll"));
    }
  }, [sourceKey, source.initialText, source.initialEndsWithNewline, source.nextByteOffset]);

  useEffect(() => {
    return () => {
      fetchAbortRef.current?.abort();
      fetchAbortRef.current = null;
      inFlightRef.current = false;
    };
  }, []);

  // Reserve room for the 64 KiB Tail window so Head + Tail combined stay
  // strictly within `LARGE_TEXT_MAX_RETAINED_BYTES` (4 MiB per viewer).
  const headRetainedBudget = LARGE_TEXT_MAX_RETAINED_BYTES - LARGE_TEXT_TAIL_BYTES;
  const retainedLimit = Math.min(source.totalBytes, headRetainedBudget);
  const memoryCapped = loadedBytes >= headRetainedBudget && loadedBytes < source.totalBytes;
  const canLoadMoreHead = loadedBytes < retainedLimit;
  const hasMoreHead = loadedBytes < source.totalBytes;
  const activeLines = viewMode === "tail" && tailState ? tailState.lines : headLines;

  // Virtualizer scoped per file/mode so measured wrapped sizes never bleed.
  const virtualizer = useVirtualizer({
    count: activeLines.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => lineHeightPx,
    overscan: VIRTUAL_OVERSCAN,
    getItemKey: (index) => `${path}:${viewMode}:${index}`,
  });

  // Re-measure when wrap mode or font size changes.
  useEffect(() => {
    virtualizer.measure();
  }, [wrapLines, lineHeightPx, viewMode, virtualizer]);

  // Keep DOM scrollTop and virtualizer scrollOffset aligned across container
  // resizes and DOM reparenting (ResponsiveViewerSlot moving between desktop
  // rail and mobile overlay resets scrollTop to 0 without firing a scroll event).
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const syncScroll = () => {
      const expected = virtualizer.scrollOffset ?? 0;
      if (el.scrollTop === 0 && expected > 0) {
        const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
        if (maxScroll > 0) {
          el.scrollTop = Math.min(expected, maxScroll);
        }
      }
      if (Math.abs(el.scrollTop - expected) > 1) {
        el.dispatchEvent(new Event("scroll"));
      }
    };
    const ro = new ResizeObserver(syncScroll);
    ro.observe(el);
    return () => ro.disconnect();
  }, [virtualizer]);

  const loadMoreHead = useCallback(async () => {
    const remainingBudget = headRetainedBudget - loadedBytes;
    if (
      inFlightRef.current ||
      fileStale ||
      loadedBytes >= source.totalBytes ||
      remainingBudget <= 0
    ) {
      return;
    }
    inFlightRef.current = true;
    setLoadingChunk(true);
    setChunkError(null);
    const controller = new AbortController();
    fetchAbortRef.current = controller;
    try {
      const start = loadedBytes;
      const chunkBytes = Math.min(LARGE_TEXT_CHUNK_BYTES, remainingBudget);
      const end = Math.min(source.totalBytes - 1, start + chunkBytes - 1);
      const result = await fetchLargeTextByteRange(source.url, start, end, {
        etag: source.etag,
        expectedTotalBytes: source.totalBytes,
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.status === "stale") {
        setFileStale(true);
        return;
      }
      const isEof = result.end + 1 >= result.totalBytes;
      const decoded = decodeRangeChunk(result.bytes, {
        isStartOfFile: start === 0,
        isEof,
        trimIncompleteLastLine: !isEof,
      });
      const nextOffset = start + decoded.consumedBytes;
      if (decoded.text) {
        const prevEndedWithNewline = headEndsWithNewlineRef.current;
        headEndsWithNewlineRef.current = decoded.endsWithNewline;
        setHeadLines((prev) => appendChunkLines(prev, prevEndedWithNewline, decoded.text));
      }
      // Guard against non-progressing byte offset on pathological inputs.
      setLoadedBytes(nextOffset > start ? nextOffset : result.end + 1);
    } catch (error) {
      if (controller.signal.aborted) return;
      setChunkError({
        message: error instanceof Error ? error.message : String(error),
        operation: "head",
      });
    } finally {
      if (fetchAbortRef.current === controller) {
        fetchAbortRef.current = null;
      }
      inFlightRef.current = false;
      setLoadingChunk(false);
    }
  }, [fileStale, headRetainedBudget, loadedBytes, source.etag, source.totalBytes, source.url]);

  const jumpToTail = useCallback(async () => {
    if (viewMode === "tail") {
      setViewMode("head");
      const el = scrollRef.current;
      if (el) {
        el.scrollTop = 0;
        el.dispatchEvent(new Event("scroll"));
      }
      return;
    }
    if (tailState && !fileStale) {
      setViewMode("tail");
      requestAnimationFrame(() => {
        if (tailState.lines.length > 0) {
          virtualizer.scrollToIndex(tailState.lines.length - 1, { align: "end" });
        }
      });
      return;
    }
    if (inFlightRef.current || fileStale) return;
    inFlightRef.current = true;
    setLoadingChunk(true);
    setChunkError(null);
    const controller = new AbortController();
    fetchAbortRef.current = controller;
    try {
      const start = Math.max(0, source.totalBytes - LARGE_TEXT_TAIL_BYTES);
      const end = source.totalBytes - 1;
      const result = await fetchLargeTextByteRange(source.url, start, end, {
        etag: source.etag,
        expectedTotalBytes: source.totalBytes,
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.status === "stale") {
        setFileStale(true);
        return;
      }
      const decoded = decodeRangeChunk(result.bytes, {
        isStartOfFile: start === 0,
        isEof: true,
        skipIncompleteFirstLine: start > 0,
      });
      const lines = splitLinesForViewer(decoded.text);
      setTailState({
        lines,
        startByte: start + decoded.startSkipBytes,
        endByte: result.end + 1,
      });
      setViewMode("tail");
      requestAnimationFrame(() => {
        if (lines.length > 0) {
          virtualizer.scrollToIndex(lines.length - 1, { align: "end" });
        }
      });
    } catch (error) {
      if (controller.signal.aborted) return;
      setChunkError({
        message: error instanceof Error ? error.message : String(error),
        operation: "tail",
      });
    } finally {
      if (fetchAbortRef.current === controller) {
        fetchAbortRef.current = null;
      }
      inFlightRef.current = false;
      setLoadingChunk(false);
    }
  }, [fileStale, source.etag, source.totalBytes, source.url, tailState, viewMode, virtualizer]);

  const handleReload = useCallback(async () => {
    if (reloading) return;
    setReloading(true);
    try {
      await onReload();
    } finally {
      // Keep `fileStale` active until a replacement `source` updates `sourceKey`.
      setReloading(false);
    }
  }, [onReload, reloading]);

  // Progressive scroll: auto-load the next 256 KiB chunk only after the user
  // scrolls down near the bottom of the loaded head (never eagerly on initial
  // mount at scrollTop === 0), reading DOM scroll geometry directly so a single
  // jump to the bottom fires even before the virtualizer processes the event.
  const handleScroll = useCallback(() => {
    const scroller = scrollRef.current;
    if (
      !scroller ||
      scroller.scrollTop <= 0 ||
      viewMode !== "head" ||
      !canLoadMoreHead ||
      loadingChunk ||
      fileStale ||
      chunkError !== null
    ) {
      return;
    }
    const remainingPx = scroller.scrollHeight - (scroller.scrollTop + scroller.clientHeight);
    if (remainingPx <= AUTO_LOAD_REMAINING_ROWS * lineHeightPx) {
      void loadMoreHead();
    }
  }, [canLoadMoreHead, chunkError, fileStale, lineHeightPx, loadMoreHead, loadingChunk, viewMode]);

  const virtualItems = virtualizer.getVirtualItems();

  // Clear stale search query when closed externally (e.g. outer toolbar button),
  // and reset the match cursor whenever the query or head/tail window changes.
  useEffect(() => {
    if (!searchOpen) {
      setSearchQuery("");
      setCurrentMatchIdx(0);
    }
  }, [searchOpen]);

  useEffect(() => {
    setCurrentMatchIdx(0);
  }, [searchQuery, viewMode]);

  // Find-in-loaded line matches (case-insensitive).
  const trimmedQuery = searchQuery.trim();
  const matches = useMemo(() => {
    if (!trimmedQuery) return [];
    const lower = trimmedQuery.toLowerCase();
    const out: number[] = [];
    for (let i = 0; i < activeLines.length; i++) {
      if (activeLines[i].toLowerCase().includes(lower)) {
        out.push(i);
      }
    }
    return out;
  }, [activeLines, trimmedQuery]);

  const safeMatchIdx = matches.length > 0 ? currentMatchIdx % matches.length : 0;
  const activeMatchLine = matches.length > 0 ? matches[safeMatchIdx] : -1;

  useEffect(() => {
    if (activeMatchLine < 0) return;
    virtualizer.scrollToIndex(activeMatchLine, { align: "center" });
  }, [activeMatchLine, virtualizer]);

  // Cmd/Ctrl+F opens find-in-loaded; Escape closes it.
  useEffect(() => {
    if (!panelOpen || !setSearchOpen) return;
    const handler = (e: KeyboardEvent) => {
      if (
        hasCommandModifier(e) &&
        !e.altKey &&
        !e.shiftKey &&
        e.key === "f" &&
        !e.defaultPrevented
      ) {
        if (ownsFindShortcut && !ownsFindShortcut()) return;
        e.preventDefault();
        setSearchOpen(true);
        setTimeout(() => resolvedSearchInputRef.current?.focus(), 0);
      } else if (e.key === "Escape" && searchOpen) {
        e.preventDefault();
        setSearchOpen(false);
        setSearchQuery("");
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [panelOpen, searchOpen, setSearchOpen, ownsFindShortcut, resolvedSearchInputRef]);

  const gutterDigits = Math.max(4, String(activeLines.length).length);
  const gutterWidthCh = gutterDigits + 2;
  const loadedSummary =
    viewMode === "tail" && tailState
      ? `Tail ${formatBytes(tailState.endByte - tailState.startByte)} / ${formatBytes(source.totalBytes)}`
      : `${formatBytes(loadedBytes)} / ${formatBytes(source.totalBytes)}`;

  return (
    <div
      data-testid="large-text-viewer"
      data-view-mode={viewMode}
      className="flex h-full min-h-0 min-w-0 flex-1 flex-col bg-background"
    >
      {/* Compact status & action bar — wraps cleanly at 390px mobile width */}
      <div
        role="status"
        data-testid="large-text-status-bar"
        className="flex shrink-0 flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-b border-border bg-muted/40 px-3 py-1.5 text-xs text-muted-foreground"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 tabular-nums">
          <span className="inline-flex shrink-0 items-center rounded bg-muted px-1.5 py-0.5 font-medium text-foreground">
            Read-only
          </span>
          <span className="truncate">{loadedSummary}</span>
          <span className="shrink-0">
            {activeLines.length.toLocaleString()} {activeLines.length === 1 ? "line" : "lines"}
          </span>
          {loadingChunk && (
            <Loader2Icon
              aria-label="Loading more lines"
              className="size-3.5 shrink-0 animate-spin text-muted-foreground"
            />
          )}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          {viewMode === "head" && canLoadMoreHead && !fileStale && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-xs"
              disabled={loadingChunk}
              onClick={() => void loadMoreHead()}
            >
              Load more
            </Button>
          )}
          {onToggleWrap && (
            <Button
              type="button"
              variant={wrapLines ? "secondary" : "ghost"}
              size="sm"
              className="h-6 gap-1 px-2 text-xs"
              aria-pressed={wrapLines}
              onClick={onToggleWrap}
            >
              <WrapTextIcon className="size-3.5" />
              Wrap
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
            disabled={loadingChunk || (viewMode === "head" && fileStale)}
            onClick={() => void jumpToTail()}
          >
            {viewMode === "tail" ? (
              <>
                <ArrowUpToLineIcon className="size-3.5" />
                Top
              </>
            ) : (
              <>
                <ArrowDownToLineIcon className="size-3.5" />
                Tail
              </>
            )}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
            onClick={onOpenInEditor}
          >
            <PencilLineIcon className="size-3.5" />
            {editableInFull ? "Edit" : "Open in editor"}
          </Button>
        </div>
      </div>

      {/* Stale revision banner (triggered by If-Range or total-size mismatch) */}
      {fileStale && (
        <div
          role="alert"
          className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-warning/10 px-3 py-1.5 text-xs text-foreground"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <AlertTriangleIcon className="size-3.5 shrink-0 text-warning" />
            <span>File changed on disk.</span>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
            disabled={reloading}
            onClick={() => void handleReload()}
          >
            <RefreshCwIcon className={cn("size-3", reloading && "animate-spin")} />
            Reload
          </Button>
        </div>
      )}

      {/* Chunk fetch error banner */}
      {chunkError && !fileStale && (
        <div
          role="alert"
          className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-destructive/10 px-3 py-1.5 text-xs text-destructive"
        >
          <span className="min-w-0 truncate">Failed to load next range: {chunkError.message}</span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 px-2 text-xs"
            onClick={() => {
              const failedOp = chunkError.operation;
              setChunkError(null);
              void (failedOp === "tail" ? jumpToTail() : loadMoreHead());
            }}
          >
            Retry
          </Button>
        </div>
      )}

      {/* Find-in-loaded bar */}
      {searchOpen && (
        <div className="flex shrink-0 items-center gap-2 border-b border-border bg-card/90 px-3 py-1.5">
          <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
          <input
            ref={resolvedSearchInputRef}
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            onKeyDown={(e) => {
              if (isImeCompositionKeyEvent(e)) return;
              if (e.key === "Enter" && matches.length > 0) {
                e.preventDefault();
                setCurrentMatchIdx((i) =>
                  e.shiftKey ? (i - 1 + matches.length) % matches.length : (i + 1) % matches.length,
                );
              }
            }}
            placeholder="Find in loaded lines…"
            className="min-w-0 flex-1 bg-transparent text-sm outline-none"
          />
          <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
            {trimmedQuery
              ? matches.length > 0
                ? `${safeMatchIdx + 1} / ${matches.length}`
                : "No results"
              : ""}
          </span>
          <button
            type="button"
            aria-label="Previous match"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted disabled:opacity-40"
            disabled={matches.length === 0}
            onClick={() => setCurrentMatchIdx((i) => (i - 1 + matches.length) % matches.length)}
          >
            <ChevronUpIcon className="size-3.5" />
          </button>
          <button
            type="button"
            aria-label="Next match"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted disabled:opacity-40"
            disabled={matches.length === 0}
            onClick={() => setCurrentMatchIdx((i) => (i + 1) % matches.length)}
          >
            <ChevronDownIcon className="size-3.5" />
          </button>
          <button
            type="button"
            aria-label="Close search"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted"
            onClick={() => {
              setSearchOpen?.(false);
              setSearchQuery("");
            }}
          >
            <XIcon className="size-3.5" />
          </button>
        </div>
      )}

      {/* Virtualized line viewport */}
      <div
        ref={scrollRef}
        data-testid="large-text-scroller"
        onScroll={handleScroll}
        className="min-h-0 min-w-0 flex-1 overflow-auto bg-white dark:bg-[#0d1117]"
        style={{
          fontFamily: codeFontFamilyForEditor(codeFont.family),
          fontSize: `${codeFont.sizePx}px`,
          fontWeight: codeFont.weight,
          lineHeight: `${lineHeightPx}px`,
        }}
      >
        <div
          className={cn("relative", wrapLines ? "w-full" : "min-w-full w-max")}
          style={{
            height: `${virtualizer.getTotalSize()}px`,
          }}
        >
          {virtualItems.map((item) => {
            const line = activeLines[item.index] ?? "";
            const isCurrent = item.index === activeMatchLine;
            const lineLabel = viewMode === "tail" ? `+${item.index + 1}` : String(item.index + 1);
            return (
              <div
                key={item.key}
                data-index={item.index}
                data-large-text-line={item.index + 1}
                ref={wrapLines ? virtualizer.measureElement : undefined}
                className={cn(
                  "absolute left-0 top-0 flex w-full items-start",
                  isCurrent && "bg-yellow-200/40 dark:bg-yellow-700/30",
                )}
                style={{
                  transform: `translateY(${item.start}px)`,
                  minHeight: `${lineHeightPx}px`,
                }}
              >
                <span
                  aria-hidden
                  className="shrink-0 select-none border-r border-border/60 pr-2 text-right text-muted-foreground/60 tabular-nums"
                  style={{ width: `${gutterWidthCh}ch` }}
                >
                  {lineLabel}
                </span>
                <span
                  className={cn(
                    "min-w-0 flex-1 pl-3 pr-4",
                    wrapLines ? "whitespace-pre-wrap break-all" : "whitespace-pre",
                  )}
                >
                  {trimmedQuery ? highlightMatches(line, trimmedQuery, isCurrent) : line}
                </span>
              </div>
            );
          })}
        </div>

        {/* Footer cue when retained ceiling is hit or more prefix bytes exist */}
        {viewMode === "head" && hasMoreHead && !fileStale && (
          <div className="flex flex-wrap items-center justify-center gap-2 border-t border-border/60 px-3 py-2 text-xs text-muted-foreground">
            {memoryCapped ? (
              <span>
                Preview capped at {formatBytes(loadedBytes)} to keep memory bounded. Use Tail,{" "}
                {editableInFull ? "Edit" : "Open in editor"}, or Download for the rest.
              </span>
            ) : (
              <>
                <span>{formatBytes(source.totalBytes - loadedBytes)} more remaining.</span>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-6 px-2 text-xs"
                  disabled={loadingChunk}
                  onClick={() => void loadMoreHead()}
                >
                  Load next{" "}
                  {formatBytes(
                    Math.min(
                      LARGE_TEXT_CHUNK_BYTES,
                      headRetainedBudget - loadedBytes,
                      source.totalBytes - loadedBytes,
                    ),
                  )}
                </Button>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
