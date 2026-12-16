import { describe, expect, it } from "vitest";
import {
  containsSecretMask,
  isSecretLikeKey,
  isSecretLikeValue,
  parseMcpAddCommand,
  redactMcpCommandSecrets,
} from "./mcpAddCommandPaste";

describe("parseMcpAddCommand", () => {
  describe("claude mcp add", () => {
    it("parses a remote http command with headers and scope", () => {
      const result = parseMcpAddCommand(
        'claude mcp add --transport http -s user corridor -H "Authorization: Bearer fake-tok-123" https://mcp.example.test/mcp',
      );
      expect(result).toEqual({
        ok: true,
        server: {
          name: "corridor",
          transport: "http",
          url: "https://mcp.example.test/mcp",
          headers: { Authorization: "Bearer fake-tok-123" },
        },
      });
    });

    it("does not swallow a URL immediately following -H header values", () => {
      const result = parseMcpAddCommand(
        'claude mcp add -t http docs -H "X-API-Key: fake-key-1" "X-Extra: one" https://docs.example.test/mcp',
      );
      expect(result).toEqual({
        ok: true,
        server: {
          name: "docs",
          transport: "http",
          url: "https://docs.example.test/mcp",
          headers: { "X-API-Key": "fake-key-1", "X-Extra": "one" },
        },
      });
    });

    it("parses a remote sse command and infers http from bare URL", () => {
      expect(
        parseMcpAddCommand("claude mcp add --transport sse events https://events.example.test/sse"),
      ).toEqual({
        ok: true,
        server: {
          name: "events",
          transport: "sse",
          url: "https://events.example.test/sse",
        },
      });
      expect(parseMcpAddCommand("claude mcp add sentry https://mcp.example.test/mcp")).toEqual({
        ok: true,
        server: {
          name: "sentry",
          transport: "http",
          url: "https://mcp.example.test/mcp",
        },
      });
    });

    it("parses stdio commands with env, --, and trailing subprocess flags without --", () => {
      expect(
        parseMcpAddCommand(
          "claude mcp add -s project -e API_KEY=fake_key_1 NODE_ENV=production -- local-tools npx -y @example/mcp-server --port 3000",
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "local-tools",
          transport: "stdio",
          command: "npx",
          args: ["-y", "@example/mcp-server", "--port", "3000"],
          env: { API_KEY: "fake_key_1", NODE_ENV: "production" },
        },
      });

      expect(parseMcpAddCommand("claude mcp add my-server npx -y @example/server")).toEqual({
        ok: true,
        server: {
          name: "my-server",
          transport: "stdio",
          command: "npx",
          args: ["-y", "@example/server"],
        },
      });
    });

    it("handles prompt prefixes, comments, quoting, and backslash continuations", () => {
      const cmd = [
        "# Install from docs",
        "$ claude mcp add --transport=http \\",
        '  "my docs" \\',
        "  --header='Authorization: Bearer fake-token-quoted' \\",
        "  https://docs.example.test/mcp",
      ].join("\n");
      expect(parseMcpAddCommand(cmd)).toEqual({
        ok: true,
        server: {
          name: "my docs",
          transport: "http",
          url: "https://docs.example.test/mcp",
          headers: { Authorization: "Bearer fake-token-quoted" },
        },
      });
    });

    it("reports unknown or unsupported flags by flag name only", () => {
      const result = parseMcpAddCommand(
        "claude mcp add --transport http --client-id my-client --callback-port 8080 --custom-flag=secret-value -x=short-secret docs https://docs.example.test/mcp",
      );
      expect(result).toEqual({
        ok: false,
        reason: "unsupported",
        items: ["--callback-port", "--client-id", "--custom-flag", "-x"],
      });

      expect(
        parseMcpAddCommand("claude mcp add -t http -s --bogus docs https://docs.example.test/mcp"),
      ).toEqual({
        ok: false,
        reason: "unsupported",
        items: ["--bogus"],
      });

      expect(
        parseMcpAddCommand(
          "claude mcp add -t http -s workspace docs https://docs.example.test/mcp",
        ),
      ).toEqual({ ok: false, reason: "invalid" });
    });
  });

  describe("claude mcp add-json", () => {
    it("parses remote http, sse, and multiline JSON configs", () => {
      const multiline = `claude mcp add-json -s user docs '{
        "type": "http",
        "url": "https://docs.example.test/mcp",
        "headers": {
          "Authorization": "Bearer fake-json-tok"
        }
      }'`;
      expect(parseMcpAddCommand(multiline)).toEqual({
        ok: true,
        server: {
          name: "docs",
          transport: "http",
          url: "https://docs.example.test/mcp",
          headers: { Authorization: "Bearer fake-json-tok" },
        },
      });

      expect(
        parseMcpAddCommand(
          'claude mcp add-json stream-svc \'{"transport":"sse","httpUrl":"https://sse.example.test/mcp"}\'',
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "stream-svc",
          transport: "sse",
          url: "https://sse.example.test/mcp",
        },
      });
    });

    it("parses stdio JSON configs and flags unknown JSON keys", () => {
      expect(
        parseMcpAddCommand(
          'claude mcp add-json local-svc \'{"command":"python3","args":["-m","mcp_srv"],"env":{"API_KEY":"fake-val"}}\'',
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "local-svc",
          transport: "stdio",
          command: "python3",
          args: ["-m", "mcp_srv"],
          env: { API_KEY: "fake-val" },
        },
      });

      expect(
        parseMcpAddCommand(
          'claude mcp add-json docs \'{"type":"http","url":"https://docs.example.test/mcp","oauth":{"clientId":"secret"}}\'',
        ),
      ).toEqual({
        ok: false,
        reason: "unsupported",
        items: ["oauth"],
      });
    });
  });

  describe("codex mcp add", () => {
    it("parses --url and --bearer-token-env-var", () => {
      expect(
        parseMcpAddCommand(
          "codex mcp add docs --url https://docs.example.test/mcp --bearer-token-env-var OMNIGENT_MCP_DOCS_TOKEN",
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "docs",
          transport: "http",
          url: "https://docs.example.test/mcp",
          bearerTokenEnvVar: "OMNIGENT_MCP_DOCS_TOKEN",
        },
      });

      expect(
        parseMcpAddCommand("codex mcp add --url=https://plain.example.test/mcp plain"),
      ).toEqual({
        ok: true,
        server: {
          name: "plain",
          transport: "http",
          url: "https://plain.example.test/mcp",
        },
      });
    });

    it("parses stdio --env K=V -- <cmd> ...", () => {
      expect(
        parseMcpAddCommand(
          "codex mcp add tools --env API_KEY=fake_codex_key --env=LOG_LEVEL=info -- npx -y @example/tools",
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "tools",
          transport: "stdio",
          command: "npx",
          args: ["-y", "@example/tools"],
          env: { API_KEY: "fake_codex_key", LOG_LEVEL: "info" },
        },
      });
    });

    it("rejects unknown codex flags and invalid combinations", () => {
      expect(
        parseMcpAddCommand(
          "codex mcp add docs --url https://docs.example.test/mcp --oauth-client-id cid --enable rmcp_client",
        ),
      ).toEqual({
        ok: false,
        reason: "unsupported",
        items: ["--enable", "--oauth-client-id"],
      });

      expect(
        parseMcpAddCommand(
          "codex mcp add docs --env API_KEY=fake --url https://docs.example.test/mcp",
        ),
      ).toEqual({ ok: false, reason: "invalid" });

      expect(
        parseMcpAddCommand(
          "codex mcp add docs --bearer-token-env-var OMNIGENT_MCP_TOK -- npx @example/srv",
        ),
      ).toEqual({ ok: false, reason: "invalid" });
    });
  });

  describe("shell variables, invalid syntax, and non-commands", () => {
    it("refuses unquoted or double-quoted shell variables and command substitutions", () => {
      expect(
        parseMcpAddCommand(
          'claude mcp add -t http docs -H "Authorization: Bearer $MY_TOKEN" https://docs.example.test/mcp',
        ),
      ).toEqual({ ok: false, reason: "shell-variable" });

      expect(
        parseMcpAddCommand("codex mcp add tools --env API_KEY=${SECRET_KEY} -- npx @example/tools"),
      ).toEqual({ ok: false, reason: "shell-variable" });

      expect(
        parseMcpAddCommand(
          'claude mcp add -t http docs -H "Authorization: Bearer $(cat tok)" https://docs.example.test/mcp',
        ),
      ).toEqual({ ok: false, reason: "shell-variable" });

      expect(
        parseMcpAddCommand(
          'claude mcp add-json docs \'{"type":"http","url":"https://docs.example.test/mcp","headers":{"Authorization":"Bearer ${MY_TOK}"}}\'',
        ),
      ).toEqual({ ok: false, reason: "shell-variable" });

      expect(
        parseMcpAddCommand(
          'claude mcp add-json docs \'{"type":"http","url":"https://docs.example.test/mcp","headers":{"Authorization":"Bearer ${MY_TOK:-fallback}"}}\'',
        ),
      ).toEqual({ ok: false, reason: "shell-variable" });
    });

    it("rejects env-prefixed wrappers, unquoted shell operators, and invalid remote URLs", () => {
      expect(
        parseMcpAddCommand(
          "API_KEY=fake-secret claude mcp add -t http docs https://docs.example.test/mcp",
        ),
      ).toEqual({ ok: false, reason: "invalid" });

      expect(
        parseMcpAddCommand(
          "env API_KEY=fake-secret claude mcp add -t http docs https://docs.example.test/mcp",
        ),
      ).toEqual({ ok: false, reason: "invalid" });

      expect(
        parseMcpAddCommand("claude mcp add -t http docs https://docs.example.test/mcp;echo"),
      ).toEqual({ ok: false, reason: "invalid" });

      expect(parseMcpAddCommand("claude mcp add -t http docs https://")).toEqual({
        ok: false,
        reason: "invalid",
      });

      expect(
        parseMcpAddCommand(
          "claude mcp add -t http docs https://user:fake-pass@docs.example.test/mcp",
        ),
      ).toEqual({ ok: false, reason: "invalid" });

      expect(
        parseMcpAddCommand("claude mcp add -t http docs 'https://docs.example.test/mcp?a=1&b=2'"),
      ).toEqual({
        ok: true,
        server: {
          name: "docs",
          transport: "http",
          url: "https://docs.example.test/mcp?a=1&b=2",
        },
      });
    });

    it("allows literal $ inside single quotes", () => {
      expect(
        parseMcpAddCommand(
          "claude mcp add -t http docs -H 'X-API-Key: lit$dollar' https://docs.example.test/mcp",
        ),
      ).toEqual({
        ok: true,
        server: {
          name: "docs",
          transport: "http",
          url: "https://docs.example.test/mcp",
          headers: { "X-API-Key": "lit$dollar" },
        },
      });
    });

    it("returns not-command for plain URLs or unrelated text and invalid for broken commands", () => {
      expect(parseMcpAddCommand("https://docs.example.test/mcp")).toEqual({
        ok: false,
        reason: "not-command",
      });
      expect(parseMcpAddCommand("echo hello")).toEqual({
        ok: false,
        reason: "not-command",
      });
      expect(parseMcpAddCommand('claude mcp add docs "https://docs.example.test/mcp')).toEqual({
        ok: false,
        reason: "invalid",
      });
      expect(
        parseMcpAddCommand(
          "claude mcp add a https://a.example.test/mcp\nclaude mcp add b https://b.example.test/mcp",
        ),
      ).toEqual({
        ok: false,
        reason: "invalid",
      });
    });
  });
});

describe("secret detection and redaction", () => {
  it("recognizes secret-looking keys and values", () => {
    expect(isSecretLikeKey("API_KEY")).toBe(true);
    expect(isSecretLikeKey("Authorization")).toBe(true);
    expect(isSecretLikeKey("NODE_ENV")).toBe(false);
    expect(isSecretLikeValue("Bearer fake-token-abc")).toBe(true);
    expect(isSecretLikeValue("production")).toBe(false);
  });

  it("masks secret env and header values while preserving non-secret flags and URLs", () => {
    const rawStdio =
      "claude mcp add tools -e API_KEY=fake_secret_99 -e NODE_ENV=production -- npx @example/tools";
    const redactedStdio = redactMcpCommandSecrets(rawStdio);
    expect(redactedStdio).not.toContain("fake_secret_99");
    expect(redactedStdio).toContain("API_KEY=\u2022\u2022\u2022\u2022\u2022\u2022");
    expect(redactedStdio).toContain("NODE_ENV=production");

    const rawHttp =
      'claude mcp add -t http docs -H "Authorization: Bearer fake_tok_88" https://docs.example.test:8443/mcp';
    const redactedHttp = redactMcpCommandSecrets(rawHttp);
    expect(redactedHttp).not.toContain("fake_tok_88");
    expect(redactedHttp).toContain("Authorization: Bearer \u2022\u2022\u2022\u2022\u2022\u2022");
    expect(redactedHttp).toContain("https://docs.example.test:8443/mcp");

    const rawJson =
      'claude mcp add-json docs \'{"type":"http","url":"https://docs.example.test/mcp","headers":{"X-API-Key":"fake_json_sec","Authorization":"Bearer \\"fake_esc\\""}}\'';
    const redactedJson = redactMcpCommandSecrets(rawJson);
    expect(redactedJson).not.toContain("fake_json_sec");
    expect(redactedJson).not.toContain("fake_esc");
    expect(redactedJson).toContain('"X-API-Key":"\u2022\u2022\u2022\u2022\u2022\u2022"');
    expect(redactedJson).toContain('"Authorization":"Bearer \u2022\u2022\u2022\u2022\u2022\u2022"');

    const rawUnquotedHdr =
      "claude mcp add -t http -x=short-sec docs -H X-API-Key:fake_unquoted_hdr https://user:fake_url_pass@docs.example.test/mcp";
    const redactedUnquoted = redactMcpCommandSecrets(rawUnquotedHdr);
    expect(redactedUnquoted).not.toContain("fake_unquoted_hdr");
    expect(redactedUnquoted).not.toContain("fake_url_pass");
    expect(redactedUnquoted).toContain("X-API-Key:\u2022\u2022\u2022\u2022\u2022\u2022");
    expect(redactedUnquoted).toContain(
      "https://\u2022\u2022\u2022\u2022\u2022\u2022@docs.example.test/mcp",
    );

    const rawQuotedEnv = "claude mcp add tools -e API_KEY='fake_sq_secret' -- npx @example/tools";
    const redactedQuotedEnv = redactMcpCommandSecrets(rawQuotedEnv);
    expect(redactedQuotedEnv).not.toContain("fake_sq_secret");
    expect(redactedQuotedEnv).toContain("API_KEY='\u2022\u2022\u2022\u2022\u2022\u2022'");
    expect(containsSecretMask(redactedQuotedEnv)).toBe(true);
  });
});
