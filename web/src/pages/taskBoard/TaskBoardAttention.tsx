import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { CheckIcon, ChevronRightIcon } from "lucide-react";
import { useProjects } from "@/hooks/useConversations";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { FixedPane } from "./BoardPane";
import { boardSessionLink, TaskBoardActions, taskActions } from "./TaskBoardActions";
import { taskIdentity } from "./taskBoardData";
import type { AttentionRow } from "./boardAttentionData";
import { BOARD_SIDE_PANEL_ID, type useBoardSidePanel } from "./SidePanel";
import { BoardStateGlyph, hostLabel, Tag } from "./boardTags";
import { ageChipState, taskStartMs } from "./taskAttentionApi";
import { TaskAgeChip } from "./TaskAttentionGlyphs";
import { taskTitle } from "./TaskBoardDetail";
import { useBoardPreferences } from "./taskBoardPreferences";
import { t } from "./taskBoardText";

const orderKeys = ["byGroup", "byTime", "byHost"] as const;
type AttentionOrder = (typeof orderKeys)[number];

export function TaskBoardAttention({
  rows,
  sidePanel,
  orderable = false,
  clearedCount,
  inPanel = false,
}: {
  rows: AttentionRow[];
  sidePanel: ReturnType<typeof useBoardSidePanel>;
  orderable?: boolean;
  clearedCount?: number;
  inPanel?: boolean;
}) {
  const [order, setOrder] = useState<AttentionOrder>("byGroup");
  const [{ hostAliases, maxUnits }] = useBoardPreferences();
  const client = useQueryClient();
  const hosts = client.getQueryData<SystemStatusView>(["taskBoard", "system"])?.hosts ?? [];
  const { data: projects } = useProjects({ enabled: rows.some((row) => !!row.native?.project_id) });
  const entries = rows.map((row) => {
    const hostId = row.native?.host_id ?? undefined;
    const fullHost =
      hosts.find((host) => host.host_id === hostId)?.name ?? row.session?.host ?? hostId;
    return {
      row,
      host: hostLabel({ id: hostId, name: fullHost }, hostAliases),
      fullHost,
      project: (Array.isArray(projects) ? projects : []).find(
        (project) => project.id === row.native?.project_id,
      )?.name,
    };
  });
  const waitingTierRank = (row: AttentionRow) => {
    if (row.state === "forReview") return 3;
    if (row.watchedKind) return 2;
    if (row.state === "needsReply") return 1;
    return 0;
  };
  if (orderable)
    entries.sort((left, right) => {
      const tierOrder = waitingTierRank(left.row) - waitingTierRank(right.row);
      if (tierOrder) return tierOrder;
      const newest = (right.row.at ?? 0) - (left.row.at ?? 0);
      if (order === "byTime") return newest;
      if (order === "byHost") return left.host.localeCompare(right.host) || newest;
      return (
        (left.project ?? "").localeCompare(right.project ?? "") ||
        (left.row.group ?? "").localeCompare(right.row.group ?? "") ||
        newest
      );
    });
  return (
    <>
      {orderable && rows.length > 0 && (
        <label className="tb-attention-order">
          {t("attention.order")}
          <select
            value={order}
            onChange={(event) => setOrder(event.currentTarget.value as AttentionOrder)}
          >
            {orderKeys.map((value) => (
              <option key={value} value={value}>
                {t(`attention.${value}`)}
              </option>
            ))}
          </select>
        </label>
      )}
      {rows.length > 0 && (
        <FixedPane units={maxUnits} label={t(orderable ? "waiting.title" : "band.status")}>
          <ul className="tb-attention-list">
            {entries.map(({ row, host, fullHost, project }) => {
              const tier = row.state === "needsReply" || row.state === "forReview";
              const sessionId = row.session?.id;
              const task = tier && row.continuation?.id === sessionId ? undefined : row.task;
              const resumeTask =
                !row.continuation || (tier && !row.continuationLive) ? row.task : undefined;
              const continuation = task && row.continuation;
              const minutes =
                row.at === undefined
                  ? undefined
                  : Math.max(0, Math.floor((Date.now() - row.at) / 60_000));
              const content = (
                <>
                  <BoardStateGlyph kind="task" state={row.state ?? "waiting"} />
                  <span className="tb-attention-copy">
                    <b>{row.text}</b>
                    <small>{row.caption}</small>
                    <span className="tb-session-tags">
                      <Tag kind="host" text={host} title={fullHost} />
                      <Tag kind="project" text={project ?? ""} />
                      <Tag
                        kind="kind"
                        text={t(
                          row.session
                            ? row.session.parentId
                              ? "tag.subAgentSession"
                              : "tag.parentSession"
                            : "tag.externalTask",
                        )}
                      />
                      {row.from && (
                        <Tag kind="from" text={t("tag.provenanceYou", { from: row.from })} />
                      )}
                      {row.watchedKind && (
                        <span
                          className={`tb-tier-badge ${row.watchedKind === "overdue" || row.watchedKind === "unconfirmedReminder" ? "overdue" : "stall"}`}
                        >
                          {t(`attn.tier.${row.watchedKind}`)}
                        </span>
                      )}
                      {row.watchedKind &&
                        row.task &&
                        (() => {
                          const age = ageChipState(
                            taskStartMs(row.task),
                            row.effectiveExpectedBy ?? null,
                          );
                          return age ? (
                            <TaskAgeChip info={age} expectedBySec={row.effectiveExpectedBy} />
                          ) : null;
                        })()}
                    </span>
                  </span>
                  {minutes !== undefined && (
                    <time dateTime={new Date(row.at!).toISOString()}>
                      {t("detail.ago", { time: t("detail.toolMinutes", { count: minutes }) })}
                    </time>
                  )}
                  {!task && sessionId && (row.elicitationId || row.state === "needsReply") && (
                    <span className="tb-attention-request">{t("actions.goHandle")}</span>
                  )}
                  <ChevronRightIcon size={14} aria-hidden="true" />
                </>
              );
              return (
                <li key={row.id}>
                  {task ? (
                    <button
                      type="button"
                      title={row.text}
                      aria-expanded={sidePanel.item === taskIdentity(task)}
                      aria-controls={BOARD_SIDE_PANEL_ID}
                      onClick={(event) => {
                        if (sidePanel.item === taskIdentity(task)) sidePanel.close();
                        else if (inPanel) sidePanel.openNested(taskIdentity(task));
                        else sidePanel.open(taskIdentity(task), event.currentTarget);
                      }}
                    >
                      {content}
                    </button>
                  ) : sessionId ? (
                    <Link
                      {...boardExitProps()}
                      to={boardSessionLink(sessionId, row.elicitationId)}
                      title={row.text}
                    >
                      {content}
                    </Link>
                  ) : (
                    content
                  )}
                  {(continuation || resumeTask) && (
                    <div className="tb-attention-actions">
                      {continuation && (
                        <Link {...boardExitProps()} to={boardSessionLink(continuation.id)}>
                          {t("sessions.open", {
                            title: continuation.title || continuation.id,
                          })}
                        </Link>
                      )}
                      {resumeTask && (
                        <TaskBoardActions
                          actions={taskActions(resumeTask["omnigent.ai:actions"]).slice(0, 1)}
                          fallbackPrompt={taskTitle(resumeTask)}
                          actionLabel={t("actions.continueNew")}
                        />
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </FixedPane>
      )}
      {orderable && clearedCount != null && clearedCount > 0 && (
        <p className="tb-cleared-summary">
          <CheckIcon size={13} aria-hidden="true" />
          {t("attn.band.cleared", { count: clearedCount })}
        </p>
      )}
    </>
  );
}
