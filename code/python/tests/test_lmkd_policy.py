import pytest

from sysperf.lmkd import CRITICAL, MEDIUM, NONE
from sysperf.lmkd_policy import (
    MS_PER_AVG10_UNIT,
    LmkdConfig,
    LmkdStrategy,
    MemorySample,
    avg10_to_stall_ms,
)

CACHED = [
    {"name": "com.a", "pid": 200, "oom_score_adj": 900, "rss_kb": 50000},
    {"name": "com.b", "pid": 300, "oom_score_adj": 900, "rss_kb": 80000},
    {"name": "system_server", "pid": 100, "oom_score_adj": -900, "rss_kb": 100000},
]


def test_avg10_to_stall_ms():
    assert MS_PER_AVG10_UNIT == 10.0
    assert avg10_to_stall_ms(0.0) == 0.0
    assert avg10_to_stall_ms(7.0) == 70.0
    assert avg10_to_stall_ms(70.0) == 700.0


def test_default_config_and_low_ram_preset():
    c = LmkdConfig()
    assert (
        c.psi_partial_stall_ms,
        c.psi_complete_stall_ms,
        c.critical_upgrade,
        c.upgrade_pressure,
        c.downgrade_pressure,
        c.swap_free_low_percentage,
        c.thrashing_limit,
        c.thrashing_limit_decay,
        c.kill_timeout_ms,
        c.medium_adj,
        c.critical_adj,
        c.kill_heaviest_task,
    ) == (70.0, 700.0, False, 100.0, 100.0, 10.0, 100.0, 10.0, 100, 800, 0, False)
    assert c.thrashing_decay_step == 10.0

    low = LmkdConfig.for_low_ram()
    assert low.psi_partial_stall_ms == 200.0
    assert low.thrashing_limit == 30.0
    assert low.thrashing_limit_decay == 50.0
    assert low.thrashing_decay_step == 15.0
    # 其余保持高端默认值
    assert low.psi_complete_stall_ms == 700.0
    assert low.medium_adj == 800
    assert low.kill_timeout_ms == 100


def test_config_validation():
    with pytest.raises(ValueError):
        LmkdConfig(psi_partial_stall_ms=0.0)
    with pytest.raises(ValueError):
        LmkdConfig(psi_partial_stall_ms=70.0, psi_complete_stall_ms=60.0)
    with pytest.raises(ValueError):
        LmkdConfig(upgrade_pressure=0.0)
    with pytest.raises(ValueError):
        LmkdConfig(upgrade_pressure=120.0)
    with pytest.raises(ValueError):
        LmkdConfig(downgrade_pressure=0.0)
    with pytest.raises(ValueError):
        LmkdConfig(swap_free_low_percentage=101.0)
    with pytest.raises(ValueError):
        LmkdConfig(thrashing_limit=0.0)
    with pytest.raises(ValueError):
        LmkdConfig(thrashing_limit_decay=0.0)
    with pytest.raises(ValueError):
        LmkdConfig(kill_timeout_ms=-1)
    with pytest.raises(ValueError):
        LmkdConfig(critical_adj=-1)
    with pytest.raises(ValueError):
        LmkdConfig(medium_adj=500, critical_adj=500)


def test_level_boundaries_default_config():
    s = LmkdStrategy()
    d = s.decide(MemorySample(now_ms=0, psi_some_avg10=6.9), CACHED)
    assert d.level == NONE and d.reason == "no_pressure"
    assert d.kill_allowed is False and d.victim is None
    assert d.psi_some_stall_ms == 69.0

    # 70ms → MEDIUM；无抖动且无 swap → 先交给内核回收
    d = s.decide(MemorySample(now_ms=10, psi_some_avg10=7.0), CACHED)
    assert d.level == MEDIUM and d.level_name == "medium"
    assert d.reason == "reclaim_effective" and d.kill_allowed is False
    assert s.kill_count == 0

    # full 700ms → CRITICAL，跳过 thrashing/swap 门槛直接杀
    d = s.decide(MemorySample(now_ms=20, psi_full_avg10=70.0), CACHED)
    assert d.level == CRITICAL and d.level_name == "critical"
    assert d.reason == "killed" and d.kill_allowed is True
    assert d.victim["name"] == "com.a"  # 同分（adj=900）时默认 kill_heaviest_task=False 取小 pid
    assert s.kill_count == 1 and s.last_kill_ms == 20

    # critical_upgrade=False 时 some 再高也只是 MEDIUM（full 未达 complete 阈值）
    d2 = LmkdStrategy().decide(MemorySample(now_ms=0, psi_some_avg10=80.0), CACHED)
    assert d2.level == MEDIUM and d2.reason == "reclaim_effective"


def test_critical_upgrade_via_some_pressure():
    s = LmkdStrategy(LmkdConfig(critical_upgrade=True, upgrade_pressure=80.0))
    # t_up = 700 × 80% = 560ms → some avg10 56.0
    d = s.decide(MemorySample(now_ms=0, psi_some_avg10=55.9), CACHED)
    assert d.level == MEDIUM and d.psi_some_stall_ms == 559.0
    d = s.decide(MemorySample(now_ms=10, psi_some_avg10=56.0), CACHED)
    assert d.level == CRITICAL and d.reason == "killed" and d.victim["name"] == "com.a"

    # upgrade_pressure=100（默认）时 some 必须自身达到 complete 阈值 700ms
    s2 = LmkdStrategy(LmkdConfig(critical_upgrade=True))
    assert s2.decide(MemorySample(now_ms=0, psi_some_avg10=69.9), ()).level == MEDIUM
    assert s2.decide(MemorySample(now_ms=10, psi_some_avg10=70.0), ()).level == CRITICAL


def test_downgrade_hysteresis_medium():
    s = LmkdStrategy(LmkdConfig(downgrade_pressure=50.0))
    # t_med=70ms，降级门槛 35ms（avg10 3.5）
    assert s.decide(MemorySample(now_ms=0, psi_some_avg10=10.0), ()).level == MEDIUM
    d = s.decide(MemorySample(now_ms=10, psi_some_avg10=5.0), ())  # 50ms：低于入口但仍在滞回区
    assert d.level == MEDIUM and d.reason == "reclaim_effective"
    d = s.decide(MemorySample(now_ms=20, psi_some_avg10=3.4), ())  # 34ms < 35ms → 降级
    assert d.level == NONE and d.reason == "no_pressure"
    # 压力回来立即升级
    assert s.decide(MemorySample(now_ms=30, psi_some_avg10=7.0), ()).level == MEDIUM


def test_downgrade_hysteresis_critical():
    s = LmkdStrategy(LmkdConfig(downgrade_pressure=50.0))
    assert s.decide(MemorySample(now_ms=0, psi_full_avg10=75.0), ()).level == CRITICAL
    # full 掉到 400ms（>= 350ms 滞回门槛），some 100ms → 保持 CRITICAL
    d = s.decide(MemorySample(now_ms=10, psi_full_avg10=40.0, psi_some_avg10=10.0), ())
    assert d.level == CRITICAL
    # full 300ms < 350ms 且 critical_upgrade=False → 回到 enter=MEDIUM（some 100ms >= 70ms）
    d = s.decide(MemorySample(now_ms=20, psi_full_avg10=30.0, psi_some_avg10=10.0), ())
    assert d.level == MEDIUM
    # some 30ms < 35ms → 才回到 NONE
    d = s.decide(MemorySample(now_ms=30, psi_full_avg10=0.0, psi_some_avg10=3.0), ())
    assert d.level == NONE


def test_downgrade_hysteresis_with_critical_upgrade():
    s = LmkdStrategy(
        LmkdConfig(critical_upgrade=True, upgrade_pressure=80.0, downgrade_pressure=50.0)
    )
    # t_up=560ms，滞回门槛 280ms
    assert s.decide(MemorySample(now_ms=0, psi_some_avg10=60.0), ()).level == CRITICAL
    d = s.decide(MemorySample(now_ms=10, psi_some_avg10=30.0), ())  # 300ms >= 280ms → 保持
    assert d.level == CRITICAL
    d = s.decide(MemorySample(now_ms=20, psi_some_avg10=25.0), ())  # 250ms < 280ms → 降为 MEDIUM
    assert d.level == MEDIUM
    d = s.decide(MemorySample(now_ms=30, psi_some_avg10=20.0), ())  # 200ms >= 70ms → MEDIUM
    assert d.level == MEDIUM
    d = s.decide(MemorySample(now_ms=40, psi_some_avg10=3.0), ())  # 30ms < 35ms → NONE
    assert d.level == NONE


def test_thrashing_ratio_and_limit_raise():
    s = LmkdStrategy()  # 基线 100，步长 10，地板 10
    # 第 1 轮：首次采样没有增量 → 不算抖动；NONE 轮把下一轮阈值衰减到 90
    d = s.decide(MemorySample(now_ms=0, pgscan=1000, pgsteal=1000), ())
    assert d.thrashing_pct == 0.0 and d.thrashing is False
    assert d.thrashing_limit == 100.0 and s.thrashing_limit == 90.0

    # 第 2 轮：增量 scan=1000、steal=500 → 100×(500/500)=100.0 > 90 → 抖动
    d = s.decide(
        MemorySample(now_ms=10, psi_some_avg10=10.0, pgscan=2000, pgsteal=1500), ()
    )
    assert d.thrashing_pct == 100.0 and d.thrashing is True
    assert d.thrashing_limit == 90.0
    assert d.level == MEDIUM and d.kill_allowed is True and d.reason == "no_victim"
    # 抖动命中（MEDIUM 级）→ 阈值回升 +10 回到基线
    assert s.thrashing_limit == 100.0

    # 第 3 轮：增量 scan=1000、steal=1000 → 无未回收页 → 不抖动，回到 reclaim_effective
    d = s.decide(
        MemorySample(now_ms=20, psi_some_avg10=10.0, pgscan=3000, pgsteal=2500), ()
    )
    assert d.thrashing_pct == 0.0 and d.thrashing is False
    assert d.reason == "reclaim_effective" and d.thrashing_limit == 100.0
    assert s.thrashing_limit == 100.0

    # 第 4 轮：增量 scan=100、steal=0 → 100×100/max(0,1)=10000.0 → 抖动
    d = s.decide(
        MemorySample(now_ms=30, psi_some_avg10=10.0, pgscan=3100, pgsteal=2500), ()
    )
    assert d.thrashing_pct == 10000.0 and d.thrashing is True
    assert d.reason == "no_victim"


def test_thrashing_limit_decay_reaches_floor():
    s = LmkdStrategy()
    first = s.decide(MemorySample(now_ms=0), ())
    assert first.thrashing_limit == 100.0
    assert s.thrashing_limit == 90.0
    for i in range(1, 9):
        d = s.decide(MemorySample(now_ms=i * 10), ())
        # 第 i+1 轮判定用的是 100 - 10×i（第 2 轮 90 ... 第 9 轮 20）
        assert d.thrashing_limit == 100.0 - 10.0 * i
    # 第 9 轮之后衰减到地板 10，之后不再下降
    assert s.thrashing_limit == 10.0
    for i in range(3):
        d = s.decide(MemorySample(now_ms=100 + i * 10), ())
        assert d.thrashing_limit == 10.0
    assert s.thrashing_limit == 10.0

    low = LmkdStrategy(LmkdConfig.for_low_ram())  # 基线 30，步长 15，地板 15
    low_first = low.decide(MemorySample(now_ms=0), ())
    assert low_first.thrashing_limit == 30.0
    assert low.thrashing_limit == 15.0
    low_second = low.decide(MemorySample(now_ms=10), ())
    assert low_second.thrashing_limit == 15.0 and low.thrashing_limit == 15.0


def test_gate_reclaim_effective_vs_swap_low_and_thrashing():
    procs = [{"name": "com.cached", "pid": 11, "oom_score_adj": 900, "rss_kb": 4000}]
    s = LmkdStrategy()
    # swap 余量 50%，不抖动 → 不杀
    d = s.decide(
        MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=500), procs
    )
    assert d.level == MEDIUM and d.swap_free_pct == 50.0 and d.swap_low is False
    assert d.reason == "reclaim_effective" and d.kill_allowed is False
    assert d.victim is None and s.kill_count == 0

    # swap 余量 9.9% < 10% → swap_low → 进入杀进程分支
    d = s.decide(
        MemorySample(now_ms=10, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=99), procs
    )
    assert d.swap_free_pct == 9.9 and d.swap_low is True
    assert d.reason == "killed" and d.victim["name"] == "com.cached"
    assert s.kill_count == 1

    # 边界：刚好 10% 不算低
    s2 = LmkdStrategy()
    d = s2.decide(
        MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=100), procs
    )
    assert d.swap_free_pct == 10.0 and d.swap_low is False and d.reason == "reclaim_effective"

    # 无 swap 设备：swap_free_pct 记 100.0、swap_low 恒 False
    s3 = LmkdStrategy()
    d = s3.decide(
        MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=0, swap_free_kb=0), procs
    )
    assert d.swap_free_pct == 100.0 and d.swap_low is False
    assert d.reason == "reclaim_effective"

    # 抖动命中（即使 swap 余量 80%）→ 允许杀
    s4 = LmkdStrategy()
    s4.decide(MemorySample(now_ms=0, pgscan=1000, pgsteal=1000), ())  # 建立基线，阈值衰减到 90
    assert s4.thrashing_limit == 90.0
    d = s4.decide(
        MemorySample(
            now_ms=10,
            psi_some_avg10=10.0,
            swap_total_kb=1000,
            swap_free_kb=800,
            pgscan=2000,
            pgsteal=1100,
        ),
        procs,
    )
    assert d.thrashing_pct == 900.0 and d.thrashing is True and d.thrashing_limit == 90.0
    assert d.swap_low is False
    assert d.reason == "killed" and d.victim["name"] == "com.cached"
    assert s4.kill_count == 1
    assert s4.thrashing_limit == 100.0  # 抖动命中 → 回升到基线


def test_critical_bypasses_reclaim_gates_and_adj_threshold():
    procs = [
        {"name": "system_server", "pid": 100, "oom_score_adj": -900, "rss_kb": 100000},
        {"name": "com.ui", "pid": 300, "oom_score_adj": 0, "rss_kb": 20000},
        {"name": "com.fg", "pid": 400, "oom_score_adj": 200, "rss_kb": 8000},
        {"name": "com.persist", "pid": 500, "oom_score_adj": 700, "rss_kb": 9000},
    ]
    s = LmkdStrategy()
    d = s.decide(
        MemorySample(now_ms=0, psi_full_avg10=70.0, swap_total_kb=1000, swap_free_kb=800), procs
    )
    # CRITICAL：不抖动、swap 80% 不紧，但 complete stall 直接杀；critical_adj=0
    assert d.level == CRITICAL and d.thrashing is False and d.swap_low is False
    assert d.min_adj == 0 and d.reason == "killed"
    assert d.victim["name"] == "com.persist" and d.victim["oom_score_adj"] == 700

    # CRITICAL 下 adj=0 也合法（负数系统进程仍被排除）；进程列表可以传生成器
    s2 = LmkdStrategy()
    d = s2.decide(
        MemorySample(now_ms=0, psi_full_avg10=70.0),
        (p for p in procs if p["name"] in ("system_server", "com.ui")),
    )
    assert d.reason == "killed" and d.victim["name"] == "com.ui"

    # 只有负分进程 → 门槛通过但无人可杀
    s3 = LmkdStrategy()
    d = s3.decide(
        MemorySample(now_ms=0, psi_full_avg10=70.0),
        [{"name": "system_server", "pid": 100, "oom_score_adj": -900, "rss_kb": 1}],
    )
    assert d.reason == "no_victim" and d.kill_allowed is True
    assert d.victim is None and s3.kill_count == 0


def test_medium_adj_threshold_gate():
    procs = [{"name": "com.persist", "pid": 500, "oom_score_adj": 700, "rss_kb": 9000}]
    s = LmkdStrategy()
    # MEDIUM + swap_low 进入杀进程分支；medium_adj=800：adj=700 不可杀
    d = s.decide(
        MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=50), procs
    )
    assert d.level == MEDIUM and d.min_adj == 800
    assert d.reason == "no_victim" and d.kill_allowed is True and d.victim is None

    procs.append({"name": "com.cached", "pid": 600, "oom_score_adj": 800, "rss_kb": 3000})
    procs.append({"name": "broken_no_adj", "pid": 1, "rss_kb": 999999})
    d = s.decide(
        MemorySample(now_ms=200, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=50), procs
    )
    # 边界 adj == 800 可杀；缺少 oom_score_adj 的条目被跳过
    assert d.reason == "killed" and d.victim["name"] == "com.cached"
    assert s.kill_count == 1


def test_kill_timeout_cooldown():
    s = LmkdStrategy()  # kill_timeout_ms=100
    procs = [{"name": "com.cached", "pid": 11, "oom_score_adj": 900, "rss_kb": 4000}]
    d = s.decide(MemorySample(now_ms=1000, psi_full_avg10=70.0), procs)
    assert d.reason == "killed" and d.cooldown_remaining_ms == 0
    assert s.kill_count == 1 and s.last_kill_ms == 1000

    d = s.decide(MemorySample(now_ms=1050, psi_full_avg10=70.0), procs)
    assert d.reason == "kill_timeout" and d.kill_allowed is False and d.victim is None
    assert d.cooldown_remaining_ms == 50 and s.kill_count == 1

    d = s.decide(MemorySample(now_ms=1099, psi_full_avg10=70.0), procs)
    assert d.reason == "kill_timeout" and d.cooldown_remaining_ms == 1

    d = s.decide(MemorySample(now_ms=1100, psi_full_avg10=70.0), procs)
    assert d.reason == "killed" and d.cooldown_remaining_ms == 0 and s.kill_count == 2

    # 门槛顺序：reclaim_effective 优先于 kill_timeout 报告
    s2 = LmkdStrategy()
    assert s2.decide(MemorySample(now_ms=0, psi_full_avg10=70.0), procs).reason == "killed"
    d = s2.decide(MemorySample(now_ms=50, psi_some_avg10=10.0), procs)
    assert d.level == MEDIUM and d.reason == "reclaim_effective"

    # kill_timeout_ms=0（关闭冷却）：同一时刻也可以连续杀
    s3 = LmkdStrategy(LmkdConfig(kill_timeout_ms=0))
    assert s3.decide(MemorySample(now_ms=0, psi_full_avg10=70.0), procs).reason == "killed"
    assert s3.decide(MemorySample(now_ms=0, psi_full_avg10=70.0), procs).reason == "killed"
    assert s3.kill_count == 2


def test_kill_heaviest_task_switch():
    procs = [
        {"name": "small_pid_small_rss", "pid": 11, "oom_score_adj": 900, "rss_kb": 3000},
        {"name": "big_pid_big_rss", "pid": 12, "oom_score_adj": 900, "rss_kb": 9000},
    ]
    d = LmkdStrategy().decide(MemorySample(now_ms=0, psi_full_avg10=70.0), procs)
    assert d.victim["name"] == "small_pid_small_rss"  # kill_heaviest_task=False：同分取小 pid
    d = LmkdStrategy(LmkdConfig(kill_heaviest_task=True)).decide(
        MemorySample(now_ms=0, psi_full_avg10=70.0), procs
    )
    assert d.victim["name"] == "big_pid_big_rss"  # 同分取 RSS 最大


def test_low_ram_preset_behaviour():
    s = LmkdStrategy(LmkdConfig.for_low_ram())  # partial 200ms、抖动基线 30、步长 15
    procs = [{"name": "com.cached", "pid": 11, "oom_score_adj": 900, "rss_kb": 4000}]
    d = s.decide(MemorySample(now_ms=0, psi_some_avg10=19.9), procs)  # 199ms < 200ms
    assert d.level == NONE and d.reason == "no_pressure"
    assert d.thrashing_limit == 30.0 and s.thrashing_limit == 15.0

    # 200ms → MEDIUM；本轮建立 pgscan 基线（增量为 0，不抖动）
    d = s.decide(MemorySample(now_ms=10, psi_some_avg10=20.0, pgscan=1000, pgsteal=1000), procs)
    assert d.level == MEDIUM and d.thrashing is False and d.reason == "reclaim_effective"
    assert d.thrashing_limit == 15.0 and s.thrashing_limit == 15.0

    # 增量 scan=1000、steal=500 → 100.0 > 15 → 抖动 → 杀；阈值回升到基线 30
    d = s.decide(MemorySample(now_ms=20, psi_some_avg10=20.0, pgscan=2000, pgsteal=1500), procs)
    assert d.thrashing_pct == 100.0 and d.thrashing is True
    assert d.thrashing_limit == 15.0 and s.thrashing_limit == 30.0
    assert d.reason == "killed" and s.kill_count == 1


def test_sample_validation_and_counter_reset():
    s = LmkdStrategy()
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, psi_some_avg10=-0.1), ())
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, psi_full_avg10=100.1), ())
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, swap_total_kb=-1), ())
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, swap_total_kb=100, swap_free_kb=101), ())
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, pgscan=-1), ())
    with pytest.raises(ValueError):
        s.decide(MemorySample(now_ms=0, pgsteal=-1), ())

    # 计数器回绕（变小）→ 按无增量处理，不报错也不算抖动
    s.decide(MemorySample(now_ms=0, pgscan=5000, pgsteal=4000), ())
    d = s.decide(MemorySample(now_ms=10, pgscan=100, pgsteal=50), ())
    assert d.thrashing_pct == 0.0 and d.thrashing is False

    # steal 增量大于 scan 增量（脏数据）→ 钳制为全部回收，不算抖动
    s2 = LmkdStrategy()
    s2.decide(MemorySample(now_ms=0, pgscan=0, pgsteal=0), ())
    d = s2.decide(MemorySample(now_ms=10, pgscan=100, pgsteal=500), ())
    assert d.thrashing_pct == 0.0 and d.thrashing is False


def test_psi_upper_boundary_critical():
    s = LmkdStrategy()
    d = s.decide(MemorySample(now_ms=0, psi_some_avg10=100.0, psi_full_avg10=100.0), ())
    assert d.level == CRITICAL
    assert d.psi_some_stall_ms == 1000.0 and d.psi_full_stall_ms == 1000.0
    assert d.reason == "no_victim" and d.kill_allowed is True
