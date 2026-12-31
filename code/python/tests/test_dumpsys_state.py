from pathlib import Path

from sysperf.dumpsys_state import (
    ActivityProcessRecord,
    ActivitySnapshot,
    PackageJobState,
    SchedulerSnapshot,
    normalize_standby_bucket,
    parse_activity_processes,
    parse_jobscheduler,
    reconcile_jobscheduler,
    replay_activity,
)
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
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _rec(
    name: str = "com.example.a",
    *,
    slot: int = 0,
    kind: str = "cch",
    pid: int = 100,
    adj: int | None = 900,
    frozen: bool = False,
    thaw: int = 0,
    fg_services: tuple[str, ...] = (),
    bindings: tuple[str, ...] = (),
    running_jobs: tuple[int, ...] = (),
) -> ActivityProcessRecord:
    return ActivityProcessRecord(
        slot=slot,
        kind=kind,
        pid=pid,
        name=name,
        uid="u0a1",
        adj=adj,
        set_adj=adj,
        frozen=frozen,
        thaw_count=thaw,
        fg_services=fg_services,
        bindings=bindings,
        running_jobs=running_jobs,
    )


def _snap(ts_ms: int, *records: ActivityProcessRecord) -> ActivitySnapshot:
    return ActivitySnapshot(ts_ms=ts_ms, processes=tuple(records))


# ---------------------------------------------------------------------------
# 解析：dumpsys activity processes
# ---------------------------------------------------------------------------


def test_parse_activity_processes_fixture_t1():
    records = parse_activity_processes(_load("activity_processes_t1.txt"))
    assert len(records) == 5

    nav, system, app, chat, sync = records

    assert (nav.slot, nav.kind, nav.pid, nav.name, nav.uid) == (
        0,
        "fg",
        1201,
        "com.example.nav",
        "u0a101",
    )
    assert nav.adj == 0 and nav.set_adj == 0
    assert nav.frozen is False and nav.thaw_count == 0
    assert nav.bindings == ("top",)
    assert nav.fg_services == () and nav.running_jobs == ()
    assert nav.is_foreground() is True
    assert nav.observed_state == ACTIVE

    assert (system.kind, system.pid, system.name, system.uid) == (
        "prc",
        1001,
        "system",
        "1000",
    )
    assert system.adj == -1000 and system.set_adj == -1000
    assert system.is_foreground() is True  # adj ≤ 0 的持久/系统进程
    assert system.observed_state == ACTIVE

    assert app.adj == 900 and app.frozen is False and app.thaw_count == 2
    assert app.observed_state == CACHED
    assert app.is_foreground() is False

    assert chat.name == "com.example.chat:push"
    assert chat.kind == "cch" and chat.adj == 920
    assert chat.frozen is True and chat.thaw_count == 3
    assert chat.observed_state == FROZEN
    assert chat.has_keepalive() is False

    assert sync.kind == "svc" and sync.adj == 500 and sync.pid == 2303
    assert sync.fg_services == ("dataSync",)
    assert sync.has_keepalive() is True
    assert sync.keepalive_reasons() == ("foregroundService:dataSync",)
    assert sync.observed_state == ACTIVE
    assert sync.is_foreground() is False


def test_parse_activity_processes_robustness():
    text = """\
    garbage line before any record
    Proc # x: cch  F/ /P  trm: 0 1:bad/u0a0 (cached)
    Proc # 5: cch  F/ /P  trm: 0 9001:com.example.weird/u0a9
      oom: max=999 curRaw=910 setRaw=910
      frozen=true
    Proc # 6: svc  F/ /P  trm: 0 9002:com.example.nooom/u0a10 (service)
      fgServices=[]
      runningJobs=[1, bad]
"""
    a, b = parse_activity_processes(text)

    assert (a.slot, a.kind, a.pid, a.name, a.uid) == (5, "cch", 9001, "com.example.weird", "u0a9")
    assert a.adj == 910  # 缺 cur= 时回退 curRaw=
    assert a.set_adj == 910  # 缺 set= 时回退 setRaw=
    assert a.frozen is True and a.thaw_count == 0
    assert a.observed_state == FROZEN
    assert a.is_foreground() is False

    assert (b.slot, b.kind, b.pid, b.name, b.uid) == (6, "svc", 9002, "com.example.nooom", "u0a10")
    assert b.adj is None and b.set_adj is None
    assert b.frozen is False and b.thaw_count == 0
    assert b.fg_services == ()
    assert b.running_jobs == (1,)  # 非数字项被跳过
    assert b.observed_state == ACTIVE
    assert b.is_foreground() is False  # svc 且无 adj 负分


def test_activity_record_helpers():
    fg = _rec("a", kind="fg", adj=0)
    assert fg.is_foreground() is True and fg.observed_state == ACTIVE

    frozen_cch = _rec("b", kind="cch", adj=920, frozen=True)
    assert frozen_cch.observed_state == FROZEN  # frozen 优先于 kind

    svc = _rec("c", kind="svc", adj=500, fg_services=("mediaPlayback", "camera"))
    assert svc.has_keepalive() is True
    assert svc.keepalive_reasons() == (
        "foregroundService:camera",
        "foregroundService:mediaPlayback",
    )
    assert svc.is_foreground() is False

    mixed = _rec(
        "d",
        kind="svc",
        adj=200,
        fg_services=("camera",),
        bindings=("top",),
        running_jobs=(2001, 1001),
    )
    assert mixed.keepalive_reasons() == (
        "foregroundService:camera",
        "binding:top",
        "job:1001",
        "job:2001",
    )

    plain = _rec("e")
    assert plain.has_keepalive() is False
    assert plain.keepalive_reasons() == ()
    assert plain.observed_state == CACHED


# ---------------------------------------------------------------------------
# 解析：dumpsys jobscheduler
# ---------------------------------------------------------------------------


def test_parse_jobscheduler_fixture():
    snap = parse_jobscheduler(_load("jobscheduler.txt"))
    assert snap.in_deep_doze is True
    assert snap.next_maintenance_ms == 1900000
    assert len(snap.packages) == 3

    chat, nav, sync = snap.packages
    assert chat == PackageJobState(
        package="com.example.chat",
        standby_bucket="frequent",
        in_foreground=False,
        regular_used_ms=150000,
        expedited_used_ms=30000,
        active_jobs=(2001,),
    )
    assert nav.standby_bucket == "active"
    assert nav.in_foreground is True
    assert nav.regular_used_ms == 10000 and nav.expedited_used_ms == 0
    assert nav.active_jobs == ()
    assert sync.standby_bucket == "working_set"
    assert sync.in_foreground is False
    assert sync.regular_used_ms == 160000
    assert sync.active_jobs == (3001,)


def test_parse_jobscheduler_defaults_aliases_and_override():
    text = """\
JOB SCHEDULER
  Package com.example.bare (userId=0):
    inDeepDoze=true
    unrelated=42
  Package com.example.alias:
    Standby bucket: 30 (FREQUENT)
    In foreground: FALSE
    activeJobs=[3001, 3002]
  Package com.example.bare (userId=0):
    standbyBucket=55
    regularUsedMs=1234
"""
    snap = parse_jobscheduler(text)
    assert snap.in_deep_doze is True
    assert snap.next_maintenance_ms is None
    assert [p.package for p in snap.packages] == ["com.example.bare", "com.example.alias"]

    bare, alias = snap.packages
    assert bare.standby_bucket == "bucket_55"
    assert bare.in_foreground is True  # 缺省 True
    assert bare.regular_used_ms == 1234
    assert bare.expedited_used_ms == 0
    assert bare.active_jobs == ()

    assert alias.standby_bucket == "frequent"
    assert alias.in_foreground is False
    assert alias.regular_used_ms == 0
    assert alias.active_jobs == (3001, 3002)

    empty = parse_jobscheduler("")
    assert empty == SchedulerSnapshot(packages=(), in_deep_doze=False, next_maintenance_ms=None)


def test_normalize_standby_bucket():
    cases = {
        "": "active",
        "30 (FREQUENT)": "frequent",
        "10": "active",
        "ACTIVE": "active",
        "working_set": "working_set",
        " 45 (RESTRICTED) ": "restricted",
        "5": "exempted",
        "50": "never",
        "99": "bucket_99",
        " 40 (rare)": "rare",
    }
    for raw, expected in cases.items():
        assert normalize_standby_bucket(raw) == expected, raw


# ---------------------------------------------------------------------------
# 回放校验：dumpsys activity processes → KeepAliveProcess
# ---------------------------------------------------------------------------


def test_replay_fixture_four_snapshots_all_match():
    texts = [_load(f"activity_processes_t{i}.txt") for i in (1, 2, 3, 4)]
    timestamps = [0, 15_000, 55_000, 95_000]
    snapshots = [
        ActivitySnapshot(ts_ms=ts, processes=parse_activity_processes(text))
        for ts, text in zip(timestamps, texts)
    ]
    report = replay_activity(snapshots)

    assert report.snapshots == 4
    assert report.processes == 5
    assert report.evaluations == 15  # 5 进程 × 3 次后续快照
    assert report.matched == 15
    assert report.mismatches == ()
    assert report.agreement == 1.0
    assert report.model_thaw_count == 1  # chat:push 在作业 2001 到来时被解冻一次
    assert report.observed_thaw_delta == 1  # thawCount 3 → 4


def test_replay_flags_early_freeze():
    report = replay_activity(
        [
            _snap(0, _rec("a", frozen=False)),
            _snap(5_000, _rec("a", frozen=True)),  # 防抖未满 10s 就冻结
            _snap(20_000, _rec("a", frozen=True)),  # 满防抖后模型也冻结 → 一致
        ]
    )
    assert report.evaluations == 2
    assert report.matched == 1
    assert report.agreement == 0.5
    assert len(report.mismatches) == 1
    m = report.mismatches[0]
    assert (m.ts_ms, m.name, m.kind) == (5_000, "a", "model_cached_observed_frozen")
    assert "kind=cch adj=900" in m.detail
    assert "block=-" in m.detail
    assert report.model_thaw_count == 0
    assert report.observed_thaw_delta == 0


def test_replay_flags_freeze_with_keepalive():
    rec = dict(kind="svc", adj=500, fg_services=("dataSync",))
    report = replay_activity(
        [
            _snap(0, _rec("sync", **rec)),
            _snap(20_000, _rec("sync", frozen=True, **rec)),
        ]
    )
    assert report.evaluations == 1 and report.matched == 0
    m = report.mismatches[0]
    assert m.kind == "model_active_observed_frozen"
    assert "block=keepalive:foregroundService:dataSync" in m.detail


def test_replay_flags_unexplained_active_to_cached():
    report = replay_activity(
        [
            _snap(0, _rec("svc0", kind="svc", adj=500)),  # svc 但没有任何已建模的保活来源
            _snap(20_000, _rec("svc0", kind="cch", adj=900)),
        ]
    )
    assert report.evaluations == 1 and report.matched == 0
    assert report.mismatches[0].kind == "model_active_observed_cached"


def test_replay_flags_model_frozen_observed_active():
    report = replay_activity(
        [
            _snap(0, _rec("a", frozen=False)),
            _snap(15_000, _rec("a", frozen=True)),
            _snap(20_000, _rec("a", kind="svc", adj=500, frozen=False)),
        ]
    )
    assert report.evaluations == 2
    assert report.matched == 1
    assert len(report.mismatches) == 1
    m = report.mismatches[0]
    assert (m.ts_ms, m.kind) == (20_000, "model_frozen_observed_active")


def test_replay_late_process_seeded_without_evaluation():
    report = replay_activity(
        [
            _snap(0, _rec("a", frozen=False)),
            _snap(15_000, _rec("a", frozen=True), _rec("b", frozen=False)),
        ]
    )
    assert report.snapshots == 2
    assert report.processes == 2
    assert report.evaluations == 1  # 只有基线进程 a 被判定；b 首次出现只做定种
    assert report.matched == 1
    assert report.mismatches == ()


def test_replay_empty_and_single_snapshot():
    empty = replay_activity([])
    assert empty.snapshots == 0 and empty.processes == 0
    assert empty.evaluations == 0 and empty.matched == 0
    assert empty.mismatches == ()
    assert empty.agreement == 1.0
    assert empty.model_thaw_count == 0 and empty.observed_thaw_delta == 0

    single = replay_activity([_snap(0, _rec("a"))])
    assert single.snapshots == 1 and single.processes == 1
    assert single.evaluations == 0 and single.matched == 0
    assert single.agreement == 1.0


def test_replay_reenter_defer_and_custom_config():
    cfg = KeepAliveConfig(debounce_ms=2_000, reenter_defer_ms=5_000)
    report = replay_activity(
        [
            _snap(0, _rec("sync", kind="svc", adj=500, fg_services=("dataSync",))),
            _snap(1_000, _rec("sync", kind="cch", adj=900, fg_services=())),
            # 1000 时前台服务解除 → cached_since = 1000 + 5000 = 6000
            _snap(7_000, _rec("sync", kind="cch", adj=900, frozen=False)),  # 7000-6000=1000 < 2000
            _snap(8_000, _rec("sync", kind="cch", adj=900, frozen=True)),  # 8000-6000=2000 ≥ 2000
        ],
        cfg,
    )
    assert report.evaluations == 3
    assert report.matched == 3
    assert report.mismatches == ()
    assert report.agreement == 1.0


def test_replay_thaw_count_via_binding():
    report = replay_activity(
        [
            _snap(0, _rec("chat", kind="cch", adj=920, frozen=True, thaw=5)),
            _snap(1_000, _rec("chat", kind="svc", adj=200, thaw=6, bindings=("top",))),
            _snap(2_000, _rec("chat", kind="cch", adj=920, thaw=6, bindings=())),
        ]
    )
    assert report.evaluations == 2
    assert report.matched == 2
    assert report.mismatches == ()
    assert report.model_thaw_count == 1
    assert report.observed_thaw_delta == 1


# ---------------------------------------------------------------------------
# 回放校验：dumpsys jobscheduler → JobQuotaTracker
# ---------------------------------------------------------------------------


def test_reconcile_jobscheduler_default_policy():
    snap = parse_jobscheduler(_load("jobscheduler.txt"))
    findings = reconcile_jobscheduler(snap)
    assert len(findings) == 6

    chat_reg, chat_exp, nav_reg, nav_exp, sync_reg, sync_exp = findings

    assert (chat_reg.package, chat_reg.kind) == ("com.example.chat", JOB_KIND_REGULAR)
    assert (chat_reg.quota_ms, chat_reg.used_ms, chat_reg.remaining_ms) == (150000, 150000, 0)
    assert chat_reg.over_quota is False
    assert chat_reg.exhausted_with_active_jobs is True  # 配额用尽但 [2001] 仍在跑
    assert chat_reg.standby_bucket == "frequent"

    assert (chat_exp.kind, chat_exp.quota_ms, chat_exp.used_ms, chat_exp.remaining_ms) == (
        JOB_KIND_EXPEDITED,
        60000,
        30000,
        30000,
    )
    assert chat_exp.over_quota is False
    assert chat_exp.exhausted_with_active_jobs is False  # 还有剩余

    assert (nav_reg.quota_ms, nav_reg.used_ms, nav_reg.remaining_ms) == (600000, 10000, 590000)
    assert (nav_exp.quota_ms, nav_exp.used_ms, nav_exp.remaining_ms) == (120000, 0, 120000)

    assert (sync_reg.quota_ms, sync_reg.used_ms, sync_reg.remaining_ms) == (150000, 160000, 0)
    assert sync_reg.over_quota is True  # 真机用量超过模型配额 → 回放核对要暴露的差异
    assert sync_reg.exhausted_with_active_jobs is True

    assert (sync_exp.quota_ms, sync_exp.used_ms, sync_exp.remaining_ms) == (60000, 0, 60000)
    assert sync_exp.over_quota is False


def test_reconcile_jobscheduler_fgs_running_and_custom_policy():
    snap = parse_jobscheduler(_load("jobscheduler.txt"))

    # nav 正在跑前台服务：in_foreground=True 但 fgs_running=True → 常规配额 600000 × 0.5
    findings = reconcile_jobscheduler(snap, fgs_running={"com.example.nav": True})
    nav_reg = findings[2]
    assert (nav_reg.quota_ms, nav_reg.remaining_ms) == (300000, 290000)
    nav_exp = findings[3]
    assert nav_exp.quota_ms == 120000  # 加急通道不受 FGS 倍率影响

    custom = JobQuotaPolicy(
        regular_quota_ms=200_000,
        regular_quota_background_ratio=1.0,
        fgs_regular_ratio=1.0,
        expedited_quota_ms=10_000,
        min_quota_ms=1_000,
    )
    findings = reconcile_jobscheduler(snap, custom)
    chat_reg, chat_exp, nav_reg, nav_exp, sync_reg, sync_exp = findings
    assert (chat_reg.quota_ms, chat_reg.remaining_ms, chat_reg.over_quota) == (200000, 50000, False)
    assert (chat_exp.quota_ms, chat_exp.remaining_ms, chat_exp.over_quota) == (10000, 0, True)
    assert chat_exp.exhausted_with_active_jobs is True
    assert (sync_reg.quota_ms, sync_reg.remaining_ms, sync_reg.over_quota) == (200000, 40000, False)
    assert sync_exp.quota_ms == 10000

    floored = JobQuotaPolicy(
        regular_quota_ms=100_000,
        regular_quota_background_ratio=0.5,
        fgs_regular_ratio=0.5,
        min_quota_ms=80_000,
    )
    findings = reconcile_jobscheduler(snap, floored)
    # chat: 100000 × 0.5(后台) × 0.5(非 active) = 25000 → 被 min_quota_ms 抬到 80000
    assert findings[0].quota_ms == 80_000
    assert findings[0].over_quota is True  # 用过 150000 > 80000
    assert findings[4].quota_ms == 80_000  # sync 同样被抬到下限
    assert findings[4].over_quota is True  # 160000 > 80000


def test_reconcile_jobscheduler_empty():
    assert reconcile_jobscheduler(SchedulerSnapshot(packages=())) == ()


def test_parsed_jobscheduler_drives_wake_scheduler():
    snap = parse_jobscheduler(_load("jobscheduler.txt"))
    chat = snap.packages[0]
    assert chat.package == "com.example.chat"

    proc = KeepAliveProcess("com.example.chat:push")
    proc.on_background(0)
    proc.tick(10_000)
    assert proc.is_frozen()

    tracker = JobQuotaTracker()
    sched = JobWakeScheduler(tracker, thaw_latency_ms=50)
    common = dict(
        standby_bucket=chat.standby_bucket,
        in_foreground=chat.in_foreground,
        in_deep_doze=snap.in_deep_doze,
        next_maintenance_ms=snap.next_maintenance_ms,
    )

    # 深度 Doze 中常规作业 → 延后到维护窗口，不解冻、不扣配额
    d1 = sched.request(proc, JobRequest(2002, chat.package, 10_000), 20_000, **common)
    assert d1.accepted is False and d1.deferred is True
    assert d1.reason == "doze_deferred"
    assert d1.run_at_ms == 1_900_000
    assert d1.thawed is False
    assert proc.is_frozen() and proc.thaw_count == 0
    assert tracker.remaining_ms(
        chat.package, JOB_KIND_REGULAR, 20_000, standby_bucket="frequent", in_foreground=False
    ) == 150_000

    # 加急作业绕过 Doze：配额足够 → 接受，冻结进程先解冻（run_at = now + 50）
    d2 = sched.request(
        proc,
        JobRequest(2003, chat.package, 10_000, kind=JOB_KIND_EXPEDITED),
        20_000,
        **common,
    )
    assert d2.accepted is True and d2.deferred is False
    assert d2.reason == "ok" and d2.thawed is True
    assert d2.run_at_ms == 20_050
    assert proc.thaw_count == 1
    assert proc.state == ACTIVE
    assert proc.has_keepalive() is True
    assert tracker.remaining_ms(
        chat.package, JOB_KIND_EXPEDITED, 20_000, standby_bucket="frequent", in_foreground=False
    ) == 50_000

    # 作业完成 → 解冻计数保留，重新回到 cached 并计入 reenter_defer
    assert sched.complete_job(proc, 2003, 30_000) is True
    assert proc.state == CACHED
    assert proc.has_keepalive() is False
    proc.tick(59_999)
    assert proc.state == CACHED
    proc.tick(70_000)
    assert proc.state == FROZEN
