"""LmkdStrategy 的 workingset refault thrashing 口径（thrashing_source="refault"）与仿真联跑。

对应知识点：`knowledge/02-lmkd-psi.md` 4.6 节、`knowledge/12-end-to-end-reclaim-simulation.md` 7.7 节。
所有期望值均为按 `lmkd_policy.py` / `refault.py` / `reclaim_sim.py` 逐行手算。
"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_policy import LmkdConfig, LmkdStrategy, MemorySample
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.refault import RefaultConfig, WorkingsetThrashTracker
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import KSWAPD

PROCS = [{"pid": 1, "name": "com.example.a", "oom_score_adj": 900, "rss_kb": 100}]


def _sim_cfg(**overrides) -> SimConfig:
    """仿真用例统一配置：总内存 10000 kB、low=500、min=300、zram 上限 0。"""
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
# LmkdStrategy：构造、口径切换、门槛放行、窗口衰减、有效阈值
# ---------------------------------------------------------------------------


def test_strategy_thrashing_source_validation_and_defaults():
    s = LmkdStrategy()
    assert s.thrashing_source == "pgscan"
    assert s.refault_tracker is None

    with pytest.raises(ValueError, match="thrashing_source"):
        LmkdStrategy(thrashing_source="vmstat")
    # pgscan 口径下不允许传 refault / tracker
    with pytest.raises(ValueError, match="thrashing_source"):
        LmkdStrategy(refault=RefaultConfig())
    with pytest.raises(ValueError, match="thrashing_source"):
        LmkdStrategy(tracker=WorkingsetThrashTracker(RefaultConfig()))

    # refault 口径：默认 RefaultConfig()；也可显式传入 tracker
    r = LmkdStrategy(thrashing_source="refault")
    assert r.refault_tracker is not None
    assert r.refault_tracker.window_start_ms is None
    t = WorkingsetThrashTracker(RefaultConfig(window_ms=1_000))
    r2 = LmkdStrategy(thrashing_source="refault", tracker=t)
    assert r2.refault_tracker is t
    with pytest.raises(ValueError, match="tracker"):
        LmkdStrategy(thrashing_source="refault", refault=RefaultConfig(), tracker=t)
    with pytest.raises(ValueError, match="window_ms"):
        LmkdStrategy(thrashing_source="refault", refault=RefaultConfig(window_ms=0))
    with pytest.raises(ValueError, match="page_kb"):
        LmkdStrategy(thrashing_source="refault", refault=RefaultConfig(page_kb=0))


def test_refault_source_ignores_pgscan_and_reads_workingset_pages():
    # pgscan 口径：pgscan 增量 1000、pgsteal 增量 0 → 100000% → 抖动 → MEDIUM 放行杀进程
    pg = LmkdStrategy(LmkdConfig(kill_timeout_ms=0))
    d1 = pg.decide(MemorySample(now_ms=0, psi_some_avg10=10.0, pgscan=0, pgsteal=0), PROCS)
    d2 = pg.decide(MemorySample(now_ms=100, psi_some_avg10=10.0, pgscan=1_000, pgsteal=0), PROCS)
    assert d1.reason == "reclaim_effective"
    assert d2.thrashing_pct == 100000.0 and d2.thrashing is True
    assert d2.reason == "killed" and d2.victim["pid"] == 1
    assert d2.thrashing_source == "pgscan"
    assert pg.kill_count == 1

    # refault 口径：同样的 pgscan 暴涨被忽略；workingset refault 页数不涨 → 不抖动
    rf = LmkdStrategy(LmkdConfig(kill_timeout_ms=0), thrashing_source="refault")
    e1 = rf.decide(
        MemorySample(
            now_ms=0,
            psi_some_avg10=10.0,
            pgscan=0,
            pgsteal=0,
            workingset_refault_pages=0,
            file_cache_pages=999,
        ),
        PROCS,
    )
    e2 = rf.decide(
        MemorySample(
            now_ms=100,
            psi_some_avg10=10.0,
            pgscan=1_000,
            pgsteal=0,
            workingset_refault_pages=0,
            file_cache_pages=999,
        ),
        PROCS,
    )
    assert e1.reason == "reclaim_effective" and e2.reason == "reclaim_effective"
    assert e2.thrashing_pct == 0.0 and e2.thrashing is False
    assert e2.thrashing_source == "refault"
    assert rf.kill_count == 0


def test_refault_source_gates_medium_kill_above_limit_and_resets_window():
    s = LmkdStrategy(LmkdConfig(kill_timeout_ms=0), thrashing_source="refault")

    def sample(now_ms: int, pages: int) -> MemorySample:
        return MemorySample(
            now_ms=now_ms,
            psi_some_avg10=10.0,
            workingset_refault_pages=pages,
            file_cache_pages=999,
        )

    f1 = s.decide(sample(0, 0), PROCS)  # 建基线（base=999 页 → 分母 1000）
    f2 = s.decide(sample(100, 250), PROCS)  # 250 → 25.0
    f3 = s.decide(sample(200, 1_000), PROCS)  # 1000 → 100.0（不 > 100，不算抖动）
    assert [f1.thrashing_pct, f2.thrashing_pct, f3.thrashing_pct] == [0.0, 25.0, 100.0]
    assert (f1.reason, f2.reason, f3.reason) == (
        "reclaim_effective",
        "reclaim_effective",
        "reclaim_effective",
    )
    assert s.kill_count == 0

    f4 = s.decide(sample(300, 1_200), PROCS)  # 1200 → 120.0 > 100 → 抖动 → 放行 MEDIUM 杀进程
    assert f4.thrashing_pct == 120.0 and f4.thrashing is True
    assert f4.thrashing_limit == 100.0
    assert f4.reason == "killed" and f4.victim["pid"] == 1
    assert s.kill_count == 1
    # MEDIUM + 抖动命中：阈值回升到基线（100 + 10 不超过 100）
    assert s.thrashing_limit == 100.0

    tracker = s.refault_tracker
    assert tracker is not None
    assert tracker.window_start_ms == 300
    assert tracker.base_file_pages == 999
    assert tracker.init_refault_pages == 1_200
    assert tracker.prev_thrash_growth == 0
    assert tracker.thrashing == 0
    assert tracker.max_thrashing == 120
    assert tracker.windows == 0

    # kill 后从新基线算增量：(1250 − 1200) × 100 // 1000 = 5
    f5 = s.decide(sample(400, 1_250), PROCS)
    assert f5.thrashing_pct == 5.0 and f5.thrashing is False
    assert f5.reason == "reclaim_effective"
    assert tracker.window_start_ms == 300 and tracker.init_refault_pages == 1_200


def test_refault_source_window_crossing_decays_prev_growth():
    s = LmkdStrategy(
        LmkdConfig(kill_timeout_ms=0),
        thrashing_source="refault",
        refault=RefaultConfig(window_ms=100),
    )

    def sample(now_ms: int, pages: int) -> MemorySample:
        return MemorySample(
            now_ms=now_ms,
            psi_some_avg10=10.0,
            workingset_refault_pages=pages,
            file_cache_pages=999,
        )

    g1 = s.decide(sample(0, 0), PROCS)  # 基线
    g2 = s.decide(sample(50, 250), PROCS)  # since=50 ≤ 100：25.0
    g3 = s.decide(sample(150, 250), PROCS)  # since=150 > 100：growth 25 < 100 → 25 >> 1 = 12
    g4 = s.decide(sample(250, 450), PROCS)  # 窗内：20 + prev 12 = 32
    assert [g1.thrashing_pct, g2.thrashing_pct, g3.thrashing_pct, g4.thrashing_pct] == [
        0.0,
        25.0,
        12.0,
        32.0,
    ]
    assert (g1.thrashing, g2.thrashing, g3.thrashing, g4.thrashing) == (
        False,
        False,
        False,
        False,
    )
    tracker = s.refault_tracker
    assert tracker is not None
    assert tracker.windows == 1
    assert tracker.window_start_ms == 150
    assert tracker.base_file_pages == 999
    assert tracker.init_refault_pages == 250
    assert tracker.prev_thrash_growth == 12
    assert tracker.max_thrashing == 32


def test_refault_source_uses_effective_decayed_limit():
    s = LmkdStrategy(
        LmkdConfig(thrashing_limit=100.0, thrashing_limit_decay=10.0, kill_timeout_ms=0),
        thrashing_source="refault",
    )

    # 等级 NONE：每轮阈值减一个步长 10（100 → 90 → 80）
    h1 = s.decide(
        MemorySample(now_ms=0, workingset_refault_pages=0, file_cache_pages=999), PROCS
    )
    assert h1.thrashing_limit == 100.0 and h1.reason == "no_pressure"
    assert s.thrashing_limit == 90.0
    h2 = s.decide(
        MemorySample(now_ms=100, workingset_refault_pages=0, file_cache_pages=999), PROCS
    )
    assert h2.thrashing_limit == 90.0
    assert s.thrashing_limit == 80.0

    # MEDIUM：860 × 100 // 1000 = 86 > 有效阈值 80 → 抖动（若按基线 100 则不会放行）
    h3 = s.decide(
        MemorySample(
            now_ms=200,
            psi_some_avg10=10.0,
            workingset_refault_pages=860,
            file_cache_pages=999,
        ),
        PROCS,
    )
    assert h3.thrashing_limit == 80.0
    assert h3.thrashing_pct == 86.0 and h3.thrashing is True
    assert h3.reason == "killed" and h3.victim["pid"] == 1
    # 抖动命中：阈值回升一个步长到 90
    assert s.thrashing_limit == 90.0


def test_memory_sample_rejects_negative_refault_fields():
    s = LmkdStrategy()
    with pytest.raises(ValueError, match="workingset_refault_pages"):
        s.decide(MemorySample(now_ms=0, workingset_refault_pages=-1), ())
    with pytest.raises(ValueError, match="file_cache_pages"):
        s.decide(MemorySample(now_ms=0, file_cache_pages=-1), ())


# ---------------------------------------------------------------------------
# reclaim_sim：lmkd_thrashing_source 配置校验与端到端走查
# ---------------------------------------------------------------------------


def test_sim_lmkd_thrashing_source_config_validation():
    assert SimConfig().lmkd_thrashing_source == "pgscan"

    with pytest.raises(ValueError, match="lmkd_thrashing_source"):
        MemorySimulator(_sim_cfg(lmkd_thrashing_source="bad"), [], free_kb=1_000)
    with pytest.raises(ValueError, match="lmkd_thrashing_source"):
        MemorySimulator(
            _sim_cfg(lmkd_thrashing_source="refault", refault=RefaultConfig()), [], free_kb=1_000
        )
    with pytest.raises(ValueError, match="lmkd_thrashing_source"):
        MemorySimulator(
            _sim_cfg(lmkd_thrashing_source="refault", lmkd=LmkdConfig()), [], free_kb=1_000
        )

    # 默认 pgscan：策略不持有 refault tracker
    plain = MemorySimulator(
        _sim_cfg(lmkd=LmkdConfig(), refault=RefaultConfig()), [], free_kb=1_000
    )
    assert plain.strategy is not None and plain.strategy.thrashing_source == "pgscan"
    assert plain.strategy.refault_tracker is None

    # refault 口径：策略与诊断共享同一个 tracker
    rf = MemorySimulator(
        _sim_cfg(
            lmkd=LmkdConfig(),
            refault=RefaultConfig(),
            lmkd_thrashing_source="refault",
        ),
        [],
        free_kb=1_000,
    )
    assert rf.strategy is not None and rf.strategy.thrashing_source == "refault"
    assert rf.strategy.refault_tracker is rf.refault_tracker


def _run_refault_thrashing_scenario(source: str):
    """7 步回放：唯一变量是 lmkd_thrashing_source（pgscan / refault）。

    cached 进程（pid 200，adj 900，anon 0，file 1000），初始空闲 1000 kB，
    some_gain_kswapd=8.0 → 每步 some 涨 8（第 1 步即 80ms ≥ 70ms → MEDIUM），
    `refault_kb_per_step=400`：第 1 步回收 100、之后每步回读 200 再回收 200。
    """
    cfg = _sim_cfg(
        psi=PsiDynamicsConfig(some_gain_kswapd=8.0, some_gain_direct=0.0, full_gain_direct=0.0),
        lmkd=LmkdConfig(kill_timeout_ms=0),
        refault=RefaultConfig(page_kb=4, window_ms=60_000),
        refault_kb_per_step=400,
        lmkd_thrashing_source=source,
    )
    p = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    sim = MemorySimulator(cfg, [p], free_kb=1_000)
    steps = [(0, 600), (100, 100), (200, 0), (300, 0), (400, 0), (500, 0), (600, 0)]
    summary = sim.run(steps)
    return sim, p, summary


def test_sim_pgscan_source_ignores_refault_thrashing():
    sim, p, summary = _run_refault_thrashing_scenario("pgscan")
    # pgscan 与 pgsteal 每步同量增长 → 策略 thrashing_pct 恒 0 → MEDIUM 一直 reclaim_effective
    assert [r.action for r in sim.history] == [KSWAPD] * 7
    assert [r.lmkd_thrashing_pct for r in sim.history] == [0.0] * 7
    assert [r.lmkd_thrashing for r in sim.history] == [False] * 7
    # 诊断口径的 refault_thrashing 仍在涨（但与策略无关）
    assert [r.refault_thrashing for r in sim.history] == [0, 11, 33, 55, 77, 99, 121]
    assert summary["kills"] == 0 and summary["alive"] == 1 and p.killed is False
    assert summary["lmkd_kills"] == 0
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 7}
    assert summary["lmkd_thrashing_source"] == "pgscan"
    assert summary["lmkd_thrashing_steps"] == 0
    assert summary["lmkd_max_thrashing_pct"] == 0.0
    assert summary["refault_kb"] == 1_100
    assert summary["workingset_refault_pages"] == 275
    assert summary["refault_thrashing_pct"] == 121
    assert summary["refault_max_thrashing_pct"] == 121
    assert summary["refault_windows"] == 0
    assert summary["evicted_file_kb"] == 200
    assert summary["min_free_kb"] == 500
    assert summary["blocked_steps"] == 0


def test_sim_refault_source_blocks_reclaim_effective_and_kills():
    sim, p, summary = _run_refault_thrashing_scenario("refault")
    # 前 6 步：thrashing 0→11→33→55→77→99 ≤ 100 → reclaim_effective
    # 第 7 步：275 × 100 // 226 = 121 > 100 → 抖动 → 放行 MEDIUM 杀进程（freed = file 800 → free 1300）
    assert [r.action for r in sim.history] == [KSWAPD] * 7
    assert [r.refault_kb for r in sim.history] == [0, 100, 200, 200, 200, 200, 200]
    assert [r.refault_thrashing for r in sim.history] == [0, 11, 33, 55, 77, 99, 121]
    assert [r.lmkd_thrashing_pct for r in sim.history] == [0.0, 11.0, 33.0, 55.0, 77.0, 99.0, 121.0]
    assert [r.lmkd_thrashing for r in sim.history] == [False] * 6 + [True]
    assert [r.free_kb for r in sim.history] == [500, 500, 500, 500, 500, 500, 1_300]

    last = sim.history[-1]
    assert len(last.kills) == 1
    kill = last.kills[0]
    assert kill.name == "com.example.cached" and kill.pid == 200
    assert kill.freed_kb == 800 and kill.reason == "lmkd_medium"

    assert summary["kills"] == 1 and summary["alive"] == 0 and p.killed is True
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 6, "killed": 1}
    assert summary["lmkd_peak_level"] == "medium"
    assert summary["lmkd_thrashing_source"] == "refault"
    assert summary["lmkd_thrashing_steps"] == 1
    assert summary["lmkd_max_thrashing_pct"] == 121.0
    assert summary["lmkd_lowmem_steps"] == 0
    assert summary["lmkd_direct_reclaim_stuck_steps"] == 0
    assert summary["lmkd_min_available_kb"] == 1_300
    assert summary["reclaimed_file_kb"] == 1_300
    assert summary["refault_kb"] == 1_100
    assert summary["workingset_refault_pages"] == 275
    # kill 后策略内部 reset_after_kill：当前 thrashing 归零，峰值保留
    assert summary["refault_thrashing_pct"] == 0
    assert summary["refault_max_thrashing_pct"] == 121
    assert summary["refault_windows"] == 0
    assert summary["evicted_file_kb"] == 0
    assert summary["min_free_kb"] == 500
    assert summary["blocked_steps"] == 0

    tracker = sim.refault_tracker
    assert tracker is not None
    assert tracker.window_start_ms == 600
    # 策略在 decide 内用本轮 MemorySample 重设窗口：file_cache_pages=800KB/4=200 页（kill 前采样值）
    assert tracker.base_file_pages == 200
    assert tracker.init_refault_pages == 275
    assert tracker.prev_thrash_growth == 0
    assert tracker.max_thrashing == 121
