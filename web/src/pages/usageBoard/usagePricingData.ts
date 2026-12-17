import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { usageJson } from "./usagePriceSourceData";
import type { AnalysisValue } from "./usageAnalysisData";
import { t } from "./usageText";

export type Currency = "CNY" | "USD" | "HKD";
export type CostClass = "subscription" | "prepaid" | "metered" | "free";
export function costClasses(): Record<CostClass, string> {
  return {
    subscription: t("costClassSubscription"),
    prepaid: t("costClassPrepaid"),
    metered: t("costClassMetered"),
    free: t("costClassFree"),
  };
}
export const CURRENCIES: Currency[] = ["CNY", "USD", "HKD"];
export const RATE_KEYS = ["read", "write", "cache_read", "cache_write"] as const;
export type Rates = Record<(typeof RATE_KEYS)[number], string | null>;
export interface AccountPriceOverride extends Rates {
  account_id: string;
  model: string;
}
export function accountPriceKey(accountId: string, model: string): string {
  return JSON.stringify([accountId, model.toLowerCase()]);
}
export interface CurrentModelPrice {
  imported: Rates | null;
  builtin: Rates | null;
}
export interface PricingCard {
  id: string;
  name: string;
  retail_amount: string;
  purchase_currency: Currency;
  allowance_usd: string | null;
  repeats?: boolean;
  ends_on?: string | null;
  period_kind: "week" | "month" | "month_weekly_reset";
  starts_on: string;
  timezone: string;
  target_kind: "account" | "pool";
  target_id: string;
  parent_account_id: string | null;
  rates_usd_per_million: (Rates & { model?: string | null }) | null;
  discount_override: string | null;
}
export interface PricingBaseline {
  revision: number;
  defaults: {
    schema_version: 1;
    default_discount: string;
    display_currency: Currency;
    fx_to_display: Partial<Record<Currency, string>>;
  };
  cards: PricingCard[];
  account_classes?: Record<string, CostClass | null>;
  account_class_defaults?: Record<string, CostClass | null>;
  renewals?: Record<string, number | null>;
  history?: {
    card_id: string;
    periods: number;
    starts_on: string;
    payment: AnalysisValue;
    total: AnalysisValue;
  }[];
  price_overrides?: AccountPriceOverride[];
  current_prices?: Record<string, CurrentModelPrice>;
}
export function accountCostClass(value: PricingBaseline, account: string): CostClass | null {
  return value.account_classes?.[account] ?? value.account_class_defaults?.[account] ?? null;
}
export const PRICING_QUERY_KEY = ["usageBoard", "pricingBaseline"];
export function usePricingBaseline(enabled = true) {
  return useQuery({
    queryKey: PRICING_QUERY_KEY,
    enabled,
    queryFn: async () => {
      const value = await usageJson<PricingBaseline>("pricing-baseline");
      if (!value.defaults || !Array.isArray(value.cards)) {
        throw new Error(t("pricingUnavailableError"));
      }
      return value;
    },
    retry: false,
  });
}

export class PricingSaveError extends Error {
  status: number;
  fields: Record<string, string>;
  constructor(message: string, status: number, fields: Record<string, string> = {}) {
    super(message);
    this.status = status;
    this.fields = fields;
  }
}
export async function savePricingBaseline(
  value: PricingBaseline,
  preview = false,
): Promise<PricingBaseline> {
  const response = await authenticatedFetch(
    `/v1/me/usage/pricing-baseline${preview ? "/preview" : ""}`,
    {
      method: preview ? "POST" : "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        revision: value.revision,
        defaults: value.defaults,
        cards: value.cards,
        price_overrides: value.price_overrides ?? [],
        account_classes: value.account_classes ?? {},
      }),
    },
  );
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const fields: Record<string, string> = {};
    if (Array.isArray(body?.detail))
      for (const item of body.detail) {
        const loc = item.loc?.slice(1) ?? [];
        if (loc[0] === "cards" && typeof loc[1] === "number")
          loc[1] = value.cards[loc[1]]?.id ?? loc[1];
        if (loc[0] === "price_overrides" && typeof loc[1] === "number") {
          const row = value.price_overrides?.[loc[1]];
          if (row) loc.splice(1, 1, row.account_id, row.model);
        }
        fields[loc.join(".")] = item.msg;
      }
    throw new PricingSaveError(
      typeof body?.detail === "string"
        ? body.detail
        : t("pricingSaveFailedStatus", { status: response.status }),
      response.status,
      fields,
    );
  }
  return body as PricingBaseline;
}

export function validDecimal(value: string): boolean {
  if (!/^(0|[1-9]\d*)(\.\d+)?$/.test(value)) return false;
  const [whole, part = ""] = value.split(".");
  return whole.length <= 20 && part.length <= 18 && whole.length + part.length <= 38;
}
export function sameRate(a: string | null, b: string | null): boolean {
  if (a === b) return true;
  if (a === null || b === null || !validDecimal(a) || !validDecimal(b)) return false;
  const normalized = (value: string) => {
    const [whole, fraction = ""] = value.split(".");
    return `${whole}.${fraction.replace(/0+$/, "")}`;
  };
  return normalized(a) === normalized(b);
}
// Fixed-point strings use native integers, so the draft preview never passes
// through binary floating point or display-rounded input.
export function multiplyDecimal(...values: string[]): string | null {
  if (values.some((value) => value.length > 256 || !/^(0|[1-9]\d*)(\.\d+)?$/.test(value)))
    return null;
  let product = 1n,
    scale = 0;
  for (const value of values) {
    product *= BigInt(value.replace(".", ""));
    scale += value.split(".")[1]?.length ?? 0;
  }
  const digits = product.toString().padStart(scale + 1, "0");
  return scale ? `${digits.slice(0, -scale)}.${digits.slice(-scale)}` : digits;
}
export function decimalDisplay(value: string | null, places = 2, trim = false): string {
  if (value === null || !/^(0|[1-9]\d*)(\.\d+)?$/.test(value)) return t("paceUnknown");
  const [whole, fraction = ""] = value.split(".");
  const kept = fraction.padEnd(places, "0").slice(0, places);
  let units = BigInt(whole + kept);
  const tail = fraction.slice(places);
  if (
    tail &&
    (tail[0] > "5" || (tail[0] === "5" && (/[1-9]/.test(tail.slice(1)) || units % 2n === 1n)))
  )
    units++;
  const digits = units.toString().padStart(places + 1, "0");
  const result = `${digits.slice(0, -places)}.${digits.slice(-places)}`;
  return trim ? result.replace(/\.?0+$/, "") : result;
}

export function validatePricing(value: PricingBaseline): Record<string, string> {
  const errors: Record<string, string> = {};
  const decimal = (path: string, text: string, positive = false, discount = false) => {
    if (!validDecimal(text)) errors[path] = t("pricingDecimalError");
    else if (positive && !/[1-9]/.test(text)) errors[path] = t("pricingPositiveError");
    else if (discount && !/^0(?:\.\d+)?$|^1(?:\.0+)?$/.test(text))
      errors[path] = t("pricingDiscountRangeError");
  };
  decimal("defaults.default_discount", value.defaults.default_discount, false, true);
  for (const [currency, rate] of Object.entries(value.defaults.fx_to_display))
    decimal(`defaults.fx_to_display.${currency}`, rate, true);
  for (const card of value.cards) {
    const prefix = `cards.${card.id}.`;
    if (!card.name.trim()) errors[prefix + "name"] = t("pricingCardNameError");
    if (!card.target_id) errors[prefix + "target_id"] = t("pricingTargetError");
    if (!/^\d{4}-\d{2}-\d{2}$/.test(card.starts_on) || !Number.isFinite(Date.parse(card.starts_on)))
      errors[prefix + "starts_on"] = t("pricingStartsOnError");
    try {
      new Intl.DateTimeFormat("en", { timeZone: card.timezone }).resolvedOptions();
    } catch {
      errors[prefix + "timezone"] = t("pricingTimezoneError");
    }
    decimal(prefix + "retail_amount", card.retail_amount);
    if (card.allowance_usd !== null && card.allowance_usd !== "")
      decimal(prefix + "allowance_usd", card.allowance_usd, true);
    else if (!card.repeats) errors[prefix + "allowance_usd"] = t("pricingAllowanceRequiredError");
    if (
      card.repeats &&
      accountCostClass(value, card.parent_account_id ?? card.target_id) !== "subscription"
    )
      errors[prefix + "repeats"] = t("pricingRepeatsSubError");
    if (card.ends_on && (!card.repeats || card.ends_on <= card.starts_on))
      errors[prefix + "ends_on"] = t("pricingEndsOnError");
    if (card.discount_override !== null && card.discount_override !== "")
      decimal(prefix + "discount_override", card.discount_override, false, true);
    if (card.rates_usd_per_million)
      for (const key of RATE_KEYS)
        if (card.rates_usd_per_million[key] !== null && card.rates_usd_per_million[key] !== "")
          decimal(prefix + "rates_usd_per_million." + key, card.rates_usd_per_million[key]!);
  }
  const seen = new Set<string>();
  for (const row of value.price_overrides ?? []) {
    const prefix = `price_overrides.${row.account_id}.${row.model}.`;
    const key = accountPriceKey(row.account_id, row.model);
    if (!row.account_id || !row.model.trim() || row.model.length > 128 || seen.has(key))
      errors[prefix + "model"] = t("pricingModelOverrideError");
    seen.add(key);
    for (const field of RATE_KEYS)
      if (row[field] !== null && row[field] !== "") decimal(prefix + field, row[field]!);
  }
  return errors;
}

/** Reapply edits to the refreshed revision while keeping concurrent new cards. */
export function reapplyPricing(
  original: PricingBaseline,
  edit: PricingBaseline,
  latest: PricingBaseline,
): PricingBaseline {
  const changed = edit.cards.filter(
    (card) =>
      JSON.stringify(card) !== JSON.stringify(original.cards.find((old) => old.id === card.id)),
  );
  const cards = new Map(latest.cards.map((card) => [card.id, card]));
  for (const card of changed) cards.set(card.id, card);
  const classes = { ...latest.account_classes };
  for (const [account, kind] of Object.entries(edit.account_classes ?? {}))
    if (kind !== original.account_classes?.[account]) classes[account] = kind;
  const prices = new Map(
    (latest.price_overrides ?? []).map((row) => [accountPriceKey(row.account_id, row.model), row]),
  );
  for (const row of edit.price_overrides ?? []) {
    const key = accountPriceKey(row.account_id, row.model);
    if (
      JSON.stringify(row) !==
      JSON.stringify(
        original.price_overrides?.find((old) => accountPriceKey(old.account_id, old.model) === key),
      )
    )
      prices.set(key, row);
  }
  return {
    ...latest,
    revision: latest.revision,
    defaults:
      JSON.stringify(edit.defaults) === JSON.stringify(original.defaults)
        ? latest.defaults
        : edit.defaults,
    cards: [...cards.values()],
    account_classes: classes,
    price_overrides: [...prices.values()],
    current_prices: latest.current_prices,
  };
}
