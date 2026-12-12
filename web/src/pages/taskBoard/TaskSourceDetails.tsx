import { useEffect, useState } from "react";
import { Copy, Check, FileText } from "lucide-react";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useBoardModal } from "./taskBoardLayers";
import { boardFiles, isFileDetailRow } from "./taskBoardVisual";
import type { TaskDisplay } from "./taskBoardDisplay";
import { safeSourceLink } from "./taskBoardData";
import { t, formatDate } from "./taskBoardText";
import { isBlankDetailValue } from "./taskBoardPresentation";
import { TaskBoardFoldText } from "./TaskBoardFoldText";
import { Input } from "@/components/ui/input";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { hostLabel } from "./boardTags";
import { fetchFileState, FileStateError, type FileState } from "./taskFileState";

export function TaskSourceDetails({
  display,
  hasParent = false,
  part,
  fallbackHost,
  openSessions,
  hosts,
  aliases,
}: {
  display?: TaskDisplay;
  hasParent?: boolean;
  part?: "files" | "details";
  fallbackHost?: string;
  openSessions?: ReadonlyMap<string, string>;
  hosts?: { name: string; host_id: string }[];
  aliases?: Record<string, string>;
}) {
  const [oldFiles, setOldFiles] = useState(false);
  const [fileQuery, setFileQuery] = useState("");
  const [linkQuery, setLinkQuery] = useState("");
  const files = part === "details" ? [] : boardFiles(display?.rows ?? [], fallbackHost),
    current = files.filter((file) => !file.old),
    old = files.filter((file) => file.old);
  const visibleCurrent = current.filter((file) =>
    file.path.toLowerCase().includes(fileQuery.trim().toLowerCase()),
  );
  const visibleOld = old.filter((file) =>
    file.path.toLowerCase().includes(fileQuery.trim().toLowerCase()),
  );
  const links = part === "files" ? [] : (display?.links ?? []);
  const visibleLinks = links.filter((link) =>
    `${link.label} ${link.href}`.toLowerCase().includes(linkQuery.trim().toLowerCase()),
  );
  const badges =
    part === "files"
      ? []
      : (display?.badges?.filter((badge) => !["state", "series"].includes(badge.id)) ?? []);
  const rows =
    part === "files"
      ? []
      : (display?.rows?.filter(
          (row) =>
            !isBlankDetailValue(row.value) &&
            !isFileDetailRow(row) &&
            row.id !== "event_age" &&
            !(
              row.id === "parent" &&
              (hasParent || display.relations?.some((edge) => edge.kind === "parent"))
            ),
        ) ?? []);
  if (!display || !(badges.length || rows.length || files.length || links.length)) return null;
  const renderFile = (file: ReturnType<typeof boardFiles>[number]) => {
    const hostId = file.host ? hosts?.find((host) => host.name === file.host)?.host_id : undefined;
    return (
      <FilePath
        key={file.key}
        file={file}
        hostId={hostId}
        nickname={file.host && hostLabel({ id: hostId, name: file.host }, aliases ?? {})}
        sessionId={file.host ? openSessions?.get(file.host) : undefined}
      />
    );
  };
  return (
    <section
      aria-label={t(part === "files" ? "detail.files" : "detail.sourceDetails")}
      className="tb-source-details"
    >
      <h4>{t(part === "files" ? "detail.files" : "detail.sourceDetails")}</h4>
      {!!files.length && (
        <div className="tb-files">
          {part !== "files" && (
            <h5>
              {t("visual.files")} <small>{current.length}</small>
            </h5>
          )}
          <Input
            aria-label={t("detail.searchFiles")}
            placeholder={t("detail.searchFiles")}
            value={fileQuery}
            onChange={(event) => setFileQuery(event.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            {t("detail.searchResults", { shown: visibleCurrent.length, total: current.length })}
          </p>
          <div className="max-h-64 overflow-auto">{visibleCurrent.map(renderFile)}</div>
          {old.length > 0 && (
            <>
              <button type="button" aria-expanded={oldFiles} onClick={() => setOldFiles(!oldFiles)}>
                {t("visual.olderFiles", { count: old.length })}
              </button>
              {oldFiles && (
                <>
                  <p className="text-xs text-muted-foreground">
                    {t("detail.searchResults", { shown: visibleOld.length, total: old.length })}
                  </p>
                  <div className="max-h-64 overflow-auto">{visibleOld.map(renderFile)}</div>
                </>
              )}
            </>
          )}
        </div>
      )}
      {!!badges.length && (
        <ul className="flex flex-wrap gap-2">
          {badges.map((badge) => (
            <li
              key={badge.id}
              data-tone={badge.tone ?? "neutral"}
              className="break-words rounded border border-border px-2 py-1 text-xs"
            >
              {badge.label}
            </li>
          ))}
        </ul>
      )}
      {!!rows.length && (
        <dl className="tb-source-fields">
          {rows.map((row) => (
            <div key={row.id} className="min-w-0">
              <dt className="text-xs text-muted-foreground">{row.label}</dt>
              <dd className={row.monospace ? "tb-source-monospace" : undefined}>
                <TaskBoardFoldText
                  key={row.value}
                  value={row.value.replace(/\d{4}-\d\d-\d\dT[\d:.]+Z/g, (value) =>
                    formatDate(Date.parse(value), {
                      month: "2-digit",
                      day: "2-digit",
                      hour: "2-digit",
                      minute: "2-digit",
                      hourCycle: "h23",
                    }),
                  )}
                />
              </dd>
            </div>
          ))}
        </dl>
      )}
      {!!links.length && (
        <div>
          <Input
            aria-label={t("detail.searchLinks")}
            placeholder={t("detail.searchLinks")}
            value={linkQuery}
            onChange={(event) => setLinkQuery(event.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            {t("detail.searchResults", { shown: visibleLinks.length, total: links.length })}
          </p>
          <ul className="max-h-64 space-y-1 overflow-auto">
            {visibleLinks.map((link) => {
              const href = safeSourceLink(link.href);
              return (
                <li key={link.id} className="break-words">
                  {href ? (
                    <a
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="underline underline-offset-2"
                    >
                      {link.label}
                    </a>
                  ) : (
                    <span>{link.label}</span>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </section>
  );
}

type FileCheck =
  | { status: "idle" }
  | { status: "checking" }
  | { status: "done"; state: FileState }
  | { status: "error"; error: FileStateError };

function FilePath({
  file,
  hostId,
  nickname,
  sessionId,
}: {
  file: ReturnType<typeof boardFiles>[number];
  hostId?: string;
  nickname?: string;
  sessionId?: string;
}) {
  const [result, setResult] = useState<"idle" | "copied" | "failed">("idle");
  const [check, setCheck] = useState<FileCheck>({ status: "idle" });
  const [viewing, setViewing] = useState(false);
  const modal = useBoardModal();
  // Checked only on click: one host stat, plus a Git lookup when the file is missing.
  const checkFile = async (id: string) => {
    setCheck({ status: "checking" });
    try {
      setCheck({ status: "done", state: await fetchFileState(id, file.path) });
    } catch (error) {
      setCheck({
        status: "error",
        error:
          error instanceof FileStateError
            ? error
            : new FileStateError("failed", error instanceof Error ? error.message : ""),
      });
    }
  };
  useEffect(() => {
    if (result !== "copied") return;
    const timer = setTimeout(() => setResult("idle"), 1500);
    return () => clearTimeout(timer);
  }, [result]);
  const host = file.host ?? t("tag.unknownHost");
  return (
    <div className="tb-file-row">
      <button
        type="button"
        className={`tb-file ${result}`}
        title={`${host}:${file.path}`}
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(`${host}:${file.path}`);
            setResult("copied");
          } catch {
            setResult("failed");
          }
        }}
      >
        <FileText size={13} />
        <span className="tb-file-kind">{file.kind}</span>
        <span className="tb-file-name">{file.name}</span>
        <span className="tb-file-host" title={host}>
          {nickname || host}
        </span>
        {file.old
          ? file.version && <small>{file.version}</small>
          : file.showExt && <small>{file.ext}</small>}
        {result === "copied" ? <Check size={13} /> : <Copy size={13} />}
        <span role="status">
          {t(
            result === "copied"
              ? "visual.copied"
              : result === "failed"
                ? "visual.copyFailed"
                : "detail.copyHostPath",
          )}
        </span>
      </button>
      {hostId && (
        <span className="tb-file-state">
          <button
            type="button"
            className="tb-file-check"
            disabled={check.status === "checking"}
            onClick={() => void checkFile(hostId)}
          >
            {t("file.open")}
          </button>
          <FileCheckResult
            check={check}
            sessionId={sessionId}
            path={file.path}
            onView={() => {
              setViewing(true);
              modal.open();
            }}
          />
        </span>
      )}
      {viewing && hostId && modal.visible && (
        <FileViewDialog
          hostId={hostId}
          path={file.path}
          name={file.name}
          onClose={() => {
            setViewing(false);
            modal.close();
          }}
        />
      )}
    </div>
  );
}

const shortCommit = (commit: string) => commit.slice(0, 7);

const CHECK_ERROR_TEXT = {
  offline: "file.hostOffline",
  update: "file.hostUpdate",
  failed: "file.checkFailed",
} as const;

function RemovedBy({ state }: { state: Extract<FileState, { state: "removed" }> }) {
  return state.removed_by
    ? t("file.removedBy", {
        commit: shortCommit(state.removed_by.commit),
        subject: state.removed_by.subject,
      })
    : t("file.removedUncommitted");
}

function FileCheckResult({
  check,
  sessionId,
  path,
  onView,
}: {
  check: FileCheck;
  sessionId?: string;
  path: string;
  onView: () => void;
}) {
  if (check.status === "idle") return null;
  if (check.status === "checking") return <span role="status">{t("file.checking")}</span>;
  if (check.status === "error") {
    return (
      <span role="status" className="tb-file-error">
        {t(CHECK_ERROR_TEXT[check.error.kind], { message: check.error.message })}
      </span>
    );
  }
  const { state } = check;
  if (state.state === "present" && state.type !== "file") {
    return <span role="status">{t("file.notAFile")}</span>;
  }
  if (state.state === "present") {
    return (
      <>
        <span role="status">{t("file.present")}</span>
        {sessionId ? (
          <Link
            {...boardExitProps()}
            to={`/c/${encodeURIComponent(sessionId)}?${new URLSearchParams({ file: path })}`}
          >
            {t("detail.openFileInPanel")}
          </Link>
        ) : (
          <button type="button" className="tb-file-check" onClick={onView}>
            {t("file.view")}
          </button>
        )}
      </>
    );
  }
  if (state.state === "removed") {
    return (
      <>
        <span className="tb-file-removed">{t("file.removed")}</span>
        <span role="status">
          <RemovedBy state={state} />
        </span>
        <button type="button" className="tb-file-check" onClick={onView}>
          {t("file.viewVersion", { commit: shortCommit(state.version.commit) })}
        </button>
      </>
    );
  }
  return (
    <>
      <span className="tb-file-removed">{t("file.removed")}</span>
      <span role="status">{t(`file.gone.${state.reason}`)}</span>
    </>
  );
}

type FileRead =
  | { status: "loading" }
  | { status: "done"; state: FileState }
  | { status: "error"; message: string };

/** Read-only view of a file, or of its last version in Git when it was removed. */
function FileViewDialog({
  hostId,
  path,
  name,
  onClose,
}: {
  hostId: string;
  path: string;
  name: string;
  onClose: () => void;
}) {
  const [read, setRead] = useState<FileRead>({ status: "loading" });
  useEffect(() => {
    const controller = new AbortController();
    fetchFileState(hostId, path, { content: true, signal: controller.signal }).then(
      (state) => setRead({ status: "done", state }),
      (error: unknown) => {
        if (!controller.signal.aborted) {
          setRead({ status: "error", message: error instanceof Error ? error.message : "" });
        }
      },
    );
    return () => controller.abort();
  }, [hostId, path]);
  const state = read.status === "done" ? read.state : undefined;
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        className="max-h-[90dvh] overflow-y-auto sm:max-w-4xl"
        aria-describedby={undefined}
      >
        <DialogHeader>
          <DialogTitle>{name}</DialogTitle>
        </DialogHeader>
        <p className="tb-file-view-path">{path}</p>
        {read.status === "loading" && <p role="status">{t("file.checking")}</p>}
        {read.status === "error" && (
          <p role="status" className="tb-file-error">
            {t("file.checkFailed", { message: read.message })}
          </p>
        )}
        {state?.state === "removed" && (
          <p className="tb-file-banner" role="note">
            {t("file.versionBanner", { commit: shortCommit(state.version.commit) })}{" "}
            <RemovedBy state={state} />
          </p>
        )}
        {state?.state === "gone" && <p role="status">{t(`file.gone.${state.reason}`)}</p>}
        {state && state.state !== "gone" && <FileBody state={state} />}
      </DialogContent>
    </Dialog>
  );
}

function FileBody({ state }: { state: FileState }) {
  if (state.truncated) return <p className="text-muted-foreground">{t("file.tooLarge")}</p>;
  if (state.binary) return <p className="text-muted-foreground">{t("file.binary")}</p>;
  if (state.content === undefined) return null;
  return <pre className="tb-file-view">{state.content}</pre>;
}
