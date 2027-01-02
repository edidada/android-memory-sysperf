"""按轴分组任意整数分位节点 MetricGroupQuantile(axis, metric, q)（7.57；knowledge/04 第 4.42 节）。

7.56 报告 §6 遗留第 1 条挂着「按轴分组聚合剩余维度：quantile_by(axis, metric, q) / wmedian_by / 加权分位」。
7.57 补上通用分组分位节点：

- `MetricGroupQuantile(axis, metric, q)`：语义 = 候选点集按 `axis_getter(point, axis)` 的取值分区（默认 `point_axis` 读
  `point.params[axis]`，保持首次出现顺序），同组点上按 `_collect_operand_numbers` 取数值（指标名跳过 `None`、逐点表达式遇 `None`
  报错不跳过），调用 `nearest_rank_percentile(numbers, q)` 求最近秩第 `q` 百分位，得到 `{组值: float}` 表；
- 构造校验顺序 = 轴名 → 指标输入（`_check_aggregate_input`）→ `q`（1 ~ 100 整数非 bool）；
- 组内空数值集报 `分组聚合 'quantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`；单数值组恒取该值；
- 描述 `_describe_arith` 写 `quantile_by(轴, 输入描述, q)`；`_normalize_filter` 拒直接当条件
  （`聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- `_contains_aggregate` / `_check_aggregate_input` / `_arith_value` / `_collect_arith_aggregates` / `_collect_aggregates` /
  `compute_aggregates` / `_describe_arith` / `_normalize_filter` 认 `MetricGroupQuantile`；六个结果类模块同样导出该类。

走查 IJ ~ IN：
- IJ 纯层：六模块同导出、构造 / 字段 / `==` / `hash` / `repr` / 去重、校验顺序与全部报错文案、正反向嵌套被拒、可作算术操作数、
  直接当条件被拒、描述、合成 6 点表（`kills` 组 g = X [5,7,8] / Y [2,4,9]、h = 1 [2,5,7,9] / 2 [4,8]）的多个分位表、与
  `p50_by / p90_by / p95_by` 数值一致但与 `median_by` 不同、自定义 `axis_getter` 按 `steps` 分组、调用计数、报错点表（空组 /
  空数值集 / 单数值组 / 表达式 / 7.47 三文案 / 未知轴 / 无 params / 不可哈希）、`_arith_value` 三报错、空点集、纯层过滤；
- IK 走查 D 2×2 `lmkd_whatif`：`kills >= quantile_by(SOME, kills, 90)` → P0 / P2 / P3、`kills > quantile_by(SOME, kills, 50)`
  → 仅 P0、`reclaimed_file_kb >= quantile_by(SOME, reclaimed_file_kb, 50)` 全 4 点、`backpressure_steps >= quantile_by(THRASH,
  backpressure_steps, 90)` → P2 / P3、`first_kill_step` 6.0 组空数值集报错、空结果、未知轴 / 指标、`[]`、原网格不变；
- IL 走查 O / P `memcg_whatif`：O `quantile_by(BG_HIGH, free_kb, 50) = {0: 2 700, 1 000: 2 900, 1 600: 2 900}`、
  `free_kb >` 它 → O3 / O5、`>=` q90 → O0 / O1 / O3 / O5、`>= quantile_by(ZRAM, free_kb, 50)` → O2 ~ O5；P
  `quantile_by(APP_MAX, free_kb, 90)` → P1 / P3 / P5、`free_kb > quantile_by(CR, free_kb, 50)` → P2 / P3、`first_oom_kill_step`
  组 0 空、空结果、未知指标、原网格不变；
- IM 走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport`：CB `peak_some >= quantile_by(SOME, peak_some, 90)`
  → r1 / r3、`peak_some > quantile_by(SWAP_COST_CB, peak_some, 50)` → r2 / r3、`backpressure_steps` 组 q50 全留；Q
  `quantile_by(BG_HIGH, total_reclaimed_kb, 50) = {0: 0, 1 000: 200, 1 600: 200}` → `>` 它留行 6 / 7 / 10 / 11、
  `quantile_by(ZRAM, total_reclaimed_kb, 50) = {0: 200, 1 000: 800}` → `>=` 留行 4 ~ 11、`compress_ms > quantile_by(ZRAM,
  compress_ms, 75)` → 仅行 7、`>=` 它 → 行 0 / 1 / 4 / 5 / 7 / 8 / 9 / 11（zram=0 组阈值为 0.0，`>=` 含该组全部 0.0 行）、`compress_ms > quantile_by(ZRAM, compress_ms, 90)` 空结果、未知指标、原报告不变；
- IN 整机联动两层：CP 2×2 `lmkd_blocked_steps >= quantile_by(MIN_ADJ, lmkd_blocked_steps, 90)` → 点 1 ~ 3、
  `> q50` → 仅点 1、`>= quantile_by(TIMEOUT, ..., 90)` → 点 2 / 3、`first_under_min_step` 跳过 None、`criteria={TIMEOUT: 1000}`
  子集重算 → 仅点 3、`all` / `not`、空结果、未知指标 / 轴、`[]`、原网格不变；DI 3 行报告 `lmkd_blocked_steps >= quantile_by(LOW,
  ..., 50)` → 行 1 / 2、`>= q90` 仅行 2、`<= q50` 行 0 / 1、`quantile_by(TIMEOUT, ..., 50) == 2` 仅行 1、链式 2 行子报告与单行子报告、
  链式 / 原报告空结果、未知指标、`[]`、原报告不变。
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
    MetricGroupQuantile,
    MetricGroupWeighted,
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
# 7.57：按轴分组任意整数分位节点 MetricGroupQuantile(axis, metric, q)
# ---------------------------------------------------------------------------


def _gbq(axis, metric, q):
    return MetricGroupQuantile(axis, metric, q)


def _group_quant_val(node, points, **kwargs):
    """在 points 上求单个分组分位节点的组值表（经 compute_aggregates）。"""
    got = compute_aggregates(
        MetricCompare(node, ">=", 0),
        points,
        metric_getter=kwargs.pop("metric_getter", _synth_getter),
        **kwargs,
    )
    assert list(got) == [node]
    return got[node]


def test_group_quantile_pure_layer():
    """走查 IJ：纯层（导出 / 构造校验 / 嵌套 / 描述 / 求值 / 调用计数 / 报错点表 / 纯层过滤）。"""
    # 1) 六模块同导出 + 三报告类 point_axis 仍在
    for mod in (
        cost_benefit_mod,
        lmkd_whatif_mod,
        memcg_cost_benefit_mod,
        memcg_global_cost_benefit_mod,
        memcg_global_whatif_mod,
        memcg_whatif_mod,
    ):
        assert mod.MetricGroupQuantile is MetricGroupQuantile
    assert mgf.MetricGroupQuantile is MetricGroupQuantile
    for mod in (cost_benefit_mod, memcg_cost_benefit_mod, memcg_global_cost_benefit_mod):
        assert mod.point_axis is point_axis

    # 2) 构造 / 字段 / == / hash / repr / 去重
    node = MetricGroupQuantile("g", "kills", 90)
    assert node.axis == "g" and node.metric == "kills" and node.q == 90
    assert repr(node) == "MetricGroupQuantile(axis='g', metric='kills', q=90)"
    same = _gbq("g", "kills", 90)
    assert node == same and hash(node) == hash(same)
    assert len({node, same}) == 1
    assert node != _gbq("g", "kills", 50)
    assert node != _gbq("h", "kills", 90)
    assert node != _gbq("g", "reclaimed", 90)
    assert node != _gba("p90_by", "g", "kills")
    assert node != MetricQuantile("kills", 90)
    assert _gbq("g", "kills", 1).q == 1 and _gbq("g", "kills", 100).q == 100

    # 3) 校验顺序：轴名 → 指标输入 → q
    assert _val_err(lambda: MetricGroupQuantile("", "kills", 50)) == "分组轴名必须是非空字符串，得到 ''"
    assert _val_err(lambda: MetricGroupQuantile(None, "kills", 50)) == "分组轴名必须是非空字符串，得到 None"
    assert _val_err(lambda: MetricGroupQuantile(5, "kills", 50)) == "分组轴名必须是非空字符串，得到 5"
    assert _val_err(lambda: MetricGroupQuantile("", 123, 0)) == "分组轴名必须是非空字符串，得到 ''"
    assert (
        _val_err(lambda: MetricGroupQuantile("g", "", 50))
        == "聚合函数的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricGroupQuantile("g", None, 50))
        == "聚合函数的指标名必须是非空字符串，得到 None"
    )
    assert (
        _val_err(lambda: MetricGroupQuantile("g", 5, 50))
        == "聚合函数的指标名必须是非空字符串，得到 5"
    )
    assert (
        _val_err(lambda: MetricGroupQuantile("g", True, 50))
        == "聚合函数的指标名必须是非空字符串，得到 True"
    )
    assert (
        _val_err(lambda: MetricGroupQuantile("g", [], 50))
        == "聚合函数的指标名必须是非空字符串，得到 []"
    )
    # 指标输入先于 q（MetricQuantile 同口径）
    assert (
        _val_err(lambda: MetricGroupQuantile("g", "", 0))
        == "聚合函数的指标名必须是非空字符串，得到 ''"
    )
    assert (
        _val_err(lambda: MetricGroupQuantile("g", MetricAggregate("avg", "kills"), 0))
        == "聚合函数的输入不能再嵌套聚合函数，得到 avg(kills)"
    )
    for bad_q, shown in (
        (0, "0"),
        (101, "101"),
        (-1, "-1"),
        (True, "True"),
        (False, "False"),
        (50.0, "50.0"),
        ("90", "'90'"),
        (None, "None"),
    ):
        assert (
            _val_err(lambda q=bad_q: MetricGroupQuantile("g", "kills", q))
            == f"分位 q 必须是 1 ~ 100 的整数，得到 {shown}"
        )

    # 4) 嵌套边界：直接传入 / 表达式中出现聚合都被拒
    inner = _gbq("h", "kills", 50)
    assert (
        _val_err(lambda: _gbq("g", inner, 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(h, kills, 50)"
    )
    assert (
        _val_err(lambda: MetricAggregate("avg", node))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: MetricQuantile(node, 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", node, "steps"))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: MetricGroupAggregate("avg_by", "h", node))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: MetricGroupWeighted("wavg_by", "h", node, "steps"))
        == "聚合函数的输入不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: _gbq("h", MetricBinary("+", node, 1), 50))
        == "聚合函数的输入不能再嵌套聚合函数，得到 (quantile_by(g, kills, 90) + 1)"
    )
    assert (
        _val_err(lambda: MetricWeighted("wavg", "kills", node))
        == "加权聚合的权重不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )
    assert (
        _val_err(lambda: MetricGroupWeighted("wavg_by", "h", "kills", node))
        == "分组加权聚合的权重不能再嵌套聚合函数，得到 quantile_by(g, kills, 90)"
    )

    # 5) 可作各类算术操作数 / 不能直接当条件
    expr_operands = (
        MetricBinary("+", node, 1),
        MetricBinary("*", 2, node),
        MetricCall("floor", node),
        MetricNeg(node),
        MetricCompare("kills", ">", node),
        MetricCompare(node, ">=", 0),
    )
    assert all(x is not None for x in expr_operands)
    assert (
        _val_err(lambda: normalize_filter(node))
        == "聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNot(node)))
        == "聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: check_filter_expr(node))
        == "聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )
    assert (
        _val_err(lambda: normalize_filter(MetricNeg(node)))
        == "算术节点 -quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较"
    )

    # 6) 描述
    assert _describe_arith(node) == "quantile_by(g, kills, 90)"
    assert (
        _describe_arith(MetricGroupQuantile("g", MetricBinary("-", "kills", "reclaimed"), 50))
        == "quantile_by(g, (kills - reclaimed), 50)"
    )
    assert _describe_arith(MetricNeg(node)) == "-quantile_by(g, kills, 90)"
    assert _describe_arith(MetricBinary("+", node, 1)) == "(quantile_by(g, kills, 90) + 1)"
    assert _describe_arith(MetricCall("floor", node)) == "floor(quantile_by(g, kills, 90))"
    assert describe_filter(MetricCompare("kills", ">", node)) == "kills > quantile_by(g, kills, 90)"
    assert (
        describe_filter(MetricCompare("kills", ">", MetricGroupQuantile("g", "kills", 50)))
        == "kills > quantile_by(g, kills, 50)"
    )
    assert (
        describe_filter(MetricCompare("kills", ">=", node))
        == "kills >= quantile_by(g, kills, 90)"
    )

    # 7) 合成 6 点表上的组值表
    pts = _group_points()
    assert list(_group_quant_val(_gbq("g", "kills", 50), pts)) == ["X", "Y"]
    assert _group_quant_val(_gbq("g", "kills", 50), pts) == {"X": 7.0, "Y": 4.0}
    assert _group_quant_val(_gbq("g", "kills", 90), pts) == {"X": 8.0, "Y": 9.0}
    assert _group_quant_val(_gbq("g", "kills", 25), pts) == {"X": 5.0, "Y": 2.0}
    assert _group_quant_val(_gbq("g", "kills", 95), pts) == {"X": 8.0, "Y": 9.0}
    assert _group_quant_val(_gbq("g", "kills", 100), pts) == {"X": 8.0, "Y": 9.0}
    assert _group_quant_val(_gbq("g", "kills", 1), pts) == {"X": 5.0, "Y": 2.0}
    assert _group_quant_val(_gbq("h", "kills", 50), pts) == {1: 5.0, 2: 4.0}
    assert _group_quant_val(_gbq("h", "kills", 90), pts) == {1: 9.0, 2: 8.0}
    assert _group_quant_val(_gbq("h", "kills", 25), pts) == {1: 2.0, 2: 4.0}
    assert _group_quant_val(_gbq("g", "reclaimed", 50), pts) == {"X": 3.0, "Y": 3.0}
    assert _group_quant_val(_gbq("g", "steps", 90), pts) == {"X": 5.0, "Y": 4.0}
    assert _group_quant_val(_gbq("h", "free", 50), pts) == {1: 6.0, 2: 3.0}
    # 表达式输入（kills - reclaimed）：X [2,4,5]、Y [-3,4,6]、h1 [-3,2,5,6]、h2 [4,4]
    expr_node = _gbq("g", MetricBinary("-", "kills", "reclaimed"), 50)
    assert _group_quant_val(expr_node, pts) == {"X": 4.0, "Y": 4.0}
    assert _group_quant_val(_gbq("g", MetricBinary("-", "kills", "reclaimed"), 90), pts) == {
        "X": 5.0,
        "Y": 6.0,
    }
    assert _group_quant_val(_gbq("h", MetricBinary("-", "kills", "reclaimed"), 50), pts) == {
        1: 2.0,
        2: 4.0,
    }
    # 与 p50_by / p90_by / p95_by 数值一致（节点不相等），但与 median_by 不同
    p50_table = compute_aggregates(
        MetricCompare(_gba("p50_by", "g", "kills"), ">=", 0),
        pts,
        metric_getter=_synth_getter,
    )[_gba("p50_by", "g", "kills")]
    assert p50_table == _group_quant_val(_gbq("g", "kills", 50), pts) == {"X": 7.0, "Y": 4.0}
    p90_table = compute_aggregates(
        MetricCompare(_gba("p90_by", "g", "kills"), ">=", 0),
        pts,
        metric_getter=_synth_getter,
    )[_gba("p90_by", "g", "kills")]
    assert p90_table == _group_quant_val(_gbq("g", "kills", 90), pts) == {"X": 8.0, "Y": 9.0}
    p95_table = compute_aggregates(
        MetricCompare(_gba("p95_by", "g", "kills"), ">=", 0),
        pts,
        metric_getter=_synth_getter,
    )[_gba("p95_by", "g", "kills")]
    assert p95_table == _group_quant_val(_gbq("g", "kills", 95), pts) == {"X": 8.0, "Y": 9.0}
    median_table = compute_aggregates(
        MetricCompare(_gba("median_by", "h", "kills"), ">=", 0),
        pts,
        metric_getter=_synth_getter,
    )[_gba("median_by", "h", "kills")]
    assert median_table == {1: 6.0, 2: 6.0}
    assert _group_quant_val(_gbq("h", "kills", 50), pts) == {1: 5.0, 2: 4.0}
    assert _group_quant_val(_gbq("h", "kills", 50), pts) != median_table

    # 8) 自定义 axis_getter 按 steps 分组：键首次出现顺序 [2, 5, 4, 1, 3]
    steps_axis = lambda point, axis: point.summary[axis]
    table = _group_quant_val(_gbq("steps", "kills", 50), pts, axis_getter=steps_axis)
    assert list(table) == [2, 5, 4, 1, 3]
    assert table == {2: 5.0, 5: 8.0, 4: 4.0, 1: 7.0, 3: 2.0}

    # 9) 调用计数（单节点 / 两节点 / 表达式 / 无分组节点）
    calls_axis = []
    calls_metric = []

    def axis_counter(point, axis):
        calls_axis.append(point.name)
        return point.params[axis]

    def metric_counter(point, metric):
        calls_metric.append((point.name, metric))
        return point.summary[metric]

    out = compute_aggregates(
        MetricCompare(node, ">=", 0),
        pts,
        metric_getter=metric_counter,
        axis_getter=axis_counter,
    )
    assert out == {node: {"X": 8.0, "Y": 9.0}}
    assert calls_axis == ["a", "b", "c", "d", "e", "f"]
    assert calls_metric == [
        ("a", "kills"),
        ("b", "kills"),
        ("e", "kills"),
        ("c", "kills"),
        ("d", "kills"),
        ("f", "kills"),
    ]

    calls_axis.clear()
    calls_metric.clear()
    node50 = _gbq("g", "kills", 50)
    out2 = compute_aggregates(
        MetricAll((MetricCompare(node, ">=", 0), MetricCompare(node50, ">=", 0))),
        pts,
        metric_getter=metric_counter,
        axis_getter=axis_counter,
    )
    assert list(out2) == [node, node50]
    assert out2[node50] == {"X": 7.0, "Y": 4.0}
    assert len(calls_axis) == 12 and calls_axis == ["a", "b", "c", "d", "e", "f"] * 2
    assert len(calls_metric) == 12
    assert [name for name, _ in calls_metric] == ["a", "b", "e", "c", "d", "f"] * 2

    calls_axis.clear()
    calls_metric.clear()
    out3 = compute_aggregates(
        MetricCompare(expr_node, ">=", 0),
        pts,
        metric_getter=metric_counter,
        axis_getter=axis_counter,
    )
    assert out3 == {expr_node: {"X": 4.0, "Y": 4.0}}
    assert len(calls_axis) == 6
    assert calls_metric == [
        ("a", "kills"),
        ("a", "reclaimed"),
        ("b", "kills"),
        ("b", "reclaimed"),
        ("e", "kills"),
        ("e", "reclaimed"),
        ("c", "kills"),
        ("c", "reclaimed"),
        ("d", "kills"),
        ("d", "reclaimed"),
        ("f", "kills"),
        ("f", "reclaimed"),
    ]

    calls_axis = []

    def fail_axis(point, axis):
        calls_axis.append((point, axis))
        raise AssertionError("axis_getter should not be called")

    plain = filter_by_metrics(
        pts,
        MetricCompare("kills", ">", 4),
        metric_getter=_synth_getter,
        axis_getter=fail_axis,
    )
    assert [p.name for p in plain] == ["a", "b", "c", "e"]
    assert calls_axis == []
    assert (
        compute_aggregates(
            MetricCompare("kills", ">", 4),
            pts,
            metric_getter=_synth_getter,
            axis_getter=fail_axis,
        )
        == {}
    )
    assert calls_axis == []

    # 10) 报错点表 A (ok1/ok2) / B (nil1/nil2) / C (one1/one2)
    edge = _group_edge_points()

    def edge_val(axis, metric, q, subset):
        nd = _gbq(axis, metric, q)
        return compute_aggregates(
            MetricCompare(nd, ">=", 0), subset, metric_getter=_synth_getter
        )[nd]

    assert edge_val("g", "kills", 50, edge[:2]) == {"A": 2.0}
    assert edge_val("g", "kills", 90, edge[:2]) == {"A": 4.0}
    assert edge_val("g", "kills", 50, edge[4:6]) == {"C": 7.0}
    assert edge_val("g", "kills", 90, edge[4:6]) == {"C": 7.0}
    assert (
        _val_err(lambda: edge_val("g", "kills", 50, edge))
        == "分组聚合 'quantile_by' 的指标 'kills' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: edge_val("g", "kills", 50, edge[2:4]))
        == "分组聚合 'quantile_by' 的指标 'kills' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: edge_val("g", "nil", 50, edge))
        == "分组聚合 'quantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）"
    )
    assert (
        _val_err(lambda: edge_val("g", "flag", 50, edge))
        == "指标 'flag' 的取值 True 是 bool，不能用算术表达式"
    )
    assert (
        _val_err(lambda: edge_val("g", "text", 50, edge))
        == "指标 'text' 的取值 'x' 不是数值，不能用算术表达式"
    )
    assert (
        _val_err(lambda: edge_val("g", "nan", 50, edge))
        == "指标 'nan' 在该点为 NaN，不能用于算术表达式"
    )
    expr_minus_zero = MetricGroupQuantile("g", MetricBinary("-", "kills", "zero"), 50)
    assert (
        compute_aggregates(
            MetricCompare(expr_minus_zero, ">=", 0),
            [edge[0], edge[4]],
            metric_getter=_synth_getter,
        )[expr_minus_zero]
        == {"A": 2.0, "C": 7.0}
    )
    assert (
        _val_err(
            lambda: compute_aggregates(
                MetricCompare(expr_minus_zero, ">=", 0),
                edge,
                metric_getter=_synth_getter,
            )
        )
        == "指标 'kills' 在该点为 None，不能用于算术表达式"
    )
    assert (
        _val_err(lambda: _group_quant_val(_gbq("nope", "kills", 50), pts))
        == "未知分组轴 'nope'（该点有轴: 'n', 'g', 'h'）"
    )
    no_params = SimpleNamespace(name="np", summary={"kills": 5})
    assert (
        _val_err(lambda: _group_quant_val(_gbq("g", "kills", 50), [no_params]))
        == "点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）"
    )
    unhashable = SimpleNamespace(name="u", params={"g": ["x"]}, summary={"kills": 5})
    assert (
        _val_err(lambda: _group_quant_val(_gbq("g", "kills", 50), [unhashable]))
        == "分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组"
    )
    assert compute_aggregates(MetricCompare(node, ">=", 0), [], metric_getter=_synth_getter) == {
        node: {}
    }
    assert filter_by_metrics([], MetricCompare(node, ">=", 0), metric_getter=_synth_getter) == ()

    # 11) _arith_value 三报错 + 外来点 + 正常取值
    assert (
        _val_err(lambda: _arith_value(node, pts[0], _synth_getter))
        == "分组聚合 quantile_by(g, kills, 90) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    assert (
        _val_err(lambda: _arith_value(node, pts[0], _synth_getter, {node: {"X": 8.0}}))
        == "分组聚合 quantile_by(g, kills, 90) 需要在带分组轴的上下文里求值"
        "（请通过 filter_by_metrics / compute_aggregates 使用）"
    )
    foreign = SimpleNamespace(name="z", params={"g": "Z"}, summary={"kills": 1})
    assert (
        _val_err(
            lambda: _arith_value(
                node, foreign, _synth_getter, {node: {"X": 8.0}}, axis_getter=point_axis
            )
        )
        == "分组聚合 quantile_by(g, kills, 90) 的轴 'g' 取值 'Z' 不在候选点集里"
    )
    assert _arith_value(node, pts[0], _synth_getter, {node: {"X": 8.0}}, point_axis) == 8.0

    # 12) 纯层过滤
    def keep(where, **kwargs):
        return [
            p.name
            for p in filter_by_metrics(
                pts,
                where,
                metric_getter=kwargs.pop("metric_getter", _synth_getter),
                **kwargs,
            )
        ]

    assert keep(MetricCompare("kills", ">", _gbq("g", "kills", 50))) == ["b", "c"]
    assert keep(MetricCompare("kills", ">=", _gbq("g", "kills", 50))) == ["b", "c", "d", "e"]
    assert keep(MetricCompare("kills", "<=", _gbq("g", "kills", 25))) == ["a", "f"]
    assert keep(MetricCompare("kills", ">=", _gbq("h", "kills", 90))) == ["b", "c"]
    assert keep(MetricCompare("kills", ">=", _gbq("h", "kills", 50))) == ["a", "b", "c", "d", "e"]
    assert keep(MetricCompare("reclaimed", ">=", _gbq("g", "reclaimed", 50))) == [
        "a",
        "b",
        "c",
        "f",
    ]
    assert keep(
        MetricCompare(
            MetricBinary("-", "kills", "reclaimed"),
            ">=",
            _gbq("g", MetricBinary("-", "kills", "reclaimed"), 50),
        )
    ) == ["b", "c", "d", "e"]
    assert keep(MetricCompare("steps", ">=", _gbq("g", "steps", 90))) == ["b", "d"]
    assert keep(MetricCompare("free", ">=", _gbq("h", "free", 50))) == ["a", "b", "d", "e", "f"]
    assert keep(
        MetricCompare(MetricCall("floor", _gbq("h", "kills", 90)), "==", 9)
    ) == ["a", "c", "e", "f"]
    assert keep(
        MetricCompare("kills", ">", _gbq("steps", "kills", 10)), axis_getter=steps_axis
    ) == ["c"]
    assert keep(
        MetricAll(
            (
                MetricCompare("kills", ">", _gbq("g", "kills", 50)),
                MetricCompare("steps", ">=", 3),
            )
        )
    ) == ["b"]
    assert keep(MetricNot(MetricCompare("kills", ">", _gbq("g", "kills", 50)))) == [
        "a",
        "d",
        "e",
        "f",
    ]
    assert keep(MetricCompare(node, ">=", 0)) == ["a", "b", "c", "d", "e", "f"]
    assert keep(None) == ["a", "b", "c", "d", "e", "f"]


def test_group_quantile_on_walkthrough_d_lmkd():
    """走查 IK：走查 D 2×2 `lmkd_whatif`（4 点）上按轴分组任意整数分位 `quantile_by`。"""
    res = _walk_d_grid()
    assert len(res) == 4
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("backpressure_steps") == [0, 0, 2, 2]
    assert res.values("first_kill_step") == [2, None, None, None]
    pts = res.points
    all_ids = (id(pts[0]), id(pts[1]), id(pts[2]), id(pts[3]))

    # 1) kills >= quantile_by(SOME, kills, 90)：40 组 [0,1] q90 = 1、6 组 [0,0] q90 = 0 → P0 / P2 / P3
    node90 = _gbq(SOME, "kills", 90)
    table90 = compute_aggregates(
        MetricCompare(node90, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[node90]
    assert table90 == {40.0: 1.0, 6.0: 0.0}
    ge = res.filter_grid(MetricCompare("kills", ">=", node90))
    assert isinstance(ge, WhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
    assert ge.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert ge.values("kills") == [1, 0, 0]

    # 2) kills > quantile_by(SOME, kills, 50)：两组 q50 都取下中位数 0.0 → 仅 P0
    node50 = _gbq(SOME, "kills", 50)
    table50 = compute_aggregates(
        MetricCompare(node50, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[node50]
    assert table50 == {40.0: 0.0, 6.0: 0.0}
    gt = res.filter_grid(MetricCompare("kills", ">", node50))
    assert _ids(gt.points) == (id(pts[0]),)
    assert gt.axis_values == {SOME: (40.0,), THRASH: (50.0,)}
    assert gt.values("kills") == [1]

    # 3) reclaimed_file_kb >= quantile_by(SOME, reclaimed_file_kb, 50)：40 组 600、6 组 800 → 全 4 点
    rec50 = _gbq(SOME, "reclaimed_file_kb", 50)
    rec_table = compute_aggregates(
        MetricCompare(rec50, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[rec50]
    assert rec_table == {40.0: 600.0, 6.0: 800.0}
    assert _ids(res.filter_grid(MetricCompare("reclaimed_file_kb", ">=", rec50)).points) == all_ids

    # 4) backpressure_steps >= quantile_by(THRASH, backpressure_steps, 90)：两组 [0,2] q90 = 2 → P2 / P3
    steps90 = _gbq(THRASH, "backpressure_steps", 90)
    steps_table = compute_aggregates(
        MetricCompare(steps90, ">=", 0), pts, metric_getter=lambda p, m: p.summary[m]
    )[steps90]
    assert steps_table == {50.0: 2.0, 300.0: 2.0}
    ge_s = res.filter_grid(MetricCompare("backpressure_steps", ">=", steps90))
    assert _ids(ge_s.points) == (id(pts[2]), id(pts[3]))
    assert ge_s.axis_values == {SOME: (6.0,), THRASH: (50.0, 300.0)}
    assert ge_s.values("backpressure_steps") == [2, 2]
    # > q50（两组 [0,2] 下中位数 0）→ 同样 P2 / P3
    assert _ids(
        res.filter_grid(MetricCompare("backpressure_steps", ">", _gbq(THRASH, "backpressure_steps", 50))).points
    ) == (id(pts[2]), id(pts[3]))

    # 5) first_kill_step 指标名输入跳过 None：40 组只有 P0 的 2（q 任意单数值组恒取 2）；6 组两点全 None → 空数值集报错
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("kills", ">=", _gbq(SOME, "first_kill_step", 50))
            )
        )
        == "分组聚合 'quantile_by' 的指标 'first_kill_step' 在轴 'backpressure.some_threshold' = 6.0 这一组里"
        "没有任何数值（共 2 个点）"
    )

    # 6) 描述 / all / any / not / 写法等价 / 空结果 / 未知轴 / 未知指标 / 空条件 / 原网格不变
    node = MetricCompare("kills", ">=", node90)
    assert describe_filter(node) == "kills >= quantile_by(backpressure.some_threshold, kills, 90)"
    assert _ids(res.filter_grid(MetricAll((node, MetricCompare("kills", ">=", 1)))).points) == (
        id(pts[0]),
    )
    assert _ids(res.filter_grid(MetricAny((node, MetricCompare("kills", ">=", 0)))).points) == all_ids
    negated = res.filter_grid(MetricNot(node))
    assert _ids(negated.points) == (id(pts[1]),)
    assert (
        describe_filter(MetricNot(node))
        == "非(kills >= quantile_by(backpressure.some_threshold, kills, 90))"
    )
    assert normalize_filter({"all": [node]}) == MetricAll((node,))
    assert normalize_filter([node]) == node
    for written in (node, {"all": [node]}, [node], MetricNot(MetricNot(node))):
        got = res.filter_grid(written)
        assert got is not res
        assert _ids(got.points) == (id(pts[0]), id(pts[2]), id(pts[3]))
        assert got.axis_values == {SOME: (40.0, 6.0), THRASH: (50.0, 300.0)}
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">", node90)))
        == "按指标条件 kills > quantile_by(backpressure.some_threshold, kills, 90) "
        "过滤后没有任何点（当前网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("kills", ">=", _gbq("no.such.axis", "kills", 50))
            )
        )
        == "未知分组轴 'no.such.axis'（该点有轴: 'backpressure.some_threshold', 'lmkd.thrashing_limit'）"
    )
    assert (
        _val_err(lambda: res.filter_grid(MetricCompare("kills", ">=", _gbq(SOME, "nope", 50))))
        == "未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）"
    )
    assert _val_err(lambda: res.filter_grid([])) == FILTER_GRID_NO_CONDITIONS
    assert len(res) == 4
    assert _ids(res.points) == all_ids
    assert res.values("kills") == [1, 0, 0, 0]
    assert res.values("reclaimed_file_kb") == [600, 600, 800, 800]


def test_group_quantile_on_walkthrough_o_and_p_memcg():
    """走查 IL：走查 O 6 点与走查 P 6 点 `memcg_whatif` 上按轴分组任意整数分位 `quantile_by`。"""
    # ---- 走查 O：high [0, 1000, 1600] × zram [0, 1000]，free = [2700,2700,2900,3350,2900,3200] ----
    og = _walk_o_grid()
    assert len(og) == 6
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]
    opt = og.points
    all_o = tuple(id(p) for p in opt)

    # 1) quantile_by(BG_HIGH, free_kb, 50) = {0: 2700, 1000: 2900, 1600: 2900}（每组 2 点取下中位数 = min）
    qh50 = _gbq(BG_HIGH, "free_kb", 50)
    t50 = compute_aggregates(
        MetricCompare(qh50, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[qh50]
    assert list(t50) == [0, 1_000, 1_600]
    assert t50 == {0: 2_700.0, 1_000: 2_900.0, 1_600: 2_900.0}
    # free_kb > 它：0 组 2700 > 2700 否；1000 组 2900 否 / 3350 是（O3）；1600 组 2900 否 / 3200 是（O5）
    gt_h = og.filter_grid(MetricCompare("free_kb", ">", qh50))
    assert isinstance(gt_h, MemcgWhatIfResult) and gt_h is not og
    assert _ids(gt_h.points) == (id(opt[3]), id(opt[5]))
    assert gt_h.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (1_000,)}
    assert gt_h.values("free_kb") == [3_350, 3_200]

    # 2) free_kb >= quantile_by(BG_HIGH, free_kb, 90)：每组 2 点 q90 = max → O0 / O1（2700）/ O3（3350）/ O5（3200）
    qh90 = _gbq(BG_HIGH, "free_kb", 90)
    t90 = compute_aggregates(
        MetricCompare(qh90, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[qh90]
    assert t90 == {0: 2_700.0, 1_000: 3_350.0, 1_600: 3_200.0}
    ge_h = og.filter_grid(MetricCompare("free_kb", ">=", qh90))
    assert _ids(ge_h.points) == (id(opt[0]), id(opt[1]), id(opt[3]), id(opt[5]))
    assert ge_h.axis_values == {BG_HIGH: (0, 1_000, 1_600), ZRAM: (0, 1_000)}
    assert ge_h.values("free_kb") == [2_700, 2_700, 3_350, 3_200]

    # 3) quantile_by(ZRAM, free_kb, 50)：zram=0 组 [2700,2900,2900] q50 = 2900；zram=1000 组 [2700,3200,3350] q50 = 3200
    qz50 = _gbq(ZRAM, "free_kb", 50)
    tz50 = compute_aggregates(
        MetricCompare(qz50, ">=", 0), opt, metric_getter=lambda p, m: p.summary[m]
    )[qz50]
    assert list(tz50) == [0, 1_000]
    assert tz50 == {0: 2_900.0, 1_000: 3_200.0}
    ge_z = og.filter_grid(MetricCompare("free_kb", ">=", qz50))
    assert _ids(ge_z.points) == (id(opt[2]), id(opt[3]), id(opt[4]), id(opt[5]))
    assert ge_z.axis_values == {BG_HIGH: (1_000, 1_600), ZRAM: (0, 1_000)}
    assert ge_z.values("free_kb") == [2_900, 3_350, 2_900, 3_200]

    # 4) 空结果 / 未知指标 / 原网格不变
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">", qh90)))
        == "按指标条件 free_kb > quantile_by(group.bg.high_kb, free_kb, 90) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert (
        _val_err(lambda: og.filter_grid(MetricCompare("free_kb", ">=", _gbq(BG_HIGH, "bogus", 50))))
        == "未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）"
    )
    assert len(og) == 6
    assert _ids(og.points) == all_o
    assert og.values("free_kb") == [2_700, 2_700, 2_900, 3_350, 2_900, 3_200]

    # ---- 走查 P：app_max [0, 1300, 1600] × compress_ratio [2.0, 4.0]，free = [3250,3375,3450,3475,3250,3375] ----
    pg = _walk_p_grid()
    assert len(pg) == 6
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]
    ppt = pg.points
    all_p = tuple(id(p) for p in ppt)

    # 1) quantile_by(APP_MAX, free_kb, 50) = {0: 3250, 1300: 3450, 1600: 3250}（每组 2 点 min）→ free > 它 → P1 / P3 / P5
    qa50 = _gbq(APP_MAX, "free_kb", 50)
    ta50 = compute_aggregates(
        MetricCompare(qa50, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[qa50]
    assert list(ta50) == [0, 1_300, 1_600]
    assert ta50 == {0: 3_250.0, 1_300: 3_450.0, 1_600: 3_250.0}
    gt_a = pg.filter_grid(MetricCompare("free_kb", ">", qa50))
    assert _ids(gt_a.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert gt_a.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (4.0,)}
    assert gt_a.values("free_kb") == [3_375, 3_475, 3_375]

    # 2) quantile_by(APP_MAX, free_kb, 90) = {0: 3375, 1300: 3475, 1600: 3375}（每组 max）→ free >= 它 → P1 / P3 / P5
    qa90 = _gbq(APP_MAX, "free_kb", 90)
    ta90 = compute_aggregates(
        MetricCompare(qa90, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[qa90]
    assert ta90 == {0: 3_375.0, 1_300: 3_475.0, 1_600: 3_375.0}
    ge_a = pg.filter_grid(MetricCompare("free_kb", ">=", qa90))
    assert _ids(ge_a.points) == (id(ppt[1]), id(ppt[3]), id(ppt[5]))
    assert ge_a.axis_values == {APP_MAX: (0, 1_300, 1_600), CR: (4.0,)}

    # 3) quantile_by(CR, free_kb, 50)：CR=2.0 组 [3250,3450,3250] q50=3250；CR=4.0 组 [3375,3475,3375] q50=3375 → > 它 → P2 / P3
    qc50 = _gbq(CR, "free_kb", 50)
    tc50 = compute_aggregates(
        MetricCompare(qc50, ">=", 0), ppt, metric_getter=lambda p, m: p.summary[m]
    )[qc50]
    assert tc50 == {2.0: 3_250.0, 4.0: 3_375.0}
    gt_c = pg.filter_grid(MetricCompare("free_kb", ">", qc50))
    assert _ids(gt_c.points) == (id(ppt[2]), id(ppt[3]))
    assert gt_c.axis_values == {APP_MAX: (1_300,), CR: (2.0, 4.0)}
    assert gt_c.values("free_kb") == [3_450, 3_475]

    # 4) first_oom_kill_step：app_max=0 组两点全 None → 空数值集报错
    assert (
        _val_err(
            lambda: pg.filter_grid(
                MetricCompare("free_kb", ">=", _gbq(APP_MAX, "first_oom_kill_step", 50))
            )
        )
        == "分组聚合 'quantile_by' 的指标 'first_oom_kill_step' 在轴 'group.app.max_kb' = 0 这一组里"
        "没有任何数值（共 2 个点）"
    )

    # 5) 空结果 / 原网格不变
    assert (
        _val_err(lambda: pg.filter_grid(MetricCompare("free_kb", ">", qa90)))
        == "按指标条件 free_kb > quantile_by(group.app.max_kb, free_kb, 90) "
        "过滤后没有任何点（当前网格共 6 个点）"
    )
    assert len(pg) == 6
    assert _ids(pg.points) == all_p
    assert pg.values("free_kb") == [3_250, 3_375, 3_450, 3_475, 3_250, 3_375]
    assert pg.values("first_oom_kill_step") == [None, None, 3, 3, None, None]


def test_group_quantile_on_cost_benefit_reports():
    """走查 IM：走查 G 4 行 `CostBenefitReport` 与走查 Q 12 行 `MemcgCostBenefitReport` 上按轴分组任意整数分位。"""
    # ---- 走查 G ---- 
    cb = _walk_g_report()
    assert len(cb) == 4 and isinstance(cb, CostBenefitReport)
    assert [r.peak_some for r in cb.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_steps for r in cb.rows] == [2, 2, 1, 1]
    assert [r.compress_ms for r in cb.rows] == [6.0, 6.0, 6.0, 6.0]
    r0, r1, r2, r3 = cb.rows
    g0, g1, g2, g3 = cb.grid.points
    all_cb = (id(r0), id(r1), id(r2), id(r3))
    cb_pairs = list(zip(cb.rows, cb.grid.points))
    cb_getter = lambda pair, name: getattr(pair[0], name)
    cb_axis = lambda pair, axis: point_axis(pair[1], axis)

    # 1) quantile_by(SOME, peak_some, 50) = {6.0: 23.0, 20.0: 30.0}；q90 = {6.0: 26.0, 20.0: 33.0}
    qs50 = _gbq(SOME, "peak_some", 50)
    ts50 = compute_aggregates(
        MetricCompare(qs50, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[qs50]
    assert list(ts50) == [6.0, 20.0]
    assert ts50 == {6.0: 23.0, 20.0: 30.0}
    qs90 = _gbq(SOME, "peak_some", 90)
    ts90 = compute_aggregates(
        MetricCompare(qs90, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[qs90]
    assert ts90 == {6.0: 26.0, 20.0: 33.0}

    # peak_some >= quantile_by(SOME, peak_some, 90)：6 组 26（r1 26 是）、20 组 33（r3 33 是）→ r1 / r3
    ge = cb.filter_grid(MetricCompare("peak_some", ">=", qs90))
    assert isinstance(ge, CostBenefitReport) and ge is not cb
    assert _ids(ge.rows) == (id(r1), id(r3))
    assert _ids(ge.grid.points) == (id(g1), id(g3))
    assert ge.some_thresholds == (6.0, 20.0)
    assert ge.swap_cost_some_per_mb == (2.56,)
    assert [r.peak_some for r in ge.rows] == [26.0, 33.0]

    # 2) quantile_by(SWAP_COST_CB, peak_some, 50) = {0.0: 23.0, 2.56: 26.0}；peak_some > 它 → r2（30 > 23）/ r3（33 > 26）
    qswap50 = _gbq(SWAP_COST_CB, "peak_some", 50)
    tswap = compute_aggregates(
        MetricCompare(qswap50, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[qswap50]
    assert list(tswap) == [0.0, 2.56]
    assert tswap == {0.0: 23.0, 2.56: 26.0}
    gt_swap = cb.filter_grid(MetricCompare("peak_some", ">", qswap50))
    assert _ids(gt_swap.rows) == (id(r2), id(r3))
    assert _ids(gt_swap.grid.points) == (id(g2), id(g3))
    assert gt_swap.some_thresholds == (20.0,)
    assert gt_swap.swap_cost_some_per_mb == (0.0, 2.56)
    assert [r.peak_some for r in gt_swap.rows] == [30.0, 33.0]

    # 3) backpressure_steps >= quantile_by(SOME, backpressure_steps, 50)：6 组 q50 = 2、20 组 = 1 → 全 4 行
    qbp50 = _gbq(SOME, "backpressure_steps", 50)
    tbp = compute_aggregates(
        MetricCompare(qbp50, ">=", 0), cb_pairs, metric_getter=cb_getter, axis_getter=cb_axis
    )[qbp50]
    assert tbp == {6.0: 2.0, 20.0: 1.0}
    assert _ids(cb.filter_grid(MetricCompare("backpressure_steps", ">=", qbp50)).rows) == all_cb

    # 4) 未知指标 / 非数值 / 未知轴 / 空结果 / 原报告不变
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">=", _gbq(SOME, "bogus", 50))))
        == "未知的 CostBenefitRow 指标 'bogus'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("peak_some", ">=", _gbq(SOME, "zram_compress_order", 50))
            )
        )
        == "指标 'zram_compress_order' 不是数值: 'adj'"
    )
    assert (
        _val_err(
            lambda: cb.filter_grid(
                MetricCompare("peak_some", ">=", _gbq("no_such_axis", "peak_some", 50))
            )
        )
        == "未知分组轴 'no_such_axis'（该点有轴: 'backpressure.some_threshold', "
        "'swap_cost.swap_cost_some_per_mb'）"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("peak_some", ">", qs90)))
        == "按指标条件 peak_some > quantile_by(backpressure.some_threshold, peak_some, 90) "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    assert (
        _val_err(lambda: cb.filter_grid(MetricCompare("backpressure_steps", ">", qbp50)))
        == "按指标条件 backpressure_steps > quantile_by(backpressure.some_threshold, backpressure_steps, 50) "
        "过滤后没有任何行（当前报告共 4 行）"
    )
    assert len(cb) == 4
    assert _ids(cb.rows) == all_cb
    assert _ids(cb.grid.points) == (id(g0), id(g1), id(g2), id(g3))
    assert cb.some_thresholds == (6.0, 20.0)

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
    q_pairs = list(zip(mq.rows, mq.grid.points))
    q_getter = lambda pair, name: getattr(pair[0], name)
    q_axis = lambda pair, axis: point_axis(pair[1], axis)

    # 1) quantile_by(BG_HIGH, total_reclaimed_kb, 50) = {0: 0.0, 1000: 200.0, 1600: 200.0}
    qt50 = _gbq(BG_HIGH, "total_reclaimed_kb", 50)
    tt50 = compute_aggregates(
        MetricCompare(qt50, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qt50]
    assert list(tt50) == [0, 1_000, 1_600]
    assert tt50 == {0: 0.0, 1_000: 200.0, 1_600: 200.0}
    # total_reclaimed_kb > 它：high=0 组 0>0 否；1000 组 200 否 / 1100 是（行 6 / 7）；1600 组 200 否 / 800 是（行 10 / 11）
    gt_t = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">", qt50))
    assert isinstance(gt_t, MemcgCostBenefitReport) and gt_t is not mq
    assert _ids(gt_t.rows) == (id(R[6]), id(R[7]), id(R[10]), id(R[11]))
    assert _ids(gt_t.grid.points) == (id(GP[6]), id(GP[7]), id(GP[10]), id(GP[11]))
    assert gt_t.high_kb == (1_000, 1_600)
    assert gt_t.zram_limit_kb == (1_000,)
    assert gt_t.compress_ms_per_mb == (0.0, 5.12)
    assert [r.total_reclaimed_kb for r in gt_t.rows] == [1_100, 1_100, 800, 800]

    # 2) quantile_by(BG_HIGH, total_reclaimed_kb, 90) = {0: 0.0, 1000: 1100.0, 1600: 800.0} → == 1100.0 只留 high=1000 组（行 4 ~ 7）
    qt90 = _gbq(BG_HIGH, "total_reclaimed_kb", 90)
    tt90 = compute_aggregates(
        MetricCompare(qt90, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qt90]
    assert tt90 == {0: 0.0, 1_000: 1_100.0, 1_600: 800.0}
    eq90 = mq.filter_grid(MetricCompare(qt90, "==", 1_100.0))
    assert _ids(eq90.rows) == (id(R[4]), id(R[5]), id(R[6]), id(R[7]))
    assert eq90.high_kb == (1_000,)
    assert eq90.zram_limit_kb == (0, 1_000)

    # 3) quantile_by(ZRAM, total_reclaimed_kb, 50) = {0: 200.0, 1000: 800.0} → >= 它留行 4 ~ 11
    qz50 = _gbq(ZRAM, "total_reclaimed_kb", 50)
    tz50 = compute_aggregates(
        MetricCompare(qz50, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qz50]
    assert list(tz50) == [0, 1_000]
    assert tz50 == {0: 200.0, 1_000: 800.0}
    ge_z = mq.filter_grid(MetricCompare("total_reclaimed_kb", ">=", qz50))
    assert _ids(ge_z.rows) == tuple(id(R[i]) for i in (4, 5, 6, 7, 8, 9, 10, 11))
    assert ge_z.high_kb == (1_000, 1_600)
    assert ge_z.zram_limit_kb == (0, 1_000)

    # 4) quantile_by(ZRAM, compress_ms, 75) = {0: 0.0, 1000: 3.0}：> 它仅行 7（4.5）；>= 它 → zram=1000 组行 7（4.5）与行 11（3.0）
    #    外加 zram=0 组阈值 0.0 的全部零值行 0 / 1 / 4 / 5 / 8 / 9（共 8 行）
    qc75 = _gbq(ZRAM, "compress_ms", 75)
    tc75 = compute_aggregates(
        MetricCompare(qc75, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qc75]
    assert tc75 == {0: 0.0, 1_000: 3.0}
    gt_c75 = mq.filter_grid(MetricCompare("compress_ms", ">", qc75))
    assert _ids(gt_c75.rows) == (id(R[7]),)
    assert _ids(gt_c75.grid.points) == (id(GP[7]),)
    assert gt_c75.high_kb == (1_000,)
    assert gt_c75.zram_limit_kb == (1_000,)
    assert gt_c75.compress_ms_per_mb == (5.12,)
    assert [r.compress_ms for r in gt_c75.rows] == [4.5]
    assert (
        describe_filter(MetricCompare("compress_ms", ">", qc75))
        == "compress_ms > quantile_by(memcg.zram_limit_kb, compress_ms, 75)"
    )
    ge_c75 = mq.filter_grid(MetricCompare("compress_ms", ">=", qc75))
    assert _ids(ge_c75.rows) == tuple(id(R[i]) for i in (0, 1, 4, 5, 7, 8, 9, 11))
    assert _ids(ge_c75.grid.points) == tuple(id(GP[i]) for i in (0, 1, 4, 5, 7, 8, 9, 11))
    assert ge_c75.high_kb == (0, 1_000, 1_600)
    assert ge_c75.zram_limit_kb == (0, 1_000)
    assert ge_c75.compress_ms_per_mb == (0.0, 5.12)
    assert [r.compress_ms for r in ge_c75.rows] == [0.0, 0.0, 0.0, 0.0, 4.5, 0.0, 0.0, 3.0]

    # 5) quantile_by(ZRAM, compress_ms, 90) = {0: 0.0, 1000: 4.5} → compress_ms > 它为空结果
    qc90 = _gbq(ZRAM, "compress_ms", 90)
    tc90 = compute_aggregates(
        MetricCompare(qc90, ">=", 0), q_pairs, metric_getter=q_getter, axis_getter=q_axis
    )[qc90]
    assert tc90 == {0: 0.0, 1_000: 4.5}
    assert (
        _val_err(lambda: mq.filter_grid(MetricCompare("compress_ms", ">", qc90)))
        == "按指标条件 compress_ms > quantile_by(memcg.zram_limit_kb, compress_ms, 90) "
        "过滤后没有任何行（当前报告共 12 行）"
    )

    # 6) 未知指标 / 原报告不变
    assert (
        _val_err(
            lambda: mq.filter_grid(
                MetricCompare("total_reclaimed_kb", ">=", _gbq(BG_HIGH, "bogus", 50))
            )
        )
        == "未知的 MemcgCostBenefitRow 指标 'bogus'"
    )
    assert len(mq) == 12
    assert _ids(mq.rows) == all_q
    assert mq.high_kb == (0, 1_000, 1_600)
    assert mq.zram_limit_kb == (0, 1_000)
    assert mq.compress_ms_per_mb == (0.0, 5.12)


def test_group_quantile_on_global_whatif_and_report():
    """走查 IN：整机联动 CP 2×2 网格与 DI 3 行报告（含 criteria 子集、链式子报告）上按轴分组任意整数分位。"""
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

    # 1) lmkd_blocked_steps >= quantile_by(MIN_ADJ, lmkd_blocked_steps, 90)：800 组 [0,2] q90=2（点 1 2>=2）、850 组 [3,3] q90=3 → 点 1 ~ 3
    node_q90 = MetricCompare(
        "lmkd_blocked_steps", ">=", _gbq(MIN_ADJ, "lmkd_blocked_steps", 90)
    )
    ge = res.filter_grid(node_q90)
    assert isinstance(ge, MemcgGlobalWhatIfResult) and ge is not res
    assert _ids(ge.points) == (id(pts[1]), id(pts[2]), id(pts[3]))
    assert ge.axis_names == res.axis_names
    assert ge.axis_values == {MIN_ADJ: (800, 850), TIMEOUT: (0, 1_000)}
    assert _cp_params(ge) == [(800, 1000), (850, 0), (850, 1000)]
    assert ge.values("lmkd_blocked_steps") == [2, 3, 3]

    # 2) lmkd_blocked_steps > quantile_by(MIN_ADJ, lmkd_blocked_steps, 50)：800 组 q50=0（点 1 2>0）、850 组 q50=3（不 >）→ 仅点 1
    gt50 = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", _gbq(MIN_ADJ, "lmkd_blocked_steps", 50))
    )
    assert _ids(gt50.points) == (id(pts[1]),)
    assert gt50.axis_values == {MIN_ADJ: (800,), TIMEOUT: (1_000,)}
    assert gt50.values("lmkd_blocked_steps") == [2]

    # 3) lmkd_blocked_steps >= quantile_by(TIMEOUT, lmkd_blocked_steps, 90)：0 组 [0,3] q90=3（点 2 3>=3）、1 000 组 [2,3] q90=3（点 3 3>=3）→ 点 2 / 3
    ge_t = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gbq(TIMEOUT, "lmkd_blocked_steps", 90))
    )
    assert _ids(ge_t.points) == (id(pts[2]), id(pts[3]))
    assert ge_t.axis_values == {MIN_ADJ: (850,), TIMEOUT: (0, 1_000)}
    assert ge_t.values("lmkd_blocked_steps") == [3, 3]

    # 4) first_under_min_step 指标名输入跳过 None：800 组 [None,1] → 1.0、850 组 [1,1] → 1.0 → 点 1 ~ 3
    ge_f = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gbq(MIN_ADJ, "first_under_min_step", 50))
    )
    assert _ids(ge_f.points) == (id(pts[1]), id(pts[2]), id(pts[3]))

    # 5) criteria 子集 {TIMEOUT: 1000}：子集 [2,3] → timeout 组 q50 = 2.0；blocked > 2 只留点 3（850, 1000）
    sub = res.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">", _gbq(TIMEOUT, "lmkd_blocked_steps", 50)),
        criteria={TIMEOUT: 1000},
    )
    assert _ids(sub.points) == (id(pts[3]),)
    assert sub.axis_values == {MIN_ADJ: (850,), TIMEOUT: (1_000,)}
    assert _cp_params(sub) == [(850, 1000)]
    assert sub.values("lmkd_blocked_steps") == [3]

    # 6) all / not：MIN_ADJ 组条件 ∩ lmkd_kills >= 2 → 点 1；MetricNot(node_q90) → 点 0
    assert _ids(
        res.filter_grid(MetricAll((node_q90, MetricCompare("lmkd_kills", ">=", 2)))).points
    ) == (id(pts[1]),)
    assert _ids(res.filter_grid(MetricNot(node_q90)).points) == (id(pts[0]),)

    # 7) 描述 / 空结果 / 未知指标 / 未知轴 / 空条件 / 原网格不变
    assert (
        describe_filter(node_q90)
        == "lmkd_blocked_steps >= quantile_by(link.lmkd.min_adj, lmkd_blocked_steps, 90)"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare(
                    "lmkd_blocked_steps", ">", _gbq(TIMEOUT, "lmkd_blocked_steps", 90)
                )
            )
        )
        == "按指标条件 lmkd_blocked_steps > quantile_by(link.lmkd.kill_timeout_ms, lmkd_blocked_steps, 90) "
        "过滤后没有任何点（当前子网格共 4 个点）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(
                MetricCompare("lmkd_kills", ">=", _gbq(MIN_ADJ, "no_such_metric", 50))
            )
        )
        == "未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）"
    )
    assert (
        _val_err(
            lambda: res.filter_grid(MetricCompare("lmkd_kills", ">=", _gbq("nope", "lmkd_kills", 50)))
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

    # 1) lmkd_blocked_steps >= quantile_by(LOW, lmkd_blocked_steps, 50)：LOW 单组 [0,2,3] q50 = 2.0 → 行 1 / 2
    q50_low = _gbq(LOW, "lmkd_blocked_steps", 50)
    ge_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", ">=", q50_low))
    assert isinstance(ge_rep, MemcgGlobalCostBenefitReport) and ge_rep is not rep
    assert len(ge_rep) == 2
    assert _ids(ge_rep.rows) == (id(R[1]), id(R[2]))
    assert _ids(ge_rep.grid.points) == (id(GP[1]), id(GP[2]))
    assert ge_rep.lmkd_kill_timeout_ms == (1_000, 2_000)
    assert ge_rep.low_kb == (500,)
    assert ge_rep.protect_low == (True,)
    assert ge_rep.grid.axis_values == {LOW: (500,), PROTECT: (True,), TIMEOUT: (1_000, 2_000)}
    assert [r.lmkd_blocked_steps for r in ge_rep.rows] == [2, 3]

    # 2) lmkd_blocked_steps >= quantile_by(LOW, lmkd_blocked_steps, 90)：q90 = 3.0 → 仅行 2（3 >= 3）
    ge_rep90 = rep.filter_grid(
        MetricCompare("lmkd_blocked_steps", ">=", _gbq(LOW, "lmkd_blocked_steps", 90))
    )
    assert _ids(ge_rep90.rows) == (id(R[2]),)
    assert ge_rep90.lmkd_kill_timeout_ms == (2_000,)
    assert [r.lmkd_blocked_steps for r in ge_rep90.rows] == [3]

    # 3) lmkd_blocked_steps <= quantile_by(LOW, lmkd_blocked_steps, 50)：0<=2、2<=2、3 否 → 行 0 / 1
    le_rep = rep.filter_grid(MetricCompare("lmkd_blocked_steps", "<=", q50_low))
    assert _ids(le_rep.rows) == (id(R[0]), id(R[1]))
    assert le_rep.lmkd_kill_timeout_ms == (0, 1_000)
    assert [r.lmkd_blocked_steps for r in le_rep.rows] == [0, 2]

    # 4) quantile_by(TIMEOUT, lmkd_blocked_steps, 50) == 2.0：TIMEOUT 单点组 0 / 1 000 / 2 000 → 值 0 / 2 / 3 → 仅行 1
    assert _ids(
        rep.filter_grid(
            MetricCompare(_gbq(TIMEOUT, "lmkd_blocked_steps", 50), "==", 2.0)
        ).rows
    ) == (id(R[1]),)

    # 5) 链式：子报告（blocked [2,3]、kills [2,1]）q50 kills=1.0 → kills > 1 只留行 1；单行子报告 q50 kills=2.0 仍留行 1
    chained = ge_rep.filter_grid(
        MetricCompare("lmkd_kills", ">", _gbq(LOW, "lmkd_kills", 50))
    )
    assert chained is not ge_rep
    assert len(chained) == 1
    assert _ids(chained.rows) == (id(R[1]),)
    assert _ids(chained.grid.points) == (id(GP[1]),)
    assert chained.lmkd_kill_timeout_ms == (1_000,)
    assert [r.lmkd_kills for r in chained.rows] == [2]
    chained_one = chained.filter_grid(
        MetricCompare("lmkd_kills", ">=", _gbq(LOW, "lmkd_kills", 50))
    )
    assert len(chained_one) == 1
    assert _ids(chained_one.rows) == (id(R[1]),)
    assert chained_one.lmkd_kill_timeout_ms == (1_000,)

    # 6) 链式 / 原报告空结果、未知指标、空条件、原报告不变
    assert (
        _val_err(
            lambda: ge_rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", _gbq(LOW, "lmkd_blocked_steps", 90))
            )
        )
        == "按指标条件 lmkd_blocked_steps > quantile_by(link.low_kb, lmkd_blocked_steps, 90) "
        "过滤后没有任何行（当前子报告共 2 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">", _gbq(LOW, "lmkd_blocked_steps", 90))
            )
        )
        == "按指标条件 lmkd_blocked_steps > quantile_by(link.low_kb, lmkd_blocked_steps, 90) "
        "过滤后没有任何行（当前子报告共 3 行）"
    )
    assert (
        _val_err(
            lambda: rep.filter_grid(
                MetricCompare("lmkd_blocked_steps", ">=", _gbq(LOW, "bogus", 50))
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
    assert rep.grid.values("lmkd_blocked_steps") == [0, 2, 3]
