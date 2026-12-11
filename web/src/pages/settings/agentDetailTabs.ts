import { useEffect, useState } from "react";

import { settingsEntryById } from "./search/catalog";
import {
  CUSTOM_AGENT_CONFIG_PARTS,
  CUSTOM_AGENT_SECTION_LABELS,
} from "./search/catalog/customAgents";
import { HARNESS_SECTION_LABELS } from "./search/catalog/harnesses";
import { settingsRevealer } from "./search/catalog/types";
import { parseSettingsHash } from "./search/settingsControl";

export type AgentDetailTab = "limits" | "setup" | "connections" | "config";
export type AgentCatalogInnerTab = "mcps" | "skills" | "plugins";

const LEGACY_CATALOG_TABS: ReadonlySet<string> = new Set<AgentCatalogInnerTab>([
  "mcps",
  "skills",
  "plugins",
]);

const TAB_BY_CHOICE: Readonly<Record<string, AgentDetailTab>> = {
  [HARNESS_SECTION_LABELS.limits]: "limits",
  [HARNESS_SECTION_LABELS.setup]: "setup",
  [HARNESS_SECTION_LABELS.connections]: "connections",
  [CUSTOM_AGENT_SECTION_LABELS.config]: "config",
};

/**
 * Resolves the active agent-detail tab from the URL hash (via the catalog
 * revealer chain), then `?tab=` (including legacy inner-catalog aliases),
 * and finally the page's default tab.
 */
export function agentDetailTabFor(
  hash: string,
  query: URLSearchParams,
  page: { detailEntryId: string; tabs: readonly AgentDetailTab[] },
): AgentDetailTab {
  const target = parseSettingsHash(hash);
  if (target) {
    if (target.id === page.detailEntryId && target.part) {
      if (
        ["defaultsMatrix", "contextMatrix", "contextComputer"].includes(target.part) &&
        page.tabs.includes("limits")
      )
        return "limits";
      if (
        [
          "folderPath",
          "changeFolder",
          "retryFolder",
          "refreshModels",
          "connectModels",
          "copyModelRules",
        ].includes(target.part) &&
        page.tabs.includes("setup")
      )
        return "setup";
      if (target.part === "tab" && page.tabs.includes("connections")) return "connections";
      if (CUSTOM_AGENT_CONFIG_PARTS.has(target.part) && page.tabs.includes("config")) {
        return "config";
      }
    }
    const visited = new Set<string>();
    let hop = settingsEntryById(target.id);
    while (hop && hop.id !== page.detailEntryId && !visited.has(hop.id)) {
      visited.add(hop.id);
      const revealer = settingsRevealer(hop);
      if (!revealer) break;
      if (revealer.id === page.detailEntryId) {
        if (revealer.part === "section" && revealer.choice) {
          const mapped = TAB_BY_CHOICE[revealer.choice];
          if (mapped && page.tabs.includes(mapped)) return mapped;
        }
        if (revealer.part === "tab" && page.tabs.includes("connections")) {
          return "connections";
        }
        break;
      }
      hop = settingsEntryById(revealer.id);
    }
  }

  const requested = query.get("tab");
  if (requested && (page.tabs as readonly string[]).includes(requested)) {
    return requested as AgentDetailTab;
  }
  if (requested === "settings" && page.tabs.includes("setup")) {
    return "setup";
  }
  if (requested && LEGACY_CATALOG_TABS.has(requested) && page.tabs.includes("connections")) {
    return "connections";
  }
  return page.tabs[0]!;
}

/**
 * Resolves a legacy `?tab=mcps|skills|plugins` inner-catalog tab request so
 * old links still open the requested tab inside Prompt & connections.
 */
export function agentDetailInnerCatalogTab(
  query: URLSearchParams,
): AgentCatalogInnerTab | undefined {
  const requested = query.get("tab");
  if (requested && LEGACY_CATALOG_TABS.has(requested)) {
    return requested as AgentCatalogInnerTab;
  }
  return undefined;
}

/**
 * Keeps the selected tab visible inside a narrow horizontally scrollable
 * tab list without shifting the document viewport. Returns a callback ref so
 * remounts (for example when host data loads) also re-align the tab list.
 */
export function useKeepSelectedTabInView(activeTab: string): (node: HTMLDivElement | null) => void {
  const [container, setContainer] = useState<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!container) return;
    let cancelled = false;
    const align = () => {
      if (cancelled) return;
      const list = container.matches('[role="tablist"]')
        ? container
        : container.querySelector<HTMLElement>('[role="tablist"]');
      if (!list || !list.clientWidth) return;
      const selected = list.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]');
      if (!selected) return;
      const bounds = list.getBoundingClientRect();
      const rect = selected.getBoundingClientRect();
      if (rect.left < bounds.left + 4) {
        list.scrollLeft += rect.left - bounds.left - 4;
      } else if (rect.right > bounds.right - 4) {
        list.scrollLeft += rect.right - bounds.right + 4;
      }
    };
    align();
    const raf = window.requestAnimationFrame(align);
    void document.fonts?.ready.then(align);
    return () => {
      cancelled = true;
      window.cancelAnimationFrame(raf);
    };
  }, [container, activeTab]);
  return setContainer;
}
