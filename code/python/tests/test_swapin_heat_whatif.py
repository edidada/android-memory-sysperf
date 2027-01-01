"""访问事件流 + `swap_in_heat.*` 接入 what-if / 代价-收益轴测试（knowledge/12 7.18 节）。

覆盖：
- 轴名归一 / 字段集合（`swap_in_heat.decay / fault_rate`，与 `swap_in.` / `swap_cost.` / `sim.` 不冲突）；
- `make_config` / `run_grid` 前提：`swap_in_heat.*` 轴需要 `base.swap_in_heat` 非 None；`swap_in_heat`
  自身还需要 `base.swap_in` 非 None（由 `MemorySimulator` 校验、`run_grid` 包成 `参数组合 {...} 非法:`）；
- 走查 Z：`swap_in_heat.decay ∈ {0.5, 1.0}` × `swap_in_heat.fault_rate ∈ {0.25, 0.5}` 的 4 点 what-if 网格
  （三元组 steps 带访问事件：`(0, 0, [(100, 600)]) → (1 000, 0) → (2 000, 0, [(100, 150)])`），
  `swap_in_kb [215, 412, 262, 450]` / `swap_in_ms [1.075, 2.06, 1.31, 2.25]` / `zram_used_kb [193, 94, 169, 75]`，
  `marginal / pivot / pareto / score / find`；
- 三元组 steps 与逐次 `step(..., accesses=...)` 等价、`run()` / `run_grid()` 的步骤形状校验、无访问二元组
  步骤在热度模式下不换入（只衰减）；
- 走查 AA：`run_cost_benefit_scan` 的 2 个新可选轴 `swap_in_heat_decay / swap_in_heat_fault_rate` 4 点报告
  （行快照、`swap_in_heat_peak`、默认 `pareto()` 去重、`pareto(..., maximize=)`、`score`、`find`）；
- 校验（空序列、缺 `base.swap_in_heat`、非法 decay / fault_rate、缺 `base.swap_in`）与未扫轴快照回退。
"""
import pytest

from dataclasses import replace

from sysperf.cost_benefit import (
    OPTIONAL_AXES,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import (
    SIM_FIELDS,
    SWAP_IN_HEAT_FIELDS,
    canonical_axis_name,
    make_config,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.swapin import SwapInConfig
from sysperf.swapin_heat import SwapInHeatConfig

# ---------------------------------------------------------------------------
# 夹具：走查 Z / AA 的场景
#
# 进程：cached pid 100 adj 900，anon 700 / swapped 600 / zram 300（初始 zram 占用 300），free 1 000。
# steps：步 1 全量访问 600 → heat 1.0；步 2 无访问 → heat 只衰减（0.5 或 1.0）；步 3 访问 150。
# ---------------------------------------------------------------------------

Z_STEPS = [(0, 0, [(100, 600)]), (1_000, 0), (2_000, 0, [(100, 150)])]
Z_AXES = {
    "swap_in_heat.decay": (0.5, 1.0),
    "swap_in_heat.fault_rate": (0.25, 0.5),
}
EXPECTED_PARAMS = [
    {"swap_in_heat.decay": 0.5, "swap_in_heat.fault_rate": 0.25},
    {"swap_in_heat.decay": 0.5, "swap_in_heat.fault_rate": 0.5},
    {"swap_in_heat.decay": 1.0, "swap_in_heat.fault_rate": 0.25},
    {"swap_in_heat.decay": 1.0, "swap_in_heat.fault_rate": 0.5},
]
EXPECTED_IN_KB = [215, 412, 262, 450]
EXPECTED_PAGES = [55, 103, 66, 113]
EXPECTED_MS = [1.075, 2.06, 1.31, 2.25]
EXPECTED_ZRAM_USED = [193, 94, 169, 75]
EXPECTED_MIN_FREE = [892, 794, 869, 775]


def _z_cfg() -> SimConfig:
    """走查 Z 底配置：swap_in（解压 5.12 ms/MB、不计 some 代价）+ 热度默认 0.5 / 0.5。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        swap_total_kb=0,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=0,
            decompress_ms_per_mb=5.12,
            cost_some_per_mb=0.0,
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )


def _z_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached",
        100,
        900,
        anon_kb=700,
        file_kb=0,
        state=CACHED,
        swapped_kb=600,
        zram_kb=300,
    )


def _run_z():
    return run_grid(_z_cfg(), lambda: [_z_proc()], Z_STEPS, Z_AXES, free_kb=1_000)


def _aa_cfg() -> SimConfig:
    """走查 AA 底配置：走查 Z + PSI / 反压（阈值 100 不触发）/ 换出代价（系数 0）。"""
    return replace(
        _z_cfg(),
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=100.0, full_threshold=100.0, target_margin_kb=0
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0,
            compress_ms_per_mb=0.0,
            scope=SCOPE_ALL,
        ),
    )


def _run_aa():
    return run_cost_benefit_scan(
        _aa_cfg(),
        lambda: [_z_proc()],
        Z_STEPS,
        some_thresholds=(100.0,),
        swap_cost_some_per_mb=(0.0,),
        swap_in_heat_decay=(0.5, 1.0),
        swap_in_heat_fault_rate=(0.25, 0.5),
        free_kb=1_000,
    )


# ---------------------------------------------------------------------------
# 1. 轴名归一 / 字段集合
# ---------------------------------------------------------------------------


def test_swap_in_heat_axis_normalization_and_fields():
    assert normalize_axis("swap_in_heat.decay") == ("swap_in_heat", "decay")
    assert normalize_axis("swap_in_heat.fault_rate") == ("swap_in_heat", "fault_rate")
    assert canonical_axis_name("swap_in_heat.decay") == "swap_in_heat.decay"
    assert canonical_axis_name("swap_in_heat.fault_rate") == "swap_in_heat.fault_rate"
    assert SWAP_IN_HEAT_FIELDS == frozenset({"decay", "fault_rate"})
    for bad in (
        "swap_in_heat.nope",
        "swap_in_heat.page_kb",
        "swap_in_heat.",
    ):
        with pytest.raises(ValueError, match="SwapInHeatConfig"):
            normalize_axis(bad)
    # `swap_in_heat` 没有点号 → 不是任何已知前缀，落到「无法识别的轴名」（提示里含 swap_in_heat.<字段>）
    with pytest.raises(ValueError, match="无法识别的轴名") as exc_info:
        normalize_axis("swap_in_heat")
    assert "swap_in_heat.<字段>" in str(exc_info.value)
    # 嵌套配置不是 sim.* 标量轴
    assert "swap_in_heat" not in SIM_FIELDS
    # 与既有写法不冲突
    assert normalize_axis("swap_in.fault_kb_per_step") == ("swap_in", "fault_kb_per_step")
    assert normalize_axis("swap_cost.swap_cost_some_per_mb") == (
        "swap_cost",
        "swap_cost_some_per_mb",
    )
    assert normalize_axis("sim.zram_limit_kb") == ("sim", "zram_limit_kb")


# ---------------------------------------------------------------------------
# 2. make_config / run_grid：前提与替换语义
# ---------------------------------------------------------------------------


def test_make_config_swap_in_heat_axis_and_requires_base():
    base = _z_cfg()
    cfg = make_config(
        base,
        {"swap_in_heat.decay": 1.0, "swap_in_heat.fault_rate": 0.25},
    )
    assert cfg.swap_in_heat == SwapInHeatConfig(decay=1.0, fault_rate=0.25)
    # base 是 frozen，不被修改；swap_in 等其它配置保持引用
    assert base.swap_in_heat == SwapInHeatConfig(decay=0.5, fault_rate=0.5)
    assert cfg.swap_in is base.swap_in
    assert cfg.mem_total_kb == 20_000 and cfg.psi == base.psi

    # 与 sim.* / swap_in.* 轴混用
    mixed = make_config(
        base,
        {
            "swap_in_heat.decay": 0.25,
            "swap_in.decompress_ms_per_mb": 0.0,
            "sim.zram_limit_kb": 1_024,
        },
    )
    assert mixed.swap_in_heat == SwapInHeatConfig(decay=0.25, fault_rate=0.5)
    assert mixed.swap_in is not None and mixed.swap_in.decompress_ms_per_mb == 0.0
    assert mixed.zram_limit_kb == 1_024

    # 缺 base.swap_in_heat → ValueError
    no_heat = replace(base, swap_in_heat=None)
    with pytest.raises(ValueError, match="swap_in_heat"):
        make_config(no_heat, {"swap_in_heat.decay": 1.0})


def test_run_grid_swap_in_heat_axis_requires_base():
    with pytest.raises(ValueError, match="swap_in_heat"):
        run_grid(
            SimConfig(),
            lambda: [_z_proc()],
            Z_STEPS,
            {"swap_in_heat.decay": (0.5, 1.0)},
            free_kb=1_000,
        )
    # base 有 swap_in 但没 swap_in_heat → 同样要求 base.swap_in_heat
    no_heat = replace(_z_cfg(), swap_in_heat=None)
    with pytest.raises(ValueError, match="需要 base 配置已设置 swap_in_heat"):
        run_grid(
            no_heat,
            lambda: [_z_proc()],
            Z_STEPS,
            {"swap_in_heat.fault_rate": (0.25, 0.5)},
            free_kb=1_000,
        )
    # workspace 检查：前提不满足时不会调用 processes_factory
    calls = []
    with pytest.raises(ValueError, match="swap_in_heat"):
        run_grid(
            SimConfig(),
            lambda: calls.append(1) or [_z_proc()],
            Z_STEPS,
            {"swap_in_heat.decay": (0.5,)},
            free_kb=1_000,
        )
    assert calls == []
    # base 开了 swap_in_heat 却缺 swap_in → MemorySimulator 校验被包成「参数组合 {...} 非法」
    heat_only = replace(_z_cfg(), swap_in=None)
    with pytest.raises(ValueError, match="参数组合 .*非法: swap_in_heat 需要同时设置 SimConfig.swap_in"):
        run_grid(
            heat_only,
            lambda: [_z_proc()],
            Z_STEPS,
            {"swap_in_heat.decay": (0.5, 1.0)},
            free_kb=1_000,
        )


# ---------------------------------------------------------------------------
# 3. 走查 Z：4 点 what-if 网格（decay × fault_rate）
# ---------------------------------------------------------------------------


def test_walkthrough_z_swap_in_heat_whatif_grid_metrics():
    result = _run_z()
    assert result.axis_names == ("swap_in_heat.decay", "swap_in_heat.fault_rate")
    assert len(result) == 4
    assert [p.params for p in result.points] == EXPECTED_PARAMS
    summaries = [p.summary for p in result.points]
    # 步 1：全量访问 600 → heat 1.0（与 decay 无关）→ x = floor(600 × fault_rate) = 150 / 300（c = 75 / 150）
    # 步 2：无访问 → heat = decay × 1.0 = 0.5 / 1.0，不换入
    # 步 3：访问 150 → density = 150 / swapped（1/3 或 1/2）→ heat 0.583333 / 0.75 / 1.0 / 1.0
    #   → x = 65 / 112 / 112 / 150（被 orig_backed × fault_rate × heat 封顶，访问需求 150 只对 p4 生效）
    assert [s["swap_in_kb"] for s in summaries] == EXPECTED_IN_KB
    assert [s["swap_in_pages"] for s in summaries] == EXPECTED_PAGES
    assert [s["swap_in_ms"] for s in summaries] == EXPECTED_MS
    assert [s["swap_in_steps"] for s in summaries] == [2, 2, 2, 2]
    assert [s["swap_in_heat_mode"] for s in summaries] == [True, True, True, True]
    assert [s["swap_in_heat_peak"] for s in summaries] == [1.0, 1.0, 1.0, 1.0]
    assert [s["zram_used_kb"] for s in summaries] == EXPECTED_ZRAM_USED
    assert [s["zram_peak_kb"] for s in summaries] == [300, 300, 300, 300]
    assert [s["min_free_kb"] for s in summaries] == EXPECTED_MIN_FREE
    assert [s["swapped_kb"] for s in summaries] == [0, 0, 0, 0]
    assert [s["kills"] for s in summaries] == [0, 0, 0, 0]
    assert [s["ok_steps"] for s in summaries] == [3, 3, 3, 3]
    assert all(p.first_kill_step is None and p.kill_steps == () for p in result.points)
    # 汇总口径：换入量合计 / 页数 / 耗时 / 终态 zram
    assert result.values("swap_in_kb") == EXPECTED_IN_KB
    assert result.values("swap_in_ms") == EXPECTED_MS


def test_walkthrough_z_marginal_pivot_pareto_score_find():
    result = _run_z()
    assert result.marginal("swap_in_heat.decay", "swap_in_kb") == {0.5: 313.5, 1.0: 356.0}
    assert result.marginal("swap_in_heat.fault_rate", "swap_in_kb") == {0.25: 238.5, 0.5: 431.0}
    # 均值是未取整的浮点除法：(2.06 + 2.25) / 2 = 2.1550000000000002，用 approx 比较
    assert result.marginal("swap_in_heat.decay", "swap_in_ms") == pytest.approx(
        {0.5: 1.5675, 1.0: 1.78}
    )
    assert result.marginal("swap_in_heat.fault_rate", "swap_in_ms") == pytest.approx(
        {0.25: 1.1925, 0.5: 2.155}
    )
    assert result.pivot(
        "swap_in_heat.decay", "swap_in_heat.fault_rate", "swap_in_kb"
    ) == {
        (0.5, 0.25): 215.0,
        (0.5, 0.5): 412.0,
        (1.0, 0.25): 262.0,
        (1.0, 0.5): 450.0,
    }
    assert result.pivot("swap_in_heat.decay", "swap_in_heat.fault_rate", "swap_in_ms") == {
        (0.5, 0.25): 1.075,
        (0.5, 0.5): 2.06,
        (1.0, 0.25): 1.31,
        (1.0, 0.5): 2.25,
    }
    assert result.pivot(
        "swap_in_heat.decay", "swap_in_heat.fault_rate", "zram_used_kb"
    ) == {
        (0.5, 0.25): 193.0,
        (0.5, 0.5): 94.0,
        (1.0, 0.25): 169.0,
        (1.0, 0.5): 75.0,
    }
    # 默认（越小越好）两指标：p1 在换入量与耗时上都最小，支配其余三点
    assert [p.params for p in result.pareto(("swap_in_kb", "swap_in_ms"))] == [
        EXPECTED_PARAMS[0]
    ]
    # maximize 换入量：换了收益就得付解压耗时 → 四点全在前沿（单调权衡）
    assert [p.params for p in result.pareto(("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",))] == (
        EXPECTED_PARAMS
    )
    # score：swap_in_ms 与 swap_in_kb 严格线性（0.005 ms/kB）→ minimize 两指标时分数 = 2 × 归一化换入量
    ranked = result.score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})
    assert [(p.params["swap_in_heat.decay"], p.params["swap_in_heat.fault_rate"], s) for p, s in ranked] == [
        (0.5, 0.25, 0.0),
        (1.0, 0.25, 0.4),
        (0.5, 0.5, 1.676596),
        (1.0, 0.5, 2.0),
    ]
    # maximize 换入量：kb 收益与耗时代价是同一因子（严格线性）→ 归一化互补，四点得分并列 1.0（稳定排序保持网格顺序）
    ranked_max = result.score({"swap_in_kb": 1.0, "swap_in_ms": 1.0}, maximize=("swap_in_kb",))
    assert [(p.params["swap_in_heat.decay"], p.params["swap_in_heat.fault_rate"], s) for p, s in ranked_max] == [
        (0.5, 0.25, 1.0),
        (0.5, 0.5, 1.0),
        (1.0, 0.25, 1.0),
        (1.0, 0.5, 1.0),
    ]
    # find 支持规范轴名
    assert result.find({"swap_in_heat.decay": 1.0, "swap_in_heat.fault_rate": 0.25}) is result.points[2]


def test_walkthrough_z_matches_step_by_step_and_is_deterministic():
    result = _run_z()
    # 与逐个 MemorySimulator.step(..., accesses=...) 手工回放等价，终态热度对得上手算值
    finals = []
    for params in EXPECTED_PARAMS:
        cfg = make_config(_z_cfg(), params)
        sim = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
        sim.step(0, 0, accesses=[(100, 600)])
        sim.step(0, 1_000)
        sim.step(0, 2_000, accesses=[(100, 150)])
        finals.append(sim.heat_by_pid[100])
    assert finals == [0.583333, 0.75, 1.0, 1.0]
    p1 = result.find({"swap_in_heat.decay": 0.5, "swap_in_heat.fault_rate": 0.25})
    assert p1.summary["swap_in_kb"] == EXPECTED_IN_KB[0]
    # 两遍结果逐字段一致
    again = _run_z()
    assert [p.summary for p in again.points] == [p.summary for p in result.points]
    assert [p.params for p in again.points] == [p.params for p in result.points]


# ---------------------------------------------------------------------------
# 4. 三元组 steps：run() / run_grid() 形状校验与无访问二元组
# ---------------------------------------------------------------------------


def test_run_accepts_access_tuples_and_rejects_bad_step_shape():
    cfg = make_config(_z_cfg(), {"swap_in_heat.decay": 0.5, "swap_in_heat.fault_rate": 0.25})
    sim = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
    summary = sim.run(Z_STEPS)
    assert summary["swap_in_kb"] == EXPECTED_IN_KB[0]
    assert summary["swap_in_pages"] == EXPECTED_PAGES[0]
    assert summary["swap_in_ms"] == EXPECTED_MS[0]
    assert summary["swap_in_heat_peak"] == 1.0
    assert sim.heat_by_pid == {100: 0.583333}

    # accesses 可为生成器 / 元组，run 也能吃步骤生成器
    def _gen_steps():
        yield (0, 0, ((100, 600),))
        yield (1_000, 0)
        yield (2_000, 0, ((pid, kb) for pid, kb in [(100, 150)]))

    sim_gen = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
    assert sim_gen.run(_gen_steps())["swap_in_kb"] == EXPECTED_IN_KB[0]

    # 步骤长度不是 2 / 3 → ValueError，且不消耗任何步骤（history 为空）
    for bad in ([(0,)], [(0, 0, (), "extra")]):
        sim_bad = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
        with pytest.raises(ValueError, match="steps"):
            sim_bad.run(bad)
        assert sim_bad.history == []
        assert sim_bad.free_kb == 1_000

    # 全二元组步骤在热度模式下：无访问事件 → 不换入、热度只衰减（保持 0.0）
    sim_plain = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
    plain = sim_plain.run([(0, 0), (1_000, 0)])
    assert plain["swap_in_kb"] == 0 and plain["swap_in_steps"] == 0
    assert plain["swap_in_heat_mode"] is True
    assert plain["swap_in_heat_peak"] == 0.0
    assert sim_plain.heat_by_pid == {100: 0.0}
    assert sim_plain.free_kb == 1_000 and sim_plain.zram_used_kb == 300
    # 三元组空事件与二元组等价
    sim_empty = MemorySimulator(cfg, [_z_proc()], free_kb=1_000)
    assert sim_empty.run([(0, 0, ()), (1_000, 0, [])]) == plain


def test_run_grid_step_shapes_and_non_heat_access_events():
    # 非热度模式（有 swap_in、无 swap_in_heat）传非空 accesses → 被包成「参数组合 {...} 非法」
    no_heat = replace(_z_cfg(), swap_in_heat=None)
    with pytest.raises(ValueError, match="参数组合 .*非法: accesses 事件需要同时设置 SimConfig.swap_in_heat"):
        run_grid(
            no_heat,
            lambda: [_z_proc()],
            Z_STEPS,
            {"swap_in.decompress_ms_per_mb": (5.12,)},
            free_kb=1_000,
        )
    # 非热度模式传全空 accesses 的三元组 → 等价旧二元组（只回放 2 步、无换入）
    ok = run_grid(
        no_heat,
        lambda: [_z_proc()],
        [(0, 0, ()), (1_000, 0, [])],
        {"swap_in.decompress_ms_per_mb": (5.12,)},
        free_kb=1_000,
    )
    assert len(ok) == 1
    assert ok.points[0].summary["steps"] == 2
    assert ok.points[0].summary["swap_in_kb"] == 0
    assert ok.points[0].summary["swap_in_heat_mode"] is False
    # 步骤长度非法 → 在展开网格之前就抛 ValueError
    for bad in ([(0,)], [(0, 0, (), "extra")]):
        with pytest.raises(ValueError, match="steps"):
            run_grid(_z_cfg(), lambda: [_z_proc()], bad, Z_AXES, free_kb=1_000)


# ---------------------------------------------------------------------------
# 5. 走查 AA：cost_benefit 内置 swap_in_heat.* 轴（4 点）
# ---------------------------------------------------------------------------


def test_cost_benefit_swap_in_heat_axes_walkthrough():
    report = _run_aa()
    assert len(report) == 4
    assert report.some_thresholds == (100.0,)
    assert report.swap_cost_some_per_mb == (0.0,)
    assert report.swap_in_heat_decay == (0.5, 1.0)
    assert report.swap_in_heat_fault_rate == (0.25, 0.5)
    # 未扫的可选轴元组为空
    assert report.target_margin_kb == ()
    assert report.zram_limit_kb == ()
    assert report.compress_ratio == ()
    assert report.swap_in_page_kb == ()
    assert report.swap_in_fault_kb_per_step == ()
    assert report.swap_in_decompress_ms_per_mb == ()
    assert report.swap_in_cost_some_per_mb == ()
    # 网格轴顺序：some_threshold → swap_cost_some_per_mb → swap_in_heat.decay → swap_in_heat.fault_rate
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "swap_in_heat.decay",
        "swap_in_heat.fault_rate",
    )
    rows = report.rows
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in rows] == [(100.0, 0.0)] * 4
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate) for r in rows] == [
        (0.5, 0.25),
        (0.5, 0.5),
        (1.0, 0.25),
        (1.0, 0.5),
    ]
    # 与走查 Z 同一场景（反压阈值 100 不触发、代价系数 0）：换入侧指标逐行一致
    assert [r.swap_in_kb for r in rows] == EXPECTED_IN_KB
    assert [r.swap_in_pages for r in rows] == EXPECTED_PAGES
    assert [r.swap_in_ms for r in rows] == EXPECTED_MS
    assert [r.swap_in_steps for r in rows] == [2, 2, 2, 2]
    assert [r.swap_in_cost_some for r in rows] == [0.0, 0.0, 0.0, 0.0]
    assert [r.swap_in_heat_peak for r in rows] == [1.0, 1.0, 1.0, 1.0]
    assert [r.zram_used_kb for r in rows] == EXPECTED_ZRAM_USED
    assert [r.zram_peak_kb for r in rows] == [300, 300, 300, 300]
    # 无换出 / 无 PSI 抬升：收益-代价主指标全 0
    assert [r.peak_some for r in rows] == [0.0, 0.0, 0.0, 0.0]
    assert [r.swapped_kb for r in rows] == [0, 0, 0, 0]
    assert [r.backpressure_swapped_kb for r in rows] == [0, 0, 0, 0]
    assert [r.reclaimed_file_kb for r in rows] == [0, 0, 0, 0]
    assert [r.compress_ms for r in rows] == [0.0, 0.0, 0.0, 0.0]
    assert [r.backpressure_compress_ms for r in rows] == [0.0, 0.0, 0.0, 0.0]
    assert [r.kills for r in rows] == [0, 0, 0, 0]
    assert [r.backpressure_steps for r in rows] == [0, 0, 0, 0]
    assert [r.total_reclaimed_kb for r in rows] == [0, 0, 0, 0]
    # 未扫的 swap_in 轴快照取 base.swap_in（4 / 0 / 5.12 / 0.0）
    assert all(r.swap_in_page_kb == 4 for r in rows)
    assert all(r.swap_in_fault_kb_per_step == 0 for r in rows)
    assert all(r.swap_in_decompress_ms_per_mb == 5.12 for r in rows)
    assert all(r.swap_in_cost_some_per_mb == 0.0 for r in rows)
    # 默认帕累托指标（peak_some / backpressure_compress_ms / kills）四点全 0 → 向量相同只留首行
    front_default = report.pareto()
    assert front_default == [rows[0]]
    # 显式把换入侧收益与代价列进 metrics：maximize 换入量 → 四点全在前沿
    assert report.pareto(("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",)) == list(rows)
    # 默认都 minimize → p1 支配其余三点
    assert report.pareto(("swap_in_kb", "swap_in_ms")) == [rows[0]]
    # score：minimize 两指标 0.0 / 0.4 / 1.676596 / 2.0；maximize 换入量时归一化互补，四点并列 1.0（网格顺序）
    ranked = report.score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate, s) for r, s in ranked] == [
        (0.5, 0.25, 0.0),
        (1.0, 0.25, 0.4),
        (0.5, 0.5, 1.676596),
        (1.0, 0.5, 2.0),
    ]
    ranked_max = report.score({"swap_in_kb": 1.0, "swap_in_ms": 1.0}, maximize=("swap_in_kb",))
    assert [(r.swap_in_heat_decay, r.swap_in_heat_fault_rate, s) for r, s in ranked_max] == [
        (0.5, 0.25, 1.0),
        (0.5, 0.5, 1.0),
        (1.0, 0.25, 1.0),
        (1.0, 0.5, 1.0),
    ]
    # 网格查询仍可用：pivot 交叉表与 WhatIfResult 同口径
    assert report.grid.pivot("swap_in_heat.decay", "swap_in_heat.fault_rate", "swap_in_kb") == {
        (0.5, 0.25): 215.0,
        (0.5, 0.5): 412.0,
        (1.0, 0.25): 262.0,
        (1.0, 0.5): 450.0,
    }


def test_cost_benefit_swap_in_heat_validation():
    base = _aa_cfg()
    with pytest.raises(ValueError, match="swap_in_heat_decay 不能为空"):
        run_cost_benefit_scan(
            base,
            lambda: [_z_proc()],
            Z_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_decay=(),
            free_kb=1_000,
        )
    with pytest.raises(ValueError, match="swap_in_heat_fault_rate 不能为空"):
        run_cost_benefit_scan(
            base,
            lambda: [_z_proc()],
            Z_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_fault_rate=(),
            free_kb=1_000,
        )
    # 任一热度轴要求 base.swap_in_heat 非 None（run_grid 在展开笛卡尔积前检查，不调用 processes_factory）
    no_heat = replace(base, swap_in_heat=None)
    calls = []
    for kwargs in (
        {"swap_in_heat_decay": (0.5, 1.0)},
        {"swap_in_heat_fault_rate": (0.25, 0.5)},
    ):
        with pytest.raises(ValueError, match="需要 base 配置已设置 swap_in_heat"):
            run_cost_benefit_scan(
                no_heat,
                lambda: calls.append(1) or [_z_proc()],
                Z_STEPS,
                some_thresholds=(100.0,),
                swap_cost_some_per_mb=(0.0,),
                **kwargs,
                free_kb=1_000,
            )
    assert calls == []
    # 非法取值由 MemorySimulator 校验、run_grid 包成「参数组合 {...} 非法」
    with pytest.raises(ValueError, match="非法: decay 必须在 \\(0, 1\\] 内"):
        run_cost_benefit_scan(
            base,
            lambda: [_z_proc()],
            Z_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_decay=(0.5, 0.0),
            free_kb=1_000,
        )
    with pytest.raises(ValueError, match="非法: fault_rate 必须在 \\(0, 1\\] 内"):
        run_cost_benefit_scan(
            base,
            lambda: [_z_proc()],
            Z_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_fault_rate=(1.5,),
            free_kb=1_000,
        )
    # base 开了 swap_in_heat 却没有 swap_in → 组合非法
    heat_only = replace(base, swap_in=None)
    with pytest.raises(ValueError, match="非法: swap_in_heat 需要同时设置 SimConfig.swap_in"):
        run_cost_benefit_scan(
            heat_only,
            lambda: [_z_proc()],
            Z_STEPS,
            some_thresholds=(100.0,),
            swap_cost_some_per_mb=(0.0,),
            swap_in_heat_decay=(0.5,),
            free_kb=1_000,
        )


def test_cost_benefit_find_and_snapshots_for_heat_axes():
    report = _run_aa()
    p1, p2, p3, p4 = report.rows
    assert report.find(100.0, 0.0, swap_in_heat_decay=0.5, swap_in_heat_fault_rate=0.25) is p1
    assert report.find(100.0, 0.0, swap_in_heat_decay=1.0, swap_in_heat_fault_rate=0.5) is p4
    # 只给 decay → 匹配 2 行，提示补全其余轴（含两个 swap_in_heat_* 轴）
    with pytest.raises(ValueError, match="匹配到 2 个点") as exc_info:
        report.find(100.0, 0.0, swap_in_heat_decay=1.0)
    assert "请补全其余轴" in str(exc_info.value)
    assert "swap_in_heat_fault_rate" in str(exc_info.value)
    # 只给两轴 → 匹配 4 行
    with pytest.raises(ValueError, match="匹配到 4 个点"):
        report.find(100.0, 0.0)
    # 未扫描轴的其它取值查不到
    with pytest.raises(KeyError):
        report.find(100.0, 0.0, swap_in_heat_decay=0.75, swap_in_heat_fault_rate=0.25)
    # 热轴也在 OPTIONAL_AXES 末尾
    # 7.20：末尾追加了 5 个 zram_compress 轴，热度轴固定在 [7:9]；7.22 再追加 some_per_compress_ms（zram 块 6 项）
    assert OPTIONAL_AXES[7:9] == ("swap_in_heat_decay", "swap_in_heat_fault_rate")
    assert OPTIONAL_AXES[-6:] == (
        "zram_compress_order",
        "zram_compress_compress_ms_per_mb",
        "zram_compress_incompressible_ms_per_mb",
        "zram_compress_decompress_ms_per_mb",
        "zram_compress_copy_ms_per_mb",
        "zram_compress_some_per_compress_ms",
    )

    # 未扫热度轴：快照回退 base.swap_in_heat（0.75 / 0.4）；热模式仍生效（带访问三步 → 有换入）
    tuned = replace(_aa_cfg(), swap_in_heat=SwapInHeatConfig(decay=0.75, fault_rate=0.4))
    rep_tuned = run_cost_benefit_scan(
        tuned,
        lambda: [_z_proc()],
        Z_STEPS,
        some_thresholds=(100.0,),
        swap_cost_some_per_mb=(0.0,),
        free_kb=1_000,
    )
    assert len(rep_tuned) == 1
    assert rep_tuned.swap_in_heat_decay == () and rep_tuned.swap_in_heat_fault_rate == ()
    row = rep_tuned.rows[0]
    assert row.swap_in_heat_decay == 0.75 and row.swap_in_heat_fault_rate == 0.4
    assert row.swap_in_heat_peak == 1.0
    # 步 1：x = floor(600 × 0.4 × 1.0) = 240（c 120）→ free 880、swapped 360；
    # 步 2 无访问 heat 0.75；步 3：density = 150/360 → heat = round(0.75 × 0.75 + 150/360, 6) = 0.979167
    #   → x = floor(360 × 0.4 × 0.979167 + 1e-9) = 141（c 70，int(141/2)）
    assert row.swap_in_kb == 381
    assert row.swap_in_steps == 2

    # base 没有 swap_in_heat（也没有 swap_in）：二元组步骤 → 快照取 SwapInHeatConfig() 默认值 0.5 / 0.5
    plain_base = replace(_aa_cfg(), swap_in=None, swap_in_heat=None)
    rep_plain = run_cost_benefit_scan(
        plain_base,
        lambda: [_z_proc()],
        [(0, 0), (1_000, 0)],
        some_thresholds=(100.0,),
        swap_cost_some_per_mb=(0.0,),
        free_kb=1_000,
    )
    assert len(rep_plain) == 1
    plain_row = rep_plain.rows[0]
    assert plain_row.swap_in_heat_decay == 0.5 and plain_row.swap_in_heat_fault_rate == 0.5
    assert plain_row.swap_in_heat_peak == 0.0
    assert plain_row.swap_in_kb == 0 and plain_row.swap_in_steps == 0
    # 非热度模式（有 swap_in、无 swap_in_heat）：热快照取默认值、峰值 0.0（走查 I p3 旧口径回归）
    legacy = replace(_aa_cfg(), swap_in_heat=None)
    rep_legacy = run_cost_benefit_scan(
        legacy,
        lambda: [_z_proc()],
        [(0, 0), (1_000, 0)],
        some_thresholds=(100.0,),
        swap_cost_some_per_mb=(0.0,),
        free_kb=1_000,
    )
    legacy_row = rep_legacy.rows[0]
    assert legacy_row.swap_in_heat_decay == 0.5
    assert legacy_row.swap_in_heat_fault_rate == 0.5
    assert legacy_row.swap_in_heat_peak == 0.0
    assert legacy_row.swap_in_kb == 0 and legacy_row.swap_in_fault_kb_per_step == 0
