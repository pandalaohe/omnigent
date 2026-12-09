import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as api from "@/lib/modelConnectionsApi";
import { ModelProvidersSection } from "./ModelProvidersSection";

vi.mock("@/lib/modelConnectionsApi", async (original) => ({
  ...(await original<typeof api>()),
  listModelConnections: vi.fn(),
  getModelCatalog: vi.fn(),
  refreshModelCatalog: vi.fn(),
  saveModelConnection: vi.fn(),
  deleteModelConnection: vi.fn(),
  fetchConnectionModels: vi.fn(),
}));
const row: api.ModelConnection = {
  name: "new",
  display_name: "Example provider",
  kind: "key",
  base_url: "https://provider.example/v1",
  wire_api: "chat",
  key_set: true,
  key_source: "stored",
  editable: true,
  models: [
    {
      key: "speech",
      display_name: "Speech",
      model_id: "speech-v1",
      status: "listed",
      used_by: { users: 2, slots: [{ feature: "Voice input", slot: "Speech to text", users: 2 }] },
    },
    { key: "free", display_name: "Unused", model_id: "chat-v1", status: "gone" },
  ],
  catalog: { fetched_at: "2026-11-01T00:00:00Z", ids: ["speech-v1", "chat-v2"], complete: true },
  used_by: 2,
};
afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listModelConnections).mockResolvedValue({ connections: [row], can_manage: true });
  vi.mocked(api.getModelCatalog).mockResolvedValue(row.catalog!);
  vi.mocked(api.refreshModelCatalog).mockResolvedValue(row);
  vi.mocked(api.saveModelConnection).mockResolvedValue(row);
});
async function page(path = "/settings/model-providers/new") {
  render(
    <MemoryRouter initialEntries={[path]}>
      <ModelProvidersSection />
    </MemoryRouter>,
  );
  await screen.findByRole("heading", {
    name: path.includes("?create")
      ? "New model provider"
      : path.endsWith("/new")
        ? "Example provider"
        : "Model providers",
  });
}

it("opens a provider named new, renders fixed columns and compact accessible status/usage", async () => {
  await page();
  expect(screen.getByRole("table")).toHaveClass("table-fixed");
  expect(screen.getByLabelText("Provider id")).toHaveAttribute("readonly");
  expect(screen.getByRole("img", { name: "Listed by the provider" })).toBeVisible();
  expect(screen.getByRole("img", { name: "No longer listed by the provider" })).toBeVisible();
  expect(screen.getByRole("button", { name: /In use: Speech to text, 2 users/ })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Remove provider" })).toBeDisabled();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Used by 2 users" }));
  expect(screen.getByText("Voice input · Speech to text: 2 users")).toBeVisible();
  await user.keyboard("{Escape}");
  expect(screen.queryByText("Voice input · Speech to text: 2 users")).toBeNull();
});

it("labels Permission reviewer primary and fallback slots distinctly in Used by", async () => {
  const reviewerRow: api.ModelConnection = {
    ...row,
    models: [
      {
        key: "primary",
        display_name: "ark-seed-2.0-mini-nothink",
        model_id: "ark-seed-2.0-mini-nothink",
        status: "listed",
        used_by: {
          users: 2,
          slots: [
            { feature: "Voice input", slot: "Cleanup", users: 1 },
            { feature: "Permission reviewer", slot: "Model", users: 1 },
            { feature: "Permission reviewer", slot: "Fallback", users: 1 },
          ],
        },
      },
    ],
  };
  vi.mocked(api.listModelConnections).mockResolvedValue({
    connections: [reviewerRow],
    can_manage: true,
  });
  await page();
  expect(
    screen.getByRole("button", {
      name: /In use: Cleanup, 1 users; Auto reviewer · Model, 1 users; Auto reviewer · Fallback, 1 users/,
    }),
  ).toBeDisabled();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Used by 2 users" }));
  expect(screen.getByText("Voice input · Cleanup: 1 users")).toBeVisible();
  expect(screen.getByText("Auto reviewer · Model: 1 users")).toBeVisible();
  expect(screen.getByText("Auto reviewer · Fallback: 1 users")).toBeVisible();
});

it("clears filters, focuses the added model and removes an empty new row on blur", async () => {
  await page();
  fireEvent.change(screen.getByLabelText("Filter models"), { target: { value: "missing" } });
  fireEvent.click(screen.getByRole("radio", { name: "Needs attention" }));
  fireEvent.click(screen.getByRole("button", { name: "Add model" }));
  expect(screen.getByLabelText("Filter models")).toHaveValue("");
  const inputs = screen
    .getAllByRole("combobox")
    .filter((input) => input.getAttribute("aria-label")?.startsWith("Requested model"));
  const added = inputs.at(-1)!;
  expect(added).toHaveFocus();
  expect(added).toHaveAttribute("aria-expanded", "true");
  fireEvent.blur(added, { relatedTarget: screen.getByRole("button", { name: "Save" }) });
  expect(screen.getAllByRole("row")).toHaveLength(3);
});

it("counts unsaved rows toward the 50-row cap", async () => {
  vi.mocked(api.listModelConnections).mockResolvedValue({
    can_manage: true,
    connections: [
      {
        ...row,
        models: Array.from({ length: 49 }, (_, i) => ({
          key: `row-${i}`,
          display_name: `Model ${i}`,
          model_id: `id-${i}`,
          status: "unchecked",
        })),
      },
    ],
  });
  await page();
  fireEvent.click(screen.getByRole("button", { name: "Add model" }));
  expect(screen.getByRole("button", { name: "Limit of 50 models reached" })).toBeDisabled();
}, 15000);

it("preserves draft rows across refresh, then discards them", async () => {
  vi.mocked(api.refreshModelCatalog).mockResolvedValue({
    ...row,
    used_by: 0,
    models: row.models.map((model) => ({ ...model, used_by: undefined })),
  });
  await page();
  fireEvent.change(screen.getByLabelText("Display name free"), { target: { value: "Draft name" } });
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "Refresh model catalogue" })),
  );
  expect(screen.getByLabelText("Display name free")).toHaveValue("Draft name");
  expect(screen.getByRole("button", { name: "Remove provider" })).toBeEnabled();
  expect(screen.getAllByRole("button", { name: "Remove model" })).toHaveLength(2);
  expect(screen.queryByRole("button", { name: "Used by 2 users" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Discard" }));
  expect(screen.getByLabelText("Display name free")).toHaveValue("Unused");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  expect(screen.getAllByRole("button", { name: "Remove model" })).toHaveLength(2);
});

it("refreshes new usage by stable key while preserving requested-id edits and row removals", async () => {
  const unused = {
    ...row,
    used_by: 0,
    models: row.models.map((model) => ({ ...model, used_by: undefined })),
  };
  vi.mocked(api.listModelConnections).mockResolvedValue({
    connections: [unused],
    can_manage: true,
  });
  await page();
  const user = userEvent.setup();
  const requested = screen.getByRole("combobox", { name: "Requested model speech" });
  await user.clear(requested);
  await user.type(requested, "draft-id{Enter}");
  fireEvent.click(
    within(screen.getByLabelText("Display name free").closest("tr")!).getByRole("button", {
      name: "Remove model",
    }),
  );
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "Refresh model catalogue" })),
  );
  expect(requested).toHaveValue("draft-id");
  expect(screen.queryByLabelText("Display name free")).toBeNull();
  expect(screen.getByRole("button", { name: "Used by 2 users" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Remove provider" })).toBeDisabled();
  fireEvent.click(screen.getByRole("radio", { name: "In use" }));
  expect(screen.getByLabelText("Display name speech")).toBeVisible();
});

it("restores the saved key source when discarding an edit", async () => {
  await page();
  await userEvent.click(screen.getByRole("combobox", { name: "Key source" }));
  await userEvent.click(screen.getByRole("option", { name: "Environment variable" }));
  fireEvent.change(screen.getByLabelText("Environment variable name"), {
    target: { value: "EXAMPLE_PROVIDER_KEY" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Discard" }));
  expect(screen.getByLabelText("API key")).toBeVisible();
});

it("saves stable keys and restores a concurrently referenced removed row with a lock reason", async () => {
  vi.mocked(api.saveModelConnection).mockRejectedValue(
    new api.ModelConnectionError(409, {
      kind: "in_use",
      rows: { free: { users: 1, slots: [{ feature: "Voice input", slot: "Cleanup", users: 1 }] } },
    }),
  );
  await page();
  fireEvent.click(screen.getByRole("button", { name: "Remove model" }));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  expect(api.saveModelConnection).toHaveBeenCalledWith(
    "new",
    expect.objectContaining({ models: { speech: "speech-v1" } }),
    false,
  );
  expect(screen.getByLabelText("Display name free")).toHaveValue("Unused");
  expect(screen.getByRole("button", { name: /In use: Cleanup, 1 users/ })).toBeDisabled();
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "Refresh model catalogue" })),
  );
  expect(screen.queryByRole("button", { name: /In use: Cleanup/ })).toBeNull();
  expect(
    within(screen.getByLabelText("Display name free").closest("tr")!).getByRole("button", {
      name: "Remove model",
    }),
  ).toBeEnabled();
});

it("requires confirmation before deleting an unused provider and stored key", async () => {
  vi.mocked(api.listModelConnections).mockResolvedValue({
    can_manage: true,
    connections: [{ ...row, used_by: 0 }],
  });
  await page();
  fireEvent.click(screen.getByRole("button", { name: "Remove provider" }));
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).getByText(/stored key will be deleted/)).toBeVisible();
  expect(api.deleteModelConnection).not.toHaveBeenCalled();
  await act(async () =>
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove provider" })),
  );
  expect(api.deleteModelConnection).toHaveBeenCalledWith("new");
});

it("generates an editable creation id, suggests another id on collision, and uses create mode", async () => {
  vi.mocked(api.saveModelConnection).mockRejectedValue(
    new api.ModelConnectionError(409, { kind: "exists" }),
  );
  await page("/settings/model-providers?create");
  fireEvent.change(screen.getByLabelText("Provider display name"), {
    target: { value: "Example gateway" },
  });
  expect(screen.getByLabelText("Provider id")).toHaveValue("example-gateway");
  fireEvent.change(screen.getByLabelText("Provider id"), { target: { value: "custom-id" } });
  fireEvent.change(screen.getByLabelText("Provider display name"), {
    target: { value: "Renamed" },
  });
  expect(screen.getByLabelText("Provider id")).toHaveValue("custom-id");
  fireEvent.change(screen.getByLabelText("Endpoint"), {
    target: { value: "https://provider.example/v1" },
  });
  fireEvent.change(screen.getByLabelText("API key"), { target: { value: "fake-key" } });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  expect(api.saveModelConnection).toHaveBeenCalledWith(
    "custom-id",
    expect.objectContaining({ display_name: "Renamed" }),
    true,
  );
  expect(screen.getByLabelText("Provider id")).toHaveValue("custom-id-2");
});

const threeProviders: api.ModelConnection[] = [
  {
    ...row,
    name: "alpha",
    display_name: "Alpha Gateway",
    base_url: "https://alpha.example.test/v1",
  },
  {
    ...row,
    name: "beta",
    display_name: "Beta Router",
    base_url: "https://beta.example.test/v1",
    used_by: 0,
    models: [{ key: "chat", display_name: "Chat", model_id: "chat-v2", status: "listed" }],
  },
  {
    ...row,
    name: "gamma",
    display_name: "Gamma Local",
    kind: "local",
    base_url: "http://127.0.0.1:11434/v1",
    used_by: 0,
    models: [],
  },
];

function RouterProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <output data-testid="route-probe">
        {location.pathname}
        {location.search}
      </output>
      <button type="button" onClick={() => navigate(-1)}>
        History back
      </button>
      <button type="button" onClick={() => navigate(1)}>
        History forward
      </button>
    </div>
  );
}

async function renderSplit(path: string) {
  vi.mocked(api.listModelConnections).mockResolvedValue({
    connections: threeProviders,
    can_manage: true,
  });
  render(
    <MemoryRouter initialEntries={[path]}>
      <RouterProbe />
      <ModelProvidersSection />
    </MemoryRouter>,
  );
  await screen.findByRole("heading", { name: "Model providers" });
}

it("renders L6 split for direct provider route, guards dirty switches with discard confirm, and keeps Escape focus return", async () => {
  await renderSplit("/settings/model-providers/beta");
  const listPane = screen.getByRole("region", { name: "Model providers list" });
  const detailPane = screen.getByRole("region", { name: "Model provider details" });
  expect(within(listPane).getByRole("button", { name: /Beta Router/ })).toHaveAttribute(
    "aria-current",
    "true",
  );
  expect(within(listPane).getByRole("button", { name: /Gamma Local/ })).not.toHaveAttribute(
    "aria-current",
  );
  expect(within(detailPane).getByRole("heading", { name: "Beta Router" })).toBeVisible();
  expect(detailPane.querySelector('[data-slot="settings-form-grid"]')).not.toBeNull();
  const modelsRegion = within(detailPane).getByRole("region", { name: "Provider models" });
  expect(modelsRegion).toHaveAttribute("tabindex", "0");

  const user = userEvent.setup();
  const displayNameInput = screen.getByLabelText("Provider display name");
  await user.clear(displayNameInput);
  await user.type(displayNameInput, "Beta Edited");

  // Clicking the already-selected provider is a no-op.
  await user.click(within(listPane).getByRole("button", { name: /Beta Router/ }));
  expect(screen.queryByRole("dialog")).toBeNull();

  // Picking another provider while dirty opens the discard confirmation; Escape cancels and returns focus.
  const gammaRow = within(listPane).getByRole("button", { name: /Gamma Local/ });
  await user.click(gammaRow);
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).getByText("Discard unsaved changes?")).toBeVisible();
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/beta");
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(gammaRow).toHaveFocus();
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Beta Edited");

  // Keep editing preserves draft; Discard changes switches to Gamma.
  await user.click(gammaRow);
  await user.click(screen.getByRole("button", { name: "Keep editing" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Beta Edited");

  await user.click(gammaRow);
  await user.click(screen.getByRole("button", { name: "Discard changes" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");
  expect(within(detailPane).getByRole("heading", { name: "Gamma Local" })).toBeVisible();
  expect(within(listPane).getByRole("button", { name: /Gamma Local/ })).toHaveAttribute(
    "aria-current",
    "true",
  );
});

it("renders ?create inline in the right pane without a dialog and guards dirty create drafts", async () => {
  await renderSplit("/settings/model-providers/alpha");
  const user = userEvent.setup();
  const listPane = screen.getByRole("region", { name: "Model providers list" });
  const detailPane = screen.getByRole("region", { name: "Model provider details" });

  await user.click(within(listPane).getByRole("button", { name: "Add provider" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers?create");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(within(detailPane).getByRole("heading", { name: "New model provider" })).toBeVisible();

  // Pristine create form switches directly without a discard prompt.
  await user.click(within(listPane).getByRole("button", { name: /Beta Router/ }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/beta");

  // Dirty create form asks before switching; footer Discard cancels creation directly and restores focus.
  const addButton = within(listPane).getByRole("button", { name: "Add provider" });
  await user.click(addButton);
  await user.type(screen.getByLabelText("Provider display name"), "Draft Provider");
  await user.click(within(listPane).getByRole("button", { name: /Alpha Gateway/ }));
  expect(screen.getByRole("dialog")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Keep editing" }));
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Draft Provider");

  await user.click(within(detailPane).getByRole("button", { name: "Discard" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers");
  expect(addButton).toHaveFocus();
});

it("keeps history navigation and returns focus to the originating row on Back and browser Back", async () => {
  await renderSplit("/settings/model-providers");
  const user = userEvent.setup();
  const listPane = screen.getByRole("region", { name: "Model providers list" });
  const detailPane = screen.getByRole("region", { name: "Model provider details" });
  expect(
    within(detailPane).getByText(
      "Select a provider from the list to view or edit its settings, or add a new provider.",
    ),
  ).toBeVisible();

  const betaRow = within(listPane).getByRole("button", { name: /Beta Router/ });
  const gammaRow = within(listPane).getByRole("button", { name: /Gamma Local/ });
  await user.click(betaRow);
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/beta");

  await user.click(gammaRow);
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");

  // Browser Back / Forward follow routes.
  await user.click(screen.getByRole("button", { name: "History back" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/beta");
  expect(within(detailPane).getByRole("heading", { name: "Beta Router" })).toBeVisible();

  await user.click(screen.getByRole("button", { name: "History forward" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");

  // Browser Back twice returns to list and focuses the row last active before leaving detail.
  await user.click(screen.getByRole("button", { name: "History back" }));
  await user.click(screen.getByRole("button", { name: "History back" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers");
  expect(betaRow).toHaveFocus();

  // On-screen Back returns focus to originating row, including after confirming dirty discard.
  await user.click(gammaRow);
  await user.type(screen.getByLabelText("Provider display name"), " Edited");
  await user.click(within(detailPane).getByRole("button", { name: "Back to model providers" }));
  expect(screen.getByRole("dialog")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Discard changes" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers");
  expect(gammaRow).toHaveFocus();
});

it("keeps active provider route and draft intact when an earlier save or remove resolves after switching", async () => {
  let resolveSave!: (value: api.ModelConnection) => void;
  vi.mocked(api.saveModelConnection).mockImplementation(
    () =>
      new Promise<api.ModelConnection>((resolve) => {
        resolveSave = resolve;
      }),
  );
  await renderSplit("/settings/model-providers/beta");
  const user = userEvent.setup();
  const listPane = screen.getByRole("region", { name: "Model providers list" });
  const detailPane = screen.getByRole("region", { name: "Model provider details" });

  await user.clear(screen.getByLabelText("Provider display name"));
  await user.type(screen.getByLabelText("Provider display name"), "Beta Saved");
  fireEvent.click(within(detailPane).getByRole("button", { name: "Save" }));

  // Switch to Gamma while Beta's save is still in flight, then edit Gamma.
  await user.click(within(listPane).getByRole("button", { name: /Gamma Local/ }));
  await user.click(screen.getByRole("button", { name: "Discard changes" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");
  await user.clear(screen.getByLabelText("Provider display name"));
  await user.type(screen.getByLabelText("Provider display name"), "Gamma Draft");

  // Beta's save resolves: list updates, but Gamma stays active and dirty.
  await act(async () => {
    resolveSave({ ...threeProviders[1], display_name: "Beta Saved" });
  });
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Gamma Draft");
  expect(within(listPane).getByRole("button", { name: /Beta Saved/ })).toBeVisible();
  await user.click(within(listPane).getByRole("button", { name: /Alpha Gateway/ }));
  expect(screen.getByRole("dialog")).toBeVisible();
});

it("keeps a new ?create draft intact when an earlier ?create save resolves after re-entering ?create", async () => {
  let resolveSave!: (value: api.ModelConnection) => void;
  vi.mocked(api.saveModelConnection).mockImplementation(
    () =>
      new Promise<api.ModelConnection>((resolve) => {
        resolveSave = resolve;
      }),
  );
  await renderSplit("/settings/model-providers?create");
  const listPane = screen.getByRole("region", { name: "Model providers list" });
  const detailPane = screen.getByRole("region", { name: "Model provider details" });

  fireEvent.change(screen.getByLabelText("Provider display name"), {
    target: { value: "First New" },
  });
  fireEvent.change(screen.getByLabelText("Endpoint"), {
    target: { value: "https://first.example.test/v1" },
  });
  fireEvent.change(screen.getByLabelText("API key"), { target: { value: "fake-key-1" } });
  fireEvent.click(within(detailPane).getByRole("button", { name: "Save" }));

  // Switch away while the first ?create save is in flight, then re-open ?create and start a fresh draft.
  fireEvent.click(within(listPane).getByRole("button", { name: /Alpha Gateway/ }));
  fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
  fireEvent.click(within(listPane).getByRole("button", { name: "Add provider" }));
  fireEvent.change(screen.getByLabelText("Provider display name"), {
    target: { value: "Second Draft" },
  });

  // First ?create save resolves: adds First New to list, but Second Draft stays active and dirty.
  await act(async () => {
    resolveSave({
      ...threeProviders[1],
      name: "first-new",
      display_name: "First New",
      base_url: "https://first.example.test/v1",
    });
  });
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers?create");
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Second Draft");
  expect(within(listPane).getByRole("button", { name: /First New/ })).toBeVisible();
  fireEvent.click(within(listPane).getByRole("button", { name: /Beta Router/ }));
  expect(screen.getByRole("dialog")).toBeVisible();
});

it("keeps active provider route and draft intact when an earlier deferred delete resolves after switching", async () => {
  let resolveDelete!: () => void;
  vi.mocked(api.deleteModelConnection).mockImplementation(
    () =>
      new Promise<void>((resolve) => {
        resolveDelete = resolve;
      }),
  );
  vi.mocked(api.listModelConnections)
    .mockResolvedValueOnce({ connections: threeProviders, can_manage: true })
    .mockResolvedValue({
      connections: threeProviders.filter((item) => item.name !== "beta"),
      can_manage: true,
    });
  render(
    <MemoryRouter initialEntries={["/settings/model-providers/beta"]}>
      <RouterProbe />
      <ModelProvidersSection />
    </MemoryRouter>,
  );
  await screen.findByRole("heading", { name: "Model providers" });
  const user = userEvent.setup();
  const listPane = screen.getByRole("region", { name: "Model providers list" });

  await user.click(screen.getByRole("button", { name: "Remove provider" }));
  const removeDialog = screen.getByRole("dialog");
  fireEvent.click(within(removeDialog).getByRole("button", { name: "Remove provider" }));

  // Close dialog / switch to Gamma while Beta's delete is pending, then edit Gamma.
  await user.keyboard("{Escape}");
  await user.click(within(listPane).getByRole("button", { name: /Gamma Local/ }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");
  await user.clear(screen.getByLabelText("Provider display name"));
  await user.type(screen.getByLabelText("Provider display name"), "Gamma Edited");

  await act(async () => {
    resolveDelete();
  });
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/gamma");
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Gamma Edited");
  expect(within(listPane).queryByRole("button", { name: /Beta Router/ })).toBeNull();
  await user.click(within(listPane).getByRole("button", { name: /Alpha Gateway/ }));
  expect(screen.getByRole("dialog")).toBeVisible();
});

it("uses distinct keys for ?create and a provider whose id is create", async () => {
  const createNamedProvider: api.ModelConnection = {
    ...threeProviders[1],
    name: "create",
    display_name: "Existing Create Provider",
  };
  vi.mocked(api.listModelConnections).mockResolvedValue({
    connections: [createNamedProvider, threeProviders[0]],
    can_manage: true,
  });
  render(
    <MemoryRouter initialEntries={["/settings/model-providers?create"]}>
      <RouterProbe />
      <ModelProvidersSection />
    </MemoryRouter>,
  );
  await screen.findByRole("heading", { name: "New model provider" });
  const user = userEvent.setup();
  const listPane = screen.getByRole("region", { name: "Model providers list" });

  await user.type(screen.getByLabelText("Provider display name"), "Temp Draft");
  expect(screen.getByLabelText("Provider id")).toHaveValue("temp-draft");

  await user.click(within(listPane).getByRole("button", { name: /Existing Create Provider/ }));
  await user.click(screen.getByRole("button", { name: "Discard changes" }));
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/create");
  expect(screen.getByLabelText("Provider display name")).toHaveValue("Existing Create Provider");
  expect(screen.getByLabelText("Provider id")).toHaveValue("create");
  expect(screen.getByLabelText("Provider id")).toHaveAttribute("readonly");
});

it("returns focus to the Find provider combobox when cancelling discard after keyboard selection", async () => {
  const manyProviders: api.ModelConnection[] = Array.from({ length: 6 }, (_, index) => ({
    ...threeProviders[1],
    name: `prov-${index}`,
    display_name: `Provider ${index}`,
    base_url: `https://prov-${index}.example.test/v1`,
  }));
  vi.mocked(api.listModelConnections).mockResolvedValue({
    connections: manyProviders,
    can_manage: true,
  });
  render(
    <MemoryRouter initialEntries={["/settings/model-providers/prov-0"]}>
      <RouterProbe />
      <ModelProvidersSection />
    </MemoryRouter>,
  );
  await screen.findByRole("heading", { name: "Provider 0" });
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Provider display name"), " Edited");

  const finder = screen.getByRole("combobox", { name: "Find provider" });
  await user.click(finder);
  await user.type(finder, "Provider 4");
  await user.keyboard("{Enter}");
  expect(screen.getByRole("dialog")).toBeVisible();

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(finder).toHaveFocus();
  expect(screen.getByTestId("route-probe")).toHaveTextContent("/settings/model-providers/prov-0");
});
