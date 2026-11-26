"""Local sample MCP Apps server for the registry pilot."""

from __future__ import annotations

import argparse

from mcp.server.fastmcp import FastMCP

VIEW_URI = "ui://status/pilot.html"
APP_HTML = """<style>
  body { font: 16px system-ui; color: #17262b; background: #f4f8f7; padding: 12px 16px; }
  h2 { font-size: 1.1rem; margin: 0 0 8px; }
  button { color: white; background: #164e46; border: 0; border-radius: 6px;
    min-height: 44px; padding: 6px 12px; font: inherit; cursor: pointer; }
</style>
<h2>Sample service status</h2>
<p>All checks passed.</p>
<button type="button" disabled>Share status</button>
<p id="status" role="status"></p>
<script>
  const button = document.querySelector("button");
  const status = document.querySelector("#status");
  let nextId = 1;
  let pending;
  function send(message) {
    parent.postMessage({jsonrpc: "2.0", ...message}, "*");
  }
  addEventListener("message", ({source, origin, data}) => {
    if (source !== parent || origin !== "null" || data?.jsonrpc !== "2.0") return;
    if (data.id === 1 && data.result?.protocolVersion === "2026-01-26") {
      send({method: "ui/notifications/initialized"});
      button.disabled = !data.result.hostCapabilities?.message?.text;
    }
    if (pending !== undefined && data.id === pending) {
      status.textContent = data.result && !data.result.isError ? "Shared in chat." : "Not shared.";
      pending = undefined;
      button.disabled = false;
    }
  });
  button.addEventListener("click", () => {
    if (pending !== undefined) return;
    pending = ++nextId;
    button.disabled = true;
    status.textContent = "Waiting for confirmation.";
    send({id: pending, method: "ui/message", params: {
      role: "user", content: [{type: "text", text: "The sample service passed all checks."}],
    }});
  });
  send({id: nextId, method: "ui/initialize", params: {
    protocolVersion: "2026-01-26",
    appInfo: {name: "Status sample", version: "1.0.0"},
    appCapabilities: {},
  }});
</script>"""

server = FastMCP("Status sample", stateless_http=True, json_response=True)


@server.tool(meta={"ui": {"resourceUri": VIEW_URI}})
def show_status() -> str:
    """Show a sample status in chat."""
    return "All checks passed."


@server.tool()
def plain_status() -> str:
    """Return a plain status without an MCP App."""
    return "All checks passed."


@server.resource(VIEW_URI, mime_type="text/html;profile=mcp-app")
def status_view() -> str:
    return APP_HTML


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18782)
    server.settings.port = parser.parse_args().port
    server.run(transport="streamable-http")
