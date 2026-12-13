"""Data of the Dashboard: alerts, disk space, history of all the servers."""

from collections import namedtuple

import pytest

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import overview, stats_history
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import DAY, Activity, ActivityKind
from mcsc_gui.core.overview import AlertKind, LowDisk, ServerFacts, build_alerts
from mcsc_gui.core.stats_history import StatsSample, StatsStore, bucket_for, overall_trend
from test_backups import app, make_registered  # noqa: F401  pylint: disable=unused-import

NOW = 1_000 * DAY
Usage = namedtuple("Usage", "total used free")


def crash(ago, event_id=7, kind=ActivityKind.SERVER_CRASHED):
    return Activity(event_id, int(NOW - ago), kind, "s", "S", "1")


def facts(server_id="s", *, last_run=None, first=None, last=None, backup=None):
    def ago(days):
        return None if days is None else NOW - days * DAY
    return ServerFacts(server_id, server_id.upper(), last_run, ago(first), ago(last), ago(backup))


def alerts(*items, days=7, **options):
    return build_alerts(items, now=NOW, reminder_days=days, **options)


# ----------------------------------------------------------------- alerts


def test_crash_until_the_server_starts_again_or_a_week():
    assert alerts(facts(last_run=crash(60)))[0].kind is AlertKind.CRASH
    assert alerts(facts(last_run=crash(60, kind=ActivityKind.SERVER_STARTED))) == []
    assert alerts(facts(last_run=crash(8 * DAY))) == []


@pytest.mark.parametrize("fact, reported", [
    (facts(first=100, last=1, backup=12), True),    # used after an old backup
    (facts(first=100, last=50, backup=12), False),  # old backup, but nothing changed since
    (facts(first=100, last=1, backup=3), False),    # recent backup
    (facts(first=30, last=1), True),                # used for a month, never backed up
    (facts(first=2, last=1), False),                # a new server
    (facts(), False),                               # never used
])
def test_old_backup(fact, reported):
    assert [a.kind for a in alerts(fact)] == ([AlertKind.BACKUP] if reported else [])
    assert alerts(fact, days=0) == []


def test_order_and_grouping():
    found = alerts(facts("a", last_run=crash(60), first=30, last=1), facts("b", last_run=crash(9)),
                   low=[LowDisk("C:", 1)], update_available=True)
    assert [a.kind for a in found] == [AlertKind.CRASH, AlertKind.LOW_DISK, AlertKind.BACKUP,
                                       AlertKind.UPDATE]
    assert [i.server_id for i in found[0].items] == ["a", "b"]
    assert [a.dismissible for a in found] == [True, False, True, False]


def test_dismissed_alerts_come_back_with_new_facts():
    old = facts(last_run=crash(60), first=100, last=1, backup=12)
    keys = {item.key for alert in alerts(old) for item in alert.items}
    assert len(keys) == 2
    assert alerts(old, dismissed=keys) == []
    again = facts(last_run=crash(10, event_id=9), first=100, last=1, backup=8)
    assert [a.kind for a in alerts(again, dismissed=keys)] == [AlertKind.CRASH, AlertKind.BACKUP]


# ------------------------------------------------------------------- disk


@pytest.fixture
def disk(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mcssettings, "SERVER_DIR_PATH", str(app.tmp / "servers"))
    monkeypatch.setattr(mcssettings, "BACKUPS_DIR_PATH", str(app.tmp / "backups"))
    monkeypatch.setattr(overview.shutil, "disk_usage", lambda _p: Usage(100 << 30, 0, 50 << 30))
    return app


def test_disk_usage_is_kept_until_something_changes(disk):
    server = make_registered(disk)
    size = sm.server_size(server)
    assert size > 0
    first = overview.disk_usage([server])
    assert (first.servers, first.backups, first.free, first.low) == (size, 0, 50 << 30, ())

    (server.server_dir / "big").write_bytes(b"x" * 1000)
    assert overview.disk_usage([server]).servers == size
    overview.forget(server.id)
    assert overview.disk_usage([server]).servers == size + 1000


def test_change_during_a_slow_read_is_not_lost(disk, monkeypatch):
    server = make_registered(disk)

    def slow(_server):
        overview.forget(server.id)  # e.g. a backup ends meanwhile
        return 1

    monkeypatch.setattr(sm, "server_size", slow)
    assert overview.disk_usage([server]).servers == 1
    monkeypatch.setattr(sm, "server_size", lambda _s: 2)
    assert overview.disk_usage([server]).servers == 2


def test_low_disk_is_always_read_again(disk, monkeypatch):
    monkeypatch.setattr(overview.shutil, "disk_usage", lambda _p: Usage(100 << 30, 0, 3 << 30))
    low = overview.disk_usage([]).low
    assert len(low) == 1 and low[0].free == 3 << 30 and low[0].name
    monkeypatch.setattr(overview.shutil, "disk_usage", lambda _p: Usage(100 << 30, 0, 9 << 30))
    assert overview.disk_usage([]).low == ()


def test_unreadable_disk_is_not_an_error(disk, monkeypatch):
    def fail(_path):
        raise OSError("gone")
    monkeypatch.setattr(overview.shutil, "disk_usage", fail)
    usage = overview.disk_usage([])
    assert usage.free is None and usage.low == ()


# ------------------------------------------------------------------ trend


@pytest.fixture
def stats(tmp_path):
    store = StatsStore(tmp_path / "stats.db")
    stats_history.configure(store)
    yield store
    stats_history.configure(None)


def test_buckets_are_multiples_of_the_step():
    assert bucket_for(3600) == bucket_for(6 * 3600) == 120
    assert bucket_for(24 * 3600) == 480
    assert bucket_for(30 * DAY) % 120 == 0
    assert 30 * DAY / bucket_for(30 * DAY) <= 180


def test_no_false_dips_with_the_real_sampling_interval(stats):
    """Samples come every 62 s, each server with its own phase."""
    for server_id, phase in (("a", 0), ("b", 31)):
        for i in range(400):
            stats.record(StatsSample(server_id, 100_000 + phase + i * 62, 2, 20, 10.0, 1000.0))
    trend = overall_trend(6 * 3600, now=100_000 + 399 * 62 + 45)
    assert len(trend.rows) > 170
    assert {row[1:] for row in trend.rows} == {(4, 20.0, 2000.0)}
    assert max(row[0] for row in trend.rows) < trend.end <= 100_000 + 399 * 62 + 45


def test_servers_that_ran_one_after_the_other_are_not_added(stats):
    for i in range(60):
        stats.record(StatsSample("a", 1_000_000 * 1 + i * 60, 5, 20, 10.0, 1000.0))
        stats.record(StatsSample("b", 1_000_000 * 1 + 3600 + i * 60, 5, 20, 10.0, 1000.0))
    rows = stats.totals(0, 14_400, until=2_000_000)
    assert all(row[1] == 5 and row[3] == 1000.0 for row in rows)


def test_trend_without_a_store():
    assert overall_trend(3600, now=10_000).rows == []


def test_reminder_setting(app):  # noqa: F811
    assert sm.backup_reminder_days() == 7
    app.settings["backup_reminder_days"] = 0
    assert sm.backup_reminder_days() == 0
    assert sm.backup_reminder_days({"backup_reminder_days": "x"}) == 7
