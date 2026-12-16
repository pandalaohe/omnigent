import type { QueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useMemo } from "react";
import { flushSync } from "react-dom";
import { showToast } from "@/components/ui/toast";
import type { CommentAttachment, SendCommentsPayload } from "@/hooks/useComments";
import { useStableCallback } from "@/hooks/useStableCallback";
import { authenticatedFetch } from "./identity";
import { createStoredChoicePreference } from "./storedChoicePreference";

export const commentDelivery = createStoredChoicePreference(
  "omnigent:comment-delivery",
  ["batch", "cursor"],
  "batch",
);

type Insert = (text: string, files: File[], ids: string[]) => boolean;

// Opening the comment box takes focus. Remember the last destination, not
// document.activeElement, and forget it when the question/session changes.
interface Target {
  insert: Insert;
  questionKey: string | null;
}

const focused = new Map<string, Target>();
const composers = new Map<string, Target>();

export function useCommentInput(
  sessionId: string | undefined | null,
  questionKey: string | null,
  insert: Insert,
) {
  const callback = useStableCallback(insert);
  // Different questions can reuse the same component and textarea node.
  const latest = useMemo(() => ({ insert: callback, questionKey }), [callback, questionKey]);
  useLayoutEffect(() => {
    if (!sessionId) return;
    if (latest.questionKey === null) composers.set(sessionId, latest);
    return () => {
      if (composers.get(sessionId) === latest) composers.delete(sessionId);
      if (focused.get(sessionId) === latest) focused.delete(sessionId);
    };
  }, [sessionId, latest]);
  return (active = true) => {
    if (!sessionId) return;
    if (active) focused.set(sessionId, latest);
    else if (focused.get(sessionId) === latest) focused.delete(sessionId);
  };
}

export async function markSentCommentsAddressed(
  sessionId: string,
  commentIds: string[],
): Promise<void> {
  const results = await Promise.allSettled(
    commentIds.map(async (commentId) => {
      const patch = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}/comments/${encodeURIComponent(commentId)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: "addressed" }),
        },
      );
      if (!patch.ok) throw new Error(`${patch.status} ${patch.statusText}`);
      forgetInsertedComment(sessionId, commentId);
    }),
  );
  const failure = results.find((result) => result.status === "rejected");
  if (failure) throw failure.reason;
}

// Keep the association through queueing, retries and session switches. The
// composer/queue owns the files; discarded drafts must not keep screenshots alive.
interface StagedComment {
  text: string;
  files: WeakRef<File>[];
}
const staged = new Map<string, Map<string, StagedComment>>();

export function forgetInsertedComment(sessionId: string, id: string) {
  const rows = staged.get(sessionId);
  rows?.delete(id);
  if (!rows?.size) staged.delete(sessionId);
}

/** Called on server acceptance, never on enqueue or draft clear. */
export async function addressInsertedComments(
  sessionId: string,
  text: string,
  files: File[],
  client: QueryClient | null,
) {
  const rows = staged.get(sessionId);
  if (!rows) return;
  const ids: string[] = [];
  for (const [id, entry] of rows) {
    if (!text.includes(entry.text)) continue;
    if (!entry.files.every((ref) => files.some((file) => ref.deref() === file))) continue;
    ids.push(id);
  }
  if (!ids.length) return;
  try {
    await markSentCommentsAddressed(sessionId, ids);
  } catch {
    showToast("Message sent, but some comments may still be open.");
  } finally {
    void client?.invalidateQueries({ queryKey: ["comments", sessionId] });
  }
}

export async function formatComments(
  sessionId: string,
  body: Omit<SendCommentsPayload, "respectQueue">,
) {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/comments/send`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // Format the message without marking: the comments become
      // addressed only once the agent actually received it.
      body: JSON.stringify({ ...body, mark_addressed: false }),
    },
  );
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const data = (await res.json()) as {
    formatted_message: string;
    sent_comment_ids: string[];
    attachments?: CommentAttachment[];
  };
  const attachments = data.attachments ?? [];
  // Fetch every stored screenshot before dispatching: a missing image
  // aborts the whole send, so numbering never drifts from what the agent
  // receives. Promise.all preserves the reply's image order in `files`.
  const files = await Promise.all(
    attachments.map(async (attachment, index) => {
      try {
        const fileRes = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files/${encodeURIComponent(attachment.file_id)}/content`,
        );
        if (!fileRes.ok) throw new Error(`${fileRes.status} ${fileRes.statusText}`);
        const blob = await fileRes.blob();
        return new File([blob], attachment.filename, {
          type: fileRes.headers.get("Content-Type") ?? "application/octet-stream",
        });
      } catch {
        throw new Error(`Couldn't attach screenshot ${index + 1}; nothing was sent`);
      }
    }),
  );
  return { data, attachments, files };
}

/** Capture before upload/save. A failed insert must never retry the save or send a message. */
export function captureCommentInsertion(sessionId: string, mode = commentDelivery.read()) {
  if (mode !== "cursor") return null;
  const target = () => focused.get(sessionId) ?? composers.get(sessionId);
  const intended = target();
  return async (id: string) => {
    if (intended && intended === target()) {
      try {
        const { data, files } = await formatComments(sessionId, { comment_ids: [id] });
        // A one-row response numbers its screenshot 1 on every call.
        // The receiving editor assigns the actual inline image token.
        const text = data.formatted_message
          .replace(/^Please address the following review comments\.\n\n/, "")
          .replace(
            /\nElement annotation 1 \(image 1\)\nUser comment:/,
            "\nElement annotation\nUser comment:",
          );
        // Each insertion needs the committed caret and files from the previous one.
        if (
          intended === target() &&
          data.sent_comment_ids.length === 1 &&
          data.sent_comment_ids[0] === id &&
          text.trim() &&
          flushSync(() => intended.insert(text, files, [id]))
        ) {
          if (intended.questionKey === null) {
            const rows = staged.get(sessionId) ?? new Map<string, StagedComment>();
            rows.set(id, { text, files: files.map((file) => new WeakRef(file)) });
            staged.set(sessionId, rows);
          }
          showToast("Inserted into draft");
          return;
        }
      } catch {
        // The comment has already been saved. Leave it open for recovery.
      }
    }
    showToast("Comment saved but not inserted. Find it in Comments.");
  };
}
