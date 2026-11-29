import { readFileSync } from "node:fs";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as fileContentModule from "@/hooks/useFileContent";
import { OfficeViewer } from "./OfficeViewer";

interface MockOfficeInstance {
  kind: "docx" | "xlsx" | "pptx";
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
    const inst = {
      kind,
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
      findText: vi.fn(async () => [{ id: 1 }, { id: 2 }]),
      findNext: vi.fn(async () => ({ id: 2 })),
      findPrev: vi.fn(async () => ({ id: 1 })),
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

  it("loads DOCX offline without font network sources, wires page/zoom/find, and destroys on unmount", async () => {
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
    expect(opts.resourceLimits).toBeDefined();

    const viewer = mocks.instances[0];
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(viewer.scrollToPage).toHaveBeenCalledWith(1);

    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(viewer.zoomIn).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Zoom out" }));
    expect(viewer.zoomOut).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Fit width" }));
    expect(viewer.fitWidth).toHaveBeenCalledTimes(1);

    // Open in-document search and find matches.
    fireEvent.click(screen.getByRole("button", { name: "Find in document" }));
    const input = screen.getByPlaceholderText("Find in document…");
    fireEvent.change(input, { target: { value: "预算" } });
    await waitFor(() => expect(viewer.findText).toHaveBeenCalledWith("预算"));
    expect(screen.getByText("1 / 2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    await waitFor(() => expect(viewer.findNext).toHaveBeenCalledTimes(1));
    expect(screen.getByText("2 / 2")).toBeInTheDocument();

    unmount();
    expect(viewer.destroy).toHaveBeenCalledTimes(1);
  });

  it("loads PPTX with slide navigation and cleans up on unmount", async () => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    const { unmount } = render(
      <OfficeViewer conversationId="conv_1" path="slides/deck.pptx" blob={blob} />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("office-page-indicator")).toHaveTextContent("1 / 4"),
    );
    const viewer = mocks.instances[0];
    fireEvent.click(screen.getByRole("button", { name: "Next slide" }));
    expect(viewer.scrollToSlide).toHaveBeenCalledWith(1);

    unmount();
    expect(viewer.destroy).toHaveBeenCalledTimes(1);
  });

  it("loads XLSX visually by default, hides zoom slider on mobile, and toggles to Table view", async () => {
    mocks.isMobile.value = true;
    const raw = readFileSync("src/shell/__fixtures__/sales.xlsx");
    const blob = new Blob([raw], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });

    render(<OfficeViewer conversationId="conv_1" path="sheets/sales.xlsx" blob={blob} />);
    await waitFor(() =>
      expect(screen.getByTestId("office-sheet-indicator")).toHaveTextContent("1 / 2"),
    );
    expect(mocks.lastOpts[0].showZoomSlider).toBe(false);

    // Toggle to sortable Table view (reusing upstream readWorkbook + DataTableView).
    fireEvent.click(screen.getByRole("button", { name: "Switch to table view" }));
    expect(await screen.findByRole("tab", { name: "Sales" })).toBeInTheDocument();
    expect(mocks.instances[0].destroy).toHaveBeenCalledTimes(1);

    // Toggle back to visual Sheet view.
    fireEvent.click(screen.getByRole("button", { name: "Switch to sheet view" }));
    await waitFor(() => expect(mocks.instances).toHaveLength(2));
  });

  it("degrades to a download card with a clear reason on OOXML resource limit or encryption errors", async () => {
    mocks.setNextLoadBehavior(async () => {
      const err = new Error("Archive exceeded budget") as Error & {
        code: string;
        details: { violation: { metric: string; limit: number } };
      };
      err.code = "ooxml-resource-limit";
      err.details = { violation: { metric: "inflatedBytes", limit: 192 * 1024 * 1024 } };
      throw err;
    });
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    render(<OfficeViewer conversationId="conv_1" path="big.docx" blob={blob} />);

    const alert = await screen.findByTestId("office-preview-degraded");
    expect(alert).toHaveTextContent("exceeds browser preview limits");
    expect(alert).toHaveTextContent("192 MiB");
    expect(mocks.instances[0].destroy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Download file" }));
    expect(mocks.downloadWorkspaceFile).toHaveBeenCalledWith("conv_1", "big.docx");
  });

  it("degrades immediately with a download button when fallback JSON data is truncated", async () => {
    render(
      <OfficeViewer
        conversationId="conv_1"
        path="huge.pptx"
        data={{
          object: "session.environment.filesystem.file_content",
          path: "huge.pptx",
          content_type: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
          encoding: "base64",
          content: "",
          bytes: 30 * 1024 * 1024,
          truncated: true,
        }}
      />,
    );
    const alert = await screen.findByTestId("office-preview-degraded");
    expect(alert).toHaveTextContent("too large to preview");
    expect(mocks.instances).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Download file" }));
    expect(mocks.downloadWorkspaceFile).toHaveBeenCalledWith("conv_1", "huge.pptx");
  });

  it("destroys a late-resolving viewer if unmounted mid-load", async () => {
    let resolveLoad!: () => void;
    mocks.setNextLoadBehavior(
      () =>
        new Promise<void>((resolve) => {
          resolveLoad = resolve;
        }),
    );
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])]);
    const { unmount } = render(
      <OfficeViewer conversationId="conv_1" path="slow.docx" blob={blob} />,
    );

    await waitFor(() => expect(mocks.instances).toHaveLength(1));
    unmount();
    resolveLoad();
    await Promise.resolve();
    expect(mocks.instances[0].destroy).toHaveBeenCalled();
  });
});
