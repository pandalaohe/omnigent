import {
  DndContext,
  PointerSensor,
  pointerWithin,
  useSensor,
  type DragEndEvent,
} from "@dnd-kit/core";
import { arrayMove } from "@dnd-kit/sortable";
import { ChevronDownIcon, ChevronRightIcon, ChevronUpIcon, GripVerticalIcon } from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { randomUUID } from "@/lib/randomUUID";
import {
  editUsageBoardArrangement,
  type UsageBoardBand,
  type UsageBoardPreferences,
} from "@/lib/usageContextPreferences";
import { UsageTile } from "./UsageTile";
import type { UsageAmount } from "./usageActivityData";
import type { AccountMoney } from "./usageAnalysisData";
import type { UsageAccountView, UsageAttention } from "./usageBoardData";
import type { CostClass } from "./usagePricingData";
import {
  boardBands,
  IMPLICIT_BAND_ID,
  moveTile,
  placePool,
  removePoolGroup,
  seedBands,
  type RenderedBand,
} from "./usageBoardLayout";
import { bandPeakPercent, mergeDisplayTiles, renewalOf } from "./usageBoardSelect";
import { t } from "./usageText";
import { usePoolArrangementDrag, type PoolDropTarget } from "./usePoolArrangementDrag";

function GroupNameForm({
  initial = "",
  onSubmit,
  onCancel,
}: {
  initial?: string;
  onSubmit: (name: string) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState(initial);
  return (
    <form
      className="flex min-w-0 flex-wrap items-center gap-2"
      onSubmit={(event) => {
        event.preventDefault();
        if (name.trim()) onSubmit(name.trim());
      }}
    >
      <label className="flex min-w-0 items-center gap-2 text-sm">
        {t("poolGroupName")}
        <Input
          className="h-8 min-w-0"
          value={name}
          maxLength={40}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <Button size="sm" type="submit" disabled={!name.trim()}>
        {t("poolGroupSave")}
      </Button>
      <Button size="sm" variant="ghost" type="button" onClick={onCancel}>
        {t("poolGroupCancel")}
      </Button>
    </form>
  );
}

function GroupHeader({
  band,
  arranging,
  displayCount,
  peakPct,
  onToggle,
  children,
}: {
  band: RenderedBand;
  arranging: boolean;
  displayCount?: number;
  peakPct: number | null;
  onToggle: () => void;
  children?: ReactNode;
}) {
  const drag = usePoolArrangementDrag({ bandId: band.id }, arranging);
  return (
    <div
      ref={drag.ref}
      style={drag.style}
      className="usage-band-head flex-wrap"
      data-drag-over={drag.over || undefined}
    >
      {arranging ? (
        <>
          <button
            type="button"
            {...drag.handle}
            tabIndex={-1}
            className="usage-pool-grip"
            aria-label={t("poolDrag", { name: band.name })}
          >
            <GripVerticalIcon className="size-4" />
          </button>
          <span className="usage-band-title">
            {band.name}
            <span className="usage-band-count">{displayCount ?? band.accounts.length}</span>
          </span>
          {children}
        </>
      ) : (
        <button
          type="button"
          aria-expanded={band.open}
          className="usage-band-title"
          onClick={onToggle}
        >
          {band.open ? (
            <ChevronDownIcon className="size-4" />
          ) : (
            <ChevronRightIcon className="size-4" />
          )}
          {band.name}
          <span className="usage-band-count">{displayCount ?? band.accounts.length}</span>
          {!band.open && peakPct !== null ? (
            <span className="usage-band-max tabular-nums">
              {t("bandPeakPct", { pct: peakPct })}
            </span>
          ) : null}
        </button>
      )}
    </div>
  );
}

export function UsagePoolGroups({
  accounts,
  allAccounts,
  board,
  amounts,
  attention,
  selected,
  onOpen,
  density = "std",
  boardAccountClasses,
  boardAccountMoney,
  boardSummaryPending = false,
  boardSummaryReady = false,
  boardMoneyReady = false,
}: {
  accounts: UsageAccountView[];
  allAccounts?: UsageAccountView[];
  board: UsageBoardPreferences;
  amounts: Map<string, UsageAmount>;
  attention: Map<string, UsageAttention>;
  selected: string | null;
  onOpen: (account: string, group?: string) => void;
  density?: "std" | "mini";
  boardAccountClasses?: Record<string, CostClass | null>;
  boardAccountMoney?: Record<string, AccountMoney>;
  boardSummaryPending?: boolean;
  boardSummaryReady?: boolean;
  boardMoneyReady?: boolean;
}) {
  const [arranging, setArranging] = useState(false);
  const [disabledOpen, setDisabledOpen] = useState(false);
  const [collapsedBands, setCollapsedBands] = useState<Record<string, boolean>>({});
  const [creating, setCreating] = useState(false);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [saveError, setSaveError] = useState(false);
  const [movement, setMovement] = useState<{ id: string; direction: -1 | 1; message: string }>();
  const boardContainer = useRef<HTMLDivElement>(null);
  const allAccountsById = new Map(
    (allAccounts ?? accounts).map((account) => [account.id, account]),
  );
  const rawBands = boardBands(board, accounts, disabledOpen);
  const bands = rawBands.map((band) => {
    if (board.bands.length === 0 && !band.automatic && band.id in collapsedBands) {
      return { ...band, open: !collapsedBands[band.id] };
    }
    return band;
  });
  const editableCount = bands.filter((band) => !band.automatic).length;
  const sensor = useSensor(PointerSensor, { activationConstraint: { distance: 5 } });

  useLayoutEffect(() => {
    if (!movement) return;
    const tile = [
      ...(boardContainer.current?.querySelectorAll<HTMLElement>("[data-account]") ?? []),
    ].find((item) => item.dataset.account === movement.id);
    const preferred = movement.direction === 1 ? "forward" : "back";
    (
      tile?.querySelector<HTMLButtonElement>(`[data-pool-move="${preferred}"]:enabled`) ??
      tile?.querySelector<HTMLButtonElement>("[data-pool-move]:enabled")
    )?.focus();
  }, [movement]);

  function update(
    change: (bands: UsageBoardBand[], current: UsageBoardPreferences) => UsageBoardBand[],
    moved?: { account: UsageAccountView; direction: -1 | 1 },
  ) {
    setSaveError(false);
    void editUsageBoardArrangement((current) => change(seedBands(current, accounts), current))
      .then((saved) => {
        if (!moved) return;
        const destination = saved.find((band) => band.accounts.includes(moved.account.id));
        if (destination)
          setMovement({
            id: moved.account.id,
            direction: moved.direction,
            message: t("poolGroupMoved", {
              name: moved.account.display_name,
              group: destination.name,
            }),
          });
      })
      .catch(() => setSaveError(true));
  }

  function moveGroup(id: string, target: string | number) {
    update((stored) => {
      const from = stored.findIndex((band) => band.id === id);
      const to =
        typeof target === "number" ? from + target : stored.findIndex((band) => band.id === target);
      return from < 0 || to < 0 || to >= stored.length || from === to
        ? stored
        : arrayMove(stored, from, to);
    });
  }

  function drop({ active, over }: DragEndEvent) {
    if (!over || active.id === over.id) return;
    const source = active.data.current as PoolDropTarget | undefined;
    const target = over.data.current as PoolDropTarget | undefined;
    if (!source || !target) return;
    const account = source.accountId;
    if (account !== undefined) {
      update((stored) => placePool(stored, account, target.bandId, target.accountId));
    } else {
      moveGroup(source.bandId, target.bandId);
    }
  }

  return (
    <DndContext
      sensors={[sensor]}
      onDragEnd={drop}
      collisionDetection={(args) =>
        pointerWithin({
          ...args,
          droppableContainers:
            args.active.data.current?.accountId === undefined
              ? args.droppableContainers.filter(
                  (container) => container.data.current?.accountId === undefined,
                )
              : args.droppableContainers,
        })
      }
    >
      <div ref={boardContainer} className="usage-bands" data-testid="usage-overview">
        <p className="sr-only" role="status" data-testid="pool-arrangement-status">
          {movement?.message}
        </p>
        {saveError ? (
          <p role="alert" className="usage-caption">
            {t("poolGroupSaveError")}
          </p>
        ) : null}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            aria-pressed={arranging}
            onClick={() => {
              setArranging(!arranging);
              setCreating(false);
              setRenaming(null);
            }}
          >
            {t(arranging ? "poolArrangeDone" : "poolArrange")}
          </Button>
          {!creating && editableCount < 24 ? (
            <Button type="button" size="sm" variant="ghost" onClick={() => setCreating(true)}>
              {t("poolGroupAdd")}
            </Button>
          ) : null}
          {creating ? (
            <GroupNameForm
              onCancel={() => setCreating(false)}
              onSubmit={(name) => {
                update((stored) =>
                  stored.length >= 24
                    ? stored
                    : [
                        ...stored,
                        { id: randomUUID().replaceAll("-", ""), name, accounts: [], open: true },
                      ],
                );
                setCreating(false);
              }}
            />
          ) : null}
        </div>
        {bands.map((band, index) => {
          const displayItems = arranging
            ? band.accounts.map((bandAccount) => ({
                account: bandAccount,
                displayName: bandAccount.display_name,
                mergedPools: null,
              }))
            : mergeDisplayTiles(band.accounts, allAccountsById);
          return (
            <section key={band.id} className="usage-band">
              {band.automatic ||
              arranging ||
              board.bands.length > 0 ||
              band.id !== IMPLICIT_BAND_ID ||
              bands.length > 1 ? (
                <GroupHeader
                  band={band}
                  arranging={arranging && !band.automatic}
                  displayCount={displayItems.length}
                  peakPct={bandPeakPercent(band.accounts, allAccountsById)}
                  onToggle={() => {
                    if (band.automatic) {
                      setDisabledOpen((value) => !value);
                      return;
                    }
                    if (board.bands.length === 0) {
                      setCollapsedBands((current) => ({ ...current, [band.id]: band.open }));
                      return;
                    }
                    update((stored) =>
                      stored.map((item) =>
                        item.id === band.id ? { ...item, open: !item.open } : item,
                      ),
                    );
                  }}
                >
                  {renaming === band.id ? (
                    <GroupNameForm
                      initial={band.name}
                      onCancel={() => setRenaming(null)}
                      onSubmit={(name) => {
                        update((stored) =>
                          stored.map((item) => (item.id === band.id ? { ...item, name } : item)),
                        );
                        setRenaming(null);
                      }}
                    />
                  ) : (
                    <div className="flex flex-wrap items-center gap-1">
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        disabled={index === 0}
                        aria-label={t("tileMoveBack", { name: band.name })}
                        onClick={() => moveGroup(band.id, -1)}
                      >
                        <ChevronUpIcon />
                      </Button>
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        disabled={index === editableCount - 1}
                        aria-label={t("tileMoveForward", { name: band.name })}
                        onClick={() => moveGroup(band.id, 1)}
                      >
                        <ChevronDownIcon />
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => setRenaming(band.id)}
                      >
                        {t("poolGroupRename")}
                      </Button>
                      {board.bands.length > 0 ? (
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          onClick={() => update((stored) => removePoolGroup(stored, band.id))}
                        >
                          {t("poolGroupRemove")}
                        </Button>
                      ) : null}
                    </div>
                  )}
                </GroupHeader>
              ) : null}
              {(arranging && !band.automatic) || band.open ? (
                <div
                  className={cn(
                    "usage-tiles",
                    !arranging && density === "mini" && "usage-tiles-compact",
                  )}
                  data-density={arranging ? "std" : density}
                >
                  {displayItems.map((displayItem, position) => {
                    const tileAccount = displayItem.account;
                    const tileRenewal = displayItem.mergedPools
                      ? (displayItem.mergedPools
                          .map((poolEntry) =>
                            renewalOf(poolEntry.account, board.renewals[poolEntry.account.id]),
                          )
                          .find(Boolean) ?? null)
                      : renewalOf(tileAccount, board.renewals[tileAccount.id]);
                    const tileSelected =
                      selected === tileAccount.id ||
                      Boolean(
                        displayItem.mergedPools?.some(
                          (poolEntry) => poolEntry.account.id === selected,
                        ),
                      );
                    return (
                      <UsageTile
                        key={tileAccount.id}
                        account={tileAccount}
                        displayName={displayItem.displayName}
                        mergedPools={displayItem.mergedPools}
                        boardWindows={board.windows}
                        density={arranging ? "std" : density}
                        pinnedWindowId={board.windows[tileAccount.id]}
                        renewal={tileRenewal}
                        amount={amounts.get(tileAccount.id)}
                        attention={attention.get(tileAccount.id)}
                        amountsMap={amounts}
                        attentionMap={attention}
                        selected={tileSelected}
                        boardAccountClasses={boardAccountClasses}
                        boardAccountMoney={boardAccountMoney}
                        boardSummaryPending={boardSummaryPending}
                        boardSummaryReady={boardSummaryReady}
                        boardMoneyReady={boardMoneyReady}
                        allAccountsById={allAccountsById}
                        onOpen={() => onOpen(tileAccount.id)}
                        onOpenAccount={onOpen}
                        onOpenGroup={(group) => onOpen(tileAccount.id, group)}
                        arrangement={
                          arranging && !band.automatic
                            ? {
                                bandId: band.id,
                                back: index > 0 || position > 0,
                                forward:
                                  index < editableCount - 1 || position < band.accounts.length - 1,
                              }
                            : undefined
                        }
                        onMove={(direction) =>
                          update(
                            (stored, current) =>
                              moveTile(stored, accounts, current, tileAccount.id, direction),
                            { account: tileAccount, direction },
                          )
                        }
                      />
                    );
                  })}
                </div>
              ) : null}
            </section>
          );
        })}
      </div>
    </DndContext>
  );
}
