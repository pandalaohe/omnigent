import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { SettingRow, SettingsFold, SettingsFormGrid, SettingsFormRow } from "./SettingsFields";
import { SettingsGroup } from "./SettingsGroup";

afterEach(cleanup);

it("keeps notes visible, help optional and the original longer hint reachable", async () => {
  const { rerender } = render(
    <SettingRow
      label="Always steer"
      note="Follow-ups go straight into the running turn."
      hint="The original longer explanation."
    >
      <button type="button">Choose mode</button>
    </SettingRow>,
  );
  expect(screen.getByText("Always steer")).toHaveClass("text-ui");
  expect(screen.getByText("Follow-ups go straight into the running turn.")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "About Always steer" }));
  expect(await screen.findByText("The original longer explanation.")).toBeVisible();
  rerender(
    <SettingRow label="Timeout">
      <button type="button">Change timeout</button>
    </SettingRow>,
  );
  expect(screen.queryByRole("button", { name: "About Timeout" })).not.toBeInTheDocument();
});

it("bounds ordinary groups and lets a wide table opt out", () => {
  const { rerender } = render(<SettingsGroup title="General">Rows</SettingsGroup>);
  expect(screen.getByRole("heading", { name: "General" })).toHaveClass("text-ui", "font-semibold");
  expect(screen.getByRole("heading").parentElement).toHaveClass("max-w-2xl");
  rerender(
    <SettingsGroup title="Hosts" className="max-w-none">
      Table
    </SettingsGroup>,
  );
  expect(screen.getByRole("heading").parentElement).toHaveClass("max-w-none");
  expect(screen.getByRole("heading").parentElement).not.toHaveClass("max-w-2xl");
});

describe("SettingsFormGrid and SettingsFormRow", () => {
  it("renders inline and block rows with shared grid slots and label association", () => {
    render(
      <SettingsFormGrid>
        <SettingsFormRow
          label="Show Agent badges"
          htmlFor="show-badges"
          description="Show configured badges next to agent names."
          descriptionId="show-badges-desc"
          kind="inline"
        >
          <input id="show-badges" type="checkbox" aria-describedby="show-badges-desc" />
        </SettingsFormRow>
        <SettingsFormRow label="Search agents" htmlFor="search-agents" kind="block">
          <input id="search-agents" type="text" />
        </SettingsFormRow>
      </SettingsFormGrid>,
    );

    expect(screen.getByLabelText("Show Agent badges")).toHaveAttribute(
      "aria-describedby",
      "show-badges-desc",
    );
    expect(screen.getByLabelText("Search agents")).toHaveAttribute("type", "text");
    expect(document.querySelectorAll('[data-slot="settings-form-grid"]')).toHaveLength(1);
    expect(document.querySelectorAll('[data-slot="settings-form-row"]')).toHaveLength(2);
  });
});

describe("SettingsFold", () => {
  it("keeps children mounted while closed and toggles on click", () => {
    render(
      <SettingsFold summary="Inherited models" testId="fold-test">
        <div data-testid="fold-child">Model row</div>
      </SettingsFold>,
    );

    const trigger = screen.getByRole("button", { name: "Inherited models" });
    const panelId = trigger.getAttribute("aria-controls");
    expect(panelId).toBeTruthy();
    const panel = document.getElementById(panelId!)!;

    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(panel).toHaveAttribute("hidden");
    expect(screen.getByTestId("fold-child")).toBeInTheDocument();

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(panel).not.toHaveAttribute("hidden");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(panel).toHaveAttribute("hidden");
  });

  it("opens on hash navigation, stays closed when clicked, and reopens on re-navigation", () => {
    function Harness() {
      const navigate = useNavigate();
      return (
        <>
          <button type="button" onClick={() => navigate("/settings/general#target-item")}>
            Jump
          </button>
          <SettingsFold summary="Advanced">
            <div data-settings-item="target-item">Inside fold</div>
          </SettingsFold>
        </>
      );
    }

    render(
      <MemoryRouter initialEntries={["/settings/general"]}>
        <Routes>
          <Route path="/settings/general" element={<Harness />} />
        </Routes>
      </MemoryRouter>,
    );

    const trigger = screen.getByRole("button", { name: "Advanced" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByRole("button", { name: "Jump" }));
    expect(trigger).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(screen.getByRole("button", { name: "Jump" }));
    expect(trigger).toHaveAttribute("aria-expanded", "true");
  });

  it("opens when forceOpen is true and ignores clicks while forced open", () => {
    const { rerender } = render(
      <SettingsFold summary="Rows" forceOpen={false}>
        <span>Child</span>
      </SettingsFold>,
    );
    const trigger = screen.getByRole("button", { name: "Rows" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    rerender(
      <SettingsFold summary="Rows" forceOpen>
        <span>Child</span>
      </SettingsFold>,
    );
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(trigger).toHaveAttribute("aria-disabled", "true");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");

    rerender(
      <SettingsFold summary="Rows" forceOpen={false}>
        <span>Child</span>
      </SettingsFold>,
    );
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(trigger).not.toHaveAttribute("aria-disabled");
  });
});
