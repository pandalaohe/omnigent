import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  readHostBadgePreferences,
  patchHostBadge,
  resetHostBadgeAndColor,
} from "@/lib/hostBadgePreferences";
import { readHostColorPreferences } from "@/lib/hostColorPreferences";
import { readSessionCollabPreferences } from "@/lib/sessionCollabPreferences";
import { HostColorsSettings, SessionCollabSettings } from "./SessionCollabSettings";

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [
      { host_id: "host-1", name: "laptop", owner: "u", status: "online" },
      { host_id: "host-2", name: "server", owner: "u", status: "online" },
    ],
  }),
}));

const LABELS = [
  "Enable session collaboration",
  "Session open/unarchive restrictions",
  "Session open rate limit",
  "Relay depth limit",
  "Rate per session pair",
  "Rate per sending session",
  "Duplicate message window",
  "Undelivered message lifetime",
  "Timed flows",
];

function renderSettings() {
  return render(
    <MemoryRouter>
      <SessionCollabSettings />
    </MemoryRouter>,
  );
}

beforeEach(() => localStorage.clear());
afterEach(cleanup);

describe("SessionCollabSettings", () => {
  it("defaults to sub-agent restrictions and saves all modes independently", () => {
    renderSettings();
    const select = screen.getByRole("combobox", { name: "Session open/unarchive restrictions" });
    expect(select).toHaveValue("subagents");
    expect(
      within(select)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Off", "Sub-agent sessions", "All agent sessions"]);
    for (const mode of ["off", "all", "subagents"]) {
      fireEvent.change(select, { target: { value: mode } });
      expect(readSessionCollabPreferences().sessionRestrictions).toBe(mode);
    }
    fireEvent.click(screen.getByRole("switch", { name: "Enable session collaboration" }));
    expect(select).not.toBeDisabled();
    fireEvent.change(select, { target: { value: "all" } });
    expect(readSessionCollabPreferences().sessionRestrictions).toBe("all");
    expect(readSessionCollabPreferences().enabled).toBe(false);
  });
  it("renders the setting labels", () => {
    renderSettings();

    for (const label of LABELS) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    }
  });

  it("switching row 0 off disables the rows below", () => {
    renderSettings();

    fireEvent.click(screen.getByRole("switch", { name: "Enable session collaboration" }));

    expect(readSessionCollabPreferences().enabled).toBe(false);
    expect(screen.getByLabelText("Relay depth limit")).toBeDisabled();
    expect(screen.getByLabelText("Rate per session pair")).toBeDisabled();
    expect(screen.getByLabelText("Undelivered message lifetime in minutes")).toBeDisabled();
    expect(screen.getByRole("switch", { name: "Timed flows" })).toBeDisabled();
  });

  it("writes a valid relay depth while typing", () => {
    renderSettings();
    const input = screen.getByLabelText("Relay depth limit");

    fireEvent.change(input, { target: { value: "3" } });

    expect(readSessionCollabPreferences().relayDepthMax).toBe(3);
    expect(input).toHaveValue(3);
  });

  it("writes an undelivered message lifetime entered in minutes", () => {
    renderSettings();
    const input = screen.getByLabelText("Undelivered message lifetime in minutes");

    expect(input).toHaveValue(1440);

    fireEvent.change(input, { target: { value: "5" } });

    expect(readSessionCollabPreferences().undeliveredTtlSeconds).toBe(300);
    expect(input).toHaveValue(5);
  });

  it("writes nothing for invalid input and restores the previous value on blur", () => {
    renderSettings();
    const input = screen.getByLabelText("Relay depth limit");

    fireEvent.change(input, { target: { value: "abc" } });
    expect(readSessionCollabPreferences().relayDepthMax).toBe(30);
    fireEvent.blur(input);
    expect(input).toHaveValue(30);

    fireEvent.change(input, { target: { value: "0" } });
    expect(readSessionCollabPreferences().relayDepthMax).toBe(30);
    fireEvent.blur(input);
    expect(input).toHaveValue(30);
  });

  it("renders a colour row per host, automatic until a swatch is picked", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );

    const rows = screen.getAllByTestId("host-color-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("laptop");
    expect(rows[0]).toHaveTextContent("Automatic");
    // Eight palette swatches and five border-pattern buttons per host.
    expect(within(rows[0]).getAllByRole("button", { name: /colour:/i })).toHaveLength(8);
    expect(within(rows[0]).getAllByRole("button", { name: /pattern:/i })).toHaveLength(5);
    expect(screen.getByRole("textbox", { name: "laptop badge label" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reset to automatic" })).toBeNull();
  });

  it("picks one host colour, pattern, and label and resets all fields to automatic", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "laptop colour: purple" }));
    fireEvent.click(screen.getByRole("button", { name: "laptop pattern: dashed" }));
    fireEvent.change(screen.getByRole("textbox", { name: "laptop badge label" }), {
      target: { value: "LP" },
    });

    expect(readHostColorPreferences()).toEqual({ "host-1": "purple" });
    expect(readHostBadgePreferences()).toEqual({
      "host-1": { pattern: "dashed", label: "LP" },
    });
    expect(screen.getByRole("button", { name: "Reset to automatic" })).toBeInTheDocument();
    // The other host stays automatic.
    expect(screen.getAllByTestId("host-color-row")[1]).toHaveTextContent("Automatic");

    fireEvent.click(screen.getByRole("button", { name: "Reset to automatic" }));

    expect(readHostColorPreferences()).toEqual({ "host-1": "auto" });
    expect(readHostBadgePreferences()).toEqual({
      "host-1": { pattern: "auto", label: "" },
    });
    expect(screen.queryByRole("button", { name: "Reset to automatic" })).toBeNull();
    expect(screen.getAllByTestId("host-color-row")[0]).toHaveTextContent("Automatic");

    // Validation keeps invalid labels out of saved preferences.
    fireEvent.change(screen.getByRole("textbox", { name: "laptop badge label" }), {
      target: { value: "TOO-LONG" },
    });
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(readHostBadgePreferences()["host-1"]?.label).toBe("");
    patchHostBadge("host-2", { label: "S2" });
    resetHostBadgeAndColor("host-2");
    expect(readHostBadgePreferences()["host-2"]).toEqual({ pattern: "auto", label: "" });
  });

  it("wraps long host names instead of truncating them inside HostColorsSettings", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );
    const firstName = within(screen.getAllByTestId("host-color-row")[0]).getByText("laptop");
    expect(firstName.className).toContain("wrap-anywhere");
    expect(firstName.className).not.toContain("truncate");
  });
});
