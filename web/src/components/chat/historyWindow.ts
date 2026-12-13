import type { ConversationItem } from "@/lib/conversationItems";
import type { Segment } from "@/lib/sessionLineage";

export interface HistoryPage {
  segment: Segment;
  items: ConversationItem[];
  older: boolean;
  newer: boolean;
  bytes: number;
}

const MAX_ITEMS = 3000;
const MAX_BYTES = 20_000_000;
const encoder = new TextEncoder();

export function historyPage(
  segment: Segment,
  items: ConversationItem[],
  older: boolean,
  newer: boolean,
): HistoryPage {
  return { segment, items, older, newer, bytes: encoder.encode(JSON.stringify(items)).length };
}

// The live tail stays in the conversation store. Trim the far end of the
// contiguous history window and leave an explicit, reloadable gap there.
export function retainHistory(
  pages: HistoryPage[],
  tailItems: number,
  tailBytes: number,
  direction: "older" | "newer",
): HistoryPage[] {
  let count = tailItems;
  let bytes = tailBytes;
  const kept: HistoryPage[] = [];
  for (const page of direction === "older" ? pages : [...pages].reverse()) {
    if (count + page.items.length > MAX_ITEMS || bytes + page.bytes > MAX_BYTES) {
      const end = kept.at(-1);
      if (end)
        kept[kept.length - 1] = { ...end, [direction === "older" ? "newer" : "older"]: true };
      break;
    }
    count += page.items.length;
    bytes += page.bytes;
    kept.push(page);
  }
  return direction === "older" ? kept : kept.reverse();
}
