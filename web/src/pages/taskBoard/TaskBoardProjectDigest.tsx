import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { RefreshCwIcon, SettingsIcon } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { boardExitProps } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import { boardSessionLink } from "./TaskBoardActions";
import type { BoardTask } from "./taskBoardData";
import { readBoardJson } from "./taskBoardRead";
import { patchAttentionItem, patchNativeTask, taskRef } from "./taskAttentionApi";
import type { TimelineTarget } from "./TaskBoardTimeline";
import {
  DigestApiError,
  confirmAskGroup,
  formatOutcomeLabel,
  formatReasonLabel,
  formatRemainingAcceptance,
  formatStatusLabel,
  invalidateDigestQueries,
  isOfferUndoable,
  offerSourceId,
  offerUndoDurationMs,
  reopenAsk,
  respondAcceptanceOffer,
  runOrganizerNow,
  shelveAsk,
  undoAcceptanceOffer,
  updateAskLink,
  useProjectDigest,
  type AcceptanceOfferDto,
  type DigestAskCardDto,
  type DigestPossibleRelatedItem,
} from "./taskBoardDigestApi";
import { formatDate, formatNumber, t } from "./taskBoardText";
import "./taskBoardDigest.css";

function useIsPhoneDigest(): boolean {
  const [phone, setPhone] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(max-width: 639px)").matches
      : false,
  );
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(max-width: 639px)");
    const update = () => setPhone(mq.matches);
    update();
    mq.addEventListener("change", update);
    return () => mq.removeEventListener("change", update);
  }, []);
  return phone;
}

function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return iso;
  return formatDate(ms, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
}

function formatShortDateTime(iso: string | null | undefined): string {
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

function statusBadgeClass(status: DigestAskCardDto["status"]): string {
  if (status === "awaiting_acceptance") return "tb-ov-pill tone-wait";
  if (status === "needs_you") return "tb-ov-pill tone-stall";
  if (status === "running") return "tb-ov-pill tone-run";
  if (status === "done") return "tb-ov-pill tone-done";
  return "tb-ov-pill tone-idle";
}

function SectionPager({
  hasPrev,
  hasNext,
  pageNumber,
  onPrev,
  onNext,
}: {
  hasPrev: boolean;
  hasNext: boolean;
  pageNumber: number;
  onPrev: () => void;
  onNext: () => void;
}) {
  if (!hasPrev && !hasNext) return null;
  return (
    <div className="tb-dg-pager" role="group" aria-label={t("pager.title")}>
      <button
        type="button"
        className="tb-dg-pager-btn"
        aria-label={t("pager.previous")}
        disabled={!hasPrev}
        onClick={onPrev}
      >
        {t("digest.pager.prev")}
      </button>
      <span className="tb-dg-pager-cur">
        {t("digest.pager.range", { page: formatNumber(pageNumber) })}
      </span>
      <button
        type="button"
        className="tb-dg-pager-btn"
        aria-label={t("pager.next")}
        disabled={!hasNext}
        onClick={onNext}
      >
        {t("digest.pager.next")}
      </button>
    </div>
  );
}

export function TaskBoardProjectDigest({
  projectKey,
  projects,
  onChangeProject,
  onOpenLibrary,
  onOpenOrganizerSettings,
  onSelectTask,
  onSelectAsk,
  onSelectSession,
}: {
  projectKey: string;
  projects: { key: string; name: string }[];
  onChangeProject: (key: string) => void;
  onOpenLibrary: (projectKey: string) => void;
  onOpenOrganizerSettings: () => void;
  onSelectTask: (ref: TimelineTarget) => void;
  onSelectAsk: (askId: string) => void;
  onSelectSession: (sessionId: string) => void;
}) {
  const queryClient = useQueryClient();
  const isPhone = useIsPhoneDigest();
  const pageSize = isPhone ? 4 : 7;

  const [day, setDay] = useState<string | null>(null);
  const [waitStack, setWaitStack] = useState<string[]>([]);
  const [dayStack, setDayStack] = useState<string[]>([]);
  const [openStack, setOpenStack] = useState<string[]>([]);
  const [doneStack, setDoneStack] = useState<string[]>([]);
  const [shelvedOpen, setShelvedOpen] = useState(false);

  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [rejectingOfferId, setRejectingOfferId] = useState<string | null>(null);
  const [rejectFeedback, setRejectFeedback] = useState("");
  const [rejectError, setRejectError] = useState<string | null>(null);
  const [groupTitleDrafts, setGroupTitleDrafts] = useState<Record<string, string>>({});
  const [organizing, setOrganizing] = useState(false);
  const [organizeStatus, setOrganizeStatus] = useState<{ tone: "ok" | "err"; text: string } | null>(
    null,
  );

  useEffect(() => {
    setDay(null);
    setWaitStack([]);
    setDayStack([]);
    setOpenStack([]);
    setDoneStack([]);
    setShelvedOpen(false);
    setRejectingOfferId(null);
    setRejectFeedback("");
    setRejectError(null);
    setOrganizeStatus(null);
  }, [projectKey]);

  const digestQuery = useProjectDigest({
    project: projectKey,
    day,
    waitCursor: waitStack.at(-1) ?? null,
    dayCursor: dayStack.at(-1) ?? null,
    openCursor: openStack.at(-1) ?? null,
    doneCursor: doneStack.at(-1) ?? null,
    shelvedOpen,
    inProgressLimit: 5,
    pageSize,
  });

  const data = digestQuery.data;

  async function withBusy(key: string, fn: () => Promise<void>) {
    if (busyKey) return;
    setBusyKey(key);
    try {
      await fn();
    } finally {
      setBusyKey(null);
    }
  }

  function openCardTarget(card: {
    ask_id?: string | null;
    source?: string | null;
    uid?: string | null;
    items?: { source: string; uid: string }[];
  }) {
    if (card.ask_id) {
      onSelectAsk(card.ask_id);
      return;
    }
    const targetSource = card.source ?? card.items?.[0]?.source;
    const targetUid = card.uid ?? card.items?.[0]?.uid;
    if (targetSource && targetUid) {
      onSelectTask({ source: targetSource, uid: targetUid });
    }
  }

  async function handleAccept(offer: AcceptanceOfferDto) {
    await withBusy(`accept:${offer.offer_id}`, async () => {
      try {
        const res = await respondAcceptanceOffer(offer.offer_id, {
          decision: "accept",
          source: offer.source,
          expected_rev: offer.responded_rev,
        });
        if (res.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        const duration = offerUndoDurationMs(res.offer);
        toast.success(t("digest.actions.acceptedToast"), {
          ...(duration !== undefined ? { duration } : {}),
          action: isOfferUndoable(res.offer)
            ? {
                label: t("digest.actions.undo"),
                onClick: () => void handleUndoOffer(res.offer),
              }
            : undefined,
        });
        void invalidateDigestQueries(queryClient);
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleRejectSubmit(offer: AcceptanceOfferDto) {
    const trimmed = rejectFeedback.trim();
    if (!trimmed) {
      setRejectError(t("digest.actions.rejectEmpty"));
      return;
    }
    await withBusy(`reject:${offer.offer_id}`, async () => {
      try {
        const res = await respondAcceptanceOffer(offer.offer_id, {
          decision: "reject",
          feedback: trimmed,
          source: offer.source,
          expected_rev: offer.responded_rev,
        });
        setRejectingOfferId(null);
        setRejectFeedback("");
        setRejectError(null);
        if (res.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        const duration = offerUndoDurationMs(res.offer);
        toast.success(t("digest.actions.rejectedToast"), {
          ...(duration !== undefined ? { duration } : {}),
          action: isOfferUndoable(res.offer)
            ? {
                label: t("digest.actions.undo"),
                onClick: () => void handleUndoOffer(res.offer),
              }
            : undefined,
        });
        void invalidateDigestQueries(queryClient);
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          void invalidateDigestQueries(queryClient);
          setRejectingOfferId(null);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        setRejectError(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleUndoOffer(offer: {
    offer_id: string;
    responded_rev: number;
    source?: string;
    source_id?: string;
  }) {
    await withBusy(`undo:${offer.offer_id}`, async () => {
      try {
        const res = await undoAcceptanceOffer(offer.offer_id, {
          source: offerSourceId(offer),
          expected_rev: offer.responded_rev,
        });
        await invalidateDigestQueries(queryClient);
        if (res.conflict) {
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.success(t("digest.actions.undoneToast"));
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          await invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleShelveAsk(askId: string, shelved: boolean) {
    await withBusy(`shelve:${askId}`, async () => {
      try {
        await shelveAsk(askId, shelved);
        await invalidateDigestQueries(queryClient);
        toast.success(t(shelved ? "digest.actions.shelvedToast" : "digest.actions.restoredToast"));
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleUnshelveRecent(refId: string) {
    const slash = refId.indexOf("/");
    if (slash < 0) {
      await handleShelveAsk(refId, false);
      return;
    }
    const source = refId.slice(0, slash);
    const uid = refId.slice(slash + 1);
    await withBusy(`unshelve:${refId}`, async () => {
      try {
        if (source === "native") {
          const task = await readBoardJson<BoardTask & { sequence?: number }>(
            `/v1/me/tasks/item?${new URLSearchParams({ source: "native", uid })}`,
          );
          await patchNativeTask(uid, { shelved: false, expected_sequence: task.sequence });
        } else {
          await patchAttentionItem(taskRef({ "omnigent.ai:source": source, uid }), {
            board_mark: null,
          });
        }
        await invalidateDigestQueries(queryClient);
        toast.success(t("digest.actions.restoredToast"));
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleReopenAsk(askId: string) {
    await withBusy(`reopen:${askId}`, async () => {
      try {
        await reopenAsk(askId);
        await invalidateDigestQueries(queryClient);
        toast.success(t("digest.actions.reopenedToast"));
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleConfirmGroup(
    group: Extract<DigestPossibleRelatedItem, { kind: "suggested_group" }>,
  ) {
    const title = (groupTitleDrafts[group.candidate_ask_id] ?? group.suggested_title).trim();
    if (!title) return;
    await withBusy(`confirm-group:${group.candidate_ask_id}`, async () => {
      try {
        await confirmAskGroup(null, {
          project: projectKey,
          title,
          item_refs: group.items.map((item) => `${item.source}/${item.uid}`),
        });
        await invalidateDigestQueries(queryClient);
        toast.success(t("digest.related.updatedToast"));
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleSplitGroup(
    group: Extract<DigestPossibleRelatedItem, { kind: "suggested_group" }>,
  ) {
    await withBusy(`split-group:${group.candidate_ask_id}`, async () => {
      try {
        await Promise.all(
          group.items.map((item) =>
            updateAskLink(group.candidate_ask_id, {
              source_id: item.source,
              uid: item.uid,
              action: "reject",
            }),
          ),
        );
        await invalidateDigestQueries(queryClient);
        toast.success(t("digest.related.updatedToast"));
      } catch {
        void invalidateDigestQueries(queryClient);
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleSuggestedLink(
    askId: string,
    source: string,
    uid: string,
    action: "confirm" | "reject",
  ) {
    await withBusy(`link:${askId}:${source}/${uid}`, async () => {
      try {
        await updateAskLink(askId, { source_id: source, uid, action });
        await invalidateDigestQueries(queryClient);
        toast.success(t("digest.related.updatedToast"));
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleOrganizeNow() {
    if (organizing) return;
    setOrganizing(true);
    setOrganizeStatus(null);
    try {
      const res = await runOrganizerNow(projectKey);
      await invalidateDigestQueries(queryClient);
      setOrganizeStatus({
        tone: "ok",
        text:
          res.skipped_reason === "no_changes"
            ? t("digest.project.organizeNoChanges")
            : t("digest.project.organizeDone"),
      });
    } catch {
      setOrganizeStatus({ tone: "err", text: t("digest.project.organizeFailed") });
    } finally {
      setOrganizing(false);
    }
  }

  if (digestQuery.isPending && !data) {
    return <Spinner aria-label={t("board.loading")} className="mx-auto my-10 size-5" />;
  }

  if (digestQuery.isError && !data) {
    return (
      <div role="alert" className="tb-read-error">
        <span>{t("digest.loadFailed")}</span>
        <Button size="sm" variant="ghost" onClick={() => void digestQuery.refetch()}>
          {t("board.retry")}
        </Button>
      </div>
    );
  }

  if (!data) return null;

  const projectOptions = projects.some((p) => p.key === projectKey)
    ? projects
    : [{ key: projectKey, name: data.project_name }, ...projects];
  const topLineText =
    data.top_line.organizer_summary ||
    data.top_line.summary_line ||
    t("digest.summaryLineFallback");
  const liveLabel = t("digest.project.freshnessLive", { time: formatShortTime(data.as_of) });
  const organizedLabel = data.top_line.organizer_last_run_at
    ? t("digest.project.organizedAt", {
        time: formatShortDateTime(data.top_line.organizer_last_run_at),
      })
    : null;

  return (
    <section
      className="tb-dg-page"
      data-testid="task-board-project-digest"
      aria-label={`${t("digest.project.region")} · ${data.project_name}`}
    >
      <div className="tb-dg-summary-bar">
        <div className="tb-dg-summary-top">
          {projectOptions.length > 0 && (
            <label className="flex items-center gap-2 text-xs font-medium">
              <span>{t("digest.project.select")}</span>
              <select
                aria-label={t("digest.project.select")}
                className="rounded-md border border-border bg-background px-2 py-1 text-xs"
                value={projectKey}
                onChange={(e) => onChangeProject(e.target.value)}
              >
                {projectOptions.map((opt) => (
                  <option key={opt.key || "__none"} value={opt.key}>
                    {opt.name || t("digest.unassignedProject")}
                  </option>
                ))}
              </select>
            </label>
          )}
          <span className="tb-ov-muted">{liveLabel}</span>
          {organizedLabel && <span className="tb-ov-muted">{organizedLabel}</span>}
          {data.top_line.organizer_dirty && (
            <span className="tb-ov-pill tone-idle">{t("digest.project.dirtyPending")}</span>
          )}
          <div className="tb-dg-head-actions">
            <button
              type="button"
              className="tb-ov-btn"
              disabled={organizing}
              onClick={() => void handleOrganizeNow()}
            >
              <RefreshCwIcon className="size-3.5" aria-hidden="true" />
              <span>
                {t(organizing ? "digest.project.organizing" : "digest.project.organizeNow")}
              </span>
            </button>
            <button type="button" className="tb-ov-btn" onClick={onOpenOrganizerSettings}>
              <SettingsIcon className="size-3.5" aria-hidden="true" />
              <span>{t("digest.project.organizerSettings")}</span>
            </button>
          </div>
        </div>
        <p className="tb-dg-summary-line" data-testid="digest-top-summary">
          {topLineText}
        </p>
        {organizeStatus && (
          <p
            role={organizeStatus.tone === "err" ? "alert" : "status"}
            className={
              organizeStatus.tone === "err"
                ? "text-xs text-destructive"
                : "text-xs text-muted-foreground"
            }
          >
            {organizeStatus.text}
          </p>
        )}
      </div>

      {data.recent_undoable_decisions.length > 0 && (
        <div className="tb-dg-undo-strip">
          {data.recent_undoable_decisions.map((offer) => (
            <div key={`${offer.source}:${offer.offer_id}`} className="tb-dg-undo-item">
              <span>
                {t(
                  offer.state === "rejected"
                    ? "digest.undoable.rejected"
                    : "digest.undoable.accepted",
                  { title: offer.delivery_summary || offer.offer_id },
                )}
              </span>
              <button
                type="button"
                className="tb-ov-btn"
                disabled={Boolean(busyKey)}
                onClick={() => void handleUndoOffer(offer)}
              >
                {t("digest.actions.undo")}
              </button>
            </div>
          ))}
        </div>
      )}

      <div className="tb-dg-grid-2">
        <section className="tb-dg-section" aria-label={t("digest.section.waiting")}>
          <header className="tb-ov-sect-head">
            <h2>{`${t("digest.section.waiting")} (${formatNumber(data.waiting_you.total)})`}</h2>
            <div className="tb-dg-head-actions">
              <SectionPager
                hasPrev={waitStack.length > 0}
                hasNext={data.waiting_you.has_more && Boolean(data.waiting_you.next_cursor)}
                pageNumber={waitStack.length + 1}
                onPrev={() => setWaitStack((s) => s.slice(0, -1))}
                onNext={() => {
                  if (data.waiting_you.next_cursor) {
                    setWaitStack((s) => [...s, data.waiting_you.next_cursor!]);
                  }
                }}
              />
            </div>
          </header>
          <div className="tb-dg-section-body">
            {data.waiting_you.items.length === 0 && data.possible_related.items.length === 0 ? (
              <p className="tb-ov-empty">{t("digest.section.waitingEmpty")}</p>
            ) : (
              <>
                {data.waiting_you.items.map((card) => {
                  const key = card.ask_id ?? `${card.source}:${card.uid}`;
                  const offer = card.pending_offer;
                  const isRejecting = Boolean(offer && rejectingOfferId === offer.offer_id);
                  return (
                    <article key={key} className="tb-dg-item-card">
                      <div className="tb-dg-item-head">
                        <button
                          type="button"
                          className="tb-dg-item-title"
                          onClick={() => openCardTarget(card)}
                        >
                          {card.title}
                        </button>
                        <span className={statusBadgeClass(card.status)}>
                          {formatStatusLabel(card.status)}
                        </span>
                      </div>
                      {(offer?.delivery_summary || card.waiting_note) && (
                        <p className="tb-dg-item-note">
                          {offer?.delivery_summary || card.waiting_note}
                        </p>
                      )}
                      <div className="tb-dg-item-foot">
                        <span className="tb-ov-muted">
                          {offer
                            ? formatRemainingAcceptance(offer)
                            : formatReasonLabel(
                                card.reason_code,
                                card.blocker_title,
                                card.reason_text,
                              )}
                        </span>
                        <div className="tb-dg-actions-row">
                          {offer && (
                            <>
                              <button
                                type="button"
                                className="tb-ov-btn tb-stopped-primary"
                                disabled={Boolean(busyKey)}
                                onClick={() => void handleAccept(offer)}
                              >
                                {t("digest.actions.accept")}
                              </button>
                              <button
                                type="button"
                                className="tb-ov-btn"
                                disabled={Boolean(busyKey)}
                                onClick={() => {
                                  setRejectingOfferId(offer.offer_id);
                                  setRejectFeedback("");
                                  setRejectError(null);
                                }}
                              >
                                {t("digest.actions.reject")}
                              </button>
                            </>
                          )}
                          {card.status === "needs_you" && card.current_sessions[0] && (
                            <Link
                              {...boardExitProps()}
                              className="tb-ov-btn"
                              to={boardSessionLink(card.current_sessions[0])}
                            >
                              {t("digest.actions.handle")}
                            </Link>
                          )}
                          <button
                            type="button"
                            className="tb-ov-btn"
                            onClick={() => openCardTarget(card)}
                          >
                            {t("digest.actions.details")}
                          </button>
                        </div>
                      </div>
                      {isRejecting && offer && (
                        <div className="tb-dg-reject-form">
                          <textarea
                            rows={2}
                            className="w-full rounded-md border border-border bg-background p-2 text-xs"
                            aria-label={t("digest.actions.reject")}
                            placeholder={t("digest.actions.rejectPlaceholder")}
                            value={rejectFeedback}
                            onChange={(e) => {
                              setRejectFeedback(e.target.value);
                              setRejectError(null);
                            }}
                          />
                          {rejectError && (
                            <p role="alert" className="text-xs text-destructive">
                              {rejectError}
                            </p>
                          )}
                          <div className="tb-dg-actions-row">
                            <Button
                              size="sm"
                              type="button"
                              disabled={Boolean(busyKey)}
                              onClick={() => void handleRejectSubmit(offer)}
                            >
                              {t("digest.actions.rejectSubmit")}
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              type="button"
                              onClick={() => {
                                setRejectingOfferId(null);
                                setRejectFeedback("");
                                setRejectError(null);
                              }}
                            >
                              {t("digest.actions.rejectCancel")}
                            </Button>
                          </div>
                        </div>
                      )}
                    </article>
                  );
                })}

                {data.possible_related.items.length > 0 && (
                  <div className="tb-dg-item-card" data-testid="digest-possible-related">
                    <strong className="text-xs font-semibold">
                      {t("digest.related.heading", { count: data.possible_related.total })}
                    </strong>
                    {data.possible_related.items.map((entry) =>
                      entry.kind === "suggested_group" ? (
                        <div
                          key={entry.candidate_ask_id}
                          className="flex flex-col gap-2 border-t border-border pt-2"
                        >
                          <label className="flex flex-col gap-1 text-xs">
                            <span className="text-muted-foreground">
                              {t("digest.related.groupTitleLabel")}
                            </span>
                            <input
                              type="text"
                              className="rounded-md border border-border bg-background px-2 py-1 text-xs"
                              placeholder={t("digest.related.groupPlaceholder")}
                              value={
                                groupTitleDrafts[entry.candidate_ask_id] ?? entry.suggested_title
                              }
                              onChange={(e) =>
                                setGroupTitleDrafts((prev) => ({
                                  ...prev,
                                  [entry.candidate_ask_id]: e.target.value,
                                }))
                              }
                            />
                          </label>
                          {entry.reason && <p className="tb-dg-item-note">{entry.reason}</p>}
                          <ul className="tb-dg-events">
                            {entry.items.map((it) => (
                              <li key={`${it.source}/${it.uid}`}>
                                <button
                                  type="button"
                                  className="tb-ov-link p-0 text-left"
                                  onClick={() => onSelectTask({ source: it.source, uid: it.uid })}
                                >
                                  {it.title}
                                </button>
                              </li>
                            ))}
                          </ul>
                          <div className="tb-dg-actions-row">
                            <button
                              type="button"
                              className="tb-ov-btn tb-stopped-primary"
                              disabled={Boolean(busyKey)}
                              onClick={() => void handleConfirmGroup(entry)}
                            >
                              {t("digest.related.confirmGroup")}
                            </button>
                            <button
                              type="button"
                              className="tb-ov-btn"
                              disabled={Boolean(busyKey)}
                              onClick={() => void handleSplitGroup(entry)}
                            >
                              {t("digest.related.splitGroup")}
                            </button>
                          </div>
                        </div>
                      ) : (
                        <div
                          key={entry.ask_id}
                          className="flex flex-col gap-1.5 border-t border-border pt-2"
                        >
                          <span className="text-xs font-medium">
                            {t("digest.related.existingAsk", { title: entry.ask_title })}
                          </span>
                          {entry.items.map((it) => (
                            <div key={`${it.source}/${it.uid}`} className="tb-dg-tier-row">
                              <button
                                type="button"
                                className="tb-ov-link p-0 text-left"
                                onClick={() => onSelectTask({ source: it.source, uid: it.uid })}
                              >
                                {it.title}
                              </button>
                              <div className="tb-dg-actions-row">
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={Boolean(busyKey)}
                                  onClick={() =>
                                    void handleSuggestedLink(
                                      entry.ask_id,
                                      it.source,
                                      it.uid,
                                      "confirm",
                                    )
                                  }
                                >
                                  {t("digest.related.confirmLink")}
                                </button>
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={Boolean(busyKey)}
                                  onClick={() =>
                                    void handleSuggestedLink(
                                      entry.ask_id,
                                      it.source,
                                      it.uid,
                                      "reject",
                                    )
                                  }
                                >
                                  {t("digest.related.rejectLink")}
                                </button>
                              </div>
                            </div>
                          ))}
                        </div>
                      ),
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </section>

        <section className="tb-dg-section" aria-label={t("digest.section.day")}>
          <header className="tb-ov-sect-head">
            <h2>{t("digest.section.day")}</h2>
            <div className="tb-dg-head-actions">
              <div className="tb-dg-pager" role="group" aria-label={t("digest.section.day")}>
                <button
                  type="button"
                  className="tb-dg-pager-btn"
                  onClick={() => {
                    setDay(data.recent_24h.window.prev_day);
                    setDayStack([]);
                  }}
                >
                  {t("digest.section.dayPrev")}
                </button>
                <span className="tb-dg-pager-cur">{data.recent_24h.window.day}</span>
                <button
                  type="button"
                  className="tb-dg-pager-btn"
                  disabled={!data.recent_24h.window.next_day}
                  onClick={() => {
                    if (data.recent_24h.window.next_day) {
                      setDay(data.recent_24h.window.next_day);
                      setDayStack([]);
                    }
                  }}
                >
                  {t("digest.section.dayNext")}
                </button>
              </div>
              <SectionPager
                hasPrev={dayStack.length > 0}
                hasNext={data.recent_24h.has_more && Boolean(data.recent_24h.next_cursor)}
                pageNumber={dayStack.length + 1}
                onPrev={() => setDayStack((s) => s.slice(0, -1))}
                onNext={() => {
                  if (data.recent_24h.next_cursor) {
                    setDayStack((s) => [...s, data.recent_24h.next_cursor!]);
                  }
                }}
              />
            </div>
          </header>
          <div className="tb-dg-section-body">
            {data.recent_24h.groups.length === 0 ? (
              <p className="tb-ov-empty">
                {t("digest.section.dayEmpty", { day: data.recent_24h.window.day })}
              </p>
            ) : (
              data.recent_24h.groups.map((group) => (
                <article
                  key={group.ask_id ?? `${group.source}:${group.uid}`}
                  className="tb-dg-item-card"
                >
                  <div className="tb-dg-item-head">
                    <button
                      type="button"
                      className="tb-dg-item-title"
                      onClick={() => openCardTarget(group)}
                    >
                      {group.title}
                    </button>
                    <div className="tb-dg-actions-row">
                      {group.landed_notice && (
                        <span className="tb-ov-pill tone-done">{t("digest.day.landedNotice")}</span>
                      )}
                      <span className={statusBadgeClass(group.status)}>
                        {formatStatusLabel(group.status)}
                      </span>
                    </div>
                  </div>
                  {group.summary_text && <p className="tb-dg-item-note">{group.summary_text}</p>}
                  {group.events.length > 0 && (
                    <ul className="tb-dg-events">
                      {group.events.map((ev) => (
                        <li
                          key={`${ev.time}-${ev.kind}-${ev.source ?? ""}-${ev.uid ?? ""}-${ev.label}`}
                        >
                          <time dateTime={ev.time}>{formatShortTime(ev.time)}</time>
                          <span>{ev.label}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </article>
              ))
            )}
          </div>
        </section>

        <section className="tb-dg-section" aria-label={t("digest.section.inProgress")}>
          <header className="tb-ov-sect-head">
            <h2>{`${t("digest.section.inProgress")} (${formatNumber(data.in_progress.total)})`}</h2>
            <div className="tb-dg-head-actions">
              {openStack.length === 0 && data.in_progress.remaining_count > 0 && (
                <button
                  type="button"
                  className="tb-ov-link"
                  onClick={() => {
                    if (data.in_progress.next_cursor) {
                      setOpenStack([data.in_progress.next_cursor]);
                    }
                  }}
                >
                  {t("digest.section.inProgressMore", {
                    count: data.in_progress.remaining_count,
                  })}
                </button>
              )}
              {openStack.length > 0 && (
                <button type="button" className="tb-ov-link" onClick={() => setOpenStack([])}>
                  {t("digest.section.inProgressBack")}
                </button>
              )}
              <SectionPager
                hasPrev={openStack.length > 0}
                hasNext={data.in_progress.has_more && Boolean(data.in_progress.next_cursor)}
                pageNumber={openStack.length + 1}
                onPrev={() => setOpenStack((s) => s.slice(0, -1))}
                onNext={() => {
                  if (data.in_progress.next_cursor) {
                    setOpenStack((s) => [...s, data.in_progress.next_cursor!]);
                  }
                }}
              />
            </div>
          </header>
          <div className="tb-dg-section-body">
            {data.in_progress.items.length === 0 ? (
              <p className="tb-ov-empty">{t("digest.section.inProgressEmpty")}</p>
            ) : (
              data.in_progress.items.map((card) => {
                const key = card.ask_id ?? `${card.source}:${card.uid}`;
                const detailLine = [
                  card.step.label,
                  card.status === "not_moving"
                    ? formatReasonLabel(card.reason_code, card.blocker_title, card.reason_text)
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ");
                return (
                  <article key={key} className="tb-dg-item-card">
                    <div className="tb-dg-item-head">
                      <button
                        type="button"
                        className="tb-dg-item-title"
                        onClick={() => openCardTarget(card)}
                      >
                        {card.title}
                      </button>
                      <span className={statusBadgeClass(card.status)}>
                        {formatStatusLabel(card.status)}
                      </span>
                    </div>
                    {card.summary_text && <p className="tb-dg-item-note">{card.summary_text}</p>}
                    <div className="tb-dg-item-foot">
                      <span className="tb-ov-muted">{detailLine}</span>
                      <div className="tb-dg-actions-row">
                        {card.current_sessions[0] && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            onClick={() => onSelectSession(card.current_sessions[0])}
                          >
                            {t("digest.actions.handle")}
                          </button>
                        )}
                        {card.ask_id && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            disabled={Boolean(busyKey)}
                            onClick={() => void handleShelveAsk(card.ask_id!, true)}
                          >
                            {t("digest.actions.shelve")}
                          </button>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })
            )}
          </div>
        </section>

        <section className="tb-dg-section" aria-label={t("digest.section.done48h")}>
          <header className="tb-ov-sect-head">
            <h2>{`${t("digest.section.done48h")} (${formatNumber(data.recent_done_48h.total)})`}</h2>
            <div className="tb-dg-head-actions">
              <SectionPager
                hasPrev={doneStack.length > 0}
                hasNext={data.recent_done_48h.has_more && Boolean(data.recent_done_48h.next_cursor)}
                pageNumber={doneStack.length + 1}
                onPrev={() => setDoneStack((s) => s.slice(0, -1))}
                onNext={() => {
                  if (data.recent_done_48h.next_cursor) {
                    setDoneStack((s) => [...s, data.recent_done_48h.next_cursor!]);
                  }
                }}
              />
            </div>
          </header>
          <div className="tb-dg-section-body">
            {data.recent_done_48h.items.length === 0 ? (
              <p className="tb-ov-empty">{t("digest.section.done48hEmpty")}</p>
            ) : (
              data.recent_done_48h.items.map((item) => {
                const key = item.ask_id ?? `${item.source}:${item.uid}:${item.closed_at}`;
                return (
                  <article key={key} className="tb-dg-item-card">
                    <div className="tb-dg-item-head">
                      <button
                        type="button"
                        className="tb-dg-item-title"
                        onClick={() => openCardTarget(item)}
                      >
                        {item.title}
                      </button>
                      <span className="tb-ov-pill tone-done">
                        {formatOutcomeLabel(item.outcome_code, item.reason_text)}
                      </span>
                    </div>
                    {item.summary_text && <p className="tb-dg-item-note">{item.summary_text}</p>}
                    <div className="tb-dg-item-foot">
                      <span className="tb-ov-muted">{formatShortDateTime(item.closed_at)}</span>
                      {item.ask_id && (
                        <button
                          type="button"
                          className="tb-ov-btn"
                          disabled={Boolean(busyKey)}
                          onClick={() => void handleReopenAsk(item.ask_id!)}
                        >
                          {t("digest.actions.reopen")}
                        </button>
                      )}
                    </div>
                  </article>
                );
              })
            )}
          </div>
        </section>
      </div>

      <section
        className="tb-dg-section"
        aria-label={t("digest.section.shelved", { count: data.shelved.total })}
      >
        <details
          className="tb-dg-shelved"
          open={shelvedOpen}
          onToggle={(event) => setShelvedOpen(event.currentTarget.open)}
        >
          <summary>
            <span>{t("digest.shelved.summary", { count: formatNumber(data.shelved.total) })}</span>
            <span className="tb-ov-muted">
              {data.shelved.older_than_30d_count > 0
                ? t("digest.shelved.older30d", {
                    count: data.shelved.older_than_30d_count,
                  })
                : ""}
            </span>
          </summary>
          <div className="tb-dg-shelved-body">
            {data.shelved.total === 0 ? (
              <p className="tb-ov-empty">{t("digest.section.shelvedEmpty")}</p>
            ) : (
              <>
                {data.shelved.within_7d.length > 0 && (
                  <div className="tb-dg-tier">
                    <h3>{t("digest.shelved.within7d")}</h3>
                    <ul className="tb-dg-tier-list">
                      {data.shelved.within_7d.map((row) => (
                        <li key={row.ref_id} className="tb-dg-tier-row">
                          <span className="min-w-0 flex-1 truncate">
                            {`${row.title} · ${t("digest.shelved.ageDays", { days: formatNumber(row.age_days) })}`}
                          </span>
                          {row.can_restore === true && (
                            <button
                              type="button"
                              className="tb-ov-btn"
                              disabled={Boolean(busyKey)}
                              onClick={() => void handleUnshelveRecent(row.ref_id)}
                            >
                              {t("digest.actions.unshelve")}
                            </button>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {data.shelved.days_7_to_30_by_series.length > 0 && (
                  <div className="tb-dg-tier">
                    <h3>{t("digest.shelved.days7to30")}</h3>
                    <ul className="tb-dg-tier-list">
                      {data.shelved.days_7_to_30_by_series.map((ser) => (
                        <li key={ser.series_id ?? ser.series_name} className="tb-dg-tier-row">
                          <span>
                            {t("digest.shelved.seriesCount", {
                              name: ser.series_name,
                              count: ser.count,
                            })}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {data.shelved.older_than_30d_count > 0 && (
                  <div className="tb-dg-tier-row">
                    <span>
                      {t("digest.shelved.older30d", {
                        count: data.shelved.older_than_30d_count,
                      })}
                    </span>
                    <button
                      type="button"
                      className="tb-ov-btn"
                      onClick={() => onOpenLibrary(projectKey)}
                    >
                      {t("digest.shelved.openLibrary")}
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </details>
      </section>
    </section>
  );
}
