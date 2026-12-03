import type { CSSProperties } from "react";
import { deriveCustomTheme, readCustomTheme } from "@/lib/customTheme";
import { PALETTE_TOKEN_CSS_NAMES, PALETTES } from "@/lib/themePalette";
import { useThemePaletteSelection } from "@/store/themePalette";

const MODE_CHART_TOKENS: Record<"light" | "dark", Record<string, string>> = {
  light: {
    "--chart-1": "#3b8ff5",
    "--chart-2": "#2272b4",
    "--chart-3": "#2ea65c",
    "--chart-4": "#d4972a",
    "--chart-5": "#8e99a4",
  },
  dark: {
    "--chart-1": "oklch(0.64 0.22 254)",
    "--chart-2": "oklch(0.65 0.14 200)",
    "--chart-3": "oklch(0.68 0.15 145)",
    "--chart-4": "oklch(0.75 0.16 70)",
    "--chart-5": "oklch(0.65 0.008 240)",
  },
};

/**
 * Scope `?theme=light|dark` and the active palette onto a board or portal root
 * without writing the app-wide theme-preview store.
 */
export function useUsageThemeScope(theme?: "dark" | "light"): {
  dataTheme?: string;
  style?: CSSProperties;
} {
  const palette = useThemePaletteSelection();
  if (!theme) return {};

  const tokens =
    palette === "custom"
      ? deriveCustomTheme(readCustomTheme())[theme]
      : (PALETTES.find((item) => item.id === palette) ?? PALETTES[0]).tokens[theme];

  const vars: Record<string, string> = {
    ...MODE_CHART_TOKENS[theme],
    "--info": "var(--keep-cold)",
  };
  for (const [key, name] of Object.entries(PALETTE_TOKEN_CSS_NAMES)) {
    vars[`--${name}`] = tokens[key as keyof typeof tokens];
  }

  return {
    dataTheme: palette !== "omni" ? palette : undefined,
    style: vars as CSSProperties,
  };
}
