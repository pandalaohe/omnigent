import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import { ChoiceCandidateCheck } from "./ChoiceCandidateCheck";
import { EMPTY_CHOICE, type ChoiceCandidatePreview } from "./sessionChoiceData";
import type * as ChoiceData from "./sessionChoiceData";

const mockState = vi.hoisted(() => ({
  language: "en" as "en" | "zh-CN",
  request: vi.fn(),
}));

vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return mockState.language;
  },
}));

vi.mock("./sessionChoiceData", async (original) => ({
  ...(await original<typeof ChoiceData>()),
  choiceRequest: mockState.request,
}));

afterEach(() => {
  cleanup();
  mockState.request.mockReset();
});

function makeProps() {
  const document = {
    ...structuredClone(EMPTY_CHOICE),
    schemaVersion: 2 as const,
    hosts: {
      "host-0": {
        work: [
          [
            {
              links: [{ agent: "agent-0", model: "claude-opus-4-6" }],
            },
          ],
        ],
      },
    },
    limitRules: [{ id: "base", agent: "agent-0", maxRunning: 3 }],
  };
  return {
    document,
    host: "host-0",
    revision: "saved-0",
    hosts: [{ host_id: "host-0", name: "Workstation" }] as Host[],
    agents: [{ id: "agent-0", name: "agent-0", display_name: "Agent 0", harness: "claude_code" }],
  };
}

describe("ChoiceCandidateCheck pool quota recovery localization", () => {
  it("renders quota used up and local recovery time in English and zh-CN", async () => {
    const clearsAt = Date.UTC(2026, 11, 16, 3, 46, 43) / 1000;
    const baseProps = makeProps();
    const previewResult: ChoiceCandidatePreview = {
      mode: "candidate",
      candidate: { agent_id: "agent-0", host_id: "host-0", model: "claude-opus-4-6" },
      policyActive: true,
      configuredInTiers: true,
      admission: false,
      savedRevision: "saved-0",
      draftFingerprint: "draft-0",
      effectiveLimits: {
        maxRunning: {
          defined: true,
          value: 2,
          runningCount: 0,
          sourceRuleId: null,
          specificity: 1,
          scope: { agent: "agent-0" },
          bindingRules: [],
        },
      },
      legacyChecks: { pool: "claude-gpt", limits: null, linkMaxRunning: null },
      check: {
        state: "blocked",
        reason: "pool_unavailable",
        pool: "claude-gpt",
        clearsAt,
        recoveryAccount: "acc-1",
        message: "Pool claude-gpt quota is used up; recovers 2026-12-16 11:46 (acc-1).",
      },
    };
    mockState.request.mockResolvedValue(previewResult);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    mockState.language = "en";
    const enView = render(
      <QueryClientProvider client={queryClient}>
        <ChoiceCandidateCheck {...baseProps} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByText("Check a combination"));
    fireEvent.change(screen.getByRole("combobox", { name: "Preview agent" }), {
      target: { value: "agent-0" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Check draft" }));
    const enStatus = await screen.findByText(/claude-gpt/);
    expect(enStatus.textContent?.toLowerCase()).toContain("quota is used up");
    expect(enStatus.textContent?.toLowerCase()).toContain("recovers");
    expect(enStatus.textContent).not.toContain("agrouter-exhausted");
    enView.unmount();

    mockState.language = "zh-CN";
    render(
      <QueryClientProvider client={queryClient}>
        <ChoiceCandidateCheck {...baseProps} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByText("Check a combination"));
    fireEvent.change(screen.getByRole("combobox", { name: "Preview agent" }), {
      target: { value: "agent-0" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Check draft" }));
    const zhStatus = await screen.findByText(/claude-gpt/);
    expect(zhStatus.textContent).toContain("额度已用完");
    expect(zhStatus.textContent).toContain("恢复");
    expect(zhStatus.textContent).not.toContain("agrouter-exhausted");
  });

  it("renders non-quota busy message verbatim instead of quota wording", async () => {
    const clearsAt = Date.UTC(2026, 11, 18, 6, 9, 34) / 1000;
    const baseProps = makeProps();
    const previewResult: ChoiceCandidatePreview = {
      mode: "candidate",
      candidate: { agent_id: "agent-0", host_id: "host-0", model: "claude-opus-4-6" },
      policyActive: true,
      configuredInTiers: true,
      admission: false,
      savedRevision: "saved-0",
      draftFingerprint: "draft-0",
      effectiveLimits: {
        maxRunning: {
          defined: true,
          value: 2,
          runningCount: 0,
          sourceRuleId: null,
          specificity: 1,
          scope: { agent: "agent-0" },
          bindingRules: [],
        },
      },
      legacyChecks: { pool: "codex", limits: null, linkMaxRunning: null },
      check: {
        state: "blocked",
        reason: "pool_unavailable",
        pool: "codex",
        clearsAt,
        recoveryAccount: "route-a",
        message: "Upstream codex busy; retry at 2026-12-18 14:09 (2026-12-18T06:09:34Z, route-a).",
      },
    };
    mockState.request.mockResolvedValue(previewResult);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    mockState.language = "zh-CN";
    render(
      <QueryClientProvider client={queryClient}>
        <ChoiceCandidateCheck {...baseProps} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByText("Check a combination"));
    fireEvent.change(screen.getByRole("combobox", { name: "Preview agent" }), {
      target: { value: "agent-0" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Check draft" }));
    const status = await screen.findByText(/Upstream codex busy/);
    expect(status.textContent).toContain("Upstream codex busy; retry at");
    expect(status.textContent).not.toContain("额度已用完");
    expect(status.textContent?.toLowerCase()).not.toContain("quota is used up");
  });
});
