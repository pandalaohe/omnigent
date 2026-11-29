// Pure query parsing, fuzzy path ranking, and highlight range projection
// for the Cmd+P workspace file finder.

import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import {
  compareCandidateMatches,
  matchCandidate,
  mergeRanges,
  prepareFields,
  tokenizeQuery,
  type CandidateMatch,
  type MatchRange,
} from "@/components/ui/quick-pick";

export interface ParsedFileFinderQuery {
  /** Fuzzy file/path query with any trailing `:line[:col]` or `#L123` stripped. */
  pathQuery: string;
  /** 1-based line jump target, or null when none is specified. */
  line: number | null;
  /** Optional 1-based column jump target. */
  column?: number;
  /** Optional 1-based inclusive end line for `path:10-20`. */
  endLine?: number;
  /** True when the user typed `:123` without a file path (jump in the open file). */
  lineOnly: boolean;
  /** True when typing a trailing colon (`app.tsx:`) before entering the line digits. */
  pendingLine: boolean;
}

export interface FuzzyRankedFile {
  path: string;
  name: string;
  folder: string;
  labelRanges: MatchRange[];
  descriptionRanges: MatchRange[];
}

const LINE_ONLY_QUERY = /^:(\d+)(?::(\d+)|-(\d+))?$/;
const TRAILING_COLON = /^(.+?):$/;

function stripWrappingQuotes(text: string): string {
  const trimmed = text.trim();
  if (trimmed.length >= 2) {
    const first = trimmed[0];
    const last = trimmed[trimmed.length - 1];
    if ((first === "`" || first === '"' || first === "'") && first === last) {
      return trimmed.slice(1, -1).trim();
    }
  }
  return trimmed;
}

/**
 * Parse a Cmd+P finder query into its file-match part and optional line target.
 *
 * Accepts `foo.ts:123`, `foo:123:8`, `foo:10-20`, `foo#L123`, `:123` (line in
 * the active file), and preserves `foo.ts:` while the user is still typing digits.
 */
export function parseFileFinderQuery(rawQuery: string): ParsedFileFinderQuery {
  const stripped = stripWrappingQuotes(rawQuery);
  if (!stripped) {
    return { pathQuery: "", line: null, lineOnly: false, pendingLine: false };
  }

  const lineOnlyMatch = LINE_ONLY_QUERY.exec(stripped);
  if (lineOnlyMatch) {
    const rawLine = Number(lineOnlyMatch[1]);
    const line = Number.isSafeInteger(rawLine) && rawLine > 0 ? rawLine : null;
    const rawCol = Number(lineOnlyMatch[2]);
    const rawEnd = Number(lineOnlyMatch[3]);
    return {
      pathQuery: "",
      line,
      ...(Number.isSafeInteger(rawCol) && rawCol > 0 ? { column: rawCol } : {}),
      ...(line !== null && Number.isSafeInteger(rawEnd) && rawEnd > line
        ? { endLine: rawEnd }
        : {}),
      lineOnly: true,
      pendingLine: false,
    };
  }

  const citation = splitWorkspaceFileCitation(stripped);
  if (citation.hasPosition) {
    return {
      pathQuery: citation.path.trim(),
      line: citation.line,
      ...(citation.column !== undefined ? { column: citation.column } : {}),
      ...(citation.endLine !== undefined ? { endLine: citation.endLine } : {}),
      lineOnly: false,
      pendingLine: false,
    };
  }

  const trailing = TRAILING_COLON.exec(stripped);
  if (trailing) {
    return {
      pathQuery: trailing[1].trim(),
      line: null,
      lineOnly: false,
      pendingLine: true,
    };
  }

  return {
    pathQuery: stripped,
    line: null,
    lineOnly: false,
    pendingLine: false,
  };
}

/** Format a parsed line target for badges/hints, e.g. `Line 123` or `Line 123:8`. */
export function formatLineTarget(
  parsed: Pick<ParsedFileFinderQuery, "line" | "column" | "endLine">,
): string | null {
  if (parsed.line === null) return null;
  if (parsed.endLine !== undefined) return `Lines ${parsed.line}–${parsed.endLine}`;
  if (parsed.column !== undefined) return `Line ${parsed.line}:${parsed.column}`;
  return `Line ${parsed.line}`;
}

export function splitFilePath(path: string): { name: string; folder: string } {
  const slash = path.lastIndexOf("/");
  if (slash === -1) return { name: path, folder: "" };
  return { name: path.slice(slash + 1), folder: path.slice(0, slash) };
}

/** Convert sorted UTF-16 character indices on `path` into name & folder highlight ranges. */
export function splitPathIndices(
  path: string,
  indices: readonly number[],
): { labelRanges: MatchRange[]; descriptionRanges: MatchRange[] } {
  if (indices.length === 0) return { labelRanges: [], descriptionRanges: [] };
  const { folder } = splitFilePath(path);
  const nameStart = folder ? folder.length + 1 : 0;
  const labelRanges: MatchRange[] = [];
  const descriptionRanges: MatchRange[] = [];
  for (const idx of indices) {
    if (idx < 0 || idx >= path.length) continue;
    if (idx >= nameStart) {
      labelRanges.push({ start: idx - nameStart, end: idx - nameStart + 1 });
    } else if (folder && idx < folder.length) {
      descriptionRanges.push({ start: idx, end: idx + 1 });
    }
  }
  return {
    labelRanges: mergeRanges(labelRanges),
    descriptionRanges: mergeRanges(descriptionRanges),
  };
}

/** Project whole-path match ranges onto filename (`labelRanges`) and folder (`descriptionRanges`). */
function projectPathRanges(
  folder: string,
  nameRanges: readonly MatchRange[] | undefined,
  pathRanges: readonly MatchRange[] | undefined,
): { labelRanges: MatchRange[]; descriptionRanges: MatchRange[] } {
  const label: MatchRange[] = nameRanges ? [...nameRanges] : [];
  const description: MatchRange[] = [];
  if (pathRanges && pathRanges.length > 0) {
    const nameStart = folder ? folder.length + 1 : 0;
    for (const range of pathRanges) {
      if (folder && range.start < folder.length) {
        description.push({
          start: range.start,
          end: Math.min(range.end, folder.length),
        });
      }
      if (range.end > nameStart) {
        label.push({
          start: Math.max(range.start, nameStart) - nameStart,
          end: range.end - nameStart,
        });
      }
    }
  }
  return {
    labelRanges: mergeRanges(label),
    descriptionRanges: mergeRanges(description),
  };
}

/** Fast lowercased subsequence pre-check to skip obvious non-matches in huge lists. */
function quickSubsequenceCheck(lowerPath: string, lowerTokens: readonly string[]): boolean {
  for (const token of lowerTokens) {
    let pos = 0;
    for (let i = 0; i < token.length; i++) {
      const found = lowerPath.indexOf(token[i], pos);
      if (found === -1) return false;
      pos = found + 1;
    }
  }
  return true;
}

export interface RankFuzzyFilesOptions {
  limit?: number;
}

/**
 * Fuzzy-rank `paths` against `query` using QuickPick's multi-token subsequence matcher.
 *
 * Filename matches outrank directory matches; ties break by fewer path segments,
 * shorter path length, and code-unit order.
 */
export function rankFuzzyFilePaths(
  paths: readonly string[],
  query: string,
  { limit = 100 }: RankFuzzyFilesOptions = {},
): { items: FuzzyRankedFile[]; totalMatches: number } {
  const trimmed = query.trim();
  if (!trimmed) {
    const items: FuzzyRankedFile[] = paths.slice(0, limit).map((path) => {
      const { name, folder } = splitFilePath(path);
      return {
        path,
        name,
        folder,
        labelRanges: [],
        descriptionRanges: [],
      };
    });
    return { items, totalMatches: paths.length };
  }

  const tokens = tokenizeQuery(trimmed);
  if (tokens.length === 0) return { items: [], totalMatches: 0 };
  const asciiPreFilter = /^[a-zA-Z0-9._/\-\s]+$/.test(trimmed);
  const lowerTokens = asciiPreFilter
    ? trimmed
        .toLowerCase()
        .split(/\s+/)
        .filter((tok) => tok.length > 0)
    : [];

  interface ScoredEntry {
    path: string;
    name: string;
    folder: string;
    match: CandidateMatch;
    depth: number;
  }

  const scored: ScoredEntry[] = [];
  for (const path of paths) {
    if (asciiPreFilter && !quickSubsequenceCheck(path.toLowerCase(), lowerTokens)) {
      continue;
    }
    const { name, folder } = splitFilePath(path);
    const fields = prepareFields([
      { key: "name", text: name, weight: 2, matching: "fuzzy" },
      { key: "path", text: path, weight: 1, matching: "fuzzy" },
    ]);
    const match = matchCandidate(tokens, fields);
    if (!match) continue;
    scored.push({
      path,
      name,
      folder,
      match,
      depth: path.split("/").length,
    });
  }

  scored.sort(
    (left, right) =>
      compareCandidateMatches(left.match, right.match) ||
      left.depth - right.depth ||
      left.path.length - right.path.length ||
      (left.path < right.path ? -1 : left.path > right.path ? 1 : 0),
  );

  const items = scored.slice(0, limit).map((entry) => {
    const { labelRanges, descriptionRanges } = projectPathRanges(
      entry.folder,
      entry.match.ranges.name,
      entry.match.ranges.path,
    );
    return {
      path: entry.path,
      name: entry.name,
      folder: entry.folder,
      labelRanges,
      descriptionRanges,
    };
  });

  return { items, totalMatches: scored.length };
}
