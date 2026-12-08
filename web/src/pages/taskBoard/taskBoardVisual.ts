import { isBlankDetailValue } from "./taskBoardPresentation";
import type { BoardTask } from "./taskBoardData";
import type { TaskDisplay } from "./taskBoardDisplay";

/** Twelve board colours for hashed group, session and identity marks. */
export const boardColors = [
  "#ee352e",
  "#0091c8",
  "#00933c",
  "#b933ad",
  "#ff6319",
  "#2f7fd4",
  "#d4972a",
  "#00a1a7",
  "#7c5cdb",
  "#df3c85",
  "#6cbe45",
  "#996633",
];
/** The same colours in source order: largest sources take the first slots. */
export const sourcePalette = [
  "#ee352e",
  "#0091c8",
  "#00933c",
  "#b933ad",
  "#ff6319",
  "#d4972a",
  "#00a1a7",
  "#7c5cdb",
  "#df3c85",
  "#6cbe45",
  "#996633",
  "#2f7fd4",
];
export function boardSourceColors(tasks: BoardTask[]) {
  const counts = new Map<string, number>();
  for (const task of tasks)
    counts.set(task["omnigent.ai:source"], (counts.get(task["omnigent.ai:source"]) ?? 0) + 1);
  const order = [...counts]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([id]) => id);
  return new Map(order.map((id, index) => [id, sourcePalette[index] ?? "var(--muted-foreground)"]));
}

type DetailRows = NonNullable<TaskDisplay["rows"]>;

export function isFileDetailRow(row: DetailRows[number]) {
  return row.file !== undefined || /^path(?:[._-]|$)/.test(row.id);
}

export function boardFiles(rows: DetailRows, fallbackHost?: string) {
  const seen = new Set<string>();
  const files = rows
    .filter(
      (row) => isFileDetailRow(row) && (row.file !== undefined || !isBlankDetailValue(row.value)),
    )
    .flatMap((row) => {
      const path = row.value;
      const host = row.file?.host ?? fallbackHost;
      const key = JSON.stringify([host ?? null, path]);
      if (seen.has(key)) return [];
      seen.add(key);
      const base = path.split(/[\\/]/).at(-1) || path;
      const ext = base.match(/\.([a-z0-9]+)$/i)?.[1] ?? "";
      return [
        {
          key,
          host,
          path,
          name: row.file?.name ?? base,
          kind: row.label,
          ext,
          old: row.file?.archived ?? false,
          version: row.file?.versionLabel,
        },
      ];
    });
  return files.map((file) => ({
    ...file,
    showExt: files.some(
      (other) =>
        other.path !== file.path &&
        other.old === file.old &&
        other.name === file.name &&
        other.kind === file.kind &&
        other.ext !== file.ext,
    ),
  }));
}
