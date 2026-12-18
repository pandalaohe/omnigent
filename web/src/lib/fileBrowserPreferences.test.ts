import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  FILE_BROWSER_STORAGE_KEY,
  addFavorite,
  defaultAliasForPath,
  hostLocationAliasKey,
  isLocationFavorite,
  readFileBrowserPreferences,
  readViewingMarkerMode,
  removeFavorite,
  setLocationAlias,
  truncateMiddlePath,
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

  it("persists favorites and aliases while preserving viewing marker changes", () => {
    expect(hostLocationAliasKey("host-1", "/opt/work/project")).toBe(
      "host:host-1:/opt/work/project",
    );
    expect(hostLocationAliasKey("host-1", "server:sf_shared/")).toBe("server:sf_shared");
    expect(defaultAliasForPath("/opt/work/my-app")).toBe("my-app");
    expect(truncateMiddlePath("/opt/very/long/nested/workspace/project/app", 24)).toMatch(/…/);

    addFavorite("host-1", "/opt/work/project", "Main");
    expect(isLocationFavorite(readFileBrowserPreferences(), "host-1", "/opt/work/project")).toBe(
      true,
    );

    writeViewingMarkerMode("checked");
    expect(readFileBrowserPreferences()).toMatchObject({
      sendViewingMarker: "checked",
      aliases: { "host:host-1:/opt/work/project": "Main" },
    });

    // Reverting viewing marker to default keeps saved favorites & aliases intact.
    writeViewingMarkerMode("unchecked");
    expect(readFileBrowserPreferences().favorites).toHaveLength(1);
    expect(readFileBrowserPreferences().aliases["host:host-1:/opt/work/project"]).toBe("Main");

    setLocationAlias("host-1", "/opt/work/project", "");
    expect(readFileBrowserPreferences().aliases).toEqual({});

    removeFavorite("host-1", "/opt/work/project");
    expect(isLocationFavorite(readFileBrowserPreferences(), "host-1", "/opt/work/project")).toBe(
      false,
    );
    expect(localStorage.getItem(FILE_BROWSER_STORAGE_KEY)).toBeNull();
  });
});
