import { useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useProjects } from "@/hooks/useConversations";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { randomUUID } from "@/lib/randomUUID";
import {
  deleteAttentionDigest,
  formatAttentionError,
  patchPersonalAttentionSettings,
  patchProjectAttentionSettings,
  previewAttentionDigest,
  updateProjectCoordinator,
  upsertAttentionDigest,
  useAttentionSettings,
  useLiveSessions,
  type CloseGateMode,
  type DigestPreviewResponse,
  type DigestReason,
  type DigestSettings,
  type PersonalAttentionPatch,
  type PersonalAttentionSettings,
  type ProjectAttentionSettings,
} from "./taskAttentionApi";
import { t } from "./taskBoardText";
import { TASK_BOARD_ATTENTION_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import "./taskAttention.css";

const ALL_REASONS: DigestReason[] = [
  "starred",
  "watched",
  "stalled",
  "overdue",
  "waiting_on_me",
  "closed",
  "stuck",
];

function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

export function PersonalAttentionSettingsSection() {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  const nativeEnabled = taskBoardNativeAttentionAvailable(info);
  const hubEnabled = attentionHubAvailable(info);
  if (!nativeEnabled || !queryClient) return null;
  return <PersonalAttentionSettingsBody hubEnabled={hubEnabled} />;
}

function PersonalAttentionSettingsBody({ hubEnabled }: { hubEnabled: boolean }) {
  const query = useAttentionSettings(undefined, true);
  const { data: projectsData } = useProjects({ enabled: hubEnabled });
  const sessionsQuery = useLiveSessions(hubEnabled);
  const client = useQueryClient();

  const [busy, setBusy] = useState(false);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  // Digest editor state
  const [editingDigest, setEditingDigest] = useState<DigestSettings | null>(null);
  const [scopeSourcesDraft, setScopeSourcesDraft] = useState("");
  const [preview, setPreview] = useState<DigestPreviewResponse | null>(null);
  const previewSeqRef = useRef(0);

  const personal: PersonalAttentionSettings = query.data?.personal ?? {
    timezone: browserTimezone(),
    auto_watch: { created: true, dispatched: true, replied: true },
    window_minutes: 30,
    wake_cap_hour: 2,
    wake_cap_day: 20,
    quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
    digests: [],
  };
  const projects = (Array.isArray(projectsData) ? projectsData : []).filter(
    (project): project is typeof project & { id: string } =>
      typeof project.id === "string" && project.id.length > 0,
  );
  const liveSessions = (sessionsQuery.data ?? []).filter((s) => !s.archived);
  const storedTimezone = personal.timezone || browserTimezone();

  const updateEditingDigest = (next: DigestSettings | null) => {
    previewSeqRef.current += 1;
    setPreviewBusy(false);
    setPreview(null);
    setEditingDigest(next);
  };

  const openEditor = (digest: DigestSettings) => {
    previewSeqRef.current += 1;
    setPreviewBusy(false);
    setPreview(null);
    setScopeSourcesDraft((digest.scope?.sources ?? []).join(", "));
    setEditingDigest({ ...digest });
  };

  const savePersonal = async (patch: PersonalAttentionPatch) => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await patchPersonalAttentionSettings(patch);
      await client.invalidateQueries({ queryKey: ["taskBoard", "attentionSettings"] });
      setStatus(t("attn.saved"));
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const openMorningPreset = () => {
    openEditor({
      id: `morning-${randomUUID().slice(0, 8)}`,
      name: t("attn.digest.morningName"),
      schedule: {
        rrule: "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0",
        timezone: storedTimezone,
      },
      include: ["starred", "watched", "stalled", "overdue", "waiting_on_me", "closed"],
      scope: { projects: [], sources: [] },
      target: "user",
      session_kind: "all",
      unseen_only: true,
      skip_empty: true,
      max_items: 30,
      paused: false,
    });
  };

  const openBlankDigest = () => {
    openEditor({
      id: `digest-${randomUUID().slice(0, 8)}`,
      name: "",
      schedule: { rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone: storedTimezone },
      include: ["starred", "stalled", "overdue"],
      scope: { projects: [], sources: [] },
      target: "user",
      session_kind: "all",
      unseen_only: true,
      skip_empty: true,
      max_items: 30,
      paused: false,
    });
  };

  const digestWithScope = (digest: DigestSettings): DigestSettings => ({
    ...digest,
    name: digest.name.trim(),
    scope: {
      projects: digest.scope?.projects ?? [],
      sources: scopeSourcesDraft
        .split(",")
        .map((source) => source.trim())
        .filter(Boolean),
    },
  });

  const handleSaveDigest = async () => {
    if (!editingDigest || !editingDigest.name.trim() || editingDigest.include.length === 0) {
      setError(t("attn.digest.invalid"));
      return;
    }
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await upsertAttentionDigest(digestWithScope(editingDigest));
      await client.invalidateQueries({ queryKey: ["taskBoard", "attentionSettings"] });
      updateEditingDigest(null);
      setStatus(t("attn.saved"));
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteDigest = async (id: string) => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await deleteAttentionDigest(id);
      await client.invalidateQueries({ queryKey: ["taskBoard", "attentionSettings"] });
      if (editingDigest?.id === id) updateEditingDigest(null);
      setStatus(t("attn.digest.deleted"));
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const handlePreviewDigest = async (digest: DigestSettings) => {
    const seq = ++previewSeqRef.current;
    setPreviewBusy(true);
    setError(null);
    try {
      const result = await previewAttentionDigest(digest);
      if (previewSeqRef.current !== seq) return;
      setPreview(result);
    } catch (err) {
      if (previewSeqRef.current !== seq) return;
      setError(formatAttentionError(err));
    } finally {
      if (previewSeqRef.current === seq) setPreviewBusy(false);
    }
  };

  const zones = [
    ...new Set([
      browserTimezone(),
      personal.timezone,
      "UTC",
      "Asia/Shanghai",
      "America/Los_Angeles",
      "America/New_York",
      "Europe/London",
      "Asia/Tokyo",
    ]),
  ];

  return (
    <section aria-label={t("attn.settings.personalTitle")}>
      <h2>{t("attn.settings.personalTitle")}</h2>
      {error && (
        <p role="alert" className="tb-attn-error">
          {error}
        </p>
      )}
      {status && (
        <p role="status" className="tb-attn-ok">
          {status}
        </p>
      )}

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.timezone")}</b>
          <small>{t("attn.settings.timezoneHint")}</small>
        </div>
        <div className="tb-setting-control">
          <select
            {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "timezone")}
            aria-label={t("attn.settings.timezone")}
            disabled={busy}
            value={personal.timezone}
            onChange={(event) => void savePersonal({ timezone: event.target.value })}
          >
            {zones.map((zone) => (
              <option key={zone} value={zone}>
                {zone}
              </option>
            ))}
          </select>
          {personal.timezone !== browserTimezone() && (
            <Button
              {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "useBrowserTz")}
              size="sm"
              variant="ghost"
              type="button"
              disabled={busy}
              onClick={() => void savePersonal({ timezone: browserTimezone() })}
            >
              {t("attn.settings.useBrowserTz")}
            </Button>
          )}
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.window")}</b>
          <small>{t("attn.settings.windowHint")}</small>
        </div>
        <div className="tb-setting-control">
          <select
            {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "windowMinutes")}
            aria-label={t("attn.settings.window")}
            disabled={busy}
            value={personal.window_minutes}
            onChange={(event) => void savePersonal({ window_minutes: Number(event.target.value) })}
          >
            {[15, 30, 60].map((minutes) => (
              <option key={minutes} value={minutes}>
                {t("attn.settings.minutesOption", { count: minutes })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.capHour")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "capHour")}
            aria-label={t("attn.settings.capHour")}
            disabled={busy}
            value={personal.wake_cap_hour}
            onChange={(event) => void savePersonal({ wake_cap_hour: Number(event.target.value) })}
          >
            {[1, 2, 3, 5, 10].map((count) => (
              <option key={count} value={count}>
                {t("attn.settings.timesOption", { count })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.capDay")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "capDay")}
            aria-label={t("attn.settings.capDay")}
            disabled={busy}
            value={personal.wake_cap_day}
            onChange={(event) => void savePersonal({ wake_cap_day: Number(event.target.value) })}
          >
            {[10, 20, 40, 60].map((count) => (
              <option key={count} value={count}>
                {t("attn.settings.timesOption", { count })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.quietHours")}</b>
          <small>{t("attn.settings.quietHoursHint")}</small>
        </div>
        <div className="tb-setting-control">
          <Switch
            {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "quietHours")}
            aria-label={t("attn.settings.quietHours")}
            disabled={busy}
            checked={personal.quiet_hours.enabled}
            onCheckedChange={(enabled) => void savePersonal({ quiet_hours: { enabled } })}
          />
          {personal.quiet_hours.enabled && (
            <>
              <input
                {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "quietStart")}
                type="time"
                aria-label={t("attn.settings.quietStart")}
                value={personal.quiet_hours.start}
                onChange={(event) =>
                  void savePersonal({
                    quiet_hours: { start: event.target.value },
                  })
                }
              />
              <input
                {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "quietEnd")}
                type="time"
                aria-label={t("attn.settings.quietEnd")}
                value={personal.quiet_hours.end}
                onChange={(event) =>
                  void savePersonal({
                    quiet_hours: { end: event.target.value },
                  })
                }
              />
            </>
          )}
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.settings.autoWatch")}</b>
          <small>{t("attn.settings.autoWatchHint")}</small>
        </div>
        <div className="tb-setting-control">
          <label className="tb-fchip">
            <input
              {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "autoWatchCreated")}
              type="checkbox"
              disabled={busy}
              checked={personal.auto_watch.created}
              onChange={(event) =>
                void savePersonal({
                  auto_watch: { created: event.target.checked },
                })
              }
            />
            {t("attn.settings.autoWatch.created")}
          </label>
          <label className="tb-fchip">
            <input
              {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "autoWatchDispatched")}
              type="checkbox"
              disabled={busy}
              checked={personal.auto_watch.dispatched}
              onChange={(event) =>
                void savePersonal({
                  auto_watch: { dispatched: event.target.checked },
                })
              }
            />
            {t("attn.settings.autoWatch.dispatched")}
          </label>
          <label className="tb-fchip">
            <input
              {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "autoWatchReplied")}
              type="checkbox"
              disabled={busy}
              checked={personal.auto_watch.replied}
              onChange={(event) =>
                void savePersonal({
                  auto_watch: { replied: event.target.checked },
                })
              }
            />
            {t("attn.settings.autoWatch.replied")}
          </label>
        </div>
      </div>

      {/* Digests section */}
      {hubEnabled && (
        <div className="tb-digest-list">
          <div className="tb-digest-card-head">
            <b>{t("attn.digest.title")}</b>
            <div className="tb-attn-sugg-actions">
              <Button
                {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "addMorningDigest")}
                size="sm"
                variant="secondary"
                type="button"
                onClick={openMorningPreset}
              >
                {t("attn.digest.addMorning")}
              </Button>
              <Button
                {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "addCustomDigest")}
                size="sm"
                variant="ghost"
                type="button"
                onClick={openBlankDigest}
              >
                {t("attn.digest.addCustom")}
              </Button>
            </div>
          </div>

          {personal.digests.length === 0 && !editingDigest && (
            <p className="tb-attn-ck-meta">{t("attn.digest.empty")}</p>
          )}

          {personal.digests.map((digest) => (
            <div key={digest.id} className="tb-digest-card">
              <div className="tb-digest-card-head">
                <strong>{digest.name}</strong>
                <div className="tb-attn-sugg-actions">
                  <Button
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "previewDigest", {
                      runtime: digest.name,
                    })}
                    size="sm"
                    variant="ghost"
                    type="button"
                    disabled={busy || previewBusy}
                    onClick={() => void handlePreviewDigest(digest)}
                  >
                    {t("attn.digest.preview")}
                  </Button>
                  <Button
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "editDigest", {
                      runtime: digest.name,
                    })}
                    size="sm"
                    variant="ghost"
                    type="button"
                    onClick={() => openEditor(digest)}
                  >
                    {t("attn.digest.edit")}
                  </Button>
                  <Button
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "deleteDigest", {
                      runtime: digest.name,
                    })}
                    size="sm"
                    variant="ghost"
                    type="button"
                    disabled={busy}
                    onClick={() => void handleDeleteDigest(digest.id)}
                  >
                    {t("attn.digest.delete")}
                  </Button>
                </div>
              </div>
              <small className="tb-attn-ck-meta">
                {digest.schedule.rrule}
                {" · "}
                {digest.target === "user" ? t("attn.digest.targetInbox") : digest.target}
                {" · "}
                {t("attn.digest.reasonCount", { count: digest.include.length })}
              </small>
            </div>
          ))}

          {editingDigest && (
            <div className="tb-digest-card">
              <label className="tb-qadd-field">
                {t("attn.digest.name")}
                <input
                  {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestName")}
                  type="text"
                  value={editingDigest.name}
                  onChange={(event) =>
                    updateEditingDigest({ ...editingDigest, name: event.target.value })
                  }
                />
              </label>
              <div className="tb-qadd-grid">
                <label className="tb-qadd-field">
                  {t("attn.digest.rrule")}
                  <input
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestRrule")}
                    type="text"
                    value={editingDigest.schedule.rrule}
                    onChange={(event) =>
                      updateEditingDigest({
                        ...editingDigest,
                        schedule: { ...editingDigest.schedule, rrule: event.target.value },
                      })
                    }
                  />
                </label>
                <label className="tb-qadd-field">
                  {t("attn.digest.target")}
                  <select
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestTarget")}
                    value={editingDigest.target}
                    onChange={(event) =>
                      updateEditingDigest({ ...editingDigest, target: event.target.value })
                    }
                  >
                    <option value="user">{t("attn.digest.targetInbox")}</option>
                    {projects.map((p) => (
                      <option key={`coord:${p.id}`} value={`coordinator:${p.id}`}>
                        {t("attn.digest.targetCoordinator", { project: p.name })}
                      </option>
                    ))}
                    {liveSessions.map((s) => (
                      <option key={`sess:${s.id}`} value={`session:${s.id}`}>
                        {s.title || s.id}
                      </option>
                    ))}
                  </select>
                  {sessionsQuery.hasMore && (
                    <Button
                      {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "loadMoreSessions")}
                      size="sm"
                      variant="ghost"
                      type="button"
                      disabled={sessionsQuery.loadingMore}
                      onClick={sessionsQuery.loadMore}
                    >
                      {t("attn.settings.loadMoreSessions")}
                    </Button>
                  )}
                </label>
                <label className="tb-qadd-field">
                  {t("attn.digest.sessionKind")}
                  <select
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestSessionKind")}
                    value={editingDigest.session_kind}
                    onChange={(event) =>
                      updateEditingDigest({
                        ...editingDigest,
                        session_kind: event.target.value as DigestSettings["session_kind"],
                      })
                    }
                  >
                    <option value="all">{t("attn.digest.sessionKind.all")}</option>
                    <option value="root">{t("attn.digest.sessionKind.root")}</option>
                    <option value="child">{t("attn.digest.sessionKind.child")}</option>
                  </select>
                </label>
              </div>
              {projects.length > 0 && (
                <div className="tb-qadd-field">
                  <span>{t("attn.digest.scopeProjects")}</span>
                  <div className="tb-digest-reasons">
                    {projects.map((p) => {
                      const scoped = (editingDigest.scope?.projects ?? []).includes(p.id);
                      return (
                        <label key={p.id}>
                          <input
                            {...settingsControlProps(
                              TASK_BOARD_ATTENTION_ENTRY,
                              "digestScopeProject",
                              { runtime: p.name },
                            )}
                            type="checkbox"
                            checked={scoped}
                            onChange={(event) => {
                              const current = editingDigest.scope?.projects ?? [];
                              const nextProjects = event.target.checked
                                ? [...current, p.id]
                                : current.filter((id) => id !== p.id);
                              updateEditingDigest({
                                ...editingDigest,
                                scope: {
                                  projects: nextProjects,
                                  sources: editingDigest.scope?.sources ?? [],
                                },
                              });
                            }}
                          />
                          {p.name}
                        </label>
                      );
                    })}
                  </div>
                </div>
              )}
              <label className="tb-qadd-field">
                {t("attn.digest.scopeSources")}
                <input
                  {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestScopeSources")}
                  type="text"
                  placeholder={t("attn.digest.scopeSourcesPlaceholder")}
                  value={scopeSourcesDraft}
                  onChange={(event) => {
                    previewSeqRef.current += 1;
                    setPreviewBusy(false);
                    setPreview(null);
                    setScopeSourcesDraft(event.target.value);
                  }}
                />
              </label>
              <div className="tb-digest-reasons">
                {ALL_REASONS.map((reason) => {
                  const checked = editingDigest.include.includes(reason);
                  return (
                    <label key={reason}>
                      <input
                        {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestReason", {
                          runtime: reason,
                        })}
                        type="checkbox"
                        checked={checked}
                        onChange={(event) =>
                          updateEditingDigest({
                            ...editingDigest,
                            include: event.target.checked
                              ? [...editingDigest.include, reason]
                              : editingDigest.include.filter((item) => item !== reason),
                          })
                        }
                      />
                      {t(`attn.digest.reason.${reason}`)}
                    </label>
                  );
                })}
              </div>
              <div className="tb-attn-meta-row">
                <label className="tb-fchip">
                  <input
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestUnseenOnly")}
                    type="checkbox"
                    checked={editingDigest.unseen_only}
                    onChange={(event) =>
                      updateEditingDigest({ ...editingDigest, unseen_only: event.target.checked })
                    }
                  />
                  {t("attn.digest.unseenOnly")}
                </label>
                <label className="tb-fchip">
                  <input
                    {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "digestSkipEmpty")}
                    type="checkbox"
                    checked={editingDigest.skip_empty}
                    onChange={(event) =>
                      updateEditingDigest({ ...editingDigest, skip_empty: event.target.checked })
                    }
                  />
                  {t("attn.digest.skipEmpty")}
                </label>
              </div>
              <div className="tb-qadd-actions">
                <Button
                  {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "previewEditingDigest")}
                  size="sm"
                  variant="ghost"
                  type="button"
                  disabled={busy || previewBusy}
                  onClick={() => void handlePreviewDigest(digestWithScope(editingDigest))}
                >
                  {t("attn.digest.preview")}
                </Button>
                <Button
                  {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "cancelDigest")}
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => updateEditingDigest(null)}
                >
                  {t("attn.cancel")}
                </Button>
                <Button
                  {...settingsControlProps(TASK_BOARD_ATTENTION_ENTRY, "saveDigest")}
                  size="sm"
                  type="button"
                  disabled={busy}
                  onClick={() => void handleSaveDigest()}
                >
                  {t("attn.save")}
                </Button>
              </div>
            </div>
          )}

          {preview && (
            <div className="tb-digest-preview">
              <strong>{preview.title}</strong>
              {"\n"}
              {preview.empty ? t("attn.digest.previewEmpty") : preview.body_md}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export function ProjectAttentionSettingsSection({
  projectId,
  projectName,
}: {
  projectId: string;
  projectName?: string;
}) {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  if (!taskBoardNativeAttentionAvailable(info) || !queryClient) return null;
  return <ProjectAttentionSettingsBody projectId={projectId} projectName={projectName} />;
}

function ProjectAttentionSettingsBody({
  projectId,
  projectName,
}: {
  projectId: string;
  projectName?: string;
}) {
  const query = useAttentionSettings(projectId, true);
  const { data: projectsData, isFetched: projectsFetched } = useProjects({
    enabled: !projectName,
  });
  const resolvedProjectName =
    projectName ||
    (Array.isArray(projectsData) ? projectsData : []).find((p) => p.id === projectId)?.name;
  const sessionsQuery = useLiveSessions(
    Boolean(resolvedProjectName || projectsFetched),
    resolvedProjectName,
  );
  const client = useQueryClient();

  const [draft, setDraft] = useState<ProjectAttentionSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  useEffect(() => {
    if (query.data?.project) setDraft(query.data.project);
  }, [query.data?.project]);

  const settings = draft ??
    query.data?.project ?? {
      coordinator_session_id: null,
      expected_default_hours: 24,
      stall_after_minutes: 120,
      max_nudges: 2,
      close_gate: "remind",
      done_unticked_nudge: true,
    };

  const projectRootSessions = (sessionsQuery.data ?? []).filter(
    (s) => !s.archived && !s.parent_session_id && s.project_id === projectId,
  );

  const saveField = async (
    patch: Partial<Omit<ProjectAttentionSettings, "coordinator_session_id">>,
  ) => {
    const previous = draft ?? query.data?.project ?? null;
    setDraft({ ...settings, ...patch });
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const updated = await patchProjectAttentionSettings(projectId, patch);
      if (updated && typeof updated === "object" && "close_gate" in updated) {
        setDraft(updated);
      }
      await client.invalidateQueries({ queryKey: ["taskBoard", "attentionSettings", projectId] });
      setStatus(t("attn.saved"));
    } catch (err) {
      setDraft(previous);
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const saveCoordinator = async (nextSessionId: string) => {
    const previous = draft ?? query.data?.project ?? null;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const updated = await updateProjectCoordinator(
        projectId,
        nextSessionId ? "claim" : "release",
        nextSessionId || null,
      );
      setDraft(updated);
      await client.invalidateQueries({ queryKey: ["taskBoard", "attentionSettings", projectId] });
      setStatus(t("attn.saved"));
    } catch (err) {
      setDraft(previous);
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="mt-4 border-t border-border pt-4" aria-label={t("attn.project.title")}>
      <h3 className="mb-2 text-sm font-semibold">{t("attn.project.title")}</h3>
      {error && (
        <p role="alert" className="tb-attn-error">
          {error}
        </p>
      )}
      {status && (
        <p role="status" className="tb-attn-ok">
          {status}
        </p>
      )}

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.coordinator")}</b>
          <small>{t("attn.project.coordinatorHint")}</small>
        </div>
        <div className="tb-setting-control">
          <select
            aria-label={t("attn.project.coordinator")}
            disabled={busy}
            value={settings.coordinator_session_id ?? ""}
            onChange={(event) => void saveCoordinator(event.target.value)}
          >
            <option value="">{t("attn.project.coordinatorNone")}</option>
            {settings.coordinator_session_id &&
              !projectRootSessions.some((s) => s.id === settings.coordinator_session_id) && (
                <option value={settings.coordinator_session_id}>
                  {settings.coordinator_session_id}
                </option>
              )}
            {projectRootSessions.map((session) => (
              <option key={session.id} value={session.id}>
                {session.title || session.id}
              </option>
            ))}
          </select>
          {sessionsQuery.hasMore && (
            <Button
              size="sm"
              variant="ghost"
              type="button"
              disabled={sessionsQuery.loadingMore}
              onClick={sessionsQuery.loadMore}
            >
              {t("attn.settings.loadMoreSessions")}
            </Button>
          )}
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.expectedDefault")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            aria-label={t("attn.project.expectedDefault")}
            disabled={busy}
            value={settings.expected_default_hours}
            onChange={(event) =>
              void saveField({
                expected_default_hours: Number(event.target.value),
              })
            }
          >
            {[4, 8, 24, 72, 168].map((hours) => (
              <option key={hours} value={hours}>
                {t("attn.project.hoursOption", { count: hours })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.stallAfter")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            aria-label={t("attn.project.stallAfter")}
            disabled={busy}
            value={settings.stall_after_minutes}
            onChange={(event) =>
              void saveField({
                stall_after_minutes: Number(event.target.value),
              })
            }
          >
            <option value={0}>{t("attn.project.off")}</option>
            {[60, 120, 240, 480].map((minutes) => (
              <option key={minutes} value={minutes}>
                {t("attn.settings.minutesOption", { count: minutes })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.maxNudges")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            aria-label={t("attn.project.maxNudges")}
            disabled={busy}
            value={settings.max_nudges}
            onChange={(event) =>
              void saveField({
                max_nudges: Number(event.target.value),
              })
            }
          >
            {[1, 2, 3, 5].map((count) => (
              <option key={count} value={count}>
                {t("attn.settings.timesOption", { count })}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.closeGate")}</b>
        </div>
        <div className="tb-setting-control">
          <select
            aria-label={t("attn.project.closeGate")}
            disabled={busy}
            value={settings.close_gate}
            onChange={(event) =>
              void saveField({
                close_gate: event.target.value as CloseGateMode,
              })
            }
          >
            <option value="off">{t("attn.project.closeGate.off")}</option>
            <option value="remind">{t("attn.project.closeGate.remind")}</option>
            <option value="block">{t("attn.project.closeGate.block")}</option>
          </select>
        </div>
      </div>

      <div className="tb-setting-row">
        <div>
          <b>{t("attn.project.doneUnticked")}</b>
          <small>{t("attn.project.doneUntickedHint")}</small>
        </div>
        <div className="tb-setting-control">
          <Switch
            aria-label={t("attn.project.doneUnticked")}
            disabled={busy}
            checked={settings.done_unticked_nudge}
            onCheckedChange={(done_unticked_nudge) => void saveField({ done_unticked_nudge })}
          />
        </div>
      </div>
    </section>
  );
}
