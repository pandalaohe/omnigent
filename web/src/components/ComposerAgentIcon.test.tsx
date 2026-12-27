import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { writeAgentBadgePreferences } from "@/lib/agentBadgePreferences";
import { ComposerAgentIcon } from "./ComposerAgentIcon";

beforeEach(() => {
  localStorage.clear();
});

describe("ComposerAgentIcon", () => {
  it("renders SDK mark and vendor glyph together in an inline-flex wrapper by default", () => {
    const { container } = render(
      <ComposerAgentIcon agent={{ id: "ag_codex", name: "codex-sdk", harness: "codex" }} />,
    );
    expect(screen.getByTestId("sdk-mark")).toBeInTheDocument();
    const img = container.querySelector('img[data-harness-icon="codex"]');
    expect(img).toBeInTheDocument();
    expect(img?.parentElement?.tagName).toBe("SPAN");
    expect(img?.parentElement).toHaveClass("inline-flex", "shrink-0");
  });

  it("returns only the bare vendor glyph when showSdkMark is false", () => {
    const { container } = render(
      <ComposerAgentIcon
        agent={{ id: "ag_codex", name: "codex-sdk", harness: "codex" }}
        showSdkMark={false}
      />,
    );
    expect(screen.queryByTestId("sdk-mark")).toBeNull();
    expect(container.firstElementChild?.tagName).toBe("IMG");
    expect(container.firstElementChild).toHaveAttribute("data-harness-icon", "codex");
  });

  it("suppresses the SDK mark when a configured badge owns the agent id", () => {
    writeAgentBadgePreferences({
      version: 1,
      enabled: true,
      entries: {
        ag_codex: { label: "XS", borderColor: "#f59e0b", textColor: "theme" },
      },
    });
    const { container } = render(
      <ComposerAgentIcon agent={{ id: "ag_codex", name: "codex-sdk", harness: "codex" }} />,
    );
    expect(screen.queryByTestId("sdk-mark")).toBeNull();
    expect(container.firstElementChild?.tagName).toBe("IMG");
  });
});
