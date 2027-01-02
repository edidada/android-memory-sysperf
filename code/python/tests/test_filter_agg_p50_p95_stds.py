"""过滤表达式跨点聚合的口径族补全：`p50` / `p95`（最近秩整数分位）、样本标准差 `std_s`（除以 n − 1）与公开纯函数 `nearest_rank_percentile`（7.52；knowledge/04 第 4.37 节）。

7.51 给 `MetricAggregate` 追加了 `median` / `p90` / `std`，但 7.51 报告 §6 遗留仍挂着「聚合仍缺 `p50` / `p95` 与样本
标准差（除以 n − 1），通用分位只有 `p90` 一个最近秩特例」。7.52 在 `memcg_global_filter` 补齐这一族：

- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`
  （顺序即报错可选列表；未知函数名文案的可选列表演进为十一个，旧测试拿 `'p95'` 当未知示例的断言同步改成 `'p99'`）；
- `p50` / `p90` / `p95` 同属 `_AGG_PERCENTILES = {"p50": 50, "p90": 90, "p95": 95}`，统一走新增的公开纯函数
  `nearest_rank_percentile(numbers, q)`：`rank = (q * n + 99) // 100`（整数运算 = `ceil(q * n / 100)`，1 起计）、
  取升序后第 `rank - 1` 个，恒返回 `float`；`p50` 即下中位数（偶数个取较小的中间数，`[2, 4, 4, 4, 5, 5, 7, 9] → 4.0`，
  与 `median` 的 `4.5` 不同）、`p95` 在 `n <= 19` 时等于最大值（`n == 20` 取第 19 小、`n == 21` 取第 20 小）；
- `std_s`（样本标准差）：`sqrt(Σ(x − mean)² / (n − 1))`（贝塞尔校正），数值个数只有 1 个时报
  `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；
- `nearest_rank_percentile(numbers, q)`：`q` 必须为 1 ~ 100 的整数（`bool` 不算，否则报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`）；
  `numbers` 接受任意可迭代的数值序列（`bool` / 非数值 / `NaN` 报 `分位序列里的取值 ... 不是数值`，空序列报 `分位序列不能为空`）；
- 三者沿用原有取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报「没有任何数值（共 N 个点）」）；
  构造期校验顺序 / 字段 / `==` / `hash` / 描述 `名(指标)` / 归一 / `compute_aggregates` 单趟去重 / 六个 `filter_grid` 一行不改。

走查 HO ~ HS：
- HO 纯层：十一元组、`_AGG_PERCENTILES` 与六模块同导出、构造 / 嵌套、未知函数名（`'mode'` / `'P50'` / `'P95'` /
  `'Std_s'` / `'STD_S'` / `'p99'` / `'p50 '` / `'std '` / `None` / `['p50']`）新文案、指标名报错与「先函数名后指标名」、
  直接当条件被拒；`nearest_rank_percentile` 任意 `q` 与全部报错；8 点统计表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` →
  `p50 4.0 / p95 9.0 / std_s sqrt(32 / 7)`（对比 `median 4.5 / std 2.0`）；`p50` 最近秩 `n = 1 ~ 12` 期望
  `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]`、`p90` 旧序列不变、`p95` `n = 1 ~ 12` 恒为最大值、`n = 19 / 20 / 21` 边界；
  `std_s` `[1, 2, 3, 4] == sqrt(5 / 3)`、`[5, 5, 5] == 0.0`、`[1, 3] == sqrt(2)`、`[0, 0, 6] == sqrt(12)`、跳过 `None`；
  单数值 / 空候选集 / `bool` / 非数值 / `NaN` 报错；`compute_aggregates` 顺序 / 去重 / 单趟调用计数 / 无聚合不遍历 `points` /
  无上下文报错；合成 3 点表 `a(kills 4, steps 2, free 10)` / `b(0, 5, 3)` / `c(2.5, 2, 5)` 上 9 条过滤与 `std` vs `std_s` 区分；
- HP 走查 D 2×2 `lmkd_whatif`：`reclaimed_file_kb > p50` → P2 / P3、`<= p50` → P0 / P1、`>= p95` → P2 / P3、
  `kills > p50` → 仅 P0、`kills >= p50` 全留 / `>= p95` → 仅 P0、`backpressure_steps >= p95` → P2 / P3、
  `std_s(backpressure_steps) >= 1.15` 全留而 `std(...) >= 1.15` 空、`avg - std_s` 空结果文案、四种写法等价、空结果
  `p95(kills) > 9`、`std_s(first_kill_step)` 只剩 1 个数值报错、`first_kill_step` 的 `None` 报错、未知指标 / `[]` / 原网格不变；
- HQ 走查 O 6 点与走查 P 6 点 `memcg_whatif`：O `throttled_steps > p50` → O2 / O3 / O4、`>= p95` → O2、
  `free_kb >= p50` → O2 ~ O5、`>= p95` → O3、`swapped_kb >= p95` → O3、`>= avg` → O3 / O5、`std_s(throttled) >= 1.26`
  全留而 `std(...) >= 1.26` 空、空结果 `p95(throttled) > 9`、未知指标；P `oom_kills_total >= p50` 全留 / `> p50` → P2 / P3、
  `>= p95` → P2 / P3、`free_kb >= p50` → P1 / P2 / P3 / P5、`>= p95` → P3、`<= p50 - 100` → P0 / P4、
  `>= avg + std_s`（≈ 3458.35）→ P3、`std_s(oom_kills_total) >= 0.5` 全留 / `> 1` 空、`first_oom_kill_step` 的 `None` 报错；
- HR 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB `peak_some >= p50`（26.0）→ B / C / D
  而 `>= median`（28.0）→ C / D、`> p50` → C / D、`<= p50` → A / B、`>= p95` → D、`avg ± std_s`、`backpressure_steps <= p50`
  → C / D、`>= p95` → A / B、`std_s >= 0.55` 全留而 `std >= 0.55` 空、`std_s(compress_ms) == 0` 全留、空结果 /
  `zram_compress_order` 非数值 / 未知指标 / 旧写法 / 原报告不变；Q `total_reclaimed_kb > p50` → 行 6 / 7 / 10 / 11、
  `== p50` → 行 4 / 5 / 8 / 9、`>= p95` → 行 6 / 7、`free_floor_kb <= p50 - 100` → 行 0 ~ 3、`>= p95` → 行 6 / 7、
  `compress_ms > p50` → 行 7 / 11、`>= p95` → 仅行 7、`>= avg + 2.5 * std_s` → 仅行 7、`std_s(compress_ms) >= 1.49` 全 12 行、
  空结果 / 未知指标 / 原报告不变；
- HS 整机联动两层：CP 2×2 `lmkd_kills > p50` → 前两点、`>= p50` 全留、`>= p95` → 前两点、`lmkd_blocked_steps >= p95`
  → 后两点、`> p50` → 后两点、`>= p50` → 点 1 / 2 / 3、`std_s(lmkd_blocked_steps) >= 1.4` 全留而 `std(...) >= 1.4` 空、
  `avg - std_s` 空结果文案而 `avg - std` → 后两点、criteria 子集 `p50` 全 2 点 / `p95` → 仅 (800, 1000)、空结果
  `p95(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错、未知指标、原网格不变；DI 3 行报告 `lmkd_kills >= p50` → 行 0 / 1、
  `> p50` 空、`lmkd_blocked_steps >= p95` → 行 2、`>= p50` → 行 1 / 2、链式 `lmkd_kills >= p50` → 行 2 仍在、
  链式 `>= p95` → 行 2、链式 `std_s` 单数值报错、`lmkd_kills <= avg - std_s` → 仅行 2、`std_s(lmkd_kills) >= 0.5` 全 3 行而
  `std(...) >= 0.5` 空、空结果（原报告 3 行 / 子报告 1 行）、未知指标 / `first_under_min_step` / `[]`、原报告不变。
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


def test_p50_p95_stds_pure_layer():
    """走查 HO：`p50` / `p95` / `std_s` 与 `nearest_rank_percentile` 的构造、求值、归一、描述与过滤纯层行为。"""
    a, b, c = pts3 = _arith_points()

    # 1) 常量与六个模块导出同一对象
    assert FILTER_AGG_FUNCS == (
        "min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s",
    )
    assert mgf._AGG_PERCENTILES == {"p50": 50, "p90": 90, "p95": 95}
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

    # 2) 节点构造 / 字段 / eq / hash / repr / 嵌套
    p50_kills = MetricAggregate("p50", "kills")
    assert (p50_kills.name, p50_kills.metric) == ("p50", "kills")
    assert MetricAggregate("p50", "kills") == p50_kills
    assert hash(MetricAggregate("p50", "kills")) == hash(p50_kills)
    assert p50_kills != MetricAggregate("p95", "kills")
    assert p50_kills != MetricAggregate("p50", "steps")
    assert MetricAggregate("p95", "kills") != MetricAggregate("p90", "kills")
    assert MetricAggregate("std_s", "kills") != MetricAggregate("std", "kills")
    assert repr(MetricAggregate("std_s", "free")) == "MetricAggregate(name='std_s', metric='free')"
    assert len(
        {
            MetricAggregate("p50", "kills"),
            MetricAggregate("p50", "kills"),
            MetricAggregate("std_s", "kills"),
        }
    ) == 2
    for name in ("p50", "p95", "std_s"):
        node = MetricAggregate(name, "kills")
        assert (node.name, node.metric) == (name, "kills")
    nested = MetricCompare(
        MetricBinary("+", MetricAggregate("p50", "kills"), MetricAggregate("std_s", "kills")), ">=", 1
    )
    assert nested.left.op == "+"
    assert nested.left.left == MetricAggregate("p50", "kills")
    assert nested.left.right == MetricAggregate("std_s", "kills")
    call_node = MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("p95", "kills")))
    assert call_node.args[0].right == MetricAggregate("p95", "kills")

    # 3) 构造校验与报错文案（先聚合函数名、再指标名）
    unknown_tail = f"（可选: {AGG_OPTIONS}）"
    assert _val_err(lambda: MetricAggregate("mode", "kills")) == f"未知聚合函数 'mode'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("P50", "kills")) == f"未知聚合函数 'P50'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("P95", "kills")) == f"未知聚合函数 'P95'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("Std_s", "kills")) == f"未知聚合函数 'Std_s'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("STD_S", "kills")) == f"未知聚合函数 'STD_S'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("p99", "kills")) == f"未知聚合函数 'p99'{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("p50 ", "kills")) == f"未知聚合函数 'p50 '{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("std ", "kills")) == f"未知聚合函数 'std '{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(None, "kills")) == f"未知聚合函数 None{unknown_tail}"
    assert _val_err(lambda: MetricAggregate(["p50"], "kills")) == f"未知聚合函数 ['p50']{unknown_tail}"
    assert _val_err(lambda: MetricAggregate("bogus", "")) == f"未知聚合函数 'bogus'{unknown_tail}"
    for bad_metric in ("", None, 5, ["kills"]):
        assert (
            _val_err(lambda m=bad_metric: MetricAggregate("p50", m))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad_metric!r}"
        )
        assert (
            _val_err(lambda m=bad_metric: MetricAggregate("std_s", m))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad_metric!r}"
        )

    # 4) 直接当条件被拒（直接 / 嵌 all / 嵌 not / 序列）
    for name in ("p50", "p95", "std_s"):
        node = MetricAggregate(name, "kills")
        msg = f"聚合节点 {name}(kills) 不能直接作为过滤条件，请用 MetricCompare 比较"
        assert _val_err(lambda n=node: mgf.normalize_filter(n)) == msg
        assert _val_err(lambda n=node: mgf.normalize_filter({"all": [n]})) == msg
        assert _val_err(lambda n=node: mgf.normalize_filter(MetricNot(n))) == msg
        assert (
            _val_err(lambda n=node: mgf.normalize_filter([n]))
            == f"指标条件元组必须是 (metric, op, value) 三元组，得到 {[node]!r}"
        )
        assert mgf.check_filter_expr(MetricCompare(node, ">=", 1)) == MetricCompare(node, ">=", 1)

    # 5) 描述
    assert describe_filter(MetricCompare(MetricAggregate("p50", "kills"), ">=", 1)) == "p50(kills) >= 1"
    assert describe_filter(MetricCompare("kills", ">=", MetricAggregate("p95", "kills"))) == "kills >= p95(kills)"
    assert (
        describe_filter(MetricCompare("free_kb", "<=", MetricAggregate("std_s", "free_kb")))
        == "free_kb <= std_s(free_kb)"
    )
    assert (
        describe_filter(
            MetricCompare(
                "kills",
                ">=",
                MetricBinary("-", MetricAggregate("p50", "kills"), MetricAggregate("std_s", "kills")),
            )
        )
        == "kills >= (p50(kills) - std_s(kills))"
    )
    assert (
        describe_filter(MetricCompare(MetricAggregate("p50", "kills"), ">", MetricAggregate("median", "kills")))
        == "p50(kills) > median(kills)"
    )
    assert (
        describe_filter(
            MetricAll(
                [
                    MetricCompare("kills", ">", MetricAggregate("p50", "kills")),
                    MetricCompare("free", ">=", MetricAggregate("p95", "free")),
                ]
            )
        )
        == "kills > p50(kills) 且 free >= p95(free)"
    )
    assert (
        describe_filter(MetricNot(MetricCompare("kills", ">", MetricAggregate("std_s", "kills"))))
        == "非(kills > std_s(kills))"
    )
    assert (
        describe_filter(
            MetricCompare(
                "compress_ms",
                ">=",
                MetricBinary("+", MetricAggregate("avg", "compress_ms"), MetricBinary("*", 2.5, MetricAggregate("std_s", "compress_ms"))),
            )
        )
        == "compress_ms >= (avg(compress_ms) + (2.5 * std_s(compress_ms)))"
    )

    # 6) nearest_rank_percentile：公开纯函数，任意整数 q（1 ~ 100）
    assert mgf.nearest_rank_percentile is nearest_rank_percentile
    assert nearest_rank_percentile([1, 2, 3, 4], 50) == 2.0
    assert nearest_rank_percentile([1, 2, 3, 4], 75) == 3.0
    assert nearest_rank_percentile([1, 2, 3, 4], 100) == 4.0
    assert nearest_rank_percentile([1, 2, 3, 4], 1) == 1.0
    assert nearest_rank_percentile([1, 2, 3, 4], 25) == 1.0
    assert nearest_rank_percentile([30, 10, 20], 75) == 30.0
    assert nearest_rank_percentile([10.0], 95) == 10.0
    assert isinstance(nearest_rank_percentile([3, 1, 2], 50), float)
    assert nearest_rank_percentile((x for x in [7, 1, 5, 3]), 90) == 7.0
    src = [5, 1, 3]
    assert nearest_rank_percentile(src, 50) == 3.0 and src == [5, 1, 3]
    for bad_q in (0, 101, -1, True, False, 90.0, 1.0, "90", None):
        assert (
            _val_err(lambda q=bad_q: nearest_rank_percentile([1, 2], q))
            == f"分位 q 必须是 1 ~ 100 的整数，得到 {bad_q!r}"
        )
    # 先校验 q 再遍历序列
    assert _val_err(lambda: nearest_rank_percentile([], 0)) == "分位 q 必须是 1 ~ 100 的整数，得到 0"
    assert _val_err(lambda: nearest_rank_percentile([], 50)) == "分位序列不能为空"
    assert _val_err(lambda: nearest_rank_percentile((), 90)) == "分位序列不能为空"
    for bad_val in (True, False, "x", None, float("nan")):
        assert (
            _val_err(lambda v=bad_val: nearest_rank_percentile([1, v], 50))
            == f"分位序列里的取值 {bad_val!r} 不是数值"
        )

    # 7) 8 点统计表 v = [2, 4, 4, 4, 5, 5, 7, 9]：p50 是下中位数 4.0（median 4.5）；p95 n = 8 即最大值；
    #    std_s = sqrt(32 / 7)（总体 std 2.0）
    v8 = [2, 4, 4, 4, 5, 5, 7, 9]
    pts8 = _stat_points(v8)
    assert _agg("avg", pts8) == 5.0
    assert _agg("median", pts8) == 4.5
    assert _agg("p50", pts8) == 4.0
    assert _agg("p90", pts8) == 9.0
    assert _agg("p95", pts8) == 9.0
    assert _agg("std", pts8) == 2.0
    assert _agg("std_s", pts8) == math.sqrt(32.0 / 7.0)
    assert isinstance(_agg("p50", pts8), float) and isinstance(_agg("std_s", pts8), float)
    assert nearest_rank_percentile(v8, 50) == _agg("p50", pts8) == 4.0
    assert nearest_rank_percentile(v8, 90) == _agg("p90", pts8) == 9.0
    assert nearest_rank_percentile(v8, 95) == _agg("p95", pts8) == 9.0

    # 8) 最近秩序列：p50（下中位数）n = 1 ~ 12、p90 旧序列不变、p95 n <= 19 恒为最大值
    seq50 = [_agg("p50", _stat_points(list(range(1, n + 1)))) for n in range(1, 13)]
    assert seq50 == [1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 4.0, 5.0, 5.0, 6.0, 6.0]
    seq90 = [_agg("p90", _stat_points(list(range(1, n + 1)))) for n in range(1, 13)]
    assert seq90 == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 9.0, 10.0, 11.0]
    seq95 = [_agg("p95", _stat_points(list(range(1, n + 1)))) for n in range(1, 13)]
    assert seq95 == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0]
    assert _agg("p50", _stat_points(list(range(12, 0, -1)))) == 6.0
    assert _agg("p95", _stat_points(list(range(12, 0, -1)))) == 12.0
    # p95 边界：n == 19 还是最大值 19；n == 20 → rank 19 → 19；n == 21 → rank 20 → 20
    assert _agg("p95", _stat_points(list(range(1, 20)))) == 19.0
    assert _agg("p95", _stat_points(list(range(1, 21)))) == 19.0
    assert _agg("p95", _stat_points(list(range(1, 22)))) == 20.0
    # p50 边界：n == 20 → rank 10 → 10.0；n == 21 → rank 11 → 11.0
    assert _agg("p50", _stat_points(list(range(1, 21)))) == 10.0
    assert _agg("p50", _stat_points(list(range(1, 22)))) == 11.0
    # 重复值 / 负值 / 单点 / 跳过 None
    assert _agg("p50", _stat_points([7])) == 7.0
    assert _agg("p95", _stat_points([7])) == 7.0
    assert _agg("p50", _stat_points([-5, 1])) == -5.0
    assert _agg("p95", _stat_points([-5, 1])) == 1.0
    assert _agg("p50", _stat_points([3, 3, 3, 3])) == 3.0
    assert _agg("p50", _stat_points([None, 4, None, 8])) == 4.0
    assert _agg("p95", _stat_points([None, 4, None, 8])) == 8.0

    # 9) 样本标准差 std_s
    assert _agg("std_s", _stat_points([1, 2, 3, 4])) == math.sqrt(5.0 / 3.0)
    assert _agg("std", _stat_points([1, 2, 3, 4])) == math.sqrt(1.25)
    assert _agg("std_s", _stat_points([4, 3, 2, 1])) == math.sqrt(5.0 / 3.0)
    assert _agg("std_s", _stat_points([5, 5, 5])) == 0.0
    assert _agg("std_s", _stat_points([1, 3])) == math.sqrt(2.0)
    assert _agg("std", _stat_points([1, 3])) == 1.0
    assert _agg("std_s", _stat_points([0, 0, 6])) == math.sqrt(12.0)
    assert _agg("std", _stat_points([0, 0, 6])) == math.sqrt(8.0)
    assert _agg("std_s", _stat_points([None, 5, None, 9])) == math.sqrt(8.0)

    # 10) 空候选集 / 单数值 / bool / 非数值 / NaN（p50 / p95 / std_s 各自文案）
    for name in ("p50", "p95", "std_s"):
        assert (
            _val_err(lambda n=name: _agg(n, []))
            == f"聚合函数 {name!r} 的指标 'v' 在候选点集里没有任何数值（共 0 个点）"
        )
        assert (
            _val_err(lambda n=name: _agg(n, _stat_points([None, None, None])))
            == f"聚合函数 {name!r} 的指标 'v' 在候选点集里没有任何数值（共 3 个点）"
        )
        assert (
            _val_err(lambda n=name: compute_aggregates(
                MetricCompare(MetricAggregate(n, "nil"), ">=", 0), pts3, metric_getter=_synth_getter
            ))
            == f"聚合函数 {name!r} 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）"
        )
        assert (
            _val_err(lambda n=name: compute_aggregates(
                MetricCompare(MetricAggregate(n, "flag"), ">=", 0), pts3, metric_getter=_synth_getter
            ))
            == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
        )
        assert (
            _val_err(lambda n=name: compute_aggregates(
                MetricCompare(MetricAggregate(n, "text"), ">=", 0), pts3, metric_getter=_synth_getter
            ))
            == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
        )
        assert (
            _val_err(lambda n=name: compute_aggregates(
                MetricCompare(MetricAggregate(n, "nan"), ">=", 0), pts3, metric_getter=_synth_getter
            ))
            == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
        )
        assert (
            _val_err(lambda n=name: compute_aggregates(
                MetricCompare(MetricAggregate(n, "bogus"), ">=", 0), pts3, metric_getter=_synth_getter
            ))
            == "未知指标 'bogus'"
        )
    # 只有 1 个数值：p50 / p95 可行，std_s 专属报错
    assert _agg("p50", _stat_points([7])) == 7.0
    assert _agg("p95", _stat_points([None, 5, None])) == 5.0
    assert (
        _val_err(lambda: _agg("std_s", _stat_points([7])))
        == "聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    assert (
        _val_err(lambda: _agg("std_s", _stat_points([None, 5, None])))
        == "聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )

    # 11) compute_aggregates：首次出现顺序 / 去重 / 单趟计数 / 无聚合不遍历 points
    p50_node = MetricAggregate("p50", "kills")
    p95_node = MetricAggregate("p95", "kills")
    stds_node = MetricAggregate("std_s", "kills")
    multi_expr = MetricCompare(
        MetricBinary("+", p50_node, MetricBinary("+", p95_node, MetricBinary("+", stds_node, p50_node))),
        ">=",
        0,
    )
    got = compute_aggregates(multi_expr, pts3, metric_getter=_synth_getter)
    assert list(got) == [p50_node, p95_node, stds_node]
    assert got[p50_node] == P50_KILLS_3
    assert got[p95_node] == P95_KILLS_3
    assert math.isclose(got[stds_node], STD_S_KILLS_3, rel_tol=1e-12)

    calls = []

    def counting_getter(point, metric):
        calls.append((point.name, metric))
        return _synth_getter(point, metric)

    counted = compute_aggregates(multi_expr, pts3, metric_getter=counting_getter)
    assert list(counted) == [p50_node, p95_node, stds_node]
    # 每个不同聚合节点只扫一遍 3 个候选点：3 个节点 × 3 点 = 9 次取值（重复出现的 p50 不再求值）
    assert len(calls) == 9

    def _boom():
        raise AssertionError("无聚合时不应遍历 points")
        yield  # pragma: no cover

    assert compute_aggregates(MetricCompare("kills", ">=", 1), _boom(), metric_getter=_synth_getter) == {}
    assert compute_aggregates(None, _boom(), metric_getter=_synth_getter) == {}
    assert compute_aggregates([], _boom(), metric_getter=_synth_getter) == {}

    # 12) 无求值上下文 / 有上下文的 _arith_value
    for name in ("p50", "p95", "std_s"):
        agg = MetricAggregate(name, "kills")
        assert (
            _val_err(lambda x=agg: _arith_value(x, a, _synth_getter, None))
            == f"聚合函数 {name}(kills) 需要在候选点集上求值{NO_CONTEXT}"
        )
        assert (
            _val_err(lambda x=agg: _arith_value(x, a, _synth_getter, {}))
            == f"聚合函数 {name}(kills) 需要在候选点集上求值{NO_CONTEXT}"
        )
    ctx = compute_aggregates(multi_expr, pts3, metric_getter=_synth_getter)
    assert list(ctx) == [p50_node, p95_node, stds_node]
    assert math.isclose(_arith_value(stds_node, a, _synth_getter, ctx), STD_S_KILLS_3, rel_tol=1e-12)
    assert _arith_value(p50_node, a, _synth_getter, ctx) == P50_KILLS_3
    assert _arith_value(p95_node, a, _synth_getter, ctx) == P95_KILLS_3

    # 13) 合成 3 点表上的过滤（kills [4, 0, 2.5] / steps [2, 5, 2] / free [10, 3, 5]）
    def keep(where):
        return filter_by_metrics(pts3, where, metric_getter=_synth_getter)

    assert keep(MetricCompare("kills", ">=", MetricAggregate("p50", "kills"))) == (a, c)
    assert keep(MetricCompare("kills", ">", MetricAggregate("p50", "kills"))) == (a,)
    assert keep(MetricCompare("kills", ">=", MetricAggregate("p95", "kills"))) == (a,)
    assert keep(MetricCompare("free", "<=", MetricAggregate("p50", "free"))) == (b, c)
    assert keep(MetricCompare("steps", ">=", MetricAggregate("p95", "steps"))) == (b,)
    # kills <= avg - std_s（13/6 − sqrt(49/12) ≈ 0.1459）→ 仅 b（0）
    tail_s = MetricCompare(
        "kills",
        "<=",
        MetricBinary("-", MetricAggregate("avg", "kills"), MetricAggregate("std_s", "kills")),
    )
    assert keep(tail_s) == (b,)
    # abs(kills - avg(kills)) >= std_s(kills)：a |4 − 13/6| = 1.8333 < 2.0207 不够；b 2.1667 过 → b
    # 若错用总体标准差 std(kills) ≈ 1.6499，a 也会过 → (a, b)（区分 std 与 std_s）
    spread_s = MetricCompare(
        MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("avg", "kills"))),
        ">=",
        MetricAggregate("std_s", "kills"),
    )
    assert keep(spread_s) == (b,)
    spread_pop = MetricCompare(
        MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("avg", "kills"))),
        ">=",
        MetricAggregate("std", "kills"),
    )
    assert keep(spread_pop) == (a, b)
    # abs(kills - p50(kills)) >= 1.5：a |4 − 2.5| = 1.5 / b |0 − 2.5| = 2.5 → a / b（c 的 0 不够）
    assert keep(
        MetricCompare(
            MetricCall("abs", MetricBinary("-", "kills", MetricAggregate("p50", "kills"))), ">=", 1.5
        )
    ) == (a, b)
    # MetricAll：kills > p50(kills)（> 2.5）且 free >= p50(free)（>= 5.0）→ 仅 a
    assert keep(
        MetricAll(
            [
                MetricCompare("kills", ">", MetricAggregate("p50", "kills")),
                MetricCompare("free", ">=", MetricAggregate("p50", "free")),
            ]
        )
    ) == (a,)
    # 归一写法等价：直接 / {"all": [node]} / [node] / 双重取反
    node = MetricCompare("kills", ">=", MetricAggregate("p50", "kills"))
    for variant in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        assert keep(variant) == (a, c)
    # count 口径不变；原表 3 点不变
    assert keep(MetricCompare(MetricAggregate("count", "text"), "==", 3)) == (a, b, c)
    assert [p.name for p in pts3] == ["a", "b", "c"]
    assert [p.summary["kills"] for p in pts3] == [4, 0, 2.5]


def test_p50_p95_stds_filter_on_walkthrough_d_lmkd():
    """走查 HP：走查 D 2×2 网格的 `p50` / `p95` / `std_s` 过滤。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.axis_names == (SOME, THRASH)
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    p0, p1, p2, p3 = res.points

    # 1) reclaimed_file_kb > p50(reclaimed_file_kb)（下中位数 600.0）→ P2 / P3
    above = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">", MetricAggregate("p50", "reclaimed_file_kb"))
    )
    assert isinstance(above, WhatIfResult) and above is not res
    assert _ids(above.points) == (id(p2), id(p3))
    assert above.axis_names == res.axis_names
    assert above.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert above.values("reclaimed_file_kb") == [800, 800]
    assert above.values("kills") == [0, 0]

    # 2) reclaimed_file_kb <= p50(reclaimed_file_kb)（600.0）→ P0 / P1
    #    （对比 7.51 的 median = (600 + 800) / 2 = 700：<= median 也含 P2 / P3，p50 更严）
    low = res.filter_grid(
        MetricCompare("reclaimed_file_kb", "<=", MetricAggregate("p50", "reclaimed_file_kb"))
    )
    assert _ids(low.points) == (id(p0), id(p1))
    assert low.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert low.values("reclaimed_file_kb") == [600, 600]

    # 3) reclaimed_file_kb >= p95(reclaimed_file_kb)（n = 4 → rank 4 → 最大值 800.0）→ P2 / P3
    top = res.filter_grid(
        MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("p95", "reclaimed_file_kb"))
    )
    assert _ids(top.points) == (id(p2), id(p3))
    assert top.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert top.values("reclaimed_file_kb") == [800, 800]

    # 4) kills > p50(kills)（排序 [0, 0, 0, 1] → rank 2 → 0.0）→ 仅 P0（kills 1）
    more = res.filter_grid(MetricCompare("kills", ">", MetricAggregate("p50", "kills")))
    assert _ids(more.points) == (id(p0),)
    assert more.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert more.values("kills") == [1]
    assert more.values("first_kill_step") == [2]

    # 5) kills >= p50(kills)（0.0）→ 全 4 点；kills >= p95(kills)（1.0）→ 仅 P0
    all_kills = res.filter_grid(MetricCompare("kills", ">=", MetricAggregate("p50", "kills")))
    assert _ids(all_kills.points) == (id(p0), id(p1), id(p2), id(p3))
    assert all_kills.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert all_kills.values("kills") == [1, 0, 0, 0]
    top_kills = res.filter_grid(MetricCompare("kills", ">=", MetricAggregate("p95", "kills")))
    assert _ids(top_kills.points) == (id(p0),)
    assert top_kills.values("kills") == [1]

    # 6) backpressure_steps >= p95(backpressure_steps)（2.0）→ P2 / P3
    heavy_bp = res.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricAggregate("p95", "backpressure_steps"))
    )
    assert _ids(heavy_bp.points) == (id(p2), id(p3))
    assert heavy_bp.values("backpressure_steps") == [2, 2]

    # 7) std_s(backpressure_steps)（[0, 0, 2, 2] → 均值 1、平方和 4、除以 3 → sqrt(4 / 3) ≈ 1.1547）>= 1.15 → 全 4 点；
    #    总体标准差 std 只有 1.0，同一阈值 1.15 会空 → 证明 std_s 除以 n − 1
    spread_s = res.filter_grid(MetricCompare(MetricAggregate("std_s", "backpressure_steps"), ">=", 1.15))
    assert _ids(spread_s.points) == (id(p0), id(p1), id(p2), id(p3))
    assert spread_s.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert spread_s.values("backpressure_steps") == [0, 0, 2, 2]
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricAggregate("std", "backpressure_steps"), ">=", 1.15))
        )
        == "按指标条件 std(backpressure_steps) >= 1.15 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 8) reclaimed_file_kb <= avg - std_s（700 − sqrt(40000 / 3) ≈ 584.53）：600 都不过 → 空结果文案
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(
                    "reclaimed_file_kb",
                    "<=",
                    MetricBinary(
                        "-",
                        MetricAggregate("avg", "reclaimed_file_kb"),
                        MetricAggregate("std_s", "reclaimed_file_kb"),
                    ),
                )
            )
        )
        == "按指标条件 reclaimed_file_kb <= (avg(reclaimed_file_kb) - std_s(reclaimed_file_kb)) 过滤后没有任何点（当前网格共 4 个点）"
    )

    # 9) 四种写法等价：直接节点 / {"all": [node]} / [node] / 双重取反 → 全 4 点
    node = MetricCompare("kills", ">=", MetricAggregate("p50", "kills"))
    for got in (
        res.filter_grid(node),
        res.filter_grid({"all": [node]}),
        res.filter_grid([node]),
        res.filter_grid(MetricNot(MetricNot(node))),
    ):
        assert got is not res
        assert _ids(got.points) == (id(p0), id(p1), id(p2), id(p3))
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}

    # 10) 空结果文案：p95(kills) > 9
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricAggregate("p95", "kills"), ">", 9)))
        == "按指标条件 p95(kills) > 9 过滤后没有任何点（当前网格共 4 个点）"
    )
    # 11) std_s(first_kill_step)：跳过 None 后只剩 1 个数值（2）→ 专属报错
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("std_s", "first_kill_step"), ">=", 0)
            )
        )
        == "聚合函数 'std_s' 的指标 'first_kill_step' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    # p50(first_kill_step) 只剩 1 个数值 2.0 可求值，但逐点比较在 P1 的 None 上报错
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_kill_step", ">=", MetricAggregate("p50", "first_kill_step"))
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    # 12) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("reclaimed_file_kb", ">=", MetricAggregate("p50", "nope"))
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


def test_p50_p95_stds_filter_on_walkthrough_o_and_p_memcg():
    """走查 HQ：走查 O（bg.high × zram）与走查 P（app.max × compress_ratio）的 `p50` / `p95` / `std_s` 过滤。"""
    res = _walk_o_grid()
    assert len(res) == 6
    assert res.axis_names == (BG_HIGH, ZRAM)
    assert res.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert res.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert res.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    o0, o1, o2, o3, o4, o5 = res.points

    # 1) throttled_steps > p50（排序 [0, 0, 0, 1, 2, 3] → rank 3 → 0.0）→ O2 / O3 / O4
    throttled = res.filter_grid(
        MetricCompare("group.bg.throttled_steps", ">", MetricAggregate("p50", "group.bg.throttled_steps"))
    )
    assert isinstance(throttled, MemcgWhatIfResult) and throttled is not res
    assert _ids(throttled.points) == (id(o2), id(o3), id(o4))
    assert throttled.axis_names == res.axis_names
    assert throttled.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert throttled.values("group.bg.throttled_steps") == [3, 1, 2]
    assert throttled.values("group.bg.swapped_kb") == [0, 900, 0]

    # 2) throttled_steps >= p95（n = 6 → rank 6 → 最大值 3.0）→ 仅 O2
    throttled_top = res.filter_grid(
        MetricCompare(
            "group.bg.throttled_steps", ">=", MetricAggregate("p95", "group.bg.throttled_steps")
        )
    )
    assert _ids(throttled_top.points) == (id(o2),)
    assert throttled_top.axis_values == {BG_HIGH: (1_000,), ZRAM: (0,)}
    assert throttled_top.values("group.bg.throttled_steps") == [3]

    # 3) free_kb >= p50（排序 [2700, 2700, 2900, 2900, 3200, 3350] → rank 3 → 2900.0）→ O2 ~ O5
    free_high = res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p50", "free_kb")))
    assert _ids(free_high.points) == (id(o2), id(o3), id(o4), id(o5))
    assert free_high.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert free_high.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 4) free_kb >= p95（3350.0）→ 仅 O3
    free_top = res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p95", "free_kb")))
    assert _ids(free_top.points) == (id(o3),)
    assert free_top.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert free_top.values("free_kb") == [3_350]

    # 5) swapped_kb >= p95（排序 [0, 0, 0, 0, 600, 900] → 900.0）→ 仅 O3
    swapped_top = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">=", MetricAggregate("p95", "group.bg.swapped_kb"))
    )
    assert _ids(swapped_top.points) == (id(o3),)
    assert swapped_top.axis_values == {BG_HIGH: (1_000,), ZRAM: (1_000,)}
    assert swapped_top.values("group.bg.swapped_kb") == [900]

    # 6) swapped_kb >= avg（1500 / 6 = 250）→ O3 / O5
    swapped_avg = res.filter_grid(
        MetricCompare("group.bg.swapped_kb", ">=", MetricAggregate("avg", "group.bg.swapped_kb"))
    )
    assert _ids(swapped_avg.points) == (id(o3), id(o5))
    assert swapped_avg.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert swapped_avg.values("group.bg.swapped_kb") == [900, 600]

    # 7) std_s(throttled_steps)（[0, 0, 3, 1, 2, 0] → 均值 1、平方和 8、除以 5 → sqrt(1.6) ≈ 1.2649）>= 1.26 → 全 6 点；
    #    总体 std = sqrt(8 / 6) ≈ 1.1547 < 1.26 → 空结果
    spread = res.filter_grid(
        MetricCompare(MetricAggregate("std_s", "group.bg.throttled_steps"), ">=", 1.26)
    )
    assert _ids(spread.points) == (id(o0), id(o1), id(o2), id(o3), id(o4), id(o5))
    assert spread.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert spread.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("std", "group.bg.throttled_steps"), ">=", 1.26)
            )
        )
        == "按指标条件 std(group.bg.throttled_steps) >= 1.26 过滤后没有任何点（当前网格共 6 个点）"
    )

    # 8) 空结果文案：p95(group.bg.throttled_steps) > 9
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("p95", "group.bg.throttled_steps"), ">", 9)
            )
        )
        == "按指标条件 p95(group.bg.throttled_steps) > 9 过滤后没有任何点（当前网格共 6 个点）"
    )
    # 9) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("std_s", "bogus")))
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

    # 10) oom_kills_total >= p50（排序 [0, 0, 0, 0, 1, 1] → 0.0）→ 全 6 点；> p50 → P2 / P3
    all_kills = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricAggregate("p50", "oom_kills_total"))
    )
    assert isinstance(all_kills, MemcgWhatIfResult) and all_kills is not res_p
    assert _ids(all_kills.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert all_kills.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    nonzero = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">", MetricAggregate("p50", "oom_kills_total"))
    )
    assert _ids(nonzero.points) == (id(p2), id(p3))
    assert nonzero.values("first_oom_kill_step") == [3, 3]

    # 11) oom_kills_total >= p95（1.0）→ P2 / P3
    oom_top = res_p.filter_grid(
        MetricCompare("oom_kills_total", ">=", MetricAggregate("p95", "oom_kills_total"))
    )
    assert _ids(oom_top.points) == (id(p2), id(p3))
    assert oom_top.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert oom_top.values("oom_kills_total") == [1, 1]

    # 12) free_kb >= p50（排序 [3250, 3250, 3375, 3375, 3450, 3475] → rank 3 → 3375.0）→ P1 / P2 / P3 / P5
    free_high = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p50", "free_kb")))
    assert _ids(free_high.points) == (id(p1), id(p2), id(p3), id(p5))
    assert free_high.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert free_high.values("free_kb") == [3_375, 3_450, 3_475, 3_375]

    # 13) free_kb >= p95（3475.0）→ 仅 P3；free_kb <= p50 - 100（3275）→ P0 / P4
    free_top = res_p.filter_grid(MetricCompare("free_kb", ">=", MetricAggregate("p95", "free_kb")))
    assert _ids(free_top.points) == (id(p3),)
    assert free_top.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    low_free = res_p.filter_grid(
        MetricCompare("free_kb", "<=", MetricBinary("-", MetricAggregate("p50", "free_kb"), 100))
    )
    assert _ids(low_free.points) == (id(p0), id(p4))
    assert low_free.axis_values == {APP_MAX: (0, 1_600), CR: (2.0,)}
    assert low_free.values("free_kb") == [3_250, 3_250]

    # 14) free_kb >= avg + std_s（均值 3362.5 + sqrt(9187.5) ≈ 3458.35）→ 仅 P3（3450 不够 / 3475 过）
    tail = res_p.filter_grid(
        MetricCompare(
            "free_kb",
            ">=",
            MetricBinary("+", MetricAggregate("avg", "free_kb"), MetricAggregate("std_s", "free_kb")),
        )
    )
    assert _ids(tail.points) == (id(p3),)
    assert tail.axis_values == {APP_MAX: (1_300,), CR: (4.0,)}
    assert tail.values("free_kb") == [3_475]

    # 15) std_s(oom_kills_total)（均值 1/3、平方和 4/3、除以 5 → sqrt(4/15) ≈ 0.5164）>= 0.5 → 全 6 点；> 1 → 空
    spread_p = res_p.filter_grid(MetricCompare(MetricAggregate("std_s", "oom_kills_total"), ">=", 0.5))
    assert _ids(spread_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert spread_p.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert (
        _val_err(
            lambda: res_p.filter_grid(MetricCompare(MetricAggregate("std_s", "oom_kills_total"), ">", 1))
        )
        == "按指标条件 std_s(oom_kills_total) > 1 过滤后没有任何点（当前网格共 6 个点）"
    )

    # 16) first_oom_kill_step：跳过 None 后 [3, 3] → std_s 为 0.0（>= 0 全 6 点）；p50 为 3.0，
    #     但逐点比较在 P0 的 None 上报错
    first_spread = res_p.filter_grid(
        MetricCompare(MetricAggregate("std_s", "first_oom_kill_step"), ">=", 0)
    )
    assert _ids(first_spread.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert (
        _val_err(
            lambda: res_p.filter_grid(
                MetricCompare("first_oom_kill_step", ">=", MetricAggregate("p50", "first_oom_kill_step"))
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert len(res_p) == 6
    assert _ids(res_p.points) == (id(p0), id(p1), id(p2), id(p3), id(p4), id(p5))
    assert res_p.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (2.0, 4.0)}
    assert res_p.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_p50_p95_stds_filter_on_cost_benefit_reports():
    """走查 HR：走查 G 4 行 `cost_benefit.CostBenefitReport` 与走查 Q 12 行 `memcg_cost_benefit.MemcgCostBenefitReport`。"""
    cb = _walk_g_report()
    assert len(cb) == 4
    assert isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points

    # 1) peak_some >= p50（下中位数 26.0）→ B / C / D；>= median（28.0）→ 仅 C / D：锁定「p50 是下中位数」
    ge_p50 = cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("p50", "peak_some")))
    assert isinstance(ge_p50, CostBenefitReport) and ge_p50 is not cb
    assert _ids(ge_p50.rows) == (id(r1), id(r2), id(r3))
    assert _ids(ge_p50.grid.points) == (id(g1), id(g2), id(g3))
    assert ge_p50.some_thresholds == (6.0, 20.0)
    assert ge_p50.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ge_p50.rows] == [26.0, 30.0, 33.0]
    ge_median = cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("median", "peak_some")))
    assert _ids(ge_median.rows) == (id(r2), id(r3))
    assert ge_median.some_thresholds == (20.0,)

    # 2) peak_some > p50（26.0）→ C / D；<= p50 → A / B
    above = cb.filter_grid(MetricCompare("peak_some", ">", MetricAggregate("p50", "peak_some")))
    assert _ids(above.rows) == (id(r2), id(r3))
    assert _ids(above.grid.points) == (id(g2), id(g3))
    assert above.some_thresholds == (20.0,)
    low = cb.filter_grid(MetricCompare("peak_some", "<=", MetricAggregate("p50", "peak_some")))
    assert _ids(low.rows) == (id(r0), id(r1))
    assert low.some_thresholds == (6.0,)
    assert low.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in low.rows] == [23.0, 26.0]

    # 3) peak_some >= p95（n = 4 → rank 4 → 最大值 33.0）→ 仅 D
    top = cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("p95", "peak_some")))
    assert _ids(top.rows) == (id(r3),)
    assert top.some_thresholds == (20.0,)
    assert top.swap_cost_some_per_mb == (2.56,)

    # 4) peak_some >= avg + std_s（28 + sqrt(58 / 3) ≈ 32.397）→ 仅 D（33）；
    #    peak_some >= avg - std_s（≈ 23.603）→ B / C / D（23 的 A 不够）
    upper = cb.filter_grid(
        MetricCompare(
            "peak_some",
            ">=",
            MetricBinary("+", MetricAggregate("avg", "peak_some"), MetricAggregate("std_s", "peak_some")),
        )
    )
    assert _ids(upper.rows) == (id(r3),)
    assert upper.some_thresholds == (20.0,)
    assert upper.swap_cost_some_per_mb == (2.56,)
    lower = cb.filter_grid(
        MetricCompare(
            "peak_some",
            ">=",
            MetricBinary("-", MetricAggregate("avg", "peak_some"), MetricAggregate("std_s", "peak_some")),
        )
    )
    assert _ids(lower.rows) == (id(r1), id(r2), id(r3))
    assert lower.some_thresholds == (6.0, 20.0)
    assert lower.swap_cost_some_per_mb == (0.0, 2.56)

    # 5) backpressure_steps <= p50（排序 [1, 1, 2, 2] → 1.0）→ C / D；>= p95（2.0）→ A / B
    bp_low = cb.filter_grid(
        MetricCompare("backpressure_steps", "<=", MetricAggregate("p50", "backpressure_steps"))
    )
    assert _ids(bp_low.rows) == (id(r2), id(r3))
    assert bp_low.some_thresholds == (20.0,)
    assert [r.backpressure_steps for r in bp_low.rows] == [1, 1]
    bp_high = cb.filter_grid(
        MetricCompare("backpressure_steps", ">=", MetricAggregate("p95", "backpressure_steps"))
    )
    assert _ids(bp_high.rows) == (id(r0), id(r1))
    assert bp_high.some_thresholds == (6.0,)
    assert [r.backpressure_steps for r in bp_high.rows] == [2, 2]

    # 6) std_s(backpressure_steps)（均值 1.5、平方和 1.0、除以 3 → sqrt(1 / 3) ≈ 0.5774）>= 0.55 → 全 4 行；
    #    总体 std 为 0.5 < 0.55 → 空结果（证明 std_s 除以 n − 1）
    bp_spread = cb.filter_grid(
        MetricCompare(MetricAggregate("std_s", "backpressure_steps"), ">=", 0.55)
    )
    assert _ids(bp_spread.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert bp_spread.some_thresholds == (6.0, 20.0)
    assert bp_spread.swap_cost_some_per_mb == (0.0, 2.56)
    assert (
        _val_err(
            lambda: cb.filter_grid(MetricCompare(MetricAggregate("std", "backpressure_steps"), ">=", 0.55))
        )
        == "按指标条件 std(backpressure_steps) >= 0.55 过滤后没有任何行（当前报告共 4 行）"
    )

    # 7) compress_ms 全 6.0：std_s == 0 全 4 行；p50 == 6.0 全 4 行
    flat = cb.filter_grid(MetricCompare(MetricAggregate("std_s", "compress_ms"), "==", 0))
    assert _ids(flat.rows) == (id(r0), id(r1), id(r2), id(r3))
    assert flat.some_thresholds == (6.0, 20.0)
    flat_p50 = cb.filter_grid(MetricCompare(MetricAggregate("p50", "compress_ms"), "==", 6.0))
    assert _ids(flat_p50.rows) == (id(r0), id(r1), id(r2), id(r3))

    # 8) 空结果 / 非数值快照字段 / 未知指标 / 旧写法 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(MetricAggregate("p95", "peak_some"), ">", 99)))
        == "按指标条件 p95(peak_some) > 99 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("zram_compress_order", "<=", MetricAggregate("p50", "peak_some"))
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(MetricCompare("peak_some", ">=", MetricAggregate("std_s", "bogus")))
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

    # 9) total_reclaimed_kb > p50（排序第 6 个 = 200.0）→ 行 6 / 7 / 10 / 11；== p50 → 行 4 / 5 / 8 / 9
    above_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">", MetricAggregate("p50", "total_reclaimed_kb"))
    )
    assert isinstance(above_total, MemcgCostBenefitReport) and above_total is not mq
    assert _ids(above_total.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(above_total.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert above_total.high_kb == (1_000, 1_600)
    assert above_total.zram_limit_kb == (1_000,)
    assert above_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in above_total.rows] == [1_100, 1_100, 800, 800]
    eq_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", "==", MetricAggregate("p50", "total_reclaimed_kb"))
    )
    assert _ids(eq_total.rows) == (id(R[4]), id(R[5]), id(R[8]), id(R[9]))
    assert eq_total.high_kb == (1_000, 1_600)
    assert eq_total.zram_limit_kb == (0,)
    assert eq_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in eq_total.rows] == [200, 200, 200, 200]

    # 10) total_reclaimed_kb >= p95（n = 12 → rank 12 → 最大值 1100.0）→ 行 6 / 7
    top_total = mq.filter_grid(
        MetricCompare("total_reclaimed_kb", ">=", MetricAggregate("p95", "total_reclaimed_kb"))
    )
    assert _ids(top_total.rows) == (id(R[6]), id(R[7]))
    assert top_total.high_kb == (1_000,)
    assert top_total.zram_limit_kb == (1_000,)
    assert top_total.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in top_total.rows] == [1_100, 1_100]

    # 11) free_floor_kb <= p50 - 100（p50 第 6 个 = 2900 → 2800）→ 行 0 ~ 3；>= p95（3350.0）→ 行 6 / 7
    low_floor = mq.filter_grid(
        MetricCompare(
            "free_floor_kb", "<=", MetricBinary("-", MetricAggregate("p50", "free_floor_kb"), 100)
        )
    )
    assert _ids(low_floor.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert low_floor.high_kb == (0,)
    assert low_floor.zram_limit_kb == (0, 1_000)
    assert [r.free_floor_kb for r in low_floor.rows] == [2_700, 2_700, 2_700, 2_700]
    high_floor = mq.filter_grid(
        MetricCompare("free_floor_kb", ">=", MetricAggregate("p95", "free_floor_kb"))
    )
    assert _ids(high_floor.rows) == (id(R[6]), id(R[7]))
    assert high_floor.high_kb == (1_000,)
    assert high_floor.zram_limit_kb == (1_000,)
    assert [r.free_floor_kb for r in high_floor.rows] == [3_350, 3_350]

    # 12) compress_ms：p50 = 0.0（10 个 0）→ > p50 行 7 / 11；>= p95（4.5）→ 仅行 7
    nonzero_ms = mq.filter_grid(MetricCompare("compress_ms", ">", MetricAggregate("p50", "compress_ms")))
    assert _ids(nonzero_ms.rows) == (id(R[7]), id(R[11]))
    assert nonzero_ms.high_kb == (1_000, 1_600)
    assert nonzero_ms.zram_limit_kb == (1_000,)
    assert nonzero_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in nonzero_ms.rows] == [4.5, 3.0]
    top_ms = mq.filter_grid(MetricCompare("compress_ms", ">=", MetricAggregate("p95", "compress_ms")))
    assert _ids(top_ms.rows) == (id(R[7]),)
    assert _ids(top_ms.grid.points) == (id(GP[7]),)
    assert top_ms.high_kb == (1_000,)
    assert top_ms.zram_limit_kb == (1_000,)
    assert top_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in top_ms.rows] == [4.5]

    # 13) compress_ms >= avg + 2.5 * std_s（0.625 + 2.5 × sqrt(24.5625 / 11) ≈ 4.3608）→ 仅行 7（4.5；行 11 的 3.0 不够）
    tail_ms = mq.filter_grid(
        MetricCompare(
            "compress_ms",
            ">=",
            MetricBinary(
                "+",
                MetricAggregate("avg", "compress_ms"),
                MetricBinary("*", 2.5, MetricAggregate("std_s", "compress_ms")),
            ),
        )
    )
    assert _ids(tail_ms.rows) == (id(R[7]),)
    assert _ids(tail_ms.grid.points) == (id(GP[7]),)
    assert tail_ms.high_kb == (1_000,)
    assert tail_ms.zram_limit_kb == (1_000,)
    assert tail_ms.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in tail_ms.rows] == [4.5]
    # std_s(compress_ms) ≈ 1.4943 >= 1.49 → 全 12 行
    ms_spread = mq.filter_grid(MetricCompare(MetricAggregate("std_s", "compress_ms"), ">=", 1.49))
    assert _ids(ms_spread.rows) == tuple(id(R[i]) for i in range(12))
    assert ms_spread.high_kb == (0, 1_000, 1_600)
    assert ms_spread.zram_limit_kb == (0, 1_000)
    assert ms_spread.compress_ms_per_mb == (0.0, 5.12)

    # 14) 空结果 / 未知指标 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare(MetricAggregate("p95", "compress_ms"), ">", 99)))
        == "按指标条件 p95(compress_ms) > 99 过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">=", MetricAggregate("p50", "group.bg.high_kb"))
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


def test_p50_p95_stds_filter_on_global_whatif_and_report():
    """走查 HS：整机联动 CP 2×2 网格与 DI 3 行报告 —— `p50` / `p95` / `std_s` / criteria 叠加 / 链式 / 报错 / 原对象不变。"""
    # ---- what-if：CP 2×2 ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points

    # 1) lmkd_kills > p50（排序 [1, 1, 2, 2] → rank 2 → 1.0）→ 前两点 (800, 0) / (800, 1000)
    kills = res.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("p50", "lmkd_kills")))
    assert isinstance(kills, MemcgGlobalWhatIfResult) and kills is not res
    assert _ids(kills.points) == (id(pts[0]), id(pts[1]))
    assert kills.axis_names == res.axis_names
    assert kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(kills) == [(800, 0), (800, 1000)]
    assert kills.values("lmkd_kills") == [2, 2]
    assert kills.values("lmkd_blocked_steps") == [0, 2]

    # 2) lmkd_kills >= p50（1.0）→ 全 4 点；>= p95（2.0）→ 前两点
    all_kills = res.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "lmkd_kills")))
    assert _ids(all_kills.points) == (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    assert all_kills.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert all_kills.values("lmkd_kills") == [2, 2, 1, 1]
    top_kills = res.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("p95", "lmkd_kills")))
    assert _ids(top_kills.points) == (id(pts[0]), id(pts[1]))
    assert top_kills.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert top_kills.values("lmkd_kills") == [2, 2]

    # 3) lmkd_blocked_steps >= p95（3.0）→ 后两点；> p50（2.0）→ 后两点；>= p50（2.0）→ 点 1 / 2 / 3
    blocked_top = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p95", "lmkd_blocked_steps"))
    )
    assert _ids(blocked_top.points) == (id(pts[2]), id(pts[3]))
    assert blocked_top.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _cp_params(blocked_top) == [(850, 0), (850, 1000)]
    assert blocked_top.values("lmkd_blocked_steps") == [3, 3]
    assert blocked_top.values("lmkd_kills") == [1, 1]
    blocked_above = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", MetricAggregate("p50", "lmkd_blocked_steps"))
    )
    assert _ids(blocked_above.points) == (id(pts[2]), id(pts[3]))
    blocked_ge = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p50", "lmkd_blocked_steps"))
    )
    assert _ids(blocked_ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert _cp_params(blocked_ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert blocked_ge.values("lmkd_blocked_steps") == [2, 3, 3]
    assert blocked_ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}

    # 4) std_s(lmkd_blocked_steps)（[0, 2, 3, 3] → 均值 2、平方和 6、除以 3 → sqrt(2) ≈ 1.4142）>= 1.4 → 全 4 点；
    #    总体 std（sqrt(6 / 4) = sqrt(1.5) ≈ 1.2247）>= 1.4 → 空结果（证明 std_s 除以 n − 1）
    spread_s = res.filter_grid(
        MetricCompare(MetricAggregate("std_s", "lmkd_blocked_steps"), ">=", 1.4)
    )
    assert _ids(spread_s.points) == (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    assert spread_s.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert spread_s.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare(MetricAggregate("std", "lmkd_blocked_steps"), ">=", 1.4))
        )
        == "按指标条件 std(lmkd_blocked_steps) >= 1.4 过滤后没有任何点（当前子网格共 4 个点）"
    )

    # 5) lmkd_kills <= avg - std_s（1.5 − sqrt(1 / 3) ≈ 0.92265）→ 杀 1 或 2 都不够 → 空结果文案；
    #    对比 7.51 的 avg - std（1.5 − 0.5 = 1.0）→ 后两点
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(
                    "lmkd_kills",
                    "<=",
                    MetricBinary(
                        "-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std_s", "lmkd_kills")
                    ),
                )
            )
        )
        == "按指标条件 lmkd_kills <= (avg(lmkd_kills) - std_s(lmkd_kills)) 过滤后没有任何点（当前子网格共 4 个点）"
    )
    pop_low = res.filter_grid(
        MetricCompare(
            "lmkd_kills",
            "<=",
            MetricBinary("-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std", "lmkd_kills")),
        )
    )
    assert _ids(pop_low.points) == (id(pts[2]), id(pts[3]))
    assert pop_low.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert pop_low.values("lmkd_kills") == [1, 1]

    # 6) criteria 子集重算：TIMEOUT=1000 子集 kills [2, 1] → p50 = 1.0（全 2 点）/ p95 = 2.0（仅 (800, 1000)）
    sliced_p50 = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "lmkd_kills")), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_p50.points) == (id(pts[1]), id(pts[3]))
    assert sliced_p50.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (1_000,)}
    assert _cp_params(sliced_p50) == [(800, 1000), (850, 1000)]
    assert sliced_p50.values("lmkd_kills") == [2, 1]
    sliced_p95 = res.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricAggregate("p95", "lmkd_kills")), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_p95.points) == (id(pts[1]),)
    assert sliced_p95.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sliced_p95) == [(800, 1000)]
    assert sliced_p95.values("lmkd_kills") == [2]
    assert sliced_p95.values("lmkd_blocked_steps") == [2]

    # 7) 空结果文案（整机 what-if 用「当前子网格共 N 个点」）
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(MetricAggregate("p95", "lmkd_kills"), ">", 9)))
        == "按指标条件 p95(lmkd_kills) > 9 过滤后没有任何点（当前子网格共 4 个点）"
    )
    # 8) first_under_min_step 在 (800, 0) 为 None → 报 None 文案
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricAggregate("p50", "lmkd_kills"))
            )
        )
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )
    # 9) 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "no_such_metric"))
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

    # 10) lmkd_kills >= p50（排序 [1, 2, 2] → rank 2 → 2.0）→ 行 0 / 行 1
    high_rows = rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "lmkd_kills")))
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

    # 11) lmkd_kills > p50（2.0）没有行 → 空结果文案（整机报告一律用「当前子报告共 N 行」）
    assert (
        _val_err(
            lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("p50", "lmkd_kills")))
        )
        == "按指标条件 lmkd_kills > p50(lmkd_kills) 过滤后没有任何行（当前子报告共 3 行）"
    )

    # 12) lmkd_blocked_steps >= p95（3.0）→ 仅行 2；>= p50（2.0）→ 行 1 / 行 2
    blocked_rows = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p95", "lmkd_blocked_steps"))
    )
    assert len(blocked_rows) == 1
    assert _ids(blocked_rows.rows) == (id(R[2]),)
    assert _ids(blocked_rows.grid.points) == (id(GP[2]),)
    assert blocked_rows.lmkd_kill_timeout_ms == (2_000,)
    assert blocked_rows.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert [r.lmkd_blocked_steps for r in blocked_rows.rows] == [3]
    blocked_ge_rows = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p50", "lmkd_blocked_steps"))
    )
    assert len(blocked_ge_rows) == 2
    assert _ids(blocked_ge_rows.rows) == (id(R[1]), id(R[2]))
    assert blocked_ge_rows.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert [r.lmkd_blocked_steps for r in blocked_ge_rows.rows] == [2, 3]

    # 13) 链式：行 2 子报告（kills 1 / blocked 3）上 lmkd_kills >= p50（p50 = 1.0）→ 行 2 仍在；
    #     lmkd_blocked_steps >= p95（3.0）→ 行 2；子报告只有 1 个数值，std_s 报专属错
    chained = blocked_rows.filter_grid(
        MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "lmkd_kills"))
    )
    assert chained is not blocked_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[2]),)
    assert _ids(chained.grid.points) == (id(GP[2]),)
    assert chained.lmkd_kill_timeout_ms == (2_000,)
    assert chained.low_kb == (500,) and chained.protect_low == (True,)
    assert chained.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (2_000,)}
    assert chained.grid.values("lmkd_kills") == [1]
    assert chained.grid.values("lmkd_blocked_steps") == [3]
    chained_top = chained.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", MetricAggregate("p95", "lmkd_blocked_steps"))
    )
    assert len(chained_top) == 1
    assert _ids(chained_top.rows) == (id(R[2]),)
    assert (
        _val_err(
            lambda: chained.filter_grid(
                MetricCompare(
                    "lmkd_kills",
                    "<=",
                    MetricBinary(
                        "-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std_s", "lmkd_kills")
                    ),
                )
            )
        )
        == "聚合函数 'std_s' 的指标 'lmkd_kills' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )

    # 14) lmkd_kills <= avg - std_s（5/3 − sqrt(1/3) ≈ 1.0893）→ 仅行 2（kills 1）
    tail_rows = rep.filter_grid(
        MetricCompare(
            "lmkd_kills",
            "<=",
            MetricBinary("-", MetricAggregate("avg", "lmkd_kills"), MetricAggregate("std_s", "lmkd_kills")),
        )
    )
    assert len(tail_rows) == 1
    assert _ids(tail_rows.rows) == (id(R[2]),)
    assert _ids(tail_rows.grid.points) == (id(GP[2]),)
    assert tail_rows.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_kills for r in tail_rows.rows] == [1]

    # 15) std_s(lmkd_kills)（均值 5/3、平方和 2/3、除以 2 → sqrt(1/3) ≈ 0.5774）>= 0.5 → 全 3 行；
    #     总体 std（sqrt(2/9) ≈ 0.4714）>= 0.5 → 空结果（证明 std_s 除以 n − 1）
    kills_spread = rep.filter_grid(MetricCompare(MetricAggregate("std_s", "lmkd_kills"), ">=", 0.5))
    assert len(kills_spread) == 3
    assert _ids(kills_spread.rows) == (id(R[0]), id(R[1]), id(R[2]))
    assert kills_spread.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricAggregate("std", "lmkd_kills"), ">=", 0.5)))
        == "按指标条件 std(lmkd_kills) >= 0.5 过滤后没有任何行（当前子报告共 3 行）"
    )

    # 16) 空结果文案（原报告 3 行 / 子报告 1 行）
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(MetricAggregate("p50", "lmkd_kills"), ">", 99)))
        == "按指标条件 p50(lmkd_kills) > 99 过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(lambda: chained.filter_grid(MetricCompare("lmkd_kills", ">", 9)))
        == "按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）"
    )

    # 17) 报错：未知指标 / 不在行摘要的 first_under_min_step / 空条件
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare("lmkd_kills", ">=", MetricAggregate("p50", "bogus"))))
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("first_under_min_step", ">=", MetricAggregate("std_s", "lmkd_kills"))
            )
        )
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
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
    assert rep.low_kb == (500,)
    assert rep.protect_low == (True,)
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
