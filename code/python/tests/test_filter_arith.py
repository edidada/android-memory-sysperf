"""过滤表达式的算术子表达式与跨指标比较（`MetricBinary` / `MetricCompare`）自测（7.47；knowledge/04 第 4.32 节）。

7.41 ~ 7.46 把派生指标筛选做成「6 个比较运算符 + `all / any / not` + 五类语法糖 + Top-N」，但每条比较的一侧只能是
单个指标、另一侧只能是字面量：`kills >= 1`、`backpressure_steps == 0`、`kills between [1, 3]` 都写不出
`(kills + backpressure_steps) >= 2`、`backpressure_steps >= kills * 2`、`oom_kills_total >= free_kb / 4000`、
`total_reclaimed_kb / free_floor_kb >= 0.3` 这类跨指标 / 带算术的比较。7.47 在 `memcg_global_filter` 新增
`FILTER_ARITH_OPS = ("+", "-", "*", "/")` 与两个 frozen 节点：`MetricBinary(op, left, right)`（算术子表达式）与
`MetricCompare(left, op, right)`（跨指标 / 表达式比较，`op` ∈ `FILTER_OPS`），求值拆成
`_arith_value(operand, point, metric_getter)` 与 `_compare_matches(node, point, metric_getter)`，描述用
`_describe_arith(node)`；六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得算术子表达式与跨指标比较
（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），六个模块同样导出 `MetricBinary` /
`MetricCompare` 同一对象；`MetricWhere` / 语法糖 / `FILTER_OPS` / `normalize_where` 平铺契约保持原样。

走查 GP ~ GT：
- GP 纯层：`FILTER_ARITH_OPS` 与六个模块的同一对象导出；`MetricBinary` / `MetricCompare` 的构造 / 字段 / eq /
  hash 与全部校验报错文案（未知算术 / 比较运算符、空指标名、`bool`、`NaN` / `inf`、其它类型）；算术求值的
  `None` / `bool` / 非数值 / `NaN` / 除零报错（含先左后右的报错顺序）；`normalize_filter` 对 `MetricCompare`
  原样返回、放进 `all / any / not` 与序列的归一 / 幂等 / 展平 / 双重取反、`MetricBinary` 直接或嵌 `all` 被拒
  （`算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`）；`normalize_where` /
  `check_filter_where` 仍拒绝 `MetricCompare`（旧不支持文案）；`describe_filter` 的算术描述
  （`(kills + 1) >= 2`、`kills >= (free / 2)`、`((kills * 2) + steps) > 8`、`kills >= 1 且 (kills + steps) >= 5`、
  `非(kills >= 1)`）；`filter_by_metrics` 的九种比较结果（`+ - * /`、常量、`!=`、常量表达式）与短路；
- GQ 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800,
  800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——`(kills + backpressure_steps)
  >= 2`、`backpressure_steps >= kills * 2`、`reclaimed_file_kb / (kills + 1) >= 600`、`any(kills == 1,
  backpressure_steps == 0)`、`all((kills + bp) >= 2, not(kills >= 1))`、序列隐式 AND、四种写法等价、空结果文案、
  `first_kill_step` 的 `None` 报错、未知指标 / 旧写法 / 原网格不变；
- GR 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`group.bg.throttled_steps [0, 0, 3, 1,
  2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]` 与
  `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`；
- GS 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`（`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`compress_ms` 全 6.0）+ 走查 Q 12 行
  `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb`
  行 6/7 = 3 350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）——跨指标除法 /
  乘法自比 / OR / 非数值字段 `zram_compress_order = 'adj'` / 未知指标 / 空结果 / 原报告不变；
- GT 整机联动两层：what-if CP 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、
  `first_under_min_step [None, 1, 1, 1]`——算术比较、`criteria` 叠加、只给轴条件、空结果、`None` 报错、未知指标）
  与代价-收益报告 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、
  `lmkd_blocked_kill_timeout [0, 2, 3]`——算术过滤、子报告上 `not(lmkd_kills >= 2)` 链式、空结果（原报告 / 子报告）、
  报错（含 `first_under_min_step` 不在行摘要）、原报告不变）。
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
    FILTER_ARITH_OPS,
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCompare,
    MetricNot,
    MetricWhere,
    check_filter_expr,
    check_filter_where,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
    normalize_where,
)
from sysperf.memcg_global_whatif import (
    MemcgGlobalWhatIfResult,
    run_memcg_global_grid,
)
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

UNSUPPORTED_COMPARE = (
    "指标条件 MetricCompare(left='kills', op='>=', right=2) 不支持（支持 MetricWhere(metric, op, value)、"
    "三元组 (metric, op, value) 或 {\"metric\", \"op\", \"value\"} 映射）"
)


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(points) -> tuple:
    return tuple(id(p) for p in points)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_sugar / test_top_n_rank 同口径）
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
    """走查 D 2×2 网格 4 点：`(40.0, 50.0)` 杀 / `(40.0, 300.0)` 不杀 / `(6.0, 50.0)`、`(6.0, 300.0)` 反压不杀。"""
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
    """走查 O 6 点：`group.bg.high_kb [0, 1 000, 1 600] × memcg.zram_limit_kb [0, 1 000]`。"""
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {"group.bg.high_kb": [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


def _walk_p_grid() -> MemcgWhatIfResult:
    """走查 P 6 点：`group.app.max_kb [0, 1 300, 1 600] × memcg.compress_ratio [2.0, 4.0]`。"""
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
    """走查 G 2×2 报告 4 行：A (6.0, 0.0) / B (6.0, 2.56) / C (20.0, 0.0) / D (20.0, 2.56)。"""
    return run_cost_benefit_scan(
        _cb_scan_cfg(),
        lambda: [_cb_proc()],
        CB_STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


def _walk_q_report() -> MemcgCostBenefitReport:
    """走查 Q 12 行：`high [0, 1 000, 1 600] × zram [0, 1 000] × compress_ms_per_mb [0.0, 5.12]`。"""
    return run_memcg_cost_benefit_scan(
        _m_groups(),
        _m_members,
        M_STEPS,
        group="bg",
        compress_ms_per_mb=(0.0, 5.12),
        config=_m_config(),
        free_kb=5_000,
    )


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_sugar / test_top_n_rank 同口径） ----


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
    """走查 CP 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _ct_report():
    """DI 报告：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000) 3 行。"""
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
# GP：纯层（MetricBinary / MetricCompare 构造 / 求值 / 归一 / 描述 / 过滤）
# ---------------------------------------------------------------------------


def _arith_points():
    rows = [
        (
            "a",
            {
                "kills": 4,
                "steps": 2,
                "free": 10,
                "zero": 0,
                "flag": True,
                "text": "x",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "b",
            {
                "kills": 0,
                "steps": 5,
                "free": 3,
                "zero": 0,
                "flag": False,
                "text": "y",
                "nil": None,
                "nan": float("nan"),
            },
        ),
        (
            "c",
            {
                "kills": 2.5,
                "steps": 2,
                "free": 5,
                "zero": 0,
                "flag": False,
                "text": "z",
                "nil": None,
                "nan": float("nan"),
            },
        ),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def test_filter_arith_pure_layer():
    """走查 GP：算术子表达式节点 / 跨指标比较的构造、求值、归一、描述与过滤纯层行为。"""
    # 1) 常量与六个模块导出同一对象
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    for op in FILTER_ARITH_OPS:
        assert op not in FILTER_OPS
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricBinary is MetricBinary
        assert mod.MetricCompare is MetricCompare
        assert mod.MetricWhere is MetricWhere
    assert mgf.MetricBinary is MetricBinary and mgf.MetricCompare is MetricCompare
    assert mgf.FILTER_ARITH_OPS == FILTER_ARITH_OPS

    # 2) 节点构造 / 字段 / eq / hash
    plus = MetricBinary("+", "kills", 1)
    assert (plus.op, plus.left, plus.right) == ("+", "kills", 1)
    assert MetricBinary("+", "kills", 1) == plus
    assert hash(MetricBinary("+", "kills", 1)) == hash(plus)
    assert len({MetricBinary("+", "kills", 1), MetricBinary("+", "kills", 1)}) == 1
    nested = MetricBinary("+", MetricBinary("*", "kills", 2), "steps")
    assert nested.left == MetricBinary("*", "kills", 2)
    assert nested.right == "steps"
    assert MetricBinary("/", "free", 2.0).right == 2.0
    assert MetricBinary("-", 7, MetricBinary("+", "steps", 1)).left == 7
    cmp1 = MetricCompare("kills", ">=", 2)
    assert (cmp1.left, cmp1.op, cmp1.right) == ("kills", ">=", 2)
    assert MetricCompare("kills", ">=", 2) == cmp1
    assert hash(MetricCompare("kills", ">=", 2)) == hash(cmp1)
    assert len({MetricCompare("kills", ">=", 2), MetricCompare("kills", ">=", 2)}) == 1
    assert MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5).left == MetricBinary(
        "+", "kills", "steps"
    )
    assert MetricCompare("kills", ">=", MetricBinary("/", "free", 2)).right == MetricBinary(
        "/", "free", 2
    )
    assert MetricCompare(1, "<", 2).left == 1
    assert MetricCompare("kills", "!=", 0).op == "!="
    for op in FILTER_OPS:
        assert MetricCompare("kills", op, 1).op == op
    for op in FILTER_ARITH_OPS:
        assert MetricBinary(op, "kills", 1).op == op

    # 3) 构造校验与报错文案
    assert (
        _val_err(lambda: MetricBinary("^", "kills", 1))
        == "未知算术运算符 '^'（可选: '+', '-', '*', '/', '//', '%', '**'）"
    )
    assert (
        _val_err(lambda: MetricBinary("+", "", 1))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricBinary("+", 1, ""))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricBinary("+", True, 1))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    assert (
        _val_err(lambda: MetricBinary("+", "kills", False))
        == "算术表达式操作数不能是 bool，得到 False"
    )
    assert (
        _val_err(lambda: MetricBinary("+", float("nan"), 1))
        == "算术表达式操作数必须是有限数值，得到 nan"
    )
    assert (
        _val_err(lambda: MetricBinary("+", 1, float("inf")))
        == "算术表达式操作数必须是有限数值，得到 inf"
    )
    assert (
        _val_err(lambda: MetricBinary("+", None, 1))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert (
        _val_err(lambda: MetricBinary("+", [], 1))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 []"
    )
    assert (
        _val_err(lambda: MetricCompare("kills", "~", 1))
        == "未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: MetricCompare("kills", "between", (1, 3)))
        == "未知比较运算符 'between'（可选: '==', '!=', '<', '<=', '>', '>='）"
    )
    assert (
        _val_err(lambda: MetricCompare("kills", ">=", None))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert (
        _val_err(lambda: MetricCompare("kills", ">=", True))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    assert (
        _val_err(lambda: MetricCompare("", ">=", 1))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricCompare(MetricCompare("kills", ">=", 2), ">", 1))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 "
        "MetricCompare(left='kills', op='>=', right=2)"
    )

    # 4) normalize_filter / check_filter_expr
    assert normalize_filter(cmp1) is cmp1
    assert check_filter_expr(cmp1) is cmp1
    assert normalize_filter(MetricAll((cmp1,))) == MetricAll((cmp1,))
    assert normalize_filter([MetricCompare("kills", ">=", 1), cmp1]) == MetricAll(
        (MetricCompare("kills", ">=", 1), MetricCompare("kills", ">=", 2))
    )
    assert normalize_filter({"all": [cmp1, {"not": MetricCompare("steps", "==", 0)}]}) == MetricAll(
        (MetricCompare("kills", ">=", 2), MetricNot(MetricCompare("steps", "==", 0)))
    )
    assert normalize_filter({"any": [cmp1, MetricCompare("steps", "<", 2)]}) == MetricAny(
        (MetricCompare("kills", ">=", 2), MetricCompare("steps", "<", 2))
    )
    assert normalize_filter(MetricNot(MetricNot(cmp1))) == cmp1
    assert normalize_filter([MetricCompare("kills", ">=", 1), [cmp1]]) == MetricAll(
        (MetricCompare("kills", ">=", 1), MetricCompare("kills", ">=", 2))
    )
    # 直接传 MetricBinary 被拒：独立 / 嵌 all / 走 check_filter_expr / 嵌套算术
    arith_msg = "算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    assert _val_err(lambda: normalize_filter(MetricBinary("+", "kills", 1))) == arith_msg
    assert _val_err(lambda: check_filter_expr(MetricBinary("+", "kills", 1))) == arith_msg
    assert _val_err(lambda: MetricAll((MetricBinary("+", "kills", 1),))) == arith_msg
    assert (
        _val_err(lambda: normalize_filter(MetricBinary("*", MetricBinary("+", "kills", 1), 2)))
        == "算术节点 ((kills + 1) * 2) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricBinary("/", "free", MetricBinary("-", "steps", 1))))
        == "算术节点 (free / (steps - 1)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 旧契约：平铺三元组 / 映射仍是 MetricWhere；normalize_where / check_filter_where 拒绝 MetricCompare
    assert normalize_filter(("kills", ">=", 2)) == MetricWhere("kills", ">=", 2)
    assert normalize_filter({"metric": "kills", "op": ">=", "value": 2}) == MetricWhere(
        "kills", ">=", 2
    )
    assert normalize_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    assert _val_err(lambda: normalize_where(cmp1)) == UNSUPPORTED_COMPARE
    assert _val_err(lambda: check_filter_where(cmp1)) == UNSUPPORTED_COMPARE
    assert _val_err(lambda: check_filter_expr([])) == FILTER_GRID_NO_CONDITIONS
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert describe_filter(None) == "（空）"

    # 5) describe_filter / _describe_arith
    assert describe_filter(MetricCompare(MetricBinary("+", "kills", 1), ">=", 2)) == "(kills + 1) >= 2"
    assert (
        describe_filter(MetricCompare("kills", ">=", MetricBinary("/", "free", 2)))
        == "kills >= (free / 2)"
    )
    assert (
        describe_filter(MetricCompare(MetricBinary("+", MetricBinary("*", "kills", 2), "steps"), ">", 8))
        == "((kills * 2) + steps) > 8"
    )
    assert describe_filter(MetricCompare("kills", "==", 2.5)) == "kills == 2.5"
    assert describe_filter(MetricCompare(1, "<", 2)) == "1 < 2"
    assert describe_filter(MetricCompare(MetricBinary("/", 1, 2), "==", 0.5)) == "0.5 == 0.5"
    assert (
        describe_filter(
            [MetricCompare("kills", ">=", 1), MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5)]
        )
        == "kills >= 1 且 (kills + steps) >= 5"
    )
    assert describe_filter({"not": MetricCompare("kills", ">=", 1)}) == "非(kills >= 1)"
    assert (
        describe_filter(
            {"any": [MetricCompare("kills", ">=", 4), MetricCompare("steps", "<", 3)]}
        )
        == "kills >= 4 或 steps < 3"
    )
    assert (
        describe_filter(
            MetricAll((MetricCompare("kills", ">=", 1), MetricNot(MetricCompare("steps", ">=", 3))))
        )
        == "kills >= 1 且 (非(steps >= 3))"
    )
    assert (
        describe_filter([MetricWhere("kills", ">=", 1), MetricCompare("steps", "<", 3)])
        == "kills >= 1 且 steps < 3"
    )
    assert (
        describe_filter(MetricAll((MetricCompare("kills", ">=", 1), MetricAll((MetricCompare("steps", "==", 2),)))))
        == "kills >= 1 且 steps == 2"
    )

    # 6) filter_by_metrics：加减乘除 / 常量 / 跨指标
    points = _arith_points()
    a, b, c = points

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def names(kept):
        return [p.name for p in kept]

    assert names(keep(MetricCompare("kills", ">=", 2))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricBinary("+", "kills", "steps"), ">=", 5))) == ["a", "b"]
    assert names(keep(MetricCompare(MetricBinary("-", "kills", "steps"), "<", 0))) == ["b"]
    assert names(keep(MetricCompare(MetricBinary("*", "steps", 2), "==", 4))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricBinary("/", "kills", "steps"), ">=", 1.0))) == ["a", "c"]
    assert (
        names(keep(MetricCompare(MetricBinary("+", MetricBinary("*", "kills", 2), "steps"), ">", 8)))
        == ["a"]
    )
    assert names(keep(MetricCompare("kills", ">=", MetricBinary("/", "free", 2)))) == ["c"]
    assert names(keep(MetricCompare(1, "<", 2))) == ["a", "b", "c"]
    assert names(keep(MetricCompare("kills", "!=", 0))) == ["a", "c"]
    assert names(keep(MetricCompare(MetricBinary("/", 1, 2), "==", 0.5))) == ["a", "b", "c"]
    assert names(keep(MetricCompare("steps", "<=", MetricBinary("+", "steps", 0)))) == ["a", "b", "c"]
    assert names(keep(MetricCompare("kills", "<=", MetricBinary("-", "steps", "free")))) == ["b"]
    assert keep(MetricCompare("kills", ">=", 2)) == (a, c)
    assert keep(None) == (a, b, c)

    # 7) 求值报错：None / bool / 非数值 / NaN / 除零 / 左操作数优先 / 未知指标
    assert (
        _val_err(lambda: keep(MetricCompare("flag", ">=", 1)))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare("text", ">=", 1)))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("+", "text", 1), ">=", 1)))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare("nil", "==", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare("nan", "==", 0)))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("/", "kills", "zero"), ">=", 1)))
        == "算术表达式除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("/", 1, 0), ">=", 1)))
        == "算术表达式除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("/", 1.5, 0.0), ">=", 1)))
        == "算术表达式除数不能为 0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("+", "nil", "flag"), ">=", 1)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricBinary("+", "kills", "nil"), "==", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert _val_err(lambda: keep(MetricCompare("bogus", ">=", 1))) == "未知指标 'bogus'"
    assert (
        _val_err(lambda: keep(MetricCompare("kills", ">=", MetricBinary("+", "bogus", 1))))
        == "未知指标 'bogus'"
    )

    # 8) 短路：OR 首支已为真时不再求值右侧的未知指标；全表求值才会报错
    short = [a]
    kept_one = filter_by_metrics(
        short,
        MetricAny((MetricWhere("kills", "==", 4), MetricCompare("nope", ">=", 1))),
        metric_getter=_synth_getter,
    )
    assert names(kept_one) == ["a"]
    assert (
        _val_err(
            lambda: keep(MetricAny((MetricWhere("kills", "==", 4), MetricCompare("nope", ">=", 1))))
        )
        == "未知指标 'nope'"
    )
    assert (
        _val_err(
            lambda: keep(
                MetricAll((MetricCompare("kills", ">=", 1), MetricCompare("nope", ">=", 1)))
            )
        )
        == "未知指标 'nope'"
    )

    # 9) 原表不变
    assert names(points) == ["a", "b", "c"]
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]


# ---------------------------------------------------------------------------
# GQ：走查 D 4 点 WhatIfResult（lmkd_whatif）
# ---------------------------------------------------------------------------


def test_arith_filter_on_walkthrough_d_lmkd():
    """走查 GQ：走查 D 2×2 网格 —— 算术子表达式 / 跨指标比较 / 布尔组合 / 算术描述 / 报错 / 原网格不变。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) (kills + backpressure_steps) >= 2 → P2 / P3
    added = res.filter_grid(MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2))
    assert isinstance(added, WhatIfResult) and added is not res
    assert _ids(added.points) == (id(p2), id(p3))
    assert added.axis_names == res.axis_names
    assert added.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert added.values("kills") == [0, 0]
    assert added.values("backpressure_steps") == [2, 2]

    # 2) backpressure_steps >= kills * 2 → P1 / P2 / P3（两轴都全留）
    scaled = res.filter_grid(MetricCompare("backpressure_steps", ">=", MetricBinary("*", "kills", 2)))
    assert _ids(scaled.points) == (id(p1), id(p2), id(p3))
    assert scaled.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert scaled.values("backpressure_steps") == [0, 2, 2]
    assert scaled.values("kills") == [0, 0, 0]

    # 3) reclaimed_file_kb / (kills + 1) >= 600 → P1 (600/1) / P2 (800/1) / P3 (800/1)
    ratio = res.filter_grid(
        MetricCompare(
            MetricBinary("/", "reclaimed_file_kb", MetricBinary("+", "kills", 1)), ">=", 600
        )
    )
    assert _ids(ratio.points) == (id(p1), id(p2), id(p3))
    assert ratio.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert ratio.values("reclaimed_file_kb") == [600, 800, 800]

    # 4) any(kills == 1, backpressure_steps == 0) → P0 (kills 1) / P1 (bp 0)
    either = res.filter_grid(
        {"any": [MetricCompare("kills", "==", 1), MetricCompare("backpressure_steps", "==", 0)]}
    )
    assert _ids(either.points) == (id(p0), id(p1))
    assert either.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert either.values("kills") == [1, 0]
    assert either.values("backpressure_steps") == [0, 0]

    # 5) all((kills + bp) >= 2, not(kills >= 1)) → P2 / P3
    nested = res.filter_grid(
        {
            "all": [
                MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2),
                {"not": MetricCompare("kills", ">=", 1)},
            ]
        }
    )
    assert _ids(nested.points) == (id(p2), id(p3))
    assert nested.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert nested.values("kills") == [0, 0]
    assert nested.values("backpressure_steps") == [2, 2]

    # 6) 序列写法（隐式 AND）：[kills >= 1, backpressure_steps == 0] → P0
    seq = res.filter_grid(
        [MetricCompare("kills", ">=", 1), MetricCompare("backpressure_steps", "==", 0)]
    )
    assert _ids(seq.points) == (id(p0),)
    assert seq.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert seq.values("kills") == [1]
    assert seq.values("first_kill_step") == [2]

    # 7) 四种写法等价：直接节点 / {"all": [...]} / 单元素序列 / 双重取反
    node = MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">=", 2)
    for where in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        other = res.filter_grid(where)
        assert other is not res and other is not added
        assert _ids(other.points) == (id(p2), id(p3))
        assert other.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert other.values("backpressure_steps") == [2, 2]

    # 8) 空结果文案带算术描述
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricBinary("+", "kills", "backpressure_steps"), ">", 9)
            )
        )
        == "按指标条件 (kills + backpressure_steps) > 9 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 9) None 派生指标：first_kill_step <= 1 → P1 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("first_kill_step", "<=", 1)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 10) 未知指标
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("nope", ">=", 1)))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    # 11) 旧写法（MetricWhere 三元组）照旧 → P0
    legacy = res.filter_grid(("kills", ">=", 1))
    assert _ids(legacy.points) == (id(p0),)
    assert legacy.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    # 12) 空条件
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 13) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("first_kill_step") == [2, None, None, None]


# ---------------------------------------------------------------------------
# GR：走查 O 6 点 + 走查 P 6 点 MemcgWhatIfResult（memcg_whatif）
# ---------------------------------------------------------------------------


def test_arith_filter_on_walkthrough_o_and_p_memcg():
    """走查 GR：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的算术子表达式过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) (throttled + swapped / 300) >= 3 → O2 (3 + 0) / O3 (1 + 3)
    weighted = res.filter_grid(
        MetricCompare(
            MetricBinary(
                "+", "group.bg.throttled_steps", MetricBinary("/", "group.bg.swapped_kb", 300)
            ),
            ">=",
            3,
        )
    )
    assert isinstance(weighted, MemcgWhatIfResult) and weighted is not res
    assert _ids(weighted.points) == (id(o2), id(o3))
    assert weighted.axis_names == res.axis_names
    assert weighted.axis_values == {BG_HIGH: (1_000,), ZRAM: (0, 1_000)}
    assert weighted.values("group.bg.throttled_steps") == [3, 1]
    assert weighted.values("group.bg.swapped_kb") == [0, 900]

    # 2) throttled / (throttled + 1) >= 0.5 → O2 (0.75) / O3 (0.5) / O4 (0.667)
    share = res.filter_grid(
        MetricCompare(
            MetricBinary(
                "/",
                "group.bg.throttled_steps",
                MetricBinary("+", "group.bg.throttled_steps", 1),
            ),
            ">=",
            0.5,
        )
    )
    assert _ids(share.points) == (id(o2), id(o3), id(o4))
    assert share.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert share.values("group.bg.throttled_steps") == [3, 1, 2]

    # 3) all(throttled >= 1, not(swapped >= 900)) → O2 / O4
    both = res.filter_grid(
        {
            "all": [
                MetricCompare("group.bg.throttled_steps", ">=", 1),
                {"not": MetricCompare("group.bg.swapped_kb", ">=", 900)},
            ]
        }
    )
    assert _ids(both.points) == (id(o2), id(o4))
    assert both.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert both.values("group.bg.throttled_steps") == [3, 2]
    assert both.values("group.bg.swapped_kb") == [0, 0]

    # 4) 空结果文案：算术描述里带点号的指标名原样输出
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricBinary("+", "free_kb", "group.bg.swapped_kb"), ">", 99_999)
            )
        )
        == "按指标条件 (free_kb + group.bg.swapped_kb) > 99999 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 5) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("bogus", ">=", 1)))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 6
    assert _ids(res.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    res_p = _walk_p_grid()
    assert len(res_p) == 6
    assert res_p.axis_names == (APP_MAX, CR)
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = res_p.points

    # 6) oom_kills_total >= free_kb / 4000 → P2 (1 >= 0.8625) / P3 (1 >= 0.86875)
    per_free = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricBinary("/", "free_kb", 4000))
    )
    assert isinstance(per_free, MemcgWhatIfResult) and per_free is not res_p
    assert _ids(per_free.points) == (id(p2), id(p3))
    assert per_free.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert per_free.values("oom_kills_total") == [1, 1]
    assert per_free.values("first_oom_kill_step") == [3, 3]

    # 7) 序列：[oom_kills_total >= 1, free_kb + 0 < 3470] → 只剩 P2 (3450)
    seq = res_p.filter_grid(
        [
            MetricCompare("oom_kills_total", ">=", 1),
            MetricCompare(MetricBinary("+", "free_kb", 0), "<", 3_470),
        ]
    )
    assert _ids(seq.points) == (id(p2),)
    assert seq.axis_values == {APP_MAX: (1_300,), CR: (2.0,)}
    assert seq.values("free_kb") == [3_450]

    # 8) None 派生指标 first_oom_kill_step >= 2 → P0 处 None 报错
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare("first_oom_kill_step", ">=", 2)))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 9) 空结果文案
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare("oom_kills_total", ">", 9)))
        == "按指标条件 oom_kills_total > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 10) 原网格不变
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]


# ---------------------------------------------------------------------------
# GS：走查 G 4 行 + 走查 Q 12 行代价-收益报告
# ---------------------------------------------------------------------------


def test_arith_filter_on_cost_benefit_reports():
    """走查 GS：走查 G 4 行 CostBenefitReport 与走查 Q 12 行 MemcgCostBenefitReport 的算术子表达式过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) (peak_some + backpressure_steps) >= 30 → C (31) / D (34)
    total = cb.filter_grid(
        MetricCompare(MetricBinary("+", "peak_some", "backpressure_steps"), ">=", 30)
    )
    assert isinstance(total, CostBenefitReport) and total is not cb
    assert _ids(total.rows) == (id(r2), id(r3))
    assert _ids(total.grid.points) == (id(g2), id(g3))
    assert total.some_thresholds == (20.0,)
    assert total.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in total.rows] == [30.0, 33.0]
    assert [r.backpressure_steps for r in total.rows] == [1, 1]

    # 2) peak_some / compress_ms >= 5.1 → 只剩 D (33 / 6 = 5.5)
    ratio = cb.filter_grid(
        MetricCompare(MetricBinary("/", "peak_some", "compress_ms"), ">=", 5.1)
    )
    assert _ids(ratio.rows) == (id(r3),)
    assert _ids(ratio.grid.points) == (id(g3),)
    assert ratio.some_thresholds == (20.0,)
    assert ratio.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in ratio.rows] == [33.0]
    assert ratio.grid.axis_values == {SOME: (20.0,), SWAP_COST_CB: (2.56,)}

    # 3) all(backpressure_steps >= 1, not(peak_some >= 30)) → A / B
    low = cb.filter_grid(
        {
            "all": [
                MetricCompare("backpressure_steps", ">=", 1),
                {"not": MetricCompare("peak_some", ">=", 30)},
            ]
        }
    )
    assert _ids(low.rows) == (id(r0), id(r1))
    assert _ids(low.grid.points) == (id(g0), id(g1))
    assert low.some_thresholds == (6.0,)
    assert low.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in low.rows] == [2, 2]

    # 4) 空结果文案：算术两侧都是指标名（右侧指标名不转义）
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare(
                    MetricBinary("*", "backpressure_steps", "backpressure_compress_ms"),
                    ">=",
                    "peak_some",
                )
            )
        )
        == "按指标条件 (backpressure_steps * backpressure_compress_ms) >= peak_some 过滤后没有任何行（当前报告共 4 行）"
    )
    # 5) 非数值快照字段 / 未知指标 / 旧写法
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("zram_compress_order", ">=", 1)))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("bogus", ">=", 1)))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    snapshot = cb.filter_grid(MetricCompare("some_threshold", "<=", 6.0))
    assert _ids(snapshot.rows) == (id(r0), id(r1))
    assert snapshot.some_thresholds == (6.0,)
    legacy = cb.filter_grid(("compress_ms", "==", 6.0))
    assert _ids(legacy.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 6) 原报告不变
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))

    # ---- 走查 Q ----
    mq = _walk_q_report()
    assert len(mq) == 12
    assert isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.free_floor_kb for r in mq.rows] == [
        2_700, 2_700, 2_700, 2_700, 2_900, 2_900,
        3_350, 3_350, 2_900, 2_900, 3_200, 3_200,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points

    # 7) total_reclaimed_kb / free_floor_kb >= 0.3 → 行 6 / 7（1100 / 3350 ≈ 0.328，其余 <= 0.25）
    reclaimed_share = mq.filter_grid(
        MetricCompare(MetricBinary("/", "total_reclaimed_kb", "free_floor_kb"), ">=", 0.3)
    )
    assert isinstance(reclaimed_share, MemcgCostBenefitReport) and reclaimed_share is not mq
    assert _ids(reclaimed_share.rows) == (id(R[6]), id(R[7]))
    assert _ids(reclaimed_share.grid.points) == (id(GP[6]), id(GP[7]))
    assert reclaimed_share.high_kb == (1_000,)
    assert reclaimed_share.zram_limit_kb == (1_000,)
    assert reclaimed_share.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in reclaimed_share.rows] == [1_100, 1_100]

    # 8) compress_ms * 2 > compress_ms → 行 7 (4.5) / 行 11 (3.0)（0.0 不满足）
    doubled = mq.filter_grid(MetricCompare(MetricBinary("*", "compress_ms", 2), ">", "compress_ms"))
    assert _ids(doubled.rows) == (id(R[7]), id(R[11]))
    assert _ids(doubled.grid.points) == (id(GP[7]), id(GP[11]))
    assert doubled.high_kb == (1_000, 1_600)
    assert doubled.zram_limit_kb == (1_000,)
    assert doubled.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in doubled.rows] == [4.5, 3.0]

    # 9) any(compress_ms >= 3, total_reclaimed_kb >= 1100) → 行 6 / 7 / 11
    either = mq.filter_grid(
        {
            "any": [
                MetricCompare("compress_ms", ">=", 3),
                MetricCompare("total_reclaimed_kb", ">=", 1_100),
            ]
        }
    )
    assert _ids(either.rows) == (id(R[6]), id(R[7]), id(R[11]))
    assert _ids(either.grid.points) == (id(GP[6]), id(GP[7]), id(GP[11]))
    assert either.high_kb == (1_000, 1_600)
    assert either.zram_limit_kb == (1_000,)
    assert either.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in either.rows] == [0.0, 4.5, 3.0]
    assert [r.total_reclaimed_kb for r in either.rows] == [1_100, 1_100, 800]

    # 10) 空结果 / 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", 9)))
        == "按指标条件 compress_ms > 9 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("group.bg.high_kb", ">=", 1)))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(mq) == 12
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


# ---------------------------------------------------------------------------
# GT：整机联动 what-if CP 2×2 + 代价-收益报告 DI 3 行
# ---------------------------------------------------------------------------


def test_arith_filter_on_global_whatif_and_report():
    """走查 GT：整机联动 CP 2×2 网格与 DI 3 行报告 —— 算术比较 / criteria 叠加 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills * 2 >= lmkd_blocked_steps + 3 → 只剩 (800, 0)：4 >= 3
    doubled = res.filter_grid(
        MetricCompare(MetricBinary("*", "lmkd_kills", 2), ">=", MetricBinary("+", "lmkd_blocked_steps", 3))
    )
    assert isinstance(doubled, MemcgGlobalWhatIfResult) and doubled is not res
    assert _ids(doubled.points) == (id(pts[0]),)
    assert doubled.axis_names == res.axis_names
    assert doubled.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0,)}
    assert _cp_params(doubled) == [(800, 0)]
    assert doubled.values("lmkd_kills") == [2]
    assert doubled.values("lmkd_blocked_steps") == [0]

    # 2) lmkd_blocked_steps / (lmkd_kills + 1) >= 0.5 → 后三点（0 / 0.667 / 1.5 / 1.5）
    per_kill = res.filter_grid(
        MetricCompare(
            MetricBinary("/", "lmkd_blocked_steps", MetricBinary("+", "lmkd_kills", 1)), ">=", 0.5
        )
    )
    assert _ids(per_kill.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert per_kill.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(per_kill) == [(800, 1_000), (850, 0), (850, 1_000)]
    assert per_kill.values("lmkd_blocked_steps") == [2, 3, 3]

    # 3) 与 criteria 叠加：先按 min_adj=850 切片，再 lmkd_kills == 1 → 末两点
    sliced = res.filter_grid(MetricCompare("lmkd_kills", "==", 1), criteria={MIN_ADJ: 850})
    assert _ids(sliced.points) == (id(pts[2]), id(pts[3]))
    assert sliced.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(sliced) == [(850, 0), (850, 1_000)]
    assert sliced.values("lmkd_kills") == [1, 1]

    # 4) 只给轴条件 + 空 where → 等价 subset；两者都没给报旧文案
    only_criteria = res.filter_grid(None, criteria={MIN_ADJ: 850})
    assert _ids(only_criteria.points) == (id(pts[2]), id(pts[3]))
    assert only_criteria.values("lmkd_kills") == [1, 1]
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 5) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricBinary("*", "lmkd_kills", 2), ">", 99))
        )
        == "按指标条件 (lmkd_kills * 2) > 99 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 6) None 派生指标 first_under_min_step >= 1 → (800, 0) 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("first_under_min_step", ">=", 1)))
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    # 7) 未知指标
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("no_such_metric", ">=", 1)))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    # 8) 原网格不变
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _ct_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 9) (lmkd_kills + lmkd_blocked_steps) >= 4 → 行 1 (4) / 行 2 (4)
    total = rep.filter_grid(
        MetricCompare(MetricBinary("+", "lmkd_kills", "lmkd_blocked_steps"), ">=", 4)
    )
    assert isinstance(total, MemcgGlobalCostBenefitReport) and total is not rep
    assert len(total) == 2
    assert _ids(total.rows) == (id(R[1]), id(R[2]))
    assert _ids(total.grid.points) == (id(GP[1]), id(GP[2]))
    assert total.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert total.low_kb == (500,)
    assert total.protect_low == (True,)
    assert total.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_kills for r in total.rows] == [2, 1]
    assert [r.lmkd_blocked_steps for r in total.rows] == [2, 3]

    # 10) 链式：子报告上 not(lmkd_kills >= 2) → 只剩行 2
    chained = total.filter_grid(MetricNot(MetricCompare("lmkd_kills", ">=", 2)))
    assert chained is not total
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert chained.grid.values("lmkd_kills") == [1]
    assert chained.grid.values("lmkd_blocked_steps") == [3]

    # 11) 空结果文案（原报告 3 行 / 子报告 1 行）
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare(MetricBinary("/", "lmkd_blocked_steps", "lmkd_kills"), ">", 5)
            )
        )
        == "按指标条件 (lmkd_blocked_steps / lmkd_kills) > 5 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 12) 报错：未知指标 / 不在行摘要的 first_under_min_step / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("bogus", ">=", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("first_under_min_step", ">=", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 13) 原报告不变
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
