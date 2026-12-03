import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ComposerViewingChip } from "./ComposerViewingChip";

describe("ComposerViewingChip", () => {
  it("renders nothing when target is null", () => {
    const { container } = render(
      <ComposerViewingChip target={null} included={false} onToggle={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("displays Viewing: <path> with full-path title and toggles inclusion", () => {
    const onToggle = vi.fn();
    render(
      <ComposerViewingChip
        target={{ kind: "workspace", path: "src/pages/ChatPage.tsx" }}
        included={true}
        onToggle={onToggle}
      />,
    );

    const chip = screen.getByTestId("composer-viewing-chip");
    expect(chip).toHaveTextContent("Viewing: src/pages/ChatPage.tsx");
    expect(screen.getByTitle("src/pages/ChatPage.tsx")).toBeInTheDocument();

    const toggle = screen.getByRole("checkbox", {
      name: "Include Viewing: src/pages/ChatPage.tsx",
    });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    fireEvent.click(toggle);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });
});
