import { createContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import { resolveLineage, type Lineage } from "@/lib/sessionLineage";
import { isTempConvId } from "@/lib/tempConversationId";
import { ApiError } from "@/lib/sessionsApi";
import { useBrowserDraftScope } from "@/lib/browserDrafts";
import { carryConfirmedSessionDrafts } from "@/lib/sessionDrafts";
import { useChatStore } from "@/store/chatStore";

export interface OpenChat extends Lineage {
  openedId: string;
  activeId: string;
  anchor?: { segmentId: string; messageId: string; offset: number };
}

function visibleAnchor(id: string | undefined): OpenChat["anchor"] {
  if (!id) return undefined;
  const scroller = document.querySelector<HTMLElement>(
    `[data-transcript-session="${CSS.escape(id)}"] .transcript-hide-native-scrollbar`,
  );
  if (!scroller || scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 12)
    return undefined;
  const bounds = scroller.getBoundingClientRect();
  for (const row of scroller.querySelectorAll<HTMLElement>("[data-message-id]")) {
    const box = row.getBoundingClientRect();
    if (box.bottom <= bounds.top || box.top >= bounds.bottom || !row.dataset.messageId) continue;
    return {
      segmentId: row.closest<HTMLElement>("[data-history-origin]")?.dataset.historyOrigin ?? id,
      messageId: row.dataset.messageId,
      offset: box.top - bounds.top,
    };
  }
  return undefined;
}

export const OpenChatContext = createContext<OpenChat | null>(null);

export function useContinuousChat(openedId: string | undefined) {
  const enabled = useSessionCollabPreferences().continuousChatAcrossRotation;
  const draftScope = useBrowserDraftScope();
  const [resolved, setResolved] = useState<OpenChat | null>(null);
  const [settledOpenedId, setSettledOpenedId] = useState<string | null>(null);
  const [redirect, setRedirect] = useState<string | null>(null);
  const target = useChatStore((s) => s.redirectToConversationId);
  const current = useChatStore((s) => s.conversationId);
  const eligible = enabled && !!openedId && !isTempConvId(openedId);
  const chat = eligible && resolved?.openedId === openedId ? resolved : null;
  const activeId = chat?.activeId ?? openedId;
  const hint = current === activeId ? target : null;
  const latest = useRef(activeId);
  latest.current = activeId;

  useLayoutEffect(() => {
    if (!eligible || !openedId) return;
    if (settledOpenedId !== openedId) {
      useChatStore.setState({ continuousRoutePendingId: openedId });
      return;
    }
    const route = activeId && activeId !== openedId ? { openedId, activeId } : null;
    useChatStore.setState((state) => ({
      continuousRoute: route,
      continuousRoutePendingId:
        state.continuousRoutePendingId === openedId ? null : state.continuousRoutePendingId,
    }));
  }, [eligible, openedId, activeId, settledOpenedId]);

  useLayoutEffect(() => {
    if (!eligible || !openedId) return;
    return () => {
      useChatStore.setState((state) => {
        const nextRoute =
          state.continuousRoute?.openedId === openedId ? null : state.continuousRoute;
        const nextPending =
          state.continuousRoutePendingId === openedId ? null : state.continuousRoutePendingId;
        if (nextRoute === state.continuousRoute && nextPending === state.continuousRoutePendingId) {
          return state;
        }
        return { continuousRoute: nextRoute, continuousRoutePendingId: nextPending };
      });
    };
  }, [eligible, openedId]);

  useEffect(() => {
    if (!eligible || !openedId) {
      setResolved(null);
      setSettledOpenedId(null);
      return;
    }
    let request: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    function refresh(retry = 0) {
      if (!openedId) return;
      clearTimeout(timer);
      request?.abort();
      const controller = new AbortController();
      request = controller;
      void resolveLineage(openedId, controller.signal)
        .then(async (page) => {
          if (controller.signal.aborted) return;
          if (draftScope) await carryConfirmedSessionDrafts(draftScope, page.segments);
          if (controller.signal.aborted) return;
          const next = page.segments[0]?.id;
          if (!next) {
            setSettledOpenedId(openedId);
            return;
          }
          const anchor = next !== latest.current ? visibleAnchor(latest.current) : undefined;
          setResolved((previous) => {
            const updated = { ...page, openedId, activeId: next, anchor };
            // A reconnect with unchanged grants must not reset a reader's window.
            return previous &&
              previous.openedId === openedId &&
              previous.boundary === page.boundary &&
              previous.older_boundary === page.older_boundary &&
              previous.older_cursor === page.older_cursor &&
              previous.segments.length === page.segments.length &&
              previous.segments.every(
                (segment, i) =>
                  segment.id === page.segments[i].id &&
                  segment.handover?.item_id === page.segments[i].handover?.item_id &&
                  segment.edge_committed_at === page.segments[i].edge_committed_at,
              )
              ? previous
              : updated;
          });
          setSettledOpenedId(openedId);
          if (!hint || useChatStore.getState().redirectToConversationId !== hint) return;
          // The final publish can reach us before the receipt commits. Never follow
          // a denied or in-flight successor as though it were a clear or rewind.
          if (page.boundary && next === latest.current && retry < 4) {
            timer = setTimeout(() => refresh(retry + 1), 200 * 2 ** retry);
            return;
          }
          if (
            !page.boundary &&
            next === latest.current &&
            !page.segments.some((s) => s.id === hint)
          ) {
            setRedirect(hint);
          }
          useChatStore.setState({ redirectToConversationId: null });
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          // A transport error is not proof of a different write target.
          if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
            setResolved(null);
            setSettledOpenedId(openedId);
          }
          if (hint && retry < 3) timer = setTimeout(() => refresh(retry + 1), 500 * 2 ** retry);
        });
    }
    const focus = () => refresh();
    const reconnected = (event: Event) => {
      if ((event as CustomEvent<string>).detail === latest.current) refresh();
    };
    refresh();
    window.addEventListener("focus", focus);
    window.addEventListener("online", focus);
    window.addEventListener("session-stream-reconnected", reconnected);
    return () => {
      clearTimeout(timer);
      request?.abort();
      window.removeEventListener("focus", focus);
      window.removeEventListener("online", focus);
      window.removeEventListener("session-stream-reconnected", reconnected);
    };
  }, [eligible, openedId, hint, draftScope]);

  useEffect(() => {
    if (redirect) setRedirect(null);
  }, [redirect]);

  return { activeId, chat, redirect: eligible ? redirect : undefined };
}
