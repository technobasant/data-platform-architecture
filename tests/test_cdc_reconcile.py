"""cdc/reconcile.py: a day counts as purged only when it is older than the 90-day window."""

from datetime import date

from cdc.reconcile import events_per_day

LAST = date(2026, 11, 30)  # window 2026-09-02 .. 2026-11-30


def test_day_before_the_window_missing_from_the_source_is_purged():
    out = events_per_day({date(2026, 11, 1): 5}, {date(2026, 7, 2): 350_000, date(2026, 11, 1): 5}, LAST)
    assert out["equal"]
    assert out["purged_days"] == [{"day": "2026-07-02", "staging_rows": 350_000}]


def test_extra_day_inside_the_window_is_a_mismatch_not_a_purge():
    out = events_per_day({date(2026, 11, 1): 5}, {date(2026, 10, 1): 7, date(2026, 11, 1): 5}, LAST)
    assert not out["equal"]
    assert out["purged_days"] == []
    assert out["mismatched"] == [{"day": "2026-10-01", "source": 0, "staging": 7}]
