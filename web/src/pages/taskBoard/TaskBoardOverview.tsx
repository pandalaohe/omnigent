import { ClockIcon, ExternalLinkIcon } from "lucide-react";
import { showToast } from "@/components/ui/toast";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import {
  closeNativeTask,
  patchAttentionItem,
  patchNativeTask,
  reopenNativeTask,
  taskRef,
} from "./taskAttentionApi";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import type { BoardPreferenceChange, BoardPreferences } from "./taskBoardPreferences";
import type {
  MergedOverview,
  OverviewTaskItem,
  OverviewWaitItem,
  WaitKindId,
} from "./taskBoardOverviewData";
import { TaskBoardHostRail } from "./TaskBoardHostRail";
import { TaskBoardTimeline, type TimelineTarget } from "./TaskBoardTimeline";
import { TaskBoardOverviewProgress } from "./TaskBoardOverviewProgress";
import { formatNumber, t } from "./taskBoardText";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { StoppedListProps } from "./TaskBoardStopped";
import type { SessionScope } from "./taskBoardSessionData";
import { TaskBoardDocumentsToday } from "./TaskBoardDocumentsToday";
import type { DocJumpTarget } from "./taskBoardDocumentsData";

export function unattendedTaskRevision(task: { updated?: string | null; sequence?: number }) {
  return JSON.stringify([task.updated ? Date.parse(task.updated) : null, task.sequence ?? 0]);
}

export interface MovingListProps {
  rows: unknown[];
  count: number;
  loading: boolean;
  failed: boolean;
  retry: () => void;
  now: number;
  projectNames: ReadonlyMap<string, string>;
  hostNames: ReadonlyMap<string, string>;
  onSelectSession: (id: string) => void;
  onSelectTask: (target: TimelineTarget) => void;
  onOpenSessions: () => void;
}

export function TaskBoardOverview({
  merged,
  hosts,
  accounts,
  preferences,
  hostsLoading,
  hostsFailed,
  onRetryHosts,
  stopped,
  movingList: _movingList,
  unattendedTasks,
  renderUnattendedActions: _renderUnattendedActions,
  hiddenUnattended: _hiddenUnattended = 0,
  digestAvailable = false,
  updatePreferences,
  saveFailed,
  onExpandTimeline,
  onSelectTask,
  onSelectProject,
  onSelectAsk,
  onSelectSession,
  onOpenSessions,
  onOpenDocuments,
}: {
  merged: MergedOverview;
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences: BoardPreferences;
  hostsLoading: boolean;
  hostsFailed: boolean;
  onRetryHosts: () => void;
  stopped: StoppedListProps;
  movingList?: MovingListProps;
  unattendedTasks?: OverviewTaskItem[];
  renderUnattendedActions?: (task: OverviewTaskItem) => React.ReactNode;
  hiddenUnattended?: number;
  digestAvailable?: boolean;
  updatePreferences: (change: BoardPreferenceChange) => boolean | void;
  saveFailed?: boolean;
  onExpandTimeline: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectProject: (projectKey: string) => void;
  onSelectAsk?: (askId: string) => void;
  onSelectSession?: (sessionId: string) => void;
  onOpenSessions?: (scope: SessionScope) => void;
  onOpenDocuments?: (target?: DocJumpTarget) => void;
}) {
  const { overview } = merged;
  const resolvedUnattended = unattendedTasks ?? overview.waiting.stalled ?? [];

  return (
    <section className="tb-ov-layout" aria-label={t("overview.region")}>
      <div className="tb-ov-main">
        <TaskBoardOverviewProgress
          digestAvailable={digestAvailable}
          merged={merged}
          stopped={stopped}
          unattendedTasks={resolvedUnattended}
          onSelectProject={onSelectProject}
          onSelectTask={onSelectTask}
          onSelectAsk={onSelectAsk}
          onSelectSession={onSelectSession ?? stopped.onSelectSession}
          onOpenSessions={onOpenSessions ?? (() => stopped.onOpenSessions())}
        />

        <section className="tb-ov-sect" aria-label={t("overview.timeline.title")}>
          <header className="tb-ov-sect-head">
            <h2>
              <ClockIcon className="size-4 shrink-0" aria-hidden="true" />
              {t("overview.timeline.title")}
            </h2>
            <button type="button" className="tb-ov-btn tb-ov-head-end" onClick={onExpandTimeline}>
              <ExternalLinkIcon className="size-3.5 shrink-0" aria-hidden="true" />
              {t("overview.timeline.expand")}
            </button>
          </header>
          <div className="tb-ov-sect-body">
            <TaskBoardTimeline
              timeline={merged.timeline}
              mode="narrow"
              onSelectTask={onSelectTask}
            />
          </div>
        </section>

        <TaskBoardDocumentsToday
          docsToday={overview.docs_today}
          preferences={preferences}
          onOpenDocuments={onOpenDocuments}
        />
      </div>

      <TaskBoardHostRail
        hosts={hosts}
        accounts={accounts}
        preferences={preferences}
        hostsLoading={hostsLoading}
        hostsFailed={hostsFailed}
        onRetryHosts={onRetryHosts}
        updatePreferences={updatePreferences}
        saveFailed={saveFailed}
      />
    </section>
  );
}

export function TaskBoardOverviewWaitDrawer({
  merged,
  filterKind,
  nativeAttentionOn = true,
  onClose,
  onSelectTask,
  onSelectSession,
}: {
  merged: MergedOverview;
  filterKind: WaitKindId | "all";
  nativeAttentionOn?: boolean;
  onClose: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectSession: (sessionId: string) => void;
}) {
  const client = useQueryClient();
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const groups =
    filterKind === "all"
      ? merged.waitKinds.filter((g) => !g.soft)
      : merged.waitKinds.filter((g) => g.id === filterKind);
  const title =
    filterKind === "stall"
      ? t("overview.waiting.drawerStalledTitle")
      : t("overview.waiting.drawerTitle");

  const invalidateBoard = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["taskBoard", "overview"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "tasks"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "tree"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "attention"] }),
    ]);
  };

  const handleStalledAction = async (
    task: NonNullable<OverviewWaitItem["task"]>,
    action: "shelve" | "close",
  ) => {
    const key = `${task.source}:${task.uid}`;
    if (busyKey === key) return;
    setBusyKey(key);
    const ref = taskRef({ "omnigent.ai:source": task.source, uid: task.uid });
    try {
      if (task.source === "native") {
        if (action === "shelve") {
          await patchNativeTask(task.uid, { shelved: true });
        } else {
          await closeNativeTask(task.uid, "cancelled");
        }
      } else {
        await patchAttentionItem(ref, {
          board_mark: action === "shelve" ? "shelved" : "closed",
        });
      }
      await invalidateBoard();
      showToast(
        <span className="flex items-center gap-2">
          <span>
            {t(
              action === "shelve"
                ? "overview.waiting.stalledActions.shelvedToast"
                : "overview.waiting.stalledActions.closedToast",
            )}
          </span>
          <button
            type="button"
            className="underline"
            onClick={() => {
              void (async () => {
                if (task.source === "native") {
                  if (action === "shelve") {
                    await patchNativeTask(task.uid, { shelved: false });
                  } else {
                    await reopenNativeTask(task.uid);
                  }
                } else {
                  await patchAttentionItem(ref, { board_mark: null });
                }
                await invalidateBoard();
              })();
            }}
          >
            {t("overview.waiting.stalledActions.undo")}
          </button>
        </span>,
      );
    } catch {
      showToast(t("overview.waiting.stalledActions.actionFailed"));
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <section className="tb-attention tb-ov-wait-panel" aria-label={title}>
      <header>
        <h2>{title}</h2>
        <button type="button" className="tb-ov-btn" onClick={onClose}>
          {t("detail.close")}
        </button>
      </header>
      <div className="tb-ov-wait-groups">
        {groups.map((group) => {
          const visibleItems = group.items;
          return (
            <div key={group.id} className="tb-ov-wait-group">
              <h3>
                <span>{t(`overview.waiting.${group.id}.title`)}</span>
                <span className="tb-ov-muted">{formatNumber(visibleItems.length)}</span>
              </h3>
              {visibleItems.length > 0 ? (
                <ul>
                  {visibleItems.map((item) => {
                    const taskKey = item.task ? `${item.task.source}:${item.task.uid}` : "";
                    const busy = Boolean(taskKey && busyKey === taskKey);
                    return (
                      <li key={item.id}>
                        <button
                          type="button"
                          onClick={() => {
                            if (item.task)
                              onSelectTask({ source: item.task.source, uid: item.task.uid });
                            else if (item.session) onSelectSession(item.session.id);
                          }}
                        >
                          {item.task?.key && <span className="tb-ov-key">{item.task.key}</span>}
                          <span className="tb-ov-wait-text">{item.text}</span>
                          {item.stale && (
                            <span className="tb-ov-pill tone-idle">
                              {t("overview.waiting.staleBadge")}
                            </span>
                          )}
                        </button>
                        {group.id === "stall" && item.task && (
                          <div className="mt-1 flex flex-wrap gap-1.5 pl-1 text-xs">
                            <button
                              type="button"
                              className="tb-ov-btn"
                              disabled={busy}
                              onClick={() =>
                                onSelectTask({ source: item.task!.source, uid: item.task!.uid })
                              }
                            >
                              {t("overview.waiting.stalledActions.resume")}
                            </button>
                            {nativeAttentionOn && (
                              <>
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={busy}
                                  onClick={() => void handleStalledAction(item.task!, "shelve")}
                                >
                                  {t("overview.waiting.stalledActions.shelve")}
                                </button>
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={busy}
                                  onClick={() => void handleStalledAction(item.task!, "close")}
                                >
                                  {t("overview.waiting.stalledActions.close")}
                                </button>
                              </>
                            )}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="tb-ov-empty">{t("overview.waiting.empty")}</p>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
