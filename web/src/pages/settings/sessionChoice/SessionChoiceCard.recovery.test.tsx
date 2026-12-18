import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SessionChoiceCard } from "./SessionChoiceCard";

const mockState = vi.hoisted(() => ({
  language: "en" as "en" | "zh-CN",
}));

vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return mockState.language;
  },
}));

afterEach(cleanup);

describe("SessionChoiceCard skipped pool recovery", () => {
  it("renders skipped pool recovery time in English and zh-CN", () => {
    const clearsAt = Date.UTC(2026, 11, 16, 3, 46, 43) / 1000;
    const labels = {
      "omnigent.session_choice": JSON.stringify({
        agent: "agent-1",
        model: "gemini-2.5-pro",
        pool: "gemini",
        work_type: "work",
        reason: "First tier picked gemini.",
        skipped: [
          {
            link: { agent: "agent-0", model: "claude-opus-4-6" },
            why: "pool_unavailable",
            until: Date.UTC(2026, 11, 13, 10, 0, 0) / 1000,
            clears_at: clearsAt,
            pool: "claude-gpt",
            recoveryAccount: "acc-1",
            message: "Pool claude-gpt quota is used up; recovers 2026-12-16 11:46 (acc-1).",
          },
        ],
      }),
    };

    mockState.language = "en";
    const enView = render(<SessionChoiceCard labels={labels} agentName="Gemini agent" />);
    fireEvent.click(screen.getByRole("button"));
    const enText = document.body.textContent ?? "";
    expect(enText).toContain("claude-gpt");
    expect(enText.toLowerCase()).toContain("quota is used up");
    expect(enText.toLowerCase()).toContain("recovers");
    enView.unmount();

    mockState.language = "zh-CN";
    render(<SessionChoiceCard labels={labels} agentName="Gemini agent" />);
    fireEvent.click(screen.getByRole("button"));
    const zhText = document.body.textContent ?? "";
    expect(zhText).toContain("claude-gpt");
    expect(zhText).toContain("可用额度已用完");
    expect(zhText).toContain("恢复");
  });

  it("keeps non-quota busy messages verbatim instead of replacing with quota wording", () => {
    const clearsAt = Date.UTC(2026, 11, 18, 6, 9, 34) / 1000;
    const labels = {
      "omnigent.session_choice": JSON.stringify({
        agent: "agent-1",
        model: "gpt-5.4",
        pool: "codex",
        work_type: "work",
        reason: "Selected alternate pool.",
        skipped: [
          {
            link: { agent: "agent-0", model: "gpt-5.4" },
            why: "pool_unavailable",
            until: clearsAt,
            clears_at: clearsAt,
            pool: "codex",
            recoveryAccount: "route-a",
            message:
              "Upstream codex busy; retry at 2026-12-18 14:09 (2026-12-18T06:09:34Z, route-a).",
          },
        ],
      }),
    };

    mockState.language = "zh-CN";
    render(<SessionChoiceCard labels={labels} agentName="Codex agent" />);
    fireEvent.click(screen.getByRole("button"));
    const zhText = document.body.textContent ?? "";
    expect(zhText).toContain("Upstream codex busy; retry at");
    expect(zhText).not.toContain("可用额度已用完");
    expect(zhText.toLowerCase()).not.toContain("quota is used up");
  });

  it("displays effort and effortSource, or Not used when omitted via allowlist", () => {
    render(
      <SessionChoiceCard
        labels={{
          "omnigent.session_choice": JSON.stringify({
            agent: "agent-1",
            model: "gpt-5.4",
            effort: "high",
            effortSource: "link",
            work_type: "work",
            reason: "Selected by link.",
          }),
        }}
        agentName="Codex agent"
      />,
    );
    fireEvent.click(screen.getByRole("button"));
    expect(document.body.textContent ?? "").toContain("high (link)");
    cleanup();

    render(
      <SessionChoiceCard
        labels={{
          "omnigent.session_choice": JSON.stringify({
            agent: "agent-ag",
            model: "gemini-pro-orchestrator-neon",
            effortSource: "allowlist",
            work_type: "work",
            reason: "Selected without effort.",
          }),
        }}
        agentName="AG O"
      />,
    );
    fireEvent.click(screen.getByRole("button"));
    expect(document.body.textContent ?? "").toContain("Not used (allowlist)");
  });
});
