"""Quota writes invalidate cached reads even when nobody needs a background refresh."""

from types import SimpleNamespace

from omnigent.usage import read_cache
from omnigent.usage.read_cache import UsageReadCache


def test_account_refresh_follows_recent_usage_reads(monkeypatch):
    now = 500.0
    monkeypatch.setattr(read_cache, "time", SimpleNamespace(monotonic=lambda: now))
    cache = UsageReadCache()
    scheduled = []
    cache.set_on_bump(lambda ws, owner: scheduled.append((ws, owner)))
    cache.seed_recent_tzs("owner", ["UTC"], workspace_id=1)
    cache.bump("owner", workspace_id=1)
    assert scheduled == []

    # The same timezone as the persisted one is still a real page read.
    cache.record_recent_tz("owner", "UTC", workspace_id=1)
    cache.bump("other", workspace_id=1)
    cache.bump("owner", workspace_id=2)
    cache.bump("owner", workspace_id=1)
    assert scheduled == [(1, "owner")]

    now += 45
    cache.record_recent_tz("owner", "UTC", workspace_id=1)
    now += 45
    cache.bump("owner", workspace_id=1)
    assert scheduled == [(1, "owner"), (1, "owner")]

    # Writes don't extend the window. A subsequent cold read must compute fresh data.
    key = ("analysis_v2", 1, "owner")
    version = cache.version("owner", workspace_id=1)
    cache.get_or_compute(key, version_token=version, ttl_s=360, compute=lambda: "old")
    now += 16
    cache.bump("owner", workspace_id=1)
    assert len(scheduled) == 2
    assert cache.version("owner", workspace_id=1) == version + 1
    assert key not in cache._entries
    assert cache.recent_tzs("owner", workspace_id=1) == ["UTC"]
    cache.record_recent_tz("owner", "Europe/London", workspace_id=1)
    cache.bump("owner", workspace_id=1)
    assert len(scheduled) == 3
