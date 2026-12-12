import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { Combobox, type ComboboxOption } from "@/components/ui/combobox";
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
    choices.set(id, { key: id, label: nativeModelLabel(model), description: id });
  }
  if (value !== null && !choices.has(value)) {
    choices.set(value, {
      key: value,
      label: modelRows.length ? interfaceText("modelCatalogUnlisted", { model: value }) : value,
      disabled: true,
    });
  }
  return (
    <div className="min-w-0 space-y-1">
      <div className="flex min-w-0 items-center gap-1">
        {disabled ? (
          <span className="min-w-0 break-all text-sm text-muted-foreground">
            {value ?? defaultLabel}
          </span>
        ) : (
          <Combobox
            mode="select"
            aria-label={label}
            settingsRowField={settingsRowField}
            value={value ?? DEFAULT_MODEL_OPTION}
            options={[...choices.values()]}
            className="min-w-0 flex-1 p-0"
            onValueChange={(next) => onChange(next === DEFAULT_MODEL_OPTION ? null : next)}
          />
        )}
        {hostId && harness && !disabled && (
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
        )}
      </div>
      {(!catalog.isFetching && modelRows.length === 0) || refresh.isError ? (
        <span role="status" className="text-xs text-muted-foreground">
          {interfaceText("modelCatalogUnavailable")}
        </span>
      ) : null}
    </div>
  );
}
