// Inline approval / option-picker card rendered when the server
// emits an MCP-shape `response.elicitation_request`.
//
// Render modes (decided in order):
//
//   - **ExitPlanMode plan review** — when the elicitation carries a
//     structured `exitPlanMode` payload (the PermissionRequest
//     endpoint stamps the full tool_input when the gated tool is
//     Claude's built-in ExitPlanMode). Renders the plan markdown
//     plus approve / approve-in-auto-mode / reject-with-feedback
//     actions — see `ExitPlanModeReview`.
//
//   - **AskUserQuestion form** — when the elicitation carries a
//     structured `askUserQuestion` payload (the PermissionRequest
//     endpoint stamps this when the gated tool is Claude's built-in
//     AskUserQuestion). Renders a multi-question form with radio
//     inputs for single-select, checkboxes for multi-select. Submit
//     posts the gathered answers as `content.answers`.
//
//   - **Option buttons** — when `requestedSchema` is
//     `{properties: {answer: {enum: [...]}}}`. Currently no
//     producer emits this for built-in AskUserQuestion, but the
//     branch is kept for future MCP-elicitation flows that ride
//     the same card.
//
//   - **Binary approve/reject** — everything else (policy ASK,
//     PermissionRequest for non-AskUserQuestion tools).
//
// Submit posts through `chatStore.submitApproval`, which:
//   1. optimistically flips the block to "responded" (instant UI),
//   2. calls `approve(targetSessionId, elicitationId, {action, content?})`
//      on `POST /v1/sessions/{id}/elicitations/{eid}/resolve`,
//   3. rolls back to "pending" on network error, except a 409
//      `elicitation_timed_out`, which keeps it responded with
//      `reason: "timed_out"` so this card hides.

import type { NativePermissionDelivery } from "@/lib/nativePermissionDelivery";
import {
  Fragment,
  type ComponentProps,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
} from "react";
import { QueryClientContext, type QueryClient } from "@tanstack/react-query";
import { useViewerId } from "@/hooks/useViewerId";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled, isSingleUserWithoutBrowserApproval } from "@/lib/capabilities";
import { DiscussionAsk, schemaOptions } from "@/discussion/DiscussionAsk";
import { useNowSelector } from "@/hooks/useNow";
import { useTrueForAtMost } from "@/hooks/useTrueForAtMost";
import { interfaceText } from "@/lib/interfaceText";
import { uiLanguage } from "@/lib/uiLanguage";
import {
  isHostRestartPolicyName,
  isTerminalAccessPolicyName,
  type TerminalAccessRequest,
} from "@/lib/terminalAccess";
import {
  CheckIcon,
  ChevronRightIcon,
  ClipboardListIcon,
  ClockIcon,
  ExternalLinkIcon,
  InfoIcon,
  MessageCircleQuestionMark,
  ShieldAlertIcon,
  SquareIcon,
  TerminalIcon,
  TriangleAlertIcon,
  XIcon,
} from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import {
  APPROVE_KEYS,
  DECLINE_KEYS,
  useApprovalPromptOnScreen,
  useApprovesOnHotkey,
} from "@/hooks/useApproveHotkey";
import {
  findCachedDescendant,
  MAX_TREE_DEPTH,
  useDescendantSession,
} from "@/hooks/useChildSessions";
import { hostShortLabel, useHostAlias } from "@/hooks/useHostAliases";
import type { Host } from "@/hooks/useHosts";
import { useSession } from "@/hooks/useSession";
import {
  foldCommandText,
  isTruncatedJsonPreview,
  parseApprovalCommandReview,
  type ApprovalCommandReview,
} from "@/lib/approvalCommand";
import { BRAIN_HARNESS_LABELS } from "@/lib/agentLabels";
import {
  type AskUserQuestionPayload,
  askUserQuestionPayloadOf,
  exitPlanModePlan,
} from "@/lib/askUserQuestion";
import { askUserQuestionSignature } from "@/lib/askUserQuestionDrafts";
import { splitSentSessionMentions } from "@/lib/composerMentions";
import { isNativePolicyName, nativeCodingAgentForPolicyName } from "@/lib/nativeCodingAgents";
import { isEditorLevel } from "@/lib/permissionsApi";
import { formatPreview } from "@/lib/previewFormat";
import type { RenderItem } from "@/lib/renderItems";
import { Link, useLocation } from "@/lib/routing";
import { WORKFLOW_QUESTION_PHASE } from "@/lib/sessionJournal";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { sessionNavigationSearch } from "@/lib/sessionNavigation";
import { ApiError, getSessionSlim } from "@/lib/sessionsApi";
import { parseEvent } from "@/lib/sse";
import type {
  AgyPermission,
  ApprovalAdvice,
  ApprovalAnswerer,
  ApprovalClassStamp,
  ApprovalExpiryStamp,
  ApprovalTriage,
  CodexPersistMode,
  ElicitationSource,
  FileEditRequest,
  RememberScope,
  Session,
} from "@/lib/types";
import { type FileEditDiff, getFileEditDiff } from "@/lib/toolEditDiff";
import { cn } from "@/lib/utils";
import { childPrimaryLabel } from "@/shell/subagentLabel";
import { useChatStore } from "@/store/chatStore";
import {
  ConversationScopeContext,
  useScopedConversationId,
} from "@/components/chat/conversationScope";
import {
  AskUserQuestionForm,
  type AskUserQuestionAnswers,
  type QuestionSubmission,
} from "./AskUserQuestionForm";
import { AnsweredQuestionCard } from "./AnsweredQuestionCard";
import { CollapsibleCardBody } from "./CollapsibleCardBody";
import {
  DeclineGuidance,
  DeclineGuidanceOutcome,
  type DeclineGuidanceReadback,
  useDeclineGuidanceAttempt,
} from "./DeclineGuidance";
import { ElicitationMessage } from "./ElicitationMessage";
import {
  MOBILE_APPROVAL_CHOICE_CLASS,
  MOBILE_APPROVAL_TARGET_CLASS,
  MOBILE_CHOICE_CLASS,
  MOBILE_CHOICE_LIST_CLASS,
} from "./mobileChoiceClasses";
import {
  type ElicitationAnswers,
  ElicitationSchemaForm,
  schemaFields,
} from "./ElicitationSchemaForm";
import { ExitPlanModeReview } from "./ExitPlanModeReview";
import { FileEditDiffView } from "./FileEditBody";
import { ToolValueView } from "./ToolValueView";
import { SessionMentionPill } from "./ChatMarkdown";

const AUTO_RESOLVED_DETAIL =
  "This request was answered outside this view, for example in the " +
  "agent's own terminal, another tab, or the approve page.";

const QUESTION_TITLES = [
  ["agy_", "Antigravity needs your input"],
  ["codex_", "Codex needs input"],
  ["cursor_", "Cursor has questions"],
  ["pi_", "Pi needs your input"],
  ["devin_", "Devin needs your input"],
] as const;

// A workflow question comes from whichever harness runs the workflow; its
// message names the task waiting on it.
/**
 * A submitted answer's text. Session tags show as the composer's session pills; every other
 * character stays as typed. Multi-select answers are each split, then joined.
 */
function SubmittedAnswer({ answer }: { answer: unknown }): ReactNode {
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

function questionPromptTitle(
  policyName: string,
  phase: string,
  fallback: string,
  message: string,
): string {
  if (phase === WORKFLOW_QUESTION_PHASE && message) return message;
  const match = QUESTION_TITLES.find(
    ([prefix]) => policyName.startsWith(prefix) || phase.startsWith(prefix),
  );
  return match?.[1] ?? fallback;
}

/**
 * The registered host behind a mirrored card, or null when its identity cannot
 * be corroborated. Two cached views name the child's host: its own snapshot
 * (`Session.hostId`) and the ancestor's child-session row (`host_id`), the
 * latter read through the ancestor-scoped `findCachedDescendant` so a list from
 * another tree can never supply it. The card's own stamp stays authoritative: a
 * resolved host is returned only when it agrees with that stamp.
 */
function useCorroboratedHost(
  queryClient: QueryClient | undefined,
  ancestorSessionId: string | null,
  source: ElicitationSource,
): Host | null {
  const subscribe = useCallback(
    (onChange: () => void) => {
      if (!queryClient) return () => {};
      return queryClient.getQueryCache().subscribe((event) => {
        // A child list can drop the row that supplied the id, so removals count
        // too; `updated` covers a refetch and a stale-time refresh.
        if (event.type === "updated" || event.type === "removed") onChange();
      });
    },
    [queryClient],
  );
  const snapshot = useCallback(() => {
    if (!queryClient) return null;
    const hostId = cachedChildHostId(queryClient, ancestorSessionId, source.sessionId);
    if (!hostId) return null;
    const host = cachedHost(queryClient, hostId);
    if (!host?.name) return null;
    // An alias keyed by this id would rename a different machine.
    return agreesWithStamp(host, source.host) ? host : null;
  }, [queryClient, ancestorSessionId, source.sessionId, source.host]);
  return useSyncExternalStore(subscribe, snapshot, () => null);
}

/** The child's cached host id, from whichever view has it. */
function cachedChildHostId(
  queryClient: QueryClient,
  ancestorSessionId: string | null,
  sessionId: string,
): string | null {
  const session = queryClient.getQueryData<Session>(["session", sessionId]);
  if (session?.hostId) return session.hostId;
  if (!ancestorSessionId) return null;
  return (
    findCachedDescendant(queryClient, ancestorSessionId, sessionId, MAX_TREE_DEPTH)?.host_id ?? null
  );
}

/** A registered host from any cached `["hosts", …]` entry. */
function cachedHost(queryClient: QueryClient, hostId: string): Host | undefined {
  for (const query of queryClient.getQueryCache().getAll()) {
    if (query.queryKey[0] !== "hosts") continue;
    const host = (query.state.data as Host[] | undefined)?.find(
      (entry) => entry?.host_id === hostId,
    );
    if (host) return host;
  }
  return undefined;
}

/**
 * Whether a resolved host is the one the server stamped onto the card. The stamp
 * is either the registered name or the raw id, so either match counts; an
 * unstamped card cannot corroborate anything.
 */
function agreesWithStamp(host: Host, stamp: string | undefined): boolean {
  if (!stamp) return false;
  return stamp === host.name || stamp === host.host_id;
}

/**
 * Provenance line for a card mirrored from a child session:
 * `From child session <label> · <agent> @ <host> · <cwd>`, dropping the parts
 * that could not be resolved. A corroborated registered host shows its short
 * name (alias, else first DNS label) with the full name beside it for assistive
 * technology and in its title; any other card keeps the server's stamped string
 * verbatim, because that stamp is the only identity the client can trust. The
 * cwd is monospace with the full path in its `title` so a narrow card can
 * truncate.
 */
function ElicitationSourceLine({
  source,
  ancestorSessionId,
}: {
  source: ElicitationSource;
  ancestorSessionId: string | null;
}) {
  const queryClient = useContext(QueryClientContext);
  const host = useCorroboratedHost(queryClient, ancestorSessionId, source);
  const hostAlias = useHostAlias(host?.host_id);
  const shortName = host ? hostShortLabel(host, hostAlias, source.host ?? host.name) : "";
  const shownHost = shortName || source.host || "";
  const fullName = host && host.name !== shownHost ? host.name : undefined;
  const provenance: string[] = [];
  if (source.agent && shownHost) provenance.push(`${source.agent} @ ${shownHost}`);
  else if (source.agent) provenance.push(source.agent);
  else if (shownHost) provenance.push(shownHost);
  return (
    <p
      data-testid="approval-card-source"
      className="flex min-w-0 max-w-full flex-wrap items-baseline gap-x-1.5 text-sm text-muted-foreground wrap-anywhere"
    >
      <span className="min-w-0 max-w-full">From child session {source.label}</span>
      {provenance.map((part) => (
        <span
          key={part}
          className="min-w-0 max-w-full"
          title={fullName ? `${source.agent ?? ""} @ ${fullName}` : undefined}
        >
          · {part}
          {fullName && <span className="sr-only"> (host {fullName})</span>}
        </span>
      ))}
      {source.cwd && (
        <span className="min-w-0 max-w-full">
          ·{" "}
          <code className="font-mono wrap-anywhere" title={source.cwd}>
            {source.cwd}
          </code>
        </span>
      )}
    </p>
  );
}

/**
 * Extract the answer-option labels from an AskUserQuestion-shaped
 * ``requestedSchema``. Returns an empty array for any other schema.
 *
 * Currently unused for built-in AskUserQuestion (which routes
 * through PermissionRequest with a content_preview rather than a
 * structured schema), but kept for MCP-elicitation paths that may
 * emit this shape.
 */
function extractOptionLabels(schema: Record<string, unknown>): string[] {
  const properties = schema.properties;
  if (!properties || typeof properties !== "object") return [];
  // Only when ``answer`` is the whole question. A schema pairing it with, say,
  // a required ``reason`` renders as buttons that submit the answer and drop
  // the reason the server said it needed; that shape belongs to the form.
  if (Object.keys(properties as Record<string, unknown>).length !== 1) return [];
  const answer = (properties as Record<string, unknown>).answer;
  if (!answer || typeof answer !== "object") return [];
  const enumValues = (answer as Record<string, unknown>).enum;
  if (!Array.isArray(enumValues)) return [];
  return enumValues.filter((v): v is string => typeof v === "string" && v.length > 0);
}

/**
 * Verdict submitter — same signature as `chatStore.submitApproval`.
 * Injectable so surfaces outside the active chat (the Inbox page)
 * can route the verdict to the owning session themselves.
 */
export type SubmitApprovalFn = (
  elicitationId: string,
  action: "accept" | "decline" | "cancel",
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
  submission?: QuestionSubmission,
) => void | boolean | Promise<void | boolean>;

async function isPendingGuidanceRequest(
  sessionId: string,
  elicitationId: string,
  fingerprint: string,
  signal: AbortSignal,
): Promise<boolean> {
  let session: Session;
  try {
    session = await getSessionSlim(sessionId, { signal });
  } catch (error) {
    if (error instanceof ApiError && [401, 403, 404].includes(error.status)) return false;
    throw error;
  }
  if (
    signal.aborted ||
    session.id !== sessionId ||
    session.archived ||
    !isEditorLevel(session.permissionLevel) ||
    readOnlyReasonForSessionLabels(session, null) !== null ||
    !Array.isArray(session.pendingElicitations)
  ) {
    return false;
  }
  const [raw, duplicate] = session.pendingElicitations.filter(
    (entry) => entry?.elicitation_id === elicitationId,
  );
  if (!raw || duplicate) return false;
  const pending = parseEvent("response.elicitation_request", raw);
  if (
    pending?.type !== "elicitation_request" ||
    pending.declineGuidanceFingerprint !== fingerprint ||
    pending.triage?.state === "offered"
  ) {
    return false;
  }
  const params = raw.params as Record<string, unknown>;
  const expiry = params.approval_expiry;
  const expiresAt = pending.approvalExpiry?.expiresAt;
  return (
    (params.target_session_id == null || params.target_session_id === sessionId) &&
    (params.approval_blind == null || params.approval_blind === false) &&
    params.native_delivery == null &&
    (expiry == null ||
      (pending.approvalExpiry !== undefined &&
        (expiresAt == null
          ? !Object.hasOwn(expiry as object, "expires_at")
          : Number.isFinite(expiresAt) && expiresAt * 1000 > Date.now())))
  );
}

/** Sub-agent session behind a prompt mirrored into an ancestor's view. */
export interface SubagentRequester {
  /** Sub-agent session that owns the prompt, e.g. ``"conv_child123"``. */
  sessionId: string;
  /** Session whose view shows the mirrored card, e.g. ``"conv_root"``. */
  ancestorSessionId: string;
}

/**
 * Names and links the sub-agent behind a mirrored prompt, so the card is not
 * read as a request from the session being viewed.
 */
/** A gated edit as a diff, with its full arguments on demand. */
function FileEditApproval({
  diff,
  toolInput,
}: {
  diff: FileEditDiff;
  toolInput: Record<string, unknown>;
}) {
  return (
    <div className="flex flex-col gap-2">
      {diff.replacesAll && (
        <p className="text-sm font-medium">
          Replaces every occurrence of the matched text; the diff shows one.
        </p>
      )}
      <FileEditDiffView diff={diff} />
      <Collapsible className="group text-sm">
        <CollapsibleTrigger className="flex cursor-pointer items-center gap-1 text-muted-foreground hover:text-foreground">
          <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]:rotate-90" />
          Show request
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-2">
          <ToolValueView value={toolInput} />
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}

// The narrow (touch) layout has no hover tooltip, so the label wraps there to show
// the whole rule; the wide layout keeps one line and relies on the tooltip.
const WRAP_IN_NARROW_LAYOUT_CLASS = "mobile-app:overflow-visible mobile-app:whitespace-normal";
const APPROVAL_ACTIONS_CLASS = cn(
  "flex flex-wrap gap-2 pt-1 mobile-app:gap-1",
  MOBILE_CHOICE_LIST_CLASS,
);

// One-line "commands starting with <prefix>" button: a long prefix shrinks first
// and ends in an ellipsis; the full prefix stays in the title and accessible name.
function CommandPrefixButton({
  lead,
  prefix,
  trail,
  ...buttonProps
}: {
  lead: string;
  prefix: string;
  trail?: string;
} & Omit<ComponentProps<typeof Button>, "children" | "size" | "variant">) {
  // Flex items drop the spaces between them from the computed name.
  const name = [lead, prefix, trail].filter(Boolean).join(" ");
  const wordsClass = cn("truncate", WRAP_IN_NARROW_LAYOUT_CLASS);
  return (
    <Button
      size="sm"
      variant="outline"
      aria-label={name}
      {...buttonProps}
      className={cn("max-w-full", MOBILE_APPROVAL_CHOICE_CLASS, buttonProps.className)}
    >
      <CheckIcon className="mr-1 size-3.5 shrink-0" />
      <span className="flex min-w-0 items-baseline gap-1 mobile-app:flex-wrap">
        <span className={wordsClass}>{lead}</span>
        <code
          className={cn(
            "min-w-0 shrink-[1000] truncate rounded bg-muted px-1 font-mono",
            WRAP_IN_NARROW_LAYOUT_CLASS,
            "mobile-app:break-all",
          )}
        >
          {prefix}
        </code>
        {trail && <span className={wordsClass}>{trail}</span>}
      </span>
    </Button>
  );
}

function SubagentRequesterLine({ sessionId, ancestorSessionId }: SubagentRequester) {
  const child = useDescendantSession(ancestorSessionId, sessionId);
  const search = sessionNavigationSearch(useLocation().search);
  const label = (child && childPrimaryLabel(child)) || null;
  const link = (
    <Link
      to={{ pathname: `/c/${sessionId}`, search }}
      componentId="approval.open_subagent"
      className="font-medium text-foreground"
    >
      {label ?? "sub-agent"}
    </Link>
  );
  return (
    <span
      data-testid="approval-card-requester"
      className="min-w-0 max-w-full wrap-anywhere text-sm"
    >
      {label ? <>Requested by sub-agent {link}</> : <>Requested by a {link}</>}
    </span>
  );
}

/** Render a shell command distinguishing folded complete text from incomplete/missing input. */
export function CommandReviewBlock({
  review,
  resetKey,
}: {
  review: ApprovalCommandReview;
  resetKey: string;
}) {
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    setExpanded(false);
  }, [resetKey]);

  const folded = useMemo(
    () => (review.status === "complete" ? foldCommandText(review.command) : null),
    [review.command, review.status],
  );

  return (
    <div className="flex flex-col gap-2 text-sm">
      {review.status === "complete" && folded !== null && (
        <>
          {folded.folded && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span
                data-testid={
                  expanded ? "approval-card-command-expanded" : "approval-card-command-folded"
                }
                className="text-xs text-muted-foreground"
              >
                {interfaceText(
                  expanded ? "approvalCommandExpandedSummary" : "approvalCommandFoldedSummary",
                  { lines: folded.lineCount, chars: folded.charCount },
                )}
              </span>
              <Button
                type="button"
                size="xs"
                variant="outline"
                data-testid="approval-card-command-toggle"
                aria-expanded={expanded}
                onClick={() => setExpanded((prev) => !prev)}
                componentId="approval.command_toggle"
              >
                {interfaceText(expanded ? "approvalCommandCollapse" : "approvalCommandExpand")}
              </Button>
            </div>
          )}
          <pre
            data-testid="approval-card-command"
            className={cn(
              "overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words",
              folded.folded && expanded ? "max-h-[60vh]" : folded.folded ? "max-h-40" : "max-h-64",
            )}
          >
            {folded.folded && !expanded ? folded.preview : review.command}
          </pre>
        </>
      )}
      {review.status === "incomplete" && (
        <>
          <p
            role="note"
            data-testid="approval-card-command-incomplete"
            className="flex items-start gap-1.5 rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-300"
          >
            <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
            <span>{interfaceText("approvalCommandIncompleteNotice")}</span>
          </p>
          {review.command && (
            <pre
              data-testid="approval-card-command"
              className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words"
            >
              {review.command}
            </pre>
          )}
          {review.rawPreview && (
            <pre
              data-testid="approval-card-request-text"
              className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words"
            >
              {review.rawPreview}
            </pre>
          )}
        </>
      )}
      {review.status === "missing" && (
        <>
          <p
            role="note"
            data-testid="approval-card-command-missing"
            className="flex items-start gap-1.5 rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-300"
          >
            <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
            <span>{interfaceText("approvalCommandMissingNotice")}</span>
          </p>
          {review.rawPreview && (
            <pre
              data-testid="approval-card-request-text"
              className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words"
            >
              {review.rawPreview}
            </pre>
          )}
        </>
      )}
      {review.sandboxDisabled && (
        <p
          role="note"
          data-testid="approval-card-sandbox-disabled"
          className="text-xs font-medium text-destructive"
        >
          {interfaceText("approvalCommandSandboxDisabled")}
        </p>
      )}
      {review.fields.length > 0 && (
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
          {review.fields.map((field) => (
            <Fragment key={field.name}>
              <dt className="font-mono text-muted-foreground">{field.name}</dt>
              <dd className="min-w-0 break-all">{field.value}</dd>
            </Fragment>
          ))}
        </dl>
      )}
    </div>
  );
}

interface ApprovalCardProps {
  discussionSeat?: { letter: string; title: string };
  triage?: ApprovalTriage;
  reviewerReason?: string | null;
  approvalClass?: ApprovalClassStamp | null;
  approvalAdvice?: ApprovalAdvice | null;
  approvalExpiry?: ApprovalExpiryStamp | null;
  createdAtS?: number;
  approvalBlind?: boolean;
  declineGuidanceFingerprint?: string;
  declineGuidanceStructured?: boolean;
  guidanceReadOnly?: boolean;
  guidanceReadback?: DeclineGuidanceReadback;
  terminalAccess?: TerminalAccessRequest | null;
  /** Shown in the open chat, where Esc declines it; not its copy in Inbox. */
  inChat?: boolean;
  nativeDelivery?: NativePermissionDelivery;
  elicitationId: string;
  interactionId?: string;
  message: string;
  phase: string;
  policyName: string;
  contentPreview: string;
  requestedSchema: Record<string, unknown>;
  /**
   * Standalone approval page URL when the elicitation uses URL mode.
   * When present, the pending card renders a link to the approval page
   * instead of inline approve/reject buttons.
   */
  url?: string | null;
  status: "pending" | "responded";
  response: {
    answeredBy?: ApprovalAnswerer;
    action: "accept" | "decline" | "cancel" | "auto_resolved";
    /** Why an `auto_resolved` card has no verdict; see `ElicitationBlock`. */
    reason?: "unanswered" | "timed_out" | "carried";
    content?: Record<string, unknown>;
    _meta?: Record<string, unknown>;
  } | null;
  /**
   * Structured AskUserQuestion payload — set when the server-side
   * PermissionRequest endpoint detected the gated tool is
   * AskUserQuestion. Carries the FULL question + options structure
   * (not truncated like `contentPreview`). Optional/null for
   * other elicitations.
   */
  askUserQuestion?: Record<string, unknown> | null;
  /**
   * Full ExitPlanMode tool_input (untruncated) — set when the
   * server-side PermissionRequest endpoint detected the gated tool
   * is ExitPlanMode. The card renders `plan` as markdown with
   * plan-review actions. Optional/null for other elicitations.
   */
  exitPlanMode?: Record<string, unknown> | null;
  /** The full file-edit tool call; when it describes a change, the card shows it as a diff. */
  fileEdit?: FileEditRequest | null;
  /**
   * Structured Codex command approval details. When present, the
   * card renders command metadata instead of the raw JSON preview.
   */
  codexCommand?: {
    command: string | null;
    cwd: string | null;
    reason: string | null;
    execPolicyAmendment: string[] | null;
    requestFingerprint?: string | null;
  } | null;
  /**
   * Claude-native edit-tool prompts only: when true, the binary
   * approve/reject card also offers an "Accept & allow all edits"
   * button. Accepting through it asks the server to switch the
   * session into Claude Code's ``acceptEdits`` mode (the web
   * equivalent of the native shift+tab toggle). Absent/false for
   * every other elicitation, so the button never renders where the
   * mode switch would be a no-op.
   */
  allowAllEdits?: boolean;
  interruptible?: boolean;
  /**
   * Eligible Claude-native tool prompts: when true, the card offers an
   * "Approve & switch to auto mode" button — accept plus a session-scoped
   * ``setMode(auto)``, so Claude reviews this session's later permissions
   * automatically. Absent/false where the switch was never offered.
   */
  allowAutoMode?: boolean;
  /** Exact native directory scope offered for the rest of this session. */
  permissionDirectories?: string[];
  /**
   * Claude-native non-edit tool prompts only: when set, the binary
   * approve/reject card also offers an "Approve & don't ask again for
   * <host|tool>" button. Accepting through it asks the server to
   * install a session-scoped allow rule for the tool (scoped to
   * ``host`` for WebFetch, tool-wide otherwise) — the web equivalent
   * of Claude Code's native "don't ask again" permission option, so
   * same-scope calls stop re-prompting. Absent/null for every other
   * elicitation (edit tools take the ``allowAllEdits`` path instead).
   */
  rememberScope?: RememberScope | null;
  /** Codex-native MCP persistence scopes advertised by the request. */
  codexPersistModes?: CodexPersistMode[];
  /** Antigravity prompt details (see {@link AgyPermission}); null outside agy permission requests. */
  agyPermission?: AgyPermission | null;
  /**
   * Session whose resolve endpoint should receive the verdict when the
   * card was mirrored from a child session; null/undefined targets the
   * active session.
   */
  targetSessionId?: string | null;
  /** Owning session when this card is shown outside the active chat. */
  cardSessionId?: string;
  /**
   * Non-blocking card kind — ``"question"`` (async question) or
   * ``"approval"`` (deferred approval). Shows the ``Async`` pill and
   * hides the interrupt control: the session it popped in keeps going.
   */
  asyncKind?: "question" | "approval" | null;
  /** Space mirrors share the child's draft but cannot add files to it. */
  allowNewQuestionFiles?: boolean;
  /** Free markdown shown above an async question form. */
  context?: string | null;
  /** Short id of a deferred approval card, shown in its pill. */
  approvalRef?: string | null;
  /** System-stamped provenance of a card mirrored from a child session. */
  source?: ElicitationSource | null;
  /** Tool a deferred approval gates, when known. */
  toolName?: string | null;
  /** Working directory the gated action would run in, when known. */
  cwd?: string | null;
  /** Structured shell command review metadata (complete vs incomplete/missing). */
  commandReview?: ApprovalCommandReview | null;
  /**
   * Verdict submitter override. Defaults to `chatStore.submitApproval`
   * (the in-chat path: optimistic block flip + resolve POST + rollback).
   * The Inbox page passes its own handler because its cards belong to
   * sessions other than the chat store's active one.
   */
  onSubmit?: SubmitApprovalFn;
  /** Set when the prompt was mirrored up from a sub-agent session. */
  requester?: SubagentRequester | null;
  /**
   * Whether keys pressed outside this card drive its question form. Only the
   * question the chat answers from the keyboard sets this.
   */
  keyboardActive?: boolean;
  /** Extra classes for the card container, e.g. to drop its border when embedded. */
  className?: string;
}

const EMPTY_CODEX_PERSIST_MODES: CodexPersistMode[] = [];

const SDK_PERMISSION_SUFFIX = "_sdk_permission";

function sdkAgentNameForPolicyName(policyName: string): string | undefined {
  if (!policyName.endsWith(SDK_PERMISSION_SUFFIX)) return undefined;
  const vendor = policyName.slice(0, -SDK_PERMISSION_SUFFIX.length);
  const harness = vendor === "claude" ? "claude-sdk" : vendor;
  if (!Object.hasOwn(BRAIN_HARNESS_LABELS, harness)) return undefined;
  return BRAIN_HARNESS_LABELS[harness];
}

function joinCardCopyParts(...parts: (string | null | undefined)[]): string {
  return parts
    .map((part) => (part ?? "").trim())
    .filter((part) => part.length > 0)
    .join("\n\n");
}

function ParentApprovalName({ sessionId }: { sessionId: string }) {
  const { session } = useSession(sessionId);
  return (
    <span className="[overflow-wrap:anywhere]">
      {session?.title || interfaceText("approvalParentSession")}
    </span>
  );
}

function TerminalAccessActions({
  request,
  onApprove,
  onReject,
  sessionId,
}: {
  request?: TerminalAccessRequest | null;
  onApprove: () => void;
  onReject: () => void;
  sessionId?: string | null;
}) {
  const viewerId = useViewerId();
  if (!request) {
    return (
      <div className="text-sm">
        <p role="alert">Terminal approval details are unavailable.</p>
        {sessionId && (
          <Link to={`/c/${encodeURIComponent(sessionId)}`} className="underline">
            Open this request in the session
          </Link>
        )}
      </div>
    );
  }
  if (viewerId !== request.owner) {
    return (
      <p className="text-sm text-muted-foreground">
        Only the host owner's signed-in browser can answer this request.
      </p>
    );
  }
  return (
    <div className="flex flex-wrap gap-2 pt-1">
      <Button size="sm" onClick={onApprove}>
        Approve
      </Button>
      <Button size="sm" variant="outline" onClick={onReject}>
        Reject
      </Button>
    </div>
  );
}

function CardAge({ created }: { created: Date }) {
  const minutes = useNowSelector(
    (now) => Math.max(0, Math.floor((now.getTime() - created.getTime()) / 60_000)),
    { enabled: true },
  );
  const format = new Intl.RelativeTimeFormat(uiLanguage, { numeric: "auto" });
  const age =
    minutes === 0
      ? format.format(0, "second")
      : minutes < 60
        ? format.format(-minutes, "minute")
        : minutes < 1440
          ? format.format(-Math.floor(minutes / 60), "hour")
          : format.format(-Math.floor(minutes / 1440), "day");
  return (
    <time
      dateTime={created.toISOString()}
      title={created.toLocaleString(uiLanguage)}
      className="ml-auto shrink-0 whitespace-nowrap text-xs tabular-nums text-muted-foreground"
    >
      {created.toLocaleTimeString(uiLanguage, {
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      })}{" "}
      · {age}
    </time>
  );
}

export function ApprovalCard({
  discussionSeat,
  triage,
  reviewerReason,
  approvalClass,
  approvalAdvice,
  approvalExpiry,
  createdAtS,
  approvalBlind = false,
  declineGuidanceFingerprint,
  declineGuidanceStructured = false,
  guidanceReadOnly = false,
  guidanceReadback,
  terminalAccess,
  inChat = false,
  nativeDelivery,
  elicitationId,
  interactionId,
  message,
  phase,
  policyName,
  contentPreview,
  requestedSchema,
  url,
  status,
  response,
  askUserQuestion,
  exitPlanMode,
  fileEdit,
  codexCommand,
  allowAllEdits,
  interruptible,
  allowAutoMode,
  permissionDirectories,
  rememberScope,
  codexPersistModes = EMPTY_CODEX_PERSIST_MODES,
  asyncKind,
  allowNewQuestionFiles,
  context,
  approvalRef,
  targetSessionId,
  cardSessionId,
  source,
  toolName,
  cwd,
  commandReview,
  agyPermission,
  onSubmit,
  requester,
  keyboardActive,
  className,
}: ApprovalCardProps) {
  const blind =
    Boolean(approvalBlind) ||
    approvalAdvice?.source === "blind" ||
    approvalAdvice?.status === "blind";
  const liveTriage = triage && triage.state !== "user_only" ? triage : null;
  const waitingCandidate =
    status === "pending" &&
    !blind &&
    Boolean(liveTriage?.offerId.trim() && liveTriage.rootSessionId.trim()) &&
    ((liveTriage?.mode === "note_only" && liveTriage.state === "unanswered") ||
      (liveTriage?.mode === "answer" && liveTriage.state === "offered")) &&
    approvalAdvice?.source === "mother" &&
    approvalAdvice.status === "loading" &&
    !liveTriage.note?.trim() &&
    !liveTriage.recommend &&
    !approvalAdvice.recommendation &&
    !approvalAdvice.explanation?.trim() &&
    !approvalAdvice.reason?.trim() &&
    !reviewerReason;
  const expiresAt = approvalExpiry?.expiresAt;
  const timedCandidate = Boolean(
    waitingCandidate && typeof expiresAt === "number" && Number.isFinite(expiresAt),
  );
  const remainingMs = timedCandidate ? expiresAt! * 1000 - Date.now() : 0;
  const withinExpiry = useTrueForAtMost(timedCandidate && remainingMs > 0, remainingMs, expiresAt);
  const waitingForParent = Boolean(waitingCandidate && (!timedCandidate || withinExpiry));
  const serverInfo = useServerInfo();
  const discussionAsk = phase === "discussion_ask" && isFeatureEnabled(serverInfo, "discussions");
  const isTerminalAccess = Boolean(terminalAccess) || isTerminalAccessPolicyName(policyName);
  const isHostRestart = isHostRestartPolicyName(policyName);
  const browserApprovalBlocked =
    (isTerminalAccess || isHostRestart) && isSingleUserWithoutBrowserApproval(serverInfo);
  // In a side-chat pane this resolves to the child id, so the verdict targets
  // the child's elicitation rather than the main conversation's. null (the main
  // transcript) leaves submitApproval on its active-conversation default.
  const scopedConversationId = useContext(ConversationScopeContext);
  const chatSessionId = useScopedConversationId();
  const visibleSessionId = inChat ? chatSessionId : cardSessionId;
  const guidanceTargetId = targetSessionId ?? cardSessionId ?? visibleSessionId;
  const queryClient = useContext(QueryClientContext);
  const subscribeGuidanceAccess = useCallback(
    (onChange: () => void) =>
      declineGuidanceFingerprint && queryClient
        ? queryClient.getQueryCache().subscribe(onChange)
        : () => {},
    [declineGuidanceFingerprint, queryClient],
  );
  const cachedGuidanceReadOnly = useCallback(
    () =>
      [visibleSessionId, guidanceTargetId].some((id) => {
        const session = id ? queryClient?.getQueryData<Session>(["session", id]) : undefined;
        return (
          session !== undefined &&
          (!isEditorLevel(session.permissionLevel) ||
            readOnlyReasonForSessionLabels(session, null) !== null)
        );
      }),
    [guidanceTargetId, queryClient, visibleSessionId],
  );
  const guidanceSessionReadOnly = useSyncExternalStore(
    subscribeGuidanceAccess,
    cachedGuidanceReadOnly,
    cachedGuidanceReadOnly,
  );
  const guidanceDeadline = approvalExpiry?.expiresAt ? approvalExpiry.expiresAt * 1000 : null;
  const [expiredDeadline, setExpiredDeadline] = useState<number | null>(null);
  useEffect(() => {
    if (!declineGuidanceFingerprint || guidanceDeadline === null) return;
    const remaining = guidanceDeadline - Date.now();
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setExpiredDeadline(guidanceDeadline), remaining);
    return () => window.clearTimeout(timer);
  }, [declineGuidanceFingerprint, guidanceDeadline]);
  // Mirrored child cards carry a source stamp; show it only when the card
  // is actually a mirror (targetSessionId set), never on a top-level card.
  const showSource = Boolean(!discussionSeat && targetSessionId && source);
  // The mirrored card is read in the session whose view carries it: that
  // session's cached children are the only rows that may corroborate its host.
  const sourceAncestorId = requester?.ancestorSessionId ?? scopedConversationId ?? null;
  const submitVerdict: SubmitApprovalFn =
    onSubmit ??
    ((id, action, content, meta, submission) => {
      const store = useChatStore.getState();
      if (submission) {
        return store.submitApproval(
          id,
          action,
          content,
          meta,
          scopedConversationId ?? cardSessionId,
          submission,
        );
      }
      // Keep the exact call shape for the main chat (no scope); pass the child
      // id only when scoped so a side-chat verdict targets the child.
      if (scopedConversationId) {
        return store.submitApproval(id, action, content, meta, scopedConversationId);
      } else if (meta === undefined) {
        return store.submitApproval(id, action, content);
      } else {
        return store.submitApproval(id, action, content, meta);
      }
    });
  // Abort the elicitation and the turn it blocks. Offered only where the
  // producer stamped ``interruptible`` (its cancel verdict stops the turn with
  // no further model request) and only on the in-chat path: the Inbox renders
  // cards for other sessions behind its own submitter. An async card never
  // blocks a turn, so there is nothing to interrupt.
  const abortTurn =
    onSubmit === undefined && interruptible && !asyncKind
      ? () => {
          void useChatStore
            .getState()
            .declineAndInterrupt(elicitationId, scopedConversationId ?? undefined);
        }
      : undefined;
  const submit: SubmitApprovalFn = (...args) => {
    if (guidanceAttempt) return false;
    const fingerprint = codexCommand?.requestFingerprint;
    if (!nativeDelivery && !fingerprint) return submitVerdict(...args);
    const [id, action, content, meta] = args;
    const requestContent = fingerprint ? { ...content, request_fingerprint: fingerprint } : content;
    if (nativeDelivery) {
      return submitVerdict(id, action, requestContent, {
        ...meta,
        native_delivery_attempt: nativeDelivery.attempt,
      });
    } else if (meta !== undefined) {
      return submitVerdict(id, action, requestContent, meta);
    } else {
      return submitVerdict(id, action, requestContent);
    }
  };
  const submitBinary = (action: "accept" | "decline") => {
    return submit(elicitationId, action);
  };
  const submitOption = (label: string) => {
    submit(elicitationId, "accept", { answer: label });
  };
  const submitSchemaAnswers = (content: ElicitationAnswers) => {
    submit(elicitationId, "accept", content);
  };
  const submitAnswers = (
    answers: AskUserQuestionAnswers,
    meta?: Record<string, unknown>,
    submission?: QuestionSubmission,
  ) => {
    // ``content`` is MCP's ``ElicitResult.content``: a flat
    // ``{[field]: scalar | string[]}`` map, where each AskUserQuestion
    // question text is one "field". Wrapping in a nested ``answers``
    // object would fail server-side schema validation (content values
    // must be str / int / float / bool / list[str] / null).
    return submission
      ? submit(elicitationId, "accept", answers, meta, submission)
      : submit(elicitationId, "accept", answers, meta);
  };
  const submitExecPolicyAmendment = () => {
    submit(elicitationId, "accept", { remember: true });
  };
  const submitAutoMode = () => {
    submit(elicitationId, "accept", { allow_auto_mode: true });
  };
  const submitAllowAllEdits = () => {
    // Accept AND ask the server to switch the session's permission
    // mode. The server reads ``content.allow_all_edits`` and echoes a
    // ``setMode`` permission update back to the PermissionRequest
    // hook: ``acceptEdits`` for edit-tool prompts, ``auto`` when the
    // gated tool is ExitPlanMode (the plan card's "Yes, and use auto
    // mode" action — same flag, server picks the mode).
    submit(elicitationId, "accept", { allow_all_edits: true });
  };
  const submitRemember = () => {
    // Accept AND ask the server to install a session-scoped allow rule
    // so the same scope stops prompting. The server reads
    // ``content.remember`` and re-derives the rule scope (WebFetch
    // domain or tool-wide) from the gated tool itself — the client only
    // signals intent, never the rule — then echoes an ``addRules``
    // permission update back to the PermissionRequest hook.
    submit(elicitationId, "accept", { remember: true });
  };
  // Codex MCP and agy persist accepts share the `_meta.persist` verdict shape.
  const submitPersist = (mode: CodexPersistMode) => {
    submit(elicitationId, "accept", undefined, { persist: mode });
  };
  const submitPlanRejection = (feedback: string) => {
    // The typed feedback rides on `content.feedback`; the server
    // forwards it to Claude as the deny `message`, so Claude stays in
    // plan mode and revises toward it. Empty feedback → plain decline.
    const trimmed = feedback.trim();
    submit(elicitationId, "decline", trimmed ? { feedback: trimmed } : undefined);
  };

  // Mode detection. Prefer the server-stamped structured payload
  // (full, non-truncated); fall back to parsing the content_preview
  // JSON for backwards compatibility with elicitations published
  // before the structured field was added.
  const secretQuestions = new Set(
    Array.isArray(askUserQuestion?.questions)
      ? askUserQuestion.questions.flatMap((entry: unknown) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const question = entry as Record<string, unknown>;
          return question.isSecret === true && typeof question.question === "string"
            ? [question.question]
            : [];
        })
      : [],
  );
  const askPayload: AskUserQuestionPayload | null = useMemo(
    () => askUserQuestionPayloadOf({ askUserQuestion, contentPreview }),
    [askUserQuestion, contentPreview],
  );
  // Remount the question form when the same elicitation carries new questions.
  const askQuestionsKey = useMemo(
    () => (askPayload ? askUserQuestionSignature(askPayload.questions) : ""),
    [askPayload],
  );
  // ExitPlanMode plan review: the server stamps the full tool_input
  // as `exit_plan_mode`; a usable plan card needs the `plan` markdown
  // string. Anything else falls back to the binary card.
  const planMarkdown = exitPlanModePlan(exitPlanMode);
  const isExitPlanMode = planMarkdown !== null;
  const optionLabels = askPayload === null ? extractOptionLabels(requestedSchema) : [];
  const isAskUserQuestion = askPayload !== null;
  const isMultiChoice = optionLabels.length > 0;
  // Any other schema that names fields: a free-form string, several
  // properties, an enum under a name other than ``answer``. These used to
  // fall through to Approve / Reject, which cannot answer them.
  const schemaFormFields =
    askPayload === null && !isMultiChoice ? schemaFields(requestedSchema) : [];
  const isSchemaForm = schemaFormFields.length > 0;
  const isCodexCommandApproval = codexCommand?.command != null;
  // External URL: the elicitation points to a third-party page (OAuth,
  // external MCP server, etc.) — show a link. Our own /approve/...
  // paths are handled inline with approve/reject buttons.
  const isExternalUrl = typeof url === "string" && url.length > 0 && !url.startsWith("/approve/");
  const supportsDeclineGuidance =
    asyncKind === "approval" &&
    !askUserQuestion &&
    !isAskUserQuestion &&
    !exitPlanMode &&
    !isExitPlanMode &&
    !isMultiChoice &&
    !isSchemaForm &&
    !isExternalUrl &&
    !nativeDelivery &&
    !browserApprovalBlocked &&
    !isTerminalAccess &&
    !isHostRestart &&
    !approvalBlind &&
    !guidanceReadOnly &&
    !guidanceSessionReadOnly &&
    triage?.state !== "offered" &&
    (guidanceDeadline === null ||
      (guidanceDeadline !== expiredDeadline && guidanceDeadline > Date.now()));
  const canOfferDeclineGuidance = supportsDeclineGuidance && status === "pending";
  const guidanceBinding =
    inChat &&
    supportsDeclineGuidance &&
    visibleSessionId &&
    guidanceTargetId &&
    declineGuidanceFingerprint &&
    (status === "pending" ||
      ((response?.action === "decline" || response?.action === "auto_resolved") &&
        response.reason !== "timed_out" &&
        response.reason !== "unanswered"))
      ? JSON.stringify([
          visibleSessionId,
          guidanceTargetId,
          elicitationId,
          declineGuidanceFingerprint,
        ])
      : null;
  const {
    attempt: guidanceAttempt,
    submit: submitGuidance,
    isCurrent: isCurrentGuidanceAttempt,
    clearAttempt,
  } = useDeclineGuidanceAttempt(guidanceBinding);
  // Only the prompt that ⌘↵ and Esc act on names them on its buttons.
  const hotkeyTarget = useApprovesOnHotkey(
    elicitationId,
    status === "pending" && !browserApprovalBlocked && !guidanceAttempt,
    codexCommand?.requestFingerprint ?? undefined,
  );
  useApprovalPromptOnScreen(
    elicitationId,
    inChat && status === "pending" && !guidanceAttempt,
    codexCommand?.requestFingerprint ?? undefined,
  );
  const approveKeys = hotkeyTarget ? APPROVE_KEYS : undefined;
  const declineKeys = hotkeyTarget && inChat ? DECLINE_KEYS : undefined;
  const chatReadback =
    guidanceBinding && guidanceAttempt && guidanceAttempt.state !== "submitting"
      ? {
          isCurrent: () =>
            isCurrentGuidanceAttempt(guidanceAttempt) &&
            (scopedConversationId !== null ||
              useChatStore.getState().conversationId === visibleSessionId),
          restorePending:
            guidanceAttempt.state === "ambiguous"
              ? () => {
                  clearAttempt(guidanceAttempt);
                  return true;
                }
              : undefined,
        }
      : undefined;
  const readback = chatReadback ?? guidanceReadback;
  const spaceGuidanceSubmitting = guidanceReadback?.state === "submitting";
  const guidanceReadbackUnavailable =
    guidanceReadback && (!supportsDeclineGuidance || !guidanceReadback.isCurrent());
  const guidanceIsCurrent = () =>
    Boolean(
      readback?.isCurrent() &&
      !document.hidden &&
      !cachedGuidanceReadOnly() &&
      (guidanceDeadline === null || guidanceDeadline > Date.now()),
    );
  const guidanceOutcome = guidanceReadbackUnavailable ? null : spaceGuidanceSubmitting ? (
    guidanceReadback?.keepEditor ? null : (
      <p role="status">{interfaceText("declineGuidanceSubmitting")}</p>
    )
  ) : supportsDeclineGuidance && readback && guidanceTargetId && declineGuidanceFingerprint ? (
    <DeclineGuidanceOutcome
      key={JSON.stringify([
        visibleSessionId,
        guidanceTargetId,
        elicitationId,
        declineGuidanceFingerprint,
        status,
      ])}
      sessionId={guidanceTargetId}
      elicitationId={elicitationId}
      fingerprint={declineGuidanceFingerprint}
      isCurrent={guidanceIsCurrent}
      awaitingConfirmation={guidanceReadback ? guidanceReadback.state === "ambiguous" : undefined}
      restorePending={
        status === "pending" && readback.restorePending
          ? async (signal) => {
              const stillPending = await isPendingGuidanceRequest(
                guidanceTargetId,
                elicitationId,
                declineGuidanceFingerprint,
                signal,
              );
              return Boolean(
                stillPending &&
                !signal.aborted &&
                guidanceIsCurrent() &&
                readback.restorePending?.(),
              );
            }
          : undefined
      }
    />
  ) : null;
  const declineGuidanceControl =
    canOfferDeclineGuidance &&
    declineGuidanceFingerprint &&
    guidanceTargetId &&
    !guidanceOutcome ? (
      <DeclineGuidance
        key={JSON.stringify([
          visibleSessionId,
          elicitationId,
          guidanceTargetId,
          declineGuidanceFingerprint,
        ])}
        structured={Boolean(declineGuidanceStructured)}
        target={{
          id: guidanceTargetId,
          label: source?.sessionId === guidanceTargetId ? source.label : undefined,
        }}
        onDecline={(guidance) =>
          cachedGuidanceReadOnly() || (guidanceDeadline !== null && guidanceDeadline <= Date.now())
            ? false
            : submitGuidance(() =>
                submitVerdict(
                  elicitationId,
                  "decline",
                  declineGuidanceStructured
                    ? {
                        decline_reason: guidance.reason,
                        next_step: guidance.nextStep,
                        decline_guidance_version: 2,
                        request_fingerprint: declineGuidanceFingerprint,
                      }
                    : {
                        child_feedback: guidance.preview,
                        decline_guidance_version: 1,
                        request_fingerprint: declineGuidanceFingerprint,
                      },
                ),
              )
        }
      />
    ) : null;
  const declineGuidanceNotice = canOfferDeclineGuidance && !declineGuidanceControl && (
    <p className="basis-full text-xs text-muted-foreground">
      {interfaceText("declineGuidanceUnavailable")}
    </p>
  );
  // What the header's "· <tag>" slot shows. Native bridges stamp a synthetic
  // `policy_name` (provenance, not a policy anyone wrote), so name the product
  // that asked — and show nothing when the stamp names no vendor. A real policy
  // name renders verbatim so users can tell which of their policies asked.
  const isNativePolicy = isNativePolicyName(policyName);
  const policyLabel = isTerminalAccess
    ? ""
    : isNativePolicy
      ? (nativeCodingAgentForPolicyName(policyName)?.displayName ?? "")
      : policyName;
  // Native prompts also stamp a constant, internal-sounding phase
  // ("pre_tool_use", "codex_command_approval", ...). It carries no
  // information the card doesn't already show, so hide it for them.
  const showPhase = phase !== "" && !isNativePolicy && !discussionAsk;
  const structuredQuestionAgentName =
    nativeCodingAgentForPolicyName(policyName)?.displayName ??
    sdkAgentNameForPolicyName(policyName) ??
    "Agent";
  const askUserQuestionTitle =
    phase === "async_question"
      ? message.trim() || "Agent has questions"
      : questionPromptTitle(
          policyName,
          phase,
          `${structuredQuestionAgentName} has questions`,
          message,
        );

  const fileEditDiff = useMemo(
    () => (fileEdit ? getFileEditDiff(fileEdit.toolName, fileEdit.toolInput) : null),
    [fileEdit],
  );
  const effectiveCommandReview = useMemo(
    () =>
      commandReview ??
      parseApprovalCommandReview({
        phase,
        toolName,
        contentPreview,
        askUserQuestion,
        exitPlanMode,
        fileEdit,
        terminalAccess,
        requestedSchema,
      }),
    [
      commandReview,
      phase,
      toolName,
      contentPreview,
      askUserQuestion,
      exitPlanMode,
      fileEdit,
      terminalAccess,
      requestedSchema,
    ],
  );
  // Hide the raw JSON preview for AskUserQuestion (the form already
  // renders the questions + options structurally) and for option-
  // button mode (the buttons render the choices). Codex command
  // approvals get a dedicated command render below, so showing the
  // transport JSON would expose unrelated ids and duplicate details.
  const formattedPreview =
    isAskUserQuestion ||
    isExitPlanMode ||
    isMultiChoice ||
    isSchemaForm ||
    isCodexCommandApproval ||
    effectiveCommandReview !== null ||
    fileEditDiff !== null
      ? ""
      : formatPreview(contentPreview);
  const previewIncomplete = Boolean(formattedPreview) && isTruncatedJsonPreview(contentPreview);
  const execPolicyAmendment =
    codexCommand?.execPolicyAmendment && codexCommand.execPolicyAmendment.length > 0
      ? codexCommand.execPolicyAmendment
      : null;
  const execPolicyPrefix = execPolicyAmendment ? JSON.stringify(execPolicyAmendment) : null;
  const acceptedWithExecPolicy =
    isCodexCommandApproval && response?.action === "accept" && response.content?.remember === true;
  const acceptedAllEdits = response?.content?.allow_all_edits === true;
  const acceptedAutoMode =
    response?.action === "accept" && response.content?.allow_auto_mode === true;
  const hasPermissionDirectories = Boolean(permissionDirectories?.length);
  const acceptedDirectories =
    hasPermissionDirectories &&
    response?.action === "accept" &&
    response.content?.allow_directories === true;
  const directoryScope = hasPermissionDirectories ? (
    <div className="flex flex-col gap-1 text-sm">
      <span>{acceptedDirectories ? "Allowed directories:" : "Requested directory access:"}</span>
      <ul className="flex flex-col gap-1">
        {permissionDirectories!.map((directory) => (
          <li key={directory}>
            <code className="font-mono whitespace-pre-wrap break-all">{directory}</code>
          </li>
        ))}
      </ul>
    </div>
  ) : null;
  const acceptedRemember = response?.content?.remember === true;
  const acceptedPersist = response?.["_meta"]?.persist;
  // Persistent "don't ask again" affordance: label by the WebFetch
  // domain when present, else the tool name. Drives the third binary
  // button and the responded-state pill.
  const rememberTarget = rememberScope ? (rememberScope.host ?? rememberScope.tool) : null;
  // Tooltip spelling out the scope — the tool-wide case (no host) is a
  // broad grant (every call to the tool), so make that explicit rather
  // than letting the short button label imply a narrower scope.
  const rememberTitle = rememberScope
    ? rememberScope.host
      ? `Won't ask again for ${rememberScope.host} for the rest of this session`
      : `Won't ask again for any ${rememberScope.tool} call for the rest of this session`
    : undefined;
  const binaryButtons = (
    <fieldset disabled={spaceGuidanceSubmitting} className={cn("min-w-0", APPROVAL_ACTIONS_CLASS)}>
      <KeyboardShortcutTooltip label="Approve" keys={approveKeys}>
        <Button
          size="sm"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitBinary("accept")}
          componentId="approval.approve"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve
        </Button>
      </KeyboardShortcutTooltip>
      {agyPermission?.alwaysAllowPattern && (
        <>
          <CommandPrefixButton
            lead="Allow commands starting with"
            prefix={agyPermission.alwaysAllowPattern}
            trail="for this session"
            onClick={() => submitPersist("session")}
            title={`Ask Antigravity to allow commands starting with “${agyPermission.alwaysAllowPattern}” for this conversation`}
            data-testid="approval-card-agy-session-allow"
            componentId="approval.approve_session_agy"
          />
          <CommandPrefixButton
            lead="Always allow commands starting with"
            prefix={agyPermission.alwaysAllowPattern}
            onClick={() => submitPersist("always")}
            title={`Ask Antigravity to save a rule allowing commands starting with “${agyPermission.alwaysAllowPattern}” for this Omnigent session`}
            data-testid="approval-card-agy-always-allow"
            componentId="approval.approve_always_agy"
          />
        </>
      )}
      {codexPersistModes.includes("session") && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitPersist("session")}
          componentId="approval.approve_session"
        >
          <CheckIcon className="mr-1 size-3.5" />
          {discussionSeat
            ? `Approve for Seat ${discussionSeat.letter}’s session`
            : "Approve for this session"}
        </Button>
      )}
      {codexPersistModes.includes("always") && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitPersist("always")}
          componentId="approval.approve_always"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Always allow
        </Button>
      )}
      {hasPermissionDirectories && (
        <Button
          size="sm"
          variant="outline"
          className={cn("h-auto min-h-8 whitespace-normal text-left", MOBILE_APPROVAL_CHOICE_CLASS)}
          onClick={() => submit(elicitationId, "accept", { allow_directories: true })}
          componentId="approval.approve_directories"
        >
          <CheckIcon className="mr-1 size-3.5 shrink-0" />
          Approve &amp; allow directories for this session
        </Button>
      )}
      {!hasPermissionDirectories && allowAutoMode && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={submitAutoMode}
          title="Approve this request and let Claude review future tool permissions automatically for this session"
          componentId="approval.approve_auto_mode"
        >
          <CheckIcon className="mr-1 size-3.5" />
          {discussionSeat
            ? `Approve & switch Seat ${discussionSeat.letter} to auto mode`
            : "Approve & switch to auto mode"}
        </Button>
      )}
      {!hasPermissionDirectories && allowAllEdits && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={submitAllowAllEdits}
          componentId="approval.approve_allow_edits"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Accept & allow all edits
        </Button>
      )}
      {!hasPermissionDirectories && rememberTarget && (
        <Button
          size="sm"
          variant="outline"
          className={cn(
            "h-auto min-h-8 py-1.5 max-w-full whitespace-normal wrap-anywhere text-left",
            MOBILE_APPROVAL_CHOICE_CLASS,
          )}
          onClick={submitRemember}
          title={rememberTitle}
          data-testid="approval-card-remember"
          componentId="approval.approve_remember"
        >
          <CheckIcon className="mr-1 size-3.5 shrink-0" />
          Approve &amp; don't ask again for {rememberTarget}
        </Button>
      )}
      <KeyboardShortcutTooltip label="Reject" keys={declineKeys}>
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitBinary("decline")}
          componentId="approval.reject"
        >
          <XIcon className="mr-1 size-3.5" />
          Reject
        </Button>
      </KeyboardShortcutTooltip>
      {declineGuidanceControl}
      {declineGuidanceNotice}
      {abortTurn && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_TARGET_CLASS}
          onClick={abortTurn}
          componentId="approval.abort"
          aria-label="Reject & interrupt"
          title="Reject & interrupt"
        >
          <SquareIcon className="mr-1 size-3.5" />
          <span className="max-sm:hidden">Reject &amp; interrupt</span>
          <span className="sm:hidden">Interrupt</span>
        </Button>
      )}
    </fieldset>
  );
  const codexCommandButtons = (
    <fieldset
      disabled={spaceGuidanceSubmitting}
      className={cn("min-w-0 items-center", APPROVAL_ACTIONS_CLASS)}
      data-testid="codex-command-actions"
    >
      <KeyboardShortcutTooltip label="Approve" keys={approveKeys}>
        <Button
          size="sm"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitBinary("accept")}
          componentId="approval.approve_command"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve
        </Button>
      </KeyboardShortcutTooltip>
      {execPolicyPrefix && codexCommand?.requestFingerprint && (
        <CommandPrefixButton
          lead="Approve and remember commands starting with"
          prefix={execPolicyPrefix}
          onClick={submitExecPolicyAmendment}
          title={`Approve and remember commands starting with ${execPolicyPrefix}`}
          componentId="approval.approve_command_remember"
        />
      )}
      <KeyboardShortcutTooltip label="Reject" keys={declineKeys}>
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_APPROVAL_CHOICE_CLASS}
          onClick={() => submitBinary("decline")}
        >
          <XIcon className="mr-1 size-3.5" />
          Reject
        </Button>
      </KeyboardShortcutTooltip>
      {declineGuidanceControl}
      {declineGuidanceNotice}
    </fieldset>
  );

  const requesterLine = requester ? <SubagentRequesterLine {...requester} /> : null;
  const approvalDialogTitle = interfaceText("cardBodyApprovalTitle");
  const terminalAccessCopy = terminalAccess
    ? [
        `Host: ${terminalAccess.hostId}`,
        `Terminal: ${terminalAccess.terminalId}`,
        `Instance: ${terminalAccess.instanceId}`,
        `Owner: ${terminalAccess.owner}`,
        terminalAccess.tier
          ? `Requested access: ${terminalAccess.tier === "read" ? "Read" : "Read & write"}`
          : null,
      ]
        .filter((line): line is string => Boolean(line))
        .join("\n")
    : null;
  const pendingRequestCopy = joinCardCopyParts(
    message,
    terminalAccessCopy,
    agyPermission?.actionDescription,
    agyPermission?.alwaysAllowPattern
      ? "Always allow saves a rule for this Omnigent session. New sessions have separate rules."
      : null,
    effectiveCommandReview !== null ? effectiveCommandReview.command : formattedPreview,
    effectiveCommandReview !== null && cwd ? `cwd: ${cwd}` : null,
    fileEdit ? JSON.stringify(fileEdit.toolInput, null, 2) : null,
    hasPermissionDirectories ? permissionDirectories?.join("\n") : null,
  );
  const hasPendingRequestBody =
    Boolean(message.trim()) ||
    Boolean(terminalAccess) ||
    Boolean(agyPermission?.actionDescription) ||
    Boolean(agyPermission?.alwaysAllowPattern) ||
    effectiveCommandReview !== null ||
    Boolean(cwd) ||
    Boolean(formattedPreview) ||
    Boolean(fileEditDiff && fileEdit) ||
    Boolean(directoryScope);
  const hasPermissionApprovalSignal =
    browserApprovalBlocked ||
    isTerminalAccess ||
    isHostRestart ||
    isExternalUrl ||
    Boolean(
      approvalClass ||
      approvalAdvice ||
      approvalExpiry ||
      approvalBlind ||
      triage ||
      reviewerReason ||
      nativeDelivery ||
      fileEdit ||
      codexCommand ||
      hasPermissionDirectories ||
      agyPermission ||
      allowAllEdits ||
      allowAutoMode ||
      rememberScope ||
      codexPersistModes.length > 0,
    ) ||
    /permission|approval/i.test(phase) ||
    /permission|approval/i.test(policyName) ||
    phase === "pre_tool_use" ||
    phase === "tool_call";
  const isOrdinaryQuestionBody =
    !hasPermissionApprovalSignal && (discussionAsk || isSchemaForm || isMultiChoice);

  if (status === "pending" && nativeDelivery && nativeDelivery.state !== "ready") {
    const unconfirmed = nativeDelivery.state === "unconfirmed";
    return (
      <Alert
        data-testid="approval-card"
        data-state={nativeDelivery.state}
        className={cn("flex flex-col gap-2", className)}
      >
        <AlertTitle className="flex min-w-0 flex-wrap items-center gap-2 gap-y-0.5 text-ui [&>svg]:shrink-0">
          <ClockIcon className="size-4 text-muted-foreground" />
          <span className="min-w-0 wrap-anywhere">
            {unconfirmed ? "Approval delivery unconfirmed" : "Waiting for Kiro to confirm"}
          </span>
        </AlertTitle>
        <AlertDescription className="flex flex-col gap-2 text-sm">
          {requesterLine}
          <span>
            {unconfirmed
              ? "Kiro hasn't confirmed your decision. The previous attempt may still be pending."
              : "This request stays pending until Kiro confirms your decision."}
          </span>
          {(formattedPreview || (fileEditDiff && fileEdit)) && (
            <CollapsibleCardBody
              size="compact"
              dialogTitle={approvalDialogTitle}
              copyText={joinCardCopyParts(
                formattedPreview,
                fileEdit ? JSON.stringify(fileEdit.toolInput, null, 2) : null,
              )}
            >
              <div className="flex flex-col gap-2">
                {formattedPreview && (
                  <pre className="max-h-64 max-w-full min-w-0 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words wrap-anywhere">
                    {formattedPreview}
                  </pre>
                )}
                {fileEditDiff && fileEdit && (
                  <FileEditApproval diff={fileEditDiff} toolInput={fileEdit.toolInput} />
                )}
              </div>
            </CollapsibleCardBody>
          )}
          {unconfirmed && nativeDelivery.action && (
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                onClick={() => submit(elicitationId, nativeDelivery.action!, undefined)}
                componentId="approval.retry_delivery"
              >
                Retry sending {nativeDelivery.action === "accept" ? "approval" : "rejection"}
              </Button>
            </div>
          )}
        </AlertDescription>
      </Alert>
    );
  }

  if (status === "responded" && response) {
    // A timed-out prompt leaves no card: the turn was stopped, the
    // block stays in the store, and the persisted notice line stands
    // in for what the card would have said.
    if (response.reason === "timed_out" && !targetSessionId) return null;
    const autoResolved = response.action === "auto_resolved";
    const promptExpired =
      autoResolved && (response.reason === "unanswered" || response.reason === "timed_out");
    const accepted = response.action === "accept";
    if (
      inChat &&
      asyncKind === "question" &&
      accepted &&
      askPayload?.questions.length &&
      !approvalBlind &&
      approvalClass?.code !== "C4" &&
      !response.answeredBy &&
      !requester &&
      !showSource
    ) {
      return (
        <AnsweredQuestionCard
          key={elicitationId}
          payload={askPayload}
          fromReceipt={typeof response["_meta"]?.detachedReceiptId === "string"}
          context={context ?? askPayload.context}
          answers={response.content}
        />
      );
    }

    // Distinguish three responded sub-states:
    //   1. AskUserQuestion submitted → "Submitted" + summary
    //   2. Single option chosen → "Selected: <label>"
    //   3. Auto-resolved / generic accept / decline
    //
    // For AskUserQuestion the ``content`` IS the answers map
    // (flat ``{[question]: answer}``) — matches MCP's
    // ElicitResult.content shape.
    const submittedAnswers =
      accepted &&
      (isAskUserQuestion || isSchemaForm) &&
      response.content &&
      Object.keys(response.content).length > 0
        ? response.content
        : null;
    const selectedAnswer =
      accepted &&
      !isAskUserQuestion &&
      response.content &&
      typeof response.content.answer === "string"
        ? (response.content.answer as string)
        : null;
    const showAnswerFallback =
      response["_meta"]?.answerFallback === true && submittedAnswers !== null;
    // Plan rejections can carry the feedback the user typed into the
    // card; echo it on the responded pill so the chat shows WHY the
    // plan went back for revision.
    const planRejectionFeedback =
      isExitPlanMode &&
      response.action === "decline" &&
      typeof response.content?.feedback === "string" &&
      response.content.feedback
        ? response.content.feedback
        : null;

    let icon = <XIcon className="size-4 text-destructive" />;
    let label = isExitPlanMode ? "Plan rejected" : "Rejected";
    if (response.reason === "carried") {
      icon = <InfoIcon className="size-4 text-muted-foreground" />;
      label = interfaceText("questionCarried");
    } else if (promptExpired) {
      // The server cleared the prompt because the hook stopped waiting
      // before anyone answered (a severed poll never re-parked, the ask
      // timed out). Nothing was decided, so say so and tell the user how
      // to get the agent moving again instead of implying an answer.
      icon = <ClockIcon className="size-4 text-muted-foreground" />;
      label = "Prompt expired";
    } else if (autoResolved) {
      // Verdict unknown here; explain the neutral pill.
      icon = (
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="inline-flex" aria-label={AUTO_RESOLVED_DETAIL}>
              <InfoIcon className="size-4 text-muted-foreground" />
            </span>
          </TooltipTrigger>
          <TooltipContent className="max-w-72">{AUTO_RESOLVED_DETAIL}</TooltipContent>
        </Tooltip>
      );
      label = nativeDelivery ? "Resolved in Kiro" : "Resolved elsewhere";
    } else if (discussionAsk && !accepted) {
      icon = <ClockIcon className="size-4 text-muted-foreground" />;
      label = "稍后决定 · 可在讨论中回答";
    } else if (response.action === "cancel") {
      icon = <InfoIcon className="size-4 text-muted-foreground" />;
      label = response["_meta"]?.interrupt === true ? "Interrupted" : "Cancelled";
    } else if (submittedAnswers !== null) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Submitted";
    } else if (selectedAnswer !== null) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Selected";
    } else if (acceptedWithExecPolicy) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved and remembered";
    } else if (acceptedDirectories) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved · directory access for this session";
    } else if (acceptedAutoMode) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved · auto mode";
    } else if (acceptedAllEdits) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = isExitPlanMode ? "Plan approved · auto mode" : "Approved · auto-accepting edits";
    } else if (acceptedRemember) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = rememberTarget
        ? `Approved · won't ask again for ${rememberTarget}`
        : "Approved · won't ask again";
    } else if (
      phase === "agy_permission" &&
      (acceptedPersist === "session" || acceptedPersist === "always")
    ) {
      icon = <InfoIcon className="size-4 text-muted-foreground" />;
      label = acceptedPersist === "session" ? "Session allow requested" : "Always allow requested";
    } else if (acceptedPersist === "session") {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved for this session";
    } else if (acceptedPersist === "always") {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Always allowed";
    } else if (accepted) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = isExitPlanMode ? "Plan approved" : "Approved";
    }
    const answerer = response?.answeredBy;
    if (answerer) {
      label = interfaceText(
        accepted
          ? "approvalAnsweredApprove"
          : response?.action === "decline"
            ? "approvalAnsweredReject"
            : "approvalAnsweredResolve",
        { name: answerer.title || interfaceText("approvalParentSessionLower") },
      );
    }

    // The gating message ("Claude wants to call **AskUserQuestion**") is
    // written in pending tense. On a question or plan card the ask has
    // already happened and the user answered it, so echoing it reads as
    // if the prompt were still outstanding — the answers below and the
    // verdict label already say what happened. The pending card omits it
    // for the same reason: purposeful content instead of the raw ask.
    const showGatingMessage =
      !isCodexCommandApproval &&
      !isAskUserQuestion &&
      !isExitPlanMode &&
      !isSchemaForm &&
      !isMultiChoice;
    const hasBody =
      showSource ||
      requesterLine !== null ||
      showGatingMessage ||
      isCodexCommandApproval ||
      showAnswerFallback ||
      planRejectionFeedback !== null ||
      promptExpired;

    return (
      <Alert
        data-testid="approval-card"
        data-state="responded"
        className={cn("flex flex-col gap-1 border-muted", className)}
      >
        <AlertTitle className="flex min-w-0 flex-wrap items-center gap-2 gap-y-0.5 text-ui [&>svg]:shrink-0">
          {icon}
          <span className="min-w-0 wrap-anywhere">{label}</span>
          {policyLabel && (
            <span className="min-w-0 wrap-anywhere text-muted-foreground text-sm">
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
            {showSource && source && (
              <ElicitationSourceLine source={source} ancestorSessionId={sourceAncestorId} />
            )}
            {requesterLine}
            {(isCodexCommandApproval || showGatingMessage || acceptedDirectories) && (
              <CollapsibleCardBody
                size="compact"
                dialogTitle={approvalDialogTitle}
                copyText={
                  isCodexCommandApproval
                    ? joinCardCopyParts(
                        codexCommand.reason,
                        codexCommand.command,
                        codexCommand.cwd ? `cwd: ${codexCommand.cwd}` : null,
                        acceptedWithExecPolicy && execPolicyPrefix
                          ? `Remembered command prefix: ${execPolicyPrefix}`
                          : null,
                      )
                    : joinCardCopyParts(
                        showGatingMessage ? message : null,
                        showGatingMessage ? agyPermission?.actionDescription : null,
                        acceptedDirectories && permissionDirectories?.length
                          ? permissionDirectories.join("\n")
                          : null,
                      )
                }
              >
                <div className="flex flex-col gap-1">
                  {isCodexCommandApproval ? (
                    <>
                      {codexCommand.reason && <span>{codexCommand.reason}</span>}
                      <pre className="max-h-64 max-w-full min-w-0 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap wrap-anywhere">
                        {codexCommand.command}
                      </pre>
                      {codexCommand.cwd && (
                        <span className="min-w-0 wrap-anywhere">
                          <span className="text-muted-foreground">cwd: </span>
                          <code className="rounded bg-muted px-1 py-0.5 font-mono text-sm wrap-anywhere">
                            {codexCommand.cwd}
                          </code>
                        </span>
                      )}
                      {acceptedWithExecPolicy && execPolicyPrefix && (
                        <span>
                          Remembered command prefix:{" "}
                          <code className="inline-block max-h-64 overflow-y-auto break-all rounded bg-muted px-1 align-top font-mono text-sm">
                            {execPolicyPrefix}
                          </code>
                        </span>
                      )}
                    </>
                  ) : showGatingMessage ? (
                    <>
                      <ElicitationMessage message={message} className="whitespace-pre-line" />
                      {agyPermission?.actionDescription && (
                        <span
                          className="text-sm text-muted-foreground"
                          data-testid="agy-action-description"
                        >
                          {agyPermission.actionDescription}
                        </span>
                      )}
                    </>
                  ) : null}
                  {acceptedDirectories && directoryScope}
                </div>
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
                        {secretQuestions.has(question) ? (
                          "[redacted]"
                        ) : (
                          <SubmittedAnswer answer={raw} />
                        )}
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
        {guidanceOutcome}
      </Alert>
    );
  }

  const adviceOnlyReason = () => {
    switch (liveTriage?.delegationReason) {
      case "decline_guidance_unavailable":
        return interfaceText("approvalParentNoGuidance");
      case "single_use_unavailable":
        return interfaceText("approvalParentNoOnce");
      case "high_risk_override":
        return interfaceText("approvalParentHighRisk");
      case "truncated_command":
        return interfaceText("approvalParentTruncated");
      default:
        return interfaceText(
          waitingForParent ? "approvalWaitingParent" : "approvalParentCanRecommend",
        );
    }
  };

  const userOnlyReason =
    triage?.state === "user_only"
      ? interfaceText("approvalUserOnlyReason")
      : !blind && triage?.state === "unanswered"
        ? triage.mode === "note_only"
          ? adviceOnlyReason()
          : interfaceText("approvalParentIncomplete")
        : null;

  const classLabelMap = {
    C1: interfaceText("approvalClassC1"),
    C2: interfaceText("approvalClassC2"),
    C3: interfaceText("approvalClassC3"),
    C4: interfaceText("approvalClassC4"),
    C5: interfaceText("approvalClassC5"),
  } as const;
  const classBadgeTone =
    approvalClass?.code === "C4" || approvalClass?.code === "C5"
      ? "bg-red-500/10 text-red-700 dark:text-red-300 border-red-500/30"
      : approvalClass?.code === "C2" || approvalClass?.code === "C3"
        ? "bg-amber-500/10 text-amber-800 dark:text-amber-300 border-amber-500/30"
        : "bg-muted text-muted-foreground border-border";
  const expiryActionLabel =
    approvalExpiry?.timeoutAction === "approve"
      ? interfaceText("approvalExpiryApprove")
      : approvalExpiry?.timeoutAction === "keep_waiting"
        ? interfaceText("approvalExpiryKeepWaiting")
        : interfaceText("approvalExpiryDeny");
  const windowLabel =
    approvalExpiry?.windowLabel ||
    (typeof approvalExpiry?.timeoutS === "number"
      ? `${Math.max(1, Math.round(approvalExpiry.timeoutS / 60))}m`
      : null);
  const adviceOff = approvalAdvice?.source === "off" || approvalAdvice?.status === "off";
  const passed = triage?.state === "passed" && !blind ? triage : null;
  const adviceText = approvalAdvice?.explanation?.trim()
    ? approvalAdvice.explanation
    : approvalAdvice?.reason?.trim()
      ? approvalAdvice.reason
      : null;
  const hasResult = approvalAdvice?.status === "ready" || approvalAdvice?.status === "fallback";
  // A handoff and its structured advice can each contain only part of the result.
  const parentResult =
    passed && approvalAdvice?.source === "mother" && hasResult ? approvalAdvice : null;
  const parentNote = passed?.note?.trim() ? passed.note : parentResult ? adviceText : null;
  const parentRecommendation = passed?.recommend ?? parentResult?.recommendation;
  const emptyAdviceResult = Boolean(hasResult && !adviceText && !approvalAdvice?.recommendation);
  const suppressMotherLoading =
    approvalAdvice?.source === "mother" &&
    approvalAdvice.status === "loading" &&
    (!waitingForParent || triage?.state === "unanswered");
  const showStructuredAdvice =
    !blind &&
    !adviceOff &&
    Boolean(approvalAdvice) &&
    !parentResult &&
    !emptyAdviceResult &&
    !suppressMotherLoading;
  const missingAdvice =
    !parentNote &&
    !parentRecommendation &&
    ((!approvalAdvice && (Boolean(approvalClass) || asyncKind === "approval") && !reviewerReason) ||
      emptyAdviceResult);
  const hideLegacyReviewerReason =
    showStructuredAdvice &&
    approvalAdvice?.source === "model" &&
    Boolean(adviceText) &&
    Boolean(reviewerReason) &&
    adviceText === reviewerReason;
  const adviceSourceLabel =
    approvalAdvice?.source === "mother"
      ? interfaceText("approvalAdviceSourceMother")
      : approvalAdvice?.source === "model"
        ? interfaceText("approvalAdviceSourceModel")
        : interfaceText("approvalAdviceSourceSelf");

  const created =
    typeof createdAtS === "number" && createdAtS > 0 ? new Date(createdAtS * 1000) : null;
  const showAge = created && Number.isFinite(created.getTime());

  // Pending state.
  const card = (
    <Alert
      data-testid="approval-card"
      data-state="pending"
      data-async-kind={asyncKind ?? undefined}
      className={cn("flex flex-col gap-2 py-3 px-4", className)}
    >
      {discussionSeat && (
        <div className="space-y-1 text-xs [overflow-wrap:anywhere]">
          <strong className="text-amber-700 dark:text-amber-300">
            Seat {discussionSeat.letter} · {discussionSeat.title}
          </strong>
          <p className="text-muted-foreground">
            等待批准也计时。会话级授权将更改席位 {discussionSeat.letter} 的会话权限。
          </p>
        </div>
      )}
      {(approvalClass || approvalExpiry || showAge) && (
        <div
          className="@container flex flex-wrap items-center gap-1.5"
          data-testid="approval-card-policy-stamps"
        >
          {approvalClass && (
            <span
              data-testid="approval-card-class-badge"
              className={cn(
                "inline-flex items-center rounded-full border px-2 py-0.5 text-xs font-medium",
                classBadgeTone,
              )}
            >
              {classLabelMap[approvalClass.code]}
            </span>
          )}
          {approvalExpiry && (
            <span
              data-testid="approval-card-expiry-badge"
              className="order-last @lg:order-none inline-flex items-center gap-1 rounded-full border border-border bg-muted/60 px-2 py-0.5 text-xs text-muted-foreground"
            >
              <ClockIcon className="size-3" aria-hidden="true" />
              <span>
                {windowLabel
                  ? `${interfaceText("approvalExpiryBadge", { window: windowLabel })} · ${expiryActionLabel}`
                  : expiryActionLabel}
              </span>
            </span>
          )}
          {showAge && <CardAge created={created} />}
        </div>
      )}
      {blind && (
        <div
          data-testid="approval-card-blind-banner"
          role="note"
          className="flex items-center gap-1.5 rounded-md border border-border bg-muted/60 px-2.5 py-1.5 text-xs text-muted-foreground"
        >
          <ShieldAlertIcon className="size-3.5 shrink-0" aria-hidden="true" />
          <span>{interfaceText("approvalBlindNotice")}</span>
        </div>
      )}
      {!blind && (adviceOff || missingAdvice) && (
        <p role="note" className="text-xs text-muted-foreground">
          {interfaceText(adviceOff ? "approvalAdviceOff" : "approvalAdviceUnavailable")}
        </p>
      )}
      {passed && (
        <div className="space-y-1 text-sm" role="note">
          <p className="font-medium">{interfaceText("approvalParentPassed")}</p>
          {parentNote && (
            <CollapsibleCardBody
              size="compact"
              dialogTitle={interfaceText("cardBodyParentNoteTitle")}
              copyText={parentNote}
            >
              <p className="break-words whitespace-pre-wrap">{parentNote}</p>
            </CollapsibleCardBody>
          )}
          <div className="flex flex-wrap items-center gap-1.5">
            {parentRecommendation && (
              <span className="inline-flex rounded bg-muted px-2 py-1 text-xs font-medium">
                {interfaceText(
                  parentRecommendation === "approve"
                    ? "approvalParentRecommendsApprove"
                    : "approvalParentRecommendsReject",
                )}
              </span>
            )}
            {parentResult?.status === "fallback" && (
              <span className="text-xs text-muted-foreground">
                {interfaceText("approvalAdviceFallbackNote")}
              </span>
            )}
            {parentNote && !parentRecommendation && (
              <span className="text-xs text-muted-foreground">
                {interfaceText("approvalAdviceExplanationOnly")}
              </span>
            )}
            {approvalAdvice?.c4Redacted && !showStructuredAdvice && (
              <span className="inline-flex rounded bg-amber-500/10 px-2 py-0.5 text-xs text-amber-800 dark:text-amber-300">
                {interfaceText("approvalAdviceC4Redacted")}
              </span>
            )}
          </div>
        </div>
      )}
      {!blind && !showStructuredAdvice && !passed && approvalAdvice?.c4Redacted && (
        <span className="text-xs text-amber-800 dark:text-amber-300">
          {interfaceText("approvalAdviceC4Redacted")}
        </span>
      )}
      {showStructuredAdvice && approvalAdvice && (
        <div
          data-testid="approval-card-advice"
          role="note"
          className="space-y-1 rounded-md border border-border/70 bg-muted/50 px-2.5 py-2 text-sm"
        >
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="font-medium text-muted-foreground">{adviceSourceLabel}</span>
            {approvalAdvice.source === "model" && approvalAdvice.model && (
              <span className="text-muted-foreground">· {approvalAdvice.model}</span>
            )}
            {approvalAdvice.recommendation && (
              <span
                className={cn(
                  "rounded px-1.5 py-0.5 font-medium",
                  approvalAdvice.recommendation === "approve"
                    ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                    : "bg-red-500/15 text-red-700 dark:text-red-300",
                )}
              >
                {approvalAdvice.recommendation === "approve"
                  ? interfaceText("approvalAdviceRecommendApprove")
                  : interfaceText("approvalAdviceRecommendDecline")}
              </span>
            )}
            {hasResult && adviceText && !approvalAdvice.recommendation && (
              <span className="text-muted-foreground">
                {interfaceText("approvalAdviceExplanationOnly")}
              </span>
            )}
            {approvalAdvice.status === "fallback" && (
              <span className="text-muted-foreground">
                · {interfaceText("approvalAdviceFallbackNote")}
              </span>
            )}
            {approvalAdvice.c4Redacted && (
              <span className="rounded bg-amber-500/10 px-1.5 py-0.5 text-amber-800 dark:text-amber-300">
                {interfaceText("approvalAdviceC4Redacted")}
              </span>
            )}
          </div>
          {approvalAdvice.status === "awaiting_self" && (
            <p className="text-xs text-muted-foreground">
              {interfaceText("approvalAdviceAwaitingSelf")}
            </p>
          )}
          {approvalAdvice.status === "loading" && (
            <p className="text-xs text-muted-foreground">
              {interfaceText(
                approvalAdvice.source === "mother"
                  ? "approvalWaitingParent"
                  : "approvalAdviceLoading",
              )}
            </p>
          )}
          {hasResult && adviceText && (
            <p className="break-words whitespace-pre-wrap text-foreground">{adviceText}</p>
          )}
          {approvalAdvice.status === "unavailable" && (
            <p className="text-xs text-muted-foreground">
              {approvalAdvice.reason
                ? `${interfaceText("approvalAdviceUnavailable")}: ${approvalAdvice.reason}`
                : interfaceText("approvalAdviceUnavailable")}
            </p>
          )}
        </div>
      )}
      {userOnlyReason && (
        <div className="space-y-1 text-sm" role="note">
          <p className="font-medium">{interfaceText("approvalOnlyYou")}</p>
          <p className="text-muted-foreground">{userOnlyReason}</p>
        </div>
      )}
      {!blind && reviewerReason && !hideLegacyReviewerReason && (
        <div
          data-testid="approval-card-reviewer-reason"
          role="note"
          className="flex flex-col gap-1 rounded-md bg-muted/60 px-2.5 py-1.5 text-sm text-foreground"
        >
          <span className="font-medium text-muted-foreground">
            {interfaceText("reviewerCardNoteLabel")}{" "}
          </span>
          <CollapsibleCardBody
            size="compact"
            dialogTitle={interfaceText("cardBodyReviewerNoteTitle")}
            copyText={reviewerReason}
          >
            <span className="break-words whitespace-pre-wrap">{reviewerReason}</span>
          </CollapsibleCardBody>
        </div>
      )}
      <AlertTitle className="flex min-w-0 flex-wrap items-center gap-2 gap-y-0.5 text-ui [&>svg]:shrink-0">
        {isCodexCommandApproval ? (
          <TerminalIcon className="size-4 text-yellow-600 dark:text-yellow-400" />
        ) : isExitPlanMode ? (
          <ClipboardListIcon className="size-4 text-yellow-600 dark:text-yellow-400" />
        ) : (
          <MessageCircleQuestionMark className="size-4 text-yellow-600 dark:text-yellow-400" />
        )}
        <span className="min-w-0 wrap-anywhere">
          {isTerminalAccess
            ? "Root terminal access"
            : isCodexCommandApproval
              ? "Command approval"
              : isExitPlanMode
                ? "Plan review"
                : isAskUserQuestion
                  ? askUserQuestionTitle
                  : isMultiChoice
                    ? "Choose an option"
                    : "Approval required"}
        </span>
        {policyLabel && !isAskUserQuestion && !isExitPlanMode && (
          <span className="min-w-0 wrap-anywhere text-muted-foreground text-sm">
            · {policyLabel}
          </span>
        )}
        {showPhase && !isMultiChoice && !isAskUserQuestion && !isExitPlanMode && (
          <span className="min-w-0 wrap-anywhere text-muted-foreground text-sm">({phase})</span>
        )}
        {asyncKind && (
          <span
            data-testid="approval-card-async-pill"
            className="rounded-full bg-muted px-1.5 py-0.5 text-xs text-muted-foreground"
          >
            Async{approvalRef ? ` · #${approvalRef}` : ""}
          </span>
        )}
      </AlertTitle>
      <AlertDescription className="flex flex-col gap-2">
        {showSource && source && (
          <ElicitationSourceLine source={source} ancestorSessionId={sourceAncestorId} />
        )}
        {requesterLine}
        {isExitPlanMode ? (
          <>
            <span>Claude finished planning and wants to proceed.</span>
            <ExitPlanModeReview
              plan={planMarkdown}
              onAcceptAuto={submitAllowAllEdits}
              onAccept={() => submitBinary("accept")}
              onReject={submitPlanRejection}
              onAbort={abortTurn}
              acceptKeys={approveKeys}
            />
          </>
        ) : isAskUserQuestion ? (
          <AskUserQuestionForm
            key={`${elicitationId}:${askQuestionsKey}`}
            elicitationId={elicitationId}
            interactionId={interactionId}
            questions={askPayload.questions}
            onSubmit={submitAnswers}
            onReject={(submission) =>
              submission
                ? submit(elicitationId, "decline", undefined, undefined, submission)
                : submitBinary("decline")
            }
            context={context ?? askPayload.context}
            onAbort={abortTurn}
            asyncTarget={
              asyncKind === "question"
                ? {
                    sessionId:
                      targetSessionId ??
                      cardSessionId ??
                      scopedConversationId ??
                      useChatStore.getState().conversationId ??
                      "",
                    cardId: elicitationId,
                    allowNewFiles: allowNewQuestionFiles,
                  }
                : undefined
            }
            codeBlockActions={inChat && asyncKind === "question"}
            keyboardActive={keyboardActive}
          />
        ) : isCodexCommandApproval ? (
          <>
            <CollapsibleCardBody
              data-testid="approval-card-body"
              size="tall"
              dialogTitle={approvalDialogTitle}
              copyText={joinCardCopyParts(
                "Codex wants to run this command.",
                codexCommand.reason,
                codexCommand.command,
                codexCommand.cwd ? `cwd: ${codexCommand.cwd}` : null,
              )}
            >
              <div className="flex flex-col gap-2">
                <span>Codex wants to run this command.</span>
                {codexCommand.reason && (
                  <span className="text-foreground">{codexCommand.reason}</span>
                )}
                <CommandReviewBlock
                  resetKey={`${elicitationId}:${codexCommand.command ?? ""}`}
                  review={{
                    command: codexCommand.command ?? "",
                    status:
                      codexCommand.command && codexCommand.command.trim() ? "complete" : "missing",
                    fields: [],
                    sandboxDisabled: false,
                    requestTruncated: false,
                  }}
                />
                {codexCommand.cwd && (
                  <span className="min-w-0 text-sm wrap-anywhere">
                    cwd:{" "}
                    <code className="rounded bg-muted px-1 py-0.5 font-mono wrap-anywhere">
                      {codexCommand.cwd}
                    </code>
                  </span>
                )}
              </div>
            </CollapsibleCardBody>
            {guidanceOutcome ?? (guidanceReadbackUnavailable ? null : codexCommandButtons)}
          </>
        ) : (
          <>
            {hasPendingRequestBody && (
              <CollapsibleCardBody
                data-testid="approval-card-body"
                size={isOrdinaryQuestionBody ? "question" : "tall"}
                dialogTitle={
                  isOrdinaryQuestionBody
                    ? interfaceText("cardBodyQuestionContextTitle")
                    : approvalDialogTitle
                }
                copyText={pendingRequestCopy}
              >
                <div className="flex flex-col gap-2">
                  {message.trim() && (
                    <ElicitationMessage message={message} className="whitespace-pre-line" />
                  )}
                  {terminalAccess && (
                    <dl
                      className="grid min-w-0 max-w-full grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm"
                      data-testid="terminal-access-details"
                    >
                      <dt>Host</dt>
                      <dd className="break-all">{terminalAccess.hostId}</dd>
                      <dt>Terminal</dt>
                      <dd className="break-all">{terminalAccess.terminalId}</dd>
                      <dt>Instance</dt>
                      <dd className="break-all">{terminalAccess.instanceId}</dd>
                      <dt>Owner</dt>
                      <dd className="break-all">{terminalAccess.owner}</dd>
                      {terminalAccess.tier && (
                        <>
                          <dt>Requested access</dt>
                          <dd>{terminalAccess.tier === "read" ? "Read" : "Read & write"}</dd>
                        </>
                      )}
                    </dl>
                  )}
                  {agyPermission?.actionDescription && (
                    <span
                      className="text-sm text-muted-foreground"
                      data-testid="agy-action-description"
                    >
                      {agyPermission.actionDescription}
                    </span>
                  )}
                  {agyPermission?.alwaysAllowPattern && (
                    <span className="text-sm text-muted-foreground">
                      Always allow saves a rule for this Omnigent session. New sessions have
                      separate rules.
                    </span>
                  )}
                  {effectiveCommandReview !== null ? (
                    <>
                      <CommandReviewBlock
                        resetKey={`${elicitationId}:${effectiveCommandReview.status}:${effectiveCommandReview.command}`}
                        review={effectiveCommandReview}
                      />
                      {cwd && (
                        <span
                          className="min-w-0 text-sm wrap-anywhere"
                          data-testid="approval-card-cwd"
                        >
                          <span className="text-muted-foreground">cwd: </span>
                          <code className="rounded bg-muted px-1 py-0.5 font-mono break-all wrap-anywhere">
                            {cwd}
                          </code>
                        </span>
                      )}
                    </>
                  ) : (
                    formattedPreview && (
                      <>
                        {previewIncomplete && (
                          <p
                            role="note"
                            data-testid="approval-card-preview-incomplete"
                            className="flex items-start gap-1.5 rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-300"
                          >
                            <TriangleAlertIcon
                              className="mt-0.5 size-3.5 shrink-0"
                              aria-hidden="true"
                            />
                            <span>{interfaceText("approvalPreviewIncompleteNotice")}</span>
                          </p>
                        )}
                        <pre className="max-h-64 max-w-full min-w-0 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words wrap-anywhere">
                          {formattedPreview}
                        </pre>
                      </>
                    )
                  )}
                  {fileEditDiff && fileEdit && (
                    <FileEditApproval diff={fileEditDiff} toolInput={fileEdit.toolInput} />
                  )}
                  {directoryScope}
                </div>
              </CollapsibleCardBody>
            )}
            {browserApprovalBlocked ? (
              <p className="text-sm text-muted-foreground">
                {interfaceText("browserApprovalUnavailable")}
              </p>
            ) : isTerminalAccess ? (
              <TerminalAccessActions
                request={terminalAccess}
                sessionId={cardSessionId ?? targetSessionId ?? scopedConversationId}
                onApprove={() => submitBinary("accept")}
                onReject={() => submitBinary("decline")}
              />
            ) : isExternalUrl ? (
              <div className={cn("flex flex-wrap gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}>
                <Button size="sm" className={MOBILE_CHOICE_CLASS} asChild>
                  <a href={url!} target="_blank" rel="noopener noreferrer">
                    <ExternalLinkIcon className="mr-1 size-3.5" />
                    Open approval page
                  </a>
                </Button>
              </div>
            ) : discussionAsk && isSchemaForm ? (
              <DiscussionAsk
                key={elicitationId}
                options={schemaOptions(requestedSchema)}
                onAnswer={(answer) => submitSchemaAnswers({ ...answer })}
                onDismiss={() => submitBinary("decline")}
              />
            ) : isSchemaForm ? (
              <ElicitationSchemaForm
                fields={schemaFormFields}
                onSubmit={submitSchemaAnswers}
                onReject={() => submitBinary("decline")}
              />
            ) : isMultiChoice ? (
              <div
                className={cn("flex flex-wrap gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}
                data-testid="approval-card-options"
              >
                {optionLabels.map((optLabel) => (
                  <Button
                    key={optLabel}
                    size="sm"
                    variant="outline"
                    className={cn(
                      "h-auto min-h-8 py-1.5 max-w-full whitespace-normal wrap-anywhere text-left",
                      MOBILE_CHOICE_CLASS,
                    )}
                    onClick={() => submitOption(optLabel)}
                  >
                    {optLabel}
                  </Button>
                ))}
              </div>
            ) : (
              (guidanceOutcome ?? (guidanceReadbackUnavailable ? null : binaryButtons))
            )}
          </>
        )}
      </AlertDescription>
    </Alert>
  );
  if (!blind && triage?.state === "offered") {
    return (
      <details data-testid="approval-offer" className="min-w-0">
        <summary className="cursor-pointer rounded-md border border-border p-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
          <ClockIcon className="mr-2 inline size-4 text-muted-foreground" />
          <ParentApprovalName sessionId={triage.rootSessionId} />
          {interfaceText("approvalParentHandlingSuffix")}
          <span className="mt-0.5 block pl-6 text-muted-foreground">
            {interfaceText("approvalNoActionNeeded")}
          </span>
        </summary>
        <div className="mt-2">{card}</div>
      </details>
    );
  }
  return card;
}

/**
 * Render an elicitation ``RenderItem`` as an ``ApprovalCard``. The prop
 * mapping lives here, in one place, so the two callers stay in sync:
 * ``BlockRenderer`` (inline in the message stream) and ``ChatPage``'s
 * pinned tray (pending cards lifted above the composer). Pass ``onSubmit``
 * to route the verdict somewhere other than the active chat store.
 */
export function ElicitationCard({
  item,
  onSubmit,
  keyboardActive,
}: {
  item: Extract<RenderItem, { kind: "elicitation" }>;
  onSubmit?: SubmitApprovalFn;
  /** Whether keys pressed outside the card drive its question form. */
  keyboardActive?: boolean;
}) {
  // A sub-agent's prompt is mirrored into its ancestors' streams with
  // ``targetSessionId`` naming the sub-agent that asked.
  const conversationId = useScopedConversationId();
  const requester =
    item.targetSessionId && conversationId && item.targetSessionId !== conversationId
      ? { sessionId: item.targetSessionId, ancestorSessionId: conversationId }
      : null;
  return (
    <ApprovalCard
      inChat
      elicitationId={item.elicitationId}
      interactionId={item.interactionId}
      cardSessionId={conversationId ?? undefined}
      triage={item.triage}
      reviewerReason={item.reviewerReason}
      approvalClass={item.approvalClass}
      approvalAdvice={item.approvalAdvice}
      approvalExpiry={item.approvalExpiry}
      createdAtS={item.createdAtS}
      approvalBlind={item.approvalBlind}
      declineGuidanceFingerprint={item.declineGuidanceFingerprint}
      declineGuidanceStructured={item.declineGuidanceStructured}
      targetSessionId={item.targetSessionId}
      nativeDelivery={item.nativeDelivery}
      message={item.message}
      phase={item.phase}
      policyName={item.policyName}
      terminalAccess={item.terminalAccess}
      contentPreview={item.contentPreview}
      requestedSchema={item.requestedSchema}
      url={item.url}
      status={item.status}
      response={item.response}
      askUserQuestion={item.askUserQuestion}
      exitPlanMode={item.exitPlanMode}
      fileEdit={item.fileEdit}
      codexCommand={item.codexCommand}
      allowAllEdits={item.allowAllEdits}
      interruptible={item.interruptible}
      allowAutoMode={item.allowAutoMode}
      permissionDirectories={item.permissionDirectories}
      rememberScope={item.rememberScope}
      codexPersistModes={item.codexPersistModes}
      asyncKind={item.asyncKind}
      context={item.context}
      approvalRef={item.approvalRef}
      source={item.source}
      toolName={item.toolName}
      cwd={item.cwd}
      commandReview={item.commandReview}
      agyPermission={item.agyPermission}
      onSubmit={onSubmit}
      requester={requester}
      keyboardActive={keyboardActive}
    />
  );
}
