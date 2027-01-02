"""按轴分组聚合节点 MetricGroupAggregate(name, axis, metric) 与分组加权聚合节点 MetricGroupWeighted(name, axis, metric, weight)（7.56；knowledge/04 第 4.41 节）。

7.55 报告 §6 遗留第 1 条后半挂着「聚合仍缺按轴分组聚合（avg_by(group.bg.high_kb, kills) / wavg_by(...)）」。7.56 补上：
新常量 `FILTER_GROUP_AGG_FUNCS = ("min_by", "max_by", "sum_by", "avg_by", "count_by", "median_by", "p90_by", "std_by",
"p50_by", "p95_by", "std_s_by")` 与 `FILTER_GROUP_WEIGHTED_FUNCS = ("wsum_by", "wavg_by")`，两个 frozen 节点：

- `MetricGroupAggregate(name, axis, metric)`：语义 = 候选点集里与当前点 `axis` 取值相同的一组点上，用同名基础聚合（`*_by`
  去掉 `_by`）求一个组值；`MetricGroupWeighted(name, axis, metric, weight)`：同组点上求 `wsum` / `wavg`；
- 分组轴取值默认 `point_axis(point, axis)`（读 `point.params[axis]`），可经 `axis_getter(point, axis)` 覆盖；报告类的
  `filter_grid` 把 `(行, 点)` 对传给 `filter_by_metrics`，以 `axis_getter=lambda pair, axis: point_axis(pair[1], axis)` 复用；
- 构造校验顺序 —— `MetricGroupAggregate`：函数名 → 轴名 → 指标输入（`_check_aggregate_input`）→ `count_by` 只收指标名；
  `MetricGroupWeighted`：函数名 → 轴名 → 指标输入 → 权重算术操作数（`_check_arith_operand`）→ 权重拒嵌套聚合；
- 求值 `_group_aggregate_value` / `_group_weighted_value`：按 `axis_getter` 分区（键按组首次出现顺序），每组用与
  `MetricAggregate` / `MetricWeighted` 同一归约口径（共用 `_reduce_aggregate` / `_weighted_point_value`）求组值，返回
  `{组值: float}` 表；`compute_aggregates` 返回 `节点 → float`（前三类）或 `节点 → {轴取值: float}`（两类分组节点）；
  `_arith_value` 逐点经 `axis_getter(point, 轴名)` 取所在组组值；`_eval_node` / `_compare_matches` / `_call_value` 透传
  `axis_getter`；空候选点集上分组节点表为 `{}`、`filter_by_metrics` 返回 `()`（不报错）；
- 描述 `_describe_arith` 写 `名(轴, 输入描述)` / `名(轴, 取值描述, 权重描述)`；`_normalize_filter` 拒直接当条件
  （`聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- `_contains_aggregate` / `_check_aggregate_input` / `_check_arith_operand` / `_collect_arith_aggregates` /
  `_collect_aggregates` / `_arith_value` / `_describe_arith` / `_normalize_filter` 认两类分组节点；六个结果类模块同样导出
  两类节点，三个报告类另导出 `point_axis` 并在 `filter_grid` 里传 `axis_getter`。

走查 IE ~ II：
- IE 纯层：六模块同导出 / 三报告类导出 `point_axis`、两常量、构造 / 字段 / `==` / `hash` / `repr` / 去重、校验顺序与
  全部报错文案、描述、`normalize_filter` / `check_filter_expr` 拒直接当条件、合成 6 点表 11 个 `*_by` 两组轴取值、
  5 个 `wsum_by` / `wavg_by`、调用计数、报错点表（空组 / 空数值集 / `std_s_by` 单数值 / 表达式 / 7.47 文案 / 负权重 /
  权重和为 0 / 不可哈希 / 无 params / 未知轴）、`_arith_value` 上下文报错 / 外来点、空点集、纯层过滤；
- IF 走查 D 2×2 `lmkd_whatif`：`kills >= avg_by(SOME, kills)` → P0 / P2 / P3，`sum_by(THRASH, backpressure_steps)`
  逐点全 2.0，`count_by(SOME, first_kill_step) == 1` → P0 / P1，`wavg_by(SOME, reclaimed_file_kb, kills + 1)` 全 4 点，
  `wsum_by(SOME, reclaimed_file_kb, kills + 1) == 1 800` → P0 / P1，`wavg_by(THRASH, reclaimed_file_kb, backpressure_steps)`
  全 4 点 800，`avg_by(SOME, first_kill_step)` 报 6.0 组空数值集，空结果、未知轴、未知指标、`[]`、原网格不变；
- IG 走查 O / P `memcg_whatif`：O `free_kb >= avg_by(BG_HIGH, free_kb)` → O0 / O1 / O3 / O5、`free_kb > avg_by(ZRAM, free_kb)`
  → O2 ~ O5、`wavg_by(BG_HIGH, group.bg.swapped_kb, throttled + 1)` = `{0: 0.0, 1 000: 300.0, 1 600: 150.0}`、
  `wsum_by(…) == 1 800` → O2 / O3、`max_by` / `min_by` / `avg_by` / `sum_by` 组值、空结果、未知指标、原网格不变；
  P `avg_by(APP_MAX, free_kb)` = `{0: 3 312.5, 1 300: 3 462.5, 1 600: 3 312.5}` → P1 / P3 / P5、
  `sum_by(APP_MAX, oom_kills_total) >= 1` 与 `count_by(APP_MAX, first_oom_kill_step) == 2` → P2 / P3、
  `wavg_by(CR, free_kb, oom_kills_total)` = `{2.0: 3 450.0, 4.0: 3 475.0}` → P2 / P3、空组报错、原网格不变；
- IH 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB `peak_some >= avg_by(SOME, peak_some)`
  → 行 1 / 3、`peak_some >= max_by(SWAP_COST_CB, peak_some)` → 行 2 / 3、`sum_by(SOME, backpressure_steps) == 4` → 行 0 / 1、
  `wsum_by(SOME, peak_some, compress_ms) == 294` → 行 0 / 1、`std_by` = 1.5 与 `std_s_by` = sqrt(4.5) 全 4 行、
  `count_by(SOME, peak_some) == 2` 全 4 行、未知指标 / 非数值 / 未知轴 / 负权重 / 权重和为 0 / 空结果 / 原报告不变；Q
  `avg_by(BG_HIGH, total_reclaimed_kb)` = `{0: 0.0, 1 000: 650.0, 1 600: 500.0}` → 行 6 / 7 / 10 / 11、
  `total_reclaimed_kb >= avg_by(ZRAM, total_reclaimed_kb)` → 行 4 ~ 11、`compress_ms > avg_by(ZRAM, compress_ms)` → 行 7 / 11、
  `sum_by(ZRAM, total_reclaimed_kb) == 3 800` 与 `wsum_by(ZRAM, total_reclaimed_kb, compress_ms) == 7 350` → 行 2 / 3 / 6 / 7 / 10 / 11、
  `wavg_by(ZRAM, …)` 报权重和为 0、`wavg_by(BG_HIGH, total_reclaimed_kb, compress_ms + 1)` 组值、`count_by == 4` 全 12 行、
  未知指标 / 空结果 / 原报告不变；
- II 整机联动两层：CP 2×2 `lmkd_blocked_steps >= avg_by(MIN_ADJ, lmkd_blocked_steps)` → 点 1 ~ 3、
  `lmkd_blocked_steps >= avg_by(TIMEOUT, lmkd_blocked_steps)` → 点 2 / 3、`sum_by(MIN_ADJ, lmkd_kills) == 4` →
  点 0 / 1、`count_by(MIN_ADJ, first_under_min_step) == 1` → 点 0 / 1、`wsum_by(MIN_ADJ, lmkd_blocked_steps, lmkd_kills) == 6`
  → 点 2 / 3、`lmkd_blocked_steps <= min_by(TIMEOUT, lmkd_blocked_steps)` → 点 0 / 1、`criteria={TIMEOUT: 1000}` 子集重算
  → 仅点 3、`all` / `not`、空结果、未知指标 / 未知轴、`[]`、原网格不变；DI 3 行报告
  `lmkd_blocked_steps >= avg_by(LOW, lmkd_blocked_steps)` → 行 1 / 2、`wavg_by(PROTECT, …)` → 行 1 / 2、链式 2 行子报告
  `lmkd_kills >= avg_by(LOW, lmkd_kills)` → 仅行 1、单行子报告仍留行 1、`avg_by(TIMEOUT, …) == 2.0256` → 仅行 1、
  `sum_by(LOW, lmkd_kills) == 5` → 全 3 行、链式 / 原报告空结果、未知指标、`[]`、原报告不变。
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
    FILTER_GROUP_AGG_FUNCS,
    FILTER_GROUP_WEIGHTED_FUNCS,
    FILTER_GRID_NO_CONDITIONS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricGroupAggregate,
    MetricGroupWeighted,
    MetricNeg,
    MetricNot,
    MetricQuantile,
    _arith_value,
    _describe_arith,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    normalize_filter,
    point_axis,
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

GROUP_AGG_OPTIONS = (
    "'min_by', 'max_by', 'sum_by', 'avg_by', 'count_by', 'median_by', "
    "'p90_by', 'std_by', 'p50_by', 'p95_by', 'std_s_by'"
)
GROUP_WEIGHTED_OPTIONS = "'wsum_by', 'wavg_by'"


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


def _close(a, b, tol=1e-12) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_weighted_agg 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_weighted_agg 同口径） ----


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


def _di_report():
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
# 合成点表
# ---------------------------------------------------------------------------


def _gba(name, axis, metric):
    return MetricGroupAggregate(name, axis, metric)


def _gbw(name, axis, metric, weight):
    return MetricGroupWeighted(name, axis, metric, weight)


def _group_points():
    """7.56 合成 6 点表（组 `g`：X = a / b / e，Y = c / d / f；组 `h`：1 = a / c / e / f，2 = b / d）。

    列：kills / reclaimed / steps / free = a [5, 3, 2, 10]、b [8, 4, 5, 3]、c [9, 3, 2, 5]、d [4, 0, 4, 8]、
    e [7, 2, 1, 6]、f [2, 5, 3, 9]。
    """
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
    """7.56 报错点表：`ok*` 在 A 组、`nil*` 在 B 组（kills 全 None）、`one*` 在 C 组（只有 one1 有 kills）。"""
    rows = [
        ("ok1", "A", {"kills": 2, "nil": None, "flag": True, "text": "x", "nan": float("nan"), "zero": 0}),
        ("ok2", "A", {"kills": 4, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil1", "B", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("nil2", "B", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one1", "C", {"kills": 7, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
        ("one2", "C", {"kills": None, "nil": None, "flag": False, "text": "y", "nan": 1.0, "zero": 0}),
    ]
    return [
        SimpleNamespace(name=n, params={"g": g}, summary=s) for n, g, s in rows
    ]


def _synth_getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _group_val(node, points, **kwargs):
    """在 points 上求单个分组节点的组值表（经 compute_aggregates）。"""
    got = compute_aggregates(
        MetricCompare(node, ">=", 0),
        points,
        metric_getter=kwargs.pop("metric_getter", _synth_getter),
        **kwargs,
    )
    assert list(got) == [node]
    return got[node]


# ---------------------------------------------------------------------------
# 7.56：按轴分组聚合节点 MetricGroupAggregate / MetricGroupWeighted
# ---------------------------------------------------------------------------


def test_group_agg_pure_layer():
    """走查 IE：两类分组节点纯层 —— 导出 / 构造 / 校验 / 描述 / 求值 / 调用计数 / 报错 / 上下文 / 纯层过滤。"""
    # 1) 六个结果类模块与 memcg_global_filter 导出同一节点类；三个报告类另导出 point_axis；两常量
    assert mgf.FILTER_GROUP_AGG_FUNCS == (
        "min_by", "max_by", "sum_by", "avg_by", "count_by", "median_by",
        "p90_by", "std_by", "p50_by", "p95_by", "std_s_by",
    )
    assert mgf.FILTER_GROUP_WEIGHTED_FUNCS == ("wsum_by", "wavg_by")
    assert FILTER_GROUP_AGG_FUNCS == mgf.FILTER_GROUP_AGG_FUNCS
    assert FILTER_GROUP_WEIGHTED_FUNCS == mgf.FILTER_GROUP_WEIGHTED_FUNCS
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricGroupAggregate is MetricGroupAggregate
        assert mod.MetricGroupAggregate is mgf.MetricGroupAggregate
        assert mod.MetricGroupWeighted is MetricGroupWeighted
        assert mod.MetricGroupWeighted is mgf.MetricGroupWeighted
    for mod in (cost_benefit_mod, memcg_cost_benefit_mod, memcg_global_cost_benefit_mod):
        assert mod.point_axis is point_axis

    # 2) 构造 / 字段 / == / hash / repr / 去重 / 可放表达式
    G = _gba("avg_by", "g", "kills")
    assert G.name == "avg_by" and G.axis == "g" and G.metric == "kills"
    assert G == _gba("avg_by", "g", "kills")
    assert G != _gba("sum_by", "g", "kills")
    assert G != _gba("avg_by", "h", "kills")
    assert hash(G) == hash(_gba("avg_by", "g", "kills"))
    assert repr(G) == "MetricGroupAggregate(name='avg_by', axis='g', metric='kills')"
    assert len({G, _gba("avg_by", "g", "kills"), _gba("sum_by", "g", "kills")}) == 2
    W = _gbw("wavg_by", "g", "kills", "steps")
    assert W.name == "wavg_by" and W.axis == "g" and W.metric == "kills" and W.weight == "steps"
    assert W == _gbw("wavg_by", "g", "kills", "steps")
    assert W != _gbw("wsum_by", "g", "kills", "steps")
    assert W != _gbw("wavg_by", "h", "kills", "steps")
    assert hash(W) == hash(_gbw("wavg_by", "g", "kills", "steps"))
    assert repr(W) == "MetricGroupWeighted(name='wavg_by', axis='g', metric='kills', weight='steps')"
    F = MetricBinary("-", "kills", "reclaimed")
    assert _gba("avg_by", "g", F).metric == F
    assert _gba("avg_by", "g", MetricNeg("kills")).metric == MetricNeg("kills")
    assert _gbw("wavg_by", "g", "kills", MetricCall("abs", "steps")).weight == MetricCall("abs", "steps")
    assert _gbw("wavg_by", "g", "kills", 2).weight == 2

    # 3) 未知函数名（含非 str / 大小写敏感）；函数名先于轴名先于 metric 先于 weight
    for bad_name, shown in (("avg", "'avg'"), (None, "None"), ("AVG_BY", "'AVG_BY'"), (5, "5")):
        assert (
            _val_err(lambda n=bad_name: _gba(n, "g", "kills"))
            == f"未知分组聚合函数 {shown}（可选: {GROUP_AGG_OPTIONS}）"
        )
    for bad_name, shown in (("wavg", "'wavg'"), (None, "None"), ("WAVG_BY", "'WAVG_BY'"), (5, "5")):
        assert (
            _val_err(lambda n=bad_name: _gbw(n, "g", "kills", "steps"))
            == f"未知分组加权聚合函数 {shown}（可选: {GROUP_WEIGHTED_OPTIONS}）"
        )
    assert (
        _val_err(lambda: _gba("bogus", "", None))
        == f"未知分组聚合函数 'bogus'（可选: {GROUP_AGG_OPTIONS}）"
    )
    assert (
        _val_err(lambda: _gbw("bogus", "", None, None))
        == f"未知分组加权聚合函数 'bogus'（可选: {GROUP_WEIGHTED_OPTIONS}）"
    )
    for bad_axis, shown in (("", "''"), (None, "None"), (5, "5"), (["g"], "['g']")):
        assert (
            _val_err(lambda a=bad_axis: _gba("avg_by", a, "kills"))
            == f"分组轴名必须是非空字符串，得到 {shown}"
        )
        assert (
            _val_err(lambda a=bad_axis: _gbw("wavg_by", a, "kills", "steps"))
            == f"分组轴名必须是非空字符串，得到 {shown}"
        )
    assert (
        _val_err(lambda: _gba("avg_by", "", None))
        == "分组轴名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "", None, None))
        == "分组轴名必须是非空字符串，得到 ''"
    )

    # 4) metric 沿用 7.54 聚合输入口径；count_by 只收指标名（在输入校验之后）
    for bad in ("", None, 5, True, 1.5, ["kills"]):
        assert (
            _val_err(lambda b=bad: _gba("avg_by", "g", b))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
        assert (
            _val_err(lambda b=bad: _gbw("wavg_by", "g", b, "steps"))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
    assert (
        _val_err(lambda: _gba("avg_by", "g", MetricAggregate("avg", "kills")))
        == "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert (
        _val_err(lambda: _gba("avg_by", "g", _gbw("wsum_by", "g", "kills", "steps")))
        == "聚合函数的输入不能再嵌套聚合函数，得到 wsum_by(g, kills, steps)"
    )
    assert (
        _val_err(lambda: _gba("avg_by", "g", MetricCall("abs", MetricQuantile("kills", 50))))
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(quantile(kills, 50))"
    )
    assert (
        _val_err(lambda: _gba("avg_by", "g", MetricBinary("-", "kills", _gba("sum_by", "g", "kills"))))
        == "聚合函数的输入不能再嵌套聚合函数，得到 (kills - sum_by(g, kills))"
    )
    assert (
        _val_err(lambda: _gba("count_by", "g", MetricBinary("+", "kills", 1)))
        == "分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 (kills + 1)"
    )
    assert (
        _val_err(lambda: _gba("count_by", "g", MetricCall("abs", "kills")))
        == "分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 abs(kills)"
    )
    assert (
        _val_err(lambda: _gba("count_by", "g", _gba("sum_by", "g", "kills")))
        == "聚合函数的输入不能再嵌套聚合函数，得到 sum_by(g, kills)"
    )
    assert _gba("count_by", "g", "kills").metric == "kills"
    assert _gba("avg_by", "g", F).metric == F

    # 5) weight 先走 _check_arith_operand（旧文案逐字不变），再拒递归含聚合
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", None))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", ["steps"]))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 ['steps']"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", ""))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", True))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", float("nan")))
        == "算术表达式操作数必须是有限数值，得到 nan"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", float("inf")))
        == "算术表达式操作数必须是有限数值，得到 inf"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", MetricAggregate("sum", "steps")))
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 sum(steps)"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", MetricNeg(MetricQuantile("steps", 50))))
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 -quantile(steps, 50)"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", _gbw("wsum_by", "g", "kills", "steps")))
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 wsum_by(g, kills, steps)"
    )
    assert (
        _val_err(
            lambda: _gbw(
                "wavg_by", "g", "kills", MetricCall("abs", MetricBinary("+", "steps", MetricAggregate("sum", "kills")))
            )
        )
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 abs((steps + sum(kills)))"
    )
    assert (
        _val_err(lambda: _gbw("wavg_by", "g", "kills", _gba("avg_by", "h", "steps")))
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 avg_by(h, steps)"
    )

    # 6) 反向：聚合输入里含分组节点同样被拒；可作算术操作数；不能直接当条件
    assert (
        _val_err(lambda: MetricAggregate("avg", G))
        == "聚合函数的输入不能再嵌套聚合函数，得到 avg_by(g, kills)"
    )
    assert (
        _val_err(lambda: MetricQuantile(W, 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 wavg_by(g, kills, steps)"
    )
    assert (
        _val_err(lambda: MetricAggregate("avg", MetricCall("abs", G)))
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(avg_by(g, kills))"
    )
    assert MetricBinary("+", G, 1).left == G
    assert MetricCall("round", G).args == (G,)
    assert MetricCompare(W, ">=", 0).left == W
    assert MetricNeg(W).operand == W
    assert (
        _val_err(lambda: normalize_filter(G))
        == "聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: check_filter_expr(G))
        == "聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(W))
        == "聚合节点 wavg_by(g, kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter({"all": [W]}))
        == "聚合节点 wavg_by(g, kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(G)))
        == "算术节点 -avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 7) 描述：名(轴, 输入描述) / 名(轴, 取值描述, 权重描述)
    assert _describe_arith(G) == "avg_by(g, kills)"
    assert _describe_arith(_gba("sum_by", "group.bg.high_kb", F)) == "sum_by(group.bg.high_kb, (kills - reclaimed))"
    assert (
        _describe_arith(
            _gba("avg_by", "g", MetricCall("abs", MetricBinary("+", "kills", 1)))
        )
        == "avg_by(g, abs((kills + 1)))"
    )
    assert _describe_arith(W) == "wavg_by(g, kills, steps)"
    assert (
        _describe_arith(_gbw("wsum_by", "g", F, MetricBinary("*", "steps", 2)))
        == "wsum_by(g, (kills - reclaimed), (steps * 2))"
    )
    assert _describe_arith(_gbw("wavg_by", "g", "kills", 2)) == "wavg_by(g, kills, 2)"
    assert describe_filter(MetricCompare("kills", ">=", G)) == "kills >= avg_by(g, kills)"
    assert (
        describe_filter(MetricCompare(MetricBinary("+", W, 1), ">=", 0))
        == "(wavg_by(g, kills, steps) + 1) >= 0"
    )
    assert (
        describe_filter(MetricAll((MetricCompare(G, ">=", 0), MetricCompare("kills", ">", 1))))
        == "avg_by(g, kills) >= 0 且 kills > 1"
    )
    assert (
        describe_filter(MetricNot(MetricCompare("reclaimed", ">=", _gbw("wavg_by", "h", "reclaimed", "free"))))
        == "非(reclaimed >= wavg_by(h, reclaimed, free))"
    )

    # 8) 合成 6 点表：组 g（X = a / b / e，Y = c / d / f）与组 h（1 = a / c / e / f，2 = b / d）
    pts = _group_points()
    assert [p.summary["kills"] for p in pts] == [5, 8, 9, 4, 7, 2]
    # g = X：kills [5, 8, 7]
    gx = _group_val(_gba("min_by", "g", "kills"), pts)
    assert list(gx) == ["X", "Y"]
    assert gx["X"] == 5.0 and gx["Y"] == 2.0
    gmax = _group_val(_gba("max_by", "g", "kills"), pts)
    assert gmax == {"X": 8.0, "Y": 9.0}
    gsum = _group_val(_gba("sum_by", "g", "kills"), pts)
    assert gsum == {"X": 20.0, "Y": 15.0}
    gavg = _group_val(_gba("avg_by", "g", "kills"), pts)
    assert list(gavg) == ["X", "Y"]
    assert _close(gavg["X"], 20 / 3) and gavg["Y"] == 5.0
    gcount = _group_val(_gba("count_by", "g", "kills"), pts)
    assert gcount == {"X": 3.0, "Y": 3.0}
    gmed = _group_val(_gba("median_by", "g", "kills"), pts)
    assert gmed == {"X": 7.0, "Y": 4.0}
    gp90 = _group_val(_gba("p90_by", "g", "kills"), pts)
    assert gp90 == {"X": 8.0, "Y": 9.0}
    gp50 = _group_val(_gba("p50_by", "g", "kills"), pts)
    assert gp50 == {"X": 7.0, "Y": 4.0}
    gp95 = _group_val(_gba("p95_by", "g", "kills"), pts)
    assert gp95 == {"X": 8.0, "Y": 9.0}
    gstd = _group_val(_gba("std_by", "g", "kills"), pts)
    assert _close(gstd["X"], math.sqrt(14 / 9)) and _close(gstd["Y"], math.sqrt(26 / 3))
    gstds = _group_val(_gba("std_s_by", "g", "kills"), pts)
    assert _close(gstds["X"], math.sqrt(7 / 3)) and _close(gstds["Y"], math.sqrt(13.0))
    # h = 1：kills [5, 9, 7, 2]；h = 2：kills [8, 4]
    havg = _group_val(_gba("avg_by", "h", "kills"), pts)
    assert list(havg) == [1, 2]
    assert havg[1] == 5.75 and havg[2] == 6.0
    assert _group_val(_gba("sum_by", "h", "kills"), pts) == {1: 23.0, 2: 12.0}
    assert _group_val(_gba("min_by", "h", "kills"), pts) == {1: 2.0, 2: 4.0}
    assert _group_val(_gba("max_by", "h", "kills"), pts) == {1: 9.0, 2: 8.0}
    assert _group_val(_gba("count_by", "h", "kills"), pts) == {1: 4.0, 2: 2.0}
    assert _group_val(_gba("median_by", "h", "kills"), pts) == {1: 6.0, 2: 6.0}
    assert _group_val(_gba("p50_by", "h", "kills"), pts) == {1: 5.0, 2: 4.0}
    assert _group_val(_gba("p90_by", "h", "kills"), pts) == {1: 9.0, 2: 8.0}
    assert _group_val(_gba("p95_by", "h", "kills"), pts) == {1: 9.0, 2: 8.0}
    hstd = _group_val(_gba("std_by", "h", "kills"), pts)
    assert _close(hstd[1], math.sqrt(6.6875)) and _close(hstd[2], 2.0)
    hstds = _group_val(_gba("std_s_by", "h", "kills"), pts)
    assert _close(hstds[1], math.sqrt(26.75 / 3)) and _close(hstds[2], math.sqrt(8.0))
    # 加权：wavg_by(g, kills, steps) / wsum_by(g, kills, steps) / wavg_by(g, reclaimed, free) 等
    w1 = _group_val(_gbw("wavg_by", "g", "kills", "steps"), pts)
    assert list(w1) == ["X", "Y"]
    assert _close(w1["X"], 57 / 8) and _close(w1["Y"], 40 / 9)
    assert _group_val(_gbw("wsum_by", "g", "kills", "steps"), pts) == {"X": 57.0, "Y": 40.0}
    w2 = _group_val(_gbw("wavg_by", "g", "reclaimed", "free"), pts)
    assert _close(w2["X"], 54 / 19) and _close(w2["Y"], 30 / 11)
    assert _group_val(_gbw("wsum_by", "g", "reclaimed", "free"), pts) == {"X": 54.0, "Y": 60.0}
    w3 = _group_val(_gbw("wavg_by", "h", F, "steps"), pts)
    assert w3 == {1: 1.5, 2: 4.0}
    # wavg_by(g, kills, 1) == avg_by(g, kills)；wsum_by(g, kills, 2) = 2 × sum
    w4 = _group_val(_gbw("wavg_by", "g", "kills", 1), pts)
    assert _close(w4["X"], gavg["X"]) and _close(w4["Y"], gavg["Y"])
    assert _group_val(_gbw("wsum_by", "g", "kills", 2), pts) == {"X": 40.0, "Y": 30.0}
    # 自定义 axis_getter：按 steps 取值分组（a / c 步数 2、b 5、d 4、e 1、f 3）
    custom = _group_val(
        _gba("avg_by", "steps", "kills"), pts, axis_getter=lambda p, axis: p.summary[axis]
    )
    assert list(custom) == [2, 5, 4, 1, 3]
    assert custom[2] == 7.0 and custom[5] == 8.0 and custom[4] == 4.0 and custom[1] == 7.0 and custom[3] == 2.0

    # 9) 调用计数：单分组节点 metric 6 次（组序 a / b / e / c / d / f）、axis 6 次（原始顺序）
    metric_calls = []
    axis_calls = []

    def mg(point, metric):
        metric_calls.append(point.name)
        return point.summary[metric]

    def ag(point, axis):
        axis_calls.append(point.name)
        return point.params[axis]

    calls_m = metric_calls
    calls_a = axis_calls
    got = compute_aggregates(
        MetricCompare(_gba("avg_by", "g", "kills"), ">=", 0),
        pts,
        metric_getter=mg,
        axis_getter=ag,
    )
    assert list(got) == [_gba("avg_by", "g", "kills")]
    assert calls_m == ["a", "b", "e", "c", "d", "f"]
    assert calls_a == ["a", "b", "c", "d", "e", "f"]
    # 两个分组节点：G 6 + W 6 × 2 = 18 次取值，axis 12 次
    calls_m.clear()
    calls_a.clear()
    G2 = _gba("avg_by", "g", "kills")
    W2 = _gbw("wavg_by", "g", "kills", "steps")
    got2 = compute_aggregates(
        MetricAll((MetricCompare(G2, ">=", 0), MetricCompare(W2, ">=", 0), MetricCompare(G2, "<", 100))),
        pts,
        metric_getter=mg,
        axis_getter=ag,
    )
    assert list(got2) == [G2, W2]
    assert len(calls_m) == 18
    assert len(calls_a) == 12
    # 非聚合操作数 + 分组节点：axis 仍只 6 次、metric 仍只 6 次
    calls_m.clear()
    calls_a.clear()
    compute_aggregates(MetricCompare("kills", ">=", G2), pts, metric_getter=mg, axis_getter=ag)
    assert len(calls_m) == 6
    assert len(calls_a) == 6
    # 表达式输入：kills - reclaimed 每点 2 次取值（12 次）
    calls_m.clear()
    calls_a.clear()
    compute_aggregates(MetricCompare(F, ">=", _gba("avg_by", "g", F)), pts, metric_getter=mg, axis_getter=ag)
    assert len(calls_m) == 12
    assert len(calls_a) == 6
    # 无聚合节点：不遍历 points，两个 getter 都不调用
    calls_m.clear()
    calls_a.clear()
    assert compute_aggregates(MetricCompare("kills", ">", 1), pts, metric_getter=mg, axis_getter=ag) == {}
    assert calls_m == [] and calls_a == []
    # filter_by_metrics 里无聚合表达式同样不调用 axis_getter
    calls_m.clear()
    calls_a.clear()
    assert _names(
        filter_by_metrics(pts, MetricCompare("kills", ">", 6), metric_getter=mg, axis_getter=ag)
    ) == ["b", "c", "e"]
    assert calls_a == []

    # 10) 报错点表（A：ok1 / ok2；B：nil1 / nil2 kills 全 None；C：one1 / one2 只有 one1 有 kills）
    edge = _group_edge_points()
    assert _group_val(_gba("count_by", "g", "kills"), edge) == {"A": 2.0, "B": 0.0, "C": 1.0}
    for name in ("avg_by", "sum_by"):
        assert (
            _val_err(lambda n=name: _group_val(_gba(n, "g", "kills"), edge))
            == f"分组聚合 {name!r} 的指标 'kills' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）"
        )
    assert (
        _val_err(lambda: _group_val(_gba("avg_by", "g", "nil"), edge))
        == "分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: _group_val(_gbw("wavg_by", "g", "kills", "kills"), edge))
        == "分组聚合 'wavg_by' 的指标 'kills' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）"
    )
    assert _group_val(_gbw("wavg_by", "g", "kills", "kills"), edge[:2]) == {"A": 10 / 3}
    assert (
        _val_err(lambda: _group_val(_gbw("wavg_by", "g", "nil", "kills"), edge))
        == "分组聚合 'wavg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: _group_val(_gba("std_s_by", "g", "kills"), [edge[0], edge[1], edge[4], edge[5]]))
        == "分组聚合 'std_s_by' 的指标 'kills' 在轴 'g' = 'C' 这一组里只有 1 个数值，"
        "样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    assert (
        _val_err(lambda: _group_val(_gba("std_s_by", "g", MetricBinary("-", "kills", "zero")), [edge[0], edge[4]]))
        == "分组聚合 'std_s_by' 的表达式 (kills - zero) 在轴 'g' = 'A' 这一组里只有 1 个数值，"
        "样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    assert _group_val(_gba("std_s_by", "g", "kills"), edge[:2]) == {"A": math.sqrt(2.0)}
    for metric_name, msg in (
        ("flag", "指标 'flag' 的取值 True 是 bool，不能用算术表达式"),
        ("text", "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"),
        ("nan", "指标 'nan' 在该点为 NaN，不能用于算术表达式"),
    ):
        assert _val_err(lambda m=metric_name: _group_val(_gba("avg_by", "g", m), edge)) == msg
    for weight_name, msg in (
        ("flag", "指标 'flag' 的取值 True 是 bool，不能用算术表达式"),
        ("text", "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"),
        ("nan", "指标 'nan' 在该点为 NaN，不能用于算术表达式"),
        ("nil", "指标 'nil' 在该点为 None，不能用于算术表达式"),
    ):
        assert (
            _val_err(lambda w=weight_name: _group_val(_gbw("wavg_by", "g", "kills", w), edge))
            == msg
        )
    assert (
        _val_err(lambda: _group_val(_gbw("wavg_by", "g", "kills", -1), edge[:2]))
        == "分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0"
    )
    assert (
        _val_err(lambda: _group_val(_gbw("wsum_by", "g", "kills", -1), edge[:2]))
        == "分组加权聚合 'wsum_by' 的权重不能为负，得到 -1.0"
    )
    assert (
        _val_err(lambda: _group_val(_gbw("wavg_by", "g", "kills", "zero"), edge[:2]))
        == "分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均"
    )
    assert _group_val(_gbw("wsum_by", "g", "kills", "zero"), edge[:2]) == {"A": 0.0}
    assert _group_val(_gbw("wsum_by", "g", "zero", "zero"), [edge[0], edge[2], edge[4]]) == {
        "A": 0.0,
        "B": 0.0,
        "C": 0.0,
    }
    # 表达式取值遇 None 报错（不跳过）
    assert (
        _val_err(lambda: _group_val(_gba("avg_by", "g", MetricBinary("+", "kills", 1)), edge))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )

    # 11) 轴 / 点形态异常、空点集
    assert point_axis(pts[0], "g") == "X" and point_axis(pts[0], "h") == 1
    assert (
        _val_err(lambda: _group_val(_gba("avg_by", "nope", "kills"), pts))
        == "未知分组轴 'nope'（该点有轴: 'n', 'g', 'h'）"
    )
    bare = SimpleNamespace(name="q", summary={"kills": 1})
    assert (
        _val_err(lambda: _group_val(_gba("avg_by", "g", "kills"), [bare]))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )
    unhashable = SimpleNamespace(name="u", params={"g": ["x"]}, summary={"kills": 1})
    assert (
        _val_err(lambda: _group_val(_gba("avg_by", "g", "kills"), [unhashable]))
        == "分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组"
    )
    G_avg = _gba("avg_by", "g", "kills")
    W_avg = _gbw("wavg_by", "g", "kills", "steps")
    assert compute_aggregates(MetricCompare(G_avg, ">=", 0), [], metric_getter=_synth_getter) == {G_avg: {}}
    assert compute_aggregates(MetricCompare(W_avg, ">=", 0), [], metric_getter=_synth_getter) == {W_avg: {}}
    assert filter_by_metrics([], MetricCompare(G_avg, ">=", 0), metric_getter=_synth_getter) == ()
    assert filter_by_metrics([], MetricCompare(W_avg, ">=", 0), metric_getter=_synth_getter) == ()

    # 12) _arith_value 分组上下文报错 / 外来点
    table = compute_aggregates(MetricCompare(G_avg, ">=", 0), pts, metric_getter=_synth_getter)[G_avg]
    assert (
        _val_err(lambda: _arith_value(G_avg, pts[0], _synth_getter))
        == "分组聚合 avg_by(g, kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert (
        _val_err(lambda: _arith_value(G_avg, pts[0], _synth_getter, {G_avg: table}))
        == "分组聚合 avg_by(g, kills) 需要在带分组轴的上下文里求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert (
        _val_err(lambda: _arith_value(W_avg, pts[0], _synth_getter))
        == "分组聚合 wavg_by(g, kills, steps) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert _close(
        _arith_value(G_avg, pts[0], _synth_getter, {G_avg: table}, lambda p, a: p.params[a]),
        20 / 3,
    )
    foreign = SimpleNamespace(name="z", params={"g": "Z", "h": 1}, summary={"kills": 1})
    assert (
        _val_err(
            lambda: _arith_value(G_avg, foreign, _synth_getter, {G_avg: table}, lambda p, a: p.params[a])
        )
        == "分组聚合 avg_by(g, kills) 的轴 'g' 取值 'Z' 不在候选点集里"
    )

    # 13) 纯层过滤
    def keep(expr, **kw):
        return _names(filter_by_metrics(pts, expr, metric_getter=kw.pop("metric_getter", _synth_getter), **kw))

    assert keep(MetricCompare("kills", ">", _gba("avg_by", "g", "kills"))) == ["b", "c", "e"]
    assert keep(MetricCompare("kills", "<=", _gba("avg_by", "h", "kills"))) == ["a", "d", "f"]
    assert keep(MetricCompare("kills", ">=", _gbw("wavg_by", "g", "kills", "steps"))) == ["b", "c"]
    assert keep(MetricCompare("reclaimed", ">=", _gbw("wavg_by", "h", "reclaimed", "free"))) == ["b", "f"]
    assert keep(MetricCompare(_gba("sum_by", "g", "kills"), ">=", 18)) == ["a", "b", "e"]
    assert keep(MetricCompare(_gba("sum_by", "g", "kills"), "==", 20)) == ["a", "b", "e"]
    assert keep(MetricCompare(_gba("count_by", "g", "reclaimed"), ">=", 3)) == ["a", "b", "c", "d", "e", "f"]
    assert keep(MetricCompare("kills", ">=", _gba("avg_by", "g", F))) == ["a", "b", "c", "d", "e"]
    assert keep(MetricCompare(_gba("max_by", "h", "kills"), "==", 9)) == ["a", "c", "e", "f"]
    # 分组节点放 MetricCall 里（_call_value 透传 axis_getter）：floor(avg_by(g, kills))，X → 6、Y → 5
    assert keep(MetricCompare(MetricCall("floor", _gba("avg_by", "g", "kills")), "==", 6.0)) == ["a", "b", "e"]
    # 自定义 axis_getter
    assert keep(
        MetricCompare("kills", ">=", _gba("avg_by", "steps", "kills")),
        axis_getter=lambda p, axis: p.summary[axis],
    ) == ["b", "c", "d", "e", "f"]
    assert filter_by_metrics(pts, None, metric_getter=_synth_getter) == tuple(pts)


def test_group_agg_on_walkthrough_d_lmkd():
    """走查 IF：走查 D 2×2 `lmkd_whatif`（4 点）上按轴分组聚合 `avg_by` / `sum_by` / `count_by` / `wavg_by`。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) avg_by(SOME, kills)：40.0 组 avg 0.5（P0 / P1）、6.0 组 avg 0（P2 / P3）→ P0 / P2 / P3
    node_avg = _gba("avg_by", SOME, "kills")
    ge = res.filter_grid(MetricCompare("kills", ">=", node_avg))
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert ge.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert ge.values("kills") == [1, 0, 0]

    # 2) sum_by(THRASH, backpressure_steps)：THRASH = 50 / 300 两组都是 0 + 2 = 2 → 逐点 2.0 → P2 / P3
    node_sum = _gba("sum_by", THRASH, "backpressure_steps")
    assert _ids(res.filter_grid(MetricCompare(node_sum, "==", 2.0)).points) == all_ids
    ge_sum = res.filter_grid(MetricCompare("backpressure_steps", ">=", node_sum))
    assert _ids(ge_sum.points) == (id(pts[2]), id(pts[3]))
    assert ge_sum.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge_sum.values("backpressure_steps") == [2, 2]

    # 3) count_by(SOME, first_kill_step)：40.0 组 1 个非 None、6.0 组 0 个 → P0 / P1
    node_count = _gba("count_by", SOME, "first_kill_step")
    cnt = res.filter_grid(MetricCompare(node_count, "==", 1.0))
    assert _ids(cnt.points) == (id(pts[0]), id(pts[1]))
    assert cnt.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    cnt0 = res.filter_grid(MetricCompare(node_count, "==", 0.0))
    assert _ids(cnt0.points) == (id(pts[2]), id(pts[3]))

    # 4) wavg_by(SOME, reclaimed_file_kb, kills + 1)：40.0 组 1 800 / 3 = 600、6.0 组 1 600 / 2 = 800 → 全 4 点
    plus1 = MetricBinary("+", "kills", 1)
    W_some = _gbw("wavg_by", SOME, "reclaimed_file_kb", plus1)
    assert _ids(res.filter_grid(MetricCompare("reclaimed_file_kb", ">=", W_some)).points) == all_ids
    assert _ids(res.filter_grid(MetricCompare(W_some, "==", 600.0)).points) == (id(pts[0]), id(pts[1]))
    wsum_some = _gbw("wsum_by", SOME, "reclaimed_file_kb", plus1)
    assert _ids(res.filter_grid(MetricCompare(wsum_some, "==", 1_800.0)).points) == (id(pts[0]), id(pts[1]))
    assert _ids(res.filter_grid(MetricCompare(wsum_some, "==", 1_600.0)).points) == (id(pts[2]), id(pts[3]))

    # 5) wavg_by(THRASH, reclaimed_file_kb, backpressure_steps)：两组都是 800 → 全 4 点
    W_thrash = _gbw("wavg_by", THRASH, "reclaimed_file_kb", "backpressure_steps")
    assert _ids(res.filter_grid(MetricCompare(W_thrash, "==", 800.0)).points) == all_ids

    # 6) avg_by(SOME, first_kill_step)：40.0 组只有 P0 的 2 → avg 2；6.0 组两点全 None → 空数值集报错
    assert _ids(res.filter_grid(MetricCompare("first_kill_step", "==", 2.0)).points) == (id(pts[0]),)
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">=", _gba("avg_by", SOME, "first_kill_step"))))
        == "分组聚合 'avg_by' 的指标 'first_kill_step' 在轴 'backpressure.some_threshold' = 6.0 这一组里"
        "没有任何数值（共 2 个点）"
    )

    # 7) 描述 / all / any / not / 写法等价 / 空结果 / 未知轴 / 未知指标 / 空条件 / 原网格不变
    node = MetricCompare("kills", ">=", node_avg)
    assert describe_filter(node) == "kills >= avg_by(backpressure.some_threshold, kills)"
    assert _ids(res.filter_grid(MetricAll((node, MetricCompare("kills", ">=", 1)))).points) == (id(pts[0]),)
    assert _ids(res.filter_grid(MetricAny((node, MetricCompare("kills", ">=", 0)))).points) == all_ids
    negated = res.filter_grid(MetricNot(node))
    assert _ids(negated.points) == (id(pts[1]),)
    assert describe_filter(MetricNot(node)) == "非(kills >= avg_by(backpressure.some_threshold, kills))"
    assert normalize_filter({"all": [node]}) == MetricAll((node,))
    assert normalize_filter([node]) == node
    for written in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        got = res.filter_grid(written)
        assert got is not res
        assert _ids(got.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">", _gba("max_by", SOME, "kills"))))
        == "按指标条件 kills > max_by(backpressure.some_threshold, kills) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("kills", ">=", _gba("avg_by", "no.such.axis", "kills")))
        )
        == "未知分组轴 'no.such.axis'（该点有轴: 'backpressure.some_threshold', 'lmkd.thrashing_limit'）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("kills", ">=", _gba("avg_by", SOME, "nope")))
        )
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]


def test_group_agg_on_walkthrough_o_and_p_memcg():
    """走查 IG：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上按轴分组聚合。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert og.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)
    THR = "group.bg.throttled_steps"

    # 1) avg_by(BG_HIGH, free_kb) = {0: 2 700.0, 1 000: 3 125.0, 1 600: 3 050.0}
    O_avg_high = _gba("avg_by", BG_HIGH, "free_kb")
    table = compute_aggregates(
        MetricCompare(O_avg_high, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[O_avg_high]
    assert list(table) == [0, 1_000, 1_600]
    assert table[0] == 2_700.0 and table[1_000] == 3_125.0 and table[1_600] == 3_050.0
    ge_o = og.filter_grid(MetricCompare("free_kb", ">=", O_avg_high))
    assert isinstance(ge_o, MemcgWhatIfResult) and ge_o is not og
    assert _ids(ge_o.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    assert ge_o.values("free_kb") == [2_700, 2_700, 3_350, 3_200]
    assert ge_o.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}

    # 2) avg_by(ZRAM, free_kb)：0 组 avg 8 500 / 3、1 000 组 9 250 / 3 → free_kb > 它 → O2 ~ O5
    gt_o = og.filter_grid(MetricCompare("free_kb", ">", _gba("avg_by", ZRAM, "free_kb")))
    assert _ids(gt_o.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    assert gt_o.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}

    # 3) wavg_by(BG_HIGH, group.bg.swapped_kb, throttled + 1) = {0: 0.0, 1 000: 300.0, 1 600: 150.0}
    w_plus = MetricBinary("+", THR, 1)
    O_wavg = _gbw("wavg_by", BG_HIGH, "group.bg.swapped_kb", w_plus)
    o_table = compute_aggregates(
        MetricCompare(O_wavg, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[O_wavg]
    assert list(o_table) == [0, 1_000, 1_600]
    assert o_table[0] == 0.0 and _close(o_table[1_000], 300.0) and _close(o_table[1_600], 150.0)
    assert (
        _ids(og.filter_grid(MetricCompare("group.bg.swapped_kb", ">=", O_wavg)).points)
        == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    )
    O_wsum = _gbw("wsum_by", BG_HIGH, "group.bg.swapped_kb", w_plus)
    assert _ids(og.filter_grid(MetricCompare(O_wsum, "==", 1_800.0)).points) == (id(opt[2]), id(opt[3]))
    assert _ids(og.filter_grid(MetricCompare(O_wsum, "==", 600.0)).points) == (id(opt[4]), id(opt[5]))

    # 4) max_by / min_by / avg_by / sum_by
    O_max = _gba("max_by", BG_HIGH, "free_kb")
    max_table = compute_aggregates(
        MetricCompare(O_max, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[O_max]
    assert max_table == {0: 2_700.0, 1_000: 3_350.0, 1_600: 3_200.0}
    assert _ids(og.filter_grid(MetricCompare("free_kb", ">=", O_max)).points) == (
        id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]),
    )
    assert _ids(og.filter_grid(MetricCompare("free_kb", "<=", _gba("min_by", BG_HIGH, "free_kb"))).points) == (
        id(opt[0]), id(opt[1]), id(opt[2]), id(opt[4]),
    )
    O_sum = _gba("sum_by", BG_HIGH, THR)
    sum_table = compute_aggregates(
        MetricCompare(O_sum, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[O_sum]
    assert sum_table == {0: 0.0, 1_000: 4.0, 1_600: 2.0}

    # 5) 空结果 / 未知指标 / 原网格不变
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">", _gba("max_by", BG_HIGH, "free_kb"))))
        == "按指标条件 free_kb > max_by(group.bg.high_kb, free_kb) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">=", _gba("avg_by", BG_HIGH, "bogus"))))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert len(og) == 6
    assert _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = tuple(id(p) for p in ppt)

    # 1) avg_by(APP_MAX, free_kb) = {0: 3 312.5, 1 300: 3 462.5, 1 600: 3 312.5} → free_kb >= 它 → P1 / P3 / P5
    P_avg = _gba("avg_by", APP_MAX, "free_kb")
    p_table = compute_aggregates(
        MetricCompare(P_avg, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[P_avg]
    assert list(p_table) == [0, 1_300, 1_600]
    assert p_table[0] == 3_312.5 and p_table[1_300] == 3_462.5 and p_table[1_600] == 3_312.5
    ge_p = pg.filter_grid(MetricCompare("free_kb", ">=", P_avg))
    assert _ids(ge_p.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert ge_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (4.0,)}
    assert ge_p.values("free_kb") == [3_375, 3_475, 3_375]

    # 2) sum_by(APP_MAX, oom_kills_total) >= 1 与 count_by(APP_MAX, first_oom_kill_step) == 2 → P2 / P3
    assert _ids(
        pg.filter_grid(MetricCompare(_gba("sum_by", APP_MAX, "oom_kills_total"), ">=", 1)).points
    ) == (id(ppt[2]), id(ppt[3]))
    assert _ids(
        pg.filter_grid(MetricCompare(_gba("count_by", APP_MAX, "first_oom_kill_step"), "==", 2)).points
    ) == (id(ppt[2]), id(ppt[3]))

    # 3) wavg_by(CR, free_kb, oom_kills_total) = {2.0: 3 450.0, 4.0: 3 475.0} → free_kb >= 它 → P2 / P3
    P_wavg = _gbw("wavg_by", CR, "free_kb", "oom_kills_total")
    w_table = compute_aggregates(
        MetricCompare(P_wavg, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[P_wavg]
    assert list(w_table) == [2.0, 4.0]
    assert _close(w_table[2.0], 3_450.0) and _close(w_table[4.0], 3_475.0)
    assert _ids(pg.filter_grid(MetricCompare("free_kb", ">=", P_wavg)).points) == (id(ppt[2]), id(ppt[3]))

    # 4) 空数值集 / 空结果 / 未知指标 / 原网格不变
    assert (
        _val_err(lambda: pg.filter_grid(MetricCompare("free_kb", ">=", _gba("sum_by", APP_MAX, "first_oom_kill_step"))))
        == "分组聚合 'sum_by' 的指标 'first_oom_kill_step' 在轴 'group.app.max_kb' = 0 这一组里"
        "没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: pg.filter_grid(MetricCompare("free_kb", ">", _gba("max_by", APP_MAX, "free_kb"))))
        == "按指标条件 free_kb > max_by(group.app.max_kb, free_kb) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_group_agg_on_cost_benefit_reports():
    """走查 IH：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上按轴分组聚合。"""
    # ---- 走查 G ----
    cb = _walk_g_report()
    assert len(cb) == 4
    assert isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))

    # 1) avg_by(SOME, peak_some)：6.0 组 avg 24.5（r0 23 / r1 26）、20.0 组 avg 31.5（r2 30 / r3 33）→ 行 1 / 3
    ge = cb.filter_grid(MetricCompare("peak_some", ">=", _gba("avg_by", SOME, "peak_some")))
    assert isinstance(ge, CostBenefitReport) and ge is not cb
    assert _ids(ge.rows) == (id(r1), id(r3))
    assert _ids(ge.grid.points) == (id(g1), id(g3))
    assert ge.some_thresholds == (6.0, 20.0)
    assert ge.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in ge.rows] == [26.0, 33.0]

    # 2) max_by(SWAP_COST_CB, peak_some)：0.0 组 max 30（r2）、2.56 组 max 33（r3）→ 行 2 / 3
    ge_max = cb.filter_grid(MetricCompare("peak_some", ">=", _gba("max_by", SWAP_COST_CB, "peak_some")))
    assert _ids(ge_max.rows) == (id(r2), id(r3))
    assert ge_max.some_thresholds == (20.0,)
    assert ge_max.swap_cost_some_per_mb == (0.0, 2.56)

    # 3) sum_by(SOME, backpressure_steps) == 4：6.0 组 2 + 2 = 4、20.0 组 1 + 1 = 2 → 行 0 / 1
    cnt_sum = cb.filter_grid(MetricCompare(_gba("sum_by", SOME, "backpressure_steps"), "==", 4))
    assert _ids(cnt_sum.rows) == (id(r0), id(r1))
    assert cnt_sum.some_thresholds == (6.0,)
    assert cnt_sum.swap_cost_some_per_mb == (0.0, 2.56)

    # 4) wsum_by(SOME, peak_some, compress_ms) == 294：(23 + 26) × 6 = 294 → 行 0 / 1
    wsum = cb.filter_grid(MetricCompare(_gbw("wsum_by", SOME, "peak_some", "compress_ms"), "==", 294.0))
    assert _ids(wsum.rows) == (id(r0), id(r1))
    assert wsum.swap_cost_some_per_mb == (0.0, 2.56)

    # 5) std_by(SOME, peak_some) = 1.5（两组都是 ±1.5）、std_s_by = sqrt(4.5)、count_by = 2 → 全 4 行
    std_node = _gba("std_by", SOME, "peak_some")
    assert _ids(cb.filter_grid(MetricCompare(std_node, "==", 1.5)).rows) == all_cb
    stds_node = _gba("std_s_by", SOME, "peak_some")
    assert _ids(cb.filter_grid(MetricCompare("peak_some", ">=", stds_node)).rows) == all_cb
    assert _ids(cb.filter_grid(MetricCompare(stds_node, "==", math.sqrt(4.5))).rows) == all_cb
    assert _ids(cb.filter_grid(MetricCompare(_gba("count_by", SOME, "peak_some"), "==", 2)).rows) == all_cb

    # 6) 未知指标 / 非数值 / 未知轴 / 负权重 / 权重和为 0 / 空结果 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gba("avg_by", SOME, "bogus"))))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gba("avg_by", SOME, "zram_compress_order")))
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gba("avg_by", "no_such_axis", "peak_some"))))
        == "未知分组轴 'no_such_axis'（该点有轴: 'backpressure.some_threshold', "
        "'swap_cost.swap_cost_some_per_mb'）"
    )
    neg = MetricBinary("-", "backpressure_steps", 3)
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gbw("wavg_by", SOME, "peak_some", neg))))
        == "分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0"
    )
    zero_w = MetricBinary("-", "backpressure_steps", 2)
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gbw("wavg_by", SOME, "peak_some", zero_w))))
        == "分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">", _gba("max_by", SOME, "peak_some"))))
        == "按指标条件 peak_some > max_by(backpressure.some_threshold, peak_some) "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)

    # ---- 走查 Q ----
    mq = _walk_q_report()
    assert len(mq) == 12
    assert isinstance(mq, MemcgCostBenefitReport)
    assert [r.compress_ms for r in mq.rows] == [
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 0.0, 3.0,
    ]
    assert [r.total_reclaimed_kb for r in mq.rows] == [
        0, 0, 0, 0, 200, 200, 1_100, 1_100, 200, 200, 800, 800,
    ]
    R = mq.rows
    GP = mq.grid.points
    all_q = tuple(id(r) for r in R)

    # 1) avg_by(BG_HIGH, total_reclaimed_kb) = {0: 0.0, 1 000: 650.0, 1 600: 500.0} → 大于它 → 行 6 / 7 / 10 / 11
    q_avg = _gba("avg_by", BG_HIGH, "total_reclaimed_kb")
    q_pairs = list(zip(mq.rows, mq.grid.points))
    q_getter = lambda pair, name: getattr(pair[0], name)
    q_axis = lambda pair, axis: point_axis(pair[1], axis)
    q_table = compute_aggregates(
        MetricCompare(q_avg, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[q_avg]
    assert list(q_table) == [0, 1_000, 1_600]
    assert q_table[0] == 0.0 and _close(q_table[1_000], 650.0) and _close(q_table[1_600], 500.0)
    ge_q = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">", q_avg))
    assert isinstance(ge_q, MemcgCostBenefitReport) and ge_q is not mq
    assert _ids(ge_q.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(ge_q.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert ge_q.high_kb == (1_000, 1_600)
    assert ge_q.zram_limit_kb == (1_000,)
    assert ge_q.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in ge_q.rows] == [1_100, 1_100, 800, 800]

    # 2) total_reclaimed_kb >= avg_by(ZRAM, total_reclaimed_kb)：0 组 800 / 6、1 000 组 3 800 / 6 → 行 4 ~ 11
    ge_z = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">=", _gba("avg_by", ZRAM, "total_reclaimed_kb")))
    assert _ids(ge_z.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7, 8, 9, 10, 11))
    assert ge_z.high_kb == (1_000, 1_600)
    assert ge_z.zram_limit_kb == (0, 1_000)

    # 3) compress_ms > avg_by(ZRAM, compress_ms)：1 000 组 avg 7.5 / 6 = 1.25 → 行 7 / 11
    gt_c = mq.filter_grid(MetricCompare("compress_ms", ">", _gba("avg_by", ZRAM, "compress_ms")))
    assert _ids(gt_c.rows) == (id(R[7]), id(R[11]))
    assert gt_c.high_kb == (1_000, 1_600)
    assert gt_c.zram_limit_kb == (1_000,)
    assert gt_c.compress_ms_per_mb == (5.12,)

    # 4) sum_by(ZRAM, total_reclaimed_kb) == 3 800 与 wsum_by(ZRAM, total_reclaimed_kb, compress_ms) == 7 350 → 行 2 / 3 / 6 / 7 / 10 / 11
    sum_z = mq.filter_grid(MetricCompare(_gba("sum_by", ZRAM, "total_reclaimed_kb"), "==", 3_800.0))
    assert _ids(sum_z.rows) == tuple(id(R[i]) for i in (2, 3, 6, 7, 10, 11))
    assert sum_z.zram_limit_kb == (1_000,)
    wsum_z = mq.filter_grid(
        MetricCompare(_gbw("wsum_by", ZRAM, "total_reclaimed_kb", "compress_ms"), "==", 7_350.0)
    )
    assert _ids(wsum_z.rows) == tuple(id(R[i]) for i in (2, 3, 6, 7, 10, 11))
    assert wsum_z.zram_limit_kb == (1_000,)

    # 5) wavg_by(ZRAM, total_reclaimed_kb, compress_ms)：0 组权重全 0 → 报权重和为 0
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">=", _gbw("wavg_by", ZRAM, "total_reclaimed_kb", "compress_ms"))
            )
        )
        == "分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均"
    )
    # wavg_by(BG_HIGH, total_reclaimed_kb, compress_ms + 1) = {0: 0.0, 1 000: 15 100 / 17, 1 600: 4 400 / 7}
    q_wavg = _gbw("wavg_by", BG_HIGH, "total_reclaimed_kb", MetricBinary("+", "compress_ms", 1))
    qw_table = compute_aggregates(
        MetricCompare(q_wavg, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[q_wavg]
    assert list(qw_table) == [0, 1_000, 1_600]
    assert qw_table[0] == 0.0
    assert _close(qw_table[1_000], 15_100 / 17) and _close(qw_table[1_600], 4_400 / 7)

    # 6) count_by(BG_HIGH, compress_ms) == 4 → 全 12 行；未知指标 / 空结果 / 原报告不变
    assert _ids(mq.filter_grid(MetricCompare(_gba("count_by", BG_HIGH, "compress_ms"), "==", 4)).rows) == all_q
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("total_reclaimed_kb", ">=", _gba("avg_by", BG_HIGH, "bogus"))))
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">", _gba("sum_by", ZRAM, "total_reclaimed_kb"))
            )
        )
        == "按指标条件 total_reclaimed_kb > sum_by(memcg.zram_limit_kb, total_reclaimed_kb) "
        "过滤后没有任何行（当前报告共 12 行）"
    )
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_group_agg_on_global_whatif_and_report():
    """走查 II：整机联动 CP 2×2 网格与 DI 3 行报告（含 criteria 子集、链式子报告）上按轴分组聚合。"""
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

    # 1) lmkd_blocked_steps >= avg_by(MIN_ADJ, lmkd_blocked_steps)：800 组 avg 1.0、850 组 avg 3.0 → 点 1 ~ 3
    node_min = MetricCompare(
        "lmkd_blocked_steps", ">=", _gba("avg_by", MIN_ADJ, "lmkd_blocked_steps")
    )
    ge = res.filter_grid(node_min)
    assert isinstance(ge, MemcgGlobalWhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge.axis_names == res.axis_names
    assert ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert ge.values("lmkd_blocked_steps") == [2, 3, 3]

    # 2) lmkd_blocked_steps >= avg_by(TIMEOUT, lmkd_blocked_steps)：0 组 avg 1.5、1 000 组 avg 2.5 → 点 2 / 3
    ge_t = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gba("avg_by", TIMEOUT, "lmkd_blocked_steps"))
    )
    assert _ids(ge_t.points) == (id(pts[2]), id(pts[3]))
    assert ge_t.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}

    # 3) sum_by(MIN_ADJ, lmkd_kills) == 4：800 组 2 + 2 = 4、850 组 1 + 1 = 2 → 点 0 / 1
    sum_k = res.filter_grid(MetricCompare(_gba("sum_by", MIN_ADJ, "lmkd_kills"), "==", 4))
    assert _ids(sum_k.points) == (id(pts[0]), id(pts[1]))
    assert sum_k.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}

    # 4) count_by(MIN_ADJ, first_under_min_step) == 1：800 组 1 个、850 组 2 个 → 点 0 / 1
    cnt = res.filter_grid(MetricCompare(_gba("count_by", MIN_ADJ, "first_under_min_step"), "==", 1))
    assert _ids(cnt.points) == (id(pts[0]), id(pts[1]))

    # 5) wsum_by(MIN_ADJ, lmkd_blocked_steps, lmkd_kills) == 6：800 组 4、850 组 3 + 3 = 6 → 点 2 / 3
    ws = res.filter_grid(
        MetricCompare(_gbw("wsum_by", MIN_ADJ, "lmkd_blocked_steps", "lmkd_kills"), "==", 6.0)
    )
    assert _ids(ws.points) == (id(pts[2]), id(pts[3]))
    assert ws.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}

    # 6) lmkd_blocked_steps <= min_by(TIMEOUT, lmkd_blocked_steps)：0 组 min 0、1 000 组 min 2 → 点 0 / 1
    le = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", "<=", _gba("min_by", TIMEOUT, "lmkd_blocked_steps"))
    )
    assert _ids(le.points) == (id(pts[0]), id(pts[1]))

    # 7) criteria 子集 {TIMEOUT: 1000}：blocked [2, 3] → avg 2.5，只留点 3（850, 1000）
    sub = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gba("avg_by", TIMEOUT, "lmkd_blocked_steps")),
        criteria={TIMEOUT: 1000},
    )
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(850, 1000)]
    assert sub.values("lmkd_blocked_steps") == [3]

    # 8) all / not：MIN_ADJ 组条件 ∩ lmkd_kills >= 2 → 点 1；MetricNot(node_min) → 点 0
    assert _ids(
        res.filter_grid(
            MetricAll((node_min, MetricCompare("lmkd_kills", ">=", 2)))
        ).points
    ) == (id(pts[1]),)
    assert _ids(res.filter_grid(MetricNot(node_min)).points) == (id(pts[0]),)

    # 9) 描述 / 空结果 / 未知指标 / 未知轴 / 空条件 / 原网格不变
    assert (
        describe_filter(node_min)
        == "lmkd_blocked_steps >= avg_by(link.lmkd.min_adj, lmkd_blocked_steps)"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", _gba("max_by", MIN_ADJ, "lmkd_blocked_steps"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > max_by(link.lmkd.min_adj, lmkd_blocked_steps) "
        "过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", _gba("max_by", MIN_ADJ, "no_such_metric"))
            )
        )
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", _gba("avg_by", "nope", "lmkd_kills"))
            )
        )
        == "未知分组轴 'nope'（该点有轴: 'link.lmkd.min_adj', 'link.lmkd.kill_timeout_ms'）"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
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

    # 1) lmkd_blocked_steps >= avg_by(LOW, lmkd_blocked_steps)：LOW 只有 500 → avg 5 / 3 → 行 1 / 2
    ge_rep = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gba("avg_by", LOW, "lmkd_blocked_steps"))
    )
    assert isinstance(ge_rep, MemcgGlobalCostBenefitReport) and ge_rep is not rep
    assert len(ge_rep) == 2
    assert _ids(ge_rep.rows) == (id(R[1]), id(R[2]))
    assert _ids(ge_rep.grid.points) == (id(GP[1]), id(GP[2]))
    assert ge_rep.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert ge_rep.low_kb == (500,)
    assert ge_rep.protect_low == (True,)
    assert ge_rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in ge_rep.rows] == [2, 3]

    # 2) wavg_by(PROTECT, lmkd_blocked_steps, lmkd_kills) = (0×2 + 2×2 + 3×1) / 5 = 7 / 5 = 1.4 → 行 1 / 2
    ge_w = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gbw("wavg_by", PROTECT, "lmkd_blocked_steps", "lmkd_kills"))
    )
    assert _ids(ge_w.rows) == (id(R[1]), id(R[2]))

    # 3) 链式：子报告（kills [2, 1]）avg 1.5 → lmkd_kills >= 1.5 只留行 1；单行子报告 avg = 2 仍留行 1
    chained = ge_rep.filter_grid(
        MetricCompare("lmkd_kills", ">=", _gba("avg_by", LOW, "lmkd_kills"))
    )
    assert chained is not ge_rep
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[1]),)
    assert _ids(chained.grid.points) == (id(GP[1]),)
    assert chained.lmkd_kill_timeout_ms == (1_000,)
    chained_one = chained.filter_grid(
        MetricCompare("lmkd_kills", ">=", _gba("avg_by", LOW, "lmkd_kills"))
    )
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[1]),)
    assert chained_one.lmkd_kill_timeout_ms == (1_000,)

    # 4) avg_by(TIMEOUT, lmkd_blocked_steps) == 2.0：TIMEOUT = 0 / 1 000 / 2 000 单点组 → 仅行 1
    assert _ids(
        rep.filter_grid(MetricCompare(_gba("avg_by", TIMEOUT, "lmkd_blocked_steps"), "==", 2.0)).rows
    ) == (id(R[1]),)
    # 5) sum_by(LOW, lmkd_kills) == 5（2 + 2 + 1）→ 全 3 行
    assert _ids(rep.filter_grid(MetricCompare(_gba("sum_by", LOW, "lmkd_kills"), "==", 5)).rows) == all_rows

    # 6) 链式 / 原报告空结果、未知指标、空条件、原报告不变
    assert (
        _val_err(
            lambda: ge_rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", _gba("max_by", LOW, "lmkd_blocked_steps"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > max_by(link.low_kb, lmkd_blocked_steps) "
        "过滤后没有任何行（当前子报告共 2 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", _gba("max_by", LOW, "lmkd_blocked_steps"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > max_by(link.low_kb, lmkd_blocked_steps) "
        "过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", _gba("avg_by", LOW, "bogus"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(rep) == 3
    assert _ids(rep.rows) == all_rows
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
