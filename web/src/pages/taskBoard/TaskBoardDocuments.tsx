import { useCallback, useContext, useEffect, useMemo, useState, type CSSProperties } from "react";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  FilterIcon,
  FolderTreeIcon,
  PlusIcon,
  XIcon,
} from "lucide-react";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { PaneResizeHandle } from "@/components/PaneResizeHandle";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import type { BoardTask } from "./taskBoardData";
import {
  DOC_FILTER_DEBOUNCE_MS,
  docTimeSinceIso,
  formatDocBytes,
  formatDocTime,
  resolveDocFilters,
  splitDocKey,
  useDocScopeTasks,
  useTaskDocuments,
  useDocTaskFiles,
  useDocTreeProjects,
  useDocTreeSeries,
  type DocFileEntry,
  type DocJumpTarget,
  type DocListFilters,
  type DocScope,
  type DocSortOrder,
  type DocTaskRow,
  type DocTreeProject,
  type DocTreeSeries,
} from "./taskBoardDocumentsData";
import type { BoardSession } from "./taskBoardNative";
import {
  DOC_FILTER_LIMIT,
  docFilterKinds,
  docFilterTimes,
  type BoardDocFilter,
  type BoardPreferenceChange,
  type BoardPreferences,
  type DocFilterKind,
  type DocFilterTime,
} from "./taskBoardPreferences";
import { useBoardTabState } from "./taskBoardTabState";
import { BoardLayers, useBoardModal } from "./taskBoardLayers";
import { t } from "./taskBoardText";
import { useTaskBoardPaneWidth } from "./useTaskBoardPaneWidth";
import { TaskBoardDocumentsViewer } from "./TaskBoardDocumentsViewer";
import "./taskBoardDocuments.css";

interface DocsTabState {
  scope: DocScope;
  projectName?: string;
  seriesName?: string;
  q: string;
  suffix: string;
  kind: DocFilterKind;
  time: DocFilterTime;
  presetId: string | null;
  sort: DocSortOrder;
  openTaskKey: string | null;
  expandedProjects: Record<string, boolean>;
  endedSeriesOpen: Record<string, boolean>;
  endedTasksOpen: boolean;
}

const INITIAL_DOCS_TAB_STATE: DocsTabState = {
  scope: { kind: "all" },
  q: "",
  suffix: "",
  kind: "all",
  time: "7d",
  presetId: null,
  sort: "modified",
  openTaskKey: null,
  expandedProjects: {},
  endedSeriesOpen: {},
  endedTasksOpen: false,
};

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia(query).matches
      : false,
  );
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const onChange = () => setMatches(mql.matches);
    onChange();
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, [query]);
  return matches;
}

function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const id = window.setTimeout(() => setDebounced(value), delayMs);
    return () => window.clearTimeout(id);
  }, [value, delayMs]);
  return debounced;
}

function taskKeyOf(task: Pick<DocTaskRow, "source_id" | "uid">): string {
  return `${task.source_id}:${task.uid}`;
}

function formatKindLabel(kind: DocFilterKind): string {
  return t(`docs.list.kind.${kind}`);
}

function formatTimeLabel(time: DocFilterTime): string {
  return t(`docs.list.time.${time}`);
}

function DocsListRetry({
  continuation,
  restart,
}: {
  continuation: boolean;
  restart: () => Promise<void>;
}) {
  return (
    <div className="tb-docs-list-msg tb-docs-list-msg--err" role="alert">
      <span>{t(continuation ? "docs.list.continuationFailed" : "docs.list.failed")}</span>
      <Button type="button" variant="ghost" size="sm" onClick={() => void restart()}>
        {t("docs.viewer.retry")}
      </Button>
    </div>
  );
}

function TreeProjectBranch({
  project,
  expanded,
  endedOpen,
  scope,
  revealGroup,
  onRevealGroup,
  onToggleExpand,
  onToggleEndedOpen,
  onSelectProject,
  onSelectSeries,
}: {
  project: DocTreeProject;
  expanded: boolean;
  endedOpen: boolean;
  scope: DocScope;
  revealGroup?: string;
  onRevealGroup: () => void;
  onToggleExpand: () => void;
  onToggleEndedOpen: (open: boolean) => void;
  onSelectProject: () => void;
  onSelectSeries: (series: DocTreeSeries) => void;
}) {
  const seriesQuery = useDocTreeSeries(project.project, expanded);
  const projectSelected = scope.kind === "project" && scope.project === project.project;
  const projectLabel = project.name || project.project;

  const { activeSeries, endedSeries, unassigned } = useMemo(() => {
    const list = seriesQuery.data?.series ?? [];
    const active: DocTreeSeries[] = [];
    const ended: DocTreeSeries[] = [];
    let none: DocTreeSeries | null = null;
    for (const s of list) {
      if (s.group === "") {
        none = s;
      } else if (s.active) {
        active.push(s);
      } else {
        ended.push(s);
      }
    }
    return { activeSeries: active, endedSeries: ended, unassigned: none };
  }, [seriesQuery.data?.series]);

  useEffect(() => {
    if (revealGroup !== undefined && seriesQuery.isSuccess) {
      if (endedSeries.some((series) => series.group === revealGroup)) onToggleEndedOpen(true);
      onRevealGroup();
    }
  }, [revealGroup, seriesQuery.isSuccess, endedSeries, onToggleEndedOpen, onRevealGroup]);

  const endedFilesTotal = useMemo(
    () => endedSeries.reduce((acc, item) => acc + item.files, 0),
    [endedSeries],
  );

  return (
    <div className="tb-docs-tree-proj">
      <div className={`tb-docs-tree-row${projectSelected ? " is-active" : ""}`}>
        <button
          type="button"
          className="tb-docs-tree-btn"
          aria-expanded={expanded}
          onClick={() => {
            onSelectProject();
            onToggleExpand();
          }}
        >
          <span className="tb-docs-tree-chev" aria-hidden="true">
            {expanded ? <ChevronDownIcon size={13} /> : <ChevronRightIcon size={13} />}
          </span>
          <span className="tb-docs-tree-name">{projectLabel}</span>
          <span className="tb-docs-tree-meta">
            {project.hosts
              .filter((h) => h.host.trim() !== "")
              .slice(0, 2)
              .map((h) => (
                <span key={h.host} className="tb-docs-host-chip">
                  {h.host}
                </span>
              ))}
            <span className="tb-docs-tree-count">{project.n}</span>
          </span>
        </button>
      </div>

      {expanded && (
        <div className="tb-docs-tree-children">
          {seriesQuery.isPending && (
            <div className="tb-docs-tree-hint">{t("docs.tree.loading")}</div>
          )}
          {seriesQuery.isError && <div className="tb-docs-tree-hint">{t("docs.tree.failed")}</div>}
          {activeSeries.map((s) => {
            const active =
              scope.kind === "series" &&
              scope.project === project.project &&
              scope.group === s.group;
            return (
              <button
                key={s.group}
                type="button"
                className={`tb-docs-tree-series${active ? " is-active" : ""}`}
                onClick={() => onSelectSeries(s)}
              >
                <span className="tb-docs-series-code">{s.group}</span>
                <span className="tb-docs-series-name">{s.name || s.group}</span>
                <span className="tb-docs-tree-count">{s.tasks}</span>
              </button>
            );
          })}

          {endedSeries.length > 0 && (
            <details
              className="tb-docs-tree-ended"
              open={endedOpen}
              onToggle={(e) => onToggleEndedOpen(e.currentTarget.open)}
            >
              <summary>
                {t("docs.tree.endedSeries", {
                  tasks: endedSeries.length,
                  files: endedFilesTotal,
                })}
              </summary>
              <div className="tb-docs-tree-ended-list">
                {endedSeries.map((s) => {
                  const active =
                    scope.kind === "series" &&
                    scope.project === project.project &&
                    scope.group === s.group;
                  return (
                    <button
                      key={s.group}
                      type="button"
                      className={`tb-docs-tree-series tb-docs-tree-series--ended${active ? " is-active" : ""}`}
                      onClick={() => onSelectSeries(s)}
                    >
                      <span className="tb-docs-series-code">{s.group}</span>
                      <span className="tb-docs-series-name">{s.name || s.group}</span>
                      <span className="tb-docs-tree-count">{s.tasks}</span>
                    </button>
                  );
                })}
              </div>
            </details>
          )}

          {unassigned && (
            <button
              type="button"
              className={`tb-docs-tree-series${
                scope.kind === "series" && scope.project === project.project && scope.group === ""
                  ? " is-active"
                  : ""
              }`}
              onClick={() => onSelectSeries(unassigned)}
            >
              <span className="tb-docs-series-name">{t("docs.tree.unassigned")}</span>
              <span className="tb-docs-tree-count">{unassigned.tasks}</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function DocTaskFilesPanel({
  task,
  within,
  filters,
  onChangeSort,
  selectedFileId,
  onSelectFile,
  jumpFileId,
  onOpenTask,
  onOpenHistory,
}: {
  task: DocTaskRow;
  within: DocScope;
  filters: DocListFilters;
  onChangeSort: (next: DocSortOrder) => void;
  selectedFileId: string | null;
  onSelectFile: (file: DocFileEntry, task: DocTaskRow) => void;
  jumpFileId: string | null;
  onOpenTask: (sourceId: string, uid: string) => void;
  onOpenHistory: (task: DocTaskRow) => void;
}) {
  const filesQuery = useDocTaskFiles(
    task.source_id,
    task.uid,
    task.outside_window ? undefined : within,
    filters,
  );

  const matchingFile = filesQuery.data?.files.find((file) => file.id === jumpFileId);
  const jumpFilesQuery = useTaskDocuments(
    task.source_id,
    task.uid,
    Boolean(jumpFileId && filesQuery.isSuccess && !matchingFile),
  );
  const jumpFile =
    matchingFile ?? jumpFilesQuery.data?.files.find((file) => file.id === jumpFileId);
  useEffect(() => {
    if (jumpFile) onSelectFile(jumpFile, task);
  }, [jumpFile, onSelectFile, task]);

  return (
    <div className="tb-docs-tfiles">
      <div className="tb-docs-tfiles-bar">
        <div className="tb-docs-sort" role="group" aria-label={t("docs.list.sort")}>
          <button
            type="button"
            className={filters.sort === "modified" ? "is-active" : undefined}
            aria-pressed={filters.sort === "modified"}
            onClick={() => onChangeSort("modified")}
          >
            {t("docs.list.sortUpdated")}
          </button>
          <button
            type="button"
            className={filters.sort === "name" ? "is-active" : undefined}
            aria-pressed={filters.sort === "name"}
            onClick={() => onChangeSort("name")}
          >
            {t("docs.list.sortName")}
          </button>
        </div>

        <div className="tb-docs-tfiles-links">
          <button
            type="button"
            className="tb-docs-link-btn"
            onClick={() => onOpenTask(task.source_id, task.uid)}
          >
            {t("docs.list.openTaskCard")}
          </button>
          <button type="button" className="tb-docs-link-btn" onClick={() => onOpenHistory(task)}>
            {t("docs.list.searchHistory")}
          </button>
        </div>
      </div>

      {filesQuery.isPending && (
        <div className="tb-docs-tfiles-msg">{t("docs.list.filesLoading")}</div>
      )}
      {filesQuery.isError && (
        <div className="tb-docs-tfiles-msg tb-docs-tfiles-msg--err">
          {t("docs.list.filesFailed")}
        </div>
      )}
      {filesQuery.data && filesQuery.data.files.length === 0 && (
        <div className="tb-docs-tfiles-msg">{t("docs.list.filesEmpty")}</div>
      )}
      {filesQuery.data && filesQuery.data.files.length > 0 && (
        <ul className="tb-docs-file-list">
          {filesQuery.data.files.map((file) => {
            const active = selectedFileId === file.id;
            return (
              <li key={file.id}>
                <button
                  type="button"
                  className={`tb-docs-file-row${active ? " is-active" : ""}`}
                  aria-current={active ? "true" : undefined}
                  onClick={() => onSelectFile(file, task)}
                >
                  <span className={`tb-docs-kind-badge tb-docs-kind-badge--${file.kind}`}>
                    {file.ext || file.kind}
                  </span>
                  <span className="tb-docs-file-name" title={file.path}>
                    {file.name}
                  </span>
                  {file.old && <span className="tb-docs-tag">{t("docs.list.old")}</span>}
                  <span className="tb-docs-file-meta">
                    {file.host && <code>{file.host}</code>}
                    <span>{formatDocBytes(file.size)}</span>
                    {file.modified && <time>{formatDocTime(file.modified)}</time>}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function DocTaskAccordionRow({
  task,
  isOpen,
  onToggle,
  within,
  filters,
  onChangeSort,
  selectedFileId,
  onSelectFile,
  jumpFileId,
  onOpenTask,
  onOpenHistory,
}: {
  task: DocTaskRow;
  isOpen: boolean;
  onToggle: () => void;
  within: DocScope;
  filters: DocListFilters;
  onChangeSort: (next: DocSortOrder) => void;
  selectedFileId: string | null;
  onSelectFile: (file: DocFileEntry, task: DocTaskRow) => void;
  jumpFileId: string | null;
  onOpenTask: (sourceId: string, uid: string) => void;
  onOpenHistory: (task: DocTaskRow) => void;
}) {
  const taskKey = splitDocKey(task.key);
  return (
    <div className={`tb-docs-task${isOpen ? " is-open" : ""}`}>
      <button type="button" className="tb-docs-task-hdr" aria-expanded={isOpen} onClick={onToggle}>
        <span className="tb-docs-tree-chev" aria-hidden="true">
          {isOpen ? <ChevronDownIcon size={14} /> : <ChevronRightIcon size={14} />}
        </span>
        <code className="tb-docs-task-key">
          {taskKey ? (
            <>
              <small>{taskKey[0]}</small>
              <strong>{taskKey[1]}</strong>
            </>
          ) : (
            t("docs.list.noTaskKey")
          )}
        </code>
        <span className="tb-docs-task-title">{task.title || task.uid}</span>
        {task.archived && <span className="tb-docs-tag">{t("docs.list.archived")}</span>}
        <span className="tb-docs-task-meta">
          <span>{task.n}</span>
          {task.last && <time>{formatDocTime(task.last)}</time>}
        </span>
      </button>

      {isOpen && (
        <DocTaskFilesPanel
          task={task}
          within={within}
          filters={filters}
          onChangeSort={onChangeSort}
          selectedFileId={selectedFileId}
          onSelectFile={onSelectFile}
          jumpFileId={jumpFileId}
          onOpenTask={onOpenTask}
          onOpenHistory={onOpenHistory}
        />
      )}
    </div>
  );
}

export interface TaskBoardDocumentsProps {
  sessions: BoardSession[];
  hosts: SystemStatusHost[];
  preferences: BoardPreferences;
  updatePreferences: (change: BoardPreferenceChange) => Promise<boolean> | boolean;
  jumpTarget?: DocJumpTarget | null;
  onConsumeJump?: () => void;
  onOpenTask: (target: { source: string; uid: string } | BoardTask) => void;
  onOpenSession: (sessionId: string) => void;
  onOpenHistory: (filter: { project?: string; group?: string; query?: string }) => void;
}

export function TaskBoardDocuments({
  sessions,
  hosts,
  preferences,
  updatePreferences,
  jumpTarget,
  onConsumeJump,
  onOpenTask,
  onOpenSession,
  onOpenHistory,
}: TaskBoardDocumentsProps) {
  const isCompactTree = useMediaQuery("(max-width: 1179px)");
  const isMobileSheet = useMediaQuery("(max-width: 719px)");
  const [treeOpen, setTreeOpen] = useState(false);

  const [tabState, setTabState] = useBoardTabState<DocsTabState>(
    "documents",
    INITIAL_DOCS_TAB_STATE,
  );
  const {
    scope,
    projectName,
    seriesName,
    q,
    suffix,
    kind,
    time,
    presetId,
    sort,
    openTaskKey,
    expandedProjects,
    endedSeriesOpen,
    endedTasksOpen,
  } = tabState;

  const [selectedDoc, setSelectedDoc] = useState<{
    file: DocFileEntry;
    taskTitle?: string;
    taskKey?: string | null;
  } | null>(null);
  const layers = useContext(BoardLayers);
  const mobileViewerOpen =
    selectedDoc !== null && layers?.top?.kind === "sheet" && layers.top.id === "documents";
  const openMobileViewer = layers?.openLayer;
  const closeMobileViewer = layers?.closeTop;

  const [filtersOpen, setFiltersOpen] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saveName, setSaveName] = useState("");
  const modal = useBoardModal();

  const [focusTask, setFocusTask] = useState<{ sourceId: string; uid: string } | null>(null);
  const [jumpFileId, setJumpFileId] = useState<string | null>(null);
  const [revealClosedTask, setRevealClosedTask] = useState(false);
  const [revealSeries, setRevealSeries] = useState<{ project: string; group: string } | null>(null);
  const consumeSeriesReveal = useCallback(() => setRevealSeries(null), []);

  const savedFilters = useMemo(
    () => resolveDocFilters(preferences.docFilters),
    [preferences.docFilters],
  );
  const activePreset = useMemo(
    () => (presetId ? (savedFilters.find((f) => f.id === presetId) ?? null) : null),
    [presetId, savedFilters],
  );

  const debouncedQ = useDebouncedValue(q, DOC_FILTER_DEBOUNCE_MS);
  const debouncedSuffix = useDebouncedValue(suffix, DOC_FILTER_DEBOUNCE_MS);

  // The server binds each continuation cursor to the first page's cutoff.
  const searchFilters = useMemo(
    () => ({
      q: debouncedQ,
      suffix: debouncedSuffix,
      kind,
      since: docTimeSinceIso(time),
    }),
    [debouncedQ, debouncedSuffix, kind, time],
  );
  const activeFilters: DocListFilters = { ...searchFilters, sort };

  useEffect(() => {
    if (!jumpTarget) return;
    setTabState((prev) => {
      const nextExpanded = { ...prev.expandedProjects };
      let nextScope: DocScope = { kind: "all" };
      if (jumpTarget.projectKey && jumpTarget.groupId !== undefined) {
        nextExpanded[jumpTarget.projectKey] = true;
        nextScope = { kind: "series", project: jumpTarget.projectKey, group: jumpTarget.groupId };
      } else if (jumpTarget.projectKey) {
        nextExpanded[jumpTarget.projectKey] = true;
        nextScope = { kind: "project", project: jumpTarget.projectKey };
      }
      const nextOpenKey =
        jumpTarget.sourceId && jumpTarget.uid ? `${jumpTarget.sourceId}:${jumpTarget.uid}` : null;
      return {
        ...prev,
        scope: nextScope,
        projectName: undefined,
        seriesName: undefined,
        q: jumpTarget.preset?.q ?? "",
        suffix: jumpTarget.preset?.suffix ?? "",
        kind: jumpTarget.preset?.kind ?? "all",
        time: jumpTarget.time ?? jumpTarget.preset?.time ?? "7d",
        presetId: jumpTarget.preset?.id ?? null,
        openTaskKey: nextOpenKey,
        expandedProjects: nextExpanded,
        endedTasksOpen: Boolean(jumpTarget.closed),
      };
    });
    if (jumpTarget.sourceId && jumpTarget.uid) {
      setFocusTask({ sourceId: jumpTarget.sourceId, uid: jumpTarget.uid });
      setRevealClosedTask(!jumpTarget.closed);
    } else {
      setFocusTask(null);
      setRevealClosedTask(false);
    }
    setRevealSeries(
      jumpTarget.projectKey && jumpTarget.groupId
        ? { project: jumpTarget.projectKey, group: jumpTarget.groupId }
        : null,
    );
    setJumpFileId(jumpTarget.fileId ?? null);
    onConsumeJump?.();
  }, [jumpTarget, onConsumeJump, setTabState]);

  const { container: paneContainerRef, resize: treeResize } = useTaskBoardPaneWidth("documents");
  const layoutStyle = useMemo(
    () => ({ "--tb-docs-tree-width": `${treeResize.width}px` }) as CSSProperties,
    [treeResize.width],
  );

  const treeRootQuery = useDocTreeProjects();

  const openTasksQuery = useDocScopeTasks(scope, searchFilters, false, focusTask);
  const closedTasksQuery = useDocScopeTasks(scope, searchFilters, true, focusTask, endedTasksOpen);

  const openTasks = useMemo(
    () => openTasksQuery.data?.pages.flatMap((p) => p.tasks) ?? [],
    [openTasksQuery.data],
  );
  const closedTasks = useMemo(
    () => closedTasksQuery.data?.pages.flatMap((p) => p.tasks) ?? [],
    [closedTasksQuery.data],
  );

  useEffect(() => {
    if (!focusTask || !revealClosedTask || !openTasksQuery.data) return;
    setRevealClosedTask(false);
    const foundInOpen = openTasks.some(
      (tk) => tk.source_id === focusTask.sourceId && tk.uid === focusTask.uid,
    );
    if (!foundInOpen) {
      setTabState((prev) => ({ ...prev, endedTasksOpen: true }));
    }
  }, [focusTask, openTasks, openTasksQuery.data, revealClosedTask, setTabState]);
  const focusedTaskKey = focusTask ? `${focusTask.sourceId}:${focusTask.uid}` : null;

  const firstPage = openTasksQuery.data?.pages[0];
  const closedMatched = firstPage?.closed_matched ?? { tasks: 0, files: 0 };
  const totalSummary = firstPage
    ? t("docs.list.summary", {
        tasks: firstPage.matched.tasks + closedMatched.tasks,
        files: firstPage.matched.files + closedMatched.files,
        total: firstPage.scope_files,
      })
    : null;

  const isCapped = Boolean(
    openTasksQuery.data?.pages.some((p) => p.capped) ||
    closedTasksQuery.data?.pages.some((p) => p.capped),
  );

  const handleOpenTaskCard = useCallback(
    (sourceId: string, uid: string) => {
      onOpenTask({ source: sourceId, uid });
    },
    [onOpenTask],
  );

  const handleOpenHistoryForFile = useCallback(
    (file: DocFileEntry, query?: string) => {
      onOpenHistory({
        project: file.project_key || undefined,
        group: file.group_id ?? undefined,
        query,
      });
    },
    [onOpenHistory],
  );

  const handleOpenHistoryForTask = useCallback(
    (task: DocTaskRow) => {
      onOpenHistory({
        project: task.project_key ?? undefined,
        group: task.group_id ?? undefined,
        query: task.key ?? task.title ?? undefined,
      });
    },
    [onOpenHistory],
  );

  const selectFile = useCallback(
    (file: DocFileEntry, task: DocTaskRow) => {
      setJumpFileId(null);
      setSelectedDoc({
        file,
        taskTitle: task.title ?? undefined,
        taskKey: task.key,
      });
      if (isMobileSheet) openMobileViewer?.("sheet", "documents");
    },
    [isMobileSheet, openMobileViewer],
  );

  const applyPreset = useCallback(
    (preset: BoardDocFilter) => {
      setTabState((prev) => ({
        ...prev,
        presetId: preset.id,
        q: preset.q,
        suffix: preset.suffix,
        kind: preset.kind,
        time: preset.time,
      }));
      setFiltersOpen(false);
    },
    [setTabState],
  );

  const clearPreset = useCallback(() => {
    setTabState((prev) => ({
      ...prev,
      presetId: null,
    }));
  }, [setTabState]);

  const deletePreset = useCallback(
    (id: string) => {
      const next = savedFilters.filter((f) => f.id !== id);
      void updatePreferences({ docFilters: next });
      if (presetId === id) {
        setTabState((prev) => ({ ...prev, presetId: null }));
      }
    },
    [savedFilters, updatePreferences, presetId, setTabState],
  );

  const openSaveModal = useCallback(() => {
    setFiltersOpen(false);
    setSaveName("");
    setSaveOpen(true);
    modal.open();
  }, [modal]);

  const closeSaveModal = useCallback(() => {
    modal.close();
    setSaveOpen(false);
  }, [modal]);

  const handleSavePreset = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      const trimmed = saveName.trim();
      if (!trimmed || savedFilters.length >= DOC_FILTER_LIMIT) return;
      const nextFilter: BoardDocFilter = {
        id:
          typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
            ? crypto.randomUUID()
            : `docf-${Date.now()}`,
        name: trimmed,
        q,
        suffix,
        kind,
        time,
      };
      const ok = await updatePreferences({ docFilters: [...savedFilters, nextFilter] });
      if (ok !== false) {
        setTabState((prev) => ({
          ...prev,
          presetId: nextFilter.id,
        }));
        closeSaveModal();
      }
    },
    [saveName, savedFilters, q, suffix, kind, time, updatePreferences, setTabState, closeSaveModal],
  );

  useEffect(() => {
    if (!treeOpen || mobileViewerOpen || saveOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setTreeOpen(false);
      e.stopPropagation();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mobileViewerOpen, treeOpen, saveOpen]);

  const resolvedProjectName = useMemo(() => {
    if (scope.kind === "all") return "";
    if (projectName) return projectName;
    const match = treeRootQuery.data?.projects.find((p) => p.project === scope.project);
    return match?.name || scope.project;
  }, [scope, projectName, treeRootQuery.data?.projects]);

  const scopeHeading =
    scope.kind === "all"
      ? t("docs.list.scopeAll")
      : scope.kind === "project"
        ? resolvedProjectName
        : `${resolvedProjectName} / ${
            scope.group === "" ? t("docs.tree.unassigned") : seriesName || scope.group
          }`;

  const treeNav = (
    <nav
      className={`tb-docs-tree${isCompactTree && treeOpen ? " is-drawer-open" : ""}`}
      aria-label={t("view.documents")}
    >
      <div className="tb-docs-tree-inner">
        <button
          type="button"
          className={`tb-docs-tree-all${scope.kind === "all" ? " is-active" : ""}`}
          onClick={() => {
            setTabState((prev) => ({
              ...prev,
              scope: { kind: "all" },
              projectName: undefined,
              seriesName: undefined,
            }));
            if (isCompactTree) setTreeOpen(false);
          }}
        >
          <span>{t("docs.tree.all")}</span>
          {treeRootQuery.data && (
            <span className="tb-docs-tree-count">{treeRootQuery.data.total}</span>
          )}
        </button>

        {treeRootQuery.isPending && (
          <div className="tb-docs-tree-hint">{t("docs.tree.loading")}</div>
        )}
        {treeRootQuery.isError && <div className="tb-docs-tree-hint">{t("docs.tree.failed")}</div>}
        {treeRootQuery.data && treeRootQuery.data.projects.length === 0 && (
          <div className="tb-docs-tree-hint">{t("docs.tree.empty")}</div>
        )}

        <div className="tb-docs-tree-projects">
          {treeRootQuery.data?.projects.map((proj) => (
            <TreeProjectBranch
              key={proj.project}
              project={proj}
              expanded={Boolean(expandedProjects[proj.project])}
              endedOpen={Boolean(endedSeriesOpen[proj.project])}
              scope={scope}
              revealGroup={revealSeries?.project === proj.project ? revealSeries.group : undefined}
              onRevealGroup={consumeSeriesReveal}
              onToggleExpand={() =>
                setTabState((prev) => ({
                  ...prev,
                  expandedProjects: {
                    ...prev.expandedProjects,
                    [proj.project]: !prev.expandedProjects[proj.project],
                  },
                }))
              }
              onToggleEndedOpen={(open) =>
                setTabState((prev) => ({
                  ...prev,
                  endedSeriesOpen: { ...prev.endedSeriesOpen, [proj.project]: open },
                }))
              }
              onSelectProject={() =>
                setTabState((prev) => ({
                  ...prev,
                  scope: { kind: "project", project: proj.project },
                  projectName: proj.name || proj.project,
                  seriesName: undefined,
                }))
              }
              onSelectSeries={(s) => {
                setTabState((prev) => ({
                  ...prev,
                  scope: {
                    kind: "series",
                    project: proj.project,
                    group: s.group,
                  },
                  projectName: proj.name || proj.project,
                  seriesName: s.group === "" ? t("docs.tree.unassigned") : s.name || s.group,
                }));
                if (isCompactTree) setTreeOpen(false);
              }}
            />
          ))}
        </div>
      </div>
      {!isCompactTree && <PaneResizeHandle resize={treeResize} testId="docs-tree-resize" grip />}
    </nav>
  );

  const modalVisible = saveOpen && modal.visible;
  const presetListCount = savedFilters.length;

  return (
    <div
      ref={paneContainerRef}
      className="tb-docs-layout"
      style={layoutStyle}
      data-testid="task-board-documents"
    >
      {(!isCompactTree || treeOpen) && treeNav}
      {isCompactTree && treeOpen && (
        <div
          className="tb-docs-drawer-backdrop"
          onClick={() => setTreeOpen(false)}
          aria-hidden="true"
        />
      )}

      <section
        className="tb-docs-list"
        aria-label={scopeHeading}
        style={isMobileSheet && mobileViewerOpen ? { visibility: "hidden" } : undefined}
      >
        <header className="tb-docs-lhdr">
          <div className="tb-docs-lhdr-top">
            {isCompactTree && (
              <button
                type="button"
                className="tb-docs-btn tb-docs-tree-toggle"
                aria-expanded={treeOpen}
                onClick={() => setTreeOpen((v) => !v)}
              >
                <FolderTreeIcon size={14} />
                <span>{t("docs.tree.toggle")}</span>
              </button>
            )}
            <h2 className="tb-docs-scope-title">{scopeHeading}</h2>
            {totalSummary && <span className="tb-docs-scope-summary">{totalSummary}</span>}
          </div>

          <div className="tb-docs-filters">
            <div className="tb-docs-inputs">
              <Input
                type="search"
                role="searchbox"
                aria-label={t("docs.list.qLabel")}
                placeholder={t("docs.list.qPlaceholder")}
                value={q}
                onChange={(e) =>
                  setTabState((prev) => ({ ...prev, q: e.target.value, presetId: null }))
                }
                className="tb-docs-input tb-docs-input--q"
              />
              <Input
                type="text"
                aria-label={t("docs.list.suffixLabel")}
                placeholder={t("docs.list.suffixPlaceholder")}
                value={suffix}
                onChange={(e) =>
                  setTabState((prev) => ({ ...prev, suffix: e.target.value, presetId: null }))
                }
                className="tb-docs-input tb-docs-input--suffix"
              />
            </div>

            {activePreset && (
              <span className="tb-docs-preset-chip">
                <span>{activePreset.name}</span>
                <button type="button" aria-label={t("docs.list.clearFilter")} onClick={clearPreset}>
                  <XIcon size={12} />
                </button>
              </span>
            )}

            <div className="tb-docs-chip-row" role="group" aria-label={t("docs.list.kind.all")}>
              {docFilterKinds.map((k) => {
                const active = kind === k;
                return (
                  <button
                    key={k}
                    type="button"
                    className={`tb-docs-chip${active ? " is-active" : ""}`}
                    aria-pressed={active}
                    onClick={() => setTabState((prev) => ({ ...prev, kind: k, presetId: null }))}
                  >
                    {formatKindLabel(k)}
                  </button>
                );
              })}
            </div>

            <div className="tb-docs-chip-row" role="group" aria-label={t("hq.range")}>
              {docFilterTimes.map((tm) => {
                const active = time === tm;
                return (
                  <button
                    key={tm}
                    type="button"
                    className={`tb-docs-chip${active ? " is-active" : ""}`}
                    aria-pressed={active}
                    onClick={() => setTabState((prev) => ({ ...prev, time: tm, presetId: null }))}
                  >
                    {formatTimeLabel(tm)}
                  </button>
                );
              })}
            </div>

            <div className="tb-docs-filter-actions">
              <Popover open={filtersOpen} onOpenChange={setFiltersOpen}>
                <PopoverTrigger asChild>
                  <button type="button" className="tb-docs-btn" aria-expanded={filtersOpen}>
                    <FilterIcon size={13} />
                    <span>{t("docs.list.filtersBtn")}</span>
                  </button>
                </PopoverTrigger>
                <PopoverContent align="end" className="tb-docs-pop w-72 p-2">
                  {savedFilters.length === 0 ? (
                    <p className="tb-docs-pop-empty">{t("docs.list.filtersEmpty")}</p>
                  ) : (
                    <ul className="tb-docs-preset-list">
                      {savedFilters.map((preset) => (
                        <li key={preset.id} className="tb-docs-preset-row">
                          <button
                            type="button"
                            className={`tb-docs-pop-item${presetId === preset.id ? " is-active" : ""}`}
                            onClick={() => applyPreset(preset)}
                          >
                            <span>{preset.name}</span>
                            <span className="tb-docs-preset-meta">
                              {t("docs.list.presetSummary", {
                                kind: formatKindLabel(preset.kind ?? "all"),
                                time: formatTimeLabel(preset.time ?? "7d"),
                              })}
                            </span>
                          </button>
                          <button
                            type="button"
                            className="tb-docs-preset-del"
                            aria-label={t("docs.list.deleteFilter", { name: preset.name })}
                            onClick={() => deletePreset(preset.id)}
                          >
                            <XIcon size={12} />
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                  <button
                    type="button"
                    className="tb-docs-pop-item tb-docs-pop-save"
                    onClick={openSaveModal}
                  >
                    <PlusIcon size={13} />
                    <span>{t("docs.list.saveCurrentFilter")}</span>
                  </button>
                </PopoverContent>
              </Popover>

              <button type="button" className="tb-docs-btn" onClick={openSaveModal}>
                <span>{t("docs.list.saveFilterBtn")}</span>
              </button>
            </div>
          </div>

          {isCapped && (
            <div className="tb-docs-capped-banner" role="status">
              {t("docs.list.capped", { limit: "2,000" })}
            </div>
          )}
        </header>

        <div className="tb-docs-lbody">
          {openTasksQuery.isPending && (
            <div className="tb-docs-list-msg">
              <Spinner />
              <span>{t("docs.list.loading")}</span>
            </div>
          )}
          {openTasksQuery.isError && (
            <DocsListRetry
              continuation={openTasksQuery.isFetchNextPageError}
              restart={openTasksQuery.restart}
            />
          )}
          {!openTasksQuery.isPending &&
            !openTasksQuery.isError &&
            openTasks.length === 0 &&
            closedMatched.tasks === 0 && (
              <div className="tb-docs-list-msg">{t("docs.list.empty")}</div>
            )}

          {openTasks.map((task) => {
            const key = taskKeyOf(task);
            const isOpen = openTaskKey === key;
            return (
              <DocTaskAccordionRow
                key={key}
                task={task}
                isOpen={isOpen}
                onToggle={() =>
                  setTabState((prev) => ({
                    ...prev,
                    openTaskKey: prev.openTaskKey === key ? null : key,
                  }))
                }
                within={scope}
                filters={activeFilters}
                onChangeSort={(nextSort) => setTabState((prev) => ({ ...prev, sort: nextSort }))}
                selectedFileId={selectedDoc?.file.id ?? null}
                onSelectFile={selectFile}
                jumpFileId={key === focusedTaskKey ? jumpFileId : null}
                onOpenTask={handleOpenTaskCard}
                onOpenHistory={handleOpenHistoryForTask}
              />
            );
          })}

          {openTasksQuery.hasNextPage && !openTasksQuery.isFetchNextPageError && (
            <div className="tb-docs-more">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={openTasksQuery.isFetchingNextPage}
                onClick={() => void openTasksQuery.fetchNextPage()}
              >
                {t("docs.list.showMore")}
              </Button>
            </div>
          )}

          {(closedMatched.tasks > 0 || closedTasks.length > 0 || (focusTask && endedTasksOpen)) && (
            <details
              className="tb-docs-ended-tasks"
              open={endedTasksOpen}
              onToggle={(e) => {
                const open = e.currentTarget.open;
                setTabState((prev) => ({ ...prev, endedTasksOpen: open }));
              }}
            >
              <summary>
                {t("docs.list.endedFold", {
                  tasks: closedMatched.tasks || closedTasks.length,
                  files:
                    closedMatched.files || closedTasks.reduce((total, task) => total + task.n, 0),
                })}
              </summary>
              <div className="tb-docs-ended-body">
                {closedTasksQuery.isPending && (
                  <div className="tb-docs-list-msg">{t("docs.list.loading")}</div>
                )}
                {closedTasksQuery.isError && (
                  <DocsListRetry
                    continuation={closedTasksQuery.isFetchNextPageError}
                    restart={closedTasksQuery.restart}
                  />
                )}
                {closedTasks.map((task) => {
                  const key = taskKeyOf(task);
                  const isOpen = openTaskKey === key;
                  return (
                    <DocTaskAccordionRow
                      key={key}
                      task={task}
                      isOpen={isOpen}
                      onToggle={() =>
                        setTabState((prev) => ({
                          ...prev,
                          openTaskKey: prev.openTaskKey === key ? null : key,
                        }))
                      }
                      within={scope}
                      filters={activeFilters}
                      onChangeSort={(nextSort) =>
                        setTabState((prev) => ({ ...prev, sort: nextSort }))
                      }
                      selectedFileId={selectedDoc?.file.id ?? null}
                      onSelectFile={selectFile}
                      jumpFileId={key === focusedTaskKey ? jumpFileId : null}
                      onOpenTask={handleOpenTaskCard}
                      onOpenHistory={handleOpenHistoryForTask}
                    />
                  );
                })}
                {closedTasksQuery.hasNextPage && !closedTasksQuery.isFetchNextPageError && (
                  <div className="tb-docs-more">
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={closedTasksQuery.isFetchingNextPage}
                      onClick={() => void closedTasksQuery.fetchNextPage()}
                    >
                      {t("docs.list.showMore")}
                    </Button>
                  </div>
                )}
              </div>
            </details>
          )}
        </div>
      </section>

      {(!isMobileSheet || (mobileViewerOpen && selectedDoc !== null)) && (
        <div className={isMobileSheet ? "tb-docs-viewer-sheet" : "tb-docs-viewer-pane"}>
          <TaskBoardDocumentsViewer
            file={selectedDoc?.file ?? null}
            taskTitle={selectedDoc?.taskTitle}
            taskKey={selectedDoc?.taskKey}
            sessions={sessions}
            hosts={hosts}
            hostAliases={preferences.hostAliases}
            mobileSheet={isMobileSheet}
            onCloseSheet={closeMobileViewer}
            onOpenTask={handleOpenTaskCard}
            onOpenSession={onOpenSession}
            onOpenHistory={handleOpenHistoryForFile}
          />
        </div>
      )}

      <Dialog open={modalVisible} onOpenChange={(open) => !open && closeSaveModal()}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("docs.list.saveModalTitle")}</DialogTitle>
          </DialogHeader>
          <form onSubmit={(e) => void handleSavePreset(e)} className="grid gap-3">
            <label className="grid gap-1 text-ui">
              <span>{t("docs.list.saveModalName")}</span>
              <Input
                value={saveName}
                onChange={(e) => setSaveName(e.target.value)}
                placeholder={t("docs.list.saveModalNamePlaceholder")}
                maxLength={80}
                autoFocus
              />
            </label>
            <div className="grid gap-1 text-xs text-muted-foreground">
              <span>{t("docs.list.saveModalSummary")}</span>
              <div className="flex flex-wrap gap-1.5">
                {q && <code>{t("docs.list.nameCondition", { value: q })}</code>}
                {suffix && <code>{t("docs.list.suffixCondition", { value: suffix })}</code>}
                <code>{formatKindLabel(kind)}</code>
                <code>{formatTimeLabel(time)}</code>
              </div>
              <span>
                {t("docs.list.saveModalCount", {
                  count: presetListCount,
                  limit: DOC_FILTER_LIMIT,
                })}
              </span>
              {presetListCount >= DOC_FILTER_LIMIT && (
                <span className="text-destructive">
                  {t("docs.list.saveModalLimit", { limit: DOC_FILTER_LIMIT })}
                </span>
              )}
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <Button type="button" variant="outline" size="sm" onClick={closeSaveModal}>
                {t("docs.list.saveModalCancel")}
              </Button>
              <Button
                type="submit"
                size="sm"
                disabled={!saveName.trim() || presetListCount >= DOC_FILTER_LIMIT}
              >
                {t("docs.list.saveModalSave")}
              </Button>
            </div>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
