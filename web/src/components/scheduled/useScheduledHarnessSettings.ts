import { useEffect } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  modelCatalogCacheKey,
  readModelCatalogCache,
  writeModelCatalogCache,
} from "@/lib/modelCatalogCache";
import { refreshHostModelOptions, useHostModelOptions, type Host } from "@/hooks/useHosts";
import { useSandboxModelOptions, previewIsUnsupported } from "@/hooks/useSandboxModelOptions";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId } from "@/lib/identity";
import { interfaceText } from "@/lib/interfaceText";
import {
  nativeAgentHasModelSettings,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import { effectivePermissionOptions, useAgentControls } from "@/lib/agentControlsApi";
import {
  AGY_NATIVE_FULL_PERMISSION_TIER,
  APPROVAL_SKIPPING_PERMISSION_MODES,
  CODEX_NATIVE_BYPASS_APPROVAL_OPTION,
  nativePermissionOptions,
} from "@/lib/nativeHarnessModes";
import { nativeEffortOptions } from "@/components/HarnessConfigControls";
import { harnessUnconfiguredOnHost } from "@/lib/harnessSetup";
import type { NativeModelOption } from "@/lib/types";
import { useHarnessCapabilities } from "@/lib/agentLabels";
import { callingDefaultHasModels } from "@/lib/callingDefaults";
import { sessionDefaultModeOptions, sessionModeHandler } from "@/lib/sessionDefaultModes";
import { startEffortLevelsFor } from "@/lib/modelEffortOptions";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";

const EMPTY_MODELS: NativeModelOption[] = [];

/** Whether the server accepts automation modes that skip approval; older ones may reject them. */
export function acceptsApprovalSkippingModes(info: ReturnType<typeof useServerInfo>): boolean {
  return info !== "loading" && info.scheduled_task_approval_skipping_modes === true;
}

export function isScheduledApprovalSkippingMode(mode: string): boolean {
  return mode === AGY_NATIVE_FULL_PERMISSION_TIER || APPROVAL_SKIPPING_PERMISSION_MODES.has(mode);
}

/** Resolve choices for the automation's execution target without launching it. */
export function useScheduledHarnessSettings(
  agent: AvailableAgent | undefined,
  host: Host | undefined,
  sandbox: boolean,
  model: string,
  enabled: boolean,
) {
  const info = useServerInfo();
  const harnessCapabilities = useHarnessCapabilities();
  const harness = nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent?.harness ?? null;
  const nativeModelSettings =
    nativeAgentHasModelSettings(agent) ||
    (harness !== null && callingDefaultHasModels(harness, harnessCapabilities));
  const hostModels = useHostModelOptions(
    sandbox ? null : (host?.host_id ?? null),
    harness ?? "",
    enabled &&
      nativeModelSettings &&
      !sandbox &&
      host?.status === "online" &&
      !harnessUnconfiguredOnHost(harness, host),
  );
  const client = useQueryClient();
  const refresh = useMutation({
    mutationFn: (target: { host: string; harness: string }) =>
      refreshHostModelOptions(client, target.host, target.harness),
  });
  const refreshModels =
    !sandbox && host && harness ? () => refresh.mutate({ host: host.host_id, harness }) : undefined;
  const provider = info === "loading" ? null : info.sandbox_provider;
  const capabilities =
    info !== "loading" && provider ? info.sandbox_provider_capabilities?.[provider] : undefined;
  const sandboxCatalogOffered = !!(capabilities?.default_models || capabilities?.inference_models);
  const sandboxModels = useSandboxModelOptions(
    provider,
    harness,
    agent?.id ?? null,
    getCurrentUserId(),
    enabled && sandbox && sandboxCatalogOffered,
  );
  const cacheKey = modelCatalogCacheKey(
    sandbox ? "sandbox" : "host",
    sandbox ? provider : (host?.host_id ?? null),
    harness,
    agent?.id ?? null,
  );
  const cached = sandbox && !sandboxCatalogOffered ? null : readModelCatalogCache(cacheKey);
  const sandboxData = sandboxModels.data;
  const sandboxAuthoritative =
    sandboxCatalogOffered &&
    !sandboxModels.isError &&
    sandboxData !== undefined &&
    sandboxData.status !== "unavailable";
  let liveCatalog: NativeModelOption[] | undefined = hostModels.data;
  if (sandbox) {
    liveCatalog = undefined;
    if (sandboxAuthoritative)
      liveCatalog = sandboxData.status === "ready" ? sandboxData.models : EMPTY_MODELS;
  }
  const configured =
    sandbox && (sandboxAuthoritative ? sandboxData.configured : cached?.configured) === true;
  const catalogUpdatedAt = sandbox ? sandboxModels.dataUpdatedAt : hostModels.dataUpdatedAt;
  useEffect(() => {
    const failed = sandbox ? sandboxModels.isError : hostModels.isError;
    if (enabled && !failed && liveCatalog !== undefined) {
      writeModelCatalogCache(cacheKey, liveCatalog, configured, catalogUpdatedAt);
    }
  }, [
    cacheKey,
    enabled,
    liveCatalog,
    configured,
    catalogUpdatedAt,
    sandbox,
    sandboxModels.isError,
    hostModels.isError,
  ]);
  const sandboxDefaultModels =
    sandbox &&
    capabilities?.default_models === true &&
    capabilities.inference_models !== true &&
    !(sandboxAuthoritative && sandboxData.status === "unconfigured");
  const supportsModel = nativeModelSettings || sandboxDefaultModels || configured;
  const catalog = sandbox ? (liveCatalog ?? cached?.models) : liveCatalog;
  const unsupported = sandbox && sandboxCatalogOffered && previewIsUnsupported(sandboxModels);
  const blockedReason = unsupported
    ? sandboxData?.error ||
      `No models are available for ${agent?.display_name ?? "this harness"} in this sandbox. Choose another harness.`
    : null;
  const models = catalog?.filter((option) => !option.fusion) ?? EMPTY_MODELS;
  // Like New Chat, provider default catalogs own effort choices even for Claude/Pi.
  const effortHarness = sandboxDefaultModels ? "codex-native" : harness;
  const effortsForModel = (picked: string) =>
    sandboxDefaultModels
      ? (nativeEffortOptions(effortHarness, models, picked) ?? [])
      : startEffortLevelsFor(effortHarness, models, picked).map((value) => ({
          value,
          label: normalizeEffortLabel(value),
        }));
  const efforts = effortsForModel(model);
  const supportsHarnessPermissions =
    harness === "claude-native" ||
    (info !== "loading" && info.scheduled_task_harness_settings === true);
  const approvalSkippingAccepted = acceptsApprovalSkippingModes(info);
  const permissionHandler =
    supportsHarnessPermissions && harness
      ? sessionModeHandler(harness, "permission", harnessCapabilities)
      : null;
  const agentControlsQuery = useAgentControls();
  const basePermissions =
    harness && permissionHandler
      ? sessionDefaultModeOptions(
          harness,
          "permission",
          models,
          model,
          "create",
          harnessCapabilities,
        )
      : supportsHarnessPermissions
        ? nativePermissionOptions(harness)
        : [];
  const permissions = harness
    ? effectivePermissionOptions(harness, agentControlsQuery.data, basePermissions, "create")
    : basePermissions;
  // The scheduler also accepts the native bypass mode, which is not a session preset.
  const scheduledPermissions =
    harness === "codex-native" &&
    permissionHandler === "codex-approval-preset" &&
    !permissions.some((option) => option.value === CODEX_NATIVE_BYPASS_APPROVAL_OPTION.value)
      ? [...permissions, CODEX_NATIVE_BYPASS_APPROVAL_OPTION]
      : permissions;
  const offeredPermissions = scheduledPermissions.filter(
    (option) => approvalSkippingAccepted || !isScheduledApprovalSkippingMode(option.value),
  );
  const speedOptions = harness
    ? sessionDefaultModeOptions(harness, "speed", models, model, "create", harnessCapabilities)
    : [];
  const loading = sandbox ? sandboxModels.isLoading : hostModels.isLoading;
  const error = sandbox
    ? (sandboxModels.error ??
      (sandboxData?.status === "unavailable" ? sandboxData.error || "Models unavailable" : null))
    : hostModels.error;
  let catalogMessage: string | null = null;
  if (supportsModel && !blockedReason && models.length === 0) {
    if (!sandbox && !loading) catalogMessage = interfaceText("modelCatalogUnavailable");
    else if (loading) catalogMessage = "Loading models…";
    else if (error)
      catalogMessage = "Could not load models. Default uses the agent's configuration.";
    else catalogMessage = "No model choices are available. Default uses the agent's configuration.";
  }
  return {
    harness,
    supportsModel,
    models,
    efforts,
    effortsForModel,
    permissions: offeredPermissions,
    speedOptions,
    catalogMessage,
    blockedReason,
    refreshModels,
    refreshingModels: refresh.isPending,
  };
}
