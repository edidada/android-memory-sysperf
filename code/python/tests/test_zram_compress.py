"""zram 非线性压缩 / 解压耗时 + 按代价选换出对象测试（knowledge/12 7.19 节）。

覆盖（全部手算，无外部依赖）：
- `ZramCompressModel` 纯折算：`effective_ratio`（R=3.0，c=1.0/0.75/0.5 → 3.0/2.0/1.5）、
  `compress_ms` / `decompress_ms` / `cost_per_freed_kb`（0.0075 / 0.0125 / 0.0225，非线性 1:1.667:3）、
  `kb <= 0` 与系数全 0 返回 0.0；
- 配置校验：`order` 非 `adj/cost`、四系数负数 / NaN、`compressibility` ∉ (0, 1]（0 / 负数 / >1 / NaN）；
- 走查 AB：单进程 c=0.5 换出（x=300、r=1.5、cost=200、compress 2.25）→ 换入 100（c=66、free 466、
  decompress 0.275）→ kswapd 再换出 102（compress 0.765）；汇总 `swapped_kb=402 / zram_used_kb=202 /
  zram_compress_ms=3.015 / zram_decompress_ms=0.275 / swap_in_kb=100 / swap_in_pages=25 / min_free_kb=500`
  （min_free_kb 取步末空闲的最小值，换入瞬时压低的 466 只在步中可见）；对照 c=1.0：`swapped_kb=251 /
  zram_used_kb=50 / zram_compress_ms=1.255 / zram_decompress_ms=0.5`；
- 走查 AC：`order="adj"` 先换 costly（c=0.5，x=300、compress 2.25）vs `order="cost"` 先换 cheap（c=1.0，
  x=150、compress 0.75）；变体：第一个候选 anon 不够时 costly 100 → cheap 99，`compress 1.245 / swapped 199`；
- 容量边界：zram 上限 100 时 `orig_capacity = int(100 × 1.5) = 150`、`compress 1.125`、`free=450`（未补满）；
- 排序回退：所有进程 compressibility 相同 / 系数全 0 → `order="cost"` 与 `"adj"` 逐字段一致；
- 热度模式换入（`swap_in_heat`）的 `zram_decompress_ms`：步 2 换入 120（c 80）→ 解压 0.33；
- 回归：`zram_compress` + c=1.0 + `order="adj"` 与不设 `zram_compress` 的旧 sim 账本逐字段一致；
  c != 1.0 但未设 `zram_compress` 报错；`MemorySimulator` 非法系数 / order 报错。
"""
import math

import pytest

from sysperf.freezer_model import CACHED
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swapin import SwapInConfig
from sysperf.swapin_heat import SwapInHeatConfig
from sysperf.zram_compress import (
    ORDER_ADJ,
    ORDER_COST,
    ORDERS,
    ZramCompressConfig,
    ZramCompressModel,
    validate_compressibility,
    validate_zram_compress_config,
)

# 典型系数（教学取值）：可压缩页 5.12 ms/MB、不可压缩页 10.24 ms/MB、解压 5.12 ms/MB、拷贝 0.512 ms/MB
BASE = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)


def _model(order: str = ORDER_ADJ, **overrides) -> ZramCompressModel:
    kwargs = dict(BASE)
    kwargs.update(overrides)
    return ZramCompressModel(ZramCompressConfig(order=order, **kwargs))


def _ab_cfg(zram, fault_kb_per_step: int = 100) -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=fault_kb_per_step,
            decompress_ms_per_mb=0.0,
            cost_some_per_mb=0.0,
        ),
        zram_compress=zram,
    )


def _ab_process(compressibility: float, anon_kb: int = 900) -> SimProcess:
    return SimProcess(
        "com.example.mid",
        100,
        900,
        anon_kb=anon_kb,
        file_kb=0,
        state=CACHED,
        compressibility=compressibility,
    )


# ---------------------------------------------------------------------------
# 1. 纯折算：有效压缩比 / 耗时 / 每净释放 kB 代价
# ---------------------------------------------------------------------------


def test_orders_constants():
    assert ORDER_ADJ == "adj" and ORDER_COST == "cost"
    assert ORDERS == ("adj", "cost")


def test_effective_ratio_exact_binary_values():
    model = _model()
    assert model.effective_ratio(3.0, 1.0) == 3.0
    assert model.effective_ratio(3.0, 0.75) == 2.0
    assert model.effective_ratio(3.0, 0.5) == 1.5
    # c -> 0 时趋于 1（不省内存）；c 越小有效压缩比越低（单调）
    assert model.effective_ratio(3.0, 1e-9) < 1.001
    assert model.effective_ratio(3.0, 1.0) > model.effective_ratio(3.0, 0.75) > model.effective_ratio(3.0, 0.5)


def test_compress_ms_hand_computed():
    model = _model()
    # (c·300·5.12 + (1−c)·300·10.24) / 1024
    assert model.compress_ms(300, 1.0) == 1.5
    assert model.compress_ms(300, 0.75) == 1.875
    assert model.compress_ms(300, 0.5) == 2.25
    # kb <= 0 或系数全 0 → 0.0
    assert model.compress_ms(0, 0.5) == 0.0
    assert model.compress_ms(-10, 0.5) == 0.0
    zero = ZramCompressModel(ZramCompressConfig())
    assert zero.compress_ms(300, 0.5) == 0.0


def test_decompress_ms_hand_computed():
    model = _model()
    # (c·200·5.12 + (1−c)·200·0.512) / 1024
    assert model.decompress_ms(200, 1.0) == 1.0
    assert model.decompress_ms(200, 0.75) == 0.775
    assert model.decompress_ms(200, 0.5) == 0.55
    assert model.decompress_ms(0, 0.5) == 0.0
    assert model.decompress_ms(-1, 0.5) == 0.0
    zero = ZramCompressModel(ZramCompressConfig(decompress_ms_per_mb=0.0, copy_ms_per_mb=0.0))
    assert zero.decompress_ms(200, 0.5) == 0.0


def test_cost_per_freed_kb_is_nonlinear():
    model = _model()
    # (c·b + (1−c)·h) / (1024·c·(1 − 1/R))，R=3.0
    assert model.cost_per_freed_kb(3.0, 1.0) == 0.0075
    assert model.cost_per_freed_kb(3.0, 0.75) == 0.0125
    assert model.cost_per_freed_kb(3.0, 0.5) == 0.0225
    # 非线性：c 减半 → 代价 ×3（(b + h)/b = 3），不是 ×2
    assert model.cost_per_freed_kb(3.0, 0.5) == pytest.approx(3.0 * model.cost_per_freed_kb(3.0, 1.0))
    # 单调递增：c 越小每净释放 kB 越贵
    assert (
        model.cost_per_freed_kb(3.0, 0.25)
        > model.cost_per_freed_kb(3.0, 0.5)
        > model.cost_per_freed_kb(3.0, 0.75)
        > model.cost_per_freed_kb(3.0, 1.0)
        > 0.0
    )
    # c = 0.25：(5.12 + 3×10.24) / (1024 × 2/3) = 35.84 / 682.6667 = 0.0525（相对 c=1 是 7 倍）
    assert model.cost_per_freed_kb(3.0, 0.25) == 0.0525
    zero = ZramCompressModel(ZramCompressConfig())
    assert zero.cost_per_freed_kb(3.0, 0.5) == 0.0


# ---------------------------------------------------------------------------
# 2. 校验
# ---------------------------------------------------------------------------


def test_validate_config_errors():
    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        validate_zram_compress_config(ZramCompressConfig(order="bogus"))
    for name in (
        "compress_ms_per_mb",
        "incompressible_ms_per_mb",
        "decompress_ms_per_mb",
        "copy_ms_per_mb",
    ):
        with pytest.raises(ValueError, match=f"{name} 不能为负"):
            validate_zram_compress_config(ZramCompressConfig(**{name: -0.1}))
        with pytest.raises(ValueError, match=f"{name} 不能为负"):
            validate_zram_compress_config(ZramCompressConfig(**{name: math.nan}))
    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        ZramCompressModel(ZramCompressConfig(order="lru"))


def test_validate_compressibility_errors():
    for good in (0.5, 1.0, 0.0001):
        validate_compressibility(good)
    for bad in (0.0, -0.1, 1.5, math.nan):
        with pytest.raises(ValueError, match="compressibility 必须在 \\(0, 1\\] 内"):
            validate_compressibility(bad)


def test_simulator_rejects_bad_config_and_compressibility():
    # 非法系数 / order 在 MemorySimulator 构造时报错（_validate_config）
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
        MemorySimulator(
            SimConfig(
                mem_total_kb=20_000,
                low_watermark_kb=500,
                min_watermark_kb=300,
                zram_compress=ZramCompressConfig(compress_ms_per_mb=-1.0),
            ),
            [],
            free_kb=400,
        )
    with pytest.raises(ValueError, match="order 必须是 'adj' 或 'cost' 之一"):
        MemorySimulator(
            SimConfig(
                mem_total_kb=20_000,
                low_watermark_kb=500,
                min_watermark_kb=300,
                zram_compress=ZramCompressConfig(order="bogus"),
            ),
            [],
            free_kb=400,
        )
    # 未设 zram_compress 但进程 c != 1.0 → 报「需要同时设置」
    with pytest.raises(
        ValueError,
        match="compressibility != 1.0 需要同时设置 SimConfig.zram_compress（ZramCompressConfig）",
    ):
        MemorySimulator(
            SimConfig(
                mem_total_kb=20_000,
                low_watermark_kb=500,
                min_watermark_kb=300,
                compress_ratio=3.0,
            ),
            [_ab_process(0.5)],
            free_kb=400,
        )
    for bad in (0.0, 1.5, math.nan):
        with pytest.raises(ValueError, match="compressibility 必须在 \\(0, 1\\] 内"):
            MemorySimulator(
                _ab_cfg(ZramCompressConfig(**BASE)),
                [_ab_process(bad)],
                free_kb=400,
            )
    # 设了 zram_compress 但 c 非法，同样报错；c = 1.0 且未设 zram_compress 合法
    MemorySimulator(
        SimConfig(
            mem_total_kb=20_000,
            low_watermark_kb=500,
            min_watermark_kb=300,
            compress_ratio=3.0,
        ),
        [_ab_process(1.0)],
        free_kb=400,
    )


# ---------------------------------------------------------------------------
# 3. 走查 AB：单进程 c=0.5 换出 → 换入 → 再换出
# ---------------------------------------------------------------------------


def test_walkthrough_ab_incompressible_half():
    sim = MemorySimulator(_ab_cfg(ZramCompressConfig(**BASE)), [_ab_process(0.5)], free_kb=400)
    r1 = sim.step(0, 0)
    # 步 1：r=1.5、x_need=ceil(100×1.5/0.5)=300、cost=int(300/1.5)=200、free=500、compress=300×0.0075=2.25
    assert r1.action == "kswapd"
    assert r1.swapped_kb == 300
    assert r1.zram_used_kb == 200
    assert r1.free_kb == 500
    assert r1.zram_compress_ms == 2.25
    assert r1.zram_decompress_ms == 0.0
    assert r1.swap_in_kb == 0

    r2 = sim.step(0, 1_000)
    # 步 2：先换入 100（orig_backed=min(300, ceil(200×1.5)=300)=300、x<orig → c=int(100/1.5)=66）
    # → free 466、decompress=100×0.00275=0.275；再 kswapd：need=34 → x_need=ceil(34×1.5/0.5)=102
    # → cost=int(102/1.5)=68 → free=500、compress=102×0.0075=0.765
    assert r2.action == "kswapd"
    assert r2.swap_in_kb == 100
    assert r2.swap_in_pages == 25
    assert r2.zram_decompress_ms == 0.275
    assert r2.swap_in_ms == 0.0
    assert r2.swapped_kb == 102
    assert r2.zram_used_kb == 202
    assert r2.free_kb == 500
    assert r2.zram_compress_ms == 0.765

    summary = sim.summary()
    assert summary["swapped_kb"] == 402
    assert summary["zram_used_kb"] == 202
    assert summary["zram_peak_kb"] == 202
    # min_free_kb 取各步**步末** free 的最小值：两步都是 500（换入瞬时压低的 466 在步中，步末已被 kswapd 补回）
    assert summary["min_free_kb"] == 500
    assert summary["kswapd_steps"] == 2
    assert summary["ok_steps"] == 0
    assert summary["kills"] == 0
    assert summary["swap_in_kb"] == 100
    assert summary["swap_in_pages"] == 25
    assert summary["swap_in_ms"] == 0.0
    assert summary["swap_in_steps"] == 1
    assert summary["zram_compress_ms"] == 3.015
    assert summary["zram_decompress_ms"] == 0.275

    # 进程终态：anon 598 / swapped 302 / zram 202
    p = sim.processes[0]
    assert (p.anon_kb, p.swapped_kb, p.zram_kb) == (598, 302, 202)


def test_walkthrough_ab_fully_compressible_baseline():
    sim = MemorySimulator(_ab_cfg(ZramCompressConfig(**BASE)), [_ab_process(1.0)], free_kb=400)
    r1 = sim.step(0, 0)
    assert (r1.swapped_kb, r1.zram_used_kb, r1.free_kb, r1.zram_compress_ms) == (150, 50, 500, 0.75)
    r2 = sim.step(0, 1_000)
    # 换入 100：c=int(100/3)=33 → free 433、decompress=100×0.005=0.5
    assert r2.swap_in_kb == 100
    assert r2.swap_in_pages == 25
    assert r2.zram_decompress_ms == 0.5
    # 再换出：need=67 → x_need=ceil(67×3/2)=ceil(100.5)=101 → cost=int(101/3)=33 → free=433+101-33=501
    assert r2.swapped_kb == 101
    assert r2.zram_used_kb == 50
    assert r2.free_kb == 501
    assert r2.zram_compress_ms == 0.505

    summary = sim.summary()
    assert summary["swapped_kb"] == 251
    assert summary["zram_used_kb"] == 50
    assert summary["zram_peak_kb"] == 50
    assert summary["min_free_kb"] == 500
    assert summary["zram_compress_ms"] == 1.255
    assert summary["zram_decompress_ms"] == 0.5
    assert summary["swap_in_kb"] == 100
    assert summary["swap_in_pages"] == 25
    assert summary["kills"] == 0


def test_c_half_costs_three_times_per_freed_kb():
    """c 减半：每净释放 kB 的压缩代价 0.0075 → 0.0225 ms/kB（3×），走查 AB 两步总压缩耗时 1.255 → 3.015。"""
    model = _model()
    assert model.cost_per_freed_kb(3.0, 0.5) / model.cost_per_freed_kb(3.0, 1.0) == pytest.approx(3.0)
    sim_mid = MemorySimulator(_ab_cfg(ZramCompressConfig(**BASE)), [_ab_process(0.5)], free_kb=400)
    sim_mid.run([(0, 0), (1_000, 0)])
    sim_full = MemorySimulator(_ab_cfg(ZramCompressConfig(**BASE)), [_ab_process(1.0)], free_kb=400)
    sim_full.run([(0, 0), (1_000, 0)])
    assert sim_mid.summary()["zram_compress_ms"] == 3.015
    assert sim_full.summary()["zram_compress_ms"] == 1.255


# ---------------------------------------------------------------------------
# 4. 走查 AC：按代价（order="cost"）选换出对象
# ---------------------------------------------------------------------------


def _ac_processes(costly_anon: int = 600) -> list[SimProcess]:
    return [
        SimProcess(
            "com.example.costly",
            100,
            950,
            anon_kb=costly_anon,
            file_kb=0,
            state=CACHED,
            compressibility=0.5,
        ),
        SimProcess(
            "com.example.cheap",
            101,
            900,
            anon_kb=600,
            file_kb=0,
            state=CACHED,
            compressibility=1.0,
        ),
    ]


def _ac_cfg(order: str) -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        zram_compress=ZramCompressConfig(order=order, **BASE),
    )


def test_walkthrough_ac_adj_vs_cost():
    # order="adj"：先换 adj 950 的 costly（c=0.5）：x=300、cost=200、free=500、compress 2.25
    sim_adj = MemorySimulator(_ac_cfg(ORDER_ADJ), _ac_processes(), free_kb=400)
    r_adj = sim_adj.step(0, 0)
    assert r_adj.action == "kswapd"
    assert r_adj.swapped_kb == 300
    assert r_adj.zram_used_kb == 200
    assert r_adj.free_kb == 500
    assert r_adj.zram_compress_ms == 2.25
    assert r_adj.kills == ()
    s_adj = sim_adj.summary()
    assert s_adj["swapped_kb"] == 300
    assert s_adj["zram_peak_kb"] == 200
    assert s_adj["zram_used_kb"] == 200
    assert s_adj["min_free_kb"] == 500
    assert s_adj["kills"] == 0
    costly, cheap = sim_adj.processes
    assert costly.anon_kb == 300 and costly.swapped_kb == 300
    assert cheap.anon_kb == 600 and cheap.swapped_kb == 0

    # order="cost"：cheap 每净释放 kB 代价 0.0075 < costly 0.0225，先换 cheap：x=150、cost=50、compress 0.75
    sim_cost = MemorySimulator(_ac_cfg(ORDER_COST), _ac_processes(), free_kb=400)
    r_cost = sim_cost.step(0, 0)
    assert r_cost.action == "kswapd"
    assert r_cost.swapped_kb == 150
    assert r_cost.zram_used_kb == 50
    assert r_cost.free_kb == 500
    assert r_cost.zram_compress_ms == 0.75
    assert r_cost.kills == ()
    s_cost = sim_cost.summary()
    assert s_cost["swapped_kb"] == 150
    assert s_cost["zram_peak_kb"] == 50
    assert s_cost["zram_used_kb"] == 50
    assert s_cost["min_free_kb"] == 500
    assert s_cost["kills"] == 0
    costly, cheap = sim_cost.processes
    assert costly.anon_kb == 600 and costly.swapped_kb == 0
    assert cheap.anon_kb == 450 and cheap.swapped_kb == 150

    # 同场景：order="cost" 比 "adj" 少换出 150 kB、少占 150 kB zram、压缩耗时 0.75 vs 2.25
    assert s_adj["swapped_kb"] - s_cost["swapped_kb"] == 150
    assert s_adj["zram_used_kb"] - s_cost["zram_used_kb"] == 150
    assert s_adj["zram_compress_ms"] == 3.0 * s_cost["zram_compress_ms"]


def test_walkthrough_ac_variant_first_candidate_insufficient():
    # 变体：costly 的 anon 只有 100（不够补 need=100）
    # adj：costly x=min(100,300,3000)=100 → cost=int(100/1.5)=66 → free=434、compress 0.75；
    #      再由 cheap 补 need=66 → x_need=ceil(66×3/2)=99 → cost=33 → free=500、compress += 0.495 → 1.245
    sim_adj = MemorySimulator(_ac_cfg(ORDER_ADJ), _ac_processes(costly_anon=100), free_kb=400)
    r_adj = sim_adj.step(0, 0)
    assert r_adj.free_kb == 500
    assert r_adj.swapped_kb == 199
    assert r_adj.zram_used_kb == 99
    assert r_adj.zram_compress_ms == 1.245
    s_adj = sim_adj.summary()
    assert s_adj["swapped_kb"] == 199
    assert s_adj["zram_used_kb"] == 99
    assert s_adj["zram_peak_kb"] == 99
    assert s_adj["zram_compress_ms"] == 1.245
    costly, cheap = sim_adj.processes
    assert costly.anon_kb == 0 and costly.swapped_kb == 100 and costly.zram_kb == 66
    assert cheap.anon_kb == 501 and cheap.swapped_kb == 99 and cheap.zram_kb == 33

    # cost：cheap 先 x=150 → cost=50 → free=500，compress 0.75；costly 完全不动
    sim_cost = MemorySimulator(_ac_cfg(ORDER_COST), _ac_processes(costly_anon=100), free_kb=400)
    r_cost = sim_cost.step(0, 0)
    assert r_cost.free_kb == 500
    assert r_cost.swapped_kb == 150
    assert r_cost.zram_used_kb == 50
    assert r_cost.zram_compress_ms == 0.75
    costly, cheap = sim_cost.processes
    assert costly.anon_kb == 100 and costly.swapped_kb == 0
    assert cheap.anon_kb == 450 and cheap.swapped_kb == 150


def test_capacity_boundary_zram_limit_caps_swap_out():
    cfg = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=100,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        zram_compress=ZramCompressConfig(**BASE),
    )
    sim = MemorySimulator(cfg, [_ab_process(0.5)], free_kb=400)
    r = sim.step(0, 0)
    # orig_capacity = int(100 × 1.5) = 150 → x=min(900, 300, 150)=150 → cost=int(150/1.5)=100
    # free = 400 + 150 − 100 = 450（zram 打满，未补到 500）、compress = 150 × 0.0075 = 1.125
    assert r.action == "kswapd"
    assert r.swapped_kb == 150
    assert r.zram_used_kb == 100
    assert r.free_kb == 450
    assert r.zram_compress_ms == 1.125
    s = sim.summary()
    assert s["zram_peak_kb"] == 100
    assert s["min_free_kb"] == 450
    assert s["zram_compress_ms"] == 1.125
    assert s["kills"] == 0


def test_cost_order_falls_back_to_adj_on_tie_and_zero_coefficients():
    # 两个进程 compressibility 相同 → 代价相同 → 回退 (-adj, pid)：costly（adj 950）先换
    same = [
        SimProcess("com.example.a", 100, 950, anon_kb=600, state=CACHED, compressibility=0.5),
        SimProcess("com.example.b", 101, 900, anon_kb=600, state=CACHED, compressibility=0.5),
    ]
    sim_adj = MemorySimulator(_ac_cfg(ORDER_ADJ), same, free_kb=400)
    r_adj = sim_adj.step(0, 0)
    same2 = [
        SimProcess("com.example.a", 100, 950, anon_kb=600, state=CACHED, compressibility=0.5),
        SimProcess("com.example.b", 101, 900, anon_kb=600, state=CACHED, compressibility=0.5),
    ]
    sim_cost = MemorySimulator(_ac_cfg(ORDER_COST), same2, free_kb=400)
    r_cost = sim_cost.step(0, 0)
    assert r_cost == r_adj
    assert sim_cost.summary() == sim_adj.summary()
    assert r_cost.swapped_kb == 300 and r_cost.zram_compress_ms == 2.25
    assert sim_cost.processes[0].anon_kb == 300 and sim_cost.processes[1].anon_kb == 600

    # 系数全 0：cost 全 0 → 回退 adj；耗时全 0
    zero_cfg_cost = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        zram_compress=ZramCompressConfig(order=ORDER_COST),
    )
    zero_cfg_adj = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        zram_compress=ZramCompressConfig(order=ORDER_ADJ),
    )
    procs_zero = _ac_processes()
    sim_zero_cost = MemorySimulator(zero_cfg_cost, _ac_processes(), free_kb=400)
    sim_zero_adj = MemorySimulator(zero_cfg_adj, procs_zero, free_kb=400)
    r_zero_cost = sim_zero_cost.step(0, 0)
    r_zero_adj = sim_zero_adj.step(0, 0)
    assert r_zero_cost == r_zero_adj
    assert r_zero_cost.swapped_kb == 300  # costly（adj 950）先换，c=0.5 → x=300、cost=200
    assert r_zero_cost.zram_used_kb == 200
    assert r_zero_cost.zram_compress_ms == 0.0
    assert r_zero_cost.zram_decompress_ms == 0.0
    assert sim_zero_cost.processes[0].anon_kb == 300
    assert sim_zero_cost.processes[1].anon_kb == 600


# ---------------------------------------------------------------------------
# 5. 热度模式换入（_swap_in_by_heat）的非线性解压耗时
# ---------------------------------------------------------------------------


def test_heat_mode_swap_in_accumulates_zram_decompress_ms():
    cfg = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.4),
        zram_compress=ZramCompressConfig(**BASE),
    )
    sim = MemorySimulator(cfg, [_ab_process(0.5)], free_kb=400)
    # 步 1：swapped_kb 0 → density 0 → heat 0；无 zram 页可换入；kswapd 换出 300（同走查 AB）
    r1 = sim.step(0, 0, accesses=[(100, 600)])
    assert r1.swap_in_kb == 0
    assert r1.swapped_kb == 300
    assert r1.zram_used_kb == 200
    assert r1.zram_compress_ms == 2.25
    assert r1.zram_decompress_ms == 0.0
    # 步 2：访问 300/300 → heat 1.0；orig_backed=300；x=min(300, 300, floor(300×0.4×1.0))=120
    # → c=int(120/1.5)=80 → free=500−(120−80)=460；decompress=(60×5.12 + 60×0.512)/1024=0.33
    # 随后 kswapd：need=40 → x_need=ceil(40×1.5/0.5)=120 → cost=80 → free=500；compress=(60×5.12+60×10.24)/1024=0.9
    r2 = sim.step(0, 1_000, accesses=[(100, 300)])
    assert r2.swap_in_kb == 120
    assert r2.swap_in_pages == 30
    assert r2.zram_decompress_ms == 0.33
    assert r2.swapped_kb == 120
    assert r2.zram_compress_ms == 0.9
    assert r2.zram_used_kb == 200
    assert r2.free_kb == 500
    s = sim.summary()
    assert s["swap_in_heat_mode"] is True
    assert s["swap_in_heat_peak"] == 1.0
    assert s["swapped_kb"] == 420
    assert s["swap_in_kb"] == 120
    assert s["swap_in_pages"] == 30
    assert s["zram_compress_ms"] == 3.15
    assert s["zram_decompress_ms"] == 0.33
    assert s["zram_used_kb"] == 200
    assert s["min_free_kb"] == 500
    assert s["kills"] == 0


# ---------------------------------------------------------------------------
# 6. 回归：c=1.0 + order="adj" 与旧 sim 逐字段一致；未设 zram_compress 不产耗时
# ---------------------------------------------------------------------------


def test_regression_full_compressibility_adj_matches_legacy_ledger():
    legacy_cfg = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0),
    )
    sim_old = MemorySimulator(legacy_cfg, [_ab_process(1.0)], free_kb=400)
    r1_old = sim_old.step(0, 0)
    r2_old = sim_old.step(0, 1_000)
    s_old = sim_old.summary()

    sim_new = MemorySimulator(_ab_cfg(ZramCompressConfig(**BASE)), [_ab_process(1.0)], free_kb=400)
    r1_new = sim_new.step(0, 0)
    r2_new = sim_new.step(0, 1_000)
    s_new = sim_new.summary()

    # 旧 sim 的新耗时字段恒 0.0
    assert r1_old.zram_compress_ms == 0.0 and r1_old.zram_decompress_ms == 0.0
    assert r2_old.zram_compress_ms == 0.0 and r2_old.zram_decompress_ms == 0.0
    assert s_old["zram_compress_ms"] == 0.0 and s_old["zram_decompress_ms"] == 0.0

    # 账本 / 换入 / 代价字段逐字段一致（仅新增两个 zram_*_ms 键不同）
    for r_old, r_new in ((r1_old, r1_new), (r2_old, r2_new)):
        old_dict = {k: v for k, v in vars(r_old).items() if k not in ("zram_compress_ms", "zram_decompress_ms")}
        new_dict = {k: v for k, v in vars(r_new).items() if k not in ("zram_compress_ms", "zram_decompress_ms")}
        assert new_dict == old_dict
    old_summary = {k: v for k, v in s_old.items() if k not in ("zram_compress_ms", "zram_decompress_ms")}
    new_summary = {k: v for k, v in s_new.items() if k not in ("zram_compress_ms", "zram_decompress_ms")}
    assert new_summary == old_summary
    # 新 sim 只是多记了耗时（走查 AB 基线：1.255 / 0.5）
    assert s_new["zram_compress_ms"] == 1.255
    assert s_new["zram_decompress_ms"] == 0.5


def test_no_zram_compress_config_keeps_summary_zero_times():
    cfg = SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
    )
    sim = MemorySimulator(cfg, [_ab_process(1.0)], free_kb=400)
    r = sim.step(0, 0)
    assert r.swapped_kb == 150 and r.zram_used_kb == 50 and r.free_kb == 500
    assert r.zram_compress_ms == 0.0 and r.zram_decompress_ms == 0.0
    s = sim.summary()
    assert s["zram_compress_ms"] == 0.0 and s["zram_decompress_ms"] == 0.0
