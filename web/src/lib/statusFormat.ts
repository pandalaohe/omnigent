import { uiLanguage } from "@/lib/uiLanguage";
import { formatBytes } from "@/shell/fileStatusUtils";

export const statusText = (english: string, chinese: string) =>
  uiLanguage === "zh-CN" ? chinese : english;

export function statusBytes(value: number): string {
  return formatBytes(value).replace(/([KMGT])B$/, "$1iB");
}

export function statusDuration(seconds: number): string {
  if (!Number.isFinite(seconds)) return "—";
  const total = Math.max(0, Math.floor(seconds));
  if (total >= 86400) {
    const days = Number((total / 86400).toFixed(1));
    return days + " " + statusText(days === 1 ? "day" : "days", "天");
  }
  const minutes = total >= 3600 ? Math.round(total / 60) : Math.floor(total / 60);
  if (minutes >= 60) {
    const rest = minutes % 60;
    return (
      Math.floor(minutes / 60) +
      " " +
      statusText("h", "小时") +
      (rest ? " " + rest + " " + statusText("min", "分") : "")
    );
  }
  if (!minutes) return total + " " + statusText("s", "秒");
  return (
    minutes +
    " " +
    statusText("min", total % 60 ? "分" : "分钟") +
    (total % 60 ? " " + (total % 60) + " " + statusText("s", "秒") : "")
  );
}
