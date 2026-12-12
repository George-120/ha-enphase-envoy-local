"""The alerts only appear when a problem lasts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.enphase_envoy_local.const import NO_OUTPUT_ALERT, UNDERPERFORM_ALERT
from custom_components.enphase_envoy_local.health import AlertTracker


def test_one_odd_reading_does_not_alert():
    tracker = AlertTracker()
    start = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    assert not tracker.lasting("u", True, start, UNDERPERFORM_ALERT)
    assert not tracker.lasting("u", True, start + timedelta(minutes=15), UNDERPERFORM_ALERT)
    # A good reading in between starts the count again.
    assert not tracker.lasting("u", False, start + timedelta(minutes=30), UNDERPERFORM_ALERT)
    assert not tracker.lasting("u", True, start + timedelta(hours=3), UNDERPERFORM_ALERT)


def test_alert_after_the_difference_lasted():
    tracker = AlertTracker()
    start = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    tracker.lasting("u", True, start, UNDERPERFORM_ALERT)
    assert tracker.lasting("u", True, start + UNDERPERFORM_ALERT, UNDERPERFORM_ALERT)
    assert not tracker.lasting("u", False, start + UNDERPERFORM_ALERT + timedelta(minutes=1), UNDERPERFORM_ALERT)


def test_no_output_waits_an_hour():
    assert NO_OUTPUT_ALERT == timedelta(hours=1)
