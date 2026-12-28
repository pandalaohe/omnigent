import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import {
  planGraphRevision,
  planWorkflowId,
  resolveStepLinks,
  sessionJournalKey,
  sessionTaskList,
  type JournalPage,
} from "@/lib/sessionJournal";
import { noteSessionStreamClosed, noteSessionStreamOpen } from "@/lib/sessionStreamSignals";
import { journalEntry, journalPage, journalPlan } from "@/test/journalFixtures";
import {
  applyJournalEntry,
  catchUpSessionJournal,
  JOURNAL_FALLBACK_REFETCH_MS,
  LINKED_SUMMARY_POLL_MS,
  useExternalLinkedSummaryPolling,
  useSessionJournal,
} from "./useSessionJournal";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const SESSION = "conv_journal";
const RUN = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d";

let queryClient: QueryClient;
// Pages for plain reads, in order, and the page a `kind=` read gets.
let queued: JournalPage[];
let byKind: Record<string, JournalPage>;

function wrapper({ children }: PropsWithChildren) {
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

function respond(...pages: JournalPage[]) {
  queued.push(...pages);
}

function requestedQueries(): URLSearchParams[] {
  return vi
    .mocked(authenticatedFetch)
    .mock.calls.map(([url]) => new URL(String(url), "http://test").searchParams);
}

beforeEach(() => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queued = [];
  byKind = {};
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
    const params = new URL(String(url), "http://test").searchParams;
    const kind = params.get("kind");
    const step = params.get("step") ?? params.get("after");
    const page = kind ? byKind[step ? `${kind}:${step}` : kind] : queued.shift();
    return new Response(JSON.stringify(page ?? journalPage([])));
  });
});

afterEach(() => {
  vi.useRealTimers();
  noteSessionStreamClosed(SESSION);
});

describe("useSessionJournal", () => {
  it.each([0, 78])(
    "loads a 78-step plan with %i dispatches without per-step fanout",
    async (count) => {
      const ids = Array.from({ length: 78 }, (_, i) => `step-${i}`);
      const plan = journalPlan(0, ...ids.map((id): [string] => [id]));
      const statuses = ids.map((step, i) =>
        journalEntry(i + 1, { kind: "status", step, content: { status: "done" } }),
      );
      const dispatches = ids
        .slice(0, count)
        .map((step, i) =>
          journalEntry(i + 100, { kind: "dispatch", step, content: { session_id: `worker-${i}` } }),
        );
      const rows = [plan, ...statuses, ...dispatches].reverse();
      let active = 0;
      let peak = 0;
      vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
        const params = new URL(String(url), "http://test").searchParams;
        const kind = params.get("kind");
        const step = params.get("step");
        const matching = rows.filter(
          (entry) => entry.kind === kind && (!step || step === entry.step),
        );
        peak = Math.max(peak, ++active);
        await Promise.resolve();
        active--;
        const data = kind ? matching.slice(0, Number(params.get("limit"))) : [journalEntry(300)];
        return new Response(JSON.stringify(journalPage(data, { has_more: !kind })));
      });
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      await waitFor(() => expect(result.current.hydrated).toBe(true));
      expect(result.current.entries.filter((entry) => entry.kind === "status")).toHaveLength(78);
      expect(resolveStepLinks(result.current.entries).size).toBe(count);
      expect(requestedQueries()).toHaveLength(5);
      expect(peak).toBeLessThanOrEqual(4);
    },
  );

  it.each([650, 1300])(
    "keeps quiet steps in shared reads behind %i updates to one step",
    async (extra) => {
      const steps = Array.from({ length: 78 }, (_, i): [string] => [`s${i}`]);
      const plan = journalPlan(0, ...steps);
      const rows = Array.from({ length: steps.length + extra }, (_, i) => {
        const step = steps[i]?.[0] ?? "s0";
        return [
          journalEntry(i * 2 + 1, { kind: "status", step, content: { status: "done" } }),
          journalEntry(i * 2 + 2, { kind: "dispatch", step, content: { session_id: `peer-${i}` } }),
        ];
      })
        .flat()
        .reverse();
      vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
        const q = new URL(String(url), "http://test").searchParams;
        const kind = q.get("kind");
        if (!kind)
          return new Response(
            JSON.stringify(journalPage([journalEntry(4000)], { has_more: true })),
          );
        if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
        const cut = rows.find((r) => r.id === q.get("after"))?.position ?? Infinity;
        const matches = rows.filter(
          (r) =>
            r.position < cut && r.kind === kind && (!q.has("step") || q.get("step") === r.step),
        );
        const data = matches.slice(0, Number(q.get("limit")));
        return new Response(
          JSON.stringify(journalPage(data, { has_more: matches.length > data.length })),
        );
      });
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      await waitFor(() => expect(result.current.hydrated).toBe(true));
      expect(result.current.entries.filter((e) => e.kind === "status")).toHaveLength(78);
      expect(
        result.current.entries.filter((e) => e.kind === "dispatch" && e.step === "s0"),
      ).toHaveLength(Math.min(extra + 1, 1000));
      expect(resolveStepLinks(result.current.entries).get("s77")).toEqual(["peer-77"]);
      expect(requestedQueries().filter((q) => q.has("step"))).toHaveLength(0);
      expect(requestedQueries().length).toBeLessThanOrEqual(13);
    },
  );

  it("continues from shared cursors for quiet steps, retaining only current links and latest statuses", async () => {
    const steps = ["busy", "quiet", "relinked", "redacted", "cleared", "new", "last"];
    const plan = journalPlan(0, ...steps.map((id): [string] => [id]));
    const latest = journalEntry(3905, {
      kind: "status",
      step: "busy",
      content: { status: "done" },
    });
    const quiet = journalEntry(1, { kind: "status", step: "quiet", content: { status: "done" } });
    const oldLink = journalEntry(2, {
      kind: "dispatch",
      step: "quiet",
      content: { session_id: "old" },
    });
    const relink = journalEntry(3904, {
      kind: "status",
      step: "relinked",
      content: { status: "started", linked_sessions: ["manual"] },
    });
    const clear = journalEntry(3903, {
      kind: "status",
      step: "cleared",
      content: { status: "started", linked_sessions: [] },
    });
    const hidden = journalEntry(3901, {
      kind: "dispatch",
      step: "redacted",
      content: { redacted: true },
    });
    const dropped = journalEntry(3902, {
      kind: "dispatch",
      step: "dropped",
      content: { session_id: "unused" },
    });
    const rows = [
      plan,
      quiet,
      oldLink,
      journalEntry(3, { kind: "dispatch", step: "relinked", content: { session_id: "previous" } }),
      journalEntry(4, { kind: "dispatch", step: "cleared", content: { session_id: "removed" } }),
      relink,
      clear,
      hidden,
      dropped,
      latest,
      ...Array.from({ length: 1805 }, (_, i) =>
        journalEntry(i + 10, {
          kind: "status",
          step: "busy",
          content: { status: "started" },
        }),
      ),
      ...Array.from({ length: 1805 }, (_, i) =>
        journalEntry(i + 2000, {
          kind: "dispatch",
          step: "busy",
          content: { session_id: "worker" },
        }),
      ),
    ].sort((a, b) => b.position - a.position);
    let active = 0;
    let peak = 0;
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const params = new URL(String(url), "http://test").searchParams;
      const kind = params.get("kind");
      const step = params.get("step");
      const cut = rows.find((r) => r.id === params.get("after"))?.position ?? Infinity;
      const limit = Number(params.get("limit"));
      const matches = rows.filter(
        (r) => r.position < cut && r.kind === kind && (!step || r.step === step),
      );
      const data = kind ? matches.slice(0, limit) : [journalEntry(5000)];
      peak = Math.max(peak, ++active);
      await Promise.resolve();
      active--;
      return new Response(
        JSON.stringify(
          journalPage(data, {
            has_more: !kind || matches.length > limit,
            linked_sessions: Object.fromEntries(
              data.flatMap((entry) =>
                entry.content.session_id
                  ? [[entry.content.session_id, { id: entry.content.session_id }]]
                  : [],
              ),
            ),
          }),
        ),
      );
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    const links = resolveStepLinks(result.current.entries);
    expect(links.get("quiet")).toEqual(["old"]);
    expect(links.get("relinked")).toEqual(["manual"]);
    expect(links.get("redacted")).toEqual(["redacted:hidden"]);
    expect(links.get("cleared")).toEqual([]);
    expect(result.current.linkedSessions?.previous?.id).toBe("previous");
    expect(result.current.linkedSessions?.removed?.id).toBe("removed");
    expect(links.has("dropped")).toBe(false);
    expect(result.current.linkedSessions?.old?.id).toBe("old");
    expect(result.current.entries.filter((e) => e.kind === "status" && e.step === "busy")).toEqual([
      latest,
    ]);
    expect(result.current.entries).toContainEqual(quiet);
    expect(
      sessionTaskList(result.current.entries, [], true).progress.find((p) => p.step.id === "quiet")
        ?.status?.created_at,
    ).toBe(quiet.created_at);
    expect(peak).toBeLessThanOrEqual(4);
    const targeted = requestedQueries().filter((q) => q.has("step"));
    expect(targeted.some((q) => q.get("step") === "quiet")).toBe(true);
    expect(targeted.every((q) => q.has("after"))).toBe(true);
    const targetedDispatch = requestedQueries().filter(
      (q) => q.get("kind") === "dispatch" && q.has("step"),
    );
    expect(targetedDispatch.find((q) => q.get("step") === "quiet")?.get("limit")).toBe("400");
    expect(targetedDispatch.find((q) => q.get("step") === "relinked")?.get("limit")).toBe("100");
  });

  it("reads dense mixed updates through widened shared pages without per-step fanout", async () => {
    const steps = Array.from({ length: 10 }, (_, i) => `s${i}`);
    const plan = journalPlan(0, ...steps.map((id): [string] => [id]));
    const rows = [plan];
    let position = 1;
    for (const step of steps.slice(1)) {
      rows.push(journalEntry(position++, { kind: "status", step, content: { status: "done" } }));
      rows.push(
        journalEntry(position++, {
          kind: "dispatch",
          step,
          content: { session_id: `peer-${step}` },
        }),
      );
    }
    for (let i = 0; i < 2000; i++) {
      rows.push(
        journalEntry(position++, {
          kind: i % 2 === 0 ? "status" : "dispatch",
          step: "s0",
          content:
            i % 2 === 0
              ? { status: i === 1998 ? "done" : "started" }
              : { session_id: `peer-hot-${i}` },
        }),
      );
    }
    rows.sort((a, b) => b.position - a.position);
    let active = 0;
    let peak = 0;
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const q = new URL(String(url), "http://test").searchParams;
      const kind = q.get("kind");
      if (!kind) {
        return new Response(JSON.stringify(journalPage([journalEntry(5000)], { has_more: true })));
      }
      if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
      if (kind === "plan_status") return new Response(JSON.stringify(journalPage([])));
      const cut = rows.find((r) => r.id === q.get("after"))?.position ?? Infinity;
      const step = q.get("step");
      const limit = Number(q.get("limit"));
      const matches = rows.filter(
        (r) => r.position < cut && r.kind === kind && (step === null || step === r.step),
      );
      const data = matches.slice(0, limit);
      peak = Math.max(peak, ++active);
      await Promise.resolve();
      active--;
      return new Response(
        JSON.stringify(
          journalPage(data, {
            has_more: matches.length > limit,
            linked_sessions: Object.fromEntries(
              data.flatMap((entry) =>
                entry.content.session_id
                  ? [[entry.content.session_id, { id: entry.content.session_id }]]
                  : [],
              ),
            ),
          }),
        ),
      );
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    const statuses = result.current.entries.filter((entry) => entry.kind === "status");
    expect(statuses).toHaveLength(10);
    expect(statuses.find((entry) => entry.step === "s0")?.content.status).toBe("done");
    const dispatches = result.current.entries.filter((entry) => entry.kind === "dispatch");
    expect(dispatches.filter((entry) => entry.step === "s0")).toHaveLength(1000);
    expect(resolveStepLinks(result.current.entries).get("s9")).toEqual(["peer-s9"]);
    expect(requestedQueries().filter((q) => q.has("step"))).toHaveLength(0);
    expect(requestedQueries().filter((q) => q.get("kind") === "status")).toHaveLength(4);
    expect(requestedQueries().filter((q) => q.get("kind") === "dispatch")).toHaveLength(4);
    expect(
      requestedQueries()
        .find((q) => q.get("kind") === "status")
        ?.get("limit"),
    ).toBe("100");
    expect(
      requestedQueries()
        .filter((q) => q.get("kind") === "status")[1]
        ?.get("limit"),
    ).toBe("400");
    expect(peak).toBeLessThanOrEqual(4);
    const positions = result.current.entries.map((entry) => entry.position);
    expect(positions).toEqual([...positions].sort((a, b) => a - b));
    expect(new Set(positions).size).toBe(positions.length);
  });

  it("aligns relinked fallback pages after a partial shared scan", async () => {
    const steps = ["s0", "s1", "s2", "s3", "relinkme"];
    const plan = journalPlan(0, ...steps.map((id): [string] => [id]));
    const relink = journalEntry(2000, {
      kind: "status",
      step: "relinkme",
      content: { status: "started", linked_sessions: ["manual"] },
    });
    const rows: ReturnType<typeof journalEntry>[] = [plan, relink];
    for (let i = 0; i < 50; i += 1) {
      rows.push(
        journalEntry(3001 + i, {
          kind: "dispatch",
          step: "relinkme",
          content: { session_id: `shared-${i}` },
        }),
      );
    }
    for (let i = 0; i < 600; i += 1) {
      rows.push(
        journalEntry(3051 + i, { kind: "dispatch", step: "s0", content: { session_id: "s0" } }),
      );
    }
    for (let i = 0; i < 600; i += 1) {
      rows.push(
        journalEntry(3651 + i, { kind: "dispatch", step: "s1", content: { session_id: "s1" } }),
      );
    }
    for (let i = 0; i < 450; i += 1) {
      rows.push(
        journalEntry(4251 + i, { kind: "dispatch", step: "s2", content: { session_id: "s2" } }),
      );
    }
    for (let i = 0; i < 80; i += 1) {
      rows.push(
        journalEntry(2001 + i, {
          kind: "dispatch",
          step: "relinkme",
          content: { session_id: `above-${i}` },
        }),
      );
    }
    for (let i = 0; i < 120; i += 1) {
      rows.push(
        journalEntry(1999 - i, {
          kind: "dispatch",
          step: "relinkme",
          content: { session_id: `below-${i}` },
        }),
      );
    }
    rows.sort((a, b) => b.position - a.position);
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const q = new URL(String(url), "http://test").searchParams;
      const kind = q.get("kind");
      if (!kind) {
        return new Response(JSON.stringify(journalPage([journalEntry(10000)], { has_more: true })));
      }
      if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
      const step = q.get("step");
      const cut = rows.find((entry) => entry.id === q.get("after"))?.position ?? Infinity;
      const limit = Number(q.get("limit"));
      const matches = rows.filter(
        (entry) => entry.position < cut && entry.kind === kind && (!step || entry.step === step),
      );
      const data = matches.slice(0, limit);
      return new Response(
        JSON.stringify(journalPage(data, { has_more: matches.length > data.length })),
      );
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    const relinked = result.current.entries.filter(
      (entry) => entry.kind === "dispatch" && entry.step === "relinkme",
    );
    expect(relinked).toHaveLength(200);
    expect(relinked[0]?.position).toBe(1930);
    expect(
      requestedQueries()
        .filter((q) => q.get("kind") === "dispatch" && q.get("step") === "relinkme")
        .map((q) => q.get("limit")),
    ).toEqual(["50", "100"]);
  });

  it("frees a fallback lane when a step finishes instead of waiting for a slow sibling", async () => {
    const steps = ["hot", "s1", "s2", "s3", "s4", "s5"];
    const plan = journalPlan(0, ...steps.map((id): [string] => [id]));
    const hot = journalEntry(500, { kind: "status", step: "hot", content: { status: "done" } });
    let releaseSlow!: (response: Response) => void;
    let fifthStarted = false;
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const q = new URL(String(url), "http://test").searchParams;
      const kind = q.get("kind");
      if (!kind) {
        return new Response(JSON.stringify(journalPage([journalEntry(900)], { has_more: true })));
      }
      if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
      if (kind === "status" && q.get("step") === null) {
        return new Response(
          JSON.stringify(journalPage([hot], { has_more: true, last_id: hot.id })),
        );
      }
      if (kind === "status" && q.get("step") === "s1") {
        return new Promise<Response>((resolve) => {
          releaseSlow = resolve;
        });
      }
      if (kind === "status" && q.get("step") === "s5") fifthStarted = true;
      return new Response(JSON.stringify(journalPage([])));
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(fifthStarted).toBe(true));
    expect(releaseSlow).toBeTypeOf("function");
    expect(result.current.isLoading).toBe(true);
    await act(async () => releaseSlow(new Response(JSON.stringify(journalPage([])))));
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    const sharedStatus = requestedQueries().filter(
      (q) => q.get("kind") === "status" && q.get("step") === null,
    );
    expect(sharedStatus).toHaveLength(5);
    expect(sharedStatus[1]?.get("limit")).toBe("400");
    expect(
      requestedQueries()
        .find((q) => q.get("kind") === "status" && q.get("step") === "s1")
        ?.get("limit"),
    ).toBe("1");
  });

  it("settles outstanding step reads before surfacing a batch failure for retry", async () => {
    const plan = journalPlan(0, ["failed"], ["slow"]);
    byKind.plan = journalPage([plan]);
    respond(journalPage([journalEntry(120)], { has_more: true }));
    let finish!: (response: Response) => void;
    const fetch = vi.mocked(authenticatedFetch).getMockImplementation()!;
    vi.mocked(authenticatedFetch).mockImplementation((...args) => {
      const step = new URL(String(args[0]), "http://test").searchParams.get("step");
      if (step === "failed") return Promise.resolve(new Response(null, { status: 500 }));
      if (step === "slow")
        return new Promise<Response>((resolve) => {
          finish = resolve;
        });
      return fetch(...args);
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(finish).toBeTypeOf("function"));
    expect(result.current.error).toBeNull();
    await act(async () => finish(new Response(JSON.stringify(journalPage([])))));
    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
  });

  it("settles a six-step fallback pool when a lane rejects after slot reuse", async () => {
    const steps = ["hot", "s1", "s2", "s3", "s4", "s5", "s6"];
    const plan = journalPlan(0, ...steps.map((id): [string] => [id]));
    const hot = journalEntry(500, { kind: "status", step: "hot", content: { status: "done" } });
    const requested: string[] = [];
    let rejectS1!: (reason: unknown) => void;
    let resolveS3!: (response: Response) => void;
    let resolveS4!: (response: Response) => void;
    let resolveS5!: (response: Response) => void;
    const unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown) => {
      unhandled.push(reason);
    };
    process.on("unhandledRejection", onUnhandled);
    try {
      vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
        const q = new URL(String(url), "http://test").searchParams;
        const kind = q.get("kind");
        if (!kind) {
          return new Response(JSON.stringify(journalPage([journalEntry(900)], { has_more: true })));
        }
        if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
        if (kind === "status" && q.get("step") === null) {
          return new Response(
            JSON.stringify(journalPage([hot], { has_more: true, last_id: hot.id })),
          );
        }
        if (kind === "status") {
          const step = q.get("step")!;
          requested.push(step);
          if (step === "s1") {
            return new Promise<Response>((_, reject) => {
              rejectS1 = reject;
            });
          }
          if (step === "s2") return new Response(JSON.stringify(journalPage([])));
          if (step === "s3") {
            return new Promise<Response>((resolve) => {
              resolveS3 = resolve;
            });
          }
          if (step === "s4") {
            return new Promise<Response>((resolve) => {
              resolveS4 = resolve;
            });
          }
          if (step === "s5") {
            return new Promise<Response>((resolve) => {
              resolveS5 = resolve;
            });
          }
        }
        return new Response(JSON.stringify(journalPage([])));
      });
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      await waitFor(() => expect(requested).toContain("s5"));
      expect(requested).toEqual(["s1", "s2", "s3", "s4", "s5"]);
      const failure = new Error("fallback status failed");
      await act(async () => {
        rejectS1(failure);
        await Promise.resolve();
      });
      expect(result.current.error).toBeNull();
      expect(requested).not.toContain("s6");
      await act(async () => {
        resolveS3(new Response(JSON.stringify(journalPage([]))));
        resolveS4(new Response(JSON.stringify(journalPage([]))));
      });
      expect(result.current.error).toBeNull();
      await act(async () => {
        resolveS5(new Response(JSON.stringify(journalPage([]))));
      });
      await waitFor(() => expect(result.current.error).toBe(failure));
      expect(requested).toEqual(["s1", "s2", "s3", "s4", "s5"]);
      expect(unhandled).toEqual([]);
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
  });

  it("reuses the supplement on switching back and refreshes it once on replan", async () => {
    noteSessionStreamOpen(SESSION, false);
    const plan = journalPlan(0, ["one"], ["two"], ["three"]);
    const next = journalPlan(151, ["one"], ["two"], ["four"]);
    const status = journalEntry(152, { kind: "status", step: "four", content: { status: "done" } });
    byKind = { plan: journalPage([plan]) };
    respond(journalPage([journalEntry(150)], { has_more: true }));
    const hook = renderHook(({ id }) => useSessionJournal(id, true), {
      wrapper,
      initialProps: { id: SESSION },
    });
    await waitFor(() => expect(hook.result.current.hydrated).toBe(true));
    /* oxlint-disable no-await-in-loop -- each switch must finish before the next remount */
    for (let i = 0; i < 3; i++) {
      respond(journalPage([journalEntry(0)]), journalPage([]));
      hook.rerender({ id: `other-${i}` });
      await waitFor(() => expect(hook.result.current.entries).toHaveLength(1));
      hook.rerender({ id: SESSION });
      await waitFor(() => expect(hook.result.current.entries).toContainEqual(plan));
    }
    /* oxlint-enable no-await-in-loop */
    expect(requestedQueries().filter((q) => q.get("kind") === "status")).toHaveLength(1);
    byKind = { plan: journalPage([next]), status: journalPage([status]) };
    act(() => applyJournalEntry(queryClient, SESSION, next));
    await waitFor(() => expect(hook.result.current.entries).toContainEqual(status));
    expect(requestedQueries().filter((q) => q.get("kind") === "status")).toHaveLength(2);
  });

  it("loads the newest page, then older pages only on request", async () => {
    respond(journalPage([journalEntry(2), journalEntry(1)]));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.entries).toHaveLength(2));
    expect(result.current.entries.map((entry) => entry.position)).toEqual([1, 2]);
    expect(result.current.hasOlder).toBe(false);
    expect(requestedQueries().map((query) => Object.fromEntries(query))).toEqual([
      { order: "desc", limit: "100" },
    ]);
  });

  it("keeps the newest page and retries a failed older cursor in place", async () => {
    const newest = journalEntry(1);
    respond(journalPage([newest], { has_more: true }));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(new Response(null, { status: 503 }));
    act(() => result.current.loadOlder());
    await waitFor(() => expect(result.current.olderError).toBeInstanceOf(Error));
    expect(result.current.entries).toEqual([newest]);
    expect(result.current.error).toBeNull();
    expect(result.current.olderCursor).toBe(newest.id);
    respond(journalPage([journalEntry(0)]));
    act(() => result.current.loadOlder());
    await waitFor(() => expect(result.current.entries).toHaveLength(2));
    expect(result.current.olderError).toBeNull();
    expect(
      requestedQueries()
        .slice(-2)
        .map((query) => query.get("after")),
    ).toEqual([newest.id, newest.id]);
  });

  it("clears cached journal rows if an older page denies access", async () => {
    respond(journalPage([journalEntry(1)], { has_more: true }));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    let resolve!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const delayed = catchUpSessionJournal(queryClient, SESSION);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(new Response(null, { status: 403 }));
    act(() => result.current.loadOlder());
    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
    expect(queryClient.getQueryData(sessionJournalKey(SESSION))).toBeUndefined();
    act(() => applyJournalEntry(queryClient, SESSION, journalEntry(2)));
    expect(result.current.entries).toEqual([]);
    respond(journalPage([journalEntry(3)]));
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.entries).toEqual([journalEntry(3)]));
    await act(async () => {
      resolve(new Response(JSON.stringify(journalPage([journalEntry(2)]))));
      await delayed;
    });
    expect(result.current.entries).toEqual([journalEntry(3)]);
  });

  it("reads the newest plan and statuses when older pages exist", async () => {
    const workflowId = "0123456789abcdef0123456789abcdef";
    const boundary = journalEntry(0, {
      kind: "plan_status",
      workflow_id: workflowId,
      content: { status: "started" },
    });
    const origin = { ...journalPlan(1, ["a"], ["b"]), workflow_id: workflowId };
    const plan = journalPlan(3, ["a"], ["b"]);
    plan.content.graph_revision = 3;
    const done = journalEntry(2, { kind: "status", step: "a", content: { status: "done" } });
    const busy = Array.from({ length: 1001 }, (_, index) =>
      journalEntry(index + 4, { kind: "status", step: "b", content: { status: "started" } }),
    ).reverse();
    byKind = {
      plan: journalPage([plan]),
      status: journalPage(busy.slice(0, 1000), { has_more: true }),
      "status:a": journalPage([done]),
      "status:b": journalPage([busy[0]]),
      plan_status: journalPage([boundary]),
      "plan:e0": journalPage([origin]),
    };
    respond(journalPage([busy[0]], { has_more: true }));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() =>
      expect(result.current.entries.map((entry) => entry.position)).toEqual([0, 1, 2, 3, 1004]),
    );
    expect(planWorkflowId(result.current.entries)).toBe(workflowId);
    expect(planGraphRevision(result.current.entries)).toBe(3);
    expect(result.current.hasOlder).toBe(true);
    expect(requestedQueries().map((query) => Object.fromEntries(query))).toEqual([
      { order: "desc", limit: "100" },
      { kind: "plan", order: "desc", limit: "1" },
      { kind: "status", step: "a", order: "desc", limit: "1" },
      { kind: "status", step: "b", order: "desc", limit: "1" },
      { kind: "dispatch", step: "a", order: "desc", limit: "400" },
      { kind: "dispatch", step: "b", order: "desc", limit: "400" },
      { kind: "plan_status", order: "desc", limit: "1" },
      { kind: "plan", order: "asc", after: "e0", limit: "1" },
    ]);

    respond(journalPage(busy.slice(1, 101), { has_more: true }));
    act(() => result.current.loadOlder());
    await waitFor(() => expect(result.current.entries).toHaveLength(105));
    expect(requestedQueries()[8].get("after")).toBe("e1004");
    expect(result.current.entries).toContainEqual(done);
  });

  it("loads dispatch entries and hydrated linkedSessions even across pagination (>100 entries)", async () => {
    const plan = journalPlan(0, ["inspect"]);
    const dispatch = journalEntry(1, {
      kind: "dispatch",
      step: "inspect",
      author: { type: "omnigent" },
      content: { session_id: "conv_child_old" },
    });
    const busy = Array.from({ length: 105 }, (_, index) =>
      journalEntry(index + 2, { kind: "status", step: "inspect", content: { status: "started" } }),
    ).reverse();
    byKind = {
      plan: journalPage([plan]),
      "status:inspect": journalPage([busy[0]]),
      "dispatch:inspect": {
        ...journalPage([dispatch]),
        linked_sessions: {
          conv_child_old: {
            id: "conv_child_old",
            title: "worker:inspect",
            busy: true,
            pending_elicitations_count: 0,
          },
        },
      },
      plan_status: journalPage([]),
    };
    respond(journalPage([busy[0]], { has_more: true }));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(resolveStepLinks(result.current.entries).get("inspect")).toEqual(["conv_child_old"]);
    expect(result.current.linkedSessions?.conv_child_old?.title).toBe("worker:inspect");
    expect(
      requestedQueries()
        .find((q) => q.get("kind") === "dispatch" && q.get("step") === "inspect")
        ?.get("limit"),
    ).toBe("400");
  });

  it("reads no run boundary when the loaded entries reach the journal's start", async () => {
    const workflowId = "0123456789abcdef0123456789abcdef";
    const boundary = journalEntry(0, {
      kind: "plan_status",
      workflow_id: workflowId,
      content: { status: "started" },
    });
    const origin = { ...journalPlan(1, ["a"], ["b"]), workflow_id: workflowId };
    respond(journalPage([journalPlan(2, ["a"], ["b"]), origin, boundary]));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(planWorkflowId(result.current.entries)).toBe(workflowId);
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  });

  it.each(["an internal gap", "older pages"])(
    "reads the run boundary when the loaded journal has %s",
    async (shape) => {
      if (shape === "older pages") {
        respond(journalPage([journalEntry(104)], { has_more: true }));
        byKind = { plan: journalPage([journalPlan(0, ["a"])]) };
      } else {
        respond(
          journalPage([journalEntry(4), journalPlan(3, ["a"]), journalEntry(1), journalEntry(0)]),
        );
      }
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      expect(requestedQueries().map((query) => query.get("kind"))).toContain("plan_status");
    },
  );

  it("adds live entries once, including entries written during an automation run", async () => {
    respond(journalPage([journalEntry(0)]));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.entries).toHaveLength(1));

    act(() => {
      applyJournalEntry(queryClient, SESSION, journalEntry(1));
      applyJournalEntry(queryClient, SESSION, journalEntry(1));
      applyJournalEntry(queryClient, SESSION, journalEntry(2, { scheduled_task_run_id: RUN }));
    });
    await waitFor(() =>
      expect(result.current.entries.map((entry) => entry.position)).toEqual([0, 1, 2]),
    );
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  });

  it.each(["live", "paginated"])("resets prior run progress in %s journals", async (mode) => {
    const original = journalPlan(0, ["a"]);
    const done = journalEntry(1, { kind: "status", step: "a", content: { status: "done" } });
    const boundary = journalEntry(2, { kind: "plan_status", content: { status: "started" } });
    const next = journalPlan(3, ["a"]);
    if (mode === "live") respond(journalPage([done, original]));
    else {
      respond(journalPage([journalEntry(104)], { has_more: true }));
      byKind = {
        plan: journalPage([next]),
        "status:a": journalPage([done]),
        plan_status: journalPage([boundary]),
      };
    }
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    if (mode === "live") {
      expect(sessionTaskList(result.current.entries, [], true).progress[0].state).toBe("done");
      byKind.plan_status = journalPage([boundary]);
      act(() => applyJournalEntry(queryClient, SESSION, next));
    }
    await waitFor(() =>
      expect(sessionTaskList(result.current.entries, [], true).progress[0].state).toBe("ready"),
    );
    expect(result.current.entries).toContainEqual(done);
    expect(result.current.entries).toContainEqual(boundary);
  });

  it.each(["initial", "refetch", "reset"])(
    "keeps live entries received during an older %s snapshot",
    async (phase) => {
      noteSessionStreamOpen(SESSION, false);
      let finish!: (response: Response) => void;
      const defer = () =>
        vi.mocked(authenticatedFetch).mockImplementationOnce(
          () =>
            new Promise<Response>((resolve) => {
              finish = resolve;
            }),
        );
      if (phase === "initial") defer();
      else respond(journalPage([journalEntry(0)]));
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      if (phase !== "initial") {
        await waitFor(() => expect(result.current.entries).toHaveLength(1));
        defer();
        act(() => {
          const filter = { queryKey: sessionJournalKey(SESSION), exact: true };
          if (phase === "reset") void queryClient.resetQueries(filter);
          else void queryClient.refetchQueries(filter);
        });
      }
      await waitFor(() => expect(finish).toBeTypeOf("function"));
      act(() => {
        applyJournalEntry(queryClient, SESSION, journalEntry(1));
        applyJournalEntry(queryClient, SESSION, journalEntry(1));
      });
      await act(async () => finish(new Response(JSON.stringify(journalPage([journalEntry(0)])))));
      await waitFor(() =>
        expect(result.current.entries.map((entry) => entry.position)).toEqual([0, 1]),
      );
    },
  );

  it.each(["plan", "status"])("reports a failed %s supplement and retries it", async (kind) => {
    const plan = journalPlan(0, ["a"]);
    const done = journalEntry(1, { kind: "status", step: "a", content: { status: "done" } });
    const newest = journalPage([journalEntry(2)], { has_more: true });
    byKind = { plan: journalPage([plan]), "status:a": journalPage([done]) };
    respond(newest);
    let failing = true;
    const fetch = vi.mocked(authenticatedFetch).getMockImplementation()!;
    vi.mocked(authenticatedFetch).mockImplementation((...args) => {
      const params = new URL(String(args[0]), "http://test").searchParams;
      return failing && params.get("kind") === kind
        ? Promise.resolve(new Response(null, { status: 500 }))
        : fetch(...args);
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
    expect(result.current.isLoading).toBe(false);
    expect(result.current.entries).toEqual([]);
    failing = false;
    respond(newest);
    act(() => result.current.retry());
    await waitFor(() =>
      expect(result.current.entries.map((entry) => entry.position)).toEqual([0, 1, 2]),
    );
    expect(result.current.error).toBeNull();
  });

  it.each(["fresh stream", "remount", "reenable"])(
    "catches up a cached journal after %s",
    async (transition) => {
      noteSessionStreamOpen(SESSION, false);
      respond(journalPage([journalEntry(0)]));
      const view = renderHook(({ enabled }) => useSessionJournal(SESSION, enabled), {
        wrapper,
        initialProps: { enabled: true },
      });
      await waitFor(() => expect(view.result.current.entries).toHaveLength(1));
      if (transition === "remount") view.unmount();
      else if (transition === "reenable") view.rerender({ enabled: false });
      act(() => noteSessionStreamClosed(SESSION));
      respond(journalPage([journalEntry(1)]));
      act(() => noteSessionStreamOpen(SESSION, false));
      const current =
        transition === "remount"
          ? renderHook(() => useSessionJournal(SESSION, true), { wrapper })
          : view;
      if (transition === "reenable") view.rerender({ enabled: true });
      await waitFor(() =>
        expect(current.result.current.entries.map((entry) => entry.position)).toEqual([0, 1]),
      );
      expect(requestedQueries()[1].get("after")).toBe("e0");
      expect(authenticatedFetch).toHaveBeenCalledTimes(2);
    },
  );

  it.each(["none", "automatic", "manual"])(
    "catches up after reopening, with %s recovery",
    async (recovery) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      noteSessionStreamOpen(SESSION, false);
      respond(journalPage([journalEntry(0)]));
      const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
      await waitFor(() => expect(result.current.entries).toHaveLength(1));

      // Open stream: no polling.
      await act(async () => vi.advanceTimersByTimeAsync(JOURNAL_FALLBACK_REFETCH_MS * 2));
      expect(authenticatedFetch).toHaveBeenCalledTimes(1);

      // Down: catch up every 30 s from the newest entry.
      act(() => noteSessionStreamClosed(SESSION));
      respond(journalPage([journalEntry(1)]));
      await act(async () => vi.advanceTimersByTimeAsync(JOURNAL_FALLBACK_REFETCH_MS));
      await waitFor(() => expect(result.current.entries).toHaveLength(2));
      expect(requestedQueries()[1].get("after")).toBe("e0");

      // Reopened: one catch-up, and polling stops.
      respond(journalPage([journalEntry(2)]));
      if (recovery !== "none") {
        vi.mocked(authenticatedFetch).mockResolvedValueOnce(new Response(null, { status: 500 }));
      }
      act(() => noteSessionStreamOpen(SESSION, true));
      if (recovery !== "none") {
        await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
        expect(result.current.entries.map((entry) => entry.position)).toEqual([0, 1]);
        if (recovery === "manual") act(() => result.current.retry());
        else await act(async () => vi.advanceTimersByTimeAsync(JOURNAL_FALLBACK_REFETCH_MS));
      }
      await waitFor(() => expect(result.current.entries).toHaveLength(3));
      expect(result.current.error).toBeNull();
      expect(requestedQueries()[2].get("after")).toBe("e1");
      await act(async () => vi.advanceTimersByTimeAsync(JOURNAL_FALLBACK_REFETCH_MS * 2));
      expect(authenticatedFetch).toHaveBeenCalledTimes(recovery === "none" ? 3 : 4);
    },
  );

  it("reads nothing while disabled or for a provisional session", () => {
    renderHook(() => useSessionJournal(SESSION, false), { wrapper });
    renderHook(() => useSessionJournal("temp:pending", true), { wrapper });
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(queryClient.getQueryData(sessionJournalKey(SESSION))).toBeUndefined();
  });

  it("merges catch-up linked_sessions and hydrates live SSE dispatch links", async () => {
    noteSessionStreamOpen(SESSION, false);
    const plan = journalPlan(0, ["build"]);
    respond(journalPage([plan], { linked_sessions: {} }));
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.entries).toHaveLength(1));

    // Catch-up merges linked_sessions even when new entries arrive over after-cursor sync.
    act(() => noteSessionStreamClosed(SESSION));
    respond(
      journalPage(
        [
          journalEntry(1, {
            kind: "dispatch",
            step: "build",
            author: { type: "omnigent" },
            content: { session_id: "peer-catchup" },
          }),
        ],
        {
          linked_sessions: {
            "peer-catchup": {
              id: "peer-catchup",
              title: "Catchup Worker",
              busy: true,
              pending_elicitations_count: 0,
            },
          },
        },
      ),
    );
    act(() => noteSessionStreamOpen(SESSION, false));
    await waitFor(() =>
      expect(result.current.linkedSessions?.["peer-catchup"]?.title).toBe("Catchup Worker"),
    );

    // Burst live SSE dispatch entries lacking summaries coalesce into bounded single-flight hydration
    // without passing dynamic cache keys or merging entries over a catch-up gap.
    const liveDispatch1 = journalEntry(2, {
      kind: "dispatch",
      step: "build",
      author: { type: "omnigent" },
      content: { session_id: "peer-live-1" },
    });
    const liveDispatch2 = journalEntry(3, {
      kind: "dispatch",
      step: "build",
      author: { type: "omnigent" },
      content: { session_id: "peer-live-2" },
    });
    let releaseHydration!: (value: Response) => void;
    vi.mocked(authenticatedFetch).mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          releaseHydration = resolve;
        }),
    );
    const fetchesBeforeBurst = vi.mocked(authenticatedFetch).mock.calls.length;
    act(() => applyJournalEntry(queryClient, SESSION, liveDispatch1));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(fetchesBeforeBurst + 1));
    respond(
      journalPage([liveDispatch2, liveDispatch1], {
        linked_sessions: {
          "peer-live-1": {
            id: "peer-live-1",
            title: "Live Peer 1",
            busy: true,
            pending_elicitations_count: 0,
          },
          "peer-live-2": {
            id: "peer-live-2",
            title: "Live Peer 2",
            busy: true,
            pending_elicitations_count: 0,
          },
        },
      }),
    );
    act(() => applyJournalEntry(queryClient, SESSION, liveDispatch2));
    // While first hydration request is in flight, second burst entry does not issue an overlapping GET.
    expect(authenticatedFetch).toHaveBeenCalledTimes(fetchesBeforeBurst + 1);
    await act(async () => {
      releaseHydration(
        new Response(
          JSON.stringify(
            journalPage([liveDispatch1], {
              linked_sessions: {
                "peer-live-1": {
                  id: "peer-live-1",
                  title: "Live Peer 1",
                  busy: true,
                  pending_elicitations_count: 0,
                },
              },
            }),
          ),
        ),
      );
    });
    await waitFor(() =>
      expect(result.current.linkedSessions?.["peer-live-2"]?.title).toBe("Live Peer 2"),
    );
  });

  it("shares one external-peer poll across observers without advancing the catch-up cursor", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    noteSessionStreamOpen(SESSION, false);
    const plan = journalPlan(0, ["deploy"]);
    const linkEntry = journalEntry(1, {
      kind: "dispatch",
      step: "deploy",
      author: { type: "omnigent" },
      content: { session_id: "peer-ext" },
    });
    respond(
      journalPage([linkEntry, plan], {
        linked_sessions: {
          "peer-ext": {
            id: "peer-ext",
            title: "External Peer",
            busy: true,
            pending_elicitations_count: 0,
          },
        },
      }),
    );
    const liveChildIds = new Set<string>();
    const { result } = renderHook(
      () => {
        const journal = useSessionJournal(SESSION, true);
        // Simulate Transcript + TasksPanel both observing the same session.
        useExternalLinkedSummaryPolling(
          SESSION,
          journal.hydrated === true,
          journal.entries,
          journal.linkedSessions,
          journal.hasOlder,
          liveChildIds,
        );
        useExternalLinkedSummaryPolling(
          SESSION,
          journal.hydrated === true,
          journal.entries,
          journal.linkedSessions,
          journal.hasOlder,
          liveChildIds,
        );
        return journal;
      },
      { wrapper },
    );
    await waitFor(() => expect(result.current.linkedSessions?.["peer-ext"]?.busy).toBe(true));

    // Next poll sees peer transition to waiting_user AND server returns newer entry 5 across a gap:
    // cache updates linked_sessions via one shared GET without advancing entry cursor past e1.
    const callsBeforePoll = vi.mocked(authenticatedFetch).mock.calls.length;
    respond(
      journalPage([journalEntry(5, { kind: "note", content: { body: "gap-note" } }), linkEntry], {
        step_waits: { deploy: [{ kind: "timer", id: "new", active: true }] },
        linked_sessions: {
          "peer-ext": {
            id: "peer-ext",
            title: "External Peer",
            busy: false,
            pending_elicitations_count: 1,
          },
        },
      }),
    );
    await act(async () => vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS));
    await waitFor(() =>
      expect(result.current.linkedSessions?.["peer-ext"]?.pending_elicitations_count).toBe(1),
    );
    expect(vi.mocked(authenticatedFetch).mock.calls.length).toBe(callsBeforePoll + 1);
    expect(result.current.stepWaits).toEqual({});

    // Reopening stream catches up from e1 (not e5 from summary poll!).
    respond(journalPage([journalEntry(2, { kind: "note", content: { body: "recovered" } })]));
    act(() => noteSessionStreamClosed(SESSION));
    act(() => noteSessionStreamOpen(SESSION, false));
    await waitFor(() =>
      expect(requestedQueries().some((params) => params.get("after") === "e1")).toBe(true),
    );
    expect(requestedQueries().some((params) => params.get("after") === "e5")).toBe(false);

    // Once archived, external polling stops cleanly.
    respond(
      journalPage([linkEntry, plan], {
        linked_sessions: {
          "peer-ext": {
            id: "peer-ext",
            title: "External Peer",
            busy: false,
            archived: true,
            pending_elicitations_count: 0,
          },
        },
      }),
    );
    await act(async () => vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS));
    await waitFor(() => expect(result.current.linkedSessions?.["peer-ext"]?.archived).toBe(true));
    const countAfterArchive = vi.mocked(authenticatedFetch).mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS * 2));
    expect(authenticatedFetch).toHaveBeenCalledTimes(countAfterArchive);
  });

  it("refreshes only missing summaries across shared poll pages and skips hidden or completed steps", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const steps = ["first", "second", "third", "fourth", "done", "hidden"];
    const plan = journalPlan(0, ...steps.map((step): [string] => [step]));
    const entries = [
      plan,
      ...steps.map((step, i) =>
        journalEntry(i + 1, {
          kind: "dispatch",
          step,
          content: step === "hidden" ? { redacted: true } : { session_id: `peer-${step}` },
        }),
      ),
      journalEntry(10, { kind: "status", step: "done", content: { status: "done" } }),
    ];
    const link = (step: string) => ({ [`peer-${step}`]: { id: `peer-${step}`, busy: true } });
    const key = sessionJournalKey(SESSION);
    queryClient.setQueryData(key, { pages: [journalPage([journalEntry(99)])], pageParams: [null] });
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    const { unmount } = renderHook(
      () => {
        useExternalLinkedSummaryPolling(SESSION, true, entries, {}, true);
        useExternalLinkedSummaryPolling(SESSION, true, entries, {}, true);
      },
      { wrapper },
    );
    try {
      await act(async () => vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS));
      expect(authenticatedFetch).not.toHaveBeenCalled();
      visibility.mockReturnValue("visible");
      respond(journalPage([journalEntry(110)], { linked_sessions: link("first") }));
      byKind = {
        dispatch: journalPage([entries[3], entries[2]], {
          has_more: true,
          linked_sessions: { ...link("second"), ...link("third") },
        }),
        "dispatch:fourth": journalPage([]),
        "status:fourth": journalPage(
          [
            journalEntry(7, {
              kind: "status",
              step: "fourth",
              content: { linked_sessions: ["peer-fourth"] },
            }),
          ],
          { linked_sessions: link("fourth") },
        ),
      };
      await act(async () => vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS));
      expect(requestedQueries().map((q) => [q.get("kind"), q.get("step"), q.get("after")])).toEqual(
        [
          [null, null, null],
          ["dispatch", null, null],
          ["dispatch", "fourth", "e2"],
          ["status", "fourth", null],
        ],
      );
      const page = queryClient.getQueryData<{ pages: JournalPage[] }>(key)!.pages[0];
      expect(page.data[0].position).toBe(99);
      expect(Object.keys(page.linked_sessions!).sort()).toEqual([
        "peer-first",
        "peer-fourth",
        "peer-second",
        "peer-third",
      ]);
    } finally {
      visibility.mockRestore();
      unmount();
    }
  });

  it("preserves older same-run dispatch links across a metadata-only replan", async () => {
    const olderDispatch = journalEntry(1, {
      kind: "dispatch",
      step: "build",
      author: { type: "omnigent" },
      content: { session_id: "child-pre-replan" },
    });
    const metadataReplan = journalPlan(10, ["build"]);
    const latestBusy = journalEntry(120, {
      kind: "dispatch",
      step: "build",
      author: { type: "omnigent" },
      content: { session_id: "child-post-replan" },
    });
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const params = new URL(String(url), "http://test").searchParams;
      const kind = params.get("kind");
      const step = params.get("step");
      const after = params.get("after");
      if (!kind) {
        return new Response(JSON.stringify(journalPage([journalEntry(150)], { has_more: true })));
      }
      if (kind === "plan") return new Response(JSON.stringify(journalPage([metadataReplan])));
      if (kind === "status") return new Response(JSON.stringify(journalPage([])));
      if (kind === "dispatch" && step === "build" && !after) {
        // Note: oldest.position is 5 (< metadataReplan.position 10), still has_more=true!
        return new Response(
          JSON.stringify(
            journalPage([latestBusy, journalEntry(5, { kind: "note", content: { body: "x" } })], {
              has_more: true,
              last_id: "e5",
            }),
          ),
        );
      }
      if (kind === "dispatch" && step === "build" && after === "e5") {
        return new Response(JSON.stringify(journalPage([olderDispatch], { has_more: false })));
      }
      return new Response(JSON.stringify(journalPage([])));
    });

    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() =>
      expect(resolveStepLinks(result.current.entries).get("build")).toEqual([
        "child-pre-replan",
        "child-post-replan",
      ]),
    );
  });

  it("follows dispatch cursor pages so quiet steps keep links past 100 busy dispatches", async () => {
    const plan = journalPlan(0, ["quiet"], ["busy"]);
    const quietDispatch = journalEntry(1, {
      kind: "dispatch",
      step: "quiet",
      author: { type: "omnigent" },
      content: { session_id: "child-quiet" },
    });
    const busyPage1 = journalEntry(102, {
      kind: "dispatch",
      step: "busy",
      author: { type: "omnigent" },
      content: { session_id: "child-busy-new" },
    });
    const busyPage2 = journalEntry(5, {
      kind: "dispatch",
      step: "busy",
      author: { type: "omnigent" },
      content: { session_id: "child-busy-old" },
    });
    const newest = journalPage([journalEntry(150)], { has_more: true });

    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      const params = new URL(String(url), "http://test").searchParams;
      const kind = params.get("kind");
      const step = params.get("step");
      const after = params.get("after");
      if (!kind) return new Response(JSON.stringify(newest));
      if (kind === "plan") return new Response(JSON.stringify(journalPage([plan])));
      if (kind === "status") return new Response(JSON.stringify(journalPage([])));
      if (kind === "dispatch" && step === "quiet") {
        return new Response(
          JSON.stringify(
            journalPage([quietDispatch], {
              linked_sessions: {
                "child-quiet": { id: "child-quiet", busy: true, pending_elicitations_count: 0 },
              },
            }),
          ),
        );
      }
      if (kind === "dispatch" && step === "busy" && !after) {
        return new Response(
          JSON.stringify(journalPage([busyPage1], { has_more: true, last_id: "e102" })),
        );
      }
      if (kind === "dispatch" && step === "busy" && after === "e102") {
        return new Response(JSON.stringify(journalPage([busyPage2], { has_more: false })));
      }
      return new Response(JSON.stringify(journalPage([])));
    });

    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() =>
      expect(resolveStepLinks(result.current.entries).get("quiet")).toEqual(["child-quiet"]),
    );
    expect(result.current.linkedSessions?.["child-quiet"]?.busy).toBe(true);
  });

  it("propagates stepWaits, replaces cleared maps, hydrates wait events, and polls active peer waits", async () => {
    const plan = journalPlan(0, ["ask-peer"]);
    const initialWaits = {
      "ask-peer": [
        {
          kind: "peer_message" as const,
          id: "peer-msg-1",
          active: true,
          peer_session_id: "peer-conv-1",
        },
      ],
    };
    respond({
      ...journalPage([plan]),
      step_waits: initialWaits,
      linked_sessions: {
        "peer-conv-1": {
          id: "peer-conv-1",
          title: "core",
          busy: false,
          pending_elicitations_count: 0,
        },
      },
    });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.stepWaits?.["ask-peer"]?.[0]?.active).toBe(true));

    // A live dispatch_result triggers hydration and replaces step_waits even when {}.
    respond({ ...journalPage([plan]), step_waits: {} });
    act(() => {
      applyJournalEntry(
        queryClient,
        SESSION,
        journalEntry(1, {
          kind: "dispatch_result",
          step: "ask-peer",
          author: { type: "omnigent" },
          content: { wait_kind: "timer", timer_id: "t1", outcome: "fired" },
        }),
      );
    });
    await waitFor(() => expect(result.current.stepWaits).toEqual({}));

    // Active peer_message waits keep the 15s poller running and update step_waits.
    vi.useFakeTimers();
    const pollClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const pollKey = sessionJournalKey(SESSION);
    pollClient.setQueryData(pollKey, {
      pages: [{ ...journalPage([plan]), step_waits: initialWaits }],
      pageParams: [null],
    });
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ ...journalPage([plan]), step_waits: {} })),
    );
    const pollWrapper = ({ children }: PropsWithChildren) => (
      <QueryClientProvider client={pollClient}>{children}</QueryClientProvider>
    );
    renderHook(
      () =>
        useExternalLinkedSummaryPolling(
          SESSION,
          true,
          [plan],
          {},
          false,
          new Set(["peer-conv-1"]),
          initialWaits,
        ),
      { wrapper: pollWrapper },
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LINKED_SUMMARY_POLL_MS);
    });
    const updated = pollClient.getQueryData<{ pages: JournalPage[] }>(pollKey);
    expect(updated?.pages[0]?.step_waits).toEqual({});
    vi.useRealTimers();
  });

  it("clears cached step_waits on run boundary and refreshes on replacement plan", async () => {
    const plan1 = journalPlan(0, ["s1"]);
    const waits1 = {
      s1: [
        { kind: "timer" as const, id: "t1", active: true, durable: true, fire_at: 1_900_000_000 },
      ],
    };
    respond({ ...journalPage([plan1]), step_waits: waits1 });
    const { result } = renderHook(() => useSessionJournal(SESSION, true), { wrapper });
    await waitFor(() => expect(result.current.stepWaits?.s1?.[0]?.id).toBe("t1"));

    // A live cleared plan clears cached step_waits synchronously and triggers a refresh.
    respond({ ...journalPage([plan1]), step_waits: {} });
    act(() => {
      applyJournalEntry(
        queryClient,
        SESSION,
        journalEntry(1, { kind: "plan", content: { cleared: true } }),
      );
    });
    expect(
      queryClient.getQueryData<{ pages: JournalPage[] }>(sessionJournalKey(SESSION))?.pages[0]
        ?.step_waits,
    ).toEqual({});
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));

    // A live plan_status boundary clears waits even before hydration finishes.
    const waits2 = {
      s1: [
        { kind: "timer" as const, id: "t2", active: true, durable: true, fire_at: 1_900_000_100 },
      ],
    };
    respond({ ...journalPage([plan1]), step_waits: waits2 });
    act(() => {
      applyJournalEntry(
        queryClient,
        SESSION,
        journalEntry(2, { kind: "plan_status", content: { status: "started" } }),
      );
    });
    expect(
      queryClient.getQueryData<{ pages: JournalPage[] }>(sessionJournalKey(SESSION))?.pages[0]
        ?.step_waits,
    ).toEqual({});
    await waitFor(() => expect(result.current.stepWaits?.s1?.[0]?.id).toBe("t2"));

    // Consecutive live events (plan then timer dispatch) each trigger hydration even when
    // the pending count returns to 1 after the first drain leaves step_waits unchanged.
    const callsBeforeConsecutive = vi.mocked(authenticatedFetch).mock.calls.length;
    respond({ ...journalPage([journalPlan(3, ["s1"])]), step_waits: {} });
    act(() => {
      applyJournalEntry(queryClient, SESSION, journalPlan(3, ["s1"]));
    });
    await waitFor(() =>
      expect(vi.mocked(authenticatedFetch).mock.calls.length).toBe(callsBeforeConsecutive + 1),
    );
    const timerWaits = {
      s1: [
        { kind: "timer" as const, id: "t3", active: true, durable: true, fire_at: 1_900_000_200 },
      ],
    };
    respond({ ...journalPage([journalPlan(3, ["s1"])]), step_waits: timerWaits });
    act(() => {
      applyJournalEntry(
        queryClient,
        SESSION,
        journalEntry(4, {
          kind: "dispatch",
          step: "s1",
          author: { type: "omnigent" },
          content: {
            wait_kind: "timer",
            timer_id: "t3",
            fire_at: 1_900_000_200,
            repeat: false,
            durable: true,
          },
        }),
      );
    });
    await waitFor(() => expect(result.current.stepWaits?.s1?.[0]?.id).toBe("t3"));
    expect(vi.mocked(authenticatedFetch).mock.calls.length).toBe(callsBeforeConsecutive + 2);
  });
});
