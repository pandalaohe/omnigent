"""The launch preview should not lose its own catalog on a slow first probe."""

import asyncio
import os
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.harnesses.codex_native import app_server, kit_cx_catalog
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "cold",
        "sdk-cold",
        "lookup-cold",
        "stale",
        "failed",
        "legacy-failed",
        "switched",
        "fresh-switched",
        "write-error",
        "write-error-empty-cold",
        "fresh-force-failed",
        "fresh-force-switch-failed",
        "cancel-cold",
    ],
)
async def test_routed_fallback_late_auto_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    home = tmp_path / ".codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    router = tmp_path / ".cxrouter"
    router.mkdir()
    (router / "routes.toml").write_text("port = 15731\n")
    config = home / "config.toml"
    config.write_text('openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n')
    legacy = Mock(return_value=kit_cx_catalog.KitCxCapabilities(catalog=False, resolve=False))
    monkeypatch.setattr(kit_cx_catalog, "kit_cx_capabilities", legacy)
    launch = app_server.NativeCodexLaunch(config_overrides=[], model=None, profile=None)
    harness = "codex" if scenario == "sdk-cold" else "codex-native"
    fp = app_server.codex_catalog_fingerprint(launch, harness=harness)
    cached_fp = fp
    if scenario == "legacy-failed":
        cached_fp = app_server._codex_catalog_fingerprint(
            launch, codex_path=None, version="isolated-picker-v6"
        )
    switched = scenario.endswith("switched")
    failed = scenario.endswith("failed") or scenario == "switched"
    write_error = scenario.startswith("write-error")
    known = [{"id": "alpha/known"}]
    fresh = [] if scenario == "write-error-empty-cold" else [{"id": "alpha/fresh"}]
    other = [{"id": "beta/current"}]
    path = store.catalog_path(harness, cached_fp)
    if not scenario.endswith("cold"):
        store.write_catalog(harness, cached_fp, known)
        if not scenario.startswith("fresh-"):
            old = time.time() - 360
            os.utime(path, (old, old))
    before = path.stat().st_mtime_ns if path.exists() else None
    loop = asyncio.get_running_loop()
    captured = asyncio.Event()
    resume = threading.Event()
    age = store.catalog_age_s
    calls = []

    def delayed_age(name, key):
        result = age(name, key)
        if key == cached_fp and not captured.is_set():
            loop.call_soon_threadsafe(captured.set)
            assert resume.wait(15)
        return result

    async def probe(**kwargs):
        calls.append(app_server.codex_catalog_fingerprint(launch, harness=harness))
        if failed:
            raise app_server.CodexPackagedCatalogOnly("unavailable")
        return fresh

    async def query(*, preview=True, refresh="auto"):
        return await app_server.codex_launch_catalog(
            launch=launch, harness=harness, preview=preview, refresh=refresh
        )

    monkeypatch.setattr(store, "catalog_age_s", delayed_age)
    monkeypatch.setattr(app_server, "probe_codex_model_options", probe)
    if write_error:
        # Persistence is best effort. A successful answer still reaches all waiters.
        monkeypatch.setattr(store, "write_catalog", lambda *args, **kwargs: None)
    force = scenario.startswith("fresh-force-")
    late = asyncio.create_task(query(preview=not force))
    try:
        await asyncio.wait_for(captured.wait(), timeout=10)
        if scenario == "cancel-cold":
            late.cancel()
            with pytest.raises(asyncio.CancelledError):
                await late
            resume.set()
            assert await query() == fresh
            assert calls == [fp]
            return
        if force:
            assert await query(preview=False, refresh="force") is None
            if scenario == "fresh-force-switch-failed":
                # A second lookup after validation could resolve a different provider.
                read = app_server.stored_codex_launch_catalog

                def switch_before_read(*args, **kwargs):
                    config.write_text('openai_base_url = "https://beta.example.test/v1"\n')
                    key = app_server.codex_catalog_fingerprint(launch, harness=harness)
                    assert key != fp
                    store.write_catalog(harness, key, other)
                    old = time.time() - 360
                    os.utime(store.catalog_path(harness, key), (old, old))
                    return read(*args, **kwargs)

                monkeypatch.setattr(app_server, "stored_codex_launch_catalog", switch_before_read)
        elif scenario == "lookup-cold":
            assert await query(preview=False, refresh=None) == fresh
        elif scenario != "fresh-switched":
            assert await query() == (known if failed else fresh)
        if switched:
            config.write_text('openai_base_url = "https://beta.example.test/v1"\n')
            new_fp = app_server.codex_catalog_fingerprint(launch, harness=harness)
            assert new_fp != fp
            store.write_catalog(harness, new_fp, other)
        resume.set()
        expected = other if switched else known if failed else fresh
        assert await late == expected
        assert legacy.called
        assert calls == ([] if scenario == "fresh-switched" else [fp])
        if write_error:
            assert store.read_catalog(harness, fp) == (known if before is not None else None)
        elif failed or switched:
            assert path.stat().st_mtime_ns == before
            assert store.read_catalog(harness, cached_fp) == known
            if failed and not switched and not force:
                # A later, independent call must be able to retry immediately.
                failed = False
                assert await query() == fresh
                assert calls == [fp, fp]
        else:
            assert store.read_catalog(harness, fp) == fresh
            assert store.catalog_age_s(harness, fp) <= 300
            assert await query() == fresh
            assert calls == [fp]
    finally:
        resume.set()
        await asyncio.gather(late, return_exceptions=True)
        await store.shutdown_catalog_probes()
