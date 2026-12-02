import type { ChoiceLimitRule, ChoiceLink, SessionChoiceDocument } from "./sessionChoiceData";

export function choiceDocumentForSave(
  document: SessionChoiceDocument,
  baseline: SessionChoiceDocument | null,
): SessionChoiceDocument {
  return {
    ...document,
    limits: Object.fromEntries(
      Object.entries(document.limits).map(([id, value]) => [
        id,
        value.reserve &&
        value.reserve.pct == null &&
        value.reserve.stopPct == null &&
        JSON.stringify(value) !== JSON.stringify(baseline?.limits[id])
          ? { ...value, reserve: null }
          : value,
      ]),
    ),
  };
}

export function replaceLimitRules(
  document: SessionChoiceDocument,
  rules: ChoiceLimitRule[],
): SessionChoiceDocument {
  return { ...document, schemaVersion: 2, limitRules: rules };
}

export function moveLimitRule(document: SessionChoiceDocument, id: string, offset: number) {
  const rules = [...(document.limitRules ?? [])];
  const from = rules.findIndex((rule) => rule.id === id);
  const to = from + offset;
  if (from < 0 || to < 0 || to >= rules.length) return document;
  const [rule] = rules.splice(from, 1);
  rules.splice(to, 0, rule);
  return replaceLimitRules(document, rules);
}

export function limitRuleErrors(document: SessionChoiceDocument): string[] {
  const errors: string[] = [];
  for (const [index, rule] of (document.limitRules ?? []).entries()) {
    const prefix = `Rule ${index + 1}`;
    if (Array.isArray(rule.members)) {
      if (rule.members.length === 0) {
        errors.push(`${prefix}: add at least one member.`);
      } else {
        rule.members.forEach((member, memberIndex) => {
          if (!member.agent.trim())
            errors.push(`${prefix}, member ${memberIndex + 1}: choose an agent.`);
          if ([member.agent, member.host, member.model].some((value) => value === "*"))
            errors.push(
              `${prefix}, member ${memberIndex + 1}: selectors must be exact identities.`,
            );
        });
      }
      if (
        rule.members.length > 1 &&
        (rule.reserve !== undefined || rule.reserveExempt !== undefined)
      )
        errors.push(`${prefix}: reserve and exemptions are not allowed on multi-member rules.`);
    } else if (!(rule.agent ?? "").trim()) {
      errors.push(`${prefix}: choose an agent.`);
    }
    if (rule.maxRunning != null && (!Number.isSafeInteger(rule.maxRunning) || rule.maxRunning < 0))
      errors.push(`${prefix}: max running must be 0 or a positive integer.`);
    for (const key of ["pct", "stopPct"] as const) {
      const value = rule.reserve?.[key];
      if (value != null && (!Number.isFinite(value) || value < 0 || value > 100))
        errors.push(`${prefix}: ${key === "pct" ? "warning" : "stop"} must be between 0 and 100%.`);
    }
  }
  return errors;
}

function isValidMaxRunning(value: number | null | undefined): boolean {
  return value == null || (Number.isSafeInteger(value) && value >= 0);
}

export function choiceMaxRunningErrors(document: SessionChoiceDocument): string[] {
  const errors: string[] = [];
  for (const [pool, limit] of Object.entries(document.limits)) {
    if (!isValidMaxRunning(limit.maxRunning))
      errors.push(`Pool ${pool}: max running must be 0 or a positive integer.`);
  }
  for (const preset of document.presets) {
    for (const link of preset.links) {
      if (!isValidMaxRunning(link.maxRunning))
        errors.push(`Preset ${preset.name}: link max running must be 0 or a positive integer.`);
    }
  }
  for (const [host, workTypes] of Object.entries(document.hosts)) {
    for (const [workType, tiers] of Object.entries(workTypes)) {
      for (const tier of tiers) {
        for (const row of tier) {
          for (const link of row.links) {
            if (!isValidMaxRunning(link.maxRunning))
              errors.push(
                `${host} / ${workType}: link max running must be 0 or a positive integer.`,
              );
          }
        }
      }
    }
  }
  return errors;
}

export function linkPaused(link: ChoiceLink, document: SessionChoiceDocument): boolean {
  if (link.meter) return document.limits[link.meter]?.maxRunning === 0;
  return link.maxRunning === 0;
}
