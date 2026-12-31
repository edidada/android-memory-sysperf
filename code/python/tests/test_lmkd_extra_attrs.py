"""LMKD 剩余 6 个 `ro.lmk.*` 属性建模测试（knowledge/02 第 4.5 节）。

覆盖 `LmkdConfig` 新增的 6 个字段：
- `low_adj`（ro.lmk.low）：LOW 等级最小 adj，1001 = 禁用；
- `use_minfree_levels`（ro.lmk.use_minfree_levels）：切到水位/比例阈值定级（可到 LOW）；
- `direct_reclaim_threshold_ms`（ro.lmk.direct_reclaim_threshold_ms）：卡在 direct reclaim 判“卡死”；
- `pressure_after_kill_min_score`（ro.lmk.pressure_after_kill_min_score）：kill 后紧邻一轮 poll 的候选门槛；
- `swap_compression_ratio`（ro.lmk.swap_compression_ratio）：可换出原始数据量 = 剩余 swap × 压缩比；
- `lowmem_min_oom_score`（ro.lmk.lowmem_min_oom_score）：内存极低（MemAvailable ≤ 2%）兜底门槛。
所有期望值均为按规则手算。
"""
import pytest

from sysperf.lmkd import CRITICAL, LOW, MEDIUM, NONE
from sysperf.lmkd_policy import (
    LOWMEM_AVAILABLE_MAX_PCT,
    MAX_OOM_SCORE_ADJ,
    LmkdConfig,
    LmkdStrategy,
    MemorySample,
)
from sysperf.lmkd_props import parse_lmkd_props

PROCS = [
    {"name": "com.cached.a", "pid": 101, "oom_score_adj": 900, "rss_kb": 30000},
    {"name": "com.cached.b", "pid": 102, "oom_score_adj": 850, "rss_kb": 20000},
    {"name": "com.perceptible", "pid": 103, "oom_score_adj": 500, "rss_kb": 40000},
    {"name": "com.fg", "pid": 104, "oom_score_adj": 100, "rss_kb": 50000},
    {"name": "system_server", "pid": 105, "oom_score_adj": -900, "rss_kb": 100000},
]

PERCEPTIBLE_ONLY = PROCS[2:]
WITHOUT_A = PROCS[1:]
WITHOUT_A_B = PROCS[2:]


def test_new_config_defaults():
    c = LmkdConfig()
    assert (
        c.low_adj,
        c.use_minfree_levels,
        c.direct_reclaim_threshold_ms,
        c.pressure_after_kill_min_score,
        c.swap_compression_ratio,
        c.lowmem_min_oom_score,
    ) == (1001, False, 0, 0, 1.0, 701)
    # for_low_ram() 只改 PSI partial / thrashing 相关 3 个字段，新字段沿用默认
    low = LmkdConfig.for_low_ram()
    assert (low.low_adj, low.use_minfree_levels, low.lowmem_min_oom_score) == (1001, False, 701)
    assert (low.direct_reclaim_threshold_ms, low.pressure_after_kill_min_score) == (0, 0)
    assert low.swap_compression_ratio == 1.0
    assert MAX_OOM_SCORE_ADJ == 1000 and LOWMEM_AVAILABLE_MAX_PCT == 2.0


def test_new_config_validation():
    # low_adj 必须在 [medium_adj, 1001]：默认 medium_adj=800
    with pytest.raises(ValueError, match="low_adj"):
        LmkdConfig(low_adj=799)
    with pytest.raises(ValueError, match="low_adj"):
        LmkdConfig(low_adj=1002)
    assert LmkdConfig(low_adj=800).low_adj == 800  # 等于 medium_adj 允许
    assert LmkdConfig(low_adj=1001).low_adj == 1001

    with pytest.raises(ValueError, match="direct_reclaim_threshold_ms"):
        LmkdConfig(direct_reclaim_threshold_ms=-1)
    assert LmkdConfig(direct_reclaim_threshold_ms=50).direct_reclaim_threshold_ms == 50

    with pytest.raises(ValueError, match="pressure_after_kill_min_score"):
        LmkdConfig(pressure_after_kill_min_score=-1)
    with pytest.raises(ValueError, match="pressure_after_kill_min_score"):
        LmkdConfig(pressure_after_kill_min_score=1002)
    assert LmkdConfig(pressure_after_kill_min_score=1001).pressure_after_kill_min_score == 1001

    with pytest.raises(ValueError, match="swap_compression_ratio"):
        LmkdConfig(swap_compression_ratio=-0.5)
    assert LmkdConfig(swap_compression_ratio=0.0).swap_compression_ratio == 0.0
    assert LmkdConfig(swap_compression_ratio=2.0).swap_compression_ratio == 2.0

    with pytest.raises(ValueError, match="lowmem_min_oom_score"):
        LmkdConfig(lowmem_min_oom_score=200)
    with pytest.raises(ValueError, match="lowmem_min_oom_score"):
        LmkdConfig(lowmem_min_oom_score=1002)
    assert LmkdConfig(lowmem_min_oom_score=201).lowmem_min_oom_score == 201
    assert LmkdConfig(lowmem_min_oom_score=1001).lowmem_min_oom_score == 1001


def test_min_adj_for_level_maps_low_medium_critical():
    s = LmkdStrategy(LmkdConfig(low_adj=950, medium_adj=800, critical_adj=100))
    assert s.min_adj_for_level(LOW) == 950
    assert s.min_adj_for_level(MEDIUM) == 800
    assert s.min_adj_for_level(CRITICAL) == 100
    assert s.min_adj_for_level(NONE) == 800  # NONE 不杀，返回 medium_adj 作为占位值
    # 默认 low_adj=1001：LOW 等级无人可杀（adj 最大 1000）
    assert LmkdStrategy().min_adj_for_level(LOW) == 1001


def test_minfree_mode_requires_memory_sample():
    s = LmkdStrategy(LmkdConfig(use_minfree_levels=True))
    with pytest.raises(ValueError, match="use_minfree_levels"):
        s.decide(MemorySample(now_ms=0), PROCS)


def test_minfree_mode_levels_and_low_adj_kill_walkthrough():
    s = LmkdStrategy(LmkdConfig(use_minfree_levels=True, low_adj=900))

    # 轮 1：MemAvailable 800/10000 = 8% → 水位口径 LOW；swap 40/1000（4%）< 10% → swap_low，
    # 门槛放行；冷却为空 → 按 low_adj=900 选 victim：只有 com.cached.a(900) 够格
    d1 = s.decide(
        MemorySample(
            now_ms=0,
            mem_available_kb=800,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=40,
        ),
        PROCS,
    )
    assert d1.level == LOW and d1.level_name == "low"
    assert d1.min_adj == 900 and d1.reason == "killed" and d1.kill_allowed is True
    assert d1.victim["name"] == "com.cached.a"
    assert d1.swap_free_pct == 4.0 and d1.swap_low is True and d1.swappable_kb == 40
    assert d1.lowmem is False and d1.direct_reclaim_stuck is False
    assert s.kill_count == 1 and s.last_kill_ms == 0

    # 轮 2：800 → 400（4%）→ 水位口径 MEDIUM；kill_timeout_ms=100，距上次 kill 50ms → 冷却
    d2 = s.decide(
        MemorySample(
            now_ms=50,
            mem_available_kb=400,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=40,
        ),
        PROCS,
    )
    assert d2.level == MEDIUM and d2.level_name == "medium"
    assert d2.min_adj == 800 and d2.reason == "kill_timeout"
    assert d2.kill_allowed is False and d2.victim is None
    assert d2.cooldown_remaining_ms == 50 and s.kill_count == 1

    # 轮 3：now=100 冷却结束；MEDIUM + swap_low → 按 medium_adj=800 选：a(900) 仍最大
    d3 = s.decide(
        MemorySample(
            now_ms=100,
            mem_available_kb=300,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=40,
        ),
        PROCS,
    )
    assert d3.level == MEDIUM and d3.min_adj == 800
    assert d3.reason == "killed" and d3.victim["name"] == "com.cached.a"
    assert s.kill_count == 2

    # 轮 4：可用 50% 且无 PSI → NONE，不杀
    d4 = s.decide(
        MemorySample(
            now_ms=200,
            mem_available_kb=5000,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=500,
        ),
        PROCS,
    )
    assert d4.level == NONE and d4.reason == "no_pressure" and d4.kill_allowed is False

    # 水位口径的 CRITICAL：可用 1% ≤ 2%；把 lowmem 兜底设为 1001（禁用）以单独观察 critical_adj
    s2 = LmkdStrategy(
        LmkdConfig(use_minfree_levels=True, low_adj=900, lowmem_min_oom_score=1001, kill_timeout_ms=0)
    )
    d5 = s2.decide(MemorySample(now_ms=0, mem_available_kb=100, mem_total_kb=10000), PROCS)
    assert d5.level == CRITICAL and d5.level_name == "critical"
    assert d5.lowmem is False and d5.min_adj == 0 and d5.reason == "killed"
    assert d5.victim["name"] == "com.cached.a"
    assert d5.swap_free_pct == 100.0 and d5.swappable_kb == 0 and d5.swap_low is False


def test_lowmem_gate_uses_lowmem_min_oom_score_regardless_of_level():
    s = LmkdStrategy()  # lowmem_min_oom_score=701，kill_timeout_ms=100
    # MemAvailable 200/10000 = 2.0% ≤ 2% → 内存极低；PSI 为 0（level=NONE）也直接兜底杀
    d1 = s.decide(MemorySample(now_ms=0, mem_available_kb=200, mem_total_kb=10000), PROCS)
    assert d1.lowmem is True and d1.level == NONE and d1.level_name == "none"
    assert d1.min_adj == 701 and d1.reason == "killed" and d1.kill_allowed is True
    assert d1.victim["name"] == "com.cached.a"
    assert s.kill_count == 1 and s.last_kill_ms == 0

    # 兜底也受 kill_timeout 冷却限制
    d2 = s.decide(MemorySample(now_ms=50, mem_available_kb=200, mem_total_kb=10000), PROCS)
    assert d2.lowmem is True and d2.reason == "kill_timeout"
    assert d2.kill_allowed is False and d2.victim is None
    assert d2.cooldown_remaining_ms == 50 and d2.min_adj == 701 and s.kill_count == 1

    # 边界：201/10000 = 2.01% > 2% → 不触发兜底，回到 NONE → no_pressure
    d3 = s.decide(MemorySample(now_ms=100, mem_available_kb=201, mem_total_kb=10000), PROCS)
    assert d3.lowmem is False and d3.reason == "no_pressure"
    assert d3.min_adj == 800 and d3.kill_allowed is False and s.kill_count == 1


def test_lowmem_min_oom_score_1001_disables_gate():
    s = LmkdStrategy(LmkdConfig(lowmem_min_oom_score=1001))
    d = s.decide(MemorySample(now_ms=0, mem_available_kb=100, mem_total_kb=10000), PROCS)
    assert d.lowmem is False and d.level == NONE and d.reason == "no_pressure"
    assert d.kill_allowed is False and d.victim is None and d.min_adj == 800
    assert s.kill_count == 0


def test_lowmem_gate_protects_perceptible_processes_even_at_critical():
    procs = PERCEPTIBLE_ONLY
    # 内存极低（1%）+ PSI complete stall → level=CRITICAL，但 lowmem 分支按 701 门槛：无可杀缓存进程
    s = LmkdStrategy()
    d1 = s.decide(
        MemorySample(now_ms=0, mem_available_kb=100, mem_total_kb=10000, psi_full_avg10=70.0),
        procs,
    )
    assert d1.level == CRITICAL and d1.lowmem is True and d1.min_adj == 701
    assert d1.kill_allowed is True and d1.reason == "no_victim" and d1.victim is None
    assert s.kill_count == 0

    # 可用内存 10% 不算极低 → 走 CRITICAL 普通分支（critical_adj=0），可感知进程也可杀
    s2 = LmkdStrategy()
    d2 = s2.decide(
        MemorySample(now_ms=0, mem_available_kb=1000, mem_total_kb=10000, psi_full_avg10=70.0),
        procs,
    )
    assert d2.level == CRITICAL and d2.lowmem is False and d2.min_adj == 0
    assert d2.reason == "killed" and d2.victim["name"] == "com.perceptible"
    assert s2.kill_count == 1


def test_direct_reclaim_threshold_bypasses_reclaim_effective_gate():
    s = LmkdStrategy(LmkdConfig(direct_reclaim_threshold_ms=30))
    # 卡了 29.9ms < 30ms：只到 MEDIUM，不抖动且 swap 不紧张 → 仍交给内核回收
    d1 = s.decide(MemorySample(now_ms=0, psi_some_avg10=10.0, direct_reclaim_ms=29.9), PROCS)
    assert d1.level == MEDIUM and d1.direct_reclaim_stuck is False
    assert d1.reason == "reclaim_effective" and d1.kill_allowed is False
    assert d1.min_adj == 800 and s.kill_count == 0

    # 卡了 30.0ms ≥ 30ms：判卡死 → 跳过 reclaim_effective，按 medium_adj=800 杀
    d2 = s.decide(MemorySample(now_ms=10, psi_some_avg10=10.0, direct_reclaim_ms=30.0), PROCS)
    assert d2.level == MEDIUM and d2.direct_reclaim_stuck is True
    assert d2.min_adj == 800 and d2.reason == "killed"
    assert d2.victim["name"] == "com.cached.a" and s.kill_count == 1

    # 阈值 0（默认）= 禁用：卡再久也不触发
    s2 = LmkdStrategy()
    d3 = s2.decide(MemorySample(now_ms=0, psi_some_avg10=10.0, direct_reclaim_ms=1000.0), PROCS)
    assert d3.direct_reclaim_stuck is False and d3.reason == "reclaim_effective"
    assert s2.kill_count == 0


def test_direct_reclaim_stuck_does_not_change_none_level():
    s = LmkdStrategy(LmkdConfig(direct_reclaim_threshold_ms=30))
    d = s.decide(MemorySample(now_ms=0, direct_reclaim_ms=100.0), PROCS)
    assert d.level == NONE and d.direct_reclaim_stuck is True
    assert d.reason == "no_pressure" and d.kill_allowed is False and s.kill_count == 0


def test_pressure_after_kill_guard_applies_to_single_following_poll():
    s = LmkdStrategy(LmkdConfig(pressure_after_kill_min_score=850, kill_timeout_ms=100))

    # t=0：CRITICAL 第一次杀，尚未处于保护周期 → min_adj=critical_adj=0 → 杀 a(900)
    d1 = s.decide(MemorySample(now_ms=0, psi_full_avg10=70.0), PROCS)
    assert d1.reason == "killed" and d1.min_adj == 0 and d1.pressure_after_kill is False
    assert d1.victim["name"] == "com.cached.a"

    # t=50：kill 后紧邻一轮 → min_adj 抬到 850，但冷却中 → kill_timeout（该周期被这一轮消费掉）
    d2 = s.decide(MemorySample(now_ms=50, psi_full_avg10=70.0), PROCS)
    assert d2.pressure_after_kill is True and d2.min_adj == 850
    assert d2.reason == "kill_timeout" and d2.cooldown_remaining_ms == 50
    assert d2.kill_allowed is False and d2.victim is None

    # t=150：冷却结束，已不在保护周期 → min_adj 回到 0 → 杀 b(850)
    d3 = s.decide(MemorySample(now_ms=150, psi_full_avg10=70.0), WITHOUT_A)
    assert d3.pressure_after_kill is False and d3.min_adj == 0
    assert d3.reason == "killed" and d3.victim["name"] == "com.cached.b"
    assert s.kill_count == 2

    # t=300：上一轮刚杀过 → 保护周期，门槛 850；剩余只有 500/100 → no_victim（不杀可感知进程）
    d4 = s.decide(MemorySample(now_ms=300, psi_full_avg10=70.0), WITHOUT_A_B)
    assert d4.pressure_after_kill is True and d4.min_adj == 850
    assert d4.kill_allowed is True and d4.reason == "no_victim" and d4.victim is None
    assert s.kill_count == 2

    # t=400：本轮没杀 → 下一轮不再保护，min_adj=0 → 杀 c(500)
    d5 = s.decide(MemorySample(now_ms=400, psi_full_avg10=70.0), WITHOUT_A_B)
    assert d5.pressure_after_kill is False and d5.min_adj == 0
    assert d5.reason == "killed" and d5.victim["name"] == "com.perceptible"
    assert s.kill_count == 3


def test_pressure_after_kill_zero_disables_guard():
    s = LmkdStrategy()  # pressure_after_kill_min_score=0（默认）
    d1 = s.decide(MemorySample(now_ms=0, psi_full_avg10=70.0), PROCS)
    assert d1.reason == "killed" and d1.pressure_after_kill is False and d1.min_adj == 0
    d2 = s.decide(MemorySample(now_ms=500, psi_full_avg10=70.0), WITHOUT_A)
    assert d2.pressure_after_kill is False and d2.min_adj == 0
    assert d2.reason == "killed" and d2.victim["name"] == "com.cached.b"
    assert s.kill_count == 2


def test_swap_compression_ratio_changes_swap_low_gate():
    sample60 = MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=60)
    # 默认 ratio=1.0：可换出 60 < 1000×10% = 100 → swap_low → MEDIUM 放行杀
    s1 = LmkdStrategy()
    d1 = s1.decide(sample60, PROCS)
    assert d1.swap_free_pct == 6.0 and d1.swappable_kb == 60 and d1.swap_low is True
    assert d1.reason == "killed" and d1.victim["name"] == "com.cached.a"

    # ratio=2.0：可换出 60×2=120 ≥ 100 → 不判紧张 → reclaim_effective
    s2 = LmkdStrategy(LmkdConfig(swap_compression_ratio=2.0))
    d2 = s2.decide(sample60, PROCS)
    assert d2.swap_free_pct == 6.0 and d2.swappable_kb == 120 and d2.swap_low is False
    assert d2.reason == "reclaim_effective" and d2.kill_allowed is False and s2.kill_count == 0

    # ratio=0.5：可换出 30 < 100 → 更容易判紧张
    s3 = LmkdStrategy(LmkdConfig(swap_compression_ratio=0.5))
    d3 = s3.decide(sample60, PROCS)
    assert d3.swappable_kb == 30 and d3.swap_low is True and d3.reason == "killed"

    # ratio=0：按 README 语义忽略剩余余量、假设配置的 swap 全量可用 → 永不判紧张
    empty_swap = MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=0)
    s4 = LmkdStrategy(LmkdConfig(swap_compression_ratio=0.0))
    d4 = s4.decide(empty_swap, PROCS)
    assert d4.swap_free_pct == 0.0 and d4.swappable_kb == 1000 and d4.swap_low is False
    assert d4.reason == "reclaim_effective"

    # 对照：默认 ratio=1.0 时 swap 余量 0 → swap_low → 放行杀
    s5 = LmkdStrategy()
    d5 = s5.decide(empty_swap, PROCS)
    assert d5.swappable_kb == 0 and d5.swap_low is True and d5.reason == "killed"


def test_swap_compression_ratio_rounds_down_and_no_swap_device():
    # ratio=1.5、free=99 → 148.5 向下取整 148 ≥ 100 → 不紧张（原始百分比 9.9% 仍低于 10）
    s = LmkdStrategy(LmkdConfig(swap_compression_ratio=1.5))
    d = s.decide(
        MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=1000, swap_free_kb=99), PROCS
    )
    assert d.swap_free_pct == 9.9 and d.swappable_kb == 148 and d.swap_low is False
    assert d.reason == "reclaim_effective"

    # 无 swap 设备：swap_free_pct 记 100.0、swappable_kb 0、swap_low 恒 False（与压缩比无关）
    s2 = LmkdStrategy(LmkdConfig(swap_compression_ratio=2.0))
    d2 = s2.decide(MemorySample(now_ms=0, psi_some_avg10=10.0, swap_total_kb=0), PROCS)
    assert d2.swap_free_pct == 100.0 and d2.swappable_kb == 0 and d2.swap_low is False
    assert d2.reason == "reclaim_effective"


def test_sample_validation_new_fields():
    s = LmkdStrategy()
    with pytest.raises(ValueError, match="mem_total_kb"):
        s.decide(MemorySample(now_ms=0, mem_total_kb=-1), ())
    with pytest.raises(ValueError, match="mem_available_kb"):
        s.decide(MemorySample(now_ms=0, mem_available_kb=-1), ())
    with pytest.raises(ValueError, match="mem_available_kb"):
        s.decide(MemorySample(now_ms=0, mem_total_kb=100, mem_available_kb=101), ())
    with pytest.raises(ValueError, match="direct_reclaim_ms"):
        s.decide(MemorySample(now_ms=0, direct_reclaim_ms=-0.1), ())
    # 合法边界：mem_available == mem_total、direct_reclaim_ms == 0 不报错
    d = s.decide(MemorySample(now_ms=0, mem_total_kb=100, mem_available_kb=100), ())
    assert d.reason == "no_pressure"


def test_props_map_all_six_extra_attributes():
    text = (
        "[ro.lmk.low]: [900]\n"
        "[ro.lmk.use_minfree_levels]: [true]\n"
        "[ro.lmk.direct_reclaim_threshold_ms]: [50]\n"
        "[ro.lmk.pressure_after_kill_min_score]: [600]\n"
        "[ro.lmk.swap_compression_ratio]: [2]\n"
        "[ro.lmk.lowmem_min_oom_score]: [900]\n"
    )
    p = parse_lmkd_props(text)
    assert p.ok and p.diagnostics == ()
    assert p.unmapped == {} and p.unknown == {}
    assert p.overrides == {
        "low_adj": 900,
        "use_minfree_levels": True,
        "direct_reclaim_threshold_ms": 50,
        "pressure_after_kill_min_score": 600,
        "swap_compression_ratio": 2.0,
        "lowmem_min_oom_score": 900,
    }
    cfg = p.config
    assert cfg is not None
    assert cfg.low_adj == 900 and cfg.use_minfree_levels is True
    assert cfg.direct_reclaim_threshold_ms == 50 and cfg.pressure_after_kill_min_score == 600
    assert cfg.swap_compression_ratio == 2.0 and cfg.lowmem_min_oom_score == 900


def test_props_invalid_extra_attribute_values_are_dropped():
    text = (
        "[ro.lmk.low]: [700]\n"  # < medium_adj 800
        "[ro.lmk.direct_reclaim_threshold_ms]: [-5]\n"
        "[ro.lmk.pressure_after_kill_min_score]: [1002]\n"
        "[ro.lmk.swap_compression_ratio]: [-1]\n"
        "[ro.lmk.lowmem_min_oom_score]: [200]\n"  # < 201
    )
    p = parse_lmkd_props(text)
    assert not p.ok and p.config is not None
    assert p.overrides == {}
    assert p.config == LmkdConfig()
    assert [d.key for d in p.diagnostics] == [
        "ro.lmk.direct_reclaim_threshold_ms",
        "ro.lmk.low",
        "ro.lmk.lowmem_min_oom_score",
        "ro.lmk.pressure_after_kill_min_score",
        "ro.lmk.swap_compression_ratio",
    ]
    assert all(d.kind == "invalid_value" for d in p.diagnostics)
    assert all("未通过配置校验" in d.message for d in p.diagnostics)


def test_props_config_drives_minfree_strategy_walkthrough():
    text = (
        "[ro.lmk.medium]: [700]\n"
        "[ro.lmk.low]: [900]\n"
        "[ro.lmk.use_minfree_levels]: [true]\n"
        "[ro.lmk.swap_compression_ratio]: [2]\n"
        "[ro.lmk.swap_free_low_percentage]: [10]\n"
        "[ro.lmk.kill_timeout_ms]: [0]\n"
    )
    p = parse_lmkd_props(text)
    assert p.ok and p.config is not None
    s = LmkdStrategy(p.config)

    # 可用 800/10000 = 8% → LOW；swap 60×2=120 ≥ 100 → 不紧张 → 仍交给内核回收
    d1 = s.decide(
        MemorySample(
            now_ms=0,
            mem_available_kb=800,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=60,
        ),
        PROCS,
    )
    assert d1.level == LOW and d1.level_name == "low" and d1.min_adj == 900
    assert d1.swap_low is False and d1.swappable_kb == 120
    assert d1.reason == "reclaim_effective" and d1.kill_allowed is False

    # swap 余量降到 40（×2=80 < 100）→ swap_low 放行；kill_timeout_ms=0 → 按 low_adj=900 杀 a
    d2 = s.decide(
        MemorySample(
            now_ms=10,
            mem_available_kb=800,
            mem_total_kb=10000,
            swap_total_kb=1000,
            swap_free_kb=40,
        ),
        PROCS,
    )
    assert d2.level == LOW and d2.min_adj == 900 and d2.swap_low is True
    assert d2.swappable_kb == 80 and d2.reason == "killed"
    assert d2.victim["name"] == "com.cached.a" and s.kill_count == 1
