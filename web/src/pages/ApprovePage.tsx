/**
 * Standalone approval page for URL-mode elicitations.
 *
 * Reached via `/approve/:sessionId/:elicitationId` — the URL the
 * REPL displays when a policy returns ASK in URL mode. Fetches the
 * elicitation state from
 * `GET /v1/sessions/{sid}/elicitations/{eid}` and renders
 * approve/reject controls using the same design system as the
 * inline `ApprovalCard`.
 *
 * Main states:
 * - **Loading** — fetching the elicitation.
 * - **Pending** — approve/reject buttons shown.
 * - **Recovering** — native delivery is unconfirmed; keep checking for the request.
 * - **Resolved** — the elicitation was already resolved, timed out,
 *   or the id is unknown.
 */

import { ApprovalCard, CommandReviewBlock } from "@/components/blocks/ApprovalCard";
import { CollapsibleCardBody } from "@/components/blocks/CollapsibleCardBody";
import { parseApprovalCommandReview } from "@/lib/approvalCommand";
import { interfaceText } from "@/lib/interfaceText";
import type { QuestionSubmission } from "@/components/blocks/AskUserQuestionForm";
import {
  parseNativePermissionDelivery,
  type NativePermissionDelivery,
} from "@/lib/nativePermissionDelivery";
import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "@/lib/routing";
import { CheckIcon, MessageCircleQuestionMark, XIcon } from "lucide-react";
import { ElicitationMessage } from "@/components/blocks/ElicitationMessage";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { authenticatedFetch } from "@/lib/identity";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSingleUserWithoutBrowserApproval } from "@/lib/capabilities";
import {
  isHostRestartPolicyName,
  isTerminalAccessPolicyName,
  parseTerminalAccess,
} from "@/lib/terminalAccess";
import { formatPreview } from "@/lib/previewFormat";
import { parseApprovalAdvice, parseApprovalClassStamp, parseApprovalExpiryStamp } from "@/lib/sse";
import { fileEditRequestFromWire } from "@/lib/toolEditDiff";
import { captureQuestionDraftAck } from "@/lib/askUserQuestionDrafts";

interface ElicitationData {
  status: "pending" | "resolved";
  resolution?: "unanswered" | "confirmed";
  message?: string;
  phase?: string;
  policy_name?: string;
  content_preview?: string;
  tool_name?: string;
  cwd?: string;
  command?: string;
  full_command?: string;
  command_incomplete?: boolean;
  tool_input?: unknown;
  interaction_id?: string;
  async_kind?: "question" | "approval";
  ask_user_question?: Record<string, unknown>;
  context?: string;
  native_delivery?: NativePermissionDelivery;
  approval_request_fingerprint?: string;
  permission_directories?: string[];
  file_edit?: unknown;
  approval_class?: unknown;
  approval_advice?: unknown;
  approval_expiry?: unknown;
  created_at?: number;
  approval_blind?: boolean;
}

type PageState =
  | { kind: "loading" }
  | { kind: "pending"; data: ElicitationData }
  | { kind: "resolved" }
  | { kind: "recovering" }
  | { kind: "submitted"; action: "accept" | "decline" | "cancel" }
  | { kind: "error"; message: string };

export function ApprovePage() {
  const serverInfo = useServerInfo();
  const { sessionId, elicitationId } = useParams<{
    sessionId: string;
    elicitationId: string;
  }>();
  const [state, setState] = useState<PageState>({ kind: "loading" });
  const submission = useRef<{ revision: number; pending: boolean; attempt?: string }>({
    revision: 0,
    pending: false,
  });

  useEffect(() => {
    if (!sessionId || !elicitationId) {
      setState({ kind: "error", message: "Missing session or elicitation ID" });
      return;
    }
    let cancelled = false;
    let polling = false;
    let nativeDeliverySeen = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      const revision = submission.current.revision;
      try {
        const res = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(sessionId)}/elicitations/${encodeURIComponent(elicitationId)}`,
        );
        if (cancelled) return;
        if (!res.ok) {
          if (polling || revision !== submission.current.revision) return;
          setState({ kind: "error", message: `Server error: ${res.status}` });
          return;
        }
        const data: ElicitationData = await res.json();
        if (cancelled) return;
        data.native_delivery = parseNativePermissionDelivery(data.native_delivery);
        nativeDeliverySeen ||= Boolean(data.native_delivery) || data.resolution === "unanswered";
        const parsedAdvice = parseApprovalAdvice(data.approval_advice);
        const parsedExpiry = parseApprovalExpiryStamp(data.approval_expiry);
        const adviceWaiting =
          data.status === "pending" &&
          data.approval_blind !== true &&
          (parsedAdvice?.status === "loading" || parsedAdvice?.status === "awaiting_self") &&
          !(
            typeof parsedExpiry?.expiresAt === "number" &&
            Number.isFinite(parsedExpiry.expiresAt) &&
            Date.now() >= parsedExpiry.expiresAt * 1000
          );
        const nativePolling = nativeDeliverySeen && data.resolution !== "confirmed";
        polling =
          nativePolling ||
          adviceWaiting ||
          (data.status !== "resolved" && revision !== submission.current.revision);
        if (data.status === "resolved") {
          submission.current = { revision: submission.current.revision + 1, pending: false };
          setState({ kind: nativePolling ? "recovering" : "resolved" });
        } else if (revision === submission.current.revision) {
          // A new server attempt supersedes the POST still waiting on its response.
          if (
            data.native_delivery &&
            submission.current.attempt &&
            data.native_delivery.attempt !== submission.current.attempt
          ) {
            submission.current = { revision: revision + 1, pending: false };
          }
          if (!submission.current.pending) setState({ kind: "pending", data });
        }
      } catch (err) {
        if (!cancelled && !polling && revision === submission.current.revision) {
          setState({ kind: "error", message: `Failed to load: ${String(err)}` });
        }
      } finally {
        if (!cancelled && polling) timer = setTimeout(() => void load(), 1000);
      }
    };
    void load();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [sessionId, elicitationId]);

  const submit = useCallback(
    async (
      action: "accept" | "decline" | "cancel",
      content?: Record<string, unknown>,
      meta?: Record<string, unknown>,
      question?: QuestionSubmission,
    ) => {
      if (!sessionId || !elicitationId || state.kind !== "pending" || submission.current.pending) {
        return;
      }
      const fingerprint = state.data.approval_request_fingerprint;
      const interactionId = state.data.interaction_id ?? elicitationId;
      const acknowledgeDraft =
        question?.acknowledgeDraft ?? captureQuestionDraftAck(interactionId, question?.revision);
      const requestContent = fingerprint
        ? { ...content, request_fingerprint: fingerprint }
        : content;
      const submitted = {
        revision: submission.current.revision + 1,
        pending: true,
        attempt: state.data.native_delivery?.attempt,
      };
      submission.current = submitted;
      if (state.data.native_delivery) {
        setState({
          kind: "pending",
          data: {
            ...state.data,
            native_delivery: { ...state.data.native_delivery, state: "sending", action },
          },
        });
      } else {
        setState({ kind: "submitted", action });
      }
      try {
        const res = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(sessionId)}/elicitations/${encodeURIComponent(elicitationId)}/resolve`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              action,
              ...(requestContent ? { content: requestContent } : {}),
              ...(meta ? { _meta: meta } : {}),
              ...(question ? { revision: question.revision } : {}),
            }),
          },
        );
        if (!res.ok && submission.current === submitted) {
          setState({ kind: "error", message: `Resolve failed: ${res.status}` });
          return false;
        }
        if (res.ok && question) {
          const ack = (await res.json()) as { interaction_id?: string; revision?: number };
          await acknowledgeDraft({ interactionId: ack.interaction_id, revision: ack.revision });
        }
        return res.ok;
      } catch (err) {
        if (submission.current === submitted) {
          setState({ kind: "error", message: `Network error: ${String(err)}` });
        }
        return false;
      } finally {
        submitted.pending = false;
      }
    },
    [sessionId, elicitationId, state],
  );

  const fileEdit = state.kind === "pending" ? fileEditRequestFromWire(state.data.file_edit) : null;
  const approvalClass =
    state.kind === "pending" ? parseApprovalClassStamp(state.data.approval_class) : undefined;
  const approvalAdvice =
    state.kind === "pending" ? parseApprovalAdvice(state.data.approval_advice) : undefined;
  const approvalExpiry =
    state.kind === "pending" ? parseApprovalExpiryStamp(state.data.approval_expiry) : undefined;
  const approvalBlind = state.kind === "pending" ? state.data.approval_blind === true : false;
  const commandReview =
    state.kind === "pending" && !approvalBlind && state.data.async_kind !== "question"
      ? parseApprovalCommandReview({
          phase: state.data.phase,
          toolName: state.data.tool_name,
          command: state.data.command,
          fullCommand: state.data.full_command,
          commandIncomplete: state.data.command_incomplete === true,
          toolInput: state.data.tool_input,
          contentPreview: state.data.content_preview ?? "",
          fileEdit,
          terminalAccess: parseTerminalAccess(state.data),
        })
      : null;
  const usesApprovalCard =
    state.kind === "pending" &&
    (Boolean(state.data.native_delivery) ||
      Boolean(state.data.ask_user_question) ||
      Boolean(state.data.permission_directories?.length) ||
      Boolean(approvalClass) ||
      Boolean(approvalAdvice) ||
      Boolean(approvalExpiry) ||
      approvalBlind ||
      isTerminalAccessPolicyName(state.data.policy_name ?? "") ||
      (isSingleUserWithoutBrowserApproval(serverInfo) &&
        isHostRestartPolicyName(state.data.policy_name ?? "")) ||
      Boolean(parseTerminalAccess(state.data)) ||
      fileEdit !== null);

  return (
    <div className="mx-auto flex min-h-screen max-w-xl items-center justify-center p-6">
      {state.kind === "loading" && (
        <Alert className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Loading elicitation…</AlertTitle>
        </Alert>
      )}

      {state.kind === "recovering" && (
        <Alert className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Delivery unconfirmed</AlertTitle>
          <AlertDescription className="text-sm">
            The approval request is temporarily unavailable. Checking for recovery…
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "resolved" && (
        <Alert className="flex flex-col gap-2 border-muted py-4 px-5">
          <AlertTitle className="text-ui">Elicitation resolved</AlertTitle>
          <AlertDescription className="text-sm">
            This approval request is no longer pending. It may have been resolved, timed out, or
            cancelled.
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "error" && (
        <Alert variant="destructive" className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Error</AlertTitle>
          <AlertDescription className="text-sm">{state.message}</AlertDescription>
        </Alert>
      )}

      {state.kind === "submitted" && (
        <Alert className="flex flex-col gap-1 border-muted py-4 px-5">
          <AlertTitle className="flex items-center gap-2 text-ui">
            {state.action === "accept" ? (
              <>
                <CheckIcon className="size-4 text-success" />
                Approved
              </>
            ) : (
              <>
                <XIcon className="size-4 text-destructive" />
                Rejected
              </>
            )}
          </AlertTitle>
          <AlertDescription className="text-sm">You can close this page.</AlertDescription>
        </Alert>
      )}

      {state.kind === "pending" && usesApprovalCard && (
        <ApprovalCard
          elicitationId={elicitationId!}
          interactionId={state.data.interaction_id}
          approvalClass={approvalClass}
          approvalAdvice={approvalAdvice}
          approvalExpiry={approvalExpiry}
          createdAtS={state.data.created_at}
          approvalBlind={approvalBlind}
          message={state.data.message ?? ""}
          phase={state.data.phase ?? ""}
          policyName={state.data.policy_name ?? ""}
          contentPreview={state.data.content_preview ?? ""}
          toolName={state.data.tool_name}
          cwd={state.data.cwd}
          commandReview={commandReview}
          askUserQuestion={state.data.ask_user_question}
          asyncKind={state.data.async_kind}
          context={state.data.context}
          requestedSchema={{}}
          status="pending"
          response={null}
          nativeDelivery={state.data.native_delivery}
          permissionDirectories={state.data.permission_directories}
          fileEdit={fileEdit}
          terminalAccess={state.kind === "pending" ? parseTerminalAccess(state.data) : undefined}
          cardSessionId={sessionId}
          onSubmit={(_id, action, content, meta, question) =>
            submit(action, content, meta, question)
          }
          keyboardActive
        />
      )}
      {state.kind === "pending" && !usesApprovalCard && (
        <Alert className="flex flex-col gap-3 py-4 px-5">
          <AlertTitle className="flex items-center gap-2 text-ui">
            <MessageCircleQuestionMark className="size-4 text-yellow-600 dark:text-yellow-400" />
            Approval required
            {state.data.policy_name && (
              <span className="text-muted-foreground text-sm">· {state.data.policy_name}</span>
            )}
            {state.data.phase && (
              <span className="text-muted-foreground text-sm">({state.data.phase})</span>
            )}
          </AlertTitle>
          <AlertDescription className="flex flex-col gap-2">
            {((state.data.message ?? "").trim().length > 0 ||
              commandReview !== null ||
              Boolean(state.data.cwd) ||
              Boolean(state.data.content_preview)) && (
              <CollapsibleCardBody
                data-testid="approval-card-body"
                size="tall"
                dialogTitle={interfaceText("cardBodyApprovalTitle")}
                copyText={[
                  state.data.message ?? "",
                  commandReview !== null
                    ? commandReview.command
                    : state.data.content_preview
                      ? formatPreview(state.data.content_preview)
                      : "",
                  commandReview !== null && state.data.cwd ? `cwd: ${state.data.cwd}` : "",
                ]
                  .filter((part) => part.trim().length > 0)
                  .join("\n\n")}
              >
                <div className="flex flex-col gap-2">
                  {(state.data.message ?? "").trim().length > 0 && (
                    <ElicitationMessage
                      message={state.data.message ?? ""}
                      className="whitespace-pre-line"
                    />
                  )}
                  {commandReview !== null ? (
                    <>
                      <CommandReviewBlock
                        resetKey={`${elicitationId}:${commandReview.status}:${commandReview.command}`}
                        review={commandReview}
                      />
                      {state.data.cwd && (
                        <span
                          className="min-w-0 text-sm wrap-anywhere"
                          data-testid="approval-card-cwd"
                        >
                          <span className="text-muted-foreground">cwd: </span>
                          <code className="rounded bg-muted px-1 py-0.5 font-mono break-all wrap-anywhere">
                            {state.data.cwd}
                          </code>
                        </span>
                      )}
                    </>
                  ) : (
                    state.data.content_preview && (
                      <pre className="max-h-64 max-w-full min-w-0 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words wrap-anywhere">
                        {formatPreview(state.data.content_preview)}
                      </pre>
                    )
                  )}
                </div>
              </CollapsibleCardBody>
            )}
            <div className="flex flex-wrap gap-2 pt-1">
              <Button size="sm" onClick={() => void submit("accept")} componentId="approve.approve">
                <CheckIcon className="mr-1 size-3.5" />
                Approve
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void submit("decline")}
                componentId="approve.reject"
              >
                <XIcon className="mr-1 size-3.5" />
                Reject
              </Button>
            </div>
          </AlertDescription>
        </Alert>
      )}
    </div>
  );
}
