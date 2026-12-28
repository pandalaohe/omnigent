import { type KeyboardEvent, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { create } from "zustand";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { OWNS_COMMAND_ENTER_ATTRIBUTE } from "@/hooks/useApproveHotkey";
import { captureIdentityFence, getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { interfaceText } from "@/lib/interfaceText";
import { getDeclineGuidanceStatus, type DeclineGuidanceStatus } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import type { SubmitApprovalFn } from "./ApprovalCard";
import { MOBILE_APPROVAL_CHOICE_CLASS, MOBILE_APPROVAL_TARGET_CLASS } from "./mobileChoiceClasses";

const GUIDANCE_LIMIT = 500;

interface GuidanceAttempt {
  state: "submitting" | "submitted" | "ambiguous";
  identityIsCurrent: () => boolean;
}

// A settled card moves from the pending tray into the transcript. Only this
// local submission marker may follow it across that remount.
const useGuidanceAttempts = create<ReadonlyMap<string, GuidanceAttempt>>(() => new Map());
const mountedBindings = new Map<string, number>();

function setGuidanceAttempt(binding: string, attempt?: GuidanceAttempt) {
  useGuidanceAttempts.setState((current) => {
    if (current.get(binding) === attempt) return current;
    const next = new Map(current);
    if (attempt) next.set(binding, attempt);
    else next.delete(binding);
    return next;
  }, true);
}

export function useDeclineGuidanceAttempt(binding: string | null) {
  const attempt = useGuidanceAttempts((attempts) => {
    const current = binding ? attempts.get(binding) : undefined;
    return current?.identityIsCurrent() ? current : undefined;
  });

  useLayoutEffect(() => {
    if (!binding) return;
    mountedBindings.set(binding, (mountedBindings.get(binding) ?? 0) + 1);
    const unsubscribeIdentity = subscribeIdentity(() => {
      const current = useGuidanceAttempts.getState().get(binding);
      if (current && !current.identityIsCurrent()) setGuidanceAttempt(binding);
    });
    const onVisibilityChange = () => {
      if (document.hidden) setGuidanceAttempt(binding);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      unsubscribeIdentity();
      document.removeEventListener("visibilitychange", onVisibilityChange);
      const remaining = (mountedBindings.get(binding) ?? 1) - 1;
      if (remaining) {
        mountedBindings.set(binding, remaining);
      } else {
        mountedBindings.delete(binding);
        queueMicrotask(() => {
          if (!mountedBindings.has(binding)) setGuidanceAttempt(binding);
        });
      }
    };
  }, [binding]);

  async function submit(onSubmit: () => ReturnType<SubmitApprovalFn>) {
    if (!binding || !getCurrentUserId() || document.hidden) return onSubmit();
    const current = useGuidanceAttempts.getState().get(binding);
    if (current?.identityIsCurrent()) return false;
    const next: GuidanceAttempt = {
      state: "submitting",
      identityIsCurrent: captureIdentityFence(),
    };
    setGuidanceAttempt(binding, next);
    let result: boolean | void = undefined;
    let state: GuidanceAttempt["state"] = "ambiguous";
    try {
      result = await onSubmit();
      state = "submitted";
      return result;
    } finally {
      if (useGuidanceAttempts.getState().get(binding) === next) {
        setGuidanceAttempt(
          binding,
          result === false || !next.identityIsCurrent() ? undefined : { ...next, state },
        );
      }
    }
  }

  function isCurrent(expected: GuidanceAttempt) {
    return (
      binding !== null &&
      mountedBindings.has(binding) &&
      useGuidanceAttempts.getState().get(binding) === expected &&
      expected.identityIsCurrent()
    );
  }

  function clearAttempt(expected: GuidanceAttempt) {
    if (binding && isCurrent(expected)) setGuidanceAttempt(binding);
  }

  return { attempt, submit, isCurrent, clearAttempt };
}

const outcomeLabels = {
  checking: "declineGuidanceChecking",
  check_failed: "declineGuidanceCheckFailed",
  pending: "declineGuidanceStatusPending",
  acknowledged: "declineGuidanceStatusAcknowledged",
  uncertain: "declineGuidanceStatusUncertain",
  undelivered: "declineGuidanceStatusUndelivered",
  continued: "declineGuidanceStatusContinued",
  blocked: "declineGuidanceStatusBlocked",
  unavailable: "declineGuidanceStatusUnavailable",
} as const;

export interface DeclineGuidanceReadback {
  state: "submitting" | "ambiguous" | "submitted";
  keepEditor: boolean;
  isCurrent: () => boolean;
  /** Called only after a fresh read confirms this request can still be answered. */
  restorePending?: () => boolean;
}

export function DeclineGuidanceOutcome({
  sessionId,
  elicitationId,
  fingerprint,
  isCurrent,
  restorePending,
  awaitingConfirmation = Boolean(restorePending),
}: {
  sessionId: string;
  elicitationId: string;
  fingerprint: string;
  isCurrent: () => boolean;
  restorePending?: (signal: AbortSignal) => Promise<boolean>;
  awaitingConfirmation?: boolean;
}) {
  const [status, setStatus] = useState<keyof typeof outcomeLabels | null>(null);
  const request = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => request.current?.abort(), []);

  async function check() {
    if (request.current || !isCurrent()) return;
    const controller = new AbortController();
    request.current = controller;
    setStatus("checking");
    let outcome: DeclineGuidanceStatus | "check_failed";
    try {
      const checked = await getDeclineGuidanceStatus(
        sessionId,
        elicitationId,
        fingerprint,
        controller.signal,
      );
      if (
        checked === "unavailable" &&
        restorePending &&
        !controller.signal.aborted &&
        isCurrent() &&
        (await restorePending(controller.signal))
      ) {
        return;
      }
      outcome = checked ?? "unavailable";
    } catch {
      outcome = "check_failed";
    } finally {
      request.current = null;
    }
    if (!controller.signal.aborted && isCurrent()) setStatus(outcome);
  }

  return (
    <div
      className="flex min-w-0 basis-full flex-wrap items-center gap-2"
      data-escape-owner={status === "checking" ? "" : undefined}
    >
      {status !== "unavailable" && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className={cn(
            "h-auto min-h-8 max-w-full whitespace-normal",
            MOBILE_APPROVAL_TARGET_CLASS,
          )}
          disabled={status === "checking"}
          {...{ [OWNS_COMMAND_ENTER_ATTRIBUTE]: "" }}
          onClick={() => void check()}
        >
          {interfaceText("declineGuidanceCheckStatus")}
        </Button>
      )}
      <span role="status" className="min-w-0 text-xs text-muted-foreground">
        {status
          ? interfaceText(outcomeLabels[status])
          : awaitingConfirmation
            ? interfaceText("declineGuidanceUnconfirmed")
            : null}
      </span>
    </div>
  );
}

function hasUnsafeCharacter(text: string): boolean {
  return Array.from(text).some((character) => {
    const code = character.codePointAt(0)!;
    return (
      (code < 32 && code !== 9 && code !== 10) ||
      (code >= 0x7f && code <= 0x9f) ||
      (code >= 0x202a && code <= 0x202e) ||
      (code >= 0x2066 && code <= 0x2069) ||
      (code >= 0xd800 && code <= 0xdfff)
    );
  });
}

export function DeclineGuidance({
  target,
  structured = false,
  onDecline,
}: {
  target: { id: string; label?: string };
  structured?: boolean;
  onDecline: (guidance: {
    reason: string;
    nextStep: string;
    preview: string;
  }) => ReturnType<SubmitApprovalFn>;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [nextStep, setNextStep] = useState("");
  const [status, setStatus] = useState<"editing" | "submitting" | "failed" | "unconfirmed">(
    "editing",
  );
  const editorId = useId();
  const reasonField = useRef<HTMLTextAreaElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (open) reasonField.current?.focus();
  }, [open]);

  const normalizedReason = reason.replace(/\r\n?/g, "\n").trim();
  const normalizedNextStep = nextStep.replace(/\r\n?/g, "\n").trim();
  const bothFilled = normalizedReason.length > 0 && normalizedNextStep.length > 0;
  const reasonPrefix = structured ? "Reason:" : interfaceText("declineGuidanceReasonPrefix");
  const nextStepPrefix = structured ? "Next step:" : interfaceText("declineGuidanceNextStepPrefix");
  const preview = [
    [normalizedReason, reasonPrefix],
    [normalizedNextStep, nextStepPrefix],
  ]
    .flatMap(([text, label]) => (text ? [label + " " + text] : []))
    .join("\n");
  const length = Array.from(preview).length;
  const unsafe = hasUnsafeCharacter(normalizedReason) || hasUnsafeCharacter(normalizedNextStep);
  const locked = status === "submitting" || status === "unconfirmed";
  const canSubmit = !locked && !unsafe && bothFilled && length > 0 && length <= GUIDANCE_LIMIT;

  function close() {
    setOpen(false);
    toggle.current?.focus();
  }

  function closeOnEscape(event: KeyboardEvent) {
    if (!open || event.key !== "Escape") return;
    event.stopPropagation();
    if (event.nativeEvent.isComposing) return;
    event.preventDefault();
    close();
  }

  async function decline() {
    if (!canSubmit) return;
    setStatus("submitting");
    try {
      const result = await onDecline({
        reason: normalizedReason,
        nextStep: normalizedNextStep,
        preview,
      });
      setStatus(result === false ? "failed" : "unconfirmed");
    } catch {
      setStatus("unconfirmed");
    }
  }

  const targetLabel = target.label ? target.label + " (" + target.id + ")" : target.id;
  return (
    <>
      <Button
        ref={toggle}
        type="button"
        size="sm"
        variant="outline"
        className={MOBILE_APPROVAL_CHOICE_CLASS}
        aria-expanded={open}
        aria-controls={open ? editorId : undefined}
        {...(open ? { [OWNS_COMMAND_ENTER_ATTRIBUTE]: "" } : {})}
        componentId="approval.reject_with_guidance"
        onKeyDown={closeOnEscape}
        onClick={() => (open ? close() : setOpen(true))}
      >
        {interfaceText("declineGuidanceAction")}
      </Button>
      {open && (
        <section
          id={editorId}
          className="grid min-w-0 basis-full gap-2 rounded-md border border-border p-2.5 pb-[max(0.625rem,env(safe-area-inset-bottom))]"
          aria-label={interfaceText("declineGuidanceTarget", { target: targetLabel })}
          data-escape-owner=""
          {...{ [OWNS_COMMAND_ENTER_ATTRIBUTE]: "" }}
          onKeyDownCapture={closeOnEscape}
        >
          <p className="text-sm [overflow-wrap:anywhere]">
            {interfaceText("declineGuidanceTarget", { target: targetLabel })}
          </p>
          <label className="grid gap-1 text-sm">
            {interfaceText("declineGuidanceReason")}
            <Textarea
              ref={reasonField}
              rows={2}
              value={reason}
              readOnly={locked}
              aria-required="true"
              onChange={(event) => setReason(event.target.value)}
              className="max-h-32 min-h-11"
              aria-describedby={editorId + "-count"}
            />
          </label>
          <label className="grid gap-1 text-sm">
            {interfaceText("declineGuidanceNextStep")}
            <Textarea
              rows={2}
              value={nextStep}
              readOnly={locked}
              aria-required="true"
              onChange={(event) => setNextStep(event.target.value)}
              className="max-h-32 min-h-11"
              aria-describedby={editorId + "-count"}
            />
          </label>
          <div className="min-w-0 space-y-1 text-xs">
            <div className="flex flex-wrap justify-between gap-1 text-muted-foreground">
              <span>{interfaceText("declineGuidancePreview")}</span>
              <span
                id={editorId + "-count"}
                className={cn(length > GUIDANCE_LIMIT && "text-destructive")}
              >
                {interfaceText("declineGuidanceCount", { count: length, max: GUIDANCE_LIMIT })}
              </span>
            </div>
            {!unsafe && preview && (
              <pre className="max-h-32 overflow-auto rounded bg-muted p-2 font-sans whitespace-pre-wrap [overflow-wrap:anywhere]">
                {preview}
              </pre>
            )}
          </div>
          {(normalizedReason.length > 0 || normalizedNextStep.length > 0) && !bothFilled && (
            <p role="status" className="text-xs text-muted-foreground">
              {interfaceText("declineGuidanceBothRequired")}
            </p>
          )}
          {unsafe && <p role="alert">{interfaceText("declineGuidanceUnsafe")}</p>}
          {status === "failed" && <p role="alert">{interfaceText("declineGuidanceFailed")}</p>}
          {status === "unconfirmed" && (
            <p role="status">{interfaceText("declineGuidanceUnconfirmed")}</p>
          )}
          <div className="flex flex-wrap gap-2 mobile-app:gap-1">
            <Button
              type="button"
              size="sm"
              className={cn("min-h-11 whitespace-normal", MOBILE_APPROVAL_TARGET_CLASS)}
              disabled={!canSubmit}
              onClick={() => void decline()}
              componentId="approval.confirm_reject_with_guidance"
            >
              {interfaceText(
                status === "submitting" ? "declineGuidanceSubmitting" : "declineGuidanceConfirm",
              )}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className={cn("min-h-11", MOBILE_APPROVAL_TARGET_CLASS)}
              onClick={close}
            >
              {interfaceText("declineGuidanceClose")}
            </Button>
          </div>
        </section>
      )}
    </>
  );
}
