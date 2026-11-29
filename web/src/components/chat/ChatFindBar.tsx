// Floating find-in-conversation bar for the virtualized chat transcript.
//
// Searches loaded bubble data immediately (reaching off-screen virtualized rows)
// and queries the server's existing `/items/search` endpoint when older unloaded
// history exists. Highlights rendered occurrences with the CSS Custom Highlight
// API without mutating React-owned DOM nodes.

import { useEffect } from "react";
import { ChevronDownIcon, ChevronUpIcon, SearchIcon, XIcon } from "lucide-react";
import type { ReactElement, RefObject } from "react";
import { findTextRanges, highlightsSupported } from "@/shell/previewSearch";
import { formatThreadFindCount } from "./threadFind";

export const CHAT_FIND_HIGHLIGHT_ALL = "chat-find";
export const CHAT_FIND_HIGHLIGHT_CURRENT = "chat-find-current";
const ACTIVE_BUBBLE_ATTR = "data-chat-find-active";

export interface ChatFindBarProps {
  query: string;
  onQueryChange: (query: string) => void;
  activeIndex: number;
  total: number;
  loadingOlder?: boolean;
  hasMoreOlder?: boolean;
  olderError?: "search" | "load" | null;
  onRetryOlder?: () => void;
  inputRef: RefObject<HTMLInputElement | null>;
  onStep: (delta: 1 | -1) => void;
  onClose: () => void;
}

export function ChatFindBar({
  query,
  onQueryChange,
  activeIndex,
  total,
  loadingOlder = false,
  hasMoreOlder = false,
  olderError = null,
  onRetryOlder,
  inputRef,
  onStep,
  onClose,
}: ChatFindBarProps): ReactElement {
  const statusText = formatThreadFindCount({
    query,
    index: activeIndex,
    total,
    loadingOlder,
    hasMoreOlder,
    olderError,
  });
  const retryLabel =
    olderError === "load" ? "Retry loading older history" : "Retry older history search";

  return (
    <div
      role="search"
      data-testid="chat-find-bar"
      data-escape-owner=""
      className="pointer-events-auto flex w-80 max-w-[calc(100vw-2rem)] items-center gap-1.5 rounded-lg border border-border bg-card/95 px-2.5 py-1.5 shadow-md backdrop-blur max-md:mt-2 max-md:w-[calc(100vw-1.5rem)] max-md:max-w-sm"
    >
      <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      <input
        ref={inputRef}
        type="text"
        aria-label="Find in conversation"
        value={query}
        onChange={(event) => onQueryChange(event.target.value)}
        onKeyDown={(event) => {
          // IME composition keys confirm CJK text rather than stepping or closing find.
          if (event.nativeEvent.isComposing || event.keyCode === 229) return;
          if (event.key === "Enter") {
            event.preventDefault();
            onStep(event.shiftKey ? -1 : 1);
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            onStep(event.key === "ArrowUp" ? -1 : 1);
          } else if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            onClose();
          }
        }}
        placeholder="Find in conversation…"
        className="min-w-0 flex-1 bg-transparent text-sm outline-none"
      />
      <span
        role="status"
        aria-live="polite"
        data-testid="chat-find-count"
        className="shrink-0 whitespace-nowrap text-xs text-muted-foreground tabular-nums"
      >
        {statusText}
      </span>
      {olderError && onRetryOlder && (
        <button
          type="button"
          data-testid="chat-find-retry"
          aria-label={retryLabel}
          title={retryLabel}
          className="shrink-0 rounded px-1.5 py-0.5 text-xs font-medium text-foreground underline underline-offset-2 hover:bg-muted max-md:px-2 max-md:py-1"
          onClick={onRetryOlder}
        >
          Retry
        </button>
      )}
      <button
        type="button"
        aria-label="Previous match"
        title="Previous match (Shift+Enter)"
        className="rounded p-1 text-muted-foreground hover:bg-muted disabled:opacity-40 max-md:p-2"
        disabled={total === 0}
        onClick={() => onStep(-1)}
      >
        <ChevronUpIcon className="size-3.5 max-md:size-4" />
      </button>
      <button
        type="button"
        aria-label="Next match"
        title="Next match (Enter)"
        className="rounded p-1 text-muted-foreground hover:bg-muted disabled:opacity-40 max-md:p-2"
        disabled={total === 0}
        onClick={() => onStep(1)}
      >
        <ChevronDownIcon className="size-3.5 max-md:size-4" />
      </button>
      <button
        type="button"
        aria-label="Close find"
        title="Close find (Esc)"
        className="rounded p-1 text-muted-foreground hover:bg-muted max-md:p-2"
        onClick={onClose}
      >
        <XIcon className="size-3.5 max-md:size-4" />
      </button>
    </div>
  );
}

function clearActiveBubbleMarker(root: HTMLElement | null): void {
  if (!root) return;
  for (const el of root.querySelectorAll(`[${ACTIVE_BUBBLE_ATTR}]`)) {
    el.removeAttribute(ACTIVE_BUBBLE_ATTR);
  }
}

function clearChatFindHighlights(): void {
  if (!highlightsSupported()) return;
  CSS.highlights.delete(CHAT_FIND_HIGHLIGHT_ALL);
  CSS.highlights.delete(CHAT_FIND_HIGHLIGHT_CURRENT);
}

function findActiveBubbleElement(
  root: HTMLElement,
  bubbleKey: string | null,
  anchorId: string | null,
): HTMLElement | null {
  if (bubbleKey) {
    const byKey = root.querySelector<HTMLElement>(`[data-bubble-key="${CSS.escape(bubbleKey)}"]`);
    if (byKey) return byKey;
  }
  if (anchorId) {
    return root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(anchorId)}"]`);
  }
  return null;
}

function centerRangeInScroller(range: Range, scroller: HTMLElement): boolean {
  if (typeof range.getBoundingClientRect !== "function") return true;
  const rect = range.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return false;
  const box = scroller.getBoundingClientRect();
  if (box.height === 0) return false;
  const findBarRect = document
    .querySelector<HTMLElement>('[data-testid="chat-find-bar"]')
    ?.getBoundingClientRect();
  const topSafeEdge =
    findBarRect && findBarRect.height > 0
      ? Math.max(box.top + 24, findBarRect.bottom + 12)
      : box.top + Math.min(72, box.height * 0.2);
  const bottomMargin = Math.min(32, box.height * 0.15);
  if (rect.top < topSafeEdge || rect.bottom > box.bottom - bottomMargin) {
    const targetTop = scroller.scrollTop + (rect.top - box.top) - box.height / 2 + rect.height / 2;
    scroller.scrollTop = Math.max(0, targetTop);
  }
  return true;
}

/**
 * Paint all visible occurrences of `query` under `root` and promote the active
 * match's range. Repaints when the virtualizer mounts rows or folds expand, and
 * centers the active match inside the transcript scroller once geometry settles.
 */
export function useChatFindHighlight({
  query,
  activeBubbleKey,
  activeAnchorId,
  activeItemId = null,
  activeOccurrence,
  activeOccurrenceInItem = activeOccurrence,
  jumpNonce,
  root,
}: {
  query: string;
  activeBubbleKey: string | null;
  activeAnchorId: string | null;
  activeItemId?: string | null;
  activeOccurrence: number;
  activeOccurrenceInItem?: number;
  jumpNonce: number;
  root: HTMLElement | null;
}): void {
  useEffect(() => {
    const trimmed = query.trim();
    if (!root || !trimmed) {
      clearActiveBubbleMarker(root);
      clearChatFindHighlights();
      return;
    }

    let frame = 0;
    let centeredThisJump = false;
    let geometryRetries = 0;
    const maxGeometryRetries = 6;

    const paint = () => {
      frame = 0;
      clearActiveBubbleMarker(root);
      const bubbleEl = findActiveBubbleElement(root, activeBubbleKey, activeAnchorId);
      const allRanges = findTextRanges(root, trimmed);

      let currentRange: Range | null = null;
      if (bubbleEl) {
        const itemEl = activeItemId
          ? bubbleEl.querySelector<HTMLElement>(`[data-find-item-id="${CSS.escape(activeItemId)}"]`)
          : null;
        if (itemEl) {
          const itemRanges = findTextRanges(itemEl, trimmed);
          if (activeOccurrenceInItem >= 0 && activeOccurrenceInItem < itemRanges.length) {
            currentRange = itemRanges[activeOccurrenceInItem] ?? null;
          }
        } else {
          const bubbleRanges = findTextRanges(bubbleEl, trimmed);
          if (activeOccurrence >= 0 && activeOccurrence < bubbleRanges.length) {
            currentRange = bubbleRanges[activeOccurrence] ?? null;
          }
        }
        if (!highlightsSupported() || currentRange === null) {
          bubbleEl.setAttribute(ACTIVE_BUBBLE_ATTR, "");
        }
      }

      if (highlightsSupported()) {
        const rest = currentRange
          ? allRanges.filter(
              (range) =>
                range.startContainer !== currentRange!.startContainer ||
                range.startOffset !== currentRange!.startOffset ||
                range.endContainer !== currentRange!.endContainer ||
                range.endOffset !== currentRange!.endOffset,
            )
          : allRanges;
        CSS.highlights.set(CHAT_FIND_HIGHLIGHT_ALL, new Highlight(...rest));
        CSS.highlights.set(
          CHAT_FIND_HIGHLIGHT_CURRENT,
          new Highlight(...(currentRange ? [currentRange] : [])),
        );
      }

      if (!centeredThisJump && currentRange) {
        if (centerRangeInScroller(currentRange, root)) {
          centeredThisJump = true;
        } else if (geometryRetries < maxGeometryRetries) {
          geometryRetries += 1;
          if (!frame) frame = requestAnimationFrame(paint);
        }
      }
    };

    paint();
    const observer = new MutationObserver(() => {
      if (!frame) frame = requestAnimationFrame(paint);
    });
    observer.observe(root, { childList: true, subtree: true, characterData: true });

    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
      clearActiveBubbleMarker(root);
      clearChatFindHighlights();
    };
  }, [
    query,
    activeBubbleKey,
    activeAnchorId,
    activeItemId,
    activeOccurrence,
    activeOccurrenceInItem,
    jumpNonce,
    root,
  ]);
}
