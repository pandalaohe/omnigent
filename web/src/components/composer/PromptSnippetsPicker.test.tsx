import { type FormEvent, useState } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as UserPreferencesSyncModule from "@/lib/userPreferencesSync";

vi.mock("@/lib/userPreferencesSync", async (importOriginal) => {
  const actual = await importOriginal<typeof UserPreferencesSyncModule>();
  return {
    ...actual,
    queueUserPreferencePatch: vi.fn(),
  };
});

import { PromptSnippetsPicker } from "@/components/composer/PromptSnippetsPicker";
import { TooltipProvider } from "@/components/ui/tooltip";
import { createPromptSnippet, readPromptSnippetPreferences } from "@/lib/promptSnippetPreferences";

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-probe">{`${location.pathname}${location.hash}`}</div>;
}

describe("PromptSnippetsPicker", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
  });

  it("ranks exact abbreviation first on incremental search and inserts on Enter", async () => {
    createPromptSnippet({
      abbreviation: "rev",
      title: "zhd in title",
      content: "Lower priority match",
    });
    createPromptSnippet({
      abbreviation: "zhd",
      title: "中文汇总并列风险",
      content: "请用中文总结以上改动，并列出剩余风险。",
    });
    const onInsertSnippet = vi.fn();
    const onOpenChange = vi.fn();

    function PickerHarness() {
      const [open, setOpen] = useState(true);
      return (
        <TooltipProvider>
          <MemoryRouter>
            <PromptSnippetsPicker
              open={open}
              onOpenChange={(nextOpen) => {
                setOpen(nextOpen);
                onOpenChange(nextOpen);
              }}
              draftText=""
              onInsertSnippet={onInsertSnippet}
            />
          </MemoryRouter>
        </TooltipProvider>
      );
    }

    render(<PickerHarness />);

    const search = screen.getByTestId("prompt-snippets-search-input");
    fireEvent.change(search, { target: { value: "zhd" } });

    const options = await screen.findAllByRole("option");
    expect(options[0]).toHaveTextContent("中文汇总并列风险");

    fireEvent.keyDown(search, { key: "Enter" });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    await waitFor(() =>
      expect(onInsertSnippet).toHaveBeenCalledWith(
        expect.objectContaining({
          abbreviation: "zhd",
          content: "请用中文总结以上改动，并列出剩余风险。",
        }),
      ),
    );
  });

  it("saves the current composer draft into stored prompts without closing early on inline Escape", async () => {
    const onOpenChange = vi.fn();
    render(
      <TooltipProvider>
        <MemoryRouter>
          <PromptSnippetsPicker
            open
            onOpenChange={onOpenChange}
            draftText="Review failing tests first."
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );

    fireEvent.click(screen.getByTestId("prompt-snippets-save-draft"));
    expect(screen.getByTestId("prompt-snippets-inline-form")).toBeVisible();
    expect(screen.getByTestId("prompt-snippet-content-input")).toHaveValue(
      "Review failing tests first.",
    );

    // Inline Escape cancels form without closing the dialog.
    fireEvent.keyDown(screen.getByTestId("prompt-snippet-abbr-input"), { key: "Escape" });
    expect(screen.queryByTestId("prompt-snippets-inline-form")).toBeNull();
    expect(onOpenChange).not.toHaveBeenCalled();

    // Open again, fill abbr & save.
    fireEvent.click(screen.getByTestId("prompt-snippets-save-draft"));
    fireEvent.change(screen.getByTestId("prompt-snippet-abbr-input"), {
      target: { value: "rft" },
    });
    fireEvent.change(screen.getByTestId("prompt-snippet-title-input"), {
      target: { value: "Test first" },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));
    });

    expect(screen.queryByTestId("prompt-snippets-inline-form")).toBeNull();
    expect(readPromptSnippetPreferences().snippets[0]).toMatchObject({
      abbreviation: "rft",
      title: "Test first",
      content: "Review failing tests first.",
    });
  });

  it("uses full-screen mobile sheet styling and navigates to Settings on Manage", async () => {
    const onOpenChange = vi.fn();
    render(
      <TooltipProvider>
        <MemoryRouter initialEntries={["/"]}>
          <LocationProbe />
          <PromptSnippetsPicker
            open
            isMobile
            onOpenChange={onOpenChange}
            draftText=""
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );

    const dialog = screen.getByRole("dialog");
    expect(dialog.className).toContain("rounded-none");
    expect(dialog.style.top).toBe("0px");

    fireEvent.click(screen.getByTestId("prompt-snippets-manage"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/general#prompt-snippets",
    );
  });

  it("does not bubble inline save submit to an enclosing composer form", async () => {
    const parentSubmit = vi.fn((event: FormEvent) => event.preventDefault());
    render(
      <form onSubmit={parentSubmit}>
        <TooltipProvider>
          <MemoryRouter>
            <PromptSnippetsPicker
              open
              onOpenChange={vi.fn()}
              draftText="Keep parent form unsubmitted."
              onInsertSnippet={vi.fn()}
            />
          </MemoryRouter>
        </TooltipProvider>
      </form>,
    );

    fireEvent.click(screen.getByTestId("prompt-snippets-save-draft"));
    fireEvent.change(screen.getByTestId("prompt-snippet-abbr-input"), {
      target: { value: "kpf" },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("prompt-snippet-form-save"));
    });

    expect(parentSubmit).not.toHaveBeenCalled();
    expect(readPromptSnippetPreferences().snippets[0]?.abbreviation).toBe("kpf");
  });

  it("resets inline form state when switching modes and ignores Escape during IME composition", () => {
    render(
      <TooltipProvider>
        <MemoryRouter>
          <PromptSnippetsPicker
            open
            onOpenChange={vi.fn()}
            draftText="Draft from composer."
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );

    fireEvent.click(screen.getByTestId("prompt-snippets-new"));
    fireEvent.change(screen.getByTestId("prompt-snippet-abbr-input"), {
      target: { value: "stale" },
    });
    fireEvent.change(screen.getByTestId("prompt-snippet-content-input"), {
      target: { value: "Stale manual content" },
    });

    fireEvent.click(screen.getByTestId("prompt-snippets-save-draft"));
    expect(screen.getByTestId("prompt-snippet-abbr-input")).toHaveValue("");
    expect(screen.getByTestId("prompt-snippet-content-input")).toHaveValue("Draft from composer.");

    fireEvent.keyDown(screen.getByTestId("prompt-snippet-abbr-input"), {
      key: "Escape",
      isComposing: true,
    });
    expect(screen.getByTestId("prompt-snippets-inline-form")).toBeVisible();

    fireEvent.keyDown(screen.getByTestId("prompt-snippet-abbr-input"), {
      key: "Escape",
      isComposing: false,
    });
    expect(screen.queryByTestId("prompt-snippets-inline-form")).toBeNull();
  });

  it("resets query and inline form state when toggled closed via prop change", () => {
    const view = render(
      <TooltipProvider>
        <MemoryRouter>
          <PromptSnippetsPicker
            open
            onOpenChange={vi.fn()}
            draftText="Draft to reset."
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );

    const search = screen.getByRole("combobox");
    fireEvent.change(search, { target: { value: "partial" } });
    fireEvent.click(screen.getByTestId("prompt-snippets-new"));
    expect(screen.getByTestId("prompt-snippets-inline-form")).toBeVisible();

    view.rerender(
      <TooltipProvider>
        <MemoryRouter>
          <PromptSnippetsPicker
            open={false}
            onOpenChange={vi.fn()}
            draftText="Draft to reset."
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );
    view.rerender(
      <TooltipProvider>
        <MemoryRouter>
          <PromptSnippetsPicker
            open
            onOpenChange={vi.fn()}
            draftText="Draft to reset."
            onInsertSnippet={vi.fn()}
          />
        </MemoryRouter>
      </TooltipProvider>,
    );

    expect(screen.getByRole("combobox")).toHaveValue("");
    expect(screen.queryByTestId("prompt-snippets-inline-form")).toBeNull();
  });
});
