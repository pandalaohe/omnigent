import { ChevronRightIcon, PencilIcon, TriangleAlertIcon } from "lucide-react";
import { useEffect, useState, type ReactElement, type ReactNode } from "react";

import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import type { LayeredLevel } from "@/lib/layeredValues";
import { cn } from "@/lib/utils";
import type { SettingsControlProps } from "@/pages/settings/search/settingsControl";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { AGENT_CALLING_DEFAULTS_ENTRY } from "@/pages/settings/search/catalog/harnesses";

export interface LayeredTableRow {
  id: string;
  label: string;
  content?: ReactNode;
  link?: ReactNode;
  detail?: ReactNode;
  mark?: boolean;
  /** Spoken and hover text for a level whose values show only as marks. */
  summary?: string;
  action?: ReactNode;
}

export interface LayeredTableColumn {
  id: string;
  label: string;
  content?: ReactNode;
  detail?: ReactNode;
  mark?: boolean;
  summary?: string;
  hostWins?: boolean;
}

export interface LayeredCell {
  content: ReactNode;
  mark?: boolean;
  summary?: string;
  clash?: string;
  unavailable?: string;
}

export type LayeredCellLevel = Extract<LayeredLevel, { level: "cell" }>;

export interface LayeredDetailRow {
  id: string;
  content: ReactNode;
  /** When true and `foldUnavailableBy` is active, this row joins the collapsed "Not installed" group. */
  unavailable?: boolean;
}

export interface LayeredTableProps {
  label: string;
  cornerLabel: string;
  cornerDetail?: ReactNode;
  cornerMark?: boolean;
  /** Shown instead of `cornerLabel`, which still names the corner for assistive tech. */
  cornerContent?: ReactNode;
  cornerSummary?: string;
  /** The line beside the tools, left of the table. */
  note?: ReactNode;
  /** Page actions, placed before `Select cells`. */
  tools?: ReactNode;
  /** Entries the page adds after the shared dot legend. */
  legend?: ReactNode;
  rows: readonly LayeredTableRow[];
  /** Rows with their own settings link and no layered values. */
  detailRows?: readonly LayeredDetailRow[];
  columns: readonly LayeredTableColumn[];
  renderCell: (row: string, col: string) => LayeredCell;
  renderEditor: (at: LayeredLevel, trigger: ReactElement) => ReactNode;
  selectionActions?: (selected: readonly LayeredCellLevel[], clear: () => void) => ReactNode;
  className?: string;
  testId?: string;
  readOnly?: boolean;
  /** Column ids, shown or not, that decide folding: a row unavailable on every one of them joins one collapsed "Not installed" group at the bottom. */
  foldUnavailableBy?: readonly string[];
  /** Optional settings-search control props for the fold toggle button. */
  foldControlProps?: (foldedCount: number) => SettingsControlProps;
  settingsAgents?: boolean;
}

function selectionKey(row: string, col: string): string {
  return JSON.stringify([row, col]);
}

/** The one mark for a value set at this level; `LayeredOwn` and the legend use it. */
export function LayeredMark() {
  return <span aria-hidden="true" className="size-1.5 shrink-0 rounded-full bg-pink-500" />;
}

function OwnDot() {
  return (
    <span
      aria-hidden="true"
      className="absolute -top-0.5 -right-1 size-1.5 rounded-full bg-pink-500 ring-1 ring-background"
    />
  );
}

/** A green light when on; hollow when off, so it does not rely on colour. */
export function LayeredLight({ on }: { on: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "size-2 shrink-0 rounded-full",
        on ? "bg-success" : "border-[1.5px] border-muted-foreground",
      )}
    />
  );
}

/** One fixed switch: a letter and its light, dotted when this level sets it. */
export function LayeredSwitch({ letter, on, own }: { letter: string; on: boolean; own?: boolean }) {
  return (
    <span
      className={cn(
        "relative inline-flex items-center gap-1 pr-1 text-sm leading-5",
        on || own ? "text-foreground" : "text-muted-foreground",
        own && "font-semibold",
      )}
    >
      {letter}
      <LayeredLight on={on} />
      {own && <OwnDot />}
    </span>
  );
}

const CHIP_TONES = {
  plain: "border-border",
  first: "border-violet-400 bg-violet-500/10",
  second: "border-companion/70 bg-companion/10",
};

/** One short value in a fixed slot; the frame tells which field it is. */
export function LayeredChip({
  tone = "plain",
  own,
  title,
  children,
}: {
  tone?: keyof typeof CHIP_TONES;
  own?: boolean;
  title?: string;
  children: ReactNode;
}) {
  return (
    <span
      title={title}
      className={cn(
        "relative inline-flex h-5 min-w-11 shrink-0 items-center justify-center gap-0.5 rounded border px-1 text-sm leading-none tabular-nums",
        CHIP_TONES[tone],
        own ? "font-semibold text-foreground" : "text-muted-foreground",
      )}
    >
      {children}
      {own && <OwnDot />}
    </span>
  );
}

/** A value that differs from what its level would inherit. */
export function LayeredOwn({ children }: { children: ReactNode }) {
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5 font-semibold text-foreground">
      <LayeredMark />
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </span>
  );
}

function LevelState({ children, mark }: { children: ReactNode; mark?: boolean }) {
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-sm font-normal text-muted-foreground">
      {mark ? <LayeredOwn>{children}</LayeredOwn> : children}
    </span>
  );
}

function LevelLabel({ label, children }: { label: string; children: ReactNode }) {
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="block min-w-0 overflow-hidden text-ellipsis whitespace-nowrap">
            {children}
          </span>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

const LEVEL_CELL = "h-px border-b border-border bg-background p-0 text-left align-top font-normal";
const FIRST_COLUMN = "sticky left-0 min-w-34 max-w-34 border-r md:min-w-50 md:max-w-none";
const BODY_COLUMN = "min-w-37.5";
const LEVEL_NAME = "flex min-w-0 items-center gap-1.5 text-ui font-medium text-foreground";

/** Field-neutral layered grid; pages own values, editors and bulk mutations. */
export function LayeredTable({
  label,
  cornerLabel,
  cornerDetail,
  cornerMark,
  cornerContent,
  cornerSummary,
  note,
  tools,
  legend,
  rows,
  detailRows,
  columns,
  renderCell,
  renderEditor,
  selectionActions,
  className,
  testId,
  readOnly = false,
  foldUnavailableBy,
  foldControlProps,
  settingsAgents,
}: LayeredTableProps) {
  const firstColumn = cn(
    FIRST_COLUMN,
    rows.some((row) => row.action) && "min-w-50 max-w-50 md:min-w-68 md:max-w-68",
  );
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [unfolded, setUnfolded] = useState(false);
  const foldColumns = foldUnavailableBy?.length ? foldUnavailableBy : undefined;
  const topRows: LayeredTableRow[] = [];
  const foldedRows: LayeredTableRow[] = [];
  for (const row of rows) {
    const installed =
      !foldColumns || foldColumns.some((col) => !renderCell(row.id, col).unavailable);
    (installed ? topRows : foldedRows).push(row);
  }
  const topDetailRows: LayeredDetailRow[] = [];
  const foldedDetailRows: LayeredDetailRow[] = [];
  for (const row of detailRows ?? []) {
    const installed = !foldColumns || !row.unavailable;
    (installed ? topDetailRows : foldedDetailRows).push(row);
  }
  const foldedCount = foldedRows.length + foldedDetailRows.length;
  // Folded rows stay out of header and corner selection while they are hidden.
  const shownRows = unfolded ? [...topRows, ...foldedRows] : topRows;
  const availableLevels: LayeredCellLevel[] = shownRows.flatMap((row) =>
    columns.flatMap((col) =>
      renderCell(row.id, col.id).unavailable
        ? []
        : [{ level: "cell" as const, row: row.id, col: col.id }],
    ),
  );
  const availableKeys = new Set(availableLevels.map(({ row, col }) => selectionKey(row, col)));
  const selectedLevels: LayeredCellLevel[] = [...selected]
    .filter((key) => availableKeys.has(key))
    .map((key) => {
      const [row, col] = JSON.parse(key) as [string, string];
      return { level: "cell", row, col };
    });

  useEffect(() => {
    const available = new Set(availableLevels.map(({ row, col }) => selectionKey(row, col)));
    setSelected((current) => {
      const next = new Set([...current].filter((key) => available.has(key)));
      return next.size === current.size ? current : next;
    });
  }, [availableLevels]);

  function toggleCells(levels: readonly LayeredCellLevel[]) {
    const keys = levels.map(({ row, col }) => selectionKey(row, col));
    const allSelected = keys.length > 0 && keys.every((key) => selected.has(key));
    const next = new Set(selected);
    for (const key of keys) {
      if (allSelected) next.delete(key);
      else next.add(key);
    }
    setSelected(next);
  }

  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
  }

  function editorButton(
    at: LayeredLevel,
    content: ReactNode,
    ariaLabel: string,
    clash?: string,
    levels?: readonly LayeredCellLevel[],
    cellTestId?: string,
    summary?: string,
  ) {
    const isSelected =
      !!levels?.length && levels.every(({ row, col }) => selected.has(selectionKey(row, col)));
    const fullName = summary ? `${ariaLabel}: ${summary}` : ariaLabel;
    const templated = settingsAgents && (at.level === "row" || at.level === "cell");
    const runtime = fullName.replace(/^(Edit |Select )/, "");
    const button = (
      <button
        type="button"
        {...(templated
          ? at.level === "row"
            ? settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "agentEdit", {
                runtime,
                variant: selecting ? "select" : undefined,
              })
            : settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "agentCell", {
                runtime,
                variant: selecting ? "select" : undefined,
              })
          : { "aria-label": fullName })}
        title={fullName}
        aria-pressed={selecting ? isSelected : undefined}
        disabled={selecting && levels?.length === 0}
        data-testid={cellTestId}
        className={cn(
          "lt-b flex size-full min-h-11 min-w-0 flex-col items-start justify-center gap-0.5 px-2.5 py-1.75 text-left outline-none transition-colors hover:bg-muted aria-expanded:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
          clash && "pr-11 md:pr-8",
          isSelected && selecting && "bg-primary/20 ring-1 ring-inset ring-primary",
          "disabled:pointer-events-none disabled:opacity-50",
        )}
        onClick={() => {
          if (selecting && levels) toggleCells(levels);
        }}
      >
        {content}
      </button>
    );

    if (selecting) return button;
    return renderEditor(at, button);
  }

  function renderRow(row: LayeredTableRow, folded = false) {
    const rowHeading = (
      <>
        <span className={LEVEL_NAME}>
          <LevelLabel label={row.label}>{row.content ?? row.label}</LevelLabel>
        </span>
        {row.detail && <LevelState mark={row.mark}>{row.detail}</LevelState>}
      </>
    );
    return (
      <tr key={`row:${row.id}`} className="[&:last-child>*]:border-b-0">
        <th scope="row" className={cn("lt-c z-10", LEVEL_CELL, firstColumn)}>
          <div
            className={cn(
              "flex size-full min-w-0 items-stretch",
              row.link && row.action && !selecting && "flex-col md:flex-row",
            )}
          >
            <div className="min-w-0 flex-1">
              {row.link && !selecting ? (
                <div
                  data-testid={folded || readOnly ? `layered-row-${row.id}` : undefined}
                  data-agent-row={row.id}
                  className="flex min-h-11 min-w-0 items-stretch"
                >
                  <div className="flex min-w-0 flex-1 flex-col justify-center gap-0.5">
                    {row.link}
                    {row.detail && (
                      <div className="px-2.5 pb-1.5">
                        <LevelState mark={row.mark}>{row.detail}</LevelState>
                      </div>
                    )}
                  </div>
                  {!folded && !readOnly && (
                    <div className="w-8 shrink-0">
                      {editorButton(
                        { level: "row", row: row.id },
                        <PencilIcon className="size-3.5" aria-hidden />,
                        `Edit ${row.label}`,
                        undefined,
                        undefined,
                        `layered-row-${row.id}`,
                        row.summary,
                      )}
                    </div>
                  )}
                </div>
              ) : folded ? (
                <div
                  data-testid={`layered-row-${row.id}`}
                  className="flex size-full min-h-11 min-w-0 flex-col items-start justify-center gap-0.5 px-2.5 py-1.75 text-left"
                >
                  {rowHeading}
                </div>
              ) : (
                editorButton(
                  { level: "row", row: row.id },
                  rowHeading,
                  selecting ? `Select ${row.label} cells` : `Edit ${row.label}`,
                  undefined,
                  columns.flatMap((col) =>
                    renderCell(row.id, col.id).unavailable
                      ? []
                      : [{ level: "cell" as const, row: row.id, col: col.id }],
                  ),
                  `layered-row-${row.id}`,
                  row.summary,
                )
              )}
            </div>
            {row.action && (
              <div className="flex shrink-0 self-end md:self-stretch">{row.action}</div>
            )}
          </div>
        </th>
        {columns.map((col) => {
          const cell = renderCell(row.id, col.id);
          const at: LayeredCellLevel = { level: "cell", row: row.id, col: col.id };
          return (
            <td key={col.id} className={cn("relative", LEVEL_CELL, BODY_COLUMN)}>
              {cell.unavailable ? (
                <span className="flex size-full min-h-11 items-center px-2.5 py-1.75 text-muted-foreground">
                  {cell.unavailable}
                </span>
              ) : (
                <>
                  {editorButton(
                    at,
                    <LevelState mark={cell.mark}>{cell.content}</LevelState>,
                    selecting
                      ? `Select ${row.label} on ${col.label}`
                      : `Edit ${row.label} on ${col.label}`,
                    cell.clash,
                    [at],
                    `layered-cell-${row.id}-${col.id}`,
                    cell.summary,
                  )}
                  {cell.clash && (
                    <HelpTip
                      label={`Warning: ${cell.clash}`}
                      icon={<TriangleAlertIcon className="size-3.5" />}
                      className="absolute top-0 right-0 size-11 text-warning hover:text-warning md:top-2 md:right-2 md:size-4"
                    >
                      <span className="block whitespace-pre-line">{cell.clash}</span>
                      {!selecting && (
                        <span className="mt-2 block text-muted-foreground">
                          Click this cell to set it here.
                        </span>
                      )}
                    </HelpTip>
                  )}
                </>
              )}
            </td>
          );
        })}
      </tr>
    );
  }

  function renderDetailRow(row: LayeredDetailRow) {
    return (
      <tr key={`detail:${row.id}`} data-settings-region-row className="[&:last-child>*]:border-b-0">
        <th scope="row" className={cn("lt-c z-10", LEVEL_CELL, firstColumn)}>
          {row.content}
        </th>
        {columns.map((col) => (
          <td key={col.id} className={cn(LEVEL_CELL, BODY_COLUMN)} />
        ))}
      </tr>
    );
  }

  return (
    <div className={cn("flex min-w-0 flex-col gap-2", className)} data-testid={testId}>
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5 text-sm text-muted-foreground">
          {note}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {tools}
          {!readOnly && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="min-h-11 md:min-h-7"
              aria-label={selecting ? "Done selecting" : "Select cells"}
              data-settings-control={
                settingsAgents ? "agent-calling-defaults:selectCells" : undefined
              }
              onClick={() => (selecting ? stopSelecting() : setSelecting(true))}
            >
              {selecting ? "Done" : "Select"}
            </Button>
          )}
        </div>
      </div>
      {selecting && (
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 rounded-lg border border-border bg-muted px-2.5 py-1.5 text-sm">
          <span className="font-semibold text-foreground" aria-live="polite">
            {selectedLevels.length} selected
          </span>
          <span className="text-muted-foreground">Click cells, a header or the corner.</span>
          <span className="ml-auto flex flex-wrap items-center gap-1.5">
            {selectionActions?.(selectedLevels, () => setSelected(new Set()))}
          </span>
        </div>
      )}
      <div className="max-w-full overflow-x-auto rounded-lg border border-border">
        <table
          aria-label={label}
          className="w-full table-fixed border-separate border-spacing-0 text-sm"
          style={{ minWidth: `${200 + columns.length * 180}px` }}
        >
          <colgroup>
            <col style={{ width: 200 }} />
            {columns.map((col) => (
              <col key={col.id} style={{ width: 180 }} />
            ))}
          </colgroup>
          <thead>
            <tr>
              <th className={cn("lt-c z-20", LEVEL_CELL, firstColumn)}>
                {editorButton(
                  { level: "corner" },
                  <>
                    <span className={LEVEL_NAME}>{cornerContent ?? cornerLabel}</span>
                    {cornerDetail && <LevelState mark={cornerMark}>{cornerDetail}</LevelState>}
                  </>,
                  selecting ? "Select every available cell" : `Edit ${cornerLabel}`,
                  undefined,
                  availableLevels,
                  "layered-corner",
                  cornerSummary,
                )}
              </th>
              {columns.map((col) => (
                <th key={col.id} scope="col" className={cn(LEVEL_CELL, BODY_COLUMN)}>
                  {editorButton(
                    { level: "col", col: col.id },
                    <>
                      <span className={LEVEL_NAME}>
                        <LevelLabel label={col.label}>{col.content ?? col.label}</LevelLabel>
                        {col.hostWins && (
                          <LayeredChip own title="Host wins">
                            H
                          </LayeredChip>
                        )}
                      </span>
                      {col.detail && <LevelState mark={col.mark}>{col.detail}</LevelState>}
                    </>,
                    selecting ? `Select ${col.label} cells` : `Edit ${col.label}`,
                    undefined,
                    shownRows.flatMap((row) =>
                      renderCell(row.id, col.id).unavailable
                        ? []
                        : [{ level: "cell" as const, row: row.id, col: col.id }],
                    ),
                    `layered-col-${col.id}`,
                    col.summary,
                  )}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {/* One keyed list, so a row keeps its controls when it moves between groups. */}
            {[
              ...topRows.map((row) => renderRow(row)),
              ...topDetailRows.map(renderDetailRow),
              foldedCount > 0 && (
                <tr key="fold" className="[&:last-child>*]:border-b-0">
                  <td colSpan={columns.length + 1} className={cn(LEVEL_CELL, "bg-muted/40")}>
                    <button
                      type="button"
                      {...foldControlProps?.(foldedCount)}
                      aria-expanded={unfolded}
                      data-testid="layered-fold-toggle"
                      className="sticky left-0 flex min-h-11 w-fit items-center gap-1.5 px-2.5 text-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                      onClick={() => setUnfolded((current) => !current)}
                    >
                      <ChevronRightIcon
                        aria-hidden
                        className={cn(
                          "size-4 shrink-0 transition-transform",
                          unfolded && "rotate-90",
                        )}
                      />
                      <span>Not installed ({foldedCount})</span>
                    </button>
                  </td>
                </tr>
              ),
              ...(unfolded
                ? [
                    ...foldedRows.map((row) => renderRow(row, true)),
                    ...foldedDetailRows.map(renderDetailRow),
                  ]
                : []),
            ]}
          </tbody>
        </table>
      </div>
      {!readOnly && (
        <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted-foreground">
          <span className="inline-flex items-center gap-1.5">
            <LayeredMark />
            Differs from above
          </span>
          {legend}
        </p>
      )}
    </div>
  );
}
