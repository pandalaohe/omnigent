import { readFileSync } from "node:fs";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  BINARY_PREVIEW_MAX_BYTES,
  FilePreviewTooLargeError,
  type useBinaryFilePreview,
  type useFileContent,
} from "@/hooks/useFileContent";
import type * as fileContentModule from "@/hooks/useFileContent";
import type * as rehypeSlugModule from "rehype-slug";
import type { Comment } from "@/hooks/useComments";
import { CodeViewer, type CodeViewerProps } from "./CodeViewer";
import { FileViewerContext } from "./FileViewerContext";
import { ImageLightboxProvider } from "@/components/ImageLightbox";
import { TooltipProvider } from "@/components/ui/tooltip";
import { HTML_PANEL_SANDBOX, MAX_RICH_MARKDOWN_BYTES } from "./codeViewerHelpers";
import { BRIDGE_MSG } from "./htmlCommentBridge";
import { ANNOTATE_SOURCE } from "./htmlAnnotateBridge";
import { connectHtmlPreviewBridge } from "@/test/htmlPreviewBridge";
import { highlightCode } from "@/components/ai-elements/code-block";
import * as host from "@/lib/host";

// ── Module mocks ──────────────────────────────────────────────────────────────

vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn() }));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof host>()),
  hasOmnigentHostFetcher: vi.fn(() => false),
}));
const slugRuns = vi.hoisted(() => ({ count: 0 }));
vi.mock("rehype-slug", async (importOriginal) => {
  const actual = await importOriginal<typeof rehypeSlugModule>();
  return {
    default: (...args: Parameters<typeof actual.default>) => {
      const transform = actual.default(...args);
      return (...transformArgs: Parameters<typeof transform>) => {
        slugRuns.count += 1;
        return transform(...transformArgs);
      };
    },
  };
});
vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<typeof fileContentModule>()),
  useFileContent: vi.fn(() => ({ data: undefined })),
}));
// Stub Shiki so the highlighting effect never fires an async callback that
// would mutate state after the test cleans up.
vi.mock("@/components/ai-elements/code-block", () => ({
  highlightCode: vi.fn(() => null),
  // NotebookPreview renders notebook code cells through CodeBlockContent.
  CodeBlockContent: ({ code }: { code: string }) => <pre>{code}</pre>,
}));
vi.mock("./MarkdownRichTextViewer", () => ({
  MarkdownRichTextViewer: ({ isSettled }: { isSettled: boolean }) => (
    <div data-testid="markdown-editor-stub" data-settled={String(isSettled)} />
  ),
}));
// Stub the lazy Monaco editor so the heavy monaco-editor bundle isn't loaded in
// jsdom; its presence in the DOM is the signal that a file was routed to Monaco.
vi.mock("./MonacoCodeEditor", () => ({
  MonacoCodeEditor: ({
    largeMarkdown,
    isSettled,
  }: {
    largeMarkdown?: boolean;
    isSettled: boolean;
  }) => (
    <div
      data-testid="monaco-editor-stub"
      data-large-markdown={String(!!largeMarkdown)}
      data-settled={String(isSettled)}
    />
  ),
}));
// Stub the lazy PdfViewer so react-pdf / the pdf.js worker (no PDF engine in
// jsdom) never load; its testid presence is the signal that a file was routed
// to the PDF surface.
vi.mock("./PdfViewer", () => ({
  PdfViewer: ({
    comments,
    blob,
    pdfRange,
    searchOpen,
    searchFocusNonce,
    canEdit,
  }: {
    comments: Comment[];
    blob?: Blob;
    pdfRange?: unknown;
    searchOpen?: boolean;
    searchFocusNonce?: number;
    canEdit?: boolean;
  }) => (
    <div
      data-testid="pdf-viewer-stub"
      data-comment-ids={comments.map((c) => c.id).join(",")}
      data-has-blob={String(blob instanceof Blob)}
      data-has-pdf-range={String(Boolean(pdfRange))}
      data-search-open={String(Boolean(searchOpen))}
      data-search-focus-nonce={String(searchFocusNonce ?? 0)}
      data-can-edit={String(canEdit)}
    />
  ),
}));
// Stub the lazy ModelViewer so the heavy three.js bundle isn't loaded in jsdom
// (which has no WebGL); its presence in the DOM is the signal that a model file
// was routed to the 3D preview instead of the binary-rejection placeholder.
vi.mock("./ModelViewer", () => ({
  ModelViewer: ({ path, blob }: { path: string; blob?: Blob }) => (
    <div
      data-testid="model-viewer-stub"
      data-path={path}
      data-has-blob={String(blob instanceof Blob)}
    />
  ),
}));
// Stub the lazy OfficeViewer so `@silurus/ooxml` WASM parsers / workers never
// load in jsdom; its testid presence verifies Office routing in CodeViewer.
vi.mock("./OfficeViewer", () => ({
  OfficeViewer: ({ path, blob, data }: { path: string; blob?: Blob; data?: { path: string } }) => (
    <div
      data-testid="office-viewer-stub"
      data-path={path}
      data-has-blob={String(blob instanceof Blob)}
      data-has-data={String(Boolean(data))}
    />
  ),
}));

import * as permissions from "@/hooks/usePermissions";
import { isMacPlatform } from "@/lib/hotkeys";
import { saveScrollTop } from "./useScrollRestore";

// ── Helpers ───────────────────────────────────────────────────────────────────

function makeFileQuery(
  content: string,
  truncated = false,
  encoding: "utf-8" | "base64" = "utf-8",
): ReturnType<typeof useFileContent> {
  return {
    data: { content, encoding, truncated },
    isLoading: false,
    isError: false,
    isSuccess: true,
    error: null,
  } as unknown as ReturnType<typeof useFileContent>;
}

// A real (1×1, transparent) PNG, base64-encoded — i.e. exactly what the server
// returns for a binary file (encoding="base64", content_type="image/png").
const PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";

function makeImageQuery(contentType: string, truncated = false): ReturnType<typeof useFileContent> {
  return {
    data: { content: PNG_BASE64, encoding: "base64", content_type: contentType, truncated },
    isLoading: false,
    isError: false,
    isSuccess: true,
    error: null,
  } as unknown as ReturnType<typeof useFileContent>;
}

// A tiny base64 blob standing in for a PDF's bytes — the stubbed PdfViewer never
// parses it, so any base64 payload with the application/pdf content type is enough
// to exercise routing.
const PDF_BASE64 = "JVBERi0xLjQK";

function makePdfQuery(
  contentType: string | null = "application/pdf",
  truncated = false,
): ReturnType<typeof useFileContent> {
  return {
    data: { content: PDF_BASE64, encoding: "base64", content_type: contentType, truncated },
    isLoading: false,
    isError: false,
    isSuccess: true,
    error: null,
  } as unknown as ReturnType<typeof useFileContent>;
}

const noopRef = { current: null };

/** The HTML preview's annotation hook saves through React Query. */
function Providers({ children }: { children: ReactNode }) {
  const queryClient = useMemo(
    () =>
      new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      }),
    [],
  );
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>{children}</TooltipProvider>
    </QueryClientProvider>
  );
}

interface RenderViewerOpts {
  onSetActiveSelection?: CodeViewerProps["onSetActiveSelection"];
  conversationId?: string;
  markdownSourceFallback?: boolean;
  mediaActive?: boolean;
  viewMode?: "editor" | "preview" | "source" | "diff";
  truncated?: boolean;
  position?: { line: number; endLine?: number };
  onRequestEditMode?: () => void;
  previewKey?: number;
  encoding?: "utf-8" | "base64";
  searchOpen?: boolean;
  setSearchOpen?: (open: boolean) => void;
  ownsFindShortcut?: () => boolean;
  tocOpen?: boolean;
  onAnnotateControlChange?: React.ComponentProps<typeof CodeViewer>["onAnnotateControlChange"];
}

const MINIMAL_NB = JSON.stringify({
  nbformat: 4,
  cells: [{ cell_type: "markdown", metadata: {}, source: ["# Notebook Title\n"] }],
});

function viewerElement(
  content: string,
  panelOpen = true,
  path = "notes.md",
  opts: RenderViewerOpts = {},
) {
  // Markdown source view still renders via the Shiki DOM, where the
  // select-all/copy override under test lives. Non-markdown files now render in
  // Monaco, which handles select-all + copy natively, so this suite defaults to
  // a .md path to exercise the remaining Shiki path.
  return (
    <Providers>
      <CodeViewer
        markdownSourceFallback={opts.markdownSourceFallback ?? false}
        mediaActive={opts.mediaActive}
        position={opts.position}
        conversationId={opts.conversationId ?? "conv_1"}
        path={path}
        fileQuery={makeFileQuery(content, opts.truncated, opts.encoding)}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={opts.onSetActiveSelection ?? (() => {})}
        panelOpen={panelOpen}
        searchOpen={opts.searchOpen ?? false}
        setSearchOpen={opts.setSearchOpen ?? (() => {})}
        ownsFindShortcut={opts.ownsFindShortcut}
        searchInputRef={noopRef}
        viewMode={opts.viewMode ?? "source"}
        tocOpen={opts.tocOpen}
        onRequestEditMode={opts.onRequestEditMode}
        onAnnotateControlChange={opts.onAnnotateControlChange}
        previewKey={opts.previewKey}
      />
    </Providers>
  );
}

function renderViewer(
  content: string,
  panelOpen = true,
  path = "notes.md",
  opts: RenderViewerOpts = {},
) {
  return render(viewerElement(content, panelOpen, path, opts));
}

describe("Cmd+F on a rendered preview", () => {
  it.each([
    ["the viewer is where the user is working", true],
    ["the user is working in the chat beside it", false],
  ])("opens the file's find only when %s", (_label, owned) => {
    const setSearchOpen = vi.fn();
    renderViewer("name\nalpha\n", true, "sales.csv", {
      viewMode: "preview",
      setSearchOpen,
      ownsFindShortcut: () => owned,
    });
    const mac = isMacPlatform();
    const event = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: mac,
      ctrlKey: !mac,
      cancelable: true,
    });
    window.dispatchEvent(event);
    expect(setSearchOpen.mock.calls).toEqual(owned ? [[true]] : []);
    // Left alone, the press reaches the browser (or the chat) as before.
    expect(event.defaultPrevented).toBe(owned);
  });
});

describe("video previews", () => {
  it("does not mount a player when the editor remains open in a hidden rail", () => {
    renderViewer("", true, "demo.webm", { mediaActive: false });
    expect(screen.queryByRole("button", { name: "Play video: demo.webm" })).toBeNull();
  });

  it("opens a recording player rather than a source editor or binary notice", () => {
    renderViewer("", true, "demo.webm");
    expect(screen.getByRole("button", { name: "Play video: demo.webm" })).toBeVisible();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
    expect(screen.queryByText(/Preview not available/)).toBeNull();
  });
});

/**
 * Dispatches a `copy` event to `document` with a mock clipboardData.
 * Returns the `setData` spy so the caller can assert on what was written.
 *
 * Uses a plain `Event` rather than `new ClipboardEvent(...)` because jsdom
 * does not expose `ClipboardEvent` as a global constructor.
 */
function fireCopyEvent(): ReturnType<typeof vi.fn> {
  const setData = vi.fn();
  const event = new Event("copy", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "clipboardData", {
    value: { setData, getData: vi.fn() },
    writable: false,
  });
  document.dispatchEvent(event);
  return setData;
}

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  vi.mocked(permissions.useCanEdit).mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("CodeViewer find-in-file shortcut", () => {
  function renderMarkdownViewer(
    viewMode: "editor" | "source",
    setSearchOpen: (open: boolean) => void,
  ) {
    render(
      <>
        <textarea aria-label="Prompt" />
        <CodeViewer
          markdownSourceFallback={false}
          conversationId="conv_1"
          path="notes.md"
          fileQuery={makeFileQuery("hello")}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
          panelOpen={true}
          searchOpen={false}
          setSearchOpen={setSearchOpen}
          searchInputRef={noopRef}
          viewMode={viewMode}
        />
      </>,
    );
  }

  it("leaves Ctrl+F to a focused composer on macOS", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const setSearchOpen = vi.fn();
    renderMarkdownViewer("editor", setSearchOpen);
    const composer = screen.getByRole("textbox", { name: "Prompt" });
    composer.focus();

    const event = new KeyboardEvent("keydown", {
      key: "f",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    composer.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(setSearchOpen).not.toHaveBeenCalled();
    expect(composer).toHaveFocus();
  });

  it("opens Markdown find-in-file with Cmd+F on macOS", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const setSearchOpen = vi.fn();
    renderMarkdownViewer("editor", setSearchOpen);

    const event = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(setSearchOpen).toHaveBeenCalledWith(true);
  });

  it("leaves Ctrl+F to a focused composer beside Markdown source on macOS", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const setSearchOpen = vi.fn();
    renderMarkdownViewer("source", setSearchOpen);
    const composer = screen.getByRole("textbox", { name: "Prompt" });
    composer.focus();

    const event = new KeyboardEvent("keydown", {
      key: "f",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    composer.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(setSearchOpen).not.toHaveBeenCalled();
    expect(composer).toHaveFocus();
  });

  it("opens Markdown source find-in-file with Cmd+F on macOS", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const setSearchOpen = vi.fn();
    renderMarkdownViewer("source", setSearchOpen);

    const event = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(setSearchOpen).toHaveBeenCalledWith(true);
  });

  it("opens Markdown source find-in-file with Ctrl+F on Windows/Linux", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Linux x86_64");
    const setSearchOpen = vi.fn();
    renderMarkdownViewer("source", setSearchOpen);

    const event = new KeyboardEvent("keydown", {
      key: "f",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(setSearchOpen).toHaveBeenCalledWith(true);
  });
});

describe("CodeViewer Cmd+A select-all and copy interception", () => {
  it("keeps line breaks from the fallback source viewer's native selection", () => {
    const onSetActiveSelection = vi.fn();
    renderViewer("first line\nsecond line", true, "notes.md", { onSetActiveSelection });
    const range = document.createRange();
    range.setStart(screen.getByText("first line").firstChild!, 6);
    range.setEnd(screen.getByText("second line").firstChild!, 6);
    const selection = document.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    // jsdom does not serialize rendered line breaks in its native selection.
    vi.spyOn(selection, "toString").mockReturnValue("line\nsecond");
    const chord = { key: "Ç", code: "KeyC", altKey: true, shiftKey: true };
    expect(fireEvent.keyDown(document.body, chord)).toBe(false);
    expect(onSetActiveSelection).toHaveBeenCalledExactlyOnceWith({
      start_index: 6,
      end_index: 17,
      anchor_content: "line\nsecond",
    });
    expect(fireEvent.keyDown(document.body, chord)).toBe(true);
  });

  it("blocks held-key repeats in the newly focused comment input until the key is released", () => {
    const { getByRole } = render(<textarea aria-label="Comment draft" />);
    const draft = getByRole("textbox", { name: "Comment draft" });
    renderViewer("selected", true, "notes.md", { onSetActiveSelection: () => draft.focus() });
    const range = document.createRange();
    const text = screen.getByText("selected").firstChild!;
    range.setStart(text, 0);
    range.setEnd(text, 8);
    document.getSelection()!.addRange(range);
    expect(
      fireEvent.keyDown(document.body, { key: "Ç", code: "KeyC", altKey: true, shiftKey: true }),
    ).toBe(false);
    expect(draft).toHaveFocus();
    expect(fireEvent.keyDown(draft, { key: "x", code: "KeyX", repeat: true })).toBe(true);
    expect(fireEvent.keyDown(draft, { key: "c", code: "KeyC", repeat: true })).toBe(false);
    fireEvent.keyUp(draft, { key: "c", code: "KeyC" });
    expect(fireEvent.keyDown(draft, { key: "c", code: "KeyC", repeat: true })).toBe(true);
  });

  it("copy after Cmd+A writes raw file content to clipboardData", () => {
    const content = "const x = 1;\nconst y = 2;\nconst z = 3;";
    renderViewer(content);

    fireEvent.keyDown(window, { key: "a", metaKey: true });
    const setData = fireCopyEvent();

    // The raw file string must land in clipboardData unchanged so the user
    // gets the original source — not the DOM-serialized text which omits
    // newlines between flex-layout line rows.
    expect(setData).toHaveBeenCalledWith("text/plain", content);
  });

  it("copy after Ctrl+A writes raw file content to clipboardData", () => {
    const content = "line1\nline2";
    renderViewer(content);

    // ctrlKey is the non-Mac equivalent; must behave identically to metaKey.
    fireEvent.keyDown(window, { key: "a", ctrlKey: true });
    const setData = fireCopyEvent();

    expect(setData).toHaveBeenCalledWith("text/plain", content);
  });

  it("preserves all embedded newlines in multiline content", () => {
    // Primary regression guard: the old DOM-copy path squashed flex-row div
    // boundaries and delivered concatenated lines without any \n separators.
    const content = "function foo() {\n  return 42;\n}\n";
    renderViewer(content);

    fireEvent.keyDown(window, { key: "a", metaKey: true });
    const setData = fireCopyEvent();

    expect(setData).toHaveBeenCalledWith("text/plain", content);
  });

  it("copy without prior Cmd+A is not intercepted", () => {
    renderViewer("line1\nline2");

    // No Cmd+A fired — the pending flag is never set; browser default applies.
    const setData = fireCopyEvent();

    // setData must not be called because the handler only overrides clipboard
    // content after the user explicitly selected-all via Cmd+A.
    expect(setData).not.toHaveBeenCalled();
  });

  it("mousedown between Cmd+A and copy clears the pending flag", () => {
    renderViewer("line1\nline2");

    fireEvent.keyDown(window, { key: "a", metaKey: true });
    // Mousedown (e.g. user repositions the pointer after select-all) must
    // clear the flag so the subsequent copy is not treated as a select-all copy.
    // Use document.body rather than document itself: the dismiss handler calls
    // e.target.closest(...) which is not defined on the Document node.
    fireEvent.mouseDown(document.body);
    const setData = fireCopyEvent();

    // Flag was cleared by mousedown — the copy handler must not write to
    // clipboardData; the browser default handles the (now partial) selection.
    expect(setData).not.toHaveBeenCalled();
  });

  it("Cmd+A does not intercept copy when an input element has focus", () => {
    renderViewer("line1\nline2");

    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();

    fireEvent.keyDown(window, { key: "a", metaKey: true });
    const setData = fireCopyEvent();

    // Input-focused Cmd+A must be passed through so the input's native
    // select-all behaviour is preserved; our flag must not be set.
    expect(setData).not.toHaveBeenCalled();

    document.body.removeChild(input);
  });

  it("Cmd+A does not intercept copy when panelOpen is false", () => {
    // The keyboard handler is only registered when panelOpen=true; firing
    // Cmd+A while the panel is closed must have no effect.
    renderViewer("line1\nline2", false);

    fireEvent.keyDown(window, { key: "a", metaKey: true });
    const setData = fireCopyEvent();

    expect(setData).not.toHaveBeenCalled();
  });
});

describe("CodeViewer editor routing", () => {
  it("routes non-markdown files to the Monaco editor", async () => {
    renderViewer("const x = 1;", true, "src/index.ts");
    // The lazy Monaco stub mounting proves a .ts file is routed to Monaco
    // rather than the Shiki line-by-line DOM render. findByTestId awaits the
    // Suspense boundary resolving the lazy import.
    expect(await screen.findByTestId("monaco-editor-stub")).toBeDefined();
  });

  it("keeps markdown source on the Shiki path (not Monaco)", () => {
    vi.mocked(highlightCode).mockClear();
    renderViewer("# heading", true, "notes.md");
    // Markdown source must NOT route to Monaco — it stays on the Shiki render
    // (TipTap handles markdown editing; Monaco is for non-markdown files).
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
    // The preview-only highlight skip must not reach here: markdown source still
    // tokenizes through Shiki.
    expect(highlightCode).toHaveBeenCalled();
  });
});

describe("CodeViewer truncated preview", () => {
  it("shows the truncated banner in markdown preview mode", () => {
    renderViewer("# big file", true, "notes.md", { viewMode: "preview", truncated: true });
    // Preview renders incomplete content when the file is truncated; the banner
    // is the only in-UI signal, so it must appear in preview too — not just the
    // editor/source surfaces.
    expect(screen.getByText(/too large to load fully/)).toBeDefined();
  });

  it("shows no banner in markdown preview when not truncated", () => {
    renderViewer("# full file", true, "notes.md", { viewMode: "preview", truncated: false });
    expect(screen.queryByText(/too large to load fully/)).toBeNull();
  });
});

const previewOpenFile = vi.fn();
const PREVIEW_FILE_VIEWER = {
  openFile: previewOpenFile,
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "conv_1",
  workspaceRoot: "/ws",
  workspaceHome: null,
};

describe("CodeViewer markdown preview links", () => {
  const renderPreview = (content: string, path: string) => {
    previewOpenFile.mockClear();
    render(
      <FileViewerContext.Provider value={PREVIEW_FILE_VIEWER}>
        <CodeViewer
          markdownSourceFallback={false}
          conversationId="conv_1"
          path={path}
          fileQuery={makeFileQuery(content)}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
          panelOpen
          searchOpen={false}
          setSearchOpen={() => {}}
          searchInputRef={noopRef}
          viewMode="preview"
        />
      </FileViewerContext.Provider>,
    );
    return previewOpenFile;
  };

  it("opens a relative link in the FileViewer instead of navigating the app", () => {
    // As an anchor, `../notes/plan.md` would resolve against `/c/<id>` and load
    // a session named after the file.
    const openFile = renderPreview("See [the plan](../notes/plan.md#steps).", "docs/guide.md");

    const link = screen.getByText("the plan");
    expect(link.getAttribute("href")).toBeNull();
    fireEvent.click(link);

    expect(openFile).toHaveBeenCalledWith("notes/plan.md");
  });

  it("opens URLs outside the app window and keeps in-page anchors in place", () => {
    // A same-window URL navigates the app off its server; the desktop app's
    // Databricks browser sign-in treats that as a lost session.
    const openFile = renderPreview(
      "[docs](https://example.com/docs), [cdn](//cdn.example.com/docs), " +
        "[mail](mailto:docs@example.com) and [below](#usage)\n\n## Usage",
      "docs/guide.md",
    );

    for (const [text, href] of [
      ["docs", "https://example.com/docs"],
      ["cdn", "//cdn.example.com/docs"],
      ["mail", "mailto:docs@example.com"],
    ]) {
      const link = screen.getByText(text);
      expect(link.getAttribute("href")).toBe(href);
      expect(link.getAttribute("target")).toBe("_blank");
      expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    }
    const anchor = screen.getByText("below");
    expect(anchor.getAttribute("href")).toBe("#usage");
    expect(anchor.getAttribute("target")).toBeNull();
    expect(openFile).not.toHaveBeenCalled();
  });

  it("follows a URL click the way chat links do", () => {
    const followed: HTMLAnchorElement[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      followed.push(this);
    });
    const popupDocument = document.implementation.createHTMLDocument();
    const openSpy = vi
      .spyOn(window, "open")
      .mockReturnValue({ opener: window, document: popupDocument } as Window);

    renderPreview("[docs](https://example.com/docs)", "docs/guide.md");
    const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    screen.getByText("docs").dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(openSpy).toHaveBeenCalledWith("about:blank", "_blank");
    expect(followed.map((link) => [link.ownerDocument, link.href])).toEqual([
      [popupDocument, "https://example.com/docs"],
    ]);
  });
});

describe("CodeViewer markdown preview comment hint", () => {
  // The rendered preview can't anchor text-selection comments, so it points the
  // user at the editor instead of offering a second, fuzzier comment surface.
  it("shows the switch-to-edit hint in markdown preview", () => {
    renderViewer("# doc", true, "notes.md", { viewMode: "preview", onRequestEditMode: () => {} });
    expect(screen.getByRole("button", { name: /switch to edit mode/i })).toBeDefined();
  });

  it("switches to the editor when the hint is clicked", () => {
    const onRequestEditMode = vi.fn();
    renderViewer("# doc", true, "notes.md", { viewMode: "preview", onRequestEditMode });
    fireEvent.click(screen.getByRole("button", { name: /switch to edit mode/i }));
    expect(onRequestEditMode).toHaveBeenCalledOnce();
  });

  it("hides the hint for read-only viewers", () => {
    vi.mocked(permissions.useCanEdit).mockReturnValue(false);
    renderViewer("# doc", true, "notes.md", { viewMode: "preview", onRequestEditMode: () => {} });
    expect(screen.queryByRole("button", { name: /switch to edit mode/i })).toBeNull();
  });

  it("shows no hint when the editor isn't reachable (no callback)", () => {
    renderViewer("# doc", true, "notes.md", { viewMode: "preview" });
    expect(screen.queryByRole("button", { name: /switch to edit mode/i })).toBeNull();
  });

  it("shows no hint in the editor surface", () => {
    renderViewer("# doc", true, "notes.md", { viewMode: "editor", onRequestEditMode: () => {} });
    expect(screen.queryByRole("button", { name: /switch to edit mode/i })).toBeNull();
  });

  it("shows no hint for a truncated file (the editor can't comment on it either)", () => {
    renderViewer("# big", true, "notes.md", {
      viewMode: "preview",
      truncated: true,
      onRequestEditMode: () => {},
    });
    expect(screen.queryByRole("button", { name: /switch to edit mode/i })).toBeNull();
  });
});

// Streamdown renders a diagram only once an IntersectionObserver reports it
// visible; report every observed element visible so diagrams render in jsdom.
class VisibleIntersectionObserver {
  private readonly callback: IntersectionObserverCallback;
  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback;
  }
  observe(target: Element) {
    this.callback(
      [{ isIntersecting: true, target } as IntersectionObserverEntry],
      this as unknown as IntersectionObserver,
    );
  }
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
}

describe("CodeViewer markdown preview rendering (issue #970)", () => {
  // The read-only markdown preview is now the default surface for .md files, so
  // it must faithfully render the GFM feature set the issue calls out:
  // headings, lists, tables, code blocks, blockquotes, task lists, emoji.
  const renderMd = (content: string) =>
    renderViewer(content, true, "doc.md", { viewMode: "preview" });

  afterEach(() => vi.unstubAllGlobals());

  it("renders headings", () => {
    const { container } = renderMd("# Title\n\n## Subtitle");
    expect(container.querySelector("h1")?.textContent).toBe("Title");
    expect(container.querySelector("h2")?.textContent).toBe("Subtitle");
  });

  it("renders bullet and ordered lists", () => {
    const { container } = renderMd("- one\n- two\n\n1. first\n2. second");
    expect(container.querySelectorAll("ul li")).toHaveLength(2);
    expect(container.querySelectorAll("ol li")).toHaveLength(2);
  });

  it("renders GFM tables", () => {
    const { container } = renderMd("| A | B |\n| - | - |\n| 1 | 2 |");
    expect(container.querySelector("table")).not.toBeNull();
    expect(container.querySelectorAll("th")).toHaveLength(2);
    expect(container.querySelectorAll("tbody td")).toHaveLength(2);
  });

  it("renders fenced code blocks", () => {
    const { container } = renderMd("```js\nconst x = 1;\n```");
    expect(container.querySelector("pre code")?.textContent).toContain("const x = 1;");
  });

  it("renders raw HTML pre blocks without treating them as Mermaid fences", () => {
    const { container } = renderMd("<pre>literal raw pre</pre>");
    expect(container.querySelector("pre")?.textContent).toBe("literal raw pre");
    expect(screen.queryByTestId("mermaid-preview")).toBeNull();
  });

  it("explains an invalid Mermaid fence instead of dumping the parser error", async () => {
    vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
    renderMd(
      "```mermaid\nsequenceDiagram\n    A->>B: hi\n    Note over A,B: proceed once; do not call Save\n    A=>B: again\n```",
    );
    const card = await screen.findByTestId("mermaid-error", {}, { timeout: 10_000 });
    expect(card.textContent).toContain("Mermaid couldn't parse line 3");
    expect(card.querySelector("code")?.textContent).toBe(
      "Note over A,B: proceed once; do not call Save",
    );
    expect(card.textContent).toContain("#59;");
    // The raw parser dump is still there, folded away.
    expect(card.querySelector("details pre")?.textContent).toContain("got 'NEWLINE'");
  }, 15_000);

  it("reports the author's line number past front matter and comments Mermaid strips", async () => {
    vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
    renderMd(
      "```mermaid\n---\ntitle: Flow\n---\n\n%% comment\nsequenceDiagram\n    A->>B: hi\n    Note over A,B once twice\n```",
    );
    const card = await screen.findByTestId("mermaid-error", {}, { timeout: 10_000 });
    expect(card.textContent).toContain("Mermaid couldn't parse line 8");
    expect(card.querySelector("code")?.textContent).toBe("Note over A,B once twice");
  }, 15_000);

  it("maps the line by position when front matter repeats the diagram text", async () => {
    vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
    renderMd(
      "```mermaid\n---\ntitle: |\n  sequenceDiagram\n  Note over A,B once twice\n---\nsequenceDiagram\n  Note over A,B once twice\n```",
    );
    const card = await screen.findByTestId("mermaid-error", {}, { timeout: 10_000 });
    expect(card.textContent).toContain("Mermaid couldn't parse line 7");
    expect(card.querySelector("code")?.textContent).toBe("Note over A,B once twice");
  }, 15_000);

  it("renders Mermaid fences as diagrams instead of plain code", async () => {
    const { container } = renderMd("```mermaid\nflowchart LR\n  A --> B\n```");
    expect(screen.getByTestId("mermaid-preview")).toBeDefined();
    expect(container.querySelector("pre > code.language-mermaid")).toBeNull();
    await waitFor(() =>
      expect(container.querySelector("[data-testid='mermaid-preview'] svg")).not.toBeNull(),
    );
  });

  it("renders a cased Mermaid fence as a diagram (matches the editor)", () => {
    renderMd("```Mermaid\nflowchart LR\n  A --> B\n```");
    expect(screen.getByTestId("mermaid-preview")).toBeDefined();
  });

  it("renders blockquotes", () => {
    const { container } = renderMd("> quoted text");
    expect(container.querySelector("blockquote")?.textContent).toContain("quoted text");
  });

  it("renders GFM task lists as checkboxes reflecting their checked state", () => {
    const { container } = renderMd("- [x] done\n- [ ] todo");
    const boxes = container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
    expect(boxes).toHaveLength(2);
    expect(boxes[0].checked).toBe(true);
    expect(boxes[1].checked).toBe(false);
  });

  it("renders :shortcode: emoji as their unicode glyphs", () => {
    // GitHub renders `:tada:` as 🎉; the preview matches that so agent-authored
    // docs/summaries read the same here as on GitHub.
    const { container } = renderMd("Ship it :tada: :rocket:");
    expect(container.textContent).toContain("🎉");
    expect(container.textContent).toContain("🚀");
  });

  it("renders $$…$$ math as KaTeX, not literal TeX (issue #7503)", () => {
    // Math rendered fine in chat but showed raw `$$…$$`/`\frac` in the file
    // preview; the preview now runs the same remark-math + rehype-katex the
    // chat surface does. A `.katex` node proves the formula rendered.
    const { container } = renderMd("$$\\text{Speedup} = \\frac{1}{(1-P) + \\frac{P}{N}}$$");
    expect(container.querySelector(".katex")).not.toBeNull();
    // The rendered MathML carries the formula's text (the `\text{Speedup}` run).
    expect(container.textContent).toContain("Speedup");
  });

  it("renders explicit \\(…\\) TeX delimiters, matching chat", () => {
    // Agents emit `\(…\)` / `\[…\]`; normalizeExplicitMathDelimiters rewrites
    // them to `$$…$$` so the preview renders them like the chat surface.
    const { container } = renderMd("Euler's identity: \\(e^{i\\pi} + 1 = 0\\).");
    expect(container.querySelector(".katex")).not.toBeNull();
  });

  it("leaves single-$ prose (currency) as text, not math", () => {
    // Single `$` is prose far more often than math (currency, shell vars), so
    // it must not pair up and render the span between as math (chat parity).
    const { container } = renderMd("It costs $5 to make and $10 to ship.");
    expect(container.querySelector(".katex")).toBeNull();
    expect(container.textContent).toContain("$5");
    expect(container.textContent).toContain("$10");
  });

  it("renders embedded raw HTML that GitHub supports", () => {
    // Markdown routinely embeds raw HTML (collapsible sections, sub/superscript,
    // keyboard keys, line breaks). Without rehype-raw these render as escaped
    // literal tags; the preview must render them as real elements like GitHub.
    const { container } = renderMd(
      [
        "<details><summary>More</summary>Hidden body</details>",
        "",
        "H<sub>2</sub>O and E=mc<sup>2</sup>",
        "",
        "press <kbd>Enter</kbd>",
        "",
        "line one<br>line two",
      ].join("\n"),
    );
    expect(container.querySelector("details summary")?.textContent).toBe("More");
    expect(container.querySelector("sub")?.textContent).toBe("2");
    expect(container.querySelector("sup")?.textContent).toBe("2");
    expect(container.querySelector("kbd")?.textContent).toBe("Enter");
    expect(container.querySelector("br")).not.toBeNull();
    // The literal, un-rendered tag must not leak through as visible text.
    expect(container.textContent).not.toContain("<details>");
  });

  it("sanitizes dangerous raw HTML (no scripts, event handlers, or js: URLs)", () => {
    // Markdown content is untrusted (agent/user-authored). rehype-raw parses raw
    // HTML, so rehype-sanitize must strip anything executable before it renders
    // inline in the host document (unlike the iframe-isolated HTML preview).
    const { container } = renderMd(
      "<script>window.__pwned = true</script>\n\n" +
        '<img src="x" onerror="window.__pwned = true" alt="x">\n\n' +
        '<a href="javascript:window.__pwned = true">click</a>',
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")?.hasAttribute("onerror")).toBe(false);
    // A javascript: href is dropped entirely rather than left clickable.
    expect(container.querySelector("a")?.getAttribute("href")).toBeNull();
  });

  it("renders GitHub alerts as typed callouts, not literal blockquote text", () => {
    // `> [!NOTE]` etc. are GitHub alerts. GFM alone leaves them as plain
    // blockquotes with a literal "[!NOTE]" first line; rehype-github-alerts
    // turns them into typed callouts (a .markdown-alert wrapper + a titled
    // header) that CSS then styles per type, matching GitHub and the editor.
    const { container } = renderMd(
      ["> [!NOTE]\n> Useful information.", "", "> [!WARNING]\n> Careful here."].join("\n"),
    );
    const note = container.querySelector(".markdown-alert.markdown-alert-note");
    const warning = container.querySelector(".markdown-alert.markdown-alert-warning");
    expect(note).not.toBeNull();
    expect(warning).not.toBeNull();
    expect(note?.querySelector(".markdown-alert-title")?.textContent).toBe("Note");
    expect(note?.textContent).toContain("Useful information.");
    // The raw marker must be consumed, not shown verbatim.
    expect(container.textContent).not.toContain("[!NOTE]");
  });

  it("keeps explicit width/height on an embedded <img>", () => {
    // GitHub honors <img width/height>. Tailwind Preflight's `img { height:
    // auto }` overrides the HTML attributes, so the preview forwards them to an
    // inline style (which wins the cascade) — the sized image is not left square.
    const { container } = renderMd(
      '<img src="https://example.com/logo.png" alt="logo" width="200" height="100">',
    );
    const img = container.querySelector<HTMLImageElement>('img[alt="logo"]');
    expect(img).not.toBeNull();
    expect(img?.style.width).toBe("200px");
    expect(img?.style.height).toBe("100px");
  });
});

describe("CodeViewer HTML preview sandbox", () => {
  // The HTML preview is the security-load-bearing surface: artifact content is
  // untrusted (agent/user-generated), so these assertions lock in the iframe's
  // isolation. A regression here (e.g. adding `allow-same-origin`) would let
  // artifact JS reach the host app's cookies, storage, and credentialed API.
  const MINT_URL = "/v1/artifacts/test-token/page.html";

  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/artifacts")) {
          return new Response(
            JSON.stringify({ url: MINT_URL, nonce: "test-nonce", kind: "bundle" }),
            {
              status: 200,
            },
          );
        }
        return new Response("<html><body>doc</body></html>", { status: 200 });
      }),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("loads the minted artifact URL with scripts enabled and same-origin withheld", async () => {
    renderViewer(
      "<html><head></head><body><a href='https://example.com'>link</a></body></html>",
      true,
      "page.html",
      { viewMode: "preview" },
    );
    const iframe = await screen.findByTitle("HTML preview");
    const sandbox = iframe.getAttribute("sandbox") ?? "";
    // Full-string lock: any change to the sandbox flags must be deliberate.
    // In-panel artifacts drop allow-top-navigation so they can't navigate the
    // host page away (the standalone raw view keeps it).
    expect(sandbox).toBe(HTML_PANEL_SANDBOX);
    // #778: scripts must run inside the preview.
    expect(sandbox).toContain("allow-scripts");
    // Security invariant: the artifact must never share the app's origin.
    expect(sandbox).not.toContain("allow-same-origin");
    // Relative resources/links need the real URL as `src` — never the
    // client-injected srcdoc the standalone path used before the relay.
    expect(iframe.getAttribute("src")).toBe(MINT_URL);
    expect(iframe.getAttribute("srcdoc")).toBeNull();
  });

  it("mounts the preview afresh (and re-mints) when previewKey changes", async () => {
    const fetchSpy = vi.mocked(fetch);
    const mintCalls = () =>
      fetchSpy.mock.calls.filter(([input]) => String(input).endsWith("/artifacts")).length;

    const { rerender } = renderViewer("<html></html>", true, "page.html", {
      viewMode: "preview",
      previewKey: 0,
    });
    await screen.findByTitle("HTML preview");
    expect(mintCalls()).toBe(1);

    // A bumped previewKey (revoke) must replace the preview component, not
    // just re-render it — only a remount re-runs the entry mint.
    rerender(
      viewerElement("<html></html>", true, "page.html", { viewMode: "preview", previewKey: 1 }),
    );
    await waitFor(() => expect(mintCalls()).toBe(2));
  });

  // Each case starts from its own path: the scroll cache is module-level and outlives a test.
  it.each([
    ["another file", "a.html", "b.html", "conv_1"],
    ["the same path in another conversation", "shared.html", "shared.html", "conv_2"],
  ])(
    "opens %s at 100% zoom and without the first preview's scroll offset",
    async (_, path, nextPath, nextConversationId) => {
      vi.mocked(host.hasOmnigentHostFetcher).mockReturnValue(true);
      const html = "<html><head></head><body><p>report</p></body></html>";
      const opened = (filePath: string, conversationId: string) =>
        viewerElement(html, true, filePath, { viewMode: "preview", conversationId });
      const { rerender } = render(opened(path, "conv_1"));
      const { port, send, init } = await connectHtmlPreviewBridge(
        await screen.findByTitle<HTMLIFrameElement>("HTML preview"),
      );
      expect(init.restoreScroll).toMatchObject({ top: 0 });
      send({ type: BRIDGE_MSG.scroll, top: 760 });
      // Port messages arrive in order, so the zoom also shows the offset was handled.
      send({ type: BRIDGE_MSG.zoom, action: "in" });
      const zoomBox = () => screen.getByTitle("HTML preview").parentElement as HTMLElement;
      await waitFor(() => expect(zoomBox().style.transform).toBe("scale(1.1)"));

      // The content stays loaded, as it does for a cached file.
      rerender(opened(nextPath, nextConversationId));
      const nextFrame = await connectHtmlPreviewBridge(
        await screen.findByTitle<HTMLIFrameElement>("HTML preview"),
      );
      expect(zoomBox().style.transform).toBe("");
      expect(nextFrame.init.restoreScroll).toMatchObject({ top: 0 });
      port.close();
      nextFrame.port.close();

      rerender(opened(path, "conv_1"));
      const restored = await connectHtmlPreviewBridge(
        await screen.findByTitle<HTMLIFrameElement>("HTML preview"),
      );
      expect(restored.init.restoreScroll).toMatchObject({ top: 760 });
      restored.port.close();
    },
  );

  it("withholds annotation and Add comment controls on server shared folder HTML previews", async () => {
    vi.mocked(host.hasOmnigentHostFetcher).mockReturnValue(true);
    const onAnnotateControlChange = vi.fn();
    try {
      renderViewer(
        "<html><body><p>shared doc</p></body></html>",
        true,
        "server:sf_shared/page.html",
        {
          viewMode: "preview",
          onAnnotateControlChange,
        },
      );
      const iframe = await screen.findByTitle<HTMLIFrameElement>("HTML preview");
      const { port, send } = await connectHtmlPreviewBridge(iframe);
      const annotateInit = (
        vi.mocked(iframe.contentWindow!.postMessage).mock.calls as unknown as [
          { type?: string; nonce?: string },
          string?,
          MessagePort[]?,
        ][]
      ).find(([message]) => message.type === "annotate:init");
      if (annotateInit) {
        const annotatePort = annotateInit[2]?.[0];
        annotatePort?.postMessage({
          source: ANNOTATE_SOURCE,
          nonce: annotateInit[0].nonce,
          type: "annotate:ready",
        });
      }
      send({
        type: BRIDGE_MSG.selection,
        text: "shared doc",
        occ: 0,
        prefix: "",
        suffix: "",
        rect: { left: 0, top: 0, right: 10, bottom: 10 },
      });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
      expect(onAnnotateControlChange.mock.calls.filter(([control]) => control !== null)).toEqual(
        [],
      );
      expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
      port.close();
    } finally {
      vi.mocked(host.hasOmnigentHostFetcher).mockReturnValue(false);
    }
  });
});

describe("CodeViewer rendered previews skip Shiki highlighting", () => {
  // Rendered previews use their own surfaces and never consume Shiki tokens, so
  // tokenizing the whole file is wasted work that can freeze a large file.

  it("does not tokenize the file when rendering the HTML preview", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/artifacts")) {
          return new Response(
            JSON.stringify({ url: "/v1/artifacts/test-token/report.html", nonce: "n" }),
            { status: 200 },
          );
        }
        return new Response("<!doctype html><html><body><p>hello</p></body></html>", {
          status: 200,
        });
      }),
    );
    vi.mocked(highlightCode).mockClear();
    renderViewer("<!doctype html><html><body><p>hello</p></body></html>", true, "report.html", {
      viewMode: "preview",
    });
    expect(await screen.findByTitle("HTML preview")).not.toBeNull();
    expect(highlightCode).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("tokenizes markdown only on entering source view, not across preview transitions", () => {
    const fileQuery = makeFileQuery("# heading");
    const build = (viewMode: "preview" | "source") => (
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="notes.md"
        fileQuery={fileQuery}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode={viewMode}
      />
    );
    vi.mocked(highlightCode).mockClear();
    const { rerender } = render(build("preview"));
    expect(highlightCode).not.toHaveBeenCalled();

    rerender(build("source"));
    expect(highlightCode).toHaveBeenCalled();

    vi.mocked(highlightCode).mockClear();
    rerender(build("preview"));
    expect(highlightCode).not.toHaveBeenCalled();
  });

  // `.ipynb` and `.txt` both detect as "text", so only the notebook path makes
  // this a rendered preview; toggling it must start and stop highlighting even
  // though the language never changes.
  it("toggles highlighting when notebook eligibility changes with the language unchanged", () => {
    const fileQuery = makeFileQuery(MINIMAL_NB);
    const build = (path: string) => (
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={path}
        fileQuery={fileQuery}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="preview"
      />
    );
    vi.mocked(highlightCode).mockClear();
    const { rerender } = render(build("analysis.ipynb"));
    expect(highlightCode).not.toHaveBeenCalled();

    rerender(build("analysis.txt"));
    expect(highlightCode).toHaveBeenCalled();

    vi.mocked(highlightCode).mockClear();
    rerender(build("analysis.ipynb"));
    expect(highlightCode).not.toHaveBeenCalled();
  });
});

describe("CodeViewer image rendering", () => {
  // jsdom implements neither URL.createObjectURL nor revokeObjectURL; ImageViewer
  // calls both, so stub them and capture the blob it encodes.
  let createdBlob: Blob | null;

  beforeEach(() => {
    createdBlob = null;
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn((blob: Blob) => {
        createdBlob = blob;
        return "blob:mock-object-url";
      }),
      revokeObjectURL: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function renderImage(contentType: string, path = "logo.png", truncated = false) {
    return render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={path}
        fileQuery={makeImageQuery(contentType, truncated)}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
      { wrapper: Providers },
    );
  }

  it("renders a binary PNG as a blob-backed <img>, not source or placeholder", async () => {
    renderImage("image/png", "assets/logo.png");

    // alt is the basename; the src is the stubbed object URL — i.e. the image is
    // shown through a blob, never the base64 placeholder or Monaco/Shiki source.
    const img = (await screen.findByAltText("logo.png")) as HTMLImageElement;
    expect(img.getAttribute("src")).toBe("blob:mock-object-url");
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
    expect(screen.queryByText(/binary file/i)).toBeNull();

    // The blob handed to createObjectURL carries the server's MIME type and the
    // decoded PNG bytes (base64 round-trips through fileContentToBlob's atob path).
    expect(createdBlob?.type).toBe("image/png");
    expect(createdBlob?.size).toBe(atob(PNG_BASE64).length);
  });

  it("shows the truncated banner when a binary image was truncated", () => {
    renderImage("image/png", "logo.png", true);
    expect(screen.getByText(/too large to load fully/)).toBeDefined();
  });

  it("routes by content_type over extension (image MIME on a .txt name)", async () => {
    renderImage("image/png", "data.txt");
    expect(await screen.findByAltText("data.txt")).toBeDefined();
  });

  it("opens the shared zoom lightbox when the image is clicked", async () => {
    render(
      <ImageLightboxProvider>
        <CodeViewer
          markdownSourceFallback={false}
          conversationId="conv_1"
          path="assets/logo.png"
          fileQuery={makeImageQuery("image/png")}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
          panelOpen={true}
          searchOpen={false}
          setSearchOpen={() => {}}
          searchInputRef={noopRef}
          viewMode="source"
        />
      </ImageLightboxProvider>,
      { wrapper: Providers },
    );

    const img = (await screen.findByAltText("logo.png")) as HTMLImageElement;
    // No lightbox until the user clicks the inline image.
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(img);

    // The Radix Dialog is now open with the zoom controls from the lightbox.
    expect(await screen.findByRole("dialog")).toBeDefined();
    expect(screen.getByLabelText("Zoom in")).toBeDefined();
    expect(screen.getByLabelText("Zoom out")).toBeDefined();
  });

  it("publishes the annotate toggle once the image loads and suspends the zoom click in the mode", async () => {
    const onAnnotateControlChange = vi.fn();
    render(
      <ImageLightboxProvider>
        <CodeViewer
          markdownSourceFallback={false}
          conversationId="conv_1"
          path="assets/logo.png"
          fileQuery={makeImageQuery("image/png")}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
          panelOpen={true}
          searchOpen={false}
          setSearchOpen={() => {}}
          searchInputRef={noopRef}
          viewMode="source"
          onAnnotateControlChange={onAnnotateControlChange}
        />
      </ImageLightboxProvider>,
      { wrapper: Providers },
    );

    const img = (await screen.findByAltText("logo.png")) as HTMLImageElement;
    expect(onAnnotateControlChange).not.toHaveBeenCalledWith(
      expect.objectContaining({ on: false }),
    );
    fireEvent.load(img);
    await waitFor(() =>
      expect(onAnnotateControlChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ on: false }),
      ),
    );

    const toggle = onAnnotateControlChange.mock.lastCall![0].toggle as () => void;
    act(() => toggle());
    await waitFor(() =>
      expect(onAnnotateControlChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ on: true }),
      ),
    );
    expect(screen.getByTestId("region-select-layer").dataset.active).toBe("true");
    fireEvent.click(img);
    expect(screen.queryByRole("dialog")).toBeNull();

    // Escape acts only while the preview is on screen (jsdom has no layout).
    const rects = vi
      .spyOn(HTMLElement.prototype, "getClientRects")
      .mockReturnValue({ length: 1 } as unknown as DOMRectList);
    const escape = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      document.body.dispatchEvent(escape);
    });
    rects.mockRestore();
    expect(escape.defaultPrevented).toBe(true);
    await waitFor(() =>
      expect(onAnnotateControlChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ on: false }),
      ),
    );
  });
});

describe("CodeViewer PDF routing", () => {
  function renderPdf(
    contentType: string | null = "application/pdf",
    path = "report.pdf",
    truncated = false,
    comments: Comment[] = [],
    addressedComments: Comment[] = [],
    activeSelection: CodeViewerProps["activeSelection"] = null,
  ) {
    return render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={path}
        fileQuery={makePdfQuery(contentType, truncated)}
        comments={comments}
        addressedComments={addressedComments}
        activeSelection={activeSelection}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
    );
  }

  it("routes a .pdf to the PDF viewer, not the binary placeholder", async () => {
    renderPdf();
    const stub = await screen.findByTestId("pdf-viewer-stub");
    expect(stub).toBeDefined();
    expect(stub).toHaveAttribute("data-search-open", "false");
    expect(screen.queryByText(/binary file/i)).toBeNull();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("forwards searchOpen and searchFocusNonce to PdfViewer", async () => {
    render(
      <CodeViewer
        conversationId="conv_1"
        path="docs/report.pdf"
        fileQuery={makeFileQuery("")}
        binaryQuery={
          {
            data: {
              blob: new Blob([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
                type: "application/pdf",
              }),
              contentType: "application/pdf",
              bytes: 4,
              fingerprint: "4:application/pdf:1:2",
            },
            isLoading: false,
            isLoadingError: false,
            error: null,
            refetch: vi.fn(),
          } as unknown as NonNullable<React.ComponentProps<typeof CodeViewer>["binaryQuery"]>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={true}
        setSearchOpen={() => {}}
        searchFocusNonce={3}
        searchInputRef={noopRef}
        viewMode="source"
        markdownSourceFallback={false}
      />,
    );
    const stub = await screen.findByTestId("pdf-viewer-stub");
    expect(stub).toHaveAttribute("data-search-open", "true");
    expect(stub).toHaveAttribute("data-search-focus-nonce", "3");
  });

  it("routes by content_type over extension (pdf MIME on a .bin name)", async () => {
    renderPdf("application/pdf", "data.bin");
    expect(await screen.findByTestId("pdf-viewer-stub")).toBeDefined();
  });

  it("falls back to the .pdf extension when content type is null", async () => {
    renderPdf(null, "report.pdf");
    expect(await screen.findByTestId("pdf-viewer-stub")).toBeDefined();
  });

  it("renders an addressed anchor only while that comment is active", async () => {
    const open = { id: "open", status: "draft" } as Comment;
    const addressed = { id: "addressed", status: "addressed" } as Comment;

    renderPdf("application/pdf", "report.pdf", false, [open], [addressed]);
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute(
      "data-comment-ids",
      "open",
    );

    cleanup();
    renderPdf("application/pdf", "report.pdf", false, [open], [addressed], {
      start_index: 0,
      end_index: 1,
      anchor_content: "anchor",
      comment_id: "addressed",
    });
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute(
      "data-comment-ids",
      "open,addressed",
    );
  });

  it("passes canEdit=false to PdfViewer for server shared folders and true for workspace files", async () => {
    renderPdf("application/pdf", "docs/report.pdf");
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute("data-can-edit", "true");

    cleanup();
    renderPdf("application/pdf", "server:sf_shared/guide.pdf");
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute("data-can-edit", "false");

    cleanup();
    render(
      <CodeViewer
        conversationId="conv_1"
        path="server:sf_shared/guide.pdf"
        fileQuery={makeFileQuery("")}
        binaryQuery={
          {
            data: {
              blob: new Blob([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
                type: "application/pdf",
              }),
              contentType: "application/pdf",
              bytes: 4,
              fingerprint: "4:application/pdf:1:2",
            },
            isLoading: false,
            isLoadingError: false,
            error: null,
            refetch: vi.fn(),
          } as unknown as NonNullable<React.ComponentProps<typeof CodeViewer>["binaryQuery"]>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
        markdownSourceFallback={false}
      />,
    );
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute("data-can-edit", "false");
  });
});

describe("CodeViewer 3D model routing", () => {
  // A base64 model payload stands in for a binary STL/3MF the server returns
  // (encoding="base64"); ASCII OBJ arrives as utf-8. Either way the file must
  // route to <ModelViewer>, not the binary-rejection placeholder or Monaco.
  function makeModelQuery(
    encoding: "base64" | "utf-8",
    contentType: string | null,
  ): ReturnType<typeof useFileContent> {
    return {
      data: { content: "AAAA", encoding, content_type: contentType, truncated: false },
      isLoading: false,
      isError: false,
      isSuccess: true,
      error: null,
    } as unknown as ReturnType<typeof useFileContent>;
  }

  function renderModel(path: string, encoding: "base64" | "utf-8", contentType: string | null) {
    return render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={path}
        fileQuery={makeModelQuery(encoding, contentType)}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
    );
  }

  it("routes a binary .stl to the 3D model viewer, not the binary placeholder", async () => {
    renderModel("parts/widget.stl", "base64", "application/octet-stream");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByText(/binary file/i)).toBeNull();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("routes an ASCII .obj (utf-8) to the 3D model viewer, not raw source", async () => {
    renderModel("mesh.obj", "utf-8", "text/plain");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("routes a .3mf to the 3D model viewer", async () => {
    renderModel("assembly.3mf", "base64", "application/octet-stream");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
  });

  it.each([
    ["scene.glb", "base64", "application/octet-stream"],
    ["scene.gltf", "utf-8", "application/json"],
    ["character.fbx", "base64", "application/octet-stream"],
  ] as const)("routes %s to the 3D model viewer", async (path, encoding, contentType) => {
    renderModel(path, encoding, contentType);
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByText(/binary file/i)).toBeNull();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("routes by content_type when the extension is unknown (MIME-only)", async () => {
    // A file with no recognizable model extension but a model MIME must still
    // route to the viewer — dispatch and loader selection share one resolver.
    renderModel("download", "base64", "model/stl");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByText(/binary file/i)).toBeNull();
  });

  it("routes a 3MF by content_type when the extension is absent (MIME-only)", async () => {
    // Same MIME-only resolver path for 3MF: no recognizable model extension but
    // a model/3mf content type must still route to the viewer.
    renderModel("download", "base64", "model/3mf");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByText(/binary file/i)).toBeNull();
  });

  it("routes a GLB by content_type when the extension is absent (MIME-only)", async () => {
    renderModel("download", "base64", "model/gltf-binary");
    expect(await screen.findByTestId("model-viewer-stub")).toBeDefined();
    expect(screen.queryByText(/binary file/i)).toBeNull();
  });
});

describe("CodeViewer raw binary preview path", () => {
  const emptyFileQuery = {
    data: undefined,
    isLoading: false,
    isLoadingError: false,
    isError: false,
    isSuccess: false,
    error: null,
  } as unknown as ReturnType<typeof useFileContent>;

  function renderRawBinary(path: string, binaryQuery: ReturnType<typeof useBinaryFilePreview>) {
    return render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={path}
        fileQuery={emptyFileQuery}
        binaryQuery={binaryQuery}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen={true}
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
      { wrapper: Providers },
    );
  }

  it("renders a raw image Blob without calling atob", async () => {
    let createdBlob: Blob | null = null;
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn((blob: Blob) => {
        createdBlob = blob;
        return "blob:raw-image";
      }),
      revokeObjectURL: vi.fn(),
    });
    const atobSpy = vi.spyOn(globalThis, "atob");
    const rawBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: "image/png" });

    renderRawBinary("assets/photo.png", {
      data: {
        blob: rawBlob,
        contentType: "image/png",
        bytes: 4,
        fingerprint: "4:image/png:1:2",
        pollable: false,
      },
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);

    const img = (await screen.findByAltText("photo.png")) as HTMLImageElement;
    expect(img.getAttribute("src")).toBe("blob:raw-image");
    expect(createdBlob).toBe(rawBlob);
    expect(atobSpy).not.toHaveBeenCalled();

    atobSpy.mockRestore();
    vi.unstubAllGlobals();
  });

  it("passes the raw Blob directly to PdfViewer and ModelViewer", async () => {
    const pdfBlob = new Blob([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      type: "application/pdf",
    });
    renderRawBinary("docs/report.pdf", {
      data: {
        blob: pdfBlob,
        contentType: "application/pdf",
        bytes: 4,
        fingerprint: "4:application/pdf:1:2",
        pollable: false,
      },
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute("data-has-blob", "true");

    cleanup();
    renderRawBinary("docs/large.pdf", {
      data: {
        pdfRange: {
          url: "/v1/sessions/conv_1/resources/environments/default/filesystem/docs/large.pdf?download=true&wake=false",
          totalBytes: 5 * 1024 * 1024,
          initialBytes: new Uint8Array([0x25, 0x50, 0x44, 0x46]),
          chunkSize: 65536,
        },
        contentType: "application/pdf",
        bytes: 5 * 1024 * 1024,
        fingerprint: "5242880:application/pdf:1:2",
        pollable: false,
      },
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    const rangeStub = await screen.findByTestId("pdf-viewer-stub");
    expect(rangeStub).toHaveAttribute("data-has-pdf-range", "true");
    expect(rangeStub).toHaveAttribute("data-has-blob", "false");

    cleanup();
    const stlBlob = new Blob([new Uint8Array([1, 2, 3, 4])], { type: "model/stl" });
    renderRawBinary("cad/part.stl", {
      data: {
        blob: stlBlob,
        contentType: "model/stl",
        bytes: 4,
        fingerprint: "4:model/stl:1:2",
        pollable: false,
      },
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    expect(await screen.findByTestId("model-viewer-stub")).toHaveAttribute("data-has-blob", "true");
  });

  it("prefers server MIME over extension on the raw binary path", async () => {
    const pdfBlob = new Blob([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      type: "application/pdf",
    });
    renderRawBinary("links/report.png", {
      data: {
        blob: pdfBlob,
        contentType: "application/pdf",
        bytes: 4,
        fingerprint: "4:application/pdf:1:2",
        pollable: false,
      },
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    expect(await screen.findByTestId("pdf-viewer-stub")).toHaveAttribute("data-has-blob", "true");
  });

  it.each([
    [
      "assets/huge.png",
      "Image is too large to preview (64 MiB limit). Download it to view locally.",
    ],
    ["docs/huge.pdf", "PDF is too large to preview (64 MiB limit). Download it to view locally."],
    ["cad/huge.stl", "Model is too large to preview (64 MiB limit). Download it to view locally."],
  ])("shows the stated preview size limit for %s", (path, expected) => {
    renderRawBinary(path, {
      data: undefined,
      isLoading: false,
      isLoadingError: true,
      error: new FilePreviewTooLargeError(BINARY_PREVIEW_MAX_BYTES),
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    expect(screen.getByText(expected)).toBeDefined();
  });

  it("renders nothing instead of the binary placeholder while an offline binaryQuery is idle", () => {
    renderRawBinary("assets/photo.png", {
      data: undefined,
      isLoading: false,
      isLoadingError: false,
      error: null,
    } as unknown as ReturnType<typeof useBinaryFilePreview>);
    expect(screen.queryByText(/Preview not available/)).toBeNull();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });
});

describe("CodeViewer .ipynb routing", () => {
  it("renders the notebook preview in preview mode", () => {
    renderViewer(MINIMAL_NB, true, "analysis.ipynb", { viewMode: "preview" });
    expect(screen.getByRole("heading", { name: "Notebook Title" })).toBeDefined();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("keeps raw-JSON Monaco as the source-view escape hatch", () => {
    renderViewer(MINIMAL_NB, true, "analysis.ipynb", { viewMode: "source" });
    expect(screen.getByTestId("monaco-editor-stub")).toBeDefined();
  });

  it("warns about truncated notebooks instead of rendering silently-incomplete cells", () => {
    renderViewer(MINIMAL_NB.slice(0, 40), true, "analysis.ipynb", {
      viewMode: "preview",
      truncated: true,
    });
    // Truncated JSON cannot parse — the preview shows its parse-error state…
    expect(screen.getByText(/Cannot render notebook/)).toBeDefined();
    // …and the shared truncation banner is stacked above it.
    expect(screen.getByText(/truncated/i)).toBeDefined();
  });
});

describe("CodeViewer data-file routing", () => {
  const CITIES = "city,people\nOslo,700000\n";

  it("renders a CSV as a table in preview mode", () => {
    renderViewer(CITIES, true, "sales.csv", { viewMode: "preview" });
    expect(screen.getByRole("table", { name: "sales.csv" })).toBeDefined();
    expect(screen.getByRole("cell", { name: "Oslo" })).toBeDefined();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("keeps the raw text in source mode", async () => {
    renderViewer(CITIES, true, "sales.csv", { viewMode: "source" });
    // Monaco loads lazily.
    expect(await screen.findByTestId("monaco-editor-stub")).toBeDefined();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("tables a CSV the server sent as base64 instead of calling it binary", () => {
    // "café" in Windows-1252, which isn't valid UTF-8.
    const latin1 = btoa("name\ncaf\u00e9");
    renderViewer(latin1, true, "sales.csv", { viewMode: "preview", encoding: "base64" });
    expect(screen.getByRole("cell", { name: "café" })).toBeDefined();
    expect(screen.queryByText(/Preview not available/)).toBeNull();
  });

  it("opens find in the table and finds again after filtering, sorting or emptying", async () => {
    // jsdom has neither layout nor the CSS Custom Highlight API the find bar uses.
    const rangeRect = Object.getOwnPropertyDescriptor(Range.prototype, "getBoundingClientRect");
    const scrollBy = Object.getOwnPropertyDescriptor(Element.prototype, "scrollBy");
    Range.prototype.getBoundingClientRect = () => ({ top: 0, bottom: 0 }) as DOMRect;
    Element.prototype.scrollBy = () => {};
    // The text of the cell holding the current match.
    let currentCell: string | null = null;
    vi.stubGlobal(
      "Highlight",
      class {
        ranges: Range[];
        constructor(...ranges: Range[]) {
          this.ranges = ranges;
        }
        add(range: Range) {
          this.ranges.push(range);
        }
      },
    );
    vi.stubGlobal("CSS", {
      highlights: {
        set: (name: string, highlight: { ranges: Range[] }) => {
          if (name.endsWith("-current")) {
            currentCell = highlight.ranges[0]?.startContainer.textContent ?? null;
          }
        },
        delete: () => {},
      },
    });
    try {
      // The viewer's find request opens find in the table.
      const options = { viewMode: "preview", searchOpen: true } as const;
      const view = renderViewer("name\nalpha\nbeta\nalpha two\n", true, "sales.csv", options);
      fireEvent.change(screen.getByPlaceholderText("Find…"), { target: { value: "alpha" } });
      expect(screen.getByText("1 / 2")).toBeDefined();
      expect(currentCell).toBe("alpha");

      const filter = screen.getByRole("textbox", { name: "Filter name" });
      fireEvent.change(filter, { target: { value: "beta" } });
      expect(screen.getByText("No results")).toBeDefined();
      fireEvent.change(filter, { target: { value: "" } });
      expect(screen.getByText("1 / 2")).toBeDefined();

      // Sorted descending, "alpha two" comes before "alpha", and find follows.
      const sort = screen.getByRole("button", { name: "Sort by name" });
      fireEvent.click(sort);
      fireEvent.click(sort);
      expect(screen.getByText("1 / 2")).toBeDefined();
      expect(currentCell).toBe("alpha two");

      // The file is emptied on disk and refreshed at the same path.
      view.rerender(viewerElement("", true, "sales.csv", options));
      expect(screen.getByText(/This file has no rows/)).toBeDefined();
      expect(screen.getByText("No results")).toBeDefined();

      // A workbook refreshed into one the preview can't read leaves no stale matches.
      const book = { ...options, encoding: "base64" } as const;
      const workbook = readFileSync("src/shell/__fixtures__/sales.xlsx").toString("base64");
      view.rerender(viewerElement(workbook, true, "sales.xlsx", book));
      await screen.findByRole("tab", { name: "Sales" });
      fireEvent.change(screen.getByPlaceholderText("Find…"), { target: { value: "West" } });
      expect(screen.getByText("1 / 1")).toBeDefined();
      view.rerender(viewerElement(btoa("not a zip"), true, "sales.xlsx", book));
      await screen.findByRole("alert");
      expect(screen.getByText("No results")).toBeDefined();
    } finally {
      vi.unstubAllGlobals();
      for (const [target, name, original] of [
        [Range.prototype, "getBoundingClientRect", rangeRect],
        [Element.prototype, "scrollBy", scrollBy],
      ] as const) {
        if (original) Object.defineProperty(target, name, original);
        else Reflect.deleteProperty(target, name);
      }
    }
  });

  it("reads a workbook the server sent as UTF-8 text because its bytes allowed it", async () => {
    // A stored workbook whose every byte is ASCII, so the file API returns it as text.
    const workbook = readFileSync("src/shell/__fixtures__/ascii-stored.xlsx", "utf8");
    renderViewer(workbook, true, "plain.xlsx", { viewMode: "preview", encoding: "utf-8" });
    expect(await screen.findByRole("cell", { name: "pens" })).toBeDefined();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("restores a workbook's saved scroll position once its table has loaded", async () => {
    // The preview first shows "Reading the file…" (no scroller); the restore
    // must wait for the table rather than give up on the placeholder.
    saveScrollTop("viewer-preview:conv_1:sales.xlsx", 300);
    const workbook = readFileSync("src/shell/__fixtures__/sales.xlsx").toString("base64");
    renderViewer(workbook, true, "sales.xlsx", { viewMode: "preview", encoding: "base64" });
    expect(screen.getByText(/Reading the file/)).toBeDefined();
    await screen.findByRole("tab", { name: "Sales" });
    const scroller = document.querySelector<HTMLElement>("[data-preview-scroll]");
    await waitFor(() => expect(scroller?.scrollTop).toBe(300));
  });

  it("opens an Excel workbook on its table even in source mode", async () => {
    const workbook = readFileSync("src/shell/__fixtures__/sales.xlsx").toString("base64");
    renderViewer(workbook, true, "sales.xlsx", { viewMode: "source", encoding: "base64" });
    expect(await screen.findByRole("tab", { name: "Sales" })).toBeDefined();
    expect(screen.queryByText(/Preview not available/)).toBeNull();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
  });

  it("shows the shared truncation banner for a partial file", () => {
    renderViewer(CITIES, true, "sales.csv", { viewMode: "preview", truncated: true });
    expect(screen.getByText(/too large to load fully/)).toBeDefined();
    expect(screen.getByTestId("data-table-summary").textContent).toContain("At least 1 row ");
  });
});

describe("CodeViewer Vega-Lite routing", () => {
  const spec = JSON.stringify({
    data: { values: [{ day: "Mon", visits: 4 }] },
    mark: "bar",
    encoding: {
      x: { field: "day", type: "nominal" },
      y: { field: "visits", type: "quantitative" },
    },
  });

  it("draws the chart in preview mode and keeps JSON source as the escape hatch", async () => {
    const { unmount } = renderViewer(spec, true, "charts/visits.vl.json", { viewMode: "preview" });
    const chart = await screen.findByTestId("vega-lite-chart");
    await waitFor(() => expect(chart.querySelector("g.mark-rect path")).not.toBeNull());
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
    unmount();

    renderViewer(spec, true, "charts/visits.vl.json", { viewMode: "source" });
    expect(await screen.findByTestId("monaco-editor-stub")).toBeDefined();
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();
  });

  it("leaves Cmd+F to the browser in chart preview", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    renderViewer(spec, true, "charts/visits.vl.json", { viewMode: "preview" });

    const event = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
  });

  it("asks for the source view instead of charting a truncated file", () => {
    renderViewer(spec.slice(0, 20), true, "visits.vega-lite.json", {
      viewMode: "preview",
      truncated: true,
    });
    expect(screen.getByText(/too large to draw as a chart/)).toBeDefined();
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();
  });
});

describe("source line navigation", () => {
  it("centers and highlights the requested Markdown source line", () => {
    const scroll = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scroll;
    try {
      renderViewer("first\nsecond\nthird", true, "notes.md", { position: { line: 2 } });
      const line = screen.getByText("second").closest("[data-line]")?.parentElement?.parentElement;
      expect(scroll).toHaveBeenCalledWith({ block: "center" });
      expect(scroll.mock.instances.at(-1)).toBe(line);
      expect(line).toHaveClass("bg-yellow-200/40");
    } finally {
      HTMLElement.prototype.scrollIntoView = original;
    }
  });

  it.each([
    ["inside the file", 2, 4, ["two", "three", "four"]],
    ["past the end of the file", 4, 99, ["four", "five"]],
  ])(
    "highlights every line of a cited range %s and centers its first line",
    (_label, line, endLine, cited) => {
      const scroll = vi.fn();
      const original = HTMLElement.prototype.scrollIntoView;
      HTMLElement.prototype.scrollIntoView = scroll;
      try {
        renderViewer("one\ntwo\nthree\nfour\nfive", true, "notes.md", {
          position: { line, endLine },
        });
        const row = (text: string) =>
          screen.getByText(text).closest("[data-line]")?.parentElement?.parentElement;
        expect(scroll.mock.instances.at(-1)).toBe(row(cited[0]));
        for (const text of ["one", "two", "three", "four", "five"]) {
          if (cited.includes(text)) expect(row(text)).toHaveClass("bg-yellow-200/40");
          else expect(row(text)).not.toHaveClass("bg-yellow-200/40");
        }
      } finally {
        HTMLElement.prototype.scrollIntoView = original;
      }
    },
  );
});

it.each([true, false])(
  "clamps Markdown citations to the last loaded line (truncated=%s)",
  (truncated) => {
    const scroll = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scroll;
    try {
      renderViewer("first\nlast", true, "notes.md", { truncated, position: { line: 5000 } });
      const last = screen.getByText("last").closest("[data-line]")?.parentElement?.parentElement;
      expect(scroll.mock.instances.at(-1)).toBe(last);
      expect(last).toHaveClass("bg-yellow-200/40");
    } finally {
      HTMLElement.prototype.scrollIntoView = original;
    }
  },
);

describe("large Markdown source fallback", () => {
  const large = "# Large heading\n\n" + "a".repeat(MAX_RICH_MARKDOWN_BYTES + 1);

  it("edits in Monaco from source mode", async () => {
    vi.mocked(highlightCode).mockClear();
    renderViewer(large, true, "large.md", { viewMode: "source", markdownSourceFallback: true });
    expect(await screen.findByTestId("monaco-editor-stub")).toBeVisible();
    expect(screen.getByTestId("monaco-editor-stub")).toHaveAttribute("data-large-markdown", "true");
    expect(highlightCode).not.toHaveBeenCalled();
    expect(screen.queryByText(/too large to load fully/)).not.toBeInTheDocument();
  });

  it("renders the preview, whose edit hint opens source", async () => {
    vi.mocked(highlightCode).mockClear();
    const onRequestEditMode = vi.fn();
    renderViewer(large, true, "large.md", {
      viewMode: "preview",
      markdownSourceFallback: true,
      onRequestEditMode,
    });
    expect(await screen.findByRole("heading", { name: "Large heading" })).toBeVisible();
    expect(screen.queryByTestId("monaco-editor-stub")).not.toBeInTheDocument();
    expect(highlightCode).not.toHaveBeenCalled();
    expect(document.querySelector(".markdown-preview")?.className).toContain(
      "content-visibility:auto",
    );
    fireEvent.click(screen.getByRole("button", { name: /switch to edit mode/i }));
    expect(onRequestEditMode).toHaveBeenCalledOnce();
  });

  it("chunks the preview's blocks and keeps every heading in the table of contents", async () => {
    const blocks = Array.from({ length: 70 }, (_, i) => (i % 10 ? `para ${i}` : `## Part ${i}`));
    renderViewer(blocks.join("\n\n"), true, "large.md", {
      viewMode: "preview",
      markdownSourceFallback: true,
      tocOpen: true,
    });
    const nav = await screen.findByRole("navigation", { name: "Table of contents" });
    expect(within(nav).getAllByRole("button", { name: /Part/ })).toHaveLength(7);
    const root = document.querySelector(".markdown-preview");
    expect([...(root?.children ?? [])].map((chunk) => chunk.children.length)).toEqual([32, 32, 6]);
    expect(root?.querySelectorAll(":scope > :not([data-md-chunk])")).toHaveLength(0);
  });
});

it("reuses a large document's rendered preview across remounts", async () => {
  const big = (title: string) => `# ${title}\n\n${"word ".repeat(15_000)}`;
  const parsesOnMount = async (content: string, opts: RenderViewerOpts = {}) => {
    slugRuns.count = 0;
    const view = renderViewer(content, true, "big.md", { viewMode: "preview", ...opts });
    await screen.findByRole("heading");
    view.unmount();
    return slugRuns.count;
  };
  expect(await parsesOnMount(big("Cached"))).toBeGreaterThan(0);
  expect(await parsesOnMount(big("Cached"))).toBe(0);
  // Chunking is part of the key, so the deferred preview is not the cached plain one.
  expect(await parsesOnMount(big("Cached"), { markdownSourceFallback: true })).toBeGreaterThan(0);
  expect(await parsesOnMount(big("Other"))).toBeGreaterThan(0);
  expect(await parsesOnMount("# Small")).toBeGreaterThan(0);
  expect(await parsesOnMount("# Small")).toBeGreaterThan(0);
});

it("does not re-parse the Markdown preview when only unrelated props change", async () => {
  slugRuns.count = 0;
  const opts = { viewMode: "preview" } as const;
  const view = render(viewerElement("# Stable", true, "notes.md", opts));
  expect(await screen.findByRole("heading", { name: "Stable" })).toBeVisible();
  const parsesAfterMount = slugRuns.count;
  expect(parsesAfterMount).toBeGreaterThan(0);
  view.rerender(viewerElement("# Stable", true, "notes.md", { ...opts, mediaActive: false }));
  view.rerender(viewerElement("# Stable", false, "notes.md", opts));
  expect(slugRuns.count).toBe(parsesAfterMount);
  expect(document.querySelector(".markdown-preview")?.className).not.toContain(
    "content-visibility",
  );
  expect(document.querySelector("[data-md-chunk]")).toBeNull();
  view.rerender(viewerElement("# Changed", true, "notes.md", opts));
  expect(await screen.findByRole("heading", { name: "Changed" })).toBeVisible();
  expect(slugRuns.count).toBeGreaterThan(parsesAfterMount);
});

describe("CodeViewer refresh failures", () => {
  function renderQuery(fileQuery: ReturnType<typeof useFileContent>) {
    return render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="notes.md"
        fileQuery={fileQuery}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
    );
  }

  it("keeps the loaded file on screen when a refresh fails", () => {
    const { container } = renderQuery({
      ...makeFileQuery("still here"),
      isError: true,
      isRefetchError: true,
      isSuccess: false,
      error: new Error("502 Bad Gateway"),
    } as unknown as ReturnType<typeof useFileContent>);
    expect(container.textContent).toContain("still here");
    expect(container.textContent).not.toContain("Error loading file");
  });

  it.each([
    ["the rich editor", "notes.md", "editor" as const, "markdown-editor-stub"],
    ["Monaco", "main.ts", "source" as const, "monaco-editor-stub"],
  ])("lets %s switch to a file whose refresh is failing", (_editor, filePath, viewMode, stub) => {
    // Without settling, the editor would keep the previous file's document
    // while autosave targets this path.
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={filePath}
        fileQuery={
          {
            ...makeFileQuery("cached"),
            isError: true,
            isRefetchError: true,
            isSuccess: false,
          } as unknown as ReturnType<typeof useFileContent>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode={viewMode}
      />,
    );
    expect(screen.getByTestId(stub)).toHaveAttribute("data-settled", "true");
  });

  it("shows the error when the file never loaded", () => {
    const { container } = renderQuery({
      data: undefined,
      isLoading: false,
      isError: true,
      isLoadingError: true,
      isSuccess: false,
      error: new Error("404 Not Found"),
    } as unknown as ReturnType<typeof useFileContent>);
    expect(container.textContent).toContain("Error loading file: 404 Not Found");
  });

  it("offers an explicit Retry button when initial file load fails with 404", () => {
    const refetch = vi.fn();
    renderQuery({
      data: undefined,
      isLoading: false,
      isError: true,
      isLoadingError: true,
      isSuccess: false,
      error: Object.assign(new Error("404 Not Found"), { status: 404 }),
      refetch,
    } as unknown as ReturnType<typeof useFileContent>);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it("renders LargeTextViewer without mounting Monaco when largeText is provided", () => {
    const onOpenInEditor = vi.fn();
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="logs/huge.log"
        fileQuery={
          { data: undefined, isLoading: false } as unknown as ReturnType<typeof useFileContent>
        }
        largeText={{
          source: {
            url: "/v1/sessions/conv_1/resources/environments/default/filesystem/logs/huge.log?download=true&wake=false",
            totalBytes: 50 * 1024 * 1024,
            initialText: "2026-11-29 INFO startup complete\n",
            initialEndsWithNewline: true,
            nextByteOffset: 33,
            etag: '"huge-1"',
          },
          onOpenInEditor,
          onReload: vi.fn(),
        }}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
    );
    expect(screen.getByTestId("large-text-viewer")).toBeInTheDocument();
    expect(screen.queryByTestId("monaco-editor-stub")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Open in editor/i }));
    expect(onOpenInEditor).toHaveBeenCalledTimes(1);
  });

  it("shows binary notice without waiting on fileQuery when largeBinary is true", () => {
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="dump.raw"
        fileQuery={
          { data: undefined, isLoading: false } as unknown as ReturnType<typeof useFileContent>
        }
        largeBinary
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="source"
      />,
    );
    expect(screen.getByText("Preview not available for binary files.")).toBeInTheDocument();
  });
});

describe("CodeViewer Office preview routing", () => {
  it.each([
    ["docs/report.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
    ["sheets/budget.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"],
    [
      "slides/deck.pptx",
      "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ],
  ])("routes raw binary preview for %s into lazy OfficeViewer", async (filePath, contentType) => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], { type: contentType });
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path={filePath}
        fileQuery={
          { data: undefined, isLoading: false, isLoadingError: false } as unknown as ReturnType<
            typeof useFileContent
          >
        }
        binaryQuery={
          {
            data: { blob, contentType, bytes: 4, fingerprint: "4:office:1", pollable: false },
            isLoading: false,
            isLoadingError: false,
          } as unknown as ReturnType<typeof useBinaryFilePreview>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="preview"
      />,
    );
    const stub = await screen.findByTestId("office-viewer-stub");
    expect(stub).toHaveAttribute("data-path", filePath);
    expect(stub).toHaveAttribute("data-has-blob", "true");
  });

  it("renders a reason and clickable Download button when an Office file exceeds the size cap", () => {
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="slides/huge.pptx"
        fileQuery={
          { data: undefined, isLoading: false, isLoadingError: false } as unknown as ReturnType<
            typeof useFileContent
          >
        }
        binaryQuery={
          {
            data: undefined,
            isLoading: false,
            isLoadingError: true,
            error: new FilePreviewTooLargeError(25 * 1024 * 1024, 42 * 1024 * 1024),
          } as unknown as ReturnType<typeof useBinaryFilePreview>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="preview"
      />,
    );
    const alert = screen.getByTestId("binary-preview-too-large");
    expect(alert).toHaveTextContent("Office document is too large to preview");
    expect(alert).toHaveTextContent("42 MiB exceeds 25 MiB limit");
    expect(screen.getByRole("button", { name: "Download file" })).toBeInTheDocument();
  });

  it("labels MIME-detected Office aliases as Office document and omits boundary rounding noise", () => {
    const limit = 25 * 1024 * 1024;
    render(
      <CodeViewer
        markdownSourceFallback={false}
        conversationId="conv_1"
        path="uploads/alias.png"
        fileQuery={
          { data: undefined, isLoading: false, isLoadingError: false } as unknown as ReturnType<
            typeof useFileContent
          >
        }
        binaryQuery={
          {
            data: undefined,
            isLoading: false,
            isLoadingError: true,
            error: new FilePreviewTooLargeError(limit, limit + 1024, "office"),
          } as unknown as ReturnType<typeof useBinaryFilePreview>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={noopRef}
        viewMode="preview"
      />,
    );
    const alert = screen.getByTestId("binary-preview-too-large");
    expect(alert).toHaveTextContent("Office document is too large to preview (25 MiB limit).");
    expect(alert).not.toHaveTextContent("25.0 MiB exceeds");
  });
});
