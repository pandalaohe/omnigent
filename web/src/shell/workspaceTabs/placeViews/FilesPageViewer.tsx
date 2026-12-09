// A file in a workspace Files tab: text in the CodeMirror editor, which saves as it goes,
// and Markdown (rich preview and edit), images, PDFs, 3D models and binaries in the app's viewer.

import { AlertTriangleIcon, FileDiffIcon, XIcon } from "lucide-react";
import {
  type ComponentProps,
  type ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";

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
import { TooltipProvider } from "@/components/ui/tooltip";
import { useComparisonFileDiff } from "@/hooks/useComparisonFileDiff";
import { isFileGoneError, useFileContent, useLargeTextPreview } from "@/hooks/useFileContent";
import { isVideoFile } from "@/lib/video";
import { fileContentText } from "@/lib/workspaceSidebarSource";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { cn } from "@/lib/utils";
import { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";
import {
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

import { WORKSPACE_SIDEBAR_LAYOUT, WORKSPACE_TOOLBAR_CLASS } from "../WorkspaceSidebarLayout";

/** Asks the user about unsaved edits before the tab moves on: leave, or keep editing. */
export type FilesPageLeaveGuard = () => Promise<"leave" | "cancel">;

export interface FilesPageViewerProps {
  conversationId: string;
  path: string;
  /** A cited line to reveal; a new object reveals it again. */
  position?: FilePosition;
  /** The tab is selected and the sidebar is open, so the file stays current. */
  active: boolean;
  /** Shown first in the toolbar, such as the tree's toggle. */
  toolbarLeading?: ReactNode;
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
  toolbarLeading,
  onClose,
  onShowChanges,
  onOpenFile,
  registerLeaveGuard,
  permissionLevel,
  commentId,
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
  // Markdown, media, Office documents and binaries show in the app's viewer, under the same toolbar as text.
  const rich =
    isOffice ||
    (file.data != null && (commentId !== undefined || showsInFileViewer(path, contentType)));
  const viewerProps: AppViewerProps = {
    linkedCommentId: commentId,
    conversationId,
    path,
    position,
    open: active,
    frameless: true,
    onClose,
    registerLeaveGuard,
    permissionLevel,
    pathHeader: breadcrumbs,
  };
  // Another linked comment opens its thread afresh.
  const appViewer = <ComparisonFileViewer key={commentId} {...viewerProps} />;
  const text = !isOffice && file.data && !rich ? fileContentText(file.data) : null;
  return (
    <div className={cn("flex min-h-0 flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}>
      <div className={cn(WORKSPACE_TOOLBAR_CLASS, WORKSPACE_SIDEBAR_LAYOUT.toolbar)}>
        {toolbarLeading}
        {/* The app's viewer shows the breadcrumbs in its own header. */}
        <div className="flex min-w-0 flex-1">{rich ? null : breadcrumbs}</div>
        {onShowChanges && (
          <Button type="button" variant="ghost" size="sm" onClick={onShowChanges}>
            <FileDiffIcon aria-hidden="true" />
            Changes
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Close file"
          onClick={onClose}
        >
          <XIcon aria-hidden="true" />
        </Button>
      </div>
      <div className={cn("flex min-h-0 flex-1 flex-col", WORKSPACE_SIDEBAR_LAYOUT.content)}>
        {/* A failed refresh keeps the last content, so an open editor and its edits stay. */}
        {isOffice ? (
          appViewer
        ) : largeTextSource ? (
          <LargeTextViewer
            path={path}
            source={largeTextSource}
            canEdit={permissionLevel == null || permissionLevel >= 2}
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
        ) : largeTextLoading ? (
          <div className="flex flex-1 items-center justify-center">
            <Spinner aria-label={`Loading ${path}`} />
          </div>
        ) : file.isError && !file.data ? (
          <UnreadableFile
            viewer={viewerProps}
            message={file.error.message}
            onRetry={() => void file.refetch?.()}
          />
        ) : !file.data ? (
          <div className="flex flex-1 items-center justify-center">
            <Spinner aria-label={`Loading ${path}`} />
          </div>
        ) : text === null ? (
          // A rich file, or bytes that aren't text under a name that doesn't say so.
          appViewer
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
                    {file.error instanceof Error ? file.error.message : String(file.error)}).
                    Showing the last loaded version.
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
            />
          </>
        )}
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
  onRetry,
}: {
  viewer: AppViewerProps;
  message: string;
  onRetry?: () => void;
}) {
  const comparisonDiff = useComparisonFileDiff(viewer.conversationId, viewer.path);
  if (comparisonDiff.base === "comparison" && comparisonDiff.deleted) {
    return <FileViewer {...viewer} comparisonDiff={comparisonDiff} />;
  }
  return (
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
}: {
  conversationId: string;
  path: string;
  content: string;
  truncated: boolean;
  settled: boolean;
  position?: FilePosition;
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
}) {
  const [searchOpen, setSearchOpen] = useState(false);
  const [dirty, setDirty] = useState(false);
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
        searchOpen={searchOpen}
        onSearchOpened={() => setSearchOpen(true)}
        onSearchHandled={() => setSearchOpen(false)}
        onDirtyChange={setDirty}
      />
      {leave.dialog}
    </>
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
