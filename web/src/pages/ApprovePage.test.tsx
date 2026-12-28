// Tests for the standalone URL-mode ApprovePage
// (`/approve/:sessionId/:elicitationId`). The page is driven entirely by a
// single `authenticatedFetch` helper (mocked here) for both the initial GET
// and the resolve POST, and by route params via react-router (a real
// MemoryRouter + Route supplies them, since `@/lib/routing` falls back to
// react-router-dom). Each test pins one of the page's state-machine branches:
// loading, pending, resolved, submitted (approve/reject), and the error paths
// (bad status, network throw, missing params).

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { ApprovePage } from "./ApprovePage";
import * as identity from "@/lib/identity";

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));
const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  get uiLanguage() {
    return ui.language;
  },
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: () => "alice",
  subscribeIdentity: () => () => {},
}));

/** A Response-like stub: only `ok`, `status`, and `json()` are read. */
function jsonResponse(body: unknown, { ok = true, status = 200 } = {}): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as unknown as Response;
}

/** Render the page at a concrete `/approve/:sessionId/:elicitationId` route. */
function renderPage(sessionId = "sess_1", elicitationId = "eli_1", info = FALLBACK_SERVER_INFO) {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[`/approve/${sessionId}/${elicitationId}`]}>
        <Routes>
          <Route
            path="/approve/:sessionId/:elicitationId"
            element={
              <CapabilitiesProvider info={info}>
                <ApprovePage />
              </CapabilitiesProvider>
            }
          />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  ui.language = "en";
});

describe("ApprovePage states", () => {
  it.each([
    { mode: "local header", single: true, available: false, accounts: false, login: null },
    { mode: "accounts", single: true, available: true, accounts: true, login: "/login" },
    { mode: "OIDC", single: true, available: true, accounts: false, login: "/auth/login" },
    {
      mode: "multi-user accounts",
      single: false,
      available: true,
      accounts: true,
      login: "/login",
    },
    { mode: "multi-user header", single: false, available: false, accounts: false, login: null },
  ])(
    "renders the standalone restart approval for $mode",
    async ({ single, available, accounts, login }) => {
      vi.mocked(identity.authenticatedFetch).mockResolvedValue(
        jsonResponse({
          status: "pending",
          policy_name: "__ask_on_host_restart",
          message: "Restart the host?",
        }),
      );
      const info = {
        ...FALLBACK_SERVER_INFO,
        single_user: single,
        accounts_enabled: accounts,
        login_url: login,
        browser_approval_available: available,
      };
      renderPage("sess_1", "eli_1", info);
      expect(await screen.findByText("Restart the host?")).toBeVisible();
      if (available || !single) {
        expect(screen.getByText("Approval required")).toBeVisible();
        expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
        expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
      } else {
        expect(screen.getByText(/needs a signed-in browser/i)).toBeVisible();
        expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
      }
    },
  );

  it("fails closed when the backend omits the terminal card fields", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "__ask_on_terminal_agent_access",
        message: "Allow root terminal access",
      }),
    );
    renderPage();
    expect(await screen.findByText("Terminal approval details are unavailable.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByRole("link", { name: "Open this request in the session" })).toHaveAttribute(
      "href",
      "/c/sess_1",
    );
  });
  it("renders and resolves root approval when the backend forwards the frozen fields", async () => {
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(
        jsonResponse({
          status: "pending",
          policy_name: "__ask_on_terminal_agent_access",
          message: "Allow Agent A root access. Reason: repair",
          terminal_access_owner: "alice",
          terminal_access_terminal_id: "terminal-a",
          terminal_access_instance_id: "instance-a",
          terminal_access_host_id: "host-a",
        }),
      )
      .mockResolvedValue(jsonResponse({ status: "resolved" }));
    renderPage();
    expect(await screen.findByTestId("terminal-access-details")).toHaveTextContent("instance-a");
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(identity.authenticatedFetch).toHaveBeenCalledWith(
        "/v1/sessions/sess_1/elicitations/eli_1/resolve",
        expect.objectContaining({ method: "POST", body: '{"action":"accept"}' }),
      ),
    );
  });
  beforeEach(() => {
    // Default: a never-resolving fetch so the initial render is observable
    // before any test overrides the resolution.
    vi.mocked(identity.authenticatedFetch).mockReturnValue(new Promise(() => {}));
  });

  it("shows a loading state while the elicitation fetch is in flight", () => {
    // WHY: the `loading` branch renders until the GET settles.
    renderPage();
    expect(screen.getByText("Loading elicitation…")).toBeInTheDocument();
  });

  it("renders approve/reject controls plus message and preview when pending", async () => {
    // WHY: the `pending` branch shows the prompt body, policy/phase chips,
    // formatted preview, and both action buttons.
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        message: "Delete the production database?",
        phase: "pre",
        policy_name: "danger-policy",
        content_preview: "rm -rf /data",
      }),
    );
    renderPage();
    expect(await screen.findByText("Delete the production database?")).toBeInTheDocument();
    expect(screen.getByText("· danger-policy")).toBeInTheDocument();
    expect(screen.getByText("(pre)")).toBeInTheDocument();
    expect(screen.getByText(/rm -rf \/data/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Reject/ })).toBeInTheDocument();
  });

  it("renders a native permission message with its tool name in bold", async () => {
    // WHY: the hook's "… wants to call **Bash**" must not show its asterisks here
    // any more than on the chat card.
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({ status: "pending", message: "Claude wants to call **Bash**" }),
    );
    renderPage();
    const bold = await screen.findByText("Bash", { selector: "strong" });
    expect(bold.parentElement?.textContent).toBe("Claude wants to call Bash");
  });

  it.each([
    {
      button: "Approve & allow directories for this session",
      verdict: { action: "accept", content: { allow_directories: true } },
    },
    { button: "Approve", verdict: { action: "accept" } },
    { button: "Reject", verdict: { action: "decline" } },
  ])("offers directory scope while preserving the $button choice", async ({ button, verdict }) => {
    const directories = ["/worktrees/branch", "/mount/real-branch"];
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(
        jsonResponse({
          status: "pending",
          message: "Claude wants to call **Edit**",
          policy_name: "claude_native_permission",
          permission_directories: directories,
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ queued: false }));
    renderPage();

    const control = await screen.findByRole("button", { name: button });
    for (const directory of directories) {
      expect(screen.getByText(directory, { selector: "code" })).toBeInTheDocument();
    }
    fireEvent.click(control);
    const posts = vi
      .mocked(identity.authenticatedFetch)
      .mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0]![0]).toBe("/v1/sessions/sess_1/elicitations/eli_1/resolve");
    expect(JSON.parse(posts[0]![1]!.body as string)).toEqual(verdict);
    expect(
      await screen.findByText(verdict.action === "accept" ? "Approved" : "Rejected"),
    ).toBeInTheDocument();
  });

  it("shows a gated edit as a diff and submits the verdict", async () => {
    const toolInput = {
      file_path: "/repo/config.py",
      old_string: "TIMEOUT = 30\n",
      new_string: "TIMEOUT = 60\n",
    };
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(
        jsonResponse({
          status: "pending",
          message: "Claude wants to call **Edit**",
          policy_name: "claude_native_permission",
          content_preview: `Edit(${JSON.stringify(toolInput)})`,
          file_edit: { tool_name: "Edit", tool_input: toolInput },
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ queued: false }));
    const { container } = renderPage();

    const approve = await screen.findByRole("button", { name: "Approve" });
    expect(screen.getByText("+1").parentElement?.textContent).toBe("/repo/config.py+1-1");
    expect(container.textContent).toContain("+TIMEOUT = 60");
    expect(container.textContent).not.toContain('"old_string"');
    fireEvent.click(approve);
    const posts = vi
      .mocked(identity.authenticatedFetch)
      .mock.calls.filter(([, init]) => init?.method === "POST");
    expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({ action: "accept" });
    expect(await screen.findByText("Approved")).toBeInTheDocument();
  });

  it("shows the resolved state when the elicitation is no longer pending", async () => {
    // WHY: a `status: "resolved"` payload means the prompt was already
    // resolved/timed-out/cancelled — no buttons, just an informational alert.
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(jsonResponse({ status: "resolved" }));
    renderPage();
    expect(await screen.findByText("Elicitation resolved")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
  });

  it("surfaces a server error when the GET returns a non-ok status", async () => {
    // WHY: a non-ok response routes to the `error` branch with the HTTP status.
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse(null, { ok: false, status: 500 }),
    );
    renderPage();
    expect(await screen.findByText("Server error: 500")).toBeInTheDocument();
  });

  it("surfaces a load error when the GET rejects", async () => {
    // WHY: a thrown fetch (network failure) routes to the `error` branch.
    vi.mocked(identity.authenticatedFetch).mockRejectedValue(new Error("offline"));
    renderPage();
    expect(await screen.findByText(/Failed to load:/)).toBeInTheDocument();
  });
});

describe("ApprovePage submission", () => {
  beforeEach(() => {
    // First call (GET) returns a pending prompt; later calls (POST) are set
    // per-test below.
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({ status: "pending", message: "Run the migration?" }),
    );
  });

  it("approves: posts accept and shows the Approved confirmation", async () => {
    // WHY: clicking Approve POSTs `{action: "accept"}` to the resolve endpoint
    // and lands on the `submitted` (Approved) state.
    renderPage("sess_a", "eli_a");
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));

    await waitFor(() => expect(screen.getByText("Approved")).toBeInTheDocument());
    const resolveCall = vi
      .mocked(identity.authenticatedFetch)
      .mock.calls.find(([url]) => String(url).includes("/resolve"));
    expect(resolveCall).toBeDefined();
    expect(String(resolveCall![0])).toContain("/v1/sessions/sess_a/elicitations/eli_a/resolve");
    expect(JSON.parse(String(resolveCall![1]!.body))).toEqual({ action: "accept" });
  });

  it("rejects: posts decline and shows the Rejected confirmation", async () => {
    // WHY: clicking Reject POSTs `{action: "decline"}` and lands on the
    // `submitted` (Rejected) state.
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Reject/ }));

    await waitFor(() => expect(screen.getByText("Rejected")).toBeInTheDocument());
    const resolveCall = vi
      .mocked(identity.authenticatedFetch)
      .mock.calls.find(([url]) => String(url).includes("/resolve"));
    expect(JSON.parse(String(resolveCall![1]!.body))).toEqual({ action: "decline" });
  });

  it.each([
    ["Approve", "accept"],
    ["Reject", "decline"],
  ])("posts the displayed Codex command fingerprint when clicking %s", async (label, action) => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse({
        status: "pending",
        phase: "codex_command_approval",
        message: "Run the checks?",
        approval_request_fingerprint: "displayed-command",
      }),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: label }));
    const resolveCall = vi
      .mocked(identity.authenticatedFetch)
      .mock.calls.find(([url]) => String(url).includes("/resolve"));
    expect(JSON.parse(String(resolveCall?.[1]?.body))).toEqual({
      action,
      content: { request_fingerprint: "displayed-command" },
    });
  });

  it("shows a resolve error when the POST returns a non-ok status", async () => {
    // WHY: a failed resolve POST routes to the `error` branch with the status.
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }))
      .mockResolvedValueOnce(jsonResponse(null, { ok: false, status: 409 }));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    expect(await screen.findByText("Resolve failed: 409")).toBeInTheDocument();
  });

  it("shows a network error when the resolve POST throws", async () => {
    // WHY: a thrown resolve POST routes to the `error` branch (network error).
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }))
      .mockRejectedValueOnce(new Error("boom"));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Reject/ }));
    expect(await screen.findByText(/Network error:/)).toBeInTheDocument();
  });
});

it.each(["success", "http error", "network error"])(
  "observes confirmation while submission is stalled, despite stale polls, a network blip and late %s",
  async (postOutcome) => {
    vi.useFakeTimers();
    const waiting = {
      status: "pending",
      policy_name: "kiro_native_permission",
      message: "Approve pwd",
      native_delivery: { state: "unconfirmed", attempt: "retry-2", action: "accept" },
    };
    let finishPoll!: (response: Response) => void;
    let finishSubmit!: (response: Response) => void;
    let failSubmit!: (error: Error) => void;
    let reads = 0;
    const fetch = vi.mocked(identity.authenticatedFetch);
    fetch.mockImplementation(async (_url, init) => {
      if (init?.method === "POST") {
        return new Promise<Response>((resolve, reject) => {
          finishSubmit = resolve;
          failSubmit = reject;
        });
      }
      reads++;
      if (reads === 1) return jsonResponse(waiting);
      if (reads === 2)
        return new Promise<Response>((resolve) => {
          finishPoll = resolve;
        });
      if (reads === 3) throw new Error("temporary disconnect");
      if (reads === 4) return jsonResponse(waiting);
      return jsonResponse({ status: "resolved", resolution: "confirmed" });
    });
    try {
      await act(async () => {
        renderPage();
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        finishPoll(jsonResponse(waiting));
      });
      expect(
        screen.queryByRole("button", { name: "Retry sending approval" }),
      ).not.toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      await act(async () => {
        if (postOutcome === "network error") failSubmit(new Error("connection lost"));
        else finishSubmit(jsonResponse({}, { ok: postOutcome === "success", status: 500 }));
      });
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(posts).toHaveLength(1);
      expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({
        action: "accept",
        _meta: { native_delivery_attempt: "retry-2" },
      });
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);

it.each(
  ["success", "http error", "network error"].flatMap((outcome) =>
    [false, true].map((retryFirst) => ({ outcome, retryFirst })),
  ),
)(
  "adopts a newer attempt during a stalled POST ($outcome, retry first: $retryFirst)",
  async ({ outcome, retryFirst }) => {
    vi.useFakeTimers();
    let delivery = { state: "ready", attempt: "first", action: "accept" };
    const submissions: { resolve: (value: Response) => void; reject: (error: Error) => void }[] =
      [];
    const fetch = vi.mocked(identity.authenticatedFetch);
    fetch.mockImplementation(async (_url, init) => {
      if (init?.method === "POST") {
        return new Promise<Response>((resolve, reject) => {
          submissions.push({ resolve, reject });
        });
      }
      return jsonResponse({ status: "pending", message: "Approve pwd", native_delivery: delivery });
    });
    const poll = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    const retry = () =>
      fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    try {
      await act(async () => {
        renderPage();
      });
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await poll();
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      delivery = { state: "unconfirmed", attempt: "second", action: "accept" };
      await poll();
      expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeEnabled();
      if (retryFirst) retry();
      await act(async () => {
        if (outcome === "network error") submissions[0]!.reject(new Error("offline"));
        else submissions[0]!.resolve(jsonResponse({}, { ok: outcome === "success", status: 500 }));
      });
      if (!retryFirst) retry();
      await poll();
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      expect(submissions).toHaveLength(2);
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(JSON.parse(posts[1]![1]!.body as string)).toEqual({
        action: "accept",
        _meta: { native_delivery_attempt: "second" },
      });
      await act(async () => {
        submissions[1]!.reject(new Error("retry failed"));
      });
      expect(screen.getByText(/Network error:/)).toBeInTheDocument();
      await poll();
      expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeEnabled();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);

it.each([false, true])(
  "recovers an expired native request without reloading (cold: %s)",
  async (cold) => {
    vi.useFakeTimers();
    const waiting = {
      status: "pending",
      message: "Approve pwd",
      native_delivery: { state: "unconfirmed", attempt: "recovered", action: "decline" },
    };
    const expired = { status: "resolved", resolution: "unanswered" };
    const fetch = vi.mocked(identity.authenticatedFetch);
    fetch.mockResolvedValue(jsonResponse(cold ? expired : waiting));
    const poll = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    try {
      await act(async () => {
        renderPage();
      });
      fetch.mockResolvedValue(jsonResponse(expired));
      await poll();
      expect(screen.getByText("Delivery unconfirmed")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Retry sending rejection" }),
      ).not.toBeInTheDocument();
      // Cache eviction or an older replica is not confirmation either.
      fetch.mockResolvedValue(jsonResponse({ status: "resolved" }));
      await poll();
      fetch.mockRejectedValue(new Error("offline"));
      await poll();
      expect(screen.getByText("Delivery unconfirmed")).toBeInTheDocument();
      fetch.mockResolvedValue(jsonResponse(waiting));
      await poll();
      fireEvent.click(screen.getByRole("button", { name: "Retry sending rejection" }));
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(posts).toHaveLength(1);
      expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({
        action: "decline",
        _meta: { native_delivery_attempt: "recovered" },
      });
      fetch.mockResolvedValue(jsonResponse({ status: "resolved", resolution: "confirmed" }));
      await poll();
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      const reads = fetch.mock.calls.length;
      fetch.mockResolvedValue(jsonResponse(waiting));
      await poll();
      expect(fetch.mock.calls).toHaveLength(reads);
      expect(
        screen.queryByRole("button", { name: "Retry sending rejection" }),
      ).not.toBeInTheDocument();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);

describe("ApprovePage command review continuity", () => {
  it("renders folded complete full_command and expands to reveal tail", async () => {
    const fullCmd = `echo '准备启动另一个程序'\n${"a".repeat(1300)}\necho APPROVE_TAIL`;
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        message: "Run safe command",
        phase: "permission_tier",
        policy_name: "permission_tier_once",
        tool_name: "sys_os_shell",
        cwd: "/opt/work/project",
        content_preview: JSON.stringify({ command: fullCmd }).slice(0, 1024),
        full_command: fullCmd,
      }),
    );
    renderPage("sess_cmd", "eli_cmd");
    expect(await screen.findByTestId("approval-card-command-folded")).toBeVisible();
    expect(screen.queryByTestId("approval-card-command-incomplete")).toBeNull();
    fireEvent.click(screen.getByTestId("approval-card-command-toggle"));
    expect(screen.getByTestId("approval-card-command").textContent).toContain("APPROVE_TAIL");
    expect(screen.getByTestId("approval-card-cwd")).toHaveTextContent("/opt/work/project");
  });

  it("warns without expand toggle on incomplete command_incomplete response", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        message: "Run command",
        phase: "permission_tier",
        policy_name: "permission_tier_once",
        tool_name: "sys_os_shell",
        command_incomplete: true,
        content_preview: '{"command":"echo half',
      }),
    );
    renderPage("sess_inc", "eli_inc");
    expect(await screen.findByTestId("approval-card-command-incomplete")).toBeVisible();
    expect(screen.queryByTestId("approval-card-command-toggle")).toBeNull();
  });
});

describe("ApprovePage scroll body capping", () => {
  const longText = Array.from(
    { length: 20 },
    (_, i) => `step_${String(i + 1).padStart(2, "0")}=echo synthetic-${i + 1}`,
  ).join("\n");

  it("caps long fallback approval bodies at 10lh, expands and closes, and keeps Approve/Reject usable", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "policy_check",
        phase: "pre_tool_use",
        message: `Run deployment script?\n${longText}`,
        content_preview: longText,
      }),
    );
    renderPage("sess_1", "eli_long_fallback");
    const body = await screen.findByTestId("approval-card-body");
    expect(body).toHaveAttribute("data-card-body-capped", "true");
    expect(body.querySelector('[data-testid="card-body-scroller"]')).toHaveClass("max-h-[10lh]");
    expect(body.contains(screen.getByRole("button", { name: "Approve" }))).toBe(false);
    fireEvent.click(screen.getByTestId("card-body-expand"));
    const dialog = screen.getByTestId("card-body-dialog");
    expect(dialog).toBeVisible();
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByTestId("card-body-dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
  });

  it("caps long AG ACP C4 blind requests rendered through ApprovalCard", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "acp_permission",
        phase: "acp_permission",
        message: `AG ACP wants to use **ssh deploy@build-host.example.internal 'bash -s'\n${longText}`,
        approval_class: { code: "C4", key: "secrets", hard_locked_no_auto: true },
        approval_blind: true,
        approval_advice: { source: "blind", status: "blind" },
      }),
    );
    renderPage("sess_1", "eli_long_acp");
    const body = await screen.findByTestId("approval-card-body");
    expect(body).toHaveAttribute("data-card-body-capped", "true");
    expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
    expect(screen.queryByTestId("approval-card-advice")).toBeNull();
    expect(body.contains(screen.getByRole("button", { name: "Approve" }))).toBe(false);
  });

  it("leaves short fallback requests uncapped and omits body wrapper when empty", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "policy_check",
        phase: "pre_tool_use",
        message: "Approve short read?",
      }),
    );
    const view = renderPage("sess_1", "eli_short");
    const body = await screen.findByTestId("approval-card-body");
    expect(body).toHaveAttribute("data-card-body-capped", "false");
    expect(screen.queryByTestId("card-body-expand")).toBeNull();
    view.unmount();

    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "policy_check",
        phase: "pre_tool_use",
        message: "",
      }),
    );
    renderPage("sess_1", "eli_empty");
    expect(await screen.findByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.queryByTestId("approval-card-body")).toBeNull();
  });
});

describe("ApprovePage advice display and refresh", () => {
  it("renders off, unavailable, fallback explanation-only, and c4_redacted states in EN and zh-CN", async () => {
    const fetchMock = vi.mocked(identity.authenticatedFetch);
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        status: "pending",
        policy_name: "claude_native_permission",
        phase: "pre_tool_use",
        message: "Run check?",
        approval_class: { code: "C2", key: "destructive" },
        approval_advice: { source: "off", status: "off" },
      }),
    );
    const view = renderPage("sess_1", "eli_off");
    expect(await screen.findByText("Advice is off for this card.")).toBeVisible();
    view.unmount();

    ui.language = "zh-CN";
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        status: "pending",
        policy_name: "claude_native_permission",
        phase: "pre_tool_use",
        message: "Run check?",
        approval_class: { code: "C4", key: "secrets" },
        approval_advice: {
          source: "model",
          status: "unavailable",
          reason: "advisor timeout",
        },
      }),
    );
    const viewZh = renderPage("sess_1", "eli_unavail_zh");
    expect(await screen.findByTestId("approval-card-advice")).toHaveTextContent(
      "暂无建议: advisor timeout",
    );
    viewZh.unmount();

    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        status: "pending",
        policy_name: "claude_native_permission",
        phase: "pre_tool_use",
        message: "Read env template?",
        approval_class: { code: "C4", key: "secrets" },
        approval_advice: {
          source: "self",
          status: "fallback",
          explanation: "仅检查模板键名",
          c4_redacted: true,
        },
      }),
    );
    renderPage("sess_1", "eli_fb_zh");
    const box = await screen.findByTestId("approval-card-advice");
    expect(box).toHaveTextContent("仅有说明，未建议通过或拒绝");
    expect(box).toHaveTextContent("由工具调用上下文回退生成");
    expect(box).toHaveTextContent("基于脱敏内容");
    expect(box).toHaveTextContent("仅检查模板键名");
  });

  it("polls while advice is awaiting_self, stops once ready, and resolves cleanly instead of recovering", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.mocked(identity.authenticatedFetch);
    let call = 0;
    fetchMock.mockImplementation(async () => {
      call += 1;
      if (call === 1) {
        return jsonResponse({
          status: "pending",
          policy_name: "claude_native_permission",
          phase: "pre_tool_use",
          message: "Run build?",
          approval_class: { code: "C1", key: "routine" },
          approval_advice: { source: "self", status: "awaiting_self" },
        });
      }
      return jsonResponse({
        status: "pending",
        policy_name: "claude_native_permission",
        phase: "pre_tool_use",
        message: "Run build?",
        approval_class: { code: "C1", key: "routine" },
        approval_advice: {
          source: "self",
          status: "ready",
          recommendation: "approve",
          explanation: "Scoped verification build.",
        },
      });
    });
    try {
      await act(async () => {
        renderPage("sess_1", "eli_poll");
      });
      expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
        "Waiting for the session's explanation…",
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByTestId("approval-card-advice")).toHaveTextContent(
        "Scoped verification build.",
      );
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      cleanup();

      // Resolved while advice was loading must show Elicitation resolved, never Delivery unconfirmed.
      let resolveCall = 0;
      fetchMock.mockImplementation(async () => {
        resolveCall += 1;
        if (resolveCall === 1) {
          return jsonResponse({
            status: "pending",
            policy_name: "claude_native_permission",
            phase: "pre_tool_use",
            message: "Run build?",
            approval_advice: { source: "model", status: "loading" },
          });
        }
        return jsonResponse({ status: "resolved" });
      });
      await act(async () => {
        renderPage("sess_1", "eli_resolve_during_advice");
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      expect(screen.queryByText("Delivery unconfirmed")).toBeNull();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("does not poll when approval_blind is true or approval_expiry is already past", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.mocked(identity.authenticatedFetch);
    fetchMock.mockResolvedValue(
      jsonResponse({
        status: "pending",
        policy_name: "claude_native_permission",
        phase: "pre_tool_use",
        message: "Blind request",
        approval_blind: true,
        approval_advice: { source: "model", status: "loading" },
      }),
    );
    try {
      await act(async () => {
        renderPage("sess_1", "eli_blind_nopoll");
      });
      expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      cleanup();

      fetchMock.mockClear();
      fetchMock.mockResolvedValue(
        jsonResponse({
          status: "pending",
          policy_name: "claude_native_permission",
          phase: "pre_tool_use",
          message: "Expired loading request",
          approval_expiry: {
            expires_at: Math.floor(Date.now() / 1000) - 60,
            timeout_action: "deny",
          },
          approval_advice: { source: "model", status: "loading" },
        }),
      );
      await act(async () => {
        renderPage("sess_1", "eli_expired_nopoll");
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });
});
