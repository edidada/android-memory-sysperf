"""what-if 扫描轴扩展到 `SimConfig`（`sim.*`）+ 三轴交叉表 `pivot3` + 多指标加权评分 `score` 自测。

对应知识点：knowledge/12 第 7.11 节。走查 H 的数字按 reclaim_sim._swap_out() 逐行手算：
`need = target − free`；`x_need = ceil(need × ratio / (ratio − 1))`；`x = min(anon, x_need, int(zram_free × ratio))`；
`cost = int(x / ratio)`（不超过 zram_free）；`free += x − cost`。
"""
import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import (
    SIM_FIELDS,
    canonical_axis_name,
    make_config,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess


def _base_config() -> SimConfig:
    """走查 H 基准配置：无 PSI、无 lmkd 策略，只靠水位触发 kswapd 换出。"""
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=1024,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )


def _factory():
    return [
        SimProcess("com.example.cached", 100, 900, anon_kb=2_400, file_kb=0, state=CACHED)
    ]


STEPS = [(0, 600)]
AXES = {
    "sim.compress_ratio": (2.0, 4.0),
    "sim.zram_limit_kb": (20, 1024),
    "sim.low_watermark_kb": (500, 600),
}
EXPECTED_PARAMS = [
    {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 500},
    {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 600},
    {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 500},
    {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600},
    {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 500},
    {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 600},
    {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 500},
    {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600},
]
EXPECTED_SWAPPED = [40, 40, 200, 400, 80, 80, 134, 267]
EXPECTED_ZRAM = [20, 20, 100, 200, 20, 20, 33, 66]
EXPECTED_FREE = [420, 420, 500, 600, 460, 460, 501, 601]


# ---------------------------------------------------------------------------
# sim.* 轴名归一 / 字段集合 / make_config
# ---------------------------------------------------------------------------


def test_sim_axis_normalization_and_fields():
    assert normalize_axis("sim.zram_limit_kb") == ("sim", "zram_limit_kb")
    assert normalize_axis("sim.compress_ratio") == ("sim", "compress_ratio")
    assert canonical_axis_name("sim.low_watermark_kb") == "sim.low_watermark_kb"
    for name in (
        "zram_limit_kb",
        "compress_ratio",
        "low_watermark_kb",
        "min_watermark_kb",
        "mem_total_kb",
        "swap_total_kb",
        "psi_kill_level",
        "kill_timeout_ms",
    ):
        assert name in SIM_FIELDS
    for excluded in (
        "lmkd",
        "psi",
        "psi_backpressure",
        "refault",
        "swap_cost",
        "kill_heaviest",
        "lmkd_thrashing_source",
    ):
        assert excluded not in SIM_FIELDS
    for bad in (
        "sim.nope",
        "sim.lmkd",
        "sim.psi",
        "sim.psi_backpressure",
        "sim.kill_heaviest",
        "sim.lmkd_thrashing_source",
    ):
        with pytest.raises(ValueError, match="SimConfig"):
            normalize_axis(bad)


def test_make_config_sim_axis_and_combinations():
    base = _base_config()
    cfg = make_config(base, {"sim.zram_limit_kb": 20, "sim.compress_ratio": 4.0})
    assert cfg.zram_limit_kb == 20 and cfg.compress_ratio == 4.0
    assert cfg.low_watermark_kb == 500 and cfg.mem_total_kb == 10_000
    # base 是 frozen，不被修改
    assert base.zram_limit_kb == 1024 and base.compress_ratio == 2.0

    # sim.* 轴无前提条件：SimConfig() 默认配置（无 lmkd / psi / backpressure）也能扫
    plain = make_config(SimConfig(), {"sim.zram_limit_kb": 4096})
    assert plain.zram_limit_kb == 4096 and plain.compress_ratio == 2.0

    # 与 lmkd.* / backpressure.* 混用
    rich = SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=1024,
        compress_ratio=2.0,
        psi=PsiDynamicsConfig(),
        lmkd=LmkdConfig(),
        psi_backpressure=PsiBackpressureConfig(),
    )
    mixed = make_config(
        rich,
        {
            "sim.zram_limit_kb": 20,
            "lmkd.thrashing_limit": 50.0,
            "backpressure.some_threshold": 6.0,
        },
    )
    assert mixed.zram_limit_kb == 20 and mixed.compress_ratio == 2.0
    assert mixed.lmkd is not None and mixed.lmkd.thrashing_limit == 50.0
    assert mixed.psi_backpressure is not None and mixed.psi_backpressure.some_threshold == 6.0
    assert rich.zram_limit_kb == 1024


# ---------------------------------------------------------------------------
# 走查 H：3 轴 8 点网格手算
# ---------------------------------------------------------------------------


def test_sim_axis_grid_hand_traced_8_points():
    result = run_grid(_base_config(), _factory, STEPS, AXES, free_kb=1_000)
    assert result.axis_names == (
        "sim.compress_ratio",
        "sim.zram_limit_kb",
        "sim.low_watermark_kb",
    )
    assert result.axis_values == {
        "sim.compress_ratio": (2.0, 4.0),
        "sim.zram_limit_kb": (20, 1024),
        "sim.low_watermark_kb": (500, 600),
    }
    assert len(result) == 8
    assert [p.params for p in result.points] == EXPECTED_PARAMS
    assert [p.summary["swapped_kb"] for p in result.points] == EXPECTED_SWAPPED
    assert [p.summary["zram_used_kb"] for p in result.points] == EXPECTED_ZRAM
    assert [p.summary["zram_peak_kb"] for p in result.points] == EXPECTED_ZRAM
    assert [p.summary["min_free_kb"] for p in result.points] == EXPECTED_FREE
    for p in result.points:
        s = p.summary
        assert s["steps"] == 1 and s["kswapd_steps"] == 1 and s["ok_steps"] == 0
        assert s["direct_reclaim_steps"] == 0
        assert s["reclaimed_file_kb"] == 0 and s["kills"] == 0 and s["alive"] == 1
        assert s["blocked_steps"] == 0
        assert p.kill_steps == () and p.first_kill_step is None


def test_pivot3_hand_traced_averages_and_errors():
    result = run_grid(_base_config(), _factory, STEPS, AXES, free_kb=1_000)
    cells = result.pivot3(
        "sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb"
    )
    assert list(cells.items()) == [
        ((2.0, 20, 500), 40.0),
        ((2.0, 20, 600), 40.0),
        ((2.0, 1024, 500), 200.0),
        ((2.0, 1024, 600), 400.0),
        ((4.0, 20, 500), 80.0),
        ((4.0, 20, 600), 80.0),
        ((4.0, 1024, 500), 134.0),
        ((4.0, 1024, 600), 267.0),
    ]
    assert list(
        result.pivot3(
            "sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "zram_used_kb"
        ).items()
    ) == [
        ((2.0, 20, 500), 20.0),
        ((2.0, 20, 600), 20.0),
        ((2.0, 1024, 500), 100.0),
        ((2.0, 1024, 600), 200.0),
        ((4.0, 20, 500), 20.0),
        ((4.0, 20, 600), 20.0),
        ((4.0, 1024, 500), 33.0),
        ((4.0, 1024, 600), 66.0),
    ]
    with pytest.raises(ValueError, match="三个不同的轴"):
        result.pivot3("sim.compress_ratio", "sim.compress_ratio", "sim.zram_limit_kb", "kills")
    with pytest.raises(ValueError, match="未知轴"):
        result.pivot3("sim.compress_ratio", "sim.zram_limit_kb", "sim.kill_timeout_ms", "kills")
    with pytest.raises(ValueError, match="未知指标"):
        result.pivot3("sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "nope")

    # 第 4 轴（kill_timeout_ms：本场景无 kill，不影响结果）在 pivot3 里被取均值 → 关键格仍是原始值
    wide_axes = dict(AXES)
    wide_axes["sim.kill_timeout_ms"] = (1_000, 2_000)
    wide = run_grid(_base_config(), _factory, STEPS, wide_axes, free_kb=1_000)
    assert len(wide) == 16
    avg = wide.pivot3(
        "sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb"
    )
    assert avg == cells


# ---------------------------------------------------------------------------
# 多指标加权评分 score
# ---------------------------------------------------------------------------


def test_score_hand_traced_ranking():
    result = run_grid(_base_config(), _factory, STEPS, AXES, free_kb=1_000)

    # swapped_kb 与 zram_used_kb 都按「越小越好」：min–max 归一化后等权求和
    # swapped: [40,40,200,400,80,80,134,267]（min 40 / max 400 / span 360）
    # zram:    [20,20,100,200,20,20,33,66]（min 20 / max 200 / span 180）
    ranked = result.score({"swapped_kb": 1.0, "zram_used_kb": 1.0})
    assert [p.params for p, _ in ranked] == [
        EXPECTED_PARAMS[0],
        EXPECTED_PARAMS[1],
        EXPECTED_PARAMS[4],
        EXPECTED_PARAMS[5],
        EXPECTED_PARAMS[6],
        EXPECTED_PARAMS[7],
        EXPECTED_PARAMS[2],
        EXPECTED_PARAMS[3],
    ]
    assert [s for _, s in ranked] == [
        0.0,
        0.0,
        0.111111,
        0.111111,
        0.333333,
        0.886111,
        0.888889,
        2.0,
    ]

    # maximize：swapped_kb 越大越好 → 400 kB（2.0, 1024, 600）得分 0
    best_high = result.score({"swapped_kb": 1.0}, maximize=("swapped_kb",))
    assert [
        (
            p.params["sim.compress_ratio"],
            p.params["sim.zram_limit_kb"],
            p.params["sim.low_watermark_kb"],
            s,
        )
        for p, s in best_high
    ] == [
        (2.0, 1024, 600, 0.0),
        (4.0, 1024, 600, 0.369444),
        (2.0, 1024, 500, 0.555556),
        (4.0, 1024, 500, 0.738889),
        (4.0, 20, 500, 0.888889),
        (4.0, 20, 600, 0.888889),
        (2.0, 20, 500, 1.0),
        (2.0, 20, 600, 1.0),
    ]

    # 权重 0 的指标不贡献得分：只剩 zram_used_kb
    only_zram = result.score({"swapped_kb": 0.0, "zram_used_kb": 1.0})
    assert [p.params for p, _ in only_zram] == [
        EXPECTED_PARAMS[0],
        EXPECTED_PARAMS[1],
        EXPECTED_PARAMS[4],
        EXPECTED_PARAMS[5],
        EXPECTED_PARAMS[6],
        EXPECTED_PARAMS[7],
        EXPECTED_PARAMS[2],
        EXPECTED_PARAMS[3],
    ]
    assert [s for _, s in only_zram] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.072222,
        0.255556,
        0.444444,
        1.0,
    ]

    # 所有点取值相同的指标（kills 恒 0）→ span 0 → 归一化为 0.0
    assert [s for _, s in result.score({"kills": 1.0})] == [0.0] * 8


def test_score_validation():
    result = run_grid(_base_config(), _factory, STEPS, AXES, free_kb=1_000)
    with pytest.raises(ValueError, match="weights 不能为空"):
        result.score({})
    with pytest.raises(ValueError, match="不能为负"):
        result.score({"swapped_kb": -1.0})
    with pytest.raises(ValueError, match="不是数值"):
        result.score({"swapped_kb": True})
    with pytest.raises(ValueError, match="不是数值"):
        result.score({"swapped_kb": "1"})
    with pytest.raises(ValueError, match="未知指标"):
        result.score({"nope": 1.0})
    with pytest.raises(ValueError, match="maximize"):
        result.score({"swapped_kb": 1.0}, maximize=("zram_used_kb",))
    # 走查 H 全程无 kill → first_kill_step 全为 None，不能评分
    with pytest.raises(ValueError, match="None"):
        result.score({"first_kill_step": 1.0})


# ---------------------------------------------------------------------------
# 校验 / 确定性 / 与既有查询的配合
# ---------------------------------------------------------------------------


def test_run_grid_wraps_invalid_sim_axis_value():
    with pytest.raises(ValueError, match="参数组合") as exc_ratio:
        run_grid(_base_config(), _factory, STEPS, {"sim.compress_ratio": (0.5,)}, free_kb=1_000)
    assert isinstance(exc_ratio.value.__cause__, ValueError)
    assert "compress_ratio" in str(exc_ratio.value)
    with pytest.raises(ValueError, match="参数组合") as exc_low:
        run_grid(
            _base_config(), _factory, STEPS, {"sim.low_watermark_kb": (100,)}, free_kb=1_000
        )
    assert "low_watermark_kb" in str(exc_low.value)


def test_sim_axis_grid_deterministic_and_find():
    base = _base_config()
    first = run_grid(base, _factory, STEPS, AXES, free_kb=1_000)
    second = run_grid(base, _factory, STEPS, AXES, free_kb=1_000)
    assert [p.summary for p in first.points] == [p.summary for p in second.points]
    assert base.zram_limit_kb == 1024 and base.compress_ratio == 2.0
    assert base.low_watermark_kb == 500

    point = first.find(
        {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600}
    )
    assert point.summary["swapped_kb"] == 267
    assert point.summary["zram_used_kb"] == 66
    assert point.summary["min_free_kb"] == 601

    # 主效应 / 两轴交叉表在 sim.* 轴上同样可用
    assert first.marginal("sim.compress_ratio", "swapped_kb") == {2.0: 170.0, 4.0: 140.25}
    assert first.pivot("sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb") == {
        (20, 500): 60.0,
        (20, 600): 60.0,
        (1024, 500): 167.0,
        (1024, 600): 333.5,
    }
