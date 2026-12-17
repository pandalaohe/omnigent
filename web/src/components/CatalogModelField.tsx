import type { ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { Combobox, type ComboboxOption } from "@/components/ui/combobox";
import { OverflowTooltip } from "@/components/ui/overflow-tooltip";
import { refreshHostModelOptions, useHostModelOptions } from "@/hooks/useHosts";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import { interfaceText } from "@/lib/interfaceText";
import { useSettingsOwnership } from "@/pages/settings/search/settingsOwnership";

const DEFAULT_MODEL_OPTION = "__default_model__";

export function CatalogModelField({
  hostId,
  harness,
  value,
  onChange,
  label,
  defaultLabel,
  disabled,
  modelValue = "id",
  settingsRowField,
  secondRow,
}: {
  hostId: string | null;
  harness: string;
  value: string | null;
  onChange: (model: string | null) => void;
  label: string;
  defaultLabel?: string;
  disabled?: boolean;
  modelValue?: "id" | "model";
  settingsRowField?: string;
  /** Gives the picker a full-width row; the refresh button and this content sit below it. */
  secondRow?: ReactNode;
}) {
  const settings = useSettingsOwnership();
  const catalog = useHostModelOptions(hostId, harness, Boolean(harness));
  const client = useQueryClient();
  const refresh = useMutation({
    mutationFn: () => refreshHostModelOptions(client, hostId!, harness),
  });
  const modelRows = catalog.data ?? [];
  const choices = new Map<string, ComboboxOption>();
  if (defaultLabel) {
    choices.set(DEFAULT_MODEL_OPTION, { key: DEFAULT_MODEL_OPTION, label: defaultLabel });
  }
  for (const model of modelRows) {
    const id = (modelValue === "model" ? model.model : undefined) ?? model.id;
    const modelLabel = nativeModelLabel(model);
    // One line when the label only repeats the id or its unprefixed tail.
    choices.set(
      id,
      id === modelLabel || id.endsWith(`/${modelLabel}`)
        ? { key: id, label: id }
        : { key: id, label: modelLabel, description: id },
    );
  }
  if (value !== null && !choices.has(value)) {
    choices.set(value, {
      key: value,
      label: modelRows.length ? interfaceText("modelCatalogUnlisted", { model: value }) : value,
      disabled: true,
    });
  }
  const selected = choices.get(value ?? DEFAULT_MODEL_OPTION)?.label ?? value ?? "";
  const picker = disabled ? (
    <span className="min-w-0 break-all text-sm text-muted-foreground">{value ?? defaultLabel}</span>
  ) : (
    <OverflowTooltip text={selected}>
      <div className="flex min-w-0 flex-1">
        <Combobox
          mode="select"
          aria-label={label}
          settingsRowField={settingsRowField}
          value={value ?? DEFAULT_MODEL_OPTION}
          options={[...choices.values()]}
          wrapOptions
          className="min-w-0 flex-1 p-0"
          onValueChange={(next) => onChange(next === DEFAULT_MODEL_OPTION ? null : next)}
        />
      </div>
    </OverflowTooltip>
  );
  const refreshButton = hostId && harness && !disabled && (
    <Button
      {...settings.control()}
      type="button"
      size="sm"
      variant="ghost"
      loading={refresh.isPending}
      onClick={() => refresh.mutate()}
    >
      {interfaceText("modelCatalogRefresh")}
    </Button>
  );
  return (
    <div className="min-w-0 space-y-1">
      {secondRow === undefined ? (
        <div className="flex min-w-0 items-center gap-1">
          {picker}
          {refreshButton}
        </div>
      ) : (
        <>
          <div className="flex min-w-0">{picker}</div>
          <div className="flex min-w-0 items-end gap-2">
            {refreshButton}
            {secondRow}
          </div>
        </>
      )}
      {(!catalog.isFetching && modelRows.length === 0) || refresh.isError ? (
        <span role="status" className="text-xs text-muted-foreground">
          {interfaceText("modelCatalogUnavailable")}
        </span>
      ) : null}
    </div>
  );
}
