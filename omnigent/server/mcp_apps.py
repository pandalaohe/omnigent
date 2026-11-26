"""Read self-contained MCP Apps resources (protocol 2026-01-26)."""

from __future__ import annotations

import asyncio
import hashlib
import logging

from mcp import ClientSession
from mcp.types import TextResourceContents
from pydantic import AnyUrl

_logger = logging.getLogger(__name__)
_MIME_TYPE = "text/html;profile=mcp-app"
_MAX_HTML_BYTES = 128 * 1024
APP_READ_TIMEOUT = 2.0
# The pilot executes only the reviewed HTML from examples/mcp-registry/apps_demo.py.
_SAMPLE_HTML_SHA256 = "c2ff2bb30a2af29de580e030b011780f9a11d76a2fe830d8e9d6e00a8be27333"


async def read_tool_app(session: ClientSession, tool_name: str) -> str | None:
    """Find declared HTML on the same connection that ran the approved tool."""
    try:
        async with asyncio.timeout(APP_READ_TIMEOUT):
            cursor = None
            for _ in range(100):
                page = await session.list_tools(cursor=cursor)
                for tool in page.tools:
                    if tool.name != tool_name:
                        continue
                    ui = (tool.meta or {}).get("ui")
                    uri = ui.get("resourceUri") if isinstance(ui, dict) else None
                    if not isinstance(uri, str) or len(uri) > 2048 or not uri.startswith("ui://"):
                        return None
                    resource_uri = AnyUrl(uri)
                    if (
                        not resource_uri.host
                        or resource_uri.username
                        or resource_uri.password
                        or resource_uri.fragment
                    ):
                        return None
                    resource = await session.read_resource(resource_uri)
                    for content in resource.contents:
                        if (
                            isinstance(content, TextResourceContents)
                            and content.uri == resource_uri
                            and content.mimeType == _MIME_TYPE
                            and content.text
                            and len(content.text.encode("utf-8")) <= _MAX_HTML_BYTES
                        ):
                            digest = hashlib.sha256(content.text.encode("utf-8")).hexdigest()
                            return content.text if digest == _SAMPLE_HTML_SHA256 else None
                    return None
                cursor = page.nextCursor
                if not cursor:
                    break
    except Exception:  # noqa: BLE001 — upstream errors can contain credentials
        _logger.debug("MCP Apps discovery or resource read failed")
    return None
