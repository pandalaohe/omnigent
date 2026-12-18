// Tests for FileViewer's comments-panel open/close semantics and URL sync:
//
//   1. Panel stays closed on fresh open regardless of whether the file has comments.
//   2. Panel stays closed on fresh open when the file has no comments.
//   3. Arrow navigation preserves panel-open state (open → file with no comments).
//   4. Arrow navigation preserves panel-closed state (closed → file with comments).
//   5. Late query resolution does NOT override a user's manual toggle (race condition).
//   6. ?diff=1 URL param initializes diff view on open.
//   7. Toggling diff on writes ?diff=1 to URL.
//   8. Toggling diff off removes ?diff from URL.
//   9. ?comment=<id> URL param applies linked comment and clears the param.
//  10. ?comment= with unknown ID leaves panel closed and param intact.
//  11. Copy-link button is present in the header.
//  12. Comments are marked seen (inbox-clearing registry) only while the
//      comments panel is open — never from merely opening the file.

import { type ComponentProps, startTransition, useLayoutEffect, useMemo, useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, type UseQueryResult } from "@tanstack/react-query";
import { BrowserRouter, MemoryRouter, useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { Comment } from "@/hooks/useComments";
import { isFilePositionPending } from "./filePositionState";
import { pendingWorkItems } from "@/lib/pendingWork";
import { unloadBlocked } from "@/test/unloadBlocked";
import {
  resetShortcutPreference,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";

const codeViewerRenders = vi.hoisted(() => vi.fn());
const codeViewerComments = vi.hoisted(() => vi.fn());
const annotateToggle = vi.hoisted(() => vi.fn());
const addCommentMutateAsync = vi.hoisted(() => vi.fn());

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(() => Promise.resolve()) }));

// ── Mock heavy child components ───────────────────────────────────────────────

vi.mock("./CodeViewer", () => ({
  // Expose the resolved viewMode so tests can assert which surface FileViewer
  // routed to (preview / editor / source) without mounting the real viewer.
  // The "make dirty" button lets a test drive the editor's unsaved-edits signal
  // (onDirtyChange) so the mode-switch / navigation guard can be exercised.
  // `data-preview-key` exposes the revoke counter; the keyed remount of the
  // preview is asserted against the real CodeViewer in CodeViewer.test.tsx.
  CodeViewer: ({
    path,
    position,
    viewMode,
    markdownSourceFallback,
    searchOpen,
    wrapLines,
    onDirtyChange,
    onSetActiveSelection,
    onFrameChange,
    onAnnotateControlChange,
    onAnnotationStacked,
    largeText,
    largeTextLoading,
    largeBinary,
    comments,
    previewKey,
  }: {
    path: string;
    position?: { line: number };
    viewMode: string;
    markdownSourceFallback?: boolean;
    searchOpen?: boolean;
    wrapLines?: boolean;
    onDirtyChange?: (dirty: boolean) => void;
    onSetActiveSelection?: (sel: {
      start_index: number;
      end_index: number;
      anchor_content: string;
    }) => void;
    onFrameChange?: (frame: { path: string; source: string } | null) => void;
    onAnnotateControlChange?: (control: { on: boolean; toggle: () => void } | null) => void;
    onAnnotationStacked?: () => void;
    largeText?: {
      source: { totalBytes: number; initialText: string };
      onOpenInEditor: () => void;
      onReload: () => void;
    };
    largeTextLoading?: boolean;
    largeBinary?: boolean;
    comments?: Comment[];
    previewKey?: number;
  }) => {
    codeViewerRenders({ path, position, viewMode });
    codeViewerComments(comments);
    return (
      <div
        data-testid="code-viewer"
        data-view-mode={viewMode}
        data-markdown-source={String(!!markdownSourceFallback)}
        data-search-open={String(!!searchOpen)}
        data-preview-key={String(previewKey ?? "")}
        data-wrap-lines={String(!!wrapLines)}
        data-large-text={String(!!largeText)}
        data-large-text-loading={String(!!largeTextLoading)}
        data-large-binary={String(!!largeBinary)}
      >
        <button
          type="button"
          aria-label="open in editor"
          onClick={() => largeText?.onOpenInEditor()}
        />
        <button type="button" aria-label="make dirty" onClick={() => onDirtyChange?.(true)} />
        <button
          type="button"
          aria-label="report frame"
          onClick={() =>
            onFrameChange?.({ path: "linked/page2.html", source: "<html>page two</html>" })
          }
        />
        <button
          type="button"
          aria-label="select text"
          onClick={() =>
            onSetActiveSelection?.({ start_index: 0, end_index: 4, anchor_content: "page" })
          }
        />
        <button
          type="button"
          aria-label="select other text"
          onClick={() =>
            onSetActiveSelection?.({ start_index: 10, end_index: 14, anchor_content: "other" })
          }
        />
        <button
          type="button"
          aria-label="report annotate off"
          onClick={() => onAnnotateControlChange?.({ on: false, toggle: annotateToggle })}
        />
        <button
          type="button"
          aria-label="report annotate on"
          onClick={() => onAnnotateControlChange?.({ on: true, toggle: annotateToggle })}
        />
        <button
          type="button"
          aria-label="withdraw annotate"
          onClick={() => onAnnotateControlChange?.(null)}
        />
        <button
          type="button"
          aria-label="stack annotation"
          onClick={() => onAnnotationStacked?.()}
        />
        {viewMode === "editor" && (
          <textarea aria-label="Draft text" onChange={() => onDirtyChange?.(true)} />
        )}
      </div>
    );
  },
}));

vi.mock("./CommentsPanel", () => ({
  // Render a sentinel so tests can assert panel visibility without
  // pulling in CommentsPanel's full dependency tree.
  // Expose each comment as a button so tests can trigger onClickComment.
  CommentsPanel: ({
    onClickComment,
    onAddressAll,
    onAddComment,
    onCopyCommentLink,
    comments,
    addressedComments,
    activeSelection,
    addressCount,
    addressFileCount,
    addressError,
  }: {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    onClickComment?: (comment: any) => void;
    onAddressAll?: () => void;
    onAddComment?: (body: string) => void;
    onCopyCommentLink?: (commentId: string) => void;
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    comments?: any[];
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    addressedComments?: any[];
    activeSelection?: { comment_id?: string; start_index?: number; end_index?: number } | null;
    addressCount?: number;
    addressFileCount?: number;
    addressError?: string | null;
  }) => (
    <div
      data-testid="comments-panel"
      data-active-comment-id={activeSelection?.comment_id ?? ""}
      data-active-start={activeSelection?.start_index ?? ""}
      data-active-end={activeSelection?.end_index ?? ""}
      data-address-count={addressCount}
      data-address-file-count={addressFileCount}
    >
      {addressError && <p role="alert">{addressError}</p>}
      {[...(comments ?? []), ...(addressedComments ?? [])].map((c: { id: string }) => (
        <button
          key={c.id}
          type="button"
          aria-label={`comment ${c.id}`}
          onClick={() => onClickComment?.(c)}
        />
      ))}
      <button type="button" aria-label="add comment" onClick={() => onAddComment?.("body text")} />
      <button type="button" aria-label="address all comments" onClick={onAddressAll} />
      <button
        type="button"
        aria-label="copy comment link"
        onClick={() => onCopyCommentLink?.("c1")}
      />
    </div>
  ),
}));

vi.mock("./MonacoDiffViewer", () => ({
  prepareDiffEditor: vi.fn(() => Promise.resolve()),
  // Surface the toggle-driven props as data attributes so tests can assert the
  // "⋯" menu wires wrap-lines / hide-whitespace through to the diff editor.
  MonacoDiffViewer: ({
    before,
    after,
    position,
    wrapLines,
    hideWhitespace,
    searchOpen,
    comments,
    activeSelection,
    commentable,
  }: {
    before?: string;
    after?: string;
    position?: { line: number };
    wrapLines?: boolean;
    hideWhitespace?: boolean;
    searchOpen?: boolean;
    comments?: Comment[];
    activeSelection?: { anchor_content: string } | null;
    commentable?: boolean;
  }) => (
    <div
      data-testid="diff-viewer"
      data-before={before}
      data-after={after}
      data-commentable={String(commentable ?? true)}
      data-line={position?.line}
      data-wrap-lines={String(!!wrapLines)}
      data-hide-whitespace={String(!!hideWhitespace)}
      data-search-open={String(!!searchOpen)}
      data-comment-ids={comments?.map((c) => c.id).join(",")}
      data-active-anchor={activeSelection?.anchor_content ?? ""}
    />
  ),
}));

// ── Mock hooks ────────────────────────────────────────────────────────────────

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: vi.fn(() => false),
}));

vi.mock("@/hooks/useComments", () => ({
  useComments: vi.fn(),
  useAddComment: vi.fn(() => ({ mutateAsync: addCommentMutateAsync })),
  useUpdateComment: vi.fn(() => ({ mutate: vi.fn() })),
  useDeleteComment: vi.fn(() => ({ mutate: vi.fn() })),
}));

vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<typeof fileContentModule>()),
  useFileContent: vi.fn(() => ({ data: { content: "", path: "file1.py" } })),
  useBinaryFilePreview: vi.fn(() => ({ data: undefined })),
  useLargeTextPreview: vi.fn(() => ({ data: { kind: "fallback" }, isLoading: false })),
}));

vi.mock("@/hooks/useFileDiff", () => ({
  // Diff payload present (the diff view only renders once data has loaded).
  useFileDiff: vi.fn(() => ({ data: { before: "old", after: "new" } })),
}));

vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  // `browseLocationBase` is re-exported for useArtifactLink's path handling.
  ...(await importOriginal<typeof workspaceChangedFilesModule>()),
  useWorkspaceChangedFiles: vi.fn(() => ({
    data: {
      available: true,
      data: [
        { path: "file1.py", bytes: 10, modified_at: null, name: "file1.py", status: "modified" },
      ],
    },
  })),
}));

vi.mock("@/hooks/useResizablePanel", () => ({
  useResizablePanel: vi.fn(() => ({
    panelWidth: 400,
    handleProps: {
      onMouseDown: vi.fn(),
      onKeyDown: vi.fn(),
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize panel",
      tabIndex: 0,
    },
    isDesktop: true,
  })),
}));

vi.mock("@/hooks/CommentSenderContext", () => ({
  CommentSenderProvider: ({ children }: { children: React.ReactNode }) => children,
  useOptionalCommentSender: vi.fn(() => null),
}));

vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn((selector: (s: { boundAgentId: null; status: string }) => unknown) =>
    selector({ boundAgentId: null, status: "idle" }),
  ),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useFileMentionHarnesses: vi.fn(() => new Set()),
}));
vi.mock("./monacoSetup", () => ({
  ensureMonacoReady: vi.fn(() => Promise.resolve()),
}));

// Artifact link mint / revoke go through authenticatedFetch; the host fetcher
// presence decides standalone vs embed behavior.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof identityModule>()),
  authenticatedFetch: vi.fn(),
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof hostModule>()),
  hasOmnigentHostFetcher: vi.fn(() => false),
}));
vi.mock("sonner", async (importOriginal) => {
  const actual = await importOriginal<typeof sonnerModule>();
  return { ...actual, toast: { ...actual.toast, error: vi.fn(), success: vi.fn() } };
});

// ── Test helpers ──────────────────────────────────────────────────────────────

import { useComments } from "@/hooks/useComments";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOptionalCommentSender } from "@/hooks/CommentSenderContext";
import { type FileDiffResponse, useFileDiff } from "@/hooks/useFileDiff";
import { prepareDiffEditor } from "./MonacoDiffViewer";
import { MAX_PREVIEW_MARKDOWN_BYTES, MAX_RICH_MARKDOWN_BYTES } from "./codeViewerHelpers";
import { useBinaryFilePreview, useFileContent } from "@/hooks/useFileContent";
import type * as fileContentModule from "@/hooks/useFileContent";
import { getSeenCommentIds } from "@/hooks/useSeenComments";
import { useWorkspaceChangedFiles } from "@/hooks/useWorkspaceChangedFiles";
import { AskUserQuestionForm } from "@/components/blocks/AskUserQuestionForm";
import { classifyAndRemapComments, FileViewer } from "./FileViewer";
import { FileViewerContext, type FileNavigationGuard } from "./FileViewerContext";
import { type ElementAnchorV1, encodeElementAnchor } from "./annotationAnchor";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { encodeRenderedTextAnchor } from "./renderedTextAnchor";
import {
  DEFAULT_FILE_VIEW_PREFERENCES,
  readFileViewPreferences,
  writeFileViewPreferences,
} from "@/lib/fileViewPreferences";
import type { ChangedSort } from "./FlatFileList";
import { authenticatedFetch } from "@/lib/identity";
import type * as identityModule from "@/lib/identity";
import { hasOmnigentHostFetcher } from "@/lib/host";
import type * as hostModule from "@/lib/host";
import type * as sonnerModule from "sonner";
import type * as workspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import { clearCommentDraft, setCommentDraft } from "./commentDrafts";
import {
  PushUnresolved,
  RepositoryContextProblem,
  type ResolveRepositoryContextResponse,
} from "@/lib/workspaceSidebarApi";
import {
  DEFAULT_WORKSPACE_SIDEBAR_SOURCE,
  setWorkspaceSidebarSourceForTests,
} from "@/lib/workspaceSidebarSource";
import { repositoryContextKey } from "@/hooks/useRepositoryContext";

const useCommentsMock = vi.mocked(useComments);
const useOptionalCommentSenderMock = vi.mocked(useOptionalCommentSender);
const authenticatedFetchMock = vi.mocked(authenticatedFetch);

function makeCommentsQuery(data: Comment[] | undefined) {
  return { data } as ReturnType<typeof useComments>;
}

function makeComment(id: string, status: Comment["status"] = "draft"): Comment {
  return {
    id,
    conversation_id: "conv_1",
    path: "file1.py",
    start_index: 0,
    end_index: 5,
    body: "test comment",
    status,
    created_at: 0,
    updated_at: 0,
    anchor_content: "hello",
    created_by: null,
  };
}

/**
 * Renders the current URL search params into a testid element so URL-sync
 * tests can assert on param changes without reaching into router internals.
 */
function LocationDisplay() {
  const [params] = useSearchParams();
  return <div data-testid="url-params">{params.toString()}</div>;
}

interface RenderProps {
  registerLeaveGuard?: ComponentProps<typeof FileViewer>["registerLeaveGuard"];
  syncUrl?: boolean;
  frameless?: boolean;
  besideSidebar?: boolean;
  toolbarLeading?: React.ReactNode;
  toolbarTrailing?: React.ReactNode;
  mobileOverlay?: boolean;
  position?: { line: number; column?: number };
  open?: boolean;
  mediaActive?: boolean;
  viewport?: "desktop" | "mobile";
  conversationId?: string;
  path?: string;
  /**
   * Initial URL search string (without leading "?"), e.g. "diff=1" or
   * "comment=c1". Defaults to empty (no URL params).
   */
  initialSearch?: string;
  /** Spy for the close affordance; defaults to a throwaway mock. */
  onClose?: () => void;
  onCloseTab?: () => void;
  onExitFullScreen?: () => void;
  /** Sort order for the prev/next navigation; defaults to the component default. */
  sort?: ChangedSort;
  /** Enables the prev/next nav header when provided. */
  onNavigateTo?: (path: string) => void;
  /** Esc closes through `onClose` too, as a workspace file tab or the narrow-screen overlay does. */
  escapeCloses?: boolean;
  onShare?: () => void;
  shareDisabledReason?: string;
  linkedCommentId?: string;
  comparisonDiff?: ComponentProps<typeof FileViewer>["comparisonDiff"];
  onShowChanges?: () => void;
  /** The client the tree reads through, so a test can wait for a query to settle. */
  queryClient?: QueryClient;
  onCommentsOpenChange?: (open: boolean) => void;
}

/**
 * Build the full JSX tree for a render or rerender call.
 *
 * FileViewer calls useSearchParams, so it must live inside a Router.
 * MemoryRouter lets us seed the URL (including search params) without a
 * real browser environment. A LocationDisplay sibling lets tests read
 * the current params after state changes.
 */
function viewerTree({
  syncUrl,
  frameless,
  besideSidebar,
  toolbarLeading,
  toolbarTrailing,
  mobileOverlay,
  position,
  open = false,
  mediaActive,
  viewport,
  conversationId = "conv_1",
  path = "file1.py",
  initialSearch = "",
  onClose = vi.fn(),
  onCloseTab,
  onExitFullScreen,
  sort,
  onNavigateTo,
  escapeCloses = false,
  onShare,
  shareDisabledReason,
  registerLeaveGuard,
  linkedCommentId,
  comparisonDiff,
  onShowChanges,
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  onCommentsOpenChange,
}: RenderProps = {}) {
  const url = initialSearch ? `/?${initialSearch}` : "/";
  return (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[url]}>
        <LocationDisplay />
        <FileViewer
          syncUrl={syncUrl}
          frameless={frameless}
          besideSidebar={besideSidebar}
          toolbarLeading={toolbarLeading}
          toolbarTrailing={toolbarTrailing}
          mobileOverlay={mobileOverlay}
          position={position}
          open={open}
          mediaActive={mediaActive}
          viewport={viewport}
          conversationId={conversationId}
          path={path}
          onClose={onClose}
          onCloseTab={onCloseTab ?? (escapeCloses ? onClose : undefined)}
          onExitFullScreen={onExitFullScreen}
          sort={sort}
          onNavigateTo={onNavigateTo}
          onShare={onShare}
          shareDisabledReason={shareDisabledReason}
          registerLeaveGuard={registerLeaveGuard}
          linkedCommentId={linkedCommentId}
          comparisonDiff={comparisonDiff}
          onShowChanges={onShowChanges}
          onCommentsOpenChange={onCommentsOpenChange}
        />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

function renderViewer(props: RenderProps = {}) {
  return render(viewerTree(props));
}

/** Viewer context for a session running on this machine's desktop host. */
function localDesktopContext() {
  return {
    openFile: vi.fn(),
    registerNavigationGuard: () => () => {},
    openGithubTab: vi.fn(),
    isChangedPath: () => false,
    conversationId: "conv_1",
    workspaceRoot: "/repo",
    workspaceHome: null,
    sessionHostId: "this-mac",
  };
}

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  useCommentsMock.mockReset();
  useOptionalCommentSenderMock.mockReturnValue(null);
  // FileViewer persists global view preferences (diff/layout/preview) to
  // localStorage. Clear it between tests so a preference written by one test
  // can't leak into another that asserts the hardcoded defaults.
  localStorage.clear();
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
  authenticatedFetchMock.mockReset();
  vi.mocked(hasOmnigentHostFetcher).mockReturnValue(false);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  delete window.__OMNIGENT_BASE_PATH__;
  // Restore any getBoundingClientRect spy installed by the width-gating tests.
  vi.restoreAllMocks();
});

/**
 * Drive FileViewer's content-area width measurement: define a ResizeObserver
 * (jsdom has none, so the measure effect would otherwise no-op) and make every
 * element's getBoundingClientRect report `width`. FileViewer calls measure()
 * synchronously in the effect, so the width lands on first render.
 */
function installContentWidth(width: number): void {
  class StubResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", StubResizeObserver);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    width,
    height: 0,
    top: 0,
    left: 0,
    right: width,
    bottom: 0,
    x: 0,
    y: 0,
    toJSON: () => ({}),
  } as DOMRect);
}

/**
 * Force the header's inline toolbar into its collapsed "⋯" overflow state.
 *
 * useToolbarOverflow bails in jsdom (no ResizeObserver, zero clientWidth, and
 * empty computed padding → NaN reserve), so the toolbar never collapses on its
 * own. This stubs a ResizeObserver so the measure effect runs, numeric header
 * padding so the reserve math resolves, and a tiny-but-positive header width
 * that sits below the minimum required width (the title reserve alone is 48px),
 * which flips `collapsed` to true. getComputedStyle is proxied (not replaced)
 * so Radix's own positioning reads still see real values.
 */
function installCollapsedToolbar(): void {
  class StubResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", StubResizeObserver);
  const originalGetComputedStyle = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((el, pseudo) => {
    const real = originalGetComputedStyle(el, pseudo ?? undefined);
    return new Proxy(real, {
      get(target, prop) {
        if (prop === "paddingLeft" || prop === "paddingRight") return "0px";
        const val = Reflect.get(target, prop);
        return typeof val === "function" ? val.bind(target) : val;
      },
    });
  });
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(10);
}

/**
 * Simulate the iOS native shell and its live visual viewport. The keyboard
 * "opens" by shrinking the visual viewport below the layout viewport
 * (window.innerHeight); useIOSNativeKeyboardInset reads the delta. Pass
 * visibleHeight === layoutHeight to model a closed keyboard (inset 0).
 */
function setIOSViewport(layoutHeight: number, visibleHeight: number): void {
  (window as unknown as Record<string, unknown>).omnigentNative = { kind: "ios" };
  vi.stubGlobal("innerHeight", layoutHeight);
  vi.stubGlobal("visualViewport", {
    offsetTop: 0,
    height: visibleHeight,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  });
}

function clearIOSViewport(): void {
  delete (window as unknown as Record<string, unknown>).omnigentNative;
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("FileViewer render failures", () => {
  it.each(["retry", "source", "another file"])(
    "contains a preview crash and recovers through %s",
    (recovery) => {
      const error = new Error("File preview failed");
      const suppressExpectedError = (event: ErrorEvent) => {
        if (event.error === error) event.preventDefault();
      };
      window.addEventListener("error", suppressExpectedError);
      vi.spyOn(console, "error").mockImplementation(() => {});
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      let broken = false;
      codeViewerRenders.mockImplementation(({ path, viewMode }) => {
        if (broken && path === "results.csv" && viewMode === "preview") throw error;
      });
      const tree = (path = "results.csv") => (
        <>
          <textarea aria-label="Chat draft" />
          {viewerTree({ open: true, path })}
        </>
      );
      try {
        const view = render(tree());
        const draft = screen.getByRole("textbox", { name: "Chat draft" });
        fireEvent.change(draft, { target: { value: "Unsent message" } });
        broken = true;
        view.rerender(tree());

        expect(screen.getByRole("alert")).toHaveTextContent("Unable to display this file.");
        expect(screen.getByRole("textbox", { name: "Chat draft" })).toBe(draft);
        expect(draft).toHaveValue("Unsent message");
        expect(screen.getByRole("button", { name: "View source" })).toBeInTheDocument();

        if (recovery === "retry") {
          broken = false;
          fireEvent.click(screen.getByRole("button", { name: "Try again" }));
        } else if (recovery === "source") {
          fireEvent.click(screen.getByRole("button", { name: "View source" }));
          expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "source");
        } else {
          view.rerender(tree("other.csv"));
        }
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
        expect(draft).toHaveValue("Unsent message");
      } finally {
        codeViewerRenders.mockReset();
        window.removeEventListener("error", suppressExpectedError);
      }
    },
  );
});

// The mobile viewer is a `fixed inset-0` overlay that the iOS shell-lock (which
// only resizes flow content inside .app-shell) can't lift above the soft
// keyboard. It pads its own bottom by the keyboard inset so the comments panel
// and its auto-focused textarea stay visible instead of hiding behind the
// keyboard.
describe("FileViewer mobile keyboard inset", () => {
  afterEach(() => {
    clearIOSViewport();
  });

  it.each([false, true])(
    "pads the mobile overlay with the iOS keyboard open (frameless=%s)",
    (frameless) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      setIOSViewport(800, 500); // keyboard covers 300px of the 800px layout
      renderViewer({ open: true, frameless, mobileOverlay: true });

      expect(screen.getByTestId("file-viewer")).toHaveStyle({ paddingBottom: "300px" });
    },
  );

  it("keeps the frameless layout, with no sidebar cell, when it isn't beside a sidebar", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, frameless: true });
    const root = screen.getByTestId("file-viewer");
    expect(root).toHaveClass("flex", "flex-col", "bg-card");
    expect(root.firstElementChild).toHaveClass("border-b", "px-4", "py-3");
    expect(root.querySelector(".col-start-1, .col-start-2")).toBeNull();
  });

  it("beside a sidebar, spans the toolbar over the page with its leading control first", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({
      open: true,
      frameless: true,
      besideSidebar: true,
      toolbarLeading: <button type="button">Show tree</button>,
    });
    const root = screen.getByTestId("file-viewer");
    expect(root).toHaveClass("grid-cols-subgrid", "bg-background");
    const toolbar = root.firstElementChild as HTMLElement;
    expect(toolbar).toHaveClass("col-span-full", "row-start-1");
    const leading = within(toolbar).getByRole("button", { name: "Show tree" });
    expect(toolbar.querySelector("button")).toBe(leading);
    // The banner and content sit in the cell beside the sidebar, which docks at the right.
    expect(root.children[1]).toHaveClass("col-start-1", "row-start-2");
  });

  it("ends the toolbar with a trailing control, after the file's actions", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({
      open: true,
      frameless: true,
      besideSidebar: true,
      toolbarTrailing: <button type="button">Hide tree</button>,
    });
    const toolbar = screen.getByTestId("file-viewer").firstElementChild as HTMLElement;
    const buttons = within(toolbar).getAllByRole("button");
    expect(buttons.at(-1)).toHaveAccessibleName("Hide tree");
    expect(within(toolbar).getAllByRole("button", { name: "Hide tree" })).toHaveLength(1);
  });

  it("counts the trailing control's width before deciding the file's actions fit", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    installCollapsedToolbar();
    // Room for the path's reserve and the actions, but not for a wide trailing control as well.
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(100);
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.tagName === "DIV" && this.textContent === "Hide tree" ? 200 : 0;
    });
    renderViewer({ open: true, frameless: true, besideSidebar: true });
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    cleanup();

    renderViewer({
      open: true,
      frameless: true,
      besideSidebar: true,
      toolbarTrailing: <button type="button">Hide tree</button>,
    });
    expect(screen.getByRole("button", { name: "More actions" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide tree" })).toBeVisible();
  });

  it("draws no trailing slot when none is given, as every classic viewer is", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, frameless: true });
    const toolbar = screen.getByTestId("file-viewer").firstElementChild as HTMLElement;
    const actions = within(toolbar).getByTestId("FILESTOOLBAR");
    // The file's actions end the toolbar, followed only by the hidden measuring clones.
    expect([...actions.children].filter((child) => !child.hasAttribute("aria-hidden")).at(-1)).toBe(
      actions.querySelector(":scope > div.flex.items-center.justify-end"),
    );
  });

  it("does not pad the desktop rail for the iOS keyboard", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    setIOSViewport(800, 500);
    renderViewer({ open: true, frameless: true });
    expect(screen.getByTestId("file-viewer").style.paddingBottom).toBe("");
  });

  it("applies no bottom padding when the keyboard is closed", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    setIOSViewport(800, 800); // visible viewport fills the layout — no keyboard
    renderViewer({ open: true });

    expect(screen.getByTestId("file-viewer").style.paddingBottom).toBe("");
  });

  it("applies no bottom padding off the iOS shell even when the viewport shrinks", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    // A shrunk visual viewport but no iOS shell marker: the browser/Electron
    // keyboard is handled by normal layout, so the overlay must not pad itself.
    vi.stubGlobal("innerHeight", 800);
    vi.stubGlobal("visualViewport", {
      offsetTop: 0,
      height: 500,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    });
    renderViewer({ open: true });

    expect(screen.getByTestId("file-viewer").style.paddingBottom).toBe("");
  });
});

describe("FileViewer annotate toolbar button", () => {
  it("tracks the effective annotation-mode binding", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const platform = vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    try {
      renderViewer({ open: true, path: "page.html" });
      fireEvent.click(screen.getByRole("button", { name: "report annotate off" }));
      const toggle = screen.getByRole("button", { name: "Annotate" });
      expect(toggle).toHaveAttribute("aria-keyshortcuts", "Alt+Shift+.");
      act(() =>
        writeShortcutPreference("toggleAnnotationMode", {
          common: [{ code: "KeyJ", modifiers: ["control"] }],
        }),
      );
      expect(toggle).toHaveAttribute("aria-keyshortcuts", "Control+J");
    } finally {
      act(() => resetShortcutPreference("toggleAnnotationMode"));
      platform.mockRestore();
    }
  });

  it("shows the preview's annotate toggle in the toolbar with its pressed state", () => {
    annotateToggle.mockClear();
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "page.html" });
    expect(screen.queryByRole("button", { name: "Annotate" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "report annotate off" }));
    const toggle = screen.getByRole("button", { name: "Annotate" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(toggle);
    expect(annotateToggle).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "report annotate on" }));
    expect(screen.getByRole("button", { name: "Annotate" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.click(screen.getByRole("button", { name: "withdraw annotate" }));
    expect(screen.queryByRole("button", { name: "Annotate" })).toBeNull();
  });

  it("opens the comments panel when the preview stacks an annotation", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "page.html" });
    expect(screen.queryByTestId("comments-panel")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "stack annotation" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "stack annotation" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  });
});

describe("FileViewer comments panel open/close semantics", () => {
  it("keeps the panel closed on fresh open even when the file has comments", () => {
    // The panel no longer auto-opens — users open it manually via the icon.
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    const { rerender } = renderViewer({ open: false });

    expect(screen.queryByTestId("comments-panel")).toBeNull();

    // Transition to open — panel should auto-open because data has comments.
    rerender(viewerTree({ open: true, path: "file1.py" }));

    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("leaves the panel closed on fresh open when the file has no comments", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const { rerender } = renderViewer({ open: false });

    rerender(viewerTree({ open: true, path: "file1.py" }));

    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("preserves panel-open state when navigating to a file with no comments", () => {
    // Open the viewer and manually open the comments panel.
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const { rerender } = renderViewer({ open: true, path: "file1.py" });

    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // Arrow navigation: same `open=true`, different path, no comments.
    // The initialized flag must stay set so the user's manual open choice is preserved.
    rerender(viewerTree({ open: true, path: "file2.py" }));

    // Panel should remain open — the user hasn't toggled it.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  });

  it("preserves panel-closed state when navigating to a file with comments", () => {
    // First open: panel stays closed (no manual toggle).
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const { rerender } = renderViewer({ open: false });

    rerender(viewerTree({ open: true, path: "file1.py" }));
    expect(screen.queryByTestId("comments-panel")).toBeNull();

    // Navigate to a file with comments — panel should stay closed.
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c2")]));
    rerender(viewerTree({ open: true, path: "file2.py" }));

    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("does not override a manual user toggle when query data arrives late", () => {
    // Viewer opens while data is still loading.
    useCommentsMock.mockReturnValue(makeCommentsQuery(undefined));
    const { rerender } = renderViewer({ open: false });

    rerender(viewerTree({ open: true, path: "file1.py" }));
    // Panel is closed (data not yet available).
    expect(screen.queryByTestId("comments-panel")).toBeNull();

    // User manually opens the panel before data arrives.
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // Data arrives with no comments — must not close the manually-opened panel.
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    rerender(viewerTree({ open: true, path: "file1.py" }));

    // User's manual open must be preserved.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  });
});

describe("FileViewer comment seen marking", () => {
  it("does not mark comments seen while the panel is closed", () => {
    // The inbox-clearing contract: merely opening a file (markers in
    // the gutter, panel collapsed) must NOT count as reading its
    // comments — the user reported exactly this over-clearing. If
    // this fails with a populated registry, the mark-seen effect
    // lost its commentsOpen gate.
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    renderViewer({ open: true, path: "file1.py" });

    expect(screen.queryByTestId("comments-panel")).toBeNull();
    expect(getSeenCommentIds().has("c1")).toBe(false);
  });

  it("marks comments seen when the panel is opened", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    renderViewer({ open: true, path: "file1.py" });
    expect(getSeenCommentIds().has("c1")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));

    // Panel visible ⇒ the comment bodies are on screen ⇒ seen.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(getSeenCommentIds().has("c1")).toBe(true);
  });

  it("marks the linked comment seen when ?comment= auto-opens the panel", () => {
    // The inbox "Open file" deep link relies on this: the linked
    // comment opens the panel, which is what records it as seen and
    // clears the inbox item.
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    renderViewer({ open: true, path: "file1.py", initialSearch: "comment=c1" });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(getSeenCommentIds().has("c1")).toBe(true);
  });
});

describe("FileViewer prev/next navigation order", () => {
  // Three changed files whose alphabetical order (a, b, c) differs from their
  // recency order (b newest → c → a oldest). Viewing b.py, the "X/N" index must
  // follow whichever sort the Changes list is using, or it won't match the list
  // position the user clicked from.
  const changedFiles = [
    { path: "a.py", bytes: 1, modified_at: 100, name: "a.py", status: "modified" as const },
    { path: "b.py", bytes: 1, modified_at: 300, name: "b.py", status: "modified" as const },
    { path: "c.py", bytes: 1, modified_at: 200, name: "c.py", status: "modified" as const },
  ];

  it("navigates in repository order, sorts within each repo, and puts other files last", async () => {
    const files = [
      { ...changedFiles[0], path: "web/a.py", repository_root: "web" },
      { ...changedFiles[1], path: "api/b.py", repository_root: "api" },
      { ...changedFiles[0], path: "api/a.py", repository_root: "api" },
      changedFiles[2],
    ];
    await vi.mocked(useWorkspaceChangedFiles).withImplementation(
      () =>
        ({ data: { available: true, data: files } }) as ReturnType<typeof useWorkspaceChangedFiles>,
      async () => {
        useCommentsMock.mockReturnValue(makeCommentsQuery([]));
        const onNavigateTo = vi.fn();
        renderViewer({ open: true, path: "api/a.py", sort: "recent", onNavigateTo });
        const prev = screen.getByRole("button", { name: "Previous file" });
        expect(prev.parentElement?.querySelector("span.tabular-nums")?.textContent).toBe("2/4");
        fireEvent.click(prev);
        expect(onNavigateTo).toHaveBeenLastCalledWith("api/b.py");
        fireEvent.click(screen.getByRole("button", { name: "Next file" }));
        expect(onNavigateTo).toHaveBeenLastCalledWith("web/a.py");
        expect(files.map((file) => file.path)).toEqual([
          "web/a.py",
          "api/b.py",
          "api/a.py",
          "c.py",
        ]);
      },
    );
  });

  // alpha: [a, b, c] → b is 2nd → "2/3". recent: [b, c, a] → b is 1st → "1/3".
  it.each([
    { sort: "alpha" as const, expected: "2/3" },
    { sort: "recent" as const, expected: "1/3" },
  ])("renders the index per the $sort sort prop", ({ sort, expected }) => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: { available: true, data: changedFiles },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    try {
      renderViewer({ open: true, path: "b.py", sort, onNavigateTo: vi.fn() });

      // The index span sits between the prev/next buttons. Its text proves the
      // navigation list was sorted by `sort`; before the fix it was hard-coded
      // alphabetical, so "recent" would wrongly show "2/3" here.
      const prev = screen.getByRole("button", { name: "Previous file" });
      const indexSpan = prev.parentElement?.querySelector("span.tabular-nums");
      expect(indexSpan?.textContent).toBe(expected);
    } finally {
      // Restore the default single-file mock for later tests.
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [
            {
              path: "file1.py",
              bytes: 10,
              modified_at: null,
              name: "file1.py",
              status: "modified",
            },
          ],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
    }
  });
});

describe("FileViewer URL sync — diff param", () => {
  it.each(
    [false, true].flatMap((isMobile) =>
      ["file1.py", "notes.md"].map((path) => ({ isMobile, path })),
    ),
  )(
    "only the active viewer writes the $path URL through resizing (mobile=$isMobile)",
    async ({ isMobile, path }) => {
      await vi.mocked(useWorkspaceChangedFiles).withImplementation(
        () =>
          ({
            data: { available: true, data: [{ path, name: path, status: "modified", bytes: 10 }] },
          }) as ReturnType<typeof useWorkspaceChangedFiles>,
        async () => {
          vi.mocked(useIsMobileViewport).mockReturnValue(isMobile);
          useCommentsMock.mockReturnValue(makeCommentsQuery([]));
          const client = new QueryClient();
          function Viewers() {
            return (
              <QueryClientProvider client={client}>
                <MemoryRouter initialEntries={[`/?file=${path}`]}>
                  <LocationDisplay />
                  {(["desktop", "mobile"] as const).map((viewport) => (
                    <div key={viewport} data-testid={viewport}>
                      <FileViewer
                        viewport={viewport}
                        open
                        path={path}
                        conversationId="conv_1"
                        onClose={vi.fn()}
                      />
                    </div>
                  ))}
                </MemoryRouter>
              </QueryClientProvider>
            );
          }
          const { rerender } = render(<Viewers />);
          const first = within(screen.getByTestId(isMobile ? "mobile" : "desktop"));
          const second = within(screen.getByTestId(isMobile ? "desktop" : "mobile"));
          fireEvent.click(first.getByRole("button", { name: "Show diff" }));
          expect(await first.findByTestId("diff-viewer")).toBeInTheDocument();
          expect(second.queryByTestId("diff-viewer")).toBeNull();
          expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");

          // Resizing transfers URL ownership without changing either viewer's mode.
          vi.mocked(useIsMobileViewport).mockReturnValue(!isMobile);
          rerender(<Viewers />);
          expect(screen.getByTestId("url-params")).not.toHaveTextContent("diff=");
          fireEvent.click(second.getByRole("button", { name: "Show diff" }));
          expect(await second.findByTestId("diff-viewer")).toBeInTheDocument();
          expect(first.queryByTestId("diff-viewer")).toBeNull();
          expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");
          fireEvent.click(second.getByRole("button", { name: "Exit diff view" }));
          expect(screen.getByTestId("url-params")).not.toHaveTextContent("diff=");
          expect(first.queryByTestId("diff-viewer")).toBeNull();

          vi.mocked(useIsMobileViewport).mockReturnValue(isMobile);
          rerender(<Viewers />);
          expect(await first.findByTestId("diff-viewer")).toBeInTheDocument();
          expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");
          fireEvent.click(first.getByRole("button", { name: "Exit diff view" }));
          expect(screen.getByTestId("url-params")).not.toHaveTextContent("diff=");
        },
      );
    },
  );

  it("restores the active diff param after another navigation replaces the search params", async () => {
    function FileNavigation() {
      const [, setParams] = useSearchParams();
      return (
        <button type="button" onClick={() => setParams({ file: "file1.py", tab: "files" })}>
          Open file citation
        </button>
      );
    }
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/?file=file1.py&diff=1"]}>
          <LocationDisplay />
          <FileNavigation />
          <FileViewer open conversationId="conv_1" path="file1.py" onClose={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open file citation" }));

    expect(screen.getByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=file1.py");
    expect(screen.getByTestId("url-params")).toHaveTextContent("tab=files");
  });

  it("initializes diff view when URL contains ?diff=1 and the file is in the changed list", async () => {
    // file1.py is returned by the useWorkspaceChangedFiles mock → isDiffAvailable=true.
    // Starting with ?diff=1 means diffActive is initialized to true, so viewMode="diff".
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });

    // The diff view must render (not CodeViewer) when diff is active.
    // Failure: diffActive was not initialized from the URL param (remained false).
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.queryByTestId("code-viewer")).toBeNull();
  });

  it("keeps rendered positions out of raw diff decorations while source comments remain", async () => {
    const source = makeComment("source");
    const rendered = {
      ...makeComment("rendered"),
      anchor_content:
        '__text__{"v":1,"kind":"markdown","text":"Code","occ":1,"prefix":"Beta ","suffix":""}',
    };
    useCommentsMock.mockReturnValue(makeCommentsQuery([source, rendered]));
    renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1&comment=rendered" });
    const diff = await screen.findByTestId("diff-viewer");
    expect(diff).toHaveAttribute("data-comment-ids", "source");
    expect(diff).toHaveAttribute("data-active-anchor", "");
  });
  it("prepares a linked diff during discovery and scopes the early request to that file", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    await vi.mocked(useWorkspaceChangedFiles).withImplementation(
      () => ({ data: undefined }) as ReturnType<typeof useWorkspaceChangedFiles>,
      async () => {
        const { rerender } = render(viewerTree({ open: true, initialSearch: "diff=1" }));
        await waitFor(() => expect(prepareDiffEditor).toHaveBeenCalledWith("python"));
        expect(useFileDiff).toHaveBeenLastCalledWith("conv_1", "file1.py", { requested: true });
        expect(screen.queryByTestId("diff-viewer")).toBeNull();

        rerender(viewerTree({ open: true, path: "other.py", initialSearch: "diff=1" }));
        expect(useFileDiff).toHaveBeenLastCalledWith("conv_1", "other.py", { requested: false });
      },
    );
  });

  describe("under the session's chosen comparison", () => {
    const comparisonQuery = (before: string, after: string) =>
      ({ data: { before, after } }) as unknown as UseQueryResult<FileDiffResponse>;

    it.each([
      ["without a comparison", undefined],
      ["under the last commit", { base: "head" as const }],
    ])("reads the last commit's diff exactly as before %s", async (_name, comparisonDiff) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      vi.mocked(useFileDiff).mockClear();
      renderViewer({ open: true, initialSearch: "diff=1", comparisonDiff });
      expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
      expect(vi.mocked(useFileDiff).mock.calls.every(([, path]) => path === "file1.py")).toBe(true);
      expect(useFileDiff).toHaveBeenLastCalledWith("conv_1", "file1.py", { requested: true });
    });

    it("shows the comparison's diff for a file only it lists, and reads no last-commit diff", async () => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({
        open: true,
        path: "only-in-comparison.py",
        initialSearch: "diff=1",
        comparisonDiff: {
          base: "comparison",
          changed: true,
          deleted: false,
          headIsWorkingCopy: true,
          query: comparisonQuery("base", "work"),
        },
      });
      const viewer = await screen.findByTestId("diff-viewer");
      // Monaco gets the comparison's own text, not the last commit's.
      expect(viewer).toHaveAttribute("data-before", "base");
      expect(viewer).toHaveAttribute("data-after", "work");
      expect(useFileDiff).toHaveBeenLastCalledWith("conv_1", null, { requested: true });
    });

    it("keeps a file a committed head deleted, but the workspace still has, readable and editable", async () => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      vi.stubGlobal("omnigentDesktop", {
        kind: "electron",
        getHostIdentity: () => Promise.resolve({ cliInstalled: true, hostId: "this-mac" }),
      });
      const context = localDesktopContext();
      render(
        <FileViewerContext.Provider value={context}>
          {viewerTree({
            open: true,
            path: "notes.md",
            comparisonDiff: {
              base: "comparison",
              changed: true,
              deleted: true,
              headIsWorkingCopy: false,
              query: comparisonQuery("# Notes", ""),
            },
          })}
        </FileViewerContext.Provider>,
      );

      // The current file is read and opens in its editor, with its workspace actions.
      expect(useFileContent).toHaveBeenLastCalledWith("conv_1", "notes.md", { visible: true });
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "editor");
      expect(screen.getByRole("textbox", { name: "Draft text" })).toBeInTheDocument();
      expect(await screen.findByRole("button", { name: "Open in VS Code" })).toBeInTheDocument();

      // The comparison's deletion is a diff to show and leave, not a file that's gone.
      fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
      const viewer = await screen.findByTestId("diff-viewer");
      expect(viewer).toHaveAttribute("data-before", "# Notes");
      expect(viewer).toHaveAttribute("data-after", "");
      fireEvent.click(screen.getByRole("button", { name: "Exit diff view" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "editor");
    });

    it("keeps comments off a committed snapshot's after side, and on for the working copy", async () => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      const snapshot = (headIsWorkingCopy: boolean) => ({
        base: "comparison" as const,
        changed: true,
        deleted: false,
        headIsWorkingCopy,
        query: comparisonQuery("v1", "v2 on another branch"),
      });
      const { unmount } = renderViewer({
        open: true,
        initialSearch: "diff=1",
        comparisonDiff: snapshot(false),
      });
      expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-commentable", "false");
      unmount();
      renderViewer({ open: true, initialSearch: "diff=1", comparisonDiff: snapshot(true) });
      expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-commentable", "true");
    });

    it("offers no diff for a file the comparison doesn't list, even one the last commit changed", async () => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({
        open: true,
        initialSearch: "diff=1",
        comparisonDiff: {
          base: "comparison",
          changed: false,
          deleted: false,
          headIsWorkingCopy: true,
          query: comparisonQuery("", ""),
        },
      });
      expect(await screen.findByTestId("code-viewer")).toBeInTheDocument();
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
    });
  });

  it("does not prepare a linked diff when changed-file discovery has already failed", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    await vi.mocked(useWorkspaceChangedFiles).withImplementation(
      () => ({ data: undefined, isError: true }) as ReturnType<typeof useWorkspaceChangedFiles>,
      async () => {
        renderViewer({ open: true, initialSearch: "diff=1" });
        await act(async () => {});
        expect(prepareDiffEditor).not.toHaveBeenCalled();
        expect(screen.queryByTestId("diff-viewer")).toBeNull();
      },
    );
  });

  it.each(["image.png", "document.pdf", "model.stl"])(
    "does not prepare a diff for %s even with an explicit link",
    async (path) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({ open: true, path, initialSearch: "diff=1" });
      await act(async () => {});
      expect(prepareDiffEditor).not.toHaveBeenCalled();
      expect(useFileDiff).toHaveBeenLastCalledWith("conv_1", path, { requested: false });
    },
  );

  it("writes ?diff=1 to the URL when the diff toggle button is clicked", async () => {
    // Start with no URL params and diff inactive.
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "file1.py" });

    // Baseline: CodeViewer shown, no diff param in URL.
    expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
    expect(screen.getByTestId("url-params").textContent).not.toContain("diff=");

    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));

    // After toggle: diff view shown, ?diff=1 added to URL.
    // Failure: diff sync useEffect did not call setSearchParams after diffActive changed.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.getByTestId("url-params").textContent).toContain("diff=1");
  });

  it("sends Show changes to the page's Changes review, and Open file leaves a diff", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onShowChanges = vi.fn();
    renderViewer({ open: true, path: "file1.py", onShowChanges });
    expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show changes" }));
    expect(onShowChanges).toHaveBeenCalledTimes(1);
    // The review shows the diff, so the file stays in its own view.
    expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
    cleanup();

    // A file that opens in a diff, as from a ?diff=1 link, leaves it with Open file.
    renderViewer({ open: true, path: "file1.py", onShowChanges, initialSearch: "diff=1" });
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(await screen.findByTestId("code-viewer")).toBeInTheDocument();
    expect(onShowChanges).toHaveBeenCalledTimes(1);
  });

  it.each(["image.png", "document.pdf", "model.stl"])(
    "offers a changed %s's changes in the page's Changes review, which has no inline diff",
    async (path) => {
      const files = [{ path, bytes: 10, modified_at: null, name: path, status: "modified" }];
      await vi.mocked(useWorkspaceChangedFiles).withImplementation(
        () =>
          ({ data: { available: true, data: files } }) as ReturnType<
            typeof useWorkspaceChangedFiles
          >,
        async () => {
          useCommentsMock.mockReturnValue(makeCommentsQuery([]));
          const onShowChanges = vi.fn();
          renderViewer({ open: true, path, onShowChanges });
          fireEvent.click(screen.getByRole("button", { name: "Show changes" }));
          expect(onShowChanges).toHaveBeenCalledTimes(1);
          cleanup();

          // Without a Changes review, the viewer still offers no diff for it.
          renderViewer({ open: true, path });
          expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
        },
      );
    },
  );

  it("opens a deleted file in its diff, with no Show changes or Open file, beside a Changes review", async () => {
    const files = [
      { path: "gone.py", bytes: 0, modified_at: null, name: "gone.py", status: "deleted" },
    ];
    await vi.mocked(useWorkspaceChangedFiles).withImplementation(
      () =>
        ({ data: { available: true, data: files } }) as ReturnType<typeof useWorkspaceChangedFiles>,
      async () => {
        useCommentsMock.mockReturnValue(makeCommentsQuery([]));
        renderViewer({ open: true, path: "gone.py", onShowChanges: vi.fn() });
        expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "Show changes" })).toBeNull();
        expect(screen.queryByRole("button", { name: "Open file" })).toBeNull();
      },
    );
  });

  it("offers no Show changes for an unchanged file, even beside a Changes review", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "image.png", onShowChanges: vi.fn() });
    expect(screen.queryByRole("button", { name: "Show changes" })).toBeNull();
  });

  it("removes ?diff from the URL when diff is toggled off", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });

    // Baseline: diff view active.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Exit diff view" }));

    // After toggle off: CodeViewer shown, ?diff param removed.
    // Failure: setSearchParams was not called to delete the diff param.
    expect(screen.queryByTestId("diff-viewer")).toBeNull();
    expect(screen.getByTestId("url-params").textContent).not.toContain("diff=");
  });

  it("shows a loading state until the diff payload loads (no collapsed-null mount)", () => {
    // While the diff query is in flight `data` is undefined. We must NOT mount
    // Monaco yet: useFileDiff uses null for new/deleted files, so collapsing the
    // loading state into null would mount with the wrong content and mis-set EOL
    // (onMount runs once). Failure here = the diff mounts before data arrives.
    vi.mocked(useFileDiff).mockReturnValue({ data: undefined } as ReturnType<typeof useFileDiff>);
    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
      expect(screen.getByText("Loading diff…")).toBeInTheDocument();
    } finally {
      // Restore the default (payload present) so later tests render the diff.
      vi.mocked(useFileDiff).mockReturnValue({
        data: { before: "old", after: "new" },
      } as ReturnType<typeof useFileDiff>);
    }
  });

  it.each([
    { baseline_state: "unknown", after: "current" },
    { baseline_state: "unknown", after: null },
    { baseline_state: undefined, after: "new file" },
  ] as const)("handles a missing original with $baseline_state and $after", async (payload) => {
    vi.mocked(useFileDiff).mockReturnValue({
      data: { before: null, ...payload },
    } as ReturnType<typeof useFileDiff>);
    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });
      if (payload.baseline_state === "unknown") {
        expect(screen.getByText("Original content unavailable")).toBeInTheDocument();
        expect(screen.queryByTestId("diff-viewer")).toBeNull();
      } else {
        expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
        expect(screen.queryByText("Original content unavailable")).toBeNull();
      }
    } finally {
      vi.mocked(useFileDiff).mockReturnValue({
        data: { before: "old", after: "new" },
      } as ReturnType<typeof useFileDiff>);
    }
  });

  it("surfaces the server's reason instead of hanging on the loading state when the diff fetch fails", () => {
    // On error, useFileDiff's `data` stays undefined — which would otherwise
    // read as still-loading forever. The diff view must show the failure
    // reason (e.g. a git_status_failed 500) so the read error is visible.
    vi.mocked(useFileDiff).mockReturnValue({
      data: undefined,
      isError: true,
      error: new Error("git status timed out after 5.0s"),
    } as ReturnType<typeof useFileDiff>);
    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
      expect(screen.queryByText("Loading diff…")).toBeNull();
      expect(
        screen.getByText(/Failed to load:\s*git status timed out after 5\.0s/),
      ).toBeInTheDocument();
    } finally {
      // Restore the default (payload present) so later tests render the diff.
      vi.mocked(useFileDiff).mockReturnValue({
        data: { before: "old", after: "new" },
      } as ReturnType<typeof useFileDiff>);
    }
  });
});

describe("FileViewer URL sync — comment param", () => {
  it("opens an HTML comment deep link before artifact source is available", () => {
    const previousFileQuery = vi.mocked(useFileContent).getMockImplementation();
    vi.mocked(useFileContent).mockReturnValue({ data: undefined } as ReturnType<
      typeof useFileContent
    >);
    try {
      useCommentsMock.mockReturnValue(
        makeCommentsQuery([{ ...makeComment("c1"), path: "report.html", anchor_content: null }]),
      );
      renderViewer({ open: true, path: "report.html", initialSearch: "comment=c1" });
      expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-comment-id", "c1");
    } finally {
      if (previousFileQuery) vi.mocked(useFileContent).mockImplementation(previousFileQuery);
    }
  });

  it("opens the comments panel when ?comment= matches a loaded comment", () => {
    const comment = makeComment("c1");
    useCommentsMock.mockReturnValue(makeCommentsQuery([comment]));

    renderViewer({ open: true, path: "file1.py", initialSearch: "comment=c1" });

    // Panel must open because the linked comment was found and applied.
    // Failure: linkedCommentAppliedRef logic did not run, or commentsQuery.data
    // was not available when the effect fired.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  });

  it("opens the comments panel for a linked comment it's given, with no ?comment= in the URL", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1"), makeComment("c2")]));
    // A saved Show diff doesn't hide the file the comment is on, and stays saved.
    writeFileViewPreferences({ ...DEFAULT_FILE_VIEW_PREFERENCES, diffActive: true });

    renderViewer({ open: true, path: "file1.py", linkedCommentId: "c2" });
    await act(async () => {});

    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-comment-id", "c2");
    expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
    expect(screen.queryByTestId("diff-viewer")).toBeNull();
    expect(readFileViewPreferences().diffActive).toBe(true);
    expect(screen.getByTestId("url-params").textContent).not.toContain("diff=1");
    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
  });

  it("applies the linked comment only once per component lifecycle", () => {
    // The one-shot ref (linkedCommentAppliedRef) prevents the effect from
    // re-applying the comment when comment data refreshes mid-session
    // (e.g. a polling refetch). The ?comment= param is intentionally kept in
    // the URL while the viewer is open; it's cleared by AppShell on close or
    // when the user navigates to a different file.
    const comment = makeComment("c1");
    useCommentsMock.mockReturnValue(makeCommentsQuery([comment]));
    const { rerender } = renderViewer({
      open: true,
      path: "file1.py",
      initialSearch: "comment=c1",
    });

    // First apply: panel opens.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // User manually closes the panel.
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    expect(screen.queryByTestId("comments-panel")).toBeNull();

    // Comment data refreshes — same comment ID still in deps, effect would
    // re-apply if not for the one-shot ref.
    useCommentsMock.mockReturnValue(makeCommentsQuery([comment, makeComment("c2")]));
    rerender(viewerTree({ open: true, path: "file1.py", initialSearch: "comment=c1" }));

    // Panel must stay closed — linkedCommentAppliedRef.current=true prevents
    // the effect from applying the comment a second time.
    // Failure: the ref guard was removed, causing the panel to reopen on data refresh.
    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("leaves the panel closed when ?comment= ID is not found in the loaded data", () => {
    // If the linked comment no longer exists (e.g. was deleted), the panel must
    // not open — the guard `if (!comment) return` prevents it.
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));

    renderViewer({ open: true, path: "file1.py", initialSearch: "comment=nonexistent" });

    // Panel must stay closed — no comment was matched.
    // Failure: the guard was removed, causing the panel to open even when the
    // comment could not be found.
    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });
});

describe("FileViewer URL sync — comment param (write)", () => {
  it("adds ?comment=<id> to the URL when a comment is clicked in the panel", () => {
    // Clicking a comment in CommentsPanel should sync its ID into the URL so
    // the address bar is always shareable without needing the explicit Copy Link button.
    // Failure: onClickComment handler doesn't call setSearchParams, so the param
    // is never written and the URL has no ?comment= after the click.
    const comment = makeComment("c1");
    useCommentsMock.mockReturnValue(makeCommentsQuery([comment]));

    renderViewer({ open: true, path: "file1.py" });

    // Manually open the panel.
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // Click the comment via the mock's exposed button.
    fireEvent.click(screen.getByRole("button", { name: "comment c1" }));

    // ?comment=c1 must now appear in the URL.
    // Failure: setSearchParams was not called from onClickComment.
    expect(screen.getByTestId("url-params").textContent).toContain("comment=c1");
  });

  it("updates ?comment= in the URL when a different comment is clicked", () => {
    // Clicking a second comment should replace the existing ?comment= param,
    // not accumulate multiple IDs.
    // Failure: setSearchParams was not called, or the param was appended
    // instead of replaced, leaving both IDs in the URL.
    const c1 = makeComment("c1");
    const c2 = makeComment("c2");
    useCommentsMock.mockReturnValue(makeCommentsQuery([c1, c2]));

    renderViewer({ open: true, path: "file1.py" });

    // Manually open the panel.
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));

    fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
    expect(screen.getByTestId("url-params").textContent).toContain("comment=c1");

    fireEvent.click(screen.getByRole("button", { name: "comment c2" }));

    // URL must reflect the NEW selection, not accumulate both.
    expect(screen.getByTestId("url-params").textContent).toContain("comment=c2");
    expect(screen.getByTestId("url-params").textContent).not.toContain("comment=c1");
  });

  it("does not write an addressed card selection to the URL", () => {
    const open = makeComment("c1");
    const addressed = makeComment("c2", "addressed");
    useCommentsMock.mockReturnValue(makeCommentsQuery([open, addressed]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
    expect(screen.getByTestId("url-params").textContent).toContain("comment=c1");

    fireEvent.click(screen.getByRole("button", { name: "comment c2" }));

    expect(screen.getByTestId("url-params").textContent).not.toContain("comment=");
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-comment-id", "c2");
  });
});

describe("FileViewer addressed selection", () => {
  it("keeps the selected comment active while Address All moves it", () => {
    const mutateAsync = vi.fn(() => new Promise<never>(() => {}));
    useOptionalCommentSenderMock.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync,
      isPending: false,
    });
    const comment = makeComment("c1");
    useCommentsMock.mockReturnValue(makeCommentsQuery([comment]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    expect(mutateAsync).toHaveBeenCalledWith({ comment_ids: ["c1"] });
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-comment-id", "c1");
  });
});

describe("FileViewer Address All", () => {
  const otherDraft = { ...makeComment("c2"), path: "other.py" };
  const otherSent = { ...makeComment("c3", "addressed"), path: "other.py" };
  const sentHere = makeComment("c4", "addressed");
  const localReview: Comment = {
    ...makeComment("pr-comment"),
    path: "review.py",
    anchor_metadata: {
      pr_url: "https://github.com/acme/app/pull/1",
      side: "RIGHT",
      line: 1,
      start_line: null,
      head_sha: "head",
      base_sha: "base",
    },
  };

  it.each([
    ["the open file and others", [makeComment("c1"), sentHere], ["c1", "c2"], 2],
    ["only other files", [sentHere], ["c2"], 1],
  ])("sends drafts from %s in one message", (_label, fileComments, expectedIds, fileCount) => {
    const mutateAsync = vi.fn(() => new Promise<never>(() => {}));
    useOptionalCommentSenderMock.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync,
      isPending: false,
    });
    // The session-wide list may lag behind this file's list: c4 is still a draft there,
    // the new draft c1 is missing, and the deleted draft c5 remains.
    const staleSessionComments = [
      ...fileComments.filter((c) => c.id !== "c1").map((c) => ({ ...c, status: "draft" as const })),
      makeComment("c5"),
      otherDraft,
      otherSent,
      localReview,
    ];
    useCommentsMock.mockImplementation((_sessionId, path) =>
      makeCommentsQuery(path ? fileComments : staleSessionComments),
    );

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(mutateAsync).toHaveBeenCalledWith({ comment_ids: expectedIds });
    const panel = screen.getByTestId("comments-panel");
    expect(panel).toHaveAttribute("data-address-count", String(expectedIds.length));
    expect(panel).toHaveAttribute("data-address-file-count", String(fileCount));
  });

  it("does not send or count local review comments on any path", () => {
    const mutateAsync = vi.fn();
    useOptionalCommentSenderMock.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync,
      isPending: false,
    });
    const localHere = { ...localReview, id: "pr-here", path: "file1.py" };
    useCommentsMock.mockImplementation((_sessionId, path) =>
      makeCommentsQuery(path ? [localHere] : [localHere, localReview]),
    );

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    expect(mutateAsync).not.toHaveBeenCalled();
    const panel = screen.getByTestId("comments-panel");
    expect(panel).toHaveAttribute("data-address-count", "0");
    expect(panel).toHaveAttribute("data-address-file-count", "0");
  });

  it.each([
    ["session", "loading", { data: undefined, isPending: true }],
    ["session", "failed", { data: undefined, isError: true }],
    ["file", "loading", { data: undefined, isPending: true }],
    ["file", "failed", { data: undefined, isError: true }],
  ] as const)("sends nothing until the %s list loads (%s)", (unavailableList, _state, query) => {
    const mutateAsync = vi.fn(() => new Promise<never>(() => {}));
    useOptionalCommentSenderMock.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync,
      isPending: false,
    });
    const unavailableQuery = query as unknown as ReturnType<typeof useComments>;
    let loaded = false;
    useCommentsMock.mockImplementation((_sessionId, path) => {
      if (!loaded && (path ? "file" : "session") === unavailableList) return unavailableQuery;
      return makeCommentsQuery(path ? [makeComment("c1")] : [makeComment("c1"), otherDraft]);
    });

    const { rerender } = renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    expect(mutateAsync).not.toHaveBeenCalled();
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-address-count", "0");

    loaded = true;
    rerender(viewerTree({ open: true, path: "file1.py" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(mutateAsync).toHaveBeenCalledWith({ comment_ids: ["c1", "c2"] });
  });

  it.each(["session", "file"] as const)(
    "keeps sending cached drafts when the %s list's refresh fails",
    (failedList) => {
      const mutateAsync = vi.fn(() => new Promise<never>(() => {}));
      useOptionalCommentSenderMock.mockReturnValue({
        mutate: vi.fn(),
        mutateAsync,
        isPending: false,
      });
      useCommentsMock.mockImplementation((_sessionId, path) => {
        const data = path ? [makeComment("c1")] : [makeComment("c1"), otherDraft];
        const isError = (path ? "file" : "session") === failedList;
        return { data, isError } as unknown as ReturnType<typeof useComments>;
      });

      renderViewer({ open: true, path: "file1.py" });
      fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
      fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

      expect(mutateAsync).toHaveBeenCalledWith({ comment_ids: ["c1", "c2"] });
      expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-address-count", "2");
    },
  );

  interface SendResult {
    formatted_message: string;
    sent_comment_ids: string[];
    attachments: never[];
    delivered: boolean;
  }

  function mockDeferredSender() {
    const calls: { resolve: (value: SendResult) => void; reject: (err: Error) => void }[] = [];
    const mutate = vi.fn();
    const mutateAsync = vi.fn(
      () =>
        new Promise<SendResult>((resolve, reject) => {
          calls.push({ resolve, reject });
        }),
    );
    const requireCall = (index: number) => {
      const call = calls[index];
      if (!call) {
        throw new Error(`Expected deferred call at index ${index}, got ${calls.length}`);
      }
      return call;
    };
    useOptionalCommentSenderMock.mockReturnValue({ mutate, mutateAsync, isPending: false });
    return { calls, requireCall, mutate, mutateAsync };
  }

  it("closes the comments panel after Address All succeeds", async () => {
    const onCommentsOpenChange = vi.fn();
    const { requireCall, mutate, mutateAsync } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    renderViewer({ open: true, path: "file1.py", onCommentsOpenChange });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    expect(mutate).not.toHaveBeenCalled();
    expect(mutateAsync).toHaveBeenCalledWith({ comment_ids: ["c1"] });
    // Still open while pending.
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    await act(async () => {
      requireCall(0).resolve({
        formatted_message: "please address these",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: true,
      });
    });

    expect(screen.queryByTestId("comments-panel")).toBeNull();
    expect(onCommentsOpenChange).toHaveBeenLastCalledWith(false);
  });

  it("keeps the comments panel open and shows the error when Address All fails", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    await act(async () => {
      requireCall(0).reject(new Error("500 Internal Server Error"));
    });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("500 Internal Server Error");
  });

  it("keeps the comments panel open with an error when delivery returns delivered: false", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    await act(async () => {
      requireCall(0).resolve({
        formatted_message: "please address these",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: false,
      });
    });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The message didn't reach the agent; the comments stay unhandled.",
    );
  });

  it("clears the Address All error on manual close and retry", async () => {
    let mode: "error" | "pending" = "error";
    const mutateAsync = vi.fn(() =>
      mode === "error" ? Promise.reject(new Error("Network error")) : new Promise<never>(() => {}),
    );
    useOptionalCommentSenderMock.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync,
      isPending: false,
    });
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Network error");

    // Retrying clears the stale error immediately before the attempt settles.
    mode = "pending";
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    expect(screen.queryByRole("alert")).toBeNull();

    // Fail again, then manually close and reopen — stale error is gone.
    mode = "error";
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Network error");
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores late Address All settlement after hiding and reopening the sidebar", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    // Hide and reopen before the in-flight send settles.
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));

    await act(async () => {
      requireCall(0).resolve({
        formatted_message: "ok",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: true,
      });
    });
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // Hidden+reopened attempts that reject or return delivered: false must not leak onto the new visit.
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    await act(async () => {
      requireCall(1).reject(new Error("late failure"));
    });
    expect(screen.queryByRole("alert")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    await act(async () => {
      requireCall(2).resolve({
        formatted_message: "ok",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: false,
      });
    });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores late Address All settlement after the workspace collapses (mediaActive=false) and reopens", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    const { rerender } = renderViewer({ open: true, mediaActive: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    // Collapse the workspace (viewer stays mounted with open=true, mediaActive=false) then reopen.
    rerender(viewerTree({ open: true, mediaActive: false, path: "file1.py" }));
    rerender(viewerTree({ open: true, mediaActive: true, path: "file1.py" }));

    await act(async () => {
      requireCall(0).resolve({
        formatted_message: "ok",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: true,
      });
    });
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    // A rejection settled after collapse/reopen must not leak an alert onto the reopened sidebar.
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    rerender(viewerTree({ open: true, mediaActive: false, path: "file1.py" }));
    rerender(viewerTree({ open: true, mediaActive: true, path: "file1.py" }));

    await act(async () => {
      requireCall(1).reject(new Error("collapsed failure"));
    });
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores late Address All settlement after switching sessions", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    const { rerender } = renderViewer({ open: true, conversationId: "conv_1", path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    rerender(viewerTree({ open: true, conversationId: "conv_2", path: "file1.py" }));
    await act(async () => {
      requireCall(0).resolve({
        formatted_message: "ok",
        sent_comment_ids: ["c1"],
        attachments: [],
        delivered: true,
      });
    });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();

    // Also verify late rejection from an earlier session does not surface on conv_2.
    rerender(viewerTree({ open: true, conversationId: "conv_1", path: "file1.py" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));
    rerender(viewerTree({ open: true, conversationId: "conv_2", path: "file1.py" }));
    await act(async () => {
      requireCall(1).reject(new Error("conv_1 error"));
    });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("invalidates a pending Address All attempt in the layout phase when session changes before passive effects", async () => {
    const { requireCall } = mockDeferredSender();
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));

    let settled = false;
    function CommitProbe({ convId }: { convId: string }) {
      useLayoutEffect(() => {
        if (convId === "conv_2" && !settled) {
          settled = true;
          // Runs after FileViewer commits + runs its layout effects, before passive effects.
          queueMicrotask(() => {
            requireCall(0).resolve({
              formatted_message: "ok",
              sent_comment_ids: ["c1"],
              attachments: [],
              delivered: true,
            });
          });
        }
      }, [convId]);
      return null;
    }

    let triggerSwitch: (() => void) | undefined;
    function SwitchHarness() {
      const [convId, setConvId] = useState("conv_1");
      triggerSwitch = () => startTransition(() => setConvId("conv_2"));
      return (
        <>
          {viewerTree({ open: true, conversationId: convId, path: "file1.py" })}
          <CommitProbe convId={convId} />
        </>
      );
    }

    render(<SwitchHarness />);
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    fireEvent.click(screen.getByRole("button", { name: "address all comments" }));

    // Trigger outside act so React runs commit + useLayoutEffect, drains microtasks
    // (settling call 0), and only then flushes passive useEffect.
    triggerSwitch?.();
    await waitFor(() => expect(settled).toBe(true));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  });
});

describe("FileViewer copy-link button", () => {
  it("renders a Copy link button in the viewer header toolbar", () => {
    // The button must always be present when the viewer is open so users can
    // share a link to the current file (with its current diff/view state baked in).
    // Failure: the button was not added to the toolbar, or its aria-label changed.
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true });

    expect(screen.getByRole("button", { name: "Copy link to file" })).toBeInTheDocument();
  });
});

// ── Artifact links: copy / open in new tab / revoke ─────────────────────────
//
// Standalone, the file viewer also exposes the artifact capability URL: a
// "Copy file link" action (raw view for any file type) and, for HTML, "Open in
// new tab" pointing at the same URL. Embed mode cannot reach the artifact route
// through its fetcher, so both actions and "Revoke links" are standalone-only.

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** A popup a test controls, shaped like the window `openHtmlInNewTab` touches. */
function fakePopup() {
  const doc = document.implementation.createHTMLDocument("popup");
  return {
    document: doc,
    location: { href: "" },
    // Non-null on purpose: the test only passes if production severs the
    // back-reference, not because the fake already started without one.
    opener: {} as unknown,
    close: vi.fn(),
  };
}

describe("FileViewer artifact links", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  const openSettingsMenu = () =>
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });

  it("copies the standalone artifact URL composed from origin + basePath", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    authenticatedFetchMock.mockResolvedValue(
      jsonResponse({ url: "/v1/artifacts/tok/file1.py", nonce: "n1", kind: "file" }),
    );
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

    renderViewer({ open: true });
    fireEvent.click(screen.getByRole("button", { name: "Copy file link" }));

    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        `${window.location.origin}/proxy/6767/v1/artifacts/tok/file1.py`,
      ),
    );
    expect(JSON.parse(authenticatedFetchMock.mock.calls[0][1]?.body as string)).toEqual({
      path: "file1.py",
      view: "raw",
    });
  });

  it("mints the visit view for HTML files so the link can carry comments", async () => {
    authenticatedFetchMock.mockResolvedValue(
      jsonResponse({ url: "/v1/artifacts/tok/page.html", nonce: "n1", kind: "file" }),
    );
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

    renderViewer({ open: true, path: "page.html" });
    fireEvent.click(screen.getByRole("button", { name: "Copy file link" }));

    await waitFor(() => expect(writeText).toHaveBeenCalled());
    // The copy action is the commentable link; "Open in new tab" below keeps
    // minting raw, so a page-only address stays one action away.
    expect(JSON.parse(authenticatedFetchMock.mock.calls[0][1]?.body as string)).toEqual({
      path: "page.html",
      view: "visit",
    });
  });

  it("hides the artifact link and revoke actions in embed mode", () => {
    vi.mocked(hasOmnigentHostFetcher).mockReturnValue(true);
    renderViewer({ open: true });

    expect(screen.queryByRole("button", { name: "Copy file link" })).toBeNull();
    openSettingsMenu();
    expect(screen.queryByRole("menuitem", { name: "Revoke links" })).toBeNull();
    // The rest of the settings menu still behaves as before.
    expect(screen.getByRole("menuitem", { name: "Download file" })).toBeInTheDocument();
  });

  it("opens the tab synchronously, then points it at the artifact URL once minted", async () => {
    const popup = fakePopup();
    const openSpy = vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
    let resolveMint!: (res: Response) => void;
    authenticatedFetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        resolveMint = resolve;
      }),
    );

    renderViewer({ open: true, path: "page.html" });
    fireEvent.click(screen.getByRole("button", { name: "Open in new tab" }));

    // The blank tab is opened before the mint can resolve (popup blockers), and
    // it keeps no back-reference to the shell.
    expect(openSpy).toHaveBeenCalledWith("about:blank", "_blank");
    expect(popup.opener).toBeNull();

    resolveMint(jsonResponse({ url: "/v1/artifacts/tok/page.html", nonce: "n1", kind: "bundle" }));
    await waitFor(() =>
      expect(popup.location.href).toBe(`${window.location.origin}/v1/artifacts/tok/page.html`),
    );
    expect(JSON.parse(authenticatedFetchMock.mock.calls[0][1]?.body as string)).toEqual({
      path: "page.html",
      view: "raw",
    });
  });

  it("closes the opened tab and shows a failure notice when the mint fails", async () => {
    const popup = fakePopup();
    vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
    authenticatedFetchMock.mockResolvedValue(new Response(null, { status: 403 }));

    renderViewer({ open: true, path: "page.html" });
    fireEvent.click(screen.getByRole("button", { name: "Open in new tab" }));

    await waitFor(() => expect(popup.close).toHaveBeenCalled());
    expect(popup.location.href).toBe("");
    expect(toast.error).toHaveBeenCalledWith("Failed to open in new tab");
  });

  it("keeps the srcdoc popup in embed mode", () => {
    vi.mocked(hasOmnigentHostFetcher).mockReturnValue(true);
    const popup = fakePopup();
    vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);

    renderViewer({ open: true, path: "page.html" });
    fireEvent.click(screen.getByRole("button", { name: "Open in new tab" }));

    // The embed path writes the prepared document into an iframe instead of
    // navigating the tab; no artifact request is made.
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
    const frame = popup.document.querySelector("iframe");
    expect(frame?.getAttribute("srcdoc")).toContain('<base target="_blank">');
    expect(popup.location.href).toBe("");
  });

  it("revokes on confirm and bumps the preview key", async () => {
    authenticatedFetchMock.mockResolvedValue(new Response(null, { status: 204 }));

    renderViewer({ open: true, path: "page.html" });
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-preview-key", "0");

    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Revoke links" }));
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));

    // The bumped key is what remounts the preview; CodeViewer.test.tsx proves
    // the real CodeViewer turns it into a fresh preview mount + mint.
    await waitFor(() =>
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-preview-key", "1"),
    );
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
    expect(authenticatedFetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv_1/artifacts/revoke");
    expect(authenticatedFetchMock.mock.calls[0][1]).toMatchObject({ method: "POST" });
    expect(toast.success).toHaveBeenCalledWith("Links revoked");
  });

  it("does not post when the revoke dialog is cancelled", () => {
    renderViewer({ open: true });
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Revoke links" }));
    expect(screen.getByText("Revoke links?")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(authenticatedFetchMock).not.toHaveBeenCalled();
    expect(screen.queryByText("Revoke links?")).toBeNull();
  });

  it("shows a failure notice when revoke is refused", async () => {
    authenticatedFetchMock.mockResolvedValue(new Response(null, { status: 403 }));
    renderViewer({ open: true });
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Revoke links" }));
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Failed to revoke links"));
    expect(toast.success).not.toHaveBeenCalled();
  });
});

describe("FileViewer unsent comment drafts", () => {
  it("restores a draft's anchor when returning to its file", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    setCommentDraft("conv_1", "file1.py", {
      start_index: 10,
      end_index: 20,
      anchor_content: "hello",
      body: "unsent draft",
    });

    const { rerender } = renderViewer({ open: true, path: "file1.py" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "10");

    // The agent (or the user) switches to another file: no draft there, so the
    // composer anchor goes away.
    rerender(viewerTree({ open: true, path: "b.py" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "");

    rerender(viewerTree({ open: true, path: "file1.py" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "10");
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-end", "20");

    clearCommentDraft("conv_1", "file1.py");
  });

  it("restores the draft when a file-type switch changes the view mode and back", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    setCommentDraft("conv_1", "page.html", {
      start_index: 0,
      end_index: 4,
      anchor_content: "page",
      body: "html draft",
    });

    // page.html opens in preview mode; b.py in source.
    const { rerender } = renderViewer({ open: true, path: "page.html" });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "0");

    rerender(viewerTree({ open: true, path: "b.py" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "");

    // Back on the HTML page the mode returns to preview; that mode change came
    // with the navigation, so it must not clear the restored draft anchor.
    rerender(viewerTree({ open: true, path: "page.html" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "0");
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-end", "4");

    clearCommentDraft("conv_1", "page.html");
  });
});

// ── Comment post settlement ─────────────────────────────────────────────────
//
// A post resolves after the user may have moved on. Success dismisses the
// selection the post came from, but a selection picked while it was in flight
// belongs to the user and must survive the late resolution.

describe("FileViewer comment post settlement", () => {
  function deferredPost() {
    let resolve!: () => void;
    const promise = new Promise<void>((r) => {
      resolve = r;
    });
    return { promise, resolve };
  }

  it("dismisses the submitted selection but not one picked while the post was pending", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const firstPost = deferredPost();
    const secondPost = deferredPost();
    addCommentMutateAsync
      .mockReturnValueOnce(firstPost.promise)
      .mockReturnValueOnce(secondPost.promise);

    renderViewer({ open: true, path: "file1.py" });

    // A post from the current selection still dismisses it on success.
    fireEvent.click(screen.getByRole("button", { name: "select text" }));
    fireEvent.click(screen.getByRole("button", { name: "add comment" }));
    await act(async () => {
      firstPost.resolve();
    });
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "");

    // The second post's selection is replaced while the request is in flight.
    fireEvent.click(screen.getByRole("button", { name: "select text" }));
    fireEvent.click(screen.getByRole("button", { name: "add comment" }));
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "0");
    fireEvent.click(screen.getByRole("button", { name: "select other text" }));

    await act(async () => {
      secondPost.resolve();
    });

    // The late success must not erase the newer selection.
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-start", "10");
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-end", "14");
  });
});

describe("FileViewer editable file path", () => {
  it("rejects a successful directory listing and keeps the current file open while editing", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    authenticatedFetchMock.mockResolvedValueOnce(
      Response.json({ object: "list", data: [], has_more: false }, { status: 200 }),
    );
    const onNavigateTo = vi.fn();
    renderViewer({
      open: true,
      path: "docs/current.md",
      initialSearch: "file=docs%2Fcurrent.md",
      onNavigateTo,
    });
    fireEvent.click(screen.getByRole("button", { name: "Edit file path: docs/current.md" }));
    const input = screen.getByRole("textbox", { name: "File path" });
    fireEvent.change(input, { target: { value: "docs" } });
    fireEvent.submit(input.closest("form")!);

    expect(await screen.findByRole("alert")).toHaveTextContent("This is a folder");
    expect(authenticatedFetchMock).toHaveBeenCalledWith(
      "/v1/sessions/conv_1/resources/environments/default/filesystem/docs",
      { signal: expect.any(AbortSignal) },
    );
    expect(input).toHaveValue("docs");
    expect(input).toBeEnabled();
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=docs%2Fcurrent.md");
    expect(codeViewerRenders).toHaveBeenLastCalledWith(
      expect.objectContaining({ path: "docs/current.md" }),
    );
    expect(onNavigateTo).not.toHaveBeenCalled();

    authenticatedFetchMock.mockResolvedValueOnce(
      Response.json({
        object: "session.environment.filesystem.file_content",
        path: "docs/next.md",
        content: "# Next",
        encoding: "utf-8",
        bytes: 6,
      }),
    );
    fireEvent.change(input, { target: { value: "docs/next.md" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => expect(onNavigateTo).toHaveBeenCalledExactlyOnceWith("docs/next.md"));
  });

  it.each(["editor", "preview", "source"] as const)("selects the full path in %s mode", (mode) => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({ ...DEFAULT_FILE_VIEW_PREFERENCES, previewableViewMode: mode });
    const context = localDesktopContext();
    render(
      <FileViewerContext.Provider value={context}>
        {viewerTree({ open: true, path: "docs/notes.md" })}
      </FileViewerContext.Provider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit file path: docs/notes.md" }));
    const input = screen.getByRole("textbox", { name: "File path" }) as HTMLInputElement;
    expect(input.value).toBe("/repo/docs/notes.md");
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe(input.value.length);
  });
});

describe("FileViewer file sharing", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  it("opens file sharing from the toolbar while preserving copy link", async () => {
    const onShare = vi.fn();
    renderViewer({ open: true, onShare });

    const button = screen.getByRole("button", { name: "Share file" });
    act(() => button.focus());
    const tooltip = await screen.findByRole("tooltip");
    expect(button).toHaveAttribute("aria-describedby", tooltip.id);
    expect(tooltip).toHaveTextContent("Share file");
    fireEvent.click(button);

    expect(onShare).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Copy link to file" })).toBeInTheDocument();
  });

  it("omits sharing when no share action is available", () => {
    renderViewer({ open: true });

    expect(screen.queryByRole("button", { name: "Share file" })).toBeNull();
  });

  it("disables sharing and explains the server restriction", async () => {
    const onShare = vi.fn();
    const reason = "Sharing has been disabled for this Omnigent server.";
    renderViewer({ open: true, onShare, shareDisabledReason: reason });

    const button = screen.getByRole("button", { name: `Share file disabled: ${reason}` });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onShare).not.toHaveBeenCalled();
    fireEvent.pointerMove(button.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
  });

  it("opens sharing from the narrow toolbar overflow", () => {
    installCollapsedToolbar();
    const onShare = vi.fn();
    renderViewer({ open: true, onShare });

    fireEvent.pointerDown(screen.getByRole("button", { name: "More actions" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Share file" }));

    expect(onShare).toHaveBeenCalledOnce();
  });

  it("keeps sharing disabled in the narrow toolbar overflow", async () => {
    installCollapsedToolbar();
    const onShare = vi.fn();
    const reason = "Sharing is unavailable from a local server.";
    renderViewer({ open: true, onShare, shareDisabledReason: reason });

    fireEvent.pointerDown(screen.getByRole("button", { name: "More actions" }), { button: 0 });
    const item = screen.getByRole("menuitem", { name: `Share file disabled: ${reason}` });
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item);
    expect(onShare).not.toHaveBeenCalled();
    fireEvent.pointerMove(item.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
  });
});

function makeAnchoredComment(
  overrides: Partial<Comment> &
    Pick<Comment, "id" | "start_index" | "end_index" | "anchor_content">,
): Comment {
  return {
    conversation_id: "conv_1",
    path: "file1.py",
    body: "comment body",
    status: "draft",
    created_at: 0,
    created_by: null,
    ...overrides,
  } as Comment;
}

describe("classifyAndRemapComments", () => {
  it("keeps a legacy 0–0 HTML quote unknown when a script contains the text", () => {
    const comment = makeAnchoredComment({
      id: "legacy-html",
      start_index: 0,
      end_index: 0,
      anchor_content: "Code",
    });
    const source = '<script>const first = "Code";</script><p>Alpha Code</p><p>Beta Code</p>';
    expect(classifyAndRemapComments([comment], source).open).toEqual([comment]);
  });

  it("does not remap rendered HTML text into a script string or raw source", () => {
    const typed = encodeRenderedTextAnchor({
      v: 1,
      kind: "html",
      text: "Code",
      occ: 1,
      prefix: "Alpha Code Beta ",
      suffix: "",
    })!;
    const comment = makeAnchoredComment({
      id: "rendered",
      start_index: 0,
      end_index: 0,
      anchor_content: typed,
    });
    const source = '<script>const label = "Code"</script><p>Code</p><p>Code</p>';
    expect(classifyAndRemapComments([comment], source).open).toEqual([comment]);
  });

  it("uses legacy search after the Markdown remapping module fails to load", () => {
    const comment = makeAnchoredComment({
      id: "failed-load",
      path: "doc.md",
      start_index: 0,
      end_index: 16,
      anchor_content: "say word now",
    });
    const addressed = { ...comment, id: "addressed", status: "addressed" as const };
    expect(classifyAndRemapComments([comment], "prefix say word now").open).toEqual([comment]);
    expect(classifyAndRemapComments([comment, addressed], "prefix say word now", null)).toEqual({
      open: [{ ...comment, start_index: 7, end_index: 19 }],
      addressed: [addressed],
    });
  });
  it("uses source-aware remapping only for open formatted Markdown anchors", () => {
    const formatted = makeAnchoredComment({
      id: "formatted",
      path: "doc.md",
      start_index: 0,
      end_index: 16,
      anchor_content: "say word now",
    });
    const literal = { ...formatted, id: "literal", end_index: 12 };
    const addressed = { ...formatted, id: "addressed", status: "addressed" as const };
    const remapped = { ...formatted, start_index: 7, end_index: 19 };
    const remap = vi.fn(() => remapped);
    const result = classifyAndRemapComments(
      [formatted, literal, addressed],
      "prefix say word now",
      remap,
    );
    expect(result.open).toEqual([remapped, { ...literal, start_index: 7, end_index: 19 }]);
    expect(result.addressed).toEqual([addressed]);
    expect(remap).toHaveBeenCalledExactlyOnceWith(formatted, "prefix say word now");
  });
  it.each(["doc.md", "doc.markdown", "doc.MD"])(
    "preserves a markup-spanning raw range in %s instead of relocating to a literal copy",
    (path) => {
      const comment = makeAnchoredComment({
        id: "split-word",
        path,
        start_index: 21,
        end_index: 27,
        anchor_content: "word",
      });

      expect(classifyAndRemapComments([comment], "[Details](word) word wo**rd**").open).toEqual([
        comment,
      ]);
    },
  );

  it.each(["file1.py", "doc.md"])("still remaps literal source selections in %s", (path) => {
    const comment = makeAnchoredComment({
      id: "literal-word",
      path,
      start_index: 0,
      end_index: 4,
      anchor_content: "word",
    });

    expect(classifyAndRemapComments([comment], "prefix word").open).toEqual([
      { ...comment, start_index: 7, end_index: 11 },
    ]);
  });

  it("buckets addressed comments separately and never remaps them", () => {
    const fileContent = "AAAA\nhello world\n";
    const addressed = makeAnchoredComment({
      id: "c_done",
      status: "addressed",
      start_index: 0,
      end_index: 5,
      anchor_content: "hello",
    });

    const result = classifyAndRemapComments([addressed], fileContent);

    expect(result.open).toHaveLength(0);
    expect(result.addressed).toHaveLength(1);
    expect(result.addressed[0].start_index).toBe(0);
    expect(result.addressed[0].end_index).toBe(5);
  });

  it("keeps a draft comment at its stored offsets when the anchor still matches", () => {
    const c = makeAnchoredComment({
      id: "c1",
      start_index: 0,
      end_index: 5,
      anchor_content: "hello",
    });

    const result = classifyAndRemapComments([c], "hello world");

    expect(result.open).toHaveLength(1);
    expect(result.open[0].start_index).toBe(0);
    expect(result.open[0].end_index).toBe(5);
  });

  it("keeps a short duplicate anchor at the closest stored occurrence", () => {
    const fileContent = "foo bar foo baz";
    const c = makeAnchoredComment({
      id: "c_short_duplicate",
      start_index: 8,
      end_index: 11,
      anchor_content: "foo",
    });

    const result = classifyAndRemapComments([c], fileContent);

    expect(result.open).toHaveLength(1);
    expect(result.open[0].start_index).toBe(8);
    expect(result.open[0].end_index).toBe(11);
  });

  it("remaps a draft comment's offsets when an edit above the anchor shifts it", () => {
    const anchor = "target text";
    const originalStart = 12;
    const fileContent = "NEW HEADER\npadding line\n" + anchor + " trailing";
    const newStart = fileContent.indexOf(anchor);
    expect(newStart).not.toBe(originalStart); // the anchor really moved

    const c = makeAnchoredComment({
      id: "c2",
      start_index: originalStart,
      end_index: originalStart + anchor.length,
      anchor_content: anchor,
    });

    const result = classifyAndRemapComments([c], fileContent);

    expect(result.open).toHaveLength(1);
    expect(result.open[0].start_index).toBe(newStart);
    expect(result.open[0].end_index).toBe(newStart + anchor.length);
  });

  it("keeps a draft comment (detached) when its anchor was deleted from the file", () => {
    const c = makeAnchoredComment({
      id: "c3",
      start_index: 40,
      end_index: 60,
      anchor_content: "def deleted_function():",
    });

    // Anchor text is absent — comment must be kept at stored offsets, not dropped.
    const result = classifyAndRemapComments([c], "completely different content");

    expect(result.open).toHaveLength(1);
    expect(result.open[0].id).toBe("c3");
    expect(result.open[0].start_index).toBe(40);
    expect(result.open[0].end_index).toBe(60);
  });

  it("falls back to a global search when no occurrence is near the stored offset", () => {
    // Only occurrence is ~600 chars from the stale stored offset (outside the
    // ±200 nearby window), so the global-search fallback must still find it.
    const anchor = "x = 1";
    const fileContent = "y = 2\n".repeat(100) + anchor;
    const realIdx = fileContent.indexOf(anchor);

    const c = makeAnchoredComment({
      id: "c4",
      start_index: 0,
      end_index: anchor.length,
      anchor_content: anchor,
    });

    const result = classifyAndRemapComments([c], fileContent);

    expect(result.open).toHaveLength(1);
    expect(result.open[0].start_index).toBe(realIdx);
    expect(result.open[0].end_index).toBe(realIdx + anchor.length);
  });

  it("keeps draft comments at stored offsets while file content is still loading", () => {
    // Empty fileContent (query unresolved) must not drop comments.
    const c = makeAnchoredComment({
      id: "c5",
      start_index: 10,
      end_index: 20,
      anchor_content: "something",
    });

    const result = classifyAndRemapComments([c], "");

    expect(result.open).toHaveLength(1);
    expect(result.open[0].start_index).toBe(10);
    expect(result.open[0].end_index).toBe(20);
  });

  it("keeps an anchor-less draft comment unchanged", () => {
    const c = makeAnchoredComment({
      id: "c6",
      start_index: 0,
      end_index: 0,
      anchor_content: null,
    });

    const result = classifyAndRemapComments([c], "any content");

    expect(result.open).toHaveLength(1);
    expect(result.open[0].id).toBe("c6");
  });

  it("skips remapping for PDF geometry anchors", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello PDF");
    const c = makeAnchoredComment({
      id: "c_pdf",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });

    const result = classifyAndRemapComments([c], "%PDF-1.4 binary bytes");

    expect(result.open).toHaveLength(1);
    expect(result.open[0]).toEqual(c);
  });

  it("keeps an element anchor at its stored offsets", () => {
    const anchor: ElementAnchorV1 = {
      v: 1,
      kind: "element",
      page: { url: "", title: "", vw: 800, vh: 600, sx: 0, sy: 0, dpr: 1 },
      target: {
        label: "button.option",
        css: "button.option",
        xpath: "//button",
        quote: { exact: "Alpha", prefix: "", suffix: "" },
        fingerprint: "1:1:abcd",
        neighborText: "",
        tag: "BUTTON",
        id: "",
        role: "",
        ariaLabel: "",
        text: "Alpha",
      },
      rect: { x: 10, y: 20, w: 120, h: 32 },
      region: null,
      selectedText: "",
      console: [],
      network: [],
      screenshot: null,
    };
    const c = makeAnchoredComment({
      id: "c_element",
      start_index: 456,
      end_index: 456,
      anchor_content: encodeElementAnchor(anchor),
    });

    // The stored offsets do not appear in the content at all; the branch must
    // still keep the comment rather than searching for the encoded JSON.
    const result = classifyAndRemapComments([c], "completely different content");

    expect(result.open).toHaveLength(1);
    expect(result.open[0]).toEqual(c);
  });

  // Spec/xfail: a draft comment whose anchor can no longer be found
  // is currently returned in `open` at its stale stored offsets with no marker,
  // so the UI shows it as if still attached. The desired behavior is a
  // first-class detached/stale flag the UI can surface. `it.fails` asserts the
  // current code does NOT yet flag detached comments; flip to a normal `it`
  // once that lands.
  it.fails("flags a draft comment as detached when its anchor was deleted", () => {
    const c = makeAnchoredComment({
      id: "c_detached",
      start_index: 40,
      end_index: 60,
      anchor_content: "def deleted_function():",
    });

    const result = classifyAndRemapComments([c], "completely different content");

    // Spec: the un-remappable comment carries an explicit detached/stale marker.
    const flagged = result.open[0] as Comment & { detached?: boolean; stale?: boolean };
    expect(flagged.detached ?? flagged.stale).toBe(true);
  });
});

it("passes a legacy HTML 0–0 quote through classification to the preview unchanged", () => {
  const legacy = makeAnchoredComment({
    id: "legacy-html-preview",
    start_index: 0,
    end_index: 0,
    anchor_content: "Code",
  });
  const source = '<script>const first = "Code";</script><p>Alpha Code</p><p>Beta Code</p>';
  vi.mocked(useFileContent).mockReturnValue({
    data: { content: source, path: "page.html" },
  } as ReturnType<typeof useFileContent>);
  useCommentsMock.mockReturnValue(makeCommentsQuery([legacy]));
  try {
    renderViewer({ open: true, path: "page.html" });
    expect(codeViewerComments).toHaveBeenLastCalledWith([legacy]);
  } finally {
    vi.mocked(useFileContent).mockReturnValue({
      data: { content: "", path: "file1.py" },
    } as ReturnType<typeof useFileContent>);
  }
});

// ── Header close affordance ─────────────────────────────────────────────────
//
// The left-side ← back arrow is the dismiss affordance for the mobile
// full-screen overlay (non-frameless). On desktop the viewer is embedded in
// the tabbed Files rail (frameless), where tabs own open/close, so the back
// button is hidden there.

describe("FileViewer Escape ownership", () => {
  it("marks itself as owning Escape while Escape would close its tab", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(
      <>
        {viewerTree({ open: true, escapeCloses: true, syncUrl: false })}
        <button type="button">Chat</button>
      </>,
    );
    const viewer = screen.getByTestId("file-viewer");
    expect(viewer).toHaveAttribute("data-escape-owner");

    // Working in the chat leaves Escape to the chat.
    fireEvent.mouseDown(screen.getByRole("button", { name: "Chat" }));
    expect(viewer).not.toHaveAttribute("data-escape-owner");
    fireEvent.mouseDown(viewer);
    expect(viewer).toHaveAttribute("data-escape-owner");

    // With Find open, Escape closes Find first, so the viewer still owns it.
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Find in file" }));
    // The menu took focus; the app's Find bar takes it back into the viewer.
    fireEvent.mouseDown(viewer);
    expect(viewer).toHaveAttribute("data-escape-owner");
  });

  it("leaves Escape to an open Find bar over a pending question", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onClose = vi.fn();
    const onReject = vi.fn();
    render(
      <>
        {viewerTree({ open: true, escapeCloses: true, syncUrl: false, onClose })}
        <AskUserQuestionForm
          elicitationId="elic_find"
          questions={[
            { id: "pick", question: "Pick one", multiSelect: false, options: [{ label: "A" }] },
          ]}
          onSubmit={vi.fn()}
          onReject={onReject}
          keyboardActive
        />
      </>,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Find in file" }));
    // Focus leaves the search box for the file's text, still inside the viewer.
    const viewer = screen.getByTestId("file-viewer");
    fireEvent.mouseDown(screen.getByTestId("code-viewer"));
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(viewer).toHaveAttribute("data-escape-owner");
    expect(onReject).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each([true, false])(
    "leaves Escape to a question typed into after the viewer (syncUrl=%s)",
    (syncUrl) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      const onClose = vi.fn();
      const onReject = vi.fn();
      render(
        <>
          {viewerTree({ open: true, escapeCloses: true, syncUrl, onClose })}
          <AskUserQuestionForm
            elicitationId="elic_viewer"
            questions={[
              { id: "pick", question: "Pick one", multiSelect: false, options: [{ label: "A" }] },
            ]}
            onSubmit={vi.fn()}
            onReject={onReject}
            keyboardActive
          />
        </>,
      );
      const custom = screen.getByTestId("ask-user-question-custom-input");
      fireEvent.focusIn(custom);
      custom.focus();
      fireEvent.keyDown(custom, { key: "Escape" });
      expect(onReject).not.toHaveBeenCalled();
      expect(screen.getByTestId("ask-user-question-form")).toHaveFocus();
      expect(onClose).not.toHaveBeenCalled();
    },
  );

  it("doesn't own Escape when Escape doesn't close it", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(viewerTree({ open: true }));
    expect(screen.getByTestId("file-viewer")).not.toHaveAttribute("data-escape-owner");
  });
});

describe("FileViewer header close affordance", () => {
  it("lists Esc on Close only while Esc would close the viewer", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(viewerTree({ open: true, mobileOverlay: true, escapeCloses: true }));
    const closeKeys = async () => {
      fireEvent.pointerMove(screen.getByRole("button", { name: "Close file viewer" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByRole("tooltip");
      const keys = Array.from(tooltip.querySelectorAll("kbd"), (key) => key.textContent);
      fireEvent.pointerLeave(screen.getByRole("button", { name: "Close file viewer" }));
      return keys;
    };
    expect(await closeKeys()).toEqual(["Esc"]);

    // Find keeps Esc for closing itself.
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Find in file" }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-search-open", "true");
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    expect(await closeKeys()).toEqual([]);
  });

  it.each([false, true])("invokes onClose for a mobile overlay (frameless=%s)", (frameless) => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onClose = vi.fn();
    render(viewerTree({ open: true, onClose, frameless, mobileOverlay: true }));

    fireEvent.click(screen.getByRole("button", { name: "Close file viewer" }));

    // Clicking the back arrow dismisses the mobile overlay. A failure here
    // means the back button was removed from the mobile path too (it should
    // only be gated out in frameless/desktop mode).
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("hides the back button in frameless (desktop rail) mode", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/"]}>
          <FileViewer frameless open conversationId="conv_1" path="file1.py" onClose={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // No back button in the embedded tabbed editor — the absence proves the
    // [aria-label="Close file viewer"] mode toggle is gone on desktop. A
    // failure here means the gating regressed and the button reappeared.
    expect(screen.queryByRole("button", { name: "Close file viewer" })).toBeNull();
  });
});

// The comments panel defaults closed on each mount; toggling it open renders
// the panel. (Cross-remount persistence was removed with the single Files tab.)
describe("FileViewer comments panel", () => {
  it("defaults closed and renders when the user opens it", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(viewerTree({ open: true }));

    expect(screen.queryByTestId("comments-panel")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });
});

// ── localStorage persistence (survive a page refresh) ───────────────────────
//
// The diff/layout/preview choices are global preferences persisted to
// localStorage so they survive a full page reload — modeled as an unmount +
// a brand-new mount with NO URL params (the state a refresh starts from).
// commentsOpen is deliberately not persisted.

describe("FileViewer view-preference persistence across refresh", () => {
  it("a fresh mount restores the diff + split layout chosen by a previous instance", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));

    // First instance: user turns diff on and switches to split. The viewer's
    // persist effect writes both to localStorage.
    const first = render(viewerTree({ open: true }));
    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
    fireEvent.click(screen.getByRole("button", { name: "Split view" }));

    // Simulate a page refresh: tear the tree down and mount a brand-new viewer
    // with no URL params. The only way it can come up in split-diff is by
    // reading the persisted preference.
    first.unmount();
    render(viewerTree({ open: true }));

    // The split diff actually renders: the diff viewer is present and the
    // toggle offers "Unified view" (its label is the *other* layout). If the
    // write or seed-read were broken, diff would be off and the viewer absent.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Unified view" })).toBeInTheDocument();
  });

  it("keeps the CodeMirror viewer's saved sticky scroll choice when it saves its own", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({ ...DEFAULT_FILE_VIEW_PREFERENCES, stickyScroll: false });
    render(viewerTree({ open: true }));
    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(readFileViewPreferences()).toMatchObject({ diffActive: true, stickyScroll: false });
  });

  it("?diff=1 forces diff on even when the persisted preference is diff-off", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));

    // First instance: turn diff on then back off so a diff-off preference is
    // written to storage.
    const first = render(viewerTree({ open: true }));
    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
    fireEvent.click(screen.getByRole("button", { name: "Exit diff view" }));
    first.unmount();

    // A shared link with ?diff=1 must still open in diff view, overriding the
    // persisted diff-off preference.
    render(viewerTree({ open: true, initialSearch: "diff=1" }));

    // The diff viewer is present — diffActive=true came from ?diff=1, not
    // storage (which holds false). If the URL override were dropped the viewer
    // would be absent.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
  });
});

describe("FileViewer agent preview request", () => {
  const viewModeOf = () => screen.getByTestId("code-viewer").getAttribute("data-view-mode");

  it("shows the preview for an explicit request despite the sticky mode and an active diff", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });

    // A plain open keeps the stored source preference...
    const plain = render(viewerTree({ open: true, path: "page.html" }));
    expect(viewModeOf()).toBe("source");
    plain.unmount();

    // ...while the agent's panel-open request (?preview=1 on the open path)
    // shows the rendered preview, and the first explicit mode choice ends it.
    render(viewerTree({ open: true, path: "page.html", initialSearch: "preview=1" }));
    expect(viewModeOf()).toBe("preview");
    fireEvent.click(screen.getByRole("button", { name: "View source" }));
    expect(viewModeOf()).toBe("source");
    cleanup();

    // The request also leaves diff mode: with the file changed and the diff
    // preference on, a plain open shows diff while the request shows preview.
    writeFileViewPreferences({
      diffActive: true,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [{ path: "page.html", name: "page.html", status: "modified", bytes: 10 }],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    try {
      const diffed = render(viewerTree({ open: true, path: "page.html" }));
      // The diff viewer is lazily mounted; wait for it instead of the code viewer.
      expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
      diffed.unmount();

      render(viewerTree({ open: true, path: "page.html", initialSearch: "preview=1" }));
      expect(viewModeOf()).toBe("preview");
    } finally {
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [
            {
              path: "file1.py",
              bytes: 10,
              modified_at: null,
              name: "file1.py",
              status: "modified",
            },
          ],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
    }
  });

  it("asks before an agent preview open discards unsaved rich-editor edits", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    let guard: FileNavigationGuard | undefined;
    const registerNavigationGuard = vi.fn((next: FileNavigationGuard) => {
      guard = next;
      return vi.fn();
    });
    function GuardedViewer() {
      const contextValue = useMemo(
        () => ({
          openFile: vi.fn(),
          registerNavigationGuard,
          openGithubTab: vi.fn(),
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: null,
          workspaceHome: null,
        }),
        [],
      );
      return (
        <FileViewerContext.Provider value={contextValue}>
          {viewerTree({ open: true, path: "notes.md" })}
        </FileViewerContext.Provider>
      );
    }
    render(<GuardedViewer />);
    const draft = screen.getByRole("textbox", { name: "Draft text" });
    fireEvent.change(draft, { target: { value: "Unsaved draft" } });

    const navigate = vi.fn();
    act(() => guard!("notes.md", { preview: true }, navigate));

    // The request would swap the dirty editor for the preview, so it must ask
    // first (like a citation line); cancelling keeps the draft and the editor.
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "editor");
    expect(draft).toHaveValue("Unsaved draft");
  });

  it("does not carry the request to the neighbour tab after the previewed tab closes", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });

    // The agent opens report.html in preview; consuming the request strips it
    // from the URL the tab close will operate on.
    const view = render(
      viewerTree({ open: true, path: "report.html", initialSearch: "file=report.html&preview=1" }),
    );
    expect(viewModeOf()).toBe("preview");
    expect(useFileContent).toHaveBeenLastCalledWith("conv_1", null, { visible: true });
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("preview");

    // Closing report.html activates its neighbour README: the stored Source
    // preference applies again, not the closed tab's request.
    view.rerender(viewerTree({ open: true, path: "README.md" }));
    expect(viewModeOf()).toBe("source");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("preview");

    // A later plain open of report.html (clicking its tab again) must not
    // re-apply the request — it named one open.
    view.rerender(viewerTree({ open: true, path: "report.html" }));
    expect(viewModeOf()).toBe("source");
    expect(useFileContent).toHaveBeenLastCalledWith("conv_1", "report.html", { visible: true });
  });

  it("a same-file line citation after an agent preview open lands on source", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    let guard: FileNavigationGuard | undefined;
    const registerNavigationGuard = vi.fn((next: FileNavigationGuard) => {
      guard = next;
      return vi.fn();
    });
    function GuardedViewer({ position }: { position?: { line: number } }) {
      const contextValue = useMemo(
        () => ({
          openFile: vi.fn(),
          registerNavigationGuard,
          openGithubTab: vi.fn(),
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: null,
          workspaceHome: null,
        }),
        [],
      );
      return (
        <FileViewerContext.Provider value={contextValue}>
          {viewerTree({ open: true, path: "notes.md", position, initialSearch: "preview=1" })}
        </FileViewerContext.Provider>
      );
    }
    const view = render(<GuardedViewer />);
    expect(viewModeOf()).toBe("preview");

    // openFile("notes.md", { line: 3 }) — the same file, no preview request.
    const navigate = vi.fn();
    act(() => guard!("notes.md", { line: 3 }, navigate));
    expect(navigate).toHaveBeenCalledTimes(1);
    view.rerender(<GuardedViewer position={{ line: 3 }} />);
    expect(viewModeOf()).toBe("source");
  });

  it("a later plain open of the same file returns to the stored mode", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "editor",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    let guard: FileNavigationGuard | undefined;
    const registerNavigationGuard = vi.fn((next: FileNavigationGuard) => {
      guard = next;
      return vi.fn();
    });
    function GuardedViewer() {
      const contextValue = useMemo(
        () => ({
          openFile: vi.fn(),
          registerNavigationGuard,
          openGithubTab: vi.fn(),
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: null,
          workspaceHome: null,
        }),
        [],
      );
      return (
        <FileViewerContext.Provider value={contextValue}>
          {viewerTree({ open: true, path: "notes.md", initialSearch: "preview=1" })}
        </FileViewerContext.Provider>
      );
    }
    render(<GuardedViewer />);
    expect(viewModeOf()).toBe("preview");

    // openFile("notes.md") with no options — the request named one open.
    const navigate = vi.fn();
    act(() => guard!("notes.md", undefined, navigate));
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(viewModeOf()).toBe("editor");
  });

  it("returns to the chosen mode when View source follows a request that displaced diff", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    writeFileViewPreferences({
      diffActive: true,
      diffLayout: "unified",
      previewableViewMode: "preview",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [{ path: "page.html", name: "page.html", status: "modified", bytes: 10 }],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    try {
      render(
        viewerTree({ open: true, path: "page.html", initialSearch: "file=page.html&preview=1" }),
      );
      expect(viewModeOf()).toBe("preview");

      // The request left diff mode; choosing a surface must land on it instead
      // of snapping back to the diff preference the request displaced.
      fireEvent.click(screen.getByRole("button", { name: "View source" }));
      expect(viewModeOf()).toBe("source");
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
    } finally {
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [
            {
              path: "file1.py",
              bytes: 10,
              modified_at: null,
              name: "file1.py",
              status: "modified",
            },
          ],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
    }
  });

  it("copies a comment link without the one-shot request after it is consumed", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    window.history.replaceState({}, "", "/?file=page.html&preview=1");
    try {
      render(
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
        >
          <BrowserRouter>
            <FileViewer open conversationId="conv_1" path="page.html" onClose={vi.fn()} />
          </BrowserRouter>
        </QueryClientProvider>,
      );
      expect(viewModeOf()).toBe("preview");
      fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
      fireEvent.click(screen.getByRole("button", { name: "copy comment link" }));

      // The copied URL is read from the live location; the consumed request
      // must be gone by then so the link doesn't force preview on reload.
      const copied = String(writeText.mock.calls[0]?.[0]);
      expect(copied).toContain("comment=c1");
      expect(copied).not.toContain("preview");
    } finally {
      cleanup();
      window.history.replaceState({}, "", "/");
    }
  });
});

// ── Markdown preview / edit / source modes ──────────────────────────────────
//
// HTML has always had a rendered "preview" pane; markdown had editor ↔ source.
// A read-only rendered preview was added for markdown as a third mode: markdown
// opens in the rich-text editor by default, with the preview and raw source one
// tap away in the "View mode" dropdown.

describe("FileViewer markdown preview/edit/source modes", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  const viewModeOf = () => screen.getByTestId("code-viewer").getAttribute("data-view-mode");

  // Markdown's three modes live behind a single "View mode" dropdown (the
  // toolbar was too full for three side-by-side buttons). Open it, then click
  // the wanted option. Radix menus open on pointerdown, not click.
  const openModeMenu = () =>
    fireEvent.pointerDown(screen.getByRole("button", { name: /^View mode/ }), { button: 0 });
  const selectMode = (mode: "Preview" | "Edit" | "Source") => {
    openModeMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: mode }));
  };

  it("opens a markdown file in the rich-text editor by default", () => {
    // notes.md is not a changed file, so no diff view competes — the default
    // previewable mode ("editor") must reach CodeViewer for markdown. Preview
    // and source are reachable from the toolbar dropdown, not the default.
    renderViewer({ open: true, path: "notes.md" });
    expect(viewModeOf()).toBe("editor");
  });

  it("offers Preview, Edit, and Source options in the view-mode menu", () => {
    renderViewer({ open: true, path: "notes.md" });
    openModeMenu();
    expect(screen.getByRole("menuitem", { name: "Preview" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Source" })).toBeInTheDocument();
  });

  it("switches markdown to the rich-text editor when Edit is chosen", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Edit");
    expect(viewModeOf()).toBe("editor");
  });

  it("switches markdown to raw source when Source is chosen", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Source");
    expect(viewModeOf()).toBe("source");
  });

  it("returns markdown to the preview from another mode", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Source");
    expect(viewModeOf()).toBe("source");
    selectMode("Preview");
    expect(viewModeOf()).toBe("preview");
  });

  it("does not offer the markdown view-mode menu for HTML files", () => {
    // HTML has no rich-text editor — only a single preview ↔ source toggle, not
    // the markdown tri-state picker. The "View mode" dropdown must not appear.
    renderViewer({ open: true, path: "page.html" });
    expect(screen.queryByRole("button", { name: /^View mode/ })).toBeNull();
  });

  it.each(["page.html", "results.csv", "export.tsv"])(
    "opens %s in preview and guards unsaved source edits when toggling back",
    (path) => {
      renderViewer({ open: true, path });
      expect(viewModeOf()).toBe("preview");
      // In preview, the single toggle switches to source (existing behavior).
      fireEvent.click(screen.getByRole("button", { name: "View source" }));
      expect(viewModeOf()).toBe("source");
      fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
      fireEvent.click(screen.getByRole("button", { name: "View preview" }));
      expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
      expect(viewModeOf()).toBe("source");
      fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
      expect(viewModeOf()).toBe("source");
      expect(screen.queryByText("Unsaved changes")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "View preview" }));
      expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
      expect(viewModeOf()).toBe("preview");
    },
  );

  // A chart, like a data table, can't show comment anchors once the chart feature is on.
  const withCharts = (tree: React.ReactElement) => (
    <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { vega_lite_charts: true } }}>
      {tree}
    </CapabilitiesProvider>
  );

  it("keeps unsaved chart source when an offline file reopens without its citation", () => {
    const path = "charts/sales.vl.json";
    vi.mocked(useFileContent).withImplementation(
      () =>
        ({
          data: { path, content: '{"data":{"values":[]},"mark":"bar"}', encoding: "utf-8" },
          isRefetchError: true,
          error: new Error("Runner offline"),
        }) as ReturnType<typeof useFileContent>,
      () => {
        const view = render(withCharts(viewerTree({ open: true, path, position: { line: 2 } })));
        expect(viewModeOf()).toBe("source");
        expect(screen.getByRole("status")).toHaveTextContent("Runner offline");
        fireEvent.click(screen.getByRole("button", { name: "make dirty" }));

        view.rerender(withCharts(viewerTree({ open: true, path })));
        expect(viewModeOf()).toBe("source");
        fireEvent.click(screen.getByRole("button", { name: "View preview" }));
        expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
        expect(viewModeOf()).toBe("source");
        fireEvent.click(screen.getByRole("button", { name: "View preview" }));
        fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
        expect(viewModeOf()).toBe("preview");
      },
    );
  });

  const commentPreviews = [
    {
      label: "CSV",
      path: "results.csv",
      other: "other.csv",
      wrap: (tree: React.ReactElement) => tree,
    },
    {
      label: "chart",
      path: "charts/sales.vl.json",
      other: "charts/other.vl.json",
      wrap: withCharts,
    },
  ];

  it.each(commentPreviews)(
    "opens a ?comment= link to a $label in source, then lets the toggle reach the preview",
    ({ path, wrap }) => {
      render(wrap(viewerTree({ open: true, path, initialSearch: "comment=c1" })));
      expect(viewModeOf()).toBe("source");
      fireEvent.click(screen.getByRole("button", { name: "View preview" }));
      expect(viewModeOf()).toBe("preview");
    },
  );

  it.each(commentPreviews)(
    "switches a $label opened on its preview to source when a comment is picked",
    ({ path, wrap }) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
      render(wrap(viewerTree({ open: true, path })));
      expect(viewModeOf()).toBe("preview");

      fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
      fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
      expect(viewModeOf()).toBe("source");
      // The toggle still returns to the preview.
      fireEvent.click(screen.getByRole("button", { name: "View preview" }));
      expect(viewModeOf()).toBe("preview");
    },
  );

  it.each(commentPreviews)(
    "ends a picked comment's pull toward source on a $label when another file opens",
    ({ path, other, wrap }) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
      const view = render(wrap(viewerTree({ open: true, path })));
      fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
      fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
      expect(viewModeOf()).toBe("source");

      view.rerender(wrap(viewerTree({ open: true, path: other })));
      view.rerender(wrap(viewerTree({ open: true, path })));
      expect(viewModeOf()).toBe("preview");
    },
  );

  it("keeps a Markdown comment link's pull toward its editor across a visit elsewhere", () => {
    // Only a data table's or chart's pull ends on leaving; Markdown keeps its deep-link bias.
    const view = renderViewer({ open: true, path: "notes.md", initialSearch: "comment=c1" });
    expect(viewModeOf()).toBe("editor");
    view.rerender(viewerTree({ open: true, path: "other.py", initialSearch: "comment=c1" }));
    view.rerender(viewerTree({ open: true, path: "notes.md", initialSearch: "comment=c1" }));
    expect(viewModeOf()).toBe("editor");
  });

  it("previews a Vega-Lite file as a chart with a source toggle only when charts are on", () => {
    const chartViewer = (enabled: boolean) => (
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { vega_lite_charts: enabled } }}
      >
        {viewerTree({ open: true, path: "charts/sales.vl.json" })}
      </CapabilitiesProvider>
    );
    const { rerender } = render(chartViewer(false));
    expect(viewModeOf()).toBe("source");
    expect(screen.queryByRole("button", { name: "View preview" })).toBeNull();

    rerender(chartViewer(true));
    expect(viewModeOf()).toBe("preview");
    fireEvent.click(screen.getByRole("button", { name: "View source" }));
    expect(viewModeOf()).toBe("source");
    fireEvent.click(screen.getByRole("button", { name: "View preview" }));
    expect(viewModeOf()).toBe("preview");
  });

  it("asks before the page unloads while the editor has unsaved edits, naming the file", () => {
    const { unmount } = renderViewer({ open: true, path: "docs/notes.md" });
    selectMode("Edit");
    expect(unloadBlocked()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    expect(unloadBlocked()).toBe(true);
    expect(pendingWorkItems()).toEqual([{ kind: "file", name: "notes.md" }]);
    unmount();
    expect(unloadBlocked()).toBe(false);
    expect(pendingWorkItems()).toEqual([]);
  });

  it("guards unsaved edits when leaving the markdown editor, switching only after Discard", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Edit");
    expect(viewModeOf()).toBe("editor");
    // Mark the editor dirty (the mock forwards onDirtyChange).
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    // Leaving the editor with unsaved edits must NOT switch immediately — it
    // pops the discard confirmation and stays in the editor.
    selectMode("Source");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(viewModeOf()).toBe("editor");
    // Confirming the discard performs the deferred switch.
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(viewModeOf()).toBe("source");
  });

  it("asks its host's leave question while the markdown editor has unsaved edits", async () => {
    let guard: (() => Promise<"leave" | "cancel">) | undefined;
    const unregister = vi.fn();
    const registerLeaveGuard = vi.fn((next: () => Promise<"leave" | "cancel">) => {
      guard = next;
      return unregister;
    });
    renderViewer({ open: true, path: "notes.md", registerLeaveGuard });
    selectMode("Edit");
    expect(registerLeaveGuard).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    expect(registerLeaveGuard).toHaveBeenCalledTimes(1);

    let answer!: Promise<"leave" | "cancel">;
    act(() => {
      answer = guard!();
    });
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    await expect(answer).resolves.toBe("cancel");
    act(() => {
      answer = guard!();
    });
    expect(unregister).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    await expect(answer).resolves.toBe("leave");
    // With the edits gone there's nothing to ask about.
    expect(unregister).toHaveBeenCalledTimes(1);
  });

  it("answers a waiting leave question when another replaces it or the viewer goes away", async () => {
    let guard: (() => Promise<"leave" | "cancel">) | undefined;
    const registerLeaveGuard = vi.fn((next: () => Promise<"leave" | "cancel">) => {
      guard = next;
      return () => undefined;
    });
    const view = renderViewer({ open: true, path: "notes.md", registerLeaveGuard });
    selectMode("Edit");
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));

    let first!: Promise<"leave" | "cancel">;
    let second!: Promise<"leave" | "cancel">;
    act(() => {
      first = guard!();
    });
    act(() => {
      second = guard!();
    });
    await expect(first).resolves.toBe("cancel");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();

    view.unmount();
    await expect(second).resolves.toBe("cancel");
  });

  it("switches out of a clean markdown editor immediately, with no discard dialog", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Edit");
    expect(viewModeOf()).toBe("editor");
    // No dirty signal — switching is immediate and raises no dialog.
    selectMode("Preview");
    expect(screen.queryByText("Unsaved changes")).toBeNull();
    expect(viewModeOf()).toBe("preview");
  });

  it("does not pop a discard dialog when re-selecting the active markdown mode while dirty", () => {
    renderViewer({ open: true, path: "notes.md" });
    selectMode("Edit");
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    // Choosing the mode you are already on is a no-op — it must not run the
    // dirty guard (which would otherwise confusingly offer to discard edits).
    selectMode("Edit");
    expect(screen.queryByText("Unsaved changes")).toBeNull();
    expect(viewModeOf()).toBe("editor");
  });

  it("reaches HTML source in a single click even when the shared preference is 'editor'", () => {
    // A user who picked the markdown rich-text editor leaves "editor" in the
    // shared preference. Opening an HTML file resolves that to preview (HTML has
    // no editor); the source toggle must reach source on the FIRST click, not
    // no-op because the raw stored value isn't "preview".
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "editor",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    renderViewer({ open: true, path: "page.html" });
    expect(viewModeOf()).toBe("preview");
    fireEvent.click(screen.getByRole("button", { name: "View source" }));
    expect(viewModeOf()).toBe("source");
  });

  it("falls back to preview (not editor) for HTML when the shared preference is 'editor'", () => {
    // HTML has no rich-text editor, so a carried-over "editor" preference must
    // resolve to the rendered preview and never offer an Edit toggle.
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "editor",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    renderViewer({ open: true, path: "page.html" });
    expect(viewModeOf()).toBe("preview");
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("restores the chosen markdown mode across a remount (persistence)", () => {
    // Mirror the diff/layout refresh test for the tri-state previewable mode:
    // pick Source, tear the tree down, remount with no URL params, and confirm
    // the seed-on-mount read restores Source rather than the preview default.
    const first = render(viewerTree({ open: true, path: "notes.md" }));
    selectMode("Source");
    expect(viewModeOf()).toBe("source");
    first.unmount();
    render(viewerTree({ open: true, path: "notes.md" }));
    expect(viewModeOf()).toBe("source");
  });

  it.each(["preview", "source"] as const)(
    "forces the editor on a ?comment= deep link even when the preference is %s",
    (pref) => {
      // Following a comment link must land on the rich-text editor so the
      // comment's anchor highlight is visible — that's the whole point of the
      // link. This holds regardless of the user's sticky preference: Preview
      // can't render the highlight at all, and even Source is overridden so the
      // deep link is consistent. Seed a non-editor preference so the bias (not
      // the default) is what's under test.
      writeFileViewPreferences({
        diffActive: false,
        diffLayout: "unified",
        previewableViewMode: pref,
        hideWhitespace: false,
        wrapLines: false,
        stickyScroll: true,
      });
      useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
      renderViewer({ open: true, path: "notes.md", initialSearch: "comment=c1" });
      expect(viewModeOf()).toBe("editor");
      // Once the user explicitly picks a mode, the deep-link bias is dropped.
      selectMode("Preview");
      expect(viewModeOf()).toBe("preview");
    },
  );

  it("keeps a dirty deep-linked editor when the discard dialog is cancelled", () => {
    // The bias must only drop when the switch actually proceeds: cancelling the
    // discard prompt has to leave the editor (and its unsaved edits) intact, not
    // fall through to preview. Seed Preview so the bias (not the default) is
    // what puts us in the editor.
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "preview",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    renderViewer({ open: true, path: "notes.md", initialSearch: "comment=c1" });
    expect(viewModeOf()).toBe("editor");
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    selectMode("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(viewModeOf()).toBe("editor");
  });
});

// ── Split/unified toggle width gating ───────────────────────────────────────
//
// Side-by-side ("split") is only usable once the diff area clears Monaco's
// 900px breakpoint; below that the toggle is hidden so users aren't offered a
// no-op control. file1.py is a changed file, so diff is available.

describe("FileViewer split-toggle width gating", () => {
  it("shows the split/unified toggle when the diff area is at least 900px wide", async () => {
    installContentWidth(1000);
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    // Seed diff-active via localStorage (as if the user turned it on previously).
    render(viewerTree({ open: true, initialSearch: "diff=1" }));

    // Diff is showing and the measured width (1000) clears the 900px threshold,
    // so the layout toggle is offered.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Split view" })).toBeInTheDocument();
  });

  it("hides the split/unified toggle when the diff area is narrower than 900px", async () => {
    installContentWidth(600);
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    render(viewerTree({ open: true, initialSearch: "diff=1" }));

    // Diff is still shown — only the layout toggle is gated. At 600px (< 900)
    // split would be forced inline by Monaco, so the toggle is suppressed.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Split view" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Unified view" })).toBeNull();
  });
});

// ── View settings "⋯" menu ──────────────────────────────────────────────────
//
// Find, Download, Wrap lines and the diff-only whitespace toggle share one
// overflow menu. Toggles keep it open; Radix menus open on pointerdown.

describe("FileViewer view-settings menu", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  const openSettingsMenu = () =>
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });

  it("offers Find, Download and Wrap lines but no whitespace toggle in a code file", () => {
    render(viewerTree({ open: true }));
    openSettingsMenu();
    expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Download file" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Wrap lines" })).toBeInTheDocument();
    // Hiding whitespace changes only means something in the diff view.
    expect(screen.queryByRole("menuitem", { name: "Hide whitespace changes" })).toBeNull();
  });

  describe("Open in GitHub", () => {
    const pushed = "c".repeat(40);
    const pushTarget = {
      remoteName: "origin",
      branch: "feature",
      host: "github.com",
      owner: "acme",
      repo: "app",
      trackingSha: pushed,
    };
    const repositoryContext = (
      overrides: Partial<ResolveRepositoryContextResponse> = {},
    ): ResolveRepositoryContextResponse => ({
      problem: RepositoryContextProblem.UNSPECIFIED,
      branch: "feature",
      headSha: pushed,
      push: pushTarget,
      pushUnresolved: PushUnresolved.UNSPECIFIED,
      upstreamRef: "refs/remotes/origin/feature",
      remotes: [{ name: "origin", host: "github.com", owner: "acme", repo: "app" }],
      unsupportedRemoteCount: 0,
      truncatedRemotes: false,
      workspacePrefix: "web/",
      ...overrides,
    });
    const answering = (response: ResolveRepositoryContextResponse) => {
      const resolve = vi.fn(() => Promise.resolve(response));
      setWorkspaceSidebarSourceForTests({
        ...DEFAULT_WORKSPACE_SIDEBAR_SOURCE,
        resolveRepositoryContext: resolve,
      });
      return resolve;
    };

    afterEach(() => setWorkspaceSidebarSourceForTests(null));

    it("links the file at its pushed commit, below the workspace's place in the repository", async () => {
      answering(repositoryContext());
      const fileUrl = `https://github.com/acme/app/blob/${pushed}/web/file1.py`;
      // An embedding pane that withholds popups: the row must still navigate.
      vi.spyOn(window, "open").mockReturnValue(null);
      const followed: HTMLAnchorElement[] = [];
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
        this: HTMLAnchorElement,
      ) {
        followed.push(this);
      });
      render(viewerTree({ open: true }));
      openSettingsMenu();
      const item = await screen.findByRole("menuitem", { name: "Open in GitHub" });
      expect(item).toHaveAttribute("href", fileUrl);
      fireEvent.click(item);
      expect(followed.map((link) => [link.href, link.target])).toEqual([[fileUrl, "_self"]]);
    });

    it("shows the item disabled, with why, while the branch isn't pushed", async () => {
      answering(repositoryContext({ push: { ...pushTarget, trackingSha: "" } }));
      render(viewerTree({ open: true }));
      openSettingsMenu();
      const item = await screen.findByRole("menuitem", { name: "Open in GitHub" });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription("Push this branch to open the file in GitHub.");
      expect(item).not.toHaveAttribute("href");
    });

    it("reads the context again when the menu reopens, so a push made meanwhile links", async () => {
      let current = repositoryContext({ push: { ...pushTarget, trackingSha: "" } });
      const resolve = vi.fn(() => Promise.resolve(current));
      setWorkspaceSidebarSourceForTests({
        ...DEFAULT_WORKSPACE_SIDEBAR_SOURCE,
        resolveRepositoryContext: resolve,
      });
      render(viewerTree({ open: true }));
      openSettingsMenu();
      expect(await screen.findByRole("menuitem", { name: "Open in GitHub" })).toHaveAttribute(
        "aria-disabled",
        "true",
      );
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

      // The agent pushes while the viewer stays mounted and the page keeps focus.
      current = repositoryContext();
      const reads = resolve.mock.calls.length;
      openSettingsMenu();
      expect(resolve.mock.calls.length).toBeGreaterThan(reads);
      await waitFor(() =>
        expect(screen.getByRole("menuitem", { name: "Open in GitHub" })).toHaveAttribute(
          "href",
          `https://github.com/acme/app/blob/${pushed}/web/file1.py`,
        ),
      );
    });

    it("leaves the item out of a workspace that isn't a repository", async () => {
      answering(
        repositoryContext({
          problem: RepositoryContextProblem.NOT_A_REPOSITORY,
          push: undefined,
          remotes: [],
          workspacePrefix: undefined,
        }),
      );
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(viewerTree({ open: true, queryClient }));
      await waitFor(() =>
        expect(queryClient.getQueryState(repositoryContextKey("conv_1"))?.status).toBe("success"),
      );
      // Let the viewer render the settled answer before checking what it left out.
      await act(
        () =>
          new Promise<void>((resolve) => {
            setTimeout(resolve, 0);
          }),
      );
      openSettingsMenu();
      expect(screen.getByRole("menuitem", { name: "Download file" })).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: /Open in GitHub/ })).toBeNull();
    });
  });

  it("toggling Wrap lines in a code file flips the code viewer's wrapLines prop", () => {
    render(viewerTree({ open: true }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-wrap-lines", "false");
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-wrap-lines", "true");
    // The toggle keeps the menu open, so it can be flipped straight back.
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-wrap-lines", "false");
  });

  it("shares the wrap choice between the code view and the diff view", async () => {
    const first = render(viewerTree({ open: true }));
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-wrap-lines", "true");

    first.unmount();
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-wrap-lines", "true");
  });

  it.each(["notes.md", "photo.png"])(
    "omits Wrap lines for %s, which does not open in Monaco",
    (path) => {
      render(viewerTree({ open: true, path }));
      openSettingsMenu();
      expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Wrap lines" })).toBeNull();
    },
  );

  it("shows deleted files in diff without changing the global preference or fetching missing content", async () => {
    const changed = vi.mocked(useWorkspaceChangedFiles);
    const original = changed.getMockImplementation();
    const entry = { path: "file1.py", name: "file1.py", bytes: 0, modified_at: null };
    changed.mockReturnValue({
      data: {
        available: true,
        data: [
          { ...entry, status: "modified" },
          { ...entry, path: "deleted.py", name: "deleted.py", status: "deleted" },
        ],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    try {
      const { rerender } = render(viewerTree({ open: true }));
      expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
      rerender(viewerTree({ open: true, path: "deleted.py" }));
      expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
      expect(useFileContent).toHaveBeenLastCalledWith("conv_1", null, { visible: true });
      expect(screen.queryByRole("button", { name: /Exit diff view|Show diff/ })).toBeNull();
      expect(readFileViewPreferences().diffActive).toBe(false);
      openSettingsMenu();
      expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
      expect(screen.getByRole("menuitem", { name: "Wrap lines" })).toBeInTheDocument();
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      rerender(viewerTree({ open: true }));
      expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
      expect(readFileViewPreferences().diffActive).toBe(false);
    } finally {
      changed.mockImplementation(original!);
    }
  });

  it("offers the file manager reveal for a file on this machine", async () => {
    const revealFile = vi.fn(() => Promise.resolve(true));
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      revealFile,
      getHostIdentity: () => Promise.resolve({ cliInstalled: true, hostId: "this-mac" }),
    });
    const context = localDesktopContext();
    render(
      <FileViewerContext.Provider value={context}>
        {viewerTree({ open: true })}
      </FileViewerContext.Provider>,
    );
    await act(() => Promise.resolve());
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Show in / }));
    expect(revealFile).toHaveBeenCalledWith("this-mac", "/repo/file1.py");
  });

  it("opens the selected file directly beside Copy link", async () => {
    const openEditor = vi.fn();
    vi.stubGlobal("open", openEditor);
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      getHostIdentity: () => Promise.resolve({ cliInstalled: true, hostId: "this-mac" }),
    });
    const context = localDesktopContext();
    render(
      <FileViewerContext.Provider value={context}>
        {viewerTree({ open: true })}
      </FileViewerContext.Provider>,
    );
    const openIn = await screen.findByRole("button", { name: "Open in VS Code" });
    const copy = screen.getByRole("button", { name: "Copy link to file" });
    expect(copy.compareDocumentPosition(openIn) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(openIn);
    expect(openEditor).toHaveBeenCalledWith(
      "vscode://file/repo/file1.py",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("adds the wrap-lines and whitespace toggles in diff view", async () => {
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    openSettingsMenu();
    expect(screen.getByRole("menuitem", { name: "Wrap lines" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Hide whitespace changes" })).toBeInTheDocument();
  });

  it("toggling Wrap lines flips the diff viewer's wrapLines prop", async () => {
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    const diff = await screen.findByTestId("diff-viewer");
    expect(diff).toHaveAttribute("data-wrap-lines", "false");
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    // The prop flips without re-opening — the toggle drives the diff editor.
    expect(screen.getByTestId("diff-viewer")).toHaveAttribute("data-wrap-lines", "true");
  });

  it("toggling Hide whitespace flips the diff viewer's hideWhitespace prop", async () => {
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    const diff = await screen.findByTestId("diff-viewer");
    expect(diff).toHaveAttribute("data-hide-whitespace", "false");
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide whitespace changes" }));
    expect(screen.getByTestId("diff-viewer")).toHaveAttribute("data-hide-whitespace", "true");
  });

  it("persists the wrap-lines choice across a refresh", async () => {
    const first = render(viewerTree({ open: true, initialSearch: "diff=1" }));
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    openSettingsMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    expect(screen.getByTestId("diff-viewer")).toHaveAttribute("data-wrap-lines", "true");

    // A fresh mount (refresh) can only come up wrapped by reading the persisted
    // preference — ?diff=1 restores diff view, wrap comes from localStorage.
    first.unmount();
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-wrap-lines", "true");
  });
});

// ── Collapsed toolbar overflow "⋯" menu ─────────────────────────────────────
//
// When the header is too narrow for the inline action buttons, they all fold
// into one "⋯" ("More actions") overflow menu. The settings menu's items
// (Find, Download, and the diff-only wrap/whitespace toggles) are already
// independent, so they flatten straight into this overflow rather than nesting
// a second "⋯" submenu inside it. The mutually-exclusive view-mode picker still
// collapses to a submenu (its "one selected choice" semantics need it).

describe("FileViewer collapsed-toolbar overflow menu", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    installCollapsedToolbar();
  });

  const openOverflowMenu = () =>
    fireEvent.pointerDown(screen.getByRole("button", { name: "More actions" }), { button: 0 });

  it("collapses the inline actions into a single '⋯' overflow menu", () => {
    render(viewerTree({ open: true }));
    // The inline buttons are gone; only the single overflow trigger remains.
    expect(screen.getByRole("button", { name: "More actions" })).toBeInTheDocument();
  });

  it("flattens the settings items into the overflow menu (no '⋯'-in-'⋯' submenu)", () => {
    render(viewerTree({ open: true }));
    openOverflowMenu();
    // The settings items appear as flat rows in the overflow menu…
    expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Download file" })).toBeInTheDocument();
    // …and there is no nested "View settings" submenu trigger wrapping them.
    expect(screen.queryByRole("menuitem", { name: "View settings" })).toBeNull();
  });

  it("flattens the diff-only wrap/whitespace toggles too, and they still work", async () => {
    render(viewerTree({ open: true, initialSearch: "diff=1" }));
    const diff = await screen.findByTestId("diff-viewer");
    expect(diff).toHaveAttribute("data-wrap-lines", "false");
    openOverflowMenu();
    // Diff toggles are flat rows here, not behind a "View settings" submenu.
    expect(screen.queryByRole("menuitem", { name: "View settings" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Wrap lines" }));
    expect(screen.getByTestId("diff-viewer")).toHaveAttribute("data-wrap-lines", "true");
  });

  it("keeps the mutually-exclusive view-mode picker as a submenu", () => {
    render(viewerTree({ open: true, path: "notes.md" }));
    openOverflowMenu();
    // Markdown's Preview/Edit/Source picker still nests (a submenu trigger),
    // since it carries a single highlighted "selected choice".
    expect(screen.getByRole("menuitem", { name: "View mode" })).toBeInTheDocument();
    // Its choices are not surfaced at the top level of the overflow menu.
    expect(screen.queryByRole("menuitem", { name: "Preview" })).toBeNull();
  });
});

describe("FileViewer keyboard shortcut — Alt+← / Alt+→", () => {
  const multipleFiles = [
    { path: "a.py", bytes: 1, modified_at: 100, name: "a.py", status: "modified" as const },
    { path: "b.py", bytes: 1, modified_at: 200, name: "b.py", status: "modified" as const },
    { path: "c.py", bytes: 1, modified_at: 300, name: "c.py", status: "modified" as const },
  ];

  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: { available: true, data: multipleFiles },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
  });

  afterEach(() => {
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [
          { path: "file1.py", bytes: 10, modified_at: null, name: "file1.py", status: "modified" },
        ],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
  });

  it("navigates to the previous file on Alt+← when focus is not in a text field", () => {
    // alpha sort: [a.py, b.py, c.py]. Viewing b.py → prevPath=a.py.
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    // Event fired on body — not in any text field.
    // Failure: onNavigateTo was not called (shortcut was incorrectly suppressed).
    fireEvent.keyDown(document.body, { key: "ArrowLeft", altKey: true });

    expect(onNavigateTo).toHaveBeenCalledWith("a.py");
  });

  it("navigates to the next file on Alt+→ when focus is not in a text field", () => {
    // alpha sort: [a.py, b.py, c.py]. Viewing b.py → nextPath=c.py.
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    fireEvent.keyDown(document.body, { key: "ArrowRight", altKey: true });

    expect(onNavigateTo).toHaveBeenCalledWith("c.py");
  });

  it("does not navigate on Alt+← when the event target is a textarea (chat box)", () => {
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    // Simulate option+← typed while the chat textarea has focus.
    // Failure: onNavigateTo is called — word-navigation was stolen.
    const textarea = document.createElement("textarea");
    document.body.appendChild(textarea);
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "ArrowLeft", altKey: true });

    expect(onNavigateTo).not.toHaveBeenCalled();

    document.body.removeChild(textarea);
  });

  it("does not navigate on Alt+→ when the event target is a textarea (chat box)", () => {
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    const textarea = document.createElement("textarea");
    document.body.appendChild(textarea);
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "ArrowRight", altKey: true });

    expect(onNavigateTo).not.toHaveBeenCalled();

    document.body.removeChild(textarea);
  });

  it("does not navigate on Alt+← when the event target is an input element", () => {
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();
    fireEvent.keyDown(input, { key: "ArrowLeft", altKey: true });

    expect(onNavigateTo).not.toHaveBeenCalled();

    document.body.removeChild(input);
  });

  it("does not navigate on Alt+→ when the event target is an input element", () => {
    const onNavigateTo = vi.fn();
    renderViewer({ open: true, path: "b.py", sort: "alpha", onNavigateTo });

    // Simulate option+→ typed while a search input or other text field has focus.
    // Failure: onNavigateTo is called — word-navigation was stolen.
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();
    fireEvent.keyDown(input, { key: "ArrowRight", altKey: true });

    expect(onNavigateTo).not.toHaveBeenCalled();

    document.body.removeChild(input);
  });
});

describe("FileViewer Cmd+F opens find on Monaco surfaces", () => {
  // The Monaco-backed surfaces (code source/editor and the diff view) open
  // find via the shared `searchOpen` toggle rather than Monaco's own Cmd+F
  // keybinding — the keybinding needs editor focus and doesn't fire inside the
  // managed same-root embed, so cmd+f silently did nothing there. These assert
  // that a Cmd/Ctrl+F flips the toggle FileViewer hands each surface.
  let platform: string;

  beforeEach(() => {
    platform = "MacIntel";
    vi.spyOn(navigator, "platform", "get").mockImplementation(() => platform);
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  const searchOpenOf = (testId: string) =>
    screen.getByTestId(testId).getAttribute("data-search-open");

  it("opens find on the code (source) surface with Cmd+F", () => {
    renderViewer({ open: true, path: "file1.py" });
    expect(searchOpenOf("code-viewer")).toBe("false");
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
  });

  it("opens find on the code surface with Ctrl+F (Windows/Linux)", () => {
    platform = "Linux x86_64";
    renderViewer({ open: true, path: "file1.py" });
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
  });

  it("does not intercept Ctrl+F on macOS", () => {
    renderViewer({ open: true, path: "file1.py" });
    const event = new KeyboardEvent("keydown", {
      key: "f",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(searchOpenOf("code-viewer")).toBe("false");
  });

  it("opens find in the diff view with Cmd+F", async () => {
    renderViewer({ open: true, path: "file1.py", initialSearch: "diff=1" });
    // Diff view renders MonacoDiffViewer, not CodeViewer.
    expect(await screen.findByTestId("diff-viewer")).toBeInTheDocument();
    expect(searchOpenOf("diff-viewer")).toBe("false");
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("diff-viewer")).toBe("true");
  });

  it("does not intercept Cmd+Shift+F (leaves other chords alone)", () => {
    renderViewer({ open: true, path: "file1.py" });
    fireEvent.keyDown(window, { key: "f", metaKey: true, shiftKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");
  });

  it("leaves the markdown editor surface to CodeViewer's own find handler", () => {
    // Markdown defaults to the rich-text editor — a non-Monaco surface whose
    // Cmd+F is owned by CodeViewer, so FileViewer's handler must stay inert
    // (the mocked CodeViewer never flips searchOpen on its own).
    renderViewer({ open: true, path: "notes.md" });
    expect(screen.getByTestId("code-viewer").getAttribute("data-view-mode")).toBe("editor");
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");
  });

  it("sets data-find-owner while active and clears it when clicking outside into chat", () => {
    renderViewer({ open: true, path: "file1.py" });
    const viewer = screen.getByTestId("file-viewer");
    expect(viewer).toHaveAttribute("data-find-owner");

    const chatEl = document.createElement("div");
    document.body.appendChild(chatEl);
    try {
      fireEvent.mouseDown(chatEl);
      expect(viewer).not.toHaveAttribute("data-find-owner");

      fireEvent.mouseDown(viewer);
      expect(viewer).toHaveAttribute("data-find-owner");
    } finally {
      chatEl.remove();
    }
  });

  const insideButton = () =>
    within(screen.getByTestId("file-viewer")).getByRole("button", { name: "make dirty" });

  it("opens find when the last interaction was inside the file viewer", () => {
    renderViewer({ open: true, path: "file1.py" });
    fireEvent.mouseDown(insideButton());
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
  });

  it("does NOT open file find when focus moves to the chat composer (outside the viewer)", () => {
    renderViewer({ open: true, path: "file1.py" });
    // The viewer stays mounted beside the chat; focusing the composer must leave
    // Cmd+F to the browser's find-in-page, not the file's find.
    const composer = document.createElement("textarea");
    document.body.appendChild(composer);
    composer.focus();
    fireEvent.keyDown(composer, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");
    document.body.removeChild(composer);
  });

  it("does NOT open file find after the user clicks a non-focusable chat area", () => {
    renderViewer({ open: true, path: "file1.py" });
    // Clicking a non-focusable region of the chat page drops focus to <body>,
    // but the click marks the chat as the active surface — the exact case that
    // used to still open the file's find.
    const chatArea = document.createElement("div");
    document.body.appendChild(chatArea);
    fireEvent.mouseDown(chatArea);
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");
    document.body.removeChild(chatArea);
  });

  it("re-claims Cmd+F after the user clicks back into the viewer", () => {
    renderViewer({ open: true, path: "file1.py" });
    const chatArea = document.createElement("div");
    document.body.appendChild(chatArea);
    fireEvent.mouseDown(chatArea); // leave the viewer
    fireEvent.mouseDown(insideButton()); // click back into the viewer
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
    document.body.removeChild(chatArea);
  });

  it.each(["pic.png", "widget.stl", "blob.bin"])(
    "does NOT claim Cmd+F on non-searchable binary viewers (%s)",
    (path) => {
      // Images, 3D models, and opaque binary files render CodeViewer's own
      // viewers / "preview not available" notice — there is no find widget, so
      // Cmd+F must fall through to the browser's find-in-page.
      renderViewer({ open: true, path });
      fireEvent.keyDown(window, { key: "f", metaKey: true });
      expect(searchOpenOf("code-viewer")).toBe("false");
    },
  );

  it("claims Cmd+F (macOS) and Ctrl+F (Linux) on PDF files while active, and yields when clicking into chat", () => {
    renderViewer({ open: true, path: "docs/report.pdf" });
    expect(searchOpenOf("code-viewer")).toBe("false");

    // Ctrl+F on macOS must not open PDF find.
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");

    // Cmd+Shift+F and Cmd+P must not open PDF find.
    fireEvent.keyDown(window, { key: "f", metaKey: true, shiftKey: true });
    fireEvent.keyDown(window, { key: "p", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("false");

    // Cmd+F opens PDF find when the viewer is active.
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");

    // Clicking outside into chat clears data-find-owner and yields Cmd+F.
    const chatArea = document.createElement("div");
    document.body.appendChild(chatArea);
    try {
      const viewer = screen.getByTestId("file-viewer");
      expect(viewer).toHaveAttribute("data-find-owner");
      // Focus landing on an enclosing shell ancestor after clicking the viewer
      // must NOT strip data-find-owner.
      fireEvent.mouseDown(viewer);
      fireEvent.focusIn(viewer.parentElement!);
      expect(viewer).toHaveAttribute("data-find-owner");

      fireEvent.mouseDown(chatArea);
      expect(viewer).not.toHaveAttribute("data-find-owner");
    } finally {
      chatArea.remove();
    }
  });

  it("opens PDF find on Linux with Ctrl+F", () => {
    platform = "Linux x86_64";
    renderViewer({ open: true, path: "docs/report.pdf" });
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
  });

  it("lets the focused annotation field use a rebound Ctrl+F before PDF Find", () => {
    platform = "Win32";
    writeShortcutPreference("stackComment", { common: [{ code: "KeyF", modifiers: ["control"] }] });
    const input = document.createElement("textarea");
    input.setAttribute("data-annotation-shortcut-input", "");
    try {
      renderViewer({ open: true, path: "docs/report.pdf" });
      screen.getByTestId("file-viewer").append(input);
      input.focus();
      const handled = vi.fn();
      input.addEventListener("keydown", handled);
      fireEvent.keyDown(input, { key: "f", code: "KeyF", ctrlKey: true });
      expect(handled).toHaveBeenCalledOnce();
      expect(searchOpenOf("code-viewer")).toBe("false");

      fireEvent.keyDown(window, { key: "f", code: "KeyF", ctrlKey: true });
      expect(searchOpenOf("code-viewer")).toBe("true");
    } finally {
      input.remove();
      resetShortcutPreference("stackComment");
    }
  });

  it("does NOT claim Cmd+F, set data-find-owner, or offer Find in file on a deleted PDF file", () => {
    vi.mocked(useWorkspaceChangedFiles).withImplementation(
      () =>
        ({
          data: {
            available: true,
            data: [
              {
                path: "docs/deleted.pdf",
                bytes: 0,
                modified_at: null,
                name: "deleted.pdf",
                status: "deleted",
              },
            ],
          },
        }) as ReturnType<typeof useWorkspaceChangedFiles>,
      () => {
        renderViewer({ open: true, path: "docs/deleted.pdf" });
        expect(screen.getByTestId("file-viewer")).not.toHaveAttribute("data-find-owner");
        fireEvent.keyDown(window, { key: "f", metaKey: true });
        expect(screen.queryByTestId("code-viewer")).toBeNull();
        expect(screen.getByText("This file has been deleted.")).toBeInTheDocument();
      },
    );
  });

  it("re-seeds the active surface when the viewer reopens the same path", () => {
    const { rerender } = renderViewer({ open: true, path: "file1.py" });
    // User clicks into the chat → the viewer is no longer the active surface.
    const chatArea = document.createElement("div");
    document.body.appendChild(chatArea);
    fireEvent.mouseDown(chatArea);
    // Close, then reopen the SAME path (no path change to re-seed on).
    rerender(viewerTree({ open: false, path: "file1.py" }));
    rerender(viewerTree({ open: true, path: "file1.py" }));
    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(searchOpenOf("code-viewer")).toBe("true");
    document.body.removeChild(chatArea);
  });
});

describe("FileViewer Escape closes the active tab", () => {
  // Escape closes the open file tab via onCloseTab, but only when the press
  // wasn't already consumed (in-file search or an overlay) and focus isn't in
  // a text field — so dismissing a dialog or hitting Escape while typing never
  // collapses the tab out from under the user.
  function renderWithCloseTab(onCloseTab: () => void) {
    useCommentsMock.mockReturnValue(makeCommentsQuery(undefined));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/"]}>
          <FileViewer
            open
            conversationId="conv_1"
            path="file1.py"
            onClose={vi.fn()}
            onCloseTab={onCloseTab}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("closes the tab on Escape when nothing else handled the key", () => {
    const onCloseTab = vi.fn();
    renderWithCloseTab(onCloseTab);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCloseTab).toHaveBeenCalledTimes(1);
  });

  it("ignores Escape while focus is in a text field", () => {
    const onCloseTab = vi.fn();
    renderWithCloseTab(onCloseTab);
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onCloseTab).not.toHaveBeenCalled();
    document.body.removeChild(input);
  });

  it("ignores Escape already consumed by an overlay (defaultPrevented)", () => {
    const onCloseTab = vi.fn();
    renderWithCloseTab(onCloseTab);
    // A Radix dialog dismisses on Escape in the capture phase and calls
    // preventDefault; mirror that here so the tab-close guard bails.
    const swallow = (e: KeyboardEvent) => {
      if (e.key === "Escape") e.preventDefault();
    };
    window.addEventListener("keydown", swallow, { capture: true });
    fireEvent.keyDown(window, { key: "Escape" });
    window.removeEventListener("keydown", swallow, { capture: true });
    expect(onCloseTab).not.toHaveBeenCalled();
  });
});

describe("FileViewer Escape exits full screen", () => {
  it("exits full screen and keeps the tab open", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onCloseTab = vi.fn();
    const onExitFullScreen = vi.fn();
    render(viewerTree({ open: true, frameless: true, onCloseTab, onExitFullScreen }));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onExitFullScreen).toHaveBeenCalledTimes(1);
    expect(onCloseTab).not.toHaveBeenCalled();
  });

  it("keeps unsaved edits without a prompt, and a later Escape still guards them", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onCloseTab = vi.fn();
    const onExitFullScreen = vi.fn();
    const props = { open: true, frameless: true, path: "file1.md", onCloseTab };
    const { rerender } = render(viewerTree({ ...props, onExitFullScreen }));
    const draft = screen.getByRole("textbox", { name: "Draft text" });
    fireEvent.change(draft, { target: { value: "Unsaved draft" } });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onExitFullScreen).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Unsaved changes")).toBeNull();

    rerender(viewerTree(props));
    expect(draft).toHaveValue("Unsaved draft");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(onCloseTab).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(onCloseTab).toHaveBeenCalledTimes(1);
  });

  it("keeps Escape after a click outside the viewer, since full screen hides the chat", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onExitFullScreen = vi.fn();
    render(
      <>
        {viewerTree({
          open: true,
          frameless: true,
          syncUrl: false,
          onCloseTab: vi.fn(),
          onExitFullScreen,
        })}
        <button type="button">Exit full screen</button>
      </>,
    );
    fireEvent.mouseDown(screen.getByRole("button", { name: "Exit full screen" }));
    // Page-wide Escape handlers, such as declining an approval, yield to the viewer.
    expect(screen.getByTestId("file-viewer")).toHaveAttribute("data-escape-owner");
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(onExitFullScreen).toHaveBeenCalledTimes(1);
  });

  it("ignores Escape while focus is in a text field", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    const onExitFullScreen = vi.fn();
    render(
      <>
        {viewerTree({ open: true, frameless: true, onCloseTab: vi.fn(), onExitFullScreen })}
        <input aria-label="Notes" />
      </>,
    );
    const input = screen.getByRole("textbox", { name: "Notes" });
    input.focus();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onExitFullScreen).not.toHaveBeenCalled();
  });
});

describe("FileViewer video files", () => {
  it("skips capped content and diff reads and suppresses diff controls", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [
          {
            path: "demo.webm",
            name: "demo.webm",
            bytes: 100,
            modified_at: null,
            status: "created",
          },
        ],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    renderViewer({ open: true, path: "demo.webm" });
    expect(useFileContent).toHaveBeenCalledWith("conv_1", null, { visible: true });
    expect(useFileDiff).toHaveBeenCalledWith("conv_1", null, { requested: false });
    expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
  });
});

describe("FileViewer content refresh", () => {
  afterEach(() => vi.mocked(useFileContent).mockReset());

  it.each([
    { name: "open in the active viewport", open: true, visible: true },
    { name: "closed", open: false, visible: false },
    { name: "in a hidden rail", open: true, mediaActive: false, visible: false },
    { name: "in the inactive viewport", open: true, viewport: "mobile" as const, visible: false },
  ])("refreshes only while on screen: $name", ({ open, mediaActive, viewport, visible }) => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open, mediaActive, viewport, path: "notes.md" });
    expect(useFileContent).toHaveBeenLastCalledWith("conv_1", "notes.md", { visible });
  });

  it("says when a refresh failed and the shown content may be stale", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useFileContent).mockReturnValue({
      data: { content: "last loaded", path: "notes.md", encoding: "utf-8" },
      isRefetchError: true,
      error: new Error("404 Not Found"),
    } as ReturnType<typeof useFileContent>);
    const { rerender } = renderViewer({ open: true, path: "notes.md" });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn't refresh this file (404 Not Found). Showing the last loaded version.",
    );

    // A later successful refresh clears the notice.
    vi.mocked(useFileContent).mockReturnValue({
      data: { content: "back", path: "notes.md", encoding: "utf-8" },
    } as ReturnType<typeof useFileContent>);
    rerender(viewerTree({ open: true, path: "notes.md" }));
    expect(screen.queryByText(/Couldn't refresh this file/)).toBeNull();
  });
});

describe("FileViewer 3D model files", () => {
  // Models render through CodeViewer's <ModelViewer> like images: they always
  // resolve to the source surface and have no diff representation, so the diff
  // toggle must be suppressed even when the model is a changed file (Monaco
  // would otherwise render the base64 payload as garbage).
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });

  const viewModeOf = () => screen.getByTestId("code-viewer").getAttribute("data-view-mode");

  it("resolves a model file to the source surface", () => {
    renderViewer({ open: true, path: "widget.stl" });
    expect(viewModeOf()).toBe("source");
  });

  it.each(["sales.xlsx", "events.parquet"])(
    "opens %s on its table, with no source toggle, even from a line link",
    (path) => {
      renderViewer({ open: true, path, position: { line: 3 } });
      expect(viewModeOf()).toBe("preview");
      expect(screen.queryByRole("button", { name: "View source" })).toBeNull();
      expect(screen.queryByRole("button", { name: "View preview" })).toBeNull();
    },
  );

  it.each(["sales.xlsx", "events.parquet"])(
    "opens a changed %s on its table even when the link asks for the diff",
    (path) => {
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [{ path, bytes: 10, modified_at: null, name: path, status: "modified" }],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
      renderViewer({ open: true, path, initialSearch: "diff=1" });
      expect(viewModeOf()).toBe("preview");
      expect(screen.queryByTestId("diff-viewer")).toBeNull();
      expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
    },
  );

  it("suppresses the diff toggle for a model file even when it is a changed file", () => {
    // Report the model as a changed file — an ordinary changed file would get a
    // "Show diff" button; a model must not.
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [
          {
            path: "widget.stl",
            bytes: 10,
            modified_at: null,
            name: "widget.stl",
            status: "modified",
          },
        ],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    renderViewer({ open: true, path: "widget.stl" });
    expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
  });

  it("does not offer the markdown/html view-mode controls for a model file", () => {
    renderViewer({ open: true, path: "mesh.obj" });
    expect(screen.queryByRole("button", { name: /^View mode/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "View source" })).toBeNull();
  });
});

describe("FileViewer raw binary preview routing", () => {
  afterEach(() => {
    vi.mocked(useFileContent).mockReset();
    vi.mocked(useBinaryFilePreview).mockReset();
    vi.mocked(useFileContent).mockImplementation(
      () => ({ data: { content: "", path: "file1.py" } }) as ReturnType<typeof useFileContent>,
    );
    vi.mocked(useBinaryFilePreview).mockImplementation(
      () => ({ data: undefined }) as ReturnType<typeof useBinaryFilePreview>,
    );
  });

  it.each([
    "assets/photo.png",
    "assets/photo.jpe",
    "docs/report.pdf",
    "cad/part.stl",
    "docs/report.docx",
    "sheets/budget.xlsx",
    "slides/deck.pptx",
  ])("skips JSON useFileContent and fetches raw bytes via useBinaryFilePreview for %s", (path) => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path });
    expect(useFileContent).toHaveBeenLastCalledWith("conv_1", null, { visible: true });
    expect(useBinaryFilePreview).toHaveBeenLastCalledWith("conv_1", path, { visible: true });
  });

  it.each(["docs/report.docx", "sheets/budget.xlsx", "slides/deck.pptx"])(
    "opens Office file %s in preview mode without source or diff controls",
    (path) => {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [{ path, bytes: 100, modified_at: null, name: path, status: "modified" }],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
      renderViewer({ open: true, path, initialSearch: "diff=1" });
      expect(screen.getByTestId("code-viewer").getAttribute("data-view-mode")).toBe("preview");
      expect(screen.queryByRole("button", { name: "Show diff" })).toBeNull();
      expect(screen.queryByRole("button", { name: "View source" })).toBeNull();
    },
  );

  it("keeps Download file available in the settings menu for raw binary previews", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useFileContent).mockReturnValue({
      data: undefined,
    } as ReturnType<typeof useFileContent>);
    vi.mocked(useBinaryFilePreview).mockReturnValue({
      data: undefined,
      isLoadingError: true,
      error: new Error("File is too large to preview (64 MiB limit)."),
    } as ReturnType<typeof useBinaryFilePreview>);
    renderViewer({ open: true, path: "docs/huge.pdf" });
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Download file" })).toBeInTheDocument();
  });

  it("applies a ?comment= deep link on a PDF once binaryQuery resolves", async () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.05 }], "Quoted PDF text");
    const pdfComment: Comment = {
      ...makeComment("c_pdf_link"),
      path: "docs/report.pdf",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
      body: "Check figure 1",
    };
    useCommentsMock.mockReturnValue(makeCommentsQuery([pdfComment]));
    vi.mocked(useFileContent).mockReturnValue({
      data: undefined,
    } as ReturnType<typeof useFileContent>);
    vi.mocked(useBinaryFilePreview).mockReturnValue({
      data: {
        blob: new Blob(["%PDF-1.4"], { type: "application/pdf" }),
        contentType: "application/pdf",
        bytes: 8,
        fingerprint: "8:application/pdf:1:2",
        pollable: false,
      },
    } as ReturnType<typeof useBinaryFilePreview>);

    renderViewer({ open: true, path: "docs/report.pdf", initialSearch: "comment=c_pdf_link" });

    await waitFor(() => expect(screen.getByTestId("comments-panel")).toBeInTheDocument());
    expect(screen.getByTestId("comments-panel")).toHaveAttribute(
      "data-active-comment-id",
      "c_pdf_link",
    );
  });

  it("shows the stale-refresh banner when a binary preview refresh fails", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    vi.mocked(useBinaryFilePreview).mockReturnValue({
      data: {
        blob: new Blob([new Uint8Array([1, 2])], { type: "image/png" }),
        contentType: "image/png",
        bytes: 2,
        fingerprint: "2:image/png:1:2",
        pollable: false,
      },
      isRefetchError: true,
      error: new Error("503 Service Unavailable"),
    } as ReturnType<typeof useBinaryFilePreview>);

    renderViewer({ open: true, path: "assets/photo.png" });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn't refresh this file (503 Service Unavailable). Showing the last loaded version.",
    );
  });
});

describe("file position navigation", () => {
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });
  it("comment selection supersedes a citation, while a later citation is a fresh request", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    const position = { line: 100 };
    const { rerender } = renderViewer({ open: true, path: "file1.py", position });
    fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(isFilePositionPending(position)).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "comment c1" }));
    expect(isFilePositionPending(position)).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    const next = { line: 100 };
    rerender(viewerTree({ open: true, path: "file1.py", position: next }));
    expect(isFilePositionPending(next)).toBe(true);
  });

  it("a linked comment supersedes a citation supplied alongside it", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    const position = { line: 100 };
    renderViewer({ open: true, path: "file1.py", position, initialSearch: "comment=c1" });
    expect(screen.getByTestId("comments-panel")).toHaveAttribute("data-active-comment-id", "c1");
    expect(isFilePositionPending(position)).toBe(false);
  });
  it("never passes the previous file's citation into the next file's first render", () => {
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    const { rerender } = renderViewer({ open: true, path: "file1.md", position: { line: 12 } });
    codeViewerRenders.mockClear();
    rerender(viewerTree({ open: true, path: "file2.md" }));
    expect(codeViewerRenders).toHaveBeenCalled();
    for (const [props] of codeViewerRenders.mock.calls) {
      expect(props).toMatchObject({ path: "file2.md", position: undefined });
    }
  });

  it("requests source from the first render of a different HTML file's line citation", () => {
    const { rerender } = renderViewer({ open: true, path: "other.txt" });
    vi.mocked(useFileContent).mockClear();
    codeViewerRenders.mockClear();
    rerender(viewerTree({ open: true, path: "report.html", position: { line: 12 } }));
    expect(useFileContent).toHaveBeenCalled();
    for (const [, requestedPath] of vi.mocked(useFileContent).mock.calls) {
      expect(requestedPath).toBe("report.html");
    }
    const modes = codeViewerRenders.mock.calls
      .map(([props]) => props)
      .filter((props) => props.path === "report.html")
      .map((props) => props.viewMode);
    expect(new Set(modes)).toEqual(new Set(["source"]));
  });

  it("keeps a manually selected preview when the viewer remounts with the old citation", () => {
    const props = { open: true, path: "file1.md", position: { line: 12 } };
    const { unmount } = renderViewer(props);
    fireEvent.pointerDown(screen.getByRole("button", { name: /^View mode/ }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: /Preview/ }));
    unmount();
    renderViewer(props);
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "preview");
  });

  it("opens source instead of a preferred Markdown preview and allows switching back", () => {
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "preview",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    renderViewer({ open: true, path: "file1.md", position: { line: 12 } });
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "source");
    fireEvent.pointerDown(screen.getByRole("button", { name: /^View mode/ }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: /Preview/ }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "preview");
  });

  it.each(["file1.py", "file1.md"])(
    "keeps diff mode for repeated citations to %s",
    async (path) => {
      vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
        data: {
          available: true,
          data: [{ path, name: path, bytes: 10, modified_at: null, status: "modified" }],
        },
      } as ReturnType<typeof useWorkspaceChangedFiles>);
      const { rerender } = renderViewer({
        open: true,
        path,
        position: { line: 12 },
        initialSearch: "diff=1",
      });
      expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-line", "12");
      expect(screen.queryByTestId("code-viewer")).toBeNull();
      expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");
      rerender(viewerTree({ open: true, path, position: { line: 30 } }));
      expect(await screen.findByTestId("diff-viewer")).toHaveAttribute("data-line", "30");
      expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1");
    },
  );

  it("keeps normal view when a cited file has a diff available", () => {
    vi.mocked(useWorkspaceChangedFiles).mockReturnValue({
      data: {
        available: true,
        data: [
          { path: "file1.py", name: "file1.py", bytes: 10, modified_at: null, status: "modified" },
        ],
      },
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    renderViewer({ open: true, path: "file1.py", position: { line: 12 } });
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "source");
    expect(screen.queryByTestId("diff-viewer")).toBeNull();
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("diff=1");
  });

  it("confirms external navigation before applying it, and does not confirm twice", () => {
    let guard: FileNavigationGuard | undefined;
    const unregister = vi.fn();
    const registerNavigationGuard = vi.fn((next: FileNavigationGuard) => {
      guard = next;
      return unregister;
    });
    function GuardedViewer({ mediaActive = true }: { mediaActive?: boolean }) {
      const contextValue = useMemo(
        () => ({
          openFile: vi.fn(),
          registerNavigationGuard,
          openGithubTab: vi.fn(),
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: null,
          workspaceHome: null,
        }),
        [],
      );
      return (
        <FileViewerContext.Provider value={contextValue}>
          {viewerTree({ open: true, mediaActive, path: "file1.md" })}
        </FileViewerContext.Provider>
      );
    }
    const { rerender, unmount } = render(<GuardedViewer />);
    const draft = screen.getByRole("textbox", { name: "Draft text" });
    fireEvent.change(draft, { target: { value: "Unsaved draft" } });
    // Opening the Files drawer hides the rail but must keep its dirty guard registered.
    rerender(<GuardedViewer mediaActive={false} />);
    expect(unregister).not.toHaveBeenCalled();
    const navigate = vi.fn();
    act(() => guard!("file2.md", { line: 12 }, navigate));
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(navigate).not.toHaveBeenCalled();
    expect(draft).toHaveValue("Unsaved draft");

    // Viewer-owned navigation may already have a guard when it reaches AppShell.
    act(() => guard!("file2.md", { line: 12 }, () => guard!("file2.md", { line: 12 }, navigate)));
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Unsaved changes")).toBeNull();
    unmount();
    expect(unregister).toHaveBeenCalled();
  });

  it("asks before a closing tab or a session exit drops unsaved edits", () => {
    let guard: FileNavigationGuard | undefined;
    const registerNavigationGuard = vi.fn((next: FileNavigationGuard) => {
      guard = next;
      return () => {};
    });
    function GuardedViewer() {
      const contextValue = useMemo(
        () => ({
          openFile: vi.fn(),
          registerNavigationGuard,
          openGithubTab: vi.fn(),
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: null,
          workspaceHome: null,
        }),
        [],
      );
      return (
        <FileViewerContext.Provider value={contextValue}>
          {viewerTree({ open: true, path: "file1.md" })}
        </FileViewerContext.Provider>
      );
    }
    render(<GuardedViewer />);
    const close = vi.fn();
    // A clean editor lets the tab close straight away.
    act(() => guard!(null, undefined, close));
    expect(close).toHaveBeenCalledTimes(1);

    const draft = screen.getByRole("textbox", { name: "Draft text" });
    fireEvent.change(draft, { target: { value: "Unsaved draft" } });
    act(() => guard!(null, undefined, close));
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(close).toHaveBeenCalledTimes(1);
    expect(draft).toHaveValue("Unsaved draft");

    act(() => guard!(null, undefined, close));
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(close).toHaveBeenCalledTimes(2);
  });

  it.each([false, true])(
    "keeps unsaved Markdown edits when a line navigation is cancelled (diff preference=%s)",
    (diffActive) => {
      writeFileViewPreferences({
        diffActive,
        diffLayout: "unified",
        previewableViewMode: "editor",
        hideWhitespace: false,
        wrapLines: false,
        stickyScroll: true,
      });
      const { rerender, unmount } = renderViewer({ open: true, path: "file1.md" });
      const request = { line: 12 };
      const draft = screen.getByRole("textbox", { name: "Draft text" });
      fireEvent.change(draft, { target: { value: "Unsaved Markdown draft" } });
      rerender(viewerTree({ open: true, path: "file1.md", position: request }));
      expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "editor");
      expect(screen.getByRole("textbox", { name: "Draft text" })).toBe(draft);
      expect(draft).toHaveValue("Unsaved Markdown draft");
      unmount();
      renderViewer({ open: true, path: "file1.md", position: request });
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "editor");
    },
  );
});

describe("FileViewer comments follow the preview frame", () => {
  it("queries and posts comments under the page the frame reports", async () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "file1.py" });

    // No frame yet: comments belong to the opened file.
    expect(useCommentsMock).toHaveBeenCalledWith("conv_1", "file1.py");
    expect(useCommentsMock).toHaveBeenCalledWith("conv_1");

    // In-frame navigation reports the linked page; comments follow it.
    fireEvent.click(screen.getByRole("button", { name: "report frame" }));
    await waitFor(() =>
      expect(useCommentsMock).toHaveBeenCalledWith("conv_1", "linked/page2.html"),
    );

    fireEvent.click(screen.getByRole("button", { name: "select text" }));
    fireEvent.click(screen.getByRole("button", { name: "add comment" }));

    expect(addCommentMutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        path: "linked/page2.html",
        start_index: 0,
        end_index: 4,
        body: "body text",
      }),
    );
  });

  it("withholds comment queries and ignores add comment on server shared folder paths", async () => {
    useCommentsMock.mockClear();
    addCommentMutateAsync.mockClear();
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
    renderViewer({ open: true, path: "server:sf_shared/guide.md" });

    expect(useCommentsMock).toHaveBeenCalledWith(undefined, "server:sf_shared/guide.md");
    fireEvent.click(screen.getByRole("button", { name: "select text" }));
    fireEvent.click(screen.getByRole("button", { name: "add comment" }));
    await act(async () => {});
    expect(addCommentMutateAsync).not.toHaveBeenCalled();
  });
});

describe("large Markdown file routing", () => {
  const large = "a".repeat(MAX_RICH_MARKDOWN_BYTES + 1);
  const setContent = (content: string | undefined) => {
    vi.mocked(useFileContent).mockReturnValue({
      data: content === undefined ? undefined : { content, encoding: "utf-8" },
    } as ReturnType<typeof useFileContent>);
  };
  beforeEach(() => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  });
  afterEach(() => setContent(""));

  const viewModeOf = () => screen.getByTestId("code-viewer").getAttribute("data-view-mode");
  const seedPreference = (mode: "editor" | "preview" | "source") =>
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: mode,
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
  const selectMode = (mode: "Preview" | "Edit") => {
    fireEvent.pointerDown(screen.getByRole("button", { name: /^View mode/ }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: mode }));
  };

  it.each([
    { preference: "editor", opensIn: "preview" },
    { preference: "preview", opensIn: "preview" },
    { preference: "source", opensIn: "source" },
  ] as const)(
    "opens in $opensIn for a $preference preference without changing it",
    ({ preference, opensIn }) => {
      seedPreference(preference);
      setContent(large);
      const view = render(viewerTree({ open: true, path: "large.md" }));
      expect(viewModeOf()).toBe(opensIn);
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-markdown-source", "true");
      setContent("# Small");
      view.rerender(viewerTree({ open: true, path: "small.md" }));
      expect(viewModeOf()).toBe(preference);
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-markdown-source", "false");
    },
  );

  it("offers only Preview and an Edit that opens source", () => {
    setContent(large);
    render(viewerTree({ open: true, path: "large.md" }));
    fireEvent.pointerDown(screen.getByRole("button", { name: /^View mode/ }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Preview" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Source" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(viewModeOf()).toBe("source");
    fireEvent.mouseDown(screen.getByTestId("code-viewer"));
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Linux");
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-search-open", "true");
  });

  it("keeps Edit for this visit only, then reopens in Preview", () => {
    seedPreference("editor");
    setContent(large);
    const view = render(viewerTree({ open: true, path: "large.md" }));
    selectMode("Edit");
    expect(viewModeOf()).toBe("source");
    setContent("# Small");
    view.rerender(viewerTree({ open: true, path: "small.md" }));
    expect(viewModeOf()).toBe("editor");
    setContent(large);
    view.rerender(viewerTree({ open: true, path: "large.md" }));
    expect(viewModeOf()).toBe("preview");
  });

  it("guards unsaved source edits when returning to Preview", () => {
    setContent(large);
    render(viewerTree({ open: true, path: "large.md" }));
    selectMode("Edit");
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    selectMode("Preview");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(viewModeOf()).toBe("source");
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(viewModeOf()).toBe("preview");
  });

  it.each([
    { name: "beyond the preview limit", content: "a".repeat(MAX_PREVIEW_MARKDOWN_BYTES + 1) },
    { name: "truncated", content: large, truncated: true },
  ])("opens $name Markdown straight in source with no mode picker", (c) => {
    seedPreference("preview");
    vi.mocked(useFileContent).mockReturnValue({
      data: { content: c.content, encoding: "utf-8", truncated: c.truncated },
    } as ReturnType<typeof useFileContent>);
    render(viewerTree({ open: true, path: "huge.md" }));
    expect(viewModeOf()).toBe("source");
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-markdown-source", "true");
    expect(screen.queryByRole("button", { name: /^View mode/ })).not.toBeInTheDocument();
  });

  it("keeps a citation's source editor when the citation clears, guarding unsaved edits", () => {
    seedPreference("editor");
    setContent(large);
    const view = render(viewerTree({ open: true, path: "large.md", position: { line: 1 } }));
    expect(viewModeOf()).toBe("source");
    fireEvent.click(screen.getByRole("button", { name: "make dirty" }));
    view.rerender(viewerTree({ open: true, path: "large.md" }));
    expect(viewModeOf()).toBe("source");
    selectMode("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(viewModeOf()).toBe("source");
    selectMode("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(viewModeOf()).toBe("preview");
  });

  it("opens a comment deep link in source, where its anchor is shown", () => {
    useCommentsMock.mockReturnValue(makeCommentsQuery([makeComment("c1")]));
    setContent(large);
    render(viewerTree({ open: true, path: "large.md", initialSearch: "comment=c1" }));
    expect(viewModeOf()).toBe("source");
  });

  it.each([
    { size: "large", content: large, monaco: true },
    { size: "small", content: "# Small", monaco: false },
  ])("offers Wrap lines in $size Markdown source only when it opens in Monaco", (c) => {
    writeFileViewPreferences({
      diffActive: false,
      diffLayout: "unified",
      previewableViewMode: "source",
      hideWhitespace: false,
      wrapLines: false,
      stickyScroll: true,
    });
    setContent(c.content);
    render(viewerTree({ open: true, path: `${c.size}.md` }));
    expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "source");
    fireEvent.pointerDown(screen.getByRole("button", { name: "View settings" }), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
    expect(!!screen.queryByRole("menuitem", { name: "Wrap lines" })).toBe(c.monaco);
  });

  it.each([true, false])(
    "keeps the initial editor across size-changing saves (large=%s)",
    (initiallyLarge) => {
      setContent(undefined);
      const props = { open: true, path: "changing.md" };
      const view = render(viewerTree(props));
      setContent(initiallyLarge ? large : "# Small");
      view.rerender(viewerTree(props));
      setContent(initiallyLarge ? "# Small" : large);
      view.rerender(viewerTree(props));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute(
        "data-markdown-source",
        String(initiallyLarge),
      );
    },
  );
});

it("keeps grid file viewers independent of shared URL parameters and copies a session link", () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  useCommentsMock.mockReturnValue(makeCommentsQuery([]));
  renderViewer({ open: true, syncUrl: false, initialSearch: "diff=1&comment=other-cell" });
  expect(screen.queryByTestId("diff-viewer")).toBeNull();
  expect(screen.getByTestId("url-params")).toHaveTextContent("diff=1&comment=other-cell");
  fireEvent.click(screen.getByRole("button", { name: "Copy link to file" }));
  const copied = new URL(writeText.mock.calls[0][0]);
  expect(copied.pathname).toBe("/c/conv_1");
  expect(copied.searchParams.get("file")).toBe("file1.py");
  expect(copied.searchParams.has("comment")).toBe(false);
});

describe("FileViewer large text fast first screen", () => {
  it("defers useFileContent, opens source editor on demand, resets on A->B->A, and latches open editors against reconnect", async () => {
    const fileContentMod = await import("@/hooks/useFileContent");
    const useLargeTextPreviewMock = vi.mocked(fileContentMod.useLargeTextPreview);
    const useFileContentMockLocal = vi.mocked(fileContentMod.useFileContent);
    const largeProbeResult = {
      data: {
        kind: "large-text" as const,
        source: {
          url: "/v1/sessions/conv_1/resources/environments/default/filesystem/logs/big.log?download=true&wake=false",
          totalBytes: 50 * 1024 * 1024,
          initialText: "line 1\nline 2\n",
          initialEndsWithNewline: true,
          nextByteOffset: 14,
          etag: '"etag-50m"',
        },
      },
      isLoading: false,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof fileContentMod.useLargeTextPreview>;
    useLargeTextPreviewMock.mockReturnValue(largeProbeResult);

    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      useFileContentMockLocal.mockClear();
      const view = renderViewer({ open: true, path: "logs/big.log" });

      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "true");
      // While the large-text fast view is active, useFileContent is gated off (path = null).
      expect(useFileContentMockLocal).toHaveBeenLastCalledWith("conv_1", null, expect.any(Object));

      // Clicking Open in editor opts out of the fast view and activates useFileContent.
      fireEvent.click(screen.getByRole("button", { name: "open in editor" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "false");
      expect(useFileContentMockLocal).toHaveBeenLastCalledWith(
        "conv_1",
        "logs/big.log",
        expect.any(Object),
      );

      // Navigating away (A -> B) and back (B -> A) resets the per-visit opt-out.
      view.rerender(viewerTree({ open: true, path: "other.log" }));
      view.rerender(viewerTree({ open: true, path: "logs/big.log" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "true");

      // Clicking Edit on a large CSV steers directly to source mode rather than table preview.
      view.rerender(viewerTree({ open: true, path: "data/huge.csv" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "true");
      fireEvent.click(screen.getByRole("button", { name: "open in editor" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "false");
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-view-mode", "source");
    } finally {
      useLargeTextPreviewMock.mockReturnValue({
        data: { kind: "fallback" },
        isLoading: false,
      } as unknown as ReturnType<typeof fileContentMod.useLargeTextPreview>);
    }
  });

  it("latches an already-opened editor so a runner reconnect probe cannot unmount it", async () => {
    const fileContentMod = await import("@/hooks/useFileContent");
    const useLargeTextPreviewMock = vi.mocked(fileContentMod.useLargeTextPreview);
    const useFileContentMockLocal = vi.mocked(fileContentMod.useFileContent);

    // Runner initially offline: probe disabled -> fallback/regular editor opens.
    useLargeTextPreviewMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof fileContentMod.useLargeTextPreview>);
    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      const view = renderViewer({ open: true, path: "logs/offline.log" });
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "false");

      // Runner reconnects and probe would return large-text: editor must stay mounted.
      useLargeTextPreviewMock.mockReturnValue({
        data: {
          kind: "large-text",
          source: {
            url: "/v1/sessions/conv_1/resources/environments/default/filesystem/logs/offline.log?download=true&wake=false",
            totalBytes: 5 * 1024 * 1024,
            initialText: "line 1\n",
            initialEndsWithNewline: true,
            nextByteOffset: 7,
            etag: '"etag-5m"',
          },
        },
        isLoading: false,
        refetch: vi.fn(),
      } as unknown as ReturnType<typeof fileContentMod.useLargeTextPreview>);
      view.rerender(viewerTree({ open: true, path: "logs/offline.log" }));
      expect(screen.getByTestId("code-viewer")).toHaveAttribute("data-large-text", "false");
      expect(useFileContentMockLocal).toHaveBeenLastCalledWith(
        "conv_1",
        "logs/offline.log",
        expect.any(Object),
      );
    } finally {
      useLargeTextPreviewMock.mockReturnValue({
        data: { kind: "fallback" },
        isLoading: false,
      } as unknown as ReturnType<typeof fileContentMod.useLargeTextPreview>);
    }
  });

  it("shows a Retry button on the retained-content refresh error banner when a file returns 404", async () => {
    const fileContentMod = await import("@/hooks/useFileContent");
    const useFileContentMockLocal = vi.mocked(fileContentMod.useFileContent);
    const refetch = vi.fn();
    const goneError = Object.assign(new Error("File not found (404)"), { status: 404 });
    useFileContentMockLocal.mockReturnValue({
      data: { content: "previous content", path: "file1.py" },
      isLoading: false,
      isRefetchError: true,
      error: goneError,
      refetch,
    } as unknown as ReturnType<typeof fileContentMod.useFileContent>);
    try {
      useCommentsMock.mockReturnValue(makeCommentsQuery([]));
      renderViewer({ open: true, path: "file1.py" });
      const banner = screen.getByRole("status");
      expect(banner).toHaveTextContent(/Showing the last loaded version/i);
      fireEvent.click(within(banner).getByRole("button", { name: "Retry" }));
      expect(refetch).toHaveBeenCalledTimes(1);
    } finally {
      useFileContentMockLocal.mockReturnValue({
        data: { content: "", path: "file1.py" },
      } as unknown as ReturnType<typeof fileContentMod.useFileContent>);
    }
  });
});
