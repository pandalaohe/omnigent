import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  CornerUpLeftIcon,
  MessageSquarePlusIcon,
  MessagesSquareIcon,
  PanelRightOpenIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { getEmbedRoot } from "@/lib/host";
import { useFileViewer, useFileViewerConversationId } from "@/shell/FileViewerContext";
import { useSelectionFileMatch, type SelectionFileMatch } from "@/hooks/useSelectionFileMatch";

export function SelectionPopup({
  containerRef,
  onReply,
  onAskInSideChat,
}: {
  containerRef: React.RefObject<HTMLElement | null>;
  onReply: (text: string) => void;
  // Present only when the session's harness supports side chat; renders the
  // "Ask in side chat" action beside Reply.
  onAskInSideChat?: (text: string) => void;
}) {
  const [popupPos, setPopupPos] = useState<{ x: number; y: number } | null>(null);
  // The lookup text trails the live selection by a debounce; `popupPos` keeps
  // following every event so the button tracks the pointer.
  const [settledText, setSettledText] = useState("");
  const [listOpen, setListOpen] = useState(false);
  const selectedTextRef = useRef<string>("");
  const openFile = useFileViewer();
  const conversationId = useFileViewerConversationId();
  const { matches, pending, truncated } = useSelectionFileMatch(
    conversationId,
    popupPos ? settledText : "",
  );

  const updatePopup = useCallback(() => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    const text = sel.toString().trim();
    if (!text) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    // Scope to the conversation container — ignore selections in the composer.
    const container = containerRef.current;
    if (!container) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }
    const anchor = sel.anchorNode;
    if (!anchor || !container.contains(anchor)) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    const range = sel.getRangeAt(0);
    const rect = range.getBoundingClientRect();
    // Position the button just above the selection, horizontally centered.
    setPopupPos({
      x: rect.left + rect.width / 2,
      y: rect.top,
    });
    selectedTextRef.current = text;
  }, [containerRef]);

  useEffect(() => {
    document.addEventListener("mouseup", updatePopup);
    document.addEventListener("selectionchange", updatePopup);
    return () => {
      document.removeEventListener("mouseup", updatePopup);
      document.removeEventListener("selectionchange", updatePopup);
    };
  }, [updatePopup]);

  // Restarting the timer on every position change waits out a drag (each
  // selectionchange moves the popup) before spending a lookup on the text.
  useEffect(() => {
    if (!popupPos) {
      setSettledText("");
      setListOpen(false);
      return;
    }
    setSettledText("");
    setListOpen(false);
    const timer = window.setTimeout(() => setSettledText(selectedTextRef.current), 150);
    return () => window.clearTimeout(timer);
  }, [popupPos]);

  if (!popupPos) return null;

  const clearSelection = () => {
    window.getSelection()?.removeAllRanges();
    setPopupPos(null);
    selectedTextRef.current = "";
    setSettledText("");
    setListOpen(false);
  };
  const openMatch = (match: SelectionFileMatch) => {
    if (openFile) {
      openFile(match.path, match.line ? { line: match.line } : undefined);
    }
    clearSelection();
  };
  const directOpen = matches.length === 1 && !truncated;
  const act = (handler: (text: string) => void) => {
    const text = selectedTextRef.current;
    if (!text) return;
    handler(text);
    clearSelection();
  };
  return (
    <SelectionPopupActions
      position={popupPos}
      onReply={() => act(onReply)}
      onAskInSideChat={onAskInSideChat ? () => act(onAskInSideChat) : undefined}
      openInPanel={
        openFile && !pending && matches.length > 0 ? (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className={FLOATING_BUTTON_CLASS}
            onMouseDown={keepSelection}
            onClick={() => {
              if (directOpen) openMatch(matches[0]);
              else setListOpen((open) => !open);
            }}
          >
            <PanelRightOpenIcon className="size-3.5" />
            Open in panel
          </Button>
        ) : undefined
      }
    >
      {listOpen ? (
        <div className="mt-1 flex flex-col overflow-hidden rounded-md border bg-popover shadow-md">
          {matches.map((match) => (
            <button
              key={match.path}
              type="button"
              title={match.path}
              className="max-w-96 truncate px-2 py-1 text-left font-mono text-xs hover:bg-accent"
              onMouseDown={keepSelection}
              onClick={() => openMatch(match)}
            >
              {match.path}
            </button>
          ))}
          {truncated ? (
            <div className="px-2 py-1 text-xs text-muted-foreground">Results may be incomplete</div>
          ) : null}
        </div>
      ) : null}
    </SelectionPopupActions>
  );
}

// Override shared-variant translucent hover — these buttons float over text.
const FLOATING_BUTTON_CLASS =
  "gap-1 shadow-md hover:bg-secondary hover:brightness-95 dark:hover:brightness-110";

// Prevent the mousedown from clearing the selection before it is read.
function keepSelection(event: React.MouseEvent) {
  event.preventDefault();
}

/**
 * The popup's buttons on their own, for a selection tracked elsewhere, such as text selected
 * inside a sandboxed gadget frame. `position` is the selection's top center in viewport
 * coordinates.
 */
export function SelectionPopupActions({
  position,
  onReply,
  onAskInSideChat,
  onAddComment,
  openInPanel,
  children,
}: {
  position: { x: number; y: number };
  onReply: () => void;
  onAskInSideChat?: () => void;
  /** Comments on the selection, like a file's Add comment. */
  onAddComment?: () => void;
  openInPanel?: React.ReactNode;
  children?: React.ReactNode;
}) {
  // Panel containment changes the fixed-position origin; use the viewport.
  return createPortal(
    <div
      style={{
        position: "fixed",
        // Translate left by 50% to center the buttons over the midpoint of the
        // selection, and up by 100% + 6px to sit just above the selection rect.
        left: position.x,
        top: position.y,
        transform: "translate(-50%, calc(-100% - 6px))",
        zIndex: 50,
      }}
    >
      <div className="flex items-center gap-1">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className={FLOATING_BUTTON_CLASS}
          onMouseDown={keepSelection}
          onClick={onReply}
        >
          <CornerUpLeftIcon className="size-3.5" />
          Reply ↵
        </Button>
        {onAskInSideChat ? (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className={FLOATING_BUTTON_CLASS}
            onMouseDown={keepSelection}
            onClick={onAskInSideChat}
          >
            <MessagesSquareIcon className="size-3.5" />
            Ask in side chat
          </Button>
        ) : null}
        {openInPanel ?? null}
        {onAddComment ? (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className={FLOATING_BUTTON_CLASS}
            onMouseDown={keepSelection}
            onClick={onAddComment}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
          </Button>
        ) : null}
      </div>
      {children ?? null}
    </div>,
    getEmbedRoot() ?? document.body,
  );
}
