"""过滤表达式跨点聚合的任意整数分位节点 `MetricQuantile(metric, q)`（7.53；knowledge/04 第 4.38 节）。

7.52 给 `MetricAggregate` 补齐了 `p50` / `p95` / `std_s` 并抽出公开纯函数 `nearest_rank_percentile(numbers, q)`，但 7.52 报告 §6
遗留仍挂着「表达式侧仍只有 `p50` / `p90` / `p95` 三个固定分位特例，没有任意 q 的 `quantile(x, q)` 节点」。7.53 在
`memcg_global_filter` 新增 frozen 节点 `MetricQuantile(metric, q)`：

- 字段 `metric`（非空字符串，先校验，报 `聚合函数的指标名必须是非空字符串，得到 ...`）、`q`（1 ~ 100 的整数，`bool` 不算，后校验，
  报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `nearest_rank_percentile` 同文案）；`==` / `hash` / `repr` 由 frozen dataclass 提供，
  `MetricQuantile("kills", 90) != MetricAggregate("p90", "kills")`（节点不同、数值相同）；
- 是算术操作数（`_check_arith_operand` 接受，可嵌进 `MetricBinary` / `MetricCall` / `MetricNeg` / `MetricCompare` 两侧），
  **不能直接当过滤条件**（`normalize_filter` 报 `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`，
  放进 `MetricNeg` 报 `算术节点 -quantile(kills, 90) 不能直接作为过滤条件...`，放进 `[node]` 序列仍报三元组形状错误，
  与 `MetricAggregate` 同口径）；
- 求值 `_quantile_value`（取值口径与 `_aggregate_value` 共用新增的 `_collect_numbers`）：跳过 `None`，`bool` / 非数值 / `NaN` 沿用
  7.47 文案，一个数值都没有报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，然后调用
  `nearest_rank_percentile(numbers, q)`（`rank = (q * n + 99) // 100`）；`compute_aggregates` 单趟求值、与 `MetricAggregate`
  混用按先左后右首次出现顺序去重；`_arith_value` 无上下文报 `聚合函数 quantile(kills, 90) 需要在候选点集上求值...`；
- 描述 `quantile(指标, q)`（`_describe_arith`）；六个 `filter_grid` / `FILTER_AGG_FUNCS` / `MetricAggregate` / `nearest_rank_percentile`
  一行不改；六个模块同样导出 `MetricQuantile`。

走查 HT ~ HS：
- HT 纯层：六模块同导出、构造 / 字段 / `==` / `hash` / `repr` / 与 `MetricAggregate` 不相等、q 与指标名全部报错文案与顺序、
  直接当条件被拒、描述（含嵌套 in all / not / call）、`nearest_rank_percentile` 等价；8 点表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` →
  `q50 4.0 / q90 9.0 / q95 9.0 / q75 5.0 / q25 4.0 / q1 2.0 / q13 4.0 / q100 9.0`；`n = 1 ~ 12` 的 q25 / q50 / q75 / q95 序列；
  `n = 19 / 20 / 21` 的 p95 / p50 边界；与 `MetricAggregate` `p50 / p90 / p95` 逐点一致；乱序 / 重复 / 负数 / 单点 / 跳过 `None`；
  空候选集 / 全 `None` / `bool` / 非数值 / `NaN` / 未知指标报错；`compute_aggregates` 顺序 / 去重 / 单趟调用计数 / 无聚合不遍历 /
  无上下文报错；合成 3 点表上的过滤、`MetricAll` / `MetricNot` / `MetricBinary` / `MetricCall` 组合、四种写法等价；
- HP 走查 D 2×2 `lmkd_whatif`：`reclaimed_file_kb > quantile(..., 50)` → P2 / P3、`<= q50` → P0 / P1、`> q25` → P2 / P3、
  `<= q75` 全留、`>= q100` → P2 / P3、`kills > q50` → 仅 P0、`>= q10` / `>= q75` 全留、`>= q90` → 仅 P0、
  `backpressure_steps >= q50` 全留、`> q50` / `>= q75` → P2 / P3、`<= q25` → P0 / P1、与 `p50 / p90 / p95` 等价、
  常量聚合过滤 `quantile(first_kill_step, 50) >= 2` 全留、`quantile(kills, 50) >= 1` 空结果文案、四种写法等价、
  `first_kill_step >= quantile(...)` 的 `None` 报错、空结果 `quantile(kills, 50) > 9`、未知指标 / `[]` / 原网格不变；
- HQ 走查 O 6 点与走查 P 6 点 `memcg_whatif`：O `throttled_steps > q50` → O2 / O3 / O4、`>= q75` → O2 / O4、`>= q90` → O2、
  `<= q25` → O0 / O1 / O5、`swapped_kb > q50` / `>= q75` → O3 / O5、`>= q90` → O3、`free_kb >= q75` → O3 / O5、`> q25` → O2 ~ O5、
  `>= q90` → O3、空结果 / 未知指标 / 原网格不变；P `oom_kills_total >= q50` 全留 / `> q50` → P2 / P3、`>= q75` / `>= q90` → P2 / P3、
  `quantile(oom_kills_total, 75) >= 1` 全留、`free_kb >= q50` → P1 / P2 / P3 / P5、`>= q75` → P2 / P3、`> q75` → P3、`>= q90` → P3、
  `<= q25` → P0 / P4、`free_kb - quantile(free_kb, 50) >= 75` → P2 / P3、`first_oom_kill_step` 的 `None` 报错、原网格不变；
- HR 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB `peak_some >= q50` → B / C / D、
  `>= q75` → C / D、`> q50` → C / D、`<= q50` → A / B、`>= q90` → D、`<= q25` → A、`backpressure_steps <= q50` → C / D、
  `>= q75` → A / B、`compress_ms >= q90` 全留、四种写法等价、空结果 / `zram_compress_order` 非数值 / 未知指标 / 旧写法 / 原报告不变；
  Q `total_reclaimed_kb > q50` → 行 6 / 7 / 10 / 11、`== q50` → 行 4 / 5 / 8 / 9、`>= q75` → 行 6 / 7 / 10 / 11、`<= q25` → 行 0 ~ 3、
  `>= q90` → 行 6 / 7、`free_floor_kb <= q25` → 行 0 ~ 3、`>= q75` → 行 6 / 7 / 10 / 11、`>= q90` → 行 6 / 7、
  `compress_ms > q50` → 行 7 / 11、`>= q90` → 行 7 / 11、`>= q95` → 仅行 7、`== q80` → 除行 7 / 11 外 10 行、空结果 / 未知指标 / 原报告不变；
- HS 整机联动两层：CP 2×2 `lmkd_kills > q50` → 前两点、`>= q50` 全留、`>= q75` → 前两点、`<= q25` → 后两点、
  `lmkd_blocked_steps >= q90` → 后两点、`> q50` → 后两点、`>= q50` → 点 1 / 2 / 3、`<= q25` → 仅 (800, 0)、
  `lmkd_kills >= quantile(lmkd_kills, 25) + 1` → 前两点、criteria 子集 `kills >= q75`（2.0）→ 仅 (800, 1000)、`>= q25`（1.0）→ 全 2 点、
  空结果 / `first_under_min_step` 的 `None` 报错 / 未知指标 / `[]` / 原网格不变；DI 3 行报告 `lmkd_kills >= q50` → 行 0 / 1、
  `> q50` 空、`<= q25` → 行 2、`lmkd_blocked_steps >= q75` → 行 2、`>= q50` → 行 1 / 2、`<= q25` → 行 0、链式 `>= q75` → 仅行 1、
  链式单行 `>= q75` → 行 1 仍在、链式空结果文案、原报告空结果 / 未知指标 / `first_under_min_step` / `[]`、原报告不变。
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
    MetricBinary,
    MetricCall,
    MetricCompare,
    MetricNot,
    MetricQuantile,
    _arith_value,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
    nearest_rank_percentile,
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



def test_quantile_node_pure_layer():
    """走查 HT：`MetricQuantile(metric, q)` 的构造、校验、归一、描述、求值（等价 p50 / p90 / p95、任意 q）与纯层过滤。"""
    a, b, c = pts3 = _arith_points()
    kills = [4, 0, 2.5]
    steps = [2, 5, 2]
    free = [10, 3, 5]

    # 1) 六模块同导出（同一个类对象）
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricQuantile is MetricQuantile
    assert mgf.MetricQuantile is MetricQuantile

    # 2) 构造 / 字段 / == / hash / repr / 与 MetricAggregate 不相等
    node90 = MetricQuantile("kills", 90)
    assert (node90.metric, node90.q) == ("kills", 90)
    assert node90 == MetricQuantile("kills", 90)
    assert node90 != MetricQuantile("kills", 95)
    assert node90 != MetricQuantile("free", 90)
    assert node90 != MetricAggregate("p90", "kills")
    assert MetricAggregate("p90", "kills") != node90
    assert hash(node90) == hash(MetricQuantile("kills", 90))
    assert repr(node90) == "MetricQuantile(metric='kills', q=90)"
    assert len({node90, MetricQuantile("kills", 90), MetricQuantile("kills", 95)}) == 2
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )

    # 3) 构造期校验：先指标名后分位 q；q 必须是 1 ~ 100 的整数（bool 不算）
    for bad_metric in ("", None, 5, ["kills"]):
        assert (
            _val_err(lambda m=bad_metric: MetricQuantile(m, 90))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad_metric!r}"
        )
    for bad_q in (0, 101, -1, True, False, 90.0, 1.5, "90", None, [50]):
        assert (
            _val_err(lambda q=bad_q: MetricQuantile("kills", q))
            == f"分位 q 必须是 1 ~ 100 的整数，得到 {bad_q!r}"
        )
    # 指标名优先于 q：两处都错时报指标名
    assert _val_err(lambda: MetricQuantile("", 0)) == "聚合函数的指标名必须是非空字符串，得到 ''"
    # 边界合法值
    for ok_q in (1, 25, 50, 90, 95, 99, 100):
        assert MetricQuantile("kills", ok_q).q == ok_q
    # 可嵌进各类算术节点
    n75 = MetricQuantile("kills", 75)
    assert MetricBinary("+", "kills", n75).right == n75
    assert MetricCall("abs", n75).args == (n75,)
    assert mgf.MetricNeg(n75).operand == n75
    assert MetricCompare("kills", ">=", n75).right == n75
    assert MetricCompare(n75, ">=", -1).left == n75

    # 4) 不能直接当过滤条件（与 MetricAggregate 同口径）
    msg = "聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    assert _val_err(lambda: mgf.normalize_filter(node90)) == msg
    assert _val_err(lambda: mgf.check_filter_expr(node90)) == msg
    assert _val_err(lambda: mgf.normalize_filter({"all": [node90]})) == msg
    assert _val_err(lambda: mgf.normalize_filter({"any": [node90]})) == msg
    assert _val_err(lambda n=node90: mgf.normalize_filter({"not": n})) == msg
    assert _val_err(lambda: MetricNot(node90)) == msg
    assert (
        _val_err(lambda: mgf.normalize_filter(mgf.MetricNeg(node90)))
        == "算术节点 -quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    lst = [node90]
    assert (
        _val_err(lambda: mgf.normalize_filter(lst))
        == f"指标条件元组必须是 (metric, op, value) 三元组，得到 {lst!r}"
    )
    # 放进 MetricCompare 一侧合法
    cmp_node = MetricCompare("kills", ">=", node90)
    assert mgf.normalize_filter(cmp_node) is cmp_node
    assert mgf.check_filter_expr(cmp_node) is cmp_node

    # 5) 描述
    assert describe_filter(MetricCompare(node90, ">=", 1)) == "quantile(kills, 90) >= 1"
    assert (
        describe_filter(MetricCompare("kills", ">=", MetricQuantile("kills", 95)))
        == "kills >= quantile(kills, 95)"
    )
    assert (
        describe_filter(MetricCompare("free", "<=", MetricQuantile("free", 25)))
        == "free <= quantile(free, 25)"
    )
    assert (
        describe_filter(
            MetricCompare(
                "kills",
                ">=",
                MetricBinary("-", MetricQuantile("kills", 50), MetricQuantile("kills", 90)),
            )
        )
        == "kills >= (quantile(kills, 50) - quantile(kills, 90))"
    )
    assert (
        describe_filter(
            MetricCompare(MetricQuantile("kills", 90), ">", MetricAggregate("p90", "kills"))
        )
        == "quantile(kills, 90) > p90(kills)"
    )
    assert (
        describe_filter(
            MetricAll(
                (
                    MetricCompare("kills", ">", MetricQuantile("kills", 75)),
                    MetricCompare("free", ">=", MetricQuantile("free", 25)),
                )
            )
        )
        == "kills > quantile(kills, 75) 且 free >= quantile(free, 25)"
    )
    assert (
        describe_filter(MetricNot(MetricCompare("kills", ">", node90)))
        == "非(kills > quantile(kills, 90))"
    )
    assert (
        describe_filter(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", "kills", MetricQuantile("kills", 50))), ">=", 1
            )
        )
        == "abs((kills - quantile(kills, 50))) >= 1"
    )

    def _quant(metric, q, points):
        qnode = MetricQuantile(metric, q)
        got = compute_aggregates(
            MetricCompare(qnode, ">=", 0), points, metric_getter=_synth_getter
        )
        assert list(got) == [qnode]
        return got[qnode]

    # 6) 8 点统计表：[2, 4, 4, 4, 5, 5, 7, 9]（已升序）；rank = ceil(q * 8 / 100)
    v8 = [2, 4, 4, 4, 5, 5, 7, 9]
    p8 = _stat_points(v8)
    assert _quant("v", 50, p8) == 4.0 == _agg("p50", p8)
    assert _quant("v", 90, p8) == 9.0 == _agg("p90", p8)
    assert _quant("v", 95, p8) == 9.0 == _agg("p95", p8)
    assert _quant("v", 75, p8) == 5.0
    assert _quant("v", 25, p8) == 4.0
    assert _quant("v", 1, p8) == 2.0
    assert _quant("v", 13, p8) == 4.0
    assert _quant("v", 100, p8) == 9.0
    assert isinstance(_quant("v", 75, p8), float)

    # 7) 任意 q 与最近秩序列：n = 1..12（v = 1..12）的 q = 25 / 50 / 75 / 95
    seq12 = _stat_points(list(range(1, 13)))
    got25 = [_quant("v", 25, seq12[:n]) for n in range(1, 13)]
    assert got25 == [1.0, 1.0, 1.0, 1.0, 2.0, 2.0, 2.0, 2.0, 3.0, 3.0, 3.0, 3.0]
    got50 = [_quant("v", 50, seq12[:n]) for n in range(1, 13)]
    assert got50 == [1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 4.0, 5.0, 5.0, 6.0, 6.0]
    got75 = [_quant("v", 75, seq12[:n]) for n in range(1, 13)]
    assert got75 == [1.0, 2.0, 3.0, 3.0, 4.0, 5.0, 6.0, 6.0, 7.0, 8.0, 9.0, 9.0]
    got95 = [_quant("v", 95, seq12[:n]) for n in range(1, 13)]
    assert got95 == [float(n) for n in range(1, 13)]
    # 与 MetricAggregate 三个特例逐点一致（n = 1..12）
    for n in range(1, 13):
        pts_n = seq12[:n]
        assert _quant("v", 50, pts_n) == _agg("p50", pts_n, "v")
        assert _quant("v", 90, pts_n) == _agg("p90", pts_n, "v")
        assert _quant("v", 95, pts_n) == _agg("p95", pts_n, "v")
    # n = 19 / 20 / 21 的 p95 / p50 边界
    seq21 = _stat_points(list(range(1, 22)))
    assert _quant("v", 95, seq21[:19]) == 19.0
    assert _quant("v", 95, seq21[:20]) == 19.0
    assert _quant("v", 95, seq21[:21]) == 20.0
    assert _quant("v", 50, seq21[:20]) == 10.0
    assert _quant("v", 50, seq21[:21]) == 11.0
    # 与 nearest_rank_percentile 直接结果一致
    for q in (1, 10, 25, 33, 50, 67, 75, 90, 95, 99, 100):
        assert _quant("v", q, seq12) == nearest_rank_percentile(list(range(1, 13)), q)

    # 8) 乱序 / 重复 / 负数 / 单点 / 跳过 None
    shuffled = _stat_points([12, 1, 11, 2, 10, 3, 9, 4, 8, 5, 7, 6])
    assert _quant("v", 25, shuffled) == 3.0
    assert _quant("v", 75, shuffled) == 9.0
    assert _quant("v", 90, _stat_points([5, 5, 5, 5])) == 5.0
    assert _quant("v", 50, _stat_points([7])) == 7.0
    assert _quant("v", 100, _stat_points([7])) == 7.0
    assert _quant("v", 50, _stat_points([None, 4, None, 8])) == 4.0
    assert _quant("v", 75, _stat_points([None, 4, None, 8])) == 8.0
    assert _quant("v", 50, _stat_points([-5, 1])) == -5.0
    assert _quant("v", 75, _stat_points([-5, 1])) == 1.0
    assert _quant("v", 99, _stat_points([3.5, -2.5, 0])) == 3.5

    # 9) 取值口径与报错（空候选集 / 全 None / bool / 非数值 / NaN / 未知指标）
    assert (
        _val_err(lambda: _quant("v", 90, []))
        == "聚合函数 'quantile' 的指标 'v' 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(lambda: _quant("v", 90, _stat_points([None, None, None])))
        == "聚合函数 'quantile' 的指标 'v' 在候选点集里没有任何数值（共 3 个点）"
    )
    assert (
        _val_err(lambda: _quant("flag", 50, pts3))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: _quant("text", 50, pts3))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: _quant("nan", 50, pts3))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert _val_err(lambda: _quant("nope", 50, pts3)) == "未知指标 'nope'"
    assert (
        _val_err(lambda: _quant("nil", 50, pts3))
        == "聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
    )

    # 10) compute_aggregates 顺序 / 去重 / 单趟调用计数 / 无聚合不遍历 points / 无上下文报错
    class _CountingGetter:
        def __init__(self):
            self.calls = 0

        def __call__(self, point, metric):
            self.calls += 1
            return _synth_getter(point, metric)

    p50_node = MetricAggregate("p50", "kills")
    q75_node = MetricQuantile("kills", 75)
    mixed = MetricCompare(
        MetricBinary(
            "+",
            q75_node,
            MetricBinary(
                "+", p50_node, MetricBinary("+", q75_node, MetricAggregate("p50", "kills"))
            ),
        ),
        ">=",
        0,
    )
    getter = _CountingGetter()
    got = compute_aggregates(mixed, pts3, metric_getter=getter)
    assert list(got) == [q75_node, p50_node]
    assert got[q75_node] == 4.0
    assert got[p50_node] == 2.5
    assert getter.calls == 2 * 3
    two_q = MetricCompare(
        MetricBinary("+", MetricQuantile("kills", 50), MetricQuantile("kills", 90)), ">=", 0
    )
    getter2 = _CountingGetter()
    got2 = compute_aggregates(two_q, pts3, metric_getter=getter2)
    assert list(got2) == [MetricQuantile("kills", 50), MetricQuantile("kills", 90)]
    assert got2[MetricQuantile("kills", 50)] == 2.5
    assert got2[MetricQuantile("kills", 90)] == 4.0
    assert getter2.calls == 2 * 3

    class _NoIter:
        def __iter__(self):
            raise AssertionError("should not iterate points")

    assert (
        compute_aggregates(MetricCompare("kills", ">", 1), _NoIter(), metric_getter=_synth_getter)
        == {}
    )
    assert compute_aggregates(None, _NoIter(), metric_getter=_synth_getter) == {}
    assert compute_aggregates([], _NoIter(), metric_getter=_synth_getter) == {}
    # 无上下文 / 上下文缺节点（只有等价的 MetricAggregate）→ 报「需要在候选点集上求值」
    assert (
        _val_err(lambda: _arith_value(node90, a, _synth_getter, None))
        == "聚合函数 quantile(kills, 90) 需要在候选点集上求值" + NO_CONTEXT
    )
    assert (
        _val_err(lambda: _arith_value(node90, a, _synth_getter, {}))
        == "聚合函数 quantile(kills, 90) 需要在候选点集上求值" + NO_CONTEXT
    )
    assert (
        _val_err(
            lambda: _arith_value(node90, a, _synth_getter, {MetricAggregate("p90", "kills"): 4.0})
        )
        == "聚合函数 quantile(kills, 90) 需要在候选点集上求值" + NO_CONTEXT
    )
    assert _arith_value(node90, a, _synth_getter, {node90: 4.0}) == 4.0
    assert _arith_value(node90, b, _synth_getter, {node90: 4.0}) == 4.0  # 不依赖 point

    # 11) 合成 3 点表（kills [4, 0, 2.5]、steps [2, 5, 2]、free [10, 3, 5]）上的过滤
    #     kills 排序 [0, 2.5, 4]：q25 = 0.0、q50 = 2.5、q75 = 4.0、q90 = 4.0
    #     steps 排序 [2, 2, 5]：q25 = 2.0、q50 = 2.0、q95 = 5.0；free 排序 [3, 5, 10]：q25 = 3.0、q50 = 5.0、q75 = 10.0
    def keep(where):
        return filter_by_metrics(pts3, where, metric_getter=_synth_getter)

    assert keep(MetricCompare("kills", ">=", MetricQuantile("kills", 50))) == (a, c)
    assert keep(MetricCompare("kills", ">", MetricQuantile("kills", 50))) == (a,)
    assert keep(MetricCompare("kills", ">=", MetricQuantile("kills", 75))) == (a,)
    assert keep(MetricCompare("kills", ">", MetricQuantile("kills", 75))) == ()
    assert keep(MetricCompare("kills", "<=", MetricQuantile("kills", 25))) == (b,)
    assert keep(MetricCompare("steps", ">=", MetricQuantile("steps", 25))) == (a, b, c)
    assert keep(MetricCompare("steps", ">=", MetricQuantile("steps", 95))) == (b,)
    assert keep(MetricCompare("free", "<=", MetricQuantile("free", 50))) == (b, c)
    assert keep(MetricCompare("free", ">=", MetricQuantile("free", 75))) == (a,)
    assert keep(MetricCompare("free", ">", MetricQuantile("free", 50))) == (a,)
    assert keep(MetricCompare("free", "<=", MetricQuantile("free", 25))) == (b,)
    assert keep(MetricCompare(MetricQuantile("kills", 90), ">=", 0)) == (a, b, c)
    assert keep(
        MetricAll(
            (
                MetricCompare("kills", ">", MetricQuantile("kills", 50)),
                MetricCompare("free", ">=", MetricQuantile("free", 50)),
            )
        )
    ) == (a,)
    assert keep(MetricNot(MetricCompare("kills", ">", MetricQuantile("kills", 50)))) == (b, c)
    assert keep(
        MetricCompare("kills", ">=", MetricBinary("+", MetricQuantile("kills", 50), 1.5))
    ) == (a,)
    assert (
        keep(MetricCompare(MetricBinary("-", "kills", MetricQuantile("kills", 50)), ">=", 0))
        == (a, c)
    )
    assert (
        keep(MetricCompare(MetricBinary("-", "kills", MetricQuantile("kills", 50)), ">", 0))
        == (a,)
    )
    assert keep(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "kills", MetricQuantile("kills", 50))), ">=", 1.5
        )
    ) == (a, b)

    # 12) 四种写法等价（节点 / {"all": [...]} / [节点] / 双重取反）
    cmp50 = MetricCompare("kills", ">=", MetricQuantile("kills", 50))
    for where in (cmp50, {"all": [cmp50]}, [cmp50], MetricNot(MetricNot(cmp50))):
        assert keep(where) == (a, c)

    # 13) 空 where 全留 & 原表不变
    assert keep(None) == (a, b, c)
    assert keep([]) == (a, b, c)
    assert [p.summary["kills"] for p in pts3] == kills
    assert [p.summary["steps"] for p in pts3] == steps
    assert [p.summary["free"] for p in pts3] == free


def test_quantile_node_filter_on_walkthrough_d_lmkd():
    """走查 HP：走查 D 2×2 网格的 `MetricQuantile` 过滤（任意 q、常量聚合、与 `p50 / p90 / p95` 等价）。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points
    all_ids = (id(p0), id(p1), id(p2), id(p3))
    axis_all = {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 1) reclaimed_file_kb（排序 [600, 600, 800, 800]）> quantile(..., 50)（600.0）→ P2 / P3
    above = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">", MetricQuantile("reclaimed_file_kb", 50))
    )
    assert isinstance(above, WhatIfResult) and above is not res
    assert _ids(above.points) == (id(p2), id(p3))
    assert above.axis_names == res.axis_names
    assert above.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above.values("reclaimed_file_kb") == [800, 800]
    assert above.values("kills") == [0, 0]

    # 2) reclaimed_file_kb <= quantile(..., 50)（600.0）→ P0 / P1
    low = res.filter_grid(
        MetricCompare("reclaimed_file_kb", "<=", MetricQuantile("reclaimed_file_kb", 50))
    )
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low.values("reclaimed_file_kb") == [600, 600]

    # 3) reclaimed_file_kb > q25（rank 1 → 600.0）→ P2 / P3；<= q75（rank 3 → 800.0）全留；>= q100（800.0）→ P2 / P3
    assert _ids(
        res.filter_grid(
            MetricCompare("reclaimed_file_kb", ">", MetricQuantile("reclaimed_file_kb", 25))
        ).points
    ) == (id(p2), id(p3))
    le75 = res.filter_grid(
        MetricCompare("reclaimed_file_kb", "<=", MetricQuantile("reclaimed_file_kb", 75))
    )
    assert _ids(le75.points) == all_ids and le75.axis_values == axis_all
    ge100 = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">=", MetricQuantile("reclaimed_file_kb", 100))
    )
    assert _ids(ge100.points) == (id(p2), id(p3))
    assert ge100.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}

    # 4) kills（排序 [0, 0, 0, 1]）：
    #    q50（rank 2 → 0.0）→ > q50 仅 P0；q10（rank 1 → 0.0）>= 全留；
    #    q75（rank 3 → 0.0）>= 全留；q90（rank 4 → 1.0）>= 仅 P0
    more = res.filter_grid(MetricCompare("kills", ">", MetricQuantile("kills", 50)))
    assert _ids(more.points) == (id(p0),)
    assert more.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert more.values("kills") == [1]
    assert more.values("first_kill_step") == [2]
    for q in (10, 75):
        got = res.filter_grid(MetricCompare("kills", ">=", MetricQuantile("kills", q)))
        assert _ids(got.points) == all_ids
        assert got.axis_values == axis_all
        assert got.values("kills") == [1, 0, 0, 0]
    top_kills = res.filter_grid(MetricCompare("kills", ">=", MetricQuantile("kills", 90)))
    assert _ids(top_kills.points) == (id(p0),)
    assert top_kills.values("kills") == [1]

    # 5) backpressure_steps（排序 [0, 0, 2, 2]）：
    #    >= q50（0.0）全留；> q50（0.0）→ P2 / P3；>= q75（rank 3 → 2.0）→ P2 / P3；<= q25（rank 1 → 0.0）→ P0 / P1
    bp_all = res.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricQuantile("backpressure_steps", 50))
    )
    assert _ids(bp_all.points) == all_ids and bp_all.axis_values == axis_all
    for where in (
        MetricCompare("backpressure_steps", ">", MetricQuantile("backpressure_steps", 50)),
        MetricCompare("backpressure_steps", ">=", MetricQuantile("backpressure_steps", 75)),
    ):
        heavy = res.filter_grid(where)
        assert _ids(heavy.points) == (id(p2), id(p3))
        assert heavy.values("backpressure_steps") == [2, 2]
    bp_low = res.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricQuantile("backpressure_steps", 25))
    )
    assert _ids(bp_low.points) == (id(p0), id(p1))
    assert bp_low.values("backpressure_steps") == [0, 0]

    # 6) 与 MetricAggregate p50 / p90 / p95 等价
    for q in (50, 90, 95):
        via_q = res.filter_grid(
            MetricCompare("reclaimed_file_kb", ">=", MetricQuantile("reclaimed_file_kb", q))
        )
        via_a = res.filter_grid(
            MetricCompare(
                "reclaimed_file_kb", ">=", MetricAggregate(f"p{q}", "reclaimed_file_kb")
            )
        )
        assert _ids(via_q.points) == _ids(via_a.points)
        assert via_q.axis_values == via_a.axis_values
        assert via_q.values("reclaimed_file_kb") == via_a.values("reclaimed_file_kb")

    # 7) 常量聚合过滤：quantile(first_kill_step, 50)（跳过 None 后仅 [2] → 2.0）>= 2 → 全 4 点（不逐点读该指标）；
    #    quantile(kills, 50)（0.0）>= 1 → 全假 → 空结果文案
    const_ok = res.filter_grid(
        MetricCompare(MetricQuantile("first_kill_step", 50), ">=", 2)
    )
    assert _ids(const_ok.points) == all_ids
    assert const_ok.values("first_kill_step") == [2, None, None, None]
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricQuantile("kills", 50), ">=", 1)))
        == "按指标条件 quantile(kills, 50) >= 1 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 8) 四种写法等价
    node = MetricCompare("kills", ">=", MetricQuantile("kills", 50))
    for got in (
        res.filter_grid(node),
        res.filter_grid({"all": [node]}),
        res.filter_grid([node]),
        res.filter_grid(MetricNot(MetricNot(node))),
    ):
        assert got is not res
        assert _ids(got.points) == all_ids
        assert got.axis_values == axis_all

    # 9) 空结果文案 / first_kill_step 的 None / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricQuantile("kills", 50), ">", 9))
        )
        == "按指标条件 quantile(kills, 50) > 9 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(
                    "first_kill_step", ">=", MetricQuantile("first_kill_step", 50)
                )
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("reclaimed_file_kb", ">=", MetricQuantile("nope", 50))
            )
        )
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.axis_values == axis_all
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]


def test_quantile_node_filter_on_walkthrough_o_and_p_memcg():
    """走查 HQ：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的 `MetricQuantile` 过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) throttled_steps（排序 [0, 0, 0, 1, 2, 3]）：
    #    q50（rank 3 → 0.0）→ > q50 得 O2 / O3 / O4；q75（rank 5 → 2.0）>= 得 O2 / O4；q90（rank 6 → 3.0）>= 仅 O2；
    #    q25（rank 2 → 0.0）<= 得 O0 / O1 / O5
    throttled = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricQuantile("group.bg.throttled_steps", 50))
    )
    assert isinstance(throttled, MemcgWhatIfResult) and throttled is not res
    assert _ids(throttled.points) == (id(o2), id(o3), id(o4))
    assert throttled.axis_names == res.axis_names
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert throttled.values("group.bg.throttled_steps") == [3, 1, 2]
    assert throttled.values("group.bg.swapped_kb") == [0, 900, 0]

    mid = res.filter_grid(
        MetricCompare(
            "group.bg.throttled_steps", ">=", MetricQuantile("group.bg.throttled_steps", 75)
        )
    )
    assert _ids(mid.points) == (id(o2), id(o4))
    assert mid.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0,)}
    assert mid.values("group.bg.throttled_steps") == [3, 2]

    top = res.filter_grid(
        MetricCompare(
            "group.bg.throttled_steps", ">=", MetricQuantile("group.bg.throttled_steps", 90)
        )
    )
    assert _ids(top.points) == (id(o2),)
    assert top.axis_values == {BG_HIGH: (1_000,), ZRAM: (0,)}
    assert top.values("group.bg.throttled_steps") == [3]

    quiet = res.filter_grid(
        MetricCompare(
            "group.bg.throttled_steps", "<=", MetricQuantile("group.bg.throttled_steps", 25)
        )
    )
    assert _ids(quiet.points) == (id(o0), id(o1), id(o5))
    assert quiet.axis_values == {BG_HIGH: (0, 1_600), ZRAM: (0, 1_000)}
    assert quiet.values("group.bg.throttled_steps") == [0, 0, 0]

    # 2) swapped_kb（排序 [0, 0, 0, 0, 600, 900]）：q50 = 0.0 → > q50 得 O3 / O5；q75（rank 5 → 600.0）>= 得 O3 / O5；
    #    q90（900.0）>= 仅 O3
    for where in (
        MetricCompare("group.bg.swapped_kb", ">", MetricQuantile("group.bg.swapped_kb", 50)),
        MetricCompare("group.bg.swapped_kb", ">=", MetricQuantile("group.bg.swapped_kb", 75)),
    ):
        swapped = res.filter_grid(where)
        assert _ids(swapped.points) == (id(o3), id(o5))
        assert swapped.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
        assert swapped.values("group.bg.swapped_kb") == [900, 600]
    swapped_top = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">=", MetricQuantile("group.bg.swapped_kb", 90))
    )
    assert _ids(swapped_top.points) == (id(o3),)
    assert swapped_top.values("group.bg.swapped_kb") == [900]

    # 3) free_kb（排序 [2700, 2700, 2900, 2900, 3200, 3350]）：q75（rank 5 → 3200.0）>= 得 O3 / O5；
    #    q25（2700.0）> 得 O2 ~ O5；q90（3350.0）>= 仅 O3
    free_mid = res.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("free_kb", 75)))
    assert _ids(free_mid.points) == (id(o3), id(o5))
    assert free_mid.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert free_mid.values("free_kb") == [3_350, 3_200]
    free_above_q25 = res.filter_grid(MetricCompare("free_kb", ">", MetricQuantile("free_kb", 25)))
    assert _ids(free_above_q25.points) == (id(o2), id(o3), id(o4), id(o5))
    assert free_above_q25.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert free_above_q25.values("free_kb") == [2_900, 3_350, 2_900, 3_200]
    free_top = res.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("free_kb", 90)))
    assert _ids(free_top.points) == (id(o3),)
    assert free_top.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert free_top.values("free_kb") == [3_350]

    # 4) 空结果 / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricQuantile("group.bg.throttled_steps", 50), ">", 9)
            )
        )
        == "按指标条件 quantile(group.bg.throttled_steps, 50) > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("bogus", 50)))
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

    # 5) oom_kills_total（排序 [0, 0, 0, 0, 1, 1]）：q50 = 0.0 → >= 全留、> 得 P2 / P3；
    #    q75（rank 5 → 1.0）与 q90（1.0）>= 均得 P2 / P3
    all_kills = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricQuantile("oom_kills_total", 50))
    )
    assert isinstance(all_kills, MemcgWhatIfResult) and all_kills is not res_p
    assert _ids(all_kills.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert all_kills.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    nonzero = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">", MetricQuantile("oom_kills_total", 50))
    )
    assert _ids(nonzero.points) == (id(p2), id(p3))
    assert nonzero.values("first_oom_kill_step") == [3, 3]
    for q in (75, 90):
        oom_top = res_p.filter_grid(
            MetricCompare("oom_kills_total", ">=", MetricQuantile("oom_kills_total", q))
        )
        assert _ids(oom_top.points) == (id(p2), id(p3))
        assert oom_top.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
        assert oom_top.values("oom_kills_total") == [1, 1]
    # 常量聚合过滤：quantile(oom_kills_total, 75)（1.0）>= 1 → 全 6 点
    const_ok = res_p.filter_grid(
        MetricCompare(MetricQuantile("oom_kills_total", 75), ">=", 1)
    )
    assert _ids(const_ok.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))

    # 6) free_kb（排序 [3250, 3250, 3375, 3375, 3450, 3475]）：q50（3375.0）>= 得 P1 / P2 / P3 / P5；
    #    q75（rank 5 → 3450.0）>= 得 P2 / P3、> 仅 P3；q90（3475.0）>= 仅 P3；q25（3250.0）<= 得 P0 / P4
    free_high = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("free_kb", 50)))
    assert _ids(free_high.points) == (id(p1), id(p2), id(p3), id(p5))
    assert free_high.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert free_high.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    free_mid = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("free_kb", 75)))
    assert _ids(free_mid.points) == (id(p2), id(p3))
    assert free_mid.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert free_mid.values("free_kb") == [3_450, 3_475]
    free_above = res_p.filter_grid(MetricCompare("free_kb", ">", MetricQuantile("free_kb", 75)))
    assert _ids(free_above.points) == (id(p3),)
    assert free_above.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert free_above.values("free_kb") == [3_475]
    free_top = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricQuantile("free_kb", 90)))
    assert _ids(free_top.points) == (id(p3),)
    assert free_top.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    low_free = res_p.filter_grid(
        MetricCompare("free_kb", "<=", MetricQuantile("free_kb", 25))
    )
    assert _ids(low_free.points) == (id(p0), id(p4))
    assert low_free.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert low_free.values("free_kb") == [3_250, 3_250]
    # 与算术子表达式组合：free_kb - quantile(free_kb, 50) >= 75 → free_kb >= 3450 → P2 / P3
    tail = res_p.filter_grid(
        MetricCompare(
            MetricBinary("-", "free_kb", MetricQuantile("free_kb", 50)), ">=", 75
        )
    )
    assert _ids(tail.points) == (id(p2), id(p3))
    assert tail.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert tail.values("free_kb") == [3_450, 3_475]

    # 7) first_oom_kill_step（跳过 None 后 [3, 3] → quantile = 3.0）：逐点比较在 P0 的 None 上报错
    assert (
        _val_err(
            lambda: res_p.filter_grid(
                MetricCompare(
                    "first_oom_kill_step", ">=", MetricQuantile("first_oom_kill_step", 50)
                )
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert _val_err(lambda: res_p.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_quantile_node_filter_on_cost_benefit_reports():
    """走查 HR：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 的 `MetricQuantile` 过滤。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some（排序 [23, 26, 30, 33]）：q50（rank 2 → 26.0）>= 得 B / C / D
    ge_p50 = cb.filter_grid(
        MetricCompare("peak_some", ">=", MetricQuantile("peak_some", 50))
    )
    assert isinstance(ge_p50, CostBenefitReport) and ge_p50 is not cb
    assert _ids(ge_p50.rows) == (id(r1), id(r2), id(r3))
    assert _ids(ge_p50.grid.points) == (id(g1), id(g2), id(g3))
    assert ge_p50.some_thresholds == (6.0, 20.0)
    assert ge_p50.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ge_p50.rows] == [26.0, 30.0, 33.0]

    # 2) peak_some >= q75（rank 3 → 30.0）→ C / D；> q50（26.0）→ C / D；<= q50 → A / B
    ge_75 = cb.filter_grid(MetricCompare("peak_some", ">=", MetricQuantile("peak_some", 75)))
    assert _ids(ge_75.rows) == (id(r2), id(r3))
    assert ge_75.some_thresholds == (20.0,)
    assert ge_75.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ge_75.rows] == [30.0, 33.0]
    above = cb.filter_grid(MetricCompare("peak_some", ">", MetricQuantile("peak_some", 50)))
    assert _ids(above.rows) == (id(r2), id(r3))
    assert _ids(above.grid.points) == (id(g2), id(g3))
    assert above.some_thresholds == (20.0,)
    low = cb.filter_grid(MetricCompare("peak_some", "<=", MetricQuantile("peak_some", 50)))
    assert _ids(low.rows) == (id(r0), id(r1))
    assert low.some_thresholds == (6.0,)
    assert low.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in low.rows] == [23.0, 26.0]

    # 3) peak_some >= q90（rank 4 → 33.0）→ 仅 D；<= q25（rank 1 → 23.0）→ 仅 A
    top = cb.filter_grid(MetricCompare("peak_some", ">=", MetricQuantile("peak_some", 90)))
    assert _ids(top.rows) == (id(r3),)
    assert top.some_thresholds == (20.0,)
    assert top.swap_cost_some_per_mb == (2.56,)
    bottom = cb.filter_grid(MetricCompare("peak_some", "<=", MetricQuantile("peak_some", 25)))
    assert _ids(bottom.rows) == (id(r0),)
    assert bottom.some_thresholds == (6.0,)
    assert bottom.swap_cost_some_per_mb == (0.0,)
    assert [r.peak_some for r in bottom.rows] == [23.0]

    # 4) backpressure_steps（排序 [1, 1, 2, 2]）：<= q50（1.0）→ C / D；>= q75（2.0）→ A / B
    bp_low = cb.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricQuantile("backpressure_steps", 50))
    )
    assert _ids(bp_low.rows) == (id(r2), id(r3))
    assert bp_low.some_thresholds == (20.0,)
    assert [r.backpressure_steps for r in bp_low.rows] == [1, 1]
    bp_high = cb.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricQuantile("backpressure_steps", 75))
    )
    assert _ids(bp_high.rows) == (id(r0), id(r1))
    assert bp_high.some_thresholds == (6.0,)
    assert [r.backpressure_steps for r in bp_high.rows] == [2, 2]

    # 5) compress_ms 全 6.0：>= q90（6.0）全 4 行
    flat = cb.filter_grid(MetricCompare("compress_ms", ">=", MetricQuantile("compress_ms", 90)))
    assert _ids(flat.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert flat.some_thresholds == (6.0, 20.0)

    # 6) 四种写法等价
    node = MetricCompare("peak_some", ">=", MetricQuantile("peak_some", 50))
    for got in (
        cb.filter_grid(node),
        cb.filter_grid({"all": [node]}),
        cb.filter_grid([node]),
        cb.filter_grid(MetricNot(MetricNot(node))),
    ):
        assert got is not cb
        assert _ids(got.rows) == (id(r1), id(r2), id(r3))
        assert got.some_thresholds == (6.0, 20.0)

    # 7) 空结果 / 非数值快照字段 / 未知指标 / 旧写法 / 空条件 / 原报告不变
    assert (
        _val_err(
            lambda: cb.filter_grid(MetricCompare(MetricQuantile("peak_some", 50), ">", 99))
        )
        == "按指标条件 quantile(peak_some, 50) > 99 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("zram_compress_order", "<=", MetricQuantile("peak_some", 50))
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricQuantile("bogus", 50)))
        )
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

    # 8) total_reclaimed_kb（排序 0×4、200×4、800×2、1100×2）：
    #    q50（rank 6 → 200.0）> 得行 6 / 7 / 10 / 11；== q50 得行 4 / 5 / 8 / 9；
    #    q75（rank 9 → 800.0）>= 得行 6 / 7 / 10 / 11；q25（rank 3 → 0.0）<= 得行 0 ~ 3；q90（rank 11 → 1100.0）>= 得行 6 / 7
    above_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricQuantile("total_reclaimed_kb", 50))
    )
    assert isinstance(above_total, MemcgCostBenefitReport) and above_total is not mq
    assert _ids(above_total.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(above_total.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert above_total.high_kb == (1_000, 1_600)
    assert above_total.zram_limit_kb == (1_000,)
    assert above_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in above_total.rows] == [1_100, 1_100, 800, 800]
    eq_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", "==", MetricQuantile("total_reclaimed_kb", 50))
    )
    assert _ids(eq_total.rows) == (id(R[4]), id(R[5]), id(R[8]), id(R[9]))
    assert eq_total.high_kb == (1_000, 1_600)
    assert eq_total.zram_limit_kb == (0,)
    assert eq_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in eq_total.rows] == [200, 200, 200, 200]
    ge_75 = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">=", MetricQuantile("total_reclaimed_kb", 75))
    )
    assert _ids(ge_75.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert ge_75.high_kb == (1_000, 1_600)
    assert ge_75.zram_limit_kb == (1_000,)
    assert ge_75.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in ge_75.rows] == [1_100, 1_100, 800, 800]
    zero_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", "<=", MetricQuantile("total_reclaimed_kb", 25))
    )
    assert _ids(zero_total.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert zero_total.high_kb == (0,)
    assert zero_total.zram_limit_kb == (0, 1_000)
    assert zero_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in zero_total.rows] == [0, 0, 0, 0]
    top_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">=", MetricQuantile("total_reclaimed_kb", 90))
    )
    assert _ids(top_total.rows) == (id(R[6]), id(R[7]))
    assert top_total.high_kb == (1_000,)
    assert top_total.zram_limit_kb == (1_000,)
    assert top_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in top_total.rows] == [1_100, 1_100]

    # 9) free_floor_kb（排序 2700×4、2900×4、3200×2、3350×2）：
    #    q25（rank 3 → 2700.0）<= 得行 0 ~ 3；q75（rank 9 → 3200.0）>= 得行 6 / 7 / 10 / 11；q90（rank 11 → 3350.0）>= 得行 6 / 7
    low_floor = mq.filter_grid(
        MetricCompare("free_floor_kb", "<=", MetricQuantile("free_floor_kb", 25))
    )
    assert _ids(low_floor.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert low_floor.high_kb == (0,)
    assert low_floor.zram_limit_kb == (0, 1_000)
    assert [r.free_floor_kb for r in low_floor.rows] == [2_700, 2_700, 2_700, 2_700]
    high_floor = mq.filter_grid(
        MetricCompare("free_floor_kb", ">=", MetricQuantile("free_floor_kb", 75))
    )
    assert _ids(high_floor.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(high_floor.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert high_floor.high_kb == (1_000, 1_600)
    assert high_floor.zram_limit_kb == (1_000,)
    assert high_floor.compress_ms_per_mb == (0.0, 5.12)
    assert [r.free_floor_kb for r in high_floor.rows] == [3_350, 3_350, 3_200, 3_200]
    top_floor = mq.filter_grid(
        MetricCompare("free_floor_kb", ">=", MetricQuantile("free_floor_kb", 90))
    )
    assert _ids(top_floor.rows) == (id(R[6]), id(R[7]))
    assert top_floor.high_kb == (1_000,)
    assert top_floor.zram_limit_kb == (1_000,)
    assert [r.free_floor_kb for r in top_floor.rows] == [3_350, 3_350]

    # 10) compress_ms（排序 0×10、3.0、4.5）：
    #     q50 = 0.0 → > q50 得行 7 / 11；q90（rank 11 → 3.0）>= 得行 7 / 11；q95（rank 12 → 4.5）>= 仅行 7；
    #     q80（rank 10 → 0.0）== 得行 0 ~ 6 / 8 / 9 / 10（10 行）
    nonzero_ms = mq.filter_grid(
        MetricCompare("compress_ms", ">", MetricQuantile("compress_ms", 50))
    )
    assert _ids(nonzero_ms.rows) == (id(R[7]), id(R[11]))
    assert nonzero_ms.high_kb == (1_000, 1_600)
    assert nonzero_ms.zram_limit_kb == (1_000,)
    assert nonzero_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in nonzero_ms.rows] == [4.5, 3.0]
    ge_90_ms = mq.filter_grid(
        MetricCompare("compress_ms", ">=", MetricQuantile("compress_ms", 90))
    )
    assert _ids(ge_90_ms.rows) == (id(R[7]), id(R[11]))
    assert ge_90_ms.high_kb == (1_000, 1_600)
    assert ge_90_ms.zram_limit_kb == (1_000,)
    assert ge_90_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in ge_90_ms.rows] == [4.5, 3.0]
    top_ms = mq.filter_grid(
        MetricCompare("compress_ms", ">=", MetricQuantile("compress_ms", 95))
    )
    assert _ids(top_ms.rows) == (id(R[7]),)
    assert _ids(top_ms.grid.points) == (id(GP[7]),)
    assert top_ms.high_kb == (1_000,)
    assert top_ms.zram_limit_kb == (1_000,)
    assert top_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in top_ms.rows] == [4.5]
    eq_zero_ms = mq.filter_grid(
        MetricCompare("compress_ms", "==", MetricQuantile("compress_ms", 80))
    )
    assert _ids(eq_zero_ms.rows) == tuple(id(R[i]) for i in (0, 1, 2, 3, 4, 5, 6, 8, 9, 10))
    assert eq_zero_ms.high_kb == (0, 1_000, 1_600)
    assert eq_zero_ms.zram_limit_kb == (0, 1_000)
    assert eq_zero_ms.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in eq_zero_ms.rows] == [0.0] * 10

    # 11) 空结果 / 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(
            lambda: mq.filter_grid(MetricCompare(MetricQuantile("compress_ms", 50), ">", 99))
        )
        == "按指标条件 quantile(compress_ms, 50) > 99 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">=", MetricQuantile("group.bg.high_kb", 50))
            )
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


def test_quantile_node_filter_on_global_whatif_and_report():
    """走查 HS：整机联动 CP 2×2 网格与 DI 3 行报告 —— `MetricQuantile` / criteria 子集 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills（排序 [1, 1, 2, 2]）：q50（rank 2 → 1.0）> 得前两点、>= 全留；q75（rank 3 → 2.0）>= 得前两点；
    #    q25（rank 1 → 1.0）<= 得后两点
    kills = res.filter_grid(
        MetricCompare("lmkd_kills", ">", MetricQuantile("lmkd_kills", 50))
    )
    assert isinstance(kills, MemcgGlobalWhatIfResult) and kills is not res
    assert _ids(kills.points) == (id(pts[0]), id(pts[1]))
    assert kills.axis_names == res.axis_names
    assert kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(kills) == [(800, 0), (800, 1000)]
    assert kills.values("lmkd_kills") == [2, 2]
    assert kills.values("lmkd_blocked_steps") == [0, 2]
    all_kills = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 50))
    )
    assert _ids(all_kills.points) == (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    assert all_kills.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert all_kills.values("lmkd_kills") == [2, 2, 1, 1]
    top_kills = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 75))
    )
    assert _ids(top_kills.points) == (id(pts[0]), id(pts[1]))
    assert top_kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert top_kills.values("lmkd_kills") == [2, 2]
    low_kills = res.filter_grid(
        MetricCompare("lmkd_kills", "<=", MetricQuantile("lmkd_kills", 25))
    )
    assert _ids(low_kills.points) == (id(pts[2]), id(pts[3]))
    assert low_kills.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert low_kills.values("lmkd_kills") == [1, 1]

    # 2) lmkd_blocked_steps（排序 [0, 2, 3, 3]）：q90（rank 4 → 3.0）>= 得后两点；q50（rank 2 → 2.0）> 得后两点、
    #    >= 得点 1 / 2 / 3；q25（rank 1 → 0.0）<= 仅 (800, 0)
    blocked_top = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricQuantile("lmkd_blocked_steps", 90))
    )
    assert _ids(blocked_top.points) == (id(pts[2]), id(pts[3]))
    assert blocked_top.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked_top) == [(850, 0), (850, 1000)]
    assert blocked_top.values("lmkd_blocked_steps") == [3, 3]
    assert blocked_top.values("lmkd_kills") == [1, 1]
    blocked_above = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", MetricQuantile("lmkd_blocked_steps", 50))
    )
    assert _ids(blocked_above.points) == (id(pts[2]), id(pts[3]))
    blocked_ge = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricQuantile("lmkd_blocked_steps", 50))
    )
    assert _ids(blocked_ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert _cp_params(blocked_ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert blocked_ge.values("lmkd_blocked_steps") == [2, 3, 3]
    assert blocked_ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    blocked_zero = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", "<=", MetricQuantile("lmkd_blocked_steps", 25))
    )
    assert _ids(blocked_zero.points) == (id(pts[0]),)
    assert blocked_zero.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0,)}
    assert blocked_zero.values("lmkd_blocked_steps") == [0]

    # 3) 与算术子表达式组合：lmkd_kills >= quantile(lmkd_kills, 25) + 1（1.0 + 1 = 2.0）→ 前两点
    combo = res.filter_grid(
        MetricCompare(
            "lmkd_kills", ">=", MetricBinary("+", MetricQuantile("lmkd_kills", 25), 1)
        )
    )
    assert _ids(combo.points) == (id(pts[0]), id(pts[1]))
    assert combo.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert combo.values("lmkd_kills") == [2, 2]

    # 4) criteria 子集重算：TIMEOUT=1000 子集 kills [2, 1]（排序 [1, 2]）→ q75（rank 2 → 2.0）-> 仅 (800, 1000)；
    #    q25（rank 1 → 1.0）→ 全 2 点
    sliced = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 75)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced.points) == (id(pts[1]),)
    assert sliced.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sliced) == [(800, 1000)]
    assert sliced.values("lmkd_kills") == [2]
    assert sliced.values("lmkd_blocked_steps") == [2]
    sliced_low = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 25)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_low.points) == (id(pts[1]), id(pts[3]))
    assert sliced_low.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (1_000,)}
    assert _cp_params(sliced_low) == [(800, 1000), (850, 1000)]
    assert sliced_low.values("lmkd_kills") == [2, 1]

    # 5) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricQuantile("lmkd_kills", 50), ">", 9)))
        == "按指标条件 quantile(lmkd_kills, 50) > 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 6) first_under_min_step 在 (800, 0) 为 None → 报 None 文案
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricQuantile("lmkd_kills", 50))
            )
        )
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    # 7) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", MetricQuantile("no_such_metric", 50))
            )
        )
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(lambda: res.filter_grid([]))
        == "filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）"
    )
    assert len(res) == 4
    assert _ids(res.points) == (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]

    # ---- 代价-收益报告：DI 3 行 ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    R = rep.rows
    GP = rep.grid.points

    # 8) lmkd_kills（排序 [1, 2, 2]）：q50（rank 2 → 2.0）>= 得行 0 / 1；> q50 空结果；q25（rank 1 → 1.0）<= 得行 2
    high_rows = rep.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 50))
    )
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
    assert (
        _val_err(
            lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">", MetricQuantile("lmkd_kills", 50)))
        )
        == "按指标条件 lmkd_kills > quantile(lmkd_kills, 50) 过滤后没有任何行（当前子报告共 3 行）"
    )
    low_rows = rep.filter_grid(
        MetricCompare("lmkd_kills", "<=", MetricQuantile("lmkd_kills", 25))
    )
    assert len(low_rows) == 1
    assert _ids(low_rows.rows) == (id(R[2]),)
    assert _ids(low_rows.grid.points) == (id(GP[2]),)
    assert low_rows.lmkd_kill_timeout_ms == (2_000,)
    assert low_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert [r.lmkd_kills for r in low_rows.rows] == [1]
    assert [r.lmkd_blocked_steps for r in low_rows.rows] == [3]

    # 9) lmkd_blocked_steps（排序 [0, 2, 3]）：q75（rank 3 → 3.0）>= 仅行 2；q50（rank 2 → 2.0）>= 行 1 / 2；
    #    q25（rank 1 → 0.0）<= 仅行 0
    blocked_rows = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricQuantile("lmkd_blocked_steps", 75))
    )
    assert len(blocked_rows) == 1
    assert _ids(blocked_rows.rows) == (id(R[2]),)
    assert _ids(blocked_rows.grid.points) == (id(GP[2]),)
    assert blocked_rows.lmkd_kill_timeout_ms == (2_000,)
    assert blocked_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert [r.lmkd_blocked_steps for r in blocked_rows.rows] == [3]
    blocked_ge_rows = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricQuantile("lmkd_blocked_steps", 50))
    )
    assert len(blocked_ge_rows) == 2
    assert _ids(blocked_ge_rows.rows) == (id(R[1]), id(R[2]))
    assert blocked_ge_rows.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in blocked_ge_rows.rows] == [2, 3]
    blocked_zero = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", "<=", MetricQuantile("lmkd_blocked_steps", 25))
    )
    assert len(blocked_zero) == 1
    assert _ids(blocked_zero.rows) == (id(R[0]),)
    assert blocked_zero.lmkd_kill_timeout_ms == (0,)
    assert [r.lmkd_blocked_steps for r in blocked_zero.rows] == [0]
    assert [r.lmkd_kills for r in blocked_zero.rows] == [2]

    # 10) 链式：行 1 / 2 子报告（kills [2, 1]，排序 [1, 2]）上 lmkd_kills >= q75（rank 2 → 2.0）→ 仅行 1；
    #     该单行子报告（blocked [2]）上 lmkd_blocked_steps >= q75（rank 1 → 2.0）→ 行 1 仍在
    chained = blocked_ge_rows.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricQuantile("lmkd_kills", 75))
    )
    assert chained is not blocked_ge_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[1]),)
    assert _ids(chained.grid.points) == (id(GP[1]),)
    assert chained.lmkd_kill_timeout_ms == (1_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000,)}
    assert chained.grid.values("lmkd_kills") == [2]
    assert chained.grid.values("lmkd_blocked_steps") == [2]
    chained_one = chained.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricQuantile("lmkd_blocked_steps", 75))
    )
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[1]),)
    assert chained_one.lmkd_kill_timeout_ms == (1_000,)
    assert (
        _val_err(lambda: blocked_ge_rows.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 2 行）"
    )

    # 11) 空结果文案（原报告 3 行 / 子报告 1 行）
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_kills", ">", MetricQuantile("lmkd_kills", 90))
            )
        )
        == "按指标条件 lmkd_kills > quantile(lmkd_kills, 90) 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained_one.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 12) 报错：未知指标 / 不在行摘要的 first_under_min_step / 空条件
    assert (
        _val_err(
            lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricQuantile("bogus", 50)))
        )
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricQuantile("lmkd_kills", 50))
            )
        )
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
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
