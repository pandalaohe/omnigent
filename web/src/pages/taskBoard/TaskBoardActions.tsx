import { t } from "./taskBoardText";
import { Link } from "@/lib/routing";
import { lazy, Suspense, useState } from "react";
import { useProjects } from "@/hooks/useConversations";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useBoardModal } from "./taskBoardLayers";
import { Spinner } from "@/components/ui/spinner";

const Composer = lazy(() =>
  import("@/shell/NewChatDialog").then((module) => ({ default: module.NewChatLandingScreen })),
);

interface SessionAction {
  kind: "new-session";
  label: string;
  project?: string;
  prompt: string;
}

export function taskActions(value: unknown): SessionAction[] {
  if (!Array.isArray(value)) return [];
  return value.slice(0, 8).filter((entry): entry is SessionAction => {
    if (!entry || typeof entry !== "object") return false;
    return (
      entry.kind === "new-session" &&
      typeof entry.label === "string" &&
      entry.label.trim().length > 0 &&
      [...entry.label].length <= 64 &&
      typeof entry.prompt === "string" &&
      [...entry.prompt].length <= 2000 &&
      (entry.project === undefined ||
        (typeof entry.project === "string" && [...entry.project].length <= 128))
    );
  });
}

export function boardSessionLink(sessionId: string, elicitationId?: string) {
  const path = `/c/${encodeURIComponent(sessionId)}`;
  return elicitationId ? `${path}?${new URLSearchParams({ elicitation: elicitationId })}` : path;
}

export function BoardRequestLink({
  sessionId,
  elicitationId,
}: {
  sessionId: string;
  elicitationId: string;
}) {
  return <Link to={boardSessionLink(sessionId, elicitationId)}>{t("actions.goHandle")}</Link>;
}

export function TaskBoardActions({
  actions,
  fallbackPrompt,
  actionLabel,
}: {
  actions: SessionAction[];
  fallbackPrompt?: string;
  actionLabel?: string;
}) {
  const available: SessionAction[] =
    actions.length || fallbackPrompt === undefined
      ? actions
      : [{ kind: "new-session", label: t("actions.continueNew"), prompt: fallbackPrompt }];
  const [creating, setCreating] = useState(false);
  const modal = useBoardModal();
  const [draft, setDraft] = useState<{ label: string; project: string; prompt: string } | null>(
    null,
  );
  const { data: projects, isLoading } = useProjects({
    enabled: available.some((action) => !!action.project),
  });
  const projectName = (action: SessionAction) => {
    if (!action.project || !Array.isArray(projects)) return "";
    return (
      (
        projects.find((candidate) => candidate.id === action.project) ??
        projects.find((candidate) => candidate.name === action.project)
      )?.name ?? ""
    );
  };
  return (
    <>
      {available.map((action, index) => (
        <Button
          key={JSON.stringify([action, index])}
          variant="outline"
          size="sm"
          className="h-auto whitespace-normal break-words text-left"
          disabled={isLoading}
          onClick={() => {
            setDraft({
              label: actionLabel ?? action.label,
              project: projectName(action),
              prompt: action.prompt,
            });
            modal.open();
          }}
        >
          {actionLabel ?? action.label}
        </Button>
      ))}
      <Dialog
        open={draft !== null && modal.visible}
        onOpenChange={(open) => {
          if (!open && !creating) {
            setDraft(null);
            modal.close();
          }
        }}
      >
        <DialogContent
          className="max-h-[90dvh] overflow-y-auto sm:max-w-4xl"
          aria-describedby={undefined}
        >
          <DialogHeader>
            <DialogTitle>{draft?.label}</DialogTitle>
          </DialogHeader>
          {draft && (
            <Suspense fallback={<Spinner className="mx-auto size-5" />}>
              <Composer seed={draft} onCreatingChange={setCreating} />
            </Suspense>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
