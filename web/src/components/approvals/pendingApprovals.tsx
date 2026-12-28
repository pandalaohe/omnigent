// Prompts waiting on the viewer across their sessions, and answering them: the Inbox's cards and
// a space's pending-input popover share these, so an answer from either updates both at once.

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { type QueryClient, useQueries, useQueryClient, type Query } from "@tanstack/react-query";

import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import type { DeclineGuidanceReadback } from "@/components/blocks/DeclineGuidance";
import type { Conversation } from "@/hooks/useConversations";
import { captureQuestionDraftAck } from "@/lib/askUserQuestionDrafts";
import { captureIdentityFence, subscribeIdentity } from "@/lib/identity";
import {
  collectInboxItems,
  isBlindApprovalParams,
  pendingApprovalCount,
  type InboxItem,
  type InboxSource,
} from "@/lib/inbox";
import {
  acknowledgeLocalElicitationResolution,
  affectedSessionIds,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
} from "@/lib/localElicitationResolutions";
import { isEditorLevel } from "@/lib/permissionsApi";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { ApiError, approve, getSession } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";

/**
 * Refetch a session's prompt snapshot now, cancelling a read already in flight so it cannot
 * overwrite the newer answer with a stale one.
 */
function refetchPendingSnapshot(queryClient: QueryClient, sessionId: string): void {
  const queryKey = ["inbox-elicitations", sessionId];
  void queryClient
    .cancelQueries({ queryKey })
    .then(() => queryClient.invalidateQueries({ queryKey }));
}

/** An optimistic verdict, mirroring the chat store's flip until the server drops the prompt. */
export interface ApprovalVerdict {
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
  requestKey: string;
  identityIsCurrent?: () => boolean;
}

type RespondedMap = Record<string, ApprovalVerdict>;

function approvalRequestKey(item: InboxItem): string {
  return JSON.stringify([
    item.row.id,
    item.resolveSessionId,
    item.elicitation.elicitationId,
    item.elicitation.nativeDelivery?.attempt,
    item.elicitation.codexCommand?.requestFingerprint,
    item.elicitation.declineGuidanceFingerprint,
  ]);
}

function guidanceDecisionKey(item: InboxItem): string {
  return JSON.stringify([
    item.resolveSessionId,
    item.elicitation.elicitationId,
    item.elicitation.declineGuidanceFingerprint,
  ]);
}

function canEditGuidanceRow(row: Conversation): boolean {
  return (
    !row.archived &&
    isEditorLevel(row.permission_level) &&
    readOnlyReasonForSessionLabels(null, row) === null
  );
}

interface GuidanceSubmission {
  state: "submitting" | "ambiguous" | "submitted";
  identityIsCurrent: () => boolean;
  sourceRowId: string;
  sessionId: string;
  elicitationId: string;
  fingerprint: string;
  expiresAt?: number | null;
  surfaceKey?: string | null;
  accessLost: boolean;
}

interface GuidanceSurface {
  surfaceKey: string | null;
  rows: readonly Conversation[];
  itemsBySession?: Readonly<Record<string, readonly InboxItem[]>>;
}

function isBlindElicitation(elicitation: InboxItem["elicitation"]): boolean {
  return (
    Boolean(elicitation.approvalBlind) ||
    elicitation.approvalAdvice?.source === "blind" ||
    elicitation.approvalAdvice?.status === "blind"
  );
}

function canSubmitGuidance(item: InboxItem): boolean {
  const { elicitation } = item;
  const expiresAt = elicitation.approvalExpiry?.expiresAt;
  return (
    canEditGuidanceRow(item.row) &&
    (item.row.pending_approval_ids?.includes(elicitation.elicitationId) ?? true) &&
    elicitation.asyncKind === "approval" &&
    !elicitation.nativeDelivery &&
    !isBlindElicitation(elicitation) &&
    elicitation.triage?.state !== "offered" &&
    (expiresAt == null || expiresAt * 1000 > Date.now())
  );
}

function hasInFlightApprovalAdvice(events: Record<string, unknown>[] | undefined): boolean {
  if (!events?.length) return false;
  const nowMs = Date.now();
  return events.some((event) => {
    const params = event.params as Record<string, unknown> | undefined;
    if (!params || isBlindApprovalParams(params)) return false;
    const advice = params.approval_advice as { status?: unknown } | undefined;
    if (advice?.status !== "loading" && advice?.status !== "awaiting_self") return false;
    const expiry = params.approval_expiry as { expires_at?: unknown } | undefined;
    return !(
      typeof expiry?.expires_at === "number" &&
      Number.isFinite(expiry.expires_at) &&
      nowMs >= expiry.expires_at * 1000
    );
  });
}

/**
 * The pending prompts of `rows`, newest first: one snapshot fetch per row that reports pending
 * prompts. The count and the pending revision ride in the query key. The revision changes on every
 * park and resolve, so a prompt answered and re-asked inside one stream tick (the count reads the
 * same both times) still refetches the snapshot. A server without the revision falls back to the
 * count and `updated_at`. A row dropping to zero falls out.
 */
export function usePendingApprovalItems(rows: Conversation[], { enabled = true } = {}) {
  const pendingRows = enabled ? rows.filter((row) => pendingApprovalCount(row) > 0) : [];
  const snapshotQueries = useQueries({
    queries: pendingRows.map((row) => ({
      queryKey: [
        "inbox-elicitations",
        row.id,
        pendingApprovalCount(row),
        row.pending_elicitations_revision ?? null,
        row.updated_at,
        ...(row.pending_elicitation_key ? [row.pending_elicitation_key] : []),
      ],
      queryFn: () => getSession(row.id),
      retry: 1,
      // A row that leaves the waiting set drops its snapshot at once: its next prompt can repeat
      // this key, and a cached snapshot would show the answered prompt again.
      gcTime: 0,
      // The count and snapshot can disagree briefly while a native request re-parks.
      refetchInterval: (query: Query<Session>) =>
        query.state.data?.pendingElicitations?.length === 0 ||
        (query.state.data &&
          row.pending_approval_ids?.some(
            (id) =>
              !query.state.data?.pendingElicitations?.some((event) => {
                const params = event.params as Record<string, unknown> | undefined;
                const triage = params?.triage as { state?: unknown } | undefined;
                return (
                  event.elicitation_id === id &&
                  (triage?.state !== "offered" || isBlindApprovalParams(params))
                );
              }),
          )) ||
        hasInFlightApprovalAdvice(query.state.data?.pendingElicitations) ||
        query.state.data?.pendingElicitations?.some((event) => {
          const params = event.params as Record<string, unknown> | undefined;
          return params?.native_delivery !== undefined;
        })
          ? 1000
          : false,
    })),
  });
  const sources: InboxSource[] = [];
  pendingRows.forEach((row, i) => {
    const snapshot = snapshotQueries[i]?.data;
    if (snapshot) sources.push({ row, pendingElicitations: snapshot.pendingElicitations ?? [] });
  });
  return { items: collectInboxItems(sources), sources, snapshotQueries };
}

/**
 * Optimistically resolves prompts, rolling back failures and dropping verdicts a newer native
 * delivery attempt superseded when `snapshotVersionKey` changes.
 */
export function useApprovalVerdicts(
  items: InboxItem[],
  snapshotVersionKey: string,
  surface?: GuidanceSurface,
) {
  const queryClient = useQueryClient();
  const [responded, setResponded] = useState<RespondedMap>({});
  const visibleItems = useRef(items);
  visibleItems.current = items;
  const currentSurface = useRef(surface);
  currentSurface.current = surface;
  const pendingSubmissions = useRef(new Map<string, ApprovalVerdict>());
  // The Space frame owns these markers through popover closes. They contain
  // request identities and outcomes only. Draft text stays in the editor.
  const guidanceSubmissions = useRef(new Map<string, GuidanceSubmission>());
  const [, setGuidanceRevision] = useState(0);
  useEffect(
    () =>
      subscribeIdentity(() => {
        let changed = false;
        for (const [key, submission] of guidanceSubmissions.current) {
          if (submission.identityIsCurrent()) continue;
          guidanceSubmissions.current.delete(key);
          changed = true;
        }
        if (changed) setGuidanceRevision((revision) => revision + 1);
      }),
    [],
  );
  useEffect(
    () =>
      queryClient.getQueryCache().subscribe(({ query }) => {
        const [kind, id] = query.queryKey;
        if (
          kind === "session" &&
          [...guidanceSubmissions.current.values()].some(
            (submission) => id === submission.sourceRowId || id === submission.sessionId,
          )
        )
          setGuidanceRevision((revision) => revision + 1);
      }),
    [queryClient],
  );

  const currentGuidanceRequest = (key: string) =>
    visibleItems.current.some(
      (current) => approvalRequestKey(current) === key && canSubmitGuidance(current),
    );

  const canReadGuidance = (submission: GuidanceSubmission) => {
    const rows = currentSurface.current?.rows ?? visibleItems.current.map(({ row }) => row);
    const source = rows.find((row) => row.id === submission.sourceRowId);
    const target = rows.find((row) => row.id === submission.sessionId);
    const targetItems = currentSurface.current?.itemsBySession?.[submission.sessionId] ?? [];
    const sourceItems = currentSurface.current?.itemsBySession?.[submission.sourceRowId] ?? [];
    return (
      submission.identityIsCurrent() &&
      source !== undefined &&
      canEditGuidanceRow(source) &&
      (target === undefined || canEditGuidanceRow(target)) &&
      (submission.expiresAt == null || submission.expiresAt * 1000 > Date.now()) &&
      ![...visibleItems.current, ...targetItems, ...sourceItems].some(
        ({ elicitation, resolveSessionId }) =>
          resolveSessionId === submission.sessionId &&
          elicitation.elicitationId === submission.elicitationId &&
          (isBlindElicitation(elicitation) || elicitation.triage?.state === "offered"),
      ) &&
      [submission.sourceRowId, submission.sessionId].every((id) => {
        const session = queryClient.getQueryData<Session>(["session", id]);
        return (
          session === undefined ||
          (!session.archived &&
            isEditorLevel(session.permissionLevel) &&
            readOnlyReasonForSessionLabels(session, null) === null)
        );
      })
    );
  };
  const isCurrentGuidance = (key: string, submission: GuidanceSubmission) =>
    guidanceSubmissions.current.get(key) === submission && canReadGuidance(submission);
  useLayoutEffect(() => {
    for (const submission of guidanceSubmissions.current.values()) {
      if (
        submission.state !== "submitted" &&
        !submission.accessLost &&
        !canReadGuidance(submission)
      ) {
        submission.accessLost = true;
      }
    }
  });

  const guidanceFor = (item: InboxItem): DeclineGuidanceReadback | undefined => {
    const key = guidanceDecisionKey(item);
    const submission = guidanceSubmissions.current.get(key);
    if (!submission?.identityIsCurrent()) return undefined;
    const requestKey = approvalRequestKey(item);
    const isCurrent = () =>
      surface?.surfaceKey === currentSurface.current?.surfaceKey &&
      isCurrentGuidance(key, submission) &&
      currentGuidanceRequest(requestKey);
    return {
      state: submission.state,
      keepEditor:
        !submission.accessLost &&
        submission.surfaceKey === surface?.surfaceKey &&
        submission.sourceRowId === item.row.id,
      isCurrent,
      restorePending:
        submission.state === "ambiguous" && !submission.accessLost && isCurrent()
          ? () => {
              if (submission.accessLost || !isCurrent()) return false;
              guidanceSubmissions.current.delete(key);
              setGuidanceRevision((revision) => revision + 1);
              return true;
            }
          : undefined,
    };
  };
  // A completed/withdrawn card is no longer actionable. Its status stays in
  // the host UI while the originating row and viewer still allow readback.
  const inlineGuidance = new Set(
    items.filter(canSubmitGuidance).map((item) => guidanceDecisionKey(item)),
  );
  const detachedGuidance = [...guidanceSubmissions.current].flatMap(([key, submission]) => {
    if (
      submission.state === "submitted" ||
      inlineGuidance.has(key) ||
      !isCurrentGuidance(key, submission)
    )
      return [];
    return [
      {
        key,
        sourceRowId: submission.sourceRowId,
        state: submission.state,
        sessionId: submission.sessionId,
        elicitationId: submission.elicitationId,
        fingerprint: submission.fingerprint,
        isCurrent: () => !document.hidden && isCurrentGuidance(key, submission),
      },
    ];
  });

  // A newer delivery attempt supersedes optimistic sending, even if the
  // old POST is still in flight. Other prompts retain their refresh behavior.
  const isFirstRender = useRef(true);
  useEffect(() => {
    // Skip the first render — there are no stale verdicts yet.
    if (isFirstRender.current) {
      isFirstRender.current = false;
      return;
    }
    setResponded((prev) => {
      if (Object.keys(prev).length === 0) return prev;
      const stale = items
        .filter((item) => {
          const { elicitation } = item;
          const verdict = prev[elicitation.elicitationId];
          return (
            verdict &&
            (verdict.requestKey !== approvalRequestKey(item) ||
              (!elicitation.nativeDelivery &&
                !pendingSubmissions.current.has(elicitation.elicitationId)))
          );
        })
        .map(({ elicitation }) => elicitation.elicitationId);
      if (stale.length === 0) return prev;
      return Object.fromEntries(Object.entries(prev).filter(([id]) => !stale.includes(id)));
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshotVersionKey]);

  /** The optimistic verdict for the prompt's current delivery attempt, if any. */
  const verdictFor = (item: InboxItem): ApprovalVerdict | undefined => {
    const optimistic = responded[item.elicitation.elicitationId];
    return optimistic?.requestKey === approvalRequestKey(item) &&
      (optimistic.identityIsCurrent?.() ?? true)
      ? optimistic
      : undefined;
  };

  const makeSubmit = (item: InboxItem): SubmitApprovalFn => {
    return async (elicitationId, action, content, meta, question) => {
      const requestKey = approvalRequestKey(item);
      const decisionKey = guidanceDecisionKey(item);
      const previous = pendingSubmissions.current.get(elicitationId);
      if (
        (previous?.requestKey === requestKey && (previous.identityIsCurrent?.() ?? true)) ||
        guidanceSubmissions.current.get(decisionKey)?.identityIsCurrent()
      )
        return false;
      const { elicitation } = item;
      const guidance =
        action === "decline" &&
        (content?.decline_guidance_version === 1 || content?.decline_guidance_version === 2);
      if (
        guidance &&
        (elicitationId !== elicitation.elicitationId ||
          !elicitation.declineGuidanceFingerprint ||
          surface?.surfaceKey !== currentSurface.current?.surfaceKey ||
          !currentGuidanceRequest(requestKey) ||
          content?.request_fingerprint !== elicitation.declineGuidanceFingerprint)
      )
        return false;

      const fingerprint = elicitation.declineGuidanceFingerprint;
      const guidanceSubmission =
        guidance && fingerprint
          ? {
              state: "submitting" as const,
              identityIsCurrent: captureIdentityFence(),
              sourceRowId: item.row.id,
              sessionId: item.resolveSessionId,
              elicitationId,
              fingerprint,
              expiresAt: elicitation.approvalExpiry?.expiresAt,
              surfaceKey: currentSurface.current?.surfaceKey,
              accessLost: false,
            }
          : undefined;
      const acknowledgeDraft =
        question?.acknowledgeDraft ??
        captureQuestionDraftAck(
          item.elicitation.interactionId ?? elicitationId,
          question?.revision,
        );
      const verdict: ApprovalVerdict = {
        action,
        requestKey,
        ...(guidanceSubmission ? { identityIsCurrent: guidanceSubmission.identityIsCurrent } : {}),
        ...(content === undefined || guidance ? {} : { content }),
        ...(meta === undefined ? {} : { _meta: meta }),
      };
      if (guidanceSubmission) {
        if (!canReadGuidance(guidanceSubmission)) return false;
        guidanceSubmissions.current.set(decisionKey, guidanceSubmission);
        setGuidanceRevision((revision) => revision + 1);
      }
      pendingSubmissions.current.set(elicitationId, verdict);
      const settleGuidance = (state: "ambiguous" | "submitted") => {
        if (
          guidanceSubmission?.identityIsCurrent() &&
          guidanceSubmissions.current.get(decisionKey) === guidanceSubmission
        ) {
          guidanceSubmissions.current.set(decisionKey, { ...guidanceSubmission, state });
          setGuidanceRevision((revision) => revision + 1);
        }
      };
      const refresh = () => {
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        refetchPendingSnapshot(queryClient, item.row.id);
        if (guidance && item.resolveSessionId !== item.row.id)
          refetchPendingSnapshot(queryClient, item.resolveSessionId);
      };
      const beginResolution = () =>
        beginLocalElicitationResolution(
          elicitationId,
          affectedSessionIds(
            [item.row.id, item.resolveSessionId],
            (knownSessionId) =>
              queryClient.getQueryData<Session>(["session", knownSessionId])?.parentSessionId,
          ),
          { nativeDelivery: Boolean(elicitation.nativeDelivery) },
        );
      // A guided rejection keeps its editor mounted until the server accepts it.
      const holdToken = guidance ? undefined : beginResolution();
      const asyncQuestion = elicitation.asyncKind === "question";
      if (!guidance && !asyncQuestion)
        setResponded((prev) => ({ ...prev, [elicitationId]: verdict }));

      try {
        const ack = await approve(item.resolveSessionId, elicitationId, {
          action,
          ...(content === undefined ? {} : { content }),
          ...(meta === undefined ? {} : { _meta: meta }),
          ...(question ? { revision: question.revision } : {}),
        });
        settleGuidance("submitted");
        if (guidanceSubmission?.identityIsCurrent()) refresh();
        if (pendingSubmissions.current.get(elicitationId) !== verdict) return false;
        if (
          guidanceSubmission &&
          (guidanceSubmission.accessLost ||
            guidanceSubmission.surfaceKey !== currentSurface.current?.surfaceKey ||
            !canReadGuidance(guidanceSubmission) ||
            !currentGuidanceRequest(requestKey))
        )
          return false;
        if (guidance || asyncQuestion)
          setResponded((prev) => ({ ...prev, [elicitationId]: verdict }));
        acknowledgeLocalElicitationResolution(elicitationId, holdToken ?? beginResolution());
        if (!guidance) await acknowledgeDraft(ack);
        if (!guidance) refresh();
        return true;
      } catch (error) {
        const ambiguous =
          guidance &&
          (!(error instanceof ApiError) ||
            (error.code !== "approval_not_submitted" &&
              ![400, 401, 403, 422].includes(error.status)));
        if (ambiguous) settleGuidance("ambiguous");
        if (pendingSubmissions.current.get(elicitationId) !== verdict) return false;
        if (holdToken !== undefined) {
          cancelLocalElicitationResolution(elicitationId, holdToken);
          setResponded((prev) => {
            if (prev[elicitationId] !== verdict) return prev;
            const { [elicitationId]: _respondedVerdict, ...pendingVerdicts } = prev;
            return pendingVerdicts;
          });
        }
        if (guidanceSubmission?.identityIsCurrent()) {
          refresh();
          if (ambiguous) throw error;
        }
        return false;
      } finally {
        if (pendingSubmissions.current.get(elicitationId) === verdict)
          pendingSubmissions.current.delete(elicitationId);
        if (
          guidanceSubmission &&
          guidanceSubmissions.current.get(decisionKey) === guidanceSubmission
        ) {
          guidanceSubmissions.current.delete(decisionKey);
          setGuidanceRevision((revision) => revision + 1);
        }
      }
    };
  };

  return { verdictFor, guidanceFor, detachedGuidance, makeSubmit };
}

/** The session's own approval card for one pending prompt, answered through `onSubmit`. */
export function PendingApprovalCard({
  item,
  verdict,
  guidanceReadback,
  onSubmit,
  className,
}: {
  item: InboxItem;
  verdict: ApprovalVerdict | undefined;
  guidanceReadback?: DeclineGuidanceReadback;
  onSubmit: SubmitApprovalFn;
  className?: string;
}) {
  const mirrored = item.resolveSessionId !== item.row.id;
  return (
    <ApprovalCard
      elicitationId={item.elicitation.elicitationId}
      interactionId={item.elicitation.interactionId}
      triage={item.elicitation.triage}
      reviewerReason={item.elicitation.reviewerReason}
      approvalClass={item.elicitation.approvalClass}
      approvalAdvice={item.elicitation.approvalAdvice}
      approvalExpiry={item.elicitation.approvalExpiry}
      createdAtS={item.elicitation.createdAtS}
      approvalBlind={isBlindElicitation(item.elicitation)}
      declineGuidanceFingerprint={item.elicitation.declineGuidanceFingerprint}
      declineGuidanceStructured={item.elicitation.declineGuidanceStructured}
      guidanceReadOnly={!canEditGuidanceRow(item.row)}
      guidanceReadback={guidanceReadback}
      targetSessionId={item.elicitation.targetSessionId}
      source={item.elicitation.source}
      terminalAccess={item.elicitation.terminalAccess}
      message={item.elicitation.message}
      phase={item.elicitation.phase}
      policyName={item.elicitation.policyName}
      contentPreview={item.elicitation.contentPreview}
      requestedSchema={item.elicitation.requestedSchema}
      url={item.elicitation.url}
      nativeDelivery={
        verdict && item.elicitation.nativeDelivery
          ? {
              ...item.elicitation.nativeDelivery,
              state: "sending",
              action: verdict.action,
            }
          : item.elicitation.nativeDelivery
      }
      status={verdict && !item.elicitation.nativeDelivery ? "responded" : "pending"}
      response={verdict ?? null}
      askUserQuestion={item.elicitation.askUserQuestion}
      exitPlanMode={item.elicitation.exitPlanMode}
      fileEdit={item.elicitation.fileEdit}
      codexCommand={item.elicitation.codexCommand}
      allowAllEdits={item.elicitation.allowAllEdits}
      allowAutoMode={item.elicitation.allowAutoMode}
      permissionDirectories={item.elicitation.permissionDirectories}
      rememberScope={item.elicitation.rememberScope}
      codexPersistModes={item.elicitation.codexPersistModes}
      agyPermission={item.elicitation.agyPermission}
      toolName={item.elicitation.toolName}
      cwd={item.elicitation.cwd}
      commandReview={item.elicitation.commandReview}
      asyncKind={item.elicitation.asyncKind}
      allowNewQuestionFiles={!mirrored}
      cardSessionId={item.resolveSessionId}
      onSubmit={onSubmit}
      requester={
        mirrored ? { sessionId: item.resolveSessionId, ancestorSessionId: item.row.id } : null
      }
      className={className}
    />
  );
}
