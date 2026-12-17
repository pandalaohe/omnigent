// The cards behind the board's readings. Every tip that carries a figure is
// built here as a structured model, so the same numbers never arrive as one
// sentence.

import type { UsageAccountView, UsageWindowView } from "./usageBoardData";
import {
  formatAge,
  formatFullDate,
  formatShortDate,
  formatTimeLeft,
  formatWindowLength,
  formatUsageValue,
  formatPercentReading,
  paceChip,
  windowName,
  windowExplanation,
} from "./usageBoardFormat";
import type { UsageTipModel } from "./UsageTip";
import { t } from "./usageText";

/** The reading a window ring's card shows. */
export function windowTip(
  account: UsageAccountView,
  window: UsageWindowView,
  groupTag: string | null,
  options: { pinned: boolean; stale: boolean; auto: boolean },
): UsageTipModel {
  const rows: UsageTipModel["rows"] = [];
  const elapsed = window.elapsed_pct ?? null;

  if (window.percent_used !== null) {
    rows.push({
      label: t("tipUsed"),
      value: `${formatPercentReading(window.percent_used)}%`,
      bar: window.percent_used,
      tone: options.stale ? "mute" : undefined,
    });
    if (elapsed !== null) {
      rows.push({
        label: t("tipElapsed"),
        value: `${Math.round(elapsed)}%`,
        bar: elapsed,
        tone: "ok",
      });
    }
  }
  if (window.used_value !== null) {
    rows.push({
      label: t("tipNow"),
      value: formatUsageValue(window.used_value, window.unit),
    });
    if (window.limit_value !== null) {
      rows.push({
        label: t("tipLimit"),
        value: formatUsageValue(window.limit_value, window.unit),
      });
    }
  }
  const dividerBefore = rows.length;
  if (window.resets_at !== null) {
    rows.push({ label: t("tipResets"), value: formatShortDate(window.resets_at) });
  } else if (window.window_minutes) {
    rows.push({ label: t("tipLength"), value: formatWindowLength(window.window_minutes) });
  }
  if (window.time_left_s !== null && window.time_left_s > 0) {
    rows.push({ label: t("tipLeft"), value: formatTimeLeft(window.time_left_s) });
  }
  if (account.windows.filter((item) => item.percent_used !== null).length > 1) {
    rows.push({
      label: t("tipOnBoard"),
      value: options.pinned
        ? t("tipYouPinned")
        : options.auto
          ? t("tipAutoMostUrgent")
          : t("tipAuto"),
    });
  }
  if (options.stale && account.age_s !== null) {
    rows.push({ label: t("tipLastRead"), value: t("tipAgo", { age: formatAge(account.age_s) }) });
  }
  const explanation = windowExplanation(window.id);
  if (explanation) rows.push({ label: t("windowLabel"), value: explanation });

  return {
    title: windowName(window),
    note: groupTag ?? undefined,
    chip: paceChip(window, options.stale),
    rows,
    dividerBefore,
  };
}

/** The card behind the reading's state button. */
export function readingTip(account: UsageAccountView): UsageTipModel {
  const rows: UsageTipModel["rows"] = [];
  if (account.age_s !== null) {
    rows.push({ label: t("tipLastRead"), value: t("tipAgo", { age: formatAge(account.age_s) }) });
  }
  if (account.read_at !== null) {
    rows.push({ label: t("tipReadAt"), value: formatFullDate(account.read_at) });
  }
  if (account.state === "unknown" || account.state === "stale") {
    rows.push({ label: t("tipReason"), value: account.reason ?? t("tipNoNewerRead") });
  }
  return {
    title: t("tipReadingTitle"),
    chip:
      account.freshness === "fresh"
        ? { label: t("tipCurrentChip"), tone: "ok" }
        : { label: t("tileNotRead"), tone: "mute" },
    rows,
  };
}

/** The renewal card: the date and how long is left. */
export function renewalTip(epochMs: number, official: boolean): UsageTipModel {
  const days = Math.max(0, Math.ceil((epochMs - Date.now()) / 86_400_000));
  return {
    title: t("tipRenewalTitle"),
    chip: official
      ? { label: t("tipFromProvider"), tone: "ok" }
      : { label: t("tipSetByYou"), tone: "mute" },
    rows: [
      { label: t("tipDate"), value: formatShortDate(epochMs / 1000) },
      {
        label: t("tipIn"),
        value: days === 1 ? t("oneDayShort") : t("daysCountShort", { count: days }),
      },
    ],
  };
}
