import { createPath, parsePath } from "react-router-dom";
import { useLocation } from "@/lib/routing";

export function usageBoardTheme(search: URLSearchParams): "dark" | "light" | undefined {
  const theme = search.get("theme");
  return theme === "dark" || theme === "light" ? theme : undefined;
}

export function useBoardPath() {
  const { search } = useLocation();
  const theme = usageBoardTheme(new URLSearchParams(search));
  return (path: string) => {
    if (!theme) return path;
    const target = parsePath(path);
    const next = new URLSearchParams(target.search);
    next.set("theme", theme);
    return createPath({ ...target, search: next.toString() });
  };
}

export function usageAccountDetailPath(accountId: string, focus?: string | null): string {
  const search = new URLSearchParams({ pool: accountId });
  if (focus) search.set("focus", focus);
  return `/usage/board?${search}`;
}

export function clearUsagePool(search: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete("pool");
  next.delete("focus");
  next.delete("poolView");
  next.delete("quotaFocus");
  next.delete("reportHost");
  return next;
}

export function usageAccountSubpagePath(
  accountId: string,
  page: "settings" | "issues" | "models",
  focus?: string | null,
): string {
  const search = new URLSearchParams({ pool: accountId, poolView: page });
  if (focus) search.set("focus", focus);
  return `/usage/board?${search}`;
}
