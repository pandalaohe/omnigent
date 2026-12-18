// A file in a workspace Files tab: text in the CodeMirror editor, which saves as it goes,
// and Markdown (rich preview and edit), images, PDFs, 3D models and binaries in the app's viewer.

import { AlertTriangleIcon, FileDiffIcon } from "lucide-react";
import {
  type ComponentProps,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { isVegaLitePath } from "@/components/charts/vegaLiteSpec";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { type Comment, useComments } from "@/hooks/useComments";
import { useComparisonFileDiff } from "@/hooks/useComparisonFileDiff";
import { isFileGoneError, useFileContent, useLargeTextPreview } from "@/hooks/useFileContent";
import { isVideoFile } from "@/lib/video";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useStickyScroll } from "@/lib/fileViewPreferences";
import { fileContentText } from "@/lib/workspaceSidebarSource";
import { isFileComment } from "@/lib/localReviewComments";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { isServerFolderPath } from "@/lib/serverFolderPaths";
import { cn } from "@/lib/utils";
import { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";
import { classifyAndRemapComments } from "@/shell/commentAnchoring";
import {
  type ActiveSelection,
  type SaveStatus,
  detectLang,
  isBinaryPath,
  isImageFile,
  isModelFile,
  isOfficeFile,
  isPdfFile,
} from "@/shell/codeViewerHelpers";
import { isSpreadsheetPath } from "@/shell/dataTable";
import { LargeTextViewer } from "@/shell/LargeTextViewer";
import { workspaceFolderName } from "@/shell/breadcrumbPaths";
import { FileBreadcrumbs } from "@/shell/FileBreadcrumbs";
import { FileViewer } from "@/shell/FileViewer";
import { type FilePosition, useWorkspacePaths } from "@/shell/FileViewerContext";
import { SaveStatusChip } from "@/shell/SaveStatusChip";
import { useMarkdownCommentRemap } from "@/shell/useMarkdownCommentRemap";

import { WORKSPACE_SIDEBAR_LAYOUT, WORKSPACE_TOOLBAR_CLASS } from "../WorkspaceSidebarLayout";
import { FileActionsMenu } from "./FileActionsMenu";

export const SHOW_CHANGES_LABEL = "Show changes";

/** Asks the user about unsaved edits before the tab moves on: leave, or keep editing. */
export type FilesPageLeaveGuard = () => Promise<"leave" | "cancel">;

export interface FilesPageViewerProps {
  conversationId: string;
  path: string;
  /** A cited line to reveal; a new object reveals it again. */
  position?: FilePosition;
  /** The tab is selected and the sidebar is open, so the file stays current. */
  active: boolean;
  /** Shown last in the toolbar, over the tree it toggles. */
  toolbarTrailing?: ReactNode;
  onClose: () => void;
  /** Shows the file's changes, in the Changes review. */
  onShowChanges?: () => void;
  /** Opens a file picked from the path's breadcrumbs; without it they only show the path. */
  onOpenFile?: (path: string) => void;
  /** Registers the question the tab asks before it leaves unsaved edits; returns the unregister. */
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
  /** The session's permission level, which limits the app's viewer as it does elsewhere. */
  permissionLevel?: number | null;
  /** A comment whose thread a link opens; the app's viewer shows it, since the editor has no threads. */
  commentId?: string;
  /** Opens a saved comment's thread, from a click on its mark in the text editor. */
  onOpenComment?: (commentId: string) => void;
}

/** Whether the app's own viewer shows `path` rather than the text editor. */
export function showsInFileViewer(path: string, contentType: string | null | undefined): boolean {
  return (
    detectLang(path) === "markdown" ||
    isImageFile(path, contentType) ||
    isPdfFile(path, contentType) ||
    isModelFile(path, contentType) ||
    isOfficeFile(path, contentType) ||
    isBinaryPath(path)
  );
}

export function FilesPageViewer({
  conversationId,
  path,
  position,
  active,
  toolbarTrailing,
  onClose,
  onShowChanges,
  onOpenFile,
  registerLeaveGuard,
  permissionLevel,
  commentId,
  onOpenComment,
}: FilesPageViewerProps) {
  const { root: workspaceRoot } = useWorkspacePaths();
  // The path as breadcrumbs, each folder listing the files beside it.
  const breadcrumbs = (
    <TooltipProvider>
      <FileBreadcrumbs
        conversationId={conversationId}
        path={path}
        workspaceName={workspaceFolderName(workspaceRoot)}
        onOpenFile={onOpenFile}
        canBrowseOutside={isOwnerLevel(permissionLevel ?? null)}
      />
    </TooltipProvider>
  );
  const isOffice = isOfficeFile(path);
  const [largeTextVisit, setLargeTextVisit] = useState({ conversationId, path });
  const [editorLatchedFor, setEditorLatchedFor] = useState<{
    conversationId: string;
    path: string;
  } | null>(null);
  const [largeSearchOpen, setLargeSearchOpen] = useState(false);
  const [largeWrapLines, setLargeWrapLines] = useState(false);
  if (largeTextVisit.conversationId !== conversationId || largeTextVisit.path !== path) {
    setLargeTextVisit({ conversationId, path });
    if (editorLatchedFor !== null) setEditorLatchedFor(null);
    if (largeSearchOpen) setLargeSearchOpen(false);
  }
  const editorLatched =
    editorLatchedFor?.conversationId === conversationId && editorLatchedFor.path === path;
  const canProbeLargeText =
    commentId === undefined &&
    position === undefined &&
    !editorLatched &&
    !showsInFileViewer(path, null) &&
    !isVideoFile(path) &&
    !isSpreadsheetPath(path);
  const largeTextProbe = useLargeTextPreview(conversationId, canProbeLargeText ? path : null, {
    visible: active,
  });
  const largeTextSource =
    canProbeLargeText && largeTextProbe.data?.kind === "large-text"
      ? largeTextProbe.data.source
      : undefined;
  const largeBinaryActive = canProbeLargeText && largeTextProbe.data?.kind === "large-binary";
  const largeTextLoading = canProbeLargeText && largeTextProbe.isLoading && !largeTextSource;
  const file = useFileContent(
    conversationId,
    isOffice || largeTextLoading || largeTextSource !== undefined || largeBinaryActive
      ? null
      : path,
    { visible: active },
  );
  useEffect(() => {
    if (!editorLatched && !largeTextSource && !largeBinaryActive && file.data !== undefined) {
      setEditorLatchedFor({ conversationId, path });
    }
  }, [conversationId, editorLatched, file.data, largeBinaryActive, largeTextSource, path]);
  const contentType = file.data?.content_type;
  const chartsEnabled = isFeatureEnabled(useServerInfo(), "vega_lite_charts");
  // Markdown, media, Office documents, charts and binaries show in the app's viewer, which then draws the toolbar row.
  const rich =
    isOffice ||
    (file.data != null &&
      (commentId !== undefined ||
        showsInFileViewer(path, contentType) ||
        (chartsEnabled && isVegaLitePath(path))));
  const viewerProps: AppViewerProps = {
    linkedCommentId: commentId,
    conversationId,
    path,
    position,
    open: active,
    frameless: true,
    besideSidebar: true,
    toolbarTrailing,
    onShowChanges,
    onClose,
    registerLeaveGuard,
    permissionLevel,
    pathHeader: breadcrumbs,
  };
  const text = !isOffice && file.data && !rich ? fileContentText(file.data) : null;
  const [searchOpen, setSearchOpen] = useState(false);
  // Each Find in file bumps it, so a repeat refocuses a find bar that is already open.
  const [searchFocusNonce, setSearchFocusNonce] = useState(0);
  const [saveStatus, setSaveStatus] = useState<SaveStatus>("idle");
  // Office docs and rich files (or binary bytes) use the app viewer, which draws its own toolbar row.
  // Another linked comment opens its thread afresh.
  if (isOffice || (file.data && text === null)) {
    return <ComparisonFileViewer key={commentId} {...viewerProps} />;
  }
  // A failed refresh keeps the last content, so an open editor and its edits stay.
  if (!largeTextLoading && !largeTextSource && !largeBinaryActive && file.isError && !file.data) {
    return (
      <UnreadableFile
        viewer={viewerProps}
        message={file.error.message}
        breadcrumbs={breadcrumbs}
        toggle={toolbarTrailing}
        onRetry={() => void file.refetch?.()}
      />
    );
  }
  const isServerFile = isServerFolderPath(path);
  return (
    <FilesPage
      breadcrumbs={breadcrumbs}
      toggle={toolbarTrailing}
      trailing={
        <>
          {text !== null && !isServerFile ? <SaveStatusChip status={saveStatus} /> : null}
          {onShowChanges && !isServerFile && (
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    aria-label={SHOW_CHANGES_LABEL}
                    onClick={onShowChanges}
                  >
                    <FileDiffIcon aria-hidden="true" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">{SHOW_CHANGES_LABEL}</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
          {text !== null || largeTextSource ? (
            <TooltipProvider>
              <FileActionsMenu
                conversationId={conversationId}
                path={path}
                onFind={() => {
                  if (largeTextSource) {
                    setLargeSearchOpen(true);
                  } else {
                    setSearchOpen(true);
                    setSearchFocusNonce((nonce) => nonce + 1);
                  }
                }}
              />
            </TooltipProvider>
          ) : null}
        </>
      }
    >
      {largeTextSource ? (
        <LargeTextViewer
          path={path}
          source={largeTextSource}
          canEdit={!isServerFile && (permissionLevel == null || permissionLevel >= 2)}
          wrapLines={largeWrapLines}
          onToggleWrap={() => setLargeWrapLines((prev) => !prev)}
          panelOpen={active}
          searchOpen={largeSearchOpen}
          setSearchOpen={setLargeSearchOpen}
          onOpenInEditor={() => setEditorLatchedFor({ conversationId, path })}
          onReload={() => largeTextProbe.refetch()}
        />
      ) : largeBinaryActive ? (
        <div className="flex flex-1 items-center justify-center p-8 text-muted-foreground text-ui">
          Preview not available for binary files.
        </div>
      ) : largeTextLoading || !file.data || text === null ? (
        <div className="flex flex-1 items-center justify-center">
          <Spinner aria-label={`Loading ${path}`} />
        </div>
      ) : (
        <>
          {file.isRefetchError && (
            <div
              role="status"
              className="flex shrink-0 items-center justify-between gap-2 border-b border-border bg-warning/10 px-4 py-1.5 text-sm text-foreground"
            >
              <div className="flex items-center gap-2">
                <AlertTriangleIcon className="size-3.5 shrink-0 text-warning" />
                <span>
                  Couldn&apos;t refresh this file (
                  {file.error instanceof Error ? file.error.message : String(file.error)}). Showing
                  the last loaded version.
                </span>
              </div>
              {isFileGoneError(file.error) && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void file.refetch?.()}
                >
                  Retry
                </Button>
              )}
            </div>
          )}
          <TextFile
            conversationId={conversationId}
            path={path}
            content={text}
            truncated={file.data.truncated === true}
            settled={!file.isFetching}
            position={position}
            registerLeaveGuard={registerLeaveGuard}
            searchOpen={searchOpen}
            searchFocusNonce={searchFocusNonce}
            onSearchOpenChange={setSearchOpen}
            onSaveStatusChange={setSaveStatus}
            onOpenComment={onOpenComment}
          />
        </>
      )}
    </FilesPage>
  );
}

/** The page's toolbar row, spanning the tree, over the file beside it. */
function FilesPage({
  breadcrumbs,
  trailing,
  toggle,
  children,
}: {
  breadcrumbs: ReactNode;
  /** The file's controls, at the right. */
  trailing: ReactNode;
  /** Last in the row, over the tree it toggles. */
  toggle: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={cn("flex min-h-0 flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}>
      <div className={cn(WORKSPACE_TOOLBAR_CLASS, WORKSPACE_SIDEBAR_LAYOUT.toolbar)}>
        <div className="flex min-w-0 flex-1">{breadcrumbs}</div>
        {trailing}
        {toggle}
      </div>
      <div className={cn("flex min-h-0 flex-1 flex-col", WORKSPACE_SIDEBAR_LAYOUT.content)}>
        {children}
      </div>
    </div>
  );
}

type AppViewerProps = Omit<ComponentProps<typeof FileViewer>, "comparisonDiff">;

/** The app's viewer, whose diff is the one the Changes review shows under the session's comparison. */
function ComparisonFileViewer(props: AppViewerProps) {
  const comparisonDiff = useComparisonFileDiff(props.conversationId, props.path);
  return <FileViewer {...props} comparisonDiff={comparisonDiff} />;
}

/** A file that couldn't be read: the comparison's diff when it deleted the file, else why. */
function UnreadableFile({
  viewer,
  message,
  breadcrumbs,
  toggle,
  onRetry,
}: {
  viewer: AppViewerProps;
  message: string;
  /** The page's own toolbar row, which the app's viewer would otherwise draw. */
  breadcrumbs: ReactNode;
  toggle: ReactNode;
  onRetry?: () => void;
}) {
  const comparisonDiff = useComparisonFileDiff(viewer.conversationId, viewer.path);
  if (comparisonDiff.base === "comparison" && comparisonDiff.deleted) {
    return <FileViewer {...viewer} comparisonDiff={comparisonDiff} />;
  }
  return (
    <FilesPage breadcrumbs={breadcrumbs} trailing={null} toggle={toggle}>
      <div role="alert" className="flex flex-col items-start gap-2 p-3 text-ui text-destructive">
        <p>
          Couldn’t open {viewer.path}: {message}
        </p>
        {onRetry && (
          <Button type="button" variant="outline" size="sm" onClick={onRetry}>
            Retry
          </Button>
        )}
      </div>
    </FilesPage>
  );
}

function TextFile({
  conversationId,
  path,
  content,
  truncated,
  settled,
  position,
  registerLeaveGuard,
  searchOpen,
  searchFocusNonce,
  onSearchOpenChange,
  onSaveStatusChange,
  onOpenComment,
}: {
  conversationId: string;
  path: string;
  content: string;
  truncated: boolean;
  settled: boolean;
  position?: FilePosition;
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
  /** The editor's find bar is open, as from the toolbar's Find in file. */
  searchOpen: boolean;
  searchFocusNonce: number;
  onSearchOpenChange: (open: boolean) => void;
  onSaveStatusChange: (status: SaveStatus) => void;
  onOpenComment?: (commentId: string) => void;
}) {
  const [dirty, setDirty] = useState(false);
  const openComments = useOpenFileComments(conversationId, path, content);
  // Comments anchor to the saved file, and opening one leaves the editor, so unsaved edits
  // show no marks and a click opens nothing.
  const comments = dirty ? NO_COMMENTS : openComments;
  // Marks only: a click on one opens its thread; new comments start in the app's viewer.
  const commentOptions = useMemo(
    () => ({
      comments,
      activeSelection: null,
      // A click on a mark reports the comment's range; the comment it marks is the one to open.
      onSetActiveSelection: (selection: ActiveSelection | null) => {
        const clicked =
          selection &&
          comments.find(
            (comment) =>
              comment.start_index === selection.start_index &&
              comment.end_index === selection.end_index,
          );
        if (clicked) onOpenComment?.(clicked.id);
      },
      canComment: false,
    }),
    [comments, onOpenComment],
  );
  const stickyScroll = useStickyScroll();
  const leave = useUnsavedChangesQuestion();
  useEffect(() => {
    if (!dirty || !registerLeaveGuard) return undefined;
    return registerLeaveGuard(leave.ask);
  }, [dirty, registerLeaveGuard, leave.ask]);
  return (
    <>
      <CodeMirrorFileEditor
        conversationId={conversationId}
        path={path}
        content={content}
        truncated={truncated}
        isSettled={settled}
        position={position}
        wrapLines={false}
        stickyScroll={stickyScroll}
        searchOpen={searchOpen}
        searchFocusNonce={searchFocusNonce}
        onSearchOpened={() => onSearchOpenChange(true)}
        onSearchHandled={() => onSearchOpenChange(false)}
        onDirtyChange={setDirty}
        onSaveStatusChange={onSaveStatusChange}
        commentOptions={commentOptions}
      />
      {leave.dialog}
    </>
  );
}

const NO_COMMENTS: readonly Comment[] = [];

/** The file's open comments, anchored in `content` as the Diffs review anchors them. */
function useOpenFileComments(conversationId: string, path: string, content: string) {
  const commentsQuery = useComments(isServerFolderPath(path) ? undefined : conversationId, path);
  const fileComments = useMemo(
    () => (commentsQuery.data ?? []).filter(isFileComment),
    [commentsQuery.data],
  );
  const remapFormatted = useMarkdownCommentRemap(fileComments);
  return useMemo(
    () => classifyAndRemapComments(fileComments, content, remapFormatted).open,
    [fileComments, content, remapFormatted],
  );
}

/** The Unsaved changes question, as a promise the tab's leave guard awaits. */
function useUnsavedChangesQuestion() {
  const [open, setOpen] = useState(false);
  const answer = useRef<((choice: "leave" | "cancel") => void) | null>(null);
  const settle = (choice: "leave" | "cancel") => {
    answer.current?.(choice);
    answer.current = null;
    setOpen(false);
  };
  const ask = useCallback(
    () =>
      new Promise<"leave" | "cancel">((resolve) => {
        answer.current?.("cancel");
        answer.current = resolve;
        setOpen(true);
      }),
    [],
  );
  // An unmount mid-question keeps the edits: nothing is left waiting on it.
  useEffect(() => () => answer.current?.("cancel"), []);
  const dialog = (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && settle("cancel")}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>Unsaved changes</DialogTitle>
          <DialogDescription>
            Your edits will be lost if you leave without saving.
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={() => settle("cancel")}>
            Keep editing
          </Button>
          <Button variant="destructive" onClick={() => settle("leave")}>
            Discard changes
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  return { ask, dialog };
}
