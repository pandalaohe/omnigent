import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { getCurrentUserId } from "@/lib/identity";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { ApiError } from "@/lib/sessionsApi";
import {
  ageChipState,
  checklistSummary,
  formatAgeChip,
  formatAttentionError,
  mapScheduleToLogEvents,
  type AttentionItemDetail,
  type AttentionRowRecord,
  type UnifiedScheduleResponse,
} from "./taskAttentionApi";
import { boardAttention, countWaitingRows } from "./boardAttentionData";
import { mapGroups, routeEntries, routeLanes } from "./taskBoardRouteModel";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import {
  HistoryUntickedBadge,
  TaskBoardNavBadge,
  TaskRowAttentionMarks,
} from "./TaskAttentionGlyphs";
import { TaskAttentionBlocks } from "./TaskAttentionBlocks";
import { TaskBoardOverviewWaitDrawer } from "./TaskBoardOverview";
import type { MergedOverview } from "./taskBoardOverviewData";
import { TaskNativeCreate } from "./TaskNativeCreate";
import { TaskBoardSeriesRename } from "./TaskBoardSeriesRename";
import { TaskScheduleList } from "./TaskScheduleList";
import {
  PersonalAttentionSettingsSection,
  ProjectAttentionSettingsSection,
} from "./TaskAttentionSettings";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";

const mocks = vi.hoisted(() => ({
  info: {
    task_board_enabled: true,
    task_board_native_attention_enabled: true,
    attention_hub_enabled: true,
  } as Record<string, unknown>,
  fetch: vi.fn(),
  postEvent: vi.fn(),
  projects: [{ id: "proj-1", name: "Omnigent Core" }],
}));

vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: mocks.projects }),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  postEvent: (...args: unknown[]) => mocks.postEvent(...args),
}));

const clients: QueryClient[] = [];
function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  clients.push(client);
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  mocks.info = {
    task_board_enabled: true,
    task_board_native_attention_enabled: true,
    attention_hub_enabled: true,
  };
  mocks.fetch.mockReset();
  mocks.postEvent.mockReset();
  mocks.postEvent.mockResolvedValue({ queued: true, forwarded: true });
});

afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
});

describe("age chip and attention helpers", () => {
  it("formats elapsed durations as Xm, Xh, and XdYh", () => {
    expect(formatAgeChip(120)).toBe("2m");
    expect(formatAgeChip(59 * 60)).toBe("59m");
    expect(formatAgeChip(14 * 3600)).toBe("14h");
    expect(formatAgeChip((3 * 24 + 4) * 3600)).toBe("3d4h");
  });

  it("classifies age chip tone from task start vs expected-by and preserves silent flag", () => {
    const startMs = Date.UTC(2026, 11, 6, 0, 0, 0);
    const expectedSec = startMs / 1000 + 24 * 3600;
    expect(ageChipState(startMs, null, startMs + 5 * 3600 * 1000, false)).toMatchObject({
      label: "5h",
      tone: "none",
      silent: false,
    });
    expect(ageChipState(startMs, expectedSec, startMs + 14 * 3600 * 1000, false)).toMatchObject({
      label: "14h",
      tone: "normal",
    });
    expect(ageChipState(startMs, expectedSec, startMs + 30 * 3600 * 1000, true)).toMatchObject({
      label: "1d6h",
      tone: "x1",
      silent: true,
    });
    expect(ageChipState(startMs, expectedSec, startMs + 76 * 3600 * 1000, false)).toMatchObject({
      label: "3d4h",
      tone: "x2",
    });
  });

  it("summarizes checklist lines and maps schedule deliveries to reminder log events", () => {
    expect(
      checklistSummary([
        { id: "1", text: "a", done: true, actor: "user:local", at: 1, evidence: null },
        { id: "2", text: "b", done: false, actor: "user:local", at: 2, evidence: null },
      ]),
    ).toEqual({ done: 1, total: 2, unticked: 1 });

    const schedule: UnifiedScheduleResponse = {
      target: null,
      reminders: [],
      deliveries: [
        {
          id: "d1",
          target: "session:s1",
          kind: "stall",
          reminder_id: null,
          ref: "native/n-1",
          text: "No activity on n-1",
          due_at: 1_700_000_000,
          window_at: 1_700_003_600,
          urgency: "normal",
          mode: "wake",
          state: "pending",
          attempts: 1,
          delivered_at: null,
          batch_id: null,
          created_actor: "system",
          created_at: 1_700_000_000,
        },
        {
          id: "d2",
          target: "session:s1",
          kind: "reminder",
          reminder_id: "r1",
          ref: "native/n-2",
          text: "Check nightly results",
          due_at: 1_700_000_000,
          window_at: 1_700_001_800,
          urgency: "normal",
          mode: "wake",
          state: "expired",
          attempts: 0,
          delivered_at: null,
          updated_at: 1_700_009_999,
          batch_id: null,
          created_actor: "user:local",
          created_at: 1_700_000_000,
        },
        {
          id: "d3",
          target: "session:s1",
          kind: "merge",
          reminder_id: "r2",
          ref: null,
          text: "Merged timer t-1: Check nightly results",
          due_at: 1_700_000_100,
          window_at: 1_700_000_100,
          urgency: "normal",
          mode: "ride_along",
          state: "delivered",
          attempts: 0,
          delivered_at: 1_700_000_100,
          batch_id: null,
          created_actor: "user:local",
          created_at: 1_700_000_100,
        },
      ],
      items: [],
      excluded_sources: ["flows"],
      notes: "",
      window_minutes: 30,
    };
    const events = mapScheduleToLogEvents(schedule);
    expect(events.map((e) => [e.source, e.uid, e.kind])).toEqual([
      ["native", "n-1", "reminder_deferred"],
      ["native", "n-2", "reminder_expired"],
      ["schedule", "d3", "reminder_merged"],
    ]);
    // Expired deliveries use updated_at, not window_at
    expect(events[1].time).toBe(new Date(1_700_009_999 * 1000).toISOString());
  });

  it("maps live backend ApiError codes and paths via shared sessionsApi ApiError", () => {
    expect(formatAttentionError(new ApiError("incomplete", 409, "checklist_incomplete"))).toContain(
      "unticked",
    );
    expect(formatAttentionError(new ApiError("too many", 400, "checklist_limit"))).toContain("50");
    expect(
      formatAttentionError(new ApiError("bad rrule", 400, "bad_value", { path: "when.rrule" })),
    ).toContain("RRULE");
    expect(
      formatAttentionError(
        new ApiError("bad digest", 400, "bad_value", { path: "digest.include" }),
      ),
    ).toContain("category");
  });

  it("folds watched stalled and overdue tasks into boardAttention and counts cleared tasks", () => {
    const now = Date.UTC(2026, 11, 7, 10, 0, 0);
    const openTask: BoardTask = {
      uid: "n-1",
      title: "Fix PATH lookup",
      progress: "in-process",
      created: new Date(now - 30 * 3600 * 1000).toISOString(),
      "omnigent.ai:source": "native",
    };
    const closedTask: BoardTask = {
      uid: "n-2",
      title: "Landed yesterday",
      progress: "completed",
      progressUpdated: new Date(now - 2 * 3600 * 1000).toISOString(),
      "omnigent.ai:source": "native",
    };
    const watched: AttentionRowRecord[] = [
      {
        ref: "native/n-1",
        star: 1,
        star_actor: "user:local",
        star_at: now / 1000,
        watch: true,
        watch_reason: "manual",
        expected_by: now / 1000 - 3600,
        snooze_until: null,
        snooze_on_activity: false,
        pinned_note: null,
        pinned_actor: null,
        checklist: [],
        updated_at: now / 1000,
        item: openTask,
        session: null,
        gone: false,
        effective_expected_by: now / 1000 - 3600,
        starred: true,
        watched: true,
        overdue: true,
        waiting_on_me: false,
        stalled: true,
        stuck: false,
        closed_unticked: false,
      },
    ];
    const result = boardAttention([openTask, closedTask], [], new Set(), now, false, watched);
    expect(result.watchedCount).toBe(1);
    expect(result.clearedSinceYesterday).toBe(1);
    expect(result.waiting).toHaveLength(1);
    expect(result.waiting[0]).toMatchObject({ watchedKind: "overdue", text: "Fix PATH lookup" });
  });
});

describe("TaskAttentionGlyphs", () => {
  it("renders star, age chip, checklist progress, and reminder count on task rows", () => {
    const now = Date.UTC(2026, 11, 7, 10, 0, 0);
    const task: BoardTask = {
      uid: "n-1",
      title: "Log filters",
      progress: "in-process",
      created: new Date(now - 14 * 3600 * 1000).toISOString(),
      "omnigent.ai:source": "native",
    };
    render(
      <TaskRowAttentionMarks
        task={task}
        attention={{
          ref: "native/n-1",
          star: 1,
          star_actor: "user:local",
          star_at: null,
          watch: true,
          watch_reason: "manual",
          expected_by: now / 1000 + 10 * 3600,
          snooze_until: null,
          snooze_on_activity: false,
          pinned_note: null,
          pinned_actor: null,
          checklist: [
            { id: "c1", text: "A", done: true, actor: "user:local", at: 1, evidence: null },
            { id: "c2", text: "B", done: false, actor: "user:local", at: 2, evidence: null },
          ],
          updated_at: null,
        }}
        reminderCount={2}
        nowMs={now}
      />,
    );
    expect(screen.getByText("14h")).toBeTruthy();
    expect(screen.getByText("1/2")).toBeTruthy();
    expect(screen.getByText("2")).toBeTruthy();
  });

  it("shows HistoryUntickedBadge only when closed task has unticked checklist lines", () => {
    const { rerender, container } = render(
      <HistoryUntickedBadge
        attention={{
          ref: "native/n-1",
          star: 0,
          star_actor: null,
          star_at: null,
          watch: false,
          watch_reason: null,
          expected_by: null,
          snooze_until: null,
          snooze_on_activity: false,
          pinned_note: null,
          pinned_actor: null,
          checklist: [
            { id: "c1", text: "A", done: true, actor: "user:local", at: 1, evidence: null },
            { id: "c2", text: "B", done: false, actor: "user:local", at: 2, evidence: null },
          ],
          updated_at: null,
        }}
      />,
    );
    expect(screen.getByText("1/2")).toBeTruthy();
    rerender(
      <HistoryUntickedBadge
        attention={{
          ref: "native/n-1",
          star: 0,
          star_actor: null,
          star_at: null,
          watch: false,
          watch_reason: null,
          expected_by: null,
          snooze_until: null,
          snooze_on_activity: false,
          pinned_note: null,
          pinned_actor: null,
          checklist: [
            { id: "c1", text: "A", done: true, actor: "user:local", at: 1, evidence: null },
          ],
          updated_at: null,
        }}
      />,
    );
    expect(container.textContent).toBe("");
  });
});

describe("TaskAttentionBlocks", () => {
  const nativeTask: BoardTask = {
    uid: "n-42",
    title: "Implement slice E UI",
    progress: "in-process",
    created: new Date(Date.now() - 4 * 3600 * 1000).toISOString(),
    "omnigent.ai:source": "native",
    "omnigent.ai:group": { id: "proj-1", name: "Omnigent Core" },
    "omnigent.ai:workedBy": [{ session: "sess-1", from: new Date().toISOString() }],
  };
  const sessions: BoardSession[] = [
    { id: "sess-1", title: "UI worker", status: "idle", project_id: "proj-1" },
  ];

  function mockAttentionEndpoints(closeGate: "off" | "remind" | "block" = "remind") {
    const detail: AttentionItemDetail = {
      ref: "native/n-42",
      star: 1,
      star_actor: "user:local",
      star_at: 1700000000,
      watch: true,
      watch_reason: "manual",
      expected_by: null,
      effective_expected_by: Date.now() / 1000 + 12 * 3600,
      snooze_until: null,
      snooze_on_activity: false,
      pinned_note: "Ship with 390px layout proof",
      pinned_actor: "user:local",
      checklist: [
        {
          id: "ck-1",
          text: "Unit tests pass",
          done: true,
          actor: "session:sess-1",
          at: 1700000100,
          evidence: "vitest 100%",
        },
        {
          id: "ck-2",
          text: "390px no overflow",
          done: false,
          actor: "user:local",
          at: 1700000200,
          evidence: null,
        },
      ],
      updated_at: 1700000200,
      events: [
        { id: "ev-1", time: 1700000000, actor: "user:local", kind: "star", payload: { star: 1 } },
      ],
    };
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (
        url.startsWith("/v1/me/tasks/attention/item") &&
        (!init?.method || init.method === "GET")
      ) {
        return Response.json(detail);
      }
      if (url.startsWith("/v1/me/tasks/attention/item") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        Object.assign(detail, body);
        return Response.json(detail);
      }
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: "sess-1",
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: closeGate,
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/me/schedule/reminders") && init?.method === "POST") {
        return Response.json({
          reminder: {
            id: "rem-new",
            target: "session:sess-1",
            ref: "native/n-42",
            text: "Check review",
            when: { every_minutes: 60 },
            condition_kind: null,
            condition_ref: null,
            next_due_at: Date.now() / 1000 + 3600,
            active: true,
            created_actor: "user:local",
            created_at: Date.now() / 1000,
          },
          merge_suggestions: [
            {
              id: "timer-1",
              origin: "scheduled_task",
              kind: "timer",
              target: "session:sess-1",
              ref: null,
              text: "Legacy timer",
              next_fire_at: Date.now() / 1000 + 3300,
              state: "active",
              can_merge: true,
            },
          ],
        });
      }
      if (url.startsWith("/v1/me/schedule/merge") && init?.method === "POST") {
        return Response.json({
          merged: [{ scheduled_task_id: "timer-1", kind: "timer", reminder: { id: "rem-m1" } }],
          skipped: [],
        });
      }
      if (url.startsWith("/v1/me/schedule/suggest") && init?.method === "POST") {
        return Response.json({
          target: "session:sess-1",
          merge_suggestions: [],
          other_mergeable: [],
          non_mergeable: [],
          excluded_sources: ["flows"],
          notes: "",
        });
      }
      if (url.startsWith("/v1/me/schedule/reminders") && init?.method === "PATCH") {
        return Response.json({ reminder: { id: "rem-existing", active: false } });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          target: null,
          reminders: [
            {
              id: "rem-existing",
              target: "session:sess-1",
              ref: "native/n-42",
              text: "Existing check",
              when: { rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone: "Asia/Tokyo" },
              condition_kind: null,
              condition_ref: null,
              next_due_at: Date.now() / 1000 + 1800,
              active: true,
              created_actor: "user:local",
              created_at: Date.now() / 1000 - 100,
            },
            {
              id: "rem-paused",
              target: "session:sess-1",
              ref: "native/n-42",
              text: "Paused reminder",
              when: { every_minutes: 60 },
              condition_kind: null,
              condition_ref: null,
              next_due_at: null,
              active: false,
              created_actor: "user:local",
              created_at: Date.now() / 1000 - 200,
            },
          ],
          deliveries: [],
          items: [],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      if (url.startsWith("/v1/me/tasks/native/close") && init?.method === "POST") {
        return Response.json({ ...nativeTask, progress: "completed" });
      }
      if (url.startsWith("/v1/me/tasks/attention/checklist")) {
        return Response.json(detail);
      }
      return Response.json({});
    });
  }

  it("enforces close gate remind reason, toggles star to 0, merges suggested timer, and queues feedback", async () => {
    mockAttentionEndpoints("remind");
    renderWithQuery(<TaskAttentionBlocks task={nativeTask} sessions={sessions} />);

    expect(await screen.findByText("Ship with 390px layout proof")).toBeTruthy();
    expect(screen.getByText("vitest 100%")).toBeTruthy();

    // Toggling active +1 star resets star to 0
    fireEvent.click(screen.getByRole("button", { name: "Star (+1 priority)" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        expect.stringContaining("/v1/me/tasks/attention/item"),
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ star: 0 }),
        }),
      ),
    );

    // Close gate remind requires a reason when unticked lines remain
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm close" }));
    expect(await screen.findByRole("alert")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Close reason"), {
      target: { value: "Tracked in follow-up" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Confirm close" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/tasks/native/close?uid=n-42",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ disposition: "done", reason: "Tracked in follow-up" }),
        }),
      ),
    );

    // Adding an interval reminder surfaces inline merge suggestion and confirms merge
    fireEvent.change(screen.getByLabelText("Reminder schedule type"), {
      target: { value: "every" },
    });
    fireEvent.change(screen.getByLabelText("Reminder message"), {
      target: { value: "Check review" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("Merge nearby timers")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Merge into window" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/schedule/merge",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ ids: ["timer-1"] }),
        }),
      ),
    );

    // Feedback box sends queue-mode message to owner session
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.change(screen.getByLabelText("Feedback message"), {
      target: { value: "Looks clean, ship it" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(mocks.postEvent).toHaveBeenCalledWith(
        "sess-1",
        expect.objectContaining({
          type: "message",
          data: expect.objectContaining({ delivery_mode: "queue" }),
        }),
      ),
    );
  }, 15_000);

  it("blocks close confirmation under close_gate=block while unticked items remain", async () => {
    mockAttentionEndpoints("block");
    renderWithQuery(<TaskAttentionBlocks task={nativeTask} sessions={sessions} />);
    await screen.findByText("Ship with 390px layout proof");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    const confirmBtn = screen.getByRole("button", { name: "Confirm close" }) as HTMLButtonElement;
    expect(confirmBtn.disabled).toBe(true);
  });

  it("renders nothing when task_board_native_attention_enabled is false", () => {
    mocks.info = { task_board_enabled: true, task_board_native_attention_enabled: false };
    const { container } = renderWithQuery(
      <TaskAttentionBlocks task={nativeTask} sessions={sessions} />,
    );
    expect(container.textContent).toBe("");
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("honors explicit owner=user (never falls back to former worker) and retains draft on denied postEvent", async () => {
    mockAttentionEndpoints("remind");
    const userOwnedTask = {
      ...nativeTask,
      "omnigent.ai:owner": "user",
    } as BoardTask;
    const { unmount } = renderWithQuery(
      <TaskAttentionBlocks task={userOwnedTask} sessions={sessions} />,
    );
    await screen.findByText("Ship with 390px layout proof");
    expect(screen.queryByLabelText("Feedback message")).toBeNull();
    expect(
      screen.getByText("Assigned to you — assign a session owner to queue feedback."),
    ).toBeTruthy();
    unmount();

    // Denied postEvent retains draft and alerts error instead of reporting Queued.
    mocks.postEvent.mockResolvedValueOnce({
      queued: false,
      denied: true,
      reason: "Blocked by policy",
    });
    renderWithQuery(<TaskAttentionBlocks task={nativeTask} sessions={sessions} />);
    await screen.findByText("Ship with 390px layout proof");
    const input = screen.getByLabelText("Feedback message") as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "Keep this draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Blocked by policy");
    expect(input.value).toBe("Keep this draft");
  });

  it("completes unticked checklist with evidence in one PATCH and edits/pauses reminders", async () => {
    mockAttentionEndpoints("remind");
    renderWithQuery(<TaskAttentionBlocks task={nativeTask} sessions={sessions} />);
    await screen.findByText(/Existing check/);

    // Complete unticked line with evidence in one request
    fireEvent.click(screen.getByRole("button", { name: "Complete with evidence" }));
    fireEvent.change(screen.getByLabelText("Evidence"), { target: { value: "layout 68/68" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        expect.stringContaining("/v1/me/tasks/attention/checklist"),
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ done: true, evidence: "layout 68/68" }),
        }),
      ),
    );

    // Pause existing reminder via PATCH, and paused reminders remain visible via include_inactive=true
    expect(mocks.fetch).toHaveBeenCalledWith(
      expect.stringContaining("include_inactive=true"),
      expect.anything(),
    );
    expect(screen.getByText(/Paused reminder/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Resume reminder" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Pause reminder" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        expect.stringContaining("/v1/me/schedule/reminders?id=rem-existing"),
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ active: false }),
        }),
      ),
    );

    // Editing only reminder text sends partial PATCH without clobbering stored RRULE timezone
    fireEvent.click(screen.getAllByRole("button", { name: "Edit reminder" })[0]);
    const textInputs = screen.getAllByLabelText("Reminder message") as HTMLInputElement[];
    fireEvent.change(textInputs[0], { target: { value: "Renamed check" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        expect.stringContaining("/v1/me/schedule/reminders?id=rem-existing"),
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ text: "Renamed check" }),
        }),
      ),
    );
  });

  it("mounts suggested acceptance items into the native checklist with one click", async () => {
    const detail: AttentionItemDetail = {
      ref: "feed/rep-9",
      star: 0,
      star_actor: null,
      star_at: null,
      watch: false,
      watch_reason: null,
      expected_by: null,
      effective_expected_by: null,
      snooze_until: null,
      snooze_on_activity: false,
      pinned_note: null,
      pinned_actor: null,
      checklist: [
        {
          id: "ck-existing",
          text: "Already mounted",
          done: false,
          actor: "user:local",
          at: 1700000000,
          evidence: null,
        },
      ],
      updated_at: 1700000000,
      events: [],
    };
    let nextId = 1;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (
        url.startsWith("/v1/me/tasks/attention/item") &&
        (!init?.method || init.method === "GET")
      ) {
        return Response.json(detail);
      }
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 3,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "23:00", end: "07:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          target: "all",
          reminders: [],
          deliveries: [],
          items: [],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      if (url.startsWith("/v1/me/tasks/attention/checklist") && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { text: string; done?: boolean };
        detail.checklist = [
          ...detail.checklist,
          {
            id: `ck-new-${nextId++}`,
            text: body.text,
            done: Boolean(body.done),
            actor: "user:local",
            at: 1700000100,
            evidence: null,
          },
        ];
        return Response.json(detail);
      }
      if (url.startsWith("/v1/me/tasks/attention/checklist") && init?.method === "PATCH") {
        const parsed = new URL(url, "http://test");
        const lineId = parsed.searchParams.get("line");
        const body = JSON.parse(String(init.body)) as { done: boolean };
        detail.checklist = detail.checklist.map((line) =>
          line.id === lineId ? { ...line, done: body.done } : line,
        );
        return Response.json(detail);
      }
      return Response.json({});
    });

    const reportedTask: BoardTask = {
      uid: "rep-9",
      title: "Reported task with feed and acceptance items",
      progress: "in-process",
      "omnigent.ai:source": "feed",
      "omnigent.ai:checklist": [
        { state: "open", text: "Already mounted" },
        { state: "done", text: "Source done item" },
        { state: "dropped", text: "Dropped source item" },
      ],
      description: "## Acceptance\n- [ ] Verify close snapshot\n- [ ] Check mobile width",
    };

    renderWithQuery(<TaskAttentionBlocks task={reportedTask} sessions={sessions} />);
    const foldSummary = await screen.findByText(/Suggested items/);
    fireEvent.click(foldSummary);

    expect(screen.queryByText("Dropped source item")).toBeNull();
    expect(screen.getByText("Verify close snapshot")).toBeTruthy();

    // One-click mount of a done source item sends one atomic POST with done=true (no PATCH).
    fireEvent.click(screen.getByRole("button", { name: "Add Source done item to checklist" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/tasks/attention/checklist?ref=feed%2Frep-9",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ text: "Source done item", done: true }),
        }),
      ),
    );
    expect(mocks.fetch).not.toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/tasks/attention/checklist"),
      expect.objectContaining({ method: "PATCH" }),
    );

    // One-click Add all mounts the remaining acceptance items.
    fireEvent.click(screen.getByRole("button", { name: /Add all/ }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/tasks/attention/checklist?ref=feed%2Frep-9",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ text: "Check mobile width" }),
        }),
      ),
    );
  });
});

describe("TaskScheduleList and TaskNativeCreate", () => {
  it("renders session Next up table with live merge_suggestions contract and skipped handling", async () => {
    let mergeCalls = 0;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/schedule?target=")) {
        return Response.json({
          target: "session:sess-1",
          reminders: [],
          deliveries: [],
          items: [
            {
              id: "t-1",
              origin: "scheduled_task",
              kind: "timer",
              target: "session:sess-1",
              ref: null,
              text: "Close stale branch",
              next_fire_at: Date.now() / 1000 + 600,
              state: "active",
              can_merge: true,
            },
            {
              id: "d-1",
              origin: "attention_delivery",
              kind: "stall",
              target: "session:sess-1",
              ref: "native/n-1",
              text: "Stalled task nudge",
              next_fire_at: Date.now() / 1000 + 3600,
              due_at: Date.now() / 1000,
              window_at: Date.now() / 1000 + 3600,
              state: "pending",
              can_merge: false,
            },
          ],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url === "/v1/me/schedule/suggest" && init?.method === "POST") {
        return Response.json({
          target: "session:sess-1",
          merge_suggestions: [
            {
              id: "t-1",
              origin: "scheduled_task",
              kind: "timer",
              target: "session:sess-1",
              ref: null,
              text: "Close stale branch",
              next_fire_at: Date.now() / 1000 + 600,
              proposed_window_at: Date.now() / 1000 + 1800,
              nearby_ids: ["r-1"],
              state: "active",
              can_merge: true,
            },
          ],
          other_mergeable: [],
          non_mergeable: [],
          excluded_sources: ["flows"],
          notes: "",
        });
      }
      if (url === "/v1/me/schedule/merge" && init?.method === "POST") {
        mergeCalls += 1;
        if (mergeCalls === 1) {
          return Response.json({
            merged: [],
            skipped: [{ id: "t-1", reason: "already_deleted" }],
          });
        }
        return Response.json({
          merged: [{ scheduled_task_id: "t-1", kind: "timer", reminder: { id: "r-new" } }],
          skipped: [],
        });
      }
      return Response.json({});
    });

    renderWithQuery(<TaskScheduleList sessionId="sess-1" />);
    expect(await screen.findByText("Close stale branch")).toBeTruthy();
    expect(screen.getByText("Deferred")).toBeTruthy();
    expect(screen.getByText("2/h · 20/d")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Check mergeable timers" }));
    expect(await screen.findByText("Merge nearby timers")).toBeTruthy();

    // First merge returns skipped-only -> must show alert, not success
    fireEvent.click(screen.getByRole("button", { name: "Merge into window" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not merge (1 skipped).");

    // Second merge succeeds
    fireEvent.click(screen.getByRole("button", { name: "Merge into window" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Timers merged into the schedule window",
    );
  });

  it("validates checklist length before create and resumes unfinished writes without duplicating task", async () => {
    let createCalls = 0;
    let checkCalls = 0;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native" && init?.method === "POST") {
        createCalls += 1;
        return Response.json({
          uid: "n-once",
          title: "No duplicate task",
          progress: "needs-action",
          "omnigent.ai:source": "native",
        });
      }
      if (url.startsWith("/v1/me/tasks/attention/checklist") && init?.method === "POST") {
        checkCalls += 1;
        if (checkCalls === 1) {
          return new Response(JSON.stringify({ code: "bad_value", reason: "Transient failure" }), {
            status: 500,
          });
        }
        return Response.json({});
      }
      return Response.json({});
    });

    renderWithQuery(<TaskNativeCreate sessions={[]} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    fireEvent.change(screen.getByLabelText("Quick add task"), {
      target: { value: "No duplicate task" },
    });

    // Rejects >300 char checklist before any POST
    fireEvent.change(screen.getByLabelText("Checklist items (one per line)"), {
      target: { value: "x".repeat(301) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("300 characters");
    expect(createCalls).toBe(0);

    // Rejects >50 checklist lines before any POST
    fireEvent.change(screen.getByLabelText("Checklist items (one per line)"), {
      target: { value: Array.from({ length: 51 }, (_, idx) => `Line ${idx + 1}`).join("\n") },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("50");
    expect(createCalls).toBe(0);

    // Valid checklist fails on phase 2 -> retry finishes checklist without calling create again
    fireEvent.change(screen.getByLabelText("Checklist items (one per line)"), {
      target: { value: "Check A" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("n-once");
    expect(createCalls).toBe(1);

    fireEvent.click(screen.getByRole("button", { name: "Retry remaining fields" }));
    await waitFor(() => expect(checkCalls).toBe(2));
    expect(createCalls).toBe(1);
  });

  it("creates a native task via quick-add Enter", async () => {
    const onCreated = vi.fn();
    mocks.fetch.mockResolvedValue(
      Response.json({
        uid: "n-new",
        title: "Audit mobile layout",
        progress: "needs-action",
        "omnigent.ai:source": "native",
      }),
    );
    renderWithQuery(<TaskNativeCreate sessions={[]} onCreated={onCreated} />);
    const input = screen.getByLabelText("Quick add task");
    fireEvent.change(input, { target: { value: "Audit mobile layout" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(mocks.fetch).toHaveBeenCalledWith(
      "/v1/me/tasks/native",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ title: "Audit mobile layout" }),
      }),
    );
  });
});

describe("Personal and Project attention settings", () => {
  it("saves personal settings, creates morning digest preset, and previews it", async () => {
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/sessions")) return Response.json({ data: [] });
      if (url === "/v1/me/digests/preview" && init?.method === "POST") {
        return Response.json({
          digest_id: "morning-1",
          name: "Morning digest",
          target: "user",
          item_count: 1,
          empty: false,
          skipped: false,
          partial: [],
          title: "Morning digest · 1 item",
          body_md: "- Fix PATH lookup",
          wake_text: "",
        });
      }
      return Response.json({});
    });

    renderWithQuery(<PersonalAttentionSettingsSection />);
    const winSelect = await screen.findByLabelText("Merge window");
    fireEvent.change(winSelect, { target: { value: "15" } });
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/preferences/attention",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ value: { window_minutes: 15 } }),
        }),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Add morning digest" }));
    fireEvent.change(screen.getByLabelText("Sources (comma-separated, empty = all)"), {
      target: { value: "native" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText(/Fix PATH lookup/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/preferences/attention",
        expect.objectContaining({
          method: "PATCH",
          body: expect.stringContaining('"sources":["native"]'),
        }),
      ),
    );

    // Quiet hours and auto_watch send partial nested patches without sibling fields
    fireEvent.click(screen.getByRole("switch", { name: "Quiet hours" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/preferences/attention",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ value: { quiet_hours: { enabled: true } } }),
        }),
      ),
    );
    fireEvent.click(screen.getByLabelText("Commented"));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/preferences/attention",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ value: { auto_watch: { replied: false } } }),
        }),
      ),
    );
  });

  it("never leaves digest controls wedged in busy state when editing during in-flight preview", async () => {
    let resolvePreview!: (resp: Response) => void;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/sessions")) return Response.json({ data: [] });
      if (url === "/v1/me/digests/preview" && init?.method === "POST") {
        return new Promise<Response>((resolve) => {
          resolvePreview = resolve;
        });
      }
      return Response.json({});
    });

    renderWithQuery(<PersonalAttentionSettingsSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Add morning digest" }));
    const previewBtn = screen.getByRole("button", { name: "Preview" }) as HTMLButtonElement;
    const saveBtn = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;

    fireEvent.click(previewBtn);
    expect(previewBtn.disabled).toBe(true);
    // Editing while preview is in flight immediately unblocks Preview and keeps Save clickable
    fireEvent.change(screen.getByLabelText("Digest name"), { target: { value: "Edited morning" } });
    expect(previewBtn.disabled).toBe(false);
    expect(saveBtn.disabled).toBe(false);

    resolvePreview(
      Response.json({
        digest_id: "stale",
        name: "Stale",
        target: "user",
        item_count: 1,
        empty: false,
        skipped: false,
        partial: [],
        title: "Stale preview",
        body_md: "Should be ignored",
        wake_text: "",
      }),
    );
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 10);
    });
    expect(screen.queryByText("Stale preview")).toBeNull();
  });

  it("updates project attention settings and coordinator selection using project name query", async () => {
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/sessions")) {
        return Response.json({
          data: [
            { id: "root-1", title: "Project mother", archived: false, project_id: "proj-1" },
            { id: "other-1", title: "Wrong project root", archived: false, project_id: "proj-2" },
            { id: "unscoped-1", title: "Unscoped root", archived: false, project_id: null },
          ],
        });
      }
      if (url.endsWith("/attention/coordinator") && init?.method === "POST") {
        return Response.json({
          coordinator_session_id: "root-1",
          expected_default_hours: 24,
          stall_after_minutes: 120,
          max_nudges: 2,
          close_gate: "remind",
          done_unticked_nudge: true,
        });
      }
      return Response.json({});
    });

    renderWithQuery(<ProjectAttentionSettingsSection projectId="proj-1" />);
    const coord = await screen.findByLabelText("Coordinator session");
    await screen.findByRole("option", { name: "Project mother" });
    // Sessions query passes project NAME ("Omnigent Core"), not project ID ("proj-1")
    expect(mocks.fetch).toHaveBeenCalledWith(
      expect.stringContaining("project=Omnigent+Core"),
      expect.anything(),
    );
    expect(screen.queryByRole("option", { name: "Wrong project root" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Unscoped root" })).toBeNull();
    fireEvent.change(coord, { target: { value: "root-1" } });
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/projects/proj-1/attention/coordinator",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ action: "claim", session_id: "root-1" }),
        }),
      ),
    );

    fireEvent.change(screen.getByLabelText("Close with unticked checklist"), {
      target: { value: "block" },
    });
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/projects/proj-1/attention",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ close_gate: "block" }),
        }),
      ),
    );
  });

  it("reverts displayed project field when PATCH fails", async () => {
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/sessions")) return Response.json({ data: [] });
      if (url.endsWith("/attention") && init?.method === "PATCH") {
        return new Response(JSON.stringify({ code: "forbidden", reason: "Denied" }), {
          status: 403,
        });
      }
      return Response.json({});
    });

    renderWithQuery(<ProjectAttentionSettingsSection projectId="proj-1" />);
    const gate = (await screen.findByLabelText(
      "Close with unticked checklist",
    )) as HTMLSelectElement;
    expect(gate.value).toBe("remind");
    fireEvent.change(gate, { target: { value: "block" } });
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(gate.value).toBe("remind");
  });

  it("returns null gracefully when rendered without a QueryClientProvider", () => {
    const { container } = render(<PersonalAttentionSettingsSection />);
    expect(container.textContent).toBe("");
  });
});

describe("TaskBoardNavBadge, route star ordering, and real project-lane create", () => {
  it("computes the exact same waiting count as boardAttention across board/sidebar navigation and hides when flag turns off", async () => {
    const now = Date.now();
    const task: BoardTask = {
      uid: "n-wait",
      title: "Overdue watched task",
      progress: "in-process",
      created: new Date(now - 36 * 3600 * 1000).toISOString(),
      "omnigent.ai:source": "native",
    };
    const waitingTask: BoardTask = {
      uid: "n-wait-explicit",
      title: "Needs user decision",
      progress: "in-process",
      created: new Date(now - 2 * 3600 * 1000).toISOString(),
      "omnigent.ai:source": "native",
      "omnigent.ai:waiting": { on: "user", note: "Confirm target release" },
    };
    const waitingSession: BoardSession = {
      id: "sess-wait",
      title: "Worker session",
      status: "idle",
    };
    const watchedRecord: AttentionRowRecord = {
      ref: "native/n-wait",
      star: 1,
      star_actor: "user:local",
      star_at: now / 1000,
      watch: true,
      watch_reason: "manual",
      expected_by: now / 1000 - 3600,
      snooze_until: null,
      snooze_on_activity: false,
      pinned_note: null,
      pinned_actor: null,
      checklist: [],
      updated_at: now / 1000,
      item: task,
      session: null,
      gone: false,
      effective_expected_by: now / 1000 - 3600,
      starred: true,
      watched: true,
      overdue: true,
      waiting_on_me: false,
      stalled: false,
      stuck: false,
      closed_unticked: false,
    };
    const expectedCount = countWaitingRows(
      boardAttention([task, waitingTask], [waitingSession], new Set(), now, false, [watchedRecord])
        .waiting,
    );
    expect(expectedCount).toBe(1);

    mocks.fetch.mockImplementation(async (url: string) => {
      if (url.startsWith("/v1/me/tasks/attention")) {
        return Response.json({ items: [watchedRecord], partial: [], has_more: false });
      }
      if (url.startsWith("/v1/sessions")) {
        return Response.json({ data: [waitingSession] });
      }
      if (url.startsWith("/v1/me/tasks")) {
        return Response.json({
          tasks: [task, waitingTask],
          sources: [{ id: "native", name: "Omnigent" }],
        });
      }
      return Response.json({});
    });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(client);
    const scope = JSON.stringify([
      getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
      "/",
      getCurrentUserId(),
    ]);
    client.setQueryData(["taskBoard", "list"], {
      tasks: [task, waitingTask],
      sources: [{ id: "native", name: "Omnigent", source: null }],
      sourceCaches: {},
    });
    client.setQueryData(["taskBoard", "sessions"], {
      rows: [waitingSession],
      startedAt: performance.now(),
    });
    client.setQueryData(["taskBoard", "attention", scope, "all", ""], {
      pages: [{ items: [watchedRecord], partial: [], has_more: false }],
      pageParams: [undefined],
    });

    mocks.fetch.mockClear();
    const { rerender, container } = render(
      <QueryClientProvider client={client}>
        <TaskBoardNavBadge isTaskBoardPage={true} />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("task-board-nav-badge").textContent).toBe(String(expectedCount)),
    );
    expect(mocks.fetch).not.toHaveBeenCalled();

    // Navigating away from the Task Board preserves the exact same badge count and starts polling
    rerender(
      <QueryClientProvider client={client}>
        <TaskBoardNavBadge isTaskBoardPage={false} />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("task-board-nav-badge").textContent).toBe(String(expectedCount));
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalled());

    // Turning the feature flag off immediately hides the badge
    mocks.info = { task_board_enabled: true, task_board_native_attention_enabled: false };
    rerender(
      <QueryClientProvider client={client}>
        <TaskBoardNavBadge isTaskBoardPage={false} />
      </QueryClientProvider>,
    );
    expect(container.textContent).toBe("");
  });

  it("orders +1 before 0 before -1, honors native group over session project, and preserves lane urgency rank", () => {
    const tLow: BoardTask = {
      uid: "low",
      title: "Low prio newer",
      progress: "in-process",
      updated: "2026-12-07T09:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:group": { id: "proj-1", name: "Omnigent Core" },
    };
    const tStar: BoardTask = {
      uid: "star",
      title: "Starred older",
      progress: "in-process",
      updated: "2026-12-07T01:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:group": { id: "proj-1", name: "Omnigent Core" },
      "omnigent.ai:workedBy": [
        { session: "s-other-proj", from: "2026-12-07T00:00:00Z", to: "2026-12-07T00:30:00Z" },
      ],
    };
    const tNorm: BoardTask = {
      uid: "norm",
      title: "Normal middle",
      progress: "in-process",
      updated: "2026-12-07T05:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:group": { id: "proj-1", name: "Omnigent Core" },
    };
    const otherProjTask: BoardTask = {
      uid: "p2-wait",
      title: "Other project running",
      progress: "in-process",
      updated: "2026-12-07T08:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:group": { id: "proj-2", name: "Other" },
      "omnigent.ai:workedBy": [{ session: "s-wait", from: "2026-12-07T08:00:00Z" }],
    };
    const sessionsById = new Map<string, BoardSession>([
      [
        "s-other-proj",
        { id: "s-other-proj", title: "Moved worker", status: "idle", project_id: "proj-stale" },
      ],
      [
        "s-wait",
        {
          id: "s-wait",
          title: "Running worker",
          status: "running",
          liveness: "running",
          project_id: "proj-2",
        },
      ],
    ]);
    const entries = routeEntries(
      mapGroups(
        [tLow, tStar, tNorm, otherProjTask],
        [{ id: "native", name: "Omnigent", source: null }],
        {},
      ),
      sessionsById,
    );
    // Native task's explicit group.id overrides workedBy session's stale project_id
    expect(entries.find((e) => e.task.uid === "star")?.project).toBe("proj-1");
    const lanes = routeLanes(
      entries,
      "project",
      {
        project: (id) => (id === "proj-1" ? "Omnigent Core" : id === "proj-2" ? "Other" : id),
        host: (id) => id,
        day: (at) => String(at),
        undated: "Undated",
        defaultGroup: "General",
      },
      [],
      { groups: [], tasks: [] },
      undefined,
      new Map([
        ["native/star", 1],
        ["native/low", -1],
      ]),
    );
    const p1 = lanes.find((l) => l.id === JSON.stringify(["project", "proj-1"]))!;
    expect(p1.entries.map((e) => e.task.uid)).toEqual(["star", "norm", "low"]);
    // Waiting lane proj-2 still ranks ahead of proj-1 even when proj-1 has a starred entry first
    expect(lanes[0].id).toBe(JSON.stringify(["project", "proj-2"]));
  });

  it("creates a native task scoped to the selected project in the task tree", async () => {
    const projectId = "proj-1";
    const seedTask: BoardTask = {
      uid: "seed",
      title: "Existing project task",
      progress: "in-process",
      updated: "2026-12-07T08:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:project": projectId,
      "omnigent.ai:group": { id: "CORE", name: "Omnigent Core" },
    };
    mocks.fetch.mockImplementation(async (raw: string, init?: RequestInit) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: "2026-12-07T09:00:00Z",
          openProject: projectId,
          openGroup: null,
          projects: [
            {
              key: projectId,
              name: "Omnigent Core",
              open: 1,
              activeOpen: 1,
              shelved: 0,
              now: 1,
              wait: 0,
              run: 0,
              nowComputed: true,
              series: [
                {
                  id: "CORE",
                  name: "Omnigent Core",
                  open: 1,
                  activeOpen: 1,
                  shelved: 0,
                  now: 1,
                  wait: 0,
                  run: 0,
                },
              ],
            },
          ],
          seriesDone: null,
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        return Response.json({ entries: [seedTask], updated: "2026-12-07T09:00:00Z" });
      }
      if (url.pathname === "/v1/me/tasks/native" && init?.method === "POST") {
        return Response.json({
          uid: "n-proj-1",
          title: "Grouped from tree",
          progress: "needs-action",
          "omnigent.ai:source": "native",
          "omnigent.ai:project": projectId,
          "omnigent.ai:group": { id: projectId, name: "Omnigent Core" },
        });
      }
      return Response.json({});
    });
    renderWithQuery(
      <MemoryRouter>
        <TaskBoardRoutes sessions={[]} onSelect={() => {}} scheduled={[]} />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Existing project task")).toBeTruthy();
    const input = screen.getByLabelText("Quick add task");
    fireEvent.change(input, { target: { value: "Grouped from tree" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/tasks/native",
        expect.objectContaining({
          method: "POST",
          body: expect.stringContaining('"project":"proj-1"'),
        }),
      ),
    );
  });

  it("shows live 20-column counters in TaskNativeCreate, blocks over-limit save, and submits key + new series", async () => {
    let postBody: Record<string, unknown> | null = null;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native" && init?.method === "POST") {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return Response.json({
          uid: "n-key-1",
          title: String(postBody.title),
          progress: "needs-action",
          "omnigent.ai:source": "native",
          "omnigent.ai:key": postBody.key,
          "omnigent.ai:group": { id: "ser-1", name: postBody.series },
        });
      }
      return Response.json({});
    });

    const onCreated = vi.fn();
    renderWithQuery(<TaskNativeCreate sessions={[]} onCreated={onCreated} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    fireEvent.change(screen.getByLabelText("Quick add task"), {
      target: { value: "Keyed native task" },
    });

    const keyInput = screen.getByLabelText(/Key \(optional\)/);
    fireEvent.change(keyInput, { target: { value: "网站首页改版第二阶段-导航" } });
    expect(screen.getByTestId("native-create-key-counter")).toHaveTextContent("25 / 20 cols");
    expect(screen.getByTestId("native-create-key-counter")).toHaveClass("is-over");
    expect(screen.getByRole("button", { name: "Create task" })).toBeDisabled();

    // Fix key to valid 6 cols and enter over-limit new series -> still blocked
    fireEvent.change(keyInput, { target: { value: "WEB-12" } });
    expect(screen.getByTestId("native-create-key-counter")).toHaveTextContent("6 / 20 cols");

    fireEvent.change(screen.getByLabelText("Series (optional)"), {
      target: { value: "__new" },
    });
    const seriesInput = screen.getByLabelText(/New series name/);
    fireEvent.change(seriesInput, { target: { value: "任务看板重设计第四步骤" } });
    expect(screen.getByTestId("native-create-series-counter")).toHaveTextContent("22 / 20 cols");
    expect(screen.getByRole("button", { name: "Create task" })).toBeDisabled();

    // Fix series to valid 8 cols -> submit succeeds with key + series
    fireEvent.change(seriesInput, { target: { value: "网站改版" } });
    expect(screen.getByTestId("native-create-series-counter")).toHaveTextContent("8 / 20 cols");
    const submitBtn = screen.getByRole("button", { name: "Create task" });
    expect(submitBtn).not.toBeDisabled();
    fireEvent.click(submitBtn);
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody).toMatchObject({
      title: "Keyed native task",
      key: "WEB-12",
      series: "网站改版",
    });
  });

  it("renames a native series inline with a 20-column counter", async () => {
    let patchBody: Record<string, unknown> | null = null;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native/series" && init?.method === "PATCH") {
        patchBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return Response.json({
          project: "proj-1",
          series_id: "ser-wide",
          name: patchBody.name,
          updated: 1,
        });
      }
      return Response.json({});
    });
    renderWithQuery(
      <TaskBoardSeriesRename
        projectId="proj-1"
        seriesId="ser-wide"
        name="任务看板重设计第四步骤扩展"
      />,
    );
    // The draft starts from the full name; over the limit, Save stays disabled.
    fireEvent.click(screen.getByRole("button", { name: "Rename series" }));
    const renameInput = screen.getByLabelText("Series name") as HTMLInputElement;
    expect(renameInput.value).toBe("任务看板重设计第四步骤扩展");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(renameInput, { target: { value: "首页改版" } });
    expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(patchBody).toEqual({ project: "proj-1", series_id: "ser-wide", name: "首页改版" }),
    );
  });

  it("keeps colons in the rename draft and targets the series' own project", async () => {
    const patches: Record<string, unknown>[] = [];
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native/series" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        patches.push(body);
        return Response.json({ ...body, updated: 1 });
      }
      return Response.json({});
    });
    renderWithQuery(<TaskBoardSeriesRename projectId="proj-a" seriesId="design" name="Web: API" />);
    fireEvent.click(screen.getByRole("button", { name: "Rename series" }));
    const renameInput = screen.getByLabelText("Series name") as HTMLInputElement;
    expect(renameInput.value).toBe("Web: API");
    fireEvent.change(renameInput, { target: { value: "Web: v2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(patches).toEqual([{ project: "proj-a", series_id: "design", name: "Web: v2" }]),
    );
  });

  it("submits existing native series by id only so stale form labels cannot undo a rename", async () => {
    let postBody: Record<string, unknown> | null = null;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native" && init?.method === "POST") {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return Response.json({
          uid: "n-existing-1",
          title: postBody.title,
          progress: "needs-action",
          "omnigent.ai:source": "native",
          "omnigent.ai:project": "proj-a",
          "omnigent.ai:group": { id: "design", name: "Research" },
        });
      }
      return Response.json({});
    });
    const existingTask: BoardTask = {
      uid: "n-old",
      title: "Existing",
      progress: "needs-action",
      "omnigent.ai:source": "native",
      "omnigent.ai:project": "proj-a",
      "omnigent.ai:group": { id: "design", name: "Design" },
    };
    const onCreated = vi.fn();
    renderWithQuery(
      <TaskNativeCreate
        sessions={[]}
        tasks={[existingTask]}
        defaultProjectId="proj-a"
        onCreated={onCreated}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    fireEvent.change(screen.getByLabelText("Quick add task"), { target: { value: "New task" } });
    fireEvent.change(screen.getByLabelText(/Series/), { target: { value: "design" } });
    fireEvent.click(screen.getByRole("button", { name: "Create task" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    const submitted = postBody as Record<string, unknown> | null;
    expect(submitted).toMatchObject({
      title: "New task",
      project: "proj-a",
      group: { id: "design" },
    });
    expect((submitted?.group as Record<string, unknown> | undefined)?.name).toBeUndefined();
  });

  it("blocks keys exceeding 64 code points even within 20 display columns and sends project:null for no-project series", async () => {
    let postBody: Record<string, unknown> | null = null;
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native" && init?.method === "POST") {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return Response.json({
          uid: "n-noproj-1",
          title: postBody.title,
          progress: "needs-action",
          "omnigent.ai:source": "native",
          "omnigent.ai:group": { id: "s-1", name: "无项目" },
        });
      }
      return Response.json({});
    });
    const onCreated = vi.fn();
    renderWithQuery(<TaskNativeCreate sessions={[]} tasks={[]} onCreated={onCreated} />);
    fireEvent.click(screen.getByRole("button", { name: "New task" }));
    fireEvent.change(screen.getByLabelText("Quick add task"), {
      target: { value: "No project task" },
    });
    const keyInput = screen.getByLabelText(/Key \(optional\)/);
    fireEvent.change(keyInput, { target: { value: `A${"\u0301".repeat(64)}` } });
    expect(screen.getByRole("button", { name: "Create task" })).toBeDisabled();
    fireEvent.change(keyInput, { target: { value: "OK-1" } });
    fireEvent.change(screen.getByLabelText(/Series/), { target: { value: "__new" } });
    fireEvent.change(screen.getByLabelText(/New series name/), { target: { value: "无项目" } });
    fireEvent.click(screen.getByRole("button", { name: "Create task" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody).toMatchObject({
      title: "No project task",
      project: null,
      key: "OK-1",
      series: "无项目",
    });
  });

  it("ignores a late rename response after switching to another series' draft", async () => {
    let resolveFirst!: (resp: Response) => void;
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v1/me/tasks/native/series" && init?.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        });
      }
      return Promise.resolve(Response.json({}));
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={client}>
        <TaskBoardSeriesRename projectId="proj-a" seriesId="design" name="Alpha Series" />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Rename series" }));
    fireEvent.change(screen.getByLabelText("Series name"), { target: { value: "Renamed A" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    // Switch to series B while A's PATCH is still in flight.
    view.rerender(
      <QueryClientProvider client={client}>
        <TaskBoardSeriesRename projectId="proj-b" seriesId="design" name="Beta Series" />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Rename series" }));
    fireEvent.change(screen.getByLabelText("Series name"), { target: { value: "Draft B" } });
    resolveFirst(
      Response.json({ project: "proj-a", series_id: "design", name: "Renamed A", updated: 1 }),
    );
    await waitFor(() =>
      expect((screen.getByLabelText("Series name") as HTMLInputElement).value).toBe("Draft B"),
    );
  });
});

describe("D4 reminders: who/what/when/how and receipts", () => {
  it("submits 4-part reminder (who, what, when, how, confirm window) and sends receipts", async () => {
    const task = {
      uid: "n-rem-1",
      title: "Ship reminder receipts",
      progress: "in-process",
      updated: "2026-12-08T08:00:00Z",
      "omnigent.ai:source": "native",
      "omnigent.ai:owner": "session:sess-holder",
      "omnigent.ai:group": { id: "proj-1", name: "Omnigent Core" },
    } as BoardTask;
    const sessions = [
      {
        id: "sess-holder",
        title: "Holder session",
        status: "idle" as const,
        archived: false,
        parent_session_id: "sess-parent",
        project_id: "proj-1",
      },
      {
        id: "sess-parent",
        title: "Parent session",
        status: "idle" as const,
        archived: false,
        project_id: "proj-1",
      },
    ];
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/tasks/attention/item")) {
        return Response.json({
          ref: "native/n-rem-1",
          star: 0,
          star_actor: null,
          star_at: null,
          watch: false,
          watch_reason: null,
          expected_by: null,
          snooze_until: null,
          snooze_on_activity: false,
          pinned_note: null,
          pinned_actor: null,
          checklist: [],
          updated_at: null,
          events: [],
          effective_expected_by: null,
        });
      }
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: "sess-parent",
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url === "/v1/me/schedule/reminders" && init?.method === "POST") {
        return Response.json({
          reminder: {
            id: "rem-new",
            target: "coordinator:proj-1",
            ref: "native/n-rem-1",
            text: "Review results and close",
            when: { every_minutes: 60 },
            action: "review_close",
            channel: "daily_digest",
            confirm_after_minutes: 120,
            condition_kind: null,
            condition_ref: null,
            next_due_at: 1800000000,
            active: true,
            created_actor: "user:local",
            created_at: 1799990000,
          },
          merge_suggestions: [],
        });
      }
      if (url === "/v1/me/schedule/reminders/receipt" && init?.method === "POST") {
        return Response.json({
          receipt: {
            event_id: "rcpt-1",
            reminder_id: "rem-existing",
            delivery_id: "del-1",
            ref: "native/n-rem-1",
            status: "done",
            actor: "user:local",
            sender: "user:local",
            time: 1800000100,
            note: null,
            snooze_until: null,
            sender_notified: false,
            snooze_delivery_id: null,
          },
        });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          target: null,
          reminders: [
            {
              id: "rem-existing",
              target: "session:sess-parent",
              ref: "native/n-rem-1",
              text: "Check build and close",
              when: { every_minutes: 60 },
              action: "review_close",
              channel: "session_queue",
              confirm_after_minutes: 120,
              condition_kind: null,
              condition_ref: null,
              next_due_at: 1800000000,
              active: true,
              created_actor: "user:local",
              created_at: 1799990000,
              last_receipt: {
                event_id: "rcpt-0",
                delivery_id: "del-1",
                status: "seen",
                actor: "session:sess-parent",
                time: 1799999000,
                note: "Looking now",
              },
            },
          ],
          deliveries: [
            {
              id: "del-1",
              target: "session:sess-parent",
              kind: "reminder",
              reminder_id: "rem-existing",
              ref: "native/n-rem-1",
              text: "[Review & close] Check build and close",
              due_at: 1799998000,
              window_at: 1799998000,
              urgency: "normal",
              mode: "wake",
              state: "delivered",
              attempts: 1,
              delivered_at: 1799998100,
              batch_id: "b1",
              created_actor: "user:local",
              created_at: 1799998000,
            },
          ],
          items: [],
          unconfirmed_deliveries: [],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      return Response.json({});
    });

    renderWithQuery(<TaskAttentionBlocks task={task} sessions={sessions} />);

    // Existing reminder displays recipient, action, channel, and receipt status.
    const remRow = (await screen.findByText(/Check build and close/)).closest(".tb-attn-rem-item")!;
    expect(remRow.textContent).toContain("Parent session");
    expect(remRow.textContent).toContain("Review & close");
    expect(remRow.textContent).toContain("Seen");

    // Clicking Done receipt button posts receipt to /v1/me/schedule/reminders/receipt.
    fireEvent.click(screen.getByRole("button", { name: "Mark reminder done" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/schedule/reminders/receipt",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            reminder_id: "rem-existing",
            delivery_id: "del-1",
            status: "done",
          }),
        }),
      ),
    );

    // Fill 4-part reminder form: who = project coordinator, what = review_close, when = every 60, how = daily_digest, confirm = 120.
    fireEvent.change(screen.getByLabelText("Remind who"), {
      target: { value: "coordinator:proj-1" },
    });
    fireEvent.change(screen.getByLabelText("Reminder action"), {
      target: { value: "review_close" },
    });
    fireEvent.change(screen.getByLabelText("Reminder schedule type"), {
      target: { value: "every" },
    });
    fireEvent.change(screen.getByLabelText("Delivery channel"), {
      target: { value: "daily_digest" },
    });
    fireEvent.change(screen.getByLabelText("Confirmation deadline"), {
      target: { value: "120" },
    });
    fireEvent.change(screen.getByLabelText("Reminder message"), {
      target: { value: "Review results and close" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/schedule/reminders",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            target: "coordinator:proj-1",
            text: "Review results and close",
            when: { every_minutes: 60 },
            ref: "native/n-rem-1",
            action: "review_close",
            channel: "daily_digest",
            confirm_after_minutes: 120,
          }),
        }),
      ),
    );
  });

  it("shows receipt badges and quick receipt actions in TaskScheduleList and surfaces unconfirmed reminders in boardAttention", async () => {
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/v1/me/schedule/reminders/receipt") && init?.method === "POST") {
        return Response.json({
          receipt: {
            event_id: "rcpt-sched-1",
            reminder_id: "rem-s1",
            delivery_id: "del-s1",
            status: "seen",
            time: 1800000200,
          },
        });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          target: "session:sess-1",
          reminders: [],
          deliveries: [],
          items: [
            {
              id: "del-s1",
              origin: "attention_delivery",
              kind: "reminder",
              reminder_id: "rem-s1",
              target: "session:sess-1",
              ref: "native/n-1",
              text: "Check rollout health",
              action: "review_close",
              channel: "session_queue",
              receipt: {
                event_id: "rcpt-miss-1",
                delivery_id: "del-s1",
                status: "unconfirmed",
                time: 1800000100,
              },
              next_fire_at: 1800000000,
              state: "pending",
              can_merge: false,
            },
          ],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      return Response.json({});
    });

    renderWithQuery(<TaskScheduleList sessionId="sess-1" />);
    expect(await screen.findByText("Check rollout health")).toBeTruthy();
    expect(screen.getByText("Review & close")).toBeTruthy();
    expect(screen.getByText("Unconfirmed")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Mark reminder seen" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/schedule/reminders/receipt",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            delivery_id: "del-s1",
            reminder_id: "rem-s1",
            status: "seen",
          }),
        }),
      ),
    );

    const task: BoardTask = {
      uid: "n-1",
      title: "Rollout task",
      progress: "in-process",
      updated: "2026-12-08T08:00:00Z",
      "omnigent.ai:source": "native",
    };
    const attn = boardAttention([task], [], new Set(), Date.now(), false, []);
    expect(attn.waiting).toEqual([]);
  });

  it("hides reminder receipt actions when only pending deliveries exist", async () => {
    mocks.fetch.mockImplementation(async (url: string) => {
      if (url.startsWith("/v1/me/attention/settings")) {
        return Response.json({
          personal: {
            timezone: "UTC",
            auto_watch: { created: true, dispatched: true, replied: true },
            window_minutes: 30,
            wake_cap_hour: 2,
            wake_cap_day: 20,
            quiet_hours: { enabled: false, start: "22:00", end: "08:00" },
            digests: [],
          },
          project: {
            coordinator_session_id: null,
            expected_default_hours: 24,
            stall_after_minutes: 120,
            max_nudges: 2,
            close_gate: "remind",
            done_unticked_nudge: true,
          },
        });
      }
      if (url.startsWith("/v1/me/tasks/attention/item")) {
        return Response.json({
          ref: "native/n-pend",
          star: 0,
          star_actor: null,
          star_at: null,
          watch: false,
          watch_reason: null,
          expected_by: null,
          snooze_until: null,
          snooze_on_activity: false,
          pinned_note: null,
          pinned_actor: null,
          checklist: [],
          updated_at: null,
          events: [],
          effective_expected_by: null,
        });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          reminders: [
            {
              id: "rem-pending",
              target: "user",
              ref: "native/n-pend",
              text: "Still queued",
              when: { at: 1900000000 },
              action: "review_close",
              channel: "inbox",
              condition_kind: null,
              condition_ref: null,
              next_due_at: 1900000000,
              active: true,
              created_actor: "user:local",
              created_at: 1800000000,
            },
          ],
          deliveries: [
            {
              id: "del-pending",
              target: "user",
              kind: "reminder",
              reminder_id: "rem-pending",
              ref: "native/n-pend",
              text: "Still queued",
              due_at: 1900000000,
              window_at: 1900000000,
              urgency: "normal",
              mode: "wake",
              state: "pending",
              attempts: 0,
              delivered_at: null,
            },
          ],
          items: [],
          unconfirmed_deliveries: [],
          excluded_sources: ["flows"],
          notes: "",
          window_minutes: 30,
        });
      }
      return Response.json({});
    });
    const task: BoardTask = {
      uid: "n-pend",
      title: "Pending reminder task",
      progress: "in-process",
      "omnigent.ai:source": "native",
    };
    renderWithQuery(<TaskAttentionBlocks task={task} sessions={[]} />);
    expect(await screen.findByText(/Still queued/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Mark reminder seen" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Mark reminder done" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Snooze reminder 1 hour" })).toBeNull();
  });

  it("provides Resume, Shelve, and Close actions with Undo for native and reported stalled tasks", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
      calls.push({
        url,
        method: init?.method ?? "GET",
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      return Response.json({});
    });
    const merged = {
      waitKinds: [
        {
          id: "stall",
          soft: true,
          items: [
            {
              id: "stall:native:nat-1",
              kind: "stall",
              text: "Native stalled work",
              task: {
                source: "native",
                uid: "nat-1",
                key: "N-1",
                title: "Native stalled work",
                projectKey: "",
                groupId: "",
                progress: "in-process",
                state: "stalled",
                scheduled: false,
                plannedAt: null,
                liveSessions: [],
                workedSessions: [],
              },
            },
            {
              id: "stall:tracker-a:rep-1",
              kind: "stall",
              text: "Reported stalled work",
              task: {
                source: "tracker-a",
                uid: "rep-1",
                key: "R-1",
                title: "Reported stalled work",
                projectKey: "",
                groupId: "",
                progress: "in-process",
                state: "stalled",
                scheduled: false,
                plannedAt: null,
                liveSessions: [],
                workedSessions: [],
              },
            },
          ],
        },
      ],
    } as unknown as MergedOverview;

    const toasts: unknown[] = [];
    const onToast = (event: Event) => {
      toasts.push((event as CustomEvent<{ content: unknown }>).detail?.content);
    };
    window.addEventListener("omnigent:toast", onToast);
    const onSelectTask = vi.fn();
    try {
      renderWithQuery(
        <TaskBoardOverviewWaitDrawer
          merged={merged}
          filterKind="stall"
          onClose={vi.fn()}
          onSelectTask={onSelectTask}
          onSelectSession={vi.fn()}
        />,
      );

      const resumeButtons = screen.getAllByRole("button", { name: "Resume" });
      fireEvent.click(resumeButtons[0]);
      expect(onSelectTask).toHaveBeenCalledWith({ source: "native", uid: "nat-1" });

      // Native task -> Shelve writes atomic shelved=true without clobbering existing keywords.
      const shelveButtons = screen.getAllByRole("button", { name: "Shelve" });
      fireEvent.click(shelveButtons[0]);
      await waitFor(() =>
        expect(calls).toContainEqual({
          url: "/v1/me/tasks/native?uid=nat-1",
          method: "PATCH",
          body: { shelved: true },
        }),
      );

      // Native shelve undo sends shelved=false.
      await waitFor(() => expect(toasts.length).toBeGreaterThanOrEqual(1));
      const { unmount } = render(toasts[toasts.length - 1] as React.ReactElement);
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      unmount();
      await waitFor(() =>
        expect(calls).toContainEqual({
          url: "/v1/me/tasks/native?uid=nat-1",
          method: "PATCH",
          body: { shelved: false },
        }),
      );

      // Reported task -> Close sets board_mark="closed" via attention endpoint without client hiding.
      // closeButtons[0] is the drawer header Close button, [1] is nat-1, [2] is rep-1.
      const closeButtons = screen.getAllByRole("button", { name: "Close" });
      fireEvent.click(closeButtons[2]);
      await waitFor(() =>
        expect(calls).toContainEqual({
          url: "/v1/me/tasks/attention/item?ref=tracker-a%2Frep-1",
          method: "PATCH",
          body: { board_mark: "closed" },
        }),
      );
      expect(screen.getByText("Reported stalled work")).toBeInTheDocument();

      // Shelve / Close stay hidden when native attention capability is disabled.
      cleanup();
      renderWithQuery(
        <TaskBoardOverviewWaitDrawer
          merged={merged}
          filterKind="stall"
          nativeAttentionOn={false}
          onClose={vi.fn()}
          onSelectTask={onSelectTask}
          onSelectSession={vi.fn()}
        />,
      );
      expect(screen.getAllByRole("button", { name: "Resume" })).toHaveLength(2);
      expect(screen.queryByRole("button", { name: "Shelve" })).toBeNull();
      // Only the drawer header Close button remains (no stalled-item Close buttons).
      expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);
    } finally {
      window.removeEventListener("omnigent:toast", onToast);
    }
  });
});
