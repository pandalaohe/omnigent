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
  createRequest?: { projectId: string; seq: number } | null;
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

function TaskNativeCreateBody({
  sessions,
  defaultProjectId,
  createRequest,
  onCreated,
}: {
  sessions: BoardSession[];
  defaultProjectId?: string;
  createRequest?: { projectId: string; seq: number } | null;
  onCreated?: (task: BoardTask) => void;
}) {
  const { data: projectsData } = useProjects({ enabled: true });
  const invalidate = useInvalidateAttention();
  const titleInputRef = useRef<HTMLInputElement | null>(null);

  const [quickTitle, setQuickTitle] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [projectId, setProjectId] = useState(defaultProjectId ?? "");
  const [owner, setOwner] = useState("user");
  const [expectedPreset, setExpectedPreset] = useState("default");
  const [expectedCustom, setExpectedCustom] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [checklistText, setChecklistText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!createRequest) return;
    setProjectId(createRequest.projectId);
    setExpanded(true);
    titleInputRef.current?.focus();
  }, [createRequest]);

  const projects = (Array.isArray(projectsData) ? projectsData : []).filter(
    (project): project is typeof project & { id: string } =>
      typeof project.id === "string" && project.id.length > 0,
  );
  const liveSessions = sessions.filter((s) => !s.archived);

  const submitCreate = async (titleInput: string, full: boolean) => {
    const title = titleInput.trim();
    if (!title) return;
    setBusy(true);
    setError(null);
    try {
      const selectedProjectId = projectId || defaultProjectId || "";
      const projectObj = projects.find((p) => p.id === selectedProjectId);
      const keywords = full
        ? Object.fromEntries(
            tagsText
              .split(",")
              .map((tag) => tag.trim())
              .filter(Boolean)
              .map((tag) => [tag, true]),
          )
        : undefined;
      const created = await createNativeTask({
        title,
        ...(projectObj ? { group: { id: projectObj.id, name: projectObj.name } } : {}),
        ...(full && owner ? { owner } : {}),
        ...(keywords && Object.keys(keywords).length > 0 ? { keywords } : {}),
      });

      const ref = taskRef(created);
      if (full) {
        let expectedSec: number | null = null;
        if (expectedPreset === "4h") expectedSec = Math.floor(Date.now() / 1000) + 4 * 3600;
        else if (expectedPreset === "24h") expectedSec = Math.floor(Date.now() / 1000) + 24 * 3600;
        else if (expectedPreset === "72h") expectedSec = Math.floor(Date.now() / 1000) + 72 * 3600;
        else if (expectedPreset === "custom" && expectedCustom) {
          expectedSec = Math.floor(new Date(expectedCustom).getTime() / 1000);
        }
        if (expectedSec !== null && Number.isFinite(expectedSec)) {
          await patchAttentionItem(ref, { expected_by: expectedSec });
        }
        const lines = checklistText
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean);
        for (const line of lines) {
          // eslint-disable-next-line no-await-in-loop
          await addChecklistLine(ref, line);
        }
      }

      setQuickTitle("");
      setTagsText("");
      setChecklistText("");
      setExpectedPreset("default");
      setExpectedCustom("");
      setExpanded(false);
      invalidate(ref);
      onCreated?.(created);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("attn.error.generic"));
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
            <Button size="sm" variant="ghost" type="button" onClick={() => setExpanded(false)}>
              {t("attn.cancel")}
            </Button>
            <Button
              size="sm"
              type="button"
              disabled={busy || !quickTitle.trim()}
              onClick={() => void submitCreate(quickTitle, true)}
            >
              {t("attn.create.submit")}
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
