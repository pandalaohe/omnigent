import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TEST_QUEUE_REFRESH_MS, useTestEnvironments } from "@/hooks/useTestEnvironments";
import { fetchTestEnvironments, type TestEnvironment } from "@/lib/testEnvironmentsApi";

vi.mock("@/lib/testEnvironmentsApi", () => ({
  fetchTestEnvironments: vi.fn(),
}));

const sample: TestEnvironment[] = [
  {
    id: "fn",
    label: "fn",
    state: "live",
    reported_at: "2026-12-18T10:45:00Z",
    running: 0,
    queued: 0,
    runs: [],
  },
];

let visibility: DocumentVisibilityState = "visible";

function setVisibility(next: DocumentVisibilityState) {
  visibility = next;
  document.dispatchEvent(new Event("visibilitychange"));
}

async function flushAsync() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  visibility = "visible";
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => visibility,
  });
  vi.mocked(fetchTestEnvironments).mockReset();
  vi.mocked(fetchTestEnvironments).mockResolvedValue(sample);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  Reflect.deleteProperty(document, "visibilityState");
});

describe("useTestEnvironments", () => {
  it("fetches once on open, four times per visible minute, and stops when hidden or unmounted", async () => {
    const { unmount } = renderHook(() => useTestEnvironments());
    await flushAsync();
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    // One open request plus four refresh ticks at 15, 30, 45 and 60 s.
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(5);

    await act(async () => {
      setVisibility("hidden");
    });
    await flushAsync();
    const whileHidden = vi.mocked(fetchTestEnvironments).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(whileHidden);

    await act(async () => {
      setVisibility("visible");
    });
    await flushAsync();
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(whileHidden + 1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(TEST_QUEUE_REFRESH_MS);
    });
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(whileHidden + 2);

    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(whileHidden + 2);
  });

  it("does not fetch while mounted hidden, then fetches once when the page becomes visible", async () => {
    setVisibility("hidden");
    const { result } = renderHook(() => useTestEnvironments());
    await flushAsync();
    expect(fetchTestEnvironments).not.toHaveBeenCalled();
    expect(result.current.isLoading).toBe(true);

    await act(async () => {
      setVisibility("visible");
    });
    await flushAsync();
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(1);
    expect(result.current.environments).toEqual(sample);
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error).toBeNull();
    expect(result.current.updatedAt).not.toBeNull();
  });

  it("reports a failed read without leaving loading on", async () => {
    vi.mocked(fetchTestEnvironments).mockRejectedValue(new Error("offline"));
    const { result } = renderHook(() => useTestEnvironments());
    await flushAsync();
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error?.message).toBe("offline");
    expect(result.current.environments).toEqual([]);
  });

  it("clears the error on the next successful visible tick", async () => {
    vi.mocked(fetchTestEnvironments).mockRejectedValueOnce(new Error("offline"));
    const { result } = renderHook(() => useTestEnvironments());
    await flushAsync();
    expect(result.current.error?.message).toBe("offline");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(TEST_QUEUE_REFRESH_MS);
    });
    await flushAsync();
    expect(result.current.environments).toEqual(sample);
    expect(result.current.error).toBeNull();
  });

  it("aborts an in-flight read on unmount", async () => {
    const pending = new Promise<TestEnvironment[]>(() => {});
    vi.mocked(fetchTestEnvironments).mockImplementation(() => pending);
    const { unmount } = renderHook(() => useTestEnvironments());
    await flushAsync();
    const options = vi.mocked(fetchTestEnvironments).mock.calls[0]?.[0];
    expect(options?.signal?.aborted).toBe(false);

    unmount();
    expect(options?.signal?.aborted).toBe(true);
  });

  it("aborts an in-flight read when hidden", async () => {
    let resolveRead!: (value: TestEnvironment[]) => void;
    const pending = new Promise<TestEnvironment[]>((resolve) => {
      resolveRead = resolve;
    });
    vi.mocked(fetchTestEnvironments).mockImplementation(() => pending);
    const { result } = renderHook(() => useTestEnvironments());
    await flushAsync();
    expect(fetchTestEnvironments).toHaveBeenCalledTimes(1);
    const options = vi.mocked(fetchTestEnvironments).mock.calls[0]?.[0];
    expect(options?.signal?.aborted).toBe(false);

    await act(async () => {
      setVisibility("hidden");
    });
    expect(options?.signal?.aborted).toBe(true);
    await act(async () => {
      resolveRead(sample);
    });
    expect(result.current.environments).toEqual([]);
  });
});
