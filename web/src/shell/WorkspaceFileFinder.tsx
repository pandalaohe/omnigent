// Cmd+P (Ctrl+P on Windows/Linux) global fuzzy file finder with `path:line` jump.
//
// Desktop renders a top-anchored QuickPickDialog; phones (390 px and below `md`)
// render a full-height search sheet with an explicit close button and comfortable
// touch targets. Every entry point (Cmd+P, Cmd+K, ChatHeader, FilesPanel) shares
// this single host via `useFileFinderHost`.

import {
  type CSSProperties,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import { FileCodeIcon, FileSearchIcon, FileTextIcon, XIcon } from "lucide-react";

import { useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import {
  QuickPickDialog,
  type QuickPickAcceptResult,
  type QuickPickItem,
  type QuickPickSegment,
  type QuickPickStats,
} from "@/components/ui/quick-pick";
import { useFileFinderHotkey } from "@/hooks/useFileFinderHotkey";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useWorkspaceFileIndex } from "@/hooks/useWorkspaceFileIndex";
import { isMacPlatform } from "@/lib/hotkeys";
import {
  currentShortcutPlatform,
  isShortcutActionEnabled,
  resolveShortcutBindings,
  type ShortcutChord,
  type ShortcutPlatform,
} from "@/lib/keyboardShortcutPreferences";
import type { Chord } from "@/lib/shortcuts/chord";
import { requestFileFinder, useFileFinderHost, useOfferedFileFinderPane } from "@/store/fileFinder";
import { usePaletteCommands } from "@/store/paletteCommands";

import type { OpenFileOptions } from "./FileViewerContext";
import {
  formatLineTarget,
  parseFileFinderQuery,
  rankFuzzyFilePaths,
  splitFilePath,
  splitPathIndices,
} from "./fileFinderQuery";

const VISIBLE_RESULT_LIMIT = 100;

/** Phone sheet fills the keyboard-aware viewport, clear of the title bar and home bar. */
const MOBILE_SHEET_STYLE: CSSProperties = {
  top: 0,
  height: "var(--omnigent-viewport-height, 100dvh)",
  maxHeight: "var(--omnigent-viewport-height, 100dvh)",
  paddingTop: "var(--mac-titlebar-height, var(--omnigent-safe-top, 0px))",
  paddingBottom: "var(--omnigent-safe-bottom, 0px)",
};

const CODE_EXTENSIONS = new Set([
  "ts",
  "tsx",
  "js",
  "jsx",
  "mjs",
  "cjs",
  "py",
  "rs",
  "go",
  "java",
  "kt",
  "swift",
  "c",
  "cc",
  "cpp",
  "h",
  "hpp",
  "cs",
  "rb",
  "php",
  "sh",
  "bash",
  "zsh",
  "css",
  "scss",
  "html",
  "sql",
  "proto",
  "yaml",
  "yml",
  "toml",
  "json",
]);

function fileIconForPath(path: string): ReactNode {
  const dot = path.lastIndexOf(".");
  const ext = dot !== -1 ? path.slice(dot + 1).toLowerCase() : "";
  if (CODE_EXTENSIONS.has(ext)) {
    return <FileCodeIcon className="size-4 text-muted-foreground" />;
  }
  return <FileTextIcon className="size-4 text-muted-foreground" />;
}

function toPaletteChord(binding: ShortcutChord | undefined, isMac: boolean): Chord | undefined {
  if (!binding) return undefined;
  return {
    code: binding.code,
    mod: binding.modifiers.includes("primary") || (isMac && binding.modifiers.includes("meta")),
    ctrl: binding.modifiers.includes("control"),
    alt: binding.modifiers.includes("alt"),
    shift: binding.modifiers.includes("shift"),
  };
}

interface FinderSelection {
  path: string;
  options?: OpenFileOptions;
}

export interface WorkspaceFileFinderProps {
  /** Active route session id, or null outside a session. */
  sessionId: string | null;
  /** Whether the active session exposes a workspace filesystem. */
  available: boolean;
  /** Opens a file (and optional line/column) in the viewer panel. */
  openFile: (path: string, options?: OpenFileOptions) => void;
  /** Currently open file path, used when the user enters `:123` line-only jump. */
  selectedFilePath?: string | null;
  /** Called right before opening the finder (e.g. to dismiss the command palette). */
  onBeforeOpen?: () => void;
  /** Routes `requestTextSearch` (`kind: "text"`) to the workspace content-search panel. */
  onTextSearch?: () => void;
  /** Override platform detection (for tests). */
  isMac?: boolean;
}

export function WorkspaceFileFinder({
  sessionId,
  available,
  openFile,
  selectedFilePath = null,
  onBeforeOpen,
  onTextSearch,
  isMac = isMacPlatform(),
}: WorkspaceFileFinderProps) {
  const offeredPane = useOfferedFileFinderPane();
  const effectiveSessionId = available && sessionId ? sessionId : (offeredPane?.sessionId ?? null);
  const effectiveOpenFile = available && sessionId ? openFile : (offeredPane?.openFile ?? openFile);

  const isMobile = useIsMobileViewport();
  const shortcutsVersion = useKeyboardShortcutsVersion();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [returnFocusTo, setReturnFocusTo] = useState<HTMLElement | null>(null);

  // Close cleanly if the user navigates away from the session.
  useEffect(() => {
    setOpen(false);
    setQuery("");
    setReturnFocusTo(null);
  }, [effectiveSessionId]);

  const openFinder = useCallback(
    (initialQuery?: string, nextReturnFocusTo?: HTMLElement | null) => {
      onBeforeOpen?.();
      if (initialQuery !== undefined) setQuery(initialQuery);
      else setQuery("");
      setReturnFocusTo(nextReturnFocusTo ?? null);
      setOpen(true);
    },
    [onBeforeOpen],
  );

  const toggleFinder = useCallback(() => {
    setOpen((current) => {
      if (current) {
        setReturnFocusTo(null);
        return false;
      }
      onBeforeOpen?.();
      setQuery("");
      setReturnFocusTo(null);
      return true;
    });
  }, [onBeforeOpen]);

  // Register as the shared file-finder host for this session (ChatHeader, FilesPanel, etc.).
  useFileFinderHost(effectiveSessionId, (request) => {
    if (request.kind === "text") {
      setOpen(false);
      setReturnFocusTo(null);
      onBeforeOpen?.();
      onTextSearch?.();
      return;
    }
    if (request.toggle && open && request.query === undefined) {
      setOpen(false);
      setReturnFocusTo(null);
      return;
    }
    openFinder(request.query, request.returnFocusTo);
  });

  // Bind Cmd+P (Ctrl+P on Windows/Linux) anywhere inside the app so it never opens
  // the browser print dialog; when a workspace is active it toggles the file finder.
  const handleHotkey = useCallback(() => {
    if (effectiveSessionId === null) return;
    toggleFinder();
  }, [effectiveSessionId, toggleFinder]);
  useFileFinderHotkey(handleHotkey, true, isMac);

  const resolvedPaletteShortcut = useMemo(() => {
    void shortcutsVersion;
    if (!isShortcutActionEnabled("findFile")) return undefined;
    const detected = currentShortcutPlatform();
    const platform: ShortcutPlatform = isMac ? "macos" : detected === "linux" ? "linux" : "windows";
    const binding = resolveShortcutBindings("findFile", platform)[0];
    return toPaletteChord(binding, isMac);
  }, [isMac, shortcutsVersion]);

  // Register "Go to File…" in the Cmd+K command palette.
  const paletteCommands = useMemo(
    () =>
      effectiveSessionId
        ? [
            {
              id: `workspace-file-finder:${effectiveSessionId}`,
              label: "Go to File…",
              icon: FileSearchIcon,
              keywords: ["file", "find", "fuzzy", "quick open", "path", "line", "jump"],
              nativeShortcut: resolvedPaletteShortcut,
              movesFocus: true,
              run: () => {
                requestFileFinder(effectiveSessionId);
              },
            },
          ]
        : [],
    [effectiveSessionId, resolvedPaletteShortcut],
  );
  usePaletteCommands(
    `workspace-file-finder:${effectiveSessionId ?? "none"}`,
    "Workspace",
    paletteCommands,
  );

  const parsed = useMemo(() => parseFileFinderQuery(query), [query]);
  const lineTargetLabel = useMemo(() => formatLineTarget(parsed), [parsed]);
  const openOptions = useMemo<OpenFileOptions | undefined>(
    () =>
      parsed.line !== null
        ? {
            line: parsed.line,
            ...(parsed.column !== undefined ? { column: parsed.column } : {}),
            ...(parsed.endLine !== undefined ? { endLine: parsed.endLine } : {}),
          }
        : undefined,
    [parsed.line, parsed.column, parsed.endLine],
  );

  const index = useWorkspaceFileIndex(effectiveSessionId, parsed.pathQuery, {
    enabled: open && !parsed.lineOnly,
  });

  const ranked = useMemo(() => {
    if (parsed.lineOnly) {
      return { items: [] as QuickPickItem<FinderSelection>[], totalMatches: 0 };
    }
    if (index.serverItems !== null) {
      const items: QuickPickItem<FinderSelection>[] = index.serverItems
        .slice(0, VISIBLE_RESULT_LIMIT)
        .map((entry) => {
          const { name, folder } = splitFilePath(entry.path);
          const highlights = entry.matched_indices
            ? splitPathIndices(entry.path, entry.matched_indices)
            : { labelRanges: [], descriptionRanges: [] };
          return {
            id: entry.path,
            label: name,
            description: folder || undefined,
            icon: fileIconForPath(entry.path),
            highlights: {
              label: highlights.labelRanges,
              description: highlights.descriptionRanges,
            },
            detail: lineTargetLabel ? `:${parsed.line}` : undefined,
            value: { path: entry.path, options: openOptions },
          };
        });
      return { items, totalMatches: index.serverItems.length };
    }

    const { items: fuzzy, totalMatches } = rankFuzzyFilePaths(index.paths, parsed.pathQuery, {
      limit: VISIBLE_RESULT_LIMIT,
    });
    const items: QuickPickItem<FinderSelection>[] = fuzzy.map((entry) => ({
      id: entry.path,
      label: entry.name,
      description: entry.folder || undefined,
      icon: fileIconForPath(entry.path),
      highlights:
        entry.labelRanges.length > 0 || entry.descriptionRanges.length > 0
          ? { label: entry.labelRanges, description: entry.descriptionRanges }
          : undefined,
      detail: lineTargetLabel ? `:${parsed.line}` : undefined,
      value: { path: entry.path, options: openOptions },
    }));
    return { items, totalMatches };
  }, [
    index.paths,
    index.serverItems,
    lineTargetLabel,
    openOptions,
    parsed.line,
    parsed.lineOnly,
    parsed.pathQuery,
  ]);

  const segments = useMemo<QuickPickSegment<FinderSelection>[]>(() => {
    if (parsed.lineOnly) {
      if (!selectedFilePath || parsed.line === null) {
        return [{ sourceId: "line-jump", ranking: "provider", items: [] }];
      }
      const { name, folder } = splitFilePath(selectedFilePath);
      return [
        {
          sourceId: "line-jump",
          ranking: "provider",
          items: [
            {
              id: `line:${selectedFilePath}:${parsed.line}`,
              label: `Go to ${lineTargetLabel?.toLowerCase() ?? `line ${parsed.line}`} in ${name}`,
              description: folder || selectedFilePath,
              icon: fileIconForPath(selectedFilePath),
              value: { path: selectedFilePath, options: openOptions },
            },
          ],
        },
      ];
    }
    return [{ sourceId: "workspace-files", ranking: "provider", items: ranked.items }];
  }, [lineTargetLabel, openOptions, parsed.line, parsed.lineOnly, ranked.items, selectedFilePath]);

  const handleAccept = useCallback(
    (item: QuickPickItem<FinderSelection>): QuickPickAcceptResult => {
      const { path, options } = item.value;
      return {
        afterClose: () => {
          effectiveOpenFile(path, options);
        },
      };
    },
    [effectiveOpenFile],
  );

  const emptyMessage = useMemo<ReactNode>(() => {
    if (parsed.lineOnly) {
      if (!selectedFilePath) {
        return "Open a file first, or type a file name before :line (e.g. App.tsx:42).";
      }
      return "Enter a line number greater than 0.";
    }
    if (index.unavailable) {
      return "This session's workspace files aren't available right now.";
    }
    if (index.isError) {
      return "Couldn't load workspace files.";
    }
    if (index.isLoading || index.isSearchingServer) {
      return "Searching workspace files…";
    }
    if (index.degraded) {
      return "Install ripgrep or git in this environment to index .gitignore-filtered folders.";
    }
    if (parsed.pathQuery.trim()) {
      return `No files match “${parsed.pathQuery.trim()}”.`;
    }
    return "No files found in this workspace.";
  }, [
    index.degraded,
    index.isError,
    index.isLoading,
    index.isSearchingServer,
    index.unavailable,
    parsed.lineOnly,
    parsed.pathQuery,
    selectedFilePath,
  ]);

  const statusBanner = useMemo<ReactNode>(() => {
    if (index.isError) {
      return (
        <div className="flex items-center justify-between gap-2 text-xs text-destructive">
          <span role="status">Failed to load workspace file index.</span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-2 text-xs"
            onClick={index.refetch}
          >
            Retry
          </Button>
        </div>
      );
    }
    if (index.isSearchingServer) {
      return (
        <span role="status" className="text-xs text-muted-foreground">
          Searching full repository index…
        </span>
      );
    }
    if (index.degraded) {
      return (
        <span role="status" className="text-xs text-muted-foreground">
          Folders with .gitignore were skipped because neither rg nor git is available.
        </span>
      );
    }
    if (index.truncated) {
      return (
        <span role="status" className="text-xs text-muted-foreground">
          Indexed first {index.total.toLocaleString()} files — keep typing to narrow.
        </span>
      );
    }
    return undefined;
  }, [
    index.degraded,
    index.isError,
    index.isSearchingServer,
    index.refetch,
    index.total,
    index.truncated,
  ]);

  const renderSummary = useCallback(
    (stats: QuickPickStats): ReactNode => {
      if (parsed.lineOnly && selectedFilePath && lineTargetLabel) {
        return <span>{lineTargetLabel}</span>;
      }
      if (index.isLoading) return <span>Indexing files…</span>;
      if (index.total === 0) return null;
      const shown = stats.resultCount;
      const totalMatched = parsed.pathQuery.trim() ? ranked.totalMatches : index.total;
      const suffix = index.hasMore ? "+" : "";
      return (
        <span data-testid="file-finder-summary" className="tabular-nums">
          {shown < totalMatched
            ? `${shown} of ${totalMatched.toLocaleString()}${suffix} files`
            : `${totalMatched.toLocaleString()}${suffix} ${totalMatched === 1 ? "file" : "files"}`}
        </span>
      );
    },
    [
      index.hasMore,
      index.isLoading,
      index.total,
      lineTargetLabel,
      parsed.lineOnly,
      parsed.pathQuery,
      ranked.totalMatches,
      selectedFilePath,
    ],
  );

  if (!effectiveSessionId) return null;

  return (
    <QuickPickDialog<FinderSelection>
      open={open}
      returnFocusTo={returnFocusTo}
      onOpenChange={(nextOpen) => {
        setOpen(nextOpen);
        if (!nextOpen) {
          setQuery("");
          setReturnFocusTo(null);
        }
      }}
      title="Go to File"
      label="Go to File"
      description="Find a workspace file by fuzzy name, or append :line to jump directly to a line."
      placeholder="Find file by name or path:line…"
      segments={segments}
      query={query}
      onQueryChange={setQuery}
      onAccept={handleAccept}
      acceptLabel={lineTargetLabel ? `Open at ${lineTargetLabel}` : "Open"}
      emptyMessage={emptyMessage}
      status={statusBanner}
      summary={renderSummary}
      matchHighlight="strong"
      stepsWithCtrlNP={isMac}
      inputTestId="file-finder-input"
      fillHeight={isMobile}
      contentClassName={
        isMobile
          ? "inset-x-0 flex w-full max-w-full translate-x-0 flex-col rounded-none border-0 shadow-none sm:max-w-full"
          : "top-[12vh] sm:max-w-xl"
      }
      contentStyle={isMobile ? MOBILE_SHEET_STYLE : undefined}
      inputEnd={
        <div className="flex shrink-0 items-center gap-1">
          {lineTargetLabel && (
            <span
              data-testid="file-finder-line-badge"
              className="rounded-md bg-primary/10 px-1.5 py-0.5 font-mono text-xs font-medium text-primary whitespace-nowrap"
            >
              {lineTargetLabel}
            </span>
          )}
          {isMobile && (
            <Button
              type="button"
              variant="ghost"
              size="icon-lg"
              className="shrink-0 rounded-full"
              onClick={() => {
                setOpen(false);
                setQuery("");
                setReturnFocusTo(null);
              }}
              aria-label="Close file finder"
            >
              <XIcon className="size-5 text-muted-foreground" />
            </Button>
          )}
        </div>
      }
    />
  );
}
