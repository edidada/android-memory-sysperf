"""zram swap-in 缺页建模（`SimConfig.swap_in` / `swapin.py`）测试（knowledge/12 7.13 节）。

覆盖：`SwapInConfig` 默认值 / 校验（page_kb、fault_kb_per_step、两系数、NaN、cost_some 需要 psi）、
`SwapInModel` 线性折算、走查 J（3 步：direct 换出 500 → 每步换入 200 又换出 200、some 15.0 → 23.0 + 0.5 →
31.5 + 0.5，`swap_in_ms` 每步 1.0）、一次性全量换入（free 500 → 250 掉回 direct、同一批页再换出 500）、
多进程顺序与预算截断（adj 降序、pid 升序）、换入解压代价把 some 推到 100 → CRITICAL → 旧路径 `psi_critical` 杀进程、
默认不设 `swap_in` / `fault_kb_per_step=0` 与旧行为逐字段一致。
"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swapin import SwapInConfig, SwapInModel, validate_swap_in_config
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


# ---------------------------------------------------------------------------
# 配置 / 折算器
# ---------------------------------------------------------------------------


def test_swap_in_config_defaults_and_validation():
    default = SwapInConfig()
    assert default.page_kb == 4
    assert default.fault_kb_per_step == 0
    assert default.decompress_ms_per_mb == 0.0
    assert default.cost_some_per_mb == 0.0
    validate_swap_in_config(default)
    SwapInModel()  # 默认配置合法

    with pytest.raises(ValueError, match="page_kb"):
        SwapInModel(SwapInConfig(page_kb=0))
    with pytest.raises(ValueError, match="page_kb"):
        validate_swap_in_config(SwapInConfig(page_kb=-4))
    with pytest.raises(ValueError, match="fault_kb_per_step"):
        SwapInModel(SwapInConfig(fault_kb_per_step=-1))
    with pytest.raises(ValueError, match="decompress_ms_per_mb"):
        SwapInModel(SwapInConfig(decompress_ms_per_mb=-0.1))
    with pytest.raises(ValueError, match="decompress_ms_per_mb"):
        SwapInModel(SwapInConfig(decompress_ms_per_mb=float("nan")))
    with pytest.raises(ValueError, match="cost_some_per_mb"):
        SwapInModel(SwapInConfig(cost_some_per_mb=-1.0))
    with pytest.raises(ValueError, match="cost_some_per_mb"):
        SwapInModel(SwapInConfig(cost_some_per_mb=float("nan")))

    # 走查配置：5.12 ms/MB 解压、2.56 some/MB
    model = SwapInModel(
        SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=2.56,
        )
    )
    assert model.decompress_ms(200) == 1.0  # 200 * 5.12 / 1024
    assert model.swap_in_some(200) == 0.5  # 200 * 2.56 / 1024
    assert model.decompress_ms(500) == 2.5 and model.swap_in_some(500) == 1.25
    assert model.decompress_ms(1024) == 5.12 and model.swap_in_some(1024) == 2.56
    assert model.decompress_ms(0) == 0.0 and model.decompress_ms(-10) == 0.0
    assert model.swap_in_some(0) == 0.0 and model.swap_in_some(-10) == 0.0
    # 系数 0：不计代价
    zero = SwapInModel(SwapInConfig(fault_kb_per_step=200))
    assert zero.decompress_ms(500) == 0.0 and zero.swap_in_some(500) == 0.0

    # SimConfig.swap_in 走 _validate_config：非法字段在构造 MemorySimulator 时报错
    with pytest.raises(ValueError, match="fault_kb_per_step"):
        MemorySimulator(
            _cfg(swap_in=SwapInConfig(fault_kb_per_step=-1)), [_j_process()], free_kb=600
        )
    # cost_some_per_mb > 0 需要同时启用 psi（some 增量经 PsiDynamics.add_some 叠加）
    with pytest.raises(ValueError, match="swap_in"):
        MemorySimulator(
            _cfg(
                psi=None,
                swap_in=SwapInConfig(fault_kb_per_step=200, cost_some_per_mb=2.56),
            ),
            [_j_process()],
            free_kb=600,
        )
    # 只有解压耗时、不计 some：不要求 psi
    MemorySimulator(
        _cfg(
            psi=None,
            swap_in=SwapInConfig(fault_kb_per_step=200, decompress_ms_per_mb=5.12),
        ),
        [_j_process()],
        free_kb=600,
    )


# ---------------------------------------------------------------------------
# 走查 J：换入 200 → 空闲打回 low 以下 → 同一步又换出 200
# ---------------------------------------------------------------------------


def _psi_cfg() -> PsiDynamicsConfig:
    """走查 E/F/J 共用的 PSI 系数：kswapd +8.0 / direct +15.0 / full_gain 0 / 衰减 0.5 / 折扣 0.4。"""
    return PsiDynamicsConfig(
        some_gain_kswapd=8.0,
        some_gain_direct=15.0,
        full_gain_direct=0.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        relief_factor=0.4,
    )


def _cfg(*, psi=_psi_cfg(), swap_in=None) -> SimConfig:
    """走查 J 配置：总内存 20000 kB、low=500、min=300、zram 上限 2000 kB（压缩后）、压缩比 2.0。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=psi,
        swap_total_kb=0,
        swap_in=swap_in,
    )


def _j_process() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
    )


J_SWAP_IN = SwapInConfig(
    page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56
)


def test_walkthrough_j_swap_in_thrash_and_some_feedback():
    """走查 J：direct 换出 500 → 第 2/3 步各换入 200，free 500→400 掉回 kswapd，同一步又换出 200。"""
    sim = MemorySimulator(_cfg(swap_in=J_SWAP_IN), [_j_process()], free_kb=600)

    # 第 1 步 ts=0 alloc 350：free 250 < min 300 → direct；换出 500（cost 250）→ free 500、zram 250
    r1 = sim.step(350, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.reclaimed_file_kb == 0 and r1.swapped_kb == 500
    assert r1.zram_used_kb == 250 and r1.free_kb == 500
    assert r1.swap_in_kb == 0 and r1.swap_in_pages == 0
    assert r1.swap_in_ms == 0.0 and r1.swap_in_cost_some == 0.0
    assert r1.psi_some_avg10 == 15.0 and r1.psi_level == "medium" and r1.kills == ()

    # 第 2 步 ts=1000 alloc 0：free 500 → 换入 200（释放压缩块 100）→ free 400 → kswapd → 换出 200 → free 500
    #   some = observe 23.0 + 换入代价 200*2.56/1024 = 0.5 → 23.5；解压 200*5.12/1024 = 1.0 ms
    r2 = sim.step(0, 1_000)
    assert r2.action == KSWAPD
    assert r2.reclaimed_file_kb == 0 and r2.swapped_kb == 200
    assert r2.zram_used_kb == 250 and r2.free_kb == 500
    assert r2.swap_in_kb == 200 and r2.swap_in_pages == 50
    assert r2.swap_in_ms == 1.0 and r2.swap_in_cost_some == 0.5
    assert r2.psi_some_avg10 == 23.5 and r2.psi_full_avg10 == 0.0
    assert r2.psi_level == "medium" and r2.kills == ()

    # 第 3 步 ts=2000：再换入 200 / 换出 200；some = 23.5 + 8.0 + 0.5 = 32.0
    r3 = sim.step(0, 2_000)
    assert r3.action == KSWAPD
    assert r3.swapped_kb == 200 and r3.zram_used_kb == 250 and r3.free_kb == 500
    assert r3.swap_in_kb == 200 and r3.swap_in_pages == 100
    assert r3.swap_in_ms == 1.0 and r3.swap_in_cost_some == 0.5
    assert r3.psi_some_avg10 == 32.0 and r3.psi_level == "medium" and r3.kills == ()

    summary = sim.summary()
    assert summary["steps"] == 3
    assert summary["ok_steps"] == 0 and summary["kswapd_steps"] == 2
    assert summary["direct_reclaim_steps"] == 1
    assert summary["reclaimed_file_kb"] == 0
    assert summary["swapped_kb"] == 900  # 500 + 200 + 200（同一批页被换了两次出去）
    assert summary["zram_used_kb"] == 250 and summary["zram_peak_kb"] == 250
    assert summary["kills"] == 0 and summary["min_free_kb"] == 500
    assert summary["swap_in_kb"] == 400
    assert summary["swap_in_pages"] == 100  # 400 kB / 4 kB
    assert summary["swap_in_ms"] == 2.0
    assert summary["swap_in_cost_some"] == 1.0
    assert summary["swap_in_steps"] == 2
    assert summary["psi_peak_some_avg10"] == 32.0 and summary["psi_some_avg10"] == 32.0
    assert summary["evicted_file_kb"] == 0 and summary["backpressure_steps"] == 0

    # 进程账本守恒：常驻 700 + 仍在 zram 的 500 = 原始匿名 1200
    p = sim.alive_processes()[0]
    assert p.anon_kb == 700 and p.swapped_kb == 500 and p.zram_kb == 250


def test_full_swap_in_bounces_to_direct_reclaim_and_swaps_out_again():
    """步长足够大时一次性全量换入：free 500 → 250 掉回 direct，同一批 500 kB 当步再被换出。"""
    swap_in = SwapInConfig(
        page_kb=4, fault_kb_per_step=10_000, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56
    )
    sim = MemorySimulator(_cfg(swap_in=swap_in), [_j_process()], free_kb=600)

    r1 = sim.step(350, 0)
    assert r1.action == DIRECT_RECLAIM and r1.swapped_kb == 500 and r1.zram_used_kb == 250

    # 第 2 步：全量换入 500（释放 zram 250）→ free = 500 − (500 − 250) = 250 → direct → 再换出 500
    r2 = sim.step(0, 1_000)
    assert r2.action == DIRECT_RECLAIM
    assert r2.swap_in_kb == 500 and r2.swap_in_pages == 125
    assert r2.swap_in_ms == 2.5 and r2.swap_in_cost_some == 1.25
    assert r2.swapped_kb == 500 and r2.zram_used_kb == 250 and r2.free_kb == 500
    # observe direct 15 + 15 = 30.0，再叠加换入代价 1.25 → 31.25（仍 MEDIUM：some < 40）
    assert r2.psi_some_avg10 == 31.25 and r2.psi_full_avg10 == 0.0
    assert r2.psi_level == "medium" and r2.kills == ()

    summary = sim.summary()
    assert summary["swap_in_kb"] == 500 and summary["swap_in_steps"] == 1
    assert summary["swap_in_pages"] == 125 and summary["swap_in_ms"] == 2.5
    assert summary["swap_in_cost_some"] == 1.25
    assert summary["swapped_kb"] == 1_000 and summary["zram_used_kb"] == 250
    assert summary["direct_reclaim_steps"] == 2 and summary["kswapd_steps"] == 0
    assert summary["psi_peak_some_avg10"] == 31.25 and summary["kills"] == 0


# ---------------------------------------------------------------------------
# 预算截断 / 进程顺序（adj 降序、pid 升序）
# ---------------------------------------------------------------------------


def test_swap_in_respects_budget_and_process_order():
    hi = SimProcess(
        "com.example.hi", 101, 950, anon_kb=800, file_kb=0, state=CACHED,
        swapped_kb=400, zram_kb=200,
    )
    lo = SimProcess(
        "com.example.lo", 100, 900, anon_kb=900, file_kb=0, state=CACHED,
        swapped_kb=200, zram_kb=100,
    )
    swap_in = SwapInConfig(
        page_kb=4, fault_kb_per_step=300, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
    )
    sim = MemorySimulator(_cfg(psi=None, swap_in=swap_in), [lo, hi], free_kb=2_000)
    assert sim.zram_used_kb == 300 and sim.zram_peak_kb == 300

    # 第 1 步：预算 300 全部给 adj 更高的 hi（先 300 < orig_backed 400 → 释放 c = int(300/2) = 150）
    r1 = sim.step(0, 0)
    assert r1.action == OK
    assert r1.swap_in_kb == 300 and r1.swap_in_pages == 75 and r1.swap_in_ms == 1.5
    assert r1.swap_in_cost_some == 0.0
    assert r1.zram_used_kb == 150 and r1.free_kb == 1_850  # 2000 − (300 − 150)
    assert hi.anon_kb == 1_100 and hi.swapped_kb == 100 and hi.zram_kb == 50
    assert lo.anon_kb == 900 and lo.swapped_kb == 200 and lo.zram_kb == 100  # 未被动到

    # 第 2 步：hi 剩余 orig_backed = min(100, ceil(50*2)) = 100 全部取完（c = zram_kb 50），
    #   余下 200 给 lo（orig_backed 200 全部取完，释放 100）
    r2 = sim.step(0, 1_000)
    assert r2.action == OK
    assert r2.swap_in_kb == 300 and r2.swap_in_pages == 150 and r2.swap_in_ms == 1.5
    assert r2.zram_used_kb == 0 and r2.free_kb == 1_700  # 1850 − (300 − 150)
    assert hi.anon_kb == 1_200 and hi.swapped_kb == 0 and hi.zram_kb == 0
    assert lo.anon_kb == 1_100 and lo.swapped_kb == 0 and lo.zram_kb == 0

    summary = sim.summary()
    assert summary["swap_in_kb"] == 600 and summary["swap_in_pages"] == 150
    assert summary["swap_in_ms"] == 3.0 and summary["swap_in_steps"] == 2
    assert summary["zram_used_kb"] == 0 and summary["zram_peak_kb"] == 300
    assert summary["kills"] == 0 and summary["swapped_kb"] == 0


# ---------------------------------------------------------------------------
# 换入代价成环：解压代价把 some 推满 → CRITICAL → psi_critical 杀进程
# ---------------------------------------------------------------------------


def test_swap_in_cost_some_pushes_psi_to_critical_and_kills():
    """换入解压代价 1024/MB × 300 kB = 300 被 some_max 封顶到 100 → CRITICAL → psi_critical 杀进程。"""
    psi = PsiDynamicsConfig(
        some_gain_kswapd=0.0,
        some_gain_direct=0.0,
        full_gain_direct=0.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        relief_factor=0.4,
    )
    proc = SimProcess(
        "com.example.cached", 100, 900, anon_kb=700, file_kb=0, state=CACHED,
        swapped_kb=600, zram_kb=300,
    )
    swap_in = SwapInConfig(
        page_kb=4, fault_kb_per_step=300, decompress_ms_per_mb=5.12, cost_some_per_mb=1024.0
    )
    sim = MemorySimulator(_cfg(psi=psi, swap_in=swap_in), [proc], free_kb=1_000)

    # alloc 0 → free 1000；换入 300（释放 150）→ free 850（≥ low 500 → OK）
    #   observe(OK) 在 some 0 上衰减 → 0.0；add_some(300.0) 封顶 → 100.0 → decide_kill_level CRITICAL
    r = sim.step(0, 0)
    assert r.action == OK
    assert r.swap_in_kb == 300 and r.swap_in_pages == 75
    assert r.swap_in_ms == 1.5 and r.swap_in_cost_some == 300.0
    assert r.psi_level == "critical" and r.psi_triggered is True
    assert len(r.kills) == 1 and r.kills[0].reason == "psi_critical"
    assert r.kills[0].oom_score_adj == 900 and r.kills[0].freed_kb == 1_150  # anon 1000 + zram 150
    assert r.free_kb == 2_000 and r.zram_used_kb == 0
    # kill 后 relieve：100 × 0.4 = 40.0；峰值保留 100.0
    assert r.psi_some_avg10 == 40.0 and r.psi_full_avg10 == 0.0
    assert sim.psi is not None and sim.psi.peak_some_avg10 == 100.0

    summary = sim.summary()
    assert summary["swap_in_kb"] == 300 and summary["swap_in_steps"] == 1
    assert summary["swap_in_ms"] == 1.5 and summary["swap_in_cost_some"] == 300.0
    assert summary["kills"] == 1 and summary["psi_kills"] == 1
    assert summary["psi_peak_some_avg10"] == 100.0 and summary["psi_some_avg10"] == 40.0
    assert summary["alive"] == 0 and summary["zram_used_kb"] == 0


# ---------------------------------------------------------------------------
# 向后兼容：不设 swap_in / fault_kb_per_step=0 与旧行为逐字段一致
# ---------------------------------------------------------------------------


def test_swap_in_disabled_by_default_matches_legacy():
    steps = [(0, 350), (1_000, 0), (2_000, 0)]
    legacy = MemorySimulator(_cfg(), [_j_process()], free_kb=600)
    legacy_steps = [legacy.step(alloc, ts) for ts, alloc in steps]
    legacy_summary = legacy.summary()

    zero_fault = MemorySimulator(_cfg(swap_in=SwapInConfig()), [_j_process()], free_kb=600)
    zero_steps = [zero_fault.step(alloc, ts) for ts, alloc in steps]
    zero_summary = zero_fault.summary()

    for old, new in zip(legacy_steps, zero_steps):
        assert old == new
        assert old.swap_in_kb == 0 and old.swap_in_pages == 0
        assert old.swap_in_ms == 0.0 and old.swap_in_cost_some == 0.0
    assert zero_summary == legacy_summary
    assert legacy_summary["swap_in_kb"] == 0 and legacy_summary["swap_in_pages"] == 0
    assert legacy_summary["swap_in_ms"] == 0.0 and legacy_summary["swap_in_cost_some"] == 0.0
    assert legacy_summary["swap_in_steps"] == 0
    # 旧口径：没有换入，第 1 步换出 500 后第 2/3 步 alloc 0 都是 OK（free 500 不跌破 low）
    assert [r.action for r in legacy_steps] == [DIRECT_RECLAIM, OK, OK]
    assert legacy_summary["swapped_kb"] == 500 and legacy_summary["ok_steps"] == 2
    assert legacy_summary["psi_peak_some_avg10"] == 15.0
