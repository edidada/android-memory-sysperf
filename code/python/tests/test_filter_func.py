"""过滤表达式的标量函数子表达式（`MetricCall`）自测（7.48；knowledge/04 第 4.33 节）。

7.47 给 `filter_grid` 的过滤表达式加了算术子表达式（`MetricBinary` 的 `+ - * /`）与跨指标比较（`MetricCompare`），
但算术操作数只能是「指标名 / 数值 / 二元子式」：写不出 `min(free_kb, 700) >= 700`、`clamp(backpressure_steps, 0, 1) == 1`、
`ceil(reclaimed_file_kb / 700) == 2`、`sqrt(total_reclaimed_kb) >= 30`、`abs(kills - backpressure_steps) >= 1` 这类
「取小 / 取大 / 夹取 / 取整 / 开方 / 绝对值」的标量函数。7.48 在 `memcg_global_filter` 新增
`FILTER_FUNC_ARITY` / `FILTER_FUNC_NAMES` 与 frozen 节点 `MetricCall(name, *args)`（`abs / round / floor / ceil /
sqrt / min / max / clamp`，可任意嵌套并嵌进 `MetricBinary` / `MetricCompare`），求值走 `_call_value`（实参先左后右
求成 `float`），描述走 `_describe_arith`（`名(参1, 参2, ...)`）；六个 what-if / 代价-收益结果类的 `filter_grid` 一行
不改即获得标量函数（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），六个模块同样导出
`MetricCall` 同一对象；`MetricWhere` / 语法糖 / `FILTER_OPS` / `FILTER_ARITH_OPS` / `normalize_where` 平铺契约与
7.47 的报错文案保持原样。

走查 GU ~ GY：
- GU 纯层：`FILTER_FUNC_NAMES` / `FILTER_FUNC_ARITY` 与六个模块的同一对象导出；`MetricCall(name, *args)` 的构造 /
  字段 / eq / hash / repr 与嵌套；全部构造报错文案（未知函数名含非 str / 区分大小写、参数个数、实参校验沿用 7.47 文案、
  先查函数名再查个数再查实参）；`normalize_filter` / `check_filter_expr` 对 `MetricCompare(…, MetricCall, …)` 原样返回、
  放进 `all / any / not` 与序列的归一 / 幂等 / 展平 / 双重取反，`MetricCall` 直接或嵌 `all` 被拒（`算术节点 abs(kills)
  不能直接作为过滤条件，请用 MetricCompare 比较`）、`MetricBinary` 里嵌 `MetricCall` 被拒、旧 `MetricBinary` 文案与
  `normalize_where` 拒绝 `MetricCompare` 不变；`describe_filter` 的九条函数 / 嵌套 / 组合描述；`filter_by_metrics`
  的十六种函数过滤结果（含 `round` 银行家舍入 `2.5 → 2`、`3.5 → 4`、`0.5 → 0`、`-2.5 → -2`，`sqrt(9) == 3`、
  `sqrt(zero)`，`floor` / `ceil` 除法，`clamp` 两端）与短路；
- GV 走查 D 2×2 `lmkd_whatif.WhatIfResult.filter_grid`：`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`——`min` / `max` 封顶、`clamp`、`ceil` / `floor`
  除法、`abs(kills - backpressure_steps)`、`sqrt`、`round` 全留、`all + not`、`all` 序列、空结果文案、`None` 报错、
  未知指标、函数节点直接当条件被拒、旧写法与原网格不变；
- GW 走查 O 6 点与走查 P 6 点 `memcg_whatif.MemcgWhatIfResult.filter_grid`：`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、
  `group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]` 与
  `oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375,
  3 450, 3 475, 3 250, 3 375]`——`max` / `clamp` / `abs` / `min` / `ceil` / `any` / `sqrt` / `round` 全留、空结果、`None`、
  未知指标、直接当条件被拒、原网格不变；
- GX 走查 G 4 行 `cost_benefit.CostBenefitReport.filter_grid`（`peak_some [23.0, 26.0, 30.0, 33.0]`、
  `backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0）+ 走查 Q 12 行
  `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb`
  行 6/7 = 3 350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`）——`abs` / `max` / `round` /
  `floor` / `all + not`、`sqrt` 空结果与负数报错、非数值字段 `zram_compress_order = 'adj'`、`ceil` 比值 / `min` 封顶 /
  `max` 耗时 / `all + not` 剔除、直接当条件被拒、旧写法与原报告不变；
- GY 整机联动两层：what-if CP 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、
  `first_under_min_step [None, 1, 1, 1]`——`abs` / `max` / `min` / `sqrt` / `all + not` / `criteria` 叠加 / 只给轴条件 /
  空结果 / `None` / 未知指标 / 直接当条件被拒）与代价-收益报告 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps
  [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`——`max` / `abs` / `round` 比值 / `min` / 子报告链式 / 空结果（原报告 /
  子报告）/ 报错 / 原报告不变）。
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
    FILTER_FUNC_ARITY,
    FILTER_FUNC_NAMES,
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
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

FUNC_OPTIONS = "'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'"
OPERAND_TAIL = "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 "


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(items) -> tuple:
    return tuple(id(x) for x in items)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_arith / test_filter_sugar / test_top_n_rank 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_arith / test_top_n_rank 同口径） ----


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
# GU：纯层（MetricCall 构造 / 求值 / 归一 / 描述 / 过滤）
# ---------------------------------------------------------------------------


def _func_points():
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


def test_filter_func_pure_layer():
    """走查 GU：标量函数节点 MetricCall 的构造、求值、归一、描述与过滤纯层行为。"""
    # 1) 常量与六个模块导出同一对象
    assert FILTER_FUNC_NAMES == ("abs", "round", "floor", "ceil", "sqrt", "min", "max", "clamp")
    assert FILTER_FUNC_ARITY == {
        "abs": 1,
        "round": 1,
        "floor": 1,
        "ceil": 1,
        "sqrt": 1,
        "min": 2,
        "max": 2,
        "clamp": 3,
    }
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    assert mgf.FILTER_FUNC_NAMES == FILTER_FUNC_NAMES
    assert mgf.FILTER_FUNC_ARITY is FILTER_FUNC_ARITY
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricCall is MetricCall
        assert mod.MetricBinary is MetricBinary
        assert mod.MetricCompare is MetricCompare
        assert mod.MetricWhere is MetricWhere
    assert mgf.MetricCall is MetricCall

    # 2) 节点构造 / 字段 / eq / hash / repr / 嵌套
    abs_call = MetricCall("abs", "kills")
    assert (abs_call.name, abs_call.args) == ("abs", ("kills",))
    assert MetricCall("abs", "kills") == abs_call
    assert hash(MetricCall("abs", "kills")) == hash(abs_call)
    assert abs_call != MetricCall("abs", "steps")
    assert len({MetricCall("abs", "kills"), MetricCall("abs", "kills"), MetricCall("abs", "steps")}) == 2
    assert repr(abs_call) == "MetricCall(name='abs', args=('kills',))"
    mn = MetricCall("min", "free", 100)
    assert (mn.name, mn.args) == ("min", ("free", 100))
    assert mn.args[1] == 100
    nested_call = MetricCall("max", MetricCall("min", "a", "b"), MetricCall("abs", "c"))
    assert nested_call.name == "max"
    assert nested_call.args[0] == MetricCall("min", "a", "b")
    assert nested_call.args[1] == MetricCall("abs", "c")
    inner = MetricCall("abs", MetricBinary("-", "kills", 1))
    assert inner.args == (MetricBinary("-", "kills", 1),)
    assert MetricBinary("+", MetricCall("abs", "delta"), 1).left == MetricCall("abs", "delta")
    assert MetricBinary("*", 2, MetricCall("sqrt", "steps")).right == MetricCall("sqrt", "steps")
    assert MetricCompare(MetricCall("sqrt", "steps"), ">=", 1).left == MetricCall("sqrt", "steps")
    assert MetricCompare("kills", ">=", MetricCall("round", "steps")).right == MetricCall("round", "steps")
    for name, arity in (
        ("abs", 1),
        ("round", 1),
        ("floor", 1),
        ("ceil", 1),
        ("sqrt", 1),
        ("min", 2),
        ("max", 2),
        ("clamp", 3),
    ):
        assert FILTER_FUNC_ARITY[name] == arity
        if arity == 1:
            args = ("kills",)
        elif arity == 2:
            args = ("kills", "steps")
        else:
            args = ("kills", 0, 10)
        call = MetricCall(name, *args)
        assert (call.name, call.args) == (name, args)

    # 3) 构造校验与报错文案（先函数名、再参数个数、再实参）
    unknown_tail = f"（可选: {FUNC_OPTIONS}）"
    assert _val_err(lambda: MetricCall("log", "kills")) == f"未知算术函数 'log'{unknown_tail}"
    assert _val_err(lambda: MetricCall("log")) == f"未知算术函数 'log'{unknown_tail}"
    assert _val_err(lambda: MetricCall("ABS", "kills")) == f"未知算术函数 'ABS'{unknown_tail}"
    assert _val_err(lambda: MetricCall(None, "kills")) == f"未知算术函数 None{unknown_tail}"
    assert _val_err(lambda: MetricCall(["abs"], "kills")) == f"未知算术函数 ['abs']{unknown_tail}"
    assert _val_err(lambda: MetricCall("abs")) == "算术函数 'abs' 需要 1 个参数，得到 0 个"
    assert _val_err(lambda: MetricCall("abs", "a", "b")) == "算术函数 'abs' 需要 1 个参数，得到 2 个"
    assert _val_err(lambda: MetricCall("sqrt")) == "算术函数 'sqrt' 需要 1 个参数，得到 0 个"
    assert _val_err(lambda: MetricCall("round", "a", 1)) == "算术函数 'round' 需要 1 个参数，得到 2 个"
    assert _val_err(lambda: MetricCall("floor")) == "算术函数 'floor' 需要 1 个参数，得到 0 个"
    assert _val_err(lambda: MetricCall("ceil")) == "算术函数 'ceil' 需要 1 个参数，得到 0 个"
    assert _val_err(lambda: MetricCall("min", "a")) == "算术函数 'min' 需要 2 个参数，得到 1 个"
    assert _val_err(lambda: MetricCall("max", "a", "b", "c")) == "算术函数 'max' 需要 2 个参数，得到 3 个"
    assert _val_err(lambda: MetricCall("clamp", "a", 0)) == "算术函数 'clamp' 需要 3 个参数，得到 2 个"
    assert _val_err(lambda: MetricCall("clamp", "a", 0, 1, 2)) == "算术函数 'clamp' 需要 3 个参数，得到 4 个"
    # 个数先于实参校验：min 只给 1 个 None 参数时报个数而不是操作数
    assert _val_err(lambda: MetricCall("min", None)) == "算术函数 'min' 需要 2 个参数，得到 1 个"
    # 实参校验沿用 7.47 文案（不列出 MetricCall）
    assert _val_err(lambda: MetricCall("abs", "")) == "算术表达式里的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricCall("min", "a", "")) == "算术表达式里的指标名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricCall("abs", True)) == "算术表达式操作数不能是 bool，得到 True"
    assert _val_err(lambda: MetricCall("min", "a", False)) == "算术表达式操作数不能是 bool，得到 False"
    assert _val_err(lambda: MetricCall("abs", float("nan"))) == "算术表达式操作数必须是有限数值，得到 nan"
    assert _val_err(lambda: MetricCall("clamp", "a", float("inf"), 1)) == "算术表达式操作数必须是有限数值，得到 inf"
    assert _val_err(lambda: MetricCall("abs", None)) == OPERAND_TAIL + "None"
    assert _val_err(lambda: MetricCall("abs", ["kills"])) == OPERAND_TAIL + "['kills']"
    assert _val_err(lambda: MetricBinary("+", MetricCall("abs", "k"), None)) == OPERAND_TAIL + "None"
    assert _val_err(lambda: MetricCompare(MetricCall("abs", "k"), ">=", True)) == "算术表达式操作数不能是 bool，得到 True"

    # 4) normalize_filter / check_filter_expr
    node = MetricCompare(MetricCall("abs", "kills"), ">=", 1)
    assert normalize_filter(node) is node
    assert check_filter_expr(node) is node
    assert normalize_filter([node, node]) == MetricAll((node, node))
    assert normalize_filter({"all": [node, {"not": MetricCompare("kills", ">=", 1)}]}) == MetricAll(
        (node, MetricNot(MetricCompare("kills", ">=", 1)))
    )
    assert normalize_filter({"any": [node, MetricCompare("steps", "<", 2)]}) == MetricAny(
        (node, MetricCompare("steps", "<", 2))
    )
    assert normalize_filter(MetricNot(MetricNot(node))) == node
    assert normalize_filter([node, [node]]) == MetricAll((node, node))
    # 直接传 MetricCall 被拒：独立 / 走 check_filter_expr / 嵌 all / 嵌套实参 / MetricBinary 里嵌函数
    abs_msg = "算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    assert _val_err(lambda: normalize_filter(MetricCall("abs", "kills"))) == abs_msg
    assert _val_err(lambda: check_filter_expr(MetricCall("abs", "kills"))) == abs_msg
    assert _val_err(lambda: MetricAll((MetricCall("abs", "kills"),))) == abs_msg
    assert _val_err(lambda: normalize_filter({"all": [MetricCall("abs", "kills")]})) == abs_msg
    assert _val_err(lambda: normalize_filter({"not": MetricCall("abs", "kills")})) == abs_msg
    assert (
        _val_err(lambda: normalize_filter(MetricCall("abs", MetricBinary("+", "kills", 1))))
        == "算术节点 abs((kills + 1)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricCall("clamp", "kills", 0, 10)))
        == "算术节点 clamp(kills, 0, 10) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricCall("round", "kills")))
        == "算术节点 round(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricCall("sqrt", "steps")))
        == "算术节点 sqrt(steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricBinary("+", MetricCall("abs", "kills"), 1)))
        == "算术节点 (abs(kills) + 1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricCall("max", MetricCall("min", "a", "b"), MetricCall("abs", "c"))))
        == "算术节点 max(min(a, b), abs(c)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 旧契约与 7.47 文案不变
    assert (
        _val_err(lambda: normalize_filter(MetricBinary("+", "kills", 1)))
        == "算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert normalize_filter(("kills", ">=", 2)) == MetricWhere("kills", ">=", 2)
    assert normalize_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    assert _val_err(lambda: normalize_where(MetricCompare("kills", ">=", 2))) == UNSUPPORTED_COMPARE
    assert _val_err(lambda: check_filter_where(MetricCompare("kills", ">=", 2))) == UNSUPPORTED_COMPARE
    assert check_filter_where(("kills", ">=", 2)) == (MetricWhere("kills", ">=", 2),)
    assert _val_err(lambda: check_filter_expr([])) == FILTER_GRID_NO_CONDITIONS
    assert normalize_filter(None) is None
    assert normalize_filter([]) is None
    assert describe_filter(None) == "（空）"

    # 5) describe_filter / _describe_arith
    assert describe_filter(MetricCompare(MetricCall("abs", "delta"), "<=", 2)) == "abs(delta) <= 2"
    assert (
        describe_filter(MetricCompare(MetricCall("min", "free_kb", 100), ">=", 50))
        == "min(free_kb, 100) >= 50"
    )
    assert (
        describe_filter(
            MetricCompare(MetricCall("clamp", MetricBinary("+", "kills", "steps"), 0, 10), "==", 10)
        )
        == "clamp((kills + steps), 0, 10) == 10"
    )
    assert (
        describe_filter(MetricCompare(MetricBinary("/", MetricCall("sqrt", "steps"), 2), ">=", 1))
        == "(sqrt(steps) / 2) >= 1"
    )
    assert (
        describe_filter(MetricCompare(MetricCall("abs", MetricBinary("-", "kills", 1)), ">=", 2))
        == "abs((kills - 1)) >= 2"
    )
    assert (
        describe_filter(MetricCompare(MetricCall("round", "kills"), "==", 4))
        == "round(kills) == 4"
    )
    assert (
        describe_filter(MetricCompare(MetricCall("max", "kills", 1.5), "==", 1.5))
        == "max(kills, 1.5) == 1.5"
    )
    assert (
        describe_filter(
            [MetricCompare("kills", ">=", 1), MetricCompare(MetricCall("round", "kills"), "==", 4)]
        )
        == "kills >= 1 且 round(kills) == 4"
    )
    assert (
        describe_filter({"not": MetricCompare(MetricCall("min", "kills", "steps"), ">=", 3)})
        == "非(min(kills, steps) >= 3)"
    )
    assert (
        describe_filter(
            MetricCompare(MetricCall("max", MetricCall("min", "a", "b"), MetricCall("abs", "c")), ">=", 1)
        )
        == "max(min(a, b), abs(c)) >= 1"
    )

    # 6) filter_by_metrics：标量函数 / 嵌套 / 常量 / 银行家舍入
    points = _func_points()
    a, b, c = points

    def keep(where):
        return filter_by_metrics(points, where, metric_getter=_synth_getter)

    def names(kept):
        return [p.name for p in kept]

    assert (
        names(keep(MetricCompare(MetricCall("abs", MetricBinary("-", "kills", "steps")), ">=", 2)))
        == ["a", "b"]
    )
    assert names(keep(MetricCompare(MetricCall("min", "kills", "free"), ">=", 3))) == ["a"]
    assert names(keep(MetricCompare(MetricCall("max", "kills", 3), "==", 4))) == ["a"]
    # clamp(kills, 1, 3) == 3 → 仅 a（a: 4 → 3；c: 2.5 在 [1, 3] 内保持 2.5）
    assert names(keep(MetricCompare(MetricCall("clamp", "kills", 1, 3), "==", 3))) == ["a"]
    assert keep(MetricCompare(MetricCall("clamp", "kills", 1, 3), "==", 3)) == (a,)
    assert (
        names(keep(MetricCompare(MetricCall("floor", MetricBinary("/", "free", "steps")), ">=", 2)))
        == ["a", "c"]
    )
    assert (
        names(keep(MetricCompare(MetricCall("ceil", MetricBinary("/", "free", "steps")), "==", 3)))
        == ["c"]
    )
    assert (
        names(keep(MetricCompare(MetricCall("round", MetricBinary("/", "free", "steps")), "==", 1)))
        == ["b"]
    )
    assert (
        names(keep(MetricCompare(MetricCall("round", MetricBinary("/", "steps", 4)), "==", 0)))
        == ["a", "c"]
    )
    assert names(keep(MetricCompare(MetricCall("round", 2.5), "==", 2))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("round", 3.5), "==", 4))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("round", 0.5), "==", 0))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("round", -2.5), "==", -2))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("sqrt", "steps"), ">=", 2))) == ["b"]
    assert names(keep(MetricCompare(MetricCall("sqrt", 9), "==", 3))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("sqrt", "zero"), "==", 0))) == ["a", "b", "c"]
    assert names(keep(MetricCompare(MetricCall("min", 3, 5), "==", 3))) == ["a", "b", "c"]
    assert (
        names(keep(MetricCompare(MetricCall("abs", MetricBinary("-", "kills", "steps")), "<", 1)))
        == ["c"]
    )
    assert keep(None) == (a, b, c)

    # 7) 求值报错：None / bool / 非数值 / NaN / 除零 / sqrt 负数 / clamp 上下界颠倒 / 左实参优先 / 未知指标
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("abs", "text"), ">=", 0)))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("max", "kills", "text"), ">=", 0)))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("min", "flag", 1), ">=", 0)))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("abs", "nil"), ">=", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("abs", "nan"), ">=", 0)))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("sqrt", MetricBinary("-", 0, "kills")), ">=", 0)))
        == "算术函数 'sqrt' 的参数不能为负，得到 -4.0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("sqrt", -4), ">=", 0)))
        == "算术函数 'sqrt' 的参数不能为负，得到 -4.0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("clamp", "kills", 5, 2), ">=", 0)))
        == "算术函数 'clamp' 的下界 5.0 不能大于上界 2.0"
    )
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("min", "nil", "flag"), ">=", 0)))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: keep(MetricCompare(MetricCall("max", MetricBinary("+", "nil", "flag"), 1), ">=", 0))
        )
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: keep(MetricCompare(MetricCall("abs", MetricBinary("/", "kills", "zero")), ">=", 0))
        )
        == "算术表达式除数不能为 0"
    )
    assert _val_err(lambda: keep(MetricCompare(MetricCall("abs", "bogus"), ">=", 0))) == "未知指标 'bogus'"
    assert (
        _val_err(lambda: keep(MetricCompare(MetricCall("clamp", "kills", "bogus", 2), ">=", 0)))
        == "未知指标 'bogus'"
    )

    # 8) 短路：OR 首支已为真时不再求值右侧的函数节点；全表求值才会报错
    short = [a]
    kept_one = filter_by_metrics(
        short,
        MetricAny(
            (MetricWhere("kills", "==", 4), MetricCompare(MetricCall("abs", "nope"), ">=", 0))
        ),
        metric_getter=_synth_getter,
    )
    assert names(kept_one) == ["a"]
    assert (
        _val_err(
            lambda: keep(
                MetricAny(
                    (MetricWhere("kills", "==", 4), MetricCompare(MetricCall("abs", "nope"), ">=", 0))
                )
            )
        )
        == "未知指标 'nope'"
    )
    assert (
        _val_err(
            lambda: keep(
                MetricAll(
                    (
                        MetricCompare(MetricCall("abs", "kills"), ">=", 1),
                        MetricCompare(MetricCall("abs", "nope"), ">=", 0),
                    )
                )
            )
        )
        == "未知指标 'nope'"
    )

    # 9) 原表不变
    assert names(points) == ["a", "b", "c"]
    assert [p.summary["kills"] for p in points] == [4, 0, 2.5]


# ---------------------------------------------------------------------------
# GV：走查 D 4 点 WhatIfResult（lmkd_whatif）
# ---------------------------------------------------------------------------


def test_func_filter_on_walkthrough_d_lmkd():
    """走查 GV：走查 D 2×2 网格 —— 标量函数 / 嵌套 / 布尔组合 / 函数描述 / 报错 / 原网格不变。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) min(reclaimed_file_kb, 700) >= 700 → P2 / P3（回收 800 封顶到 700 仍 >= 700；600 封顶为 600）
    low_cap = res.filter_grid(MetricCompare(MetricCall("min", "reclaimed_file_kb", 700), ">=", 700))
    assert isinstance(low_cap, WhatIfResult) and low_cap is not res
    assert _ids(low_cap.points) == (id(p2), id(p3))
    assert low_cap.axis_names == res.axis_names
    assert low_cap.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert low_cap.values("reclaimed_file_kb") == [800, 800]
    assert low_cap.values("kills") == [0, 0]

    # 2) max(reclaimed_file_kb, 700) == 700 → P0 / P1（600 抬到 700；800 保持 800）
    high_cap = res.filter_grid(MetricCompare(MetricCall("max", "reclaimed_file_kb", 700), "==", 700))
    assert _ids(high_cap.points) == (id(p0), id(p1))
    assert high_cap.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert high_cap.values("reclaimed_file_kb") == [600, 600]
    assert high_cap.values("kills") == [1, 0]

    # 3) clamp(backpressure_steps, 0, 1) == 1 → P2 / P3（bp 2 夹到 1；bp 0 留 0）
    clamped = res.filter_grid(MetricCompare(MetricCall("clamp", "backpressure_steps", 0, 1), "==", 1))
    assert _ids(clamped.points) == (id(p2), id(p3))
    assert clamped.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert clamped.values("backpressure_steps") == [2, 2]

    # 4) ceil(reclaimed_file_kb / 700) == 2 → P2 / P3（800/700 = 1.143 → 2；600/700 = 0.857 → 1）
    ceiled = res.filter_grid(
        MetricCompare(MetricCall("ceil", MetricBinary("/", "reclaimed_file_kb", 700)), "==", 2)
    )
    assert _ids(ceiled.points) == (id(p2), id(p3))
    assert ceiled.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ceiled.values("reclaimed_file_kb") == [800, 800]

    # 5) floor(reclaimed_file_kb / 700) == 0 → P0 / P1（0.857 → 0；1.143 → 1）
    floored = res.filter_grid(
        MetricCompare(MetricCall("floor", MetricBinary("/", "reclaimed_file_kb", 700)), "==", 0)
    )
    assert _ids(floored.points) == (id(p0), id(p1))
    assert floored.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert floored.values("reclaimed_file_kb") == [600, 600]

    # 6) abs(kills - backpressure_steps) >= 1 → P0（1）/ P2（2）/ P3（2），P1 为 0
    deviation = res.filter_grid(
        MetricCompare(MetricCall("abs", MetricBinary("-", "kills", "backpressure_steps")), ">=", 1)
    )
    assert _ids(deviation.points) == (id(p0), id(p2), id(p3))
    assert deviation.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert deviation.values("kills") == [1, 0, 0]
    assert deviation.values("backpressure_steps") == [0, 2, 2]

    # 7) sqrt(reclaimed_file_kb / 150) >= 2.3 → P2 / P3（sqrt(4) = 2.0；sqrt(5.333) ≈ 2.309）
    rooted = res.filter_grid(
        MetricCompare(MetricCall("sqrt", MetricBinary("/", "reclaimed_file_kb", 150)), ">=", 2.3)
    )
    assert _ids(rooted.points) == (id(p2), id(p3))
    assert rooted.values("reclaimed_file_kb") == [800, 800]

    # 8) round(reclaimed_file_kb / 1000) == 1 → 全留（0.6 / 0.8 都舍入到 1）
    rounded = res.filter_grid(
        MetricCompare(MetricCall("round", MetricBinary("/", "reclaimed_file_kb", 1000)), "==", 1)
    )
    assert _ids(rounded.points) == (id(p0), id(p1), id(p2), id(p3))
    assert rounded.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert rounded.values("reclaimed_file_kb") == [600, 600, 800, 800]

    # 9) all(min(backpressure_steps, 1) == 0, not(kills >= 1)) → P1（bp 0 且未杀）
    combo = res.filter_grid(
        {
            "all": [
                MetricCompare(MetricCall("min", "backpressure_steps", 1), "==", 0),
                {"not": MetricCompare("kills", ">=", 1)},
            ]
        }
    )
    assert _ids(combo.points) == (id(p1),)
    assert combo.axis_values == {SOME: (40.0,), THRASH: (300.0,)}
    assert combo.values("backpressure_steps") == [0]
    assert combo.values("kills") == [0]

    # 10) 序列写法（隐式 AND）：[abs(kills - bp) >= 1, clamp(kills, 0, 1) == 1] → P0
    seq = res.filter_grid(
        [
            MetricCompare(MetricCall("abs", MetricBinary("-", "kills", "backpressure_steps")), ">=", 1),
            MetricCompare(MetricCall("clamp", "kills", 0, 1), "==", 1),
        ]
    )
    assert _ids(seq.points) == (id(p0),)
    assert seq.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert seq.values("kills") == [1]
    assert seq.values("first_kill_step") == [2]

    # 11) 四种写法等价：直接节点 / {"all": [...]} / 单元素序列 / 双重取反
    root_node = MetricCompare(MetricCall("sqrt", MetricBinary("/", "reclaimed_file_kb", 150)), ">=", 2.3)
    for where in (root_node, {"all": [root_node]}, [root_node], MetricNot(MetricNot(root_node))):
        other = res.filter_grid(where)
        assert other is not res and other is not rooted
        assert _ids(other.points) == (id(p2), id(p3))
        assert other.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
        assert other.values("reclaimed_file_kb") == [800, 800]

    # 12) 空结果文案带函数描述
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricCall("min", "reclaimed_file_kb", 700), ">", 999))
        )
        == "按指标条件 min(reclaimed_file_kb, 700) > 999 过滤后没有任何点（当前网格共 4 个点）"
    )
    # 13) None 派生指标：abs(first_kill_step) 在 P1 处 None 报错
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("abs", "first_kill_step"), ">=", 0)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 14) 未知指标
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("abs", "nope"), ">=", 0)))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    # 15) 函数节点直接当条件被拒（走真实 filter_grid）
    assert (
        _val_err(lambda: res.filter_grid(MetricCall("abs", "kills")))
        == "算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    # 16) 旧写法（MetricWhere 三元组）照旧 → P0；空条件
    legacy = res.filter_grid(("kills", ">=", 1))
    assert _ids(legacy.points) == (id(p0),)
    assert legacy.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 17) 原网格不变
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("first_kill_step") == [2, None, None, None]


# ---------------------------------------------------------------------------
# GW：走查 O 6 点 + 走查 P 6 点 MemcgWhatIfResult（memcg_whatif）
# ---------------------------------------------------------------------------


def test_func_filter_on_walkthrough_o_and_p_memcg():
    """走查 GW：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的标量函数过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) max(throttled, swapped) >= 600 → O3 (max(1, 900) = 900) / O5 (max(0, 600) = 600)
    bigger = res.filter_grid(
        MetricCompare(MetricCall("max", "group.bg.throttled_steps", "group.bg.swapped_kb"), ">=", 600)
    )
    assert isinstance(bigger, MemcgWhatIfResult) and bigger is not res
    assert _ids(bigger.points) == (id(o3), id(o5))
    assert bigger.axis_names == res.axis_names
    assert bigger.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert bigger.values("group.bg.throttled_steps") == [1, 0]
    assert bigger.values("group.bg.swapped_kb") == [900, 600]

    # 2) clamp(throttled, 0, 2) == 2 → O2（3 夹到 2）/ O4（2）
    capped = res.filter_grid(MetricCompare(MetricCall("clamp", "group.bg.throttled_steps", 0, 2), "==", 2))
    assert _ids(capped.points) == (id(o2), id(o4))
    assert capped.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert capped.values("group.bg.throttled_steps") == [3, 2]

    # 3) abs(throttled - 1) == 1 → O0 / O1（|0 - 1| = 1）/ O4（|2 - 1| = 1）/ O5；O2 为 2、O3 为 0
    offset = res.filter_grid(
        MetricCompare(MetricCall("abs", MetricBinary("-", "group.bg.throttled_steps", 1)), "==", 1)
    )
    assert _ids(offset.points) == (id(o0), id(o1), id(o4), id(o5))
    assert offset.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert offset.values("group.bg.throttled_steps") == [0, 0, 2, 0]

    # 4) min(free_kb, 2800) == 2800 → O2 / O3 / O4 / O5（free 2 900 ~ 3 350；O0 / O1 的 2 700 封顶为 2 700）
    floored_free = res.filter_grid(MetricCompare(MetricCall("min", "free_kb", 2_800), "==", 2_800))
    assert _ids(floored_free.points) == (id(o2), id(o3), id(o4), id(o5))
    assert floored_free.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert floored_free.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 5) ceil(swapped / 600) == 1 → O5（600/600 = 1）；O3 的 900/600 = 1.5 → 2；其余 0 → 0
    ceiled = res.filter_grid(
        MetricCompare(MetricCall("ceil", MetricBinary("/", "group.bg.swapped_kb", 600)), "==", 1)
    )
    assert _ids(ceiled.points) == (id(o5),)
    assert ceiled.axis_values == {BG_HIGH: (1_600,), ZRAM: (1_000,)}
    assert ceiled.values("group.bg.swapped_kb") == [600]
    assert ceiled.values("group.bg.throttled_steps") == [0]

    # 6) any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1) → O2 / O4 / O5
    either = res.filter_grid(
        {
            "any": [
                MetricCompare(MetricCall("clamp", "group.bg.throttled_steps", 0, 2), "==", 2),
                MetricCompare(MetricCall("ceil", MetricBinary("/", "group.bg.swapped_kb", 600)), "==", 1),
            ]
        }
    )
    assert _ids(either.points) == (id(o2), id(o4), id(o5))
    assert either.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert either.values("group.bg.throttled_steps") == [3, 2, 0]
    assert either.values("group.bg.swapped_kb") == [0, 0, 600]

    # 7) 空结果文案：函数实参里的点号指标名原样输出
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricCall("clamp", "group.bg.throttled_steps", 0, 1), ">", 5)
            )
        )
        == "按指标条件 clamp(group.bg.throttled_steps, 0, 1) > 5 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 8) 未知指标 / 函数节点直接当条件被拒 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("abs", "bogus"), ">=", 1)))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCall("round", "free_kb")))
        == "算术节点 round(free_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 6
    assert _ids(res.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert res.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]

    # ---- 走查 P ----
    res_p = _walk_p_grid()
    assert len(res_p) == 6
    assert res_p.axis_names == (APP_MAX, CR)
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert res_p.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    p0, p1, p2, p3, p4, p5 = res_p.points

    # 9) min(oom_kills_total, 1) == 1 → P2 / P3（有 OOM 击杀的档位）
    capped_kills = res_p.filter_grid(MetricCompare(MetricCall("min", "oom_kills_total", 1), "==", 1))
    assert isinstance(capped_kills, MemcgWhatIfResult) and capped_kills is not res_p
    assert _ids(capped_kills.points) == (id(p2), id(p3))
    assert capped_kills.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert capped_kills.values("oom_kills_total") == [1, 1]
    assert capped_kills.values("first_oom_kill_step") == [3, 3]

    # 10) sqrt(free_kb / 100) >= 5.8 → P1 (33.75) / P2 (34.5) / P3 (34.75) / P5 (33.75)；P0 / P4 的 32.5 → 5.70
    rooted = res_p.filter_grid(
        MetricCompare(MetricCall("sqrt", MetricBinary("/", "free_kb", 100)), ">=", 5.8)
    )
    assert _ids(rooted.points) == (id(p1), id(p2), id(p3), id(p5))
    assert rooted.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert rooted.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    assert rooted.values("oom_kills_total") == [0, 1, 1, 0]

    # 11) clamp(free_kb, 3300, 3400) == 3300 → P0 / P4（3 250 抬到 3 300；3 375 留 3 375；3 450 / 3 475 夹到 3 400）
    clamped_free = res_p.filter_grid(
        MetricCompare(MetricCall("clamp", "free_kb", 3_300, 3_400), "==", 3_300)
    )
    assert _ids(clamped_free.points) == (id(p0), id(p4))
    assert clamped_free.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert clamped_free.values("free_kb") == [3_250, 3_250]

    # 12) round(free_kb / 1000) == 3 → 全留（3.25 / 3.375 / 3.45 / 3.475 都舍入到 3）
    rounded = res_p.filter_grid(
        MetricCompare(MetricCall("round", MetricBinary("/", "free_kb", 1000)), "==", 3)
    )
    assert _ids(rounded.points) == _ids(res_p.points)
    assert rounded.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert rounded.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]

    # 13) 空结果文案 / None 报错 / 直接当条件被拒 / 原网格不变
    assert (
        _val_err(
            lambda: res_p.filter_grid(MetricCompare(MetricCall("max", "oom_kills_total", 1), "<", 0))
        )
        == "按指标条件 max(oom_kills_total, 1) < 0 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCompare(MetricCall("abs", "first_oom_kill_step"), ">=", 0)))
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res_p.filter_grid(MetricCall("sqrt", "free_kb")))
        == "算术节点 sqrt(free_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]


# ---------------------------------------------------------------------------
# GX：走查 G 4 行 + 走查 Q 12 行代价-收益报告
# ---------------------------------------------------------------------------


def test_func_filter_on_cost_benefit_reports():
    """走查 GX：走查 G 4 行 CostBenefitReport 与走查 Q 12 行 MemcgCostBenefitReport 的标量函数过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.backpressure_compress_ms for r in cb.rows] == [4.0, 4.0, 2.0, 2.0]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) abs(peak_some - backpressure_compress_ms) >= 27 → C（|30 - 2| = 28）/ D（|33 - 2| = 31）
    gap = cb.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "peak_some", "backpressure_compress_ms")), ">=", 27
        )
    )
    assert isinstance(gap, CostBenefitReport) and gap is not cb
    assert _ids(gap.rows) == (id(r2), id(r3))
    assert _ids(gap.grid.points) == (id(g2), id(g3))
    assert gap.some_thresholds == (20.0,)
    assert gap.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in gap.rows] == [30.0, 33.0]

    # 2) max(peak_some, backpressure_compress_ms) <= 26 → A（23）/ B（26）；C / D 为 30 / 33
    capped = cb.filter_grid(
        MetricCompare(MetricCall("max", "peak_some", "backpressure_compress_ms"), "<=", 26)
    )
    assert _ids(capped.rows) == (id(r0), id(r1))
    assert _ids(capped.grid.points) == (id(g0), id(g1))
    assert capped.some_thresholds == (6.0,)
    assert capped.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in capped.rows] == [23.0, 26.0]

    # 3) round(peak_some / 10) == 3 → B（2.6 → 3）/ C（3.0）/ D（3.3 → 3）；A 的 2.3 → 2
    scaled = cb.filter_grid(
        MetricCompare(MetricCall("round", MetricBinary("/", "peak_some", 10)), "==", 3)
    )
    assert _ids(scaled.rows) == (id(r1), id(r2), id(r3))
    assert _ids(scaled.grid.points) == (id(g1), id(g2), id(g3))
    assert scaled.some_thresholds == (6.0, 20.0)
    assert scaled.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in scaled.rows] == [26.0, 30.0, 33.0]

    # 4) all(round(peak_some / 10) >= 3, not(max(peak_some, 30) > 30)) → B / C（D：max(33, 30) = 33 > 30 被排除）
    filtered = cb.filter_grid(
        {
            "all": [
                MetricCompare(MetricCall("round", MetricBinary("/", "peak_some", 10)), ">=", 3),
                {"not": MetricCompare(MetricCall("max", "peak_some", 30), ">", 30)},
            ]
        }
    )
    assert _ids(filtered.rows) == (id(r1), id(r2))
    assert _ids(filtered.grid.points) == (id(g1), id(g2))
    assert filtered.some_thresholds == (6.0, 20.0)
    assert filtered.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in filtered.rows] == [26.0, 30.0]
    assert [r.backpressure_steps for r in filtered.rows] == [2, 1]

    # 5) floor(backpressure_compress_ms / 3) == 1 → A / B（4/3 = 1.333 → 1；C / D 的 2/3 = 0.667 → 0）
    slowed = cb.filter_grid(
        MetricCompare(
            MetricCall("floor", MetricBinary("/", "backpressure_compress_ms", 3)), "==", 1
        )
    )
    assert _ids(slowed.rows) == (id(r0), id(r1))
    assert _ids(slowed.grid.points) == (id(g0), id(g1))
    assert slowed.some_thresholds == (6.0,)
    assert slowed.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_compress_ms for r in slowed.rows] == [4.0, 4.0]

    # 6) 空结果文案（sqrt 嵌套） / sqrt 参数为负
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricCall("sqrt", "peak_some"), ">", 99)))
        == "按指标条件 sqrt(peak_some) > 99 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare(MetricCall("sqrt", MetricBinary("-", "backpressure_steps", "peak_some")), ">=", 0)
            )
        )
        == "算术函数 'sqrt' 的参数不能为负，得到 -21.0"
    )
    # 7) 非数值快照字段 / 未知指标 / 函数节点直接当条件被拒 / 旧写法
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricCall("abs", "zram_compress_order"), ">=", 1)))
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricCall("abs", "bogus"), ">=", 1)))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCall("floor", "peak_some")))
        == "算术节点 floor(peak_some) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    legacy = cb.filter_grid(("compress_ms", "==", 6.0))
    assert _ids(legacy.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS

    # 8) 原报告不变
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

    # 9) sqrt(total_reclaimed_kb) >= 30 → 行 6 / 7（sqrt(1100) ≈ 33.17；sqrt(800) ≈ 28.28）
    root_total = mq.filter_grid(MetricCompare(MetricCall("sqrt", "total_reclaimed_kb"), ">=", 30))
    assert isinstance(root_total, MemcgCostBenefitReport) and root_total is not mq
    assert _ids(root_total.rows) == (id(R[6]), id(R[7]))
    assert _ids(root_total.grid.points) == (id(GP[6]), id(GP[7]))
    assert root_total.high_kb == (1_000,)
    assert root_total.zram_limit_kb == (1_000,)
    assert root_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in root_total.rows] == [1_100, 1_100]
    assert [r.compress_ms for r in root_total.rows] == [0.0, 4.5]

    # 10) max(compress_ms, 1) > 1 → 行 7（4.5）/ 行 11（3.0）；0.0 抬到 1 后不 > 1
    slowed_q = mq.filter_grid(MetricCompare(MetricCall("max", "compress_ms", 1), ">", 1))
    assert _ids(slowed_q.rows) == (id(R[7]), id(R[11]))
    assert _ids(slowed_q.grid.points) == (id(GP[7]), id(GP[11]))
    assert slowed_q.high_kb == (1_000, 1_600)
    assert slowed_q.zram_limit_kb == (1_000,)
    assert slowed_q.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in slowed_q.rows] == [4.5, 3.0]

    # 11) min(total_reclaimed_kb, 500) == 500 → 行 6 / 7 / 10 / 11（1100 封顶到 500；800 封顶到 500）
    capped_q = mq.filter_grid(MetricCompare(MetricCall("min", "total_reclaimed_kb", 500), "==", 500))
    assert _ids(capped_q.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(capped_q.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert capped_q.high_kb == (1_000, 1_600)
    assert capped_q.zram_limit_kb == (1_000,)
    assert capped_q.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in capped_q.rows] == [1_100, 1_100, 800, 800]

    # 12) ceil(total_reclaimed_kb / free_floor_kb) == 1 → 行 4 ~ 11（比值 > 0 的 8 行；前 4 行比值 0 → 0）
    positive = mq.filter_grid(
        MetricCompare(MetricCall("ceil", MetricBinary("/", "total_reclaimed_kb", "free_floor_kb")), "==", 1)
    )
    assert _ids(positive.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7, 8, 9, 10, 11))
    assert _ids(positive.grid.points) == tuple(id(GP[i]) for i in (4, 5, 6, 7, 8, 9, 10, 11))
    assert positive.high_kb == (1_000, 1_600)
    assert positive.zram_limit_kb == (0, 1_000)
    assert positive.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in positive.rows] == [200, 200, 1_100, 1_100, 200, 200, 800, 800]

    # 13) all(ceil(ratio) == 1, not(max(compress_ms, 3) > 3)) → 行 4 / 5 / 6 / 8 / 9 / 10 / 11
    # （行 7 的 4.5 被排除；行 11 的 3.0 抬到 3 后不 > 3，保留）
    culled = mq.filter_grid(
        {
            "all": [
                MetricCompare(
                    MetricCall("ceil", MetricBinary("/", "total_reclaimed_kb", "free_floor_kb")), "==", 1
                ),
                {"not": MetricCompare(MetricCall("max", "compress_ms", 3), ">", 3)},
            ]
        }
    )
    assert _ids(culled.rows) == tuple(id(R[i]) for i in (4, 5, 6, 8, 9, 10, 11))
    assert _ids(culled.grid.points) == tuple(id(GP[i]) for i in (4, 5, 6, 8, 9, 10, 11))
    assert culled.high_kb == (1_000, 1_600)
    assert culled.zram_limit_kb == (0, 1_000)
    assert culled.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in culled.rows] == [200, 200, 1_100, 200, 200, 800, 800]
    assert [r.compress_ms for r in culled.rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0]

    # 14) 空结果文案（嵌套函数 + 算术）/ 未知指标 / 直接当条件被拒 / 空条件 / 原报告不变
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare(
                    MetricCall("abs", MetricBinary("-", "compress_ms", "total_reclaimed_kb")), ">", 99_999
                )
            )
        )
        == "按指标条件 abs((compress_ms - total_reclaimed_kb)) > 99999 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare(MetricCall("abs", "group.bg.high_kb"), ">=", 1)))
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert (
        _val_err(lambda: mq.filter_grid(MetricCall("sqrt", "total_reclaimed_kb")))
        == "算术节点 sqrt(total_reclaimed_kb) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(mq) == 12
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


# ---------------------------------------------------------------------------
# GY：整机联动 what-if CP 2×2 + 代价-收益报告 DI 3 行
# ---------------------------------------------------------------------------


def test_func_filter_on_global_whatif_and_report():
    """走查 GY：整机联动 CP 2×2 网格与 DI 3 行报告 —— 标量函数比较 / criteria 叠加 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) abs(lmkd_kills - lmkd_blocked_steps) >= 2 → (800, 0) |2 - 0| = 2 / (850, 0) 2 / (850, 1000) 2；(800, 1000) 为 0
    gap = res.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "lmkd_kills", "lmkd_blocked_steps")), ">=", 2
        )
    )
    assert isinstance(gap, MemcgGlobalWhatIfResult) and gap is not res
    assert _ids(gap.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert gap.axis_names == res.axis_names
    assert gap.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(gap) == [(800, 0), (850, 0), (850, 1_000)]
    assert gap.values("lmkd_kills") == [2, 1, 1]
    assert gap.values("lmkd_blocked_steps") == [0, 3, 3]

    # 2) max(lmkd_kills, lmkd_blocked_steps) <= 2 → (800, 0) / (800, 1000)（2 / 2）；min_adj 850 两点为 3
    capped = res.filter_grid(
        MetricCompare(MetricCall("max", "lmkd_kills", "lmkd_blocked_steps"), "<=", 2)
    )
    assert _ids(capped.points) == (id(pts[0]), id(pts[1]))
    assert capped.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(capped) == [(800, 0), (800, 1_000)]
    assert capped.values("lmkd_kills") == [2, 2]
    assert capped.values("lmkd_blocked_steps") == [0, 2]

    # 3) min(lmkd_blocked_steps, 2) == 2 → 后三点（blocked 2 / 3 / 3 封顶到 2；0 封顶为 0）
    floored_blocked = res.filter_grid(MetricCompare(MetricCall("min", "lmkd_blocked_steps", 2), "==", 2))
    assert _ids(floored_blocked.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert floored_blocked.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(floored_blocked) == [(800, 1_000), (850, 0), (850, 1_000)]
    assert floored_blocked.values("lmkd_blocked_steps") == [2, 3, 3]

    # 4) sqrt(lmkd_blocked_steps) >= 1.5 → (850, 0) / (850, 1000)（sqrt(3) ≈ 1.732；sqrt(2) ≈ 1.414、sqrt(0) = 0）
    rooted = res.filter_grid(MetricCompare(MetricCall("sqrt", "lmkd_blocked_steps"), ">=", 1.5))
    assert _ids(rooted.points) == (id(pts[2]), id(pts[3]))
    assert rooted.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(rooted) == [(850, 0), (850, 1_000)]
    assert rooted.values("lmkd_kills") == [1, 1]
    assert rooted.values("lmkd_blocked_steps") == [3, 3]

    # 5) all(max(lmkd_kills, lmkd_blocked_steps) <= 2, not(lmkd_blocked_steps >= 2)) → 只剩 (800, 0)
    strict = res.filter_grid(
        {
            "all": [
                MetricCompare(MetricCall("max", "lmkd_kills", "lmkd_blocked_steps"), "<=", 2),
                {"not": MetricCompare("lmkd_blocked_steps", ">=", 2)},
            ]
        }
    )
    assert _ids(strict.points) == (id(pts[0]),)
    assert strict.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0,)}
    assert _cp_params(strict) == [(800, 0)]
    assert strict.values("lmkd_kills") == [2]
    assert strict.values("lmkd_blocked_steps") == [0]

    # 6) 与 criteria 叠加：先按 min_adj=850 切片，再 abs(lmkd_kills) == 1 → 末两点
    sliced = res.filter_grid(MetricCompare(MetricCall("abs", "lmkd_kills"), "==", 1), criteria={MIN_ADJ: 850})
    assert _ids(sliced.points) == (id(pts[2]), id(pts[3]))
    assert sliced.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(sliced) == [(850, 0), (850, 1_000)]
    assert sliced.values("lmkd_kills") == [1, 1]

    # 7) 只给轴条件 + 空 where → 等价 subset
    only_criteria = res.filter_grid(None, criteria={MIN_ADJ: 850})
    assert _ids(only_criteria.points) == (id(pts[2]), id(pts[3]))
    assert only_criteria.values("lmkd_kills") == [1, 1]

    # 8) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("sqrt", "lmkd_blocked_steps"), ">", 9)))
        == "按指标条件 sqrt(lmkd_blocked_steps) > 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 9) None 派生指标 / 未知指标 / 函数节点直接当条件被拒 / 空条件
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("abs", "first_under_min_step"), ">=", 1)))
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricCall("min", "no_such_metric", 1), ">=", 0)))
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCall("clamp", "lmkd_kills", 0, 2)))
        == "算术节点 clamp(lmkd_kills, 0, 2) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    # 10) 原网格不变
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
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

    # 11) max(lmkd_kills, lmkd_blocked_steps) >= 3 → 只剩行 2（max(1, 3) = 3；行 0 / 1 为 2）
    biggest = rep.filter_grid(
        MetricCompare(MetricCall("max", "lmkd_kills", "lmkd_blocked_steps"), ">=", 3)
    )
    assert isinstance(biggest, MemcgGlobalCostBenefitReport) and biggest is not rep
    assert len(biggest) == 1
    assert _ids(biggest.rows) == (id(R[2]),)
    assert _ids(biggest.grid.points) == (id(GP[2]),)
    assert biggest.lmkd_kill_timeout_ms == (2_000,)
    assert biggest.low_kb == (500,)
    assert biggest.protect_low == (True,)
    assert [r.lmkd_kills for r in biggest.rows] == [1]
    assert [r.lmkd_blocked_steps for r in biggest.rows] == [3]

    # 12) abs(lmkd_kills - lmkd_blocked_steps) >= 2 → 行 0（|2 - 0| = 2）/ 行 2（|1 - 3| = 2）；行 1 为 0
    gap_rows = rep.filter_grid(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "lmkd_kills", "lmkd_blocked_steps")), ">=", 2
        )
    )
    assert len(gap_rows) == 2
    assert _ids(gap_rows.rows) == (id(R[0]), id(R[2]))
    assert _ids(gap_rows.grid.points) == (id(GP[0]), id(GP[2]))
    assert gap_rows.lmkd_kill_timeout_ms == (0, 2_000)
    assert gap_rows.low_kb == (500,)
    assert gap_rows.protect_low == (True,)
    assert gap_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 2_000)}
    assert [r.lmkd_kills for r in gap_rows.rows] == [2, 1]
    assert [r.lmkd_blocked_steps for r in gap_rows.rows] == [0, 3]

    # 13) round(lmkd_blocked_steps / lmkd_kills) == 1 → 只剩行 1（2/2 = 1.0；行 0 为 0.0；行 2 为 3.0）
    balanced = rep.filter_grid(
        MetricCompare(MetricCall("round", MetricBinary("/", "lmkd_blocked_steps", "lmkd_kills")), "==", 1)
    )
    assert len(balanced) == 1
    assert _ids(balanced.rows) == (id(R[1]),)
    assert _ids(balanced.grid.points) == (id(GP[1]),)
    assert balanced.lmkd_kill_timeout_ms == (1_000,)
    assert [r.lmkd_blocked_steps for r in balanced.rows] == [2]
    assert [r.lmkd_kills for r in balanced.rows] == [2]

    # 14) min(lmkd_blocked_steps, 2) == 0 → 只剩行 0（0 封顶为 0；2 封顶 2；3 封顶 2）
    zero_blocked = rep.filter_grid(MetricCompare(MetricCall("min", "lmkd_blocked_steps", 2), "==", 0))
    assert len(zero_blocked) == 1
    assert _ids(zero_blocked.rows) == (id(R[0]),)
    assert zero_blocked.lmkd_kill_timeout_ms == (0,)
    assert [r.lmkd_kills for r in zero_blocked.rows] == [2]

    # 15) 链式：子报告（行 0 / 2）上 max(lmkd_blocked_steps, lmkd_kills) > 2 → 只剩行 2
    chained = gap_rows.filter_grid(
        MetricCompare(MetricCall("max", "lmkd_blocked_steps", "lmkd_kills"), ">", 2)
    )
    assert chained is not gap_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert chained.grid.values("lmkd_blocked_steps") == [3]

    # 16) 空结果文案（原报告 3 行 / 子报告 1 行）
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricCall("sqrt", "lmkd_blocked_steps"), ">=", 2)))
        == "按指标条件 sqrt(lmkd_blocked_steps) >= 2 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare(MetricCall("abs", "lmkd_kills"), ">", 9)))
        == "按指标条件 abs(lmkd_kills) > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 17) 报错：未知指标 / 不在行摘要的 first_under_min_step / 函数节点直接当条件被拒 / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricCall("abs", "bogus"), ">=", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricCall("abs", "first_under_min_step"), ">=", 1)))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCall("abs", "lmkd_kills")))
        == "算术节点 abs(lmkd_kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 18) 原报告不变
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
