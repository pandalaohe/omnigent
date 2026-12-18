// Picking the reading a tile or a band shows. The server already decided the
// period routing uses (``deciding_window``); the board follows the same window
// unless the user pinned one, so a tile and the routing decision never disagree
// about which window is "the" window.

import type { UsageAccountView, UsageWindowView } from "./usageBoardData";
import { isPercentWindow, type UsageTone } from "./usageBoardFormat";

export const AUTO_WINDOW = "auto";

export interface UsageWindowGroup {
  key: string;
  /** A gateway's own grouping (a model pool, a bucket); absent for one group. */
  tag: string | null;
  windows: UsageWindowView[];
}

/** Windows grouped in report order; a group keeps the server's window order. */
export function groupWindows(windows: UsageWindowView[]): UsageWindowGroup[] {
  const groups: UsageWindowGroup[] = [];
  for (const window of windows) {
    const key = window.group ?? "";
    const existing = groups.find((group) => group.key === key);
    if (existing) existing.windows.push(window);
    else groups.push({ key, tag: window.group, windows: [window] });
  }
  return groups;
}

/** Lowest pace first: the window that runs out soonest. */
function mostUrgent(windows: UsageWindowView[]): UsageWindowView | null {
  const timed = windows.filter((window) => isPercentWindow(window));
  if (timed.length === 0) return windows[0] ?? null;
  return timed.reduce((worst, window) => {
    const windowPace = window.pace_pct ?? Number.POSITIVE_INFINITY;
    const worstPace = worst.pace_pct ?? Number.POSITIVE_INFINITY;
    return windowPace < worstPace ? window : worst;
  });
}

/**
 * The window a group shows: the pinned id when that window is still reported,
 * else the account's deciding window, else the most urgent one. A pin for a
 * window the last read no longer has stays stored and applies when it returns.
 */
export function pickWindow(
  group: UsageWindowGroup,
  deciding: string | null,
  pinnedId: string | undefined,
): { window: UsageWindowView | null; pinned: boolean } {
  if (pinnedId && pinnedId !== AUTO_WINDOW) {
    const pinned = group.windows.find((window) => window.id === pinnedId);
    if (pinned) return { window: pinned, pinned: true };
  }
  const decidingWindow = deciding
    ? group.windows.find((window) => window.id === deciding)
    : undefined;
  if (decidingWindow) return { window: decidingWindow, pinned: false };
  return { window: mostUrgent(group.windows), pinned: false };
}

/** The whole group set with its picks, in report order. */
export function pickGroups(account: UsageAccountView, pinnedId: string | undefined) {
  return groupWindows(account.windows).map((group) => ({
    group,
    ...pickWindow(group, account.deciding_window, pinnedId),
  }));
}

/** A reading past its hour (or its `fresh_until`) is old: dim, no pace claim. */
export function isStale(account: UsageAccountView): boolean {
  return account.freshness === "old";
}

export function neverRead(account: UsageAccountView): boolean {
  return account.freshness === "none";
}

/**
 * The account's colour: the worst state among the windows it shows. An account
 * with no reading, or an old one, takes no colour — it must not claim pace.
 */
export function accountTone(account: UsageAccountView, stale: boolean): UsageTone {
  if (account.mark?.provider_refusal && account.state === "stopped") return "crit";
  if (stale || neverRead(account)) return "mute";
  const rank: Record<string, number> = { ok: 0, tight: 1, low: 2, exhausted: 3 };
  let worst = 0;
  for (const window of account.windows) {
    const value = rank[window.state] ?? 0;
    if (value > worst) worst = value;
  }
  return worst === 3 ? "crit" : worst === 2 ? "crit" : worst === 1 ? "warn" : "ok";
}

/** A renewal in whole days, for the tile's footer. */
/** The provider's renewal date wins over the stored preference. */
export function renewalOf(
  account: Pick<UsageAccountView, "renews_at">,
  stored: number | undefined,
): { at: number; official: boolean } | null {
  if (account.renews_at != null && Number.isFinite(account.renews_at)) {
    return { at: account.renews_at * 1000, official: true };
  }
  return stored === undefined ? null : { at: stored, official: false };
}

export function daysUntil(epochMs: number | null | undefined, now = Date.now()): number | null {
  if (epochMs === null || epochMs === undefined || !Number.isFinite(epochMs)) return null;
  return Math.max(0, Math.ceil((epochMs - now) / 86_400_000));
}

/** `Ms` → `Mon Nov 7 2026` for a renewal stored as a calendar day. */
export function toDateInput(epochMs: number | null | undefined): string {
  if (epochMs === null || epochMs === undefined || !Number.isFinite(epochMs)) return "";
  const date = new Date(epochMs);
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

export interface StitchedCardEntry {
  id: string;
  label: string;
  used: number;
  limit: number;
  remaining: number;
  usedPct: number;
  unit: string;
  resetsAt: number | null;
  exhausted: boolean;
  usable: boolean;
  disabled: boolean;
  isLead: boolean;
  cycleWindow: UsageWindowView;
  termRemaining: number | null;
  termLimit: number | null;
}

export interface StitchedCardPoolSummary {
  cards: StitchedCardEntry[];
  leadCard: StitchedCardEntry;
  leadWindow: UsageWindowView;
  extraCount: number;
  usableCount: number;
  totalUsed: number;
  totalLimit: number;
  totalRemaining: number;
  totalUsedPct: number;
  unit: string;
}

/**
 * Summarize a stitched monthly-card pool (e.g. multi-card cyclical allowances).
 * Picks the actively consuming usable card for the lead ring, rotates cleanly
 * when a card is exhausted (0 remaining), and sums per-card cycle remaining.
 */
export function stitchedCardPoolSummary(
  account: UsageAccountView,
  allAccountsById?: Map<string, UsageAccountView>,
): StitchedCardPoolSummary | null {
  const members = account.group?.members;
  if (!members || members.length === 0) return null;

  const rawCards: Omit<StitchedCardEntry, "isLead">[] = [];
  for (const member of members) {
    const memberWindows =
      member.windows.length > 0 ? member.windows : (allAccountsById?.get(member.id)?.windows ?? []);
    const cycleWindow =
      memberWindows.find((window) => window.id === "card") ??
      memberWindows.find(
        (window) =>
          window.id !== "whole-card" &&
          window.limit_value != null &&
          window.limit_value > 0 &&
          (window.window_minutes == null || window.window_minutes <= 14 * 1440),
      );
    if (!cycleWindow || cycleWindow.limit_value == null || cycleWindow.limit_value <= 0) {
      continue;
    }
    const termWindow =
      memberWindows.find((window) => window.id === "whole-card") ??
      memberWindows.find(
        (window) =>
          window !== cycleWindow &&
          window.limit_value != null &&
          window.limit_value > 0 &&
          window.window_minutes != null &&
          window.window_minutes > 14 * 1440,
      );
    const limit = cycleWindow.limit_value;
    const used = Math.max(0, cycleWindow.used_value ?? 0);
    const remaining = Math.max(0, limit - used);
    const usedPct =
      cycleWindow.percent_used != null && Number.isFinite(cycleWindow.percent_used)
        ? Math.max(0, cycleWindow.percent_used)
        : limit > 0
          ? Math.min(100, (used / limit) * 100)
          : 0;
    const disabled = member.status === "disabled";
    const exhausted = member.status === "exhausted" || remaining <= 0 || usedPct >= 100;
    const usable = !disabled && !exhausted && member.status !== "held";
    const unit = cycleWindow.unit ?? "USD";
    const termLimit =
      termWindow?.limit_value != null && termWindow.limit_value > 0 ? termWindow.limit_value : null;
    const termRemaining =
      termLimit !== null ? Math.max(0, termLimit - Math.max(0, termWindow?.used_value ?? 0)) : null;

    rawCards.push({
      id: member.id,
      label: member.label || member.id,
      used,
      limit,
      remaining,
      usedPct: exhausted ? 100 : usedPct,
      unit,
      resetsAt: cycleWindow.resets_at ?? member.resets_at ?? null,
      exhausted,
      usable,
      disabled,
      cycleWindow: exhausted
        ? { ...cycleWindow, percent_used: 100, state: "exhausted" }
        : cycleWindow,
      termRemaining,
      termLimit,
    });
  }

  if (rawCards.length === 0) return null;
  const activePoolCards = rawCards.filter((card) => !card.disabled);
  const counted = activePoolCards.length > 0 ? activePoolCards : rawCards;
  const usableCards = counted.filter((card) => card.usable);
  const candidates = usableCards.length > 0 ? usableCards : counted;

  const sortedCandidates = [...candidates].sort((left, right) => {
    const leftActive = left.used > 0 ? 0 : 1;
    const rightActive = right.used > 0 ? 0 : 1;
    if (leftActive !== rightActive) return leftActive - rightActive;
    const leftReset = left.resetsAt ?? Number.POSITIVE_INFINITY;
    const rightReset = right.resetsAt ?? Number.POSITIVE_INFINITY;
    if (leftReset !== rightReset) return leftReset - rightReset;
    if (right.usedPct !== left.usedPct) return right.usedPct - left.usedPct;
    return 0;
  });

  const leadId = sortedCandidates[0].id;
  const cards: StitchedCardEntry[] = counted.map((card) => ({
    ...card,
    isLead: card.id === leadId,
  }));
  const leadCard = cards.find((card) => card.isLead) ?? cards[0];
  const totalLimit = cards.reduce((sum, card) => sum + card.limit, 0);
  const totalUsed = cards.reduce((sum, card) => sum + Math.min(card.limit, card.used), 0);
  const totalRemaining = cards.reduce((sum, card) => sum + card.remaining, 0);
  const totalUsedPct = totalLimit > 0 ? (totalUsed / totalLimit) * 100 : 0;

  return {
    cards,
    leadCard,
    leadWindow: leadCard.cycleWindow,
    extraCount: Math.max(0, cards.length - 1),
    usableCount: usableCards.length,
    totalLimit,
    totalUsed,
    totalRemaining,
    totalUsedPct,
    unit: leadCard.unit,
  };
}

/** Highest rounded integer used-% across accounts in a band, for collapsed band badges. */
export function bandPeakPercent(
  accounts: UsageAccountView[],
  allAccountsById?: Map<string, UsageAccountView>,
): number | null {
  let peak: number | null = null;
  for (const account of accounts) {
    const stitched = stitchedCardPoolSummary(account, allAccountsById);
    if (stitched) {
      const value = Math.round(stitched.leadCard.usedPct);
      peak = peak === null ? value : Math.max(peak, value);
      continue;
    }
    for (const window of account.windows) {
      if (window.percent_used === null || !Number.isFinite(window.percent_used)) continue;
      const value = Math.round(window.percent_used);
      peak = peak === null ? value : Math.max(peak, value);
    }
  }
  return peak;
}

/** A `yyyy-mm-dd` input value → local noon of that day, epoch ms. */
export function fromDateInput(value: string): number | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T12:00:00`);
  return Number.isNaN(date.getTime()) ? null : date.getTime();
}
