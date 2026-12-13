import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { ColdArchivePage } from "./ColdArchivePage";

const mocks = vi.hoisted(() => ({
  isAdmin: true,
  singleUser: false,
  sessionArchiveAvailable: true,
}));

vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => mocks.isAdmin }));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    single_user: mocks.singleUser,
    session_archive_available: mocks.sessionArchiveAvailable,
  }),
}));
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

beforeEach(() => {
  mocks.isAdmin = true;
  mocks.singleUser = false;
  mocks.sessionArchiveAvailable = true;
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("ColdArchivePage", () => {
  it("lists months and trees, restores a cold tree, and invalidates the conversations cache", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/session-archive") {
        return jsonResponse({
          object: "session_archive",
          archive_dir: "/opt/work/omnigent/cold",
          retention_days: 60,
          retention_days_config_default: 60,
          retention_days_override: null,
          retention_days_max: 3650,
          dry_run: false,
          state: "running",
          folder_ready: true,
          blocked_reason: null,
          blocked_detail: null,
          archive_id: "arch-1",
          free_bytes: 5 * 1024 ** 3,
          can_initialize: false,
          cutoff: 1790812800,
          cutoff_iso: "2026-10-01T00:00:00Z",
          last_run: null,
          months: [
            {
              month: "2026-09",
              tree_count: 2,
              session_count: 5,
              size_bytes: 120_000,
              restorable_tree_count: 1,
              restored_tree_count: 1,
            },
          ],
        });
      }
      if (url === "/v1/session-archive/months/2026-09") {
        return jsonResponse({
          workspace_id: 0,
          month: "2026-09",
          trees: [
            {
              root_id: "11111111111111111111111111111111",
              title: "September migration",
              month: "2026-09",
              member_count: 3,
              last_activity: 1758326400,
              archived_at: 1758412800,
              packed_at: 1796600000,
              size_bytes: 80_000,
              status: "deleted",
              generations_count: 1,
              missing_blob_count: 0,
              live_member_count: 0,
            },
            {
              root_id: "22222222222222222222222222222222",
              title: "Already restored session",
              month: "2026-09",
              member_count: 2,
              last_activity: 1758240000,
              archived_at: 1758326400,
              packed_at: 1796600000,
              size_bytes: 40_000,
              status: "restored",
              generations_count: 1,
              missing_blob_count: 0,
              live_member_count: 2,
            },
          ],
        });
      }
      if (url === "/v1/session-archive/restore" && init?.method === "POST") {
        return jsonResponse({
          workspace_id: 0,
          root_id: "11111111111111111111111111111111",
          inserted: [
            "11111111111111111111111111111111",
            "33333333333333333333333333333333",
            "44444444444444444444444444444444",
          ],
          skipped_live: [],
          missing_blobs: [],
          generations_used: ["11111111111111111111111111111111-20261207T000000Z.jsonl.zst"],
          upgraded_from_revision: null,
        });
      }
      return jsonResponse({ error: { message: "unexpected" } }, 404);
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ColdArchivePage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("September migration")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Already live" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Restore tree" }));

    await waitFor(() => {
      expect(screen.getByText(/Restored 3 sessions/)).toBeInTheDocument();
    });
    expect(screen.getByRole("link", { name: "Open session" })).toHaveAttribute(
      "href",
      "/c/11111111111111111111111111111111",
    );
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  it("blocks non-admin callers cleanly", () => {
    mocks.isAdmin = false;
    mocks.singleUser = false;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ColdArchivePage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(
      screen.getByText("You don't have permission to browse or restore cold archives."),
    ).toBeInTheDocument();
  });

  it("renders read-only cold detail digest and notice for non-admin owners with ?root=", async () => {
    mocks.isAdmin = false;
    mocks.singleUser = false;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/cold/11111111111111111111111111111111") {
        return jsonResponse({
          object: "cold_session_detail",
          session_id: "11111111111111111111111111111111",
          root_id: "11111111111111111111111111111111",
          title: "Cold research digest",
          archive_month: "2026-09",
          project: "infra-core",
          agent_name: "codex",
          host_id: "host-tmb",
          git_branch: "feature/slm013",
          labels_text: "",
          digest_text: "Opening: check 60-day cold archive window",
          created_at: 1758240000,
          updated_at: 1758326400,
          archived_at: 1758412800,
          packed_at: 1796600000,
          member_count: 1,
        });
      }
      return jsonResponse({ error: { message: "unexpected" } }, 404);
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter
          initialEntries={[
            "/settings/cold-archive?month=2026-09&root=11111111111111111111111111111111",
          ]}
        >
          <ColdArchivePage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Cold research digest")).toBeInTheDocument();
    expect(screen.getByText(/Opening: check 60-day cold archive window/)).toBeInTheDocument();
    expect(screen.getByText("2026-09")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Archived to cold storage — ask a workspace admin to restore full transcript/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore tree" })).toBeNull();
  });
});
