import { describe, expect, it } from "vitest";
import { resolveWorkspaceActiveView } from "@/shell/workspaceActiveView";
import {
  classifyFilePanelKind,
  classifyWorkspacePanelKind,
  isPanelKind,
  isWidePanelKind,
  PANEL_KINDS,
  panelKindFamily,
} from "./panelKind";

const BASE_AVAILABILITY = {
  terminalPresent: (key: string) => key === "term-1",
  showBrowserTab: true,
  showGithubTab: true,
  showTasksTab: true,
  showContentSearch: true,
  hasAgentTree: true,
  mobile: false,
};

function classify(
  selection: Partial<Parameters<typeof resolveWorkspaceActiveView>[0]>,
  opts?: {
    pending?: boolean;
    previousKind?: ReturnType<typeof classifyWorkspacePanelKind>;
    fileContentType?: string | null;
    htmlPreview?: boolean;
  },
) {
  const fullSelection = {
    rightRailTab: null,
    selectedFilePath: null,
    selectedTerminalKey: null,
    selectedBrowserId: null,
    selectedSideChatId: null,
    ...selection,
  };
  const activeView = resolveWorkspaceActiveView(fullSelection, BASE_AVAILABILITY);
  return classifyWorkspacePanelKind({
    pending: opts?.pending ?? false,
    previousKind: opts?.previousKind ?? null,
    rightRailTab: fullSelection.rightRailTab,
    activeView,
    fileContentType: opts?.fileContentType,
    htmlPreview: opts?.htmlPreview,
  });
}

describe("panelKind", () => {
  it("recognizes every known panel kind and maps each to its fallback family", () => {
    for (const kind of PANEL_KINDS) {
      expect(isPanelKind(kind)).toBe(true);
    }
    expect(isPanelKind("unknown")).toBe(false);
    expect(isPanelKind(123)).toBe(false);

    expect(panelKindFamily("files")).toBe("normal");
    expect(panelKindFamily("changes")).toBe("normal");
    expect(panelKindFamily("github")).toBe("normal");
    expect(panelKindFamily("tasks")).toBe("normal");
    expect(panelKindFamily("subagents")).toBe("normal");
    expect(panelKindFamily("archive")).toBe("normal");
    expect(panelKindFamily("content-search")).toBe("normal");
    expect(panelKindFamily("sidechat")).toBe("normal");
    expect(panelKindFamily("terminal")).toBe("normal");

    expect(panelKindFamily("file")).toBe("wide");
    expect(panelKindFamily("html")).toBe("wide");
    expect(panelKindFamily("pdf")).toBe("wide");
    expect(panelKindFamily("media")).toBe("wide");

    expect(panelKindFamily("browser")).toBe("browser");
    expect(panelKindFamily("gadget")).toBe("browser");

    expect(isWidePanelKind("files")).toBe(false);
    expect(isWidePanelKind("subagents")).toBe(false);
    expect(isWidePanelKind("terminal")).toBe(false);
    expect(isWidePanelKind("file")).toBe(true);
    expect(isWidePanelKind("html")).toBe(true);
    expect(isWidePanelKind("pdf")).toBe(true);
    expect(isWidePanelKind("media")).toBe(true);
    expect(isWidePanelKind("browser")).toBe(true);
    expect(isWidePanelKind("gadget")).toBe(true);
  });

  it("classifies every right-rail tab including archive vs changes and empty", () => {
    expect(classify({ rightRailTab: "files" })).toBe("files");
    expect(classify({ rightRailTab: "changes" })).toBe("changes");
    expect(classify({ rightRailTab: "archive" })).toBe("archive");
    expect(classify({ rightRailTab: "github" })).toBe("github");
    expect(classify({ rightRailTab: "tasks" })).toBe("tasks");
    expect(classify({ rightRailTab: "subagents" })).toBe("subagents");
    expect(classify({ rightRailTab: "content-search" })).toBe("content-search");
    expect(classify({ rightRailTab: "sidechat", selectedSideChatId: "child-1" })).toBe("sidechat");
    expect(classify({ rightRailTab: "browser", selectedBrowserId: "browser-1" })).toBe("browser");
    expect(classify({ rightRailTab: null })).toBeNull();
  });

  it("classifies file renderers and keeps .html in Source/Diff view as file", () => {
    expect(classifyFilePanelKind("report.html", { htmlPreview: true })).toBe("html");
    expect(classifyFilePanelKind("report.html", { htmlPreview: false })).toBe("file");
    expect(classifyFilePanelKind("report.html")).toBe("file");
    expect(classifyFilePanelKind("paper.pdf")).toBe("pdf");
    expect(classifyFilePanelKind("unnamed", { contentType: "application/pdf" })).toBe("pdf");
    expect(classifyFilePanelKind("photo.png")).toBe("media");
    expect(classifyFilePanelKind("clip.mp4")).toBe("media");
    expect(classifyFilePanelKind("model.glb")).toBe("media");
    expect(classifyFilePanelKind("README.md")).toBe("file");
    expect(classifyFilePanelKind("sheet.xlsx")).toBe("file");

    expect(
      classify({ rightRailTab: "files", selectedFilePath: "report.html" }, { htmlPreview: true }),
    ).toBe("html");
    expect(
      classify({ rightRailTab: "files", selectedFilePath: "report.html" }, { htmlPreview: false }),
    ).toBe("file");
  });

  it("gives shell precedence over open files and preserves previous kind while pending", () => {
    expect(
      classify(
        {
          rightRailTab: "files",
          selectedFilePath: "report.html",
          selectedTerminalKey: "term-1",
        },
        { htmlPreview: true },
      ),
    ).toBe("terminal");

    expect(
      classify(
        { rightRailTab: "files", selectedFilePath: "paper.pdf" },
        { pending: true, previousKind: "subagents" },
      ),
    ).toBe("subagents");
  });
});
