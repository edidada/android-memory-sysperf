"""分组聚合结果再聚合（嵌套聚合输入；7.64；knowledge/04 第 4.49 节）。

7.63 报告 §6 遗留第 1 条前半「分组聚合（含多轴）结果仍不能再聚合（如 `wquantile_by(g, avg_by((g, h), kills), steps, 50)`）」
在 7.64 补上：

- `_check_aggregate_input` 放宽：四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` /
  `MetricGroupWeighted`，直接传入或出现在表达式里）**可以**作任何聚合节点（`MetricAggregate` / `MetricQuantile` / `MetricWeighted` /
  四类分组节点）的输入；标量聚合 `MetricAggregate` / `MetricQuantile` / `MetricWeighted` 仍拒（直接或递归出现在输入表达式里，
  含与分组节点混写如 `avg(abs(avg_by(g, kills) - avg(kills)))`），报错文案逐字不变
  「聚合函数的输入不能再嵌套聚合函数，得到 ...」；权重仍拒任何聚合（含分组节点）；`count` / `count_by` 仍只收指标名；
- 求值：`compute_aggregates` 按后序收集（`_collect_arith_aggregates` 先递归输入再追加自己，同一内层节点多处引用只收一次），
  并把已求出的 `aggregates` / `get_axis` 透传给各求值函数；`_collect_operand_numbers` / `_weighted_point_value` 的逐点表达式分支
  透传给 `_arith_value`，内层分组节点逐点取所在组的组值（外层的聚合基准仍是整个候选点集）；
- 边界语义：无 `aggregates` 直接调用 `_aggregate_value` 等求嵌套输入 → 内层报
  `分组聚合 avg_by(g, kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；
  空候选点集时内层表 `{}`、外层（输入为分组节点 / 表达式）没有任何数值报
  `聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）`；外层是分组节点时空点集仍返回 `{}`；
- 描述 / 归一 / 折叠 / 六个 `filter_grid` 一行不改即受益：`_describe_arith` 递归拼出 `avg(avg_by(g, kills))`、
  `quantile(avg_by((g, h), kills), 50)`、`wavg(avg_by(g, kills), steps)`、`avg_by(g, min_by(h, kills))`、
  `wquantile_by(g, avg_by((g, h), kills), steps, 50)` 等；`normalize_filter` / `fold_constants` 只折内层
  （`avg(avg_by(g, kills * 1))` → `avg(avg_by(g, kills))`）；顶层直接传外层节点报
  `聚合节点 avg(avg_by(g, kills)) 不能直接作为过滤条件，请用 MetricCompare 比较`；
- 有意不做：分组节点作权重（仍拒）、`count(avg_by(...))` / `count_by(g, avg_by(...))`、标量聚合作输入、分组结果作 `top_grid*`
  排序键（§6 遗留第 1 条后半）、`x / x` 等反例、CSE、`MetricCompare` 常量布尔化（均留给后续）。

走查 JV ~ KA（对应 knowledge/04 4.49.1）。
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
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    MetricNeg,
    MetricQuantile,
    MetricWeighted,
    _aggregate_value,
    _arith_value,
    _check_aggregate_input,
    _collect_arith_aggregates,
    _collect_operand_numbers,
    _contains_aggregate,
    _contains_scalar_aggregate,
    _describe_arith,
    _group_aggregate_value,
    _weighted_point_value,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    fold_constants,
    normalize_filter,
    point_axis,
)
from sysperf.memcg_global_whatif import MemcgGlobalWhatIfResult, run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
SWAP_COST_CB = "swap_cost.swap_cost_some_per_mb"
BG_HIGH = "group.bg.high_kb"
ZRAM = "memcg.zram_limit_kb"
APP_MAX = "group.app.max_kb"
CR = "memcg.compress_ratio"
MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"
PROTECT = "link.protect_low"


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _names(points) -> list:
    return [p.name for p in points]


def _close(actual, expected, tol: float = 1e-9) -> bool:
    return abs(float(actual) - float(expected)) <= tol


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_call_rewrite 同口径）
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


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


N_STEPS = [
    (0, [MemcgCharge(303, file_kb=300)]),
    (1_000, [MemcgCharge(301, anon_kb=500)]),
    (2_000, [MemcgCharge(301, anon_kb=500)]),
    (3_000, [MemcgCharge(301, anon_kb=100)]),
    (4_000, []),
]


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def _walk_o_grid() -> MemcgWhatIfResult:
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _walk_p_grid() -> MemcgWhatIfResult:
    return run_memcg_grid(
        _n_groups(),
        _n_members,
        N_STEPS,
        {"group.app.max_kb": [0, 1_300, 1_600], "memcg.compress_ratio": [2.0, 4.0]},
        config=_n_config(),
        free_kb=4_000,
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


def _agg_map(expr, points, **kwargs):
    getter = kwargs.pop("metric_getter", _synth_getter)
    return compute_aggregates(expr, points, metric_getter=getter, **kwargs)


def _node_val(node, points, **kwargs):
    got = _agg_map(MetricCompare(node, ">=", 0), points, **kwargs)
    # 7.64：`compute_aggregates` 按键的后序收集顺序返回（内层聚合在前、`node` 总在最后）
    assert list(got) and list(got)[-1] == node
    return got[node]


def _pure_ids(points, where):
    kept = filter_by_metrics(points, where, metric_getter=_synth_getter)
    return _names(kept)


# ---------------------------------------------------------------------------
# 7.64：分组聚合结果再聚合（嵌套聚合输入）
# ---------------------------------------------------------------------------


def test_nested_aggregate_pure_layer():
    """走查 JV：纯层 —— 放宽 / 仍拒 / 描述 / 归一折叠 / 后序求值 / 空集与无上下文报错 / 自定义 axis_getter / filter_by_metrics。"""
    pts = _nested_points()
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    GH = MetricGroupAggregate("avg_by", ("g", "h"), "kills")

    # 1) 旧分组表口径不变
    assert _node_val(G, pts) == {"X": 6.0, "Y": 22 / 3}
    assert _node_val(H, pts) == {1: 23 / 4, 2: 17 / 2}
    assert _node_val(GH, pts) == {
        ("X", 1): 5.0,
        ("X", 2): 8.0,
        ("Y", 1): 6.5,
        ("Y", 2): 9.0,
    }

    # 2) 允许：四类分组节点作输入（直接传入 / 出现在表达式里），外层任意聚合节点
    n_avg = MetricAggregate("avg", G)
    n_min = MetricAggregate("min", G)
    n_max = MetricAggregate("max", G)
    n_med = MetricAggregate("median", G)
    assert n_avg.metric is G
    assert n_min.metric is G
    assert MetricQuantile(G, 50).metric is G
    assert MetricWeighted("wavg", G, "steps").metric is G
    assert MetricAggregate("avg", MetricCall("abs", G)).metric == MetricCall("abs", G)
    assert MetricAggregate("avg", MetricBinary("+", G, 1)).metric == MetricBinary("+", G, 1)
    assert MetricGroupAggregate("avg_by", "g", G).metric is G
    assert MetricGroupAggregate("avg_by", "g", GH).metric is GH
    assert MetricGroupQuantile("h", G, 50).metric is G
    assert MetricGroupWeighted("wavg_by", "h", G, "steps").metric is G
    assert MetricGroupWeightedQuantile("g", GH, "steps", 50).metric is GH
    assert MetricGroupWeightedQuantile(
        "g", MetricGroupWeighted("wavg_by", "h", "kills", "steps"), "steps", 50
    ).metric == MetricGroupWeighted("wavg_by", "h", "kills", "steps")

    # 3) _contains_aggregate（含任意七类）与 _contains_scalar_aggregate（只认三类标量聚合）
    assert _contains_aggregate(G) is True
    assert _contains_aggregate(MetricBinary("+", G, "kills")) is True
    assert _contains_scalar_aggregate(G) is False
    assert _contains_scalar_aggregate(MetricBinary("+", G, "kills")) is False
    assert _contains_scalar_aggregate(MetricCall("abs", MetricBinary("-", G, H))) is False
    assert _contains_scalar_aggregate("kills") is False
    assert _contains_scalar_aggregate(n_avg) is True
    assert _contains_scalar_aggregate(MetricNeg(MetricQuantile("kills", 50))) is True
    assert _contains_scalar_aggregate(
        MetricCall("abs", MetricBinary("+", G, MetricAggregate("sum", "kills")))
    ) is True

    # 4) _check_aggregate_input：放行 / 标量仍拒（文案逐字不变）
    _check_aggregate_input(G)
    _check_aggregate_input(MetricGroupWeightedQuantile(("g", "h"), "kills", "steps", 50))
    _check_aggregate_input(MetricCall("abs", G))
    assert _val_err(lambda: _check_aggregate_input(MetricAggregate("avg", "kills"))) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert _val_err(lambda: _check_aggregate_input(MetricBinary("+", G, MetricQuantile("kills", 50)))) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 (avg_by(g, kills) + quantile(kills, 50))"
    )
    assert _val_err(lambda: _check_aggregate_input(None)) == (
        "聚合函数的指标名必须是非空字符串，得到 None"
    )
    for bad_val, shown in (
        (MetricAggregate("avg", "kills"), "avg(kills)"),
        (MetricAggregate("p90", "kills"), "p90(kills)"),
        (MetricQuantile("kills", 90), "quantile(kills, 90)"),
        (MetricWeighted("wsum", "kills", "steps"), "wsum(kills, steps)"),
        (MetricNeg(MetricQuantile("kills", 50)), "-quantile(kills, 50)"),
        (
            MetricCall("abs", MetricBinary("-", G, MetricAggregate("avg", "kills"))),
            "abs((avg_by(g, kills) - avg(kills)))",
        ),
        (MetricBinary("+", G, MetricAggregate("sum", "steps")), "(avg_by(g, kills) + sum(steps))"),
    ):
        assert _val_err(lambda v=bad_val: MetricAggregate("avg", v)) == (
            f"聚合函数的输入不能再嵌套聚合函数，得到 {shown}"
        )
    assert _val_err(lambda: MetricGroupAggregate("avg_by", "g", MetricWeighted("wsum", "kills", "steps"))) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wsum(kills, steps)"
    )
    assert _val_err(lambda: MetricQuantile(MetricAggregate("avg", "kills"), 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert _val_err(lambda: MetricWeighted("wavg", MetricAggregate("avg", "kills"), "steps")) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert _val_err(lambda: MetricGroupQuantile("g", MetricQuantile("kills", 90), 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 quantile(kills, 90)"
    )
    assert _val_err(
        lambda: MetricGroupWeightedQuantile("g", MetricWeighted("wsum", "kills", "steps"), "steps", 50)
    ) == "聚合函数的输入不能再嵌套聚合函数，得到 wsum(kills, steps)"
    assert _val_err(lambda: MetricGroupWeighted("wavg_by", "g", MetricAggregate("sum", "kills"), "steps")) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 sum(kills)"
    )

    # 5) count / count_by 仍只收指标名
    assert _val_err(lambda: MetricAggregate("count", G)) == (
        "聚合函数 'count' 只接受指标名，不支持表达式输入，得到 avg_by(g, kills)"
    )
    assert _val_err(lambda: MetricAggregate("count", MetricCall("abs", G))) == (
        "聚合函数 'count' 只接受指标名，不支持表达式输入，得到 abs(avg_by(g, kills))"
    )
    assert _val_err(lambda: MetricGroupAggregate("count_by", "g", G)) == (
        "分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 avg_by(g, kills)"
    )

    # 6) 权重仍拒任何聚合（含分组节点）
    assert _val_err(lambda: MetricWeighted("wavg", "kills", G)) == (
        "加权聚合的权重不能再嵌套聚合函数，得到 avg_by(g, kills)"
    )
    assert _val_err(lambda: MetricWeighted("wavg", G, MetricGroupQuantile("g", "kills", 50))) == (
        "加权聚合的权重不能再嵌套聚合函数，得到 quantile_by(g, kills, 50)"
    )
    assert _val_err(lambda: MetricWeighted("wavg", "kills", MetricBinary("+", G, "steps"))) == (
        "加权聚合的权重不能再嵌套聚合函数，得到 (avg_by(g, kills) + steps)"
    )
    assert _val_err(lambda: MetricGroupWeighted("wavg_by", "g", "kills", G)) == (
        "分组加权聚合的权重不能再嵌套聚合函数，得到 avg_by(g, kills)"
    )
    assert _val_err(lambda: MetricGroupWeightedQuantile("g", "kills", G, 50)) == (
        "分组加权分位的权重不能再嵌套聚合函数，得到 avg_by(g, kills)"
    )

    # 7) 描述
    assert _describe_arith(n_avg) == "avg(avg_by(g, kills))"
    assert _describe_arith(MetricQuantile(G, 50)) == "quantile(avg_by(g, kills), 50)"
    assert _describe_arith(MetricWeighted("wavg", G, "steps")) == "wavg(avg_by(g, kills), steps)"
    assert _describe_arith(MetricGroupAggregate("avg_by", "g", H)) == "avg_by(g, avg_by(h, kills))"
    assert _describe_arith(MetricGroupAggregate("avg_by", "g", GH)) == "avg_by(g, avg_by((g, h), kills))"
    assert _describe_arith(MetricGroupWeightedQuantile("g", GH, "steps", 50)) == (
        "wquantile_by(g, avg_by((g, h), kills), steps, 50)"
    )
    assert _describe_arith(MetricGroupAggregate("avg_by", "h", MetricCall("abs", G))) == (
        "avg_by(h, abs(avg_by(g, kills)))"
    )
    assert _describe_arith(MetricGroupQuantile("h", G, 50)) == "quantile_by(h, avg_by(g, kills), 50)"
    assert _describe_arith(MetricGroupWeighted("wavg_by", ("g", "h"), G, "steps")) == (
        "wavg_by((g, h), avg_by(g, kills), steps)"
    )

    # 8) 归一 / 折叠 / 描述 / 顶层直接传外层报错
    cmp_avg = MetricCompare(n_avg, ">=", 5)
    assert normalize_filter(cmp_avg) is cmp_avg
    assert describe_filter(cmp_avg) == "avg(avg_by(g, kills)) >= 5"
    folded = normalize_filter(
        MetricCompare(
            MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))),
            ">=",
            5,
        )
    )
    assert folded == cmp_avg
    assert fold_constants(G) is G
    assert fold_constants(MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricCall("abs", MetricNeg("kills"))))) == (
        MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricCall("abs", "kills")))
    )
    assert fold_constants(MetricGroupQuantile("g", MetricBinary("+", GH, 0), 50)) == MetricGroupQuantile("g", GH, 50)
    assert _val_err(lambda: normalize_filter(n_avg)) == (
        "聚合节点 avg(avg_by(g, kills)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricGroupAggregate("avg_by", "g", G))) == (
        "聚合节点 avg_by(g, avg_by(g, kills)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert describe_filter(MetricCompare(MetricGroupAggregate("max_by", "g", GH), ">=", 8)) == (
        "max_by(g, avg_by((g, h), kills)) >= 8"
    )

    # 9) 后序收集 / 去重 / 键序
    out: list = []
    _collect_arith_aggregates(MetricAggregate("avg", MetricBinary("+", G, H)), out)
    assert out == [G, H, MetricAggregate("avg", MetricBinary("+", G, H))]
    got_avg = _agg_map(MetricCompare(n_avg, ">=", 0), pts)
    assert list(got_avg) == [G, n_avg]
    dup = MetricAggregate("avg", MetricBinary("+", G, G))
    got_dup = _agg_map(MetricCompare(dup, ">=", 0), pts)
    assert list(got_dup) == [G, dup]
    assert _close(got_avg[n_avg], 40 / 6)
    assert _close(got_dup[dup], 80 / 6)
    both = MetricAggregate("avg", MetricBinary("+", G, H))
    got_both = _agg_map(MetricCompare(both, ">=", 0), pts)
    assert list(got_both) == [G, H, both]
    assert _close(got_both[both], 80 / 6)

    # 10) 数值：外层任意聚合口径（逐点取内层组值后再聚合整个候选点集）
    assert _node_val(n_min, pts) == 6.0
    assert _node_val(n_max, pts) == 22 / 3
    assert _node_val(n_med, pts) == (6.0 + 22 / 3) / 2
    assert _close(_node_val(MetricAggregate("sum", G), pts), 40.0)
    assert _node_val(MetricQuantile(G, 20), pts) == 6.0
    assert _node_val(MetricQuantile(G, 50), pts) == 6.0
    assert _node_val(MetricQuantile(G, 90), pts) == 22 / 3
    assert _node_val(MetricQuantile(G, 100), pts) == 22 / 3
    assert _close(_node_val(MetricWeighted("wsum", G, "steps"), pts), 364 / 3)
    assert _close(_node_val(MetricWeighted("wavg", G, "steps"), pts), 182 / 27)
    # 与原始 kills 聚合的差异：min(avg_by(g, kills)) = 6.0 ≠ min(kills) = 3.0；median 亦然
    assert _node_val(MetricAggregate("min", "kills"), pts) == 3.0
    assert _node_val(MetricAggregate("median", "kills"), pts) == 7.0
    assert _node_val(n_med, pts) != 7.0

    # 11) 分组输入 / 外层分组 / 三层嵌套
    h_min = MetricGroupAggregate("min_by", "h", "kills")
    assert _node_val(h_min, pts) == {1: 3.0, 2: 8.0}
    n1 = MetricGroupAggregate("avg_by", "g", h_min)
    assert _node_val(n1, pts) == {"X": 14 / 3, "Y": 14 / 3}
    assert _node_val(n1, pts) != _node_val(G, pts)
    n2 = MetricGroupAggregate("max_by", "g", GH)
    assert _node_val(n2, pts) == {"X": 8.0, "Y": 9.0}
    assert _node_val(MetricGroupAggregate("min_by", "g", GH), pts) == {"X": 5.0, "Y": 6.5}
    assert _node_val(MetricQuantile(GH, 50), pts) == 6.5
    assert _node_val(MetricAggregate("median", GH), pts) == 6.5
    # avg 保持和：avg_by(g, avg_by((g, h), kills)) 数值上等于 avg_by(g, kills)
    assert _node_val(MetricGroupAggregate("avg_by", "g", GH), pts) == _node_val(G, pts)
    assert _node_val(MetricGroupAggregate("avg_by", "g", G), pts) == _node_val(G, pts)
    # 分位往返：avg_by(g, quantile_by(g, kills, 90)) 等于 quantile_by(g, kills, 90)
    qg = MetricGroupQuantile("g", "kills", 90)
    assert _node_val(qg, pts) == {"X": 8.0, "Y": 10.0}
    assert _node_val(MetricGroupAggregate("avg_by", "g", qg), pts) == _node_val(qg, pts)
    assert _node_val(MetricAggregate("avg", MetricGroupQuantile("g", "kills", 90)), pts) == (
        _node_val(MetricAggregate("avg", qg), pts)
    )
    # 标量聚合（MetricQuantile）作输入仍拒 —— 即使其输入本身是分组节点（只放宽四类分组节点）
    assert _val_err(lambda: MetricGroupAggregate("avg_by", "h", MetricQuantile(G, 50))) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 quantile(avg_by(g, kills), 50)"
    )
    assert _node_val(MetricWeighted("wavg", GH, "steps"), pts) == 127 / 18
    assert _node_val(MetricGroupWeightedQuantile("g", GH, "steps", 50), pts) == {"X": 5.0, "Y": 6.5}
    assert _node_val(MetricGroupWeightedQuantile(("g", "h"), G, "steps", 50), pts) == {
        ("X", 1): 6.0,
        ("X", 2): 6.0,
        ("Y", 1): 22 / 3,
        ("Y", 2): 22 / 3,
    }
    assert _node_val(MetricQuantile(qg, 50), pts) == 8.0
    # quantile_by(h, avg_by(g, kills), 50)：h = 1 组 [6, 6, 22/3, 22/3] 最近秩 rank=(50*4+99)//100=2 → 6.0；
    # h = 2 组 [6, 22/3] 最近秩 rank=(50*2+99)//100=1 → 6.0（取较小者，不是 22/3）
    qhg = MetricGroupQuantile("h", G, 50)
    assert _node_val(qhg, pts) == {1: 6.0, 2: 6.0}
    assert _node_val(MetricAggregate("min", qhg), pts) == 6.0
    assert _node_val(MetricAggregate("max", qhg), pts) == 6.0

    # 12) 空候选点集 / 无 aggregates 上下文 / 有表无轴
    empty_err = _val_err(
        lambda: _agg_map(MetricCompare(n_avg, ">=", 0), [])
    )
    assert empty_err == (
        "聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）"
    )
    outer_g = MetricGroupAggregate("avg_by", "g", G)
    empty_map = _agg_map(MetricCompare(outer_g, ">=", 0), [])
    assert list(empty_map) == [G, outer_g]
    assert empty_map == {G: {}, outer_g: {}}
    ctx_err = (
        "分组聚合 avg_by(g, kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert _val_err(lambda: _aggregate_value(n_avg, pts, _synth_getter)) == ctx_err
    assert _val_err(lambda: _collect_operand_numbers(G, pts, _synth_getter)) == ctx_err
    assert _val_err(lambda: _weighted_point_value(G, pts[0], _synth_getter)) == ctx_err
    assert _val_err(lambda: _arith_value(n_avg, pts[0], _synth_getter)) == (
        "聚合函数 avg(avg_by(g, kills)) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    axis_err = (
        "分组聚合 avg_by(g, kills) 需要在带分组轴的上下文里求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert _val_err(
        lambda: _aggregate_value(
            n_avg, pts, _synth_getter, {G: {"X": 6.0, "Y": 22 / 3}}, None
        )
    ) == axis_err
    # 旧 4 位置参数调用兼容（_group_aggregate_value 第 4 位仍是 axis_getter）
    assert _group_aggregate_value(G, tuple(pts), _synth_getter, lambda p, name: p.params[name]) == {
        "X": 6.0,
        "Y": 22 / 3,
    }
    # 直接带上下文调用逐点取值
    g_map = {G: {"X": 6.0, "Y": 22 / 3}, n_min: 6.0}
    axis = lambda p, name: p.params[name]
    assert _weighted_point_value(G, pts[0], _synth_getter, g_map, axis) == 6.0
    assert _weighted_point_value(G, pts[2], _synth_getter, g_map, axis) == 22 / 3
    assert _weighted_point_value(n_min, pts[0], _synth_getter, g_map, axis) == 6.0

    # 13) filter_by_metrics：外层聚合 / 内层组值参与逐点比较
    all_names = ["a", "b", "c", "d", "e", "f"]
    assert _pure_ids(pts, MetricCompare(MetricAggregate("min", G), ">=", 6.0)) == all_names
    assert _pure_ids(pts, MetricCompare(MetricAggregate("min", G), ">", MetricAggregate("min", "kills"))) == all_names
    assert _pure_ids(pts, MetricCompare(G, ">=", MetricAggregate("median", G))) == ["c", "d", "f"]
    assert _pure_ids(pts, MetricCompare(GH, ">=", MetricQuantile(GH, 50))) == ["b", "c", "d", "f"]
    assert _pure_ids(pts, MetricCompare(GH, ">", MetricWeighted("wavg", GH, "steps"))) == ["b", "d"]
    assert _pure_ids(pts, MetricCompare(n2, ">=", 9.0)) == ["c", "d", "f"]
    assert _pure_ids(pts, MetricCompare(MetricGroupWeightedQuantile("g", GH, "steps", 50), "==", 6.5)) == [
        "c",
        "d",
        "f",
    ]
    assert _pure_ids(pts, MetricCompare(G, ">=", MetricQuantile(G, 90))) == ["c", "d", "f"]

    # 14) 自定义 axis_getter（无 params 点表）
    flat = _flat_axis_points()
    fg = MetricGroupAggregate("avg_by", "g", "kills")
    fh = MetricGroupAggregate("avg_by", "h", "kills")
    assert _node_val(fg, flat, axis_getter=_synth_axis) == {"X": 16 / 3, "Y": 6.0}
    assert _node_val(fh, flat, axis_getter=_synth_axis) == {1: 6.0, 2: 4.0}
    assert _node_val(MetricQuantile(fg, 10), flat, axis_getter=_synth_axis) == 16 / 3
    assert _node_val(MetricQuantile(fg, 90), flat, axis_getter=_synth_axis) == 6.0
    assert _close(
        _node_val(MetricWeighted("wavg", fg, "kills"), flat, axis_getter=_synth_axis), 118 / 21
    )
    got_flat = _agg_map(
        MetricCompare(MetricAggregate("max", fg), ">=", MetricAggregate("min", fh)),
        flat,
        axis_getter=_synth_axis,
    )
    assert list(got_flat) == [
        fg,
        MetricAggregate("max", fg),
        fh,
        MetricAggregate("min", fh),
    ]
    assert got_flat[MetricAggregate("max", fg)] == 6.0
    assert got_flat[MetricAggregate("min", fh)] == 4.0
    assert _val_err(lambda: _agg_map(MetricCompare(MetricAggregate("avg", fg), ">=", 0), flat)) == (
        "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )
    kept_flat = filter_by_metrics(
        flat,
        MetricCompare(fg, ">=", MetricAggregate("max", fh)),
        metric_getter=_synth_getter,
        axis_getter=_synth_axis,
    )
    assert _names(kept_flat) == ["p4", "p5"]
    kept_flat2 = filter_by_metrics(
        flat,
        MetricCompare(MetricGroupAggregate("max_by", "h", fg), ">=", 6.0),
        metric_getter=_synth_getter,
        axis_getter=_synth_axis,
    )
    assert _names(kept_flat2) == ["p1", "p2", "p4", "p5"]

    # 15) 含 None / bool / NaN 的点表（_multi_edge_points）
    edge = _multi_edge_points()
    eg = MetricGroupAggregate("avg_by", "g", "kills")
    assert _node_val(eg, edge) == {"A": 3.0, "B": 7.0}
    assert _node_val(MetricAggregate("avg", eg), edge) == 13 / 3
    assert _node_val(MetricAggregate("min", eg), edge) == 3.0
    assert _node_val(MetricAggregate("min", "kills"), edge) == 2.0
    assert _node_val(MetricAggregate("median", eg), edge) == 3.0
    kept_edge = filter_by_metrics(
        edge, MetricCompare(eg, ">=", MetricAggregate("median", eg)), metric_getter=_synth_getter
    )
    # eg 逐点 [3, 3, 3, 3, 7, 7]，中位数 (ordered[2] + ordered[3]) / 2 = 3.0 → >= 3.0 留全 6 点
    assert _names(kept_edge) == ["ok1", "ok2", "nil1", "nil2", "one1", "one2"]
    assert _val_err(
        lambda: _agg_map(MetricCompare(MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", "flag")), ">=", 0), edge)
    ) == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    assert _val_err(
        lambda: _agg_map(MetricCompare(MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", "nil")), ">=", 0), edge)
    ) == "分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 4 个点）"
    assert _val_err(
        lambda: _agg_map(
            MetricCompare(
                MetricAggregate("avg", MetricGroupAggregate("avg_by", ("g", "h"), "kills")), ">=", 0
            ),
            edge,
        )
    ) == "分组聚合 'avg_by' 的指标 'kills' 在轴 ('g', 'h') = ('A', 2) 这一组里没有任何数值（共 2 个点）"


def test_nested_aggregate_on_walkthrough_d_lmkd():
    """走查 JW：走查 D 4 点 `lmkd_whatif` 上的嵌套聚合输入（组均值 / 组内极值再聚合、空结果回显、原网格不变）。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert isinstance(res, WhatIfResult)
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = _ids(pts)

    g_some_kills = MetricGroupAggregate("avg_by", SOME, "kills")
    g_thrash_steps = MetricGroupAggregate("avg_by", THRASH, "backpressure_steps")

    # 1) 外层跨点聚合（max / quantile）作用在组均值上
    max_some = MetricAggregate("max", g_some_kills)
    got_max = res.filter_grid(MetricCompare(max_some, ">=", 0.5))
    assert _ids(got_max.points) == all_ids
    assert got_max.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert describe_filter(MetricCompare(max_some, ">=", 0.5)) == (
        "max(avg_by(backpressure.some_threshold, kills)) >= 0.5"
    )
    got_med = res.filter_grid(MetricCompare(MetricQuantile(g_some_kills, 50), ">=", 0.0))
    assert _ids(got_med.points) == all_ids
    got_hi = res.filter_grid(MetricCompare(g_some_kills, ">", MetricQuantile(g_some_kills, 50)))
    assert _ids(got_hi.points) == (id(pts[0]), id(pts[1]))
    assert got_hi.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert got_hi.values("kills") == [1, 0]
    assert describe_filter(MetricCompare(g_some_kills, ">", MetricQuantile(g_some_kills, 50))) == (
        "avg_by(backpressure.some_threshold, kills) > quantile(avg_by(backpressure.some_threshold, kills), 50)"
    )

    # 2) 外层以另一个分组节点再聚合（instructive）：min_by(THRASH, avg_by(SOME, kills)) 恒为 0.0
    min_by_thrash = MetricGroupAggregate("min_by", THRASH, g_some_kills)
    got_min = res.filter_grid(MetricCompare(min_by_thrash, ">=", 0.0))
    assert _ids(got_min.points) == all_ids
    assert describe_filter(MetricCompare(min_by_thrash, ">=", 1.0)) == (
        "min_by(lmkd.thrashing_limit, avg_by(backpressure.some_threshold, kills)) >= 1.0"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare(min_by_thrash, ">=", 0.5))) == (
        "按指标条件 min_by(lmkd.thrashing_limit, avg_by(backpressure.some_threshold, kills)) >= 0.5 "
        "过滤后没有任何点（当前网格共 4 个点）"
    )

    # 3) 组均值作为逐点值再被外层 wavg / 分组分位 / 分组加权分位聚合
    g_some_steps = MetricGroupAggregate("avg_by", SOME, "backpressure_steps")
    # g_thrash_steps 恒 1.0，权重 kills 只有 P0 为 1（其余 0）→ 权重和 1.0，wavg = 1.0
    wavg_node = MetricWeighted("wavg", g_thrash_steps, "kills")
    got_wavg = res.filter_grid(MetricCompare(wavg_node, ">=", 1.0))
    assert _ids(got_wavg.points) == all_ids
    assert got_wavg.values("kills") == [1, 0, 0, 0]
    zero_w = MetricBinary("-", "backpressure_steps", "backpressure_steps")
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricWeighted("wavg", g_thrash_steps, zero_w), ">=", 0.0))
    ) == "加权聚合 'wavg' 的权重之和为 0，无法求加权平均"
    # 分组分位再进外层分组分位：g_some_steps 逐点 [0.0, 0.0, 2.0, 2.0]，按 THRASH（每组各含一个 0.0 与一个 2.0）
    # 组内 [0.0, 2.0] 的 q50 最近秩 rank=(50*2+99)//100=1 → 0.0，故 quantile_by(THRASH, g_some_steps, 50) 恒 0.0
    g_thrash_quant = MetricGroupQuantile(THRASH, g_some_steps, 50)
    got_q = res.filter_grid(MetricCompare(g_thrash_quant, "==", 0.0))
    assert _ids(got_q.points) == all_ids
    # 外层分组加权分位（权重 reclaimed_file_kb 全为正）：wquantile_by(SOME, avg_by(THRASH, steps), reclaimed_file_kb, 50) 恒 1.0
    wq = MetricGroupWeightedQuantile(SOME, g_thrash_steps, "reclaimed_file_kb", 50)
    got_wq = res.filter_grid(MetricCompare(wq, ">=", 1.0))
    assert _ids(got_wq.points) == all_ids
    assert got_wq.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 4) 内层组内取值含 None 跳过 → 整组全 None 报错（组标签沿用点轴名）
    g_some_killstep = MetricGroupAggregate("avg_by", SOME, "first_kill_step")
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricAggregate("avg", g_some_killstep), ">=", 2.0))
    ) == (
        "分组聚合 'avg_by' 的指标 'first_kill_step' 在轴 'backpressure.some_threshold' = 6.0 "
        "这一组里没有任何数值（共 2 个点）"
    )

    # 5) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]


def test_nested_aggregate_on_walkthrough_o_and_p_memcg():
    """走查 JX：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上的嵌套聚合输入（单轴分组再聚合 + 过滤收窄）。"""
    # ---- 走查 O：group.bg.high_kb {0, 1000, 1600} × memcg.zram_limit_kb {0, 1000} ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert isinstance(og, MemcgWhatIfResult)
    assert og.axis_names == (BG_HIGH, ZRAM)
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = _ids(opt)

    o_g = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    assert _node_val(o_g, opt, metric_getter=_summary_getter, axis_getter=point_axis) == {
        0: 2_700.0,
        1_000: 3_125.0,
        1_600: 3_050.0,
    }
    # 外层聚合：max / median / quantile / wavg
    assert _node_val(MetricAggregate("max", o_g), opt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_125.0
    assert _node_val(MetricAggregate("min", o_g), opt, metric_getter=_summary_getter, axis_getter=point_axis) == 2_700.0
    o_median = MetricAggregate("median", o_g)
    assert _node_val(o_median, opt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_050.0
    assert _node_val(MetricQuantile(o_g, 90), opt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_125.0
    assert _close(
        _node_val(MetricWeighted("wavg", o_g, "free_kb"), opt, metric_getter=_summary_getter, axis_getter=point_axis),
        52716250 / 17750,
        tol=1e-6,
    )
    # 组均值 >= 全表最大值（组均值口径）→ 只剩 BG_HIGH = 1000 两点
    o_max = MetricAggregate("max", o_g)
    got_o = og.filter_grid(MetricCompare(o_g, ">=", o_max))
    assert isinstance(got_o, MemcgWhatIfResult) and got_o is not og
    assert _ids(got_o.points) == (id(opt[2]), id(opt[3]))
    assert got_o.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
    assert got_o.values("free_kb") == [2_900, 3_350]
    assert describe_filter(MetricCompare(o_g, ">=", o_max)) == (
        "avg_by(group.bg.high_kb, free_kb) >= max(avg_by(group.bg.high_kb, free_kb))"
    )
    # 外层分组 min_by 再聚合：min_by(BG_HIGH, avg_by(BG_HIGH, free_kb)) >= 3000 → 1000 / 1600 两组
    o_min_by = MetricGroupAggregate("min_by", BG_HIGH, o_g)
    got_o2 = og.filter_grid(MetricCompare(o_min_by, ">=", 3_000))
    assert _ids(got_o2.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    assert got_o2.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert got_o2.values("free_kb") == [2_900, 3_350, 2_900, 3_200]
    # 空结果回显嵌套条件
    assert _val_err(lambda: og.filter_grid(MetricCompare(o_g, ">", o_max))) == (
        "按指标条件 avg_by(group.bg.high_kb, free_kb) > max(avg_by(group.bg.high_kb, free_kb)) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )

    # ---- 走查 P：group.app.max_kb {0, 1300, 1600} × memcg.compress_ratio {2.0, 4.0} ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert isinstance(pg, MemcgWhatIfResult)
    assert pg.axis_names == (APP_MAX, CR)
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = _ids(ppt)

    p_g = MetricGroupAggregate("avg_by", APP_MAX, "free_kb")
    assert _node_val(p_g, ppt, metric_getter=_summary_getter, axis_getter=point_axis) == {
        0: 3_312.5,
        1_300: 3_462.5,
        1_600: 3_312.5,
    }
    assert _node_val(MetricQuantile(p_g, 50), ppt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_312.5
    assert _node_val(MetricQuantile(p_g, 90), ppt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_462.5
    assert _node_val(MetricAggregate("max", p_g), ppt, metric_getter=_summary_getter, axis_getter=point_axis) == 3_462.5
    got_p = pg.filter_grid(MetricCompare(p_g, ">=", MetricQuantile(p_g, 90)))
    assert _ids(got_p.points) == (id(ppt[2]), id(ppt[3]))
    assert got_p.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert got_p.values("free_kb") == [3_450, 3_475]
    assert describe_filter(MetricCompare(p_g, ">=", MetricQuantile(p_g, 90))) == (
        "avg_by(group.app.max_kb, free_kb) >= quantile(avg_by(group.app.max_kb, free_kb), 90)"
    )
    # 幂等：avg_by(APP_MAX, avg_by(APP_MAX, free_kb)) 组值表与 avg_by(APP_MAX, free_kb) 相同
    p_round = MetricGroupAggregate("avg_by", APP_MAX, p_g)
    assert _node_val(p_round, ppt, metric_getter=_summary_getter, axis_getter=point_axis) == _node_val(
        p_g, ppt, metric_getter=_summary_getter, axis_getter=point_axis
    )
    assert _ids(pg.filter_grid(MetricCompare(p_round, ">=", 3_462.5)).points) == (id(ppt[2]), id(ppt[3]))
    # 内层组全 None（first_oom_kill_step 在 APP_MAX = 0 组）
    assert _val_err(
        lambda: pg.filter_grid(
            MetricCompare(
                MetricAggregate("avg", MetricGroupAggregate("avg_by", APP_MAX, "first_oom_kill_step")),
                ">=",
                3.0,
            )
        )
    ) == (
        "分组聚合 'avg_by' 的指标 'first_oom_kill_step' 在轴 'group.app.max_kb' = 0 "
        "这一组里没有任何数值（共 2 个点）"
    )

    # 原网格不变
    assert len(og) == 6 and _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert len(pg) == 6 and _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def _summary_getter(point, metric):
    return point.summary[metric]


def test_nested_aggregate_on_cost_benefit_reports():
    """走查 JY：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上的嵌套聚合输入。"""
    # ---- 走查 G：some_thresholds (6.0, 20.0) × swap_cost_some_per_mb (0.0, 2.56) ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))

    g_avg = MetricGroupAggregate("avg_by", SOME, "peak_some")
    got_min = cb.filter_grid(MetricCompare(MetricAggregate("min", g_avg), ">=", 24.5))
    assert isinstance(got_min, CostBenefitReport) and got_min is not cb
    assert _ids(got_min.rows) == all_cb
    got_max = cb.filter_grid(MetricCompare(g_avg, ">=", MetricAggregate("max", g_avg)))
    assert _ids(got_max.rows) == (id(r2), id(r3))
    assert _ids(got_max.grid.points) == (id(g2), id(g3))
    assert got_max.some_thresholds == (20.0,)
    assert got_max.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in got_max.rows] == [30.0, 33.0]
    assert describe_filter(MetricCompare(g_avg, ">=", MetricAggregate("max", g_avg))) == (
        "avg_by(backpressure.some_threshold, peak_some) >= "
        "max(avg_by(backpressure.some_threshold, peak_some))"
    )
    # max_by(SOME, avg_by(SOME, peak_some)) >= 31.5 → 20.0 组两点
    g_max_by = MetricGroupAggregate("max_by", SOME, g_avg)
    assert _ids(cb.filter_grid(MetricCompare(g_max_by, ">=", 31.5)).rows) == (id(r2), id(r3))
    # quantile_by(SOME, peak_some, 90) = {6.0: 26.0, 20.0: 33.0}；外层 avg = 29.5 < 30.0 → 空结果
    q_some = MetricGroupQuantile(SOME, "peak_some", 90)
    q_table = _report_table(
        q_some,
        list(zip(cb.rows, cb.grid.points)),
        lambda pair, name: getattr(pair[0], name),
        lambda pair, axis: point_axis(pair[1], axis),
    )
    assert q_table == {6.0: 26.0, 20.0: 33.0}
    q_avg = MetricAggregate("avg", q_some)
    assert _node_val(
        q_avg,
        list(zip(cb.rows, cb.grid.points)),
        metric_getter=lambda pair, name: getattr(pair[0], name),
        axis_getter=lambda pair, axis: point_axis(pair[1], axis),
    ) == 29.5
    assert _val_err(lambda: cb.filter_grid(MetricCompare(q_avg, ">=", 30.0))) == (
        "按指标条件 avg(quantile_by(backpressure.some_threshold, peak_some, 90)) >= 30.0 "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    got_q_hi = cb.filter_grid(MetricCompare(q_some, ">=", 30.0))
    assert _ids(got_q_hi.rows) == (id(r2), id(r3))
    assert got_q_hi.some_thresholds == (20.0,)
    # 等权 wavg（compress_ms 全 6.0）等于逐点 arith 均值 28.0
    wavg_g = MetricWeighted("wavg", g_avg, "compress_ms")
    assert _node_val(
        wavg_g,
        list(zip(cb.rows, cb.grid.points)),
        metric_getter=lambda pair, name: getattr(pair[0], name),
        axis_getter=lambda pair, axis: point_axis(pair[1], axis),
    ) == 28.0

    # ---- 走查 Q：high_kb {0, 1000, 1600} × zram_limit_kb {0, 1000} × compress_ms_per_mb {0.0, 5.12} ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points
    all_q = tuple(id(r) for r in R)
    q_pairs = list(zip(mq.rows, mq.grid.points))
    q_getter = lambda pair, name: getattr(pair[0], name)
    q_axis = lambda pair, axis: point_axis(pair[1], axis)

    q_g = MetricGroupAggregate("avg_by", BG_HIGH, "total_reclaimed_kb")
    assert _report_table(q_g, q_pairs, q_getter, q_axis) == {0: 0.0, 1_000: 650.0, 1_600: 500.0}
    assert _node_val(MetricAggregate("max", q_g), q_pairs, metric_getter=q_getter, axis_getter=q_axis) == 650.0
    assert _node_val(MetricQuantile(q_g, 50), q_pairs, metric_getter=q_getter, axis_getter=q_axis) == 500.0
    assert _node_val(MetricQuantile(q_g, 90), q_pairs, metric_getter=q_getter, axis_getter=q_axis) == 650.0
    assert _node_val(MetricAggregate("median", q_g), q_pairs, metric_getter=q_getter, axis_getter=q_axis) == 500.0
    got_q = mq.filter_grid(MetricCompare(q_g, ">=", MetricQuantile(q_g, 90)))
    assert isinstance(got_q, MemcgCostBenefitReport) and got_q is not mq
    assert _ids(got_q.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7))
    assert _ids(got_q.grid.points) == tuple(id(GP[i]) for i in (4, 5, 6, 7))
    assert got_q.high_kb == (1_000,)
    assert got_q.zram_limit_kb == (0, 1_000)
    assert got_q.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in got_q.rows] == [200, 200, 1_100, 1_100]
    got_q2 = mq.filter_grid(MetricCompare(MetricGroupAggregate("max_by", BG_HIGH, q_g), ">=", 650.0))
    assert _ids(got_q2.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7))

    # 单轴 ZRAM 组均值再聚合：max 为 3800 / 6（ZRAM = 1000 组）
    q_z = MetricGroupAggregate("avg_by", ZRAM, "total_reclaimed_kb")
    z_max = MetricAggregate("max", q_z)
    assert _close(
        _node_val(z_max, q_pairs, metric_getter=q_getter, axis_getter=q_axis), 3800 / 6
    )
    got_z = mq.filter_grid(MetricCompare(q_z, ">=", z_max))
    assert _ids(got_z.rows) == tuple(id(R[i]) for i in (2, 3, 6, 7, 10, 11))
    assert got_z.high_kb == (0, 1_000, 1_600)
    assert got_z.zram_limit_kb == (1_000,)
    assert got_z.compress_ms_per_mb == (0.0, 5.12)
    assert describe_filter(MetricCompare(q_z, ">=", z_max)) == (
        "avg_by(memcg.zram_limit_kb, total_reclaimed_kb) >= "
        "max(avg_by(memcg.zram_limit_kb, total_reclaimed_kb))"
    )
    # 分位往返：avg_by(BG_HIGH, quantile_by(BG_HIGH, total_reclaimed_kb, 90)) 与内层表一致
    q_bg_q = MetricGroupQuantile(BG_HIGH, "total_reclaimed_kb", 90)
    assert _report_table(q_bg_q, q_pairs, q_getter, q_axis) == {0: 0.0, 1_000: 1_100.0, 1_600: 800.0}
    assert _report_table(
        MetricGroupAggregate("avg_by", BG_HIGH, q_bg_q), q_pairs, q_getter, q_axis
    ) == {0: 0.0, 1_000: 1_100.0, 1_600: 800.0}
    # 空结果回显
    assert _val_err(lambda: mq.filter_grid(MetricCompare(q_g, ">", MetricAggregate("max", q_g)))) == (
        "按指标条件 avg_by(group.bg.high_kb, total_reclaimed_kb) > "
        "max(avg_by(group.bg.high_kb, total_reclaimed_kb)) 过滤后没有任何行（当前报告共 12 行）"
    )

    # 原报告不变
    assert len(cb) == 4 and _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert len(mq) == 12 and _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def _report_table(node, pairs, getter, axis_getter):
    got = compute_aggregates(
        MetricCompare(node, ">=", 0),
        pairs,
        metric_getter=getter,
        axis_getter=axis_getter,
    )
    # 7.64：嵌套聚合键按后序返回（内层分组节点在前、外层 `node` 在最后）
    assert list(got) and list(got)[-1] == node
    return got[node]


def test_nested_aggregate_on_global_whatif_and_report():
    """走查 JZ：整机联动 CP 2×2 子网格与 DI 3 行报告上的嵌套聚合输入（含 criteria 收窄）。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    pts = res.points
    all_ids = _ids(pts)

    cp_g = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    # 组表：800 组 avg 1.0、850 组 avg 3.0 → 逐点值 [1.0, 1.0, 3.0, 3.0]
    for outer_node, threshold in (
        (MetricAggregate("min", cp_g), 1.0),
        (MetricAggregate("max", cp_g), 3.0),
        (MetricQuantile(cp_g, 50), 1.0),
        (MetricQuantile(cp_g, 90), 3.0),
        (MetricAggregate("median", cp_g), 2.0),
    ):
        same = res.filter_grid(MetricCompare(outer_node, ">=", threshold))
        assert _ids(same.points) == all_ids
        assert same.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    cp_max = MetricAggregate("max", cp_g)
    got = res.filter_grid(MetricCompare(cp_g, ">=", cp_max))
    assert isinstance(got, MemcgGlobalWhatIfResult) and got is not res
    assert _ids(got.points) == (id(pts[2]), id(pts[3]))
    assert got.axis_names == res.axis_names
    assert got.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert got.values("lmkd_blocked_steps") == [3, 3]
    assert describe_filter(MetricCompare(cp_g, ">=", cp_max)) == (
        "avg_by(link.lmkd.min_adj, lmkd_blocked_steps) >= "
        "max(avg_by(link.lmkd.min_adj, lmkd_blocked_steps))"
    )
    got_min_by = res.filter_grid(MetricCompare(MetricGroupAggregate("min_by", MIN_ADJ, cp_g), ">=", 3.0))
    assert _ids(got_min_by.points) == (id(pts[2]), id(pts[3]))
    assert _val_err(lambda: res.filter_grid(MetricCompare(cp_g, ">", cp_max))) == (
        "按指标条件 avg_by(link.lmkd.min_adj, lmkd_blocked_steps) > "
        "max(avg_by(link.lmkd.min_adj, lmkd_blocked_steps)) 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # criteria 收窄：TIMEOUT = 1000 子集 blocked [2, 3]，inner 组均值 {800: 2.0, 850: 3.0}，外层 max = 3.0 → 只剩点 3
    sub = res.filter_grid(MetricCompare(cp_g, ">=", cp_max), criteria={TIMEOUT: 1000})
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert sub.values("lmkd_blocked_steps") == [3]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3 and isinstance(rep, MemcgGlobalCostBenefitReport)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    R = rep.rows
    GP = rep.grid.points
    all_rows = (id(R[0]), id(R[1]), id(R[2]))
    di_pairs = list(zip(rep.rows, rep.grid.points))
    di_getter = lambda pair, name: getattr(pair[0], name)
    di_axis = lambda pair, axis: point_axis(pair[1], axis)

    di_g = MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_blocked_steps")
    assert _report_table(di_g, di_pairs, di_getter, di_axis) == {0: 0.0, 1_000: 2.0, 2_000: 3.0}
    assert _node_val(MetricAggregate("max", di_g), di_pairs, metric_getter=di_getter, axis_getter=di_axis) == 3.0
    assert _node_val(MetricQuantile(di_g, 50), di_pairs, metric_getter=di_getter, axis_getter=di_axis) == 2.0
    got_b = rep.filter_grid(MetricCompare(di_g, ">=", MetricQuantile(di_g, 50)))
    assert isinstance(got_b, MemcgGlobalCostBenefitReport) and got_b is not rep
    assert _ids(got_b.rows) == (id(R[1]), id(R[2]))
    assert _ids(got_b.grid.points) == (id(GP[1]), id(GP[2]))
    assert got_b.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert got_b.low_kb == (500,)
    assert got_b.protect_low == (True,)
    assert [r.lmkd_blocked_steps for r in got_b.rows] == [2, 3]
    assert describe_filter(MetricCompare(di_g, ">=", MetricQuantile(di_g, 50))) == (
        "avg_by(link.lmkd.kill_timeout_ms, lmkd_blocked_steps) >= "
        "quantile(avg_by(link.lmkd.kill_timeout_ms, lmkd_blocked_steps), 50)"
    )

    di_k = MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_kills")
    assert _report_table(di_k, di_pairs, di_getter, di_axis) == {0: 2.0, 1_000: 2.0, 2_000: 1.0}
    assert _node_val(MetricAggregate("min", di_k), di_pairs, metric_getter=di_getter, axis_getter=di_axis) == 1.0
    got_k = rep.filter_grid(MetricCompare(di_k, ">=", MetricAggregate("max", di_k)))
    assert _ids(got_k.rows) == (id(R[0]), id(R[1]))
    assert _ids(got_k.grid.points) == (id(GP[0]), id(GP[1]))
    assert got_k.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_kills for r in got_k.rows] == [2, 2]
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(di_k, "<", MetricAggregate("min", di_k)))
    ) == (
        "按指标条件 avg_by(link.lmkd.kill_timeout_ms, lmkd_kills) < "
        "min(avg_by(link.lmkd.kill_timeout_ms, lmkd_kills)) 过滤后没有任何行（当前子报告共 3 行）"
    )

    # 原网格 / 原报告不变
    assert len(res) == 4 and _ids(res.points) == all_ids
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert len(rep) == 3 and _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]


def test_nested_aggregate_edges_and_custom_axis_getter():
    """走查 KA：合成 6 点表 / 自定义 axis_getter / 报错点表上嵌套聚合的边界与回归。"""
    pts = _nested_points()
    G = MetricGroupAggregate("avg_by", "g", "kills")
    H = MetricGroupAggregate("avg_by", "h", "kills")
    GH = MetricGroupAggregate("avg_by", ("g", "h"), "kills")

    # 1) 三层嵌套：min(max_by(g, (min_by(h, kills) - avg_by((g, h), kills)))) 与描述 / 过滤
    h_min = MetricGroupAggregate("min_by", "h", "kills")
    diff = MetricBinary("-", h_min, GH)
    top = MetricGroupAggregate("max_by", "g", diff)
    # 每组每条点：h_min - GH = 3 - 5 = -2（a / e）、8 - 8 = 0（b）、3 - 6.5 = -3.5（c / f）、8 - 9 = -1（d）
    # X 组 max(-2, 0, -2) = 0.0；Y 组 max(-3.5, -1, -3.5) = -1.0
    assert _node_val(top, pts) == {"X": 0.0, "Y": -1.0}
    assert _describe_arith(top) == "max_by(g, (min_by(h, kills) - avg_by((g, h), kills)))"
    assert _pure_ids(pts, MetricCompare(top, ">=", -1.0)) == ["a", "b", "c", "d", "e", "f"]
    assert _pure_ids(pts, MetricCompare(top, ">=", 0.0)) == ["a", "b", "e"]
    got_top = _agg_map(MetricCompare(MetricAggregate("avg", top), ">=", 0), pts)
    assert list(got_top) == [h_min, GH, top, MetricAggregate("avg", top)]
    assert _close(got_top[MetricAggregate("avg", top)], (-1.0 * 3 + 0.0 * 3) / 6)
    assert _node_val(MetricAggregate("max", top), pts) == 0.0
    assert _node_val(MetricAggregate("min", top), pts) == -1.0

    # 2) 折叠只折内层：嵌套表达式里的代数化简同样生效，结果仍是嵌套节点
    raw = MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricBinary("+", "kills", 0)))
    assert fold_constants(raw) == MetricAggregate("avg", G)
    assert _node_val(fold_constants(raw), pts) == _node_val(MetricAggregate("avg", G), pts)
    # 内层整体折成数值常量时保留原表达式（聚合输入不整体折成常量，幂等返回原对象）
    const_in = MetricAggregate(
        "avg", MetricGroupAggregate("avg_by", "g", MetricBinary("-", "kills", "kills"))
    )
    assert fold_constants(const_in) is const_in
    assert _node_val(const_in, pts) == 0.0
    assert fold_constants(
        MetricQuantile(MetricGroupQuantile("g", MetricBinary("*", "kills", 1), 90), 50)
    ) == MetricQuantile(MetricGroupQuantile("g", "kills", 90), 50)
    folded_w = MetricWeighted("wavg", G, MetricCall("abs", "steps"))
    assert fold_constants(
        MetricWeighted("wavg", MetricNeg(MetricNeg(G)), MetricCall("abs", MetricNeg("steps")))
    ) == folded_w
    assert _node_val(folded_w, pts) == _node_val(MetricWeighted("wavg", G, "steps"), pts)
    assert _close(_node_val(MetricWeighted("wavg", G, "steps"), pts), 182 / 27)

    # 3) 归一幂等：嵌套表达式归一两次返回同一对象
    expr = MetricCompare(MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", MetricCall("abs", MetricNeg("kills")))), ">=", 3)
    once = normalize_filter(expr)
    assert normalize_filter(once) is once
    assert describe_filter(once) == "avg(avg_by(g, abs(kills))) >= 3"
    # abs(avg_by(g, kills)) 作输入：逐点取组值绝对值
    abs_in = MetricAggregate("avg", MetricCall("abs", G))
    assert _node_val(abs_in, pts) == _node_val(MetricAggregate("avg", G), pts)

    # 4) 空集边界再确认：全 None 指标的外层聚合
    edge = _multi_edge_points()
    eg = MetricGroupAggregate("avg_by", "g", "kills")
    empty_err = _val_err(
        lambda: _agg_map(MetricCompare(MetricAggregate("avg", eg), ">=", 0), [])
    )
    assert empty_err == (
        "聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）"
    )
    # count(avg_by(...)) / 权重仍拒（边界再确认）
    assert _val_err(lambda: MetricAggregate("count", G)) == (
        "聚合函数 'count' 只接受指标名，不支持表达式输入，得到 avg_by(g, kills)"
    )
    assert _val_err(lambda: MetricGroupWeighted("wavg_by", "g", "kills", G)) == (
        "分组加权聚合的权重不能再嵌套聚合函数，得到 avg_by(g, kills)"
    )
    # 权重为 None/布尔等仍按旧契约：wavg(avg_by(g, kills), nil) 报权重布尔/None 文案
    assert _val_err(lambda: _agg_map(MetricCompare(MetricWeighted("wavg", G, "nil"), ">=", 0), edge)) == (
        "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert _val_err(lambda: _agg_map(MetricCompare(MetricWeighted("wavg", G, "flag"), ">=", 0), edge)) == (
        "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )

    # 5) 与旧契约衔接：单层分组 / 无嵌套结果与 7.56 ~ 7.63 口径逐字一致
    assert _node_val(eg, edge) == {"A": 3.0, "B": 7.0}
    assert _node_val(G, pts) == {"X": 6.0, "Y": 22 / 3}
    assert _node_val(H, pts) == {1: 23 / 4, 2: 17 / 2}
    assert _node_val(GH, pts) == {("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 6.5, ("Y", 2): 9.0}
    assert _pure_ids(pts, MetricCompare(G, ">=", 6.0)) == ["a", "b", "c", "d", "e", "f"]
