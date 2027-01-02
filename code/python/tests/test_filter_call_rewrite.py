"""含指标名代数化简（第三期：标量函数跨函数改写 + 整数值吸收；7.63；knowledge/04 第 4.48 节）。

7.62 报告 §6 遗留「含指标名代数化简剩余边界」里「跨函数改写（如 `abs(-x) → abs(x)`）不做」在 7.63 补上（`memcg_global_filter._simplify_call`
6 → 18 条，新增 12 条）：

- 整数值吸收 10 条（`abs(abs(x)) → abs(x)` + `round` / `floor` / `ceil` 九种互套 → 内层调用原对象 `is`；`abs` 不在整数值函数集合里，
  `abs(floor(x))` / `floor(abs(x))` 不吸收）；
- 负号外提 / 偶函数 4 条：`abs(MetricNeg(x)) → abs(x)`、`round(-x) → -round(x)`（银行家舍入对称）、`floor(-x) → -ceil(x)`、`ceil(-x) → -floor(x)`；
- 同负号改极大 / 极小 2 条：`min(-a, -b) → -max(a, b)`、`max(-a, -b) → -min(a, b)`（同参 `min(x, x)` / `max(x, x)` 先命中）；
- 改写出的新调用经 `_fold_operand` 再归一到不动点（`fold_constants` / `normalize_filter` 幂等、`is` 稳定）；全部实参为数值常量仍常量求值优先
  （`floor(-2.5)` → `-3.0`、`ceil(-2.5)` → `-2.0`、`min(-2, -5)` → `-5.0`）；改写仍对实参照旧求值、`None` 报错文案不变；
- 有意不做（反例固化）：`sqrt(-x)` / `clamp(-x, lo, hi)`、只有一侧带负号的 `min(-a, b)` / `max(b, -a)`、`abs(floor(x))` / `floor(abs(x))`、
  `sqrt(sqrt(x))`、`MetricCompare` 两侧常量布尔化、CSE；
- 归一（`normalize_filter`）/ 描述（`describe_filter`）/ `fold_constants` / `filter_by_metrics` / `compute_aggregates` 与六个 `filter_grid`
  一行不改即受益；顶层直接传算术节点时合法性校验仍先于折叠（报错文案用原式描述）；直接构造未折叠节点描述不变；
  聚合输入化简成 `MetricCall("abs", ...)` / `MetricNeg(MetricCall(...))` 被采纳，权重走 `_fold_operand`。

走查 JP ~ JU（对应 knowledge/04 4.48.1）。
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
    _describe_arith,
    _simplify_call,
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
# 真实网格 / 报告夹具（与 test_filter_negate_call_simplify 同口径）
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
# 7.63：含指标名的代数化简（第三期：标量函数跨函数改写 + 整数值吸收）
# ---------------------------------------------------------------------------


def test_call_rewrite_pure_layer():
    """走查 JP：纯层 —— 整数值吸收 10 条 / 负号外提 4 条 / 同负号改极值 2 条 / 不做清单反例 / 常量优先 / 归一描述校验 / 幂等 / 聚合输入与权重 / filter_by_metrics。"""
    inner = MetricBinary("+", "kills", "steps")

    # 1) 整数值吸收 10 条：abs(abs(x)) 与 round / floor / ceil 九种互套 → 内层调用原对象（is）
    abs_kills = MetricCall("abs", "kills")
    assert _simplify_call("abs", (abs_kills,)) is abs_kills
    for outer in ("round", "floor", "ceil"):
        for inner_name in ("round", "floor", "ceil"):
            step = MetricCall(inner_name, "kills")
            assert _simplify_call(outer, (step,)) is step
            assert fold_constants(MetricCall(outer, step)) is step
    # abs 不在整数值函数集合里：abs 与三个整数函数之间不吸收
    assert _simplify_call("abs", (MetricCall("floor", "kills"),)) is None
    assert _simplify_call("floor", (MetricCall("abs", "kills"),)) is None
    assert _simplify_call("round", (MetricCall("abs", "kills"),)) is None
    assert _simplify_call("ceil", (MetricCall("abs", "kills"),)) is None
    assert fold_constants(MetricCall("round", inner)) == MetricCall("round", inner)

    # 2) 负号外提 / 偶函数 4 条
    assert _simplify_call("abs", (MetricNeg("kills"),)) == MetricCall("abs", "kills")
    assert _simplify_call("round", (MetricNeg("kills"),)) == MetricNeg(MetricCall("round", "kills"))
    assert _simplify_call("floor", (MetricNeg("kills"),)) == MetricNeg(MetricCall("ceil", "kills"))
    assert _simplify_call("ceil", (MetricNeg("kills"),)) == MetricNeg(MetricCall("floor", "kills"))
    abs_neg = fold_constants(MetricCall("abs", MetricNeg("kills")))
    assert abs_neg == MetricCall("abs", "kills")
    assert _describe_arith(abs_neg) == "abs(kills)"
    round_neg = fold_constants(MetricCall("round", MetricNeg("kills")))
    assert round_neg == MetricNeg(MetricCall("round", "kills"))
    assert _describe_arith(round_neg) == "-round(kills)"
    floor_neg = fold_constants(MetricCall("floor", MetricNeg("kills")))
    assert floor_neg == MetricNeg(MetricCall("ceil", "kills"))
    assert _describe_arith(floor_neg) == "-ceil(kills)"
    ceil_neg = fold_constants(MetricCall("ceil", MetricNeg("kills")))
    assert ceil_neg == MetricNeg(MetricCall("floor", "kills"))
    assert _describe_arith(ceil_neg) == "-floor(kills)"
    # 内层是乘除 -1 改写出来的 MetricNeg 同样命中
    assert fold_constants(MetricCall("abs", MetricBinary("*", "kills", -1))) == MetricCall("abs", "kills")
    assert fold_constants(MetricCall("floor", MetricBinary("/", "kills", -1))) == MetricNeg(
        MetricCall("ceil", "kills")
    )
    assert fold_constants(MetricCall("round", MetricNeg(inner))) == MetricNeg(
        MetricCall("round", inner)
    )

    # 3) 同负号改极值 2 条（同参消去先命中）
    assert _simplify_call("min", (MetricNeg("kills"), MetricNeg("steps"))) == MetricNeg(
        MetricCall("max", "kills", "steps")
    )
    assert _simplify_call("max", (MetricNeg("kills"), MetricNeg("steps"))) == MetricNeg(
        MetricCall("min", "kills", "steps")
    )
    assert _simplify_call("min", (MetricNeg("kills"), MetricNeg("kills"))) == MetricNeg("kills")
    assert _simplify_call("max", (MetricNeg("kills"), MetricNeg("kills"))) == MetricNeg("kills")
    assert _simplify_call("min", (MetricNeg("kills"), "steps")) is None
    assert _simplify_call("max", ("steps", MetricNeg("kills"))) is None
    both_neg_min = fold_constants(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")))
    assert both_neg_min == MetricNeg(MetricCall("max", "kills", "steps"))
    assert _describe_arith(both_neg_min) == "-max(kills, steps)"
    both_neg_max = fold_constants(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")))
    assert both_neg_max == MetricNeg(MetricCall("min", "kills", "steps"))
    assert _describe_arith(both_neg_max) == "-min(kills, steps)"

    # 4) 组合链 + 幂等
    assert fold_constants(MetricCall("abs", MetricCall("round", MetricNeg("kills")))) == MetricCall(
        "abs", MetricCall("round", "kills")
    )
    assert fold_constants(
        MetricCall("abs", MetricCall("min", MetricNeg("kills"), MetricNeg("steps")))
    ) == MetricCall("abs", MetricCall("max", "kills", "steps"))
    floor_of_min = fold_constants(
        MetricCall("floor", MetricCall("min", MetricNeg("kills"), MetricNeg("steps")))
    )
    assert floor_of_min == MetricNeg(MetricCall("ceil", MetricCall("max", "kills", "steps")))
    assert _describe_arith(floor_of_min) == "-ceil(max(kills, steps))"
    assert fold_constants(
        MetricCall("round", MetricCall("floor", MetricCall("ceil", MetricCall("floor", "kills"))))
    ) == MetricCall("floor", "kills")
    once = fold_constants(
        MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    )
    assert once == MetricCompare(MetricNeg(MetricCall("max", "kills", "steps")), "<=", -8)
    assert fold_constants(once) is once
    assert normalize_filter(once) is once

    # 5) 有意不做（反例固化）：同一对象（is）返回
    for node in (
        MetricCall("sqrt", MetricNeg("kills")),
        MetricCall("clamp", MetricNeg("kills"), -5, 5),
        MetricCall("abs", MetricCall("floor", "kills")),
        MetricCall("floor", MetricCall("abs", "steps")),
        MetricCall("sqrt", MetricCall("sqrt", "kills")),
        MetricCall("abs", MetricCall("sqrt", "kills")),
        MetricCall("round", MetricCall("abs", "kills")),
        MetricCall("min", MetricNeg("kills"), "steps"),
        MetricCall("max", "steps", MetricNeg("kills")),
        MetricCall("min", MetricCall("abs", "kills"), MetricCall("abs", "steps")),
    ):
        assert fold_constants(node) is node

    # 6) 常量优先：全部实参为数值常量仍走 _call_result（float 结果）
    floor_const = fold_constants(MetricCall("floor", MetricNeg(2.5)))
    assert isinstance(floor_const, float) and floor_const == -3.0
    ceil_const = fold_constants(MetricCall("ceil", MetricNeg(2.5)))
    assert isinstance(ceil_const, float) and ceil_const == -2.0
    assert fold_constants(MetricCall("abs", MetricNeg(-3))) == 3.0
    assert fold_constants(MetricCall("min", MetricNeg(2), MetricNeg(5))) == -5.0
    round_neg_const = fold_constants(MetricCall("round", MetricNeg(2.5)))
    assert isinstance(round_neg_const, float) and repr(round_neg_const) == "-2.0"
    assert fold_constants(MetricCall("floor", MetricCall("ceil", 2.5))) == 3.0

    # 7) normalize_filter / describe_filter
    assert normalize_filter(
        MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 8)
    ) == MetricCompare(MetricCall("abs", "kills"), ">=", 8)
    assert normalize_filter(
        MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -8)
    ) == MetricCompare(MetricNeg(MetricCall("round", "kills")), "<=", -8)
    assert normalize_filter(
        MetricCompare(MetricCall("floor", MetricNeg("kills")), "<=", -8)
    ) == MetricCompare(MetricNeg(MetricCall("ceil", "kills")), "<=", -8)
    assert normalize_filter(
        MetricCompare(MetricCall("ceil", MetricNeg("kills")), "<=", -8)
    ) == MetricCompare(MetricNeg(MetricCall("floor", "kills")), "<=", -8)
    assert normalize_filter(
        MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    ) == MetricCompare(MetricNeg(MetricCall("max", "kills", "steps")), "<=", -8)
    assert normalize_filter(
        MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")), "==", -5)
    ) == MetricCompare(MetricNeg(MetricCall("min", "kills", "steps")), "==", -5)
    assert normalize_filter(
        MetricCompare(MetricCall("round", MetricCall("floor", "steps")), ">=", 5)
    ) == MetricCompare(MetricCall("floor", "steps"), ">=", 5)
    assert normalize_filter(
        MetricCompare(MetricCall("ceil", MetricCall("round", "steps")), ">=", 2)
    ) == MetricCompare(MetricCall("round", "steps"), ">=", 2)
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 8)) == (
        "abs(kills) >= 8"
    )
    assert describe_filter(MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -8)) == (
        "-round(kills) <= -8"
    )
    assert describe_filter(MetricCompare(MetricCall("floor", MetricNeg("steps")), "<=", -5)) == (
        "-ceil(steps) <= -5"
    )
    assert describe_filter(MetricCompare(MetricCall("ceil", MetricNeg("steps")), "<=", -5)) == (
        "-floor(steps) <= -5"
    )
    assert describe_filter(
        MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    ) == "-max(kills, steps) <= -8"
    assert describe_filter(
        MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")), "==", -5)
    ) == "-min(kills, steps) == -5"
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricCall("floor", "steps")), ">=", 5)
    ) == "floor(steps) >= 5"
    # 直接构造未折叠节点的描述不变
    assert _describe_arith(MetricCall("abs", MetricNeg("kills"))) == "abs(-kills)"
    assert _describe_arith(MetricCall("floor", MetricNeg("kills"))) == "floor(-kills)"
    assert _describe_arith(MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))) == (
        "min(-kills, -steps)"
    )
    assert _describe_arith(MetricCall("round", MetricCall("floor", "kills"))) == "round(floor(kills))"

    # 8) 顶层直接传算术节点：合法性校验先于折叠，报错文案用原式
    assert _val_err(lambda: normalize_filter(MetricCall("abs", MetricNeg("kills")))) == (
        "算术节点 abs(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricCall("floor", MetricNeg("kills")))) == (
        "算术节点 floor(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(
        lambda: normalize_filter(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")))
    ) == "算术节点 min(-kills, -steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    assert _val_err(lambda: normalize_filter(MetricCall("round", MetricCall("floor", "kills")))) == (
        "算术节点 round(floor(kills)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 10) 聚合节点输入 / 权重
    assert fold_constants(MetricAggregate("avg", MetricCall("abs", MetricNeg("kills")))) == (
        MetricAggregate("avg", MetricCall("abs", "kills"))
    )
    assert fold_constants(MetricAggregate("avg", MetricCall("floor", MetricNeg("kills")))) == (
        MetricAggregate("avg", MetricNeg(MetricCall("ceil", "kills")))
    )
    assert fold_constants(
        MetricAggregate("avg", MetricCall("round", MetricCall("floor", "kills")))
    ) == MetricAggregate("avg", MetricCall("floor", "kills"))
    assert fold_constants(MetricQuantile(MetricCall("abs", MetricNeg("kills")), 50)) == MetricQuantile(
        MetricCall("abs", "kills"), 50
    )
    assert fold_constants(
        MetricWeighted("wavg", "kills", MetricCall("abs", MetricNeg("steps")))
    ) == MetricWeighted("wavg", "kills", MetricCall("abs", "steps"))
    assert fold_constants(
        MetricGroupWeighted(
            "wsum_by", ("g", "h"), "kills", MetricCall("max", MetricNeg("steps"), MetricNeg("free"))
        )
    ) == MetricGroupWeighted(
        "wsum_by", ("g", "h"), "kills", MetricNeg(MetricCall("min", "steps", "free"))
    )
    assert fold_constants(
        MetricGroupQuantile(("g", "h"), MetricCall("floor", MetricNeg("kills")), 90)
    ) == MetricGroupQuantile(("g", "h"), MetricNeg(MetricCall("ceil", "kills")), 90)
    assert fold_constants(
        MetricGroupAggregate("avg_by", ("g", "h"), MetricCall("abs", MetricNeg("kills")))
    ) == MetricGroupAggregate("avg_by", ("g", "h"), MetricCall("abs", "kills"))
    assert fold_constants(
        MetricGroupWeightedQuantile(
            ("g", "h"), "kills", MetricCall("ceil", MetricCall("floor", "steps")), 50
        )
    ) == MetricGroupWeightedQuantile(("g", "h"), "kills", MetricCall("floor", "steps"), 50)

    # 11) filter_by_metrics 自动受益（合成 6 点表 kills [5, 8, 9, 4, 7, 2]、steps [2, 5, 2, 4, 1, 3]）
    pts = _group_points()
    assert _pure_ids(pts, MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -8)) == [
        "b",
        "c",
    ]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    ) == ["b", "c"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")), "==", -5)
    ) == ["b"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("floor", MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))), "<=", -8
        ),
    ) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("abs", MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))), ">=", 8
        ),
    ) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("round", MetricCall("floor", MetricBinary("/", "steps", 2))), ">=", 2),
    ) == ["b", "d"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("floor", MetricCall("ceil", MetricBinary("/", "steps", 2))), ">=", 3),
    ) == ["b"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("ceil", MetricCall("round", MetricBinary("/", "steps", 2))), ">=", 2),
    ) == ["b", "d", "f"]


def test_call_rewrite_on_walkthrough_d_lmkd():
    """走查 JQ：走查 D 2×2 `lmkd_whatif`（4 点）上整数值吸收 / 负号外提 / 同负号改极值的过滤、描述与报错。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = _ids(pts)
    p0 = (id(pts[0]),)
    p23 = (id(pts[2]), id(pts[3]))

    # 1) abs(-kills) / round(-kills) / abs(round(kills * -1)) → 仅 P0
    for where in (
        MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 1),
        MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -1),
        MetricCompare(MetricCall("abs", MetricCall("round", MetricBinary("*", "kills", -1))), ">=", 1),
    ):
        got = res.filter_grid(where)
        assert isinstance(got, WhatIfResult) and got is not res
        assert _ids(got.points) == p0
        assert got.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert got.values("kills") == [1]

    # 2) floor / ceil 负号外提 + 整数值吸收 → P2 / P3
    for where in (
        MetricCompare(MetricCall("floor", MetricNeg("backpressure_steps")), "<=", -2),
        MetricCompare(MetricCall("ceil", MetricNeg("backpressure_steps")), "<=", -2),
        MetricCompare(MetricCall("round", MetricCall("floor", "backpressure_steps")), ">=", 2),
        MetricCompare(MetricCall("floor", MetricCall("ceil", "backpressure_steps")), ">=", 2),
        MetricCompare(MetricCall("ceil", MetricCall("round", "backpressure_steps")), ">=", 2),
    ):
        got = res.filter_grid(where)
        assert _ids(got.points) == p23
        assert got.values("backpressure_steps") == [2, 2]

    # 3) 同负号改极值：min(-reclaimed, -steps) → -max(...) → P2 / P3；max(...) → -min(...) → P0 / P1
    got_min = res.filter_grid(
        MetricCompare(
            MetricCall("min", MetricNeg("reclaimed_file_kb"), MetricNeg("backpressure_steps")), "<=", -800
        )
    )
    assert _ids(got_min.points) == p23
    assert got_min.values("reclaimed_file_kb") == [800, 800]
    got_max = res.filter_grid(
        MetricCompare(
            MetricCall("max", MetricNeg("reclaimed_file_kb"), MetricNeg("backpressure_steps")), ">=", -1
        )
    )
    assert _ids(got_max.points) == (id(pts[0]), id(pts[1]))
    assert got_max.values("reclaimed_file_kb") == [600, 600]

    # 4) first_kill_step 在 P1 / P2 / P3 为 None：改写后仍撞 None（报错文案不变）
    for where in (
        MetricCompare(MetricCall("round", MetricNeg("first_kill_step")), "<=", -2),
        MetricCompare(MetricCall("abs", MetricNeg("first_kill_step")), ">=", 2),
        MetricCompare(MetricCall("floor", MetricNeg("first_kill_step")), "<=", -2),
        MetricCompare(
            MetricCall("min", MetricNeg("first_kill_step"), MetricNeg("backpressure_steps")), "<=", -2
        ),
        MetricCompare(
            MetricCall("max", MetricNeg("first_kill_step"), MetricNeg("backpressure_steps")), "<=", -2
        ),
    ):
        assert _val_err(lambda w=where: res.filter_grid(w)) == (
            "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
        )

    # 5) 描述回显化简后的条件
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 1)) == (
        "abs(kills) >= 1"
    )
    assert describe_filter(MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -1)) == (
        "-round(kills) <= -1"
    )
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("backpressure_steps")), "<=", -2)
    ) == "-ceil(backpressure_steps) <= -2"
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricNeg("backpressure_steps")), "<=", -2)
    ) == "-floor(backpressure_steps) <= -2"
    assert describe_filter(
        MetricCompare(
            MetricCall("min", MetricNeg("reclaimed_file_kb"), MetricNeg("backpressure_steps")), "<=", -800
        )
    ) == "-max(reclaimed_file_kb, backpressure_steps) <= -800"
    assert describe_filter(
        MetricCompare(
            MetricCall("max", MetricNeg("reclaimed_file_kb"), MetricNeg("backpressure_steps")), ">=", -1
        )
    ) == "-min(reclaimed_file_kb, backpressure_steps) >= -1"
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricCall("floor", "backpressure_steps")), ">=", 2)
    ) == "floor(backpressure_steps) >= 2"

    # 6) 空结果文案回显化简后的条件
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricCall("round", MetricNeg("kills")), ">=", 5))
    ) == "按指标条件 -round(kills) >= 5 过滤后没有任何点（当前网格共 4 个点）"

    # 7) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]


def test_call_rewrite_on_walkthrough_o_and_p_memcg():
    """走查 JR：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上跨函数改写 / 整数值吸收。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = _ids(opt)
    axes_o = (BG_HIGH, ZRAM)
    o35 = (id(opt[3]), id(opt[5]))

    for where in (
        MetricCompare(MetricCall("floor", MetricNeg("free_kb")), "<=", -3_200),
        MetricCompare(MetricCall("ceil", MetricNeg("free_kb")), "<=", -3_200),
        MetricCompare(MetricCall("round", MetricNeg("free_kb")), "<=", -3_200),
        MetricCompare(MetricCall("round", MetricCall("floor", "free_kb")), ">=", 3_200),
        MetricCompare(MetricCall("ceil", MetricCall("floor", "free_kb")), ">=", 3_200),
        MetricCompare(MetricCall("max", MetricNeg("free_kb"), MetricNeg("free_kb")), "<=", -3_200),
    ):
        got = og.filter_grid(where)
        assert isinstance(got, MemcgWhatIfResult) and got is not og
        assert _ids(got.points) == o35
        assert got.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert got.values("free_kb") == [3_350, 3_200]
    got_abs = og.filter_grid(MetricCompare(MetricCall("abs", MetricNeg("free_kb")), ">=", 3_300))
    assert _ids(got_abs.points) == (id(opt[3]),)
    assert got_abs.values("free_kb") == [3_350]
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("free_kb")), "<=", -3_200)
    ) == "-ceil(free_kb) <= -3200"
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricNeg("free_kb")), "<=", -3_200)
    ) == "-floor(free_kb) <= -3200"
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("free_kb")), ">=", 3_300)) == (
        "abs(free_kb) >= 3300"
    )
    # 聚合输入化简：avg_by((BG_HIGH, ZRAM), abs(free_kb * -1)) → 输入 abs(free_kb)，>= 3200 → O3 / O5
    raw_o = MetricGroupAggregate(
        "avg_by", axes_o, MetricCall("abs", MetricBinary("*", "free_kb", -1))
    )
    assert fold_constants(raw_o) == MetricGroupAggregate("avg_by", axes_o, MetricCall("abs", "free_kb"))
    agg_o_hi = og.filter_grid(MetricCompare(raw_o, ">=", 3_200))
    assert _ids(agg_o_hi.points) == o35
    assert agg_o_hi.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    # abs(free_kb) 非负：<= -3200 空结果，文案回显化简后的条件
    assert _val_err(lambda: og.filter_grid(MetricCompare(raw_o, "<=", -3_200))) == (
        "按指标条件 avg_by((group.bg.high_kb, memcg.zram_limit_kb), abs(free_kb)) <= -3200 "
        "过滤后没有任何点（当前网格共 6 个点）"
    )

    # ---- 走查 P ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = _ids(ppt)
    axes_p = (APP_MAX, CR)
    p23 = (id(ppt[2]), id(ppt[3]))

    for where in (
        MetricCompare(MetricCall("ceil", MetricNeg("free_kb")), "<=", -3_450),
        MetricCompare(MetricCall("floor", MetricNeg("free_kb")), "<=", -3_450),
        MetricCompare(MetricCall("abs", MetricNeg("free_kb")), ">=", 3_450),
        MetricCompare(MetricCall("round", MetricCall("floor", "free_kb")), ">=", 3_450),
        MetricCompare(MetricCall("min", MetricNeg("free_kb"), MetricNeg("free_kb")), "<=", -3_450),
    ):
        got = pg.filter_grid(where)
        assert isinstance(got, MemcgWhatIfResult) and got is not pg
        assert _ids(got.points) == p23
        assert got.values("free_kb") == [3_450, 3_475]
    for where in (
        MetricCompare(MetricCall("round", MetricNeg("first_oom_kill_step")), "==", -3),
        MetricCompare(MetricCall("abs", MetricNeg("first_oom_kill_step")), ">=", 3),
        MetricCompare(MetricCall("ceil", MetricNeg("first_oom_kill_step")), "<=", -3),
        MetricCompare(MetricCall("min", MetricNeg("first_oom_kill_step"), MetricNeg("free_kb")), "<=", -3),
    ):
        assert _val_err(lambda w=where: pg.filter_grid(w)) == (
            "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
        )
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricNeg("free_kb")), "<=", -3_450)
    ) == "-floor(free_kb) <= -3450"
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("free_kb")), ">=", 3_450)) == (
        "abs(free_kb) >= 3450"
    )
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricCall("floor", "free_kb")), ">=", 3_450)
    ) == "floor(free_kb) >= 3450"
    # 聚合输入在 P 上同样化简：avg_by((APP_MAX, CR), abs(free_kb * -1)) >= 3450 → P2 / P3
    raw_p = MetricGroupAggregate(
        "avg_by", axes_p, MetricCall("abs", MetricBinary("*", "free_kb", -1))
    )
    assert fold_constants(raw_p) == MetricGroupAggregate("avg_by", axes_p, MetricCall("abs", "free_kb"))
    assert _ids(pg.filter_grid(MetricCompare(raw_p, ">=", 3_450)).points) == p23

    # 原网格不变
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_call_rewrite_on_cost_benefit_reports():
    """走查 JS：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上的跨函数改写 / 整数值吸收。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    hi23 = (id(r2), id(r3))

    for where in (
        MetricCompare(MetricCall("round", MetricNeg("peak_some")), "<=", -30),
        MetricCompare(MetricCall("floor", MetricNeg("peak_some")), "<=", -30),
        MetricCompare(MetricCall("abs", MetricNeg("peak_some")), ">=", 30),
        MetricCompare(MetricCall("ceil", MetricCall("floor", "peak_some")), ">=", 30),
    ):
        got = cb.filter_grid(where)
        assert isinstance(got, CostBenefitReport) and got is not cb
        assert _ids(got.rows) == hi23
        assert _ids(got.grid.points) == (id(g2), id(g3))
        assert got.some_thresholds == (20.0,)
        assert got.swap_cost_some_per_mb == (0.0, 2.56)
        assert [r.peak_some for r in got.rows] == [30.0, 33.0]
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricNeg("peak_some")), "<=", -30)
    ) == "-round(peak_some) <= -30"
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("peak_some")), "<=", -30)
    ) == "-ceil(peak_some) <= -30"
    assert describe_filter(
        MetricCompare(MetricCall("abs", MetricNeg("peak_some")), ">=", 30)
    ) == "abs(peak_some) >= 30"
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricCall("floor", "peak_some")), ">=", 30)
    ) == "floor(peak_some) >= 30"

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
    axes_q = (BG_HIGH, ZRAM)
    q7_11 = (id(R[7]), id(R[11]))
    q6_7 = (id(R[6]), id(R[7]))

    for where in (
        MetricCompare(MetricCall("ceil", MetricNeg("compress_ms")), "<=", -3.0),
        MetricCompare(MetricCall("round", MetricNeg("compress_ms")), "<=", -3.0),
        MetricCompare(MetricCall("abs", MetricNeg("compress_ms")), ">=", 3.0),
        MetricCompare(MetricCall("round", MetricCall("ceil", "compress_ms")), ">=", 3.0),
    ):
        got = mq.filter_grid(where)
        assert isinstance(got, MemcgCostBenefitReport) and got is not mq
        assert _ids(got.rows) == q7_11
        assert _ids(got.grid.points) == (id(GP[7]), id(GP[11]))
        assert got.high_kb == (1_000, 1_600)
        assert got.zram_limit_kb == (1_000,)
        assert got.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in got.rows] == [4.5, 3.0]
    # floor(-compress_ms) → -ceil(compress_ms) <= -4.0 只剩行 7（ceil(4.5)=5 → -5.0；ceil(3.0)=3 → -3.0 不过）
    got_row7 = mq.filter_grid(
        MetricCompare(MetricCall("floor", MetricNeg("compress_ms")), "<=", -4.0)
    )
    assert _ids(got_row7.rows) == (id(R[7]),)
    assert _ids(got_row7.grid.points) == (id(GP[7]),)
    assert got_row7.high_kb == (1_000,)
    assert got_row7.zram_limit_kb == (1_000,)
    assert got_row7.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in got_row7.rows] == [4.5]
    for where in (
        MetricCompare(MetricCall("ceil", MetricCall("total_reclaimed_kb")), ">=", 1_100),
        MetricCompare(MetricCall("min", MetricNeg("total_reclaimed_kb"), MetricNeg("total_reclaimed_kb")), "<=", -1_100),
    ):
        got = mq.filter_grid(where)
        assert _ids(got.rows) == q6_7
        assert _ids(got.grid.points) == (id(GP[6]), id(GP[7]))
        assert got.high_kb == (1_000,)
        assert got.zram_limit_kb == (1_000,)
        assert got.compress_ms_per_mb == (0.0, 5.12)
        assert [r.total_reclaimed_kb for r in got.rows] == [1_100, 1_100]
    # 聚合输入化简：avg_by((BG_HIGH, ZRAM), floor(compress_ms * -1)) → -ceil(compress_ms)，<= -2.5 → 行 6 / 7
    raw_q = MetricGroupAggregate(
        "avg_by", axes_q, MetricCall("floor", MetricBinary("*", "compress_ms", -1))
    )
    assert fold_constants(raw_q) == MetricGroupAggregate(
        "avg_by", axes_q, MetricNeg(MetricCall("ceil", "compress_ms"))
    )
    got_avg = mq.filter_grid(MetricCompare(raw_q, "<=", -2.5))
    assert _ids(got_avg.rows) == q6_7
    assert _ids(got_avg.grid.points) == (id(GP[6]), id(GP[7]))
    assert got_avg.high_kb == (1_000,)
    assert got_avg.zram_limit_kb == (1_000,)
    assert got_avg.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in got_avg.rows] == [0.0, 4.5]
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricNeg("compress_ms")), "<=", -3.0)
    ) == "-floor(compress_ms) <= -3.0"
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricNeg("compress_ms")), "<=", -3.0)
    ) == "-round(compress_ms) <= -3.0"
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("compress_ms")), "<=", -4.0)
    ) == "-ceil(compress_ms) <= -4.0"
    assert describe_filter(
        MetricCompare(MetricCall("abs", MetricNeg("compress_ms")), ">=", 3.0)
    ) == "abs(compress_ms) >= 3.0"
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricCall("total_reclaimed_kb")), ">=", 1_100)
    ) == "ceil(total_reclaimed_kb) >= 1100"
    # 空结果文案回显化简后的条件
    assert _val_err(
        lambda: cb.filter_grid(
            MetricCompare(MetricCall("abs", MetricNeg("peak_some")), ">=", 99)
        )
    ) == "按指标条件 abs(peak_some) >= 99 过滤后没有任何行（当前报告共 4 行）"

    # 原报告不变
    assert len(cb) == 4 and _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert len(mq) == 12 and _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_call_rewrite_on_global_whatif_and_report():
    """走查 JT：整机联动 CP 2×2 子网格与 DI 3 行报告上跨函数改写 / 整数值吸收。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    pts = res.points
    all_ids = _ids(pts)
    lo01 = (id(pts[0]), id(pts[1]))
    hi23 = (id(pts[2]), id(pts[3]))

    for where in (
        MetricCompare(MetricCall("abs", MetricNeg("lmkd_kills")), ">=", 2),
        MetricCompare(MetricCall("round", MetricNeg("lmkd_kills")), "<=", -2),
        MetricCompare(MetricCall("ceil", MetricCall("round", "lmkd_kills")), ">=", 2),
        MetricCompare(MetricCall("min", MetricNeg("lmkd_blocked_steps"), MetricNeg("lmkd_kills")), ">=", -2),
    ):
        got = res.filter_grid(where)
        assert isinstance(got, MemcgGlobalWhatIfResult) and got is not res
        assert _ids(got.points) == lo01
        assert got.axis_names == res.axis_names
        assert got.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
        assert got.values("lmkd_kills") == [2, 2]
    for where in (
        MetricCompare(MetricCall("floor", MetricNeg("lmkd_blocked_steps")), "<=", -3),
        MetricCompare(MetricCall("round", MetricCall("ceil", "lmkd_blocked_steps")), ">=", 3),
        MetricCompare(MetricCall("min", MetricNeg("lmkd_blocked_steps"), MetricNeg("lmkd_kills")), "<=", -3),
    ):
        got = res.filter_grid(where)
        assert _ids(got.points) == hi23
        assert got.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
        assert got.values("lmkd_blocked_steps") == [3, 3]
    # 同负号 max(-kills, -blocked) → -min(kills, blocked) <= -1 → 点 1 / 2 / 3
    got_max = res.filter_grid(
        MetricCompare(
            MetricCall("max", MetricNeg("lmkd_kills"), MetricNeg("lmkd_blocked_steps")), "<=", -1
        )
    )
    assert _ids(got_max.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert got_max.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("lmkd_kills")), ">=", 2)) == (
        "abs(lmkd_kills) >= 2"
    )
    assert describe_filter(MetricCompare(MetricCall("round", MetricNeg("lmkd_kills")), "<=", -2)) == (
        "-round(lmkd_kills) <= -2"
    )
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("lmkd_blocked_steps")), "<=", -3)
    ) == "-ceil(lmkd_blocked_steps) <= -3"
    assert describe_filter(
        MetricCompare(
            MetricCall("min", MetricNeg("lmkd_blocked_steps"), MetricNeg("lmkd_kills")), "<=", -3
        )
    ) == "-max(lmkd_blocked_steps, lmkd_kills) <= -3"

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    R = rep.rows
    GP = rep.grid.points
    all_rows = (id(R[0]), id(R[1]), id(R[2]))
    r01 = (id(R[0]), id(R[1]))
    r12 = (id(R[1]), id(R[2]))

    got_kills = rep.filter_grid(
        MetricCompare(MetricCall("ceil", MetricNeg("lmkd_kills")), "<=", -2)
    )
    assert isinstance(got_kills, MemcgGlobalCostBenefitReport) and got_kills is not rep
    assert _ids(got_kills.rows) == r01
    assert _ids(got_kills.grid.points) == (id(GP[0]), id(GP[1]))
    assert got_kills.lmkd_kill_timeout_ms == (0, 1_000)
    assert got_kills.low_kb == (500,)
    assert got_kills.protect_low == (True,)
    assert [r.lmkd_kills for r in got_kills.rows] == [2, 2]
    got_blocked = rep.filter_grid(
        MetricCompare(MetricCall("abs", MetricNeg("lmkd_blocked_steps")), ">=", 2)
    )
    assert _ids(got_blocked.rows) == r12
    assert _ids(got_blocked.grid.points) == (id(GP[1]), id(GP[2]))
    assert got_blocked.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in got_blocked.rows] == [2, 3]
    got_r2 = rep.filter_grid(
        MetricCompare(MetricCall("round", MetricCall("ceil", "lmkd_blocked_steps")), ">=", 3)
    )
    assert _ids(got_r2.rows) == (id(R[2]),)
    assert got_r2.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in got_r2.rows] == [3]
    got_eq = rep.filter_grid(
        MetricCompare(MetricCall("floor", MetricNeg("lmkd_blocked_steps")), "==", -3)
    )
    assert _ids(got_eq.rows) == (id(R[2]),)
    assert describe_filter(
        MetricCompare(MetricCall("floor", MetricNeg("lmkd_blocked_steps")), "==", -3)
    ) == "-ceil(lmkd_blocked_steps) == -3"
    # 空结果文案回显化简后的条件
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(MetricCall("abs", MetricNeg("lmkd_kills")), ">=", 3))
    ) == "按指标条件 abs(lmkd_kills) >= 3 过滤后没有任何行（当前子报告共 3 行）"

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


def test_call_rewrite_edges_and_custom_axis_getter():
    """走查 JU：合成 6 点表 / 自定义 axis_getter / 报错点表上「跨函数改写 + 整数值吸收」。"""
    pts = _group_points()
    edge = _multi_edge_points()
    edge_all = ["ok1", "ok2", "nil1", "nil2", "one1", "one2"]
    abs_kills = MetricCall("abs", "kills")
    raw_abs = MetricGroupAggregate(
        "avg_by", ("g", "h"), MetricCall("abs", MetricBinary("*", "kills", -1))
    )
    assert fold_constants(raw_abs) == MetricGroupAggregate("avg_by", ("g", "h"), abs_kills)

    # 1) 聚合输入化简：avg_by((g, h), abs(kills * -1)) → 输入 abs(kills)
    abs_agg = MetricGroupAggregate("avg_by", ("g", "h"), abs_kills)
    abs_dict = {("X", 1): 6.0, ("X", 2): 8.0, ("Y", 1): 5.5, ("Y", 2): 4.0}
    assert _group_val(abs_agg, pts) == abs_dict
    got_raw = compute_aggregates(MetricCompare(raw_abs, ">=", 0), pts, metric_getter=_synth_getter)
    assert list(got_raw) == [abs_agg]
    assert got_raw[abs_agg] == abs_dict
    assert _pure_ids(pts, MetricCompare("kills", ">=", raw_abs)) == ["b", "c", "d", "e"]

    # 2) 聚合输入化简：avg_by((g, h), round(-kills)) → 输入 -round(kills)
    neg_round = MetricNeg(MetricCall("round", "kills"))
    raw_round = MetricGroupAggregate("avg_by", ("g", "h"), MetricCall("round", MetricNeg("kills")))
    assert fold_constants(raw_round) == MetricGroupAggregate("avg_by", ("g", "h"), neg_round)
    assert _group_val(MetricGroupAggregate("avg_by", ("g", "h"), neg_round), pts) == {
        ("X", 1): -6.0,
        ("X", 2): -8.0,
        ("Y", 1): -5.5,
        ("Y", 2): -4.0,
    }
    assert _pure_ids(pts, MetricCompare("kills", ">=", raw_round)) == [
        "a", "b", "c", "d", "e", "f",
    ]

    # 3) 同负号改极值 / 偶函数 / 整数值吸收在合成 6 点表上的过滤
    assert _pure_ids(
        pts, MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -9)
    ) == ["c"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")), "==", -5)
    ) == ["b"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("abs", MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))), ">=", 8
        ),
    ) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("floor", MetricCall("min", MetricNeg("kills"), MetricNeg("steps"))), "<=", -8
        ),
    ) == ["b", "c"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("abs", MetricCall("round", MetricNeg("steps"))), ">=", 5)
    ) == ["b"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("round", MetricCall("floor", MetricBinary("/", "steps", 2))), ">=", 2),
    ) == ["b", "d"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("floor", MetricCall("ceil", MetricBinary("/", "steps", 2))), ">=", 3),
    ) == ["b"]
    assert _pure_ids(
        pts,
        MetricCompare(MetricCall("ceil", MetricCall("round", MetricBinary("/", "steps", 2))), ">=", 2),
    ) == ["b", "d", "f"]

    # 4) 权重化简（MetricWeighted / MetricGroupWeighted）
    assert fold_constants(
        MetricWeighted("wavg", "kills", MetricCall("abs", MetricNeg("steps")))
    ) == MetricWeighted("wavg", "kills", MetricCall("abs", "steps"))
    assert fold_constants(
        MetricGroupWeighted(
            "wavg_by", ("g", "h"), "kills", MetricCall("min", MetricNeg("steps"), MetricNeg("free"))
        )
    ) == MetricGroupWeighted(
        "wavg_by", ("g", "h"), "kills", MetricNeg(MetricCall("max", "steps", "free"))
    )

    # 5) 自定义 axis_getter：avg_by((g, h), abs(kills * -1)) 在 _flat_axis_points 上
    flat = _flat_axis_points()
    flat_axis = lambda p, name: p.summary[name]
    folded_flat = fold_constants(raw_abs)
    assert _group_val(folded_flat, flat, axis_getter=flat_axis) == {
        ("X", 1): 6.0,
        ("X", 2): 4.0,
        ("Y", 1): 6.0,
    }

    # 6) describe_filter 回显化简后的条件
    assert describe_filter(MetricCompare(MetricCall("abs", MetricNeg("kills")), ">=", 8)) == (
        "abs(kills) >= 8"
    )
    assert describe_filter(MetricCompare(MetricCall("round", MetricNeg("kills")), "<=", -8)) == (
        "-round(kills) <= -8"
    )
    assert describe_filter(MetricCompare(MetricCall("floor", MetricNeg("steps")), "<=", -5)) == (
        "-ceil(steps) <= -5"
    )
    assert describe_filter(MetricCompare(MetricCall("ceil", MetricNeg("steps")), "<=", -5)) == (
        "-floor(steps) <= -5"
    )
    assert describe_filter(
        MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("steps")), "<=", -8)
    ) == "-max(kills, steps) <= -8"
    assert describe_filter(
        MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("steps")), "==", -5)
    ) == "-min(kills, steps) == -5"
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricCall("floor", "steps")), ">=", 5)
    ) == "floor(steps) >= 5"
    assert describe_filter(
        MetricCompare(MetricCall("ceil", MetricCall("round", "steps")), ">=", 2)
    ) == "round(steps) >= 2"

    # 7) 报错点表：kills 为 None 的改写式仍报 None 文案；zero 上的跨函数改写全 6 点成立
    for where in (
        MetricCompare(MetricCall("abs", MetricNeg("kills")), "<=", 100),
        MetricCompare(MetricCall("floor", MetricNeg("kills")), "<=", 0),
        MetricCompare(MetricCall("round", MetricCall("floor", "kills")), ">=", 0),
        MetricCompare(MetricCall("min", MetricNeg("kills"), MetricNeg("zero")), "<=", 0),
        MetricCompare(MetricCall("max", MetricNeg("kills"), MetricNeg("zero")), "<=", 0),
    ):
        assert _val_err(lambda w=where: _pure_ids(edge, w)) == (
            "指标 'kills' 在该点为 None，不能用于算术表达式"
        )
    assert fold_constants(MetricCall("min", MetricNeg("zero"), MetricNeg("zero"))) == MetricNeg("zero")
    assert fold_constants(MetricCall("max", MetricNeg("zero"), MetricNeg("zero"))) == MetricNeg("zero")
    for where in (
        MetricCompare(MetricCall("floor", MetricNeg("zero")), "<=", 0),
        MetricCompare(MetricCall("abs", MetricNeg("zero")), ">=", 0),
        MetricCompare(MetricCall("max", MetricNeg("zero"), MetricNeg("zero")), "<=", 0),
        MetricCompare(MetricCall("min", MetricNeg("zero"), MetricNeg("zero")), "<=", 0),
    ):
        assert _pure_ids(edge, where) == edge_all
