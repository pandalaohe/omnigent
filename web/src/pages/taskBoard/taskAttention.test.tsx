import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import {
  ageChipState,
  checklistSummary,
  formatAgeChip,
  mapScheduleToLogEvents,
  publishTaskBoardWaitingCount,
  type AttentionItemDetail,
  type AttentionRowRecord,
  type UnifiedScheduleResponse,
} from "./taskAttentionApi";
import { boardAttention } from "./boardAttentionData";
import {
  HistoryUntickedBadge,
  TaskBoardNavBadge,
  TaskRowAttentionMarks,
} from "./TaskAttentionGlyphs";
import { TaskAttentionBlocks } from "./TaskAttentionBlocks";
import { TaskNativeCreate } from "./TaskNativeCreate";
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
          batch_id: null,
          created_actor: "user:local",
          created_at: 1_700_000_000,
        },
      ],
      items: [],
      excluded_sources: ["flows"],
      notes: "",
    };
    const events = mapScheduleToLogEvents(schedule);
    expect(events.map((e) => [e.source, e.uid, e.kind])).toEqual([
      ["native", "n-1", "reminder_deferred"],
      ["native", "n-2", "reminder_expired"],
    ]);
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
        return Response.json({ merged: ["timer-1"] });
      }
      if (url.startsWith("/v1/me/schedule")) {
        return Response.json({
          target: null,
          reminders: [],
          deliveries: [],
          items: [],
          excluded_sources: ["flows"],
          notes: "",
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
  });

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
});

describe("TaskScheduleList and TaskNativeCreate", () => {
  it("renders session Next up table with deferred/expired items and merge flow", async () => {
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
          suggestions: [{ target: "session:sess-1", anchor_id: "t-1", ids: ["t-1"], items: [] }],
        });
      }
      if (url === "/v1/me/schedule/merge" && init?.method === "POST") {
        return Response.json({ merged: ["t-1"] });
      }
      return Response.json({});
    });

    renderWithQuery(<TaskScheduleList sessionId="sess-1" />);
    expect(await screen.findByText("Close stale branch")).toBeTruthy();
    expect(screen.getByText("Deferred")).toBeTruthy();
    expect(screen.getByText("2/h · 20/d")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Check mergeable timers" }));
    expect(await screen.findByText("Merge nearby timers")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Merge into window" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/schedule/merge",
        expect.objectContaining({ method: "POST" }),
      ),
    );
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
        expect.objectContaining({ method: "PATCH" }),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Add morning digest" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText(/Fix PATH lookup/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/v1/me/preferences/attention",
        expect.objectContaining({
          method: "PATCH",
          body: expect.stringContaining("attention_digest_upsert"),
        }),
      ),
    );
  });

  it("updates project attention settings and coordinator selection", async () => {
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
          data: [{ id: "root-1", title: "Project mother", archived: false, project_id: "proj-1" }],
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
          body: expect.stringContaining('"close_gate":"block"'),
        }),
      ),
    );
  });

  it("returns null gracefully when rendered without a QueryClientProvider", () => {
    const { container } = render(<PersonalAttentionSettingsSection />);
    expect(container.textContent).toBe("");
  });
});

describe("TaskBoardNavBadge and project create request", () => {
  afterEach(() => {
    publishTaskBoardWaitingCount(null);
  });

  it("syncs the sidebar nav badge from published waiting count", async () => {
    publishTaskBoardWaitingCount(3);
    renderWithQuery(<TaskBoardNavBadge isTaskBoardPage={false} />);
    expect(screen.getByTestId("task-board-nav-badge").textContent).toBe("3");
  });

  it("expands and pre-selects the requested project in TaskNativeCreate", () => {
    renderWithQuery(
      <TaskNativeCreate sessions={[]} createRequest={{ projectId: "proj-1", seq: 1 }} />,
    );
    const select = screen.getByLabelText("Project") as HTMLSelectElement;
    expect(select.value).toBe("proj-1");
  });
});
