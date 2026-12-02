import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TerminalAgentAccess } from "./TerminalAgentAccess";
import { AGENT_TERMINAL_IDS, terminalsQueryKey, type TerminalInfo } from "@/hooks/useTerminals";
import { linkedTerminalInfo } from "@/hooks/useLinkedTerminals";
import { authenticatedFetch } from "@/lib/identity";
import type * as Identity from "@/lib/identity";

const state = vi.hoisted(() => ({ owner: true }));
vi.mock("@/hooks/useSessionTerminalAccess", () => ({
  useSessionTerminalAccess: () => ({
    canManageAgentAccess: state.owner,
    host: { host_id: "host-a", name: "Host A" },
    session: { title: "Maintenance", agentName: "Agent A" },
  }),
}));
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: vi.fn(),
}));
const root: TerminalInfo = {
  id: "terminal_shell_key",
  name: "shell",
  session: "key",
  running: true,
  elevated: true,
  agentAccess: false,
  instanceId: "instance-a",
};
const resource = (instanceId: string, granted: boolean) => ({
  id: root.id,
  metadata: {
    terminal_name: "shell",
    session_key: "key",
    running: true,
    elevated: true,
    agent_access: granted,
    instance_id: instanceId,
  },
});
function mount(terminal = root) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(terminalsQueryKey("session-a"), [terminal]);
  const view = render(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess conversationId="session-a" terminal={terminal} />
    </QueryClientProvider>,
  );
  return {
    ...view,
    client,
    dispose: () => {
      view.unmount();
      client.clear();
    },
  };
}
beforeEach(() => {
  state.owner = true;
  vi.mocked(authenticatedFetch).mockReset();
});
afterEach(cleanup);
it.each([...AGENT_TERMINAL_IDS])("keeps the harness terminal %s free of access controls", (id) => {
  const view = mount({ ...root, id, elevated: false, agentTier: "read_write" });
  expect(view.container).toBeEmptyDOMElement();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.dispose();
});
// A user shell may declare an agent terminal's name with a colliding key
// (``claude`` + ``main``), so the id alone does not prove the pane is the
// agent's. The runner's origin does, and the user's shell keeps its control.
const collidingShell: TerminalInfo = { ...root, id: "terminal_claude_main", origin: "user" };

it.each(["user", "agent"] as const)(
  "keeps the control on a colliding id whose origin is %s",
  (origin) => {
    const view = mount({ ...collidingShell, origin, elevated: false, agentTier: "read_write" });
    expect(screen.getByRole("radiogroup", { name: "Agent access" })).toBeInTheDocument();
    view.dispose();
  },
);
it.each(["user", "agent"] as const)(
  "keeps the root switch on a colliding elevated id whose origin is %s",
  (origin) => {
    const view = mount({ ...collidingShell, origin });
    expect(screen.getByRole("switch")).toBeInTheDocument();
    view.dispose();
  },
);
it("hides the control by origin when the id is the agent's own", () => {
  const view = mount({
    ...collidingShell,
    origin: "harness",
    elevated: false,
    agentTier: "read_write",
  });
  expect(view.container).toBeEmptyDOMElement();
  view.dispose();
});
it("falls back to the id rule when the resource carries no origin", () => {
  const view = mount({ ...collidingShell, origin: undefined });
  expect(view.container).toBeEmptyDOMElement();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.dispose();
});

it("keeps a linked host shell's tier control and host badge", async () => {
  const terminal = linkedTerminalInfo({
    terminal_id: "a".repeat(32),
    host_id: "host-a",
    host_name: "Host A",
    elevated: false,
    instance_id: "instance-a",
    agent_tier: "read_write",
  });
  vi.mocked(authenticatedFetch).mockResolvedValue(
    Response.json({
      terminal_id: "a".repeat(32),
      host_id: "host-a",
      host_name: "Host A",
      elevated: false,
      instance_id: "instance-a",
      agent_tier: "read",
    }),
  );
  const view = mount(terminal);
  expect(screen.getByRole("radiogroup", { name: "Agent access" })).toBeInTheDocument();
  expect(screen.getByText("Host A")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("radio", { name: "Read" }));
  await waitFor(() =>
    expect(authenticatedFetch).toHaveBeenCalledWith(
      `/v1/sessions/session-a/host-terminals/host-a/${"a".repeat(32)}`,
      expect.objectContaining({
        method: "PATCH",
        body: '{"agent_tier":"read","instance_id":"instance-a"}',
      }),
    ),
  );
  view.dispose();
});

it("lets an owner lower an ordinary shell to Read without a confirmation", async () => {
  const terminal: TerminalInfo = { ...root, elevated: false, agentTier: "read_write" };
  vi.mocked(authenticatedFetch).mockResolvedValue(
    Response.json({
      ...resource("instance-a", false),
      metadata: { ...resource("instance-a", false).metadata, elevated: false, agent_tier: "read" },
    }),
  );
  const view = mount(terminal);
  expect(screen.queryByRole("switch")).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: "Read" }));
  await waitFor(() =>
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session-a/resources/terminals/terminal_shell_key",
      expect.objectContaining({
        method: "PATCH",
        body: '{"agent_tier":"read","instance_id":"instance-a"}',
      }),
    ),
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  view.dispose();
});

it("shows administrator command access inline at Read & write", () => {
  const view = mount({ ...root, agentTier: "read_write" });
  expect(
    screen.getByText("The agent can run administrator commands in this terminal."),
  ).toBeInTheDocument();
  expect(screen.queryByRole("dialog")).toBeNull();
  view.dispose();
});

it("starts off and sends the exact instance only after explicit confirmation", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(Response.json(resource("instance-a", true)));
  const view = mount();
  expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "false");
  fireEvent.click(screen.getByRole("switch"));
  expect(authenticatedFetch).not.toHaveBeenCalled();
  expect(screen.getByRole("dialog")).toHaveTextContent(/Agent A.*Maintenance.*Host A/);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(authenticatedFetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("switch"));
  fireEvent.click(screen.getByRole("button", { name: "Allow agent access" }));
  await waitFor(() =>
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session-a/resources/terminals/terminal_shell_key",
      expect.objectContaining({
        method: "PATCH",
        body: '{"agent_access":true,"instance_id":"instance-a"}',
      }),
    ),
  );
  await waitFor(() =>
    expect(
      view.client.getQueryData<TerminalInfo[]>(terminalsQueryKey("session-a"))?.[0].agentAccess,
    ).toBe(true),
  );
  view.dispose();
});
it("revokes access without granting or reopening a confirmation", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(Response.json(resource("instance-a", false)));
  const view = mount({ ...root, agentAccess: true });
  fireEvent.click(screen.getByRole("switch"));
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalled());
  expect(vi.mocked(authenticatedFetch).mock.calls[0][1]?.body).toBe(
    '{"agent_access":false,"instance_id":"instance-a"}',
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  view.dispose();
});
it("disables a non-owner's switch", () => {
  state.owner = false;
  const view = mount();
  expect(screen.getByRole("switch")).toBeDisabled();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.dispose();
});
it("reports browser proof rejection and keeps access off", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(
    Response.json(
      { error: { message: "Sign in to the owner's browser", code: "forbidden" } },
      { status: 403 },
    ),
  );
  const view = mount();
  fireEvent.click(screen.getByRole("switch"));
  fireEvent.click(screen.getByRole("button", { name: "Allow agent access" }));
  await waitFor(() => expect(screen.getAllByRole("alert")[0]).toHaveTextContent("Sign in"));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "false");
  view.dispose();
});
it("does not grant a replacement instance from an old response", async () => {
  let finish: (response: Response) => void = () => {};
  vi.mocked(authenticatedFetch).mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const view = mount();
  fireEvent.click(screen.getByRole("switch"));
  fireEvent.click(screen.getByRole("button", { name: "Allow agent access" }));
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalled());
  view.client.setQueryData(terminalsQueryKey("session-a"), [{ ...root, instanceId: "instance-b" }]);
  finish(Response.json(resource("instance-a", true)));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(
    view.client.getQueryData<TerminalInfo[]>(terminalsQueryKey("session-a"))?.[0],
  ).toMatchObject({ instanceId: "instance-b", agentAccess: false });
  view.dispose();
});
it("merges leading shell chrome and a compact one-chip access menu on a single 48px phone bar", async () => {
  const terminal: TerminalInfo = { ...root, elevated: false, agentTier: "read_write" };
  vi.mocked(authenticatedFetch).mockResolvedValue(
    Response.json({
      ...resource("instance-a", false),
      metadata: { ...resource("instance-a", false).metadata, elevated: false, agent_tier: "off" },
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(terminalsQueryKey("session-a"), [terminal]);
  const portalTarget = document.createElement("div");
  document.body.append(portalTarget);
  const view = render(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={terminal}
        compact
        leading={<button type="button">Back to chat</button>}
        portalTarget={portalTarget}
      />
    </QueryClientProvider>,
  );
  const header = screen.getByTestId("phone-shell-header");
  expect(portalTarget).toContainElement(header);
  expect(header).toContainElement(screen.getByRole("button", { name: "Back to chat" }));
  const trigger = screen.getByTestId("phone-agent-access-trigger");
  expect(header).toContainElement(trigger);
  expect(trigger).toHaveAttribute("aria-label", "Agent access: Read & write");
  expect(trigger).toHaveTextContent("R/W");
  expect(trigger.className).toContain("after:-inset-y-[9px]");
  expect(screen.queryByRole("radiogroup", { name: "Agent access" })).toBeNull();

  // Opening the chip menu shows all three options with uncontested 44px touch targets and dispatches PATCH.
  fireEvent.pointerDown(trigger, { button: 0 });
  const offItem = await screen.findByRole("menuitem", { name: "Off" });
  expect(offItem.className).toContain("min-h-11");
  expect(offItem.className).not.toContain("mobile-touch-target");
  expect(screen.getByRole("menuitem", { name: "Read" })).toBeInTheDocument();
  expect(screen.getByRole("menuitem", { name: "Read & write" })).toBeInTheDocument();
  fireEvent.click(offItem);
  await waitFor(() =>
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session-a/resources/terminals/terminal_shell_key",
      expect.objectContaining({
        method: "PATCH",
        body: '{"agent_tier":"off","instance_id":"instance-a"}',
      }),
    ),
  );
  view.unmount();

  // Standalone fallback (no portalTarget) keeps the 48px (h-12) bar and keeps rare notices outside it.
  const elevatedWrite: TerminalInfo = { ...root, elevated: true, agentTier: "read_write" };
  const noticeView = render(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={elevatedWrite}
        compact
        leading={<button type="button">Back to chat</button>}
      />
    </QueryClientProvider>,
  );
  const elevatedHeader = screen.getByTestId("phone-shell-header");
  expect(elevatedHeader.className).toContain("h-12");
  const warning = screen.getByText("The agent can run administrator commands in this terminal.");
  expect(warning).toBeVisible();
  expect(elevatedHeader).not.toContainElement(warning);
  noticeView.unmount();

  // Non-owner disables the compact chip trigger and renders the owner-only notice below the bar.
  state.owner = false;
  const nonOwnerView = render(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={terminal}
        compact
        leading={<button type="button">Back to chat</button>}
        portalTarget={portalTarget}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("phone-agent-access-trigger")).toBeDisabled();
  const ownerNotice = screen.getByText("Only the host owner can change agent access.");
  expect(ownerNotice).toBeVisible();
  expect(portalTarget).not.toContainElement(ownerNotice);
  nonOwnerView.unmount();
  portalTarget.remove();
  client.clear();
});

it("renders the desktop Paste button beside Agent access with disabled, pasted, and error states", () => {
  const terminal: TerminalInfo = { ...root, elevated: false, agentTier: "read_write" };
  const onPaste = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(terminalsQueryKey("session-a"), [terminal]);

  const view = render(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={terminal}
        pasteControl={{ canPaste: true, onPaste, outcome: null }}
      />
    </QueryClientProvider>,
  );
  const pasteBtn = screen.getByTestId("terminal-paste-button");
  expect(pasteBtn).toBeEnabled();
  expect(pasteBtn).toHaveAttribute("aria-label", "Paste into terminal");
  expect(screen.getByTestId("terminal-paste-label")).toHaveTextContent("Paste");
  fireEvent.click(pasteBtn);
  expect(onPaste).toHaveBeenCalledTimes(1);

  view.rerender(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={terminal}
        pasteControl={{ canPaste: true, onPaste, outcome: { status: "pasted" } }}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("terminal-paste-label")).toHaveTextContent("Pasted");
  expect(screen.getByRole("status")).toHaveTextContent("Pasted");

  view.rerender(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={terminal}
        pasteControl={{
          canPaste: false,
          disabledReason: "Read-only terminal",
          onPaste,
          outcome: { status: "error", message: "Clipboard is empty" },
        }}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("terminal-paste-button")).toBeDisabled();
  expect(screen.getByTestId("terminal-paste-button")).toHaveAttribute(
    "title",
    "Read-only terminal",
  );
  expect(screen.getByRole("alert")).toHaveTextContent("Clipboard is empty");
  fireEvent.click(screen.getByTestId("terminal-paste-button"));
  expect(onPaste).toHaveBeenCalledTimes(1);

  // Root desktop terminal also carries the Paste button and paste errors.
  view.rerender(
    <QueryClientProvider client={client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={root}
        pasteControl={{
          canPaste: true,
          onPaste,
          outcome: { status: "error", message: "Not connected" },
        }}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("terminal-paste-button")).toBeEnabled();
  expect(screen.getByRole("alert")).toHaveTextContent("Not connected");

  view.unmount();
  client.clear();
});

it("closes a stale confirmation when its displayed instance changes", () => {
  const view = mount();
  fireEvent.click(screen.getByRole("switch"));
  view.rerender(
    <QueryClientProvider client={view.client}>
      <TerminalAgentAccess
        conversationId="session-a"
        terminal={{ ...root, instanceId: "instance-b" }}
      />
    </QueryClientProvider>,
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.dispose();
});
