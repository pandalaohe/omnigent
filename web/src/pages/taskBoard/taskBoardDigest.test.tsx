import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SESSION_NAVIGATION_STORAGE_KEY } from "@/lib/sessionNavigationPreferences";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import type * as IdentityModule from "@/lib/identity";
import type * as HostModule from "@/lib/host";
import { TaskBoardAskDetail } from "./TaskBoardAskDetail";
import { TaskBoardRoute } from "./TaskBoardRoute";
import { BOARD_PREFERENCES_KEY } from "./taskBoardPreferences";
import { TaskBoardOrganizerSettings } from "./TaskBoardOrganizerSettings";
import { TaskBoardProjectDigest } from "./TaskBoardProjectDigest";

const mocks = vi.hoisted(() => ({
  info: {
    task_board_enabled: true,
    task_board_native_attention_enabled: true,
    task_board_digest_contract: 1,
  },
  fetch: vi.fn(),
  viewer: "viewer-a" as string | null,
}));

vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
  getCurrentUserId: () => mocks.viewer,
  resolveIdentity: async () => mocks.viewer,
  subscribeIdentity: () => () => {},
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "server-a",
}));

function makeBaseOverview() {
  const now = new Date().toISOString();
  return {
    asOf: now,
    project: null,
    tiles: {
      done24: 1,
      done24Projects: 1,
      now: 2,
      otherOpen: 1,
      shelved: 1,
      stalled: 0,
      waitingTasks: 1,
      runningTasks: 1,
    },
    waiting: { decide: [], stalled: [] },
    now: { total: 2, items: [] },
    sessions: {
      stopped: 1,
      failed: 1,
      moving: { running: 1, background: 0, timer: 0, stuck: 0 },
      by_project: [{ project: "proj-alpha", stopped: 1, moving: 1 }],
    },
    timeline: {
      pastFrom: new Date(Date.now() - 86_400_000).toISOString(),
      now,
      futureTo: new Date(Date.now() + 43_200_000).toISOString(),
      done24Total: 1,
      started24Total: 1,
      done6h: [],
      done2h: [],
      started6h: [],
      started3h: [],
      earlier: { count: 0, items: [] },
      future12h: { count: 0, items: [] },
      later: { count: 0, items: [] },
      unplannedTodo: { count: 0, items: [] },
      sourcesWithoutPlanned: [],
    },
    projects: [
      {
        key: "proj-alpha",
        name: "Alpha Project",
        now: 2,
        wait: 1,
        run: 1,
        rest: 1,
        open: 3,
        shelved: 1,
        done24: 1,
        stalled: 0,
      },
    ],
  };
}

function makeProjectDigestPayload(day = "2026-12-15") {
  const nowIso = "2026-12-15T12:00:00Z";
  return {
    as_of: nowIso,
    project_key: "proj-alpha",
    project_name: "Alpha Project",
    top_line: {
      counts: {
        shelved: 3,
        done_48h: 1,
        awaiting_acceptance: 1,
        needs_you: 0,
        running: 1,
        not_moving: 0,
        possible_related: 1,
      },
      summary_line: "1 awaiting confirmation · 1 in progress · 1 completed in 48h",
      organizer_summary: "Release gate is ready for your confirmation.",
      organizer_last_run_at: nowIso,
      organizer_dirty: false,
    },
    waiting_you: {
      items: [
        {
          kind: "ask",
          ask_id: "ask-accept-1",
          title: "Verify upload retry policy",
          quote: "Make retry backoff configurable per host.",
          origin_url: "https://app.example/c/sess-origin?message=msg-1",
          summary_text: "Implemented configurable retry policy and passed unit checks.",
          status: "awaiting_acceptance",
          outcome_code: null,
          reason_code: null,
          reason_text: "Awaiting confirmation",
          waiting_note: null,
          blocker_title: null,
          step: { completed: 2, total: 2, label: "2/2 steps" },
          items: [],
          current_sessions: [],
          pending_offer: {
            source: "native",
            offer_id: "offer-1",
            ask_id: "ask-accept-1",
            uid: null,
            project_key: "proj-alpha",
            state: "pending",
            offered_at: nowIso,
            expires_at: "2026-12-18T12:00:00Z",
            remaining_seconds: 259200,
            decided_at: null,
            delivery_summary: "Retry policy patch landed and tested.",
            delivery_ref: null,
            feedback_text: null,
            followup_ask_id: null,
            undo_until: null,
            can_undo: false,
            daily_notice_date: null,
            responded_rev: 1,
          },
          updated_at: nowIso,
        },
      ],
      total: 1,
      has_more: false,
      next_cursor: null,
    },
    recent_undoable_decisions: [],
    recent_24h: {
      window: {
        day,
        tz_offset_minutes: 480,
        start_at: "2026-12-14T16:00:00Z",
        end_at: "2026-12-15T16:00:00Z",
        prev_day: "2026-12-14",
        next_day: day === "2026-12-14" ? "2026-12-15" : null,
        has_older: true,
      },
      groups: [
        {
          kind: "ask",
          ask_id: "ask-accept-1",
          title: "Verify upload retry policy",
          status: "awaiting_acceptance",
          reason_text: "Awaiting confirmation",
          events: [{ time: nowIso, kind: "offer_created", label: "Retry policy patch landed" }],
          landed_notice: day === "2026-12-14",
          event_at: nowIso,
        },
      ],
      total: 1,
      has_more: false,
      next_cursor: null,
    },
    in_progress: {
      items: [
        {
          kind: "ask",
          ask_id: "ask-run-1",
          title: "Add quota alert threshold",
          quote: null,
          origin_url: null,
          summary_text: "Backend check implemented, UI step remaining.",
          status: "not_moving",
          outcome_code: null,
          reason_code: "blocked_by_item",
          reason_text: "Blocked by schema step",
          waiting_note: null,
          blocker_title: "Schema update",
          step: { completed: 1, total: 2, label: "1/2 steps" },
          items: [],
          current_sessions: [],
          pending_offer: null,
          updated_at: nowIso,
        },
      ],
      total: 6,
      remaining_count: 1,
      has_more: true,
      next_cursor: "open-page-2",
    },
    recent_done_48h: {
      items: [
        {
          ask_id: "ask-done-1",
          title: "Fix sidebar alignment",
          summary_text: "Fixed 12px mobile alignment shift.",
          status: "done",
          outcome_code: "auto_accepted",
          reason_text: "Auto-confirmed after 3 days",
          closed_at: nowIso,
          origin_url: null,
        },
      ],
      total: 1,
      has_more: false,
      next_cursor: null,
    },
    shelved: {
      total: 3,
      shelved_open: false,
      within_7d: [
        {
          ref_id: "ask-sh-1",
          title: "Recent shelved idea",
          shelved_at: nowIso,
          age_days: 2,
          series_name: "General",
          can_restore: true,
        },
      ],
      days_7_to_30_by_series: [
        {
          series_id: "ser-1",
          series_name: "Cleanup",
          count: 1,
          latest_shelved_at: nowIso,
          sample_titles: ["Old refactor"],
        },
      ],
      older_than_30d_count: 1,
    },
    possible_related: {
      items: [
        {
          kind: "suggested_group",
          candidate_ask_id: "cand_1",
          suggested_title: "Legacy export fixes",
          reason: "Same batch of export commits",
          items: [
            {
              source: "native",
              uid: "u-1",
              title: "Export CSV header",
              confidence: 0.88,
              reason: "similar",
            },
            {
              source: "native",
              uid: "u-2",
              title: "Export UTF-8 BOM",
              confidence: 0.85,
              reason: "similar",
            },
          ],
        },
      ],
      total: 1,
    },
  };
}

function renderWithClient(ui: React.ReactElement, initialHash = "") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/frame/task-board${initialHash}`]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  localStorage.setItem(BOARD_PREFERENCES_KEY, JSON.stringify({ defaultView: "overview" }));
  mocks.info = {
    task_board_enabled: true,
    task_board_native_attention_enabled: true,
    task_board_digest_contract: 1,
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Task Board Digest S3", () => {
  it("renders unified Overview Project progress, filters, and navigates to Project progress", async () => {
    mocks.fetch.mockImplementation(async (input: string) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/me/tasks/overview") return Response.json(makeBaseOverview());
      if (url.pathname === "/v1/me/tasks/progress/overview") {
        const filter = url.searchParams.get("filter") ?? "all";
        const cursor = url.searchParams.get("cursor");
        if (filter === "need") {
          return Response.json({
            as_of: "2026-12-15T12:00:00Z",
            filter: "need",
            view_kind: "action_rows",
            backfill_days: 7,
            filter_counts: { all: 5, need: 1, stopped: 1, running: 1 },
            totals: {
              shelved: 1,
              done_48h: 1,
              awaiting_acceptance: 1,
              needs_you: 0,
              running: 1,
              not_moving: 0,
              possible_related: 0,
              active_projects: 5,
              summary_line: "1 awaiting",
            },
            projects: [],
            rows: [
              {
                project_key: "proj-alpha",
                project_name: "Alpha Project",
                kind: "ask",
                ask_id: "ask-accept-1",
                source: null,
                uid: null,
                title: "Verify upload retry policy",
                status: "awaiting_acceptance",
                reason_code: null,
                reason_text: "Awaiting confirmation",
                waiting_note: null,
                blocker_title: null,
                current_sessions: [],
                pending_offer: {
                  source: "native",
                  offer_id: "offer-1",
                  ask_id: "ask-accept-1",
                  uid: null,
                  project_key: "proj-alpha",
                  state: "pending",
                  offered_at: "2026-12-15T12:00:00Z",
                  expires_at: "2026-12-18T12:00:00Z",
                  remaining_seconds: 86400,
                  decided_at: null,
                  delivery_summary: "Ready",
                  delivery_ref: null,
                  feedback_text: null,
                  followup_ask_id: null,
                  undo_until: null,
                  can_undo: false,
                  daily_notice_date: null,
                  responded_rev: 1,
                },
                updated_at: "2026-12-15T12:00:00Z",
                actions: ["accept", "reject"],
              },
            ],
            has_more: false,
            next_cursor: null,
          });
        }
        return Response.json({
          as_of: "2026-12-15T12:00:00Z",
          filter,
          view_kind: "projects",
          backfill_days: 7,
          filter_counts: { all: 5, need: 1, stopped: 1, running: 1 },
          totals: {
            shelved: 1,
            done_48h: 1,
            awaiting_acceptance: 1,
            needs_you: 0,
            running: 1,
            not_moving: 0,
            possible_related: 0,
            active_projects: 5,
            summary_line: "5 active projects",
          },
          projects: cursor
            ? [
                {
                  project_key: "proj-epsilon",
                  project_name: "Epsilon Trailing",
                  counts: {
                    shelved: 0,
                    done_48h: 0,
                    awaiting_acceptance: 0,
                    needs_you: 0,
                    running: 1,
                    not_moving: 0,
                    possible_related: 0,
                  },
                  headline: "1 running",
                  top_need: null,
                  last_activity_at: "2026-12-15T11:00:00Z",
                  last_organized_at: null,
                  dirty: false,
                },
              ]
            : [
                {
                  project_key: "proj-alpha",
                  project_name: "Alpha Project",
                  counts: {
                    shelved: 1,
                    done_48h: 1,
                    awaiting_acceptance: 1,
                    needs_you: 0,
                    running: 1,
                    not_moving: 0,
                    possible_related: 0,
                  },
                  headline: "1 awaiting",
                  top_need: {
                    ask_id: "ask-accept-1",
                    title: "Verify upload retry policy",
                    status: "awaiting_acceptance",
                    reason_code: null,
                    reason: "Verify upload retry policy awaits your confirmation",
                  },
                  last_activity_at: "2026-12-15T11:00:00Z",
                  last_organized_at: null,
                  dirty: false,
                },
              ],
          rows: [],
          has_more: !cursor,
          next_cursor: cursor ? null : "page-2",
        });
      }
      if (url.pathname === "/v1/me/tasks/progress/project") {
        return Response.json(makeProjectDigestPayload(url.searchParams.get("day") ?? "2026-12-15"));
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: "2026-12-15T12:00:00Z",
          openProject: null,
          openGroup: null,
          projects: [],
        });
      }
      if (url.pathname.startsWith("/v1/me/sessions"))
        return Response.json({ items: [], next_cursor: null });
      if (url.pathname === "/v1/sessions") return Response.json([]);
      if (url.pathname === "/v1/system/status")
        return Response.json({ hosts: [], findings: [], level: "ok" });
      if (url.pathname === "/v1/me/quota") return Response.json({ accounts: [] });
      if (url.pathname === "/v1/scheduled-tasks") return Response.json({ scheduled_tasks: [] });
      if (url.pathname === "/v1/me/tasks/follows")
        return Response.json({ follows: [], notices: [] });
      return Response.json({ items: [] });
    });

    renderWithClient(<TaskBoardRoute />);
    const progress = await screen.findByTestId("overview-project-progress");
    expect(screen.queryByRole("button", { name: "Stopped 1" })).toBeNull();
    expect(within(progress).getByTestId("overview-progress-viewport")).toBeVisible();
    expect(within(progress).getByText("Alpha Project")).toBeVisible();

    fireEvent.click(within(progress).getByRole("button", { name: "Next page" }));
    expect(await within(progress).findByText("Epsilon Trailing")).toBeVisible();
    fireEvent.click(within(progress).getByRole("button", { name: "Previous page" }));
    expect(await within(progress).findByText("Alpha Project")).toBeVisible();

    fireEvent.click(within(progress).getByRole("button", { name: /^Needs action · 1/ }));
    expect(await within(progress).findByRole("button", { name: "Looks good" })).toBeVisible();

    fireEvent.click(within(progress).getByRole("button", { name: "All projects" }));
    fireEvent.click(await within(progress).findByTestId("dg-ov-card-proj-alpha"));
    const digest = await screen.findByTestId("task-board-project-digest");
    expect(within(digest).getByTestId("digest-top-summary")).toHaveTextContent(
      "Release gate is ready for your confirmation.",
    );
    expect(screen.getByRole("radio", { name: "Project progress" })).toBeChecked();
  });

  it("handles Project digest acceptance, day paging, possibly related confirmation, and shelved tiers", async () => {
    const postCalls: { path: string; body: unknown }[] = [];
    mocks.fetch.mockImplementation(async (input: string, init?: RequestInit) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/me/tasks/progress/project") {
        const day = url.searchParams.get("day") ?? "2026-12-15";
        return Response.json(makeProjectDigestPayload(day));
      }
      if (init?.method === "POST") {
        postCalls.push({
          path: url.pathname,
          body: init.body ? JSON.parse(String(init.body)) : null,
        });
        if (url.pathname.endsWith("/respond")) {
          return Response.json({
            applied: true,
            conflict: false,
            reason: null,
            offer: {
              source_id: "kit-demo",
              offer_id: "offer-1",
              ask_id: "ask-accept-1",
              uid: null,
              project_key: "proj-alpha",
              state: "accepted",
              offered_at: "2026-12-15T12:00:00Z",
              expires_at: "2026-12-18T12:00:00Z",
              decided_at: new Date().toISOString(),
              delivery_summary: "Retry policy patch landed and tested.",
              delivery_ref: null,
              feedback_text: null,
              followup_ask_id: null,
              undo_until: new Date(Date.now() + 30_000).toISOString(),
              daily_notice_date: "2026-12-15",
              responded_rev: 2,
            },
            followup_ask: null,
          });
        }
        if (url.pathname.endsWith("/undo")) {
          return Response.json({ conflict: true, reason: "undo_expired" }, { status: 409 });
        }
        return Response.json({ ask_id: "cand_1" });
      }
      return Response.json({});
    });

    renderWithClient(
      <TaskBoardProjectDigest
        projectKey="proj-alpha"
        projects={[{ key: "proj-alpha", name: "Alpha Project" }]}
        onChangeProject={vi.fn()}
        onOpenLibrary={vi.fn()}
        onOpenOrganizerSettings={vi.fn()}
        onSelectTask={vi.fn()}
        onSelectAsk={vi.fn()}
        onSelectSession={vi.fn()}
      />,
    );

    const digest = await screen.findByTestId("task-board-project-digest");
    const waitingRegion = within(digest).getByRole("region", { name: "Waiting on you" });
    const dayRegion = within(digest).getByRole("region", {
      name: "Last 24 hours · by request",
    });
    expect(within(waitingRegion).getByText("Verify upload retry policy")).toBeVisible();
    expect(within(dayRegion).getByText("Verify upload retry policy")).toBeVisible();
    expect(within(digest).getByText(/Waiting on Schema update/)).toBeVisible();
    expect(within(digest).getByText("Auto-confirmed (no issue raised)")).toBeVisible();
    expect(within(digest).getByRole("button", { name: "Show 1 more" })).toBeVisible();

    // Previous day navigation
    fireEvent.click(within(digest).getByRole("button", { name: "‹ Previous day" }));
    await waitFor(() => expect(within(digest).getByText("2026-12-14")).toBeVisible());
    expect(within(digest).getByText("Landed")).toBeVisible();

    // Confirm acceptance & confirm possibly-related group
    const toastSuccessSpy = vi.spyOn(toast, "success");
    const toastEvents: unknown[] = [];
    const onToast = (ev: Event) => toastEvents.push((ev as CustomEvent).detail?.content);
    window.addEventListener("omnigent:toast", onToast);
    fireEvent.click(within(digest).getByRole("button", { name: "Looks good" }));
    await waitFor(() =>
      expect(postCalls.some((c) => c.path === "/v1/me/tasks/offers/offer-1/respond")).toBe(true),
    );
    await waitFor(() => expect(toastSuccessSpy).toHaveBeenCalled());
    const acceptCall = toastSuccessSpy.mock.calls.find((c) => c[0] === "Confirmed.");
    const undoAction = (acceptCall?.[1] as { action?: { label: string; onClick: () => void } })
      ?.action;
    expect(undoAction?.label).toBe("Undo");
    undoAction?.onClick();
    await waitFor(() =>
      expect(postCalls.some((c) => c.path === "/v1/me/tasks/offers/offer-1/undo")).toBe(true),
    );
    const undoCall = postCalls.find((c) => c.path === "/v1/me/tasks/offers/offer-1/undo");
    expect(undoCall?.body).toEqual({ source: "kit-demo", expected_rev: 2 });
    await waitFor(() =>
      expect(toastEvents).toContain("State already changed. Refreshed to latest."),
    );
    window.removeEventListener("omnigent:toast", onToast);

    fireEvent.click(within(digest).getByRole("button", { name: "Confirm as request" }));
    await waitFor(() =>
      expect(postCalls.some((c) => c.path === "/v1/me/tasks/asks/confirm-group")).toBe(true),
    );

    // Shelved tiers expand
    fireEvent.click(within(digest).getByText(/Shelved \(3\)/));
    expect(await within(digest).findByText(/Recent shelved idea/)).toBeVisible();
    expect(within(digest).getByText("Cleanup · 1 item")).toBeVisible();
    expect(
      within(digest).getAllByText("Over 30 days: 1 archived request").length,
    ).toBeGreaterThanOrEqual(1);
    expect(within(digest).getByRole("button", { name: "View in Task library" })).toBeVisible();
  });

  it("saves and previews Organizer settings and flags unsupported CLI agents", async () => {
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (input: string, init?: RequestInit) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/model-connections") {
        return Response.json({ connections: [] });
      }
      if (url.pathname === "/v1/me/tasks/organizer/settings") {
        if (init?.method === "PATCH") {
          const parsed = JSON.parse(String(init.body));
          patches.push(parsed);
          if (parsed.mode === "custom" && !parsed.agent_id) {
            return Response.json(
              { message: "Select a saved agent", code: "model_unavailable" },
              { status: 422 },
            );
          }
          return Response.json({
            settings: {
              mode: "builtin",
              agent_id: "",
              connection: "server-llm",
              model_row: "",
              model: "",
              cadence: parsed.cadence ?? "daily",
              project_cadences: {},
              auto_accept_days: 3,
              backfill_days: 7,
              prompt: parsed.prompt ?? "",
              injections: "",
              timeout_seconds: 60,
            },
            defaults: { prompt: "Default prompt", injections: "Default injections" },
            agent_options: [],
          });
        }
        return Response.json({
          settings: {
            mode: "builtin",
            agent_id: "",
            connection: "server-llm",
            model_row: "",
            model: "",
            cadence: "daily",
            project_cadences: {},
            auto_accept_days: 3,
            backfill_days: 7,
            prompt: "",
            injections: "",
            timeout_seconds: 60,
          },
          defaults: { prompt: "Default prompt", injections: "Default injections" },
          agent_options: [
            {
              mode: "builtin",
              agent_id: "",
              name: "Built-in",
              harness: null,
              model: null,
              supported: true,
              disabled_reason: null,
            },
            {
              mode: "custom",
              agent_id: "ca_api",
              name: "API Organizer",
              harness: "omnigent",
              model: "gpt-5",
              supported: true,
              disabled_reason: null,
            },
            {
              mode: "custom",
              agent_id: "ca_cli",
              name: "CLI Only",
              harness: "claude-code",
              model: null,
              supported: false,
              disabled_reason: "CLI agents cannot run toolless background batches",
            },
          ],
        });
      }
      if (url.pathname === "/v1/me/tasks/organizer/preview") {
        return Response.json({
          ran: true,
          dry_run: true,
          llm_calls: 1,
          model: "gpt-5",
          proposed: {
            ask_summaries: [{ ask_id: "ask-1", summary_text: "Updated" }],
            candidate_links: [],
            candidate_groups: [],
            project_summary: "Preview summary text",
          },
        });
      }
      return Response.json({});
    });

    renderWithClient(
      <TaskBoardOrganizerSettings projects={[{ key: "proj-alpha", name: "Alpha Project" }]} />,
    );
    const promptBox = await screen.findByLabelText("Organizer prompt");
    expect((promptBox as HTMLTextAreaElement).value).toBe("Default prompt");
    fireEvent.change(promptBox, { target: { value: "Custom prompt" } });

    fireEvent.click(screen.getByRole("button", { name: "Test preview (no publish)" }));
    expect(await screen.findByText("Preview summary text")).toBeVisible();

    fireEvent.click(screen.getByRole("radio", { name: "Saved agent" }));
    const agentSelect = await screen.findByLabelText("Saved agent");
    const cliOption = within(agentSelect).getByRole("option", {
      name: /CLI Only/,
    }) as HTMLOptionElement;
    expect(cliOption.disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Save organizer settings" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Select a saved agent");

    fireEvent.click(screen.getByRole("radio", { name: "Built-in default" }));
    fireEvent.click(screen.getByRole("button", { name: "Save organizer settings" }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Organizer settings saved."),
    );
    expect(patches[1]).toEqual({ prompt: "Custom prompt" });
  });

  it("disables organizer Save and Preview before settings load or when loading fails", async () => {
    mocks.fetch.mockImplementation(async (input: string) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/model-connections") {
        return Response.json({ connections: [] });
      }
      if (url.pathname === "/v1/me/tasks/organizer/settings") {
        return Response.json({ message: "boom" }, { status: 500 });
      }
      return Response.json({});
    });

    renderWithClient(<TaskBoardOrganizerSettings />);
    expect(screen.getByRole("button", { name: "Save organizer settings" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Test preview (no publish)" })).toBeDisabled();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load organizer settings.",
    );
    expect(screen.getByRole("button", { name: "Save organizer settings" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Test preview (no publish)" })).toBeDisabled();
  });

  it("renders mount-aware safe origin link and factual status in TaskBoardAskDetail", async () => {
    let askMode: "unassigned" | "linked_no_cache" | "pending_offer" = "unassigned";
    mocks.fetch.mockImplementation(async (input: string) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/me/tasks/asks/ask-safe") {
        return Response.json({
          ask_id: "ask-safe",
          source_id: null,
          external_ask_id: null,
          project_key: "proj-alpha",
          source_kind: "native",
          title: "Safe Ask Detail",
          quote: "Original words",
          origin_session_id: askMode === "pending_offer" ? null : "sess-origin",
          origin_message_id: askMode === "pending_offer" ? null : "msg-9",
          origin_url: "https://evil.example/phish",
          reopened_from_ask_id: null,
          shelved_at: null,
          closed_at: null,
          evidence_rev: 1,
          summary_text: null,
          summary_evidence_rev: null,
          created_at: "2026-12-15T10:00:00Z",
          updated_at: "2026-12-15T10:00:00Z",
          links:
            askMode === "unassigned"
              ? []
              : [
                  {
                    ask_id: "ask-safe",
                    source_id: "native",
                    uid: "u-1",
                    ref: "native/u-1",
                    link_state: "confirmed",
                    link_origin: "user",
                    user_locked: true,
                    suggested_group_id: null,
                    confidence: null,
                    reason: null,
                    updated_at: "2026-12-15T10:00:00Z",
                  },
                ],
          offers:
            askMode === "pending_offer"
              ? [
                  {
                    source_id: "native",
                    offer_id: "offer-pending",
                    ask_id: "ask-safe",
                    uid: null,
                    project_key: "proj-alpha",
                    state: "pending",
                    offered_at: "2026-12-15T10:00:00Z",
                    expires_at: null,
                    decided_at: null,
                    delivery_summary: "Ready",
                    delivery_ref: null,
                    feedback_text: null,
                    followup_ask_id: null,
                    undo_until: null,
                    daily_notice_date: null,
                    responded_rev: 1,
                  },
                ]
              : [],
        });
      }
      return Response.json({});
    });

    const client1 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client1}>
        <MemoryRouter initialEntries={["/embed/frame/task-board"]}>
          <RoutingProvider value={basenamedRouting("/embed")}>
            <TaskBoardAskDetail askId="ask-safe" onSelectTask={vi.fn()} onSelectSession={vi.fn()} />
          </RoutingProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Safe Ask Detail")).toBeVisible();
    const originLink = screen.getByRole("link", { name: "Open source message" });
    expect(originLink.getAttribute("href")).toContain("/embed/c/sess-origin?message=msg-9");
    expect(originLink.getAttribute("href")).not.toContain("evil.example");
    expect(screen.getByText("Not moving")).toBeVisible();
    expect(screen.queryByText("In progress")).toBeNull();

    cleanup();
    askMode = "linked_no_cache";
    renderWithClient(
      <TaskBoardAskDetail askId="ask-safe" onSelectTask={vi.fn()} onSelectSession={vi.fn()} />,
    );
    expect(await screen.findByText("Safe Ask Detail")).toBeVisible();
    expect(screen.queryByText("In progress")).toBeNull();

    cleanup();
    askMode = "pending_offer";
    renderWithClient(
      <TaskBoardAskDetail askId="ask-safe" onSelectTask={vi.fn()} onSelectSession={vi.fn()} />,
    );
    expect(await screen.findByText("Safe Ask Detail")).toBeVisible();
    expect(screen.queryByRole("link", { name: "Open source message" })).toBeNull();
    expect(screen.getByText("Done, awaiting confirmation")).toBeVisible();
  });

  it("uses only matching-scope current cached projection and ignores stale or cross-scope caches in TaskBoardAskDetail", async () => {
    mocks.fetch.mockImplementation(async (input: string) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname === "/v1/me/tasks/asks/ask-safe") {
        return Response.json({
          ask_id: "ask-safe",
          source_id: null,
          external_ask_id: null,
          project_key: "proj-alpha",
          source_kind: "native",
          title: "Cached Projection Ask",
          quote: null,
          origin_session_id: null,
          origin_message_id: null,
          origin_url: null,
          reopened_from_ask_id: null,
          shelved_at: null,
          closed_at: null,
          evidence_rev: 1,
          summary_text: null,
          summary_evidence_rev: null,
          created_at: "2026-12-15T10:00:00Z",
          updated_at: "2026-12-15T10:00:00Z",
          links: [
            {
              ask_id: "ask-safe",
              source_id: "native",
              uid: "u-1",
              ref: "native/u-1",
              link_state: "confirmed",
              link_origin: "user",
              user_locked: true,
              suggested_group_id: null,
              confidence: null,
              reason: null,
              updated_at: "2026-12-15T10:00:00Z",
            },
          ],
          offers: [],
        });
      }
      return Response.json({});
    });

    const digestPayload = makeProjectDigestPayload("2026-12-15");
    const matchingScope = JSON.stringify(["server-a", "/", "viewer-a"]);
    const otherScope = JSON.stringify(["server-a", "/", "viewer-other"]);
    const runningCard = {
      ...digestPayload.in_progress.items[0],
      ask_id: "ask-safe",
      title: "Cached Projection Ask",
      status: "running" as const,
      reason_code: null,
      reason_text: "Running in worker",
      blocker_title: null,
    };

    // 1. Fresh matching-scope live-day projection renders the factual cached status.
    const c1 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    c1.setQueryData(
      [
        "taskBoard",
        "progress",
        "project",
        matchingScope,
        "proj-alpha",
        "",
        "",
        "",
        "",
        "",
        "0",
        5,
        7,
      ],
      {
        ...digestPayload,
        as_of: "2026-12-15T12:00:00Z",
        waiting_you: { ...digestPayload.waiting_you, items: [] },
        in_progress: { ...digestPayload.in_progress, items: [runningCard] },
      },
    );
    render(
      <QueryClientProvider client={c1}>
        <MemoryRouter>
          <TaskBoardAskDetail askId="ask-safe" onSelectTask={vi.fn()} onSelectSession={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Cached Projection Ask")).toBeVisible();
    expect(screen.getByText("In progress")).toBeVisible();
    expect(screen.getByText("Running in worker")).toBeVisible();

    // 2. Wrong viewer scope, historical day, stale as_of, or stale awaiting_acceptance are ignored.
    cleanup();
    const c2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    c2.setQueryData(
      ["taskBoard", "progress", "project", otherScope, "proj-alpha", "", "", "", "", "", "0", 5, 7],
      {
        ...digestPayload,
        as_of: "2026-12-15T12:00:00Z",
        in_progress: { ...digestPayload.in_progress, items: [runningCard] },
      },
    );
    c2.setQueryData(
      [
        "taskBoard",
        "progress",
        "project",
        matchingScope,
        "proj-alpha",
        "2026-12-14",
        "",
        "",
        "",
        "",
        "0",
        5,
        7,
      ],
      {
        ...digestPayload,
        as_of: "2026-12-15T12:00:00Z",
        in_progress: { ...digestPayload.in_progress, items: [runningCard] },
      },
    );
    c2.setQueryData(
      [
        "taskBoard",
        "progress",
        "project",
        matchingScope,
        "proj-alpha",
        "",
        "",
        "",
        "",
        "",
        "0",
        5,
        7,
      ],
      {
        ...digestPayload,
        as_of: "2026-12-15T12:00:00Z",
        waiting_you: {
          ...digestPayload.waiting_you,
          items: [
            {
              ...digestPayload.waiting_you.items[0],
              ask_id: "ask-safe",
              status: "awaiting_acceptance" as const,
            },
          ],
        },
        in_progress: {
          ...digestPayload.in_progress,
          items: [{ ...runningCard, status: "done" as const }],
        },
        recent_24h: { ...digestPayload.recent_24h, groups: [] },
      },
    );
    c2.setQueryData(
      [
        "taskBoard",
        "progress",
        "project",
        matchingScope,
        "proj-alpha",
        "",
        "",
        "",
        "c2",
        "",
        "0",
        5,
        7,
      ],
      {
        ...digestPayload,
        as_of: "2026-12-15T09:00:00Z",
        in_progress: { ...digestPayload.in_progress, items: [runningCard] },
        recent_24h: { ...digestPayload.recent_24h, groups: [] },
      },
    );
    render(
      <QueryClientProvider client={c2}>
        <MemoryRouter>
          <TaskBoardAskDetail askId="ask-safe" onSelectTask={vi.fn()} onSelectSession={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Cached Projection Ask")).toBeVisible();
    expect(screen.queryByText("In progress")).toBeNull();
    expect(screen.queryByText("Done, awaiting confirmation")).toBeNull();
  });

  it("handles Overview offer accept Undo immediately with remaining duration, honors empty/named project hash, suppresses ?detail=ask: without capability, restores only restorable shelved items, and links Resume", async () => {
    const requestedProjects: string[] = [];
    const patchCalls: { path: string; ref: string | null; body: unknown }[] = [];
    const overviewPostCalls: { path: string; body: unknown }[] = [];
    const askFetchPaths: string[] = [];
    let restoredItem9 = false;
    let holdOverviewRefresh = false;
    const overviewRefreshGate: { release: (() => void) | null } = { release: null };
    mocks.fetch.mockImplementation(async (input: string, init?: RequestInit) => {
      const url = new URL(input, "https://example.com");
      if (url.pathname.startsWith("/v1/me/tasks/asks/")) {
        askFetchPaths.push(url.pathname);
        return Response.json({});
      }
      if (url.pathname === "/v1/me/tasks/overview") {
        const base = makeBaseOverview();
        return Response.json({
          ...base,
          projects: [
            ...base.projects,
            { ...base.projects[0], key: "proj-beta", name: "Beta Project" },
          ],
        });
      }
      if (url.pathname === "/v1/me/tasks/progress/project") {
        const proj = url.searchParams.get("project") ?? "";
        requestedProjects.push(proj);
        const payload = makeProjectDigestPayload("2026-12-15");
        const within7d = [
          ...(restoredItem9
            ? []
            : [
                {
                  ref_id: "kit-demo/item-9",
                  title: "Board-marked shelved task",
                  shelved_at: "2026-12-15T10:00:00Z",
                  age_days: 2,
                  series_name: "General",
                  can_restore: true,
                },
              ]),
          {
            ref_id: "kit-demo/item-feed",
            title: "Feed-shelved task",
            shelved_at: "2026-12-15T09:00:00Z",
            age_days: 3,
            series_name: "General",
            can_restore: false,
          },
        ];
        return Response.json({
          ...payload,
          project_key: proj,
          project_name:
            proj === "" ? "Unassigned" : proj === "proj-beta" ? "Beta Project" : "Alpha Project",
          shelved: {
            ...payload.shelved,
            total: restoredItem9 ? 2 : 3,
            within_7d: within7d,
          },
        });
      }
      if (url.pathname === "/v1/me/tasks/progress/overview") {
        if (holdOverviewRefresh) {
          await new Promise<void>((resolve) => {
            overviewRefreshGate.release = resolve;
          });
        }
        return Response.json({
          as_of: "2026-12-15T12:00:00Z",
          filter: "need",
          view_kind: "action_rows",
          backfill_days: 7,
          filter_counts: { all: 1, need: 2, stopped: 0, running: 0 },
          totals: {
            shelved: 0,
            done_48h: 0,
            awaiting_acceptance: 1,
            needs_you: 0,
            running: 0,
            not_moving: 1,
            possible_related: 0,
            active_projects: 1,
            summary_line: "1 awaiting · 1 needs action",
          },
          projects: [],
          rows: [
            {
              project_key: "proj-alpha",
              project_name: "Alpha Project",
              kind: "ask",
              ask_id: "ask-accept-1",
              source: null,
              uid: null,
              title: "Overview pending offer",
              status: "awaiting_acceptance",
              reason_code: null,
              reason_text: "Awaiting confirmation",
              waiting_note: null,
              blocker_title: null,
              current_sessions: [],
              pending_offer: {
                source: "kit-demo",
                offer_id: "offer-ov-1",
                ask_id: "ask-accept-1",
                uid: null,
                project_key: "proj-alpha",
                state: "pending",
                offered_at: "2026-12-15T12:00:00Z",
                expires_at: "2026-12-18T12:00:00Z",
                remaining_seconds: 86400,
                decided_at: null,
                delivery_summary: "Ready",
                delivery_ref: null,
                feedback_text: null,
                followup_ask_id: null,
                undo_until: null,
                can_undo: false,
                daily_notice_date: null,
                responded_rev: 1,
              },
              updated_at: "2026-12-15T12:00:00Z",
              actions: ["accept", "reject"],
            },
            {
              project_key: "proj-alpha",
              project_name: "Alpha Project",
              kind: "unlinked_item",
              ask_id: null,
              source: "native",
              uid: "u-idle-1",
              title: "Resume idle task",
              status: "not_moving",
              reason_code: "inactive_72h",
              reason_text: "Inactive over 72h",
              waiting_note: null,
              blocker_title: null,
              current_sessions: [],
              pending_offer: null,
              updated_at: "2026-12-15T12:00:00Z",
              actions: ["resume_new_session", "shelve"],
            },
          ],
          has_more: false,
          next_cursor: null,
        });
      }
      if (init?.method === "POST") {
        overviewPostCalls.push({
          path: url.pathname,
          body: init.body ? JSON.parse(String(init.body)) : null,
        });
        if (url.pathname.endsWith("/respond")) {
          return Response.json({
            applied: true,
            conflict: false,
            reason: null,
            offer: {
              source_id: "kit-demo",
              offer_id: "offer-ov-1",
              ask_id: "ask-accept-1",
              uid: null,
              project_key: "proj-alpha",
              state: "accepted",
              offered_at: "2026-12-15T12:00:00Z",
              expires_at: "2026-12-18T12:00:00Z",
              decided_at: new Date().toISOString(),
              delivery_summary: "Ready",
              delivery_ref: null,
              feedback_text: null,
              followup_ask_id: null,
              undo_until: new Date(Date.now() + 30_000).toISOString(),
              daily_notice_date: "2026-12-15",
              responded_rev: 2,
            },
            followup_ask: null,
          });
        }
        if (url.pathname.endsWith("/undo")) {
          return Response.json({ conflict: true, reason: "undo_expired" }, { status: 409 });
        }
      }
      if (init?.method === "PATCH" && url.pathname === "/v1/me/tasks/attention/item") {
        restoredItem9 = true;
        patchCalls.push({
          path: url.pathname,
          ref: url.searchParams.get("ref"),
          body: init?.body ? JSON.parse(String(init.body)) : null,
        });
        return Response.json({ ok: true });
      }
      if (url.pathname.startsWith("/v1/me/sessions"))
        return Response.json({ items: [], next_cursor: null });
      if (url.pathname === "/v1/sessions") return Response.json([]);
      if (url.pathname === "/v1/system/status")
        return Response.json({ hosts: [], findings: [], level: "ok" });
      if (url.pathname === "/v1/me/quota") return Response.json({ accounts: [] });
      if (url.pathname === "/v1/scheduled-tasks") return Response.json({ scheduled_tasks: [] });
      if (url.pathname === "/v1/me/tasks/follows")
        return Response.json({ follows: [], notices: [] });
      return Response.json({ items: [] });
    });

    // T-A: Unassigned empty project= hash does not fall back to proj-alpha.
    renderWithClient(<TaskBoardRoute />, "#tab=routes&sub=digest&project=");
    await waitFor(() => expect(requestedProjects).toContain(""));
    expect(requestedProjects).not.toContain("proj-alpha");

    // T-A + T-E: Named project hash + restore only restorable rows via PATCH /attention/item.
    cleanup();
    renderWithClient(<TaskBoardRoute />, "#tab=routes&sub=digest&project=proj-beta");
    await waitFor(() => expect(requestedProjects).toContain("proj-beta"));
    const digest = await screen.findByTestId("task-board-project-digest");
    fireEvent.click(within(digest).getByText(/Shelved \(3\)/));
    expect(await within(digest).findByText(/Board-marked shelved task/)).toBeVisible();
    expect(within(digest).getByText(/Feed-shelved task/)).toBeVisible();
    expect(within(digest).getAllByRole("button", { name: "Restore" })).toHaveLength(1);
    fireEvent.click(within(digest).getByRole("button", { name: "Restore" }));
    await waitFor(() =>
      expect(patchCalls).toContainEqual({
        path: "/v1/me/tasks/attention/item",
        ref: "kit-demo/item-9",
        body: { board_mark: null },
      }),
    );
    await waitFor(() => expect(within(digest).queryByText(/Board-marked shelved task/)).toBeNull());
    expect(within(digest).getByText(/Feed-shelved task/)).toBeVisible();

    cleanup();
    const toastSuccessSpy = vi.spyOn(toast, "success");
    const toastEvents: unknown[] = [];
    const onToast = (ev: Event) => toastEvents.push((ev as CustomEvent).detail?.content);
    window.addEventListener("omnigent:toast", onToast);

    renderWithClient(<TaskBoardRoute />);
    const progress = await screen.findByTestId("overview-project-progress");
    fireEvent.click(within(progress).getByRole("button", { name: /^Needs action · 2/ }));
    const resumeLink = await within(progress).findByRole("link", { name: "Resume" });
    expect(resumeLink.getAttribute("href")).toContain("prompt=Resume+idle+task");
    expect(resumeLink.getAttribute("href")).toContain("project=Alpha+Project");

    // Hold post-respond overview refresh to prove Undo toast appears immediately with remaining duration.
    holdOverviewRefresh = true;
    fireEvent.click(within(progress).getByRole("button", { name: "Looks good" }));
    await waitFor(() =>
      expect(
        overviewPostCalls.some((c) => c.path === "/v1/me/tasks/offers/offer-ov-1/respond"),
      ).toBe(true),
    );
    await waitFor(() => expect(toastSuccessSpy).toHaveBeenCalled());
    const ovAccept = toastSuccessSpy.mock.calls.find((c) => c[0] === "Confirmed.");
    const ovToastOpts = ovAccept?.[1] as
      { duration?: number; action?: { label: string; onClick: () => void } } | undefined;
    expect(ovToastOpts?.duration).toBeGreaterThanOrEqual(20_000);
    expect(ovToastOpts?.duration).toBeLessThanOrEqual(35_000);
    expect(ovToastOpts?.action?.label).toBe("Undo");
    holdOverviewRefresh = false;
    overviewRefreshGate.release?.();

    ovToastOpts?.action?.onClick();
    await waitFor(() =>
      expect(overviewPostCalls.some((c) => c.path === "/v1/me/tasks/offers/offer-ov-1/undo")).toBe(
        true,
      ),
    );
    const ovUndoCall = overviewPostCalls.find(
      (c) => c.path === "/v1/me/tasks/offers/offer-ov-1/undo",
    );
    expect(ovUndoCall?.body).toEqual({ source: "kit-demo", expected_rev: 2 });
    await waitFor(() =>
      expect(toastEvents).toContain("State already changed. Refreshed to latest."),
    );
    window.removeEventListener("omnigent:toast", onToast);

    // T-B: Real ?detail=ask:... param does not open empty SidePanel or fetch Ask on older servers.
    cleanup();
    askFetchPaths.length = 0;
    mocks.info = { ...mocks.info, task_board_digest_contract: 0 };
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <MemoryRouter initialEntries={["/frame/task-board?detail=ask%3Aask-blocked#tab=overview"]}>
          <TaskBoardRoute />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("overview-project-progress")).toBeVisible();
    expect(screen.queryByRole("complementary", { name: /Selected item details/i })).toBeNull();
    expect(document.getElementById("task-board-side-panel")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText(/Selected item details/i)).toBeNull();
    expect(screen.queryByLabelText(/Request details/i)).toBeNull();
    expect(askFetchPaths).toEqual([]);
  });
});
