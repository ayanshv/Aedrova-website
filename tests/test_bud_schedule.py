from datetime import UTC, datetime, timedelta

import pytest

from aedrova_site.bud_tasks.schedule import local_date, missed, next_run

UTC = UTC


def at(*parts):
    return datetime(*parts, tzinfo=UTC)


def test_next_run_daily_and_weekdays():
    # 09:00 in Los Angeles in December is 17:00 UTC.
    assert next_run("09:00", "America/Los_Angeles", "daily", at(2026, 12, 4, 12)) == at(
        2026, 12, 4, 17
    )
    # Strictly after: a run exactly at ``after`` moves to the next day.
    assert next_run("09:00", "America/Los_Angeles", "daily", at(2026, 12, 4, 17)) == at(
        2026, 12, 5, 17
    )
    # Friday after the run: weekdays skip Saturday and Sunday to Monday the 7th.
    assert next_run("09:00", "America/Los_Angeles", "weekdays", at(2026, 12, 4, 18)) == at(
        2026, 12, 7, 17
    )
    assert next_run("09:00", "America/Los_Angeles", "daily", at(2026, 12, 4, 18)) == at(
        2026, 12, 5, 17
    )
    # Weekdays use the local date: Sunday 20:00 UTC is already Monday 05:00 in Tokyo,
    # so Monday 08:00 JST (Sunday 23:00 UTC) is the next run.
    assert next_run("08:00", "Asia/Tokyo", "weekdays", at(2026, 12, 6, 20)) == at(2026, 12, 6, 23)
    # Saturday 22:00 UTC is Saturday afternoon in Los Angeles: weekdays wait until Monday.
    assert next_run("16:00", "America/Los_Angeles", "weekdays", at(2026, 12, 5, 22)) == at(
        2026, 12, 8, 0
    )
    # A half-hour offset: 09:00 in Kolkata is 03:30 UTC.
    assert next_run("09:00", "Asia/Kolkata", "daily", at(2026, 12, 4, 3, 29)) == at(
        2026, 12, 4, 3, 30
    )
    assert next_run("09:00", "Asia/Kolkata", "daily", at(2026, 12, 4, 3, 30)) == at(
        2026, 12, 5, 3, 30
    )


def test_next_run_skips_a_day_the_zone_skipped():
    # Samoa skipped 30 December 2011: the 29th (UTC-10) was followed by the 31st (UTC+14).
    after = at(2011, 12, 29, 19)  # 09:00 on the 29th in Apia
    assert next_run("09:00", "Pacific/Apia", "daily", after) == at(2011, 12, 30, 19)
    assert local_date(at(2011, 12, 30, 19), "Pacific/Apia") == "2011-12-31"


def test_dst_gap_runs_at_first_valid_minute():
    # 2026-03-08 in Los Angeles: 02:00 PST jumps to 03:00 PDT (10:00 UTC), so 02:30 does
    # not exist and the run happens at 03:00 PDT.
    run = next_run("02:30", "America/Los_Angeles", "daily", at(2026, 3, 7, 0))
    assert run == at(2026, 3, 7, 10, 30)  # 02:30 PST on the 7th
    run = next_run("02:30", "America/Los_Angeles", "daily", run)
    assert run == at(2026, 3, 8, 10, 0)
    assert local_date(run, "America/Los_Angeles") == "2026-03-08"
    # The day after runs at 02:30 PDT again.
    assert next_run("02:30", "America/Los_Angeles", "daily", run) == at(2026, 3, 9, 9, 30)


def test_dst_repeat_runs_once_at_first_occurrence():
    # 2026-11-01 in Los Angeles: 01:00-02:00 happens twice. 01:30 PDT is 08:30 UTC;
    # the second 01:30 (PST, 09:30 UTC) is not a run.
    run = next_run("01:30", "America/Los_Angeles", "daily", at(2026, 11, 1, 0))
    assert run == at(2026, 11, 1, 8, 30)
    following = next_run("01:30", "America/Los_Angeles", "daily", run)
    assert following == at(2026, 11, 2, 9, 30)  # 01:30 PST on the 2nd
    assert local_date(run, "America/Los_Angeles") == "2026-11-01"
    assert local_date(following, "America/Los_Angeles") == "2026-11-02"


def test_unknown_timezone_rejected():
    for tz in ("Mars/Olympus", "", "../etc/passwd", "America", None):
        with pytest.raises(ValueError):
            next_run("09:00", tz, "daily", at(2026, 12, 4))
    with pytest.raises(ValueError):
        local_date(at(2026, 12, 4), "Mars/Olympus")


def test_bad_time_days_and_naive_after_rejected():
    for bad in ("9:00", "24:00", "12:60", "noon", "", None):
        with pytest.raises(ValueError):
            next_run(bad, "UTC", "daily", at(2026, 12, 4))
    with pytest.raises(ValueError):
        next_run("09:00", "UTC", "weekends", at(2026, 12, 4))
    with pytest.raises(ValueError):
        next_run("09:00", "UTC", "daily", datetime(2026, 12, 4))


def test_local_date_accepts_epoch_seconds():
    instant = at(2026, 12, 5, 6)
    assert local_date(instant, "America/Los_Angeles") == "2026-12-04"
    assert local_date(instant.timestamp(), "America/Los_Angeles") == "2026-12-04"
    assert local_date(instant, "Asia/Kolkata") == "2026-12-05"


def test_missed_window():
    scheduled = at(2026, 12, 4, 17)
    assert not missed(scheduled, scheduled)
    assert not missed(scheduled, scheduled + timedelta(hours=6))
    assert missed(scheduled, scheduled + timedelta(hours=6, seconds=1))
    assert not missed(scheduled, scheduled + timedelta(hours=2), window_hours=3)
    assert missed(scheduled, scheduled + timedelta(hours=4), window_hours=3)
    # Epoch seconds work as well, the way the store keeps them.
    assert missed(scheduled.timestamp(), scheduled.timestamp() + 7 * 3600)
    assert not missed(scheduled.timestamp(), scheduled.timestamp() + 3600)


def test_dst_gap_at_midnight_stays_on_its_day():
    # Sao Paulo's 2018-11-04 began at 01:00 (-02): 00:30 did not exist and runs at 01:00.
    run = next_run("00:30", "America/Sao_Paulo", "daily", at(2018, 11, 3, 12))
    assert run == at(2018, 11, 4, 3, 0)
    assert local_date(run, "America/Sao_Paulo") == "2018-11-04"
