import { describe, expect, it } from "vitest";
import { FilePreviewTooLargeError } from "@/hooks/useFileContent";
import {
  describeOfficeLoadError,
  formatOfficeByteSize,
  formatTooLargeLimitClause,
  officeFormatLabel,
  officeFormatShortLabel,
  officeViewerDeskTheme,
  resolveOfficeCjkFallback,
} from "./officeHelpers";

describe("resolveOfficeCjkFallback", () => {
  it("honors explicit CJK document and navigator locales", () => {
    expect(resolveOfficeCjkFallback("zh-CN", ["en-US"], "en-US")).toBe("sc");
    expect(resolveOfficeCjkFallback("zh-Hant", ["en-US"], "en-US")).toBe("tc");
    expect(resolveOfficeCjkFallback("zh-TW", ["en-US"], "en-US")).toBe("tc");
    expect(resolveOfficeCjkFallback("zh-HK", ["en-US"], "en-US")).toBe("hk");
    expect(resolveOfficeCjkFallback("zh-MO", ["en-US"], "en-US")).toBe("hk");
    expect(resolveOfficeCjkFallback("ja-JP", ["zh-CN"], "zh-CN")).toBe("jp");
    expect(resolveOfficeCjkFallback("ko-KR", ["zh-CN"], "zh-CN")).toBe("kr");
    expect(resolveOfficeCjkFallback("en", ["en-US", "zh-TW"], "en-US")).toBe("tc");
    expect(resolveOfficeCjkFallback("", [], "ja")).toBe("jp");
  });

  it("defaults to Simplified Chinese (sc) on non-CJK or invalid locales", () => {
    expect(resolveOfficeCjkFallback("en", ["en-US"], "en-US")).toBe("sc");
    expect(resolveOfficeCjkFallback("not_a_valid_locale!!!", [], "")).toBe("sc");
    expect(resolveOfficeCjkFallback(undefined, undefined, undefined)).toBe("sc");
  });
});

describe("formatOfficeByteSize", () => {
  it("formats bytes, KiB, and MiB concisely", () => {
    expect(formatOfficeByteSize(0)).toBe("0 B");
    expect(formatOfficeByteSize(-5)).toBe("0 B");
    expect(formatOfficeByteSize(512)).toBe("512 B");
    expect(formatOfficeByteSize(2048)).toBe("2 KiB");
    expect(formatOfficeByteSize(1536)).toBe("1.5 KiB");
    expect(formatOfficeByteSize(25 * 1024 * 1024)).toBe("25 MiB");
    expect(formatOfficeByteSize(Math.round(31.4 * 1024 * 1024))).toBe("31.4 MiB");
  });

  it("omits misleading rounded comparisons at the exact boundary in formatTooLargeLimitClause", () => {
    const limit = 25 * 1024 * 1024;
    expect(formatTooLargeLimitClause(limit, limit + 1024)).toBe("25 MiB limit");
    expect(formatTooLargeLimitClause(limit, 26 * 1024 * 1024)).toBe("26 MiB exceeds 25 MiB limit");
    expect(formatTooLargeLimitClause(limit, undefined)).toBe("25 MiB limit");
  });
});

describe("describeOfficeLoadError", () => {
  it("describes FilePreviewTooLargeError with actual and limit sizes", () => {
    const err = new FilePreviewTooLargeError(25 * 1024 * 1024, 32 * 1024 * 1024);
    const info = describeOfficeLoadError(err, "docx");
    expect(info.title).toContain("Word document");
    expect(info.title).toContain("too large");
    expect(info.detail).toContain("32 MiB");
    expect(info.detail).toContain("25 MiB");
  });

  it("describes typed OOXML errors cleanly", () => {
    expect(
      describeOfficeLoadError(
        {
          code: "ooxml-resource-limit",
          details: { violation: { metric: "inflatedBytes", limit: 192 * 1024 * 1024 } },
        },
        "xlsx",
      ).detail,
    ).toContain("192 MiB");

    expect(describeOfficeLoadError({ code: "ooxml-decoded-image-limit" }, "pptx").title).toContain(
      "oversized embedded images",
    );
    expect(describeOfficeLoadError({ code: "encrypted" }, "docx").title).toContain(
      "Password-protected",
    );
    expect(describeOfficeLoadError({ code: "legacy-binary-format" }, "docx").title).toContain(
      "Legacy binary",
    );
    expect(describeOfficeLoadError({ code: "not-ooxml" }, "pptx").title).toContain("Unreadable");
    expect(describeOfficeLoadError({ code: "parser-crashed" }, "xlsx").detail).toContain(
      "Download",
    );
    expect(describeOfficeLoadError(new Error("boom"), "docx").detail).toContain("boom");
  });
});

describe("officeFormatLabel / officeViewerDeskTheme", () => {
  it("returns user-facing format labels and explicit light/dark desk colors", () => {
    expect(officeFormatLabel("docx")).toBe("Word document");
    expect(officeFormatLabel("xlsx")).toBe("Excel workbook");
    expect(officeFormatLabel("pptx")).toBe("PowerPoint presentation");
    expect(officeFormatShortLabel("pptx")).toBe("PPTX");
    expect(officeViewerDeskTheme("light").background).toBe("#f3f4f6");
    expect(officeViewerDeskTheme("dark").background).toBe("#16191e");
  });
});
