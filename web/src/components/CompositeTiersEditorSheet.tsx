import { useState } from "react";
import { PlusIcon, RotateCcwIcon, Trash2Icon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  cleanAgentControlsDocument,
  type AgentControlsDocument,
  type CompositeTierSpec,
} from "@/lib/agentControlsApi";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";

const SUPPORTED_AGENT_LABELS: { id: string; label: string }[] = [
  { id: "antigravity-native", label: "AG" },
  { id: "pi-native", label: "Pi" },
];

function slugifyTierId(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
  return /^[a-z]/.test(slug) ? slug : `tier-${slug || "custom"}`;
}

export interface CompositeTiersEditorSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  tiers: Record<string, CompositeTierSpec>;
  document: AgentControlsDocument;
  onSaveDocument: (next: AgentControlsDocument) => Promise<void>;
}

export function CompositeTiersEditorSheet({
  open,
  onOpenChange,
  tiers,
  document,
  onSaveDocument,
}: CompositeTiersEditorSheetProps) {
  const mobile = useIsMobileViewport();
  const [newName, setNewName] = useState("");
  const [labelDrafts, setLabelDrafts] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<{ kind: "saved" | "error"; text: string } | null>(null);

  const tierList = Object.values(tiers);
  const userTierCount = tierList.filter((tier) => !tier.builtin).length;

  const commit = async (updater: (doc: AgentControlsDocument) => AgentControlsDocument) => {
    setSaving(true);
    setStatus(null);
    try {
      const next = cleanAgentControlsDocument(updater(structuredClone(document)));
      await onSaveDocument(next);
      setStatus({ kind: "saved", text: interfaceText("agentControlsSaved") });
    } catch (error) {
      setStatus({
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setSaving(false);
    }
  };

  const updateTier = (tierId: string, patch: { label?: string; agents?: "all" | string[] }) =>
    commit((doc) => {
      doc.tiers ??= {};
      const current = doc.tiers[tierId] ?? {};
      doc.tiers[tierId] = {
        ...current,
        answerer: "rules",
        ...patch,
      };
      return doc;
    });

  const omitKey = <T,>(record: Record<string, T>, key: string): Record<string, T> =>
    Object.fromEntries(Object.entries(record).filter(([k]) => k !== key));

  const deleteTier = (tierId: string) =>
    commit((doc) => {
      if (doc.tiers) doc.tiers = omitKey(doc.tiers, tierId);
      if (doc.agents) {
        for (const cfg of Object.values(doc.agents)) {
          if (cfg?.permission?.entries) {
            cfg.permission.entries = omitKey(cfg.permission.entries, tierId);
          }
          if (cfg?.permission?.hidden) {
            cfg.permission.hidden = cfg.permission.hidden.filter((item) => item !== tierId);
          }
        }
      }
      return doc;
    });

  const addTier = async () => {
    const trimmed = newName.trim();
    if (!trimmed) return;
    let id = slugifyTierId(trimmed);
    let suffix = 2;
    while (id in tiers) {
      id = `${slugifyTierId(trimmed)}-${suffix}`;
      suffix += 1;
    }
    await commit((doc) => {
      doc.tiers ??= {};
      doc.tiers[id] = { label: trimmed, answerer: "rules", agents: "all" };
      return doc;
    });
    setNewName("");
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="composite-tiers-editor-sheet"
        className={cn(
          "flex flex-col gap-4 overflow-hidden p-5",
          mobile
            ? "top-auto right-0 bottom-0 left-0 max-h-[85vh] w-full max-w-none translate-x-0 translate-y-0 rounded-t-2xl rounded-b-none"
            : "top-0 right-0 bottom-0 left-auto h-full max-h-none w-full max-w-lg translate-x-0 translate-y-0 rounded-l-2xl rounded-r-none",
        )}
      >
        <DialogHeader className="shrink-0 pr-8">
          <DialogTitle>{interfaceText("agentControlsTiersSheetTitle")}</DialogTitle>
          <DialogDescription className="text-xs">
            {interfaceText("agentControlsLiveSessionNote")}
          </DialogDescription>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pr-1 [scrollbar-width:thin]">
          {tierList.map((tier) => {
            const draft = labelDrafts[tier.id] ?? tier.label;
            const allAgents = tier.agents === "all";
            const selectedAgents = Array.isArray(tier.agents) ? tier.agents : [];
            const isCustomizedBuiltin = tier.builtin && Boolean(document.tiers?.[tier.id]);
            return (
              <div
                key={tier.id}
                className="flex flex-col gap-2.5 rounded-xl border border-border bg-card/50 p-3"
                data-testid={`composite-tier-row-${tier.id}`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-1 items-center gap-1.5">
                    <Input
                      aria-label={`${interfaceText("agentControlsTierName")}: ${tier.label}`}
                      value={draft}
                      disabled={saving}
                      onChange={(event) =>
                        setLabelDrafts((prev) => ({ ...prev, [tier.id]: event.target.value }))
                      }
                      onBlur={() => {
                        const trimmed = draft.trim();
                        if (trimmed && trimmed !== tier.label) {
                          void updateTier(tier.id, { label: trimmed });
                        }
                      }}
                    />
                  </div>
                  {tier.builtin ? (
                    isCustomizedBuiltin && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="size-8 shrink-0"
                        disabled={saving}
                        aria-label={`${interfaceText("agentControlsResetRow")}: ${tier.label}`}
                        title={interfaceText("agentControlsResetRow")}
                        onClick={() => void deleteTier(tier.id)}
                      >
                        <RotateCcwIcon className="size-3.5" aria-hidden />
                      </Button>
                    )
                  ) : (
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-8 shrink-0 text-destructive"
                      disabled={saving}
                      aria-label={`${interfaceText("agentControlsDeleteTier")}: ${tier.label}`}
                      title={interfaceText("agentControlsDeleteTier")}
                      onClick={() => void deleteTier(tier.id)}
                    >
                      <Trash2Icon className="size-3.5" aria-hidden />
                    </Button>
                  )}
                </div>

                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="text-muted-foreground">
                    {interfaceText("agentControlsAnswersPrompts")}
                  </span>
                  <span className="font-medium text-foreground">
                    {interfaceText("agentControlsAnswererRules")}
                  </span>
                </div>

                <div className="flex flex-col gap-1.5">
                  <label className="flex items-center justify-between gap-2 text-xs">
                    <span className="text-muted-foreground">
                      {interfaceText("agentControlsAllSupportedAgents")}
                    </span>
                    <Switch
                      aria-label={`${interfaceText("agentControlsAllSupportedAgents")}: ${tier.label}`}
                      checked={allAgents}
                      disabled={saving}
                      onCheckedChange={(checked) =>
                        void updateTier(tier.id, {
                          agents: checked ? "all" : SUPPORTED_AGENT_LABELS.map((item) => item.id),
                        })
                      }
                    />
                  </label>
                  {!allAgents && (
                    <div className="flex flex-wrap gap-3 pt-1">
                      {SUPPORTED_AGENT_LABELS.filter((agentItem) =>
                        tier.supported_agents.includes(agentItem.id),
                      ).map((agentItem) => {
                        const checked = selectedAgents.includes(agentItem.id);
                        return (
                          <label
                            key={agentItem.id}
                            className="flex items-center gap-1.5 text-xs text-foreground"
                          >
                            <Checkbox
                              checked={checked}
                              disabled={saving}
                              onCheckedChange={(nextChecked) => {
                                const nextSet = new Set(selectedAgents);
                                if (nextChecked) nextSet.add(agentItem.id);
                                else nextSet.delete(agentItem.id);
                                void updateTier(tier.id, { agents: [...nextSet] });
                              }}
                            />
                            <span>{agentItem.label}</span>
                          </label>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>
            );
          })}

          {userTierCount < 8 && (
            <div className="flex items-center gap-2 rounded-xl border border-dashed border-border p-3">
              <Input
                aria-label={interfaceText("agentControlsAddTier")}
                value={newName}
                disabled={saving}
                placeholder={interfaceText("agentControlsTierName")}
                onChange={(event) => setNewName(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    void addTier();
                  }
                }}
              />
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving || !newName.trim()}
                onClick={() => void addTier()}
                data-testid="composite-tiers-add-button"
              >
                <PlusIcon className="mr-1 size-3.5" aria-hidden />
                {interfaceText("agentControlsAddTier")}
              </Button>
            </div>
          )}
        </div>

        {status && (
          <p
            role={status.kind === "error" ? "alert" : "status"}
            className={cn(
              "shrink-0 text-xs",
              status.kind === "error" ? "text-destructive" : "text-muted-foreground",
            )}
          >
            {status.text}
          </p>
        )}

        <DialogFooter className="shrink-0 flex-row justify-end border-t border-border pt-3">
          <Button type="button" variant="outline" size="sm" onClick={() => onOpenChange(false)}>
            {interfaceText("agentControlsClose")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
