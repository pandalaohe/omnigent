import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchTestEnvironments } from "@/lib/testEnvironmentsApi";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

afterEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
});

describe("fetchTestEnvironments", () => {
  it("parses the snapshot view and tolerates an optional group object and extra keys", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        environments: [
          {
            id: "fn",
            label: "fn",
            state: "live",
            reported_at: "2026-12-18T10:45:00Z",
            running: 1,
            queued: 1,
            future_field: true,
            runs: [
              {
                id: "run-1",
                label: "pytest a",
                status: "running",
                rank: null,
                started_at: "2026-12-18T10:33:00Z",
                task: "T-1",
                session: null,
                link: null,
                group: { id: "gate-1", label: "Group One" },
                unread_future_key: "ok",
              },
              {
                id: "run-2",
                label: "pytest b",
                status: "queued",
                rank: 4,
                started_at: null,
                task: null,
                session: null,
                link: { label: "Details", url: "https://example.test/gate" },
                group: "not an object",
              },
            ],
          },
          { id: "bad" },
        ],
      }),
    );

    const environments = await fetchTestEnvironments({ signal: new AbortController().signal });

    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/test-environments",
      expect.objectContaining({ cache: "no-store" }),
    );
    expect(environments).toHaveLength(1);
    expect(environments[0]?.id).toBe("fn");
    expect(environments[0]?.runs).toHaveLength(2);
    expect(environments[0]?.runs[0]?.group).toEqual({ id: "gate-1", label: "Group One" });
    expect(environments[0]?.runs[1]?.group).toBeNull();
  });

  it("uses the group id as label when a future snapshot omits the display label", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        environments: [
          {
            id: "fn",
            label: "fn",
            state: "live",
            reported_at: null,
            running: 0,
            queued: 1,
            runs: [
              {
                id: "run-1",
                label: "pytest a",
                status: "queued",
                rank: 1,
                started_at: null,
                task: null,
                session: null,
                link: null,
                group: { id: "gate-1" },
              },
            ],
          },
        ],
      }),
    );

    const environments = await fetchTestEnvironments();

    expect(environments[0]?.runs[0]?.group).toEqual({ id: "gate-1", label: "gate-1" });
  });

  it("drops links that are not safe http or https URLs", async () => {
    const baseRun = {
      id: "run-1",
      label: "pytest a",
      status: "queued",
      rank: 1,
      started_at: null,
      task: null,
      session: null,
      group: null,
    };
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        environments: [
          {
            id: "fn",
            label: "fn",
            state: "live",
            reported_at: null,
            running: 0,
            queued: 2,
            runs: [
              { ...baseRun, link: { label: "Bad", url: "javascript:alert(1)" } },
              {
                ...baseRun,
                id: "run-2",
                rank: 2,
                link: { label: "Good", url: "https://ci.test/gate" },
              },
            ],
          },
        ],
      }),
    );

    const environments = await fetchTestEnvironments();

    expect(environments[0]?.runs[0]?.link).toBeNull();
    expect(environments[0]?.runs[1]?.link).toEqual({
      label: "Good",
      url: "https://ci.test/gate",
    });
  });

  it("throws on a non-success response", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response("nope", { status: 503, statusText: "Unavailable" }),
    );

    await expect(fetchTestEnvironments()).rejects.toThrow("Test environments request failed (503)");
  });
});
