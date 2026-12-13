import { expect, it } from "vitest";
import { historyPage, retainHistory } from "./historyWindow";
import type { Segment } from "@/lib/sessionLineage";
import type { MessageItem } from "@/lib/conversationItems";

const source: Segment = {
  id: "old",
  tier: "archived_hot",
  pinned: false,
  updated_at: 12,
  created_at: 10,
  edge_committed_at: 12,
  handover: null,
};
function page(n: number) {
  const items = Array.from({ length: 100 }, (_, i): MessageItem => ({
    id: String(n * 100 + i),
    response_id: "r",
    type: "message",
    status: "completed",
    role: "user",
    content: [{ type: "input_text", text: "测试" }],
  }));
  return historyPage(source, items, false, false);
}
it("leaves the 100-item live tail in place and evicts the far end in either direction", () => {
  const pages = Array.from({ length: 31 }, (_, i) => page(i));
  const back = retainHistory(pages, 100, 5000, "older");
  expect(back).toHaveLength(29);
  expect(back[0].items[0].id).toBe("0");
  expect(back.at(-1)?.items.at(-1)?.id).toBe("2899");
  expect(back.at(-1)?.newer).toBe(true);
  const forward = retainHistory([...back, page(29)], 100, 5000, "newer");
  expect(forward[0].items[0].id).toBe("100");
  expect(forward[0].older).toBe(true);
  expect(forward.at(-1)?.items.at(-1)?.id).toBe("2999");
});
it("bounds UTF-8 payload even before reaching the count cap", () => {
  const first = page(0);
  expect(first.bytes).toBeGreaterThan(JSON.stringify(first.items).length);
  const kept = retainHistory([first, page(1)], 100, 20_000_000 - first.bytes, "older");
  expect(kept).toHaveLength(1);
  expect(kept[0].newer).toBe(true);
});
