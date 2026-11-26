const OFFLINE_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; connect-src 'none'; " +
  "object-src 'none'; base-uri 'none'; form-action 'none'";

// Hash of the approved sample's inline script, independently enforced by the browser.
const VIEW_CSP =
  OFFLINE_CSP +
  "; frame-src 'none'; img-src data:; script-src 'sha256-IlCZjt1blkaCkazwA73bFwF98PhNTGE4ddcffxY3d/k='";
const PROXY_CSP = OFFLINE_CSP + "; frame-src data:; script-src 'unsafe-inline'";

export const MCP_APP_VERSION = "2026-01-26";

// Keep the proxy offline too. Its frame-src restricts View navigations, including self-navigation.
export function mcpAppSandboxDocument(hostOrigin: string): string {
  return `<!doctype html><meta http-equiv="Content-Security-Policy" content="${PROXY_CSP}">
<style>html,body{margin:0;width:100%;height:100%}iframe{display:block;border:0;width:100%;height:100%}</style>
<iframe title="MCP App view" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>
<script>
const hostOrigin = ${JSON.stringify(hostOrigin)};
const targetOrigin = hostOrigin === "null" ? "*" : hostOrigin;
const view = document.querySelector("iframe");
const resourceReady = "ui/notifications/sandbox-resource-ready";
const viewPrefix = ${JSON.stringify(
    `<!doctype html><meta http-equiv="Content-Security-Policy" content="${VIEW_CSP}">`,
  )};
let mounted = false;
addEventListener("message", (event) => {
  const data = event.data;
  if (!data || typeof data !== "object" || data.jsonrpc !== "2.0") return;
  if (event.source === parent && event.origin === hostOrigin) {
    if (data.method === resourceReady && !mounted && typeof data.params?.html === "string") {
      mounted = true;
      view.src = "data:text/html;charset=utf-8," + encodeURIComponent(viewPrefix + data.params.html);
    } else if (mounted && !data.method?.startsWith("ui/notifications/sandbox-")) {
      view.contentWindow.postMessage(data, "*");
    }
  } else if (
    mounted && event.source === view.contentWindow && event.origin === "null" &&
    typeof data.method === "string" && !data.method.startsWith("ui/notifications/sandbox-")
  ) {
    parent.postMessage(data, targetOrigin);
  }
});
parent.postMessage({jsonrpc:"2.0",method:"ui/notifications/sandbox-proxy-ready"},targetOrigin);
</script>`;
}
