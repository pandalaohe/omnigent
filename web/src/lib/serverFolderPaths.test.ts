import { describe, expect, it } from "vitest";

import {
  formatServerFolderPath,
  isServerFolderPath,
  parseServerFolderPath,
  serverFolderContentUrl,
  serverFolderDisplayPath,
  serverFolderEntriesUrl,
  serverFolderParent,
  serverFolderSearchUrl,
  serverFolderSettingsUrl,
  serverFoldersListUrl,
} from "./serverFolderPaths";

describe("serverFolderPaths", () => {
  it("recognizes valid server folder locations and rejects traversal or invalid syntax", () => {
    expect(isServerFolderPath("server:sf_shared")).toBe(true);
    expect(isServerFolderPath("/opt/work/project")).toBe(false);

    expect(parseServerFolderPath("server:sf_shared")).toEqual({
      folderId: "sf_shared",
      relativePath: "",
    });
    expect(parseServerFolderPath("server:sf_shared/docs/Q1 Report.md")).toEqual({
      folderId: "sf_shared",
      relativePath: "docs/Q1 Report.md",
    });
    expect(parseServerFolderPath("server:sf_shared/docs/")).toEqual({
      folderId: "sf_shared",
      relativePath: "docs",
    });

    for (const bad of [
      null,
      undefined,
      "",
      "server:",
      "server:.",
      "server:..",
      "server:sf_shared/../secret",
      "server:sf_shared/./a",
      "server:sf_shared/a\\b",
      "server:sf_shared/a\0b",
      "/data/shared",
    ]) {
      expect(parseServerFolderPath(bad)).toBeNull();
    }
  });

  it("computes formatted paths, parents, and display paths", () => {
    expect(formatServerFolderPath("sf_1", "/docs/nested/")).toBe("server:sf_1/docs/nested");
    expect(formatServerFolderPath("sf_1")).toBe("server:sf_1");

    expect(serverFolderParent("server:sf_1")).toBeNull();
    expect(serverFolderParent("server:sf_1/docs")).toBe("server:sf_1");
    expect(serverFolderParent("server:sf_1/docs/q1/report.md")).toBe("server:sf_1/docs/q1");

    expect(serverFolderDisplayPath("server:sf_1", "Shared Docs")).toBe("Shared Docs");
    expect(serverFolderDisplayPath("server:sf_1/sub/file.txt", "Shared Docs")).toBe(
      "Shared Docs/sub/file.txt",
    );
  });

  it("builds properly encoded REST URLs", () => {
    expect(serverFoldersListUrl()).toBe("/v1/server-folders");
    expect(serverFoldersListUrl("host-1")).toBe("/v1/server-folders?host_id=host-1");

    expect(
      serverFolderEntriesUrl("sf 1", "folder/file name", {
        limit: 100,
        after: "c_1",
        order: "asc",
      }),
    ).toBe("/v1/server-folders/sf%201/entries/folder/file%20name?limit=100&after=c_1&order=asc");

    expect(serverFolderContentUrl("sf_1", "a b/c.pdf", { download: true })).toBe(
      "/v1/server-folders/sf_1/content/a%20b/c.pdf?download=true",
    );
    expect(serverFolderSettingsUrl("sf_1")).toBe("/v1/server-folders/sf_1/settings");
    expect(serverFolderSearchUrl("sf_1", "docs", { q: "plan", include: "*.md", limit: 50 })).toBe(
      "/v1/server-folders/sf_1/search/docs?q=plan&include=*.md&limit=50",
    );
  });
});
