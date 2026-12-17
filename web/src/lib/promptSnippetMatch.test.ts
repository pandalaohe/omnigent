import { describe, expect, it } from "vitest";

import {
  rankPromptSnippets,
  snippetDisplayTitle,
  snippetPreviewBody,
} from "@/lib/promptSnippetMatch";
import type { PromptSnippet } from "@/lib/promptSnippetPreferences";

const SAMPLE_SNIPPETS: PromptSnippet[] = [
  {
    id: "1",
    abbreviation: "zhd",
    title: "中文汇总并列风险",
    content: "请用中文总结以上改动，并列出剩余风险与验证命令。",
    updatedAt: 100,
  },
  {
    id: "2",
    abbreviation: "zhdoc",
    title: "Documentation update",
    content: "Update the docs and explain how to verify the change.",
    updatedAt: 200,
  },
  {
    id: "3",
    abbreviation: "rev",
    title: "zhd style review",
    content: "Review the diff focusing on edge cases and zhd regressions.",
    updatedAt: 300,
  },
  {
    id: "4",
    content: "First line summary\nSecond line checks tests and logs.",
    updatedAt: 400,
  },
];

describe("snippetDisplayTitle and snippetPreviewBody", () => {
  it("uses explicit title and compacts body lines", () => {
    expect(snippetDisplayTitle(SAMPLE_SNIPPETS[0]!)).toBe("中文汇总并列风险");
    expect(snippetPreviewBody(SAMPLE_SNIPPETS[0]!)).toBe(
      "请用中文总结以上改动，并列出剩余风险与验证命令。",
    );
  });

  it("derives title from the first line when untitled without repeating a single line", () => {
    expect(snippetDisplayTitle(SAMPLE_SNIPPETS[3]!)).toBe("First line summary");
    expect(snippetPreviewBody(SAMPLE_SNIPPETS[3]!)).toBe("Second line checks tests and logs.");
    expect(snippetPreviewBody({ content: "Single short prompt" })).toBe("");
  });
});

describe("rankPromptSnippets", () => {
  it("returns all snippets in saved order when query is empty", () => {
    const ranked = rankPromptSnippets(SAMPLE_SNIPPETS, "   ");
    expect(ranked.map((item) => item.snippet.id)).toEqual(["1", "2", "3", "4"]);
    expect(ranked.every((item) => item.tier === 0)).toBe(true);
  });

  it("ranks exact abbreviation first, ahead of prefix and title substring matches", () => {
    const ranked = rankPromptSnippets(SAMPLE_SNIPPETS, "zhd");
    expect(ranked[0]?.snippet.id).toBe("1");
    expect(ranked[0]?.tier).toBe(1);
    expect(ranked[0]?.abbrRanges).toEqual([{ start: 0, end: 3 }]);
    expect(ranked.some((item) => item.snippet.id === "3")).toBe(true);
  });

  it("ranks abbreviation prefix ahead of fuzzy abbreviation or body matches", () => {
    const ranked = rankPromptSnippets(SAMPLE_SNIPPETS, "zh");
    expect(ranked.slice(0, 2).map((item) => item.snippet.id)).toEqual(["1", "2"]);
    expect(ranked[0]?.tier).toBe(2);
    expect(ranked[1]?.tier).toBe(2);
  });

  it("supports zsh-like multi-token incremental matching across Latin and CJK", () => {
    const ranked = rankPromptSnippets(SAMPLE_SNIPPETS, "中文 验证");
    expect(ranked.map((item) => item.snippet.id)).toEqual(["1"]);
    expect(ranked[0]?.tier).toBe(4);
    expect(ranked[0]?.titleRanges.length).toBeGreaterThan(0);
    expect(ranked[0]?.bodyRanges.length).toBeGreaterThan(0);
  });

  it("supports fuzzy subsequence matching when characters are non-contiguous", () => {
    const ranked = rankPromptSnippets(SAMPLE_SNIPPETS, "xqzv");
    expect(ranked.some((item) => item.snippet.id === "4")).toBe(false);
    const revRanked = rankPromptSnippets(SAMPLE_SNIPPETS, "dcupd");
    expect(revRanked[0]?.snippet.id).toBe("2");
  });

  it("matches beyond char 80 on untitled long-first-line prompts and enforces ordered multi-token matching", () => {
    const longUntitled: PromptSnippet = {
      id: "long-1",
      abbreviation: "zhd",
      content: `${"A".repeat(90)} checkpoint tailword\n第二行补充 风险 排查`,
      updatedAt: 500,
    };
    const alphaSnippet: PromptSnippet = {
      id: "alpha-1",
      title: "Header",
      content: "alpha 中文",
      updatedAt: 600,
    };

    // Beyond 80 chars in untitled first line still matches & maps body highlight.
    const longHit = rankPromptSnippets([longUntitled], "tailword");
    expect(longHit).toHaveLength(1);
    expect(longHit[0]?.bodyRanges.length).toBeGreaterThan(0);

    // Ordered multi-token: "中文 alpha" must NOT match "alpha 中文", and "alpha alpha" must NOT match single "alpha".
    expect(rankPromptSnippets([alphaSnippet], "中文 alpha")).toEqual([]);
    expect(rankPromptSnippets([alphaSnippet], "alpha alpha")).toEqual([]);
    expect(rankPromptSnippets([alphaSnippet], "alpha 中文")).toHaveLength(1);

    // Abbreviation + body ordered match populates both abbrRanges and bodyRanges.
    const orderedAbbrBody = rankPromptSnippets([longUntitled], "zhd 风险");
    expect(orderedAbbrBody).toHaveLength(1);
    expect(orderedAbbrBody[0]?.tier).toBe(4);
    expect(orderedAbbrBody[0]?.abbrRanges).toEqual([{ start: 0, end: 3 }]);
    expect(orderedAbbrBody[0]?.bodyRanges.length).toBeGreaterThan(0);

    // Backtracks to earlier subsequence when greedy later contiguous match leaves remaining tokens unmatched.
    const btSnippet: PromptSnippet = {
      id: "bt-1",
      content: "aXb c ab",
      updatedAt: 700,
    };
    const matchedBt = rankPromptSnippets([btSnippet], "ab c").map((item) => item.snippet.id);
    expect(matchedBt).toEqual(["bt-1"]);
  });
});
