import { useAgentBadgePreferences } from "@/hooks/useAgentBadgePreferences";
import { agentBadgeFor, type AgentBadgeValue } from "@/lib/agentBadgePreferences";
import { hostColorStyle, type ResolvedHostBadge } from "@/lib/hostColors";
import { cn } from "@/lib/utils";

export interface AgentBadgeProps {
  agentId: string | null;
  className?: string;
}

export interface AgentBadgeMarkProps {
  badge: AgentBadgeValue;
  className?: string;
  title?: string;
  "data-testid"?: string;
}

/** Presentational mark shared by every surface that draws a configured badge. */
export function AgentBadgeMark({
  badge,
  className,
  title,
  "data-testid": testId,
}: AgentBadgeMarkProps) {
  return (
    <span
      aria-hidden="true"
      title={title}
      data-testid={testId}
      className={cn(
        "inline-flex size-5 shrink-0 items-center justify-center rounded-[5px] border-2 text-[10px] leading-none font-semibold tracking-[-0.03em]",
        className,
      )}
      style={{
        borderColor: badge.borderColor,
        color: badge.textColor === "theme" ? "var(--foreground)" : badge.textColor,
      }}
    >
      {badge.label}
    </span>
  );
}

/** Compact, optional visual identity for the Agent bound to a session. */
export function AgentBadge({ agentId, className }: AgentBadgeProps) {
  const preferences = useAgentBadgePreferences();
  const badge = agentBadgeFor(preferences, agentId);
  if (!badge) return null;

  return <AgentBadgeMark badge={badge} className={className} data-testid="agent-badge" />;
}

export interface HostBadgeMarkProps {
  badge: ResolvedHostBadge;
  size?: "sm" | "md";
  className?: string;
  title?: string;
  "data-testid"?: string;
}

/** Circular host marker carrying colour, border pattern, and optional short label. */
export function HostBadgeMark({
  badge,
  size = "sm",
  className,
  title,
  "data-testid": testId,
}: HostBadgeMarkProps) {
  return (
    <span
      aria-hidden="true"
      title={title}
      data-testid={testId}
      data-badge-color={badge.color.key}
      data-badge-pattern={badge.pattern}
      className={cn(
        "host-color inline-flex shrink-0 items-center justify-center rounded-full leading-none font-semibold tracking-[-0.03em] select-none",
        size === "md" ? "size-5 text-[10px]" : "size-4 text-[9px]",
        badge.pattern === "double" ? "border-[3px]" : "border-2",
        className,
      )}
      style={{
        ...hostColorStyle(badge.color),
        borderColor: "var(--host-color)",
        borderStyle: badge.pattern,
        color: "var(--host-color)",
      }}
    >
      {badge.label}
    </span>
  );
}

export interface ServerFolderBadgeMarkProps {
  size?: "sm" | "md";
  className?: string;
  title?: string;
  "data-testid"?: string;
}

/** Neutral diagonal-stripe circle distinguishing server-hosted shared folders from host paths. */
export function ServerFolderBadgeMark({
  size = "sm",
  className,
  title,
  "data-testid": testId,
}: ServerFolderBadgeMarkProps) {
  return (
    <span
      aria-hidden="true"
      title={title}
      data-testid={testId}
      data-badge-source="server"
      className={cn(
        "inline-block shrink-0 rounded-full border border-muted-foreground/60 select-none",
        size === "md" ? "size-5" : "size-4",
        className,
      )}
      style={{
        backgroundImage:
          "repeating-linear-gradient(45deg, color-mix(in srgb, currentColor 38%, transparent) 0 2px, transparent 2px 5px)",
      }}
    />
  );
}
