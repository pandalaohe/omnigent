import { CheckIcon, LockKeyholeIcon, SearchIcon } from "lucide-react";
import { type FormEvent, type Ref, useCallback, useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  answerBlindSecret,
  blindSecretErrorText,
  blindSecretKinds,
  blindSecretSourceNames,
  blindSecretText as t,
  getBlindSecretRequest,
  searchBlindSecrets,
  type BlindSecretAnswer,
  type BlindSecretRequest,
  type BlindSecretStatus,
} from "@/lib/blindSecrets";
import { cn } from "@/lib/utils";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";

const POLL_MS = 2000;
const SEARCH_DELAY_MS = 300;

export function BlindSecretManualEntry({
  onSave,
  label,
  description,
  error,
  disabled,
  saving,
  inputRef,
}: {
  onSave: (value: string) => void;
  label: string;
  description?: string;
  error?: string;
  disabled?: boolean;
  saving?: boolean;
  inputRef?: Ref<HTMLInputElement>;
}) {
  const id = useId();

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const input = event.currentTarget.querySelector("input");
    if (!input || disabled || saving || !input.value) return;
    const value = input.value;
    input.value = "";
    onSave(value);
  }

  return (
    <form onSubmit={submit} autoComplete="off" className="flex min-w-0 flex-col gap-1.5">
      <label htmlFor={id} className="text-sm font-medium">
        {label}
      </label>
      <div className="flex min-w-0 items-center gap-2">
        <Input
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          required
          type="password"
          id={id}
          data-settings-row-field="token"
          ref={inputRef}
          disabled={disabled || saving}
          aria-describedby={description ? `${id}-help` : undefined}
        />
        <Button type="submit" data-settings-row-action="save" loading={saving} disabled={disabled}>
          {t("Save", "保存")}
        </Button>
      </div>
      {description && (
        <p id={`${id}-help`} className="text-sm text-muted-foreground">
          {description}
        </p>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </form>
  );
}

type SearchResult = Awaited<ReturnType<typeof searchBlindSecrets>>;

function BlindSecretCard({
  sessionId,
  request,
  onAnswer,
}: {
  sessionId: string;
  request: BlindSecretRequest;
  onAnswer: (answer: BlindSecretAnswer) => Promise<void>;
}) {
  const headingId = useId();
  const searchId = useId();
  const manualInput = useRef<HTMLInputElement>(null);
  const searchRead = useRef<AbortController | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult | null>(null);
  const [searchError, setSearchError] = useState("");
  const [answerError, setAnswerError] = useState("");
  const [answering, setAnswering] = useState<"manual" | "selection" | "decline" | null>(null);
  const term = query.trim();

  useEffect(() => {
    if (!term) return;
    const controller = new AbortController();
    searchRead.current = controller;
    const timer = window.setTimeout(() => {
      if (controller.signal.aborted) return;
      void searchBlindSecrets(sessionId, request.id, term, controller.signal).then(
        (found) => {
          if (!controller.signal.aborted) setResults(found);
        },
        (error: unknown) => {
          if (!controller.signal.aborted) setSearchError(blindSecretErrorText(error));
        },
      );
    }, SEARCH_DELAY_MS);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [request.id, sessionId, term]);

  function changeQuery(next: string) {
    if (next.trim() !== term) {
      searchRead.current?.abort();
      setResults(null);
      setSearchError("");
    }
    setQuery(next);
  }

  async function submit(answer: BlindSecretAnswer) {
    if (answering) return;
    if (manualInput.current) manualInput.current.value = "";
    changeQuery("");
    setAnswerError("");
    setAnswering("value" in answer ? "manual" : "selection" in answer ? "selection" : "decline");
    try {
      await onAnswer(answer);
    } catch (error) {
      setAnswerError(blindSecretErrorText(error));
    } finally {
      setAnswering(null);
    }
  }

  const sourceErrors = blindSecretKinds.flatMap((kind) => {
    const error = results?.errors?.[kind];
    return error ? [{ kind, error }] : [];
  });

  return (
    <section
      aria-labelledby={headingId}
      data-testid="blind-secret-card"
      className="flex min-w-0 flex-col gap-3 rounded-xl border border-border bg-card p-3 text-card-foreground shadow-xs"
    >
      <div className="flex min-w-0 items-start gap-2">
        <LockKeyholeIcon
          aria-hidden="true"
          className="mt-0.5 size-4 shrink-0 text-muted-foreground"
        />
        <div className="min-w-0 flex-1">
          <h2 id={headingId} className="text-ui font-medium wrap-anywhere">
            {request.title}
          </h2>
          <p className="text-sm text-muted-foreground wrap-anywhere">{request.destination}</p>
        </div>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          loading={answering === "decline"}
          disabled={answering !== null}
          onClick={() => void submit({ decline: true })}
        >
          {t("Decline", "拒绝")}
        </Button>
      </div>
      <div className="flex min-w-0 flex-col gap-1.5">
        <label htmlFor={searchId} className="text-sm font-medium">
          {t("Search secret titles", "搜索密钥标题")}
        </label>
        <div className="relative">
          <SearchIcon
            aria-hidden="true"
            className="pointer-events-none absolute top-2 size-4 text-muted-foreground ltr:left-2.5 rtl:right-2.5"
          />
          <Input
            id={searchId}
            type="search"
            autoComplete="off"
            spellCheck={false}
            value={query}
            className="ps-8"
            disabled={answering !== null}
            onChange={(event) => changeQuery(event.target.value)}
          />
        </div>
        {term && !results && !searchError && (
          <p role="status" className="text-sm text-muted-foreground">
            {t("Searching…", "正在搜索…")}
          </p>
        )}
        {searchError && (
          <p role="alert" className="text-sm text-destructive">
            {searchError}
          </p>
        )}
        {sourceErrors.length > 0 && (
          <ul aria-live="polite" className="space-y-0.5 text-sm text-muted-foreground">
            {sourceErrors.map(({ kind, error }) => (
              <li key={kind}>
                {blindSecretSourceNames[kind]} · {blindSecretErrorText(error)}
              </li>
            ))}
          </ul>
        )}
        {results && results.items.length === 0 && sourceErrors.length === 0 && (
          <p role="status" className="text-sm text-muted-foreground">
            {t("No matching titles.", "没有匹配的标题。")}
          </p>
        )}
        {!!results?.items.length && (
          <ul className="max-h-28 divide-y divide-border overflow-y-auto rounded-lg border border-border">
            {results.items.map(({ kind, title, handle }) => (
              <li key={handle}>
                <Button
                  type="button"
                  variant="ghost"
                  className="h-auto min-h-8 w-full justify-start gap-2 px-2 py-1.5 text-start whitespace-normal"
                  disabled={answering !== null}
                  onClick={() => void submit({ selection: handle })}
                >
                  <span className="min-w-0 wrap-anywhere">{title}</span>
                  <span className="ms-auto shrink-0 text-xs text-muted-foreground">
                    {kind === "bitwarden"
                      ? "Bitwarden"
                      : kind === "onepassword"
                        ? "1Password"
                        : "Vault"}
                  </span>
                </Button>
              </li>
            ))}
          </ul>
        )}
        {answering === "selection" && (
          <p role="status" className="text-sm text-muted-foreground">
            {t("Saving credential…", "正在保存凭据…")}
          </p>
        )}
      </div>
      <div className="border-t border-border pt-2.5">
        <BlindSecretManualEntry
          inputRef={manualInput}
          label={t("Paste a key", "粘贴密钥")}
          description={t(
            "Vaultwarden does not provide the Secrets Manager interface. Paste a key from Vaultwarden here.",
            "Vaultwarden 未提供 Secrets Manager 接口。请在此粘贴 Vaultwarden 中的密钥。",
          )}
          onSave={(value) => void submit({ value })}
          disabled={answering !== null}
          saving={answering === "manual"}
          error={answerError}
        />
      </div>
    </section>
  );
}

export function PendingBlindSecretCard({
  sessionId,
  working,
}: {
  sessionId: string;
  working: boolean;
}) {
  const [request, setRequest] = useState<BlindSecretRequest | null>(null);
  const [status, setStatus] = useState<BlindSecretStatus | null>(null);
  const pendingRead = useRef<AbortController | null>(null);
  const activeAnswer = useRef<AbortController | null>(null);
  const completedId = useRef<string | null>(null);

  const readPending = useCallback(async () => {
    if (pendingRead.current || activeAnswer.current) return;
    const controller = new AbortController();
    pendingRead.current = controller;
    try {
      const next = await getBlindSecretRequest(sessionId, controller.signal);
      if (controller.signal.aborted) return;
      if (next && next.id !== completedId.current) {
        setRequest(next);
        setStatus(null);
      } else {
        setRequest(null);
      }
    } catch {
      if (!controller.signal.aborted) setRequest(null);
    } finally {
      if (pendingRead.current === controller) pendingRead.current = null;
    }
  }, [sessionId]);

  useEffect(() => {
    void readPending();
    return () => {
      pendingRead.current?.abort();
      pendingRead.current = null;
      activeAnswer.current?.abort();
    };
  }, [readPending]);

  useEffect(() => {
    if (!working) return;
    void readPending();
    const timer = window.setInterval(readPending, POLL_MS);
    return () => window.clearInterval(timer);
  }, [readPending, working]);

  const requestId = request?.id;
  const expiresAt = request?.expires_at;
  useEffect(() => {
    if (requestId === undefined || expiresAt === undefined) return;
    const timer = window.setTimeout(
      () => {
        if (activeAnswer.current) return;
        completedId.current = requestId;
        setRequest(null);
        setStatus("timed_out");
      },
      Math.max(0, expiresAt * 1000 - Date.now()),
    );
    return () => window.clearTimeout(timer);
  }, [expiresAt, requestId]);

  async function submit(answer: BlindSecretAnswer) {
    if (!request || activeAnswer.current) return;
    const controller = new AbortController();
    activeAnswer.current = controller;
    pendingRead.current?.abort();
    pendingRead.current = null;
    try {
      const result = await answerBlindSecret(sessionId, request.id, answer, controller.signal);
      if (controller.signal.aborted) return;
      completedId.current = request.id;
      setRequest(null);
      setStatus(result);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (request.expires_at * 1000 > Date.now()) throw error;
      completedId.current = request.id;
      setRequest(null);
      setStatus("timed_out");
    } finally {
      activeAnswer.current = null;
      if (!controller.signal.aborted) void readPending();
    }
  }

  if (!request && !status) return null;

  return (
    <div className="w-full shrink-0 px-4 pb-1.5 md:px-6">
      <div className={cn("mx-auto", CHAT_COLUMN_WIDTH)}>
        {request ? (
          <BlindSecretCard
            key={request.id}
            request={request}
            sessionId={sessionId}
            onAnswer={submit}
          />
        ) : (
          <p
            role="status"
            className="flex items-center gap-1.5 px-2 py-1 text-sm text-muted-foreground"
          >
            {status === "saved" && (
              <CheckIcon
                aria-hidden="true"
                className="size-4 text-emerald-600 dark:text-emerald-400"
              />
            )}
            {status === "saved"
              ? t("Credential saved.", "凭据已保存。")
              : status === "declined"
                ? t("Request declined.", "已拒绝请求。")
                : t("Credential request timed out.", "凭据请求已超时。")}
          </p>
        )}
      </div>
    </div>
  );
}
