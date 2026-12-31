import pytest

from sysperf.freezer_model import ACTIVE, CACHED, FROZEN
from sysperf.keepalive_policy import (
    JOB_KIND_EXPEDITED,
    JOB_KIND_REGULAR,
    JobQuotaPolicy,
    JobQuotaTracker,
    JobRequest,
    JobWakeScheduler,
    KeepAliveConfig,
    KeepAliveProcess,
    advance_all,
)

DAY_MS = 24 * 60 * 60 * 1000


def _frozen_proc(name: str = "com.example.job") -> KeepAliveProcess:
    proc = KeepAliveProcess(name)
    proc.on_background(0)
    proc.tick(10_000)
    assert proc.is_frozen()
    return proc


# ---------------------------------------------------------------------------
# 冻结资格：前台服务 / 绑定 / 运行中作业
# ---------------------------------------------------------------------------


def test_foreground_service_blocks_freeze_and_defers_after_stop():
    proc = KeepAliveProcess("com.example.music")
    proc.on_background(0)
    assert proc.state == CACHED

    proc.start_foreground_service("mediaPlayback", 1_000)
    assert proc.state == ACTIVE
    assert proc.has_keepalive()
    assert proc.can_freeze() is False
    assert proc.freeze_block_reason() == "keepalive:foregroundService:mediaPlayback"
    proc.tick(100_000)
    assert proc.state == ACTIVE
    assert not proc.is_frozen()
    assert not proc.is_killable_by_lmkd()

    assert proc.stop_foreground_service("mediaPlayback", 100_000) is True
    assert proc.state == CACHED
    # 重新进入 cached 后再等 reenter_defer_ms(30_000) + debounce_ms(10_000)
    proc.tick(139_999)
    assert proc.state == CACHED
    proc.tick(140_000)
    assert proc.state == FROZEN
    assert proc.thaw_count == 0
    assert proc.is_killable_by_lmkd()


def test_binding_unfreezes_frozen_process_and_blocks_refreeze():
    proc = KeepAliveProcess("com.example.bound")
    proc.on_background(0)
    proc.tick(10_000)
    assert proc.state == FROZEN

    proc.add_binding("top", 20_000)
    assert proc.state == ACTIVE
    assert proc.thaw_count == 1
    assert proc.freeze_block_reason() == "keepalive:binding:top"
    proc.tick(1_000_000)
    assert proc.state == ACTIVE

    assert proc.remove_binding("top", 1_000_000) is True
    assert proc.state == CACHED
    proc.tick(1_039_999)
    assert proc.state == CACHED
    proc.tick(1_040_000)
    assert proc.state == FROZEN
    assert proc.thaw_count == 1


def test_binding_on_frozen_process_thaws_only_once_for_extra_bindings():
    proc = KeepAliveProcess("com.example")
    proc.on_background(0)
    proc.tick(10_000)
    assert proc.is_frozen()
    proc.add_binding("top", 20_000)
    proc.add_binding("visible", 21_000)
    assert proc.thaw_count == 1
    assert proc.state == ACTIVE
    proc.on_foreground(30_000)
    assert proc.state == ACTIVE
    assert proc.top is True
    proc.tick(1_000_000)
    assert proc.state == ACTIVE
    assert proc.thaw_count == 1


def test_running_job_blocks_freeze_until_finished():
    proc = KeepAliveProcess("com.example.sync")
    proc.on_background(0)
    proc.job_started(7, 1_000)
    assert proc.state == ACTIVE
    assert proc.freeze_block_reason() == "keepalive:job:7"
    proc.tick(50_000)
    assert proc.state == ACTIVE
    assert proc.job_finished(7, 20_000) is True
    assert proc.state == CACHED
    proc.tick(59_999)
    assert proc.state == CACHED
    proc.tick(60_000)
    assert proc.state == FROZEN
    assert proc.thaw_count == 0


def test_freeze_disabled_reports_reason():
    proc = KeepAliveProcess("com.example", KeepAliveConfig(freeze_enabled=False))
    assert proc.freeze_block_reason() == "freeze_disabled"
    assert proc.can_freeze() is False
    proc.on_background(0)
    proc.tick(1_000_000)
    assert proc.state == CACHED
    assert not proc.is_frozen()
    assert proc.is_killable_by_lmkd()


def test_allow_freeze_with_keepalive_aggressive_policy():
    cfg = KeepAliveConfig(
        debounce_ms=1_000, reenter_defer_ms=5_000, allow_freeze_with_keepalive=True
    )
    proc = KeepAliveProcess("com.example.aggr", cfg)
    proc.start_foreground_service("dataSync", 0)
    proc.on_background(100)
    assert proc.state == CACHED
    assert proc.can_freeze() is True
    assert proc.freeze_block_reason() is None
    proc.tick(1_099)
    assert proc.state == CACHED
    proc.tick(1_100)
    assert proc.state == FROZEN
    assert proc.has_keepalive()


def test_on_background_with_keepalive_stays_active():
    proc = KeepAliveProcess("com.example.fgs")
    proc.start_foreground_service("location", 0)
    proc.on_background(100)
    assert proc.state == ACTIVE
    proc.tick(10**9)
    assert proc.state == ACTIVE
    assert proc.stop_foreground_service("location", 200) is True
    assert proc.state == CACHED


def test_on_foreground_unfreezes_and_release_keeps_active_when_top():
    proc = KeepAliveProcess("com.example.top")
    proc.on_background(0)
    proc.tick(10_000)
    assert proc.state == FROZEN
    proc.on_foreground(20_000)
    assert proc.state == ACTIVE
    assert not proc.is_killable_by_lmkd()
    proc.start_foreground_service("location", 20_100)
    proc.stop_foreground_service("location", 20_200)
    assert proc.state == ACTIVE
    assert proc.top is True
    proc.tick(1_000_000)
    assert proc.state == ACTIVE


def test_keepalive_reasons_sorted():
    proc = KeepAliveProcess("com.example.multi")
    proc.start_foreground_service("mediaPlayback", 1_000)
    proc.start_foreground_service("camera", 2_000)
    proc.add_binding("visible", 3_000)
    proc.add_binding("top", 4_000)
    proc.job_started(9, 5_000)
    proc.job_started(3, 6_000)
    assert proc.keepalive_reasons() == [
        "foregroundService:camera",
        "foregroundService:mediaPlayback",
        "binding:top",
        "binding:visible",
        "job:3",
        "job:9",
    ]
    assert proc.freeze_block_reason() == (
        "keepalive:foregroundService:camera,foregroundService:mediaPlayback,"
        "binding:top,binding:visible,job:3,job:9"
    )


def test_release_only_when_last_keepalive_removed():
    proc = KeepAliveProcess("com.example.multi2")
    proc.on_background(0)
    assert proc.state == CACHED
    proc.start_foreground_service("dataSync", 1_000)
    proc.add_binding("top", 1_000)
    proc.job_started(1, 1_000)
    assert proc.remove_binding("top", 10_000) is True
    assert proc.state == ACTIVE
    assert proc.stop_foreground_service("dataSync", 11_000) is True
    assert proc.state == ACTIVE
    assert proc.job_finished(1, 12_000) is True
    assert proc.state == CACHED
    proc.tick(51_999)
    assert proc.state == CACHED
    proc.tick(52_000)
    assert proc.state == FROZEN


def test_remove_unknown_keepalive_returns_false():
    proc = KeepAliveProcess("com.example")
    proc.on_background(0)
    assert proc.remove_binding("top", 100) is False
    assert proc.stop_foreground_service("camera", 100) is False
    assert proc.job_finished(42, 100) is False
    assert proc.state == CACHED
    assert not proc.has_keepalive()


def test_zero_reenter_defer():
    proc = KeepAliveProcess(
        "com.example", KeepAliveConfig(debounce_ms=5_000, reenter_defer_ms=0)
    )
    proc.start_foreground_service("camera", 0)
    proc.stop_foreground_service("camera", 10_000)
    assert proc.state == CACHED
    proc.tick(14_999)
    assert proc.state == CACHED
    proc.tick(15_000)
    assert proc.state == FROZEN


def test_advance_all_batch():
    a = KeepAliveProcess("a")
    a.on_background(0)
    b = KeepAliveProcess("b")
    b.on_background(0)
    b.start_foreground_service("dataSync", 0)
    c = KeepAliveProcess("c", KeepAliveConfig(freeze_enabled=False))
    c.on_background(0)
    d = KeepAliveProcess("d")
    d.on_background(20_000)
    frozen, blocked = advance_all([a, b, c, d], 10_000)
    assert frozen == ["a"]
    assert blocked == ["b", "c"]


# ---------------------------------------------------------------------------
# JobScheduler 配额
# ---------------------------------------------------------------------------


def test_quota_for_penalties_and_floor():
    tracker = JobQuotaTracker()
    assert tracker.quota_for(JOB_KIND_REGULAR) == 600_000
    assert tracker.quota_for(JOB_KIND_REGULAR, in_foreground=False) == 300_000
    assert tracker.quota_for(JOB_KIND_REGULAR, fgs_running=True) == 300_000
    assert tracker.quota_for(JOB_KIND_REGULAR, standby_bucket="working_set") == 300_000
    assert (
        tracker.quota_for(JOB_KIND_REGULAR, standby_bucket="rare", in_foreground=False)
        == 150_000
    )
    assert tracker.quota_for(JOB_KIND_EXPEDITED) == 120_000
    assert tracker.quota_for(JOB_KIND_EXPEDITED, standby_bucket="rare") == 60_000

    floor_tracker = JobQuotaTracker(
        JobQuotaPolicy(
            regular_quota_ms=100_000,
            regular_quota_background_ratio=0.1,
            min_quota_ms=60_000,
        )
    )
    # 100000 * 0.5(后台/FGS 倍率) * 0.1(待机分桶) = 5000 → 保底 60000
    assert (
        floor_tracker.quota_for(
            JOB_KIND_REGULAR, standby_bucket="rare", in_foreground=False
        )
        == 60_000
    )
    with pytest.raises(ValueError):
        tracker.quota_for("weird")


def test_reserve_allows_until_exhausted():
    tracker = JobQuotaTracker()
    pkg = "com.example.r"
    d1 = tracker.reserve(JobRequest(70, pkg, 300_000), 0)
    assert d1.allowed and d1.reason == "ok"
    assert d1.kind == JOB_KIND_REGULAR
    assert d1.quota_ms == 600_000
    assert d1.used_ms == 300_000
    assert d1.remaining_ms == 300_000

    d2 = tracker.reserve(JobRequest(71, pkg, 300_000), 10)
    assert d2.allowed and d2.used_ms == 600_000 and d2.remaining_ms == 0

    d3 = tracker.reserve(JobRequest(72, pkg, 1), 20)
    assert not d3.allowed
    assert d3.reason == "quota_exhausted"
    assert d3.remaining_ms == 0
    assert d3.used_ms == 600_000

    d4 = tracker.reserve(JobRequest(73, pkg, 0), 30)
    assert d4.allowed and d4.remaining_ms == 0

    with pytest.raises(ValueError):
        tracker.reserve(JobRequest(74, pkg, -1), 40)


def test_unknown_kind_reserve_and_other_package_isolation():
    tracker = JobQuotaTracker()
    d = tracker.reserve(JobRequest(80, "com.example.u", 10, kind="weird"), 0)
    assert not d.allowed and d.reason == "unknown_kind"
    assert d.remaining_ms == 0 and d.quota_ms == 0 and d.used_ms == 0

    pkg = "com.example.iso"
    assert tracker.reserve(JobRequest(60, pkg, 600_000), 0).allowed
    assert tracker.remaining_ms(pkg, JOB_KIND_REGULAR, 0) == 0
    assert tracker.remaining_ms(pkg, JOB_KIND_EXPEDITED, 0) == 120_000
    assert tracker.reserve(JobRequest(61, pkg, 120_000, kind=JOB_KIND_EXPEDITED), 0).allowed
    assert tracker.remaining_ms("com.example.other", JOB_KIND_REGULAR, 0) == 600_000
    assert tracker.remaining_ms("com.example.other", JOB_KIND_EXPEDITED, 0) == 120_000

    with pytest.raises(ValueError):
        tracker.remaining_ms("com.example.other", "weird", 0)


def test_window_rollover_resets_quota_and_next_reset_ms():
    tracker = JobQuotaTracker(JobQuotaPolicy(window_ms=1_000))
    pkg = "com.example.win"
    assert tracker.next_reset_ms(pkg, 123) == 123

    assert tracker.reserve(JobRequest(50, pkg, 600_000), 0).allowed
    assert tracker.next_reset_ms(pkg, 500) == 1_000
    d = tracker.reserve(JobRequest(51, pkg, 1), 500)
    assert not d.allowed and d.reason == "quota_exhausted" and d.remaining_ms == 0
    assert tracker.reserve(JobRequest(52, pkg, 600_000), 1_000).allowed
    assert tracker.next_reset_ms(pkg, 1_000) == 2_000


# ---------------------------------------------------------------------------
# 冻结进程唤醒约束（JobWakeScheduler）
# ---------------------------------------------------------------------------


def test_wake_frozen_process_thaws_and_reserves_quota():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker, thaw_latency_ms=50)
    proc = _frozen_proc("com.example.job")
    job = JobRequest(1, "com.example.job", 1_000)
    d = sched.request(proc, job, 50_000)
    assert d.accepted and not d.deferred and d.thawed
    assert d.reason == "ok"
    assert d.run_at_ms == 50_050
    assert proc.state == ACTIVE
    assert proc.thaw_count == 1
    assert 1 in proc.running_jobs
    assert proc.freeze_block_reason() == "keepalive:job:1"
    assert tracker.remaining_ms("com.example.job", JOB_KIND_REGULAR, 50_000) == 599_000

    assert sched.complete_job(proc, 1, 51_000) is True
    assert proc.state == CACHED
    proc.tick(90_999)
    assert proc.state == CACHED
    proc.tick(91_000)
    assert proc.state == FROZEN


def test_wake_cached_process_runs_without_thaw_latency():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker, thaw_latency_ms=50)
    proc = KeepAliveProcess("com.example.active")
    proc.on_background(0)
    assert proc.state == CACHED
    d = sched.request(proc, JobRequest(2, "com.example.active", 500), 1_000)
    assert d.accepted and not d.deferred and not d.thawed
    assert d.run_at_ms == 1_000
    assert proc.state == ACTIVE
    assert proc.thaw_count == 0
    assert tracker.remaining_ms("com.example.active", JOB_KIND_REGULAR, 1_000) == 599_500


def test_wake_quota_exhausted_defers_without_thaw():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker, thaw_latency_ms=50)
    proc = _frozen_proc("com.example.job")
    d0 = tracker.reserve(JobRequest(10, "com.example.job", 600_000), 0)
    assert d0.allowed and d0.remaining_ms == 0

    d = sched.request(proc, JobRequest(11, "com.example.job", 100), 1_000)
    assert not d.accepted and d.deferred and not d.thawed
    assert d.reason == "quota_exhausted"
    assert d.run_at_ms == DAY_MS
    assert proc.state == FROZEN
    assert proc.thaw_count == 0


def test_wake_doze_defers_regular_but_allows_expedited():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker, thaw_latency_ms=50)
    proc = _frozen_proc("com.example.job")

    d = sched.request(
        proc,
        JobRequest(20, "com.example.job", 1_000),
        1_000,
        in_deep_doze=True,
        next_maintenance_ms=10_000,
    )
    assert not d.accepted and d.deferred and not d.thawed
    assert d.reason == "doze_deferred"
    assert d.run_at_ms == 10_000
    assert proc.state == FROZEN
    assert tracker.remaining_ms("com.example.job", JOB_KIND_REGULAR, 1_000) == 600_000

    d2 = sched.request(
        proc,
        JobRequest(21, "com.example.job", 1_000, kind=JOB_KIND_EXPEDITED),
        2_000,
        in_deep_doze=True,
        next_maintenance_ms=10_000,
    )
    assert d2.accepted and not d2.deferred and d2.thawed
    assert d2.run_at_ms == 2_050
    assert proc.state == ACTIVE
    assert tracker.remaining_ms("com.example.job", JOB_KIND_EXPEDITED, 2_000) == 119_000


def test_wake_doze_past_or_missing_maintenance_runs():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker)
    assert sched.thaw_latency_ms == 50
    proc = _frozen_proc("com.example.a")
    d = sched.request(
        proc,
        JobRequest(30, "com.example.a", 100),
        1_000,
        in_deep_doze=True,
        next_maintenance_ms=500,
    )
    assert d.accepted and d.thawed and d.run_at_ms == 1_050

    proc2 = _frozen_proc("com.example.b")
    d2 = sched.request(
        proc2,
        JobRequest(31, "com.example.b", 100),
        1_000,
        in_deep_doze=True,
        next_maintenance_ms=None,
    )
    assert d2.accepted and d2.thawed and d2.run_at_ms == 1_050


def test_wake_invalid_requests():
    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker)
    proc = _frozen_proc("com.example.bad")

    with pytest.raises(ValueError):
        sched.request(proc, JobRequest(40, "com.example.bad", -5), 1_000)

    d = sched.request(proc, JobRequest(41, "com.example.bad", 10, kind="weird"), 1_000)
    assert not d.accepted and d.deferred and not d.thawed
    assert d.reason == "unknown_kind"
    assert d.run_at_ms == 1_000
    assert proc.state == FROZEN
    assert proc.thaw_count == 0
