import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const WEB_SRC_ROOT = resolve(import.meta.dirname, "..");

function readSource(rel: string): string {
  return readFileSync(resolve(WEB_SRC_ROOT, rel), "utf8");
}

function extractCssRuleBody(css: string, selectorPattern: RegExp): string {
  const match = selectorPattern.exec(css);
  if (!match) {
    throw new Error(`Expected CSS rule matching ${selectorPattern}`);
  }
  const openBrace = css.indexOf("{", match.index);
  let depth = 0;
  for (let i = openBrace; i < css.length; i += 1) {
    if (css[i] === "{") depth += 1;
    else if (css[i] === "}") {
      depth -= 1;
      if (depth === 0) return css.slice(openBrace + 1, i);
    }
  }
  throw new Error(`Unclosed CSS block for ${selectorPattern}`);
}

function expectClassTokensAfter(source: string, anchor: RegExp, tokens: string[]): void {
  const match = anchor.exec(source);
  expect(match, `Expected anchor matching ${anchor}`).toBeTruthy();
  const window = source.slice(match!.index, match!.index + 320);
  const classMatch = /className\s*=\s*(?:"([^"]*)"|\{cn\(([\s\S]*?)\)\})/.exec(window);
  expect(classMatch, `Missing className near ${anchor}`).toBeTruthy();
  const classExpr = classMatch![1] ?? classMatch![2] ?? "";
  for (const token of tokens) {
    expect(classExpr, `Expected Tailwind token "${token}" near ${anchor}`).toMatch(
      new RegExp(`(?:^|\\s|["'\`])${token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?=$|\\s|["'\`])`),
    );
  }
}

describe("taskBoard and usageBoard vertical spacing invariants", () => {
  it("keeps a non-zero spacing-token margin below the Task Board header across all tabs", () => {
    const taskBoardCss = readSource("pages/taskBoard/taskBoard.css");
    const sessionsCss = readSource("pages/taskBoard/taskBoardSessions.css");
    const attentionCss = readSource("pages/taskBoard/taskAttention.css");
    const overviewCss = readSource("pages/taskBoard/taskBoardOverview.css");

    expect(taskBoardCss).toContain("--tb-space-header: calc(var(--spacing, 0.25rem) * 3.5);");

    const desktopHeaderBody = extractCssRuleBody(taskBoardCss, /\.tb-page \.tb-page-header\s*\{/);
    expect(desktopHeaderBody).toContain("margin-bottom: var(--tb-space-header)");
    expect(desktopHeaderBody).not.toMatch(/margin-bottom:\s*0(?:px)?\s*;/);

    const mobileContainerStart = taskBoardCss.indexOf("@container (max-width:620px)");
    expect(mobileContainerStart).toBeGreaterThan(-1);
    const mobileHeaderBody = extractCssRuleBody(
      taskBoardCss.slice(mobileContainerStart),
      /\.tb-page \.tb-page-header\s*\{/,
    );
    expect(mobileHeaderBody).toMatch(/margin-bottom:\s*calc\(var\(--spacing/);

    const sessionsBody = extractCssRuleBody(sessionsCss, /\.tb-sessions\s*\{/);
    expect(sessionsBody).toContain("margin-top: 0;");

    const bandEmptyBody = extractCssRuleBody(taskBoardCss, /\.tb-band-empty\s*\{/);
    expect(bandEmptyBody).toContain("margin-bottom: var(--tb-space-sm);");

    const clearedBody = extractCssRuleBody(attentionCss, /\.tb-cleared-summary\s*\{/);
    const watchedBody = extractCssRuleBody(attentionCss, /\.tb-watched-sub\s*\{/);
    expect(clearedBody).toContain("margin: 0 0 var(--tb-space-sm);");
    expect(watchedBody).toContain("margin: 0 0 var(--tb-space-sm);");

    const railHeadBody = extractCssRuleBody(overviewCss, /\.tb-ov-rail-head\s*\{/);
    expect(railHeadBody).toMatch(/padding-block:\s*calc\(var\(--spacing/);
    const hostLinesBody = extractCssRuleBody(overviewCss, /\.tb-ov-host-lines\s*\{/);
    expect(hostLinesBody).toContain("margin-top: var(--tb-space-xs);");
  });

  it("keeps spacing-token vertical rhythm across Usage Board and Usage subpages", () => {
    const usageBoardCss = readSource("pages/usageBoard/usageBoard.css");
    const usageAnalysisCss = readSource("pages/usageBoard/usageAnalysis.css");
    const usageFrameTsx = readSource("pages/usageBoard/UsageBoardFrame.tsx");
    const usageIssuesTsx = readSource("pages/usageBoard/UsageIssuesPage.tsx");
    const usageModelsTsx = readSource("pages/usageBoard/UsageModelsPage.tsx");
    const usageTileTsx = readSource("pages/usageBoard/UsageTile.tsx");
    const usageAccountMoneyTsx = readSource("pages/usageBoard/UsageAccountMoney.tsx");
    const usagePageTsx = readSource("pages/UsagePage.tsx");

    expect(usageBoardCss).toContain("--usage-space-xs: calc(var(--spacing, 0.25rem) * 1);");
    expect(usageBoardCss).toContain("--usage-space-md: calc(var(--spacing, 0.25rem) * 3);");

    const usageTopBody = extractCssRuleBody(usageBoardCss, /\.usage-top\s*\{/);
    expect(usageTopBody).toContain("margin-bottom: var(--usage-space-lg);");

    const usageSummaryBody = extractCssRuleBody(usageBoardCss, /\.usage-summary\s*\{/);
    expect(usageSummaryBody).toContain("margin-bottom: var(--usage-space-md);");

    const tileHeadBody = extractCssRuleBody(usageBoardCss, /\.usage-tile-head\s*\{/);
    expect(tileHeadBody).toMatch(/row-gap:\s*calc\(var\(--spacing/);
    expect(tileHeadBody).toMatch(/column-gap:\s*[1-9]\d*px/);

    const satellitesBody = extractCssRuleBody(usageBoardCss, /\.usage-satellites\s*\{/);
    expect(satellitesBody).toMatch(/gap:\s*var\(--usage-space-xs\)/);
    expect(satellitesBody).toContain("padding-top: var(--usage-space-xs);");

    const compactBalancesBody = extractCssRuleBody(usageBoardCss, /\.usage-balance-compact\s*\{/);
    expect(compactBalancesBody).not.toMatch(/gap:\s*0\s+/);
    expect(compactBalancesBody).toContain("gap: var(--usage-space-xs)");

    const v2HostBody = extractCssRuleBody(usageAnalysisCss, /\.ua-v2-host\s*\{/);
    expect(v2HostBody).toContain("flex-direction: column;");
    expect(v2HostBody).toContain("gap: var(--usage-space-xs);");

    const v2ResultsBody = extractCssRuleBody(usageAnalysisCss, /\.ua-v2-results\s*\{/);
    expect(v2ResultsBody).toContain("gap: var(--usage-space-md);");

    expectClassTokensAfter(usageFrameTsx, /\{back\s*\?\s*\(\s*<Button\b/, ["mb-3"]);
    const issueCountParagraphs = [
      ...usageIssuesTsx.matchAll(/<p\b([^>]*)>[\s\S]{0,80}?t\("showingCountOf"/g),
    ];
    expect(issueCountParagraphs).toHaveLength(3);
    for (const match of issueCountParagraphs) {
      expect(match[1]).toMatch(/\bmb-2\b/);
    }
    expectClassTokensAfter(usageIssuesTsx, /<section\b[^>]*aria-label=\{title\}/, ["space-y-3"]);
    expectClassTokensAfter(usageModelsTsx, /<section\b[^>]*aria-label=\{title\}/, ["space-y-2"]);
    expectClassTokensAfter(usageTileTsx, /<div\b[^>]*>\s*<UsageName className="usage-mini-name">/, [
      "flex-col",
      "gap-0.5",
    ]);
    expectClassTokensAfter(usageAccountMoneyTsx, /<Link\b[\s\S]{0,160}#usage-pricing/, [
      "whitespace-nowrap",
    ]);
    expectClassTokensAfter(usagePageTsx, /formatSessionCostUsd\(totalCost\)[\s\S]{0,80}<p\b/, [
      "mt-1",
    ]);
  });
});
