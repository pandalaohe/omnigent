import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";

const { playLevelMock, nativeShellState, listSystemSoundsMock } = vi.hoisted(() => ({
  playLevelMock: vi.fn(),
  nativeShellState: { value: false },
  listSystemSoundsMock: vi.fn().mockResolvedValue([] as string[]),
}));

vi.mock("@/lib/soundPlayer", () => ({
  isAudioLocked: () => false,
  subscribeAudioLock: () => () => {},
  playLevel: playLevelMock,
}));

vi.mock("@/lib/nativeBridge", () => ({
  isElectronShell: () => false,
  isIOSShell: () => false,
  isNativeShell: () => nativeShellState.value,
  listNativeSystemSounds: listSystemSoundsMock,
}));

// Radix Select uses a portal + pointer events jsdom can't drive; a native
// <select> lets the tests drive the sound choice directly.
vi.mock("@/components/ui/select", async () => {
  const { Children, isValidElement } = await import("react");
  const SelectTrigger = ({ children }: { children?: ReactNode }) => children;
  const Select = ({
    value,
    onValueChange,
    children,
  }: {
    value: string;
    onValueChange: (value: string) => void;
    children: ReactNode;
  }) => {
    const kids = Children.toArray(children);
    const trigger = kids.find((child) => isValidElement(child) && child.type === SelectTrigger);
    const testId =
      isValidElement(trigger) && trigger.props && typeof trigger.props === "object"
        ? (trigger.props as Record<string, unknown>)["data-testid"]
        : undefined;
    return (
      <select
        data-testid={typeof testId === "string" ? testId : undefined}
        value={value}
        onChange={(event) => onValueChange(event.target.value)}
      >
        {kids.filter((child) => !(isValidElement(child) && child.type === SelectTrigger))}
      </select>
    );
  };
  return {
    Select,
    SelectTrigger,
    SelectValue: () => null,
    SelectContent: ({ children }: { children: ReactNode }) => children,
    SelectGroup: ({ children }: { children: ReactNode }) => children,
    SelectLabel: () => null,
    SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
      <option value={value}>{children}</option>
    ),
  };
});

import { SoundAlertSettings } from "./SoundAlertSettings";
import {
  SOUND_ALERTS_DEVICE_STORAGE_KEY,
  SOUND_ALERTS_STORAGE_KEY,
} from "@/lib/soundAlertPreferences";

interface StoredPreferences {
  soundDotWhileBackground?: boolean;
  levels: Record<string, { enabled: boolean; sound: string }>;
  mutedSessionIds?: string[];
  primaryDeviceId?: string | null;
}

function stored(): StoredPreferences | null {
  return JSON.parse(
    localStorage.getItem(SOUND_ALERTS_STORAGE_KEY) ?? "null",
  ) as StoredPreferences | null;
}

function deviceStored(): { systemSounds?: Record<string, string> } | null {
  return JSON.parse(localStorage.getItem(SOUND_ALERTS_DEVICE_STORAGE_KEY) ?? "null") as {
    systemSounds?: Record<string, string>;
  } | null;
}

beforeEach(() => {
  localStorage.clear();
  playLevelMock.mockClear();
  nativeShellState.value = false;
  listSystemSoundsMock.mockReset();
  listSystemSoundsMock.mockResolvedValue([]);
});

afterEach(() => cleanup());

describe("SoundAlertSettings", () => {
  it("defaults the background-dot switch off and saves it with the account", () => {
    const first = render(<SoundAlertSettings />);
    const toggle = screen.getByRole("switch", { name: "Done sound during background work" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    fireEvent.click(toggle);
    expect(stored()?.soundDotWhileBackground).toBe(true);
    expect(localStorage.getItem(SOUND_ALERTS_DEVICE_STORAGE_KEY)).toBeNull();
    first.unmount();
    render(<SoundAlertSettings />);
    const saved = screen.getByRole("switch", { name: "Done sound during background work" });
    expect(saved).toHaveAttribute("aria-checked", "true");
    fireEvent.click(saved);
    expect(stored()?.soundDotWhileBackground ?? false).toBe(false);
  });

  it("writes a level switch to the shared namespace", () => {
    render(<SoundAlertSettings />);
    const toggle = screen.getByTestId("sound-alert-level-done");
    expect(toggle).toHaveAttribute("aria-checked", "true");

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(stored()?.levels.done.enabled).toBe(false);
    expect(stored()?.levels.error.enabled).toBe(true);
  });

  it("writes a sound choice from the select", () => {
    render(<SoundAlertSettings />);

    fireEvent.change(screen.getByTestId("sound-alert-sound-done"), { target: { value: "pop" } });

    expect(stored()?.levels.done.sound).toBe("pop");
  });

  it("resumes audio for the preview", () => {
    render(<SoundAlertSettings />);

    fireEvent.click(screen.getAllByRole("button", { name: "Preview sound" })[0]);

    expect(playLevelMock).toHaveBeenCalledWith("done", expect.anything(), expect.anything(), {
      resume: true,
    });
  });

  it("summarizes muted sessions and can unmute all", () => {
    localStorage.setItem(
      SOUND_ALERTS_STORAGE_KEY,
      JSON.stringify({ mutedSessionIds: ["conv_a", "conv_b"] }),
    );
    render(<SoundAlertSettings />);

    expect(screen.getByTestId("sound-alert-muted-sessions")).toHaveTextContent("2 muted sessions");

    fireEvent.click(screen.getByTestId("sound-alert-unmute-all"));

    expect(stored()?.mutedSessionIds ?? []).toEqual([]);
    expect(screen.queryByTestId("sound-alert-muted-sessions")).not.toBeInTheDocument();
  });

  it("makes this device the primary device", () => {
    render(<SoundAlertSettings />);

    fireEvent.click(screen.getByTestId("sound-alert-make-primary"));

    // The written account preference is this device's persisted id, and the
    // row flips to the primary-device summary.
    const deviceId = localStorage.getItem("omnigent:sound-alerts-device-id");
    expect(deviceId).not.toBeNull();
    expect(stored()?.primaryDeviceId).toBe(deviceId);
    expect(screen.getByTestId("sound-alert-primary-device")).toHaveTextContent(
      /^This device \(.+\) is the primary device$/,
    );
  });

  it("lists system sounds in native mode and shows a device override", async () => {
    nativeShellState.value = true;
    listSystemSoundsMock.mockResolvedValue(["Glass", "Ping"]);
    localStorage.setItem(
      SOUND_ALERTS_DEVICE_STORAGE_KEY,
      JSON.stringify({ systemSounds: { done: "Glass" } }),
    );
    render(<SoundAlertSettings />);

    const sound = await within(screen.getByTestId("sound-alert-settings")).findByRole("combobox", {
      name: "Done (unread dot) sound",
    });
    fireEvent.click(sound);
    expect(await screen.findByRole("option", { name: /Glass.*System sound/ })).toBeVisible();
    expect(sound).toHaveValue("Glass");
    expect(screen.getByTestId("sound-alert-system-sounds-hint")).toHaveTextContent(
      "System sounds apply to this device only.",
    );
  });

  it("writes a device override when a system sound is chosen", async () => {
    nativeShellState.value = true;
    listSystemSoundsMock.mockResolvedValue(["Glass"]);
    render(<SoundAlertSettings />);
    await screen.findAllByRole("option", { name: "Glass" });

    fireEvent.change(screen.getByTestId("sound-alert-sound-done"), {
      target: { value: "system:Glass" },
    });

    expect(deviceStored()?.systemSounds).toEqual({ done: "Glass" });
  });

  it("clears the device override when a built-in sound is chosen", async () => {
    nativeShellState.value = true;
    listSystemSoundsMock.mockResolvedValue(["Glass"]);
    localStorage.setItem(
      SOUND_ALERTS_DEVICE_STORAGE_KEY,
      JSON.stringify({ systemSounds: { done: "Glass" } }),
    );
    render(<SoundAlertSettings />);
    await screen.findAllByRole("option", { name: "Glass" });

    fireEvent.change(screen.getByTestId("sound-alert-sound-done"), { target: { value: "pop" } });

    expect(stored()?.levels.done.sound).toBe("pop");
    expect(deviceStored()?.systemSounds?.done).toBeUndefined();
  });

  it("keeps the Quiet hours switch beside its label and places time inputs on their own labelled row", () => {
    render(<SoundAlertSettings />);

    const toggle = screen.getByRole("switch", { name: "Quiet hours" });
    const start = screen.getByLabelText("Quiet hours start");
    const end = screen.getByLabelText("Quiet hours end");

    const toggleRow = toggle.closest('[data-slot="setting-row"]');
    const windowRow = start.closest('[data-slot="setting-row"]');
    expect(toggleRow).not.toBeNull();
    expect(windowRow).not.toBeNull();
    expect(toggleRow).not.toBe(windowRow);
    expect(within(toggleRow as HTMLElement).getByText("Quiet hours")).toBeInTheDocument();
    expect(within(toggleRow as HTMLElement).queryByLabelText("Quiet hours start")).toBeNull();
    expect(within(windowRow as HTMLElement).getByText("Quiet hours window")).toBeInTheDocument();
    expect(within(windowRow as HTMLElement).getByLabelText("Quiet hours end")).toBe(end);

    const beforeEnabled = toggle.getAttribute("aria-checked") === "true";
    fireEvent.click(toggle);
    fireEvent.change(start, { target: { value: "23:00" } });
    fireEvent.change(end, { target: { value: "07:30" } });
    const saved = JSON.parse(localStorage.getItem(SOUND_ALERTS_STORAGE_KEY) ?? "{}");
    expect(saved.quietHours).toEqual({
      enabled: !beforeEnabled,
      start: "23:00",
      end: "07:30",
    });
  });
});
