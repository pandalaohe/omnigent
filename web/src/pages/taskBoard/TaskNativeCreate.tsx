import { useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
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
import "./taskAttention.css";

export function TaskNativeCreate({
  sessions,
  defaultProjectId,
  createRequest,
  onCreated,
}: {
  sessions: BoardSession[];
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
  defaultProjectId,
  createRequest,
  onCreated,
}: {
  sessions: BoardSession[];
  defaultProjectId?: string;
  createRequest?: { projectId: string; projectName?: string; seq: number } | null;
  onCreated?: (task: BoardTask) => void;
}) {
  const { data: projectsData, isSuccess: projectsLoaded } = useProjects({ enabled: true });
  const invalidate = useInvalidateAttention();
  const titleInputRef = useRef<HTMLInputElement | null>(null);

  const [quickTitle, setQuickTitle] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [projectId, setProjectId] = useState(defaultProjectId ?? "");
  const [requestedProjectName, setRequestedProjectName] = useState<string | undefined>(undefined);
  const [owner, setOwner] = useState("user");
  const [expectedPreset, setExpectedPreset] = useState("default");
  const [expectedCustom, setExpectedCustom] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [checklistText, setChecklistText] = useState("");
  const [pendingCommit, setPendingCommit] = useState<PendingCreateCommit | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!createRequest) return;
    if (pendingCommit) {
      setExpanded(true);
      titleInputRef.current?.focus();
      return;
    }
    setProjectId(createRequest.projectId);
    setRequestedProjectName(createRequest.projectName);
    setError(null);
    setExpanded(true);
    titleInputRef.current?.focus();
  }, [createRequest, pendingCommit]);

  const projects = (Array.isArray(projectsData) ? projectsData : []).filter(
    (project): project is typeof project & { id: string } =>
      typeof project.id === "string" && project.id.length > 0,
  );
  const liveSessions = sessions.filter((s) => !s.archived);

  const resetForm = () => {
    setQuickTitle("");
    setTagsText("");
    setChecklistText("");
    setExpectedPreset("default");
    setExpectedCustom("");
    setPendingCommit(null);
    setError(null);
    setExpanded(false);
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
        const group = selectedProjectId
          ? {
              id: selectedProjectId,
              name: projectObj?.name ?? fallbackProjectName ?? selectedProjectId,
            }
          : undefined;
        const created = await createNativeTask({
          title,
          ...(group ? { group } : {}),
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

  return (
    <div className="tb-qadd-wrap">
      <form
        className="tb-qadd-bar"
        onSubmit={(event) => {
          event.preventDefault();
          void submitCreate(quickTitle, expanded);
        }}
      >
        <input
          ref={titleInputRef}
          type="text"
          aria-label={t("attn.create.quickLabel")}
          placeholder={t("attn.create.quickPlaceholder")}
          value={quickTitle}
          disabled={busy}
          onChange={(event) => setQuickTitle(event.target.value)}
        />
        <Button
          size="sm"
          type="button"
          variant={expanded ? "secondary" : "default"}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          <PlusIcon size={14} aria-hidden="true" />
          {t("attn.create.newTask")}
        </Button>
      </form>

      {expanded && (
        <div className="tb-qadd-form">
          <div className="tb-qadd-grid">
            <label className="tb-qadd-field">
              {t("attn.create.project")}
              <select value={projectId} onChange={(event) => setProjectId(event.target.value)}>
                <option value="">{t("tag.noProject")}</option>
                {projectId && !projects.some((p) => p.id === projectId) && requestedProjectName && (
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
              <Button size="sm" variant="ghost" type="button" onClick={() => setExpanded(false)}>
                {t("attn.cancel")}
              </Button>
            )}
            <Button
              size="sm"
              type="button"
              disabled={busy || (!pendingCommit && !quickTitle.trim())}
              onClick={() => void submitCreate(quickTitle, true)}
            >
              {pendingCommit ? t("attn.create.retryRemaining") : t("attn.create.submit")}
            </Button>
          </div>
        </div>
      )}

      {error && (
        <p role="alert" className="tb-attn-error">
          {error}
        </p>
      )}
    </div>
  );
}
