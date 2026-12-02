import type { Comment } from "@/hooks/useComments";
import {
  formatViewingMarker,
  readEffectiveViewingTarget,
  type ViewingDismissal,
  type ViewingTarget,
} from "@/lib/activeViewingTarget";
import { composerPartsToText, type ComposerDraftPart } from "@/lib/composerContent";
import {
  SESSION_MENTION_HINT,
  expandMentionTokens,
  mergeTaggedDrafts,
  recallFileMentions,
  recallSessionMentions,
  stripTrailingSessionMentionHint,
  withSessionMentionHint,
  type InlineMention,
  type TaggedMentions,
} from "@/lib/composerMentions";
import { planComposerSend, restoreRecordDraft } from "@/lib/composerTokens";
import { formatLocalReviewComments } from "@/lib/localReviewComments";
import {
  appendReplyDraft,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
  type ReplyDraft,
  type StoredReplyDraft,
} from "@/lib/replyDraft";

/** What a composer send carries besides its text. */
export interface ComposerSendContext {
  /** Tagged files and sessions whose tokens are still in the draft. */
  mentions: readonly InlineMention[];
  /** Local review comments attached to the draft. */
  reviewComments: Comment[];
  /** Active open file snapshotted at send time as `[Viewing: <path>]`. */
  viewingTarget?: ViewingTarget | string | null;
}

/** Outgoing payload shape produced by composer send planning. */
export interface OutgoingMessagePayload {
  sendFiles: File[] | undefined;
  text: string;
  parts: ComposerDraftPart[] | undefined;
  replyDraft: StoredReplyDraft | undefined;
}

/**
 * Authored outgoing payload retained alongside a send that received a generated
 * `[Viewing: ...]` marker, so failed-send recovery and Edit-and-resend restore
 * exact user text, quotes and attachment offsets without parsing `[Viewing: ...]`.
 */
export interface ViewingBaseDraft {
  text: string;
  replyDraft?: StoredReplyDraft;
  composerParts?: ComposerDraftPart[];
  generatedMarker: string;
}

/** Editable draft pieces recovered from a sent, queued or failed message. */
export interface RecalledComposerDraft {
  text: string;
  replyDraft?: StoredReplyDraft;
  mentions: TaggedMentions;
}

/** Synchronous metadata handed from `ComposerImpl.submit()` into `ChatPage`'s `onSend`. */
export interface PendingViewingSubmission {
  base: OutgoingMessagePayload;
  tagsSessions: boolean;
  viewingEligible: boolean;
  dismissal: ViewingDismissal | null;
  claimed: boolean;
}

let activePendingViewingSubmission: PendingViewingSubmission | null = null;

/** Publish metadata for the synchronous `onSend` call initiated by `ComposerImpl.submit()`. */
export function beginPendingViewingSubmission(
  submission: Omit<PendingViewingSubmission, "claimed">,
): void {
  activePendingViewingSubmission = { ...submission, claimed: false };
}

/** Claim the synchronous composer submission inside `ChatPage`'s `onSend`, if present. */
export function claimPendingViewingSubmission(): PendingViewingSubmission | null {
  if (!activePendingViewingSubmission) return null;
  activePendingViewingSubmission.claimed = true;
  return activePendingViewingSubmission;
}

/** Clear the synchronous composer handoff and report whether `ChatPage` claimed it. */
export function finishPendingViewingSubmission(): { claimed: boolean } {
  const claimed = activePendingViewingSubmission?.claimed === true;
  activePendingViewingSubmission = null;
  return { claimed };
}

const SESSION_MARKER_CHECK_RE = /\[Session: "[^"\]]*" id=[A-Za-z0-9_:-]+ subagent=(?:yes|no)\]/;

function hasTaggedSessionHint(
  text: string,
  replyDraft: StoredReplyDraft | undefined,
  explicit?: boolean,
): boolean {
  if (explicit === false) return false;
  const tail = replyDraft ? replyDraft.text : text;
  if (stripTrailingSessionMentionHint(tail) === null) return false;
  if (explicit === true) return true;
  return SESSION_MARKER_CHECK_RE.test(text);
}

function spliceViewingMarkerBeforeHintInParts(
  parts: readonly ComposerDraftPart[],
  viewingMarker: string,
  expectedText: string,
): ComposerDraftPart[] {
  const lastIndex = parts.length - 1;
  const last = parts[lastIndex];
  if (last?.type === "text" && last.text.endsWith(SESSION_MENTION_HINT)) {
    const insertAt = last.text.length - SESSION_MENTION_HINT.length;
    const inserted = `${last.text.slice(0, insertAt)}${viewingMarker}\n\n${SESSION_MENTION_HINT}`;
    const candidate = [...parts.slice(0, lastIndex), { type: "text" as const, text: inserted }];
    if (composerPartsToText(candidate) === expectedText) {
      return candidate;
    }
  }
  const suffixStart = expectedText.indexOf(viewingMarker);
  return suffixStart >= 0
    ? [...parts, { type: "text", text: expectedText.slice(suffixStart) }]
    : [...parts];
}

/**
 * Append `[Viewing: <path>]` to an already-built base payload at send or delivery
 * time without re-expanding authored mention/attachment tokens. When the message
 * ends with the generated `@session` tool hint, `[Viewing: <path>]` goes before it.
 */
export function applyViewingMarkerToOutgoing(
  base: OutgoingMessagePayload,
  viewingTarget: ViewingTarget | string | null | undefined,
  options: { tagsSessions?: boolean } = {},
): { outgoing: OutgoingMessagePayload; viewingBaseDraft?: ViewingBaseDraft } {
  const viewingMarker = formatViewingMarker(viewingTarget);
  if (!viewingMarker) return { outgoing: base };

  const tagsSessions = hasTaggedSessionHint(base.text, base.replyDraft, options.tagsSessions);
  const currentDraft = restoreReplyDraft(base.text, base.replyDraft);
  const baseDraft = tagsSessions
    ? {
        ...currentDraft,
        text: stripTrailingSessionMentionHint(currentDraft.text) ?? currentDraft.text,
      }
    : currentDraft;

  const updatedDraft = appendReplyDraft(baseDraft, {
    quotes: [],
    text: withSessionMentionHint(viewingMarker, tagsSessions),
  });
  const text = serializeReplyDraft(updatedDraft);
  const replyDraft = snapshotReplyDraft(updatedDraft);

  let parts: ComposerDraftPart[] | undefined;
  if (base.parts) {
    if (tagsSessions) {
      parts = spliceViewingMarkerBeforeHintInParts(base.parts, viewingMarker, text);
    } else {
      const added = text.slice(base.text.length);
      parts = added ? [...base.parts, { type: "text", text: added }] : [...base.parts];
    }
  }

  return {
    outgoing: {
      sendFiles: base.sendFiles,
      text,
      parts,
      replyDraft,
    },
    viewingBaseDraft: {
      text: base.text,
      ...(base.replyDraft ? { replyDraft: base.replyDraft } : {}),
      ...(base.parts ? { composerParts: base.parts } : {}),
      generatedMarker: viewingMarker,
    },
  };
}

/**
 * Resolve and attach `[Viewing: <path>]` for a message at delivery time from live
 * viewing target, preference and one-shot dismissal state.
 */
export function prepareViewingDelivery(
  payload: {
    text: string;
    files?: readonly File[];
    composerParts?: readonly ComposerDraftPart[];
    replyDraft?: StoredReplyDraft;
    command?: "compact";
  },
  conversationId: string | null | undefined,
  options: {
    viewingEligible?: boolean;
    viewingTagsSessions?: boolean;
    suppressedKey?: string | null;
    ignoreComposerDismissal?: boolean;
  } = {},
): {
  text: string;
  composerParts?: ComposerDraftPart[];
  replyDraft?: StoredReplyDraft;
  viewingBaseDraft?: ViewingBaseDraft;
} {
  if (options.viewingEligible === false || payload.command === "compact") {
    return {
      text: payload.text,
      ...(payload.composerParts ? { composerParts: [...payload.composerParts] } : {}),
      ...(payload.replyDraft ? { replyDraft: payload.replyDraft } : {}),
    };
  }
  const target = readEffectiveViewingTarget(conversationId, {
    suppressedKey: options.suppressedKey,
    ignoreComposerDismissal: options.ignoreComposerDismissal,
  });
  const { outgoing, viewingBaseDraft } = applyViewingMarkerToOutgoing(
    {
      sendFiles: payload.files ? [...payload.files] : undefined,
      text: payload.text,
      parts: payload.composerParts ? [...payload.composerParts] : undefined,
      replyDraft: payload.replyDraft,
    },
    target,
    { tagsSessions: options.viewingTagsSessions },
  );
  return {
    text: outgoing.text,
    ...(outgoing.parts ? { composerParts: outgoing.parts } : {}),
    ...(outgoing.replyDraft ? { replyDraft: outgoing.replyDraft } : {}),
    ...(viewingBaseDraft ? { viewingBaseDraft } : {}),
  };
}

/**
 * Whether a send carries more than a bare command: a quote, an attachment, a
 * tag or a review comment makes slash-command text an ordinary message. A passive
 * viewing target never blocks slash commands or turns an empty draft sendable.
 */
export function carriesMessageContext(
  draft: ReplyDraft,
  files: readonly File[],
  { mentions, reviewComments }: ComposerSendContext,
): boolean {
  return (
    draft.quotes.length > 0 || files.length > 0 || mentions.length > 0 || reviewComments.length > 0
  );
}

/**
 * The message a composer sends: each tag token becomes its marker where it
 * sits, review comments and an optional `[Viewing: <path>]` marker follow the
 * authored text, and a tagged session adds one tool hint at the end.
 * *plainText* is the text sent when there are no quotes; with quotes, the
 * draft's own text and quote preambles are used.
 */
export function buildOutgoingMessage(
  draft: ReplyDraft,
  plainText: string,
  { mentions, reviewComments, viewingTarget }: ComposerSendContext,
  files: readonly File[],
): OutgoingMessagePayload {
  const hasAuthoredText = !!draft.text.trim() || draft.quotes.some((quote) => quote.before.trim());
  const reviewContext =
    reviewComments.length > 0
      ? formatLocalReviewComments(reviewComments, { includeInstruction: !hasAuthoredText })
      : "";
  const tagsSessions = mentions.some((mention) => mention.marker.startsWith("[Session: "));
  const prepareText = (text: string) => {
    if (!tagsSessions) return text;
    return reviewContext
      ? (stripTrailingSessionMentionHint(text) ?? text)
      : withSessionMentionHint(text, true);
  };
  const plan = planComposerSend(
    { ...draft, text: prepareText(draft.text) },
    files,
    "",
    prepareText(plainText),
    { transformText: (text) => expandMentionTokens(text, mentions) },
  );
  let base: OutgoingMessagePayload = plan;
  if (reviewContext) {
    // Generated review text cannot claim an authored attachment token.
    const outgoing = appendReplyDraft(restoreReplyDraft(plan.text, plan.replyDraft), {
      quotes: [],
      text: withSessionMentionHint(reviewContext, tagsSessions),
    });
    const text = serializeReplyDraft(outgoing);
    base = {
      ...plan,
      text,
      replyDraft: snapshotReplyDraft(outgoing),
      parts: plan.parts
        ? [...plan.parts, { type: "text", text: text.slice(plan.text.length) }]
        : undefined,
    };
  }
  return applyViewingMarkerToOutgoing(base, viewingTarget, { tagsSessions }).outgoing;
}

/**
 * Single shared recall/restore path across main chat and grid composers: keeps
 * authored text (including any authored `[Viewing: ...]` text), restores quotes
 * and inline attachment token positions, turns `@session` markers back into
 * tokens, and optionally turns relative `@file` markers back into tags.
 */
export function recallDraftRecord(
  record: {
    text: string;
    files?: readonly File[];
    composerParts?: readonly ComposerDraftPart[];
    replyDraft?: StoredReplyDraft;
  },
  options: { recallFileMentions?: boolean } = {},
): RecalledComposerDraft {
  const hasStructured = record.replyDraft !== undefined || (record.composerParts?.length ?? 0) > 0;
  const positioned = hasStructured ? restoreRecordDraft(record) : { quotes: [], text: record.text };
  const quoteBefores = positioned.quotes.map((quote) => quote.before);
  const sessions = recallSessionMentions(positioned.text, quoteBefores);
  const sessionTokens = sessions.sessions.map((session) => session.token!);
  let mentions: TaggedMentions = { files: [], sessions: sessions.sessions };
  let finalMain = sessions.main;
  let finalBefores = sessions.others;

  if (options.recallFileMentions) {
    // Share one tag list across main text and quotes so repeated paths keep a single token.
    const recalled = [sessions.main, ...sessions.others].map((segment) => {
      const recalledFiles = recallFileMentions(segment, sessionTokens);
      const merged = mergeTaggedDrafts(mentions, {
        text: recalledFiles.text,
        mentions: { files: recalledFiles.files, sessions: [] },
      });
      mentions = merged.mentions!;
      return merged.text;
    });
    finalMain = recalled[0]!;
    finalBefores = recalled.slice(1);
  }

  if (positioned.quotes.length === 0) {
    return { text: finalMain, mentions };
  }
  const replyDraft: StoredReplyDraft = {
    version: 1,
    quotes: positioned.quotes.map((quote, index) => ({
      ...quote,
      before: finalBefores[index]!,
    })),
    text: finalMain,
  };
  return {
    text: serializeReplyDraft(replyDraft),
    replyDraft,
    mentions,
  };
}
