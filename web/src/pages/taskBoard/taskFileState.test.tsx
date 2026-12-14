import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TaskSourceDetails } from "./TaskSourceDetails";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  authenticatedFetch: fetchMock,
}));

const host = "workstation.example.test";
const hostId = "5f0c2a1e9b7d4c3a8e6f1d2b3c4a5e6f";
const path = "/opt/work/omnigent/fork/example/notes/plan.md";

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function renderFile(openSessions = new Map<string, string>()) {
  return render(
    <MemoryRouter>
      <TaskSourceDetails
        hosts={[{ host_id: hostId, name: host }]}
        openSessions={openSessions}
        display={{
          version: 1,
          rows: [{ id: "path-0", label: "Plan", value: path, file: { host } }],
        }}
      />
    </MemoryRouter>,
  );
}

const requested = () => fetchMock.mock.calls.map(([url]) => new URL(String(url), "http://x"));

beforeEach(() => fetchMock.mockReset());
afterEach(() => cleanup());

it("checks nothing until the file is opened, then opens a present file in the linked session", async () => {
  fetchMock.mockResolvedValueOnce(
    json(200, { object: "host.file_state", state: "present", path, type: "file", bytes: 9 }),
  );
  renderFile(new Map([[host, "linked"]]));

  expect(fetchMock).not.toHaveBeenCalled();
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open" }));

  const link = await screen.findByRole("link", { name: "Open file in panel" });
  expect(link).toHaveAttribute("href", `/c/linked?${new URLSearchParams({ file: path })}`);
  expect(screen.getByText("File is there")).toBeTruthy();
  const [url] = requested();
  expect(url.pathname).toBe(`/v1/hosts/${hostId}/file-state`);
  expect(url.searchParams.get("path")).toBe(path);
  expect(url.searchParams.has("content")).toBe(false);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("shows a removed file's removing commit and its last Git version read-only", async () => {
  const removed = {
    object: "host.file_state",
    state: "removed",
    path,
    version: { commit: "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0", bytes: 9 },
    removed_by: {
      commit: "f0e1d2c3b4a5f6e7d8c9b0a1f2e3d4c5b6a7f8e9",
      subject: "clean up",
      time: 1,
    },
  };
  fetchMock
    .mockResolvedValueOnce(json(200, removed))
    .mockResolvedValueOnce(json(200, { ...removed, encoding: "utf-8", content: "# plan v2\n" }));
  renderFile(new Map([[host, "linked"]]));

  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  expect(await screen.findByText("Removed")).toBeTruthy();
  expect(screen.getByText("Removed in f0e1d2c: clean up")).toBeTruthy();
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "View last version in Git a1b2c3d" }));

  const dialog = await screen.findByRole("dialog");
  expect(await within(dialog).findByText("# plan v2")).toBeTruthy();
  expect(within(dialog).getByRole("note").textContent).toBe(
    "Removed from the working copy. Showing the version in Git a1b2c3d. Removed in f0e1d2c: clean up",
  );
  expect(requested()[1].searchParams.get("content")).toBe("true");
});

it("says where a file went when Git has no record, and when the host cannot answer", async () => {
  fetchMock
    .mockResolvedValueOnce(json(200, { state: "gone", path, reason: "no_history" }))
    .mockResolvedValueOnce(json(409, { error: { code: "conflict", message: "host offline" } }))
    .mockResolvedValueOnce(
      json(409, { detail: "host_update_required: this host's omnigent cannot check files yet" }),
    );
  renderFile();
  const open = screen.getByRole("button", { name: "Open" });

  fireEvent.click(open);
  expect(await screen.findByText("Not in Git either; no record of where it went.")).toBeTruthy();
  expect(screen.getByText("Removed")).toBeTruthy();
  fireEvent.click(open);
  expect(
    await screen.findByText("The host is offline, so the file can't be checked."),
  ).toBeTruthy();
  fireEvent.click(open);
  expect(await screen.findByText("Update Omnigent on this host to check files.")).toBeTruthy();
});

it("views a present file without a linked session in the same read-only dialog", async () => {
  fetchMock
    .mockResolvedValueOnce(json(200, { state: "present", path, type: "file", bytes: 6 }))
    .mockResolvedValueOnce(
      json(200, {
        state: "present",
        path,
        type: "file",
        bytes: 6,
        encoding: "utf-8",
        content: "notes\n",
      }),
    );
  renderFile();

  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  fireEvent.click(await screen.findByRole("button", { name: "View" }));

  const dialog = await screen.findByRole("dialog");
  expect(await within(dialog).findByText("notes")).toBeTruthy();
  expect(within(dialog).queryByRole("note")).toBeNull();
});

it("offers no check for a file whose host is unknown", () => {
  render(
    <MemoryRouter>
      <TaskSourceDetails
        display={{ version: 1, rows: [{ id: "p", label: "Plan", value: path }] }}
      />
    </MemoryRouter>,
  );
  expect(screen.queryByRole("button", { name: "Open" })).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("never links a folder or other non-file into the panel", async () => {
  fetchMock.mockResolvedValueOnce(
    json(200, { state: "present", path, type: "directory", bytes: null }),
  );
  renderFile(new Map([[host, "linked"]]));

  fireEvent.click(screen.getByRole("button", { name: "Open" }));

  expect(await screen.findByText("This path is not a file.")).toBeTruthy();
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  expect(screen.queryByRole("button", { name: "View" })).toBeNull();
});
