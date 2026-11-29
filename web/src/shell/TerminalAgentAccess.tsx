import { BotIcon } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Segmented } from "@/components/ui/segmented";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Switch } from "@/components/ui/switch";
import { useSessionTerminalAccess } from "@/hooks/useSessionTerminalAccess";
import {
  AGENT_TERMINAL_IDS,
  useTerminalAgentAccess,
  type TerminalInfo,
} from "@/hooks/useTerminals";

/**
 * Whether *terminal* is the agent's own pane rather than a shell the user owns.
 *
 * The id list alone is not enough: a user shell may declare an agent
 * terminal's name with a colliding session key (``claude`` + ``main`` reads as
 * ``terminal_claude_main``). The runner's own classification decides when it is
 * known — only ``harness`` is the agent's pane — and an older resource without
 * an origin keeps the id rule.
 */
export function isAgentHarnessTerminal(terminal: TerminalInfo): boolean {
  if (!AGENT_TERMINAL_IDS.has(terminal.id)) return false;
  return terminal.origin === undefined || terminal.origin === "harness";
}

export function hasTerminalAgentAccess(terminal: TerminalInfo): boolean {
  return (
    !isAgentHarnessTerminal(terminal) &&
    (Boolean(terminal.elevated) || terminal.agentTier !== undefined)
  );
}

export function TerminalAgentAccess({
  conversationId,
  terminal,
  compact = false,
  leading,
}: {
  conversationId: string;
  terminal: TerminalInfo;
  /** Compact single-line phone layout; when `leading` is supplied, merges with the shell header. */
  compact?: boolean;
  leading?: ReactNode;
}) {
  if (!hasTerminalAgentAccess(terminal)) return null;
  return (
    <TerminalAgentAccessControl
      conversationId={conversationId}
      terminal={terminal}
      compact={compact}
      leading={leading}
    />
  );
}

function TerminalAgentAccessControl({
  conversationId,
  terminal,
  compact,
  leading,
}: {
  conversationId: string;
  terminal: TerminalInfo;
  compact: boolean;
  leading?: ReactNode;
}) {
  const context = useSessionTerminalAccess(conversationId, terminal.hostId);
  const update = useTerminalAgentAccess(conversationId);
  const [confirmation, setConfirmation] = useState<{ instanceId: string; hostId: string } | null>(
    null,
  );
  if (terminal.agentTier !== undefined) {
    const labels = { off: "Off", read: "Read", read_write: "Read & write" } as const;
    const segmented = (
      <Segmented
        label="Agent access"
        compact={compact}
        value={terminal.agentTier}
        options={(["off", "read", "read_write"] as const).map((value) => ({
          value,
          label: labels[value],
        }))}
        disabled={
          !context.canManageAgentAccess ||
          !terminal.running ||
          !terminal.instanceId ||
          update.isPending
        }
        onChange={(tier) =>
          update.mutate({
            terminalId: terminal.id,
            instanceId: terminal.instanceId!,
            tier,
            hostId: terminal.hostId,
            hostTerminalId: terminal.hostTerminalId,
          })
        }
      />
    );
    const hasNotices =
      (terminal.elevated && terminal.agentTier === "read_write") ||
      !context.canManageAgentAccess ||
      update.isError;
    const notices = (
      <>
        {terminal.elevated && terminal.agentTier === "read_write" && (
          <p className="mt-1 text-destructive">
            The agent can run administrator commands in this terminal.
          </p>
        )}
        {!context.canManageAgentAccess && (
          <p className="text-muted-foreground">Only the host owner can change agent access.</p>
        )}
        {update.isError && (
          <p role="alert" className="text-destructive">
            {update.error.message}
          </p>
        )}
      </>
    );
    if (compact) {
      return (
        <>
          <div
            data-testid="phone-shell-header"
            className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border px-2 text-xs"
          >
            {leading}
            <div className="ml-auto flex shrink-0 items-center gap-1" title="Agent access">
              <BotIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              {segmented}
            </div>
          </div>
          {hasNotices && (
            <div className="shrink-0 border-b border-border bg-muted/40 px-2 py-1 text-xs [&>p]:mt-0">
              {notices}
            </div>
          )}
        </>
      );
    }
    return (
      <div className="shrink-0 border-b px-3 py-2 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">Agent access</span>
          {segmented}
          {terminal.hostName && (
            <span className="rounded border px-1.5 text-xs text-muted-foreground">
              {terminal.hostName}
            </span>
          )}
        </div>
        {notices}
      </div>
    );
  }
  if (!terminal.elevated) return null;
  const enabled = terminal.agentAccess === true;
  const canChange =
    context.canManageAgentAccess && terminal.running && Boolean(terminal.instanceId);
  const currentConfirmation =
    confirmation !== null &&
    confirmation.instanceId === terminal.instanceId &&
    confirmation.hostId === context.host?.host_id;
  const change = (next: boolean) => {
    if (!canChange || !terminal.instanceId || !context.host || update.isPending) return;
    if (next) setConfirmation({ instanceId: terminal.instanceId, hostId: context.host.host_id });
    else
      update.mutate({ terminalId: terminal.id, instanceId: terminal.instanceId, enabled: false });
  };
  const rootNotices = (
    <>
      {!context.canManageAgentAccess && (
        <p className="text-muted-foreground">Only the host owner can change agent access.</p>
      )}
      {update.isError && (
        <p role="alert" className="text-destructive">
          {update.error.message}
        </p>
      )}
    </>
  );
  const rootDialog = (
    <Dialog
      open={currentConfirmation}
      onOpenChange={(open) => {
        if (!open && !update.isPending) setConfirmation(null);
      }}
    >
      <DialogContent showCloseButton={!update.isPending}>
        <DialogHeader>
          <DialogTitle>Allow agent access to this root terminal?</DialogTitle>
          <DialogDescription>
            Allow {context.session?.agentName || context.session?.agentId || "this agent"} in{" "}
            {context.session?.title || conversationId} to read and type root commands in terminal{" "}
            {terminal.session || terminal.id} on {context.host?.name || context.host?.host_id}.
            Access lasts until this terminal closes or you turn it off.
          </DialogDescription>
        </DialogHeader>
        {update.isError && (
          <p role="alert" className="text-destructive">
            {update.error.message}
          </p>
        )}
        <DialogFooter>
          <Button
            variant="outline"
            className="max-md:min-h-11"
            disabled={update.isPending}
            onClick={() => setConfirmation(null)}
          >
            Cancel
          </Button>
          <Button
            disabled={!canChange || update.isPending || enabled}
            className="max-md:min-h-11"
            onClick={() => {
              if (!currentConfirmation || !confirmation || !terminal.instanceId) return;
              update.mutate(
                { terminalId: terminal.id, instanceId: confirmation.instanceId, enabled: true },
                { onSuccess: () => setConfirmation(null) },
              );
            }}
          >
            Allow agent access
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  if (compact) {
    return (
      <>
        <div
          data-testid="phone-shell-header"
          className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border px-2 text-xs"
        >
          {leading}
          <label className="ml-auto flex shrink-0 items-center gap-1.5 text-xs">
            <Switch
              aria-label="Agent access to root terminal"
              checked={enabled}
              disabled={!canChange || update.isPending}
              onCheckedChange={change}
            />
            <span className="text-muted-foreground">{enabled ? "On" : "Off"}</span>
          </label>
        </div>
        {(!context.canManageAgentAccess || update.isError) && (
          <div className="shrink-0 border-b border-border bg-muted/40 px-2 py-1 text-xs">
            {rootNotices}
          </div>
        )}
        {rootDialog}
      </>
    );
  }
  return (
    <div className="shrink-0 border-b px-3 py-2 text-sm">
      <label className="flex items-center gap-2 max-md:min-h-11">
        <span className="font-medium text-destructive">root</span>
        <Switch
          aria-label="Agent access to root terminal"
          checked={enabled}
          disabled={!canChange || update.isPending}
          onCheckedChange={change}
        />
        Agent access: {enabled ? "On" : "Off"}
      </label>
      {rootNotices}
      {rootDialog}
    </div>
  );
}
