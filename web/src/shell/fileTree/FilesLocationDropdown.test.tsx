import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  addFavorite,
  hostLocationAliasKey,
  readFileBrowserPreferences,
} from "@/lib/fileBrowserPreferences";
import { authenticatedFetch } from "@/lib/identity";
import { FilesLocationDropdown } from "./FilesLocationDropdown";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));

vi.mock("@/hooks/useHosts", () => {
  const hostsResult = {
    data: [
      { host_id: "host-1", name: "laptop", owner: "alice", status: "online" },
      { host_id: "host-2", name: "buildbox", owner: "alice", status: "online" },
    ],
  };
  return {
    useHosts: () => hostsResult,
    useOptionalHosts: () => hostsResult,
  };
});

describe("FilesLocationDropdown", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(authenticatedFetch).mockReset();
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        object: "list",
        data: [
          {
            id: "sf_shared",
            object: "server_folder",
            alias: "Shared Data",
            abilities: { read: true, write: false, delete: false, manage: true },
            host_access: "read",
            other_hosts: "none",
            revision: 1,
          },
          {
            id: "sf_locked",
            object: "server_folder",
            alias: "Admin Archive",
            abilities: { read: false, write: false, delete: false, manage: false },
            host_access: "none",
            other_hosts: "none",
            revision: 1,
          },
        ],
      }),
    );
  });

  afterEach(cleanup);

  function renderDropdown(
    overrides: Partial<React.ComponentProps<typeof FilesLocationDropdown>> = {},
  ) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onSelectLocation = vi.fn();
    return {
      onSelectLocation,
      ...render(
        <QueryClientProvider client={client}>
          <FilesLocationDropdown
            currentHostId="host-1"
            workspaceRoot="/opt/work/project"
            browsed={null}
            canBrowseOutside
            onSelectLocation={onSelectLocation}
            {...overrides}
          />
        </QueryClientProvider>,
      ),
    };
  }

  it("renders current session, per-host favorites (other host disabled), and server folders", async () => {
    addFavorite("host-1", "/opt/work/project/docs", "Docs");
    addFavorite("host-2", "/data/other-project");

    const { onSelectLocation } = renderDropdown();
    fireEvent.click(screen.getByTestId("browse-location-menu-trigger"));

    const menu = await screen.findByTestId("files-location-dropdown-content");
    expect(within(menu).getByText("Current session")).toBeInTheDocument();

    // Current host favorite is clickable.
    const host1Group = within(menu).getByTestId("favorites-host-host-1");
    expect(host1Group).toHaveTextContent("Docs");
    fireEvent.click(within(host1Group).getByRole("button", { name: /\/opt\/work\/project\/docs/ }));
    expect(onSelectLocation).toHaveBeenCalledWith("/opt/work/project/docs");

    // Re-open and verify other-host favorite is disabled.
    fireEvent.click(screen.getByTestId("browse-location-menu-trigger"));
    const reopened = await screen.findByTestId("files-location-dropdown-content");
    const host2Group = within(reopened).getByTestId("favorites-host-host-2");
    const otherBtn = within(host2Group).getByRole("button", { name: /\/data\/other-project/ });
    expect(otherBtn).toBeDisabled();

    // Server shared folders show access levels and disable unreadable folders.
    const lockedRow = await within(reopened).findByTestId("server-folder-row-sf_locked");
    expect(within(lockedRow).getByRole("button")).toBeDisabled();

    const sharedRow = within(reopened).getByTestId("server-folder-row-sf_shared");
    fireEvent.click(within(sharedRow).getByRole("button", { name: /Read-only/ }));
    expect(onSelectLocation).toHaveBeenCalledWith("server:sf_shared");
  });

  it("stars and saves a custom alias for the current session root", async () => {
    renderDropdown();
    fireEvent.click(screen.getByTestId("browse-location-menu-trigger"));
    const menu = await screen.findByTestId("files-location-dropdown-content");

    fireEvent.click(within(menu).getAllByRole("button", { name: "Add to favorites" })[0]);
    expect(readFileBrowserPreferences().favorites).toHaveLength(1);

    fireEvent.click(within(menu).getAllByRole("button", { name: "Edit alias" })[0]);
    const input = within(menu).getByPlaceholderText("Custom alias (optional)");
    fireEvent.change(input, { target: { value: "Main App" } });
    fireEvent.click(within(menu).getByRole("button", { name: "Save" }));

    expect(
      readFileBrowserPreferences().aliases[hostLocationAliasKey("host-1", "/opt/work/project")],
    ).toBe("Main App");
    expect(screen.getByTestId("browse-location-menu-trigger")).toHaveTextContent("Main App");
  });

  it("falls back to other_hosts access when currentHostId is null and hides empty Current session when workspaceRoot is null", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      Response.json({
        object: "list",
        data: [
          {
            id: "sf_shared",
            object: "server_folder",
            alias: "Shared Data",
            abilities: { read: true, write: false, delete: false, manage: false },
            host_access: null,
            other_hosts: "read",
            revision: 1,
          },
        ],
      }),
    );

    renderDropdown({ currentHostId: null, workspaceRoot: null });
    fireEvent.click(screen.getByTestId("browse-location-menu-trigger"));

    const menu = await screen.findByTestId("files-location-dropdown-content");
    expect(within(menu).queryByText("Current session")).toBeNull();
    const sharedRow = await within(menu).findByTestId("server-folder-row-sf_shared");
    expect(within(sharedRow).getByText("Read-only")).toBeInTheDocument();
  });
});
