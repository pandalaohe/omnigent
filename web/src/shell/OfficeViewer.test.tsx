import { readFileSync } from "node:fs";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as fileContentModule from "@/hooks/useFileContent";
import { OfficeViewer } from "./OfficeViewer";

interface MockOfficeInstance {
  kind: "docx" | "xlsx" | "pptx";
  opts: Record<string, unknown>;
  load: ReturnType<typeof vi.fn>;
  destroy: ReturnType<typeof vi.fn>;
  zoomIn: ReturnType<typeof vi.fn>;
  zoomOut: ReturnType<typeof vi.fn>;
  fitWidth: ReturnType<typeof vi.fn>;
  getScale: ReturnType<typeof vi.fn>;
  findText: ReturnType<typeof vi.fn>;
  findNext: ReturnType<typeof vi.fn>;
  findPrev: ReturnType<typeof vi.fn>;
  clearFind: ReturnType<typeof vi.fn>;
  scrollToPage?: ReturnType<typeof vi.fn>;
  scrollToSlide?: ReturnType<typeof vi.fn>;
  pageCount: number;
  slideCount: number;
  sheetCount: number;
  sheetIndex: number;
  partFailures: unknown[];
}

const mocks = vi.hoisted(() => {
  const downloadWorkspaceFile = vi.fn(() => Promise.resolve());
  const isMobile = { value: false };
  const lastOpts: Record<string, unknown>[] = [];
  const instances: MockOfficeInstance[] = [];
  let nextLoadBehavior: (() => Promise<void>) | null = null;

  function makeMockViewer(kind: "docx" | "xlsx" | "pptx", opts: Record<string, unknown>) {
    lastOpts.push(opts);
    const inst: MockOfficeInstance = {
      kind,
      opts,
      load: vi.fn(async () => {
        if (nextLoadBehavior) {
          const fn = nextLoadBehavior;
          nextLoadBehavior = null;
          await fn();
        }
      }),
      destroy: vi.fn(),
      zoomIn: vi.fn(),
      zoomOut: vi.fn(),
      fitWidth: vi.fn(),
      getScale: vi.fn(() => 1.25),
      findText: vi.fn(async () => [{ matchIndex: 0 }, { matchIndex: 1 }, { matchIndex: 2 }]),
      // Return index 2 (not 1) so the test proves reported matchIndex overrides +1 arithmetic.
      findNext: vi.fn(async () => ({ matchIndex: 2 })),
      findPrev: vi.fn(async () => ({ matchIndex: 0 })),
      clearFind: vi.fn(),
      scrollToPage: kind === "docx" ? vi.fn() : undefined,
      scrollToSlide: kind === "pptx" ? vi.fn() : undefined,
      pageCount: 3,
      slideCount: 4,
      sheetCount: 2,
      sheetIndex: 0,
      partFailures: [] as unknown[],
    };
    instances.push(inst);
    return inst;
  }

  return {
    downloadWorkspaceFile,
    isMobile,
    lastOpts,
    instances,
    setNextLoadBehavior(fn: (() => Promise<void>) | null) {
      nextLoadBehavior = fn;
    },
    makeMockViewer,
  };
});

vi.mock("@/hooks/useFileContent", async (importOriginal) => {
  const actual = await importOriginal<typeof fileContentModule>();
  return {
    ...actual,
    downloadWorkspaceFile: mocks.downloadWorkspaceFile,
  };
});

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => mocks.isMobile.value,
}));

vi.mock("@/components/theme/useResolvedThemeMode", () => ({
  useResolvedThemeMode: () => "light",
}));

vi.mock("@silurus/ooxml/docx", () => ({
  DocxScrollViewer: vi.fn(function (_el: HTMLElement, opts: Record<string, unknown>) {
    return mocks.makeMockViewer("docx", opts);
  }),
}));

vi.mock("@silurus/ooxml/pptx", () => ({
  PptxScrollViewer: vi.fn(function (_el: HTMLElement, opts: Record<string, unknown>) {
    return mocks.makeMockViewer("pptx", opts);
  }),
}));

vi.mock("@silurus/ooxml/xlsx", () => ({
  XlsxViewer: vi.fn(function (_el: HTMLElement, opts: Record<string, unknown>) {
    return mocks.makeMockViewer("xlsx", opts);
  }),
}));

describe("OfficeViewer", () => {
  beforeEach(() => {
    mocks.lastOpts.length = 0;
    mocks.instances.length = 0;
    mocks.downloadWorkspaceFile.mockClear();
    mocks.isMobile.value = false;
    mocks.setNextLoadBehavior(null);
  });

  afterEach(cleanup);

  it("loads DOCX offline with hyperlinks disabled, wires page/zoom/find, and destroys on unmount", async () => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    const { unmount } = render(
      <OfficeViewer conversationId="conv_1" path="docs/report.docx" blob={blob} />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("office-page-indicator")).toHaveTextContent("1 / 3"),
    );
    expect(screen.getByTestId("office-zoom-label")).toHaveTextContent("125%");

    const opts = mocks.lastOpts[0];
    expect(opts.fonts).toBeUndefined();
    expect(opts.useGoogleFonts).toBeUndefined();
    expect(opts.cjkFallback).toBe("sc");
    expect(opts.enableTextSelection).toBe(true);
    expect(opts.enableHyperlinks).toBe(false);

    const viewer = mocks.instances[0];
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(viewer.scrollToPage).toHaveBeenCalledWith(1);

    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(viewer.zoomIn).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Zoom out" }));
    expect(viewer.zoomOut).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Fit width" }));
    expect(viewer.fitWidth).toHaveBeenCalledTimes(1);

    // Open in-document search and verify reported matchIndex + safe rejection handling.
    fireEvent.click(screen.getByRole("button", { name: "Find in document" }));
    const findBar = screen.getByTestId("office-find-bar");
    const input = within(findBar).getByPlaceholderText("Find in document…");
    fireEvent.change(input, { target: { value: "预算" } });
    await waitFor(() => expect(viewer.findText).toHaveBeenCalledWith("预算"));
    expect(within(findBar).getByText("1 / 3")).toBeInTheDocument();
    fireEvent.click(within(findBar).getByRole("button", { name: "Next match" }));
    await waitFor(() => expect(viewer.findNext).toHaveBeenCalledTimes(1));
    expect(within(findBar).getByText("3 / 3")).toBeInTheDocument();

    viewer.findPrev.mockRejectedValueOnce(new Error("cancelled"));
    fireEvent.click(within(findBar).getByRole("button", { name: "Previous match" }));
    await waitFor(() => expect(viewer.findPrev).toHaveBeenCalledTimes(1));
    expect(within(findBar).getByText("3 / 3")).toBeInTheDocument();

    // Deferred zero-match query disables navigation while pending and never leaves stale counts.
    let resolvePending!: (matches: unknown[]) => void;
    viewer.findText.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePending = resolve;
        }),
    );
    fireEvent.change(input, { target: { value: "不存在词" } });
    expect(within(findBar).getByRole("button", { name: "Next match" })).toBeDisabled();
    resolvePending([]);
    await waitFor(() => expect(within(findBar).getByText("No results")).toBeInTheDocument());

    unmount();
    expect(viewer.destroy).toHaveBeenCalledTimes(1);
  });

  it("loads PPTX with slide navigation, hyperlinks disabled, and cleans up on unmount", async () => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    const { unmount } = render(
      <OfficeViewer conversationId="conv_1" path="slides/deck.pptx" blob={blob} />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("office-page-indicator")).toHaveTextContent("1 / 4"),
    );
    expect(mocks.lastOpts[0].enableHyperlinks).toBe(false);
    const viewer = mocks.instances[0];
    fireEvent.click(screen.getByRole("button", { name: "Next slide" }));
    expect(viewer.scrollToSlide).toHaveBeenCalledWith(1);

    unmount();
    expect(viewer.destroy).toHaveBeenCalledTimes(1);
  });

  it("loads XLSX with hidden sheets skipped, omits visual Find, and reuses SpreadsheetPreview in Table view", async () => {
    mocks.isMobile.value = true;
    const raw = readFileSync("src/shell/__fixtures__/sales.xlsx");
    const blob = new Blob([raw], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });

    render(<OfficeViewer conversationId="conv_1" path="sheets/sales.xlsx" blob={blob} />);
    await waitFor(() => expect(mocks.instances).toHaveLength(1));
    expect(screen.queryByTestId("office-sheet-indicator")).toBeNull();
    expect(mocks.lastOpts[0].showZoomSlider).toBe(false);
    expect(mocks.lastOpts[0].hiddenSheetMode).toBe("skip");
    expect(mocks.lastOpts[0].enableHyperlinks).toBe(false);
    expect(screen.queryByRole("button", { name: "Find in document" })).toBeNull();

    // Toggle to upstream SpreadsheetPreview (Table view) — skips hidden Lookup sheet
    // and preserves scroll position across Table -> Sheet -> Table round-trip.
    fireEvent.click(screen.getByRole("button", { name: "Switch to table view" }));
    expect(await screen.findByRole("tab", { name: "Sales" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Lookup" })).toBeNull();
    expect(screen.getByRole("button", { name: "Find in document" })).toBeInTheDocument();
    expect(mocks.instances[0].destroy).toHaveBeenCalledTimes(1);

    const scroller = document.querySelector<HTMLElement>("[data-preview-scroll]");
    expect(scroller).not.toBeNull();
    Object.defineProperty(scroller!, "scrollTop", {
      value: 220,
      writable: true,
      configurable: true,
    });
    fireEvent.scroll(scroller!);

    // Toggle back to visual Sheet view, then return to Table and confirm scroll restores.
    fireEvent.click(screen.getByRole("button", { name: "Switch to sheet view" }));
    await waitFor(() => expect(mocks.instances).toHaveLength(2));

    fireEvent.click(screen.getByRole("button", { name: "Switch to table view" }));
    expect(await screen.findByRole("tab", { name: "Sales" })).toBeInTheDocument();
    const restoredScroller = document.querySelector<HTMLElement>("[data-preview-scroll]");
    expect(restoredScroller).not.toBeNull();
    await waitFor(() => expect(restoredScroller!.scrollTop).toBe(220));
  });

  it("keeps Table view reachable when visual XLSX loading fails", async () => {
    const raw = readFileSync("src/shell/__fixtures__/sales.xlsx");
    const blob = new Blob([raw], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    mocks.setNextLoadBehavior(async () => {
      throw new Error("Visual parser failed");
    });

    render(<OfficeViewer conversationId="conv_1" path="sheets/sales.xlsx" blob={blob} />);
    const alert = await screen.findByTestId("office-preview-degraded");
    expect(alert).toHaveTextContent("Visual parser failed");
    expect(screen.getByRole("button", { name: "Switch to table view" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open in Table view" }));
    expect(await screen.findByRole("tab", { name: "Sales" })).toBeInTheDocument();
  });

  it("disposes the viewer immediately when a background runtime error fires", async () => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    render(<OfficeViewer conversationId="conv_1" path="docs/report.docx" blob={blob} />);
    await waitFor(() => expect(mocks.instances).toHaveLength(1));

    const viewer = mocks.instances[0];
    const onError = viewer.opts.onError as ((err: Error) => void) | undefined;
    expect(onError).toBeTypeOf("function");
    onError?.(new Error("worker crashed"));

    expect(await screen.findByTestId("office-preview-degraded")).toHaveTextContent(
      "worker crashed",
    );
    expect(viewer.destroy).toHaveBeenCalledTimes(1);
  });

  it("degrades to a download card with a clear reason on OOXML resource limit errors", async () => {
    mocks.setNextLoadBehavior(async () => {
      const err = new Error("Archive exceeded budget") as Error & {
        code: string;
        details: { violation: { metric: string; limit: number } };
      };
      err.code = "ooxml-resource-limit";
      err.details = { violation: { metric: "inflatedBytes", limit: 256 * 1024 * 1024 } };
      throw err;
    });
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    render(<OfficeViewer conversationId="conv_1" path="big.docx" blob={blob} />);

    const alert = await screen.findByTestId("office-preview-degraded");
    expect(alert).toHaveTextContent("exceeds browser preview limits");
    expect(alert).toHaveTextContent("256 MiB");
    expect(mocks.instances[0].destroy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Download file" }));
    expect(mocks.downloadWorkspaceFile).toHaveBeenCalledWith("conv_1", "big.docx");
  });

  it("degrades immediately with a download button when fallback JSON data is truncated", async () => {
    render(
      <OfficeViewer
        conversationId="conv_1"
        path="docs/large.docx"
        data={{
          object: "session.environment.filesystem.file_content",
          path: "docs/large.docx",
          content: "",
          encoding: "base64",
          bytes: 10 * 1024 * 1024,
          truncated: true,
          content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }}
      />,
    );

    const alert = await screen.findByTestId("office-preview-degraded");
    expect(alert).toHaveTextContent("Word document is too large to preview");
    expect(mocks.instances).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Download file" }));
    expect(mocks.downloadWorkspaceFile).toHaveBeenCalledWith("conv_1", "docs/large.docx");
  });

  it("destroys the viewer if unmounted while load() is still pending", async () => {
    let resolveLoad!: () => void;
    mocks.setNextLoadBehavior(
      () =>
        new Promise<void>((resolve) => {
          resolveLoad = resolve;
        }),
    );

    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    const { unmount } = render(
      <OfficeViewer conversationId="conv_1" path="docs/slow.docx" blob={blob} />,
    );
    await waitFor(() => expect(mocks.instances).toHaveLength(1));

    unmount();
    resolveLoad();
    await waitFor(() => expect(mocks.instances[0].destroy).toHaveBeenCalled());
  });
});
