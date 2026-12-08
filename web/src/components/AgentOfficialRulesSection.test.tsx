import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import {
  AgentOfficialRulesSection,
  OFFICIAL_RULES_MAX_CHARS,
} from "@/components/AgentOfficialRulesSection";
import { cleanAgentControlsDocument, type AgentControlsDocument } from "@/lib/agentControlsApi";

function harnessUpdater() {
  let doc: AgentControlsDocument = {
    version: 1,
    agents: { "claude-native": { allow_terminals: false } },
  };
  const update = vi.fn(async (updater: (next: AgentControlsDocument) => AgentControlsDocument) => {
    doc = cleanAgentControlsDocument(updater(structuredClone(doc)));
  });
  return { update, current: () => doc };
}

describe("AgentOfficialRulesSection", () => {
  it("saves Claude auto-mode lists one rule per line beside the agent's other settings", async () => {
    const { update, current } = harnessUpdater();
    render(
      <AgentOfficialRulesSection
        harness="claude-native"
        kind="claude_auto_mode"
        official={undefined}
        onUpdateDocument={update}
      />,
    );
    expect(screen.getByText(/built-in rules stay in effect/)).toBeInTheDocument();
    expect(screen.getByText(/next launch or resume/)).toBeInTheDocument();
    const save = screen.getByTestId("agent-official-rules-save");
    expect(save).toBeDisabled();

    await userEvent.type(
      screen.getByLabelText("Trusted environment"),
      "Source control: git.example.com/team{enter}{enter}  Bucket s3://example-artifacts  ",
    );
    await userEvent.type(screen.getByLabelText("Always block"), "Never publish packages");
    await userEvent.click(save);

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(current().agents?.["claude-native"]).toEqual({
      allow_terminals: false,
      official: {
        auto_mode: {
          environment: ["Source control: git.example.com/team", "Bucket s3://example-artifacts"],
          hard_deny: ["Never publish packages"],
        },
      },
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Saved");
  });

  it("clears a saved Codex policy back to Codex's built-in one", async () => {
    const { update, current } = harnessUpdater();
    render(
      <AgentOfficialRulesSection
        harness="codex-native"
        kind="codex_auto_review"
        official={{ auto_review_policy: "# Policy\nAllow pushes." }}
        onUpdateDocument={update}
      />,
    );
    expect(screen.getByText(/replaces Codex's built-in review policy/)).toBeInTheDocument();
    expect(screen.getByLabelText("Review policy")).toHaveValue("# Policy\nAllow pushes.");
    await userEvent.click(screen.getByTestId("agent-official-rules-clear"));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(current().agents?.["codex-native"]).toBeUndefined();
    expect(screen.getByLabelText("Review policy")).toHaveValue("");
    expect(await screen.findByRole("status")).toHaveTextContent("Cleared");
  });

  it("refuses a policy over the server limit before saving", async () => {
    const { update } = harnessUpdater();
    render(
      <AgentOfficialRulesSection
        harness="codex-native"
        kind="codex_auto_review"
        official={undefined}
        onUpdateDocument={update}
      />,
    );
    const policy = screen.getByLabelText("Review policy");
    await userEvent.click(policy);
    await userEvent.paste("x".repeat(OFFICIAL_RULES_MAX_CHARS + 1));
    expect(screen.getByTestId("agent-official-rules-count")).toHaveTextContent("Too long");
    expect(screen.getByTestId("agent-official-rules-save")).toBeDisabled();
    expect(update).not.toHaveBeenCalled();
  });

  it("counts characters the way the server does", async () => {
    const { update } = harnessUpdater();
    render(
      <AgentOfficialRulesSection
        harness="claude-native"
        kind="claude_auto_mode"
        official={undefined}
        onUpdateDocument={update}
      />,
    );
    // Five valid entries of 410 characters (emoji are two UTF-16 units each); duplicates count once.
    await userEvent.click(screen.getByLabelText("Trusted environment"));
    await userEvent.paste(
      Array.from({ length: 5 }, (_, n) => `${n}${"😀".repeat(409)}`).join("\n"),
    );
    await userEvent.click(screen.getByLabelText("Allow"));
    await userEvent.paste("same rule\nsame rule");
    expect(screen.getByTestId("agent-official-rules-count")).toHaveTextContent(
      `2059 / ${OFFICIAL_RULES_MAX_CHARS}`,
    );
    expect(screen.getByTestId("agent-official-rules-save")).toBeEnabled();
  });

  it("shows a server refusal as an alert", async () => {
    const update = vi.fn(async () => {
      throw new Error("agent_controls exceeds the 16 KiB limit");
    });
    render(
      <AgentOfficialRulesSection
        harness="codex-native"
        kind="codex_auto_review"
        official={undefined}
        onUpdateDocument={update}
      />,
    );
    await userEvent.type(screen.getByLabelText("Review policy"), "Allow pushes.");
    await userEvent.click(screen.getByTestId("agent-official-rules-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("16 KiB");
  });
});
