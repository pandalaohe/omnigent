import { StatusBadge } from "@/components/StatusBlock";
import { PriceFailure } from "./UsageStatus";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { formatShortDate } from "./usageBoardFormat";
import { t, usageLocaleCode } from "./usageText";
import {
  savePriceSource,
  usePriceSource,
  type PriceFormat,
  type PriceSelection,
} from "./usagePriceSourceData";

function priceSourceNames(): Record<PriceSelection["source"], string> {
  return {
    builtin: t("priceSourceBuiltin"),
    litellm: t("priceSourceLitellm"),
    openrouter: t("priceSourceOpenrouter"),
    modelsdev: t("priceSourceModelsdev"),
    custom: t("priceSourceCustom"),
  };
}

export function UsagePriceSourceSettings() {
  const query = usePriceSource();
  const client = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [url, setUrl] = useState("");
  const [format, setFormat] = useState<PriceFormat>("litellm");
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const current = query.data;

  async function save(selection: PriceSelection) {
    setSaving(true);
    setMessage("");
    setError("");
    try {
      const saved = await savePriceSource(selection);
      client.setQueryData(["usageBoard", "priceSource"], saved);
      await client.invalidateQueries({ queryKey: ["usageBoard", "models"] });
      setAdding(false);
      setMessage(t("priceSourceSaved"));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : t("priceSourceSaveError"));
    } finally {
      setSaving(false);
    }
  }
  const sourceNames = priceSourceNames();

  return (
    <div className="border-t border-border py-2.5">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-sm">
          <label htmlFor="usage-price-source">{t("priceSourceLabel")}</label>
          <HelpTip label={t("priceChangesAbout")}>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-2 text-xs">
              <dt>{t("priceSourceNewUsage")}</dt>
              <dd>{t("priceSourceNewUsageDesc")}</dd>
              <dt>{t("priceSourcePricedHistory")}</dt>
              <dd>{t("priceSourcePricedHistoryDesc")}</dd>
              <dt>{t("priceSourceUnpricedHistory")}</dt>
              <dd>{t("priceSourceUnpricedHistoryDesc")}</dd>
            </dl>
          </HelpTip>
        </div>
        {current?.can_edit ? (
          <div className="flex items-center gap-1.5">
            <select
              id="usage-price-source"
              className="h-9 max-w-[210px] rounded-md border border-input bg-background px-2 text-sm"
              disabled={saving}
              value={current.source}
              onChange={(event) => {
                void save({ source: event.target.value as PriceSelection["source"] });
              }}
            >
              {Object.entries(sourceNames)
                .filter(([key]) => key !== "custom" || current.source === "custom")
                .map(([key, name]) => (
                  <option key={key} value={key}>
                    {name}
                  </option>
                ))}
            </select>
            <Button
              variant="outline"
              size="sm"
              aria-label={t("priceSourceAddAria")}
              disabled={saving}
              onClick={() => {
                setUrl(current.url ?? "");
                setFormat(current.format ?? "litellm");
                setError("");
                setAdding(true);
              }}
            >
              +
            </Button>
          </div>
        ) : (
          <span className="text-sm text-muted-foreground">
            {current ? sourceNames[current.source] : t("priceSourceReading")}
          </span>
        )}
      </div>
      {current?.url ? (
        <p className="mt-1 break-all text-xs text-muted-foreground">
          {current.format ? sourceNames[current.format] : t("priceSourceCustom")} · {current.url}
        </p>
      ) : null}
      {current?.fetched_at ? (
        <p className="mt-1 text-xs text-muted-foreground">
          {t("priceSourceModelCount", {
            count: current.model_count.toLocaleString(usageLocaleCode(), {
              maximumSignificantDigits: 3,
            }),
          })}
          {" · "}
          {t("priceSourceFetchedAt", { date: formatShortDate(current.fetched_at) })}
        </p>
      ) : current && current.source !== "builtin" ? (
        <p className="mt-1 text-xs text-muted-foreground">{t("priceSourceFetchedNever")}</p>
      ) : null}
      {current && current.source !== "builtin" ? (
        <p className="mt-1 text-xs text-muted-foreground">
          {t("priceSourceVersion", { version: current.version ?? t("paceUnknown") })} ·{" "}
          <StatusBadge
            state={current.state === "fresh" ? "ok" : current.state === "stale" ? "warn" : "alert"}
          >
            {current.state === "fresh"
              ? t("priceSourceFresh")
              : current.state === "stale"
                ? t("priceSourceStale")
                : t("priceSourceUnavailable")}
          </StatusBadge>
        </p>
      ) : null}
      {message ? (
        <p role="status" className="mt-1 text-xs text-success">
          {message}
        </p>
      ) : null}
      {saving ? (
        <p role="status" className="mt-1 text-xs text-muted-foreground">
          {t("priceSourceReadingPrices")}
        </p>
      ) : null}
      {(error && !adding) || current?.error || query.error ? (
        <div role="alert" className="mt-1">
          {error && !adding ? (
            error
          ) : (
            <PriceFailure
              reason={current?.error || query.error?.message || t("priceSourceSaveError")}
            />
          )}
        </div>
      ) : null}
      <Dialog
        open={adding}
        onOpenChange={(open) => {
          if (!saving) setAdding(open);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("priceSourceDialogTitle")}</DialogTitle>
            <DialogDescription>{t("priceSourceDialogDesc")}</DialogDescription>
          </DialogHeader>
          <form
            className="grid gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              void save({ source: "custom", format, url });
            }}
          >
            <label className="grid gap-1.5 text-sm">
              {t("priceSourceFormatLabel")}
              <select
                aria-label={t("priceSourceFormatAria")}
                className="h-9 rounded-md border border-input bg-background px-2"
                value={format}
                onChange={(event) => setFormat(event.target.value as PriceFormat)}
                disabled={saving}
              >
                {(["litellm", "openrouter", "modelsdev"] as const).map((key) => (
                  <option key={key} value={key}>
                    {sourceNames[key]}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1.5 text-sm">
              {t("priceSourceUrlLabel")}
              <Input
                aria-label={t("priceSourceUrlAria")}
                type="url"
                required
                value={url}
                onChange={(event) => setUrl(event.target.value)}
                disabled={saving}
                placeholder="https://example.com/prices.json"
              />
            </label>
            {error ? (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            ) : null}
            <Button type="submit" disabled={saving}>
              {saving ? t("priceSourceReadingPrices") : t("priceSourceAddSubmit")}
            </Button>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
