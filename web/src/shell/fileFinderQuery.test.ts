import { describe, expect, it } from "vitest";
import {
  formatLineTarget,
  parseFileFinderQuery,
  rankFuzzyFilePaths,
  splitPathIndices,
} from "./fileFinderQuery";

describe("parseFileFinderQuery", () => {
  it("parses plain path, path:line, path:line:col, ranges, and #L forms", () => {
    expect(parseFileFinderQuery("src/App.tsx")).toEqual({
      pathQuery: "src/App.tsx",
      line: null,
      lineOnly: false,
      pendingLine: false,
    });
    expect(parseFileFinderQuery("src/App.tsx:123")).toEqual({
      pathQuery: "src/App.tsx",
      line: 123,
      lineOnly: false,
      pendingLine: false,
    });
    expect(parseFileFinderQuery("cfbar:42:9")).toEqual({
      pathQuery: "cfbar",
      line: 42,
      column: 9,
      lineOnly: false,
      pendingLine: false,
    });
    expect(parseFileFinderQuery("src/App.tsx:10-20")).toEqual({
      pathQuery: "src/App.tsx",
      line: 10,
      endLine: 20,
      lineOnly: false,
      pendingLine: false,
    });
    expect(parseFileFinderQuery("src/App.tsx#L88C4")).toEqual({
      pathQuery: "src/App.tsx",
      line: 88,
      column: 4,
      lineOnly: false,
      pendingLine: false,
    });
  });

  it("strips wrapping quotes/backticks and keeps path matches while typing trailing colon", () => {
    expect(parseFileFinderQuery("`web/src/App.tsx:77`")).toMatchObject({
      pathQuery: "web/src/App.tsx",
      line: 77,
    });
    expect(parseFileFinderQuery("App.tsx:")).toEqual({
      pathQuery: "App.tsx",
      line: null,
      lineOnly: false,
      pendingLine: true,
    });
  });

  it("parses :line for active-file line jump", () => {
    expect(parseFileFinderQuery(":123")).toEqual({
      pathQuery: "",
      line: 123,
      lineOnly: true,
      pendingLine: false,
    });
    expect(formatLineTarget(parseFileFinderQuery(":123"))).toBe("Line 123");
    expect(formatLineTarget(parseFileFinderQuery("a.ts:12:4"))).toBe("Line 12:4");
    expect(formatLineTarget(parseFileFinderQuery("a.ts:12-20"))).toBe("Lines 12–20");
  });
});

describe("rankFuzzyFilePaths", () => {
  const sample = [
    "README.md",
    "docs/chat/find-notes.md",
    "web/src/components/chat/ChatFindBar.tsx",
    "web/src/shell/AppShell.tsx",
    "web/src/shell/FileViewer.tsx",
    "omnigent/workspace_file_index.py",
  ];

  it("ranks fuzzy filename matches ahead of scattered path matches and highlights characters", () => {
    const { items, totalMatches } = rankFuzzyFilePaths(sample, "cfbar");
    expect(totalMatches).toBeGreaterThanOrEqual(1);
    expect(items[0].path).toBe("web/src/components/chat/ChatFindBar.tsx");
    expect(items[0].name).toBe("ChatFindBar.tsx");
    expect(items[0].folder).toBe("web/src/components/chat");
    expect(items[0].labelRanges.length).toBeGreaterThan(0);
  });

  it("returns workspace paths bounded by limit when query is empty", () => {
    const { items, totalMatches } = rankFuzzyFilePaths(sample, "", { limit: 2 });
    expect(totalMatches).toBe(sample.length);
    expect(items.map((item) => item.path)).toEqual(["README.md", "docs/chat/find-notes.md"]);
  });

  it("splits server matched_indices into label and folder ranges", () => {
    const ranges = splitPathIndices("web/src/App.tsx", [0, 1, 2, 8, 9, 10]);
    expect(ranges.descriptionRanges).toEqual([{ start: 0, end: 3 }]);
    expect(ranges.labelRanges).toEqual([{ start: 0, end: 3 }]);
  });

  it("handles 20,000 paths quickly under fuzzy queries", () => {
    const large: string[] = [];
    for (let i = 0; i < 20_000; i++) {
      large.push(`pkg-${i % 50}/src/mod-${i % 200}/file_${i}.ts`);
    }
    large.push("web/src/components/chat/ChatFindBar.tsx");
    const started = performance.now();
    const { items } = rankFuzzyFilePaths(large, "cfbar");
    const elapsed = performance.now() - started;
    expect(items[0].path).toBe("web/src/components/chat/ChatFindBar.tsx");
    expect(elapsed).toBeLessThan(1000);
  });
});
