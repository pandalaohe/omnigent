import { ChevronRightIcon } from "lucide-react";
import { useMemo, useState } from "react";
import {
  formatDocBytes,
  formatDocTime,
  resolveDocFilters,
  type DocFileEntry,
  type DocJumpTarget,
} from "./taskBoardDocumentsData";
import type { DocsTodaySummary } from "./taskBoardOverviewData";
import type { BoardPreferences } from "./taskBoardPreferences";
import { t } from "./taskBoardText";

const TODAY_KINDS = ["all", "html", "md", "image"] as const;
type TodayKind = (typeof TODAY_KINDS)[number];

export interface TaskBoardDocumentsTodayProps {
  docsToday?: DocsTodaySummary;
  preferences: BoardPreferences;
  onOpenDocuments?: (target?: DocJumpTarget) => void;
}

export function TaskBoardDocumentsToday({
  docsToday,
  preferences,
  onOpenDocuments,
}: TaskBoardDocumentsTodayProps) {
  const [kindFilter, setKindFilter] = useState<TodayKind>("all");

  const summary: DocsTodaySummary = docsToday ?? {
    n: 0,
    by_kind: { html: 0, md: 0, image: 0, pdf: 0, other: 0 },
    rows: [],
  };

  const quickPresets = useMemo(
    () => resolveDocFilters(preferences.docFilters).slice(0, 2),
    [preferences.docFilters],
  );

  const visibleRows = useMemo(() => {
    const filtered =
      kindFilter === "all" ? summary.rows : summary.rows.filter((file) => file.kind === kindFilter);
    return filtered.slice(0, 6);
  }, [summary.rows, kindFilter]);

  function openFile(file: DocFileEntry) {
    if (!onOpenDocuments) return;
    onOpenDocuments({
      projectKey: file.project_key,
      groupId: file.group_id,
      sourceId: file.source_id,
      uid: file.uid,
      fileId: file.id,
      time: "today",
    });
  }

  return (
    <section className="tb-ov-docs" aria-label={t("docs.today.title")}>
      <header className="tb-ov-docs-hdr">
        <div className="tb-ov-docs-title">
          <h3>{t("docs.today.title")}</h3>
          <span className="tb-docs-tree-count">{summary.n}</span>
        </div>

        <div className="tb-ov-docs-controls">
          <div className="tb-docs-chip-row" role="group" aria-label={t("docs.today.title")}>
            {TODAY_KINDS.map((kind) => {
              const count = kind === "all" ? summary.n : (summary.by_kind[kind] ?? 0);
              const active = kindFilter === kind;
              return (
                <button
                  key={kind}
                  type="button"
                  className={`tb-docs-chip${active ? " is-active" : ""}`}
                  aria-pressed={active}
                  onClick={() => setKindFilter(kind)}
                >
                  {t(`docs.list.kind.${kind}`)} {count}
                </button>
              );
            })}
          </div>

          {onOpenDocuments && (
            <button
              type="button"
              className="tb-docs-link-btn inline-flex items-center gap-0.5"
              onClick={() => onOpenDocuments({ time: "today" })}
            >
              <span>{t("docs.today.allDocs")}</span>
              <ChevronRightIcon size={13} />
            </button>
          )}
        </div>
      </header>

      {quickPresets.length > 0 && onOpenDocuments && (
        <div className="tb-ov-docs-presets">
          {quickPresets.map((preset) => (
            <button
              key={preset.id}
              type="button"
              className="tb-docs-chip"
              onClick={() =>
                onOpenDocuments({
                  preset,
                  time: "7d",
                })
              }
            >
              {preset.name}
            </button>
          ))}
        </div>
      )}

      {visibleRows.length === 0 ? (
        <p className="tb-ov-docs-empty">{t("docs.today.emptyToday")}</p>
      ) : (
        <div className="tb-ov-docs-rows">
          {visibleRows.map((file) => {
            return (
              <button
                key={file.id}
                type="button"
                className="tb-ov-docs-row"
                onClick={() => openFile(file)}
              >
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
          })}
        </div>
      )}
    </section>
  );
}
