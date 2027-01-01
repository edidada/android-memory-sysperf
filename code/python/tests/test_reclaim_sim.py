import pytest

from sysperf.freezer_model import ACTIVE, CACHED, FROZEN
from sysperf.reclaim_sim import (
    KillEvent,
    MemorySimulator,
    SimConfig,
    SimProcess,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


def _cfg(**overrides) -> SimConfig:
    """测试用统一配置：总内存 10000 kB、low=2500、min=2000、zram 上限 1000 kB 压缩后。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_500,
        min_watermark_kb=2_000,
        zram_limit_kb=1_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    base.update(overrides)
    return SimConfig(**base)


# ---------------------------------------------------------------------------
# 水位判定：OK / kswapd，以及 low 边界
# ---------------------------------------------------------------------------


def test_alloc_above_low_watermark_is_ok_and_touches_nothing():
    p = SimProcess("com.example.cached", 100, 900, anon_kb=2_000, file_kb=1_000, state=CACHED)
    # free = 10000 - (2000 + 1000) = 7000
    sim = MemorySimulator(_cfg(), [p])
    assert sim.free_kb == 7_000

    r = sim.step(4_000, 0)
    assert sim.free_kb == 3_000
    assert r.action == OK
    assert r.reclaimed_file_kb == 0
    assert r.swapped_kb == 0
    assert r.zram_used_kb == 0
    assert r.free_kb == 3_000
    assert r.kills == ()
    assert r.blocked_reason is None
    assert p.anon_kb == 2_000 and p.file_kb == 1_000


def test_low_watermark_boundary_is_still_ok():
    p = SimProcess("com.example.cached", 100, 900, anon_kb=2_000, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(_cfg(), [p], free_kb=2_500)
    r = sim.step(0, 0)  # free 恰好 == low(2500) → 未跌破 low
    assert r.action == OK
    assert sim.free_kb == 2_500

    sim2 = MemorySimulator(_cfg(), [p], free_kb=2_499)
    r2 = sim2.step(0, 0)  # 2499 < low 且 >= min → kswapd
    assert r2.action == KSWAPD


def test_kswapd_reclaims_cached_file_pages_to_low_watermark():
    p = SimProcess("com.example.cached", 100, 900, anon_kb=2_000, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(_cfg(), [p])  # free = 7000
    r = sim.step(5_000, 0)  # free = 2000 -> 2000 >= min(2000) 且 < low(2500) -> kswapd
    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 500
    assert r.swapped_kb == 0
    assert sim.free_kb == 2_500
    assert p.file_kb == 500
    assert p.anon_kb == 2_000
    assert r.kills == ()


def test_active_process_file_pages_are_not_reclaimed_and_cached_anon_goes_to_zram():
    active = SimProcess("com.example.active", 101, 0, anon_kb=3_000, file_kb=2_000, state=ACTIVE)
    cached = SimProcess("com.example.cached", 102, 900, anon_kb=4_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(_cfg(), [active, cached], free_kb=3_000)

    r = sim.step(600, 0)  # free = 2400 -> kswapd，需要补到 low=2500（缺 100）
    assert r.action == KSWAPD
    # 文件页：cached 无文件页，active 的 2000 kB 文件页不回收
    assert r.reclaimed_file_kb == 0
    assert active.file_kb == 2_000
    # 换出 200 kB 原始匿名页 → 压缩后占 100 kB → 净释放 100 kB
    assert r.swapped_kb == 200
    assert cached.anon_kb == 3_800
    assert cached.swapped_kb == 200
    assert cached.zram_kb == 100
    assert r.zram_used_kb == 100
    assert sim.free_kb == 2_500
    assert r.kills == ()


def test_frozen_process_is_reclaimable():
    frozen = SimProcess("com.example.frozen", 5, 900, anon_kb=1_000, file_kb=500, state=FROZEN)
    sim = MemorySimulator(_cfg(), [frozen], free_kb=2_600)

    r = sim.step(400, 0)  # free = 2200 -> kswapd，缺 300
    assert r.action == KSWAPD
    assert r.reclaimed_file_kb == 300
    assert frozen.file_kb == 200
    assert r.swapped_kb == 0
    assert sim.free_kb == 2_500


# ---------------------------------------------------------------------------
# zram 上限 + LMKD 杀进程
# ---------------------------------------------------------------------------


def test_direct_reclaim_swaps_until_zram_full_then_kills_biggest_adj_victim():
    cfg = _cfg(zram_limit_kb=500)  # 压缩后上限 500 kB → 最多容纳 1000 kB 原始匿名页
    big = SimProcess("com.example.big", 200, 950, anon_kb=5_000, file_kb=0, state=CACHED)
    small = SimProcess("com.example.small", 100, 900, anon_kb=4_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [big, small], free_kb=1_500)

    r = sim.step(300, 0)  # free = 1200 < min(2000) -> direct_reclaim
    assert r.action == DIRECT_RECLAIM
    # 文件页为 0；zram 只能换入 1000 kB 原始页（成本 500 kB）→ free 1200 + 500 = 1700 < 2000
    assert r.reclaimed_file_kb == 0
    assert r.swapped_kb == 1_000
    # 换出发生在杀进程之前：big 被换出 1000 kB 后才被选中杀掉，被杀后 anon/zram 归零
    assert big.swapped_kb == 1_000
    assert small.anon_kb == 4_000 and small.zram_kb == 0
    # 仍低于 min → 杀 adj 最大的 big：释放 anon 4000 + zram 500 = 4500
    assert len(r.kills) == 1
    kill = r.kills[0]
    assert kill == KillEvent(
        ts_ms=0,
        pid=200,
        name="com.example.big",
        oom_score_adj=950,
        freed_kb=4_500,
        reason="direct_reclaim",
    )
    assert big.killed is True and big.anon_kb == 0 and big.zram_kb == 0
    assert sim.free_kb == 6_200
    assert sim.zram_used_kb == 0
    assert r.zram_used_kb == 0
    assert r.blocked_reason is None
    assert sim.kill_count == 1


def test_kill_timeout_blocks_second_kill_until_cooldown_passes():
    cfg = _cfg(zram_limit_kb=0)  # 没有 zram，文件页也为 0 → 只能靠杀进程
    p1 = SimProcess("com.example.one", 1, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    p2 = SimProcess("com.example.two", 2, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [p1, p2], free_kb=2_100)

    r1 = sim.step(1_500, 0)  # free = 600 -> 杀 p1 后 free = 1600 仍 < 2000，但冷却中
    assert len(r1.kills) == 1 and r1.kills[0].name == "com.example.one"
    assert r1.kills[0].freed_kb == 1_000
    assert r1.blocked_reason == "kill_timeout"
    assert sim.free_kb == 1_600
    assert sim.kill_count == 1

    r2 = sim.step(0, 500)  # 距上次 kill 仅 500 ms < kill_timeout_ms(1000)
    assert r2.action == DIRECT_RECLAIM
    assert r2.kills == ()
    assert r2.blocked_reason == "kill_timeout"
    assert sim.free_kb == 1_600

    r3 = sim.step(0, 1_000)  # 冷却结束（1000 - 0 >= 1000）→ 杀 p2
    assert len(r3.kills) == 1 and r3.kills[0].name == "com.example.two"
    assert r3.blocked_reason is None
    assert sim.free_kb == 2_600
    assert sim.kill_count == 2
    assert p1.killed and p2.killed


def test_no_victim_blocks_kill_when_only_active_processes_remain():
    cfg = _cfg(zram_limit_kb=0)
    active = SimProcess("com.example.active", 7, 0, anon_kb=5_000, file_kb=0, state=ACTIVE)
    sim = MemorySimulator(cfg, [active], free_kb=1_900)

    r = sim.step(500, 0)  # free = 1400 < min，active 不可回收也不可杀
    assert r.action == DIRECT_RECLAIM
    assert r.kills == ()
    assert r.blocked_reason == "no_victim"
    assert sim.free_kb == 1_400
    assert active.killed is False and active.anon_kb == 5_000


def test_same_adj_tie_break_follows_kill_heaviest_flag():
    def run_case(kill_heaviest: bool) -> str:
        cfg = _cfg(zram_limit_kb=0, kill_heaviest=kill_heaviest)
        pa = SimProcess("com.example.a", 10, 900, anon_kb=800, file_kb=0, state=CACHED)
        pb = SimProcess("com.example.b", 20, 900, anon_kb=1_200, file_kb=0, state=CACHED)
        sim = MemorySimulator(cfg, [pa, pb], free_kb=1_500)
        r = sim.step(0, 0)  # free = 1500 < 2000
        assert len(r.kills) == 1
        return r.kills[0].name

    # kill_heaviest=True：同 adj 先杀 rss 更大的 b
    assert run_case(True) == "com.example.b"
    # kill_heaviest=False：同 adj 取 pid 更小的 a（与 lmkd.select_victim 规则一致）
    assert run_case(False) == "com.example.a"


# ---------------------------------------------------------------------------
# run() 回放与 summary 聚合
# ---------------------------------------------------------------------------


def test_run_replays_allocation_sequence_and_summarises():
    cfg = _cfg(zram_limit_kb=500)
    p = SimProcess("com.example.cached", 100, 900, anon_kb=4_000, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(cfg, [p], free_kb=3_000)

    summary = sim.run([(0, 400), (1_000, 400), (2_000, 1_000)])
    # (0)  free 2600 -> OK
    # (1)  free 2200 -> kswapd，回收 300 文件页 -> 2500
    # (2)  free 1500 -> direct_reclaim：回收剩余 700 文件页 -> 2200；换出 600 kB 原始页(成本 300) -> 2500
    assert summary == {
        "steps": 3,
        "ok_steps": 1,
        "kswapd_steps": 1,
        "direct_reclaim_steps": 1,
        "reclaimed_file_kb": 1_000,
        "swapped_kb": 600,
        "zram_used_kb": 300,
        "zram_peak_kb": 300,
        "kills": 0,
        "killed_names": [],
        "min_free_kb": 2_500,
        "blocked_steps": 0,
        "alive": 1,
        "psi_kills": 0,
        "psi_triggered_steps": 0,
        "psi_some_avg10": 0.0,
        "psi_full_avg10": 0.0,
        "psi_peak_some_avg10": 0.0,
        "psi_peak_full_avg10": 0.0,
        "backpressure_steps": 0,
        "backpressure_file_kb": 0,
        "backpressure_swapped_kb": 0,
        "backpressure_compress_ms": 0.0,
        "swap_compress_ms": 0.0,
        "swap_cost_some": 0.0,
        "lmkd_mode": False,
        "lmkd_kills": 0,
        "lmkd_reason_counts": {},
        "lmkd_peak_level": "none",
        "lmkd_lowmem_steps": 0,
        "lmkd_direct_reclaim_stuck_steps": 0,
        "lmkd_min_available_kb": 0,
        "refault_kb": 0,
        "workingset_refault_pages": 0,
        "refault_thrashing_pct": 0,
        "refault_max_thrashing_pct": 0,
        "refault_windows": 0,
        "evicted_file_kb": 1_000,
        "lmkd_thrashing_source": "pgscan",
        "lmkd_thrashing_steps": 0,
        "lmkd_max_thrashing_pct": 0.0,
        "swap_in_kb": 0,
        "swap_in_pages": 0,
        "swap_in_ms": 0.0,
        "swap_in_cost_some": 0.0,
        "swap_in_steps": 0,
        "swap_in_heat_mode": False,
        "swap_in_heat_peak": 0.0,
        # 7.19：未设 zram_compress 时两个非线性耗时键恒 0.0
        "zram_compress_ms": 0.0,
        "zram_decompress_ms": 0.0,
        # 7.21：压缩 CPU 反馈到 some 的增量（未设 zram_compress / 系数 0 恒 0.0）
        "zram_compress_cost_some": 0.0,
    }
    assert len(sim.history) == 3
    assert sim.history[2].action == DIRECT_RECLAIM
    assert p.file_kb == 0
    assert p.anon_kb == 3_400
    assert p.swapped_kb == 600
    assert p.zram_kb == 300
    assert p.killed is False


def test_summary_before_any_step_and_after_kill():
    cfg = _cfg(zram_limit_kb=0)
    p = SimProcess("com.example.one", 1, 950, anon_kb=1_000, file_kb=0, state=CACHED)
    sim = MemorySimulator(cfg, [p], free_kb=1_200)
    empty = sim.summary()
    assert empty["steps"] == 0
    assert empty["alive"] == 1
    assert empty["min_free_kb"] == 1_200

    sim.step(0, 0)  # free 1200 < 2000 -> 杀 p
    summary = sim.summary()
    assert summary["steps"] == 1
    assert summary["direct_reclaim_steps"] == 1
    assert summary["kills"] == 1
    assert summary["killed_names"] == ["com.example.one"]
    assert summary["alive"] == 0
    assert summary["blocked_steps"] == 0
    assert sim.alive_processes() == []


def test_zram_used_never_exceeds_limit_invariants():
    cfg = _cfg(zram_limit_kb=400, compress_ratio=2.0)
    procs = [
        SimProcess(f"com.example.p{i}", 100 + i, 900 + i, anon_kb=1_500, file_kb=300, state=CACHED)
        for i in range(4)
    ]
    sim = MemorySimulator(cfg, procs, free_kb=2_200)
    for i in range(10):
        r = sim.step(700, i * 100)
        assert sim.zram_used_kb <= cfg.zram_limit_kb
        assert r.zram_used_kb <= cfg.zram_limit_kb
        assert sim.free_kb >= 0
        assert sim.zram_peak_kb <= cfg.zram_limit_kb


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


def test_invalid_config_and_arguments_raise():
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(compress_ratio=1.0), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(low_watermark_kb=1_000, min_watermark_kb=2_000), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(zram_limit_kb=-1), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(kill_timeout_ms=-1), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(reclaim_adj_threshold=-1), [], free_kb=0)
    with pytest.raises(ValueError):
        MemorySimulator(_cfg(mem_total_kb=0), [], free_kb=0)
    with pytest.raises(ValueError):
        # 进程驻留 150 > mem_total 100，且未显式给 free_kb
        MemorySimulator(
            _cfg(mem_total_kb=100),
            [SimProcess("com.example.a", 1, 900, anon_kb=50, file_kb=100, state=CACHED)],
        )

    sim = MemorySimulator(_cfg(), [], free_kb=3_000)
    with pytest.raises(ValueError):
        sim.step(-1, 0)
