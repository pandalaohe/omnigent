import {
  LayoutDashboardIcon,
  PanelsTopLeftIcon,
  PuzzleIcon,
  SearchIcon,
  type LucideIcon,
} from "lucide-react";
import type { PrimaryNavLinkProps } from "@/shell/PrimaryNavLink";
import type { ExtensionCatalogItem } from "./types";

const ICONS: Record<string, LucideIcon> = {
  dashboard: LayoutDashboardIcon,
  "panels-top-left": PanelsTopLeftIcon,
  puzzle: PuzzleIcon,
  search: SearchIcon,
};

export function extensionNavItems(
  extensions: ExtensionCatalogItem[],
  activePageId: string | null,
): PrimaryNavLinkProps[] {
  // V1 owns one slot between Inbox and Usage. `order` is deterministic within
  // that extension-owned slot; it does not reorder core navigation rows.
  const entries = extensions
    .flatMap((extension) =>
      extension.primary_navigation.map((navigation) => ({ extension, navigation })),
    )
    .sort(
      (left, right) =>
        left.navigation.order - right.navigation.order ||
        left.navigation.id.localeCompare(right.navigation.id),
    );

  return entries.flatMap(({ extension, navigation }) => {
    const page = extension.pages.find((item) => item.id === navigation.page);
    if (!page) return [];
    return [
      {
        to: `/extensions/${extension.id}/${page.route}`,
        label: navigation.label,
        icon: ICONS[navigation.icon ?? ""] ?? PuzzleIcon,
        active: activePageId === page.id,
        componentId: `sidebar.extension.${navigation.id}`,
        testId: `extension-nav-${navigation.id}`,
      },
    ];
  });
}
