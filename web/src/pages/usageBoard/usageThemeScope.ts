import type { CSSProperties } from "react";
import { deriveCustomTheme, readCustomTheme } from "@/lib/customTheme";
import { PALETTE_TOKEN_CSS_NAMES, PALETTES } from "@/lib/themePalette";
import { useThemePaletteSelection } from "@/store/themePalette";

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

  const vars = Object.fromEntries(
    Object.entries(PALETTE_TOKEN_CSS_NAMES).map(([key, name]) => [
      `--${name}`,
      tokens[key as keyof typeof tokens],
    ]),
  ) as CSSProperties;

  return {
    dataTheme: palette !== "omni" ? palette : undefined,
    style: vars,
  };
}
