"""整机 `cost_benefit.run_cost_benefit_scan` 内置 `swap_in.*` 可选轴自测（knowledge/12 第 7.16 节）。

覆盖：
- 4 个换入轴参数校验：空取值序列 `ValueError("<名> 不能为空")`；任一换入轴要求 `base.swap_in` 非 None
  （`run_grid` 抛 `swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）`）；非法字段值被包成
  `参数组合 {...} 非法: ...`（`page_kb 必须 > 0` / `fault_kb_per_step 不能为负` /
  `decompress_ms_per_mb 不能为负` / `cost_some_per_mb 不能为负`）；
- 网格 A（`swap_in_fault_kb_per_step=(0, 200)` × `swap_in_cost_some_per_mb=(0.0, 2.56)`，底配置 =
  走查 I p3 底配置 + `SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12,
  cost_some_per_mb=0.0)`）4 点全字段：`fault=0` 两点退回走查 I p3 旧基线（peak 25.93、swapped 1 200、
  compress 5.859），`fault=200` 两点是走查 L（peak 33.418、swapped 1 400、swap_in 200 kB / 50 页 /
  1.0 ms / 1 步），`cost_some=2.56` 再 +0.5 → 33.918；
- 网格 B（`swap_in_page_kb=(4, 16)` × `swap_in_decompress_ms_per_mb=(0.0, 5.12)`）：页大小只改
  `swap_in_pages`（50 → 13 = ceil(200/16)），解压系数只改 `swap_in_ms`（0.0 / 1.0），峰值恒 33.418；
- 网格 C（4 轴 2×2×2×2 = 16 点）：轴顺序 `swap_in.page_kb → swap_in.fault_kb_per_step →
  swap_in.decompress_ms_per_mb → swap_in.cost_some_per_mb`（最后者最快）与逐点轴快照；
- `CostBenefitReport.find` 支持 4 个新可选轴（唯一定位 / 歧义提示补全其余轴 / 未扫描轴取 base 值 / KeyError）；
- 未扫换入轴时行快照取 `base.swap_in` 的值（`base.swap_in is None` 时取 `SwapInConfig()` 默认值 4 / 0 / 0.0 / 0.0）；
- 网格 A 上的 `pareto` / `score`（默认前沿 `[p1]`、`maximize=("swapped_kb",)` 前沿 `[p1, p3]`、
  `score` 排名与校验）；
- 两次扫描确定性一致。
"""
from dataclasses import replace

import pytest

from sysperf.cost_benefit import OPTIONAL_AXES, run_cost_benefit_scan
from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.swapin import SwapInConfig


def _zram_cfg() -> SimConfig:
    """走查 I 底配置（无 swap_in）：`mem_total_kb=10_000`、`compress_ms_per_mb=5.0`、`scope="all"`。"""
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
    )


def _cfg() -> SimConfig:
    """走查 L 底配置：走查 I p3 底配置 + swap_in（page 4 / fault 200 / 解压 5.12 / some 代价 0.0）。"""
    return replace(
        _zram_cfg(),
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=200,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=0.0,
        ),
    )


def _proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


STEPS = [(0, 350), (1_000, 350)]
COMMON = dict(some_thresholds=(6.0,), swap_cost_some_per_mb=(2.5,), free_kb=600)


def _run_a():
    """网格 A：fault (0, 200) × cost_some (0.0, 2.56)。"""
    return run_cost_benefit_scan(
        _cfg(),
        lambda: [_proc()],
        STEPS,
        swap_in_fault_kb_per_step=(0, 200),
        swap_in_cost_some_per_mb=(0.0, 2.56),
        **COMMON,
    )


def _run_b():
    """网格 B：page_kb (4, 16) × decompress (0.0, 5.12)，fault 取 base 的 200。"""
    return run_cost_benefit_scan(
        _cfg(),
        lambda: [_proc()],
        STEPS,
        swap_in_page_kb=(4, 16),
        swap_in_decompress_ms_per_mb=(0.0, 5.12),
        **COMMON,
    )


# ---------------------------------------------------------------------------
# 1. 参数校验
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_axes_validation():
    assert OPTIONAL_AXES == (
        "target_margin_kb",
        "zram_limit_kb",
        "compress_ratio",
        "swap_in_page_kb",
        "swap_in_fault_kb_per_step",
        "swap_in_decompress_ms_per_mb",
        "swap_in_cost_some_per_mb",
        "swap_in_heat_decay",
        "swap_in_heat_fault_rate",
        # 7.20：末尾追加 5 个 zram_compress 轴（可选轴 9 → 14）
        "zram_compress_order",
        "zram_compress_compress_ms_per_mb",
        "zram_compress_incompressible_ms_per_mb",
        "zram_compress_decompress_ms_per_mb",
        "zram_compress_copy_ms_per_mb",
        # 7.22：末尾追加 zram 压缩 CPU → some 反馈系数轴（可选轴 14 → 15）
        "zram_compress_some_per_compress_ms",
    )
    base = _cfg()
    # 4 个换入轴的取值序列不能为空
    with pytest.raises(ValueError, match="swap_in_page_kb 不能为空"):
        run_cost_benefit_scan(base, lambda: [_proc()], STEPS, swap_in_page_kb=(), **COMMON)
    with pytest.raises(ValueError, match="swap_in_fault_kb_per_step 不能为空"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_fault_kb_per_step=(), **COMMON
        )
    with pytest.raises(ValueError, match="swap_in_decompress_ms_per_mb 不能为空"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_decompress_ms_per_mb=(), **COMMON
        )
    with pytest.raises(ValueError, match="swap_in_cost_some_per_mb 不能为空"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_cost_some_per_mb=(), **COMMON
        )
    # 任一换入轴要求 base.swap_in 非 None（run_grid 在展开笛卡尔积前先查 kind=swap_in）
    plain = _zram_cfg()
    for kwargs in (
        {"swap_in_page_kb": (4,)},
        {"swap_in_fault_kb_per_step": (0, 200)},
        {"swap_in_decompress_ms_per_mb": (0.0, 5.12)},
        {"swap_in_cost_some_per_mb": (0.0, 2.56)},
    ):
        with pytest.raises(ValueError, match="需要 base 配置已设置 swap_in"):
            run_cost_benefit_scan(
                plain, lambda: [_proc()], STEPS, **kwargs, **COMMON
            )
    # 非法字段值由 MemorySimulator 校验、run_grid 包成「参数组合 {...} 非法」
    with pytest.raises(ValueError, match="非法: page_kb 必须 > 0"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_page_kb=(4, 0), **COMMON
        )
    with pytest.raises(ValueError, match="非法: fault_kb_per_step 不能为负"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_fault_kb_per_step=(-1,), **COMMON
        )
    with pytest.raises(ValueError, match="非法: decompress_ms_per_mb 不能为负"):
        run_cost_benefit_scan(
            base,
            lambda: [_proc()],
            STEPS,
            swap_in_decompress_ms_per_mb=(-0.1,),
            **COMMON,
        )
    with pytest.raises(ValueError, match="非法: cost_some_per_mb 不能为负"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, swap_in_cost_some_per_mb=(-0.5,), **COMMON
        )


# ---------------------------------------------------------------------------
# 2. 网格 A：fault × cost_some 4 点
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_fault_x_cost_some_grid():
    report = _run_a()
    assert len(report) == 4
    # 报告记录本次扫描的轴取值序列；未扫的换入轴为 ()
    assert report.some_thresholds == (6.0,)
    assert report.swap_cost_some_per_mb == (2.5,)
    assert report.target_margin_kb == ()
    assert report.zram_limit_kb == ()
    assert report.compress_ratio == ()
    assert report.swap_in_page_kb == ()
    assert report.swap_in_fault_kb_per_step == (0, 200)
    assert report.swap_in_decompress_ms_per_mb == ()
    assert report.swap_in_cost_some_per_mb == (0.0, 2.56)
    # 轴顺序：some_threshold → swap_cost_some_per_mb → swap_in.fault_kb_per_step → swap_in.cost_some_per_mb
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "swap_in.fault_kb_per_step",
        "swap_in.cost_some_per_mb",
    )
    assert [
        (r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb) for r in report.rows
    ] == [(0, 0.0), (0, 2.56), (200, 0.0), (200, 2.56)]
    p1, p2, p3, p4 = report.rows

    # 未扫的 page_kb / decompress 轴快照取 base.swap_in 的值（4 / 5.12）
    for row in report.rows:
        assert row.some_threshold == 6.0 and row.swap_cost_some_per_mb == 2.5
        assert row.swap_in_page_kb == 4
        assert row.swap_in_decompress_ms_per_mb == 5.12
        assert row.target_margin_kb == 200
        assert row.zram_limit_kb == 2_000 and row.compress_ratio == 2.0
        assert row.kills == 0 and row.backpressure_steps == 2
        assert row.reclaimed_file_kb == 200
        assert row.zram_peak_kb == 600 and row.zram_used_kb == 600

    # p1 / p2：fault=0 不换入 → 退回走查 I p3 旧基线（cost_some 轴是无效因子）
    for row in (p1, p2):
        assert row.peak_some == 25.93
        assert row.swapped_kb == 1_200 and row.backpressure_swapped_kb == 800
        assert row.compress_ms == 5.859 and row.backpressure_compress_ms == 3.906
        assert row.total_reclaimed_kb == 1_400
        assert row.swap_in_kb == 0 and row.swap_in_pages == 0
        assert row.swap_in_ms == 0.0 and row.swap_in_cost_some == 0.0
        assert row.swap_in_steps == 0
    assert p1.swap_in_cost_some_per_mb == 0.0
    assert p2.swap_in_cost_some_per_mb == 2.56

    # p3：fault=200 / cost_some=0.0 → 走查 L（换入 200 把第 2 步从 kswapd 打成 direct）
    assert p3.peak_some == 33.418
    assert p3.swapped_kb == 1_400 and p3.backpressure_swapped_kb == 800
    assert p3.compress_ms == 6.836 and p3.backpressure_compress_ms == 3.906
    assert p3.total_reclaimed_kb == 1_600
    assert p3.swap_in_kb == 200 and p3.swap_in_pages == 50
    assert p3.swap_in_ms == 1.0 and p3.swap_in_cost_some == 0.0
    assert p3.swap_in_steps == 1
    assert report.grid.points[2].summary["direct_reclaim_steps"] == 2
    assert report.grid.points[2].summary["kswapd_steps"] == 0

    # p4：cost_some=2.56 → 换入 200 叠加 add_some(0.5) → 峰值 33.418 + 0.5 = 33.918，账本 / 耗时不变
    assert p4.peak_some == 33.918
    assert p4.swap_in_cost_some == 0.5
    assert p4.swapped_kb == 1_400 and p4.backpressure_swapped_kb == 800
    assert p4.compress_ms == 6.836 and p4.backpressure_compress_ms == 3.906
    assert p4.swap_in_kb == 200 and p4.swap_in_pages == 50
    assert p4.swap_in_ms == 1.0 and p4.swap_in_steps == 1

    # 网格点的 params 里四轴齐全（未扫的轴不在 params 里，行快照补 base 值）
    params2 = report.grid.points[2].params
    assert params2 == {
        "backpressure.some_threshold": 6.0,
        "swap_cost.swap_cost_some_per_mb": 2.5,
        "swap_in.fault_kb_per_step": 200,
        "swap_in.cost_some_per_mb": 0.0,
    }


# ---------------------------------------------------------------------------
# 3. 网格 B：page_kb × decompress 4 点
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_page_x_decompress_grid():
    report = _run_b()
    assert len(report) == 4
    assert report.swap_in_page_kb == (4, 16)
    assert report.swap_in_fault_kb_per_step == ()
    assert report.swap_in_decompress_ms_per_mb == (0.0, 5.12)
    assert report.swap_in_cost_some_per_mb == ()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "swap_in.page_kb",
        "swap_in.decompress_ms_per_mb",
    )
    assert [
        (r.swap_in_page_kb, r.swap_in_decompress_ms_per_mb) for r in report.rows
    ] == [(4, 0.0), (4, 5.12), (16, 0.0), (16, 5.12)]
    # 未扫的 fault / cost_some 轴快照取 base.swap_in 的值（200 / 0.0）
    for row in report.rows:
        assert row.swap_in_fault_kb_per_step == 200
        assert row.swap_in_cost_some_per_mb == 0.0
        # fault=200 时峰值 / 账本 / 耗时与解压系数、页大小无关
        assert row.peak_some == 33.418
        assert row.swapped_kb == 1_400 and row.backpressure_swapped_kb == 800
        assert row.compress_ms == 6.836 and row.backpressure_compress_ms == 3.906
        assert row.swap_in_kb == 200
        assert row.swap_in_cost_some == 0.0 and row.swap_in_steps == 1
    # 页大小只改 pswpin 页数口径：ceil(200 / 4) = 50，ceil(200 / 16) = 13
    assert [r.swap_in_pages for r in report.rows] == [50, 50, 13, 13]
    # 解压系数只改解压耗时：200 × 5.12 / 1024 = 1.0
    assert [r.swap_in_ms for r in report.rows] == [0.0, 1.0, 0.0, 1.0]


# ---------------------------------------------------------------------------
# 4. 网格 C：4 轴 16 点（轴顺序与逐点快照）
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_four_axis_grid():
    report = run_cost_benefit_scan(
        _cfg(),
        lambda: [_proc()],
        STEPS,
        swap_in_page_kb=(4, 16),
        swap_in_fault_kb_per_step=(0, 200),
        swap_in_decompress_ms_per_mb=(0.0, 5.12),
        swap_in_cost_some_per_mb=(0.0, 2.56),
        **COMMON,
    )
    assert len(report) == 2 * 2 * 2 * 2 == 16
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "swap_in.page_kb",
        "swap_in.fault_kb_per_step",
        "swap_in.decompress_ms_per_mb",
        "swap_in.cost_some_per_mb",
    )
    # 轴顺序：page_kb（最外）→ fault → decompress → cost_some（最快）
    keys = [
        (
            r.swap_in_page_kb,
            r.swap_in_fault_kb_per_step,
            r.swap_in_decompress_ms_per_mb,
            r.swap_in_cost_some_per_mb,
        )
        for r in report.rows
    ]
    assert keys[:4] == [
        (4, 0, 0.0, 0.0),
        (4, 0, 0.0, 2.56),
        (4, 0, 5.12, 0.0),
        (4, 0, 5.12, 2.56),
    ]
    assert keys[4:8] == [
        (4, 200, 0.0, 0.0),
        (4, 200, 0.0, 2.56),
        (4, 200, 5.12, 0.0),
        (4, 200, 5.12, 2.56),
    ]
    assert keys[8:12] == [
        (16, 0, 0.0, 0.0),
        (16, 0, 0.0, 2.56),
        (16, 0, 5.12, 0.0),
        (16, 0, 5.12, 2.56),
    ]
    assert keys[12:] == [
        (16, 200, 0.0, 0.0),
        (16, 200, 0.0, 2.56),
        (16, 200, 5.12, 0.0),
        (16, 200, 5.12, 2.56),
    ]
    expected = []
    for page in (4, 16):
        for fault in (0, 200):
            for decomp in (0.0, 5.12):
                for cost_some in (0.0, 2.56):
                    if fault == 0:
                        peak = 25.93
                        kb, pages, ms, cs_total = 0, 0, 0.0, 0.0
                    else:
                        peak = 33.418 if cost_some == 0.0 else 33.918
                        kb = 200
                        pages = 50 if page == 4 else 13
                        ms = 0.0 if decomp == 0.0 else 1.0
                        cs_total = 0.5 if cost_some == 2.56 else 0.0
                    expected.append((peak, kb, pages, ms, cs_total))
    actual = [
        (
            r.peak_some,
            r.swap_in_kb,
            r.swap_in_pages,
            r.swap_in_ms,
            r.swap_in_cost_some,
        )
        for r in report.rows
    ]
    assert actual == expected


# ---------------------------------------------------------------------------
# 5. find 支持 4 个新可选轴
# ---------------------------------------------------------------------------


def test_cost_benefit_find_with_swap_in_axes():
    report = _run_a()
    p1, p2, p3, p4 = report.rows
    # 两个换入轴即可唯一定位
    assert (
        report.find(
            6.0, 2.5, swap_in_fault_kb_per_step=0, swap_in_cost_some_per_mb=0.0
        )
        is p1
    )
    assert (
        report.find(
            6.0, 2.5, swap_in_fault_kb_per_step=200, swap_in_cost_some_per_mb=2.56
        )
        is p4
    )
    # 再补上未扫描轴（取 base.swap_in 值 4 / 5.12）也能唯一定位
    assert (
        report.find(
            6.0,
            2.5,
            swap_in_fault_kb_per_step=200,
            swap_in_cost_some_per_mb=0.0,
            swap_in_page_kb=4,
            swap_in_decompress_ms_per_mb=5.12,
        )
        is p3
    )
    # 只给一个换入轴 → 匹配 2 行，提示补全 OPTIONAL_AXES 里未给的轴（含 swap_in_cost_some_per_mb）
    with pytest.raises(ValueError, match="匹配到 2 个点") as exc_info:
        report.find(6.0, 2.5, swap_in_fault_kb_per_step=200)
    assert "请补全其余轴" in str(exc_info.value)
    assert "swap_in_cost_some_per_mb" in str(exc_info.value)
    # 只给两轴 → 匹配 4 行
    with pytest.raises(ValueError, match="匹配到 4 个点"):
        report.find(6.0, 2.5)
    # 未扫描轴的其它取值查不到
    with pytest.raises(KeyError):
        report.find(
            6.0,
            2.5,
            swap_in_fault_kb_per_step=0,
            swap_in_cost_some_per_mb=0.0,
            swap_in_page_kb=16,
        )


# ---------------------------------------------------------------------------
# 6. 未扫换入轴时行快照回退 base.swap_in / SwapInConfig 默认值
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_snapshots_fallback_to_base():
    # base 无 swap_in：快照取 SwapInConfig() 默认值 4 / 0 / 0.0 / 0.0，报告轴元组全 ()
    plain = run_cost_benefit_scan(
        _zram_cfg(), lambda: [_proc()], STEPS, **COMMON
    )
    assert len(plain) == 1
    assert plain.swap_in_page_kb == ()
    assert plain.swap_in_fault_kb_per_step == ()
    assert plain.swap_in_decompress_ms_per_mb == ()
    assert plain.swap_in_cost_some_per_mb == ()
    row = plain.rows[0]
    assert row.swap_in_page_kb == 4
    assert row.swap_in_fault_kb_per_step == 0
    assert row.swap_in_decompress_ms_per_mb == 0.0
    assert row.swap_in_cost_some_per_mb == 0.0
    # 没扫 swap_in 也没开 base.swap_in：换入指标全 0（走查 I p3 旧口径）
    assert row.peak_some == 25.93 and row.swapped_kb == 1_200
    assert row.swap_in_kb == 0 and row.swap_in_steps == 0

    # base 有 swap_in 但未扫换入轴：快照等于 base.swap_in 的值
    with_base = run_cost_benefit_scan(
        replace(
            _cfg(),
            swap_in=SwapInConfig(
                page_kb=8,
                fault_kb_per_step=120,
                decompress_ms_per_mb=2.56,
                cost_some_per_mb=1.28,
            ),
        ),
        lambda: [_proc()],
        STEPS,
        **COMMON,
    )
    assert with_base.swap_in_page_kb == ()
    assert with_base.swap_in_fault_kb_per_step == ()
    assert with_base.swap_in_decompress_ms_per_mb == ()
    assert with_base.swap_in_cost_some_per_mb == ()
    base_row = with_base.rows[0]
    assert base_row.swap_in_page_kb == 8
    assert base_row.swap_in_fault_kb_per_step == 120
    assert base_row.swap_in_decompress_ms_per_mb == 2.56
    assert base_row.swap_in_cost_some_per_mb == 1.28
    # 快照字段可作为 find 键（未扫描轴也能匹配 base 值）
    assert (
        with_base.find(
            6.0, 2.5, swap_in_page_kb=8, swap_in_fault_kb_per_step=120
        )
        is base_row
    )
    with pytest.raises(KeyError):
        with_base.find(6.0, 2.5, swap_in_page_kb=4)


# ---------------------------------------------------------------------------
# 7. 网格 A 上的 pareto / score
# ---------------------------------------------------------------------------


def test_cost_benefit_pareto_score_on_swap_in_grid():
    report = _run_a()
    p1, p2, p3, p4 = report.rows
    # 默认指标 (peak_some, backpressure_compress_ms, kills)：
    #   p1 (25.93, 3.906, 0) 支配 p3 (33.418, ...) / p4 (33.918, ...)；p2 与 p1 同向量去重
    assert report.pareto() == [p1]
    # 收益侧 swapped_kb 越大越好：p1 峰值最低但换出最少、p3 换出最多但峰值更高 → 前沿 [p1, p3]（p4 被 p3 支配）
    assert report.pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",)) == [
        p1,
        p3,
    ]
    # 换入指标：swap_in_kb 越大越好时 p1（不换入，0 页 0 耗时）与 p3 / p4（200 kB / 50 页 / 1.0 ms）互不支配
    assert report.pareto(
        ("swap_in_kb", "swap_in_pages", "swap_in_ms"), maximize=("swap_in_kb",)
    ) == [p1, p3]
    # 只看代价侧的换入指标：p1 / p2 (0, 0) 支配 p3 / p4 (1, 1)
    assert report.pareto(("swap_in_steps", "swap_in_ms")) == [p1]
    # 单指标 swapped_kb 越大越好：p3 最大（p4 同向量去重）
    assert report.pareto(("swapped_kb",), maximize=("swapped_kb",)) == [p3]

    # score：swapped_kb 极差 200（1 200..1 400）、compress_ms 极差 0.977（5.859..6.836）
    ranked = report.score({"swapped_kb": 1.0, "compress_ms": 1.0})
    assert [(r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb, s) for r, s in ranked] == [
        (0, 0.0, 0.0),
        (0, 2.56, 0.0),
        (200, 0.0, 2.0),
        (200, 2.56, 2.0),
    ]
    # 收益方向反过来：换出越多越好 → p3 / p4 得 0.0，p1 / p2 得 1.0
    ranked_max = report.score({"swapped_kb": 1.0}, maximize=("swapped_kb",))
    assert [(r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb, s) for r, s in ranked_max] == [
        (200, 0.0, 0.0),
        (200, 2.56, 0.0),
        (0, 0.0, 1.0),
        (0, 2.56, 1.0),
    ]
    # 换入页数 + 恒定指标（kills 全 0 → 归一 0.0）
    ranked_pages = report.score({"swap_in_pages": 1.0, "kills": 5.0})
    assert [s for _, s in ranked_pages] == [0.0, 0.0, 1.0, 1.0]
    # 换入 some 代价：只有 p4 为 0.5，其余 0.0 → 稳定排序 p1 / p2 / p3 得 0.0、p4 得 1.0
    ranked_cost = report.score({"swap_in_cost_some": 1.0})
    assert [
        (r.swap_in_fault_kb_per_step, r.swap_in_cost_some_per_mb, s)
        for r, s in ranked_cost
    ] == [(0, 0.0, 0.0), (0, 2.56, 0.0), (200, 0.0, 0.0), (200, 2.56, 1.0)]
    # 只看 peak_some：极差 7.988（25.93..33.918），(33.418 − 25.93) / 7.988 = 0.937406
    ranked_peak = report.score({"peak_some": 1.0})
    assert [s for _, s in ranked_peak] == [0.0, 0.0, 0.937406, 1.0]
    assert ranked_peak[-1][0] is p4

    # 校验沿用 whatif_query：空权重 / maximize 越界 / 未知指标
    with pytest.raises(ValueError, match="weights 不能为空"):
        report.score({})
    with pytest.raises(ValueError, match="maximize"):
        report.score({"swapped_kb": 1.0}, maximize=("peak_some",))
    with pytest.raises(ValueError, match="未知的 CostBenefitRow 指标"):
        report.score({"bogus": 1.0})


# ---------------------------------------------------------------------------
# 8. 确定性
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_axes_scan_is_deterministic():
    first = _run_a()
    second = _run_a()
    assert first.rows == second.rows
    assert first.grid.points == second.grid.points
    b1 = _run_b()
    b2 = _run_b()
    assert b1.rows == b2.rows
    assert b1.grid.points == b2.grid.points
