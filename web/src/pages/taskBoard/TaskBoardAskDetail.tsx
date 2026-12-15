import { useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { ExternalLinkIcon } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { boardExitProps } from "@/lib/boardFrame";
import { MESSAGE_QUERY_PARAM } from "@/lib/messageDeepLink";
import { useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import type { TimelineTarget } from "./TaskBoardTimeline";
import { useBoardReadScope } from "./taskBoardRead";
import {
  formatOutcomeLabel,
  formatReasonLabel,
  formatStatusLabel,
  invalidateDigestQueries,
  reopenAsk,
  shelveAsk,
  updateAskLink,
  useAskDetail,
  type AskDetailResponse,
  type DigestStatus,
  type ProjectDigestResponse,
} from "./taskBoardDigestApi";
import { formatDate, t } from "./taskBoardText";

function formatShortTs(iso: string | null | undefined): string {
  if (!iso) return "";
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return iso;
  return formatDate(ms, {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

function statusPillClass(status: DigestStatus): string {
  if (status === "awaiting_acceptance") return "tb-ov-pill tone-wait";
  if (status === "needs_you") return "tb-ov-pill tone-stall";
  if (status === "running") return "tb-ov-pill tone-run";
  if (status === "done") return "tb-ov-pill tone-done";
  return "tb-ov-pill tone-idle";
}

function findCachedProjectionStatus(
  queryClient: QueryClient,
  scope: string,
  ask: AskDetailResponse,
): { status: DigestStatus; reason: string | null } | null {
  const askUpdatedAt = Date.parse(ask.updated_at);
  const queries = queryClient
    .getQueryCache()
    .findAll({
      queryKey: ["taskBoard", "progress", "project", scope, ask.project_key, ""],
    })
    .filter((query) => {
      if (query.state.status !== "success" || query.state.isInvalidated) return false;
      const payload = query.state.data as ProjectDigestResponse | undefined;
      if (!payload || payload.project_key !== ask.project_key) return false;
      if (!Number.isFinite(askUpdatedAt)) return true;
      const payloadAsOf = Date.parse(payload.as_of);
      return Number.isFinite(payloadAsOf) && payloadAsOf >= askUpdatedAt;
    })
    .sort((a, b) => {
      const ta = Date.parse((a.state.data as ProjectDigestResponse).as_of);
      const tb = Date.parse((b.state.data as ProjectDigestResponse).as_of);
      return (Number.isFinite(tb) ? tb : 0) - (Number.isFinite(ta) ? ta : 0);
    });

  let fallbackDay: { status: DigestStatus; reason: string | null } | null = null;
  for (const query of queries) {
    const payload = query.state.data as ProjectDigestResponse;
    for (const card of [...payload.waiting_you.items, ...payload.in_progress.items]) {
      if (card.ask_id !== ask.ask_id) continue;
      // Live pending offers and closed asks are already resolved authoritatively above.
      if (card.status === "awaiting_acceptance" || card.status === "done") continue;
      const reason =
        card.status === "not_moving"
          ? formatReasonLabel(card.reason_code, card.blocker_title, card.reason_text)
          : card.reason_text || null;
      return { status: card.status, reason };
    }
    if (!fallbackDay) {
      const group = payload.recent_24h.groups.find((entry) => entry.ask_id === ask.ask_id);
      if (group && group.status !== "awaiting_acceptance" && group.status !== "done") {
        fallbackDay = {
          status: group.status,
          reason:
            group.status === "not_moving"
              ? formatReasonLabel(group.reason_code, null, group.reason_text)
              : group.reason_text || null,
        };
      }
    }
  }
  return fallbackDay;
}

function resolveAskStatusDisplay(
  queryClient: QueryClient,
  scope: string,
  ask: AskDetailResponse,
  confirmedCount: number,
): { label: string; className: string; reason: string | null } | null {
  if (ask.shelved_at) {
    return {
      label: formatStatusLabel("shelved"),
      className: statusPillClass("shelved"),
      reason: null,
    };
  }
  const offers = ask.offers ?? [];
  if (ask.closed_at) {
    const decided = offers.find(
      (offer) => offer.state === "accepted" || offer.state === "auto_accepted",
    );
    return {
      label: formatStatusLabel("done"),
      className: statusPillClass("done"),
      reason: decided
        ? formatOutcomeLabel(decided.state as "accepted" | "auto_accepted", null)
        : null,
    };
  }
  const hasPendingOffer = offers.some(
    (offer) =>
      offer.state === "pending" &&
      (offer.expires_at === null || Date.parse(offer.expires_at) > Date.now()),
  );
  if (hasPendingOffer) {
    return {
      label: formatStatusLabel("awaiting_acceptance"),
      className: statusPillClass("awaiting_acceptance"),
      reason: null,
    };
  }
  const cached = findCachedProjectionStatus(queryClient, scope, ask);
  if (cached) {
    return {
      label: formatStatusLabel(cached.status),
      className: statusPillClass(cached.status),
      reason: cached.reason,
    };
  }
  if (confirmedCount === 0) {
    return {
      label: formatStatusLabel("not_moving"),
      className: statusPillClass("not_moving"),
      reason: t("digest.reason.unassigned"),
    };
  }
  return null;
}

export function TaskBoardAskDetail({
  askId,
  onSelectTask,
  onSelectSession,
  onClose: _onClose,
}: {
  askId: string;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectSession: (sessionId: string) => void;
  onClose?: () => void;
}) {
  const queryClient = useQueryClient();
  const scope = useBoardReadScope();
  const rebasePath = useRebasePath();
  const query = useAskDetail(askId);
  const [busy, setBusy] = useState(false);

  if (query.isPending && !query.data) {
    return <Spinner aria-label={t("board.loading")} />;
  }

  if (query.isError || !query.data) {
    return (
      <div role="alert" className="tb-read-error">
        <span>{t("digest.ask.loadFailed")}</span>
        <Button size="sm" variant="ghost" onClick={() => void query.refetch()}>
          {t("board.retry")}
        </Button>
      </div>
    );
  }

  const ask = query.data;
  const confirmedLinks = (ask.links ?? []).filter((lnk) => lnk.link_state === "confirmed");
  const offers = ask.offers ?? [];
  const isClosed = Boolean(ask.closed_at);
  const isShelved = Boolean(ask.shelved_at);
  const statusDisplay = resolveAskStatusDisplay(queryClient, scope, ask, confirmedLinks.length);
  const originMessageHref =
    ask.origin_session_id && ask.origin_message_id
      ? getShareableAppLink(
          `/c/${encodeURIComponent(ask.origin_session_id)}`,
          rebasePath,
          new URLSearchParams({ [MESSAGE_QUERY_PARAM]: ask.origin_message_id }),
        )
      : null;

  async function mutate(fn: () => Promise<unknown>, toastKey: string) {
    if (busy) return;
    setBusy(true);
    try {
      await fn();
      await invalidateDigestQueries(queryClient);
      toast.success(t(toastKey));
    } catch {
      toast.error(t("digest.actions.failedToast"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className="flex min-w-0 flex-col gap-3 p-1"
      aria-label={`${t("digest.ask.panelTitle")}: ${ask.title}`}
    >
      <header className="flex flex-col gap-1 border-b border-border pb-2">
        <div className="flex items-start justify-between gap-2">
          <h3 className="text-sm font-semibold">{ask.title}</h3>
          {statusDisplay && <span className={statusDisplay.className}>{statusDisplay.label}</span>}
        </div>
        {statusDisplay?.reason && (
          <p className="text-xs text-muted-foreground">{statusDisplay.reason}</p>
        )}
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {originMessageHref && (
            <a
              {...boardExitProps()}
              href={originMessageHref}
              className="tb-ov-link inline-flex items-center gap-1 p-0"
            >
              <span>{t("digest.ask.openOrigin")}</span>
              <ExternalLinkIcon className="size-3" aria-hidden="true" />
            </a>
          )}
          {ask.origin_session_id && (
            <button
              type="button"
              className="tb-ov-link p-0"
              onClick={() => onSelectSession(ask.origin_session_id!)}
            >
              {t("card.openSession")}
            </button>
          )}
        </div>
      </header>

      {ask.quote && (
        <div className="flex flex-col gap-1">
          <strong className="text-xs text-muted-foreground">{t("digest.ask.quote")}</strong>
          <blockquote className="rounded-md border border-border bg-muted/40 p-2 text-xs whitespace-pre-wrap">
            {ask.quote}
          </blockquote>
        </div>
      )}

      {ask.summary_text && (
        <div className="flex flex-col gap-1">
          <strong className="text-xs text-muted-foreground">{t("digest.ask.summary")}</strong>
          <p className="text-xs">{ask.summary_text}</p>
        </div>
      )}

      <div className="flex flex-col gap-1.5">
        <strong className="text-xs text-muted-foreground">{t("digest.ask.linkedItems")}</strong>
        {confirmedLinks.length === 0 ? (
          <p className="text-xs text-muted-foreground">{t("digest.ask.noLinkedItems")}</p>
        ) : (
          <ul className="flex flex-col gap-1">
            {confirmedLinks.map((lnk) => (
              <li
                key={lnk.ref}
                className="flex items-center justify-between gap-2 rounded border border-border px-2 py-1 text-xs"
              >
                <button
                  type="button"
                  className="tb-ov-link min-w-0 truncate p-0 text-left"
                  onClick={() => onSelectTask({ source: lnk.source_id, uid: lnk.uid })}
                >
                  {lnk.ref}
                </button>
                <button
                  type="button"
                  className="tb-ov-btn"
                  disabled={busy}
                  onClick={() =>
                    void mutate(
                      () =>
                        updateAskLink(ask.ask_id, {
                          source_id: lnk.source_id,
                          uid: lnk.uid,
                          action: "unlink",
                        }),
                      "digest.related.updatedToast",
                    )
                  }
                >
                  {t("digest.ask.unlink")}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="flex flex-col gap-1.5">
        <strong className="text-xs text-muted-foreground">{t("digest.ask.offers")}</strong>
        {offers.length === 0 ? (
          <p className="text-xs text-muted-foreground">{t("digest.ask.noOffers")}</p>
        ) : (
          <ul className="flex flex-col gap-1">
            {offers.map((offer) => (
              <li
                key={`${offer.source_id}:${offer.offer_id}`}
                className="flex flex-col gap-0.5 rounded border border-border p-2 text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium">
                    {formatOutcomeLabel(
                      offer.state === "accepted" || offer.state === "auto_accepted"
                        ? offer.state
                        : null,
                      offer.state,
                    )}
                  </span>
                  <span className="text-muted-foreground">{formatShortTs(offer.offered_at)}</span>
                </div>
                {offer.delivery_summary && <p>{offer.delivery_summary}</p>}
                {offer.feedback_text && (
                  <p className="text-muted-foreground">{offer.feedback_text}</p>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>

      <footer className="flex flex-wrap gap-2 border-t border-border pt-2">
        {!isClosed && (
          <button
            type="button"
            className="tb-ov-btn"
            disabled={busy}
            onClick={() =>
              void mutate(
                () => shelveAsk(ask.ask_id, !isShelved),
                isShelved ? "digest.actions.restoredToast" : "digest.actions.shelvedToast",
              )
            }
          >
            {t(isShelved ? "digest.actions.unshelve" : "digest.actions.shelve")}
          </button>
        )}
        {isClosed && (
          <button
            type="button"
            className="tb-ov-btn"
            disabled={busy}
            onClick={() => void mutate(() => reopenAsk(ask.ask_id), "digest.actions.reopenedToast")}
          >
            {t("digest.actions.reopen")}
          </button>
        )}
      </footer>
    </section>
  );
}
