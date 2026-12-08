import { afterEach, expect, it, vi } from "vitest";
import { boardDuration, boardMoment } from "./taskBoardPresentation";
import { formatDate, t } from "./taskBoardText";

afterEach(() => vi.useRealTimers());

it("formats elapsed seconds in minutes, hours and days, never below one minute", () => {
  expect(boardDuration(5)).toBe("1m");
  expect(boardDuration(29 * 60)).toBe("29m");
  expect(boardDuration(3600)).toBe("1h");
  expect(boardDuration(3600 + 15 * 60)).toBe("1h 15m");
  expect(boardDuration(26 * 3600 + 120)).toBe("1d 2h");
});

it("stamps moments against local calendar days", () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 20, 23, 0));
  const at = (...parts: [number, number, number, number, number]) => +new Date(...parts);
  const time = (value: number) =>
    formatDate(value, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const today = at(2026, 10, 20, 9, 5);
  expect(boardMoment(today)).toBe(time(today));
  const yesterday = at(2026, 10, 19, 23, 30);
  expect(boardMoment(yesterday)).toBe(`${t("routes.yesterday")} ${time(yesterday)}`);
  expect(boardMoment(yesterday, true)).toBe(time(yesterday));
  const tomorrow = at(2026, 10, 21, 8, 0);
  expect(boardMoment(tomorrow)).toBe(`${t("routes.tomorrow")} ${time(tomorrow)}`);
  // Within 48 hours but two calendar days ahead.
  const later = at(2026, 10, 22, 1, 0);
  expect(boardMoment(later)).toBe(`11-22 ${time(later)}`);
  const older = at(2026, 9, 3, 7, 0);
  expect(boardMoment(older)).toBe(`10-03 ${time(older)}`);
  const lastYear = at(2025, 0, 2, 7, 0);
  expect(boardMoment(lastYear)).toBe(`2025-01-02 ${time(lastYear)}`);
});
