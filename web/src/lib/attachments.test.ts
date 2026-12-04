// @vitest-environment node
import { describe, expect, it } from "vitest";
import {
  ATTACHMENT_SIZE_LIMITS_MB,
  attachmentAccept,
  attachmentFilename,
  attachmentKey,
  classifyAttachment,
  validateAttachments,
} from "./attachments";

function makeFile(name: string, type: string, bytes = 10): File {
  return new File([new Uint8Array(bytes)], name, { type });
}

const MB = 1024 * 1024;

describe("attachmentFilename", () => {
  it.each(["screenshot.png", "notes.txt", "report.pdf"])("preserves the name %s", (name) => {
    expect(attachmentFilename(makeFile(name, ""))).toBe(name);
  });

  it("uses the upload filename for an unnamed clipboard image without renaming the File", () => {
    const file = makeFile("", "image/png");
    expect(attachmentFilename(file)).toBe("image.png");
    expect(file.name).toBe("");
  });
});

describe("attachmentKey", () => {
  it("is stable per File object and distinct for equivalent files", () => {
    const first = makeFile("a.png", "image/png");
    const second = makeFile("a.png", "image/png");

    expect(attachmentKey(first)).toBe(attachmentKey(first));
    expect(attachmentKey(first)).not.toBe(attachmentKey(second));
  });
});

describe("classifyAttachment", () => {
  it("classifies images by MIME", () => {
    expect(classifyAttachment(makeFile("a.png", "image/png"))).toBe("image");
    expect(classifyAttachment(makeFile("a.jpg", "image/jpeg"))).toBe("image");
    expect(classifyAttachment(makeFile("a.gif", ""))).toBe("image");
  });

  it("classifies PDF by MIME or extension", () => {
    expect(classifyAttachment(makeFile("a.pdf", "application/pdf"))).toBe("pdf");
    // Some browsers report an empty type for PDFs — fall back to extension.
    expect(classifyAttachment(makeFile("a.pdf", ""))).toBe("pdf");
  });

  it("classifies text/code, including code files with empty/wrong MIME", () => {
    expect(classifyAttachment(makeFile("a.txt", "text/plain"))).toBe("text");
    expect(classifyAttachment(makeFile("a.json", "application/json"))).toBe("text");
    // .ts reports video/mp2t in some browsers; extension wins.
    expect(classifyAttachment(makeFile("a.ts", "video/mp2t"))).toBe("text");
    expect(classifyAttachment(makeFile("main.rs", ""))).toBe("text");
    expect(classifyAttachment(makeFile("notebook.ipynb", ""))).toBe("text");
    expect(classifyAttachment(makeFile("data.tsv", ""))).toBe("text");
    // Windows/Excel tags .csv as application/vnd.ms-excel — extension wins.
    expect(classifyAttachment(makeFile("data.csv", "application/vnd.ms-excel"))).toBe("text");
  });

  it("classifies archives, Office documents and databases as files", () => {
    const pptx = "application/vnd.openxmlformats-officedocument.presentationml.presentation";
    expect(classifyAttachment(makeFile("deck.pptx", pptx))).toBe("file");
    expect(classifyAttachment(makeFile("a.zip", "application/zip"))).toBe("file");
    // Office files are zip containers, so the browser often mislabels them.
    expect(classifyAttachment(makeFile("report.docx", "application/zip"))).toBe("file");
    expect(classifyAttachment(makeFile("sheet.xlsx", "application/octet-stream"))).toBe("file");
    expect(classifyAttachment(makeFile("app.sqlite3", ""))).toBe("file");
    // The extension wins over a text MIME, matching the server.
    expect(classifyAttachment(makeFile("a.zip", "text/plain"))).toBe("file");
  });

  it("classifies every other type as a by-path file", () => {
    expect(classifyAttachment(makeFile("a.bin", "application/octet-stream"))).toBe("file");
    expect(classifyAttachment(makeFile("a.mp4", "video/mp4"))).toBe("file");
    expect(classifyAttachment(makeFile("song.mp3", "audio/mpeg"))).toBe("file");
    expect(classifyAttachment(makeFile("noext", ""))).toBe("file");
  });

  it.each([
    ["clip.MP4", "video/mp4"],
    ["Screen Recording.mov", "video/quicktime"],
    ["Screen Recording.MOV", ""],
    ["demo.webm", "video/webm"],
    ["clip.mp4", "application/octet-stream"],
    ["clip.mov", "text/plain"],
  ])("delivers the video %s (%s) as a file", (name, mime) => {
    expect(classifyAttachment(makeFile(name, mime))).toBe("file");
    expect(
      classifyAttachment(makeFile(name, mime), { extensions: [".zip"], all_types: true }),
    ).toBe("file");
    expect(
      classifyAttachment(makeFile(name, mime), { extensions: [], all_types: false }),
    ).toBeNull();
  });

  it("recognizes a text/code extension the MIME mislabels", () => {
    // .csv tagged as an office MIME still uses the text size limit.
    expect(classifyAttachment(makeFile("data.csv", "application/vnd.ms-excel"))).toBe("text");
  });

  it("follows the server's filesystem attachment policy", () => {
    const allTypes = { extensions: [".zip"], all_types: true };
    // Inline types stay inline; anything else becomes a file.
    expect(classifyAttachment(makeFile("notes.txt", "text/plain"), allTypes)).toBe("text");
    expect(classifyAttachment(makeFile("a.png", "image/png"), allTypes)).toBe("image");
    expect(classifyAttachment(makeFile("trace.gz", "application/gzip"), allTypes)).toBe("file");
    expect(classifyAttachment(makeFile("site.har", ""), allTypes)).toBe("file");

    // A listed extension is a file even when it would otherwise be text.
    const logs = { extensions: [".log"], all_types: false };
    expect(classifyAttachment(makeFile("big.log", "text/plain"), logs)).toBe("file");
    // A list replaces the defaults.
    expect(classifyAttachment(makeFile("a.zip", "application/zip"), logs)).toBeNull();
    // An excluded default type stays refused when the browser labels it as text.
    expect(classifyAttachment(makeFile("a.zip", "text/plain"), logs)).toBeNull();
    const none = { extensions: [], all_types: false };
    expect(classifyAttachment(makeFile("a.zip", "text/plain"), none)).toBeNull();
  });
});

describe("attachmentAccept", () => {
  it("lists inline types plus the policy's filesystem extensions", () => {
    expect(attachmentAccept()).toBeUndefined();
    expect(
      attachmentAccept({
        extensions: [".zip", ".docx", ".xlsx", ".pptx", ".db", ".sqlite", ".sqlite3"],
        all_types: false,
      }),
    ).toBe(
      "image/*,application/pdf,text/*,application/json,.tsv,.zip,.docx,.xlsx,.pptx,.db,.sqlite,.sqlite3",
    );
    expect(attachmentAccept({ extensions: [".gz"], all_types: false })).toBe(
      "image/*,application/pdf,text/*,application/json,.tsv,.gz",
    );
    expect(attachmentAccept({ extensions: [".zip"], all_types: true })).toBeUndefined();
  });

  it("names .tsv, which the text/* wildcard does not cover in every browser", () => {
    // A browser that maps .tsv to no MIME greys it out in the OS picker, so
    // the filter must name it even though .csv needs no entry.
    expect(attachmentAccept({ extensions: [".gz"], all_types: false })?.split(",")).toContain(
      ".tsv",
    );
  });
});

describe("validateAttachments", () => {
  it("accepts supported files within their size limit", () => {
    const files = [
      makeFile("a.png", "image/png"),
      makeFile("a.pdf", "application/pdf"),
      makeFile("clip.mp4", "video/mp4"),
      makeFile("Screen Recording.mov", "video/quicktime"),
      makeFile("demo.webm", "video/webm"),
    ];
    const { accepted, errors } = validateAttachments(files);
    expect(accepted).toEqual(files);
    expect(errors).toHaveLength(0);
  });

  it("accepts a video as a by-path file", () => {
    const clip = makeFile("clip.mp4", "video/mp4");
    const { accepted, errors } = validateAttachments([clip]);
    expect(accepted).toEqual([clip]);
    expect(errors).toHaveLength(0);
  });

  it("names the types the server accepts when rejecting", () => {
    const clip = [makeFile("clip.mp4", "video/mp4")];
    expect(
      validateAttachments(clip, {
        extensions: [".zip", ".docx", ".xlsx", ".pptx", ".db", ".sqlite", ".sqlite3"],
        all_types: false,
      }).errors[0],
    ).toContain(".db, .docx, .pptx, .sqlite, .sqlite3, .xlsx, .zip files");
    expect(
      validateAttachments(clip, { extensions: [".har", ".gz"], all_types: false }).errors[0],
    ).toContain("only images, PDF, text/code, and .gz, .har files are supported");
    expect(validateAttachments(clip, { extensions: [], all_types: false }).errors[0]).toContain(
      "only images, PDF, and text/code files are supported",
    );
  });

  it("accepts other files under the file limit when the server allows all types", () => {
    const trace = makeFile("trace.gz", "application/gzip", 30 * MB);
    expect(
      validateAttachments([trace], { extensions: [".zip"], all_types: false }).accepted,
    ).toHaveLength(0);
    const { accepted, errors } = validateAttachments([trace], {
      extensions: [".zip"],
      all_types: true,
    });
    expect(accepted).toEqual([trace]);
    expect(errors).toHaveLength(0);
  });

  it.each(["bundle.zip", "clip.mp4", "Screen Recording.mov", "demo.webm"])(
    "accepts %s up to the file limit",
    (name) => {
      const file = makeFile(name, "application/octet-stream", ATTACHMENT_SIZE_LIMITS_MB.file * MB);
      const { accepted, errors } = validateAttachments([file]);
      expect(accepted).toEqual([file]);
      expect(errors).toHaveLength(0);
    },
  );

  it.each(["bundle.zip", "clip.mp4", "Screen Recording.mov", "demo.webm"])(
    "rejects %s over the file limit",
    (name) => {
      const huge = makeFile(
        name,
        "application/octet-stream",
        ATTACHMENT_SIZE_LIMITS_MB.file * MB + 1,
      );
      const { accepted, errors } = validateAttachments([huge]);
      expect(accepted).toHaveLength(0);
      expect(errors[0]).toContain("too large");
    },
  );

  it("rejects files over their per-type size limit", () => {
    const bigImage = makeFile("huge.png", "image/png", ATTACHMENT_SIZE_LIMITS_MB.image * MB + 1);
    const { accepted, errors } = validateAttachments([bigImage]);
    expect(accepted).toHaveLength(0);
    expect(errors[0]).toContain("too large");
  });

  it("caps non-compressible images (SVG) at the smaller limit", () => {
    // Under 5 MB: accepted. A raster PNG the same size would be fine too, but
    // SVG can't be compressed server-side, so it keeps the small cap.
    const smallSvg = makeFile("icon.svg", "image/svg+xml", 4 * MB);
    expect(validateAttachments([smallSvg]).accepted).toHaveLength(1);

    // Between the SVG cap (5 MB) and the raster image cap (50 MB): rejected.
    const bigSvg = makeFile("big.svg", "image/svg+xml", 6 * MB);
    const { accepted, errors } = validateAttachments([bigSvg]);
    expect(accepted).toHaveLength(0);
    expect(errors[0]).toContain("too large");
  });

  it("partitions a mixed batch into accepted + errors", () => {
    const ok = makeFile("a.png", "image/png");
    const zip = makeFile("a.zip", "application/zip");
    const video = makeFile("a.mp4", "video/mp4");
    const tooBig = makeFile("big.pdf", "application/pdf", ATTACHMENT_SIZE_LIMITS_MB.pdf * MB + 1);
    const { accepted, errors } = validateAttachments([ok, zip, video, tooBig]);
    expect(accepted).toEqual([ok, zip, video]);
    expect(errors).toHaveLength(1);
  });

  it("uses the server-published limits when given", () => {
    const oversizedClip = makeFile("clip.mp4", "video/mp4", 30 * MB);
    const { accepted, errors } = validateAttachments([oversizedClip], { file_bytes: 10 * MB });
    expect(accepted).toHaveLength(0);
    expect(errors[0]).toContain("clip.mp4");
    expect(errors[0]).toContain("10 MB");
  });

  it("allows a compressible image above the fallback when the server raises its cap", () => {
    const image = makeFile("large.png", "image/png");
    Object.defineProperty(image, "size", { value: 51 * MB });
    expect(validateAttachments([image]).accepted).toHaveLength(0);
    expect(validateAttachments([image], { image_bytes: 64 * MB }).accepted).toEqual([image]);
  });

  it("defers GIF image/file caps to the server when file_bytes is omitted, and enforces unified file_bytes when set", () => {
    const gif = makeFile("moving.gif", "", 20);
    const legacyLimits = { image_bytes: 1, upload_bytes: 20 };
    expect(validateAttachments([gif], legacyLimits).accepted).toEqual([gif]);
    expect(
      validateAttachments([makeFile("moving.gif", "image/gif", 21)], legacyLimits).accepted,
    ).toEqual([]);

    const unifiedLimits = {
      image_bytes: 1,
      file_bytes: 25,
      upload_bytes: 100,
      oversize_to_filesystem: true,
    };
    expect(validateAttachments([gif], unifiedLimits).accepted).toEqual([gif]);
    expect(
      validateAttachments([makeFile("moving.gif", "image/gif", 26)], unifiedLimits).accepted,
    ).toEqual([]);
  });

  it("uses the unified file_bytes cap across PDF, text, image, and SVG when filesystem delivery is allowed", () => {
    const limits = {
      file_bytes: 500 * MB,
      upload_bytes: 2 * 1024 * MB,
      image_bytes: 50 * MB,
      uncompressed_image_bytes: 5 * MB,
      pdf_bytes: 20 * MB,
      text_bytes: 10 * MB,
      oversize_to_filesystem: true,
    };
    const bigPdf = makeFile("manual.pdf", "application/pdf");
    Object.defineProperty(bigPdf, "size", { value: 100 * MB });
    const bigText = makeFile("dump.txt", "text/plain");
    Object.defineProperty(bigText, "size", { value: 100 * MB });
    const bigPng = makeFile("raw.png", "image/png");
    Object.defineProperty(bigPng, "size", { value: 100 * MB });
    const bigSvg = makeFile("diagram.svg", "image/svg+xml");
    Object.defineProperty(bigSvg, "size", { value: 20 * MB });
    const tooBigPdf = makeFile("huge.pdf", "application/pdf");
    Object.defineProperty(tooBigPdf, "size", { value: 501 * MB });

    const { accepted, errors } = validateAttachments(
      [bigPdf, bigText, bigPng, bigSvg, tooBigPdf],
      { extensions: [".zip"], all_types: true },
      limits,
    );
    expect(accepted).toEqual([bigPdf, bigText, bigPng, bigSvg]);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("huge.pdf");
    expect(errors[0]).toContain("500 MB");

    // When filesystem delivery is turned off by policy, the inline cap still bounds the composer.
    const inlineOnly = validateAttachments([bigPdf], { extensions: [], all_types: false }, limits);
    expect(inlineOnly.accepted).toHaveLength(0);
    expect(inlineOnly.errors[0]).toContain("20 MB");

    // Animated GIFs still honor the per-file cap when filesystem routing is off.
    const bigGif = makeFile("loop.gif", "image/gif");
    Object.defineProperty(bigGif, "size", { value: 100 * MB });
    const hugeGif = makeFile("huge.gif", "image/gif");
    Object.defineProperty(hugeGif, "size", { value: 501 * MB });
    const inlineGif = validateAttachments(
      [bigGif, hugeGif],
      { extensions: [], all_types: false },
      limits,
    );
    expect(inlineGif.accepted).toEqual([bigGif]);
    expect(inlineGif.errors).toHaveLength(1);
    expect(inlineGif.errors[0]).toContain("huge.gif");
    expect(inlineGif.errors[0]).toContain("500 MB");

    // Older servers omit oversize_to_filesystem even when publishing file_bytes,
    // so PDFs remain capped by pdf_bytes rather than being accepted up to file_bytes.
    const { oversize_to_filesystem: _omitted, ...legacyLimits } = limits;
    const legacyPdf = validateAttachments(
      [bigPdf],
      { extensions: [".zip"], all_types: true },
      legacyLimits,
    );
    expect(legacyPdf.accepted).toHaveLength(0);
    expect(legacyPdf.errors[0]).toContain("20 MB");
  });

  it("treats a null limit as unlimited for that category", () => {
    // A video far over the fixed 50 MB ceiling still passes when the server
    // publishes no per-file cap and the upload-request cap does not bound it.
    const clip = makeFile("clip.mp4", "video/mp4", 4 * 1024 * MB);
    const { accepted, errors } = validateAttachments([clip], {
      file_bytes: null,
      upload_bytes: null,
    });
    expect(accepted).toEqual([clip]);
    expect(errors).toHaveLength(0);
  });

  it("applies whichever of the upload and category caps is smaller", () => {
    const pdf = makeFile("report.pdf", "application/pdf", 8 * MB);
    // pdf_bytes alone would admit it; the 5 MB request cap wins.
    const { accepted, errors } = validateAttachments([pdf], {
      pdf_bytes: 20 * MB,
      upload_bytes: 5 * MB,
    });
    expect(accepted).toHaveLength(0);
    expect(errors[0]).toContain("5 MB");
  });

  it("checks nothing when every published limit is null", () => {
    const huge = makeFile("clip.mp4", "video/mp4", 900 * MB);
    const { accepted, errors } = validateAttachments([huge], {
      upload_bytes: null,
      file_bytes: null,
      image_bytes: null,
      uncompressed_image_bytes: null,
      pdf_bytes: null,
      text_bytes: null,
    });
    expect(accepted).toEqual([huge]);
    expect(errors).toHaveLength(0);
  });
});
