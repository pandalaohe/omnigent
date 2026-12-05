import { useEffect, useState } from "react";
import { Copy, Check, FileText } from "lucide-react";
import { boardFiles, isFileDetailRow } from "./taskBoardVisual";
import type { TaskDisplay } from "./taskBoardDisplay";
import { safeSourceLink } from "./taskBoardData";
import { t, formatDate } from "./taskBoardText";
import { isBlankDetailValue } from "./taskBoardPresentation";
import { TaskBoardFoldText } from "./TaskBoardFoldText";
import { Input } from "@/components/ui/input";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { hostLabel } from "./boardTags";

export function TaskSourceDetails({
  display,
  hasParent = false,
  part,
  fallbackHost,
  openSessions,
  hosts,
  aliases,
}: {
  display?: TaskDisplay;
  hasParent?: boolean;
  part?: "files" | "details";
  fallbackHost?: string;
  openSessions?: ReadonlyMap<string, string>;
  hosts?: { name: string; host_id: string }[];
  aliases?: Record<string, string>;
}) {
  const [oldFiles, setOldFiles] = useState(false);
  const [fileQuery, setFileQuery] = useState("");
  const [linkQuery, setLinkQuery] = useState("");
  const files = part === "details" ? [] : boardFiles(display?.rows ?? [], fallbackHost),
    current = files.filter((file) => !file.old),
    old = files.filter((file) => file.old);
  const visibleCurrent = current.filter((file) =>
    file.path.toLowerCase().includes(fileQuery.trim().toLowerCase()),
  );
  const visibleOld = old.filter((file) =>
    file.path.toLowerCase().includes(fileQuery.trim().toLowerCase()),
  );
  const links = part === "files" ? [] : (display?.links ?? []);
  const visibleLinks = links.filter((link) =>
    `${link.label} ${link.href}`.toLowerCase().includes(linkQuery.trim().toLowerCase()),
  );
  const badges =
    part === "files"
      ? []
      : (display?.badges?.filter((badge) => !["state", "series"].includes(badge.id)) ?? []);
  const rows =
    part === "files"
      ? []
      : (display?.rows?.filter(
          (row) =>
            !isBlankDetailValue(row.value) &&
            !isFileDetailRow(row) &&
            row.id !== "event_age" &&
            !(
              row.id === "parent" &&
              (hasParent || display.relations?.some((edge) => edge.kind === "parent"))
            ),
        ) ?? []);
  if (!display || !(badges.length || rows.length || files.length || links.length)) return null;
  const renderFile = (file: ReturnType<typeof boardFiles>[number]) => (
    <FilePath
      key={file.key}
      file={file}
      nickname={
        file.host &&
        hostLabel(
          {
            id: hosts?.find((host) => host.name === file.host)?.host_id,
            name: file.host,
          },
          aliases ?? {},
        )
      }
      sessionId={file.host ? openSessions?.get(file.host) : undefined}
    />
  );
  return (
    <section
      aria-label={t(part === "files" ? "detail.files" : "detail.sourceDetails")}
      className="tb-source-details"
    >
      <h4>{t(part === "files" ? "detail.files" : "detail.sourceDetails")}</h4>
      {!!files.length && (
        <div className="tb-files">
          {part !== "files" && (
            <h5>
              {t("visual.files")} <small>{current.length}</small>
            </h5>
          )}
          <Input
            aria-label={t("detail.searchFiles")}
            placeholder={t("detail.searchFiles")}
            value={fileQuery}
            onChange={(event) => setFileQuery(event.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            {t("detail.searchResults", { shown: visibleCurrent.length, total: current.length })}
          </p>
          <div className="max-h-64 overflow-auto">{visibleCurrent.map(renderFile)}</div>
          {old.length > 0 && (
            <>
              <button type="button" aria-expanded={oldFiles} onClick={() => setOldFiles(!oldFiles)}>
                {t("visual.olderFiles", { count: old.length })}
              </button>
              {oldFiles && (
                <>
                  <p className="text-xs text-muted-foreground">
                    {t("detail.searchResults", { shown: visibleOld.length, total: old.length })}
                  </p>
                  <div className="max-h-64 overflow-auto">{visibleOld.map(renderFile)}</div>
                </>
              )}
            </>
          )}
        </div>
      )}
      {!!badges.length && (
        <ul className="flex flex-wrap gap-2">
          {badges.map((badge) => (
            <li
              key={badge.id}
              data-tone={badge.tone ?? "neutral"}
              className="break-words rounded border border-border px-2 py-1 text-xs"
            >
              {badge.label}
            </li>
          ))}
        </ul>
      )}
      {!!rows.length && (
        <dl className="tb-source-fields">
          {rows.map((row) => (
            <div key={row.id} className="min-w-0">
              <dt className="text-xs text-muted-foreground">{row.label}</dt>
              <dd className={row.monospace ? "tb-source-monospace" : undefined}>
                <TaskBoardFoldText
                  key={row.value}
                  value={row.value.replace(/\d{4}-\d\d-\d\dT[\d:.]+Z/g, (value) =>
                    formatDate(Date.parse(value), {
                      month: "2-digit",
                      day: "2-digit",
                      hour: "2-digit",
                      minute: "2-digit",
                      hourCycle: "h23",
                    }),
                  )}
                />
              </dd>
            </div>
          ))}
        </dl>
      )}
      {!!links.length && (
        <div>
          <Input
            aria-label={t("detail.searchLinks")}
            placeholder={t("detail.searchLinks")}
            value={linkQuery}
            onChange={(event) => setLinkQuery(event.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            {t("detail.searchResults", { shown: visibleLinks.length, total: links.length })}
          </p>
          <ul className="max-h-64 space-y-1 overflow-auto">
            {visibleLinks.map((link) => {
              const href = safeSourceLink(link.href);
              return (
                <li key={link.id} className="break-words">
                  {href ? (
                    <a
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="underline underline-offset-2"
                    >
                      {link.label}
                    </a>
                  ) : (
                    <span>{link.label}</span>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </section>
  );
}

function FilePath({
  file,
  nickname,
  sessionId,
}: {
  file: ReturnType<typeof boardFiles>[number];
  nickname?: string;
  sessionId?: string;
}) {
  const [result, setResult] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (result !== "copied") return;
    const timer = setTimeout(() => setResult("idle"), 1500);
    return () => clearTimeout(timer);
  }, [result]);
  const host = file.host ?? t("tag.unknownHost");
  return (
    <div className="tb-file-row">
      <button
        type="button"
        className={`tb-file ${result}`}
        title={`${host}:${file.path}`}
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(`${host}:${file.path}`);
            setResult("copied");
          } catch {
            setResult("failed");
          }
        }}
      >
        <FileText size={13} />
        <span className="tb-file-kind">{file.kind}</span>
        <span className="tb-file-name">{file.name}</span>
        <span className="tb-file-host" title={host}>
          {nickname || host}
        </span>
        {file.old
          ? file.version && <small>{file.version}</small>
          : file.showExt && <small>{file.ext}</small>}
        {result === "copied" ? <Check size={13} /> : <Copy size={13} />}
        <span role="status">
          {t(
            result === "copied"
              ? "visual.copied"
              : result === "failed"
                ? "visual.copyFailed"
                : "detail.copyHostPath",
          )}
        </span>
      </button>
      {sessionId && (
        <Link
          {...boardExitProps()}
          to={`/c/${encodeURIComponent(sessionId)}?${new URLSearchParams({ file: file.path })}`}
        >
          {t("detail.openFileInPanel")}
        </Link>
      )}
    </div>
  );
}
