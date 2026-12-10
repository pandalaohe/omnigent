import { useRef, useState } from "react";
import { PencilIcon } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import {
  formatAttentionError,
  renameNativeSeries,
  useInvalidateAttention,
} from "./taskAttentionApi";
import {
  MAX_DISPLAY_CODE_POINTS,
  MAX_DISPLAY_COLUMNS,
  codePointLength,
  displayWidth,
  hasInvalidDisplayChars,
} from "./taskBoardWidth";
import { t } from "./taskBoardText";
import { useBoardModal } from "./taskBoardLayers";

interface RenameDraft {
  reqId: number;
  target: string;
  draft: string;
  busy: boolean;
  error: string | null;
}

export function TaskBoardSeriesRename({
  projectId,
  seriesId,
  name,
}: {
  projectId: string | null;
  seriesId: string;
  name: string;
}) {
  const target = JSON.stringify([projectId, seriesId]);
  const [renaming, setRenaming] = useState<RenameDraft | null>(null);
  const reqSeq = useRef(0);
  const invalidateAttention = useInvalidateAttention();
  const client = useQueryClient();
  const modal = useBoardModal();
  const open = renaming?.target === target ? renaming : null;
  const trimmed = open ? open.draft.trim() : "";
  const width = open ? displayWidth(trimmed) : 0;
  const invalid = open !== null && hasInvalidDisplayChars(open.draft);
  const over = open !== null && width > MAX_DISPLAY_COLUMNS;
  const tooLong = open !== null && codePointLength(trimmed) > MAX_DISPLAY_CODE_POINTS;
  const fieldError = invalid
    ? t("attn.create.invalidDisplayChars")
    : over
      ? t("attn.create.seriesTooWide", { used: width, limit: MAX_DISPLAY_COLUMNS })
      : tooLong
        ? t("attn.create.seriesTooLong", { max: MAX_DISPLAY_CODE_POINTS })
        : null;
  const submit = async () => {
    if (!open) return;
    if (!trimmed) {
      setRenaming({ ...open, error: t("attn.create.seriesRequired") });
      return;
    }
    if (fieldError) {
      setRenaming({ ...open, error: fieldError });
      return;
    }
    const submitted = open;
    setRenaming({ ...open, busy: true, error: null });
    const same = (curr: RenameDraft | null) =>
      curr !== null && curr.target === submitted.target && curr.reqId === submitted.reqId;
    try {
      await renameNativeSeries({ project: projectId, series_id: seriesId, name: trimmed });
      if (reqSeq.current === submitted.reqId) close();
      invalidateAttention();
      void client.invalidateQueries({ queryKey: ["taskBoard", "tree"] });
      void client.invalidateQueries({ queryKey: ["taskBoard", "tasks", "scopeOpen"] });
    } catch (err) {
      setRenaming((curr) =>
        same(curr) ? { ...curr!, busy: false, error: formatAttentionError(err) } : curr,
      );
    }
  };
  const close = () => {
    setRenaming(null);
    modal.close();
  };
  return (
    <Dialog
      open={open !== null && modal.visible}
      onOpenChange={(visible) => {
        if (!visible) {
          close();
          return;
        }
        setRenaming({ reqId: ++reqSeq.current, target, draft: name, busy: false, error: null });
        modal.open();
      }}
    >
      <DialogTrigger asChild>
        <button
          type="button"
          className="rt-route-pin"
          aria-label={t("attn.series.rename")}
          title={t("attn.series.rename")}
        >
          <PencilIcon size={13} aria-hidden="true" />
        </button>
      </DialogTrigger>
      {open && (
        <DialogContent
          aria-describedby={undefined}
          className="max-h-[90dvh] overflow-y-auto max-sm:max-w-[calc(100%-24px)]"
        >
          <DialogTitle>{t("attn.series.rename")}</DialogTitle>
          <form
            className="rt-series-rename"
            onSubmit={(event) => {
              event.preventDefault();
              void submit();
            }}
          >
            <div className="rt-series-rename-row">
              <input
                type="text"
                aria-label={t("attn.series.renameLabel")}
                value={open.draft}
                disabled={open.busy}
                aria-invalid={Boolean(fieldError || open.error) || undefined}
                onChange={(event) =>
                  setRenaming({ ...open, draft: event.target.value, error: null })
                }
              />
              <span className={`tb-qadd-col-counter${over ? " is-over" : ""}`}>
                {t("attn.create.colCounter", { used: width, limit: MAX_DISPLAY_COLUMNS })}
              </span>
            </div>
            {(fieldError || open.error) && (
              <p role="alert" className="tb-qadd-field-err">
                {fieldError ?? open.error}
              </p>
            )}
            <div className="rt-series-rename-actions">
              <button
                type="submit"
                className="tb-filter-control"
                disabled={open.busy || !trimmed || Boolean(fieldError)}
              >
                {t("attn.series.save")}
              </button>
              <button
                type="button"
                className="tb-filter-control"
                disabled={open.busy}
                onClick={close}
              >
                {t("attn.cancel")}
              </button>
            </div>
          </form>
        </DialogContent>
      )}
    </Dialog>
  );
}
