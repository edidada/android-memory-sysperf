"""`swap_in.*` what-if 轴 + `CostBenefitRow` swap-in 指标自测（knowledge/12 第 7.14 节）。

覆盖：
- `lmkd_whatif` 第六种轴写法 `swap_in.<SwapInConfig 字段>`：轴名归一 / `SWAP_IN_FIELDS` /
  `make_config` 前提（要求 `base.swap_in` 非 None）与替换 / `run_grid` 前提校验 / 非法取值包装；
- 走查 K：`swap_in.fault_kb_per_step ∈ {0, 200}` × `swap_in.decompress_ms_per_mb ∈ {0.0, 5.12}`
  × `swap_in.cost_some_per_mb ∈ {0.0, 2.56}` 三轴 8 点网格（走查 J 的进程 / 3 步序列）——
  `fault=0` 的 4 点退回旧基线（`peak_some=15.0`、`swapped_kb=500`、`steps=0`），
  `fault=200` 的 4 点互换入-换出抖动（`swapped_kb=900`、`swap_in_kb=400 / pages=100 / steps=2`），
  `decompress` 只影响 `swap_in_ms`（0.0 / 2.0）不影响 some，`cost_some` 把 `peak_some` 从 31.0 抬到 32.0；
  `marginal` / `pivot3` / `score` 的主效应与交互；
- 走查 L：代价-收益扫描（走查 I 的 p3 底配置 + `swap_in`）——`CostBenefitRow` 的
  `swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps` 字段；
  换入 200 kB 把第 2 步从 kswapd（free 350）打成 direct（free 250 < min），
  `peak_some` 25.93 → 33.418、`swapped_kb` 1 200 → 1 400、`swap_compress_ms` 5.859 → 6.836；
  `cost_some_per_mb=2.56` 时再加 0.5 → 33.918。
"""
from dataclasses import replace

import pytest

from sysperf.cost_benefit import COST_METRICS, run_cost_benefit_scan
from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import (
    SWAP_IN_FIELDS,
    canonical_axis_name,
    make_config,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.swapin import SwapInConfig


# ---------------------------------------------------------------------------
# 走查 K：swap_in.* 三轴 8 点网格（走查 J 的进程 / 步序列）
# ---------------------------------------------------------------------------


def _k_cfg() -> SimConfig:
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=2.56,
        ),
    )


def _k_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED
    )


J_STEPS = [(0, 350), (1_000, 0), (2_000, 0)]

K_AXES = {
    "swap_in.fault_kb_per_step": (0, 200),
    "swap_in.decompress_ms_per_mb": (0.0, 5.12),
    "swap_in.cost_some_per_mb": (0.0, 2.56),
}

EXPECTED_PARAMS = [
    {
        "swap_in.fault_kb_per_step": 0,
        "swap_in.decompress_ms_per_mb": 0.0,
        "swap_in.cost_some_per_mb": 0.0,
    },
    {
        "swap_in.fault_kb_per_step": 0,
        "swap_in.decompress_ms_per_mb": 0.0,
        "swap_in.cost_some_per_mb": 2.56,
    },
    {
        "swap_in.fault_kb_per_step": 0,
        "swap_in.decompress_ms_per_mb": 5.12,
        "swap_in.cost_some_per_mb": 0.0,
    },
    {
        "swap_in.fault_kb_per_step": 0,
        "swap_in.decompress_ms_per_mb": 5.12,
        "swap_in.cost_some_per_mb": 2.56,
    },
    {
        "swap_in.fault_kb_per_step": 200,
        "swap_in.decompress_ms_per_mb": 0.0,
        "swap_in.cost_some_per_mb": 0.0,
    },
    {
        "swap_in.fault_kb_per_step": 200,
        "swap_in.decompress_ms_per_mb": 0.0,
        "swap_in.cost_some_per_mb": 2.56,
    },
    {
        "swap_in.fault_kb_per_step": 200,
        "swap_in.decompress_ms_per_mb": 5.12,
        "swap_in.cost_some_per_mb": 0.0,
    },
    {
        "swap_in.fault_kb_per_step": 200,
        "swap_in.decompress_ms_per_mb": 5.12,
        "swap_in.cost_some_per_mb": 2.56,
    },
]
EXPECTED_PEAK = [15.0, 15.0, 15.0, 15.0, 31.0, 32.0, 31.0, 32.0]
EXPECTED_SWAPPED = [500, 500, 500, 500, 900, 900, 900, 900]
EXPECTED_IN_KB = [0, 0, 0, 0, 400, 400, 400, 400]
EXPECTED_PAGES = [0, 0, 0, 0, 100, 100, 100, 100]
EXPECTED_MS = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 2.0]
EXPECTED_COST_SOME = [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 1.0]
EXPECTED_IN_STEPS = [0, 0, 0, 0, 2, 2, 2, 2]


def _run_k():
    return run_grid(_k_cfg(), lambda: [_k_proc()], J_STEPS, K_AXES, free_kb=600)


# ---------------------------------------------------------------------------
# 1. 轴名归一 / 字段集合
# ---------------------------------------------------------------------------


def test_swap_in_axis_normalization_and_fields():
    assert normalize_axis("swap_in.fault_kb_per_step") == ("swap_in", "fault_kb_per_step")
    assert normalize_axis("swap_in.decompress_ms_per_mb") == ("swap_in", "decompress_ms_per_mb")
    assert normalize_axis("swap_in.cost_some_per_mb") == ("swap_in", "cost_some_per_mb")
    assert normalize_axis("swap_in.page_kb") == ("swap_in", "page_kb")
    assert canonical_axis_name("swap_in.cost_some_per_mb") == "swap_in.cost_some_per_mb"
    assert SWAP_IN_FIELDS == frozenset(
        {"page_kb", "fault_kb_per_step", "decompress_ms_per_mb", "cost_some_per_mb"}
    )
    for bad in (
        "swap_in.nope",
        "swap_in.scope",
        "swap_in.fault_kb",
        "swap_in.",
    ):
        with pytest.raises(ValueError, match="SwapInConfig"):
            normalize_axis(bad)
    with pytest.raises(ValueError, match="无法识别的轴名"):
        normalize_axis("swap.nope")
    # 与既有写法不冲突
    assert normalize_axis("swap_cost.swap_cost_some_per_mb") == (
        "swap_cost",
        "swap_cost_some_per_mb",
    )
    assert normalize_axis("sim.zram_limit_kb") == ("sim", "zram_limit_kb")


# ---------------------------------------------------------------------------
# 2. make_config：前提（base.swap_in 非 None）与替换语义
# ---------------------------------------------------------------------------


def test_make_config_swap_in_axis_and_requires_base():
    base = _k_cfg()
    cfg = make_config(
        base,
        {
            "swap_in.fault_kb_per_step": 300,
            "swap_in.decompress_ms_per_mb": 0.0,
            "swap_in.cost_some_per_mb": 0.0,
            "swap_in.page_kb": 16,
        },
    )
    assert cfg.swap_in is not None
    assert cfg.swap_in.fault_kb_per_step == 300
    assert cfg.swap_in.decompress_ms_per_mb == 0.0
    assert cfg.swap_in.cost_some_per_mb == 0.0
    assert cfg.swap_in.page_kb == 16
    # base 是 frozen，不被修改；其它字段保持
    assert base.swap_in is not None
    assert base.swap_in.fault_kb_per_step == 200
    assert base.swap_in.decompress_ms_per_mb == 5.12
    assert cfg.mem_total_kb == 20_000 and cfg.psi == base.psi

    # 缺 base.swap_in → ValueError
    plain = SimConfig()
    with pytest.raises(ValueError, match="swap_in"):
        make_config(plain, {"swap_in.fault_kb_per_step": 200})

    # 与 sim.* 轴混用
    mixed = make_config(
        base, {"swap_in.fault_kb_per_step": 0, "sim.zram_limit_kb": 1_024}
    )
    assert mixed.zram_limit_kb == 1_024
    assert mixed.swap_in is not None and mixed.swap_in.fault_kb_per_step == 0


def test_run_grid_swap_in_axis_requires_base():
    with pytest.raises(ValueError, match="swap_in"):
        run_grid(
            SimConfig(),
            lambda: [_k_proc()],
            J_STEPS,
            {"swap_in.fault_kb_per_step": (0, 200)},
            free_kb=600,
        )


# ---------------------------------------------------------------------------
# 3. 走查 K：8 点全字段 + marginal / pivot3 / score + 确定性
# ---------------------------------------------------------------------------


def test_walkthrough_k_swap_in_whatif_grid():
    result = _run_k()
    assert result.axis_names == (
        "swap_in.fault_kb_per_step",
        "swap_in.decompress_ms_per_mb",
        "swap_in.cost_some_per_mb",
    )
    assert len(result) == 8
    assert [p.params for p in result.points] == EXPECTED_PARAMS
    assert [p.summary["psi_peak_some_avg10"] for p in result.points] == EXPECTED_PEAK
    assert [p.summary["swapped_kb"] for p in result.points] == EXPECTED_SWAPPED
    assert [p.summary["zram_used_kb"] for p in result.points] == [250] * 8
    assert [p.summary["zram_peak_kb"] for p in result.points] == [250] * 8
    assert [p.summary["swap_in_kb"] for p in result.points] == EXPECTED_IN_KB
    assert [p.summary["swap_in_pages"] for p in result.points] == EXPECTED_PAGES
    assert [p.summary["swap_in_ms"] for p in result.points] == EXPECTED_MS
    assert [p.summary["swap_in_cost_some"] for p in result.points] == EXPECTED_COST_SOME
    assert [p.summary["swap_in_steps"] for p in result.points] == EXPECTED_IN_STEPS
    assert [p.summary["kills"] for p in result.points] == [0] * 8
    assert [p.summary["min_free_kb"] for p in result.points] == [500] * 8

    # fault=0 的 4 点：旧基线 [direct, ok, ok]
    for p in result.points[:4]:
        assert p.summary["ok_steps"] == 2
        assert p.summary["kswapd_steps"] == 0
        assert p.summary["direct_reclaim_steps"] == 1

    # fault=200 的 4 点：走查 J 的 [direct, kswapd, kswapd]
    for p in result.points[4:]:
        assert p.summary["ok_steps"] == 0
        assert p.summary["kswapd_steps"] == 2
        assert p.summary["direct_reclaim_steps"] == 1
        assert p.summary["steps"] == 3

    # 均匀网格主效应
    assert result.marginal("swap_in.fault_kb_per_step", "psi_peak_some_avg10") == {
        0: 15.0,
        200: 31.5,
    }
    assert result.marginal("swap_in.cost_some_per_mb", "psi_peak_some_avg10") == {
        0.0: 23.0,
        2.56: 23.5,
    }
    # 解压耗时只影响 swap_in_ms，不影响 some
    assert result.marginal("swap_in.decompress_ms_per_mb", "swap_in_ms") == {
        0.0: 0.0,
        5.12: 1.0,
    }
    assert result.marginal("swap_in.decompress_ms_per_mb", "psi_peak_some_avg10") == {
        0.0: 23.25,
        5.12: 23.25,
    }
    assert result.marginal("swap_in.fault_kb_per_step", "swap_in_kb") == {
        0: 0.0,
        200: 400.0,
    }

    # 三轴交叉表
    assert result.pivot3(
        "swap_in.fault_kb_per_step",
        "swap_in.decompress_ms_per_mb",
        "swap_in.cost_some_per_mb",
        "psi_peak_some_avg10",
    ) == {
        (0, 0.0, 0.0): 15.0,
        (0, 0.0, 2.56): 15.0,
        (0, 5.12, 0.0): 15.0,
        (0, 5.12, 2.56): 15.0,
        (200, 0.0, 0.0): 31.0,
        (200, 0.0, 2.56): 32.0,
        (200, 5.12, 0.0): 31.0,
        (200, 5.12, 2.56): 32.0,
    }

    # 评分：some 峰值（span 15..32 = 17）+ swap_in_ms（span 0..2 = 2）等权
    #   前 4 点（fault=0）峰值最低、无换入 → 0.0；p5 16/17=0.941176；p6 1.0；
    #   p7 16/17+1.0=1.941176；p8 2.0
    ranked = result.score({"psi_peak_some_avg10": 1.0, "swap_in_ms": 1.0})
    assert [round(s, 6) for _, s in ranked] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.941176,
        1.0,
        1.941176,
        2.0,
    ]
    assert ranked[-1][0].params == EXPECTED_PARAMS[7]

    # 确定性
    again = _run_k()
    assert again.points == result.points


# ---------------------------------------------------------------------------
# 4. 非法取值：由 MemorySimulator 校验并包装成 `参数组合 {...} 非法`
# ---------------------------------------------------------------------------


def test_swap_in_axis_illegal_combinations_wrapped():
    with pytest.raises(ValueError, match="参数组合 .* 非法") as exc_info:
        run_grid(
            _k_cfg(),
            lambda: [_k_proc()],
            J_STEPS,
            {"swap_in.page_kb": (4, 0)},
            free_kb=600,
        )
    assert "page_kb 必须 > 0" in str(exc_info.value)

    with pytest.raises(ValueError, match="参数组合 .* 非法") as exc_info:
        run_grid(
            _k_cfg(),
            lambda: [_k_proc()],
            J_STEPS,
            {"swap_in.fault_kb_per_step": (-1,)},
            free_kb=600,
        )
    assert "fault_kb_per_step 不能为负" in str(exc_info.value)

    with pytest.raises(ValueError, match="参数组合 .* 非法") as exc_info:
        run_grid(
            _k_cfg(),
            lambda: [_k_proc()],
            J_STEPS,
            {"swap_in.decompress_ms_per_mb": (-0.1,)},
            free_kb=600,
        )
    assert "decompress_ms_per_mb 不能为负" in str(exc_info.value)

    # cost_some_per_mb > 0 需要同时启用 psi
    no_psi = replace(
        _k_cfg(),
        psi=None,
        swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200),
    )
    with pytest.raises(ValueError, match="参数组合 .* 非法") as exc_info:
        run_grid(
            no_psi,
            lambda: [_k_proc()],
            J_STEPS,
            {"swap_in.cost_some_per_mb": (2.56,)},
            free_kb=600,
        )
    assert "需要同时启用 psi" in str(exc_info.value)
    # 只扫 decompress_ms_per_mb 不要求 psi
    ok = run_grid(
        no_psi,
        lambda: [_k_proc()],
        J_STEPS,
        {"swap_in.decompress_ms_per_mb": (5.12,)},
        free_kb=600,
    )
    assert len(ok) == 1
    assert ok.points[0].summary["swap_in_ms"] == 2.0
    assert ok.points[0].summary["swap_in_cost_some"] == 0.0


# ---------------------------------------------------------------------------
# 5. 走查 L：CostBenefitRow 的 swap-in 指标
# ---------------------------------------------------------------------------


def _l_cfg(*, with_swap_in: bool = True, cost_some_per_mb: float = 0.0) -> SimConfig:
    """走查 I p3 底配置（阈值 6.0 / cost 2.5 / scope=all）+ 可选 swap_in。"""
    swap_in = (
        SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=cost_some_per_mb,
        )
        if with_swap_in
        else None
    )
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.5,
            compress_ms_per_mb=5.0,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
        swap_in=swap_in,
    )


def _l_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


L_STEPS = [(0, 350), (1_000, 350)]


def _run_l(*, with_swap_in: bool = True, cost_some_per_mb: float = 0.0):
    return run_cost_benefit_scan(
        _l_cfg(with_swap_in=with_swap_in, cost_some_per_mb=cost_some_per_mb),
        lambda: [_l_proc()],
        L_STEPS,
        some_thresholds=(6.0,),
        swap_cost_some_per_mb=(2.5,),
        free_kb=600,
    )


def test_cost_benefit_row_swap_in_metrics():
    # COST_METRICS 纳入换入侧代价
    assert COST_METRICS == (
        "peak_some",
        "compress_ms",
        "backpressure_compress_ms",
        "swap_in_ms",
        "swap_in_cost_some",
        "kills",
        # 7.20：末尾追加两个 zram 非线性压缩耗时指标
        "zram_compress_ms",
        "zram_decompress_ms",
        # 7.22：末尾追加 zram 压缩 CPU → some 反馈代价指标
        "zram_compress_cost_some",
    )

    # 走查 L：开启 swap_in（fault 200 / decompress 5.12 / cost_some 0.0）
    report = _run_l(with_swap_in=True)
    assert len(report) == 1
    row = report.rows[0]
    assert row.some_threshold == 6.0 and row.swap_cost_some_per_mb == 2.5
    # 步 1：direct，常规换出 100 + 反压 400（计费 500 → 2.441 / 1.953 / 1.221）some 16.221；
    # 步 2：alloc 350 后 free 350 → 换入 200（释放 100）→ free 250 < min 300 → direct；
    #   常规换出 500 + 反压 400（计费 900 → 4.395 / 1.953 / 2.197）some 31.221 + 2.197 = 33.418
    assert row.peak_some == 33.418
    assert row.swapped_kb == 1_400 and row.backpressure_swapped_kb == 800
    assert row.reclaimed_file_kb == 200
    assert row.compress_ms == 6.836 and row.backpressure_compress_ms == 3.906
    assert row.kills == 0 and row.backpressure_steps == 2
    assert row.zram_peak_kb == 600 and row.zram_used_kb == 600
    assert row.total_reclaimed_kb == 1_600
    # swap-in 侧字段
    assert row.swap_in_kb == 200
    assert row.swap_in_pages == 50
    assert row.swap_in_ms == 1.0
    assert row.swap_in_cost_some == 0.0
    assert row.swap_in_steps == 1
    summary = report.grid.points[0].summary
    assert summary["direct_reclaim_steps"] == 2 and summary["kswapd_steps"] == 0
    assert summary["min_free_kb"] == 700
    assert summary["swap_in_kb"] == 200 and summary["swap_in_steps"] == 1
    # 单点帕累托 / 评分把 swap_in_ms 当代价指标也能用
    assert report.pareto(("peak_some", "swap_in_ms", "kills")) == [row]
    assert report.score({"peak_some": 1.0, "swap_in_ms": 1.0}) == [(row, 0.0)]

    # 关闭 swap_in：走查 I p3 旧口径（peak 25.93、swapped 1 200、compress 5.859），swap-in 字段全 0
    base_report = _run_l(with_swap_in=False)
    base_row = base_report.rows[0]
    assert base_row.peak_some == 25.93
    assert base_row.swapped_kb == 1_200 and base_row.backpressure_swapped_kb == 800
    assert base_row.compress_ms == 5.859 and base_row.backpressure_compress_ms == 3.906
    assert base_row.zram_peak_kb == 600 and base_row.zram_used_kb == 600
    assert base_row.swap_in_kb == 0 and base_row.swap_in_pages == 0
    assert base_row.swap_in_ms == 0.0 and base_row.swap_in_cost_some == 0.0
    assert base_row.swap_in_steps == 0
    base_summary = base_report.grid.points[0].summary
    assert base_summary["direct_reclaim_steps"] == 1 and base_summary["kswapd_steps"] == 1

    # 换入代价 some：cost_some_per_mb=2.56 → 200 kB 换入 +0.5 → 峰值 33.418 + 0.5 = 33.918
    cost_report = _run_l(with_swap_in=True, cost_some_per_mb=2.56)
    cost_row = cost_report.rows[0]
    assert cost_row.swap_in_cost_some == 0.5
    assert cost_row.peak_some == 33.918
    # 账本与耗时不变（some 代价只叠加压力，不改回收路径之外的指标）
    assert cost_row.swapped_kb == 1_400 and cost_row.backpressure_swapped_kb == 800
    assert cost_row.compress_ms == 6.836 and cost_row.backpressure_compress_ms == 3.906
    assert cost_row.swap_in_kb == 200 and cost_row.swap_in_ms == 1.0
    assert cost_row.swap_in_pages == 50 and cost_row.swap_in_steps == 1
