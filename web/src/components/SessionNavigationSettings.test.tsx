import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { isValidElement, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/components/ui/select", () => {
  const SelectTrigger = ({ children }: { children?: ReactNode }) => children;
  const Select = ({
    value,
    onValueChange,
    disabled,
    children,
  }: {
    value: string;
    onValueChange: (v: string) => void;
    disabled?: boolean;
    children: ReactNode;
  }) => {
    const kids = (Array.isArray(children) ? children : [children]).flat();
    const trigger = kids.find((c) => isValidElement(c) && c.type === SelectTrigger);
    const triggerProps: Record<string, unknown> =
      isValidElement(trigger) && trigger.props && typeof trigger.props === "object"
        ? (trigger.props as Record<string, unknown>)
        : {};
    const stringProp = (name: string) =>
      typeof triggerProps[name] === "string" ? triggerProps[name] : undefined;
    return (
      <select
        data-testid={stringProp("data-testid")}
        data-settings-control={stringProp("data-settings-control")}
        aria-label={stringProp("aria-label")}
        aria-labelledby={stringProp("aria-labelledby")}
        value={value}
        disabled={disabled}
        onChange={(e) => onValueChange(e.target.value)}
      >
        {kids.filter((c) => !(isValidElement(c) && c.type === SelectTrigger))}
      </select>
    );
  };
  return {
    Select,
    SelectTrigger,
    SelectValue: () => null,
    SelectContent: ({ children }: { children?: ReactNode }) => children,
    SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
      <option value={value}>{children}</option>
    ),
  };
});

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
    render(<AdvanceAfterSendSetting />);
    const select = screen.getByTestId("advance-after-send-select");
    expect(select).toHaveValue("off");
    expect(screen.getByText("Move to next session after sending")).toBeInTheDocument();

    fireEvent.change(select, { target: { value: "phone" } });
    await waitFor(() => expect(readSessionNavigationPreferences().advanceAfterSend).toBe("phone"));
    expect(select).toHaveValue("phone");

    fireEvent.change(select, { target: { value: "everywhere" } });
    await waitFor(() =>
      expect(readSessionNavigationPreferences().advanceAfterSend).toBe("everywhere"),
    );
    expect(select).toHaveValue("everywhere");

    fireEvent.change(select, { target: { value: "off" } });
    await waitFor(() => expect(readSessionNavigationPreferences().advanceAfterSend).toBe("off"));
    expect(select).toHaveValue("off");
  });
});
