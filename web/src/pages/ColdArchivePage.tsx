import { useEffect, useState } from "react";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  ArchiveRestoreIcon,
  ArrowLeftIcon,
  CheckIcon,
  FolderIcon,
} from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { COLD_DETAIL_ENTRY } from "@/pages/settings/search/catalog/archived";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSingleUserMode } from "@/lib/capabilities";
import { Link, useLocation } from "@/lib/routing";
import {
  formatArchiveBytes,
  useColdSessionDetail,
  useRestoreSessionArchiveTree,
  useSessionArchive,
  useSessionArchiveMonth,
  type SessionArchiveMonthSummary,
  type SessionArchiveRestoreResult,
  type SessionArchiveTree,
} from "@/lib/sessionArchiveApi";

const EMPTY_MONTHS: SessionArchiveMonthSummary[] = [];

function formatUtcDate(epoch: number): string {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toISOString().slice(0, 10);
}

function shortSessionId(id: string): string {
  return id.length > 6 ? id.slice(-6) : id;
}

function treeStatusBadge(tree: SessionArchiveTree): {
  label: string;
  className: string;
} {
  const allLive = tree.member_count > 0 && tree.live_member_count >= tree.member_count;
  if (allLive || tree.status === "restored") {
    return {
      label: "Restored",
      className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
    };
  }
  if (tree.status === "interrupted") {
    return {
      label: "Partial",
      className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-400",
    };
  }
  return {
    label: "Cold",
    className: "border-border bg-muted/60 text-muted-foreground",
  };
}

export function ColdArchivePage() {
  const info = useServerInfo();
  const isAdmin = useIsAdmin();
  const canManage = isSingleUserMode(info) || isAdmin;
  const archiveEnabled = info !== "loading" && info.session_archive_available === true;
  const location = useLocation();
  const searchParams = new URLSearchParams(location.search);
  const requestedMonth = searchParams.get("month");
  const requestedRootId = searchParams.get("root");

  const {
    data: archive,
    error: archiveError,
    isLoading: archiveLoading,
  } = useSessionArchive({ enabled: canManage && archiveEnabled });
  const {
    data: coldDetail,
    error: coldDetailError,
    isLoading: coldDetailLoading,
  } = useColdSessionDetail(requestedRootId, archiveEnabled && Boolean(requestedRootId));
  const months = archive?.months ?? EMPTY_MONTHS;
  const [selectedMonth, setSelectedMonth] = useState<string | null>(requestedMonth);

  useEffect(() => {
    if (months.length === 0) {
      setSelectedMonth(requestedMonth);
      return;
    }
    if (
      requestedMonth &&
      months.some((m) => m.month === requestedMonth) &&
      selectedMonth === null
    ) {
      setSelectedMonth(requestedMonth);
      return;
    }
    if (selectedMonth === null || !months.some((m) => m.month === selectedMonth)) {
      setSelectedMonth(
        requestedMonth && months.some((m) => m.month === requestedMonth)
          ? requestedMonth
          : months[0].month,
      );
    }
  }, [months, requestedMonth, selectedMonth]);

  const {
    data: monthData,
    error: monthError,
    isLoading: monthLoading,
  } = useSessionArchiveMonth(selectedMonth, canManage && archiveEnabled);
  const restoreTree = useRestoreSessionArchiveTree();
  const [restoredByRoot, setRestoredByRoot] = useState<Record<string, SessionArchiveRestoreResult>>(
    {},
  );
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [restoringRootId, setRestoringRootId] = useState<string | null>(null);

  if (!archiveEnabled) return null;

  function handleRestore(rootId: string) {
    if (restoreTree.isPending) return;
    setRestoreError(null);
    setRestoringRootId(rootId);
    restoreTree.mutate(rootId, {
      onSuccess: (result) => {
        setRestoredByRoot((prev) => ({ ...prev, [rootId]: result }));
        setRestoringRootId(null);
      },
      onError: (err) => {
        setRestoreError(err.message);
        setRestoringRootId(null);
      },
    });
  }

  return (
    <PageScroll maxWidthClassName="max-w-4xl" contentClassName="px-4 md:px-8" extraBottom="2.5rem">
      <div className="mb-4">
        <Button asChild variant="ghost" size="sm" className="-ml-2 text-muted-foreground">
          <Link to="/settings/admin">
            <ArrowLeftIcon className="mr-1.5 h-4 w-4" />
            Admin settings
          </Link>
        </Button>
      </div>
      <div className="flex flex-col gap-2 sm:flex-row sm:items-baseline sm:justify-between">
        <div>
          <h1 className="text-2xl font-medium">Cold archive</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Packed session trees grouped by last-activity UTC month.
          </p>
        </div>
        {archive?.archive_dir && (
          <div
            className="flex max-w-full items-center gap-1.5 rounded-md border border-border bg-muted/40 px-2.5 py-1 text-xs text-muted-foreground"
            title={archive.archive_dir}
          >
            <FolderIcon className="h-3.5 w-3.5 shrink-0" />
            <span className="min-w-0 truncate font-mono">{archive.archive_dir}</span>
          </div>
        )}
      </div>

      {requestedRootId && (
        <SettingsItem
          entry={COLD_DETAIL_ENTRY}
          data-testid="cold-archive-session-detail"
          className="mt-6 space-y-3 rounded-lg border border-border bg-card p-5"
        >
          <span className="sr-only">{COLD_DETAIL_ENTRY.label}</span>
          {coldDetailLoading && (
            <p className="text-ui text-muted-foreground">Loading cold session summary...</p>
          )}
          {coldDetailError && (
            <p role="alert" className="text-ui text-destructive">
              {coldDetailError.message}
            </p>
          )}
          {coldDetail && (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <h2 className="text-base font-medium text-foreground">
                    {coldDetail.title || `Session ${shortSessionId(coldDetail.root_id)}`}
                  </h2>
                  <span className="inline-flex items-center rounded border border-border bg-muted/60 px-1.5 py-0.5 text-xs font-medium text-muted-foreground">
                    Cold
                  </span>
                  {coldDetail.archive_month && (
                    <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
                      {coldDetail.archive_month}
                    </span>
                  )}
                </div>
                {canManage && (
                  <Button
                    {...settingsControlProps(
                      COLD_DETAIL_ENTRY,
                      "restore",
                      restoringRootId === coldDetail.root_id
                        ? { alternative: "pending" }
                        : undefined,
                    )}
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={restoringRootId === coldDetail.root_id || restoreTree.isPending}
                    onClick={() => handleRestore(coldDetail.root_id)}
                  >
                    <ArchiveRestoreIcon className="mr-1.5 h-3.5 w-3.5" />
                    {restoringRootId === coldDetail.root_id ? "Restoring..." : "Restore tree"}
                  </Button>
                )}
              </div>
              <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
                <span className="font-mono">Root {coldDetail.root_id}</span>
                {coldDetail.project && <span>Project {coldDetail.project}</span>}
                {coldDetail.agent_name && <span>Agent {coldDetail.agent_name}</span>}
                {coldDetail.git_branch && (
                  <span className="font-mono">{coldDetail.git_branch}</span>
                )}
                {coldDetail.archived_at && (
                  <span>Archived {formatUtcDate(coldDetail.archived_at)}</span>
                )}
              </div>
              <div className="rounded-md border border-border bg-muted/30 p-3 text-sm whitespace-pre-wrap text-foreground">
                {coldDetail.digest_text || "No indexed summary recorded."}
              </div>
              {restoredByRoot[coldDetail.root_id] && (
                <div
                  role="status"
                  className="flex flex-wrap items-center gap-2 text-xs text-emerald-700 dark:text-emerald-400"
                >
                  <CheckIcon className="h-3.5 w-3.5 shrink-0" />
                  <span>
                    Restored {restoredByRoot[coldDetail.root_id].inserted.length}{" "}
                    {restoredByRoot[coldDetail.root_id].inserted.length === 1
                      ? "session"
                      : "sessions"}
                  </span>
                  <Link
                    {...settingsControlProps(COLD_DETAIL_ENTRY, "open")}
                    to={`/c/${encodeURIComponent(coldDetail.root_id)}`}
                    className="underline underline-offset-2 hover:text-foreground"
                  >
                    Open session
                  </Link>
                </div>
              )}
              {!canManage && (
                <p className="text-xs text-muted-foreground">
                  Archived to cold storage — ask a workspace admin to restore full transcript.
                </p>
              )}
            </>
          )}
        </SettingsItem>
      )}

      {!canManage ? (
        !requestedRootId && (
          <p className="mt-6 text-ui text-muted-foreground">
            You don't have permission to browse or restore cold archives.
          </p>
        )
      ) : (
        <div className="mt-6 space-y-5">
          {archiveLoading && <p className="text-ui text-muted-foreground">Loading...</p>}
          {archiveError && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
            >
              {archiveError.message}
            </div>
          )}
          {archive && !archive.folder_ready && archive.blocked_detail && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-300"
            >
              <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{archive.blocked_detail}</span>
            </div>
          )}

          {archive && months.length === 0 && (
            <div className="rounded-lg border border-border bg-card p-6 text-center">
              <ArchiveIcon className="mx-auto h-6 w-6 text-muted-foreground" />
              <p className="mt-2 text-sm font-medium">No cold packs yet</p>
              <p className="mt-1 text-xs text-muted-foreground">
                Packed session trees appear here by month once a retention sweep runs.
              </p>
            </div>
          )}

          {months.length > 0 && (
            <>
              <div role="tablist" aria-label="Cold archive months" className="flex flex-wrap gap-2">
                {months.map((item) => {
                  const active = item.month === selectedMonth;
                  return (
                    <button
                      key={item.month}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      onClick={() => {
                        setSelectedMonth(item.month);
                        setRestoreError(null);
                      }}
                      className={`inline-flex cursor-pointer items-center gap-2 rounded-md border px-3 py-1.5 text-sm transition-colors ${
                        active
                          ? "border-primary bg-primary/10 font-medium text-foreground"
                          : "border-border bg-card text-muted-foreground hover:border-foreground/30 hover:text-foreground"
                      }`}
                    >
                      <span className="font-mono">{item.month}</span>
                      <span className="text-xs opacity-80">
                        {item.tree_count} {item.tree_count === 1 ? "tree" : "trees"} ·{" "}
                        {formatArchiveBytes(item.size_bytes)}
                      </span>
                    </button>
                  );
                })}
              </div>

              {restoreError && (
                <div
                  role="alert"
                  className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
                >
                  {restoreError}
                </div>
              )}

              {monthLoading && <p className="text-ui text-muted-foreground">Loading trees...</p>}
              {monthError && (
                <div
                  role="alert"
                  className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
                >
                  {monthError.message}
                </div>
              )}

              {monthData && (
                <div
                  data-testid="cold-archive-tree-list"
                  className="divide-y divide-border rounded-lg border border-border bg-card"
                >
                  {monthData.trees.length === 0 ? (
                    <p className="p-4 text-sm text-muted-foreground">
                      No session trees recorded in {monthData.month}.
                    </p>
                  ) : (
                    monthData.trees.map((tree) => {
                      const badge = treeStatusBadge(tree);
                      const allLive =
                        tree.member_count > 0 && tree.live_member_count >= tree.member_count;
                      const restoredInfo = restoredByRoot[tree.root_id];
                      const isRestoring = restoringRootId === tree.root_id;
                      const canRestore = !allLive && !isRestoring && !restoreTree.isPending;
                      return (
                        <div
                          key={tree.root_id}
                          className="flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:justify-between"
                        >
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span
                                className="min-w-0 truncate text-sm font-medium text-foreground"
                                title={tree.title || tree.root_id}
                              >
                                {tree.title || `Session ${shortSessionId(tree.root_id)}`}
                              </span>
                              <span
                                className={`inline-flex shrink-0 items-center rounded border px-1.5 py-0.5 text-xs font-medium ${badge.className}`}
                              >
                                {badge.label}
                              </span>
                            </div>
                            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                              <span className="font-mono" title={tree.root_id}>
                                {shortSessionId(tree.root_id)}
                              </span>
                              <span>
                                {tree.member_count}{" "}
                                {tree.member_count === 1 ? "session" : "sessions"}
                              </span>
                              <span>Last active {formatUtcDate(tree.last_activity)}</span>
                              <span>{formatArchiveBytes(tree.size_bytes)}</span>
                              {tree.missing_blob_count > 0 && (
                                <span className="text-amber-700 dark:text-amber-400">
                                  {tree.missing_blob_count} purged{" "}
                                  {tree.missing_blob_count === 1 ? "attachment" : "attachments"}
                                </span>
                              )}
                            </div>
                            {restoredInfo && (
                              <div
                                role="status"
                                className="flex flex-wrap items-center gap-2 pt-1 text-xs text-emerald-700 dark:text-emerald-400"
                              >
                                <CheckIcon className="h-3.5 w-3.5 shrink-0" />
                                <span>
                                  Restored {restoredInfo.inserted.length}{" "}
                                  {restoredInfo.inserted.length === 1 ? "session" : "sessions"}
                                  {restoredInfo.skipped_live.length > 0
                                    ? ` (${restoredInfo.skipped_live.length} already live)`
                                    : ""}
                                </span>
                                <Link
                                  to={`/c/${encodeURIComponent(tree.root_id)}`}
                                  className="underline underline-offset-2 hover:text-foreground"
                                >
                                  Open session
                                </Link>
                              </div>
                            )}
                          </div>
                          <div className="flex shrink-0 items-center gap-2">
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={!canRestore}
                              onClick={() => handleRestore(tree.root_id)}
                            >
                              <ArchiveRestoreIcon className="mr-1.5 h-3.5 w-3.5" />
                              {isRestoring
                                ? "Restoring..."
                                : allLive
                                  ? "Already live"
                                  : "Restore tree"}
                            </Button>
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </PageScroll>
  );
}
