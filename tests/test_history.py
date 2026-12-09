"""Chart history: bucket sizes and config sanitizing (no database needed)."""

from tapo import history


def test_every_range_stays_under_the_point_budget():
    for key, span in history.RANGES.items():
        bucket = history.bucket_for(span)
        assert bucket in history.BUCKETS, key
        assert span / bucket <= history.MAX_POINTS, key


def test_bucket_sizes_for_the_offered_ranges():
    expected = {"6h": 60, "24h": 300, "48h": 600, "7d": 1800, "30d": 7200, "365d": 86400}
    assert {k: history.bucket_for(v) for k, v in history.RANGES.items()} == expected


def test_sanitize_series_keeps_only_well_formed_specs():
    raw = [
        {"source": "widget", "widget_id": "16", "label": "  Venku  ", "color": "#3B82F6"},
        {"source": "device", "device_id": 21, "metric": "nonsense", "color": "red"},
        {"source": "device", "device_id": 21, "metric": "humidity"},
        {"source": "widget", "widget_id": "abc"},
        {"source": "unknown", "widget_id": 1},
        "junk",
    ]
    assert history.sanitize_series(raw) == [
        {"source": "widget", "widget_id": 16, "label": "Venku", "color": "#3b82f6"},
        {"source": "device", "device_id": 21, "metric": "temperature"},
        {"source": "device", "device_id": 21, "metric": "humidity"},
    ]


def test_sanitize_series_caps_the_number_of_series():
    raw = [{"source": "device", "device_id": i, "metric": "temperature"} for i in range(1, 20)]
    assert len(history.sanitize_series(raw)) == history.MAX_SERIES


def test_sanitize_series_rejects_non_lists():
    assert history.sanitize_series("x") == []
    assert history.sanitize_series(None) == []


def test_sanitize_chart_config_defaults_and_clamps():
    cfg = history.sanitize_chart_config(
        {"series": [], "range": "2y", "night_from": 25, "night_to": "-3", "y_min": "", "y_max": "30.5", "keep": 1}
    )
    assert cfg["range"] == history.DEFAULT_RANGE
    assert cfg["night_from"] == 23
    assert cfg["night_to"] == 0
    assert cfg["y_min"] is None
    assert cfg["y_max"] == 30.5
    assert cfg["keep"] == 1  # unknown display options are kept as they are


def test_sanitize_chart_config_accepts_anything():
    assert history.sanitize_chart_config(None) == {"series": [], "range": history.DEFAULT_RANGE}
