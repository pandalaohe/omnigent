// Shared save-and-send core for preview annotations (HTML, image and PDF):
// upload the crop, save the draft comment, and on "send" deliver this path's
// undelivered element drafts as one batch. Picks run one at a time per hook.

import { QueryClientContext } from "@tanstack/react-query";
import { useCallback, useContext, useEffect, useLayoutEffect, useRef } from "react";
import { showToast } from "@/components/ui/toast";
import { useOptionalCommentSender } from "@/hooks/CommentSenderContext";
import { commentsQueryKey, type Comment } from "@/hooks/useComments";
import { captureCommentInsertion } from "@/lib/commentDelivery";
import { uploadFile } from "@/lib/filesApi";
import { authenticatedFetch } from "@/lib/identity";
import {
  type ElementAnchorScreenshot,
  type ElementAnchorV1,
  elementAnchorRange,
  encodeElementAnchor,
  isElementAnchor,
} from "../annotationAnchor";

/** A crop waiting for upload; the bytes are re-checked before they leave. */
export interface AnnotationScreenshot {
  dataUrl: string;
  width: number;
  height: number;
}

export type AnnotationSubmitAction = "stack" | "send" | "insert";

export interface UseAnnotationSubmitArgs {
  sessionId: string;
  path: string;
  comments: Comment[];
  /** Called after a Stack save while the view still shows its session and path. */
  onStacked?: () => void;
}

export type SubmitAnnotation = (
  anchor: ElementAnchorV1,
  screenshot: AnnotationScreenshot | null,
  note: string,
  action: AnnotationSubmitAction,
) => void;

/** The note (comment body) cap; the owner composer may leave it empty. */
const MAX_NOTE_CHARS = 4000;

const JPEG_DATA_URL_PREFIX = "data:image/jpeg;base64,";
const PNG_DATA_URL_PREFIX = "data:image/png;base64,";

/** The data URL's declared image type, or null for anything else (T10). */
function screenshotMime(dataUrl: string): "image/jpeg" | "image/png" | null {
  if (dataUrl.startsWith(JPEG_DATA_URL_PREFIX)) return "image/jpeg";
  if (dataUrl.startsWith(PNG_DATA_URL_PREFIX)) return "image/png";
  return null;
}

/** JPEG starts FF D8 FF; PNG starts 89 50 4E 47. */
function hasImageMagic(bytes: Uint8Array, mime: "image/jpeg" | "image/png"): boolean {
  if (mime === "image/jpeg") return bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
  return bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47;
}

/**
 * Upload the frame's crop and map it to the anchor's screenshot field. Any
 * failure, including malformed bytes, drops the screenshot (design §2.4,
 * Pseudocode 2) so the annotation still saves; nothing page-derived is logged.
 */
async function uploadScreenshot(
  sessionId: string,
  screenshot: AnnotationScreenshot | null,
): Promise<ElementAnchorScreenshot | null> {
  if (!screenshot) return null;
  try {
    const mime = screenshotMime(screenshot.dataUrl);
    const comma = screenshot.dataUrl.indexOf(",");
    if (!mime || comma < 0) throw new Error("unsupported screenshot encoding");
    const binary = atob(screenshot.dataUrl.slice(comma + 1));
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    if (!hasImageMagic(bytes, mime)) throw new Error("screenshot bytes are not an image");
    const extension = mime === "image/jpeg" ? "jpg" : "png";
    const file = new File([bytes], `annotation-${Date.now()}.${extension}`, { type: mime });
    const uploaded = await uploadFile(sessionId, file);
    return {
      file_id: uploaded.id,
      filename: uploaded.filename,
      width: screenshot.width,
      height: screenshot.height,
    };
  } catch (error) {
    console.warn(
      "[omni-annotate] screenshot upload failed:",
      error instanceof Error ? error.message : error,
    );
    return null;
  }
}

/**
 * POST a comment to the captured session. `useAddComment`'s mutation function
 * is re-pointed on every render, so its returned mutation cannot be held for a
 * save that resolves after a session switch.
 */
async function postComment(
  sessionId: string,
  payload: {
    path: string;
    start_index: number;
    end_index: number;
    body: string;
    anchor_content?: string | null;
  },
): Promise<Comment> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/comments`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as Comment;
}

/** A row saved by this hook that the comments list has not shown yet. */
interface SavedRow {
  sessionId: string;
  path: string;
  start: number;
}

/**
 * This path's unsent element annotations in start order: the listed drafts
 * plus this hook's saves the list has not caught up to yet.
 */
function draftElementCommentIds(
  comments: Comment[],
  sessionId: string,
  path: string,
  savedRows: ReadonlyMap<string, SavedRow>,
): string[] {
  const entries = comments
    .filter((c) => c.path === path && c.status === "draft" && isElementAnchor(c.anchor_content))
    .map((c) => ({ id: c.id, start: c.start_index }));
  const shown = new Set(comments.map((c) => c.id));
  for (const [id, row] of savedRows) {
    if (row.sessionId === sessionId && row.path === path && !shown.has(id)) {
      entries.push({ id, start: row.start });
    }
  }
  entries.sort((a, b) => a.start - b.start);
  return entries.map((entry) => entry.id);
}

export function useAnnotationSubmit({
  sessionId,
  path,
  comments,
  onStacked,
}: UseAnnotationSubmitArgs): SubmitAnnotation {
  const sender = useOptionalCommentSender();
  // Optional so a standalone viewer (no comment list to refresh) still mounts.
  const queryClient = useContext(QueryClientContext);

  // Latest args for work that resolves after a render.
  const pathRef = useRef(path);
  pathRef.current = path;
  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const senderRef = useRef(sender);
  senderRef.current = sender;
  const onStackedRef = useRef(onStacked);
  onStackedRef.current = onStacked;
  // A remounted preview is a different view even on the same session and path;
  // layout cleanup clears this before the replacement view's effects run.
  const mountedRef = useRef(true);
  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Picks are processed one at a time so a burst of submissions cannot build
  // overlapping batches. `savedRows` keeps this hook's saves the list has not
  // shown yet; `deliveredIds` excludes per session the ids a successful send
  // already took. Chain and maps live for the hook's lifetime: switching
  // sessions must not let old queued work resend or run concurrently.
  const pickedChainRef = useRef<Promise<void>>(Promise.resolve());
  const savedRowsRef = useRef<Map<string, SavedRow>>(new Map());
  const deliveredIdsRef = useRef<Map<string, Set<string>>>(new Map());

  // A save this hook made is its memory only until the list has shown it; from
  // then on the current list decides, so a row deleted after listing cannot be
  // resurrected by the not-yet-listed fallback.
  useEffect(() => {
    if (savedRowsRef.current.size === 0) return;
    const shown = new Set(comments.map((c) => c.id));
    for (const id of savedRowsRef.current.keys()) {
      if (shown.has(id)) savedRowsRef.current.delete(id);
    }
  }, [comments]);

  return useCallback(
    (anchorIn, screenshot, note, action): void => {
      // Capture the submission's context before the first await: the upload and
      // the save resolve later, by which time the view may have moved on. The
      // save posts to the session the user picked in, even if the panel has
      // already switched away.
      const pickedSessionId = sessionIdRef.current;
      const pickedPath = pathRef.current;
      const pickedSender = senderRef.current;
      const insert =
        action === "insert" ? captureCommentInsertion(pickedSessionId, "cursor") : null;
      const body = note.trim().slice(0, MAX_NOTE_CHARS);
      const stillShown = () =>
        sessionIdRef.current === pickedSessionId && pathRef.current === pickedPath;

      const run = async (): Promise<void> => {
        const anchor: ElementAnchorV1 = {
          ...anchorIn,
          screenshot: await uploadScreenshot(pickedSessionId, screenshot),
        };
        let saved: Comment;
        try {
          saved = await postComment(pickedSessionId, {
            path: pickedPath,
            body,
            ...elementAnchorRange(anchor),
            anchor_content: encodeElementAnchor(anchor),
          });
        } catch {
          showToast("Couldn't save annotation");
          return;
        }
        void queryClient?.invalidateQueries({ queryKey: commentsQueryKey(pickedSessionId) });
        void queryClient?.invalidateQueries({
          queryKey: commentsQueryKey(pickedSessionId, pickedPath),
        });
        if (insert) {
          await insert(saved.id);
          return;
        }
        savedRowsRef.current.set(saved.id, {
          sessionId: pickedSessionId,
          path: pickedPath,
          start: saved.start_index,
        });
        if (action !== "send") {
          if (mountedRef.current && stillShown()) onStackedRef.current?.();
          return;
        }
        if (!stillShown()) {
          showToast("Return to this session before sending.");
          return;
        }
        if (!pickedSender) {
          showToast("No agent bound to this session yet.");
          return;
        }
        // Build the batch now, from the current list plus this hook's not-yet-
        // listed saves, so an earlier queued pick's row is included. Delivery
        // memory is per session and survives switches.
        const delivered = deliveredIdsRef.current.get(pickedSessionId);
        const ids = draftElementCommentIds(
          commentsRef.current,
          pickedSessionId,
          pickedPath,
          savedRowsRef.current,
        ).filter((id) => !delivered?.has(id));
        if (ids.length === 0) return;
        try {
          const result = await pickedSender.mutateAsync({ comment_ids: ids, respectQueue: true });
          if (result?.delivered !== false) {
            let sentIds = deliveredIdsRef.current.get(pickedSessionId);
            if (!sentIds) {
              sentIds = new Set();
              deliveredIdsRef.current.set(pickedSessionId, sentIds);
            }
            for (const id of ids) sentIds.add(id);
          }
        } catch (error) {
          showToast(error instanceof Error ? error.message : "Couldn't send annotations");
        }
      };

      // A failed pick must not stall the picks queued behind it.
      pickedChainRef.current = pickedChainRef.current.then(run, run);
    },
    [queryClient],
  );
}
