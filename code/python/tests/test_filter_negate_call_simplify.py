"""含指标名的代数化简（下半：`×÷ -1` 改写、双重取反消去、标量函数幂等 / 同参消去；7.62；knowledge/04 第 4.47 节）。

7.61 报告 §6 遗留第 4 条（含指标名的代数化简仍不做 `x / x`、`0 / x`、`x // 1`、`x % 1`、双重取反消去、`MetricCall` 化简、CSE 等）里
可精确做的部分在 7.62 补上（`memcg_global_filter`）：

- `_is_minus_one_constant(v)`（`int` / `float` 且 `float(v) == -1.0`，`bool` 不算）与 `_negate_operand(node)`（`node` 是 `MetricNeg` 时
  直接返回其 `operand` 原对象消去双重取反，否则返回 `MetricNeg(node)`）；
- `_simplify_binary` 12 → 15 条：`0 - x` 改写改走 `_negate_operand`（`0 - (0 - kills)` → `"kills"`），新增 `x * (-1)` / `(-1) * x` /
  `x / (-1)` → `MetricNeg(x)`（改写仍对 `x` 求值，未知指标 / `None` 报错照旧）；
- `_fold_operand` 的 `MetricNeg` 分支：数值常量取负之后、原样返回之前，内层折完是 `MetricNeg` 时直接返回 `inner.operand`
  （`MetricNeg(MetricNeg("kills"))` → `"kills"`、三层取反 → `MetricNeg("kills")`；数值双重取反仍先常量折成 `float`：`MetricNeg(MetricNeg(2.5))` → `2.5`）；
- `_simplify_call(name, args)`（`_fold_operand` 的 `MetricCall` 分支在全部常量求值之后调用，返回 `None` 表示不改写）：一元幂等 4 条
  `abs(abs(x))` / `round(round(x))` / `floor(floor(x))` / `ceil(ceil(x))` → 内层同名调用原对象（`is`）；同参消去 2 条 `min(x, x)` / `max(x, x)` → `args[0]`
  （`==` 相等即可，等值不同对象也消去）；全部实参为数值常量仍常量求值优先（`abs(abs(-3))` → `3.0`、`min(2, 2)` → `2.0`）；
- 有意不做（反例固化）：`x / x`、`0 / x`、`0 // x`、`x // 1`、`x % 1`、`x % x`、`0 % x` 不化简 —— `//` / `%` 在浮点下不是恒等
  （`2.7 // 1 == 2.0`、`2.7 % 1 == 0.7` 且 `!= 2.7`），`x / x` / `0 / x` / `0 // x` / `x % x` 在 `x == 0` 时是除零 / 整除 / 取模报错
  （折成常量会把报错吞掉），`0 % x` 负除数时结果非 0；`x * (-2)`、`x / (-2)`、`(-1) / x`、`x ** -1`、`x + (-1)`、`x - (-1)` 不改写；
  `sqrt(sqrt(x))` / `clamp` 与跨函数改写（如 `abs(-x) → abs(x)`）不做；`MetricCompare` 两侧常量仍不折成布尔；不做 CSE；
- 归一（`normalize_filter`）/ 描述（`describe_filter`）/ `fold_constants` / `filter_by_metrics` / `compute_aggregates` 与六个
  `filter_grid` 一行不改即受益；顶层直接传算术节点时 `_normalize_filter` 的合法性校验仍先于折叠（报错文案用原式描述）；直接构造未折叠的
  `MetricNeg(MetricNeg("kills"))` 描述仍是 `-(-kills)`；聚合输入化简成 `MetricNeg(...)` / 指标名会被采纳，乘除 `-1` 的权重化简成 `MetricNeg(...)`。

走查 JJ ~ JO（对应 knowledge/04 4.47.1）。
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
    MetricGroupWeighted,
    MetricNeg,
    MetricWeighted,
    _describe_arith,
    _is_minus_one_constant,
    _negate_operand,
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
# 真实网格 / 报告夹具（与 test_filter_algebra_simplify 同口径）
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
# 7.62：含指标名的代数化简（下半：`×÷ -1` 改写、双重取反消去、标量函数幂等 / 同参消去）
# ---------------------------------------------------------------------------


def test_negate_call_simplify_pure_layer():
    """走查 JJ：纯层 —— -1 判定 / _negate_operand / 双重取反消去 / 标量函数幂等与同参消去 / 归一描述校验 / 报错边界 / 不做清单反例。"""
    inner = MetricBinary("+", "kills", "steps")

    # 1) _is_minus_one_constant：int / float 的 -1 算，bool 与其它不算
    assert _is_minus_one_constant(-1) is True
    assert _is_minus_one_constant(-1.0) is True
    for value in (1, 1.0, 0, -2, 2.5, True, False, "-1", None, float("nan"), float("-inf")):
        assert _is_minus_one_constant(value) is False

    # 2) _negate_operand：非 MetricNeg 包一层、MetricNeg 直接取操作数原对象
    wrapped = _negate_operand("kills")
    assert isinstance(wrapped, MetricNeg) and wrapped == MetricNeg("kills")
    neg = MetricNeg("kills")
    assert _negate_operand(neg) is neg.operand
    assert neg.operand == "kills"
    assert _negate_operand(MetricNeg(inner)) is inner

    # 3) 乘除 -1 改写 3 条：x * -1 / -1 * x / x / -1 → MetricNeg(x)（int / float -1 都认）
    for node in (
        MetricBinary("*", "kills", -1),
        MetricBinary("*", "kills", -1.0),
        MetricBinary("*", -1, "kills"),
        MetricBinary("*", -1.0, "kills"),
        MetricBinary("/", "kills", -1),
        MetricBinary("/", inner, -1.0),
    ):
        assert isinstance(fold_constants(node), MetricNeg)
    assert fold_constants(MetricBinary("*", "kills", -1)) == MetricNeg("kills")
    assert fold_constants(MetricBinary("*", -1, "kills")) == MetricNeg("kills")
    assert fold_constants(MetricBinary("/", "kills", -1)) == MetricNeg("kills")
    assert fold_constants(MetricBinary("/", inner, -1.0)) == MetricNeg(inner)
    assert _describe_arith(fold_constants(MetricBinary("*", "kills", -1))) == "-kills"
    assert _describe_arith(fold_constants(MetricBinary("/", "kills", -1))) == "-kills"

    # 4) 双重取反消去：MetricNeg / 改写链统一经 _negate_operand
    for node in (
        MetricNeg(MetricNeg("kills")),
        MetricBinary("-", 0, MetricBinary("-", 0, "kills")),
        MetricBinary("*", MetricBinary("*", "kills", -1), -1),
        MetricBinary("*", MetricBinary("/", "kills", -1), -1),
        MetricBinary("-", 0, MetricBinary("*", "kills", -1)),
        MetricBinary("*", MetricNeg("kills"), -1),
        MetricBinary("/", MetricNeg("kills"), -1),
    ):
        assert fold_constants(node) == "kills"
    # 原有 0 - x 改写仍走 _negate_operand，非双重仍得到 MetricNeg
    first_neg = fold_constants(MetricBinary("-", 0, "kills"))
    assert isinstance(first_neg, MetricNeg) and first_neg == MetricNeg("kills")
    # 三次取反 → 单层 MetricNeg；数值双重取反仍常量优先折成 float
    assert fold_constants(MetricNeg(MetricNeg(MetricNeg("kills")))) == MetricNeg("kills")
    assert fold_constants(MetricNeg(MetricNeg(2.5))) == 2.5
    twice_zero = fold_constants(MetricNeg(MetricNeg(0)))
    assert isinstance(twice_zero, float) and repr(twice_zero) == "0.0"
    # 单层 MetricNeg 原样返回同一对象（is）
    single = MetricNeg("kills")
    assert fold_constants(single) is single

    # 5) 不做清单（非恒等 / 除零反例）：同一对象（is）返回
    for node in (
        MetricBinary("*", "kills", -2),
        MetricBinary("*", "kills", 2),
        MetricBinary("/", "kills", -2),
        MetricBinary("/", -1, "kills"),
        MetricBinary("**", "kills", -1),
        MetricBinary("+", "kills", -1),
        MetricBinary("-", "kills", -1),
        MetricBinary("/", "kills", "kills"),
        MetricBinary("/", 0, "kills"),
        MetricBinary("//", "kills", 1),
        MetricBinary("//", 0, "kills"),
        MetricBinary("%", "kills", 1),
        MetricBinary("%", "kills", -1),
        MetricBinary("%", "kills", "kills"),
        MetricBinary("%", 0, "kills"),
    ):
        assert fold_constants(node) is node
    # // / % 在浮点下不是恒等：常量求值照常（2.7 // 1 == 2.0、2.7 % 1 == 0.7 ≠ 2.7）
    assert fold_constants(MetricBinary("//", 2.7, 1)) == 2.0
    mod = fold_constants(MetricBinary("%", 2.7, 1))
    assert mod == 2.7 % 1 and mod != 2.7

    # 6) 标量函数：一元幂等 4 条（保留内层同名调用原对象 is）
    for name in ("abs", "round", "floor", "ceil"):
        step = MetricCall(name, "kills")
        assert fold_constants(MetricCall(name, step)) is step
        assert fold_constants(MetricCall(name, MetricCall(name, inner))) == MetricCall(name, inner)
    abs_kills = MetricCall("abs", "kills")
    assert _simplify_call("abs", (abs_kills,)) is abs_kills
    assert _simplify_call("min", ("kills", "kills")) == "kills"
    assert _simplify_call("max", ("kills", "kills")) == "kills"
    assert _simplify_call("min", ("kills", "steps")) is None
    assert _simplify_call("abs", (MetricCall("floor", "kills"),)) is None
    assert _simplify_call("sqrt", (MetricCall("sqrt", "kills"),)) is None
    assert _simplify_call("clamp", (MetricCall("clamp", "kills", 0, 10), 0, 10)) is None
    # 同参消去 2 条：min(x, x) / max(x, x) → args[0]（等值不同对象也消去，保留第一个对象）
    got_min = fold_constants(MetricCall("min", abs_kills, MetricCall("abs", "kills")))
    assert got_min is abs_kills
    twin_round = MetricCall("round", "kills")
    kept_max = fold_constants(MetricCall("max", twin_round, MetricCall("round", "kills")))
    assert kept_max is twin_round
    assert fold_constants(MetricCall("min", "kills", MetricBinary("+", "kills", 0))) == "kills"
    # 异名不改写 / sqrt 与 clamp 不改写
    for node in (
        MetricCall("abs", MetricCall("floor", "kills")),
        MetricCall("sqrt", MetricCall("sqrt", "kills")),
        MetricCall("clamp", MetricCall("clamp", "kills", 0, 10), 0, 10),
        MetricCall("min", "kills", MetricCall("abs", "kills")),
        MetricCall("max", "kills", "steps"),
    ):
        assert fold_constants(node) is node
    # 常量优先：全部实参为数值常量仍常量求值（float 结果）
    abs_abs_const = fold_constants(MetricCall("abs", MetricCall("abs", -3)))
    assert isinstance(abs_abs_const, float) and abs_abs_const == 3.0
    min_const = fold_constants(MetricCall("min", 2, 2))
    assert isinstance(min_const, float) and min_const == 2.0
    assert fold_constants(MetricCall("max", 2, 2.0)) == 2.0
    assert fold_constants(MetricCall("round", MetricCall("round", 2.5))) == 2.0

    # 7) normalize_filter / describe_filter
    assert normalize_filter(MetricCompare(MetricBinary("*", "kills", -1), ">=", -2)) == MetricCompare(
        MetricNeg("kills"), ">=", -2
    )
    assert normalize_filter(MetricCompare(MetricBinary("/", "kills", -1), "<=", -2)) == MetricCompare(
        MetricNeg("kills"), "<=", -2
    )
    assert normalize_filter(MetricCompare(MetricCall("min", "kills", "kills"), ">=", 2)) == MetricCompare(
        "kills", ">=", 2
    )
    assert normalize_filter(
        MetricCompare(MetricCall("abs", MetricCall("abs", "kills")), ">", 3)
    ) == MetricCompare(MetricCall("abs", "kills"), ">", 3)
    assert normalize_filter(
        MetricCompare(MetricCall("round", MetricCall("round", "kills")), "==", 3)
    ) == MetricCompare(MetricCall("round", "kills"), "==", 3)
    assert normalize_filter(MetricCompare(MetricNeg(MetricNeg("kills")), "==", 2)) == MetricCompare(
        "kills", "==", 2
    )
    assert normalize_filter(
        MetricCompare(MetricNeg("kills"), "==", MetricNeg(MetricNeg("steps")))
    ) == MetricCompare(MetricNeg("kills"), "==", "steps")
    assert describe_filter(MetricCompare(MetricBinary("*", "kills", -1), ">=", -2)) == "-kills >= -2"
    assert describe_filter(MetricCompare(MetricBinary("/", "kills", -1), "<=", -2)) == "-kills <= -2"
    assert describe_filter(MetricCompare(MetricCall("min", "kills", "kills"), ">=", 2)) == "kills >= 2"
    assert describe_filter(
        MetricCompare(MetricCall("abs", MetricCall("abs", "kills")), ">", 3)
    ) == "abs(kills) > 3"
    assert describe_filter(
        MetricCompare(MetricCall("round", MetricCall("round", "kills")), "==", 3)
    ) == "round(kills) == 3"
    assert describe_filter(MetricCompare(MetricNeg(MetricNeg("kills")), "==", 2)) == "kills == 2"
    assert describe_filter(
        MetricCompare(MetricNeg("kills"), "==", MetricNeg(MetricNeg("steps")))
    ) == "-kills == steps"
    # 直接构造未折叠节点的描述不变
    assert _describe_arith(MetricNeg(MetricNeg("kills"))) == "-(-kills)"
    assert _describe_arith(MetricCall("abs", MetricCall("abs", "kills"))) == "abs(abs(kills))"
    assert _describe_arith(MetricCall("min", "kills", "kills")) == "min(kills, kills)"
    assert _describe_arith(MetricBinary("*", "kills", -1)) == "(kills * -1)"
    assert _describe_arith(MetricBinary("/", "kills", -1)) == "(kills / -1)"

    # 8) 顶层直接传算术节点：合法性校验先于折叠，报错文案用原式
    assert _val_err(lambda: normalize_filter(MetricNeg(MetricNeg("kills")))) == (
        "算术节点 -(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricBinary("*", "kills", -1))) == (
        "算术节点 (kills * -1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricBinary("/", "kills", -1))) == (
        "算术节点 (kills / -1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricCall("abs", MetricCall("abs", "kills")))) == (
        "算术节点 abs(abs(kills)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: normalize_filter(MetricCall("min", "kills", "kills"))) == (
        "算术节点 min(kills, kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 9) 链式化简 + 幂等
    once = fold_constants(
        MetricCompare(
            MetricBinary("*", "kills", -1),
            ">=",
            MetricBinary("/", MetricBinary("-", 0, MetricBinary("-", 0, "steps")), -1),
        )
    )
    assert once == MetricCompare(MetricNeg("kills"), ">=", MetricNeg("steps"))
    assert fold_constants(once) is once
    assert normalize_filter(once) is once

    # 10) 聚合节点输入 / 权重
    assert fold_constants(MetricAggregate("avg", MetricBinary("*", "kills", -1))) == MetricAggregate(
        "avg", MetricNeg("kills")
    )
    assert fold_constants(MetricAggregate("avg", MetricNeg(MetricNeg("kills")))) == MetricAggregate(
        "avg", "kills"
    )
    assert fold_constants(
        MetricAggregate("avg", MetricCall("abs", MetricCall("abs", "kills")))
    ) == MetricAggregate("avg", MetricCall("abs", "kills"))
    assert fold_constants(
        MetricWeighted("wavg", "kills", MetricBinary("/", "steps", -1))
    ) == MetricWeighted("wavg", "kills", MetricNeg("steps"))
    assert fold_constants(
        MetricGroupWeighted("wsum_by", ("g", "h"), "kills", MetricBinary("*", "steps", -1))
    ) == MetricGroupWeighted("wsum_by", ("g", "h"), "kills", MetricNeg("steps"))
    # 化简成常量的输入仍原样保留原表达式（* -0.0 走零常量化，聚合输入不变）
    zero_neg = MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", -0.0))
    assert fold_constants(zero_neg) is zero_neg

    # 11) filter_by_metrics 自动受益（合成 6 点表 kills [5, 8, 9, 4, 7, 2]、steps [2, 5, 2, 4, 1, 3]）
    pts = _group_points()
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", "kills", -1), ">=", -5)) == ["a", "d", "f"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("/", "kills", -1), "<", -5)) == ["b", "c", "e"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("*", -1, "kills"), "<=", -8)) == ["b", "c"]
    assert _pure_ids(
        pts, MetricCompare(MetricBinary("-", 0, MetricBinary("*", "kills", -1)), ">=", 8)
    ) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricCall("min", "kills", "kills"), ">=", 8)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricCall("max", "kills", "kills"), ">=", 8)) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("abs", MetricCall("abs", MetricBinary("-", "kills", 8))), ">=", 1
        ),
    ) == ["a", "c", "d", "e", "f"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("floor", MetricBinary("/", "kills", 2)), ">=", 4)
    ) == ["b", "c"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("round", MetricBinary("/", "kills", 2)), "==", 4)
    ) == ["b", "c", "e"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("round", MetricCall("round", MetricBinary("/", "kills", 2))), "==", 4
        ),
    ) == ["b", "c", "e"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("ceil", MetricCall("ceil", MetricBinary("/", "kills", 2))), ">=", 5
        ),
    ) == ["c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("round", MetricCall("round", MetricBinary("/", "steps", 2))), ">=", 2
        ),
    ) == ["b", "d", "f"]
    assert _pure_ids(
        pts, MetricCompare(MetricCall("min", "kills", MetricBinary("+", "kills", 0)), ">=", 8)
    ) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("max", MetricBinary("+", "kills", "steps"), MetricBinary("+", "kills", "steps")),
            ">=",
            13,
        ),
    ) == ["b"]

    # 12) 报错边界（_multi_edge_points：kills 在 nil1 / nil2 / one2 为 None）
    edge = _multi_edge_points()
    edge_all = ["ok1", "ok2", "nil1", "nil2", "one1", "one2"]
    nil_msg = "指标 'kills' 在该点为 None，不能用于算术表达式"
    for where in (
        MetricCompare(MetricCall("min", "kills", "kills"), ">=", 2),
        MetricCompare(MetricCall("max", "kills", "kills"), ">=", 2),
        MetricCompare(MetricCall("abs", MetricCall("abs", "kills")), ">=", 2),
        MetricCompare(MetricNeg(MetricNeg("kills")), ">=", 2),
        MetricCompare(MetricBinary("*", "kills", -1), "<=", -2),
    ):
        assert _val_err(lambda w=where: _pure_ids(edge, w)) == nil_msg
    assert _pure_ids(edge, MetricCompare(MetricCall("min", "zero", "zero"), ">=", 0)) == edge_all
    assert _pure_ids(edge, MetricCompare(MetricCall("max", "zero", "zero"), "<=", 0)) == edge_all

    # 13) 除零 / 整除 / 取模报错保留（不折成常量吞掉报错）
    assert _val_err(
        lambda: _pure_ids(edge, MetricCompare(MetricBinary("/", "kills", "zero"), ">=", 0))
    ) == "算术表达式除数不能为 0"
    assert _val_err(
        lambda: _pure_ids(edge, MetricCompare(MetricBinary("//", "kills", "zero"), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert _val_err(
        lambda: _pure_ids(edge, MetricCompare(MetricBinary("%", "kills", "zero"), ">=", 0))
    ) == "算术表达式取模的除数不能为 0"
    assert _val_err(
        lambda: _pure_ids(edge, MetricCompare(MetricBinary("/", 0, "zero"), ">=", 0))
    ) == "算术表达式除数不能为 0"
    assert _val_err(
        lambda: _pure_ids(edge, MetricCompare(MetricBinary("//", 0, "zero"), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"


def test_negate_call_simplify_on_walkthrough_d_lmkd():
    """走查 JK：走查 D 2×2 `lmkd_whatif`（4 点）上「×÷ -1 / 双重取反 / 标量函数」化简的过滤 / 描述 / 报错。"""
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

    # 1) 乘除 -1 / 双重取反 / 幂等 / 同参：kills 条件均仅 P0
    for where in (
        MetricCompare(MetricBinary("*", "kills", -1), "<=", -1),
        MetricCompare(MetricBinary("/", "kills", -1), "<=", -1),
        MetricCompare(MetricBinary("*", -1, "kills"), "<=", -1),
        MetricCompare(MetricNeg(MetricNeg("kills")), ">=", 1),
        MetricCompare(MetricBinary("-", 0, MetricBinary("*", "kills", -1)), ">=", 1),
        MetricCompare(MetricCall("min", "kills", "kills"), ">=", 1),
        MetricCompare(MetricCall("max", "kills", "kills"), ">=", 1),
        MetricCompare(MetricCall("abs", MetricCall("abs", "kills")), ">=", 1),
        MetricCompare(MetricCall("floor", MetricCall("floor", "kills")), ">=", 1),
        MetricCompare(MetricCall("round", MetricCall("round", "kills")), ">=", 1),
        MetricCompare(MetricCall("ceil", MetricCall("ceil", "kills")), ">=", 1),
    ):
        got = res.filter_grid(where)
        assert isinstance(got, WhatIfResult) and got is not res
        assert _ids(got.points) == p0
        assert got.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
        assert got.values("kills") == [1]

    # 2) backpressure_steps 条件 → P2 / P3
    for where in (
        MetricCompare(MetricCall("min", "backpressure_steps", "backpressure_steps"), ">=", 2),
        MetricCompare(
            MetricBinary("-", 0, MetricBinary("*", "backpressure_steps", -1)), ">=", 2
        ),
        MetricCompare(MetricCall("max", "backpressure_steps", "backpressure_steps"), ">=", 2),
    ):
        assert _ids(res.filter_grid(where).points) == p23
    assert _ids(
        res.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricCall("abs", MetricBinary("-", "backpressure_steps", 2))),
                "<=",
                0,
            )
        ).points
    ) == p23

    # 3) first_kill_step 在 P1 / P2 / P3 为 None：改写后的 MetricNeg / 双重取反 / 同参消去仍会撞 None
    for where in (
        MetricCompare(MetricBinary("*", "first_kill_step", -1), "<=", -2),
        MetricCompare(MetricNeg(MetricNeg("first_kill_step")), "==", 2),
        MetricCompare(MetricCall("min", "first_kill_step", "first_kill_step"), "==", 2),
    ):
        assert _val_err(lambda w=where: res.filter_grid(w)) == (
            "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
        )

    # 4) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]


def test_negate_call_simplify_on_walkthrough_o_and_p_memcg():
    """走查 JL：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上「×÷ -1 / 双重取反 / 标量函数」化简。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = _ids(opt)
    axes_o = (BG_HIGH, ZRAM)
    o35 = (id(opt[3]), id(opt[5]))

    for where in (
        MetricCompare(MetricBinary("*", "free_kb", -1), "<=", -3_200),
        MetricCompare(MetricBinary("/", "free_kb", -1), "<=", -3_200),
        MetricCompare(MetricBinary("*", -1, "free_kb"), "<=", -3_200),
        MetricCompare(MetricNeg(MetricNeg("free_kb")), ">=", 3_200),
        MetricCompare(MetricBinary("-", 0, MetricBinary("*", "free_kb", -1)), ">=", 3_200),
        MetricCompare(MetricBinary("-", 0, MetricBinary("-", 0, "free_kb")), ">=", 3_200),
        MetricCompare(MetricCall("min", "free_kb", "free_kb"), ">=", 3_200),
        MetricCompare(MetricCall("max", "free_kb", "free_kb"), ">=", 3_200),
    ):
        got = og.filter_grid(where)
        assert isinstance(got, MemcgWhatIfResult) and got is not og
        assert _ids(got.points) == o35
        assert got.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert got.values("free_kb") == [3_350, 3_200]
    for where in (
        MetricCompare(
            MetricCall("abs", MetricCall("abs", MetricBinary("-", "free_kb", 2_700))), ">=", 400
        ),
        MetricCompare(
            MetricCall("floor", MetricCall("floor", MetricBinary("/", "free_kb", 1_000))), ">=", 3
        ),
        MetricCompare(
            MetricCall("ceil", MetricCall("ceil", MetricBinary("/", "free_kb", 1_000))), ">=", 4
        ),
    ):
        assert _ids(og.filter_grid(where).points) == o35
    assert _ids(
        og.filter_grid(MetricCompare(MetricCall("max", "free_kb", "free_kb"), "<=", 2_900)).points
    ) == (id(opt[0]), id(opt[1]), id(opt[2]), id(opt[4]))
    assert describe_filter(MetricCompare(MetricBinary("*", "free_kb", -1), "<=", -3_200)) == (
        "-free_kb <= -3200"
    )

    # 聚合输入化简：avg_by((BG_HIGH, ZRAM), free_kb * -1) → 输入 MetricNeg("free_kb")，<= -3200 → O3 / O5
    raw_o = MetricGroupAggregate("avg_by", axes_o, MetricBinary("*", "free_kb", -1))
    assert fold_constants(raw_o) == MetricGroupAggregate("avg_by", axes_o, MetricNeg("free_kb"))
    agg_o = og.filter_grid(MetricCompare(raw_o, "<=", -3_200))
    assert _ids(agg_o.points) == o35
    assert agg_o.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}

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
        MetricCompare(MetricBinary("*", "free_kb", -1), "<=", -3_450),
        MetricCompare(MetricCall("min", "free_kb", "free_kb"), ">=", 3_450),
        MetricCompare(
            MetricCall("abs", MetricCall("abs", MetricBinary("-", "free_kb", 3_250))), ">=", 200
        ),
        MetricCompare(MetricNeg(MetricNeg("free_kb")), ">=", 3_450),
    ):
        assert _ids(pg.filter_grid(where).points) == p23
    assert _ids(
        pg.filter_grid(MetricCompare(MetricCall("max", "free_kb", "free_kb"), "<=", 3_375)).points
    ) == (id(ppt[0]), id(ppt[1]), id(ppt[4]), id(ppt[5]))
    for where in (
        MetricCompare(MetricBinary("*", "first_oom_kill_step", -1), "<=", -3),
        MetricCompare(MetricCall("min", "first_oom_kill_step", "first_oom_kill_step"), "==", 3),
        MetricCompare(MetricNeg(MetricNeg("first_oom_kill_step")), "==", 3),
    ):
        assert _val_err(lambda w=where: pg.filter_grid(w)) == (
            "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
        )
    # 聚合输入在 P 上同样化简：avg_by((APP_MAX, CR), free_kb * -1) <= -3450 → P2 / P3
    raw_p = MetricGroupAggregate("avg_by", axes_p, MetricBinary("*", "free_kb", -1))
    assert fold_constants(raw_p) == MetricGroupAggregate("avg_by", axes_p, MetricNeg("free_kb"))
    assert _ids(pg.filter_grid(MetricCompare(raw_p, "<=", -3_450)).points) == p23

    # 原网格不变
    assert len(og) == 6 and len(pg) == 6
    assert _ids(og.points) == all_o and _ids(pg.points) == all_p
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_negate_call_simplify_on_cost_benefit_reports():
    """走查 JM：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上的化简。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    hi23 = (id(r2), id(r3))

    got_neg = cb.filter_grid(MetricCompare(MetricBinary("*", "peak_some", -1), "<=", -30))
    assert isinstance(got_neg, CostBenefitReport) and got_neg is not cb
    assert _ids(got_neg.rows) == hi23
    assert _ids(got_neg.grid.points) == (id(g2), id(g3))
    assert got_neg.some_thresholds == (20.0,)
    assert got_neg.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in got_neg.rows] == [30.0, 33.0]
    assert describe_filter(MetricCompare(MetricBinary("*", "peak_some", -1), "<=", -30)) == (
        "-peak_some <= -30"
    )
    for where in (
        MetricCompare(MetricCall("min", "peak_some", "peak_some"), ">=", 30),
        MetricCompare(MetricNeg(MetricNeg("peak_some")), ">=", 30),
        MetricCompare(
            MetricCall("abs", MetricCall("abs", MetricBinary("-", "peak_some", 26))), ">=", 4
        ),
        MetricCompare(
            MetricCall("floor", MetricCall("floor", MetricBinary("/", "peak_some", 10))), ">=", 3
        ),
    ):
        got = cb.filter_grid(where)
        assert _ids(got.rows) == hi23
        assert got.some_thresholds == (20.0,)
        assert got.swap_cost_some_per_mb == (0.0, 2.56)
    assert _ids(
        cb.filter_grid(MetricCompare(MetricCall("max", "peak_some", "peak_some"), "<=", 26)).rows
    ) == (id(r0), id(r1))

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
        MetricCompare(MetricBinary("*", "compress_ms", -1), "<=", -3.0),
        MetricCompare(MetricNeg(MetricNeg("compress_ms")), ">=", 3.0),
        MetricCompare(MetricCall("min", "compress_ms", "compress_ms"), ">", 0),
        MetricCompare(MetricCall("abs", MetricCall("abs", "compress_ms")), ">=", 3.0),
        MetricCompare(MetricCall("max", "compress_ms", "compress_ms"), ">", 0),
    ):
        got = mq.filter_grid(where)
        assert isinstance(got, MemcgCostBenefitReport) and got is not mq
        assert _ids(got.rows) == q7_11
        assert _ids(got.grid.points) == (id(GP[7]), id(GP[11]))
        assert got.high_kb == (1_000, 1_600)
        assert got.zram_limit_kb == (1_000,)
        assert got.compress_ms_per_mb == (5.12,)
        assert [r.compress_ms for r in got.rows] == [4.5, 3.0]
    for where in (
        MetricCompare(MetricBinary("*", "total_reclaimed_kb", -1), "<=", -1_100),
        MetricCompare(MetricCall("min", "total_reclaimed_kb", "total_reclaimed_kb"), ">=", 1_100),
    ):
        got = mq.filter_grid(where)
        assert _ids(got.rows) == q6_7
        assert _ids(got.grid.points) == (id(GP[6]), id(GP[7]))
        assert got.high_kb == (1_000,)
        assert got.zram_limit_kb == (1_000,)
        assert got.compress_ms_per_mb == (0.0, 5.12)
        assert [r.total_reclaimed_kb for r in got.rows] == [1_100, 1_100]
    assert _ids(
        mq.filter_grid(
            MetricCompare(
                MetricCall(
                    "ceil",
                    MetricCall("ceil", MetricBinary("/", "total_reclaimed_kb", 400)),
                ),
                ">=",
                3,
            )
        ).rows
    ) == q6_7

    # 聚合输入化简：avg_by((BG_HIGH, ZRAM), compress_ms * -1) <= -2.25 → 行 6 / 7
    raw_q = MetricGroupAggregate("avg_by", axes_q, MetricBinary("*", "compress_ms", -1))
    assert fold_constants(raw_q) == MetricGroupAggregate("avg_by", axes_q, MetricNeg("compress_ms"))
    got_avg = mq.filter_grid(MetricCompare(raw_q, "<=", -2.25))
    assert _ids(got_avg.rows) == q6_7
    assert _ids(got_avg.grid.points) == (id(GP[6]), id(GP[7]))
    assert got_avg.high_kb == (1_000,)
    assert got_avg.zram_limit_kb == (1_000,)
    assert got_avg.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in got_avg.rows] == [0.0, 4.5]

    # 原报告不变
    assert len(cb) == 4 and _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert len(mq) == 12 and _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_negate_call_simplify_on_global_whatif_and_report():
    """走查 JN：整机联动 CP 2×2 子网格与 DI 3 行报告上「×÷ -1 / 双重取反 / 标量函数」化简。"""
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
        MetricCompare(MetricBinary("*", "lmkd_kills", -1), "<=", -2),
        MetricCompare(MetricCall("max", "lmkd_kills", "lmkd_kills"), ">=", 2),
    ):
        got = res.filter_grid(where)
        assert isinstance(got, MemcgGlobalWhatIfResult) and got is not res
        assert _ids(got.points) == lo01
        assert got.axis_names == res.axis_names
        assert got.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
        assert got.values("lmkd_kills") == [2, 2]
        assert got.values("lmkd_blocked_steps") == [0, 2]
    for where in (
        MetricCompare(MetricCall("min", "lmkd_blocked_steps", "lmkd_blocked_steps"), ">=", 3),
        MetricCompare(MetricNeg(MetricNeg("lmkd_blocked_steps")), ">=", 3),
        MetricCompare(MetricBinary("*", -1, "lmkd_blocked_steps"), "<=", -3),
        MetricCompare(MetricBinary("/", "lmkd_blocked_steps", -1), "<=", -3),
    ):
        got = res.filter_grid(where)
        assert _ids(got.points) == hi23
        assert got.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
        assert _cp_params(got) == [(850, 0), (850, 1000)]
        assert got.values("lmkd_blocked_steps") == [3, 3]
    assert _ids(
        res.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricCall("abs", MetricBinary("-", "lmkd_blocked_steps", 2))),
                ">=",
                1,
            )
        ).points
    ) == (id(pts[0]), id(pts[2]), id(pts[3]))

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

    for where in (
        MetricCompare(MetricBinary("*", "lmkd_blocked_steps", -1), "<=", -2),
        MetricCompare(MetricNeg(MetricNeg("lmkd_blocked_steps")), ">=", 2),
        MetricCompare(MetricCall("min", "lmkd_blocked_steps", "lmkd_blocked_steps"), ">=", 2),
        MetricCompare(MetricCall("abs", MetricCall("abs", "lmkd_blocked_steps")), ">=", 2),
    ):
        got = rep.filter_grid(where)
        assert isinstance(got, MemcgGlobalCostBenefitReport) and got is not rep
        assert _ids(got.rows) == r12
        assert _ids(got.grid.points) == (id(GP[1]), id(GP[2]))
        assert got.lmkd_kill_timeout_ms == (1_000, 2_000)
        assert got.low_kb == (500,)
        assert got.protect_low == (True,)
        assert [r.lmkd_blocked_steps for r in got.rows] == [2, 3]
    for where in (
        MetricCompare(MetricCall("max", "lmkd_kills", "lmkd_kills"), ">=", 2),
        MetricCompare(MetricBinary("/", "lmkd_kills", -1), "<=", -2),
    ):
        got = rep.filter_grid(where)
        assert _ids(got.rows) == r01
        assert _ids(got.grid.points) == (id(GP[0]), id(GP[1]))
        assert got.lmkd_kill_timeout_ms == (0, 1_000)
        assert [r.lmkd_kills for r in got.rows] == [2, 2]
    only_r2 = rep.filter_grid(MetricCompare(MetricBinary("*", -1, "lmkd_blocked_steps"), "<=", -3))
    assert _ids(only_r2.rows) == (id(R[2]),)
    assert only_r2.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in only_r2.rows] == [3]

    # 空结果文案回显化简后的条件（双重取反消去 → lmkd_kills >= 3）
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(MetricNeg(MetricNeg("lmkd_kills")), ">=", 3))
    ) == "按指标条件 lmkd_kills >= 3 过滤后没有任何行（当前子报告共 3 行）"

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


def test_negate_call_simplify_edges_and_custom_axis_getter():
    """走查 JO：合成 6 点表 / 自定义 axis_getter / 报错点表上「×÷ -1 / 双重取反 / 标量函数」化简。"""
    pts = _group_points()
    edge = _multi_edge_points()
    edge_all = ["ok1", "ok2", "nil1", "nil2", "one1", "one2"]
    neg_dict = {("X", 1): -6.0, ("X", 2): -8.0, ("Y", 1): -5.5, ("Y", 2): -4.0}

    # 1) 分组输入化简：avg_by((g, h), kills * -1) → 输入 MetricNeg("kills")
    neg_agg = MetricGroupAggregate("avg_by", ("g", "h"), MetricNeg("kills"))
    raw_neg = MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "kills", -1))
    assert fold_constants(raw_neg) == neg_agg
    assert _group_val(neg_agg, pts) == neg_dict
    got_raw = compute_aggregates(MetricCompare(raw_neg, ">=", 0), pts, metric_getter=_synth_getter)
    assert list(got_raw) == [neg_agg]
    assert got_raw[neg_agg] == neg_dict
    # kills >= avg_by((g, h), kills * -1) 全 6 点通过（均值为负）
    assert _pure_ids(pts, MetricCompare("kills", ">=", raw_neg)) == ["a", "b", "c", "d", "e", "f"]
    # 输入 steps * -1 → MetricNeg("steps")
    assert fold_constants(
        MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("*", "steps", -1))
    ) == MetricGroupAggregate("avg_by", ("g", "h"), MetricNeg("steps"))

    # 2) 一元幂等 / 同参消去 / 乘法交换位置
    assert _pure_ids(
        pts, MetricCompare(MetricCall("min", "kills", MetricBinary("+", "kills", 0)), ">=", 8)
    ) == ["b", "c"]
    assert _pure_ids(
        pts,
        MetricCompare(
            MetricCall("max", MetricBinary("+", "kills", "steps"), MetricBinary("+", "kills", "steps")),
            ">=",
            13,
        ),
    ) == ["b"]

    # 3) 自定义 axis_getter：avg_by((g, h), kills / -1) 在 _flat_axis_points 上
    flat = _flat_axis_points()
    flat_axis = lambda p, name: p.summary[name]
    folded_flat = fold_constants(
        MetricGroupAggregate("avg_by", ("g", "h"), MetricBinary("/", "kills", -1))
    )
    assert folded_flat == neg_agg
    assert _group_val(folded_flat, flat, axis_getter=flat_axis) == {
        ("X", 1): -6.0, ("X", 2): -4.0, ("Y", 1): -6.0,
    }

    # 4) describe_filter 回显化简后的条件
    assert describe_filter(MetricCompare(MetricBinary("*", "kills", -1), ">=", -8)) == "-kills >= -8"
    assert describe_filter(MetricCompare(MetricCall("min", "kills", "kills"), ">=", 8)) == "kills >= 8"
    assert describe_filter(
        MetricCompare(MetricCall("abs", MetricCall("abs", "kills")), ">=", 8)
    ) == "abs(kills) >= 8"

    # 5) 同参 min(zero, zero) → "zero"，在 _multi_edge_points 全 6 点成立
    assert fold_constants(MetricCall("min", "zero", "zero")) == "zero"
    assert _pure_ids(edge, MetricCompare(MetricCall("min", "zero", "zero"), ">=", 0)) == edge_all
    assert _pure_ids(edge, MetricCompare(MetricCall("max", "zero", "zero"), "<=", 0)) == edge_all
