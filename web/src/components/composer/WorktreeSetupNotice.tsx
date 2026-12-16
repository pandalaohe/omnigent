import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { useProjectConfig } from "@/hooks/useConversations";
import { copyText } from "@/lib/clipboard";
import { interfaceText } from "@/lib/interfaceText";
import { checkWorktreeMarkers, readWorktreeSetup } from "@/lib/worktreeSetup";

interface WorktreeSetupNoticeProps {
  projectId: string;
  hostId: string;
  worktree: string;
}

export function WorktreeSetupNotice({ projectId, hostId, worktree }: WorktreeSetupNoticeProps) {
  const { data: config } = useProjectConfig(projectId);
  const steps = readWorktreeSetup(config?.worktree_setup);
  const markers = [...new Set(steps.map((step) => step.marker))];
  const check = useQuery({
    queryKey: ["worktree-setup", hostId, worktree, markers],
    queryFn: ({ signal }) => checkWorktreeMarkers(hostId, worktree, markers, signal),
    enabled: markers.length > 0,
    staleTime: 0,
    refetchOnMount: "always",
    retry: false,
  });
  if (!check.isFetchedAfterMount || !check.isSuccess) return null;
  const missingMarkers = new Set(check.data.missing);
  const missingSteps = new Map(
    steps
      .filter((step) => missingMarkers.has(step.marker))
      .map((step) => [JSON.stringify(step), step]),
  );
  if (missingSteps.size === 0) return null;

  const recheck = async () => {
    const { data, isError } = await check.refetch();
    if (isError || data?.unconfirmed) {
      toast.error(interfaceText("worktreeSetupCheckFailed"));
    } else if (data?.missing.length === 0) {
      toast.success(interfaceText("worktreeSetupReady"));
    }
  };

  return (
    <section
      aria-label={interfaceText("worktreeSetupMissing")}
      className="mx-3 mb-1 grid max-h-48 gap-2 overflow-y-auto rounded-lg border bg-popover px-3 py-2 text-ui"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-2">
        <div role="status" className="font-medium">
          {interfaceText("worktreeSetupMissing")}
        </div>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          loading={check.isFetching}
          onClick={() => void recheck()}
        >
          {interfaceText("worktreeSetupRecheck")}
        </Button>
      </div>
      <div className="break-all text-muted-foreground">
        {interfaceText("worktreeSetupRunIn")} <code>{worktree}</code>
      </div>
      {[...missingSteps].map(([key, { marker, command }]) => (
        <div
          key={key}
          className="flex min-w-0 flex-wrap items-center justify-between gap-x-2 border-t pt-2"
        >
          <div className="min-w-0">
            <code className="block break-all text-muted-foreground">{marker}</code>
            <code className="block whitespace-pre-wrap break-all">{command}</code>
          </div>
          <Button
            type="button"
            size="sm"
            variant="outline"
            aria-label={interfaceText("worktreeSetupCopyMarker", { marker })}
            onClick={() =>
              void copyText(command).then(
                () => toast.success(interfaceText("worktreeSetupCopied")),
                () => toast.error(interfaceText("worktreeSetupCopyFailed")),
              )
            }
          >
            {interfaceText("worktreeSetupCopy")}
          </Button>
        </div>
      ))}
    </section>
  );
}
