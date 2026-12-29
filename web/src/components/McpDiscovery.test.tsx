import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import {
  discoverAdminMcpOAuth,
  saveAdminMcpService,
  testAdminMcpService,
  type AdminMcpService,
} from "@/lib/mcpRegistryAdmin";
import { McpServiceForm } from "./McpServiceForm";
import type * as Admin from "@/lib/mcpRegistryAdmin";

vi.mock("@/lib/mcpRegistryAdmin", async (importOriginal) => ({
  ...(await importOriginal<typeof Admin>()),
  discoverAdminMcpOAuth: vi.fn(),
  testAdminMcpService: vi.fn(),
  saveAdminMcpService: vi.fn(),
}));

const service: AdminMcpService = {
  id: "docs",
  title: "Docs",
  url: "https://docs.example.test/mcp",
  description: "",
  auth: "none",
  header: "Authorization",
  header_format: "bearer",
  token_env: null,
  secret_set: false,
  oauth: null,
  tools: ["read"],
  default: false,
  timeout: 60,
  allow_http: false,
  apps_enabled: false,
  source: "settings",
  overrides_file: false,
  editable: true,
  status: "available",
  status_reason: null,
};

const capabilities = {
  cipher_configured: false,
  cipher_backend: null,
  oauth_state_secret_configured: false,
  public_url_configured: true,
  max_services: 40,
};

function openForm(initial?: AdminMcpService) {
  const view = render(
    <McpServiceForm
      open
      mode={initial ? "edit" : "add"}
      initial={initial}
      capabilities={capabilities}
      onSaved={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  if (!initial) {
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: service.title } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: service.url } });
    fireEvent.click(screen.getByRole("button", { name: "None" }));
  }
  return view;
}

function discover() {
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
}

beforeEach(() => {
  vi.mocked(testAdminMcpService).mockReset();
  vi.mocked(saveAdminMcpService).mockReset().mockResolvedValue({ service, capabilities });
});

it("checks newly discovered tools past 64 and deduplicates names", async () => {
  const names = Array.from({ length: 65 }, (_, index) => `read_${index}`);
  vi.mocked(testAdminMcpService).mockResolvedValue({ tools: [...names, "read_0"] });
  openForm();
  discover();
  await screen.findByRole("checkbox", { name: "read_64" });
  expect(screen.getAllByRole("checkbox", { name: /^read_/ })).toHaveLength(65);
  expect(screen.queryAllByRole("checkbox", { name: /^read_/, checked: true })).toHaveLength(65);
});

it("retains an opt-out across partial discovery, save and reopening while adding a later name", async () => {
  vi.mocked(testAdminMcpService)
    .mockResolvedValueOnce({ tools: ["read", "write"], catalog_revision: "one" })
    .mockResolvedValueOnce({ tools: ["read", "search"] })
    .mockResolvedValueOnce({
      tools: ["read", "write", "search", "export"],
      excluded_tools: ["write"],
    });
  const form = openForm();
  discover();
  const write = await screen.findByRole("checkbox", { name: "write" });
  expect(write).toBeChecked();
  fireEvent.click(write);
  expect(write).not.toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Add service" }));
  await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledOnce());
  const [, payload] = vi.mocked(saveAdminMcpService).mock.calls[0]!;
  expect(payload).toMatchObject({
    tool_mode: "automatic",
    tools: [],
    exclude_tools: ["write"],
    catalog_revision: "one",
  });
  form.unmount();
  openForm({ ...service, ...payload, oauth: null });
  discover();
  expect(await screen.findByRole("checkbox", { name: "search" })).toBeChecked();
  discover();
  const added = await screen.findByRole("checkbox", { name: "export" });
  expect(screen.getByRole("checkbox", { name: "write" })).not.toBeChecked();
  expect(added).toBeChecked();
});

it("does not expand a legacy explicit list on retest", async () => {
  vi.mocked(testAdminMcpService).mockResolvedValue({ tools: ["read", "write"] });
  openForm(service);
  discover();
  expect(await screen.findByRole("checkbox", { name: "write" })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "read" })).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Automatic" }));
  fireEvent.click(screen.getByRole("button", { name: "Enable automatic selection" }));
  expect(screen.getByRole("checkbox", { name: "write" })).not.toBeChecked();
  vi.mocked(testAdminMcpService).mockResolvedValue({ tools: ["read", "write", "later"] });
  discover();
  expect(await screen.findByRole("checkbox", { name: "later" })).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Fixed list" }));
  expect(screen.getByRole("checkbox", { name: "later" })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "read" })).toBeChecked();
});

it("never freezes an unloaded or stale automatic list as empty", async () => {
  openForm({ ...service, tool_mode: "automatic", tools: [] });
  const fixed = screen.getByRole("button", { name: "Fixed list" });
  expect(fixed).toBeDisabled();
  vi.mocked(testAdminMcpService)
    .mockResolvedValueOnce({ tools: ["read"] })
    .mockRejectedValueOnce(new Error("Listing failed"));
  discover();
  expect(await screen.findByRole("checkbox", { name: "read" })).toBeChecked();
  expect(fixed).toBeEnabled();
  discover();
  await screen.findByText("Listing failed");
  expect(fixed).toBeDisabled();
  expect(saveAdminMcpService).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Disable all tools" }));
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledOnce());
  expect(vi.mocked(saveAdminMcpService).mock.calls[0]![1]).toMatchObject({
    disable_all: true,
    tools: [],
    tool_mode: "fixed",
  });
});

it("uses the refreshed catalog after replacing disable-all with a manual selection", async () => {
  openForm({ ...service, tool_mode: "automatic", tools: [] });
  fireEvent.click(screen.getByRole("button", { name: "Disable all tools" }));
  const manual = screen.getByLabelText("Add tool names manually");
  fireEvent.change(manual, { target: { value: "read" } });
  fireEvent.keyDown(manual, { key: "Enter" });
  vi.mocked(testAdminMcpService).mockResolvedValueOnce({
    tools: ["read"],
    catalog_revision: "restored",
  });
  discover();
  await screen.findByText(/Tools found/);
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledOnce());
  expect(vi.mocked(saveAdminMcpService).mock.calls[0]![1]).toMatchObject({
    disable_all: false,
    tools: ["read"],
    catalog_revision: "restored",
  });
});

async function optOutWithOAuth() {
  vi.mocked(testAdminMcpService).mockResolvedValue({
    tools: ["read", "write"],
    catalog_revision: "current",
  });
  render(
    <McpServiceForm
      open
      mode="edit"
      oauthConnected
      initial={{
        ...service,
        auth: "oauth",
        tool_mode: "automatic",
        tools: [],
        oauth: {
          authorize_url: "https://auth.example.test/authorize",
          token_url: "https://auth.example.test/token",
          client_id: "example",
          client_secret_env: null,
          client_secret_set: false,
          scopes: ["read", "offline_access"],
          resource: null,
          registration_url: null,
        },
      }}
      capabilities={{
        ...capabilities,
        cipher_configured: true,
        oauth_state_secret_configured: true,
      }}
      onSaved={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  discover();
  fireEvent.click(await screen.findByRole("checkbox", { name: "write" }));
}

it("keeps a pending opt-out with its original OAuth draft across authentication switches", async () => {
  await optOutWithOAuth();
  fireEvent.click(screen.getByRole("button", { name: "None" }));
  discover();
  const write = screen.getByRole("checkbox", { name: "write" });
  await waitFor(() => expect(write).toBeEnabled());
  expect(write).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "OAuth" }));
  expect(write).toBeDisabled();
  discover();
  await waitFor(() => expect(write).toBeEnabled());
  expect(write).not.toBeChecked();
  expect(saveAdminMcpService).not.toHaveBeenCalled();
});

it.each(["scopes", "registration", "destination"])(
  "guides mixed OAuth and tool edits after changing %s",
  async (edit) => {
    await optOutWithOAuth();
    let finishDiscovery: (() => void) | undefined;
    if (edit === "registration") {
      const metadata = {
        authorize_url: "https://auth.example.test/authorize",
        token_url: "https://auth.example.test/token",
        registration_url: "https://auth.example.test/register",
        scopes_supported: ["read", "offline_access"],
        supports_dynamic_registration: true,
        resource: null,
      };
      vi.mocked(discoverAdminMcpOAuth).mockResolvedValueOnce(metadata);
      fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
      await screen.findByText(/dynamic client registration is supported/i);
      expect(screen.queryByText(/everyone.*reconnect/i)).toBeNull();
      vi.mocked(discoverAdminMcpOAuth).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishDiscovery = () => resolve(metadata);
          }),
      );
      fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
      expect(finishDiscovery).toBeDefined();
    } else if (edit === "destination") {
      fireEvent.change(screen.getByLabelText("URL"), {
        target: { value: "https://other.example.test/mcp" },
      });
      expect(screen.queryByRole("checkbox", { name: "write" })).toBeNull();
    } else {
      fireEvent.change(screen.getByLabelText("Scopes"), { target: { value: "read" } });
    }
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(screen.queryByRole("button", { name: "Test connection" })).toBeNull();
    expect(screen.getByText(/save your tool choices first/i)).toBeVisible();
    expect(save).toBeDisabled();
    expect(
      screen.queryByText(/Test again to refresh|Test the connection before changing modes/),
    ).toBeNull();
    expect(saveAdminMcpService).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", {
        name: edit === "scopes" ? "Restore scopes" : "Restore connection",
      }),
    );
    expect(screen.queryByText(/save your tool choices first/i)).toBeNull();
    if (finishDiscovery) {
      await act(async () => finishDiscovery?.());
      expect(screen.queryByRole("button", { name: "Restore connection" })).toBeNull();
      expect(screen.getByRole("button", { name: "Discover OAuth" })).toBeEnabled();
    }
    expect(screen.getByLabelText("URL")).toHaveValue(service.url);
    fireEvent.click(save);
    expect(saveAdminMcpService).not.toHaveBeenCalled();
    discover();
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "write" })).toBeEnabled());
    expect(screen.getByRole("checkbox", { name: "write" })).not.toBeChecked();
    fireEvent.click(save);
    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledOnce());
    expect(vi.mocked(saveAdminMcpService).mock.calls[0]![1]).toMatchObject({
      exclude_tools: ["write"],
      oauth: { scopes: ["read", "offline_access"], registration_url: null },
    });
  },
);

it("ignores discovery for a previous destination", async () => {
  let finish!: (result: { tools: string[] }) => void;
  vi.mocked(testAdminMcpService).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  openForm();
  discover();
  fireEvent.change(screen.getByLabelText("URL"), {
    target: { value: "https://other.example.test/mcp" },
  });
  await act(async () => finish({ tools: ["previous"] }));
  expect(screen.queryByRole("checkbox", { name: "previous" })).toBeNull();
});
