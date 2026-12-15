// Apply ``?message=<id>`` deep links: after the session loads, page in
// older history if needed, then scroll + flash the target message.
// Reuses the same scroll/flash path as the activity rail.

import { useEffect, useRef } from "react";
import { useSearchParams } from "@/lib/routing";
import {
  MESSAGE_QUERY_PARAM,
  MESSAGE_REQUEST_PARAM,
  findMessageElement,
} from "@/lib/messageDeepLink";
import { scrollToMessage } from "@/hooks/useUserMessageNav";
import { useChatStore } from "@/store/chatStore";
import { useTerminalFirst } from "@/shell/TerminalFirstContext";

export const ELICITATION_QUERY_PARAM = "elicitation";

/** Select Chat from the surface that stays mounted while Terminal is visible. */
export function useMessageDeepLinkChatView(conversationId: string | null): void {
  const [searchParams] = useSearchParams();
  const messageId = searchParams.get(MESSAGE_QUERY_PARAM);
  const elicitationId = searchParams.get(ELICITATION_QUERY_PARAM);
  const hasPendingElicitation = useChatStore(
    (state) =>
      !!elicitationId &&
      state.conversationId === conversationId &&
      state.blocks.some(
        (block) =>
          block.type === "elicitation" &&
          block.elicitationId === elicitationId &&
          block.status === "pending",
      ),
  );
  const target = messageId
    ? `message:${messageId}`
    : hasPendingElicitation
      ? `elicitation:${elicitationId}`
      : null;
  const request = searchParams.get(MESSAGE_REQUEST_PARAM) ?? "";
  const terminalFirst = useTerminalFirst();
  const showTerminal = terminalFirst?.isTerminalFirst && terminalFirst.view === "terminal";
  const setView = terminalFirst?.setView;
  const loadingConversation = useChatStore((s) => s.loadingConversation);
  const appliedKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (!conversationId || !target) {
      appliedKeyRef.current = null;
      return;
    }
    if (loadingConversation) return;
    const key = `${conversationId}:${target}:${request}`;
    if (appliedKeyRef.current === key) return;
    appliedKeyRef.current = key;
    if (showTerminal) setView?.("chat");
  }, [conversationId, target, request, loadingConversation, showTerminal, setView]);
}

interface MessageDeepLinkOptions {
  loadWindow?: (messageId: string) => void;
  root?: ParentNode;
  /** Mount a loaded message that is outside the virtualized window. */
  ensureMessageVisible?: (messageId: string) => boolean;
  ready?: boolean;
  pendingElicitationReady?: boolean;
  onElicitationLocated?: () => void;
  onTaskJump?: (target: string, element: Element | null, pageFailed?: boolean) => void;
  rangeNonce?: number;
}

/** Resolve a message after its transcript and virtualizer are ready. */
export function useMessageDeepLink(
  conversationId: string | null,
  {
    ensureMessageVisible,
    loadWindow,
    ready = true,
    pendingElicitationReady = false,
    onElicitationLocated,
    onTaskJump,
    rangeNonce = 0,
    root = document,
  }: MessageDeepLinkOptions = {},
): void {
  const [searchParams] = useSearchParams();
  const transcriptMessageId = searchParams.get(MESSAGE_QUERY_PARAM);
  const elicitationId = transcriptMessageId ? null : searchParams.get(ELICITATION_QUERY_PARAM);
  const messageId = transcriptMessageId || elicitationId;
  const request = searchParams.get(MESSAGE_REQUEST_PARAM) ?? "";
  const terminalFirst = useTerminalFirst();
  const showTerminal = terminalFirst?.isTerminalFirst && terminalFirst.view === "terminal";
  const loadingConversation = useChatStore((s) => s.loadingConversation);
  const hasMoreHistory = useChatStore((s) => s.hasMoreHistory);
  const historyFailed = useChatStore((s) => s.olderHistoryFailed);
  const attemptedPage = useRef<string | null>(null);
  const loadingMoreHistory = useChatStore((s) => s.loadingMoreHistory);
  const historyGeneration = useChatStore((s) => s.historyGeneration);
  const flashUserMessage = useChatStore((s) => s.flashUserMessage);
  const appliedKeyRef = useRef<string | null>(null);

  useEffect((): void | (() => void) => {
    if (!conversationId || !messageId) {
      appliedKeyRef.current = null;
      return;
    }
    const key = `${conversationId}:${elicitationId ? "elicitation" : "message"}:${messageId}:${request}`;
    if (appliedKeyRef.current === key) return;
    if (!ready || showTerminal || loadingConversation || loadingMoreHistory) return;

    const scrollIfMounted = () => {
      const element = findMessageElement(messageId, root);
      if (!element || (elicitationId && !element.hasAttribute("data-elicitation-id"))) return false;
      appliedKeyRef.current = key;
      if (elicitationId) onElicitationLocated?.();
      scrollToMessage(messageId, flashUserMessage, undefined, root);
      onTaskJump?.(messageId, element);
      return true;
    };
    if (elicitationId) {
      if (pendingElicitationReady) scrollIfMounted();
      return;
    }
    if (scrollIfMounted()) return;
    if (ensureMessageVisible?.(messageId)) {
      if (scrollIfMounted()) return;
      // A prepend can mount the target without changing the virtual range indices.
      const observer = new MutationObserver(() => {
        if (scrollIfMounted()) observer.disconnect();
      });
      observer.observe(root, { childList: true, subtree: true });
      return () => observer.disconnect();
    }
    if (loadWindow) {
      loadWindow(messageId);
      return;
    }
    if (historyFailed && request && attemptedPage.current !== key) {
      attemptedPage.current = key;
      void useChatStore.getState().loadMoreHistory(undefined, { force: true });
      return;
    }
    if (hasMoreHistory) {
      attemptedPage.current = key;
      void useChatStore.getState().loadMoreHistory();
      return;
    }
    appliedKeyRef.current = key;
    if (historyFailed) onTaskJump?.(messageId, null, true);
    else onTaskJump?.(messageId, null);
  }, [
    conversationId,
    messageId,
    elicitationId,
    request,
    ready,
    pendingElicitationReady,
    onElicitationLocated,
    onTaskJump,
    showTerminal,
    loadingConversation,
    loadingMoreHistory,
    hasMoreHistory,
    historyFailed,
    historyGeneration,
    flashUserMessage,
    ensureMessageVisible,
    loadWindow,
    rangeNonce,
    root,
  ]);
}
