import { useQuery } from "@tanstack/react-query";
import {
  ArrowLeftIcon,
  ChevronDownIcon,
  CopyIcon,
  ExternalLinkIcon,
  HistoryIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import type { Comment } from "@/hooks/useComments";
import {
  type BinaryPreviewResponse,
  type FileContentResponse,
  FilePreviewTooLargeError,
  fetchWorkspaceBinaryPreview,
  isFileGoneError,
  type useBinaryFilePreview,
  type useFileContent,
} from "@/hooks/useFileContent";
import { boardExitProps } from "@/lib/boardFrame";
import { isAbsoluteComposerPath } from "@/lib/composerContext";
import { Link } from "@/lib/routing";
import { CodeViewer } from "@/shell/CodeViewer";
import type { BoardTask } from "./taskBoardData";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import {
  DOC_VIEW_MAX_BYTES,
  docHostPath,
  formatDocBytes,
  formatDocTime,
  pickLiveSessionForHost,
  useDocTaskDetail,
  type DocFileEntry,
} from "./taskBoardDocumentsData";
import type { BoardSession } from "./taskBoardNative";
import { useBoardReadScope } from "./taskBoardRead";
import { t } from "./taskBoardText";
import { fetchFileState, type FileCommit } from "./taskFileState";

const EMPTY_COMMENTS: Comment[] = [];
const NOOP = () => {};

interface DocTextResult {
  fileContent: FileContentResponse;
  fromGit: boolean;
  fromHostState?: boolean;
  removedBy: FileCommit | null;
}

class DocRemovedGoneError extends Error {
  constructor() {
    super("Document removed on disk without Git history.");
    this.name = "DocRemovedGoneError";
  }
}

// A Git blob has no live artifact origin from which to serve relative assets.
const GIT_HTML_HEAD = `<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"></head>`;

function extractWorkedSessionIds(taskDetail: BoardTask | undefined): string[] {
  const worked = taskDetail?.["omnigent.ai:workedBy"];
  if (!Array.isArray(worked)) return [];
  const ids: string[] = [];
  for (const item of worked) {
    if (item && typeof item === "object") {
      const sid = (item as { session?: unknown }).session;
      if (typeof sid === "string" && sid.trim() && !ids.includes(sid)) {
        ids.push(sid);
      }
    }
  }
  return ids;
}

function copyText(text: string, label?: string): void {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    void navigator.clipboard.writeText(text).then(
      () => toast.success(label ?? t("docs.viewer.copied")),
      () => toast.error(t("toast.copyFailed")),
    );
    return;
  }
  toast.error(t("toast.copyFailed"));
}

export interface TaskBoardDocumentsViewerProps {
  file: DocFileEntry | null;
  taskTitle?: string;
  taskKey?: string | null;
  sessions: BoardSession[];
  hosts: SystemStatusHost[];
  hostAliases?: Readonly<Record<string, string>>;
  mobileSheet?: boolean;
  onCloseSheet?: () => void;
  onOpenTask: (sourceId: string, uid: string) => void;
  onOpenSession: (sessionId: string) => void;
  onOpenHistory: (file: DocFileEntry, query?: string) => void;
}

export function TaskBoardDocumentsViewer({
  file,
  taskTitle,
  taskKey,
  sessions,
  hosts,
  hostAliases,
  mobileSheet = false,
  onCloseSheet,
  onOpenTask,
  onOpenSession,
  onOpenHistory,
}: TaskBoardDocumentsViewerProps) {
  const [copyOpen, setCopyOpen] = useState(false);
  const [sessionsOpen, setSessionsOpen] = useState(false);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const readScope = useBoardReadScope();

  useEffect(() => {
    setCopyOpen(false);
    setSessionsOpen(false);
  }, [file?.id]);

  const taskDetailQuery = useDocTaskDetail(file?.source_id ?? null, file?.uid ?? null);
  const workedSessionIds = useMemo(
    () => extractWorkedSessionIds(taskDetailQuery.data),
    [taskDetailQuery.data],
  );
  const workedBy = useMemo(() => {
    const raw = taskDetailQuery.data?.["omnigent.ai:workedBy"];
    return Array.isArray(raw) ? raw : undefined;
  }, [taskDetailQuery.data]);

  const sessionMap = useMemo(() => {
    const map = new Map<string, BoardSession>();
    for (const session of sessions) map.set(session.id, session);
    return map;
  }, [sessions]);

  const findingSession = Boolean(file && taskDetailQuery.isPending);
  const { session: liveSession, hostId: matchedHostId } = useMemo(() => {
    if (!file) return { session: null, hostId: null };
    return pickLiveSessionForHost(sessions, file.host, workedSessionIds, hosts, {
      hostId: file.host_id,
      hostAliases,
      workedBy,
    });
  }, [file, workedSessionIds, sessions, hosts, hostAliases, workedBy]);

  const tooLarge = file !== null && file.size !== null && file.size > DOC_VIEW_MAX_BYTES;
  const binary = file?.kind === "image" || file?.kind === "pdf";
  const text = file?.kind === "html" || file?.kind === "md";
  const effectivePath = file ? file.host_path || file.path : "";
  const hostPathAvailable = Boolean(
    file && (isAbsoluteComposerPath(effectivePath) || /^~[/\\]/.test(effectivePath)),
  );
  const workspaceMatches = Boolean(liveSession && workedSessionIds.includes(liveSession.id));
  const canReadLive = Boolean(
    liveSession && !findingSession && (hostPathAvailable || workspaceMatches),
  );
  const gitHost = hostPathAvailable ? matchedHostId : null;
  const hostOnline = Boolean(
    gitHost && hosts.some((host) => host.host_id === gitHost && host.state === "online"),
  );
  const canReadGit = Boolean(file?.old && hostOnline);
  const canReadHostFileState = Boolean(text && hostPathAvailable && hostOnline);

  const textQuery = useQuery<DocTextResult, Error>({
    queryKey: [
      "tb-doc-text",
      readScope,
      file?.host,
      file?.host_id,
      effectivePath,
      file?.modified,
      file?.old,
      liveSession?.id,
      gitHost,
    ],
    queryFn: async ({ signal }) => {
      if (!file) throw new Error("No file selected");
      const tryFileState = async (): Promise<DocTextResult | null> => {
        if (!gitHost) return null;
        const state = await fetchFileState(gitHost, effectivePath, { content: true, signal });
        if (state.state === "gone") throw new DocRemovedGoneError();
        const bytes = state.state === "removed" ? state.version.bytes : state.bytes;
        if (bytes !== null && bytes > DOC_VIEW_MAX_BYTES) {
          throw new FilePreviewTooLargeError(DOC_VIEW_MAX_BYTES, bytes);
        }
        if (typeof state.content === "string") {
          return {
            fileContent: {
              object: "session.environment.filesystem.file_content",
              path: effectivePath,
              content_type: file.kind === "html" ? "text/html" : "text/markdown",
              encoding: "utf-8",
              content: state.content,
              bytes: bytes ?? state.content.length,
              truncated: state.truncated,
            },
            fromGit: state.state === "removed",
            fromHostState: true,
            removedBy: state.state === "removed" ? state.removed_by : null,
          };
        }
        return null;
      };

      if (file.old && (canReadGit || canReadLive)) {
        const gitFirst = await tryFileState();
        if (gitFirst) return gitFirst;
      }

      if (!liveSession || !canReadLive) {
        if (canReadHostFileState) {
          const hostResult = await tryFileState();
          if (hostResult) return hostResult;
        }
        throw new Error("NO_LIVE_SESSION");
      }

      try {
        const preview = await fetchWorkspaceBinaryPreview(liveSession.id, effectivePath, {
          signal,
          maxBytes: DOC_VIEW_MAX_BYTES,
        });
        if (!preview.blob) throw new Error("Expected a complete text preview");
        return {
          fileContent: {
            object: "session.environment.filesystem.file_content",
            path: effectivePath,
            content_type: preview.contentType,
            encoding: "utf-8",
            content: await preview.blob.text(),
            bytes: preview.bytes,
          },
          fromGit: false,
          removedBy: null,
        };
      } catch (err) {
        if (err instanceof Error && isFileGoneError(err)) {
          const fallback = await tryFileState();
          if (fallback) return fallback;
          throw new DocRemovedGoneError();
        }
        if (canReadHostFileState && !(err instanceof FilePreviewTooLargeError)) {
          try {
            const hostFallback = await tryFileState();
            if (hostFallback) return hostFallback;
          } catch {
            // Keep the live error unless host fallback resolved to a clean state or gone.
          }
        }
        throw err;
      }
    },
    enabled: !tooLarge && !findingSession && text && (canReadLive || canReadHostFileState),
    staleTime: Infinity,
    gcTime: 10 * 60_000,
    retry: false,
  });

  const binaryQuery = useQuery<BinaryPreviewResponse, Error>({
    queryKey: [
      "tb-doc-binary",
      readScope,
      file?.host,
      effectivePath,
      file?.modified,
      liveSession?.id,
    ],
    queryFn: async ({ signal }) => {
      if (!file || !liveSession) throw new Error("NO_LIVE_SESSION");
      return fetchWorkspaceBinaryPreview(liveSession.id, effectivePath, {
        signal,
        maxBytes: DOC_VIEW_MAX_BYTES,
      });
    },
    enabled: !tooLarge && binary && canReadLive,
    staleTime: Infinity,
    gcTime: 10 * 60_000,
    retry: false,
  });

  const codeViewerFileQuery = useMemo(
    () =>
      ({
        ...textQuery,
        data: textQuery.data?.fileContent,
      }) as unknown as ReturnType<typeof useFileContent>,
    [textQuery],
  );

  const codeViewerBinaryQuery = useMemo(
    () => binaryQuery as unknown as ReturnType<typeof useBinaryFilePreview>,
    [binaryQuery],
  );

  const sessionEntries = useMemo(() => {
    const live: { id: string; title: string; live: boolean }[] = [];
    const archived: { id: string; title: string; live: boolean }[] = [];
    for (const sid of workedSessionIds) {
      const s = sessionMap.get(sid);
      const isLive = s !== undefined && s.status !== "archived";
      const entry = { id: sid, title: s?.title?.trim() || sid, live: isLive };
      if (isLive) live.push(entry);
      else archived.push(entry);
    }
    return { live, archived, total: live.length + archived.length };
  }, [workedSessionIds, sessionMap]);

  const handleOpenInSessionFallback = useCallback(() => {
    if (!file) return;
    const loc = docHostPath(file);
    copyText(
      loc,
      t(liveSession ? "docs.viewer.noMatchingWorkspaceCopied" : "docs.viewer.noLiveSession", {
        host: file.host ?? "",
        location: loc,
      }),
    );
  }, [file, liveSession]);

  if (!file) {
    return (
      <section className="tb-docs-viewer tb-docs-viewer--empty" aria-label={t("view.documents")}>
        <div className="tb-docs-viewer-empty">
          <strong>{t("docs.viewer.emptyTitle")}</strong>
        </div>
      </section>
    );
  }

  const hostPath = docHostPath(file);
  const displayTaskKey =
    taskKey ||
    (typeof taskDetailQuery.data?.["omnigent.ai:key"] === "string"
      ? taskDetailQuery.data["omnigent.ai:key"]
      : null);
  const canCopyBody =
    text &&
    textQuery.data?.fileContent.encoding === "utf-8" &&
    typeof textQuery.data.fileContent.content === "string";

  return (
    <section className="tb-docs-viewer" aria-label={file.name}>
      <header className="tb-docs-vhdr">
        <div className="tb-docs-vhdr-main">
          {mobileSheet && onCloseSheet && (
            <button
              type="button"
              className="tb-docs-btn tb-docs-btn--icon"
              onClick={onCloseSheet}
              aria-label={t("docs.viewer.back")}
            >
              <ArrowLeftIcon size={15} />
              <span>{t("docs.viewer.back")}</span>
            </button>
          )}
          <div className="tb-docs-vhdr-title-wrap">
            <h2 className="tb-docs-vhdr-title" title={file.path}>
              {file.name}
            </h2>
            <div className="tb-docs-vhdr-meta">
              <code title={hostPath}>{hostPath}</code>
              <span>{formatDocBytes(file.size)}</span>
              {file.modified && <time>{formatDocTime(file.modified)}</time>}
              {file.old && <span className="tb-docs-tag">{t("docs.list.old")}</span>}
              {taskTitle && <span className="tb-docs-vhdr-task">{taskTitle}</span>}
            </div>
          </div>
        </div>

        <div className="tb-docs-vhdr-actions">
          <Popover open={copyOpen} onOpenChange={setCopyOpen}>
            <PopoverTrigger asChild>
              <button type="button" className="tb-docs-btn" aria-expanded={copyOpen}>
                <CopyIcon size={13} />
                <span>{t("docs.viewer.copy")}</span>
                <ChevronDownIcon size={12} />
              </button>
            </PopoverTrigger>
            <PopoverContent align="end" className="tb-docs-pop w-48 p-1">
              {canCopyBody && (
                <button
                  type="button"
                  className="tb-docs-pop-item"
                  onClick={() => {
                    copyText(textQuery.data!.fileContent.content);
                    setCopyOpen(false);
                  }}
                >
                  {t("docs.viewer.copyBody")}
                </button>
              )}
              <button
                type="button"
                className="tb-docs-pop-item"
                onClick={() => {
                  copyText(hostPath);
                  setCopyOpen(false);
                }}
              >
                {t("docs.viewer.copyPath")}
              </button>
              <button
                type="button"
                className="tb-docs-pop-item"
                onClick={() => {
                  copyText(`[${file.name}](${hostPath})`);
                  setCopyOpen(false);
                }}
              >
                {t("docs.viewer.copyRef")}
              </button>
            </PopoverContent>
          </Popover>

          {liveSession && canReadLive ? (
            <Link
              {...boardExitProps()}
              to={`/c/${encodeURIComponent(liveSession.id)}?${new URLSearchParams({ file: effectivePath })}`}
              className="tb-docs-btn tb-docs-btn--link"
            >
              <ExternalLinkIcon size={13} />
              <span>{t("docs.viewer.openInSession")}</span>
            </Link>
          ) : (
            <button
              type="button"
              className="tb-docs-btn"
              onClick={handleOpenInSessionFallback}
              title={hostPath}
            >
              <ExternalLinkIcon size={13} />
              <span>{t("docs.viewer.openInSession")}</span>
            </button>
          )}

          <button
            type="button"
            className="tb-docs-btn"
            onClick={() => onOpenTask(file.source_id, file.uid)}
          >
            <span>
              {displayTaskKey
                ? t("docs.viewer.openTask", { key: displayTaskKey })
                : t("docs.list.openTaskCard")}
            </span>
          </button>

          {sessionEntries.total > 0 && (
            <Popover open={sessionsOpen} onOpenChange={setSessionsOpen}>
              <PopoverTrigger asChild>
                <button type="button" className="tb-docs-btn" aria-expanded={sessionsOpen}>
                  <span>{t("docs.viewer.sessions", { count: sessionEntries.total })}</span>
                  <ChevronDownIcon size={12} />
                </button>
              </PopoverTrigger>
              <PopoverContent align="end" className="tb-docs-pop w-64 p-1.5">
                {sessionEntries.live.length > 0 && (
                  <div className="tb-docs-pop-group">
                    <div className="tb-docs-pop-label">{t("docs.viewer.sessionsLive")}</div>
                    {sessionEntries.live.map((s) => (
                      <button
                        key={s.id}
                        type="button"
                        className="tb-docs-pop-item"
                        onClick={() => {
                          onOpenSession(s.id);
                          setSessionsOpen(false);
                        }}
                      >
                        {s.title}
                      </button>
                    ))}
                  </div>
                )}
                {sessionEntries.archived.length > 0 && (
                  <div className="tb-docs-pop-group">
                    <div className="tb-docs-pop-label">{t("docs.viewer.sessionsArchived")}</div>
                    {sessionEntries.archived.map((s) => (
                      <button
                        key={s.id}
                        type="button"
                        className="tb-docs-pop-item"
                        onClick={() => {
                          onOpenSession(s.id);
                          setSessionsOpen(false);
                        }}
                      >
                        {s.title}
                      </button>
                    ))}
                  </div>
                )}
              </PopoverContent>
            </Popover>
          )}

          <button
            type="button"
            className="tb-docs-btn"
            onClick={() =>
              onOpenHistory(file, displayTaskKey || taskTitle || taskDetailQuery.data?.title)
            }
          >
            <HistoryIcon size={13} />
            <span>{t("docs.viewer.openHistory")}</span>
          </button>
        </div>
      </header>

      <div className="tb-docs-vbody">
        {tooLarge ? (
          <div className="tb-docs-viewer-notice">
            <p>
              {t("docs.viewer.tooLarge", {
                size: formatDocBytes(file.size),
                host: file.host ?? "",
              })}
            </p>
            <code className="tb-docs-notice-path">{hostPath}</code>
            <Button type="button" size="sm" variant="outline" onClick={() => copyText(hostPath)}>
              {t("docs.viewer.copyPath")}
            </Button>
          </div>
        ) : !text && !binary ? (
          <p className="tb-docs-viewer-notice">{t("docs.viewer.metadataOnly")}</p>
        ) : findingSession ? (
          <div className="tb-docs-viewer-loading">
            <Spinner />
            <span>{t("docs.viewer.loading")}</span>
          </div>
        ) : !canReadLive && (binary || !canReadHostFileState) ? (
          <div className="tb-docs-viewer-notice">
            <p>
              {t(
                liveSession ? "docs.viewer.noMatchingWorkspace" : "docs.viewer.noLiveSessionHint",
                {
                  host: file.host ?? "",
                },
              )}
            </p>
            <code className="tb-docs-notice-path">{hostPath}</code>
            <Button type="button" size="sm" variant="outline" onClick={() => copyText(hostPath)}>
              {t("docs.viewer.copyPath")}
            </Button>
          </div>
        ) : (binary ? binaryQuery.isPending : textQuery.isPending) ? (
          <div className="tb-docs-viewer-loading">
            <Spinner />
            <span>{t("docs.viewer.loading")}</span>
          </div>
        ) : (binary ? binaryQuery.error : textQuery.error) ? (
          (() => {
            const error = binary ? binaryQuery.error : textQuery.error;
            const gone =
              error instanceof DocRemovedGoneError ||
              (error instanceof Error && isFileGoneError(error));
            const isOverCap = error instanceof FilePreviewTooLargeError;
            return (
              <div className="tb-docs-viewer-notice">
                <p>
                  {isOverCap
                    ? t("docs.viewer.tooLarge", {
                        size: formatDocBytes(error.actualBytes ?? file.size),
                        host: file.host ?? "",
                      })
                    : gone
                      ? t("docs.viewer.removed")
                      : t("docs.viewer.readFailed", { host: file.host ?? "" })}
                </p>
                <code className="tb-docs-notice-path">{hostPath}</code>
                <div className="flex flex-wrap gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => copyText(hostPath)}
                  >
                    {t("docs.viewer.copyPath")}
                  </Button>
                  {!gone && !isOverCap && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => void (binary ? binaryQuery.refetch() : textQuery.refetch())}
                    >
                      {t("docs.viewer.retry")}
                    </Button>
                  )}
                </div>
              </div>
            );
          })()
        ) : (
          <div
            className="tb-docs-viewer-frame"
            style={
              { minHeight: 0, flex: 1, display: "flex", flexDirection: "column" } as CSSProperties
            }
          >
            {!binary && textQuery.data?.fromGit && (
              <div className="tb-docs-git-banner">
                <span>{t("docs.viewer.removedGit")}</span>
                {textQuery.data.removedBy && (
                  <code>
                    {t("docs.viewer.removedBy", {
                      commit: textQuery.data.removedBy.commit.slice(0, 7),
                      subject: textQuery.data.removedBy.subject,
                    })}
                  </code>
                )}
              </div>
            )}
            <div className="min-h-0 flex-1 overflow-auto">
              {(textQuery.data?.fromGit || textQuery.data?.fromHostState) &&
              file.kind === "html" ? (
                <iframe
                  title={textQuery.data.fromGit ? t("docs.viewer.gitHtmlPreview") : file.name}
                  srcDoc={GIT_HTML_HEAD + textQuery.data.fileContent.content}
                  sandbox=""
                  referrerPolicy="no-referrer"
                  className="size-full border-0"
                />
              ) : (
                <CodeViewer
                  conversationId={liveSession?.id ?? ""}
                  path={effectivePath}
                  fileQuery={codeViewerFileQuery}
                  binaryQuery={binary ? codeViewerBinaryQuery : undefined}
                  comments={EMPTY_COMMENTS}
                  activeSelection={null}
                  onSetActiveSelection={NOOP}
                  panelOpen={true}
                  searchOpen={false}
                  setSearchOpen={NOOP}
                  searchInputRef={searchInputRef}
                  viewMode="preview"
                  markdownSourceFallback={false}
                />
              )}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
