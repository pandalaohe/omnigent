import { useSessionDocuments, type SessionDocument } from "@/hooks/useSessionDocuments";
import { statusText } from "@/lib/statusFormat";
import { useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  CalendarIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  HistoryIcon,
  SearchIcon,
} from "lucide-react";
import { useContext, useEffect, useId, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useChatStore } from "@/store/chatStore";
import { CopyPathButton } from "./CopyPathButton";
import { FileViewerContext } from "./FileViewerContext";
import { WorkspaceFileIcon } from "./WorkspaceFileIcon";

type DatePreset = "today" | "yesterday" | "last7" | "all" | "custom";
type TypeFilter = "all" | "web" | "docs" | "image" | "data" | "other";
type DocumentSort = "newest" | "oldest" | "name";

const DATE_PRESETS: readonly { value: Exclude<DatePreset, "custom">; en: string; zh: string }[] = [
  { value: "today", en: "Today", zh: "今天" },
  { value: "yesterday", en: "Yesterday", zh: "昨天" },
  { value: "last7", en: "Last 7 days", zh: "近 7 天" },
  { value: "all", en: "All", zh: "全部" },
];

const TYPE_FILTERS: readonly {
  value: TypeFilter;
  en: string;
  zh: string;
  hint: string;
}[] = [
  { value: "all", en: "All", zh: "全部", hint: "All file types" },
  { value: "web", en: "Web", zh: "网页", hint: "HTML" },
  { value: "docs", en: "Docs", zh: "文档", hint: "MD, PDF, TXT" },
  { value: "image", en: "Image", zh: "图片", hint: "Images" },
  { value: "data", en: "Data", zh: "数据", hint: "Data and tables" },
  { value: "other", en: "Other", zh: "其他", hint: "Other file types" },
];

const WEB_EXTENSIONS = new Set(["html", "htm", "xhtml"]);
const DOC_EXTENSIONS = new Set(["md", "markdown", "pdf", "txt"]);
const IMAGE_EXTENSIONS = new Set([
  "avif",
  "bmp",
  "gif",
  "heic",
  "heif",
  "ico",
  "jpeg",
  "jpg",
  "png",
  "svg",
  "tif",
  "tiff",
  "webp",
]);
const DATA_EXTENSIONS = new Set([
  "csv",
  "db",
  "json",
  "jsonl",
  "ndjson",
  "parquet",
  "sql",
  "sqlite",
  "sqlite3",
  "tsv",
  "xls",
  "xlsx",
  "xml",
  "yaml",
  "yml",
]);

interface LocalDayRange {
  /** Inclusive local midnight. */
  start: Date;
  /** Inclusive local day; the filter uses the following local midnight as its exclusive end. */
  end: Date;
}

function fileNameOf(path: string): string {
  return path.split(/[\\/]/).pop() || path;
}

function documentKey(document: SessionDocument): string {
  return `${document.sessionId}\u0000${document.path}`;
}

function extensionOf(path: string): string {
  const name = fileNameOf(path);
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

function categoryOf(path: string): Exclude<TypeFilter, "all"> {
  const extension = extensionOf(path);
  if (WEB_EXTENSIONS.has(extension)) return "web";
  if (DOC_EXTENSIONS.has(extension)) return "docs";
  if (IMAGE_EXTENSIONS.has(extension)) return "image";
  if (DATA_EXTENSIONS.has(extension)) return "data";
  return "other";
}

/** Local midnight for a calendar day, avoiding UTC conversion around DST. */
function localDayStart(date: Date): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate());
}

function addLocalDays(date: Date, days: number): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
}

function localDateKey(date: Date): string {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

function sameLocalDay(left: Date, right: Date): boolean {
  return localDateKey(left) === localDateKey(right);
}

function dateBounds(
  preset: DatePreset,
  customRange: LocalDayRange | null,
  today: Date,
): { start: number; endExclusive: number } | null {
  if (preset === "all") return null;
  if (preset === "today") {
    return { start: today.getTime(), endExclusive: addLocalDays(today, 1).getTime() };
  }
  if (preset === "yesterday") {
    const yesterday = addLocalDays(today, -1);
    return { start: yesterday.getTime(), endExclusive: today.getTime() };
  }
  if (preset === "last7") {
    return {
      start: addLocalDays(today, -6).getTime(),
      endExclusive: addLocalDays(today, 1).getTime(),
    };
  }
  if (!customRange) return null;
  const start = localDayStart(customRange.start);
  const end = localDayStart(customRange.end);
  return {
    start: start.getTime(),
    endExclusive: addLocalDays(end, 1).getTime(),
  };
}

function monthDays(month: Date): Date[] {
  const year = month.getFullYear();
  const monthIndex = month.getMonth();
  const count = new Date(year, monthIndex + 1, 0).getDate();
  return Array.from({ length: count }, (_, index) => new Date(year, monthIndex, index + 1));
}

function monthLabel(month: Date): string {
  return month.toLocaleDateString(undefined, { month: "long", year: "numeric" });
}

function formatDocumentTime(createdAt: number, today: Date): string {
  const date = new Date(createdAt * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    ...(date.getFullYear() === today.getFullYear() ? {} : { year: "numeric" }),
    hour: "numeric",
    minute: "2-digit",
  });
}

function compareDocuments(sort: DocumentSort) {
  return (left: SessionDocument, right: SessionDocument): number => {
    if (sort === "newest") {
      return (
        right.createdAt - left.createdAt ||
        fileNameOf(left.path).localeCompare(fileNameOf(right.path)) ||
        left.path.localeCompare(right.path)
      );
    }
    if (sort === "oldest") {
      return (
        left.createdAt - right.createdAt ||
        fileNameOf(left.path).localeCompare(fileNameOf(right.path)) ||
        left.path.localeCompare(right.path)
      );
    }
    return (
      fileNameOf(left.path).localeCompare(fileNameOf(right.path), undefined, {
        numeric: true,
        sensitivity: "base",
      }) ||
      left.path.localeCompare(right.path) ||
      right.createdAt - left.createdAt
    );
  };
}

function DocumentRow({
  document,
  today,
  showTitle,
  onOpen,
  onJumpToSource,
}: {
  document: SessionDocument;
  today: Date;
  showTitle: boolean;
  onOpen: (document: SessionDocument) => void;
  onJumpToSource: (document: SessionDocument) => void;
}) {
  const name = fileNameOf(document.path);
  const extension = extensionOf(document.path);
  const parentEnd = document.path.length - name.length - 1;
  const parent = parentEnd >= 0 ? document.path.slice(0, Math.max(1, parentEnd)) : ".";
  const time = formatDocumentTime(document.createdAt, today);
  const action =
    document.source === "open"
      ? statusText("Requested", "请求打开")
      : statusText("Written", "已写入");
  const sourceLabel = statusText("Jump to source", "跳转到来源");

  return (
    <li>
      <div className="flex min-w-0 items-start gap-1 rounded-md px-1.5 py-1 hover:bg-muted">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <button
              type="button"
              className="flex min-w-0 cursor-pointer items-center gap-1.5 text-left"
              onClick={() => onOpen(document)}
              title={document.path}
            >
              <WorkspaceFileIcon path={document.path} />
              <span className="truncate text-ui">{name}</span>
            </button>
            {extension && (
              <span className="shrink-0 rounded bg-muted px-1 font-mono text-[10px] text-muted-foreground">
                .{extension}
              </span>
            )}
          </div>
          <div className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 text-[11px] text-muted-foreground">
            <span className="min-w-0 truncate" title={parent}>
              {parent}
            </span>
            <span>{action}</span>
            <span>{time}</span>
          </div>
          {showTitle && (
            <div className="truncate text-[11px] text-muted-foreground" title={document.title}>
              {document.title}
            </div>
          )}
        </div>
        <CopyPathButton path={document.path} />
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={`${sourceLabel}: ${name}`}
          title={sourceLabel}
          className="shrink-0 text-muted-foreground hover:text-foreground"
          onClick={() => onJumpToSource(document)}
        >
          <HistoryIcon />
        </Button>
      </div>
    </li>
  );
}

export interface SessionDocumentsProps {
  conversationId: string | undefined;
  currentSessionId: string | undefined;
  currentSessionTitle?: string | null;
  visible?: boolean;
  expanded: boolean;
  onToggleExpanded: () => void;
  refreshToken?: number;
  onFileSelect?: (path: string) => void;
  className?: string;
}

/**
 * Session-document list for the Files tree. The surrounding panel owns the
 * split/directory/documents layout; this component owns filters, grouping,
 * and the session-document query.
 */
export function SessionDocuments({
  conversationId,
  currentSessionId,
  currentSessionTitle,
  visible = true,
  expanded,
  onToggleExpanded,
  refreshToken = 0,
  onFileSelect,
  className,
}: SessionDocumentsProps) {
  const [openedSessionId, setOpenedSessionId] = useState(visible ? conversationId : undefined);
  const historySessionId =
    visible || openedSessionId === conversationId ? conversationId : undefined;
  const {
    documents,
    isLoading,
    isError,
    isTruncated,
    hasMore,
    isFetching,
    loadMore,
    refresh,
    refreshLatest,
  } = useSessionDocuments(historySessionId);
  const status = useChatStore((state) =>
    visible && historySessionId && state.conversationId === historySessionId
      ? state.sessionStatus
      : null,
  );
  const previousView = useRef({ visible, expanded, status, historySessionId, refreshToken });
  useEffect(() => {
    const before = previousView.current;
    previousView.current = { visible, expanded, status, historySessionId, refreshToken };
    if (!visible) return;
    setOpenedSessionId(conversationId);
    if (refreshToken !== before.refreshToken) {
      refresh();
    } else if (
      historySessionId === before.historySessionId &&
      (!before.visible ||
        (expanded && !before.expanded) ||
        ((before.status === "running" || before.status === "waiting") && status === "idle"))
    ) {
      refreshLatest();
    }
  }, [
    conversationId,
    expanded,
    historySessionId,
    refresh,
    refreshLatest,
    refreshToken,
    status,
    visible,
  ]);
  const navigate = useNavigate();
  const fileViewer = useContext(FileViewerContext);
  const bodyId = useId();
  const calendarId = useId();

  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<DocumentSort>("newest");
  const [datePreset, setDatePreset] = useState<DatePreset>("today");
  const [customRange, setCustomRange] = useState<LocalDayRange | null>(null);
  const [typeFilter, setTypeFilter] = useState<TypeFilter>("all");
  const [includeWrites, setIncludeWrites] = useState(true);
  const [groupBySession, setGroupBySession] = useState(true);
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(() => new Set());
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [calendarMonth, setCalendarMonth] = useState(() => {
    const today = localDayStart(new Date());
    return new Date(today.getFullYear(), today.getMonth(), 1);
  });
  const [calendarAnchor, setCalendarAnchor] = useState<Date | null>(null);
  const [, updateCalendarDay] = useState(0);

  const today = localDayStart(new Date());
  const todayTimestamp = today.getTime();
  useEffect(() => {
    const tomorrow = addLocalDays(new Date(todayTimestamp), 1).getTime();
    const timer = window.setTimeout(
      () => updateCalendarDay((day) => day + 1),
      Math.max(tomorrow - Date.now(), 1),
    );
    return () => window.clearTimeout(timer);
  }, [todayTimestamp]);

  const { presentCategories, documentCount } = useMemo(() => {
    const present = new Set<Exclude<TypeFilter, "all">>();
    const keys = new Set<string>();
    for (const document of documents) {
      present.add(categoryOf(document.path));
      keys.add(documentKey(document));
    }
    return { presentCategories: present, documentCount: keys.size };
  }, [documents]);

  const visibleDocuments = useMemo(() => {
    const query = search.trim().toLowerCase();
    const bounds = dateBounds(datePreset, customRange, new Date(todayTimestamp));
    const deduped = new Map<string, SessionDocument>();

    for (const document of documents) {
      if (!includeWrites && document.source === "write") continue;
      if (typeFilter !== "all" && categoryOf(document.path) !== typeFilter) continue;
      if (bounds) {
        const createdMs = document.createdAt * 1000;
        if (
          !Number.isFinite(createdMs) ||
          createdMs < bounds.start ||
          createdMs >= bounds.endExclusive
        ) {
          continue;
        }
      }
      if (query) {
        const matchesName = fileNameOf(document.path).toLowerCase().includes(query);
        const matchesTitle = document.title.toLowerCase().includes(query);
        if (!matchesName && !matchesTitle) continue;
      }
      const key = documentKey(document);
      const previous = deduped.get(key);
      if (!previous || document.createdAt > previous.createdAt) {
        deduped.set(key, document);
      }
    }

    return [...deduped.values()].sort(compareDocuments(sort));
  }, [customRange, datePreset, documents, includeWrites, search, sort, todayTimestamp, typeFilter]);

  const groups = useMemo(() => {
    const bySession = new Map<string, SessionDocument[]>();
    for (const document of visibleDocuments) {
      const bucket = bySession.get(document.sessionId) ?? [];
      bucket.push(document);
      bySession.set(document.sessionId, bucket);
    }
    return [...bySession.entries()]
      .map(([sessionId, docs]) => {
        const fallbackTitle =
          sessionId === currentSessionId && currentSessionTitle?.trim()
            ? currentSessionTitle.trim()
            : docs[0]?.title || sessionId;
        return { sessionId, title: fallbackTitle, documents: docs };
      })
      .sort((left, right) => {
        if (left.sessionId === currentSessionId) return -1;
        if (right.sessionId === currentSessionId) return 1;
        return (
          left.title.localeCompare(right.title) || left.sessionId.localeCompare(right.sessionId)
        );
      });
  }, [currentSessionId, currentSessionTitle, visibleDocuments]);

  const clearFilters = () => {
    setSearch("");
    setTypeFilter("all");
    setDatePreset("all");
    setCustomRange(null);
    setCalendarAnchor(null);
    setIncludeWrites(true);
  };

  const selectPreset = (preset: Exclude<DatePreset, "custom">) => {
    setDatePreset(preset);
    setCustomRange(null);
    setCalendarAnchor(null);
  };

  const openCalendar = (nextOpen: boolean) => {
    setCalendarOpen(nextOpen);
    if (!nextOpen) return;
    const focusDate = customRange?.start ?? today;
    setCalendarMonth(new Date(focusDate.getFullYear(), focusDate.getMonth(), 1));
    setCalendarAnchor(null);
  };

  const pickCalendarDay = (day: Date) => {
    const picked = localDayStart(day);
    if (picked.getTime() > todayTimestamp) return;
    if (!calendarAnchor) {
      setCalendarAnchor(picked);
      setCustomRange({ start: picked, end: picked });
      setDatePreset("custom");
      return;
    }
    const [start, end] =
      calendarAnchor.getTime() <= picked.getTime()
        ? [calendarAnchor, picked]
        : [picked, calendarAnchor];
    setCustomRange({ start, end });
    setDatePreset("custom");
    setCalendarAnchor(null);
    setCalendarOpen(false);
  };

  const toggleGroup = (sessionId: string) => {
    setCollapsedGroups((previous) => {
      const next = new Set(previous);
      if (next.has(sessionId)) next.delete(sessionId);
      else next.add(sessionId);
      return next;
    });
  };

  const navigateFromFile = (path: string) => {
    const commit = () => navigate(path);
    if (fileViewer?.guardFileNavigation) fileViewer.guardFileNavigation(null, undefined, commit);
    else commit();
  };

  const openDocument = (document: SessionDocument) => {
    if (currentSessionId !== undefined && document.sessionId === currentSessionId) {
      if (fileViewer) fileViewer.openFile(document.path, { preview: true });
      else onFileSelect?.(document.path);
      return;
    }
    navigateFromFile(
      `/c/${encodeURIComponent(document.sessionId)}?file=${encodeURIComponent(document.path)}&preview=1`,
    );
  };

  const jumpToSource = (document: SessionDocument) => {
    navigateFromFile(
      `/archive/${encodeURIComponent(document.sessionId)}?item=${encodeURIComponent(document.itemId)}`,
    );
  };

  const calendarCells = useMemo(() => monthDays(calendarMonth), [calendarMonth]);
  const selectedRange = datePreset === "custom" ? customRange : null;
  const selectedDates = selectedRange
    ? sameLocalDay(selectedRange.start, selectedRange.end)
      ? localDateKey(selectedRange.start)
      : `${localDateKey(selectedRange.start)} – ${localDateKey(selectedRange.end)}`
    : null;
  const thisMonth = new Date(today.getFullYear(), today.getMonth(), 1);
  const title = statusText("Session documents", "本会话文档");

  return (
    <TooltipProvider>
      <div
        data-testid="session-documents-pane"
        className={cn("flex min-h-0 flex-col", expanded ? "flex-1" : "shrink-0", className)}
      >
        <button
          type="button"
          className="flex h-7 w-full shrink-0 cursor-pointer items-center gap-1.5 border-b border-border px-2 text-left font-medium text-ui hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-expanded={expanded}
          aria-controls={bodyId}
          onClick={onToggleExpanded}
        >
          {expanded ? (
            <ChevronDownIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
          ) : (
            <ChevronRightIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
          )}
          <span className="min-w-0 truncate">{title}</span>
          <span className="ml-auto shrink-0 rounded-full bg-muted px-1.5 text-xs text-muted-foreground">
            {documentCount}
          </span>
        </button>

        <div
          id={bodyId}
          hidden={!expanded}
          className={cn("min-h-0 overflow-y-auto", expanded ? "flex-1" : "hidden")}
        >
          <div className="shrink-0 space-y-1.5 border-b border-border px-2 py-1.5">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <div className="flex min-w-0 flex-1 basis-32 items-center gap-1.5 rounded-lg border border-border px-2 py-[3px] transition-colors focus-within:border-border-strong">
                <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
                <input
                  aria-label={title}
                  className="min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                  onChange={(event) => setSearch(event.target.value)}
                  placeholder={statusText(
                    "Search filename or session title",
                    "搜索文件名或会话标题",
                  )}
                  type="search"
                  value={search}
                />
              </div>
              <select
                aria-label={statusText("Sort documents", "排序文档")}
                className="h-7 min-w-0 shrink-0 rounded-md border border-border bg-transparent px-1.5 text-sm outline-none focus:border-ring"
                onChange={(event) => setSort(event.target.value as DocumentSort)}
                value={sort}
              >
                <option value="newest">{statusText("Newest", "最新")}</option>
                <option value="oldest">{statusText("Oldest", "最早")}</option>
                <option value="name">{statusText("Name", "名称")}</option>
              </select>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                aria-label={statusText("Group by session", "按会话分组")}
                aria-pressed={groupBySession}
                className={cn(
                  "shrink-0 text-muted-foreground",
                  groupBySession && "bg-muted text-foreground",
                )}
                onClick={() => setGroupBySession((value) => !value)}
              >
                {statusText("Group", "分组")}
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                aria-label={statusText("Include writes", "包含写入")}
                aria-pressed={includeWrites}
                className={cn(
                  "shrink-0 text-muted-foreground",
                  includeWrites && "bg-muted text-foreground",
                )}
                onClick={() => setIncludeWrites((value) => !value)}
              >
                {statusText("Writes", "写入")}
              </Button>
            </div>

            <div
              role="group"
              aria-label={statusText("Date range", "日期范围")}
              className="flex flex-wrap items-center gap-1"
            >
              {DATE_PRESETS.map((preset) => {
                const active = datePreset === preset.value;
                return (
                  <Button
                    key={preset.value}
                    type="button"
                    variant="ghost"
                    size="xs"
                    aria-pressed={active}
                    className={cn(
                      "text-muted-foreground",
                      active && "bg-muted font-medium text-foreground",
                    )}
                    onClick={() => selectPreset(preset.value)}
                  >
                    {statusText(preset.en, preset.zh)}
                  </Button>
                );
              })}
              <Popover open={calendarOpen} onOpenChange={openCalendar}>
                <PopoverTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size={selectedDates ? "xs" : "icon-xs"}
                    aria-label={statusText("Custom date range", "自定义日期范围")}
                    aria-controls={calendarId}
                    className={cn(
                      "text-muted-foreground",
                      datePreset === "custom" && "bg-muted text-foreground",
                    )}
                  >
                    <CalendarIcon />
                    {selectedDates && <span className="truncate">{selectedDates}</span>}
                  </Button>
                </PopoverTrigger>
                <PopoverContent align="end" className="w-64 max-w-[calc(100vw-1rem)] p-2">
                  <div id={calendarId} data-testid="session-doc-calendar">
                    <div className="mb-1.5 flex items-center justify-between">
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={statusText("Previous month", "上个月")}
                        onClick={() =>
                          setCalendarMonth(
                            (month) => new Date(month.getFullYear(), month.getMonth() - 1, 1),
                          )
                        }
                      >
                        <ChevronLeftIcon />
                      </Button>
                      <span className="text-xs font-medium">{monthLabel(calendarMonth)}</span>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={statusText("Next month", "下个月")}
                        disabled={calendarMonth.getTime() >= thisMonth.getTime()}
                        onClick={() =>
                          setCalendarMonth(
                            (month) => new Date(month.getFullYear(), month.getMonth() + 1, 1),
                          )
                        }
                      >
                        <ChevronRightIcon />
                      </Button>
                    </div>
                    <div className="grid grid-cols-7 gap-0.5 text-center text-[10px] text-muted-foreground">
                      {[
                        ["Mo", "一"],
                        ["Tu", "二"],
                        ["We", "三"],
                        ["Th", "四"],
                        ["Fr", "五"],
                        ["Sa", "六"],
                        ["Su", "日"],
                      ].map(([en, zh]) => (
                        <span key={en} className="py-0.5">
                          {statusText(en, zh)}
                        </span>
                      ))}
                      {calendarCells.map((day) => {
                        const key = localDateKey(day);
                        const selected =
                          selectedRange !== null &&
                          day.getTime() >= selectedRange.start.getTime() &&
                          day.getTime() <= selectedRange.end.getTime();
                        return (
                          <button
                            key={key}
                            type="button"
                            aria-label={key}
                            aria-pressed={selected}
                            disabled={day.getTime() > todayTimestamp}
                            style={
                              day.getDate() === 1
                                ? { gridColumnStart: ((day.getDay() + 6) % 7) + 1 }
                                : undefined
                            }
                            className={cn(
                              "h-7 rounded-md text-xs text-foreground hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:text-muted-foreground/50 disabled:hover:bg-transparent",
                              selected &&
                                "bg-primary-cta font-semibold text-primary-cta-foreground hover:bg-primary-cta",
                              calendarAnchor &&
                                sameLocalDay(day, calendarAnchor) &&
                                "ring-2 ring-primary/50",
                            )}
                            onClick={() => pickCalendarDay(day)}
                          >
                            {day.getDate()}
                          </button>
                        );
                      })}
                    </div>
                    <div className="mt-1.5 border-t border-border pt-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        className="h-6 w-full justify-center text-xs text-primary"
                        onClick={() => setCalendarMonth(thisMonth)}
                      >
                        {statusText("This month", "本月")}
                      </Button>
                    </div>
                  </div>
                </PopoverContent>
              </Popover>
            </div>

            <div
              role="group"
              aria-label={statusText("File type", "文件类型")}
              className="flex flex-wrap items-center gap-1"
            >
              {TYPE_FILTERS.filter(
                (filter) => filter.value === "all" || presentCategories.has(filter.value),
              ).map((filter) => {
                const active = typeFilter === filter.value;
                return (
                  <Button
                    key={filter.value}
                    type="button"
                    variant="ghost"
                    size="xs"
                    title={filter.hint}
                    aria-pressed={active}
                    className={cn(
                      "text-muted-foreground",
                      active && "bg-muted font-medium text-foreground",
                    )}
                    onClick={() => setTypeFilter(filter.value)}
                  >
                    {statusText(filter.en, filter.zh)}
                  </Button>
                );
              })}
            </div>
          </div>

          <section
            aria-label={statusText("Session document list", "会话文档列表")}
            className="px-1.5 py-1.5"
            aria-busy={isFetching || undefined}
          >
            {isTruncated && (
              <p role="status" className="px-1.5 py-1 text-xs text-muted-foreground">
                {statusText(
                  "Some descendant sessions are outside this list. Open a descendant session to see its documents.",
                  "此处只列出部分子会话。打开对应的子会话可查看其文档。",
                )}
              </p>
            )}
            {isLoading && documents.length === 0 && !isError && (
              <div role="status" className="px-1.5 py-3 text-sm text-muted-foreground">
                {statusText("Loading session documents…", "正在加载会话文档…")}
              </div>
            )}

            {isError && (
              <div className="flex flex-col items-start gap-1.5 px-1.5 py-3 text-sm">
                <span className="text-destructive">
                  {documents.length > 0 || hasMore
                    ? statusText("Some session documents couldn’t load.", "部分会话文档未能加载。")
                    : statusText("Couldn't load session documents.", "无法加载会话文档。")}
                </span>
                <Button type="button" variant="outline" size="xs" onClick={() => refresh()}>
                  {statusText("Retry", "重试")}
                </Button>
              </div>
            )}

            {!isLoading && !isError && documents.length === 0 && (
              <div className="px-1.5 py-3 text-sm text-muted-foreground">
                {statusText("No session documents yet", "暂无会话文档")}
              </div>
            )}

            {!isLoading && documents.length > 0 && visibleDocuments.length === 0 && (
              <div className="flex flex-col items-start gap-1.5 px-1.5 py-3 text-sm">
                <span className="text-muted-foreground">
                  {statusText("No documents match these filters", "没有符合筛选条件的文档")}
                </span>
                <Button type="button" variant="outline" size="xs" onClick={clearFilters}>
                  {statusText("Clear filters", "清除筛选")}
                </Button>
              </div>
            )}

            {visibleDocuments.length > 0 && (
              <div className="space-y-1">
                {groupBySession ? (
                  <ul className="space-y-1">
                    {groups.map((group) => {
                      const collapsed = collapsedGroups.has(group.sessionId);
                      return (
                        <li key={group.sessionId}>
                          <button
                            type="button"
                            className="flex w-full cursor-pointer items-center gap-1 rounded-md px-1.5 py-1 text-left text-xs font-medium hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            aria-expanded={!collapsed}
                            onClick={() => toggleGroup(group.sessionId)}
                          >
                            {collapsed ? (
                              <ChevronRightIcon
                                className="size-3.5 shrink-0 text-muted-foreground"
                                aria-hidden
                              />
                            ) : (
                              <ChevronDownIcon
                                className="size-3.5 shrink-0 text-muted-foreground"
                                aria-hidden
                              />
                            )}
                            <span className="min-w-0 truncate" title={group.title}>
                              {group.title}
                            </span>
                            <span className="ml-auto shrink-0 rounded-full bg-muted px-1.5 text-[10px] text-muted-foreground">
                              {group.documents.length}
                            </span>
                          </button>
                          {!collapsed && (
                            <ul className="space-y-0.5">
                              {group.documents.map((document) => (
                                <DocumentRow
                                  key={documentKey(document)}
                                  document={document}
                                  today={today}
                                  showTitle={false}
                                  onOpen={openDocument}
                                  onJumpToSource={jumpToSource}
                                />
                              ))}
                            </ul>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <ul className="space-y-0.5">
                    {visibleDocuments.map((document) => (
                      <DocumentRow
                        key={documentKey(document)}
                        document={document}
                        today={today}
                        showTitle
                        onOpen={openDocument}
                        onJumpToSource={jumpToSource}
                      />
                    ))}
                  </ul>
                )}
              </div>
            )}

            {hasMore && !isLoading && (
              <div className="flex justify-center px-1.5 pt-1.5">
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  disabled={isFetching}
                  onClick={() => loadMore()}
                >
                  {isFetching
                    ? statusText("Loading more…", "正在加载更多…")
                    : statusText("Load more", "加载更多")}
                </Button>
              </div>
            )}
          </section>
        </div>
      </div>
    </TooltipProvider>
  );
}
