import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { McpRegistryConnections, McpRegistryPicker } from "./McpRegistry";
import { McpServiceForm } from "./McpServiceForm";
import { registryRequest } from "@/lib/mcpRegistry";
import {
  deleteAdminMcpService,
  discoverAdminMcpOAuth,
  listAdminMcpEnvNames,
  listAdminMcpServices,
  McpAdminFieldError,
  saveAdminMcpService,
  setAdminMcpServiceDefault,
  takeoverAdminMcpService,
  testAdminMcpService,
  type AdminMcpCapabilities,
  type AdminMcpService,
} from "@/lib/mcpRegistryAdmin";
import type * as McpRegistryAdminModule from "@/lib/mcpRegistryAdmin";

vi.mock("@/lib/mcpRegistry", () => ({
  registryRequest: vi.fn(),
  authorizeRegistryService: vi.fn(),
}));

vi.mock("@/lib/mcpRegistryAdmin", async (importOriginal) => {
  const actual = await importOriginal<typeof McpRegistryAdminModule>();
  return {
    ...actual,
    listAdminMcpServices: vi.fn(),
    listAdminMcpEnvNames: vi.fn(),
    discoverAdminMcpOAuth: vi.fn(),
    testAdminMcpService: vi.fn(),
    saveAdminMcpService: vi.fn(),
    setAdminMcpServiceDefault: vi.fn(),
    takeoverAdminMcpService: vi.fn(),
    deleteAdminMcpService: vi.fn(),
  };
});

const mocks = vi.hoisted(() => ({
  isAdmin: true,
  viewer: "admin",
}));

vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => mocks.isAdmin }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => mocks.viewer }));

const CAPS_FULL: AdminMcpCapabilities = {
  cipher_configured: true,
  cipher_backend: "local",
  oauth_state_secret_configured: true,
  public_url_configured: true,
  max_services: 40,
};

const CAPS_NO_CIPHER: AdminMcpCapabilities = {
  cipher_configured: false,
  cipher_backend: null,
  oauth_state_secret_configured: false,
  public_url_configured: false,
  max_services: 40,
};

const FILE_SERVICE: AdminMcpService = {
  id: "trilium",
  title: "Trilium notes",
  description: "Search notes",
  url: "http://trilium.lan:8080/mcp",
  auth: "env",
  header: "Authorization",
  header_format: "bearer",
  token_env: "OMNIGENT_MCP_TRILIUM_TOKEN",
  secret_set: false,
  oauth: null,
  tools: ["search_notes"],
  default: true,
  timeout: 60,
  allow_http: true,
  apps_enabled: false,
  source: "file",
  overrides_file: false,
  editable: false,
  status: "available",
  status_reason: null,
};

const MANAGED_API_KEY: AdminMcpService = {
  id: "docs",
  title: "Docs search",
  description: "Team docs",
  url: "http://docs.lan:8811/mcp",
  auth: "api_key",
  header: "X-API-Key",
  header_format: "raw",
  token_env: null,
  secret_set: true,
  oauth: null,
  tools: ["search_docs"],
  default: true,
  timeout: 45,
  allow_http: true,
  apps_enabled: false,
  source: "settings",
  overrides_file: false,
  editable: true,
  status: "available",
  status_reason: null,
};

const OAUTH_ENV_SERVICE: AdminMcpService = {
  id: "linear",
  title: "Linear",
  description: "Issue tracker",
  url: "https://mcp.example.test/linear",
  auth: "oauth",
  header: "Authorization",
  header_format: "bearer",
  token_env: null,
  secret_set: false,
  oauth: {
    authorize_url: "https://auth.example.test/authorize",
    token_url: "https://auth.example.test/token",
    client_id: "linear-client",
    client_secret_env: "OMNIGENT_MCP_LINEAR_SECRET",
    client_secret_set: true,
    client_secret_stored: false,
    scopes: ["read"],
    resource: null,
    registration_url: null,
  },
  tools: ["list_issues"],
  default: false,
  timeout: 60,
  allow_http: false,
  apps_enabled: false,
  source: "settings",
  overrides_file: true,
  editable: true,
  status: "available",
  status_reason: null,
};

function renderConnections() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <McpRegistryConnections />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.isAdmin = true;
  mocks.viewer = "admin";
});

describe("MCP admin management UI", () => {
  it.each([
    ["active", "Connected · Automatic renewal supported"],
    ["non_refreshable", "cannot refresh automatically"],
    ["refresh_due", "renew access on next use"],
    ["unknown", "Renewal status unknown"],
  ])("shows account status %s and its expiry", async (oauthStatus, message) => {
    vi.mocked(listAdminMcpServices).mockResolvedValue({
      services: [OAUTH_ENV_SERVICE],
      capabilities: CAPS_FULL,
    });
    vi.mocked(registryRequest).mockResolvedValue({
      data: [
        {
          ...OAUTH_ENV_SERVICE,
          connected: true,
          connect_provider: "mcp-linear",
          oauth_status: oauthStatus,
          expires_at: 1800000000,
        },
      ],
    });
    renderConnections();
    expect(await screen.findByText(new RegExp(message))).toBeVisible();
    const timing = screen.getByText(/Current access token expires/);
    expect(timing).not.toBeVisible();
    if (oauthStatus === "non_refreshable") {
      expect(screen.getByText(/Edit the service/)).toBeVisible();
    }
    fireEvent.click(screen.getByText("Token details"));
    expect(timing).toBeVisible();
    if (oauthStatus === "active") {
      expect(screen.getByText(/short-lived/)).toBeVisible();
    }
    expect(registryRequest).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "Reconnect" })).toBeVisible();
  });

  it("shows account recovery separately from service configuration and allows disconnect", async () => {
    vi.mocked(listAdminMcpServices).mockResolvedValue({
      services: [{ ...OAUTH_ENV_SERVICE, tools: [] }],
      capabilities: CAPS_FULL,
    });
    vi.mocked(registryRequest).mockResolvedValue({
      data: [
        {
          ...OAUTH_ENV_SERVICE,
          connected: false,
          connect_provider: "mcp-linear",
          oauth_status: "reconnect",
        },
      ],
    });
    renderConnections();
    expect(await screen.findByText("Service configured")).toBeVisible();
    expect(screen.getByText("Your account needs to reconnect.")).toBeVisible();
    expect(screen.getByText("No tools selected yet.")).toBeVisible();
    expect(screen.getByRole("link", { name: "Reconnect" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeVisible();
  });

  it("guides a member without assuming the provider supports offline access", async () => {
    mocks.isAdmin = false;
    vi.mocked(registryRequest).mockResolvedValue({
      data: [{ ...OAUTH_ENV_SERVICE, connected: true, oauth_status: "non_refreshable" }],
    });
    renderConnections();
    expect(await screen.findByText(/Ask your administrator/)).toBeVisible();
    expect(screen.queryByText("Token details")).toBeNull();
    expect(screen.queryByText(/offline_access/)).toBeNull();
    expect(listAdminMcpServices).not.toHaveBeenCalled();
  });

  it("shows renewal details without inventing a missing token expiry", async () => {
    mocks.isAdmin = false;
    vi.mocked(registryRequest).mockResolvedValue({
      data: [{ ...OAUTH_ENV_SERVICE, connected: true, oauth_status: "active" }],
    });
    renderConnections();
    fireEvent.click(await screen.findByText("Token details"));
    expect(screen.getByText(/short-lived/)).toBeVisible();
    expect(screen.queryByText(/Current access token expires/)).toBeNull();
  });

  it("keeps a saved comma-bearing scope intact when appending manual scopes", async () => {
    const service = {
      ...OAUTH_ENV_SERVICE,
      oauth: { ...OAUTH_ENV_SERVICE.oauth!, scopes: ["read,write"] },
    };
    vi.mocked(saveAdminMcpService).mockResolvedValue({ service, capabilities: CAPS_FULL });
    render(
      <McpServiceForm
        open
        mode="edit"
        initial={service}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText("Scopes"), {
      target: { value: "read,write, offline_access,profile" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveAdminMcpService).mock.calls[0][1].oauth?.scopes).toEqual([
      "read,write",
      "offline_access",
      "profile",
    ]);
  });

  it("warns about discovered binding changes and lets editors restore the saved grant", async () => {
    const service = {
      ...OAUTH_ENV_SERVICE,
      oauth: { ...OAUTH_ENV_SERVICE.oauth!, scopes: ["read,write", "offline_access"] },
    };
    vi.mocked(saveAdminMcpService).mockResolvedValue({ service, capabilities: CAPS_FULL });
    vi.mocked(discoverAdminMcpOAuth).mockResolvedValue({
      ...service.oauth,
      authorize_url: "https://new.example.test/authorize",
      token_url: "https://new.example.test/token",
      resource: service.url,
      scopes_supported: ["read", "offline_access"],
      supports_dynamic_registration: false,
    });
    render(
      <McpServiceForm
        open
        mode="edit"
        initial={service}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    const scopes = screen.getByLabelText("Scopes");
    expect(screen.queryByText(/everyone.*reconnect/i)).toBeNull();
    const url = screen.getByLabelText("URL");
    fireEvent.change(url, { target: { value: "https://new.example.test/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    await waitFor(() =>
      expect(screen.getByLabelText("Token URL")).toHaveValue("https://new.example.test/token"),
    );
    fireEvent.change(url, { target: { value: service.url } });
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    const offline = await screen.findByRole("checkbox", { name: "offline_access" });
    expect(screen.getByText(/everyone.*reconnect/i)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Restore connection" }));
    expect(screen.getByLabelText("Token URL")).toHaveValue(service.oauth.token_url);
    expect(offline).toBeChecked();
    fireEvent.change(scopes, { target: { value: "offline_access,  read,write read,write" } });
    expect(screen.queryByText(/everyone.*reconnect/i)).toBeNull();
    fireEvent.click(offline);
    expect(scopes).toHaveValue("read,write");
    expect(screen.getByText(/everyone.*reconnect/i)).toBeVisible();
    vi.mocked(discoverAdminMcpOAuth).mockRejectedValueOnce(new Error("Discovery failed"));
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    expect(await screen.findByText("Discovery failed")).toBeVisible();
    expect(scopes).toHaveValue("read,write");
    expect(saveAdminMcpService).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Restore scopes" }));
    expect(scopes).toHaveValue("read,write offline_access");
    expect(screen.queryByText(/everyone.*reconnect/i)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveAdminMcpService).mock.calls[0][1].oauth).toMatchObject({
      scopes: ["read,write", "offline_access"],
      resource: service.oauth.resource,
      authorize_url: service.oauth.authorize_url,
      token_url: service.oauth.token_url,
      client_id: service.oauth.client_id,
      dynamic_registration: false,
    });
  });

  it("preserves selected scopes through discovery and submits only explicit choices", async () => {
    vi.mocked(discoverAdminMcpOAuth).mockResolvedValue({
      authorize_url: "https://auth.example.test/authorize",
      token_url: "https://auth.example.test/token",
      registration_url: "https://auth.example.test/register",
      scopes_supported: ["read", "offline_access"],
      resource: null,
      supports_dynamic_registration: true,
    });
    vi.mocked(saveAdminMcpService).mockResolvedValue({
      service: OAUTH_ENV_SERVICE,
      capabilities: CAPS_FULL,
    });
    render(
      <McpServiceForm
        open
        mode="add"
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Example" } });
    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://mcp.example.test/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: "OAuth" }));
    fireEvent.change(screen.getByLabelText("Scopes"), { target: { value: "manual" } });
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    const offline = await screen.findByRole("checkbox", { name: "offline_access" });
    expect(offline).not.toBeChecked();
    expect(offline).toHaveAttribute("data-settings-row-action", "select");
    expect(offline).toHaveAttribute("aria-describedby", "mcp-offline-hint");
    expect(offline.closest("[data-settings-region-row]")).not.toBeNull();
    expect(offline.closest("[data-settings-region]")).toHaveAttribute(
      "data-settings-region",
      "mcp-services:scopes",
    );
    expect(screen.getAllByText(/Allow background access while you’re away/i)).toHaveLength(1);
    expect(offline).toHaveAccessibleDescription(/Recommended.*background.*provider/i);
    fireEvent.click(offline);
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    await waitFor(() => expect(discoverAdminMcpOAuth).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText("Scopes")).toHaveValue("manual offline_access");
    fireEvent.click(screen.getByRole("button", { name: "Add service" }));
    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledTimes(1));
    expect(vi.mocked(saveAdminMcpService).mock.calls[0][1].oauth).toEqual(
      expect.objectContaining({ scopes: ["manual", "offline_access"], dynamic_registration: true }),
    );
    expect(vi.mocked(saveAdminMcpService).mock.calls[0][1].tools).toEqual([]);
  });

  it("discovers OAuth tools by saved ID only after the current user connects", async () => {
    let connected = false;
    const adminService = { ...OAUTH_ENV_SERVICE, tools: [] };
    vi.mocked(listAdminMcpServices).mockResolvedValue({
      services: [adminService],
      capabilities: CAPS_FULL,
    });
    vi.mocked(registryRequest).mockImplementation(async () => ({
      data: [{ ...adminService, connected, connect_provider: "mcp-linear" }],
    }));
    vi.mocked(testAdminMcpService).mockResolvedValue({ tools: ["get_issue"] });

    const signedOut = renderConnections();
    expect(await screen.findByRole("link", { name: "Connect" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(
      screen.getByText("Connect your account from the service row before testing."),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
    signedOut.unmount();

    connected = true;
    renderConnections();
    fireEvent.click(await screen.findByRole("button", { name: "Test connection" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Tools: get_issue");
    expect(testAdminMcpService).toHaveBeenCalledWith({ id: "linear" });

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Test connection" }));
    expect(await dialog.findByRole("checkbox", { name: "get_issue" })).not.toBeChecked();
    fireEvent.change(dialog.getByLabelText("URL"), {
      target: { value: "https://other.example.test/mcp" },
    });
    expect(
      dialog.getByText("Save the service and connect your account before testing."),
    ).toBeVisible();
    expect(dialog.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
  });

  it("shows Add service, transitions file row to Managed here after takeover, and shows restricted services", async () => {
    let adminRows: AdminMcpService[] = [
      FILE_SERVICE,
      MANAGED_API_KEY,
      {
        ...MANAGED_API_KEY,
        id: "restricted",
        title: "Restricted team service",
      },
    ];
    // Per-user catalog omits `restricted` (e.g. allowed_users), yet admin view still displays it.
    vi.mocked(registryRequest).mockImplementation(async () => ({
      data: adminRows
        .filter((r) => r.id !== "restricted")
        .map((r) => ({
          id: r.id,
          title: r.title,
          description: r.description,
          auth: r.auth,
          source: r.source,
          connected: true,
          status: "configured",
          tools: r.tools,
          default: r.default,
          connect_provider: null,
        })),
      next_cursor: null,
    }));
    vi.mocked(listAdminMcpServices).mockImplementation(async () => ({
      services: adminRows,
      capabilities: CAPS_FULL,
    }));
    vi.mocked(takeoverAdminMcpService).mockImplementation(async (id) => {
      const taken: AdminMcpService = {
        ...FILE_SERVICE,
        id,
        source: "settings",
        overrides_file: true,
        editable: true,
      };
      adminRows = adminRows.map((r) => (r.id === id ? taken : r));
      return { service: taken, capabilities: CAPS_FULL };
    });

    renderConnections();
    expect(await screen.findByRole("button", { name: "Add service" })).toBeVisible();
    expect(await screen.findByText("Server file")).toBeVisible();
    expect(screen.getByText("Restricted team service")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Manage here" }));
    await waitFor(() => expect(takeoverAdminMcpService).toHaveBeenCalledWith("trilium"));
    expect(await screen.findByText("“Trilium notes” is now managed in Settings.")).toBeVisible();
    expect(screen.queryByText("Server file")).toBeNull();
    expect(screen.getAllByText("Managed here")).toHaveLength(3);
  });

  it("hides admin controls for non-admin members", async () => {
    mocks.isAdmin = false;
    vi.mocked(registryRequest).mockResolvedValue({
      data: [
        {
          id: "docs",
          title: "Docs search",
          description: "Team docs",
          auth: "api_key",
          connected: true,
          status: "configured",
          tools: ["search_docs"],
          connect_provider: null,
        },
      ],
      next_cursor: null,
    });
    renderConnections();
    expect(await screen.findByText("Docs search")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Add service" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
    expect(listAdminMcpServices).not.toHaveBeenCalled();
  });

  it("surfaces remove errors inside the open confirmation dialog and removes the card on retry", async () => {
    let adminRows: AdminMcpService[] = [MANAGED_API_KEY];
    vi.mocked(registryRequest).mockImplementation(async () => ({
      data: adminRows.map((r) => ({
        id: r.id,
        title: r.title,
        description: r.description,
        auth: r.auth,
        source: r.source,
        connected: true,
        status: "configured",
        tools: r.tools,
        connect_provider: null,
      })),
      next_cursor: null,
    }));
    vi.mocked(listAdminMcpServices).mockImplementation(async () => ({
      services: adminRows,
      capabilities: CAPS_FULL,
    }));
    vi.mocked(deleteAdminMcpService)
      .mockRejectedValueOnce(new Error("Temporary store lock"))
      .mockImplementationOnce(async () => {
        adminRows = [];
        return { deleted: true, reverted_to_file: false };
      });

    renderConnections();
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Remove “Docs search”?")).toBeVisible();

    fireEvent.click(within(dialog).getByRole("button", { name: "Remove service" }));
    expect(await within(dialog).findByText("Temporary store lock")).toBeVisible();

    fireEvent.click(within(dialog).getByRole("button", { name: "Remove service" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      await screen.findByText(
        "Removed “Docs search”. Running sessions lose its tools at their next call.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("Docs search")).toBeNull();
  });

  it("treats api_key services as server-configured in McpRegistryPicker", async () => {
    vi.mocked(registryRequest).mockResolvedValueOnce({
      data: [
        {
          id: "docs",
          title: "Docs search",
          description: "Team docs",
          auth: "api_key",
          connected: true,
          status: "configured",
          tools: ["search_docs"],
          connect_provider: null,
        },
      ],
    });
    const toggle = vi.fn();
    render(<McpRegistryPicker attached={[]} onToggle={toggle} busy={false} />);
    expect(await screen.findByText("Configured by server")).toBeVisible();
    fireEvent.click(screen.getByRole("switch", { name: "Docs search" }));
    expect(toggle).toHaveBeenCalledWith("docs", true);
  });

  it("reloads the active service on 409 conflict without reopening after cancel or clobbering another draft", async () => {
    let resolveReload!: (value: {
      services: AdminMcpService[];
      capabilities: AdminMcpCapabilities;
    }) => void;
    let pendingReload!: Promise<{
      services: AdminMcpService[];
      capabilities: AdminMcpCapabilities;
    }>;
    const docsV1: AdminMcpService = { ...MANAGED_API_KEY, revision: "rev-1" };
    const docsV2: AdminMcpService = {
      ...MANAGED_API_KEY,
      revision: "rev-2",
      description: "Updated externally",
    };
    vi.mocked(registryRequest).mockResolvedValue({ data: [] });
    vi.mocked(saveAdminMcpService).mockRejectedValue(
      new McpAdminFieldError("Saved elsewhere.", { tools: "Saved elsewhere." }, 409),
    );
    const deferReload = () => {
      pendingReload = new Promise((resolve) => {
        resolveReload = resolve;
      });
      return pendingReload;
    };
    vi.mocked(listAdminMcpServices)
      .mockResolvedValueOnce({
        services: [docsV1, OAUTH_ENV_SERVICE],
        capabilities: CAPS_FULL,
      })
      .mockResolvedValueOnce({
        services: [docsV2, OAUTH_ENV_SERVICE],
        capabilities: CAPS_FULL,
      })
      .mockImplementationOnce(deferReload)
      .mockImplementationOnce(deferReload);

    renderConnections();
    const openEdit = async (title: string) => {
      const card = (await screen.findByText(title)).closest(".rounded-md") as HTMLElement;
      fireEvent.click(within(card).getByRole("button", { name: "Edit" }));
      return within(await screen.findByRole("dialog"));
    };

    // (a) Active editor refreshes on reload.
    let dialog = await openEdit("Docs search");
    fireEvent.click(dialog.getByRole("button", { name: "Save changes" }));
    fireEvent.click(await dialog.findByRole("button", { name: "Reload saved settings" }));
    await waitFor(() =>
      expect(screen.getByLabelText("Description")).toHaveValue("Updated externally"),
    );

    // (b) Canceling while reload is pending keeps the dialog closed.
    dialog = within(screen.getByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Save changes" }));
    fireEvent.click(await dialog.findByRole("button", { name: "Reload saved settings" }));
    await waitFor(() => expect(listAdminMcpServices).toHaveBeenCalledTimes(3));
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await act(async () => {
      resolveReload({
        services: [{ ...docsV2, revision: "rev-3", description: "Late reload" }, OAUTH_ENV_SERVICE],
        capabilities: CAPS_FULL,
      });
      await pendingReload;
    });
    await screen.findByText("Late reload");
    await act(async () => {});
    expect(screen.queryByRole("dialog")).toBeNull();

    // (c) Switching to another service while reload is pending preserves that service and draft.
    dialog = await openEdit("Docs search");
    fireEvent.click(dialog.getByRole("button", { name: "Save changes" }));
    fireEvent.click(await dialog.findByRole("button", { name: "Reload saved settings" }));
    await waitFor(() => expect(listAdminMcpServices).toHaveBeenCalledTimes(4));
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const otherDialog = await openEdit("Linear");
    fireEvent.change(otherDialog.getByLabelText("Description"), {
      target: { value: "My Linear draft" },
    });
    await act(async () => {
      resolveReload({
        services: [
          { ...docsV2, revision: "rev-4", description: "Late reload 2" },
          OAUTH_ENV_SERVICE,
        ],
        capabilities: CAPS_FULL,
      });
      await pendingReload;
    });
    await screen.findByText("Late reload 2");
    await act(async () => {});
    expect(screen.getByLabelText("Name")).toHaveValue("Linear");
    expect(screen.getByLabelText("Description")).toHaveValue("My Linear draft");
  });
});

describe("McpServiceForm", () => {
  it("disables API key and OAuth when no server cipher is configured", () => {
    render(
      <McpServiceForm
        open
        mode="add"
        capabilities={CAPS_NO_CIPHER}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "API key / token" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "OAuth" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "None" })).not.toBeDisabled();
    expect(screen.getByRole("button", { name: "Server env" })).not.toBeDisabled();
  });

  it("shows Saved + Replace/Clear on edit without showing the secret value", () => {
    render(
      <McpServiceForm
        open
        mode="edit"
        initial={MANAGED_API_KEY}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(screen.getByText("Saved")).toBeVisible();
    expect(screen.getByRole("button", { name: "Replace" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Clear" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Replace" }));
    expect(screen.getByPlaceholderText("Enter API key or token")).toBeVisible();
  });

  it("distinguishes env-backed OAuth client secret and clears client_secret_env on replace", async () => {
    vi.mocked(saveAdminMcpService).mockResolvedValue({
      service: {
        ...OAUTH_ENV_SERVICE,
        oauth: {
          ...OAUTH_ENV_SERVICE.oauth!,
          client_secret_env: null,
          client_secret_stored: true,
        },
      },
      capabilities: CAPS_FULL,
    });
    render(
      <McpServiceForm
        open
        mode="edit"
        initial={OAUTH_ENV_SERVICE}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(screen.getByText("Server env: OMNIGENT_MCP_LINEAR_SECRET")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Replace" }));
    fireEvent.change(screen.getByLabelText("Client secret"), {
      target: { value: "new-typed-secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledTimes(1));
    const [, payload] = vi.mocked(saveAdminMcpService).mock.calls[0];
    expect(payload.oauth?.client_secret).toBe("new-typed-secret");
    expect(payload.oauth?.client_secret_env).toBeNull();
  });

  it("filters env names with aria-activedescendant, renders Header/Format for env, preserves unticked tools on re-test, and validates timeout strictly", async () => {
    vi.mocked(listAdminMcpEnvNames).mockResolvedValue({
      names: ["OMNIGENT_MCP_DOCS_TOKEN", "OMNIGENT_MCP_TRIPO_TOKEN"],
    });
    vi.mocked(testAdminMcpService).mockResolvedValue({ tools: ["search_docs", "get_page"] });
    vi.mocked(saveAdminMcpService).mockRejectedValueOnce(
      new McpAdminFieldError(
        "Use an http:// or https:// URL.",
        { url: "Use an http:// or https:// URL." },
        422,
      ),
    );

    render(
      <McpServiceForm
        open
        mode="add"
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs Search" } });
    expect(screen.getByLabelText("ID")).toHaveValue("docs_search");

    fireEvent.click(screen.getByRole("button", { name: "Server env" }));
    // Header + Format controls render for Server env too.
    expect(screen.getByLabelText("Header")).toBeVisible();
    expect(screen.getByRole("button", { name: "Raw" })).toBeVisible();

    const combo = await screen.findByRole("combobox");
    fireEvent.focus(combo);
    fireEvent.change(combo, { target: { value: "docs" } });
    const opt = await screen.findByRole("option", { name: /OMNIGENT_MCP_DOCS_TOKEN/ });
    expect(opt).toBeVisible();
    expect(combo).toHaveAttribute("aria-activedescendant", opt.id);
    expect(screen.queryByRole("option", { name: /OMNIGENT_MCP_TRIPO_TOKEN/ })).toBeNull();
    fireEvent.click(opt);

    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://docs.example.test/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    const searchCheckbox = await screen.findByRole("checkbox", { name: "search_docs" });
    const pageCheckbox = screen.getByRole("checkbox", { name: "get_page" });
    expect(searchCheckbox).toBeChecked();
    expect(pageCheckbox).toBeChecked();

    // Untick all tools, then re-test: unticked exclusions MUST remain unticked.
    fireEvent.click(searchCheckbox);
    fireEvent.click(pageCheckbox);
    expect(searchCheckbox).not.toBeChecked();
    expect(pageCheckbox).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await waitFor(() => expect(testAdminMcpService).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("checkbox", { name: "search_docs" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "get_page" })).not.toBeChecked();

    // Non-integer timeout is rejected inline before calling save.
    fireEvent.change(screen.getByLabelText("Timeout"), { target: { value: "30.5" } });
    fireEvent.click(screen.getByRole("button", { name: "Add service" }));
    expect(
      await screen.findByText("Enter a whole number between 1 and 300 seconds."),
    ).toBeVisible();
    expect(saveAdminMcpService).not.toHaveBeenCalled();

    // Fix timeout and test server 422 field error display.
    fireEvent.change(screen.getByLabelText("Timeout"), { target: { value: "60" } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: "ftp://bad" } });
    fireEvent.click(screen.getByRole("button", { name: "Add service" }));
    expect(await screen.findByText("Use an http:// or https:// URL.")).toBeVisible();
  });

  it("discovers OAuth metadata and enables dynamic client registration", async () => {
    vi.mocked(discoverAdminMcpOAuth).mockResolvedValue({
      authorize_url: "https://auth.example.test/authorize",
      token_url: "https://auth.example.test/token",
      registration_url: "https://auth.example.test/register",
      scopes_supported: ["mcp:read", "offline_access"],
      resource: "https://mcp.example.test",
      supports_dynamic_registration: true,
    });

    render(
      <McpServiceForm
        open
        mode="add"
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://mcp.example.test/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: "OAuth" }));
    expect(
      screen.getByText("Save the service and connect your account before testing."),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));

    await waitFor(() =>
      expect(screen.getByLabelText("Authorize URL")).toHaveValue(
        "https://auth.example.test/authorize",
      ),
    );
    expect(screen.getByLabelText("Token URL")).toHaveValue("https://auth.example.test/token");
    expect(screen.getByRole("switch", { name: "Dynamic client" })).toBeChecked();
    expect(screen.getByLabelText("Scopes")).toHaveValue("");
    expect(screen.getByRole("checkbox", { name: "offline_access" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: "offline_access" }));
    expect(screen.getByLabelText("Scopes")).toHaveValue("offline_access");

    // Rediscovering an endpoint without DCR turns Dynamic client off and shows Client ID again.
    vi.mocked(discoverAdminMcpOAuth).mockResolvedValueOnce({
      authorize_url: "https://auth2.example.test/authorize",
      token_url: "https://auth2.example.test/token",
      registration_url: null,
      scopes_supported: [],
      resource: null,
      supports_dynamic_registration: false,
    });
    fireEvent.click(screen.getByRole("button", { name: "Discover OAuth" }));
    expect(await screen.findByLabelText("Client ID")).toBeVisible();
    expect(screen.getByLabelText("Scopes")).toHaveValue("offline_access");
  });

  it("discards stale test responses after secret edits and disables Test while Clear is pending", async () => {
    let resolveFirst!: (val: { tools: string[] }) => void;
    vi.mocked(testAdminMcpService).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );

    render(
      <McpServiceForm
        open
        mode="edit"
        initial={MANAGED_API_KEY}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    // Mutating the key while the first test is in flight invalidates the stale response.
    fireEvent.click(screen.getByRole("button", { name: "Replace" }));
    fireEvent.change(screen.getByPlaceholderText("Enter API key or token"), {
      target: { value: "new-secret" },
    });
    resolveFirst({ tools: ["stale_tool_should_not_appear"] });
    await Promise.resolve();
    expect(screen.queryByText("stale_tool_should_not_appear")).toBeNull();

    // Clearing the saved key disables Test connection until Save or Keep saved.
    const cancelButtons = screen.getAllByRole("button", { name: "Cancel" });
    fireEvent.click(cancelButtons[0]);
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDisabled();
  });

  it("toggles per-service default for new sessions inline on Settings-managed rows", async () => {
    vi.mocked(registryRequest).mockResolvedValue({ data: [] });
    vi.mocked(listAdminMcpServices).mockResolvedValue({
      services: [FILE_SERVICE, MANAGED_API_KEY],
      capabilities: CAPS_FULL,
    });
    vi.mocked(setAdminMcpServiceDefault).mockResolvedValueOnce({
      service: { ...MANAGED_API_KEY, default: false },
      capabilities: CAPS_FULL,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <McpRegistryConnections />
      </QueryClientProvider>,
    );

    const toggle = await screen.findByRole("switch", {
      name: "Default for new sessions",
      description: "Docs search",
    });
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() => expect(setAdminMcpServiceDefault).toHaveBeenCalledWith("docs", false));
  });

  it("shows generic HTTPS/loopback callback help line in the OAuth section", () => {
    render(
      <McpServiceForm
        open
        mode="add"
        initial={null}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "OAuth" }));
    expect(screen.getByText(/http:\/\/127\.0\.0\.1:<port>/i)).toBeVisible();
  });

  it("fills fields from pasted claude mcp add http command, masks secret in password input, and hides paste control on edit", () => {
    const { rerender } = render(
      <McpServiceForm
        open
        mode="add"
        initial={null}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    const pasteBox = screen.getByLabelText("Paste install command");
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          'claude mcp add --transport http -s user docs-mcp -H "Authorization: Bearer fake-secret-tok-1" https://docs.example.test/mcp',
      },
    });

    expect(screen.getByLabelText("Name")).toHaveValue("docs-mcp");
    expect(screen.getByLabelText("ID")).toHaveValue("docs_mcp");
    expect(screen.getByLabelText("URL")).toHaveValue("https://docs.example.test/mcp");
    expect(screen.getByRole("button", { name: "API key / token" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByLabelText("Header")).toHaveValue("Authorization");
    expect(screen.getByRole("button", { name: "Bearer" })).toHaveAttribute("aria-pressed", "true");
    const secretField = screen.getByLabelText("Key / token");
    expect(secretField).toHaveAttribute("type", "password");
    expect(secretField).toHaveValue("fake-secret-tok-1");
    expect(pasteBox).toHaveValue("");
    expect(screen.getByText(/Filled from command:.*Authorization \(secret masked\)/)).toBeVisible();
    expect(screen.queryByText(/fake-secret-tok-1/)).toBeNull();

    rerender(
      <McpServiceForm
        open
        mode="edit"
        initial={MANAGED_API_KEY}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText("Paste install command")).toBeNull();
  });

  it("fills raw header from claude mcp add-json, warns on extra headers without leaking values, and fills codex --bearer-token-env-var", async () => {
    vi.mocked(listAdminMcpEnvNames).mockResolvedValue({
      names: ["OMNIGENT_MCP_DOCS_TOKEN"],
    });
    render(
      <McpServiceForm
        open
        mode="add"
        initial={null}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    const pasteBox = screen.getByLabelText("Paste install command");
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          'claude mcp add-json multi-hdr \'{"type":"http","url":"https://multi.example.test/mcp","headers":{"X-API-Key":"fake-raw-secret","X-Tenant":"acme-secret"}}\'',
      },
    });

    expect(screen.getByLabelText("Header")).toHaveValue("X-API-Key");
    expect(screen.getByRole("button", { name: "Raw" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByLabelText("Key / token")).toHaveValue("fake-raw-secret");
    expect(screen.getByText(/not filled: X-Tenant/)).toBeVisible();
    expect(screen.queryByText(/acme-secret/)).toBeNull();

    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          "codex mcp add codex-docs --url https://codex.example.test/mcp --bearer-token-env-var OMNIGENT_MCP_DOCS_TOKEN",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("codex-docs");
    expect(screen.getByLabelText("URL")).toHaveValue("https://codex.example.test/mcp");
    expect(screen.getByRole("button", { name: "Server env" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(await screen.findByRole("combobox")).toHaveValue("OMNIGENT_MCP_DOCS_TOKEN");
  });

  it("leaves form unchanged for stdio, unknown flags, and shell variables while masking secret-looking env values", () => {
    render(
      <McpServiceForm
        open
        mode="add"
        initial={null}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Existing" } });
    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://existing.example.test/mcp" },
    });

    const pasteBox = screen.getByLabelText("Paste install command");

    // Stdio command: form stays unchanged, secret env value masked in paste box, names only in alert.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          "claude mcp add local-srv -e API_KEY=fake_stdio_secret -- npx -y @example/srv",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("Existing");
    expect(screen.getByLabelText("URL")).toHaveValue("https://existing.example.test/mcp");
    expect((pasteBox as HTMLTextAreaElement).value).not.toContain("fake_stdio_secret");
    expect((pasteBox as HTMLTextAreaElement).value).toContain(
      "API_KEY=\u2022\u2022\u2022\u2022\u2022\u2022",
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Only remote HTTP\(S\) MCP services/);
    expect(screen.getByRole("alert")).toHaveTextContent(/API_KEY/);
    expect(screen.getByRole("alert")).not.toHaveTextContent(/fake_stdio_secret/);

    // Unknown flag: form stays unchanged, shows flag name only.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          "claude mcp add -t http remote-srv --client-id secret-cid https://remote.example.test/mcp",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("Existing");
    expect(screen.getByRole("alert")).toHaveTextContent("--client-id");
    expect(screen.getByRole("alert")).not.toHaveTextContent("secret-cid");

    // Shell variable: form stays unchanged and refuses expansion.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          'claude mcp add -t http remote-srv -H "Authorization: Bearer $MY_SECRET" https://remote.example.test/mcp',
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("Existing");
    expect(screen.getByRole("alert")).toHaveTextContent(/Shell variables/);

    // Pasting a command onto another field triggers auto-fill; plain text paste does not.
    fireEvent.paste(screen.getByLabelText("URL"), {
      clipboardData: {
        getData: () => "https://plain-paste.example.test/mcp",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("Existing");
    fireEvent.paste(screen.getByLabelText("Name"), {
      clipboardData: {
        getData: () => "claude mcp add -t http pasted-on-name https://pasted.example.test/mcp",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("pasted-on-name");
    expect(screen.getByLabelText("URL")).toHaveValue("https://pasted.example.test/mcp");

    // Env-prefixed paste onto Name is intercepted so secrets are never inserted in plaintext.
    fireEvent.paste(screen.getByLabelText("Name"), {
      clipboardData: {
        getData: () =>
          "API_KEY=fake_inline_secret claude mcp add -t http next-svc https://next.example.test/mcp",
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("pasted-on-name");
    expect((pasteBox as HTMLTextAreaElement).value).not.toContain("fake_inline_secret");
    expect(screen.getByRole("alert")).toHaveTextContent(/Could not parse this mcp add command/);
  });

  it("rejects sse commands, never imports masked placeholders on retry, clears stale tested tools, and exposes localized settings ownership", async () => {
    vi.mocked(testAdminMcpService).mockResolvedValue({ tools: ["tool_a"] });
    vi.mocked(saveAdminMcpService).mockResolvedValue({
      service: {
        ...MANAGED_API_KEY,
        id: "service_b",
        title: "service-b",
        url: "https://b.example.test/mcp",
        auth: "none",
        secret_set: false,
        tools: [],
      },
      capabilities: CAPS_FULL,
    });

    render(
      <McpServiceForm
        open
        mode="add"
        initial={null}
        capabilities={CAPS_FULL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    const pasteBox = screen.getByLabelText("Paste install command") as HTMLTextAreaElement;
    const applyButton = screen.getByRole("button", { name: "Fill fields" });
    expect(pasteBox).toHaveAttribute("data-settings-control", "mcp-services:pasteCommand");
    expect(pasteBox).not.toHaveAttribute("aria-label");
    expect(applyButton).toHaveAttribute("data-settings-control", "mcp-services:applyCommand");
    expect(applyButton).not.toHaveAttribute("aria-label");

    // SSE transport is rejected without touching form state or leaving secrets unmasked.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          'claude mcp add --transport sse sse-svc -H "Authorization: Bearer fake_sse_tok" https://sse.example.test/sse',
      },
    });
    expect(screen.getByLabelText("Name")).toHaveValue("");
    expect(pasteBox.value).not.toContain("fake_sse_tok");
    expect(pasteBox.value).toContain("Bearer \u2022\u2022\u2022\u2022\u2022\u2022");
    expect(screen.getByRole("alert")).toHaveTextContent(/SSE transport/);

    // Rejected command masks unquoted -H value; retrying Fill fields must not import the mask.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () =>
          "claude mcp add -t http -x=bad-opt retry-svc -H X-API-Key:fake_unquoted_sec https://retry.example.test/mcp",
      },
    });
    expect(pasteBox.value).not.toContain("fake_unquoted_sec");
    expect(pasteBox.value).toContain("X-API-Key:\u2022\u2022\u2022\u2022\u2022\u2022");
    expect(screen.getByRole("alert")).toHaveTextContent("-x");
    expect(screen.getByRole("alert")).not.toHaveTextContent("bad-opt");

    fireEvent.change(pasteBox, {
      target: {
        value: pasteBox.value.replace(" -x=bad-opt", ""),
      },
    });
    fireEvent.click(applyButton);
    expect(screen.getByLabelText("Name")).toHaveValue("retry-svc");
    expect(screen.getByLabelText("Header")).toHaveValue("X-API-Key");
    expect(screen.getByLabelText("Key / token")).toHaveValue("");
    expect(screen.getByText(/Masked secret placeholder was not imported/)).toBeVisible();

    // Test service A -> paste service B -> A's discovered tool must not be submitted for B.
    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () => "claude mcp add -t http service-a https://a.example.test/mcp",
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("tool_a")).toBeVisible();

    fireEvent.paste(pasteBox, {
      clipboardData: {
        getData: () => "claude mcp add -t http service-b https://b.example.test/mcp",
      },
    });
    expect(screen.queryByText("tool_a")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add service" }));
    await waitFor(() => expect(saveAdminMcpService).toHaveBeenCalledTimes(1));
    expect(saveAdminMcpService).toHaveBeenCalledWith(
      "service_b",
      expect.objectContaining({
        title: "service-b",
        url: "https://b.example.test/mcp",
        tools: [],
      }),
    );
  });
});
