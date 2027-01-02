"""过滤表达式含指标名的代数化简（`_simplify_binary` 12 条规则，7.61；knowledge/04 第 4.46 节）。

7.60 报告 §6 遗留第 4 条挂着「折叠只做纯常量：`fold_constants` 不折含指标名的恒等 / 消去式」。7.61 在
`memcg_global_filter` 的 `_fold_operand`（`MetricBinary` 分支）里补一层「含指标名的代数化简」
`_simplify_binary(op, left, right)`（只在两侧都已 `_fold_operand`、且不是「两侧都是数值常量」的常量求值路径时命中）：

- 恒等 7 条（**保留操作数原对象**）：`x + 0 / 0 + x / x - 0 / x * 1 / 1 * x / x / 1 / x ** 1 → x`；
- 常量化 4 条（**丢弃操作数**，返回 `float`）：`x - x / x * 0 / 0 * x → 0.0`、`x ** 0 → 1.0`；
- 改写 1 条：`0 - x → MetricNeg(x)`；
- `0` / `1` 由 `_is_zero_constant` / `_is_one_constant` 判定（`int` / `float`，`bool` 不算，`-0.0` 算零）；两侧都是数值常量时
  **常量求值优先**（`0 + 0` / `0 * 0` / `0 ** 0` 仍走 `_binary_value`）；常量求值报错或非有限的节点（`1 // 0`、`1 / 0`、`0 ** -1`）不命中化简；
- 7.61 时不做：`x / x`、`0 / x`、`0 // x`、`x // 1`、`x % 1`、`x + 1` / `1 + x` / `x - 1` / `x * 2` / `x ** 2`、公共子表达式消除；
  双重取反消去、`MetricNeg` / `MetricCall` 分支在 7.61 时未动，**7.62 已补上**（`×÷-1` 改写、双重取反消去、`abs/round/floor/ceil` 幂等、
  `min/max` 同参消去，见 `test_filter_negate_call_simplify.py` 与 knowledge/04 第 4.47 节；本文件 JD 段中靠双重取反的两条断言已随 7.62 改为消去结果）；
  `MetricCompare` 两侧常量不折成布尔；
- 报错边界：恒等类保留 `x` 的求值期报错（未知指标 / `None` / 除零）；常量化类丢弃 `x` 的求值期报错（`bogus * 0` 不再报
  `未知指标 'bogus'`）；`0 - x` 改写仍对 `x` 求值；直接传 `MetricBinary` 作条件时 `_normalize_filter` 的合法性校验仍先于折叠；
- 归一（`normalize_filter`）/ 描述（`describe_filter`，空结果报错文案回显化简后的条件）/ `fold_constants` / `filter_by_metrics` /
  `compute_aggregates` 与六个 `filter_grid` 一行不改即受益；聚合输入化简成指标名会被采纳（`avg_by(g, peak_some * 1)` →
  `avg_by(g, peak_some)`）、化简成常量仍原样保留原表达式（`avg_by(g, kills * 0)`，求值时逐点乘 0 得 `0.0`）；`weight` 走 `_fold_operand`。

走查 JD ~ JI（对应 knowledge/04 4.46.1）。
"""

import math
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
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupWeighted,
    MetricGroupWeightedQuantile,
    MetricNeg,
    MetricNot,
    MetricQuantile,
    MetricWeighted,
    _describe_arith,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    fold_constants,
    normalize_filter,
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
# 真实网格 / 报告夹具（与 test_filter_multi_axis_group 同口径）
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
# 7.61：含指标名的代数化简（`_simplify_binary` 12 条规则）
# ---------------------------------------------------------------------------


def test_algebra_simplify_pure_layer():
    """走查 JD：纯层 —— 12 条规则、原对象、常量优先、非规则不改写、链式 / 幂等、描述与校验、报错边界、聚合输入 / 权重边界。"""
    inner = MetricBinary("+", "kills", "steps")

    # 1) 恒等 7 条：保留操作数原对象
    assert fold_constants(MetricBinary("+", inner, 0)) is inner
    assert fold_constants(MetricBinary("+", 0, inner)) is inner
    assert fold_constants(MetricBinary("-", inner, 0)) is inner
    assert fold_constants(MetricBinary("*", inner, 1)) is inner
    assert fold_constants(MetricBinary("*", 1, inner)) is inner
    assert fold_constants(MetricBinary("/", inner, 1)) is inner
    assert fold_constants(MetricBinary("**", inner, 1)) is inner
    name = "kills"
    assert fold_constants(MetricBinary("+", 0, name)) is name
    assert fold_constants(MetricBinary("+", "kills", -0.0)) == "kills"
    assert fold_constants(MetricBinary("*", "kills", 1.0)) == "kills"
    assert fold_constants(MetricBinary("/", "kills", 1.0)) == "kills"
    assert fold_constants(MetricBinary("**", "kills", 1.0)) == "kills"
    assert fold_constants(MetricBinary("-", "kills", 0)) == "kills"
    assert fold_constants(MetricBinary("+", 0.0, "kills")) == "kills"

    # 2) 常量化 4 条：float 结果、丢弃操作数
    for node in (
        MetricBinary("-", "kills", "kills"),
        MetricBinary("-", MetricAggregate("avg", "kills"), MetricAggregate("avg", "kills")),
        MetricBinary("*", "kills", 0),
        MetricBinary("*", 0, "kills"),
        MetricBinary("*", "kills", 0.0),
        MetricBinary("*", -0.0, "kills"),
        MetricBinary("*", 0, inner),
    ):
        got = fold_constants(node)
        assert got == 0.0 and isinstance(got, float) and repr(got) == "0.0"
    for node in (
        MetricBinary("**", "kills", 0),
        MetricBinary("**", inner, 0),
        MetricBinary("**", "kills", 0.0),
    ):
        got = fold_constants(node)
        assert got == 1.0 and isinstance(got, float) and repr(got) == "1.0"

    # 3) 改写 1 条：0 - x → MetricNeg(x)；7.62 起双重取反消去（直接构造未折叠的描述仍是 -(-kills)）
    neg = fold_constants(MetricBinary("-", 0, "kills"))
    assert isinstance(neg, MetricNeg) and neg == MetricNeg("kills")
    assert _describe_arith(neg) == "-kills"
    assert fold_constants(MetricBinary("-", 0.0, inner)) == MetricNeg(inner)
    assert fold_constants(MetricBinary("-", 0, MetricNeg("kills"))) == "kills"
    dbl = fold_constants(MetricBinary("-", 0, MetricBinary("-", 0, "kills")))
    assert dbl == "kills"
    assert _describe_arith(dbl) == "kills"
    assert _describe_arith(MetricNeg(MetricNeg("kills"))) == "-(-kills)"

    # 4) 非规则不改写：同一对象（is）返回
    for node in (
        MetricBinary("+", "kills", 1),
        MetricBinary("+", 1, "kills"),
        MetricBinary("-", "kills", 1),
        MetricBinary("-", "kills", "steps"),
        MetricBinary("*", "kills", 2),
        MetricBinary("**", "kills", 2),
        MetricBinary("**", "kills", -1),
        MetricBinary("//", "kills", 1),
        MetricBinary("%", "kills", 1),
        MetricBinary("/", "kills", "kills"),
        MetricBinary("/", 0, "kills"),
        MetricBinary("//", 0, "kills"),
    ):
        assert fold_constants(node) is node

    # 5) 常量求值优先 + 常量求值报错保持不折叠
    assert fold_constants(MetricBinary("+", 0, 0)) == 0.0
    assert fold_constants(MetricBinary("*", 1, 0)) == 0.0
    assert fold_constants(MetricBinary("**", 0, 0)) == 1.0
    assert fold_constants(MetricBinary("-", 0, 0)) == 0.0
    div0 = MetricBinary("/", 1, 0)
    assert fold_constants(div0) is div0
    mod0 = MetricBinary("%", "kills", 0)
    assert fold_constants(mod0) is mod0
    pow_neg = MetricBinary("**", 0, -1)
    assert fold_constants(pow_neg) is pow_neg

    # 6) 链式化简 + 幂等
    assert fold_constants(MetricBinary("+", MetricBinary("-", "kills", "kills"), 1)) == 1.0
    assert fold_constants(MetricBinary("*", MetricBinary("+", "kills", 0), 1)) == "kills"
    assert fold_constants(MetricBinary("-", MetricBinary("+", "kills", 0), "kills")) == 0.0
    assert fold_constants(
        MetricBinary("+", MetricBinary("*", "kills", 0), MetricBinary("*", "steps", 0))
    ) == 0.0
    assert fold_constants(MetricBinary("/", MetricBinary("+", inner, 0), 1)) is inner
    assert fold_constants(MetricBinary("**", MetricBinary("+", "kills", 0), 1)) == "kills"
    once = fold_constants(
        MetricCompare(MetricBinary("*", "kills", 1), ">=", MetricBinary("+", "steps", 0))
    )
    assert once == MetricCompare("kills", ">=", "steps")
    assert fold_constants(once) is once
    assert normalize_filter(once) is once

    # 7) normalize_filter / check_filter_expr / describe_filter
    expr = MetricCompare(MetricBinary("+", "kills", 0), ">=", 1)
    assert normalize_filter(expr) == MetricCompare("kills", ">=", 1)
    assert check_filter_expr(expr) == MetricCompare("kills", ">=", 1)
    mapping = {
        "all": [
            MetricCompare(MetricBinary("*", "kills", 1), ">=", 1),
            MetricCompare(MetricBinary("-", "steps", "steps"), "<", 1),
        ]
    }
    assert normalize_filter(mapping) == MetricAll(
        (MetricCompare("kills", ">=", 1), MetricCompare(0.0, "<", 1))
    )
    assert describe_filter(expr) == "kills >= 1"
    assert describe_filter(mapping) == "kills >= 1 且 0.0 < 1"
    assert describe_filter(MetricCompare(MetricBinary("-", 0, "kills"), "<=", -2)) == "-kills <= -2"
    assert describe_filter(MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)) == "0.0 == 0"
    assert describe_filter(MetricCompare(MetricBinary("*", "kills", 0), ">", 0)) == "0.0 > 0"
    assert describe_filter(MetricCompare(MetricBinary("**", "kills", 0), "==", 1)) == "1.0 == 1"
    assert describe_filter(MetricCompare(MetricBinary("**", "kills", 1), ">=", 8)) == "kills >= 8"
    assert describe_filter(MetricCompare(MetricBinary("/", "kills", 1), "==", 9)) == "kills == 9"
    assert describe_filter(MetricCompare(MetricBinary("+", 0, "kills"), "==", 2)) == "kills == 2"
    assert describe_filter(MetricCompare(MetricBinary("*", 1, "kills"), "==", 2)) == "kills == 2"
    assert describe_filter(MetricCompare(MetricBinary("-", "kills", 0), "==", 2)) == "kills == 2"
    assert describe_filter(MetricNot(expr)) == "非(kills >= 1)"
    assert describe_filter(
        MetricAny((expr, MetricCompare(MetricBinary("*", "kills", 0), ">", 1)))
    ) == "kills >= 1 或 0.0 > 1"
    # 原始节点（不经归一）的描述不变
    assert _describe_arith(MetricBinary("+", "kills", 0)) == "(kills + 0)"
    assert _describe_arith(MetricBinary("*", "kills", 1)) == "(kills * 1)"

    # 8) 直接传算术节点：合法性校验先于折叠，报错文案用原式
    assert _val_err(lambda: normalize_filter(MetricBinary("+", "kills", 0))) == (
        "算术节点 (kills + 0) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricBinary("-", "kills", "kills"))) == (
        "算术节点 (kills - kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricBinary("*", 0, "kills"))) == (
        "算术节点 (0 * kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 9) MetricNeg / MetricCall：自身分支不动，内部子式照常化简
    assert fold_constants(MetricNeg(MetricBinary("+", "kills", 0))) == MetricNeg("kills")
    assert fold_constants(MetricNeg(MetricBinary("*", "kills", 1))) == MetricNeg("kills")
    assert repr(fold_constants(MetricNeg(MetricBinary("-", "kills", "kills")))) == "-0.0"
    assert fold_constants(MetricCall("abs", MetricBinary("-", "kills", "kills"))) == 0.0

    # 10) 聚合节点输入 / 权重边界
    agg_const = MetricAggregate("avg", MetricBinary("*", "kills", 0))
    assert fold_constants(agg_const) is agg_const
    assert fold_constants(MetricAggregate("avg", MetricBinary("+", "kills", 0))) == MetricAggregate(
        "avg", "kills"
    )
    assert fold_constants(MetricQuantile(MetricBinary("+", "kills", 0), 90)) == MetricQuantile(
        "kills", 90
    )
    assert fold_constants(
        MetricWeighted("wavg", "kills", MetricBinary("+", "steps", 0))
    ) == MetricWeighted("wavg", "kills", "steps")
    assert fold_constants(
        MetricWeighted("wavg", "kills", MetricBinary("*", "steps", 0))
    ) == MetricWeighted("wavg", "kills", 0.0)
    assert fold_constants(
        MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", 1))
    ) == MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    assert fold_constants(
        MetricGroupWeighted("wsum_by", ("g", "h"), "kills", MetricBinary("+", "steps", 0))
    ) == MetricGroupWeighted("wsum_by", ("g", "h"), "kills", "steps")
    assert fold_constants(
        MetricGroupWeightedQuantile(("g", "h"), "kills", MetricBinary("+", "steps", 0), 50)
    ) == MetricGroupWeightedQuantile(("g", "h"), "kills", "steps", 50)

    # 11) compute_aggregates / filter_by_metrics 自动受益
    pts = _group_points()
    got = compute_aggregates(
        MetricCompare(MetricAggregate("avg", MetricBinary("+", "kills", 0)), ">=", 0),
        pts,
        metric_getter=_synth_getter,
    )
    assert list(got) == [MetricAggregate("avg", "kills")]
    assert math.isclose(got[MetricAggregate("avg", "kills")], 35 / 6)
    g_raw = MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("+", "kills", 0))
    assert list(
        compute_aggregates(MetricCompare(g_raw, ">=", 0), pts, metric_getter=_synth_getter)
    ) == [MetricGroupAggregate("avg_by", ("g", "h"), "kills")]
    # 化简成常量：聚合输入保留原表达式 → 逐点乘 0 → 每组 0.0
    g_zero = _group_val(MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", 0)), pts)
    assert g_zero == {("X", 1): 0.0, ("X", 2): 0.0, ("Y", 1): 0.0, ("Y", 2): 0.0}
    # filter_by_metrics：化简后才求值
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", "kills", 1), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", 0, "kills"), "<=", -8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("**", "kills", 0), "==", 1)) == [
        "a", "b", "c", "d", "e", "f"
    ]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)) == [
        "a", "b", "c", "d", "e", "f"
    ]
    # 恒等保留求值期报错 vs 常量化吞掉求值期报错 vs 0 - x 仍求值
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("+", "bogus", 0), ">=", 1))
    ) == "未知指标 'bogus'"
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("*", "bogus", 1), ">=", 0))
    ) == "未知指标 'bogus'"
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", "bogus", 0), ">=", 0)) == [
        "a", "b", "c", "d", "e", "f"
    ]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", "bogus", "bogus"), "==", 0)) == [
        "a", "b", "c", "d", "e", "f"
    ]
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("-", 0, "bogus"), ">=", 0))
    ) == "未知指标 'bogus'"
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("/", "bogus", "bogus"), ">=", 0))
    ) == "未知指标 'bogus'"


def test_algebra_simplify_on_walkthrough_d_lmkd():
    """走查 JE：走查 D 2×2 `lmkd_whatif`（4 点）上代数化简的过滤 / 描述 / 空结果文案。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    p0 = (id(pts[0]),)
    getter = lambda p, m: p.summary[m]
    axes2 = (SOME, THRASH)

    # 1) 恒等：kills + 0 / kills * 1 / kills / 1 / kills ** 1 / kills - 0 / 0 + kills / 1 * kills → 仅 P0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("+", "kills", 0), ">=", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("*", "kills", 1), ">=", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("/", "kills", 1), "==", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("**", "kills", 1), ">=", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("-", "kills", 0), ">=", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("+", 0, "kills"), ">=", 1)).points) == p0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("*", 1, "kills"), ">=", 1)).points) == p0
    # 0 - kills < 0 → kills > 0 → 仅 P0
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("-", 0, "kills"), "<", 0)).points) == p0
    got = res.filter_grid(MetricCompare(MetricBinary("+", "kills", 0), ">=", 1))
    assert isinstance(got, WhatIfResult) and got is not res
    assert got.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert got.values("kills") == [1]
    assert got.values("backpressure_steps") == [0]

    # 2) 常量化：kills - kills / kills * 0 / backpressure_steps ** 0 → 常量条件全 4 点
    for where in (
        MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0),
        MetricCompare(MetricBinary("*", "kills", 0), "==", 0),
        MetricCompare(MetricBinary("*", 0, "backpressure_steps"), "==", 0),
        MetricCompare(MetricBinary("**", "backpressure_steps", 0), "==", 1),
        MetricCompare(MetricBinary("-", "backpressure_steps", "backpressure_steps"), "<=", 0),
    ):
        sub = res.filter_grid(where)
        assert _ids(sub.points) == all_ids
        assert sub.values("kills") == [1, 0, 0, 0]
        assert sub.values("reclaimed_file_kb") == [600, 600, 800, 800]
        assert sub.values("backpressure_steps") == [0, 0, 2, 2]
        assert sub.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 3) all / any / not + 描述
    cond_i = MetricCompare(MetricBinary("+", "kills", 0), ">=", 1)
    cond_z = MetricCompare(MetricBinary("*", "backpressure_steps", 1), "<", 2)
    assert _ids(res.filter_grid(MetricAll((cond_i, cond_z))).points) == p0
    assert _ids(
        res.filter_grid(
            MetricAny(
                (
                    cond_i,
                    MetricCompare(MetricBinary("-", "backpressure_steps", "backpressure_steps"), "==", 0),
                )
            )
        ).points
    ) == all_ids
    assert _ids(res.filter_grid(MetricNot(cond_i)).points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert describe_filter(cond_i) == "kills >= 1"
    assert describe_filter(MetricCompare(MetricBinary("-", 0, "kills"), ">=", 0)) == "-kills >= 0"
    assert describe_filter(
        MetricCompare(MetricBinary("*", "backpressure_steps", 0), ">", 0)
    ) == "0.0 > 0"
    assert describe_filter(MetricNot(cond_i)) == "非(kills >= 1)"

    # 4) 空结果文案回显化简后的条件
    assert _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("*", "kills", 0), ">=", 1))) == (
        "按指标条件 0.0 >= 1 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("**", "kills", 0), "==", 0))) == (
        "按指标条件 1.0 == 0 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("+", "kills", 0), ">=", 2))) == (
        "按指标条件 kills >= 2 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 5) 同值不同对象消去（组合节点）：avg_by((SOME, THRASH), kills) - 自身 == 0 → 全 4 点
    node_avg = MetricGroupAggregate("avg_by", axes2, "kills")
    sel_cancel = MetricCompare(
        MetricBinary("-", node_avg, MetricGroupAggregate("avg_by", axes2, "kills")), "==", 0
    )
    assert _ids(res.filter_grid(sel_cancel).points) == all_ids
    assert _ids(res.filter_grid(MetricCompare("kills", ">=", MetricBinary("+", node_avg, 0))).points) == all_ids

    # 6) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]


def test_algebra_simplify_on_walkthrough_o_and_p_memcg():
    """走查 JF：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上代数化简（含聚合输入 / 丢弃求值边界）。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)
    axes_o = (BG_HIGH, ZRAM)

    # 1) 恒等：- 0 / * 1 / / 1 / ** 1 / 0 + free_kb ≥ 3200 → O3 / O5
    for where in (
        MetricCompare(MetricBinary("-", "free_kb", 0), ">=", 3_200),
        MetricCompare(MetricBinary("*", "free_kb", 1), ">=", 3_200),
        MetricCompare(MetricBinary("/", "free_kb", 1), ">=", 3_200),
        MetricCompare(MetricBinary("**", "free_kb", 1), ">=", 3_200),
        MetricCompare(MetricBinary("+", 0, "free_kb"), ">=", 3_200),
    ):
        got = og.filter_grid(where)
        assert isinstance(got, MemcgWhatIfResult) and got is not og
        assert _ids(got.points) == (id(opt[3]), id(opt[5]))
        assert got.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert got.values("free_kb") == [3_350, 3_200]
    same = og.filter_grid(MetricCompare(MetricBinary("-", "free_kb", 0), ">=", MetricBinary("+", "free_kb", 0)))
    assert _ids(same.points) == all_o
    assert same.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert same.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # 2) 嵌套链式：((free_kb - 2700) + 0) / 1 >= 400 → O3 (650) / O5 (500)
    expr_o = MetricBinary("/", MetricBinary("+", MetricBinary("-", "free_kb", 2_700), 0), 1)
    assert _ids(og.filter_grid(MetricCompare(expr_o, ">=", 400)).points) == (id(opt[3]), id(opt[5]))
    assert describe_filter(MetricCompare(expr_o, ">=", 400)) == "(free_kb - 2700) >= 400"

    # 3) 常量化全 6 点 + 0 - free_kb ≤ -3200 → O3 / O5
    for where in (
        MetricCompare(MetricBinary("-", "free_kb", "free_kb"), "==", 0),
        MetricCompare(MetricBinary("*", "free_kb", 0), "==", 0),
        MetricCompare(MetricBinary("**", "free_kb", 0), "==", 1),
    ):
        sub = og.filter_grid(where)
        assert _ids(sub.points) == all_o
        assert sub.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    neg_o = og.filter_grid(MetricCompare(MetricBinary("-", 0, "free_kb"), "<=", -3_200))
    assert _ids(neg_o.points) == (id(opt[3]), id(opt[5]))
    assert neg_o.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert neg_o.values("free_kb") == [3_350, 3_200]

    # 4) 聚合输入化简：avg_by((BG_HIGH, ZRAM), free_kb + 0) → avg_by((BG_HIGH, ZRAM), free_kb)
    raw_agg = MetricGroupAggregate("avg_by", axes_o, MetricBinary("+", "free_kb", 0))
    simp_agg = MetricGroupAggregate("avg_by", axes_o, "free_kb")
    assert fold_constants(raw_agg) == simp_agg
    ge = og.filter_grid(MetricCompare(raw_agg, ">=", 3_200))
    assert _ids(ge.points) == (id(opt[3]), id(opt[5]))
    assert ge.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert ge.values("free_kb") == [3_350, 3_200]
    assert _ids(
        og.filter_grid(MetricCompare("free_kb", ">=", MetricBinary("+", raw_agg, 0))).points
    ) == all_o

    # 5) 常量化吞掉聚合求值：avg_by(..., bogus) * 0 >= 0 → 0.0 >= 0 全 6 点（不再报未知指标）
    swallow = og.filter_grid(
        MetricCompare(MetricBinary("*", MetricGroupAggregate("avg_by", axes_o, "bogus"), 0), ">=", 0)
    )
    assert _ids(swallow.points) == all_o
    # 恒等保留聚合求值：avg_by(..., bogus) * 1 仍报未知指标
    assert _val_err(
        lambda: og.filter_grid(
            MetricCompare(MetricBinary("*", MetricGroupAggregate("avg_by", axes_o, "bogus"), 1), ">=", 0)
        )
    ) == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"

    # 6) 原网格不变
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
    axes_p = (APP_MAX, CR)

    sub_p = pg.filter_grid(MetricCompare(MetricBinary("+", "free_kb", 0), ">=", 3_375))
    assert isinstance(sub_p, MemcgWhatIfResult) and sub_p is not pg
    assert _ids(sub_p.points) == (id(ppt[1]), id(ppt[2]), id(ppt[3]), id(ppt[5]))
    assert sub_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert sub_p.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    hi_p = pg.filter_grid(MetricCompare(MetricBinary("*", "free_kb", 1), ">=", 3_450))
    assert _ids(hi_p.points) == (id(ppt[2]), id(ppt[3]))
    assert hi_p.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert hi_p.values("free_kb") == [3_450, 3_475]
    # 0 - free_kb <= -3450 → free_kb >= 3450 → P2 / P3
    assert _ids(
        pg.filter_grid(MetricCompare(MetricBinary("-", 0, "free_kb"), "<=", -3_450)).points
    ) == (id(ppt[2]), id(ppt[3]))
    assert _ids(
        pg.filter_grid(MetricCompare(MetricBinary("-", "free_kb", 0), "==", MetricBinary("+", "free_kb", 0))).points
    ) == all_p
    assert _ids(pg.filter_grid(MetricCompare(MetricBinary("**", "free_kb", 0), "==", 1)).points) == all_p

    # first_oom_kill_step 有 None：恒等删掉 + 0 后照旧报 None 错；常量化 * 0 丢弃操作数 → 全 6 点
    assert _val_err(
        lambda: pg.filter_grid(MetricCompare(MetricBinary("+", "first_oom_kill_step", 0), "==", 3))
    ) == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    assert _ids(
        pg.filter_grid(MetricCompare(MetricBinary("*", "first_oom_kill_step", 0), "==", 0)).points
    ) == all_p
    # 聚合输入在 P 上同样化简：avg_by((APP_MAX, CR), free_kb * 1) >= 3375 → P1 / P2 / P3 / P5
    raw_p = MetricGroupAggregate("avg_by", axes_p, MetricBinary("*", "free_kb", 1))
    assert fold_constants(raw_p) == MetricGroupAggregate("avg_by", axes_p, "free_kb")
    mid_p = pg.filter_grid(MetricCompare(raw_p, ">=", 3_375))
    assert _ids(mid_p.points) == (id(ppt[1]), id(ppt[2]), id(ppt[3]), id(ppt[5]))
    assert mid_p.values("free_kb") == [3_375, 3_450, 3_475, 3_375]

    # 7) 原网格不变
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_algebra_simplify_on_cost_benefit_reports():
    """走查 JG：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上代数化简。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    axes_g = (SOME, SWAP_COST_CB)

    # 1) 恒等：peak_some + 0 / * 1 / / 1 / ** 1 ≧ 30 → 行 2 / 3
    for where in (
        MetricCompare(MetricBinary("+", "peak_some", 0), ">=", 30),
        MetricCompare(MetricBinary("*", "peak_some", 1), ">=", 30),
        MetricCompare(MetricBinary("/", "peak_some", 1), ">=", 30),
        MetricCompare(MetricBinary("**", "peak_some", 1), ">=", 30),
    ):
        got = cb.filter_grid(where)
        assert isinstance(got, CostBenefitReport) and got is not cb
        assert _ids(got.rows) == (id(r2), id(r3))
        assert _ids(got.grid.points) == (id(g2), id(g3))
        assert got.some_thresholds == (20.0,)
        assert got.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in got.rows] == [30.0, 33.0]

    # 2) 0 - peak_some <= -30 → peak_some >= 30 → 行 2 / 3
    neg = cb.filter_grid(MetricCompare(MetricBinary("-", 0, "peak_some"), "<=", -30))
    assert _ids(neg.rows) == (id(r2), id(r3))
    assert describe_filter(MetricCompare(MetricBinary("-", 0, "peak_some"), "<=", -30)) == "-peak_some <= -30"

    # 3) 常量化全 4 行
    for where in (
        MetricCompare(MetricBinary("-", "peak_some", "peak_some"), "==", 0),
        MetricCompare(MetricBinary("*", "peak_some", 0), "==", 0),
        MetricCompare(MetricBinary("**", "peak_some", 0), "==", 1),
    ):
        allg = cb.filter_grid(where)
        assert _ids(allg.rows) == all_cb
        assert allg.some_thresholds == (6.0, 20.0)
        assert allg.swap_cost_some_per_mb == (0.0, 2.56)

    # 4) 空结果文案 + 聚合输入化简（peak_some * 1 → peak_some，>= 30 → 行 2 / 3）
    assert _val_err(lambda: cb.filter_grid(MetricCompare(MetricBinary("*", "peak_some", 0), ">=", 1))) == (
        "按指标条件 0.0 >= 1 过滤后没有任何行（当前报告共 4 行）"
    )
    g1_avg = MetricGroupAggregate("avg_by", axes_g, MetricBinary("*", "peak_some", 1))
    assert fold_constants(g1_avg) == MetricGroupAggregate("avg_by", axes_g, "peak_some")
    hi = cb.filter_grid(MetricCompare(g1_avg, ">=", 30))
    assert _ids(hi.rows) == (id(r2), id(r3))
    assert hi.some_thresholds == (20.0,)
    assert hi.swap_cost_some_per_mb == (0.0, 2.56)

    # 5) 原报告不变
    assert len(cb) == 4 and _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)

    # ---- 走查 Q ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0]
    assert [r.total_reclaimed_kb for r in mq.rows] == [0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800]
    R = mq.rows
    GP = mq.grid.points
    all_q = tuple(id(r) for r in R)
    axes_q = (BG_HIGH, ZRAM)

    # 1) compress_ms + 0 / * 1 / / 1 / ** 1 / - 0 > 0 → 行 7 / 11
    for where in (
        MetricCompare(MetricBinary("+", "compress_ms", 0), ">", 0),
        MetricCompare(MetricBinary("*", "compress_ms", 1), ">", 0),
        MetricCompare(MetricBinary("/", "compress_ms", 1), ">", 0),
        MetricCompare(MetricBinary("**", "compress_ms", 1), ">", 0),
        MetricCompare(MetricBinary("-", "compress_ms", 0), ">", 0),
    ):
        got = mq.filter_grid(where)
        assert isinstance(got, MemcgCostBenefitReport) and got is not mq
        assert _ids(got.rows) == (id(R[7]), id(R[11]))
        assert _ids(got.grid.points) == (id(GP[7]), id(GP[11]))
        assert got.high_kb == (1_000, 1_600)
        assert got.zram_limit_kb == (1_000,)
        assert got.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in got.rows] == [4.5, 3.0]

    # 2) 0 - compress_ms <= -3.0 → compress_ms >= 3.0 → 行 7 / 11
    assert _ids(
        mq.filter_grid(MetricCompare(MetricBinary("-", 0, "compress_ms"), "<=", -3.0)).rows
    ) == (id(R[7]), id(R[11]))

    # 3) 恒等阈值过滤 total_reclaimed_kb * 1 >= 1100 → 行 6 / 7
    reclaimed = mq.filter_grid(MetricCompare(MetricBinary("*", "total_reclaimed_kb", 1), ">=", 1_100))
    assert _ids(reclaimed.rows) == (id(R[6]), id(R[7]))
    assert _ids(reclaimed.grid.points) == (id(GP[6]), id(GP[7]))
    assert reclaimed.high_kb == (1_000,)
    assert reclaimed.zram_limit_kb == (1_000,)
    assert reclaimed.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in reclaimed.rows] == [1_100, 1_100]

    # 4) 常量化全 12 行
    for where in (
        MetricCompare(MetricBinary("-", "compress_ms", "compress_ms"), "==", 0),
        MetricCompare(MetricBinary("*", "compress_ms", 0), "==", 0),
        MetricCompare(MetricBinary("**", "total_reclaimed_kb", 0), "==", 1),
    ):
        allq = mq.filter_grid(where)
        assert _ids(allq.rows) == all_q
        assert allq.high_kb == (0, 1_000, 1_600)
        assert allq.zram_limit_kb == (0, 1_000)
        assert allq.compress_ms_per_mb == (0.0, 5.12)

    # 5) 聚合输入化简：avg_by((BG_HIGH, ZRAM), compress_ms + 0) → avg_by((BG_HIGH, ZRAM), compress_ms)
    #    (1000, 1000) 组均值 = (0.0 + 4.5) / 2 = 2.25 ≥ 2.25 → 行 6 / 7
    q_avg_raw = MetricGroupAggregate("avg_by", axes_q, MetricBinary("+", "compress_ms", 0))
    assert fold_constants(q_avg_raw) == MetricGroupAggregate("avg_by", axes_q, "compress_ms")
    got_avg = mq.filter_grid(MetricCompare(q_avg_raw, ">=", 2.25))
    assert _ids(got_avg.rows) == (id(R[6]), id(R[7]))
    assert _ids(got_avg.grid.points) == (id(GP[6]), id(GP[7]))
    assert got_avg.high_kb == (1_000,)
    assert got_avg.zram_limit_kb == (1_000,)
    assert got_avg.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in got_avg.rows] == [0.0, 4.5]

    # 6) 空结果文案 + 原报告不变
    assert _val_err(lambda: mq.filter_grid(MetricCompare(MetricBinary("*", "compress_ms", 0), ">=", 1))) == (
        "按指标条件 0.0 >= 1 过滤后没有任何行（当前报告共 12 行）"
    )
    assert len(mq) == 12 and _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_algebra_simplify_on_global_whatif_and_report():
    """走查 JH：整机联动 CP 2×2 子网格与 DI 3 行报告上代数化简（含 criteria 子集、链式重算）。"""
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
    axes_cp = (MIN_ADJ, TIMEOUT)

    # 1) 恒等：lmkd_kills * 1 >= 2 → 点 0 / 1
    hi = res.filter_grid(MetricCompare(MetricBinary("*", "lmkd_kills", 1), ">=", 2))
    assert isinstance(hi, MemcgGlobalWhatIfResult) and hi is not res
    assert _ids(hi.points) == (id(pts[0]), id(pts[1]))
    assert hi.axis_names == res.axis_names
    assert hi.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert hi.values("lmkd_kills") == [2, 2]
    assert hi.values("lmkd_blocked_steps") == [0, 2]

    # 2) lmkd_blocked_steps + 0 >= 3 → 点 2 / 3
    blk = res.filter_grid(MetricCompare(MetricBinary("+", "lmkd_blocked_steps", 0), ">=", 3))
    assert _ids(blk.points) == (id(pts[2]), id(pts[3]))
    assert blk.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blk) == [(850, 0), (850, 1000)]
    assert blk.values("lmkd_blocked_steps") == [3, 3]

    # 3) 0 - lmkd_blocked_steps <= -3 → 点 2 / 3
    neg = res.filter_grid(MetricCompare(MetricBinary("-", 0, "lmkd_blocked_steps"), "<=", -3))
    assert _ids(neg.points) == (id(pts[2]), id(pts[3]))
    assert neg.values("lmkd_blocked_steps") == [3, 3]

    # 4) 常量化全 4 点 + 恒等同值比较
    assert _ids(
        res.filter_grid(MetricCompare(MetricBinary("-", "lmkd_blocked_steps", "lmkd_blocked_steps"), "==", 0)).points
    ) == all_ids
    assert _ids(res.filter_grid(MetricCompare(MetricBinary("**", "lmkd_kills", 1), ">=", 1)).points) == all_ids
    assert _ids(
        res.filter_grid(
            MetricCompare(MetricBinary("-", "lmkd_kills", 0), "==", MetricBinary("+", "lmkd_kills", 0))
        ).points
    ) == all_ids

    # 5) criteria 子集 {TIMEOUT: 1000}：blocked * 1 >= 3 → 仅点 3
    sub = res.filter_grid(MetricCompare(MetricBinary("*", "lmkd_blocked_steps", 1), ">=", 3), criteria={TIMEOUT: 1000})
    assert isinstance(sub, MemcgGlobalWhatIfResult) and sub is not res
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(850, 1000)]
    assert sub.values("lmkd_blocked_steps") == [3]

    # 6) 聚合输入化简：avg_by((MIN_ADJ, TIMEOUT), lmkd_blocked_steps + 0) >= 3 → 点 2 / 3
    raw_cp = MetricGroupAggregate("avg_by", axes_cp, MetricBinary("+", "lmkd_blocked_steps", 0))
    assert fold_constants(raw_cp) == MetricGroupAggregate("avg_by", axes_cp, "lmkd_blocked_steps")
    ge3 = res.filter_grid(MetricCompare(raw_cp, ">=", 3))
    assert _ids(ge3.points) == (id(pts[2]), id(pts[3]))
    assert ge3.values("lmkd_blocked_steps") == [3, 3]

    # 7) 空结果文案 + 原网格不变
    assert _val_err(lambda: res.filter_grid(MetricCompare(MetricBinary("*", "lmkd_kills", 0), ">=", 1))) == (
        "按指标条件 0.0 >= 1 过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert len(res) == 4 and _ids(res.points) == all_ids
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
    axes_di = (LOW, PROTECT)

    # 1) lmkd_blocked_steps + 0 >= 2 → 行 1 / 2
    got_blk = rep.filter_grid(MetricCompare(MetricBinary("+", "lmkd_blocked_steps", 0), ">=", 2))
    assert isinstance(got_blk, MemcgGlobalCostBenefitReport) and got_blk is not rep
    assert _ids(got_blk.rows) == (id(R[1]), id(R[2]))
    assert _ids(got_blk.grid.points) == (id(GP[1]), id(GP[2]))
    assert got_blk.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert got_blk.low_kb == (500,)
    assert got_blk.protect_low == (True,)
    assert [r.lmkd_blocked_steps for r in got_blk.rows] == [2, 3]

    # 2) lmkd_kills * 1 >= 2 → 行 0 / 1
    got_k = rep.filter_grid(MetricCompare(MetricBinary("*", "lmkd_kills", 1), ">=", 2))
    assert _ids(got_k.rows) == (id(R[0]), id(R[1]))
    assert _ids(got_k.grid.points) == (id(GP[0]), id(GP[1]))
    assert got_k.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_kills for r in got_k.rows] == [2, 2]

    # 3) 0 - lmkd_blocked_steps <= -3 → 仅行 2
    got_neg = rep.filter_grid(MetricCompare(MetricBinary("-", 0, "lmkd_blocked_steps"), "<=", -3))
    assert _ids(got_neg.rows) == (id(R[2]),)
    assert got_neg.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in got_neg.rows] == [3]

    # 4) 常量化全 3 行
    got_all = rep.filter_grid(MetricCompare(MetricBinary("-", "lmkd_kills", "lmkd_kills"), "==", 0))
    assert _ids(got_all.rows) == all_rows
    assert got_all.lmkd_kill_timeout_ms == (0, 1_000, 2_000)

    # 5) 聚合输入化简 + 链式：块内 3 行同属 (500, True) 一组 → 均值 5/3 < 2，
    #    聚合值本身 >= 2 为空（空结果文案回显化简后的输入 blocked * 1 → blocked）；
    #    blocked >= avg_by((LOW, PROTECT), blocked * 1) → 行 1 / 2（2 / 3 ≥ 5/3，行 0 的 0 被滤掉）
    raw_di = MetricGroupAggregate("avg_by", axes_di, MetricBinary("*", "lmkd_blocked_steps", 1))
    assert fold_constants(raw_di) == MetricGroupAggregate("avg_by", axes_di, "lmkd_blocked_steps")
    assert describe_filter(MetricCompare(raw_di, ">=", 2)) == (
        "avg_by((link.low_kb, link.protect_low), lmkd_blocked_steps) >= 2"
    )
    assert _val_err(lambda: rep.filter_grid(MetricCompare(raw_di, ">=", 2))) == (
        "按指标条件 avg_by((link.low_kb, link.protect_low), lmkd_blocked_steps) >= 2 过滤后没有任何行（当前子报告共 3 行）"
    )
    ge_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", raw_di))
    assert len(ge_rep) == 2
    assert _ids(ge_rep.rows) == (id(R[1]), id(R[2]))
    assert ge_rep.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in ge_rep.rows] == [2, 3]
    # 链式：子报告行 1 / 2 上 blocked 组均值 = 2.5 → > (avg + 0) 仅 R2
    chained = ge_rep.filter_grid(
        MetricCompare(
            "lmkd_blocked_steps",
            ">",
            MetricBinary("+", MetricGroupAggregate("avg_by", axes_di, "lmkd_blocked_steps"), 0),
        )
    )
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in chained.rows] == [3]

    # 6) 空结果文案 + 原报告不变
    assert _val_err(lambda: rep.filter_grid(MetricCompare(MetricBinary("*", "lmkd_kills", 0), ">=", 1))) == (
        "按指标条件 0.0 >= 1 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert len(rep) == 3 and _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]


def test_algebra_simplify_edges_and_custom_axis_getter():
    """走查 JI：合成 6 点表 / 报错点表 / 自定义 axis_getter / 多轴分组上的化简边界与分组加权权重化简。"""
    pts = _group_points()
    names_all = ["a", "b", "c", "d", "e", "f"]

    # 1) 纯层过滤：12 条规则在 6 点表（kills [5, 8, 9, 4, 7, 2]）上的结果
    assert _pure_ids(pts, MetricCompare(MetricBinary("+", "kills", 0), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", "kills", 1), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("/", "kills", 1), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("**", "kills", 1), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", "kills", 0), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("+", 0, "kills"), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", 1, "kills"), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", 0, "kills"), ">=", -5)) == ["a", "d", "f"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", 0, "kills"), "<", -5)) == ["b", "c", "e"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)) == names_all
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", "steps", 0), "==", 0)) == names_all
    assert _pure_ids(pts, MetricCompare(MetricBinary("**", "kills", 0), "==", 1)) == names_all
    assert _pure_ids(pts, MetricCompare(MetricBinary("-", "kills", "kills"), ">=", 0)) == names_all

    # 2) 多轴分组输入化简 + 常量输入保留原表达式
    raw_multi = MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("+", "kills", 0))
    simp_multi = MetricGroupAggregate("avg_by", ("g", "h"), "kills")
    assert fold_constants(raw_multi) == simp_multi
    assert _group_val(simp_multi, pts) == {("X", 1): 6.0, ("X", 2): 8.0, ("Y", 1): 5.5, ("Y", 2): 4.0}
    assert _pure_ids(pts, MetricCompare("kills", ">=", raw_multi)) == ["b", "c", "d", "e"]
    assert _pure_ids(pts, MetricCompare("kills", ">", raw_multi)) == ["c", "e"]
    zero_multi = MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", 0))
    assert fold_constants(zero_multi) is zero_multi
    assert _group_val(zero_multi, pts) == {("X", 1): 0.0, ("X", 2): 0.0, ("Y", 1): 0.0, ("Y", 2): 0.0}

    # 3) 分组加权聚合权重化简：wsum_by((g, h), kills, steps + 0) → 权重 steps
    raw_w = MetricGroupWeighted("wsum_by", ("g", "h"), "kills", MetricBinary("+", "steps", 0))
    simp_w = MetricGroupWeighted("wsum_by", ("g", "h"), "kills", "steps")
    assert fold_constants(raw_w) == simp_w
    assert _group_val(simp_w, pts) == {("X", 1): 17.0, ("X", 2): 40.0, ("Y", 1): 24.0, ("Y", 2): 16.0}
    got_raw = compute_aggregates(MetricCompare(raw_w, ">=", 0), pts, metric_getter=_synth_getter)
    assert list(got_raw) == [simp_w]
    assert got_raw[simp_w] == {("X", 1): 17.0, ("X", 2): 40.0, ("Y", 1): 24.0, ("Y", 2): 16.0}
    # 权重常量化：wavg_by((g, h), kills, steps * 0) → 权重 0.0 → 每组权重和为 0 报错
    zero_w = MetricGroupWeighted("wavg_by", ("g", "h"), "kills", MetricBinary("*", "steps", 0))
    assert fold_constants(zero_w) == MetricGroupWeighted("wavg_by", ("g", "h"), "kills", 0.0)
    assert _val_err(
        lambda: compute_aggregates(MetricCompare(zero_w, ">=", 0), pts, metric_getter=_synth_getter)
    ) == "分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均"

    # 4) 自定义 axis_getter（无 params 点表 _flat_axis_points：p1(X,1,5) p2(X,1,7) p3(X,2,4) p4(Y,1,9) p5(Y,1,3)）
    flat = _flat_axis_points()
    flat_axis = lambda p, name: p.summary[name]
    assert _group_val(simp_multi, flat, axis_getter=flat_axis) == {
        ("X", 1): 6.0, ("X", 2): 4.0, ("Y", 1): 6.0,
    }
    folded_flat = fold_constants(MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", 1)))
    assert folded_flat == simp_multi
    assert _group_val(folded_flat, flat, axis_getter=flat_axis) == {
        ("X", 1): 6.0, ("X", 2): 4.0, ("Y", 1): 6.0,
    }

    # 5) 报错边界（_multi_edge_points：kills 在 nil1 / nil2 / one2 为 None）
    edge = _multi_edge_points()
    edge_all = ["ok1", "ok2", "nil1", "nil2", "one1", "one2"]
    # 恒等保留求值：kills + 0 仍会撞到 None
    assert _val_err(lambda: _pure_ids(edge, MetricCompare(MetricBinary("+", "kills", 0), ">=", 2))) == (
        "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    # 0 - kills 改写仍对 x 求值 → 同样撞到 None
    assert _val_err(lambda: _pure_ids(edge, MetricCompare(MetricBinary("-", 0, "kills"), "<=", -2))) == (
        "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    # 常量化丢弃操作数：kills * 0 / kills - kills / kills ** 0 不再求值，全 6 点通过
    assert _pure_ids(edge, MetricCompare(MetricBinary("*", "kills", 0), "==", 0)) == edge_all
    assert _pure_ids(edge, MetricCompare(MetricBinary("-", "kills", "kills"), "==", 0)) == edge_all
    assert _pure_ids(edge, MetricCompare(MetricBinary("**", "kills", 0), "==", 1)) == edge_all
    # x / x 不化简 → 仍对 bogus 求值报未知指标；x * 1 / x + 0 恒等也保留未知指标报错
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("/", "bogus", "bogus"), ">=", 0))
    ) == "未知指标 'bogus'"
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("*", "bogus", 1), ">=", 0))
    ) == "未知指标 'bogus'"
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("+", "bogus", 0), ">=", 0))
    ) == "未知指标 'bogus'"
