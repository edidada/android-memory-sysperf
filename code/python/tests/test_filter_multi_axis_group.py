"""过滤表达式多轴分组（`g × h × ...`）：四类分组节点的 `axis` 放宽为「非空轴名字符串 或 轴元组」（7.60；knowledge/04 第 4.45 节）。

7.59 报告 §6 遗留第 2 条挂着「分组仍只支持单轴：缺多轴分组（`g × h`）」。7.60 不改节点类、只放宽轴参数：

- `MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted` 的 `axis` 可以是
  单轴 `'g'`（旧口径逐字不变，组键为该轴取值标量）或轴元组 `('g', 'h')`（多轴分组 `g × h × ...`：至少 2 个非空且不重复的
  轴名字符串、顺序有意义），组键为按轴顺序对 `axis_getter(point, 轴名)` 取值组成的元组 `(v1, v2, ...)`；
- 轴校验 `_check_group_axis(axis)`：非 `tuple` 的非空 `str` 放行，非 `str` 且非 `tuple`（含 `['g', 'h']`）报旧文案
  `分组轴名必须是非空字符串，得到 ...`；元组不足 2 个轴名报 `多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)`；轴名非法报
  `分组轴元组里的每个轴名必须是非空字符串，得到 ''`；重复轴名报 `分组轴元组里不能有重复的轴名，得到 ('g', 'g')`；
- `_point_group_key(point, axis, axis_getter)` 计算分组键并逐轴校验可哈希（不可哈希报
  `分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组`），`_partition_by_axis` 与 `_arith_value` 共用；
- 描述 `_describe_group_axis(axis)`：轴元组写成 `(g, h)`（`avg_by((g, h), kills)`、`wquantile_by((g, h), kills, steps, 50)`）；
- 六个结果类模块无需改动（`axis` 是节点字段，`fold_constants` 重建节点原样带过去）；三个报告类 `filter_grid` 经
  `point_axis` 逐轴读 `point.params`，自动支持多轴。

走查 IY ~ JC（对应 knowledge/04 4.45.1）。
"""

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
    _arith_value,
    _describe_arith,
    check_filter_expr,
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
CM_AXIS = "memcg.compress_ms_per_mb"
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
# 真实网格 / 报告夹具（与 test_filter_group_weighted_quantile 同口径）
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


def _three_axis_points():
    """合成 8 点三轴表（g × h × k）：(A,1,x) 与 (B,1,x) 各 2 点，其余 4 组各 1 点。"""
    rows = [
        ("p0", {"g": "A", "h": 1, "k": "x"}, {"v": 10}),
        ("p1", {"g": "A", "h": 1, "k": "y"}, {"v": 20}),
        ("p2", {"g": "A", "h": 2, "k": "x"}, {"v": 30}),
        ("p3", {"g": "B", "h": 1, "k": "x"}, {"v": 40}),
        ("p4", {"g": "B", "h": 1, "k": "y"}, {"v": 50}),
        ("p5", {"g": "A", "h": 1, "k": "x"}, {"v": 70}),
        ("p6", {"g": "B", "h": 2, "k": "y"}, {"v": 60}),
        ("p7", {"g": "B", "h": 1, "k": "x"}, {"v": 90}),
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


def _group_val(node, points, **kwargs):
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
# 7.60：多轴分组（`g × h × ...`）
# ---------------------------------------------------------------------------


def test_multi_axis_group_pure_layer():
    """走查 IY：纯层（导出 / 构造与轴校验 / 描述与折叠 / 6 点双轴表 / 8 点三轴与子轴表 / 报错 / _arith_value / 纯层过滤）。"""
    # 1) 六个结果类模块同导出四类分组节点、三报告类仍导出 point_axis
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricGroupAggregate is MetricGroupAggregate
        assert mod.MetricGroupQuantile is MetricGroupQuantile
        assert mod.MetricGroupWeightedQuantile is MetricGroupWeightedQuantile
        assert mod.MetricGroupWeighted is MetricGroupWeighted
        assert mod.fold_constants is mgf.fold_constants
    for mod in (cost_benefit_mod, memcg_cost_benefit_mod, memcg_global_cost_benefit_mod):
        assert mod.point_axis is point_axis

    # 2) 构造 / 字段 / == / hash / repr / 去重 / 顺序有意义
    n2 = MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    assert n2.name == "avg_by" and n2.axis == ("g", "h") and n2.metric == "kills"
    assert n2 == MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    assert hash(n2) == hash(MetricGroupAggregate("avg_by", ("g", "h"), "kills"))
    assert repr(n2) == "MetricGroupAggregate(name='avg_by', axis=('g', 'h'), metric='kills')"
    assert n2 != MetricGroupAggregate("avg_by", "g", "kills")
    assert n2 != MetricGroupAggregate("avg_by", ("h", "g"), "kills")
    assert n2 != MetricGroupAggregate("avg_by", ("g", "h"), "reclaimed")
    assert len(
        {
            n2,
            MetricGroupAggregate("avg_by", ("g", "h"), "kills"),
            MetricGroupAggregate("avg_by", ("h", "g"), "kills"),
        }
    ) == 2
    n3 = MetricGroupAggregate("sum_by", ("g", "h", "k"), "kills")
    assert n3.axis == ("g", "h", "k")
    q2 = MetricGroupQuantile(("g", "h"), "kills", 90)
    assert repr(q2) == "MetricGroupQuantile(axis=('g', 'h'), metric='kills', q=90)"
    wq2 = MetricGroupWeightedQuantile(("g", "h"), "kills", "steps", 50)
    assert repr(wq2) == "MetricGroupWeightedQuantile(axis=('g', 'h'), metric='kills', weight='steps', q=50)"
    wa2 = MetricGroupWeighted("wavg_by", ("g", "h"), "kills", "steps")
    assert repr(wa2) == "MetricGroupWeighted(name='wavg_by', axis=('g', 'h'), metric='kills', weight='steps')"

    # 3) 轴校验 _check_group_axis（四类节点同一套文案；单轴 / 非元组文案逐字不变）
    for make in (
        lambda ax: MetricGroupAggregate("avg_by", ax, "kills"),
        lambda ax: MetricGroupQuantile(ax, "kills", 90),
        lambda ax: MetricGroupWeightedQuantile(ax, "kills", "steps", 50),
        lambda ax: MetricGroupWeighted("wavg_by", ax, "kills", "steps"),
    ):
        assert _val_err(lambda m=make: m(("g",))) == "多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)"
        assert _val_err(lambda m=make: m(())) == "多轴分组的轴元组至少需要 2 个轴名，得到 ()"
        assert _val_err(lambda m=make: m(("g", ""))) == "分组轴元组里的每个轴名必须是非空字符串，得到 ''"
        assert _val_err(lambda m=make: m(("g", None))) == "分组轴元组里的每个轴名必须是非空字符串，得到 None"
        assert _val_err(lambda m=make: m((5, "h"))) == "分组轴元组里的每个轴名必须是非空字符串，得到 5"
        assert _val_err(lambda m=make: m(("g", "g"))) == "分组轴元组里不能有重复的轴名，得到 ('g', 'g')"
        assert _val_err(lambda m=make: m(["g", "h"])) == "分组轴名必须是非空字符串，得到 ['g', 'h']"
        assert _val_err(lambda m=make: m("")) == "分组轴名必须是非空字符串，得到 ''"
        assert make("g").axis == "g"
        assert make(("g", "h")).axis == ("g", "h")
        assert make(("g", "h", "k")).axis == ("g", "h", "k")

    # 4) 校验顺序：轴元组仍按原顺序先校验；其余报错不变
    assert _val_err(lambda: MetricGroupAggregate("bogus", ("g",), "kills")) == (
        "未知分组聚合函数 'bogus'（可选: 'min_by', 'max_by', 'sum_by', 'avg_by', 'count_by', "
        "'median_by', 'p90_by', 'std_by', 'p50_by', 'p95_by', 'std_s_by'）"
    )
    assert _val_err(lambda: MetricGroupAggregate("count_by", ("g",), MetricBinary("+", "kills", 1))) == (
        "多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)"
    )
    assert _val_err(lambda: MetricGroupAggregate("count_by", "g", MetricBinary("+", "kills", 1))) == (
        "分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 (kills + 1)"
    )
    assert _val_err(lambda: MetricGroupQuantile(("g",), "", 0)) == "多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)"
    assert _val_err(lambda: MetricGroupQuantile(("g", "h"), "", 0)) == "聚合函数的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricGroupWeightedQuantile(("g", "h"), "kills", None, 0)) == (
        "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert _val_err(lambda: MetricGroupWeightedQuantile(("g", "h"), "kills", "steps", 0)) == (
        "分位 q 必须是 1 ~ 100 的整数，得到 0"
    )
    assert _val_err(
        lambda: MetricGroupWeighted("wavg_by", ("g", "h"), "kills", MetricAggregate("sum", "steps"))
    ) == "分组加权聚合的权重不能再嵌套聚合函数，得到 sum(steps)"
    # 嵌套：多轴节点同样不许嵌进别的聚合、也不收别的聚合做输入
    assert _val_err(lambda: MetricGroupAggregate("avg_by", ("g", "h"), q2)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by((g, h), kills, 90)"
    )
    assert _val_err(lambda: MetricAggregate("avg", n2)) == (
        "聚合函数的输入不能再嵌套聚合函数，得到 avg_by((g, h), kills)"
    )
    assert _val_err(lambda: MetricGroupWeighted("wavg_by", ("g", "h"), "kills", n2)) == (
        "分组加权聚合的权重不能再嵌套聚合函数，得到 avg_by((g, h), kills)"
    )

    # 5) 可作算术操作数；直接当条件被拒（描述用 (g, h)）
    assert MetricBinary("+", n2, 1).left is n2
    assert MetricCall("round", n2).args == (n2,)
    assert MetricNeg(n2).operand is n2
    assert _val_err(lambda: normalize_filter(n2)) == (
        "聚合节点 avg_by((g, h), kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: check_filter_expr(n2)) == (
        "聚合节点 avg_by((g, h), kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricNot(n2))) == (
        "聚合节点 avg_by((g, h), kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricNeg(n2))) == (
        "算术节点 -avg_by((g, h), kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(wq2)) == (
        "聚合节点 wquantile_by((g, h), kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(wa2)) == (
        "聚合节点 wavg_by((g, h), kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 6) 描述 / 归一 / 常量折叠保留轴元组
    assert _describe_arith(n2) == "avg_by((g, h), kills)"
    assert _describe_arith(n3) == "sum_by((g, h, k), kills)"
    assert _describe_arith(MetricGroupAggregate("avg_by", "g", "kills")) == "avg_by(g, kills)"
    assert _describe_arith(
        MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("-", "kills", "reclaimed"))
    ) == "avg_by((g, h), (kills - reclaimed))"
    assert _describe_arith(q2) == "quantile_by((g, h), kills, 90)"
    assert _describe_arith(MetricGroupQuantile(("g", "h"), MetricNeg("kills"), 50)) == "quantile_by((g, h), -kills, 50)"
    assert _describe_arith(wq2) == "wquantile_by((g, h), kills, steps, 50)"
    assert _describe_arith(
        MetricGroupWeightedQuantile(("h", "g"), "kills", MetricBinary("*", "steps", 2), 90)
    ) == "wquantile_by((h, g), kills, (steps * 2), 90)"
    assert _describe_arith(wa2) == "wavg_by((g, h), kills, steps)"
    assert _describe_arith(MetricGroupWeighted("wsum_by", ("g", "h"), "kills", 1)) == "wsum_by((g, h), kills, 1)"
    assert describe_filter(MetricCompare("kills", ">=", n2)) == "kills >= avg_by((g, h), kills)"
    assert describe_filter(MetricCompare("kills", ">", wq2)) == (
        "kills > wquantile_by((g, h), kills, steps, 50)"
    )
    assert describe_filter(MetricCompare("kills", ">=", wa2)) == "kills >= wavg_by((g, h), kills, steps)"
    assert fold_constants(n2) is n2
    assert fold_constants(q2) is q2
    w_const = MetricGroupWeighted("wavg_by", ("g", "h"), "kills", MetricBinary("+", 1, 2))
    folded_w = fold_constants(w_const)
    assert folded_w == MetricGroupWeighted("wavg_by", ("g", "h"), "kills", 3.0)
    assert folded_w.axis == ("g", "h")
    wq_const = MetricGroupWeightedQuantile(("g", "h"), "kills", MetricBinary("*", 2, 3), 50)
    folded_wq = fold_constants(wq_const)
    assert folded_wq == MetricGroupWeightedQuantile(("g", "h"), "kills", 6.0, 50)
    assert folded_wq.axis == ("g", "h")

    # 7) 合成 6 点表的双轴组值表：分组 (g, h) = (X,1){a,e} / (X,2){b} / (Y,1){c,f} / (Y,2){d}
    pts = _group_points()
    a, b, c, d, e, f = pts
    axes2 = ("g", "h")
    order2 = [("X", 1), ("X", 2), ("Y", 1), ("Y", 2)]
    avg2 = _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), pts)
    assert list(avg2) == order2
    assert avg2 == {("X", 1): 6.0, ("X", 2): 8.0, ("Y", 1): 5.5, ("Y", 2): 4.0}
    # 轴顺序不同 → 键元组顺序不同（分组相同、节点与键都不等）
    avg_rev = _group_val(MetricGroupAggregate("avg_by", ("h", "g"), "kills"), pts)
    assert list(avg_rev) == [(1, "X"), (2, "X"), (1, "Y"), (2, "Y")]
    assert avg_rev == {(1, "X"): 6.0, (2, "X"): 8.0, (1, "Y"): 5.5, (2, "Y"): 4.0}
    assert MetricGroupAggregate("avg_by", ("g", "h"), "kills") != MetricGroupAggregate("avg_by", ("h", "g"), "kills")

    assert _group_val(MetricGroupAggregate("sum_by", axes2, "kills"), pts) == {
        ("X", 1): 12.0, ("X", 2): 8.0, ("Y", 1): 11.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("min_by", axes2, "kills"), pts) == {
        ("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 2.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("max_by", axes2, "kills"), pts) == {
        ("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("count_by", axes2, "kills"), pts) == {
        ("X", 1): 2.0, ("X", 2): 1.0, ("Y", 1): 2.0, ("Y", 2): 1.0,
    }
    assert _group_val(MetricGroupAggregate("median_by", axes2, "kills"), pts) == {
        ("X", 1): 6.0, ("X", 2): 8.0, ("Y", 1): 5.5, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("p50_by", axes2, "kills"), pts) == {
        ("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 2.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("p90_by", axes2, "kills"), pts) == {
        ("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("p95_by", axes2, "kills"), pts) == {
        ("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupAggregate("std_by", axes2, "kills"), pts) == {
        ("X", 1): 1.0, ("X", 2): 0.0, ("Y", 1): 3.5, ("Y", 2): 0.0,
    }
    assert _group_val(MetricGroupQuantile(axes2, "kills", 50), pts) == {
        ("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 2.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupQuantile(axes2, "kills", 90), pts) == {
        ("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0,
    }
    # 加权（权重 steps）：a(5,2)+e(7,1) → 17/3；b 8；c(9,2)+f(2,3) → 24/5；d 4
    assert _group_val(MetricGroupWeighted("wavg_by", axes2, "kills", "steps"), pts) == {
        ("X", 1): 17 / 3, ("X", 2): 8.0, ("Y", 1): 4.8, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupWeighted("wsum_by", axes2, "reclaimed", "steps"), pts) == {
        ("X", 1): 8.0, ("X", 2): 20.0, ("Y", 1): 21.0, ("Y", 2): 0.0,
    }
    assert _group_val(MetricGroupWeightedQuantile(axes2, "kills", "steps", 50), pts) == {
        ("X", 1): 5.0, ("X", 2): 8.0, ("Y", 1): 2.0, ("Y", 2): 4.0,
    }
    assert _group_val(MetricGroupWeightedQuantile(axes2, "kills", "steps", 90), pts) == {
        ("X", 1): 7.0, ("X", 2): 8.0, ("Y", 1): 9.0, ("Y", 2): 4.0,
    }
    # 单轴写法口径不变
    assert _group_val(MetricGroupAggregate("avg_by", "g", "kills"), pts) == {"X": 20 / 3, "Y": 5.0}
    assert _group_val(MetricGroupAggregate("avg_by", "h", "kills"), pts) == {1: 23 / 4, 2: 6.0}

    # 表达式输入（只在组内折子式）与单轴 / 多轴混用
    assert _group_val(
        MetricGroupAggregate("avg_by", axes2, MetricBinary("+", "kills", "reclaimed")), pts
    ) == {("X", 1): 8.5, ("X", 2): 12.0, ("Y", 1): 9.5, ("Y", 2): 4.0}
    assert _group_val(
        MetricGroupAggregate("avg_by", ("g", "n"), "kills"), pts
    ) == {
        ("X", 0): 5.0, ("X", 1): 8.0, ("Y", 2): 9.0, ("Y", 3): 4.0, ("X", 4): 7.0, ("Y", 5): 2.0,
    }

    # 8) 合成 8 点三轴表：三轴全分组与子轴（(g,h) / (k,g)）分组
    tpts = _three_axis_points()
    t_avg3 = _group_val(MetricGroupAggregate("avg_by", ("g", "h", "k"), "v"), tpts)
    assert list(t_avg3) == [
        ("A", 1, "x"), ("A", 1, "y"), ("A", 2, "x"), ("B", 1, "x"), ("B", 1, "y"), ("B", 2, "y"),
    ]
    assert t_avg3 == {
        ("A", 1, "x"): 40.0, ("A", 1, "y"): 20.0, ("A", 2, "x"): 30.0,
        ("B", 1, "x"): 65.0, ("B", 1, "y"): 50.0, ("B", 2, "y"): 60.0,
    }
    assert _group_val(MetricGroupAggregate("sum_by", ("g", "h", "k"), "v"), tpts) == {
        ("A", 1, "x"): 80.0, ("A", 1, "y"): 20.0, ("A", 2, "x"): 30.0,
        ("B", 1, "x"): 130.0, ("B", 1, "y"): 50.0, ("B", 2, "y"): 60.0,
    }
    assert _group_val(MetricGroupAggregate("min_by", ("g", "h", "k"), "v"), tpts) == {
        ("A", 1, "x"): 10.0, ("A", 1, "y"): 20.0, ("A", 2, "x"): 30.0,
        ("B", 1, "x"): 40.0, ("B", 1, "y"): 50.0, ("B", 2, "y"): 60.0,
    }
    assert _group_val(MetricGroupAggregate("count_by", ("g", "h", "k"), "v"), tpts) == {
        ("A", 1, "x"): 2.0, ("A", 1, "y"): 1.0, ("A", 2, "x"): 1.0,
        ("B", 1, "x"): 2.0, ("B", 1, "y"): 1.0, ("B", 2, "y"): 1.0,
    }
    # 子轴：(g,h) → (A,1){p0,p1,p5}、(A,2){p2}、(B,1){p3,p4,p7}、(B,2){p6}
    assert _group_val(MetricGroupAggregate("avg_by", ("g", "h"), "v"), tpts) == {
        ("A", 1): 100 / 3, ("A", 2): 30.0, ("B", 1): 60.0, ("B", 2): 60.0,
    }
    # (k,g) → (x,A){p0,p2,p5}、(y,A){p1}、(x,B){p3,p7}、(y,B){p4,p6}
    avg_kg = _group_val(MetricGroupAggregate("avg_by", ("k", "g"), "v"), tpts)
    assert list(avg_kg) == [("x", "A"), ("y", "A"), ("x", "B"), ("y", "B")]
    assert avg_kg == {("x", "A"): 110 / 3, ("y", "A"): 20.0, ("x", "B"): 65.0, ("y", "B"): 55.0}
    assert _pure_ids(tpts, MetricCompare("v", ">=", MetricGroupAggregate("avg_by", ("g", "h", "k"), "v"))) == [
        "p1", "p2", "p4", "p5", "p6", "p7",
    ]
    assert _pure_ids(tpts, MetricCompare("v", ">", MetricGroupAggregate("avg_by", ("g", "h", "k"), "v"))) == [
        "p5", "p7",
    ]
    assert describe_filter(
        MetricCompare("v", ">=", MetricGroupAggregate("avg_by", ("k", "g"), "v"))
    ) == "v >= avg_by((k, g), v)"

    # 9) 空点集 → {}；自定义 axis_getter（按轴顺序逐轴调用）；summary 轴（无 params）
    assert _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), []) == {}
    seen = []

    def rec_getter(point, name):
        seen.append(name)
        return point.params[name]

    rec = compute_aggregates(
        MetricCompare(MetricGroupAggregate("avg_by", ("h", "g"), "kills"), ">=", 0),
        pts,
        metric_getter=_synth_getter,
        axis_getter=rec_getter,
    )
    assert list(rec) == [MetricGroupAggregate("avg_by", ("h", "g"), "kills")]
    assert rec[MetricGroupAggregate("avg_by", ("h", "g"), "kills")] == {
        (1, "X"): 6.0, (2, "X"): 8.0, (1, "Y"): 5.5, (2, "Y"): 4.0,
    }
    assert seen == ["h", "g"] * 6

    flat = _flat_axis_points()
    assert _group_val(
        MetricGroupAggregate("avg_by", axes2, "kills"),
        flat,
        axis_getter=lambda p, name: p.summary[name],
    ) == {("X", 1): 6.0, ("X", 2): 4.0, ("Y", 1): 6.0}
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), flat)
    ) == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"

    # 10) 报错点表：空组 / std_s 单值 / 权重 / 类型 / 未知轴 / 不可哈希
    edge = _multi_edge_points()
    ok1, ok2, nil1, nil2, one1, one2 = edge
    assert _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), [ok1, ok2, one1]) == {
        ("A", 1): 3.0, ("B", 1): 7.0,
    }
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), edge)
    ) == (
        "分组聚合 'avg_by' 的指标 'kills' 在轴 ('g', 'h') = ('A', 2) 这一组里没有任何数值（共 2 个点）"
    )
    assert _group_val(MetricGroupAggregate("count_by", axes2, "kills"), edge) == {
        ("A", 1): 2.0, ("A", 2): 0.0, ("B", 1): 1.0,
    }
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("std_s_by", axes2, "kills"), [ok1, ok2, one1, one2])
    ) == (
        "分组聚合 'std_s_by' 的指标 'kills' 在轴 ('g', 'h') = ('B', 1) 这一组里只有 1 个数值，"
        "样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    assert _val_err(
        lambda: _group_val(MetricGroupWeighted("wavg_by", axes2, "kills", "zero"), [ok1, ok2])
    ) == "分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均"
    assert _val_err(
        lambda: _group_val(
            MetricGroupWeighted("wavg_by", axes2, "kills", MetricBinary("-", "zero", 1)), [ok1, ok2]
        )
    ) == "分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0"
    assert _val_err(
        lambda: _group_val(MetricGroupWeightedQuantile(axes2, "kills", "zero", 50), [ok1, ok2])
    ) == "分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位"
    assert _val_err(lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "flag"), [ok1])) == (
        "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert _val_err(lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "text"), [ok1])) == (
        "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert _val_err(lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "nan"), [ok1])) == (
        "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", axes2, MetricBinary("+", "kills", "zero")), edge)
    ) == "指标 'kills' 在该点为 None，不能用于算术表达式"
    assert _group_val(
        MetricGroupAggregate("avg_by", axes2, MetricBinary("+", "kills", "zero")), [ok1, one1]
    ) == {("A", 1): 2.0, ("B", 1): 7.0}
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", ("g", "nope"), "kills"), pts)
    ) == "未知分组轴 'nope'（该点有轴: 'n', 'g', 'h'）"
    bad = [SimpleNamespace(name="bad", params={"g": "A", "h": ["x"]}, summary={"kills": 1})]
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", axes2, "kills"), bad)
    ) == "分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组"
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", ("h", "g"), "kills"), bad)
    ) == "分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组"
    assert _val_err(
        lambda: _group_val(MetricGroupAggregate("avg_by", "h", "kills"), bad)
    ) == "分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组"

    # 11) _arith_value 三条报错 + 外来点 + 正常取值
    node = MetricGroupAggregate("avg_by", axes2, "kills")
    assert _val_err(lambda: _arith_value(node, a, _synth_getter)) == (
        "分组聚合 avg_by((g, h), kills) 需要在候选点集上求值"
        "（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    table = {node: {("X", 1): 6.0, ("X", 2): 8.0}}
    assert _val_err(lambda: _arith_value(node, a, _synth_getter, table)) == (
        "分组聚合 avg_by((g, h), kills) 需要在带分组轴的上下文里求值"
        "（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert _val_err(
        lambda: _arith_value(node, a, _synth_getter, table, axis_getter=lambda p, name: "Z" if name == "g" else 9)
    ) == "分组聚合 avg_by((g, h), kills) 的轴 ('g', 'h') 取值 ('Z', 9) 不在候选点集里"
    assert _arith_value(node, a, _synth_getter, table, axis_getter=point_axis) == 6.0
    assert _arith_value(node, e, _synth_getter, table, axis_getter=point_axis) == 6.0

    # 12) compute_aggregates 去重 / 无聚合不遍历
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

    # 13) 纯层过滤（6 点表）
    assert _pure_ids(pts, MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "kills"))) == [
        "b", "c", "d", "e",
    ]
    assert _pure_ids(pts, MetricCompare("kills", ">", MetricGroupAggregate("avg_by", axes2, "kills"))) == [
        "c", "e",
    ]
    assert _pure_ids(pts, MetricCompare("reclaimed", ">=", MetricGroupAggregate("avg_by", axes2, "reclaimed"))) == [
        "a", "b", "d", "f",
    ]
    assert _pure_ids(pts, MetricCompare("steps", ">=", MetricGroupAggregate("median_by", axes2, "steps"))) == [
        "a", "b", "d", "f",
    ]
    assert _pure_ids(pts, MetricCompare("free", ">", MetricGroupAggregate("min_by", axes2, "free"))) == [
        "a", "f",
    ]
    assert _pure_ids(
        pts, MetricCompare(MetricGroupAggregate("count_by", axes2, "kills"), ">=", 2)
    ) == ["a", "c", "e", "f"]
    # 组内 sum_by(reclaimed)：X1=5、X2=4、Y1=8、Y2=0 → +4 后 = 9 / 8 / 12 / 4 → kills >= 阈值仅 b(8>=8) 与 d(4>=4)
    assert _pure_ids(
        pts,
        MetricCompare("kills", ">=", MetricBinary("+", MetricGroupAggregate("sum_by", axes2, "reclaimed"), 4)),
    ) == ["b", "d"]
    assert _pure_ids(pts, MetricCompare("kills", ">=", MetricGroupQuantile(axes2, "kills", 50))) == [
        "a", "b", "c", "d", "e", "f",
    ]
    assert _pure_ids(pts, MetricCompare("kills", ">", MetricGroupQuantile(axes2, "kills", 50))) == ["c", "e"]
    assert _pure_ids(pts, MetricCompare("kills", ">", MetricGroupQuantile(axes2, "kills", 90))) == []
    assert _pure_ids(pts, MetricCompare("kills", ">=", MetricGroupWeighted("wavg_by", axes2, "kills", "steps"))) == [
        "b", "c", "d", "e",
    ]
    assert _pure_ids(pts, MetricCompare("kills", ">", MetricGroupWeighted("wavg_by", axes2, "kills", "steps"))) == [
        "c", "e",
    ]
    assert _pure_ids(pts, MetricCompare("reclaimed", ">=", MetricGroupWeighted("wsum_by", axes2, "reclaimed", "steps"))) == [
        "d",
    ]
    assert _pure_ids(
        pts, MetricCompare("kills", ">=", MetricGroupWeightedQuantile(axes2, "kills", "steps", 90))
    ) == ["b", "c", "d", "e"]
    assert _pure_ids(
        pts, MetricCompare("kills", ">", MetricGroupWeightedQuantile(axes2, "kills", "steps", 50))
    ) == ["c", "e"]
    assert _pure_ids(
        pts,
        MetricAll(
            (
                MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "kills")),
                MetricCompare("steps", ">=", 3),
            )
        ),
    ) == ["b", "d"]
    assert _pure_ids(
        pts,
        MetricAny(
            (
                MetricCompare("kills", ">", MetricGroupAggregate("avg_by", axes2, "kills")),
                MetricCompare("free", ">=", 9),
            )
        ),
    ) == ["a", "c", "e", "f"]


def test_multi_axis_group_on_walkthrough_d_lmkd():
    """走查 IZ：走查 D 2×2 `lmkd_whatif`（4 点）上多轴分组（`(SOME, THRASH)` 全因子网格每组 1 点）。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    getter = lambda p, m: p.summary[m]
    axes2 = (SOME, THRASH)
    keys = [(40.0, 50.0), (40.0, 300.0), (6.0, 50.0), (6.0, 300.0)]

    # 1) 组值表：按 (SOME, THRASH) 分组 = 4 个单点组（键序 P0..P3）
    node_avg = MetricGroupAggregate("avg_by", axes2, "kills")
    table = compute_aggregates(MetricCompare(node_avg, ">=", 0), pts, metric_getter=getter)[node_avg]
    assert list(table) == keys
    assert table == {(40.0, 50.0): 1.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0}
    # 轴顺序反转 → 键元组反转，值按点对齐（P0 仍 1.0）
    rev = MetricGroupAggregate("avg_by", (THRASH, SOME), "kills")
    rev_t = compute_aggregates(MetricCompare(rev, ">=", 0), pts, metric_getter=getter)[rev]
    assert rev_t == {(50.0, 40.0): 1.0, (300.0, 40.0): 0.0, (50.0, 6.0): 0.0, (300.0, 6.0): 0.0}
    # 分组加权聚合 / 加权分位 / 分组分位在单点组上 = 该点取值（P0 权重 600）
    node_wavg = MetricGroupWeighted("wavg_by", axes2, "kills", "reclaimed_file_kb")
    assert compute_aggregates(MetricCompare(node_wavg, ">=", 0), pts, metric_getter=getter)[node_wavg] == {
        (40.0, 50.0): 1.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0,
    }
    node_wq = MetricGroupWeightedQuantile(axes2, "kills", "reclaimed_file_kb", 90)
    assert compute_aggregates(MetricCompare(node_wq, ">=", 0), pts, metric_getter=getter)[node_wq] == {
        (40.0, 50.0): 1.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0,
    }
    node_q90 = MetricGroupQuantile(axes2, "kills", 90)
    assert compute_aggregates(MetricCompare(node_q90, ">=", 0), pts, metric_getter=getter)[node_q90] == {
        (40.0, 50.0): 1.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0,
    }

    # 2) kills >= 组均值 → 全 4 点（单点组恒等于自身）；> 组均值空结果
    ge = res.filter_grid(MetricCompare("kills", ">=", node_avg))
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == all_ids
    assert ge.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert ge.values("kills") == [1, 0, 0, 0]
    assert describe_filter(MetricCompare("kills", ">=", node_avg)) == (
        "kills >= avg_by((backpressure.some_threshold, lmkd.thrashing_limit), kills)"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare("kills", ">", node_avg))) == (
        "按指标条件 kills > avg_by((backpressure.some_threshold, lmkd.thrashing_limit), kills) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )

    # 3) 反向轴序、表达式输入、分组计数过滤
    ge_rev = res.filter_grid(MetricCompare("kills", ">=", rev))
    assert _ids(ge_rev.points) == all_ids
    assert describe_filter(MetricCompare("kills", ">=", rev)) == (
        "kills >= avg_by((lmkd.thrashing_limit, backpressure.some_threshold), kills)"
    )
    ge_steps = res.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricGroupAggregate("avg_by", axes2, "backpressure_steps"))
    )
    assert _ids(ge_steps.points) == all_ids
    assert ge_steps.values("backpressure_steps") == [0, 0, 2, 2]
    ge_cnt = res.filter_grid(MetricCompare("kills", ">=", MetricGroupAggregate("count_by", axes2, "kills")))
    assert _ids(ge_cnt.points) == (id(pts[0]),)
    assert ge_cnt.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert ge_cnt.values("kills") == [1]
    # 阈值判据写在左 / 右两侧都行：组均值 >= 1 → 仅 P0
    assert _ids(res.filter_grid(MetricCompare(node_avg, ">=", 1)).points) == (id(pts[0]),)
    assert _ids(
        res.filter_grid(MetricCompare("kills", ">=", MetricBinary("+", node_avg, 0))).points
    ) == all_ids

    # 4) 空组报错：first_kill_step 只有 P0 为 2，P1 单点组为 None
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "first_kill_step"))
        )
    ) == (
        "分组聚合 'avg_by' 的指标 'first_kill_step' 在轴 "
        "('backpressure.some_threshold', 'lmkd.thrashing_limit') = (40.0, 300.0) 这一组里没有任何数值（共 1 个点）"
    )

    # 5) all / any / not / 四种写法等价 / 空结果 / 未知轴 / 未知指标 / [] / 原网格不变
    cond = MetricCompare("kills", ">=", node_avg)
    assert _ids(res.filter_grid(MetricAll((cond, MetricCompare("kills", ">=", 1)))).points) == (id(pts[0]),)
    assert _ids(res.filter_grid(MetricAny((cond, MetricCompare("kills", ">=", 1)))).points) == all_ids
    assert _val_err(lambda: res.filter_grid(MetricNot(cond))) == (
        "按指标条件 非(kills >= avg_by((backpressure.some_threshold, lmkd.thrashing_limit), kills)) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )
    for written in (cond, {"all": [cond]}, [cond], MetricNot(MetricNot(cond))):
        got = res.filter_grid(written)
        assert _ids(got.points) == all_ids
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", (SOME, "no.such.axis"), "kills"))
        )
    ) == "未知分组轴 'no.such.axis'（该点有轴: 'backpressure.some_threshold', 'lmkd.thrashing_limit'）"
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("kills", ">=", MetricGroupAggregate("avg_by", axes2, "nope"))
        )
    ) == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]


def test_multi_axis_group_on_walkthrough_o_and_p_memcg():
    """走查 JA：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上多轴分组（全因子网格每组 1 点 + 组均值阈值过滤）。"""
    # ---- 走查 O：group.bg.high_kb {0, 1000, 1600} × memcg.zram_limit_kb {0, 1000} ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)
    axes_o = (BG_HIGH, ZRAM)

    o_avg = MetricGroupAggregate("avg_by", axes_o, "free_kb")
    o_table = compute_aggregates(
        MetricCompare(o_avg, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[o_avg]
    assert list(o_table) == [(0, 0), (0, 1_000), (1_000, 0), (1_000, 1_000), (1_600, 0), (1_600, 1_000)]
    assert o_table == {
        (0, 0): 2_700.0,
        (0, 1_000): 2_700.0,
        (1_000, 0): 2_900.0,
        (1_000, 1_000): 3_350.0,
        (1_600, 0): 2_900.0,
        (1_600, 1_000): 3_200.0,
    }
    # 1) free_kb >= 组均值 → 全 6 点；> 组均值空结果
    ge_o = og.filter_grid(MetricCompare("free_kb", ">=", o_avg))
    assert isinstance(ge_o, MemcgWhatIfResult) and ge_o is not og
    assert _ids(ge_o.points) == all_o
    assert ge_o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert ge_o.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">", o_avg))) == (
        "按指标条件 free_kb > avg_by((group.bg.high_kb, memcg.zram_limit_kb), free_kb) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    # 2) 组均值阈值过滤：>= 3200 → O3 (3350) / O5 (3200)
    hi_o = og.filter_grid(MetricCompare(o_avg, ">=", 3_200))
    assert _ids(hi_o.points) == (id(opt[3]), id(opt[5]))
    assert hi_o.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert hi_o.values("free_kb") == [3_350, 3_200]
    # 3) 表达式输入：free_kb - 2700 的组均值 → >= 400 → O3 (650) / O5 (500)
    expr_o = MetricGroupAggregate("avg_by", axes_o, MetricBinary("-", "free_kb", 2_700))
    expr_t = compute_aggregates(
        MetricCompare(expr_o, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[expr_o]
    assert expr_t == {
        (0, 0): 0.0,
        (0, 1_000): 0.0,
        (1_000, 0): 200.0,
        (1_000, 1_000): 650.0,
        (1_600, 0): 200.0,
        (1_600, 1_000): 500.0,
    }
    assert _ids(og.filter_grid(MetricCompare(expr_o, ">=", 400)).points) == (id(opt[3]), id(opt[5]))
    # 4) 未知指标 / 原网格不变
    assert _val_err(
        lambda: og.filter_grid(MetricCompare("free_kb", ">=", MetricGroupAggregate("avg_by", axes_o, "bogus")))
    ) == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    assert len(og) == 6
    assert _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P：group.app.max_kb {0, 1300, 1600} × memcg.compress_ratio {2.0, 4.0} ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = tuple(id(p) for p in ppt)
    axes_p = (APP_MAX, CR)

    p_avg = MetricGroupAggregate("avg_by", axes_p, "free_kb")
    p_table = compute_aggregates(
        MetricCompare(p_avg, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[p_avg]
    assert list(p_table) == [
        (0, 2.0), (0, 4.0), (1_300, 2.0), (1_300, 4.0), (1_600, 2.0), (1_600, 4.0),
    ]
    assert p_table == {
        (0, 2.0): 3_250.0,
        (0, 4.0): 3_375.0,
        (1_300, 2.0): 3_450.0,
        (1_300, 4.0): 3_475.0,
        (1_600, 2.0): 3_250.0,
        (1_600, 4.0): 3_375.0,
    }
    # 1) 组均值 >= 3450 → P2 (3450) / P3 (3475)
    hi_p = pg.filter_grid(MetricCompare(p_avg, ">=", 3_450))
    assert isinstance(hi_p, MemcgWhatIfResult) and hi_p is not pg
    assert _ids(hi_p.points) == (id(ppt[2]), id(ppt[3]))
    assert hi_p.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert hi_p.values("free_kb") == [3_450, 3_475]
    # 2) 组均值 >= 3375 → P1 / P2 / P3 / P5
    mid_p = pg.filter_grid(MetricCompare(p_avg, ">=", 3_375))
    assert _ids(mid_p.points) == (id(ppt[1]), id(ppt[2]), id(ppt[3]), id(ppt[5]))
    assert mid_p.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    # 3) free_kb >= / > 组均值
    assert _ids(pg.filter_grid(MetricCompare("free_kb", ">=", p_avg)).points) == all_p
    assert _val_err(lambda: pg.filter_grid(MetricCompare("free_kb", ">", p_avg))) == (
        "按指标条件 free_kb > avg_by((group.app.max_kb, memcg.compress_ratio), free_kb) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    # 4) first_oom_kill_step 在 (0, 2.0) 单点组为 None → 空组报错
    assert _val_err(
        lambda: pg.filter_grid(
            MetricCompare("free_kb", ">=", MetricGroupAggregate("avg_by", axes_p, "first_oom_kill_step"))
        )
    ) == (
        "分组聚合 'avg_by' 的指标 'first_oom_kill_step' 在轴 "
        "('group.app.max_kb', 'memcg.compress_ratio') = (0, 2.0) 这一组里没有任何数值（共 1 个点）"
    )
    # 5) 原网格不变
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_multi_axis_group_on_cost_benefit_reports():
    """走查 JB：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上多轴分组。"""
    # ---- 走查 G：backpressure.some_threshold {6.0, 20.0} × swap_cost_some_per_mb {0.0, 2.56} ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    cb_pairs = list(zip(cb.rows, cb.grid.points))
    cb_getter = lambda pair, name: getattr(pair[0], name)
    cb_axis = lambda pair, axis: point_axis(pair[1], axis)
    axes_g = (SOME, SWAP_COST_CB)

    g_avg = MetricGroupAggregate("avg_by", axes_g, "peak_some")
    g_table = compute_aggregates(
        MetricCompare(g_avg, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[g_avg]
    assert list(g_table) == [(6.0, 0.0), (6.0, 2.56), (20.0, 0.0), (20.0, 2.56)]
    assert g_table == {
        (6.0, 0.0): 23.0, (6.0, 2.56): 26.0, (20.0, 0.0): 30.0, (20.0, 2.56): 33.0,
    }
    # 1) 组均值 >= 30 → 行 2 / 3（SOME = 20.0 一组）
    ge_cb = cb.filter_grid(MetricCompare("peak_some", ">=", g_avg))
    assert isinstance(ge_cb, CostBenefitReport) and ge_cb is not cb
    assert _ids(ge_cb.rows) == all_cb
    assert [r.peak_some for r in ge_cb.rows] == [23.0, 26.0, 30.0, 33.0]
    hi_cb = cb.filter_grid(MetricCompare(g_avg, ">=", 30))
    assert _ids(hi_cb.rows) == (id(r2), id(r3))
    assert _ids(hi_cb.grid.points) == (id(g2), id(g3))
    assert hi_cb.some_thresholds == (20.0,)
    assert hi_cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in hi_cb.rows] == [30.0, 33.0]
    assert describe_filter(MetricCompare(g_avg, ">=", 30)) == (
        "avg_by((backpressure.some_threshold, swap_cost.swap_cost_some_per_mb), peak_some) >= 30"
    )
    # 2) 表达式输入：peak_some + 0 的组均值与 peak_some 相同 → >= 30 同行 2 / 3
    expr_g = MetricGroupAggregate("avg_by", axes_g, MetricBinary("+", "peak_some", 0))
    assert _ids(cb.filter_grid(MetricCompare(expr_g, ">=", 30)).rows) == (id(r2), id(r3))
    # 3) swap_cost_some_per_mb > 组均值空结果
    assert _val_err(
        lambda: cb.filter_grid(
            MetricCompare(
                "swap_cost_some_per_mb",
                ">",
                MetricGroupAggregate("avg_by", axes_g, "swap_cost_some_per_mb"),
            )
        )
    ) == (
        "按指标条件 swap_cost_some_per_mb > "
        "avg_by((backpressure.some_threshold, swap_cost.swap_cost_some_per_mb), swap_cost_some_per_mb) "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    # 4) 未知指标 / 未知轴 / 原报告不变
    assert _val_err(
        lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricGroupAggregate("avg_by", axes_g, "bogus")))
    ) == "未知的 CostBenefitRow 指标 'bogus'"
    assert _val_err(
        lambda: cb.filter_grid(
            MetricCompare(
                "peak_some", ">=", MetricGroupAggregate("avg_by", (SOME, "no_such_axis"), "peak_some")
            )
        )
    ) == (
        "未知分组轴 'no_such_axis'（该点有轴: 'backpressure.some_threshold', "
        "'swap_cost.swap_cost_some_per_mb'）"
    )
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)

    # ---- 走查 Q：12 行，3 轴 group.bg.high_kb × memcg.zram_limit_kb × memcg.compress_ms_per_mb ----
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
    axes_q = (BG_HIGH, ZRAM)

    # 1) quantile_by((BG_HIGH, ZRAM), compress_ms, 50)：每 2 行一组（(1000,1000) [0.0,4.5] 等）→ 全 0.0
    q50 = MetricGroupQuantile(axes_q, "compress_ms", 50)
    t50 = compute_aggregates(
        MetricCompare(q50, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[q50]
    assert list(t50) == [(0, 0), (0, 1_000), (1_000, 0), (1_000, 1_000), (1_600, 0), (1_600, 1_000)]
    assert t50 == {
        (0, 0): 0.0, (0, 1_000): 0.0, (1_000, 0): 0.0,
        (1_000, 1_000): 0.0, (1_600, 0): 0.0, (1_600, 1_000): 0.0,
    }
    gt50 = mq.filter_grid(MetricCompare("compress_ms", ">", q50))
    assert isinstance(gt50, MemcgCostBenefitReport) and gt50 is not mq
    assert _ids(gt50.rows) == (id(R[7]), id(R[11]))
    assert _ids(gt50.grid.points) == (id(GP[7]), id(GP[11]))
    assert gt50.high_kb == (1_000, 1_600)
    assert gt50.zram_limit_kb == (1_000,)
    assert gt50.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in gt50.rows] == [4.5, 3.0]
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">=", q50)).rows) == all_q

    # 2) quantile_by(..., 90) = {(1000,1000): 4.5, (1600,1000): 3.0, 其余 0.0}
    q90 = MetricGroupQuantile(axes_q, "compress_ms", 90)
    t90 = compute_aggregates(
        MetricCompare(q90, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[q90]
    assert t90 == {
        (0, 0): 0.0, (0, 1_000): 0.0, (1_000, 0): 0.0,
        (1_000, 1_000): 4.5, (1_600, 0): 0.0, (1_600, 1_000): 3.0,
    }
    ge90 = mq.filter_grid(MetricCompare("compress_ms", ">=", q90))
    assert _ids(ge90.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3, 4, 5, 7, 8, 9, 11))
    assert [r.compress_ms for r in ge90.rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 3.0]
    assert _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", q90))) == (
        "按指标条件 compress_ms > quantile_by((group.bg.high_kb, memcg.zram_limit_kb), compress_ms, 90) "
        "过滤后没有任何行（当前报告共 12 行）"
    )

    # 3) wquantile_by 等权 q90 数值与 quantile_by q90 一致 → >= 同行 10 行
    wq90 = MetricGroupWeightedQuantile(axes_q, "compress_ms", 1, 90)
    tw90 = compute_aggregates(
        MetricCompare(wq90, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[wq90]
    assert tw90 == t90
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">=", wq90)).rows) == tuple(
        id(R[i]) for i in (0, 1, 2, 3, 4, 5, 7, 8, 9, 11)
    )

    # 4) wavg_by((BG_HIGH, ZRAM), compress_ms, total_reclaimed_kb + 1)：
    #    (1000,1000) = (0.0 + 4.5) / 2 = 2.25；(1600,1000) = (0.0 + 3.0) / 2 = 1.5；其余 0.0
    wavg = MetricGroupWeighted(
        "wavg_by",
        axes_q,
        "compress_ms",
        MetricBinary("+", "total_reclaimed_kb", 1),
    )
    twavg = compute_aggregates(
        MetricCompare(wavg, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[wavg]
    assert twavg == {
        (0, 0): 0.0, (0, 1_000): 0.0, (1_000, 0): 0.0,
        (1_000, 1_000): 2.25, (1_600, 0): 0.0, (1_600, 1_000): 1.5,
    }
    ge_wavg = mq.filter_grid(MetricCompare(wavg, ">=", 2.25))
    assert _ids(ge_wavg.rows) == (id(R[6]), id(R[7]))
    assert _ids(ge_wavg.grid.points) == (id(GP[6]), id(GP[7]))
    assert ge_wavg.high_kb == (1_000,)
    assert ge_wavg.zram_limit_kb == (1_000,)
    assert ge_wavg.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in ge_wavg.rows] == [0.0, 4.5]

    # 5) 三轴分组 (BG_HIGH, ZRAM, CM_AXIS)：12 个单点组 → 总和 = 4.5 + 3.0 = 7.5，>= 组均值全 12 行
    avg3 = MetricGroupAggregate("avg_by", (BG_HIGH, ZRAM, CM_AXIS), "compress_ms")
    t3 = compute_aggregates(
        MetricCompare(avg3, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[avg3]
    assert len(t3) == 12
    assert t3[(1_000, 1_000, 5.12)] == 4.5
    assert t3[(1_600, 1_000, 5.12)] == 3.0
    assert sum(t3.values()) == 7.5
    assert _ids(mq.filter_grid(MetricCompare("compress_ms", ">=", avg3)).rows) == all_q
    assert _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", avg3))) == (
        "按指标条件 compress_ms > "
        "avg_by((group.bg.high_kb, memcg.zram_limit_kb, memcg.compress_ms_per_mb), compress_ms) "
        "过滤后没有任何行（当前报告共 12 行）"
    )

    # 6) 未知指标 / 原报告不变
    assert _val_err(
        lambda: mq.filter_grid(MetricCompare("compress_ms", ">=", MetricGroupAggregate("avg_by", axes_q, "bogus")))
    ) == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_multi_axis_group_on_global_whatif_and_report():
    """走查 JC：整机联动 CP 2×2 网格与 DI 3 行报告上多轴分组（含 criteria 子集、链式重算、三轴分组）。"""
    # ---- what-if：CP 2×2（link.lmkd.min_adj {800, 850} × link.lmkd.kill_timeout_ms {0, 1000}）----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    axes_cp = (MIN_ADJ, TIMEOUT)

    node_bl = MetricGroupAggregate("avg_by", axes_cp, "lmkd_blocked_steps")
    t_bl = compute_aggregates(
        MetricCompare(node_bl, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[node_bl]
    assert list(t_bl) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert t_bl == {(800, 0): 0.0, (800, 1_000): 2.0, (850, 0): 3.0, (850, 1_000): 3.0}

    # 1) lmkd_blocked_steps >= 组均值 → 全 4 点；> 组均值空结果
    ge = res.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", node_bl))
    assert isinstance(ge, MemcgGlobalWhatIfResult) and ge is not res
    assert _ids(ge.points) == all_ids
    assert ge.axis_names == res.axis_names
    assert ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert ge.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert describe_filter(MetricCompare("lmkd_blocked_steps", ">=", node_bl)) == (
        "lmkd_blocked_steps >= avg_by((link.lmkd.min_adj, link.lmkd.kill_timeout_ms), lmkd_blocked_steps)"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare("lmkd_blocked_steps", ">", node_bl))) == (
        "按指标条件 lmkd_blocked_steps > "
        "avg_by((link.lmkd.min_adj, link.lmkd.kill_timeout_ms), lmkd_blocked_steps) "
        "过滤后没有任何点（当前子网格共 4 个点）"
    )

    # 2) 组均值阈值：avg_by((MIN_ADJ, TIMEOUT), lmkd_kills) >= 2 → 点 0 / 1（min_adj = 800 一档）
    node_kills = MetricGroupAggregate("avg_by", axes_cp, "lmkd_kills")
    hi = res.filter_grid(MetricCompare(node_kills, ">=", 2))
    assert _ids(hi.points) == (id(pts[0]), id(pts[1]))
    assert hi.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert hi.values("lmkd_kills") == [2, 2]
    assert hi.values("lmkd_blocked_steps") == [0, 2]

    # 3) criteria 子集 {TIMEOUT: 1000}：子集点 1 / 3，组均值 blocked [2, 3] → >= 3 仅点 3
    sub = res.filter_grid(MetricCompare(node_bl, ">=", 3), criteria={TIMEOUT: 1000})
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(850, 1000)]
    assert sub.values("lmkd_blocked_steps") == [3]

    # 4) all / not / 未知指标 / 未知轴 / [] / 原网格不变
    cond = MetricCompare("lmkd_blocked_steps", ">=", node_bl)
    assert _ids(
        res.filter_grid(MetricAll((cond, MetricCompare("lmkd_kills", ">=", 2)))).points
    ) == (id(pts[0]), id(pts[1]))
    assert _val_err(lambda: res.filter_grid(MetricNot(cond))) == (
        "按指标条件 非(lmkd_blocked_steps >= "
        "avg_by((link.lmkd.min_adj, link.lmkd.kill_timeout_ms), lmkd_blocked_steps)) "
        "过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("lmkd_kills", ">=", MetricGroupAggregate("avg_by", axes_cp, "no_such_metric"))
        )
    ) == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    assert _val_err(
        lambda: res.filter_grid(
            MetricCompare("lmkd_kills", ">=", MetricGroupAggregate("avg_by", (MIN_ADJ, "nope"), "lmkd_kills"))
        )
    ) == "未知分组轴 'nope'（该点有轴: 'link.lmkd.min_adj', 'link.lmkd.kill_timeout_ms'）"
    assert _val_err(lambda: res.filter_grid([])) == (
        "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

    # ---- 代价-收益报告：DI 3 行（link.low_kb = 500、link.protect_low = True 恒定，timeout 3 档）----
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
    axes_di = (LOW, PROTECT)

    # 1) (LOW, PROTECT) 恒定 → 3 行同一组 (500, True)
    avg_di = MetricGroupAggregate("avg_by", axes_di, "lmkd_blocked_steps")
    t_di = compute_aggregates(
        MetricCompare(avg_di, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[avg_di]
    assert list(t_di) == [(500, True)]
    assert t_di == {(500, True): 5 / 3}
    assert _group_di("sum_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 5.0}
    assert _group_di("min_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 0.0}
    assert _group_di("max_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 3.0}
    assert _group_di("count_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 3.0}
    assert _group_di("median_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 2.0}
    assert _group_di("p50_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 2.0}
    assert _group_di("p90_by", axes_di, "lmkd_blocked_steps", pairs, getter, axis) == {(500, True): 3.0}
    qd50 = MetricGroupQuantile(axes_di, "lmkd_blocked_steps", 50)
    assert compute_aggregates(
        MetricCompare(qd50, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[qd50] == {(500, True): 2.0}
    # 加权（权重 kills [2, 2, 1]）：wsum = 2*0 + 2*2 + 1*3 = 7.0；wavg = 7 / 5 = 1.4
    wavg_di = MetricGroupWeighted("wavg_by", axes_di, "lmkd_blocked_steps", "lmkd_kills")
    assert compute_aggregates(
        MetricCompare(wavg_di, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[wavg_di] == {(500, True): 1.4}
    wsum_di = MetricGroupWeighted("wsum_by", axes_di, "lmkd_blocked_steps", "lmkd_kills")
    assert compute_aggregates(
        MetricCompare(wsum_di, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[wsum_di] == {(500, True): 7.0}
    # 加权分位（权重 [2, 2, 1]，total 5）：q50 target 2.5 → 2.0；q90 target 4.5 → 3.0
    wq_di50 = MetricGroupWeightedQuantile(axes_di, "lmkd_blocked_steps", "lmkd_kills", 50)
    assert compute_aggregates(
        MetricCompare(wq_di50, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[wq_di50] == {(500, True): 2.0}
    wq_di90 = MetricGroupWeightedQuantile(axes_di, "lmkd_blocked_steps", "lmkd_kills", 90)
    assert compute_aggregates(
        MetricCompare(wq_di90, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[wq_di90] == {(500, True): 3.0}

    # 2) lmkd_blocked_steps >= 组均值（5/3 ≈ 1.6667）→ 行 1（2）与行 2（3）
    ge_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", avg_di))
    assert isinstance(ge_rep, MemcgGlobalCostBenefitReport) and ge_rep is not rep
    assert len(ge_rep) == 2
    assert _ids(ge_rep.rows) == (id(R[1]), id(R[2]))
    assert _ids(ge_rep.grid.points) == (id(GP[1]), id(GP[2]))
    assert ge_rep.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert ge_rep.low_kb == (500,)
    assert ge_rep.protect_low == (True,)
    assert [r.lmkd_blocked_steps for r in ge_rep.rows] == [2, 3]
    assert describe_filter(MetricCompare("lmkd_blocked_steps", ">=", avg_di)) == (
        "lmkd_blocked_steps >= avg_by((link.low_kb, link.protect_low), lmkd_blocked_steps)"
    )

    # 3) 链式：子报告 rows [R1, R2]（blocked [2, 3]，kills [2, 1]）
    #    blocked 组均值 = 2.5 → > 2.5 仅 R2；kills 组均值 = 1.5 → kills > 1.5 仅 R1
    chained = ge_rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">", avg_di))
    assert chained is not ge_rep
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in chained.rows] == [3]
    chained_k = ge_rep.filter_grid(
        MetricCompare("lmkd_kills", ">", MetricGroupAggregate("avg_by", axes_di, "lmkd_kills"))
    )
    assert len(chained_k) == 1
    assert _ids(chained_k.rows) == (id(R[1]),)
    assert _ids(chained_k.grid.points) == (id(GP[1]),)
    assert chained_k.lmkd_kill_timeout_ms == (1_000,)
    assert [r.lmkd_kills for r in chained_k.rows] == [2]
    # 单行子报告（blocked [3]）重算：组均值 3.0 → >= 3.0 仍留 R2
    chained_one = chained.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", avg_di))
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[2]),)
    assert chained_one.lmkd_kill_timeout_ms == (2_000,)

    # 4) 三轴分组 (LOW, PROTECT, TIMEOUT)：3 个单点组 → >= 组均值全 3 行
    avg3 = MetricGroupAggregate("avg_by", (LOW, PROTECT, TIMEOUT), "lmkd_blocked_steps")
    t3 = compute_aggregates(
        MetricCompare(avg3, ">=", 0), pairs, metric_getter=getter, axis_getter=axis
    )[avg3]
    assert t3 == {(500, True, 0): 0.0, (500, True, 1_000): 2.0, (500, True, 2_000): 3.0}
    assert _ids(rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", avg3)).rows) == all_rows

    # 5) 空结果 / 未知指标 / [] / 原报告不变
    assert _val_err(lambda: rep.filter_grid(MetricCompare(avg_di, ">=", 2))) == (
        "按指标条件 avg_by((link.low_kb, link.protect_low), lmkd_blocked_steps) >= 2 "
        "过滤后没有任何行（当前子报告共 3 行）"
    )
    assert _val_err(
        lambda: rep.filter_grid(
            MetricCompare("lmkd_blocked_steps", ">=", MetricGroupAggregate("avg_by", axes_di, "bogus"))
        )
    ) == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    assert _val_err(lambda: rep.filter_grid([])) == (
        "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(rep) == 3
    assert _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]


def _group_di(name, axis, metric, pairs, getter, axis_getter):
    node = MetricGroupAggregate(name, axis, metric)
    got = compute_aggregates(
        MetricCompare(node, ">=", 0), pairs, metric_getter=getter, axis_getter=axis_getter
    )
    assert list(got) == [node]
    return got[node]
