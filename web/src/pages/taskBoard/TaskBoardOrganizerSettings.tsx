import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Segmented } from "@/components/ui/segmented";
import { Textarea } from "@/components/ui/textarea";
import { ModelPicker } from "@/components/VoiceInputSettings";
import {
  listModelConnections,
  MODEL_CONNECTIONS_CHANGED,
  type ModelConnection,
} from "@/lib/modelConnectionsApi";
import {
  DigestApiError,
  invalidateDigestQueries,
  patchOrganizerSettings,
  previewOrganizer,
  useOrganizerSettings,
  type OrganizerCadence,
  type OrganizerProjectCadence,
  type OrganizerRunResponse,
  type OrganizerSettings,
} from "./taskBoardDigestApi";
import { formatNumber, t } from "./taskBoardText";

const DEFAULT_DRAFT: OrganizerSettings = {
  mode: "builtin",
  agent_id: "",
  connection: "server-llm",
  model_row: "",
  model: "",
  cadence: "daily",
  project_cadences: {},
  auto_accept_days: 3,
  backfill_days: 7,
  prompt: "",
  injections: "",
  timeout_seconds: 60,
};

const EMPTY_PROJECTS: { key: string; name: string }[] = [];

function stableCadenceJson(map: Record<string, OrganizerProjectCadence>): string {
  const entries = Object.entries(map)
    .filter(([, val]) => val !== "inherit")
    .sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify(entries);
}

export function TaskBoardOrganizerSettings({
  projects = EMPTY_PROJECTS,
}: {
  projects?: { key: string; name: string }[];
}) {
  const queryClient = useQueryClient();
  const settingsQuery = useOrganizerSettings();
  const [connections, setConnections] = useState<ModelConnection[]>([]);
  const [savedSettings, setSavedSettings] = useState<OrganizerSettings | null>(null);
  const [draft, setDraft] = useState<OrganizerSettings>(DEFAULT_DRAFT);
  const [defaults, setDefaults] = useState({ prompt: "", injections: "" });
  const [initialized, setInitialized] = useState(false);

  const [overrideProject, setOverrideProject] = useState("");
  const [overrideCadence, setOverrideCadence] = useState<OrganizerCadence>("daily");
  const [previewProject, setPreviewProject] = useState("");
  const [previewResult, setPreviewResult] = useState<OrganizerRunResponse | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [statusNotice, setStatusNotice] = useState<{ tone: "ok" | "err"; text: string } | null>(
    null,
  );

  useEffect(() => {
    let mounted = true;
    const refresh = () => {
      void listModelConnections()
        .then((res) => {
          if (mounted) setConnections(res.connections);
        })
        .catch(() => {});
    };
    refresh();
    window.addEventListener(MODEL_CONNECTIONS_CHANGED, refresh);
    return () => {
      mounted = false;
      window.removeEventListener(MODEL_CONNECTIONS_CHANGED, refresh);
    };
  }, []);

  useEffect(() => {
    if (!settingsQuery.data) return;
    setDefaults(settingsQuery.data.defaults);
    if (!initialized) {
      setSavedSettings(settingsQuery.data.settings);
      setDraft({
        ...settingsQuery.data.settings,
        prompt: settingsQuery.data.settings.prompt || settingsQuery.data.defaults.prompt,
        injections:
          settingsQuery.data.settings.injections || settingsQuery.data.defaults.injections,
      });
      setInitialized(true);
    }
  }, [settingsQuery.data, initialized]);

  useEffect(() => {
    if (!previewProject && projects[0]) {
      setPreviewProject(projects[0].key);
    }
    if (!overrideProject && projects[0]) {
      setOverrideProject(projects[0].key);
    }
  }, [projects, previewProject, overrideProject]);

  const activeProvider = connections.find((c) => c.name === draft.connection);
  const agentOptions = (settingsQuery.data?.agent_options ?? []).filter(
    (opt) => opt.mode === "custom",
  );
  const selectedAgent = agentOptions.find((opt) => opt.agent_id === draft.agent_id);

  const ready = initialized && savedSettings !== null && !settingsQuery.isError;

  function buildPatchPayload(): Partial<OrganizerSettings> {
    if (!savedSettings) return {};
    const patch: Partial<OrganizerSettings> = {};
    const normalizedAgent = draft.mode === "custom" ? draft.agent_id : "";
    const normalizedConn = draft.connection || "server-llm";
    const normalizedPrompt = draft.prompt === defaults.prompt ? "" : draft.prompt;
    const normalizedInjections = draft.injections === defaults.injections ? "" : draft.injections;

    if (draft.mode !== savedSettings.mode) patch.mode = draft.mode;
    if (normalizedAgent !== savedSettings.agent_id) patch.agent_id = normalizedAgent;
    if (normalizedConn !== (savedSettings.connection || "server-llm")) {
      patch.connection = normalizedConn;
    }
    if (draft.model_row !== savedSettings.model_row) patch.model_row = draft.model_row;
    if (draft.model !== savedSettings.model) patch.model = draft.model;
    if (draft.cadence !== savedSettings.cadence) patch.cadence = draft.cadence;
    if (
      stableCadenceJson(draft.project_cadences) !==
      stableCadenceJson(savedSettings.project_cadences)
    ) {
      patch.project_cadences = draft.project_cadences;
    }
    if (draft.auto_accept_days !== savedSettings.auto_accept_days) {
      patch.auto_accept_days = draft.auto_accept_days;
    }
    if (draft.backfill_days !== savedSettings.backfill_days) {
      patch.backfill_days = draft.backfill_days;
    }
    if (normalizedPrompt !== savedSettings.prompt) patch.prompt = normalizedPrompt;
    if (normalizedInjections !== savedSettings.injections) {
      patch.injections = normalizedInjections;
    }
    if (draft.timeout_seconds !== savedSettings.timeout_seconds) {
      patch.timeout_seconds = draft.timeout_seconds;
    }
    return patch;
  }

  async function handleSave() {
    if (!ready) return;
    setSaving(true);
    setStatusNotice(null);
    try {
      const saved = await patchOrganizerSettings(buildPatchPayload());
      setDefaults(saved.defaults);
      setSavedSettings(saved.settings);
      setDraft({
        ...saved.settings,
        prompt: saved.settings.prompt || saved.defaults.prompt,
        injections: saved.settings.injections || saved.defaults.injections,
      });
      await invalidateDigestQueries(queryClient);
      setStatusNotice({ tone: "ok", text: t("organizer.saved") });
    } catch (err) {
      const msg = err instanceof DigestApiError ? err.message : t("digest.actions.failedToast");
      setStatusNotice({ tone: "err", text: msg });
    } finally {
      setSaving(false);
    }
  }

  async function handlePreview() {
    if (!ready) return;
    setPreviewing(true);
    setStatusNotice(null);
    try {
      const result = await previewOrganizer(previewProject, buildPatchPayload());
      setPreviewResult(result);
    } catch (err) {
      const msg = err instanceof DigestApiError ? err.message : t("digest.project.organizeFailed");
      setStatusNotice({ tone: "err", text: msg });
    } finally {
      setPreviewing(false);
    }
  }

  const projectMap = new Map(projects.map((p) => [p.key, p.name || t("digest.unassignedProject")]));
  const overrideEntries = Object.entries(draft.project_cadences).filter(
    ([, val]) => val !== "inherit",
  );

  return (
    <section id="organizer-settings" aria-label={t("organizer.title")}>
      <h2>{t("organizer.title")}</h2>
      <div className="tb-dg-org-box">
        <p className="text-xs text-muted-foreground">{t("organizer.subtitle")}</p>
        <p className="text-xs text-muted-foreground">{t("organizer.liveNotice")}</p>

        {settingsQuery.isError && (
          <div role="alert" className="tb-read-error">
            <span>{t("organizer.loadFailed")}</span>
            <button
              type="button"
              className="tb-ov-link p-0"
              onClick={() => void settingsQuery.refetch()}
            >
              {t("board.retry")}
            </button>
          </div>
        )}

        <div className="tb-setting-row">
          <div>
            <b>{t("organizer.mode")}</b>
          </div>
          <div className="tb-setting-control">
            <Segmented
              label={t("organizer.mode")}
              value={draft.mode}
              onChange={(mode) => setDraft({ ...draft, mode })}
              options={[
                { value: "builtin", label: t("organizer.mode.builtin") },
                { value: "custom", label: t("organizer.mode.custom") },
              ]}
            />
          </div>
        </div>

        {draft.mode === "builtin" ? (
          <>
            <div className="tb-setting-row">
              <div>
                <b>{t("organizer.provider")}</b>
              </div>
              <div className="tb-setting-control">
                <select
                  aria-label={t("organizer.provider")}
                  value={draft.connection}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      connection: e.target.value,
                      model_row: "",
                      model: "",
                    })
                  }
                >
                  <option value="server-llm">{t("organizer.providerDefault")}</option>
                  {connections
                    .filter((conn) => conn.editable && conn.name !== "server-llm")
                    .map((conn) => (
                      <option key={conn.name} value={conn.name}>
                        {conn.display_name}
                      </option>
                    ))}
                </select>
              </div>
            </div>
            <div className="tb-setting-row">
              <div>
                <b>{t("organizer.model")}</b>
              </div>
              <div className="tb-setting-control">
                <ModelPicker
                  label={t("organizer.model")}
                  name={t("organizer.model")}
                  value={draft.model}
                  rowKey={draft.model_row}
                  models={activeProvider?.models ?? []}
                  previous={activeProvider?.model_previous_ids}
                  emptyLabel={t("organizer.modelEmpty")}
                  disabled={saving || settingsQuery.isPending}
                  onChange={(model, model_row) => setDraft({ ...draft, model, model_row })}
                />
              </div>
            </div>
          </>
        ) : (
          <div className="tb-setting-row">
            <div>
              <b>{t("organizer.agent")}</b>
              <small>{selectedAgent?.disabled_reason || t("organizer.agentNote")}</small>
            </div>
            <div className="tb-setting-control">
              <select
                aria-label={t("organizer.agent")}
                value={draft.agent_id}
                onChange={(e) => setDraft({ ...draft, agent_id: e.target.value })}
              >
                <option value="">{t("organizer.agentEmpty")}</option>
                {agentOptions.map((opt) => (
                  <option key={opt.agent_id} value={opt.agent_id} disabled={!opt.supported}>
                    {opt.disabled_reason ? `${opt.name} (${opt.disabled_reason})` : opt.name}
                  </option>
                ))}
              </select>
            </div>
          </div>
        )}

        <div className="tb-setting-row">
          <div>
            <b>{t("organizer.cadence")}</b>
          </div>
          <div className="tb-setting-control">
            <select
              aria-label={t("organizer.cadence")}
              value={draft.cadence}
              onChange={(e) => setDraft({ ...draft, cadence: e.target.value as OrganizerCadence })}
            >
              {(["daily", "6h", "2h", "manual", "off"] as const).map((cad) => (
                <option key={cad} value={cad}>
                  {t(`organizer.cadence.${cad}`)}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="tb-setting-row">
          <div>
            <b>{t("organizer.autoAccept")}</b>
          </div>
          <div className="tb-setting-control">
            <select
              aria-label={t("organizer.autoAccept")}
              value={String(draft.auto_accept_days)}
              onChange={(e) =>
                setDraft({ ...draft, auto_accept_days: Number(e.target.value) as 0 | 3 | 7 })
              }
            >
              {([3, 7, 0] as const).map((days) => (
                <option key={days} value={String(days)}>
                  {t(`organizer.autoAccept.${days}`)}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="tb-setting-row">
          <div>
            <b>{t("organizer.backfill")}</b>
          </div>
          <div className="tb-setting-control">
            <select
              aria-label={t("organizer.backfill")}
              value={String(draft.backfill_days)}
              onChange={(e) =>
                setDraft({ ...draft, backfill_days: Number(e.target.value) as 0 | 7 | 30 })
              }
            >
              {([7, 30, 0] as const).map((days) => (
                <option key={days} value={String(days)}>
                  {t(`organizer.backfill.${days}`)}
                </option>
              ))}
            </select>
          </div>
        </div>

        {projects.length > 0 && (
          <div className="flex flex-col gap-1.5">
            <b className="text-xs">{t("organizer.projectOverrides")}</b>
            <div className="tb-dg-actions-row">
              <select
                aria-label={t("organizer.projectSelect")}
                value={overrideProject}
                onChange={(e) => setOverrideProject(e.target.value)}
              >
                {projects.map((proj) => (
                  <option key={proj.key} value={proj.key}>
                    {proj.name || t("digest.unassignedProject")}
                  </option>
                ))}
              </select>
              <select
                aria-label={t("organizer.cadence")}
                value={overrideCadence}
                onChange={(e) => setOverrideCadence(e.target.value as OrganizerCadence)}
              >
                {(["daily", "6h", "2h", "manual", "off"] as const).map((cad) => (
                  <option key={cad} value={cad}>
                    {t(`organizer.cadence.${cad}`)}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="tb-ov-btn"
                disabled={!overrideProject}
                onClick={() => {
                  if (!overrideProject) return;
                  setDraft({
                    ...draft,
                    project_cadences: {
                      ...draft.project_cadences,
                      [overrideProject]: overrideCadence,
                    },
                  });
                }}
              >
                {t("organizer.addOverride")}
              </button>
            </div>
            {overrideEntries.length > 0 && (
              <div className="tb-dg-org-overrides">
                {overrideEntries.map(([pk, cad]) => (
                  <div key={pk} className="tb-dg-org-override-row">
                    <span>{`${projectMap.get(pk) ?? pk} · ${t(`organizer.cadence.${cad}`)}`}</span>
                    <button
                      type="button"
                      className="tb-ov-btn"
                      onClick={() => {
                        const next: Record<string, OrganizerProjectCadence> = {
                          ...draft.project_cadences,
                          [pk]: "inherit",
                        };
                        setDraft({ ...draft, project_cadences: next });
                      }}
                    >
                      {t("organizer.removeOverride")}
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        <div className="flex flex-col gap-1">
          <div className="flex items-center justify-between gap-2">
            <b className="text-xs">{t("organizer.prompt")}</b>
            <button
              type="button"
              className="tb-ov-link p-0"
              onClick={() => setDraft({ ...draft, prompt: defaults.prompt })}
            >
              {t("organizer.restoreDefault")}
            </button>
          </div>
          <Textarea
            aria-label={t("organizer.prompt")}
            rows={4}
            value={draft.prompt}
            onChange={(e) => setDraft({ ...draft, prompt: e.target.value })}
          />
        </div>

        <div className="flex flex-col gap-1">
          <div className="flex items-center justify-between gap-2">
            <b className="text-xs">{t("organizer.injections")}</b>
            <button
              type="button"
              className="tb-ov-link p-0"
              onClick={() => setDraft({ ...draft, injections: defaults.injections })}
            >
              {t("organizer.restoreDefault")}
            </button>
          </div>
          <Textarea
            aria-label={t("organizer.injections")}
            rows={3}
            value={draft.injections}
            onChange={(e) => setDraft({ ...draft, injections: e.target.value })}
          />
        </div>

        <div className="tb-dg-actions-row">
          {projects.length > 0 && (
            <select
              aria-label={t("organizer.previewProject")}
              value={previewProject}
              onChange={(e) => setPreviewProject(e.target.value)}
            >
              {projects.map((proj) => (
                <option key={proj.key} value={proj.key}>
                  {proj.name || t("digest.unassignedProject")}
                </option>
              ))}
            </select>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!ready || previewing || saving}
            onClick={() => void handlePreview()}
          >
            {t(previewing ? "organizer.previewing" : "organizer.previewRun")}
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={!ready || saving || previewing}
            onClick={() => void handleSave()}
          >
            {t(saving ? "organizer.saving" : "organizer.save")}
          </Button>
        </div>

        {statusNotice && (
          <p
            role={statusNotice.tone === "err" ? "alert" : "status"}
            className={
              statusNotice.tone === "err"
                ? "text-xs text-destructive"
                : "text-xs text-muted-foreground"
            }
          >
            {statusNotice.text}
          </p>
        )}

        {previewResult && (
          <div className="tb-dg-preview-box" role="region" aria-label={t("organizer.previewTitle")}>
            <strong>{t("organizer.previewTitle")}</strong>
            {previewResult.ran && previewResult.proposed ? (
              <>
                {previewResult.proposed.project_summary && (
                  <p>{previewResult.proposed.project_summary}</p>
                )}
                <span>
                  {t("organizer.previewSummaries", {
                    count: formatNumber(previewResult.proposed.ask_summaries.length),
                    links: formatNumber(previewResult.proposed.candidate_links.length),
                    groups: formatNumber(previewResult.proposed.candidate_groups.length),
                  })}
                </span>
              </>
            ) : (
              <span>{t("organizer.previewNoChanges")}</span>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
