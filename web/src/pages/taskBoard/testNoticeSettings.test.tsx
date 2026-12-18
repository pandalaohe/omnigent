import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { TestNoticeSettings } from "./TestNoticeSettings";

const mocks = vi.hoisted(() => ({ fetch: vi.fn() }));

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
}));

function environmentsResponse() {
  return Response.json({
    environments: [
      {
        id: "fn",
        label: "Test server",
        state: "live",
        reported_at: "2026-03-01T12:00:00+00:00",
        running: 1,
        queued: 0,
        runs: [],
      },
      {
        id: "hds",
        label: "Windows host",
        state: "stale",
        reported_at: null,
        running: 0,
        queued: 0,
        runs: [],
      },
    ],
  });
}

beforeEach(() => {
  mocks.fetch.mockReset();
});
afterEach(cleanup);

it("lists snapshot environments and saved keys, and saves a changed policy", async () => {
  const saved = { v: 1, environments: { hds: "all", remote: "off" } };
  mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/v1/test-environments") return environmentsResponse();
    if (url === "/v1/me/test-notices" && init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      saved.environments = body.environments;
      return Response.json(body);
    }
    if (url === "/v1/me/test-notices") return Response.json(saved);
    throw new Error(`unexpected ${url}`);
  });

  render(<TestNoticeSettings />);
  expect(screen.getByRole("heading", { name: "Test run notices" })).toBeTruthy();
  expect(
    screen.getByText(/Only environments that report finished test runs can notify/),
  ).toBeTruthy();
  const fn = (await screen.findByLabelText(
    "Notification policy for Test server",
  )) as HTMLSelectElement;
  const hds = screen.getByLabelText("Notification policy for Windows host") as HTMLSelectElement;
  const remote = screen.getByLabelText("Notification policy for remote") as HTMLSelectElement;
  expect(fn.value).toBe("failures");
  expect(hds.value).toBe("all");
  expect(remote.value).toBe("off");
  expect([...fn.options].map((option) => option.textContent)).toEqual([
    "Only on failure",
    "Every finished run",
    "Never",
  ]);

  fireEvent.change(fn, { target: { value: "all" } });
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Saved"));
  const put = mocks.fetch.mock.calls.find(
    ([, init]) => (init as RequestInit | undefined)?.method === "PUT",
  );
  expect(put).toBeTruthy();
  expect(JSON.parse(String((put![1] as RequestInit).body))).toEqual({
    v: 1,
    environments: { hds: "all", remote: "off", fn: "all" },
  });

  fireEvent.change(hds, { target: { value: "failures" } });
  await waitFor(() =>
    expect(
      JSON.parse(
        String(
          (
            mocks.fetch.mock.calls
              .filter(([, init]) => (init as RequestInit)?.method === "PUT")
              .at(-1)![1] as RequestInit
          ).body,
        ),
      ),
    ).toEqual({ v: 1, environments: { remote: "off", fn: "all" } }),
  );
});

it("keeps the previous value and shows a save error when the server rejects", async () => {
  mocks.fetch.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/v1/test-environments") return environmentsResponse();
    if (url === "/v1/me/test-notices" && init?.method === "PUT") {
      return Response.json({ detail: "nope" }, { status: 500 });
    }
    if (url === "/v1/me/test-notices") return Response.json({ v: 1, environments: {} });
    throw new Error(`unexpected ${url}`);
  });

  render(<TestNoticeSettings />);
  const fn = (await screen.findByLabelText(
    "Notification policy for Test server",
  )) as HTMLSelectElement;
  fireEvent.change(fn, { target: { value: "off" } });
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toBe("Could not save test notice settings."),
  );
  expect(fn.value).toBe("failures");
});

it("shows a load error and disables selectors when the policy cannot be read", async () => {
  mocks.fetch.mockImplementation(async (url: string) => {
    if (url === "/v1/test-environments") return environmentsResponse();
    if (url === "/v1/me/test-notices") {
      return Response.json({ detail: "failed" }, { status: 500 });
    }
    throw new Error(`unexpected ${url}`);
  });

  render(<TestNoticeSettings />);
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toBe("Could not load test notice settings."),
  );
  const fn = screen.getByLabelText("Notification policy for Test server") as HTMLSelectElement;
  expect(fn.disabled).toBe(true);
});
