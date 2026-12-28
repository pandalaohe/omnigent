import { useEffect } from "react";
import { isCanvasPathname } from "@/canvas/canvasNavigation";
import { useLocation, useNavigate, useRebasePath } from "@/lib/routing";
import { browserDraftScope } from "@/lib/browserDrafts";
import { resolveLineage } from "@/lib/sessionLineage";
import { carryConfirmedSessionDrafts, hasSessionDraft } from "@/lib/sessionDrafts";
import { useChatStore } from "@/store/chatStore";

/** Follow session supersession once, replacing the cleared session in history. */
export function useConversationRedirect(
  conversationId: string | undefined,
  confirmedTarget?: string | null,
) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  const pending = useChatStore((state) => state.redirectToConversationId);
  const target = confirmedTarget === undefined ? pending : confirmedTarget;
  useEffect(() => {
    if (!target) return;
    if (target !== conversationId) {
      const scope = browserDraftScope();
      if (
        confirmedTarget === undefined &&
        scope &&
        conversationId &&
        hasSessionDraft(conversationId)
      ) {
        // Keep the existing redirect immediate. Only a committed lineage edge can move its draft.
        void resolveLineage(conversationId, new AbortController().signal)
          .then(({ segments }) =>
            segments.some(({ id }) => id === target)
              ? carryConfirmedSessionDrafts(scope, segments)
              : undefined,
          )
          .catch(() => {});
      }
      const canvas = isCanvasPathname(pathname, rebasePath("/canvas"));
      const params = new URLSearchParams(search);
      const workStep = params.get("workStep");
      const lineage = params.get("lineage");
      const work = workStep && lineage ? new URLSearchParams({ workStep, lineage }).toString() : "";
      navigate(
        {
          pathname: `${canvas ? "/canvas" : ""}/c/${encodeURIComponent(target)}`,
          search: canvas ? search : work,
        },
        { replace: true },
      );
    }
    useChatStore.setState({ redirectToConversationId: null });
  }, [target, confirmedTarget, conversationId, navigate, pathname, search, rebasePath]);
}
