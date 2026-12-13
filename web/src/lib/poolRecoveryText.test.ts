import { describe, expect, it } from "vitest";
import {
  formatLocalRecoveryTime,
  formatPoolQuotaRecoveryText,
  sanitizeRouterRefusalMessage,
} from "./poolRecoveryText";

describe("poolRecoveryText", () => {
  it("formats local recovery time and localizes pool quota exhaustion", () => {
    const clearsAt = Date.UTC(2026, 11, 16, 3, 46, 43) / 1000;
    const expectedLocal = formatLocalRecoveryTime(clearsAt);

    const en = formatPoolQuotaRecoveryText({
      pool: "claude-gpt",
      clearsAt,
      recoveryAccount: "acc-early",
      lang: "en",
    });
    expect(en).toContain("claude-gpt");
    expect(en).toContain("quota is used up");
    expect(en).toContain(expectedLocal);
    expect(en).toContain("acc-early");

    const zh = formatPoolQuotaRecoveryText({
      pool: "claude-gpt",
      clearsAt,
      recoveryAccount: "acc-early",
      lang: "zh-CN",
    });
    expect(zh).toContain("claude-gpt");
    expect(zh).toContain("额度已用完");
    expect(zh).toContain(expectedLocal);
    expect(zh).toContain("acc-early");
  });

  it("sanitizes kit JSON, agrouter text, and legacy forbid:7d strings without leaking forbid", () => {
    const rawForbid = "agrouter: no AG account ready (acc-1:forbid:7d acc-2:forbid:7d)";
    const enForbid = sanitizeRouterRefusalMessage(rawForbid, "en");
    expect(enForbid).not.toBeNull();
    expect(enForbid?.toLowerCase()).toContain("quota is used up");
    expect(enForbid).not.toContain("forbid:7d");

    const zhForbid = sanitizeRouterRefusalMessage(rawForbid, "zh-CN");
    expect(zhForbid).toContain("额度已用完");
    expect(zhForbid).not.toContain("forbid:7d");

    const rawJson = `unexpected status 403 Forbidden: ${JSON.stringify({
      error: {
        code: "quota_exhausted",
        clears_at: 1797392803,
        refusal: {
          engine: "codex",
          pool: "claude-gpt-hds",
          clears_at: "2026-12-16T03:46:43Z",
          earliest_candidate: "acc-alpha",
          quota_windows: ["7d"],
        },
      },
    })}`;
    const parsed = sanitizeRouterRefusalMessage(rawJson, "zh-CN");
    expect(parsed).toContain("claude-gpt-hds");
    expect(parsed).toContain("acc-alpha");
    expect(parsed).toContain("恢复");
  });

  it("ignores non-quota refusals, guards overflow timestamps, and pairs earliest blocker", () => {
    expect(
      sanitizeRouterRefusalMessage(
        JSON.stringify({
          error: {
            code: "busy",
            refusal: {
              pool: "claude-gpt",
              reason: "busy",
              clears_at: "2026-12-16T03:46:43Z",
              earliest_candidate: "acc-busy",
            },
          },
        }),
        "en",
      ),
    ).toBeNull();

    const overflow = sanitizeRouterRefusalMessage(
      JSON.stringify({
        error: {
          code: "quota_exhausted",
          refusal: { pool: "claude-gpt", quota_windows: ["7d"], clears_at: "1e100" },
        },
      }),
      "en",
    );
    expect(overflow).not.toContain("NaN");
    expect(overflow?.toLowerCase()).toContain("recovery time unavailable");

    const unsorted = sanitizeRouterRefusalMessage(
      JSON.stringify({
        error: {
          code: "quota_exhausted",
          refusal: {
            pool: "claude-gpt",
            quota_windows: ["7d"],
            blockers: [
              { candidate: "later-acc", clears_at: "2026-12-17T03:46:43Z" },
              { candidate: "earlier-acc", clears_at: "2026-12-16T03:46:43Z" },
            ],
          },
        },
      }),
      "en",
    );
    expect(unsorted).toContain(formatLocalRecoveryTime(Date.UTC(2026, 11, 16, 3, 46, 43) / 1000));
    expect(unsorted).toContain("earlier-acc");
    expect(unsorted).not.toContain("later-acc");

    // Browser timezone conversion works for qualified pool names like codex:provider/model,
    // ignores "agrouter: upstream busy", and omits mismatched blocker accounts.
    const utcIso = "2026-12-16T03:46:43Z";
    const expectedLocal = formatLocalRecoveryTime(Date.parse(utcIso) / 1000);
    const qualified = sanitizeRouterRefusalMessage(
      `Pool codex:provider/model quota is used up; recovers 2026-12-16 11:46 (${utcIso}, acc-q).`,
      "zh-CN",
    );
    expect(qualified).toContain("codex:provider/model");
    expect(qualified).toContain(expectedLocal);
    expect(qualified).toContain("acc-q");

    expect(
      sanitizeRouterRefusalMessage(
        JSON.stringify({
          error: {
            code: "busy",
            message: "agrouter: upstream busy",
            refusal: { pool: "p0", reason: "busy" },
          },
        }),
        "en",
      ),
    ).toBeNull();

    const mismatched = sanitizeRouterRefusalMessage(
      JSON.stringify({
        error: {
          code: "quota_exhausted",
          refusal: {
            pool: "claude-gpt",
            quota_windows: ["7d"],
            clears_at: "2026-12-15T03:46:43Z",
            blockers: [{ candidate: "later-acc", clears_at: "2026-12-16T03:46:43Z" }],
          },
        },
      }),
      "en",
    );
    expect(mismatched).not.toContain("later-acc");
  });
});
