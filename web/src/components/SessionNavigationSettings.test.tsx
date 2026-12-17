import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";

import { readSessionNavigationPreferences } from "@/lib/sessionNavigationPreferences";
import {
  AdvanceAfterSendSetting,
  GoalMarkersSetting,
  OpenAtLatestSetting,
  MobileSessionTitleSetting,
  SessionNavigationSettings,
} from "./SessionNavigationSettings";

describe("SessionNavigationSettings", () => {
  beforeEach(() => localStorage.clear());

  it("keeps the polling window blank by default and persists positive hours", async () => {
    render(<SessionNavigationSettings />);
    const input = screen.getByLabelText("Polling window");
    expect(input).toHaveValue(null);

    fireEvent.change(input, { target: { value: "24" } });
    await waitFor(() =>
      expect(readSessionNavigationPreferences().pollingActiveWindowHours).toBe(24),
    );

    fireEvent.change(input, { target: { value: "" } });
    await waitFor(() =>
      expect(readSessionNavigationPreferences().pollingActiveWindowHours).toBeNull(),
    );
  });

  it("deprioritizes B and G sessions by default and lets the user disable it", async () => {
    render(<SessionNavigationSettings />);
    const toggle = screen.getByRole("switch", {
      name: "Deprioritize background and Goal sessions while polling",
    });
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(readSessionNavigationPreferences().deprioritizeBackgroundSessions).toBe(false),
    );
  });

  it("shows Goal markers by default and lets the user hide them", async () => {
    render(<GoalMarkersSetting />);
    const toggle = screen.getByRole("switch", {
      name: "Show Goal markers in the session list",
    });
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(readSessionNavigationPreferences().showGoalSessionMarkers).toBe(false),
    );
  });

  it("opens sessions at the newest content by default and lets the user disable it", async () => {
    render(<OpenAtLatestSetting />);
    const toggle = screen.getByRole("switch", {
      name: "Scroll to the bottom when opening a session",
    });
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(readSessionNavigationPreferences().scrollToBottomOnSessionOpen).toBe(false),
    );
  });

  it("opts into the mobile title layout without changing the default", async () => {
    render(<MobileSessionTitleSetting />);
    const toggle = screen.getByRole("switch", {
      name: "Show session title in the mobile top bar",
    });
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(readSessionNavigationPreferences().nativeMobileHeaderMode).toBe("conversation-title"),
    );
  });

  it("defaults auto-advance after send to off and persists phone and everywhere levels", async () => {
    const user = userEvent.setup();
    render(<AdvanceAfterSendSetting />);
    const combobox = screen.getByRole("combobox", {
      name: "Move to next session after sending",
    });
    expect(combobox).toHaveTextContent("Off");
    expect(combobox).toHaveAttribute("data-settings-control", "advance-after-send:");
    expect(combobox).toHaveAttribute("aria-describedby", "settings-advance-after-send-description");

    await user.click(combobox);
    const listbox = await screen.findByRole("listbox");
    expect(listbox).toHaveAttribute("data-settings-overlay-owner", "advance-after-send:");
    await user.click(await screen.findByRole("option", { name: "Phone only" }));
    await waitFor(() => expect(readSessionNavigationPreferences().advanceAfterSend).toBe("phone"));
    expect(combobox).toHaveTextContent("Phone only");

    await user.click(combobox);
    await user.click(await screen.findByRole("option", { name: "Everywhere" }));
    await waitFor(() =>
      expect(readSessionNavigationPreferences().advanceAfterSend).toBe("everywhere"),
    );
    expect(combobox).toHaveTextContent("Everywhere");

    await user.click(combobox);
    await user.click(await screen.findByRole("option", { name: "Off" }));
    await waitFor(() => expect(readSessionNavigationPreferences().advanceAfterSend).toBe("off"));
    expect(combobox).toHaveTextContent("Off");
  });
});
