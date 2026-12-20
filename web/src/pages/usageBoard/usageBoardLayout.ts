// Turning the stored arrangement into what the board renders: which band each
// account sits in and in what order. A user who never arranged anything gets
// one band in the server's order, so a fresh board needs no setup.

import type { UsageAccountView } from "./usageBoardData";
import type { UsageAmount } from "./usageActivityData";
import type { UsageBoardBand, UsageBoardPreferences } from "@/lib/usageContextPreferences";
import { arrayMove } from "@dnd-kit/sortable";
import { t } from "./usageText";

export const IMPLICIT_BAND_ID = "all";

const ARCHIVE_BAND_PATTERN = /归档|停止|已停用|archiv|disabl|stop/i;

export function isStoppedOrArchived(account: UsageAccountView): boolean {
  return account.state === "disabled" || account.state === "archived";
}

function isArchiveBandName(name: string): boolean {
  return ARCHIVE_BAND_PATTERN.test(name.trim());
}

export interface RenderedBand {
  id: string;
  name: string;
  open: boolean;
  accounts: UsageAccountView[];
  automatic?: boolean;
}

/** Accounts the user left switched on. */
export function onBoardAccounts(
  board: UsageBoardPreferences,
  accounts: UsageAccountView[],
): UsageAccountView[] {
  const hidden = new Set(board.hidden);
  return accounts.filter((account) => !hidden.has(account.id));
}

/** Sources with no recent usable reading or measured activity can be inspected together. */
export function splitBoardAccounts(
  board: UsageBoardPreferences,
  accounts: UsageAccountView[],
  amounts: ReadonlyMap<string, UsageAmount>,
  generatedAt: number,
  waitingForActivity: boolean,
) {
  const placed = new Set(board.bands.flatMap((band) => band.accounts));
  const cutoff = generatedAt - 7 * 86_400;
  const main: UsageAccountView[] = [];
  const quiet: UsageAccountView[] = [];
  for (const account of accounts) {
    const totals = amounts.get(account.id)?.totals;
    const active =
      (account.last_activity_at ?? 0) >= cutoff ||
      (totals?.tokens ?? 0) > 0 ||
      (totals?.requests ?? 0) > 0 ||
      (totals?.cost_usd ?? 0) > 0;
    const currentReading =
      ((account.read_at ?? 0) >= cutoff &&
        account.windows.some(
          (window) => window.remaining_pct !== null || window.used_value !== null,
        )) ||
      ((account.balance_read_at ?? 0) >= cutoff && (account.balances?.length ?? 0) > 0);
    const explicitlyPlaced = placed.has(account.id) || !!board.windows[account.id];
    const visible =
      waitingForActivity ||
      active ||
      currentReading ||
      explicitlyPlaced ||
      account.kind === "native" ||
      account.state === "disabled" ||
      account.hosts.length > 0 ||
      !!account.product;
    (visible ? main : quiet).push(account);
  }
  return { main, quiet };
}

/** The stored bands, or the implicit/server-banded groups a fresh board renders. */
export function boardBands(
  board: UsageBoardPreferences,
  accounts: UsageAccountView[],
  disabledOpen = false,
): RenderedBand[] {
  const visible = onBoardAccounts(board, accounts);
  const live = visible.filter((account) => !isStoppedOrArchived(account));
  const disabled = visible.filter((account) => isStoppedOrArchived(account));
  const disabledBand: RenderedBand[] = disabled.length
    ? [
        {
          id: "automatic:disabled",
          name: t("poolDisabledGroup"),
          open: disabledOpen,
          accounts: disabled,
          automatic: true,
        },
      ]
    : [];
  if (board.bands.length === 0) {
    const hasExplicitBands = live.some((account) => Boolean(account.band?.trim()));
    if (!hasExplicitBands) {
      return [
        { id: IMPLICIT_BAND_ID, name: t("poolDefaultGroup"), open: true, accounts: live },
        ...disabledBand,
      ];
    }
    const grouped = new Map<string, UsageAccountView[]>();
    const unbanded: UsageAccountView[] = [];
    for (const account of live) {
      const bandName = account.band?.trim();
      if (!bandName) {
        unbanded.push(account);
        continue;
      }
      const list = grouped.get(bandName);
      if (list) list.push(account);
      else grouped.set(bandName, [account]);
    }
    const bands: RenderedBand[] = [...grouped.entries()].map(([name, groupAccounts]) => ({
      id: `band:${name}`,
      name,
      open: !isArchiveBandName(name),
      accounts: groupAccounts,
    }));
    if (unbanded.length > 0) {
      bands.push({
        id: IMPLICIT_BAND_ID,
        name: t("poolOtherGroup"),
        open: true,
        accounts: unbanded,
      });
    }
    return [...bands, ...disabledBand];
  }
  const byId = new Map(live.map((account) => [account.id, account]));
  const placed = new Set<string>();
  const bands: RenderedBand[] = board.bands.map((band) => {
    const members: UsageAccountView[] = [];
    for (const id of band.accounts) {
      const account = byId.get(id);
      if (!account || placed.has(id)) continue;
      placed.add(id);
      members.push(account);
    }
    return { id: band.id, name: band.name, open: band.open, accounts: members };
  });
  // An account a forced refresh added after the user arranged the board keeps
  // showing, at the end of the last band, rather than vanishing.
  const leftover = live.filter((account) => !placed.has(account.id));
  if (leftover.length > 0) bands[bands.length - 1].accounts.push(...leftover);
  return [...bands, ...disabledBand];
}

/**
 * The stored arrangement with every current account written into it, so an
 * account that arrived after the arrangement was made is a real member and not
 * only a leftover the renderer appends.
 */
export function seedBands(
  board: UsageBoardPreferences,
  accounts: UsageAccountView[],
): UsageBoardBand[] {
  const placed = new Set<string>();
  for (const band of board.bands) for (const id of band.accounts) placed.add(id);
  const unplaced = onBoardAccounts(board, accounts).filter(
    (account) => !isStoppedOrArchived(account) && !placed.has(account.id),
  );
  if (board.bands.length === 0) {
    return boardBands(board, accounts)
      .filter((band) => !band.automatic)
      .map((band) => ({
        id: band.id,
        name: band.name,
        accounts: band.accounts.map((account) => account.id),
        open: band.open,
      }));
  }
  if (unplaced.length === 0) return board.bands;
  return board.bands.map((band, index) =>
    index === board.bands.length - 1
      ? { ...band, accounts: [...band.accounts, ...unplaced.map((account) => account.id)] }
      : band,
  );
}

/** Persist a quiet source explicitly using the latest saved groups. */
export function includeBoardSource(
  board: UsageBoardPreferences,
  accountId: string,
): UsageBoardBand[] {
  const bands = seedBands(board, []);
  const target = bands.find((band) => band.accounts.includes(accountId)) ?? bands[0];
  return bands.map((band) =>
    band === target
      ? { ...band, open: true, accounts: [...new Set([...band.accounts, accountId])] }
      : band,
  );
}

/** Move a pool to a group's end or to a card's position. Preserve stored hidden members. */
export function placePool(
  bands: UsageBoardBand[],
  accountId: string,
  bandId: string,
  targetId?: string,
): UsageBoardBand[] {
  const destination = bands.find((band) => band.id === bandId);
  if (!destination || accountId === targetId) return bands;
  const inBand = destination.accounts.indexOf(accountId);
  const target = targetId === undefined ? -1 : destination.accounts.indexOf(targetId);
  return bands.map((band) => {
    if (band !== destination) {
      return { ...band, accounts: band.accounts.filter((id) => id !== accountId) };
    }
    if (inBand !== -1 && target !== -1) {
      return { ...band, accounts: arrayMove(band.accounts, inBand, target) };
    }
    const accounts = band.accounts.filter((id) => id !== accountId);
    accounts.splice(target === -1 ? accounts.length : target, 0, accountId);
    return { ...band, accounts };
  });
}

export function removePoolGroup(bands: UsageBoardBand[], bandId: string): UsageBoardBand[] {
  const removed = bands.find((band) => band.id === bandId);
  if (!removed) return bands;
  const remaining = bands.filter((band) => band.id !== bandId);
  const destination = remaining.find((band) => band.id === IMPLICIT_BAND_ID) ?? remaining[0];
  if (!destination) {
    return [{ ...removed, id: IMPLICIT_BAND_ID, name: t("poolDefaultGroup"), open: true }];
  }
  return remaining.map((band) =>
    band === destination
      ? { ...band, accounts: [...new Set([...band.accounts, ...removed.accounts])], open: true }
      : band,
  );
}

/** Swap a tile with its neighbour in its own band, else hand it to the next band. */
export function moveTile(
  bands: UsageBoardBand[],
  accounts: UsageAccountView[],
  board: UsageBoardPreferences,
  accountId: string,
  direction: -1 | 1,
): UsageBoardBand[] {
  const seeded = seedBands({ ...board, bands }, accounts);
  const index = seeded.findIndex((band) => band.accounts.includes(accountId));
  if (index === -1) return seeded;
  const visible = new Set(
    onBoardAccounts(board, accounts)
      .filter((account) => !isStoppedOrArchived(account))
      .map((account) => account.id),
  );
  const band = seeded[index];
  const visibleMembers = band.accounts.filter((id) => visible.has(id));
  const neighbour = visibleMembers[visibleMembers.indexOf(accountId) + direction];
  if (neighbour !== undefined) return placePool(seeded, accountId, band.id, neighbour);
  const other = seeded[index + direction];
  return other
    ? placePool(seeded, accountId, other.id, direction > 0 ? other.accounts[0] : undefined)
    : seeded;
}
