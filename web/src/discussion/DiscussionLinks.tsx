import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { MessagesSquare, Hourglass } from "lucide-react";
import { useEffect, useRef, useState, type MouseEventHandler } from "react";
import { Link, useSearchParams } from "@/lib/routing";
import { getCurrentUserId } from "@/lib/identity";
import { discussionUrl, listDiscussions, statusLabel, getRecord } from "./api";

export function DiscussionRows({
  session,
  active,
  onNavigate,
}: {
  session: string;
  active: boolean;
  onNavigate: MouseEventHandler<HTMLAnchorElement>;
}) {
  const anchor = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(false);
  const [params] = useSearchParams();
  useEffect(() => {
    const element = anchor.current;
    if (!element) return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const rows = useInfiniteQuery({
    queryKey: ["session-discussions", session, getCurrentUserId()],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => listDiscussions(session, pageParam, signal),
    getNextPageParam: (page) => page.next_cursor,
    enabled: visible,
    staleTime: 30000,
    retry: false,
    refetchInterval: (query) => {
      if (!visible || query.state.status === "error") return false;
      if (query.state.data?.pages.some((page) => page.items.some((row) => !row.read_only)))
        return 10000;
      return active ? 30000 : 120000;
    },
  });
  return (
    <>
      <span
        ref={anchor}
        aria-hidden="true"
        className="pointer-events-none absolute top-0 size-px"
      />
      {rows.data?.pages
        .flatMap((page) => page.items)
        .map((row) => (
          <Link
            key={row.id}
            to={discussionUrl(session, row.id)}
            onClick={onNavigate}
            onMouseDown={(e) => e.stopPropagation()}
            onTouchStart={(e) => e.stopPropagation()}
            aria-current={params.get("discussion") === row.id ? "page" : undefined}
            className="ml-6 flex min-h-8 items-center gap-1.5 rounded-md px-2 text-xs hover:bg-accent aria-[current=page]:bg-primary/10 aria-[current=page]:text-primary"
            title={row.question}
          >
            <MessagesSquare className="size-3.5 shrink-0 text-primary" />
            <span className="truncate">讨论 · {row.question}</span>
            <span
              className={
                row.status === "asking"
                  ? "ml-auto shrink-0 text-amber-600 dark:text-amber-400"
                  : "ml-auto shrink-0 text-muted-foreground"
              }
            >
              {statusLabel(row)}
            </span>
          </Link>
        ))}
      {rows.hasNextPage && (
        <button
          type="button"
          className="ml-8 p-1 text-xs"
          disabled={rows.isFetchingNextPage}
          onClick={() => void rows.fetchNextPage()}
        >
          更多讨论
        </button>
      )}
    </>
  );
}

export function HeldMessageBanner({ label }: { label: string }) {
  const match = /^(active|releasing)@([^@]+)@\d+$/.exec(label);
  const id = match?.[2];
  const { data } = useQuery({
    queryKey: ["discussion-focus", id, getCurrentUserId()],
    enabled: !!id,
    queryFn: async ({ signal }) => {
      const record = await getRecord(id!, signal);
      return { question: record.question, starting_session_id: record.starting_session_id };
    },
    retry: false,
    gcTime: 0,
  });
  if (!match || !id) return null;
  return (
    <div
      role="status"
      className="mt-[calc(var(--omnigent-header-height)+var(--omnigent-inset-top))] flex items-center gap-2 border-b bg-primary/5 px-4 py-2 text-sm"
    >
      <Hourglass className="size-4 shrink-0 text-primary" />
      <div className="min-w-0 flex-1">
        <strong>{match[1] === "active" ? "正在参加讨论" : "正在按顺序补发暂存消息"}</strong>
        {data && (
          <span className="block truncate" title={data.question}>
            {data.question}
          </span>
        )}
        {match[1] === "active" && (
          <p className="text-xs text-muted-foreground">
            发到本会话的消息会暂存，散会后按顺序送达。
          </p>
        )}
      </div>
      {data && (
        <Link className="shrink-0 text-primary" to={discussionUrl(data.starting_session_id, id)}>
          查看讨论
        </Link>
      )}
    </div>
  );
}

export function ArchivedDiscussionLinks({ session, seatOf }: { session: string; seatOf?: string }) {
  const parent = useQuery({
    queryKey: ["archived-seat", seatOf, getCurrentUserId()],
    enabled: !!seatOf,
    queryFn: async ({ signal }) => {
      const record = await getRecord(seatOf!, signal);
      return { question: record.question, session: record.starting_session_id };
    },
    gcTime: 0,
    retry: false,
  });
  const rows = useInfiniteQuery({
    queryKey: ["archive-discussions", session, getCurrentUserId()],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => listDiscussions(session, pageParam, signal),
    getNextPageParam: (page) => page.next_cursor,
    gcTime: 0,
    retry: false,
  });
  const items = rows.isError ? [] : (rows.data?.pages.flatMap((page) => page.items) ?? []);
  if (!seatOf && !items.length && !rows.isError) return null;
  return (
    <nav
      aria-label="归档讨论"
      className="max-h-32 shrink-0 overflow-y-auto border-b px-3 py-2 text-sm"
    >
      {seatOf &&
        (parent.data && !parent.isError && parent.isFetchedAfterMount ? (
          <Link
            className="block truncate text-primary hover:underline"
            to={discussionUrl(parent.data.session, seatOf)}
          >
            参与讨论 · {parent.data.question}
          </Link>
        ) : (
          <span className="text-muted-foreground">讨论席位{parent.isError && " · 记录不可用"}</span>
        ))}
      {items.map((row) => (
        <Link
          key={row.id}
          className="block truncate text-primary hover:underline"
          to={discussionUrl(session, row.id)}
        >
          讨论 · {row.question}
        </Link>
      ))}
      {rows.isError ? (
        <button type="button" disabled={rows.isFetching} onClick={() => void rows.refetch()}>
          讨论加载失败，重试
        </button>
      ) : (
        rows.hasNextPage && (
          <button
            type="button"
            disabled={rows.isFetchingNextPage}
            onClick={() => void rows.fetchNextPage()}
          >
            更多讨论
          </button>
        )
      )}
    </nav>
  );
}
