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

function isOpaqueBackgroundValue(value: string, body: string): boolean {
  const hasLinearOpaqueLayer =
    /linear-gradient\(/i.test(value) && /background-color\s*:/i.test(body);
  const bgColor = extractCssProperty(body, "background-color");
  if (hasLinearOpaqueLayer && bgColor && isOpaqueTokenOnly(bgColor)) {
    return true;
  }
  return isOpaqueTokenOnly(value);
}

function isOpaqueTokenOnly(value: string): boolean {
  const normalized = value.trim().toLowerCase();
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

/**
 * Upstream-churning floating TSX surfaces that intentionally stay untouched for rebase cleanliness.
 * This list may ONLY shrink: fixing any entry removes it from the list, causing an exact-match
 * check here to fail if left behind.
 */
const KNOWN_OVERLAY_OPACITY_DEBT = new Set([
  "components/BrowserPane/designTools/layerParts.tsx:247",
  "components/BrowserPane/designTools/layerParts.tsx:386",
  "components/BrowserPane/designTools/layerParts.tsx:404",
  "components/PermissionsModal.tsx:1079",
  "newPullRequestPage/shell/PullRequestPanel.tsx:1013",
  "projectHome/FactoryRoleMentions.tsx:214",
  "shell/PullRequestFileSection.tsx:543",
]);

/** Known positioned CSS rules whose transparency is deliberate (scrims/highlights/dark-overridden). */
const ALLOWED_TRANSLUCENT_CSS = new Set([
  "components/onboarding/BlobGraphic.css|.blob-graphic",
  "pages/taskBoard/taskBoardDocuments.css|.tb-docs-drawer-backdrop",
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

  it("rejects positioned CSS overlays that rely on a bare translucent background", () => {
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

  it("enforces opaque or shrink-only-debt status across floating TSX surfaces", () => {
    const tsxFiles = walkFiles(WEB_SRC_ROOT, ".tsx");
    const found = new Set<string>();
    const posPattern = /\b(?:fixed|absolute|sticky)\b/;
    const translucentBgPattern =
      /(?:^|\s)(?:(?:max-md|md|sm|lg|dark):)*bg-(?:popover|muted|sidebar(?!-accent)|tray)(?:\/\d+)?(?![-\w])/;

    for (const file of tsxFiles) {
      const rel = relative(WEB_SRC_ROOT, file).replaceAll("\\", "/");
      const lines = readFileSync(file, "utf8").split("\n");
      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i];
        if (!posPattern.test(line)) continue;
        const cleanedLine = line.replace(
          /\b(?:hover|focus|focus-within|active|disabled):bg-\S+/g,
          "",
        );
        if (!translucentBgPattern.test(cleanedLine)) continue;
        const windowContext = lines
          .slice(Math.max(0, i - 2), Math.min(lines.length, i + 3))
          .join("\n");
        if (/(?:menu-surface|backdrop-blur|MobileMenuGlassSurface)/.test(windowContext)) {
          continue;
        }
        // Skip pseudo-element indicators (`after:absolute ... bg-muted-foreground/...`) or non-overlay icons
        if (/(?:before|after):absolute/.test(line)) continue;
        found.add(`${rel}:${i + 1}`);
      }
    }

    expect(found).toEqual(KNOWN_OVERLAY_OPACITY_DEBT);

    // Chart tooltips and Sonner global toasts do not declare `fixed` directly on the tooltip div.
    const sonner = readFileSync(resolve(WEB_SRC_ROOT, "components/ui/sonner.tsx"), "utf8");
    expect(sonner).toContain('"--normal-bg": "var(--card-solid)"');

    for (const chartRel of [
      "pages/usageBoard/UsageCostChart.tsx",
      "components/usage/CostTimelineChart.tsx",
      "components/usage/UsageBreakdownCharts.tsx",
    ]) {
      const source = readFileSync(resolve(WEB_SRC_ROOT, chartRel), "utf8");
      expect(source, `${chartRel} tooltip must not use translucent bg-popover`).not.toMatch(
        /bg-popover\b/,
      );
    }
  });
});

export type { Rgb };
