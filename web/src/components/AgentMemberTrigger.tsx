import { type ReactNode, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { ComposerAgentIcon } from "@/components/composer/ComposerAgentIcon";
import { AgentNameTag } from "@/components/AgentNameTag";
import { ComposerConfigSections } from "@/components/composer/ComposerConfigSections";
import {
  HarnessPicker,
  HarnessPickerConfigPage,
  HarnessPickerConfigRow,
} from "@/components/composer/HarnessPicker";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { defaultLevelLabel } from "@/components/ui/level-meter";
import { refreshHostModelOptions, useHostModelOptions, type Host } from "@/hooks/useHosts";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  SECTION_LABELS,
  SECTION_ORDER,
  type RegistryHarnessOption,
} from "@/hooks/useAgentRegistry";
import { findNativeModelOption } from "@/lib/codexNativeModels";
import { nativeModelLabel, normalizeEffortLabel } from "@/lib/composerModelLabel";
import { interfaceText } from "@/lib/interfaceText";
import { effortLevelsFor, reconcileEffortOnModelChange } from "@/lib/modelEffortOptions";
import { sessionDefaultModeOptions } from "@/lib/sessionDefaultModes";
import { reconcileSpeed } from "@/lib/speedTiers";

/** Menu key for the "Default" (null) row in the Model and Effort submenus. */
const DEFAULT_ROW_KEY = "__default__";

/** The host / harness / model / effort quadruple a member trigger reports. */
export interface AgentMemberValue {
  harness: string;
  model: string | null;
  effort: string | null;
  speed?: string | null;
  /** The member's saved host; null = the session's selected host. */
  hostId: string | null;
}

type Section = "host" | "harness" | "model" | "effort" | "speed";

/**
 * Compact per-member runtime trigger: harness icon, model, and effort in one
 * button whose menu holds Host › / Harness › / Model › / Effort › submenus,
 * the rows the New Chat flyout and the composer configure sessions with. The
 * Agent editor mounts one per member; the create dialog mounts it for the lead
 * (without the Host section: an unsaved bundle has nowhere to keep a host).
 */
export function AgentMemberTrigger({
  harness,
  model,
  effort,
  speed = null,
  harnessOptions,
  hostId,
  sessionHostId,
  hosts,
  onChange,
  disabled = false,
  settingsIdentity,
}: {
  harness: string;
  model: string | null;
  effort: string | null;
  speed?: string | null;
  /** `{id, label}` rows for the Harness submenu, in menu order. */
  harnessOptions: readonly (RegistryHarnessOption | { id: string; label: string })[];
  /** The member's saved host; null = the session host (the catalog fallback). */
  hostId: string | null;
  /** The New Chat host, used as the catalog source when no member host is set. */
  sessionHostId: string | null;
  /** The user's hosts; when provided the Host › section lists them. */
  hosts?: readonly Host[];
  onChange: (next: AgentMemberValue) => void;
  disabled?: boolean;
  settingsIdentity?: {
    trigger: { "aria-label"?: string; "data-settings-control": string };
    content: { "data-settings-overlay-owner": string };
    harnessChoice: { "data-settings-runtime-choice": string };
    configRow: (
      part: "harnessPicker" | "modelPicker" | "effortPicker" | "speedPicker",
      value: string,
    ) => { "data-settings-control": string; "aria-label"?: string };
  };
}) {
  const [open, setOpen] = useState(false);
  const [section, setSection] = useState<Section | null>(null);
  const isMobile = useIsMobileViewport();
  const [showUndeployed, setShowUndeployed] = useState(false);
  // A member's own host decides its catalog; without one the New Chat host
  // does, exactly as before the per-member host existed.
  const catalogHostId = hostId ?? sessionHostId;
  const { data: hostModelOptions } = useHostModelOptions(
    catalogHostId,
    harness,
    catalogHostId !== null,
  );
  const rows = hostModelOptions ?? [];
  const client = useQueryClient();
  const refresh = useMutation({
    mutationFn: (target: { host: string; harness: string }) =>
      refreshHostModelOptions(client, target.host, target.harness),
  });
  const modelOptions = rows.map((option) => ({ id: option.id, label: nativeModelLabel(option) }));
  const missingModel = model !== null && !modelOptions.some((option) => option.id === model);
  const effortLevels = effortLevelsFor(harness, rows, model);
  const speedOptions = sessionDefaultModeOptions(harness, "speed", rows, model);
  const speedLabel =
    speed &&
    (speedOptions.find((option) => option.value === speed)?.label ?? `Unavailable (${speed})`);
  const harnessLabel = harnessOptions.find((option) => option.id === harness)?.label ?? harness;
  const isUndeployed = (option: (typeof harnessOptions)[number]) =>
    "deployed" in option && option.deployed === false;
  const hiddenUndeployedCount = harnessOptions.filter(
    (option) => isUndeployed(option) && option.id !== harness,
  ).length;
  const visibleHarnessOptions = harnessOptions.filter(
    (option) => showUndeployed || !isUndeployed(option) || option.id === harness,
  );
  const modelLabel =
    model === null
      ? "Default"
      : (modelOptions.find((option) => option.id === model)?.label ?? model);
  const effortLabel =
    effort !== null && effortLevels !== null ? normalizeEffortLabel(effort) : undefined;
  const inheritedEffort =
    (model === null ? rows.find((option) => option.isDefault) : findNativeModelOption(rows, model))
      ?.defaultReasoningEffort ?? null;
  const defaultEffortLabel = defaultLevelLabel(
    inheritedEffort ? normalizeEffortLabel(inheritedEffort) : undefined,
  );
  const currentEffort = effort ?? inheritedEffort;
  const effortLevel = effortLevels?.length
    ? {
        level: effortLevels.findIndex((level) => level === currentEffort) + 1,
        total: effortLevels.length,
        inherited: effort === null,
        title: `Effort: ${effortLabel ?? defaultEffortLabel}`,
      }
    : undefined;
  const memberHost = hosts?.find((host) => host.host_id === hostId);
  const hostLabel =
    hostId === null
      ? "Session host"
      : (memberHost?.name ?? (hosts !== undefined ? "Unavailable host" : hostId)) +
        (memberHost?.status === "offline" ? " (offline)" : "");

  const selectHarness = (id: string) => {
    if (id !== harness)
      onChange({
        harness: id,
        model: null,
        effort: null,
        ...(speed !== null ? { speed: null } : {}),
        hostId,
      });
  };
  const selectModel = (nextModel: string | null) =>
    onChange({
      harness,
      model: nextModel,
      effort: reconcileEffortOnModelChange(harness, rows, nextModel, effort),
      ...(speed !== null ? { speed: reconcileSpeed(speed, rows, nextModel) } : {}),
      hostId,
    });
  const selectEffort = (nextEffort: string | null) =>
    onChange({ harness, model, effort: nextEffort, ...(speed !== null ? { speed } : {}), hostId });
  const selectSpeed = (nextSpeed: string | null) =>
    onChange({ harness, model, effort, speed: nextSpeed, hostId });
  const selectHost = (nextHostId: string | null) => {
    if (nextHostId !== hostId)
      onChange({
        harness,
        model,
        effort,
        ...(speed !== null ? { speed: null } : {}),
        hostId: nextHostId,
      });
  };
  const submenuProps = (name: Section) => ({
    open: section === name,
    onOpenChange: (next: boolean) =>
      setSection((current) => (next ? name : current === name ? null : current)),
    isMobile,
    disabled,
  });

  const hostSectionContent =
    hosts === undefined ? null : (
      <ComposerConfigSections
        extra={[
          {
            testId: "agent-member-hosts",
            header: "Host",
            choices: [
              {
                key: DEFAULT_ROW_KEY,
                label: "Session host",
                checked: hostId === null,
                onSelect: () => selectHost(null),
                testId: "agent-member-host-session",
              },
              ...hosts.map((host) => ({
                key: host.host_id,
                label: host.status === "online" ? host.name : `${host.name} · offline`,
                checked: host.host_id === hostId,
                onSelect: () => selectHost(host.host_id),
                testId: `agent-member-host-${host.host_id}`,
              })),
            ],
          },
        ]}
      />
    );
  const harnessSectionContent = (
    <>
      <ComposerConfigSections
        extra={
          visibleHarnessOptions.some((option) => "section" in option)
            ? SECTION_ORDER.filter((group) =>
                visibleHarnessOptions.some(
                  (option) => "section" in option && option.section === group,
                ),
              ).map((group) => ({
                testId: `agent-member-harness-options-${group}`,
                header: SECTION_LABELS[group],
                choices: visibleHarnessOptions
                  .filter((option) => "section" in option && option.section === group)
                  .map((option) => ({
                    key: option.id,
                    label: (
                      <>
                        <AgentNameTag
                          agentId={`harness:${option.id}`}
                          name={option.label}
                          harness={option.id}
                        />
                        {isUndeployed(option) && (
                          <span className="ml-1 text-muted-foreground">Not installed here</span>
                        )}
                      </>
                    ),
                    checked: option.id === harness,
                    onSelect: () => selectHarness(option.id),
                    testId: `agent-member-harness-${option.id}`,
                    data: settingsIdentity?.harnessChoice,
                  })),
              }))
            : [
                {
                  testId: "agent-member-harness-options",
                  header: "Harness",
                  choices: visibleHarnessOptions.map((option) => ({
                    key: option.id,
                    label: (
                      <>
                        <AgentNameTag
                          agentId={`harness:${option.id}`}
                          name={option.label}
                          harness={option.id}
                        />
                        {isUndeployed(option) && (
                          <span className="ml-1 text-muted-foreground">Not installed here</span>
                        )}
                      </>
                    ),
                    checked: option.id === harness,
                    onSelect: () => selectHarness(option.id),
                    testId: `agent-member-harness-${option.id}`,
                    data: settingsIdentity?.harnessChoice,
                  })),
                },
              ]
        }
      />
      {hiddenUndeployedCount > 0 && (
        <DropdownMenuItem
          data-testid="agent-member-show-undeployed"
          onSelect={(event) => {
            event.preventDefault();
            setShowUndeployed((current) => !current);
          }}
        >
          {showUndeployed
            ? `Hide ${hiddenUndeployedCount} not installed here`
            : `Show ${hiddenUndeployedCount} not installed here`}
        </DropdownMenuItem>
      )}
    </>
  );
  const modelSectionContent = (
    <>
      <ComposerConfigSections
        models={{
          testId: "agent-member-models",
          header: "Models",
          leading:
            rows.length === 0 ? (
              <span role="status" className="px-2 text-xs text-muted-foreground">
                {interfaceText("modelCatalogUnavailable")}
              </span>
            ) : undefined,
          choices: [
            {
              key: DEFAULT_ROW_KEY,
              label: "Default",
              checked: model === null,
              onSelect: () => selectModel(null),
              testId: "agent-member-model-default",
            },
            ...modelOptions.map((option) => ({
              key: option.id,
              label: option.label,
              checked: option.id === model,
              onSelect: () => selectModel(option.id),
              testId: `agent-member-model-${option.id}`,
              data: { "data-model-id": option.id },
            })),
            ...(missingModel
              ? [
                  {
                    key: model,
                    label: rows.length ? interfaceText("modelCatalogUnlisted", { model }) : model,
                    checked: true,
                    disabled: true,
                  },
                ]
              : []),
          ],
        }}
      />
      {catalogHostId !== null && (
        <DropdownMenuItem
          disabled={refresh.isPending}
          onSelect={(event) => {
            event.preventDefault();
            refresh.mutate({ host: catalogHostId, harness });
          }}
        >
          {interfaceText(refresh.isPending ? "agentControlsModelSyncing" : "modelCatalogRefresh")}
        </DropdownMenuItem>
      )}
    </>
  );
  const effortSectionContent =
    effortLevels === null ? null : (
      <ComposerConfigSections
        efforts={{
          testId: "agent-member-efforts",
          header: "Effort",
          level: {
            label: "Effort",
            inherited: inheritedEffort,
            onUnset: () => selectEffort(null),
            unsetTestId: "agent-member-effort-default",
          },
          choices: [
            {
              key: DEFAULT_ROW_KEY,
              label: defaultEffortLabel,
              checked: effort === null,
              onSelect: () => selectEffort(null),
              testId: "agent-member-effort-default",
            },
            ...effortLevels.map((level) => ({
              key: level,
              label: normalizeEffortLabel(level),
              checked: level === effort,
              onSelect: () => selectEffort(level),
              testId: `agent-member-effort-${level}`,
              data: { "data-effort-level": level },
            })),
          ],
        }}
      />
    );
  const speedSectionContent = (
    <ComposerConfigSections
      extra={[
        {
          testId: "agent-member-speeds",
          header: "Speed",
          choices: [
            {
              key: DEFAULT_ROW_KEY,
              label: "Default",
              checked: speed === null,
              onSelect: () => selectSpeed(null),
              testId: "agent-member-speed-default",
            },
            ...speedOptions.map((option) => ({
              key: option.value,
              label: option.label,
              checked: option.value === speed,
              onSelect: () => selectSpeed(option.value),
              testId: `agent-member-speed-${option.value}`,
            })),
          ],
        },
      ]}
    />
  );

  const sectionContent: Record<Section, ReactNode> = {
    host: hostSectionContent,
    harness: harnessSectionContent,
    model: modelSectionContent,
    effort: effortSectionContent,
    speed: speedSectionContent,
  };

  return (
    <HarnessPicker
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) {
          setSection(null);
          setShowUndeployed(false);
        }
      }}
      configOpen={section !== null}
      trigger={{
        label: [harnessLabel, modelLabel, effortLabel, speedLabel].filter(Boolean).join(" · "),
        model: modelLabel,
        effort: [effortLabel, speedLabel].filter(Boolean).join(" · ") || undefined,
        effortLevel,
        icon: <ComposerAgentIcon agent={{ name: "", harness }} sdkMarkClassName="size-[15px]" />,
        testIdPrefix: "agent-member",
        disabled,
        "data-testid": "agent-member-trigger",
        ...settingsIdentity?.trigger,
      }}
      contentIdentity={settingsIdentity?.content}
      contentAlign="start"
      contentSide="bottom"
      contentClassName={isMobile && section !== null ? "w-[calc(100vw-1.5rem)]" : undefined}
      testId="agent-member-menu"
    >
      {isMobile && section !== null ? (
        <HarnessPickerConfigPage
          backTestId="agent-member-config-back"
          testId={`agent-member-${section}-menu`}
          onBack={() => setSection(null)}
        >
          {sectionContent[section]}
        </HarnessPickerConfigPage>
      ) : (
        <>
          {hosts !== undefined && (
            <HarnessPickerConfigRow
              label="Host"
              value={hostLabel}
              testId="agent-member-host"
              configTestId="agent-member-host-menu"
              {...submenuProps("host")}
            >
              {hostSectionContent}
            </HarnessPickerConfigRow>
          )}
          <HarnessPickerConfigRow
            label="Harness"
            value={harnessLabel}
            testId="agent-member-harness"
            configTestId="agent-member-harness-menu"
            settingsControl={settingsIdentity?.configRow("harnessPicker", harnessLabel)}
            {...submenuProps("harness")}
          >
            {harnessSectionContent}
          </HarnessPickerConfigRow>
          <HarnessPickerConfigRow
            label="Model"
            value={modelLabel}
            testId="agent-member-model"
            configTestId="agent-member-model-menu"
            settingsControl={settingsIdentity?.configRow("modelPicker", modelLabel)}
            {...submenuProps("model")}
          >
            {modelSectionContent}
          </HarnessPickerConfigRow>
          {effortLevels !== null && (
            <HarnessPickerConfigRow
              label="Effort"
              value={effortLabel ?? defaultEffortLabel}
              testId="agent-member-effort"
              configTestId="agent-member-effort-menu"
              settingsControl={settingsIdentity?.configRow(
                "effortPicker",
                effort === null ? "Default" : normalizeEffortLabel(effort),
              )}
              {...submenuProps("effort")}
            >
              {effortSectionContent}
            </HarnessPickerConfigRow>
          )}
          {speedOptions.length > 0 && (
            <HarnessPickerConfigRow
              label="Speed"
              value={speed === null ? "Default" : (speedLabel ?? speed)}
              testId="agent-member-speed"
              configTestId="agent-member-speed-menu"
              settingsControl={settingsIdentity?.configRow(
                "speedPicker",
                speed === null ? "Default" : (speedLabel ?? speed),
              )}
              {...submenuProps("speed")}
            >
              {speedSectionContent}
            </HarnessPickerConfigRow>
          )}
        </>
      )}
    </HarnessPicker>
  );
}
