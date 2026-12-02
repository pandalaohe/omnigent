import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  DEFAULT_SEND_VIEWING_MARKER,
  FILE_BROWSER_STORAGE_KEY,
  readFileBrowserPreferences,
  readSendViewingMarker,
  useSendViewingMarker,
  writeSendViewingMarker,
} from "./fileBrowserPreferences";

describe("fileBrowserPreferences", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("defaults sendViewingMarker to on when nothing is stored", () => {
    expect(DEFAULT_SEND_VIEWING_MARKER).toBe(true);
    expect(readSendViewingMarker()).toBe(true);
    expect(readFileBrowserPreferences()).toEqual({ sendViewingMarker: true });
  });

  it("stores false as JSON under file_browser key and removes key when reset to default", () => {
    expect(writeSendViewingMarker(false)).toBe(true);
    expect(localStorage.getItem(FILE_BROWSER_STORAGE_KEY)).toBe(
      JSON.stringify({ sendViewingMarker: false }),
    );
    expect(readSendViewingMarker()).toBe(false);

    expect(writeSendViewingMarker(true)).toBe(true);
    expect(localStorage.getItem(FILE_BROWSER_STORAGE_KEY)).toBeNull();
    expect(readSendViewingMarker()).toBe(true);
  });

  it("handles corrupt stored values safely and notifies mounted readers", () => {
    localStorage.setItem(FILE_BROWSER_STORAGE_KEY, "{not-json");
    expect(readSendViewingMarker()).toBe(true);

    localStorage.setItem(FILE_BROWSER_STORAGE_KEY, "false");
    expect(readSendViewingMarker()).toBe(false);

    localStorage.clear();
    const { result } = renderHook(() => useSendViewingMarker());
    expect(result.current).toBe(true);

    act(() => {
      writeSendViewingMarker(false);
    });
    expect(result.current).toBe(false);

    act(() => {
      writeSendViewingMarker(true);
    });
    expect(result.current).toBe(true);
  });
});
