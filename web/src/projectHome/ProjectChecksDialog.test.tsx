// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { ProjectChecksDialog } from "./ProjectChecksDialog";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
const fetch = vi.mocked(authenticatedFetch);
const check = {
  id: "test-check",
  version: 2,
  title: "Build failed",
  status: "pending",
  source: "ci",
  revision: "a".repeat(40),
  original_session_id: "original",
  url: "https://ci.example.test/42",
  reason: null,
  due_at: null,
  target_session_id: null,
  arrangement: null,
  excerpt: "Exit 1",
};

function setup(value: object = check) {
  fetch.mockImplementation(async (url, options) =>
    options?.method
      ? new Response(null, { status: 204 })
      : String(url).includes("/schedule-preview?")
        ? Response.json({ due_at: 1797486600 })
        : Response.json({
            checks: [value],
            sessions: [{ id: "original", title: "Build", is_parent: true }],
            defaults: {},
            watches: [],
          }),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ProjectChecksDialog projectId="project" onClose={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  fetch.mockReset();
});

it("opens a pending failure without dispatching and saves a daily new session rule", async () => {
  setup();
  await screen.findByRole("link", { name: "Build failed" });
  expect(fetch).toHaveBeenCalledWith("/v1/projects/project/checks");
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Set arrangement" }));
  fireEvent.change(screen.getByLabelText("When"), { target: { value: "daily" } });
  fireEvent.change(screen.getByLabelText("Local time"), { target: { value: "08:30" } });
  await screen.findByText(/Next scheduled time/);
  fireEvent.click(screen.getByLabelText("Save as project default for CI"));
  fireEvent.click(screen.getByRole("button", { name: "Save arrangement" }));
  await waitFor(() =>
    expect(fetch).toHaveBeenCalledWith(
      "/v1/projects/project/checks/test-check/arrangement",
      expect.objectContaining({ method: "PUT" }),
    ),
  );
  const [, options] = fetch.mock.calls.find(([, request]) => request?.method === "PUT")!;
  expect(JSON.parse(String(options?.body))).toEqual({
    version: 2,
    save_default: true,
    arrangement: {
      mode: "daily",
      target: "new_session",
      local_time: "08:30",
      timezone: expect.any(String),
      parent_session_id: null,
    },
  });
  expect(screen.queryByRole("button", { name: "Wake original once" })).toBeNull();
});

it("only wakes a held cold original on the explicit one-time action", async () => {
  setup({ ...check, status: "held", reason: "cold_original" });
  const wake = await screen.findByRole("button", { name: "Wake original once" });
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(wake);
  await waitFor(() =>
    expect(fetch).toHaveBeenCalledWith(
      "/v1/projects/project/checks/test-check/wake",
      expect.objectContaining({ method: "POST", body: '{"version":2}' }),
    ),
  );
});

it("links to the receiving session and removes arrangement controls after delivery", async () => {
  setup({ ...check, status: "delivered", target_session_id: "receiving" });
  const link = await screen.findByRole("link", { name: "Open receiving session" });
  expect(link.getAttribute("href")).toEqual("/c/receiving");
  expect(screen.queryByRole("button", { name: "Set arrangement" })).toBeNull();
});
