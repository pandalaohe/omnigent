import { describe, expect, it } from "vitest";
import type { ConversationItem } from "@/lib/conversationItems";
import type { Bubble } from "@/lib/renderItems";
import { bubbleKey as partsBubbleKey } from "./chatBubbleParts";
import {
  bubbleKey,
  findLoadedThreadMatches,
  formatThreadFindCount,
  markdownToSearchableText,
  mergeUnloadedServerMatches,
  stepThreadFindIndex,
} from "./threadFind";

function userBubble(itemId: string, text: string, stableKey?: string): Bubble {
  return {
    kind: "user",
    itemId,
    content: [{ type: "input_text", text }],
    ...(stableKey ? { stableKey } : {}),
  };
}

function assistantBubble(
  responseId: string,
  texts: { itemId: string; text: string }[],
  stableId = responseId,
): Bubble {
  return {
    kind: "assistant",
    responseId,
    stableId,
    lifecycle: "completed",
    error: null,
    items: texts.map((entry) => ({
      kind: "text",
      itemId: entry.itemId,
      text: entry.text,
      final: true,
    })),
  };
}

describe("threadFind", () => {
  it("shares a single canonical bubbleKey with chatBubbleParts across bubble kinds", () => {
    expect(bubbleKey).toBe(partsBubbleKey);
    const samples: Bubble[] = [
      userBubble("u-1", "hi"),
      userBubble("u-2", "hi", "tmp-2"),
      assistantBubble("r-1", [{ itemId: "a-1", text: "ok" }], "r-1:0"),
      { kind: "handover_note", itemId: "h-1", responseId: "r-2", text: "note" },
      { kind: "rotation_notice", itemId: "rot-1", message: "rotated" },
      { kind: "routing_decision", itemId: "rt-1", model: "m", applied: true, rationale: "why" },
      { kind: "compaction", itemId: "c-1" },
    ];
    for (const sample of samples) {
      expect(bubbleKey(sample)).toBeTruthy();
    }
  });

  it("aligns Markdown search with rendered text while keeping code spans literal", () => {
    expect(markdownToSearchableText("alpha **beta** and [click here](https://example.com)")).toBe(
      "alpha beta and click here",
    );
    expect(markdownToSearchableText("prefix **`needle`** suffix and A &amp; B")).toBe(
      "prefix needle suffix and A & B",
    );
    expect(markdownToSearchableText("keep snake_case_name and `**literal**` intact")).toBe(
      "keep snake_case_name and **literal** intact",
    );
    expect(markdownToSearchableText("```md\n**fenced**\n```")).toBe("**fenced**");

    const bubbles: Bubble[] = [
      assistantBubble("r-md", [
        { itemId: "a-md-1", text: "alpha **beta** and *gamma*" },
        { itemId: "a-md-2", text: "literal `**beta**` here" },
      ]),
    ];

    expect(findLoadedThreadMatches(bubbles, "alpha beta")).toHaveLength(1);
    const literalMatches = findLoadedThreadMatches(bubbles, "**beta**");
    expect(literalMatches).toHaveLength(1);
    expect(literalMatches[0]?.itemId).toBe("a-md-2");
    expect(literalMatches[0]?.occurrenceInItem).toBe(0);
  });

  it("finds multiple non-overlapping case-insensitive matches across many virtualized bubbles", () => {
    const bubbles: Bubble[] = [
      userBubble("u-0", "Check Foo and foo in the first message"),
      ...Array.from({ length: 40 }, (_, idx) =>
        assistantBubble(`r-${idx + 1}`, [
          { itemId: `a-${idx + 1}`, text: `Unrelated line ${idx}` },
        ]),
      ),
      assistantBubble("r-42", [
        { itemId: "a-42-1", text: "Earlier FOO mention" },
        { itemId: "a-42-2", text: "Final foo mention" },
      ]),
    ];

    const matches = findLoadedThreadMatches(bubbles, "foo");
    expect(matches).toHaveLength(4);
    expect(matches.map((m) => [m.anchorId, m.itemId, m.occurrenceInBubble])).toEqual([
      ["u-0", "u-0", 0],
      ["u-0", "u-0", 1],
      ["r-42", "a-42-1", 0],
      ["r-42", "a-42-2", 1],
    ]);
  });

  it("supports CJK queries and trims outer whitespace", () => {
    const bubbles: Bubble[] = [
      userBubble("u-1", "请帮我查找对话内搜索的实现"),
      assistantBubble("r-1", [{ itemId: "a-1", text: "对话内搜索已完成" }]),
    ];
    const matches = findLoadedThreadMatches(bubbles, "  对话内搜索  ");
    expect(matches).toHaveLength(2);
    expect(matches.map((m) => m.anchorId)).toEqual(["u-1", "r-1"]);
  });

  it("steps with modular wrap-around", () => {
    expect(stepThreadFindIndex(0, 3, -1)).toBe(2);
    expect(stepThreadFindIndex(2, 3, 1)).toBe(0);
    expect(stepThreadFindIndex(1, 3, 1)).toBe(2);
    expect(stepThreadFindIndex(0, 0, 1)).toBe(0);
  });

  it("formats n of m counts, loading, error, and no-results states", () => {
    expect(formatThreadFindCount({ query: "", index: 0, total: 0 })).toBe("");
    expect(formatThreadFindCount({ query: "abc", index: 0, total: 0 })).toBe("No results");
    expect(formatThreadFindCount({ query: "abc", index: 0, total: 0, loadingOlder: true })).toBe(
      "Searching…",
    );
    expect(formatThreadFindCount({ query: "abc", index: 0, total: 0, olderError: "search" })).toBe(
      "Older search failed",
    );
    expect(formatThreadFindCount({ query: "abc", index: 0, total: 0, olderError: "load" })).toBe(
      "Load failed",
    );
    expect(formatThreadFindCount({ query: "abc", index: 1, total: 5 })).toBe("2 of 5");
    expect(formatThreadFindCount({ query: "abc", index: 1, total: 5, loadingOlder: true })).toBe(
      "2 of 5+",
    );
    expect(formatThreadFindCount({ query: "abc", index: 4, total: 5, hasMoreOlder: true })).toBe(
      "5 of 5+",
    );
    expect(formatThreadFindCount({ query: "abc", index: 0, total: 3, olderError: "search" })).toBe(
      "1 of 3+",
    );
  });

  it("prepends unloaded server matches while deduping loaded items and skipping compaction", () => {
    const bubbles: Bubble[] = [
      userBubble("u-loaded", "needle here"),
      assistantBubble("r-loaded", [{ itemId: "a-loaded", text: "needle reply" }]),
    ];
    const loaded = findLoadedThreadMatches(bubbles, "needle");
    const serverItems = [
      { id: "c-old", type: "compaction", response_id: null },
      { id: "u-old", type: "message", response_id: null },
      { id: "a-old", type: "message", response_id: "r-old" },
      { id: "u-loaded", type: "message", response_id: null },
      { id: "a-loaded", type: "message", response_id: "r-loaded" },
    ] as unknown as ConversationItem[];

    const merged = mergeUnloadedServerMatches(bubbles, loaded, serverItems);
    expect(merged.map((m) => [m.kind, m.kind === "unloaded" ? m.itemId : m.anchorId])).toEqual([
      ["unloaded", "u-old"],
      ["unloaded", "a-old"],
      ["loaded", "u-loaded"],
      ["loaded", "r-loaded"],
    ]);
  });
});
