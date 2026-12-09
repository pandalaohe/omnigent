import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  CLAUDE_AUTO_MODE_LISTS,
  type AgentControlsDocument,
  type ClaudeAutoModeList,
  type OfficialRules,
  type OfficialRulesKind,
} from "@/lib/agentControlsApi";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";

/** Server limit per agent, in characters (`MAX_OFFICIAL_CHARS`). */
export const OFFICIAL_RULES_MAX_CHARS = 4000;

const LIST_TEXT: Record<
  ClaudeAutoModeList,
  { label: Parameters<typeof interfaceText>[0]; hint: Parameters<typeof interfaceText>[0] }
> = {
  environment: {
    label: "agentOfficialRulesEnvironment",
    hint: "agentOfficialRulesEnvironmentHint",
  },
  allow: { label: "agentOfficialRulesAllow", hint: "agentOfficialRulesAllowHint" },
  soft_deny: { label: "agentOfficialRulesSoftDeny", hint: "agentOfficialRulesSoftDenyHint" },
  hard_deny: { label: "agentOfficialRulesHardDeny", hint: "agentOfficialRulesHardDenyHint" },
};

type Drafts = Record<ClaudeAutoModeList, string> & { policy: string };

function draftsFrom(official: OfficialRules | undefined): Drafts {
  const lists = Object.fromEntries(
    CLAUDE_AUTO_MODE_LISTS.map((name) => [name, (official?.auto_mode?.[name] ?? []).join("\n")]),
  ) as Record<ClaudeAutoModeList, string>;
  return { ...lists, policy: official?.auto_review_policy ?? "" };
}

// Trimmed, non-empty and de-duplicated, as the server stores them.
function linesOf(text: string): string[] {
  return [
    ...new Set(
      text
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  ];
}

// Unicode code points, the unit the server's limit counts.
function codePoints(text: string): number {
  return [...text].length;
}

function officialFrom(kind: OfficialRulesKind, drafts: Drafts): OfficialRules | undefined {
  if (kind === "codex_auto_review") {
    const policy = drafts.policy.trim();
    return policy ? { auto_review_policy: policy } : undefined;
  }
  const autoMode: OfficialRules["auto_mode"] = {};
  for (const name of CLAUDE_AUTO_MODE_LISTS) {
    const entries = linesOf(drafts[name]);
    if (entries.length > 0) autoMode[name] = entries;
  }
  return Object.keys(autoMode).length > 0 ? { auto_mode: autoMode } : undefined;
}

function charCount(kind: OfficialRulesKind, drafts: Drafts): number {
  if (kind === "codex_auto_review") return codePoints(drafts.policy.trim());
  return CLAUDE_AUTO_MODE_LISTS.reduce(
    (total, name) => total + codePoints(linesOf(drafts[name]).join("")),
    0,
  );
}

export interface AgentOfficialRulesSectionProps {
  harness: string;
  kind: OfficialRulesKind;
  official: OfficialRules | undefined;
  onUpdateDocument: (
    updater: (doc: AgentControlsDocument) => AgentControlsDocument,
  ) => Promise<void>;
}

/**
 * Pass-through text for the vendor's own auto mode: Claude Code `autoMode` lists or the
 * Codex `auto_review.policy`. Saved in `agent_controls`; the runner applies it at launch.
 */
export function AgentOfficialRulesSection({
  harness,
  kind,
  official,
  onUpdateDocument,
}: AgentOfficialRulesSectionProps) {
  const headingId = useId();
  const fieldId = useId();
  const [drafts, setDrafts] = useState<Drafts>(() => draftsFrom(official));
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<{ kind: "saved" | "error"; text: string } | null>(null);

  // Keyed by content: a refetch with the same rules must not discard what is being typed.
  const savedKey = JSON.stringify(officialFrom(kind, draftsFrom(official)) ?? null);
  useEffect(() => {
    setDrafts(draftsFrom(official));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- savedKey stands for official
  }, [savedKey]);

  const count = charCount(kind, drafts);
  const tooLong = count > OFFICIAL_RULES_MAX_CHARS;
  const dirty = JSON.stringify(officialFrom(kind, drafts) ?? null) !== savedKey;
  const hasSaved = savedKey !== "null";

  const save = async (next: OfficialRules | undefined) => {
    setSaving(true);
    setStatus(null);
    try {
      await onUpdateDocument((doc) => {
        doc.agents ??= {};
        const agent = { ...(doc.agents[harness] ?? {}) };
        if (next) agent.official = next;
        else delete agent.official;
        doc.agents[harness] = agent;
        return doc;
      });
      if (!next) setDrafts(draftsFrom(undefined));
      setStatus({
        kind: "saved",
        text: interfaceText(next ? "agentOfficialRulesSaved" : "agentOfficialRulesCleared"),
      });
    } catch (error) {
      setStatus({ kind: "error", text: error instanceof Error ? error.message : String(error) });
    } finally {
      setSaving(false);
    }
  };

  const field = (name: ClaudeAutoModeList | "policy", label: string, hint?: string) => (
    <div key={name} className="flex flex-col gap-1">
      <div className="flex flex-wrap items-baseline gap-x-2">
        <label htmlFor={`${fieldId}-${name}`} className="text-xs font-medium text-foreground">
          {label}
        </label>
        {hint && <span className="text-xs text-muted-foreground">{hint}</span>}
      </div>
      <Textarea
        id={`${fieldId}-${name}`}
        value={drafts[name]}
        disabled={saving}
        rows={name === "policy" ? 6 : 2}
        className="max-h-60 font-mono text-xs"
        aria-invalid={tooLong || undefined}
        onChange={(event) => setDrafts((prev) => ({ ...prev, [name]: event.target.value }))}
        data-testid={`agent-official-rules-${name}`}
      />
    </div>
  );

  return (
    <section
      aria-labelledby={headingId}
      className="flex flex-col gap-2.5 rounded-xl border border-border bg-card/50 p-3"
      data-testid="agent-official-rules"
    >
      <div className="flex flex-col gap-1">
        <h3 id={headingId} className="text-ui font-medium text-foreground">
          {interfaceText("agentOfficialRulesTitle")}
        </h3>
        <p className="text-xs text-muted-foreground">
          {interfaceText(
            kind === "codex_auto_review"
              ? "agentOfficialRulesCodexHint"
              : "agentOfficialRulesClaudeHint",
          )}
        </p>
        <p className="text-xs text-muted-foreground">
          {interfaceText("agentOfficialRulesNextLaunch")}
        </p>
      </div>
      {kind === "codex_auto_review"
        ? field("policy", interfaceText("agentOfficialRulesPolicy"))
        : CLAUDE_AUTO_MODE_LISTS.map((name) =>
            field(name, interfaceText(LIST_TEXT[name].label), interfaceText(LIST_TEXT[name].hint)),
          )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span
          className={cn("text-xs", tooLong ? "text-destructive" : "text-muted-foreground")}
          data-testid="agent-official-rules-count"
        >
          {tooLong
            ? interfaceText("agentOfficialRulesTooLong", { max: OFFICIAL_RULES_MAX_CHARS })
            : interfaceText("agentOfficialRulesCount", {
                count,
                max: OFFICIAL_RULES_MAX_CHARS,
              })}
        </span>
        <div className="flex items-center gap-2">
          {hasSaved && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={saving}
              onClick={() => void save(undefined)}
              data-testid="agent-official-rules-clear"
            >
              {interfaceText("agentOfficialRulesClear")}
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={saving || tooLong || !dirty}
            onClick={() => void save(officialFrom(kind, drafts))}
            data-testid="agent-official-rules-save"
          >
            {interfaceText("agentOfficialRulesSave")}
          </Button>
        </div>
      </div>
      {status && (
        <p
          role={status.kind === "error" ? "alert" : "status"}
          className={cn(
            "text-xs",
            status.kind === "error" ? "text-destructive" : "text-muted-foreground",
          )}
          data-testid="agent-official-rules-status"
        >
          {status.text}
        </p>
      )}
    </section>
  );
}
