import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DESKTOP_TOOLTIP_DELAY_MS,
  LocationTooltip,
  TOUCH_HOLD_TOOLTIP_DELAY_MS,
} from "./LocationTooltip";

afterEach(() => {
  vi.useRealTimers();
  cleanup();
});

describe("LocationTooltip", () => {
  it("opens after 400 ms desktop hover and stays closed if pointer leaves earlier", () => {
    vi.useFakeTimers();
    const { container } = render(
      <LocationTooltip fullPath="/opt/work/very/long/project" hostLine="Host: laptop">
        <button type="button">project</button>
      </LocationTooltip>,
    );

    const wrapper = container.querySelector("span")!;
    fireEvent.pointerEnter(wrapper, { pointerType: "mouse" });
    act(() => {
      vi.advanceTimersByTime(DESKTOP_TOOLTIP_DELAY_MS - 50);
    });
    expect(screen.queryByTestId("location-tooltip")).toBeNull();

    act(() => {
      vi.advanceTimersByTime(60);
    });
    expect(screen.getByTestId("location-tooltip")).toHaveTextContent("/opt/work/very/long/project");

    fireEvent.pointerLeave(wrapper, { pointerType: "mouse" });
    expect(screen.queryByTestId("location-tooltip")).toBeNull();
  });

  it("opens on 500 ms touch hold, suppresses trailing click, and never opens on short tap", () => {
    vi.useFakeTimers();
    const onClick = vi.fn();
    const { container } = render(
      <LocationTooltip
        fullPath="Shared Reports/q1"
        hostLine="Server shared folder"
        accessLine="Host access: Read-only"
      >
        <button type="button" onClick={onClick}>
          q1
        </button>
      </LocationTooltip>,
    );

    const button = screen.getByRole("button", { name: "q1" });
    const wrapper = container.querySelector("span")!;

    // Short tap (< 500 ms) must not open tooltip and allows click.
    fireEvent.touchStart(wrapper, { touches: [{ clientX: 10, clientY: 10 }] });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    fireEvent.touchEnd(wrapper);
    fireEvent.click(button);
    expect(screen.queryByTestId("location-tooltip")).toBeNull();
    expect(onClick).toHaveBeenCalledTimes(1);

    // 500 ms touch hold opens tooltip and blocks trailing synthetic click.
    fireEvent.touchStart(wrapper, { touches: [{ clientX: 10, clientY: 10 }] });
    act(() => {
      vi.advanceTimersByTime(TOUCH_HOLD_TOOLTIP_DELAY_MS + 10);
    });
    expect(screen.getByTestId("location-tooltip")).toHaveTextContent("Shared Reports/q1");
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("cancels touch hold if finger moves more than 8 px", () => {
    vi.useFakeTimers();
    const { container } = render(
      <LocationTooltip fullPath="/opt/work/project" hostLine="Host: laptop">
        <button type="button">project</button>
      </LocationTooltip>,
    );

    const wrapper = container.querySelector("span")!;
    fireEvent.touchStart(wrapper, { touches: [{ clientX: 10, clientY: 10 }] });
    fireEvent.touchMove(wrapper, { touches: [{ clientX: 30, clientY: 10 }] });
    act(() => {
      vi.advanceTimersByTime(TOUCH_HOLD_TOOLTIP_DELAY_MS + 50);
    });
    expect(screen.queryByTestId("location-tooltip")).toBeNull();
  });
});
