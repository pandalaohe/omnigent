import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DropdownMenu, DropdownMenuContent } from "@/components/ui/dropdown-menu";
import { NewTerminalButton } from "./NewTerminalButton";
import { ShellMenuEntry } from "./ShellMenuEntry";

const state = vi.hoisted(() => ({
  shells: ["zsh", "bash"],
  admin: true,
  phone: false,
  local: vi.fn(),
  linked: vi.fn(),
  launch: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/components/ui/toast", () => ({ showToast: state.toast }));
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: () => ({ data: { terminals: state.shells } }),
}));
vi.mock("@/hooks/useSession", () => ({ useSession: () => ({ session: { hostId: "host-a" } }) }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => state.admin }));
vi.mock("@/hooks/useIsPhone", () => ({ useIsPhone: () => state.phone }));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [
      {
        host_id: "host-a",
        name: "Session machine",
        status: "online",
        capabilities: ["terminal_elevated_v1"],
      },
      {
        host_id: "host-b",
        name: "Other machine",
        status: "online",
        capabilities: ["host_terminal_links_v1", "terminal_elevated_v1"],
      },
      {
        host_id: "host-c",
        name: "Offline machine",
        status: "offline",
        capabilities: ["host_terminal_links_v1"],
      },
      { host_id: "host-d", name: "Old machine", status: "online", capabilities: [] },
    ],
  }),
}));
vi.mock("@/hooks/useTerminals", () => ({
  useCreateTerminal: () => ({ mutateAsync: state.local, launch: state.launch, isPending: false }),
  terminalTabKey: (t: { id: string }) => `terminal:${t.id}`,
}));
vi.mock("@/hooks/useLinkedTerminals", () => ({
  useCreateLinkedTerminal: () => ({ mutateAsync: state.linked, isPending: false }),
}));

async function openMenu() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "New shell" }), { button: 0 });
  await screen.findByRole("menuitem", { name: "Shell (zsh)" });
}
async function options() {
  await openMenu();
  fireEvent.click(screen.getByRole("menuitem", { name: "Options" }));
  await screen.findByText("Shell options");
}
beforeEach(() => {
  state.shells = ["zsh", "bash"];
  state.admin = true;
  state.phone = false;
  state.local.mockReset().mockResolvedValue({ id: "local" });
  state.linked.mockReset().mockResolvedValue({ id: "remote" });
  state.launch.mockReset();
  state.toast.mockReset();
  localStorage.clear();
});
afterEach(cleanup);

describe("unified shell entry", () => {
  it("reports a delayed default launch failure after the menu unmounts", async () => {
    let rejectLaunch!: (error: Error) => void;
    state.launch.mockImplementation((_shell, callbacks) => {
      rejectLaunch = callbacks.onError;
    });
    render(<NewTerminalButton conversationId="session" />);
    await openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Shell (zsh)" }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    act(() => rejectLaunch(new Error("The terminal host went offline")));
    expect(state.toast).toHaveBeenCalledWith(
      "Couldn't open a shell: The terminal host went offline",
      { duration: 0 },
    );
    expect(screen.queryByRole("menu")).toBeNull();
  });
  it("uses the shell selected in Options as the next default", async () => {
    const user = userEvent.setup();
    render(<NewTerminalButton conversationId="session" />);
    await options();
    const shell = screen.getByRole("combobox", { name: "Shell" });
    await user.click(shell);
    await user.selectOptions(shell, "bash");
    fireEvent.click(screen.getByRole("button", { name: "Open shell" }));
    await waitFor(() =>
      expect(state.local).toHaveBeenCalledWith(expect.objectContaining({ terminal: "bash" })),
    );
    await waitFor(() => expect(screen.queryByRole("combobox", { name: "Shell" })).toBeNull());
    fireEvent.click(await screen.findByRole("menuitem", { name: "Shell (bash)" }));
    expect(state.launch).toHaveBeenCalledWith("bash", expect.any(Object));
  });
  it("opens phone options as a dismissible sheet without creating a shell", async () => {
    state.phone = true;
    render(<NewTerminalButton conversationId="session" />);
    await openMenu();
    fireEvent.click(screen.getByRole("button", { name: "Shell options" }));
    const sheet = await screen.findByRole("dialog", { name: "Shell options" });
    expect(within(sheet).getByRole("combobox", { name: "Host" })).toHaveValue("host-a");
    fireEvent.click(within(sheet).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.local).not.toHaveBeenCalled();
    expect(state.linked).not.toHaveBeenCalled();
  });
  it("has one default Shell entry and no separate Admin entry", async () => {
    render(<NewTerminalButton conversationId="session" />);
    await openMenu();
    expect(screen.getAllByRole("menuitem")).toHaveLength(2);
    expect(screen.getByRole("menuitem", { name: "Options" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Shell (zsh)" }));
    expect(state.launch).toHaveBeenCalledWith("zsh", expect.any(Object));
  });
  it("hides the entry when no shell is offered", () => {
    state.shells = [];
    render(<NewTerminalButton conversationId="session" />);
    expect(screen.queryByRole("button", { name: "New shell" })).toBeNull();
  });
  it("defaults Options to this session host and read/write, gates offline/old hosts", async () => {
    render(<NewTerminalButton conversationId="session" />);
    await options();
    expect(screen.getByRole("combobox", { name: "Host" })).toHaveValue("host-a");
    expect(screen.getByRole("option", { name: /Offline machine/ })).toBeDisabled();
    expect(screen.getByRole("option", { name: /Old machine.*update the host/ })).toBeDisabled();
    expect(
      within(screen.getByRole("radiogroup", { name: "Initial agent access" })).getByRole("radio", {
        name: "Read & write",
      }),
    ).toHaveAttribute("aria-checked", "true");
    fireEvent.click(screen.getByRole("button", { name: "Open shell" }));
    await waitFor(() =>
      expect(state.local).toHaveBeenCalledWith({
        terminal: "zsh",
        elevated: false,
        agentTier: "read_write",
      }),
    );
  });
  it("admin defaults to Off and other-host opening preserves the selected Read tier", async () => {
    const user = userEvent.setup();
    const created = vi.fn();
    render(<NewTerminalButton conversationId="session" onCreated={created} />);
    await options();
    const host = screen.getByRole("combobox", { name: "Host" });
    await user.click(host);
    await user.selectOptions(host, "host-b");
    fireEvent.click(screen.getByRole("checkbox", { name: "Administrator" }));
    const group = within(screen.getByRole("radiogroup", { name: "Initial agent access" }));
    expect(group.getByRole("radio", { name: "Off" })).toHaveAttribute("aria-checked", "true");
    fireEvent.click(group.getByRole("radio", { name: "Read" }));
    fireEvent.click(screen.getByRole("button", { name: "Open shell" }));
    await waitFor(() =>
      expect(state.linked).toHaveBeenCalledWith({
        host_id: "host-b",
        elevated: true,
        agent_tier: "read",
      }),
    );
    expect(created).toHaveBeenCalledWith("terminal:remote");
  });
  it("shows why admin is unavailable and reports create errors", async () => {
    state.admin = false;
    state.local.mockRejectedValue(new Error("host unavailable"));
    render(<NewTerminalButton conversationId="session" />);
    await options();
    expect(screen.getByRole("checkbox", { name: "Administrator" })).toBeDisabled();
    expect(screen.getByText("Administrator access is required.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open shell" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("host unavailable");
  });

  it("hides the entry when canCreate is false", () => {
    state.shells = ["zsh"];
    render(<NewTerminalButton conversationId="session" canCreate={false} />);
    expect(screen.queryByRole("button", { name: "New shell" })).toBeNull();
  });

  it.each([{ kind: "host_offline", isOwner: true }, { kind: "local_stranded" }] as const)(
    "disables creation when session liveness is %s",
    (liveness) => {
      state.shells = ["zsh"];
      render(<NewTerminalButton conversationId="session" liveness={liveness} />);
      expect(screen.getByRole("button", { name: "New shell" })).toBeDisabled();
    },
  );

  it.each([false, true] as const)(
    "disables the Options trigger and closes open Options when disabled (phone=%s)",
    async (phone) => {
      state.phone = phone;
      const entry = (disabled: boolean) => (
        <DropdownMenu open>
          <DropdownMenuContent>
            <ShellMenuEntry conversationId="session" disabled={disabled} />
          </DropdownMenuContent>
        </DropdownMenu>
      );
      const { rerender } = render(entry(false));
      const getTrigger = () =>
        phone
          ? screen.getByRole("button", { name: "Shell options" })
          : screen.getByRole("menuitem", { name: "Options" });
      if (phone) expect(getTrigger()).toBeEnabled();
      else expect(getTrigger()).not.toHaveAttribute("aria-disabled", "true");
      fireEvent.click(getTrigger());
      await screen.findByRole("button", { name: "Open shell" });

      rerender(entry(true));
      await waitFor(() => expect(screen.queryByRole("button", { name: "Open shell" })).toBeNull());
      if (phone) expect(getTrigger()).toBeDisabled();
      else expect(getTrigger()).toHaveAttribute("aria-disabled", "true");
    },
  );

  it("closes Options and drops late linked-terminal callbacks when conversationId rotates mid-submit", async () => {
    let resolveLinked!: (terminal: { id: string }) => void;
    state.linked.mockImplementation(
      () =>
        new Promise<{ id: string }>((resolve) => {
          resolveLinked = resolve;
        }),
    );
    const user = userEvent.setup();
    const created = vi.fn();
    const { rerender } = render(
      <NewTerminalButton conversationId="conv_pred" onCreated={created} />,
    );
    await options();
    const host = screen.getByRole("combobox", { name: "Host" });
    await user.click(host);
    await user.selectOptions(host, "host-b");
    fireEvent.click(screen.getByRole("button", { name: "Open shell" }));
    await waitFor(() => expect(state.linked).toHaveBeenCalledTimes(1));

    rerender(<NewTerminalButton conversationId="conv_succ" onCreated={created} />);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Open shell" })).toBeNull());

    await act(async () => {
      resolveLinked({ id: "remote-pred" });
    });
    expect(created).not.toHaveBeenCalled();
  });
});
