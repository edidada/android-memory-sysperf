"""最优性查询三入口接纳排序键表达式（`best_point` / `pareto` / `score`；7.66；knowledge/04 第 4.51 节）。

7.65 报告 §6 遗留第 2 条前半「最优性查询入口接纳排序键表达式」在 7.66 补上：

- 纯层（`whatif_query`）：`best_point` 的 `metric`、`pareto` 的 `metrics` / `maximize`、`score` 的 `weights` 键 / `maximize` 还接受
  7.65 的十类排序键表达式节点（可任意嵌套），三者各新增末尾可选参数 `axis_getter`（默认 `point_axis`）：节点先经
  `_normalize_rank_key` 归一 —— 折成指标名走指标名口径、折成数值常量每点同值、其余折叠后节点经 `sort_key_values` 在整个
  `points` 上求一条 `float` 列（`_metric_column`）；
- 辅助层：`_metric_column`（键 → 逐点原始列）、`_maximize_key_set`（`maximize` 单个节点等价只传一项的序列；字符串逐字符旧口径）、
  `_maximize_extra_error`（多余项报错：`maximize 含有不在 metrics / weights 中的指标: ...`，主语 `describe_sort_key`）；
- 六个结果类（lmkd / memcg / memcg_global what-if 与 cost_benefit / memcg_cost_benefit / memcg_global_cost_benefit 报告）：
  `best` / `pareto` / `score` 签名放宽为 `Any`，what-if 类函数体零改动（默认 `point_axis`）；报告类以 `(行, grid 点)` 对委托，
  `metric_getter=lambda pair, name: _row_metric(pair[0], name)`（或 `_view_metric(pair[0], name)`）、
  `axis_getter=lambda pair, axis: point_axis(pair[1], axis)`；返回原行对象 / 原有点对象。

走查 KH ~ KM（对应 knowledge/04 4.51.1）。
"""

from types import SimpleNamespace

from sysperf.cost_benefit import CostBenefitReport, run_cost_benefit_scan
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.lmkd_whatif import WhatIfResult, run_grid
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember
from sysperf.memcg_cost_benefit import MemcgCostBenefitReport, run_memcg_cost_benefit_scan
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig
from sysperf.memcg_global_cost_benefit import (
    MemcgGlobalCostBenefitReport,
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_filter import (
    MetricAggregate,
    MetricBinary,
    MetricCall,
    MetricGroupAggregate,
    MetricNeg,
    describe_sort_key,
    sort_key_values,
)
from sysperf.memcg_global_whatif import MemcgGlobalWhatIfResult, run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.whatif_query import best_point, pareto, score

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _type_err(fn) -> str:
    try:
        fn()
    except TypeError as exc:
        return str(exc)
    raise AssertionError("expected TypeError")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _names(points) -> list:
    return [p.name for p in points]


def _close(actual, expected, tol: float = 1e-9) -> bool:
    return abs(float(actual) - float(expected)) <= tol


def _close_seq(actual, expected, tol: float = 1e-9) -> bool:
    if len(actual) != len(expected):
        return False
    for a, b in zip(actual, expected):
        if isinstance(b, tuple):
            if not _close_seq(a, b, tol):
                return False
        elif not _close(a, b, tol):
            return False
    return True


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_sort_key / test_filter_nested_aggregate 同口径）
# ---------------------------------------------------------------------------


def _lmkd_base_config() -> SimConfig:
    return SimConfig(
        mem_total_kb=40_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        lmkd=LmkdConfig(kill_timeout_ms=0, medium_adj=800, critical_adj=0),
        swap_total_kb=0,
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=40.0, full_threshold=10.0, target_margin_kb=200
        ),
    )


def _lmkd_factory():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


LMKD_STEPS = [(0, 350), (1_000, 350)]
LMKD_AXES = {
    "backpressure.some_threshold": (40.0, 6.0),
    "ro.lmk.thrashing_limit": (50.0, 300.0),
}


def _walk_d_grid() -> WhatIfResult:
    return run_grid(_lmkd_base_config(), _lmkd_factory, LMKD_STEPS, LMKD_AXES, free_kb=600)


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


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _walk_o_grid() -> MemcgWhatIfResult:
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _cb_scan_cfg() -> SimConfig:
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
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0,
            compress_ms_per_mb=5.12,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _cb_proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


CB_STEPS = [(0, 350), (1_000, 350)]


def _walk_g_report() -> CostBenefitReport:
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        CB_STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _walk_q_report() -> MemcgCostBenefitReport:
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True):
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


def _cp_scan():
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _di_report():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cp_params(res):
    return [(p.params[MIN_ADJ], p.params[TIMEOUT]) for p in res.points]


# ---------------------------------------------------------------------------
# 合成点表与助手
# ---------------------------------------------------------------------------


def _nested_points():
    """合成 6 点表：g = X(a / b / e)、Y(c / d / f)；h = 1(a / c / e / f)、2(b / d)。

    kills [4, 8, 10, 9, 6, 3]、reclaimed [3, 2, 4, 1, 2, 5]、steps [2, 4, 2, 4, 2, 4]、free [10, 3, 5, 8, 6, 9]。
    """
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 4, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 2, "steps": 4, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 10, "reclaimed": 4, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 9, "reclaimed": 1, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 6, "reclaimed": 2, "steps": 2, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 3, "reclaimed": 5, "steps": 4, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _multi_edge_points():
    """双轴报错点表：("A",1) kills [2,4]；("A",2) kills 全 None；("B",1) kills [7,None]。"""
    rows = [
        ("ok1", {"g": "A", "h": 1}, {"kills": 2, "nil": None, "flag": True, "text": "x", "nan": float("nan"), "zero": 0}),
        ("ok2", {"g": "A", "h": 1}, {"kills": 4, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil1", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil2", {"g": "A", "h": 2}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one1", {"g": "B", "h": 1}, {"kills": 7, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one2", {"g": "B", "h": 1}, {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _flat_axis_points():
    """无 params、轴取值放在 summary 上的 5 点表（测试自定义 axis_getter）。"""
    rows = [
        ("p1", "X", 1, 5),
        ("p2", "X", 1, 7),
        ("p3", "X", 2, 4),
        ("p4", "Y", 1, 9),
        ("p5", "Y", 1, 3),
    ]
    return [SimpleNamespace(name=n, summary={"g": g, "h": h, "kills": k}) for n, g, h, k in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _synth_axis(point, name):
    return point.summary[name]


# ---------------------------------------------------------------------------
# 7.66：最优性查询三入口（best_point / pareto / score）接纳排序键表达式
# ---------------------------------------------------------------------------


def test_query_expr_pure_layer():
    """走查 KH：纯层 —— best_point / pareto / score 接纳排序键表达式节点（分组均值 / 逐点差 / 折指标名 / 折常量 / 自定义 axis_getter / 报错 / 空集）。"""
    pts = _nested_points()
    a, b, c, d, e, f = pts
    assert len(pts) == 6
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    diff = MetricBinary("-", "kills", G)
    zero = MetricBinary("-", "kills", "kills")
    # 先钉住两条表达式列：G = [6, 6, 22/3, 22/3, 6, 22/3]；kills − G = [−2, 2, 8/3, 5/3, 0, −13/3]
    assert _close_seq(
        sort_key_values(pts, G, metric_getter=_synth_getter),
        [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3],
    )
    assert _close_seq(
        sort_key_values(pts, diff, metric_getter=_synth_getter),
        [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3],
    )

    # 1) best_point：分组聚合（并列取先）/ 降序 / 指标名 / 折指标名 / 逐点差 / 折常量 / abs(-kills)
    assert best_point(pts, G, metric_value=_synth_getter) is a
    assert best_point(pts, G, minimize=False, metric_value=_synth_getter) is c
    assert best_point(pts, "kills", metric_value=_synth_getter) is f
    assert best_point(pts, "kills", minimize=False, metric_value=_synth_getter) is c
    assert best_point(pts, MetricBinary("+", "kills", 0), metric_value=_synth_getter) is f
    assert best_point(pts, diff, metric_value=_synth_getter) is f
    assert best_point(pts, diff, minimize=False, metric_value=_synth_getter) is c
    assert best_point(pts, zero, metric_value=_synth_getter) is a
    assert (
        best_point(
            pts, MetricCall("abs", MetricNeg("kills")), minimize=False, metric_value=_synth_getter
        )
        is c
    )

    # 自定义 axis_getter：无 params 点表（轴放 summary）；g=X 组 16/3、g=Y 组 6.0
    flat = _flat_axis_points()
    flat_g = MetricGroupAggregate("avg_by", "g", "kills")
    assert best_point(flat, flat_g, metric_value=_synth_getter, axis_getter=_synth_axis) is flat[0]
    assert (
        best_point(flat, flat_g, minimize=False, metric_value=_synth_getter, axis_getter=_synth_axis)
        is flat[3]
    )
    # kills − flat_g：p1 −1/3、p2 5/3、p3 −4/3、p4 3、p5 −3 → 最小 p5、最大 p4
    assert (
        best_point(
            flat,
            MetricBinary("-", "kills", flat_g),
            metric_value=_synth_getter,
            axis_getter=_synth_axis,
        )
        is flat[4]
    )
    assert (
        best_point(
            flat,
            MetricBinary("-", "kills", flat_g),
            minimize=False,
            metric_value=_synth_getter,
            axis_getter=_synth_axis,
        )
        is flat[3]
    )
    # 缺 axis_getter 时沿用 sort_key_values 文案
    assert (
        _val_err(lambda: best_point(flat, flat_g, metric_value=_synth_getter))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )

    # 2) pareto：分组聚合 × 逐点差双指标；maximize 序列 / 单个节点；折指标名 / 折常量 / 混合指标名
    assert pareto(pts, [G, diff], metric_value=_synth_getter) == [a, f]
    assert pareto(pts, [G, diff], maximize=[G], metric_value=_synth_getter) == [f]
    assert pareto(pts, [G, diff], maximize=G, metric_value=_synth_getter) == [f]
    # maximize 里放折叠等价的新节点对象（avg_by(g, kills * 1) → G）同样命中
    assert (
        pareto(
            pts,
            [G, diff],
            maximize=[MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))],
            metric_value=_synth_getter,
        )
        == [f]
    )
    assert pareto(pts, [MetricBinary("+", "kills", 0)], metric_value=_synth_getter) == [f]
    assert pareto(pts, [zero], metric_value=_synth_getter) == [a]
    assert pareto(pts, ["kills", G], metric_value=_synth_getter) == [a, f]
    assert pareto(pts, ["kills", zero], metric_value=_synth_getter) == [f]
    assert (
        pareto(
            pts,
            ["kills", G],
            maximize=[MetricBinary("+", "kills", 0), "kills"],
            metric_value=_synth_getter,
        )
        == pareto(pts, ["kills", G], maximize=["kills"], metric_value=_synth_getter)
    )
    # 自定义 axis_getter 的 pareto：flat 上 [flat_g, kills] → p3 (16/3, 4) 与 p5 (6, 3)
    assert _ids(pareto(flat, [flat_g, "kills"], metric_value=_synth_getter, axis_getter=_synth_axis)) == (
        id(flat[2]),
        id(flat[4]),
    )

    # 3) score：分组均值单指标 / 分组均值 + 指标名 / maximize 单个节点 / 折指标名 / 折常量 / 零权重
    r = score(pts, {G: 1.0}, metric_value=_synth_getter)
    assert all(isinstance(item, tuple) and len(item) == 2 for item in r)
    assert _names([p for p, _v in r]) == ["a", "b", "e", "c", "d", "f"]
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.0, 1.0, 1.0, 1.0], 1e-6)

    r = score(pts, {G: 1.0, "kills": 1.0}, metric_value=_synth_getter)
    assert _names([p for p, _v in r]) == ["a", "e", "b", "f", "d", "c"]
    assert _close_seq(
        [v for _p, v in r], [0.142857, 0.428571, 0.714286, 1.0, 1.857143, 2.0], 1e-6
    )

    r = score(pts, {G: 1.0}, maximize=[G], metric_value=_synth_getter)
    assert _names([p for p, _v in r]) == ["c", "d", "f", "a", "b", "e"]
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.0, 1.0, 1.0, 1.0], 1e-6)
    r = score(pts, {G: 1.0}, maximize=G, metric_value=_synth_getter)
    assert _names([p for p, _v in r]) == ["c", "d", "f", "a", "b", "e"]

    plain_kills = score(pts, {"kills": 1.0}, metric_value=_synth_getter)
    folded_kills = score(pts, {MetricBinary("+", "kills", 0): 1.0}, metric_value=_synth_getter)
    assert _names([p for p, _v in plain_kills]) == ["f", "a", "e", "b", "d", "c"]
    assert _close_seq(
        [v for _p, v in plain_kills], [0.0, 0.142857, 0.428571, 0.714286, 0.857143, 1.0], 1e-6
    )
    assert _names([p for p, _v in folded_kills]) == _names([p for p, _v in plain_kills])
    assert _close_seq(
        [v for _p, v in folded_kills], [v for _p, v in plain_kills], 1e-9
    )

    r = score(pts, {zero: 1.0}, metric_value=_synth_getter)
    assert _names([p for p, _v in r]) == ["a", "b", "c", "d", "e", "f"]
    assert _close_seq([v for _p, v in r], [0.0] * 6, 1e-6)

    r = score(pts, {G: 0.0, "kills": 1.0}, metric_value=_synth_getter)
    assert _names([p for p, _v in r]) == _names([p for p, _v in plain_kills])
    assert _close_seq([v for _p, v in r], [v for _p, v in plain_kills], 1e-9)

    r = score(flat, {flat_g: 1.0}, metric_value=_synth_getter, axis_getter=_synth_axis)
    assert _names([p for p, _v in r]) == ["p1", "p2", "p3", "p4", "p5"]
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.0, 1.0, 1.0], 1e-6)

    # 4) 空集 / 空 metrics / 空 weights / maximize 越界 / 权重校验 / 归一后重复键
    assert _val_err(lambda: best_point([], G, metric_value=_synth_getter)) == "points 不能为空"
    assert _val_err(lambda: best_point([], "kills", metric_value=_synth_getter)) == "points 不能为空"
    assert pareto([], [G], metric_value=_synth_getter) == []
    assert score([], {G: 1.0}, metric_value=_synth_getter) == []

    assert _val_err(lambda: pareto(pts, [], metric_value=_synth_getter)) == "metrics 不能为空"
    assert (
        _val_err(lambda: pareto(pts, [], maximize=["z"], metric_value=_synth_getter))
        == "metrics 不能为空"
    )
    assert _val_err(lambda: score(pts, {}, metric_value=_synth_getter)) == "weights 不能为空"
    assert (
        _val_err(lambda: score(pts, {}, maximize=["z"], metric_value=_synth_getter))
        == "weights 不能为空"
    )

    assert (
        _val_err(lambda: pareto(pts, [G], maximize="z", metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )
    assert (
        _val_err(lambda: pareto(pts, [G], maximize=["z"], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )
    assert (
        _val_err(lambda: pareto(pts, ["kills"], maximize=G, metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: avg_by(g, kills)"
    )
    assert (
        _val_err(lambda: pareto(pts, [G], maximize=[H], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: avg_by(h, kills)"
    )
    assert (
        _val_err(lambda: pareto(pts, [G], maximize=[zero], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 0.0"
    )
    # 多余项排序：指标名先于节点（[H, "z"] 先报 'z'）
    assert (
        _val_err(lambda: pareto(pts, [G, "kills"], maximize=[H, "z"], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )

    assert (
        _val_err(lambda: score(pts, {G: -1.0}, metric_value=_synth_getter))
        == "权重 'avg_by(g, kills)' 不能为负: -1.0"
    )
    assert (
        _val_err(lambda: score(pts, {G: "x"}, metric_value=_synth_getter))
        == "权重 'avg_by(g, kills)' 不是数值: 'x'"
    )
    assert (
        _val_err(lambda: score(pts, {G: True}, metric_value=_synth_getter))
        == "权重 'avg_by(g, kills)' 不是数值: True"
    )
    assert (
        _val_err(lambda: score(pts, {G: 1.0}, maximize=[H], metric_value=_synth_getter))
        == "maximize 含有不在 weights 中的指标: avg_by(h, kills)"
    )
    assert (
        _val_err(lambda: score(pts, {"kills": 1.0}, maximize=H, metric_value=_synth_getter))
        == "maximize 含有不在 weights 中的指标: avg_by(h, kills)"
    )
    # 归一后重复键：kills + 0 → 'kills'；avg_by(g, kills * 1) → avg_by(g, kills)；kills * 0 → 0.0
    assert (
        _val_err(
            lambda: score(
                pts, {"kills": 1.0, MetricBinary("+", "kills", 0): 2.0}, metric_value=_synth_getter
            )
        )
        == "weights 含有重复指标 'kills'"
    )
    assert (
        _val_err(
            lambda: score(
                pts,
                {
                    G: 1.0,
                    MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1)): 2.0,
                },
                metric_value=_synth_getter,
            )
        )
        == "weights 含有重复指标 avg_by(g, kills)"
    )
    assert (
        _val_err(
            lambda: score(
                pts,
                {zero: 1.0, MetricBinary("*", "kills", 0): 2.0},
                metric_value=_synth_getter,
            )
        )
        == "weights 含有重复指标 0.0"
    )
    # 校验顺序：权重先于 maximize（score）；metrics 先于 maximize（pareto）
    assert (
        _val_err(
            lambda: score(pts, {"kills": -1.0}, maximize=["zz"], metric_value=_synth_getter)
        )
        == "权重 'kills' 不能为负: -1.0"
    )
    assert (
        _val_err(lambda: pareto(pts, [], maximize=["zz"], metric_value=_synth_getter))
        == "metrics 不能为空"
    )


def test_query_expr_on_walkthrough_d_lmkd():
    """走查 KI：走查 D（lmkd 2×2 4 点）—— WhatIfResult.best / pareto / score 接纳分组聚合 / 常量 / 裸指标键。"""
    res = _walk_d_grid()
    assert len(res) == 4 and isinstance(res, WhatIfResult)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    # 组 SOME=40 → (1 + 0)/2 = 0.5；组 SOME=6 → 0.0，列 [0.5, 0.5, 0.0, 0.0]

    # 1) best：分组均值升 / 降序；指标名；常量（保先 P0）；avg(first_kill_step) 只取有值 P0 → 2.0 恒值保先
    assert _ids([res.best(G_SOME)]) == (id(p2),)
    assert _ids([res.best(G_SOME, minimize=False)]) == (id(p0),)
    assert _ids([res.best("kills")]) == (id(p1),)
    assert _ids([res.best("kills", minimize=False)]) == (id(p0),)
    assert _ids([res.best(MetricBinary("-", "kills", "kills"))]) == (id(p0),)
    assert _ids([res.best(MetricAggregate("avg", "first_kill_step"))]) == (id(p0),)

    # 2) pareto：分组均值 × 裸指标；maximize 序列 / 单个节点 / 折叠节点；单指标 max 只留先出现
    assert _ids(res.pareto(["kills", G_SOME])) == (id(p2),)
    assert _ids(res.pareto(["kills", G_SOME], maximize=["kills"])) == (id(p0), id(p2))
    assert _ids(res.pareto([G_SOME, "kills"], maximize=["kills"])) == (id(p0), id(p2))
    # 字符串 maximize 沿旧口径逐字符（"kills" -> k / i / l / s），首个多余项按名字排序报 i
    assert (
        _val_err(lambda: res.pareto([G_SOME, "kills"], maximize="kills"))
        == "maximize 含有不在 metrics 中的指标: 'i'"
    )
    assert _ids(
        res.pareto([G_SOME, "kills"], maximize=[MetricBinary("+", "kills", 0)])
    ) == (id(p0), id(p2))
    assert _ids(res.pareto([G_SOME], maximize=[G_SOME])) == (id(p0),)
    assert _ids(res.pareto(["kills"], maximize=[MetricBinary("+", "kills", 0)])) == (id(p0),)
    assert _ids(res.pareto([MetricBinary("-", "kills", "kills")])) == (id(p0),)

    # 3) score：分组均值单指标 / 混合权重 / maximize 单节点 / 折叠等价节点
    r = res.score({G_SOME: 1.0})
    assert _ids([p for p, _v in r]) == (id(p2), id(p3), id(p0), id(p1))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 1.0], 1e-6)

    r = res.score({"kills": 1.0, G_SOME: 1.0})
    assert _ids([p for p, _v in r]) == (id(p2), id(p3), id(p1), id(p0))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 2.0], 1e-6)

    r = res.score({G_SOME: 1.0}, maximize=[G_SOME])
    assert _ids([p for p, _v in r]) == (id(p0), id(p1), id(p2), id(p3))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 1.0], 1e-6)

    folded = MetricGroupAggregate("avg_by", SOME, MetricBinary("*", "kills", 1))
    assert _ids([p for p, _v in res.score({folded: 1.0})]) == _ids(
        [p for p, _v in res.score({G_SOME: 1.0})]
    )

    # 4) 报错：表达式内 None 走算术文案；指标名 None 走旧文案；maximize 越界
    assert (
        _val_err(lambda: res.best(MetricBinary("+", "first_kill_step", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.pareto([MetricBinary("+", "first_kill_step", 1)]))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.score({MetricBinary("+", "first_kill_step", 1): 1.0}))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.best("first_kill_step"))
        == "指标 'first_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: res.pareto(["first_kill_step", "kills"]))
        == "指标 'first_kill_step' 在该点为 None，无法比较"
    )
    assert (
        _val_err(lambda: res.score({"first_kill_step": 1.0, "kills": 1.0}))
        == "指标 'first_kill_step' 在该点为 None，无法评分"
    )
    assert (
        _val_err(lambda: res.pareto([G_SOME], maximize=["kills"]))
        == "maximize 含有不在 metrics 中的指标: 'kills'"
    )
    H_SOME = MetricGroupAggregate("avg_by", SOME, "first_kill_step")
    assert (
        _val_err(lambda: res.pareto([G_SOME], maximize=H_SOME))
        == f"maximize 含有不在 metrics 中的指标: {describe_sort_key(H_SOME)}"
    )

    # 5) 原结果不被修改
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.values("kills") == [1, 0, 0, 0]


def test_query_expr_on_walkthrough_o_memcg():
    """走查 KJ：走查 O（memcg 6 点 3×2）—— MemcgWhatIfResult.best / pareto / score 接纳分组均值等表达式键。"""
    o = _walk_o_grid()
    assert len(o) == 6 and isinstance(o, MemcgWhatIfResult)
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points
    G_O = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    # 组 0 → 2 700.0；组 1 000 → (2 900 + 3 350)/2 = 3 125.0；组 1 600 → (2 900 + 3 200)/2 = 3 050.0

    # 1) best：分组均值升 / 降序；free_kb 升 / 降序
    assert _ids([o.best(G_O)]) == (id(o0),)
    assert _ids([o.best(G_O, minimize=False)]) == (id(o2),)
    assert _ids([o.best("free_kb")]) == (id(o0),)
    assert _ids([o.best("free_kb", minimize=False)]) == (id(o3),)

    # 2) pareto：[G_O, free_kb] 全 minimize → O0（两列同时最小，支配其余 5 点）；
    #    maximize=[G_O] → O0（free 最小）与 O2（G 最大且 free 2 900 仅在 G=3 125 组内最小）
    assert _ids(o.pareto([G_O, "free_kb"])) == (id(o0),)
    assert _ids(o.pareto([G_O, "free_kb"], maximize=[G_O])) == (id(o0), id(o2))
    assert _ids(o.pareto([G_O, "free_kb"], maximize=G_O)) == (id(o0), id(o2))
    # maximize=["free_kb"]：(G, −free) → O0 (2 700, −2 700)、O3 (3 125, −3 350)、O5 (3 050, −3 200) 互不支配
    assert _ids(o.pareto([G_O, "free_kb"], maximize=["free_kb"])) == (id(o0), id(o3), id(o5))

    # 3) score：G_O 单指标（0 / 350/425 / 1）/ + free_kb 混合 / maximize 单节点
    r = o.score({G_O: 1.0})
    assert _ids([p for p, _v in r]) == (id(o0), id(o1), id(o4), id(o5), id(o2), id(o3))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.823529, 0.823529, 1.0, 1.0], 1e-6)

    r = o.score({G_O: 1.0, "free_kb": 1.0})
    assert _ids([p for p, _v in r]) == (id(o0), id(o1), id(o4), id(o2), id(o5), id(o3))
    # O4：14/17 + 4/13 = 1.1312217 → 1.131222；O2：1 + 4/13 = 1.307692；O5：14/17 + 10/13 = 1.59276；O3：2.0
    assert _close_seq(
        [v for _p, v in r], [0.0, 0.0, 1.131222, 1.307692, 1.59276, 2.0], 1e-6
    )

    r = o.score({G_O: 1.0}, maximize=[G_O])
    assert _ids([p for p, _v in r]) == (id(o2), id(o3), id(o4), id(o5), id(o0), id(o1))
    # maximize：O4/O5 → (3 125 − 3 050)/425 = 75/425 = 0.176471
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 0.176471, 0.176471, 1.0, 1.0], 1e-6)

    folded = MetricGroupAggregate("avg_by", BG_HIGH, MetricBinary("*", "free_kb", 1))
    assert _ids([p for p, _v in o.score({folded: 1.0})]) == _ids(
        [p for p, _v in o.score({G_O: 1.0})]
    )

    # 4) 报错：表达式内 None 走算术文案；指标名 None 走旧「无法比较 / 无法评分」文案
    assert (
        _val_err(lambda: o.best(MetricBinary("+", "first_oom_kill_step", 1)))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: o.pareto([MetricBinary("+", "first_oom_kill_step", 1)]))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: o.score({MetricBinary("+", "first_oom_kill_step", 1): 1.0}))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: o.best("first_oom_kill_step"))
        == "指标 'first_oom_kill_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: o.pareto(["first_oom_kill_step", "free_kb"]))
        == "指标 'first_oom_kill_step' 在该点为 None，无法比较"
    )
    assert (
        _val_err(lambda: o.score({"first_oom_kill_step": 1.0, "free_kb": 1.0}))
        == "指标 'first_oom_kill_step' 在该点为 None，无法评分"
    )
    assert _val_err(lambda: o.best("bogus")) == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"

    # 5) 原结果不被修改
    assert len(o) == 6
    assert _ids(o.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]


def test_query_expr_on_global_walkthrough_cp_and_di():
    """走查 KK：整机联动 —— CP 2×2 网格与 DI 3 行报告上，best / pareto / score 接纳分组聚合键。"""
    # ---- CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4 and isinstance(res, MemcgGlobalWhatIfResult)
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    p0, p1, p2, p3 = res.points
    G_CP = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    # 组 800 → (0 + 2)/2 = 1.0；组 850 → (3 + 3)/2 = 3.0，列 [1, 1, 3, 3]

    assert _ids([res.best(G_CP)]) == (id(p0),)
    assert _ids([res.best(G_CP, minimize=False)]) == (id(p2),)
    assert _ids([res.best("lmkd_blocked_steps")]) == (id(p0),)
    assert _ids([res.best("lmkd_blocked_steps", minimize=False)]) == (id(p2),)

    assert _ids(res.pareto([G_CP, "lmkd_blocked_steps"])) == (id(p0),)
    assert _ids(res.pareto([G_CP, "lmkd_blocked_steps"], maximize=[G_CP])) == (id(p0), id(p2))
    assert _ids(res.pareto([G_CP, "lmkd_blocked_steps"], maximize=G_CP)) == (id(p0), id(p2))

    r = res.score({G_CP: 1.0})
    assert _ids([p for p, _v in r]) == (id(p0), id(p1), id(p2), id(p3))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 1.0], 1e-6)
    r = res.score({G_CP: 1.0}, maximize=G_CP)
    assert _ids([p for p, _v in r]) == (id(p2), id(p3), id(p0), id(p1))
    assert _close_seq([v for _p, v in r], [0.0, 0.0, 1.0, 1.0], 1e-6)

    assert (
        _val_err(lambda: res.best("first_under_min_step"))
        == "指标 'first_under_min_step' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: res.pareto([G_CP], maximize=["bogus"]))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]

    # ---- DI 3 行报告 ----
    rep = _di_report()
    assert len(rep) == 3 and isinstance(rep, MemcgGlobalCostBenefitReport)
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    r0, r1, r2 = rep.rows
    G_DI = MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_blocked_steps")
    # 每个 timeout 各 1 行 → 组值即该行自身：0 / 2 / 3

    front = rep.pareto([G_DI, "lmkd_kills"])
    assert _ids(front) == (id(r0), id(r2))
    assert _ids(rep.pareto([G_DI, "lmkd_blocked_steps"], maximize=[G_DI])) == (
        id(r0),
        id(r1),
        id(r2),
    )
    assert _ids(rep.pareto([G_DI, "lmkd_blocked_steps"], maximize=G_DI)) == (
        id(r0),
        id(r1),
        id(r2),
    )

    ranked = rep.score({G_DI: 1.0, "lmkd_kills": 1.0})
    assert _ids([row for row, _v in ranked]) == (id(r0), id(r2), id(r1))
    # r0：blocked 0 + kills 2 → 0 + 1 = 1.0；r2：1 + 0 = 1.0；r1：2/3 + 1 = 1.666667
    assert _close_seq([v for _r, v in ranked], [1.0, 1.0, 1.666667], 1e-6)

    folded = rep.score({MetricBinary("+", "lmkd_kills", 0): 1.0})
    assert _ids([row for row, _v in folded]) == (id(r2), id(r0), id(r1))
    assert _close_seq([v for _r, v in folded], [0.0, 1.0, 1.0], 1e-6)

    assert (
        _val_err(lambda: rep.pareto(["bogus"]))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.score({"bogus": 1.0}))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.pareto([G_DI], maximize=["bogus"]))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert (
        _val_err(lambda: rep.score({G_DI: 1.0}, maximize=["bogus"]))
        == "maximize 含有不在 weights 中的指标: 'bogus'"
    )
    assert (
        _val_err(lambda: rep.pareto([G_DI], maximize=[G_CP]))
        == f"maximize 含有不在 metrics 中的指标: {describe_sort_key(G_CP)}"
    )

    assert len(rep) == 3
    assert _ids(rep.rows) == (id(r0), id(r1), id(r2))
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]


def test_query_expr_on_cost_benefit_walkthrough_g_and_q():
    """走查 KL：两类代价-收益报告（G 4 行 lmkd / Q 12 行 cgroup）—— pareto / score 接纳分组均值键。"""
    # ---- G：CostBenefitReport 4 行 ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    r0, r1, r2, r3 = cb.rows
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    g_avg = MetricGroupAggregate("avg_by", SOME, "peak_some")
    # some=6 → (23 + 26)/2 = 24.5；some=20 → (30 + 33)/2 = 31.5，列 [24.5, 24.5, 31.5, 31.5]

    assert _ids(cb.pareto([g_avg, "peak_some"])) == (id(r0),)
    assert _ids(cb.pareto([g_avg, "peak_some"], maximize=[g_avg])) == (id(r0), id(r2))
    assert _ids(cb.pareto([g_avg, "peak_some"], maximize=g_avg)) == (id(r0), id(r2))
    # 单指标 maximize：g_avg 越大越好 -> r2 / r3 同为 31.5，并列只留先出现的 r2
    assert _ids(cb.pareto([g_avg], maximize=[g_avg])) == (id(r2),)

    ranked = cb.score({g_avg: 1.0})
    assert _ids([row for row, _v in ranked]) == (id(r0), id(r1), id(r2), id(r3))
    assert _close_seq([v for _r, v in ranked], [0.0, 0.0, 1.0, 1.0], 1e-6)

    ranked = cb.score({"peak_some": 1.0, g_avg: 1.0})
    assert _ids([row for row, _v in ranked]) == (id(r0), id(r1), id(r2), id(r3))
    # r0 0；r1 (26−23)/10 = 0.3；r2 0.7 + 1 = 1.7；r3 1 + 1 = 2.0
    assert _close_seq([v for _r, v in ranked], [0.0, 0.3, 1.7, 2.0], 1e-6)

    ranked = cb.score({g_avg: 1.0}, maximize=[g_avg])
    assert _ids([row for row, _v in ranked]) == (id(r2), id(r3), id(r0), id(r1))
    assert _close_seq([v for _r, v in ranked], [0.0, 0.0, 1.0, 1.0], 1e-6)

    folded = MetricGroupAggregate("avg_by", SOME, MetricBinary("*", "peak_some", 1))
    assert _ids([row for row, _v in cb.score({folded: 1.0})]) == (id(r0), id(r1), id(r2), id(r3))

    assert (
        _val_err(lambda: cb.pareto([g_avg], maximize=["peak_some"]))
        == "maximize 含有不在 metrics 中的指标: 'peak_some'"
    )
    assert (
        _val_err(lambda: cb.score({g_avg: 1.0}, maximize=["peak_some"]))
        == "maximize 含有不在 weights 中的指标: 'peak_some'"
    )
    assert _val_err(lambda: cb.pareto(["bogus"])) == "未知的 CostBenefitRow 指标 'bogus'"
    assert _val_err(lambda: cb.score({"bogus": 1.0})) == "未知的 CostBenefitRow 指标 'bogus'"
    assert cb.some_thresholds == (6.0, 20.0)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))

    # ---- Q：MemcgCostBenefitReport 12 行 ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    R = mq.rows
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    g_rec = MetricGroupAggregate("avg_by", BG_HIGH, "total_reclaimed_kb")
    # high=0 → 0.0（行 0~3）；high=1 000 → 650.0（行 4~7）；high=1 600 → 500.0（行 8~11）

    assert _ids(mq.pareto([g_rec, "total_reclaimed_kb"])) == (id(R[0]),)
    assert _ids(mq.pareto([g_rec, "total_reclaimed_kb"], maximize=[g_rec])) == (
        id(R[0]),
        id(R[4]),
    )
    assert _ids(mq.pareto([g_rec, "total_reclaimed_kb"], maximize=g_rec)) == (
        id(R[0]),
        id(R[4]),
    )

    ranked = mq.score({g_rec: 1.0})
    assert _ids([row for row, _v in ranked]) == tuple(
        id(R[i]) for i in (0, 1, 2, 3, 8, 9, 10, 11, 4, 5, 6, 7)
    )
    # high=0 → 0.0；high=1 600 → 500/650 = 0.769231；high=1 000 → 1.0
    assert _close_seq(
        [v for _r, v in ranked],
        [0.0, 0.0, 0.0, 0.0, 0.769231, 0.769231, 0.769231, 0.769231, 1.0, 1.0, 1.0, 1.0],
        1e-6,
    )

    mx = mq.score({"total_reclaimed_kb": 1.0}, maximize=["total_reclaimed_kb"])
    assert _ids([row for row, _v in mx]) == tuple(
        id(R[i]) for i in (6, 7, 10, 11, 4, 5, 8, 9, 0, 1, 2, 3)
    )
    # 1 100 → 0.0（行 6/7）；800 → 300/1 100 = 0.272727（行 10/11）；200 → 900/1 100 = 0.818182（行 4/5/8/9）；0 → 1.0（行 0~3）
    assert _close_seq(
        [v for _r, v in mx],
        [
            0.0, 0.0, 0.272727, 0.272727,
            0.818182, 0.818182, 0.818182, 0.818182,
            1.0, 1.0, 1.0, 1.0,
        ],
        1e-6,
    )

    folded = mq.score({MetricBinary("+", "total_reclaimed_kb", 0): 1.0}, maximize=["total_reclaimed_kb"])
    assert _ids([row for row, _v in folded]) == _ids([row for row, _v in mx])
    assert _close_seq([v for _r, v in folded], [v for _r, v in mx], 1e-9)

    msg = _val_err(lambda: mq.pareto(["bogus"]))
    assert msg.startswith("未知的 MemcgCostBenefitRow 指标") and "'bogus'" in msg
    assert (
        _val_err(lambda: mq.pareto([g_rec], maximize=["bogus"]))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert (
        _val_err(lambda: mq.score({g_rec: 1.0}, maximize=["bogus"]))
        == "maximize 含有不在 weights 中的指标: 'bogus'"
    )
    assert (
        _val_err(lambda: mq.pareto(["total_reclaimed_kb", g_rec], maximize=[g_rec, "bogus"]))
        == "maximize 含有不在 metrics 中的指标: 'bogus'"
    )

    assert len(mq) == 12
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))


def test_query_expr_legacy_contracts_and_errors():
    """走查 KM：旧口径回归 —— 指标名路径文案逐字不变、None / 非数值 / 未知指标 / 字符串 maximize 逐字符 / 非可迭代 maximize / 校验顺序。"""
    pts = _nested_points()
    edge = _multi_edge_points()
    a, _b, _c, _d, _e, _f = pts

    # 1) best_point：指标名 None 旧文案；表达式内 None 算术文案；非数值文案；NaN 旧口径（不额外报 NaN）
    assert (
        _val_err(lambda: best_point(edge, "kills", metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None（如无 kill 时 first_kill_step），无法比较"
    )
    assert (
        _val_err(lambda: best_point(edge, MetricBinary("+", "kills", 1), metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: best_point(edge, "text", metric_value=_synth_getter))
        == "指标 'text' 不是数值: 'x'"
    )
    assert (
        _val_err(lambda: best_point(edge, MetricBinary("+", "flag", 1), metric_value=_synth_getter))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    # 旧口径：首点 nan 作为初始最优，后续 1.0 < nan 为 False → 保留首点 ok1
    assert best_point(edge, "nan", metric_value=_synth_getter) is edge[0]

    # 2) pareto / score：指标名路径（全 str 走旧路径）文案逐字不变
    assert (
        _val_err(lambda: pareto(edge, ["kills"], metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，无法比较"
    )
    assert (
        _val_err(lambda: pareto(edge, ["kills", "text"], metric_value=_synth_getter))
        == "指标 'text' 不是数值: 'x'"
    )
    assert (
        _val_err(lambda: pareto(edge, [MetricBinary("+", "kills", 1)], metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: score(edge, {"kills": 1.0}, metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，无法评分"
    )
    assert (
        _val_err(lambda: score(edge, {"text": 1.0}, metric_value=_synth_getter))
        == "指标 'text' 不是数值: 'x'"
    )
    assert (
        _val_err(lambda: score(edge, {MetricBinary("+", "kills", 1): 1.0}, metric_value=_synth_getter))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: score(
                edge, {MetricBinary("+", "kills", 1): 1.0, "g_avg": 2.0}, metric_value=_synth_getter
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    # 空串 / 未知指标走旧路径
    assert (
        _val_err(lambda: score(edge, {"bogus": 1.0}, metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: pareto(edge, ["bogus"], metric_value=_synth_getter))
        == "未知指标 'bogus'"
    )
    assert (
        _val_err(lambda: score(edge, {"": 1.0}, metric_value=_synth_getter)) == "未知指标 ''"
    )

    # 3) 权重校验文案（字符串键逐字旧口径）
    assert (
        _val_err(lambda: score(pts, {"kills": True}, metric_value=_synth_getter))
        == "权重 'kills' 不是数值: True"
    )
    assert (
        _val_err(lambda: score(pts, {"kills": "1"}, metric_value=_synth_getter))
        == "权重 'kills' 不是数值: '1'"
    )
    assert (
        _val_err(lambda: score(pts, {"kills": -0.5}, metric_value=_synth_getter))
        == "权重 'kills' 不能为负: -0.5"
    )
    assert (
        _val_err(lambda: score(pts, {"kills": None}, metric_value=_synth_getter))
        == "权重 'kills' 不是数值: None"
    )

    # 4) maximize：字符串逐字符（旧行为）；非可迭代非节点 TypeError（旧行为）；节点不在集合内文案
    assert (
        _val_err(lambda: pareto(pts, ["kills"], maximize="ab", metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'a'"
    )
    assert (
        _val_err(lambda: pareto(pts, ["kills"], maximize=["z"], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )
    _type_err(lambda: pareto(pts, ["kills"], maximize=5, metric_value=_synth_getter))
    _type_err(lambda: score(pts, {"kills": 1.0}, maximize=True, metric_value=_synth_getter))

    # 5) 字符串指标名与折叠等价节点的行为一致（fold 指标名等价）；权重 int 允许（float() 转换）
    assert score(pts, {"kills": 1}, metric_value=_synth_getter) == score(
        pts, {"kills": 1.0}, metric_value=_synth_getter
    )
    assert score(pts, {MetricBinary("+", "kills", 0): 1.0}, metric_value=_synth_getter) == score(
        pts, {"kills": 1.0}, metric_value=_synth_getter
    )
    assert pareto(pts, [MetricBinary("+", "kills", 0)], metric_value=_synth_getter) == pareto(
        pts, ["kills"], metric_value=_synth_getter
    )
    assert best_point(pts, MetricBinary("+", "kills", 0), metric_value=_synth_getter) is best_point(
        pts, "kills", metric_value=_synth_getter
    )

    # 6) 走查 D 旧口径回归：字符串键在三个入口的结果与 7.65 前一致（返回原有点对象）
    res = _walk_d_grid()
    p0, p1, p2, p3 = res.points
    assert _ids(res.pareto(["kills"])) == (id(p1),)
    assert _ids(res.pareto(["kills"], maximize=["kills"])) == (id(p0),)
    ranked = res.score({"kills": 1.0})
    assert _ids([p for p, _v in ranked]) == (id(p1), id(p2), id(p3), id(p0))
    assert _close_seq([v for _p, v in ranked], [0.0, 0.0, 0.0, 1.0], 1e-6)
    assert (
        _val_err(lambda: res.pareto(["kills", "first_kill_step"]))
        == "指标 'first_kill_step' 在该点为 None，无法比较"
    )
    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    assert (
        describe_sort_key(G_SOME).startswith("avg_by(") and "kills" in describe_sort_key(G_SOME)
    )
    mx_msg = f"maximize 含有不在 metrics 中的指标: {describe_sort_key(G_SOME)}"
    assert _val_err(lambda: res.pareto(["kills"], maximize=[G_SOME])) == mx_msg
    assert _val_err(lambda: res.pareto(["kills"], maximize=G_SOME)) == mx_msg
    assert _val_err(lambda: res.score({"kills": 1.0}, maximize=G_SOME)) == (
        f"maximize 含有不在 weights 中的指标: {describe_sort_key(G_SOME)}"
    )
    assert _ids([res.best("kills")]) == (id(p1),)

    # 空入参旧口径（metrics / weights 不能为空）
    assert _val_err(lambda: res.best("bogus")) == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    assert _val_err(lambda: res.pareto([])) == "metrics 不能为空"
    assert _val_err(lambda: res.score({})) == "weights 不能为空"
