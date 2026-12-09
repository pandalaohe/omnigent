import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { usageRangeQuery } from "@/pages/usageBoard/UsageRangeControl";
import type { UsageActivity } from "@/pages/usageBoard/usageActivityData";
import { useBoardCadence } from "./taskBoardPreferences";
import type { SourceCache } from "./taskBoardSnapshotData";
import { readBoardJson, type BoardData, type BoardTask, type TaskSource } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { localDay } from "./taskBoardActivityData";
import { TaskBoardHistory, type HistoryDetailSelection } from "./TaskBoardHistory";
import { TaskBoardToday } from "./TaskBoardToday";
import { t } from "./taskBoardText";
import "./taskBoardActivity.css";

const EMPTY_HIDDEN: string[] = [];

export function TaskBoardActivity({
  view,
  tasks,
  sessions,
  onSelect,
  inlineDetail,
  detailSelection,
  sourceCaches,
  sources,
  hiddenSources = EMPTY_HIDDEN,
}: {
  view: "history" | "today";
  tasks: BoardTask[];
  sessions: BoardSession[];
  onSelect: (task: BoardTask, contextTasks?: BoardTask[]) => void;
  inlineDetail?: ReactNode;
  detailSelection?: HistoryDetailSelection;
  sourceCaches?: Record<string, SourceCache>;
  sources?: TaskSource[];
  hiddenSources?: string[];
}) {
  const cadence = useBoardCadence(),
    info = useServerInfo(),
    [detail, setDetail] = useState(false);
  const excluded = view === "history" ? hiddenSources : EMPTY_HIDDEN;
  const caches = Object.fromEntries(
      Object.entries(sourceCaches ?? {}).filter(([id]) => !excluded.includes(id)),
    ),
    visible = tasks.filter((task) => !excluded.includes(task["omnigent.ai:source"]));
  const now = Date.now(),
    today = localDay(now);
  const usage = useQuery({
    queryKey: ["taskBoard", "todayCost", today],
    enabled: view === "today" && info !== "loading" && !!info.usage_board_enabled,
    retry: false,
    queryFn: () =>
      readBoardJson<UsageActivity>(`/v1/me/usage/activity?${usageRangeQuery({ key: "today" })}`),
    refetchInterval: cadence,
  });
  const select = (task: BoardTask, contextTasks?: BoardTask[]) => {
    setDetail(true);
    onSelect(task, contextTasks);
  };
  const list = useQueryClient().getQueryData<BoardData>(["taskBoard", "list"]);
  const sourceLabels = Object.fromEntries([
    ...(list?.sources ?? []).filter((s) => s.name).map((s) => [s.id, s.name!] as const),
    ...Object.entries(caches)
      .map(([id, cache]) => [id, cache.display.identity?.label] as const)
      .filter((entry): entry is [string, string] => Boolean(entry[1])),
  ]);
  return (
    <section className="tb-activity-final" aria-label={t("view." + view)}>
      {view === "today" && usage.isError && (
        <p role="alert">
          {t("today.costFailed")}{" "}
          <button type="button" onClick={() => void usage.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      {view === "history" ? (
        <TaskBoardHistory
          tasks={visible}
          sessions={sessions}
          sources={sources}
          now={now}
          onSelect={select}
          detailSelection={detailSelection}
        />
      ) : (
        <TaskBoardToday
          tasks={visible}
          sessions={sessions}
          caches={caches}
          now={now}
          usage={usage.data}
          onSelect={select}
          sourceLabels={sourceLabels}
        />
      )}{" "}
      {detail && inlineDetail}
    </section>
  );
}
