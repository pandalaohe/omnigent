import {
  type CandidateMatch,
  type FoldedText,
  type MatchRange,
  MatchClass,
  type QueryToken,
  compareCandidateMatches,
  foldText,
  matchCandidate,
  mergeRanges,
  prepareFields,
  tokenizeQuery,
} from "@/components/ui/quick-pick/match";
import type { PromptSnippet } from "@/lib/promptSnippetPreferences";

export type PromptSnippetMatchTier = 0 | 1 | 2 | 3 | 4;

export interface RankedPromptSnippet {
  snippet: PromptSnippet;
  /**
   * 0 = unfiltered list (empty query)
   * 1 = exact abbreviation match
   * 2 = abbreviation prefix match
   * 3 = abbreviation substring / fuzzy match
   * 4 = title / body match (exact, prefix, substring, or zsh-like fuzzy)
   */
  tier: PromptSnippetMatchTier;
  score: CandidateMatch | null;
  abbrRanges: MatchRange[];
  titleRanges: MatchRange[];
  bodyRanges: MatchRange[];
}

const DISPLAY_TITLE_LIMIT = 80;

function compactLines(content: string): string[] {
  return content
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function snippetDisplayTitle(snippet: Pick<PromptSnippet, "title" | "content">): string {
  const explicit = snippet.title?.trim();
  if (explicit) return explicit;
  const firstLine = compactLines(snippet.content)[0] ?? snippet.content.trim();
  if (firstLine.length <= DISPLAY_TITLE_LIMIT) return firstLine;
  return `${firstLine.slice(0, DISPLAY_TITLE_LIMIT - 1)}…`;
}

export function snippetPreviewBody(snippet: Pick<PromptSnippet, "title" | "content">): string {
  const lines = compactLines(snippet.content);
  const explicit = snippet.title?.trim();
  if (explicit) {
    const joined = lines.join(" ");
    return joined === explicit ? "" : joined;
  }
  const firstLine = lines[0] ?? "";
  if (firstLine.length > DISPLAY_TITLE_LIMIT) {
    return lines.join(" ");
  }
  return lines.slice(1).join(" ");
}

interface SegmentMatch {
  segmentIndex: number;
  endChar: number;
  matchClass: number;
  penalty: number;
  ranges: MatchRange[];
}

function sourceRange(folded: FoldedText, firstChar: number, lastChar: number): MatchRange {
  const end = folded.characters[lastChar]!;
  return {
    start: folded.characters[firstChar]!.sourceOffset,
    end: end.sourceOffset + end.sourceLength,
  };
}

function findSegmentCandidatesForToken(
  folded: FoldedText,
  tokenValues: readonly string[],
  segmentIndex: number,
  minChar: number,
): SegmentMatch[] {
  const target = folded.values;
  const tLen = tokenValues.length;
  if (tLen === 0 || target.length - minChar < tLen) return [];

  let contig: SegmentMatch | null = null;
  for (let i = minChar; i <= target.length - tLen; i++) {
    let matched = true;
    for (let j = 0; j < tLen; j++) {
      if (target[i + j] !== tokenValues[j]) {
        matched = false;
        break;
      }
    }
    if (matched) {
      const exact = minChar === 0 && i === 0 && tLen === target.length;
      const prefix = i === 0;
      contig = {
        segmentIndex,
        endChar: i + tLen,
        matchClass: exact ? MatchClass.exact : prefix ? MatchClass.prefix : MatchClass.substring,
        penalty: i,
        ranges: [sourceRange(folded, i, i + tLen - 1)],
      };
      break;
    }
  }

  let subseq: SegmentMatch | null = null;
  const indices: number[] = [];
  let cursor = minChar;
  for (const ch of tokenValues) {
    let found = -1;
    for (let i = cursor; i < target.length; i++) {
      if (target[i] === ch) {
        found = i;
        break;
      }
    }
    if (found === -1) {
      cursor = -1;
      break;
    }
    indices.push(found);
    cursor = found + 1;
  }
  if (cursor !== -1 && indices.length > 0) {
    subseq = {
      segmentIndex,
      endChar: indices[indices.length - 1]! + 1,
      matchClass: MatchClass.subsequence,
      penalty: indices[indices.length - 1]! - indices[0]!,
      ranges: mergeRanges(indices.map((idx) => sourceRange(folded, idx, idx))),
    };
  }

  if (contig && subseq && subseq.endChar < contig.endChar) {
    return [contig, subseq];
  }
  if (contig) return [contig];
  if (subseq) return [subseq];
  return [];
}

type SearchSegmentKind = "abbr" | "explicitTitle" | "fullBody";

function mapContentRangeToPreview(
  range: MatchRange,
  explicitTitle: boolean,
  firstLineLen: number,
  truncatedFirstLine: boolean,
  titleRanges: MatchRange[],
  bodyRanges: MatchRange[],
): void {
  if (explicitTitle) {
    bodyRanges.push(range);
    return;
  }
  if (truncatedFirstLine) {
    bodyRanges.push(range);
    const titleCap = DISPLAY_TITLE_LIMIT - 1;
    if (range.start < titleCap) {
      titleRanges.push({ start: range.start, end: Math.min(range.end, titleCap) });
    }
    return;
  }
  if (range.start < firstLineLen) {
    titleRanges.push({ start: range.start, end: Math.min(range.end, firstLineLen) });
  }
  const restOffset = firstLineLen + 1;
  if (range.end > restOffset) {
    bodyRanges.push({
      start: Math.max(0, range.start - restOffset),
      end: range.end - restOffset,
    });
  }
}

function matchMultiTokenOrdered(
  snippet: PromptSnippet,
  tokens: readonly QueryToken[],
): {
  score: CandidateMatch;
  abbrRanges: MatchRange[];
  titleRanges: MatchRange[];
  bodyRanges: MatchRange[];
} | null {
  const abbrText = snippet.abbreviation ?? "";
  const explicitTitle = snippet.title?.trim() ?? "";
  const lines = compactLines(snippet.content);
  const fullContent = lines.join(" ");
  const firstLine = lines[0] ?? snippet.content.trim();
  const truncatedFirstLine = !explicitTitle && firstLine.length > DISPLAY_TITLE_LIMIT;

  const segments: { kind: SearchSegmentKind; folded: FoldedText }[] = [];
  if (abbrText) segments.push({ kind: "abbr", folded: foldText(abbrText) });
  if (explicitTitle) segments.push({ kind: "explicitTitle", folded: foldText(explicitTitle) });
  if (fullContent && fullContent !== explicitTitle) {
    segments.push({ kind: "fullBody", folded: foldText(fullContent) });
  }

  const solveFrom = (
    tokenIdx: number,
    minSegIdx: number,
    minChar: number,
  ): SegmentMatch[] | null => {
    if (tokenIdx >= tokens.length) return [];
    const token = tokens[tokenIdx]!;
    if (token.length === 0) return solveFrom(tokenIdx + 1, minSegIdx, minChar);
    for (let s = minSegIdx; s < segments.length; s++) {
      const startChar = s === minSegIdx ? minChar : 0;
      const candidates = findSegmentCandidatesForToken(segments[s]!.folded, token, s, startChar);
      for (const candidate of candidates) {
        const rest = solveFrom(tokenIdx + 1, candidate.segmentIndex, candidate.endChar);
        if (rest !== null) return [candidate, ...rest];
      }
    }
    return null;
  };

  const matchedSequence = solveFrom(0, 0, 0);
  if (!matchedSequence || matchedSequence.length === 0) return null;

  let worstClass: number = MatchClass.exact;
  let classTotal = 0;
  let penalty = 0;
  let maxWeight = 1;

  const abbrRanges: MatchRange[] = [];
  const titleRanges: MatchRange[] = [];
  const bodyRanges: MatchRange[] = [];

  for (const matched of matchedSequence) {
    worstClass = Math.max(worstClass, matched.matchClass);
    classTotal += matched.matchClass;
    penalty += matched.penalty;

    const segKind = segments[matched.segmentIndex]!.kind;
    if (segKind === "abbr") {
      maxWeight = Math.max(maxWeight, 100);
      abbrRanges.push(...matched.ranges);
    } else if (segKind === "explicitTitle") {
      maxWeight = Math.max(maxWeight, 10);
      titleRanges.push(...matched.ranges);
    } else {
      for (const range of matched.ranges) {
        mapContentRangeToPreview(
          range,
          Boolean(explicitTitle),
          firstLine.length,
          truncatedFirstLine,
          titleRanges,
          bodyRanges,
        );
      }
    }
  }

  return {
    score: {
      wholeQuery: true,
      worstClass,
      classTotal,
      penalty,
      weight: maxWeight,
      ranges: {
        abbr: mergeRanges(abbrRanges),
        title: mergeRanges(titleRanges),
        body: mergeRanges(bodyRanges),
      },
    },
    abbrRanges: mergeRanges(abbrRanges),
    titleRanges: mergeRanges(titleRanges),
    bodyRanges: mergeRanges(bodyRanges),
  };
}

export function rankPromptSnippets(
  snippets: readonly PromptSnippet[],
  query: string,
): RankedPromptSnippet[] {
  const trimmed = query.trim();
  if (!trimmed) {
    return snippets.map((snippet) => ({
      snippet,
      tier: 0,
      score: null,
      abbrRanges: [],
      titleRanges: [],
      bodyRanges: [],
    }));
  }

  const tokens = tokenizeQuery(trimmed);
  if (tokens.length === 0) {
    return snippets.map((snippet) => ({
      snippet,
      tier: 0,
      score: null,
      abbrRanges: [],
      titleRanges: [],
      bodyRanges: [],
    }));
  }

  const ranked: RankedPromptSnippet[] = [];

  for (const snippet of snippets) {
    const titleText = snippetDisplayTitle(snippet);
    const bodyText = snippetPreviewBody(snippet);
    const abbrText = snippet.abbreviation ?? "";

    if (tokens.length === 1) {
      if (abbrText) {
        const abbrPrepared = prepareFields([
          { key: "abbr", text: abbrText, weight: 100, matching: "fuzzy" },
        ]);
        const abbrMatch = matchCandidate(tokens, abbrPrepared);
        if (abbrMatch) {
          const tier: PromptSnippetMatchTier =
            abbrMatch.worstClass === MatchClass.exact
              ? 1
              : abbrMatch.worstClass === MatchClass.prefix
                ? 2
                : 3;
          ranked.push({
            snippet,
            tier,
            score: abbrMatch,
            abbrRanges: abbrMatch.ranges.abbr ?? [],
            titleRanges: [],
            bodyRanges: [],
          });
          continue;
        }
      }

      const explicitTitle = snippet.title?.trim() ?? "";
      const lines = compactLines(snippet.content);
      const firstLine = lines[0] ?? snippet.content.trim();
      const truncatedFirstLine = !explicitTitle && firstLine.length > DISPLAY_TITLE_LIMIT;

      const fields = prepareFields([
        ...(abbrText
          ? [{ key: "abbr", text: abbrText, weight: 100, matching: "fuzzy" as const }]
          : []),
        ...(titleText && !truncatedFirstLine
          ? [{ key: "title", text: titleText, weight: 10, matching: "fuzzy" as const }]
          : []),
        ...(bodyText
          ? [{ key: "body", text: bodyText, weight: 1, matching: "fuzzy" as const }]
          : []),
      ]);
      const match = matchCandidate(tokens, fields);
      if (!match) continue;

      let titleRanges = match.ranges.title ?? [];
      const bodyRanges = match.ranges.body ?? [];
      if (truncatedFirstLine && titleRanges.length === 0 && bodyRanges.length > 0) {
        const mappedTitle: MatchRange[] = [];
        for (const r of bodyRanges) {
          if (r.start < DISPLAY_TITLE_LIMIT - 1) {
            mappedTitle.push({ start: r.start, end: Math.min(r.end, DISPLAY_TITLE_LIMIT - 1) });
          }
        }
        titleRanges = mergeRanges(mappedTitle);
      }

      ranked.push({
        snippet,
        tier: 4,
        score: match,
        abbrRanges: match.ranges.abbr ?? [],
        titleRanges,
        bodyRanges,
      });
      continue;
    }

    const ordered = matchMultiTokenOrdered(snippet, tokens);
    if (!ordered) continue;
    ranked.push({
      snippet,
      tier: 4,
      score: ordered.score,
      abbrRanges: ordered.abbrRanges,
      titleRanges: ordered.titleRanges,
      bodyRanges: ordered.bodyRanges,
    });
  }

  ranked.sort((first, second) => {
    if (first.tier !== second.tier) return first.tier - second.tier;
    if (first.score && second.score) {
      const scoreOrder = compareCandidateMatches(first.score, second.score);
      if (scoreOrder !== 0) return scoreOrder;
    }
    return second.snippet.updatedAt - first.snippet.updatedAt;
  });

  return ranked;
}
