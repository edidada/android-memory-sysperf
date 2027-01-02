"""常量折叠与整除 `//`（7.59；knowledge/04 第 4.44 节）。

7.58 报告 §6 遗留第 3 条挂着「算术 / 聚合节点仍缺常量折叠与 `//`」。7.59 补上：

- `FILTER_ARITH_OPS = ("+", "-", "*", "/", "//", "%", "**")`：`//` 是 Python 向下取整整除（`_binary_value`，结果 `float`），
  右侧为 0 报 `算术表达式整除的除数不能为 0`；未知算术运算符文案的可选列表随之变成七个（示例从 `'//'` 换成 `'^'`）；
- 新增公开纯函数 `fold_constants(node)`（六个结果类模块同样导出）：算术操作数（`MetricBinary` / `MetricCall` / `MetricNeg`）
  与聚合节点走 `_fold_operand` 自底向上折叠 —— 只在两侧（或全部实参）都是数值常量（`int` / `float`，`bool` 不算）时求值，结果恒为
  `float` 且必须有限；求值报错（`1 / 0`、`sqrt(-4)`、`clamp(1, 5, 2)`、`0 ** -2`）或结果非有限（`1e308 * 10`）时保持原节点
  不折叠（报错仍留到求值期）；聚合类节点的 `metric` 输入只折内部子式、整体折成常量时原样保留（`_fold_aggregate_input`），
  `weight` 可折成常量；`MetricCompare` 两侧都是常量时不折成布尔常量；
- `normalize_filter(where)` 归一出表达式后自动调用 `_fold_constants_expr` 折叠整棵树（未变化时返回原对象，幂等），
  因此 `describe_filter` / `check_filter_expr` / `filter_by_metrics` / `compute_aggregates` 与六个 `filter_grid` 一行不改即自动折叠。

走查 IT ~ IX（对应 knowledge/04 4.44.1）。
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
    FILTER_ARITH_OPS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBetween,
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
    MetricWhere,
    _arith_value,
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
# 合成点表与助手（与 test_filter_group_weighted_quantile 的 a ~ f 同口径）
# ---------------------------------------------------------------------------


def _synth_points():
    rows = [
        ("a", {"n": 0, "g": "X", "h": 1}, {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"n": 1, "g": "X", "h": 2}, {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"n": 2, "g": "Y", "h": 1}, {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
        ("d", {"n": 3, "g": "Y", "h": 2}, {"kills": 4, "reclaimed": 0, "steps": 4, "free": 8}),
        ("e", {"n": 4, "g": "X", "h": 1}, {"kills": 7, "reclaimed": 2, "steps": 1, "free": 6}),
        ("f", {"n": 5, "g": "Y", "h": 1}, {"kills": 2, "reclaimed": 5, "steps": 3, "free": 9}),
    ]
    return [SimpleNamespace(name=n, params=p, summary=s) for n, p, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _pure_ids(points, where):
    kept = filter_by_metrics(points, where, metric_getter=_synth_getter)
    return _names(kept)


# ---------------------------------------------------------------------------
# 7.59：常量折叠与整除 `//`
# ---------------------------------------------------------------------------


def test_fold_constants_pure_layer():
    """走查 IT：纯层（导出 / `//` 构造与求值 / `fold_constants` 折叠口径 / `normalize_filter` 自动折叠 / 报错保持 / 纯层过滤）。"""
    # 1) FILTER_ARITH_OPS 七元组、六个结果类模块同一对象导出 fold_constants
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert mgf.FILTER_ARITH_OPS == FILTER_ARITH_OPS
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.fold_constants is fold_constants

    # 2) `//` 构造 / 校验
    for op in FILTER_ARITH_OPS:
        assert MetricBinary(op, "kills", 2).op == op
    node = MetricBinary("//", 7, 2)
    assert node.op == "//" and node.left == 7 and node.right == 2
    assert MetricBinary("//", "kills", 2) == MetricBinary("//", "kills", 2)
    assert _val_err(lambda: MetricBinary("^", 1, 2)) == (
        "未知算术运算符 '^'（可选: '+', '-', '*', '/', '//', '%', '**'）"
    )
    assert _val_err(lambda: MetricBinary("//", 1, "")) == "算术表达式里的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricBinary("//", 1, True)) == "算术表达式操作数不能是 bool，得到 True"
    assert _val_err(lambda: MetricBinary("//", 1, None)) == (
        "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )

    # 3) `//` 求值（Python 向下取整）
    pts = _synth_points()
    getter = _synth_getter

    def v(operand, point=None):
        return _arith_value(operand, pts[0] if point is None else point, getter)

    assert v(MetricBinary("//", "kills", 2)) == 2.0  # 5 // 2
    assert v(MetricBinary("//", "kills", 2), pts[1]) == 4.0  # 8 // 2
    assert v(MetricBinary("//", "kills", 2), pts[2]) == 4.0  # 9 // 2
    assert v(MetricBinary("//", "kills", 2), pts[5]) == 1.0  # 2 // 2
    assert v(MetricBinary("//", MetricNeg("kills"), 2), pts[0]) == -3.0  # -5 // 2
    assert v(MetricBinary("//", MetricNeg("kills"), 2), pts[2]) == -5.0  # -9 // 2
    assert v(MetricBinary("//", MetricNeg("kills"), 2), pts[3]) == -2.0  # -4 // 2
    assert v(MetricBinary("//", MetricNeg("steps"), 2), pts[0]) == -1.0  # -2 // 2
    assert v(MetricBinary("//", "steps", MetricNeg(2)), pts[0]) == -1.0  # 2 // -2
    assert v(MetricBinary("//", "free", 3), pts[1]) == 1.0  # 3 // 3
    assert v(MetricBinary("//", "free", 4), pts[0]) == 2.0  # 10 // 4
    assert v(MetricBinary("//", "free", 4), pts[1]) == 0.0  # 3 // 4
    assert v(MetricBinary("//", "reclaimed", 2), pts[3]) == 0.0  # 0 // 2
    assert v(MetricBinary("//", 7, 2)) == 3.0
    assert v(MetricBinary("//", -7, 2)) == -4.0
    assert v(MetricBinary("//", 7, -2)) == -4.0
    assert v(MetricBinary("//", -7, -2)) == 3.0
    assert v(MetricBinary("//", 7.5, 2.5)) == 3.0
    assert v(MetricBinary("//", 10, 4)) == 2.0
    assert v(MetricBinary("//", 1, 0.5)) == 2.0
    assert v(MetricBinary("//", 0, 5)) == 0.0
    assert _val_err(lambda: v(MetricBinary("//", "kills", 0))) == "算术表达式整除的除数不能为 0"
    assert _val_err(lambda: v(MetricBinary("//", 1.5, 0.0))) == "算术表达式整除的除数不能为 0"
    assert _val_err(lambda: v(MetricBinary("//", 1.0, MetricNeg(0)))) == (
        "算术表达式整除的除数不能为 0"
    )
    assert _describe_arith(MetricBinary("//", "kills", 2)) == "(kills // 2)"
    assert describe_filter(MetricCompare(MetricBinary("//", "kills", 2), ">=", 1)) == (
        "(kills // 2) >= 1"
    )

    # 4) fold_constants：常量 / 节点原样、四则与 // % ** 折叠
    assert fold_constants(None) is None
    assert fold_constants([]) is None
    assert fold_constants(5) == 5 and isinstance(fold_constants(5), int)
    where = MetricWhere("kills", ">=", 2)
    assert fold_constants(where) is where
    rng = MetricBetween("kills", 1, 3)
    assert fold_constants(rng) is rng
    plain = MetricCompare("kills", ">=", 1)
    assert fold_constants(plain) is plain
    assert normalize_filter(plain) is plain

    plus = fold_constants(MetricBinary("+", 1, 2))
    assert plus == 3.0 and isinstance(plus, float)
    assert fold_constants(MetricBinary("-", 1, 3)) == -2.0
    assert fold_constants(MetricBinary("*", 2.5, 4)) == 10.0
    assert fold_constants(MetricBinary("/", 7, 2)) == 3.5
    assert fold_constants(MetricBinary("//", 7, 2)) == 3.0
    assert fold_constants(MetricBinary("//", -7, 2)) == -4.0
    assert fold_constants(MetricBinary("%", 7, 3)) == 1.0
    assert fold_constants(MetricBinary("**", 2, 10)) == 1024.0
    assert fold_constants(MetricBinary("**", 2, -2)) == 0.25
    assert fold_constants(MetricBinary("**", 0, 0)) == 1.0
    assert fold_constants(MetricNeg(2.5)) == -2.5
    assert fold_constants(MetricNeg(-2.5)) == 2.5
    assert fold_constants(MetricNeg(0)) == 0.0
    assert repr(fold_constants(MetricNeg(0))) == "-0.0"
    assert fold_constants(MetricNeg(MetricNeg(3))) == 3.0
    assert fold_constants(MetricCall("abs", -3)) == 3.0
    assert fold_constants(MetricCall("round", 2.5)) == 2.0
    assert fold_constants(MetricCall("round", 3.5)) == 4.0
    assert fold_constants(MetricCall("floor", 2.9)) == 2.0
    assert fold_constants(MetricCall("ceil", 2.1)) == 3.0
    assert fold_constants(MetricCall("sqrt", 9)) == 3.0
    assert fold_constants(MetricCall("min", 3, 5)) == 3.0
    assert fold_constants(MetricCall("max", 3, 5)) == 5.0
    assert fold_constants(MetricCall("clamp", 5, 0, 2)) == 2.0
    assert fold_constants(MetricCall("clamp", -1, 0, 2)) == 0.0

    # 部分折叠 / 嵌套折叠
    n1 = fold_constants(MetricBinary("+", MetricBinary("*", 2, 3), "kills"))
    assert n1 == MetricBinary("+", 6.0, "kills")
    assert isinstance(n1, MetricBinary) and n1.right == "kills"
    assert fold_constants(MetricBinary("+", "kills", MetricCall("max", 1, 2))) == MetricBinary(
        "+", "kills", 2.0
    )
    n3 = fold_constants(
        MetricCompare(MetricBinary("+", MetricBinary("*", 2, 3), MetricNeg(-1)), ">=", "kills")
    )
    assert n3 == MetricCompare(7.0, ">=", "kills")
    assert fold_constants(
        MetricBinary("+", MetricBinary("//", 7, 2), MetricCall("sqrt", 16))
    ) == 7.0  # 两侧子式先折成 3.0 / 4.0，再整体折成 7.0
    assert fold_constants(MetricBinary("+", MetricBinary("//", 7, 2), "kills")) == MetricBinary(
        "+", 3.0, "kills"
    )
    assert fold_constants(MetricNeg(MetricBinary("//", "kills", 2))) == MetricNeg(
        MetricBinary("//", "kills", 2)
    )
    assert fold_constants(MetricNeg(MetricBinary("-", 7, 2))) == -5.0  # -(7 - 2)

    # 幂等
    folded = fold_constants(MetricCompare(MetricBinary("/", 1, 2), "==", 0.5))
    assert folded == MetricCompare(0.5, "==", 0.5)
    assert fold_constants(folded) is folded

    # 5) normalize_filter 自动折叠 / describe / check_filter_expr
    assert normalize_filter(MetricCompare(MetricBinary("/", 1, 2), "==", 0.5)) == MetricCompare(
        0.5, "==", 0.5
    )
    assert describe_filter(MetricCompare(MetricBinary("/", 1, 2), "==", 0.5)) == "0.5 == 0.5"
    assert check_filter_expr(MetricCompare(MetricBinary("-", 10, 3), "<=", "kills")) == (
        MetricCompare(7.0, "<=", "kills")
    )
    not_node = normalize_filter(MetricNot(MetricCompare(MetricBinary("+", 1, 2), ">", "kills")))
    assert not_node == MetricNot(MetricCompare(3.0, ">", "kills"))
    assert describe_filter(not_node) == "非(3.0 > kills)"
    all_node = normalize_filter(
        {"all": [MetricCompare(MetricBinary("+", 1, 2), ">", "kills"), ("steps", ">=", 1)]}
    )
    assert all_node == MetricAll(
        (MetricCompare(3.0, ">", "kills"), MetricWhere("steps", ">=", 1))
    )
    assert describe_filter(all_node) == "3.0 > kills 且 steps >= 1"
    assert fold_constants(
        {"all": [MetricCompare(MetricBinary("+", 1, 2), ">", "kills"), ("steps", ">=", 1)]}
    ) == MetricAll((MetricCompare(3.0, ">", "kills"), MetricWhere("steps", ">=", 1)))
    assert normalize_filter(MetricAny((MetricCompare(MetricBinary("//", 7, 2), "==", "steps"),))) == (
        MetricAny((MetricCompare(3.0, "==", "steps"),))
    )

    # 6) 折不了的保持原节点（报错留到求值期；结果非有限也不折）
    div0 = MetricBinary("/", 1, 0)
    assert fold_constants(div0) is div0
    mod0 = MetricBinary("%", 1, 0)
    assert fold_constants(mod0) is mod0
    idiv0 = MetricBinary("//", 1, 0)
    assert fold_constants(idiv0) is idiv0
    pow_bad = MetricBinary("**", 0, -2)
    assert fold_constants(pow_bad) is pow_bad
    sqrt_bad = MetricCall("sqrt", -4)
    assert fold_constants(sqrt_bad) is sqrt_bad
    clamp_bad = MetricCall("clamp", 1, 5, 2)
    assert fold_constants(clamp_bad) is clamp_bad
    inf_node = MetricBinary("*", 1e308, 10)
    assert fold_constants(inf_node) is inf_node
    inf_sum = MetricBinary("+", 1e308, 1e308)
    assert fold_constants(inf_sum) is inf_sum
    assert _val_err(
        lambda: filter_by_metrics(
            pts, MetricCompare(MetricBinary("/", 1, 0), ">=", 1), metric_getter=getter
        )
    ) == "算术表达式除数不能为 0"
    assert _val_err(
        lambda: filter_by_metrics(
            pts, MetricCompare(MetricBinary("//", 1, 0), ">=", 1), metric_getter=getter
        )
    ) == "算术表达式整除的除数不能为 0"
    assert _val_err(
        lambda: filter_by_metrics(
            pts, MetricCompare(MetricCall("sqrt", -4), ">=", 0), metric_getter=getter
        )
    ) == "算术函数 'sqrt' 的参数不能为负，得到 -4.0"
    assert _val_err(
        lambda: filter_by_metrics(
            pts, MetricCompare(MetricCall("clamp", 1, 5, 2), ">=", 0), metric_getter=getter
        )
    ) == "算术函数 'clamp' 的下界 5.0 不能大于上界 2.0"

    # 7) 聚合类节点：metric 输入只折内部子式（整体折成常量时原样保留），weight 可折成常量
    agg = MetricAggregate("avg", MetricCall("abs", -3))
    assert fold_constants(agg) is agg
    agg2 = MetricAggregate("avg", MetricBinary("+", MetricBinary("+", 1, 2), "kills"))
    assert fold_constants(agg2) == MetricAggregate("avg", MetricBinary("+", 3.0, "kills"))
    qnt = MetricQuantile(MetricNeg(-5), 50)
    assert fold_constants(qnt) is qnt
    qnt2 = MetricQuantile(MetricBinary("+", MetricNeg(-5), "kills"), 50)
    assert fold_constants(qnt2) == MetricQuantile(MetricBinary("+", 5.0, "kills"), 50)
    w = MetricWeighted("wavg", "kills", MetricNeg(-2))
    assert fold_constants(w) == MetricWeighted("wavg", "kills", 2.0)
    gw = MetricGroupWeightedQuantile("g", "kills", MetricBinary("+", 1, 2), 50)
    assert fold_constants(gw) == MetricGroupWeightedQuantile("g", "kills", 3.0, 50)
    gwq_input = MetricGroupWeightedQuantile("g", MetricBinary("*", 2, 3), 1, 50)
    assert fold_constants(gwq_input) is gwq_input
    gw_a = MetricGroupAggregate("avg_by", "g", MetricCall("abs", -4))
    assert fold_constants(gw_a) is gw_a
    gwa2 = MetricGroupAggregate("avg_by", "g", MetricBinary("-", "kills", MetricBinary("+", 1, 1)))
    assert fold_constants(gwa2) == MetricGroupAggregate(
        "avg_by", "g", MetricBinary("-", "kills", 2.0)
    )
    gq = MetricGroupQuantile("g", MetricBinary("+", "kills", MetricBinary("*", 2, 2)), 90)
    assert fold_constants(gq) == MetricGroupQuantile("g", MetricBinary("+", "kills", 4.0), 90)
    gw_two = MetricGroupWeighted("wavg_by", "g", "kills", MetricCall("abs", -2))
    assert fold_constants(gw_two) == MetricGroupWeighted("wavg_by", "g", "kills", 2.0)
    gw_neg = MetricGroupWeightedQuantile("g", "kills", "steps", 50)
    assert fold_constants(gw_neg) is gw_neg

    # 聚合输入内的常量子式在 compute_aggregates 归一后生效：kills + (1 + 2)
    agg3 = MetricAggregate("avg", MetricBinary("+", MetricBinary("+", 1, 2), "kills"))
    got = compute_aggregates(MetricCompare(agg3, ">=", 0), pts, metric_getter=getter)
    folded_agg = MetricAggregate("avg", MetricBinary("+", 3.0, "kills"))
    assert list(got) == [folded_agg]
    assert math.isclose(got[folded_agg], 53.0 / 6.0)

    # 8) 纯层过滤：// 与常量折叠
    assert _pure_ids(pts, MetricCompare(MetricBinary("//", "kills", 2), ">=", 4)) == ["b", "c"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("//", "kills", 2), "==", 2)) == ["a", "d"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("//", "kills", 4), "==", 0)) == ["f"]
    assert _pure_ids(pts, MetricCompare(MetricBinary("//", 7, 2), "==", "steps")) == ["f"]
    assert _pure_ids(pts, MetricCompare("kills", ">=", MetricBinary("//", 10, 2))) == [
        "a",
        "b",
        "c",
        "e",
    ]
    assert _pure_ids(pts, MetricCompare("reclaimed", "<=", MetricBinary("//", 5, 2))) == [
        "d",
        "e",
    ]
    assert _pure_ids(
        pts, MetricCompare(MetricBinary("//", MetricNeg("kills"), 2), ">=", -2)
    ) == ["d", "f"]
    assert _pure_ids(
        pts, MetricCompare(MetricBinary("//", MetricNeg("kills"), 2), "<", 0)
    ) == ["a", "b", "c", "d", "e", "f"]
    assert _pure_ids(
        pts, MetricCompare(MetricBinary("*", MetricBinary("+", 1, 2), 2), ">", "steps")
    ) == ["a", "b", "c", "d", "e", "f"]
    assert describe_filter(
        MetricCompare(MetricBinary("//", "kills", 2), ">=", MetricBinary("+", 1, 3))
    ) == "(kills // 2) >= 4.0"
    assert _val_err(
        lambda: _pure_ids(pts, MetricCompare(MetricBinary("//", "bogus", 2), ">=", 1))
    ) == "未知指标 'bogus'"
    assert _val_err(
        lambda: filter_by_metrics(
            pts, MetricCompare(MetricBinary("//", "kills", 0), ">=", 0), metric_getter=getter
        )
    ) == "算术表达式整除的除数不能为 0"
    assert _pure_ids(pts, MetricCompare("kills", "<", MetricBinary("//", 0, 1))) == []


def test_fold_constants_on_walkthrough_d_lmkd():
    """走查 IU：走查 D 2×2 `lmkd_whatif`（4 点）上的整除 `//` 与常量折叠。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) reclaimed_file_kb // 100 >= 8 → P2 / P3
    w1 = MetricCompare(MetricBinary("//", "reclaimed_file_kb", 100), ">=", 8)
    ge = res.filter_grid(w1)
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[2]), id(pts[3]))
    assert ge.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge.values("reclaimed_file_kb") == [800, 800]
    assert describe_filter(w1) == "(reclaimed_file_kb // 100) >= 8"

    # 2) kills > (1 // 2) → 折叠成 kills > 0.0 → 仅 P0
    w2 = MetricCompare("kills", ">", MetricBinary("//", 1, 2))
    gt = res.filter_grid(w2)
    assert _ids(gt.points) == (id(pts[0]),)
    assert gt.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert gt.values("kills") == [1]
    assert describe_filter(w2) == "kills > 0.0"

    # 3) (reclaimed_file_kb // (50 + 50)) == (2 * 4) → 两侧常量都折 → P2 / P3
    w3 = MetricCompare(
        MetricBinary("//", "reclaimed_file_kb", MetricBinary("+", 50, 50)),
        "==",
        MetricBinary("*", 2, 4),
    )
    assert describe_filter(w3) == "(reclaimed_file_kb // 100.0) == 8.0"
    ge3 = res.filter_grid(w3)
    assert _ids(ge3.points) == (id(pts[2]), id(pts[3]))

    # 4) (backpressure_steps // 2) == (1 / 1) → P2 / P3；<= (5 // 2) → 全 4 点
    w4 = MetricCompare(MetricBinary("//", "backpressure_steps", 2), "==", MetricBinary("/", 1, 1))
    assert describe_filter(w4) == "(backpressure_steps // 2) == 1.0"
    assert _ids(res.filter_grid(w4).points) == (id(pts[2]), id(pts[3]))
    w5 = MetricCompare("backpressure_steps", "<=", MetricBinary("//", 5, 2))
    assert describe_filter(w5) == "backpressure_steps <= 2.0"
    ge5 = res.filter_grid(w5)
    assert _ids(ge5.points) == all_ids
    assert ge5.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 5) (-kills // 2) < 0 → 仅 P0（-1 // 2 == -1.0）
    w6 = MetricCompare(MetricBinary("//", MetricNeg("kills"), 2), "<", 0)
    assert describe_filter(w6) == "(-kills // 2) < 0"
    assert _ids(res.filter_grid(w6).points) == (id(pts[0]),)

    # 6) 折不了的保持求值期报错 / 未知指标 / 空结果
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "kills", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "nope", 2), ">=", 0))
    ) == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "reclaimed_file_kb", 100), ">", 8))
    ) == "按指标条件 (reclaimed_file_kb // 100) > 8 过滤后没有任何点（当前网格共 4 个点）"

    # 7) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]


def test_fold_constants_on_walkthrough_o_and_p_memcg():
    """走查 IV：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上的整除 `//` 与常量折叠。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)

    # 1) free_kb // 100 == 29 → O2 / O4
    ow1 = MetricCompare(MetricBinary("//", "free_kb", 100), "==", 29)
    oge1 = og.filter_grid(ow1)
    assert isinstance(oge1, MemcgWhatIfResult) and oge1 is not og
    assert _ids(oge1.points) == (id(opt[2]), id(opt[4]))
    assert oge1.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert oge1.values("free_kb") == [2_900, 2_900]
    assert describe_filter(ow1) == "(free_kb // 100) == 29"

    # 2) free_kb >= ((3 * 1000) + 50) → 3050.0 → O3 / O5
    ow2 = MetricCompare("free_kb", ">=", MetricBinary("+", MetricBinary("*", 3, 1000), 50))
    assert describe_filter(ow2) == "free_kb >= 3050.0"
    oge2 = og.filter_grid(ow2)
    assert _ids(oge2.points) == (id(opt[3]), id(opt[5]))
    assert oge2.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert oge2.values("free_kb") == [3_350, 3_200]

    # 3) (free_kb // (25 + 25)) == (58 / 1) → free_kb // 50 == 58.0 → O2 / O4
    ow3 = MetricCompare(
        MetricBinary("//", "free_kb", MetricBinary("+", 25, 25)), "==", MetricBinary("/", 58, 1)
    )
    assert describe_filter(ow3) == "(free_kb // 50.0) == 58.0"
    assert _ids(og.filter_grid(ow3).points) == (id(opt[2]), id(opt[4]))

    # 4) free_kb > (25999 // 10) → > 2599.0 → 全 6 点
    ow4 = MetricCompare("free_kb", ">", MetricBinary("//", 25999, 10))
    assert describe_filter(ow4) == "free_kb > 2599.0"
    oge4 = og.filter_grid(ow4)
    assert _ids(oge4.points) == all_o
    assert oge4.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}

    # 5) 错误 / 原网格不变
    assert _val_err(
        lambda: og.filter_grid(MetricCompare(MetricBinary("//", "free_kb", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert _val_err(
        lambda: og.filter_grid(MetricCompare(MetricBinary("//", "bogus", 1), ">=", 0))
    ) == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    assert len(og) == 6
    assert _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    ppt = pg.points
    all_p = tuple(id(p) for p in ppt)

    # 1) free_kb // 25 >= 139 → 仅 P3（[130, 135, 138, 139, 130, 135]）
    pw1 = MetricCompare(MetricBinary("//", "free_kb", 25), ">=", 139)
    pge1 = pg.filter_grid(pw1)
    assert _ids(pge1.points) == (id(ppt[3]),)
    assert pge1.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert pge1.values("free_kb") == [3_475]
    assert describe_filter(pw1) == "(free_kb // 25) >= 139"

    # 2) free_kb // 100 == 32 → P0 / P4
    pw2 = MetricCompare(MetricBinary("//", "free_kb", 100), "==", 32)
    pge2 = pg.filter_grid(pw2)
    assert _ids(pge2.points) == (id(ppt[0]), id(ppt[4]))
    assert pge2.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert pge2.values("free_kb") == [3_250, 3_250]

    # 3) free_kb > (13000 // 4) → > 3250.0 → P1 / P2 / P3 / P5
    pw3 = MetricCompare("free_kb", ">", MetricBinary("//", 13000, 4))
    assert describe_filter(pw3) == "free_kb > 3250.0"
    pge3 = pg.filter_grid(pw3)
    assert _ids(pge3.points) == (id(ppt[1]), id(ppt[2]), id(ppt[3]), id(ppt[5]))
    assert pge3.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}

    # 4) (free_kb // 50) == (68 + 1) → 69.0 → P2 / P3（[65, 67, 69, 69, 65, 67]）
    pw4 = MetricCompare(
        MetricBinary("//", "free_kb", 50), "==", MetricBinary("+", 68, 1)
    )
    assert describe_filter(pw4) == "(free_kb // 50) == 69.0"
    pge4 = pg.filter_grid(pw4)
    assert _ids(pge4.points) == (id(ppt[2]), id(ppt[3]))
    assert pge4.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert pge4.values("free_kb") == [3_450, 3_475]

    # 5) 空结果 / 错误 / 原网格不变
    assert _val_err(
        lambda: pg.filter_grid(MetricCompare(MetricBinary("//", "free_kb", 25), ">", 139))
    ) == "按指标条件 (free_kb // 25) > 139 过滤后没有任何点（当前网格共 6 个点）"
    assert _val_err(
        lambda: pg.filter_grid(MetricCompare(MetricBinary("//", "free_kb", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_fold_constants_on_cost_benefit_reports():
    """走查 IW：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上的整除 `//` 与常量折叠。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))

    # 1) peak_some // 2 <= 13 → [11, 13, 15, 16] → r0 / r1
    cw1 = MetricCompare(MetricBinary("//", "peak_some", 2), "<=", 13)
    cge1 = cb.filter_grid(cw1)
    assert isinstance(cge1, CostBenefitReport) and cge1 is not cb
    assert _ids(cge1.rows) == (id(r0), id(r1))
    assert _ids(cge1.grid.points) == (id(g0), id(g1))
    assert cge1.some_thresholds == (6.0,)
    assert cge1.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in cge1.rows] == [23.0, 26.0]
    assert describe_filter(cw1) == "(peak_some // 2) <= 13"

    # 2) peak_some >= ((15 * 2) + 0) → 30.0 → r2 / r3
    cw2 = MetricCompare("peak_some", ">=", MetricBinary("+", MetricBinary("*", 15, 2), 0))
    assert describe_filter(cw2) == "peak_some >= 30.0"
    cge2 = cb.filter_grid(cw2)
    assert _ids(cge2.rows) == (id(r2), id(r3))
    assert cge2.some_thresholds == (20.0,)
    assert [r.peak_some for r in cge2.rows] == [30.0, 33.0]

    # 3) ((peak_some + 1) // 2) == 13 → [12, 13, 15, 17] → 仅 r1
    cw3 = MetricCompare(MetricBinary("//", MetricBinary("+", "peak_some", 1), 2), "==", 13)
    assert describe_filter(cw3) == "((peak_some + 1) // 2) == 13"
    cge3 = cb.filter_grid(cw3)
    assert _ids(cge3.rows) == (id(r1),)
    assert [r.peak_some for r in cge3.rows] == [26.0]

    # 4) 空结果 / 错误 / 原报告不变
    assert _val_err(
        lambda: cb.filter_grid(MetricCompare(MetricBinary("//", "peak_some", 2), ">", 16))
    ) == "按指标条件 (peak_some // 2) > 16 过滤后没有任何行（当前报告共 4 行）"
    assert _val_err(
        lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricBinary("//", "bogus", 2)))
    ) == "未知的 CostBenefitRow 指标 'bogus'"
    assert _val_err(
        lambda: cb.filter_grid(MetricCompare(MetricBinary("//", "peak_some", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))

    # ---- 走查 Q ----
    mq = _walk_q_report()
    assert len(mq) == 12 and isinstance(mq, MemcgCostBenefitReport)
    R = mq.rows
    GP = mq.grid.points
    all_q = tuple(id(r) for r in R)
    assert [r.compress_ms for r in R] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in R] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]

    # 1) compress_ms // 2 == 1 → [0×7, 2.0, 0, 0, 0, 1.0] → 仅行 11
    qw1 = MetricCompare(MetricBinary("//", "compress_ms", 2), "==", 1)
    qge1 = mq.filter_grid(qw1)
    assert isinstance(qge1, MemcgCostBenefitReport) and qge1 is not mq
    assert _ids(qge1.rows) == (id(R[11]),)
    assert _ids(qge1.grid.points) == (id(GP[11]),)
    assert qge1.high_kb == (1_600,)
    assert qge1.zram_limit_kb == (1_000,)
    assert qge1.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in qge1.rows] == [3.0]
    assert describe_filter(qw1) == "(compress_ms // 2) == 1"

    # 2) compress_ms >= (9 / 2) → 4.5 → 仅行 7
    qw2 = MetricCompare("compress_ms", ">=", MetricBinary("/", 9, 2))
    assert describe_filter(qw2) == "compress_ms >= 4.5"
    qge2 = mq.filter_grid(qw2)
    assert _ids(qge2.rows) == (id(R[7]),)
    assert qge2.high_kb == (1_000,)
    assert qge2.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in qge2.rows] == [4.5]

    # 3) total_reclaimed_kb // 100 == 11 → 行 6 / 7（[0×4, 200×2, 1100×2, 200×2, 800×2]）
    qw3 = MetricCompare(MetricBinary("//", "total_reclaimed_kb", 100), "==", 11)
    assert describe_filter(qw3) == "(total_reclaimed_kb // 100) == 11"
    qge3 = mq.filter_grid(qw3)
    assert _ids(qge3.rows) == (id(R[6]), id(R[7]))
    assert qge3.high_kb == (1_000,)
    assert qge3.zram_limit_kb == (1_000,)
    assert [r.total_reclaimed_kb for r in qge3.rows] == [1_100, 1_100]
    assert [r.compress_ms for r in qge3.rows] == [0.0, 4.5]

    # 4) total_reclaimed_kb // 1000 == 0 → 行 0 ~ 5、8 ~ 11（10 行：0/200/200/800 / 1000 == 0）
    qw4 = MetricCompare(MetricBinary("//", "total_reclaimed_kb", 1000), "==", 0)
    assert _ids(mq.filter_grid(qw4).rows) == tuple(
        id(R[i]) for i in (0, 1, 2, 3, 4, 5, 8, 9, 10, 11)
    )

    # 5) 空结果 / 错误 / 原报告不变
    assert _val_err(
        lambda: mq.filter_grid(MetricCompare(MetricBinary("//", "compress_ms", 2), ">", 5))
    ) == "按指标条件 (compress_ms // 2) > 5 过滤后没有任何行（当前报告共 12 行）"
    assert _val_err(
        lambda: mq.filter_grid(MetricCompare("compress_ms", ">=", MetricBinary("//", "bogus", 2)))
    ) == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    assert _val_err(
        lambda: mq.filter_grid(MetricCompare(MetricBinary("//", "compress_ms", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_fold_constants_on_global_whatif_and_report():
    """走查 IX：整机联动 CP 2×2 网格与 DI 3 行报告上的整除 `//` 与常量折叠（含 criteria / 链式子网格）。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) lmkd_blocked_steps // 2 >= 1 → [0, 1, 1, 1] → 点 1 / 2 / 3
    w1 = MetricCompare(MetricBinary("//", "lmkd_blocked_steps", 2), ">=", 1)
    ge = res.filter_grid(w1)
    assert isinstance(ge, MemcgGlobalWhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge.axis_names == res.axis_names
    assert ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert ge.values("lmkd_blocked_steps") == [2, 3, 3]
    assert describe_filter(w1) == "(lmkd_blocked_steps // 2) >= 1"

    # 2) lmkd_blocked_steps >= (5 // 2) → >= 2.0 → 点 1 / 2 / 3
    w2 = MetricCompare("lmkd_blocked_steps", ">=", MetricBinary("//", 5, 2))
    assert describe_filter(w2) == "lmkd_blocked_steps >= 2.0"
    ge2 = res.filter_grid(w2)
    assert _ids(ge2.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge2.values("lmkd_blocked_steps") == [2, 3, 3]

    # 3) lmkd_kills // 2 == 1 → [1, 1, 0, 0] → 点 0 / 1
    w3 = MetricCompare(MetricBinary("//", "lmkd_kills", 2), "==", 1)
    assert describe_filter(w3) == "(lmkd_kills // 2) == 1"
    ge3 = res.filter_grid(w3)
    assert _ids(ge3.points) == (id(pts[0]), id(pts[1]))
    assert ge3.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert ge3.values("lmkd_kills") == [2, 2]

    # 4) criteria 子集 {TIMEOUT: 1000}：子集点 1 / 3（kills // 2 = [1, 0]）→ 仅点 1
    sub = res.filter_grid(w3, criteria={TIMEOUT: 1000})
    assert _ids(sub.points) == (id(pts[1]),)
    assert sub.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert sub.values("lmkd_kills") == [2]

    # 5) 链式：ge（点 1 / 2 / 3，kills [2, 1, 1]）上 // 2 == 1 → 仅点 1
    chained = ge.filter_grid(w3)
    assert chained is not ge
    assert _ids(chained.points) == (id(pts[1]),)
    assert chained.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert chained.values("lmkd_kills") == [2]

    # 6) 空结果 / 错误 / 原网格不变
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "lmkd_blocked_steps", 2), ">", 1))
    ) == "按指标条件 (lmkd_blocked_steps // 2) > 1 过滤后没有任何点（当前子网格共 4 个点）"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "no_such_metric", 2), ">=", 0))
    ) == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    assert _val_err(
        lambda: res.filter_grid(MetricCompare(MetricBinary("//", "lmkd_kills", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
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

    # 1) lmkd_blocked_kill_timeout // 2 >= 1 → [0, 1, 1] → 行 1 / 2
    rw1 = MetricCompare(MetricBinary("//", "lmkd_blocked_kill_timeout", 2), ">=", 1)
    rge1 = rep.filter_grid(rw1)
    assert isinstance(rge1, MemcgGlobalCostBenefitReport) and rge1 is not rep
    assert len(rge1) == 2
    assert _ids(rge1.rows) == (id(R[1]), id(R[2]))
    assert _ids(rge1.grid.points) == (id(GP[1]), id(GP[2]))
    assert rge1.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert rge1.low_kb == (500,)
    assert rge1.protect_low == (True,)
    assert rge1.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_kill_timeout for r in rge1.rows] == [2, 3]
    assert describe_filter(rw1) == "(lmkd_blocked_kill_timeout // 2) >= 1"

    # 2) lmkd_blocked_steps // 3 == 1 → [0, 0, 1] → 仅行 2
    rw2 = MetricCompare(MetricBinary("//", "lmkd_blocked_steps", 3), "==", 1)
    assert describe_filter(rw2) == "(lmkd_blocked_steps // 3) == 1"
    rge2 = rep.filter_grid(rw2)
    assert _ids(rge2.rows) == (id(R[2]),)
    assert _ids(rge2.grid.points) == (id(GP[2]),)
    assert rge2.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in rge2.rows] == [3]

    # 3) lmkd_kills // 2 == 1 → [1, 1, 0] → 行 0 / 1
    rw3 = MetricCompare(MetricBinary("//", "lmkd_kills", 2), "==", 1)
    rge3 = rep.filter_grid(rw3)
    assert _ids(rge3.rows) == (id(R[0]), id(R[1]))
    assert rge3.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_kills for r in rge3.rows] == [2, 2]

    # 4) lmkd_blocked_steps >= (5 // 2) → >= 2.0 → [0, 2, 3] → 行 1 / 2
    rw4 = MetricCompare("lmkd_blocked_steps", ">=", MetricBinary("//", 5, 2))
    assert describe_filter(rw4) == "lmkd_blocked_steps >= 2.0"
    rge4 = rep.filter_grid(rw4)
    assert _ids(rge4.rows) == (id(R[1]), id(R[2]))
    assert rge4.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in rge4.rows] == [2, 3]

    # 5) 链式：先 lmkd_blocked_kill_timeout // 2 >= 1（行 1 / 2，kills [2, 1]）再 // 2 == 1 → 仅行 1
    chained_rep = rge1.filter_grid(rw3)
    assert chained_rep is not rge1
    assert len(chained_rep) == 1
    assert _ids(chained_rep.rows) == (id(R[1]),)
    assert _ids(chained_rep.grid.points) == (id(GP[1]),)
    assert chained_rep.lmkd_kill_timeout_ms == (1_000,)
    assert [r.lmkd_kills for r in chained_rep.rows] == [2]

    # 6) 空结果（原报告 / 子报告）/ 错误 / 原报告不变
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(MetricBinary("//", "lmkd_blocked_steps", 2), ">", 5))
    ) == "按指标条件 (lmkd_blocked_steps // 2) > 5 过滤后没有任何行（当前子报告共 3 行）"
    assert _val_err(
        lambda: rge1.filter_grid(
            MetricCompare(MetricBinary("//", "lmkd_blocked_steps", 2), ">", 5)
        )
    ) == "按指标条件 (lmkd_blocked_steps // 2) > 5 过滤后没有任何行（当前子报告共 2 行）"
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(MetricBinary("//", "bogus", 2), ">=", 0))
    ) == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    assert _val_err(
        lambda: rep.filter_grid(MetricCompare(MetricBinary("//", "lmkd_kills", 0), ">=", 0))
    ) == "算术表达式整除的除数不能为 0"
    assert len(rep) == 3
    assert _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
