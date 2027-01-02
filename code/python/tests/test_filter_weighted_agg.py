"""跨点加权聚合节点 MetricWeighted(name, metric, weight)（7.55；knowledge/04 第 4.40 节）。

7.54 报告 §6 遗留第 1 条前半挂着「聚合仍缺按轴分组聚合 / 加权聚合」。7.55 补上其中的「跨点加权聚合」：
新常量 `FILTER_WEIGHTED_FUNCS = ("wsum", "wavg")` 与 frozen 节点 `MetricWeighted(name, metric, weight)`：

- `wsum(metric, weight)` = Σ(取值 × 权重)、`wavg(metric, weight)` = Σ(取值 × 权重) / Σ 权重，聚合基准是调用时的**候选点集**；
- 构造期校验顺序 = 函数名 → `metric` → `weight`：未知函数名（含非 `str`）报
  `未知加权聚合函数 'wmedian'（可选: 'wsum', 'wavg'）`；`metric` 走 `_check_aggregate_input`，与 7.54 的聚合输入同口径
  （非空指标名或逐点算术表达式 `MetricBinary` / `MetricCall` / `MetricNeg`，表达式里不能再嵌聚合，旧文案逐字不变）；
  `weight` 先走 `_check_arith_operand`（非空指标名 / 有限数值 / 算术节点，旧文案逐字不变），再拒递归含聚合
  （`加权聚合的权重不能再嵌套聚合函数，得到 sum(kills)`）；
- 求值 `_weighted_value`：逐点先算取值（`metric` 为指标名时取值为 `None` 的整点被跳过、不求权重，`bool` / 非数值 / `NaN`
  沿用 7.47 文案；`metric` 为表达式时逐点走 `_arith_value`、遇 `None` 报错不跳过），再算权重（`_arith_value`，指标名权重遇
  `None` / `bool` / 非数值 / `NaN` 一律报错不跳过），权重为负报 `加权聚合 'wavg' 的权重不能为负，得到 -1.0`；一个有效点都没有报
  `聚合函数 'wavg' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）`；`wsum` 返回 Σ(取值 × 权重)（权重全为 0 时为 `0.0`），
  `wavg` 在 Σ 权重 == 0 报 `加权聚合 'wavg' 的权重之和为 0，无法求加权平均`，否则返回 Σ(取值 × 权重) / Σ 权重；
- 描述 `_describe_arith` 写 `名(取值描述, 权重描述)`（`wavg(kills, steps)`、`wsum((kills - reclaimed), steps)`）；
  `_normalize_filter` 拒直接当条件（`聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- `_contains_aggregate` / `_check_aggregate_input` / `_check_arith_operand` / `_arith_value` / `_collect_arith_aggregates` /
  `compute_aggregates` 认 `MetricWeighted`；六个 `filter_grid` 一行不改，六个结果类模块同样导出 `MetricWeighted`。

走查 HZ ~ ID：
- HZ 纯层：六模块同导出、常量 `FILTER_WEIGHTED_FUNCS`、构造 / 字段 / `==` / `hash` / `repr` / 去重、函数名先于 `metric` 先于
  `weight`、`metric` 旧文案与嵌套聚合被拒、`weight` 旧文案与嵌套聚合被拒、反向（`MetricAggregate` / `MetricQuantile` 输入含
  `MetricWeighted` 被拒）、可作算术操作数、直接当条件被拒、描述（`wavg(kills, steps)` 等）、`compute_aggregates` 顺序 / 去重 /
  单趟调用计数 / 两节点 12 次 / 无聚合不遍历、无上下文报错、合成 3 点表（kills `[5, 8, 9]` / reclaimed `[3, 4, 3]` /
  steps `[2, 5, 2]` / free `[10, 3, 5]`）`wavg(kills, steps) = 68/9`、`wsum = 68`、`wavg(kills, 2) = 22/3`、
  `wavg(kills - reclaimed, steps) = 4`、`wavg(kills, abs(steps - 3)) = 7.5`、`wavg(reclaimed, free) = 57/18`、
  `wsum(kills, steps * 0) = 0`、`wavg(..., steps * 0)` 报权重和为 0；报错点表（ok / nil）的跳过 `None` / 空数值集 /
  指标与权重各类非法 / 负权重 / 未知指标；纯层 `filter_by_metrics` 5 条过滤；
- IA 走查 D 2×2 `lmkd_whatif`：`wavg(reclaimed_file_kb, backpressure_steps) = 3 200 / 4 = 800`（`wsum = 3 200`）→
  `reclaimed_file_kb >= W1` → P2 / P3，`<= avg(reclaimed_file_kb)` → P0 / P1；`wavg(reclaimed_file_kb, kills) = 600`；
  `wsum(kills, kills) = wavg(kills, kills) = 1`；`wavg(reclaimed - steps, steps) = 3 192 / 4 = 798`；
  `wsum(kills, steps + 1) = 1`（`wavg = 0.125`）；`first_kill_step` 的 `None`：指标名路径 `wavg(first_kill_step, kills) = 2` 跳过整点，
  权重或表达式路径报错，`wavg(first_kill_step, backpressure_steps)` 报权重和为 0 而 `wsum == 0`；`all / any / not`、四种写法等价、
  描述、空结果、未知指标、`[]`、原网格不变；
- IB 走查 O / P `memcg_whatif`：O `wavg(group.bg.swapped_kb, group.bg.throttled_steps) = 900 / 6 = 150`（`>= 150` → O3 / O5、
  `<= 150` → 其余 4 点）、`wavg(free_kb, group.bg.throttled_steps) = 17 850 / 6 = 2 975`（`>= 2 975` → O3 / O5，`<=` → 其余 4 点）、
  `wavg(group.bg.swapped_kb, throttled_steps + 1) = 2 400 / 12 = 200`（`wsum = 2 400`）、空结果、未知指标、原网格不变；
  P `wavg(free_kb, oom_kills_total) = 6 925 / 2 = 3 462.5`（`>=` → 仅 P3，`<` → 其余 5 点）、`wavg(free_kb, 1) = 20 175 / 6 = 3 362.5`、
  `wsum(free_kb, 2) = 40 350`、`wavg(first_oom_kill_step, oom_kills_total) = 3`（`wsum = 6`）、`count(first_oom_kill_step) == 2` 全留、
  表达式取值遇 `None` 报错、原网格不变；
- IC 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB
  `wavg(peak_some, backpressure_steps) = 161 / 6`（`>=` → 行 2 / 3：`some_thresholds == (20.0,)`、`swap_cost_some_per_mb == (0.0, 2.56)`）、
  `wavg(peak_some, compress_ms) = 672 / 24 = 28`、`wavg(peak_some * 2, compress_ms) = 56`（`wsum = 1 344`）、负权重（`-1.0`）、
  非数值 `zram_compress_order`、未知指标、空结果（当前报告共 4 行）、原报告不变；Q
  `wavg(total_reclaimed_kb, compress_ms) = 7 350 / 7.5 = 980`（`wsum = 7 350`）、`total_reclaimed_kb >= 980` → 行 6 / 7
  （`high_kb == (1 000,)`、`zram_limit_kb == (1 000,)`、`compress_ms_per_mb == (0.0, 5.12)`）、`== 980` 全留、空结果（当前报告共 12 行）、
  未知权重指标、原报告不变；
- ID 整机联动两层：CP 2×2 `wavg(lmkd_blocked_steps, lmkd_kills) = 10 / 6 = 5/3`（`>=` → 点 1 / 2 / 3）、
  `wavg(lmkd_kills, lmkd_blocked_steps) = 10 / 8 = 1.25`（`>=` → 点 0 / 1：`axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1 000)}`）、
  `wavg(first_under_min_step, lmkd_kills) = 1`、`criteria={TIMEOUT: 1000}` 子集重算 `7 / 5 = 1.4` → 仅点 1、空结果（当前子网格共 4 个点）、
  未知指标、`[]`、原网格不变；DI 3 行报告 `wavg(lmkd_blocked_steps, lmkd_kills) = 7 / 5 = 1.4`（`>= 1.4` → 行 1 / 2：
  `lmkd_kill_timeout_ms == (1 000, 2 000)`）、链式 2 行子报告 `wavg(lmkd_kills, lmkd_blocked_steps) = 7 / 5 = 1.4` → 只留行 1
  （`lmkd_kill_timeout_ms == (1 000,)`）、单行子报告 `wavg = 4 / 2 = 2` 仍留行 1、空结果（子报告共 2 行 / 3 行）、未知指标、`[]`、
  原报告不变。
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
    FILTER_AGG_FUNCS,
    FILTER_ARITH_OPS,
    FILTER_FUNC_NAMES,
    FILTER_GRID_NO_CONDITIONS,
    FILTER_OPS,
    FILTER_WEIGHTED_FUNCS,
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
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
    fold_constants,
    nearest_rank_percentile,
    normalize_filter,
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

AGG_OPTIONS = "'min', 'max', 'sum', 'avg', 'count', 'median', 'p90', 'std', 'p50', 'p95', 'std_s'"
NO_CONTEXT = "（请通过 filter_by_metrics / compute_aggregates 使用）"
STD_S_11 = math.sqrt(13.0)  # 12 点 1..12：平方和 143、除以 11 → sqrt(13)
P50_KILLS_3 = 2.5  # 合成 3 点 kills [4, 0, 2.5] 排序后 [0, 2.5, 4] → p50 rank 2 → 2.5
P95_KILLS_3 = 4.0  # n = 3 → rank 3 → 最大值
P50_FREE_3 = 5.0  # free [10, 3, 5] 排序后 [3, 5, 10] → p50 rank 2 → 5.0
STD_S_KILLS_3 = math.sqrt(49.0 / 12.0)  # 均值 13/6、平方和 49/6、除以 2 → sqrt(49/12) ≈ 2.0207


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(points) -> tuple:
    return tuple(id(p) for p in points)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_agg_quantile / test_filter_modpow 同口径）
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


# ---- 整机联动两层（7.29 走查 CI 底座，与 test_filter_modpow 同口径） ----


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
# 合成点表（合成 3 点表同 test_filter_modpow；统计 n 点表）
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


def _stat_points(values, metric="v"):
    """把数值序列包成带 `metric` 摘要字段的合成点表（None / NaN 原样保留）。"""
    return [
        SimpleNamespace(name=f"p{i}", params={"i": i}, summary={metric: v})
        for i, v in enumerate(values)
    ]


def _agg(name, points, metric="v"):
    """在 points 上求单个 `MetricAggregate(name, metric)` 的值（经 compute_aggregates）。"""
    node = MetricAggregate(name, metric)
    got = compute_aggregates(MetricCompare(node, ">=", 0), points, metric_getter=_synth_getter)
    assert list(got) == [node]
    return got[node]


def _expr_points():
    """7.54 合成 3 点表：kills `[5, 8, 9]` / reclaimed `[3, 4, 3]` / steps `[2, 5, 2]` / free `[10, 3, 5]`（`kills - reclaimed = [2, 4, 6]`）。"""
    rows = [
        ("a", {"kills": 5, "reclaimed": 3, "steps": 2, "free": 10}),
        ("b", {"kills": 8, "reclaimed": 4, "steps": 5, "free": 3}),
        ("c", {"kills": 9, "reclaimed": 3, "steps": 2, "free": 5}),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _bad_expr_points():
    """7.54 报错用 2 点表：`ok` 全部合法、`nil` 的 `kills` 为 None（另有 `nil` 列两点都是 None，以及 flag / text / nan / zero 列）。"""
    rows = [
        (
            "ok",
            {
                "kills": 2,
                "reclaimed": 1,
                "flag": True,
                "text": "x",
                "nan": float("nan"),
                "zero": 0,
                "nil": None,
            },
        ),
        (
            "nil",
            {
                "kills": None,
                "reclaimed": 1,
                "flag": False,
                "text": "y",
                "nan": 1.0,
                "zero": 0,
                "nil": None,
            },
        ),
    ]
    return [SimpleNamespace(name=n, params={"n": n}, summary=s) for n, s in rows]


def _expr_val(node, points):
    """在 points 上求单个聚合节点的值（经 compute_aggregates）。"""
    got = compute_aggregates(MetricCompare(node, ">=", 0), points, metric_getter=_synth_getter)
    assert list(got) == [node]
    return got[node]


def _names(points):
    return [p.name for p in points]



# ---------------------------------------------------------------------------
# 7.55：跨点加权聚合节点 MetricWeighted(name, metric, weight)
# ---------------------------------------------------------------------------


def _weighted_val(node, points):
    """在 points 上求单个 `MetricWeighted` 节点的值（经 compute_aggregates）。

    7.61 起归一含含指标名的代数化简（如权重 `steps * 0 → 0.0`），`compute_aggregates`
    的键是化简后的节点：先经 `fold_constants` 求期望键（未变化时就是原节点）。
    """
    expr = MetricCompare(node, ">=", 0)
    expected = fold_constants(expr).left
    got = compute_aggregates(expr, points, metric_getter=_synth_getter)
    assert list(got) == [expected]
    return got[expected]


def test_weighted_agg_pure_layer():
    """走查 HZ：`MetricWeighted` 纯层 —— 导出 / 构造 / 校验 / 描述 / 求值 / 调用计数 / 纯层过滤。"""
    # 1) 六个结果类模块与 memcg_global_filter 导出同一节点类 + 新常量
    assert mgf.FILTER_WEIGHTED_FUNCS == ("wsum", "wavg")
    assert FILTER_WEIGHTED_FUNCS == ("wsum", "wavg")
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricWeighted is MetricWeighted
        assert mod.MetricWeighted is mgf.MetricWeighted

    # 2) 构造 / 字段 / == / hash / repr / 去重 / 可放表达式
    W = MetricWeighted("wavg", "kills", "steps")
    assert W.name == "wavg" and W.metric == "kills" and W.weight == "steps"
    assert W == MetricWeighted("wavg", "kills", "steps")
    assert W != MetricWeighted("wsum", "kills", "steps")
    assert W != MetricWeighted("wavg", "kills", 2)
    assert hash(W) == hash(MetricWeighted("wavg", "kills", "steps"))
    assert repr(W) == "MetricWeighted(name='wavg', metric='kills', weight='steps')"
    assert len({W, MetricWeighted("wavg", "kills", "steps"), MetricWeighted("wsum", "kills", "steps")}) == 2
    F = MetricBinary("-", "kills", "reclaimed")
    assert MetricWeighted("wavg", F, "steps").metric == F
    assert MetricWeighted("wavg", MetricNeg("kills"), "steps").metric == MetricNeg("kills")
    assert MetricWeighted("wavg", "kills", MetricCall("abs", "steps")).weight == MetricCall("abs", "steps")
    assert MetricWeighted("wsum", "kills", 2).weight == 2

    # 3) 未知函数名（含非 str / 大小写敏感）/ 函数名先于 metric 先于 weight
    for bad_name, shown in (("wmedian", "'wmedian'"), (None, "None"), ("WAVG", "'WAVG'"), (5, "5")):
        assert (
            _val_err(lambda n=bad_name: MetricWeighted(n, "kills", "steps"))
            == f"未知加权聚合函数 {shown}（可选: 'wsum', 'wavg'）"
        )
    assert (
        _val_err(lambda: MetricWeighted("wmedian", "", None))
        == "未知加权聚合函数 'wmedian'（可选: 'wsum', 'wavg'）"
    )

    # 4) metric 沿用 7.54 聚合输入口径：非空指标名或逐点算术表达式，不能再嵌聚合
    for bad in ("", None, 5, True, 1.5, ["kills"]):
        assert (
            _val_err(lambda b=bad: MetricWeighted("wavg", b, "steps"))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
    assert (
        _val_err(lambda: MetricWeighted("wavg", MetricAggregate("avg", "kills"), "steps"))
        == "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", MetricWeighted("wsum", "kills", "steps"), "steps"))
        == "聚合函数的输入不能再嵌套聚合函数，得到 wsum(kills, steps)"
    )
    assert (
        _val_err(
            lambda: MetricWeighted("wavg", MetricCall("abs", MetricQuantile("kills", 50)), "steps")
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(quantile(kills, 50))"
    )
    assert (
        _val_err(
            lambda: MetricWeighted(
                "wavg", MetricBinary("-", "kills", MetricAggregate("sum", "kills")), "steps"
            )
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 (kills - sum(kills))"
    )

    # 5) weight 先走 _check_arith_operand（旧文案逐字不变），再拒递归含聚合
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", None))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", ["steps"]))
        == "算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 ['steps']"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", ""))
        == "算术表达式里的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", True))
        == "算术表达式操作数不能是 bool，得到 True"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", float("nan")))
        == "算术表达式操作数必须是有限数值，得到 nan"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", float("inf")))
        == "算术表达式操作数必须是有限数值，得到 inf"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", MetricAggregate("sum", "steps")))
        == "加权聚合的权重不能再嵌套聚合函数，得到 sum(steps)"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", MetricNeg(MetricQuantile("steps", 50))))
        == "加权聚合的权重不能再嵌套聚合函数，得到 -quantile(steps, 50)"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", MetricWeighted("wsum", "kills", "steps")))
        == "加权聚合的权重不能再嵌套聚合函数，得到 wsum(kills, steps)"
    )
    assert (
        _val_err(
            lambda: MetricWeighted(
                "wavg", "kills", MetricCall("abs", MetricBinary("+", "steps", MetricAggregate("sum", "kills")))
            )
        )
        == "加权聚合的权重不能再嵌套聚合函数，得到 abs((steps + sum(kills)))"
    )

    # 6) 反向：聚合输入里含 MetricWeighted 同样被拒；MetricWeighted 可作算术操作数；不能直接当条件
    assert (
        _val_err(lambda: MetricAggregate("avg", W))
        == "聚合函数的输入不能再嵌套聚合函数，得到 wavg(kills, steps)"
    )
    assert (
        _val_err(lambda: MetricQuantile(W, 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 wavg(kills, steps)"
    )
    assert (
        _val_err(lambda: MetricAggregate("avg", MetricCall("abs", W)))
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(wavg(kills, steps))"
    )
    assert MetricBinary("+", W, 1).left == W
    assert MetricCall("round", W).args == (W,)
    assert MetricCompare(W, ">=", 0).left == W
    assert MetricNeg(W).operand == W
    assert (
        _val_err(lambda: normalize_filter(W))
        == "聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: check_filter_expr(W))
        == "聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter({"all": [W]}))
        == "聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(W)))
        == "算术节点 -wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 7) 描述：名(取值描述, 权重描述)
    assert _describe_arith(W) == "wavg(kills, steps)"
    assert _describe_arith(MetricWeighted("wsum", F, "steps")) == "wsum((kills - reclaimed), steps)"
    assert (
        _describe_arith(
            MetricWeighted(
                "wsum", MetricCall("abs", MetricBinary("+", "kills", 1)), MetricBinary("*", "steps", 2)
            )
        )
        == "wsum(abs((kills + 1)), (steps * 2))"
    )
    assert _describe_arith(MetricWeighted("wavg", "kills", 2)) == "wavg(kills, 2)"
    assert describe_filter(MetricCompare(W, ">=", 0)) == "wavg(kills, steps) >= 0"
    assert (
        describe_filter(MetricCompare(MetricBinary("+", W, 1), ">=", 0))
        == "(wavg(kills, steps) + 1) >= 0"
    )
    assert (
        describe_filter(MetricAll((MetricCompare(W, ">=", 0), MetricCompare("kills", ">", 1))))
        == "wavg(kills, steps) >= 0 且 kills > 1"
    )

    # 8) 合成 3 点表上的求值：kills [5, 8, 9] / reclaimed [3, 4, 3] / steps [2, 5, 2] / free [10, 3, 5]
    pts = _expr_points()
    assert [p.summary["kills"] for p in pts] == [5, 8, 9]
    assert [p.summary["steps"] for p in pts] == [2, 5, 2]
    assert _weighted_val(MetricWeighted("wavg", "kills", "steps"), pts) == 68 / 9
    assert _weighted_val(MetricWeighted("wsum", "kills", "steps"), pts) == 68.0
    assert _weighted_val(MetricWeighted("wavg", "kills", 2), pts) == 22 / 3
    assert _weighted_val(MetricWeighted("wsum", "kills", 2), pts) == 44.0
    # F = kills - reclaimed = [2, 4, 6]：wavg(F, steps) = (4 + 20 + 12) / 9 = 4；wsum = 36
    assert _weighted_val(MetricWeighted("wavg", F, "steps"), pts) == 4.0
    assert _weighted_val(MetricWeighted("wsum", F, "steps"), pts) == 36.0
    # 权重 |steps - 3| = [1, 2, 1]：wavg(kills, …) = (5 + 16 + 9) / 4 = 7.5
    assert (
        _weighted_val(MetricWeighted("wavg", "kills", MetricCall("abs", MetricBinary("-", "steps", 3))), pts)
        == 7.5
    )
    # wavg(reclaimed, free) = (30 + 12 + 15) / 18 = 57/18
    assert _weighted_val(MetricWeighted("wavg", "reclaimed", "free"), pts) == 57 / 18
    # 权重全 0：wsum = 0.0，wavg 报错
    zero_steps = MetricBinary("*", "steps", 0)
    assert _weighted_val(MetricWeighted("wsum", "kills", zero_steps), pts) == 0.0
    assert (
        _val_err(lambda: _weighted_val(MetricWeighted("wavg", "kills", zero_steps), pts))
        == "加权聚合 'wavg' 的权重之和为 0，无法求加权平均"
    )
    # 混合节点去重与多节点聚合：同一候选点集各自求一次
    mixed = compute_aggregates(
        MetricAll(
            (
                MetricCompare(W, ">=", 0),
                MetricCompare(MetricWeighted("wsum", "kills", "steps"), ">=", 0),
                MetricCompare(W, "<", 100),
            )
        ),
        pts,
        metric_getter=_synth_getter,
    )
    assert list(mixed) == [W, MetricWeighted("wsum", "kills", "steps")]
    assert mixed[W] == 68 / 9 and mixed[MetricWeighted("wsum", "kills", "steps")] == 68.0

    # 9) 报错点表（ok / nil）：跳过 None、空数值集、取值与权重各类非法
    bad = _bad_expr_points()
    assert _weighted_val(MetricWeighted("wavg", "kills", "reclaimed"), bad) == 2.0
    assert _weighted_val(MetricWeighted("wsum", "kills", "reclaimed"), bad) == 2.0
    assert (
        _val_err(lambda: _weighted_val(MetricWeighted("wavg", "nil", "reclaimed"), bad))
        == "聚合函数 'wavg' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: _weighted_val(MetricWeighted("wsum", "nil", "reclaimed"), bad))
        == "聚合函数 'wsum' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: _weighted_val(MetricWeighted("wavg", MetricBinary("+", "kills", 1), "reclaimed"), bad))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    for metric_name, msg in (
        ("flag", "指标 'flag' 的取值 True 是 bool，不能用算术表达式"),
        ("text", "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"),
        ("nan", "指标 'nan' 在该点为 NaN，不能用于算术表达式"),
    ):
        assert (
            _val_err(lambda m=metric_name: _weighted_val(MetricWeighted("wavg", m, "reclaimed"), bad))
            == msg
        )
    for weight_name, msg in (
        ("flag", "指标 'flag' 的取值 True 是 bool，不能用算术表达式"),
        ("text", "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"),
        ("nan", "指标 'nan' 在该点为 NaN，不能用于算术表达式"),
        ("nil", "指标 'nil' 在该点为 None，不能用于算术表达式"),
    ):
        assert (
            _val_err(lambda w=weight_name: _weighted_val(MetricWeighted("wavg", "kills", w), bad))
            == msg
        )
    for fn in ("wavg", "wsum"):
        assert (
            _val_err(
                lambda n=fn: _weighted_val(MetricWeighted(n, "kills", MetricBinary("-", "reclaimed", 2)), bad)
            )
            == f"加权聚合 {fn!r} 的权重不能为负，得到 -1.0"
        )
    assert _weighted_val(MetricWeighted("wsum", "kills", "zero"), bad) == 0.0
    assert (
        _val_err(lambda: _weighted_val(MetricWeighted("wavg", "kills", "zero"), bad))
        == "加权聚合 'wavg' 的权重之和为 0，无法求加权平均"
    )
    assert _val_err(lambda: _weighted_val(MetricWeighted("wavg", "nope", "reclaimed"), pts)) == "未知指标 'nope'"
    assert _val_err(lambda: _weighted_val(MetricWeighted("wavg", "kills", "nope"), pts)) == "未知指标 'nope'"
    # 无上下文报错：文案用加权聚合描述
    assert (
        _val_err(lambda: _arith_value(W, pts[0], _synth_getter))
        == f"聚合函数 wavg(kills, steps) 需要在候选点集上求值{NO_CONTEXT}"
    )
    got_ctx = compute_aggregates(MetricCompare(W, ">=", 0), pts, metric_getter=_synth_getter)
    assert _arith_value(W, pts[0], _synth_getter, got_ctx) == 68 / 9

    # 10) compute_aggregates：调用序 / 单趟 / 两节点各求一次 / 无聚合不遍历
    calls = []

    def counting_getter(point, metric):
        calls.append((point.name, metric))
        return _synth_getter(point, metric)

    W2 = MetricWeighted("wsum", "reclaimed", "free")
    got_one = compute_aggregates(
        MetricAll((MetricCompare(W, ">=", 0), MetricCompare(W, "<", 100))),
        pts,
        metric_getter=counting_getter,
    )
    assert list(got_one) == [W]
    assert calls == [
        ("a", "kills"),
        ("a", "steps"),
        ("b", "kills"),
        ("b", "steps"),
        ("c", "kills"),
        ("c", "steps"),
    ]
    calls.clear()
    got_two = compute_aggregates(
        MetricAll((MetricCompare(W, ">=", 0), MetricCompare(W2, ">=", 0))),
        pts,
        metric_getter=counting_getter,
    )
    assert list(got_two) == [W, W2]
    assert len(calls) == 12
    # compute_aggregates 按节点逐个扫完候选点集：先 W 的 3 点，再 W2 的 3 点
    assert calls == [
        ("a", "kills"),
        ("a", "steps"),
        ("b", "kills"),
        ("b", "steps"),
        ("c", "kills"),
        ("c", "steps"),
        ("a", "reclaimed"),
        ("a", "free"),
        ("b", "reclaimed"),
        ("b", "free"),
        ("c", "reclaimed"),
        ("c", "free"),
    ]
    calls.clear()
    assert compute_aggregates(MetricCompare("kills", ">=", 0), pts, metric_getter=counting_getter) == {}
    assert calls == []

    # 11) 纯层过滤（filter_by_metrics）
    def keep(expr):
        return _names(filter_by_metrics(pts, expr, metric_getter=_synth_getter))

    W_avg = MetricWeighted("wavg", "kills", "steps")
    W_sum = MetricWeighted("wsum", "kills", "steps")
    # wavg(kills, steps) = 68/9 ≈ 7.5556：kills [5, 8, 9] → b / c
    assert keep(MetricCompare("kills", ">", W_avg)) == ["b", "c"]
    assert keep(MetricCompare("kills", ">=", MetricBinary("/", W_sum, 9))) == ["b", "c"]
    # wavg(reclaimed, free) = 57/18 ≈ 3.1667：reclaimed [3, 4, 3] → a / c
    assert keep(MetricCompare("reclaimed", "<=", MetricWeighted("wavg", "reclaimed", "free"))) == ["a", "c"]
    # wavg(steps, free) = 45/18 = 2.5：steps [2, 5, 2] → b
    assert keep(MetricCompare("steps", ">=", MetricWeighted("wavg", "steps", "free"))) == ["b"]
    assert keep(MetricCompare(W_avg, ">=", 0)) == ["a", "b", "c"]
    assert filter_by_metrics(pts, None, metric_getter=_synth_getter) == tuple(pts)


def test_weighted_agg_on_walkthrough_d_lmkd():
    """走查 IA：走查 D 2×2 `lmkd_whatif`（4 点）上跨点加权聚合 `wavg` / `wsum`。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) W1 = wavg(reclaimed_file_kb, backpressure_steps) = (800×2 + 800×2) / 4 = 800（wsum = 3 200）
    W1 = MetricWeighted("wavg", "reclaimed_file_kb", "backpressure_steps")
    assert _ids(res.filter_grid(MetricCompare(W1, "==", 800.0)).points) == all_ids
    assert (
        _ids(
            res.filter_grid(
                MetricCompare(MetricWeighted("wsum", "reclaimed_file_kb", "backpressure_steps"), "==", 3_200.0)
            ).points
        )
        == all_ids
    )
    ge = res.filter_grid(MetricCompare("reclaimed_file_kb", ">=", W1))
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[2]), id(pts[3]))
    assert ge.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge.values("reclaimed_file_kb") == [800, 800]
    assert ge.values("backpressure_steps") == [2, 2]
    # reclaimed_file_kb <= avg(…)（700）→ P0 / P1（与 W1 分界对称）
    le_avg = res.filter_grid(MetricCompare("reclaimed_file_kb", "<=", MetricAggregate("avg", "reclaimed_file_kb")))
    assert _ids(le_avg.points) == (id(pts[0]), id(pts[1]))
    assert le_avg.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}

    # 2) W2 = wavg(reclaimed_file_kb, kills) = 600 / 1 = 600
    W2 = MetricWeighted("wavg", "reclaimed_file_kb", "kills")
    assert _ids(res.filter_grid(MetricCompare(W2, "==", 600.0)).points) == all_ids
    assert (
        _ids(res.filter_grid(MetricCompare(MetricWeighted("wsum", "reclaimed_file_kb", "kills"), "==", 600.0)).points)
        == all_ids
    )
    # 3) wsum(kills, kills) = wavg(kills, kills) = 1
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wsum", "kills", "kills"), "==", 1.0)).points) == all_ids
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wavg", "kills", "kills"), "==", 1.0)).points) == all_ids

    # 4) 表达式取值 / 权重：wavg(reclaimed - steps, steps) = 3 192 / 4 = 798（wsum = 3 192）
    diff = MetricBinary("-", "reclaimed_file_kb", "backpressure_steps")
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wavg", diff, "backpressure_steps"), "==", 798.0)).points) == all_ids
    assert (
        _ids(res.filter_grid(MetricCompare(MetricWeighted("wsum", diff, "backpressure_steps"), "==", 3_192.0)).points)
        == all_ids
    )
    plus1 = MetricBinary("+", "backpressure_steps", 1)
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wsum", "kills", plus1), "==", 1.0)).points) == all_ids
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wavg", "kills", plus1), "==", 0.125)).points) == all_ids

    # 5) first_kill_step 的 None：指标名路径跳过整点、表达式 / 权重路径报错
    assert _ids(res.filter_grid(MetricCompare(MetricWeighted("wavg", "first_kill_step", "kills"), "==", 2.0)).points) == all_ids
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricWeighted("wavg", "first_kill_step", "backpressure_steps"), ">=", 0))
        )
        == "加权聚合 'wavg' 的权重之和为 0，无法求加权平均"
    )
    assert (
        _ids(res.filter_grid(MetricCompare(MetricWeighted("wsum", "first_kill_step", "backpressure_steps"), "==", 0.0)).points)
        == all_ids
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricWeighted("wavg", MetricBinary("+", "first_kill_step", 1), "kills"), ">=", 0)
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricWeighted("wavg", "kills", "first_kill_step"), ">=", 0)))
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 6) 描述 / all / any / not / 四种写法等价
    node = MetricCompare("reclaimed_file_kb", ">=", W1)
    assert describe_filter(node) == "reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps)"
    both = res.filter_grid(
        MetricAll((node, MetricCompare("backpressure_steps", ">=", 2)))
    )
    assert _ids(both.points) == (id(pts[2]), id(pts[3]))
    either = res.filter_grid(
        MetricAny((node, MetricCompare("kills", ">=", 1)))
    )
    assert _ids(either.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    negated = res.filter_grid(MetricNot(node))
    assert _ids(negated.points) == (id(pts[0]), id(pts[1]))
    assert (
        describe_filter(MetricNot(node))
        == "非(reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps))"
    )
    assert normalize_filter({"all": [node]}) == MetricAll((node,))
    assert normalize_filter([node]) == node
    assert normalize_filter(MetricNot(MetricNot(node))) == node
    for written in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        got = res.filter_grid(written)
        assert got is not res
        assert _ids(got.points) == (id(pts[2]), id(pts[3]))
        assert got.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}

    # 7) 空结果 / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("reclaimed_file_kb", ">", MetricBinary("*", W1, 2))))
        == "按指标条件 reclaimed_file_kb > (wavg(reclaimed_file_kb, backpressure_steps) * 2) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("reclaimed_file_kb", ">=", MetricWeighted("wavg", "nope", "kills"))
            )
        )
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("kills") == [1, 0, 0, 0]


def test_weighted_agg_on_walkthrough_o_and_p_memcg():
    """走查 IB：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上跨点加权聚合。"""
    # ---- 走查 O ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert og.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)
    THR = "group.bg.throttled_steps"

    # 1) W_o = wavg(group.bg.swapped_kb, group.bg.throttled_steps) = (900×1 + 600×0) / 6 = 150
    W_o = MetricWeighted("wavg", "group.bg.swapped_kb", THR)
    assert _ids(og.filter_grid(MetricCompare(W_o, "==", 150.0)).points) == all_o
    ge = og.filter_grid(MetricCompare("group.bg.swapped_kb", ">=", W_o))
    assert isinstance(ge, MemcgWhatIfResult) and ge is not og
    assert _ids(ge.points) == (id(opt[3]), id(opt[5]))
    assert ge.values("group.bg.swapped_kb") == [900, 600]
    le = og.filter_grid(MetricCompare("group.bg.swapped_kb", "<=", W_o))
    assert _ids(le.points) == (id(opt[0]), id(opt[1]), id(opt[2]), id(opt[4]))

    # 2) W_f = wavg(free_kb, group.bg.throttled_steps) = 17 850 / 6 = 2 975
    W_f = MetricWeighted("wavg", "free_kb", THR)
    assert _ids(og.filter_grid(MetricCompare(W_f, "==", 2_975.0)).points) == all_o
    ge_f = og.filter_grid(MetricCompare("free_kb", ">=", W_f))
    assert _ids(ge_f.points) == (id(opt[3]), id(opt[5]))
    assert ge_f.values("free_kb") == [3_350, 3_200]
    le_f = og.filter_grid(MetricCompare("free_kb", "<=", W_f))
    assert _ids(le_f.points) == (id(opt[0]), id(opt[1]), id(opt[2]), id(opt[4]))

    # 3) 表达式权重：wavg(swapped_kb, throttled_steps + 1) = 2 400 / 12 = 200（wsum = 2 400）
    w_plus = MetricBinary("+", THR, 1)
    assert (
        _ids(og.filter_grid(MetricCompare(MetricWeighted("wavg", "group.bg.swapped_kb", w_plus), "==", 200.0)).points)
        == all_o
    )
    assert (
        _ids(og.filter_grid(MetricCompare(MetricWeighted("wsum", "group.bg.swapped_kb", w_plus), "==", 2_400.0)).points)
        == all_o
    )

    # 4) 空结果 / 未知指标 / 原网格不变
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">", MetricWeighted("wsum", "free_kb", THR))))
        == "按指标条件 free_kb > wsum(free_kb, group.bg.throttled_steps) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">=", MetricWeighted("wavg", "bogus", THR))))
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

    # 1) W_p = wavg(free_kb, oom_kills_total) = (3 450 + 3 475) / 2 = 3 462.5
    W_p = MetricWeighted("wavg", "free_kb", "oom_kills_total")
    assert _ids(pg.filter_grid(MetricCompare(W_p, "==", 3_462.5)).points) == all_p
    ge_p = pg.filter_grid(MetricCompare("free_kb", ">=", W_p))
    assert _ids(ge_p.points) == (id(ppt[3]),)
    lt_p = pg.filter_grid(MetricCompare("free_kb", "<", W_p))
    assert _ids(lt_p.points) == (id(ppt[0]), id(ppt[1]), id(ppt[2]), id(ppt[4]), id(ppt[5]))

    # 2) 常量权重：wavg(free_kb, 1) = 20 175 / 6 = 3 362.5；wsum(free_kb, 2) = 40 350
    assert _ids(pg.filter_grid(MetricCompare(MetricWeighted("wavg", "free_kb", 1), "==", 3_362.5)).points) == all_p
    assert (
        _ids(pg.filter_grid(MetricCompare(MetricWeighted("wsum", "free_kb", 2), "==", 40_350.0)).points)
        == all_p
    )

    # 3) first_oom_kill_step：指标名路径跳过 None → wavg(…, oom_kills_total) = 6 / 2 = 3；count 仍数 2
    assert (
        _ids(
            pg.filter_grid(
                MetricCompare(MetricWeighted("wavg", "first_oom_kill_step", "oom_kills_total"), "==", 3.0)
            ).points
        )
        == all_p
    )
    assert (
        _ids(
            pg.filter_grid(
                MetricCompare(MetricWeighted("wsum", "first_oom_kill_step", "oom_kills_total"), "==", 6.0)
            ).points
        )
        == all_p
    )
    assert _ids(pg.filter_grid(MetricCompare(MetricAggregate("count", "first_oom_kill_step"), "==", 2)).points) == all_p
    assert (
        _val_err(
            lambda: pg.filter_grid(
                MetricCompare(
                    MetricWeighted("wavg", MetricBinary("+", "first_oom_kill_step", 1), "oom_kills_total"), ">=", 0
                )
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_weighted_agg_on_cost_benefit_reports():
    """走查 IC：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上跨点加权聚合。"""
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

    # 1) W_g = wavg(peak_some, backpressure_steps) = (23×2 + 26×2 + 30 + 33) / 6 = 161 / 6
    W_g = MetricWeighted("wavg", "peak_some", "backpressure_steps")
    assert _ids(cb.filter_grid(MetricCompare(W_g, "==", 161 / 6)).rows) == all_cb
    ge = cb.filter_grid(MetricCompare("peak_some", ">=", W_g))
    assert isinstance(ge, CostBenefitReport) and ge is not cb
    assert _ids(ge.rows) == (id(r2), id(r3))
    assert _ids(ge.grid.points) == (id(g2), id(g3))
    assert ge.some_thresholds == (20.0,)
    assert ge.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ge.rows] == [30.0, 33.0]

    # 2) W_c = wavg(peak_some, compress_ms) = 672 / 24 = 28（wsum = 672）
    W_c = MetricWeighted("wavg", "peak_some", "compress_ms")
    assert _ids(cb.filter_grid(MetricCompare(W_c, "==", 28.0)).rows) == all_cb
    assert (
        _ids(cb.filter_grid(MetricCompare(MetricWeighted("wsum", "peak_some", "compress_ms"), "==", 672.0)).rows)
        == all_cb
    )
    # 3) 表达式取值：wavg(peak_some * 2, compress_ms) = 1 344 / 24 = 56（wsum = 1 344）
    twice = MetricBinary("*", "peak_some", 2)
    assert _ids(cb.filter_grid(MetricCompare(MetricWeighted("wavg", twice, "compress_ms"), "==", 56.0)).rows) == all_cb
    assert (
        _ids(cb.filter_grid(MetricCompare(MetricWeighted("wsum", twice, "compress_ms"), "==", 1_344.0)).rows)
        == all_cb
    )

    # 4) 负权重 / 非数值 / 未知指标 / 空结果 / 原报告不变
    neg = MetricBinary("-", "backpressure_steps", 2)
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricWeighted("wavg", "peak_some", neg))))
        == "加权聚合 'wavg' 的权重不能为负，得到 -1.0"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("peak_some", ">=", MetricWeighted("wavg", "zram_compress_order", "compress_ms"))
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("peak_some", ">=", MetricWeighted("wavg", "bogus", "compress_ms"))
            )
        )
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("peak_some", ">", MetricWeighted("wsum", "peak_some", "compress_ms"))
            )
        )
        == "按指标条件 peak_some > wsum(peak_some, compress_ms) 过滤后没有任何行（当前报告共 4 行）"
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
    # W_Q = wavg(total_reclaimed_kb, compress_ms) = (1 100×4.5 + 800×3.0) / 7.5 = 7 350 / 7.5 = 980
    Q_w = MetricWeighted("wavg", "total_reclaimed_kb", "compress_ms")
    assert _ids(mq.filter_grid(MetricCompare(Q_w, "==", 980.0)).rows) == all_q
    assert (
        _ids(
            mq.filter_grid(
                MetricCompare(MetricWeighted("wsum", "total_reclaimed_kb", "compress_ms"), "==", 7_350.0)
            ).rows
        )
        == all_q
    )
    ge_q = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">=", Q_w))
    assert isinstance(ge_q, MemcgCostBenefitReport) and ge_q is not mq
    assert _ids(ge_q.rows) == (id(R[6]), id(R[7]))
    assert _ids(ge_q.grid.points) == (id(GP[6]), id(GP[7]))
    assert ge_q.high_kb == (1_000,)
    assert ge_q.zram_limit_kb == (1_000,)
    assert ge_q.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in ge_q.rows] == [1_100, 1_100]
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">", MetricWeighted("wsum", "total_reclaimed_kb", "compress_ms"))
            )
        )
        == "按指标条件 total_reclaimed_kb > wsum(total_reclaimed_kb, compress_ms) "
        "过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">=", MetricWeighted("wavg", "compress_ms", "bogus"))
            )
        )
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)


def test_weighted_agg_on_global_whatif_and_report():
    """走查 ID：整机联动 CP 2×2 网格与 DI 3 行报告（含 criteria 子集、链式子报告）上跨点加权聚合。"""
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

    # 1) W_b = wavg(lmkd_blocked_steps, lmkd_kills) = (0×2 + 2×2 + 3 + 3) / 6 = 10 / 6 = 5/3
    W_b = MetricWeighted("wavg", "lmkd_blocked_steps", "lmkd_kills")
    assert _ids(res.filter_grid(MetricCompare(W_b, "==", 5 / 3)).points) == all_ids
    ge_b = res.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", W_b))
    assert isinstance(ge_b, MemcgGlobalWhatIfResult) and ge_b is not res
    assert _ids(ge_b.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge_b.axis_names == res.axis_names
    assert ge_b.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge_b) == [(800, 1000), (850, 0), (850, 1000)]
    assert ge_b.values("lmkd_blocked_steps") == [2, 3, 3]

    # 2) W_k = wavg(lmkd_kills, lmkd_blocked_steps) = (2×2 + 1×3 + 1×3) / 8 = 10 / 8 = 1.25
    W_k = MetricWeighted("wavg", "lmkd_kills", "lmkd_blocked_steps")
    assert _ids(res.filter_grid(MetricCompare(W_k, "==", 1.25)).points) == all_ids
    ge_k = res.filter_grid(MetricCompare("lmkd_kills", ">=", W_k))
    assert _ids(ge_k.points) == (id(pts[0]), id(pts[1]))
    assert ge_k.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge_k) == [(800, 0), (800, 1000)]

    # 3) first_under_min_step：指标名路径跳过 None → wavg(…, lmkd_kills) = (1×2 + 1 + 1) / 4 = 1
    assert (
        _ids(res.filter_grid(MetricCompare(MetricWeighted("wavg", "first_under_min_step", "lmkd_kills"), "==", 1.0)).points)
        == all_ids
    )

    # 4) criteria 子集 {TIMEOUT: 1000}：K [2, 1] / B [2, 3] → wavg(lmkd_kills, lmkd_blocked_steps) = (2×2 + 1×3) / 5 = 7/5 = 1.4
    sub = res.filter_grid(MetricCompare("lmkd_kills", ">=", W_k), criteria={TIMEOUT: 1000})
    assert _ids(sub.points) == (id(pts[1]),)
    assert sub.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(800, 1000)]
    assert sub.values("lmkd_kills") == [2]

    # 5) 空结果 / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", MetricWeighted("wsum", "lmkd_blocked_steps", "lmkd_kills"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > wsum(lmkd_blocked_steps, lmkd_kills) "
        "过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", MetricWeighted("wavg", "lmkd_kills", "no_such_metric"))
            )
        )
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    R = rep.rows
    GP = rep.grid.points
    all_rows = (id(R[0]), id(R[1]), id(R[2]))

    # 1) wavg(lmkd_blocked_steps, lmkd_kills) = (0×2 + 2×2 + 3×1) / 5 = 7 / 5 = 1.4
    W_rep = MetricWeighted("wavg", "lmkd_blocked_steps", "lmkd_kills")
    assert _ids(rep.filter_grid(MetricCompare(W_rep, "==", 1.4)).rows) == all_rows
    ge_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", W_rep))
    assert isinstance(ge_rep, MemcgGlobalCostBenefitReport) and ge_rep is not rep
    assert len(ge_rep) == 2
    assert _ids(ge_rep.rows) == (id(R[1]), id(R[2]))
    assert _ids(ge_rep.grid.points) == (id(GP[1]), id(GP[2]))
    assert ge_rep.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert ge_rep.low_kb == (500,)
    assert ge_rep.protect_low == (True,)
    assert ge_rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in ge_rep.rows] == [2, 3]

    # 2) 链式：子报告（kills [2, 1] / blocked [2, 3]）上 wavg(lmkd_kills, lmkd_blocked_steps) = (2×2 + 1×3) / 5 = 7 / 5 = 1.4 → 只留行 1
    chained = ge_rep.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricWeighted("wavg", "lmkd_kills", "lmkd_blocked_steps"))
    )
    assert chained is not ge_rep
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[1]),)
    assert _ids(chained.grid.points) == (id(GP[1]),)
    assert chained.lmkd_kill_timeout_ms == (1_000,)
    # 单行子报告（kills 2 / blocked 2）：wavg = 4 / 2 = 2 → 2 >= 2 仍留行 1
    chained_one = chained.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricWeighted("wavg", "lmkd_kills", "lmkd_blocked_steps"))
    )
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[1]),)
    assert chained_one.lmkd_kill_timeout_ms == (1_000,)
    assert (
        _val_err(
            lambda: ge_rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", MetricWeighted("wsum", "lmkd_blocked_steps", "lmkd_kills"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > wsum(lmkd_blocked_steps, lmkd_kills) "
        "过滤后没有任何行（当前子报告共 2 行）"
    )

    # 3) 空结果 / 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", MetricWeighted("wsum", "lmkd_blocked_steps", "lmkd_kills"))
            )
        )
        == "按指标条件 lmkd_blocked_steps > wsum(lmkd_blocked_steps, lmkd_kills) "
        "过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">=", MetricWeighted("wavg", "lmkd_blocked_steps", "bogus"))
            )
        )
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
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]

