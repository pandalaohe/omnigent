import { useRef, useState } from "react";
import { toast } from "sonner";
import { useCodexPermissionReadback } from "@/hooks/useCodexPermissionReadback";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import {
  CODEX_NATIVE_RUNTIME_PERMISSION_OPTIONS,
  isCodexNativeRuntimeOptionDisabled,
} from "@/lib/codexApprovalMode";
import {
  nextPermissionModePress,
  permissionChip,
  permissionChipKind,
  type PermissionModeCycleMiss,
} from "@/lib/permissionModeCycle";
import { isOwnerLevel } from "@/lib/permissionsApi";
import type { Session } from "@/lib/types";
import { liveCodexPermissionSelectedValue, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

/**
 * A grid cell's permission chip and its Shift+Tab cycle, both on that cell's
 * session. As in the full-screen composer, only its owner can switch the mode,
 * not while the session is unreachable, and one switch runs at a time.
 */
export function useGridPermissionControl(
  session: Session | null | undefined,
  permissionLevel: number | null,
  unreachable: boolean,
  runnerOffline: boolean,
) {
  const sessionId = session?.id ?? null;
  const entry = useConversationEntryState(sessionId);
  const kind = session ? permissionChipKind(session) : null;
  const chip =
    kind === null
      ? null
      : permissionChip(kind, entry.claudePermissionMode, entry.codexApprovalMode);
  const owner = isOwnerLevel(permissionLevel);
  const usesCodexReadback = kind === "codex";
  const readback = useCodexPermissionReadback(
    session ?? null,
    sessionId,
    usesCodexReadback && (permissionLevel === null || permissionLevel >= 1),
    runnerOffline || unreachable,
  );
  const options = usesCodexReadback
    ? CODEX_NATIVE_RUNTIME_PERMISSION_OPTIONS
    : (chip?.options ?? []);
  const cycleOptions = usesCodexReadback
    ? options.filter((option) => !isCodexNativeRuntimeOptionDisabled(option.value))
    : options;
  const disabled = !owner || unreachable || (usesCodexReadback && (runnerOffline || !readback));
  const [busy, setBusy] = useState(false);
  // Refs gate a second press in the same tick, before the busy state re-renders.
  const busyRef = useRef(false);
  const missRef = useRef<PermissionModeCycleMiss | null>(null);

  // Read the live entry, not this render: a switch may have landed since.
  const liveMode = (): string => {
    if (sessionId === null) return "";
    if (usesCodexReadback) {
      return liveCodexPermissionSelectedValue(sessionId, session, runnerOffline || unreachable);
    }
    const state = conversationRegistry.peek(sessionId)?.getState();
    if (state === undefined) return "";
    return state.claudePermissionMode;
  };

  /** Switches the cell's session to *mode*; resolves whether it landed there. */
  const switchMode = async (mode: string, recordMiss = false): Promise<boolean> => {
    if (
      sessionId === null ||
      kind === null ||
      disabled ||
      busyRef.current ||
      (usesCodexReadback && isCodexNativeRuntimeOptionDisabled(mode))
    )
      return false;
    busyRef.current = true;
    setBusy(true);
    let landed = false;
    try {
      const store = useChatStore.getState();
      if (kind === "codex") await store.setCodexApprovalMode(mode, sessionId);
      else await store.setClaudePermissionMode(mode, sessionId);
      landed = liveMode() === mode;
      if (landed) missRef.current = null;
      return landed;
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Unable to change permissions");
      return false;
    } finally {
      if (recordMiss && !landed) {
        missRef.current = { sessionId, from: liveMode(), past: mode };
      }
      busyRef.current = false;
      setBusy(false);
    }
  };

  /** Shift+Tab: steps the cell's session to its next mode. Returns whether it took the key. */
  const cycle = (): boolean => {
    if (disabled || chip === null || sessionId === null) return false;
    // Hold the key while a switch is in flight so focus doesn't jump away.
    if (busyRef.current) return true;
    const selected = liveMode();
    if (!selected || !cycleOptions.some((option) => option.value === selected)) return false;
    const next = nextPermissionModePress(cycleOptions, selected, sessionId, missRef.current);
    if (next === null) return false;
    void switchMode(next, true);
    return true;
  };

  return {
    chip,
    harness: entry.sessionHarness,
    owner,
    usesCodexReadback,
    readback,
    options,
    disabled: disabled || busy,
    select: (mode: string) => void switchMode(mode),
    cycle,
  };
}

export type GridPermissionControl = ReturnType<typeof useGridPermissionControl>;
