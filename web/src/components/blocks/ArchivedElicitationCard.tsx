import { CheckIcon, ClockIcon, InfoIcon, XIcon } from "lucide-react";
import type { ReactNode } from "react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { askUserQuestionPayloadOf, exitPlanModePlan } from "@/lib/askUserQuestion";
import { splitSentSessionMentions } from "@/lib/composerMentions";
import { interfaceText } from "@/lib/interfaceText";
import { isNativePolicyName, nativeCodingAgentForPolicyName } from "@/lib/nativeCodingAgents";
import { isTerminalAccessPolicyName } from "@/lib/terminalAccess";
import { cn } from "@/lib/utils";
import { AnsweredQuestionCard } from "./AnsweredQuestionCard";
import { SessionMentionPill } from "./ChatMarkdown";
import { CollapsibleCardBody } from "./CollapsibleCardBody";
import { ElicitationMessage } from "./ElicitationMessage";
import type { ElicitationRenderItem } from "./elicitationRendererContext";

function submittedAnswerNodes(answer: unknown): ReactNode {
  const answers = Array.isArray(answer) ? answer : [answer];
  const nodes: ReactNode[] = [];
  for (const part of answers) {
    if (nodes.length > 0) nodes.push(", ");
    for (const piece of splitSentSessionMentions(String(part))) {
      nodes.push(
        typeof piece === "string" ? (
          piece
        ) : (
          <SessionMentionPill key={nodes.length} id={piece.id} isSubagent={piece.isSubagent}>
            {`@${piece.title}`}
          </SessionMentionPill>
        ),
      );
    }
  }
  return nodes;
}

/** Read-only responded elicitation card used outside live chat transcripts. */
export function ArchivedElicitationCard({ item }: { item: ElicitationRenderItem }) {
  const { response } = item;
  if (item.status !== "responded" || !response) return null;
  if (response.reason === "timed_out" && !item.targetSessionId) return null;

  const accepted = response.action === "accept";
  const askPayload = askUserQuestionPayloadOf({
    askUserQuestion: item.askUserQuestion,
    contentPreview: item.contentPreview,
  });
  if (
    item.asyncKind === "question" &&
    accepted &&
    askPayload?.questions.length &&
    !item.approvalBlind &&
    item.approvalClass?.code !== "C4" &&
    !response.answeredBy &&
    !item.targetSessionId
  ) {
    return (
      <AnsweredQuestionCard
        payload={askPayload}
        fromReceipt={typeof response["_meta"]?.detachedReceiptId === "string"}
        context={item.context ?? askPayload.context}
        answers={response.content}
      />
    );
  }

  const secretQuestions = new Set(
    Array.isArray(item.askUserQuestion?.questions)
      ? item.askUserQuestion.questions.flatMap((entry: unknown) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const question = entry as Record<string, unknown>;
          return question.isSecret === true && typeof question.question === "string"
            ? [question.question]
            : [];
        })
      : [],
  );
  const isAskUserQuestion = askPayload !== null;
  const isExitPlanMode = exitPlanModePlan(item.exitPlanMode) !== null;
  const isTerminalAccess =
    Boolean(item.terminalAccess) || isTerminalAccessPolicyName(item.policyName);
  const policyLabel = isTerminalAccess
    ? ""
    : isNativePolicyName(item.policyName)
      ? (nativeCodingAgentForPolicyName(item.policyName)?.displayName ?? "")
      : item.policyName;
  const autoResolved = response.action === "auto_resolved";
  const promptExpired =
    autoResolved && (response.reason === "unanswered" || response.reason === "timed_out");
  const submittedAnswers =
    accepted && isAskUserQuestion && response.content && Object.keys(response.content).length > 0
      ? response.content
      : null;
  const selectedAnswer =
    accepted &&
    !isAskUserQuestion &&
    response.content &&
    typeof response.content.answer === "string"
      ? response.content.answer
      : null;
  const showAnswerFallback =
    response["_meta"]?.answerFallback === true && submittedAnswers !== null;
  const planRejectionFeedback =
    isExitPlanMode &&
    response.action === "decline" &&
    typeof response.content?.feedback === "string" &&
    response.content.feedback
      ? response.content.feedback
      : null;

  let icon: ReactNode = <XIcon className="size-4 text-destructive" aria-hidden="true" />;
  let label = isExitPlanMode ? "Plan rejected" : "Rejected";
  if (response.reason === "carried") {
    icon = <InfoIcon className="size-4 text-muted-foreground" aria-hidden="true" />;
    label = interfaceText("questionCarried");
  } else if (promptExpired) {
    icon = <ClockIcon className="size-4 text-muted-foreground" aria-hidden="true" />;
    label = "Prompt expired";
  } else if (autoResolved) {
    icon = <InfoIcon className="size-4 text-muted-foreground" aria-hidden="true" />;
    label = item.nativeDelivery ? "Resolved in Kiro" : "Resolved elsewhere";
  } else if (response.action === "cancel") {
    icon = <InfoIcon className="size-4 text-muted-foreground" aria-hidden="true" />;
    label = response["_meta"]?.interrupt === true ? "Interrupted" : "Cancelled";
  } else if (submittedAnswers !== null) {
    icon = <CheckIcon className="size-4 text-success" aria-hidden="true" />;
    label = "Submitted";
  } else if (selectedAnswer !== null) {
    icon = <CheckIcon className="size-4 text-success" aria-hidden="true" />;
    label = "Selected";
  } else if (accepted) {
    icon = <CheckIcon className="size-4 text-success" aria-hidden="true" />;
    label = isExitPlanMode ? "Plan approved" : "Approved";
  }

  const answerer = response.answeredBy;
  if (answerer) {
    label = interfaceText(
      accepted
        ? "approvalAnsweredApprove"
        : response.action === "decline"
          ? "approvalAnsweredReject"
          : "approvalAnsweredResolve",
      { name: answerer.title || interfaceText("approvalParentSessionLower") },
    );
  }

  const showGatingMessage = !isAskUserQuestion && !isExitPlanMode && Boolean(item.message.trim());
  const approvalDialogTitle = interfaceText("cardBodyApprovalTitle");
  const hasBody =
    showGatingMessage || showAnswerFallback || planRejectionFeedback !== null || promptExpired;

  return (
    <Alert
      data-testid="approval-card"
      data-state="responded"
      className={cn("flex flex-col gap-1 border-muted")}
    >
      <AlertTitle className="flex min-w-0 flex-wrap items-center gap-2 gap-y-0.5 text-ui [&>svg]:shrink-0">
        {icon}
        <span className="min-w-0 wrap-anywhere">{label}</span>
        {policyLabel && (
          <span className="min-w-0 wrap-anywhere text-sm text-muted-foreground">
            · {policyLabel}
          </span>
        )}
      </AlertTitle>
      {answerer?.reason && (
        <CollapsibleCardBody
          size="compact"
          dialogTitle={interfaceText("cardBodyParentNoteTitle")}
          copyText={answerer.reason}
        >
          <p className="break-words whitespace-pre-wrap text-sm">{answerer.reason}</p>
        </CollapsibleCardBody>
      )}
      {hasBody && (
        <AlertDescription className="flex flex-col gap-1 text-sm">
          {showGatingMessage && (
            <CollapsibleCardBody
              size="compact"
              dialogTitle={approvalDialogTitle}
              copyText={item.message}
            >
              <ElicitationMessage message={item.message} className="whitespace-pre-line" />
            </CollapsibleCardBody>
          )}
          {showAnswerFallback && submittedAnswers && (
            <CollapsibleCardBody
              size="compact"
              dialogTitle={approvalDialogTitle}
              copyText={Object.entries(submittedAnswers)
                .map(([question, raw]) => {
                  const answerText = secretQuestions.has(question)
                    ? "[redacted]"
                    : Array.isArray(raw)
                      ? raw.map(String).join(", ")
                      : String(raw);
                  return `${question}\n${answerText}`;
                })
                .join("\n\n")}
            >
              <div className="space-y-2" data-testid="answered-card-fallback">
                {Object.entries(submittedAnswers).map(([question, raw]) => (
                  <div key={question} className="min-w-0">
                    <p className="break-words whitespace-pre-wrap text-muted-foreground">
                      {question}
                    </p>
                    <p className="break-words whitespace-pre-wrap text-foreground">
                      {secretQuestions.has(question) ? "[redacted]" : submittedAnswerNodes(raw)}
                    </p>
                  </div>
                ))}
              </div>
            </CollapsibleCardBody>
          )}
          {planRejectionFeedback !== null && (
            <CollapsibleCardBody
              size="compact"
              dialogTitle={interfaceText("cardBodyPlanTitle")}
              copyText={planRejectionFeedback}
            >
              <span className="italic" data-testid="plan-rejection-feedback">
                “{planRejectionFeedback}”
              </span>
            </CollapsibleCardBody>
          )}
          {promptExpired && (
            <span className="text-muted-foreground" data-testid="prompt-expired-hint">
              Nobody answered before the agent stopped waiting. Send a message to continue.
            </span>
          )}
        </AlertDescription>
      )}
    </Alert>
  );
}
