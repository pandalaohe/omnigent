import { BotIcon, CheckIcon, ChevronDownIcon, ClipboardPasteIcon } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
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
import type { TerminalPasteOutcome } from "@/lib/terminalPaste";
import { cn } from "@/lib/utils";

type AgentTier = NonNullable<TerminalInfo["agentTier"]>;

export interface TerminalPasteBarControl {
  canPaste: boolean;
  disabledReason?: string;
  onPaste: () => void;
  outcome?: TerminalPasteOutcome | null;
}

const TIER_LABELS: Record<AgentTier, string> = {
  off: "Off",
  read: "Read",
  read_write: "Read & write",
};

const TIER_SHORT_LABELS: Record<AgentTier, string> = {
  off: "Off",
  read: "Read",
  read_write: "R/W",
};

const TIER_DOT_CLASS: Record<AgentTier, string> = {
  off: "bg-muted-foreground/45",
  read: "bg-sky-500",
  read_write: "bg-emerald-500",
};

/** Wires a single TerminalView's paste pipeline to the desktop Agent access bar. */
export function useTerminalPasteBarControl({
  readOnly,
  running,
  active = true,
  resetKey,
}: {
  readOnly: boolean;
  running: boolean;
  active?: boolean;
  resetKey: string;
}) {
  const controllerRef = useRef<{ paste: () => Promise<void> } | null>(null);
  const [trackedResetKey, setTrackedResetKey] = useState(resetKey);
  const [connected, setConnected] = useState(false);
  const [outcome, setOutcome] = useState<TerminalPasteOutcome | null>(null);
  const timerRef = useRef<number | null>(null);

  if (trackedResetKey !== resetKey) {
    setTrackedResetKey(resetKey);
    setConnected(false);
    setOutcome(null);
  }

  useEffect(
    () => () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    },
    [resetKey],
  );

  const onPasteReady = useCallback((controller: { paste: () => Promise<void> } | null) => {
    controllerRef.current = controller;
  }, []);

  const onPasteOutcome = useCallback((next: TerminalPasteOutcome) => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (next.status === "pending") {
      setOutcome(null);
      return;
    }
    setOutcome(next);
    timerRef.current = window.setTimeout(
      () => {
        timerRef.current = null;
        setOutcome(null);
      },
      next.status === "pasted" ? 2500 : 4000,
    );
  }, []);

  const onConnectionState = useCallback((state: { kind: string } | null) => {
    setConnected(state?.kind === "connected");
  }, []);

  const canPaste = !readOnly && running && connected && active;
  const control: TerminalPasteBarControl = {
    canPaste,
    disabledReason: readOnly
      ? "Read-only terminal"
      : !running || !connected
        ? "Terminal is not connected"
        : undefined,
    onPaste: () => {
      void controllerRef.current?.paste();
    },
    outcome,
  };

  return { control, onPasteReady, onPasteOutcome, onConnectionState };
}

function TerminalPasteAction({ control }: { control: TerminalPasteBarControl }) {
  const pasted = control.outcome?.status === "pasted";
  return (
    <div className="ml-auto flex shrink-0 items-center gap-1.5">
      <Button
        type="button"
        variant="outline"
        size="xs"
        disabled={!control.canPaste}
        title={control.canPaste ? "Paste into terminal" : control.disabledReason}
        aria-label="Paste into terminal"
        data-testid="terminal-paste-button"
        onClick={control.onPaste}
        className={cn(
          "h-8 gap-1.5 px-2.5 text-xs font-medium transition-colors",
          pasted
            ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 hover:bg-emerald-500/15 dark:text-emerald-400"
            : "text-foreground/90",
        )}
      >
        {pasted ? (
          <CheckIcon className="size-3.5 shrink-0" aria-hidden="true" />
        ) : (
          <ClipboardPasteIcon
            className="size-3.5 shrink-0 text-muted-foreground"
            aria-hidden="true"
          />
        )}
        <span data-testid="terminal-paste-label">{pasted ? "Pasted" : "Paste"}</span>
      </Button>
      {pasted && (
        <span role="status" data-testid="terminal-paste-status" className="sr-only">
          Pasted
        </span>
      )}
    </div>
  );
}

function TerminalPasteError({ control }: { control?: TerminalPasteBarControl }) {
  if (control?.outcome?.status !== "error") return null;
  return (
    <p role="alert" data-testid="terminal-paste-status" className="mt-1 text-xs text-destructive">
      {control.outcome.message}
    </p>
  );
}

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
  portalTarget,
  pasteControl,
}: {
  conversationId: string;
  terminal: TerminalInfo;
  /** Compact single-line phone layout; when `leading` is supplied, merges with the shell header. */
  compact?: boolean;
  leading?: ReactNode;
  /** Header slot element to portal the merged phone shell controls into. */
  portalTarget?: HTMLElement | null;
  /** Desktop paste-into-terminal action rendered on the right side of the bar. */
  pasteControl?: TerminalPasteBarControl;
}) {
  if (!hasTerminalAgentAccess(terminal)) return null;
  return (
    <TerminalAgentAccessControl
      conversationId={conversationId}
      terminal={terminal}
      compact={compact}
      leading={leading}
      portalTarget={portalTarget}
      pasteControl={pasteControl}
    />
  );
}

function TerminalAgentAccessControl({
  conversationId,
  terminal,
  compact,
  leading,
  portalTarget,
  pasteControl,
}: {
  conversationId: string;
  terminal: TerminalInfo;
  compact: boolean;
  leading?: ReactNode;
  portalTarget?: HTMLElement | null;
  pasteControl?: TerminalPasteBarControl;
}) {
  const context = useSessionTerminalAccess(conversationId, terminal.hostId);
  const update = useTerminalAgentAccess(conversationId);
  const [confirmation, setConfirmation] = useState<{ instanceId: string; hostId: string } | null>(
    null,
  );
  if (terminal.agentTier !== undefined) {
    const currentTier = terminal.agentTier;
    const disabled =
      !context.canManageAgentAccess ||
      !terminal.running ||
      !terminal.instanceId ||
      update.isPending;
    const selectTier = (tier: AgentTier) => {
      if (disabled || tier === currentTier || !terminal.instanceId) return;
      update.mutate({
        terminalId: terminal.id,
        instanceId: terminal.instanceId,
        tier,
        hostId: terminal.hostId,
        hostTerminalId: terminal.hostTerminalId,
      });
    };
    const segmented = (
      <Segmented
        label="Agent access"
        compact={compact}
        value={currentTier}
        options={(["off", "read", "read_write"] as const).map((value) => ({
          value,
          label: TIER_LABELS[value],
        }))}
        disabled={disabled}
        onChange={selectTier}
      />
    );
    const hasNotices =
      (terminal.elevated && currentTier === "read_write") ||
      !context.canManageAgentAccess ||
      update.isError;
    const notices = (
      <>
        {terminal.elevated && currentTier === "read_write" && (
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
      const accessChipMenu = (
        <DropdownMenu modal={false}>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              disabled={disabled}
              aria-label={`Agent access: ${TIER_LABELS[currentTier]}`}
              data-testid="phone-agent-access-trigger"
              className={cn(
                "relative inline-flex h-7 shrink-0 cursor-pointer items-center gap-1 rounded-md border border-border/75 bg-muted/45 px-1.5 text-[11px] font-medium text-foreground/90 transition-colors hover:bg-muted disabled:cursor-not-allowed disabled:opacity-60",
                "after:pointer-events-auto after:absolute after:-inset-y-[9px] after:inset-x-0 after:content-['']",
              )}
            >
              <BotIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              <span
                className={cn("size-1.5 shrink-0 rounded-full", TIER_DOT_CLASS[currentTier])}
                aria-hidden="true"
              />
              <span className="whitespace-nowrap">{TIER_SHORT_LABELS[currentTier]}</span>
              <ChevronDownIcon className="size-3 shrink-0 opacity-60" aria-hidden="true" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-44">
            {(["off", "read", "read_write"] as const).map((tier) => (
              <DropdownMenuItem
                key={tier}
                disabled={disabled}
                onSelect={() => selectTier(tier)}
                className="min-h-11 gap-2 px-2.5 text-ui"
              >
                <span
                  className={cn("size-2 shrink-0 rounded-full", TIER_DOT_CLASS[tier])}
                  aria-hidden="true"
                />
                <span className="flex-1">{TIER_LABELS[tier]}</span>
                {currentTier === tier && (
                  <CheckIcon className="size-4 shrink-0 text-foreground" aria-hidden="true" />
                )}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      );
      const compactRow = (
        <div
          data-testid="phone-shell-header"
          className={cn(
            "flex items-center gap-1 text-xs",
            portalTarget
              ? "min-w-0 flex-1"
              : "h-12 shrink-0 border-b border-border/80 bg-background px-1.5",
          )}
        >
          {leading}
          <div className="ml-auto flex shrink-0 items-center" title="Agent access">
            {accessChipMenu}
          </div>
        </div>
      );
      return (
        <>
          {portalTarget ? createPortal(compactRow, portalTarget) : compactRow}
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
          {pasteControl && <TerminalPasteAction control={pasteControl} />}
        </div>
        {notices}
        <TerminalPasteError control={pasteControl} />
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
    const compactRootRow = (
      <div
        data-testid="phone-shell-header"
        className={cn(
          "flex items-center gap-1 text-xs",
          portalTarget
            ? "min-w-0 flex-1"
            : "h-12 shrink-0 border-b border-border/80 bg-background px-1.5",
        )}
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
    );
    return (
      <>
        {portalTarget ? createPortal(compactRootRow, portalTarget) : compactRootRow}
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
      <div className="flex flex-wrap items-center gap-2">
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
        {pasteControl && <TerminalPasteAction control={pasteControl} />}
      </div>
      {rootNotices}
      <TerminalPasteError control={pasteControl} />
      {rootDialog}
    </div>
  );
}
