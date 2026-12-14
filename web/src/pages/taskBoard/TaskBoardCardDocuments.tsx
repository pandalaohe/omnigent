import { useQueries } from "@tanstack/react-query";
import { ChevronRightIcon } from "lucide-react";
import type { ReactNode } from "react";
import type { BoardTask } from "./taskBoardData";
import {
  taskDocumentsQuery,
  formatDocBytes,
  formatDocTime,
  useTaskDocuments,
  type DocFileEntry,
  type DocJumpTarget,
} from "./taskBoardDocumentsData";
import { t } from "./taskBoardText";
import { useBoardReadScope } from "./taskBoardRead";

const CARD_FILES_LIMIT = 5;

function taskSourceId(task: BoardTask): string {
  const src = task["omnigent.ai:source"];
  return typeof src === "string" ? src : "";
}

function taskProjectKey(task: BoardTask): string | undefined {
  const proj = task["omnigent.ai:project"];
  return typeof proj === "string" && proj.trim() ? proj : undefined;
}

function taskGroupId(task: BoardTask): string | undefined {
  const gid = task["omnigent.ai:groupId"];
  if (typeof gid === "string") return gid;
  const grp = task["omnigent.ai:group"];
  if (grp && typeof grp === "object" && "id" in grp && typeof grp.id === "string") {
    return grp.id;
  }
  return undefined;
}

function taskKeyLabel(task: BoardTask): string | null {
  const key = task["omnigent.ai:key"];
  return typeof key === "string" && key.trim() ? key : null;
}

function jumpTargetForTask(task: BoardTask, file?: DocFileEntry): DocJumpTarget {
  const sourceId = taskSourceId(task);
  return {
    projectKey: file?.project_key ?? taskProjectKey(task),
    groupId: file?.group_id ?? taskGroupId(task),
    sourceId,
    uid: task.uid,
    fileId: file?.id,
    time: "all",
  };
}

function CardDocRow({ file, onClick }: { file: DocFileEntry; onClick: () => void }) {
  return (
    <button type="button" className="tb-card-docs-item" onClick={onClick}>
      <span className={`tb-docs-kind-badge tb-docs-kind-badge--${file.kind}`}>
        {file.ext || file.kind}
      </span>
      <span className="tb-docs-file-name" title={file.path}>
        {file.name}
      </span>
      <span className="tb-docs-file-meta">
        {file.host && <code>{file.host}</code>}
        <span>{formatDocBytes(file.size)}</span>
        {file.modified && <time>{formatDocTime(file.modified)}</time>}
      </span>
    </button>
  );
}

export function TaskCardDocumentsBlock({
  task,
  fallback,
  onOpenDocuments,
}: {
  task: BoardTask;
  fallback: ReactNode;
  onOpenDocuments?: (target: DocJumpTarget) => void;
}) {
  const sourceId = taskSourceId(task);
  const filesQuery = useTaskDocuments(
    sourceId || null,
    task.uid || null,
    Boolean(onOpenDocuments && sourceId && task.uid),
  );

  const files = filesQuery.data?.files ?? [];
  if (!onOpenDocuments || files.length === 0) {
    return fallback;
  }

  return (
    <section className="tb-card-docs" aria-label={t("docs.card.title")}>
      <header className="tb-card-docs-hdr">
        <h3>
          {t("docs.card.title")} <span className="tb-docs-tree-count">{files.length}</span>
        </h3>
        {onOpenDocuments && (
          <button
            type="button"
            className="tb-docs-link-btn inline-flex items-center gap-0.5"
            onClick={() => onOpenDocuments(jumpTargetForTask(task))}
          >
            <span>{t("docs.card.viewAll", { count: files.length })}</span>
            <ChevronRightIcon size={13} />
          </button>
        )}
      </header>
      <div className="tb-card-docs-list">
        {files.slice(0, CARD_FILES_LIMIT).map((file) => (
          <CardDocRow
            key={file.id}
            file={file}
            onClick={() => onOpenDocuments(jumpTargetForTask(task, file))}
          />
        ))}
      </div>
    </section>
  );
}

export function TaskSessionDocumentsBlock({
  tasks,
  onOpenDocuments,
}: {
  tasks: BoardTask[];
  onOpenDocuments?: (target: DocJumpTarget) => void;
}) {
  const readScope = useBoardReadScope();
  const boundTasks = onOpenDocuments
    ? tasks.filter((task) => taskSourceId(task) && task.uid).slice(0, 10)
    : [];

  const queries = useQueries({
    queries: boundTasks.map((task) => taskDocumentsQuery(readScope, taskSourceId(task), task.uid)),
  });

  const groups = boundTasks
    .map((task, idx) => ({
      task,
      files: queries[idx]?.data?.files ?? [],
    }))
    .filter((entry) => entry.files.length > 0);

  if (!onOpenDocuments || groups.length === 0) return null;

  const totalFiles = groups.reduce((acc, g) => acc + g.files.length, 0);

  return (
    <section className="tb-card-docs" aria-label={t("docs.card.title")}>
      <header className="tb-card-docs-hdr">
        <h3>
          {t("docs.card.title")} <span className="tb-docs-tree-count">{totalFiles}</span>
        </h3>
      </header>

      {groups.map(({ task, files }) => {
        const key = taskKeyLabel(task);
        return (
          <div key={`${taskSourceId(task)}:${task.uid}`} className="tb-card-docs-task-group">
            <div className="tb-card-docs-task-hdr">
              <span className="truncate">
                {key ? <code>{key}</code> : null} {task.title || task.uid}
              </span>
              {onOpenDocuments && (
                <button
                  type="button"
                  className="tb-docs-link-btn inline-flex items-center gap-0.5 shrink-0"
                  onClick={() => onOpenDocuments(jumpTargetForTask(task))}
                >
                  <span>
                    {key
                      ? t("docs.card.viewTaskDocs", { key, count: files.length })
                      : t("docs.card.viewTaskDocsNoKey", { count: files.length })}
                  </span>
                  <ChevronRightIcon size={13} />
                </button>
              )}
            </div>
            <div className="tb-card-docs-list">
              {files.slice(0, CARD_FILES_LIMIT).map((file) => (
                <CardDocRow
                  key={file.id}
                  file={file}
                  onClick={() => onOpenDocuments(jumpTargetForTask(task, file))}
                />
              ))}
            </div>
          </div>
        );
      })}
    </section>
  );
}
