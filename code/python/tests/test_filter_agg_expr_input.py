"""聚合输入放宽为逐点算术表达式（7.54；knowledge/04 第 4.39 节）。

7.53 的 `MetricAggregate(name, metric)` / `MetricQuantile(metric, q)` 的 `metric` 只接受非空指标名，7.53 报告 §6 遗留挂着
「`MetricQuantile` / `MetricAggregate` 不可嵌进另一个聚合（不能写 `quantile(kills - reclaimed, 50)`）」。7.54 把两个节点的
`metric` 字段放宽为「指标名或逐点算术表达式」：

- 非空 `str` 沿用旧口径；`MetricBinary` / `MetricCall` / `MetricNeg` 视作逐点表达式；`None` / 数值 / `bool` / 列表等其它类型
  仍报 `聚合函数的指标名必须是非空字符串，得到 ...`；`MetricAggregate` 仍先校验函数名再校验输入，`MetricQuantile` 仍先输入后 `q`；
- 聚合的输入里不能再嵌聚合：表达式树里出现 `MetricAggregate` / `MetricQuantile`（含直接传入聚合节点）报
  `聚合函数的输入不能再嵌套聚合函数，得到 ...`；`count` 只接受指标名（表达式报
  `聚合函数 'count' 只接受指标名，不支持表达式输入，得到 ...`，在输入校验之后）；
- 求值新增 `_collect_operand_numbers`：`str` 走 `_collect_numbers`（跳过 `None`），逐点表达式逐点走
  `_arith_value(expr, point, metric_getter)`（`aggregates=None`，不跳过 `None`，报
  `指标 'kills' 在该点为 None，不能用于算术表达式` 等 7.47 文案），再交给 `_aggregate_value` / `_quantile_value` 原有口径；
- 空数值集与单数值文案的主语 `_aggregate_subject`：指标名仍是 `指标 'nil'`（旧文案逐字不变），表达式为
  `表达式 (kills - reclaimed)`；描述 `_describe_arith` 写 `名(输入描述)` / `quantile(输入描述, q)`（指标名输出不变，
  表达式自带括号 `avg((kills - reclaimed))`、`quantile((kills - reclaimed), 50)`）；
- `compute_aggregates` / `normalize_filter` / 六个 `filter_grid` / `FILTER_AGG_FUNCS` / `nearest_rank_percentile` 一行不改。

走查 HU ~ HY：
- HU 纯层：六模块同导出、构造 / 字段 / `==` / `hash` / `repr`、旧报错文案不变（`"" / None / 5 / True / 1.5 / ["kills"]`）、
  函数名先于输入、嵌套聚合被拒（直接 / 经 MetricCall / MetricBinary / MetricNeg）、`count` 拒表达式且在嵌套校验之后、
  直接当条件被拒、描述（`avg((kills - reclaimed))` 等）、`compute_aggregates` 顺序 / 去重 / 单趟调用计数 / 两节点各自重算 /
  无聚合不遍历、空候选集与单数值主语、`None` / `bool` / 非数值 / `NaN` / 除零 / 未知指标传播、合成 3 点表
  （kills `[5, 8, 9]` / reclaimed `[3, 4, 3]` → `kills - reclaimed = [2, 4, 6]`）全部聚合口径与过滤、四种写法等价；
- HV 走查 D 2×2 `lmkd_whatif`：`F = reclaimed_file_kb - backpressure_steps * 50` → `[600, 600, 700, 700]`，avg / median / p50 / q25 / q75 /
  std / std_s / sum 与过滤（`F >= avg` → P2 / P3、`F > q50` → P2 / P3、`F <= median` → P0 / P1、`F == max` → P2 / P3、
  `F == q25` → P0 / P1、`F - avg >= 0` → P2 / P3、`abs(F - avg) == 50` 全留、`std(F) == 50` 全留、`round(std_s(F)) == 58` 全留、
  `sum(F) == 2600` 全留）、与旧 `avg(kills)` / `count(kills)` 混用、`all / any / not` 组合、`first_kill_step` 的 `None` 报错而
  指标名路径仍跳过、未知指标、空结果文案、四种写法等价、原网格不变；
- HW 走查 O / P `memcg_whatif`：O `F = throttled_steps * 10 + swapped_kb / 100` → `[0, 0, 30, 19, 20, 6]`（sum 75 / avg 12.5 /
  median 12.5 / p50 6 / q25 0 / q75 20 / q90 30 / min 0 / max 30），过滤与 `clamp` / `MetricNeg` / `all` 组合；P
  `F = free_kb - 3250` → `[0, 125, 200, 225, 0, 125]`（avg 112.5 / median 125 / p50 125 / q25 0），过滤、`first_oom_kill_step` 的
  `None` 报错而 `count(first_oom_kill_step)` 仍数 2、`avg(oom_kills_total)` 旧路径不变、未知指标、原网格不变；
- HX 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB `G = peak_some - backpressure_steps * 5` →
  `[13, 16, 25, 28]`（sum 82 / avg 20.5 / median 20.5 / p50 16 / q25 13 / q75 25 / max 28）；Q
  `Q = compress_ms * 2 + total_reclaimed_kb / 100` → `[0, 0, 0, 0, 2, 2, 11, 20, 2, 2, 8, 14]`（sum 61 / avg 61/12 / median 2 /
  p50 2 / q25 0 / q75 8 / q90 14 / q95 20 / max 20），过滤、`floor` / `> 0` / `all` / `any` 组合、空结果、非数值快照字段、未知指标、
  原报告不变；
- HY 整机联动两层：CP 2×2 `C = lmkd_kills * 10 - lmkd_blocked_steps` → `[20, 18, 7, 7]`（sum 52 / avg 13 / median 12.5 / p50 7 /
  q75 18 / max 20），criteria 子集 `{TIMEOUT: 1000}` 重算 `[18, 7]`（avg 12.5 / q50 7 / q75 18）、`first_under_min_step` 的 `None` 报错而
  `sum / count` 指标名路径仍跳过、未知指标、空结果、`[]`、原网格不变；DI 3 行报告 `D = lmkd_kills * 10 - lmkd_blocked_steps` →
  `[20, 18, 7]`（sum 45 / avg 15 / median 18 / q75 20 / min 7）、链式 2 行子报告 `[20, 18]`（avg 19）与单行子报告 `[20]`（avg 20）、
  空结果、未知指标（含不在行摘要的 `first_under_min_step`）、`[]`、原报告不变。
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
    MetricNeg,
    MetricNot,
    MetricQuantile,
    _arith_value,
    _describe_arith,
    check_filter_expr,
    compute_aggregates,
    describe_filter,
    filter_by_metrics,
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


def test_agg_expr_input_pure_layer():
    """走查 HU：聚合输入放宽为逐点算术表达式 —— 构造 / 校验 / 嵌套被拒 / count 限制 / 描述 / 归一 / 求值与纯层过滤。"""
    # 1) 六个结果类模块与 memcg_global_filter 导出同一组节点类
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricAggregate is MetricAggregate
        assert mod.MetricQuantile is MetricQuantile

    # 2) 构造：字符串输入（旧）与逐点表达式输入（新）都是合法节点
    F = MetricBinary("-", "kills", "reclaimed")
    avg_f = MetricAggregate("avg", F)
    assert avg_f.name == "avg" and avg_f.metric == F
    assert avg_f == MetricAggregate("avg", MetricBinary("-", "kills", "reclaimed"))
    assert avg_f != MetricAggregate("avg", "kills")
    assert hash(avg_f) == hash(MetricAggregate("avg", F))
    assert repr(avg_f) == f"MetricAggregate(name='avg', metric={F!r})"
    assert len({avg_f, MetricAggregate("avg", F), MetricAggregate("avg", "kills")}) == 2
    q_f = MetricQuantile(F, 50)
    assert q_f.metric == F and q_f.q == 50
    assert q_f == MetricQuantile(MetricBinary("-", "kills", "reclaimed"), 50)
    assert q_f != MetricQuantile("kills", 50)
    assert q_f != MetricAggregate("p50", F)
    assert hash(q_f) == hash(MetricQuantile(F, 50))
    assert repr(q_f) == f"MetricQuantile(metric={F!r}, q=50)"
    assert len({q_f, MetricQuantile(F, 50), MetricQuantile(F, 75)}) == 2
    # 三类表达式（MetricBinary / MetricCall / MetricNeg）与嵌套组合都合法
    assert MetricAggregate("sum", MetricCall("abs", "kills")).metric == MetricCall("abs", "kills")
    assert MetricAggregate("max", MetricNeg("kills")).metric == MetricNeg("kills")
    assert MetricQuantile(MetricNeg("kills"), 50).metric == MetricNeg("kills")
    nested_call = MetricCall("clamp", MetricBinary("+", "kills", 1), 0, 10)
    assert MetricQuantile(nested_call, 75).metric == nested_call
    mixed = MetricCall("max", MetricBinary("-", "kills", "reclaimed"), 0)
    assert MetricAggregate("avg", mixed).metric == mixed

    # 3) 旧报错文案不变：空串 / None / 数值 / bool / 列表 -> 指标名非空字符串文案
    for bad in ("", None, 5, True, 1.5, ["kills"], {"kills": 1}):
        assert (
            _val_err(lambda b=bad: MetricAggregate("avg", b))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
        assert (
            _val_err(lambda b=bad: MetricQuantile(b, 50))
            == f"聚合函数的指标名必须是非空字符串，得到 {bad!r}"
        )
    # 函数名先于输入（未知函数名先报，哪怕输入是表达式或非法值）
    assert (
        _val_err(lambda: MetricAggregate("mode", MetricCall("abs", "kills")))
        == f"未知聚合函数 'mode'（可选: {AGG_OPTIONS}）"
    )
    assert (
        _val_err(lambda: MetricAggregate("mode", F))
        == f"未知聚合函数 'mode'（可选: {AGG_OPTIONS}）"
    )
    assert (
        _val_err(lambda: MetricAggregate("mode", None))
        == f"未知聚合函数 'mode'（可选: {AGG_OPTIONS}）"
    )
    # 分位节点：输入校验先于 q 校验（输入嵌套聚合时报嵌套文案，而不是 q 文案）
    assert (
        _val_err(lambda: MetricQuantile(MetricCall("abs", MetricAggregate("sum", "kills")), 0))
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(sum(kills))"
    )
    assert _val_err(lambda: MetricQuantile(F, 0)) == "分位 q 必须是 1 ~ 100 的整数，得到 0"
    assert _val_err(lambda: MetricQuantile(F, True)) == "分位 q 必须是 1 ~ 100 的整数，得到 True"

    # 4) 聚合输入不能再嵌聚合（直接 / 经 MetricCall / MetricBinary / MetricNeg）
    assert (
        _val_err(lambda: MetricAggregate("avg", MetricAggregate("sum", "kills")))
        == "聚合函数的输入不能再嵌套聚合函数，得到 sum(kills)"
    )
    assert (
        _val_err(lambda: MetricAggregate("avg", MetricQuantile("kills", 50)))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile(kills, 50)"
    )
    assert (
        _val_err(
            lambda: MetricAggregate("avg", MetricCall("abs", MetricAggregate("sum", "kills")))
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(sum(kills))"
    )
    assert (
        _val_err(
            lambda: MetricAggregate("sum", MetricBinary("+", MetricQuantile("kills", 50), 1))
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 (quantile(kills, 50) + 1)"
    )
    assert (
        _val_err(lambda: MetricAggregate("max", MetricNeg(MetricAggregate("min", "kills"))))
        == "聚合函数的输入不能再嵌套聚合函数，得到 -min(kills)"
    )
    assert (
        _val_err(
            lambda: MetricAggregate(
                "avg", MetricBinary("*", 2, MetricCall("sqrt", MetricAggregate("sum", "kills")))
            )
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 (2 * sqrt(sum(kills)))"
    )
    assert (
        _val_err(
            lambda: MetricQuantile(MetricCall("abs", MetricQuantile("kills", 50)), 50)
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(quantile(kills, 50))"
    )
    assert (
        _val_err(lambda: MetricQuantile(MetricAggregate("avg", "kills"), 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    assert (
        _val_err(
            lambda: MetricQuantile(
                MetricBinary("-", "kills", MetricAggregate("avg", "kills")), 50
            )
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 (kills - avg(kills))"
    )

    # 5) count 只接受指标名（在输入校验之后：嵌套聚合仍先报嵌套文案）
    assert _val_err(lambda: MetricAggregate("count", "")) == "聚合函数的指标名必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: MetricAggregate("count", None))
        == "聚合函数的指标名必须是非空字符串，得到 None"
    )
    assert (
        _val_err(lambda: MetricAggregate("count", MetricCall("abs", "kills")))
        == "聚合函数 'count' 只接受指标名，不支持表达式输入，得到 abs(kills)"
    )
    for expr in (
        MetricBinary("+", "kills", "reclaimed"),
        MetricNeg("kills"),
        MetricCall("max", F, 0),
    ):
        assert (
            _val_err(lambda e=expr: MetricAggregate("count", e))
            == f"聚合函数 'count' 只接受指标名，不支持表达式输入，得到 {_describe_arith(expr)}"
        )
    assert (
        _val_err(
            lambda: MetricAggregate("count", MetricCall("abs", MetricAggregate("sum", "kills")))
        )
        == "聚合函数的输入不能再嵌套聚合函数，得到 abs(sum(kills))"
    )

    # 6) 不能直接当过滤条件（与指标名输入同口径，描述带表达式）
    assert (
        _val_err(lambda: normalize_filter(avg_f))
        == "聚合节点 avg((kills - reclaimed)) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: check_filter_expr(q_f))
        == "聚合节点 quantile((kills - reclaimed), 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(MetricQuantile(MetricNeg("kills"), 50))))
        == "算术节点 -quantile(-kills, 50) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 7) 描述：指标名输入输出不变，表达式输入自带括号
    assert _describe_arith(MetricAggregate("avg", "kills")) == "avg(kills)"
    assert _describe_arith(MetricAggregate("count", "nil")) == "count(nil)"
    assert _describe_arith(MetricQuantile("kills", 90)) == "quantile(kills, 90)"
    assert _describe_arith(avg_f) == "avg((kills - reclaimed))"
    assert _describe_arith(q_f) == "quantile((kills - reclaimed), 50)"
    assert _describe_arith(MetricQuantile(MetricNeg("kills"), 50)) == "quantile(-kills, 50)"
    assert (
        _describe_arith(MetricAggregate("sum", MetricCall("abs", MetricBinary("+", "kills", 1))))
        == "sum(abs((kills + 1)))"
    )
    assert (
        _describe_arith(MetricAggregate("max", MetricBinary("+", 1, "kills")))
        == "max((1 + kills))"
    )
    assert (
        describe_filter(MetricCompare(F, ">", avg_f))
        == "(kills - reclaimed) > avg((kills - reclaimed))"
    )
    assert (
        describe_filter(MetricCompare(F, ">=", q_f))
        == "(kills - reclaimed) >= quantile((kills - reclaimed), 50)"
    )
    assert (
        describe_filter(
            MetricCompare(MetricCall("abs", F), "<=", MetricAggregate("avg", MetricCall("abs", F)))
        )
        == "abs((kills - reclaimed)) <= avg(abs((kills - reclaimed)))"
    )
    assert (
        describe_filter(
            MetricAll(
                (
                    MetricCompare(F, ">", 0),
                    MetricCompare("kills", ">", MetricAggregate("avg", "kills")),
                )
            )
        )
        == "(kills - reclaimed) > 0 且 kills > avg(kills)"
    )
    assert (
        describe_filter(
            MetricNot(
                MetricCompare(
                    "kills", ">=", MetricQuantile(MetricCall("max", F, 0), 75)
                )
            )
        )
        == "非(kills >= quantile(max((kills - reclaimed), 0), 75))"
    )

    # 8) compute_aggregates：顺序 / 去重 / 单趟调用计数 / 两节点各自重算 / 无聚合不遍历
    pts = _expr_points()
    assert [p.summary["kills"] for p in pts] == [5, 8, 9]
    assert [p.summary["reclaimed"] for p in pts] == [3, 4, 3]
    node_avg = MetricAggregate("avg", F)
    node_q50 = MetricQuantile(F, 50)
    node_sum = MetricAggregate("sum", MetricCall("abs", F))
    both_expr = MetricAll(
        (
            MetricCompare(node_avg, ">=", 0),
            MetricCompare(node_q50, ">=", 0),
            MetricCompare(MetricAggregate("avg", MetricBinary("-", "kills", "reclaimed")), ">=", 0),
            MetricCompare(MetricAggregate("avg", F), ">=", 0),
            MetricCompare(node_sum, ">=", 0),
        )
    )
    got = compute_aggregates(both_expr, pts, metric_getter=_synth_getter)
    assert list(got) == [node_avg, node_q50, node_sum]
    assert got == {
        MetricAggregate("avg", F): 4.0,
        MetricQuantile(F, 50): 4.0,
        MetricAggregate("sum", MetricCall("abs", F)): 12.0,
    }
    calls = []

    def counting(point, metric):
        calls.append((point.name, metric))
        return point.summary[metric]

    got_one = compute_aggregates(
        MetricCompare(MetricAggregate("avg", F), ">=", 0), pts, metric_getter=counting
    )
    assert got_one[MetricAggregate("avg", F)] == 4.0
    assert calls == [
        ("a", "kills"),
        ("a", "reclaimed"),
        ("b", "kills"),
        ("b", "reclaimed"),
        ("c", "kills"),
        ("c", "reclaimed"),
    ]
    calls.clear()
    got_two = compute_aggregates(
        MetricAll(
            (
                MetricCompare(MetricAggregate("avg", F), ">=", 0),
                MetricCompare(MetricAggregate("sum", F), ">=", 0),
            )
        ),
        pts,
        metric_getter=counting,
    )
    assert got_two == {MetricAggregate("avg", F): 4.0, MetricAggregate("sum", F): 12.0}
    assert len(calls) == 12
    assert [c[1] for c in calls] == ["kills", "reclaimed"] * 6
    calls.clear()
    assert compute_aggregates(MetricCompare("kills", ">", 1), pts, metric_getter=counting) == {}
    assert calls == []

    # 9) 全部聚合口径（F = kills - reclaimed = [2, 4, 6]）
    assert _expr_val(MetricAggregate("min", F), pts) == 2.0
    assert _expr_val(MetricAggregate("max", F), pts) == 6.0
    assert _expr_val(MetricAggregate("sum", F), pts) == 12.0
    assert _expr_val(MetricAggregate("avg", F), pts) == 4.0
    assert _expr_val(MetricAggregate("median", F), pts) == 4.0
    assert _expr_val(MetricAggregate("p50", F), pts) == 4.0
    assert _expr_val(MetricAggregate("p90", F), pts) == 6.0
    assert _expr_val(MetricAggregate("p95", F), pts) == 6.0
    assert math.isclose(_expr_val(MetricAggregate("std", F), pts), math.sqrt(8.0 / 3.0))
    assert _expr_val(MetricAggregate("std_s", F), pts) == 2.0
    assert _expr_val(MetricQuantile(F, 1), pts) == 2.0
    assert _expr_val(MetricQuantile(F, 25), pts) == 2.0
    assert _expr_val(MetricQuantile(F, 50), pts) == 4.0
    assert _expr_val(MetricQuantile(F, 75), pts) == 6.0
    assert _expr_val(MetricQuantile(F, 99), pts) == 6.0
    assert _expr_val(MetricQuantile(F, 100), pts) == 6.0
    # 指标名路径（旧口径）原样：count / avg / 跳过 None
    assert _expr_val(MetricAggregate("count", "kills"), pts) == 3.0
    assert _expr_val(MetricAggregate("avg", "kills"), pts) == 22.0 / 3.0
    # 其他表达式形状
    assert _expr_val(MetricAggregate("sum", MetricNeg(F)), pts) == -12.0
    assert _expr_val(MetricAggregate("max", MetricNeg(F)), pts) == -2.0
    assert _expr_val(MetricAggregate("min", MetricNeg(F)), pts) == -6.0
    assert _expr_val(MetricAggregate("avg", MetricNeg(F)), pts) == -4.0
    assert _expr_val(MetricAggregate("sum", MetricCall("abs", MetricBinary("-", "kills", 4))), pts) == 10.0
    assert (
        _expr_val(MetricAggregate("min", MetricCall("abs", MetricBinary("-", "kills", 4))), pts)
        == 1.0
    )
    assert (
        _expr_val(MetricAggregate("max", MetricCall("abs", MetricBinary("-", "kills", 4))), pts)
        == 5.0
    )
    assert (
        _expr_val(MetricAggregate("median", MetricCall("abs", MetricBinary("-", "kills", 4))), pts)
        == 4.0
    )
    assert _expr_val(MetricAggregate("sum", MetricBinary("*", "steps", 2)), pts) == 18.0
    assert _expr_val(MetricAggregate("avg", MetricBinary("*", "steps", 2)), pts) == 6.0
    assert _expr_val(MetricAggregate("median", MetricBinary("*", "steps", 2)), pts) == 4.0
    assert _expr_val(MetricAggregate("p90", MetricBinary("*", "steps", 2)), pts) == 10.0
    assert _expr_val(MetricQuantile(MetricBinary("*", "steps", 2), 50), pts) == 4.0
    # kills + reclaimed = [8, 12, 12]：sum 32 / median 12 / std sqrt(32 / 9) / std_s sqrt(16 / 3)
    assert _expr_val(MetricAggregate("sum", MetricBinary("+", "kills", "reclaimed")), pts) == 32.0
    assert _expr_val(MetricAggregate("median", MetricBinary("+", "kills", "reclaimed")), pts) == 12.0
    assert _expr_val(MetricAggregate("min", MetricBinary("+", "kills", "reclaimed")), pts) == 8.0
    assert math.isclose(
        _expr_val(MetricAggregate("std", MetricBinary("+", "kills", "reclaimed")), pts),
        math.sqrt(32.0 / 9.0),
    )
    assert math.isclose(
        _expr_val(MetricAggregate("std_s", MetricBinary("+", "kills", "reclaimed")), pts),
        math.sqrt(16.0 / 3.0),
    )
    assert _expr_val(MetricAggregate("sum", MetricCall("clamp", F, 0, 5)), pts) == 11.0
    assert _expr_val(MetricAggregate("sum", MetricCall("max", F, 5)), pts) == 16.0
    assert _expr_val(MetricAggregate("min", MetricCall("max", F, 5)), pts) == 5.0
    assert _expr_val(MetricQuantile(MetricCall("max", F, 5), 50), pts) == 5.0
    assert _expr_val(MetricAggregate("sum", MetricCall("round", MetricBinary("/", F, 4))), pts) == 3.0
    # 表达式里也可以直接出现常量函数（如 abs(-3)）
    assert _expr_val(MetricAggregate("avg", MetricCall("abs", -3)), pts) == 3.0

    # 10) 空候选集 / 单数值 / None / bool / 非数值 / NaN / 除零 / 未知指标
    assert (
        _val_err(lambda: compute_aggregates(MetricCompare(avg_f, ">=", 0), [], metric_getter=_synth_getter))
        == "聚合函数 'avg' 的表达式 (kills - reclaimed) 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(
            lambda: compute_aggregates(
                MetricCompare(MetricAggregate("avg", "kills"), ">=", 0), [], metric_getter=_synth_getter
            )
        )
        == "聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(
            lambda: compute_aggregates(MetricCompare(q_f, ">=", 0), [], metric_getter=_synth_getter)
        )
        == "聚合函数 'quantile' 的表达式 (kills - reclaimed) 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(
            lambda: compute_aggregates(
                MetricCompare(MetricQuantile("kills", 50), ">=", 0), [], metric_getter=_synth_getter
            )
        )
        == "聚合函数 'quantile' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）"
    )
    assert (
        _val_err(
            lambda: compute_aggregates(
                MetricCompare(MetricAggregate("std_s", F), ">=", 0), pts[:1], metric_getter=_synth_getter
            )
        )
        == "聚合函数 'std_s' 的表达式 (kills - reclaimed) 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    assert (
        _val_err(
            lambda: compute_aggregates(
                MetricCompare(MetricAggregate("std_s", "kills"), ">=", 0),
                pts[:1],
                metric_getter=_synth_getter,
            )
        )
        == "聚合函数 'std_s' 的指标 'kills' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
    )
    bad = _bad_expr_points()
    # 逐点表达式不跳过 None（第一个点 ok、第二个点 nil 为 None → 报错）
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("max", MetricBinary("+", "kills", 1)), bad))
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    # 指标名路径仍跳过 None（旧口径）
    assert _expr_val(MetricAggregate("max", "kills"), bad) == 2.0
    assert _expr_val(MetricAggregate("avg", "kills"), bad) == 2.0
    assert _expr_val(MetricAggregate("count", "kills"), bad) == 1.0
    assert _expr_val(MetricAggregate("count", "nil"), bad) == 0.0
    # 第二个点之前就报错的非法列（在 ok 点上就已经是 bool / 非数值 / NaN）
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("+", "flag", 1)), bad))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("+", "text", 1)), bad))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("+", "nan", 1)), bad))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("/", "kills", "zero")), bad))
        == "算术表达式除数不能为 0"
    )
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("%", "kills", "zero")), bad))
        == "算术表达式取模的除数不能为 0"
    )
    assert (
        _val_err(lambda: _expr_val(MetricAggregate("sum", MetricBinary("+", "nope", 1)), bad))
        == "未知指标 'nope'"
    )
    assert (
        _val_err(lambda: _expr_val(MetricQuantile(MetricBinary("+", "kills", "nil"), 50), bad))
        == "指标 'nil' 在该点为 None，不能用于算术表达式"
    )
    # 无上下文报错：文案用表达式描述
    assert (
        _val_err(lambda: _arith_value(avg_f, pts[0], _synth_getter))
        == f"聚合函数 avg((kills - reclaimed)) 需要在候选点集上求值{NO_CONTEXT}"
    )
    assert (
        _val_err(lambda: _arith_value(q_f, pts[0], _synth_getter))
        == f"聚合函数 quantile((kills - reclaimed), 50) 需要在候选点集上求值{NO_CONTEXT}"
    )

    # 11) 纯层过滤（F = [2, 4, 6]）
    def keep(expr):
        return _names(filter_by_metrics(pts, expr, metric_getter=_synth_getter))

    assert keep(MetricCompare(F, ">=", MetricAggregate("avg", F))) == ["b", "c"]
    assert keep(MetricCompare(F, ">", MetricQuantile(F, 50))) == ["c"]
    assert keep(MetricCompare(F, "<=", MetricAggregate("median", F))) == ["a", "b"]
    assert keep(MetricCompare(F, "==", MetricAggregate("min", F))) == ["a"]
    assert keep(MetricCompare(F, "==", MetricAggregate("max", F))) == ["c"]
    assert keep(MetricCompare(F, "==", MetricQuantile(F, 25))) == ["a"]
    assert keep(MetricCompare(F, "==", MetricQuantile(F, 75))) == ["c"]
    assert keep(MetricCompare(MetricBinary("-", F, MetricAggregate("avg", F)), ">=", 0)) == ["b", "c"]
    assert (
        keep(MetricCompare(MetricCall("abs", MetricBinary("-", F, MetricAggregate("avg", F))), "==", 2))
        == ["a", "c"]
    )
    assert keep(MetricCompare(MetricAggregate("avg", MetricBinary("+", "kills", "reclaimed")), ">", 10)) == [
        "a",
        "b",
        "c",
    ]
    assert (
        keep(
            MetricCompare(
                MetricCall("round", MetricAggregate("std", MetricBinary("+", "kills", "reclaimed"))),
                "==",
                2,
            )
        )
        == ["a", "b", "c"]
    )
    assert (
        keep(
            MetricCompare(
                MetricCall("round", MetricAggregate("std_s", MetricBinary("+", "kills", "reclaimed"))),
                "==",
                2,
            )
        )
        == ["a", "b", "c"]
    )
    assert keep(MetricCompare(MetricAggregate("avg", F), ">=", 0)) == ["a", "b", "c"]
    assert keep(MetricCompare(MetricAggregate("count", "kills"), "==", 3)) == ["a", "b", "c"]
    assert keep(
        MetricAll(
            (
                MetricCompare(F, ">", 2),
                MetricCompare(
                    "steps", "<", MetricAggregate("max", MetricBinary("*", "steps", 2))
                ),
            )
        )
    ) == ["b", "c"]
    assert keep(
        MetricAny(
            (
                MetricCompare(F, ">", 4),
                MetricCompare("steps", ">=", MetricAggregate("avg", "steps")),
            )
        )
    ) == ["b", "c"]
    assert keep(MetricNot(MetricCompare(F, ">", 4))) == ["a", "b"]
    # max(F, 5) = [5, 5, 6]，max(max(F, 5)) = 6 → 只有 c（6 == 6）命中
    assert keep(
        MetricCompare(MetricCall("max", F, 5), "==", MetricAggregate("max", MetricCall("max", F, 5)))
    ) == ["c"]
    assert keep(MetricCompare(MetricQuantile(F, 50), ">", MetricAggregate("median", F))) == []

    # 12) 四种写法等价（直接节点 / [node] / 双重取反归一为同一节点；{"all": [node]} 归一为单子 MetricAll）
    node = MetricCompare(F, ">=", MetricAggregate("avg", F))
    for written in (node, [node], MetricNot(MetricNot(node))):
        assert normalize_filter(written) == node
        assert keep(written) == ["b", "c"]
    assert normalize_filter({"all": [node]}) == MetricAll((node,))
    assert keep({"all": [node]}) == ["b", "c"]
    assert keep(MetricAll((node,))) == ["b", "c"]


def test_agg_expr_input_on_walkthrough_d_lmkd():
    """走查 HV：走查 D 2×2 `lmkd_whatif`（4 点）上聚合输入为逐点表达式 `reclaimed_file_kb - backpressure_steps * 50`。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    F = MetricBinary("-", "reclaimed_file_kb", MetricBinary("*", "backpressure_steps", 50))
    # F = [600, 600, 700, 700]：sum 2600 / avg 650 / median 650 / p50 600 / q25 600 / q75 700 / std 50 / std_s sqrt(10000 / 3)

    # 1) 过滤：F >= avg(F)（650）→ P2 / P3
    ge_avg = res.filter_grid(MetricCompare(F, ">=", MetricAggregate("avg", F)))
    assert isinstance(ge_avg, WhatIfResult) and ge_avg is not res
    assert _ids(ge_avg.points) == (id(pts[2]), id(pts[3]))
    assert ge_avg.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge_avg.values("reclaimed_file_kb") == [800, 800]
    assert ge_avg.values("backpressure_steps") == [2, 2]
    assert (
        describe_filter(MetricCompare(F, ">=", MetricAggregate("avg", F)))
        == "(reclaimed_file_kb - (backpressure_steps * 50)) >= "
        "avg((reclaimed_file_kb - (backpressure_steps * 50)))"
    )

    # 2) F > q50(F)（600）→ P2 / P3；F <= median(F)（650）→ P0 / P1；F == max / min / q25
    assert _ids(res.filter_grid(MetricCompare(F, ">", MetricQuantile(F, 50))).points) == (
        id(pts[2]),
        id(pts[3]),
    )
    le_median = res.filter_grid(MetricCompare(F, "<=", MetricAggregate("median", F)))
    assert _ids(le_median.points) == (id(pts[0]), id(pts[1]))
    assert le_median.axis_values == {SOME: (40.0,), THRASH: (50.0, 300.0)}
    assert _ids(res.filter_grid(MetricCompare(F, "==", MetricAggregate("max", F))).points) == (
        id(pts[2]),
        id(pts[3]),
    )
    assert _ids(res.filter_grid(MetricCompare(F, "==", MetricAggregate("min", F))).points) == (
        id(pts[0]),
        id(pts[1]),
    )
    assert _ids(res.filter_grid(MetricCompare(F, "==", MetricQuantile(F, 25))).points) == (
        id(pts[0]),
        id(pts[1]),
    )
    assert _ids(res.filter_grid(MetricCompare(F, "==", MetricQuantile(F, 75))).points) == (
        id(pts[2]),
        id(pts[3]),
    )

    # 3) 聚合常数断言（全留）：p50 600 / p90 700 / p95 700 / std 50 / std_s ≈ 57.735 / sum 2600
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    for expr in (
        MetricCompare(MetricAggregate("p50", F), "==", 600),
        MetricCompare(MetricAggregate("p90", F), "==", 700),
        MetricCompare(MetricAggregate("p95", F), "==", 700),
        MetricCompare(MetricAggregate("std", F), "==", 50),
        MetricCompare(MetricCall("round", MetricAggregate("std_s", F)), "==", 58),
        MetricCompare(MetricAggregate("sum", F), "==", 2600),
        MetricCompare(MetricAggregate("median", F), "==", 650),
        MetricCompare(MetricQuantile(F, 50), "==", 600),
        MetricCompare(MetricQuantile(F, 100), "==", 700),
    ):
        assert _ids(res.filter_grid(expr).points) == all_ids

    # 4) 表达式与聚合混算：F - avg(F) = [-50, -50, 50, 50]、abs(...) == 50、sum(F) / count(kills) == 650
    assert _ids(
        res.filter_grid(
            MetricCompare(MetricBinary("-", F, MetricAggregate("avg", F)), ">=", 0)
        ).points
    ) == (id(pts[2]), id(pts[3]))
    assert (
        _ids(
            res.filter_grid(
                MetricCompare(
                    MetricCall("abs", MetricBinary("-", F, MetricAggregate("avg", F))), "==", 50
                )
            ).points
        )
        == all_ids
    )
    assert (
        _ids(
            res.filter_grid(
                MetricCompare(
                    MetricCall(
                        "round",
                        MetricBinary(
                            "/",
                            MetricAggregate("sum", F),
                            MetricAggregate("count", "kills"),
                        ),
                    ),
                    "==",
                    650,
                )
            ).points
        )
        == all_ids
    )
    assert (
        _ids(
            res.filter_grid(
                MetricCompare(MetricAggregate("sum", MetricBinary("*", "kills", 100)), "==", 100)
            ).points
        )
        == all_ids
    )

    # 5) 与旧指标名聚合混用：kills > avg(kills)（0.25）→ 仅 P0
    only_p0 = res.filter_grid(MetricCompare("kills", ">", MetricAggregate("avg", "kills")))
    assert _ids(only_p0.points) == (id(pts[0]),)
    assert only_p0.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert only_p0.values("first_kill_step") == [2]

    # 6) all / any / not 组合
    both = res.filter_grid(
        MetricAll(
            (
                MetricCompare(F, ">=", MetricAggregate("avg", F)),
                MetricCompare("kills", "<=", MetricAggregate("avg", "kills")),
            )
        )
    )
    assert _ids(both.points) == (id(pts[2]), id(pts[3]))
    either = res.filter_grid(
        MetricAny(
            (
                MetricCompare(F, "==", MetricAggregate("min", F)),
                MetricCompare("kills", ">=", 1),
            )
        )
    )
    assert _ids(either.points) == (id(pts[0]), id(pts[1]))
    negated = res.filter_grid(MetricNot(MetricCompare(F, ">=", MetricAggregate("avg", F))))
    assert _ids(negated.points) == (id(pts[0]), id(pts[1]))
    assert (
        describe_filter(MetricNot(MetricCompare(F, ">=", MetricAggregate("avg", F))))
        == "非((reclaimed_file_kb - (backpressure_steps * 50)) >= "
        "avg((reclaimed_file_kb - (backpressure_steps * 50))))"
    )

    # 7) 四种写法等价
    node = MetricCompare(F, ">=", MetricAggregate("avg", F))
    for written in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        got = res.filter_grid(written)
        assert got is not res
        assert _ids(got.points) == (id(pts[2]), id(pts[3]))
        assert got.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}

    # 8) first_kill_step：指标名路径仍跳过 None（sum 2 / avg 2 / count 1，全留），表达式路径在 None 点报错
    for expr in (
        MetricCompare(MetricAggregate("sum", "first_kill_step"), ">=", 2),
        MetricCompare(MetricAggregate("avg", "first_kill_step"), "==", 2),
        MetricCompare(MetricAggregate("count", "first_kill_step"), "==", 1),
    ):
        assert _ids(res.filter_grid(expr).points) == all_ids
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("max", MetricBinary("+", "first_kill_step", 1)), ">=", 0)
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricQuantile(MetricBinary("-", "first_kill_step", 1), 50), ">=", 0)
            )
        )
        == "指标 'first_kill_step' 在该点为 None，不能用于算术表达式"
    )

    # 9) 空结果 / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(F, ">", MetricAggregate("max", F))))
        == "按指标条件 (reclaimed_file_kb - (backpressure_steps * 50)) > "
        "max((reclaimed_file_kb - (backpressure_steps * 50))) 过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("-", "nope", 1)), ">=", 0)
            )
        )
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]


def test_agg_expr_input_on_walkthrough_o_and_p_memcg():
    """走查 HW：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上聚合输入为逐点表达式。"""
    # ---- 走查 O：F = group.bg.throttled_steps * 10 + group.bg.swapped_kb / 100 ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("group.bg.throttled_steps") == [0, 0, 3, 1, 2, 0]
    assert og.values("group.bg.swapped_kb") == [0, 0, 0, 900, 0, 600]
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    F_o = MetricBinary(
        "+",
        MetricBinary("*", "group.bg.throttled_steps", 10),
        MetricBinary("/", "group.bg.swapped_kb", 100),
    )
    # F_o = [0, 0, 30, 19, 20, 6]：sum 75 / avg 12.5 / median 12.5 / p50 6 / q25 0 / q75 20 / q90 30 / min 0 / max 30
    ge_avg = og.filter_grid(MetricCompare(F_o, ">=", MetricAggregate("avg", F_o)))
    assert isinstance(ge_avg, MemcgWhatIfResult) and ge_avg is not og
    assert _ids(ge_avg.points) == (id(opt[2]), id(opt[3]), id(opt[4]))
    assert ge_avg.values("free_kb") == [2_900, 3_350, 2_900]
    assert (
        describe_filter(MetricCompare(F_o, ">=", MetricAggregate("avg", F_o)))
        == "((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100)) >= "
        "avg(((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100)))"
    )
    assert _ids(og.filter_grid(MetricCompare(F_o, ">", MetricAggregate("median", F_o))).points) == (
        id(opt[2]),
        id(opt[3]),
        id(opt[4]),
    )
    le_p50 = og.filter_grid(MetricCompare(F_o, "<=", MetricAggregate("p50", F_o)))
    assert _ids(le_p50.points) == (id(opt[0]), id(opt[1]), id(opt[5]))
    assert _ids(og.filter_grid(MetricCompare(F_o, "==", MetricAggregate("max", F_o))).points) == (
        id(opt[2]),
    )
    assert _ids(og.filter_grid(MetricCompare(F_o, "==", MetricAggregate("min", F_o))).points) == (
        id(opt[0]),
        id(opt[1]),
    )
    ge_q75 = og.filter_grid(MetricCompare(F_o, ">=", MetricQuantile(F_o, 75)))
    assert _ids(ge_q75.points) == (id(opt[2]), id(opt[4]))
    assert _ids(og.filter_grid(MetricCompare(F_o, "==", MetricQuantile(F_o, 25))).points) == (
        id(opt[0]),
        id(opt[1]),
    )
    assert _ids(og.filter_grid(MetricCompare(F_o, ">", MetricAggregate("avg", F_o))).points) == (
        id(opt[2]),
        id(opt[3]),
        id(opt[4]),
    )
    assert _ids(
        og.filter_grid(MetricCompare(MetricBinary("-", F_o, MetricAggregate("avg", F_o)), ">", 0)).points
    ) == (id(opt[2]), id(opt[3]), id(opt[4]))
    assert (
        _ids(
            og.filter_grid(
                MetricCompare(MetricCall("clamp", F_o, 0, 20), "==", 20)
            ).points
        )
        == (id(opt[2]), id(opt[4]))
    )
    assert (
        _ids(
            og.filter_grid(MetricCompare(MetricNeg(F_o), "<=", -19)).points
        )
        == (id(opt[2]), id(opt[3]), id(opt[4]))
    )
    all_o = (id(opt[0]), id(opt[1]), id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    for expr in (
        MetricCompare(MetricAggregate("sum", F_o), "==", 75),
        MetricCompare(MetricAggregate("avg", F_o), "==", 12.5),
        MetricCompare(MetricAggregate("median", F_o), "==", 12.5),
        MetricCompare(MetricAggregate("p90", F_o), "==", 30),
        MetricCompare(MetricQuantile(F_o, 90), "==", 30),
        MetricCompare(MetricQuantile(F_o, 50), "==", 6),
    ):
        assert _ids(og.filter_grid(expr).points) == all_o
    assert (
        _ids(
            og.filter_grid(
                MetricAll(
                    (
                        MetricCompare(F_o, ">=", MetricAggregate("avg", F_o)),
                        MetricCompare("free_kb", ">", 2_900),
                    )
                )
            ).points
        )
        == (id(opt[3]),)
    )
    assert (
        _val_err(
            lambda: og.filter_grid(MetricCompare(F_o, ">", MetricAggregate("max", F_o)))
        )
        == "按指标条件 ((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100)) > "
        "max(((group.bg.throttled_steps * 10) + (group.bg.swapped_kb / 100))) 过滤后没有任何点"
        "（当前网格共 6 个点）"
    )
    assert (
        _val_err(
            lambda: og.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("+", "bogus", 1)), ">=", 0)
            )
        )
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert len(og) == 6
    assert _ids(og.points) == all_o

    # ---- 走查 P：F = free_kb - 3250 ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("oom_kills_total") == [0, 0, 1, 1, 0, 0]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    F_p = MetricBinary("-", "free_kb", 3_250)
    # F_p = [0, 125, 200, 225, 0, 125]：sum 675 / avg 112.5 / median 125 / p50 125 / q25 0 / q75 125 / max 225
    p_ge_avg = pg.filter_grid(MetricCompare(F_p, ">=", MetricAggregate("avg", F_p)))
    assert isinstance(p_ge_avg, MemcgWhatIfResult) and p_ge_avg is not pg
    assert _ids(p_ge_avg.points) == (id(ppt[1]), id(ppt[2]), id(ppt[3]), id(ppt[5]))
    assert p_ge_avg.values("free_kb") == [3_375, 3_450, 3_475, 3_375]
    assert _ids(pg.filter_grid(MetricCompare(F_p, ">", MetricAggregate("median", F_p))).points) == (
        id(ppt[2]),
        id(ppt[3]),
    )
    assert _ids(pg.filter_grid(MetricCompare(F_p, ">", MetricQuantile(F_p, 50))).points) == (
        id(ppt[2]),
        id(ppt[3]),
    )
    assert _ids(pg.filter_grid(MetricCompare(F_p, "<=", MetricAggregate("p50", F_p))).points) == (
        id(ppt[0]),
        id(ppt[1]),
        id(ppt[4]),
        id(ppt[5]),
    )
    assert _ids(pg.filter_grid(MetricCompare(F_p, "==", MetricAggregate("max", F_p))).points) == (
        id(ppt[3]),
    )
    assert _ids(pg.filter_grid(MetricCompare(F_p, "==", MetricQuantile(F_p, 25))).points) == (
        id(ppt[0]),
        id(ppt[4]),
    )
    # q75：rank = (75 * 6 + 99) // 100 = 5 → 排序后第 5 个（200.0）→ >= 200 得 P2 / P3
    assert _ids(pg.filter_grid(MetricCompare(F_p, ">=", MetricQuantile(F_p, 75))).points) == (
        id(ppt[2]),
        id(ppt[3]),
    )
    all_p = tuple(id(p) for p in ppt)
    for expr in (
        MetricCompare(MetricAggregate("sum", F_p), "==", 675),
        MetricCompare(MetricAggregate("avg", F_p), "==", 112.5),
        MetricCompare(MetricAggregate("median", F_p), "==", 125),
        MetricCompare(MetricAggregate("p90", F_p), "==", 225),
        MetricCompare(MetricQuantile(F_p, 90), "==", 225),
    ):
        assert _ids(pg.filter_grid(expr).points) == all_p
    # 与旧指标名聚合混用：oom_kills_total > avg(oom_kills_total)（2/6）→ P2 / P3；count(first_oom_kill_step) == 2 全留
    assert _ids(
        pg.filter_grid(MetricCompare("oom_kills_total", ">", MetricAggregate("avg", "oom_kills_total"))).points
    ) == (id(ppt[2]), id(ppt[3]))
    assert _ids(
        pg.filter_grid(MetricCompare(MetricAggregate("count", "first_oom_kill_step"), "==", 2)).points
    ) == all_p
    assert _ids(
        pg.filter_grid(MetricCompare(MetricAggregate("avg", "first_oom_kill_step"), "==", 3)).points
    ) == all_p
    # first_oom_kill_step：指标名路径跳过 None，表达式路径报错
    assert (
        _val_err(
            lambda: pg.filter_grid(
                MetricCompare(MetricAggregate("max", MetricBinary("+", "first_oom_kill_step", 1)), ">=", 0)
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(
            lambda: pg.filter_grid(
                MetricCompare(MetricQuantile(MetricBinary("-", "first_oom_kill_step", 1), 50), ">=", 0)
            )
        )
        == "指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: pg.filter_grid(MetricCompare(F_p, ">", 999)))
        == "按指标条件 (free_kb - 3250) > 999 过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]


def test_agg_expr_input_on_cost_benefit_reports():
    """走查 HX：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上聚合输入为逐点表达式。"""
    # ---- 走查 G：G_f = peak_some - backpressure_steps * 5 = [13, 16, 25, 28] ----
    cb = _walk_g_report()
    assert len(cb) == 4
    assert isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    G_f = MetricBinary("-", "peak_some", MetricBinary("*", "backpressure_steps", 5))
    # G_f = [13, 16, 25, 28]：sum 82 / avg 20.5 / median 20.5 / p50 16 / q25 13 / q75 25 / max 28

    ge_avg = cb.filter_grid(MetricCompare(G_f, ">=", MetricAggregate("avg", G_f)))
    assert isinstance(ge_avg, CostBenefitReport) and ge_avg is not cb
    assert _ids(ge_avg.rows) == (id(r2), id(r3))
    assert _ids(ge_avg.grid.points) == (id(g2), id(g3))
    assert ge_avg.some_thresholds == (20.0,)
    assert ge_avg.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in ge_avg.rows] == [30.0, 33.0]
    assert (
        describe_filter(MetricCompare(G_f, ">=", MetricAggregate("avg", G_f)))
        == "(peak_some - (backpressure_steps * 5)) >= avg((peak_some - (backpressure_steps * 5)))"
    )
    gt_q50 = cb.filter_grid(MetricCompare(G_f, ">", MetricQuantile(G_f, 50)))
    assert _ids(gt_q50.rows) == (id(r2), id(r3))
    le_median = cb.filter_grid(MetricCompare(G_f, "<=", MetricAggregate("median", G_f)))
    assert _ids(le_median.rows) == (id(r0), id(r1))
    assert le_median.some_thresholds == (6.0,)
    assert _ids(cb.filter_grid(MetricCompare(G_f, "==", MetricAggregate("max", G_f))).rows) == (id(r3),)
    assert cb.filter_grid(MetricCompare(G_f, "==", MetricAggregate("max", G_f))).some_thresholds == (
        20.0,
    )
    assert _ids(cb.filter_grid(MetricCompare(G_f, "==", MetricAggregate("min", G_f))).rows) == (id(r0),)
    assert _ids(cb.filter_grid(MetricCompare(G_f, ">=", MetricQuantile(G_f, 75))).rows) == (
        id(r2),
        id(r3),
    )
    assert _ids(
        cb.filter_grid(MetricCompare(MetricBinary("-", G_f, MetricAggregate("avg", G_f)), ">=", 7.5)).rows
    ) == (id(r3),)
    assert _ids(
        cb.filter_grid(
            MetricCompare(
                MetricCall("abs", MetricBinary("-", G_f, MetricAggregate("avg", G_f))), ">=", 7.5
            )
        ).rows
    ) == (id(r0), id(r3))
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    for expr in (
        MetricCompare(MetricAggregate("sum", G_f), "==", 82),
        MetricCompare(MetricAggregate("avg", G_f), "==", 20.5),
        MetricCompare(MetricAggregate("median", G_f), "==", 20.5),
        MetricCompare(MetricAggregate("p50", G_f), "==", 16),
        MetricCompare(MetricQuantile(G_f, 25), "==", 13),
        MetricCompare(MetricAggregate("max", G_f), "==", 28),
    ):
        assert _ids(cb.filter_grid(expr).rows) == all_cb
    # 与旧指标名聚合混用：peak_some > avg(peak_some)（28.0）→ C / D
    assert _ids(
        cb.filter_grid(MetricCompare("peak_some", ">", MetricAggregate("avg", "peak_some"))).rows
    ) == (id(r2), id(r3))
    # 空结果 / 非数值快照字段 / 未知指标 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare(G_f, ">", 99)))
        == "按指标条件 (peak_some - (backpressure_steps * 5)) > 99 过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare(
                    MetricAggregate("avg", MetricBinary("+", "zram_compress_order", 1)), ">=", 0
                )
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("+", "bogus", 1)), ">=", 0)
            )
        )
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)

    # ---- 走查 Q：Q_f = compress_ms * 2 + total_reclaimed_kb / 100 ----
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
    Q_f = MetricBinary(
        "+",
        MetricBinary("*", "compress_ms", 2),
        MetricBinary("/", "total_reclaimed_kb", 100),
    )
    # Q_f = [0, 0, 0, 0, 2, 2, 11, 20, 2, 2, 8, 14]：
    # sum 61 / avg 61/12 / median 2 / p50 2 / q25 0 / q75 8 / q90 14 / q95 20 / max 20

    ge_avg = mq.filter_grid(MetricCompare(Q_f, ">=", MetricAggregate("avg", Q_f)))
    assert isinstance(ge_avg, MemcgCostBenefitReport) and ge_avg is not mq
    assert _ids(ge_avg.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(ge_avg.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert ge_avg.high_kb == (1_000, 1_600)
    assert ge_avg.zram_limit_kb == (1_000,)
    assert ge_avg.compress_ms_per_mb == (0.0, 5.12)
    assert (
        describe_filter(MetricCompare(Q_f, ">=", MetricAggregate("avg", Q_f)))
        == "((compress_ms * 2) + (total_reclaimed_kb / 100)) >= "
        "avg(((compress_ms * 2) + (total_reclaimed_kb / 100)))"
    )
    assert _ids(mq.filter_grid(MetricCompare(Q_f, ">", MetricAggregate("median", Q_f))).rows) == (
        id(R[6]),
        id(R[7]),
        id(R[10]),
        id(R[11]),
    )
    eq_p50 = mq.filter_grid(MetricCompare(Q_f, "==", MetricAggregate("p50", Q_f)))
    assert _ids(eq_p50.rows) == (id(R[4]), id(R[5]), id(R[8]), id(R[9]))
    assert eq_p50.high_kb == (1_000, 1_600)
    assert eq_p50.zram_limit_kb == (0,)
    assert _ids(mq.filter_grid(MetricCompare(Q_f, ">=", MetricQuantile(Q_f, 75))).rows) == (
        id(R[6]),
        id(R[7]),
        id(R[10]),
        id(R[11]),
    )
    low = mq.filter_grid(MetricCompare(Q_f, "<=", MetricQuantile(Q_f, 25)))
    assert _ids(low.rows) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]))
    assert low.high_kb == (0,)
    assert low.zram_limit_kb == (0, 1_000)
    assert _ids(mq.filter_grid(MetricCompare(Q_f, ">", MetricQuantile(Q_f, 50))).rows) == (
        id(R[6]),
        id(R[7]),
        id(R[10]),
        id(R[11]),
    )
    top = mq.filter_grid(MetricCompare(Q_f, ">=", MetricQuantile(Q_f, 90)))
    assert _ids(top.rows) == (id(R[7]), id(R[11]))
    assert top.high_kb == (1_000, 1_600)
    assert top.zram_limit_kb == (1_000,)
    assert top.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in top.rows] == [4.5, 3.0]
    peak = mq.filter_grid(MetricCompare(Q_f, ">=", MetricQuantile(Q_f, 95)))
    assert _ids(peak.rows) == (id(R[7]),)
    assert peak.high_kb == (1_000,)
    assert _ids(mq.filter_grid(MetricCompare(Q_f, "==", MetricAggregate("max", Q_f))).rows) == (
        id(R[7]),
    )
    all_q = tuple(id(R[i]) for i in range(12))
    for expr in (
        MetricCompare(MetricAggregate("sum", Q_f), "==", 61),
        MetricCompare(MetricAggregate("avg", Q_f), "==", 61 / 12),
        MetricCompare(MetricAggregate("median", Q_f), "==", 2),
        MetricCompare(MetricAggregate("p90", Q_f), "==", 14),
        MetricCompare(MetricAggregate("p95", Q_f), "==", 20),
    ):
        assert _ids(mq.filter_grid(expr).rows) == all_q
    # 组合：floor / all / any
    assert _ids(mq.filter_grid(MetricCompare(MetricCall("floor", Q_f), "==", 8)).rows) == (
        id(R[10]),
    )
    assert _ids(
        mq.filter_grid(MetricCompare(MetricBinary("-", Q_f, MetricAggregate("avg", Q_f)), ">", 8)).rows
    ) == (id(R[7]), id(R[11]))
    assert _ids(
        mq.filter_grid(
            MetricAll(
                (
                    MetricCompare(Q_f, ">=", 8),
                    MetricCompare("compress_ms", ">", 0),
                )
            )
        ).rows
    ) == (id(R[7]), id(R[11]))
    assert _ids(
        mq.filter_grid(
            MetricAny(
                (
                    MetricCompare(Q_f, "==", 0),
                    MetricCompare("compress_ms", ">=", 4.0),
                )
            )
        ).rows
    ) == (id(R[0]), id(R[1]), id(R[2]), id(R[3]), id(R[7]))
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare(Q_f, ">", 99)))
        == "按指标条件 ((compress_ms * 2) + (total_reclaimed_kb / 100)) > 99 "
        "过滤后没有任何行（当前报告共 12 行）"
    )
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("+", "group.bg.high_kb", 1)), ">=", 0)
            )
        )
        == "未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'"
    )
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert _ids(mq.grid.points) == tuple(id(GP[i]) for i in range(12))
    assert mq.high_kb == (0, 1_000, 1_600)


def test_agg_expr_input_on_global_whatif_and_report():
    """走查 HY：整机联动 CP 2×2 网格与 DI 3 行报告（含 criteria 子集、链式子报告）上聚合输入为逐点表达式。"""
    # ---- what-if：CP 2×2，C_f = lmkd_kills * 10 - lmkd_blocked_steps = [20, 18, 7, 7] ----
    res = _cp_scan()
    assert len(res) == 4
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert _cp_params(res) == [(800, 0), (800, 1000), (850, 0), (850, 1000)]
    assert res.values("lmkd_kills") == [2, 2, 1, 1]
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert res.values("first_under_min_step") == [None, 1, 1, 1]
    pts = res.points
    C_f = MetricBinary(
        "-", MetricBinary("*", "lmkd_kills", 10), "lmkd_blocked_steps"
    )
    # C_f = [20, 18, 7, 7]：sum 52 / avg 13 / median 12.5 / p50 7 / q25 7 / q75 18 / max 20

    ge_avg = res.filter_grid(MetricCompare(C_f, ">=", MetricAggregate("avg", C_f)))
    assert isinstance(ge_avg, MemcgGlobalWhatIfResult) and ge_avg is not res
    assert _ids(ge_avg.points) == (id(pts[0]), id(pts[1]))
    assert ge_avg.axis_names == res.axis_names
    assert ge_avg.axis_values == {MIN_ADJ: (800,), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge_avg) == [(800, 0), (800, 1000)]
    assert ge_avg.values("lmkd_kills") == [2, 2]
    assert (
        describe_filter(MetricCompare(C_f, ">=", MetricAggregate("avg", C_f)))
        == "((lmkd_kills * 10) - lmkd_blocked_steps) >= "
        "avg(((lmkd_kills * 10) - lmkd_blocked_steps))"
    )
    assert _ids(res.filter_grid(MetricCompare(C_f, ">", MetricQuantile(C_f, 50))).points) == (
        id(pts[0]),
        id(pts[1]),
    )
    le_median = res.filter_grid(MetricCompare(C_f, "<=", MetricAggregate("median", C_f)))
    assert _ids(le_median.points) == (id(pts[2]), id(pts[3]))
    assert le_median.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert _ids(res.filter_grid(MetricCompare(C_f, "==", MetricAggregate("min", C_f))).points) == (
        id(pts[2]),
        id(pts[3]),
    )
    assert _ids(res.filter_grid(MetricCompare(C_f, "==", MetricAggregate("max", C_f))).points) == (
        id(pts[0]),
    )
    assert _ids(res.filter_grid(MetricCompare(C_f, ">=", MetricQuantile(C_f, 75))).points) == (
        id(pts[0]),
        id(pts[1]),
    )
    assert _ids(
        res.filter_grid(MetricCompare(MetricBinary("-", C_f, MetricAggregate("avg", C_f)), ">=", 5)).points
    ) == (id(pts[0]), id(pts[1]))
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))
    for expr in (
        MetricCompare(MetricAggregate("sum", C_f), "==", 52),
        MetricCompare(MetricAggregate("avg", C_f), "==", 13),
        MetricCompare(MetricAggregate("median", C_f), "==", 12.5),
        MetricCompare(MetricAggregate("p50", C_f), "==", 7),
        MetricCompare(MetricAggregate("p90", C_f), "==", 20),
        MetricCompare(MetricQuantile(C_f, 25), "==", 7),
    ):
        assert _ids(res.filter_grid(expr).points) == all_ids

    # 1) criteria 子集 {TIMEOUT: 1000}：[20 - 2 = 18, 10 - 3 = 7] → avg 12.5 / q50 7 / q75 18
    sliced = res.filter_grid(
        MetricCompare(C_f, ">=", MetricAggregate("avg", C_f)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced.points) == (id(pts[1]),)
    assert sliced.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert _cp_params(sliced) == [(800, 1000)]
    assert sliced.values("lmkd_kills") == [2]
    assert sliced.values("lmkd_blocked_steps") == [2]
    sliced_top = res.filter_grid(
        MetricCompare(C_f, ">=", MetricQuantile(C_f, 75)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_top.points) == (id(pts[1]),)
    sliced_above = res.filter_grid(
        MetricCompare(C_f, ">", MetricQuantile(C_f, 50)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_above.points) == (id(pts[1]),)
    assert sliced_above.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    sliced_low = res.filter_grid(
        MetricCompare(C_f, "<=", MetricQuantile(C_f, 50)), criteria={TIMEOUT: 1000}
    )
    assert _ids(sliced_low.points) == (id(pts[3]),)
    assert _cp_params(sliced_low) == [(850, 1000)]
    assert sliced_low.values("lmkd_blocked_steps") == [3]

    # 2) 与旧指标名聚合混用：lmkd_kills > avg(lmkd_kills)（1.5）→ 前两点；first_under_min_step 指标名路径跳过 None
    assert _ids(
        res.filter_grid(MetricCompare("lmkd_kills", ">", MetricAggregate("avg", "lmkd_kills"))).points
    ) == (id(pts[0]), id(pts[1]))
    for expr in (
        MetricCompare(MetricAggregate("sum", "first_under_min_step"), "==", 3),
        MetricCompare(MetricAggregate("count", "first_under_min_step"), "==", 3),
        MetricCompare(MetricAggregate("max", "first_under_min_step"), "==", 1),
    ):
        assert _ids(res.filter_grid(expr).points) == all_ids
    # 表达式路径遇 None 报错
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("max", MetricBinary("+", "first_under_min_step", 1)), ">=", 0)
            )
        )
        == "指标 'first_under_min_step' 在该点为 None，不能用于算术表达式"
    )

    # 3) 空结果 / 未知指标 / 空条件 / 原网格不变
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare(C_f, ">", 99)))
        == "按指标条件 ((lmkd_kills * 10) - lmkd_blocked_steps) > 99 过滤后没有任何点"
        "（当前子网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("+", "no_such_metric", 1)), ">=", 0)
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

    # ---- 代价-收益报告：DI 3 行，D_f = lmkd_kills * 10 - lmkd_blocked_steps = [20, 18, 7] ----
    rep = _di_report()
    assert len(rep) == 3
    assert rep.grid.values("lmkd_kills") == [2, 2, 1]
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
    assert rep.lmkd_kill_timeout_ms == (0, 1_000, 2_000)
    R = rep.rows
    GP = rep.grid.points
    D_f = MetricBinary("-", MetricBinary("*", "lmkd_kills", 10), "lmkd_blocked_steps")
    # D_f = [20, 18, 7]：sum 45 / avg 15 / median 18 / p50 18 / q25 7 / q75 20 / max 20

    high_rows = rep.filter_grid(MetricCompare(D_f, ">=", MetricAggregate("avg", D_f)))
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
        describe_filter(MetricCompare(D_f, ">=", MetricAggregate("avg", D_f)))
        == "((lmkd_kills * 10) - lmkd_blocked_steps) >= "
        "avg(((lmkd_kills * 10) - lmkd_blocked_steps))"
    )
    assert _ids(rep.filter_grid(MetricCompare(D_f, ">", MetricAggregate("median", D_f))).rows) == (
        id(R[0]),
    )
    le_p50 = rep.filter_grid(MetricCompare(D_f, "<=", MetricAggregate("p50", D_f)))
    assert _ids(le_p50.rows) == (id(R[1]), id(R[2]))
    assert le_p50.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert _ids(rep.filter_grid(MetricCompare(D_f, "==", MetricAggregate("min", D_f))).rows) == (
        id(R[2]),
    )
    assert _ids(rep.filter_grid(MetricCompare(D_f, ">=", MetricQuantile(D_f, 75))).rows) == (
        id(R[0]),
    )
    assert _ids(rep.filter_grid(MetricCompare(D_f, ">=", MetricQuantile(D_f, 25))).rows) == tuple(
        id(r) for r in R
    )
    assert _ids(
        rep.filter_grid(MetricCompare(MetricBinary("-", D_f, MetricAggregate("avg", D_f)), ">=", 3)).rows
    ) == (id(R[0]), id(R[1]))
    all_rows = (id(R[0]), id(R[1]), id(R[2]))
    for expr in (
        MetricCompare(MetricAggregate("sum", D_f), "==", 45),
        MetricCompare(MetricAggregate("avg", D_f), "==", 15),
        MetricCompare(MetricAggregate("median", D_f), "==", 18),
        MetricCompare(MetricAggregate("p90", D_f), "==", 20),
        MetricCompare(MetricQuantile(D_f, 50), "==", 18),
    ):
        assert _ids(rep.filter_grid(expr).rows) == all_rows

    # 4) 链式：行 0 / 1 子报告（lmkd_kills [2, 2]、lmkd_blocked_steps [0, 2]）→ D_f [20, 18]，avg 19
    chained = high_rows.filter_grid(MetricCompare(D_f, ">=", MetricAggregate("avg", D_f)))
    assert chained is not high_rows
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[0]),)
    assert _ids(chained.grid.points) == (id(GP[0]),)
    assert chained.lmkd_kill_timeout_ms == (0,)
    assert chained.grid.values("lmkd_kills") == [2]
    assert chained.grid.values("lmkd_blocked_steps") == [0]
    # 单行子报告（D_f [20]）上 avg 重算 20 → 仍留行 0
    chained_one = chained.filter_grid(MetricCompare(D_f, ">=", MetricAggregate("avg", D_f)))
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[0]),)
    assert chained_one.lmkd_kill_timeout_ms == (0,)
    assert (
        _val_err(
            lambda: high_rows.filter_grid(MetricCompare(D_f, ">", MetricAggregate("max", D_f)))
        )
        == "按指标条件 ((lmkd_kills * 10) - lmkd_blocked_steps) > "
        "max(((lmkd_kills * 10) - lmkd_blocked_steps)) 过滤后没有任何行（当前子报告共 2 行）"
    )

    # 5) 空结果 / 未知指标 / 不在行摘要的列 / 空条件 / 原报告不变
    assert (
        _val_err(lambda: rep.filter_grid(MetricCompare(D_f, ">", 99)))
        == "按指标条件 ((lmkd_kills * 10) - lmkd_blocked_steps) > 99 过滤后没有任何行"
        "（当前子报告共 3 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare(MetricAggregate("avg", MetricBinary("+", "bogus", 1)), ">=", 0)
            )
        )
        == "未知的 MemcgGlobalCostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare(
                    MetricAggregate("avg", MetricBinary("+", "first_under_min_step", 1)), ">=", 0
                )
            )
        )
        == "未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'"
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
