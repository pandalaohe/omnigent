import type { TaskHistory } from "./taskBoardData";
import type { SourceCache } from "./taskBoardSnapshotData";

export interface BoardEvent extends TaskHistory {
  source: string;
  uid: string;
}
export interface ClosedDay {
  day: string;
  source: string;
  closed: number;
}
export const localDay = (value: string | number | Date) => {
  const date = new Date(value);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
};

/** Repository labels identify totals independently of task/source membership. */
export function repositoryCommitTotals(caches: Record<string, SourceCache>, now: number) {
  const today = localDay(now);
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const repositories = new Map<string, number | null>();
  const observed = new Map<string, number | null>();
  let partial = Object.keys(caches).length === 0;
  for (const cache of Object.values(caches)) {
    const days = cache.display.repositoryDailyCommits ?? [];
    if (!days.length) partial = true;
    for (const day of days) {
      repositories.set(day.repository, null);
      if (day.date !== today) continue;
      const compatible =
        new Intl.DateTimeFormat("en", { timeZone: day.timeZone }).resolvedOptions().timeZone ===
          zone && Date.parse(day.collectedAt) <= now;
      const value = compatible ? day.totalCommits : null;
      observed.set(
        day.repository,
        observed.has(day.repository) && observed.get(day.repository) !== value ? null : value,
      );
    }
  }
  for (const [repository, count] of observed) repositories.set(repository, count);
  const rows = [...repositories].map(([repository, count]) => ({ repository, count }));
  rows.sort(
    (a, b) => (b.count ?? -1) - (a.count ?? -1) || a.repository.localeCompare(b.repository),
  );
  const known = rows.filter((row) => row.count !== null);
  const total = known.length ? known.reduce((sum, row) => sum + row.count!, 0) : null;
  return { rows, total, partial: partial || known.length !== rows.length };
}
