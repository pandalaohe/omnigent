// Pure helpers for the client-side Office (DOCX, XLSX, PPTX) viewer.
// Kept separate from `@silurus/ooxml` so tests and callers can import these
// without touching WASM/Worker modules.

import type { ResolvedThemeMode } from "@/components/theme/themeMode";
import { FilePreviewTooLargeError } from "@/hooks/useFileContent";
import type { OfficeFormat } from "./codeViewerHelpers";

export type OfficeCjkFallback = "sc" | "tc" | "hk" | "jp" | "kr";

function parseCjkLocale(tag: string | null | undefined): OfficeCjkFallback | null {
  const trimmed = tag?.trim();
  if (!trimmed) return null;
  let locale: Intl.Locale;
  try {
    locale = new Intl.Locale(trimmed);
  } catch {
    return null;
  }
  const { language, script, region } = locale;
  if (language === "ja") {
    return !script || ["Jpan", "Hani", "Hira", "Kana"].includes(script) ? "jp" : null;
  }
  if (language === "ko") {
    return !script || ["Kore", "Hang", "Hani"].includes(script) ? "kr" : null;
  }
  if (language === "zh") {
    if (script === "Hans") return "sc";
    if (script === "Hant") return "tc";
    if (script) return null;
    if (region === "HK" || region === "MO") return "hk";
    if (region === "TW") return "tc";
    return "sc";
  }
  return null;
}

/**
 * Resolve the CJK fallback region for unqualified Han glyphs in Office files.
 *
 * Honors explicit CJK locales from `<html lang>` and `navigator.languages` /
 * `navigator.language`. When no CJK locale is configured (e.g. an English OS
 * or headless browser), defaults to `"sc"` rather than `@silurus/ooxml`'s
 * `"jp"` default so Chinese documents fall back to Simplified Chinese system
 * fonts. Authored CJK fonts, East Asian run languages, Kana, and Hangul in the
 * document still take precedence over this fallback.
 */
export function resolveOfficeCjkFallback(
  docLang: string | null | undefined = typeof document === "undefined"
    ? undefined
    : document.documentElement?.lang,
  languages: readonly string[] | undefined = typeof navigator === "undefined"
    ? undefined
    : navigator.languages,
  language: string | undefined = typeof navigator === "undefined" ? undefined : navigator.language,
): OfficeCjkFallback {
  const fromDoc = parseCjkLocale(docLang);
  if (fromDoc) return fromDoc;
  if (languages) {
    for (const candidate of languages) {
      const parsed = parseCjkLocale(candidate);
      if (parsed) return parsed;
    }
  }
  const fromLanguage = parseCjkLocale(language);
  if (fromLanguage) return fromLanguage;
  return "sc";
}

/** Concise binary-unit size label for degradation notices (e.g. "25 MiB", "31.4 MiB"). */
export function formatOfficeByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  const mib = 1024 * 1024;
  if (bytes >= mib) {
    const value = bytes / mib;
    return `${Number.isInteger(value) ? value : value.toFixed(1)} MiB`;
  }
  const kib = 1024;
  if (bytes >= kib) {
    const value = bytes / kib;
    return `${Number.isInteger(value) ? value : value.toFixed(1)} KiB`;
  }
  return `${Math.round(bytes)} B`;
}

/**
 * Format the parenthetical size limit clause for an oversized preview notice.
 * Omits the "X exceeds Y" prefix when rounding would obscure the difference
 * (for example, 25 MiB + 1 KiB rounding to "25.0 MiB" against a "25 MiB" cap).
 */
export function formatTooLargeLimitClause(limitBytes: number, actualBytes?: number): string {
  const limitLabel = formatOfficeByteSize(limitBytes);
  if (actualBytes === undefined || !Number.isFinite(actualBytes) || actualBytes <= limitBytes) {
    return `${limitLabel} limit`;
  }
  const actualLabel = formatOfficeByteSize(actualBytes);
  const [actualNum, actualUnit] = actualLabel.split(" ");
  const [limitNum, limitUnit] = limitLabel.split(" ");
  if (actualUnit === limitUnit && Number(actualNum) <= Number(limitNum)) {
    return `${limitLabel} limit`;
  }
  return `${actualLabel} exceeds ${limitLabel} limit`;
}

export function officeFormatLabel(format: OfficeFormat): string {
  switch (format) {
    case "docx":
      return "Word document";
    case "xlsx":
      return "Excel workbook";
    case "pptx":
      return "PowerPoint presentation";
  }
}

export function officeFormatShortLabel(format: OfficeFormat): string {
  return format.toUpperCase();
}

export interface OfficeViewerDeskTheme {
  background: string;
  pageShadow: string;
}

const OFFICE_DESK_THEMES: Record<ResolvedThemeMode, OfficeViewerDeskTheme> = {
  light: {
    background: "#f3f4f6",
    pageShadow: "0 1px 4px rgba(15, 23, 42, 0.12), 0 0 0 1px rgba(15, 23, 42, 0.08)",
  },
  dark: {
    background: "#16191e",
    pageShadow: "0 2px 10px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.08)",
  },
};

/** Desk background and page border shadow matching the app's light/dark theme. */
export function officeViewerDeskTheme(mode: ResolvedThemeMode): OfficeViewerDeskTheme {
  return OFFICE_DESK_THEMES[mode];
}

export interface OfficeLoadErrorInfo {
  title: string;
  detail: string;
}

interface CodedErrorShape {
  code?: unknown;
  metric?: unknown;
  limit?: unknown;
  observed?: unknown;
  details?: {
    violation?: {
      resource?: unknown;
      metric?: unknown;
      limit?: unknown;
      observed?: unknown;
    };
  };
}

/**
 * Translate a viewer load or size failure into a concise user-facing reason
 * beside the Download fallback button.
 */
export function describeOfficeLoadError(error: unknown, format: OfficeFormat): OfficeLoadErrorInfo {
  const label = officeFormatLabel(format);
  if (error instanceof FilePreviewTooLargeError) {
    const limit = formatOfficeByteSize(error.limitBytes);
    const sizePart =
      error.actualBytes !== undefined
        ? `${formatOfficeByteSize(error.actualBytes)} exceeds the ${limit} inline preview limit.`
        : `Exceeds the ${limit} inline preview limit.`;
    return {
      title: `${label} is too large to preview`,
      detail: `${sizePart} Download the file to open it locally.`,
    };
  }

  const coded = error && typeof error === "object" ? (error as CodedErrorShape) : null;
  const code = typeof coded?.code === "string" ? coded.code : null;

  switch (code) {
    case "ooxml-resource-limit": {
      const violation = coded?.details?.violation;
      const limit = typeof violation?.limit === "number" ? violation.limit : undefined;
      const metric = typeof violation?.metric === "string" ? violation.metric : "";
      const limitHint =
        limit !== undefined && metric.toLowerCase().includes("byte")
          ? ` (${formatOfficeByteSize(limit)} expanded limit)`
          : "";
      return {
        title: `${label} exceeds browser preview limits`,
        detail: `This file expands beyond the safe browser memory budget${limitHint}. Download it to open locally.`,
      };
    }
    case "ooxml-decoded-image-limit":
      return {
        title: `${label} contains oversized embedded images`,
        detail:
          "Embedded images exceed the browser preview pixel/memory budget. Download the file to open it locally.",
      };
    case "encrypted":
    case "invalid-password":
    case "unsupported-encryption":
      return {
        title: `Password-protected ${label.toLowerCase()}`,
        detail:
          "Encrypted Office documents cannot be previewed inline. Download the file to open it locally.",
      };
    case "legacy-binary-format":
      return {
        title: "Legacy binary Office format",
        detail:
          "Only modern Open XML (.docx, .xlsx, .pptx) files are previewed inline. Download the file to open it locally.",
      };
    case "not-ooxml":
      return {
        title: `Unreadable ${label.toLowerCase()}`,
        detail:
          "This file is damaged or is not a valid Office Open XML archive. Download it to inspect locally.",
      };
    case "unsupported-content":
      return {
        title: `Unsupported ${label.toLowerCase()} content`,
        detail:
          "This file uses features the inline viewer does not support. Download it to open locally.",
      };
    case "parser-crashed":
      return {
        title: `Could not render ${label.toLowerCase()}`,
        detail:
          "The browser document parser stopped while reading this file. Download it to open locally.",
      };
    default: {
      const message = error instanceof Error ? error.message.trim() : "";
      return {
        title: `Could not preview ${label.toLowerCase()}`,
        detail: message
          ? `${message} Download the file to open it locally.`
          : "Download the file to open it locally.",
      };
    }
  }
}
