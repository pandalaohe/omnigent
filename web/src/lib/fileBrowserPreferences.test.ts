import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  FILE_BROWSER_STORAGE_KEY,
  readViewingMarkerMode,
  useViewingMarkerMode,
  writeViewingMarkerMode,
} from "./fileBrowserPreferences";

describe("fileBrowserPreferences", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it.each([
    [null, "unchecked"],
    ["true", "unchecked"],
    ['{"sendViewingMarker":true}', "unchecked"],
    ["false", "hidden"],
    ['{"sendViewingMarker":false}', "hidden"],
    ["{not-json", "unchecked"],
  ])("reads legacy stored preference %s as %s", (stored, mode) => {
    if (stored !== null) localStorage.setItem(FILE_BROWSER_STORAGE_KEY, stored);
    expect(readViewingMarkerMode()).toBe(mode);
  });

  it("stores each non-default mode, removes the default, and notifies mounted readers", () => {
    const { result } = renderHook(useViewingMarkerMode);
    expect(result.current).toBe("unchecked");

    for (const mode of ["checked", "hidden"] as const) {
      act(() => {
        expect(writeViewingMarkerMode(mode)).toBe(true);
      });
      expect(localStorage.getItem(FILE_BROWSER_STORAGE_KEY)).toBe(
        JSON.stringify({ sendViewingMarker: mode }),
      );
      expect(result.current).toBe(mode);
    }

    act(() => {
      expect(writeViewingMarkerMode("unchecked")).toBe(true);
    });
    expect(localStorage.getItem(FILE_BROWSER_STORAGE_KEY)).toBeNull();
    expect(result.current).toBe("unchecked");
  });
});
