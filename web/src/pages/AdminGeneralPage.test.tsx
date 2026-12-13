import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSharing, useSetSharing } from "@/hooks/useSharing";
import type * as SessionArchiveApi from "@/lib/sessionArchiveApi";
import {
  useInitializeSessionArchive,
  usePreviewSessionArchive,
  usePreviewSessionAutoArchive,
  useSessionArchive,
  useUpdateSessionArchiveMonths,
  useUpdateSessionAutoArchiveDays,
} from "@/lib/sessionArchiveApi";
import { AdminGeneralPage } from "./AdminGeneralPage";

/** Settings rows read shell support through queries, as under the app. */
const queryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });

const mocks = vi.hoisted(() => ({
  isAdmin: true,
  singleUser: false,
  nestedAgents: true,
  advisorAvailable: false,
  advisor: undefined as { can_manage_workspace: boolean } | undefined,
  attachmentLimits: undefined as { file_bytes?: number | null } | undefined,
  attachmentOversizeToFilesystem: false,
  sessionArchiveAvailable: false,
}));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => mocks.isAdmin }));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    single_user: mocks.singleUser,
    sibling_sessions: mocks.nestedAgents,
    attachment_limits: mocks.attachmentLimits,
    attachment_oversize_to_filesystem: mocks.attachmentOversizeToFilesystem,
    session_archive_available: mocks.sessionArchiveAvailable,
  }),
}));
vi.mock("@/hooks/useSharing", () => ({ useSharing: vi.fn(), useSetSharing: vi.fn() }));
vi.mock("@/lib/sessionArchiveApi", async (importOriginal) => {
  const actual = await importOriginal<typeof SessionArchiveApi>();
  return {
    ...actual,
    useSessionArchive: vi.fn(),
    useUpdateSessionArchiveMonths: vi.fn(),
    useInitializeSessionArchive: vi.fn(),
    usePreviewSessionArchive: vi.fn(),
    useUpdateSessionAutoArchiveDays: vi.fn(),
    usePreviewSessionAutoArchive: vi.fn(),
  };
});
vi.mock("@/hooks/useProactiveAgentSettings", () => ({
  useProactiveAgentSettings: () => ({
    available: mocks.advisorAvailable || mocks.advisor !== undefined,
    settings: mocks.advisor,
  }),
}));
vi.mock("@/components/ProactiveAgentAdminControls", () => ({
  ProactiveAgentAdminControls: () => <div data-testid="advisor-admin-controls" />,
}));
vi.mock("@/components/ProactiveAgentSettingControl", () => ({
  ProactiveAgentSettingControl: ({ scope, children }: { scope: string; children?: ReactNode }) => (
    <div data-testid={`advisor-control-${scope}`}>{children}</div>
  ),
}));
const mutate = vi.fn();
const mutateMonths = vi.fn();
const mutateInit = vi.fn();
const mutatePreview = vi.fn();
const mutateAutoDays = vi.fn();
const mutateAutoPreview = vi.fn();

function renderPage() {
  return render(
    <QueryClientProvider client={queryClient()}>
      <MemoryRouter>
        <AdminGeneralPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.isAdmin = true;
  mocks.singleUser = false;
  mocks.nestedAgents = true;
  mocks.advisorAvailable = false;
  mocks.advisor = undefined;
  mocks.attachmentLimits = undefined;
  mocks.attachmentOversizeToFilesystem = false;
  mocks.sessionArchiveAvailable = false;
  vi.mocked(useSharing).mockReturnValue({
    data: {
      sibling_session_destinations: "any_host",
      sibling_session_destinations_editable: true,
      sibling_session_destinations_options: [
        "current_host",
        "current_host_or_new_sandbox",
        "any_host",
      ],
      attachment_max_file_bytes: 500 * 1024 * 1024,
      attachment_max_file_bytes_editable: true,
    },
  } as never);
  vi.mocked(useSetSharing).mockReturnValue({ mutate, isPending: false } as never);
  vi.mocked(useSessionArchive).mockReturnValue({ data: undefined, isLoading: false } as never);
  vi.mocked(useUpdateSessionArchiveMonths).mockReturnValue({
    mutate: mutateMonths,
    isPending: false,
  } as never);
  vi.mocked(useInitializeSessionArchive).mockReturnValue({
    mutate: mutateInit,
    isPending: false,
  } as never);
  vi.mocked(usePreviewSessionArchive).mockReturnValue({
    mutate: mutatePreview,
    isPending: false,
  } as never);
  vi.mocked(useUpdateSessionAutoArchiveDays).mockReturnValue({
    mutate: mutateAutoDays,
    isPending: false,
  } as never);
  vi.mocked(usePreviewSessionAutoArchive).mockReturnValue({
    mutate: mutateAutoPreview,
    isPending: false,
  } as never);
});
afterEach(cleanup);

describe("AdminGeneralPage", () => {
  it("shows the workspace Omni Advisor switch when the server offers it", () => {
    mocks.nestedAgents = false;
    mocks.advisor = { can_manage_workspace: true };
    renderPage();
    expect(screen.getByTestId("advisor-control-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("advisor-admin-controls")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Nested agent destinations" })).toBeNull();
  });

  it("hides the Omni Advisor switch from callers who cannot manage it", () => {
    mocks.advisor = { can_manage_workspace: false };
    renderPage();
    expect(screen.queryByTestId("advisor-control-workspace")).toBeNull();
    expect(screen.queryByTestId("advisor-admin-controls")).toBeNull();
    expect(screen.queryByTestId("settings-group-admin-proactive-agent")).toBeNull();
  });

  it("keeps the Omni Advisor group while its settings are loading or failed to load", () => {
    // The control itself shows the loading or failure state; the page must not
    // drop the group just because the settings are not in hand yet.
    mocks.nestedAgents = false;
    mocks.advisorAvailable = true;
    renderPage();
    expect(screen.getByTestId("settings-group-admin-proactive-agent")).toBeInTheDocument();
    expect(screen.getByTestId("advisor-control-workspace")).toBeInTheDocument();
  });

  it.each(["disabled", "non-admin"])("does not expose destinations when %s", (mode) => {
    mocks.nestedAgents = mode !== "disabled";
    mocks.isAdmin = mode !== "non-admin";
    renderPage();
    expect(screen.queryByRole("combobox", { name: "Nested agent destinations" })).toBeNull();
    expect(useSharing).toHaveBeenLastCalledWith({ enabled: false });
  });

  it("permits the local single-user administrator", () => {
    mocks.isAdmin = false;
    mocks.singleUser = true;
    renderPage();
    expect(screen.getByRole("combobox", { name: "Nested agent destinations" })).toBeEnabled();
    expect(useSharing).toHaveBeenLastCalledWith({ enabled: true });
  });

  it("saves the selected destinations", async () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "Admin settings" })).toBeInTheDocument();
    const trigger = screen.getByRole("combobox", { name: "Nested agent destinations" });
    expect(trigger).toHaveTextContent("Any available host");
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole("option", { name: /Current host or new sandbox/ }));
    expect(mutate).toHaveBeenCalledWith(
      { sibling_session_destinations: "current_host_or_new_sandbox" },
      expect.anything(),
    );
  });

  it("disables deployment-managed destinations", () => {
    const state = vi.mocked(useSharing)().data!;
    vi.mocked(useSharing).mockReturnValue({
      data: { ...state, sibling_session_destinations_editable: false },
    } as never);
    renderPage();
    expect(screen.getByRole("combobox", { name: "Nested agent destinations" })).toBeDisabled();
    expect(mutate).not.toHaveBeenCalled();
  });

  it("shows a settings-load failure", () => {
    vi.mocked(useSharing).mockReturnValue({ error: new Error("Load failed") } as never);
    renderPage();
    expect(screen.getByRole("alert")).toHaveTextContent("Load failed");
  });

  it("offers only advertised choices and displays save errors", async () => {
    const state = vi.mocked(useSharing)().data!;
    vi.mocked(useSharing).mockReturnValue({
      data: { ...state, sibling_session_destinations_options: ["any_host", "current_host"] },
    } as never);
    mutate.mockImplementationOnce((_value, { onError }) => onError(new Error("Save failed")));
    renderPage();
    fireEvent.click(screen.getByRole("combobox", { name: "Nested agent destinations" }));
    expect(screen.queryByRole("option", { name: /Current host or new sandbox/ })).toBeNull();
    fireEvent.click(await screen.findByRole("option", { name: /Current host only/ }));
    expect(screen.getByRole("alert")).toHaveTextContent("Save failed");
  });

  it("shows and saves the attachment size limit even when nested agents and advisor are off", () => {
    mocks.nestedAgents = false;
    mocks.attachmentLimits = { file_bytes: 500 * 1024 * 1024 };
    mocks.attachmentOversizeToFilesystem = true;
    mutate.mockImplementationOnce((_value, { onSuccess }) => onSuccess());
    renderPage();

    const input = screen.getByRole("spinbutton", { name: "Attachment size limit" });
    expect(input).toHaveValue(500);
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    fireEvent.change(input, { target: { value: "250" } });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(mutate).toHaveBeenCalledWith(
      { attachment_max_file_bytes: 250 * 1024 * 1024 },
      expect.anything(),
    );
    expect(screen.getByRole("status")).toHaveTextContent("Saved");
  });

  it("accepts 0 for unlimited and rejects invalid attachment limit values", () => {
    mocks.attachmentLimits = { file_bytes: 500 * 1024 * 1024 };
    mocks.attachmentOversizeToFilesystem = true;
    renderPage();

    const input = screen.getByRole("spinbutton", { name: "Attachment size limit" });
    const save = screen.getByRole("button", { name: "Save" });

    fireEvent.change(input, { target: { value: "-5" } });
    fireEvent.click(save);
    expect(mutate).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("whole number of MB");

    fireEvent.change(input, { target: { value: "0" } });
    fireEvent.click(save);
    expect(mutate).toHaveBeenCalledWith({ attachment_max_file_bytes: 0 }, expect.anything());
  });

  it("hides attachment limit when the server omits editability and guards unmodified Enter on sub-MB caps", () => {
    mocks.attachmentLimits = { file_bytes: 256 * 1024 };
    mocks.attachmentOversizeToFilesystem = true;
    const state = vi.mocked(useSharing)().data!;
    vi.mocked(useSharing).mockReturnValueOnce({
      data: {
        ...state,
        attachment_max_file_bytes: undefined,
        attachment_max_file_bytes_editable: undefined,
      },
    } as never);
    renderPage();
    expect(screen.queryByRole("spinbutton", { name: "Attachment size limit" })).toBeNull();
    cleanup();

    vi.mocked(useSharing).mockReturnValue({
      data: {
        ...state,
        attachment_max_file_bytes: 256 * 1024,
        attachment_max_file_bytes_editable: true,
      },
    } as never);
    renderPage();
    const input = screen.getByRole("spinbutton", { name: "Attachment size limit" });
    expect(input).toHaveValue(1);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mutate).not.toHaveBeenCalled();
  });

  it("renders the Session archive card independently of unrelated features and handles init, save, and preview", () => {
    mocks.nestedAgents = false;
    mocks.advisorAvailable = false;
    mocks.attachmentOversizeToFilesystem = false;
    mocks.sessionArchiveAvailable = true;
    vi.mocked(useSessionArchive).mockReturnValue({
      data: {
        object: "session_archive",
        archive_dir: "/opt/work/omnigent/cold",
        retention_months: 2,
        retention_months_config_default: 2,
        retention_months_override: null,
        retention_months_max: 120,
        dry_run: true,
        state: "blocked",
        folder_ready: false,
        blocked_reason: "not_initialized",
        blocked_detail: "Archive folder has not been initialized yet.",
        archive_id: null,
        free_bytes: 10 * 1024 ** 3,
        can_initialize: true,
        cutoff: 1790812800,
        cutoff_iso: "2026-10-01T00:00:00Z",
        last_run: { mode: "dry-run", trees_packed: 0, sessions_deleted: 0, errors: 0 },
        auto_archive: {
          days: 7,
          days_config_default: 7,
          days_override: null,
          child_days: 7,
          child_days_config_default: 7,
          child_days_override: null,
          max_days: 3650,
          dry_run: false,
          state: "running",
          last_run: null,
        },
        months: [
          {
            month: "2026-09",
            tree_count: 2,
            session_count: 5,
            size_bytes: 2048,
            restorable_tree_count: 2,
            restored_tree_count: 0,
          },
        ],
      },
      isLoading: false,
    } as never);
    mutateMonths.mockImplementationOnce((_val, { onSuccess }) => onSuccess());
    mutatePreview.mockImplementationOnce((_val, { onSuccess }) =>
      onSuccess({
        workspace_id: 0,
        months: 3,
        cutoff: 1788220800,
        cutoff_iso: "2026-09-01T00:00:00Z",
        tree_count: 4,
        session_count: 11,
        trees: [],
      }),
    );

    renderPage();
    expect(screen.getByTestId("settings-group-admin-session-archive")).toBeInTheDocument();
    expect(screen.getByTestId("session-archive-state-badge")).toHaveTextContent("Blocked");
    expect(screen.getByText("/opt/work/omnigent/cold")).toBeInTheDocument();
    expect(screen.getByText("2026-10-01T00:00:00Z")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Initialize" }));
    expect(mutateInit).toHaveBeenCalledTimes(1);

    const input = screen.getByRole("spinbutton", { name: "Cold archive retention" });
    expect(input).toHaveValue(2);
    fireEvent.change(input, { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(mutateMonths).toHaveBeenCalledWith(3, expect.anything());

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(screen.getByTestId("session-archive-preview-result")).toHaveTextContent(
      "4 trees (11 sessions) eligible before 2026-09-01 UTC",
    );
    expect(screen.getByRole("link", { name: /Browse cold archive/ })).toHaveAttribute(
      "href",
      "/settings/cold-archive",
    );
  });

  it("saves and previews the idle auto-archive windows beside their labels", () => {
    mocks.nestedAgents = false;
    mocks.advisorAvailable = false;
    mocks.attachmentOversizeToFilesystem = false;
    mocks.sessionArchiveAvailable = true;
    vi.mocked(useSessionArchive).mockReturnValue({
      data: {
        object: "session_archive",
        archive_dir: null,
        retention_months: 0,
        retention_months_config_default: 0,
        retention_months_override: null,
        retention_months_max: 120,
        dry_run: true,
        state: "off",
        folder_ready: false,
        blocked_reason: null,
        blocked_detail: null,
        archive_id: null,
        free_bytes: null,
        can_initialize: false,
        cutoff: null,
        cutoff_iso: null,
        last_run: null,
        auto_archive: {
          days: 7,
          days_config_default: 7,
          days_override: null,
          child_days: 7,
          child_days_config_default: 7,
          child_days_override: null,
          max_days: 3650,
          dry_run: false,
          state: "running",
          last_run: null,
        },
        months: [],
      },
      isLoading: false,
    } as never);
    mutateAutoDays.mockImplementationOnce((_value, { onSuccess }) => onSuccess());
    mutateAutoPreview.mockImplementationOnce((_value, { onSuccess }) =>
      onSuccess({
        workspace_id: 0,
        days: 7,
        child_days: 7,
        top_level_cutoff: 1790000000,
        top_level_cutoff_iso: "2026-11-01T00:00:00Z",
        child_cutoff: 1790000000,
        child_cutoff_iso: "2026-11-01T00:00:00Z",
        top_level_count: 2,
        child_count: 10,
        total_count: 12,
        truncated: false,
        excluded_counts: {
          busy: 3,
          pending_prompt: 0,
          scheduled_or_timer: 1,
          keep_warm: 0,
          pinned: 0,
          active_descendant: 0,
        },
        orphaned_under_archived: 4,
        candidates: [],
        dry_run: false,
        state: "running",
        ran_at: 1790604800,
      }),
    );

    renderPage();
    const topInput = screen.getByRole("spinbutton", { name: "Top-level idle days" });
    const childInput = screen.getByRole("spinbutton", { name: "Child idle days" });
    expect(topInput).toHaveValue(7);
    expect(childInput).toHaveValue(7);

    fireEvent.change(topInput, { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Save idle windows" }));
    // Only the edited tier is sent; the untouched one keeps its config default.
    expect(mutateAutoDays).toHaveBeenCalledWith({ days: 3 }, expect.anything());
    expect(screen.getByText("Saved")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Preview idle archive" }));
    expect(screen.getByTestId("session-auto-archive-preview-result")).toHaveTextContent(
      "Would archive 12 sessions (2 top-level, 10 child).",
    );
    expect(screen.getByTestId("session-auto-archive-preview-result")).toHaveTextContent(
      "Saves 3 running, 1 scheduled.",
    );
    expect(screen.getByTestId("session-auto-archive-preview-result")).toHaveTextContent(
      "4 of them sit under an already archived parent.",
    );
  });
});
