import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Combobox } from "@/components/ui/combobox";
import { Segmented } from "@/components/ui/segmented";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import {
  useCallingDefaultCatalogs,
  refreshCallingDefaultCatalogs,
} from "@/lib/callingDefaultCatalogQuery";
import { interfaceText } from "@/lib/interfaceText";
import { getOmnigentServerIdentity } from "@/lib/host";
import { useCallingDefaults } from "@/lib/callingDefaults";
import { captureIdentityFence } from "@/lib/identity";
import {
  clearModelOverrides,
  listModelOverrides,
  previewModelOverrides,
  replaceModelOverride,
  type ModelOverrideRow,
  type ModelOverrideTarget,
} from "@/lib/modelOverridesApi";
import {
  isUserPreferenceNamespaceDirty,
  refreshUserPreferencesFromServer,
} from "@/lib/userPreferencesSync";
import type { CallingDefaultsCatalogRow } from "@/lib/callingDefaultsApi";
import { AGENT_CALLING_DEFAULTS_ENTRY } from "@/pages/settings/search/catalog/harnesses";
import { settingsControlId, settingsControlProps } from "@/pages/settings/search/settingsControl";

const EMPTY_ROWS: ModelOverrideRow[] = [];
const keyOf = (target: ModelOverrideTarget) =>
  JSON.stringify([target.project_id ?? null, target.host_id ?? null, target.harness ?? null]);
const isStale = (row: ModelOverrideRow) =>
  !row.destinations.length ||
  row.destinations.some((destination) => destination.status !== "valid");

function DestinationDetails({ row }: { row: ModelOverrideRow }) {
  return (
    <div className="grid gap-1 text-xs text-muted-foreground">
      {row.destinations.length === 0 && interfaceText("overrideUnverified")}
      {row.destinations.map((destination) => (
        <div key={destination.host_id} className="min-w-0 break-all">
          <span>
            {destination.host_name} · {destination.harness}
          </span>
          {" · "}
          <span
            className={destination.status === "stale" ? "font-medium text-destructive" : undefined}
          >
            {interfaceText(
              destination.status === "stale"
                ? "overrideStale"
                : destination.status === "valid"
                  ? "overrideValid"
                  : "overrideUnverified",
            )}
          </span>
          {row.kind === "project" && (
            <span>
              {" · "}
              {interfaceText("overrideInherits", {
                model: destination.inherited ?? interfaceText("overrideUnverified"),
                source: destination.inherited_source ?? "",
              })}
              {destination.comparison === "equal" ? " · " + interfaceText("overrideEqual") : ""}
            </span>
          )}
        </div>
      ))}
    </div>
  );
}

function ReplacementPicker({
  row,
  catalogs,
  onSave,
  busy,
}: {
  row: ModelOverrideRow;
  catalogs: readonly CallingDefaultsCatalogRow[];
  onSave: (model: string) => void;
  busy: boolean;
}) {
  const [model, setModel] = useState("");
  const known = row.destinations.flatMap((destination) => {
    if (destination.status === "unverified") return [];
    const catalog = catalogs.find(
      (item) =>
        item.host_id === destination.host_id &&
        item.harness === destination.harness &&
        !item.error &&
        item.models.length > 0,
    );
    return catalog ? [catalog] : [];
  });
  const models = known.flatMap((catalog) => catalog.models);
  const options = row.replacement_ids.map((id) => {
    const match = models.find((candidate) => candidate.id === id || candidate.model === id);
    return { key: id, label: match ? nativeModelLabel(match) : id };
  });
  if (!options.length)
    return (
      <p className="text-xs text-muted-foreground">{interfaceText("modelCatalogUnavailable")}</p>
    );
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <Combobox
        mode="select"
        aria-label={interfaceText("overrideReplacement")}
        placeholder={interfaceText("overrideReplacement")}
        value={model}
        options={options}
        onValueChange={setModel}
        className="min-w-0 flex-1"
      />
      <Button
        {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideReplace")}
        type="button"
        size="sm"
        variant="outline"
        disabled={busy || !options.some((option) => option.key === model)}
        onClick={() => onSave(model)}
      >
        {interfaceText("overrideReplace")}
      </Button>
    </div>
  );
}

export function ModelOverridesPanel({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (value: boolean) => void;
}) {
  const client = useQueryClient();
  const catalogQuery = useCallingDefaultCatalogs(open);
  const master = useCallingDefaults();
  const isCurrent = captureIdentityFence();
  const queryKey = ["model-overrides", getOmnigentServerIdentity()] as const;
  const list = useQuery({ queryKey, queryFn: listModelOverrides, enabled: open });
  const rows = list.data ?? EMPTY_ROWS;
  const [view, setView] = useState<"project" | "stale">("project");
  const [selected, setSelected] = useState<ModelOverrideTarget[]>([]);
  const [review, setReview] = useState<
    | (Awaited<ReturnType<typeof previewModelOverrides>> & {
        targets: ModelOverrideTarget[];
        isCurrent: () => boolean;
      })
    | null
  >(null);
  const [feedback, setFeedback] = useState("");
  const [results, setResults] = useState<
    { projectId: string; name: string; status: string; reason?: string }[]
  >([]);
  const [error, setError] = useState("");
  const refresh = useMutation({ mutationFn: () => refreshCallingDefaultCatalogs(client) });
  const updateList = async () => {
    await client.invalidateQueries({ queryKey });
    await client.invalidateQueries({ queryKey: ["projects"] });
    await client.invalidateQueries({ queryKey: ["project-config"] });
  };
  useEffect(() => {
    if (open && catalogQuery.data) {
      void client.invalidateQueries({ queryKey: ["model-overrides", getOmnigentServerIdentity()] });
    }
  }, [open, catalogQuery.data, master, client]);
  const execute = useMutation({
    mutationFn: async (operation: () => Promise<void>) => operation(),
    onMutate: () => {
      setError("");
      setFeedback("");
      setResults([]);
    },
    onError: (failure) => setError(failure instanceof Error ? failure.message : String(failure)),
  });
  const visible =
    view === "stale" ? rows.filter(isStale) : rows.filter((row) => row.kind === "project");
  const selectable = visible.filter((row) => row.kind === "project").map((row) => row.target);
  const selection = selected.filter((target) =>
    rows.some((row) => row.kind === "project" && keyOf(row.target) === keyOf(target)),
  );
  const busy = execute.isPending;
  return (
    <section className="min-w-0 space-y-3 rounded-lg border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium">{interfaceText("overrideTitle")}</h3>
        <Button
          {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "reviewOverrides")}
          type="button"
          size="sm"
          variant="outline"
          onClick={() => onOpenChange(!open)}
          aria-expanded={open}
          aria-label={open ? interfaceText("overrideClose") : interfaceText("overrideOpen")}
        >
          {open ? interfaceText("overrideClose") : interfaceText("overrideOpen")}
        </Button>
      </div>
      {open && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <Segmented<"project" | "stale">
              data-settings-control={settingsControlId(
                AGENT_CALLING_DEFAULTS_ENTRY,
                "overrideView",
              )}
              label={interfaceText("overrideTitle")}
              options={[
                { value: "project", label: interfaceText("overrideProjects") },
                { value: "stale", label: interfaceText("overrideStaleList") },
              ]}
              value={view}
              onChange={(next) => {
                setView(next);
                setReview(null);
                setSelected([]);
              }}
            />
            <Button
              {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideRefresh")}
              type="button"
              size="sm"
              variant="outline"
              loading={refresh.isPending}
              onClick={() => refresh.mutate()}
            >
              {interfaceText("modelCatalogRefresh")}
            </Button>
          </div>
          {list.isPending && (
            <p role="status" className="text-sm text-muted-foreground">
              {interfaceText("overrideLoading")}
            </p>
          )}
          {(list.isError || refresh.isError || error) && (
            <p role="alert" className="break-words text-sm text-destructive">
              {error || String(list.error ?? refresh.error)}
            </p>
          )}
          {feedback && (
            <p role="status" className="text-sm">
              {feedback}
            </p>
          )}
          {results.map((result) => (
            <p key={result.projectId} className="text-xs text-muted-foreground">
              {result.name} · {result.status}
              {result.reason ? " · " + result.reason : ""}
            </p>
          ))}
          {view === "project" && !review && selectable.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideSelectAll")}
                type="button"
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => setSelected(selectable.slice(0, 200))}
              >
                {interfaceText("overrideSelectAll")}
              </Button>
              <Button
                {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overridePreview", {
                  runtime: String(selection.length),
                })}
                type="button"
                size="sm"
                disabled={busy || !selection.length || selection.length > 200}
                onClick={() =>
                  execute.mutate(async () => {
                    const preview = await previewModelOverrides(selection);
                    if (!isCurrent())
                      throw new Error("Account connection changed. Reopen settings.");
                    setReview({ ...preview, targets: selection, isCurrent });
                  })
                }
              >
                {interfaceText("overridePreview", { count: selection.length })}
              </Button>
            </div>
          )}
          {review && (
            <div className="space-y-2 rounded border border-destructive/40 p-3">
              <p className="text-sm font-medium">{interfaceText("overrideConfirmText")}</p>
              {review.rows.map((row) => (
                <div key={keyOf(row.target)} className="space-y-1">
                  <span className="text-sm">
                    {row.name} · {row.saved}
                  </span>
                  <DestinationDetails row={row} />
                </div>
              ))}
              <div className="flex flex-wrap gap-2">
                <Button
                  {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideCancel")}
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => setReview(null)}
                >
                  {interfaceText("overrideCancel")}
                </Button>
                <Button
                  {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideClear")}
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={busy || review.rows.some((row) => !row.clearable)}
                  onClick={() =>
                    execute.mutate(async () => {
                      if (!review.isCurrent())
                        throw new Error("Account connection changed. Reopen settings.");
                      const result = await clearModelOverrides(
                        review.targets,
                        review.revisions,
                        review.confirmation,
                      );
                      const count = result.results.filter((row) => row.status === "cleared").length;
                      setFeedback(
                        interfaceText("overrideClearResult", {
                          count,
                          total: result.results.length,
                        }),
                      );
                      setResults(
                        result.results.map((projectResult) => ({
                          projectId: projectResult.project_id,
                          name:
                            review.rows.find(
                              (row) => row.target.project_id === projectResult.project_id,
                            )?.name ?? projectResult.project_id,
                          status: projectResult.status,
                          reason: projectResult.reason,
                        })),
                      );
                      setReview(null);
                      setSelected([]);
                      await updateList();
                    })
                  }
                >
                  {interfaceText("overrideClear")}
                </Button>
              </div>
            </div>
          )}
          {!list.isPending && visible.length === 0 && (
            <p className="text-sm text-muted-foreground">{interfaceText("overrideEmpty")}</p>
          )}
          <div className="divide-y">
            {visible.map((row) => (
              <div key={keyOf(row.target)} className="grid min-w-0 gap-2 py-3">
                <div className="flex min-w-0 items-start gap-2">
                  {view === "project" && (
                    <Checkbox
                      {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "overrideSelect", {
                        runtime: `${row.name}, ${row.saved}`,
                      })}
                      checked={selection.some((target) => keyOf(target) === keyOf(row.target))}
                      disabled={busy || review !== null}
                      onCheckedChange={(checked) =>
                        setSelected((current) =>
                          checked === true
                            ? [...current.filter((t) => keyOf(t) !== keyOf(row.target)), row.target]
                            : current.filter((t) => keyOf(t) !== keyOf(row.target)),
                        )
                      }
                    />
                  )}
                  <div className="min-w-0 flex-1">
                    <p className="break-words text-sm font-medium">
                      {row.kind === "account" ? interfaceText("overrideAccount") : row.name}
                    </p>
                    <p className="break-all text-sm">{row.saved}</p>
                    <DestinationDetails row={row} />
                    {row.kind === "project" && !row.clearable && (
                      <p className="text-xs text-muted-foreground">
                        {interfaceText("overrideClearBlocked")}
                      </p>
                    )}
                  </div>
                </div>
                {view === "stale" && (
                  <ReplacementPicker
                    row={row}
                    catalogs={catalogQuery.data ?? []}
                    busy={busy || list.isFetching}
                    onSave={(model) =>
                      execute.mutate(async () => {
                        if (!isCurrent())
                          throw new Error("Account connection changed. Reopen settings.");
                        if (
                          row.kind === "account" &&
                          isUserPreferenceNamespaceDirty("calling_defaults")
                        )
                          throw new Error(interfaceText("overridePendingAccount"));
                        await replaceModelOverride(row, model);
                        if (row.kind === "account") await refreshUserPreferencesFromServer();
                        setFeedback(interfaceText("overrideSaved"));
                        await updateList();
                      })
                    }
                  />
                )}
              </div>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
