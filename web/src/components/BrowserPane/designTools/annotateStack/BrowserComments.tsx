// The comments list for a Browser tab's page: the file preview's CommentsPanel, fed with
// the session's comments kept under the page's address, beside the native page.
import { QueryClientContext } from "@tanstack/react-query";
import { MessageSquareIcon } from "lucide-react";
import { type ReactNode, type RefObject, useContext, useEffect, useMemo, useState } from "react";
import { CommentSenderProvider, useOptionalCommentSender } from "@/hooks/CommentSenderContext";
import { useComments, useDeleteComment, useUpdateComment } from "@/hooks/useComments";
import { isFileComment } from "@/lib/localReviewComments";
import { cn } from "@/lib/utils";
import { CommentsPanel } from "@/shell/CommentsPanel";
import { useChatStore } from "@/store/chatStore";

/** The agent sender for a session's comments, bound as a file preview binds it. */
export function BrowserCommentSender({
  sessionId,
  children,
}: {
  sessionId: string;
  children: ReactNode;
}) {
  const agentId = useChatStore((s) => s.boundAgentId);
  // The sender needs the app's query client; a pane rendered without one sends nothing.
  const hasQueryClient = useContext(QueryClientContext) !== undefined;
  return (
    <CommentSenderProvider sessionId={sessionId} agentId={hasQueryClient ? agentId : null}>
      {children}
    </CommentSenderProvider>
  );
}

export interface BrowserCommentsToggleProps {
  sessionId: string;
  /** The page's comment path (browserCommentPath); "" hides the toggle. */
  path: string;
  open: boolean;
  disabled?: boolean;
  onToggle: () => void;
}

/** The toolbar's Comments button, with the page's unsent count. */
export function BrowserCommentsToggle({
  sessionId,
  path,
  open,
  disabled = false,
  onToggle,
}: BrowserCommentsToggleProps) {
  const { data } = useComments(path ? sessionId : undefined, path || undefined);
  const drafts = (data ?? []).filter((c) => c.path === path && c.status === "draft").length;
  if (!path) return null;
  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={disabled}
      aria-pressed={open}
      aria-label={drafts > 0 ? `Comments (${drafts})` : "Comments"}
      title={open ? "Hide this page's comments" : "Show this page's comments"}
      className={cn(
        "relative flex h-6 min-w-6 items-center justify-center gap-0.5 rounded px-1 text-foreground hover:bg-muted disabled:pointer-events-none disabled:opacity-40",
        open && "bg-primary/15 text-primary hover:bg-primary/20",
      )}
    >
      <MessageSquareIcon className="size-4" />
      {drafts > 0 && <span className="text-[10px] tabular-nums">{drafts}</span>}
    </button>
  );
}

/** Below this pane width the comments go under the page instead of beside it. */
const STACK_BELOW_PX = 560;
/** What the page keeps beside the comments (the shared panel's own viewer minimum). */
const PAGE_MIN_PX = 240;

/**
 * Whether the comments should stack under the page: the desktop app keeps its wide layout at
 * every window width, so the pane's own width decides.
 */
export function useStackedComments(row: RefObject<HTMLElement | null>, active: boolean): boolean {
  const [stacked, setStacked] = useState(false);
  useEffect(() => {
    const target = active ? row.current : null;
    if (!target) return;
    const check = () => setStacked(target.getBoundingClientRect().width < STACK_BELOW_PX);
    check();
    const observer = new ResizeObserver(check);
    observer.observe(target);
    return () => observer.disconnect();
  }, [row, active]);
  return stacked;
}

export interface BrowserCommentsPanelProps {
  sessionId: string;
  path: string;
  /** Under the page (narrow pane) rather than beside it. */
  stacked: boolean;
}

/** This page's comments; Address All sends the session's unsent drafts, as in a file. */
export function BrowserCommentsPanel({ sessionId, path, stacked }: BrowserCommentsPanelProps) {
  const pageQuery = useComments(sessionId, path);
  const sessionQuery = useComments(sessionId);
  const updateComment = useUpdateComment(sessionId);
  const deleteComment = useDeleteComment(sessionId);
  const sender = useOptionalCommentSender();

  const { open, addressed } = useMemo(() => {
    const rows = (pageQuery.data ?? []).filter((c) => c.path === path && isFileComment(c));
    return {
      open: rows.filter((c) => c.status !== "addressed"),
      addressed: rows.filter((c) => c.status === "addressed"),
    };
  }, [pageQuery.data, path]);

  // Until both lists load, a send would silently skip the unloaded list's drafts.
  const { ids, fileCount } = useMemo(() => {
    if (!pageQuery.data || !sessionQuery.data) return { ids: [], fileCount: 0 };
    const all = new Set(open.filter((c) => c.status === "draft").map((c) => c.id));
    const paths = new Set(all.size > 0 ? [path] : []);
    for (const c of sessionQuery.data) {
      if (isFileComment(c) && c.status === "draft" && c.path !== path) {
        all.add(c.id);
        paths.add(c.path);
      }
    }
    return { ids: [...all], fileCount: paths.size };
  }, [open, pageQuery.data, sessionQuery.data, path]);

  // The shared panel keeps a width chosen in a wider view; here it never takes the page's room.
  return (
    <div
      data-testid="browser-comments"
      data-stacked={stacked ? "true" : undefined}
      className={cn(
        "flex min-h-0 min-w-0 [&>*]:max-w-full",
        stacked ? "h-64 w-full shrink-0 [&>*]:!w-full [&>*]:border-l-0 [&>*]:border-t" : "shrink-0",
      )}
      style={stacked ? undefined : { maxWidth: `calc(100% - ${PAGE_MIN_PX}px)` }}
    >
      <CommentsPanel
        comments={open}
        addressedComments={addressed}
        activeSelection={null}
        conversationId={sessionId}
        commentPath={path}
        onAddComment={() => undefined}
        canAddress={sender !== null}
        addressCount={ids.length}
        addressFileCount={fileCount}
        onAddressAll={() => {
          if (!sender || ids.length === 0) return;
          sender.mutate({ comment_ids: ids });
        }}
        onEditComment={(id, body) => updateComment.mutate({ commentId: id, body })}
        onDeleteComment={(id) => deleteComment.mutate(id)}
        addressPending={sender?.isPending ?? false}
      />
    </div>
  );
}
