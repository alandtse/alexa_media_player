"""Tests for performance metrics and caching helpers."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.alexa_media import metrics as metrics_module
from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.metrics import (
    AlexaMetrics,
    BootMetrics,
    DataCache,
    get_metrics,
)


def test_boot_metrics_records_stages_and_summary(monkeypatch):
    """Stages and total time are recorded and rounded for reporting."""
    now = [100.0]
    monkeypatch.setattr(
        metrics_module, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    boot = BootMetrics(start_time=100.0)
    now[0] = 101.2346
    boot.record_stage("login")
    now[0] = 101.5
    boot.record_stage("devices")

    now[0] = 102.5
    summary = boot.get_summary()
    assert summary["total_time_seconds"] == 2.5
    assert summary["stages"] == {"login": 1.235, "devices": 1.5}


def test_data_cache_hits_misses_and_expiration(monkeypatch):
    """A cached value is returned until its TTL expires, then evicted on read."""
    now = [0.0]
    monkeypatch.setattr(
        metrics_module, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    cache = DataCache(ttl_seconds=10.0)

    assert cache.get("missing") is None
    cache.cache_set("key", {"value": 1})
    now[0] = 1.0
    assert cache.get("key") == {"value": 1}
    assert cache.get("key") == {"value": 1}

    stats = cache.get_stats()
    assert stats == {"entries": 1, "hits": 2, "misses": 1, "hit_rate_percent": 66.7}

    now[0] = 11.5
    assert cache.get("key") is None
    stats = cache.get_stats()
    assert stats["entries"] == 0
    assert stats["misses"] == 2


def test_data_cache_evicts_oldest_entry_and_refreshes_existing_key(monkeypatch):
    """Full caches evict the oldest timestamp; updating a key does not evict."""
    now = [0.0]
    monkeypatch.setattr(
        metrics_module, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    cache = DataCache(ttl_seconds=100.0, max_entries=2)

    cache.cache_set("a", 1)
    now[0] = 1.0
    cache.cache_set("b", 2)
    now[0] = 2.0
    # Updating an existing key does not evict the older entry.
    cache.cache_set("b", 20)
    assert cache.get("a") == 1
    assert cache.get("b") == 20
    assert cache.get_stats()["entries"] == 2

    now[0] = 3.0
    cache.cache_set("c", 3)
    assert cache.get("a") is None
    assert cache.get("b") == 20
    assert cache.get("c") == 3
    assert cache.get_stats()["entries"] == 2


def test_data_cache_invalidate_and_clear():
    """Invalidate drops one key and clear also resets hit/miss counters."""
    cache = DataCache()
    cache.cache_set("a", 1)
    cache.cache_set("b", 2)
    cache.invalidate("a")
    cache.invalidate("not-there")
    assert cache.get("a") is None
    assert cache.get("b") == 2

    assert cache.get_stats() == {
        "entries": 1,
        "hits": 1,
        "misses": 1,
        "hit_rate_percent": 50.0,
    }
    cache.clear()
    assert cache.get_stats() == {
        "entries": 0,
        "hits": 0,
        "misses": 0,
        "hit_rate_percent": 0.0,
    }


def test_alexa_metrics_boot_api_and_full_report():
    """The collector records boot stages, API timings and a full report."""
    hass = MagicMock()
    collector = AlexaMetrics(hass)
    assert collector.hass is hass
    assert collector.boot_metrics is None
    assert collector.get_api_stats() == {}
    assert collector.get_full_report()["boot"] is None

    # Stage recording before boot tracking is a no-op.
    collector.record_boot_stage("ignored")
    assert collector.boot_metrics is None

    now = [10.0]
    with patch.object(
        metrics_module, "time", SimpleNamespace(monotonic=lambda: now[0])
    ):
        collector.start_boot_tracking()
        collector.boot_metrics.start_time = 10.0
        now[0] = 10.5
        collector.record_boot_stage("setup")
        now[0] = 11.0
        report = collector.get_full_report()
    assert isinstance(collector.boot_metrics, BootMetrics)
    assert collector.boot_metrics.stages["setup"] == 0.5
    assert report["boot"] == {
        "total_time_seconds": 1.0,
        "stages": {"setup": 0.5},
    }

    collector.record_api_call("GetDevices", 0.2)
    collector.record_api_call("GetDevices", 0.4)
    collector.record_api_call("GetActivities", 1.0)

    stats = collector.get_api_stats()
    assert stats["GetDevices"] == {
        "calls": 2,
        "total_time": 0.6,
        "avg_time": 0.3,
    }
    assert stats["GetActivities"] == {
        "calls": 1,
        "total_time": 1.0,
        "avg_time": 1.0,
    }

    report = collector.get_full_report()
    assert report["api_calls"] == stats
    assert report["cache"] == collector.api_cache.get_stats()
    assert report["boot"] is not None
    assert "setup" in report["boot"]["stages"]


def test_get_metrics_reads_hass_data():
    """Metrics are only returned when the domain data contains them."""
    hass = MagicMock()
    hass.data = {}
    assert get_metrics(hass) is None

    hass.data[DOMAIN] = {}
    assert get_metrics(hass) is None

    collector = MagicMock()
    hass.data[DOMAIN]["metrics"] = collector
    assert get_metrics(hass) is collector
