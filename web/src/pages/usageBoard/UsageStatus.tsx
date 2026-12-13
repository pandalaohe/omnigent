import { StatusBlock, StatusDetails, type StatusMetric } from "@/components/StatusBlock";
import { statusDuration, statusText as text } from "@/lib/statusFormat";
import { t } from "./usageText";

export function retryMetric(reason: string): StatusMetric[] {
  const retry = reason.match(/(?:^|[ ·;])retry_after=(\d+)s$/);
  return retry ? [[text("Retry interval", "建议重试间隔"), statusDuration(Number(retry[1]))]] : [];
}

export function PriceFailure({ reason }: { reason: string }) {
  const http = reason.match(/^Price source returned HTTP (\d{3})$/);
  const cause = /^request timeout\b/i.test(reason)
    ? text("Request timed out", "请求超时")
    : http
      ? "HTTP " + http[1]
      : text("Update failed", "更新失败");
  return (
    <StatusBlock
      title={t("priceSourceTitle")}
      state="warn"
      metrics={[[text("Cause", "原因"), cause], ...retryMetric(reason)]}
    >
      <StatusDetails>{reason}</StatusDetails>
    </StatusBlock>
  );
}
