import { describe, expect, it } from "vitest";
import {
  ROUTER_QUOTA_EXHAUSTED_CODE,
  ROUTER_REFUSED_CODE,
  ROUTER_UPSTREAM_BUSY_CODE,
  formatBlockedPoolMessage,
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

    expect(ROUTER_UPSTREAM_BUSY_CODE).toBe("router_upstream_busy");
    expect(ROUTER_REFUSED_CODE).toBe("router_refused");

    const realBusyWithUrl =
      JSON.stringify({
        error: {
          code: "inference_hook_denied",
          relay_code: "busy",
          clears_at: "2026-12-18T06:09:34Z",
          message:
            "[codex-relay-refused:busy clears_at=2026-12-18T06:09:34Z] " +
            "cxrouter: cx/codex: upstream unhealthy or busy (route-a). " +
            "Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
          refusal: {
            pool: "codex",
            reason: "health",
            clears_at: "2026-12-18T06:09:34Z",
            earliest_candidate: "route-a",
          },
        },
      }) + ", url: https://api.example.test/v1/responses";
    expect(sanitizeRouterRefusalMessage(realBusyWithUrl, "en")).toBeNull();
    expect(sanitizeRouterRefusalMessage(realBusyWithUrl, "zh-CN")).toBeNull();

    expect(
      sanitizeRouterRefusalMessage(
        "[codex-relay-refused:busy clears_at=2026-12-18T06:09:34Z] " +
          "cxrouter: cx/codex: upstream unhealthy or busy (route-a). " +
          "Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
        "en",
      ),
    ).toBeNull();

    for (const reason of ["cooldown", "auth", "login", "route_missing", "version"]) {
      expect(
        sanitizeRouterRefusalMessage(
          JSON.stringify({
            error: {
              code: "inference_hook_denied",
              relay_code: reason,
              refusal: { pool: "codex", reason, clears_at: "2026-12-18T06:09:34Z" },
            },
          }),
          "en",
        ),
      ).toBeNull();
    }

    const quotaCooldown = sanitizeRouterRefusalMessage(
      JSON.stringify({
        error: {
          code: "inference_hook_denied",
          relay_code: "exhausted",
          refusal: {
            pool: "codex",
            reason: "quota_cooldown",
            clears_at: "2026-12-18T06:09:34Z",
            earliest_candidate: "route-a",
          },
        },
      }),
      "en",
    );
    expect(quotaCooldown).toContain("Pool codex quota is used up");
    expect(ROUTER_QUOTA_EXHAUSTED_CODE).toBe("router_quota_exhausted");

    // Quoted prose carrying markers or JSON payloads must not parse as router refusals.
    expect(
      sanitizeRouterRefusalMessage(
        "cxrouter: cx/codex: login required, quota used up for routing. Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
        "en",
      ),
    ).toBeNull();
    expect(
      sanitizeRouterRefusalMessage(
        'User quoted: {"error": {"refusal": {"pool": "codex", "reason": "quota_exhausted"}}}',
        "en",
      ),
    ).toBeNull();
    expect(
      sanitizeRouterRefusalMessage(
        "Docs follow:\ncxrouter: cx/codex: quota used up for routing. Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
        "en",
      ),
    ).toBeNull();
    expect(
      sanitizeRouterRefusalMessage(
        "An example; cxrouter: cx/codex: quota used up for routing. Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
        "en",
      ),
    ).toBeNull();

    // Genuine ACP stderr envelopes (single-line or pipe-delimited with optional harness log suffix) parse cleanly.
    expect(
      sanitizeRouterRefusalMessage(
        "Antigravity ACP stderr: agrouter: ag/acc-alpha: quota used up for routing. Earliest expected recovery: acc-alpha at 14:09 (2026-12-18T06:09:34Z)",
        "en",
      ),
    ).toContain("Pool acc-alpha quota is used up");
    expect(
      sanitizeRouterRefusalMessage(
        "ACP startup failed; AG ACP stderr: Initializing | agrouter: ag/acc-alpha: quota used up for routing. Earliest expected recovery: acc-alpha at 14:09 (2026-12-18T06:09:34Z) (harness log: /tmp/ag.log)",
        "en",
      ),
    ).toContain("Pool acc-alpha quota is used up");

    // Quota mixed with an inactive blocker label (e.g. disabled) remains sanitized quota text.
    const quotaWithDisabledPlain = sanitizeRouterRefusalMessage(
      "cxrouter: cx/codex: quota used up for routing, disabled by configuration or account state. Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
      "en",
    );
    expect(quotaWithDisabledPlain).toContain("Pool codex quota is used up");
    const quotaWithDisabledJson = sanitizeRouterRefusalMessage(
      JSON.stringify({
        error: {
          code: "inference_hook_denied",
          message:
            "cxrouter: cx/codex: quota used up for routing, disabled by configuration or account state. Earliest expected recovery: route-a at 14:09 (2026-12-18T06:09:34Z)",
          refusal: {
            pool: "codex",
            reason: "mixed",
            clears_at: "2026-12-18T06:09:34Z",
            blockers: [
              { candidate: "route-a", reason: "quota_exhausted" },
              { candidate: "route-b", reason: "disabled" },
            ],
          },
        },
      }),
      "en",
    );
    expect(quotaWithDisabledJson).toContain("Pool codex quota is used up");
    expect(
      sanitizeRouterRefusalMessage(
        JSON.stringify({
          error: {
            code: "inference_hook_denied",
            message: "Docs follow:\ncxrouter: cx/codex: quota used up for routing.",
          },
        }),
        "en",
      ),
    ).toBeNull();

    // Blocked pool formatter keeps busy/auth messages verbatim and localizes confirmed quota.
    expect(
      formatBlockedPoolMessage({
        reason: "pool_unavailable",
        pool: "codex",
        clearsAt: 1797574174,
        recoveryAccount: "route-a",
        message: "Upstream codex busy; retry at 2026-12-18 14:09 (2026-12-18T06:09:34Z, route-a).",
        lang: "zh-CN",
      }),
    ).toBe("Upstream codex busy; retry at 2026-12-18 14:09 (2026-12-18T06:09:34Z, route-a).");
    expect(
      formatBlockedPoolMessage({
        reason: "pool_unavailable",
        pool: "claude-gpt",
        clearsAt: 1797392803,
        recoveryAccount: "acc-1",
        message: "Pool claude-gpt quota is used up; recovers 2026-12-16 11:46 (acc-1).",
        lang: "zh-CN",
      }),
    ).toContain("可用额度已用完");
  });
});
