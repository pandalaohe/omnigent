// Keep this namespace portable to the app-wide translator when one is available.
import { uiLanguage } from "@/lib/uiLanguage";
import english from "./locales/en.json";
import zhCN from "./locales/zh-CN.json";

export type UsageLocaleKey = keyof typeof english;

export function usageLocaleCode(): string {
  return uiLanguage === "zh-CN" ? "zh-CN" : "en-US";
}

export function isChineseUi(): boolean {
  return uiLanguage === "zh-CN";
}

export function t(key: UsageLocaleKey, vars: Record<string, string | number> = {}): string {
  const catalog: Record<string, string> = uiLanguage === "zh-CN" ? zhCN : english;
  const template = catalog[key] ?? english[key];
  return template.replace(/\{\{(\w+)\}\}/g, (match, name: string) => String(vars[name] ?? match));
}
