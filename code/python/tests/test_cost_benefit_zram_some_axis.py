"""`cost_benefit` 第 15 轴 `zram_compress.some_per_compress_ms` + `zram_compress_cost_some` 行指标（knowledge/12 第 7.22 节）。

覆盖（全部手算，无外部依赖）：
- 常量与行默认值：`OPTIONAL_AXES` 末尾新增 `zram_compress_some_per_compress_ms`（15 项）、
  `COST_METRICS` 末尾新增 `zram_compress_cost_some`（9 项）、`CostBenefitRow` 新字段默认 0.0；
- 校验：空取值序列报 `zram_compress_some_per_compress_ms 不能为空`；`base.zram_compress is None` 时
  `run_grid` 抛 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`；负数值被包成
  `参数组合 {...} 非法: some_per_compress_ms 不能为负`（`__cause__` 为 ValueError）；`cost_benefit` 要求
  `psi_backpressure` / `swap_cost` 非 None，它们本身要求 `psi`，因此缺 psi 的 base 在构造期就被
  `非法: psi_backpressure 需要同时启用 psi` 拦住（zram 轴的 psi 前提与之同源）；
- 走查 BJ（走查 BG 5 点经 `cost_benefit` 回放：k ∈ (0.0, 4.0, 16.0, 17.0, 32.0)、mem_total 4 000、1 步）：
  `zram_compress_cost_some = [0.0, 9.0, 36.0, 38.25, 72.0]`、`peak_some = [2.0, 11.0, 38.0, 40.25, 74.0]`、
  `kills = [0, 0, 0, 0, 1]`、`zram_used_kb = [200, 200, 200, 200, 0]`、`zram_peak_kb = [200]×5`、
  `swapped_kb = [300]×5`、`zram_compress_ms = [2.25]×5`，其余收益 / 代价 / 换入 / 热度字段恒默认；
- 走查 BK（走查 BD 两步骤底座经 `cost_benefit` 回放：k ∈ (0.0, 4.0, 17.0)、mem_total 20 000、swap_in 预算 100）：
  `zram_compress_cost_some = [0.0, 12.06, 51.255]`、`peak_some = [4.0, 16.06, 55.255]`，
  账本与系数无关（swapped 402 / zram_used 202 / zram_identical 3.015 / swap_in 100 / 25 页 / min_free 500 / kills 0）；
- 走查 BL（走查 BH 反压回路经 `cost_benefit` 回放：some_threshold 10.0 / 余量 100 / k ∈ (0.0, 4.0)）：
  k=4 `peak_some=25.06 / swapped_kb=702 / backpressure_swapped_kb=300 / backpressure_steps=1 /
  zram_compress_ms=5.265 / zram_compress_cost_some=21.06 / zram_used_kb=zram_peak_kb=402`；
  k=0 反压永不触发（peak_some 4.0 / swapped 402 / zram_used 202 / backpressure_steps 0 / cost_some 0.0）；
- `find`（新轴关键字唯一定位 / 只给两轴匹配 5 行提示补全含新轴 / 无匹配 KeyError）、
  `pareto`（默认只剩 rows[0]；`("zram_compress_cost_some", "zram_used_kb")` 得 `[rows[0], rows[4]]`——
  k=32 被 kill 后 zram 清空反而「看起来更省 zram」，加 `kills` 才消掉这个假收益）、
  `score`（`{"zram_compress_cost_some": 1.0}` 排名 0.0 / 0.125 / 0.5 / 0.53125 / 1.0；加 `kills` 末位 2.0；
  `maximize` 反转 0.0 / 0.46875 / 0.5 / 0.875 / 1.0；轴快照也是数值指标）；
- 未扫该轴：`base.zram_compress is None` 时快照与指标均取 0.0；base 系数 4.0 时快照取 base（4.0）、
  c=1.0 一步 `zram_compress_ms=0.75 → cost_some=3.0 → peak_some=5.0`、`report` 轴元组为 `()`、
  `find` 可按行快照定位；
- 走查 BM（`zram_compress.compress_ms_per_mb × zram_compress.some_per_compress_ms` 2×2 = 4 点）：
  新轴接在 zram 块最内层（compress 在外、some 在内），`zram_compress_ms = [1.5, 1.5, 2.25, 2.25]`、
  `zram_compress_cost_some = [0.0, 6.0, 0.0, 9.0]`、`peak_some = [2.0, 8.0, 2.0, 11.0]`、
  `swapped_kb = [300]×4`、`zram_used_kb = [200]×4`、`kills = [0]×4`，`pivot_n` 四格 0.0 / 6.0 / 0.0 / 9.0、
  `marginal` `{0.0: 0.0, 4.0: 7.5}`、`pareto` 与 `maximize` 反转、两次扫描逐字段一致。
"""
from dataclasses import fields, replace

import pytest

from sysperf.cost_benefit import (
    COST_METRICS,
    OPTIONAL_AXES,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.swapin import SwapInConfig
from sysperf.zram_compress import ZramCompressConfig

# 典型系数（教学取值，同 7.19 / 7.21 节）：压缩 5.12 / 不可压缩 10.24 / 解压 5.12 / 拷贝 0.512 ms/MB
BASE_ZC = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)

# cost_benefit 固定两轴（阈值 100.0 永不触发反压、换出代价系数 0.0）+ 走查 BG / BD 的 free=400
BJ_COMMON = dict(some_thresholds=(100.0,), swap_cost_some_per_mb=(0.0,), free_kb=400)
BJ_K = (0.0, 4.0, 16.0, 17.0, 32.0)


def _zc(some_per_compress_ms: float = 0.0, **overrides) -> ZramCompressConfig:
    kwargs = dict(BASE_ZC)
    kwargs.update(overrides)
    return ZramCompressConfig(some_per_compress_ms=some_per_compress_ms, **kwargs)


def _cfg(
    k: float = 0.0,
    *,
    mem_total_kb: int = 4_000,
    psi: bool = True,
    psi_backpressure: PsiBackpressureConfig | None = None,
    swap_cost: SwapCostConfig | None = None,
    swap_in: SwapInConfig | None = None,
) -> SimConfig:
    """cost_benefit 底座：low 500 / min 300 / zram 2 000 / ratio 3.0；默认反压阈值 100（不触发）、代价系数全 0。"""
    bp = (
        psi_backpressure
        if psi_backpressure is not None
        else PsiBackpressureConfig(some_threshold=100.0, full_threshold=100.0, target_margin_kb=0)
    )
    sc = (
        swap_cost
        if swap_cost is not None
        else SwapCostConfig(swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0, scope=SCOPE_ALL)
    )
    return SimConfig(
        mem_total_kb=mem_total_kb,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig() if psi else None,
        psi_backpressure=bp,
        swap_cost=sc,
        swap_total_kb=0,
        swap_in=swap_in,
        zram_compress=_zc(k),
    )


def _proc(compressibility: float = 0.5) -> SimProcess:
    """走查 AB / BD 的单进程：pid 100、adj 900、anon 900、c 默认 0.5（半不可压缩）。"""
    return SimProcess(
        "com.example.mid",
        100,
        900,
        anon_kb=900,
        file_kb=0,
        state=CACHED,
        compressibility=compressibility,
    )


def _bd_cfg(k: float = 0.0, bp: PsiBackpressureConfig | None = None) -> SimConfig:
    """走查 BD 底座：mem 20 000 + swap_in 预算 100（换入 100 kB、页 4 kB、无解压 / 代价系数）。"""
    return _cfg(
        k,
        mem_total_kb=20_000,
        psi_backpressure=bp,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0
        ),
    )


TWO_STEPS = [(0, 0), (1_000, 0)]


# ---------------------------------------------------------------------------
# 1. 常量 / 行默认值
# ---------------------------------------------------------------------------


def test_constants_and_row_defaults_for_some_axis():
    assert len(OPTIONAL_AXES) == 15
    assert OPTIONAL_AXES[-1] == "zram_compress_some_per_compress_ms"
    assert OPTIONAL_AXES.count("zram_compress_some_per_compress_ms") == 1
    assert len(COST_METRICS) == 9
    assert COST_METRICS[-1] == "zram_compress_cost_some"

    row_fields = {f.name for f in fields(CostBenefitRow)}
    assert "zram_compress_cost_some" in row_fields
    assert "zram_compress_some_per_compress_ms" in row_fields
    row = CostBenefitRow(
        some_threshold=100.0,
        swap_cost_some_per_mb=0.0,
        peak_some=0.0,
        swapped_kb=0,
        backpressure_swapped_kb=0,
        reclaimed_file_kb=0,
        compress_ms=0.0,
        backpressure_compress_ms=0.0,
        kills=0,
        backpressure_steps=0,
    )
    assert row.zram_compress_cost_some == 0.0
    assert row.zram_compress_some_per_compress_ms == 0.0


# ---------------------------------------------------------------------------
# 2. 校验：空序列 / 缺 base.zram_compress / 非法负值 / 缺 psi 被更早前提拦住
# ---------------------------------------------------------------------------


def test_validation_empty_prerequisite_and_wrapped_errors():
    base = _cfg(0.0, mem_total_kb=4_000)
    with pytest.raises(ValueError, match="zram_compress_some_per_compress_ms 不能为空"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], [(0, 0)], zram_compress_some_per_compress_ms=(), **BJ_COMMON
        )

    plain = replace(base, zram_compress=None)
    with pytest.raises(
        ValueError,
        match=r"zram_compress\.\* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）",
    ):
        run_cost_benefit_scan(
            plain,
            lambda: [_proc()],
            [(0, 0)],
            zram_compress_some_per_compress_ms=(0.0, 4.0),
            **BJ_COMMON,
        )

    # 负数值由 MemorySimulator 校验、run_grid 包成「参数组合 {...} 非法: ...」
    with pytest.raises(ValueError) as ei:
        run_cost_benefit_scan(
            base,
            lambda: [_proc()],
            [(0, 0)],
            zram_compress_some_per_compress_ms=(-1.0,),
            **BJ_COMMON,
        )
    msg = str(ei.value)
    assert "非法: some_per_compress_ms 不能为负" in msg
    assert "zram_compress.some_per_compress_ms=-1.0" in msg
    assert isinstance(ei.value.__cause__, ValueError)

    # cost_benefit 要求 psi_backpressure / swap_cost 非 None，而它们构造时本身就要求 psi：
    # 缺 psi 的 base 先被 psi_backpressure 的前提拦住（zram 反馈系数的 psi 前提与之同源，见 7.21 / 7.24 测试）
    no_psi = replace(base, psi=None)
    with pytest.raises(ValueError, match="非法: psi_backpressure 需要同时启用 psi"):
        run_cost_benefit_scan(
            no_psi,
            lambda: [_proc()],
            [(0, 0)],
            zram_compress_some_per_compress_ms=(0.0, 4.0),
            **BJ_COMMON,
        )


# ---------------------------------------------------------------------------
# 3. 走查 BJ：BG 5 点经 cost_benefit 回放（mem_total 4 000、1 步、free 400）
# ---------------------------------------------------------------------------


def _run_bj():
    return run_cost_benefit_scan(
        _cfg(0.0, mem_total_kb=4_000),
        lambda: [_proc()],
        [(0, 0)],
        zram_compress_some_per_compress_ms=BJ_K,
        **BJ_COMMON,
    )


def test_walkthrough_bj_cost_benefit_some_axis_five_points():
    report = _run_bj()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.some_per_compress_ms",
    )
    assert len(report.rows) == 5
    assert report.some_thresholds == (100.0,)
    assert report.swap_cost_some_per_mb == (0.0,)
    assert report.zram_compress_some_per_compress_ms == BJ_K
    # 其余可选轴都未扫：报告轴元组为 ()
    assert report.target_margin_kb == ()
    assert report.zram_limit_kb == ()
    assert report.compress_ratio == ()
    assert report.swap_in_page_kb == ()
    assert report.swap_in_heat_decay == ()
    assert report.zram_compress_order == ()
    assert report.zram_compress_compress_ms_per_mb == ()
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.zram_compress_decompress_ms_per_mb == ()
    assert report.zram_compress_copy_ms_per_mb == ()

    rows = report.rows
    assert [r.zram_compress_some_per_compress_ms for r in rows] == [0.0, 4.0, 16.0, 17.0, 32.0]
    assert [r.zram_compress_cost_some for r in rows] == [0.0, 9.0, 36.0, 38.25, 72.0]
    assert [r.peak_some for r in rows] == [2.0, 11.0, 38.0, 40.25, 74.0]
    assert [r.kills for r in rows] == [0, 0, 0, 0, 1]
    assert report.grid.values("zram_compress_cost_some") == [0.0, 9.0, 36.0, 38.25, 72.0]
    assert report.grid.values("zram_used_kb") == [200, 200, 200, 200, 0]
    assert report.grid.values("psi_some_avg10") == [2.0, 11.0, 38.0, 40.25, 29.6]
    assert report.grid.values("min_free_kb") == [500, 500, 500, 500, 1_300]
    assert [p.kill_steps for p in report.grid.points] == [(), (), (), (), (1,)]

    for row in rows:
        assert row.some_threshold == 100.0 and row.swap_cost_some_per_mb == 0.0
        # 账本与系数无关：单步 kswapd 换出 300（zram 200、free 500）、线性 swap_cost 系数全 0
        assert row.swapped_kb == 300 and row.reclaimed_file_kb == 0
        assert row.backpressure_swapped_kb == 0 and row.backpressure_steps == 0
        assert row.compress_ms == 0.0 and row.backpressure_compress_ms == 0.0
        assert row.zram_compress_ms == 2.25 and row.zram_decompress_ms == 0.0
        assert row.zram_peak_kb == 200
        assert row.target_margin_kb == 0
        assert row.zram_limit_kb == 2_000 and row.compress_ratio == 3.0
        # 未扫 zram 轴快照取 base（5.12 / 10.24 / 5.12 / 0.512 / "adj"）
        assert row.zram_compress_order == "adj"
        assert row.zram_compress_compress_ms_per_mb == 5.12
        assert row.zram_compress_incompressible_ms_per_mb == 10.24
        assert row.zram_compress_decompress_ms_per_mb == 5.12
        assert row.zram_compress_copy_ms_per_mb == 0.512
        # 未启用 swap_in / 热度模式：换入侧与热度侧取默认值
        assert row.swap_in_kb == 0 and row.swap_in_pages == 0 and row.swap_in_ms == 0.0
        assert row.swap_in_cost_some == 0.0 and row.swap_in_steps == 0
        assert row.swap_in_page_kb == 4 and row.swap_in_fault_kb_per_step == 0
        assert row.swap_in_decompress_ms_per_mb == 0.0 and row.swap_in_cost_some_per_mb == 0.0
        assert row.swap_in_heat_peak == 0.0
        assert row.swap_in_heat_decay == 0.5 and row.swap_in_heat_fault_rate == 0.5

    assert report == _run_bj()  # 两次扫描逐字段一致（确定性）


# ---------------------------------------------------------------------------
# 4. 走查 BK：BD 两步骤经 cost_benefit 回放（k ∈ 0.0 / 4.0 / 17.0）
# ---------------------------------------------------------------------------


def _run_bk():
    return run_cost_benefit_scan(
        _bd_cfg(0.0),
        lambda: [_proc(0.5)],
        TWO_STEPS,
        zram_compress_some_per_compress_ms=(0.0, 4.0, 17.0),
        **BJ_COMMON,
    )


def test_walkthrough_bk_two_step_some_axis_rows():
    report = _run_bk()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.some_per_compress_ms",
    )
    assert len(report.rows) == 3
    assert report.zram_compress_some_per_compress_ms == (0.0, 4.0, 17.0)

    rows = report.rows
    # 步 1：换出 300 → compress 2.25 → 代价 2.25k；步 2：换入 100（解压 0.275）再换出 102（compress 0.765
    # → 代价 round(0.765k, 3)）→ observe 后再叠加；k=0 / 4 即走查 BD（4.0 / 16.06），k=17 → 40.25 / 55.255
    assert [r.zram_compress_cost_some for r in rows] == [0.0, 12.06, 51.255]
    assert [r.peak_some for r in rows] == [4.0, 16.06, 55.255]
    assert report.grid.values("zram_compress_cost_some") == [0.0, 12.06, 51.255]
    assert report.grid.values("psi_peak_some_avg10") == [4.0, 16.06, 55.255]

    for row in rows:
        # 账本与系数无关（走查 BD / 走查 AB 同一本账）
        assert row.swapped_kb == 402 and row.zram_used_kb == 202 and row.zram_peak_kb == 202
        assert row.zram_compress_ms == 3.015 and row.zram_decompress_ms == 0.275
        assert row.swap_in_kb == 100 and row.swap_in_pages == 25 and row.swap_in_steps == 1
        assert row.swap_in_ms == 0.0 and row.swap_in_cost_some == 0.0
        assert row.kills == 0 and row.backpressure_steps == 0
        assert row.compress_ms == 0.0 and row.backpressure_compress_ms == 0.0
    assert report.grid.values("min_free_kb") == [500, 500, 500]
    assert report.grid.values("kills") == [0, 0, 0]
    assert report.grid.values("swapped_kb") == [402, 402, 402]
    assert [r.zram_compress_some_per_compress_ms for r in rows] == [0.0, 4.0, 17.0]
    assert report == _run_bk()


# ---------------------------------------------------------------------------
# 5. 走查 BL：BH 反压回路经 cost_benefit 回放（some_threshold 10.0 / 余量 100）
# ---------------------------------------------------------------------------


def _run_bl():
    bp = PsiBackpressureConfig(some_threshold=10.0, full_threshold=100.0, target_margin_kb=100)
    return run_cost_benefit_scan(
        _bd_cfg(0.0, bp),
        lambda: [_proc(0.5)],
        TWO_STEPS,
        some_thresholds=(10.0,),
        swap_cost_some_per_mb=(0.0,),
        zram_compress_some_per_compress_ms=(0.0, 4.0),
        free_kb=400,
    )


def test_walkthrough_bl_backpressure_loop_rows():
    report = _run_bl()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.some_per_compress_ms",
    )
    assert len(report.rows) == 2
    k0, k4 = report.rows
    assert report.zram_compress_some_per_compress_ms == (0.0, 4.0)

    # k=4（走查 BH）：步 2 observe 13.0 ≥ 10.0 → 反压再换出 300 → 本步 compress 3.015 → 代价 12.06 → some 25.06
    assert k4.zram_compress_some_per_compress_ms == 4.0
    assert k4.peak_some == 25.06
    assert k4.swapped_kb == 702 and k4.backpressure_swapped_kb == 300
    assert k4.backpressure_steps == 1
    assert k4.zram_used_kb == 402 and k4.zram_peak_kb == 402
    assert k4.zram_compress_ms == 5.265 and k4.zram_decompress_ms == 0.275
    assert k4.zram_compress_cost_some == 21.06
    assert k4.compress_ms == 0.0 and k4.backpressure_compress_ms == 0.0
    assert k4.target_margin_kb == 100
    assert k4.swap_in_kb == 100 and k4.swap_in_pages == 25 and k4.swap_in_steps == 1
    assert k4.reclaimed_file_kb == 0 and k4.kills == 0

    # k=0 对照：some 只到 4.0 < 10.0 → 反压永不触发 → 少换出 300、zram 峰值 202
    assert k0.zram_compress_some_per_compress_ms == 0.0
    assert k0.peak_some == 4.0
    assert k0.swapped_kb == 402 and k0.backpressure_swapped_kb == 0
    assert k0.backpressure_steps == 0
    assert k0.zram_used_kb == 202 and k0.zram_peak_kb == 202
    assert k0.zram_compress_ms == 3.015
    assert k0.zram_compress_cost_some == 0.0
    assert k0.target_margin_kb == 100
    assert k0.swap_in_kb == 100 and k0.swap_in_pages == 25
    assert k0.kills == 0

    assert report.grid.values("min_free_kb") == [500, 500]
    assert report.grid.values("backpressure_steps") == [0, 1]
    assert report.grid.values("zram_compress_cost_some") == [0.0, 21.06]
    assert report == _run_bl()


# ---------------------------------------------------------------------------
# 6. find / pareto / score：新轴关键字与「kill 清空 zram」的假收益陷阱
# ---------------------------------------------------------------------------


def test_find_pareto_score_with_some_axis():
    report = _run_bj()
    rows = report.rows

    # 新轴关键字唯一定位（5 个取值互不相同）
    for k, row in zip(BJ_K, rows):
        assert report.find(100.0, 0.0, zram_compress_some_per_compress_ms=k) is row
    # 与其它 zram 轴快照组合也唯一（未扫轴取 base）
    assert (
        report.find(
            100.0,
            0.0,
            zram_compress_order="adj",
            zram_compress_compress_ms_per_mb=5.12,
            zram_compress_some_per_compress_ms=0.0,
        )
        is rows[0]
    )
    # 只给两轴 → 匹配 5 行，报歧义并提示补全 OPTIONAL_AXES 里未给的轴（含新轴）
    with pytest.raises(ValueError, match="匹配到 5 个点") as ei:
        report.find(100.0, 0.0)
    msg = str(ei.value)
    assert "请补全其余轴" in msg
    assert "zram_compress_some_per_compress_ms" in msg
    # 未扫到的取值 → KeyError
    with pytest.raises(KeyError):
        report.find(100.0, 0.0, zram_compress_some_per_compress_ms=1.0)

    # 默认帕累托指标（peak_some / backpressure_compress_ms / kills）：rows[0] 支配全部
    assert report.pareto() == [rows[0]]
    # 只按 (cost_some, zram_used) 都越小越好 → rows[0] (0.0, 200) 与 rows[4] (72.0, 0) 进前沿：
    # k=32 因为 psi_critical 杀进程、zram 被清空，zram_used 反而「更好」——这是假收益
    assert report.pareto(("zram_compress_cost_some", "zram_used_kb")) == [rows[0], rows[4]]
    # 把 kills 加进指标后假收益被消掉（rows[0] (0.0, 0) 支配全部）
    assert report.pareto(("zram_compress_cost_some", "kills")) == [rows[0]]

    # score：min–max 归一化（min 0.0 / max 72.0）
    scored = report.score({"zram_compress_cost_some": 1.0})
    assert [(r.zram_compress_some_per_compress_ms, s) for r, s in scored] == [
        (0.0, 0.0),
        (4.0, 0.125),
        (16.0, 0.5),
        (17.0, 0.53125),
        (32.0, 1.0),
    ]
    # 同时惩罚 kill：k=32 变成 1.0 + 1.0 = 2.0，其余不变
    scored2 = report.score({"zram_compress_cost_some": 1.0, "kills": 1.0})
    assert [(r.zram_compress_some_per_compress_ms, s) for r, s in scored2] == [
        (0.0, 0.0),
        (4.0, 0.125),
        (16.0, 0.5),
        (17.0, 0.53125),
        (32.0, 2.0),
    ]
    # maximize 反转：系数越大归一化得分越低（k=32 0.0、k=17 0.46875、k=16 0.5、k=4 0.875、k=0 1.0）
    scored_max = report.score({"zram_compress_cost_some": 1.0}, maximize=("zram_compress_cost_some",))
    assert [(r.zram_compress_some_per_compress_ms, s) for r, s in scored_max] == [
        (32.0, 0.0),
        (17.0, 0.46875),
        (16.0, 0.5),
        (4.0, 0.875),
        (0.0, 1.0),
    ]
    # 轴快照同样是数值指标（按系数轴本身评分）
    scored_axis = report.score({"zram_compress_some_per_compress_ms": 1.0})
    assert [s for _, s in scored_axis] == [0.0, 0.125, 0.5, 0.53125, 1.0]
    # maximize 含未参与加权的指标 → ValueError
    with pytest.raises(ValueError):
        report.score({"zram_compress_cost_some": 1.0}, maximize=("kills",))


# ---------------------------------------------------------------------------
# 7. 未扫该轴：行快照 / 指标回退 base 或默认值
# ---------------------------------------------------------------------------


def test_unscanned_some_axis_snapshot_fallback():
    # (a) base 无 zram_compress：快照与指标均为 0.0，两个耗时键 0.0；
    #     经典口径 c=1.0：free 400 → kswapd，need 100 → x=150 / cost=50 → free 500
    plain = replace(_cfg(0.0, mem_total_kb=20_000), zram_compress=None)
    rep = run_cost_benefit_scan(plain, lambda: [_proc(1.0)], [(0, 0)], **BJ_COMMON)
    assert len(rep) == 1
    row = rep.rows[0]
    assert row.zram_compress_some_per_compress_ms == 0.0
    assert row.zram_compress_cost_some == 0.0
    assert row.zram_compress_ms == 0.0 and row.zram_decompress_ms == 0.0
    assert row.swapped_kb == 150 and row.zram_used_kb == 50 and row.zram_peak_kb == 50
    assert row.peak_some == 2.0 and row.kills == 0
    assert rep.zram_compress_some_per_compress_ms == ()

    # (b) base 设了 some_per_compress_ms=4.0 但本轮不扫该轴：快照取 base（4.0），
    #     c=1.0 一步：x=150 → compress 0.75 → cost_some 3.0 → observe 2.0 + 3.0 = 5.0
    with_base = _cfg(4.0, mem_total_kb=20_000)
    rep2 = run_cost_benefit_scan(with_base, lambda: [_proc(1.0)], [(0, 0)], **BJ_COMMON)
    assert len(rep2) == 1
    row2 = rep2.rows[0]
    assert rep2.zram_compress_some_per_compress_ms == ()
    assert row2.zram_compress_some_per_compress_ms == 4.0
    assert row2.zram_compress_cost_some == 3.0
    assert row2.zram_compress_ms == 0.75 and row2.zram_decompress_ms == 0.0
    assert row2.swapped_kb == 150 and row2.zram_used_kb == 50
    assert row2.peak_some == 5.0 and row2.kills == 0
    # find 仍可按行快照定位这一行
    assert rep2.find(100.0, 0.0, zram_compress_some_per_compress_ms=4.0) == row2


# ---------------------------------------------------------------------------
# 8. 走查 BM：compress_ms_per_mb × some_per_compress_ms 2×2（新轴在最内层）
# ---------------------------------------------------------------------------


def _run_bm():
    return run_cost_benefit_scan(
        _cfg(0.0, mem_total_kb=4_000),
        lambda: [_proc(0.5)],
        [(0, 0)],
        zram_compress_compress_ms_per_mb=(0.0, 5.12),
        zram_compress_some_per_compress_ms=(0.0, 4.0),
        **BJ_COMMON,
    )


def test_walkthrough_bm_compress_x_some_two_by_two():
    report = _run_bm()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.compress_ms_per_mb",
        "zram_compress.some_per_compress_ms",
    )
    assert len(report.rows) == 4
    assert report.zram_compress_compress_ms_per_mb == (0.0, 5.12)
    assert report.zram_compress_some_per_compress_ms == (0.0, 4.0)
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.zram_compress_copy_ms_per_mb == ()

    rows = report.rows
    # c=0.5 换出 300（150 可压缩 + 150 不可压缩，h 取 base 10.24）：
    #   b=0.0 → compress = 150×10.24/1024 = 1.5；b=5.12 → (150×5.12 + 150×10.24)/1024 = 2.25
    #   代价 = round(compress × k, 3)：0.0 / 6.0 / 0.0 / 9.0；some = 2.0 + 代价：2.0 / 8.0 / 2.0 / 11.0
    assert [(r.zram_compress_compress_ms_per_mb, r.zram_compress_some_per_compress_ms) for r in rows] == [
        (0.0, 0.0),
        (0.0, 4.0),
        (5.12, 0.0),
        (5.12, 4.0),
    ]
    assert report.grid.values("zram_compress_ms") == [1.5, 1.5, 2.25, 2.25]
    assert report.grid.values("zram_compress_cost_some") == [0.0, 6.0, 0.0, 9.0]
    assert report.grid.values("psi_peak_some_avg10") == [2.0, 8.0, 2.0, 11.0]
    assert report.grid.values("swapped_kb") == [300] * 4
    assert report.grid.values("zram_used_kb") == [200] * 4
    assert report.grid.values("zram_peak_kb") == [200] * 4
    assert report.grid.values("kills") == [0] * 4
    assert [r.peak_some for r in rows] == [2.0, 8.0, 2.0, 11.0]
    assert [r.zram_decompress_ms for r in rows] == [0.0] * 4
    assert [r.zram_compress_order for r in rows] == ["adj"] * 4

    # 交叉表：compress 轴（外）× some 轴（内）
    assert report.grid.pivot_n(
        ["zram_compress.compress_ms_per_mb", "zram_compress.some_per_compress_ms"],
        "zram_compress_cost_some",
    ) == {
        (0.0, 0.0): 0.0,
        (0.0, 4.0): 6.0,
        (5.12, 0.0): 0.0,
        (5.12, 4.0): 9.0,
    }
    assert report.grid.marginal("zram_compress.some_per_compress_ms", "zram_compress_cost_some") == {
        0.0: 0.0,
        4.0: 7.5,
    }
    assert report.grid.marginal("zram_compress.compress_ms_per_mb", "zram_compress_cost_some") == {
        0.0: 3.0,
        5.12: 4.5,
    }
    # find：两个 zram 轴关键字组合唯一
    assert (
        report.find(
            100.0,
            0.0,
            zram_compress_compress_ms_per_mb=5.12,
            zram_compress_some_per_compress_ms=4.0,
        )
        is rows[3]
    )
    # 代价-耗时帕累托：都越小越好 → rows[0] 支配全部；把耗时改成越大越好 → rows[2]（b=5.12、k=0）
    assert report.pareto(("zram_compress_cost_some", "zram_compress_ms")) == [rows[0]]
    assert report.pareto(
        ("zram_compress_cost_some", "zram_compress_ms"), maximize=("zram_compress_ms",)
    ) == [rows[2]]
    assert report == _run_bm()
