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
  readonly occurrenceInItem: number;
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

const FENCE_RE = /^\s*(`{3,}|~{3,})/;
const TABLE_SEP_RE = /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/;
const HR_RE = /^\s*(?:[-*_]\s*){3,}$/;

const HTML_ENTITIES: Record<string, string> = {
  "&amp;": "&",
  "&lt;": "<",
  "&gt;": ">",
  "&quot;": '"',
  "&#39;": "'",
  "&apos;": "'",
  "&nbsp;": " ",
};

function decodeHtmlEntities(text: string): string {
  return text.replace(/&(amp|lt|gt|quot|#39|apos|nbsp);/gi, (match) => {
    return HTML_ENTITIES[match.toLowerCase()] ?? match;
  });
}

function stripInlineMarkdownSegment(text: string): string {
  // Unwrap images/links, paired emphasis/strikethrough, HTML entities, and
  // backslash escapes without touching snake_case identifiers or spaced operators.
  let out = text
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/<br\s*\/?>/gi, "\n");
  out = out
    .replace(/(\*\*\*|___)(?=\S)(.+?)(?<=\S)\1/g, "$2")
    .replace(/\*\*(?=\S)(.+?)(?<=\S)\*\*/g, "$1")
    .replace(/(^|[^\w])__(?=\S)(.+?)(?<=\S)__(?=$|[^\w])/g, "$1$2")
    .replace(/~~(?=\S)(.+?)(?<=\S)~~/g, "$1")
    .replace(/\*(?=\S)([^*]+?)(?<=\S)\*/g, "$1")
    .replace(/(^|[^\w])_(?=\S)([^_]+?)(?<=\S)_(?=$|[^\w])/g, "$1$2");
  return decodeHtmlEntities(out.replace(/\\([\\`*_{}[\]()#+\-.!~|])/g, "$1"));
}

function stripInlineMarkdown(line: string): string {
  // Mask inline code spans with placeholders before unwrapping outer emphasis
  // (e.g. `**\`needle\`**` -> `needle`) while preserving code text verbatim.
  const codeSpans: string[] = [];
  let masked = "";
  let i = 0;
  let plainStart = 0;
  while (i < line.length) {
    if (line[i] === "`") {
      let ticks = 1;
      while (i + ticks < line.length && line[i + ticks] === "`") ticks += 1;
      const delim = "`".repeat(ticks);
      const close = line.indexOf(delim, i + ticks);
      if (close !== -1) {
        masked += line.slice(plainStart, i);
        let code = line.slice(i + ticks, close);
        if (code.length >= 2 && code.startsWith(" ") && code.endsWith(" ") && /[^ ]/.test(code)) {
          code = code.slice(1, -1);
        }
        const token = `\uE000${codeSpans.length}\uE001`;
        codeSpans.push(code);
        masked += token;
        i = close + ticks;
        plainStart = i;
        continue;
      }
      i += ticks;
      continue;
    }
    i += 1;
  }
  masked += line.slice(plainStart);
  const stripped = stripInlineMarkdownSegment(masked);
  if (codeSpans.length === 0) return stripped;
  return stripped.replace(/\uE000(\d+)\uE001/g, (_, idx: string) => codeSpans[Number(idx)] ?? "");
}

/**
 * Convert Markdown source to the visible plain text rendered in a bubble so
 * off-screen data search stays aligned with DOM `findTextRanges`.
 */
export function markdownToSearchableText(markdown: string): string {
  const lines = markdown.split(/\r?\n/);
  const out: string[] = [];
  let fenceChar: string | null = null;
  let fenceLen = 0;

  for (const rawLine of lines) {
    const fenceMatch = FENCE_RE.exec(rawLine);
    if (fenceChar !== null) {
      if (
        fenceMatch &&
        fenceMatch[1]![0] === fenceChar &&
        fenceMatch[1]!.length >= fenceLen &&
        rawLine.slice(fenceMatch[0].length).trim() === ""
      ) {
        fenceChar = null;
        fenceLen = 0;
      } else {
        out.push(rawLine);
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1]![0]!;
      fenceLen = fenceMatch[1]!.length;
      continue;
    }
    if (HR_RE.test(rawLine) || TABLE_SEP_RE.test(rawLine)) {
      out.push("");
      continue;
    }
    let line = rawLine.replace(/^(?:\s*>\s?)+/, "");
    line = line.replace(/^\s*#{1,6}\s+(.*?)\s*#*$/, "$1");
    line = line.replace(/^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?/, "");
    if (/^\s*\|.*\|\s*$/.test(line)) {
      const cells = line
        .trim()
        .replace(/^\||\|$/g, "")
        .split("|")
        .map((cell) => stripInlineMarkdown(cell.trim()));
      out.push(cells.join("\n"));
      continue;
    }
    out.push(stripInlineMarkdown(line));
  }
  return out.join("\n");
}

/** Stable React key per bubble, shared by `chatBubbleParts` and find indexing. */
export function bubbleKey(bubble: Bubble): string {
  const origin = historyOrigin.get(bubble);
  return origin ? `${origin}:${localBubbleKey(bubble)}` : localBubbleKey(bubble);
}

// Historical rows can have the same item and response ids as the live segment.
export const historyOrigin = new WeakMap<Bubble, string>();

function localBubbleKey(bubble: Bubble): string {
  // Prefer stableKey (the optimistic temp id) for promoted user bubbles
  // so the key holds steady across the optimistic→committed swap on
  // `session.input.consumed` — a changing key remounts the node (flink).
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
  return markdownToSearchableText(readableSentText(body).trimEnd());
}

function searchableRenderItemText(item: RenderItem): string {
  switch (item.kind) {
    case "text":
      return markdownToSearchableText(item.text);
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
    const bKey = bubbleKey(bubble);
    const anchorId = threadBubbleAnchorId(bubble);
    let occurrenceInBubble = 0;
    for (const segment of collectBubbleSearchSegments(bubble)) {
      const haystack = lowerPreservingLength(segment.text);
      let occurrenceInItem = 0;
      let idx = haystack.indexOf(needle);
      while (idx !== -1) {
        matches.push({
          kind: "loaded",
          key: `${bKey}:${occurrenceInBubble}`,
          bubbleKey: bKey,
          anchorId,
          itemId: segment.itemId,
          occurrenceInBubble,
          occurrenceInItem,
        });
        occurrenceInBubble += 1;
        occurrenceInItem += 1;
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
  olderError = null,
}: {
  query: string;
  index: number;
  total: number;
  loadingOlder?: boolean;
  hasMoreOlder?: boolean;
  olderError?: "search" | "load" | null;
}): string {
  if (!query.trim()) return "";
  if (total > 0) {
    const suffix = loadingOlder || hasMoreOlder || olderError !== null ? "+" : "";
    return `${clampThreadFindIndex(index, total) + 1} of ${total}${suffix}`;
  }
  if (loadingOlder) return "Searching…";
  if (olderError === "search") return "Older search failed";
  if (olderError === "load") return "Load failed";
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
