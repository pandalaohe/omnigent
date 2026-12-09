import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { useProjects } from "@/hooks/useConversations";
import { taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  addChecklistLine,
  createNativeTask,
  formatAttentionError,
  patchAttentionItem,
  taskRef,
  useInvalidateAttention,
} from "./taskAttentionApi";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { t } from "./taskBoardText";
import { useBoardModal } from "./taskBoardLayers";
import {
  MAX_DISPLAY_CODE_POINTS,
  MAX_DISPLAY_COLUMNS,
  clipDisplayWidth,
  codePointLength,
  displayWidth,
  hasInvalidDisplayChars,
} from "./taskBoardWidth";
import "./taskAttention.css";

const NEW_SERIES_VALUE = "__new";

export function TaskNativeCreate({
  sessions,
  tasks,
  defaultProjectId,
  createRequest,
  onCreated,
}: {
  sessions: BoardSession[];
  tasks?: BoardTask[];
  defaultProjectId?: string;
  createRequest?: { projectId: string; projectName?: string; seq: number } | null;
  onCreated?: (task: BoardTask) => void;
}) {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  if (!taskBoardNativeAttentionAvailable(info) || !queryClient) return null;
  return (
    <TaskNativeCreateBody
      sessions={sessions}
      tasks={tasks}
      defaultProjectId={defaultProjectId}
      createRequest={createRequest}
      onCreated={onCreated}
    />
  );
}

interface PendingCreateCommit {
  task: BoardTask;
  ref: string;
  expectedPending: boolean;
  expectedSec: number | null;
  remainingLines: string[];
}

function TaskNativeCreateBody({
  sessions,
  tasks,
  defaultProjectId,
  createRequest,
  onCreated,
}: {
  sessions: BoardSession[];
  tasks?: BoardTask[];
  defaultProjectId?: string;
  createRequest?: { projectId: string; projectName?: string; seq: number } | null;
  onCreated?: (task: BoardTask) => void;
}) {
  const { data: projectsData, isSuccess: projectsLoaded } = useProjects({ enabled: true });
  const invalidate = useInvalidateAttention();
  const handledRequest = useRef<number | undefined>(undefined);
  const { visible: modalVisible, open: openModal, close: closeModal } = useBoardModal();

  const [quickTitle, setQuickTitle] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [projectId, setProjectId] = useState(defaultProjectId ?? "");
  const [requestedProjectName, setRequestedProjectName] = useState<string | undefined>(undefined);
  const [keyText, setKeyText] = useState("");
  const [seriesChoice, setSeriesChoice] = useState("");
  const [newSeriesName, setNewSeriesName] = useState("");
  const [owner, setOwner] = useState("user");
  const [expectedPreset, setExpectedPreset] = useState("default");
  const [expectedCustom, setExpectedCustom] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [checklistText, setChecklistText] = useState("");
  const [pendingCommit, setPendingCommit] = useState<PendingCreateCommit | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!createRequest || handledRequest.current === createRequest.seq) return;
    handledRequest.current = createRequest.seq;
    setExpanded(true);
    openModal();
    if (pendingCommit) {
      return;
    }
    setProjectId(createRequest.projectId);
    setRequestedProjectName(createRequest.projectName);
    setSeriesChoice("");
    setNewSeriesName("");
    setError(null);
  }, [createRequest, pendingCommit, openModal]);

  const projects = (Array.isArray(projectsData) ? projectsData : []).filter(
    (project): project is typeof project & { id: string } =>
      typeof project.id === "string" && project.id.length > 0,
  );
  const liveSessions = sessions.filter((s) => !s.archived);
  const effectiveProjectId = projectId || defaultProjectId || "";
  const availableSeries = useMemo(() => {
    const byId = new Map<string, string>();
    for (const task of tasks ?? []) {
      if (task["omnigent.ai:source"] !== "native") continue;
      const taskProject = task["omnigent.ai:project"] ?? "";
      if (taskProject !== effectiveProjectId) continue;
      const group = task["omnigent.ai:group"];
      if (!group?.id || group.id === taskProject) continue;
      if (!byId.has(group.id)) byId.set(group.id, group.name ?? group.id);
    }
    return [...byId.entries()]
      .map(([id, name]) => ({ id, name }))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [tasks, effectiveProjectId]);

  const trimmedKey = keyText.trim();
  const keyWidth = displayWidth(trimmedKey);
  const keyInvalid = hasInvalidDisplayChars(keyText);
  const keyOver = keyWidth > MAX_DISPLAY_COLUMNS;
  const keyTooLong = codePointLength(trimmedKey) > MAX_DISPLAY_CODE_POINTS;
  const isNewSeries = seriesChoice === NEW_SERIES_VALUE;
  const trimmedSeries = newSeriesName.trim();
  const seriesWidth = displayWidth(trimmedSeries);
  const seriesInvalid = isNewSeries && hasInvalidDisplayChars(newSeriesName);
  const seriesOver = isNewSeries && seriesWidth > MAX_DISPLAY_COLUMNS;
  const seriesTooLong = isNewSeries && codePointLength(trimmedSeries) > MAX_DISPLAY_CODE_POINTS;
  const seriesBlank = isNewSeries && !trimmedSeries;
  const keyFieldError = keyInvalid
    ? t("attn.create.invalidDisplayChars")
    : keyOver
      ? t("attn.create.keyTooWide", { used: keyWidth, limit: MAX_DISPLAY_COLUMNS })
      : keyTooLong
        ? t("attn.create.keyTooLong", { max: MAX_DISPLAY_CODE_POINTS })
        : null;
  const seriesFieldError = seriesInvalid
    ? t("attn.create.invalidDisplayChars")
    : seriesOver
      ? t("attn.create.seriesTooWide", { used: seriesWidth, limit: MAX_DISPLAY_COLUMNS })
      : seriesTooLong
        ? t("attn.create.seriesTooLong", { max: MAX_DISPLAY_CODE_POINTS })
        : null;
  const formBlocked = Boolean(keyFieldError || seriesFieldError || seriesBlank);

  const resetForm = () => {
    setQuickTitle("");
    setKeyText("");
    setSeriesChoice("");
    setNewSeriesName("");
    setTagsText("");
    setChecklistText("");
    setExpectedPreset("default");
    setExpectedCustom("");
    setPendingCommit(null);
    setError(null);
    setExpanded(false);
    closeModal();
  };

  const submitCreate = async (titleInput: string, full: boolean) => {
    const title = titleInput.trim();
    if (!title && !pendingCommit) return;

    // Validate complete draft before issuing any write.
    if (!pendingCommit) {
      if (title.length > 256) {
        setError(t("attn.create.titleTooLong"));
        return;
      }
      if (full && expectedPreset === "custom") {
        const parsedMs = expectedCustom ? Date.parse(expectedCustom) : NaN;
        const parsedSec = Math.floor(parsedMs / 1000);
        if (!Number.isFinite(parsedMs) || parsedSec < 0 || parsedSec >= 253402300800) {
          setError(t("attn.create.invalidExpected"));
          return;
        }
      }
      if (full) {
        if (keyFieldError) {
          setError(keyFieldError);
          return;
        }
        if (seriesFieldError) {
          setError(seriesFieldError);
          return;
        }
        if (seriesBlank) {
          setError(t("attn.create.seriesRequired"));
          return;
        }
        const draftLines = checklistText
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean);
        if (draftLines.length > 50) {
          setError(t("attn.create.checklistMaxLines"));
          return;
        }
        if (draftLines.some((line) => line.length > 300)) {
          setError(t("attn.create.checklistTooLong"));
          return;
        }
      }
    }

    const selectedProjectId = projectId || defaultProjectId || "";
    const projectObj = projects.find((p) => p.id === selectedProjectId);
    const fallbackProjectName =
      selectedProjectId && requestedProjectName && createRequest?.projectId === selectedProjectId
        ? requestedProjectName
        : undefined;
    if (!pendingCommit && selectedProjectId && !projectObj && !fallbackProjectName) {
      if (projectsLoaded) {
        setError(t("attn.create.invalidProject"));
        return;
      }
    }

    setBusy(true);
    setError(null);
    let commitState: PendingCreateCommit | null = pendingCommit;
    try {
      if (!commitState) {
        const keywords = full
          ? Object.fromEntries(
              tagsText
                .split(",")
                .map((tag) => tag.trim())
                .filter(Boolean)
                .map((tag) => [tag, true]),
            )
          : undefined;
        const pickedSeries =
          full && seriesChoice && seriesChoice !== NEW_SERIES_VALUE
            ? availableSeries.find((item) => item.id === seriesChoice)
            : undefined;
        const hasSeriesPayload = Boolean((full && isNewSeries && trimmedSeries) || pickedSeries);
        const created = await createNativeTask({
          title,
          ...(selectedProjectId
            ? { project: selectedProjectId }
            : hasSeriesPayload
              ? { project: null }
              : {}),
          ...(full && trimmedKey ? { key: trimmedKey } : {}),
          ...(full && isNewSeries && trimmedSeries
            ? { series: trimmedSeries }
            : pickedSeries
              ? { group: { id: pickedSeries.id } }
              : {}),
          ...(full && owner ? { owner } : {}),
          ...(keywords && Object.keys(keywords).length > 0 ? { keywords } : {}),
        });

        let expectedSec: number | null = null;
        if (full) {
          if (expectedPreset === "4h") expectedSec = Math.floor(Date.now() / 1000) + 4 * 3600;
          else if (expectedPreset === "24h")
            expectedSec = Math.floor(Date.now() / 1000) + 24 * 3600;
          else if (expectedPreset === "72h")
            expectedSec = Math.floor(Date.now() / 1000) + 72 * 3600;
          else if (expectedPreset === "custom" && expectedCustom) {
            expectedSec = Math.floor(new Date(expectedCustom).getTime() / 1000);
          }
        }
        const remainingLines = full
          ? checklistText
              .split("\n")
              .map((line) => line.trim())
              .filter(Boolean)
          : [];
        commitState = {
          task: created,
          ref: taskRef(created),
          expectedPending: expectedSec !== null && Number.isFinite(expectedSec),
          expectedSec,
          remainingLines,
        };
        setPendingCommit(commitState);
      }

      if (commitState.expectedPending && commitState.expectedSec !== null) {
        await patchAttentionItem(commitState.ref, { expected_by: commitState.expectedSec });
        commitState = { ...commitState, expectedPending: false };
        setPendingCommit(commitState);
      }

      while (commitState.remainingLines.length > 0) {
        const [nextLine, ...rest] = commitState.remainingLines;
        // eslint-disable-next-line no-await-in-loop
        await addChecklistLine(commitState.ref, nextLine);
        commitState = { ...commitState, remainingLines: rest };
        setPendingCommit(commitState);
      }

      const finalTask = commitState.task;
      const finalRef = commitState.ref;
      resetForm();
      invalidate(finalRef);
      onCreated?.(finalTask);
    } catch (err) {
      if (commitState) {
        invalidate(commitState.ref);
        setError(
          `${formatAttentionError(err)} ${t("attn.create.partialResume", { uid: commitState.task.uid })}`,
        );
      } else {
        setError(formatAttentionError(err));
      }
    } finally {
      setBusy(false);
    }
  };

  const dialogOpen = expanded && modalVisible;
  const titleField = (
    <input
      type="text"
      aria-label={t("attn.create.quickLabel")}
      placeholder={t("attn.create.quickPlaceholder")}
      value={quickTitle}
      disabled={busy}
      onChange={(event) => setQuickTitle(event.target.value)}
    />
  );
  const errorMessage = error && (
    <p role="alert" className="tb-attn-error">
      {error}
    </p>
  );

  return (
    <Dialog
      open={dialogOpen}
      onOpenChange={(open) => {
        setExpanded(open);
        if (open) openModal();
        else closeModal();
      }}
    >
      <div className="tb-qadd-wrap">
        <form
          className="tb-qadd-bar"
          onSubmit={(event) => {
            event.preventDefault();
            void submitCreate(quickTitle, false);
          }}
        >
          {!dialogOpen && titleField}
          <DialogTrigger asChild>
            <Button size="sm" type="button" disabled={busy}>
              <PlusIcon size={14} aria-hidden="true" />
              {t("attn.create.newTask")}
            </Button>
          </DialogTrigger>
        </form>

        <DialogContent
          aria-describedby={undefined}
          className="max-h-[90dvh] overflow-y-auto sm:max-w-xl max-sm:max-w-[calc(100%-24px)]"
        >
          <DialogTitle>{t("attn.create.newTask")}</DialogTitle>
          <form
            className="tb-qadd-form"
            onSubmit={(event) => {
              event.preventDefault();
              void submitCreate(quickTitle, true);
            }}
          >
            <label className="tb-qadd-field">{titleField}</label>
            <div className="tb-qadd-grid">
              <label className="tb-qadd-field">
                <span className="tb-qadd-label-row">
                  <span>{t("attn.create.key")}</span>
                  <span
                    className={`tb-qadd-col-counter${keyOver ? " is-over" : ""}`}
                    data-testid="native-create-key-counter"
                  >
                    {t("attn.create.colCounter", { used: keyWidth, limit: MAX_DISPLAY_COLUMNS })}
                  </span>
                </span>
                <input
                  type="text"
                  placeholder={t("attn.create.keyPlaceholder")}
                  value={keyText}
                  aria-invalid={Boolean(keyFieldError) || undefined}
                  onChange={(event) => setKeyText(event.target.value)}
                />
                {keyFieldError && (
                  <span role="alert" className="tb-qadd-field-err">
                    {keyFieldError}
                  </span>
                )}
              </label>
              <label className="tb-qadd-field">
                {t("attn.create.project")}
                <select
                  value={projectId}
                  onChange={(event) => {
                    setProjectId(event.target.value);
                    setSeriesChoice("");
                  }}
                >
                  <option value="">{t("tag.noProject")}</option>
                  {projectId &&
                    !projects.some((p) => p.id === projectId) &&
                    requestedProjectName && (
                      <option value={projectId}>{requestedProjectName}</option>
                    )}
                  {projects.map((project) => (
                    <option key={project.id} value={project.id}>
                      {project.name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="tb-qadd-field">
                {t("attn.create.series")}
                <select
                  value={seriesChoice}
                  onChange={(event) => setSeriesChoice(event.target.value)}
                >
                  <option value="">{t("attn.create.noSeries")}</option>
                  {availableSeries.map((series) => (
                    <option key={series.id} value={series.id}>
                      {clipDisplayWidth(series.name)}
                    </option>
                  ))}
                  <option value={NEW_SERIES_VALUE}>{t("attn.create.newSeries")}</option>
                </select>
              </label>
              {isNewSeries && (
                <label className="tb-qadd-field">
                  <span className="tb-qadd-label-row">
                    <span>{t("attn.create.newSeriesName")}</span>
                    <span
                      className={`tb-qadd-col-counter${seriesOver ? " is-over" : ""}`}
                      data-testid="native-create-series-counter"
                    >
                      {t("attn.create.colCounter", {
                        used: seriesWidth,
                        limit: MAX_DISPLAY_COLUMNS,
                      })}
                    </span>
                  </span>
                  <input
                    type="text"
                    placeholder={t("attn.create.newSeriesPlaceholder")}
                    value={newSeriesName}
                    aria-invalid={Boolean(seriesFieldError) || undefined}
                    onChange={(event) => setNewSeriesName(event.target.value)}
                  />
                  {seriesFieldError && (
                    <span role="alert" className="tb-qadd-field-err">
                      {seriesFieldError}
                    </span>
                  )}
                </label>
              )}
              <label className="tb-qadd-field">
                {t("attn.owner.label")}
                <select value={owner} onChange={(event) => setOwner(event.target.value)}>
                  <option value="user">{t("attn.owner.me")}</option>
                  {liveSessions.map((session) => (
                    <option key={session.id} value={`session:${session.id}`}>
                      {session.title || session.id}
                    </option>
                  ))}
                </select>
              </label>
              <label className="tb-qadd-field">
                {t("attn.expected.label")}
                <select
                  value={expectedPreset}
                  onChange={(event) => setExpectedPreset(event.target.value)}
                >
                  <option value="default">{t("attn.create.expectedDefault")}</option>
                  <option value="4h">{t("attn.create.expected4h")}</option>
                  <option value="24h">{t("attn.create.expected24h")}</option>
                  <option value="72h">{t("attn.create.expected72h")}</option>
                  <option value="custom">{t("attn.create.expectedCustom")}</option>
                </select>
              </label>
              {expectedPreset === "custom" && (
                <label className="tb-qadd-field">
                  {t("attn.create.expectedCustom")}
                  <input
                    type="datetime-local"
                    value={expectedCustom}
                    onChange={(event) => setExpectedCustom(event.target.value)}
                  />
                </label>
              )}
            </div>
            <label className="tb-qadd-field">
              {t("attn.create.tags")}
              <input
                type="text"
                placeholder={t("attn.create.tagsPlaceholder")}
                value={tagsText}
                onChange={(event) => setTagsText(event.target.value)}
              />
            </label>
            <label className="tb-qadd-field">
              {t("attn.create.checklist")}
              <textarea
                rows={2}
                placeholder={t("attn.create.checklistPlaceholder")}
                value={checklistText}
                onChange={(event) => setChecklistText(event.target.value)}
              />
            </label>
            <div className="tb-qadd-actions">
              {pendingCommit ? (
                <Button size="sm" variant="ghost" type="button" onClick={resetForm}>
                  {t("attn.create.startNew")}
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => {
                    setExpanded(false);
                    closeModal();
                  }}
                >
                  {t("attn.cancel")}
                </Button>
              )}
              <Button
                size="sm"
                type="submit"
                disabled={busy || (!pendingCommit && (!quickTitle.trim() || formBlocked))}
              >
                {pendingCommit ? t("attn.create.retryRemaining") : t("attn.create.submit")}
              </Button>
            </div>
            {errorMessage}
          </form>
        </DialogContent>
        {!dialogOpen && errorMessage}
      </div>
    </Dialog>
  );
}
