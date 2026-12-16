import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { copyText } from "@/lib/clipboard";
import { WorktreeSetupNotice } from "./WorktreeSetupNotice";

const projectConfig = vi.hoisted(() => ({ worktree_setup: [] as unknown[] }));
vi.mock("@/hooks/useConversations", () => ({
  useProjectConfig: () => ({ data: projectConfig }),
}));
vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn() }));

const worktree = "/opt/work/feature";
const command = "uv sync --locked";
const pythonMarker = ".venv/pyvenv.cfg";
const webMarker = "web/node_modules";

function renderNotice(root = worktree, client = new QueryClient()) {
  return render(
    <QueryClientProvider client={client}>
      <WorktreeSetupNotice projectId="project" hostId="host" worktree={root} />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  projectConfig.worktree_setup = [];
});

it("offers only the missing command and clears the prompt after rechecking", async () => {
  projectConfig.worktree_setup = [
    { marker: pythonMarker, command },
    { marker: webMarker, command: "pnpm install" },
  ];
  let installed = false;
  const requests = vi.mocked(authenticatedFetch);
  requests.mockImplementation(async (url) => {
    const { pathname, searchParams: query } = new URL(String(url), "https://example.test");
    expect(pathname).toBe("/v1/hosts/host/worktree-markers");
    expect(query.get("worktree")).toBe(worktree);
    expect(query.getAll("marker")).toEqual([pythonMarker, webMarker]);
    expect(query.has("content")).toBe(false);
    return Response.json({ missing: installed ? [] : [pythonMarker], unconfirmed: false });
  });
  vi.mocked(copyText).mockResolvedValue();
  renderNotice();

  expect(await screen.findByText(command)).toBeInTheDocument();
  expect(screen.queryByText("pnpm install")).not.toBeInTheDocument();
  expect(copyText).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: `Copy command for ${pythonMarker}` }));
  expect(copyText).toHaveBeenCalledExactlyOnceWith(command);
  expect(requests).toHaveBeenCalledTimes(1);

  installed = true;
  fireEvent.click(screen.getByRole("button", { name: "Check again" }));
  await waitFor(() => expect(screen.queryByText(command)).not.toBeInTheDocument());
});

it("ignores malformed declarations and leaves an offline host unconfirmed", async () => {
  projectConfig.worktree_setup = [
    { marker: "../node_modules", command: "pnpm install" },
    { marker: "web/node_modules", command: "pnpm install\n" },
    { marker: webMarker, command: "pnpm install" },
  ];
  const requests = vi.mocked(authenticatedFetch);
  requests.mockResolvedValue(new Response(null, { status: 409 }));
  renderNotice("C:\\work\\feature");
  await waitFor(() => expect(requests).toHaveBeenCalledTimes(1));
  const url = new URL(String(requests.mock.calls[0]?.[0]), "https://example.test");
  expect(url.searchParams.get("worktree")).toBe("C:\\work\\feature");
  expect(url.searchParams.getAll("marker")).toEqual([webMarker]);
  expect(screen.queryByRole("region", { name: "Worktree dependencies missing" })).toBeNull();
});

it("reopening a session checks the host again before showing a cached absence", async () => {
  projectConfig.worktree_setup = [{ marker: pythonMarker, command }];
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000 } } });
  const requests = vi.mocked(authenticatedFetch);
  requests.mockResolvedValueOnce(Response.json({ missing: [pythonMarker], unconfirmed: false }));
  const first = renderNotice(worktree, client);
  expect(await screen.findByText(command)).toBeInTheDocument();
  first.unmount();

  let respond!: (response: Response) => void;
  requests.mockImplementationOnce(
    async () =>
      new Promise<Response>((resolve) => {
        respond = resolve;
      }),
  );
  renderNotice(worktree, client);
  expect(screen.queryByText(command)).toBeNull();
  await waitFor(() => expect(requests).toHaveBeenCalledTimes(2));
  respond(Response.json({ missing: [], unconfirmed: false }));
  await waitFor(() =>
    expect(client.getQueryData(["worktree-setup", "host", worktree, [pythonMarker]])).toEqual({
      missing: [],
      unconfirmed: false,
    }),
  );
  expect(screen.queryByText(command)).toBeNull();
});

it("does not query an unconfigured project", () => {
  renderNotice();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  expect(screen.queryByRole("region")).toBeNull();
});
