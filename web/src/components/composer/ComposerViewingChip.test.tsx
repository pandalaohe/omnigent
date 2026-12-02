import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ComposerViewingChip } from "./ComposerViewingChip";

describe("ComposerViewingChip", () => {
  it("renders nothing when target is null", () => {
    const { container } = render(<ComposerViewingChip target={null} onDismiss={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("displays Viewing: <path> with full-path title and triggers dismiss on ✕", () => {
    const onDismiss = vi.fn();
    render(
      <ComposerViewingChip
        target={{ kind: "workspace", path: "src/pages/ChatPage.tsx" }}
        onDismiss={onDismiss}
      />,
    );

    const chip = screen.getByTestId("composer-viewing-chip");
    expect(chip).toHaveTextContent("Viewing: src/pages/ChatPage.tsx");
    expect(screen.getByTitle("src/pages/ChatPage.tsx")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove Viewing: src/pages/ChatPage.tsx for this message",
      }),
    );
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
