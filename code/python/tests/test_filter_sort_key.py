"""排序键表达式（分组 / 嵌套聚合结果作 `top_grid*` 排序键；7.65；knowledge/04 第 4.50 节）。

7.64 报告 §6 遗留第 1 条后半「分组结果作 `top_grid*` 排序键」与第 8 条前半「排序键表达式」在 7.65 补上：

- 纯层（`memcg_global_filter`）：`SORT_KEY_NODE_TYPES`（十类：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点）、
  `is_sort_key_node`、`normalize_sort_key`（`fold_constants` 口径，折成 `str` 指标名 / `float` 常量 / 折叠后节点）、
  `describe_sort_key`（指标名字符串 → `repr`，节点 / 常量 → `_describe_arith` 文本）与 `sort_key_values(points, key, *,
  metric_getter, axis_getter=None)`（对整个候选点集求一条排序键列：非空指标名 / 裸数值常量 / 十类节点，聚合 / 分组 / 嵌套聚合
  在整个 `points` 上求一次，逐点算术直接 `_arith_value`；报错与过滤表达式同口径）；
- 查询层（`whatif_query`）：`rank_points` / `top_points` / `rank_points_multi` / `top_points_multi` / `top_points_by_group` /
  `check_rank_metrics` 的 `metric(s)` / `maximize` 接纳排序键节点（单节点 `maximize` 等价只传一项的序列）；归一后去重与
  `maximize` 成员校验（`kills + 0` 与 `"kills"` 重复、`kills - kills` → 常量 `0.0`）；`_rank_multi` 抽出多指标内核；
  `top_points_by_group` 的分组聚合在**每组自己的点集**上重新求值，`axis_getter` 全程透传；
- 六个结果类（lmkd / memcg / memcg_global what-if，cost_benefit / memcg_cost_benefit / memcg_global_cost_benefit 报告）：
  `top_grid` / `top_grid_multi` 报告类传 `axis_getter=lambda pair, axis: point_axis(pair[1], axis)`，签名与旧契约不变。

走查 KB ~ KG（对应 knowledge/04 4.50.1）。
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
    SORT_KEY_NODE_TYPES,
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
    _arith_value,
    compute_aggregates,
    describe_sort_key,
    is_sort_key_node,
    normalize_sort_key,
    sort_key_values,
)
from sysperf.memcg_global_whatif import MemcgGlobalWhatIfResult, run_memcg_global_grid
from sysperf.memcg_whatif import MemcgWhatIfResult, run_memcg_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.whatif_query import (
    check_rank_metrics,
    rank_points,
    rank_points_multi,
    top_points,
    top_points_by_group,
    top_points_multi,
)

SOME = "backpressure.some_threshold"
THRASH = "lmkd.thrashing_limit"
SWAP_COST_CB = "swap_cost.swap_cost_some_per_mb"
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
# 真实网格 / 报告夹具（与 test_filter_nested_aggregate / test_top_n_rank 同口径）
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
# 7.65：排序键表达式（分组 / 嵌套聚合结果作排序键）
# ---------------------------------------------------------------------------


def test_sort_key_pure_layer():
    """走查 KB：纯层 —— 节点判定 / 归一 / 描述 / sort_key_values 三种口径与聚合口径 / 报错 / 自定义 axis_getter / 空集。"""
    pts = _nested_points()
    G = MetricGroupAggregate("avg_by", "g", "kills")
    GH = MetricGroupAggregate("avg_by", ("g", "h"), "kills")

    # 1) 十类节点：判定 / 归一幂等 / 描述
    nodes = [
        MetricBinary("+", "kills", 1),
        MetricCall("abs", MetricBinary("+", "kills", "steps")),
        MetricNeg("kills"),
        MetricAggregate("avg", "kills"),
        MetricQuantile("kills", 90),
        MetricWeighted("wavg", "kills", "steps"),
        MetricGroupAggregate("avg_by", "g", "kills"),
        MetricGroupQuantile("g", "kills", 90),
        MetricGroupWeightedQuantile("g", "kills", "steps", 50),
        MetricGroupWeighted("wavg_by", "g", "kills", "steps"),
    ]
    assert len(SORT_KEY_NODE_TYPES) == 10
    for node in nodes:
        assert is_sort_key_node(node) is True
        # 归一幂等：未变的节点返回原对象（is）
        assert normalize_sort_key(node) is node
    # 7.63 整数值吸收：abs(-kills) 折成 abs(kills)（新对象、非原对象），再归一是幂等的
    abs_neg = MetricCall("abs", MetricNeg("kills"))
    folded_abs = normalize_sort_key(abs_neg)
    assert folded_abs == MetricCall("abs", "kills") and folded_abs is not abs_neg
    assert normalize_sort_key(folded_abs) is folded_abs
    for bad in ("kills", "", None, 5, 1.5, True, MetricCompare("kills", ">=", 1), ["m"], {"k": 1}):
        assert is_sort_key_node(bad) is False

    assert describe_sort_key("kills") == "'kills'"
    assert describe_sort_key(G) == "avg_by(g, kills)"
    assert describe_sort_key(MetricBinary("-", "kills", G)) == "(kills - avg_by(g, kills))"
    assert describe_sort_key(0.0) == "0.0"

    # 归一三态：折成指标名 / 折成常量 / 折叠后节点
    assert normalize_sort_key(MetricBinary("+", "kills", 0)) == "kills"
    assert normalize_sort_key(MetricCall("min", "kills", "kills")) == "kills"
    assert normalize_sort_key(MetricBinary("-", "kills", "kills")) == 0.0
    assert normalize_sort_key(MetricBinary("*", "kills", 0)) == 0.0
    assert normalize_sort_key(MetricCall("abs", -3)) == 3.0
    folded = normalize_sort_key(MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1)))
    assert folded == G and folded is not G
    assert normalize_sort_key(folded) is folded

    # 2) sort_key_values：指标名 / 折叠成指标名 / 常量 / 逐点算术 / 聚合 / 分组 / 多轴分组 / 嵌套聚合
    raw_kills = sort_key_values(pts, "kills", metric_getter=_synth_getter)
    assert _close_seq(raw_kills, [4, 8, 10, 9, 6, 3])
    assert type(raw_kills) is tuple and all(type(v) is float for v in raw_kills)
    assert _close_seq(
        sort_key_values(pts, MetricBinary("+", "kills", 0), metric_getter=_synth_getter),
        [4, 8, 10, 9, 6, 3],
    )
    assert _close_seq(
        sort_key_values(pts, MetricBinary("-", "kills", "kills"), metric_getter=_synth_getter),
        [0.0] * 6,
    )
    assert _close_seq(
        sort_key_values(pts, 5, metric_getter=_synth_getter), [5.0] * 6
    )
    assert _close_seq(
        sort_key_values(pts, MetricBinary("*", "kills", 2), metric_getter=_synth_getter),
        [8, 16, 20, 18, 12, 6],
    )
    assert _close_seq(
        sort_key_values(pts, MetricCall("abs", MetricNeg("kills")), metric_getter=_synth_getter),
        [4, 8, 10, 9, 6, 3],
    )
    # 分组聚合：X = (4 + 8 + 6)/3 = 6.0；Y = (10 + 9 + 3)/3 = 22/3
    assert _close_seq(
        sort_key_values(pts, G, metric_getter=_synth_getter),
        [6.0, 6.0, 22 / 3, 22 / 3, 6.0, 22 / 3],
    )
    assert _close_seq(
        sort_key_values(pts, MetricGroupAggregate("avg_by", "g", MetricBinary("+", "kills", 1)), metric_getter=_synth_getter),
        [7.0, 7.0, 25 / 3, 25 / 3, 7.0, 25 / 3],
    )
    assert _close_seq(
        sort_key_values(pts, MetricGroupAggregate("avg_by", ("g", "h"), "kills"), metric_getter=_synth_getter),
        [5.0, 8.0, 6.5, 9.0, 5.0, 6.5],
    )
    # 分组分位（最近秩）：X sorted [4, 6, 8] rank 3 → 8；Y sorted [3, 9, 10] rank 3 → 10
    assert _close_seq(
        sort_key_values(pts, MetricGroupQuantile("g", "kills", 90), metric_getter=_synth_getter),
        [8.0, 8.0, 10.0, 10.0, 8.0, 10.0],
    )
    # 标量聚合：全点集 avg(kills) = 40/6 = 20/3 恒值；quantile(kills, 90) = 10.0 恒值；wavg(kills, steps) = 120/18 = 20/3
    assert _close_seq(
        sort_key_values(pts, MetricAggregate("avg", "kills"), metric_getter=_synth_getter),
        [20 / 3] * 6,
    )
    assert _close_seq(
        sort_key_values(pts, MetricQuantile("kills", 90), metric_getter=_synth_getter),
        [10.0] * 6,
    )
    assert _close_seq(
        sort_key_values(pts, MetricWeighted("wavg", "kills", "steps"), metric_getter=_synth_getter),
        [20 / 3] * 6,
    )
    # 嵌套聚合：avg(G) = (6*3 + 22/3*3)/6 = 40/6
    assert _close_seq(
        sort_key_values(pts, MetricAggregate("avg", G), metric_getter=_synth_getter),
        [20 / 3] * 6,
    )
    # 逐点算术 − 分组聚合：kills − G → a −2、b 2、c 8/3、d 5/3、e 0、f −13/3
    diff = sort_key_values(pts, MetricBinary("-", "kills", G), metric_getter=_synth_getter)
    assert _close_seq(diff, [-2.0, 2.0, 8 / 3, 5 / 3, 0.0, -13 / 3])
    # 生成器输入同样可用（只遍历一次）
    assert sort_key_values(iter(pts), G, metric_getter=_synth_getter) == sort_key_values(
        pts, G, metric_getter=_synth_getter
    )

    # 3) 报错：空串 / 非节点 / 未知指标 / None·bool 点值 / 空数值集
    assert (
        _val_err(lambda: sort_key_values(pts, "", metric_getter=_synth_getter))
        == "排序键的指标名必须是非空字符串，得到 ''"
    )
    for bad in (None, True, MetricCompare("kills", ">=", 1), ["kills"]):
        msg = _val_err(lambda b=bad: sort_key_values(pts, b, metric_getter=_synth_getter))
        assert msg.startswith("排序键必须是算术 / 聚合表达式节点（MetricBinary / MetricCall / MetricNeg / 七类聚合节点），得到 ")
    assert (
        _val_err(lambda: sort_key_values(pts, MetricBinary("+", "nil", 1), metric_getter=_synth_getter))
        == "未知指标 'nil'"
    )
    edge = _multi_edge_points()
    assert (
        _val_err(lambda: sort_key_values(edge, MetricBinary("+", "kills", 1), metric_getter=_synth_getter))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: sort_key_values(edge, MetricBinary("+", "flag", 1), metric_getter=_synth_getter))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: sort_key_values(edge, MetricAggregate("avg", "nil"), metric_getter=_synth_getter))
        == "聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 6 个点）"
    )
    assert (
        _val_err(lambda: sort_key_values(edge, MetricGroupAggregate("avg_by", "g", "nil"), metric_getter=_synth_getter))
        == "分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 4 个点）"
    )
    # 聚合口径是整个 points：同一表达式在 compute_aggregates 下取到同一组表
    got = compute_aggregates(MetricCompare(G, ">=", 0), pts, metric_getter=_synth_getter)[G]
    assert got == {"X": 6.0, "Y": 22 / 3}

    # 4) 自定义 axis_getter（无 params 点表，轴放在 summary）与缺失时的报错
    flat = _flat_axis_points()
    assert _close_seq(
        sort_key_values(
            flat, MetricGroupAggregate("avg_by", "g", "kills"), metric_getter=_synth_getter, axis_getter=_synth_axis
        ),
        [16 / 3, 16 / 3, 16 / 3, 6.0, 6.0],
    )
    assert (
        _val_err(lambda: sort_key_values(flat, MetricGroupAggregate("avg_by", "g", "kills"), metric_getter=_synth_getter))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )

    # 5) 空候选点集
    assert sort_key_values([], "kills", metric_getter=_synth_getter) == ()
    assert sort_key_values([], MetricBinary("*", "kills", 2), metric_getter=_synth_getter) == ()
    assert sort_key_values([], G, metric_getter=_synth_getter) == ()
    assert (
        _val_err(lambda: sort_key_values([], MetricAggregate("avg", "kills"), metric_getter=_synth_getter))
        == "聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )

    # 6) 直接 _arith_value 旧口径不受影响（裸指标名不折常量）
    assert _arith_value(MetricBinary("*", "kills", 2), pts[0], _synth_getter, {}, None) == 8.0


def test_rank_points_with_expression_keys():
    """走查 KC：纯查询层 —— rank_points / top_points / rank_points_multi / top_points_multi / top_points_by_group 接纳排序键节点。"""
    pts = _nested_points()
    G = MetricGroupAggregate("avg_by", "g", "kills")
    kill_expr = MetricBinary("-", "kills", G)

    # 1) 单键：分组聚合升 / 降序、top n
    asc = rank_points(pts, G, metric_value=_synth_getter)
    assert _names([p for p, _v in asc]) == ["a", "b", "e", "c", "d", "f"]
    assert _close_seq([v for _p, v in asc], [6.0, 6.0, 6.0, 22 / 3, 22 / 3, 22 / 3])
    desc = rank_points(pts, G, maximize=True, metric_value=_synth_getter)
    assert _names([p for p, _v in desc]) == ["c", "d", "f", "a", "b", "e"]
    assert _names([p for p, _v in top_points(pts, G, 2, metric_value=_synth_getter)]) == ["a", "b"]
    assert _names(
        [p for p, _v in top_points(pts, G, 2, maximize=True, metric_value=_synth_getter)]
    ) == ["c", "d"]

    # 2) 逐点算术 − 分组聚合：f −13/3 < a −2 < e 0 < d 5/3 < b 2 < c 8/3
    diff = rank_points(pts, kill_expr, metric_value=_synth_getter)
    assert _names([p for p, _v in diff]) == ["f", "a", "e", "d", "b", "c"]
    assert _close_seq([v for _p, v in diff], [-13 / 3, -2.0, 0.0, 5 / 3, 2.0, 8 / 3])
    assert _names([p for p, _v in top_points(pts, kill_expr, 2, metric_value=_synth_getter)]) == ["f", "a"]

    # 3) 折成指标名 / 折成常量 / 常量折叠等价
    plain = rank_points(pts, "kills", metric_value=_synth_getter)
    assert _names([p for p, _v in plain]) == ["f", "a", "e", "b", "d", "c"]
    folded_name = rank_points(pts, MetricBinary("+", "kills", 0), metric_value=_synth_getter)
    assert _names([p for p, _v in folded_name]) == ["f", "a", "e", "b", "d", "c"]
    assert _close_seq([v for _p, v in folded_name], [3, 4, 6, 8, 9, 10])
    zero = rank_points(pts, MetricBinary("-", "kills", "kills"), metric_value=_synth_getter)
    assert _names([p for p, _v in zero]) == ["a", "b", "c", "d", "e", "f"]
    assert _close_seq([v for _p, v in zero], [0.0] * 6)
    assert _names(
        [p for p, _v in rank_points(pts, MetricCall("abs", MetricNeg("kills")), metric_value=_synth_getter)]
    ) == ["f", "a", "e", "b", "d", "c"]

    # 4) 标量 / 分位 / 分组分位作排序键（常数 → 保原序；分组分位 → a/b/e 8、c/d/f 10）
    const_avg = rank_points(pts, MetricAggregate("avg", G), metric_value=_synth_getter)
    assert _names([p for p, _v in const_avg]) == ["a", "b", "c", "d", "e", "f"]
    assert all(_close(v, 20 / 3) for _p, v in const_avg)
    assert _names(
        [p for p, _v in rank_points(pts, MetricGroupQuantile("g", "kills", 90), metric_value=_synth_getter)]
    ) == ["a", "b", "e", "c", "d", "f"]
    assert _names(
        [p for p, _v in top_points(pts, MetricQuantile("kills", 90), 2, metric_value=_synth_getter)]
    ) == ["a", "b"]

    # 5) 多键字典序：[(6, kills)] → a(6,4) e(6,6) b(6,8) f(22/3,3) d(22/3,9) c(22/3,10)
    multi = rank_points_multi(pts, [G, "kills"], metric_value=_synth_getter)
    assert _names([p for p, _v in multi]) == ["a", "e", "b", "f", "d", "c"]
    assert _close_seq(
        [v for _p, v in multi],
        [(6.0, 4.0), (6.0, 6.0), (6.0, 8.0), (22 / 3, 3.0), (22 / 3, 9.0), (22 / 3, 10.0)],
    )
    assert _names(
        [p for p, _v in top_points_multi(pts, [G, "kills"], 3, metric_value=_synth_getter)]
    ) == ["a", "e", "b"]
    # maximize=[G]：G 大者在前（Y 组 22/3 > X 组 6.0），同组第二键 kills 仍升序 → f(3) d(9) c(10)
    mx = top_points_multi(pts, [G, "kills"], 3, maximize=[G], metric_value=_synth_getter)
    assert _names([p for p, _v in mx]) == ["f", "d", "c"]
    assert _close_seq([v for _p, v in mx], [(22 / 3, 3.0), (22 / 3, 9.0), (22 / 3, 10.0)])
    single_mx = rank_points_multi(pts, [G, "kills"], maximize=G, metric_value=_synth_getter)
    assert _names([p for p, _v in single_mx]) == ["f", "d", "c", "a", "e", "b"]
    # 折叠等价：maximize=[kills + 0] 等价 maximize=["kills"]
    assert _names(
        [p for p, _v in rank_points_multi(pts, [G, "kills"], maximize=[MetricBinary("+", "kills", 0)], metric_value=_synth_getter)]
    ) == _names([p for p, _v in rank_points_multi(pts, [G, "kills"], maximize=["kills"], metric_value=_synth_getter)])

    # 6) check_rank_metrics：归一 / 去重 / 非法项
    assert check_rank_metrics([G, "kills"]) == (G, "kills")
    assert check_rank_metrics(["kills", MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))]) == (
        "kills",
        G,
    )
    assert check_rank_metrics(["kills", MetricCall("abs", -3)]) == ("kills", 3.0)
    assert check_rank_metrics((MetricBinary("+", "kills", 0), MetricBinary("*", "kills", 2))) == (
        "kills",
        MetricBinary("*", "kills", 2),
    )
    assert (
        _val_err(lambda: check_rank_metrics([G, G]))
        == "metrics 不能有重复指标 avg_by(g, kills)"
    )
    assert (
        _val_err(lambda: check_rank_metrics([MetricBinary("+", "kills", 0), "kills"]))
        == "metrics 不能有重复指标 'kills'"
    )
    assert (
        _val_err(lambda: check_rank_metrics([MetricBinary("-", "kills", "kills"), MetricBinary("*", "kills", 0)]))
        == "metrics 不能有重复指标 0.0"
    )
    assert (
        _val_err(lambda: check_rank_metrics([G, MetricGroupAggregate("avg_by", "g", MetricBinary("*", "kills", 1))]))
        == "metrics 不能有重复指标 avg_by(g, kills)"
    )
    assert _val_err(lambda: check_rank_metrics([MetricCompare("kills", ">=", 1)])).startswith(
        "metrics 里的每个指标名必须是非空字符串，得到 "
    )
    assert _val_err(lambda: check_rank_metrics([G, ""])) == "metrics 里的每个指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: rank_points_multi(pts, ["kills", MetricBinary("+", "kills", 0)], metric_value=_synth_getter)) == (
        "metrics 不能有重复指标 'kills'"
    )

    # 7) maximize 成员校验：节点与 metrics 同归一口径、多余项排序（指标名先于节点）
    assert (
        _val_err(lambda: rank_points_multi(pts, ["kills"], maximize=[G], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: avg_by(g, kills)"
    )
    assert (
        _val_err(lambda: rank_points_multi(pts, ["kills"], maximize=["z", G], metric_value=_synth_getter))
        == "maximize 含有不在 metrics 中的指标: 'z'"
    )
    assert (
        _val_err(
            lambda: rank_points_multi(
                pts, ["kills"], maximize=[MetricBinary("-", "kills", "kills")], metric_value=_synth_getter
            )
        )
        == "maximize 含有不在 metrics 中的指标: 0.0"
    )
    assert _val_err(
        lambda: rank_points_multi(pts, ["kills"], maximize=[MetricCompare("kills", ">=", 1)], metric_value=_synth_getter)
    ).startswith("maximize 里的每个指标名必须是非空字符串，得到 ")
    assert _val_err(
        lambda: rank_points_multi(pts, ["kills"], maximize=MetricCompare("kills", ">=", 1), metric_value=_synth_getter)
    ).startswith("maximize 必须是指标名序列或单个指标名，得到 ")
    assert _val_err(
        lambda: rank_points_multi(pts, ["kills"], maximize=[G], metric_value=_synth_getter)
    ) == "maximize 含有不在 metrics 中的指标: avg_by(g, kills)"
    # 合法：maximize 含折叠等价节点（kills + 0 → 'kills'）
    ok_mx = rank_points_multi(pts, ["kills"], maximize=[MetricBinary("+", "kills", 0)], metric_value=_synth_getter)
    assert _names([p for p, _v in ok_mx]) == ["c", "d", "b", "e", "a", "f"]

    # 8) top_points_by_group：表达式聚合在每组自己的点集上求值；与整列口径对比
    H = MetricGroupAggregate("max_by", "h", "kills")
    grouped = top_points_by_group(
        pts,
        H,
        3,
        ["g"],
        axis_names=("g",),
        axis_values={"g": ("X", "Y")},
        canonicalize=lambda name: name,
        metric_value=_synth_getter,
    )
    # 组 X（a h1 4、b h2 8、e h1 6）→ max_by(h) = {1: 6.0, 2: 8.0}；组 Y（c 10、d 9、f 3）→ {1: 10.0, 2: 9.0}
    assert _names([p for p, _v in grouped]) == ["a", "e", "b", "d", "c", "f"]
    assert _close_seq([v for _p, v in grouped], [6.0, 6.0, 8.0, 9.0, 10.0, 10.0])
    # 整份点集口径（不同）：全点集 max_by(h) = {1: 10.0, 2: 9.0} → b/d 9.0 在前、再 a/c/e/f 10.0
    whole = rank_points(pts, H, metric_value=_synth_getter)
    assert _names([p for p, _v in whole]) == ["b", "d", "a", "c", "e", "f"]
    # 组内 avg_by(g, kills)：组 X 内仍是 X 组均值 6.0（并列取先 a）；组 Y 内 22/3（并列取先 c）
    by_avg = top_points_by_group(
        pts,
        G,
        1,
        ["g"],
        axis_names=("g",),
        axis_values={"g": ("X", "Y")},
        canonicalize=lambda name: name,
        metric_value=_synth_getter,
    )
    assert _names([p for p, _v in by_avg]) == ["a", "c"]
    assert _close_seq([v for _p, v in by_avg], [6.0, 22 / 3])
    # 单组 top n（n 大于组内点数）展开；校验顺序：metric 先于 n / group_by / points
    everyone = top_points_by_group(
        pts,
        G,
        99,
        ["g"],
        axis_names=("g",),
        axis_values={"g": ("X", "Y")},
        canonicalize=lambda name: name,
        metric_value=_synth_getter,
    )
    assert _names([p for p, _v in everyone]) == ["a", "b", "e", "c", "d", "f"]
    assert (
        _val_err(
            lambda: top_points_by_group(
                pts, "", 1, ["g"], axis_names=("g",), axis_values={"g": ("X", "Y")}, canonicalize=lambda n: n,
                metric_value=_synth_getter,
            )
        )
        == "metric 必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(
            lambda: top_points_by_group(
                pts, G, 1, ["g"], axis_names=("g",), axis_values={"g": ("X", "Y")}, canonicalize=lambda n: n,
                maximize="yes", metric_value=_synth_getter,
            )
        )
        == "maximize 必须是 bool，得到 'yes'"
    )

    # 9) 空点集 / 旧契约：校验顺序 metric → maximize → n → points
    assert _val_err(lambda: rank_points([], G, metric_value=_synth_getter)) == "points 不能为空"
    assert _val_err(lambda: rank_points([], "", metric_value=_synth_getter)) == "metric 必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: top_points([], G, 0, metric_value=_synth_getter))
        == "n 必须是 >= 1 的整数，得到 0"
    )
    assert _val_err(lambda: top_points_multi([], [G], 1, maximize=[G], metric_value=_synth_getter)) == "points 不能为空"
    assert _val_err(lambda: top_points_multi([], [G], 1, maximize=["z"], metric_value=_synth_getter)) == (
        "maximize 含有不在 metrics 中的指标: 'z'"
    )


def test_top_grid_expressions_on_walkthrough_d_lmkd():
    """走查 KD：走查 D（lmkd 4 点 2×2）—— top_grid / top_grid_multi / top_grid_by 用分组聚合 / 逐点算术作排序键。"""
    res = _walk_d_grid()
    assert len(res) == 4 and isinstance(res, WhatIfResult)
    assert res.axis_names == (SOME, THRASH)
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    G_SOME = MetricGroupAggregate("avg_by", SOME, "kills")
    # 组 SOME=40（P0 kills 1、P1 0）→ 0.5；SOME=6（P2、P3 均 0）→ 0.0

    # 1) top_grid：分组聚合升序 → P2 / P3 先；maximize → P0 / P1 先；轴收窄
    low = res.top_grid(G_SOME, 2)
    assert isinstance(low, WhatIfResult) and low is not res
    assert _ids(low.points) == (id(p2), id(p3))
    assert low.axis_names == res.axis_names
    assert low.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert low.values("kills") == [0, 0]
    high = res.top_grid(G_SOME, 2, maximize=True)
    assert _ids(high.points) == (id(p0), id(p1))
    assert high.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert high.values("kills") == [1, 0]

    # 2) top_grid_by：组内重算（组 SOME=6 两行均 0.0 → 并列取先 P2；组 40 → P0 0.5 < P1 0.5 并列取先 P0）
    one = res.top_grid_by([SOME], G_SOME, 1)
    assert _ids(one.points) == (id(p0), id(p2))
    assert one.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0,)}
    assert one.values("kills") == [1, 0]
    # 按 THRASH 分组每组取 2：组 50 → [P2 (0.0), P0 (0.5)]；组 300 → [P1, P3] 均 0.0 并列取先
    two = res.top_grid_by([THRASH], G_SOME, 2)
    assert _ids(two.points) == (id(p2), id(p0), id(p1), id(p3))
    assert two.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 3) top_grid_multi：[(G, kills)] → P2 (0,0)、P3 (0,0)、P1 (0.5,0)、P0 (0.5,1)；maximize=[G] → P1、P0
    m3 = res.top_grid_multi([G_SOME, "kills"], 3)
    assert _ids(m3.points) == (id(p2), id(p3), id(p1))
    assert m3.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    m2 = res.top_grid_multi([G_SOME, "kills"], 2, maximize=[G_SOME])
    assert _ids(m2.points) == (id(p1), id(p0))
    assert m2.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    # 单节点 maximize 等价序列；折叠等价节点（avg_by(SOME, kills * 1)）同样被接纳
    m2b = res.top_grid_multi([G_SOME, "kills"], 2, maximize=G_SOME)
    assert _ids(m2b.points) == (id(p1), id(p0))
    m2c = res.top_grid_multi(
        [G_SOME, "kills"], 2, maximize=[MetricGroupAggregate("avg_by", SOME, MetricBinary("*", "kills", 1))]
    )
    assert _ids(m2c.points) == (id(p1), id(p0))
    assert _val_err(lambda: res.top_grid_multi([G_SOME, "kills"], 1, maximize=["bogus"])) == (
        "maximize 含有不在 metrics 中的指标: 'bogus'"
    )
    assert _val_err(lambda: res.top_grid_multi(["kills", MetricBinary("+", "kills", 0)], 1)) == (
        "metrics 不能有重复指标 'kills'"
    )

    # 4) 逐点算术 / 折叠指标名 / 常量：与旧字符串口径并列兼容
    plus = res.top_grid(MetricBinary("+", "kills", 1), 1)
    assert _ids(plus.points) == (id(p1),)
    assert plus.values("kills") == [0]
    named_a = res.top_grid(MetricBinary("+", "kills", 0), 3)
    named_b = res.top_grid("kills", 3)
    assert _ids(named_a.points) == _ids(named_b.points) == (id(p1), id(p2), id(p3))
    const = res.top_grid(MetricBinary("-", "kills", "kills"), 2)
    assert _ids(const.points) == (id(p0), id(p1))
    assert const.values("kills") == [1, 0]

    # 5) 标量聚合：avg(first_kill_step) 只取有值的 P0（2）→ 2.0 恒值 → 保原序
    avg_fks = res.top_grid(MetricAggregate("avg", "first_kill_step"), 2)
    assert _ids(avg_fks.points) == (id(p0), id(p1))
    assert avg_fks.values("first_kill_step") == [2, None]

    # 6) 报错：未知指标 / 表达式内 None / 分组空数值集 / 参数校验
    assert (
        _val_err(lambda: res.top_grid(MetricAggregate("avg", "bogus"), 1))
        == "未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert (
        _val_err(lambda: res.top_grid(MetricBinary("+", "first_kill_step", 1), 1))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.top_grid(MetricGroupAggregate("avg_by", SOME, "first_kill_step"), 1))
        == "分组聚合 'avg_by' 的指标 'first_kill_step' 在轴 'backpressure.some_threshold' = 6.0 这一组里没有任何数值（共 2 个点）"
    )
    assert _val_err(lambda: res.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"
    assert _val_err(lambda: res.top_grid(MetricCompare("kills", ">=", 1), 1)).startswith(
        "metric 必须是非空字符串，得到 "
    )
    assert _val_err(lambda: res.top_grid(MetricBinary("+", "kills", 1), 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: res.top_grid(G_SOME, 1, maximize="yes")) == "maximize 必须是 bool，得到 'yes'"

    # 7) 原结果不被修改
    assert len(res) == 4
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))


def test_top_grid_expressions_on_walkthrough_o_memcg():
    """走查 KE：走查 O（memcg 6 点 3×2）—— 分组均值 / 分组分位 / 逐点差作排序键，top_grid / top_grid_by / top_grid_multi。"""
    o = _walk_o_grid()
    assert len(o) == 6 and isinstance(o, MemcgWhatIfResult)
    assert o.axis_names == (BG_HIGH, ZRAM)
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = o.points

    G = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    # 组 0 → 2 700.0；组 1 000 → (2 900 + 3 350)/2 = 3 125.0；组 1 600 → (2 900 + 3 200)/2 = 3 050.0

    # 1) top_grid：升序 → O0 / O1；maximize → O2 / O3
    low = o.top_grid(G, 2)
    assert _ids(low.points) == (id(o0), id(o1))
    assert low.axis_values == {BG_HIGH: (0,), ZRAM: (0, 1_000)}
    assert low.values("free_kb") == [2_700, 2_700]
    high = o.top_grid(G, 2, maximize=True)
    assert _ids(high.points) == (id(o2), id(o3))
    assert high.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
    assert high.values("free_kb") == [2_900, 3_350]

    # 2) 分组分位 quantile_by(BG_HIGH, free_kb, 90)：组 0 → 2 700；组 1 000 → 3 350；组 1 600 → 3 200
    q = o.top_grid(MetricGroupQuantile(BG_HIGH, "free_kb", 90), 3)
    assert _ids(q.points) == (id(o0), id(o1), id(o4))
    assert q.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert q.values("free_kb") == [2_700, 2_700, 2_900]

    # 3) 逐点算术 − 分组聚合：free_kb − G → O3 −225 < O5 −150 < O0/O1 0 < O4 150 < O2 225
    diff = o.top_grid(MetricBinary("-", G, "free_kb"), 3)
    assert _ids(diff.points) == (id(o3), id(o5), id(o0))
    assert diff.values("free_kb") == [3_350, 3_200, 2_700]

    # 4) top_grid_by：按 ZRAM 分组，组内重算 avg_by(BG_HIGH, free_kb)
    #    zram=0 组（O0 0→2 700、O2 1000→2 900、O4 1600→2 900）→ O0、O2；
    #    zram=1 000 组（O1 2 700、O3 3 350、O5 3 200）→ O1、O5
    by = o.top_grid_by([ZRAM], G, 2)
    assert _ids(by.points) == (id(o0), id(o2), id(o1), id(o5))
    assert by.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert by.values("free_kb") == [2_700, 2_900, 2_700, 3_200]

    # 5) top_grid_multi：[G, free_kb] 升序 → O0 (2 700, 2 700)、O1 (2 700, 2 700)；maximize=[G] → O2 (3 125, 2 900)、O3 (3 125, 3 350)
    m2 = o.top_grid_multi([G, "free_kb"], 2)
    assert _ids(m2.points) == (id(o0), id(o1))
    assert m2.values("free_kb") == [2_700, 2_700]
    mx = o.top_grid_multi([G, "free_kb"], 2, maximize=[G])
    assert _ids(mx.points) == (id(o2), id(o3))
    assert mx.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
    assert mx.values("free_kb") == [2_900, 3_350]

    # 6) 报错与只读
    assert (
        _val_err(lambda: o.top_grid(MetricGroupAggregate("avg_by", BG_HIGH, "bogus"), 1))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: o.top_grid(MetricBinary("+", "first_oom_kill_step", 1), 1))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert _val_err(lambda: o.top_grid(G, 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: o.top_grid_by([ZRAM], G, 1, maximize=1)) == "maximize 必须是 bool，得到 1"
    assert len(o) == 6
    assert _ids(o.points) == tuple(id(p) for p in (o0, o1, o2, o3, o4, o5))
    assert o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}


def test_top_grid_expressions_on_global_walkthrough_cp_and_di():
    """走查 KF：整机联动 —— CP 2×2 网格与 DI 3 行报告上，分组聚合 / 分组 min_by 作排序键。"""
    # ---- CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4 and isinstance(res, MemcgGlobalWhatIfResult)
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    p0, p1, p2, p3 = res.points

    G = MetricGroupAggregate("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    # 组 800 → (0 + 2)/2 = 1.0；组 850 → (3 + 3)/2 = 3.0
    low = res.top_grid(G, 2)
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1000)}
    assert low.values("lmkd_blocked_steps") == [0, 2]
    high = res.top_grid(G, 2, maximize=True)
    assert _ids(high.points) == (id(p2), id(p3))
    assert high.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1000)}
    assert high.values("lmkd_blocked_steps") == [3, 3]

    # 分组节点作聚合输入的嵌套排序键：min_by(MIN_ADJ, avg_by(MIN_ADJ, blocked)) → 800 → 1.0、850 → 3.0 同序
    nested = MetricGroupAggregate("min_by", MIN_ADJ, G)
    assert _ids(res.top_grid(nested, 2).points) == (id(p0), id(p1))
    assert _ids(res.top_grid(nested, 2, maximize=True).points) == (id(p2), id(p3))

    # top_grid_by([TIMEOUT])：timeout=0 组 [P0 (800→0.0), P2 (850→3.0)] → P0；timeout=1 000 组 [P1 (2.0), P3 (3.0)] → P1
    by = res.top_grid_by([TIMEOUT], G, 1)
    assert _ids(by.points) == (id(p0), id(p1))
    assert by.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert by.values("lmkd_blocked_steps") == [0, 2]

    assert _val_err(lambda: res.top_grid(MetricAggregate("avg", "no_such_metric"), 1)) == (
        "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    # avg(first_under_min_step) 只取有值的 3 个点（1）→ 1.0 恒值 → 保原序 P0 / P1
    avg_under = res.top_grid(MetricAggregate("avg", "first_under_min_step"), 2)
    assert _ids(avg_under.points) == (id(p0), id(p1))
    assert avg_under.values("first_under_min_step") == [None, 1]
    assert _val_err(lambda: res.top_grid(G, 1, maximize=0)) == "maximize 必须是 bool，得到 0"
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]

    # ---- DI 3 行报告 ----
    rep = _di_report()
    assert len(rep) == 3 and isinstance(rep, MemcgGlobalCostBenefitReport)
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    r0, r1, r2 = rep.rows

    G_T = MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_blocked_steps")
    # 每个 timeout 各 1 行 → 组值即该行自身：r0 0.0、r1 2.0、r2 3.0
    sub = rep.top_grid(G_T, 2)
    assert isinstance(sub, MemcgGlobalCostBenefitReport) and sub is not rep
    assert _ids(sub.rows) == (id(r0), id(r1))
    assert sub.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_blocked_steps for r in sub.rows] == [0, 2]
    top = rep.top_grid(G_T, 2, maximize=True)
    assert _ids(top.rows) == (id(r2), id(r1))
    # 子报告的轴快照按子行升序去重：r2(2000) / r1(1000) → (1_000, 2_000)
    assert top.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in top.rows] == [3, 2]
    # avg_by(TIMEOUT, lmkd_kills) → [2.0, 2.0, 1.0] → top1 r2
    kill_avg = rep.top_grid(MetricGroupAggregate("avg_by", TIMEOUT, "lmkd_kills"), 1)
    assert _ids(kill_avg.rows) == (id(r2),)
    assert kill_avg.lmkd_kill_timeout_ms == (2_000,)
    # top_grid_by([LOW])：low_kb 只有 500 一组（3 行全在组内）→ 组内重算 avg_by(TIMEOUT, blocked) = {0: 0.0, 1000: 2.0, 2000: 3.0}
    by_low = rep.top_grid_by([LOW], G_T, 2)
    assert _ids(by_low.rows) == (id(r0), id(r1))
    assert by_low.lmkd_kill_timeout_ms == (0, 1_000)
    # 逐点算术 − 聚合：blocked − G_T → r0 0.0、r1 0.0、r2 0.0 恒值（每组只有自己）→ 保原序
    zero = rep.top_grid(MetricBinary("-", "lmkd_blocked_steps", G_T), 2)
    assert _ids(zero.rows) == (id(r0), id(r1))
    assert _val_err(lambda: rep.top_grid(MetricAggregate("avg", "bogus"), 1)) == (
        "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert _val_err(lambda: rep.top_grid(G_T, 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(r0), id(r1), id(r2))


def test_top_grid_expressions_on_cost_benefit_walkthrough_g_and_q():
    """走查 KG：两类代价-收益报告（G 4 行 lmkd / Q 12 行 cgroup）—— 分组均值 / 分组分位 / 嵌套聚合作排序键。"""
    # ---- G：CostBenefitReport 4 行 ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    r0, r1, r2, r3 = cb.rows
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)

    g_avg = MetricGroupAggregate("avg_by", SOME, "peak_some")
    # some=6 → (23 + 26)/2 = 24.5；some=20 → (30 + 33)/2 = 31.5
    low = cb.top_grid(g_avg, 2)
    assert isinstance(low, CostBenefitReport) and low is not cb
    assert _ids(low.rows) == (id(r0), id(r1))
    assert low.some_thresholds == (6.0,)
    assert low.swap_cost_some_per_mb == (0.0, 2.56)
    high = cb.top_grid(g_avg, 2, maximize=True)
    assert _ids(high.rows) == (id(r2), id(r3))
    assert high.some_thresholds == (20.0,)
    assert [r.peak_some for r in high.rows] == [30.0, 33.0]

    # 分组分位：quantile_by(SOME, peak_some, 90) → some=6 组 26.0、some=20 组 33.0
    q = cb.top_grid(MetricGroupQuantile(SOME, "peak_some", 90), 2)
    assert _ids(q.rows) == (id(r0), id(r1))
    qmx = cb.top_grid(MetricGroupQuantile(SOME, "peak_some", 90), 2, maximize=True)
    assert _ids(qmx.rows) == (id(r2), id(r3))

    # 嵌套聚合：max(avg_by(SOME, peak_some)) = 31.5 恒值 → 保原序；逐点差 peak_some − g_avg → 6 组 [−1.5, 1.5]、20 组 [−1.5, 1.5] → r0 先
    const = cb.top_grid(MetricAggregate("max", g_avg), 2)
    assert _ids(const.rows) == (id(r0), id(r1))
    assert const.some_thresholds == (6.0,)
    # 逐点差 peak_some − g_avg：r0 −1.5、r1 1.5、r2 −1.5、r3 1.5 → 升序 r0 / r2 并列 −1.5 取先
    diff = cb.top_grid(MetricBinary("-", "peak_some", g_avg), 2)
    assert _ids(diff.rows) == (id(r0), id(r2))
    assert diff.some_thresholds == (6.0, 20.0)
    assert diff.swap_cost_some_per_mb == (0.0,)

    # top_grid_by([SOME])：每组内 avg_by(SOME, peak_some) → 6 组 24.5 并列 → r0；20 组 31.5 并列 → r2
    by = cb.top_grid_by([SOME], g_avg, 1)
    assert _ids(by.rows) == (id(r0), id(r2))
    assert by.some_thresholds == (6.0, 20.0)
    assert by.swap_cost_some_per_mb == (0.0,)

    # top_grid_multi：[g_avg, peak_some] → r0 (24.5, 23)、r1 (24.5, 26)、r2 (31.5, 30)、r3 (31.5, 33)
    m2 = cb.top_grid_multi([g_avg, "peak_some"], 2)
    assert _ids(m2.rows) == (id(r0), id(r1))
    assert m2.some_thresholds == (6.0,)
    mmx = cb.top_grid_multi([g_avg, "peak_some"], 2, maximize=[g_avg])
    assert _ids(mmx.rows) == (id(r2), id(r3))
    assert mmx.some_thresholds == (20.0,)

    assert _val_err(lambda: cb.top_grid(MetricAggregate("avg", "bogus"), 1)) == "未知的 CostBenefitRow 指标 'bogus'"
    assert (
        _val_err(lambda: cb.top_grid(MetricBinary("+", "zram_compress_order", 1), 1))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert _val_err(lambda: cb.top_grid(g_avg, 0)) == "n 必须是 >= 1 的整数，得到 0"
    assert _val_err(lambda: cb.top_grid("", 1)) == "metric 必须是非空字符串，得到 ''"
    assert cb.some_thresholds == (6.0, 20.0)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))

    # ---- Q：MemcgCostBenefitReport 12 行 ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    R = mq.rows
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)

    g_rec = MetricGroupAggregate("avg_by", BG_HIGH, "total_reclaimed_kb")
    # high=0 → 0.0（行 0-3）；high=1 000 → (200+200+1 100+1 100)/4 = 650.0（行 4-7）；high=1 600 → (200+200+800+800)/4 = 500.0（行 8-11）
    q4 = mq.top_grid(g_rec, 4)
    assert isinstance(q4, MemcgCostBenefitReport) and q4 is not mq
    assert _ids(q4.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
    assert q4.high_kb == (0,)
    assert q4.zram_limit_kb == (0, 1_000)
    assert q4.compress_ms_per_mb == (0.0, 5.12)
    q4mx = mq.top_grid(g_rec, 4, maximize=True)
    assert _ids(q4mx.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7))
    assert q4mx.high_kb == (1_000,)
    assert q4mx.compress_ms_per_mb == (0.0, 5.12)

    # 分组分位：quantile_by(BG_HIGH, total_reclaimed_kb, 90) → high=0 → 0.0；high=1 000 → 1 100.0；high=1 600 → 800.0
    qq = mq.top_grid(MetricGroupQuantile(BG_HIGH, "total_reclaimed_kb", 90), 6)
    assert _ids(qq.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3, 8, 9))
    assert qq.high_kb == (0, 1_600)
    assert qq.zram_limit_kb == (0, 1_000)
    assert qq.compress_ms_per_mb == (0.0, 5.12)

    # 嵌套聚合：avg(avg_by(BG_HIGH, total_reclaimed_kb)) = (0*4 + 650*4 + 500*4)/12 = 1150/3 恒值 → 保原序
    const = mq.top_grid(MetricAggregate("avg", g_rec), 3)
    assert _ids(const.rows) == tuple(id(R[i]) for i in (0, 1, 2))
    assert const.high_kb == (0,)

    # top_grid_by([ZRAM])：zram=0 组（行 0,1,4,5,8,9）内重算 → high=0 的 R0/R1 均值 0.0 先得 R0、R1；
    # zram=1 000 组（行 2,3,6,7,10,11）→ R2/R3 均值 0.0 先得 R2、R3
    by = mq.top_grid_by([ZRAM], g_rec, 2)
    assert _ids(by.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3))
    assert by.high_kb == (0,)
    assert by.zram_limit_kb == (0, 1_000)
    assert by.compress_ms_per_mb == (0.0, 5.12)

    # top_grid_multi：[g_rec, total_reclaimed_kb] → R0 (0, 0)、R1 (0, 0) 先
    m2 = mq.top_grid_multi([g_rec, "total_reclaimed_kb"], 2)
    assert _ids(m2.rows) == tuple(id(R[i]) for i in (0, 1))
    assert m2.high_kb == (0,)
    assert m2.zram_limit_kb == (0,)
    assert m2.compress_ms_per_mb == (0.0, 5.12)

    assert _val_err(lambda: mq.top_grid(MetricGroupAggregate("avg_by", BG_HIGH, "bogus"), 1)).startswith(
        "未知的 MemcgCostBenefitRow 指标"
    )
    assert (
        _val_err(lambda: mq.top_grid(MetricGroupAggregate("avg_by", BG_HIGH, "group.bg.high_kb"), 1))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.top_grid(g_rec, True)) == "n 必须是 >= 1 的整数，得到 True"
    assert _val_err(lambda: mq.top_grid(g_rec, 1, maximize=1)) == "maximize 必须是 bool，得到 1"
    assert len(mq) == 12
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
