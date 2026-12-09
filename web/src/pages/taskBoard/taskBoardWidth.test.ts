import { describe, expect, it } from "vitest";
import {
  MAX_DISPLAY_COLUMNS,
  clipDisplayWidth,
  displayWidth,
  hasInvalidDisplayChars,
} from "./taskBoardWidth";

describe("taskBoardWidth", () => {
  it("computes display columns matching server rules (ASCII, CJK, fullwidth, mixed, emoji, combining)", () => {
    expect(MAX_DISPLAY_COLUMNS).toBe(20);
    expect(displayWidth("")).toBe(0);
    expect(displayWidth("WEB-12")).toBe(6);
    expect(displayWidth("a".repeat(20))).toBe(20);
    expect(displayWidth("a".repeat(21))).toBe(21);
    expect(displayWidth("发布-3")).toBe(6);
    expect(displayWidth("任务看板重设计第四步")).toBe(20);
    expect(displayWidth("任务看板重设计第四步骤")).toBe(22);
    expect(displayWidth("ＡＢＣ")).toBe(6);
    expect(displayWidth("WEB-网站改版-1")).toBe(14);
    expect(displayWidth("WEB-网站改版第二阶段")).toBe(20);
    expect(displayWidth("WEB-网站改版第二阶段!")).toBe(21);
    expect(displayWidth("🚀")).toBe(2);
    expect(displayWidth("🚀".repeat(10))).toBe(20);
    expect(displayWidth("🚀".repeat(11))).toBe(22);
    expect(displayWidth(`${"a".repeat(19)}🟠`)).toBe(21);
    expect(displayWidth("😀abc")).toBe(5);
    expect(displayWidth("e\u0301")).toBe(1);
  });

  it("clips values wider than 20 columns with ellipsis without exceeding limit", () => {
    expect(clipDisplayWidth("WEB-12")).toBe("WEB-12");
    expect(clipDisplayWidth("a".repeat(20))).toBe("a".repeat(20));
    expect(clipDisplayWidth("a".repeat(21))).toBe(`${"a".repeat(19)}…`);
    expect(clipDisplayWidth("任务看板重设计第四步")).toBe("任务看板重设计第四步");
    expect(clipDisplayWidth("任务看板重设计第四步骤")).toBe("任务看板重设计第四…");
    expect(clipDisplayWidth("🚀".repeat(11))).toBe(`${"🚀".repeat(9)}…`);
    for (const sample of ["a".repeat(25), "任务看板重设计第四步骤", "🚀".repeat(11)]) {
      expect(displayWidth(clipDisplayWidth(sample))).toBeLessThanOrEqual(MAX_DISPLAY_COLUMNS);
    }
  });

  it("detects line breaks and control characters", () => {
    expect(hasInvalidDisplayChars("WEB-12")).toBe(false);
    expect(hasInvalidDisplayChars("WEB\n12")).toBe(true);
    expect(hasInvalidDisplayChars("WEB\r12")).toBe(true);
    expect(hasInvalidDisplayChars("WEB\u008512")).toBe(true);
    expect(hasInvalidDisplayChars("WEB\u202812")).toBe(true);
  });
});
