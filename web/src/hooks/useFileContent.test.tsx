import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, cleanup, render, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type * as HostModule from "@/lib/host";
import type * as NativeBridgeModule from "@/lib/nativeBridge";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  isDatabricksWorkspace: vi.fn(() => false),
}));
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridgeModule>()),
  isAndroidShell: vi.fn(() => false),
  isIOSShell: vi.fn(() => false),
}));

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { isDatabricksWorkspace } from "@/lib/host";
import { isAndroidShell, isIOSShell } from "@/lib/nativeBridge";
import { useChatStore } from "@/store/chatStore";
import {
  BINARY_PREVIEW_MAX_BYTES,
  OFFICE_PREVIEW_MAX_BYTES,
  canDownloadImage,
  downloadImage,
  downloadWorkspaceFile,
  FILE_CONTENT_FAILING_POLL_MS,
  FILE_CONTENT_POLL_MAX_BYTES,
  FILE_CONTENT_POLL_MS,
  FilePreviewTooLargeError,
  fetchLargeTextByteRange,
  fetchWorkspaceBinaryPreview,
  fetchWorkspaceTextRangeProbe,
  fetchWorkspaceVideoBlob,
  fileContentPollInterval,
  fileContentToBlob,
  fileEndpointUrl,
  readBoundedBinaryPreviewResponse,
  triggerBrowserDownload,
  useBinaryFilePreview,
  useFileContent,
  useLargeTextPreview,
} from "./useFileContent";
import type { FileContentResponse } from "./useFileContent";
import { clearLargeTextFirstScreenCache } from "@/shell/largeTextHelpers";
import { useWriteFileContent } from "./useWriteFileContent";

const onlineMock = vi.mocked(useSessionRunnerOnline);
const hostOnlineMock = vi.mocked(useSessionHostOnline);
const chatStoreMock = vi.mocked(useChatStore);
const fetchMock = vi.fn();

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

function Wrap({ children }: { children: ReactNode }) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0 } },
  });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

function Probe({ id, path }: { id: string | undefined; path: string | null }) {
  useFileContent(id, path);
  return null;
}

async function flushMicrotasks() {
  await new Promise((resolve) => {
    setTimeout(resolve, 10);
  });
}

interface ChatStoreState {
  conversationId: string | null;
  sessionStatus: "idle" | "running" | "waiting" | "failed";
}

// `useChatStore` is a selector hook: state in, derived value out.
// Our consumer reads `s.conversationId` and `s.sessionStatus`.
function stubChatStore(state: Partial<ChatStoreState> = {}) {
  const full: ChatStoreState = {
    conversationId: null,
    sessionStatus: "idle",
    ...state,
  };
  chatStoreMock.mockImplementation((selector: unknown) => {
    if (typeof selector === "function") {
      return (selector as (s: ChatStoreState) => unknown)(full);
    }
    return undefined;
  });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockResolvedValue(
    jsonResponse({
      object: "session.environment.filesystem.file_content",
      path: "a.txt",
      content_type: "text/plain",
      encoding: "utf-8",
      content: "hi",
      bytes: 2,
    }),
  );
});

afterEach(() => {
  cleanup();
  clearLargeTextFirstScreenCache();
  vi.unstubAllGlobals();
  // restore (not just reset) so any `vi.spyOn` a test installs is removed even
  // if that test threw before its own cleanup — otherwise a leaked
  // `document.createElement` spy is recaptured as the "original" by the next
  // test and recurses infinitely.
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// fileContentToBlob
// ---------------------------------------------------------------------------

describe("fileContentToBlob", () => {
  it("produces a utf-8 blob with the server content_type", () => {
    const data: FileContentResponse = {
      object: "session.environment.filesystem.file_content",
      path: "hello.txt",
      content_type: "text/plain",
      encoding: "utf-8",
      content: "hello world",
      bytes: 11,
    };
    const blob = fileContentToBlob(data);
    expect(blob.type).toBe("text/plain");
    expect(blob.size).toBe(11);
  });

  it("falls back to text/plain when content_type is null for utf-8 files", () => {
    const data: FileContentResponse = {
      object: "session.environment.filesystem.file_content",
      path: "no-mime.txt",
      content_type: null,
      encoding: "utf-8",
      content: "x",
      bytes: 1,
    };
    expect(fileContentToBlob(data).type).toBe("text/plain");
  });

  it("decodes a base64 payload and uses the server content_type", () => {
    // "abc" in base64 is "YWJj"
    const data: FileContentResponse = {
      object: "session.environment.filesystem.file_content",
      path: "img.png",
      content_type: "image/png",
      encoding: "base64",
      content: "YWJj",
      bytes: 3,
    };
    const blob = fileContentToBlob(data);
    expect(blob.type).toBe("image/png");
    expect(blob.size).toBe(3);
  });

  it("falls back to application/octet-stream for base64 files without content_type", () => {
    const data: FileContentResponse = {
      object: "session.environment.filesystem.file_content",
      path: "bin.dat",
      content_type: null,
      encoding: "base64",
      content: "YWJj",
      bytes: 3,
    };
    expect(fileContentToBlob(data).type).toBe("application/octet-stream");
  });
});

// ---------------------------------------------------------------------------
// triggerBrowserDownload
// ---------------------------------------------------------------------------

describe("triggerBrowserDownload", () => {
  it("creates and clicks a synthetic link then removes it", () => {
    const blob = new Blob(["data"], { type: "text/plain" });
    const createdLinks: HTMLAnchorElement[] = [];
    const origCreateElement = document.createElement.bind(document);
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      const el = origCreateElement(tag);
      if (tag === "a") {
        vi.spyOn(el as HTMLAnchorElement, "click");
        createdLinks.push(el as HTMLAnchorElement);
      }
      return el;
    });
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn(() => "blob:fake"),
      revokeObjectURL: vi.fn(),
    });

    triggerBrowserDownload(blob, "output.txt");

    expect(createdLinks).toHaveLength(1);
    const link = createdLinks[0];
    expect(link.download).toBe("output.txt");
    expect(link.href).toContain("blob:fake");
    expect(link.click).toHaveBeenCalledOnce();
    // Element must have been removed from the DOM.
    expect(document.body.contains(link)).toBe(false);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:fake");

    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });
});

// ---------------------------------------------------------------------------
// downloadWorkspaceFile
// ---------------------------------------------------------------------------

function blobResponse(blob: Blob): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    blob: async () => blob,
  } as unknown as Response;
}

/** Capture every synthetic download link the code clicks, as `[href, download]`. */
function captureDownloadClicks(): [string, string][] {
  const clicked: [string, string][] = [];
  const origCreateElement = document.createElement.bind(document);
  vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
    const el = origCreateElement(tag);
    if (tag === "a")
      vi.spyOn(el as HTMLAnchorElement, "click").mockImplementation(() => {
        const a = el as HTMLAnchorElement;
        clicked.push([a.getAttribute("href") ?? "", a.download]);
      });
    return el;
  });
  return clicked;
}

const DOWNLOAD_URL =
  "/v1/sessions/sess_123/resources/environments/default/filesystem/src/main.py?download=true";

describe("downloadWorkspaceFile", () => {
  it("fetches complete video bytes with cancellation and encoded host paths", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response("complete recording", { headers: { "content-type": "video/webm" } }),
    );
    const signal = new AbortController().signal;
    const video = await fetchWorkspaceVideoBlob("sess_123", "/Users/me/demo clip.webm", signal);
    expect(video.type).toBe("video/webm");
    expect(await video.text()).toBe("complete recording");
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/sess_123/resources/environments/default/filesystem/Users/me/demo%20clip.webm?download=true&base=host",
      expect.objectContaining({ signal, cache: "no-store" }),
    );
  });

  it("cancels the video body on an HTTP error", async () => {
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({ cancel });
    fetchMock.mockResolvedValueOnce(
      new Response(body, { status: 503, statusText: "Service Unavailable" }),
    );
    await expect(fetchWorkspaceVideoBlob("sess_123", "demo.webm")).rejects.toThrow(
      "503 Service Unavailable",
    );
    await waitFor(() => expect(cancel).toHaveBeenCalledOnce());
  });

  it("clicks a link to the raw download URL so the browser streams it to disk", async () => {
    // A same-origin navigation shows in the browser's download UI at once and
    // never buffers the file in the page, unlike a fetch-then-Blob.
    const clicked = captureDownloadClicks();

    await downloadWorkspaceFile("sess_123", "src/main.py");

    expect(clicked).toEqual([[DOWNLOAD_URL, "main.py"]]);
    expect(fetchMock).not.toHaveBeenCalled();

    vi.restoreAllMocks();
  });

  it.each([
    ["the managed embed", isDatabricksWorkspace],
    ["the iOS shell", isIOSShell],
    ["the Android shell", isAndroidShell],
  ])("fetches the bytes through the app's transport in %s", async (_label, predicate) => {
    // The embed host supplies auth headers and replica routing that a bare
    // navigation lacks, and the mobile shells save http(s) downloads outside
    // the WebView's session, so the bytes come through authenticatedFetch.
    vi.mocked(predicate).mockReturnValueOnce(true);
    const file = new Blob(["print('hi')"], { type: "text/x-python" });
    fetchMock.mockResolvedValueOnce(blobResponse(file));
    const clicked = captureDownloadClicks();
    const createObjectURL = vi.fn(() => "blob:x");
    vi.stubGlobal("URL", { createObjectURL, revokeObjectURL: vi.fn() });

    await downloadWorkspaceFile("sess_123", "src/main.py");

    // authenticatedFetch adds auth headers and `cache: "no-store"` (see
    // lib/identity.ts) — assert the URL plus that cache-bypass init.
    expect(fetchMock).toHaveBeenCalledWith(
      DOWNLOAD_URL,
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(createObjectURL).toHaveBeenCalledWith(file);
    expect(clicked).toEqual([["blob:x", "main.py"]]);

    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("names the host base for an absolute path alongside download=true", async () => {
    const clicked = captureDownloadClicks();

    await downloadWorkspaceFile("sess_abc", "/Users/me/reports/q3.pdf");

    expect(clicked).toEqual([
      [
        "/v1/sessions/sess_abc/resources/environments/default/filesystem/Users/me/reports/q3.pdf?download=true&base=host",
        "q3.pdf",
      ],
    ]);

    vi.restoreAllMocks();
  });
  it("propagates fetch errors to the caller", async () => {
    vi.mocked(isDatabricksWorkspace).mockReturnValueOnce(true);
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 404,
      statusText: "Not Found",
    } as Response);

    await expect(downloadWorkspaceFile("sess_x", "missing.txt")).rejects.toThrow("404");
  });
});

describe("canDownloadImage", () => {
  it.each([
    ["an in-memory blob source in any case", "BLOB:http://app/1", {}, true],
    ["a data source", "data:image/png;base64,AA==", {}, true],
    [
      "a data source of a type it can name, in any case",
      "DATA:IMAGE/SVG+XML,%3Csvg%2F%3E",
      {},
      true,
    ],
    ["a data source of a type it can't name", "data:image/x-unknown;base64,AA==", {}, false],
    ["a data source with no type", "data:;base64,AA==", {}, false],
    ["held bytes for any source", "https://example.com/a.png", { blob: new Blob(["x"]) }, true],
    [
      "an app API path",
      "/base/v1/x",
      { apiPath: "/v1/sessions/s/resources/files/f/content" },
      true,
    ],
    ["an empty API path", "/v1/x", { apiPath: "" }, false],
    ["a remote URL as the API path", "/v1/x", { apiPath: "https://example.com/a.png" }, false],
    ["a remote source with nothing else", "https://example.com/a.png", {}, false],
  ])("decides %s (%s)", (_label, src, source, expected) => {
    expect(canDownloadImage(src, source)).toBe(expected);
  });

  it("accepts nothing before the source resolves", () => {
    expect(canDownloadImage(undefined, { blob: new Blob(["x"]) })).toBe(false);
  });

  it("types an extensionless name from the bytes the Android shell fetches", async () => {
    vi.mocked(isAndroidShell).mockReturnValueOnce(true);
    const image = new Blob(["png"], { type: "image/png" });
    fetchMock.mockResolvedValueOnce(blobResponse(image));
    const clicked = captureDownloadClicks();
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn(() => "blob:fetched"),
      revokeObjectURL: vi.fn(),
    });

    await downloadImage("/v1/x", "file_123", {
      apiPath: "/v1/sessions/s/resources/files/file_123/content",
    });

    expect(clicked).toEqual([["blob:fetched", "file_123.png"]]);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("refuses to fetch a source it can't save, without a request", async () => {
    await expect(downloadImage("https://example.com/a.png", "a.png")).rejects.toThrow();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["a page name on SVG bytes", "invoice.html", "image/svg+xml", "invoice.html.svg"],
    ["a last dot that isn't an extension", "Figure 1.2", "image/png", "Figure 1.2.png"],
    ["another image type's extension", "chart.svg", "image/png", "chart.svg.png"],
    ["a matching extension in any case", "photo.JPEG", "image/jpeg", "photo.JPEG"],
    ["a type it can't name", "notes", "application/octet-stream", "notes"],
  ])("names held bytes for their type: %s", async (_label, name, type, saved) => {
    const clicked = captureDownloadClicks();
    vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:held"), revokeObjectURL: vi.fn() });

    await downloadImage("blob:shown", name, { blob: new Blob(["x"], { type }) });

    expect(clicked).toEqual([["blob:held", saved]]);
  });

  it("names a data image for the type it declares", async () => {
    const clicked = captureDownloadClicks();
    const src = "data:image/svg+xml;base64,PHN2Zy8+";

    await downloadImage(src, "invoice.html");

    expect(clicked).toEqual([[src, "invoice.html.svg"]]);
  });

  it("won't save a data image of a type it can't name", async () => {
    const clicked = captureDownloadClicks();

    await expect(
      downloadImage("data:image/x-unknown;base64,AA==", "invoice.html"),
    ).rejects.toThrow();

    expect(clicked).toEqual([]);
  });

  describe("in the iOS shell, whose web view can't save a download", () => {
    afterEach(() => {
      vi.mocked(isIOSShell).mockReturnValue(false);
    });

    it.each([
      ["a blob source", "blob:shown", {}],
      ["a data source", "data:image/png;base64,AA==", {}],
      ["held bytes", "blob:shown", { blob: new Blob(["x"], { type: "image/png" }) }],
      ["an app API path", "/v1/x", { apiPath: "/v1/sessions/s/resources/files/f/content" }],
    ])("offers no save for %s", async (_label, src, source) => {
      vi.mocked(isIOSShell).mockReturnValue(true);
      const clicked = captureDownloadClicks();

      expect(canDownloadImage(src, source)).toBe(false);
      await expect(downloadImage(src, "shot.png", source)).rejects.toThrow();

      expect(clicked).toEqual([]);
      expect(fetchMock).not.toHaveBeenCalled();
    });
  });
});

// ---------------------------------------------------------------------------
// useFileContent gating
// ---------------------------------------------------------------------------

describe("useFileContent gating", () => {
  it("does not fetch when the runner is offline and the host is also down", async () => {
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_dead" path="src/a.txt" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches when the runner is offline but the host can serve the file", async () => {
    // Regression: opening a file while the agent is asleep must still fetch
    // — the server reads the bytes over the host tunnel. A blank viewer here
    // is exactly the bug this gate fix addresses.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_asleep" path="src/a.txt" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_asleep/resources/environments/default/filesystem/src/a.txt",
    );
  });

  it("fetches an absolute file path by its bare path plus base=host", async () => {
    // A file opened while browsing OUTSIDE the workspace has an absolute path.
    // It must be requested WITHOUT a leading "%2F" (which a reverse proxy such
    // as the Databricks Apps front door would merge away) and named
    // `base=host` -- otherwise it is looked up by its bare name under the
    // workspace root and 404s (the regression this covers).
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_abs" path="/tmp/dbexec.log" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_abs/resources/environments/default/filesystem/tmp/dbexec.log?base=host",
    );
  });

  it("does not fetch when path is null", async () => {
    onlineMock.mockReturnValue(true);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_live" path={null} />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches when online and a path is given", async () => {
    onlineMock.mockReturnValue(true);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_live" path="src/a.txt" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/filesystem/src/a.txt",
    );
  });

  it("fetches when status is unknown (undefined)", async () => {
    onlineMock.mockReturnValue(undefined);
    stubChatStore();

    render(
      <Wrap>
        <Probe id="conv_unknown" path="src/a.txt" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
  });

  it("does not fetch when conversationId is undefined", async () => {
    onlineMock.mockReturnValue(true);
    stubChatStore();

    render(
      <Wrap>
        <Probe id={undefined} path="src/a.txt" />
      </Wrap>,
    );
    await flushMicrotasks();

    // Undefined conversationId gates the enabled flag — no session to fetch from.
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not fetch for a temp id while the new session is still being created", async () => {
    // The file viewer can stay open across a navigate-first new chat; its
    // `temp:*` id names no server session, so the request could only fail.
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "temp:0a1b2c3d", sessionStatus: "running" });

    render(
      <Wrap>
        <Probe id="temp:0a1b2c3d" path="src/a.txt" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// useFileContent trailing invalidation
// ---------------------------------------------------------------------------
//
// Each test creates one QueryClient and one StableWrap component that closes
// over it.  Both render() and rerender() receive the *same* StableWrap
// reference, so React reconciles the provider in place (no remount, same
// client).  Using the Wrap helper instead would create a new QueryClient on
// every rerender call, racing with the invalidation under test.

// Returns a wrapper component that always uses the given QueryClient.
// Call once per test and reuse the returned reference for both render()
// and rerender() so the QueryClient is stable across all renders.
function stableWrap(qc: QueryClient) {
  return function StableWrap({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  };
}

describe("useFileContent trailing invalidation", () => {
  it("refetches once when session transitions from running to idle", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const StableWrap = stableWrap(qc);
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_a", sessionStatus: "running" });

    const { rerender } = render(
      <StableWrap>
        <Probe id="conv_a" path="src/a.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    // Transition: running → idle — trailing invalidation must fire one refetch.
    stubChatStore({ conversationId: "conv_a", sessionStatus: "idle" });
    rerender(
      <StableWrap>
        <Probe id="conv_a" path="src/a.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("refetches once when session transitions from waiting to idle", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const StableWrap = stableWrap(qc);
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_b", sessionStatus: "waiting" });

    const { rerender } = render(
      <StableWrap>
        <Probe id="conv_b" path="src/b.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    stubChatStore({ conversationId: "conv_b", sessionStatus: "idle" });
    rerender(
      <StableWrap>
        <Probe id="conv_b" path="src/b.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("does not refetch when session stays idle", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const StableWrap = stableWrap(qc);
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_c", sessionStatus: "idle" });

    const { rerender } = render(
      <StableWrap>
        <Probe id="conv_c" path="src/c.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    // Still idle — no extra invalidation.
    rerender(
      <StableWrap>
        <Probe id="conv_c" path="src/c.txt" />
      </StableWrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("invalidates the current path when path changes mid-session and session goes idle", async () => {
    // If the user navigates to a different file while the agent is running,
    // the trailing invalidation must fire for the path that is open when
    // the session finishes — not for the path that was open when the session
    // started.
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const StableWrap = stableWrap(qc);
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_nav", sessionStatus: "running" });

    const { rerender } = render(
      <StableWrap>
        <Probe id="conv_nav" path="src/old.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    // Navigate to a different file while the session is still running.
    rerender(
      <StableWrap>
        <Probe id="conv_nav" path="src/new.txt" />
      </StableWrap>,
    );
    // src/new.txt now fetches for the first time (fetch #2).
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    // Session goes idle — trailing invalidation fires for the current path (src/new.txt).
    stubChatStore({ conversationId: "conv_nav", sessionStatus: "idle" });
    rerender(
      <StableWrap>
        <Probe id="conv_nav" path="src/new.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    // Verify the last refetch targeted the current path, not the old one.
    expect(fetchMock.mock.calls[2][0]).toContain("src/new.txt");
  });

  it("does not refetch a second time when re-rendering while still idle", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const StableWrap = stableWrap(qc);
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_d", sessionStatus: "running" });

    const { rerender } = render(
      <StableWrap>
        <Probe id="conv_d" path="src/d.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    // First transition: running → idle — trailing invalidation fires (fetch #2).
    stubChatStore({ conversationId: "conv_d", sessionStatus: "idle" });
    rerender(
      <StableWrap>
        <Probe id="conv_d" path="src/d.txt" />
      </StableWrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    // Second re-render while still idle — must NOT fire a third fetch.
    rerender(
      <StableWrap>
        <Probe id="conv_d" path="src/d.txt" />
      </StableWrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

// ---------------------------------------------------------------------------
// useFileContent refresh while on screen
// ---------------------------------------------------------------------------

function textFile(content: string, bytes = content.length): FileContentResponse {
  return {
    object: "session.environment.filesystem.file_content",
    path: "notes.md",
    content_type: "text/markdown",
    encoding: "utf-8",
    content,
    bytes,
  };
}

describe("fileContentPollInterval", () => {
  it.each([
    ["a small text file", textFile("hi"), false, FILE_CONTENT_POLL_MS],
    [
      "a text file at the size limit",
      textFile("", FILE_CONTENT_POLL_MAX_BYTES),
      false,
      FILE_CONTENT_POLL_MS,
    ],
    ["a small text file whose refresh fails", textFile("hi"), true, FILE_CONTENT_FAILING_POLL_MS],
    [
      "a larger or truncated text file",
      textFile("", FILE_CONTENT_POLL_MAX_BYTES + 1),
      false,
      false,
    ],
    ["a binary preview", { ...textFile("YWJj"), encoding: "base64" as const }, false, false],
    ["a file that has not loaded", undefined, false, false],
  ])("%s", (_name, data, failing, expected) => {
    expect(fileContentPollInterval(data, failing)).toBe(expected);
  });
});

describe("useFileContent on-screen refresh", () => {
  // Fake timers drive both React Query's poll interval and its notify scheduler.
  beforeEach(() => {
    vi.useFakeTimers();
    onlineMock.mockReturnValue(true);
    stubChatStore({ conversationId: "conv_poll", sessionStatus: "idle" });
  });
  afterEach(() => {
    focusManager.setFocused(undefined);
    vi.useRealTimers();
  });

  function ScreenProbe({ visible }: { visible: boolean }) {
    useFileContent("conv_poll", "notes.md", { visible });
    return null;
  }

  it("re-reads an idle session's file only while it is on screen", async () => {
    const StableWrap = stableWrap(
      new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    );
    const view = (visible: boolean) => (
      <StableWrap>
        <ScreenProbe visible={visible} />
      </StableWrap>
    );
    const { rerender } = render(view(true));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    rerender(view(false));
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS * 3);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Shown again: catch up at once, then keep polling.
    rerender(view(true));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it.each([
    ["a large text file", textFile("", FILE_CONTENT_POLL_MAX_BYTES + 1)],
    ["a binary preview", { ...textFile("YWJj"), encoding: "base64" as const }],
  ])("does not poll %s, but re-reads it when shown again", async (_name, file) => {
    fetchMock.mockResolvedValue(jsonResponse(file));
    const StableWrap = stableWrap(
      new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    );
    const view = (visible: boolean) => (
      <StableWrap>
        <ScreenProbe visible={visible} />
      </StableWrap>
    );
    const { rerender } = render(view(true));
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS * 3);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    rerender(view(false));
    rerender(view(true));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("re-checks less often while refreshes fail transiently", async () => {
    render(
      <Wrap>
        <ScreenProbe visible />
      </Wrap>,
    );
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fetchMock.mockResolvedValue({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
    } as Response);
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS * 3);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // Recovery: once a re-check succeeds, polling returns to the normal interval.
    fetchMock.mockResolvedValue(jsonResponse(textFile("back")));
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS);
    const afterRecovery = fetchMock.mock.calls.length;
    expect(afterRecovery).toBeGreaterThan(2);
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
    expect(fetchMock).toHaveBeenCalledTimes(afterRecovery + 1);
  });

  it.each([
    [404, "Not Found"],
    [410, "Gone"],
  ])(
    "stops polling and focus refetches after %d and resumes on explicit reopen",
    async (status, statusText) => {
      const StableWrap = stableWrap(
        new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      );
      const view = (visible: boolean) => (
        <StableWrap>
          <ScreenProbe visible={visible} />
        </StableWrap>
      );
      const { rerender } = render(view(true));
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchMock).toHaveBeenCalledTimes(1);

      // File disappears: the refresh hits 404/410 and polling must stop completely.
      fetchMock.mockResolvedValue({ ok: false, status, statusText } as Response);
      await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // No further polling across multiple 30 s windows, no refetch on window focus or reconnect.
      await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS * 3);
      act(() => focusManager.setFocused(false));
      act(() => focusManager.setFocused(true));
      act(() => onlineManager.setOnline(false));
      act(() => onlineManager.setOnline(true));
      await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS);
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // Runner/host offline → online recovery must not auto-refetch a gone (404/410) file.
      onlineMock.mockReturnValue(false);
      hostOnlineMock.mockReturnValue(false);
      rerender(view(true));
      onlineMock.mockReturnValue(true);
      hostOnlineMock.mockReturnValue(true);
      rerender(view(true));
      await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS);
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // Explicit reopen (hidden → shown) re-checks once and resumes normal polling on 200.
      fetchMock.mockResolvedValue(jsonResponse(textFile("restored")));
      rerender(view(false));
      rerender(view(true));
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchMock).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      expect(fetchMock).toHaveBeenCalledTimes(4);
    },
  );

  it("pauses in a hidden browser tab and catches up when the tab returns", async () => {
    render(
      <Wrap>
        <ScreenProbe visible />
      </Wrap>,
    );
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Hidden for less than staleTime: returning still re-reads at once.
    act(() => focusManager.setFocused(false));
    await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS * 2);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    act(() => focusManager.setFocused(true));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

// ---------------------------------------------------------------------------
// useFileContent reads never overlap this tab's own write
// ---------------------------------------------------------------------------

describe("useFileContent and this tab's writes", () => {
  const KEY = ["file-content", "conv_w", "notes.md"];
  let serverContent: string;
  let finishWrite: () => void;
  let failWrite: () => void;
  let answerRead: (content: string) => void;
  let holdReads: boolean;

  // A one-file server: a write lands when finishWrite() runs; held reads answer
  // whenever the test chooses.
  beforeEach(() => {
    onlineMock.mockReturnValue(true);
    stubChatStore();
    serverContent = "before";
    holdReads = false;
    fetchMock.mockImplementation((_url: string, init?: RequestInit) => {
      if (init?.method === "PUT") {
        const { content } = JSON.parse(init.body as string) as { content: string };
        return new Promise((resolve) => {
          finishWrite = () => {
            serverContent = content;
            resolve(jsonResponse({}));
          };
          failWrite = () =>
            resolve({ ok: false, status: 500, statusText: "Internal Server Error" } as Response);
        });
      }
      if (!holdReads) return Promise.resolve(jsonResponse(textFile(serverContent)));
      return new Promise((resolve) => {
        answerRead = (content) => resolve(jsonResponse(textFile(content)));
      });
    });
  });

  const calls = (method: "GET" | "PUT") =>
    fetchMock.mock.calls.filter(([, init]) => (init?.method ?? "GET") === method).length;

  function renderFile() {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const hook = renderHook(
      () => ({
        read: useFileContent("conv_w", "notes.md"),
        write: useWriteFileContent("conv_w"),
      }),
      { wrapper: stableWrap(qc) },
    );
    return { qc, ...hook };
  }

  it("waits for the write before re-reading the file", async () => {
    const { qc, result } = renderFile();
    await waitFor(() => expect(result.current.read.data?.content).toBe("before"));
    let saving!: Promise<void>;
    act(() => {
      saving = result.current.write.mutateAsync({ path: "notes.md", content: "saved" });
    });
    await waitFor(() => expect(calls("PUT")).toBe(1));

    void qc.invalidateQueries({ queryKey: KEY });
    await flushMicrotasks();
    expect(calls("GET")).toBe(1);

    await act(async () => {
      finishWrite();
      await saving;
    });
    await waitFor(() => expect(calls("GET")).toBeGreaterThan(1));
    await waitFor(() => expect(result.current.read.data?.content).toBe("saved"));
  });

  it("still re-reads after a write that fails", async () => {
    const { qc, result } = renderFile();
    await waitFor(() => expect(result.current.read.data?.content).toBe("before"));
    let saving!: Promise<void>;
    act(() => {
      saving = result.current.write.mutateAsync({ path: "notes.md", content: "rejected" });
    });
    await waitFor(() => expect(calls("PUT")).toBe(1));
    void qc.invalidateQueries({ queryKey: KEY });
    await flushMicrotasks();
    expect(calls("GET")).toBe(1);

    await act(async () => {
      failWrite();
      await saving.catch(() => {});
    });
    await waitFor(() => expect(calls("GET")).toBeGreaterThan(1));
    expect(result.current.read.data?.content).toBe("before");
  });

  it("never sends a read that was cancelled while waiting for the write", async () => {
    const { qc, result } = renderFile();
    await waitFor(() => expect(result.current.read.data?.content).toBe("before"));
    let saving!: Promise<void>;
    act(() => {
      saving = result.current.write.mutateAsync({ path: "notes.md", content: "saved" });
    });
    await waitFor(() => expect(calls("PUT")).toBe(1));
    void qc.refetchQueries({ queryKey: KEY });
    await flushMicrotasks();
    await qc.cancelQueries({ queryKey: KEY });

    holdReads = true;
    await act(async () => {
      finishWrite();
      await saving;
    });
    // Only the save's own follow-up read goes out; the cancelled one never did.
    await waitFor(() => expect(calls("GET")).toBe(2));
    await flushMicrotasks();
    expect(calls("GET")).toBe(2);
  });

  it("drops a read that was in flight when the write started", async () => {
    const { qc, result } = renderFile();
    await waitFor(() => expect(result.current.read.data?.content).toBe("before"));
    holdReads = true;
    void qc.invalidateQueries({ queryKey: KEY });
    await waitFor(() => expect(calls("GET")).toBe(2));
    let saving!: Promise<void>;
    act(() => {
      saving = result.current.write.mutateAsync({ path: "notes.md", content: "saved" });
    });
    await waitFor(() => expect(calls("PUT")).toBe(1));

    // The request is aborted, and an answer sent anyway is ignored.
    const [, heldReadInit] = fetchMock.mock.calls
      .filter(([, init]) => init?.method !== "PUT")
      .at(-1)!;
    expect((heldReadInit as RequestInit).signal?.aborted).toBe(true);
    answerRead("saved");
    await flushMicrotasks();
    expect(qc.getQueryData<FileContentResponse>(KEY)?.content).toBe("before");

    holdReads = false;
    await act(async () => {
      finishWrite();
      await saving;
    });
    expect(qc.getQueryData<FileContentResponse>(KEY)?.content).toBe("saved");
  });
});

// ---------------------------------------------------------------------------
// fetchWorkspaceBinaryPreview / useBinaryFilePreview
// ---------------------------------------------------------------------------

function streamResponse(
  chunks: Uint8Array[],
  headers: Record<string, string> = {},
  status = 200,
): { response: Response; cancelSpy: ReturnType<typeof vi.fn> } {
  const cancelSpy = vi.fn(() => Promise.resolve());
  let idx = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (idx < chunks.length) {
        controller.enqueue(chunks[idx++]);
      } else {
        controller.close();
      }
    },
    cancel() {
      return cancelSpy();
    },
  });
  const response = new Response(body, { status, headers });
  return { response, cancelSpy };
}

describe("fetchWorkspaceBinaryPreview", () => {
  it("streams raw bytes from ?download=true without calling atob", async () => {
    const atobSpy = vi.spyOn(globalThis, "atob");
    const partA = new Uint8Array([0x89, 0x50, 0x4e, 0x47]);
    const partB = new Uint8Array([0x0d, 0x0a, 0x1a, 0x0a]);
    const { response } = streamResponse([partA, partB], {
      "content-type": "image/png",
      "content-length": "8",
    });
    fetchMock.mockResolvedValueOnce(response);

    const result = await fetchWorkspaceBinaryPreview("sess_raw", "assets/photo.png");

    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/sess_raw/resources/environments/default/filesystem/assets/photo.png?download=true&wake=false",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(result.contentType).toBe("image/png");
    expect(result.bytes).toBe(8);
    expect(new Uint8Array(await result.blob!.arrayBuffer())).toEqual(
      new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    );
    expect(atobSpy).not.toHaveBeenCalled();
  });

  it("carries base=host for host-absolute paths and maps SVG octet-stream to image/svg+xml", async () => {
    const svgBytes = new TextEncoder().encode("<svg/>");
    const { response } = streamResponse([svgBytes], {
      "content-type": "application/octet-stream",
    });
    fetchMock.mockResolvedValueOnce(response);

    const result = await fetchWorkspaceBinaryPreview("sess_raw", "/opt/work/icon.svg");

    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/sess_raw/resources/environments/default/filesystem/opt/work/icon.svg?download=true&wake=false&base=host",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(result.contentType).toBe("image/svg+xml");
    expect(result.blob!.type).toBe("image/svg+xml");
  });

  it("rejects immediately and cancels the stream when Content-Length exceeds maxBytes", async () => {
    const { response, cancelSpy } = streamResponse([new Uint8Array(16)], {
      "content-type": "application/pdf",
      "content-length": String(BINARY_PREVIEW_MAX_BYTES + 1),
    });

    await expect(readBoundedBinaryPreviewResponse(response, "big.pdf")).rejects.toBeInstanceOf(
      FilePreviewTooLargeError,
    );
    expect(cancelSpy).toHaveBeenCalledTimes(1);
  });

  it("rejects and cancels the stream when streamed chunks exceed maxBytes without Content-Length", async () => {
    const { response, cancelSpy } = streamResponse([new Uint8Array(60), new Uint8Array(60)], {
      "content-type": "model/stl",
    });

    await expect(
      readBoundedBinaryPreviewResponse(response, "part.stl", { maxBytes: 100 }),
    ).rejects.toBeInstanceOf(FilePreviewTooLargeError);
    expect(cancelSpy).toHaveBeenCalledTimes(1);
  });

  it("cancels the stream when the caller aborts", async () => {
    const controller = new AbortController();
    controller.abort();
    const { response, cancelSpy } = streamResponse([new Uint8Array(8)], {
      "content-type": "image/png",
    });

    await expect(
      readBoundedBinaryPreviewResponse(response, "photo.png", { signal: controller.signal }),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelSpy).toHaveBeenCalledTimes(1);
  });
});

describe("useBinaryFilePreview", () => {
  it("loads raw bytes via ?download=true when the runner is online", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();
    const { response } = streamResponse([new Uint8Array([1, 2, 3, 4])], {
      "content-type": "application/pdf",
      "content-length": "4",
    });
    fetchMock.mockResolvedValueOnce(response);

    const { result } = renderHook(() => useBinaryFilePreview("conv_live", "docs/report.pdf"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.data?.bytes).toBe(4));
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/conv_live/resources/environments/default/filesystem/docs/report.pdf?download=true&wake=false",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(result.current.data?.contentType).toBe("application/pdf");
  });

  it("falls back once to host-backed JSON when ?download=true&wake=false answers 503 runner_unavailable", async () => {
    // Cold deep link or stale health: runner is actually asleep (or legacy without downloads).
    onlineMock.mockReturnValue(undefined);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();
    fetchMock
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ error: { code: "runner_unavailable", message: "runner offline" } }),
          { status: 503, statusText: "Service Unavailable" },
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          object: "session.environment.filesystem.file_content",
          path: "assets/pic.png",
          content_type: "image/png",
          encoding: "base64",
          content: "YWJj",
          bytes: 3,
          truncated: false,
        }),
      );

    const { result } = renderHook(() => useBinaryFilePreview("conv_cold", "assets/pic.png"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.data?.bytes).toBe(3));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "/v1/sessions/conv_cold/resources/environments/default/filesystem/assets/pic.png?download=true&wake=false",
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "/v1/sessions/conv_cold/resources/environments/default/filesystem/assets/pic.png",
    );
  });

  it("preserves Blob identity across chunk-varied unchanged refetches and replaces it when bytes change", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();
    fetchMock
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8])], {
          "content-type": "application/pdf",
          "content-length": "8",
        }).response,
      )
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3]), new Uint8Array([4, 5, 6, 7, 8])], {
          "content-type": "application/pdf",
          "content-length": "8",
        }).response,
      )
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3, 4]), new Uint8Array([5, 6, 7, 8])], {
          "content-type": "application/pdf",
          "content-length": "8",
        }).response,
      )
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3, 4, 5, 6, 7, 9])], {
          "content-type": "application/pdf",
          "content-length": "8",
        }).response,
      );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useBinaryFilePreview("conv_same", "docs/report.pdf"), {
      wrapper: stableWrap(qc),
    });

    await waitFor(() => expect(result.current.data?.bytes).toBe(8));
    const firstBlob = result.current.data?.blob;

    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_same", "docs/report.pdf"],
      });
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(result.current.data?.blob).toBe(firstBlob);

    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_same", "docs/report.pdf"],
      });
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    await waitFor(() => expect(result.current.isFetching).toBe(false));
    expect(result.current.data?.blob).toBe(firstBlob);

    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_same", "docs/report.pdf"],
      });
    });
    expect(fetchMock).toHaveBeenCalledTimes(4);
    await waitFor(() => expect(result.current.data?.blob).not.toBe(firstBlob));
    expect(new Uint8Array(await result.current.data!.blob!.arrayBuffer())).toEqual(
      new Uint8Array([1, 2, 3, 4, 5, 6, 7, 9]),
    );
  });

  it("polls visible small UTF-8 SVG previews for live updates but does not poll binary PNGs", async () => {
    vi.useFakeTimers();
    try {
      onlineMock.mockReturnValue(true);
      hostOnlineMock.mockReturnValue(true);
      stubChatStore();
      const v1 = new TextEncoder().encode("<svg><circle r='1'/></svg>");
      const v2 = new TextEncoder().encode("<svg><circle r='2'/></svg>");
      fetchMock
        .mockResolvedValueOnce(
          streamResponse([v1], {
            "content-type": "text/plain; charset=utf-8",
            "content-length": String(v1.byteLength),
          }).response,
        )
        .mockResolvedValueOnce(
          streamResponse([v2], {
            "content-type": "image/svg+xml",
            "content-length": String(v2.byteLength),
          }).response,
        );

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const { result, unmount } = renderHook(
        () => useBinaryFilePreview("conv_svg_poll", "icons/logo.svg", { visible: true }),
        { wrapper: stableWrap(qc) },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(result.current.data?.contentType).toBe("image/svg+xml");
      expect(result.current.data?.pollable).toBe(true);
      const firstSvgBlob = result.current.data?.blob;

      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current.data?.blob).not.toBe(firstSvgBlob);
      expect(await result.current.data!.blob!.text()).toBe("<svg><circle r='2'/></svg>");
      unmount();

      // Binary PNG stays non-pollable while visible.
      fetchMock.mockClear();
      fetchMock.mockResolvedValueOnce(
        streamResponse([new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x00])], {
          "content-type": "image/png",
          "content-length": "5",
        }).response,
      );
      const { result: pngResult } = renderHook(
        () => useBinaryFilePreview("conv_png_nopoll", "assets/pic.png", { visible: true }),
        { wrapper: stableWrap(qc) },
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(pngResult.current.data?.pollable).toBe(false);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS * 3);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops polling a pollable binary preview after 404 and resumes on explicit reopen", async () => {
    vi.useFakeTimers();
    try {
      onlineMock.mockReturnValue(true);
      hostOnlineMock.mockReturnValue(true);
      stubChatStore({ conversationId: "conv_svg_gone", sessionStatus: "idle" });
      const svg = new TextEncoder().encode("<svg><circle r='1'/></svg>");
      fetchMock
        .mockResolvedValueOnce(
          streamResponse([svg], {
            "content-type": "image/svg+xml",
            "content-length": String(svg.byteLength),
          }).response,
        )
        .mockResolvedValue({ ok: false, status: 404, statusText: "Not Found" } as Response);

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const { rerender } = renderHook(
        ({ visible }: { visible: boolean }) =>
          useBinaryFilePreview("conv_svg_gone", "icons/logo.svg", { visible }),
        { wrapper: stableWrap(qc), initialProps: { visible: true } },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // Must stop polling completely after 404 (not keep polling every 30s / 60s or on reconnect).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS * 3);
      });
      act(() => focusManager.setFocused(false));
      act(() => focusManager.setFocused(true));
      act(() => onlineManager.setOnline(false));
      act(() => onlineManager.setOnline(true));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // Runner/host offline → online recovery must not auto-refetch a gone (404) binary preview.
      onlineMock.mockReturnValue(false);
      hostOnlineMock.mockReturnValue(false);
      rerender({ visible: true });
      onlineMock.mockReturnValue(true);
      hostOnlineMock.mockReturnValue(true);
      rerender({ visible: true });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_FAILING_POLL_MS);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);

      // Explicit reopen fetches again and resumes polling when the file returns.
      fetchMock.mockResolvedValue(
        streamResponse([svg], {
          "content-type": "image/svg+xml",
          "content-length": String(svg.byteLength),
        }).response,
      );
      rerender({ visible: false });
      rerender({ visible: true });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fetchMock).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("marks small UTF-8 .gltf previews pollable and binary .glb/.fbx previews non-pollable", async () => {
    const gltfBytes = new TextEncoder().encode('{"asset":{"version":"2.0"}}');
    const gltfRes = await readBoundedBinaryPreviewResponse(
      streamResponse([gltfBytes], {
        "content-type": "application/json",
        "content-length": String(gltfBytes.byteLength),
      }).response,
      "models/scene.gltf",
    );
    expect(gltfRes.contentType).toBe("model/gltf+json");
    expect(gltfRes.pollable).toBe(true);

    const glbBytes = new Uint8Array([0x67, 0x6c, 0x54, 0x46, 0x02, 0x00, 0x00, 0x00]);
    const glbRes = await readBoundedBinaryPreviewResponse(
      streamResponse([glbBytes], {
        "content-type": "application/octet-stream",
        "content-length": String(glbBytes.byteLength),
      }).response,
      "models/scene.glb",
    );
    expect(glbRes.contentType).toBe("model/gltf-binary");
    expect(glbRes.pollable).toBe(false);

    const fbxBytes = new Uint8Array([0x4b, 0x61, 0x79, 0x64, 0x61, 0x72, 0x61, 0x00]);
    const fbxRes = await readBoundedBinaryPreviewResponse(
      streamResponse([fbxBytes], {
        "content-type": "application/octet-stream",
        "content-length": String(fbxBytes.byteLength),
      }).response,
      "models/rig.fbx",
    );
    expect(fbxRes.contentType).toBe("model/vnd.fbx");
    expect(fbxRes.pollable).toBe(false);
  });

  it("falls back to host-backed JSON without waking an asleep runner", async () => {
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        object: "session.environment.filesystem.file_content",
        path: "assets/pic.png",
        content_type: "image/png",
        encoding: "base64",
        content: "YWJj",
        bytes: 3,
        truncated: false,
      }),
    );

    const { result } = renderHook(() => useBinaryFilePreview("conv_asleep", "assets/pic.png"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.data?.bytes).toBe(3));
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/conv_asleep/resources/environments/default/filesystem/assets/pic.png",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(result.current.data?.contentType).toBe("image/png");
  });

  it("surfaces FilePreviewTooLargeError without retrying when over limit", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();
    const { response } = streamResponse([new Uint8Array(16)], {
      "content-type": "application/pdf",
      "content-length": String(BINARY_PREVIEW_MAX_BYTES + 1),
    });
    fetchMock.mockResolvedValue(response);

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: 2, retryDelay: 1 } },
    });
    const { result } = renderHook(() => useBinaryFilePreview("conv_big", "huge.pdf"), {
      wrapper: stableWrap(qc),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(FilePreviewTooLargeError);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("probes PDFs with Range bytes=0-65535 and returns pdfRange with ETag on multi-chunk 206", async () => {
    const firstChunk = new Uint8Array(65536).fill(0x25);
    const { response } = streamResponse(
      [firstChunk],
      {
        "content-type": "application/pdf",
        "content-range": "bytes 0-65535/5242880",
        "content-length": "65536",
        "accept-ranges": "bytes",
        etag: '"rev-1"',
      },
      206,
    );
    fetchMock.mockResolvedValueOnce(response);

    const result = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/book.pdf");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(new Headers(init.headers).get("range")).toBe("bytes=0-65535");
    expect(result.blob).toBeUndefined();
    expect(result.pdfRange).toEqual({
      url: "/v1/sessions/sess_pdf/resources/environments/default/filesystem/docs/book.pdf?download=true&wake=false",
      totalBytes: 5_242_880,
      initialBytes: firstChunk,
      chunkSize: 65536,
      etag: '"rev-1"',
    });
    expect(result.bytes).toBe(5_242_880);

    // Same-size, same-prefix file with a new ETag must get a distinct fingerprint.
    const { response: rev2 } = streamResponse(
      [firstChunk],
      {
        "content-type": "application/pdf",
        "content-range": "bytes 0-65535/5242880",
        "content-length": "65536",
        etag: '"rev-2"',
      },
      206,
    );
    fetchMock.mockResolvedValueOnce(rev2);
    const result2 = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/book.pdf");
    expect(result2.fingerprint).not.toBe(result.fingerprint);
  });

  it("enforces maxBytes against 206 Content-Range total before constructing pdfRange", async () => {
    const oversized = streamResponse(
      [new Uint8Array(65536)],
      {
        "content-type": "application/pdf",
        "content-range": `bytes 0-65535/${BINARY_PREVIEW_MAX_BYTES + 1024}`,
      },
      206,
    );
    fetchMock.mockResolvedValueOnce(oversized.response);

    await expect(fetchWorkspaceBinaryPreview("sess_pdf", "docs/giant.pdf")).rejects.toBeInstanceOf(
      FilePreviewTooLargeError,
    );
    expect(oversized.cancelSpy).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("falls back to full GET when a .pdf path resolves to a non-PDF preview MIME", async () => {
    const partialPng = streamResponse(
      [new Uint8Array(65536).fill(0x89)],
      {
        "content-type": "image/png",
        "content-range": "bytes 0-65535/100000",
      },
      206,
    );
    const fullPng = streamResponse([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], {
      "content-type": "image/png",
    });
    fetchMock.mockResolvedValueOnce(partialPng.response).mockResolvedValueOnce(fullPng.response);

    const result = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/actually-png.pdf");
    expect(partialPng.cancelSpy).toHaveBeenCalledTimes(1);
    expect(result.pdfRange).toBeUndefined();
    expect(result.contentType).toBe("image/png");
    expect(result.blob?.size).toBe(4);
  });

  it("returns a complete Blob in one request when a small PDF fits in the initial 206 probe", async () => {
    const smallPdf = new TextEncoder().encode("%PDF-1.4\n%%EOF");
    const { response } = streamResponse(
      [smallPdf],
      {
        "content-type": "application/pdf",
        "content-range": `bytes 0-${smallPdf.byteLength - 1}/${smallPdf.byteLength}`,
        "content-length": String(smallPdf.byteLength),
      },
      206,
    );
    fetchMock.mockResolvedValueOnce(response);

    const result = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/small.pdf");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(result.pdfRange).toBeUndefined();
    expect(result.blob).toBeInstanceOf(Blob);
    expect(result.bytes).toBe(smallPdf.byteLength);
  });

  it("handles 416 empty vs non-empty, oversized 206 body fallback, and rejects non-200 fallback", async () => {
    const empty416 = streamResponse([], { "content-range": "bytes */0" }, 416).response;
    fetchMock.mockResolvedValueOnce(empty416);

    const emptyResult = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/empty.pdf");
    expect(emptyResult.bytes).toBe(0);
    expect(emptyResult.blob?.size).toBe(0);

    // Non-empty 416 falls back to full 200 GET rather than faking an empty PDF.
    const nonEmpty416 = streamResponse([], { "content-range": "bytes */128" }, 416);
    const recovered200 = streamResponse([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      "content-type": "application/pdf",
    });
    fetchMock
      .mockResolvedValueOnce(nonEmpty416.response)
      .mockResolvedValueOnce(recovered200.response);
    const recovered = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/nonempty416.pdf");
    expect(recovered.blob?.size).toBe(4);

    // Malformed 206 whose body exceeds its declared range cancels and falls back to full 200 GET.
    const overlong206 = streamResponse(
      [new Uint8Array(8), new Uint8Array(8)],
      { "content-type": "application/pdf", "content-range": "bytes 0-3/100" },
      206,
    );
    const full200 = streamResponse([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      "content-type": "application/pdf",
    });
    fetchMock.mockResolvedValueOnce(overlong206.response).mockResolvedValueOnce(full200.response);
    const fallback = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/overlong.pdf");
    expect(overlong206.cancelSpy).toHaveBeenCalled();
    expect(fallback.blob?.size).toBe(4);
    expect(fallback.pdfRange).toBeUndefined();

    // Full GET retry must answer 200, not another 206.
    const missingRange206 = streamResponse(
      [new Uint8Array([1, 2])],
      { "content-type": "application/pdf" },
      206,
    );
    const retry206 = streamResponse(
      [new Uint8Array([1, 2])],
      { "content-type": "application/pdf", "content-range": "bytes 0-1/100" },
      206,
    );
    fetchMock
      .mockResolvedValueOnce(missingRange206.response)
      .mockResolvedValueOnce(retry206.response);
    await expect(fetchWorkspaceBinaryPreview("sess_pdf", "docs/broken-proxy.pdf")).rejects.toThrow(
      /206/,
    );
    expect(retry206.cancelSpy).toHaveBeenCalledTimes(1);
  });

  it("falls back to full GET when multi-chunk 206 lacks a strong ETag or its stream errors mid-read", async () => {
    // Missing ETag on a multi-chunk 206 cannot validate later ranges; fall back to full 200 GET.
    const noEtag206 = streamResponse(
      [new Uint8Array(65536).fill(0x25)],
      {
        "content-type": "application/pdf",
        "content-range": "bytes 0-65535/200000",
      },
      206,
    );
    const full200A = streamResponse([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      "content-type": "application/pdf",
    });
    fetchMock.mockResolvedValueOnce(noEtag206.response).mockResolvedValueOnce(full200A.response);
    const resA = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/no-etag.pdf");
    expect(noEtag206.cancelSpy).toHaveBeenCalledTimes(1);
    expect(resA.pdfRange).toBeUndefined();
    expect(resA.blob?.size).toBe(4);

    // Weak ETag also fails RFC 9110 strong If-Range validator requirement.
    const weakEtag206 = streamResponse(
      [new Uint8Array(65536).fill(0x25)],
      {
        "content-type": "application/pdf",
        "content-range": "bytes 0-65535/200000",
        etag: 'W/"weak-1"',
      },
      206,
    );
    const full200B = streamResponse([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      "content-type": "application/pdf",
    });
    fetchMock.mockResolvedValueOnce(weakEtag206.response).mockResolvedValueOnce(full200B.response);
    const resB = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/weak-etag.pdf");
    expect(weakEtag206.cancelSpy).toHaveBeenCalledTimes(1);
    expect(resB.pdfRange).toBeUndefined();
    expect(resB.blob?.size).toBe(4);

    // Interrupted 206 stream (non-abort error) falls back once to full 200 GET.
    const erroredStream = new ReadableStream<Uint8Array>({
      pull(controller) {
        controller.error(new TypeError("network interrupted"));
      },
    });
    const broken206 = new Response(erroredStream, {
      status: 206,
      headers: {
        "content-type": "application/pdf",
        "content-range": "bytes 0-65535/200000",
        etag: '"strong-1"',
      },
    });
    const full200C = streamResponse([new Uint8Array([0x25, 0x50, 0x44, 0x46])], {
      "content-type": "application/pdf",
    });
    fetchMock.mockResolvedValueOnce(broken206).mockResolvedValueOnce(full200C.response);
    const resC = await fetchWorkspaceBinaryPreview("sess_pdf", "docs/interrupted.pdf");
    expect(resC.pdfRange).toBeUndefined();
    expect(resC.blob?.size).toBe(4);
  });
});

// ---------------------------------------------------------------------------
// Weak ETag / If-None-Match / 304 conditional polling
// ---------------------------------------------------------------------------

function jsonResponseWithHeaders(body: unknown, headers: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json", ...headers },
  });
}

function notModifiedResponse(headers: Record<string, string> = {}): Response {
  return new Response(null, { status: 304, statusText: "Not Modified", headers });
}

function requestHeader(callIndex: number, name: string): string | null {
  const init = fetchMock.mock.calls[callIndex]?.[1] as RequestInit | undefined;
  return new Headers(init?.headers).get(name);
}

describe("weak ETag / 304 conditional polling", () => {
  it("sends If-None-Match on 2s polls, keeps cached object on 304, and refreshes on change", async () => {
    vi.useFakeTimers();
    try {
      onlineMock.mockReturnValue(true);
      hostOnlineMock.mockReturnValue(true);
      stubChatStore({ conversationId: "conv_etag", sessionStatus: "idle" });

      fetchMock
        .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("v1"), { ETag: 'W/"2-10-1"' }))
        .mockResolvedValueOnce(notModifiedResponse({ ETag: 'W/"2-10-1"' }))
        .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("v2"), { ETag: 'W/"2-20-1"' }))
        .mockResolvedValueOnce(notModifiedResponse({ ETag: 'W/"2-20-1"' }));

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const { result } = renderHook(
        () => useFileContent("conv_etag", "notes.md", { visible: true }),
        { wrapper: stableWrap(qc) },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(requestHeader(0, "if-none-match")).toBeNull();
      const firstData = result.current.data;
      expect(firstData?.content).toBe("v1");

      // Poll 1: sends ETag, receives 304, preserves exact cached object reference.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(requestHeader(1, "if-none-match")).toBe('W/"2-10-1"');
      expect(result.current.data).toBe(firstData);

      // Poll 2: file changed on disk -> receives 200 with updated content and ETag.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(fetchMock).toHaveBeenCalledTimes(3);
      expect(requestHeader(2, "if-none-match")).toBe('W/"2-10-1"');
      expect(result.current.data?.content).toBe("v2");

      // Poll 3: sends the new ETag and receives 304.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FILE_CONTENT_POLL_MS);
      });
      expect(fetchMock).toHaveBeenCalledTimes(4);
      expect(requestHeader(3, "if-none-match")).toBe('W/"2-20-1"');
      expect(result.current.data?.content).toBe("v2");
    } finally {
      vi.useRealTimers();
    }
  });

  it("propagates a new ETag across identical-content touch refetches", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    fetchMock
      .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("same"), { ETag: 'W/"4-10-1"' }))
      // `touch`: mtime changed -> 200 with same body but new ETag.
      .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("same"), { ETag: 'W/"4-99-1"' }))
      .mockResolvedValueOnce(notModifiedResponse({ ETag: 'W/"4-99-1"' }));

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useFileContent("conv_touch", "notes.md"), {
      wrapper: stableWrap(qc),
    });

    await waitFor(() => expect(result.current.data?.content).toBe("same"));
    const firstRef = result.current.data;

    await act(async () => {
      await qc.refetchQueries({ queryKey: ["file-content", "conv_touch", "notes.md"] });
    });
    expect(requestHeader(1, "if-none-match")).toBe('W/"4-10-1"');
    // Structural sharing keeps object identity, and must adopt the new ETag.
    expect(result.current.data).toBe(firstRef);

    await act(async () => {
      await qc.refetchQueries({ queryKey: ["file-content", "conv_touch", "notes.md"] });
    });
    expect(requestHeader(2, "if-none-match")).toBe('W/"4-99-1"');
    expect(result.current.data).toBe(firstRef);
  });

  it("drops stale ETag on post-error recovery and optimistic saves", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    fetchMock
      .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("v1"), { ETag: 'W/"2-10-1"' }))
      .mockResolvedValueOnce(new Response(null, { status: 404, statusText: "Not Found" }))
      .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("reborn"), { ETag: 'W/"6-30-2"' }))
      .mockResolvedValueOnce(jsonResponse({})) // PUT save
      .mockResolvedValueOnce(jsonResponseWithHeaders(textFile("edited"), { ETag: 'W/"6-40-2"' }));

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const { result } = renderHook(
      () => ({
        read: useFileContent("conv_err", "notes.md"),
        write: useWriteFileContent("conv_err"),
      }),
      { wrapper: stableWrap(qc) },
    );

    await waitFor(() => expect(result.current.read.data?.content).toBe("v1"));

    await act(async () => {
      await qc.refetchQueries({ queryKey: ["file-content", "conv_err", "notes.md"] });
    });
    expect(requestHeader(1, "if-none-match")).toBe('W/"2-10-1"');
    expect(qc.getQueryState(["file-content", "conv_err", "notes.md"])?.status).toBe("error");

    // Recovery after an error omits stale If-None-Match.
    await act(async () => {
      await qc.refetchQueries({ queryKey: ["file-content", "conv_err", "notes.md"] });
    });
    expect(requestHeader(2, "if-none-match")).toBeNull();
    await waitFor(() => expect(result.current.read.data?.content).toBe("reborn"));

    // Optimistic save replaces the cached object, so the follow-up GET omits If-None-Match.
    await act(async () => {
      await result.current.write.mutateAsync({ path: "notes.md", content: "edited" });
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(requestHeader(4, "if-none-match")).toBeNull();
    await waitFor(() => expect(result.current.read.data?.content).toBe("edited"));
  });

  it("sends If-None-Match on binary previews and keeps Blob identity on 304 (online & asleep fallback)", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    fetchMock
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3, 4])], {
          "content-type": "application/pdf",
          "content-length": "4",
          etag: 'W/"4-100-7"',
        }).response,
      )
      .mockResolvedValueOnce(notModifiedResponse({ ETag: 'W/"4-100-7"' }))
      // Touch: same bytes, new ETag -> must keep Blob identity AND adopt new ETag.
      .mockResolvedValueOnce(
        streamResponse([new Uint8Array([1, 2, 3, 4])], {
          "content-type": "application/pdf",
          "content-length": "4",
          etag: 'W/"4-200-7"',
        }).response,
      )
      // Runner goes asleep -> falls back to JSON endpoint with new ETag and honors 304.
      .mockResolvedValueOnce(notModifiedResponse({ ETag: 'W/"4-200-7"' }));

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result, rerender } = renderHook(
      () => useBinaryFilePreview("conv_bin_etag", "docs/report.pdf"),
      { wrapper: stableWrap(qc) },
    );

    await waitFor(() => expect(result.current.data?.bytes).toBe(4));
    const firstBlob = result.current.data?.blob;
    expect(requestHeader(0, "if-none-match")).toBeNull();

    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_bin_etag", "docs/report.pdf"],
      });
    });
    expect(requestHeader(1, "if-none-match")).toBe('W/"4-100-7"');
    expect(result.current.data?.blob).toBe(firstBlob);

    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_bin_etag", "docs/report.pdf"],
      });
    });
    expect(requestHeader(2, "if-none-match")).toBe('W/"4-100-7"');
    expect(result.current.data?.blob).toBe(firstBlob);

    onlineMock.mockReturnValue(false);
    rerender();
    await act(async () => {
      await qc.refetchQueries({
        queryKey: ["file-binary-preview", "conv_bin_etag", "docs/report.pdf"],
      });
    });
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      "/v1/sessions/conv_bin_etag/resources/environments/default/filesystem/docs/report.pdf",
    );
    expect(requestHeader(3, "if-none-match")).toBe('W/"4-200-7"');
    expect(result.current.data?.blob).toBe(firstBlob);
  });

  it.each([
    ["docs/huge.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
    ["uploads/symlink.bin", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"],
  ] as const)(
    "enforces the 25 MiB (26,214,400 B) Office preview ceiling before buffering for %s",
    async (path, contentType) => {
      const expectedOfficeLimitBytes = 26_214_400;
      const oversizedBytes = expectedOfficeLimitBytes + 1024;
      expect(OFFICE_PREVIEW_MAX_BYTES).toBe(expectedOfficeLimitBytes);

      const cancel = vi.fn();
      const body = new ReadableStream<Uint8Array>({ cancel });
      fetchMock.mockResolvedValueOnce(
        new Response(body, {
          status: 200,
          headers: {
            "content-type": contentType,
            "content-length": String(oversizedBytes),
          },
        }),
      );

      let caught: unknown;
      try {
        await fetchWorkspaceBinaryPreview("conv_office_big", path);
      } catch (err) {
        caught = err;
      }
      expect(caught).toBeInstanceOf(FilePreviewTooLargeError);
      expect((caught as FilePreviewTooLargeError).limitBytes).toBe(expectedOfficeLimitBytes);
      expect((caught as FilePreviewTooLargeError).actualBytes).toBe(oversizedBytes);
      await waitFor(() => expect(cancel).toHaveBeenCalledOnce());
    },
  );

  it("omits actualBytes on truncated sleeping-runner JSON fallback so copy does not claim 10 MiB exceeds 10 MiB", async () => {
    onlineMock.mockReturnValue(false);
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          object: "session.environment.filesystem.file_content",
          path: "docs/report.docx",
          content: "",
          encoding: "base64",
          bytes: 10_485_760,
          truncated: true,
          content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(
      () => useBinaryFilePreview("conv_asleep_office", "docs/report.docx", { retry: false }),
      { wrapper: stableWrap(qc) },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(FilePreviewTooLargeError);
    const err = result.current.error as FilePreviewTooLargeError;
    expect(err.limitBytes).toBe(10_485_760);
    expect(err.actualBytes).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// Large text Range probe & byte-range reader
// ---------------------------------------------------------------------------

describe("fetchWorkspaceTextRangeProbe & fetchLargeTextByteRange", () => {
  const enc = new TextEncoder();

  function trackCancelledResponse(
    status: number,
    headers: Record<string, string>,
  ): { response: Response; cancelSpy: ReturnType<typeof vi.fn> } {
    const cancelSpy = vi.fn();
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(enc.encode("unused-body"));
      },
      cancel: cancelSpy,
    });
    return { response: new Response(stream, { status, headers }), cancelSpy };
  }

  it("returns large-text first screen for a 50 MB log via 32 KiB 206 Range and revalidates with 304", async () => {
    const firstChunk = enc.encode("2026-11-29 INFO line 1\n2026-11-29 INFO line 2\npartial-tail");
    const total = 50 * 1024 * 1024;
    fetchMock
      .mockResolvedValueOnce(
        new Response(firstChunk, {
          status: 206,
          headers: {
            "content-type": "text/plain",
            "content-range": `bytes 0-${firstChunk.byteLength - 1}/${total}`,
            etag: '"strong-50m"',
          },
        }),
      )
      .mockResolvedValueOnce(notModifiedResponse({ ETag: '"strong-50m"' }))
      .mockResolvedValueOnce(notModifiedResponse())
      .mockResolvedValueOnce(notModifiedResponse({ ETag: '"other-etag"' }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: { code: "runner_unavailable" } }), { status: 503 }),
      );

    const probed = await fetchWorkspaceTextRangeProbe("conv_log", "logs/server.log");
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "/v1/sessions/conv_log/resources/environments/default/filesystem/logs/server.log?download=true&wake=false",
    );
    expect(requestHeader(0, "range")).toBe("bytes=0-32767");
    expect(probed.kind).toBe("large-text");
    if (probed.kind !== "large-text") throw new Error("expected large-text");
    expect(probed.source.totalBytes).toBe(total);
    expect(probed.source.initialText).toBe("2026-11-29 INFO line 1\n2026-11-29 INFO line 2\n");
    expect(probed.source.initialEndsWithNewline).toBe(true);
    expect(probed.source.nextByteOffset).toBe(
      enc.encode("2026-11-29 INFO line 1\n2026-11-29 INFO line 2\n").byteLength,
    );
    expect(probed.source.etag).toBe('"strong-50m"');

    // Second probe with cached strong ETag sends If-None-Match and reuses cached object on 304.
    const revalidated = await fetchWorkspaceTextRangeProbe("conv_log", "logs/server.log", {
      cached: probed.source,
    });
    expect(requestHeader(1, "if-none-match")).toBe('"strong-50m"');
    expect(revalidated).toEqual({ kind: "large-text", source: probed.source });

    // Unsolicited 304 without a sent validator must fall back.
    const unsolicited304 = await fetchWorkspaceTextRangeProbe("conv_log", "logs/server.log");
    expect(unsolicited304).toEqual({ kind: "fallback" });

    // 304 carrying a contradictory ETag must not reuse the cached head.
    const conflicting304 = await fetchWorkspaceTextRangeProbe("conv_log", "logs/server.log", {
      cached: probed.source,
    });
    expect(conflicting304).toEqual({ kind: "fallback" });

    // Transient 503 during revalidation of an already-mounted cached source throws
    // so TanStack Query preserves the mounted preview instead of unmounting it.
    await expect(
      fetchWorkspaceTextRangeProbe("conv_log", "logs/server.log", { cached: probed.source }),
    ).rejects.toThrow(/503/);
  });

  it("seeds small UTF-8 files (preserving BOM) and falls back on invalid UTF-8 past 8 KiB", async () => {
    const bomBody = new Uint8Array([0xef, 0xbb, 0xbf, ...enc.encode("console.log(1);\n")]);
    const invalidAt8500 = new Uint8Array(9 * 1024).fill(0x41);
    invalidAt8500[8500] = 0xff;

    fetchMock
      .mockResolvedValueOnce(
        new Response(bomBody, {
          status: 206,
          headers: {
            "content-type": "text/javascript",
            "content-range": `bytes 0-${bomBody.byteLength - 1}/${bomBody.byteLength}`,
            etag: '"small-bom"',
          },
        }),
      )
      .mockResolvedValueOnce(
        new Response(invalidAt8500, {
          status: 206,
          headers: {
            "content-type": "text/plain",
            "content-range": `bytes 0-${invalidAt8500.byteLength - 1}/${invalidAt8500.byteLength}`,
            etag: '"bad-utf8"',
          },
        }),
      )
      .mockResolvedValueOnce(
        new Response(null, {
          status: 416,
          headers: { "content-range": "bytes */0", "content-type": "text/plain" },
        }),
      );

    const small = await fetchWorkspaceTextRangeProbe("conv_s", "src/index.js");
    expect(small.kind).toBe("small");
    if (small.kind !== "small") throw new Error("expected small");
    expect(small.fileContent?.content).toBe("\uFEFFconsole.log(1);\n");
    expect(small.fileContent?.bytes).toBe(bomBody.byteLength);

    // Invalid UTF-8 at offset 8500 (past 8 KiB sniff window) must NOT seed U+FFFD.
    const corrupted = await fetchWorkspaceTextRangeProbe("conv_s", "weird.txt");
    expect(corrupted).toEqual({ kind: "fallback" });

    const empty = await fetchWorkspaceTextRangeProbe("conv_s", "empty.log");
    expect(empty.kind).toBe("small");
    if (empty.kind !== "small") throw new Error("expected small");
    expect(empty.fileContent?.content).toBe("");
    expect(empty.fileContent?.bytes).toBe(0);
  });

  it("detects large binary files, requires strong ETag for large-text, and cancels unexpected 200", async () => {
    const binBytes = new Uint8Array([0x7f, 0x45, 0x4c, 0x46, 0x00, 0x01, 0x02]);
    const big200 = trackCancelledResponse(200, {
      "content-type": "text/plain",
      "content-length": "52428800",
    });
    const noEtagChunk = enc.encode("line 1\nline 2\n");

    fetchMock
      .mockResolvedValueOnce(
        new Response(binBytes, {
          status: 206,
          headers: {
            "content-type": "application/octet-stream",
            "content-range": `bytes 0-${binBytes.byteLength - 1}/${5 * 1024 * 1024}`,
          },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: { code: "runner_unavailable" } }), { status: 503 }),
      )
      .mockResolvedValueOnce(big200.response)
      .mockResolvedValueOnce(
        new Response(noEtagChunk, {
          status: 206,
          headers: {
            "content-type": "text/plain",
            "content-range": `bytes 0-${noEtagChunk.byteLength - 1}/${5 * 1024 * 1024}`,
            etag: 'W/"weak-etag"',
          },
        }),
      );

    expect(await fetchWorkspaceTextRangeProbe("conv_b", "dump.dat")).toEqual({
      kind: "large-binary",
    });
    expect(await fetchWorkspaceTextRangeProbe("conv_b", "asleep.log")).toEqual({
      kind: "fallback",
    });
    expect(await fetchWorkspaceTextRangeProbe("conv_b", "legacy.log")).toEqual({
      kind: "fallback",
    });
    expect(big200.cancelSpy).toHaveBeenCalledTimes(1);
    expect(await fetchWorkspaceTextRangeProbe("conv_b", "weak.log")).toEqual({
      kind: "fallback",
    });
  });

  it("fetchLargeTextByteRange enforces If-Range, matching strong ETag, expected totalBytes, and requested extent", async () => {
    const stale200 = trackCancelledResponse(200, { "content-length": "52428800" });
    const missingEtag206 = trackCancelledResponse(206, {
      "content-range": "bytes 100-107/52428800",
    });
    const changedTotal = trackCancelledResponse(206, {
      "content-range": "bytes 100-107/52429000",
      etag: '"etag-v1"',
    });
    const shortExtent = trackCancelledResponse(206, {
      "content-range": "bytes 100-102/52428800",
      etag: '"etag-v1"',
    });
    fetchMock
      .mockResolvedValueOnce(stale200.response)
      .mockResolvedValueOnce(missingEtag206.response)
      .mockResolvedValueOnce(changedTotal.response)
      .mockResolvedValueOnce(shortExtent.response)
      .mockResolvedValueOnce(
        new Response(enc.encode("chunk-2\n"), {
          status: 206,
          headers: {
            "content-range": "bytes 100-107/52428800",
            etag: '"etag-v1"',
          },
        }),
      );

    const url =
      "/v1/sessions/s1/resources/environments/default/filesystem/a.log?download=true&wake=false";
    const opts = { etag: '"etag-v1"', expectedTotalBytes: 52428800 };

    expect(await fetchLargeTextByteRange(url, 100, 200, opts)).toEqual({ status: "stale" });
    expect(stale200.cancelSpy).toHaveBeenCalledTimes(1);
    expect(requestHeader(0, "if-range")).toBe('"etag-v1"');

    // Follow-up 206 missing a matching strong ETag must be treated as stale.
    expect(await fetchLargeTextByteRange(url, 100, 107, opts)).toEqual({ status: "stale" });
    expect(missingEtag206.cancelSpy).toHaveBeenCalledTimes(1);

    // Changed totalBytes in Content-Range must be treated as stale even if ETag matched.
    expect(await fetchLargeTextByteRange(url, 100, 107, opts)).toEqual({ status: "stale" });
    expect(changedTotal.cancelSpy).toHaveBeenCalledTimes(1);

    // Truncated 206 extent on the same total must reject instead of pretending to be EOF.
    await expect(fetchLargeTextByteRange(url, 100, 107, opts)).rejects.toThrow(
      /did not match requested bounds/i,
    );
    expect(shortExtent.cancelSpy).toHaveBeenCalledTimes(1);

    const ok = await fetchLargeTextByteRange(url, 100, 107, opts);
    expect(ok.status).toBe("ok");
    if (ok.status === "ok") {
      expect(new TextDecoder().decode(ok.bytes)).toBe("chunk-2\n");
    }
  });

  it("useLargeTextPreview seeds file-content cache for small files and serves LRU placeholder on reopen", async () => {
    onlineMock.mockReturnValue(true);
    hostOnlineMock.mockReturnValue(true);
    stubChatStore();

    const smallBody = enc.encode("hello world\n");
    const bigHead = enc.encode("log line 1\nlog line 2\n");
    const total50m = 50 * 1024 * 1024;
    fetchMock
      .mockResolvedValueOnce(
        new Response(smallBody, {
          status: 206,
          headers: {
            "content-type": "text/plain",
            "content-range": `bytes 0-${smallBody.byteLength - 1}/${smallBody.byteLength}`,
          },
        }),
      )
      .mockResolvedValueOnce(
        new Response(bigHead, {
          status: 206,
          headers: {
            "content-type": "text/plain",
            "content-range": `bytes 0-${bigHead.byteLength - 1}/${total50m}`,
            etag: '"big-1"',
          },
        }),
      )
      .mockResolvedValueOnce(notModifiedResponse({ ETag: '"big-1"' }));

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result: smallHook } = renderHook(() => useLargeTextPreview("conv_hook", "small.txt"), {
      wrapper: stableWrap(qc),
    });
    await waitFor(() => expect(smallHook.current.data?.kind).toBe("small"));
    expect(
      qc.getQueryData<FileContentResponse>(["file-content", "conv_hook", "small.txt"])?.content,
    ).toBe("hello world\n");

    const { result: bigHook1, unmount } = renderHook(
      () => useLargeTextPreview("conv_hook", "big.log"),
      { wrapper: stableWrap(qc) },
    );
    await waitFor(() => expect(bigHook1.current.data?.kind).toBe("large-text"));
    unmount();

    // Fresh QueryClient (simulating reopen): LRU paints immediately on frame 0 as placeholderData.
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result: bigHook2 } = renderHook(() => useLargeTextPreview("conv_hook", "big.log"), {
      wrapper: stableWrap(qc2),
    });
    expect(bigHook2.current.data?.kind).toBe("large-text");
    if (bigHook2.current.data?.kind === "large-text") {
      expect(bigHook2.current.data.source.initialText).toBe("log line 1\nlog line 2\n");
    }
  });

  it("routes server shared folder files to /v1/server-folders even when runner or workspace is unserveable", async () => {
    expect(fileEndpointUrl("conv_hook", "server:sf_shared/docs/guide.md")).toBe(
      "/v1/server-folders/sf_shared/content/docs/guide.md",
    );
    expect(
      fileEndpointUrl("conv_hook", "server:sf_shared/docs/guide.md", { download: "true" }),
    ).toBe("/v1/server-folders/sf_shared/content/docs/guide.md?download=true");

    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    const serverPayload: FileContentResponse = {
      object: "server_folder.file_content",
      path: "docs/guide.md",
      content_type: "text/markdown",
      encoding: "utf-8",
      content: "# Shared Guide\n",
      bytes: 15,
      truncated: false,
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(serverPayload));

    const { result } = renderHook(
      () => useFileContent("conv_hook", "server:sf_shared/docs/guide.md"),
      { wrapper: Wrap },
    );
    await waitFor(() => expect(result.current.data?.content).toBe("# Shared Guide\n"));
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/server-folders/sf_shared/content/docs/guide.md",
      expect.any(Object),
    );
  });
});
