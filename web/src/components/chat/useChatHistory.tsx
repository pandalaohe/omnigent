import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { OpenChatContext } from "@/hooks/useContinuousChat";
import { markConversationSeen } from "@/hooks/useUnseenConversations";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles, type Bubble } from "@/lib/renderItems";
import { fetchLineage, type Segment } from "@/lib/sessionLineage";
import {
  fetchSessionItemsPage,
  fetchSessionItemsWindow,
  OLDER_HISTORY_PAGE_ITEMS,
} from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { historyPage, retainHistory, type HistoryPage } from "./historyWindow";
import { historyOrigin, threadBubbleAnchorId } from "./threadFind";
import type { ConversationScroller } from "./chatBubbleParts";

type Direction = "older" | "newer";
const empty: HistoryPage[] = [];

export function useChatHistory(
  scroller: ConversationScroller | null,
  messageId: string | null,
  ensureVisible: (id: string) => boolean,
  filterRows: (rows: Bubble[], hide: boolean) => Bubble[],
  hideSessionMessages: boolean,
  liveRows?: Bubble[],
) {
  const chat = useContext(OpenChatContext);
  const active = chat?.segments[0];
  const [window, setWindow] = useState<{ chat: typeof chat; pages: HistoryPage[] }>({
    chat: null,
    pages: empty,
  });
  // A metadata refresh may add a readable predecessor or a handover note.
  // Keep the window while its route and confirmed path remain available.
  const pages = useMemo(() => {
    if (window.chat === chat) return window.pages;
    const prior = window.chat;
    if (
      !chat ||
      !prior ||
      prior.openedId !== chat.openedId ||
      !chat.segments.some((s) => s.id === prior.activeId)
    )
      return empty;
    const readable = new Map(chat.segments.map((segment) => [segment.id, segment]));
    return window.pages.flatMap((page) => {
      const segment = readable.get(page.segment.id);
      if (segment) return [{ ...page, segment }];
      return chat.older_cursor &&
        prior.older_cursor &&
        !prior.segments.some((s) => s.id === page.segment.id)
        ? [page]
        : [];
    });
  }, [window, chat]);
  const [error, setError] = useState(false);
  const [busy, setBusy] = useState(false);
  const [boundary, setBoundary] = useState(chat?.older_boundary);
  const [ended, setEnded] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const failed = useRef<[Direction, string?, Segment?]>(["older"]);
  const requested = useRef<string | null>(null);
  const focus = useRef<string | null>(null);
  const bound = useChatStore((s) => s.conversationId);
  const loading = useChatStore((s) => s.loadingConversation);
  const oldest = useChatStore((s) => s.oldestItemId);
  const hasMore = useChatStore((s) => s.hasMoreHistory);
  const cancel = useCallback(() => {
    pending.current?.abort();
    pending.current = null;
    setBusy(false);
  }, []);
  useEffect(() => {
    requested.current = null;
    focus.current = null;
    return cancel;
  }, [chat?.openedId, chat?.activeId, cancel]);
  useEffect(() => {
    setError(false);
    setBoundary(chat?.older_boundary);
    setEnded(false);
  }, [chat]);
  useEffect(() => {
    if (window.chat !== chat) setWindow({ chat, pages });
  }, [chat, window.chat, pages]);

  const read = useCallback(
    async (direction: Direction, anchor?: string, origin?: Segment) => {
      if (!chat || !active || pending.current) return;
      const controller = new AbortController();
      const { signal } = controller;
      pending.current = controller;
      setBusy(true);
      setError(false);
      try {
        const first = pages[0];
        const last = pages.at(-1);
        let page: HistoryPage;
        if (anchor) {
          const segment = origin ?? active;
          const data = await fetchSessionItemsWindow(segment.id, anchor, { signal });
          page = historyPage(segment, data.items, data.hasOlder, data.hasNewer);
          if (!signal.aborted) focus.current = anchor;
        } else if (direction === "newer" && last) {
          const index = chat.segments.findIndex((s) => s.id === last.segment.id);
          const adjacent = last.newer
            ? last.segment
            : (chat.segments[index - 1] ??
              (await fetchLineage(last.segment.id, "newer", signal, last.segment.id)).segments.at(
                -1,
              ));
          if (!adjacent) throw new Error("History no longer available");
          const data = await fetchSessionItemsPage(adjacent.id, {
            newerThan: last.newer ? (last.items.at(-1)?.id ?? null) : null,
            limit: OLDER_HISTORY_PAGE_ITEMS,
            signal,
          });
          const overlapsTail =
            adjacent.id === active.id && data.items.some((item) => item.id === oldest);
          page = historyPage(adjacent, data.items, false, data.hasMore && !overlapsTail);
        } else {
          let segment = origin ?? first?.segment ?? active;
          let cursor = origin ? undefined : (first?.items[0]?.id ?? oldest ?? undefined);
          if (!origin && !(first?.older ?? hasMore)) {
            const lineage = await fetchLineage(segment.id, "older", signal, segment.id);
            const previous = lineage.segments[0];
            if (
              !previous ||
              pages.some((p) => p.segment.id === previous.id) ||
              previous.id === active.id
            ) {
              if (!signal.aborted) {
                setBoundary(previous ? "truncated" : lineage.boundary);
                setEnded(true);
              }
              return;
            }
            segment = previous;
            cursor = undefined;
          }
          const data = await fetchSessionItemsPage(segment.id, {
            olderThan: cursor,
            signal,
            limit: OLDER_HISTORY_PAGE_ITEMS,
          });
          page = historyPage(segment, data.items, data.hasMore, false);
        }
        if (signal.aborted) return;
        const tail = useChatStore.getState();
        if (tail.conversationId !== chat.activeId) return;
        if (origin && !anchor) focus.current = page.items.at(-1)?.id ?? null;
        const incoming =
          anchor || origin ? [page] : direction === "older" ? [page, ...pages] : [...pages, page];
        const kept = retainHistory(
          incoming,
          tail.loadedItemIds.length,
          new TextEncoder().encode(JSON.stringify(tail.blocks)).length,
          direction,
        );
        if (!kept.length) throw new Error("History page exceeds capacity");
        if (anchor || origin || direction === "newer") setEnded(false);
        setWindow({ chat, pages: kept });
      } catch {
        if (!signal.aborted) {
          failed.current = [direction, anchor, origin];
          setError(true);
        }
      } finally {
        if (pending.current === controller) {
          pending.current = null;
          setBusy(false);
        }
      }
    },
    [chat, active, pages, oldest, hasMore],
  );

  const loadWindow = useCallback(
    (id: string, source = chat?.segments.at(-1)) => {
      if (!chat || !source || requested.current === `${source.id}:${id}`) return;
      cancel();
      requested.current = `${source.id}:${id}`;
      void read("older", id, source);
    },
    [cancel, chat, read],
  );
  const findWindow = useCallback((id: string) => loadWindow(id, active), [active, loadWindow]);
  useEffect(() => {
    if (
      !chat ||
      loading ||
      bound !== chat.activeId ||
      messageId ||
      requested.current ||
      chat.openedId === chat.activeId
    )
      return;
    requested.current = chat.openedId;
    const source =
      chat.segments.find((s) => s.id === chat.anchor?.segmentId) ??
      pages.find((page) => page.segment.id === chat.anchor?.segmentId)?.segment;
    void read("older", source ? chat.anchor?.messageId : undefined, source ?? chat.segments.at(-1));
  }, [chat, messageId, read, bound, loading, pages]);

  // switchTo can publish an empty successor before either network read
  // resolves. Keep only the previous committed view, as read-only rows.
  const lastLive = useRef<{ id: string; rows: Bubble[] } | null>(null);
  const previous = lastLive.current;
  const bridging = !!(
    chat &&
    previous &&
    !error &&
    !pages.length &&
    previous.id !== chat.activeId &&
    chat.segments.some((segment) => segment.id === previous.id)
  );
  const fallback = bridging && previous?.id !== bound ? previous : null;
  useLayoutEffect(() => {
    if (!chat) lastLive.current = null;
    else if (!bridging && bound === chat.activeId && !loading && liveRows) {
      lastLive.current = { id: bound, rows: liveRows };
    }
  }, [chat, bound, loading, liveRows, bridging]);
  const { prefix, dividers } = useMemo(() => {
    const tailIds = new Set(useChatStore.getState().loadedItemIds);
    const history: Bubble[] = [];
    const edges = new Map<Bubble, Segment>();
    if (fallback) {
      for (const row of fallback.rows) {
        const copy = { ...row };
        historyOrigin.set(copy, fallback.id);
        history.push(copy);
      }
    }
    for (let index = 0; index < pages.length;) {
      const segment = pages[index]!.segment;
      const items = [];
      const seen = new Set<string>();
      while (pages[index]?.segment.id === segment.id) {
        for (const item of pages[index++]!.items) {
          if (seen.has(item.id) || (active?.id === segment.id && tailIds.has(item.id))) continue;
          seen.add(item.id);
          items.push(item);
        }
      }
      const blocks = itemsToBlocks(items);
      for (const block of blocks) {
        if (block.type === "elicitation" && block.status === "pending") {
          block.status = "responded";
          block.response = { action: "cancel", reason: "unanswered" };
        }
      }
      const rows = filterRows(buildBubbles(blocks, null), hideSessionMessages);
      for (const row of rows) historyOrigin.set(row, segment.id);
      history.push(...rows);
      const end = rows.at(-1);
      if (end && segment.id !== active?.id) edges.set(end, segment);
    }
    return { prefix: history, dividers: edges };
  }, [pages, active, filterRows, hideSessionMessages, fallback]);

  useEffect(() => {
    if (!focus.current || !prefix.length) return;
    const id = focus.current;
    let frame = requestAnimationFrame(() => {
      const target = prefix.findLast((b) =>
        b.kind === "assistant" ? b.itemIds?.includes(id) || b.responseId === id : b.itemId === id,
      );
      ensureVisible(target ? threadBubbleAnchorId(target) : id);
      if (scroller && chat?.anchor?.messageId === id) {
        const offset = chat.anchor.offset;
        const restore = () => {
          const node = scroller.el.querySelector<HTMLElement>(
            `[data-message-id="${CSS.escape(id)}"]`,
          );
          if (node)
            scroller.el.scrollTop +=
              node.getBoundingClientRect().top - scroller.el.getBoundingClientRect().top - offset;
        };
        frame = requestAnimationFrame(restore);
      }
      focus.current = null;
    });
    return () => cancelAnimationFrame(frame);
  }, [prefix, ensureVisible, scroller, chat]);

  const older = pages[0]?.older ?? hasMore;
  const canRead =
    older ||
    (!ended &&
      !(boundary && (pages[0]?.segment.id ?? active?.id) === chat?.openedId) &&
      (pages.length
        ? pages[0]?.segment.id !== chat?.openedId || !!chat?.older_cursor
        : !!chat?.older_cursor || (chat?.segments.length ?? 0) > 1));
  const last = pages.at(-1);
  const gap =
    last &&
    (last.newer ||
      (last.segment.id !== active?.id &&
        !pages.some((p) => p.segment.id === active?.id) &&
        (hasMore ||
          pages[pages.length - 1]?.segment.id !== (chat?.segments[1]?.id ?? last.segment.id))));
  useEffect(() => {
    if (!chat || !scroller || !canRead) return;
    const el = scroller.el;
    const up = () => {
      if (el.scrollTop <= 120 && !error) void read("older");
    };
    let lastTop = el.scrollTop;
    const onScroll = () => {
      if (el.scrollTop < lastTop) up();
      lastTop = el.scrollTop;
    };
    const wheel = (e: WheelEvent) => {
      if (e.deltaY < 0) up();
      else if (el.scrollTop > el.clientHeight && !focus.current) cancel();
    };
    el.addEventListener("scroll", onScroll);
    el.addEventListener("wheel", wheel, { passive: true });
    return () => {
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener("wheel", wheel);
    };
  }, [chat, scroller, canRead, error, read, cancel]);

  useEffect(() => {
    if (!scroller || !prefix.length || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const id = (entry.target as HTMLElement).dataset.historyOrigin;
          if (id && entry.isIntersecting && document.hasFocus()) {
            markConversationSeen(id);
            observer.unobserve(entry.target);
          }
        }
      },
      { root: scroller.el },
    );
    const observe = (node: Element) => {
      if (node.hasAttribute("data-history-origin")) observer.observe(node);
      node.querySelectorAll("[data-history-origin]").forEach((el) => observer.observe(el));
    };
    const changes = new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) if (node instanceof Element) observe(node);
      }
    });
    observe(scroller.el);
    changes.observe(scroller.el, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      changes.disconnect();
    };
  }, [scroller, prefix]);

  const latest = () => {
    cancel();
    lastLive.current = null;
    setError(false);
    setEnded(false);
    setBoundary(chat?.older_boundary);
    focus.current = null;
    requested.current = chat?.openedId ?? null;
    setWindow({ chat, pages: empty });
    if (scroller)
      requestAnimationFrame(() => {
        scroller.state.isAtBottom = true;
        scroller.state.escapedFromLock = false;
        scroller.el.scrollTop = scroller.el.scrollHeight;
      });
  };

  return {
    chat,
    prefix,
    dividers,
    loadWindow,
    findWindow,
    retry: () => void read(...failed.current),
    read,
    latest,
    gap,
    busy,
    error,
    boundary,
    canRead,
  };
}
