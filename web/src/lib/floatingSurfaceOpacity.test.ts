import { readdirSync, readFileSync } from "node:fs";
import { relative, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { DEFAULT_CUSTOM_THEME, deriveCustomTheme } from "./customTheme";
import { PALETTES } from "./themePalette";

const WEB_SRC_ROOT = resolve(import.meta.dirname, "..");

type Rgb = [number, number, number];

function parseColorAlpha(value: string): number {
  const hex = /^#([0-9a-f]{6}|[0-9a-f]{3})$/i.exec(value.trim());
  if (hex) return 1;
  const rgba = /^rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?\)$/.exec(value.trim());
  if (rgba) return rgba[4] === undefined ? 1 : Number(rgba[4]);
  const spaced = /^rgb\(([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\/\s*([\d.]+)%\)$/.exec(value.trim());
  if (spaced) return Number(spaced[4]) / 100;
  throw new Error(`Unsupported theme color token format: ${value}`);
}

function walkFiles(dir: string, suffix: string): string[] {
  const results: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = resolve(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full, suffix));
    } else if (
      entry.name.endsWith(suffix) &&
      !entry.name.includes(".test.") &&
      !entry.name.includes(".stories.")
    ) {
      results.push(full);
    }
  }
  return results.sort();
}

interface CssBlock {
  selector: string;
  body: string;
}

/** Extract leaf CSS declaration blocks (excluding nested child blocks such as inside @media). */
function extractLeafCssBlocks(css: string): CssBlock[] {
  const cleaned = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const blocks: CssBlock[] = [];
  const stack: { selector: string; start: number; hasNested: boolean }[] = [];

  for (let i = 0; i < cleaned.length; i += 1) {
    const ch = cleaned[i];
    if (ch === "{") {
      if (stack.length > 0) stack[stack.length - 1].hasNested = true;
      let headerStart = i - 1;
      while (headerStart >= 0 && !"{};".includes(cleaned[headerStart])) headerStart -= 1;
      const selector = cleaned.slice(headerStart + 1, i).trim();
      stack.push({ selector, start: i + 1, hasNested: false });
    } else if (ch === "}") {
      const current = stack.pop();
      if (!current) continue;
      if (!current.hasNested) {
        blocks.push({ selector: current.selector, body: cleaned.slice(current.start, i) });
      }
    }
  }
  return blocks;
}

function extractCssProperty(body: string, prop: string): string | null {
  const match = new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`, "i").exec(body);
  return match ? match[1].trim() : null;
}

function isOpaqueTokenOnly(value: string): boolean {
  const normalized = value.trim().toLowerCase();
  if (
    /\bcolor-mix\(/i.test(normalized) &&
    /(?:\btransparent\b|rgba?\(|rgb\([^)]*\/|var\(--(?:card|popover|muted|tray|sidebar)(?!-foreground|-border|-ring)\b)/i.test(
      normalized,
    )
  ) {
    return false;
  }
  if (
    normalized.includes("var(--card-solid)") ||
    normalized.includes("var(--background)") ||
    normalized.includes("var(--secondary)") ||
    normalized.includes("var(--menu-surface-bg)")
  ) {
    return true;
  }
  if (/rgba?\([^)]+\)/.test(normalized) || /rgb\([^)]*\/[^)]*\)/.test(normalized)) {
    return false;
  }
  if (
    /var\(--(?:card|popover|muted|tray|sidebar)(?!-foreground|-border|-ring)\b/.test(normalized)
  ) {
    return false;
  }
  return true;
}

function isOpaqueBackgroundValue(value: string, body: string): boolean {
  const bgShorthand = extractCssProperty(body, "background");
  const bgImage = extractCssProperty(body, "background-image");
  const bgColor = extractCssProperty(body, "background-color");
  if (!bgShorthand && bgImage && /linear-gradient\(/i.test(bgImage) && bgColor) {
    return isOpaqueTokenOnly(bgColor);
  }
  if (/linear-gradient\(/i.test(value) && bgColor && isOpaqueTokenOnly(bgColor) && !bgShorthand) {
    return true;
  }
  return isOpaqueTokenOnly(value);
}

interface JsTag {
  tagName: string;
  line: number;
  raw: string;
}

function extractJsxOpeningTags(src: string): JsTag[] {
  const tags: JsTag[] = [];
  for (let i = 0; i < src.length; i += 1) {
    if (src[i] !== "<") continue;
    const next = src[i + 1];
    if (!next || !/[A-Za-z]/.test(next)) continue;
    const prev = i > 0 ? src[i - 1] : " ";
    if (/[A-Za-z0-9_$\])]/.test(prev)) continue;
    let j = i + 1;
    while (j < src.length && /[A-Za-z0-9_.:-]/.test(src[j])) j += 1;
    const tagName = src.slice(i + 1, j);
    let brace = 0;
    let quote: string | null = null;
    let k = j;
    while (k < src.length) {
      const ch = src[k];
      if (quote) {
        if (ch === "\\") {
          k += 2;
          continue;
        }
        if (ch === quote) quote = null;
      } else if (ch === '"' || ch === "'" || ch === "`") {
        quote = ch;
      } else if (ch === "{") {
        brace += 1;
      } else if (ch === "}") {
        if (brace > 0) brace -= 1;
        else break;
      } else if (ch === ">" && brace === 0) {
        const line = src.slice(0, i).split("\n").length;
        tags.push({ tagName, line, raw: src.slice(i, k + 1) });
        break;
      }
      k += 1;
    }
  }
  return tags;
}

interface TsxViolation {
  id: string;
  line: number;
  token: string;
}

function scanTsxOverlayViolations(rel: string, src: string): TsxViolation[] {
  const hits: TsxViolation[] = [];
  const posPattern = /\b(?:fixed|absolute|sticky)\b/;
  const stylePosPattern = /position\s*:\s*["'](?:fixed|absolute|sticky)["']/;
  const translucentBgPattern =
    /(?:^|[\s"'`])((?:(?:max-md|md|sm|lg|dark):)*bg-(?:popover|card|muted|sidebar(?!-accent)|tray)(?:\/\d+)?)(?![-\w])/;
  const interactiveBgPattern = /\b(?:hover|focus|focus-within|active|disabled):bg-\S+/g;
  const glassPattern = /(?:menu-surface|backdrop-blur|MobileMenuGlassSurface)/;
  const seenLines = new Set<number>();

  for (const tag of extractJsxOpeningTags(src)) {
    const classMatch = /className\s*=\s*(?:"([^"]*)"|'([^']*)'|\{([\s\S]*?)\})/.exec(tag.raw);
    if (!classMatch) continue;
    const expr = classMatch[1] ?? classMatch[2] ?? classMatch[3] ?? "";
    const hasPos = posPattern.test(expr) || stylePosPattern.test(tag.raw);
    if (!hasPos) continue;
    if (/(?:before|after):absolute/.test(expr)) continue;
    const cleaned = expr.replace(interactiveBgPattern, "");
    const bgMatch = translucentBgPattern.exec(cleaned);
    if (!bgMatch) continue;
    if (glassPattern.test(expr) || glassPattern.test(tag.raw)) continue;
    seenLines.add(tag.line);
    const token = bgMatch[1];
    hits.push({ id: `${rel}|<${tag.tagName}>|${token}`, line: tag.line, token });
  }

  const constRe = /(?:const|let)\s+([A-Za-z0-9_]+)\s*(?::[^=]+)?=\s*(?:cn\()?(["'`])([\s\S]*?)\2/g;
  let cm: RegExpExecArray | null;
  while ((cm = constRe.exec(src)) !== null) {
    const expr = cm[3];
    if (!posPattern.test(expr)) continue;
    if (/(?:before|after):absolute/.test(expr)) continue;
    const cleaned = expr.replace(interactiveBgPattern, "");
    const bgMatch = translucentBgPattern.exec(cleaned);
    if (!bgMatch) continue;
    if (glassPattern.test(expr)) continue;
    const line = src.slice(0, cm.index).split("\n").length;
    if (seenLines.has(line)) continue;
    const token = bgMatch[1];
    hits.push({ id: `${rel}|const ${cm[1]}|${token}`, line, token });
  }

  return hits;
}

/**
 * Upstream-churning floating TSX surfaces without frosted glass that intentionally stay untouched for
 * rebase cleanliness, keyed by stable file/tag/token identifiers so unrelated line shifts don't churn.
 * This list may ONLY shrink.
 */
const KNOWN_OVERLAY_OPACITY_DEBT = new Set([
  "components/BrowserPane/designTools/layerParts.tsx|<form>|bg-popover",
  "components/BrowserPane/designTools/layerParts.tsx|<div>|bg-popover",
  "components/BrowserPane/designTools/layerParts.tsx|const TEXT_DRAFT_CLASS|bg-popover",
  "components/PermissionsModal.tsx|<div>|bg-popover",
  "newPullRequestPage/shell/PullRequestPanel.tsx|<div>|dark:bg-muted",
  "projectHome/FactoryRoleMentions.tsx|<ul>|bg-popover",
  "shell/PullRequestFileSection.tsx|<div>|dark:bg-muted",
]);

/** Upstream panels relying on `.dark .bg-card` frosted glass rules in `web/src/index.css`. */
const KNOWN_FROSTED_CARD_OVERLAYS = new Set([
  "pages/ChatPage.tsx|<div>|bg-card",
  "shell/ExecutionLogsPanel.tsx|<aside>|bg-card",
  "shell/FileViewer.tsx|<div>|bg-card",
  "shell/FileViewer.tsx|<aside>|bg-card",
  "shell/FilesPanelDrawer.tsx|<aside>|bg-card",
  "shell/MarkdownTableOfContents.tsx|<nav>|bg-card",
  "shell/MobilePanelDrawer.tsx|<aside>|bg-card",
  "shell/TerminalsPanel.tsx|<aside>|bg-card",
  "shell/workspaceTabs/WorkspaceTabsPanel.tsx|<aside>|bg-card",
  "shell/workspaceTabs/WorkspaceTabsPanel.tsx|<div>|bg-card",
  "spaces/ui/SpaceRailTabs.tsx|<aside>|bg-card",
]);

/** Known positioned CSS rules whose transparency is deliberate (scrims/highlights/dark-overridden). */
const ALLOWED_TRANSLUCENT_CSS = new Set([
  "components/onboarding/BlobGraphic.css|.blob-graphic",
  "index.css|.imc-halo",
  "pages/taskBoard/taskBoardDocuments.css|.tb-docs-drawer-backdrop",
  "pages/taskBoard/taskBoardRouteMap.css|.rt-overview-window",
  "pages/usageBoard/usageBoard.css|.usage-drawer-backdrop",
  "shell/pdfViewer.css|.pdf-comment",
  "shell/pdfViewer.css|.pdf-find-match",
]);

describe("floating surface opacity contract", () => {
  it("keeps solid opaque backing tokens across all built-in palettes and custom themes", () => {
    for (const palette of PALETTES) {
      for (const mode of ["light", "dark"] as const) {
        const tokens = palette.tokens[mode];
        expect(parseColorAlpha(tokens.background), `${palette.id}.${mode}.background`).toBe(1);
        expect(parseColorAlpha(tokens.cardSolid), `${palette.id}.${mode}.cardSolid`).toBe(1);
        expect(parseColorAlpha(tokens.secondary), `${palette.id}.${mode}.secondary`).toBe(1);
      }
    }
    const custom = deriveCustomTheme(DEFAULT_CUSTOM_THEME);
    for (const mode of ["light", "dark"] as const) {
      expect(parseColorAlpha(custom[mode].background), `custom.${mode}.background`).toBe(1);
      expect(parseColorAlpha(custom[mode].cardSolid), `custom.${mode}.cardSolid`).toBe(1);
      expect(parseColorAlpha(custom[mode].secondary), `custom.${mode}.secondary`).toBe(1);
    }
  });

  it("keeps Task Board and Usage Board overlay CSS rules opaque", () => {
    const taskBoardCss = readFileSync(
      resolve(WEB_SRC_ROOT, "pages/taskBoard/taskBoard.css"),
      "utf8",
    );
    const taskBoardOverviewCss = readFileSync(
      resolve(WEB_SRC_ROOT, "pages/taskBoard/taskBoardOverview.css"),
      "utf8",
    );
    const taskBoardHistoryCss = readFileSync(
      resolve(WEB_SRC_ROOT, "pages/taskBoard/taskBoardHistory.css"),
      "utf8",
    );
    const usageBoardCss = readFileSync(
      resolve(WEB_SRC_ROOT, "pages/usageBoard/usageBoard.css"),
      "utf8",
    );

    const blocks = [
      ...extractLeafCssBlocks(taskBoardCss),
      ...extractLeafCssBlocks(taskBoardOverviewCss),
      ...extractLeafCssBlocks(taskBoardHistoryCss),
      ...extractLeafCssBlocks(usageBoardCss),
    ];

    const mustBeOpaqueSelectors = [
      ".tb-side-panel",
      ".tb-detail",
      ".tb-attention,\n.tb-cluster",
      ".tb-wait-block",
      ".tb-number-tiles > div",
      ".tb-source-heading",
      ".tb-search-panel",
      ".tb-tl-lb",
      ".s-pick-pop",
      ".hc-tip",
      ".usage-tools > div",
    ];

    for (const target of mustBeOpaqueSelectors) {
      const normalizedTarget = target.replace(/\s+/g, " ");
      const block = blocks.find((b) => b.selector.replace(/\s+/g, " ") === normalizedTarget);
      expect(block, `Missing CSS block for ${normalizedTarget}`).toBeDefined();
      const bg =
        extractCssProperty(block!.body, "background") ??
        extractCssProperty(block!.body, "background-color");
      expect(bg, `Missing background on ${normalizedTarget}`).toBeTruthy();
      expect(
        isOpaqueBackgroundValue(bg!, block!.body),
        `Expected opaque background on ${normalizedTarget}, found: ${bg}`,
      ).toBe(true);
    }

    expect(usageBoardCss).toContain("--usage-tile: var(--card-solid, var(--background));");
  });

  it("rejects positioned CSS overlays that rely on translucent backgrounds or mixes", () => {
    const cssFiles = walkFiles(WEB_SRC_ROOT, ".css").filter(
      (file) => !file.endsWith("themePalettes.generated.css"),
    );
    const violations: string[] = [];

    for (const file of cssFiles) {
      const rel = relative(WEB_SRC_ROOT, file).replaceAll("\\", "/");
      const content = readFileSync(file, "utf8");
      const blocks = extractLeafCssBlocks(content);
      const localVarsOpaque = /^\s*--panel:\s*var\(--(?:background|card-solid)\)/m.test(content);

      for (const block of blocks) {
        if (!/position\s*:\s*(fixed|absolute|sticky)\b/i.test(block.body)) continue;
        if (/backdrop-filter\s*:/i.test(block.body)) continue;
        const bg =
          extractCssProperty(block.body, "background") ??
          extractCssProperty(block.body, "background-color");
        if (!bg || bg === "transparent" || bg === "none") continue;
        if (localVarsOpaque && /var\(--panel\)/i.test(bg)) continue;
        if (/var\(--panel\)/i.test(bg) && !/var\(--panel,\s*var\(--card-solid/.test(bg)) {
          violations.push(`${rel}|${block.selector}`);
          continue;
        }
        if (!isOpaqueBackgroundValue(bg, block.body)) {
          violations.push(`${rel}|${block.selector}`);
        }
      }
    }

    expect(new Set(violations)).toEqual(ALLOWED_TRANSLUCENT_CSS);
  });

  it("enforces opaque or shrink-only-debt status across floating and indirect TSX surfaces", () => {
    const tsxFiles = walkFiles(WEB_SRC_ROOT, ".tsx");
    const nonGlassDebt = new Set<string>();
    const frostedCard = new Set<string>();
    const debugLines = new Map<string, number>();

    for (const file of tsxFiles) {
      const rel = relative(WEB_SRC_ROOT, file).replaceAll("\\", "/");
      const src = readFileSync(file, "utf8");
      for (const hit of scanTsxOverlayViolations(rel, src)) {
        debugLines.set(hit.id, hit.line);
        if (hit.token === "bg-card") {
          frostedCard.add(hit.id);
        } else {
          nonGlassDebt.add(hit.id);
        }
      }
    }

    expect(
      nonGlassDebt,
      `Live line map: ${JSON.stringify(Object.fromEntries(debugLines))}`,
    ).toEqual(KNOWN_OVERLAY_OPACITY_DEBT);
    expect(frostedCard).toEqual(KNOWN_FROSTED_CARD_OVERLAYS);

    // Indirectly-positioned surfaces (portals, DragOverlay, tooltips, CodeMirror panels)
    const sonner = readFileSync(resolve(WEB_SRC_ROOT, "components/ui/sonner.tsx"), "utf8");
    expect(sonner).toContain('"--normal-bg": "var(--card-solid)"');

    const goToLine = readFileSync(resolve(WEB_SRC_ROOT, "components/GoToLineBar.tsx"), "utf8");
    expect(goToLine).toContain("bg-card-solid");
    expect(goToLine).not.toMatch(/\bbg-popover\b/);

    const terminalBar = readFileSync(
      resolve(WEB_SRC_ROOT, "components/settings/TerminalBarEditor.tsx"),
      "utf8",
    );
    expect(terminalBar).not.toMatch(/\bbg-(?:popover|card)(?![-\w])/);

    const cursorTip = readFileSync(resolve(WEB_SRC_ROOT, "shell/useCursorTooltip.tsx"), "utf8");
    expect(cursorTip).toContain("menu-surface");

    for (const chartRel of [
      "pages/usageBoard/UsageCostChart.tsx",
      "components/usage/CostTimelineChart.tsx",
      "components/usage/UsageBreakdownCharts.tsx",
      "components/inbox/SuggestionChart.tsx",
    ]) {
      const source = readFileSync(resolve(WEB_SRC_ROOT, chartRel), "utf8");
      expect(source, `${chartRel} tooltip must not use translucent popover`).not.toMatch(
        /\bbg-popover\b|var\(--popover\)/,
      );
    }

    // Fixed-portal file-match list in SelectionPopup is tracked shrink-only upstream debt.
    const selectionPopup = readFileSync(
      resolve(WEB_SRC_ROOT, "components/chat/SelectionPopup.tsx"),
      "utf8",
    );
    expect(selectionPopup.match(/\bbg-popover\b/g)?.length ?? 0).toBe(1);
  });

  it("catches previously-missed translucent CSS mixes and multi-line or styled TSX overlays", () => {
    const cssMixBody =
      "position: fixed; background: color-mix(in srgb, var(--background) 50%, transparent);";
    expect(
      isOpaqueBackgroundValue("color-mix(in srgb, var(--background) 50%, transparent)", cssMixBody),
    ).toBe(false);

    const multilineSelect = `
      <select
        className={cn(
          "absolute right-2 top-2 z-10 h-6 rounded border bg-popover px-1.5 text-[11px]",
        )}
      />`;
    expect(scanTsxOverlayViolations("shell/TipTapCodeBlockView.tsx", multilineSelect)).toHaveLength(
      1,
    );

    const dragOverlayBtn = `
      <button
        className={cn(
          "group relative shrink-0",
          isOverlay ? "absolute inset-0 bg-card text-card-foreground" : "bg-background",
        )}
      />`;
    expect(
      scanTsxOverlayViolations("components/settings/TerminalBarEditor.tsx", dragOverlayBtn),
    ).toHaveLength(1);

    const styledTooltip = `
      <div
        role="tooltip"
        style={{ position: "fixed", left: x, top: y }}
        className="pointer-events-none z-50 rounded-md border bg-popover px-2 py-1 text-xs"
      />`;
    expect(scanTsxOverlayViolations("shell/useCursorTooltip.tsx", styledTooltip)).toHaveLength(1);
  });
});

export type { Rgb };
