import { useEffect, useMemo, useRef, useState } from "react";
import { CircleDotIcon } from "lucide-react";
import { toast } from "sonner";
import {
  BrowserAnnotationsApiError,
  getAnnotationReceiver,
  setAnnotationReceiver,
  type AnnotationReceiver,
} from "@/lib/browserAnnotationsApi";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useViewerId } from "@/hooks/useViewerId";
import { getCurrentUserId } from "@/lib/identity";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { interfaceText } from "@/lib/interfaceText";
import { AVAILABLE, unavailableBecause, usePaletteCommands } from "@/store/paletteCommands";

interface Props {
  sessionId: string;
  archived: boolean;
}

export interface AnnotationReceiverState {
  receiver: AnnotationReceiver | null;
  scopedReceiver: AnnotationReceiver | null;
  pressed: boolean;
  busy: boolean;
  loading: boolean;
  error: string | null;
  disabledReason: string | null;
  toggle: () => Promise<void>;
}

/**
 * Tracks whether `sessionId` is pinned as the web-annotation receiver.
 * Mounted above dropdown menus so listeners and in-flight toggles survive menu close.
 */
export function useAnnotationReceiver({
  sessionId,
  archived,
  enabled = true,
}: {
  sessionId: string | undefined;
  archived: boolean;
  enabled?: boolean;
}): AnnotationReceiverState {
  useViewerId();
  const activeSessionId = enabled && sessionId ? sessionId : null;
  const scope = activeSessionId
    ? JSON.stringify([
        activeSessionId,
        getOmnigentServerIdentity(),
        getOmnigentHostGeneration(),
        getCurrentUserId(),
      ])
    : "";
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const lifecycle = useRef(0);
  const loadSequence = useRef(0);
  const [receiver, setReceiver] = useState<AnnotationReceiver | null>(null);
  const [loadedScope, setLoadedScope] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!activeSessionId) {
      lifecycle.current += 1;
      setReceiver(null);
      setLoadedScope(null);
      setBusy(false);
      setError(null);
      return;
    }
    let active = true;
    const generation = ++lifecycle.current;
    const current = () =>
      active &&
      lifecycle.current === generation &&
      scopeRef.current === scope &&
      scope ===
        JSON.stringify([
          activeSessionId,
          getOmnigentServerIdentity(),
          getOmnigentHostGeneration(),
          getCurrentUserId(),
        ]);
    const load = async () => {
      if (!current() || getCurrentUserId() === null) return;
      const sequence = ++loadSequence.current;
      try {
        const state = await getAnnotationReceiver(activeSessionId);
        if (current() && sequence === loadSequence.current) {
          setReceiver(state);
          setLoadedScope(scope);
          setError(null);
        }
      } catch {
        if (current() && sequence === loadSequence.current) {
          setReceiver(null);
          setLoadedScope(null);
          setError(interfaceText("annotationCheckFailed"));
        }
      }
    };
    setReceiver(null);
    setLoadedScope(null);
    setBusy(false);
    setError(null);
    void load();
    const onFocus = () => void load();
    window.addEventListener("focus", onFocus);
    window.addEventListener("omnigent:annotation-receiver-changed", onFocus);
    return () => {
      active = false;
      lifecycle.current += 1;
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("omnigent:annotation-receiver-changed", onFocus);
    };
  }, [activeSessionId, scope]);

  const scopedReceiver = activeSessionId && loadedScope === scope ? receiver : null;
  const pressed = activeSessionId !== null && scopedReceiver?.session_id === activeSessionId;
  const loading =
    activeSessionId !== null && !error && (!scopedReceiver || getCurrentUserId() === null);
  const disabledReason = !activeSessionId
    ? interfaceText("annotationUnavailable")
    : archived
      ? interfaceText("annotationArchivedDisabled")
      : scopedReceiver?.target_editable === false
        ? interfaceText("annotationEditGrantRequired")
        : !scopedReceiver || getCurrentUserId() === null
          ? (error ?? interfaceText("annotationCheckingStatus"))
          : null;

  const toggle = async () => {
    if (!activeSessionId || !scopedReceiver || disabledReason || busy) return;
    const generation = lifecycle.current;
    const current = () =>
      lifecycle.current === generation &&
      scopeRef.current === scope &&
      scope ===
        JSON.stringify([
          activeSessionId,
          getOmnigentServerIdentity(),
          getOmnigentHostGeneration(),
          getCurrentUserId(),
        ]);
    if (!current()) return;
    loadSequence.current += 1;
    setBusy(true);
    setError(null);
    try {
      const updated = await setAnnotationReceiver(
        pressed ? null : activeSessionId,
        scopedReceiver.revision,
      );
      if (!current()) return;
      setReceiver(updated);
      setLoadedScope(scope);
      toast.success(
        updated.session_id === activeSessionId
          ? interfaceText("annotationReceivingLabel")
          : interfaceText("annotationStoppedToast"),
      );
      window.dispatchEvent(new Event("omnigent:annotation-receiver-changed"));
    } catch (cause) {
      if (!current()) return;
      const message =
        cause instanceof BrowserAnnotationsApiError && cause.status === 409
          ? interfaceText("annotationChangedElsewhere")
          : interfaceText("annotationChangeFailed");
      setError(message);
      toast.error(message);
      const sequence = ++loadSequence.current;
      try {
        const state = await getAnnotationReceiver(activeSessionId);
        if (current() && sequence === loadSequence.current) {
          setReceiver(state);
          setLoadedScope(scope);
        }
      } catch {
        if (current() && sequence === loadSequence.current) {
          setReceiver(null);
          setLoadedScope(null);
        }
      }
    } finally {
      if (current()) setBusy(false);
    }
  };

  return {
    receiver,
    scopedReceiver,
    pressed,
    busy,
    loading,
    error,
    disabledReason,
    toggle,
  };
}

/** Menu item displaying the live web-annotation receiving state without a floating checkmark. */
export function ReceiveAnnotationsMenuItem({
  state,
  className,
  testId = "header-receive-annotations",
}: {
  state: AnnotationReceiverState;
  className?: string;
  testId?: string;
}) {
  const stateLabel = state.busy
    ? interfaceText("annotationStateUpdating")
    : state.pressed
      ? interfaceText("annotationStateOn")
      : state.loading
        ? interfaceText("annotationStateChecking")
        : state.error && !state.scopedReceiver
          ? interfaceText("annotationStateError")
          : interfaceText("annotationStateOff");
  const stateClass = state.pressed
    ? "bg-primary/15 text-primary"
    : state.error && !state.scopedReceiver
      ? "bg-destructive/15 text-destructive"
      : "bg-muted text-muted-foreground";
  return (
    <SessionActionMenuItem
      data-testid={testId}
      disabledReason={
        state.busy ? interfaceText("annotationUpdatingStatus") : (state.disabledReason ?? undefined)
      }
      className={cn("gap-2", className)}
      onSelect={() => void state.toggle()}
    >
      <CircleDotIcon
        aria-hidden="true"
        className={cn("size-3.5 shrink-0", state.pressed && "text-primary!")}
      />
      <span className="min-w-0 flex-1 truncate">
        {state.pressed
          ? interfaceText("annotationReceivingLabel")
          : interfaceText("annotationReceiveLabel")}
      </span>
      <span
        data-testid="receive-annotations-state"
        data-receiving={state.pressed ? "true" : "false"}
        className={cn(
          "shrink-0 rounded-full px-1.5 py-0.5 text-[11px] font-medium leading-none",
          stateClass,
        )}
      >
        {stateLabel}
      </span>
    </SessionActionMenuItem>
  );
}

/** Registers the keyboard palette toggle for web annotations while a session header is mounted. */
export function useAnnotationReceiverPaletteCommand({
  sessionId,
  enabled,
  state,
}: {
  sessionId: string | undefined;
  enabled: boolean;
  state: AnnotationReceiverState;
}): void {
  const toggleRef = useRef(state.toggle);
  toggleRef.current = state.toggle;
  const availability = state.busy
    ? unavailableBecause(interfaceText("annotationUpdatingStatus"))
    : state.disabledReason
      ? unavailableBecause(state.disabledReason)
      : AVAILABLE;
  const signature = JSON.stringify([state.pressed, availability]);
  const commands = useMemo(
    () =>
      enabled && sessionId
        ? [
            {
              id: `annotation-receiver:${sessionId}:toggle`,
              label: state.pressed
                ? interfaceText("annotationStopReceivingLabel")
                : interfaceText("annotationReceiveLabel"),
              icon: CircleDotIcon,
              keywords: [
                "annotation",
                "annotations",
                "web",
                "browser",
                "receive",
                "网页标注",
                "标注",
              ],
              availability,
              run: () => void toggleRef.current(),
            },
          ]
        : [],
    // eslint-disable-next-line react-hooks/exhaustive-deps -- signature captures pressed and availability.
    [enabled, sessionId, signature],
  );
  usePaletteCommands(
    sessionId ? `annotation-receiver:${sessionId}` : "annotation-receiver:none",
    "Session",
    commands,
  );
}

export function ReceiveAnnotationsButton({ sessionId, archived }: Props) {
  const { pressed, busy, error, disabledReason, toggle } = useAnnotationReceiver({
    sessionId,
    archived,
  });

  return (
    <div className="flex min-w-0 items-center gap-1">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        aria-label={
          pressed
            ? interfaceText("annotationReceivingLabel")
            : interfaceText("annotationReceiveLabel")
        }
        aria-pressed={pressed}
        title={
          disabledReason ??
          (pressed
            ? interfaceText("annotationStopReceivingLabel")
            : interfaceText("annotationReceiveLabel"))
        }
        disabled={busy || disabledReason !== null}
        onClick={() => void toggle()}
        className={cn(
          "h-7 shrink-0 gap-1 rounded-md px-2 text-xs",
          pressed ? "text-primary" : "text-muted-foreground",
        )}
      >
        <CircleDotIcon className="size-3.5" />
        <span className="max-md:hidden">
          {pressed
            ? interfaceText("annotationReceivingLabel")
            : interfaceText("annotationReceiveLabel")}
        </span>
        <span className="md:hidden">
          {pressed
            ? interfaceText("annotationShortReceiving")
            : interfaceText("annotationShortReceive")}
        </span>
      </Button>
      {error && (
        <span role="alert" className="max-w-36 truncate text-xs text-destructive" title={error}>
          {error}
        </span>
      )}
    </div>
  );
}
