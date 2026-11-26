// Pure data-level search, navigation, and reveal helpers for Find in chat.
//
// The transcript is virtualized so off-screen rows are not in the DOM. Searching
// the bubble data directly reaches every loaded message immediately, and older
// unloaded matches from `searchSessionItems` merge cleanly in front of them.

import { createContext, useState } from "react";
import { isTextBlock, type MessageContentBlock } from "@/lib/blocks";
import { readableSentText } from "@/lib/composerMentions";
import type { ConversationItem } from "@/lib/conversationItems";
import type { Bubble, RenderItem } from "@/lib/renderItems";
import { splitSessionMessageOrigin } from "@/lib/sessionMessageOrigin";
import { stripAutomationContext } from "@/lib/systemMessage";

export interface LoadedThreadFindMatch {
  readonly kind: "loaded";
  readonly key: string;
  readonly bubbleKey: string;
  readonly anchorId: string;
  readonly itemId: string | null;
  readonly occurrenceInBubble: number;
}

export interface UnloadedThreadFindMatch {
  readonly kind: "unloaded";
  readonly key: string;
  readonly itemId: string;
  readonly responseId: string | null;
}

export type ThreadFindMatch = LoadedThreadFindMatch | UnloadedThreadFindMatch;

/** Active match revealed inside a collapsed fold or long user bubble. */
export interface ChatFindReveal {
  readonly bubbleKey: string;
  readonly itemId: string | null;
  readonly query: string;
}

export const ChatFindRevealContext = createContext<ChatFindReveal | null>(null);

/**
 * Lowercase without changing UTF-16 code unit length, matching `previewSearch.ts`
 * so match counting stays aligned with DOM Range highlighting.
 */
function lowerPreservingLength(s: string): string {
  let out = "";
  for (const ch of s) {
    const lower = ch.toLowerCase();
    out += lower.length === ch.length ? lower : ch;
  }
  return out;
}

/** Stable bubble key matching `chatBubbleParts.bubbleKey`. */
export function threadBubbleKey(bubble: Bubble): string {
  if (bubble.kind === "user") return `user:${bubble.stableKey ?? bubble.itemId}`;
  if (bubble.kind === "compaction_loading") return `compaction_loading:${bubble.itemId}`;
  if (bubble.kind === "compaction") return `compaction:${bubble.itemId}`;
  if (bubble.kind === "handover_note") return `handover_note:${bubble.itemId}`;
  if (bubble.kind === "rotation_notice") return `rotation_notice:${bubble.itemId}`;
  if (bubble.kind === "routing_decision") return `routing_decision:${bubble.itemId}`;
  if (bubble.kind === "subagent_activity") return `subagent_activity:${bubble.itemId}`;
  return `assistant:${bubble.stableId}`;
}

/** Message anchor id used by `scrollToItem` / `data-message-id`. */
export function threadBubbleAnchorId(bubble: Bubble): string {
  if (bubble.kind === "assistant") return bubble.responseId;
  return bubble.itemId;
}

function extractSearchableUserText(content: MessageContentBlock[]): string {
  const raw = content
    .filter(isTextBlock)
    .map((block) => block.text)
    .join("");
  const stripped = stripAutomationContext(raw);
  const body = splitSessionMessageOrigin(stripped)?.body ?? stripped;
  return readableSentText(body).trimEnd();
}

function searchableRenderItemText(item: RenderItem): string {
  switch (item.kind) {
    case "text":
      return item.text;
    case "error":
      return [item.title, item.message, item.cause, item.remediation].filter(Boolean).join("\n");
    case "policy_denied":
      return item.reason;
    case "slash_command":
      return [`/${item.name}`, item.arguments, item.output].filter(Boolean).join("\n");
    case "terminal_command":
      return [item.input, item.stdout, item.stderr].filter(Boolean).join("\n");
    case "elicitation":
      return item.message;
    default:
      return "";
  }
}

export interface SearchableBubbleSegment {
  readonly itemId: string | null;
  readonly text: string;
}

/** Extract searchable text segments from a bubble in render order. */
export function collectBubbleSearchSegments(bubble: Bubble): SearchableBubbleSegment[] {
  switch (bubble.kind) {
    case "user": {
      const text = bubble.shellCommand ?? extractSearchableUserText(bubble.content);
      return text ? [{ itemId: bubble.itemId, text }] : [];
    }
    case "assistant": {
      const segments: SearchableBubbleSegment[] = [];
      for (const item of bubble.items) {
        const text = searchableRenderItemText(item);
        if (text) segments.push({ itemId: item.itemId, text });
      }
      return segments;
    }
    case "handover_note":
      return bubble.text ? [{ itemId: bubble.itemId, text: bubble.text }] : [];
    case "rotation_notice":
      return bubble.message ? [{ itemId: bubble.itemId, text: bubble.message }] : [];
    case "routing_decision": {
      const text = [bubble.model, bubble.rationale].filter(Boolean).join(" ");
      return text ? [{ itemId: bubble.itemId, text }] : [];
    }
    default:
      return [];
  }
}

/**
 * Find every case-insensitive, non-overlapping occurrence of `query` across all
 * loaded bubbles (mounted or virtualized off-screen), in chronological order.
 */
export function findLoadedThreadMatches(
  bubbles: readonly Bubble[],
  query: string,
): LoadedThreadFindMatch[] {
  const needle = lowerPreservingLength(query.trim());
  if (!needle) return [];

  const matches: LoadedThreadFindMatch[] = [];
  for (const bubble of bubbles) {
    const bKey = threadBubbleKey(bubble);
    const anchorId = threadBubbleAnchorId(bubble);
    let occurrenceInBubble = 0;
    for (const segment of collectBubbleSearchSegments(bubble)) {
      const haystack = lowerPreservingLength(segment.text);
      let idx = haystack.indexOf(needle);
      while (idx !== -1) {
        matches.push({
          kind: "loaded",
          key: `${bKey}:${occurrenceInBubble}`,
          bubbleKey: bKey,
          anchorId,
          itemId: segment.itemId,
          occurrenceInBubble,
        });
        occurrenceInBubble += 1;
        idx = haystack.indexOf(needle, idx + needle.length);
      }
    }
  }
  return matches;
}

/** Collect every persisted item id already present in the loaded bubbles. */
export function collectLoadedItemIds(bubbles: readonly Bubble[]): Set<string> {
  const ids = new Set<string>();
  for (const bubble of bubbles) {
    if (bubble.kind === "assistant") {
      for (const item of bubble.items) {
        if (item.itemId) ids.add(item.itemId);
      }
    } else {
      ids.add(bubble.itemId);
    }
  }
  return ids;
}

/**
 * Prepend older unloaded server matches ahead of loaded matches, skipping any
 * item already present in the loaded transcript or compaction-only markers.
 */
export function mergeUnloadedServerMatches(
  bubbles: readonly Bubble[],
  loadedMatches: readonly LoadedThreadFindMatch[],
  serverItems: readonly ConversationItem[],
): ThreadFindMatch[] {
  if (serverItems.length === 0) return [...loadedMatches];
  const loadedIds = collectLoadedItemIds(bubbles);
  const seen = new Set<string>();
  const unloaded: UnloadedThreadFindMatch[] = [];
  for (const item of serverItems) {
    if (item.type === "compaction") continue;
    if (loadedIds.has(item.id) || seen.has(item.id)) continue;
    seen.add(item.id);
    unloaded.push({
      kind: "unloaded",
      key: `unloaded:${item.id}`,
      itemId: item.id,
      responseId: item.response_id ?? null,
    });
  }
  return [...unloaded, ...loadedMatches];
}

export function clampThreadFindIndex(index: number, total: number): number {
  if (total <= 0 || !Number.isFinite(index) || index < 0) return 0;
  return Math.min(Math.trunc(index), total - 1);
}

/** Wrap-around step through match indices (Enter = +1, Shift+Enter = -1). */
export function stepThreadFindIndex(index: number, total: number, delta: number): number {
  if (total <= 0) return 0;
  const clamped = clampThreadFindIndex(index, total);
  return (((clamped + delta) % total) + total) % total;
}

/** Format the live match counter as "n of m" (with "+" while older pages remain). */
export function formatThreadFindCount({
  query,
  index,
  total,
  loadingOlder = false,
  hasMoreOlder = false,
}: {
  query: string;
  index: number;
  total: number;
  loadingOlder?: boolean;
  hasMoreOlder?: boolean;
}): string {
  if (!query.trim()) return "";
  if (total > 0) {
    const suffix = loadingOlder || hasMoreOlder ? "+" : "";
    return `${clampThreadFindIndex(index, total) + 1} of ${total}${suffix}`;
  }
  if (loadingOlder) return "Searching…";
  return "No results";
}

/**
 * Temporarily open a collapsible container while find reveals a match inside it.
 * A manual user toggle during reveal wins and persists; containers find opened
 * close again once find moves away or closes.
 */
export function useRevealedOpen(
  revealed: boolean,
  open: boolean,
  onOpenChange: (open: boolean) => void,
): [boolean, (open: boolean) => void] {
  const [override, setOverride] = useState<{ value: boolean } | null>(null);
  const [wasRevealed, setWasRevealed] = useState(revealed);
  if (revealed !== wasRevealed) {
    setWasRevealed(revealed);
    setOverride(null);
  }
  const shown = revealed ? (override ?? { value: true }).value : open;
  const change = (next: boolean) => {
    if (revealed) setOverride({ value: next });
    onOpenChange(next);
  };
  return [shown, change];
}
