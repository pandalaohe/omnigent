import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RefreshCwIcon, RotateCcwIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Combobox, type ComboboxOption } from "@/components/ui/combobox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { Host } from "@/hooks/useHosts";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  cleanAgentControlsDocument,
  validateModelIdValue,
  type AgentControlFailure,
  type AgentControlsAgent,
  type AgentControlsDocument,
} from "@/lib/agentControlsApi";
import type { CallingDefaultsCatalogRow } from "@/lib/callingDefaultsApi";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import { interfaceText } from "@/lib/interfaceText";
import { selectableModelCatalog } from "@/lib/modelReference";
import { cn } from "@/lib/utils";

export interface AgentModelEditorSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  harness: string;
  agentName: string;
  agent: AgentControlsAgent | null;
  document: AgentControlsDocument;
  hosts: readonly Host[];
  initialHostId?: string;
  catalogs: readonly CallingDefaultsCatalogRow[];
  syncingCatalogs?: boolean;
  onSyncModels?: (
    hostId: string | undefined,
    harness: string,
  ) => Promise<readonly CallingDefaultsCatalogRow[]>;
  onSaveDocument: (document: AgentControlsDocument) => Promise<void>;
}

function defaultHostIdForModelSheet(
  hosts: readonly Host[],
  harness: string,
  initialHostId?: string,
): string {
  if (initialHostId && hosts.some((h) => h.host_id === initialHostId)) {
    return initialHostId;
  }
  const onlineConfigured = hosts.find(
    (h) => h.status === "online" && h.configured_harnesses?.[harness] === true,
  );
  if (onlineConfigured) return onlineConfigured.host_id;
  const anyConfigured = hosts.find((h) => h.configured_harnesses?.[harness] === true);
  if (anyConfigured) return anyConfigured.host_id;
  const online = hosts.find((h) => h.status === "online");
  if (online) return online.host_id;
  return hosts[0]?.host_id ?? "";
}

function withoutKey<V>(
  record: Readonly<Record<string, V>> | undefined,
  removedKey: string,
): Record<string, V> {
  if (!record) return {};
  return Object.fromEntries(Object.entries(record).filter(([k]) => k !== removedKey));
}

function withoutModelFailures(
  failures: AgentControlsDocument["failures"],
  harness: string,
  predicate: (entryId: string) => boolean,
): AgentControlsDocument["failures"] {
  const harnessFailures = failures?.[harness];
  if (!harnessFailures) return failures;
  const kept = Object.fromEntries(
    Object.entries(harnessFailures).filter(([entryId]) => !predicate(entryId)),
  );
  if (Object.keys(kept).length > 0) {
    return { ...failures, [harness]: kept };
  }
  const rest = withoutKey(failures, harness);
  return Object.keys(rest).length > 0 ? rest : undefined;
}

interface ModelMappingRowProps {
  harness: string;
  requested: string;
  target: string;
  modelOptions: readonly ComboboxOption[];
  hasVerifiedCatalog: boolean;
  catalogModelIds: ReadonlySet<string>;
  failure: AgentControlFailure | undefined;
  document: AgentControlsDocument;
  onUpdateDocument: (
    updater: (doc: AgentControlsDocument) => AgentControlsDocument,
  ) => Promise<void>;
}

function ModelMappingRow({
  harness,
  requested,
  target,
  modelOptions,
  hasVerifiedCatalog,
  catalogModelIds,
  failure,
  onUpdateDocument,
}: ModelMappingRowProps) {
  const [saving, setSaving] = useState(false);
  const [rowStatus, setRowStatus] = useState<{ kind: "saved" | "error"; text: string } | null>(
    null,
  );

  const isUnverified = hasVerifiedCatalog && !catalogModelIds.has(target);

  const commitTarget = async (rawNext: string) => {
    const validated = validateModelIdValue(rawNext);
    if (!validated.ok) {
      setRowStatus({ kind: "error", text: interfaceText("agentControlsModelInvalidName") });
      return;
    }
    if (validated.value === requested) {
      setRowStatus({ kind: "error", text: interfaceText("agentControlsModelSameTarget") });
      return;
    }
    if (validated.value === target) {
      setRowStatus(null);
      return;
    }
    setSaving(true);
    setRowStatus(null);
    try {
      await onUpdateDocument((next) => {
        const agents = { ...(next.agents ?? {}) };
        const agentCfg = { ...(agents[harness] ?? {}) };
        const modelCfg = { ...(agentCfg.model ?? {}) };
        const nextMap = { ...(modelCfg.map ?? {}) };
        nextMap[requested] = validated.value;
        modelCfg.map = nextMap;
        agentCfg.model = modelCfg;
        agents[harness] = agentCfg;
        next.agents = agents;
        next.failures = withoutModelFailures(
          next.failures,
          harness,
          (entryId) => entryId === `model:${requested}`,
        );
        return next;
      });
      setRowStatus({ kind: "saved", text: interfaceText("agentControlsSaved") });
    } catch (error) {
      setRowStatus({
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setSaving(false);
    }
  };

  const handleResetRow = async () => {
    setSaving(true);
    setRowStatus(null);
    try {
      await onUpdateDocument((next) => {
        const current = next.agents?.[harness]?.model?.map;
        if (current) {
          const copyMap = withoutKey(current, requested);
          if (Object.keys(copyMap).length > 0) {
            next.agents![harness] = {
              ...next.agents![harness],
              model: { ...next.agents![harness]!.model, map: copyMap },
            };
          } else if (next.agents?.[harness]) {
            const agentCopy = { ...next.agents[harness] };
            delete agentCopy.model;
            next.agents[harness] = agentCopy;
          }
        }
        next.failures = withoutModelFailures(
          next.failures,
          harness,
          (entryId) => entryId === `model:${requested}`,
        );
        return next;
      });
    } catch (error) {
      setRowStatus({
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="flex flex-col gap-2 rounded-lg border border-border bg-card/60 p-3"
      data-testid={`agent-model-row-${requested}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-muted-foreground">
            {interfaceText("agentControlsModelWhenAskedFor")}
          </span>
          <code className="break-all rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
            {requested}
          </code>
          {isUnverified && (
            <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
              {interfaceText("agentControlsUnverifiedMark")}
            </Badge>
          )}
          {failure && (
            <Badge variant="destructive" className="h-5 px-1.5 text-[10px]">
              {interfaceText("agentControlsFailedMark", {
                host: failure.host,
                date: failure.date,
              })}
            </Badge>
          )}
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          disabled={saving}
          onClick={() => void handleResetRow()}
          aria-label={`${interfaceText("agentControlsResetRow")}: ${requested}`}
          title={interfaceText("agentControlsResetRow")}
        >
          <RotateCcwIcon className="size-3.5" />
        </Button>
      </div>

      <div className="flex flex-col gap-1">
        <label className="text-[11px] font-medium text-muted-foreground">
          {interfaceText("agentControlsModelSend")}
        </label>
        <Combobox
          mode="select"
          options={
            modelOptions.some((model) => model.key === target)
              ? modelOptions
              : [{ key: target, label: target, disabled: true }, ...modelOptions]
          }
          value={target}
          onValueChange={(next) => void commitTarget(next)}
          aria-label={`${interfaceText("agentControlsModelSend")}: ${requested}`}
          placeholder={interfaceText("agentControlsModelTargetPlaceholder")}
          emptyText={() => interfaceText("modelCatalogUnavailable")}
        />
      </div>

      {failure && (
        <p
          className="text-[11px] text-destructive"
          data-testid={`agent-model-failure-${requested}`}
        >
          {interfaceText("agentControlsFailedMark", { host: failure.host, date: failure.date })}
          {failure.message ? ` · ${failure.message}` : ""}
        </p>
      )}

      {rowStatus && (
        <p
          role={rowStatus.kind === "error" ? "alert" : "status"}
          className={cn(
            "text-[11px]",
            rowStatus.kind === "error" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {rowStatus.text}
        </p>
      )}
    </div>
  );
}

export function AgentModelEditorSheet({
  open,
  onOpenChange,
  harness,
  agentName,
  agent,
  document,
  hosts,
  initialHostId,
  catalogs,
  syncingCatalogs = false,
  onSyncModels,
  onSaveDocument,
}: AgentModelEditorSheetProps) {
  const mobile = useIsMobileViewport();
  const [selectedHostId, setSelectedHostId] = useState<string>(() =>
    defaultHostIdForModelSheet(hosts, harness, initialHostId),
  );
  const [localSyncing, setLocalSyncing] = useState(false);
  const [syncStatus, setSyncStatus] = useState<{
    hostId: string;
    harness: string;
    kind: "saved" | "error";
    text: string;
  } | null>(null);
  const [resetting, setResetting] = useState(false);
  const [sheetError, setSheetError] = useState<string | null>(null);
  const [draftRequested, setDraftRequested] = useState("");
  const [draftTarget, setDraftTarget] = useState("");
  const [adding, setAdding] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setSelectedHostId((current) =>
      current && hosts.some((h) => h.host_id === current)
        ? current
        : defaultHostIdForModelSheet(hosts, harness, initialHostId),
    );
    setSyncStatus(null);
    setSheetError(null);
    setAddError(null);
  }, [open, harness, hosts, initialHostId]);

  const latestDocRef = useRef(document);
  useEffect(() => {
    latestDocRef.current = document;
  }, [document]);
  const saveQueueRef = useRef<Promise<void>>(Promise.resolve());

  const enqueueDocumentUpdate = useCallback(
    (updater: (doc: AgentControlsDocument) => AgentControlsDocument): Promise<void> => {
      const run = saveQueueRef.current.then(async () => {
        const next = cleanAgentControlsDocument(updater(structuredClone(latestDocRef.current)));
        await onSaveDocument(next);
        latestDocRef.current = next;
      });
      saveQueueRef.current = run.catch(() => undefined);
      return run;
    },
    [onSaveDocument],
  );

  const selectedHost = hosts.find((host) => host.host_id === selectedHostId) ?? null;
  const syncUnavailable =
    selectedHost === null ||
    selectedHost.status !== "online" ||
    selectedHost.configured_harnesses?.[harness] !== true;

  const selectedCatalog = useMemo(
    () => catalogs.find((row) => row.host_id === selectedHostId && row.harness === harness) ?? null,
    [catalogs, selectedHostId, harness],
  );

  const { modelOptions, catalogModelIds, hasVerifiedCatalog } = useMemo(() => {
    if (!selectedCatalog || selectedCatalog.error) {
      return {
        modelOptions: [] as ComboboxOption[],
        catalogModelIds: new Set<string>(),
        hasVerifiedCatalog: false,
      };
    }
    const rows = selectableModelCatalog(selectedCatalog.models);
    const ids = new Set<string>();
    const optionsMap = new Map<string, ComboboxOption>();
    for (const row of rows) {
      const id = typeof row.id === "string" ? row.id.trim() : "";
      const model = typeof row.model === "string" ? row.model.trim() : "";
      if (id) ids.add(id);
      if (model) ids.add(model);
      const optionId = id || model;
      if (!optionId || optionsMap.has(optionId)) continue;
      const friendly = nativeModelLabel(row);
      optionsMap.set(optionId, {
        key: optionId,
        label: optionId,
        description: friendly && friendly !== optionId ? friendly : undefined,
      });
    }
    return {
      modelOptions: [...optionsMap.values()],
      catalogModelIds: ids,
      hasVerifiedCatalog: ids.size > 0,
    };
  }, [selectedCatalog]);

  const currentMap = useMemo(
    () => document.agents?.[harness]?.model?.map ?? agent?.model_map ?? {},
    [document, harness, agent?.model_map],
  );
  const mapEntries = Object.entries(currentMap);
  const isCustomized = mapEntries.length > 0 || Boolean(agent?.model_customized);

  const handleSync = async () => {
    if (!onSyncModels || syncUnavailable) return;
    const startedHostId = selectedHostId;
    const startedHarness = harness;
    setLocalSyncing(true);
    setSyncStatus(null);
    const previousFetchedAt = selectedCatalog?.fetched_at ?? null;
    try {
      const rows = await onSyncModels(startedHostId || undefined, startedHarness);
      const refreshed = rows.find(
        (row) => row.host_id === startedHostId && row.harness === startedHarness,
      );
      const didRefresh =
        refreshed !== undefined &&
        !refreshed.stale &&
        !refreshed.error &&
        refreshed.fetched_at !== null &&
        (previousFetchedAt === null || refreshed.fetched_at > previousFetchedAt);
      setSyncStatus({
        hostId: startedHostId,
        harness: startedHarness,
        kind: didRefresh ? "saved" : "error",
        text: interfaceText(
          didRefresh ? "agentControlsModelSynced" : "agentControlsModelSyncFailed",
        ),
      });
    } catch (error) {
      setSyncStatus({
        hostId: startedHostId,
        harness: startedHarness,
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setLocalSyncing(false);
    }
  };

  const handleAddRule = async () => {
    setAddError(null);
    const reqCheck = validateModelIdValue(draftRequested);
    if (!reqCheck.ok) {
      setAddError(interfaceText("agentControlsModelInvalidName"));
      return;
    }
    const targetCheck = validateModelIdValue(draftTarget);
    if (!targetCheck.ok) {
      setAddError(interfaceText("agentControlsModelInvalidName"));
      return;
    }
    if (!modelOptions.some((option) => option.key === targetCheck.value)) {
      setAddError(interfaceText("modelCatalogUnlisted", { model: targetCheck.value }));
      return;
    }
    if (reqCheck.value in currentMap) {
      setAddError(interfaceText("agentControlsModelDuplicateKey", { value: reqCheck.value }));
      return;
    }
    if (targetCheck.value === reqCheck.value) {
      setAddError(interfaceText("agentControlsModelSameTarget"));
      return;
    }
    setAdding(true);
    try {
      await enqueueDocumentUpdate((next) => {
        const agents = { ...(next.agents ?? {}) };
        const agentCfg = { ...(agents[harness] ?? {}) };
        const modelCfg = { ...(agentCfg.model ?? {}) };
        const nextMap = { ...(modelCfg.map ?? {}) };
        nextMap[reqCheck.value] = targetCheck.value;
        modelCfg.map = nextMap;
        agentCfg.model = modelCfg;
        agents[harness] = agentCfg;
        next.agents = agents;
        return next;
      });
      setDraftRequested("");
      setDraftTarget("");
    } catch (error) {
      setAddError(error instanceof Error ? error.message : String(error));
    } finally {
      setAdding(false);
    }
  };

  const handleResetAgent = async () => {
    setResetting(true);
    setSheetError(null);
    try {
      await enqueueDocumentUpdate((next) => {
        const currentAgent = next.agents?.[harness];
        if (currentAgent) {
          const updatedAgent = withoutKey(currentAgent, "model");
          if (Object.keys(updatedAgent).length > 0) {
            next.agents = { ...(next.agents ?? {}), [harness]: updatedAgent };
          } else {
            const remainingAgents = withoutKey(next.agents, harness);
            next.agents = Object.keys(remainingAgents).length > 0 ? remainingAgents : undefined;
          }
        }
        next.failures = withoutModelFailures(next.failures, harness, (entryId) =>
          entryId.startsWith("model:"),
        );
        return next;
      });
    } catch (error) {
      setSheetError(error instanceof Error ? error.message : String(error));
    } finally {
      setResetting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="agent-model-editor-sheet"
        className={cn(
          "flex flex-col gap-4 overflow-hidden p-5",
          mobile
            ? "top-auto right-0 bottom-0 left-0 max-h-[85vh] w-full max-w-none translate-x-0 translate-y-0 rounded-t-2xl rounded-b-none"
            : "top-0 right-0 bottom-0 left-auto h-full max-h-none w-full max-w-lg translate-x-0 translate-y-0 rounded-l-2xl rounded-r-none",
        )}
      >
        <DialogHeader className="shrink-0 pr-8">
          <DialogTitle>
            {interfaceText("agentControlsModelSheetTitle", { agent: agentName })}
          </DialogTitle>
          <DialogDescription className="text-xs">
            {interfaceText("agentControlsModelSheetNote")}
          </DialogDescription>
        </DialogHeader>

        <div className="flex shrink-0 flex-col gap-1.5 rounded-lg border border-border bg-muted/30 p-2.5">
          {hosts.length > 0 ? (
            <div className="flex flex-wrap items-center gap-2">
              <div className="min-w-0 flex-1">
                <label className="mb-1 block text-[11px] font-medium text-muted-foreground">
                  {interfaceText("agentControlsModelHost")}
                </label>
                <Select value={selectedHostId} onValueChange={setSelectedHostId}>
                  <SelectTrigger
                    aria-label={interfaceText("agentControlsModelHost")}
                    className="h-8 w-full text-xs"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {hosts.map((host) => (
                      <SelectItem key={host.host_id} value={host.host_id}>
                        {host.name || host.host_id}
                        {host.status !== "online" ? ` (${host.status})` : ""}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {onSyncModels && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="mt-4 shrink-0"
                  disabled={localSyncing || syncingCatalogs || !selectedHostId || syncUnavailable}
                  onClick={() => void handleSync()}
                  data-testid="agent-model-sync-button"
                  title={
                    syncUnavailable ? interfaceText("agentControlsModelSyncUnavailable") : undefined
                  }
                >
                  <RefreshCwIcon
                    className={cn(
                      "mr-1.5 size-3.5",
                      (localSyncing || syncingCatalogs) && "animate-spin",
                    )}
                  />
                  {localSyncing || syncingCatalogs
                    ? interfaceText("agentControlsModelSyncing")
                    : interfaceText("agentControlsModelSync")}
                </Button>
              )}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              {interfaceText("agentControlsModelNoHosts")}
            </p>
          )}
          {!hasVerifiedCatalog && (
            <p className="text-[11px] text-muted-foreground" role="status">
              {interfaceText("modelCatalogUnavailable")}
            </p>
          )}
          {syncStatus && syncStatus.hostId === selectedHostId && syncStatus.harness === harness && (
            <p
              role={syncStatus.kind === "error" ? "alert" : "status"}
              className={cn(
                "text-[11px]",
                syncStatus.kind === "error" ? "text-destructive" : "text-muted-foreground",
              )}
            >
              {syncStatus.text}
            </p>
          )}
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pr-1 [scrollbar-width:thin]">
          {mapEntries.length === 0 ? (
            <p className="rounded-lg border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
              {interfaceText("agentControlsModelEmpty")}
            </p>
          ) : (
            mapEntries.map(([requested, target]) => (
              <ModelMappingRow
                key={`${requested}:${target}`}
                harness={harness}
                requested={requested}
                target={target}
                modelOptions={modelOptions}
                hasVerifiedCatalog={hasVerifiedCatalog}
                catalogModelIds={catalogModelIds}
                failure={agent?.model_failures?.[requested]}
                document={document}
                onUpdateDocument={enqueueDocumentUpdate}
              />
            ))
          )}

          <div className="flex flex-col gap-2 rounded-lg border border-border bg-card/40 p-3">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="flex flex-col gap-1">
                <label className="text-[11px] font-medium text-muted-foreground">
                  {interfaceText("agentControlsModelWhenAskedFor")}
                </label>
                <Input
                  value={draftRequested}
                  onChange={(e) => setDraftRequested(e.target.value)}
                  aria-label={interfaceText("agentControlsModelWhenAskedFor")}
                  placeholder={interfaceText("agentControlsModelRequestedPlaceholder")}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      void handleAddRule();
                    }
                  }}
                />
              </div>
              <div className="flex flex-col gap-1">
                <label className="text-[11px] font-medium text-muted-foreground">
                  {interfaceText("agentControlsModelSend")}
                </label>
                <Combobox
                  mode="select"
                  options={modelOptions}
                  value={draftTarget}
                  onValueChange={setDraftTarget}
                  aria-label={interfaceText("agentControlsModelSend")}
                  placeholder={interfaceText("agentControlsModelTargetPlaceholder")}
                  emptyText={() => interfaceText("modelCatalogUnavailable")}
                />
              </div>
            </div>
            <div className="flex items-center justify-end">
              <Button
                type="button"
                size="sm"
                disabled={adding || !modelOptions.some((model) => model.key === draftTarget)}
                onClick={() => void handleAddRule()}
                data-testid="agent-model-add-rule"
              >
                {interfaceText("agentControlsModelAddRule")}
              </Button>
            </div>
            {addError && (
              <p role="alert" className="text-[11px] text-destructive">
                {addError}
              </p>
            )}
          </div>
        </div>

        {sheetError && (
          <p role="alert" className="shrink-0 text-xs text-destructive">
            {sheetError}
          </p>
        )}

        <DialogFooter className="shrink-0 flex-row items-center justify-between gap-2 border-t border-border pt-3">
          {isCustomized ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={resetting}
              onClick={() => void handleResetAgent()}
              data-testid="agent-model-reset-agent"
            >
              {interfaceText("agentControlsResetAgent")}
            </Button>
          ) : (
            <span />
          )}
          <Button type="button" variant="outline" size="sm" onClick={() => onOpenChange(false)}>
            {interfaceText("agentControlsClose")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
