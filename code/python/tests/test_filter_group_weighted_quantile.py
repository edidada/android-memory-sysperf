"""按轴分组加权分位节点 MetricGroupWeightedQuantile(axis, metric, weight, q)（7.58；knowledge/04 第 4.43 节）。

7.57 报告 §6 遗留第 1 条挂着「按轴分组聚合剩余维度：仍缺 `wmedian_by` / 加权分位」。7.58 补上按轴分组加权分位节点：

- `MetricGroupWeightedQuantile(axis, metric, weight, q)`（表达式写法固定 `wquantile_by(axis, metric, weight, q)`，
  `q` ∈ 1 ~ 100 整数；`q = 50` 即按轴分组加权中位数）：候选点集按 `axis_getter(point, axis)` 的取值分区（默认 `point_axis`
  读 `point.params[axis]`，保持首次出现顺序），组内逐点用 `_weighted_point_value` 取值（指标名取值 `None` 整点跳过且不求权重、
  逐点表达式遇 `None` 报错不跳过），权重走 `_arith_value(node.weight, point, metric_getter)`（权重为负报
  `分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0`），按加权最近秩求值：`(取值, 权重)` 按取值稳定升序，`target =
  total * q / 100.0`，累计权重首个 `>= target` 的取值为组值（`float`；零权重点不贡献、单点组恒取该值、等权时与 `quantile_by`
  数值一致）；
- 构造校验顺序 = 轴名 → 指标输入（`_check_aggregate_input`）→ 权重（`_check_arith_operand` + 拒嵌套聚合）→ `q`；
- 组内无有效点报 `分组聚合 'wquantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`；
  组内 Σ 权重为 0 报 `分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位`；
- 描述 `_describe_arith` 写 `wquantile_by(轴, 输入描述, 权重描述, q)`；`_normalize_filter` 拒直接当条件；
- 六个结果类模块同样导出 `MetricGroupWeightedQuantile`，三个报告类仍导出 `point_axis`。

走查 IO ~ IS（对应 knowledge/04 4.43.1）。
"""

import math
from types import SimpleNamespace

import sysperf.cost_benefit as cost_benefit_mod
import sysperf.lmkd_whatif as lmkd_whatif_mod
import sysperf.memcg_cost_benefit as memcg_cost_benefit_mod
import sysperf.memcg_global_cost_benefit as memcg_global_cost_benefit_mod
import sysperf.memcg_global_filter as mgf
import sysperf.memcg_global_whatif as memcg_global_whatif_mod
import sysperf.memcg_whatif as memcg_whatif_mod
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
    FILTER_GRID_NO_CONDITIONS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    MetricNeg,
    MetricNot,
    MetricQuantile,
    MetricWeighted,
    _arith_value,
    _describe_arith,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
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


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_group_quantile 同口径）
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


def _wq(axis, metric, weight, q):
    return MetricGroupWeightedQuantile(axis, metric, weight, q)


def _group_points():
    """合成 6 点表：g = X(a / b / e)、Y(c / d / f)；h = 1(a / c / e / f)、2(b / d)。"""
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 4, "reclaimed": 0, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 7, "reclaimed": 2, "steps": 1, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 2, "reclaimed": 5, "steps": 3, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _group_edge_points():
    rows = [
        ("ok1", "A", {"kills": 2, "nil": None, "flag": True, "text": "x", "nan": float("nan"), "zero": 0}),
        ("ok2", "A", {"kills": 4, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil1", "B", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil2", "B", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one1", "C", {"kills": 7, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one2", "C", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
    ]
    return [SimpleNamespace(name=n, params={"g": g}, summary=s) for n, g, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _group_wq_val(node, points, **kwargs):
    got = compute_aggregates(
        MetricCompare(node, ">=", 0),
        points,
        metric_getter=kwargs.pop("metric_getter", _synth_getter),
        **kwargs,
    )
    assert list(got) == [node]
    return got[node]


def _pure_ids(points, where):
    kept = filter_by_metrics(points, where, metric_getter=_synth_getter)
    return _names(kept)


# ---------------------------------------------------------------------------
# 7.58：按轴分组加权分位节点 MetricGroupWeightedQuantile(axis, metric, weight, q)
# ---------------------------------------------------------------------------


def test_group_weighted_quantile_pure_layer():
    """走查 IO：纯层（导出 / 构造校验 / 嵌套 / 描述 / 求值 / 报错点表 / 纯层过滤）。"""
    # 1) 六个结果类模块同导出、三报告类仍导出 point_axis
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricGroupWeightedQuantile is MetricGroupWeightedQuantile
        assert mod.MetricGroupQuantile is MetricGroupQuantile
    for mod in (cost_benefit_mod, memcg_cost_benefit_mod, memcg_global_cost_benefit_mod):
        assert mod.point_axis is point_axis

    # 2) 构造 / 字段 / == / hash / repr / 去重 / 不等旧节点
    node = _wq("g", "kills", "steps", 50)
    assert node.axis == "g" and node.metric == "kills" and node.weight == "steps" and node.q == 50
    assert node == MetricGroupWeightedQuantile("g", "kills", "steps", 50)
    assert hash(node) == hash(MetricGroupWeightedQuantile("g", "kills", "steps", 50))
    assert repr(node) == "MetricGroupWeightedQuantile(axis='g', metric='kills', weight='steps', q=50)"
    assert len({node, MetricGroupWeightedQuantile("g", "kills", "steps", 50), _wq("g", "kills", "steps", 90)}) == 2
    assert node != MetricGroupQuantile("g", "kills", 50)
    assert node != MetricGroupWeighted("wavg_by", "g", "kills", "steps")
    assert node != _wq("g", "kills", "reclaimed", 50)
    assert node != _wq("g", "kills", "steps", 90)

    # 3) 校验顺序：轴名 → 指标输入 → 权重 → q
    assert _val_err(lambda: _wq("", "kills", "steps", 50)) == "分组轴名必须是非空字符串，得到 ''"
    assert _val_err(lambda: _wq(None, "kills", "steps", 50)) == "分组轴名必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricGroupWeightedQuantile(5, "kills", "steps", 50)) == "分组轴名必须是非空字符串，得到 5"
    for bad in ("", None, 5, True, []):
        assert _val_err(lambda b=bad: _wq("g", b, "steps", 50)) == (
            f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
    assert _val_err(lambda: _wq("g", MetricAggregate("avg", "kills"), "steps", 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert _val_err(lambda: _wq("g", MetricGroupQuantile("g", "kills", 50), "steps", 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 50)"
    )
    assert _val_err(lambda: _wq("g", node, "steps", 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    # 权重：7.47 旧文案
    assert _val_err(lambda: _wq("g", "kills", None, 50)) == (
        "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert _val_err(lambda: _wq("g", "kills", ["steps"], 50)) == (
        "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 ['steps']"
    )
    assert _val_err(lambda: _wq("g", "kills", "", 50)) == "算术表达式里的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: _wq("g", "kills", True, 50)) == "算术表达式操作数不能是 bool，得到 True"
    assert _val_err(lambda: _wq("g", "kills", float("nan"), 50)) == (
        "算术表达式操作数必须是有限数值，得到 nan"
    )
    # 权重拒嵌套聚合
    assert _val_err(lambda: _wq("g", "kills", MetricAggregate("sum", "steps"), 50)) == (
        "分组加权分位的权重不能再嵌套聚合函数，得到 sum(steps)"
    )
    assert _val_err(lambda: _wq("g", "kills", MetricNeg(MetricQuantile("steps", 50)), 50)) == (
        "分组加权分位的权重不能再嵌套聚合函数，得到 -quantile(steps, 50)"
    )
    assert _val_err(lambda: _wq("g", "kills", MetricWeighted("wsum", "kills", "steps"), 50)) == (
        "分组加权分位的权重不能再嵌套聚合函数，得到 wsum(kills, steps)"
    )
    assert _val_err(
        lambda: _wq(
            "g",
            "kills",
            MetricCall("abs", MetricBinary("+", "steps", MetricAggregate("sum", "kills"))),
            50,
        )
    ) == "分组加权分位的权重不能再嵌套聚合函数，得到 abs((steps + sum(kills)))"
    # q 校验
    for bad_q in (0, 101, -1, True, False, 50.0, "90", None):
        assert _val_err(lambda q=bad_q: _wq("g", "kills", "steps", q)) == (
            f"分位 q 必须是 1 ~ 100 的整数，得到 {bad_q!r}"
        )
    # 四字段优先级
    assert _val_err(lambda: MetricGroupWeightedQuantile("", 123, None, 0)) == "分组轴名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricGroupWeightedQuantile("g", "", None, 0)) == (
        "聚合函数的指标名必须是非空字符串，得到 ''"
    )
    assert _val_err(lambda: MetricGroupWeightedQuantile("g", "kills", None, 0)) == (
        "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert _val_err(lambda: _wq("g", MetricAggregate("avg", "kills"), None, 0)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert _val_err(lambda: _wq("g", "kills", MetricAggregate("sum", "steps"), 0)) == (
        "分组加权分位的权重不能再嵌套聚合函数，得到 sum(steps)"
    )
    assert _val_err(lambda: _wq("g", "kills", "steps", 0)) == "分位 q 必须是 1 ~ 100 的整数，得到 0"

    # 4) 反向嵌套被拒
    assert _val_err(lambda: MetricAggregate("avg", node)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    assert _val_err(lambda: MetricQuantile(node, 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    assert _val_err(lambda: MetricWeighted("wavg", "kills", node)) == (
        "加权聚合的权重不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    assert _val_err(lambda: MetricGroupAggregate("avg_by", "h", node)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    assert _val_err(lambda: MetricGroupWeighted("wavg_by", "h", "kills", node)) == (
        "分组加权聚合的权重不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )
    assert _val_err(lambda: MetricGroupQuantile("h", node, 50)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 wquantile_by(g, kills, steps, 50)"
    )

    # 5) 可作算术操作数；直接当条件被拒
    assert MetricBinary("+", node, 1).left is node
    assert MetricCall("round", node).args == (node,)
    assert MetricCompare(node, ">=", 0).left is node
    assert MetricNeg(node).operand is node
    assert _val_err(lambda: normalize_filter(node)) == (
        "聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: check_filter_expr(node)) == (
        "聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricNot(node))) == (
        "聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricNeg(node))) == (
        "算术节点 -wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter({"all": [node]})) == (
        "聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 6) 描述
    assert _describe_arith(node) == "wquantile_by(g, kills, steps, 50)"
    assert _describe_arith(_wq("g", "kills", 1, 50)) == "wquantile_by(g, kills, 1, 50)"
    expr_node = _wq("g", MetricBinary("-", "kills", "reclaimed"), MetricBinary("*", "steps", 2), 90)
    assert _describe_arith(expr_node) == "wquantile_by(g, (kills - reclaimed), (steps * 2), 90)"
    assert _describe_arith(MetricNeg(node)) == "-wquantile_by(g, kills, steps, 50)"
    assert _describe_arith(MetricBinary("+", node, 1)) == "(wquantile_by(g, kills, steps, 50) + 1)"
    assert _describe_arith(MetricCall("floor", node)) == "floor(wquantile_by(g, kills, steps, 50))"
    assert describe_filter(MetricCompare("kills", ">", node)) == "kills > wquantile_by(g, kills, steps, 50)"
    assert (
        describe_filter(MetricCompare("kills", ">=", _wq("g", "kills", 1, 50)))
        == "kills >= wquantile_by(g, kills, 1, 50)"
    )

    # 7) 合成 6 点表的值表
    pts = _group_points()
    assert _group_wq_val(_wq("g", "kills", "reclaimed", 1), pts) == {"X": 5.0, "Y": 2.0}
    for q in (1, 25, 33):
        assert _group_wq_val(_wq("g", "kills", "reclaimed", q), pts) == {"X": 5.0, "Y": 2.0}
    for q in (34, 50):
        assert _group_wq_val(_wq("g", "kills", "reclaimed", q), pts) == {"X": 7.0, "Y": 2.0}
    assert list(_group_wq_val(_wq("g", "kills", "reclaimed", 50), pts)) == ["X", "Y"]
    for q in (90, 100):
        assert _group_wq_val(_wq("g", "kills", "reclaimed", q), pts) == {"X": 8.0, "Y": 9.0}

    # 等权与 quantile_by 数值一致
    eq50 = _group_wq_val(_wq("g", "kills", 1, 50), pts)
    assert eq50 == {"X": 7.0, "Y": 4.0}
    qb50 = _group_wq_val(MetricGroupQuantile("g", "kills", 50), pts)
    assert eq50 == qb50
    eq90 = _group_wq_val(_wq("g", "kills", 1, 90), pts)
    assert eq90 == {"X": 8.0, "Y": 9.0}
    assert eq90 == _group_wq_val(MetricGroupQuantile("g", "kills", 90), pts)

    # 其他列 / 表达式输入
    assert _group_wq_val(_wq("g", "kills", "steps", 50), pts) == {"X": 8.0, "Y": 4.0}
    assert _group_wq_val(_wq("g", "kills", MetricBinary("+", "steps", 1), 50), pts) == {
        "X": 8.0,
        "Y": 4.0,
    }
    assert _group_wq_val(_wq("h", "kills", "reclaimed", 50), pts) == {1: 5.0, 2: 8.0}
    assert _group_wq_val(_wq("h", "kills", "reclaimed", 90), pts) == {1: 9.0, 2: 8.0}
    assert _group_wq_val(_wq("h", "kills", "reclaimed", 1), pts) == {1: 2.0, 2: 8.0}
    assert _group_wq_val(
        _wq("g", MetricBinary("-", "kills", "reclaimed"), "steps", 50), pts
    ) == {"X": 4.0, "Y": 4.0}
    assert _group_wq_val(_wq("g", "steps", "reclaimed", 90), pts) == {"X": 5.0, "Y": 3.0}
    assert _group_wq_val(_wq("g", "reclaimed", "steps", 50), pts) == {"X": 4.0, "Y": 3.0}

    # 自定义 axis_getter 按 summary["steps"] 分组
    custom = _group_wq_val(
        _wq("steps", "kills", 1, 50), pts, axis_getter=lambda p, a: p.summary[a]
    )
    assert list(custom) == [2, 5, 4, 1, 3]
    assert custom == {2: 5.0, 5: 8.0, 4: 4.0, 1: 7.0, 3: 2.0}
    custom90 = _group_wq_val(
        _wq("steps", "kills", 1, 90), pts, axis_getter=lambda p, a: p.summary[a]
    )
    assert list(custom90) == [2, 5, 4, 1, 3]
    assert custom90 == {2: 9.0, 5: 8.0, 4: 4.0, 1: 7.0, 3: 2.0}

    # 8) 报错点表 A / B / C
    edge = _group_edge_points()
    assert _group_wq_val(_wq("g", "kills", 1, 50), edge[:2]) == {"A": 2.0}
    assert _group_wq_val(_wq("g", "kills", 1, 50), edge[4:6]) == {"C": 7.0}
    assert _group_wq_val(_wq("g", "kills", 1, 90), edge[:2]) == {"A": 4.0}
    assert _val_err(lambda: _group_wq_val(_wq("g", "kills", 1, 50), edge)) == (
        "分组聚合 'wquantile_by' 的指标 'kills' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）"
    )
    assert _val_err(lambda: _group_wq_val(_wq("g", "nil", 1, 50), edge)) == (
        "分组聚合 'wquantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）"
    )
    assert _val_err(lambda: _group_wq_val(_wq("g", "flag", 1, 50), edge)) == (
        "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert _val_err(lambda: _group_wq_val(_wq("g", "text", 1, 50), edge)) == (
        "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert _val_err(lambda: _group_wq_val(_wq("g", "nan", 1, 50), edge)) == (
        "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert _group_wq_val(
        _wq("g", MetricBinary("+", "kills", "zero"), 1, 50), [edge[0], edge[4]]
    ) == {"A": 2.0, "C": 7.0}
    assert _val_err(
        lambda: _group_wq_val(_wq("g", MetricBinary("+", "kills", "zero"), 1, 50), edge)
    ) == "指标 'kills' 在该点为 None，不能用于算术表达式"

    # 权重报错
    def wpts(n, g, s):
        return SimpleNamespace(name=n, params={"g": g}, summary=s)

    zero = [wpts("z1", "A", {"kills": 1, "w": 0}), wpts("z2", "A", {"kills": 2, "w": 0})]
    assert _val_err(lambda: _group_wq_val(_wq("g", "kills", "w", 50), zero)) == (
        "分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位"
    )
    neg = [wpts("n1", "A", {"kills": 1, "w": -1})]
    assert _val_err(lambda: _group_wq_val(_wq("g", "kills", "w", 50), neg)) == (
        "分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0"
    )
    assert _val_err(
        lambda: _group_wq_val(_wq("g", "kills", MetricBinary("-", "w", 1), 50), neg)
    ) == "分组加权分位 'wquantile_by' 的权重不能为负，得到 -2.0"
    wnone = [wpts("m1", "A", {"kills": 1, "w": None})]
    assert _val_err(lambda: _group_wq_val(_wq("g", "kills", "w", 50), wnone)) == (
        "指标 'w' 在该点为 None，不能用于算术表达式"
    )
    # 指标名 None 整点跳过且不求权重：w 同时为 None 也不报错
    skipped = [wpts("s1", "A", {"kills": None, "w": None}), wpts("s2", "A", {"kills": 5, "w": 1})]
    assert _group_wq_val(_wq("g", "kills", "w", 50), skipped) == {"A": 5.0}
    # 权重 bool / 非数值 / NaN
    assert _val_err(
        lambda: _group_wq_val(_wq("g", "kills", "flag", 50), [edge[0]])
    ) == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    assert _val_err(
        lambda: _group_wq_val(_wq("g", "kills", "text", 50), [edge[0]])
    ) == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    assert _val_err(
        lambda: _group_wq_val(_wq("g", "kills", "nan", 50), [edge[0]])
    ) == "指标 'nan' 在该点为 NaN，不能用于算术表达式"

    # 分组轴报错 / 不可哈希 / 无 params / 空候选集
    assert _val_err(lambda: _group_wq_val(_wq("nope", "kills", 1, 50), pts)) == (
        "未知分组轴 'nope'（该点有轴: 'n', 'g', 'h'）"
    )
    no_params = [SimpleNamespace(name="x", summary={"kills": 1})]
    assert _val_err(lambda: _group_wq_val(_wq("g", "kills", 1, 50), no_params)) == (
        "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )
    bad_key = [wpts("b1", ["x"], {"kills": 1, "w": 1})]
    assert _val_err(
        lambda: _group_wq_val(_wq("g", "kills", 1, 50), bad_key, axis_getter=lambda p, a: p.params[a])
    ) == "分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组"
    assert _group_wq_val(_wq("g", "kills", "steps", 50), []) == {}

    # 9) _arith_value 三报错 + 外来点 + 正常取值
    p0 = pts[0]
    assert _val_err(lambda: _arith_value(node, p0, _synth_getter)) == (
        "分组聚合 wquantile_by(g, kills, steps, 50) 需要在候选点集上求值"
        "（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    table = {node: {"X": 7.0, "Y": 4.0}}
    assert _val_err(lambda: _arith_value(node, p0, _synth_getter, table)) == (
        "分组聚合 wquantile_by(g, kills, steps, 50) 需要在带分组轴的上下文里求值"
        "（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert _val_err(
        lambda: _arith_value(node, p0, _synth_getter, table, axis_getter=lambda p, a: "Z")
    ) == "分组聚合 wquantile_by(g, kills, steps, 50) 的轴 'g' 取值 'Z' 不在候选点集里"
    assert _arith_value(node, p0, _synth_getter, table, axis_getter=point_axis) == 7.0

    # 10) compute_aggregates 去重 / 无聚合不遍历
    dedup = compute_aggregates(
        MetricAll((MetricCompare(node, ">=", 0), MetricCompare(node, "<=", 100))),
        pts,
        metric_getter=_synth_getter,
    )
    assert list(dedup) == [node]
    calls = []
    assert compute_aggregates(
        MetricCompare("kills", ">=", 0),
        pts,
        metric_getter=lambda p, m: calls.append(m) or p.summary[m],
    ) == {}
    assert calls == []

    # 11) 纯层过滤
    assert _pure_ids(pts, MetricCompare("kills", ">", _wq("g", "kills", "reclaimed", 50))) == [
        "b",
        "c",
        "d",
    ]
    assert _pure_ids(pts, MetricCompare("kills", ">=", _wq("g", "kills", "reclaimed", 50))) == [
        "b",
        "c",
        "d",
        "e",
        "f",
    ]
    assert _pure_ids(pts, MetricCompare("kills", ">=", _wq("g", "kills", "reclaimed", 90))) == [
        "b",
        "c",
    ]
    assert _pure_ids(pts, MetricCompare("reclaimed", ">=", _wq("g", "reclaimed", "steps", 50))) == [
        "b",
        "c",
        "f",
    ]
    assert _pure_ids(pts, MetricCompare("steps", ">=", _wq("g", "steps", "reclaimed", 90))) == [
        "b",
        "d",
        "f",
    ]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricBinary("-", "kills", "reclaimed"),
            ">=",
            _wq("g", MetricBinary("-", "kills", "reclaimed"), "steps", 50),
        ),
    ) == ["b", "c", "d", "e"]
    assert _pure_ids(pts, MetricCompare(_wq("g", "kills", "reclaimed", 50), ">=", 0)) == [
        "a",
        "b",
        "c",
        "d",
        "e",
        "f",
    ]


def test_group_weighted_quantile_on_walkthrough_d_lmkd():
    """走查 IP：走查 D 2×2 `lmkd_whatif`（4 点）上按轴分组加权分位 `wquantile_by`。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    getter = lambda p, m: p.summary[m]

    # 1) 组值表
    node90 = _wq(SOME, "kills", "reclaimed_file_kb", 90)
    assert compute_aggregates(MetricCompare(node90, ">=", 0), pts, metric_getter=getter)[node90] == {
        40.0: 1.0,
        6.0: 0.0,
    }
    node50 = _wq(SOME, "kills", "reclaimed_file_kb", 50)
    assert compute_aggregates(MetricCompare(node50, ">=", 0), pts, metric_getter=getter)[node50] == {
        40.0: 0.0,
        6.0: 0.0,
    }
    node_thrash = _wq(THRASH, "backpressure_steps", MetricBinary("-", "reclaimed_file_kb", 550), 50)
    assert compute_aggregates(
        MetricCompare(node_thrash, ">=", 0), pts, metric_getter=getter
    )[node_thrash] == {50.0: 2.0, 300.0: 2.0}

    # 2) kills >= q90 → P0 / P2 / P3
    ge = res.filter_grid(MetricCompare("kills", ">=", node90))
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert ge.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert ge.values("kills") == [1, 0, 0]

    # 3) kills > q50 → 仅 P0；kills >= q50 → 全 4 点
    gt = res.filter_grid(MetricCompare("kills", ">", node50))
    assert _ids(gt.points) == (id(pts[0]),)
    assert gt.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert gt.values("kills") == [1]
    assert _ids(res.filter_grid(MetricCompare("kills", ">=", node50)).points) == all_ids

    # 4) backpressure_steps >= THRASH q50 → P2 / P3
    ge_s = res.filter_grid(MetricCompare("backpressure_steps", ">=", node_thrash))
    assert _ids(ge_s.points) == (id(pts[2]), id(pts[3]))
    assert ge_s.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge_s.values("backpressure_steps") == [2, 2]

    # 5) 权重报错：backpressure_steps 在 40 组全 0 报权重和为 0；backpressure_steps - 1 组 40 首点 -1 报负权重
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("kills", ">=", _wq(SOME, "kills", "backpressure_steps", 50))
        )
    ) == "分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位"
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare(
                "kills",
                ">=",
                _wq(SOME, "kills", MetricBinary("-", "backpressure_steps", 1), 50),
            )
        )
    ) == "分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0"

    # 6) first_kill_step 指标名输入跳过 None：6 组两点全 None → 空数值集报错
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("kills", ">=", _wq(SOME, "first_kill_step", 1, 50))
        )
    ) == (
        "分组聚合 'wquantile_by' 的指标 'first_kill_step' 在轴 'backpressure.some_threshold' = 6.0 这一组里"
        "没有任何数值（共 2 个点）"
    )

    # 7) 描述 / all / any / not / 四种写法等价 / 空结果 / 未知轴 / 未知指标 / [] / 原网格不变
    cond = MetricCompare("kills", ">=", node90)
    assert describe_filter(cond) == (
        "kills >= wquantile_by(backpressure.some_threshold, kills, reclaimed_file_kb, 90)"
    )
    assert _ids(res.filter_grid(MetricAll((cond, MetricCompare("kills", ">=", 1)))).points) == (
        id(pts[0]),
    )
    assert _ids(res.filter_grid(MetricAny((cond, MetricCompare("kills", ">=", 1)))).points) == (
        id(pts[0]),
        id(pts[2]),
        id(pts[3]),
    )
    assert _ids(res.filter_grid(MetricNot(cond)).points) == (id(pts[1]),)
    assert normalize_filter({"all": [cond]}) == MetricAll((cond,))
    for written in (cond, {"all": [cond]}, [cond], MetricNot(MetricNot(cond))):
        got = res.filter_grid(written)
        assert _ids(got.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _val_err(lambda: res.filter_grid(MetricCompare("kills", ">", node90))) == (
        "按指标条件 kills > wquantile_by(backpressure.some_threshold, kills, reclaimed_file_kb, 90) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )
    assert _val_err(
        lambda: res.filter_grid(MetricCompare("kills", ">=", _wq("no.such.axis", "kills", 1, 50)))
    ) == "未知分组轴 'no.such.axis'（该点有轴: 'backpressure.some_threshold', 'lmkd.thrashing_limit'）"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare("kills", ">=", _wq(SOME, "nope", 1, 50)))
    ) == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]


def test_group_weighted_quantile_on_walkthrough_o_and_p_memcg():
    """走查 IQ：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上按轴分组加权分位。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)

    # 1) 加权 q50 = {0: 2700, 1000: 3350, 1600: 3200} → free_kb >= 它 → O0 / O1 / O3 / O5；> 它空结果
    qw50 = _wq(BG_HIGH, "free_kb", MetricBinary("-", "free_kb", 2600), 50)
    tw50 = compute_aggregates(
        MetricCompare(qw50, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[qw50]
    assert list(tw50) == [0, 1_000, 1_600]
    assert tw50 == {0: 2_700.0, 1_000: 3_350.0, 1_600: 3_200.0}
    ge_w = og.filter_grid(MetricCompare("free_kb", ">=", qw50))
    assert isinstance(ge_w, MemcgWhatIfResult) and ge_w is not og
    assert _ids(ge_w.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    assert ge_w.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert ge_w.values("free_kb") == [2_700, 2_700, 3_350, 3_200]
    assert _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">", qw50))) == (
        "按指标条件 free_kb > wquantile_by(group.bg.high_kb, free_kb, (free_kb - 2600), 50) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )

    # 2) 等权 q50 = {0: 2700, 1000: 2900, 1600: 2900} → free_kb > 它 → O3 / O5
    eq_h = _wq(BG_HIGH, "free_kb", 1, 50)
    assert compute_aggregates(
        MetricCompare(eq_h, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[eq_h] == {0: 2_700.0, 1_000: 2_900.0, 1_600: 2_900.0}
    gt_h = og.filter_grid(MetricCompare("free_kb", ">", eq_h))
    assert _ids(gt_h.points) == (id(opt[3]), id(opt[5]))
    assert gt_h.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert gt_h.values("free_kb") == [3_350, 3_200]

    # 3) 等权 ZRAM q50 = {0: 2900, 1000: 3200} → free_kb >= 它 → O2 ~ O5
    eq_z = _wq(ZRAM, "free_kb", 1, 50)
    tz = compute_aggregates(
        MetricCompare(eq_z, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[eq_z]
    assert list(tz) == [0, 1_000]
    assert tz == {0: 2_900.0, 1_000: 3_200.0}
    ge_z = og.filter_grid(MetricCompare("free_kb", ">=", eq_z))
    assert _ids(ge_z.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    assert ge_z.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert ge_z.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 4) 未知指标 / 原网格不变
    assert _val_err(
        lambda: og.filter_grid(MetricCompare("free_kb", ">=", _wq(BG_HIGH, "bogus", 1, 50)))
    ) == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    assert len(og) == 6
    assert _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = tuple(id(p) for p in ppt)

    # 1) 等权 APP_MAX q90 = {0: 3375, 1300: 3475, 1600: 3375} → free_kb >= 它 → P1 / P3 / P5
    eq_a = _wq(APP_MAX, "free_kb", 1, 90)
    ta = compute_aggregates(
        MetricCompare(eq_a, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[eq_a]
    assert list(ta) == [0, 1_300, 1_600]
    assert ta == {0: 3_375.0, 1_300: 3_475.0, 1_600: 3_375.0}
    ge_a = pg.filter_grid(MetricCompare("free_kb", ">=", eq_a))
    assert _ids(ge_a.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert ge_a.values("free_kb") == [3_375, 3_475, 3_375]

    # 2) 等权 CR q50 = {2.0: 3250, 4.0: 3375} → free_kb > 它 → P2 / P3
    eq_c = _wq(CR, "free_kb", 1, 50)
    tc = compute_aggregates(
        MetricCompare(eq_c, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[eq_c]
    assert list(tc) == [2.0, 4.0]
    assert tc == {2.0: 3_250.0, 4.0: 3_375.0}
    gt_c = pg.filter_grid(MetricCompare("free_kb", ">", eq_c))
    assert _ids(gt_c.points) == (id(ppt[2]), id(ppt[3]))
    assert gt_c.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert gt_c.values("free_kb") == [3_450, 3_475]

    # 3) 加权 APP_MAX q50（权重 free_kb - 3200）同 q90 表 → free_kb >= 它 → P1 / P3 / P5
    w_a = _wq(APP_MAX, "free_kb", MetricBinary("-", "free_kb", 3200), 50)
    tw_a = compute_aggregates(
        MetricCompare(w_a, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[w_a]
    assert tw_a == {0: 3_375.0, 1_300: 3_475.0, 1_600: 3_375.0}
    assert _ids(pg.filter_grid(MetricCompare("free_kb", ">=", w_a)).points) == (
        id(ppt[1]),
        id(ppt[3]),
        id(ppt[5]),
    )

    # 4) first_oom_kill_step：app_max=0 组两点全 None → 空数值集报错
    assert _val_err(
        lambda: pg.filter_grid(
            MetricCompare("free_kb", ">=", _wq(APP_MAX, "first_oom_kill_step", 1, 50))
        )
    ) == (
        "分组聚合 'wquantile_by' 的指标 'first_oom_kill_step' 在轴 'group.app.max_kb' = 0 这一组里"
        "没有任何数值（共 2 个点）"
    )

    # 5) 空结果 / 原网格不变
    assert _val_err(lambda: pg.filter_grid(MetricCompare("free_kb", ">", eq_a))) == (
        "按指标条件 free_kb > wquantile_by(group.app.max_kb, free_kb, 1, 90) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_group_weighted_quantile_on_cost_benefit_reports():
    """走查 IR：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上按轴分组加权分位。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    cb_pairs = list(zip(cb.rows, cb.grid.points))
    cb_getter = lambda pair, name: getattr(pair[0], name)
    cb_axis = lambda pair, axis: point_axis(pair[1], axis)

    # 1) 等权 q90 = {6.0: 26.0, 20.0: 33.0} → peak_some >= 它 → r1 / r3
    eq90 = _wq(SOME, "peak_some", 1, 90)
    t_eq = compute_aggregates(
        MetricCompare(eq90, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[eq90]
    assert list(t_eq) == [6.0, 20.0]
    assert t_eq == {6.0: 26.0, 20.0: 33.0}
    ge = cb.filter_grid(MetricCompare("peak_some", ">=", eq90))
    assert isinstance(ge, CostBenefitReport) and ge is not cb
    assert _ids(ge.rows) == (id(r1), id(r3))
    assert _ids(ge.grid.points) == (id(g1), id(g3))
    assert ge.some_thresholds == (6.0, 20.0)
    assert ge.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in ge.rows] == [26.0, 33.0]

    # 2) 加权 1.0 - swap/2.56，q90 = {6.0: 23.0, 20.0: 30.0} → >= 全 4 行，> 行 1 / 3
    w_node = _wq(
        SOME,
        "peak_some",
        MetricBinary("-", 1.0, MetricBinary("/", "swap_cost_some_per_mb", 2.56)),
        90,
    )
    t_w = compute_aggregates(
        MetricCompare(w_node, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[w_node]
    assert t_w == {6.0: 23.0, 20.0: 30.0}
    assert _ids(cb.filter_grid(MetricCompare("peak_some", ">=", w_node)).rows) == all_cb
    gt_w = cb.filter_grid(MetricCompare("peak_some", ">", w_node))
    assert _ids(gt_w.rows) == (id(r1), id(r3))
    assert _ids(gt_w.grid.points) == (id(g1), id(g3))
    assert gt_w.some_thresholds == (6.0, 20.0)
    assert gt_w.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in gt_w.rows] == [26.0, 33.0]
    assert describe_filter(MetricCompare("peak_some", ">", w_node)) == (
        "peak_some > wquantile_by(backpressure.some_threshold, peak_some, "
        "(1.0 - (swap_cost_some_per_mb / 2.56)), 90)"
    )

    # 3) 错误 / 空结果 / 原报告不变
    assert _val_err(
        lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _wq(SOME, "bogus", 1, 50)))
    ) == "未知的 CostBenefitRow 指标 'bogus'"
    assert _val_err(
        lambda: cb.filter_grid(
            MetricCompare("peak_some", ">=", _wq("no_such_axis", "peak_some", 1, 50))
        )
    ) == (
        "未知分组轴 'no_such_axis'（该点有轴: 'backpressure.some_threshold', "
        "'swap_cost.swap_cost_some_per_mb'）"
    )
    assert _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">", eq90))) == (
        "按指标条件 peak_some > wquantile_by(backpressure.some_threshold, peak_some, 1, 90) "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)

    # ---- 走查 Q ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points
    all_q = tuple(id(r) for r in R)
    q_pairs = list(zip(mq.rows, mq.grid.points))
    q_getter = lambda pair, name: getattr(pair[0], name)
    q_axis = lambda pair, axis: point_axis(pair[1], axis)

    # 1) 加权 q60 = {0: 0.0, 1000: 3.0} → compress_ms > 它仅行 7；>= 它行 0 / 1 / 4 / 5 / 7 / 8 / 9 / 11
    qc60 = _wq(ZRAM, "compress_ms", "total_reclaimed_kb", 60)
    tc60 = compute_aggregates(
        MetricCompare(qc60, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qc60]
    assert list(tc60) == [0, 1_000]
    assert tc60 == {0: 0.0, 1_000: 3.0}
    gt_c60 = mq.filter_grid(MetricCompare("compress_ms", ">", qc60))
    assert isinstance(gt_c60, MemcgCostBenefitReport) and gt_c60 is not mq
    assert _ids(gt_c60.rows) == (id(R[7]),)
    assert _ids(gt_c60.grid.points) == (id(GP[7]),)
    assert gt_c60.high_kb == (1_000,)
    assert gt_c60.zram_limit_kb == (1_000,)
    assert gt_c60.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in gt_c60.rows] == [4.5]
    assert describe_filter(MetricCompare("compress_ms", ">", qc60)) == (
        "compress_ms > wquantile_by(memcg.zram_limit_kb, compress_ms, total_reclaimed_kb, 60)"
    )
    ge_c60 = mq.filter_grid(MetricCompare("compress_ms", ">=", qc60))
    assert _ids(ge_c60.rows) == tuple(id(R[i]) for i in (0, 1, 4, 5, 7, 8, 9, 11))
    assert ge_c60.high_kb == (0, 1_000, 1_600)
    assert ge_c60.zram_limit_kb == (0, 1_000)
    assert ge_c60.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in ge_c60.rows] == [0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 3.0]

    # 2) 加权 q75 = {0: 0.0, 1000: 4.5}（zram=1000 组累计 2 700 < target 2 850 需取到 4.5）→ >= 它为 zram=0 组 6 个零值行 + 行 7；> 它空结果
    qc75 = _wq(ZRAM, "compress_ms", "total_reclaimed_kb", 75)
    tc75 = compute_aggregates(
        MetricCompare(qc75, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qc75]
    assert tc75 == {0: 0.0, 1_000: 4.5}
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">=", qc75)).rows) == tuple(
        id(R[i]) for i in (0, 1, 4, 5, 7, 8, 9)
    )
    assert _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", qc75))) == (
        "按指标条件 compress_ms > wquantile_by(memcg.zram_limit_kb, compress_ms, total_reclaimed_kb, 75) "
        "过滤后没有任何行（当前报告共 12 行）"
    )

    # 3) 等权 total_reclaimed_kb > BG_HIGH q50 = {0: 0, 1000: 200, 1600: 200} → 行 6 / 7 / 10 / 11
    eq_t = _wq(BG_HIGH, "total_reclaimed_kb", 1, 50)
    t_eq_t = compute_aggregates(
        MetricCompare(eq_t, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[eq_t]
    assert t_eq_t == {0: 0.0, 1_000: 200.0, 1_600: 200.0}
    gt_t = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">", eq_t))
    assert _ids(gt_t.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert gt_t.high_kb == (1_000, 1_600)
    assert gt_t.zram_limit_kb == (1_000,)
    assert gt_t.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in gt_t.rows] == [1_100, 1_100, 800, 800]

    # 4) 等权 compress_ms q75 = {0: 0.0, 1000: 3.0} → > 仅行 7；>= 同 8 行
    eq_c75 = _wq(ZRAM, "compress_ms", 1, 75)
    teq_c75 = compute_aggregates(
        MetricCompare(eq_c75, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[eq_c75]
    assert teq_c75 == {0: 0.0, 1_000: 3.0}
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">", eq_c75)).rows) == (id(R[7]),)
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">=", eq_c75)).rows) == tuple(
        id(R[i]) for i in (0, 1, 4, 5, 7, 8, 9, 11)
    )

    # 5) 未知指标 / 原报告不变
    assert _val_err(
        lambda: mq.filter_grid(
            MetricCompare("total_reclaimed_kb", ">=", _wq(BG_HIGH, "bogus", 1, 50))
        )
    ) == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_group_weighted_quantile_on_global_whatif_and_report():
    """走查 IS：整机联动 CP 2×2 网格与 DI 3 行报告上按轴分组加权分位（含 criteria 子集、链式子报告）。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) 加权 q50 = {800: 2.0, 850: 3.0} → blocked >= 它 → 点 1 / 2 / 3；> 它空结果
    node = _wq(MIN_ADJ, "lmkd_blocked_steps", MetricBinary("+", "lmkd_blocked_steps", 1), 50)
    table = compute_aggregates(
        MetricCompare(node, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[node]
    assert list(table) == [800, 850]
    assert table == {800: 2.0, 850: 3.0}
    ge = res.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", node))
    assert isinstance(ge, MemcgGlobalWhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge.axis_names == res.axis_names
    assert ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert ge.values("lmkd_blocked_steps") == [2, 3, 3]
    assert describe_filter(MetricCompare("lmkd_blocked_steps", ">=", node)) == (
        "lmkd_blocked_steps >= wquantile_by(link.lmkd.min_adj, lmkd_blocked_steps, "
        "(lmkd_blocked_steps + 1), 50)"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare("lmkd_blocked_steps", ">", node))) == (
        "按指标条件 lmkd_blocked_steps > wquantile_by(link.lmkd.min_adj, lmkd_blocked_steps, "
        "(lmkd_blocked_steps + 1), 50) 过滤后没有任何点（当前子网格共 4 个点）"
    )

    # 2) criteria 子集 {TIMEOUT: 1000}：子集 blocked [2, 3] 等权 q50 = 2.0 → > 它仅点 3
    sub = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", _wq(TIMEOUT, "lmkd_blocked_steps", 1, 50)),
        criteria={TIMEOUT: 1000},
    )
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(850, 1000)]
    assert sub.values("lmkd_blocked_steps") == [3]

    # 3) all / not / 未知指标 / 未知轴 / [] / 原网格不变
    cond = MetricCompare("lmkd_blocked_steps", ">=", node)
    assert _ids(
        res.filter_grid(MetricAll((cond, MetricCompare("lmkd_kills", ">=", 2)))).points
    ) == (id(pts[1]),)
    assert _ids(res.filter_grid(MetricNot(cond)).points) == (id(pts[0]),)
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("lmkd_kills", ">=", _wq(MIN_ADJ, "no_such_metric", 1, 50))
        )
    ) == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare("lmkd_kills", ">=", _wq("nope", "lmkd_kills", 1, 50)))
    ) == "未知分组轴 'nope'（该点有轴: 'link.lmkd.min_adj', 'link.lmkd.kill_timeout_ms'）"
    assert _val_err(lambda: res.filter_grid([])) == (
        "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    R = rep.rows
    GP = rep.grid.points
    all_rows = (id(R[0]), id(R[1]), id(R[2]))
    pairs = list(zip(rep.rows, rep.grid.points))
    getter = lambda pair, name: getattr(pair[0], name)
    axis = lambda pair, a: point_axis(pair[1], a)

    # 1) 加权 q50（权重 4 - blocked）= {500: 0.0} → blocked >= 它全 3 行
    w50 = _wq(LOW, "lmkd_blocked_steps", MetricBinary("-", 4, "lmkd_blocked_steps"), 50)
    tw50 = compute_aggregates(
        MetricCompare(w50, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[w50]
    assert tw50 == {500: 0.0}
    ge_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", w50))
    assert isinstance(ge_rep, MemcgGlobalCostBenefitReport) and ge_rep is not rep
    assert _ids(ge_rep.rows) == all_rows
    assert _ids(ge_rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert describe_filter(MetricCompare("lmkd_blocked_steps", ">=", w50)) == (
        "lmkd_blocked_steps >= wquantile_by(link.low_kb, lmkd_blocked_steps, "
        "(4 - lmkd_blocked_steps), 50)"
    )

    # 2) 加权 q60（target 4.2）= {500: 2.0} → >= 它行 1 / 2；> 它仅行 2
    w60 = _wq(LOW, "lmkd_blocked_steps", MetricBinary("-", 4, "lmkd_blocked_steps"), 60)
    tw60 = compute_aggregates(
        MetricCompare(w60, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[w60]
    assert tw60 == {500: 2.0}
    ge60 = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", w60))
    assert len(ge60) == 2
    assert _ids(ge60.rows) == (id(R[1]), id(R[2]))
    assert _ids(ge60.grid.points) == (id(GP[1]), id(GP[2]))
    assert ge60.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert ge60.low_kb == (500,)
    assert ge60.protect_low == (True,)
    assert ge60.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in ge60.rows] == [2, 3]
    gt60 = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">", w60))
    assert _ids(gt60.rows) == (id(R[2]),)
    assert gt60.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in gt60.rows] == [3]

    # 3) 链式：子报告 rows [R1, R2]（kills [2, 1]、blocked [2, 3]）
    sub_chained = ge60.filter_grid(
        MetricCompare(
            "lmkd_kills",
            ">",
            _wq(LOW, "lmkd_kills", MetricBinary("-", 4, "lmkd_kills"), 50),
        )
    )
    assert sub_chained is not ge60
    assert len(sub_chained) == 1
    assert _ids(sub_chained.rows) == (id(R[1]),)
    assert _ids(sub_chained.grid.points) == (id(GP[1]),)
    assert sub_chained.lmkd_kill_timeout_ms == (1_000,)
    assert [r.lmkd_kills for r in sub_chained.rows] == [2]
    # 单行子报告（kills [2]）重算：权重 4 - 2 = 2，q50 阈值 2.0 → >= 仍留行 1
    chained_one = sub_chained.filter_grid(
        MetricCompare(
            "lmkd_kills",
            ">=",
            _wq(LOW, "lmkd_kills", MetricBinary("-", 4, "lmkd_kills"), 50),
        )
    )
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[1]),)
    assert chained_one.lmkd_kill_timeout_ms == (1_000,)

    # 4) 链式 / 原报告空结果、未知指标、[]、原报告不变
    assert _val_err(
        lambda: rep.filter_grid(
            MetricCompare(
                "lmkd_blocked_steps", ">", _wq(LOW, "lmkd_blocked_steps", 1, 100)
            )
        )
    ) == (
        "按指标条件 lmkd_blocked_steps > wquantile_by(link.low_kb, lmkd_blocked_steps, 1, 100) "
        "过滤后没有任何行（当前子报告共 3 行）"
    )
    assert _val_err(
        lambda: ge60.filter_grid(
            MetricCompare(
                "lmkd_blocked_steps", ">", _wq(LOW, "lmkd_blocked_steps", 1, 100)
            )
        )
    ) == (
        "按指标条件 lmkd_blocked_steps > wquantile_by(link.low_kb, lmkd_blocked_steps, 1, 100) "
        "过滤后没有任何行（当前子报告共 2 行）"
    )
    assert _val_err(
        lambda: rep.filter_grid(
            MetricCompare("lmkd_blocked_steps", ">=", _wq(LOW, "bogus", 1, 50))
        )
    ) == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    assert _val_err(lambda: rep.filter_grid([])) == (
        "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(rep) == 3
    assert _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
