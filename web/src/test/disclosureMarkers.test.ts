// A <summary> taken out of its list-item display (flex, grid, block, …) or given list-none loses
// the browser's open/closed marker. Every such summary in the app draws its own indicator that
// changes when it opens: a `group-open:` class other than only hiding something.

import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

/** Display utilities that replace a summary's list-item display, and with it the marker. */
const MARKERLESS_DISPLAYS = new Set([
  "block",
  "inline-block",
  "inline",
  "flex",
  "inline-flex",
  "grid",
  "inline-grid",
  "contents",
  "table",
  "list-none",
]);

/** Debt that may only shrink: file → why its markerless summary is still allowed. */
const ALLOWED: Record<string, string> = {
  // Draws ▶/▼ from its open state rather than a group-open: class.
  "components/AgentInfo.tsx": "own indicator from state",
  // System status page, not Settings: Idle CLIs fold has no indicator yet.
  "components/CliRetentionSettings.tsx": "debt outside Settings",
};

function classText(opening: ts.JsxOpeningElement): string | undefined {
  const attribute = opening.attributes.properties.find(
    (property): property is ts.JsxAttribute =>
      ts.isJsxAttribute(property) && property.name.getText() === "className",
  );
  const initializer = attribute?.initializer;
  if (!initializer) return undefined;
  if (ts.isStringLiteral(initializer)) return initializer.text;
  const expression = ts.isJsxExpression(initializer) ? initializer.expression : undefined;
  if (!expression) return undefined;
  return ts.isStringLiteralLike(expression) ? expression.text : expression.getText();
}

function hidesDisclosureMarker(opening: ts.JsxOpeningElement): boolean {
  const text = classText(opening);
  return (
    text !== undefined &&
    text
      .split(/[\s"'`]+/)
      .some(
        (token) =>
          token.includes("details-marker") || MARKERLESS_DISPLAYS.has(token.split(":").pop() ?? ""),
      )
  );
}

function drawsOwnDisclosureMarker(summary: ts.JsxElement): boolean {
  return /group-open:(?!hidden\b)\S/.test(summary.getText());
}

/** `file:line` of each summary that hides the marker without drawing its own. */
function markerlessSummaries(file: string, source: string): string[] {
  const sourceFile = ts.createSourceFile(
    file,
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const found: string[] = [];
  const visit = (node: ts.Node) => {
    if (
      ts.isJsxElement(node) &&
      node.openingElement.tagName.getText() === "summary" &&
      hidesDisclosureMarker(node.openingElement) &&
      !drawsOwnDisclosureMarker(node)
    ) {
      const line = sourceFile.getLineAndCharacterOfPosition(node.getStart()).line + 1;
      found.push(`${file}:${line}`);
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return found;
}

function sourceFiles(): string[] {
  return readdirSync(SRC, { recursive: true, encoding: "utf8" })
    .map((file) => file.split(path.sep).join("/"))
    .filter((file) => file.endsWith(".tsx") && !/\.(test|stories)\.tsx$/.test(file));
}

describe("disclosure markers", () => {
  it("keeps an open/closed indicator on every summary in the app", () => {
    const found = sourceFiles().flatMap((file) =>
      markerlessSummaries(file, readFileSync(path.join(SRC, file), "utf8")),
    );
    const unexpected = found.filter((site) => !(site.replace(/:\d+$/, "") in ALLOWED));
    expect(unexpected).toEqual([]);
    // An allowance whose summary is fixed is removed, so the list only shrinks.
    const stale = Object.keys(ALLOWED).filter(
      (file) => !found.some((site) => site.startsWith(`${file}:`)),
    );
    expect(stale).toEqual([]);
  });

  it("tells a marker-hiding summary from one that draws its own", () => {
    const sites = markerlessSummaries(
      "fixture.tsx",
      `export const F = () => (<>
        <details><summary className="cursor-pointer">Native</summary></details>
        <details className="group"><summary className="flex list-none"><span className="group-open:rotate-90">›</span></summary></details>
        <details><summary className="flex items-center gap-2">Flex</summary></details>
        <details className="group"><summary className="md:flex">Wide<span className="group-open:hidden">Expand</span></summary></details>
        <details><summary className="[&::-webkit-details-marker]:hidden">Hidden</summary></details>
      </>);`,
    );
    expect(sites).toEqual(["fixture.tsx:4", "fixture.tsx:5", "fixture.tsx:6"]);
  });
});
