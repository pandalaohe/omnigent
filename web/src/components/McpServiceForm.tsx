import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircleIcon,
  CheckCircle2Icon,
  KeyRoundIcon,
  Loader2Icon,
  SparklesIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { interfaceText } from "@/lib/interfaceText";
import {
  containsSecretMask,
  parseMcpAddCommand,
  redactMcpCommandSecrets,
} from "@/lib/mcpAddCommandPaste";
import {
  discoverAdminMcpOAuth,
  listAdminMcpEnvNames,
  McpAdminFieldError,
  saveAdminMcpService,
  testAdminMcpService,
  type AdminMcpAuth,
  type AdminMcpCapabilities,
  type AdminMcpService,
  type McpCatalog,
} from "@/lib/mcpRegistryAdmin";
import { cn } from "@/lib/utils";
import { MCP_SERVICES_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";

interface McpServiceFormProps {
  open: boolean;
  mode: "add" | "edit";
  initial?: AdminMcpService | null;
  oauthConnected?: boolean;
  capabilities: AdminMcpCapabilities;
  onClose: () => void;
  onReload?: () => Promise<void>;
  onSaved: (service: AdminMcpService, mode: "add" | "edit") => void;
}

const WHOLE_NUMBER_RE = /^\d+$/;

function slugifyId(title: string): string {
  return title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^[^a-z]+/, "")
    .replace(/_+$/g, "")
    .replace(/__+/g, "_")
    .slice(0, 40);
}

function initialAuthFor(
  initial: AdminMcpService | null | undefined,
  capabilities: AdminMcpCapabilities,
): AdminMcpService["auth"] {
  if (initial) return initial.auth;
  return capabilities.cipher_configured ? "api_key" : "none";
}

function parseListInput(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[\s,]+/)
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  );
}

function parseScopes(raw: string, saved: ReadonlySet<string>): string[] {
  // Prefer the longest saved scope at a delimiter before applying comma shorthand.
  const opaque = [...saved].filter((s) => s.includes(",")).sort((a, b) => b.length - a.length);
  if (!opaque.length) return parseListInput(raw);
  const scopes = new Set<string>();
  for (let word of raw.split(/\s+/)) {
    while (word) {
      const scope =
        opaque.find((s) => word === s || word.startsWith(s + ",")) ?? word.split(",", 1)[0]!;
      if (scope) scopes.add(scope);
      word = word.slice(scope.length + 1);
    }
  }
  return [...scopes];
}

function parseStrictTimeout(raw: string): number | null {
  const trimmed = raw.trim();
  if (!WHOLE_NUMBER_RE.test(trimmed)) return null;
  const val = Number(trimmed);
  if (!Number.isSafeInteger(val) || val < 1 || val > 300) return null;
  return val;
}

export function McpServiceForm({
  open,
  mode,
  initial,
  oauthConnected = false,
  capabilities,
  onClose,
  onReload,
  onSaved,
}: McpServiceFormProps) {
  const isEdit = mode === "edit";
  const initialOauthSecretEnv = initial?.oauth?.client_secret_env ?? null;
  const initialOauthSecretStored = Boolean(
    initial?.oauth?.client_secret_stored ??
    (initial?.oauth?.client_secret_set && !initialOauthSecretEnv),
  );
  const initialHasAnyOauthSecret = initialOauthSecretStored || Boolean(initialOauthSecretEnv);

  const [title, setTitle] = useState(initial?.title ?? "");
  const [id, setId] = useState(initial?.id ?? "");
  const [idTouched, setIdTouched] = useState(isEdit);
  const [description, setDescription] = useState(initial?.description ?? "");
  const [url, setUrl] = useState(initial?.url ?? "");
  const [auth, setAuth] = useState<AdminMcpService["auth"]>(() =>
    initialAuthFor(initial, capabilities),
  );
  const [header, setHeader] = useState(initial?.header ?? "Authorization");
  const [headerFormat, setHeaderFormat] = useState<"bearer" | "raw">(
    initial?.header_format ?? "bearer",
  );
  // Typed secret state (api_key)
  const [secretInput, setSecretInput] = useState("");
  const [replacingSecret, setReplacingSecret] = useState(!initial?.secret_set);
  const [clearSecret, setClearSecret] = useState(false);

  // Server env state (env)
  const [tokenEnv, setTokenEnv] = useState(initial?.token_env ?? "");
  const [envQuery, setEnvQuery] = useState(initial?.token_env ?? "");
  const [envMenuOpen, setEnvMenuOpen] = useState(false);
  const [envActiveIdx, setEnvActiveIdx] = useState(0);
  const [envNames, setEnvNames] = useState<string[]>([]);
  const [envLoading, setEnvLoading] = useState(false);
  const envComboRef = useRef<HTMLDivElement>(null);

  // OAuth state
  const [authorizeUrl, setAuthorizeUrl] = useState(initial?.oauth?.authorize_url ?? "");
  const [tokenUrl, setTokenUrl] = useState(initial?.oauth?.token_url ?? "");
  const [registrationUrl, setRegistrationUrl] = useState(initial?.oauth?.registration_url ?? "");
  const [scopesText, setScopesText] = useState((initial?.oauth?.scopes ?? []).join(" "));
  const [supportedScopes, setSupportedScopes] = useState<string[]>([]);
  const [resource, setResource] = useState(initial?.oauth?.resource ?? "");
  const [clientId, setClientId] = useState(initial?.oauth?.client_id ?? "");
  const [dynamicRegistration, setDynamicRegistration] = useState(false);
  const [oauthSecretInput, setOauthSecretInput] = useState("");
  const [replacingOauthSecret, setReplacingOauthSecret] = useState(!initialHasAnyOauthSecret);
  const [clearOauthSecret, setClearOauthSecret] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [discoverNote, setDiscoverNote] = useState<string | null>(null);
  const [discoverError, setDiscoverError] = useState<string | null>(null);

  // Tools, default, timeout
  const savedMode = initial ? (initial.tool_mode ?? "fixed") : "automatic";
  const [toolMode, setToolMode] = useState(savedMode);
  const [catalog, setCatalog] = useState<McpCatalog | null>(null);
  const [previousTools, setPreviousTools] = useState<string[]>([]);
  const [changes, setChanges] = useState(new Map<string, boolean>());
  const oauthToolDraft = useRef(new Map<string, boolean>());
  const [filter, setFilter] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [disableAll, setDisableAll] = useState(false);
  const [confirmedUrl, setConfirmedUrl] = useState("");
  const [conflict, setConflict] = useState(false);
  const [selectedTools, setSelectedTools] = useState<string[]>(initial?.tools ?? []);
  const [manualToolsText, setManualToolsText] = useState("");
  const [isDefault, setIsDefault] = useState(initial?.default ?? true);
  const [timeoutStr, setTimeoutStr] = useState(String(initial?.timeout ?? 60));

  // Async & validation state
  const [testing, setTesting] = useState(false);
  const [testNotice, setTestNotice] = useState<string | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [pasteInput, setPasteInput] = useState("");
  const [pasteNotice, setPasteNotice] = useState<string | null>(null);
  const [pasteWarning, setPasteWarning] = useState<string | null>(null);
  const [pasteError, setPasteError] = useState<string | null>(null);

  const automatic = toolMode === "automatic";
  const current = new Set(catalog?.tools ?? []);
  const excluded = new Set(catalog?.excluded_tools ?? []);
  const fixed = new Set(selectedTools);
  const prior = new Set(previousTools);
  const names = [
    ...new Set([
      ...current,
      ...prior,
      ...fixed,
      ...(initial && url.trim() === initial.url ? initial.tools : []),
    ]),
  ];
  const matches = names.filter((name) => name.toLowerCase().includes(filter.trim().toLowerCase()));
  const fresh = Boolean(catalog && testNotice && !testError && !testing);
  const isToolSelected = (name: string) =>
    automatic ? (changes.get(name) ?? !excluded.has(name)) : fixed.has(name);
  const selectable = (name: string) => !automatic || (fresh && current.has(name));
  const availableMatches = matches.filter(selectable);
  const changedUrl = Boolean(initial && url.trim() !== initial.url);
  const dirty =
    toolMode !== savedMode ||
    changes.size > 0 ||
    Boolean(manualToolsText.trim()) ||
    selectedTools.length !== (initial?.tools.length ?? 0) ||
    selectedTools.some((name, index) => initial?.tools[index] !== name);

  function selectNames(targets: string[], checked: boolean) {
    setDisableAll(false);
    if (automatic) {
      const next = new Map(changes);
      for (const name of targets) next.set(name, checked);
      setChanges(next);
    } else {
      const next = new Set(selectedTools);
      for (const name of targets) {
        if (checked) next.add(name);
        else next.delete(name);
      }
      setSelectedTools([...next]);
    }
    clearFieldError("tools");
  }

  function restoreSelection() {
    setDisableAll(false);
    setToolMode(savedMode);
    setChanges(new Map());
    setSelectedTools(changedUrl ? [] : (initial?.tools ?? []));
    setManualToolsText("");
    setConfirming(false);
    clearFieldError("tools");
  }

  const savedOAuth = isEdit && initial?.auth === "oauth" ? initial.oauth : null;
  // The server invalidates grants on scope set changes, regardless of order.
  const savedScopes = new Set(savedOAuth?.scopes);
  const selectedScopes = parseScopes(scopesText, savedScopes);
  const scopesChanged =
    auth === "oauth" &&
    savedOAuth !== null &&
    (savedScopes.size !== selectedScopes.length ||
      selectedScopes.some((scope) => !savedScopes.has(scope)));
  const destinationChanged =
    savedOAuth !== null &&
    (url.trim() !== initial?.url ||
      authorizeUrl.trim() !== savedOAuth.authorize_url ||
      tokenUrl.trim() !== savedOAuth.token_url ||
      clientId.trim() !== savedOAuth.client_id ||
      resource.trim() !== (savedOAuth.resource ?? ""));
  const mergedTools = automatic
    ? []
    : [...new Set([...selectedTools, ...parseListInput(manualToolsText)])];
  const disabling = disableAll && !automatic && mergedTools.length === 0;
  const needsCatalog =
    (isEdit && toolMode !== savedMode && !disabling) || (automatic && changes.size > 0);
  const registrationChanged =
    savedOAuth !== null && registrationUrl.trim() !== (savedOAuth.registration_url ?? "");
  const mixedOAuthEdit =
    needsCatalog &&
    auth === "oauth" &&
    (scopesChanged || destinationChanged || registrationChanged);
  const restoreConnection = destinationChanged || (mixedOAuthEdit && registrationChanged);
  const oauthTestHint =
    auth !== "oauth"
      ? null
      : !savedOAuth || destinationChanged || scopesChanged
        ? interfaceText("mcpOAuthToolsHint")
        : !oauthConnected
          ? interfaceText("mcpOAuthConnectBeforeTest")
          : null;
  const showTest = !mixedOAuthEdit && !oauthTestHint;

  // Guard against stale async responses and silent re-selection of unticked tools.
  const testReqRef = useRef(0);
  const discoverReqRef = useRef(0);
  const clientIdRef = useRef(clientId);
  clientIdRef.current = clientId;
  const lastUrl = useRef(url);

  useEffect(() => {
    testReqRef.current += 1;
    setConfirming(false);
    if (lastUrl.current !== url) {
      lastUrl.current = url;
      setCatalog(null);
      setPreviousTools([]);
      // OAuth edits block submitting catalog changes until the original connection is restored.
      if (initial?.auth !== "oauth" || auth !== "oauth") setChanges(new Map());
      setSelectedTools(initial && initial.url === url.trim() ? initial.tools : []);
      setManualToolsText("");
      setConfirmedUrl("");
    }
    setTesting(false);
    setTestNotice(null);
    setTestError(null);
  }, [
    url,
    auth,
    header,
    headerFormat,
    secretInput,
    clearSecret,
    tokenEnv,
    envQuery,
    authorizeUrl,
    tokenUrl,
    registrationUrl,
    scopesText,
    resource,
    clientId,
    timeoutStr,
    oauthConnected,
    initial,
  ]);

  useEffect(() => {
    discoverReqRef.current += 1;
    setDiscovering(false);
    setSupportedScopes([]);
  }, [url, auth]);

  useEffect(() => {
    if (!open || auth !== "env") return;
    const controller = new AbortController();
    setEnvLoading(true);
    void listAdminMcpEnvNames(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setEnvNames(res.names);
      })
      .catch(() => {
        if (!controller.signal.aborted) setEnvNames([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setEnvLoading(false);
      });
    return () => controller.abort();
  }, [open, auth]);

  const filteredEnvNames = useMemo(() => {
    const q = envQuery.trim().toLowerCase();
    return envNames.filter((name) => !q || name.toLowerCase().includes(q));
  }, [envNames, envQuery]);

  const clampedEnvActiveIdx =
    filteredEnvNames.length > 0 ? Math.min(envActiveIdx, filteredEnvNames.length - 1) : -1;

  function clearFieldError(key: string) {
    setFieldErrors((prev) => {
      if (!(key in prev)) return prev;
      return Object.fromEntries(Object.entries(prev).filter(([entryKey]) => entryKey !== key));
    });
  }

  function applyPastedCommand(
    source: string,
    origin: "paste-box" | "apply-button" | "form-paste",
  ): boolean {
    const result = parseMcpAddCommand(source);
    if (!result.ok) {
      if (result.reason === "not-command") {
        if (origin === "form-paste") return false;
        setPasteNotice(null);
        setPasteWarning(null);
        setPasteInput(redactMcpCommandSecrets(source));
        setPasteError(interfaceText("mcpPasteNotCommand"));
        return true;
      }
      setPasteNotice(null);
      setPasteWarning(null);
      setPasteInput(redactMcpCommandSecrets(source));
      if (result.reason === "unsupported") {
        setPasteError(
          interfaceText("mcpPasteUnsupportedFlags", { items: result.items.join(", ") }),
        );
      } else if (result.reason === "shell-variable") {
        setPasteError(interfaceText("mcpPasteShellVariable"));
      } else {
        setPasteError(interfaceText("mcpPasteInvalid"));
      }
      return true;
    }

    const { server } = result;
    if (server.transport === "stdio") {
      const items: string[] = [];
      if (server.command) items.push(interfaceText("mcpPasteItemCommand"));
      if (server.args?.length) items.push(interfaceText("mcpPasteItemArgs"));
      if (server.env) items.push(...Object.keys(server.env));
      setPasteNotice(null);
      setPasteWarning(null);
      setPasteInput(redactMcpCommandSecrets(source));
      setPasteError(
        interfaceText("mcpPasteStdioUnsupported", {
          items: items.join(", ") || interfaceText("mcpPasteItemCommand"),
        }),
      );
      return true;
    }

    if (server.transport === "sse") {
      setPasteNotice(null);
      setPasteWarning(null);
      setPasteInput(redactMcpCommandSecrets(source));
      setPasteError(interfaceText("mcpPasteSseUnsupported"));
      return true;
    }

    const headerEntries = Object.entries(server.headers ?? {});
    if (headerEntries.length > 0 && !capabilities.cipher_configured) {
      setPasteNotice(null);
      setPasteWarning(null);
      setPasteInput(redactMcpCommandSecrets(source));
      setPasteError(
        interfaceText("mcpPasteHeaderCipherRequired", {
          headers: headerEntries.map(([k]) => k).join(", "),
        }),
      );
      return true;
    }

    setPasteError(null);
    setTitle(server.name);
    clearFieldError("title");
    setId(slugifyId(server.name));
    setIdTouched(false);
    clearFieldError("id");
    setUrl(server.url ?? "");
    clearFieldError("url");

    // Reset endpoint-dependent discovery/tool selections when overwriting an untested/tested draft.
    testReqRef.current += 1;
    setCatalog(null);
    setPreviousTools([]);
    setChanges(new Map());
    setSelectedTools([]);
    setManualToolsText("");
    setTestNotice(null);
    setTestError(null);
    clearFieldError("tools");

    const filledFields = [interfaceText("mcpPasteFieldName"), interfaceText("mcpPasteFieldUrl")];
    const warnings: string[] = [];

    if (server.bearerTokenEnvVar) {
      setAuth("env");
      setTokenEnv(server.bearerTokenEnvVar);
      setEnvQuery(server.bearerTokenEnvVar);
      setHeader("Authorization");
      setHeaderFormat("bearer");
      setSecretInput("");
      setReplacingSecret(true);
      setClearSecret(false);
      clearFieldError("auth");
      clearFieldError("token_env");
      filledFields.push(interfaceText("mcpPasteFieldEnv", { name: server.bearerTokenEnvVar }));
      if (!/^OMNIGENT_MCP_[A-Z0-9_]{1,51}$/.test(server.bearerTokenEnvVar)) {
        warnings.push(interfaceText("mcpPasteEnvPrefixHint", { name: server.bearerTokenEnvVar }));
      }
    } else if (headerEntries.length > 0) {
      const authIdx = headerEntries.findIndex(([k]) => k.toLowerCase() === "authorization");
      const primaryIdx = authIdx >= 0 ? authIdx : 0;
      const [primaryKey, primaryVal] = headerEntries[primaryIdx]!;
      const skippedHeaders = headerEntries.filter((_, idx) => idx !== primaryIdx).map(([k]) => k);
      const bearerMatch = /^Bearer\s+(.*)$/i.exec(primaryVal);
      const extractedSecret = bearerMatch ? bearerMatch[1]! : primaryVal;
      const isMaskedPlaceholder = containsSecretMask(extractedSecret);
      setAuth("api_key");
      setHeader(primaryKey);
      setHeaderFormat(bearerMatch ? "bearer" : "raw");
      setSecretInput(isMaskedPlaceholder ? "" : extractedSecret);
      setReplacingSecret(true);
      setClearSecret(false);
      setTokenEnv("");
      setEnvQuery("");
      clearFieldError("auth");
      clearFieldError("header");
      clearFieldError("secret");
      if (isMaskedPlaceholder) {
        warnings.push(interfaceText("mcpPasteMaskedSecretSkipped"));
      } else {
        filledFields.push(interfaceText("mcpPasteFilledSecretHint", { header: primaryKey }));
      }
      if (skippedHeaders.length > 0) {
        warnings.push(
          interfaceText("mcpPasteSkippedHeaders", { headers: skippedHeaders.join(", ") }),
        );
      }
    } else {
      setAuth("none");
      setHeader("Authorization");
      setHeaderFormat("bearer");
      setSecretInput("");
      setReplacingSecret(true);
      setClearSecret(false);
      setTokenEnv("");
      setEnvQuery("");
      clearFieldError("auth");
    }

    // Clear the paste box on apply so secret values only live in the password field.
    setPasteInput("");
    setPasteNotice(interfaceText("mcpPasteFilled", { fields: filledFields.join(", ") }));
    setPasteWarning(warnings.length > 0 ? warnings.join(" ") : null);
    return true;
  }

  function describedByFor(key: string): string | undefined {
    return fieldErrors[key] ? `mcp-err-${key}` : undefined;
  }

  function renderFieldError(key: string) {
    const msg = fieldErrors[key];
    if (!msg) return null;
    return (
      <p
        id={`mcp-err-${key}`}
        role="alert"
        className="mt-1 flex items-start gap-1 text-xs text-destructive"
      >
        <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
        <span>{msg}</span>
      </p>
    );
  }

  async function handleDiscoverOAuth() {
    setDiscoverError(null);
    setDiscoverNote(null);
    const trimmed = url.trim();
    if (!trimmed) {
      setFieldErrors((prev) => ({ ...prev, url: interfaceText("mcpErrEnterUrlFirst") }));
      return;
    }
    const reqId = ++discoverReqRef.current;
    setDiscovering(true);
    try {
      const meta = await discoverAdminMcpOAuth(trimmed);
      if (reqId !== discoverReqRef.current) return;
      setSupportedScopes(meta.scopes_supported);
      setAuthorizeUrl(meta.authorize_url);
      setTokenUrl(meta.token_url);
      setRegistrationUrl(meta.registration_url ?? "");
      if (meta.resource) setResource(meta.resource);
      if (!meta.supports_dynamic_registration || !meta.registration_url) {
        setDynamicRegistration(false);
      } else if (!clientIdRef.current.trim()) {
        setDynamicRegistration(true);
      }
      clearFieldError("oauth.authorize_url");
      clearFieldError("oauth.token_url");
      clearFieldError("oauth.registration_url");
      setDiscoverNote(
        meta.supports_dynamic_registration
          ? interfaceText("mcpOAuthDiscoveredWithDcr")
          : interfaceText("mcpOAuthDiscovered"),
      );
    } catch (e) {
      if (reqId !== discoverReqRef.current) return;
      setSupportedScopes([]);
      if (e instanceof McpAdminFieldError) {
        setFieldErrors((prev) => ({ ...prev, ...e.fieldErrors }));
      } else {
        setDiscoverError(e instanceof Error ? e.message : interfaceText("mcpOAuthDiscoverFailed"));
      }
    } finally {
      if (reqId === discoverReqRef.current) setDiscovering(false);
    }
  }

  async function handleTest() {
    setTestError(null);
    setTestNotice(null);
    clearFieldError("tools");
    const timeoutVal = parseStrictTimeout(timeoutStr);
    if (timeoutVal === null) {
      setFieldErrors((prev) => ({ ...prev, timeout: interfaceText("mcpErrTimeoutInvalid") }));
      return;
    }
    const reqId = ++testReqRef.current;
    setTesting(true);
    try {
      const res = await testAdminMcpService({
        include_policy: true,
        id: isEdit ? id : null,
        url: url.trim(),
        auth,
        header: header.trim() || "Authorization",
        header_format: headerFormat,
        secret: auth === "api_key" && secretInput ? secretInput : null,
        token_env: auth === "env" ? (tokenEnv || envQuery).trim() || null : null,
        oauth:
          auth === "oauth"
            ? {
                authorize_url: authorizeUrl.trim(),
                token_url: tokenUrl.trim(),
                client_id: clientId.trim(),
                scopes: selectedScopes,
                resource: resource.trim() || null,
                registration_url: registrationUrl.trim() || null,
              }
            : null,
        timeout: timeoutVal,
      });
      if (reqId !== testReqRef.current) return;
      const uniqueTools = Array.from(new Set(res.tools));
      setPreviousTools(catalog?.tools ?? []);
      setCatalog({ ...res, tools: uniqueTools });
      setTestNotice(
        uniqueTools.length > 0
          ? interfaceText("mcpTestPassedCount", { count: uniqueTools.length })
          : interfaceText("mcpTestPassedNoTools"),
      );
    } catch (e) {
      if (reqId !== testReqRef.current) return;
      if (e instanceof McpAdminFieldError) {
        setFieldErrors((prev) => ({ ...prev, ...e.fieldErrors }));
        setTestError(e.message);
      } else {
        setTestError(e instanceof Error ? e.message : interfaceText("mcpTestFailed"));
      }
    } finally {
      if (reqId === testReqRef.current) setTesting(false);
    }
  }

  function addManualTools() {
    const added = parseListInput(manualToolsText);
    if (!added.length) return;
    setDisableAll(false);
    setSelectedTools((prev) => Array.from(new Set([...prev, ...added])));
    setManualToolsText("");
    clearFieldError("tools");
  }

  const switchingAwayFromStoredSecret =
    isEdit &&
    ((initial?.auth === "api_key" && Boolean(initial.secret_set) && auth !== "api_key") ||
      (initial?.auth === "oauth" && initialOauthSecretStored && auth !== "oauth"));

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (mixedOAuthEdit) return;
    setFormError(null);
    setFieldErrors({});
    const trimmedId = id.trim();
    if (!trimmedId) {
      setFieldErrors({ id: interfaceText("mcpErrIdRequired") });
      return;
    }
    const timeoutVal = parseStrictTimeout(timeoutStr);
    if (timeoutVal === null) {
      setFieldErrors({ timeout: interfaceText("mcpErrTimeoutInvalid") });
      return;
    }
    const excludeTools = [...changes].filter(([, enabled]) => !enabled).map(([name]) => name);
    const restoreTools = [...changes].filter(([, enabled]) => enabled).map(([name]) => name);
    if (initial && automatic && savedMode === "fixed") {
      const original = new Set(initial.tools);
      for (const name of current) {
        if (!original.has(name) && !excluded.has(name) && !changes.has(name))
          restoreTools.push(name);
      }
    }
    const selectionError =
      mergedTools.length > 64
        ? "mcpToolLimit"
        : changedUrl && confirmedUrl !== url.trim()
          ? "mcpConfirmTools"
          : needsCatalog && !fresh
            ? "mcpCatalogStale"
            : automatic && new TextEncoder().encode(JSON.stringify(excludeTools)).length > 16000
              ? "mcpTooManyExclusions"
              : null;
    if (selectionError) {
      setFieldErrors({ tools: interfaceText(selectionError) });
      return;
    }
    const hasTypedOauthSecret =
      replacingOauthSecret && !clearOauthSecret && Boolean(oauthSecretInput);
    const keepOauthSecretEnv =
      Boolean(initialOauthSecretEnv) && !clearOauthSecret && !hasTypedOauthSecret;

    setSaving(true);
    try {
      const res = await saveAdminMcpService(trimmedId, {
        title: title.trim(),
        description: description.trim(),
        url: url.trim(),
        auth,
        header:
          auth === "api_key" || auth === "env" ? header.trim() || "Authorization" : "Authorization",
        header_format: auth === "api_key" || auth === "env" ? headerFormat : "bearer",
        secret:
          auth === "api_key" && replacingSecret && !clearSecret && secretInput ? secretInput : null,
        clear_secret: (auth === "api_key" && clearSecret) || switchingAwayFromStoredSecret,
        token_env: auth === "env" ? (tokenEnv || envQuery).trim() || null : null,
        oauth:
          auth === "oauth"
            ? {
                authorize_url: authorizeUrl.trim(),
                token_url: tokenUrl.trim(),
                client_id: dynamicRegistration && !clientId.trim() ? "" : clientId.trim(),
                client_secret: hasTypedOauthSecret ? oauthSecretInput : null,
                clear_client_secret: clearOauthSecret && initialOauthSecretStored,
                client_secret_env: keepOauthSecretEnv ? initialOauthSecretEnv : null,
                scopes: selectedScopes,
                resource: resource.trim() || null,
                registration_url: registrationUrl.trim() || null,
                dynamic_registration: dynamicRegistration,
              }
            : null,
        tools: mergedTools,
        tool_mode: toolMode,
        revision: initial?.revision,
        catalog_revision: needsCatalog ? catalog?.catalog_revision : undefined,
        exclude_tools: automatic ? excludeTools : [],
        restore_tools: automatic ? restoreTools : [],
        confirm_destination: changedUrl && confirmedUrl === url.trim(),
        disable_all: disabling,
        default: isDefault,
        timeout: timeoutVal,
        if_absent: !isEdit && !initial,
      });
      onSaved(res.service, mode);
    } catch (err) {
      if (err instanceof McpAdminFieldError) {
        setFieldErrors(err.fieldErrors);
        setConflict(err.status === 409);
      } else {
        setFormError(err instanceof Error ? err.message : interfaceText("mcpSaveFailed"));
      }
    } finally {
      setSaving(false);
    }
  }

  const cipherMissing = !capabilities.cipher_configured;
  const oauthMissingState =
    capabilities.cipher_configured && !capabilities.oauth_state_secret_configured;
  const isLegacyAuth = auth === "bearer" || auth === "github" || auth === "databricks";

  const authOptions: {
    value: AdminMcpAuth;
    label: string;
    disabled?: boolean;
    title?: string;
  }[] = [
    { value: "none", label: interfaceText("mcpAuthNone") },
    {
      value: "api_key",
      label: interfaceText("mcpAuthApiKey"),
      disabled: cipherMissing,
      title: cipherMissing ? interfaceText("mcpCipherRequiredHint") : undefined,
    },
    {
      value: "oauth",
      label: interfaceText("mcpAuthOAuth"),
      disabled: cipherMissing || oauthMissingState,
      title: cipherMissing
        ? interfaceText("mcpCipherRequiredHint")
        : oauthMissingState
          ? interfaceText("mcpOAuthStateRequiredHint")
          : undefined,
    },
    { value: "env", label: interfaceText("mcpAuthEnv") },
  ];

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        {...settingsOverlayProps(MCP_SERVICES_ENTRY, "add")}
        className={cn(
          "flex max-h-[92vh] w-full flex-col gap-0 overflow-clip p-0",
          "max-sm:fixed max-sm:inset-x-0 max-sm:left-0 max-sm:right-0 max-sm:top-auto max-sm:bottom-0 max-sm:max-w-full max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-b-none max-sm:rounded-t-2xl sm:max-w-[620px]",
        )}
      >
        <DialogHeader className="shrink-0 border-b border-border px-5 py-4">
          <DialogTitle>
            {isEdit
              ? interfaceText("mcpFormEditTitle", { title: initial?.title || id })
              : interfaceText("mcpFormAddTitle")}
          </DialogTitle>
          <DialogDescription className="text-xs text-muted-foreground">
            {interfaceText("mcpFormSubtitle")}
          </DialogDescription>
        </DialogHeader>

        <form
          onSubmit={(e) => void handleSubmit(e)}
          onPaste={(e) => {
            if (isEdit) return;
            const pasted = e.clipboardData?.getData("text");
            if (!pasted) return;
            if (applyPastedCommand(pasted, "form-paste")) {
              e.preventDefault();
            }
          }}
          className="flex min-h-0 flex-1 flex-col"
        >
          <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
            {formError && (
              <p
                role="alert"
                className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive"
              >
                {formError}
              </p>
            )}

            {!isEdit && (
              <div className="space-y-1.5 rounded-md border border-border bg-muted/20 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label htmlFor="mcp-f-paste" className="text-xs font-medium text-foreground">
                    {interfaceText("mcpPasteCommandLabel")}
                  </label>
                  <span className="font-mono text-[11px] text-muted-foreground">
                    claude / codex mcp add
                  </span>
                </div>
                <div className="flex flex-col gap-2 sm:flex-row sm:items-start">
                  <Textarea
                    id="mcp-f-paste"
                    {...settingsControlProps(MCP_SERVICES_ENTRY, "pasteCommand")}
                    aria-label={undefined}
                    rows={2}
                    spellCheck={false}
                    autoComplete="off"
                    className="min-h-[52px] flex-1 resize-y font-mono text-xs"
                    value={pasteInput}
                    placeholder={interfaceText("mcpPasteCommandPlaceholder")}
                    onChange={(e) => {
                      setPasteInput(e.target.value);
                      setPasteNotice(null);
                      setPasteWarning(null);
                      setPasteError(null);
                    }}
                    onPaste={(e) => {
                      const pasted = e.clipboardData?.getData("text");
                      if (!pasted) return;
                      e.preventDefault();
                      e.stopPropagation();
                      applyPastedCommand(pasted, "paste-box");
                    }}
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="shrink-0 sm:mt-0.5"
                    disabled={!pasteInput.trim()}
                    {...settingsControlProps(MCP_SERVICES_ENTRY, "applyCommand")}
                    aria-label={undefined}
                    onClick={() => applyPastedCommand(pasteInput, "apply-button")}
                  >
                    {interfaceText("mcpPasteCommandApply")}
                  </Button>
                </div>
                {pasteNotice && (
                  <p
                    role="status"
                    className="flex items-start gap-1 text-xs text-emerald-700 dark:text-emerald-400"
                  >
                    <CheckCircle2Icon className="mt-0.5 size-3.5 shrink-0" />
                    <span>{pasteNotice}</span>
                  </p>
                )}
                {pasteWarning && (
                  <p
                    role="status"
                    className="flex items-start gap-1 text-xs text-amber-700 dark:text-amber-400"
                  >
                    <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
                    <span>{pasteWarning}</span>
                  </p>
                )}
                {pasteError && (
                  <p role="alert" className="flex items-start gap-1 text-xs text-destructive">
                    <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
                    <span>{pasteError}</span>
                  </p>
                )}
              </div>
            )}

            {/* Name */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <label htmlFor="mcp-f-title" className="pt-1.5 text-sm font-medium">
                {interfaceText("mcpFieldName")}
              </label>
              <div>
                <Input
                  id="mcp-f-title"
                  value={title}
                  placeholder="Docs search"
                  aria-invalid={Boolean(fieldErrors.title)}
                  aria-describedby={describedByFor("title")}
                  onChange={(e) => {
                    const next = e.target.value;
                    setTitle(next);
                    clearFieldError("title");
                    if (!isEdit && !idTouched) {
                      setId(slugifyId(next));
                      clearFieldError("id");
                    }
                  }}
                />
                {renderFieldError("title")}
              </div>
            </div>

            {/* ID */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <label htmlFor="mcp-f-id" className="pt-1.5 text-sm font-medium">
                {interfaceText("mcpFieldId")}
              </label>
              <div>
                <Input
                  id="mcp-f-id"
                  className="font-mono text-xs"
                  value={id}
                  readOnly={isEdit}
                  disabled={isEdit}
                  placeholder="docs"
                  aria-invalid={Boolean(fieldErrors.id)}
                  aria-describedby={describedByFor("id")}
                  onChange={(e) => {
                    setIdTouched(true);
                    setId(e.target.value);
                    clearFieldError("id");
                  }}
                />
                {renderFieldError("id")}
                <p className="mt-1 text-xs text-muted-foreground">
                  {isEdit
                    ? interfaceText("mcpFieldIdFixed")
                    : interfaceText("mcpFieldIdHint", { id: id || "docs" })}
                </p>
              </div>
            </div>

            {/* Description */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <label htmlFor="mcp-f-desc" className="pt-1.5 text-sm font-medium">
                {interfaceText("mcpFieldDescription")}
              </label>
              <div>
                <Input
                  id="mcp-f-desc"
                  value={description}
                  placeholder="Search team documentation"
                  aria-invalid={Boolean(fieldErrors.description)}
                  aria-describedby={describedByFor("description")}
                  onChange={(e) => {
                    setDescription(e.target.value);
                    clearFieldError("description");
                  }}
                />
                {renderFieldError("description")}
              </div>
            </div>

            {/* URL */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <label htmlFor="mcp-f-url" className="pt-1.5 text-sm font-medium">
                {interfaceText("mcpFieldUrl")}
              </label>
              <div>
                <Input
                  id="mcp-f-url"
                  className="font-mono text-xs"
                  value={url}
                  placeholder="https://mcp.example.com/mcp or http://host.lan:8811/mcp"
                  aria-invalid={Boolean(fieldErrors.url)}
                  aria-describedby={describedByFor("url")}
                  onChange={(e) => {
                    setUrl(e.target.value);
                    clearFieldError("url");
                  }}
                />
                {renderFieldError("url")}
                <p className="mt-1 text-xs text-muted-foreground">
                  {interfaceText("mcpFieldUrlHint")}
                </p>
              </div>
            </div>

            {/* Auth selector */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <span className="pt-1.5 text-sm font-medium">{interfaceText("mcpFieldAuth")}</span>
              <div>
                <div
                  role="group"
                  aria-label={interfaceText("mcpFieldAuth")}
                  className="inline-flex flex-wrap gap-1 rounded-lg border border-border bg-muted/40 p-1"
                >
                  {authOptions.map((opt) => (
                    <button
                      key={opt.value}
                      type="button"
                      disabled={opt.disabled}
                      title={opt.title}
                      aria-pressed={auth === opt.value}
                      onClick={() => {
                        if (initial?.auth === "oauth" && auth !== opt.value) {
                          if (auth === "oauth") oauthToolDraft.current = changes;
                          setChanges(opt.value === "oauth" ? oauthToolDraft.current : new Map());
                        }
                        setAuth(opt.value);
                        clearFieldError("auth");
                      }}
                      className={cn(
                        "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                        auth === opt.value
                          ? "bg-background text-foreground shadow-xs"
                          : "text-muted-foreground hover:text-foreground",
                        opt.disabled && "cursor-not-allowed opacity-45",
                      )}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
                {renderFieldError("auth")}
                {isLegacyAuth && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {interfaceText("mcpLegacyAuthNotice", { auth })}
                  </p>
                )}
                {switchingAwayFromStoredSecret && (
                  <p className="mt-1 text-xs text-amber-700 dark:text-amber-400">
                    {interfaceText("mcpAuthSwitchClearsSecret")}
                  </p>
                )}
                {cipherMissing && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {interfaceText("mcpCipherRequiredHint")}
                  </p>
                )}
                {oauthMissingState && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {interfaceText("mcpOAuthStateRequiredHint")}
                  </p>
                )}
              </div>
            </div>

            {/* Shared Header + Format controls for API key and Server env */}
            {(auth === "api_key" || auth === "env") && (
              <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
                <label htmlFor="mcp-f-header" className="pt-1.5 text-sm font-medium">
                  {interfaceText("mcpFieldHeader")}
                </label>
                <div className="flex flex-wrap items-center gap-2">
                  <Input
                    id="mcp-f-header"
                    className="min-w-[160px] flex-1 font-mono text-xs"
                    value={header}
                    placeholder="Authorization"
                    aria-invalid={Boolean(fieldErrors.header)}
                    aria-describedby={describedByFor("header")}
                    onChange={(e) => {
                      setHeader(e.target.value);
                      clearFieldError("header");
                    }}
                  />
                  <div
                    role="group"
                    aria-label={interfaceText("mcpFieldHeaderFormat")}
                    className="inline-flex rounded-md border border-border bg-muted/40 p-0.5"
                  >
                    {(["bearer", "raw"] as const).map((fmt) => (
                      <button
                        key={fmt}
                        type="button"
                        aria-pressed={headerFormat === fmt}
                        onClick={() => setHeaderFormat(fmt)}
                        className={cn(
                          "rounded-sm px-2 py-1 text-xs",
                          headerFormat === fmt
                            ? "bg-background font-medium text-foreground shadow-xs"
                            : "text-muted-foreground",
                        )}
                      >
                        {fmt === "bearer" ? "Bearer" : interfaceText("mcpHeaderRaw")}
                      </button>
                    ))}
                  </div>
                  {renderFieldError("header")}
                </div>
              </div>
            )}

            {/* API key / token secret */}
            {auth === "api_key" && (
              <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
                <label htmlFor="mcp-f-secret" className="pt-1.5 text-sm font-medium">
                  {interfaceText("mcpFieldSecret")}
                </label>
                <div>
                  {isEdit && initial?.secret_set && !replacingSecret && !clearSecret ? (
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/10 px-2.5 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-400">
                        <CheckCircle2Icon className="size-3.5" />
                        {interfaceText("mcpSecretSaved")}
                      </span>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => {
                          setReplacingSecret(true);
                          setClearSecret(false);
                        }}
                      >
                        {interfaceText("mcpSecretReplace")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        className="text-destructive"
                        onClick={() => {
                          setClearSecret(true);
                          setReplacingSecret(false);
                          setSecretInput("");
                        }}
                      >
                        {interfaceText("mcpSecretClear")}
                      </Button>
                    </div>
                  ) : clearSecret ? (
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-amber-700 dark:text-amber-400">
                        {interfaceText("mcpSecretWillClear")}
                      </span>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => setClearSecret(false)}
                      >
                        {interfaceText("mcpSecretKeep")}
                      </Button>
                    </div>
                  ) : (
                    <div className="space-y-1">
                      <div className="flex gap-2">
                        <Input
                          id="mcp-f-secret"
                          type="password"
                          autoComplete="off"
                          value={secretInput}
                          placeholder={interfaceText("mcpSecretPlaceholder")}
                          aria-invalid={Boolean(fieldErrors.secret)}
                          aria-describedby={describedByFor("secret")}
                          onChange={(e) => {
                            setSecretInput(e.target.value);
                            clearFieldError("secret");
                          }}
                        />
                        {isEdit && initial?.secret_set && (
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setReplacingSecret(false);
                              setSecretInput("");
                            }}
                          >
                            {interfaceText("mcpCancel")}
                          </Button>
                        )}
                      </div>
                      <p className="text-xs text-muted-foreground">
                        {interfaceText("mcpSecretNeverShownHint")}
                      </p>
                    </div>
                  )}
                  {renderFieldError("secret")}
                </div>
              </div>
            )}

            {/* OAuth fields */}
            {auth === "oauth" && (
              <div className="space-y-3 rounded-md border border-border bg-muted/20 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-medium text-foreground">
                    {interfaceText("mcpOAuthSectionTitle")}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={discovering}
                    onClick={() => void handleDiscoverOAuth()}
                  >
                    {discovering ? (
                      <Loader2Icon className="size-3.5 animate-spin" />
                    ) : (
                      <SparklesIcon className="size-3.5" />
                    )}
                    {interfaceText("mcpOAuthDiscover")}
                  </Button>
                </div>
                <p className="text-xs text-muted-foreground">
                  {interfaceText("mcpOAuthCallbackOriginHint")}
                </p>
                {discoverNote && (
                  <p role="status" className="text-xs text-emerald-700 dark:text-emerald-400">
                    {discoverNote}
                  </p>
                )}
                {discoverError && (
                  <p role="alert" className="text-xs text-destructive">
                    {discoverError}
                  </p>
                )}
                {renderFieldError("oauth")}

                <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                  <label htmlFor="mcp-f-auth-url" className="pt-1.5 text-xs font-medium">
                    {interfaceText("mcpOAuthAuthorizeUrl")}
                  </label>
                  <div>
                    <Input
                      id="mcp-f-auth-url"
                      className="font-mono text-xs"
                      value={authorizeUrl}
                      placeholder="https://auth.example.com/authorize"
                      aria-invalid={Boolean(fieldErrors["oauth.authorize_url"])}
                      aria-describedby={describedByFor("oauth.authorize_url")}
                      onChange={(e) => {
                        setAuthorizeUrl(e.target.value);
                        clearFieldError("oauth.authorize_url");
                      }}
                    />
                    {renderFieldError("oauth.authorize_url")}
                  </div>
                </div>

                <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                  <label htmlFor="mcp-f-token-url" className="pt-1.5 text-xs font-medium">
                    {interfaceText("mcpOAuthTokenUrl")}
                  </label>
                  <div>
                    <Input
                      id="mcp-f-token-url"
                      className="font-mono text-xs"
                      value={tokenUrl}
                      placeholder="https://auth.example.com/token"
                      aria-invalid={Boolean(fieldErrors["oauth.token_url"])}
                      aria-describedby={describedByFor("oauth.token_url")}
                      onChange={(e) => {
                        setTokenUrl(e.target.value);
                        clearFieldError("oauth.token_url");
                      }}
                    />
                    {renderFieldError("oauth.token_url")}
                  </div>
                </div>

                <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                  <label htmlFor="mcp-f-scopes" className="pt-1.5 text-xs font-medium">
                    {interfaceText("mcpOAuthScopes")}
                  </label>
                  <div className="space-y-2">
                    <Input
                      id="mcp-f-scopes"
                      className="font-mono text-xs"
                      value={scopesText}
                      placeholder="read write"
                      onChange={(e) => setScopesText(e.target.value)}
                    />
                    {supportedScopes.length > 0 && (
                      <div className="space-y-1 text-xs">
                        <p>{interfaceText("mcpOAuthSupportedScopes")}</p>
                        <SettingsDataRegion
                          entry={MCP_SERVICES_ENTRY}
                          region="scopes"
                          className="space-y-1"
                        >
                          {supportedScopes.map((scope) => (
                            <div key={scope} data-settings-region-row>
                              <label className="flex min-h-7 cursor-pointer items-center gap-2">
                                <Checkbox
                                  data-settings-row-action="select"
                                  aria-describedby={
                                    scope === "offline_access" ? "mcp-offline-hint" : undefined
                                  }
                                  checked={selectedScopes.includes(scope)}
                                  onCheckedChange={(checked) => {
                                    const selected = selectedScopes.filter((s) => s !== scope);
                                    setScopesText(
                                      (checked === true ? [...selected, scope] : selected).join(
                                        " ",
                                      ),
                                    );
                                  }}
                                />
                                <span className="min-w-0 break-all">{scope}</span>
                              </label>
                              {scope === "offline_access" && (
                                <p id="mcp-offline-hint" className="pl-5 text-muted-foreground">
                                  <strong className="font-medium text-foreground">
                                    {interfaceText("mcpOAuthRecommended")}
                                  </strong>{" "}
                                  {interfaceText("mcpOAuthOfflineHint")}
                                </p>
                              )}
                            </div>
                          ))}
                        </SettingsDataRegion>
                      </div>
                    )}
                  </div>
                </div>

                {(registrationUrl || fieldErrors["oauth.registration_url"]) && (
                  <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                    <span className="pt-0.5 text-xs font-medium">
                      {interfaceText("mcpOAuthDcr")}
                    </span>
                    <div>
                      {registrationUrl && (
                        <label className="flex items-center gap-2 text-xs text-muted-foreground">
                          <Switch
                            aria-label={interfaceText("mcpOAuthDcr")}
                            checked={dynamicRegistration}
                            onCheckedChange={(next) => {
                              setDynamicRegistration(next);
                              clearFieldError("oauth.registration_url");
                              clearFieldError("oauth.client_id");
                            }}
                          />
                          <span>{interfaceText("mcpOAuthDcrHint")}</span>
                        </label>
                      )}
                      {renderFieldError("oauth.registration_url")}
                    </div>
                  </div>
                )}

                {dynamicRegistration && !clientId.trim() && renderFieldError("oauth.client_id")}

                {(!dynamicRegistration || Boolean(clientId.trim())) && (
                  <>
                    <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                      <label htmlFor="mcp-f-client-id" className="pt-1.5 text-xs font-medium">
                        {interfaceText("mcpOAuthClientId")}
                      </label>
                      <div>
                        <Input
                          id="mcp-f-client-id"
                          className="font-mono text-xs"
                          value={clientId}
                          placeholder="client-id"
                          aria-invalid={Boolean(fieldErrors["oauth.client_id"])}
                          aria-describedby={describedByFor("oauth.client_id")}
                          onChange={(e) => {
                            setClientId(e.target.value);
                            clearFieldError("oauth.client_id");
                          }}
                        />
                        {renderFieldError("oauth.client_id")}
                      </div>
                    </div>

                    <div className="grid gap-1 sm:grid-cols-[120px_1fr] sm:items-start sm:gap-2">
                      <label htmlFor="mcp-f-client-secret" className="pt-1.5 text-xs font-medium">
                        {interfaceText("mcpOAuthClientSecret")}
                      </label>
                      <div>
                        {isEdit &&
                        initialHasAnyOauthSecret &&
                        !replacingOauthSecret &&
                        !clearOauthSecret ? (
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/10 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-400">
                              <CheckCircle2Icon className="size-3.5" />
                              {initialOauthSecretEnv && !initialOauthSecretStored
                                ? interfaceText("mcpOAuthClientSecretEnvBadge", {
                                    name: initialOauthSecretEnv,
                                  })
                                : interfaceText("mcpSecretSaved")}
                            </span>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                setReplacingOauthSecret(true);
                                setClearOauthSecret(false);
                              }}
                            >
                              {interfaceText("mcpSecretReplace")}
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="text-destructive"
                              onClick={() => {
                                setClearOauthSecret(true);
                                setReplacingOauthSecret(false);
                                setOauthSecretInput("");
                              }}
                            >
                              {interfaceText("mcpSecretClear")}
                            </Button>
                          </div>
                        ) : clearOauthSecret ? (
                          <div className="flex items-center gap-2">
                            <span className="text-xs text-amber-700 dark:text-amber-400">
                              {interfaceText("mcpSecretWillClear")}
                            </span>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              onClick={() => setClearOauthSecret(false)}
                            >
                              {interfaceText("mcpSecretKeep")}
                            </Button>
                          </div>
                        ) : (
                          <div className="space-y-1">
                            <div className="flex gap-2">
                              <Input
                                id="mcp-f-client-secret"
                                type="password"
                                autoComplete="off"
                                value={oauthSecretInput}
                                placeholder={interfaceText("mcpOAuthClientSecretOptional")}
                                aria-invalid={Boolean(fieldErrors["oauth.client_secret"])}
                                aria-describedby={describedByFor("oauth.client_secret")}
                                onChange={(e) => {
                                  setOauthSecretInput(e.target.value);
                                  clearFieldError("oauth.client_secret");
                                }}
                              />
                              {isEdit && initialHasAnyOauthSecret && (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="ghost"
                                  onClick={() => {
                                    setReplacingOauthSecret(false);
                                    setOauthSecretInput("");
                                  }}
                                >
                                  {interfaceText("mcpCancel")}
                                </Button>
                              )}
                            </div>
                            {isEdit && initialOauthSecretEnv && (
                              <p className="text-xs text-muted-foreground">
                                {interfaceText("mcpOAuthClientSecretEnvReplaceHint")}
                              </p>
                            )}
                          </div>
                        )}
                        {renderFieldError("oauth.client_secret")}
                      </div>
                    </div>
                  </>
                )}
              </div>
            )}

            {/* Server env combobox */}
            {auth === "env" && (
              <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
                <label htmlFor="mcp-f-env" className="pt-1.5 text-sm font-medium">
                  {interfaceText("mcpFieldTokenEnv")}
                </label>
                <div ref={envComboRef} className="relative">
                  <Input
                    id="mcp-f-env"
                    role="combobox"
                    aria-expanded={envMenuOpen}
                    aria-autocomplete="list"
                    aria-controls="mcp-env-listbox"
                    aria-activedescendant={
                      envMenuOpen && !envLoading && clampedEnvActiveIdx >= 0
                        ? `mcp-env-opt-${clampedEnvActiveIdx}`
                        : undefined
                    }
                    autoComplete="off"
                    className="font-mono text-xs"
                    value={envQuery}
                    placeholder={interfaceText("mcpEnvPlaceholder")}
                    aria-invalid={Boolean(fieldErrors.token_env)}
                    aria-describedby={describedByFor("token_env")}
                    onFocus={() => setEnvMenuOpen(true)}
                    onBlur={(e) => {
                      if (!envComboRef.current?.contains(e.relatedTarget as Node | null)) {
                        setEnvMenuOpen(false);
                      }
                    }}
                    onKeyDown={(e) => {
                      if (!envMenuOpen && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                        setEnvMenuOpen(true);
                        return;
                      }
                      if (e.key === "ArrowDown") {
                        e.preventDefault();
                        setEnvActiveIdx((i) =>
                          Math.min(i + 1, Math.max(0, filteredEnvNames.length - 1)),
                        );
                      } else if (e.key === "ArrowUp") {
                        e.preventDefault();
                        setEnvActiveIdx((i) => Math.max(i - 1, 0));
                      } else if (
                        e.key === "Enter" &&
                        envMenuOpen &&
                        clampedEnvActiveIdx >= 0 &&
                        filteredEnvNames[clampedEnvActiveIdx]
                      ) {
                        e.preventDefault();
                        const picked = filteredEnvNames[clampedEnvActiveIdx];
                        setTokenEnv(picked);
                        setEnvQuery(picked);
                        setEnvMenuOpen(false);
                        clearFieldError("token_env");
                      } else if (e.key === "Escape") {
                        setEnvMenuOpen(false);
                      }
                    }}
                    onChange={(e) => {
                      setEnvQuery(e.target.value);
                      setTokenEnv(e.target.value);
                      setEnvActiveIdx(0);
                      setEnvMenuOpen(true);
                      clearFieldError("token_env");
                    }}
                  />
                  {envMenuOpen && (
                    <div
                      id="mcp-env-listbox"
                      role="listbox"
                      className="menu-surface absolute inset-x-0 top-[calc(100%+4px)] z-30 max-h-44 overflow-y-auto rounded-md border border-border bg-popover p-1 shadow-md"
                    >
                      {envLoading ? (
                        <div className="px-2 py-1.5 text-xs text-muted-foreground">
                          {interfaceText("mcpEnvLoading")}
                        </div>
                      ) : filteredEnvNames.length === 0 ? (
                        <div className="px-2 py-1.5 text-xs text-muted-foreground">
                          {interfaceText("mcpEnvNoMatch")}
                        </div>
                      ) : (
                        filteredEnvNames.map((name, idx) => (
                          <button
                            key={name}
                            id={`mcp-env-opt-${idx}`}
                            type="button"
                            role="option"
                            aria-selected={idx === clampedEnvActiveIdx || name === tokenEnv}
                            onMouseDown={(ev) => ev.preventDefault()}
                            onMouseEnter={() => setEnvActiveIdx(idx)}
                            onClick={() => {
                              setTokenEnv(name);
                              setEnvQuery(name);
                              setEnvMenuOpen(false);
                              clearFieldError("token_env");
                            }}
                            className={cn(
                              "flex w-full items-center justify-between gap-2 rounded-sm px-2 py-1 text-left font-mono text-xs",
                              idx === clampedEnvActiveIdx || name === tokenEnv
                                ? "bg-accent text-accent-foreground"
                                : "hover:bg-accent/60",
                            )}
                          >
                            <span className="truncate">{name}</span>
                            <span className="inline-flex shrink-0 items-center gap-1 font-sans text-[11px] text-emerald-700 dark:text-emerald-400">
                              <CheckCircle2Icon className="size-3" />
                              {interfaceText("mcpEnvSetBadge")}
                            </span>
                          </button>
                        ))
                      )}
                    </div>
                  )}
                  {renderFieldError("token_env")}
                  <p className="mt-1 flex items-center gap-1 text-xs text-muted-foreground">
                    <KeyRoundIcon className="size-3 shrink-0" />
                    <span>{interfaceText("mcpEnvHint")}</span>
                  </p>
                </div>
              </div>
            )}

            {/* Tools */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <span className="pt-1.5 text-sm font-medium">{interfaceText("mcpFieldTools")}</span>
              <div className="space-y-2">
                {!mixedOAuthEdit && oauthTestHint && (
                  <p className="text-xs text-muted-foreground">{oauthTestHint}</p>
                )}
                {showTest && (
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={testing || (auth === "api_key" && clearSecret)}
                      onClick={() => void handleTest()}
                    >
                      {testing && <Loader2Icon className="size-3.5 animate-spin" />}
                      {interfaceText("mcpTestConnection")}
                    </Button>
                    {testing && (
                      <span className="text-xs text-muted-foreground">
                        {interfaceText("mcpListingTools")}
                      </span>
                    )}
                  </div>
                )}

                {testNotice && (
                  <p
                    role="status"
                    className="flex items-center gap-1 text-xs text-emerald-700 dark:text-emerald-400"
                  >
                    <CheckCircle2Icon className="size-3.5 shrink-0" />
                    <span>{testNotice}</span>
                  </p>
                )}
                {testError && (
                  <p role="alert" className="flex items-start gap-1 text-xs text-destructive">
                    <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
                    <span>{testError}</span>
                  </p>
                )}

                {showTest && testError && (
                  <p className="text-xs text-muted-foreground">
                    {interfaceText(catalog ? "mcpCatalogStale" : "mcpNoCatalog")}
                  </p>
                )}
                <div className="flex flex-wrap items-center gap-2">
                  <div
                    role="group"
                    aria-label={interfaceText("mcpSelectionMode")}
                    className="inline-flex rounded-md border p-0.5"
                  >
                    {(["automatic", "fixed"] as const).map((choice) => (
                      <Button
                        key={choice}
                        type="button"
                        size="sm"
                        {...settingsControlProps(
                          MCP_SERVICES_ENTRY,
                          choice === "automatic" ? "toolAuto" : "toolFixed",
                        )}
                        aria-label={undefined}
                        aria-pressed={toolMode === choice}
                        variant={toolMode === choice ? "secondary" : "ghost"}
                        disabled={testing || (isEdit && choice !== savedMode && !fresh)}
                        onClick={() => {
                          setConfirming(false);
                          if (choice === toolMode) return;
                          setDisableAll(false);
                          if (choice === "automatic" && initial && savedMode === "fixed") {
                            setConfirming(true);
                            return;
                          }
                          if (choice === "fixed" && savedMode === "automatic" && initial) {
                            setSelectedTools([...current].filter(isToolSelected));
                          }
                          setChanges(new Map());
                          setToolMode(choice);
                          clearFieldError("tools");
                        }}
                      >
                        {interfaceText(choice === "automatic" ? "mcpToolAuto" : "mcpToolFixed")}
                      </Button>
                    ))}
                  </div>
                  {dirty && (
                    <span className="text-xs text-amber-700 dark:text-amber-300">
                      {interfaceText("mcpUnsaved")}
                    </span>
                  )}
                  {dirty && (
                    <Button
                      type="button"
                      variant="link"
                      size="sm"
                      {...settingsControlProps(MCP_SERVICES_ENTRY, "restoreToolSelection")}
                      aria-label={undefined}
                      onClick={restoreSelection}
                    >
                      {interfaceText("mcpRestoreSelection")}
                    </Button>
                  )}
                </div>
                <p className="text-xs leading-relaxed text-muted-foreground">
                  {interfaceText(automatic || confirming ? "mcpAutoWarning" : "mcpFixedHint")}
                  {isEdit && !fresh && showTest && <> {interfaceText("mcpSwitchHint")}</>}
                </p>
                {confirming && (
                  <div className="flex flex-wrap gap-2">
                    <Button
                      type="button"
                      size="sm"
                      {...settingsControlProps(MCP_SERVICES_ENTRY, "enableAutomaticTools")}
                      aria-label={undefined}
                      disabled={!fresh}
                      onClick={() => {
                        const decisions = new Map<string, boolean>();
                        for (const name of current) {
                          if (!fixed.has(name)) decisions.set(name, false);
                          else if (!initial?.tools.includes(name)) decisions.set(name, true);
                        }
                        setChanges(decisions);
                        setToolMode("automatic");
                        setConfirming(false);
                      }}
                    >
                      {interfaceText("mcpUseAutomatic")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      {...settingsControlProps(MCP_SERVICES_ENTRY, "keepFixedTools")}
                      aria-label={undefined}
                      onClick={() => setConfirming(false)}
                    >
                      {interfaceText("mcpSwitchBack")}
                    </Button>
                  </div>
                )}
                {initial && savedMode === "automatic" && automatic && !fresh && !testing && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    {...settingsControlProps(MCP_SERVICES_ENTRY, "disableAllTools")}
                    aria-label={undefined}
                    onClick={() => {
                      setToolMode("fixed");
                      setSelectedTools([]);
                      setChanges(new Map());
                      setManualToolsText("");
                      setDisableAll(true);
                    }}
                  >
                    {interfaceText("mcpDisableTools")}
                  </Button>
                )}
                {disableAll && !fixed.size && !manualToolsText.trim() && (
                  <p role="status" className="text-xs text-amber-800 dark:text-amber-300">
                    {interfaceText("mcpDisableNotice")}
                  </p>
                )}
                {changedUrl && (
                  <label className="flex items-center gap-2 text-xs">
                    <input
                      type="checkbox"
                      {...settingsControlProps(MCP_SERVICES_ENTRY, "confirmToolsForNewUrl")}
                      aria-label={undefined}
                      checked={confirmedUrl === url.trim()}
                      onChange={(e) => setConfirmedUrl(e.target.checked ? url.trim() : "")}
                    />
                    {interfaceText("mcpConfirmTools")}
                  </label>
                )}
                {names.length > 0 ? (
                  <div className="min-w-0 rounded-md border border-border">
                    <div className="space-y-1 border-b bg-muted/30 p-2">
                      <Input
                        type="search"
                        {...settingsControlProps(MCP_SERVICES_ENTRY, "toolSearch")}
                        aria-label={interfaceText("mcpToolSearch")}
                        placeholder={interfaceText("mcpToolSearch")}
                        value={filter}
                        onChange={(e) => setFilter(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") e.preventDefault();
                        }}
                      />
                      <div className="flex flex-wrap items-center gap-x-2 text-xs">
                        <span aria-live="polite" className="mr-auto font-medium tabular-nums">
                          {interfaceText("mcpToolCount", {
                            selected: names.filter(
                              (name) => (!automatic || current.has(name)) && isToolSelected(name),
                            ).length,
                            total: automatic ? current.size : names.length,
                          })}
                        </span>
                        {[true, false].map((enable) => (
                          <Button
                            type="button"
                            key={String(enable)}
                            variant="link"
                            className="h-8 px-0 text-xs"
                            {...settingsControlProps(
                              MCP_SERVICES_ENTRY,
                              enable ? "selectToolMatches" : "clearToolMatches",
                            )}
                            aria-label={undefined}
                            disabled={!availableMatches.length}
                            onClick={() => selectNames(availableMatches, enable)}
                          >
                            {interfaceText(enable ? "mcpSelectMatches" : "mcpClearMatches")}
                          </Button>
                        ))}
                      </div>
                    </div>
                    <div className="max-h-48 overflow-y-auto overscroll-contain px-2">
                      {!matches.length && (
                        <p className="py-3 text-xs">{interfaceText("mcpNoMatches")}</p>
                      )}
                      {matches.map((name) => (
                        <label
                          key={name}
                          className="flex min-h-8 cursor-pointer items-center gap-2 py-1 text-xs max-sm:min-h-10"
                        >
                          <input
                            type="checkbox"
                            className="size-4 shrink-0 accent-primary"
                            aria-label={name}
                            disabled={!selectable(name)}
                            checked={isToolSelected(name) && (!automatic || current.has(name))}
                            onChange={(e) => selectNames([name], e.target.checked)}
                          />
                          <span className="min-w-0 flex-1 break-all font-mono">{name}</span>
                          {catalog && !current.has(name) ? (
                            <span className="text-muted-foreground">
                              {interfaceText("mcpMissingTool")}
                            </span>
                          ) : prior.size > 0 && !prior.has(name) ? (
                            <span className="text-emerald-700 dark:text-emerald-400">
                              {interfaceText("mcpNewTool")}
                            </span>
                          ) : null}
                        </label>
                      ))}
                    </div>
                  </div>
                ) : showTest && !testNotice ? (
                  <p className="text-xs text-muted-foreground">
                    {interfaceText("mcpToolsEmptyHint")}
                  </p>
                ) : null}
                {catalog && names.some((name) => !current.has(name)) && (
                  <p className="text-xs text-muted-foreground">{interfaceText("mcpMissingHint")}</p>
                )}
                {!automatic && (
                  <div className="flex gap-2">
                    <Input
                      aria-label={interfaceText("mcpManualToolsLabel")}
                      className="font-mono text-xs"
                      value={manualToolsText}
                      placeholder={interfaceText("mcpManualToolsPlaceholder")}
                      onChange={(e) => setManualToolsText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          addManualTools();
                        }
                      }}
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={!manualToolsText.trim()}
                      onClick={addManualTools}
                    >
                      {interfaceText("mcpAddTool")}
                    </Button>
                  </div>
                )}
                {!automatic && fixed.size > 64 && (
                  <p role="alert" className="text-xs text-destructive">
                    {interfaceText("mcpToolLimit")}
                  </p>
                )}
                {conflict && onReload && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    {...settingsControlProps(MCP_SERVICES_ENTRY, "reloadSavedSettings")}
                    aria-label={undefined}
                    onClick={() =>
                      void onReload().catch(() => setFormError(interfaceText("mcpAdminLoadFailed")))
                    }
                  >
                    {interfaceText("mcpReloadSelection")}
                  </Button>
                )}
                {!mixedOAuthEdit && renderFieldError("tools")}
              </div>
            </div>

            {/* New sessions default */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-center sm:gap-3">
              <span className="text-sm font-medium">{interfaceText("mcpFieldNewSessions")}</span>
              <label className="flex items-center gap-2 text-xs text-muted-foreground">
                <Switch
                  aria-label={interfaceText("mcpOnForNewSessions")}
                  checked={isDefault}
                  onCheckedChange={setIsDefault}
                />
                <span>{interfaceText("mcpStartNewSessionsWithService")}</span>
              </label>
            </div>

            {/* Timeout */}
            <div className="grid gap-1 sm:grid-cols-[132px_1fr] sm:items-start sm:gap-3">
              <label htmlFor="mcp-f-timeout" className="pt-1.5 text-sm font-medium">
                {interfaceText("mcpFieldTimeout")}
              </label>
              <div>
                <div className="flex items-center gap-2">
                  <Input
                    id="mcp-f-timeout"
                    className="w-24"
                    inputMode="numeric"
                    value={timeoutStr}
                    aria-invalid={Boolean(fieldErrors.timeout)}
                    aria-describedby={describedByFor("timeout")}
                    onChange={(e) => {
                      setTimeoutStr(e.target.value);
                      clearFieldError("timeout");
                    }}
                  />
                  <span className="text-xs text-muted-foreground">
                    {interfaceText("mcpTimeoutSeconds")}
                  </span>
                </div>
                {renderFieldError("timeout")}
              </div>
            </div>
          </div>

          {auth === "oauth" && initial && savedOAuth && (scopesChanged || restoreConnection) && (
            <div className="flex items-center gap-2 border-t border-border px-5 py-2 text-xs text-amber-800 dark:text-amber-300">
              <p role="status">
                {(destinationChanged || scopesChanged) &&
                  interfaceText(
                    destinationChanged ? "mcpOAuthBindingWarning" : "mcpOAuthScopeWarning",
                  )}
                {mixedOAuthEdit && (
                  <span className="block">{interfaceText("mcpOAuthSaveToolsFirst")}</span>
                )}
              </p>
              <Button
                type="button"
                size="sm"
                variant="outline"
                {...settingsControlProps(
                  MCP_SERVICES_ENTRY,
                  restoreConnection ? "restoreOAuthConnection" : "restoreOAuthScopes",
                )}
                aria-label={undefined}
                disabled={saving}
                onClick={() => {
                  // A pending discovery must not overwrite an explicit restore.
                  discoverReqRef.current += 1;
                  setDiscovering(false);
                  setDiscoverError(null);
                  setScopesText(savedOAuth.scopes.join(" "));
                  if (restoreConnection) {
                    setUrl(initial.url);
                    setAuthorizeUrl(savedOAuth.authorize_url);
                    setTokenUrl(savedOAuth.token_url);
                    setResource(savedOAuth.resource ?? "");
                    setClientId(savedOAuth.client_id);
                    setRegistrationUrl(savedOAuth.registration_url ?? "");
                    setDynamicRegistration(false);
                    setDiscoverNote(null);
                  }
                }}
              >
                {interfaceText(
                  restoreConnection ? "mcpOAuthRestoreBinding" : "mcpOAuthRestoreScopes",
                )}
              </Button>
            </div>
          )}
          <DialogFooter className="mx-0 mb-0 shrink-0 border-t border-border px-5 py-3">
            <Button
              type="button"
              variant="ghost"
              disabled={saving}
              data-settings-dialog-action="Cancel"
              onClick={onClose}
            >
              {interfaceText("mcpCancel")}
            </Button>
            {isEdit ? (
              <Button
                type="submit"
                disabled={saving || mixedOAuthEdit}
                data-settings-dialog-action="Save changes"
              >
                {saving && <Loader2Icon className="size-3.5 animate-spin" />}
                {interfaceText("mcpSaveChanges")}
              </Button>
            ) : (
              <Button type="submit" disabled={saving} data-settings-dialog-action="Add service">
                {saving && <Loader2Icon className="size-3.5 animate-spin" />}
                {interfaceText("mcpAddService")}
              </Button>
            )}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
