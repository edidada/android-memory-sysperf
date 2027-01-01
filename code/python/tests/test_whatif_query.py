"""what-if 查询层公共实现（`whatif_query.py`）测试（knowledge/12 第 7.15 节）。

覆盖：公共层函数（`pivot_n` 通用 N 轴交叉表、`pareto`、`score`、`find_point`、`best_point`、`rows`）在 4 轴
合成网格上的手算断言与校验；两个 what-if Result（`memcg_whatif.MemcgWhatIfResult` / `lmkd_whatif.WhatIfResult`）
的同名方法确实委托到同一份公共实现——`pivot_n` 在 1 / 2 / 3 轴下与 `marginal` / `pivot` / `pivot3` 逐键相等，
`lmkd_whatif.WhatIfResult.pareto` 为新增能力（此前只有 `memcg_whatif` 有）。
"""
from dataclasses import dataclass
from typing import Any, Dict

import pytest

from sysperf import whatif_query
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_whatif import canonical_axis_name as lmkd_canonical
from sysperf.lmkd_whatif import metric_value as lmkd_metric
from sysperf.lmkd_whatif import run_grid
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_whatif import canonical_axis_name as memcg_canonical
from sysperf.memcg_whatif import metric_value as memcg_metric
from sysperf.memcg_whatif import run_memcg_grid
from sysperf.reclaim_sim import SimConfig, SimProcess


# ---------------------------------------------------------------------------
# 4 轴合成网格：a,b,c,d ∈ {0,1}；y = 1 + a + 10b + 100c + 1000d；k = a + b
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Point:
    params: Dict[str, Any]
    summary: Dict[str, Any]


SYNTH_AXES = {"a": (0, 1), "b": (0, 1), "c": (0, 1), "d": (0, 1)}
SYNTH_AXIS_NAMES = ("a", "b", "c", "d")


def _synth_points():
    points = []
    for a in (0, 1):
        for b in (0, 1):
            for c in (0, 1):
                for d in (0, 1):
                    y = 1 + a + 10 * b + 100 * c + 1000 * d
                    points.append(_Point({"a": a, "b": b, "c": c, "d": d}, {"y": y, "k": a + b}))
    return tuple(points)


def _synth_metric(point: _Point, name: str) -> Any:
    if name in point.summary:
        return point.summary[name]
    raise ValueError(f"未知指标 {name!r}（合成表只有 y / k）")


def _identity(name: str) -> str:
    return name


def _pivot_n(points, axes, metric="y"):
    return whatif_query.pivot_n(
        SYNTH_AXIS_NAMES,
        SYNTH_AXES,
        points,
        axes,
        metric,
        canonicalize=_identity,
        metric_value=_synth_metric,
    )


# ---------------------------------------------------------------------------
# 公共层：pivot_n / values / rows / best_point / find_point
# ---------------------------------------------------------------------------


def test_pivot_n_on_synthetic_4d_grid():
    points = _synth_points()
    assert len(points) == 16

    # 1 个轴：与 marginal 等价
    one = _pivot_n(points, ["a"])
    marg = whatif_query.marginal(
        SYNTH_AXIS_NAMES, SYNTH_AXES, points, "a", "y",
        canonicalize=_identity, metric_value=_synth_metric,
    )
    assert marg == {0: 556.0, 1: 557.0}
    assert one == {(0,): 556.0, (1,): 557.0}
    assert one == {(k,): v for k, v in marg.items()}

    # 2 个轴：与 pivot 逐键相等；每格 = 常数项 + 轴值 + 其余两轴均值（100×0.5 + 1000×0.5 = 550）
    two = _pivot_n(points, ["a", "b"])
    assert two == whatif_query.pivot(
        SYNTH_AXIS_NAMES, SYNTH_AXES, points, "a", "b", "y",
        canonicalize=_identity, metric_value=_synth_metric,
    )
    assert list(two.items()) == [
        ((0, 0), 551.0),
        ((0, 1), 561.0),
        ((1, 0), 552.0),
        ((1, 1), 562.0),
    ]
    # 轴顺序决定键列顺序（b 外层、a 内层）与展开顺序
    rev = _pivot_n(points, ["b", "a"])
    assert list(rev.items()) == [
        ((0, 0), 551.0),
        ((0, 1), 552.0),
        ((1, 0), 561.0),
        ((1, 1), 562.0),
    ]

    # 3 个轴：与 pivot3 逐键相等（只剩 d 取均值 → +500）
    three = _pivot_n(points, ["a", "b", "c"])
    assert three == whatif_query.pivot3(
        SYNTH_AXIS_NAMES, SYNTH_AXES, points, "a", "b", "c", "y",
        canonicalize=_identity, metric_value=_synth_metric,
    )
    assert len(three) == 8
    assert three[(0, 0, 0)] == 501.0
    assert three[(1, 1, 1)] == 612.0

    # 4 个轴（全部轴）：退化成逐点原值
    four = _pivot_n(points, ["a", "b", "c", "d"])
    assert len(four) == 16
    assert four[(0, 0, 0, 0)] == 1.0
    assert four[(1, 0, 1, 0)] == 102.0
    assert four[(1, 1, 1, 1)] == 1112.0
    assert four == {
        (p.params["a"], p.params["b"], p.params["c"], p.params["d"]): p.summary["y"]
        for p in points
    }

    # 跳过外层轴、只取靠后两轴：a、b 被平均（0.5 + 5 = 5.5）
    assert _pivot_n(points, ["d", "c"]) == {
        (0, 0): 6.5,
        (0, 1): 106.5,
        (1, 0): 1006.5,
        (1, 1): 1106.5,
    }

    # values / rows / best_point
    assert whatif_query.values(points[:2], "y", metric_value=_synth_metric) == [1, 1001]
    assert whatif_query.rows(points[:2], ["y"], metric_value=_synth_metric) == [
        {"a": 0, "b": 0, "c": 0, "d": 0, "y": 1},
        {"a": 0, "b": 0, "c": 0, "d": 1, "y": 1001},
    ]
    assert whatif_query.best_point(points, "y", metric_value=_synth_metric).params == {
        "a": 0, "b": 0, "c": 0, "d": 0
    }
    assert whatif_query.best_point(
        points, "y", minimize=False, metric_value=_synth_metric
    ).params == {"a": 1, "b": 1, "c": 1, "d": 1}

    # find_point：完整键唯一 / 部分键不唯一 / 未知轴 / 无匹配
    found = whatif_query.find_point(
        points, SYNTH_AXIS_NAMES, {"a": 1, "b": 1, "c": 0, "d": 0}, canonicalize=_identity
    )
    assert found.summary["y"] == 12
    with pytest.raises(ValueError, match="匹配到 8 个点"):
        whatif_query.find_point(points, SYNTH_AXIS_NAMES, {"a": 1}, canonicalize=_identity)
    with pytest.raises(ValueError, match="匹配到 16 个点"):
        whatif_query.find_point(points, SYNTH_AXIS_NAMES, {}, canonicalize=_identity)
    with pytest.raises(KeyError):
        whatif_query.find_point(points, SYNTH_AXIS_NAMES, {"a": 2}, canonicalize=_identity)
    with pytest.raises(ValueError, match="未知轴"):
        whatif_query.find_point(points, SYNTH_AXIS_NAMES, {"zz": 1}, canonicalize=_identity)


def test_pivot_n_validation_and_non_numeric_metric():
    points = _synth_points()

    with pytest.raises(ValueError, match="至少需要一个轴"):
        _pivot_n(points, [])
    # 单个字符串不是轴序列（防止把 "sim.compress_ratio" 当成 15 个单字符轴）
    with pytest.raises(ValueError, match="序列"):
        _pivot_n(points, "a")
    with pytest.raises(ValueError, match="不同的轴"):
        _pivot_n(points, ["a", "a"])
    with pytest.raises(ValueError, match="不同的轴"):
        _pivot_n(points, ["a", "b", "a"])
    with pytest.raises(ValueError, match="未知轴"):
        _pivot_n(points, ["a", "zz"])
    with pytest.raises(ValueError, match="未知指标"):
        _pivot_n(points, ["a"], metric="nope")

    # 非数值指标（字符串 / bool / list）→ 不是数值
    weird = (
        _Point({"a": 0, "b": 0, "c": 0, "d": 0}, {"y": 1, "s": "text", "flag": True, "lst": [1]}),
        _Point({"a": 1, "b": 0, "c": 0, "d": 0}, {"y": 2, "s": "text", "flag": False, "lst": [2]}),
    )
    for bad in ("s", "flag", "lst"):
        with pytest.raises(ValueError, match="不是数值"):
            _pivot_n(weird, ["a"], metric=bad)
    # 对照：数值指标正常（c=0 时 1 + 0.5 + 5 + 0 + 500 = 506.5）
    assert whatif_query.pivot_n(
        SYNTH_AXIS_NAMES, SYNTH_AXES, points, ["c"], "y",
        canonicalize=_identity, metric_value=_synth_metric,
    )[(0,)] == 506.5


# ---------------------------------------------------------------------------
# 公共层：pareto / score（合成网格手算）
# ---------------------------------------------------------------------------


def test_pareto_and_score_on_synthetic_grid():
    points = _synth_points()

    # y 越小越好 + k 越大越好：三档互不支配的权衡前沿（k=0/1/2 各自 y 最小点）
    front = whatif_query.pareto(
        points, ("y", "k"), maximize=("k",), metric_value=_synth_metric
    )
    assert [p.params for p in front] == [
        {"a": 0, "b": 0, "c": 0, "d": 0},
        {"a": 1, "b": 0, "c": 0, "d": 0},
        {"a": 1, "b": 1, "c": 0, "d": 0},
    ]
    assert [p.summary["y"] for p in front] == [1, 2, 12]
    assert [p.summary["k"] for p in front] == [0, 1, 2]

    # 单指标：最小 y 与 maximize 反转后的最大 y
    assert [
        p.params for p in whatif_query.pareto(points, ("y",), metric_value=_synth_metric)
    ] == [{"a": 0, "b": 0, "c": 0, "d": 0}]
    assert [
        p.params
        for p in whatif_query.pareto(points, ("y",), maximize=("y",), metric_value=_synth_metric)
    ] == [{"a": 1, "b": 1, "c": 1, "d": 1}]

    with pytest.raises(ValueError, match="metrics 不能为空"):
        whatif_query.pareto(points, (), metric_value=_synth_metric)
    with pytest.raises(ValueError, match="maximize"):
        whatif_query.pareto(points, ("y",), maximize=("k",), metric_value=_synth_metric)
    with pytest.raises(ValueError, match="未知指标"):
        whatif_query.pareto(points, ("nope",), metric_value=_synth_metric)

    # score：y 范围 1..1112（span 1111），k 范围 0..2（span 2，maximize）
    #   最优 (a=1,b=1,c=0,d=0)：y=12 → 11/1111 = 0.009901 + k norm 0 → 0.009901
    #   最差 (a=0,b=0,c=1,d=1)：y=1101 → 1100/1111 = 0.990099 + k=0 norm 1.0 → 1.990099
    ranked = whatif_query.score(
        points, {"y": 1.0, "k": 1.0}, maximize=("k",), metric_value=_synth_metric
    )
    assert ranked[0][0].params == {"a": 1, "b": 1, "c": 0, "d": 0}
    assert ranked[0][1] == 0.009901
    assert ranked[-1][0].params == {"a": 0, "b": 0, "c": 1, "d": 1}
    assert ranked[-1][1] == 1.990099
    assert len(ranked) == 16

    # 单指标 y 评分：min–max 归一化 (y − 1) / 1111
    ranked_y = whatif_query.score(points, {"y": 1.0}, metric_value=_synth_metric)
    by_key = {
        (p.params["a"], p.params["b"], p.params["c"], p.params["d"]): s for p, s in ranked_y
    }
    assert by_key[(0, 0, 0, 0)] == 0.0
    assert by_key[(1, 0, 0, 0)] == 0.0009
    assert by_key[(1, 1, 1, 1)] == 1.0

    # score 校验
    with pytest.raises(ValueError, match="weights 不能为空"):
        whatif_query.score(points, {}, metric_value=_synth_metric)
    with pytest.raises(ValueError, match="不能为负"):
        whatif_query.score(points, {"y": -1.0}, metric_value=_synth_metric)
    with pytest.raises(ValueError, match="不是数值"):
        whatif_query.score(points, {"y": True}, metric_value=_synth_metric)
    with pytest.raises(ValueError, match="maximize"):
        whatif_query.score(points, {"y": 1.0}, maximize=("k",), metric_value=_synth_metric)
    with pytest.raises(ValueError, match="未知指标"):
        whatif_query.score(points, {"nope": 1.0}, metric_value=_synth_metric)
    assert whatif_query.score((), {"y": 1.0}, metric_value=_synth_metric) == []

    # None 指标：best_point / pareto / score 都报错（无 kill 的 first_kill_step 口径）
    none_points = (
        _Point({"a": 0, "b": 0, "c": 0, "d": 0}, {"y": 1, "k": None}),
        _Point({"a": 1, "b": 0, "c": 0, "d": 0}, {"y": 2, "k": None}),
    )
    with pytest.raises(ValueError, match="None"):
        whatif_query.best_point(none_points, "k", metric_value=_synth_metric)
    with pytest.raises(ValueError, match="None"):
        whatif_query.pareto(none_points, ("k",), metric_value=_synth_metric)
    with pytest.raises(ValueError, match="None"):
        whatif_query.score(none_points, {"k": 1.0}, metric_value=_synth_metric)
    with pytest.raises(ValueError, match="points 不能为空"):
        whatif_query.best_point((), "y", metric_value=_synth_metric)


# ---------------------------------------------------------------------------
# memcg_whatif.MemcgWhatIfResult 委托公共层：走查 O（6 点 2 轴 + 8 点 3 轴）
# ---------------------------------------------------------------------------


def _m_groups():
    return [MemcgGroupConfig("bg", high_kb=1_000, max_kb=0), MemcgGroupConfig("fg")]


def _m_members():
    return [
        MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
        MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
        MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
    ]


M_STEPS = [
    (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
    (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
    (4_000, []),
]


def _walk_o_grid():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        free_kb=5_000,
    )


def _walk_o_grid3():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {
            "group.bg.high_kb": [1_000, 1_600],
            "memcg.zram_limit_kb": [0, 1_000],
            "group.fg.max_kb": [0],
        },
        config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
        free_kb=5_000,
    )


def test_memcg_whatif_result_uses_shared_query_layer():
    result = _walk_o_grid()
    assert result.axis_names == ("group.bg.high_kb", "memcg.zram_limit_kb")

    # 1 个轴 == marginal
    marg = result.marginal("group.bg.high_kb", "free_kb")
    assert marg == {0: 2_700.0, 1_000: 3_125.0, 1_600: 3_050.0}
    assert result.pivot_n(["group.bg.high_kb"], "free_kb") == {
        (0,): 2_700.0,
        (1_000,): 3_125.0,
        (1_600,): 3_050.0,
    }
    assert result.pivot_n(["group.bg.high_kb"], "free_kb") == {
        (k,): v for k, v in marg.items()
    }

    # 2 个轴 == pivot（走查 O：high × zram 六格 free_kb）
    table = result.pivot("group.bg.high_kb", "memcg.zram_limit_kb", "free_kb")
    assert table == {
        (0, 0): 2_700.0,
        (0, 1_000): 2_700.0,
        (1_000, 0): 2_900.0,
        (1_000, 1_000): 3_350.0,
        (1_600, 0): 2_900.0,
        (1_600, 1_000): 3_200.0,
    }
    assert result.pivot_n(["group.bg.high_kb", "memcg.zram_limit_kb"], "free_kb") == table
    assert result.pivot_n(["group.bg.high_kb", "memcg.zram_limit_kb"], "group.bg.peak_usage_kb") == result.pivot(
        "group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.peak_usage_kb"
    )
    # 轴顺序反转：键列互换、值对应
    assert result.pivot_n(["memcg.zram_limit_kb", "group.bg.high_kb"], "free_kb") == {
        (z, h): v for (h, z), v in table.items()
    }
    # 非整数均值：zram 轴对节流步数（zram=0 → 5/3，zram=1 000 → 1/3）
    assert result.pivot_n(["memcg.zram_limit_kb"], "group.bg.throttled_steps") == pytest.approx(
        {(0,): 5.0 / 3.0, (1_000,): 1.0 / 3.0}
    )

    # 与公共层直接调用逐键相等（确认 Result 方法只是委托）
    direct = whatif_query.pivot_n(
        result.axis_names,
        result.axis_values,
        result.points,
        ["group.bg.high_kb"],
        "free_kb",
        canonicalize=memcg_canonical,
        metric_value=memcg_metric,
    )
    assert direct == result.pivot_n(["group.bg.high_kb"], "free_kb")
    assert whatif_query.pareto(
        result.points,
        ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb"),
        metric_value=memcg_metric,
    ) == result.pareto(
        ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb")
    )

    # 3 个轴 == pivot3（3 轴 8 点网格：fg.max_kb 单值 0 时其余两轴结果不变）
    grid3 = _walk_o_grid3()
    cube = grid3.pivot3(
        "group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb", "free_kb"
    )
    assert grid3.pivot_n(
        ["group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb"], "free_kb"
    ) == cube
    assert cube[(1_000, 1_000, 0)] == 3_350.0
    assert cube[(1_600, 1_000, 0)] == 3_200.0
    assert grid3.pivot_n(["group.bg.high_kb", "memcg.zram_limit_kb"], "free_kb") == {
        (1_000, 0): 2_900.0,
        (1_000, 1_000): 3_350.0,
        (1_600, 0): 2_900.0,
        (1_600, 1_000): 3_200.0,
    }
    assert grid3.pivot_n(
        ["group.bg.high_kb", "memcg.zram_limit_kb", "group.fg.max_kb"], "group.fg.psi_peak_some_avg10"
    ) == {(h, z, 0): 0.0 for h in (1_000, 1_600) for z in (0, 1_000)}

    # 查询回归：pareto / score 口径与既有断言一致
    front = result.pareto(
        ("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb")
    )
    assert [p.params["group.bg.high_kb"] for p in front] == [0, 1_000, 1_600, 1_600]
    assert [p.params["memcg.zram_limit_kb"] for p in front] == [0, 1_000, 0, 1_000]
    assert [s for _, s in result.score({"group.bg.peak_usage_kb": 1.0, "group.bg.throttled_steps": 1.0})] == [
        0.333333, 0.555556, 1.0, 1.0, 1.444444, 1.777778,
    ]

    # pivot_n 校验经 Result 方法同样生效
    with pytest.raises(ValueError, match="至少需要一个轴"):
        result.pivot_n([], "free_kb")
    with pytest.raises(ValueError, match="序列"):
        result.pivot_n("group.bg.high_kb", "free_kb")
    with pytest.raises(ValueError, match="不同的轴"):
        result.pivot_n(["group.bg.high_kb", "group.bg.high_kb"], "free_kb")
    with pytest.raises(ValueError, match="未知轴"):
        result.pivot_n(["memcg.kill_adj"], "free_kb")
    with pytest.raises(ValueError, match="未知指标"):
        result.pivot_n(["group.bg.high_kb"], "nope")


# ---------------------------------------------------------------------------
# lmkd_whatif.WhatIfResult 委托公共层：走查 H（8 点 3 轴）+ 新增 pareto
# ---------------------------------------------------------------------------


def _sim_config():
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=1024,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )


def _sim_processes():
    return [SimProcess("com.example.cached", 100, 900, anon_kb=2_400, file_kb=0, state=CACHED)]


WALK_H_AXES = {
    "sim.compress_ratio": (2.0, 4.0),
    "sim.zram_limit_kb": (20, 1024),
    "sim.low_watermark_kb": (500, 600),
}
WALK_H_STEPS = [(0, 600)]
# 走查 H：swapped_kb [40, 40, 200, 400, 80, 80, 134, 267]（ratio 2.0 四点然后 4.0 四点）
WALK_H_SWAPPED = [40, 40, 200, 400, 80, 80, 134, 267]


def _walk_h_grid():
    return run_grid(_sim_config(), _sim_processes, WALK_H_STEPS, WALK_H_AXES, free_kb=1_000)


def test_lmkd_whatif_result_uses_shared_query_layer():
    result = _walk_h_grid()
    assert len(result) == 8
    assert result.values("swapped_kb") == WALK_H_SWAPPED

    # 2 个轴 == pivot（走查 H：zram × low 的 swapped_kb 两轴表）
    table = result.pivot("sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb")
    assert table == {
        (20, 500): 60.0,
        (20, 600): 60.0,
        (1024, 500): 167.0,
        (1024, 600): 333.5,
    }
    assert result.pivot_n(["sim.zram_limit_kb", "sim.low_watermark_kb"], "swapped_kb") == table

    # 1 个轴 == marginal；3 个轴 == pivot3
    marg = result.marginal("sim.compress_ratio", "swapped_kb")
    assert marg == {2.0: 170.0, 4.0: 140.25}
    assert result.pivot_n(["sim.compress_ratio"], "swapped_kb") == {
        (2.0,): 170.0,
        (4.0,): 140.25,
    }
    cube = result.pivot3("sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb")
    assert result.pivot_n(
        ["sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb"], "swapped_kb"
    ) == cube
    assert cube[(4.0, 1024, 600)] == 267.0
    assert result.pivot_n(
        ["sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb"], "swapped_kb"
    )[(2.0, 20, 500)] == 40.0

    # 与公共层直接调用一致
    direct = whatif_query.pivot_n(
        result.axis_names,
        result.axis_values,
        result.points,
        ["sim.compress_ratio"],
        "swapped_kb",
        canonicalize=lmkd_canonical,
        metric_value=lmkd_metric,
    )
    assert direct == result.pivot_n(["sim.compress_ratio"], "swapped_kb")

    # 新增能力：lmkd_whatif.WhatIfResult.pareto（此前只有 memcg_whatif 有）
    # 单指标：swapped_kb 最小的 (2.0, 20, 500)=40（p0 与 p1 同值，只留先出现的 p0）
    front_min = result.pareto(("swapped_kb",))
    assert [p.params for p in front_min] == [
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 500}
    ]
    # 双指标：zram 占用小但换出也少 → 只有 (40,20) 不被支配（其余点 swapped 更大且 zram 不小）
    front_two = result.pareto(("swapped_kb", "zram_used_kb"))
    assert [p.params for p in front_two] == [
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 500}
    ]
    assert front_two == whatif_query.pareto(
        result.points, ("swapped_kb", "zram_used_kb"), metric_value=lmkd_metric
    )
    # zram 越大越好：四档权衡前沿——(40,20) / (200,100) / (400,200) / (134,33)
    #   （p6 swapped 134 > 40 但 zram 33 > 20，与 p0 互不支配；p7 (267,66) 被 p2 (200,100) 支配）
    front_zram = result.pareto(("swapped_kb", "zram_used_kb"), maximize=("zram_used_kb",))
    assert [p.params for p in front_zram] == [
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 20, "sim.low_watermark_kb": 500},
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 500},
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600},
        {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 500},
    ]
    assert [p.summary["swapped_kb"] for p in front_zram] == [40, 200, 400, 134]
    assert [p.summary["zram_used_kb"] for p in front_zram] == [20, 100, 200, 33]
    assert front_zram == whatif_query.pareto(
        result.points,
        ("swapped_kb", "zram_used_kb"),
        maximize=("zram_used_kb",),
        metric_value=lmkd_metric,
    )
    # maximize swapped_kb：换出最多（400，ratio 2.0 装得下）的 (2.0, 1024, 600)
    front_max = result.pareto(("swapped_kb",), maximize=("swapped_kb",))
    assert [p.params for p in front_max] == [
        {"sim.compress_ratio": 2.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600}
    ]
    assert front_max[0].summary["swapped_kb"] == 400

    # pareto 校验（走查 H 全程无 kill → first_kill_step 为 None 不能进 pareto）
    with pytest.raises(ValueError, match="metrics 不能为空"):
        result.pareto(())
    with pytest.raises(ValueError, match="maximize"):
        result.pareto(("swapped_kb",), maximize=("zram_used_kb",))
    with pytest.raises(ValueError, match="未知指标"):
        result.pareto(("nope",))
    with pytest.raises(ValueError, match="None"):
        result.pareto(("first_kill_step",))

    # 其余查询回归不变
    ranked = result.score({"swapped_kb": 1.0, "zram_used_kb": 1.0})
    assert ranked[0][1] == 0.0 and ranked[-1][1] == 2.0
    assert ranked[0][0].params == {
        "sim.compress_ratio": 2.0,
        "sim.zram_limit_kb": 20,
        "sim.low_watermark_kb": 500,
    }
    assert result.find(
        {"sim.compress_ratio": 4.0, "sim.zram_limit_kb": 1024, "sim.low_watermark_kb": 600}
    ).summary["swapped_kb"] == 267
    with pytest.raises(ValueError, match="未知指标"):
        lmkd_metric(result.points[0], "nope")
