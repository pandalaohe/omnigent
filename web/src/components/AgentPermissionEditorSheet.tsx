import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDownIcon, ChevronRightIcon, RotateCcwIcon } from "lucide-react";

import { AgentOfficialRulesSection } from "@/components/AgentOfficialRulesSection";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  cleanAgentControlsDocument,
  type AgentControlsAgent,
  type AgentControlsDocument,
  type EffectivePermissionEntry,
} from "@/lib/agentControlsApi";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";

const CUSTOM_MODE_SENTINEL = "__custom_mode__";

function splitLaunchArgs(raw: string): string[] {
  const args: string[] = [];
  let current = "";
  let inToken = false;
  let quote: '"' | "'" | null = null;
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i]!;
    if (quote === '"') {
      if (ch === "\\" && i + 1 < raw.length && (raw[i + 1] === '"' || raw[i + 1] === "\\")) {
        current += raw[i + 1]!;
        i += 1;
      } else if (ch === '"') {
        quote = null;
      } else {
        current += ch;
      }
    } else if (quote === "'") {
      if (ch === "'") quote = null;
      else current += ch;
    } else if (ch === "\\" && i + 1 < raw.length) {
      current += raw[i + 1]!;
      inToken = true;
      i += 1;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      inToken = true;
    } else if (/\s/.test(ch)) {
      if (inToken) {
        args.push(current);
        current = "";
        inToken = false;
      }
    } else {
      current += ch;
      inToken = true;
    }
  }
  if (inToken) args.push(current);
  return args;
}

function formatLaunchArgs(args: readonly string[] | null | undefined): string {
  if (!args || args.length === 0) return "";
  return args
    .map((arg) =>
      /[\s"'\\]/.test(arg) || arg === ""
        ? `"${arg.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`
        : arg,
    )
    .join(" ");
}

interface EntryRowProps {
  harness: string;
  entry: EffectivePermissionEntry;
  knownModes: readonly { value: string; label: string }[];
  baseOptions: readonly { value: string; label: string }[];
  document: AgentControlsDocument;
  onUpdateDocument: (
    updater: (doc: AgentControlsDocument) => AgentControlsDocument,
  ) => Promise<void>;
}

function PermissionEntryRow({
  harness,
  entry,
  knownModes,
  baseOptions,
  document,
  onUpdateDocument,
}: EntryRowProps) {
  const usesEditableCombobox = knownModes.length > COMBOBOX_OPTION_THRESHOLD;
  const isKnownMode =
    entry.mode !== null && knownModes.some((option) => option.value === entry.mode);
  const [manualMode, setManualMode] = useState(
    !usesEditableCombobox && !isKnownMode && entry.mode !== null,
  );
  const [modeDraft, setModeDraft] = useState(entry.mode ?? "");
  const [showAdvanced, setShowAdvanced] = useState(entry.launch_args !== null);
  const [argsDraft, setArgsDraft] = useState(formatLaunchArgs(entry.launch_args));
  const [rowStatus, setRowStatus] = useState<{ kind: "saved" | "error"; text: string } | null>(
    null,
  );
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setModeDraft(entry.mode ?? "");
    setManualMode(
      !usesEditableCombobox &&
        entry.mode !== null &&
        !knownModes.some((option) => option.value === entry.mode),
    );
    setArgsDraft(formatLaunchArgs(entry.launch_args));
    if (entry.launch_args !== null) setShowAdvanced(true);
  }, [entry.mode, entry.launch_args, knownModes, usesEditableCombobox]);

  const commit = async (updater: (doc: AgentControlsDocument) => AgentControlsDocument) => {
    setSaving(true);
    setRowStatus(null);
    try {
      await onUpdateDocument(updater);
      setRowStatus({ kind: "saved", text: interfaceText("agentControlsSaved") });
    } catch (error) {
      setRowStatus({
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setSaving(false);
    }
  };

  const updateNative = (patch: { mode?: string | null; launch_args?: string[] | null }) =>
    commit((doc) => {
      doc.agents ??= {};
      doc.agents[harness] ??= {};
      doc.agents[harness].permission ??= {};
      doc.agents[harness].permission.entries ??= {};
      const existing = doc.agents[harness].permission.entries[entry.id]?.native ?? {};
      const nextNative: { mode?: string; launch_args?: string[] } = { ...existing };
      if ("mode" in patch) {
        if (!patch.mode || patch.mode === entry.default_mode) {
          delete nextNative.mode;
        } else {
          nextNative.mode = patch.mode;
        }
      }
      if ("launch_args" in patch) {
        if (!patch.launch_args || patch.launch_args.length === 0) {
          delete nextNative.launch_args;
        } else {
          nextNative.launch_args = patch.launch_args;
        }
      }
      if (Object.keys(nextNative).length === 0) {
        doc.agents[harness].permission.entries = Object.fromEntries(
          Object.entries(doc.agents[harness].permission.entries).filter(([k]) => k !== entry.id),
        );
      } else {
        doc.agents[harness].permission.entries[entry.id] = { native: nextNative };
      }
      return doc;
    });

  const updateCompositeBase = (base: string) =>
    commit((doc) => {
      doc.agents ??= {};
      doc.agents[harness] ??= {};
      doc.agents[harness].permission ??= {};
      doc.agents[harness].permission.entries ??= {};
      doc.agents[harness].permission.entries[entry.id] = { base };
      return doc;
    });

  const toggleHidden = (visible: boolean) =>
    commit((doc) => {
      doc.agents ??= {};
      doc.agents[harness] ??= {};
      doc.agents[harness].permission ??= {};
      const hidden = new Set(doc.agents[harness].permission.hidden ?? []);
      if (visible) hidden.delete(entry.id);
      else hidden.add(entry.id);
      if (hidden.size === 0) delete doc.agents[harness].permission.hidden;
      else doc.agents[harness].permission.hidden = [...hidden];
      return doc;
    });

  const resetRow = () =>
    commit((doc) => {
      const perm = doc.agents?.[harness]?.permission;
      if (perm?.entries) {
        perm.entries = Object.fromEntries(
          Object.entries(perm.entries).filter(([k]) => k !== entry.id),
        );
      }
      if (perm?.hidden) {
        perm.hidden = perm.hidden.filter((item) => item !== entry.id);
        if (perm.hidden.length === 0) delete perm.hidden;
      }
      if (doc.failures?.[harness]) {
        const remainingFailures = Object.fromEntries(
          Object.entries(doc.failures[harness]).filter(([k]) => k !== entry.id),
        );
        if (Object.keys(remainingFailures).length === 0) {
          doc.failures = Object.fromEntries(
            Object.entries(doc.failures).filter(([k]) => k !== harness),
          );
        } else {
          doc.failures[harness] = remainingFailures;
        }
      }
      return doc;
    });

  const isCustomizedRow =
    entry.source === "custom" ||
    entry.hidden ||
    (entry.source === "composite" &&
      Boolean(document.agents?.[harness]?.permission?.entries?.[entry.id]?.base));

  const modeEditableOptions = knownModes.map((m) => ({
    key: m.value,
    label: m.value,
    description: m.label !== m.value ? m.label : undefined,
  }));

  return (
    <div
      className="flex flex-col gap-2.5 rounded-xl border border-border bg-card/50 p-3"
      data-testid={`agent-permission-row-${entry.id}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="font-medium text-foreground">{entry.label}</span>
          {entry.marks.includes("unverified") && (
            <Badge variant="outline" className="text-xs">
              {interfaceText("agentControlsUnverifiedMark")}
            </Badge>
          )}
          {entry.marks.includes("start_only") && (
            <Badge variant="secondary" className="text-xs">
              {interfaceText("agentControlsStartOnlyMark")}
            </Badge>
          )}
          {entry.failure && (
            <Badge variant="destructive" className="text-xs" title={entry.failure.message}>
              {interfaceText("agentControlsFailedMark", {
                host: entry.failure.host,
                date: entry.failure.date,
              })}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2">
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <span>{interfaceText("agentControlsShowInPickers")}</span>
            <Switch
              aria-label={`${interfaceText("agentControlsShowInPickers")}: ${entry.label}`}
              checked={!entry.hidden}
              disabled={saving}
              onCheckedChange={(checked) => void toggleHidden(checked)}
            />
          </label>
          {isCustomizedRow && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={saving}
              aria-label={`${interfaceText("agentControlsResetRow")}: ${entry.label}`}
              title={interfaceText("agentControlsResetRow")}
              onClick={() => void resetRow()}
              data-testid={`agent-permission-reset-${entry.id}`}
            >
              <RotateCcwIcon className="size-3.5" aria-hidden />
            </Button>
          )}
        </div>
      </div>

      {entry.source === "composite" ? (
        <div className="grid gap-2 sm:grid-cols-2">
          <div className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">
              {interfaceText("agentControlsBaseSetting")}
            </span>
            <Select
              value={entry.base ?? ""}
              disabled={saving}
              onValueChange={(value) => void updateCompositeBase(value)}
            >
              <SelectTrigger
                aria-label={`${interfaceText("agentControlsBaseSetting")}: ${entry.label}`}
                className="h-9"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {baseOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">
              {interfaceText("agentControlsAnswersPrompts")}
            </span>
            <div className="flex h-9 items-center rounded-md border border-border bg-muted/40 px-2.5 text-sm text-foreground">
              {entry.answerer === "rules"
                ? interfaceText("agentControlsAnswererRules")
                : interfaceText("agentControlsAnswererYou")}
            </div>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex flex-col gap-1">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs text-muted-foreground">
                {interfaceText("agentControlsAgentSetting")}
              </span>
              {entry.source === "custom" && entry.default_mode && (
                <span className="text-xs text-muted-foreground">
                  {interfaceText("agentControlsDefaultHint", { value: entry.default_mode })}
                </span>
              )}
            </div>
            {usesEditableCombobox ? (
              <Combobox
                mode="editable"
                options={modeEditableOptions}
                value={entry.mode ?? ""}
                onValueChange={(next) => {
                  const trimmed = next.trim();
                  if (trimmed && trimmed !== (entry.mode ?? "")) {
                    void updateNative({ mode: trimmed });
                  }
                }}
                aria-label={`${interfaceText("agentControlsAgentSetting")}: ${entry.label}`}
                className="h-auto rounded-none! bg-transparent p-0"
              />
            ) : manualMode ? (
              <div className="flex gap-1.5">
                <Input
                  aria-label={`${interfaceText("agentControlsAgentSetting")}: ${entry.label}`}
                  value={modeDraft}
                  disabled={saving}
                  placeholder={entry.default_mode ?? ""}
                  onChange={(event) => setModeDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      void updateNative({ mode: modeDraft.trim() || null });
                    }
                  }}
                />
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={saving}
                  onClick={() => void updateNative({ mode: modeDraft.trim() || null })}
                >
                  Save
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={saving}
                  onClick={() => {
                    setManualMode(false);
                    setModeDraft(entry.mode ?? "");
                  }}
                >
                  List
                </Button>
              </div>
            ) : (
              <Select
                value={entry.mode ?? ""}
                disabled={saving}
                onValueChange={(next) => {
                  if (next === CUSTOM_MODE_SENTINEL) {
                    setManualMode(true);
                  } else {
                    void updateNative({ mode: next });
                  }
                }}
              >
                <SelectTrigger
                  aria-label={`${interfaceText("agentControlsAgentSetting")}: ${entry.label}`}
                  className="h-9"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {knownModes.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                      {option.label}
                    </SelectItem>
                  ))}
                  <SelectItem value={CUSTOM_MODE_SENTINEL}>
                    {interfaceText("agentControlsCustomModeOption")}
                  </SelectItem>
                </SelectContent>
              </Select>
            )}
          </div>

          <div className="flex flex-col gap-1.5">
            <button
              type="button"
              className="flex w-fit items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
              onClick={() => setShowAdvanced((open) => !open)}
            >
              {showAdvanced ? (
                <ChevronDownIcon className="size-3.5" aria-hidden />
              ) : (
                <ChevronRightIcon className="size-3.5" aria-hidden />
              )}
              <span>{interfaceText("agentControlsAdvancedArgs")}</span>
            </button>
            {showAdvanced && (
              <div className="flex gap-1.5">
                <Input
                  aria-label={`${interfaceText("agentControlsAdvancedArgs")}: ${entry.label}`}
                  value={argsDraft}
                  disabled={saving}
                  placeholder={formatLaunchArgs(entry.default_launch_args) || "--flag value"}
                  onChange={(event) => setArgsDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      const parsed = splitLaunchArgs(argsDraft);
                      void updateNative({ launch_args: parsed.length > 0 ? parsed : null });
                    }
                  }}
                />
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={saving}
                  onClick={() => {
                    const parsed = splitLaunchArgs(argsDraft);
                    void updateNative({ launch_args: parsed.length > 0 ? parsed : null });
                  }}
                >
                  Save
                </Button>
              </div>
            )}
          </div>
        </div>
      )}

      {rowStatus && (
        <p
          role={rowStatus.kind === "error" ? "alert" : "status"}
          className={cn(
            "text-xs",
            rowStatus.kind === "error" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {rowStatus.text}
        </p>
      )}
    </div>
  );
}

export interface AgentPermissionEditorSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  harness: string;
  agentName: string;
  agent: AgentControlsAgent | null;
  document: AgentControlsDocument;
  onSaveDocument: (next: AgentControlsDocument) => Promise<void>;
}

export function AgentPermissionEditorSheet({
  open,
  onOpenChange,
  harness,
  agentName,
  agent,
  document,
  onSaveDocument,
}: AgentPermissionEditorSheetProps) {
  const mobile = useIsMobileViewport();
  const [resetting, setResetting] = useState(false);
  const [sheetError, setSheetError] = useState<string | null>(null);

  const baseOptions =
    agent?.entries
      .filter((entry) => entry.source !== "composite")
      .map((entry) => ({ value: entry.id, label: entry.label })) ?? [];

  const latestDocRef = useRef(document);
  useEffect(() => {
    latestDocRef.current = document;
  }, [document]);
  const saveQueueRef = useRef<Promise<void>>(Promise.resolve());

  const enqueueDocumentUpdate = useCallback(
    (updater: (doc: AgentControlsDocument) => AgentControlsDocument): Promise<void> => {
      const run = saveQueueRef.current.then(async () => {
        const next = cleanAgentControlsDocument(updater(structuredClone(latestDocRef.current)));
        await onSaveDocument(next);
        latestDocRef.current = next;
      });
      saveQueueRef.current = run.catch(() => undefined);
      return run;
    },
    [onSaveDocument],
  );

  const handleResetAgent = async () => {
    setResetting(true);
    setSheetError(null);
    try {
      await enqueueDocumentUpdate((next) => {
        if (next.agents?.[harness]) {
          delete next.agents[harness].permission;
        }
        if (next.failures) {
          next.failures = Object.fromEntries(
            Object.entries(next.failures).filter(([k]) => k !== harness),
          );
        }
        return next;
      });
    } catch (error) {
      setSheetError(error instanceof Error ? error.message : String(error));
    } finally {
      setResetting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="agent-permission-editor-sheet"
        className={cn(
          "flex flex-col gap-4 overflow-hidden p-5",
          mobile
            ? "top-auto right-0 bottom-0 left-0 max-h-[85vh] w-full max-w-none translate-x-0 translate-y-0 rounded-t-2xl rounded-b-none"
            : "top-0 right-0 bottom-0 left-auto h-full max-h-none w-full max-w-lg translate-x-0 translate-y-0 rounded-l-2xl rounded-r-none",
        )}
      >
        <DialogHeader className="shrink-0 pr-8">
          <DialogTitle>
            {interfaceText("agentControlsAgentSheetTitle", { agent: agentName })}
          </DialogTitle>
          <DialogDescription className="text-xs">
            {interfaceText("agentControlsLiveSessionNote")}
          </DialogDescription>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pr-1 [scrollbar-width:thin]">
          {agent?.entries.map((entry) => (
            <PermissionEntryRow
              key={entry.id}
              harness={harness}
              entry={entry}
              knownModes={agent.known_modes}
              baseOptions={baseOptions}
              document={document}
              onUpdateDocument={enqueueDocumentUpdate}
            />
          ))}
          {agent?.official_rules && (
            <AgentOfficialRulesSection
              harness={harness}
              kind={agent.official_rules}
              official={document.agents?.[harness]?.official}
              onUpdateDocument={enqueueDocumentUpdate}
            />
          )}
        </div>

        {sheetError && (
          <p role="alert" className="shrink-0 text-xs text-destructive">
            {sheetError}
          </p>
        )}

        <DialogFooter className="shrink-0 flex-row items-center justify-between gap-2 border-t border-border pt-3">
          {agent?.customized ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={resetting}
              onClick={() => void handleResetAgent()}
              data-testid="agent-permission-reset-agent"
            >
              {interfaceText("agentControlsResetAgent")}
            </Button>
          ) : (
            <span />
          )}
          <Button type="button" variant="outline" size="sm" onClick={() => onOpenChange(false)}>
            {interfaceText("agentControlsClose")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
