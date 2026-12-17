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
    expect(railHeadBody).toContain("padding-block:");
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
    const usagePageTsx = readSource("pages/UsagePage.tsx");

    expect(usageBoardCss).toContain("--usage-space-xs: calc(var(--spacing, 0.25rem) * 1);");
    expect(usageBoardCss).toContain("--usage-space-md: calc(var(--spacing, 0.25rem) * 3);");

    const usageTopBody = extractCssRuleBody(usageBoardCss, /\.usage-top\s*\{/);
    expect(usageTopBody).toContain("margin-bottom: var(--usage-space-lg);");

    const usageSummaryBody = extractCssRuleBody(usageBoardCss, /\.usage-summary\s*\{/);
    expect(usageSummaryBody).toContain("margin-bottom: var(--usage-space-md);");

    const tileHeadBody = extractCssRuleBody(usageBoardCss, /\.usage-tile-head\s*\{/);
    expect(tileHeadBody).not.toMatch(/column-gap:\s*6px;\s*$/m);

    const compactBalancesBody = extractCssRuleBody(usageBoardCss, /\.usage-balance-compact\s*\{/);
    expect(compactBalancesBody).not.toMatch(/gap:\s*0\s+/);
    expect(compactBalancesBody).toContain("gap: var(--usage-space-xs)");

    const v2HostBody = extractCssRuleBody(usageAnalysisCss, /\.ua-v2-host\s*\{/);
    expect(v2HostBody).toContain("flex-direction: column;");
    expect(v2HostBody).toContain("gap: var(--usage-space-xs);");

    const v2ResultsBody = extractCssRuleBody(usageAnalysisCss, /\.ua-v2-results\s*\{/);
    expect(v2ResultsBody).toContain("gap: var(--usage-space-md);");

    expect(usageFrameTsx).toContain('className="mb-3 max-w-full"');
    expect(usageIssuesTsx.match(/className="mb-2 text-xs text-muted-foreground"/g)?.length).toBe(3);
    expect(usageIssuesTsx).toContain('<section className="space-y-3" aria-label={title}>');
    expect(usageModelsTsx).toContain('<section className="space-y-2" aria-label={title}>');
    expect(usageTileTsx).toContain("flex min-w-0 flex-1 flex-col gap-0.5 leading-tight");
    expect(usagePageTsx).toContain('className="mt-1 text-xs text-muted-foreground"');
  });
});
