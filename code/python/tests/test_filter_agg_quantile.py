"""过滤表达式跨点聚合的新口径：中位数 `median` / 90 分位 `p90` / 总体标准差 `std`（7.51；knowledge/04 第 4.36 节）。

7.49 给过滤表达式加了跨点聚合子表达式 `MetricAggregate(name, metric)`，但 `FILTER_AGG_FUNCS` 只有
`("min", "max", "sum", "avg", "count")` 五个整表口径（中位数 / 分位 / 标准差写不出），7.49 / 7.50 报告 §6 遗留
都挂着「聚合只有 5 个整表口径（无分位 / 中位数 / 按轴分组聚合 / 加权）」。7.51 在 `memcg_global_filter` 追加三个口径：

- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std")`（顺序即报错可选列表；
  未知函数名文案的可选列表演进为八个，旧测试拿 `'median'` 当未知示例的断言同步改成 `'mode'`）；
- `median`（中位数）：候选点数值升序排序（不改原序），奇数个取正中 `ordered[n // 2]`，偶数个取
  `(ordered[n // 2 - 1] + ordered[n // 2]) / 2.0`，恒返回 `float`；
- `p90`（90 分位，最近秩 nearest-rank）：升序排序后取第 `rank = (90 * n + 99) // 100`（整数运算 =
  `ceil(90 * n / 100)`，避免 `0.9 * n` 的浮点误差）个（1 起计，下标 `rank - 1`）；`n <= 10` 时 `rank == n`
  即等于最大值（4 点网格 `p90 == max`、10 点取第 9 小、12 点取第 11 小）；
- `std`（总体标准差）：`mean = total / n`、`math.sqrt(sum((x - mean) ** 2 for x in numbers) / n)`（按候选点顺序
  两趟累加，`n == 1` 为 `0.0`）；
- 三者沿用 `min / max / sum / avg` 的取值口径：跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、一个数值都没有报
  `聚合函数 'median' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（函数名用节点自身 `name`）；`count` 仍只数
  非 `None` 点数（空集 `0.0`）；构造期校验顺序 / 字段 / `==` / `hash` / 描述 `名(指标)` / 归一 / 六个 `filter_grid`
  一行不改；无求值上下文仍报 `聚合函数 median(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`。

走查 HJ ~ HN：
- HJ 纯层：`FILTER_AGG_FUNCS` 八元组与六个模块导出同一 `MetricAggregate` / `median`·`p90`·`std` 构造与嵌套；
  未知函数名新文案（`'mode'` / `'P90'` / `'Median'` / `None` / `['p90']`）；直接当条件被拒（`聚合节点 median(kills) ...`）；
  9 条描述（`median(kills) >= 0`、`kills >= p90(total_reclaimed_kb)`、`free_kb <= std(free_kb)`、
  `(kills - median(kills)) >= 1`、`kills >= (median(kills) + 1)`、`peak_some >= (avg(peak_some) + std(peak_some))`、
  `compress_ms >= (avg(compress_ms) + (2.5 * std(compress_ms)))`、`kills > median(kills) 且 free <= std(free)`、
  `非(kills > p90(kills))`、`clamp(kills, 0, median(kills)) == 1`）；8 点统计数据集 `v = [2, 4, 4, 4, 5, 5, 7, 9]`
  （avg 5.0 / median 4.5 / p90 9.0 / std 2.0 / min 2.0 / max 9.0 / sum 40.0 / count 8.0）；中位数奇偶 / 负值 / 单点 /
  重复值 / 跳过 `None`；`p90` 最近秩 `n = 1 ~ 12` 期望 `[1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]` 与逆序一致；
  `std` 单点 0.0 / 全等 0.0 / `[1, 2, 3, 4] == math.sqrt(1.25)`；`compute_aggregates` 收集顺序与去重、无聚合不遍历
  `points`、空候选集 `count → 0.0` 与 `median` 报 `共 0 个点`、无上下文报错；报错（`nil` / `flag` / `text` / `nan` /
  `bogus` 各三个口径）；`filter_by_metrics` 合成 3 点 `a(kills 4, steps 2, free 10, ...)` / `b(0, 5, 3)` / `c(2.5, 2, 5)`
  上的 7 条聚合过滤与 `MetricAll` 组合；原表 3 点不变；
- HK 走查 D 2×2 `lmkd_whatif`（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、
  `backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`）——`reclaimed_file_kb > median` → P2 / P3、
  `>= p90` → P2 / P3、`<= avg - std`（700 − 100 = 600）→ P0 / P1、`kills > median(kills)` → 仅 P0、
  `backpressure_steps >= p90` → P2 / P3、`std(backpressure_steps) == 1` → 全 4 点、四种写法等价、空结果文案
  （`p90(kills) > 9`）、`first_kill_step` 的 `None` 报错、未知指标 / `[]` / 原网格不变；
- HL 走查 O 6 点与走查 P 6 点 `memcg_whatif`：O `group.bg.throttled_steps > median` → O2 / O3 / O4、`>= p90` → O2、
  `free_kb >= median` → O2 ~ O5、`group.bg.swapped_kb > median` → O3 / O5、空结果 `p90(group.bg.throttled_steps) > 9`
  与未知指标；P `oom_kills_total >= median` → 全 6 点、`> median` → P2 / P3、`free_kb >= p90` → P3、
  `free_kb <= median - 100` → P0 / P4、`first_oom_kill_step` 的 `None` 报错、空结果 `std(oom_kills_total) > 1`；
- HM 走查 G 4 行 `cost_benefit.CostBenefitReport`（`peak_some [23.0, 26.0, 30.0, 33.0]`、`backpressure_steps [2, 2, 1, 1]`、
  `compress_ms` 全 6.0）与走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport`（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、
  `total_reclaimed_kb`、`free_floor_kb`）：CB `peak_some > median` → C / D、`>= avg + std` → 仅 D、`>= p90` → D、
  `backpressure_steps >= median` → A / B、`compress_ms == median` → 全留、空结果 `median(peak_some) > 99`、
  `zram_compress_order` 非数值、未知指标、旧写法、原报告不变；Q `total_reclaimed_kb > median` → 行 6 / 7 / 10 / 11、
  `>= p90` → 行 6 / 7、`free_floor_kb <= median - 100` → 行 0 ~ 3、`compress_ms >= median` → 全 12 行、
  `compress_ms > median` → 行 7 / 11、`compress_ms >= avg + 2.5 * std` → 仅行 7、空结果、未知指标、原报告不变；
- HN 整机联动两层：what-if CP 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、
  `first_under_min_step [None, 1, 1, 1]`）——`lmkd_kills > median` → 前两点、`lmkd_blocked_steps >= p90` → 后两点、
  `lmkd_kills <= avg - std` → 后两点、`std(lmkd_blocked_steps) >= 1.2` → 全 4 点、criteria 子集重算 median → 仅
  (800, 1000)、空结果 `p90(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错、未知指标、原网格不变；
  代价-收益报告 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`）——`lmkd_kills >= median` → 行 0 / 1、
  `lmkd_blocked_steps > median` → 行 2、链式 `lmkd_kills >= median` → 行 2 仍在、`lmkd_blocked_steps >= p90` → 行 2、
  `lmkd_kills >= avg - std` → 行 0 / 1、空结果（原报告 3 行 / 子报告 1 行）、未知指标 / `first_under_min_step` / `[]`、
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
    MetricAggregate,
    MetricAll,
    MetricAny,
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricNot,
    MetricWhere,
    _arith_value,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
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
MEDIAN_KILLS_3 = 2.5  # 合成 3 点 kills [4, 0, 2.5] 排序后 [0, 2.5, 4] 的中位数
P90_KILLS_3 = 4.0  # n = 3 → rank = (270 + 99) // 100 = 3 → 最大值
MEDIAN_FREE_3 = 5.0  # free [10, 3, 5] 排序后 [3, 5, 10]


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _ids(points) -> tuple:
    return tuple(id(p) for p in points)


# ---------------------------------------------------------------------------
# 真实网格 / 报告夹具（与 test_filter_modpow / test_filter_agg 同口径）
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
# 合成点表（合成 3 点表同 test_filter_modpow；统计 8 点表 / 通用 n 点表）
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


def test_quantile_agg_pure_layer():
    """走查 HJ：`median` / `p90` / `std` 的构造、聚合求值、归一、描述与过滤纯层行为。"""
    # 1) 常量与六个模块导出同一对象
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    assert FILTER_FUNC_NAMES == ("abs", "round", "floor", "ceil", "sqrt", "min", "max", "clamp")
    assert FILTER_ARITH_OPS == ("+", "-", "*", "/", "//", "%", "**")
    assert FILTER_OPS == ("==", "!=", "<", "<=", ">", ">=")
    assert mgf.FILTER_AGG_FUNCS is FILTER_AGG_FUNCS
    for mod in (
        lmkd_whatif_mod,
        memcg_whatif_mod,
        cost_benefit_mod,
        memcg_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_global_cost_benefit_mod,
    ):
        assert mod.MetricAggregate is MetricAggregate
        assert mod.MetricBinary is MetricBinary
        assert mod.MetricCall is MetricCall
        assert mod.MetricCompare is MetricCompare
        assert mod.MetricWhere is MetricWhere
        assert mod.MetricNot is MetricNot
        assert mod.MetricAll is MetricAll
    assert mgf.MetricAggregate is MetricAggregate

    # 2) 新函数的构造 / 字段 / eq / hash / repr / 嵌套
    for name in ("median", "p90", "std"):
        node = MetricAggregate(name, "kills")
        assert (node.name, node.metric) == (name, "kills")
        assert hash(node) == hash(MetricAggregate(name, "kills"))
        assert node == MetricAggregate(name, "kills")
        assert node != MetricAggregate(name, "free")
        assert repr(node) == f"MetricAggregate(name='{name}', metric='kills')"
    med = MetricAggregate("median", "kills")
    assert med != MetricAggregate("avg", "kills")
    assert len({med, MetricAggregate("median", "kills"), MetricAggregate("p90", "kills")}) == 2
    diff = MetricBinary("-", "kills", MetricAggregate("median", "kills"))
    assert diff.right == MetricAggregate("median", "kills")
    call = MetricCall("clamp", "kills", 0, MetricAggregate("median", "kills"))
    assert call.args == ("kills", 0, MetricAggregate("median", "kills"))
    cmp_node = MetricCompare(MetricAggregate("p90", "total_reclaimed_kb"), ">=", MetricAggregate("std", "free_kb"))
    assert cmp_node.left == MetricAggregate("p90", "total_reclaimed_kb")
    assert cmp_node.right == MetricAggregate("std", "free_kb")

    # 3) 构造校验与报错文案（先聚合函数名、再指标名）
    unknown_tail = f"（可选: {AGG_OPTIONS}）"
    assert _val_err(lambda: MetricAggregate("mode", "kills")) == f"未知聚合函数 'mode'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("mode", "")) == f"未知聚合函数 'mode'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("P90", "kills")) == f"未知聚合函数 'P90'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("Median", "kills")) == f"未知聚合函数 'Median'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("p99", "kills")) == f"未知聚合函数 'p99'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("median ", "kills")) == f"未知聚合函数 'median '{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(None, "kills")) == f"未知聚合函数 None{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(["p90"], "kills")) == f"未知聚合函数 ['p90']{unknown_tail}"
    for name in ("median", "p90", "std"):
        assert (
            _val_err(lambda n=name: MetricAggregate(n, ""))
            == "聚合函数的指标名必须是非空字符串，得到 ''"
        )
        assert (
            _val_err(lambda n=name: MetricAggregate(n, None))
            == "聚合函数的指标名必须是非空字符串，得到 None"
        )
        assert (
            _val_err(lambda n=name: MetricAggregate(n, 5))
            == "聚合函数的指标名必须是非空字符串，得到 5"
        )
        assert (
            _val_err(lambda n=name: MetricAggregate(n, ["kills"]))
            == "聚合函数的指标名必须是非空字符串，得到 ['kills']"
        )

    # 4) normalize_filter / check_filter_expr：三节点作为算术操作数放行、直接当条件被拒
    node = MetricCompare("kills", ">=", MetricAggregate("median", "kills"))
    assert normalize_filter(node) is node
    assert check_filter_expr(node) is node
    assert normalize_filter([node, node]) == MetricAll((node, node))
    assert normalize_filter({"any": [node, MetricCompare("free", "<=", MetricAggregate("std", "free"))]}) == MetricAny(
        (node, MetricCompare("free", "<=", MetricAggregate("std", "free")))
    )
    assert normalize_filter(MetricNot(MetricNot(node))) == node
    for name in ("median", "p90", "std"):
        msg = f"聚合节点 {name}(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
        agg = MetricAggregate(name, "kills")
        assert _val_err(lambda a=agg: normalize_filter(a)) == msg
        assert _val_err(lambda a=agg: check_filter_expr(a)) == msg
        assert _val_err(lambda a=agg: MetricAll((a,))) == msg
        assert _val_err(lambda a=agg: normalize_filter({"all": [a]})) == msg
        assert _val_err(lambda a=agg: normalize_filter({"not": a})) == msg
        assert _val_err(
            lambda a=agg: normalize_filter([MetricCompare("kills", ">=", 1), a])
        ) == msg
    # 旧契约不变（空条件由 describe_filter 输出全角空标记）
    assert describe_filter([]) == "（空）"

    # 5) describe_filter / _describe_arith
    assert (
        describe_filter(MetricCompare(MetricAggregate("median", "kills"), ">=", 0))
        == "median(kills) >= 0"
    )
    assert (
        describe_filter(MetricCompare("kills", ">=", MetricAggregate("p90", "total_reclaimed_kb")))
        == "kills >= p90(total_reclaimed_kb)"
    )
    assert (
        describe_filter(MetricCompare("free_kb", "<=", MetricAggregate("std", "free_kb")))
        == "free_kb <= std(free_kb)"
    )
    assert (
        describe_filter(MetricCompare(MetricBinary("-", "kills", MetricAggregate("median", "kills")), ">=", 1))
        == "(kills - median(kills)) >= 1"
    )
    assert (
        describe_filter(MetricCompare("kills", ">=", MetricBinary("+", MetricAggregate("median", "kills"), 1)))
        == "kills >= (median(kills) + 1)"
    )
    assert (
        describe_filter(
            MetricCompare(
                "peak_some",
                ">=",
                MetricBinary("+", MetricAggregate("avg", "peak_some"), MetricAggregate("std", "peak_some")),
            )
        )
        == "peak_some >= (avg(peak_some) + std(peak_some))"
    )
    assert (
        describe_filter(
            MetricCompare(
                "compress_ms",
                ">=",
                MetricBinary(
                    "+",
                    MetricAggregate("avg", "compress_ms"),
                    MetricBinary("*", 2.5, MetricAggregate("std", "compress_ms")),
                ),
            )
        )
        == "compress_ms >= (avg(compress_ms) + (2.5 * std(compress_ms)))"
    )
    assert (
        describe_filter(
            MetricAll(
                [
                    MetricCompare("kills", ">", MetricAggregate("median", "kills")),
                    MetricCompare("free", "<=", MetricAggregate("std", "free")),
                ]
            )
        )
        == "kills > median(kills) 且 free <= std(free)"
    )
    assert (
        describe_filter(MetricNot(MetricCompare("kills", ">", MetricAggregate("p90", "kills"))))
        == "非(kills > p90(kills))"
    )
    assert (
        describe_filter(
            MetricCompare(MetricCall("clamp", "kills", 0, MetricAggregate("median", "kills")), "==", 1)
        )
        == "clamp(kills, 0, median(kills)) == 1"
    )

    # 6) 统计 8 点表 v = [2, 4, 4, 4, 5, 5, 7, 9]：均值 5 / 中位 4.5 / p90 9 / 总体标准差 2
    pts8 = _stat_points([2, 4, 4, 4, 5, 5, 7, 9])
    assert _agg("avg", pts8) == 5.0
    assert _agg("min", pts8) == 2.0
    assert _agg("max", pts8) == 9.0
    assert _agg("sum", pts8) == 40.0
    assert _agg("count", pts8) == 8.0
    assert _agg("median", pts8) == 4.5
    assert _agg("p90", pts8) == 9.0
    assert _agg("std", pts8) == 2.0

    # 7) 中位数：偶数取中间两数平均 / 奇数取正中 / 负值 / 单点 / 重复值 / 跳过 None
    assert _agg("median", _stat_points([1, 2, 3, 4])) == 2.5
    assert _agg("median", _stat_points([4, 3, 2, 1])) == 2.5
    assert _agg("median", _stat_points([1, 2, 3])) == 2.0
    assert _agg("median", _stat_points([-5, 1])) == -2.0
    assert _agg("median", _stat_points([7])) == 7.0
    assert _agg("median", _stat_points([1, 2, 2, 3])) == 2.0
    with_none = _stat_points([None, 1, None, 3])
    assert _agg("median", with_none) == 2.0
    assert _agg("p90", with_none) == 3.0
    assert _agg("std", with_none) == 1.0
    assert _agg("count", with_none) == 2.0

    # 8) p90 最近秩：n = 1 ~ 12 期望 [1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]；逆序 / 重复值不变
    p90_expected = [1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]
    for n, expected in enumerate(p90_expected, start=1):
        pts = _stat_points(list(range(1, n + 1)))
        assert _agg("p90", pts) == float(expected), f"n={n}"
        assert _agg("p90", _stat_points(list(range(n, 0, -1)))) == float(expected), f"rev n={n}"
    # n = 10 → 第 9 小（9.0）；n = 12 → 第 11 小（11.0）；n = 4 → 最大（4.0）
    assert _agg("p90", _stat_points(list(range(1, 11)))) == 9.0
    assert _agg("p90", _stat_points(list(range(1, 13)))) == 11.0
    assert _agg("p90", _stat_points([2, 2, 2, 9])) == 9.0

    # 9) 总体标准差：单点 0.0 / 全等 0.0 / [1, 2, 3, 4] = sqrt(1.25) / 3 点表与手算一致
    assert _agg("std", _stat_points([7])) == 0.0
    assert _agg("std", _stat_points([3, 3, 3])) == 0.0
    assert _agg("std", _stat_points([4, 3, 2, 1])) == math.sqrt(1.25)
    mean3 = (4 + 0 + 2.5) / 3
    expected_std3 = math.sqrt(((4 - mean3) ** 2 + (0 - mean3) ** 2 + (2.5 - mean3) ** 2) / 3)
    assert math.isclose(_agg("std", _stat_points([4, 0, 2.5])), expected_std3, rel_tol=1e-12)

    # 10) compute_aggregates：收集顺序（先左后右首次出现）、去重、无聚合不遍历 points、空候选集
    multi = MetricAll(
        [
            MetricCompare("v", ">=", MetricAggregate("median", "v")),
            MetricCompare("v", "<=", MetricAggregate("std", "v")),
            MetricCompare("v", ">=", MetricAggregate("median", "v")),
            MetricCompare("v", ">", MetricAggregate("p90", "v")),
        ]
    )
    got = compute_aggregates(multi, pts8, metric_getter=_synth_getter)
    assert list(got) == [
        MetricAggregate("median", "v"),
        MetricAggregate("std", "v"),
        MetricAggregate("p90", "v"),
    ]
    assert got[MetricAggregate("median", "v")] == 4.5
    assert got[MetricAggregate("std", "v")] == 2.0
    assert got[MetricAggregate("p90", "v")] == 9.0

    def _boom():
        raise AssertionError("无聚合时不应遍历 points")
        yield  # pragma: no cover

    assert compute_aggregates(MetricCompare("v", ">=", 1), _boom(), metric_getter=_synth_getter) == {}
    assert compute_aggregates(None, _boom(), metric_getter=_synth_getter) == {}
    assert compute_aggregates([], _boom(), metric_getter=_synth_getter) == {}
    empty_count = compute_aggregates(
        MetricCompare(MetricAggregate("count", "v"), ">=", 0), [], metric_getter=_synth_getter
    )
    assert empty_count == {MetricAggregate("count", "v"): 0.0}
    for name in ("median", "p90", "std"):
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "v"), ">=", 0), [], metric_getter=_synth_getter
                )
            )
            == f"聚合函数 {name!r} 的指标 'v' 在候选点集里没有任何数值（共 0 个点）"
        )

    # 11) 报错：nil（三口径各自文案）/ flag bool / text 非数值 / nan NaN / bogus 未知指标 / 无上下文
    pts3 = _arith_points()
    for name in ("median", "p90", "std"):
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "nil"), ">=", 0), pts3, metric_getter=_synth_getter
                )
            )
            == f"聚合函数 {name!r} 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
        )
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "flag"), ">=", 0), pts3, metric_getter=_synth_getter
                )
            )
            == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
        )
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "text"), ">=", 0), pts3, metric_getter=_synth_getter
                )
            )
            == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
        )
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "nan"), ">=", 0), pts3, metric_getter=_synth_getter
                )
            )
            == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
        )
        assert (
            _val_err(
                lambda n=name: compute_aggregates(
                    MetricCompare(MetricAggregate(n, "bogus"), ">=", 0), pts3, metric_getter=_synth_getter
                )
            )
            == "未知指标 'bogus'"
        )
        agg = MetricAggregate(name, "kills")
        assert (
            _val_err(lambda a=agg: _arith_value(a, pts3[0], _synth_getter, None))
            == f"聚合函数 {name}(kills) 需要在候选点集上求值{NO_CONTEXT}"
        )
        assert (
            _val_err(lambda a=agg: _arith_value(a, pts3[0], _synth_getter, {}))
            == f"聚合函数 {name}(kills) 需要在候选点集上求值{NO_CONTEXT}"
        )
    # 带上下文直接取值（不依赖 point）
    ctx = compute_aggregates(
        MetricCompare("kills", ">=", MetricAggregate("median", "kills")), pts3, metric_getter=_synth_getter
    )
    assert _arith_value(MetricAggregate("median", "kills"), pts3[0], _synth_getter, ctx) == MEDIAN_KILLS_3

    # 12) filter_by_metrics：合成 3 点 a(kills 4, steps 2, free 10) / b(0, 5, 3) / c(2.5, 2, 5)
    a, b, c = pts3

    def keep(where):
        return filter_by_metrics(pts3, where, metric_getter=_synth_getter)

    # kills > median(kills)（2.5）→ a（4）；kills >= p90(kills)（4.0）→ a
    assert _ids(keep(MetricCompare("kills", ">", MetricAggregate("median", "kills")))) == (id(a),)
    assert _ids(keep(MetricCompare("kills", ">=", MetricAggregate("p90", "kills")))) == (id(a),)
    # free >= median(free)（5.0）→ a（10）/ c（5）
    assert _ids(keep(MetricCompare("free", ">=", MetricAggregate("median", "free")))) == (id(a), id(c))
    # abs(kills - median(kills)) >= 2.5 → b（|0 - 2.5| = 2.5）
    assert _ids(
        keep(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("median", "kills"))),
                ">=",
                2.5,
            )
        )
    ) == (id(b),)
    # steps > median(steps)（2.0）→ b（5）
    assert _ids(keep(MetricCompare("steps", ">", MetricAggregate("median", "steps")))) == (id(b),)
    # kills <= avg(kills) - std(kills)（2.1667 - 1.6499 ≈ 0.517）→ b（0）
    assert _ids(
        keep(
            MetricCompare(
                "kills",
                "<=",
                MetricBinary("-", MetricAggregate("avg", "kills"), MetricAggregate("std", "kills")),
            )
        )
    ) == (id(b),)
    # MetricAll：kills > median(kills)（> 2.5）且 free >= median(free)（>= 5.0）→ a（c 的 kills 2.5 不满足 > 2.5）
    assert _ids(
        keep(
            MetricAll(
                [
                    MetricCompare("kills", ">", MetricAggregate("median", "kills")),
                    MetricCompare("free", ">=", MetricAggregate("median", "free")),
                ]
            )
        )
    ) == (id(a),)
    # count 口径不变
    assert _ids(keep(MetricCompare(MetricAggregate("count", "text"), "==", 3))) == (id(a), id(b), id(c))
    # 原表 3 点不变
    assert [p.name for p in pts3] == ["a", "b", "c"]
    assert [p.summary["kills"] for p in pts3] == [4, 0, 2.5]


def test_quantile_filter_on_walkthrough_d_lmkd():
    """走查 HK：走查 D 2×2 网格的 `median` / `p90` / `std` 过滤。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) reclaimed_file_kb > median(reclaimed_file_kb)（(600 + 800) / 2 = 700）→ P2 / P3
    above_median = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">", MetricAggregate("median", "reclaimed_file_kb"))
    )
    assert isinstance(above_median, WhatIfResult) and above_median is not res
    assert _ids(above_median.points) == (id(p2), id(p3))
    assert above_median.axis_names == res.axis_names
    assert above_median.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above_median.values("reclaimed_file_kb") == [800, 800]
    assert above_median.values("kills") == [0, 0]

    # 2) reclaimed_file_kb >= p90(reclaimed_file_kb)（n = 4 → rank 4 → 最大值 800）→ P2 / P3
    top_decile = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("p90", "reclaimed_file_kb"))
    )
    assert _ids(top_decile.points) == (id(p2), id(p3))
    assert top_decile.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert top_decile.values("reclaimed_file_kb") == [800, 800]

    # 3) reclaimed_file_kb <= avg - std（700 - 100 = 600）→ P0 / P1
    low_tail = res.filter_grid(
        MetricCompare(
            "reclaimed_file_kb",
            "<=",
            MetricBinary("-", MetricAggregate("avg", "reclaimed_file_kb"), MetricAggregate("std", "reclaimed_file_kb")),
        )
    )
    assert _ids(low_tail.points) == (id(p0), id(p1))
    assert low_tail.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low_tail.values("reclaimed_file_kb") == [600, 600]
    assert low_tail.values("kills") == [1, 0]

    # 4) kills > median(kills)（0.0）→ 仅 P0（kills 1）
    more_kills = res.filter_grid(MetricCompare("kills", ">", MetricAggregate("median", "kills")))
    assert _ids(more_kills.points) == (id(p0),)
    assert more_kills.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert more_kills.values("first_kill_step") == [2]

    # 5) backpressure_steps >= p90(backpressure_steps)（2.0）→ P2 / P3
    heavy_bp = res.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricAggregate("p90", "backpressure_steps"))
    )
    assert _ids(heavy_bp.points) == (id(p2), id(p3))
    assert heavy_bp.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert heavy_bp.values("backpressure_steps") == [2, 2]

    # 6) std(backpressure_steps) == 1（均值 1，方差 1）→ 全 4 点
    one_std = res.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricBinary("+", MetricAggregate("avg", "backpressure_steps"), MetricAggregate("std", "backpressure_steps")))
    )  # bp >= 1 + 1 = 2 → P2 / P3
    assert _ids(one_std.points) == (id(p2), id(p3))
    assert one_std.values("backpressure_steps") == [2, 2]
    all_std = res.filter_grid(MetricCompare(MetricAggregate("std", "backpressure_steps"), "==", 1))
    assert _ids(all_std.points) == (id(p0), id(p1), id(p2), id(p3))
    assert all_std.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 7) 四种写法等价：直接节点 / {"all": [node]} / [node] / 双重取反 → 全 4 点（kills >= 0.0）
    node = MetricCompare("kills", ">=", MetricAggregate("median", "kills"))
    variants = [
        res.filter_grid(node),
        res.filter_grid({"all": [node]}),
        res.filter_grid([node]),
        res.filter_grid(MetricNot(MetricNot(node))),
    ]
    for got in variants:
        assert got is not res
        assert _ids(got.points) == (id(p0), id(p1), id(p2), id(p3))
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
        assert got.values("kills") == [1, 0, 0, 0]

    # 8) 空结果文案：p90(kills) > 9
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricAggregate("p90", "kills"), ">", 9))
        )
        == "按指标条件 p90(kills) > 9 过滤后没有任何点（当前网格共 4 个点）"
    )
    # 9) first_kill_step 在 P1 为 None：median(first_kill_step) 跳过 None（只剩 2.0），但逐点比较在 P1 报 None
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_kill_step", ">=", MetricAggregate("median", "kills"))
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 10) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("median", "nope"))
            )
        )
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == (id(p0), id(p1), id(p2), id(p3))
    assert res.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]


def test_quantile_filter_on_walkthrough_o_and_p_memcg():
    """走查 HL：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的 `median` / `p90` / `std` 过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) throttled_steps > median（排序 [0,0,0,1,2,3] → 中位数 (0 + 1) / 2 = 0.5）→ O2（3）/ O3（1）/ O4（2）
    throttled = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("median", "group.bg.throttled_steps"))
    )
    assert isinstance(throttled, MemcgWhatIfResult) and throttled is not res
    assert _ids(throttled.points) == (id(o2), id(o3), id(o4))
    assert throttled.axis_names == res.axis_names
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert throttled.values("group.bg.throttled_steps") == [3, 1, 2]
    assert throttled.values("group.bg.swapped_kb") == [0, 900, 0]

    # 2) throttled_steps >= p90（n = 6 → rank (540 + 99) // 100 = 6 → 最大值 3）→ 仅 O2
    throttled_p90 = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">=", MetricAggregate("p90", "group.bg.throttled_steps"))
    )
    assert _ids(throttled_p90.points) == (id(o2),)
    assert throttled_p90.axis_values == {BG_HIGH: (1_000,), ZRAM: (0,)}
    assert throttled_p90.values("group.bg.throttled_steps") == [3]

    # 3) free_kb >= median（排序 [2700,2700,2900,2900,3200,3350] → 2900.0）→ O2 / O3 / O4 / O5
    free_high = res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("median", "free_kb")))
    assert _ids(free_high.points) == (id(o2), id(o3), id(o4), id(o5))
    assert free_high.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert free_high.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 4) swapped_kb > median（排序 [0,0,0,0,600,900] → (0 + 0) / 2 = 0.0）→ O3（900）/ O5（600）
    swapped = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">", MetricAggregate("median", "group.bg.swapped_kb"))
    )
    assert _ids(swapped.points) == (id(o3), id(o5))
    assert swapped.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped.values("group.bg.swapped_kb") == [900, 600]

    # 5) free_kb >= median + std（2900 + std(free) ≈ 2900 + 242.24 = 3142.24）→ O3（3350）/ O5（3200）
    spread = res.filter_grid(
        MetricCompare(
            "free_kb", ">=", MetricBinary("+", MetricAggregate("median", "free_kb"), MetricAggregate("std", "free_kb"))
        )
    )
    assert _ids(spread.points) == (id(o3), id(o5))
    assert spread.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert spread.values("free_kb") == [3_350, 3_200]

    # 6) 空结果文案：p90(group.bg.throttled_steps) > 9
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("p90", "group.bg.throttled_steps"), ">", 9)
            )
        )
        == "按指标条件 p90(group.bg.throttled_steps) > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 7) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("median", "bogus")))
        )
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

    # 8) oom_kills_total >= median（排序 [0,0,0,0,1,1] → 0.0）→ 全 6 点
    all_kills = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricAggregate("median", "oom_kills_total"))
    )
    assert isinstance(all_kills, MemcgWhatIfResult) and all_kills is not res_p
    assert _ids(all_kills.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert all_kills.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    # oom_kills_total > median → P2 / P3
    killed = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">", MetricAggregate("median", "oom_kills_total"))
    )
    assert _ids(killed.points) == (id(p2), id(p3))
    assert killed.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert killed.values("first_oom_kill_step") == [3, 3]

    # 9) free_kb >= p90（n = 6 → 最大值 3475）→ 仅 P3
    max_free = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p90", "free_kb")))
    assert _ids(max_free.points) == (id(p3),)
    assert max_free.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert max_free.values("free_kb") == [3_475]

    # 10) free_kb <= median - 100（中位数 (3375 + 3375) / 2 = 3375 → 3275）→ P0 / P4（3250）
    low_free = res_p.filter_grid(
        MetricCompare(
            "free_kb", "<=", MetricBinary("-", MetricAggregate("median", "free_kb"), 100)
        )
    )
    assert _ids(low_free.points) == (id(p0), id(p4))
    assert low_free.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert low_free.values("free_kb") == [3_250, 3_250]
    assert low_free.values("oom_kills_total") == [0, 0]

    # 11) first_oom_kill_step 在 P0 为 None → 报 None 文案
    assert (
        _val_err(
            lambda: res_p.filter_grid(
                MetricCompare("first_oom_kill_step", ">=", MetricAggregate("median", "oom_kills_total"))
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 12) std(oom_kills_total) ≈ 0.4714 > 1 → 空结果文案；未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res_p.filter_grid(MetricCompare(MetricAggregate("std", "oom_kills_total"), ">", 1))
        )
        == "按指标条件 std(oom_kills_total) > 1 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(
            lambda: res_p.filter_grid(MetricCompare("oom_kills_total", ">=", MetricAggregate("median", "bogus")))
        )
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert _val_err(lambda: res_p.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_quantile_filter_on_cost_benefit_reports():
    """走查 HM：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 的 `median` / `p90` / `std` 过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some > median(peak_some)（(26 + 30) / 2 = 28.0）→ C（30）/ D（33）
    above = cb.filter_grid(
        MetricCompare("peak_some", ">", MetricAggregate("median", "peak_some"))
    )
    assert isinstance(above, CostBenefitReport) and above is not cb
    assert _ids(above.rows) == (id(r2), id(r3))
    assert _ids(above.grid.points) == (id(g2), id(g3))
    assert above.some_thresholds == (20.0,)
    assert above.swap_cost_some_per_mb == (0.0, 2.56)
    assert above.grid.axis_values == {SOME: (20.0,), SWAP_COST_CB: (0.0, 2.56)}
    assert [r.peak_some for r in above.rows] == [30.0, 33.0]

    # 2) peak_some >= avg + std（28 + sqrt(14.5) ≈ 31.808）→ 仅 D（33）
    heavy_tail = cb.filter_grid(
        MetricCompare(
            "peak_some",
            ">=",
            MetricBinary("+", MetricAggregate("avg", "peak_some"), MetricAggregate("std", "peak_some")),
        )
    )
    assert _ids(heavy_tail.rows) == (id(r3),)
    assert _ids(heavy_tail.grid.points) == (id(g3),)
    assert heavy_tail.some_thresholds == (20.0,)
    assert heavy_tail.swap_cost_some_per_mb == (2.56,)
    assert heavy_tail.grid.axis_values == {SOME: (20.0,), SWAP_COST_CB: (2.56,)}
    assert [r.peak_some for r in heavy_tail.rows] == [33.0]

    # 3) peak_some >= p90（n = 4 → 最大值 33）→ D
    top = cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("p90", "peak_some")))
    assert _ids(top.rows) == (id(r3),)
    assert top.some_thresholds == (20.0,)
    assert top.swap_cost_some_per_mb == (2.56,)

    # 4) backpressure_steps >= median（排序 [1, 1, 2, 2] → 1.5）→ A / B
    bp = cb.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricAggregate("median", "backpressure_steps"))
    )
    assert _ids(bp.rows) == (id(r0), id(r1))
    assert _ids(bp.grid.points) == (id(g0), id(g1))
    assert bp.some_thresholds == (6.0,)
    assert bp.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.backpressure_steps for r in bp.rows] == [2, 2]

    # 5) compress_ms == median(compress_ms)（6.0）→ 全 4 行
    flat = cb.filter_grid(MetricCompare("compress_ms", "==", MetricAggregate("median", "compress_ms")))
    assert _ids(flat.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert flat.some_thresholds == (6.0, 20.0)
    assert flat.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.compress_ms for r in flat.rows] == [6.0, 6.0, 6.0, 6.0]

    # 6) 空结果文案 / 非数值快照字段 / 未知指标 / 旧写法 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricAggregate("median", "peak_some"), ">", 99)))
        == "按指标条件 median(peak_some) > 99 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("zram_compress_order", "<=", MetricAggregate("median", "peak_some"))
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("std", "bogus"))))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    legacy = cb.filter_grid(("compress_ms", "==", 6.0))
    assert _ids(legacy.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _val_err(lambda: cb.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(cb) == 4
    assert cb.some_thresholds == (6.0, 20.0)
    assert cb.swap_cost_some_per_mb == (0.0, 2.56)
    assert _ids(cb.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))

    # ---- 走查 Q 12 行 ----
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

    # 7) total_reclaimed_kb > median（排序后第 6 / 7 个都是 200 → 200.0）→ 行 6 / 7 / 10 / 11
    above_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricAggregate("median", "total_reclaimed_kb"))
    )
    assert isinstance(above_total, MemcgCostBenefitReport) and above_total is not mq
    assert _ids(above_total.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(above_total.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert above_total.high_kb == (1_000, 1_600)
    assert above_total.zram_limit_kb == (1_000,)
    assert above_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in above_total.rows] == [1_100, 1_100, 800, 800]

    # 8) total_reclaimed_kb >= p90（n = 12 → rank 11 → 第 11 小 1 100）→ 行 6 / 7
    top_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">=", MetricAggregate("p90", "total_reclaimed_kb"))
    )
    assert _ids(top_total.rows) == (id(R[6]), id(R[7]))
    assert top_total.high_kb == (1_000,)
    assert top_total.zram_limit_kb == (1_000,)
    assert top_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in top_total.rows] == [1_100, 1_100]

    # 9) free_floor_kb <= median - 100（中位数 (2900 + 2900) / 2 = 2900 → 2800）→ 行 0 ~ 3
    low_floor = mq.filter_grid(
        MetricCompare(
            "free_floor_kb", "<=", MetricBinary("-", MetricAggregate("median", "free_floor_kb"), 100)
        )
    )
    assert _ids(low_floor.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert low_floor.high_kb == (0,)
    assert low_floor.zram_limit_kb == (0, 1_000)
    assert low_floor.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in low_floor.rows] == [2_700, 2_700, 2_700, 2_700]

    # 10) compress_ms >= median（排序后第 6 / 7 个都是 0.0）→ 全 12 行；> median → 行 7 / 11
    all_ms = mq.filter_grid(MetricCompare("compress_ms", ">=", MetricAggregate("median", "compress_ms")))
    assert _ids(all_ms.rows) == tuple(id(R[i]) for i in range(12))
    assert all_ms.high_kb == (0, 1_000, 1_600)
    assert all_ms.zram_limit_kb == (0, 1_000)
    assert all_ms.compress_ms_per_mb == (0.0, 5.12)
    nonzero_ms = mq.filter_grid(
        MetricCompare("compress_ms", ">", MetricAggregate("median", "compress_ms"))
    )
    assert _ids(nonzero_ms.rows) == (id(R[7]), id(R[11]))
    assert nonzero_ms.high_kb == (1_000, 1_600)
    assert nonzero_ms.zram_limit_kb == (1_000,)
    assert nonzero_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in nonzero_ms.rows] == [4.5, 3.0]

    # 11) compress_ms >= avg + 2.5 * std（0.625 + 2.5 × sqrt(2.046875) ≈ 4.2017）→ 仅行 7（4.5；行 11 的 3.0 不够）
    tail_ms = mq.filter_grid(
        MetricCompare(
            "compress_ms",
            ">=",
            MetricBinary(
                "+",
                MetricAggregate("avg", "compress_ms"),
                MetricBinary("*", 2.5, MetricAggregate("std", "compress_ms")),
            ),
        )
    )
    assert _ids(tail_ms.rows) == (id(R[7]),)
    assert _ids(tail_ms.grid.points) == (id(GP[7]),)
    assert tail_ms.high_kb == (1_000,)
    assert tail_ms.zram_limit_kb == (1_000,)
    assert tail_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in tail_ms.rows] == [4.5]

    # 12) 空结果文案 / 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare(MetricAggregate("median", "compress_ms"), ">", 99)))
        == "按指标条件 median(compress_ms) > 99 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(MetricCompare("total_reclaimed_kb", ">=", MetricAggregate("p90", "group.bg.high_kb")))
        )
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert _val_err(lambda: mq.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(mq) == 12
    assert _ids(mq.rows) == tuple(id(R[i]) for i in range(12))
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_quantile_filter_on_global_whatif_and_report():
    """走查 HN：整机联动 CP 2×2 网格与 DI 3 行报告 —— `median` / `p90` / `std` / criteria 叠加 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills > median（排序 [1, 1, 2, 2] → 1.5）→ 前两点 (800, 0) / (800, 1000)
    kills = res.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("median", "lmkd_kills")))
    assert isinstance(kills, MemcgGlobalWhatIfResult) and kills is not res
    assert _ids(kills.points) == (id(pts[0]), id(pts[1]))
    assert kills.axis_names == res.axis_names
    assert kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(kills) == [(800, 0), (800, 1000)]
    assert kills.values("lmkd_kills") == [2, 2]
    assert kills.values("lmkd_blocked_steps") == [0, 2]

    # 2) lmkd_blocked_steps >= p90（n = 4 → 最大值 3）→ 后两点 (850, 0) / (850, 1000)
    blocked = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p90", "lmkd_blocked_steps"))
    )
    assert _ids(blocked.points) == (id(pts[2]), id(pts[3]))
    assert blocked.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked) == [(850, 0), (850, 1000)]
    assert blocked.values("lmkd_blocked_steps") == [3, 3]
    assert blocked.values("lmkd_kills") == [1, 1]

    # 3) lmkd_kills <= avg - std（1.5 - 0.5 = 1.0）→ 后两点
    low_kills = res.filter_grid(
        MetricCompare(
            "lmkd_kills",
            "<=",
            MetricBinary("-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std", "lmkd_kills")),
        )
    )
    assert _ids(low_kills.points) == (id(pts[2]), id(pts[3]))
    assert low_kills.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert low_kills.values("lmkd_kills") == [1, 1]

    # 4) std(lmkd_blocked_steps)（[0, 2, 3, 3] → 均值 2，方差 1.5，≈ 1.2247）>= 1.2 → 全 4 点
    spread = res.filter_grid(
        MetricCompare(MetricAggregate("std", "lmkd_blocked_steps"), ">=", 1.2)
    )
    assert _ids(spread.points) == (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    assert spread.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert spread.values("lmkd_blocked_steps") == [0, 2, 3, 3]

    # 5) criteria 子集重算 median：TIMEOUT=1000 子集 kills [2, 1] → median 1.5 → kills >= median → 仅 (800, 1000)
    sliced = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricAggregate("median", "lmkd_kills")),
        criteria={TIMEOUT: 1000},
    )
    assert _ids(sliced.points) == (id(pts[1]),)
    assert sliced.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sliced) == [(800, 1000)]
    assert sliced.values("lmkd_kills") == [2]
    assert sliced.values("lmkd_blocked_steps") == [2]
    # 只给轴条件 + p90 where
    only_axis = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricAggregate("p90", "lmkd_kills")), criteria={MIN_ADJ: 850}
    )
    assert _ids(only_axis.points) == (id(pts[2]), id(pts[3]))
    assert only_axis.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(only_axis) == [(850, 0), (850, 1000)]
    assert only_axis.values("lmkd_kills") == [1, 1]

    # 6) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricAggregate("p90", "lmkd_kills"), ">", 9)))
        == "按指标条件 p90(lmkd_kills) > 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 7) first_under_min_step 在 (800, 0) 为 None → 报 None 文案
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricAggregate("median", "lmkd_kills"))
            )
        )
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    # 8) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("median", "no_such_metric")))
        )
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(res) == 4
    assert _cp_params(res) == [(800, 0), (800, 1_000), (850, 0), (850, 1_000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert [r.lmkd_blocked_kill_timeout for r in rep.rows] == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 9) lmkd_kills >= median（排序 [1, 2, 2] → 2.0）→ 行 0 / 行 1
    high_rows = rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("median", "lmkd_kills")))
    assert isinstance(high_rows, MemcgGlobalCostBenefitReport) and high_rows is not rep
    assert len(high_rows) == 2
    assert _ids(high_rows.rows) == (id(R[0]), id(R[1]))
    assert _ids(high_rows.grid.points) == (id(GP[0]), id(GP[1]))
    assert high_rows.lmkd_kill_timeout_ms == (0, 1_000)
    assert high_rows.low_kb == (500,)
    assert high_rows.protect_low == (True,)
    assert high_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 1_000)}
    assert [r.lmkd_kills for r in high_rows.rows] == [2, 2]
    assert [r.lmkd_blocked_steps for r in high_rows.rows] == [0, 2]

    # 10) lmkd_blocked_steps > median（排序 [0, 2, 3] → 2.0）→ 仅行 2
    blocked_rows = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("median", "lmkd_blocked_steps"))
    )
    assert len(blocked_rows) == 1
    assert _ids(blocked_rows.rows) == (id(R[2]),)
    assert _ids(blocked_rows.grid.points) == (id(GP[2]),)
    assert blocked_rows.lmkd_kill_timeout_ms == (2_000,)
    assert blocked_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert [r.lmkd_blocked_steps for r in blocked_rows.rows] == [3]

    # 11) 链式：行 2 子报告（kills 1 / blocked 3）上 lmkd_kills >= median（median = 1.0）→ 行 2 仍在；
    #     lmkd_blocked_steps >= p90（3.0）→ 行 2
    chained = blocked_rows.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("median", "lmkd_kills")))
    assert chained is not blocked_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert chained.grid.values("lmkd_kills") == [1]
    assert chained.grid.values("lmkd_blocked_steps") == [3]
    top_blocked = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p90", "lmkd_blocked_steps"))
    )
    assert len(top_blocked) == 1
    assert _ids(top_blocked.rows) == (id(R[2]),)
    assert top_blocked.lmkd_kill_timeout_ms == (2_000,)

    # 12) lmkd_kills >= avg - std（5 / 3 - sqrt(2) / 3 ≈ 1.1953）→ 行 0 / 行 1（kills 2；行 2 的 1 不够）
    tail_rows = rep.filter_grid(
        MetricCompare(
            "lmkd_kills",
            ">=",
            MetricBinary("-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std", "lmkd_kills")),
        )
    )
    assert len(tail_rows) == 2
    assert _ids(tail_rows.rows) == (id(R[0]), id(R[1]))
    assert tail_rows.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_kills for r in tail_rows.rows] == [2, 2]

    # 13) 空结果文案（原报告 3 行 / 子报告 1 行）
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricAggregate("median", "lmkd_kills"), ">", 99)))
        == "按指标条件 median(lmkd_kills) > 99 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare(MetricAggregate("median", "lmkd_kills"), ">", 99)))
        == "按指标条件 median(lmkd_kills) > 99 过滤后没有任何行（当前子报告共 1 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 14) 报错：未知指标 / 不在行摘要的 first_under_min_step / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("median", "bogus"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("first_under_min_step", ">=", MetricAggregate("std", "lmkd_kills"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
    )
    assert (
        _val_err(lambda: rep.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )

    # 15) 原报告不变
    assert len(rep) == 3
    assert _ids(rep.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert _ids(rep.grid.points) == (id(GP[0]), id(GP[1]), id(GP[2]))
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
