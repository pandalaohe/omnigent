import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { ServerFolderSettingsDialog } from "./ServerFolderSettingsDialog";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));

vi.mock("@/hooks/useHosts", () => {
  const hostsResult = {
    data: [
      { host_id: "host-1", name: "laptop", owner: "alice", status: "online" },
      { host_id: "host-2", name: "workstation", owner: "alice", status: "online" },
    ],
  };
  return {
    useHosts: () => hostsResult,
    useOptionalHosts: () => hostsResult,
  };
});

function renderDialog(folderId = "sf_shared", onOpenChange = vi.fn()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    onOpenChange,
    ...render(
      <QueryClientProvider client={client}>
        <ServerFolderSettingsDialog folderId={folderId} open onOpenChange={onOpenChange} />
      </QueryClientProvider>,
    ),
  };
}

describe("ServerFolderSettingsDialog", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(authenticatedFetch).mockReset();
  });

  afterEach(cleanup);

  it("loads and updates alias, host permissions, and other_hosts", async () => {
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(
        Response.json({
          object: "server_folder.settings",
          id: "sf_shared",
          alias: "Shared Box",
          hosts: { "host-1": "read", "host-2": "none" },
          other_hosts: "none",
          revision: 3,
          updated_at: null,
          updated_by: null,
        }),
      )
      .mockResolvedValueOnce(
        Response.json({
          object: "server_folder.settings",
          id: "sf_shared",
          alias: "Team Box",
          hosts: { "host-1": "write", "host-2": "none" },
          other_hosts: "read",
          revision: 4,
          updated_at: 1700000000,
          updated_by: "alice",
        }),
      );

    const onOpenChange = vi.fn();
    renderDialog("sf_shared", onOpenChange);

    const aliasInput = await screen.findByLabelText("Display alias");
    expect(aliasInput).toHaveValue("Shared Box");

    fireEvent.change(aliasInput, { target: { value: "Team Box" } });
    const hostRows = screen.getAllByTestId("server-folder-host-row");
    fireEvent.click(within(hostRows[0]).getByRole("button", { name: "Read & write" }));
    fireEvent.click(
      within(screen.getByRole("group", { name: "All other hosts default" })).getByRole("button", {
        name: "Read",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const putCall = vi
      .mocked(authenticatedFetch)
      .mock.calls.find(([, init]) => init?.method === "PUT");
    expect(putCall?.[0]).toBe("/v1/server-folders/sf_shared/settings");
    expect(JSON.parse(String(putCall?.[1]?.body))).toEqual({
      alias: "Team Box",
      hosts: { "host-1": "write", "host-2": "none" },
      other_hosts: "read",
      revision: 3,
    });
  });

  it("shows revision conflict alert and reloads settings cleanly on 409", async () => {
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(
        Response.json({
          object: "server_folder.settings",
          id: "sf_shared",
          alias: "Shared Box",
          hosts: { "host-1": "read" },
          other_hosts: "none",
          revision: 1,
          updated_at: null,
          updated_by: null,
        }),
      )
      .mockResolvedValueOnce(
        Response.json(
          {
            error: {
              code: "conflict",
              message: "Settings revision mismatch for sf_shared: expected 1, current 5",
            },
          },
          { status: 409 },
        ),
      )
      .mockResolvedValueOnce(
        Response.json({
          object: "server_folder.settings",
          id: "sf_shared",
          alias: "Newer Alias",
          hosts: { "host-1": "write" },
          other_hosts: "none",
          revision: 5,
          updated_at: null,
          updated_by: null,
        }),
      );

    renderDialog("sf_shared");
    await screen.findByLabelText("Display alias");
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/current 5/);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));

    await waitFor(() => expect(screen.getByLabelText("Display alias")).toHaveValue("Newer Alias"));
  });
});
