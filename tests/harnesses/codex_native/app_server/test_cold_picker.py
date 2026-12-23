"""The launch preview should not lose its own catalog on a slow first probe."""

import asyncio
import os
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.harnesses.codex_native import app_server
from omnigent.models import model_catalog_store as store


@pytest.mark.asyncio
async def test_auto_picker_keeps_matching_rows_on_refresh_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(app_server, "codex_catalog_fingerprint", lambda *a, **kw: "current")
    launch = app_server.NativeCodexLaunch(config_overrides=[], model=None, profile=None)
    rows = [{"id": "known"}]
    store.write_catalog("codex-native", "current", rows)
    path = store.catalog_path("codex-native", "current")
    old = time.time() - 360
    os.utime(path, (old, old))

    async def unavailable(**kwargs):
        raise app_server.CodexPackagedCatalogOnly("no upstream catalog")

    monkeypatch.setattr(app_server, "probe_codex_model_options", unavailable)
    query = app_server.codex_launch_catalog
    assert await query(launch=launch, preview=True, refresh="auto") == rows
    assert await query(launch=launch, refresh="force") is None
    assert path.stat().st_mtime == pytest.approx(old, rel=0, abs=1)


@pytest.mark.asyncio
async def test_first_preview_waits_for_one_shared_cold_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(app_server, "codex_catalog_fingerprint", lambda *a, **kw: "cold")
    launch = app_server.NativeCodexLaunch(config_overrides=[], model=None, profile=None)
    store.write_catalog("codex-native", "other", [{"id": "wrong-provider"}])
    calls = 0
    ready = asyncio.Event()
    wait_for = asyncio.wait_for

    async def probe(**kwargs):
        nonlocal calls
        calls += 1
        await ready.wait()
        return [{"id": "fresh"}]

    async def wait(awaitable, timeout):
        # Simulate a catalog available at 3 s without making timing assertions on the host.
        if timeout < 30:
            if timeout >= 3:
                ready.set()
            else:
                timeout = 0
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(app_server, "probe_codex_model_options", probe)
    monkeypatch.setattr(app_server, "asyncio", Mock(wraps=asyncio, wait_for=wait))
    try:
        # Pre-session routing doesn't explicitly request the longer picker preview.
        assert await app_server.codex_launch_catalog(launch=launch, preview=True) is None
        answers = await asyncio.gather(
            *(
                app_server.codex_launch_catalog(launch=launch, preview=True, refresh="auto")
                for _ in range(2)
            )
        )
        assert answers == [[{"id": "fresh"}]] * 2
        assert calls == 1
    finally:
        ready.set()
        await store.shutdown_catalog_probes()
