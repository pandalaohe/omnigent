import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { ModelOverridesPanel } from "./ModelOverridesPanel";
import {
  clearModelOverrides,
  listModelOverrides,
  previewModelOverrides,
  type ModelOverrideRow,
} from "@/lib/modelOverridesApi";

vi.mock("@/lib/modelOverridesApi", () => ({
  listModelOverrides: vi.fn(),
  clearModelOverrides: vi.fn(),
  previewModelOverrides: vi.fn(),
  replaceModelOverride: vi.fn(),
}));
vi.mock("@/lib/callingDefaultCatalogQuery", () => ({
  useCallingDefaultCatalogs: () => ({ data: undefined, dataUpdatedAt: 0 }),
  refreshCallingDefaultCatalogs: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

it("allows combined review when individual overrides cannot be cleared, and displays each result", async () => {
  const projectRow = (project_id: string, name: string): ModelOverrideRow => ({
    kind: "project",
    name,
    target: { project_id },
    saved: "old-model",
    revision: "project-revision",
    clearable: false,
    replacement_ids: [],
    destinations: [
      {
        host_id: "host",
        host_name: "Host",
        harness: "codex",
        status: "stale",
        inherited: "another-old-model",
        inherited_source: "project_host",
      },
    ],
  });
  const rows = [projectRow("p1", "First"), projectRow("p2", "Second")];
  vi.mocked(listModelOverrides).mockResolvedValue(rows);
  const targets = rows.map((row) => row.target);
  const confirmation = { p1: "First old → new", p2: "Second old → new" };
  const revisions = { p1: "one", p2: "two" };
  vi.mocked(previewModelOverrides).mockResolvedValue({
    rows: rows.map((row) => ({
      ...row,
      clearable: true,
      destinations: row.destinations.map((destination) => ({
        ...destination,
        inherited: "new-model",
        inherited_source: "master",
      })),
    })),
    confirmation,
    revisions,
  });
  vi.mocked(clearModelOverrides).mockResolvedValue({
    results: [
      { project_id: "p1", status: "cleared" },
      { project_id: "p2", status: "conflict" },
    ],
  });
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ModelOverridesPanel open onOpenChange={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("checkbox", { name: /First/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: /Second/ }));
  fireEvent.click(screen.getByRole("button", { name: /Review 2 selected/ }));
  await waitFor(() => expect(previewModelOverrides).toHaveBeenCalledWith(targets));
  expect(await screen.findAllByText(/Inherits new-model/)).toHaveLength(2);
  fireEvent.click(screen.getByRole("button", { name: "Clear selected overrides" }));
  await waitFor(() =>
    expect(clearModelOverrides).toHaveBeenCalledWith(targets, revisions, confirmation),
  );
  expect(await screen.findByText("First · cleared")).toBeInTheDocument();
  expect(screen.getByText("Second · conflict")).toBeInTheDocument();
});
