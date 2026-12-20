"""Browser-contract fixtures for the built web SPA.

This lane serves static build output with history fallback and replaces every
backend dependency explicitly. It must never start an Omnigent process or let
an unregistered same-origin API, SSE, or WebSocket request reach a server.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pytest
from playwright.sync_api import BrowserContext, Request, Route, WebSocketRoute

from tests.helpers.ui_configuration import isolate_playwright_output

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILD_OUTPUT = _REPO_ROOT / "omnigent" / "server" / "static" / "web-ui"
_API_PATH = re.compile(r"^/(?:v1(?:/|$)|health(?:\?|$))")
_NETWORK_RESOURCE_TYPES = {"fetch", "xhr", "eventsource"}


def pytest_configure(config: pytest.Config) -> None:
    # Under xdist each worker keeps its failure traces in its own output directory.
    isolate_playwright_output(config)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("browser-ui")
    group.addoption(
        "--browser-ui-skip-build",
        action="store_true",
        help="Serve the existing built SPA instead of rebuilding web/.",
    )


@pytest.fixture(scope="session", autouse=True)
def _built_spa(request: pytest.FixtureRequest) -> None:
    if not request.config.getoption("--browser-ui-skip-build"):
        subprocess.run(
            ["pnpm", "--filter", "web", "run", "build"],
            cwd=_REPO_ROOT,
            check=True,
        )
    index = _BUILD_OUTPUT / "index.html"
    if not index.is_file():
        raise RuntimeError(
            f"Built SPA is missing at {index}. Run `pnpm --filter web run build` "
            "or omit --browser-ui-skip-build."
        )


class _SpaHandler(SimpleHTTPRequestHandler):
    """Serve static files and return index.html for client-side routes."""

    def __init__(
        self,
        *args: Any,
        static_paths: frozenset[str],
        **kwargs: Any,
    ) -> None:
        self._static_paths = static_paths
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in self._static_paths:
            super().do_GET()
            return
        if _API_PATH.match(self.path):
            self.send_error(404, "Browser-contract API requests must be mocked")
            return
        self.path = "/index.html"
        super().do_GET()

    def log_message(self, _format: str, *_args: object) -> None:
        return


@pytest.fixture(scope="session")
def browser_base_url(_built_spa: None) -> Iterator[str]:
    static_paths = frozenset(
        f"/{path.relative_to(_BUILD_OUTPUT).as_posix()}"
        for path in _BUILD_OUTPUT.rglob("*")
        if path.is_file()
    )
    handler = partial(
        _SpaHandler,
        directory=str(_BUILD_OUTPUT),
        static_paths=static_paths,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


RouteHandler = Callable[[Route], None]
WebSocketHandler = Callable[[WebSocketRoute], None]


@dataclass
class BrowserContract:
    """Explicit browser-backend contract with a default-deny safety net."""

    context: BrowserContext
    base_url: str
    violations: list[str] = field(default_factory=list)

    def _matcher(self, path: str | re.Pattern[str]) -> re.Pattern[str]:
        """Anchor string paths to this origin; regexes are used as given."""
        if isinstance(path, re.Pattern):
            return path
        return re.compile(rf"^{re.escape(self.base_url + path)}(?:\?.*)?$")

    def route(self, url: str | re.Pattern[str], handler: RouteHandler) -> None:
        """Register an HTTP mock; later registrations win over the deny route."""
        self.context.route(url, handler)

    def json(
        self,
        path: str | re.Pattern[str],
        body: Any,
        *,
        method: str = "GET",
        status: int = 200,
    ) -> None:
        """Register a method-specific JSON response for a path or regex."""
        matcher = self._matcher(path)

        def fulfill(route: Route) -> None:
            if route.request.method != method:
                route.fallback()
                return
            payload = body(route.request) if callable(body) else body
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))

        self.route(matcher, fulfill)

    def sse(self, path: str | re.Pattern[str], body: str = "data: [DONE]\n\n") -> None:
        """Register a deterministic server-sent event response."""
        self.route(
            self._matcher(path),
            lambda route: route.fulfill(
                status=200,
                content_type="text/event-stream",
                body=body,
            ),
        )

    def response(
        self,
        path: str | re.Pattern[str],
        *,
        method: str = "GET",
        status: int = 204,
        body: str = "",
    ) -> None:
        """Register a method-specific response that does not need JSON."""

        def fulfill(route: Route) -> None:
            if route.request.method != method:
                route.fallback()
                return
            route.fulfill(status=status, body=body)

        self.route(self._matcher(path), fulfill)

    def websocket(self, url: str | re.Pattern[str], handler: WebSocketHandler) -> None:
        """Register an in-page WebSocket mock."""
        self.context.route_web_socket(url, handler)


def _same_origin(url: str, base_url: str) -> bool:
    parsed = urlparse(url)
    base = urlparse(base_url)
    return parsed.hostname == base.hostname and parsed.port == base.port


@pytest.fixture
def browser_contract(
    context: BrowserContext,
    browser_base_url: str,
) -> Iterator[BrowserContract]:
    contract = BrowserContract(context=context, base_url=browser_base_url)

    def deny_http(route: Route, request: Request) -> None:
        parsed = urlparse(request.url)
        # Vite-bundled WASM workers (e.g. @silurus/ooxml) fetch /assets/*.wasm from the
        # static bundle server; keep blocking every other fetch/xhr/eventsource and API route.
        is_static_wasm = (
            request.method == "GET"
            and parsed.path.startswith("/assets/")
            and parsed.path.endswith(".wasm")
        )
        is_contract_request = (
            request.resource_type in _NETWORK_RESOURCE_TYPES and not is_static_wasm
        ) or bool(_API_PATH.match(parsed.path))
        if _same_origin(request.url, browser_base_url) and is_contract_request:
            contract.violations.append(f"{request.method} {request.resource_type} {request.url}")
            route.abort("blockedbyclient")
            return
        route.continue_()

    def deny_websocket(socket: WebSocketRoute) -> None:
        if _same_origin(socket.url, browser_base_url):
            contract.violations.append(f"WEBSOCKET {socket.url}")
            # Never connect to a backend. Playwright opens the mock only after
            # this handler returns, so schedule the close for after that.
            asyncio.get_running_loop().create_task(
                socket._impl_obj.close(
                    code=1008, reason="Browser-contract WebSocket must be mocked"
                )
            )
            return
        socket.connect_to_server()

    # Playwright gives the most recently registered matching route precedence,
    # so tests can add concise explicit mocks on top of these catch-alls.
    context.route("**/*", deny_http)
    context.route_web_socket("**/*", deny_websocket)

    # Refocusing the SPA (including a sandboxed iframe) checks the served build.
    # Keep document navigation on the static server and model only that fetch.
    def serve_build_check(route: Route) -> None:
        if route.request.method != "GET" or route.request.resource_type != "fetch":
            route.fallback()
            return
        route.fulfill(
            content_type="text/html",
            body=(_BUILD_OUTPUT / "index.html").read_text(),
        )

    contract.route(contract._matcher("/"), serve_build_check)
    # Routes the SPA shell calls on every page that per-test contracts do not
    # model; tests override them by registering their own mocks later.
    from omnigent.agent_controls import agent_controls_snapshot

    for path, body in (
        ("/v1/system/status", {"revision": 0, "level": "ok", "findings": []}),
        ("/v1/custom-agents", {"object": "list", "data": [], "has_more": False}),
        ("/v1/agent-controls", agent_controls_snapshot(None)),
        ("/v1/me/blind-secret-sources", {"sources": []}),
        ("/v1/me/test-notices", {"v": 1, "environments": {}}),
        ("/v1/test-environments", {"environments": []}),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/sessions/[^/?]+/blind-secrets/pending$"
            ),
            {"request": None},
        ),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/sessions/[^/?]+/lineage\?direction=newer$"
            ),
            lambda request: {
                "segments": [
                    {
                        "id": unquote(urlparse(request.url).path.split("/")[-2]),
                        "created_at": 0,
                        "updated_at": 0,
                        "pinned": False,
                        "edge_committed_at": None,
                        "tier": "hot",
                        "handover": None,
                    }
                ],
                "older_cursor": None,
                "newer_cursor": None,
                "older_boundary": None,
                "boundary": None,
            },
        ),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/sessions/[^/]+/auto-rotation(?:\?.*)?$"
            ),
            {
                "eligible": False,
                "ineligible_reason": "harness",
                "harness": None,
                "enabled": False,
                "compactions_setting": 4,
                "remaining_pct_setting": 25,
                "sources": {
                    "enabled": "default",
                    "compactions": "default",
                    "remaining_pct": "default",
                },
                "compactions": 0,
                "remaining_pct": None,
                "approximate": [],
                "due": False,
                "rotation_pending": False,
            },
        ),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/sessions/[^/]+/standing-(?:pass|approval)(?:\?.*)?$"
            ),
            lambda request: {
                "root_id": unquote(urlparse(request.url).path.split("/")[-2]),
                "record": {"kinds": [], "exceptions": [], "since": 0, "events": []},
            },
        ),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/sessions/[^/]+/host-terminals(?:\?.*)?$"
            ),
            {"terminals": [], "complete": True},
        ),
        (
            "/v1/artifact-sharing",
            {"external": False, "share_code_set": False, "allow_comments": True},
        ),
        (
            "/v1/model-connections",
            {"connections": [], "can_manage": False},
        ),
        (
            re.compile(rf"^{re.escape(browser_base_url)}/v1/calling-defaults/catalogs(?:\?.*)?$"),
            {"rows": []},
        ),
        (
            "/v1/me/permission-reviewer",
            {
                "enabled": False,
                "connection": "",
                "row": "",
                "model": "",
                "fallback_row": "",
                "fallback_model": "",
                "effort": "default",
                "policy": "",
                "resolved_model": None,
                "resolved_fallback_model": None,
                "default_policy": "",
                "default_policy_version": "v1",
                "prompt_digest": "",
                "status": "not_configured",
                "status_label": "未配置",
                "providers": [],
            },
        ),
        (
            re.compile(
                rf"^{re.escape(browser_base_url)}/v1/hosts/[^/]+/codex-rate-limits(?:\?.*)?$"
            ),
            {"rate_limits": None},
        ),
        ("/v1/server-folders", {"object": "list", "data": []}),
    ):
        contract.json(path, body)
    try:
        yield contract
    finally:
        context.unroute_all(behavior="wait")
        assert not contract.violations, "Unregistered browser dependencies:\n" + "\n".join(
            contract.violations
        )
