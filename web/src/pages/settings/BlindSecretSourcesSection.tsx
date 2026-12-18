import { CheckIcon } from "lucide-react";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";
import { BlindSecretManualEntry } from "@/components/blocks/BlindSecretCard";
import { BLIND_SECRET_SOURCES_ENTRY } from "./search/catalog/mcp";
import { SettingsItem } from "./search/SettingsItem";
import { SettingsDataRegion, settingsRowOverlayProps } from "./search/settingsOwnership";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  blindSecretErrorText,
  blindSecretKinds,
  blindSecretSourceNames,
  blindSecretText as t,
  listBlindSecretSources,
  removeBlindSecretSource,
  saveBlindSecretSource,
  testBlindSecretSource,
  type BlindSecretKind,
  type BlindSecretSource,
  type BlindSecretSourceSettings,
} from "@/lib/blindSecrets";

interface Field {
  name: Exclude<keyof BlindSecretSourceSettings, "kind">;
  label: string;
  placeholder: string;
  defaultValue?: string;
  type?: "url";
}

const sourceFields: Record<BlindSecretKind, Field[]> = {
  bitwarden: [
    {
      name: "base_url",
      label: t("Secrets Manager server URL", "Secrets Manager 服务器地址"),
      placeholder: "https://bitwarden.example.com",
      type: "url",
    },
    {
      name: "scope",
      label: t("Project UUID", "项目 UUID"),
      placeholder: "00000000-0000-0000-0000-000000000000",
    },
    {
      name: "organization_id",
      label: t("Organization UUID", "组织 UUID"),
      placeholder: "00000000-0000-0000-0000-000000000000",
    },
  ],
  onepassword: [
    {
      name: "base_url",
      label: t("Connect URL", "Connect 地址"),
      placeholder: "https://connect.example.com",
      type: "url",
    },
    {
      name: "scope",
      label: t("Vault ID", "保管库 ID"),
      placeholder: t("Your 1Password vault ID", "1Password 保管库 ID"),
    },
    { name: "field", label: t("Field", "字段"), placeholder: "password", defaultValue: "password" },
  ],
  vault: [
    {
      name: "base_url",
      label: t("Vault address", "Vault 地址"),
      placeholder: "https://vault.example.com",
      type: "url",
    },
    { name: "scope", label: t("Folder path", "文件夹路径"), placeholder: "apps/integrations" },
    {
      name: "mount",
      label: t("KV v2 mount", "KV v2 挂载点"),
      placeholder: "secret",
      defaultValue: "secret",
    },
    { name: "field", label: t("Field", "字段"), placeholder: "value", defaultValue: "value" },
  ],
};

interface Notice {
  text: string;
  error?: boolean;
}

type SourceAction = "save" | "test" | "remove";

function validServerUrl(address: string): boolean {
  try {
    const url = new URL(address);
    return url.protocol === "https:" && !url.username && !url.password && !url.search && !url.hash;
  } catch {
    return false;
  }
}

function SourceRow({
  kind,
  source,
  onChange,
}: {
  kind: BlindSecretKind;
  source: BlindSecretSource | undefined;
  onChange: (source: BlindSecretSource | undefined) => void;
}) {
  const name = blindSecretSourceNames[kind];
  const id = useId();
  const continueButton = useRef<HTMLButtonElement>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const operation = useRef<SourceAction | null>(null);
  const [busy, setBusy] = useState<SourceAction | null>(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<{
    settings: BlindSecretSourceSettings;
    expectedRevision: string | null;
  } | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [entryError, setEntryError] = useState("");

  function continueToCredential(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (operation.current) return;
    const form = new FormData(event.currentTarget);
    const base_url = String(form.get("base_url") ?? "").trim();
    const scope = String(form.get("scope") ?? "").trim();
    if (!validServerUrl(base_url)) {
      setNotice({
        error: true,
        text: t(
          "Enter an HTTPS server URL without credentials, a query, or a fragment.",
          "请输入 HTTPS 服务器地址，省略凭据、查询和片段。",
        ),
      });
      return;
    }
    if (!scope) {
      setNotice({ error: true, text: blindSecretErrorText("invalid_input") });
      return;
    }
    const configuration: BlindSecretSourceSettings = { kind, base_url, scope };
    for (const key of ["organization_id", "mount", "field"] as const) {
      const field = String(form.get(key) ?? "").trim();
      if (field) configuration[key] = field;
    }
    setNotice(null);
    setEntryError("");
    setDraft({ settings: configuration, expectedRevision: source?.revision ?? null });
  }

  async function run(action: SourceAction, perform: () => Promise<void>) {
    if (operation.current) return;
    operation.current = action;
    setBusy(action);
    setNotice(null);
    setEntryError("");
    try {
      await perform();
    } catch (error) {
      const message = blindSecretErrorText(error);
      if (action === "save") setEntryError(message);
      else setNotice({ error: true, text: message });
    } finally {
      operation.current = null;
      setBusy(null);
    }
  }

  return (
    <li data-settings-region-row className="min-w-0 space-y-3 py-3" aria-labelledby={`${id}-name`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="min-w-0">
          <h3 id={`${id}-name`} className="text-ui font-medium">
            {name}
          </h3>
          <p className="flex items-center gap-1 text-sm text-muted-foreground">
            {source && (
              <CheckIcon
                aria-hidden="true"
                className="size-3.5 text-emerald-600 dark:text-emerald-400"
              />
            )}
            {source ? t("Configured", "已配置") : t("Not configured", "未配置")}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {editing ? (
            <Button
              ref={editButton}
              data-settings-row-action="cancel"
              size="sm"
              variant="outline"
              aria-expanded
              aria-controls={`${id}-configuration`}
              disabled={busy !== null}
              onClick={() => {
                setEditing(false);
                setNotice(null);
              }}
            >
              {t("Cancel", "取消")}
            </Button>
          ) : source ? (
            <Button
              ref={editButton}
              data-settings-row-action="replace"
              size="sm"
              variant="outline"
              aria-expanded={false}
              disabled={busy !== null}
              onClick={() => {
                setEditing(true);
                setNotice(null);
              }}
            >
              {t("Replace", "更换")}
            </Button>
          ) : (
            <Button
              ref={editButton}
              data-settings-row-action="connect"
              size="sm"
              variant="outline"
              aria-expanded={false}
              disabled={busy !== null}
              onClick={() => {
                setEditing(true);
                setNotice(null);
              }}
            >
              {t("Connect", "连接")}
            </Button>
          )}
          {source && !editing && (
            <>
              <Button
                data-settings-row-action="test"
                size="sm"
                variant="outline"
                loading={busy === "test"}
                disabled={busy !== null}
                onClick={() =>
                  void run("test", async () => {
                    await testBlindSecretSource(kind);
                    setNotice({ text: t("Connection verified.", "连接验证通过。") });
                  })
                }
              >
                {t("Test", "测试")}
              </Button>
              <Button
                data-settings-row-action="remove"
                size="sm"
                variant="destructive"
                loading={busy === "remove"}
                disabled={busy !== null}
                onClick={() =>
                  void run("remove", async () => {
                    await removeBlindSecretSource(kind, source.revision);
                    onChange(undefined);
                    setNotice({ text: t("Source removed.", "来源已移除。") });
                  })
                }
              >
                {t("Remove", "移除")}
              </Button>
            </>
          )}
        </div>
      </div>
      {editing && (
        <form
          id={`${id}-configuration`}
          autoComplete="off"
          onSubmit={continueToCredential}
          className="grid grid-cols-1 gap-2.5 rounded-lg border border-border p-3 @md/settings:grid-cols-2"
        >
          <SettingsDataRegion
            entry={BLIND_SECRET_SOURCES_ENTRY}
            region="fields"
            className="contents"
          >
            {sourceFields[kind].map(({ name: key, label, placeholder, defaultValue, type }) => (
              <div key={key} className="flex min-w-0 flex-col gap-1">
                <label htmlFor={`${id}-${key}`} className="text-sm font-medium">
                  {label}
                </label>
                <Input
                  name={key}
                  id={`${id}-${key}`}
                  data-settings-row-field="configuration"
                  aria-label={t(`Configuration for ${name}: ${label}`, `${name} 配置：${label}`)}
                  type={type ?? "text"}
                  required
                  spellCheck={false}
                  placeholder={placeholder}
                  defaultValue={source?.[key] ?? defaultValue}
                />
              </div>
            ))}
          </SettingsDataRegion>
          <div className="@md/settings:col-span-2">
            <Button
              ref={continueButton}
              data-settings-row-action="continue"
              type="submit"
              size="sm"
            >
              {t("Continue to credential", "继续填写凭据")}
            </Button>
          </div>
        </form>
      )}
      {notice &&
        (notice.error ? (
          <p role="alert" className="text-sm text-destructive">
            {notice.text}
          </p>
        ) : (
          <p role="status" className="text-sm text-muted-foreground">
            {notice.text}
          </p>
        ))}
      <Dialog
        open={draft !== null}
        onOpenChange={(open) => {
          if (!open && operation.current !== "save") setDraft(null);
        }}
      >
        {draft && (
          <DialogContent
            {...settingsRowOverlayProps(BLIND_SECRET_SOURCES_ENTRY, "sources", "continue")}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              (continueButton.current ?? editButton.current)?.focus();
            }}
          >
            <DialogHeader className="pe-8">
              <DialogTitle>{t("Save source credential", "保存来源凭据")}</DialogTitle>
              <DialogDescription>{name}</DialogDescription>
            </DialogHeader>
            <BlindSecretManualEntry
              label={t(`Access token for ${name}`, `${name} 访问令牌`)}
              onSave={(value) =>
                void run("save", async () => {
                  const saved = await saveBlindSecretSource(
                    draft.settings,
                    value,
                    draft.expectedRevision,
                  );
                  onChange(saved);
                  setDraft(null);
                  setEditing(false);
                  setNotice({ text: t("Credential saved.", "凭据已保存。") });
                })
              }
              error={entryError}
              saving={busy === "save"}
            />
          </DialogContent>
        )}
      </Dialog>
    </li>
  );
}

export function BlindSecretSourcesSection() {
  const id = useId();
  const [sources, setSources] = useState<BlindSecretSource[] | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void listBlindSecretSources(controller.signal).then(
      (next) => {
        if (!controller.signal.aborted) setSources(next);
      },
      (reason: unknown) => {
        if (!controller.signal.aborted) setError(blindSecretErrorText(reason));
      },
    );
    return () => controller.abort();
  }, []);

  return (
    <SettingsItem entry={BLIND_SECRET_SOURCES_ENTRY}>
      <section aria-labelledby={id} className="mt-6 border-t border-border pt-4">
        <h2 id={id} className="text-lg font-medium">
          {t("Secret sources", "密钥来源")}
        </h2>
        {sources ? (
          <SettingsDataRegion entry={BLIND_SECRET_SOURCES_ENTRY} region="sources">
            <ul className="my-1 divide-y divide-border">
              {blindSecretKinds.map((kind) => (
                <SourceRow
                  key={kind}
                  kind={kind}
                  source={sources.find((source) => source.kind === kind && source.configured)}
                  onChange={(source) =>
                    setSources((current) => [
                      ...(current ?? []).filter((previous) => previous.kind !== kind),
                      ...(source ? [source] : []),
                    ])
                  }
                />
              ))}
            </ul>
          </SettingsDataRegion>
        ) : error ? (
          <p role="alert" className="mt-2 text-sm text-destructive">
            {error}
          </p>
        ) : (
          <p role="status" className="mt-2 text-sm text-muted-foreground">
            {t("Loading secret sources…", "正在加载密钥来源…")}
          </p>
        )}
      </section>
    </SettingsItem>
  );
}
