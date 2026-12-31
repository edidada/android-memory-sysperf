import pytest

from sysperf.freezer_model import CACHED
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.refault import (
    RefaultConfig,
    WorkingsetThrashTracker,
    kb_to_pages,
    validate_refault_config,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD


def _cfg(**overrides) -> SimConfig:
    """测试用统一配置：总内存 10000 kB、low=500、min=300、zram 上限 0。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    base.update(overrides)
    return SimConfig(**base)


# ---------------------------------------------------------------------------
# RefaultConfig / kb_to_pages
# ---------------------------------------------------------------------------


def test_refault_config_defaults_validation_and_kb_to_pages():
    cfg = RefaultConfig()
    assert cfg.page_kb == 4
    assert cfg.window_ms == 60_000

    with pytest.raises(ValueError, match="page_kb"):
        validate_refault_config(RefaultConfig(page_kb=0))
    with pytest.raises(ValueError, match="window_ms"):
        validate_refault_config(RefaultConfig(window_ms=0))

    assert kb_to_pages(0) == 0
    assert kb_to_pages(1_000) == 250
    assert kb_to_pages(1_001, 4) == 251  # 向上取整
    assert kb_to_pages(10, 16) == 1
    with pytest.raises(ValueError, match="kb"):
        kb_to_pages(-1)
    with pytest.raises(ValueError, match="page_kb"):
        kb_to_pages(4, 0)


# ---------------------------------------------------------------------------
# WorkingsetThrashTracker：lmkd.cpp 窗口口径
# ---------------------------------------------------------------------------


def test_tracker_first_observation_sets_baseline_without_thrashing():
    tracker = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    assert tracker.observe(0, 10, 1_000) == 0
    assert tracker.window_start_ms == 0
    assert tracker.base_file_pages == 1_000
    assert tracker.init_refault_pages == 10
    assert tracker.thrashing == 0
    assert tracker.max_thrashing == 0
    assert tracker.windows == 0
    assert tracker.prev_thrash_growth == 0


def test_tracker_growth_formula_within_window():
    tracker = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    # 基线：file cache 999 页 → 分母 base + 1 = 1000
    assert tracker.observe(0, 0, 999) == 0
    assert tracker.observe(100, 250, 999) == 25  # 250*100 // 1000
    assert tracker.observe(200, 250, 999) == 25  # 无增量
    assert tracker.observe(300, 1_000, 999) == 100  # 1000*100 // 1000
    assert tracker.max_thrashing == 100
    assert tracker.windows == 0
    assert tracker.window_start_ms == 0


def test_tracker_window_crossing_decays_growth_below_limit():
    tracker = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    assert tracker.observe(0, 0, 999) == 0  # 分母 1000

    # since = 1500 > 1000 跨窗：growth = 500*100//1000 = 50 < limit 100 → >>= 1 → 25
    assert tracker.observe(1_500, 500, 1_999) == 25
    assert tracker.windows == 1
    assert tracker.window_start_ms == 1_500
    assert tracker.base_file_pages == 1_999
    assert tracker.init_refault_pages == 500
    assert tracker.prev_thrash_growth == 25

    # 新窗口内：分母 1999 + 1 = 2000，增量叠加上一窗口的 prev_thrash_growth
    assert tracker.observe(1_600, 700, 1_999) == 35  # 200*100//2000 = 10, +25
    assert tracker.observe(1_700, 1_300, 1_999) == 65  # 800*100//2000 = 40, +25
    assert tracker.thrashing == 65
    assert tracker.max_thrashing == 65
    assert tracker.windows == 1


def test_tracker_over_limit_growth_preserved_and_multi_window_decay():
    # 情形 1：跨 1 个窗口且 growth >= limit → 不衰减，prev_thrash_growth 保留给下一窗口
    t1 = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    assert t1.observe(0, 0, 999) == 0
    assert t1.observe(1_001, 500, 999, thrashing_limit=30.0) == 50
    assert t1.prev_thrash_growth == 50
    assert t1.windows == 1
    assert t1.observe(1_100, 600, 999, thrashing_limit=30.0) == 60  # 10 + 50
    assert t1.max_thrashing == 60

    # 情形 2：一次跨 2 个窗口 → windows_passed = 2，growth 右移 2 位
    t2 = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    assert t2.observe(0, 0, 999) == 0
    assert t2.observe(2_000, 1_000, 999) == 25  # 1000*100//1000 = 100 → 100 >> 2 = 25
    assert t2.windows == 1
    assert t2.prev_thrash_growth == 25


def test_tracker_counter_rewind_and_input_validation():
    tracker = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=1_000))
    assert tracker.observe(0, 100, 999) == 0
    # refault_pages 低于窗口基线（计数器回绕）→ 按无增量处理
    assert tracker.observe(100, 50, 999) == 0
    assert tracker.thrashing == 0 and tracker.max_thrashing == 0
    assert tracker.init_refault_pages == 100

    with pytest.raises(ValueError, match="now_ms"):
        tracker.observe(-1, 150, 999)
    with pytest.raises(ValueError, match="refault_pages"):
        tracker.observe(200, -1, 999)
    with pytest.raises(ValueError, match="file_cache_pages"):
        tracker.observe(200, 150, -1)
    with pytest.raises(ValueError, match="refault_pages"):
        tracker.reset_after_kill(200, -1, 999)


def test_tracker_reset_after_kill_clears_prev_growth():
    tracker = WorkingsetThrashTracker(RefaultConfig(page_kb=4, window_ms=60_000))
    assert tracker.observe(0, 0, 999) == 0
    assert tracker.observe(500, 300, 999) == 30  # 300*100//1000
    tracker.reset_after_kill(500, 300, 1_999)
    assert tracker.window_start_ms == 500
    assert tracker.base_file_pages == 1_999
    assert tracker.init_refault_pages == 300
    assert tracker.prev_thrash_growth == 0
    assert tracker.thrashing == 0
    assert tracker.max_thrashing == 30  # 峰值保留
    assert tracker.windows == 0
    # 新基线下：增量 200 → 200*100//2000 = 10，不再叠加旧增长率
    assert tracker.observe(600, 500, 1_999) == 10


# ---------------------------------------------------------------------------
# reclaim_sim 接入：evicted_kb → refault 回读 → direct reclaim / 窗口 / kill 重设
# ---------------------------------------------------------------------------


def test_sim_refault_defaults_and_config_validation():
    default_sim = MemorySimulator(SimConfig(), [], free_kb=1_000)
    assert default_sim.refault_tracker is None
    summary = default_sim.summary()
    for key in (
        "refault_kb",
        "workingset_refault_pages",
        "refault_thrashing_pct",
        "refault_max_thrashing_pct",
        "refault_windows",
        "evicted_file_kb",
    ):
        assert summary[key] == 0, key

    with pytest.raises(ValueError, match="refault_kb_per_step"):
        MemorySimulator(_cfg(refault_kb_per_step=-1), [], free_kb=1_000)
    with pytest.raises(ValueError, match="SimConfig.refault"):
        MemorySimulator(_cfg(refault_kb_per_step=100), [], free_kb=1_000)
    with pytest.raises(ValueError, match="window_ms"):
        MemorySimulator(
            _cfg(refault=RefaultConfig(window_ms=0), refault_kb_per_step=100), [], free_kb=1_000
        )
    with pytest.raises(ValueError, match="page_kb"):
        MemorySimulator(_cfg(refault=RefaultConfig(page_kb=0)), [], free_kb=1_000)

    sim = MemorySimulator(_cfg(refault=RefaultConfig()), [], free_kb=1_000)
    assert sim.refault_tracker is not None


def test_sim_refault_reads_evicted_pages_and_counts_pages():
    cfg = _cfg(
        refault=RefaultConfig(page_kb=4, window_ms=1_000),
        refault_kb_per_step=100,
    )
    p = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(cfg, [p], free_kb=1_000)

    # 第 1 步：free 1000-600=400 → kswapd；回收 100 文件页到 low=500；refault 在回收之前执行 → 0
    r1 = sim.step(600, 0)
    assert r1.action == KSWAPD
    assert r1.reclaimed_file_kb == 100
    assert r1.refault_kb == 0
    assert r1.workingset_refault_pages == 0
    assert r1.refault_thrashing == 0
    assert r1.free_kb == 500
    assert p.file_kb == 900 and p.evicted_kb == 100

    # 第 2 步：alloc 100 → free 400；refault 100（evicted 100→0，file 900→1000，free→300）
    # → 300 仍是 kswapd（min=300）→ 再回收 200 文件页 → free 500
    r2 = sim.step(100, 100)
    assert r2.action == KSWAPD
    assert r2.refault_kb == 100
    assert r2.workingset_refault_pages == 25  # 100 kB / 4 kB
    assert r2.refault_thrashing == 11  # 25*100 // (225+1)
    assert r2.reclaimed_file_kb == 200
    assert r2.free_kb == 500
    assert p.file_kb == 800 and p.evicted_kb == 200

    summary = sim.summary()
    assert summary["refault_kb"] == 100
    assert summary["workingset_refault_pages"] == 25
    assert summary["refault_thrashing_pct"] == 11
    assert summary["refault_max_thrashing_pct"] == 11
    assert summary["refault_windows"] == 0
    assert summary["evicted_file_kb"] == 200
    assert summary["reclaimed_file_kb"] == 300
    assert summary["kswapd_steps"] == 2 and summary["kills"] == 0


def test_sim_refault_turns_kswapd_into_direct_reclaim():
    steps = [(0, 600), (100, 200), (200, 0)]

    # 对照：不启用 refault
    p_plain = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    plain = MemorySimulator(_cfg(zram_limit_kb=0), [p_plain], free_kb=1_000)
    plain_summary = plain.run(steps)
    assert plain_summary["ok_steps"] == 1
    assert plain_summary["kswapd_steps"] == 2
    assert plain_summary["direct_reclaim_steps"] == 0
    assert plain_summary["reclaimed_file_kb"] == 300
    assert plain_summary["refault_kb"] == 0
    assert plain_summary["workingset_refault_pages"] == 0
    assert plain_summary["refault_thrashing_pct"] == 0
    assert plain_summary["refault_max_thrashing_pct"] == 0
    assert plain_summary["evicted_file_kb"] == 300  # 回收的文件页累积在 evicted_kb，但无人回读
    assert p_plain.evicted_kb == 300

    # 启用 refault：每步回读上限 400 kB
    p = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(
        _cfg(
            zram_limit_kb=0,
            refault=RefaultConfig(page_kb=4, window_ms=1_000),
            refault_kb_per_step=400,
        ),
        [p],
        free_kb=1_000,
    )
    summary = sim.run(steps)
    assert summary["ok_steps"] == 0
    assert summary["kswapd_steps"] == 1
    assert summary["direct_reclaim_steps"] == 2
    assert summary["reclaimed_file_kb"] == 700
    assert summary["refault_kb"] == 400
    assert summary["workingset_refault_pages"] == 100
    assert summary["refault_thrashing_pct"] == 44  # 100*100 // (225+1)
    assert summary["refault_max_thrashing_pct"] == 44
    assert summary["refault_windows"] == 0
    assert summary["evicted_file_kb"] == 300
    assert summary["kills"] == 0
    assert [r.action for r in sim.history] == [KSWAPD, DIRECT_RECLAIM, DIRECT_RECLAIM]
    assert [r.refault_kb for r in sim.history] == [0, 100, 300]
    assert [r.refault_thrashing for r in sim.history] == [0, 11, 44]
    assert [r.free_kb for r in sim.history] == [500, 500, 500]


def test_sim_refault_window_crossing_decays_accumulated_growth():
    p = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(
        _cfg(
            zram_limit_kb=0,
            refault=RefaultConfig(page_kb=4, window_ms=100),
            refault_kb_per_step=400,
        ),
        [p],
        free_kb=1_000,
    )
    sim.run([(0, 600), (100, 200), (200, 0)])
    # ts=0 建基线；ts=100 since=100 不跨窗 → 11；ts=200 since=200 > 100 跨窗：
    # growth = 100*100//226 = 44，windows_passed = 2 → 44 >> 2 = 11
    assert [r.refault_thrashing for r in sim.history] == [0, 11, 11]
    summary = sim.summary()
    assert summary["refault_windows"] == 1
    assert summary["refault_thrashing_pct"] == 11
    assert summary["refault_max_thrashing_pct"] == 11
    tracker = sim.refault_tracker
    assert tracker is not None
    assert tracker.window_start_ms == 200
    assert tracker.base_file_pages == 175  # 回收后 700 kB → 175 页
    assert tracker.init_refault_pages == 100
    assert tracker.prev_thrash_growth == 11


def test_sim_refault_kill_resets_window_baseline():
    cfg = _cfg(
        zram_limit_kb=0,
        refault=RefaultConfig(page_kb=4, window_ms=1_000),
        refault_kb_per_step=400,
    )
    victim = SimProcess("com.example.victim", 200, 950, anon_kb=2_000, file_kb=0, state=CACHED)
    bg = SimProcess("com.example.bg", 100, 900, anon_kb=0, file_kb=200, state=CACHED)
    sim = MemorySimulator(cfg, [victim, bg], free_kb=1_000)

    # 第 1 步：free 400 → kswapd 回收 bg 100 文件页（file 200→100，evicted 100）→ free 500；基线 file 100 kB = 25 页
    r1 = sim.step(600, 0)
    assert r1.action == KSWAPD and r1.kills == () and r1.free_kb == 500
    assert bg.file_kb == 100 and bg.evicted_kb == 100
    assert r1.refault_kb == 0 and r1.refault_thrashing == 0

    # 第 2 步：refault 100 → bg.file 100→200, evicted→0, free 400；kswapd 再回收 100 → free 500
    # thrashing = 25*100 // (25+1) = 96
    r2 = sim.step(0, 100)
    assert r2.refault_kb == 100
    assert r2.refault_thrashing == 96
    assert r2.free_kb == 500 and r2.kills == ()
    assert bg.file_kb == 100 and bg.evicted_kb == 100

    # 第 3 步：alloc 350 → free 150；refault 100 → free 50 → direct；回收 bg 剩余 200 文件页 → free 250 < min 300
    # → 杀 adj 最高的 victim（freed 2000 → free 2250）；thrashing = 50*100 // (25+1) = 192，随后 kill 重设窗口
    r3 = sim.step(350, 200)
    assert r3.action == DIRECT_RECLAIM
    assert r3.refault_kb == 100
    assert r3.workingset_refault_pages == 50
    assert r3.refault_thrashing == 192
    assert len(r3.kills) == 1
    kill = r3.kills[0]
    assert kill.name == "com.example.victim" and kill.pid == 200
    assert kill.oom_score_adj == 950 and kill.freed_kb == 2_000
    assert kill.reason == "direct_reclaim"
    assert r3.free_kb == 2_250
    assert r3.blocked_reason is None
    assert bg.evicted_kb == 200 and victim.evicted_kb == 0

    summary = sim.summary()
    assert summary["kills"] == 1
    assert summary["killed_names"] == ["com.example.victim"]
    assert summary["refault_kb"] == 200
    assert summary["workingset_refault_pages"] == 50
    assert summary["refault_thrashing_pct"] == 0  # kill 后窗口重设
    assert summary["refault_max_thrashing_pct"] == 192
    assert summary["refault_windows"] == 0
    assert summary["evicted_file_kb"] == 200
    tracker = sim.refault_tracker
    assert tracker is not None
    assert tracker.window_start_ms == 200
    assert tracker.base_file_pages == 0
    assert tracker.init_refault_pages == 50
    assert tracker.prev_thrash_growth == 0
