import { useEffect } from "react";
import { create } from "zustand";
import type { SessionTaskList } from "@/lib/sessionJournal";

export const TASK_COUNT_COLOR = "text-amber-700 dark:text-amber-300";
export function unfinishedLabel({
  plan,
  progress,
}: {
  plan: SessionTaskList["plan"];
  progress: readonly SessionTaskList["progress"][number][];
}) {
  if (!plan || progress.length <= 50) return null;
  const count = progress.filter((item) => item.state !== "done").length;
  return `Unfinished ${count}`;
}

// Share the transcript's count with the tab strip without starting another journal query.
const labels = create<Record<string, string | null>>(() => ({}));

export function usePublishTaskCount(id: string | null, tasks: SessionTaskList) {
  const label = unfinishedLabel(tasks);
  useEffect(() => {
    if (!id || (labels.getState()[id] ?? null) === label) return;
    labels.setState({ [id]: label });
  }, [id, label]);
}

export function useTaskCount(id: string | null | undefined) {
  return labels((state) => (id ? state[id] : null));
}
